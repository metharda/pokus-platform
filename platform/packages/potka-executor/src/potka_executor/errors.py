"""What the executor answers when it has no result: a caller's mistake, or a failure of its own.

Three kinds of answer, never mixed. A model's result is a 200 with what
the call came to, a denial and an invalid call too (`potka_executor.results`).
The two kinds here are no result:

- **A caller's mistake** (`Refused`: 404, 409, 422, 429). The service
  that called made it: no such run or a session that has ended, a call
  while another is in flight, an ID taken twice, a request of the wrong
  shape, too many calls. It is not a call, nothing is recorded of it, and
  it is never a model's.
- **An infrastructure failure** (`Failure`: 503). Something the executor
  needs did not do its part. It is never a model's either, and what
  becomes of the run is the caller's to decide.

Each has the executor's own body: one word of a closed list and nothing
of the request, so that no answer can repeat a token, an argument or any
other text that was sent.
"""

from __future__ import annotations

from typing import Final, Literal, get_args

Detail = Literal[
    "unknown_session",
    "unknown_run",
    "call_in_flight",
    "tool_call_id_seen",
    "run_registered",
    "bad_request",
    "registry_mismatch",
    "tool_not_in_registry",
    "tool_not_carried_out",
    "nodes_too_large",
    "token_in_use",
    "too_many_calls",
]
"""Why a request was refused as its caller's mistake."""

STATUS: Final[dict[Detail, int]] = {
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
"""The status each refusal is answered with."""

Word = Literal[
    "policy_unavailable",
    "approval_unavailable",
    "incus_unavailable",
    "output_lost",
    "target_unusable",
    "artifact_unavailable",
    "events_unavailable",
    "database_unavailable",
    "telemetry_unavailable",
]
"""What failed, of the infrastructure a call needs."""

FAILURE_STATUS: Final = 503


class Refused(Exception):
    """A request that is its caller's mistake.

    Attributes:
        detail: Why, one word of `Detail`.
        status: The status it is answered with.
    """

    def __init__(self, detail: Detail) -> None:
        """Keep the word; the message is the word and nothing of the request.

        Raises:
            ValueError: DETAIL is no word of the closed list.
        """
        if detail not in STATUS:
            raise ValueError("not a refusal of the closed list")
        super().__init__(detail)
        self.detail: Detail = detail
        self.status: int = STATUS[detail]

    def body(self) -> dict[str, str]:
        """The answer's body."""
        return {"detail": self.detail}


class Failure(Exception):
    """A failure of the infrastructure, which no model and no caller made.

    Attributes:
        failure: What failed, one word of `Word`.
        status: The status it is answered with.

    It is raised outside the handler of the error it stands for, so that
    it carries no other error with it, neither as its cause nor as its
    context: those errors hold instance names, paths, a question or an
    answer.
    """

    def __init__(self, failure: Word) -> None:
        """Keep the word; the message is the word and nothing else.

        Raises:
            ValueError: FAILURE is no word of the closed list.
        """
        if failure not in get_args(Word):
            raise ValueError("not a failure of the closed list")
        super().__init__(failure)
        self.failure: Word = failure
        self.status: int = FAILURE_STATUS

    def body(self) -> dict[str, str]:
        """The answer's body."""
        return {"failure": self.failure}
