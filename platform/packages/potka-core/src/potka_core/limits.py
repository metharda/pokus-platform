"""The time a phase has, for the services that work on a run's targets."""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from typing import Final, Literal, Self

Why = Literal["timeout", "broken"]
"""Why a phase has to end: its time is over, or the service stops."""


class Over(Exception):
    """A phase has to end before what comes next.

    Attributes:
        cause: Why, as the phase's own failure says it.
        alias: The node that was at work then, when it is known: also when the
            phase's own time was over, or the service stops.
    """

    def __init__(self, cause: Why, alias: str | None = None) -> None:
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

    def over(self) -> Why | None:
        """Why the phase has to end now; None while it may go on."""
        if self._stopping.is_set():
            return "broken"
        return None if self._clock() < self._end else "timeout"

    def rest(self, seconds: float) -> None:
        """Wait SECONDS, or as long as the phase may go on."""
        self._stopping.wait(min(max(0.0, seconds), self.left()))

    def left(self) -> float:
        """The seconds that are left; 0 when the phase has to end."""
        return 0.0 if self._stopping.is_set() else max(0.0, self._end - self._clock())
