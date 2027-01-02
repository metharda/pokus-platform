"""The executor's service for the tests: in the test's own loop, and as a process of its own.

`served` builds the service around a pipeline of the tests
(`potka_testing.pipelines`): the real policy engine and database, the
tests' orchestrator, and for the targets either a stand-in that starts
nothing or an Incus of the tests (`Targets`). Its two applications are
asked through the gate that stands before them in a service, each by a
client whose requests come as from that socket's own caller.

`host_files` and `principals_file` write what the entry point reads of a
host, and `process` starts the entry point as systemd starts it, with its
sockets handed over.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx
from potka_core.client import BASE_URL, async_client
from potka_core.peer import Allowlist, Peer, allowlist
from potka_core.principals import load_principals
from potka_core.server import PEER, ASGIApp, Gate, Receive, Scope, Send
from potka_db.calls import Records
from potka_db.connection import engine
from potka_executor.app import Executor, Probe, Probed, applications
from potka_executor.execute import InTarget
from potka_executor.files import Files
from potka_executor.handlers import handlers
from potka_executor.orchestrator import Orchestrator
from potka_executor.patch import Patches
from potka_executor.pipeline import Handler
from potka_executor.queries import Queries, connected
from potka_executor.release import Release
from potka_incus import client as incus
from potka_incus.fake import URL, FakeIncus
from potka_incus.inside import Ended, Execution, Inside

from potka_testing.contract import Database
from potka_testing.fake_incus import lab, running
from potka_testing.opa import BUNDLE
from potka_testing.pipelines import EXECUTOR, Rig, rig
from potka_testing.registrations import INSTANCES, PROBE_CLIENT, REGISTRY

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SERVICE = "exec"
PRINCIPALS = load_principals(FIXTURES / "principals.json")
ACCOUNTS = {service.name: service.uid for service in PRINCIPALS.services}
AGENT = Peer(4001, ACCOUNTS["agent"], ACCOUNTS["agent"], frozenset())
"""The agent runner, as the kernel names it."""
ORCHESTRATOR = Peer(4002, ACCOUNTS["orch"], ACCOUNTS["orch"], frozenset())
"""The orchestrator."""
OTHERS = tuple(
    Peer(4003, uid, uid, frozenset())
    for name, uid in sorted(ACCOUNTS.items())
    if name not in ("agent", "orch")
)
"""Every other service of the platform."""
CAP, COUNT, GRACE = 100_000, 300_000, 15
PASSWORD = "a-password-of-the-tests"  # noqa: S105 (of a role that exists in no database)
"""A service's database password in host files that name no database."""
HARNESS = """
import importlib, sys
from pathlib import Path
import potka_core.endpoints, potka_core.principals, potka_core.server
host = Path(sys.argv[1])
if len(sys.argv) > 3:
    potka_core.server.GRACE_SECONDS = float(sys.argv[3])
potka_core.principals.PATH = host / "principals.json"
potka_core.endpoints.PATH = host / "endpoints.toml"
if sys.argv[2] in ("potka_executor", "potka_verifier"):
    import potka_db.connection
    potka_db.connection.PASSWORD_DIR = host / "postgres"
sys.exit(importlib.import_module(sys.argv[2] + ".main").main())
"""


def allowlists() -> dict[str, Allowlist]:
    """The allowlist of each of the executor's sockets, as ``principals.json`` gives it."""
    return {sock.name: allowlist(PRINCIPALS, sock) for sock in PRINCIPALS.sockets_of(SERVICE)}


def asking(app: ASGIApp, name: str, peer: Peer, *, raises: bool = False) -> httpx.AsyncClient:
    """A client of APP whose requests come as a service's protocol gives them.

    Each request is on the socket NAME and from PEER. An error of the
    application is answered as the application answers it, and raised here
    only when it RAISES; the server would log one that leaves it.
    """

    async def asked(scope: Scope, receive: Receive, send: Send) -> None:
        extensions = {**(scope.get("extensions") or {}), PEER: (name, peer)}
        await app({**scope, "extensions": extensions}, receive, send)

    transport = httpx.ASGITransport(app=asked, raise_app_exceptions=raises)
    return httpx.AsyncClient(transport=transport, base_url=BASE_URL)


@dataclass
class Targets:
    """A run's instances in an Incus of the tests.

    Attributes:
        fake: The Incus.
        client: The one client every command goes through, as in the service.
        ends: How the next commands end, by their first words after
            ``timeout``'s three; a command no entry names ends with 0,
            but the command that resolves a path, which the instance's
            own files answer then.
        hold: Set by a test to keep every command running until it is
            set again.
        takes: The seconds a command takes by the client's clock, by the
            same words; none for a command no entry names.
        now: The client's clock, which a command moves on.
    """

    fake: FakeIncus
    client: incus.Incus
    ends: dict[tuple[str, ...], Ended] = field(default_factory=dict)
    hold: threading.Event | None = None
    takes: dict[tuple[str, ...], float] = field(default_factory=dict)
    now: float = 1000.0

    def ran(self, instance: str = INSTANCES["web"]) -> list[Execution]:
        """The commands that ran in INSTANCE."""
        return self.fake.instance("bench", instance).inside.executions

    def answer(self, inside: Inside, asked: Execution) -> Ended | None:
        if self.hold is not None:
            assert self.hold.wait(30)
        words = asked.argv[3:5]
        self.now += self.takes.get(words, 0.0)
        if words not in self.ends and words[:1] == ("realpath",):
            return None
        return self.ends.get(words, Ended(0, b"active\n"))

    def runner(self) -> InTarget:
        return InTarget(self.client, artifact_cap_bytes=CAP, count_limit_bytes=COUNT, grace_s=GRACE)


NO_PROXY: Final = "/nonexistent/query.sock"
"""Where no query proxy listens: a query through it has no answer."""


def carried(
    reader: Any,
    writer: Any = None,
    *,
    validator_timeout_s: int = 30,
    queries: Queries | None = None,
) -> Callable[[Orchestrator], Mapping[str, Handler]]:
    """What makes a service's handlers for a pipeline of the tests, of the pipeline's orchestrator.

    Args:
        reader: The Incus client the tool that reads a file reads through.
        writer: The one the tool that patches a file reads and writes
            through; READER without one.
        validator_timeout_s: The seconds a path's validator has.
        queries: What asks the query proxy; without one, an asker of a
            socket where nothing listens.
    """
    asks = Queries(connected(NO_PROXY, 1), timeout_s=1) if queries is None else queries

    def made(orchestrator: Orchestrator) -> Mapping[str, Handler]:
        patches = Patches(
            reader if writer is None else writer,
            orchestrator.artifact,
            validator_timeout_s=validator_timeout_s,
        )
        return handlers(Files(reader), patches, asks)

    return made


@contextlib.contextmanager
def targets() -> Iterator[Targets]:
    """The instances of the tests' registration, running, each answering as `Targets` says."""
    fake = lab()
    made: Targets | None = None

    def clock() -> float:
        return 1000.0 if made is None else made.now

    with incus.Incus(URL, "bench", transport=fake.transport("bench"), clock=clock) as client:
        made = Targets(fake, client)
        for instance in (*INSTANCES.values(), PROBE_CLIENT):
            running(fake, instance)
            fake.instance("bench", instance).inside.answer(made.answer)
        yield made


@dataclass
class Served:
    """The service and what stands around it.

    Attributes:
        executor: The service.
        made: Its pipeline with everything around that.
        gate: The gate before its two applications.
        agent: A client that asks as the agent runner, on the agent's socket.
        api: A client that asks as the orchestrator, on its socket.
    """

    executor: Executor
    made: Rig
    gate: Gate
    agent: httpx.AsyncClient
    api: httpx.AsyncClient

    def started(self) -> list[dict[str, Any]]:
        """The data of the start events the orchestrator took."""
        events = self.made.fake.taken
        return [dict(event.data) for event in events if event.type == "potka.exec.started"]

    def failures(self) -> list[dict[str, Any]]:
        """The data of the failure events the orchestrator took."""
        events = self.made.fake.taken
        return [dict(event.data) for event in events if event.type == "potka.exec.failure"]


@contextlib.asynccontextmanager
async def served(
    database: Database,
    opa_url: str,
    *,
    bundle: Path = BUNDLE,
    probes: Mapping[Probed, Probe] | None = None,
    fake_first: Callable[[Any], None] | None = None,
    **more: Any,
) -> AsyncIterator[Served]:
    """The service, started, with no run registered.

    Args:
        database: A migrated database of the contract; the run of the
            tests' registration is in it.
        opa_url: The address of an OPA that serves the release's bundle.
        bundle: The directory the service takes for its release's bundle.
        probes: What the readiness asks; without them the policy engine
            and the database, as the service asks them.
        fake_first: Called with the tests' orchestrator before the
            service starts, to set what it does with the start's event.
        **more: What `potka_testing.pipelines.rig` takes.
    """
    params = {key: str(value) for key, value in database.params(EXECUTOR).items()}
    async with (
        rig(database, opa_url, register=False, **more) as made,
        async_client(made.fake.socket) as http,
    ):
        if fake_first is not None:
            fake_first(made.fake)
        records = Records(engine(params))
        asked: Mapping[Probed, Probe] = (
            {"policy_unavailable": made.opa.check, "database_unavailable": records.check}
            if probes is None
            else probes
        )
        executor = Executor(
            registry=REGISTRY,
            release=Release(bundle),
            sessions=made.sessions,
            pipeline=made.pipeline,
            orchestrator=Orchestrator(http, timeout_s=2.0),
            probes=asked,
        )
        gate = Gate(applications(executor), allowlists())
        async with (
            executor.running(),
            asking(gate, "agent", AGENT) as agent,
            asking(gate, "api", ORCHESTRATOR) as api,
        ):
            yield Served(executor, made, gate, agent, api)


# A host's files, and the entry point as a process.


def certificate(directory: Path) -> None:
    """A self-signed certificate and its key in DIRECTORY, as a service's and as the server's."""
    directory.mkdir(parents=True)
    made = incus.Certificate.of(directory)
    arguments = ["req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1"]
    arguments += ["-nodes", "-days", "1", "-subj", "/CN=incus"]
    arguments += ["-keyout", str(made.key), "-out", str(made.client)]
    openssl = shutil.which("openssl")
    assert openssl is not None
    subprocess.run([openssl, *arguments], check=True, capture_output=True)  # noqa: S603 (fixed)
    made.server.write_bytes(made.client.read_bytes())


def host_files(
    directory: Path,
    *,
    opa_url: str = "http://127.0.0.1:8181",
    database: Database | None = None,
    socket_dir: str | None = None,
    account: str = "potka-exec",
) -> None:
    """Write into DIRECTORY what a service reads of a host beside ``principals.json``.

    ``endpoints.toml`` is the fixture's with the policy engine at OPA_URL,
    the certificates in DIRECTORY, and, with DATABASE, that database
    through the socket directory SOCKET_DIR
    (`potka_testing.postgres.socket_directory`), which must then be given.
    The Incus certificate of ACCOUNT and the password of its database role
    are written beside it.
    """
    text = (FIXTURES / "endpoints.toml").read_text(encoding="utf-8")
    changes = {
        'url = "http://127.0.0.1:8181"': f'url = "{opa_url}"',
        'cert_dir = "/etc/pinka/incus"': f'cert_dir = "{directory / "incus"}"',
    }
    role, password = account.replace("-", "_"), PASSWORD
    if database is not None:
        assert socket_dir is not None
        changes['socket_dir = "/run/pinka/postgres"'] = f'socket_dir = "{socket_dir}"'
        changes['database = "potka"'] = f'database = "{database.name}"'
        password = database.passwords[role]
    for old, new in changes.items():
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    (directory / "endpoints.toml").write_text(text, encoding="utf-8")
    (directory / "postgres").mkdir()
    (directory / "postgres" / role).write_text(password + "\n", encoding="utf-8")
    certificate(directory / "incus" / account)


def principals_file(
    directory: Path,
    orchestrator: str | None = None,
    config: Path | None = None,
    service: str = SERVICE,
) -> dict[str, str]:
    """Write ``principals.json`` into DIRECTORY; where SERVICE's sockets then are.

    The fixture's file, with the service's sockets in DIRECTORY, the
    orchestrator's socket for services at ORCHESTRATOR when it is given,
    the service's settings in the file CONFIG when it is given, and this
    process admitted on the service's ``api`` socket in the
    orchestrator's place: as root where the test is root, by its UID
    otherwise.
    """
    data: dict[str, Any] = json.loads((FIXTURES / "principals.json").read_text(encoding="utf-8"))
    root = os.getuid() == 0
    for entry in data["services"]:
        if entry["name"] == "orch" and not root:
            entry["uid"] = os.getuid()
        if entry["name"] == service and config is not None:
            entry["config"] = str(config)
    paths: dict[str, str] = {}
    for sock in data["sockets"]:
        if sock["service"] == service:
            sock["path"] = paths[sock["name"]] = str(directory / f"{sock['name']}.sock")
            sock["clients"]["root"] = root and sock["name"] == "api"
        if orchestrator is not None and (sock["service"], sock["name"]) == ("orch", "svc"):
            sock["path"] = orchestrator
    (directory / "principals.json").write_text(json.dumps(data), encoding="utf-8")
    return paths


@contextlib.asynccontextmanager
async def process(
    host: Path,
    paths: Mapping[str, str],
    grace: float | None = None,
    module: str = "potka_executor",
) -> AsyncIterator[list[str]]:
    """The entry point of MODULE, a service's package, as a process.

    The sockets at PATHS are handed over, and it reads the host's files
    from HOST. It is stopped with SIGTERM when the block ends, and must
    then end with status 0; the list that is given holds, after the
    block, the messages it logged. With GRACE, its server waits that many
    seconds for the requests in flight at its stop, not its own thirty.
    """
    listeners = []
    for path in paths.values():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(path)
        sock.listen()
        listeners.append(sock)

    def hand_over() -> None:
        for offset, sock in enumerate(listeners):
            os.dup2(sock.fileno(), 3 + offset)

    names = ":".join(paths)
    env = {**os.environ, "LISTEN_FDS": str(len(paths)), "LISTEN_FDNAMES": names}
    started = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        'LISTEN_PID=$$ exec "$0" "$@"',
        sys.executable,
        "-c",
        HARNESS,
        str(host),
        module,
        *([] if grace is None else [str(grace)]),
        env=env,
        preexec_fn=hand_over,
        pass_fds=tuple(range(3, 3 + len(paths))),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    for sock in listeners:
        sock.close()
    logged: list[str] = []
    try:
        async with async_client(paths["api"], timeout=5) as probing:
            for _ in range(150):
                with contextlib.suppress(httpx.TransportError):
                    if (await probing.get("/healthz")).status_code == 200:
                        break
                assert started.returncode is None, "the service ended before it served"
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("the service did not start")
        yield logged
    finally:
        if started.returncode is None:
            started.terminate()
        out, err = await asyncio.wait_for(started.communicate(), 90)
        for path in paths.values():
            Path(path).unlink(missing_ok=True)
        logged += [json.loads(line)["message"] for line in out.decode().splitlines()]
        assert (started.returncode, err.decode()) == (0, ""), (started.returncode, err, logged)
