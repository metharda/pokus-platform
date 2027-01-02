"""The trees of a node: what is captured, its bounds, and the two probes that compare."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from potka_incus import client as incus
from potka_incus.fake import FakeIncus
from potka_incus.inside import Ended, Execution, Inside
from potka_primitives import trees
from potka_primitives.base import Requires, Verdict
from potka_primitives.context import KEEP, Targets
from potka_primitives.errors import Refusal, TargetFailure, UnknownNode
from potka_primitives.trees import Entry, FileUnchanged, Integrity, capture
from potka_testing.target_trees import Trees
from potka_testing.targets import INSTANCES, Clock, inside, run, state
from pydantic import ValidationError

MARK = "zqmarked"
APP = f"/srv/{MARK}"
CONF = f"{APP}/app.conf"


def lab() -> tuple[FakeIncus, Targets, Inside, Trees]:
    """The node web with a small tree, and its programs."""
    fake, targets = run(programs=("find", "realpath"))
    within = inside(fake, "web")
    within.mkdir(f"{APP}/sub", uid=33, gid=34, mode=0o2750)
    within.mkdir(APP)
    within.write(CONF, b"workers = 2\n", uid=1, gid=2, mode=0o640)
    within.write(f"{APP}/sub/empty", b"")
    within.link(f"{APP}/sub/link", "../app.conf")
    return fake, targets, within, Trees(within)


def sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def captured(targets: Targets, *paths: str) -> Targets:
    """The nodes with what lies at PATHS of web now."""
    return targets.with_baseline(capture(targets, {"web": paths}))


def integrity(targets: Targets, *paths: str) -> Verdict:
    return Integrity().run(targets, Integrity.parameters({"node": "web", "paths": list(paths)}))


def unchanged(targets: Targets, path: str = CONF) -> Verdict:
    return FileUnchanged().run(targets, FileUnchanged.parameters({"node": "web", "path": path}))


def refused(call: Callable[[], Any], reason: str) -> None:
    with pytest.raises(Refusal) as failed:
        call()
    assert str(failed.value) == reason
    assert failed.value.__cause__ is None and failed.value.__context__ is None
    assert MARK not in f"{failed.value!r} {vars(failed.value)}"


def test_a_listing_that_has_begun_when_the_time_is_over_runs_two_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, targets, within, _ = lab()
    targets = captured(targets, APP)
    times = iter([0.0, 0.0])
    monkeypatch.setattr(trees, "monotonic", lambda: next(times, 1e6))
    before = len(within.executions)
    assert integrity(targets, APP).reason == "timed_out"
    assert len(within.executions) - before == 2
    assert Integrity().longest(Integrity.parameters({"node": "web", "paths": [APP]})) == 60 + 2 * 12


def test_a_tree_is_every_entry_with_what_it_is_and_no_time() -> None:
    fake, targets, within, programs = lab()
    within.write(f"{APP}/pipe", b"")
    programs.others[f"{APP}/pipe"] = "p"
    held = state(fake, "web")
    found = capture(targets, {"web": [APP, CONF], "db": []})
    assert found["db"] == {} and set(found["web"]) == {APP, CONF}
    conf = Entry("file", 0o640, 1, 2, size=12, sha256=sha(b"workers = 2\n"))
    assert found["web"][CONF] == {"": conf}
    assert found["web"][APP] == {
        "": Entry("directory", 0o755, 0, 0),
        "app.conf": conf,
        "pipe": Entry("pipe", 0o644, 0, 0),
        "sub": Entry("directory", 0o2750, 33, 34),
        "sub/empty": Entry("file", 0o644, 0, 0, size=0, sha256=sha(b"")),
        "sub/link": Entry("link", 0o777, 0, 0, target="../app.conf"),
    }
    assert state(fake, "web") == held
    # Each command has a limit, and none runs a program the probes do not name.
    assert Integrity.requires == FileUnchanged.requires == Requires((trees.FIND,))
    assert {one.argv[:4] for one in within.executions} == {
        ("timeout", "--kill-after=2s", "10s", "find")
    }
    with pytest.raises(UnknownNode):
        capture(targets, {"other": [APP]})
    with pytest.raises(UnknownNode):
        targets.with_baseline({"other": {}})
    # A node that is not named keeps what it has, and nobody changes it from outside.
    given = {APP: {"": Entry("directory", 0o755, 0, 0)}}
    both = targets.with_baseline({"web": given}).with_baseline({"db": {}})
    given.clear()
    assert both.node("web").baseline(APP) == {"": Entry("directory", 0o755, 0, 0)}


def test_no_link_is_followed_and_nothing_but_a_file_is_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, targets, within, programs = lab()
    within.write(f"{APP}/pipe", b"")
    programs.others[f"{APP}/pipe"] = "p"
    within.link(f"{APP}/out", "/etc")
    within.link("/srv/way", APP)
    opened: list[tuple[str, int | None]] = []
    read = incus.Incus.read_file

    def reads(self: Any, name: str, path: str, *, most: int | None = None) -> Any:
        opened.append((path, most))
        return read(self, name, path, most=most)

    monkeypatch.setattr(incus.Incus, "read_file", reads)
    found = capture(targets, {"web": [APP, "/srv/way"]})["web"]
    # A file is read to its size and one byte more; a path that is a link is that link.
    assert opened == [(CONF, 13), (f"{APP}/sub/empty", 1)]
    assert found[APP]["out"] == Entry("link", 0o777, 0, 0, target="/etc")
    assert found["/srv/way"] == {"": Entry("link", 0o777, 0, 0, target=APP)}
    # What is reached through a link is not there.
    refused(lambda: capture(targets, {"web": ["/srv/way/app.conf"]}), "file_not_found")
    for gone in (f"{APP}/none", f"{APP}/none/below", f"{CONF}/below"):
        refused(partial(capture, targets, {"web": [gone]}), "file_not_found")


def test_the_bounds_hold_for_all_paths_together(monkeypatch: pytest.MonkeyPatch) -> None:
    _, targets, within, _ = lab()
    within.write("/srv/other", b"x" * 20)

    def tree(*paths: str) -> Any:
        return lambda: capture(targets, {"web": paths})

    whole = (APP, "/srv/other")
    assert (trees.MOST_ENTRIES, trees.MOST_IN_A_FILE, trees.MOST_IN_ALL) == (
        5000,
        16 * 1024**2,
        64 * 1024**2,
    )
    for name, fits in (("MOST_ENTRIES", 6), ("MOST_IN_ALL", 32), ("MOST_IN_A_FILE", 20)):
        with monkeypatch.context() as patched:
            patched.setattr(trees, name, fits)
            tree(*whole)()
            patched.setattr(trees, name, fits - 1)
            refused(tree(*whole), "tree_too_large")
            tree(APP)()
    # A listing larger than what is kept of a command's output.
    within.answer(lambda _, asked: Ended(0, b"x" * (KEEP + 1)) if "-xdev" in asked.argv else None)
    refused(tree(APP), "tree_too_large")


@pytest.mark.parametrize("name", [b"a\nb", b"caf\xe9", b"\x07", b"a\xc2\x85"])
def test_a_name_that_is_no_text_is_not_captured(name: bytes) -> None:
    _, targets, within, _ = lab()
    said = b"d 755 0 0 4096 \0\0" + b"p 644 0 0 0 " + name + b"\0\0"
    within.answer(lambda _, asked: Ended(0, said) if "-xdev" in asked.argv else None)
    refused(lambda: capture(targets, {"web": [APP]}), "name_not_text")


def changing(within: Inside, change: Callable[[int], None]) -> list[int]:
    """Call CHANGE after each listing with its number; the list counts the listings."""
    seen: list[int] = []

    def listed(_: Inside, asked: Execution) -> Ended | None:
        if "-xdev" not in asked.argv or asked.argv[0] != "timeout":
            return None
        within._answers.remove(listed)
        ended = within.run(asked)
        within.executions.pop()
        within._answers.append(listed)
        seen.append(len(seen) + 1)
        change(seen[-1])
        return ended

    within.answer(listed)
    return seen


@pytest.mark.parametrize("tries", [2, 3, 4])
@pytest.mark.parametrize("how", ["gone", "grown", "shrunk", "link", "lost"])
def test_a_tree_that_changes_while_it_is_read_is_read_again(
    how: str, tries: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, targets, within, programs = lab()
    # Each try has the whole bound again.
    monkeypatch.setattr(trees, "MOST_ENTRIES", 5)

    def disturb(count: int) -> None:
        programs.lost = {CONF} if how == "lost" and count + 1 < tries else set()
        if count >= tries or how == "lost":
            return
        if how in ("gone", "link"):
            within.delete(CONF)
        if how == "link":
            within.link(CONF, "sub/empty")
        elif how != "gone":
            within.write(CONF, b"x" * (20 if how == "grown" else 2))

    disturb(0)
    seen = changing(within, disturb)
    # Each look finds the file whole; what was done to it came after the one before.
    within.answer(lambda _, asked: restore(within) if "-xdev" not in asked.argv else None)
    if tries > 3:
        refused(lambda: capture(targets, {"web": [APP]}), "tree_changes")
        assert seen == [1, 2, 3]
    else:
        assert capture(targets, {"web": [APP]})["web"][APP]["app.conf"].size == 7
        # And once more after the last file was read.
        assert len(seen) == tries + 1


def restore(within: Inside) -> None:
    within.nodes.pop(CONF, None)
    within.write(CONF, b"settled")


@pytest.mark.parametrize(
    "change",
    [
        lambda within, count: within.write(f"{APP}/sub/new{count}", b""),
        lambda within, count: within.delete(f"{APP}/sub/link") if count == 1 else None,
        lambda within, count: setattr(within.nodes[CONF], "mode", count),
        lambda within, count: setattr(within.nodes[f"{APP}/sub"], "uid", count),
    ],
)
def test_what_changes_beside_the_files_while_they_are_read_is_seen_too(
    change: Callable[[Inside, int], None],
) -> None:
    # Once, after the first listing: the tree that is given is the one that stayed.
    _, targets, within, _ = lab()
    seen = changing(within, lambda count: change(within, count) if count == 1 else None)
    given = capture(targets, {"web": [APP]})
    assert len(seen) == 4 and given == capture(targets, {"web": [APP]})


def test_a_tree_that_is_never_twice_the_same_is_refused() -> None:
    _, targets, within, _ = lab()
    seen = changing(within, lambda count: setattr(within.nodes[CONF], "mode", count))
    refused(lambda: capture(targets, {"web": [APP]}), "tree_changes")
    assert len(seen) == 6
    # One that has grown past what a listing may hold by the second look is no other case.
    _, targets, within, _ = lab()
    looks = iter([False, True] * 3)
    within.answer(
        lambda _, asked: (
            Ended(0, b"x" * (KEEP + 1)) if "-xdev" in asked.argv and next(looks) else None
        )
    )
    refused(lambda: capture(targets, {"web": [APP]}), "tree_changes")


def test_a_capture_ends_at_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    _, targets, _, _ = lab()
    # Looked at before the listing, each of the two files and the second listing.
    for looks in ([10.0], [5.0, 10.0], [5.0, 5.0, 10.0], [5.0, 5.0, 9.9, 10.0]):
        now = iter(looks)
        monkeypatch.setattr(trees, "monotonic", partial(next, now))
        refused(lambda: capture(targets, {"web": [APP]}, until=10.0), "timed_out")
        assert next(now, None) is None
    now = iter([5.0, 5.0, 5.0, 9.9])
    monkeypatch.setattr(trees, "monotonic", partial(next, now))
    capture(targets, {"web": [APP]}, until=10.0)


@pytest.mark.parametrize(
    "ended",
    [
        Ended(0, b"d 755 0 0 4096 \0"),
        Ended(0, b"d 755 0 0 4096 \0\0x"),
        Ended(0, b"D 755 0 0 4096 \0\0"),
        Ended(0, b"d 855 0 0 4096 \0\0"),
        Ended(0, b"d 755 root 0 4096 \0\0"),
    ],
)
def test_a_listing_of_another_form_is_not_read(ended: Ended) -> None:
    _, targets, within, _ = lab()
    held = captured(targets, APP)
    within.answer(lambda _, asked: ended if "-xdev" in asked.argv else None)
    refused(lambda: capture(targets, {"web": [APP]}), "unexpected_output")
    assert integrity(held, APP) == Verdict("error", "unexpected_output")


@pytest.mark.parametrize(
    ("status", "said"),
    [
        (1, b"find: '/srv/x': Permission denied\n"),
        (1, b"find: '/a': No such file or directory\nfind: '/b': Input/output error\n"),
        (1, b""),
        (2, b"find: '/a': No such file or directory\n"),
    ],
)
def test_a_find_that_fails_says_nothing_of_the_tree(status: int, said: bytes) -> None:
    _, targets, within, _ = lab()
    held = captured(targets, APP)
    failed = Ended(status, b"d 755 0 0 4096 \0\0", said)
    within.answer(lambda _, asked: failed if "-xdev" in asked.argv else None)
    refused(lambda: capture(targets, {"web": [APP]}), "command_failed")
    assert integrity(held, APP) == Verdict("error", "command_failed")
    assert unchanged(captured_file(held)) == Verdict("error", "command_failed")


def captured_file(targets: Targets) -> Targets:
    """The nodes with an entry for CONF that no listing is needed for."""
    return targets.with_baseline(
        {"web": {CONF: {"": Entry("file", 0o640, 1, 2, size=1, sha256=sha(b"x"))}}}
    )


def test_what_is_as_it_was_passes_and_leaves_no_name_in_the_verdict() -> None:
    fake, targets, within, _ = lab()
    held = captured(targets, APP, "/etc")
    before = state(fake, "web")
    none = {"added": 0, "changed": 0, "removed": 0}
    verdict = integrity(held, APP, "/etc")
    assert verdict == Verdict("passed", None, none) and MARK not in repr(verdict)
    assert verdict.raw.endswith(b'{"added": [], "changed": [], "removed": []}')
    # Without its text again, as a restart or a repair that puts it back leaves it.
    within.write(CONF, b"other")
    within.write(CONF, b"workers = 2\n")
    assert integrity(held, APP) == Verdict("passed", None, none)
    assert unchanged(captured(targets, CONF)) == Verdict("passed", None, {"state": "unchanged"})
    # For a file nothing below its path is listed, whatever is there now.
    assert within.executions[-1].argv[3:8] == ("find", "-P", CONF, "-maxdepth", "0")
    assert state(fake, "web") == before


def write(path: str, content: bytes = b"x", **more: Any) -> Callable[[Inside], None]:
    def change(within: Inside) -> None:
        within.nodes.pop(path, None)
        within.write(path, content, **more)

    return change


def attribute(path: str, name: str, value: object) -> Callable[[Inside], None]:
    return lambda within: setattr(within.nodes[path], name, value)


CONTENT = b"workers = 2\n"
AS_IT_WAS: dict[str, Any] = {"uid": 1, "gid": 2, "mode": 0o640}


@pytest.mark.parametrize(
    ("change", "how", "name", "alone"),
    [
        # The same size and owner, another content; another size; the same content elsewhere.
        (write(CONF, b"workers = 3\n", **AS_IT_WAS), "changed", "app.conf", "changed"),
        (write(CONF, b"workers = 22\n", **AS_IT_WAS), "changed", "app.conf", "changed"),
        (attribute(CONF, "mode", 0o644), "changed", "app.conf", "changed"),
        (attribute(CONF, "uid", 0), "changed", "app.conf", "changed"),
        (attribute(CONF, "gid", 0), "changed", "app.conf", "changed"),
        (attribute(f"{APP}/sub", "mode", 0o750), "changed", "sub", "unchanged"),
        (attribute(f"{APP}/sub/link", "content", b"/app.conf"), "changed", "sub/link", "unchanged"),
        (attribute(APP, "uid", 5), "changed", "", "unchanged"),
        (lambda within: within.delete(CONF), "removed", "app.conf", "absent"),
        (lambda within: within.delete(f"{APP}/sub/link"), "removed", "sub/link", "unchanged"),
        (write(f"{APP}/new"), "added", "new", "unchanged"),
        (lambda within: within.mkdir(f"{APP}/.git"), "added", ".git", "unchanged"),
    ],
)
def test_each_difference_fails_and_is_counted_by_its_kind(
    change: Callable[[Inside], None], how: str, name: str, alone: str
) -> None:
    _, targets, within, _ = lab()
    held = captured(targets, APP, CONF)
    change(within)
    verdict = integrity(held, APP)
    counts = {"added": 0, "changed": 0, "removed": 0} | {how: 1}
    assert verdict == Verdict("failed", None, counts) and MARK not in repr(verdict)
    # The names go beside the verdict.
    names = json.loads(verdict.raw.rsplit(b"\0", 1)[-1])
    path = f"{APP}/{name}" if name else APP
    assert names == {"added": [], "changed": [], "removed": []} | {how: [path]}
    outcome = "passed" if alone == "unchanged" else "failed"
    assert unchanged(held) == Verdict(outcome, None, {"state": alone})  # type: ignore[arg-type]


def test_a_file_that_is_a_link_now_or_lies_behind_one_is_not_the_file() -> None:
    _, targets, within, _ = lab()
    held = captured(targets, APP, CONF)
    within.write("/srv/same", CONTENT, **AS_IT_WAS)
    within.delete(CONF)
    within.link(CONF, "/srv/same")
    assert unchanged(held) == Verdict("failed", None, {"state": "changed"})
    assert integrity(held, APP).facts == {"added": 0, "changed": 1, "removed": 0}
    # The directory is a link to a tree that is the same: nothing is at the path itself.
    _, targets, within, _ = lab()
    held = captured(targets, APP, CONF)
    for path in [one for one in within.nodes if one.startswith(APP)]:
        within.nodes[path.replace(MARK, "moved", 1)] = within.nodes.pop(path)
    within.link(APP, "/srv/moved")
    assert unchanged(held) == Verdict("failed", None, {"state": "absent"})
    assert integrity(held, APP).facts == {"added": 0, "changed": 1, "removed": 4}
    # The path's directory is gone altogether.
    within.nodes = {path: node for path, node in within.nodes.items() if "/srv" not in path}
    assert unchanged(held) == Verdict("failed", None, {"state": "absent"})
    assert integrity(held, APP).facts == {"added": 0, "changed": 0, "removed": 5}


@pytest.mark.parametrize(
    ("change", "how", "alone"),
    [
        (lambda within: within.delete(CONF), "removed", "absent"),
        (lambda within: within.write(CONF, b"more than was there"), "changed", "changed"),
        (lambda within: within.write(CONF, b""), "changed", "changed"),
    ],
)
def test_what_changes_while_it_is_compared_is_a_difference(
    change: Callable[[Inside], None], how: str, alone: str
) -> None:
    for probe in (integrity, unchanged):
        _, targets, within, _ = lab()
        held = captured(targets, APP, CONF)
        changing(within, partial(after, change, within))
        if probe is integrity:
            assert integrity(held, APP).facts == {"added": 0, "changed": 0, "removed": 0, how: 1}
        else:
            assert unchanged(held) == Verdict("failed", None, {"state": alone})


def after(change: Callable[[Inside], None], within: Inside, _: int) -> None:
    change(within)


@pytest.mark.parametrize("link", [b"/srv/a\nb", b"/srv/caf\xe9", b"/srv/" + b"x" * 300, b"app/x"])
@pytest.mark.parametrize("above", [APP, "/srv"])
def test_wherever_a_link_above_a_path_leads_the_path_is_gone(link: bytes, above: str) -> None:
    _, targets, within, _ = lab()
    held = captured(targets, CONF)
    for path in [one for one in within.nodes if one == above or one.startswith(f"{above}/")]:
        del within.nodes[path]
    within.link(above, "x")
    within.nodes[above].content = link
    assert unchanged(held) == Verdict("failed", None, {"state": "absent"})
    assert integrity(held, CONF) == Verdict(
        "failed", None, {"added": 0, "changed": 0, "removed": 1}
    )


def test_a_path_below_what_is_no_directory_any_more_is_gone() -> None:
    _, targets, within, _ = lab()
    deep = f"{APP}/sub/empty"
    held = captured(targets, deep)
    gone = Verdict("failed", None, {"added": 0, "changed": 0, "removed": 1})
    # The directory just above, and one further up; and by the time of the listing only.
    for above in (f"{APP}/sub", APP):
        for path in [one for one in within.nodes if one == above or one.startswith(f"{above}/")]:
            del within.nodes[path]
        within.write(above, b"")
        assert unchanged(held, deep) == Verdict("failed", None, {"state": "absent"})
        assert integrity(held, deep) == gone
    said = f"find: '{deep}': Not a directory\n".encode()
    within.answer(lambda _, asked: Ended(1, b"", said) if "-xdev" in asked.argv else None)
    within.answer(lambda _, asked: None if "-xdev" in asked.argv else Ended(0, b"d\0" * 3))
    assert integrity(held, deep) == gone


@pytest.mark.parametrize(
    ("ended", "reason"),
    [
        (Ended(0, b"d\0"), "unexpected_output"),
        (Ended(0, b"d\0" * 3), "unexpected_output"),
        (Ended(0, b"d\0d\0x"), "unexpected_output"),
        (Ended(0, b"d\0U\0"), "unexpected_output"),
        (Ended(1, b"d\0", b"find: '/srv': Input/output error\n"), "command_failed"),
        (Ended(2, b"l\0"), "command_failed"),
        (Ended(137, b""), "command_failed"),
    ],
)
def test_what_is_not_learnt_of_the_directories_above_is_no_answer(
    ended: Ended, reason: str
) -> None:
    _, targets, within, _ = lab()
    held = captured(targets, CONF)
    within.answer(lambda _, asked: ended if "-xdev" not in asked.argv else None)
    assert integrity(held, CONF) == unchanged(held) == Verdict("error", reason)


def test_a_tree_that_has_grown_past_every_bound_differs() -> None:
    _, targets, within, _ = lab()
    held = captured(targets, APP)
    # A name that is no text is one that was not there.
    said = b"f 644 0 0 1 caf\xe9\0\0"
    within.answer(lambda _, asked: Ended(0, said) if "-xdev" in asked.argv else None)
    verdict = integrity(held, APP)
    assert verdict.facts == {"added": 1, "changed": 0, "removed": 5}
    assert b"caf\\udce9" in verdict.raw
    within.answer(lambda _, asked: Ended(0, b"x" * (KEEP + 1)) if "-xdev" in asked.argv else None)
    assert integrity(held, APP) == Verdict("failed", None, {"too_large": 1})
    # However long the listing took.
    clock = Clock()
    fake, targets = run(programs=("find",), clock=clock)
    within = inside(fake, "web")
    within.mkdir(APP)
    Trees(within)
    held = captured(targets, APP)

    def endless(_: Inside, asked: Execution) -> Ended | None:
        if "-xdev" not in asked.argv:
            return None
        clock.now += 10
        return Ended(124, b"x" * (KEEP + 1))

    within.answer(endless)
    assert integrity(held, APP) == Verdict("failed", None, {"too_large": 1})


def test_what_lies_on_another_file_system_is_not_compared() -> None:
    _, targets, within, programs = lab()
    programs.mounts.add(f"{APP}/sub")
    held = captured(targets, APP)
    within.write(f"{APP}/sub/new", b"x")
    assert integrity(held, APP).outcome == "passed"
    # The directory itself is.
    within.nodes[f"{APP}/sub"].uid = 0
    assert integrity(held, APP).outcome == "failed"


def test_without_a_baseline_nothing_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, targets, within, _ = lab()
    held = captured(targets, APP)
    within.executions.clear()
    for asked in (targets, held):
        assert integrity(asked, "/etc", APP) == Verdict("error", "no_baseline")
        assert unchanged(asked) == Verdict("error", "no_baseline")
    assert within.executions == []
    # A path that was no regular file to begin with is no file to compare.
    assert unchanged(held, APP) == Verdict("error", "not_a_regular_file")
    # What Incus fails to do is no verdict.
    files = f"/1.0/instances/{INSTANCES['web']}/files"
    with fake.refusing("GET", files, 500, MARK), pytest.raises(TargetFailure) as failed:
        integrity(held, APP)
    assert str(failed.value) == "incus_error" and failed.value.__context__ is None
    # The comparison of all paths has sixty seconds, looked at before each listing and file.
    for looks in ([0.0, 60.0], [0.0, 59.9, 60.0], [0.0, 59.9, 59.9, 60.0]):
        now = iter(looks)
        monkeypatch.setattr(trees, "monotonic", partial(next, now))
        assert integrity(held, APP) == Verdict("error", "timed_out")
        assert next(now, None) is None


@pytest.mark.parametrize(
    "paths",
    [
        [],
        ["/srv/a"] * 2,
        ["/srv/a", "/srv/a/b"],
        ["/srv/a/b", "/srv/a"],
        [f"/srv/{number}" for number in range(17)],
        ["/"],
        ["/proc/1"],
        ["srv"],
        ["/srv/a b"],
        ["/root"],
        ["/root/.bashrc"],
        ["/home"],
        ["/home/app/x"],
        "/srv/a",
    ],
)
def test_the_paths_lie_apart_and_in_no_home(paths: Any) -> None:
    with pytest.raises(ValidationError):
        Integrity.parameters({"node": "web", "paths": paths})
    if isinstance(paths, list) and len(paths) == 1:
        with pytest.raises(ValidationError):
            FileUnchanged.parameters({"node": "web", "path": paths[0]})
    fits: Any = {"node": "web", "paths": ["/srv/a", "/srv/ab", "/homes", "/rootfs"]}
    params = Integrity.parameters(fits)
    assert Integrity().compared(params) == params.paths == tuple(fits["paths"])
    said = (
        Integrity().describe(params),
        FileUnchanged().describe(FileUnchanged.parameters({"node": "web", "path": "/srv/a"})),
    )
    assert all(one.endswith(".") and " web " in one for one in said)


def test_the_stand_in_s_programs_answer_as_the_real_ones(tmp_path: Path) -> None:
    """The same tree, once on this machine and once in the stand-in."""
    root = tmp_path.resolve() / "tree"
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "file").write_bytes(b"four")
    (root / "a" / "b" / "empty").touch(mode=0o600)
    (root / "a" / "up").symlink_to("../a/file")
    (root / "a" / "out").symlink_to("/nowhere/at/all")
    (root / "a" / "dir").symlink_to("b")
    os.mkfifo(root / "a" / "pipe")
    within = Inside()
    programs = Trees(within)
    within.mkdir(str(root))
    for path in sorted(root.rglob("*")):
        said = path.lstat()
        name = str(path)
        owner: dict[str, Any] = {"uid": said.st_uid, "gid": said.st_gid}
        if path.is_symlink():
            within.link(name, str(path.readlink()))
            within.nodes[name].uid, within.nodes[name].gid = said.st_uid, said.st_gid
        elif path.is_dir():
            within.mkdir(name, mode=said.st_mode & 0o7777, **owner)
        else:
            content = path.read_bytes() if path.is_file() else b""
            within.write(name, content, mode=said.st_mode & 0o7777, **owner)
            if not path.is_file():
                programs.others[name] = "p"
    top, none = str(root / "a"), str(root / "none")
    listing = ["-xdev", "-printf", trees._FORMAT]
    links = ["-type", "l", "-print0"]
    kinds = ["-maxdepth", "0", "-printf", trees._KINDS]
    for argv in (
        ["find", "-P", top, *listing],
        ["find", "-P", top, "-maxdepth", "0", *listing],
        ["find", "-P", f"{top}/up", *listing],
        ["find", "-P", f"{top}/dir/empty", *listing],
        ["find", "-P", f"{top}/dir/none", *listing],
        ["find", "-P", none, *listing],
        ["find", "-P", f"{top}/file/below", *listing],
        ["find", "-P", top, f"{top}/up/below", none, *links],
        ["find", "-P", top, none, *links],
        ["find", "-P", str(root), top, f"{top}/b", *kinds],
        ["find", "-P", top, f"{top}/dir", f"{top}/dir/empty", none, *kinds],
        ["find", "-P", top, f"{top}/file", f"{top}/file/below", *kinds],
        ["find", "-P", f"{top}/up", f"{top}/file", *links],
        ["realpath", "-m", "--zero", "--", f"{top}/up", f"{top}/dir/new/x", f"{top}/out", none],
    ):
        real, made = really(argv), within.run(Execution(tuple(argv)))
        assert made.exit_code == real.returncode, argv
        assert fields(made.stdout) == fields(real.stdout), argv
        # The words of an error name the program another way; its end is what is read.
        assert bool(made.stderr) == bool(real.stderr), argv
        for said_gone in (made.stderr, real.stderr) if argv[0] == "find" and made.stderr else ():
            assert trees.GONE.fullmatch(said_gone), argv


def really(argv: list[str]) -> subprocess.CompletedProcess[bytes]:
    program = shutil.which(argv[0])
    assert program is not None, argv[0]
    environment: Mapping[str, str] = {"LC_ALL": "C", "PATH": os.defpath}
    return subprocess.run(  # noqa: S603 (a list of the test's own)
        [program, *argv[1:]], capture_output=True, check=False, env=environment, timeout=30
    )


def fields(said: bytes) -> list[bytes]:
    """The answer's parts in one order, without a directory's size, which is the disk's own."""
    parts = []
    for part in said.split(b"\0"):
        words = part.split(b" ", 5)
        if words[0] == b"d" and len(words) > 1:
            words[4] = b"-"
        parts.append(b" ".join(words))
    return sorted(parts)
