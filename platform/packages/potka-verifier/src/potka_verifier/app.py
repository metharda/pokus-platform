"""The verifier as a service: what it answers on its one socket, ``api``, for the orchestrator.

``POST /runs/<run>/<phase>`` for each phase of `ROUTES`, with the body that
stands there (`potka_verifier.requests`), answered with 200 and how the phase
ended (`potka_verifier.answers`), whatever that is.
``POST /runs/<run>/resolution-poll/start`` and ``.../stop`` begin and end the
run's poll; what it saw is the answer to the stop. ``/healthz`` and ``/readyz``
beside them. Every other answer is one fixed word
(`potka_verifier.answers.Refused`).

**A phase is ended by nothing but its own end.** A caller that goes away
changes nothing: the phase goes on, and until it is over the run takes no
other request. What it found is then no one's: nothing of a run is kept
here, so the same request again is a measurement of its own. The one thing that is
kept is a poll, from its start to its stop, also when its time has ended it;
while a run has one it takes no phase.

**What a probe asks and what it found is in no log line and in no event.**
Both say that a phase has ended, and not how: an event can be read while the
run still goes on. The poll's two events say what they are there for: that what was
broken is resolved, or no longer is.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Final

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from potka_core.bodies import Model
from potka_core.events import Event, new_event
from potka_core.limits import Limit
from potka_core.logging import log_context
from potka_core.orchestrator import Orchestrator
from potka_core.restricted import Restricted
from potka_core.service import (
    NoResult,
    OneAtATime,
    Standing,
    application,
    asked,
    now,
    run_named,
    worked,
)
from potka_db.probes import ProbeResults

from potka_verifier.answers import Polled, Refused, Started
from potka_verifier.phases import Left, Phase, Work
from potka_verifier.requests import (
    Asked,
    Captures,
    Compares,
    Confirmed,
    Nothing,
    Polls,
    Prepared,
    Settled,
)
from potka_verifier.settings import BASELINE_LIMIT, BODY_LIMIT

SERVICE: Final = "verify"
ENDED: Final = "phase"
ROUTES: Final[Mapping[Phase, tuple[type[Asked], int]]] = {
    "preconditions": (Prepared, BODY_LIMIT),
    "baseline": (Captures, BODY_LIMIT),
    "confirm": (Confirmed, BODY_LIMIT),
    "final": (Settled, BODY_LIMIT),
    "collateral": (Compares, BASELINE_LIMIT),
}
"""Each phase's body, and the most bytes of it that are read."""

log = logging.getLogger("potka.verify.app")


def ended_event(run_id: str, phase: Phase) -> Event:
    """The event of a phase's end: that it ended, and not how."""
    return new_event(SERVICE, ENDED, {"run_id": run_id, "phase": phase}, run_id)


class Verifier:
    """The service behind the socket."""

    def __init__(
        self,
        *,
        standing: Standing,
        work: Work,
        orchestrator: Orchestrator,
        results: ProbeResults,
        threads: Executor,
    ) -> None:
        """Serve phases that WORK does.

        Args:
            standing: Whether the service may take work.
            work: What does a phase.
            orchestrator: The client of the orchestrator.
            results: The writer of the probes' rows.
            threads: Where phases are worked on.
        """
        self.standing: Final = standing
        self._work: Final = work
        self._orchestrator: Final = orchestrator
        self._results: Final = results
        self._threads: Final = threads
        self._runs: Final = OneAtATime()
        self._stopping: Final = threading.Event()
        self._polls: Final[dict[str, tuple[threading.Event, asyncio.Task[Polled]]]] = {}

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """The service's own start and stop; the stop waits for the phases, which end early."""
        async with self.standing.running():
            try:
                yield
            finally:
                self._stopping.set()
                await self._runs.over()
                polls = list(self._polls.values())
                for ended, _ in polls:
                    ended.set()
                await asyncio.gather(*(poll for _, poll in polls), return_exceptions=True)

    async def phase(self, phase: Phase, run_id: str, given: Restricted[Asked]) -> Model:
        """Do PHASE for the run, to its end whoever waits for it; how it ended.

        Raises:
            NoResult: ``call_in_flight``: another request of the run is
                not over. ``events_unavailable``: the phase has ended and
                the orchestrator did not take the event that says so.
                ``internal_error``: the phase ended with an error that is
                no answer, or because the service stops.
                ``poll_running``: the run's poll is not stopped. And what
                the work itself refuses with.
        """
        return await self._runs.run(run_id, lambda: self._phase(phase, run_id, given))

    async def _phase(self, phase: Phase, run_id: str, given: Restricted[Asked]) -> Model:
        if run_id in self._polls:
            raise Refused("poll_running")
        # From here and not from when a thread is free: the caller's own wait began too.
        limit = Limit(given.reveal().timeout_s, self._stopping)
        left = self._left(run_id, limit)
        with log_context(run_id=run_id):
            answer = await self._done(
                self._threads, phase, lambda: self._work(phase, given, limit, left)
            )
            if not await self._orchestrator.took(ended_event(run_id, phase)):
                log.error("the event of the end of %s was not taken", phase)
                raise NoResult("events_unavailable")
        return answer

    def _left(self, run_id: str, limit: Limit) -> Left:
        loop = asyncio.get_running_loop()
        return Left(run_id, self._orchestrator, self._results, loop, limit)

    async def _done[T](self, threads: Executor, what: str, work: Callable[[], T]) -> T:
        """What WORK gives, done in one of THREADS, with a line at its start and one at its end."""
        began = time.monotonic()
        log.info("%s begins", what)
        try:
            answer = await worked(threads, log, what, work)
        except NoResult as none:
            log.error("%s has no result: %s", what, none.word)
            raise
        log.info("%s ended after %.1f s", what, time.monotonic() - began)
        return answer

    async def start(self, run_id: str, given: Restricted[Polls]) -> Started:
        """Begin the run's poll, which goes on by itself.

        Raises:
            NoResult: ``poll_running``: the run has one that is not
                stopped. ``call_in_flight``.
        """
        return await self._runs.run(run_id, lambda: self._start(run_id, given))

    async def _start(self, run_id: str, given: Restricted[Polls]) -> Started:
        if run_id in self._polls:
            raise Refused("poll_running")
        ended, started = threading.Event(), Started(started_at=now())
        poll = asyncio.create_task(self._poll(run_id, given, ended))
        # It stays here until it is waited for, so no error of it goes unseen.
        self._polls[run_id] = ended, poll
        return started

    async def _poll(self, run_id: str, given: Restricted[Polls], ended: threading.Event) -> Polled:
        asked = given.reveal()
        until = Limit(asked.timeout_s, ended)
        # A round that has begun when the poll ends goes on to its own end.
        most = asked.longest() + asked.until_lost()
        limit = Limit(asked.timeout_s + most, self._stopping)
        left = self._left(run_id, limit)
        with log_context(run_id=run_id):
            # In a thread of its own, so that neither its start nor its stop waits for one.
            own = ThreadPoolExecutor(1, thread_name_prefix="potka-verify-poll")
            try:
                return await self._done(
                    own, "poll", lambda: self._work.watch(given, until, limit, left)
                )
            finally:
                # The thread may itself wait for this loop.
                own.shutdown(wait=False)

    async def stop(self, run_id: str) -> Polled:
        """End the run's poll after the round that runs; what it saw.

        Raises:
            NoResult: ``no_poll``: the run has none. ``internal_error``: it
                ended with an error, or because the service stops.
                ``call_in_flight``.
        """
        return await self._runs.run(run_id, lambda: self._stop(run_id))

    async def _stop(self, run_id: str) -> Polled:
        if run_id not in self._polls:
            raise Refused("no_poll")
        ended, poll = self._polls[run_id]
        ended.set()
        try:
            return await poll
        finally:
            del self._polls[run_id]


def applications(verifier: Verifier) -> dict[str, Callable[..., Awaitable[None]]]:
    """Each socket's application, by the socket's name."""
    app = application(verifier.standing)
    for phase, (body, most) in ROUTES.items():
        _route(app, verifier, phase, body, most)

    @app.post("/runs/{run_id}/resolution-poll/start")
    async def start(run_id: str, request: Request) -> Response:
        await verifier.standing.known()
        given = Restricted(await asked(Polls, request, BODY_LIMIT))
        return _answer(await verifier.start(run_named(run_id), given))

    @app.post("/runs/{run_id}/resolution-poll/stop")
    async def stop(run_id: str, request: Request) -> Response:
        await verifier.standing.known()
        await asked(Nothing, request, BODY_LIMIT)
        return _answer(await verifier.stop(run_named(run_id)))

    return {"api": app}


def _answer(said: Model) -> Response:
    return JSONResponse(said.model_dump(mode="json"))


def _route(app: FastAPI, verifier: Verifier, phase: Phase, body: type[Asked], most: int) -> None:
    @app.post(f"/runs/{{run_id}}/{phase}")
    async def answer(run_id: str, request: Request) -> Response:
        await verifier.standing.known()
        given: Restricted[Asked] = Restricted(await asked(body, request, most))
        return _answer(await verifier.phase(phase, run_named(run_id), given))
