import itertools
from collections.abc import Callable

import pytest

from opsagent.backend import Store
from opsagent.llm import ToolCall, Turn

_ids = itertools.count(1)


def calls(*specs: tuple[str, dict]) -> Turn:
    tcs = [ToolCall(f"toolu_t{next(_ids)}", name, inp) for name, inp in specs]
    return Turn(assistant_content=[{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in tcs], tool_calls=tcs)


class Scripted:
    """A fake model that plays back a script: a list of turns, or a function of (system, messages)."""

    name = "scripted"

    def __init__(self, script: list[Turn] | Callable):
        self.script = script
        self.seen: list[tuple[str, list]] = []

    def turn(self, system, messages, tools):
        self.seen.append((system, [t["name"] for t in tools]))
        if callable(self.script):
            return self.script(system, messages)
        return self.script.pop(0)


def route(to: str) -> Turn:
    return calls(("handoff", {"to": to, "note": "routing this ticket"}))


def reply(outcome: str = "resolved", msg: str = "Done for order O-1001.") -> Turn:
    return calls(("send_reply", {"message": msg, "outcome": outcome}))


@pytest.fixture
def store():
    return Store.load()
