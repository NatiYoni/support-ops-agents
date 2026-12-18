"""A small web demo: run one ticket through the real runner and return the trace.

    python -m opsagent.web          # http://localhost:8000

With ANTHROPIC_API_KEY set, tickets run on Claude (OPSAGENT_MODEL picks the
model). Without it, the demo falls back to the rule-based baseline, which needs
no key but is a weak keyword router (61% on the eval), so free-text results
show what the guards and the eval catch rather than what Claude does.
Each request starts from a fresh copy of the fixture store, so nothing a
visitor does changes what the next visitor sees.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .baseline import RuleBasedModel
from .runner import Runner, Ticket

MAX_TEXT = 2000
_runner: Runner | None = None


def _get_runner() -> Runner:
    global _runner
    if _runner is None:
        if os.environ.get("ANTHROPIC_API_KEY"):
            from .llm import ClaudeModel

            _runner = Runner(ClaudeModel())
        else:
            _runner = Runner(RuleBasedModel())
    return _runner


def customers() -> dict:
    store = _get_runner().base_store
    return {
        "today": store.today.isoformat(),
        "customers": [
            {"id": cid, "name": c["name"], "orders": [{"id": oid, "status": o["status"], "items": [i["name"] for i in o["items"]], "paid_etb": o["paid_etb"]}
                                                     for oid, o in store.orders.items() if o["customer_id"] == cid]}
            for cid, c in store.customers.items()
        ],
    }


def run_ticket(customer_id: str, text: str) -> dict:
    text = (text or "").strip()[:MAX_TEXT]
    if not text:
        raise ValueError("Write a ticket first.")
    if customer_id not in _get_runner().base_store.customers:
        raise ValueError(f"Unknown customer {customer_id}.")
    r = _get_runner().run(Ticket("T-web", customer_id, text))
    return {
        "model": getattr(_get_runner().model, "name", type(_get_runner().model).__name__),
        "status": r.status,
        "reply": r.reply,
        "route": r.route,
        "agents": r.agents,
        "steps": r.steps,
        "latency_ms": round(r.latency_s * 1000, 1),
        "guard_events": r.guard_events,
        "calls": [asdict(c) for c in r.calls],
        "refunds": r.store.refunds[len(_get_runner().base_store.refunds):],
        "approvals": r.store.approvals,
        "escalations": r.store.escalations,
    }


def handle(method: str, path: str, body: bytes) -> tuple[int, dict]:
    """Shared by the local server and the Vercel function."""
    path = path.split("?", 1)[0].rstrip("/")
    if method == "GET" and path.endswith("/api/customers"):
        return 200, customers()
    if method == "GET" and path.endswith("/api/health"):
        return 200, {"status": "ok"}
    if method == "POST" and path.endswith("/api/run"):
        if len(body) > 10_000:
            return 413, {"error": "Request too large."}
        try:
            data = json.loads(body or b"{}")
            return 200, run_ticket(str(data.get("customer_id", "")), str(data.get("text", "")))
        except (ValueError, json.JSONDecodeError) as e:
            return 400, {"error": str(e)}
    return 404, {"error": "Not found."}


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, payload: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _api(self, method: str) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "POST" else b""
        status, out = handle(method, self.path, body)
        self._send(status, json.dumps(out).encode(), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/"):
            return self._api("GET")
        page = Path(__file__).resolve().parents[2] / "index.html"
        self._send(200, page.read_bytes(), "text/html; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802
        self._api("POST")



def make_vercel_handler(route: str) -> type[BaseHTTPRequestHandler]:
    """Vercel runs one file per route under api/; each passes its own route here."""

    class VercelHandler(BaseHTTPRequestHandler):
        def _go(self, method: str) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "POST" else b""
            status, out = handle(method, route, body)
            payload = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            self._go("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._go("POST")

    return VercelHandler


if __name__ == "__main__":
    print("http://localhost:8000")
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
