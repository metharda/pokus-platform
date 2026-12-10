"""The executor as the process systemd starts, with a policy engine and a database behind it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from potka_core.client import async_client
from potka_executor.settings import BODY_LIMIT
from potka_testing.contract import Database
from potka_testing.executor import host_files, principals_file, process
from potka_testing.orchestrator import FakeOrchestrator
from potka_testing.pipelines import MIGRATOR
from potka_testing.postgres import socket_directory
from potka_testing.records import insert_run, seed
from potka_testing.registrations import RUN, registration

pytestmark = pytest.mark.anyio
TOOLS = ["list_nodes", "get_service_status"]
TARGET = json.dumps(registration(tools=TOOLS, evidence_tools=TOOLS)).encode()
STARTED = "potka.exec.started"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def database_socket(migrated_database: Database) -> Iterator[str]:
    """The socket directory through which the process reaches the tests' server."""
    with socket_directory(migrated_database.server) as directory:
        yield directory


def own_call(ident: str, tool: str = "list_nodes", **args: str) -> bytes:
    call = {"run_id": RUN, "tool": tool, "args": args, "tool_call_id": ident}
    return json.dumps(call).encode()


def said(answer: httpx.Response) -> tuple[int, Any]:
    return answer.status_code, answer.json()


async def until(reached: Callable[[], object]) -> None:
    for _ in range(1000):
        if reached():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("not reached")


@pytest.fixture
async def orchestrator(
    migrated_database: Database, tmp_path: Path
) -> AsyncIterator[FakeOrchestrator]:
    """The tests' orchestrator, which writes an artifact's row as the real one does."""
    with migrated_database.connect(MIGRATOR) as conn:
        seed(conn)
        insert_run(conn, id=RUN)

    def keep(name: str, content: bytes) -> None:
        with migrated_database.connect(MIGRATOR) as conn:
            conn.execute(
                "INSERT INTO artifacts (sha256, size, media_type, compressed, created_at,"
                " created_by) VALUES (%s, %s, 'application/octet-stream', false, now(), 'orch')"
                " ON CONFLICT DO NOTHING",
                (name, len(content)),
            )

    async with FakeOrchestrator(tmp_path) as fake:
        fake.keeps = keep
        yield fake


def rows(database: Database, table: str) -> list[tuple[Any, ...]]:
    with database.connect(MIGRATOR) as conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()  # noqa: S608


async def test_the_process_serves_a_run_and_a_new_start_knows_none_of_it(
    migrated_database: Database,
    database_socket: str,
    opa_server: str,
    orchestrator: FakeOrchestrator,
    tmp_path: Path,
) -> None:
    host = tmp_path / "host"
    host.mkdir()
    host_files(host, opa_url=opa_server, database=migrated_database, socket_dir=database_socket)
    paths = principals_file(host, orchestrator=orchestrator.socket)
    async with process(host, paths) as logged, async_client(paths["api"], timeout=20) as api:
        await until(lambda: orchestrator.taken)
        (start,) = orchestrator.taken
        assert (start.type, start.data["fault"]) == (STARTED, None)
        # The policy engine and the database answer; no Incus is where the files say.
        assert said(await api.get("/readyz")) == (
            503,
            {"status": "not ready", "reason": "incus_unavailable"},
        )
        assert said(await api.post("/targets", content=TARGET)) == (201, {"status": "registered"})
        answer = await api.post("/tool-calls", content=own_call("own-1"))
        assert answer.status_code == 200
        result = answer.json()
        assert (result["status"], result["policy"]) == (
            "ok",
            {"effect": "allow", "reason": "read_only_for_orchestrator"},
        )
        assert [node["alias"] for node in json.loads(result["stdout"])["nodes"]] == ["web", "db"]
        # Recorded as the executor's role, and told to the orchestrator.
        counts = [len(rows(migrated_database, t)) for t in ("tool_calls", "executions")]
        assert counts == [1, 1] and len(orchestrator.artifacts) == 2
        # The handler's work is a row like a command's, with no command.
        with migrated_database.connect(MIGRATOR) as conn:
            done = conn.execute("SELECT argv, status, exit_code FROM executions").fetchall()
        assert [tuple(row) for row in done] == [([], "ok", None)]
        assert [event.type for event in orchestrator.taken][1:] == ["potka.exec.tool-call"]
        # A command's tool needs Incus: the failure is the infrastructure's.
        status = own_call("own-2", "get_service_status", node="web", unit="nginx.service")
        assert said(await api.post("/tool-calls", content=status)) == (
            503,
            {"failure": "incus_unavailable"},
        )
        # That failure closes no run: its next call is taken.
        assert (await api.post("/tool-calls", content=own_call("own-3"))).status_code == 200
        # This process is not the agent runner: its socket answers it nothing.
        async with async_client(paths["agent"], timeout=20) as agent:
            for path in ("/healthz", "/tool-calls"):
                assert (await agent.get(path)).status_code == 403
    assert logged[0] == f"exec starts: boot {start.data['boot']}"
    assert "the start's event was taken" in logged and "a run was registered" in logged
    assert logged[-1] == "exec stopped"

    # Started again, it is another start, and knows no run.
    async with process(host, paths) as logged, async_client(paths["api"], timeout=20) as api:
        await until(lambda: len([e for e in orchestrator.taken if e.type == STARTED]) == 2)
        again = orchestrator.taken[-1]
        assert again.data["fault"] is None and again.data["boot"] != start.data["boot"]
        assert said(await api.post("/tool-calls", content=own_call("own-4"))) == (
            404,
            {"detail": "unknown_run"},
        )
        assert said(await api.delete(f"/targets/{RUN}")) == (404, {"detail": "unknown_run"})
        # The run's ID names a run again once it is registered again.
        assert said(await api.post("/targets", content=TARGET)) == (201, {"status": "registered"})
    assert logged[-1] == "exec stopped"


async def test_the_process_reads_no_body_beyond_the_limit_and_answers_on(
    migrated_database: Database,
    database_socket: str,
    opa_server: str,
    orchestrator: FakeOrchestrator,
    tmp_path: Path,
) -> None:
    host = tmp_path / "host"
    host.mkdir()
    host_files(host, opa_url=opa_server, database=migrated_database, socket_dir=database_socket)
    paths = principals_file(host, orchestrator=orchestrator.socket)
    large = json.dumps({"run_id": RUN, "pad": "x" * BODY_LIMIT}).encode()

    async def pieces() -> AsyncIterator[bytes]:
        for start in range(0, len(large), 65536):
            yield large[start : start + 65536]

    async with process(host, paths), async_client(paths["api"], timeout=20) as api:
        await until(lambda: orchestrator.taken)
        assert said(await api.post("/targets", content=TARGET)) == (201, {"status": "registered"})
        for content in (large, pieces()):
            answer = await api.post("/tool-calls", content=content)
            assert said(answer) == (422, {"detail": "bad_request"})
        # A path that is none and an error of the request's form have the executor's words.
        assert said(await api.get("/targets/")) == (404, {"detail": "not_found"})
        assert said(await api.get("/tool-calls")) == (405, {"detail": "method_not_allowed"})
        assert (await api.post("/tool-calls", content=own_call("own-1"))).status_code == 200
    assert len(rows(migrated_database, "tool_calls")) == 1


async def test_a_run_s_end_that_waits_when_the_process_stops_is_not_confirmed(
    migrated_database: Database,
    database_socket: str,
    opa_server: str,
    orchestrator: FakeOrchestrator,
    tmp_path: Path,
) -> None:
    host = tmp_path / "host"
    host.mkdir()
    host_files(host, opa_url=opa_server, database=migrated_database, socket_dir=database_socket)
    (host / "settings.json").write_text(json.dumps({"orchestrator_timeout_s": 120}))
    paths = principals_file(host, orchestrator=orchestrator.socket, config=host / "settings.json")
    async with async_client(paths["api"], timeout=60) as api:
        async with process(host, paths, grace=1) as logged:
            await until(lambda: orchestrator.taken)
            assert (await api.post("/targets", content=TARGET)).status_code == 201
            # A call that stays in flight: the event of its failure gets no answer.
            orchestrator.faults["event"] = "silent"
            status = own_call("own-1", "get_service_status", node="web", unit="nginx.service")
            calling = asyncio.ensure_future(api.post("/tool-calls", content=status))
            await until(lambda: orchestrator.requests.count(("POST", "/events")) == 2)
            ending = asyncio.ensure_future(api.delete(f"/targets/{RUN}"))
            await asyncio.sleep(0.3)
            assert not calling.done() and not ending.done()
        # The process has stopped: neither was answered as done, the run's end least of all.
        answers = await asyncio.gather(calling, ending, return_exceptions=True)
    # The server gave both up after its wait and answered them itself.
    for answer in answers:
        assert isinstance(answer, httpx.Response), answer
        assert (answer.status_code, answer.text) == (500, "Internal Server Error")
    assert "Cancel 2 running task(s), timeout graceful shutdown exceeded" in logged
    assert "a run has ended" not in logged and logged[-1] == "exec stopped"
