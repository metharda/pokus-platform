"""The results of probes: a round's rows together, by a role that inserts them and reads none."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from potka_db.calls import RecordError
from potka_db.connection import engine
from potka_db.events import first_prev_hash
from potka_db.probes import ProbeResult, ProbeResults
from potka_db.sealing import seal
from potka_testing.contract import Database
from potka_testing.records import ARTIFACT, RUN, assign, insert_run, seed
from pydantic import ValidationError

VERIFIER = "potka_verify"
MIGRATOR = "potka_migrator"
WRITERS = {VERIFIER, "potka_inject", "potka_orch", MIGRATOR}
"""The logins that can insert: the verifier's, whose rows they are; the other
service of its profile; the orchestrator's; and the migrator's, which owns them."""
READERS = {"potka_orch", "potka_eval", MIGRATOR}
"""The logins that can read: the two that read every record, and the migrator's."""


def result(**changes: Any) -> ProbeResult:
    row: dict[str, Any] = {
        "phase": "poll",
        "probe": "http_get",
        "params": {"node": "web", "endpoint": "site", "status": 200},
        "passed": True,
        "reason": None,
        "facts": {"status": 200, "answer": "whole"},
        "round": 3,
        "attempt": 1,
        "counted": True,
        "started_at": "2027-01-02T10:00:00.000001Z",
        "started_ns": 7,
        "duration_ms": 12,
        "output_artifact": ARTIFACT,
    }
    return ProbeResult(**{**row, **changes})


def as_role(database: Database, login: str) -> ProbeResults:
    params = {key: str(value) for key, value in database.params(login).items()}
    return ProbeResults(engine(params))


@pytest.fixture
def database(migrated_database: Database) -> Database:
    with migrated_database.connect(MIGRATOR) as conn:
        seed(conn)
        insert_run(conn)
        assign(conn)
    return migrated_database


@pytest.fixture
def rows(database: Database) -> Callable[[], list[dict[str, Any]]]:
    def read() -> list[dict[str, Any]]:
        with database.connect(MIGRATOR) as conn:
            cursor = conn.execute("SELECT * FROM probe_results ORDER BY id")
            names = [column.name for column in cursor.description or ()]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    return read


def not_written(write: Callable[[], object]) -> None:
    with pytest.raises(RecordError) as raised:
        write()
    error = raised.value
    assert str(error) == "the record was not written"
    assert error.__cause__ is None and error.__context__ is None


def test_a_round_s_rows_are_written_as_they_are(
    database: Database, rows: Callable[[], list[dict[str, Any]]]
) -> None:
    before = datetime.now(UTC).replace(microsecond=0)
    writer = as_role(database, VERIFIER)
    lost = result(
        probe="unit_state",
        params={},
        passed=None,
        reason="timed_out",
        facts={},
        counted=False,
        attempt=2,
        output_artifact=None,
    )
    writer.add(RUN, [result(), lost, result(passed=False, phase="final")])
    writer.add(RUN, [])
    first, second, third = rows()
    assert first.pop("created_at") == second["created_at"] == third["created_at"] >= before
    assert first == {
        "id": first["id"],
        "run_id": RUN,
        "phase": "poll",
        "probe": "http_get",
        "params": {"node": "web", "endpoint": "site", "status": 200},
        "passed": True,
        "detail": {
            "round": 3,
            "attempt": 1,
            "counted": True,
            "reason": None,
            "facts": {"status": 200, "answer": "whole"},
            "started_at": "2027-01-02T10:00:00.000001Z",
            "started_ns": 7,
            "duration_ms": 12,
        },
        "output_artifact": ARTIFACT,
    }
    assert (second["passed"], second["params"], second["output_artifact"]) == (None, {}, None)
    assert second["detail"]["reason"] == "timed_out" and second["detail"]["attempt"] == 2
    assert second["detail"]["counted"] is False
    assert (third["passed"], third["phase"]) == (False, "final")


def test_one_row_that_cannot_be_written_leaves_the_round_unwritten(
    database: Database, rows: Callable[[], list[dict[str, Any]]]
) -> None:
    writer = as_role(database, VERIFIER)
    unkept = result(output_artifact="0" * 64)
    not_written(lambda: writer.add(RUN, [result(), unkept]))
    not_written(lambda: writer.add(RUN, [result(), result(params={"body": "\x00"})]))
    not_written(lambda: writer.add("01HZY00000000000000000RN02", [result()]))
    assert rows() == []


def test_a_sealed_run_takes_no_row(
    database: Database, rows: Callable[[], list[dict[str, Any]]]
) -> None:
    writer = as_role(database, VERIFIER)
    writer.add(RUN, [result()])
    params = {key: str(value) for key, value in database.params(MIGRATOR).items()}
    with engine(params).connect() as conn:
        sealed_at = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
        seal(conn, RUN, sealed_at, 1, ARTIFACT, ARTIFACT, first_prev_hash(RUN))
        conn.commit()
    not_written(lambda: writer.add(RUN, [result()]))
    assert len(rows()) == 1


def test_every_login_writes_and_reads_the_rows_or_does_not(
    database: Database, rows: Callable[[], list[dict[str, Any]]]
) -> None:
    logins = set(database.roles.logins())
    assert logins > WRITERS | READERS and len(logins) == 9
    for login in sorted(logins - WRITERS):
        not_written(lambda login=login: as_role(database, login).add(RUN, [result()]))  # type: ignore[misc]
    assert rows() == []
    for login in sorted(WRITERS):
        as_role(database, login).add(RUN, [result()])
    assert len(rows()) == len(WRITERS)
    read = set()
    for login in sorted(logins):
        with database.connect(login) as conn:
            try:
                conn.execute("SELECT count(passed) FROM probe_results")
            except psycopg.errors.InsufficientPrivilege:
                continue
            read.add(login)
    assert read == READERS


@pytest.mark.parametrize("login", [VERIFIER, "potka_inject"])
def test_the_operators_role_inserts_these_rows_and_has_nothing_else(
    database: Database, login: str
) -> None:
    as_role(database, login).add(RUN, [result()])
    refused = [
        "SELECT id FROM probe_results",
        "INSERT INTO probe_results (run_id, phase, probe, params, passed, detail, created_at)"
        " VALUES (%(run)s, 'poll', 'p', '{}', true, '{}', now()) RETURNING id",
        "UPDATE probe_results SET passed = true",
        "DELETE FROM probe_results",
        "TRUNCATE probe_results",
        "SELECT phase FROM runs",
        "SELECT campaign_id FROM runs",
        "UPDATE runs SET phase = 'sealed'",
        "SELECT * FROM artifacts",
        "SELECT * FROM scenario_versions",
        "SELECT * FROM run_events",
        "SELECT * FROM run_summaries",
        "SELECT * FROM restricted.run_assignments",
        "SELECT * FROM restricted.scenario_payloads",
        "INSERT INTO annotations (run_id, author, kind, body, created_at)"
        " VALUES (%(run)s, 'a', 'note', 'b', now())",
    ]
    for statement in refused:
        with (
            database.connect(login) as conn,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            conn.execute(statement, {"run": RUN})
    with database.connect(login) as conn:
        assert conn.execute("SELECT id, sealed_at FROM runs").fetchall() == [(RUN, None)]


@pytest.mark.parametrize(
    "changes",
    [
        {"passed": None},
        {"reason": "timed_out"},
        {"passed": None, "reason": "Timed out: zq-marked-value"},
        {"passed": 1},
        {"phase": "baseline"},
        {"probe": ""},
        {"probe": "p" * 64},
        {"params": {"at": datetime(2027, 1, 2, tzinfo=UTC)}},
        {"params": {"zq-marked-value": float("nan")}},
        {"facts": {"load": 1.5}},
        {"facts": {"up": True}},
        {"facts": {"up": None}},
        {"round": 0},
        {"attempt": 0},
        {"round": 2**31},
        {"counted": None},
        {"started_ns": -1},
        {"duration_ms": 2**63},
        {"duration_ms": 1.0},
        {"output_artifact": "zq-marked-value"},
        {"output_artifact": ARTIFACT + "0"},
        {"output_artifact": "A" * 64},
        {"more": 1},
    ],
)
def test_a_row_that_says_what_cannot_be_is_refused_and_no_value_of_it_repeated(
    changes: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError) as raised:
        result(**changes)
    assert "zq-marked-value" not in str(raised.value).replace("params.zq-marked-value", "")


def test_a_row_shows_neither_its_probe_nor_what_it_asks() -> None:
    shown = repr(result())
    assert "http_get" not in shown and "site" not in shown and "answer" not in shown
    assert "round=3" in shown
