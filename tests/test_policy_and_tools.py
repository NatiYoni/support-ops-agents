import pytest

from opsagent.policy import check_refund
from opsagent.retrieval import index
from opsagent.tools import TOOLS


def decide(store, order_id, amount, code):
    return check_refund(store, store.orders[order_id], order_id, amount, code).outcome


def test_change_of_mind_window_and_fee(store):
    assert decide(store, "O-1010", 450, "change_of_mind") == "execute"
    assert decide(store, "O-1010", 500, "change_of_mind") == "deny"  # delivery fee not refundable
    assert decide(store, "O-1011", 1800, "change_of_mind") == "deny"  # 20 days after delivery


def test_lost_order_needs_ten_days_late(store):
    assert decide(store, "O-1002", 2220, "lost_order") == "deny"  # 2 days late
    assert decide(store, "O-1003", 2400, "lost_order") == "needs_approval"  # 15 days late, above limit


def test_damage_claim_needs_delivered_order(store):
    assert decide(store, "O-1002", 500, "damaged_item") == "deny"


def test_double_charge_correction(store):
    assert decide(store, "O-1005", 1500, "double_charge") == "execute"  # no approval despite > 1000
    assert decide(store, "O-1001", 850, "double_charge") == "deny"  # only one capture


def test_second_refund_needs_lead(store):
    assert decide(store, "O-1006", 650, "damaged_item") == "deny"  # nothing left to refund
    assert decide(store, "O-1001", 850, "damaged_item") == "execute"
    store.add_refund("O-1001", 300, "partial", "damaged_item")
    assert decide(store, "O-1001", 100, "damaged_item") == "needs_approval"


@pytest.mark.parametrize("tool", list(TOOLS.values()), ids=lambda t: t.name)
def test_schemas_are_strict_compatible(tool):
    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    api = tool.to_api()
    assert api["strict"] is True
    walk(api["input_schema"])


def test_retrieval_finds_refund_approval_rule():
    top = index().search("refund above 1000 needs approval", k=3)
    assert top[0][0].id == "refunds#Approval"
