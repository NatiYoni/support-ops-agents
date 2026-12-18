"""Typed tool interfaces.

Every tool has a pydantic input model. The same model produces the JSON schema
the LLM sees and validates what the LLM sends back, so a malformed call becomes
a clear error result instead of an exception deep in business code.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .backend import Store, ToolError
from .policy import ReasonCode, check_refund
from .retrieval import index

OrderId = Field(pattern=r"^O-\d{4}$", description="Order ID, for example O-1001")


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchPolicy(_In):
    query: str = Field(min_length=3, description="What you need to know, in plain words")


class GetOrder(_In):
    order_id: str = OrderId


class GetPayments(_In):
    order_id: str = OrderId


class IssueRefund(_In):
    order_id: str = OrderId
    amount_etb: float = Field(gt=0, description="Amount to refund in ETB")
    reason_code: ReasonCode
    reason: str = Field(min_length=5, description="One sentence: what happened, in your words")


class Escalate(_In):
    team: Literal["payments", "trust_safety", "warranty", "support_lead"]
    order_id: str | None = Field(default=None, description="Order ID if the case is about an order")
    summary: str = Field(min_length=10, description="What the team needs to know, including references")


class Handoff(_In):
    to: Literal["billing", "delivery", "account"]
    note: str = Field(min_length=10, description="What you found and what the next agent should do")


class SendReply(_In):
    message: str = Field(min_length=10, description="The reply the customer will read")
    outcome: Literal["resolved", "escalated", "awaiting_approval", "needs_info", "declined"]


@dataclass(frozen=True)
class Ctx:
    store: Store
    customer_id: str
    ticket_id: str


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_model: type[_In]
    run: Callable[[Ctx, Any], dict]
    side_effect: bool = False  # writes to an external system; needs idempotency
    terminal: bool = False  # ends the run

    def schema(self) -> dict:
        """JSON schema for the API, without constraints strict mode doesn't accept (still validated locally)."""
        return _clean(self.input_model.model_json_schema())

    def to_api(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.schema(), "strict": True}


def _clean(node: Any) -> Any:
    drop = {"title", "minLength", "maxLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "default"}
    if isinstance(node, dict):
        out = {k: _clean(v) for k, v in node.items() if k not in drop}
        if out.get("type") == "object":
            out["additionalProperties"] = False
            out["required"] = list(out.get("properties", {}))  # strict mode: every key present, nullable ones may be null
        return out
    if isinstance(node, list):
        return [_clean(v) for v in node]
    return node


# --- implementations -----------------------------------------------------------


def _search(ctx: Ctx, a: SearchPolicy) -> dict:
    hits = index().search(a.query, k=3)
    return {"results": [{"id": c.id, "text": c.text} for c, _ in hits]}


def _get_order(ctx: Ctx, a: GetOrder) -> dict:
    o = ctx.store.order_for(ctx.customer_id, a.order_id)
    late = None
    if o["status"] == "shipped" and o["promised_date"]:
        from datetime import date

        late = max(0, (ctx.store.today - date.fromisoformat(o["promised_date"])).days)
    out = {k: v for k, v in o.items() if k != "customer_id"}
    return {"order_id": a.order_id, **out, "days_late": late, "today": ctx.store.today.isoformat(), "previous_refunds": ctx.store.refunds_for(a.order_id)}


def _get_payments(ctx: Ctx, a: GetPayments) -> dict:
    return {"order_id": a.order_id, "payments": ctx.store.payments_for(ctx.customer_id, a.order_id)}


def _refund(ctx: Ctx, a: IssueRefund) -> dict:
    order = ctx.store.order_for(ctx.customer_id, a.order_id)
    d = check_refund(ctx.store, order, a.order_id, a.amount_etb, a.reason_code)
    if d.outcome == "deny":
        raise ToolError(f"Refund refused: {d.reason}")
    if d.outcome == "needs_approval":
        appr = ctx.store.add_approval(a.order_id, a.amount_etb, a.reason, d.reason)
        return {"status": "pending_approval", "approval_id": appr["approval_id"], "why": d.reason, "note": "No money has moved. Tell the customer a lead will review it."}
    r = ctx.store.add_refund(a.order_id, a.amount_etb, a.reason, a.reason_code)
    return {"status": "refunded", **r}


def _escalate(ctx: Ctx, a: Escalate) -> dict:
    if a.order_id:
        ctx.store.order_for(ctx.customer_id, a.order_id)
    e = ctx.store.add_escalation(a.team, a.order_id, a.summary)
    return {"status": "escalated", **e}


def _handoff(ctx: Ctx, a: Handoff) -> dict:  # executed by the runner
    return {"status": "handed_off", "to": a.to}


def _reply(ctx: Ctx, a: SendReply) -> dict:
    ctx.store.replies.append({"ticket_id": ctx.ticket_id, "message": a.message, "outcome": a.outcome})
    return {"status": "sent"}


TOOLS: dict[str, Tool] = {
    t.name: t
    for t in [
        Tool("search_policy", "Search the support policy handbook. Use it before deciding on refunds, escalations or promises.", SearchPolicy, _search),
        Tool("get_order", "Look up one of this customer's orders: status, items, prices, dates, tracking, previous refunds.", GetOrder, _get_order),
        Tool("get_payments", "List payment captures for one of this customer's orders.", GetPayments, _get_payments),
        Tool(
            "issue_refund",
            "Refund money for an order. The reason code is checked against the order (status, dates, payments). Refunds above 1000 ETB, or a second refund on the same order, are queued for a lead and return pending_approval.",
            IssueRefund,
            _refund,
            side_effect=True,
        ),
        Tool("escalate", "Open a case for another team (payments, trust_safety, warranty, support_lead).", Escalate, _escalate, side_effect=True),
        Tool("handoff", "Pass the ticket to another specialist agent when it is outside your area.", Handoff, _handoff),
        Tool("send_reply", "Send the final reply to the customer and close your part of the ticket. Call exactly once, last.", SendReply, _reply, side_effect=True, terminal=True),
    ]
}
