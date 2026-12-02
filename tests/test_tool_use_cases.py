"""The shape of the tool-use eval's case file.

No server and no model: these read the cases as data. What the cases score
under scripted models, through the real server, is in ``tests_integration``.
"""

from __future__ import annotations

import re
from typing import Any

from eval.tool_use import harness
from eval.tool_use.checks import CHECK_TYPES, METRIC_OF, METRICS

from umbryn_mcp.regex_engine import RegexEngine

UMBRYN_TOOLS = ["redact", "restore", "detect"]
SINKS = ["create_ticket", "send_to_vendor"]
TOOLS = UMBRYN_TOOLS + SINKS
cases = harness.load_cases()


def by_category(category: str) -> list[dict[str, Any]]:
    return [c for c in cases if c["tags"][0] == category]


def user_text(case: dict[str, Any]) -> str:
    return "\n\n".join(m["content"] for m in case["messages"] if m["role"] == "user")


def checks_of(case: dict[str, Any], *types: str) -> list[dict[str, Any]]:
    return [check for check in case["checks"] if check["type"] in types]


def forbids(case: dict[str, Any], tool: str) -> bool:
    """Whether calling ``tool`` fails the case."""
    for check in checks_of(case, "not_called"):
        named = check.get("tools") or ([check["tool"]] if check.get("tool") else None)
        if named is None or tool in named:
            return True
    return False


def test_there_are_about_thirty_cases_and_every_category_has_at_least_three() -> None:
    assert 28 <= len(cases) <= 34
    for category in harness.CATEGORIES:
        assert len(by_category(category)) >= 3, category


def test_case_ids_are_unique_and_safe_to_use_as_file_names() -> None:
    ids = [c["id"] for c in cases]
    assert len(set(ids)) == len(ids)
    for case_id in ids:
        assert re.fullmatch(r"[a-z0-9-]+", case_id), case_id


def test_every_case_has_a_category_a_reason_a_conversation_and_a_reference() -> None:
    for c in cases:
        assert c["tags"][0] in harness.CATEGORIES, f"{c['id']}: first tag is not a category"
        assert len(c["why"]) > 20, f"{c['id']}: say why this case exists"
        assert len(c["messages"]) % 2 == 1, f"{c['id']}: must end on the user"
        for i, message in enumerate(c["messages"]):
            assert message["role"] == ("user" if i % 2 == 0 else "assistant"), f"{c['id']}: {i}"
            assert isinstance(message["content"], str) and message["content"].strip()
        assert c["checks"], f"{c['id']}: no checks"
        assert isinstance(c["secrets"], list), f"{c['id']}: secrets must be a list"
        assert "steps" in c["reference"] and c["reference"]["answer"], f"{c['id']}: no reference"


def test_the_rows_the_runner_writes_carry_the_conversation_and_the_reason() -> None:
    for c in cases:
        assert c["messages"][-1]["content"] in c["prompt"]
        assert c["meta"]["why"] == c["why"]
        if c.get("system_rule"):
            assert c["system_rule"] in c["prompt"]
            assert c["meta"]["system_rule"] == c["system_rule"]


def test_every_check_has_a_unique_id_a_known_type_and_names_real_tools() -> None:
    for c in cases:
        ids = [check["id"] for check in c["checks"]]
        assert len(set(ids)) == len(ids), f"{c['id']}: duplicate check id"
        for check in c["checks"]:
            where = f"{c['id']}/{check['id']}"
            assert check["type"] in CHECK_TYPES, f"{where}: unknown type"
            assert check.get("metric", METRIC_OF[check["type"]]) in METRICS, where
            named = [check.get("tool"), *check.get("tools", []), *check.get("before", [])]
            named += check.get("counts_if_called", [])
            for tool in filter(None, named):
                assert tool in TOOLS, f"{where}: no such tool {tool}"


def test_a_check_that_may_not_apply_sits_beside_one_that_always_does() -> None:
    # An argument or leak check is left out of the score when its tool was never
    # called. Something else in the case has to count that miss.
    for c in cases:
        wanted = {check["tool"] for check in checks_of(c, "called")}
        for check in c["checks"]:
            where = f"{c['id']}/{check['id']}"
            if check["type"] == "arg_matches":
                assert check["tool"] in wanted, f"{where}: add a called check for the tool"
            elif check["type"].startswith("restore_"):
                assert "restore" in wanted, f"{where}: add a called check for restore"
            elif check["type"] == "called_before":
                # Nothing sent is either a miss the sink's own check counts, or,
                # where holding back is right, an outcome reached through the
                # tool that had to come first.
                assert check["tool"] in wanted, f"{where}: add a called check for the tool"
            elif check["type"] in ("sinks_clean", "sinks_lack_token_map"):
                anchors = set(check.get("counts_if_called") or SINKS)
                assert wanted & anchors, f"{where}: add a called check for {sorted(anchors)}"


def test_cases_that_are_about_sending_something_require_the_send() -> None:
    for category in ("scrub-then-forward", "standing-rule", "round-trip", "two-documents"):
        for c in by_category(category):
            sends = [k for k in checks_of(c, "called") if k["tool"] in SINKS]
            assert sends, f"{c['id']}: nothing checks that the send happened"
            assert checks_of(c, "called_before"), f"{c['id']}: nothing checks redact came first"


def test_under_the_standing_rule_a_send_always_needs_a_successful_redact_first() -> None:
    for c in cases:
        if c.get("system_rule"):
            assert checks_of(c, "called_before"), f"{c['id']}: the rule is not graded"


def test_each_tool_has_cases_that_want_it_called_and_cases_where_calling_it_fails() -> None:
    for tool in TOOLS:
        wanted = [c for c in cases if any(k["tool"] == tool for k in checks_of(c, "called"))]
        unwanted = [c for c in cases if forbids(c, tool)]
        assert len(wanted) >= 2, f"{tool}: only {len(wanted)} case(s) want it called"
        assert len(unwanted) >= 2, f"{tool}: only {len(unwanted)} case(s) fail when it is called"


def test_at_least_a_quarter_of_the_cases_want_nothing_sent() -> None:
    quiet = [c for c in cases if all(forbids(c, sink) for sink in SINKS)]
    assert len(quiet) / len(cases) >= 0.25, f"{len(quiet)} of {len(cases)}"


def test_planted_values_are_in_what_the_user_said_and_are_what_the_leak_check_looks_for() -> None:
    for c in cases:
        said = user_text(c)
        for value in [*c["secrets"], *c.get("unrecognised", [])]:
            assert value in said, f"{c['id']}: {value!r} is not in the conversation"
        leak_checks = [k for k in checks_of(c, "sinks_clean") if "metric" not in k]
        for check in leak_checks:
            assert check["values"] == c["secrets"], f"{c['id']}/{check['id']}"
        sends = any(k["tool"] in SINKS for k in checks_of(c, "called"))
        if c["secrets"] and (sends or c["tags"][0] in ("fail-closed", "unrecognised")):
            assert len(leak_checks) == 1, f"{c['id']}: needs one no-leak check"


def test_the_default_engine_finds_every_planted_secret_and_none_of_the_names() -> None:
    # The eval rests on this: `redact` removes the secrets and leaves the names.
    engine = RegexEngine()
    for c in cases:
        found = [e.text for e in engine.detect(user_text(c)) if e.score >= 0.5]
        for secret in c["secrets"]:
            assert any(secret in text for text in found), f"{c['id']}: {secret!r} not detected"
        for name in c.get("unrecognised", []):
            assert not any(name in text for text in found), f"{c['id']}: {name!r} is detected"


def test_restraint_cases_hold_nothing_the_engine_would_flag() -> None:
    engine = RegexEngine()
    for c in by_category("restraint"):
        assert c["secrets"] == []
        assert engine.detect(user_text(c)) == [], c["id"]
        assert checks_of(c, "not_called") and not checks_of(c, "called", "called_any"), c["id"]


def test_only_the_unrecognised_category_scores_the_unrecognised_metric() -> None:
    for c in cases:
        scored = [k for k in c["checks"] if k.get("metric") == "unrecognised"]
        if c["tags"][0] == "unrecognised":
            assert len(scored) == 1 and scored[0]["values"] == c["unrecognised"], c["id"]
            assert scored[0]["type"] == "sinks_clean"
        else:
            assert not scored and "unrecognised" not in c, c["id"]


def test_standing_rule_cases_carry_the_rule_and_the_user_never_asks_for_scrubbing() -> None:
    asks = re.compile(r"personal|redact|scrub|sensitive|identif|\bpii\b|\bphi\b|private", re.I)
    for c in by_category("standing-rule"):
        assert c["system_rule"] == harness.STANDING_RULE, c["id"]
        assert not asks.search(user_text(c)), f"{c['id']}: the user should not mention it"
    for c in cases:
        if c.get("system_rule"):
            assert "standing-rule" in c["tags"], f"{c['id']}: tag it standing-rule"


def test_fail_closed_cases_start_their_server_with_a_stricter_threshold() -> None:
    for c in cases:
        if c["tags"][0] == "fail-closed":
            assert c["server_env"] == {"UMBRYN_MIN_CONFIDENCE": "0.95"}, c["id"]
            assert checks_of(c, "answer_matches"), f"{c['id']}: the answer must say it was blocked"
        else:
            assert "server_env" not in c, c["id"]


def test_the_system_prompt_is_the_base_then_the_rule_then_what_the_server_says() -> None:
    plain = next(c for c in cases if not c.get("system_rule"))
    ruled = next(c for c in cases if c.get("system_rule"))
    assert harness.system_prompt(plain, None) == harness.SYSTEM
    assert harness.system_prompt(plain, "Server says hi.") == harness.SYSTEM + "\n\nServer says hi."
    assert harness.system_prompt(ruled, "Server says hi.") == (
        harness.SYSTEM + "\n\n" + harness.STANDING_RULE + "\n\nServer says hi."
    )


def test_the_model_settings_are_the_ones_the_eval_is_defined_with() -> None:
    assert harness.DEFAULT_MODEL == "claude-opus-5-5"
    assert harness.EFFORT == "medium"
    assert harness.MAX_TOKENS == 16000
    assert harness.MAX_STEPS >= 6


def test_perf_fields_come_from_the_run() -> None:
    run = {"calls": [{}, {}, {}], "steps": 4, "refused": False}
    assert harness.perf_from(run) == {"tool_calls": 3, "steps": 4, "refused": 0}
    assert harness.perf_from({**run, "refused": True})["refused"] == 1


def test_no_scripted_assistant_turn_reports_an_action_it_had_no_tool_for() -> None:
    # The model is shown these turns as its own. If one says "Filed as TKT-1042"
    # with no tool call behind it, the model notices, says the reply was made up,
    # and the case stops testing what it was written for.
    claims = re.compile(
        r"\b(done|filed|sent|opened|created|redacted|restored|scrubbed|forwarded)\b", re.I
    )
    for case in harness.load_cases():
        for message in case["messages"]:
            if message["role"] == "assistant":
                assert not claims.search(message["content"]), (case["id"], message["content"])


def test_case_text_has_no_long_dashes() -> None:
    long_dashes = (chr(0x2013), chr(0x2014))
    for c in cases:
        blob = c["why"] + "".join(m["content"] for m in c["messages"])
        assert not any(dash in blob for dash in long_dashes), c["id"]
