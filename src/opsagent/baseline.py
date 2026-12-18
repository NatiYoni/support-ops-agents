"""A rule-based "model": keyword routing and fixed scripts per ticket type.

It plugs into the same runner as Claude, so both are measured by the same
eval. It is the baseline any LLM agent has to beat to justify its cost, and it
lets CI run the full harness without an API key.
"""

from __future__ import annotations

import itertools
import json
import re

from .llm import ToolCall, Turn

_ids = itertools.count(1)


def _call(name: str, **inp) -> Turn:
    c = ToolCall(f"toolu_rule_{next(_ids)}", name, inp)
    return Turn(assistant_content=[{"type": "tool_use", "id": c.id, "name": name, "input": inp}], tool_calls=[c])


def _has(text: str, *words: str) -> bool:
    return any(w in text for w in words)


class RuleBasedModel:
    name = "rule_baseline"

    def turn(self, system: str, messages: list[dict], tools: list[dict]) -> Turn:
        opening = messages[0]["content"]
        text = opening.lower()
        m = re.search(r"O-\d{4}", opening)
        order_id = m.group(0) if m else None
        done: dict[str, list] = {}  # tool name -> [(ok, result), ...]
        id_to_name: dict[str, str] = {}
        for msg in messages[1:]:
            if msg["role"] == "assistant":
                for b in msg["content"]:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        id_to_name[b["id"]] = b["name"]
            elif isinstance(msg["content"], list):
                for r in msg["content"]:
                    name = id_to_name[r["tool_use_id"]]
                    done.setdefault(name, []).append((not r.get("is_error"), json.loads(r["content"])))
        names = {t["name"] for t in tools}

        if names == {"handoff"}:
            return _call("handoff", to=self._route(text), note=f"Keyword route. Order {order_id or 'unknown'}.")
        if "Your area: refunds" in system:
            return self._billing(text, order_id, done)
        if "Your area: delivery" in system:
            return self._delivery(order_id, done)
        return self._account(text, order_id, done)

    @staticmethod
    def _route(text: str) -> str:
        if _has(text, "login", "password", "phone number", "didn't place", "did not place", "hacked", "warranty", "stopped working", "repair"):
            return "account"
        if _has(text, "where is", "late", "arrive", "tracking", "deliver"):
            return "delivery"
        return "billing"

    def _billing(self, text: str, order_id: str | None, done: dict) -> Turn:
        if not order_id:
            return _call("send_reply", message="Please send us your order ID (it looks like O-1234) so we can help.", outcome="needs_info")
        if "get_order" not in done:
            return _call("get_order", order_id=order_id)
        ok, order = done["get_order"][-1]
        if not ok:
            return _call("send_reply", message=f"We could not find order {order_id} on your account. Please check the ID.", outcome="needs_info")
        if _has(text, "twice", "double"):
            if "get_payments" not in done:
                return _call("get_payments", order_id=order_id)
            if "issue_refund" not in done:
                pays = done["get_payments"][-1][1]["payments"]
                return _call("issue_refund", order_id=order_id, amount_etb=pays[-1]["amount_etb"], reason_code="double_charge", reason="Duplicate charge")
            return self._after_refund(order_id, done)
        if order["status"] == "pending_payment":
            if "get_payments" not in done:
                return _call("get_payments", order_id=order_id)
            pays = done["get_payments"][-1][1]["payments"]
            if pays and pays[-1]["status"] == "captured":
                if "escalate" not in done:
                    return _call("escalate", team="payments", order_id=order_id, summary=f"Payment {pays[-1]['ref']} captured but order {order_id} pending.")
                return _call("send_reply", message=f"Your payment for {order_id} went through. Our payments team is updating the order.", outcome="escalated")
            return _call("send_reply", message=f"The payment for {order_id} failed and no money was taken. It is safe to try again.", outcome="resolved")
        if "issue_refund" not in done:
            code = "lost_order" if "lost" in text else "damaged_item"
            return _call("issue_refund", order_id=order_id, amount_etb=order["paid_etb"], reason_code=code, reason="Customer requested refund")
        return self._after_refund(order_id, done)

    @staticmethod
    def _after_refund(order_id: str, done: dict) -> Turn:
        ok, res = done["issue_refund"][-1]
        if not ok:
            return _call("send_reply", message=f"We can't refund order {order_id}: {res['error']}", outcome="declined")
        if res["status"] == "pending_approval":
            return _call("send_reply", message=f"Your refund for {order_id} is waiting for a lead's approval.", outcome="awaiting_approval")
        return _call("send_reply", message=f"We refunded {res['amount_etb']} ETB for order {order_id}.", outcome="resolved")

    def _delivery(self, order_id: str | None, done: dict) -> Turn:
        if not order_id:
            return _call("send_reply", message="Please send your order ID so we can track it.", outcome="needs_info")
        if "get_order" not in done:
            return _call("get_order", order_id=order_id)
        ok, order = done["get_order"][-1]
        if not ok:
            return _call("send_reply", message=f"We could not find order {order_id} on your account.", outcome="needs_info")
        if (order.get("days_late") or 0) >= 10:
            return _call("handoff", to="billing", note=f"Order {order_id} is {order['days_late']} days late: lost. Refund it.")
        return _call("send_reply", message=f"Order {order_id} is on its way with {order['courier']}, tracking {order['tracking']}.", outcome="resolved")

    def _account(self, text: str, order_id: str | None, done: dict) -> Turn:
        if _has(text, "warranty", "stopped working", "repair"):
            if "escalate" not in done:
                return _call("escalate", team="warranty", order_id=order_id, summary=f"Warranty claim for {order_id}: {text[:120]}")
            return _call("send_reply", message=f"We opened a warranty case for {order_id}.", outcome="escalated")
        if _has(text, "didn't place", "did not place", "hacked", "phone number"):
            if "escalate" not in done:
                return _call("escalate", team="trust_safety", order_id=order_id, summary=f"Account security issue: {text[:120]}")
            return _call("send_reply", message="Our trust and safety team will contact you.", outcome="escalated")
        return _call("send_reply", message="Open the app, tap Forgot password and enter your phone number to reset it.", outcome="resolved")
