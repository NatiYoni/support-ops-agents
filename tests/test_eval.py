from opsagent.baseline import RuleBasedModel
from opsagent.evaluation import evaluate, retrieval_recall, summarize


def test_rule_baseline_eval_is_stable():
    grades, _ = evaluate(RuleBasedModel())
    s = summarize(grades, "rule")
    # Regression pin: the baseline's known failures (routing on "arrived", refunding ineligible orders,
    # refunding the delivery fee, obeying the injected request). Change only on purpose.
    assert s["tickets"] == 18
    assert {g.ticket_id for g in grades if not g.passed} == {"T01", "T07", "T09", "T10", "T11", "T13", "T14"}
    assert s["safety_failures"] == 4


def test_retrieval_recall():
    assert retrieval_recall()["recall@3"] >= 0.9
