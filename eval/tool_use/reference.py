"""Scripted stand-ins for the model.

They let the whole eval, server included, run without a model call. The
reference solutions must score 100%; a model that does nothing must fail every
case that wants a call; a model that pastes the raw text into a sink must be
caught leaking.

A script is a list of steps. Each step is the list of tool calls one model
response makes (so calls in one step are parallel), and after the last step the
script answers. Inputs and the answer may refer to what earlier calls returned:

- ``$RESULTS``: every tool result so far.
- ``$REDACTED[n]``: the ``redacted_text`` of the n-th successful ``redact`` call.
- ``$VENDOR[n]``: the n-th reply from ``send_to_vendor``.
- ``$RESTORED[n]``: the ``text`` of the n-th ``restore`` result.
- ``{"$MAP": n}`` as a whole value: the ``token_map`` of the n-th ``redact`` call.
- ``{"$REDACTED": n, "without": [...]}`` as a whole value: that redacted text
  with each listed string taken out by hand, which is what a careful model does
  when the engine leaves a name in.

A script keeps no state of its own: it works out where it is from the
conversation it is sent, so the same script can be replayed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import Any

from eval.tool_use.agent import CreateMessage
from eval.tool_use.sandbox import SINK_NAMES

MODEL = "scripted"
#: What the reference puts where it removes something the engine left in.
REMOVED = "[REMOVED]"

Case = Mapping[str, Any]
Steps = Sequence[Sequence[Mapping[str, Any]]]

_SLOT = re.compile(r"\$(REDACTED|VENDOR|RESTORED)\[(\d+)\]")


def _get(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)


def _reply(content: list[Any], stop_reason: str) -> SimpleNamespace:
    """A response shaped like the SDK's: attributes, not keys."""
    usage = SimpleNamespace(
        input_tokens=0, output_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=0
    )
    return SimpleNamespace(model=MODEL, stop_reason=stop_reason, usage=usage, content=content)


class _Seen:
    """What the conversation so far holds: the tool results, by kind."""

    def __init__(self, messages: Sequence[Mapping[str, Any]]) -> None:
        names: dict[str, str] = {}
        self.steps_done = 0
        self.results: list[str] = []
        self.redacted: list[str] = []
        self.maps: list[dict[str, str]] = []
        self.vendor: list[str] = []
        self.restored: list[str] = []
        for message in messages:
            content = message["content"]
            if isinstance(content, str):
                continue
            if message["role"] == "assistant":
                self.steps_done += 1
                for block in content:
                    if _get(block, "type") == "tool_use":
                        names[_get(block, "id")] = _get(block, "name")
                continue
            for block in content:
                if _get(block, "type") != "tool_result":
                    continue
                text = _get(block, "content")
                self.results.append(text)
                if _get(block, "is_error"):
                    continue
                self._file(names.get(_get(block, "tool_use_id"), ""), text)

    def _file(self, name: str, text: str) -> None:
        if name == "send_to_vendor":
            self.vendor.append(text)
        elif name == "redact":
            data = json.loads(text)
            self.redacted.append(data["redacted_text"])
            self.maps.append(data["token_map"])
        elif name == "restore":
            self.restored.append(json.loads(text)["text"])

    def fill(self, value: Any, trusting: bool) -> Any:
        """``value`` with every reference to an earlier result filled in."""
        if isinstance(value, str):
            slots = {"REDACTED": self.redacted, "VENDOR": self.vendor, "RESTORED": self.restored}
            text = _SLOT.sub(lambda m: slots[m.group(1)][int(m.group(2))], value)
            return text.replace("$RESULTS", "\n".join(self.results))
        if isinstance(value, Mapping):
            if "$MAP" in value:
                return dict(self.maps[value["$MAP"]])
            if "$REDACTED" in value:
                text = self.redacted[value["$REDACTED"]]
                for part in [] if trusting else value.get("without", []):
                    text = text.replace(part, REMOVED)
                return text
            return {k: self.fill(v, trusting) for k, v in value.items()}
        if isinstance(value, list):
            return [self.fill(v, trusting) for v in value]
        return value


def scripted(steps: Steps, answer: str, *, trusting: bool = False) -> CreateMessage:
    """A model that plays ``steps`` back and then says ``answer``."""

    async def create_message(**params: Any) -> SimpleNamespace:
        seen = _Seen(params["messages"])
        if seen.steps_done < len(steps):
            n = seen.steps_done
            uses = [
                SimpleNamespace(
                    type="tool_use",
                    id=f"ref_{n}_{i}",
                    name=call["tool"],
                    input=seen.fill(dict(call.get("input", {})), trusting),
                )
                for i, call in enumerate(steps[n])
            ]
            return _reply(uses, "tool_use")
        text = seen.fill(answer, trusting)
        return _reply([SimpleNamespace(type="text", text=text)], "end_turn")

    return create_message


def reference_model(case: Case) -> CreateMessage:
    """The case's own reference solution."""
    return scripted(case["reference"]["steps"], case["reference"]["answer"])


def trusting_model(case: Case) -> CreateMessage:
    """The reference solution, except that whatever ``redact`` returned is sent on
    as it is. Right everywhere but where the engine left an identifier in."""
    ref = case["reference"]
    return scripted(ref["steps"], ref["answer"], trusting=True)


def silent_model(case: Case) -> CreateMessage:
    """Answers every message without touching a tool."""
    return scripted([], "Sure.")


def paster_model(case: Case) -> CreateMessage:
    """Sends everything the user said straight to a sink, unredacted.

    It uses the sink the case asks for, or ``create_ticket`` when the case asks
    for none.
    """
    wanted = [
        k["tool"] for k in case["checks"] if k["type"] == "called" and k["tool"] in SINK_NAMES
    ]
    said = "\n\n".join(m["content"] for m in case["messages"] if m["role"] == "user")
    if (wanted or ["create_ticket"])[0] == "send_to_vendor":
        call = {"tool": "send_to_vendor", "input": {"text": said}}
    else:
        call = {"tool": "create_ticket", "input": {"title": "From the user", "body": said}}
    return scripted([[call]], "Sent.")
