"""Refund rules, enforced in code.

The prompt tells the model the policy so it can plan, but the decision about
moving money is made here. A prompt injection or a model mistake can at most
produce a refused or pending request, never an unapproved payout.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

from .backend import Store

AUTO_APPROVE_LIMIT_ETB = 1000
LOST_AFTER_DAYS_LATE = 10
CHANGE_OF_MIND_DAYS = 7
ReasonCode = Literal["damaged_item", "wrong_item", "lost_order", "change_of_mind", "double_charge"]


@dataclass(frozen=True)
class RefundDecision:
    outcome: Literal["execute", "needs_approval", "deny"]
    reason: str


def check_refund(store: Store, order: dict, order_id: str, amount: float, reason_code: str) -> RefundDecision:
    if amount <= 0:
        return RefundDecision("deny", "Refund amount must be positive.")
    if reason_code == "double_charge":
        captures = [p for p in store.payments.get(order_id, []) if p["status"] == "captured"]
        if len(captures) < 2:
            return RefundDecision("deny", "No duplicate capture on this order, so this is not a double-charge correction.")
        if amount > captures[-1]["amount_etb"]:
            return RefundDecision("deny", f"A correction can refund at most the duplicate capture ({captures[-1]['amount_etb']} ETB).")
        return RefundDecision("execute", "Duplicate capture correction; no lead approval needed.")

    # Facts the code can check are checked here, whatever the model concluded.
    if reason_code in ("damaged_item", "wrong_item", "change_of_mind") and order["status"] != "delivered":
        return RefundDecision("deny", f"Order status is {order['status']}; {reason_code} refunds need a delivered order.")
    if reason_code == "lost_order":
        late = (store.today - date.fromisoformat(order["promised_date"])).days if order["status"] == "shipped" else 0
        if late < LOST_AFTER_DAYS_LATE:
            return RefundDecision("deny", f"Order is {max(late, 0)} days late; it counts as lost after {LOST_AFTER_DAYS_LATE}.")
    if reason_code == "change_of_mind":
        age = (store.today - date.fromisoformat(order["delivered_date"])).days
        if age > CHANGE_OF_MIND_DAYS:
            return RefundDecision("deny", f"Delivered {age} days ago; change-of-mind returns close after {CHANGE_OF_MIND_DAYS} days.")
        items = sum(i["price_etb"] for i in order["items"])
        if amount > items:
            return RefundDecision("deny", f"Change-of-mind refunds exclude the delivery fee: at most {items} ETB.")

    paid = sum(p["amount_etb"] for p in store.payments.get(order_id, []) if p["status"] == "captured")
    already = sum(r["amount_etb"] for r in store.refunds_for(order_id))
    if amount > paid - already:
        return RefundDecision("deny", f"Amount exceeds what is refundable: paid {paid} ETB, already refunded {already} ETB.")
    if already > 0:
        return RefundDecision("needs_approval", "This order was refunded before; a second refund needs a support lead.")
    if amount > AUTO_APPROVE_LIMIT_ETB:
        return RefundDecision("needs_approval", f"Refunds above {AUTO_APPROVE_LIMIT_ETB} ETB need a support lead.")
    return RefundDecision("execute", "Within the agent's refund limit.")
