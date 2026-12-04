"""The executor as a service: what it answers on its two sockets, and what stands behind them.

Two sockets, each with an application of its own:

- ``agent``, for the agent runner: ``POST /tool-calls``, a call named by
  its session token.
- ``api``, for the orchestrator: a run's registration (``POST /targets``),
  its diagnosis (``PUT /targets/<run>/diagnosis``), the end of its agent's
  session (``DELETE /targets/<run>/session``) and of the run (``DELETE
  /targets/<run>``), and ``POST /tool-calls``, a call named by its run.

Both answer ``/healthz`` and ``/readyz``. **Who calls is the socket**: a
call on ``agent`` is the agent's, a call on ``api`` the orchestrator's, and
nothing in a request says otherwise.

What is answered is one of three kinds, never mixed: a result (200), a
caller's mistake (`potka_executor.errors.Refused`) or a failure of the
infrastructure (`potka_executor.errors.Failure`). **Every answer that is no
result has the executor's own body**, a fixed word and nothing of the
request: a request of the wrong shape, a path that is none, an error of the
executor's own. No answer is made from a request's content, and a path
with a slash too many is not redirected, since a redirect names what was
asked for.

A request's body is read to `BODY_LIMIT` and no further, and it is read as
its model or not at all: a key twice, a key the model has not, a value of
another type and a number JSON does not have are each a request of the
wrong shape. What a model sent (the tool's name, the arguments, what the
call says of itself) is any JSON there, and is judged by the pipeline.

**A call is ended by nothing but its own end.** It runs as a task of its
own: a caller that goes away while its call runs gets no answer, and the
call goes on to its row and its event. At the service's stop the calls
still running are ended, and each such run is closed by the pipeline.

**The start event** says that every run registered before it is lost. It
is sent when the service starts, and again at every registration and
every look at its readiness until the orchestrator has taken it. Until
then no run is registered, so that no run can be registered before the
event that would count it as lost.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any, Final, Literal

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from potka_core.ids import new_id
from potka_core.logging import log_context
from potka_tools.registry import FORBIDDEN, Registry
from pydantic import Field, JsonValue

from potka_executor.errors import Failure, Refused, Word
from potka_executor.handlers import nodes_text
from potka_executor.orchestrator import Orchestrator, failure_event, started_event
from potka_executor.pipeline import Asked, Pipeline
from potka_executor.policy import Caller
from potka_executor.release import Release
from potka_executor.results import Result
from potka_executor.sessions import (
    AGENT,
    ORCHESTRATOR,
    Diagnosed,
    Model,
    Registration,
    Sessions,
    ToolCallId,
    context_of,
)
from potka_executor.settings import BODY_LIMIT

log = logging.getLogger("potka.exec.app")

LIST_NODES: Final = "list_nodes"
NOT_FOUND: Final = "not_found"
NOT_ALLOWED: Final = "method_not_allowed"
BROKEN: Final = "internal_error"
"""What is answered, with 500, when the executor itself broke."""
MOST_DIGITS: Final = 20
"""The most digits a stated length is read with."""

NotReady = Literal[
    "bundle_unreadable",
    "bundle_changed",
    "start_event_not_taken",
    "policy_unavailable",
    "database_unavailable",
    "incus_unavailable",
]
"""Why the service is not ready."""
Probed = Literal["policy_unavailable", "database_unavailable", "incus_unavailable"]
"""What a probe of the service's readiness finds missing."""
Probe = Callable[[], object]
"""A question to something the executor needs, asked in a thread: it
returns when that answers as it should, and raises otherwise."""


class AgentCall(Model):
    """A call as the agent runner sends it."""

    session_token: str
    """What names the run: its session token. Any text is one that names
    a run or names none."""
    tool: JsonValue
    """The tool's name as the model gave it."""
    args: JsonValue
    """The arguments as the model gave them."""
    meta: JsonValue = Field(default=None, alias="_meta")
    """What the call says of itself, as the model gave it."""
    tool_call_id: ToolCallId


class OrchestratorCall(Model):
    """A call as the orchestrator sends it: one of its own, with nothing a model said of it."""

    run_id: str
    """The run. Any text is one that names a run or names none."""
    tool: JsonValue
    args: JsonValue
    tool_call_id: ToolCallId


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object of PAIRS, when no key is given twice."""
    made = dict(pairs)
    if len(made) != len(pairs):
        raise ValueError("a key twice")
    return made


def _no_number(text: str) -> Any:
    raise ValueError("not a JSON number")


def read[M: Model](model: type[M], body: bytes) -> M:
    """BODY as MODEL.

    Raises:
        Refused: ``bad_request``: BODY is no JSON, has a key twice or a
            number JSON does not have, or is not of the model's shape.
            The refusal carries nothing of the body, neither as its
            cause nor as its context.
    """
    made: M | None = None
    try:
        json.loads(body, object_pairs_hook=_once, parse_constant=_no_number)
        made = model.model_validate_json(body, strict=True)
    except (ValueError, RecursionError):
        # No JSON, JSON nested deeper than it can be read, or not the model's: the errors
        # hold what was sent, a token too, and go no further.
        made = None
    if made is None:
        raise Refused("bad_request")
    return made


def _answers(probe: Probe) -> str | None:
    """None when PROBE's side answers as it should; else the kind of the error it ended with."""
    try:
        probe()
    except Exception as error:  # whatever a probe ends with says: not ready
        return type(error).__name__
    return None


def _seen(task: asyncio.Future[Result]) -> None:
    """Take a call's end, so that a call whose caller went away leaves no error unseen.

    An error of the executor's own is logged by its kind: the caller that
    would have been told of it may be gone.
    """
    error = None if task.cancelled() else task.exception()
    if error is not None and not isinstance(error, Refused | Failure):
        log.error("a call ended with an error of the executor's own: %s", type(error).__name__)


def _looked_at(look: asyncio.Future[Any]) -> None:
    """Take a look's end: whoever asked for it may be gone."""
    if not look.cancelled():
        look.exception()


class Executor:
    """The service behind the two applications."""

    def __init__(
        self,
        *,
        registry: Registry,
        release: Release,
        sessions: Sessions,
        pipeline: Pipeline,
        orchestrator: Orchestrator,
        probes: Mapping[Probed, Probe],
    ) -> None:
        """Serve the runs SESSIONS knows, by the way PIPELINE takes.

        Args:
            registry: The release's registry.
            release: The release's bundle. When it is none to act on,
                no run is ever registered, so no call is ever taken.
            sessions: The runs; the pipeline's own.
            pipeline: The way every call takes.
            orchestrator: The client of the orchestrator.
            probes: What the service's readiness asks beside its own
                state, in the order in which a failure is named.
        """
        self._registry: Final = registry
        self._release: Final = release
        self._sessions: Final = sessions
        self._pipeline: Final = pipeline
        self._orchestrator: Final = orchestrator
        self._probes: Final = dict(probes)
        self._start: Final = started_event(new_id(), release.fault)
        self._taken = False
        self._sent = 0
        self._sending: Final = asyncio.Lock()
        self._told: str | None = "unknown"
        self._look: asyncio.Future[NotReady | None] | None = None
        self._calls: set[asyncio.Future[Result]] = set()

    @property
    def boot(self) -> str:
        """What names this start, as its event says it."""
        return str(self._start.data["boot"])

    async def started(self) -> bool:
        """Whether the orchestrator has taken this start's event; it is sent until it has.

        The same event each time: an event's ID is taken once. One request
        at a time, and whoever waited while another asked takes that
        answer, so that no queue of them stands behind an orchestrator
        that does not answer.
        """
        before = self._sent
        async with self._sending:
            if not self._taken and self._sent == before:
                taken = True
                try:
                    await self._orchestrator.event(self._start)
                except Failure:
                    taken = False
                self._taken = taken
                self._sent += 1
                if taken:
                    log.info("the start's event was taken")
        return self._taken

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """The service's own start and stop.

        At the start the start's event is sent, without waiting for it.
        At the stop every call that still runs is ended and waited for:
        the pipeline closes the run of each whose work was started.
        """
        if self._release.fault is not None:
            log.error("no run will be registered: %s", self._release.fault)
        first = asyncio.ensure_future(self.started())
        try:
            yield
        finally:
            ending: list[asyncio.Future[Any]] = [first, *self._calls]
            if self._look is not None:
                ending.append(self._look)
            for task in ending:
                task.cancel()
            await asyncio.gather(*ending, return_exceptions=True)

    async def ready(self) -> NotReady | None:
        """Why the service is not ready; None when it is.

        Ready means: the release's bundle is one to act on and is still
        what it was at the start, the orchestrator took the start's
        event, and the policy engine, the database and Incus answer.
        It is logged when it is another than at the look before.

        One look at a time: whoever asks while a look is out takes its
        answer, so that looks, however many come, ask the bundle, the
        policy engine, the database and Incus once at a time.
        """
        look = self._look
        if look is None:
            look = self._look = asyncio.ensure_future(self._once())
            look.add_done_callback(self._over)
            look.add_done_callback(_looked_at)
        return await asyncio.shield(look)

    def _over(self, look: asyncio.Future[NotReady | None]) -> None:
        if self._look is look:
            self._look = None

    async def _once(self) -> NotReady | None:
        """One look at the service's readiness, logged when it is another than the last."""
        reason, error = await self._looked()
        if reason != self._told:
            self._told = reason
            if reason is None:
                log.info("ready")
            elif error is None:
                log.warning("not ready: %s", reason)
            else:
                log.warning("not ready: %s (%s)", reason, error)
        return reason

    async def _looked(self) -> tuple[NotReady | None, str | None]:
        """Why the service is not ready, and the kind of the error a probe ended with."""
        # The start's event is sent again with a bundle's fault too: it says the fault.
        taken = await self.started()
        if self._release.fault is not None:
            return self._release.fault, None
        if not taken:
            return "start_event_not_taken", None
        changed = False
        try:
            await asyncio.to_thread(self._release.verify)
        except Failure:
            changed = True
        if changed:
            return "bundle_changed", None
        asked = [asyncio.to_thread(_answers, probe) for probe in self._probes.values()]
        for word, error in zip(self._probes, await asyncio.gather(*asked), strict=True):
            if error is not None:
                return word, error
        return None, None

    async def _tell(self, run_id: str, failed: Word) -> None:
        """Send the event of a failure that is no call's; that it is not taken changes nothing."""
        with log_context(run_id=run_id):
            log.error("a run was not registered: %s", failed)
        taken = True
        try:
            await self._orchestrator.event(failure_event(run_id, failed))
        except Failure:
            taken = False
        if not taken:
            with log_context(run_id=run_id):
                log.error("the event of the failure %s was not taken", failed)

    def _fits(self, registration: Registration) -> None:
        """Refuse a run this executor could not serve as it is registered.

        Raises:
            Refused: ``tool_not_carried_out``: the run names a tool of
                the release's registry for which this executor has
                neither a command nor a handler. ``nodes_too_large``:
                the run offers ``list_nodes``, and what that would
                answer is more than the tool may show.
        """
        if registration.registry_hash != self._registry.hash:
            # Another registry's names say nothing here; the registration is refused for it.
            return
        names = (*registration.tools, *registration.evidence_tools)
        for name in names:
            tool = self._registry.tool(name)
            # A forbidden tool is carried out by nothing, and the bundle denies it.
            known = tool is not None and tool.risk != FORBIDDEN
            if tool is not None and known and not self._pipeline.carries_out(tool):
                raise Refused("tool_not_carried_out")
        told = self._registry.tool(LIST_NODES)
        most = None if told is None else told.max_output_bytes
        if most is not None and LIST_NODES in names:
            if len(nodes_text(context_of(registration))) > most:
                raise Refused("nodes_too_large")

    async def register(self, registration: Registration) -> bool:
        """Register a run; True for a new one, False for the same registration again.

        Raises:
            Refused: As `Sessions.register` and `_fits`.
            Failure: ``events_unavailable``: the orchestrator has not
                taken this start's event. ``policy_unavailable``: the
                release's bundle is none to act on, or is no longer what
                it was at the start; the failure's event is sent.
        """
        if self._sessions.again(registration):
            # A run that is registered stays so: its registration again asks nothing anew.
            return False
        if not await self.started():
            raise Failure("events_unavailable")
        failed: Word | None = None
        try:
            # The bundle's files are read and hashed off the event loop.
            await asyncio.to_thread(self._release.verify)
        except Failure as failure:
            failed = failure.failure
        if failed is not None:
            await self._tell(registration.run_id, failed)
            raise Failure(failed)
        self._fits(registration)
        new = self._sessions.register(registration)
        if new:
            with log_context(run_id=registration.run_id):
                log.info("a run was registered")
        return new

    def diagnosed(self, run_id: str, said: Diagnosed) -> None:
        """Keep a run's latest diagnosis (`Sessions.diagnosed`)."""
        self._sessions.diagnosed(run_id, said)

    async def end_session(self, run_id: str) -> None:
        """End the agent's session of a run; back when nothing of the agent's is in flight.

        Raises:
            Failure: ``target_unusable``: the run was closed; its session is
                ended, and the end is not confirmed (`Sessions.end_session`).
        """
        try:
            await self._sessions.end_session(run_id)
        except Failure:
            with log_context(run_id=run_id):
                log.warning("the agent's session of a closed run has ended, not confirmed")
            raise
        with log_context(run_id=run_id):
            log.info("the agent's session of a run has ended")

    async def end_run(self, run_id: str) -> None:
        """End a run; back when its call in flight has ended and the run is forgotten."""
        await self._sessions.end_run(run_id)
        with log_context(run_id=run_id):
            log.info("a run has ended")

    async def call(self, asked: Asked) -> Result:
        """Take a call through the pipeline, as a task that only its own end ends.

        Raises:
            Refused: As `Pipeline.call`.
            Failure: As `Pipeline.call`.
        """
        task = asyncio.ensure_future(self._pipeline.call(asked))
        self._calls.add(task)
        task.add_done_callback(self._calls.discard)
        task.add_done_callback(_seen)
        # Whoever waits here may be ended, as when its caller went away: the call is not.
        return await asyncio.shield(task)


async def _body(request: Request) -> bytes:
    """A request's body, when it is no larger than `BODY_LIMIT`.

    Raises:
        Refused: ``bad_request``: the body is larger, is said to be, or
            did not come whole.
    """
    stated = request.headers.get("content-length", "0")
    taken = bytearray()
    # A length of more digits than any size has is none: it is not made a number.
    whole = stated.isascii() and stated.isdigit() and len(stated) <= MOST_DIGITS
    whole = whole and int(stated) <= BODY_LIMIT
    more = whole
    while more:
        message = await request.receive()
        # Anything but a piece of the body says that the caller went away.
        whole = message["type"] == "http.request"
        taken += message.get("body", b"") if whole else b""
        whole = whole and len(taken) <= BODY_LIMIT
        more = whole and bool(message.get("more_body", False))
    if not whole:
        raise Refused("bad_request")
    return bytes(taken)


def _own(request: Request, error: Exception) -> Response:
    """The answer of a refusal or of a failure: its own body under its own status."""
    if isinstance(error, Refused | Failure):
        return JSONResponse(error.body(), status_code=error.status)
    return JSONResponse({"detail": BROKEN}, status_code=500)


def _said(detail: str, status: int) -> Callable[[Request, Exception], Response]:
    """An answer of STATUS with the executor's own word, whatever the error holds."""

    def answer(request: Request, error: Exception) -> Response:
        return JSONResponse({"detail": detail}, status_code=status)

    return answer


def application(executor: Executor, caller: Caller) -> FastAPI:
    """The application of the socket whose callers are CALLER.

    Args:
        executor: The service.
        caller: Who calls on the socket: the agent, or the orchestrator.

    Returns:
        The application: the calls, the health and the readiness, and
        for the orchestrator a run's four requests.
    """
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    # A path with a slash too many is no path: a redirect would name what was asked for.
    app.router.redirect_slashes = False
    app.add_exception_handler(Refused, _own)
    app.add_exception_handler(Failure, _own)
    # No route here leaves a request to FastAPI to read; were one to, its refusal would
    # repeat what was sent.
    app.add_exception_handler(RequestValidationError, _said("bad_request", 422))
    app.add_exception_handler(404, _said(NOT_FOUND, 404))
    app.add_exception_handler(405, _said(NOT_ALLOWED, 405))
    app.add_exception_handler(Exception, _said(BROKEN, 500))

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> Response:
        reason = await executor.ready()
        if reason is None:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not ready", "reason": reason}, status_code=503)

    async def answered(asked: Asked) -> Response:
        result = await executor.call(asked)
        return JSONResponse(result.model_dump(mode="json"))

    if caller == AGENT:

        @app.post("/tool-calls")
        async def agent_call(request: Request) -> Response:
            call = read(AgentCall, await _body(request))
            return await answered(
                Asked(AGENT, call.session_token, call.tool_call_id, call.tool, call.args, call.meta)
            )

        return app

    @app.post("/tool-calls")
    async def orchestrator_call(request: Request) -> Response:
        call = read(OrchestratorCall, await _body(request))
        return await answered(
            Asked(ORCHESTRATOR, call.run_id, call.tool_call_id, call.tool, call.args, None)
        )

    @app.post("/targets")
    async def register(request: Request) -> Response:
        new = await executor.register(read(Registration, await _body(request)))
        return JSONResponse({"status": "registered"}, status_code=201 if new else 200)

    @app.put("/targets/{run_id}/diagnosis")
    async def diagnosis(run_id: str, request: Request) -> Response:
        executor.diagnosed(run_id, read(Diagnosed, await _body(request)))
        return Response(status_code=204)

    @app.delete("/targets/{run_id}/session")
    async def end_session(run_id: str) -> Response:
        await executor.end_session(run_id)
        return Response(status_code=204)

    @app.delete("/targets/{run_id}")
    async def end_run(run_id: str) -> Response:
        await executor.end_run(run_id)
        return Response(status_code=204)

    return app


def applications(executor: Executor) -> dict[str, Callable[..., Awaitable[None]]]:
    """Each socket's application, by the socket's name."""
    return {"agent": application(executor, AGENT), "api": application(executor, ORCHESTRATOR)}
