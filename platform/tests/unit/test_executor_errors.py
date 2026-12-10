"""The executor's two answers that are no result: each a word of a closed list, and no more."""

from __future__ import annotations

from typing import get_args

import pytest
from potka_executor.errors import FAILURE_STATUS, STATUS, Detail, Failure, Refused, Word

REFUSALS = {
    "unknown_session": 404,
    "unknown_run": 404,
    "call_in_flight": 409,
    "tool_call_id_seen": 409,
    "run_registered": 409,
    "bad_request": 422,
    "registry_mismatch": 422,
    "tool_not_in_registry": 422,
    "tool_not_carried_out": 422,
    "nodes_too_large": 422,
    "token_in_use": 422,
    "too_many_calls": 429,
}
FAILURES = (
    "policy_unavailable",
    "approval_unavailable",
    "incus_unavailable",
    "output_lost",
    "target_unusable",
    "artifact_unavailable",
    "events_unavailable",
    "database_unavailable",
    "telemetry_unavailable",
)


def test_every_refusal_has_its_status_and_the_list_is_closed() -> None:
    assert STATUS == REFUSALS
    assert set(get_args(Detail)) == set(REFUSALS)
    # A caller's mistake is a client error, and never the status of a result or a failure.
    assert set(STATUS.values()) == {404, 409, 422, 429}


def test_every_failure_is_a_503_and_the_list_is_closed() -> None:
    assert get_args(Word) == FAILURES
    assert FAILURE_STATUS == 503
    assert not set(FAILURES) & set(REFUSALS)


@pytest.mark.parametrize("detail", sorted(REFUSALS))
def test_a_refusal_is_its_word_and_nothing_else(detail: Detail) -> None:
    refused = Refused(detail)
    assert (refused.detail, refused.status) == (detail, REFUSALS[detail])
    assert refused.body() == {"detail": detail}
    assert (str(refused), refused.args) == (detail, (detail,))


@pytest.mark.parametrize("word", FAILURES)
def test_a_failure_is_its_word_and_nothing_else(word: Word) -> None:
    failure = Failure(word)
    assert (failure.failure, failure.status) == (word, 503)
    assert failure.body() == {"failure": word}
    assert (str(failure), failure.args) == (word, (word,))


@pytest.mark.parametrize(
    "said", ["", "no_such_word", "policy_unavailable ", "Unknown_Run", "t0ken-of-a-run", None, 404]
)
def test_a_word_outside_the_lists_makes_no_answer(said: object) -> None:
    # The message is a fixed one: what was given is not in it.
    with pytest.raises(ValueError, match=r"^not a refusal of the closed list$"):
        Refused(said)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=r"^not a failure of the closed list$"):
        Failure(said)  # type: ignore[arg-type]


def test_a_failure_s_word_is_no_refusal_s_and_a_refusal_s_no_failure_s() -> None:
    with pytest.raises(ValueError):
        Refused("policy_unavailable")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Failure("unknown_run")  # type: ignore[arg-type]


def test_a_failure_raised_after_the_handler_carries_no_other_error() -> None:
    def work() -> None:
        failed = False
        try:
            raise RuntimeError("instance t-4f9a1c at /var/lib/incus")
        except RuntimeError:
            failed = True
        if failed:
            raise Failure("incus_unavailable")

    with pytest.raises(Failure) as raised:
        work()
    assert raised.value.__cause__ is None and raised.value.__context__ is None
