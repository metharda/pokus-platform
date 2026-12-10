"""A call's result: a closed list of codes with fixed words, and nothing that did not happen."""

from __future__ import annotations

from typing import Any, get_args

import pytest
from potka_executor.results import (
    CODES,
    DENIED_BY_APPROVAL,
    WORDS,
    Error,
    Policy,
    PostCheck,
    Result,
    denied,
    denied_by_approval,
    error,
    invalid,
)
from potka_tools.arguments import ArgumentError, ErrorCode, check
from potka_tools.context import Context
from potka_tools.registry import load_registry
from pydantic import ValidationError

ALLOWED = Policy(effect="allow", reason="low_risk")
DENIED = Policy(effect="deny", reason="mode_diagnose_only")
INVALID = Policy(effect="deny", reason="invalid_call:bad_form")
APPROVED = Policy(effect="require_approval", reason="approval_required")
HANDLERS = (
    "not_found",
    "not_a_file",
    "link_outside",
    "too_large",
    "not_text",
    "patch_rejected",
    "directive_not_allowed",
    "validation_failed",
)


def result(**changes: Any) -> Result:
    said: dict[str, Any] = {"status": "ok", "exit_code": 0, "duration_ms": 12, "policy": ALLOWED}
    said.update(changes)
    return Result(**said)


# The codes and their words.


def test_the_codes_are_the_tools_own_the_unknown_tool_and_the_handlers() -> None:
    assert CODES == (*get_args(ErrorCode), "unknown_tool", *HANDLERS)
    assert len(CODES) == len(set(CODES)) == 22
    assert set(WORDS) == set(CODES)


@pytest.mark.parametrize("code", CODES)
def test_a_code_has_its_words_and_they_are_the_same_every_time(code: str) -> None:
    words = WORDS[code]
    assert error(code).message == words == error(code, "path").message  # type: ignore[arg-type]
    # One line of plain words: nothing is ever put into them.
    assert words == words.strip() and words.isascii() and words.isprintable()
    assert not any(mark in words for mark in "{}%$\\") and 8 <= len(words) <= 80
    with pytest.raises(TypeError):
        WORDS[code] = "other words"  # type: ignore[index]


@pytest.mark.parametrize(
    "said",
    [
        {"code": "no_such_code", "message": "no such tool"},
        {"code": "", "message": ""},
        {"code": "unknown_tool", "message": "no such tool: rm"},
        {"code": "unknown_tool", "message": ""},
        {"code": "not_found", "message": WORDS["not_a_file"]},
        {"code": "unknown_tool"},
        {"code": "bad_form", "message": WORDS["bad_form"], "argument": "Path"},
        {"code": "bad_form", "message": WORDS["bad_form"], "argument": "the path"},
        {"code": "bad_form", "message": WORDS["bad_form"], "argument": "/etc/passwd"},
        {"code": "bad_form", "message": WORDS["bad_form"], "argument": "a" * 64},
        {"code": "bad_form", "message": WORDS["bad_form"], "argument": ""},
        {"code": "bad_form", "message": WORDS["bad_form"], "argument": "path\n"},
        {"code": "bad_form", "message": WORDS["bad_form"], "value": "/etc/passwd"},
    ],
)
def test_an_error_of_another_code_other_words_or_another_argument_s_form_is_none(
    said: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        Error(**said)


@pytest.mark.parametrize(
    "argument", [None, "path", "_meta", "a", "max_lines", "a" * 63, "_metadata", "_x", "_"]
)
def test_an_error_names_the_argument_as_the_checks_give_it_back(argument: str | None) -> None:
    assert error("bad_form", argument).argument == argument
    with pytest.raises(ValidationError):
        error("no_such_code", argument)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "given", ["_metadata", "_x", "_", "_" + "a" * 62, "_" + "a" * 63, "Path", "a b", "a" * 64, ""]
)
def test_every_name_the_checks_give_back_for_an_argument_no_tool_has_is_one_an_error_takes(
    given: str,
) -> None:
    # The checks themselves say what they give back: a name of their form, or none.
    tool = load_registry().tool("list_nodes")
    assert tool is not None
    with pytest.raises(ArgumentError) as raised:
        check(tool, {given: 1}, Context(nodes=()))
    found = raised.value
    assert found.code == "unknown_argument" and found.argument in (given, None)
    assert error(found.code, found.argument).argument == found.argument


# What a result may say.


def test_a_result_has_the_fields_a_call_s_answer_has() -> None:
    check = PostCheck(exit_code=0, stdout="active\n", stderr="")
    told = result(stdout="done\n", post_check=check).model_dump(mode="json")
    assert told == {
        "status": "ok",
        "exit_code": 0,
        "stdout": "done\n",
        "stderr": "",
        "truncated": False,
        "post_check": {"exit_code": 0, "stdout": "active\n", "stderr": ""},
        "duration_ms": 12,
        "policy": {"effect": "allow", "reason": "low_risk"},
        "error": None,
    }


@pytest.mark.parametrize(
    "said",
    [
        {},
        {"exit_code": None},
        {"policy": APPROVED},
        {"stdout": "x" * 100, "stderr": "warning\n", "truncated": True},
        {"status": "error", "exit_code": 3, "stderr": "no such unit\n"},
        {"status": "error", "exit_code": 137},
        {"status": "error", "exit_code": None, "error": error("not_found")},
        {"status": "error", "exit_code": 1, "error": error("validation_failed"), "stderr": "x"},
        {"status": "timeout", "exit_code": 124, "stdout": "partial"},
        {"status": "timeout", "exit_code": None},
        {
            "status": "error",
            "exit_code": None,
            "policy": INVALID,
            "error": error("bad_form", "path"),
        },
        {"status": "error", "exit_code": None, "policy": DENIED, "error": error("unknown_tool")},
        {"status": "denied", "exit_code": None, "policy": DENIED},
    ],
)
def test_a_result_of_what_can_have_happened_is_made(said: dict[str, Any]) -> None:
    made = result(**said)
    assert made.model_dump(exclude_unset=True).keys() >= said.keys()


@pytest.mark.parametrize(
    "said",
    [
        # Under a denial nothing ran.
        {"status": "denied", "policy": DENIED},
        {"status": "denied", "exit_code": None, "policy": DENIED, "stdout": "x"},
        {"status": "denied", "exit_code": None, "policy": DENIED, "stderr": "x"},
        {"status": "denied", "exit_code": None, "policy": DENIED, "truncated": True},
        {
            "status": "denied",
            "exit_code": None,
            "policy": DENIED,
            "post_check": PostCheck(exit_code=0, stdout="", stderr=""),
        },
        {"status": "error", "exit_code": 1, "policy": INVALID, "error": error("bad_form")},
        # So no handler found anything: under a denial the error is the call's own.
        {"status": "error", "exit_code": None, "policy": DENIED, "error": error("not_found")},
        {"status": "error", "exit_code": None, "policy": INVALID, "error": error("too_large")},
        # And a call that is none its tool takes was denied, whatever else is said.
        {"status": "error", "exit_code": None, "error": error("bad_form", "path")},
        {"status": "error", "exit_code": None, "policy": APPROVED, "error": error("wrong_type")},
        {"status": "error", "exit_code": None, "error": error("unknown_tool")},
        {"status": "error", "exit_code": 2, "error": error("unknown_argument", "path")},
        # A denial is told as one, or as the call's own error.
        {"status": "ok", "exit_code": None, "policy": DENIED},
        {"status": "timeout", "exit_code": None, "policy": DENIED},
        {"status": "error", "exit_code": None, "policy": DENIED},
        # And only a denial is.
        {"status": "denied", "exit_code": None},
        {"status": "denied", "exit_code": None, "policy": APPROVED},
        # Only an error has a code.
        {"error": error("not_found")},
        {"status": "timeout", "error": error("not_found")},
        {"status": "denied", "exit_code": None, "policy": DENIED, "error": error("forbidden")},
        # An error is a finding or a status, and an ok is neither.
        {"status": "error", "exit_code": None},
        {"status": "error", "exit_code": 0},
        {"status": "ok", "exit_code": 1},
        # A command that ended by itself with 0 was in time.
        {"status": "timeout", "exit_code": 0},
        # The model's own types.
        {"status": "failed"},
        {"duration_ms": -1},
        {"duration_ms": 1.5},
        {"exit_code": "0"},
        {"stdout": b"bytes"},
        {"truncated": "no"},
        {"policy": {"effect": "allow", "reason": "The model's own words"}},
        {"policy": {"effect": "permit", "reason": "low_risk"}},
        {"failure": "incus_unavailable"},
        {"instance": "t-4f9a1c"},
    ],
)
def test_a_result_that_says_what_did_not_happen_is_not_made(said: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        result(**said)


@pytest.mark.parametrize(
    "said",
    [
        {
            "status": "denied",
            "exit_code": None,
            "policy": DENIED,
            "stdout": "what-the-target-wrote",
        },
        {"status": "ok", "exit_code": 1, "stderr": "what-the-target-wrote"},
        {"status": "failed", "stdout": "what-the-target-wrote"},
        {"stdout": 7, "stderr": "what-the-target-wrote"},
        {"post_check": {"exit_code": "0", "stdout": "what-the-target-wrote", "stderr": ""}},
        {"error": {"code": "not_found", "message": "what-the-target-wrote"}},
        {"policy": {"effect": "allow", "reason": "what-the-target-wrote"}},
    ],
)
def test_a_result_that_is_not_made_tells_nothing_of_what_it_was_given(
    said: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError) as raised:
        result(**said)
    assert "what-the-target-wrote" not in str(raised.value)
    assert "input_value" not in str(raised.value)


def test_an_error_that_is_not_made_tells_nothing_of_the_name_it_was_given() -> None:
    with pytest.raises(ValidationError) as raised:
        error("unknown_argument", "/etc/the-model-s-own-text")
    assert "the-model-s-own-text" not in str(raised.value)
    with pytest.raises(ValidationError) as raised:
        PostCheck(exit_code=0, stdout=b"the-check-s-output", stderr="")  # type: ignore[arg-type]
    assert "the-check-s-output" not in str(raised.value)


def test_a_result_cannot_be_changed() -> None:
    made = result()
    with pytest.raises(ValidationError, match="frozen"):
        made.status = "error"


# The results that need no command.


def test_an_invalid_call_is_an_error_with_its_code_and_the_denial_it_got() -> None:
    made = invalid("bad_form", "path", INVALID, 3)
    assert (made.status, made.exit_code, made.stdout, made.stderr) == ("error", None, "", "")
    assert made.error == Error(code="bad_form", argument="path", message=WORDS["bad_form"])
    assert made.policy == INVALID and made.duration_ms == 3
    unknown = invalid("unknown_tool", None, DENIED, 0)
    assert unknown.error is not None and unknown.error.argument is None
    # The policy must have denied it: an invalid call is never one that was allowed to run.
    for policy in (ALLOWED, APPROVED):
        with pytest.raises(ValidationError, match="a call that is none is denied"):
            invalid("bad_form", "path", policy, 3)
        with pytest.raises(ValidationError, match="a call that is none is denied"):
            invalid("unknown_tool", None, policy, 3)
    # And it is no handler's finding: under the denial none had its turn.
    for code in HANDLERS:
        with pytest.raises(ValidationError, match="only a call that ran is refused"):
            invalid(code, None, INVALID, 3)  # type: ignore[arg-type]
    for code in (*get_args(ErrorCode), "unknown_tool"):
        assert invalid(code, None, INVALID, 3).policy == INVALID


def test_a_denied_call_is_told_the_decision_and_nothing_else() -> None:
    made = denied(DENIED, 2)
    assert made.model_dump(exclude_defaults=True) == {
        "status": "denied",
        "duration_ms": 2,
        "policy": {"effect": "deny", "reason": "mode_diagnose_only"},
    }
    with pytest.raises(ValidationError):
        denied(ALLOWED, 2)


def test_an_approval_that_was_denied_or_timed_out_is_a_denial_by_approval() -> None:
    made = denied_by_approval(30_000)
    assert made.status == "denied" and made.duration_ms == 30_000
    assert made.policy == Policy(effect="require_approval", reason=DENIED_BY_APPROVAL)
    assert (made.exit_code, made.stdout, made.stderr, made.post_check, made.error) == (
        None,
        "",
        "",
        None,
        None,
    )
    # No other effect denies by approval, and what an approval denied did not run.
    for effect in ("allow", "deny"):
        with pytest.raises(ValidationError):
            result(
                status="denied",
                exit_code=None,
                policy=Policy(effect=effect, reason=DENIED_BY_APPROVAL),
            )
    by_approval = Policy(effect="require_approval", reason=DENIED_BY_APPROVAL)
    for said in (
        {"status": "ok"},
        {"status": "ok", "exit_code": None},
        {"status": "error", "exit_code": None, "error": error("not_found")},
    ):
        with pytest.raises(ValidationError):
            result(policy=by_approval, **said)
