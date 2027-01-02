"""The injector as a service: what it answers on its one socket, ``api``, for the orchestrator.

``POST /runs/<run>/setup``, ``POST /runs/<run>/inject`` and ``POST
/runs/<run>/cleanup-traces``, each with the same body
(`potka_injector.requests`) and answered with how the phase ended
(`potka_injector.phases`): 200, whether it was done or not. ``/healthz`` and
``/readyz`` beside them. Every other answer is one fixed word
(`potka_core.service`). ``events_unavailable`` may be said before a phase
begins and after one has ended, so no request is sent again on it.

**A phase is done once.** Each run's are taken in their order, each after
the one before was done, and all with the same body. What was begun is known
while the service runs; after a start it knows of no run.

**A phase is ended by nothing but its own end.** A caller that goes away
changes nothing: the phase goes on, and until it is over the run takes no
other request. At the service's stop the server first gives the requests
in flight their time; then a phase ends before its next step, and the stop
waits for it.

What a request holds and what a phase records is in no log line and in no
event: these have the run, the phase, how long it took and a cause of the
closed list.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from concurrent.futures import Executor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, ClassVar, Final

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from potka_core.events import Event, new_event
from potka_core.ids import check_id
from potka_core.logging import log_context
from potka_core.orchestrator import Orchestrator
from potka_core.restricted import Restricted
from potka_core.service import BROKEN, NoResult, OneAtATime, Standing, application, asked

from potka_injector.phases import PHASES, Limit, Outcome, Phase, Work
from potka_injector.requests import Asked
from potka_injector.settings import BODY_LIMIT

SERVICE: Final = "inject"
ENDED: Final = "phase"

log = logging.getLogger("potka.inject.app")


def ended_event(run_id: str, phase: Phase, done: bool) -> Event:
    """The event of a phase's end: that it ended and whether it was done, and no more."""
    return new_event(SERVICE, ENDED, {"run_id": run_id, "phase": phase, "done": done}, run_id)


class Refused(NoResult):
    """A phase that is not begun: it is not the one that comes next, or not this run's."""

    STATUS: ClassVar[Mapping[str, int]] = {
        **NoResult.STATUS,
        "phase_taken": 409,
        "another_instance": 409,
    }


@dataclass
class Begun:
    """How far a run has come.

    Attributes:
        digest: What its requests have in common.
        phases: How many of its phases were begun.
        done: Whether the last of them was done.
    """

    digest: str
    phases: int = 0
    done: bool = True


class Order:
    """Which phases each run has begun, while the service runs: each once, and in order."""

    def __init__(self) -> None:
        """Know of no run."""
        self._runs: Final[dict[str, Begun]] = {}

    def begin(self, run_id: str, phase: Phase, digest: str) -> Begun:
        """Take PHASE for the run; it is never given back.

        Raises:
            Refused: ``phase_taken``: it was begun before, or the phase
                before it was not done. ``another_instance``: the run's
                first request was another.
        """
        run = self._runs.get(run_id) or Begun(digest)
        if run.digest != digest:
            raise Refused("another_instance")
        if PHASES.index(phase) != run.phases or not run.done:
            raise Refused("phase_taken")
        self._runs[run_id] = run
        run.phases, run.done = run.phases + 1, False
        return run


class Injector:
    """The service behind the socket."""

    def __init__(
        self, *, standing: Standing, work: Work, orchestrator: Orchestrator, threads: Executor
    ) -> None:
        """Serve phases that WORK does.

        Args:
            standing: Whether the service may take work.
            work: What does a phase.
            orchestrator: The client of the orchestrator.
            threads: Where phases are worked on.
        """
        self.standing: Final = standing
        self._work: Final = work
        self._orchestrator: Final = orchestrator
        self._threads: Final = threads
        self._runs: Final = OneAtATime()
        self._order: Final = Order()
        self._stopping: Final = threading.Event()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """The service's own start and stop; the stop waits for the phases, which end early."""
        async with self.standing.running():
            try:
                yield
            finally:
                self._stopping.set()
                await self._runs.over()

    async def phase(self, phase: Phase, run_id: str, given: Restricted[Asked]) -> Outcome:
        """Do PHASE for the run, to its end whoever waits for it.

        Raises:
            NoResult: ``call_in_flight``: another phase of the run is not
                over. ``phase_taken`` or ``another_instance``: see `Order`.
                ``events_unavailable``: the phase has ended and the
                orchestrator did not take the event that says so.
                ``internal_error``: the phase ended with an error that is
                no outcome.
        """
        return await self._runs.run(run_id, lambda: self._phase(phase, run_id, given))

    async def _phase(self, phase: Phase, run_id: str, given: Restricted[Asked]) -> Outcome:
        run = self._order.begin(run_id, phase, given.reveal().digest())
        # From here and not from when a thread is free: the caller's own wait began too.
        limit = Limit(given.reveal().timeout_s, self._stopping)
        with log_context(run_id=run_id):
            began = time.monotonic()
            log.info("%s begins", phase)
            within = contextvars.copy_context()
            outcome: Outcome | None = None
            try:
                outcome = await asyncio.get_running_loop().run_in_executor(
                    self._threads, within.run, self._work, phase, run_id, given, limit
                )
            except Exception as error:
                log.error("%s ended with an error of its own: %s", phase, type(error).__name__)
            if outcome is None:
                # Not that error: whoever logs it writes its frames, which name the primitive.
                raise NoResult(BROKEN)
            run.done = outcome.done
            how = "done" if outcome.failure is None else outcome.failure.cause
            log.info("%s ended after %.1f s: %s", phase, time.monotonic() - began, how)
            if not await self._orchestrator.took(ended_event(run_id, phase, outcome.done)):
                log.error("the event of the end of %s was not taken", phase)
                raise NoResult("events_unavailable")
        return outcome


def applications(injector: Injector) -> dict[str, Callable[..., Awaitable[None]]]:
    """Each socket's application, by the socket's name."""
    app = application(injector.standing)
    for phase in PHASES:
        _route(app, injector, phase)
    return {"api": app}


def _route(app: FastAPI, injector: Injector, phase: Phase) -> None:
    @app.post(f"/runs/{{run_id}}/{phase}")
    async def answer(run_id: str, request: Request) -> Response:
        await injector.standing.known()
        given = Restricted(await asked(Asked, request, BODY_LIMIT))
        outcome = await injector.phase(phase, _run(run_id), given)
        said: dict[str, Any] = outcome.model_dump(mode="json")
        if outcome.done:
            del said["failure"]
        return JSONResponse(said)


def _run(run_id: str) -> str:
    """RUN_ID, when it has the form of a run's.

    Raises:
        NoResult: ``bad_request``.
    """
    try:
        return check_id(run_id)
    except ValueError:
        pass
    raise NoResult("bad_request")
