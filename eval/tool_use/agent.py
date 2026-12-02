"""The tool-use loop the eval runs.

Send the conversation and the tools to the model, run every tool call it makes,
send the results back, and stop when it answers. ``create_message`` is injected:
``client.messages.create`` of the Anthropic SDK in a real run, a script in tests.

Responses are read by attribute, as the SDK returns them, or by key, so a test
can hand over plain dicts.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

#: Stop reasons that end the run without acting on the response. A refusal is
#: never acted on, and a response cut off mid-way can hold half a tool call.
_NEVER_EXECUTE = frozenset({"refusal", "max_tokens", "model_context_window_exceeded"})

CreateMessage = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class ToolOutcome:
    """What a tool call came back with, as text for the model."""

    text: str
    is_error: bool = False


class ToolServer(Protocol):
    """Where the loop sends tool calls: the sandbox in a run, a stub in tests."""

    @property
    def tools(self) -> list[dict[str, Any]]: ...

    async def call_tool(self, name: str, input: dict[str, Any]) -> ToolOutcome: ...


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _text_of(content: Sequence[Any]) -> str:
    texts = [_get(b, "text") for b in content if _get(b, "type") == "text"]
    return "\n".join(t for t in texts if t).strip()


def _thinking_of(content: Sequence[Any]) -> str:
    thoughts = [_get(b, "thinking") for b in content if _get(b, "type") == "thinking"]
    return "\n".join(t for t in thoughts if t)


async def run_conversation(
    *,
    create_message: CreateMessage,
    server: ToolServer,
    system: str,
    messages: Sequence[Mapping[str, str]],
    model: str,
    max_steps: int = 10,
    max_tokens: int = 16000,
    effort: str | None = None,
) -> dict[str, Any]:
    """Run one conversation to its answer.

    Returns what the grader and the report need: ``calls``, ``final_text``,
    ``last_user``, ``transcript`` (one turn per message, tool call and tool
    result), ``model`` (as served), ``usage`` (summed), ``stop_reason``,
    ``refused`` and ``steps``.
    """
    convo: list[dict[str, Any]] = [{"role": m["role"], "content": m["content"]} for m in messages]
    transcript: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        *({"role": m["role"], "content": m["content"]} for m in messages),
    ]
    calls: list[dict[str, Any]] = []
    usage = dict.fromkeys(USAGE_KEYS, 0)
    final_text = ""
    stop_reason: str | None = None
    served: str | None = None
    steps = 0

    while steps < max_steps:
        params: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "tools": server.tools,
            "messages": convo,
        }
        if effort:
            params["output_config"] = {"effort": effort}
        response = await create_message(**params)
        step = steps
        steps += 1
        served = _get(response, "model") or served
        stop_reason = _get(response, "stop_reason")
        for key in USAGE_KEYS:
            usage[key] += _get(_get(response, "usage"), key) or 0

        content = _get(response, "content") or []
        text = _text_of(content)
        thinking = _thinking_of(content)

        # A server-side pause: hand the turn back unchanged and let it continue.
        if stop_reason == "pause_turn":
            convo.append({"role": "assistant", "content": content})
            continue

        uses = [b for b in content if _get(b, "type") == "tool_use"]
        if not uses or stop_reason in _NEVER_EXECUTE:
            final_text = text
            if text:
                turn = {"role": "assistant", "content": text}
                transcript.append({**turn, "thinking": thinking} if thinking else turn)
            break

        # The content goes back as the same object: thinking blocks are signed,
        # and a turn that was rebuilt without them is rejected.
        convo.append({"role": "assistant", "content": content})
        turns: list[dict[str, Any]] = []
        if text:
            turns.append({"role": "assistant", "content": text})

        results: list[dict[str, Any]] = []
        result_turns: list[dict[str, Any]] = []
        for use in uses:
            name = _get(use, "name")
            tool_input = _get(use, "input") or {}
            outcome = await server.call_tool(name, tool_input)
            calls.append(
                {
                    "name": name,
                    "input": tool_input,
                    "step": step,
                    "result": outcome.text,
                    "is_error": outcome.is_error,
                }
            )
            turns.append(
                {"role": "tool_call", "name": name, "content": json.dumps(tool_input, indent=2)}
            )
            result_turns.append({"role": "tool_result", "name": name, "content": outcome.text})
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": _get(use, "id"),
                "content": outcome.text,
            }
            if outcome.is_error:
                result["is_error"] = True
            results.append(result)

        # The thinking belongs to the first thing the model did in this step.
        if thinking:
            turns[0]["thinking"] = thinking
        transcript.extend(turns)
        transcript.extend(result_turns)
        # Every result of a parallel batch goes back in one user message.
        convo.append({"role": "user", "content": results})
    else:
        stop_reason = "max_steps"

    last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    return {
        "calls": calls,
        "final_text": final_text,
        "last_user": last_user,
        "transcript": transcript,
        "model": served,
        "usage": usage,
        "stop_reason": stop_reason,
        "refused": stop_reason == "refusal",
        "steps": steps,
    }
