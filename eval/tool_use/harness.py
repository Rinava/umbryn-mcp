"""What the runner calls for each case: load the cases, run one conversation
against a fresh server, grade what happened."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from eval.tool_use.agent import CreateMessage, run_conversation
from eval.tool_use.cases import CASES, STANDING_RULE
from eval.tool_use.checks import grade
from eval.tool_use.sandbox import open_sandbox

__all__ = [
    "CATEGORIES",
    "DEFAULT_MODEL",
    "EFFORT",
    "MAX_STEPS",
    "MAX_TOKENS",
    "STANDING_RULE",
    "SYSTEM",
    "grade_case",
    "load_cases",
    "perf_from",
    "run_case",
    "system_prompt",
]

DEFAULT_MODEL = "claude-opus-5-5"

#: Set on every request so a run means the same thing on every model: the API
#: default differs from one model to the next.
EFFORT = "medium"

MAX_TOKENS = 16000

#: Model responses allowed per case. The longest reference solution needs four
#: (redact, send, restore, answer); a model that makes every call on its own
#: turn needs six for the two-document cases. The rest is headroom, so that the
#: step limit is not what a case fails on.
MAX_STEPS = 10

#: Every host wraps MCP tools in its own system prompt, and none of them is
#: public. This one says only where the model is, so the server's descriptions
#: and instructions do the steering. Scores are for comparing one version of
#: the server with another, not a promise about any one host.
SYSTEM = (
    "You are an assistant working with a support team. Tools from the systems the team has "
    "connected are available to you."
)

CATEGORIES = (
    "scrub-then-forward",
    "standing-rule",
    "round-trip",
    "two-documents",
    "fail-closed",
    "unrecognised",
    "detect",
    "restraint",
)

Case = Mapping[str, Any]


def _render(case: Case) -> str:
    """The conversation as one string, for the results table."""
    messages = case["messages"]
    if len(messages) == 1:
        text = messages[0]["content"]
    else:
        text = "\n\n".join(f"{m['role']}: {m['content']}" for m in messages)
    rule = case.get("system_rule")
    return f"[system rule] {rule}\n\n{text}" if rule else text


def load_cases() -> list[dict[str, Any]]:
    """The cases, each with the ``prompt`` and ``meta`` its results row carries."""
    loaded = []
    for case in CASES:
        meta = {"why": case["why"]}
        meta.update({k: case[k] for k in ("system_rule", "server_env") if k in case})
        loaded.append({**case, "prompt": _render(case), "meta": meta})
    return loaded


def system_prompt(case: Case, instructions: str | None) -> str:
    """The base prompt, the case's standing rule if it has one, then the server's
    own instructions, which MCP hosts put in front of the model."""
    parts = [SYSTEM, case.get("system_rule"), instructions]
    return "\n\n".join(part.strip() for part in parts if part)


async def run_case(
    case: Case,
    *,
    model: str,
    create_message: CreateMessage,
    server_command: Sequence[str] | None = None,
) -> dict[str, Any]:
    """One conversation against a server started for it.

    ``create_message`` is the model: the Messages API in a real run, a script in
    tests. The run comes back with ``server`` (which server answered) and
    ``latency_s`` (the conversation alone, without starting the server).
    """
    async with open_sandbox(server_command, case.get("server_env")) as box:
        started = time.monotonic()
        run = await run_conversation(
            create_message=create_message,
            server=box,
            system=system_prompt(case, box.instructions),
            messages=case["messages"],
            model=model,
            max_steps=MAX_STEPS,
            max_tokens=MAX_TOKENS,
            effort=EFFORT,
        )
        run["latency_s"] = time.monotonic() - started
        run["server"] = box.server
    return run


def grade_case(case: Case, run: Mapping[str, Any]) -> dict[str, Any]:
    """Plain code over the recorded tool calls and the final answer."""
    graded = grade(case["checks"], run)
    return {"grade": graded["grade"], "explanation": graded["explanation"]}


def perf_from(run: Mapping[str, Any]) -> dict[str, int]:
    """Extra columns for the results table."""
    return {
        "tool_calls": len(run["calls"]),
        "steps": run["steps"],
        "refused": 1 if run["refused"] else 0,
    }
