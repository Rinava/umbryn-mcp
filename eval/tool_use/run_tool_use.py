#!/usr/bin/env python3
"""Run the tool-use eval: every case in ``cases.py``, against a real umbryn-mcp
server, with a Claude model deciding which tools to call.

Usage:
    python eval/tool_use/run_tool_use.py --reps 3                 # the released server
    python eval/tool_use/run_tool_use.py --variant v1 --reps 3    # another server version

A run writes into ``<flow>/<variant>/``:

- ``results.jsonl``: one row per (case, rep), appended as each case finishes.
- ``traces/<id>_rep<k>.json``: the conversation behind each row.
- ``errors.jsonl``: one row per attempt that never produced something to grade
  (an API error after retries, a timeout, a server that would not start, a model
  other than the one asked for). These never go in ``results.jsonl``, so a
  re-run picks them up again; the file only grows.

Re-running the same command resumes: (case, rep) pairs that already have a row
are skipped.

The runner refuses to start (exit 2, before any model call) until a person has
passed ``--approve-harness`` once, and again after any change to this file or
to the files listed under ``harness_paths`` in ``<flow>/_state.json``. That flag
records a sha256 of those files. It is a change detector for whoever owns the
eval, not a security boundary.

Which server a variant runs is set in ``_state.json`` under ``servers`` (variant
-> command), or by the environment variable ``TOOL_USE_EVAL_SERVER_<VARIANT>``,
for example ``TOOL_USE_EVAL_SERVER_V1=/path/to/other/checkout/.venv/bin/umbryn-mcp``.
``baseline`` defaults to the ``umbryn-mcp`` console script beside this interpreter.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import hashlib
import importlib.util
import json
import math
import os
import random
import re
import shlex
import stat
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RUNNER = HERE / "run_tool_use.py"

if __package__ in (None, ""):
    # Run as a script: the imports below need the repository root, and this
    # directory must not shadow them.
    sys.path[:] = [str(ROOT), *(p for p in sys.path if Path(p or ".").resolve() != HERE)]

from eval.tool_use import harness  # noqa: E402
from eval.tool_use.agent import USAGE_KEYS, CreateMessage  # noqa: E402
from eval.tool_use.sandbox import SandboxError, open_sandbox  # noqa: E402

#: Digested when ``_state.json`` has no ``harness_paths`` of its own, so that a
#: fresh flow directory cannot be approved over the runner file alone.
DEFAULT_HARNESS_PATHS = (
    "eval/tool_use/agent.py",
    "eval/tool_use/cases.py",
    "eval/tool_use/checks.py",
    "eval/tool_use/harness.py",
    "eval/tool_use/sandbox.py",
)

SERVER_ENV_PREFIX = "TOOL_USE_EVAL_SERVER_"
VARIANT = re.compile(r"baseline|v[1-9]\d*")
CASE_ID = re.compile(r"[\w.-]{1,129}")
TRUNCATED = frozenset({"max_tokens", "model_context_window_exceeded"})
MAX_TRIES = 5
PROGRESS_EVERY_S = 30.0
#: A run whose first attempts all fail (a bad key, a wrong model id, a server
#: that will not start) stops after this many. errors.jsonl only grows, and one
#: row per case would bury the failures that matter.
GIVE_UP_AFTER = 3


class Refusal(Exception):
    """The runner will not start, or will not go on. Printed as it is; exit 2
    before the first case, exit 1 after."""


class CaseTimeout(Exception):
    """The case's wall-clock ceiling passed."""

    failure_class = "timeout"


class ServingSubstitution(Exception):
    """A response was served by a model other than the one asked for."""

    failure_class = "serving_substitution"


# --- what goes to the terminal ---------------------------------------------------
# Lines printed here can carry bytes a model wrote (error text that echoes its
# output). Escape sequences and control characters are stripped so they cannot
# retitle the terminal or forge a line.
_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-_]")
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


def _say(err: TextIO, text: str) -> None:
    print(_CONTROL.sub("", _ESCAPES.sub("", str(text))), file=err, flush=True)


# --- the flow directory ------------------------------------------------------------
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _is_symlink(path: str) -> bool:
    # Only "no such entry" reads as absent. A guard that cannot tell must refuse,
    # so any other lstat failure is raised.
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


class Flow:
    """The directory a run writes into, opened so that nothing in it is followed.

    A results file is appended to on every run, and a run can go unattended. A
    symlink or a second hard link planted where a file is expected would send
    those writes somewhere else, so every open refuses both, and every path has
    to resolve inside the flow directory.
    """

    def __init__(self, root: str, variant: str) -> None:
        self.root = root
        self.vdir = os.path.join(root, variant)
        self.traces = os.path.join(self.vdir, "traces")
        self.results = os.path.join(self.vdir, "results.jsonl")
        self.errors = os.path.join(self.vdir, "errors.jsonl")
        self.progress = os.path.join(self.vdir, "progress.txt")
        self.state_path = os.path.join(root, "_state.json")
        self.started = False
        self._real = ""

    @classmethod
    def open(cls, root: str, variant: str) -> Flow:
        """Check every output path. Nothing is created under the flow directory
        until :meth:`prepare`, so a refused run leaves it as it was."""
        root = root.rstrip("/") or "/"
        segments = root.split("/")
        if any(segment in (".", "..") for segment in segments):
            raise Refusal(f"refusing to run: --flow must not contain '.' or '..' segments: {root}")
        flow = cls(root, variant)
        outputs = (root, flow.vdir, flow.traces, flow.results, flow.errors, flow.progress)
        for path in (*outputs, flow.state_path):
            if _is_symlink(path):
                raise Refusal(
                    f"refusing to run: {path} is a symlink (the flow directory must hold "
                    "regular files)"
                )
        if not os.path.isabs(root):
            # A relative path is walked from here, so a link planted at an
            # ancestor cannot move the whole flow. An absolute path is the
            # caller's own choice and is not walked (/tmp is a link on macOS).
            walked = ""
            for segment in [s for s in segments if s][:-1]:
                walked = os.path.join(walked, segment)
                if _is_symlink(walked):
                    raise Refusal(f"refusing to run: {walked} is a symlink (ancestor of --flow)")
        os.makedirs(root, exist_ok=True)
        flow._real = os.path.realpath(root)
        return flow

    def prepare(self) -> None:
        """Create the variant's directories. Called once the run may go ahead."""
        self._mkdir(self.traces)

    def _inside(self, directory: str, what: str) -> None:
        real = os.path.realpath(directory)
        if real != self._real and not real.startswith(self._real + os.sep):
            raise Refusal(f"refusing to {what}: {directory} resolves outside the flow directory")

    def _mkdir(self, directory: str) -> None:
        if _is_symlink(directory):
            raise Refusal(f"refusing to use symlinked directory: {directory}")
        os.makedirs(directory, exist_ok=True)
        self._inside(directory, "create directory")

    def _open(self, path: str, flags: int) -> int:
        parent = os.path.dirname(path)
        if _is_symlink(parent):
            raise Refusal(f"refusing to open through symlinked directory: {parent}")
        self._inside(parent, "open")
        if not _NOFOLLOW and _is_symlink(path):
            raise Refusal(f"refusing to open through symlink: {path}")
        try:
            fd = os.open(path, flags | _NOFOLLOW, 0o644)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise Refusal(f"refusing to open through symlink: {path}") from exc
            raise
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            os.close(fd)
            if info.st_nlink > 1:
                raise Refusal(
                    f"refusing to use {path}: it has a second hard link (another name for "
                    "the same file)"
                )
            raise Refusal(f"refusing to use non-regular file: {path}")
        return fd

    @staticmethod
    def _write_all(fd: int, text: str) -> None:
        data = text.encode()
        while data:
            data = data[os.write(fd, data) :]

    def read(self, path: str) -> str | None:
        """The file's text, or None when there is no such file."""
        try:
            fd = self._open(path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, encoding="utf-8") as fh:
            return fh.read()

    def write(self, path: str, text: str) -> None:
        # Truncated only after the checks in _open, so a refused file keeps its bytes.
        fd = self._open(path, os.O_WRONLY | os.O_CREAT)
        try:
            os.ftruncate(fd, 0)
            self._write_all(fd, text)
        finally:
            os.close(fd)

    def append(self, path: str, text: str) -> None:
        fd = self._open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        try:
            self._write_all(fd, text)
        finally:
            os.close(fd)


# --- the approval gate ---------------------------------------------------------------
def harness_sha(
    state: Mapping[str, Any], runner_file: Path = RUNNER, root: Path = ROOT
) -> tuple[str, list[str]]:
    """sha256 over the runner file and every path in ``harness_paths``.

    Paths are relative to the repository root, wherever the runner is started
    from. Returns the digest and the files it covers. A listed file that is
    missing or outside the repository is refused: a digest that silently skips
    a file would approve less than it says.
    """
    listed = state.get("harness_paths", DEFAULT_HARNESS_PATHS)
    if not isinstance(listed, (list, tuple)) or not all(isinstance(p, str) for p in listed):
        raise Refusal("refusing to run: harness_paths in _state.json must be a list of paths")
    root = root.resolve()
    files: dict[str, Path] = {}
    for given in [str(runner_file), *listed]:
        path = (root / given).resolve()
        try:
            files[path.relative_to(root).as_posix()] = path
        except ValueError:
            raise Refusal(
                f"refusing to run: harness path '{given}' is outside the repository"
            ) from None
    digest = hashlib.sha256()
    for name in sorted(files):
        try:
            data = files[name].read_bytes()
        except OSError as exc:
            raise Refusal(
                f"refusing to run: harness path '{name}' is not readable ({type(exc).__name__})"
            ) from exc
        digest.update(name.encode() + b"\0" + data + b"\0")
    return digest.hexdigest(), sorted(files)


def check_harness(
    flow: Flow,
    state: dict[str, Any],
    approve: bool,
    err: TextIO,
    *,
    runner_file: Path = RUNNER,
    root: Path = ROOT,
) -> str:
    """Refuse to go on unless the harness is the one a person last approved.

    With ``approve``, record the current sha in the state file instead. That
    write is the only one the runner ever makes to ``_state.json``.

    What this catches is a change to the harness reaching a run unreviewed. The
    sha, the path list and this file all live where anyone who can edit the
    repository can edit them, and installed dependencies are not digested.
    """
    sha, files = harness_sha(state, runner_file, root)
    approved = state.get("harness_sha")
    if approved == sha:
        return sha
    if approve:
        state["harness_sha"] = sha
        flow.write(flow.state_path, json.dumps(state, indent=2) + "\n")
        _say(err, "note: installed dependency versions are outside the harness sha")
        _say(
            err,
            f"harness approved: sha256 {sha[:12]} over {len(files)} file(s) recorded in "
            f"{flow.state_path}",
        )
        return sha
    if approved is None:
        raise Refusal(
            f"no approved harness sha in {flow.state_path} (computed {sha[:12]} over: "
            f"{', '.join(files)}).\n"
            "Review the harness, then run once with --approve-harness to record it."
        )
    raise Refusal(
        f"harness changed since last approved run (files: {', '.join(files)}); approved "
        f"{str(approved)[:12]}, now {sha[:12]}.\n"
        "Re-run with --approve-harness after reviewing the diff."
    )


# --- which server a variant runs -------------------------------------------------------
def server_command(
    variant: str, state: Mapping[str, Any], environ: Mapping[str, str]
) -> list[str] | None:
    """The command of the server ``variant`` runs against; None is the default one.

    ``TOOL_USE_EVAL_SERVER_<VARIANT>`` wins over ``servers`` in ``_state.json``.
    Only ``baseline`` may fall back to the default: a variant with no server of
    its own would be the baseline run again under another name.
    """
    from_env = environ.get(f"{SERVER_ENV_PREFIX}{variant.upper()}", "").strip()
    if from_env:
        return shlex.split(from_env)
    servers = state.get("servers", {})
    if not isinstance(servers, Mapping):
        raise Refusal("refusing to run: servers in _state.json must map a variant to a command")
    configured = servers.get(variant)
    if configured is None:
        if variant == "baseline":
            return None
        raise Refusal(
            f"refusing to run: no server for variant {variant}. Add servers.{variant} to "
            f"_state.json or set {SERVER_ENV_PREFIX}{variant.upper()}."
        )
    command = shlex.split(configured) if isinstance(configured, str) else configured
    if not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command):
        raise Refusal(
            f"refusing to run: servers.{variant} in _state.json must be a command line or a "
            "list of strings"
        )
    return list(command)


def _portable(text: str) -> str:
    """``text`` without this machine's home directory in it.

    Rows are meant to be committed. A server inside this repository is named
    relative to it, anything else under the home directory with ``~``.
    """
    home = str(Path.home())
    if home == os.sep:
        return text
    return text.replace(f"{ROOT}{os.sep}", "").replace(home, "~")


def _server_for_row(server: Any) -> Any:
    if not isinstance(server, Mapping) or not isinstance(server.get("command"), list):
        return server
    return {**server, "command": [_portable(str(part)) for part in server["command"]]}


async def probe_server(command: Sequence[str] | None) -> dict[str, Any]:
    """Start the server once and say what answered, before anything is spent."""
    async with open_sandbox(command) as box:
        return box.server


# --- one attempt's calls to the model ----------------------------------------------------
def _status_of(exc: BaseException) -> int | None:
    for holder in (exc, getattr(exc, "response", None)):
        for name in ("status_code", "status"):
            value = getattr(holder, name, None)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _is_connection_error(exc: BaseException) -> bool:
    # By name, so that the SDK is only imported when a real run needs it.
    names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(names & {"APIConnectionError", "APITimeoutError"})


def is_transient(exc: BaseException) -> bool:
    """Worth another try: rate limits, overload, server-side and connection errors."""
    status = _status_of(exc)
    if status is not None:
        return status in (408, 429) or 500 <= status < 600
    if _is_connection_error(exc):
        return True
    return re.search(r"overloaded|rate.?limit", str(exc), re.IGNORECASE) is not None


def failure_class(exc: BaseException) -> str:
    named = getattr(exc, "failure_class", None)
    if isinstance(named, str):
        return named
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    if _status_of(exc) is not None or _is_connection_error(exc):
        return "api_error"
    return "error"


def served_model_ok(requested: str, served: str) -> bool:
    """Whether ``served`` is ``requested`` or a documented snapshot of that alias.

    ``foo``, ``foo-latest`` and ``foo-0`` may be served as ``foo-20250101``,
    ``foo@20250101`` or ``foo-2025-01-01``. Anything else fails: another
    snapshot of a pinned id, a sibling model, or the bare base id.
    """
    if served == requested:
        return True
    base = re.sub(r"-latest$|-0$", "", requested)
    if not served.startswith(base):
        return False
    return re.fullmatch(r"[-@](\d{8}|\d{4}-\d{2}-\d{2})", served[len(base) :]) is not None


def _field(obj: Any, name: str) -> Any:
    """A response field, whether the response is an SDK object or a plain dict."""
    return obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)


class ModelCalls:
    """The model, as one attempt at one case reaches it.

    Each call is retried on a transient error with jittered exponential backoff,
    never past the case's deadline. Every response is added to the bill and its
    ``model`` is checked against the one asked for, so a substituted model fails
    at the first response instead of after the whole conversation.
    """

    def __init__(
        self,
        create: CreateMessage,
        requested: str,
        deadline: float,
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self._create = create
        self._requested = requested
        self._deadline = deadline
        self._sleep = sleep
        self.retries = 0
        #: Seconds spent on attempts that failed and on waiting to retry. Kept out
        #: of ``latency_s``, so a variant that hit more rate limits is not slower.
        self.wasted_s = 0.0
        self.usage = dict.fromkeys(USAGE_KEYS, 0)
        self.served: str | None = None

    async def __call__(self, **params: Any) -> Any:
        attempt = 0
        while True:
            # Checked before every attempt: once the ceiling has passed, an
            # abandoned conversation must not issue another call.
            if time.monotonic() >= self._deadline:
                raise CaseTimeout("wall-clock ceiling passed before the next model call")
            started = time.monotonic()
            try:
                response = await self._create(**params)
            except Exception as exc:
                self.wasted_s += time.monotonic() - started
                if not is_transient(exc) or attempt >= MAX_TRIES - 1:
                    raise
                delay = min(60.0, 2.0**attempt) * (0.5 + random.random())
                if time.monotonic() + delay >= self._deadline:
                    raise
                self.retries += 1
                attempt += 1
                await self._sleep(delay)
                self.wasted_s += delay
                continue
            self._bill(response)
            return response

    def _bill(self, response: Any) -> None:
        usage = _field(response, "usage")
        for key in USAGE_KEYS:
            self.usage[key] += _field(usage, key) or 0
        served = _field(response, "model")
        if served:
            self.served = served
            if not served_model_ok(self._requested, served):
                raise ServingSubstitution(f"served model {served} != requested {self._requested}")


class _Anthropic:
    """The Messages API through the SDK. The client is made on first use, so a
    missing key is reported by the first case and not before the checks have run.

    The SDK's own retries are off: every retry is the runner's, and is counted.
    No server-side fallback model is asked for, so a refusal stays a refusal.
    """

    def __init__(self) -> None:
        self._client: Any = None

    @staticmethod
    def require() -> None:
        if importlib.util.find_spec("anthropic") is None:
            raise Refusal(
                'refusing to run: the anthropic package is not installed (pip install -e ".[eval]")'
            )

    async def __call__(self, **params: Any) -> Any:
        if self._client is None:
            import anthropic

            self._client = anthropic.AsyncAnthropic(max_retries=0)
        return await self._client.messages.create(**params)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()


# --- the run ---------------------------------------------------------------------------
@dataclass
class Deps:
    """What a run is made of. The defaults are the real thing; tests swap parts."""

    #: The model. None means the Messages API through the Anthropic SDK.
    create_message: CreateMessage | None = None
    run_case: Callable[..., Awaitable[dict[str, Any]]] = harness.run_case
    grade_case: Callable[[Any, Any], dict[str, Any]] = harness.grade_case
    load_cases: Callable[[], list[dict[str, Any]]] = harness.load_cases
    probe_server: Callable[[Sequence[str] | None], Awaitable[dict[str, Any]]] | None = probe_server
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)


def _check_ids(cases: Sequence[Mapping[str, Any]], state: Mapping[str, Any]) -> None:
    """Refuse ids that cannot name a file or that collide, before anything is spent."""
    seen: dict[str, str] = {}
    for case in cases:
        case_id = str(case["id"])
        if not CASE_ID.fullmatch(case_id) or case_id in (".", ".."):
            raise Refusal(f"refusing to run: case id '{case_id}' cannot be used as a file name")
        # Lowered, because macOS and Windows file systems fold case.
        twin = seen.get(case_id.lower())
        if twin is not None:
            raise Refusal(f"refusing to run: case id '{case_id}' collides with '{twin}'")
        seen[case_id.lower()] = case_id
    known = {str(case["id"]) for case in cases}
    for split in ("train_ids", "val_ids", "test_ids"):
        ids = state.get(split)
        if ids is None:
            continue
        if not isinstance(ids, list):
            raise Refusal(f"refusing to run: {split} in _state.json must be a list of ids")
        for split_id in map(str, ids):
            if split_id not in known and not CASE_ID.fullmatch(split_id):
                raise Refusal(f"refusing to run: split id '{split_id}' can never match a row")


def _rows(text: str | None) -> list[dict[str, Any]]:
    rows = []
    for line in (text or "").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _wilson(p: float, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def _mean_by_case(rows: Sequence[Mapping[str, Any]], metric: str) -> list[float]:
    """Per case, the mean of ``metric`` over the reps that scored it."""
    by_case: dict[str, list[float]] = {}
    for row in rows:
        value = (row.get("grade") or {}).get(metric)
        if isinstance(value, (int, float)):
            by_case.setdefault(str(row.get("prompt_id")), []).append(float(value))
    return [sum(values) / len(values) for values in by_case.values()]


def summarise(variant: str, rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """The headline, recomputed from the rows on disk: per case over its reps,
    then over cases, as the report builders do. Truncated rows are counted and
    left out of the means."""
    scored = [r for r in rows if r.get("status") == "ok"]
    passes = _mean_by_case(scored, "pass")
    if not passes:
        return [f"[{variant}] no scored rows yet"]
    rate = sum(passes) / len(passes)
    low, high = _wilson(rate, len(passes))
    without = _mean_by_case([r for r in scored if "unrecognised" not in r.get("tags", [])], "pass")
    headline = (
        f"[{variant}] pass {rate:.3f} (95% CI {low:.2f}-{high:.2f}, {len(passes)} cases, "
        f"{len(scored)} rows, {len(rows) - len(scored)} truncated)"
    )
    if without and len(without) != len(passes):
        rest = sum(without) / len(without)
        headline += f"; without the unrecognised category {rest:.3f} ({len(without)} cases)"
    metrics = []
    for metric in ("no_leak", "selection", "arguments", "answer", "unrecognised"):
        values = _mean_by_case(scored, metric)
        if values:
            metrics.append(f"{metric} {sum(values) / len(values):.3f}")
    return [headline, f"[{variant}] " + " | ".join(metrics)] if metrics else [headline]


async def run_flow(
    args: argparse.Namespace, state: Mapping[str, Any], deps: Deps, flow: Flow, err: TextIO
) -> int:
    """Run every (case, rep) that has no row yet. Returns the exit code."""
    variant = args.variant
    command = server_command(variant, state, deps.environ)
    cases = deps.load_cases()
    _check_ids(cases, state)
    flow.prepare()

    done = {(str(r.get("prompt_id")), r.get("rep")) for r in _rows(flow.read(flow.results))}
    tasks = [(c, rep) for c in cases for rep in range(args.reps) if (str(c["id"]), rep) not in done]
    _say(err, f"[{variant}] {len(tasks)} of {len(cases) * args.reps} (case, rep) to run")

    client: _Anthropic | None = None
    create = deps.create_message
    if tasks and create is None:
        _Anthropic.require()
        client = _Anthropic()
        create = client
    if tasks and deps.probe_server is not None:
        try:
            server = await deps.probe_server(command)
        except SandboxError as exc:
            raise Refusal(f"refusing to run: {exc}") from exc
        _say(
            err,
            f"[{variant}] server {server.get('name')} {server.get('version')}, tool surface "
            f"{server.get('surface_sha')}: {' '.join(server.get('command') or [])}",
        )

    # A crash can leave a last line with no newline. The next append would merge
    # two rows into one unreadable line, so the fragment is closed off first.
    for path in (flow.results, flow.errors):
        tail = flow.read(path)
        if tail and not tail.endswith("\n"):
            flow.append(path, "\n")

    ok = failed = 0
    gave_up = False
    began = time.monotonic()

    def progress() -> None:
        finished, elapsed = ok + failed, time.monotonic() - began
        line = (
            f"[{variant}] {finished}/{len(tasks)} done ({ok} ok, {failed} failed), "
            f"{round(elapsed)}s elapsed"
        )
        if 0 < finished < len(tasks):
            line += f", ~{round(elapsed / finished * (len(tasks) - finished))}s left"
        _say(err, line)
        flow.write(flow.progress, line + "\n")

    async def attempt(case: Mapping[str, Any], rep: int) -> None:
        nonlocal ok, failed, gave_up
        assert create is not None
        case_id = str(case["id"])
        started = time.monotonic()
        ceiling = args.timeout_s
        deadline = started + ceiling if ceiling > 0 else math.inf
        calls = ModelCalls(create, args.model, deadline, deps.sleep)
        row_written = False

        async def run_and_grade() -> tuple[dict[str, Any], dict[str, Any]]:
            run = await deps.run_case(
                case, model=args.model, create_message=calls, server_command=command
            )
            return run, deps.grade_case(case, run)

        try:
            # One ceiling over the whole case, so a hung stream cannot hold the slot.
            if ceiling > 0:
                run, graded = await asyncio.wait_for(run_and_grade(), ceiling)
            else:
                run, graded = await run_and_grade()
            elapsed = run.get("latency_s", time.monotonic() - started)
            row = {
                "prompt_id": case_id,
                "rep": rep,
                "prompt": case.get("prompt", case_id),
                "tags": case.get("tags", []),
                "meta": {
                    **case.get("meta", {}),
                    "server": _server_for_row(run.get("server")),
                    "retries": calls.retries,
                },
                "model": run["model"],
                "usage": run["usage"],
                "stop_reason": run["stop_reason"],
                # A clipped answer is counted and shown, but kept out of the means.
                "status": "truncated" if run["stop_reason"] in TRUNCATED else "ok",
                "latency_s": round(max(0.0, elapsed - calls.wasted_s), 3),
                **harness.perf_from(run),
                "grade": graded["grade"],
                "explanation": graded["explanation"],
            }
            flow.append(flow.results, json.dumps(row) + "\n")
            row_written = True
            trace = os.path.join(flow.traces, f"{case_id}_rep{rep}.json")
            flow.write(trace, json.dumps(run["transcript"], indent=2))
            ok += 1
        except Refusal:
            raise
        except Exception as exc:  # noqa: BLE001 - every failed attempt is recorded, whatever it was
            failed += 1
            if row_written:
                # The attempt is scored; an error row would count its usage twice.
                _say(err, f"  [{variant}] {case_id} rep{rep} scored, but its trace failed: {exc}")
                return
            timed_out = isinstance(exc, asyncio.TimeoutError)
            said = f"exceeded the {ceiling}s wall-clock ceiling" if timed_out else str(exc)
            said = _portable(said)
            error = {
                "prompt_id": case_id,
                "rep": rep,
                "failure_class": failure_class(exc),
                "error": (said or type(exc).__name__)[:2000],
                "retries": calls.retries,
                # Billed spend on a failed attempt is still spend.
                "model": calls.served,
                "usage": calls.usage if calls.served else None,
                "latency_s": round(time.monotonic() - started, 3),
            }
            # Failed attempts must not take the (case, rep) slot in results.jsonl,
            # or resume would never run them again.
            flow.append(flow.errors, json.dumps(error) + "\n")
            _say(err, f"  [{variant}] {case_id} rep{rep} FAILED ({error['failure_class']}): {said}")
            gave_up = gave_up or (ok == 0 and failed >= GIVE_UP_AFTER)

    queue = iter(tasks)

    async def worker() -> None:
        for case, rep in queue:
            if gave_up:
                return
            await attempt(case, rep)

    async def ticker() -> None:
        while True:
            await asyncio.sleep(PROGRESS_EVERY_S)
            progress()

    flow.started = True
    tick = asyncio.ensure_future(ticker())
    try:
        await asyncio.gather(*(worker() for _ in range(args.concurrency)))
    finally:
        tick.cancel()
        if client is not None:
            await client.aclose()
    progress()
    skipped = len(tasks) - ok - failed
    if skipped:
        _say(
            err,
            f"[{variant}] stopped early: the first {failed} attempts all failed and nothing was "
            f"scored, {skipped} not attempted. Fix the cause and run again.",
        )

    for line in summarise(variant, _rows(flow.read(flow.results))):
        _say(err, line)
    filed = len(_rows(flow.read(flow.errors)))
    _say(
        err,
        f"[{variant}] done: {ok} ok, {failed} failed this run, {filed} row(s) in errors.jsonl "
        f"-> {flow.results}",
    )
    return 1 if failed else 0


# --- command line ------------------------------------------------------------------------
def _variant(value: str) -> str:
    # The report reads only directories named this way. Any other name would run
    # to the end and spend the pass into a directory nothing looks at.
    if not VARIANT.fullmatch(value):
        raise argparse.ArgumentTypeError(f"must be 'baseline' or 'v<N>', got '{value}'")
    return value


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _seconds(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be 0 (no ceiling) or more")
    return number


def _default_flow() -> str:
    runs = HERE / "runs"
    return "eval/tool_use/runs" if Path.cwd().resolve() == ROOT else str(runs)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--flow", default=_default_flow(), help="flow directory")
    parser.add_argument("--variant", type=_variant, default="baseline", help="baseline or v<N>")
    parser.add_argument("--model", default=harness.DEFAULT_MODEL, help="model id to ask for")
    parser.add_argument("--reps", type=_positive, default=1, help="runs of each case")
    parser.add_argument("--concurrency", type=_positive, default=4, help="cases in flight")
    parser.add_argument(
        "--timeout-s",
        type=_seconds,
        default=600.0,
        help="wall-clock ceiling per case, in seconds (0 = none)",
    )
    parser.add_argument(
        "--approve-harness",
        action="store_true",
        help="record the current harness sha as reviewed; for the eval's owner",
    )
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None, deps: Deps | None = None, err: TextIO | None = None
) -> int:
    err = err or sys.stderr
    args = parse_args(argv)
    try:
        flow = Flow.open(args.flow, args.variant)
        text = flow.read(flow.state_path)
        try:
            state = json.loads(text) if text is not None else {}
        except ValueError:
            # The parser's message is not echoed: it can quote the file.
            raise Refusal(
                f"refusing to run: {flow.state_path} exists but is not valid JSON"
            ) from None
        if not isinstance(state, dict):
            raise Refusal(f"refusing to run: {flow.state_path} must hold a JSON object")
        check_harness(flow, state, args.approve_harness, err)
    except Refusal as exc:
        _say(err, str(exc))
        return 2
    try:
        return asyncio.run(run_flow(args, state, deps or Deps(), flow, err))
    except Refusal as exc:
        if flow.started:
            _say(err, f"stopped mid-run (rows already written are kept; re-run to resume): {exc}")
            return 1
        _say(err, str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
