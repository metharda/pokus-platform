"""The work of a phase on a run's nodes: what it looks at, changes and records, and how it ends."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from potka_core.ids import new_id
from potka_core.limits import Limit, Why
from potka_core.restricted import Restricted
from potka_incus.client import Incus
from potka_incus.fake import FakeIncus
from potka_incus.inside import Ended, Inside
from potka_injector import scan
from potka_injector.engine import CAUSES, SHOWN, Engine, file_system
from potka_injector.phases import PHASES, Failure, Outcome, Phase
from potka_injector.requests import Asked
from potka_primitives import errors
from potka_primitives.context import Ran
from potka_testing.fake_incus import client
from potka_testing.injector import RUN, body, node, served, step
from potka_testing.target_disk import Disk
from potka_testing.target_scan import Scanned
from potka_testing.target_trees import Trees
from potka_testing.target_units import Files, Units
from potka_testing.targets import INSTANCES, PROJECT, inside, run, state

pytestmark = pytest.mark.anyio
PROGRAMS = (
    *("fallocate", "find", "realpath", "findmnt", "systemctl", "stat", "chmod", "chown"),
    *(program.name for program in scan.PROGRAMS),
)
CLEAN = {"matches": 0, "wrong": 0, "named": []}
CONF, SITE = "/etc/app/app.conf", "/etc/app/site"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Lab:
    """Two nodes as a system has them, and the engine on their Incus."""

    fake: FakeIncus
    incus: Incus
    web: Inside
    units: dict[str, Units]
    disks: dict[str, Disk]
    scans: dict[str, Scanned]
    engine: Engine

    def do(self, phase: Phase, limit: Limit | None = None, **more: Any) -> Outcome:
        """PHASE of a run whose request is `request` with MORE."""
        asked = Restricted(Asked.model_validate_json(json.dumps(request(**more))))
        limit = limit or Limit(60, threading.Event())
        return self.engine(phase, RUN, asked, limit)

    def held(self) -> Any:
        """What the nodes hold, and what was asked of their units."""
        return [(state(self.fake, one), list(self.units[one].asked)) for one in INSTANCES]


def write(path: str = CONF, **more: Any) -> dict[str, Any]:
    params = {"node": "web", "path": path, "content": "broken\n", **more}
    return {"primitive": "file.write", "params": params}


def fill(path: str) -> dict[str, Any]:
    return {"primitive": "disk.fill", "params": {"node": "web", "path": path, "percent": 50}}


def request(**more: Any) -> dict[str, Any]:
    """Two nodes; the setup starts a unit, the fault writes a file and stops another unit."""
    nodes = {
        alias: node(name, patchable_paths=[SITE], fault_write_paths=["/etc/app"])
        for alias, name in INSTANCES.items()
    }
    return body(
        **{
            "run": {"nodes": nodes},
            "setup": [step(node="db", unit="db.service", action="start")],
            "inject": [write(), step(unit="app.service")],
            **more,
        },
    )


@pytest.fixture
def lab() -> Lab:
    return made()


def made() -> Lab:
    fake, _ = run(programs=PROGRAMS)
    units, disks, scans = {}, {}, {}
    for alias in INSTANCES:
        within = inside(fake, alias)
        Trees(within)
        Files(within)
        units[alias], disks[alias] = Units(within), Disk(within)
        units[alias].add("app.service")
        units[alias].add("db.service", active="inactive")
        scans[alias] = Scanned(within)
        within.write("/etc/passwd", b"root:x:0:0:root:/root:/bin/bash\n")
        within.mkdir("/etc/app")
        within.write(SITE, b"site\n")
    disks["db"].file_system = "zfs"
    incus = client(fake, PROJECT)
    return Lab(fake, incus, inside(fake, "web"), units, disks, scans, Engine(incus))


def steps(outcome: Outcome) -> list[dict[str, Any]]:
    """The record's steps without their times, which are checked here."""
    found: Any = outcome.record["steps"]
    made = []
    for one in found:
        began, ended = one["began"], one["ended"]
        assert began["utc"].endswith("Z") and isinstance(began["monotonic_ns"], int)
        assert ended is None or ended["monotonic_ns"] >= began["monotonic_ns"]
        made.append({**one, "began": True, "ended": ended is not None})
    return made


def test_the_setup_looks_first_and_then_applies_its_own_steps_alone(lab: Lab) -> None:
    files = lab.held()[0][0]
    outcome = lab.do("setup")
    assert outcome.done and outcome.failure is None
    assert lab.units["db"].asked == [("start", "db.service")]
    assert lab.units["web"].asked == [] and lab.held()[0][0] == files
    record: Any = outcome.record
    assert set(record) == {"began", "ended", "nodes", "steps"}
    assert record["nodes"] == {
        "web": {"root_file_system": "ext4", "scan": CLEAN},
        "db": {"root_file_system": "zfs", "scan": CLEAN},
    }
    assert record["ended"]["monotonic_ns"] > record["began"]["monotonic_ns"]
    assert steps(outcome) == [
        {
            "step": 0,
            "primitive": "systemd.action",
            "version": 1,
            "node": "db",
            "files": {},
            "units": ["db.service"],
            "other": [],
            "began": True,
            "ended": True,
            "facts": {"active_state": "active", "unit_file_state": "enabled"},
        }
    ]


def test_the_fault_is_made_by_its_own_steps_in_their_order(lab: Lab) -> None:
    outcome = lab.do("inject")
    assert outcome.done
    assert lab.units["web"].asked == [("stop", "app.service")]
    assert lab.units["db"].asked == []
    assert lab.web.nodes[CONF].content == b"broken\n"
    assert [(one["step"], one["primitive"], one["ended"]) for one in steps(outcome)] == [
        (1, "file.write", True),
        (2, "systemd.action", True),
    ]
    assert steps(outcome)[0]["files"] == {CONF: CONF}


def test_a_run_without_a_fault_is_looked_at_alike(lab: Lab) -> None:
    held, other = lab.held(), made()
    for phase in PHASES:
        without, with_fault = lab.do(phase, setup=[], inject=[]), other.do(phase)
        assert without.done and with_fault.done and lab.held() == held != other.held()
        assert without.record["nodes"] == with_fault.record["nodes"] != {}
        assert without.record["steps"] == []
    assert [one.asked for one in lab.scans.values()] == [one.asked for one in other.scans.values()]


def test_the_record_says_where_a_path_really_leads(lab: Lab) -> None:
    lab.web.mkdir("/srv/real")
    lab.web.link("/etc/app/conf.d", "/srv/real")
    path = "/etc/app/conf.d/x"
    paths = ["/etc/app", "/etc/app/conf.d"]
    nodes = request()["run"]["nodes"]
    nodes["web"]["fault_write_paths"] = paths
    outcome = lab.do("inject", run={"nodes": nodes}, inject=[write(path)])
    assert outcome.done
    assert steps(outcome)[0]["files"] == {path: "/srv/real/x"}
    assert lab.web.nodes["/srv/real/x"].content == b"broken\n"


def refused(outcome: Outcome, **what: Any) -> None:
    assert not outcome.done and outcome.failure == Failure(**what)


@pytest.mark.parametrize("phase", ["setup", "inject"])
def test_a_node_whose_patched_file_would_be_run_is_refused(lab: Lab, phase: Phase) -> None:
    lab.web.mkdir("/etc/cron.d")
    lab.web.link("/etc/cron.d/x", SITE)
    held = lab.held()
    outcome = lab.do(phase)
    refused(outcome, cause="refused", alias="web", reason="patch_would_be_run")
    assert lab.held() == held and outcome.record["steps"] == []


CANNOT: dict[str, tuple[Callable[[], dict[str, Any]], dict[str, Any]]] = {
    "the fault writes what is not declared": (
        lambda: {"inject": [step(unit="app.service"), fill("/srv/x")]},
        {"step": 2, "alias": "web", "reason": "path_not_declared"},
    ),
    "the fault's program is missing": (
        lambda: {
            "inject": [{"primitive": "net.netem", "params": {"node": "web", "delay_ms": 100}}]
        },
        {"step": 1, "alias": "web", "reason": "tool_missing", "program": "tc"},
    ),
    "the setup's own step": (
        lambda: {"setup": [step(action="start", unit="db.service"), fill("/srv/x")]},
        {"step": 1, "alias": "web", "reason": "path_not_declared"},
    ),
}


@pytest.mark.parametrize("case", sorted(CANNOT))
def test_every_step_is_held_against_its_node_before_the_first_change(lab: Lab, case: str) -> None:
    more, why = CANNOT[case]
    held = lab.held()
    outcome = lab.do("setup", **more())
    refused(outcome, cause="refused", **why)
    assert lab.held() == held
    assert outcome.record["steps"] == [] and outcome.record["ended"]


def test_the_first_step_that_is_not_made_ends_the_phase_and_nothing_is_undone(lab: Lab) -> None:
    lab.web.on(("systemctl", "stop", "--", "app.service"), 1, b"", b"Job failed.\n")
    fault = [write(), step(unit="app.service"), write("/etc/app/late")]
    outcome = lab.do("inject", inject=fault)
    assert outcome.failure is not None
    assert outcome.failure == Failure(
        cause="not_applied",
        step=2,
        alias="web",
        reason="command_failed",
        program="systemctl",
        status=1,
    )
    assert lab.web.nodes[CONF].content == b"broken\n" and "/etc/app/late" not in lab.web.nodes
    made, half = steps(outcome)
    assert made["ended"] and made["facts"] is not None
    # What was begun and not made is there, with what it would have changed.
    assert (half["step"], half["ended"], half["facts"]) == (2, False, None)
    assert half["units"] == ["app.service"]


def test_a_step_whose_fault_is_there_already_is_refused_before_it_is_begun(lab: Lab) -> None:
    lab.units["web"].units["app.service"][1] = "inactive"
    outcome = lab.do("inject", inject=[step(unit="app.service"), write()])
    refused(outcome, cause="refused", step=1, alias="web", reason="already_in_that_state")
    assert outcome.record["steps"] == [] and CONF not in lab.web.nodes


def test_a_path_that_is_not_declared_is_not_written(lab: Lab) -> None:
    held = lab.held()
    outcome = lab.do("inject", inject=[write("/srv/x")])
    refused(outcome, cause="refused", step=1, alias="web", reason="path_not_declared")
    assert lab.held() == held and outcome.record["steps"] == []


def test_an_incus_that_does_not_do_its_part_is_no_refusal(lab: Lab) -> None:
    lab.incus.stop(INSTANCES["db"], force=True)
    outcome = lab.do("setup")
    assert outcome.failure is not None
    assert (outcome.failure.cause, outcome.failure.alias) == ("target_failure", "db")
    assert outcome.record["nodes"] == {"web": {"root_file_system": "ext4"}}


class Looks(Limit):
    """A time that is over when a phase looks at it for the LAST time."""

    def __init__(self, last: int) -> None:
        super().__init__(60, threading.Event())
        self.looks = [0]
        self.last = last

    def over(self) -> Why | None:
        self.looks[0] += 1
        return "timeout" if self.looks[0] >= self.last else None


@pytest.mark.parametrize(
    ("phase", "places", "least"),
    [
        ("setup", [None, 0, 1, 2, 0], 20),
        ("inject", [None, 1, 2], 4),
        ("cleanup-traces", [None], 20),
    ],
)
def test_the_time_is_looked_at_before_all_that_is_done(
    phase: Phase, places: list[int | None], least: int
) -> None:
    found: list[int | None] = []
    removed, aliases = [0], set[str | None]()
    for last in range(1, 1000):
        lab = made()
        for before in PHASES[: PHASES.index(phase)]:
            assert lab.do(before).done
        for alias, one in lab.scans.items():
            one.asked.clear()
            inside(lab.fake, alias).mkdir("/root")
            for history in (".bash_history", ".zsh_history"):
                inside(lab.fake, alias).write(f"/root/{history}", b"ls\n")
        held, limit = lab.held(), Looks(last)
        outcome = lab.do(phase, limit)
        if outcome.done:
            break
        assert outcome.failure is not None
        refused(outcome, cause="timeout", step=outcome.failure.step, alias=outcome.failure.alias)
        aliases.add(outcome.failure.alias)
        found.append(outcome.failure.step)
        nodes: Any = outcome.record["nodes"]
        removed.append(sum(len(one.get("removed", ())) for one in nodes.values()))
        if not outcome.record["steps"] and not removed[-1]:
            assert lab.held() == held
        # The last look was the end: nothing of the scan was asked after it.
        assert sum(len(one.asked) for one in lab.scans.values()) < last
    assert outcome.done and last > least
    # A node whose scan was not over is named.
    assert aliases == ({None} if phase == "inject" else {None, *INSTANCES})
    # One history at most is removed after one look.
    assert set(removed) == set(range(5 if phase == "cleanup-traces" else 1))
    assert [one for at, one in enumerate(found) if at == 0 or found[at - 1] != one] == places


def test_a_service_that_stops_begins_nothing_more(lab: Lab) -> None:
    stopping = threading.Event()
    stopping.set()
    held = lab.held()
    outcome = lab.do("inject", Limit(60, stopping))
    refused(outcome, cause="broken")
    assert lab.held() == held and lab.web.executions == []


@pytest.mark.parametrize("said", ["", "two words", "EXT4", "a\nb", "x" * 33])
def test_a_file_system_is_one_word(lab: Lab, said: str) -> None:
    lab.disks["web"].file_system = said
    outcome = lab.do("setup")
    refused(
        outcome,
        cause="refused",
        alias="web",
        reason="unexpected_output",
        program="findmnt",
        status=0,
    )


NOT_LOOKED_AT: dict[str, Callable[[list[str]], bool]] = {
    "findmnt": lambda argv: argv[0] == "findmnt",
    "find": lambda argv: "find" in argv,
    "realpath": lambda argv: "/etc/passwd" not in argv and "--zero" in argv,
}


@pytest.mark.parametrize("program", sorted(NOT_LOOKED_AT))
def test_a_look_that_is_not_made_names_its_node(lab: Lab, program: str) -> None:
    wrong, within = NOT_LOOKED_AT[program], inside(lab.fake, "db")
    within.answer(lambda _, asked: Ended(7) if wrong(list(asked.argv)) else None)
    outcome = lab.do("setup")
    refused(
        outcome,
        cause="refused",
        alias="db",
        reason="command_failed",
        program=program,
        status=7,
    )


def test_where_a_step_s_paths_lead_is_learnt_before_it_is_applied(lab: Lab) -> None:
    lab.web.answer(
        lambda _, asked: (
            Ended(7) if asked.argv[3:] == ("realpath", "-m", "--zero", "--", CONF) else None
        )
    )
    outcome = lab.do("inject")
    refused(
        outcome,
        cause="refused",
        step=1,
        alias="web",
        reason="command_failed",
        program="realpath",
        status=7,
    )
    assert outcome.record["steps"] == [] and CONF not in lab.web.nodes


def test_the_real_findmnt_says_a_file_system_in_one_word(lab: Lab) -> None:
    asked: list[list[str]] = []

    class Here:
        """This host, as far as `file_system` asks a node."""

        alias = "web"

        def run(self, argv: list[str], limit: int) -> Any:
            asked.append(argv)
            found = shutil.which(argv[0])
            assert found is not None
            done = subprocess.run([found, *argv[1:]], capture_output=True, check=False)  # noqa: S603
            return Ran(argv[0], done.returncode, done.stdout, done.stderr)

    here: Any = Here()
    assert file_system(here) == file_system(here) != ""
    assert asked[0] == ["findmnt", "--noheadings", "--output", "FSTYPE", "--target=/"]


async def test_a_run_through_the_service_says_nothing_of_it_but_in_its_answer(
    lab: Lab, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = new_id()
    async with served(tmp_path, work=Engine(lab.incus)) as service:
        with caplog.at_level(logging.DEBUG, logger="potka"):
            for phase in PHASES:
                if phase == "cleanup-traces":
                    lab.web.write("/etc/app/PG-123", b"")
                answer = await service.http.post(f"/runs/{run_id}/{phase}", json=request())
                done = phase != "cleanup-traces"
                assert (answer.status_code, answer.json()["done"]) == (200, done), answer.json()
            assert answer.json()["failure"]["reason"] == "scenario_id"
        said = caplog.text + "".join(event.model_dump_json() for event in service.fake.taken)
    assert lab.web.nodes[CONF].content == b"broken\n"
    for word in (
        "app.service",
        CONF,
        "file.write",
        "systemd",
        INSTANCES["web"],
        "ext4",
        "web",
        "PG-123",
        "scenario",
    ):
        assert word not in said, word


# The traces.


def through(lab: Lab, *phases: Phase, **more: Any) -> Outcome:
    """The last of PHASES, each before it done."""
    *before, last = phases
    for phase in before:
        outcome = lab.do(phase, **more)
        assert outcome.done, outcome.failure
    return lab.do(last, **more)


def test_the_last_phase_removes_the_histories_and_finds_a_clean_system(lab: Lab) -> None:
    assert through(lab, "setup", "inject").done
    lab.web.mkdir("/root")
    lab.web.write("/root/.bash_history", b"potka disk.fill NGX-001\n")
    held = state(lab.fake, "db")
    outcome = lab.do("cleanup-traces")
    assert outcome.done, outcome.failure
    assert "/root/.bash_history" not in lab.web.nodes
    assert lab.web.nodes[CONF].content == b"broken\n" and state(lab.fake, "db") == held
    assert outcome.record["nodes"] == {
        "web": {"removed": ["/root/.bash_history"], "scan": CLEAN},
        "db": {"removed": [], "scan": CLEAN},
    }
    assert outcome.record["steps"] == []


WHERE: dict[str, Callable[[Lab, str], object]] = {
    "a name": lambda lab, word: lab.web.write(f"/etc/app/{word}", b""),
    "a file in a place": lambda lab, word: lab.web.write("/etc/app/new", word.encode()),
    "a changed file elsewhere": lambda lab, word: lab.web.write("/var/lib/x", word.encode()),
    "the journal": lambda lab, word: lab.scans["web"].texts.update(journal=word.encode()),
    "the processes": lambda lab, word: lab.scans["web"].texts.update(processes=word.encode()),
}


@pytest.mark.parametrize("where", sorted(WHERE))
@pytest.mark.parametrize(
    ("word", "kind"),
    [("potka", "platform_name"), ("NGX-001", "scenario_id"), ("disk.fill", "primitive_name")],
)
def test_a_trace_that_the_run_left_is_refused(lab: Lab, where: str, word: str, kind: str) -> None:
    lab.web.mkdir("/var/lib")
    lab.web.write("/var/lib/x", b"as it was")
    assert through(lab, "setup", "inject").done
    WHERE[where](lab, word)
    outcome = lab.do("cleanup-traces")
    refused(outcome, cause="trace_found", alias="web", reason=kind)
    nodes: Any = outcome.record["nodes"]
    assert nodes["db"]["scan"] == CLEAN
    (named,) = nodes["web"]["scan"]["named"]
    assert (named["kind"], named["word"], nodes["web"]["scan"]["wrong"]) == (kind, word, 1)


@pytest.mark.parametrize("where", sorted(WHERE.keys() - {"a changed file elsewhere"}))
def test_what_an_untouched_system_has_is_no_trace_but_for_the_platform_s_names(
    lab: Lab, where: str
) -> None:
    for word in ("NGX-001", "disk.fill"):
        WHERE[where](lab, word)
    outcome = lab.do("setup")
    assert outcome.done, outcome.failure
    nodes: Any = outcome.record["nodes"]
    assert nodes["web"]["scan"]["matches"] > 0 == nodes["web"]["scan"]["wrong"]
    assert lab.do("inject").done and lab.do("cleanup-traces").done

    other = made()
    WHERE[where](other, "pinka")
    held = other.held()
    outcome = other.do("setup")
    refused(outcome, cause="trace_found", alias="web", reason="platform_name")
    assert other.held() == held and outcome.record["steps"] == []


def test_every_node_is_scanned_and_the_record_names_no_more_than_it_counts(lab: Lab) -> None:
    for alias in INSTANCES:
        inside(lab.fake, alias).write("/etc/app/many", b"potka pinka")
    for number in range(SHOWN + 5):
        lab.web.write(f"/etc/app/{number}-potka", b"")
    outcome = lab.do("setup")
    refused(outcome, cause="trace_found", alias="web", reason="platform_name")
    nodes: Any = outcome.record["nodes"]
    web, db = nodes["web"]["scan"], nodes["db"]["scan"]
    assert (web["matches"], web["wrong"]) == (SHOWN + 7,) * 2
    assert len(web["named"]) == SHOWN and web["named"] == sorted(
        web["named"], key=lambda one: one["place"]
    )
    assert db["named"] == [
        {"place": "/etc/app/many", "kind": "platform_name", "word": word}
        for word in ("pinka", "potka")
    ]


def test_each_node_is_scanned_as_what_it_is(lab: Lab) -> None:
    nodes = request()["run"]["nodes"]
    nodes["db"]["kind"] = "virtual-machine"
    for alias in INSTANCES:
        nodes[alias]["readable_paths"] = [f"/data/{alias}"]
        within, handed = inside(lab.fake, alias), f"OTEL_RESOURCE_ATTRIBUTES=potka={alias}\n"
        lab.scans[alias].texts["environments"] = f"agent {handed}".encode()
        for path, content in (
            ("/etc/otel-agent/resource.env", handed),
            ("/data/web/x", "NGX-001"),
            ("/data/db/x", "PG-002"),
        ):
            within.mkdir(path.rpartition("/")[0])
            within.write(path, content.encode())
    otel = {alias: f"potka={alias}" for alias in INSTANCES}
    outcome = lab.do("setup", run={"nodes": nodes}, otel=otel)
    # A container has no such file of the image's; a virtual machine has.
    refused(outcome, cause="trace_found", alias="web", reason="platform_name")
    found: Any = outcome.record["nodes"]
    assert [found[alias]["scan"]["matches"] for alias in INSTANCES] == [2, 1]
    assert [one["place"] for one in found["web"]["scan"]["named"]] == [
        "/etc/otel-agent/resource.env"
    ]
    assert found["db"]["scan"]["named"] == []


def test_a_scan_that_is_not_made_ends_the_phase_before_any_change(lab: Lab) -> None:
    lab.scans["db"].ends[("ps", "axeww")] = Ended(1)
    held = lab.held()
    outcome = lab.do("setup")
    refused(outcome, cause="refused", alias="db", reason="command_failed", program="ps", status=1)
    assert lab.held() == held and outcome.record["steps"] == []


def test_two_homes_that_are_one_directory_have_one_history(lab: Lab) -> None:
    lab.web.mkdir("/home/a")
    lab.web.link("/home/b", "/home/a")
    users = "".join(f"{one}:x:9:9::/home/{one}:/bin/sh\n" for one in "ab")
    lab.web.write("/etc/passwd", users.encode())
    assert through(lab, "setup", "inject").done
    lab.web.write("/home/a/.bash_history", b"ls\n")
    listed = b"/home/a/.bash_history\0/home/b/.bash_history\0"
    within = lab.web

    def lists(_: Inside, asked: Any) -> Ended | None:
        return Ended(0, listed) if "-maxdepth" in asked.argv and "!" in asked.argv else None

    within.answer(lists)
    outcome = lab.do("cleanup-traces")
    assert outcome.done, outcome.failure
    nodes: Any = outcome.record["nodes"]
    assert nodes["web"]["removed"] == ["/home/a/.bash_history"]


def test_a_clock_that_was_set_back_hides_no_file(lab: Lab) -> None:
    assert through(lab, "setup", "inject").done
    first = lab.scans["web"].second - 1
    for one in lab.scans.values():
        one.second -= 100
    assert lab.do("cleanup-traces").done
    (since,) = (
        int(argv[argv.index("-newerct") + 1].removeprefix("@"))
        for argv in lab.scans["web"].asked
        if "-newerct" in argv
    )
    assert first - 101 <= since <= first - 99


def test_histories_that_are_not_listed_are_a_refusal_of_their_node(lab: Lab) -> None:
    assert through(lab, "setup", "inject").done
    lab.scans["db"].ends[("find", "-P")] = Ended(2)
    refused(
        lab.do("cleanup-traces"),
        cause="refused",
        alias="db",
        reason="command_failed",
        program="find",
        status=2,
    )


def test_what_the_first_scan_found_is_kept_as_long_as_the_run_goes_on(lab: Lab) -> None:
    kept = lab.engine._before
    lab.do("setup")
    assert set(kept) == {RUN} and set(kept[RUN]) == set(INSTANCES)
    lab.do("inject")
    assert set(kept) == {RUN}
    assert lab.do("cleanup-traces").done and not kept
    # Without it there is nothing to compare with, and no scan passes for one.
    with pytest.raises(KeyError):
        lab.do("cleanup-traces")
    lab.units["db"].units["db.service"][1] = "inactive"
    assert lab.do("setup").done and kept
    refused(
        lab.do("inject", inject=[write("/srv/x")]),
        cause="refused",
        step=1,
        alias="web",
        reason="path_not_declared",
    )
    assert not kept


def test_a_refusal_s_cause_is_one_of_the_library_s_errors() -> None:
    kinds = {
        one
        for one in vars(errors).values()
        if isinstance(one, type) and issubclass(one, errors.PrimitiveError)
    }
    assert kinds - {errors.PrimitiveError} == set(CAUSES)
