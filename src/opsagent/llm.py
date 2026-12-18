"""The model interface the runner talks to, and the Claude implementation.

The runner owns the loop (steps, guards, approvals, handoffs); a model only
decides the next turn. That keeps every safety rule testable with a scripted
fake model, and lets the baseline and Claude be compared on the same harness.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

# USD per million tokens (input, output). Update when prices change.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass
class Turn:
    """One model turn: what to append to history, and the tool calls to run."""

    assistant_content: list[Any]
    tool_calls: list[ToolCall]
    text: str = ""
    stop_reason: str = "end_turn"
    input_tokens: int = 0
    output_tokens: int = 0
    latency_s: float = 0.0
    cost_usd: float = 0.0


class Model(Protocol):
    name: str

    def turn(self, system: str, messages: list[dict], tools: list[dict]) -> Turn: ...


@dataclass
class ClaudeModel:
    """Claude via the Messages API. Credentials come from the environment (ANTHROPIC_API_KEY or `ant auth login`)."""

    model: str = field(default_factory=lambda: os.environ.get("OPSAGENT_MODEL", "claude-opus-5-5"))
    effort: str = field(default_factory=lambda: os.environ.get("OPSAGENT_EFFORT", "medium"))
    max_tokens: int = 16000
    client: Any = None

    def __post_init__(self) -> None:
        if self.client is None:
            import anthropic

            self.client = anthropic.Anthropic()

    @property
    def name(self) -> str:
        return f"{self.model}@{self.effort}"

    def turn(self, system: str, messages: list[dict], tools: list[dict]) -> Turn:
        t0 = time.perf_counter()
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=messages,
            tools=tools,
            thinking={"type": "adaptive"},
            output_config={"effort": self.effort},
            # On a safety decline, the API retries on a fallback model inside the same call.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        latency = time.perf_counter() - t0
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "".join(b.text for b in resp.content if b.type == "text")
        price_in, price_out = PRICES.get(self.model, (0.0, 0.0))
        u = resp.usage
        cost = (u.input_tokens * price_in + u.output_tokens * price_out) / 1e6
        return Turn(
            # Append the content blocks unchanged (thinking blocks included) so the next request is valid.
            assistant_content=list(resp.content),
            tool_calls=calls,
            text=text,
            stop_reason=resp.stop_reason or "end_turn",
            input_tokens=u.input_tokens,
            output_tokens=u.output_tokens,
            latency_s=latency,
            cost_usd=cost,
        )
