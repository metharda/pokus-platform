"""The probes that ask inside a node: a unit, a container, PostgreSQL, Redis."""

from __future__ import annotations

from typing import Any, get_args

import pytest
from potka_incus.fake import FakeIncus
from potka_incus.inside import Ended
from potka_primitives import library, services, units
from potka_primitives.base import Requires, Verdict
from potka_primitives.context import Targets
from potka_primitives.errors import TargetFailure
from potka_primitives.services import ContainerState, PgQuery, PgReady, RedisPing
from potka_primitives.units import UnitInState
from potka_testing.outputs import output
from potka_testing.target_units import SHOW, Units
from potka_testing.targets import INSTANCES, LIMITED, Clock, inside, of_probe, run, state
from pydantic import ValidationError

MARK = "zqmarked"
UNIT = f"{MARK}.service"
STATUS = ("docker", "inspect", "--type=container", "--format={{.State.Status}}", "--")
VERSION = ("docker", "version")
READY = ("pg_isready",)
PING = ("redis-cli", "ping")
ACCOUNT = (("id", "--user", "--", "postgres"), ("id", "--group", "--", "postgres"))
QUERY = "SELECT count(*) FROM zqmarked"
PSQL = (
    "psql",
    "--no-psqlrc",
    "--quiet",
    "--set=VERBOSITY=sqlstate",
    "--output=/dev/null",
    # The session: it reads only, the server ends a statement after five seconds, and
    # neither the client nor the server's log is told more than an error's code.
    "--dbname=dbname=appdb connect_timeout=5 options='-c default_transaction_read_only=on"
    " -c statement_timeout=5000 -c client_min_messages=error -c log_min_messages=panic'",
    f"--command={QUERY}",
)


def lab() -> tuple[FakeIncus, Targets, Units]:
    fake, targets = run(programs=("systemctl", "docker", "pg_isready", "psql", "id", "redis-cli"))
    return fake, targets, Units(inside(fake, "db"))


def ran(fake: FakeIncus) -> list[tuple[str, ...]]:
    return [of_probe(asked.argv) for asked in inside(fake, "db").executions]


def kept(fake: FakeIncus, argv: tuple[str, ...], name: str) -> None:
    """Let the command ARGV end as the kept output NAME has it."""
    inside(fake, "db").on(list(argv), **vars(output(name).ended()))


def clean(verdict: Verdict) -> Verdict:
    """VERDICT, which holds nothing of a parameter and nothing of the instance."""
    assert MARK in QUERY and MARK in UNIT
    assert MARK not in repr(verdict) and INSTANCES["db"] not in repr(verdict)
    return verdict


def test_the_library_has_the_five_probes_of_a_node_s_services() -> None:
    assert sorted(library.PROBES) == [
        "container_state",
        "disk_usage_below",
        "file_unchanged",
        "http_get",
        "http_post",
        "http_redirect_chain",
        "http_roundtrip",
        "inode_usage_below",
        "integrity",
        "nginx_config_valid",
        "pg_query",
        "pg_ready",
        "redis_ping",
        "tcp_connect",
        "unit_state",
    ]
    assert UnitInState.requires == Requires((units.SYSTEMCTL,))
    assert ContainerState.requires == Requires((units.SYSTEMCTL, services.DOCKER), "docker.io")
    assert PgReady.requires == Requires((services.ID, services.PG_ISREADY), "postgresql")
    assert PgQuery.requires == Requires((services.ID, services.PSQL), "postgresql")
    assert RedisPing.requires == Requires((services.REDIS_CLI,), "redis-server")
    second = {name for name, step in library.PROBES.items() if step.version == 2}
    assert second == {"container_state", "pg_query", "pg_ready", "redis_ping"}
    assert {step.version for step in library.PROBES.values()} == {1, 2}
    # A service's client programs are its own package's; id is the operating system image's.
    packages = {one.name: one.package for one in (services.PG_ISREADY, services.PSQL)}
    assert packages == {"pg_isready": "postgresql", "psql": "postgresql"}
    assert (services.REDIS_CLI.package, services.ID.package) == ("redis-server", "coreutils")


def unit(state: str, name: str = UNIT) -> Any:
    return UnitInState.parameters({"node": "db", "unit": name, "state": state})


@pytest.mark.parametrize(
    ("said", "asked", "outcome"),
    [
        (["loaded", "active", "enabled"], "active", "passed"),
        (["loaded", "active", "enabled"], "inactive", "failed"),
        (["loaded", "inactive", "disabled"], "inactive", "passed"),
        (["loaded", "failed", "enabled"], "failed", "passed"),
        (["loaded", "failed", "enabled"], "inactive", "failed"),
        (["loaded", "activating", "enabled"], "active", "failed"),
        # A unit systemd has not loaded is in no state that can be asked for.
        (["masked", "inactive", "masked"], "inactive", "failed"),
        (["masked", "active", "masked"], "active", "failed"),
        (["not-found", "inactive", ""], "inactive", "failed"),
    ],
)
def test_a_unit_is_in_a_state_when_systemd_has_loaded_it_and_says_so(
    said: list[str], asked: str, outcome: str
) -> None:
    fake, targets, table = lab()
    table.units[UNIT] = list(said)
    held = state(fake, "db")
    verdict = clean(UnitInState().run(targets, unit(asked)))
    assert verdict == Verdict(outcome, None, {"load_state": said[0], "active_state": said[1]})  # type: ignore[arg-type]
    assert ran(fake) == [(*SHOW, UNIT)] and table.asked == [] and state(fake, "db") == held


def test_a_unit_s_probe_reads_systemd_s_own_units_too_and_guesses_nothing() -> None:
    fake, targets, table = lab()
    table.add("systemd-journald.service", file="static")
    assert (
        UnitInState().run(targets, unit("active", "systemd-journald.service")).outcome == "passed"
    )
    # The seven states are systemd's own words for ActiveState, and no other is asked for.
    assert set(get_args(units.StateParams.model_fields["state"].annotation)) == units.ACTIVE_STATES
    for wrong in (
        {"state": "running"},
        {"state": "enabled"},
        {"unit": "nginx"},
        {"unit": "a@.service"},
    ):
        with pytest.raises(ValidationError):
            UnitInState.parameters({"node": "db", "unit": UNIT, "state": "active", **wrong})
    inside(fake, "db").on([*SHOW, UNIT], 0, b"LoadState=loaded\nActiveState=up\nUnitFileState=\n")
    assert clean(UnitInState().run(targets, unit("active"))) == Verdict(
        "error", "unexpected_output"
    )
    inside(fake, "db").on([*SHOW, UNIT], 1, b"", b"Failed to connect to bus\n")
    assert clean(UnitInState().run(targets, unit("active"))) == Verdict("error", "command_failed")


def container(state_asked: str, name: str = MARK) -> Any:
    return ContainerState.parameters({"node": "db", "container": name, "state": state_asked})


def test_a_container_s_state_is_docker_s_word_or_absent() -> None:
    fake, targets, table = lab()
    table.add("docker.service")
    probe = ContainerState()
    held = state(fake, "db")
    kept(fake, (*STATUS, MARK), "docker-inspect-status-running")
    facts = {"daemon_active_state": "active", "state": "running"}
    assert clean(probe.run(targets, container("running"))) == Verdict("passed", None, facts)
    assert clean(probe.run(targets, container("exited"))) == Verdict("failed", None, facts)
    assert clean(probe.run(targets, container("absent"))).outcome == "failed"
    kept(fake, (*STATUS, MARK), "docker-inspect-status-exited")
    assert probe.run(targets, container("exited")).outcome == "passed"
    assert probe.run(targets, container("running")).outcome == "failed"
    kept(fake, (*STATUS, MARK), "docker-inspect-missing")
    gone = {"daemon_active_state": "active", "state": "absent"}
    assert clean(probe.run(targets, container("absent"))) == Verdict("passed", None, gone)
    assert probe.run(targets, container("running")) == Verdict("failed", None, gone)
    # The daemon's unit is asked first, then Docker; nothing changes, systemd is told nothing.
    assert ran(fake)[:2] == [(*SHOW, "docker.service"), (*STATUS, MARK)]
    assert state(fake, "db") == held and table.asked == []
    assert set(get_args(services.ContainerStateParams.model_fields["state"].annotation)) == {
        *services.CONTAINER_STATES,
        services.ABSENT,
    }


def test_a_container_s_state_in_another_form_is_an_error() -> None:
    fake, targets, table = lab()
    table.add("docker.service")
    probe = ContainerState()
    for said in (b"", b"running", b"Running\n", b"running\nexited\n", b"up\n", b"\xff\n"):
        inside(fake, "db").on([*STATUS, MARK], 0, said)
        assert clean(probe.run(targets, container("running"))) == Verdict(
            "error", "unexpected_output"
        )
    # The daemon answers, so what the container's question failed for is not known.
    inside(fake, "db").on([*STATUS, MARK], 1, b"", b"Error response from daemon: busy\n")
    inside(fake, "db").on(list(VERSION), 0, b"Client\nServer\n")
    assert probe.run(targets, container("running")) == Verdict("error", "command_failed")
    assert ran(fake)[-1] == VERSION
    # Any other end of the client is not asked about.
    inside(fake, "db").on([*STATUS, MARK], 125)
    assert probe.run(targets, container("running")) == Verdict("error", "command_failed")
    assert ran(fake)[-1] == (*STATUS, MARK)
    inside(fake, "db").on([*STATUS, MARK], 127, b"", b"not found\n")
    assert probe.run(targets, container("running")) == Verdict("error", "tool_missing")
    for name in ("", "-rm", "a b", "{{.Id}}"):
        with pytest.raises(ValidationError):
            container("running", name)
    with pytest.raises(ValidationError):
        container("stopped")


@pytest.mark.parametrize("words", [None, b"", b"words Docker has not had yet\n"])
def test_a_daemon_that_is_not_reached_while_its_unit_runs_fails_the_probe(
    words: bytes | None,
) -> None:
    clock = Clock()
    fake, targets = run(clock=clock)
    within = inside(fake, "db")
    Units(within).add("docker.service")
    if words is None:
        kept(fake, (*STATUS, MARK), "docker-inspect-unreached")
    else:
        within.on([*STATUS, MARK], 1, b"", words)
    probe = ContainerState()
    within.on(list(VERSION), 1, b"Client\n", b"Cannot connect\n")
    unreached: dict[str, int | str] = {"daemon_active_state": "active", "unreached": 1}
    for asked in ("running", "exited", "absent"):
        assert clean(probe.run(targets, container(asked))) == Verdict("failed", None, unreached)
    assert ran(fake)[-2:] == [(*STATUS, MARK), VERSION]
    # How the second question ends says nothing when it is no answer of the client's.
    for status, reason in ((2, "command_failed"), (137, "command_failed"), (127, "tool_missing")):
        within.on(list(VERSION), status)
        assert probe.run(targets, container("running")) == Verdict("error", reason)

    def hangs(_: Any, asked: Any) -> Ended | None:
        if asked.argv != (*LIMITED, *VERSION):
            return None
        clock.now += 10
        return Ended(124)

    within.answer(hangs)
    assert probe.run(targets, container("absent")) == Verdict("failed", None, {"timed_out": 1})


@pytest.mark.parametrize("daemon", ["inactive", "failed", "deactivating", None])
def test_a_stopped_daemon_is_not_asked_and_so_not_started(daemon: str | None) -> None:
    fake, targets, table = lab()
    table.add("docker.socket")
    if daemon is not None:
        table.add("docker.service", active=daemon)
    probe = ContainerState()
    # No container runs then, and no other state can be shown without asking.
    stopped = {"daemon_active_state": daemon or "inactive"}
    for asked in ("running", "exited", "absent", "dead"):
        assert clean(probe.run(targets, container(asked))) == Verdict("failed", None, stopped)
    assert set(ran(fake)) == {(*SHOW, "docker.service")} and table.asked == []


def test_postgresql_is_ready_when_it_accepts_connections() -> None:
    fake, targets, _ = lab()
    accounted(fake)
    probe = PgReady()
    ready = PgReady.parameters({"node": "db"})
    not_ready = PgReady.parameters({"node": "db", "ready": False})
    held = state(fake, "db")
    assert ready.ready is True
    for name, status, accepts in (
        ("pg-isready-accepting", 0, True),
        ("pg-isready-rejecting", 1, False),
        ("pg-isready-no-response", 2, False),
    ):
        kept(fake, READY, name)
        said = {"status": status}
        assert probe.run(targets, ready) == Verdict("passed" if accepts else "failed", None, said)
        assert probe.run(targets, not_ready) == Verdict(
            "failed" if accepts else "passed", None, said
        )
    assert set(ran(fake)) == {*ACCOUNT, READY} and state(fake, "db") == held
    # No attempt was made: nothing is known of the server.
    inside(fake, "db").on(list(READY), 3, b"/var/run/postgresql:5432 - no attempt\n")
    for asked in (ready, not_ready):
        assert probe.run(targets, asked) == Verdict("error", "command_failed")
    inside(fake, "db").on(list(READY), 127)
    assert probe.run(targets, ready) == Verdict("error", "tool_missing")
    # The server is asked as its own user, never as root, whatever it answers: a role it
    # does not know would have it write the attempt in its log at every poll.
    calls = [one for one in inside(fake, "db").executions if of_probe(one.argv) == READY]
    assert len(calls) == 9
    assert {(one.user, one.group, one.cwd) for one in calls} == {(110, 115, "/")}
    for wrong in ({"ready": "yes"}, {"ready": 1}, {"port": 5433}):
        with pytest.raises(ValidationError):
            PgReady.parameters({"node": "db", **wrong})


def test_without_postgresql_s_user_the_server_is_not_asked() -> None:
    fake, targets, _ = lab()
    within = inside(fake, "db")
    kept(fake, READY, "pg-isready-accepting")
    within.on(list(PSQL), 0)
    asked: list[tuple[Any, Any]] = [
        (PgReady(), PgReady.parameters({"node": "db"})),
        (PgReady(), PgReady.parameters({"node": "db", "ready": False})),
        (PgQuery(), query()),
    ]
    gone = Verdict("failed", None, {"no_user": 1})
    for probe, params in asked:
        # The user is gone: the target's own state, whatever is expected.
        kept(fake, ACCOUNT[0], "id-no-such-user")
        assert probe.run(targets, params) == gone
        # The user's number alone is not enough: the group's is asked for and must be given.
        kept(fake, ACCOUNT[0], "id-number")
        kept(fake, ACCOUNT[1], "id-no-such-user")
        assert probe.run(targets, params) == gone
        within.on(list(ACCOUNT[1]), 0, b"postgres\n")
        assert probe.run(targets, params) == Verdict("error", "unexpected_output")
        # Every other failure of id says nothing of the user.
        for status, said in (
            (1, b"id: extra operand\n"),
            (1, b""),
            (2, b"id: 'postgres': no such user\n"),
            (137, b""),
        ):
            within.on(list(ACCOUNT[0]), status, b"", said)
            assert probe.run(targets, params) == Verdict("error", "command_failed")
        within.on(list(ACCOUNT[0]), 127)
        assert probe.run(targets, params) == Verdict("error", "tool_missing")
    assert not {READY, PSQL} & set(ran(fake))


def query(text: str = QUERY, database: str = "appdb") -> Any:
    return PgQuery.parameters({"node": "db", "database": database, "query": text})


def accounted(fake: FakeIncus) -> None:
    """Let the node have PostgreSQL's user, whose number is not its group's."""
    kept(fake, ACCOUNT[0], "id-number")
    kept(fake, ACCOUNT[1], "id-number-group")


def test_a_reading_statement_runs_as_postgresql_s_own_user_in_a_read_only_session() -> None:
    fake, targets, _ = lab()
    within = inside(fake, "db")
    accounted(fake)
    within.on(list(PSQL), 0)
    held = state(fake, "db")
    assert clean(PgQuery().run(targets, query())) == Verdict("passed", None, {"status": 0})
    assert ran(fake) == [*ACCOUNT, PSQL] and state(fake, "db") == held
    asked = within.executions[-1]
    # The numbers id gave, each in its place, and a directory that user may stand in.
    assert (asked.user, asked.group, asked.cwd) == (110, 115, "/")
    assert [(one.user, one.group) for one in within.executions[:2]] == [(0, 0), (0, 0)]


def test_a_statement_that_fails_or_finds_no_server_is_a_failed_probe() -> None:
    fake, targets, _ = lab()
    within = inside(fake, "db")
    accounted(fake)
    for name, status in (("psql-no-connection", 2), ("psql-statement-failed", 1)):
        kept(fake, PSQL, name)
        assert clean(PgQuery().run(targets, query())) == Verdict("failed", None, {"status": status})
    # A statement the server ended for its time is refused like any other: not so now.
    refused = output("psql-statement-failed").content
    assert refused == b"ERROR:  42P01\n"
    within.on(list(PSQL), 1, b"", refused.replace(b"42P01", b"57014"))
    assert PgQuery().run(targets, query()) == Verdict("failed", None, {"status": 1})


def test_a_statement_that_is_wrong_in_every_target_is_no_answer() -> None:
    fake, targets, _ = lab()
    within = inside(fake, "db")
    accounted(fake)
    wrong = Verdict("error", "command_failed")
    # Its syntax, and a write in a session that reads only: the statement's own defects.
    kept(fake, PSQL, "psql-statement-syntax")
    assert clean(PgQuery().run(targets, query())) == wrong
    syntax = output("psql-statement-syntax").content
    assert syntax == b"ERROR:  42601\n"
    within.on(list(PSQL), 1, b"", syntax.replace(b"42601", b"25006"))
    assert PgQuery().run(targets, query()) == wrong
    # psql's own failure is none of the server's, and only an error's code alone is read:
    # a message, a second line or another severity is no answer of the server's.
    for said in (
        b"psql: error: out of memory\n",
        b"",
        b'ERROR:  relation "zqmarked" does not exist\n',
        b"ERROR:  42P01",
        b"ERROR: 42P01\n",
        b"NOTICE:  00000\nERROR:  42P01\n",
        b"FATAL:  57P01\n",
    ):
        within.on(list(PSQL), 1, b"", said)
        assert clean(PgQuery().run(targets, query())) == wrong
    # With one command psql has no status of a script's failed statement.
    within.on(list(PSQL), 3, b"", refused := b"ERROR:  42P01\n")
    assert PgQuery().run(targets, query()) == Verdict("error", "command_failed")
    assert refused == output("psql-statement-failed").content
    within.on(list(PSQL), 126)
    assert PgQuery().run(targets, query()) == Verdict("error", "tool_missing")


def test_without_the_numbers_of_postgresql_s_user_no_statement_is_sent() -> None:
    fake, targets, _ = lab()
    within = inside(fake, "db")
    for said in (b"", b"110", b"postgres\n", b"110\n33\n", b"-1\n", b"\xff\n"):
        within.on(list(ACCOUNT[0]), 0, said)
        assert PgQuery().run(targets, query()) == Verdict("error", "unexpected_output")
    kept(fake, ACCOUNT[0], "id-number")
    within.on(list(ACCOUNT[1]), 0, b"none\n")
    assert PgQuery().run(targets, query()) == Verdict("error", "unexpected_output")
    assert PSQL not in ran(fake)


@pytest.mark.parametrize(
    "wrong",
    [
        {"query": "SELECT 1; DROP TABLE ledger"},
        {"query": "SELECT 1;"},
        {"query": "DELETE FROM ledger"},
        {"query": "WITH x AS (DELETE FROM ledger RETURNING 1) SELECT 1"},
        {"query": "\\! id"},
        {"query": "SELECT\n1"},
        {"query": "SELECT"},
        {"query": "SELECTED 1"},
        {"query": " SELECT 1"},
        {"query": "SELECT 'é'"},
        {"query": "SELECT " + "1" * 1000},
        {"query": 1},
        {"database": "appdb options=x"},
        {"database": "AppDb"},
        {"database": ""},
        {"database": "a" * 64},
        {"expect": "1"},
    ],
)
def test_a_query_is_one_reading_statement_on_a_named_database(wrong: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as refused:
        PgQuery.parameters({"node": "db", "database": "appdb", "query": "SELECT 1", **wrong})
    assert "ledger" not in str(refused.value)
    for fits in ("SELECT 1", "select count(*) from ledger where id > 0", "SELECT\tnow()"):
        assert query(fits).query == fits
    assert query(database="_a1").database == "_a1"


def test_redis_answers_a_ping_or_does_not() -> None:
    fake, targets, _ = lab()
    within = inside(fake, "db")
    probe, params = RedisPing(), RedisPing.parameters({"node": "db"})
    held = state(fake, "db")
    kept(fake, PING, "redis-cli-pong")
    assert probe.run(targets, params) == Verdict("passed", None, {"status": 0})
    kept(fake, PING, "redis-cli-refused")
    assert probe.run(targets, params) == Verdict("failed", None, {"status": 1})
    # It is reached and serves nobody: whatever it answers but the one word.
    for name in ("redis-cli-noauth", "redis-cli-loading", "redis-cli-misconf"):
        kept(fake, PING, name)
        assert probe.run(targets, params) == Verdict("failed", None, {"status": 0})
    for status in (0, 1):
        for said in (b"ERR max number of clients reached\n", b"pong\n", b"PONG\nPONG\n", b"?"):
            within.on(list(PING), status, said)
            assert probe.run(targets, params) == Verdict("failed", None, {"status": status})
    # It took the connection and ended it without an answer.
    kept(fake, PING, "redis-cli-closed")
    assert probe.run(targets, params) == Verdict("failed", None, {"status": 1})
    assert set(ran(fake)) == {PING} and state(fake, "db") == held
    # Without a word nothing is known: the output may be lost. And a failure of redis-cli's
    # own, or its end by something else, is no answer.
    for ended, reason in (
        (Ended(0), "unexpected_output"),
        (Ended(0, b"", b"Error: Server closed the connection\n"), "unexpected_output"),
        (Ended(1), "command_failed"),
        (Ended(1, b"", b"Unrecognized option or bad number of args\n"), "command_failed"),
        (Ended(2, b"?\n"), "command_failed"),
        (Ended(137, b"PONG\n"), "command_failed"),
        (Ended(127, b"?\n"), "tool_missing"),
    ):
        within.on(list(PING), **vars(ended))
        assert probe.run(targets, params) == Verdict("error", reason)
    with pytest.raises(ValidationError):
        RedisPing.parameters({"node": "db", "unit": "redis-server.service"})


@pytest.mark.parametrize(
    ("silent", "status", "seconds", "name", "params"),
    [
        (silent, status, seconds, name, params)
        for silent, name, params in (
            (PING, "redis_ping", {}),
            (READY, "pg_ready", {}),
            (READY, "pg_ready", {"ready": False}),
            (PSQL, "pg_query", {"database": "appdb", "query": QUERY}),
            ((*STATUS, MARK), "container_state", {"container": MARK, "state": "running"}),
            ((*STATUS, MARK), "container_state", {"container": MARK, "state": "absent"}),
        )
        for status, seconds in ((124, 10), (137, 12))
    ],
)
def test_a_service_that_does_not_answer_in_time_fails_the_probe(
    silent: tuple[str, ...], status: int, seconds: int, name: str, params: dict[str, Any]
) -> None:
    clock = Clock()
    fake, targets = run(clock=clock)
    within = inside(fake, "db")
    Units(within).add("docker.service")
    accounted(fake)

    def hangs(_: Any, asked: Any) -> Ended | None:
        if asked.argv != (*LIMITED, *silent):
            return None
        clock.now += seconds
        return Ended(status, b"half an ans")

    within.answer(hangs)
    probe = library.probe(name)
    verdict = clean(probe.run(targets, probe.parameters({"node": "db", **params})))
    assert verdict == Verdict("failed", None, {"timed_out": 1})
    assert ran(fake)[-1] == silent


def test_a_service_s_client_that_something_else_killed_gives_no_answer() -> None:
    fake, targets, table = lab()
    table.add("docker.service")
    accounted(fake)
    within = inside(fake, "db")
    probes: list[tuple[Any, Any, tuple[str, ...]]] = [
        (ContainerState(), container("running"), (*STATUS, MARK)),
        (PgReady(), PgReady.parameters({"node": "db"}), READY),
        (PgQuery(), query(), PSQL),
        (RedisPing(), RedisPing.parameters({"node": "db"}), PING),
    ]
    for probe, params, client in probes:
        within.on(list(client), 137, b"half an ans")
        assert probe.run(targets, params) == Verdict("error", "command_failed")
        assert ran(fake)[-1] == client


def test_a_question_that_is_not_the_service_s_and_does_not_end_is_no_answer() -> None:
    clock = Clock()
    fake, targets = run(clock=clock)

    def hangs(_: Any, asked: Any) -> Ended:
        clock.now += 10
        return Ended(124)

    inside(fake, "db").answer(hangs)
    probes: list[tuple[Any, Any]] = [
        (UnitInState(), unit("active")),
        (ContainerState(), container("running")),
        (PgReady(), PgReady.parameters({"node": "db"})),
        (PgQuery(), query()),
    ]
    for probe, params in probes:
        assert probe.run(targets, params) == Verdict("error", "timed_out")
    assert {argv[0] for argv in ran(fake)} == {"systemctl", "id"}


def test_a_failure_of_incus_under_a_probe_is_no_verdict() -> None:
    fake, targets, table = lab()
    table.add(UNIT)
    exec_path = f"/1.0/instances/{INSTANCES['db']}/exec"
    probes: list[tuple[Any, Any]] = [
        (UnitInState(), unit("active")),
        (ContainerState(), container("running")),
        (PgReady(), PgReady.parameters({"node": "db"})),
        (PgQuery(), query()),
        (RedisPing(), RedisPing.parameters({"node": "db"})),
    ]
    for probe, params in probes:
        with fake.refusing("POST", exec_path, 500, MARK), pytest.raises(TargetFailure) as failed:
            probe.run(targets, params)
        assert (str(failed.value), failed.value.alias) == ("incus_error", "db")
        assert MARK not in f"{failed.value!r} {vars(failed.value)}"


def test_what_a_probe_says_of_itself_is_one_sentence() -> None:
    said = [
        UnitInState().describe(unit("active")),
        ContainerState().describe(container("running")),
        PgReady().describe(PgReady.parameters({"node": "db"})),
        PgReady().describe(PgReady.parameters({"node": "db", "ready": False})),
        PgQuery().describe(query()),
        RedisPing().describe(RedisPing.parameters({"node": "db"})),
    ]
    for sentence in said:
        assert sentence.endswith(".") and sentence.count(". ") == 0 and " db " in sentence
    assert "does not accept" in said[3] and "accepts" in said[2]
    # The statement itself is the scenario's and is in no description.
    assert MARK not in said[4] and "appdb" in said[4]
