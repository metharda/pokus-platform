"""The verifier's answers, the words of a request without a result, and its settings."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from potka_core.service import NoResult, now
from potka_verifier.answers import Captured, Decided, Entry, Polled, Refused, Relapse, Until
from potka_verifier.settings import VerifierSettings
from pydantic import ValidationError

AT = now()
SHA = "a" * 64
ONE = Entry(index=0, passed=None, reason="timed_out")
GOOD, BAD = Entry(index=0, passed=True), Entry(index=1, passed=False)


def polled(**changes: Any) -> Polled:
    said: dict[str, Any] = {
        "first_resolved": AT,
        "confirmed_at": None,
        "relapses": (Relapse(lost=AT, regained=None),),
        "last": "failed",
        "round_trip_every": 12,
        "run": 4,
        "skipped": 1,
        "not_measured": 0,
        "not_recorded": 0,
    }
    return Polled(**{**said, **changes})


def test_an_entry_has_its_place_and_neither_a_name_nor_a_parameter() -> None:
    assert ONE.model_dump() == {"index": 0, "passed": None, "reason": "timed_out", "facts": {}}
    for more in ("probe", "params"):
        with pytest.raises(ValidationError):
            Entry.model_validate({"index": 0, "passed": True, more: "x"})


def test_an_entry_shows_no_fact_since_its_name_tells_which_probe_it_was() -> None:
    entry = Entry(index=0, passed=False, facts={"removed": 1})
    assert "removed" not in repr(Decided(result="failed", at=AT, probes=(entry,)))


@pytest.mark.parametrize(
    "made",
    [
        lambda: Until(result="passed", rounds=1, passed_at=None, probes=(ONE,)),
        lambda: Until(result="failed", rounds=1, passed_at=AT, probes=(ONE,)),
        lambda: Until.model_validate(
            {"result": "not_measured", "rounds": 1, "passed_at": None, "probes": ()}
        ),
        lambda: Until(result="passed", rounds=0, passed_at=AT, probes=(GOOD,)),
        lambda: Until(result="passed", rounds=1, passed_at=AT, probes=()),
        lambda: Decided(result="passed", at=AT, probes=()),
        lambda: Until(result="passed", rounds=1, passed_at=AT, probes=(GOOD, ONE)),
        lambda: Until(result="passed", rounds=1, passed_at=AT, probes=(GOOD, BAD)),
        lambda: Entry(index=0, passed=None),
        lambda: Entry(index=0, passed=True, reason="timed_out"),
        lambda: Entry(index=-1, passed=True),
        lambda: Captured(result="captured"),
        lambda: Captured(result="captured", artifact=SHA, reason="time"),
        lambda: Captured(result="captured", artifact="a"),
        lambda: Captured(result="failed"),
        lambda: Captured(result="failed", artifact=SHA, reason="time"),
        lambda: Decided(result="failed", at=AT, probes=(BAD, ONE)),
        lambda: Decided(result="passed", at=AT, probes=(GOOD, BAD)),
        lambda: Decided(result="not_measured", at=AT, probes=(GOOD, BAD)),
        lambda: polled(run=0),
        lambda: polled(last=None),
        lambda: polled(not_measured=5),
        lambda: polled(not_recorded=5),
        lambda: polled(skipped=-1),
        lambda: polled(not_measured=-1),
        lambda: polled(not_recorded=-1),
        lambda: polled(round_trip_every=0),
    ],
)
def test_an_answer_that_says_what_cannot_be_is_none(made: Callable[[], object]) -> None:
    with pytest.raises(ValidationError):
        made()


def test_the_answers_are_json_as_they_are_read() -> None:
    answers: list[Any] = [
        Until(result="passed", rounds=3, passed_at=AT, probes=(GOOD,)),
        Until(result="failed", rounds=0, passed_at=None, probes=()),
        Captured(result="captured", artifact=SHA),
        Captured(result="failed", reason="time"),
        Until(result="failed", rounds=2, passed_at=None, probes=(GOOD,)),
        Decided(result="not_measured", at=AT, probes=(BAD, ONE)),
        Decided(result="failed", at=AT, probes=(GOOD, BAD)),
        Decided(result="passed", at=AT, probes=(GOOD,)),
        polled(),
        polled(first_resolved=None, not_measured=4, not_recorded=4),
        polled(run=0, last=None),
    ]
    for answer in answers:
        assert type(answer).model_validate_json(answer.model_dump_json()) == answer


def test_a_request_without_a_result_has_its_own_word_and_status() -> None:
    own = {word: status for word, status in Refused.STATUS.items() if word not in NoResult.STATUS}
    assert own == {
        "time_too_short": 422,
        "poll_running": 409,
        "no_poll": 404,
        "database_unavailable": 503,
        "artifact_unavailable": 503,
    }
    assert Refused.STATUS.items() >= NoResult.STATUS.items()
    assert Refused("no_poll").body() == {"detail": "no_poll"}
    assert Refused("database_unavailable").body() == {"failure": "database_unavailable"}


def test_the_settings_have_defaults_and_bounds() -> None:
    plain = VerifierSettings()
    assert plain.model_dump() == {
        "orchestrator_timeout_s": 30,
        "phase_threads": 32,
        "round_trip_every": 12,
    }
    for changes in ({"round_trip_every": 0}, {"phase_threads": 65}, {"round_trips": 1}):
        with pytest.raises(ValidationError):
            VerifierSettings.model_validate(changes)


def test_only_the_first_relapse_may_have_begun_before_the_poll() -> None:
    before, within = Relapse(lost=None, regained=AT), Relapse(lost=AT, regained=AT)
    assert polled(relapses=(before, within)).relapses == (before, within)
    with pytest.raises(ValidationError, match="only the first"):
        polled(relapses=(within, before))
