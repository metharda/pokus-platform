"""Every fault and probe of the library, once each: what holds of all of them alike."""

from __future__ import annotations

import copy
import posixpath
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from potka_core.catalog import lint
from potka_core.images import load_table
from potka_incus import client as incus
from potka_incus.fake import FakeIncus
from potka_incus.inside import Ended, Execution, Inside
from potka_primitives import context, files, library, network, trees
from potka_primitives.base import BASE_IMAGE, Primitive
from potka_primitives.context import Targets
from potka_primitives.errors import FaultFailed, SetupRefused, TargetFailure
from potka_primitives.values import below
from potka_testing import outputs
from potka_testing.target_disk import Disk
from potka_testing.target_trees import Trees
from potka_testing.target_units import Files, Units
from potka_testing.targets import INSTANCES, asking, inside, of_probe, run, state
from potka_testing.tool_views import LIBRARY

MARK = "zqmarked"
SITE = "server {\n    listen 80;\n    location / { proxy_pass http://127.0.0.1:8000; }\n}\n"
HBA = "/etc/postgresql/16/main/pg_hba.conf"
PG = "postgresql@16-main.service"
# The names the lint knows and the library has not: each needs what no image has yet.
NOT_BUILT = {
    "app.bad_config",
    "dns.break_resolver",
    "dns.wrong_record",
    "docker.crashloop",
    "net.block_port",
    "pg.exhaust_connections",
    "proc.cpu_hog",
    "proc.fd_exhaust",
    "proc.mem_hog",
    "redis.maxmemory_oom",
}
# For every fault: its parameters without the node, on a node prepared by `prepared`.
FAULTS: dict[str, dict[str, Any]] = {
    "disk.fill": {"path": f"/srv/{MARK}.part", "percent": 60},
    "disk.inode_exhaust": {"path": f"/srv/{MARK}", "prefix": "spool", "percent": 1},
    "pg.fill_disk": {"path": f"/var/lib/postgresql/{MARK}.part", "percent": 60},
    "file.write": {"path": f"/etc/{MARK}.conf", "content": "a = 1\n", "mode": "640", "uid": 33},
    "file.mutate": {
        "path": "/etc/app.conf",
        "edits": [{"edit": "set_key", "key": "workers", "value": "64"}],
    },
    "permissions.break": {"path": "/etc/app.conf", "mode": "600", "uid": 33},
    "systemd.action": {"unit": "nginx.service", "action": "stop"},
    "systemd.break_unit": {"unit": "nginx.service", "exec_start": f"/opt/{MARK}/served --x"},
    "nginx.corrupt_conf": {"path": "/etc/nginx/site.conf", "defect": "unclosed_block"},
    "nginx.set_upstream": {"path": "/etc/nginx/site.conf", "upstream": "127.0.0.1:8099"},
    "net.netem": {"delay_ms": 200, "loss_percent": 5},
    "docker.kill_container": {"container": "web"},
    "docker.stop_daemon": {},
    "pg.stop": {"unit": PG},
    "pg.break_hba": {"path": HBA, "unit": PG, "defect": "reject"},
    "redis.stop": {"unit": "redis-server.service"},
}
# For every probe: its parameters without the node, on the same node, where it passes.
PROBES: dict[str, dict[str, Any]] = {
    "container_state": {"container": "web", "state": "running"},
    "disk_usage_below": {"percent": 90},
    "file_unchanged": {"path": "/etc/app.conf"},
    "http_get": {"endpoint": "site", "status": 200, "body_matches": MARK},
    "http_post": {"endpoint": "items", "body": "{}", "status": 201},
    "http_redirect_chain": {"endpoint": "site", "status": 200},
    "http_roundtrip": {"send": "items", "read": "items", "field": "name"},
    "inode_usage_below": {"path": "/srv", "percent": 90},
    "integrity": {"paths": ["/etc/nginx", "/etc/app.conf"]},
    "nginx_config_valid": {},
    "pg_query": {"database": "appdb", "query": "SELECT 1"},
    "pg_ready": {},
    "redis_ping": {},
    "tcp_connect": {"endpoint": "raw"},
    "unit_state": {"unit": "nginx.service", "state": "active"},
}
# Another expectation of each probe that has one.
OTHERWISE: dict[str, dict[str, Any]] = {
    "container_state": {"state": "exited"},
    "disk_usage_below": {"percent": 1, "below": False},
    "http_get": {"status": None, "body_matches": None, "error": "broken"},
    "http_post": {"status": 500},
    "http_redirect_chain": {"status": None, "cycle": True, "first": "/new"},
    "inode_usage_below": {"percent": 1, "below": False},
    "nginx_config_valid": {"valid": False},
    "pg_ready": {"ready": False},
    "tcp_connect": {"open": False},
    "unit_state": {"state": "failed"},
}
PROGRAMS = (
    "chmod",
    "chown",
    "docker",
    "fallocate",
    "find",
    "findmnt",
    "id",
    "mkdir",
    "nginx",
    "pg_isready",
    "psql",
    "realpath",
    "redis-cli",
    "stat",
    "systemctl",
    "tc",
    "touch",
)
# What the probes run on the run's probe client.
CLIENTS = ("curl", "grep", "nc")
# What the probes of a node's services run, each ending as its kept output has it.
ASKED: dict[tuple[str, ...], str] = {
    ("docker", "inspect", "--type=container", "--format={{.State.Status}}", "--", "web"): (
        "docker-inspect-status-running"
    ),
    ("pg_isready",): "pg-isready-accepting",
    ("id", "--user", "--", "postgres"): "id-number",
    ("id", "--group", "--", "postgres"): "id-number-group",
    ("redis-cli", "ping"): "redis-cli-pong",
    ("nginx", "-t"): "nginx-test-valid",
}
STATEMENT = (
    "psql",
    "--no-psqlrc",
    "--quiet",
    "--set=VERBOSITY=sqlstate",
    "--output=/dev/null",
    "--dbname=dbname=appdb connect_timeout=5 options='-c default_transaction_read_only=on"
    " -c statement_timeout=5000 -c client_min_messages=error -c log_min_messages=panic'",
    "--command=SELECT 1",
)


DECLARED = ("/etc", "/srv", "/var/lib/postgresql")


def answered(inside: Inside, asked: Execution) -> Ended:
    """How a client program ends that finds everything as it should be."""
    if asked.argv[3] != "curl":
        return Ended()
    if "--data-raw" in asked.argv:
        # What was sent last is what is read next.
        inside.write("/tmp/sent", asked.argv[asked.argv.index("--data-raw") + 1].encode())  # noqa: S108
        return Ended(0, b"", b"201 0.001000 0 ")
    sent = inside.nodes.get("/tmp/sent")  # noqa: S108
    return Ended(0, sent.content if sent else b"", b"200 0.001000 0 ")


def prepared(writable: tuple[str, ...] = DECLARED) -> tuple[FakeIncus, Targets, Units]:
    """A node on which every fault of the library can be made once, and its units.

    WRITABLE is what a fault may write on it.
    """
    fake, targets = run(programs=PROGRAMS, writable={"web": writable}, asked_from=CLIENTS)
    asking(fake).mkdir("/tmp")  # noqa: S108
    asking(fake).answer(answered)
    within = inside(fake, "web")
    Files(within)
    Disk(within, inodes=1_000_000, taken=1000)
    Trees(within)
    table = Units(within)
    for unit in ("nginx.service", PG, "redis-server.service", "docker.socket", "docker.service"):
        table.add(unit)
    for directory in ("/etc/nginx", "/etc/systemd/system", "/etc/postgresql/16/main"):
        within.mkdir(directory)
    within.mkdir("/var/lib/postgresql")
    within.write("/etc/app.conf", b"workers = 2\n", mode=0o640)
    within.write("/etc/nginx/site.conf", SITE.encode())
    within.write(HBA, b"local all all peer\nhost all all 127.0.0.1/32 trust\n")
    within.on(
        ["tc", "qdisc", "show", "dev", "eth0"], **vars(outputs.output("tc-qdisc-noqueue").ended())
    )
    added = ["tc", "qdisc", "add", "dev", "eth0", "root", "netem", "delay", "200ms", "loss", "5%"]
    within.on(added, 0)
    inspect = ["docker", "inspect", "--type=container", "--format={{.State.Running}}", "--", "web"]
    within.on(inspect, **vars(outputs.output("docker-inspect-running").ended()))
    within.on(["docker", "kill", "--", "web"], 0, b"web\n")
    for argv, name in ASKED.items():
        within.on(list(argv), **vars(outputs.output(name).ended()))
    within.on(list(STATEMENT), 0)
    # What the probes compare is captured on the node as it is now.
    paths = ("/etc/nginx", "/etc/app.conf")
    targets = targets.with_baseline(trees.capture(targets, {"web": paths}))
    within.executions.clear()
    return fake, targets, table


def made(name: str) -> tuple[FakeIncus, Primitive[Any], Any, Callable[[], Any]]:
    fake, targets, _ = prepared()
    primitive = library.primitive(name)
    params = primitive.parameters({"node": "web", **FAULTS[name]})

    def applied() -> Any:
        primitive.check(targets, params)
        primitive.ready(targets, params)
        return primitive.apply(targets, params)

    return fake, primitive, params, applied


def test_the_library_and_the_lint_s_lists_agree() -> None:
    assert set(FAULTS) == set(library.PRIMITIVES) and len(FAULTS) == 16
    assert set(PROBES) == set(library.PROBES) and len(PROBES) == 15
    assert set(lint.PRIMITIVES) - set(library.PRIMITIVES) == NOT_BUILT
    assert set(library.PRIMITIVES) <= lint.PRIMITIVES
    assert NOT_BUILT == lint.LOAD_PRIMITIVES | set(lint.TOOLS) | lint.UNSUPPORTED
    assert set(library.PROBES) <= lint.PROBES


@pytest.mark.parametrize("name", sorted(FAULTS))
def test_check_and_ready_write_nothing_and_apply_stays_within_what_it_declares(name: str) -> None:
    fake, targets, table = prepared()
    within = inside(fake, "web")
    primitive = library.primitive(name)
    params = primitive.parameters({"node": "web", **FAULTS[name]})
    held, units = state(fake, "web"), copy.deepcopy(table.units)
    primitive.check(targets, params)
    primitive.ready(targets, params)
    assert state(fake, "web") == held and (table.units, table.asked) == (units, [])
    facts = primitive.apply(targets, params)
    after, _ = state(fake, "web")
    declared = primitive.side_effects(params)
    # Every unit whose state it changed, and every unit it asked systemd about, is declared.
    acted = {unit for unit in units if table.units[unit] != units[unit]}
    acted |= {unit for asked in table.asked for unit in asked[1:]}
    assert acted <= set(declared.units), sorted(acted)
    assert set(declared.units) <= set(units)
    changed = {path for path in set(held[0]) | set(after) if held[0].get(path) != after.get(path)}
    assert all(
        any(path == file or path.startswith(file + "/") for file in declared.files)
        for path in changed
    ), sorted(changed)
    # Every program it ran is one it names, and each fact is a number or a word of its own.
    ran = {asked.argv[0] for asked in within.executions}
    assert ran <= {program.name for program in primitive.requires.programs}, sorted(ran)
    assert all(type(value) is int or value in primitive.words for value in facts.values())
    assert set(facts) <= primitive.reports


# What the client can raise, of each kind but the one that answers what a path is.
CLIENT_ERRORS: tuple[Exception, ...] = (
    incus.NotFound(f"{INSTANCES['web']}: {MARK}", 404),
    incus.Forbidden(f"{INSTANCES['web']}: {MARK}", 403),
    incus.Unreachable(f"{INSTANCES['web']}: {MARK}"),
    incus.OperationTimeout(f"{INSTANCES['web']}: {MARK}", {}),
    incus.OperationFailed(f"{INSTANCES['web']}: {MARK}", {}),
    incus.OutputLost(f"{INSTANCES['web']}: {MARK}", 500, 0),
    incus.IncusError(f"{INSTANCES['web']}: {MARK}", 500),
    ValueError(f"{INSTANCES['web']}: {MARK}"),
)
CLIENT_CALLS = (
    "instance",
    "state",
    "exec",
    "exec_capped",
    "read_file",
    "write_file",
    "delete_file",
    "list_directory",
)


@pytest.mark.parametrize("name", sorted(PROBES))
def test_a_probe_changes_nothing_and_runs_only_the_programs_it_names(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The one value a probe makes anew is made from the time.
    monkeypatch.setattr(network, "time_ns", lambda: 1)
    fake, targets, table = prepared()
    # While the agent works a probe may have to ask more before it asks.
    targets = targets.at("resolution.0", agent_works=True)
    within = inside(fake, "web")
    probe = library.probe(name)
    params = probe.parameters({"node": "web", **PROBES[name]})
    held, units = state(fake, "web"), copy.deepcopy(table.units)
    verdict = probe.run(targets, params)
    assert (verdict.outcome, verdict.reason) == ("passed", None), name
    assert state(fake, "web") == held and (table.units, table.asked) == (units, [])
    ran = {of_probe(asked.argv)[0] for asked in within.executions}
    assert ran == {program.name for program in probe.requires.programs}, sorted(ran)
    # On the probe client it runs each program it names there, always with a limit.
    beside = asking(fake)
    assert {asked.argv[0] for asked in beside.executions} <= {"timeout"}
    clients = {program.name for program in probe.requires.from_client}
    assert {asked.argv[3] for asked in beside.executions} == clients
    assert set(verdict.facts) <= probe.reports
    assert all(type(value) is int or value in probe.words for value in verdict.facts.values())
    # No command names the library, the lab or a step, where a target's processes show.
    steps = (*library.PRIMITIVES, *library.PROBES)
    words = [b"pokus", b"pinka", b"potka", *(one.encode() for one in steps)]
    for one in (*within.executions, *beside.executions):
        line = " ".join(one.argv).encode().lower()
        assert not [word for word in words if word in line], one.argv
    # The same again gives the same commands and the same verdict.
    asked, before = list(within.executions), list(beside.executions)
    assert probe.run(targets, params) == verdict
    assert within.executions[len(asked) :] == asked
    assert beside.executions[len(before) :] == before


@pytest.mark.parametrize("name", sorted(PROBES))
def test_a_probe_s_longest_time_is_that_of_all_its_commands(name: str) -> None:
    fake, targets, _ = prepared()
    probe = library.probe(name)
    params = probe.parameters({"node": "web", **PROBES[name]})
    assert probe.run(targets.at("m", agent_works=True), params).outcome == "passed"
    # Each command is ended at its limit, and killed when it goes on for two seconds.
    ran = [one.argv for one in (*inside(fake, "web").executions, *asking(fake).executions)]
    took = sum(int(argv[2].removesuffix("s")) + 2 for argv in ran)
    # Docker may have to be asked once more, and a redirect followed five times.
    more = {"container_state": 12, "http_redirect_chain": 5 * 7}
    # The trees of `integrity` have a minute, and then the two commands of one listing.
    assert probe.longest(params) == (84 if name == "integrity" else took + more.get(name, 0))
    # That a node runs nothing is seen where something is run in it: 22 seconds for each of
    # four commands that Incus waits for, of which 12 are the first one's own.
    asks_node = bool(inside(fake, "web").executions)
    assert probe.until_lost() == (4 * 22 - 12 if asks_node else 0)


def test_what_is_expected_changes_nothing_that_reaches_a_node() -> None:
    assert set(OTHERWISE) == {name for name, probe in library.PROBES.items() if probe.expects}
    for name, other in OTHERWISE.items():
        probe = library.probe(name)
        assert set(other) == probe.expects - {"body_equals", "body_contains"}, name
        reached = []
        for more in ({}, other):
            fake, targets, _ = prepared()
            given = {"node": "web", **PROBES[name], **more}
            given = {key: value for key, value in given.items() if value is not None}
            assert probe.run(targets, probe.parameters(given)).outcome != "error"
            sent = [one for one in asking(fake).executions if "grep" not in one.argv]
            reached.append((inside(fake, "web").executions, sent))
        assert reached[0] == reached[1], name
        assert any(reached[0]) == probe.asks_target, name


@pytest.mark.parametrize("name", sorted(PROBES))
def test_every_error_of_the_client_under_a_probe_is_the_library_s(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = library.probe(name)
    params = probe.parameters({"node": "web", **PROBES[name]})
    for error in CLIENT_ERRORS:
        fake, targets, table = prepared()
        asked: list[str] = []
        with monkeypatch.context() as patched:
            for method in CLIENT_CALLS:
                patched.setattr(incus.Incus, method, refusing(error, asked))
            with pytest.raises(TargetFailure) as failed:
                probe.run(targets, params)
        failure = failed.value
        where = "probe-client" if probe.requires.from_client else "web"
        assert asked and (str(failure), failure.alias) == (context._failure(error), where)
        assert failure.__cause__ is None and failure.__context__ is None
        text = f"{failure!r} {vars(failure)}"
        assert MARK not in text and INSTANCES["web"] not in text
        assert (table.asked, inside(fake, "web").executions) == ([], [])


def refusing(error: Exception, asked: list[str]) -> Callable[..., Any]:
    """A call of the client that notes that it was made and ends in ERROR."""

    def refuse(*_: Any, **__: Any) -> Any:
        asked.append("asked")
        raise error

    return refuse


@pytest.mark.parametrize("name", sorted(FAULTS))
def test_every_error_of_the_client_under_every_call_of_a_fault_is_the_library_s(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    primitive = library.primitive(name)
    params = primitive.parameters({"node": "web", **FAULTS[name]})
    failed = 0
    for error in CLIENT_ERRORS:
        for call in ("check", "ready", "apply"):
            fake, targets, table = prepared()
            asked: list[str] = []
            with monkeypatch.context() as patched:
                for method in CLIENT_CALLS:
                    patched.setattr(incus.Incus, method, refusing(error, asked))
                try:
                    getattr(primitive, call)(targets, params)
                except TargetFailure as failure:
                    failed += 1
                    assert asked and str(failure) == context._failure(error), (call, error)
                    assert failure.alias == "web"
                    assert failure.__cause__ is None and failure.__context__ is None
                    text = f"{failure!r} {vars(failure)}"
                    assert MARK not in text and INSTANCES["web"] not in text
                else:
                    # Nothing was asked of the client, so nothing of it could be lost.
                    assert not asked, (call, error)
            assert (table.asked, inside(fake, "web").executions) == ([], [])
    # Every fault asks the client for something when it is made ready and when it is applied.
    assert failed >= 2 * len(CLIENT_ERRORS)
    assert set(CLIENT_CALLS) == {
        name
        for name in vars(incus.Incus)
        if f"_client.{name}(" in Path(context.__file__).read_text(encoding="utf-8")
    }


@pytest.mark.parametrize("name", sorted(FAULTS))
def test_the_same_parameters_give_the_same_commands_and_files(name: str) -> None:
    def once() -> tuple[list[Any], Any, Any]:
        fake, _, _, applied = made(name)
        facts = applied()
        return inside(fake, "web").executions, state(fake, "web"), facts

    assert once() == once()


@pytest.mark.parametrize("name", sorted(FAULTS))
def test_nothing_a_fault_leaves_in_a_target_names_the_library_or_the_lab(name: str) -> None:
    fake, _, _, applied = made(name)
    before, _ = state(fake, "web")
    applied()
    after, _ = state(fake, "web")
    words = [b"pokus", b"pinka", b"potka", *(one.encode() for one in library.PRIMITIVES)]
    for path, node in after.items():
        if before.get(path) == node:
            continue
        content = node[1]
        assert isinstance(content, bytes)
        text = path.encode() + b"\n" + content
        assert not [word for word in words if word in text.lower()], path
    # The commands it ran name them no more than what it wrote.
    for asked in inside(fake, "web").executions:
        line = " ".join(asked.argv).encode().lower()
        assert not [word for word in words if word in line], asked.argv


def test_every_program_of_the_library_is_the_service_s_own_or_in_every_golden_image() -> None:
    table = load_table()
    packages: dict[str, str] = {}
    for step in (*library.PRIMITIVES.values(), *library.PROBES.values()):
        for program in step.requires.programs:
            assert packages.setdefault(program.name, program.package) == program.package
            assert (
                program.package == step.requires.service
                or program.package in BASE_IMAGE
                or table.everywhere(program.package)
            ), (step.name, program.name)
    # The probe client's image carries every program a probe runs there.
    beside = {one for step in library.PROBES.values() for one in step.requires.from_client}
    assert beside == {network.CURL, network.GREP, network.NC}
    assert sorted(one.name for one in beside) == sorted(CLIENTS)
    for program in beside:
        assert program.package in BASE_IMAGE or table.everywhere(program.package), program.name
    assert packages == {
        "chmod": "coreutils",
        "chown": "coreutils",
        "docker": "docker.io",
        "fallocate": "util-linux",
        "find": "findutils",
        "findmnt": "util-linux",
        "id": "coreutils",
        "mkdir": "coreutils",
        "nginx": "nginx",
        "pg_isready": "postgresql",
        "psql": "postgresql",
        "realpath": "coreutils",
        "redis-cli": "redis-server",
        "stat": "coreutils",
        "systemctl": "systemd",
        "tc": "iproute2",
        "touch": "coreutils",
    }
    assert sorted(packages) == sorted(PROGRAMS)
    # A service's package is one that some golden image carries.
    services = {step.requires.service for step in library.PRIMITIVES.values()} - {None}
    assert services == {"docker.io", "nginx", "postgresql", "redis-server"}
    assert {step.requires.service for step in library.PROBES.values()} - {None} <= services
    for package in services:
        assert any(blueprint.carries(str(package)) for blueprint in table.blueprints.values())


def test_every_kept_output_is_named_where_tests_read_it_and_none_is_confirmed_by_a_target() -> None:
    tests = Path(__file__).resolve().parents[1]
    readers = [
        path
        for directory in ("unit", "potka_testing")
        for path in sorted((tests / directory).glob("*.py"))
        if path.name not in (Path(__file__).name, "test_target_outputs.py")
    ]
    read = [path.read_text(encoding="utf-8") for path in readers]
    assert len(readers) > 20
    # A file that no test or stand-in names is read by none.
    assert [name for name in outputs.names() if not any(f'"{name}"' in text for text in read)] == []
    # Written by hand, but for what one program answered outside a target.
    recorded = [name for name in outputs.names() if name not in outputs.manual()]
    assert recorded == [name for name in outputs.names() if name.startswith("realpath-")]
    assert (len(outputs.manual()), len(recorded)) == (42, 27)
    assert outputs.unconfirmed() == outputs.names()


WRONG: tuple[Any, ...] = (MARK, [MARK], {"key": MARK}, 918273645, f"/{MARK}/../x", None, True)


def test_the_views_of_the_release_s_steps_say_what_is_wrong_and_show_no_value() -> None:
    views = {**LIBRARY.primitives, **LIBRARY.probes}
    for name, fitting in {**FAULTS, **PROBES}.items():
        given = {"node": "web", **fitting}
        assert views[name].problem(given) == (), name
        said: list[str] = []
        for key in given:
            for wrong in WRONG:
                said += views[name].problem({**given, key: wrong})
        said += views[name].problem({**given, "more": MARK})
        said += views[name].problem({})
        text = " ".join(said)
        assert said and MARK not in text and "918273645" not in text, name
        assert "more: is no parameter of it" in said and "node: is missing" in said, name
    # What a step acts on reaches its view as the step has it.
    for name, step in {**library.PRIMITIVES, **library.PROBES}.items():
        assert views[name].service == step.requires.service, name
    assert LIBRARY.primitives["nginx.corrupt_conf"].service == "nginx"
    assert LIBRARY.primitives["disk.fill"].service is None


# Where a fault acts at a path its step gives


# For every such fault but the two of files (their own tests have it): a directory on its
# path that the test turns into a link, and its parameters where they differ from `FAULTS`.
AT_A_PATH: dict[str, tuple[str, dict[str, Any]]] = {
    "nginx.corrupt_conf": ("/etc/nginx", {}),
    "nginx.set_upstream": ("/etc/nginx", {}),
    "disk.fill": ("/srv", {}),
    "disk.inode_exhaust": ("/srv", {}),
    "pg.fill_disk": ("/var/lib/postgresql", {}),
    "pg.break_hba": ("/etc/postgresql/16/main", {}),
    "permissions.break": ("/srv", {"path": f"/srv/{MARK}.conf"}),
}
ELSEWHERE = f"/opt/{MARK}"


def test_every_fault_that_acts_at_a_path_its_step_gives_is_held_to_the_declared_paths() -> None:
    assert set(AT_A_PATH) | {"file.write", "file.mutate"} == lint.WRITERS
    assert all(files.REALPATH in library.primitive(name).requires.programs for name in lint.WRITERS)


def at_a_path(
    name: str, writable: tuple[str, ...] = DECLARED, leads: str | None = None
) -> tuple[FakeIncus, Targets, Primitive[Any], Any]:
    """The fault NAME on a prepared node; its directory a link to LEADS, if one is given.

    What the directory held is moved to where the link leads.
    """
    fake, targets, _ = prepared(writable)
    within = inside(fake, "web")
    directory, more = AT_A_PATH[name]
    within.write(f"/srv/{MARK}.conf", b"kept\n", mode=0o644)
    if leads is not None:
        held = sorted(path for path in within.nodes if below(path, directory))
        for above in (posixpath.dirname(leads), leads):
            if above not in within.nodes:
                within.mkdir(above)
        for path in held[1:]:
            node, place = within.nodes[path], leads + path.removeprefix(directory)
            if node.kind == "directory":
                within.mkdir(place, uid=node.uid, gid=node.gid, mode=node.mode)
            elif node.kind == "file":
                within.write(place, node.content, uid=node.uid, gid=node.gid, mode=node.mode)
            else:
                within.link(place, node.content.decode())
        for path in reversed(held):
            within.delete(path)
        within.link(directory, leads)
    primitive = library.primitive(name)
    params = primitive.parameters({"node": "web", **FAULTS[name], **more})
    return fake, targets, primitive, params


# The faults whose check asks where they would act: what a disk is measured on depends on it.
CHECKED = frozenset({"disk.fill", "disk.inode_exhaust", "pg.fill_disk"})


def refused_everywhere(
    fake: FakeIncus, targets: Targets, primitive: Any, params: Any, why: str
) -> None:
    """Each call refuses with WHY, and nothing in the node changes."""
    held = state(fake, "web")
    calls = [(primitive.ready, SetupRefused), (primitive.apply, FaultFailed)]
    if primitive.name in CHECKED:
        calls.append((primitive.check, SetupRefused))
    for call, raised in calls:
        with pytest.raises(raised) as out:
            call(targets, params)
        assert (str(out.value), out.value.alias) == (why, "web")
        said = f"{out.value!r} {vars(out.value)}"
        assert MARK not in said and params.path not in said
    assert state(fake, "web") == held


@pytest.mark.parametrize("name", sorted(AT_A_PATH))
def test_a_fault_at_a_path_acts_nowhere_on_a_node_that_declares_no_path(name: str) -> None:
    fake, targets, primitive, params = at_a_path(name, writable=())
    refused_everywhere(fake, targets, primitive, params, "path_not_declared")


@pytest.mark.parametrize("name", sorted(AT_A_PATH))
def test_a_fault_at_a_path_that_leaves_the_declared_paths_through_a_link_is_refused(
    name: str,
) -> None:
    fake, targets, primitive, params = at_a_path(name, leads=ELSEWHERE)
    refused_everywhere(fake, targets, primitive, params, "path_not_declared")


@pytest.mark.parametrize("name", sorted(AT_A_PATH))
@pytest.mark.parametrize("place", ["/etc/cron.d", "/etc/systemd/system", "/etc/profile.d"])
def test_a_fault_at_a_path_that_leads_where_files_are_run_is_refused(name: str, place: str) -> None:
    # The place lies in a declared path (/etc), as by a description's error.
    fake, targets, primitive, params = at_a_path(name, leads=place)
    refused_everywhere(fake, targets, primitive, params, "path_refused")


@pytest.mark.parametrize("name", sorted(AT_A_PATH))
def test_a_fault_at_a_path_acts_where_a_link_to_a_declared_place_leads(name: str) -> None:
    fake, targets, primitive, params = at_a_path(name, (*DECLARED, ELSEWHERE), leads=ELSEWHERE)
    within = inside(fake, "web")
    directory, _ = AT_A_PATH[name]
    held, _ = state(fake, "web")
    primitive.check(targets, params)
    primitive.ready(targets, params)
    primitive.apply(targets, params)
    after, _ = state(fake, "web")
    changed = {path for path in set(held) | set(after) if held.get(path) != after.get(path)}
    # It acted where the link leads, and the link stays as it was.
    assert changed and all(below(path, ELSEWHERE) for path in changed), sorted(changed)
    assert within.nodes[directory].kind == "symlink"
    # It asked the node only where the directory of its path leads.
    asked = [one.argv for one in within.executions if one.argv[0] == "realpath"]
    assert asked and set(asked) == {("realpath", "-e", "--", posixpath.dirname(params.path))}


# The faults whose path may be given anywhere: the place as it is written is held too.
ANYWHERE: dict[str, str] = {
    "disk.fill": f"/etc/cron.d/{MARK}.part",
    "disk.inode_exhaust": f"/etc/cron.d/{MARK}",
    "permissions.break": f"/etc/cron.d/{MARK}.conf",
}


@pytest.mark.parametrize("name", sorted(ANYWHERE))
def test_a_path_written_where_files_are_run_is_refused_wherever_it_leads(name: str) -> None:
    # The place whose files are run is a link into a declared place: refused all the same.
    fake, targets, _ = prepared()
    within = inside(fake, "web")
    for path in sorted((path for path in within.nodes if below(path, "/etc/cron.d")), reverse=True):
        within.delete(path)
    within.mkdir("/srv/cron")
    within.write(f"/srv/cron/{MARK}.conf", b"kept\n", mode=0o644)
    within.link("/etc/cron.d", "/srv/cron")
    primitive = library.primitive(name)
    params = primitive.parameters({"node": "web", **FAULTS[name], "path": ANYWHERE[name]})
    refused_everywhere(fake, targets, primitive, params, "path_refused")
    # Nothing was asked of the node about the path.
    assert not [one for one in within.executions if one.argv[0] == "realpath"]
