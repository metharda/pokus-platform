"""The entry point of the `inject` service (injector).

It builds the service from what the host gives it and serves its one socket
from systemd:

- ``principals.json``: its account, its settings file if it has one, and
  where the orchestrator listens for services;
- ``endpoints.toml``: Incus and the certificates.

What it cannot start without ends it with exit status 1 and one line that
says what is missing. It reads no catalog and uses no database.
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
from potka_incus.client import Incus

from potka_injector.app import SERVICE, Injector, applications
from potka_injector.engine import Engine
from potka_injector.settings import InjectorSettings

SOCKETS: Final = ("api",)
ORCHESTRATOR: Final = ("orch", "svc")
"""The orchestrator's socket for services: the service and the socket's name."""
PROJECT: Final = "bench"
"""The Incus project the runs' targets are in."""
CANNOT_START: Final = (OSError, ValueError, KeyError)
"""What reading the host's files ends with when the service cannot be built
from them. Their texts name files, keys and values of files that are no
secrets."""

log = logging.getLogger("potka.inject")


@dataclass(frozen=True)
class Built:
    """The service, and what it holds open.

    Attributes:
        injector: The service.
        orchestrator: The connections to the orchestrator.
        incus: The connections to Incus.
        threads: The threads the phases are worked on in.
    """

    injector: Injector
    orchestrator: httpx.AsyncClient
    incus: Incus
    threads: ThreadPoolExecutor

    @asynccontextmanager
    async def life(self) -> AsyncIterator[None]:
        """The service's own start and stop, and at the stop the end of what it holds open."""
        async with AsyncExitStack() as held:
            # Ended in the reverse of this order, each whatever became of the one before.
            held.callback(self.threads.shutdown, wait=False, cancel_futures=True)
            held.callback(self.incus.close)
            held.push_async_callback(self.orchestrator.aclose)
            async with self.injector.running():
                yield


def build() -> Built:
    """The service, from the host's files.

    Raises:
        OSError: A file cannot be read.
        ValueError: A file is not what it must be, or the endpoints have no
            Incus.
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
        InjectorSettings, None if service.config is None else Path(service.config)
    )
    if endpoints.incus is None:
        raise ValueError("endpoints.toml has no incus section")
    # Everything is read before anything is opened; the certificate is read with the client.
    incus = Incus.for_service(endpoints.incus, service.account, PROJECT)
    http = connected(path, settings.orchestrator_timeout_s)
    orchestrator = Orchestrator(http, settings.orchestrator_timeout_s)
    threads = ThreadPoolExecutor(settings.phase_threads, thread_name_prefix="potka-inject-phase")
    probes = {"incus_unavailable": incus.instances}
    standing = Standing(SERVICE, orchestrator, probes, logging.getLogger("potka.inject.app"))
    injector = Injector(
        standing=standing, work=Engine(incus), orchestrator=orchestrator, threads=threads
    )
    return Built(injector, http, incus, threads)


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
    apps = applications(built.injector)
    log.info("%s starts: boot %s", SERVICE, built.injector.standing.boot)
    return serve(SERVICE, lambda sock: apps[sock.name], built.life)
