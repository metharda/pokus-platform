"""A service's client of the orchestrator: an artifact and an event, each taken or not."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from potka_core.client import async_client
from potka_core.events import new_event
from potka_core.orchestrator import MAX_ANSWER, Orchestrator, connected
from potka_testing.orchestrator import FakeOrchestrator, Fault, answer

pytestmark = pytest.mark.anyio
CONTENT = b"active\n"
SHA = hashlib.sha256(CONTENT).hexdigest()
EVENT = new_event("inject", "phase", {"done": True})


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def fake() -> AsyncIterator[FakeOrchestrator]:
    # A socket's path has a short limit: a directory of its own, with a short name.
    with tempfile.TemporaryDirectory(prefix="potka-") as directory:
        async with FakeOrchestrator(Path(directory)) as serving:
            yield serving


@pytest.fixture
async def client(fake: FakeOrchestrator) -> AsyncIterator[Orchestrator]:
    async with connected(fake.socket, 0.5) as http:
        yield Orchestrator(http, timeout_s=0.5)


async def test_what_is_taken_is_taken_once_and_the_same_again_is_well(
    client: Orchestrator, fake: FakeOrchestrator
) -> None:
    for _ in range(2):
        assert await client.kept(CONTENT) == SHA
        assert await client.took(EVENT)
    assert (fake.artifacts, fake.taken) == ({SHA: CONTENT}, [EVENT])
    assert fake.requests == [("PUT", f"/artifacts/{SHA}"), ("POST", "/events")] * 2


@pytest.mark.parametrize(
    "fault",
    [
        "drop",
        "silent",
        "stall",
        "trickle",
        "half",
        (204, b""),
        (404, b""),
        (500, b""),
        answer(301, b"", {"location": "/events"}),
        answer(201, b"x" * (MAX_ANSWER + 1)),
        answer(202, b"x" * (MAX_ANSWER + 1)),
        answer(201, b"", {"content-encoding": "gzip"}),
        answer(202, b"", {"content-encoding": "gzip"}),
        b"not http at all\r\n\r\n",
    ],
)
async def test_any_other_answer_is_none_and_nothing_is_tried_twice(
    client: Orchestrator, fake: FakeOrchestrator, fault: Fault
) -> None:
    fake.faults = {"artifact": fault, "event": fault}
    assert await asyncio.wait_for(client.kept(CONTENT), 5) is None
    assert await asyncio.wait_for(client.took(EVENT), 5) is False
    assert len(fake.requests) == 2


async def test_the_one_s_status_is_not_the_other_s(
    client: Orchestrator, fake: FakeOrchestrator
) -> None:
    fake.faults = {"artifact": (202, b""), "event": (201, b"")}
    assert (await client.kept(CONTENT), await client.took(EVENT)) == (None, False)


async def test_no_orchestrator_takes_nothing() -> None:
    async with async_client("/nonexistent/orch.sock") as http:
        client = Orchestrator(http, timeout_s=0.5)
        assert (await client.kept(CONTENT), await client.took(EVENT)) == (None, False)
