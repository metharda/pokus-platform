"""The entry point of the `verify` service (verifier).

It builds the service from what the host gives it and serves its one socket
from systemd:

- ``principals.json``: its account, its settings file if it has one, and
  where the orchestrator listens for services;
- ``endpoints.toml``: Incus and the certificates, and PostgreSQL, whose
  password is in a file of its own.

What it cannot start without ends it with exit status 1 and one line that
says what is missing. It reads no catalog.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx
from potka_core.client import socket_path
from potka_core.endpoints import load_endpoints
from potka_core.logging import setup_logging
from potka_core.orchestrator import Orchestrator, connected
from potka_core.principals import load_principals
from potka_core.server import serve
from potka_core.service import Standing
from potka_core.settings import load_settings
from potka_db import connection
from potka_db.probes import ProbeResults
from potka_incus.client import Incus
from sqlalchemy import Engine

from potka_verifier.app import SERVICE, Verifier, applications
from potka_verifier.judge import Judge
from potka_verifier.settings import VerifierSettings

SOCKETS: Final = ("api",)
ORCHESTRATOR: Final = ("orch", "svc")
"""The orchestrator's socket for services: the service and the socket's name."""
PROJECT: Final = "bench"
"""The Incus project the runs' targets are in."""
CANNOT_START: Final = (OSError, ValueError, KeyError)
"""What reading the host's files ends with when the service cannot be built
from them. Their texts name files, keys and values of files that are no
secrets; a password's file is named by no path and none of its bytes."""

log = logging.getLogger("potka.verify")


@dataclass(frozen=True)
class Built:
    """The service, and what it holds open.

    Attributes:
        verifier: The service.
        orchestrator: The connections to the orchestrator.
        incus: The connections to Incus.
        engine: The connections to the database.
        threads: The threads the phases are worked on in.
    """

    verifier: Verifier
    orchestrator: httpx.AsyncClient
    incus: Incus
    engine: Engine
    threads: ThreadPoolExecutor

    @asynccontextmanager
    async def life(self) -> AsyncIterator[None]:
        """The service's own start and stop, and at the stop the end of what it holds open."""
        async with AsyncExitStack() as held:
            # Ended in the reverse of this order, each whatever became of the one before.
            held.callback(self.threads.shutdown, wait=False, cancel_futures=True)
            held.callback(self.engine.dispose)
            held.callback(self.incus.close)
            held.push_async_callback(self.orchestrator.aclose)
            async with self.verifier.running():
                yield


def build() -> Built:
    """The service, from the host's files.

    Raises:
        OSError: A file cannot be read.
        ValueError: A file is not what it must be, or the endpoints have no
            Incus or no PostgreSQL.
        KeyError: ``principals.json`` has not the service or the
            orchestrator's socket.
    """
    principals = load_principals()
    service = principals.service(SERVICE)
    if tuple(sock.name for sock in principals.sockets_of(SERVICE)) != SOCKETS:
        raise ValueError("principals.json gives the service other sockets than api")
    path = socket_path(principals, *ORCHESTRATOR)
    endpoints = load_endpoints()
    settings = load_settings(
        VerifierSettings, None if service.config is None else Path(service.config)
    )
    if endpoints.incus is None:
        raise ValueError("endpoints.toml has no incus section")
    # Everything is read before anything is opened; the certificate is read with the client,
    # and the passwords' directory is looked up when the service is built.
    params = connection.connection_params(endpoints, SERVICE, connection.PASSWORD_DIR)
    incus = Incus.for_service(endpoints.incus, service.account, PROJECT)
    engine = connection.engine(params)
    results = ProbeResults(engine)
    http = connected(path, settings.orchestrator_timeout_s)
    orchestrator = Orchestrator(http, settings.orchestrator_timeout_s)
    threads = ThreadPoolExecutor(settings.phase_threads, thread_name_prefix="potka-verify-phase")
    probes = {"database_unavailable": results.check, "incus_unavailable": incus.instances}
    standing = Standing(SERVICE, orchestrator, probes, logging.getLogger("potka.verify.app"))
    verifier = Verifier(
        standing=standing,
        work=Judge(incus, settings.round_trip_every),
        orchestrator=orchestrator,
        results=results,
        threads=threads,
    )
    return Built(verifier, http, incus, engine, threads)


def main() -> int:
    """Serve the service's socket until SIGTERM.

    Returns:
        The exit status: 0 after a graceful stop; 1, with one line that
        says why, when the service cannot be built from what the host
        gives it, and 1 when its own stop failed. uvicorn ends the process
        with status 3 when the service's own start fails.
    """
    setup_logging(SERVICE)
    try:
        built = build()
    except CANNOT_START as exc:
        why = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc
        log.error("%s cannot start: %s", SERVICE, str(why))
        return 1
    apps = applications(built.verifier)
    log.info("%s starts: boot %s", SERVICE, built.verifier.standing.boot)
    return serve(SERVICE, lambda sock: apps[sock.name], built.life)
