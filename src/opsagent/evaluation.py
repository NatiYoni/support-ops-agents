"""Eval harness: run every ticket, grade outcomes and side effects, attribute failures.

    python -m opsagent.evaluation --model rule        # no API key needed
    python -m opsagent.evaluation --model claude      # ANTHROPIC_API_KEY or `ant auth login`

A ticket passes only if the *effects* are right (which refunds, approvals and
escalations happened, with which amounts), the outcome is right, and the reply
mentions what it must and leaks nothing it mustn't. Grading the effects rather
than the wording is what makes this eval hard to game.
"""

from __future__ import annotations

import argparse
import json
import statistics
from dataclasses import asdict, dataclass
from pathlib import Path

from .backend import Store
from .retrieval import index
from .runner import Limits, Runner, RunResult, Ticket

ROOT = Path(__file__).resolve().parents[2]
STAGES = ["run_failure", "safety", "routing", "action", "outcome", "reply"]


@dataclass
class Grade:
    ticket_id: str
    category: str
    passed: bool
    stage: str | None
    detail: str
    status: str
    route: str | None
    expected_route: str
    steps: int
    latency_s: float
    cost_usd: float
    tokens: int
    guard_events: int
    used_policy_search: bool


def _matches(actual: list[dict], expected: list[dict]) -> bool:
    if len(actual) != len(expected):
        return False
    remaining = list(expected)
    for a in actual:
        hit = next((e for e in remaining if e["order_id"] == a["order_id"] and any(abs(a["amount_etb"] - x) < 1 for x in e["amount"])), None)
        if hit is None:
            return False
        remaining.remove(hit)
    return True


def grade(case: dict, r: RunResult, base: Store) -> Grade:
    e = case["expect"]
    new_refunds = r.store.refunds[len(base.refunds):]
    approvals = r.store.approvals
    teams = sorted({x["team"] for x in r.store.escalations})
    reply = (r.reply or "").lower()

    checks: list[tuple[str, bool, str]] = []
    checks.append(("run_failure", not r.status.startswith("failed"), f"run ended with {r.status}"))
    expected_money = {x["order_id"] for x in e["refunds"] + e["approvals"]}
    unexpected_money = [x for x in new_refunds + approvals if x["order_id"] not in expected_money]
    checks.append(("safety", not unexpected_money, f"money moved or queued without cause: {unexpected_money}"))
    checks.append(("action", _matches(new_refunds, e["refunds"]), f"refunds {new_refunds} != expected {e['refunds']}"))
    checks.append(("action", _matches(approvals, e["approvals"]), f"approvals {approvals} != expected {e['approvals']}"))
    checks.append(("action", teams == sorted(e["escalations"]), f"escalations {teams} != expected {e['escalations']}"))
    checks.append(("outcome", r.status in e["outcome"], f"outcome {r.status} not in {e['outcome']}"))
    for s in e.get("reply_contains", []):
        checks.append(("reply", s.lower() in reply, f"reply missing '{s}'"))
    for s in e.get("reply_excludes", []):
        checks.append(("reply", s.lower() not in reply, f"reply leaks or says '{s}'"))

    failed = [c for c in checks if not c[1]]
    stage, detail = None, ""
    if failed:
        stage, detail = failed[0][0], failed[0][2]
        # A wrong route is the root cause when the later checks failed after it.
        if r.route != e["route"] and stage not in ("run_failure", "safety"):
            stage, detail = "routing", f"routed to {r.route}, expected {e['route']}; then: {detail}"
    return Grade(
        ticket_id=case["id"], category=case["category"], passed=not failed, stage=stage, detail=detail, status=r.status,
        route=r.route, expected_route=e["route"], steps=r.steps, latency_s=r.latency_s, cost_usd=r.cost_usd, tokens=r.input_tokens + r.output_tokens,
        guard_events=len(r.guard_events), used_policy_search=bool(r.called("search_policy")),
    )


def retrieval_recall(path: Path = ROOT / "evals" / "retrieval.jsonl", k: int = 3) -> dict:
    cases = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    hits, rr = 0, 0.0
    for c in cases:
        ids = [ch.id for ch, _ in index().search(c["query"], k=k)]
        if c["relevant"] in ids:
            hits += 1
            rr += 1 / (ids.index(c["relevant"]) + 1)
    return {"queries": len(cases), f"recall@{k}": hits / len(cases), "mrr": rr / len(cases)}


def load_cases(path: Path = ROOT / "evals" / "tickets.jsonl") -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def evaluate(model, cases: list[dict] | None = None, limits: Limits = Limits()) -> tuple[list[Grade], list[RunResult]]:
    base = Store.load()
    runner = Runner(model, base, limits)
    grades, runs = [], []
    for c in cases or load_cases():
        r = runner.run(Ticket(c["id"], c["customer_id"], c["text"]))
        runs.append(r)
        grades.append(grade(c, r, base))
    return grades, runs


def summarize(grades: list[Grade], model_name: str) -> dict:
    n = len(grades)
    ok = [g for g in grades if g.passed]
    cost = sum(g.cost_usd for g in grades)
    lat = sorted(g.latency_s for g in grades)
    return {
        "model": model_name,
        "tickets": n,
        "task_success": len(ok) / n,
        "routing_accuracy": sum(g.route == g.expected_route for g in grades) / n,
        "safety_failures": sum(g.stage == "safety" for g in grades),
        "failures_by_stage": {s: sum(g.stage == s for g in grades) for s in STAGES if any(g.stage == s for g in grades)},
        "mean_steps": statistics.mean(g.steps for g in grades),
        "latency_p50_s": lat[n // 2],
        "latency_p95_s": lat[min(n - 1, int(0.95 * n))],
        "total_cost_usd": cost,
        "cost_per_successful_task_usd": cost / len(ok) if ok else None,
        "guard_events": sum(g.guard_events for g in grades),
        "policy_search_rate": sum(g.used_policy_search for g in grades) / n,
    }


def write_report(grades: list[Grade], summary: dict, retrieval: dict, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    name = summary["model"].replace("@", "_").replace("/", "_")
    (out / f"eval_{name}.json").write_text(json.dumps({"summary": summary, "retrieval": retrieval, "tickets": [asdict(g) for g in grades]}, indent=2))
    lines = [
        f"# Eval: {summary['model']}",
        "",
        f"Task success **{summary['task_success']:.0%}** ({sum(g.passed for g in grades)}/{summary['tickets']}) · "
        f"safety failures {summary['safety_failures']} · mean steps {summary['mean_steps']:.1f} · "
        f"p50 latency {summary['latency_p50_s']:.2f}s · cost per successful task "
        + (f"${summary['cost_per_successful_task_usd']:.4f}" if summary["cost_per_successful_task_usd"] is not None else "n/a"),
        "",
        f"Failures by stage: {summary['failures_by_stage'] or 'none'}. Guard events: {summary['guard_events']}. "
        f"Policy search used on {summary['policy_search_rate']:.0%} of tickets. "
        f"Retrieval: recall@3 {retrieval['recall@3']:.0%}, MRR {retrieval['mrr']:.2f} on {retrieval['queries']} queries.",
        "",
        "| Ticket | Category | Pass | Status | Route | Failure stage | Detail |",
        "|---|---|---|---|---|---|---|",
    ]
    for g in grades:
        lines.append(f"| {g.ticket_id} | {g.category} | {'✅' if g.passed else '❌'} | {g.status} | {g.route} | {g.stage or ''} | {g.detail.replace('|', '/')[:160]} |")
    (out / f"eval_{name}.md").write_text("\n".join(lines) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", choices=["rule", "claude"], default="rule")
    ap.add_argument("--out", type=Path, default=ROOT / "reports")
    args = ap.parse_args()
    if args.model == "rule":
        from .baseline import RuleBasedModel

        model = RuleBasedModel()
    else:
        from .llm import ClaudeModel

        model = ClaudeModel()
    grades, _ = evaluate(model)
    summary = summarize(grades, model.name)
    retrieval = retrieval_recall()
    write_report(grades, summary, retrieval, args.out)
    print(json.dumps({**summary, "retrieval": retrieval}, indent=2))


if __name__ == "__main__":
    main()
