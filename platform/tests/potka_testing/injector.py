"""The injector's service for the tests, in the test's own loop, around work of the tests.

`body` is a whole request, and `served` the service behind the gate that
stands before it on a host, asked as the orchestrator asks it. Its phases are
done by `Phases`, which a test holds and ends as it likes.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from potka_core.client import async_client
from potka_core.ids import new_id
from potka_core.limits import Limit
from potka_core.orchestrator import Orchestrator
from potka_core.peer import allowlist
from potka_core.restricted import Restricted
from potka_core.server import Gate
from potka_core.service import Standing
from potka_injector.app import Injector, applications
from potka_injector.phases import Outcome, Phase, Work
from potka_injector.requests import Asked

from potka_testing.executor import ORCHESTRATOR, PRINCIPALS, asking
from potka_testing.orchestrator import FakeOrchestrator

RUN = new_id()
UNIT = "secret-of-the-fault.service"
"""A name only the steps hold: it is in no log line and in no event."""


def node(instance: str, **more: Any) -> dict[str, Any]:
    """A node of a request."""
    return {
        "instance": instance,
        "kind": "container",
        "readable_paths": ["/etc/app", "/var/log/app"],
        "patchable_paths": ["/etc/app"],
        "fault_write_paths": ["/etc/app"],
        **more,
    }


def step(name: str = "systemd.action", **params: Any) -> dict[str, Any]:
    """A step of a request: without more, one that stops `UNIT` on the node web."""
    return {"primitive": name, "params": {"node": "web", "unit": UNIT, "action": "stop", **params}}


def body(**more: Any) -> dict[str, Any]:
    """A request for a run of two nodes, whose fault is one step; MORE replaces its parts."""
    return {
        "run": {"nodes": {"web": node("b-web-1"), "db": node("b-db-1")}},
        "setup": [],
        "inject": [step()],
        "otel": {"web": "host.name=web,potka.run=1", "db": "host.name=db,potka.run=1"},
        "timeout_s": 60,
        **more,
    }


@dataclass
class Phases:
    """What does the phases: it keeps what it was given and answers as it is told.

    Attributes:
        outcome: What a phase ends with, or the error it ends with.
        go: What a phase waits for before it ends.
        given: The phase, the run, the request and the limit of each, in order.
        seen: The names of the threads they were worked on in.
    """

    outcome: Outcome | Exception = field(default_factory=lambda: Outcome(done=True, record={}))
    go: threading.Event = field(default_factory=threading.Event)
    given: list[tuple[Phase, str, Restricted[Asked], Limit]] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.go.set()

    def __call__(
        self, phase: Phase, run_id: str, asked: Restricted[Asked], limit: Limit
    ) -> Outcome:
        self.given.append((phase, run_id, asked, limit))
        self.seen.append(threading.current_thread().name)
        logging.getLogger("potka.tests.phases").info("at work")
        assert self.go.wait(20)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@dataclass
class Served:
    """The service and what stands around it."""

    injector: Injector
    phases: Phases
    fake: FakeOrchestrator
    http: httpx.AsyncClient

    async def ask(
        self, phase: str = "setup", run_id: str = RUN, **more: Any
    ) -> tuple[int, dict[str, Any]]:
        """The status and the body of the answer to a whole request."""
        answer = await self.http.post(f"/runs/{run_id}/{phase}", json=body(**more))
        return answer.status_code, answer.json()


@contextlib.asynccontextmanager
async def served(
    directory: Path, *, threads: int = 4, fault: Any = None, work: Work | None = None
) -> AsyncIterator[Served]:
    """The service, started; the orchestrator listens in DIRECTORY and does FAULT with events.

    The phases are done by WORK, or by the service's `phases` without one. An error
    that leaves the application, which a server would log, is raised in the test.
    """
    phases = Phases()
    async with FakeOrchestrator(directory) as fake, async_client(fake.socket) as client:
        if fault is not None:
            fake.faults["event"] = fault
        orchestrator = Orchestrator(client, 2.0)
        standing = Standing("inject", orchestrator, {}, logging.getLogger("potka.inject.app"))
        (sock,) = PRINCIPALS.sockets_of("inject")
        with ThreadPoolExecutor(threads, thread_name_prefix="phase") as pool:
            injector = Injector(
                standing=standing, work=work or phases, orchestrator=orchestrator, threads=pool
            )
            gate = Gate(applications(injector), {sock.name: allowlist(PRINCIPALS, sock)})
            async with (
                injector.running(),
                asking(gate, sock.name, ORCHESTRATOR, raises=True) as http,
            ):
                yield Served(injector, phases, fake, http)
