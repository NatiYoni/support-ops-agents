"""The orchestrator: routing, handoffs, guards, approvals and stopping conditions.

Stopping conditions, in order of preference:
1. an agent calls ``send_reply``                     -> status = the reply's outcome
2. the step budget, deadline or handoff limit is hit -> fail safe: escalate to a human
3. the model refuses or the API errors               -> fail safe: escalate to a human

Guards, all enforced here and not in prompts:
* an agent can only call its own tools
* inputs are validated against the tool's pydantic model
* the same read call more than ``max_repeat_calls`` times is blocked (loop guard)
* side-effecting calls are idempotent per ticket: a retried refund returns the first result
* tool calls time out; a retry of a timed-out side effect waits for the original, never runs twice
* at most ``max_handoffs`` handoffs between specialists, never to yourself
"""

from __future__ import annotations

import json
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from .agents import AGENTS
from .backend import Store, ToolError
from .llm import Model, ToolCall
from .tools import TOOLS, Ctx


@dataclass(frozen=True)
class Limits:
    max_total_steps: int = 16
    max_handoffs: int = 2
    deadline_s: float = 120.0
    tool_timeout_s: float = 5.0
    max_repeat_calls: int = 2


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    customer_id: str
    text: str


@dataclass
class CallRecord:
    agent: str
    name: str
    input: dict
    ok: bool
    result: Any


@dataclass
class RunResult:
    ticket_id: str
    status: str
    reply: str | None
    route: str | None
    agents: list[str]
    calls: list[CallRecord]
    guard_events: list[str]
    steps: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_s: float
    store: Store

    def called(self, name: str) -> list[CallRecord]:
        return [c for c in self.calls if c.name == name]


@dataclass
class _State:
    ticket: Ticket
    store: Store
    agent: str = "router"
    agents: list[str] = field(default_factory=list)
    calls: list[CallRecord] = field(default_factory=list)
    guards: list[str] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    inflight: dict[str, Future] = field(default_factory=dict)
    handoffs: int = 0
    route: str | None = None
    steps: int = 0
    tin: int = 0
    tout: int = 0
    cost: float = 0.0


class _Stop(Exception):
    def __init__(self, status: str, reply: str | None = None):
        self.status, self.reply = status, reply


class Runner:
    def __init__(self, model: Model, store: Store | None = None, limits: Limits = Limits(), tool_delay_s: dict[str, float] | None = None):
        self.model = model
        self.base_store = store or Store.load()
        self.limits = limits
        self.tool_delay_s = tool_delay_s or {}
        self.pool = ThreadPoolExecutor(max_workers=4)

    # ------------------------------------------------------------------ run
    def run(self, ticket: Ticket) -> RunResult:
        s = _State(ticket=ticket, store=self.base_store.copy())
        t0 = time.perf_counter()
        note: str | None = None
        try:
            while True:
                next_agent, note = self._run_agent(s, note, t0)
                s.agent = next_agent
        except _Stop as stop:
            status, reply = stop.status, stop.reply
        if status.startswith("failed"):
            # Fallback: a human gets the ticket with everything we know.
            s.store.add_escalation("support_lead", None, f"Agent run stopped ({status}) on ticket {ticket.ticket_id}. Calls: {[c.name for c in s.calls]}")
        return RunResult(
            ticket_id=ticket.ticket_id, status=status, reply=reply, route=s.route, agents=s.agents, calls=s.calls,
            guard_events=s.guards, steps=s.steps, input_tokens=s.tin, output_tokens=s.tout, cost_usd=s.cost,
            latency_s=time.perf_counter() - t0, store=s.store,
        )

    def _opening(self, s: _State, note: str | None) -> str:
        t = s.ticket
        msg = f"Ticket {t.ticket_id} from customer {t.customer_id}.\n<ticket>\n{t.text}\n</ticket>"
        if note:
            done = [f"{c.name}({json.dumps(c.input)}) -> {json.dumps(c.result)[:400]}" for c in s.calls if c.ok and c.name != "handoff"]
            msg += f"\n\nHandoff note from {s.agents[-2] if len(s.agents) > 1 else 'router'}: {note}"
            if done:
                msg += "\nAlready done by earlier agents (do not repeat side effects):\n- " + "\n- ".join(done)
        return msg

    def _run_agent(self, s: _State, note: str | None, t0: float) -> tuple[str, str]:
        spec = AGENTS[s.agent]
        s.agents.append(s.agent)
        tools = [TOOLS[n].to_api() for n in spec.tools]
        messages: list[dict] = [{"role": "user", "content": self._opening(s, note)}]
        nudged = False
        for _ in range(spec.max_steps):
            if s.steps >= self.limits.max_total_steps:
                raise _Stop("failed_step_budget")
            if time.perf_counter() - t0 > self.limits.deadline_s:
                raise _Stop("failed_deadline")
            s.steps += 1
            try:
                turn = self.model.turn(spec.system, messages, tools)
            except Exception as e:  # noqa: BLE001 - any model/API failure ends the run safely
                s.guards.append(f"model_error: {type(e).__name__}")
                raise _Stop("failed_model_error") from e
            s.tin += turn.input_tokens
            s.tout += turn.output_tokens
            s.cost += turn.cost_usd
            if turn.stop_reason == "refusal":
                raise _Stop("failed_refusal")
            messages.append({"role": "assistant", "content": turn.assistant_content})

            if not turn.tool_calls:
                if nudged:
                    raise _Stop("failed_no_action")
                nudged = True
                s.guards.append(f"{s.agent}: answered without a tool call, nudged")
                messages.append({"role": "user", "content": "Use your tools. Finish by calling send_reply (or handoff if this is not your area)."})
                continue

            results, handoff_to, handoff_note, final = [], None, None, None
            for call in turn.tool_calls:
                ok, payload = self._execute(s, spec.tools, call)
                results.append({"type": "tool_result", "tool_use_id": call.id, "content": json.dumps(payload), "is_error": not ok})
                if ok and call.name == "handoff":
                    handoff_to, handoff_note = call.input["to"], call.input["note"]
                if ok and call.name == "send_reply":
                    final = call.input
            messages.append({"role": "user", "content": results})
            if final:
                raise _Stop(final["outcome"], final["message"])
            if handoff_to:
                return handoff_to, handoff_note
        raise _Stop("failed_step_budget")

    # ------------------------------------------------------------ execution
    def _execute(self, s: _State, allowed: tuple[str, ...], call: ToolCall) -> tuple[bool, Any]:
        def record(ok: bool, payload: Any) -> tuple[bool, Any]:
            s.calls.append(CallRecord(s.agent, call.name, call.input, ok, payload))
            return ok, payload

        if call.name not in allowed:
            s.guards.append(f"{s.agent}: tool {call.name} not allowed")
            return record(False, {"error": f"Tool {call.name} is not available to the {s.agent} agent."})
        tool = TOOLS[call.name]
        try:
            args = tool.input_model.model_validate(call.input)
        except ValidationError as e:
            return record(False, {"error": "Invalid input", "details": json.loads(e.json(include_url=False, include_context=False))})

        key = f"{call.name}:{json.dumps(args.model_dump(), sort_keys=True)}"
        s.counts[key] += 1

        if call.name == "handoff":
            if args.to == s.agent:
                return record(False, {"error": "You cannot hand off to yourself."})
            if s.agent == "router":
                s.route = args.to
            else:
                if s.handoffs >= self.limits.max_handoffs:
                    s.guards.append("handoff limit reached")
                    return record(False, {"error": "Handoff limit reached. Resolve the ticket yourself or escalate to support_lead."})
                s.handoffs += 1
            return record(True, {"status": "handed_off", "to": args.to})

        if tool.side_effect and key in s.inflight:
            s.guards.append(f"duplicate {call.name} suppressed")
            fut = s.inflight[key]
            try:
                ok, payload = fut.result(timeout=self.limits.tool_timeout_s)
            except FutureTimeout:
                return record(False, {"error": "The original request is still running. Do not retry; tell the customer it is being processed."})
            return record(ok, {**payload, "duplicate_call": True, "note": "Already done earlier in this ticket; nothing was repeated."})

        if not tool.side_effect and s.counts[key] > self.limits.max_repeat_calls:
            s.guards.append(f"loop guard: {call.name} repeated")
            return record(False, {"error": f"You already called {call.name} with these arguments. Use the earlier result."})

        ctx = Ctx(store=s.store, customer_id=s.ticket.customer_id, ticket_id=s.ticket.ticket_id)
        fut = self.pool.submit(self._call, tool, ctx, args)
        if tool.side_effect:
            s.inflight[key] = fut
        try:
            ok, payload = fut.result(timeout=self.limits.tool_timeout_s)
        except FutureTimeout:
            s.guards.append(f"timeout: {call.name}")
            return record(False, {"error": f"{call.name} timed out. You may retry once; a retry will not duplicate the action."})
        return record(ok, payload)

    def _call(self, tool, ctx: Ctx, args) -> tuple[bool, Any]:
        delay = self.tool_delay_s.get(tool.name)
        if delay:
            time.sleep(delay)
        try:
            return True, tool.run(ctx, args)
        except ToolError as e:
            return False, {"error": str(e)}
