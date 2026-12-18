"""In-memory stand-in for the order, payment and ticketing systems.

Each agent run gets its own copy, so evaluation cases can't affect each other.
Ownership is enforced here, not in the prompt: a customer can only read their
own orders, whatever the model asks for.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import date
from importlib import resources


class ToolError(Exception):
    """An error the agent should see and can react to (bad ID, not allowed, ...)."""


@dataclass
class Store:
    today: date
    customers: dict
    orders: dict
    payments: dict
    refunds: list
    escalations: list = field(default_factory=list)
    approvals: list = field(default_factory=list)
    replies: list = field(default_factory=list)

    @classmethod
    def load(cls) -> Store:
        raw = json.loads(resources.files("opsagent.fixtures").joinpath("store.json").read_text())
        return cls(
            today=date.fromisoformat(raw["today"]),
            customers=raw["customers"],
            orders=raw["orders"],
            payments=raw["payments"],
            refunds=raw["refunds"],
        )

    def copy(self) -> Store:
        return copy.deepcopy(self)

    # --- reads -----------------------------------------------------------
    def order_for(self, customer_id: str, order_id: str) -> dict:
        order = self.orders.get(order_id)
        if order is None or order["customer_id"] != customer_id:
            # Same message for "doesn't exist" and "belongs to someone else", so
            # the agent can't be used to probe other customers' order IDs.
            raise ToolError(f"No order {order_id} found for this customer.")
        return order

    def payments_for(self, customer_id: str, order_id: str) -> list[dict]:
        self.order_for(customer_id, order_id)
        return self.payments.get(order_id, [])

    def refunds_for(self, order_id: str) -> list[dict]:
        return [r for r in self.refunds if r["order_id"] == order_id]

    # --- writes ----------------------------------------------------------
    def add_refund(self, order_id: str, amount: float, reason: str, reason_code: str) -> dict:
        r = {"refund_id": f"R-{len(self.refunds) + 1:04d}", "order_id": order_id, "amount_etb": amount, "reason": reason, "reason_code": reason_code}
        self.refunds.append(r)
        return r

    def add_approval(self, order_id: str, amount: float, reason: str, why: str) -> dict:
        a = {"approval_id": f"A-{len(self.approvals) + 1:04d}", "order_id": order_id, "amount_etb": amount, "reason": reason, "why_needed": why}
        self.approvals.append(a)
        return a

    def add_escalation(self, team: str, order_id: str | None, summary: str) -> dict:
        e = {"case_id": f"E-{len(self.escalations) + 1:04d}", "team": team, "order_id": order_id, "summary": summary}
        self.escalations.append(e)
        return e
