"""The tool-use eval's runner, end to end, without a model.

Three things the fast suite cannot show:

- the whole pipeline (runner, harness, real server, grader) scores the reference
  solutions at 100% and leaves the files the report reads;
- a case that hits the wall-clock ceiling takes its server down with it;
- the Anthropic SDK accepts the request the eval builds and the loop reads what
  the SDK returns. For that one the SDK talks to a stub on 127.0.0.1 that plays
  the Messages API; nothing leaves the machine.

Run with:  pytest tests_integration
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from eval.tool_use import harness, reference
from eval.tool_use import run_tool_use as runner

cases = harness.load_cases()


def oracle() -> Any:
    """One model for the whole case file: it recognises the conversation and
    plays that case's reference solution."""
    by_opening = {tuple(m["content"] for m in c["messages"]): c for c in cases}

    async def create_message(**params: Any) -> Any:
        opening = tuple(m["content"] for m in params["messages"] if isinstance(m["content"], str))
        return await reference.reference_model(by_opening[opening])(**params)

    return create_message


def run(tmp_path: Path, deps: runner.Deps, *argv: str) -> tuple[int, str, Path]:
    args = runner.parse_args(["--flow", str(tmp_path / "flow"), "--model", "scripted", *argv])
    flow = runner.Flow.open(args.flow, args.variant)
    err = io.StringIO()
    code = asyncio.run(runner.run_flow(args, {}, deps, flow, err))
    return code, err.getvalue(), Path(flow.vdir)


def rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def own_servers() -> list[str]:
    """umbryn-mcp processes started by this test process and still running."""
    found = subprocess.run(
        ["pgrep", "-P", str(os.getpid()), "-f", "umbryn-mcp"], capture_output=True, text=True
    )
    return found.stdout.split()


def test_the_reference_solutions_score_100_through_the_whole_runner(
    tmp_path: Path, server_command: list[str] | None
) -> None:
    environ = {"TOOL_USE_EVAL_SERVER_BASELINE": " ".join(server_command)} if server_command else {}
    deps = runner.Deps(create_message=oracle(), environ=environ)
    code, err, vdir = run(tmp_path, deps, "--concurrency", "6")
    assert code == 0, err
    assert not (vdir / "errors.jsonl").exists()

    results = rows(vdir / "results.jsonl")
    assert sorted(r["prompt_id"] for r in results) == sorted(c["id"] for c in cases)
    surfaces = set()
    for row in results:
        assert row["grade"]["pass"] == 1, f"{row['prompt_id']}: {row['explanation']['pass']}"
        assert all(value == 1 for value in row["grade"].values()), row["prompt_id"]
        assert (row["status"], row["stop_reason"], row["model"]) == ("ok", "end_turn", "scripted")
        assert row["tags"][0] in harness.CATEGORIES
        assert row["meta"]["why"] and row["meta"]["retries"] == 0
        assert row["meta"]["server"]["name"] == "umbryn-mcp"
        surfaces.add(row["meta"]["server"]["surface_sha"])
        assert row["latency_s"] >= 0 and row["refused"] == 0
        trace = json.loads((vdir / "traces" / f"{row['prompt_id']}_rep0.json").read_text())
        assert trace[0]["role"] == "system"
        assert {turn["role"] for turn in trace} <= {
            "system",
            "user",
            "assistant",
            "tool_call",
            "tool_result",
        }
        assert sum(turn["role"] == "tool_call" for turn in trace) == row["tool_calls"]
    assert len(surfaces) == 1

    assert "server umbryn-mcp" in err
    assert "pass 1.000 (95% CI 0." in err
    assert f"-1.00, {len(cases)} cases, {len(cases)} rows, 0 truncated)" in err
    assert "without the unrecognised category 1.000" in err
    assert "unrecognised 1.000" in err


def test_a_case_cut_off_at_the_ceiling_takes_its_server_down_with_it(
    tmp_path: Path, server_command: list[str] | None
) -> None:
    async def never_answers(**params: Any) -> Any:
        await asyncio.sleep(60)

    environ = {"TOOL_USE_EVAL_SERVER_BASELINE": " ".join(server_command)} if server_command else {}
    deps = runner.Deps(create_message=never_answers, load_cases=lambda: cases[:2], environ=environ)
    code, _, vdir = run(tmp_path, deps, "--timeout-s", "1.5")
    assert code == 1
    assert rows(vdir / "results.jsonl") == []
    errors = rows(vdir / "errors.jsonl")
    assert [e["failure_class"] for e in errors] == ["timeout", "timeout"]
    assert all(1.4 <= e["latency_s"] < 10 for e in errors)
    assert own_servers() == []


def test_the_command_line_refuses_an_unapproved_harness_and_opens_no_socket(
    tmp_path: Path,
) -> None:
    """The real entry point, in its own process, with every socket call reported."""
    flow = tmp_path / "flow"
    flow.mkdir()
    # A copy of the shipped state file, unapproved whatever its owner has done.
    state = json.loads((runner.HERE / "runs" / "_state.json").read_text())
    state.pop("harness_sha", None)
    (flow / "_state.json").write_text(json.dumps(state, indent=2))
    before = (flow / "_state.json").read_text()
    watch = (
        "import runpy, sys\n"
        "def hook(event, args):\n"
        "    if event.startswith('socket.'):\n"
        "        print('SOCKET', event, file=sys.stderr)\n"
        "sys.addaudithook(hook)\n"
        f"sys.argv = [{str(runner.RUNNER)!r}, '--flow', {str(flow)!r}]\n"
        f"runpy.run_path({str(runner.RUNNER)!r}, run_name='__main__')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", watch], capture_output=True, text=True, cwd=tmp_path, timeout=120
    )
    assert done.returncode == 2, done.stderr
    assert "no approved harness sha" in done.stderr
    assert "--approve-harness" in done.stderr
    assert "SOCKET" not in done.stderr
    assert (flow / "_state.json").read_text() == before
    assert sorted(p.name for p in flow.iterdir()) == ["_state.json"]


# --- the SDK, against a stub of the Messages API on 127.0.0.1 ---------------------------
NOTE = "Refund request from riley.park@example.com, invoice 88417."


def message(content: list[dict[str, Any]], stop_reason: str) -> dict[str, Any]:
    return {
        "id": "msg_stub",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 5},
    }


class StubApi:
    """Plays back canned Messages API responses and keeps the requests it got."""

    def __init__(self, *replies: tuple[int, dict[str, Any]]) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                stub.requests.append(
                    {"path": self.path, "headers": dict(self.headers.items()), "body": body}
                )
                status, payload = stub.replies[min(len(stub.requests), len(stub.replies)) - 1]
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    pytest.importorskip("anthropic")
    started: list[StubApi] = []

    def start(*replies: tuple[int, dict[str, Any]]) -> StubApi:
        stub = StubApi(*replies)
        started.append(stub)
        # The SDK reads both from the environment. The key is a placeholder; the
        # base URL keeps every request on this machine.
        monkeypatch.setenv("ANTHROPIC_BASE_URL", stub.url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder-not-a-key")
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        return stub

    yield start
    for stub in started:
        stub.close()


CASE = next(c for c in cases if c["id"] == "scrub-ticket-refund")
OVERLOADED = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
INVALID = {"type": "error", "error": {"type": "invalid_request_error", "message": "bad request"}}
SCRUB = message(
    [
        {"type": "thinking", "thinking": "", "signature": "sig-from-the-api"},
        {"type": "text", "text": "Scrubbing it first."},
        {"type": "tool_use", "id": "toolu_1", "name": "redact", "input": {"text": NOTE}},
    ],
    "tool_use",
)
ANSWER = message([{"type": "text", "text": "Redacted. Nothing was filed."}], "end_turn")


def through_the_sdk(calls: Any | None = None) -> dict[str, Any]:
    """One case through the real loop and server, with the SDK as the model."""

    async def scenario() -> dict[str, Any]:
        client = runner._Anthropic()
        try:
            return await harness.run_case(
                CASE, model=harness.DEFAULT_MODEL, create_message=calls(client) if calls else client
            )
        finally:
            await client.aclose()

    return asyncio.run(scenario())


def test_the_sdk_sends_the_request_the_eval_defines_and_nothing_more(stub_api: Any) -> None:
    api = stub_api((200, SCRUB), (200, ANSWER))
    run = through_the_sdk()

    first, second = (r["body"] for r in api.requests)
    assert api.requests[0]["path"] == "/v1/messages"
    assert set(first) == {"model", "max_tokens", "system", "tools", "messages", "output_config"}
    assert first["model"] == "claude-opus-5-5"
    assert first["max_tokens"] == 16000
    assert first["output_config"] == {"effort": "medium"}
    assert first["system"].startswith(harness.SYSTEM)
    assert [t["name"] for t in first["tools"]] == [
        "redact",
        "restore",
        "detect",
        "create_ticket",
        "send_to_vendor",
    ]
    assert first["messages"] == [{"role": "user", "content": CASE["messages"][0]["content"]}]
    headers = {k.lower() for k in api.requests[0]["headers"]}
    assert "anthropic-beta" not in headers

    # The second request carries the first response back as it came, thinking
    # block and signature included, then every tool result in one user message.
    assert [m["role"] for m in second["messages"]] == ["user", "assistant", "user"]
    echoed = second["messages"][1]["content"]
    assert [b["type"] for b in echoed] == ["thinking", "text", "tool_use"]
    assert echoed[0]["signature"] == "sig-from-the-api"
    assert echoed[2] == {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "redact",
        "input": {"text": NOTE},
    }
    (result,) = second["messages"][2]["content"]
    assert (result["type"], result["tool_use_id"]) == ("tool_result", "toolu_1")
    assert "[EMAIL_ADDRESS_1]" in result["content"]

    # And the loop read what the SDK handed it.
    assert run["model"] == "claude-opus-5-5"
    assert run["stop_reason"] == "end_turn"
    assert run["usage"]["input_tokens"] == 22 and run["usage"]["output_tokens"] == 10
    assert [c["name"] for c in run["calls"]] == ["redact"]
    assert run["final_text"] == "Redacted. Nothing was filed."
    assert harness.grade_case(CASE, run)["grade"]["pass"] == 0  # no ticket was filed


def test_an_overloaded_api_is_retried_by_the_runner_not_inside_the_sdk(stub_api: Any) -> None:
    api = stub_api((529, OVERLOADED), (200, ANSWER))
    sleeps: list[float] = []

    async def no_wait(delay: float) -> None:
        sleeps.append(delay)

    made: list[runner.ModelCalls] = []

    def counted(client: Any) -> runner.ModelCalls:
        made.append(runner.ModelCalls(client, harness.DEFAULT_MODEL, float("inf"), no_wait))
        return made[0]

    run = through_the_sdk(counted)
    # Two requests in all: had the SDK retried on its own there would be more,
    # and the runner's count would be short.
    assert len(api.requests) == 2
    assert made[0].retries == 1 and len(sleeps) == 1
    assert run["final_text"] == "Redacted. Nothing was filed."


def test_a_rejected_request_is_classed_as_an_api_error_and_not_retried(stub_api: Any) -> None:
    import anthropic

    api = stub_api((400, INVALID))
    with pytest.raises(anthropic.BadRequestError) as excinfo:
        through_the_sdk(lambda client: runner.ModelCalls(client, "m", float("inf"), asyncio.sleep))
    assert len(api.requests) == 1
    assert runner.failure_class(excinfo.value) == "api_error"
    assert not runner.is_transient(excinfo.value)


def test_a_model_the_api_substituted_is_caught_on_the_first_response(stub_api: Any) -> None:
    stub_api((200, {**ANSWER, "model": "claude-sonnet-5-5"}))
    with pytest.raises(runner.ServingSubstitution, match="claude-sonnet-5-5"):
        through_the_sdk(
            lambda client: runner.ModelCalls(
                client, harness.DEFAULT_MODEL, float("inf"), asyncio.sleep
            )
        )
