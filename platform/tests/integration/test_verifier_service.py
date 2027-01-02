"""The verifier as the process systemd starts, with a database behind it."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from potka_core.client import async_client
from potka_db.connection import engine
from potka_db.probes import ProbeResults
from potka_testing.contract import Database
from potka_testing.executor import host_files, principals_file, process
from potka_testing.orchestrator import FakeOrchestrator
from potka_testing.postgres import socket_directory
from potka_testing.records import RUN, assign, insert_run, seed
from potka_testing.verifier import SITE, TRIP, Bench, served, unit

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize(("reached", "missing"), [(True, "incus"), (False, "database")])
async def test_the_process_reaches_its_database_as_its_own_role(
    migrated_database: Database, tmp_path: Path, reached: bool, missing: str
) -> None:
    with socket_directory(migrated_database.server) as directory:
        where = directory if reached else str(tmp_path)
        host_files(tmp_path, database=migrated_database, socket_dir=where, account="potka-verify")
        async with FakeOrchestrator(tmp_path) as fake:
            paths = principals_file(tmp_path, fake.socket, service="verify")
            async with (
                process(tmp_path, paths, module="potka_verifier"),
                async_client(paths["api"], timeout=20) as api,
            ):
                answer = await api.get("/readyz")
    # No Incus is where the files say.
    said = {"status": "not ready", "reason": f"{missing}_unavailable"}
    assert (answer.status_code, answer.json()) == (503, said)


async def test_a_phase_s_rows_name_the_outputs_that_the_orchestrator_has(
    migrated_database: Database, tmp_path: Path
) -> None:
    with migrated_database.connect("potka_migrator") as conn:
        seed(conn)
        insert_run(conn)
        assign(conn)

    def keep(name: str, content: bytes) -> None:
        with migrated_database.connect("potka_migrator") as conn:
            conn.execute(
                "INSERT INTO artifacts (sha256, size, media_type, compressed, created_at,"
                " created_by) VALUES (%s, %s, 'application/octet-stream', false, now(), 'orch')",
                (name, len(content)),
            )

    bench = Bench()
    bench.units.units["nginx.service"][1] = "inactive"
    params = {key: str(value) for key, value in migrated_database.params("potka_verify").items()}
    results = ProbeResults(engine(params))
    async with served(tmp_path, work=bench.judge(), results=results) as service:
        service.fake.keeps = keep
        status, said = await service.ask(
            "preconditions", RUN, run=bench.run(), probes=[unit()], health=[SITE, TRIP], timeout_s=1
        )
        kept = service.fake.artifacts
    assert (status, said["result"], said["rounds"]) == (200, "failed", 1)
    with migrated_database.connect("potka_migrator") as conn:
        rows = conn.execute(
            "SELECT run_id, phase, probe, passed, output_artifact FROM probe_results ORDER BY id"
        ).fetchall()
    assert [row[:4] for row in rows] == [
        (RUN, "preconditions", "http_get", True),
        (RUN, "preconditions", "unit_state", False),
        (RUN, "preconditions", "http_roundtrip", True),
    ]
    assert {row[4] for row in rows} == kept.keys() and len(kept) == 3
    assert all(hashlib.sha256(content).hexdigest() == name for name, content in kept.items())
