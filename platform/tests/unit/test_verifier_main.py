"""The verifier's entry point: what it is built from, what it cannot start without, its stop."""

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
import potka_db.connection
import pytest
from potka_core.client import async_client
from potka_core.restricted import Restricted
from potka_testing.executor import host_files, principals_file, process
from potka_testing.orchestrator import FakeOrchestrator
from potka_testing.verifier import RUN, Phases, body
from potka_verifier import main as entry
from potka_verifier.judge import Judge
from potka_verifier.main import build, main
from potka_verifier.requests import Settled
from sqlalchemy import event

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host's files as the verifier reads them, with nothing behind what they name."""
    host_files(tmp_path, account="potka-verify")
    told(tmp_path)
    monkeypatch.setattr(potka_core.principals, "PATH", tmp_path / "principals.json")
    monkeypatch.setattr(potka_core.endpoints, "PATH", tmp_path / "endpoints.toml")
    monkeypatch.setattr(potka_db.connection, "PASSWORD_DIR", tmp_path / "postgres")
    monkeypatch.setattr(entry, "setup_logging", lambda service: None)
    return tmp_path


def told(host: Path, config: Path | None = None) -> dict[str, str]:
    """Write ``principals.json``; where the verifier's socket is then."""
    return principals_file(host, str(host / "orch.sock"), config, service="verify")


def settings(host: Path, **values: Any) -> None:
    """Give the verifier a settings file with VALUES."""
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
    one = next(s for s in found if s["service"] == "verify")
    found.append({**one, "name": "more", "fd_name": "more", "path": one["path"] + ".more"})


def without_table(name: str) -> Callable[[Path], None]:
    """A host whose ``endpoints.toml`` has not the table NAME, nor one below it."""

    def changed(host: Path) -> None:
        text = (host / "endpoints.toml").read_text(encoding="utf-8")
        tables = re.split(r"(?m)^(?=\[)", text)
        kept = [table for table in tables if not table.startswith((f"[{name}]", f"[{name}."))]
        assert len(kept) < len(tables)
        (host / "endpoints.toml").write_text("".join(kept), encoding="utf-8")

    return changed


CASES: dict[str, tuple[Callable[[Path], object], str]] = {
    "no principals": (
        lambda host: (host / "principals.json").unlink(),
        r"^\[Errno 2\] No such file or directory: '[^']*/principals\.json'$",
    ),
    "no socket of its own": (
        sockets(without("verify", "api")),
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
    "no incus": (without_table("incus"), r"^endpoints\.toml has no incus section$"),
    "no database": (without_table("postgres"), r"^endpoints\.toml has no postgres section$"),
    "no role of its own": (
        lambda host: (host / "endpoints.toml").write_text(
            re.sub(r"(?m)^verify *=.*\n", "", (host / "endpoints.toml").read_text("utf-8")), "utf-8"
        ),
        r"^the service verify has no database role in endpoints\.toml$",
    ),
    "no password": (
        lambda host: (host / "postgres" / "potka_verify").unlink(),
        r"^the secret potka_verify cannot be read: FileNotFoundError$",
    ),
    "no certificate": (
        lambda host: shutil.rmtree(host / "incus" / "potka-verify"),
        r"^\[Errno 2\] No such file or directory$",
    ),
    "no settings file": (
        lambda host: told(host, host / "settings.json"),
        r"settings\.json: \[Errno 2\] No such file or directory: '[^']*/settings\.json'$",
    ),
    "a setting it has not": (
        lambda host: settings(host, body_limit=1),
        r"settings\.json: 1 validation error for VerifierSettings\nbody_limit\n +Extra inputs",
    ),
    "no thread": (
        lambda host: settings(host, phase_threads=0),
        r"settings\.json: 1 validation error for VerifierSettings\nphase_threads\n +Input should",
    ),
    "more threads than it has connections to Incus": (
        lambda host: settings(host, phase_threads=65),
        r"settings\.json: 1 validation error for VerifierSettings\nphase_threads\n +Input should",
    ),
    "no time for the orchestrator": (
        lambda host: settings(host, orchestrator_timeout_s=0),
        r"1 validation error for VerifierSettings\norchestrator_timeout_s\n +Input should",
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
    assert (record.name, record.levelname, record.exc_info) == ("potka.verify", "ERROR", None)
    assert record.msg == "%s cannot start: %s" and isinstance(record.args, tuple)
    service, said = record.args
    assert service == "verify" and isinstance(said, str)
    assert re.search(why, said), said


async def test_the_service_is_built_from_a_host_s_files_and_closes_what_it_opened(
    host: Path,
) -> None:
    built = build()
    assert (built.threads._max_workers, built.orchestrator.timeout.read) == (32, 30)
    assert built.orchestrator._transport._pool._uds == str(host / "orch.sock")  # type: ignore[attr-defined]
    assert built.verifier._orchestrator._timeout_s == 30
    closed: list[Any] = []
    event.listen(built.engine, "engine_disposed", closed.append)
    async with built.life():
        assert not built.orchestrator.is_closed and not built.threads._shutdown and not closed
    assert built.orchestrator.is_closed and built.threads._shutdown and closed == [built.engine]
    with pytest.raises(RuntimeError, match="closed"):
        built.incus._http.get("/1.0")
    assert isinstance(built.verifier._work, Judge) and built.verifier._work._every == 12
    settings(host, orchestrator_timeout_s=7, phase_threads=3, round_trip_every=5)
    built = build()
    assert isinstance(built.verifier._work, Judge) and built.verifier._work._every == 5
    assert (built.threads._max_workers, built.orchestrator.timeout.read) == (3, 7)
    assert built.verifier._orchestrator._timeout_s == 7
    async with built.life():
        pass


async def test_the_stop_waits_for_a_phase_and_its_event_before_anything_is_closed(
    host: Path,
) -> None:
    phases = Phases()
    async with FakeOrchestrator(host) as fake:
        built = build()
        built.verifier._work = phases  # type: ignore[misc]
        life = built.life()
        await life.__aenter__()
        assert await built.verifier.standing.started()
        phases.go.clear()
        given = Restricted(Settled.model_validate_json(json.dumps(body())))
        caller = asyncio.ensure_future(built.verifier.phase("final", RUN, given))
        await asyncio.sleep(0.05)
        stopping = asyncio.ensure_future(life.__aexit__(None, None, None))
        await asyncio.sleep(0.05)
        assert not stopping.done() and not built.orchestrator.is_closed
        phases.go.set()
        await stopping
        assert await caller == phases.said[0]
        assert [event.type for event in fake.taken] == [
            "potka.verify.started",
            "potka.verify.phase",
        ]
    assert built.orchestrator.is_closed and len(phases.given) == 1


async def test_it_is_ready_when_the_database_and_incus_answer(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with FakeOrchestrator(host) as fake:
        built = build()
        async with built.life():
            assert await built.verifier.standing.ready() == "database_unavailable"
        # What is asked is taken when the service is built.
        monkeypatch.setattr(type(built.verifier._results), "check", lambda self: None)
        built = build()
        async with built.life():
            assert await built.verifier.standing.ready() == "incus_unavailable"
        monkeypatch.setattr(type(built.incus), "instances", lambda self: ())
        built = build()
        async with built.life():
            assert await built.verifier.standing.ready() is None
        assert [event.type for event in fake.taken] == ["potka.verify.started"] * 3


async def test_the_entry_point_serves_its_one_socket_until_it_is_stopped(host: Path) -> None:
    paths = told(host)
    assert list(paths) == ["api"]
    async with (
        FakeOrchestrator(host) as fake,
        process(host, paths, module="potka_verifier") as logged,
        async_client(paths["api"], timeout=5) as http,
    ):
        answer = await http.post(f"/runs/{RUN}/final", json=body(scenario="001"))
        assert (answer.status_code, answer.json()) == (422, {"detail": "bad_request"})
        (started,) = fake.taken
    assert logged[0] == f"verify starts: boot {started.data['boot']}"
    assert logged[-1] == "verify stopped"
    # The server logs no error of its own: its lines would name the code that failed.
    assert not [line for line in logged if "Exception" in line]
