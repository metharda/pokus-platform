"""The injector's entry point: what it is built from, what it cannot start without, its stop."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import potka_core.endpoints
import potka_core.principals
import pytest
from potka_core.client import async_client
from potka_core.restricted import Restricted
from potka_injector import main as entry
from potka_injector.main import build, main
from potka_injector.requests import Asked
from potka_testing.executor import host_files, principals_file, process
from potka_testing.injector import RUN, Phases, body
from potka_testing.orchestrator import FakeOrchestrator

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host's files as the injector reads them, with nothing behind what they name."""
    host_files(tmp_path, account="potka-inject")
    told(tmp_path)
    monkeypatch.setattr(potka_core.principals, "PATH", tmp_path / "principals.json")
    monkeypatch.setattr(potka_core.endpoints, "PATH", tmp_path / "endpoints.toml")
    monkeypatch.setattr(entry, "setup_logging", lambda service: None)
    return tmp_path


def told(host: Path, config: Path | None = None) -> dict[str, str]:
    """Write ``principals.json``; where the injector's socket is then."""
    return principals_file(host, str(host / "orch.sock"), config, service="inject")


def settings(host: Path, **values: Any) -> None:
    """Give the injector a settings file with VALUES."""
    (host / "settings.json").write_text(json.dumps(values), encoding="utf-8")
    told(host, host / "settings.json")


def sockets(change: Callable[[list[dict[str, Any]]], object]) -> Callable[[Path], None]:
    """A change of the sockets in ``principals.json``."""

    def changed(host: Path) -> None:
        data = json.loads((host / "principals.json").read_text(encoding="utf-8"))
        change(data["sockets"])
        (host / "principals.json").write_text(json.dumps(data), encoding="utf-8")

    return changed


def without(service: str, name: str) -> Callable[[list[dict[str, Any]]], None]:
    def change(found: list[dict[str, Any]]) -> None:
        found[:] = [s for s in found if (s["service"], s["name"]) != (service, name)]

    return change


def second(found: list[dict[str, Any]]) -> None:
    one = next(s for s in found if s["service"] == "inject")
    found.append({**one, "name": "more", "fd_name": "more", "path": one["path"] + ".more"})


def no_incus(host: Path) -> None:
    text = (host / "endpoints.toml").read_text(encoding="utf-8")
    tables = re.split(r"(?m)^(?=\[)", text)
    kept = [table for table in tables if not table.startswith("[incus]")]
    assert len(kept) == len(tables) - 1
    (host / "endpoints.toml").write_text("".join(kept), encoding="utf-8")


CASES: dict[str, tuple[Callable[[Path], object], str]] = {
    "no principals": (
        lambda host: (host / "principals.json").unlink(),
        r"^\[Errno 2\] No such file or directory: '[^']*/principals\.json'$",
    ),
    "no socket of its own": (
        sockets(without("inject", "api")),
        r"^principals\.json gives the service other sockets than api$",
    ),
    "a second socket": (
        sockets(second),
        r"^principals\.json gives the service other sockets than api$",
    ),
    "no socket of the orchestrator": (
        sockets(without("orch", "svc")),
        r"^no socket orch/svc in principals\.json$",
    ),
    "no endpoints": (
        lambda host: (host / "endpoints.toml").unlink(),
        r"^\[Errno 2\] No such file or directory: '[^']*/endpoints\.toml'$",
    ),
    "no incus": (no_incus, r"^endpoints\.toml has no incus section$"),
    "no certificate": (
        lambda host: shutil.rmtree(host / "incus" / "potka-inject"),
        r"^\[Errno 2\] No such file or directory$",
    ),
    "no settings file": (
        lambda host: told(host, host / "settings.json"),
        r"settings\.json: \[Errno 2\] No such file or directory: '[^']*/settings\.json'$",
    ),
    "a setting it has not": (
        lambda host: settings(host, body_limit=1),
        r"settings\.json: 1 validation error for InjectorSettings\nbody_limit\n +Extra inputs",
    ),
    "no thread": (
        lambda host: settings(host, phase_threads=0),
        r"settings\.json: 1 validation error for InjectorSettings\nphase_threads\n +Input should",
    ),
    "more threads than it has connections to Incus": (
        lambda host: settings(host, phase_threads=65),
        r"settings\.json: 1 validation error for InjectorSettings\nphase_threads\n +Input should",
    ),
    "no time for the orchestrator": (
        lambda host: settings(host, orchestrator_timeout_s=0),
        r"1 validation error for InjectorSettings\norchestrator_timeout_s\n +Input should",
    ),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_what_the_service_cannot_start_without_ends_it_with_one_line(
    host: Path, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    spoil, why = CASES[case]
    spoil(host)
    with caplog.at_level(logging.DEBUG):
        assert main() == 1
    (record,) = caplog.records
    assert (record.name, record.levelname, record.exc_info) == ("potka.inject", "ERROR", None)
    assert record.msg == "%s cannot start: %s" and isinstance(record.args, tuple)
    service, said = record.args
    assert service == "inject" and isinstance(said, str)
    assert re.search(why, said), said


async def test_the_service_is_built_from_a_host_s_files_and_closes_what_it_opened(
    host: Path,
) -> None:
    built = build()
    assert (built.threads._max_workers, built.orchestrator.timeout.read) == (32, 30)
    assert built.orchestrator._transport._pool._uds == str(host / "orch.sock")  # type: ignore[attr-defined]
    assert built.injector._orchestrator._timeout_s == 30
    async with built.life():
        assert not built.orchestrator.is_closed and not built.threads._shutdown
    assert built.orchestrator.is_closed and built.threads._shutdown
    with pytest.raises(RuntimeError, match="closed"):
        built.incus._http.get("/1.0")
    settings(host, orchestrator_timeout_s=7, phase_threads=3)
    built = build()
    assert (built.threads._max_workers, built.orchestrator.timeout.read) == (3, 7)
    assert built.injector._orchestrator._timeout_s == 7
    async with built.life():
        pass


async def test_the_stop_waits_for_a_phase_and_its_event_before_anything_is_closed(
    host: Path,
) -> None:
    phases = Phases()
    async with FakeOrchestrator(host) as fake:
        built = build()
        built.injector._work = phases  # type: ignore[misc]
        life = built.life()
        await life.__aenter__()
        assert await built.injector.standing.started()
        phases.go.clear()
        given = Restricted(Asked.model_validate_json(json.dumps(body())))
        caller = asyncio.ensure_future(built.injector.phase("setup", RUN, given))
        await asyncio.sleep(0.05)
        stopping = asyncio.ensure_future(life.__aexit__(None, None, None))
        await asyncio.sleep(0.05)
        assert not stopping.done() and not built.orchestrator.is_closed
        phases.go.set()
        await stopping
        assert (await caller).done
        assert [event.type for event in fake.taken] == [
            "potka.inject.started",
            "potka.inject.phase",
        ]
    assert built.orchestrator.is_closed and len(phases.given) == 1


async def test_it_is_ready_when_incus_answers(host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeOrchestrator(host) as fake:
        built = build()
        async with built.life():
            assert await built.injector.standing.ready() == "incus_unavailable"
        monkeypatch.setattr(type(built.incus), "instances", lambda self: ())
        built = build()
        async with built.life():
            assert await built.injector.standing.ready() is None
        assert [event.type for event in fake.taken] == ["potka.inject.started"] * 2


async def test_the_entry_point_serves_its_one_socket_until_it_is_stopped(host: Path) -> None:
    paths = told(host)
    assert list(paths) == ["api"]
    async with (
        FakeOrchestrator(host) as fake,
        process(host, paths, module="potka_injector") as logged,
        async_client(paths["api"], timeout=5) as http,
    ):
        answer = await http.post(f"/runs/{RUN}/setup", json=body(scenario="001"))
        assert (answer.status_code, answer.json()) == (422, {"detail": "bad_request"})
        answer = await http.post(f"/runs/{RUN}/setup", json=body())
        # Nothing listens where the host's files say that Incus is.
        assert (answer.status_code, answer.json()["done"]) == (200, False)
        assert answer.json()["failure"]["cause"] == "target_failure"
        started, _ = fake.taken
    assert logged[0] == f"inject starts: boot {started.data['boot']}"
    assert any(re.fullmatch(r"setup ended after .* s: target_failure", one) for one in logged)
    assert logged[-1] == "inject stopped"
    # The server logs no error of its own: its lines would name the code that failed.
    assert not [line for line in logged if "Exception" in line]
