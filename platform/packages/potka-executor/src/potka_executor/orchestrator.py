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

import hashlib
import json
from typing import Annotated, Any, Final, Literal, Self

import httpx
from potka_core import orchestrator
from potka_core.bodies import Model
from potka_core.canonical import canonical_json
from potka_core.events import Event, new_event
from potka_core.ids import Id
from potka_core.orchestrator import JSON, STARTED
from potka_core.orchestrator import MAX_ANSWER as MAX_ANSWER
from potka_core.orchestrator import connected as connected
from potka_tools.registry import Name
from pydantic import Field, JsonValue, model_validator

from potka_executor.errors import Failure
from potka_executor.errors import Word as FailureWord
from potka_executor.policy import Effect, Sha256, Word
from potka_executor.release import Fault
from potka_executor.results import Status
from potka_executor.sessions import ToolCallId

SERVICE: Final = "exec"
APPROVALS: Final = "/approval-requests"

CALL: Final = "tool-call"
FAILURE: Final = "failure"

NOTHING: Final = hashlib.sha256(b"").hexdigest()
"""The name of the artifact that holds no byte."""

Answer = Literal["approved", "denied", "timeout"]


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


class Orchestrator(orchestrator.Orchestrator):
    """The executor's client of the orchestrator."""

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
        name = await self.kept(content)
        if name is None:
            raise Failure("artifact_unavailable")
        return name

    async def event(self, event: Event) -> None:
        """Have EVENT taken.

        Raises:
            Failure: ``events_unavailable``: any answer but that it was taken.
        """
        if not await self.took(event):
            raise Failure("events_unavailable")
