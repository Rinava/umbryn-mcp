"""The tool-use eval's conversation loop, with a scripted model and an in-memory server.

The loop is the part that talks to the Messages API in a real run. Here the
model is a script and the server is a stub, so the contract is tested without a
subprocess or a network call: what is sent, what is sent back, what is recorded.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from eval.tool_use.agent import ToolOutcome, run_conversation

USAGE = SimpleNamespace(
    input_tokens=10, output_tokens=5, cache_read_input_tokens=2, cache_creation_input_tokens=None
)
TOOLS = [{"name": "redact", "description": "scrub", "input_schema": {"type": "object"}}]


def text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def thinking_block(thinking: str) -> SimpleNamespace:
    return SimpleNamespace(type="thinking", thinking=thinking, signature="sig")


def tool_use(id: str, name: str, input: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=id, name=name, input=input or {})


def response(content: list[Any], stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(model="scripted", stop_reason=stop_reason, usage=USAGE, content=content)


class Script:
    """Plays back fixed responses and keeps what it was sent each time."""

    def __init__(self, *responses: SimpleNamespace) -> None:
        self.responses = list(responses)
        self.seen: list[dict[str, Any]] = []

    async def __call__(self, **params: Any) -> SimpleNamespace:
        # The loop reuses one message list, so keep the list as it was at this call.
        self.seen.append({**params, "messages": list(params["messages"])})
        return self.responses[min(len(self.seen), len(self.responses)) - 1]


class StubServer:
    """Answers every tool call with the tool's name, or an error for `broken`."""

    tools = TOOLS

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, input: dict[str, Any]) -> ToolOutcome:
        self.calls.append((name, input))
        if name == "broken":
            return ToolOutcome(text="it broke", is_error=True)
        return ToolOutcome(text=f"{name} says ok", is_error=False)


def converse(script: Script, server: StubServer | None = None, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("messages", [{"role": "user", "content": "hello"}])
    kwargs.setdefault("system", "sys")
    kwargs.setdefault("model", "scripted")
    return asyncio.run(
        run_conversation(create_message=script, server=server or StubServer(), **kwargs)
    )


def test_parallel_calls_run_and_come_back_in_one_user_message() -> None:
    first = response(
        [tool_use("a", "redact", {"text": "x"}), tool_use("b", "detect"), tool_use("c", "restore")],
        "tool_use",
    )
    script = Script(first, response([text_block("Done.")]))
    server = StubServer()
    run = converse(script, server)

    assert [(c["name"], c["step"]) for c in run["calls"]] == [
        ("redact", 0),
        ("detect", 0),
        ("restore", 0),
    ]
    assert server.calls[0] == ("redact", {"text": "x"})
    assert run["calls"][0] == {
        "name": "redact",
        "input": {"text": "x"},
        "step": 0,
        "result": "redact says ok",
        "is_error": False,
    }
    assert run["final_text"] == "Done."
    assert run["stop_reason"] == "end_turn"
    assert run["steps"] == 2

    sent_back = script.seen[1]["messages"]
    assert [m["role"] for m in sent_back] == ["user", "assistant", "user"]
    results = sent_back[-1]["content"]
    assert [b["type"] for b in results] == ["tool_result"] * 3
    assert [b["tool_use_id"] for b in results] == ["a", "b", "c"]
    assert results[0]["content"] == "redact says ok"
    assert "is_error" not in results[0]


def test_the_assistant_turn_goes_back_exactly_as_it_came() -> None:
    # Thinking blocks carry a signature; the API rejects a turn that was rebuilt.
    first = response(
        [thinking_block("plan"), text_block("Scrubbing."), tool_use("a", "redact")], "tool_use"
    )
    script = Script(first, response([text_block("Done.")]))
    converse(script)
    assert script.seen[1]["messages"][1]["content"] is first.content


def test_the_request_carries_the_settings_and_nothing_else() -> None:
    script = Script(response([text_block("Hi.")]))
    converse(script, system="You are a test.", model="some-model", max_tokens=1234, effort="medium")
    params = script.seen[0]
    assert set(params) == {"model", "max_tokens", "system", "tools", "messages", "output_config"}
    assert params["model"] == "some-model"
    assert params["max_tokens"] == 1234
    assert params["system"] == "You are a test."
    assert params["tools"] == TOOLS
    assert params["output_config"] == {"effort": "medium"}
    assert params["messages"] == [{"role": "user", "content": "hello"}]


def test_effort_is_left_out_when_none_is_given() -> None:
    script = Script(response([text_block("Hi.")]))
    converse(script)
    assert "output_config" not in script.seen[0]


def test_usage_is_summed_over_every_model_call_and_the_served_model_is_kept() -> None:
    script = Script(response([tool_use("a", "redact")], "tool_use"), response([text_block("ok")]))
    run = converse(script)
    assert run["usage"] == {
        "input_tokens": 20,
        "output_tokens": 10,
        "cache_read_input_tokens": 4,
        "cache_creation_input_tokens": 0,
    }
    assert run["model"] == "scripted"
    assert run["refused"] is False


def test_the_transcript_is_one_turn_per_message_tool_call_and_tool_result() -> None:
    history = [
        {"role": "user", "content": "Here is a note."},
        {"role": "assistant", "content": "Noted."},
        {"role": "user", "content": "Scrub it."},
    ]
    first = response(
        [thinking_block("needs redact"), tool_use("a", "redact", {"text": "n"})], "tool_use"
    )
    script = Script(first, response([text_block("Scrubbed.")]))
    run = converse(script, messages=history, system="You are a test.")
    assert [t["role"] for t in run["transcript"]] == [
        "system",
        "user",
        "assistant",
        "user",
        "tool_call",
        "tool_result",
        "assistant",
    ]
    assert run["transcript"][0]["content"] == "You are a test."
    call, result = run["transcript"][4], run["transcript"][5]
    assert call["name"] == "redact"
    assert json.loads(call["content"]) == {"text": "n"}
    assert call["thinking"] == "needs redact"
    assert result == {"role": "tool_result", "name": "redact", "content": "redact says ok"}
    assert "thinking" not in run["transcript"][6]
    assert run["last_user"] == "Scrub it."


def test_a_tool_error_is_recorded_and_reported_back_as_one() -> None:
    script = Script(response([tool_use("a", "broken")], "tool_use"), response([text_block("ok")]))
    run = converse(script)
    assert run["calls"][0]["is_error"] is True
    assert run["calls"][0]["result"] == "it broke"
    assert script.seen[1]["messages"][-1]["content"][0]["is_error"] is True


def test_a_model_that_never_stops_calling_tools_is_cut_off_at_the_step_limit() -> None:
    script = Script(response([tool_use("a", "redact")], "tool_use"))
    run = converse(script, max_steps=3)
    assert run["steps"] == 3
    assert run["stop_reason"] == "max_steps"
    assert len(run["calls"]) == 3
    assert run["final_text"] == ""


def test_a_refusal_ends_the_run_and_its_tool_calls_are_not_executed() -> None:
    script = Script(response([text_block("No."), tool_use("a", "redact")], "refusal"))
    server = StubServer()
    run = converse(script, server)
    assert run["refused"] is True
    assert run["stop_reason"] == "refusal"
    assert run["calls"] == []
    assert server.calls == []
    assert run["final_text"] == "No."


def test_a_clipped_response_keeps_its_stop_reason_and_its_tool_calls_are_not_executed() -> None:
    for stop_reason in ("max_tokens", "model_context_window_exceeded"):
        clipped = response([text_block("I was sayi"), tool_use("a", "redact")], stop_reason)
        server = StubServer()
        run = converse(Script(clipped), server)
        assert run["stop_reason"] == stop_reason
        assert run["refused"] is False
        assert server.calls == []
        assert run["steps"] == 1


def test_a_paused_turn_is_handed_back_unchanged_and_the_run_goes_on() -> None:
    paused = response([text_block("Working")], "pause_turn")
    script = Script(paused, response([text_block("Finished.")]))
    run = converse(script)
    resumed = script.seen[1]["messages"]
    assert [m["role"] for m in resumed] == ["user", "assistant"]
    assert resumed[1]["content"] is paused.content
    assert run["final_text"] == "Finished."
    assert run["steps"] == 2


def test_text_blocks_are_joined_and_text_beside_a_tool_call_is_kept_in_the_transcript() -> None:
    first = response([text_block("Let me scrub that."), tool_use("a", "redact")], "tool_use")
    script = Script(first, response([text_block("One."), text_block("Two.")]))
    run = converse(script)
    assert run["final_text"] == "One.\nTwo."
    roles = [(t["role"], t["content"]) for t in run["transcript"][2:4]]
    assert roles == [("assistant", "Let me scrub that."), ("tool_call", "{}")]


def test_a_response_given_as_plain_dicts_is_read_the_same_way() -> None:
    as_dicts = {
        "model": "scripted",
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 3, "output_tokens": 1},
        "content": [{"type": "tool_use", "id": "a", "name": "redact", "input": {"text": "x"}}],
    }
    script = Script(as_dicts, response([text_block("ok")]))  # type: ignore[arg-type]
    run = converse(script)
    assert run["calls"][0]["input"] == {"text": "x"}
    assert run["usage"]["input_tokens"] == 13
