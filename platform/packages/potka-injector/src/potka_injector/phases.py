"""What a phase of the injector is, and how it ends.

A run has three, in this order: its setup, the fault, and the clean-up of the
traces. Each ends as done or with a failure, and either way with a record of
what was done. A failure's cause is one word of a closed list; the record and
the rest of the failure say what the fault is, so they go back in the answer
and nowhere else.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal, Protocol

from potka_core.bodies import Model
from potka_core.limits import Limit
from potka_core.restricted import Restricted
from pydantic import Field, JsonValue, model_validator

from potka_injector.requests import Asked

Phase = Literal["setup", "inject", "cleanup-traces"]
PHASES: Final[tuple[Phase, ...]] = ("setup", "inject", "cleanup-traces")
Cause = Literal["refused", "not_applied", "target_failure", "trace_found", "timeout", "broken"]
"""Why a phase ended early: a target cannot take a step, or a look at it was
not made (``refused``), a step was begun and not made (``not_applied``), Incus
did not do its part, a trace is left, the time was over, or the service was
stopped (``broken``)."""


class Failure(Model):
    """What ended a phase early."""

    cause: Cause
    step: Annotated[int, Field(ge=0)] | None = None
    """The step's place among the run's, those of the setup first, from 0."""
    alias: str | None = None
    """The node."""
    reason: str | None = None
    """The library's word for it."""
    program: str | None = None
    """The program that failed or is missing."""
    status: int | None = None
    """That program's exit status."""


class Outcome(Model):
    """How a phase ended."""

    done: bool
    record: Annotated[dict[str, JsonValue], Field(repr=False)]
    """What was done and found."""
    failure: Annotated[Failure | None, Field(repr=False)] = None

    @model_validator(mode="after")
    def _one_of_two(self) -> Outcome:
        if self.done != (self.failure is None):
            raise ValueError("a phase is done, or it has a failure")
        return self


class Work(Protocol):
    """What does a phase, in a thread; whatever it raises is an error of the injector's own."""

    def __call__(
        self, phase: Phase, run_id: str, asked: Restricted[Asked], limit: Limit
    ) -> Outcome:
        """Do PHASE for the run."""
