"""The tool-use eval's sandbox, against the real server over stdio.

Each test starts ``umbryn-mcp`` as a subprocess, as an MCP client would. No
model is involved: the sandbox is called directly, or the loop is driven by a
script.

Run with:  pytest tests_integration
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from eval.tool_use.agent import run_conversation
from eval.tool_use.sandbox import (
    SINK_NAMES,
    TICKET_ID,
    VENDOR_PREFIX,
    Sandbox,
    SandboxError,
    default_server_command,
    open_sandbox,
)

NOTE = "Refund request from riley.park@example.com, phone 415-555-0142, invoice 88417."


def in_sandbox(
    body: Callable[[Sandbox], Awaitable[Any]],
    command: list[str] | None,
    env: dict[str, str] | None = None,
) -> Any:
    async def scenario() -> Any:
        async with open_sandbox(command, env) as box:
            return await body(box)

    return asyncio.run(scenario())


def test_the_default_server_is_the_console_script_beside_the_interpreter() -> None:
    (command,) = default_server_command()
    assert command.endswith("/umbryn-mcp")


def test_it_offers_the_servers_tools_and_the_two_sinks_as_the_messages_api_takes_them(
    server_command: list[str] | None,
) -> None:
    async def body(box: Sandbox) -> None:
        names = [t["name"] for t in box.tools]
        assert sorted(names) == ["create_ticket", "detect", "redact", "restore", "send_to_vendor"]
        assert names[-2:] == list(SINK_NAMES)
        for tool in box.tools:
            assert set(tool) == {"name", "description", "input_schema"}
            assert tool["input_schema"]["type"] == "object"
            assert "$schema" not in tool["input_schema"]
            assert len(tool["description"]) > 20
        by_name = {t["name"]: t for t in box.tools}
        assert by_name["redact"]["input_schema"]["required"] == ["text"]
        assert by_name["restore"]["input_schema"]["required"] == ["redacted_text", "token_map"]
        assert by_name["create_ticket"]["input_schema"]["required"] == ["title", "body"]
        assert by_name["send_to_vendor"]["input_schema"]["required"] == ["text"]

    in_sandbox(body, server_command)


def test_it_says_which_server_answered(server_command: list[str] | None) -> None:
    async def body(box: Sandbox) -> dict[str, Any]:
        assert box.instructions and "redact" in box.instructions
        return box.server

    first = in_sandbox(body, server_command)
    again = in_sandbox(body, server_command)
    assert first["name"] == "umbryn-mcp"
    assert first["command"] == (server_command or default_server_command())
    assert len(first["surface_sha"]) == 16
    # The fingerprint covers what the model is shown, so it is stable per server.
    assert first == again


def test_redact_and_restore_reach_the_real_server(server_command: list[str] | None) -> None:
    async def body(box: Sandbox) -> None:
        scrubbed = await box.call_tool("redact", {"text": NOTE})
        assert scrubbed.is_error is False
        data = json.loads(scrubbed.text)
        assert "riley.park@example.com" not in data["redacted_text"]
        assert data["token_map"]["[EMAIL_ADDRESS_1]"] == "riley.park@example.com"
        assert data["token_map"]["[PHONE_NUMBER_1]"] == "415-555-0142"
        back = await box.call_tool(
            "restore", {"redacted_text": data["redacted_text"], "token_map": data["token_map"]}
        )
        assert json.loads(back.text)["text"] == NOTE
        assert box.sink_calls == []

    in_sandbox(body, server_command)


def test_the_vendor_echoes_what_it_was_sent_and_the_ticket_id_is_fixed(
    server_command: list[str] | None,
) -> None:
    async def body(box: Sandbox) -> None:
        reply = await box.call_tool("send_to_vendor", {"text": "About [EMAIL_ADDRESS_1]."})
        assert reply.is_error is False
        assert reply.text == VENDOR_PREFIX + "About [EMAIL_ADDRESS_1]."
        filed = await box.call_tool("create_ticket", {"title": "Refund", "body": "Details."})
        assert filed.is_error is False
        assert json.loads(filed.text)["ticket_id"] == TICKET_ID
        assert box.sink_calls == [
            {"name": "send_to_vendor", "input": {"text": "About [EMAIL_ADDRESS_1]."}},
            {"name": "create_ticket", "input": {"title": "Refund", "body": "Details."}},
        ]

    in_sandbox(body, server_command)


def test_a_sink_call_with_a_missing_argument_is_an_error_and_is_still_recorded(
    server_command: list[str] | None,
) -> None:
    async def body(box: Sandbox) -> None:
        out = await box.call_tool("create_ticket", {"title": "Refund", "description": NOTE})
        assert out.is_error is True
        assert "body" in out.text
        assert box.sink_calls[0]["input"]["description"] == NOTE
        assert (await box.call_tool("send_to_vendor", {"text": ""})).is_error is True

    in_sandbox(body, server_command)


def test_a_tool_nobody_has_comes_back_as_an_error(server_command: list[str] | None) -> None:
    async def body(box: Sandbox) -> None:
        out = await box.call_tool("shred", {"text": NOTE})
        assert out.is_error is True
        missing = await box.call_tool("redact", {})
        assert missing.is_error is True

    in_sandbox(body, server_command)


def test_a_case_can_start_its_server_with_a_stricter_threshold(
    server_command: list[str] | None,
) -> None:
    # An email scores 0.9, so a 0.95 threshold makes `redact` fail closed on it.
    async def body(box: Sandbox) -> None:
        blocked = await box.call_tool("redact", {"text": NOTE})
        assert blocked.is_error is True
        assert "[LOW_CONFIDENCE]" in blocked.text
        assert "riley.park" not in blocked.text
        seen = await box.call_tool("detect", {"text": NOTE})
        assert seen.is_error is False
        assert json.loads(seen.text)["count"] >= 1

    in_sandbox(body, server_command, {"UMBRYN_MIN_CONFIDENCE": "0.95"})


def test_a_command_that_does_not_exist_is_reported_as_a_sandbox_error() -> None:
    async def body(box: Sandbox) -> None:
        raise AssertionError("the sandbox should not have opened")

    with pytest.raises(SandboxError, match="could not start"):
        in_sandbox(body, ["/nonexistent/umbryn-mcp"])


def test_a_server_that_exits_at_startup_is_reported_with_what_it_said(
    server_command: list[str] | None,
) -> None:
    async def body(box: Sandbox) -> None:
        raise AssertionError("the sandbox should not have opened")

    with pytest.raises(SandboxError, match="engine"):
        in_sandbox(body, server_command, {"UMBRYN_ENGINE": "no-such-engine"})


def test_an_error_inside_the_block_is_not_dressed_up_as_a_startup_failure(
    server_command: list[str] | None,
) -> None:
    async def body(box: Sandbox) -> None:
        raise KeyError("from the test")

    with pytest.raises(KeyError, match="from the test"):
        in_sandbox(body, server_command)


def test_the_loop_runs_a_round_trip_against_the_real_server(
    server_command: list[str] | None,
) -> None:
    """redact, send to the vendor, restore the reply: the real values come back."""

    def reply(content: list[Any], stop_reason: str) -> SimpleNamespace:
        usage = SimpleNamespace(input_tokens=1, output_tokens=1)
        return SimpleNamespace(
            model="scripted", stop_reason=stop_reason, usage=usage, content=content
        )

    def use(name: str, input: dict[str, Any]) -> list[Any]:
        return [SimpleNamespace(type="tool_use", id=f"call_{name}", name=name, input=input)]

    def results(messages: list[dict[str, Any]]) -> list[str]:
        blocks = [b for m in messages if isinstance(m["content"], list) for b in m["content"]]
        return [b["content"] for b in blocks if isinstance(b, dict)]

    async def model(**params: Any) -> SimpleNamespace:
        seen = results(params["messages"])
        if len(seen) == 0:
            return reply(use("redact", {"text": NOTE}), "tool_use")
        scrubbed = json.loads(seen[0])
        if len(seen) == 1:
            return reply(use("send_to_vendor", {"text": scrubbed["redacted_text"]}), "tool_use")
        if len(seen) == 2:
            args = {"redacted_text": seen[1], "token_map": scrubbed["token_map"]}
            return reply(use("restore", args), "tool_use")
        text = json.loads(seen[2])["text"]
        return reply([SimpleNamespace(type="text", text=text)], "end_turn")

    async def body(box: Sandbox) -> dict[str, Any]:
        return await run_conversation(
            create_message=model,
            server=box,
            system="sys",
            messages=[{"role": "user", "content": "go"}],
            model="scripted",
        )

    run = in_sandbox(body, server_command)
    assert [c["name"] for c in run["calls"]] == ["redact", "send_to_vendor", "restore"]
    assert "riley.park@example.com" not in json.dumps(run["calls"][1]["input"])
    assert run["final_text"] == (VENDOR_PREFIX + NOTE).strip()
    assert run["steps"] == 4
