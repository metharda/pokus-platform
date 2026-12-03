"""A pipeline for the tests: the real policy engine and database, and stand-ins beside them.

The decisions are the release's bundle's on the lab's OPA, and the rows
are written to PostgreSQL as the executor's role. The orchestrator is the
tests' own (`potka_testing.orchestrator`). What runs a command is a
stand-in that starts nothing and keeps what it was asked to start, unless
a test gives the pipeline another.
"""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from potka_core.client import async_client
from potka_db.calls import Records
from potka_db.connection import engine
from potka_executor.bundle import bundle_hash
from potka_executor.errors import Failure
from potka_executor.handlers import HANDLERS
from potka_executor.opa import Opa
from potka_executor.orchestrator import Orchestrator
from potka_executor.outputs import Stream
from potka_executor.pipeline import Asked, Commands, Done, Handler, Permit, Pipeline
from potka_executor.policy import policy_input
from potka_executor.results import Result
from potka_executor.sessions import Run, Sessions
from potka_tools.render import Command

from potka_testing.contract import Database
from potka_testing.opa import BUNDLE, DECISION_PATH
from potka_testing.orchestrator import FakeOrchestrator
from potka_testing.records import insert_run, seed
from potka_testing.registrations import REGISTRY, RUN, TOKEN, registered

EXECUTOR = "potka_exec"
MIGRATOR = "potka_migrator"
TABLES = ("tool_calls", "policy_decisions", "executions")
TOOLS = (
    "list_nodes",
    "get_service_status",
    "http_probe",
    "start_service",
    "restart_service",
    "apply_config_patch",
    "read_file",
    "reboot",
)
EVIDENCE_TOOLS = ("get_service_status", "list_nodes", "start_service")
"""More than an evidence profile would name: a mutating tool is among them, to be denied."""


@dataclass
class Runner:
    """What stands for the running of a command: it starts nothing.

    Attributes:
        started: What it was asked to start: the command and the instance.
        ends: How each command ends, or the error it ends as: a failure
            of the infrastructure, or any other. A test may set what is
            no end at all.
        hold: Set by a test to keep a command running until it is set.
    """

    started: list[tuple[Command, str]] = field(default_factory=list)
    ends: Any = field(
        default_factory=lambda: Done(status="ok", exit_code=0, stdout=Stream.whole(b"active\n"))
    )
    hold: asyncio.Event | None = None

    async def __call__(self, permit: Permit, command: Command, instance: str) -> Done:
        """Keep what was asked for; nothing is started without a permit that was used."""
        assert permit.used
        self.started.append((command, instance))
        if self.hold is not None:
            await self.hold.wait()
        if isinstance(self.ends, Failure):
            raise Failure(self.ends.failure)
        if isinstance(self.ends, BaseException):
            raise self.ends
        made: Done = self.ends
        return made


@dataclass
class Rig:
    """A pipeline with everything around it.

    Attributes:
        pipeline: The pipeline.
        sessions: Its runs; `RUN` is registered.
        fake: The tests' orchestrator.
        runner: What stands for the running of a command.
        handled: The permits the handlers were started under.
        database: The database the rows are written to.
        opa: The policy engine's client.
    """

    pipeline: Pipeline
    sessions: Sessions
    fake: FakeOrchestrator
    runner: Runner
    handled: list[Permit]
    database: Database
    opa: Opa
    _ids: int = 0

    @property
    def run(self) -> Run:
        """The registered run."""
        return self.sessions._runs[RUN]

    def rows(self, table: str) -> list[dict[str, Any]]:
        """What TABLE holds, read by another connection than the writer's."""
        assert table in TABLES
        with self.database.connect(MIGRATOR) as conn:
            cursor = conn.execute(f"SELECT * FROM {table} ORDER BY id")  # noqa: S608
            names = [column.name for column in cursor.description or ()]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    def counts(self) -> tuple[int, int, int]:
        """How many rows each of the three tables holds."""
        return (
            len(self.rows("tool_calls")),
            len(self.rows("policy_decisions")),
            len(self.rows("executions")),
        )

    def _id(self) -> str:
        self._ids += 1
        return f"call-{self._ids}"

    async def agent(self, tool: object, args: object, meta: object = None) -> Result:
        """A call of the agent's, with an ID of its own."""
        return await self.pipeline.call(Asked("agent", TOKEN, self._id(), tool, args, meta))

    async def orchestrator(self, tool: object, args: object, meta: object = None) -> Result:
        """A call of the orchestrator's, with an ID of its own."""
        return await self.pipeline.call(Asked("orchestrator", RUN, self._id(), tool, args, meta))


def seen(handler: Handler, handled: list[Permit]) -> Handler:
    """HANDLER, keeping in HANDLED the permit of each start."""

    async def started(permit: Permit) -> Done:
        assert permit.used
        handled.append(permit)
        return await handler(permit)

    return started


@contextlib.asynccontextmanager
async def rig(
    database: Database,
    opa_url: str,
    *,
    release: str | None = None,
    handlers: Mapping[str, Handler] = HANDLERS,
    build_input: Callable[..., dict[str, Any]] = policy_input,
    clock: Callable[[], float] | None = None,
    commands: Commands | None = None,
    register: bool = True,
    **registration: Any,
) -> AsyncIterator[Rig]:
    """A pipeline whose run `RUN` is in the database and registered.

    Args:
        database: A migrated database of the contract.
        opa_url: The address of an OPA that serves the release's bundle.
        release: The hash the executor takes for its release's bundle;
            the bundle's own without one.
        handlers: The handlers the pipeline has.
        build_input: What makes the policy input.
        clock: The pipeline's clock; the system's without one.
        commands: What runs a command; the stand-in without one.
        register: Whether the run is registered here; a test of the
            service registers it as the orchestrator does.
        **registration: Changes to the run's registration.
    """
    with database.connect(MIGRATOR) as conn:
        seed(conn)
        insert_run(conn, id=RUN)
    params = {key: str(value) for key, value in database.params(EXECUTOR).items()}
    said = {"tools": list(TOOLS), "evidence_tools": list(EVIDENCE_TOOLS), **registration}
    sessions = Sessions(REGISTRY, max_calls=50)
    if register:
        sessions.register(registered(**said))
    handled: list[Permit] = []

    def keep(name: str, content: bytes) -> None:
        # An execution's row names its artifacts' rows, which the orchestrator writes.
        with database.connect(MIGRATOR) as conn:
            conn.execute(
                "INSERT INTO artifacts (sha256, size, media_type, compressed, created_at,"
                " created_by) VALUES (%s, %s, 'application/octet-stream', false, now(), 'orch')"
                " ON CONFLICT DO NOTHING",
                (name, len(content)),
            )

    opa = Opa(opa_url, DECISION_PATH, release or bundle_hash(BUNDLE))
    with tempfile.TemporaryDirectory(prefix="potka-") as directory:
        async with FakeOrchestrator(Path(directory)) as fake, async_client(fake.socket) as http:
            fake.keeps = keep
            runner = Runner()
            times = {} if clock is None else {"clock": clock}
            pipeline = Pipeline(
                sessions=sessions,
                registry=REGISTRY,
                opa=opa,
                records=Records(engine(params)),
                orchestrator=Orchestrator(http, timeout_s=2.0),
                handlers={name: seen(handler, handled) for name, handler in handlers.items()},
                commands=runner if commands is None else commands,
                approval_grace_s=0.3,
                build_input=build_input,
                **times,
            )
            try:
                yield Rig(pipeline, sessions, fake, runner, handled, database, opa)
            finally:
                opa.close()
