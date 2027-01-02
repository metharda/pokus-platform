"""The verifier's service for the tests, in the test's own loop, around work of the tests.

`body` is a whole request of each phase, and `served` the service behind the
gate that stands before it on a host, asked as the orchestrator asks it. Its
phases are done by `Phases`, which a test holds and ends as it likes, and its
rows are taken by `Rows`.

`Bench` is a run's targets for the verifier's own work: the two nodes of
`potka_testing.targets` with an application that a test changes, what they
were asked, and what a phase left.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from potka_core.bodies import Model
from potka_core.client import async_client
from potka_core.ids import new_id
from potka_core.limits import Limit
from potka_core.orchestrator import Orchestrator
from potka_core.peer import allowlist
from potka_core.restricted import Restricted
from potka_core.server import Gate
from potka_core.service import Moment, NoResult, Standing, now
from potka_db.calls import RecordError
from potka_db.probes import ProbeResult, ProbeResults
from potka_incus.inside import Ended, Execution, Inside
from potka_primitives.context import Targets
from potka_verifier.answers import Decided, Entry, Polled, Refused
from potka_verifier.app import ROUTES, Verifier, applications
from potka_verifier.judge import Judge
from potka_verifier.phases import Left, Phase, Work
from potka_verifier.requests import Asked, Polls, Run

from potka_testing import targets
from potka_testing.executor import ORCHESTRATOR, PRINCIPALS, asking
from potka_testing.fake_incus import client
from potka_testing.orchestrator import FakeOrchestrator
from potka_testing.target_trees import Trees
from potka_testing.target_units import Units

RUN = new_id()
UNIT = "secret-of-the-scenario.service"
"""A name only the probes hold: it is in no log line and in no event."""
KEY = "5a" * 32


def node(instance: str, address: str, **more: Any) -> dict[str, Any]:
    """A node of a request."""
    return {
        "instance": instance,
        "kind": "container",
        "address": address,
        "services": ["nginx.service"],
        "endpoints": {"site": {"scheme": "http", "port": 80, "path": "/"}},
        "components": [],
        "validator": None,
        **more,
    }


def step(name: str = "unit_state", **params: Any) -> dict[str, Any]:
    """A probe of a request: without more, one that asks for `UNIT` on the node web."""
    return {"probe": name, "params": {"node": "web", "unit": UNIT, "state": "active", **params}}


def run(**more: Any) -> dict[str, Any]:
    """A run of two nodes; MORE replaces its parts."""
    store = {"store": {"scheme": "tcp", "port": 5432, "path": None}}
    nodes = {
        "web": node("b-web-1", "10.0.0.2"),
        "db": node("b-db-1", "10.0.0.3", endpoints=store),
    }
    return {"nodes": nodes, "probe_client": "b-probe-1", "probe_key": KEY, **more}


OF_A_PHASE: dict[str, dict[str, Any]] = {
    "preconditions": {"probes": [step()], "health": [step()]},
    "baseline": {"paths": {"web": ["/etc/app"]}},
    "confirm": {"probes": [step(state="inactive")], "health": [step()]},
    "final": {"probes": [step()], "settle_s": 0},
    "collateral": {"probes": [step()], "baseline": {"trees": {}, "services": {}}},
    "resolution-poll/start": {
        "probes": [step()],
        "health": [],
        "interval_s": 5,
        "first_round": 1,
        "state": "never",
        "held": None,
    },
}


def body(phase: str = "final", **more: Any) -> dict[str, Any]:
    """A request of PHASE; MORE replaces its parts."""
    return {"run": run(), "timeout_s": 60, **OF_A_PHASE[phase], **more}


class Rows(ProbeResults):
    """What takes the rows: it keeps them, or fails when it is told to."""

    def __init__(self) -> None:
        """Have none."""
        self.taken: list[tuple[str, tuple[ProbeResult, ...]]] = []
        self.fails = False

    def add(self, run_id: str, rows: Sequence[ProbeResult]) -> None:
        """Keep ROWS."""
        if self.fails:
            raise RecordError
        self.taken.append((run_id, tuple(rows)))

    def check(self) -> None:
        """Answer."""


def passed() -> Model:
    """An answer of a phase."""
    return Decided(result="passed", at=now(), probes=(Entry(index=0, passed=True),))


def seen(**more: Any) -> Polled:
    """What a poll without a round saw; MORE replaces its parts."""
    nothing = dict.fromkeys(("first_resolved", "confirmed_at", "last"))
    none = dict.fromkeys(("run", "skipped", "not_measured", "not_recorded"), 0)
    return Polled(**{**nothing, **none, "relapses": (), "round_trip_every": 12, **more})


@dataclass
class Phases:
    """What does the phases: it keeps what it was given and answers as it is told.

    Attributes:
        answers: Gives what a phase ends with, or raises what it ends with.
        go: What a phase waits for before it ends.
        given: The phase, the request and the limit of each, in order.
        left: What each was given to leave things with.
        said: What each ended with.
        polls: The request, the poll's own limit and its rounds' of each poll; one
            lasts until its limit is over and `go` is set.
    """

    answers: Callable[[], Model] = passed
    go: threading.Event = field(default_factory=threading.Event)
    given: list[tuple[Phase, Restricted[Asked], Limit]] = field(default_factory=list)
    left: list[Left] = field(default_factory=list)
    said: list[Model] = field(default_factory=list)
    polls: list[tuple[Restricted[Polls], Limit, Limit]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.go.set()

    def watch(self, asked: Restricted[Polls], until: Limit, limit: Limit, left: Left) -> Polled:
        self.polls.append((asked, until, limit))
        self.left.append(left)
        until.rest(60)
        assert self.go.wait(20)
        if limit.over() == "broken":
            raise NoResult("internal_error")
        return seen(skipped=len(self.polls))

    def __call__(self, phase: Phase, asked: Restricted[Asked], limit: Limit, left: Left) -> Model:
        self.given.append((phase, asked, limit))
        self.left.append(left)
        logging.getLogger("potka.tests.phases").info("at work")
        assert self.go.wait(20)
        self.said.append(self.answers())
        return self.said[-1]


@dataclass
class Served:
    """The service and what stands around it."""

    verifier: Verifier
    phases: Phases
    rows: Rows
    fake: FakeOrchestrator
    http: httpx.AsyncClient

    async def ask(
        self, phase: str = "final", run_id: str = RUN, **more: Any
    ) -> tuple[int, dict[str, Any]]:
        """The status and the body of the answer to a whole request."""
        sent = more if phase.endswith("/stop") else body(phase, **more)
        answer = await self.http.post(f"/runs/{run_id}/{phase}", json=sent)
        return answer.status_code, answer.json()


@contextlib.asynccontextmanager
async def served(
    directory: Path,
    *,
    threads: int = 4,
    fault: Any = None,
    work: Work | None = None,
    results: ProbeResults | None = None,
) -> AsyncIterator[Served]:
    """The service, started; the orchestrator listens in DIRECTORY and does FAULT with events.

    The phases are done by WORK, or by the service's `phases` without one, and RESULTS,
    or the service's `rows`, takes the rows. An error that leaves the application, which a
    server would log, is raised in the test.
    """
    phases, rows = Phases(), Rows()
    async with FakeOrchestrator(directory) as fake, async_client(fake.socket) as client:
        if fault is not None:
            fake.faults["event"] = fault
        orchestrator = Orchestrator(client, 2.0)
        standing = Standing("verify", orchestrator, {}, logging.getLogger("potka.verify.app"))
        (sock,) = PRINCIPALS.sockets_of("verify")
        with ThreadPoolExecutor(threads, thread_name_prefix="phase") as pool:
            verifier = Verifier(
                standing=standing,
                work=work or phases,
                orchestrator=orchestrator,
                results=results or rows,
                threads=pool,
            )
            gate = Gate(applications(verifier), {sock.name: allowlist(PRINCIPALS, sock)})
            async with (
                verifier.running(),
                asking(gate, sock.name, ORCHESTRATOR, raises=True) as http,
            ):
                yield Served(verifier, phases, rows, fake, http)


SITE = {"probe": "http_get", "params": {"node": "web", "endpoint": "site", "status": 200}}
TRIP = {
    "probe": "http_roundtrip",
    "params": {"node": "web", "send": "items", "read": "items", "field": "name"},
}
"""The probe that sends a value and reads it back."""


def unit(name: str = "nginx.service", state: str = "active") -> dict[str, Any]:
    """A probe that asks for the unit NAME."""
    return step(unit=name, state=state)


class Kept(Left):
    """What a phase leaves, kept for the test.

    Attributes:
        outputs: Every output, in order.
        rounds: The rows of each round, in order.
        events: What a poll said of itself, in order.
        waited: How many events there were at each wait for them.
        fails: Whether the rows are not taken.
    """

    def __init__(self) -> None:
        """Have none."""
        self.outputs: list[bytes] = []
        self.rounds: list[tuple[ProbeResult, ...]] = []
        self.events: list[tuple[str, Moment]] = []
        self.waited: list[int] = []
        self.fails = False

    def output(self, content: bytes) -> str | None:
        """Keep CONTENT."""
        if content:
            self.outputs.append(content)
        return hashlib.sha256(content).hexdigest() if content else None

    def rows(self, rows: Sequence[ProbeResult]) -> None:
        """Keep ROWS."""
        if self.fails:
            raise Refused("database_unavailable")
        self.rounds.append(tuple(rows))

    def event(self, change: str, since: Moment) -> None:
        """Keep it."""
        self.events.append((change, since))

    def told(self) -> None:
        """Say when it was waited for: after how many events."""
        self.waited.append(len(self.events))


class Paced(Limit):
    """A phase's time by a clock that stands still but for a test, and for its own rests.

    Attributes:
        clock: That clock.
        stop: What stops the service.
        rested: The seconds of each rest.
    """

    def __init__(self, seconds: float) -> None:
        """Begin now."""
        self.clock, self.stop = targets.Clock(), threading.Event()
        self.rested: list[float] = []
        super().__init__(seconds, self.stop, self.clock)

    def rest(self, seconds: float) -> None:
        """Move the clock instead of waiting."""
        self.rested.append(round(seconds, 3))
        self.clock.now += min(max(0.0, seconds), self.left())


class Bench:
    """A run's targets and the verifier's work on them.

    Attributes:
        asked: What the targets were asked, in order: each request and each unit.
        each: Called with what is asked, before it is answered; a test
            changes the targets or the clock there.
        status: What the site answers with.
        keeps: Whether the application keeps what it is sent.
        units: The units of the node web.
        within: The inside of the node web.
        limit: The time of the last phase.
        left: What the last phase left.
    """

    def __init__(self) -> None:
        """Have the nodes up, with an application that works."""
        programs = ("systemctl", "find", "realpath")
        self.fake, _ = targets.run(programs=programs, asked_from=("curl",))
        self.asked: list[str] = []
        self.each: Callable[[str], object] = lambda asked: None
        self.status, self.keeps = 200, True
        self._items: list[str] = []
        self.within = targets.inside(self.fake, "web")
        self.units = Units(self.within)
        self.units.add("nginx.service")
        self.trees = Trees(self.within)
        self.within.answer(self._unit)
        targets.asking(self.fake).answer(self._curl)
        self.limit, self.left = Paced(60), Kept()

    def _seen(self, asked: str) -> None:
        self.asked.append(asked)
        self.each(asked)

    def _unit(self, _: Inside, asked: Execution) -> None:
        if asked.argv[0] == "systemctl":
            self._seen(asked.argv[-1])

    def _curl(self, _: Inside, asked: Execution) -> Ended | None:
        if "curl" not in asked.argv:
            return None
        url, sends = asked.argv[-1], "--data-raw" in asked.argv
        self._seen(f"POST {url}" if sends else url)
        status, shown = self.status, b"the site"
        if sends:
            value = json.loads(asked.argv[asked.argv.index("--data-raw") + 1])["name"]
            status = 201
            self._items += [value] if self.keeps else []
        elif url.endswith("/items"):
            status, shown = 200, json.dumps(self._items).encode()
        return Ended(0, shown, f"{status} 0.010000 {len(shown)} ".encode())

    def run(self, **more: Any) -> dict[str, Any]:
        """The run as a request says it; MORE replaces parts of the node web."""
        ends = {
            "site": {"scheme": "http", "port": 80, "path": "/"},
            "items": {"scheme": "http", "port": 8080, "path": "/items"},
        }
        web = node(targets.INSTANCES["web"], "192.0.2.11", **{"endpoints": ends, **more})
        db = node(targets.INSTANCES["db"], "192.0.2.12", services=[])
        return run(nodes={"web": web, "db": db}, probe_client=targets.PROBE_CLIENT)

    def view(self) -> Targets:
        """The library's view of the run."""
        asked = Run.model_validate_json(json.dumps(self.run()))
        return asked.targets(client(self.fake, targets.PROJECT))

    def judge(self, every: int = 12) -> Judge:
        """The work, which sends a value in each EVERY-th round."""
        return Judge(client(self.fake, targets.PROJECT), every)

    def do(self, phase: Phase, *, every: int = 12, **more: Any) -> Any:
        """Do PHASE with MORE in its request, and keep what it leaves."""
        asked = ROUTES[phase][0].model_validate_json(
            json.dumps(body(phase, **{"run": self.run(), **more}))
        )
        self.limit, self.left = Paced(asked.timeout_s), Kept()
        return self.judge(every)(phase, Restricted(asked), self.limit, self.left)

    def watch(self, *, every: int = 12, fails: bool = False, **more: Any) -> Polled:
        """Poll with MORE in the request; `limit` is the poll's own."""
        asked = Polls.model_validate_json(
            json.dumps(body("resolution-poll/start", **{"run": self.run(), **more}))
        )
        self.limit, self.left = Paced(asked.timeout_s), Kept()
        self.left.fails = fails
        self.whole = Limit(1e6, threading.Event(), self.limit.clock)
        return self.judge(every).watch(Restricted(asked), self.limit, self.whole, self.left)
