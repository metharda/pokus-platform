"""What a phase of the verifier is, and what it leaves behind.

A phase is worked on in a thread. What it leaves goes through `Left`: the
raw outputs of its probes to the orchestrator as artifacts, and their rows
to the database. What the phase found goes back in its answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Coroutine, Sequence
from concurrent.futures import Future
from typing import Any, Final, Literal, Protocol

from potka_core.bodies import Model
from potka_core.events import Event, new_event
from potka_core.limits import Limit
from potka_core.orchestrator import Orchestrator
from potka_core.restricted import Restricted
from potka_core.service import Moment
from potka_db.calls import RecordError
from potka_db.probes import ProbeResult, ProbeResults

from potka_verifier.answers import Polled, Refused
from potka_verifier.requests import Asked, Polls

Phase = Literal["preconditions", "baseline", "confirm", "final", "collateral"]

AFTERWARDS: Final = 5
"""The seconds an output has to be kept when the time of the work is over, and an
event of the poll's to be taken when the poll is."""

log = logging.getLogger("potka.verify.phases")


def changed_event(run_id: str, change: str, since: Moment) -> Event:
    """The event of what a poll saw: what CHANGE is, and since when. Nothing of why."""
    return new_event("verify", change, {"run_id": run_id, "since": since.utc}, run_id)


class Left:
    """What a piece of work on one run leaves behind, said from that work's own thread."""

    def __init__(
        self,
        run_id: str,
        orchestrator: Orchestrator,
        results: ProbeResults,
        loop: asyncio.AbstractEventLoop,
        limit: Limit,
    ) -> None:
        """Leave it for the run.

        Args:
            run_id: The run.
            orchestrator: Who keeps the artifacts.
            results: Who writes the rows.
            loop: The service's loop, in which the orchestrator is asked.
                It is not the one that waits for this work's thread.
            limit: The work's time.
        """
        self._run_id: Final = run_id
        self._orchestrator: Final = orchestrator
        self._results: Final = results
        self._loop: Final = loop
        self._limit: Final = limit
        self._kept: Final[set[str]] = set()
        self._events: Final[list[Future[bool]]] = []

    def output(self, content: bytes) -> str | None:
        """Have CONTENT kept, unless this work has had the same bytes kept before.

        Returns:
            Its name, the SHA-256; None when there is nothing to keep.

        Raises:
            Refused: ``artifact_unavailable``.
        """
        if not content:
            return None
        name = hashlib.sha256(content).hexdigest()
        if name not in self._kept:
            # The last output of a phase may come when its time is over.
            within = max(AFTERWARDS, self._limit.left())
            if self._said(self._asked(self._orchestrator.kept(content)), within) is None:
                raise Refused("artifact_unavailable")
            self._kept.add(name)
        return name

    def event(self, change: str, since: Moment) -> None:
        """Say what a poll saw, and wait for nothing: else its next round would tell of it."""
        event = changed_event(self._run_id, change, since)
        self._events.append(self._asked(self._orchestrator.took(event)))

    def told(self) -> None:
        """Wait until every event is taken, or is not."""
        for event in self._events:
            if not self._said(event, AFTERWARDS):
                log.error("an event of the poll was not taken")

    def _asked[T](self, asked: Coroutine[Any, Any, T]) -> Future[T]:
        return asyncio.run_coroutine_threadsafe(asked, self._loop)

    def _said[T](self, answer: Future[T], within: float) -> T | None:
        """The orchestrator's ANSWER; None when it does not come in WITHIN seconds."""
        try:
            return answer.result(within)
        except TimeoutError:
            answer.cancel()
            return None

    def rows(self, rows: Sequence[ProbeResult]) -> None:
        """Record a round's ROWS, all or none.

        Raises:
            Refused: ``database_unavailable``: none was written, or it is
                not known whether they were.
        """
        try:
            self._results.add(self._run_id, rows)
            return
        except RecordError:
            pass
        raise Refused("database_unavailable")


class Work(Protocol):
    """What does a phase, in a thread; whatever it raises is an error, but a `NoResult` a word."""

    def watch(self, asked: Restricted[Polls], until: Limit, limit: Limit, left: Left) -> Polled:
        """Poll until UNTIL is over, and say what was seen; each round has to end in LIMIT."""

    def __call__(self, phase: Phase, asked: Restricted[Asked], limit: Limit, left: Left) -> Model:
        """Do PHASE, and say how it ended."""
