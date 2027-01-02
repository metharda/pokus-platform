"""What the services that change and judge a run's targets have in common.

- **An answer that is no result** (`NoResult`) has the service's own body:
  one word of a closed list and nothing of the request. So has a path that
  is none, a request of the wrong shape and an error of the service's own.
- **The start event** says that what the service knew of any run is lost.
  It is sent when the service starts, and again at every look at its
  readiness and at every request for work, until the orchestrator has taken
  it. Until then no work is taken.
- **One request of a run at a time** (`OneAtATime`).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from concurrent.futures import Executor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, ClassVar, Final

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.exceptions import HTTPException

from potka_core.bodies import Model, read, taken
from potka_core.events import new_event
from potka_core.ids import check_id, new_id
from potka_core.orchestrator import STARTED, Orchestrator

NOT_FOUND: Final = "not_found"
NOT_ALLOWED: Final = "method_not_allowed"
BROKEN: Final = "internal_error"
"""What is answered, with 500, when the service itself broke."""
FAILED: Final = 503
NOT_TAKEN: Final = "start_event_not_taken"
"""Why a service is not ready whose start the orchestrator does not know of."""

Probe = Callable[[], object]
"""A question to something the service needs, asked in a thread: it
returns when that answers as it should, and raises otherwise."""


class NoResult(Exception):
    """A request that has no result: its caller's mistake, or a failure of what the service needs.

    Attributes:
        STATUS: Every word, with the status it is answered with. A
            service adds its own.
        word: Why, one of these words.
        status: The word's status.
    """

    STATUS: ClassVar[Mapping[str, int]] = {
        "bad_request": 422,
        "call_in_flight": 409,
        "events_unavailable": FAILED,
        BROKEN: 500,
    }

    def __init__(self, word: str) -> None:
        """Keep the word; the message is the word and nothing of the request.

        Raises:
            ValueError: WORD is none of the closed list.
        """
        if word not in self.STATUS:
            raise ValueError("not a word of the closed list")
        super().__init__(word)
        self.word: Final = word
        self.status: Final = self.STATUS[word]

    def body(self) -> dict[str, str]:
        """The answer's body: a failure is told apart from a caller's mistake."""
        return {"failure" if self.status == FAILED else "detail": self.word}


def answers(probe: Probe) -> str | None:
    """None when PROBE's side answers as it should; else the kind of the error it ended with."""
    try:
        probe()
    except Exception as error:  # whatever a probe ends with says: not ready
        return type(error).__name__
    return None


class Standing:
    """Whether a service may take work: its start is known, and what it needs answers."""

    def __init__(
        self,
        service: str,
        orchestrator: Orchestrator,
        probes: Mapping[str, Probe],
        log: logging.Logger,
    ) -> None:
        """Stand for SERVICE.

        Args:
            service: The service's name.
            orchestrator: Its client of the orchestrator.
            probes: What its readiness asks, by the word that says what
                is missing, in the order in which one is named. Each ends
                by itself, in a time of its own: a look waits for it.
            log: Where it says that it is ready, or why not.
        """
        self._orchestrator: Final = orchestrator
        self._probes: Final = dict(probes)
        self._log: Final = log
        self.boot: Final = new_id()
        """What names this start, as its event says it."""
        self._start: Final = new_event(service, STARTED, {"boot": self.boot})
        self._taken = False
        self._sent = 0
        self._sending: Final = asyncio.Lock()
        self._told: str | None = "unknown"
        self._look: asyncio.Future[str | None] | None = None

    async def started(self) -> bool:
        """Whether the orchestrator has taken this start's event; it is sent until it has.

        The same event each time: an event's ID is taken once. One request
        at a time, and whoever waited while another asked takes that
        answer.
        """
        before = self._sent
        async with self._sending:
            if not self._taken and self._sent == before:
                self._taken = await self._orchestrator.took(self._start)
                self._sent += 1
        return self._taken

    async def known(self) -> None:
        """Go on only when the orchestrator knows of this start: before any work is taken.

        Raises:
            NoResult: ``events_unavailable``: it has not taken the event.
        """
        if not await self.started():
            raise NoResult("events_unavailable")

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Send the start's event without waiting for it; at the stop, end what still asks."""
        first = asyncio.ensure_future(self.started())
        try:
            yield
        finally:
            ending: list[asyncio.Future[Any]] = [first]
            if self._look is not None:
                ending.append(self._look)
            for task in ending:
                task.cancel()
            await asyncio.gather(*ending, return_exceptions=True)

    async def ready(self) -> str | None:
        """Why the service is not ready; None when it is.

        One look at a time: whoever asks while a look is out takes its
        answer, and may go away without ending it.
        """
        if self._look is None or self._look.done():
            self._look = asyncio.ensure_future(self._looked())
        return await asyncio.shield(self._look)

    async def _looked(self) -> str | None:
        """One look at the readiness, logged when it is another than the last."""
        reason: str | None = NOT_TAKEN
        error: str | None = None
        if await self.started():
            asked = [asyncio.to_thread(answers, probe) for probe in self._probes.values()]
            ends = zip(self._probes, await asyncio.gather(*asked), strict=True)
            reason, error = next(((word, end) for word, end in ends if end), (None, None))
        if reason != self._told:
            self._told = reason
            if reason is None:
                self._log.info("ready")
            else:
                self._log.warning("not ready: %s%s", reason, f" ({error})" if error else "")
        return reason


_UTC: Final = r"^[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}\.[0-9]{6}Z$"


class Moment(Model):
    """A time, twice: for a reader, and for a difference that no change of the clock can touch."""

    utc: Annotated[str, Field(pattern=_UTC)]
    """In UTC, to the microsecond."""
    monotonic_ns: Annotated[int, Field(ge=0)]
    """The host's monotonic clock, which its services share."""


def now() -> Moment:
    """This moment."""
    utc = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return Moment(utc=utc, monotonic_ns=time.monotonic_ns())


class OneAtATime:
    """The runs that have work which is not over."""

    def __init__(self) -> None:
        """Know of none."""
        self._running: Final[dict[str, asyncio.Future[Any]]] = {}

    async def run[T](self, run_id: str, work: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """WORK's result; until WORK has ended, RUN_ID has no other.

        WORK is a task of its own: whoever waits here may go away, and it
        goes on to its end. What it waits for in a thread is over when the
        thread says so, so nothing of a run's ever meets the work after it.
        An error of it is given to whoever waits and to no one else, so
        WORK says itself what there is to say of one. A request's body is
        read before this, since a caller may take any time to send one.

        Raises:
            NoResult: ``call_in_flight``: RUN_ID has work that is not over.
        """
        if run_id in self._running:
            raise NoResult("call_in_flight")
        task = self._running[run_id] = asyncio.ensure_future(work())
        task.add_done_callback(lambda ended: self._ended(run_id, ended))
        return await asyncio.shield(task)

    def _ended(self, run_id: str, task: asyncio.Future[Any]) -> None:
        del self._running[run_id]
        if not task.cancelled():
            # Seen, or the loop would log the frames of an error that no one waits for.
            task.exception()

    async def over(self) -> None:
        """Back when no run has work, however each ended; whoever waits here ends none of it."""
        while self._running:
            await asyncio.wait(list(self._running.values()))


async def worked[T](threads: Executor, log: logging.Logger, what: str, work: Callable[[], T]) -> T:
    """WORK's result, done in one of THREADS, whose log lines have this task's context.

    Raises:
        NoResult: WORK's own, or ``internal_error`` when it ended with any
            other error: LOG says that WHAT did, and the error's kind alone.
    """
    within = contextvars.copy_context()
    refused: NoResult
    try:
        return await asyncio.get_running_loop().run_in_executor(threads, within.run, work)
    except NoResult as error:
        refused = type(error)(error.word)
    except Exception as error:
        log.error("%s ended with an error of its own: %s", what, type(error).__name__)
        refused = NoResult(BROKEN)
    # Not the error itself: whoever logs one writes its frames, which name what was asked.
    raise refused


def run_named(run_id: str) -> str:
    """RUN_ID, as a path has it, when it has the form of a run's.

    Raises:
        NoResult: ``bad_request``.
    """
    try:
        return check_id(run_id)
    except ValueError:
        pass
    raise NoResult("bad_request")


async def asked[M: Model](model: type[M], request: Request, most: int) -> M:
    """The body of REQUEST as MODEL, when it has no more than MOST bytes.

    Raises:
        NoResult: ``bad_request``, which carries nothing of the body.
    """
    body = await taken(request, most)
    made = None if body is None else read(model, body)
    if made is None:
        raise NoResult("bad_request")
    return made


def said(detail: str, status: int) -> Callable[[Request, Exception], Response]:
    """An answer of STATUS with the service's own word, whatever the error holds."""

    def answer(request: Request, error: Exception) -> Response:
        return JSONResponse({"detail": detail}, status_code=status)

    return answer


def _framework(request: Request, error: Exception) -> Response:
    """The answer of an error of the framework's: its text is none, its status says whose it is."""
    if isinstance(error, HTTPException) and error.status_code >= 500:
        return JSONResponse({"detail": BROKEN}, status_code=500)
    return JSONResponse({"detail": "bad_request"}, status_code=422)


def _own(request: Request, error: Exception) -> Response:
    """The answer of a request that has no result: its own body under its own status."""
    if isinstance(error, NoResult):
        return JSONResponse(error.body(), status_code=error.status)
    return JSONResponse({"detail": BROKEN}, status_code=500)


def application(standing: Standing) -> FastAPI:
    """An application with the health and the readiness, whose every other answer is fixed.

    No answer of it is made from a request's content. The service adds
    its routes, which read a body with `asked` and never leave one to the
    framework.
    """
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    # A path with a slash too many is no path: a redirect would name what was asked for.
    app.router.redirect_slashes = False
    app.add_exception_handler(NoResult, _own)
    # Were a route to leave a request to the framework, its refusal would repeat what was sent.
    app.add_exception_handler(RequestValidationError, said("bad_request", 422))
    # Starlette's own class: the framework's, which repeats its text, stands for this one.
    app.add_exception_handler(HTTPException, _framework)
    app.add_exception_handler(404, said(NOT_FOUND, 404))
    app.add_exception_handler(405, said(NOT_ALLOWED, 405))
    app.add_exception_handler(Exception, said(BROKEN, 500))

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> Response:
        reason = await standing.ready()
        if reason is None:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not ready", "reason": reason}, status_code=FAILED)

    return app
