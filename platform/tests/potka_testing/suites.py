"""What the executor and the orchestrator agree on, as checks that take the other side.

Each check is given the executor's client and the orchestrator's side, and
asks of that side only what `Side` names. Run with the tests' own
orchestrator they show what the executor expects; run with the real one
they show that it gives it.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from typing import Any, Final, NamedTuple, Protocol

from potka_core.events import Event
from potka_executor.orchestrator import (
    ApprovalRequest,
    CallData,
    Orchestrator,
    call_event,
    failure_event,
    started_event,
)

from potka_testing.registrations import RUN

RULE: Final = "approval_required"
BOOT: Final = "01JE4Z7Q8M5T2V9X3B6C1D0F4Z"


class Side(Protocol):
    """The orchestrator as a check sees it."""

    async def decide(self, tool_call: int, decision: str) -> None:
        """Decide the approval request of the call TOOL_CALL, which has arrived."""

    async def approval_requests(self) -> list[dict[str, Any]]:
        """The approval requests that were taken, in order."""

    async def artifact(self, sha256: str) -> bytes | None:
        """The artifact of that name, or None."""

    async def events(self) -> list[Event]:
        """The events that were taken, in order."""


Check = Callable[[Orchestrator, Side], Awaitable[None]]


def request(**changes: Any) -> ApprovalRequest:
    """An approval request of a restart, with CHANGES."""
    said: dict[str, Any] = {
        "run_id": RUN,
        "tool_call": 41,
        "tool": "restart_service",
        "args": {"node": "web", "service": "nginx.service"},
        "meta": {"action_confidence": 7, "rationale": "the unit is stopped"},
        "risk": "medium",
        "rule_id": RULE,
    }
    said.update(changes)
    return ApprovalRequest(**said)


def call_data(**changes: Any) -> CallData:
    """The data of a call's event, with CHANGES."""
    said: dict[str, Any] = {
        "run_id": RUN,
        "tool_call_id": "call-1",
        "tool_call": 41,
        "step": 1,
        "tool": "restart_service",
        "valid": True,
        "effect": "allow",
        "rule_id": "low_risk_allowed",
        "status": "ok",
    }
    said.update(changes)
    return CallData(**said)


# Approvals. A side may hold what others sent it: a check looks at its own alone.


async def _taken(side: Side, *numbers: int) -> list[dict[str, Any]]:
    """The approval requests of the calls NUMBERS that SIDE took, in order."""
    return [taken for taken in await side.approval_requests() if taken["tool_call"] in numbers]


async def _asked(client: Orchestrator, side: Side, asking: ApprovalRequest) -> asyncio.Future[str]:
    """Ask for an approval, and come back when the side has the request."""
    asked: asyncio.Future[str] = asyncio.ensure_future(client.approval(asking, 30))
    for _ in range(200):
        if await _taken(side, asking.tool_call) or asked.done():
            break
        await asyncio.sleep(0.05)
    # Held until it is decided.
    assert not asked.done() and len(await _taken(side, asking.tool_call)) == 1
    return asked


async def an_approval_is_what_was_decided(client: Orchestrator, side: Side) -> None:
    for number, decision in enumerate(("approved", "denied"), 41):
        asked = await _asked(client, side, request(tool_call=number))
        await side.decide(number, decision)
        assert await asyncio.wait_for(asked, 10) == decision
    assert [taken["tool_call"] for taken in await _taken(side, 41, 42)] == [41, 42]


async def an_approval_request_carries_the_call_and_nothing_else(
    client: Orchestrator, side: Side
) -> None:
    text = "worker_processes 2;\n" * 3
    asking = request(tool_call=43, tool="apply_config_patch", args={"node": "web", "diff": text})
    asked = await _asked(client, side, asking)
    await side.decide(43, "approved")
    assert await asyncio.wait_for(asked, 10) == "approved"
    assert await _taken(side, 43) == [
        {
            "run_id": RUN,
            "tool_call": 43,
            "tool": "apply_config_patch",
            # A text in full, as it was checked.
            "args": {"node": "web", "diff": text},
            "meta": {"action_confidence": 7, "rationale": "the unit is stopped"},
            "risk": "medium",
            "rule_id": RULE,
        }
    ]


async def an_approval_that_is_not_decided_in_its_time_is_a_timeout(
    client: Orchestrator, side: Side
) -> None:
    # The orchestrator's own answer when the run's time for an approval is over: the
    # side is made with a short one, and the executor waits longer than that.
    assert await client.approval(request(tool_call=44), 30) == "timeout"
    assert len(await _taken(side, 44)) == 1


# Artifacts.


async def an_artifact_is_kept_under_the_sha256_of_its_bytes(
    client: Orchestrator, side: Side
) -> None:
    for content in (b"active\n", b"", bytes(range(256)) * 64):
        name = await client.artifact(content)
        assert name == hashlib.sha256(content).hexdigest()
        assert await side.artifact(name) == content


async def an_artifact_that_is_there_already_is_taken_again(
    client: Orchestrator, side: Side
) -> None:
    first = await client.artifact(b"the same output\n")
    assert await client.artifact(b"the same output\n") == first
    assert await side.artifact(first) == b"the same output\n"


# Events.


async def an_event_is_taken_as_it_was_sent(client: Orchestrator, side: Side) -> None:
    sent = [call_event(call_data()), failure_event(RUN, "incus_unavailable"), started_event(BOOT)]
    for event in sent:
        await client.event(event)
    ours = {event.id for event in sent}
    assert [event for event in await side.events() if event.id in ours] == sent
    assert [event.type for event in sent] == [
        "potka.exec.tool-call",
        "potka.exec.failure",
        "potka.exec.started",
    ]


async def an_event_s_id_is_taken_once(client: Orchestrator, side: Side) -> None:
    event = failure_event(RUN, "output_lost")
    await client.event(event)
    # The same again is taken, and changes nothing.
    await client.event(event)
    assert [taken for taken in await side.events() if taken.id == event.id] == [event]


APPROVALS: Final[tuple[Check, ...]] = (
    an_approval_is_what_was_decided,
    an_approval_request_carries_the_call_and_nothing_else,
)
APPROVAL_TIMEOUTS: Final[tuple[Check, ...]] = (
    an_approval_that_is_not_decided_in_its_time_is_a_timeout,
)
"""Checks for a side whose time for an approval is a moment."""
ARTIFACTS: Final[tuple[Check, ...]] = (
    an_artifact_is_kept_under_the_sha256_of_its_bytes,
    an_artifact_that_is_there_already_is_taken_again,
)
EVENTS: Final[tuple[Check, ...]] = (
    an_event_is_taken_as_it_was_sent,
    an_event_s_id_is_taken_once,
)


# The end of an agent's session, as the executor answers it. The orchestrator's client
# is held to these: it goes on to verify a run only on the one that confirms.


class SessionEnd(NamedTuple):
    """An answer to the end of an agent's session.

    Attributes:
        status: The answer's status.
        body: The answer's body, byte for byte.
        confirmed: Whether nothing of the agent's is in flight in the
            run's targets, so that what is measured next is not the
            agent's doing.
    """

    status: int
    body: bytes
    confirmed: bool


SESSION_ENDED: Final = SessionEnd(204, b"", confirmed=True)
SESSION_OF_A_CLOSED_RUN: Final = SessionEnd(503, b'{"failure":"target_unusable"}', confirmed=False)
"""The session is ended; a command may still run in a target, and the run is invalid.

The answer of a closed run whenever its session's end is asked for: after
an end that was confirmed, too, when a call of the orchestrator's own has
closed the run since.
"""
SESSION_OF_NO_RUN: Final = SessionEnd(404, b'{"detail":"unknown_run"}', confirmed=False)
SESSION_ENDS: Final[tuple[SessionEnd, ...]] = (
    SESSION_ENDED,
    SESSION_OF_A_CLOSED_RUN,
    SESSION_OF_NO_RUN,
)
"""The answers the executor has for a session's end while it serves.

Not among them: what a service answers at its stop, and to an error of
its own.
"""
