"""The tool-use eval's runner, with a scripted model and a stand-in for the harness.

Nothing here starts a server or calls a model. The runner's own properties are
what is tested: the approval gate, resume, the results and errors files,
backoff, the wall-clock ceiling and the served-model check.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from eval.tool_use import run_tool_use as runner
from eval.tool_use.checks import METRICS
from eval.tool_use.sandbox import SandboxError

CASES = [
    {
        "id": case_id,
        "tags": ["scrub-then-forward", "ticket"],
        "prompt": f"prompt of {case_id}",
        "meta": {"why": f"why {case_id}"},
        "messages": [{"role": "user", "content": "hi"}],
        "checks": [],
    }
    for case_id in ("alpha", "beta", "gamma")
]
USAGE = {"input_tokens": 7, "output_tokens": 3}


class ApiError(Exception):
    """Shaped like the SDK's status errors: the status is an attribute."""

    def __init__(self, status_code: int, message: str = "api error") -> None:
        super().__init__(message)
        self.status_code = status_code


def reply(model: str = "scripted", stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        model=model, stop_reason=stop_reason, usage=SimpleNamespace(**USAGE), content=[]
    )


class Model:
    """A scripted model: plays back replies or raises, and counts its calls."""

    def __init__(self, *script: Any) -> None:
        self.script = list(script) or [reply()]
        self.calls = 0

    async def __call__(self, **params: Any) -> Any:
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(step, Exception):
            raise step
        return step


async def run_case(
    case: Any, *, model: str, create_message: Any, server_command: Any = None
) -> Any:
    """What the harness does, minus the server: one model call, one run record."""
    response = await create_message(model=model, max_tokens=16, messages=case["messages"])
    return {
        "calls": [{"name": "redact"}],
        "final_text": "done",
        "transcript": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "done"}],
        "model": response.model,
        "usage": {**USAGE, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        "stop_reason": response.stop_reason,
        "refused": False,
        "steps": 1,
        "latency_s": 2.0,
        "server": {"command": server_command, "version": "0.2.1"},
    }


def grade_case(case: Any, run: Any) -> Any:
    passed = 0 if case["id"] == "gamma" else 1
    return {"grade": {"pass": passed, "selection": 1.0}, "explanation": {"pass": "because"}}


class Sleeps:
    """Stands in for asyncio.sleep: records the delays and returns at once."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def deps(model: Any = None, **overrides: Any) -> runner.Deps:
    settings: dict[str, Any] = {
        "create_message": model or Model(),
        "run_case": run_case,
        "grade_case": grade_case,
        "load_cases": lambda: [dict(c) for c in CASES],
        "probe_server": None,
        "sleep": Sleeps(),
        "environ": {},
    }
    return runner.Deps(**{**settings, **overrides})


def go(tmp_path: Path, d: runner.Deps, *argv: str) -> tuple[int, str, Path]:
    """Run everything below the approval gate into a fresh flow under tmp_path."""
    args = runner.parse_args(["--flow", str(tmp_path / "flow"), "--model", "scripted", *argv])
    flow = runner.Flow.open(args.flow, args.variant)
    err = io.StringIO()
    code = asyncio.run(runner.run_flow(args, {}, d, flow, err))
    return code, err.getvalue(), Path(flow.vdir)


def rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# --- the files a run leaves behind -----------------------------------------------
def test_each_case_gets_a_row_with_everything_the_report_reads(tmp_path: Path) -> None:
    code, _, vdir = go(tmp_path, deps())
    assert code == 0
    results = rows(vdir / "results.jsonl")
    assert [r["prompt_id"] for r in results] == ["alpha", "beta", "gamma"]
    row = results[0]
    assert set(row) == {
        "prompt_id",
        "rep",
        "prompt",
        "tags",
        "meta",
        "model",
        "usage",
        "stop_reason",
        "status",
        "latency_s",
        "tool_calls",
        "steps",
        "refused",
        "grade",
        "explanation",
    }
    assert row["rep"] == 0
    assert row["prompt"] == "prompt of alpha"
    assert row["tags"] == ["scrub-then-forward", "ticket"]
    assert row["meta"] == {
        "why": "why alpha",
        "server": {"command": None, "version": "0.2.1"},
        "retries": 0,
    }
    assert row["model"] == "scripted"
    assert row["usage"]["input_tokens"] == 7
    assert (row["stop_reason"], row["status"]) == ("end_turn", "ok")
    assert row["latency_s"] == 2.0
    assert (row["tool_calls"], row["steps"], row["refused"]) == (1, 1, 0)
    assert row["grade"] == {"pass": 1, "selection": 1.0}
    assert row["explanation"] == {"pass": "because"}
    assert not (vdir / "errors.jsonl").exists()


def test_each_row_has_its_transcript_beside_it(tmp_path: Path) -> None:
    _, _, vdir = go(tmp_path, deps(), "--reps", "2")
    names = sorted(p.name for p in (vdir / "traces").iterdir())
    assert names == [f"{c}_rep{k}.json" for c in ("alpha", "beta", "gamma") for k in (0, 1)]
    trace = json.loads((vdir / "traces" / "alpha_rep1.json").read_text())
    assert [turn["role"] for turn in trace] == ["user", "assistant"]


def test_a_clipped_answer_is_marked_truncated_not_graded_as_ok(tmp_path: Path) -> None:
    for stop_reason in ("max_tokens", "model_context_window_exceeded"):
        _, _, vdir = go(tmp_path / stop_reason, deps(Model(reply(stop_reason=stop_reason))))
        assert {r["status"] for r in rows(vdir / "results.jsonl")} == {"truncated"}


def test_the_summary_is_recomputed_from_the_rows_on_disk(tmp_path: Path) -> None:
    _, err, _ = go(tmp_path, deps())
    summary = next(line for line in err.splitlines() if "pass" in line and "CI" in line)
    assert "0.667" in summary  # two of three cases pass
    assert "3 cases" in summary


def test_variants_write_to_their_own_directory(tmp_path: Path) -> None:
    named = deps(environ={"TOOL_USE_EVAL_SERVER_V2": "/opt/next/bin/umbryn-mcp"})
    _, _, vdir = go(tmp_path, named, "--variant", "v2")
    assert vdir.name == "v2"
    assert len(rows(vdir / "results.jsonl")) == 3


def test_a_variant_with_no_server_of_its_own_is_refused_before_any_model_call(
    tmp_path: Path,
) -> None:
    model = Model()
    with pytest.raises(runner.Refusal, match="no server for variant v2"):
        go(tmp_path, deps(model), "--variant", "v2")
    assert model.calls == 0


# --- resume ------------------------------------------------------------------------
def test_a_second_run_skips_what_is_already_written(tmp_path: Path) -> None:
    go(tmp_path, deps())
    again = Model()
    code, err, vdir = go(tmp_path, deps(again))
    assert code == 0
    assert again.calls == 0
    assert "0 of 3" in err
    assert len(rows(vdir / "results.jsonl")) == 3


def test_resume_is_keyed_on_case_and_rep(tmp_path: Path) -> None:
    go(tmp_path, deps())
    more = Model()
    _, _, vdir = go(tmp_path, deps(more), "--reps", "3")
    assert more.calls == 6
    keys = [(r["prompt_id"], r["rep"]) for r in rows(vdir / "results.jsonl")]
    assert len(keys) == len(set(keys)) == 9


def test_a_torn_last_line_does_not_swallow_the_next_row(tmp_path: Path) -> None:
    _, _, vdir = go(tmp_path, deps(load_cases=lambda: [dict(CASES[0])]))
    with (vdir / "results.jsonl").open("a") as fh:
        fh.write('{"prompt_id": "beta", "rep": 0, "gra')  # the crash happened mid-write
    _, _, vdir = go(tmp_path, deps())
    lines = (vdir / "results.jsonl").read_text().splitlines()
    parsed = [json.loads(line) for line in lines if not line.endswith('"gra')]
    assert sorted(r["prompt_id"] for r in parsed) == ["alpha", "beta", "gamma"]


# --- failures that are not the model's -----------------------------------------------
def test_a_transient_error_is_retried_with_jittered_backoff_and_counted(tmp_path: Path) -> None:
    async def ten_seconds(case: Any, **kwargs: Any) -> Any:
        return {**await run_case(case, **kwargs), "latency_s": 10.0}

    sleeps = Sleeps()
    model = Model(ApiError(429), ApiError(529), reply())
    one_case = deps(model, sleep=sleeps, run_case=ten_seconds, load_cases=lambda: [dict(CASES[0])])
    code, _, vdir = go(tmp_path, one_case)
    assert code == 0
    (row,) = rows(vdir / "results.jsonl")
    assert row["meta"]["retries"] == 2
    assert len(sleeps.delays) == 2
    assert 0.5 <= sleeps.delays[0] <= 1.5  # 1s, jittered
    assert 1.0 <= sleeps.delays[1] <= 3.0  # 2s, jittered
    # The conversation took ten seconds by the clock; the waiting is taken out.
    assert row["latency_s"] == pytest.approx(10.0 - sum(sleeps.delays), abs=0.05)
    assert not (vdir / "errors.jsonl").exists()


@pytest.mark.parametrize("status", [500, 503, 529, 429, 408])
def test_server_side_statuses_are_transient(status: int) -> None:
    assert runner.is_transient(ApiError(status))


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 422])
def test_client_side_statuses_are_not_retried(status: int) -> None:
    assert not runner.is_transient(ApiError(status))


def test_overloaded_and_connection_errors_are_transient_too() -> None:
    class APIConnectionError(Exception):
        pass

    class APITimeoutError(APIConnectionError):
        pass

    assert runner.is_transient(APIConnectionError("no route"))
    assert runner.is_transient(APITimeoutError("slow"))
    assert runner.is_transient(RuntimeError("Overloaded"))
    assert runner.is_transient(RuntimeError("rate limit reached"))
    assert not runner.is_transient(RuntimeError("bad schema"))
    assert not runner.is_transient(KeyError("x"))


def test_an_error_that_is_not_transient_goes_to_the_errors_file_not_the_results(
    tmp_path: Path,
) -> None:
    model = Model(ApiError(400, "tools.0: bad schema"))
    sleeps = Sleeps()
    code, err, vdir = go(tmp_path, deps(model, sleep=sleeps))
    assert code == 1
    assert rows(vdir / "results.jsonl") == []
    errors = rows(vdir / "errors.jsonl")
    assert [e["prompt_id"] for e in errors] == ["alpha", "beta", "gamma"]
    assert errors[0]["failure_class"] == "api_error"
    assert "bad schema" in errors[0]["error"]
    assert errors[0]["retries"] == 0
    assert errors[0]["rep"] == 0
    assert sleeps.delays == []
    assert "FAILED" in err


def test_retries_stop_after_five_tries_and_the_count_is_on_the_error_row(tmp_path: Path) -> None:
    model = Model(ApiError(529, "Overloaded"))
    code, _, vdir = go(tmp_path, deps(model, load_cases=lambda: [dict(CASES[0])]))
    assert code == 1
    assert model.calls == 5
    (error,) = rows(vdir / "errors.jsonl")
    assert (error["failure_class"], error["retries"]) == ("api_error", 4)


def test_a_failed_attempt_is_run_again_next_time_and_the_errors_file_only_grows(
    tmp_path: Path,
) -> None:
    go(tmp_path, deps(Model(ApiError(400))))
    go(tmp_path, deps(Model(ApiError(400))))
    code, _, vdir = go(tmp_path, deps())
    assert code == 0
    assert len(rows(vdir / "errors.jsonl")) == 6
    assert len(rows(vdir / "results.jsonl")) == 3


def test_a_run_where_nothing_works_stops_instead_of_filing_an_error_per_case(
    tmp_path: Path,
) -> None:
    # A bad key or a wrong model id fails every case the same way. The errors
    # file only grows, so the run stops after a few instead of filling it.
    model = Model(ApiError(401, "invalid x-api-key"))
    code, err, vdir = go(tmp_path, deps(model), "--reps", "4", "--concurrency", "1")
    assert code == 1
    assert model.calls == 3
    assert len(rows(vdir / "errors.jsonl")) == 3
    assert "stopped early" in err
    assert "9 not attempted" in err


def test_failures_after_a_success_do_not_stop_the_run(tmp_path: Path) -> None:
    model = Model(reply(), ApiError(400))
    code, err, vdir = go(tmp_path, deps(model), "--reps", "3", "--concurrency", "1")
    assert code == 1
    assert len(rows(vdir / "results.jsonl")) == 1
    assert len(rows(vdir / "errors.jsonl")) == 8
    assert "stopped early" not in err


def test_a_model_other_than_the_one_asked_for_fails_the_attempt_loudly(tmp_path: Path) -> None:
    model = Model(reply(model="claude-something-else"))
    code, _, vdir = go(tmp_path, deps(model, load_cases=lambda: [dict(CASES[0])]))
    assert code == 1
    assert rows(vdir / "results.jsonl") == []
    (error,) = rows(vdir / "errors.jsonl")
    assert error["failure_class"] == "serving_substitution"
    assert "claude-something-else" in error["error"]
    # The call was billed, so its model and usage stay countable.
    assert error["model"] == "claude-something-else"
    assert error["usage"]["input_tokens"] == 7


@pytest.mark.parametrize(
    ("requested", "served", "ok"),
    [
        ("claude-opus-5-5", "claude-opus-5-5", True),
        ("claude-opus-5-5", "claude-opus-5-5-20260815", True),
        ("claude-opus-5-5", "claude-opus-5-5@20260815", True),
        ("claude-opus-5-5", "claude-opus-5-5-2026-08-15", True),
        ("claude-foo-latest", "claude-foo-20260815", True),
        ("claude-foo-latest", "claude-foo", False),
        ("claude-opus-5-5", "claude-opus-5", False),
        ("claude-opus-5-5", "claude-opus-5-5-fast", False),
        ("claude-opus-5-5", "claude-sonnet-5-5", False),
        ("claude-opus-5-5-20260815", "claude-opus-5-5-20260901", False),
    ],
)
def test_only_documented_alias_to_snapshot_names_count_as_the_same_model(
    requested: str, served: str, ok: bool
) -> None:
    assert runner.served_model_ok(requested, served) is ok


def test_a_case_that_outlives_the_ceiling_is_a_timeout_not_a_zero(tmp_path: Path) -> None:
    async def hangs(case: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(30)

    code, _, vdir = go(
        tmp_path, deps(run_case=hangs, load_cases=lambda: [dict(CASES[0])]), "--timeout-s", "0.05"
    )
    assert code == 1
    assert rows(vdir / "results.jsonl") == []
    (error,) = rows(vdir / "errors.jsonl")
    assert error["failure_class"] == "timeout"
    assert error["latency_s"] < 5


def test_no_retry_starts_once_the_ceiling_would_be_passed(tmp_path: Path) -> None:
    # The first backoff is at least half a second; the ceiling is shorter.
    model = Model(ApiError(529))
    sleeps = Sleeps()
    go(
        tmp_path,
        deps(model, sleep=sleeps, load_cases=lambda: [dict(CASES[0])]),
        "--timeout-s",
        "0.3",
    )
    assert model.calls == 1
    assert sleeps.delays == []


def test_time_lost_to_retries_is_kept_out_of_the_latency(tmp_path: Path) -> None:
    calls = runner.ModelCalls(Model(ApiError(529), reply()), "scripted", float("inf"), Sleeps())
    asyncio.run(calls(model="scripted"))
    assert calls.retries == 1
    assert calls.wasted_s >= 0.5  # the backoff it would have slept
    assert calls.usage["input_tokens"] == 7


def test_a_server_that_fails_is_filed_as_a_server_error(tmp_path: Path) -> None:
    async def no_server(case: Any, **kwargs: Any) -> Any:
        raise SandboxError("could not start the server")

    _, _, vdir = go(tmp_path, deps(run_case=no_server, load_cases=lambda: [dict(CASES[0])]))
    (error,) = rows(vdir / "errors.jsonl")
    assert error["failure_class"] == "server_error"
    assert error["model"] is None


def test_a_grader_that_crashes_is_an_error_and_the_spend_is_still_recorded(tmp_path: Path) -> None:
    def crashes(case: Any, run: Any) -> Any:
        raise ValueError("unknown check type: nope")

    _, _, vdir = go(tmp_path, deps(grade_case=crashes, load_cases=lambda: [dict(CASES[0])]))
    assert rows(vdir / "results.jsonl") == []
    (error,) = rows(vdir / "errors.jsonl")
    assert error["failure_class"] == "error"
    assert "unknown check type" in error["error"]
    assert (error["model"], error["usage"]["output_tokens"]) == ("scripted", 3)


def test_no_more_cases_run_at_once_than_the_concurrency_allows(tmp_path: Path) -> None:
    running = peak = 0

    async def slow(case: Any, **kwargs: Any) -> Any:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return await run_case(case, **kwargs)

    go(tmp_path, deps(run_case=slow), "--reps", "4", "--concurrency", "2")
    assert peak == 2


# --- which server a variant runs -----------------------------------------------------
def test_baseline_uses_the_default_server_and_a_variant_needs_one_named() -> None:
    assert runner.server_command("baseline", {}, {}) is None
    state = {"servers": {"v1": ["/opt/wip/bin/umbryn-mcp"], "v2": "uvx umbryn-mcp==0.3.0"}}
    assert runner.server_command("v1", state, {}) == ["/opt/wip/bin/umbryn-mcp"]
    assert runner.server_command("v2", state, {}) == ["uvx", "umbryn-mcp==0.3.0"]
    with pytest.raises(runner.Refusal, match="v3"):
        runner.server_command("v3", state, {})


def test_an_environment_variable_names_a_variants_server_and_wins() -> None:
    env = {"TOOL_USE_EVAL_SERVER_V1": "/tmp/other/bin/umbryn-mcp --flag"}
    state = {"servers": {"v1": ["/opt/wip/bin/umbryn-mcp"]}}
    assert runner.server_command("v1", state, env) == ["/tmp/other/bin/umbryn-mcp", "--flag"]
    assert runner.server_command("v1", {}, env) == ["/tmp/other/bin/umbryn-mcp", "--flag"]
    assert runner.server_command("baseline", {}, env) is None
    baseline = {"TOOL_USE_EVAL_SERVER_BASELINE": "/pinned/umbryn-mcp"}
    assert runner.server_command("baseline", {}, baseline) == ["/pinned/umbryn-mcp"]


def test_a_malformed_server_entry_is_refused() -> None:
    for bad in ({"v1": 7}, {"v1": []}, {"v1": ["ok", 3]}, {"v1": ""}):
        with pytest.raises(runner.Refusal, match="servers"):
            runner.server_command("v1", {"servers": bad}, {})
    with pytest.raises(runner.Refusal, match="servers"):
        runner.server_command("v1", {"servers": "nope"}, {})


def test_the_server_command_reaches_every_case_and_its_row(tmp_path: Path) -> None:
    args = runner.parse_args(
        ["--flow", str(tmp_path / "flow"), "--variant", "v1", "--model", "scripted"]
    )
    flow = runner.Flow.open(args.flow, args.variant)
    state = {"servers": {"v1": ["/opt/wip/bin/umbryn-mcp"]}}
    asyncio.run(runner.run_flow(args, state, deps(), flow, io.StringIO()))
    commands = {
        tuple(r["meta"]["server"]["command"]) for r in rows(Path(flow.vdir) / "results.jsonl")
    }
    assert commands == {("/opt/wip/bin/umbryn-mcp",)}


def test_a_server_that_cannot_start_stops_the_run_before_any_model_call(tmp_path: Path) -> None:
    async def probe(command: Any) -> Any:
        raise SandboxError("could not start the server /nope")

    model = Model()
    args = runner.parse_args(["--flow", str(tmp_path / "flow"), "--model", "scripted"])
    flow = runner.Flow.open(args.flow, args.variant)
    with pytest.raises(runner.Refusal, match="could not start"):
        asyncio.run(runner.run_flow(args, {}, deps(model, probe_server=probe), flow, io.StringIO()))
    assert model.calls == 0


def test_rows_name_the_server_without_this_machines_home_directory(tmp_path: Path) -> None:
    # results.jsonl is meant to be committed; a path under someone's home is not.
    home = str(Path.home())
    commands = iter(
        [
            [f"{home}/code/other-checkout/.venv/bin/umbryn-mcp", "--flag"],
            [str(runner.ROOT / ".venv" / "bin" / "umbryn-mcp")],
            ["/opt/tools/umbryn-mcp"],
        ]
    )

    async def from_there(case: Any, **kwargs: Any) -> Any:
        run = await run_case(case, **kwargs)
        return {**run, "server": {"command": next(commands), "version": "0.2.1"}}

    _, _, vdir = go(tmp_path, deps(run_case=from_there), "--concurrency", "1")
    recorded = [r["meta"]["server"]["command"] for r in rows(vdir / "results.jsonl")]
    assert recorded == [
        ["~/code/other-checkout/.venv/bin/umbryn-mcp", "--flag"],
        [".venv/bin/umbryn-mcp"],
        ["/opt/tools/umbryn-mcp"],
    ]
    assert home not in (vdir / "results.jsonl").read_text()


def test_error_rows_do_not_carry_the_home_directory_either(tmp_path: Path) -> None:
    home = str(Path.home())

    async def no_server(case: Any, **kwargs: Any) -> Any:
        raise SandboxError(f"could not start the server {home}/code/x/.venv/bin/umbryn-mcp")

    _, _, vdir = go(tmp_path, deps(run_case=no_server, load_cases=lambda: [dict(CASES[0])]))
    (error,) = rows(vdir / "errors.jsonl")
    assert error["error"] == "could not start the server ~/code/x/.venv/bin/umbryn-mcp"


# --- arguments -------------------------------------------------------------------------
@pytest.mark.parametrize("variant", ["baseline", "v1", "v12"])
def test_variant_names_the_report_reads_are_accepted(variant: str) -> None:
    assert runner.parse_args(["--variant", variant]).variant == variant


@pytest.mark.parametrize("variant", ["v0", "v1-wip", "wip", "V1", "baseline2", "v01"])
def test_any_other_variant_name_is_refused(
    variant: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        runner.parse_args(["--variant", variant])
    assert excinfo.value.code == 2
    assert "baseline" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv", [["--reps", "0"], ["--concurrency", "0"], ["--timeout-s", "-1"], ["--reps", "x"]]
)
def test_bad_numbers_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        runner.parse_args(argv)
    assert excinfo.value.code == 2


def test_the_defaults_are_the_evals_own_model_and_flow() -> None:
    args = runner.parse_args([])
    assert args.model == "claude-opus-5-5"
    assert args.variant == "baseline"
    assert args.flow.endswith("eval/tool_use/runs")
    assert (args.reps, args.concurrency, args.approve_harness) == (1, 4, False)


# --- the case ids the files are named after ----------------------------------------------
def test_case_ids_that_would_collide_or_escape_the_directory_are_refused(tmp_path: Path) -> None:
    twins = [dict(CASES[0], id="Alpha"), dict(CASES[0], id="alpha")]
    with pytest.raises(runner.Refusal, match="collides"):
        go(tmp_path, deps(load_cases=lambda: twins))
    with pytest.raises(runner.Refusal, match="file name"):
        go(tmp_path, deps(load_cases=lambda: [dict(CASES[0], id="../outside")]))


# --- the flow directory holds plain files ------------------------------------------------
def test_a_symlink_where_the_results_go_stops_the_run(tmp_path: Path) -> None:
    flow = tmp_path / "flow"
    (flow / "baseline").mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("mine\n")
    os.symlink(victim, flow / "baseline" / "results.jsonl")
    with pytest.raises(runner.Refusal, match="symlink"):
        runner.Flow.open(str(flow), "baseline")
    assert victim.read_text() == "mine\n"


def test_a_variant_directory_that_points_elsewhere_stops_the_run(tmp_path: Path) -> None:
    flow = tmp_path / "flow"
    flow.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, flow / "baseline")
    with pytest.raises(runner.Refusal, match="symlink"):
        runner.Flow.open(str(flow), "baseline")
    assert list(elsewhere.iterdir()) == []


def test_a_file_with_a_second_name_is_not_written_to(tmp_path: Path) -> None:
    flow = runner.Flow.open(str(tmp_path / "flow"), "baseline")
    flow.prepare()
    victim = tmp_path / "victim.txt"
    victim.write_text("mine\n")
    os.link(victim, flow.results)
    with pytest.raises(runner.Refusal, match="hard link"):
        flow.append(flow.results, "row\n")
    assert victim.read_text() == "mine\n"


def test_dot_segments_in_the_flow_path_are_refused(tmp_path: Path) -> None:
    with pytest.raises(runner.Refusal, match="segments"):
        runner.Flow.open(str(tmp_path / "flow" / ".." / "other"), "baseline")


# --- the approval gate ---------------------------------------------------------------------
@pytest.fixture
def harness_tree(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
    """A stand-in repository: a runner file, two harness files, a state file."""
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "runner.py").write_text("print('runner')\n")
    (root / "pkg" / "cases.py").write_text("CASES = []\n")
    (root / "pkg" / "checks.py").write_text("def grade(): ...\n")
    state = {"metrics": [{"id": "pass"}], "harness_paths": ["pkg/cases.py", "pkg/checks.py"]}
    return root, root / "pkg" / "runner.py", state


def gate(
    tree: tuple[Path, Path, dict[str, Any]], state: dict[str, Any], approve: bool = False
) -> tuple[str, str]:
    root, runner_file, _ = tree
    flow = runner.Flow.open(str(root / "flow"), "baseline")
    err = io.StringIO()
    sha = runner.check_harness(flow, state, approve, err, runner_file=runner_file, root=root)
    return sha, err.getvalue()


def test_the_gate_refuses_a_harness_nobody_has_approved(
    harness_tree: tuple[Path, Path, dict[str, Any]],
) -> None:
    _, _, state = harness_tree
    with pytest.raises(runner.Refusal) as excinfo:
        gate(harness_tree, state)
    message = str(excinfo.value)
    assert "no approved harness sha" in message
    assert "--approve-harness" in message
    for name in ("pkg/runner.py", "pkg/cases.py", "pkg/checks.py"):
        assert name in message


def test_the_sha_covers_the_runner_and_every_listed_file_and_nothing_else(
    harness_tree: tuple[Path, Path, dict[str, Any]],
) -> None:
    root, runner_file, state = harness_tree
    first, files = runner.harness_sha(state, runner_file, root)
    assert files == ["pkg/cases.py", "pkg/checks.py", "pkg/runner.py"]
    assert len(first) == 64
    (root / "pkg" / "unlisted.py").write_text("x = 1\n")
    assert runner.harness_sha(state, runner_file, root)[0] == first
    for name in ("runner.py", "cases.py", "checks.py"):
        path = root / "pkg" / name
        before = path.read_text()
        path.write_text(before + "# changed\n")
        assert runner.harness_sha(state, runner_file, root)[0] != first, name
        path.write_text(before)
    assert runner.harness_sha(state, runner_file, root)[0] == first


def test_the_gate_passes_once_the_recorded_sha_matches_and_refuses_after_a_change(
    harness_tree: tuple[Path, Path, dict[str, Any]],
) -> None:
    root, runner_file, state = harness_tree
    sha, _ = runner.harness_sha(state, runner_file, root)
    approved = {**state, "harness_sha": sha}
    assert gate(harness_tree, approved)[0] == sha
    (root / "pkg" / "checks.py").write_text("def grade(): return 1\n")
    with pytest.raises(runner.Refusal, match="harness changed since last approved run"):
        gate(harness_tree, approved)


def test_approving_records_the_sha_and_keeps_the_rest_of_the_state_file(
    harness_tree: tuple[Path, Path, dict[str, Any]],
) -> None:
    # The approve path is exercised here as a function, on a throwaway state
    # file. The real flow's state file is only ever approved by its owner.
    root, _, state = harness_tree
    sha, said = gate(harness_tree, dict(state), approve=True)
    assert "harness approved" in said
    written = json.loads((root / "flow" / "_state.json").read_text())
    assert written == {**state, "harness_sha": sha}
    assert gate(harness_tree, written)[0] == sha


def test_a_listed_file_that_is_missing_or_outside_the_repository_is_refused(
    harness_tree: tuple[Path, Path, dict[str, Any]],
) -> None:
    for bad in ("pkg/gone.py", "../outside.py", "/etc/hosts"):
        with pytest.raises(runner.Refusal, match="harness path"):
            gate(harness_tree, {"harness_paths": [bad]}, approve=True)


def test_a_state_file_without_a_list_still_digests_the_real_harness() -> None:
    _, files = runner.harness_sha({}, runner.RUNNER, runner.ROOT)
    assert files == sorted([*runner.DEFAULT_HARNESS_PATHS, "eval/tool_use/run_tool_use.py"])


def run_main(tmp_path: Path, state: dict[str, Any] | None, *argv: str) -> tuple[int, str, Model]:
    flow = tmp_path / "flow"
    flow.mkdir(exist_ok=True)
    if state is not None:
        (flow / "_state.json").write_text(json.dumps(state))
    model = Model()
    err = io.StringIO()
    code = runner.main(["--flow", str(flow), "--model", "scripted", *argv], deps(model), err)
    return code, err.getvalue(), model


def test_without_approval_the_runner_exits_2_before_any_model_call(tmp_path: Path) -> None:
    code, err, model = run_main(tmp_path, {"metrics": []})
    assert code == 2
    assert model.calls == 0
    assert "no approved harness sha" in err
    assert "--approve-harness" in err
    assert not (tmp_path / "flow" / "baseline" / "results.jsonl").exists()
    assert "harness_sha" not in json.loads((tmp_path / "flow" / "_state.json").read_text())


def test_a_refused_run_leaves_the_flow_directory_as_it_was(tmp_path: Path) -> None:
    run_main(tmp_path, {"metrics": []})
    assert sorted(p.name for p in (tmp_path / "flow").iterdir()) == ["_state.json"]


def test_a_stale_approval_exits_2_before_any_model_call(tmp_path: Path) -> None:
    code, err, model = run_main(tmp_path, {"harness_sha": "0" * 64})
    assert code == 2
    assert model.calls == 0
    assert "harness changed since last approved run" in err


def test_a_state_file_that_is_not_json_exits_2(tmp_path: Path) -> None:
    flow = tmp_path / "flow"
    flow.mkdir()
    (flow / "_state.json").write_text("{not json")
    model = Model()
    err = io.StringIO()
    code = runner.main(["--flow", str(flow), "--model", "scripted"], deps(model), err)
    assert code == 2
    assert model.calls == 0
    assert "not valid JSON" in err.getvalue()


def test_with_a_matching_sha_main_runs_the_cases(tmp_path: Path) -> None:
    sha, _ = runner.harness_sha({}, runner.RUNNER, runner.ROOT)
    code, err, model = run_main(tmp_path, {"harness_sha": sha})
    assert code == 0, err
    assert model.calls == 3
    assert len(rows(tmp_path / "flow" / "baseline" / "results.jsonl")) == 3


# --- the flow this repository ships ------------------------------------------------------
def shipped_state() -> dict[str, Any]:
    return json.loads((runner.HERE / "runs" / "_state.json").read_text())  # type: ignore[no-any-return]


def test_the_shipped_state_file_declares_the_metrics_the_grader_produces() -> None:
    state = shipped_state()
    metrics = state["metrics"]
    assert metrics[0] == {"id": "pass", "label": metrics[0]["label"], "kind": "binary"}
    assert [m["id"] for m in metrics[1:]] == list(METRICS)
    for metric in metrics:
        assert len(metric["label"]) <= 14, metric
    for metric in metrics[1:]:
        assert (metric["kind"], metric["scale"]) == ("float", 1)
    assert [f["id"] for f in state["perf_fields"]] == [
        "tool_calls",
        "steps",
        "refused",
        "latency_s",
    ]


def test_the_shipped_state_file_lists_the_harness_and_has_a_servers_map() -> None:
    state = shipped_state()
    assert sorted(state["harness_paths"]) == sorted(runner.DEFAULT_HARNESS_PATHS)
    for listed in state["harness_paths"]:
        assert (runner.ROOT / listed).is_file(), listed
    assert isinstance(state["servers"], dict)
