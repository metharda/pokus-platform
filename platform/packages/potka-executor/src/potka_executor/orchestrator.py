"""What the executor asks of the orchestrator: an approval, an artifact kept, an event taken.

Three requests, on the orchestrator's socket for services:

- **An approval** (``POST /approval-requests``). The request names the call
  by its record's ID and carries the checked arguments. The orchestrator
  holds it until it is decided and answers ``approved``, ``denied`` or
  ``timeout``; it answers ``timeout`` by itself when the run's time for an
  approval is over. The executor waits a little longer than that, and no
  longer.
- **An artifact** (``PUT /artifacts/<sha256>``): the bytes, named by their
  SHA-256, which the client takes itself. 201 when it is new, 200 when it
  was there already.
- **An event** (``POST /events``): one CloudEvent. 202; an event's ID is
  taken once, and the same again changes nothing.

Each has one failure, and any answer but the ones named here is that
failure: no answer in time, a connection that broke, another status, a
body that is not what was agreed. Nothing is tried twice. A failure is
never a denial: no approval is no decision, and nothing runs on it.

The wait for an approval can be given up: when the task that waits is
cancelled, the request ends and its connection is closed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Annotated, Any, Final, Literal, Self

import httpx
from potka_core.canonical import canonical_json
from potka_core.client import BASE_URL
from potka_core.events import Event, event_json, new_event
from potka_core.ids import Id
from potka_tools.registry import Name
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from potka_executor.errors import Failure
from potka_executor.errors import Word as FailureWord
from potka_executor.policy import Effect, Sha256, Word
from potka_executor.release import Fault
from potka_executor.results import Status
from potka_executor.sessions import ToolCallId

SERVICE: Final = "exec"
APPROVALS: Final = "/approval-requests"
ARTIFACTS: Final = "/artifacts/"
EVENTS: Final = "/events"
JSON: Final = "application/json"
BYTES: Final = "application/octet-stream"
CLOUDEVENT: Final = "application/cloudevents+json"
MAX_ANSWER: Final = 4096
"""The most bytes of an answer that are read: each is a few dozen."""

CALL: Final = "tool-call"
FAILURE: Final = "failure"
STARTED: Final = "started"

NOTHING: Final = hashlib.sha256(b"").hexdigest()
"""The name of the artifact that holds no byte."""

Answer = Literal["approved", "denied", "timeout"]


class Model(BaseModel):
    """A part of what is sent: no key it does not know, nothing converted, no input in an error."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


class ApprovalRequest(Model):
    """A call that needs an approval before it may run."""

    run_id: Id
    tool_call: Annotated[int, Field(ge=1)]
    """The ID of the call's record."""
    tool: Name
    args: dict[str, str | int]
    """The checked arguments, a text in full."""
    meta: dict[str, JsonValue]
    """What the call stated of itself, checked."""
    risk: Literal["low", "medium", "high"]
    rule_id: Word
    """The rule that required the approval."""


class Output(Model):
    """What became of one stream of a command's output."""

    size: Annotated[int, Field(ge=0)]
    """How many bytes the command wrote; with `at_least`, a bound from below."""
    at_least: bool
    """Whether the size was counted only so far."""
    kept: Annotated[int, Field(ge=0)]
    """How many of them are in the artifact."""
    sha256: Sha256
    """The artifact: the SHA-256 of the kept bytes."""
    cut: bool
    """Whether the artifact holds less than was written."""

    @model_validator(mode="after")
    def _counted(self) -> Self:
        if self.kept > self.size:
            raise ValueError("no more is kept than was written")
        if self.kept == 0 and self.sha256 != NOTHING:
            raise ValueError("an artifact of no bytes has the SHA-256 of none")
        if self.cut != (self.at_least or self.kept < self.size):
            raise ValueError("an output is cut exactly when less is kept than was written")
        return self


class CallData(Model):
    """What the event of a call holds: no argument and nothing of its output."""

    run_id: Id
    tool_call_id: ToolCallId
    """The call's ID as its caller gave it; it is recorded here and nowhere else."""
    tool_call: Annotated[int, Field(ge=1)]
    """The ID of the call's record."""
    step: Annotated[int, Field(ge=1)]
    """The call's number among its caller's calls of the run."""
    tool: Annotated[str, Field(pattern=r"^([a-z][a-z0-9_]{0,62})?$")]
    """The tool's name as recorded: empty for a name that is none."""
    valid: bool
    effect: Effect
    rule_id: Word
    status: Status
    """The result's status."""
    stdout: Output | None = None
    """What became of the command's output; None when none ran."""
    stderr: Output | None = None


def call_event(data: CallData) -> Event:
    """The event of a call that has its result."""
    return new_event(SERVICE, CALL, data.model_dump(mode="json"), subject=data.run_id)


class FailureData(Model):
    """What the event of a failure holds."""

    run_id: Id
    failure: FailureWord


class StartData(Model):
    """What the event of a start holds."""

    boot: Id
    """What names this start: an ID made anew each time."""
    fault: Fault | None = None
    """Why the executor registers no run, when it started without a
    bundle to act on; None when it has one."""


def failure_event(run_id: str, failure: FailureWord) -> Event:
    """The event of a call that ended as a failure of the infrastructure.

    Raises:
        pydantic.ValidationError: RUN_ID is no run's ID, or FAILURE no
            word of the closed list.
    """
    data = FailureData(run_id=run_id, failure=failure)
    return new_event(SERVICE, FAILURE, data.model_dump(mode="json"), subject=data.run_id)


def started_event(boot: str, fault: Fault | None = None) -> Event:
    """The event of the executor's start: every run registered before it is lost.

    Raises:
        pydantic.ValidationError: BOOT is no ID, or FAULT no fault of
            the release's bundle.
    """
    data = StartData(boot=boot, fault=fault)
    return new_event(SERVICE, STARTED, data.model_dump(mode="json"))


def connected(path: str, timeout_s: float) -> httpx.AsyncClient:
    """A client of the orchestrator's socket for services at PATH.

    Its connections have no limit of their own. A run has one call at a
    time, and a call asks one thing at a time, so there are no more of
    them than runs; an approval that is held for hours then keeps no
    artifact and no event of another run waiting for a connection.
    """
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=16)
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=path, trust_env=False, limits=limits),
        base_url=BASE_URL,
        timeout=timeout_s,
        trust_env=False,
    )


def _decided(answer: tuple[int, bytes] | None) -> Answer | None:
    """The decision in ANSWER, when it is exactly one."""
    if answer is None or answer[0] != httpx.codes.OK:
        return None
    try:
        # Every object as the pairs it was written with: a key given twice is seen.
        said: Any = json.loads(answer[1], object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        return None
    if not isinstance(said, tuple) or len(said) != 1 or said[0][0] != "decision":
        return None
    decision = said[0][1]
    if decision == "approved":
        return "approved"
    if decision == "denied":
        return "denied"
    if decision == "timeout":
        return "timeout"
    return None


class Orchestrator:
    """The executor's client of the orchestrator."""

    def __init__(self, client: httpx.AsyncClient, timeout_s: float) -> None:
        """Ask through CLIENT.

        Args:
            client: A client of the orchestrator's socket for services.
            timeout_s: The seconds the orchestrator has to take an
                artifact or an event.
        """
        self._client: Final = client
        self._timeout_s: Final = timeout_s

    async def _ask(
        self, method: str, path: str, body: bytes, kind: str, within: float
    ) -> tuple[int, bytes] | None:
        """One request, once: its status and its body, or None when there is no whole answer.

        The answer must be whole WITHIN seconds of the asking, and no
        larger than `MAX_ANSWER`. A redirect is not followed.
        """
        headers = {"content-type": kind, "accept-encoding": "identity"}
        try:
            async with (
                asyncio.timeout(within),
                self._client.stream(
                    method,
                    path,
                    content=body,
                    headers=headers,
                    timeout=within,
                    follow_redirects=False,
                ) as response,
            ):
                if "content-encoding" in response.headers:
                    return None
                taken = bytearray()
                async for block in response.aiter_raw():
                    taken += block
                    if len(taken) > MAX_ANSWER:
                        return None
                return response.status_code, bytes(taken)
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, TimeoutError, OSError):
            return None

    async def approval(self, request: ApprovalRequest, wait_s: float) -> Answer:
        """Ask for REQUEST's approval and wait for its decision.

        Args:
            request: The call.
            wait_s: The seconds to wait: the run's time for an approval
                and the executor's grace beyond it.

        Returns:
            What was decided.

        Raises:
            Failure: ``approval_unavailable``: no decision in that time, a
                connection that broke, or any answer that is no decision.
        """
        body = canonical_json(request.model_dump(mode="json"))
        decision = _decided(await self._ask("POST", APPROVALS, body, JSON, wait_s))
        if decision is None:
            raise Failure("approval_unavailable")
        return decision

    async def artifact(self, content: bytes) -> str:
        """Have CONTENT kept as an artifact.

        Returns:
            Its name: the SHA-256 of CONTENT.

        Raises:
            Failure: ``artifact_unavailable``: any answer but that it was
                taken or was there already.
        """
        name = hashlib.sha256(content).hexdigest()
        answer = await self._ask("PUT", ARTIFACTS + name, content, BYTES, self._timeout_s)
        if answer is None or answer[0] not in (httpx.codes.CREATED, httpx.codes.OK):
            raise Failure("artifact_unavailable")
        return name

    async def event(self, event: Event) -> None:
        """Have EVENT taken.

        Raises:
            Failure: ``events_unavailable``: any answer but that it was taken.
        """
        answer = await self._ask("POST", EVENTS, event_json(event), CLOUDEVENT, self._timeout_s)
        if answer is None or answer[0] != httpx.codes.ACCEPTED:
            raise Failure("events_unavailable")
