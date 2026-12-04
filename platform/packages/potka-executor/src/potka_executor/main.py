"""The entry point of the `exec` service (executor).

It builds the service from what the host gives it and serves its two
sockets from systemd:

- ``principals.json``: its account, its settings file if it has one, and
  where the orchestrator listens for services;
- ``endpoints.toml``: the policy engine and its decision path, Incus and
  the certificates, the database;
- the release it runs in: the tool registry and the policy bundle.

**What it cannot start without** ends it with exit status 1 and one line
that says what is missing: a file it cannot read, endpoints that name no
policy engine with a decision path, no Incus or no database role,
settings that do not fit, an artifact cap below what a tool may show.

**A bundle that is none to act on does not end it.** The service starts,
answers its health, is not ready and registers no run, and says why in
its readiness and in its start's event: a service that is up can be asked
what is wrong with it.

A SIGTERM that comes while the service is still being built, before
anything is served, ends the process as the signal does.

At its stop the calls still running are ended, each such run closed. A
command that still runs in a target then is left to its own time limits;
the thread that waits for it ends with it, and the process with the last
of them.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx
from potka_core.client import socket_path
from potka_core.endpoints import load_endpoints
from potka_core.logging import setup_logging
from potka_core.principals import load_principals
from potka_core.server import serve
from potka_core.settings import load_settings
from potka_db import connection
from potka_db.calls import Records
from potka_incus.client import Incus
from potka_tools.registry import load_registry

from potka_executor.app import Executor, applications
from potka_executor.execute import InTarget
from potka_executor.files import Files
from potka_executor.handlers import APART, handlers
from potka_executor.opa import Opa
from potka_executor.orchestrator import Orchestrator, connected
from potka_executor.patch import Patches
from potka_executor.pipeline import Pipeline
from potka_executor.queries import Queries
from potka_executor.queries import connected as asking
from potka_executor.release import Release
from potka_executor.sessions import Sessions
from potka_executor.settings import ExecutorSettings

SERVICE: Final = "exec"
SOCKETS: Final = ("agent", "api")
ORCHESTRATOR: Final = ("orch", "svc")
"""The orchestrator's socket for services: the service and the socket's name."""
PROJECT: Final = "bench"
"""The Incus project the runs' targets are in."""
NO_BUNDLE: Final = "0" * 64
"""What the policy engine's client is given for a release whose bundle is
none to act on. No bundle states it, and no run is registered to ask."""
CANNOT_START: Final = (OSError, ValueError, KeyError)
"""What reading the host's files and the release ends with when the
service cannot be built from them. Their texts name files, keys and
values of files that are no secrets; a password's file is named by no
path and none of its bytes."""

log = logging.getLogger("potka.exec")


@dataclass(frozen=True)
class Built:
    """The service, and what it holds open.

    Attributes:
        executor: The service.
        orchestrator: The connections to the orchestrator.
        telemetry: The connections to the query proxy.
        closing: What closes the connections to the policy engine, to
            Incus and to the database.
        threads: The threads the commands wait in.
    """

    executor: Executor
    orchestrator: httpx.AsyncClient
    telemetry: httpx.AsyncClient
    closing: tuple[Callable[[], object], ...]
    threads: ThreadPoolExecutor

    @asynccontextmanager
    async def life(self) -> AsyncIterator[None]:
        """The service's own start and stop, and at the stop the end of what it holds open.

        Each is closed whatever became of the one before it; an error
        of one of them is raised when all were tried.
        """
        async with AsyncExitStack() as held:
            # Ended in the reverse of this order. A command that still runs is not waited
            # for: its thread ends with it.
            held.callback(self.threads.shutdown, wait=False, cancel_futures=True)
            for close in reversed(self.closing):
                held.callback(close)
            held.push_async_callback(self.orchestrator.aclose)
            held.push_async_callback(self.telemetry.aclose)
            async with self.executor.running():
                yield


def build() -> Built:
    """The service, from the host's files and the release.

    Raises:
        OSError: A file cannot be read.
        ValueError: A file is not what it must be (the registry's own
            error is one), the endpoints lack what the executor needs,
            or the settings do not fit the registry.
        KeyError: ``principals.json`` has not the service or the
            orchestrator's socket.
    """
    principals = load_principals()
    service = principals.service(SERVICE)
    if sorted(sock.name for sock in principals.sockets_of(SERVICE)) != sorted(SOCKETS):
        raise ValueError("principals.json gives the service other sockets than agent and api")
    orchestrator = socket_path(principals, *ORCHESTRATOR)
    endpoints = load_endpoints()
    settings = load_settings(
        ExecutorSettings, None if service.config is None else Path(service.config)
    )
    registry = load_registry()
    limits = (
        (tool.max_output_bytes or 0) if tool.command is None else tool.command.max_output_bytes
        for tool in registry.tools
    )
    if settings.artifact_cap_bytes < max(limits, default=0):
        # What a model is shown of an output is cut from what was kept of it.
        raise ValueError("artifact_cap_bytes is below the most bytes a tool of the registry shows")
    release = Release(settings.bundle())
    if endpoints.incus is None:
        raise ValueError("endpoints.toml has no incus section")
    if endpoints.telemetry is None:
        raise ValueError("endpoints.toml has no telemetry section")
    # The directory of the passwords is read when the service is built, not when this
    # module is. Everything is read before anything is opened.
    params = connection.connection_params(endpoints, SERVICE, connection.PASSWORD_DIR)
    opa = Opa.of(endpoints.opa, release.hash or NO_BUNDLE)
    try:
        incus = Incus.for_service(endpoints.incus, service.account, PROJECT)
    except CANNOT_START:
        # Its certificate is read when the client is made: what was opened before is closed.
        opa.close()
        raise
    engine = connection.engine(params)
    records = Records(engine)
    http = connected(orchestrator, settings.orchestrator_timeout_s)
    client = Orchestrator(http, timeout_s=settings.orchestrator_timeout_s)
    proxy = asking(endpoints.telemetry.query_socket, settings.telemetry_timeout_s)
    # The commands wait in threads of their own, so that a long command takes none from
    # the database's writers and the policy engine's client.
    threads = ThreadPoolExecutor(
        max_workers=settings.command_threads, thread_name_prefix="potka-exec-command"
    )
    sessions = Sessions(registry, settings.max_calls_per_run)
    pipeline = Pipeline(
        sessions=sessions,
        registry=registry,
        opa=opa,
        records=records,
        orchestrator=client,
        handlers=handlers(
            Files(incus, threads=threads),
            Patches(
                incus,
                client.artifact,
                validator_timeout_s=settings.validator_timeout_s,
                threads=threads,
            ),
            Queries(proxy, timeout_s=settings.telemetry_timeout_s, threads=threads),
        ),
        commands=InTarget(
            incus,
            artifact_cap_bytes=settings.artifact_cap_bytes,
            count_limit_bytes=settings.count_limit_bytes,
            grace_s=settings.command_grace_s,
            threads=threads,
        ),
        approval_grace_s=settings.approval_grace_s,
        apart=APART,
    )
    executor = Executor(
        registry=registry,
        release=release,
        sessions=sessions,
        pipeline=pipeline,
        orchestrator=client,
        probes={
            "policy_unavailable": opa.check,
            "database_unavailable": records.check,
            "incus_unavailable": incus.instances,
        },
    )
    return Built(executor, http, proxy, (opa.close, incus.close, engine.dispose), threads)


def main() -> int:
    """Serve the service's sockets until SIGTERM.

    Returns:
        The exit status: 0 after a graceful stop; 1, with one line that
        says why, when the service cannot be built from what the host
        gives it, and 1 when its own stop failed. A start of its own
        that fails ends the process with 3, as the server ends one that
        cannot start.
    """
    setup_logging(SERVICE)
    try:
        built = build()
    except CANNOT_START as exc:
        why = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc
        log.error("%s cannot start: %s", SERVICE, str(why))
        return 1
    apps = applications(built.executor)
    log.info("%s starts: boot %s", SERVICE, built.executor.boot)
    return serve(SERVICE, lambda sock: apps[sock.name], built.life)
