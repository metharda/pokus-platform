"""What a phase of the injector is, and how it ends.

A run has three, in this order: its setup, the fault, and the clean-up of the
traces. Each ends as done or with a failure, and either way with a record of
what was done. A failure's cause is one word of a closed list; the record and
the rest of the failure say what the fault is, so they go back in the answer
and nowhere else.
"""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from typing import Annotated, Final, Literal, Protocol, Self

from potka_core.bodies import Model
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


class Over(Exception):
    """A phase has to end before what comes next.

    Attributes:
        cause: Why, as the phase's own failure says it.
        alias: The node whose own time was over, if one had its own.
    """

    def __init__(self, cause: Cause, alias: str | None = None) -> None:
        """Keep both."""
        super().__init__(cause)
        self.cause: Final = cause
        self.alias: Final = alias


class Limit:
    """When a phase has to end: its time is over, or the service stops.

    It is looked at between two steps and never within one, so that no
    fault is left half made.
    """

    def __init__(
        self,
        seconds: float,
        stopping: threading.Event,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Begin now, by CLOCK."""
        self._clock: Final = clock
        self._end = clock() + seconds
        self._stopping: Final = stopping

    def within(self, seconds: float) -> Self:
        """The same limit, and no more than SECONDS from now."""
        other = copy.copy(self)
        other._end = min(self._end, self._clock() + seconds)
        return other

    def go(self) -> None:
        """Go on, if the phase may.

        Raises:
            Over: It has to end now.
        """
        why = self.over()
        if why is not None:
            raise Over(why)

    def over(self) -> Cause | None:
        """Why the phase has to end now; None while it may go on."""
        if self._stopping.is_set():
            return "broken"
        return None if self._clock() < self._end else "timeout"

    def left(self) -> float:
        """The seconds that are left; 0 when the phase has to end."""
        return 0.0 if self._stopping.is_set() else max(0.0, self._end - self._clock())


class Work(Protocol):
    """What does a phase, in a thread; whatever it raises is an error of the injector's own."""

    def __call__(
        self, phase: Phase, run_id: str, asked: Restricted[Asked], limit: Limit
    ) -> Outcome:
        """Do PHASE for the run."""
