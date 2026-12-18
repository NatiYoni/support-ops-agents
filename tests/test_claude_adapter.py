from types import SimpleNamespace as NS

from opsagent.llm import ClaudeModel
from opsagent.tools import TOOLS


class FakeMessages:
    def __init__(self):
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return NS(
            content=[
                NS(type="thinking", thinking="", signature="sig"),
                NS(type="text", text="Checking the order."),
                NS(type="tool_use", id="toolu_1", name="get_order", input={"order_id": "O-1001"}),
            ],
            stop_reason="tool_use",
            usage=NS(input_tokens=1000, output_tokens=200),
        )


def test_request_shape_and_parsing():
    fake = FakeMessages()
    m = ClaudeModel(model="claude-opus-5-5", effort="medium", client=NS(beta=NS(messages=fake)))
    turn = m.turn("sys", [{"role": "user", "content": "hi"}], [TOOLS["get_order"].to_api()])
    k = fake.kwargs
    assert k["model"] == "claude-opus-5-5"
    assert k["thinking"] == {"type": "adaptive"}
    assert k["output_config"] == {"effort": "medium"}
    assert k["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in k["betas"]
    assert "tool_choice" not in k  # forced tool choice is not supported on this model
    assert [c.name for c in turn.tool_calls] == ["get_order"]
    # Thinking blocks are kept, unchanged, for the next request.
    assert turn.assistant_content[0].type == "thinking"
    assert turn.cost_usd == (1000 * 4.0 + 200 * 20.0) / 1e6
