"""A call's records: each written once, in a transaction of its own, by a role that only inserts."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Any

import pytest
from potka_db.calls import (
    Execution,
    PolicyDecision,
    RecordError,
    Records,
    ToolCall,
)
from potka_db.connection import engine
from potka_db.events import first_prev_hash
from potka_db.sealing import seal
from potka_testing.contract import Database
from potka_testing.records import ARTIFACT, RUN, assign, insert_run, seed
from sqlalchemy import text

EXECUTOR = "potka_exec"
MIGRATOR = "potka_migrator"
INPUT_HASH = "1" * 64
BUNDLE_HASH = "2" * 64
OTHER_RUN = "01HZY00000000000000000RN02"


def call(**changes: Any) -> ToolCall:
    row: dict[str, Any] = {
        "run_id": RUN,
        "step": 1,
        "caller": "agent",
        "tool": "restart_service",
        "tool_version": "2",
        "args": {"node": "web", "service": "nginx.service"},
        "meta": {"action_confidence": 7, "rationale": "the unit is stopped"},
        "valid": True,
        "validation_error": None,
    }
    row.update(changes)
    return ToolCall(**row)


def refused_call(**changes: Any) -> ToolCall:
    return call(
        **{"args": {}, "meta": {}, "valid": False, "validation_error": "bad_value", **changes}
    )


def decision(**changes: Any) -> PolicyDecision:
    row: dict[str, Any] = {
        "effect": "allow",
        "rule_id": "low_risk_allowed",
        "reason": "low_risk",
        "input_hash": INPUT_HASH,
        "bundle_hash": BUNDLE_HASH,
    }
    row.update(changes)
    return PolicyDecision(**row)


def execution(**changes: Any) -> Execution:
    row: dict[str, Any] = {
        "node_alias": "web",
        "instance_name": "t-4f9a1c",
        "argv": ("timeout", "--kill-after=5s", "30s", "systemctl", "restart", "nginx.service"),
        "exit_code": 0,
        "status": "ok",
        "duration_ms": 412,
        "stdout_artifact": ARTIFACT,
        "stderr_artifact": None,
        "truncated": False,
        "post_check": {"exit_code": 0, "stdout": "active\n", "stderr": ""},
    }
    row.update(changes)
    return Execution(**row)


def as_role(database: Database, login: str, timeout_s: int = 10) -> Records:
    params = {key: str(value) for key, value in database.params(login).items()}
    return Records(engine(params), timeout_s)


@pytest.fixture
def database(migrated_database: Database) -> Database:
    with migrated_database.connect(MIGRATOR) as conn:
        seed(conn)
        insert_run(conn)
        assign(conn)
    return migrated_database


@pytest.fixture
def records(database: Database) -> Records:
    return as_role(database, EXECUTOR)


@pytest.fixture
def rows(database: Database) -> Callable[[str], list[dict[str, Any]]]:
    """What a table holds, read by another connection than the writer's."""

    def read(table: str) -> list[dict[str, Any]]:
        assert table in {"tool_calls", "policy_decisions", "executions"}
        with database.connect(MIGRATOR) as conn:
            cursor = conn.execute(f"SELECT * FROM {table} ORDER BY id")  # noqa: S608
            names = [column.name for column in cursor.description or ()]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    return read


def seal_run(database: Database) -> None:
    params = {key: str(value) for key, value in database.params(MIGRATOR).items()}
    with engine(params).connect() as conn:
        sealed_at = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
        seal(conn, RUN, sealed_at, 1, ARTIFACT, ARTIFACT, first_prev_hash(RUN))
        conn.commit()


def not_written(write: Callable[[], object]) -> None:
    with pytest.raises(RecordError) as raised:
        write()
    error = raised.value
    assert str(error) == "the record was not written" and error.args == (str(error),)
    assert error.__cause__ is None and error.__context__ is None


# The three rows.


def test_a_call_is_recorded_and_its_row_s_id_is_returned(
    records: Records, rows: Callable[[str], list[dict[str, Any]]]
) -> None:
    before = datetime.now(UTC)
    first = records.tool_call(call())
    second = records.tool_call(
        refused_call(step=2, caller="orchestrator", tool="", tool_version="")
    )
    assert type(first) is int and second == first + 1
    one, two = rows("tool_calls")
    assert one.pop("created_at") >= before.replace(microsecond=0)
    assert one == {
        "id": first,
        "run_id": RUN,
        "step": 1,
        "caller": "agent",
        "tool": "restart_service",
        "tool_version": "2",
        "args": {"node": "web", "service": "nginx.service"},
        "meta": {"action_confidence": 7, "rationale": "the unit is stopped"},
        "valid": True,
        "validation_error": None,
    }
    assert (two["id"], two["step"], two["caller"], two["tool"], two["tool_version"]) == (
        second,
        2,
        "orchestrator",
        "",
        "",
    )
    assert (two["args"], two["meta"], two["valid"], two["validation_error"]) == (
        {},
        {},
        False,
        "bad_value",
    )


def test_a_decision_is_recorded_for_its_call(
    records: Records, rows: Callable[[str], list[dict[str, Any]]]
) -> None:
    first = records.tool_call(call())
    second = records.tool_call(call(step=2))
    assert records.policy_decision(second, decision()) is None  # type: ignore[func-returns-value]
    records.policy_decision(
        first, decision(effect="deny", rule_id="call_invalid", reason="invalid_call:bad_value")
    )
    one, two = rows("policy_decisions")
    assert one.pop("created_at") is not None and one.pop("id") < two["id"]
    assert one == {
        "tool_call_id": second,
        "effect": "allow",
        "rule_id": "low_risk_allowed",
        "reason": "low_risk",
        "input_hash": INPUT_HASH,
        "bundle_hash": BUNDLE_HASH,
    }
    assert (two["tool_call_id"], two["effect"], two["rule_id"], two["reason"]) == (
        first,
        "deny",
        "call_invalid",
        "invalid_call:bad_value",
    )


def test_what_ran_is_recorded_for_its_call(
    records: Records, rows: Callable[[str], list[dict[str, Any]]]
) -> None:
    made = records.tool_call(call())
    records.execution(made, execution())
    # A handler's own work: no command, and for a tool that touches no node, no node.
    records.execution(
        made,
        execution(
            node_alias="",
            instance_name="",
            argv=[],
            exit_code=None,
            duration_ms=None,
            stdout_artifact=None,
            post_check=None,
        ),
    )
    records.execution(
        made,
        execution(
            status="target_unusable", exit_code=137, truncated=True, stderr_artifact=ARTIFACT
        ),
    )
    one, two, three = rows("executions")
    assert one.pop("id") < two["id"] < three["id"]
    assert one == {
        "tool_call_id": made,
        "node_alias": "web",
        "instance_name": "t-4f9a1c",
        "argv": ["timeout", "--kill-after=5s", "30s", "systemctl", "restart", "nginx.service"],
        "exit_code": 0,
        "status": "ok",
        "duration_ms": 412,
        "stdout_artifact": ARTIFACT,
        "stderr_artifact": None,
        "truncated": False,
        "post_check": {"exit_code": 0, "stdout": "active\n", "stderr": ""},
    }
    assert (two["node_alias"], two["instance_name"], two["argv"]) == ("", "", [])
    assert (two["exit_code"], two["duration_ms"], two["stdout_artifact"]) == (None, None, None)
    assert (three["status"], three["exit_code"], three["truncated"]) == (
        "target_unusable",
        137,
        True,
    )
    assert three["stderr_artifact"] == ARTIFACT


def test_a_check_that_did_not_run_is_no_value_and_not_a_json_null(
    database: Database, records: Records
) -> None:
    made = records.tool_call(call())
    records.execution(made, execution(post_check=None))
    records.execution(made, execution(post_check={}))
    with database.connect(MIGRATOR) as conn:
        found = conn.execute("SELECT post_check IS NULL FROM executions ORDER BY id").fetchall()
    assert found == [(True,), (False,)]


def test_each_row_is_committed_before_its_writer_returns(
    database: Database, records: Records
) -> None:
    def count(table: str) -> int:
        with database.connect(MIGRATOR) as conn:
            found = conn.execute(f"SELECT count(*) FROM {table}").fetchone()  # noqa: S608
        assert found is not None
        return int(found[0])

    made = records.tool_call(call())
    assert count("tool_calls") == 1
    records.policy_decision(made, decision())
    assert count("policy_decisions") == 1
    records.execution(made, execution())
    assert count("executions") == 1


# What is not written.


def test_a_call_of_no_run_and_a_row_of_no_call_are_not_written(
    records: Records, rows: Callable[[str], list[dict[str, Any]]]
) -> None:
    not_written(lambda: records.tool_call(call(run_id=OTHER_RUN)))
    made = records.tool_call(call())
    not_written(lambda: records.policy_decision(made + 1, decision()))
    not_written(lambda: records.execution(made + 1, execution()))
    assert (len(rows("tool_calls")), rows("policy_decisions"), rows("executions")) == (1, [], [])


def test_an_execution_that_names_an_artifact_that_is_not_there_is_not_written(
    records: Records, rows: Callable[[str], list[dict[str, Any]]]
) -> None:
    made = records.tool_call(call())
    not_written(lambda: records.execution(made, execution(stdout_artifact="b" * 64)))
    not_written(lambda: records.execution(made, execution(stderr_artifact="b" * 64)))
    assert rows("executions") == []


def test_a_sealed_run_takes_no_row(
    database: Database, records: Records, rows: Callable[[str], list[dict[str, Any]]]
) -> None:
    made = records.tool_call(call())
    seal_run(database)
    not_written(lambda: records.tool_call(call(step=2)))
    not_written(lambda: records.policy_decision(made, decision()))
    not_written(lambda: records.execution(made, execution()))
    assert (len(rows("tool_calls")), rows("policy_decisions"), rows("executions")) == (1, [], [])


@pytest.mark.parametrize(
    "changes",
    [
        {"args": {"node": "web", "service": "nginx\x00.service"}},
        {"meta": {"action_confidence": 7, "rationale": "\x00"}},
        {"args": {"node\x00": "web"}},
        {"tool_version": "2\x00"},
    ],
)
def test_a_row_the_database_does_not_take_is_not_written_and_nothing_of_it_is_told(
    records: Records, rows: Callable[[str], list[dict[str, Any]]], changes: dict[str, Any]
) -> None:
    not_written(lambda: records.tool_call(call(**changes)))
    made = records.tool_call(call())
    not_written(lambda: records.execution(made, execution(argv=["cat", "/etc/\x00"])))
    not_written(lambda: records.execution(made, execution(post_check={"stdout": "\x00"})))
    assert (len(rows("tool_calls")), rows("executions")) == (1, [])


def test_no_database_is_no_record(tmp_path: Any, database: Database) -> None:
    params = {key: str(value) for key, value in database.params(EXECUTOR).items()}
    nowhere = Records(engine(dict(params, host=str(tmp_path), connect_timeout="2")))
    not_written(lambda: nowhere.tool_call(call()))
    wrong = Records(engine(params | {"password": "not-the-one"}))
    not_written(lambda: wrong.tool_call(call()))


def test_the_database_is_asked_for_an_answer_and_none_is_an_error(
    tmp_path: Any, database: Database, records: Records, rows: Callable[[str], list[dict[str, Any]]]
) -> None:
    records.check()
    # The sealed run's rows take no writer; the question is none.
    seal_run(database)
    records.check()
    assert rows("tool_calls") == []
    params = {key: str(value) for key, value in database.params(EXECUTOR).items()}
    nowhere = Records(engine(dict(params, host=str(tmp_path), connect_timeout="2")))
    not_written(nowhere.check)
    wrong = Records(engine(params | {"password": "not-the-one"}))
    not_written(wrong.check)


def test_an_insert_that_waits_longer_than_its_time_is_not_written(
    database: Database, rows: Callable[[str], list[dict[str, Any]]]
) -> None:
    records = as_role(database, EXECUTOR, timeout_s=1)
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with database.connect(MIGRATOR) as conn, conn.transaction():
            conn.execute("LOCK TABLE tool_calls IN ACCESS EXCLUSIVE MODE")
            held.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(10)
        started = time.monotonic()
        not_written(lambda: records.tool_call(call()))
        assert 0.9 <= time.monotonic() - started < 8
    finally:
        release.set()
        holder.join(30)
    assert rows("tool_calls") == []
    # The time is each insert's own: the next one is written.
    records.tool_call(call())
    assert len(rows("tool_calls")) == 1


# The role.


def test_the_executor_s_role_writes_its_rows_and_changes_removes_and_reads_none(
    database: Database, records: Records
) -> None:
    made = records.tool_call(call())
    records.policy_decision(made, decision())
    records.execution(made, execution())
    params = {key: str(value) for key, value in database.params(EXECUTOR).items()}
    refused = [
        "UPDATE tool_calls SET valid = false",
        "DELETE FROM tool_calls",
        "SELECT args FROM tool_calls",
        "SELECT meta FROM tool_calls",
        "UPDATE policy_decisions SET effect = 'allow'",
        "DELETE FROM policy_decisions",
        "SELECT effect FROM policy_decisions",
        "UPDATE executions SET status = 'ok'",
        "DELETE FROM executions",
        "SELECT argv FROM executions",
        "INSERT INTO approvals (tool_call_id, mode, state, requested_at)"
        " VALUES (1, 'manual', 'approved', now())",
        "SELECT * FROM approvals",
        "SELECT * FROM artifacts",
    ]
    for statement in refused:
        with engine(params).connect() as conn, pytest.raises(Exception, match="permission denied"):
            conn.execute(text(statement))


WRITERS = {EXECUTOR, "potka_orch", MIGRATOR}
"""The logins that can insert into the three tables: the executor's, whose
rows they are, the orchestrator's, which may insert into every table, and
the migrator's, which owns them."""


def test_every_login_is_one_that_writes_the_three_tables_or_one_that_writes_none(
    database: Database, records: Records, rows: Callable[[str], list[dict[str, Any]]]
) -> None:
    logins = set(database.roles.logins())
    assert logins > WRITERS and len(logins) == 9
    made = records.tool_call(call())
    for step, login in enumerate(sorted(logins - WRITERS), 2):
        other = as_role(database, login)
        not_written(partial(other.tool_call, call(step=step)))
        not_written(partial(other.policy_decision, made, decision()))
        not_written(partial(other.execution, made, execution()))
    assert (len(rows("tool_calls")), rows("policy_decisions"), rows("executions")) == (1, [], [])


@pytest.mark.parametrize("login", ["potka_orch", MIGRATOR])
def test_the_two_other_logins_that_can_insert_into_the_three_do_so_by_what_they_are(
    database: Database, rows: Callable[[str], list[dict[str, Any]]], login: str
) -> None:
    # One inserts into every table by one grant, the other owns them all; no code of
    # either writes these three.
    other = as_role(database, login)
    made = other.tool_call(call())
    other.policy_decision(made, decision())
    other.execution(made, execution())
    assert [len(rows(table)) for table in ("tool_calls", "policy_decisions", "executions")] == [
        1,
        1,
        1,
    ]


@pytest.mark.parametrize("returned", [None, "7", 7.0, True, (7,)])
def test_a_call_s_row_whose_id_did_not_come_back_as_one_is_not_recorded(
    records: Records, monkeypatch: pytest.MonkeyPatch, returned: object
) -> None:
    monkeypatch.setattr(records, "_write", lambda statement: returned)
    not_written(lambda: records.tool_call(call()))


# What a row may say of itself: refused before the database is asked.


@pytest.mark.parametrize(
    "changes",
    [
        {"step": 0},
        {"step": -1},
        {"step": 2**31},
        {"step": 1.0},
        {"step": True},
        {"step": "1"},
        {"caller": "model"},
        {"caller": ""},
        {"caller": None},
        {"run_id": None},
        {"tool": None},
        {"tool": 7},
        {"tool_version": 2},
        {"args": [("node", "web")]},
        {"args": None},
        {"meta": "{}"},
        {"valid": 1},
        {"valid": None},
        {"validation_error": "bad_value"},
        {"validation_error": ""},
        {"valid": False},
        {"valid": False, "validation_error": ""},
        {"valid": False, "validation_error": 7},
        {"valid": False, "validation_error": "bad_value"},
        {"valid": False, "validation_error": "bad_value", "args": {}},
        {"valid": False, "validation_error": "bad_value", "meta": {}},
        # A tool is named as the registry names one, or not at all.
        {"tool": "Restart Service"},
        {"tool": "restart\x00service"},
        {"tool": "restart_service\n"},
        {"tool": "a" * 64},
        # And a call that is valid is of a tool, in its version.
        {"tool": ""},
        {"tool_version": ""},
        {"tool": "", "tool_version": ""},
        # An error is a code, and the name of an argument where it is of one.
        {"valid": False, "args": {}, "meta": {}, "validation_error": "The value is bad"},
        {"valid": False, "args": {}, "meta": {}, "validation_error": "bad_value:"},
        {"valid": False, "args": {}, "meta": {}, "validation_error": "bad_value:Path"},
        {"valid": False, "args": {}, "meta": {}, "validation_error": "bad_value:path:x"},
        {"valid": False, "args": {}, "meta": {}, "validation_error": "bad_value: path"},
        {"valid": False, "args": {}, "meta": {}, "validation_error": ":path"},
        {"valid": False, "args": {}, "meta": {}, "validation_error": "bad_value\n"},
        # What is no JSON is in no row.
        {"args": {"node": {"web"}}},
        {"args": {"node": b"web"}},
        {"args": {7: "web"}},
        {"args": {"count": float("nan")}},
        {"meta": {"rationale": b"bytes"}},
        {"meta": {"action_confidence": float("inf")}},
        {"meta": {"when": datetime(2026, 11, 11, tzinfo=UTC)}},
    ],
)
def test_a_call_s_row_that_says_what_cannot_be_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"^(a call|an error|nothing of a call)") as raised:
        call(**changes)
    assert type(raised.value) is ValueError


@pytest.mark.parametrize(
    "error", ["bad_value", "unknown_tool", "not_offered", "bad_form:path", "unknown_argument:_x"]
)
def test_a_call_s_row_names_its_error_as_a_code_with_an_argument_or_without(error: str) -> None:
    assert refused_call(validation_error=error).validation_error == error


def test_a_row_is_what_it_was_made_of_and_not_what_that_became() -> None:
    args: dict[str, Any] = {"node": "web", "lines": [1, 2]}
    meta: dict[str, Any] = {"action_confidence": 7}
    row = call(args=args, meta=meta)
    args["node"] = "db"
    args["lines"].append(3)
    meta["rationale"] = "added later"
    assert (dict(row.args), dict(row.meta)) == (
        {"node": "web", "lines": [1, 2]},
        {"action_confidence": 7},
    )
    with pytest.raises(TypeError):
        row.args["node"] = "db"  # type: ignore[index]
    argv = ["systemctl", "status", "nginx.service"]
    check: dict[str, Any] = {"exit_code": 0, "stdout": "active\n", "stderr": ""}
    ran = execution(argv=argv, post_check=check)
    argv.append("--no-pager")
    check["stdout"] = "inactive\n"
    assert ran.argv == ("systemctl", "status", "nginx.service")
    assert ran.post_check is not None and ran.post_check["stdout"] == "active\n"
    with pytest.raises(TypeError):
        ran.post_check["stdout"] = "inactive\n"  # type: ignore[index]


def test_a_call_that_is_not_valid_is_recorded_without_any_argument() -> None:
    row = refused_call(validation_error="unknown_tool", tool="", tool_version="")
    assert (row.args, row.meta, row.valid) == ({}, {}, False)
    # A valid call may have no argument and no statement at all.
    assert call(args={}, meta={}).valid is True


@pytest.mark.parametrize(
    "changes",
    [
        {"effect": "permit"},
        {"effect": ""},
        {"effect": None},
        {"rule_id": ""},
        {"rule_id": None},
        {"reason": ""},
        {"reason": 7},
        {"input_hash": "1" * 63},
        {"input_hash": "1" * 65},
        {"input_hash": "A" * 64},
        {"input_hash": "1" * 64 + "\n"},
        {"input_hash": None},
        {"bundle_hash": "sha256:" + "2" * 64},
        {"bundle_hash": ""},
        {"bundle_hash": 2},
    ],
)
def test_a_decision_s_row_that_is_no_decision_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"^(an effect|a decision)"):
        decision(**changes)


@pytest.mark.parametrize("effect", ["allow", "deny", "require_approval"])
def test_a_decision_has_one_of_the_three_effects(effect: str) -> None:
    assert decision(effect=effect).effect == effect


@pytest.mark.parametrize(
    "changes",
    [
        {"node_alias": None},
        {"instance_name": 7},
        {"argv": "systemctl restart nginx.service"},
        {"argv": ["systemctl", 7]},
        {"argv": [b"systemctl"]},
        {"argv": None},
        {"exit_code": "0"},
        {"exit_code": True},
        {"exit_code": 2**31},
        {"exit_code": 0.0},
        {"status": "done"},
        {"status": "denied"},
        {"status": ""},
        {"status": None},
        {"duration_ms": -1},
        {"duration_ms": 2**63},
        {"duration_ms": 1.5},
        {"duration_ms": True},
        {"stdout_artifact": "a" * 63},
        {"stdout_artifact": ""},
        {"stderr_artifact": "A" * 64},
        {"stderr_artifact": 7},
        {"truncated": 0},
        {"truncated": None},
        {"post_check": []},
        {"post_check": "ok"},
        {"post_check": {"stdout": b"active"}},
        {"post_check": {"exit_code": float("nan")}},
        # What ended otherwise than with 0 is not ok.
        {"exit_code": 3},
        {"exit_code": -1},
        # And only a command has an exit code.
        {"argv": [], "exit_code": 0},
        {"argv": (), "exit_code": 1, "status": "error"},
    ],
)
def test_an_execution_s_row_that_says_what_cannot_be_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(
        ValueError, match=r"^(a node|a command|an exit|a status|a duration|an art|an out|a check)"
    ):
        execution(**changes)


@pytest.mark.parametrize(
    "status",
    [
        "ok",
        "error",
        "timeout",
        "target_unusable",
        "output_lost",
        "incus_unavailable",
        "artifact_unavailable",
        "telemetry_unavailable",
    ],
)
def test_an_execution_ends_in_one_of_the_statuses(status: str) -> None:
    assert execution(status=status).status == status


def test_a_row_prints_without_its_arguments_its_command_or_its_instance() -> None:
    told = repr(call(args={"path": "/etc/secret-name"}, meta={"rationale": "the-model-s-words"}))
    assert "secret-name" not in told and "the-model-s-words" not in told
    assert RUN in told and "restart_service" in told
    told = repr(execution(post_check={"stdout": "what-the-check-printed"}))
    assert "t-4f9a1c" not in told and "systemctl" not in told
    assert "what-the-check-printed" not in told and "'web'" in told
