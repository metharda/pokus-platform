"""What the scan looks for and where, with the real ``find``, ``grep`` and ``ps`` where it can."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from potka_core.catalog.base import ScenarioId
from potka_core.images import load_table
from potka_core.limits import Limit, Over
from potka_incus.inside import Ended
from potka_injector import scan as scans
from potka_injector.scan import (
    ENVIRONMENTS,
    HANDED,
    HANDED_IN_A_VM,
    HISTORIES,
    JOURNALS,
    MOST_HANDED,
    NAMESPACES,
    PLACES,
    TEXTS,
    Match,
    Since,
    clock,
    histories,
    of_contents,
    of_names,
    scan,
    set_back,
    without_handed,
)
from potka_primitives.base import BASE_IMAGE
from potka_primitives.context import ENVIRONMENT, Node
from potka_primitives.errors import Refusal
from potka_primitives.library import PRIMITIVES
from potka_primitives.placing import AT_ONCE
from potka_primitives.traces import words
from potka_primitives.trees import GONE
from potka_testing.target_scan import Scanned
from potka_testing.targets import inside, run
from pydantic import TypeAdapter, ValidationError

VALUE = "potka.run_id=01J,potka.node=web"
WORDS = (
    "POKUS",
    "pinka",
    "Potka",
    "disk.fill",
    "pg.stop",
    "NGX-001",
    "FIXTURE-AB1-042",
    "POTKA-123",
)


def limit(seconds: float = 60) -> Limit:
    return Limit(seconds, threading.Event())


# The words.


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("a PoKuS b", {("platform_name", "PoKuS")}),
        ("mypinkas potka", {("platform_name", "pinka"), ("platform_name", "potka")}),
        ("po kus pink", set()),
        ("run disk.fill now", {("primitive_name", "disk.fill")}),
        ("disk_fill diskXfill DISK.FILL", set()),
        ("x NGX-001.", {("scenario_id", "NGX-001")}),
        ("aNGX-001b", {("scenario_id", "NGX-001")}),
        ("FIXTURE-A1-042", {("scenario_id", "FIXTURE-A1-042")}),
        ("12AB-345", {("scenario_id", "AB-345")}),
        ("ISO-8859 2027-001 ngx-001 NGX-01 NGX001", set()),
        ("POTKA-123", {("platform_name", "POTKA"), ("scenario_id", "POTKA-123")}),
    ],
)
def test_the_words_of_a_text(text: str, found: set[tuple[str, str]]) -> None:
    # Of an ID with a hyphen the part before its last is enough to find it by.
    wanted = {(kind, word.removeprefix("FIXTURE-")) for kind, word in found}
    assert words(text.encode()) == wanted
    assert words(b"\xff" + text.encode() + b"\x00") == wanted


def test_every_id_the_catalog_can_have_is_found_and_no_longer_number() -> None:
    form: TypeAdapter[str] = TypeAdapter(ScenarioId)
    ids = ["A-000", "NGX-001", "A1B2-999", "FIXTURE-A-123", "FIXTURE-Z9-000", f"{'A' * 80}-123"]
    for one in ids:
        assert form.validate_python(one) == one
        for text in (one, f"/srv/{one}.txt", f"a{one}z", f"{one}-4"):
            assert {kind for kind, _ in words(text.encode())} == {"scenario_id"}, text
    # What is no ID of the catalog's for its number alone is not found either.
    for other in ("NGX-0011", "NGX-01", "NGX-", "-001", "9-001"):
        with pytest.raises(ValidationError):
            form.validate_python(other)
        assert words(other.encode()) == set(), other


def test_a_long_run_of_letters_takes_no_longer_than_its_length() -> None:
    began = time.monotonic()
    assert words(b"A" * (1 << 20)) == set()
    assert time.monotonic() - began < 5


def test_no_command_of_the_scan_holds_a_word_it_looks_for() -> None:
    commands = [
        of_names(),
        of_contents(PLACES, (*JOURNALS, HANDED)),
        of_contents(("/",), ("/proc",), since=1),
        *(list(argv) for _, argv in (*TEXTS, *ENVIRONMENTS)),
    ]
    for argv in commands:
        for word in argv:
            assert words(word.encode()) == set(), word
    # The names are there, in another form.
    assert sum(one.count("[Kk]") for one in commands[1]) == 3
    assert all(name.replace(".", "[.]") in " ".join(commands[1]) for name in PRIMITIVES)


def test_every_program_of_the_scan_is_in_every_golden_image() -> None:
    table = load_table()
    for program in scans.PROGRAMS:
        assert program.package in BASE_IMAGE or table.everywhere(program.package), program.name
    ran = {"date", "find", "grep", *(argv[0] for _, argv in (*TEXTS, *ENVIRONMENTS))}
    assert {program.name for program in scans.PROGRAMS} == ran


# The real programs.


def real(argv: list[str]) -> subprocess.CompletedProcess[bytes]:
    found = shutil.which(argv[0], path="/usr/bin:/bin")
    assert found is not None
    return subprocess.run([found, *argv[1:]], capture_output=True, env=ENVIRONMENT, check=False)  # noqa: S603


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A few files, one of them with every word."""
    (tmp_path / "etc/deep").mkdir(parents=True)
    (tmp_path / "etc/deep/all").write_bytes(
        b"\x00\xff" + " ".join(WORDS).encode() + b"\nISO-8859 pg.stopped NGX-0011\n"
    )
    (tmp_path / "etc/clean").write_text("nothing to see: po-kus\n")
    return tmp_path


def found_in(said: subprocess.CompletedProcess[bytes], tree: Path) -> set[tuple[str, str]]:
    return {
        (one.place.removeprefix(f"{tree}/"), one.word) for one in scans._in_contents(said.stdout)
    }


def test_the_real_grep_finds_every_word_in_files_of_any_bytes(tree: Path) -> None:
    said = real(of_contents([str(tree)], ("/proc",)))
    assert (said.returncode, said.stderr) == (0, b"")
    assert found_in(said, tree) == {
        ("etc/deep/all", word) for word in (*WORDS[:-2], "AB1-042", "POTKA-123", "POTKA")
    }


def test_the_real_find_reads_no_pipe_no_link_below_a_place_and_nothing_put_away(
    tree: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    other = tmp_path_factory.mktemp("other")
    (other / "beside").write_text("potka")
    os.mkfifo(tree / "etc/pipe")
    (tree / "etc/link").symlink_to(other)
    (tree / "place").symlink_to(other)
    (tree / "etc/put").mkdir()
    (tree / "etc/put/away").write_text("potka")
    (tree / "etc/one").write_text("potka")
    with (tree / "etc/large").open("wb") as large:
        large.write(b"potka")
        large.truncate(scans.LARGEST + 1)
    with (tree / "etc/largest").open("wb") as largest:
        largest.write(b"pinka")
        largest.truncate(scans.LARGEST)
    (tree / "etc/deep/all").unlink()
    (tree / "etc/put.d/deep").mkdir(parents=True)
    (tree / "etc/put.d/deep/one.journal").write_text("potka")
    (tree / "etc/put.d/two.journal").mkdir()
    (tree / "etc/put.d/two.journal/note").write_text("potka")
    away = [str(tree / "etc/put"), str(tree / "etc/one"), str(tree / "etc/put.d/*.journal")]
    said = real(of_contents([str(tree / "etc"), str(tree / "place"), str(tree / "none")], away))
    # A place that is not there is the one thing that is said, and passed over.
    assert said.returncode == 1 and GONE.fullmatch(said.stderr), said.stderr
    assert found_in(said, tree) == {
        ("etc/largest", "pinka"),
        ("etc/put.d/two.journal/note", "potka"),
        ("place/beside", "potka"),
    }


def test_the_real_find_ends_with_1_when_nothing_is_found(tree: Path) -> None:
    (tree / "etc/deep/all").unlink()
    said = real(of_contents([str(tree)], ("/proc",)))
    assert (said.returncode, said.stdout, said.stderr) == (1, b"", b"")


def test_the_real_find_reads_what_changed_since_a_second(tree: Path) -> None:
    now = int(real(["date", "+%s"]).stdout)
    # By the time of the change, which a program cannot set back as it can the file's own.
    os.utime(tree / "etc/deep/all", (1, 1))
    for since, files in ((now - 100, {"etc/deep/all"}), (now + 100, set())):
        said = real(of_contents([str(tree)], ("/proc",), since=since))
        assert said.stderr == b"" and {place for place, _ in found_in(said, tree)} == files


def test_the_real_find_lists_the_names_with_a_word(tree: Path) -> None:
    for name in (
        "a-PoTkA-b",
        "x.disk.fill",
        "NGX-001.log",
        "ISO-8859",
        "new\nline-pinka",
        "\udcffpokus",
    ):
        (tree / "etc" / name).write_text("")
    (tree / "etc/current").symlink_to("/opt/Potka/none")
    (tree / "etc/other").symlink_to("/opt/none")
    (tree / "etc/pokus.d").mkdir()
    (tree / "etc/pokus.d/below").write_text("")
    (tree / "put/potka").mkdir(parents=True)
    said = real(of_names(str(tree), [str(tree / "put"), "/proc"]))
    assert (said.returncode, said.stderr) == (0, b"")
    found = scans._in_names(said.stdout)
    assert {one.place.removeprefix(f"{tree}/etc/") for one in found} == {
        "a-PoTkA-b",
        "x.disk.fill",
        "NGX-001.log",
        "new\nline-pinka",
        "\\xffpokus",
        "pokus.d",
        "current",
    }


def test_the_real_ps_shows_the_environment_of_a_process() -> None:
    marked = {"OTEL_RESOURCE_ATTRIBUTES": VALUE, "OTHER": "pokus-1"}
    with subprocess.Popen(["/usr/bin/cat"], stdin=subprocess.PIPE, env=marked) as one:
        try:
            for _ in range(100):
                said = real(list(dict(ENVIRONMENTS)["the processes' environments"]))
                lines = [one for one in said.stdout.splitlines() if one.endswith(b" OTHER=pokus-1")]
                if lines:
                    command_lines = real(list(dict(TEXTS)["the processes"])).stdout.splitlines()
                    break
                time.sleep(0.05)
        finally:
            one.communicate(b"")
    (line,) = lines
    assert said.returncode == 0 and b"OTEL_RESOURCE_ATTRIBUTES=" + VALUE.encode() in line
    assert words(without_handed(line, VALUE)) == {("platform_name", "pokus")}
    # The other list has each process's own name and its command line, and no more.
    assert [b"cat", b"/usr/bin/cat"] in [one.split() for one in command_lines]


def test_the_real_journalctl_takes_what_it_is_asked(tmp_path: Path) -> None:
    asked = list(dict(TEXTS)["the journal"])
    said = real([*asked, f"--directory={tmp_path}"])
    assert (said.returncode, said.stdout, said.stderr) == (0, b"", b"")
    assert real([*asked, f"--directory={tmp_path}", "--no-such-option"]).returncode == 1


def test_what_the_kernel_says_of_name_mounts_disks_and_interfaces_can_be_read() -> None:
    texts = dict(TEXTS)
    about = "the host's name, the mounts, the disks and the network's interfaces"
    said = real(list(texts[about]))
    assert said.returncode == 0 and said.stdout.startswith(f"{os.uname().nodename}\n".encode())
    lines = [one.split() for one in said.stdout.splitlines()]
    assert any(b"lo:" in one[:1] for one in lines) and any(b"/proc" in one[4:5] for one in lines)
    names = real(list(texts["the disks' names"]))
    assert names.returncode in (0, 1)
    assert not names.stderr or GONE.fullmatch(names.stderr), names.stderr


# The one exception.


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("OTEL_RESOURCE_ATTRIBUTES={}", ""),
        ("A=1 OTEL_RESOURCE_ATTRIBUTES={} B=2", "A=1  B=2"),
        ("OTEL_RESOURCE_ATTRIBUTES='{}'\n", "\n"),
        ('OTEL_RESOURCE_ATTRIBUTES="{}"\n', "\n"),
        ("OTEL_RESOURCE_ATTRIBUTES={0}\nOTEL_RESOURCE_ATTRIBUTES={0}\n", "\n\n"),
        # Another value, another variable, a part of a word, one quote: none is the exception.
        ("OTEL_RESOURCE_ATTRIBUTES={}x", None),
        ("OTEL_RESOURCE_ATTRIBUTES=x{}", None),
        ("MY_OTEL_RESOURCE_ATTRIBUTES={}", None),
        ("OTEL_RESOURCE_ATTRIBUTES='{}", None),
        ("OTEL_RESOURCE_ATTRIBUTES='{}\"", None),
        ("{}", None),
    ],
)
def test_only_the_variable_with_exactly_its_value_is_left_out(text: str, left: str | None) -> None:
    given = text.format(VALUE).encode()
    assert without_handed(given, VALUE) == (given if left is None else left.encode())
    # The value is no pattern.
    assert without_handed(b"OTEL_RESOURCE_ATTRIBUTES=aXb", "a.b") == b"OTEL_RESOURCE_ATTRIBUTES=aXb"


# The whole scan of a node.


@pytest.fixture
def lab() -> Iterator[tuple[Node, Scanned]]:
    fake, targets = run(programs=[one.name for one in scans.PROGRAMS])
    within = inside(fake, "web")
    within.mkdir("/var/lib/app")
    within.write("/etc/passwd", b"root:x:0:0::/root:/bin/sh\napp:x:9:9::/home/app:/bin/sh\n")
    yield targets.node("web"), Scanned(within)


def put(programs: Scanned, path: str, content: bytes = b"potka") -> None:
    """A file with CONTENT at PATH, with the directories it needs."""
    parent = ""
    for name in path.split("/")[1:-1]:
        parent += f"/{name}"
        if parent not in programs.within.nodes:
            programs.within.mkdir(parent)
    programs.within.write(path, content)


def scanned(node: Node, **more: Any) -> set[Match]:
    given: dict[str, Any] = {"readable": ("/data",), "value": VALUE, "virtual_machine": False}
    return scan(node, limit(), **{**given, **more})


def test_a_clean_node_has_no_word_and_is_asked_by_commands_with_a_limit(
    lab: tuple[Node, Scanned],
) -> None:
    node, programs = lab
    assert scanned(node) == set()
    assert len(programs.asked) == 2 + len(TEXTS) + len(ENVIRONMENTS)
    for execution in programs.within.executions:
        assert execution.argv[:2] == ("timeout", "--kill-after=2s")
        assert 1 <= int(execution.argv[2].removesuffix("s")) <= 60


@pytest.mark.parametrize("place", [*PLACES, "/data"])
def test_every_place_is_looked_at(lab: tuple[Node, Scanned], place: str) -> None:
    node, programs = lab
    put(programs, f"{place}/deep", b"a pg.stop b")
    assert scanned(node) == {Match(f"{place}/deep", "primitive_name", "pg.stop")}


def test_a_name_is_found_anywhere_and_a_content_elsewhere_only_when_it_changed(
    lab: tuple[Node, Scanned],
) -> None:
    node, programs = lab
    within = programs.within
    put(programs, "/var/lib/app/old")
    since = clock(node, limit())
    assert since.second == programs.second - 1
    put(programs, "/var/lib/app/new")
    within.mkdir("/var/lib/NGX-001")
    within.link("/var/lib/app/pokus", "old")
    within.link("/var/lib/app/other", "/opt/pinka/none")
    names = {
        Match("/var/lib/NGX-001", "scenario_id", "NGX-001"),
        Match("/var/lib/app/pokus", "platform_name", "pokus"),
        Match("/var/lib/app/other", "platform_name", "pinka"),
    }
    assert scanned(node) == names
    assert scanned(node, since=since.second) == {
        *names,
        Match("/var/lib/app/new", "platform_name", "potka"),
    }


@pytest.mark.parametrize(
    ("text", "place"),
    [
        *((one, "the journal") for one in ("journal", "writers", "command lines")),
        *zip(("processes", "mounts", "disks"), list(dict(TEXTS))[1:], strict=True),
        *zip(("environments", "environment"), dict(ENVIRONMENTS), strict=True),
    ],
)
def test_every_text_is_looked_at_and_the_variable_passes_in_an_environment_alone(
    lab: tuple[Node, Scanned], text: str, place: str
) -> None:
    node, programs = lab
    found = {Match(place, "platform_name", "potka")}
    programs.texts[text] = f"x OTEL_RESOURCE_ATTRIBUTES={VALUE} y".encode()
    assert scanned(node) == (set() if place in dict(ENVIRONMENTS) else found)
    programs.texts[text] = f"x {VALUE} y".encode()
    assert scanned(node) == found


def test_the_file_that_hands_the_variable_on_may_hold_it_and_nothing_else(
    lab: tuple[Node, Scanned],
) -> None:
    node, programs = lab
    handed = f"OTEL_RESOURCE_ATTRIBUTES={VALUE}\n".encode()
    for path in (HANDED, HANDED_IN_A_VM):
        put(programs, path, handed)
    # A container has the one file, and in it the other is a file like any.
    there = {Match(HANDED_IN_A_VM, "platform_name", "potka")}
    assert (scanned(node), scanned(node, virtual_machine=True)) == (there, set())
    put(programs, HANDED, handed + b"# pinka\n")
    assert scanned(node, virtual_machine=True) == {Match(HANDED, "platform_name", "pinka")}
    # The same text in any other file is found.
    put(programs, HANDED, handed)
    put(programs, "/etc/environment", handed)
    assert Match("/etc/environment", "platform_name", "potka") in scanned(node)


def test_what_is_no_file_is_not_read_as_one(lab: tuple[Node, Scanned]) -> None:
    node, programs = lab
    since = clock(node, limit())
    kernel = ("/proc/1", "/sys", "/dev/.incus-mounts", "/dev/.lxc/proc/1")
    for path in (*kernel, *NAMESPACES, "/run/log/journal/ab", "/var/log/journal"):
        put(programs, f"{path}/system.journal")
    put(programs, "/var/log/journal/ab/user-1000.journal~")
    assert scanned(node) == scanned(node, since=since.second) == set()
    # What cannot be read there has a name all the same.
    put(programs, f"{NAMESPACES[0]}/potka")
    assert scanned(node) == {Match(f"{NAMESPACES[0]}/potka", "platform_name", "potka")}


@pytest.mark.parametrize(
    "path",
    [
        "/var/log/journal/note.txt",
        "/var/log/journal/ab.journal/note",
        "/run/log/journal/ab/note",
        "/var/lib/docker/containers/ab/ab-json.log",
    ],
)
def test_a_file_beside_the_journal_s_own_and_what_a_container_wrote_are_read(
    lab: tuple[Node, Scanned], path: str
) -> None:
    node, programs = lab
    put(programs, path)
    # It was there before the node was looked at first, and nothing changed it since.
    since = clock(node, limit())
    found = {Match(path, "platform_name", "potka")}
    assert scanned(node) == scanned(node, since=since.second) == found


FIRST_WORDS = [
    ("find", "-P"),
    ("find", "-H"),
    *((argv[0], argv[1]) for _, argv in (*TEXTS, *ENVIRONMENTS)),
]


@pytest.mark.parametrize("command", FIRST_WORDS)
@pytest.mark.parametrize("how", ["status", "stderr", "much"])
def test_a_command_that_did_not_look_at_everything_is_a_refusal(
    lab: tuple[Node, Scanned], command: tuple[str, str], how: str
) -> None:
    node, programs = lab
    ended, reason = {
        "status": (Ended(2), "command_failed"),
        "stderr": (Ended(0, b"", b"find: '/etc/x': Permission denied\n"), "command_failed"),
        "much": (Ended(0, b"x" * (1024 * 1024 + 1)), "unexpected_output"),
    }[how]
    programs.ends[command] = ended
    with pytest.raises(Refusal) as refused:
        scanned(node)
    assert (refused.value.reason, refused.value.program) == (reason, command[0])


@pytest.mark.parametrize("program", ["journalctl", "ps", "systemctl", "cat"])
def test_only_find_may_end_with_1(lab: tuple[Node, Scanned], program: str) -> None:
    node, programs = lab
    programs.ends[next(one for one in FIRST_WORDS if one[0] == program)] = Ended(1)
    with pytest.raises(Refusal, match="command_failed"):
        scanned(node)


def test_a_file_that_is_gone_when_its_turn_comes_is_passed_over(lab: tuple[Node, Scanned]) -> None:
    node, programs = lab
    for name in ("a", "b"):
        put(programs, f"/run/{name}")
    programs.gone.add("/run/a")
    assert scanned(node) == {Match("/run/b", "platform_name", "potka")}


@pytest.mark.parametrize("command", ["grep", "cat"])
def test_a_program_that_find_could_not_start_is_a_refusal(
    lab: tuple[Node, Scanned], tmp_path: Path, command: str
) -> None:
    (tmp_path / "find").symlink_to("/usr/bin/find")
    (tmp_path / "x").write_text("potka")
    argv = of_contents([str(tmp_path)], ("/proc",))
    argv = [command if one == "grep" else one for one in argv]
    alone = {**ENVIRONMENT, "PATH": str(tmp_path)}
    said = subprocess.run(["/usr/bin/find", *argv[1:]], capture_output=True, env=alone, check=False)  # noqa: S603
    assert said.returncode == 1 and said.stderr.endswith(b"No such file or directory\n")
    node, programs = lab
    first = ("find", "-H") if command == "grep" else ("find", "/sys/devices/virtual/block")
    programs.ends[first] = Ended(1, b"", said.stderr)
    with pytest.raises(Refusal, match="command_failed"):
        scanned(node)


@pytest.mark.parametrize("said", [b"/etc/x", b"/etc/x\0potka", b"potka\n"])
def test_an_answer_of_another_form_is_a_refusal(lab: tuple[Node, Scanned], said: bytes) -> None:
    node, programs = lab
    programs.ends[("find", "-H")] = Ended(0, said)
    with pytest.raises(Refusal, match="unexpected_output"):
        scanned(node)
    for names in (b"/etc/x", b"/etc/x\0", b"/etc/x\0\0/etc/y\0"):
        programs.ends = {("find", "-P"): Ended(0, names)}
        with pytest.raises(Refusal, match="unexpected_output"):
            scanned(node)
    programs.ends = {("date", "+%s"): Ended(0, b"now\n")}
    with pytest.raises(Refusal, match="unexpected_output"):
        clock(node, limit())


def test_a_megabyte_of_matches_is_read_in_a_moment() -> None:
    began = time.monotonic()
    assert len(scans._in_contents(b"/etc/x\0A-000\n" * 80_000)) == 1
    assert time.monotonic() - began < 5


def test_the_file_that_hands_the_variable_on_is_a_few_lines(lab: tuple[Node, Scanned]) -> None:
    node, programs = lab
    put(programs, HANDED, b"x" * MOST_HANDED)
    assert scanned(node) == set()
    put(programs, HANDED, b"x" * (MOST_HANDED + 1))
    with pytest.raises(Refusal, match="unexpected_output"):
        scanned(node)


@pytest.mark.parametrize(
    ("second", "here", "since"),
    [
        (1060, 60.0, 1000),
        (1058, 60.0, 1000),
        (1057, 60.0, 997),
        (900, 60.5, 839),
        (5000, 60.0, 1000),
    ],
)
def test_a_node_s_clock_that_was_set_back_makes_the_time_that_is_looked_at_earlier(
    second: int, here: float, since: int
) -> None:
    assert set_back(Since(1000, 0.0), Since(second, here)).second == since


def test_a_node_s_scan_has_a_minute_of_the_phase_s_time(lab: tuple[Node, Scanned]) -> None:
    node, programs = lab
    at = [0.0]
    long = Limit(3600, threading.Event(), lambda: at[0])
    given: dict[str, Any] = {"readable": (), "value": VALUE, "virtual_machine": False}

    def slow(*_: Any) -> None:
        at[0] += 25

    programs.within.answer(slow)
    with pytest.raises(Over) as over:
        scan(node, long, **given)
    assert over.value.cause == "timeout" and long.over() is None
    limits = [int(one.argv[2].removesuffix("s")) for one in programs.within.executions]
    assert limits == [60, 35, 10]


def test_no_file_is_read_when_the_time_is_over(lab: tuple[Node, Scanned]) -> None:
    node, programs = lab
    at = [0.0]

    def last(_: Any, execution: Any) -> None:
        if "/sys/devices/virtual/block" in execution.argv:
            at[0] = 61

    programs.within.answer(last)
    with pytest.raises(Over):
        scan(
            node,
            Limit(3600, threading.Event(), lambda: at[0]),
            readable=(),
            value=VALUE,
            virtual_machine=False,
        )


# The shell histories.


def test_every_history_of_every_home_is_listed(lab: tuple[Node, Scanned]) -> None:
    node, programs = lab
    within = programs.within
    assert histories(node, limit()) == []
    for home in ("/root", "/home/app"):
        for one in HISTORIES:
            put(programs, f"{home}/{one}", b"ls\n")
    del within.nodes["/root/.bash_history"]
    within.link("/root/.bash_history", "/dev/null")
    put(programs, "/root/.profile", b"")
    put(programs, "/srv/.bash_history", b"")
    found = histories(node, limit())
    assert sorted(found) == sorted(
        f"{home}/{one}" for home in ("/root", "/home/app") for one in HISTORIES
    )
    within.nodes["/root/.zsh_history"].kind = "directory"
    assert "/root/.zsh_history" not in histories(node, limit())


def test_the_homes_of_many_users_are_all_looked_at(lab: tuple[Node, Scanned]) -> None:
    node, programs = lab
    users = [f"u{number}" for number in range(AT_ONCE // len(HISTORIES) * 2 + 2)]
    lines = "".join(f"{one}:x:9:9::/home/{one}:/bin/sh\n" for one in users)
    programs.within.write("/etc/passwd", lines.encode())
    wanted = [f"/home/{one}/.bash_history" for one in users]
    for path in wanted:
        put(programs, path)
    assert sorted(histories(node, limit())) == sorted(wanted)


def test_an_odd_list_of_histories_is_a_refusal(lab: tuple[Node, Scanned]) -> None:
    node, programs = lab
    for said in (b"/etc/passwd\0", b"/root/.bash_history"):
        programs.ends[("find", "-P")] = Ended(0, said)
        with pytest.raises(Refusal, match="unexpected_output"):
            histories(node, limit())


def test_the_patterns_are_read_by_the_stand_in_as_by_the_real_programs(tree: Path) -> None:
    argv = of_contents(["/"], ("/proc",))
    pattern = argv[argv.index("-e") + 1]
    text = (tree / "etc/deep/all").read_bytes()
    said = real(of_contents([str(tree)], ("/proc",))).stdout.splitlines()
    assert [line.rpartition(b"\0")[2] for line in said] == Scanned._grepped(pattern, text)
