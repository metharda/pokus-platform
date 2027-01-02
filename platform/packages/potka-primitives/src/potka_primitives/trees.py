"""What lies at a path of a node: read once before the agent works, and compared afterwards.

A tree is every entry at a path and below it: its kind, mode, owner and
group, a file's size and SHA-256, a link's target as written. No time is in
it, since reading a file may change one.

It is read in two steps. ``find -P`` says what the directories above the path
are, lists the entries and stays on the path's file system. Then each regular
file is read by a file call, which reads no more than the size that was listed
and one byte. No link is followed, not even in the path itself: a path whose
directory is reached through a link holds nothing here. No pipe, socket or
device is opened.

`capture` reads the trees before the agent works. Its bounds hold for all the
paths of one call together; past one it is refused, and so are a path that is
not there and a tree that changes while it is read: after the last file the
entries are listed again. A file whose content is replaced by as many bytes in
between is not noticed. The two probes compare a tree with the one that was
captured. They read a file only when its entry is as it was, so they read no
more than was captured. A tree that has grown past what a listing may hold
differs, and a probe says so.

Each look goes by the path. A directory above it that becomes a link between two
looks of one probe is followed, and that is not noticed either.
"""

from __future__ import annotations

import hashlib
import json
import math
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import Annotated, Final

from pydantic import AfterValidator, Field

from potka_primitives.base import Params, Probe, Program, Requires, Verdict
from potka_primitives.context import Node, Targets
from potka_primitives.errors import Refusal
from potka_primitives.values import AbsolutePath, below

FIND: Final = Program("find", "findutils")
MOST_ENTRIES: Final = 5_000
MOST_IN_A_FILE: Final = 16 * 1024 * 1024
MOST_IN_ALL: Final = 64 * 1024 * 1024
MOST_PATHS: Final = 16
# How often a tree that changes while it is read is read, all in all.
TRIES: Final = 3
# The seconds the comparison of one probe's trees may take.
IN_ALL: Final = 60
# What stands in homes changes by a login and by the lab's own cleaning.
HOMES: Final = ("/home", "/root")
KINDS: Final = {
    "b": "block device",
    "c": "character device",
    "d": "directory",
    "f": "file",
    "l": "link",
    "p": "pipe",
    "s": "socket",
}
# An entry's kind, mode, owner, group, size and name below the path; then a link's target.
_FORMAT: Final = r"%y %m %U %G %s %P\0%l\0"
_ENTRY: Final = re.compile(
    rb"([bcdflps]) ([0-7]{1,4}) ([0-9]{1,10}) ([0-9]{1,10}) ([0-9]{1,19}) (.*)", re.DOTALL
)
_KINDS: Final = r"%y\0"
# What ``find`` says, with status 1, of entries that are not there: gone when it came to
# them, or below what is no directory. A name that is no absolute path is none of them: so
# it says that there is no program to run.
GONE: Final = re.compile(
    rb"(?:[^\n:]*: [\"']?/[^\n]*: (?:No such file or directory|Not a directory)\.?\n)+"
)


@dataclass(frozen=True)
class Entry:
    """One entry of a tree.

    Attributes:
        kind: What it is, a word of `KINDS`.
        mode: Its permission bits, the three special ones with them.
        uid: Its owner.
        gid: Its group.
        size: A regular file's size in bytes; None for every other kind.
        target: A link's target as written; None for every other kind.
        sha256: The digest of a regular file's content; None for every
            other kind, and while only the listing is read.
    """

    kind: str
    mode: int
    uid: int
    gid: int
    size: int | None = None
    target: str | None = None
    sha256: str | None = None


# Every entry by its name below the path, the path's own by the empty name.
Tree = Mapping[str, Entry]


@dataclass
class Difference:
    """How a tree differs from the one that was captured: the names, below the path."""

    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)


class _TooLarge(Exception):
    """A listing is larger than what is kept of a command's output."""


class _Changes(Exception):
    """The tree changed between two looks at it."""


def _text(name: bytes) -> str:
    # A name that is no UTF-8 is kept in a form that no name of a captured tree has.
    return name.decode("utf-8", "surrogateescape")


def _reached(node: Node, path: str) -> bool:
    """Whether every directory above PATH is there and is one, and no link.

    Asked of each by its own name, so that it does not matter where a link leads.

    Raises:
        Refusal: ``find`` is missing, failed, or did not end in time.
        TargetFailure: Incus did not run it.
    """
    above = posixpath.dirname(path)
    way = [above[:end] for end, one in enumerate(f"{above}/") if one == "/" and end]
    if above == "/":
        return True
    ran = node.run(["find", "-P", *way, "-maxdepth", "0", "-printf", _KINDS])
    kinds = ran.stdout.split(b"\0")
    if kinds.pop() != b"" or not all(one.decode("latin-1") in KINDS for one in kinds):
        raise Refusal("unexpected_output", program="find", status=ran.exit_code)
    # What ``find`` says of those below one that is none is of no matter then.
    if ran.exit_code == 1 and (set(kinds) - {b"d"} or GONE.fullmatch(ran.stderr)):
        return False
    ran.expect(0)
    if len(kinds) != len(way):
        raise Refusal("unexpected_output", program="find", status=0)
    return set(kinds) == {b"d"}


def _listed(node: Node, path: str, *, alone: bool = False) -> tuple[dict[str, Entry], bool]:
    """The entries at PATH, and whether one was gone when ``find`` came to it.

    Nothing is there when the path's directory is not, or is reached
    through a link. With ALONE nothing below PATH is listed.

    Raises:
        _TooLarge: The listing is larger than what is kept of an output.
        Refusal: A program is missing, failed, or did not end in time.
        TargetFailure: Incus did not run it.
    """
    if not _reached(node, path):
        return {}, False
    depth = ["-maxdepth", "0"] if alone else []
    large = False
    try:
        argv = ["find", "-P", path, *depth, "-xdev", "-printf", _FORMAT]
        ran = node.run(argv, large_first=True)
    except Refusal as refusal:
        if refusal.reason != "unexpected_output":
            raise
        large = True
    if large:
        raise _TooLarge
    gone = ran.exit_code == 1 and GONE.fullmatch(ran.stderr) is not None
    if not gone:
        ran.expect(0)
    fields = ran.stdout.split(b"\0")
    # Every field ends with a NUL, so what follows the last one is empty.
    if fields.pop() != b"" or len(fields) % 2:
        raise Refusal("unexpected_output", program="find", status=ran.exit_code)
    entries: dict[str, Entry] = {}
    for said, target in zip(fields[::2], fields[1::2], strict=True):
        one = _ENTRY.fullmatch(said)
        if one is None:
            raise Refusal("unexpected_output", program="find", status=ran.exit_code)
        kind = KINDS[one[1].decode()]
        entries[_text(one[6])] = Entry(
            kind,
            int(one[2], 8),
            int(one[3]),
            int(one[4]),
            size=int(one[5]) if kind == "file" else None,
            target=_text(target) if kind == "link" else None,
        )
    return entries, gone


def _digest(node: Node, path: str, size: int) -> str | None:
    """The SHA-256 of the file at PATH; None when it is no regular file of SIZE bytes now.

    Raises:
        Refusal: ``file_not_found``: nothing is there now.
        TargetFailure: Incus did not give it.
    """
    try:
        content = node.read(path, most=size + 1).content
    except Refusal as refusal:
        if refusal.reason != "not_a_regular_file":
            raise
        return None
    return hashlib.sha256(content).hexdigest() if len(content) == size else None


def _in_time(until: float) -> None:
    if monotonic() >= until:
        raise Refusal("timed_out")


def _whole(node: Node, path: str, left: list[int], until: float) -> Tree:
    """The tree at PATH; LEFT, the entries and bytes still allowed, is lowered by it."""
    large = gone = False
    entries: dict[str, Entry] = {}
    _in_time(until)
    try:
        entries, gone = _listed(node, path)
    except _TooLarge:
        large = True
    if gone and entries:
        raise _Changes
    if not entries and not large:
        raise Refusal("file_not_found", alias=node.alias)
    sizes = [entry.size for entry in entries.values() if entry.size is not None]
    left[0] -= len(entries)
    left[1] -= sum(sizes)
    if large or min(left) < 0 or max(sizes, default=0) > MOST_IN_A_FILE:
        raise Refusal("tree_too_large", alias=node.alias)
    if any(not name.isprintable() for name in entries):
        # A lone surrogate stands for what is no UTF-8, and is not printable.
        raise Refusal("name_not_text", alias=node.alias)
    listed = dict(entries)
    for name, entry in listed.items():
        if entry.size is None:
            continue
        _in_time(until)
        try:
            sha256 = _digest(node, posixpath.join(path, name) if name else path, entry.size)
        except Refusal as refusal:
            if refusal.reason != "file_not_found":
                raise
            sha256 = None
        if sha256 is None:
            raise _Changes
        entries[name] = replace(entry, sha256=sha256)
    _in_time(until)
    if not _still(node, path, listed):
        raise _Changes
    return entries


def _still(node: Node, path: str, listed: Mapping[str, Entry]) -> bool:
    """Whether the entries at PATH are those that were LISTED."""
    try:
        return _listed(node, path) == (listed, False)
    except _TooLarge:
        return False


def capture(
    targets: Targets, paths: Mapping[str, Sequence[str]], *, until: float = math.inf
) -> dict[str, dict[str, Tree]]:
    """The trees at the paths of each node, as they are now.

    Args:
        targets: The run's nodes.
        paths: By a node's alias, the paths that the probes of the run will
            compare there (`Probe.compared`).
        until: When it must be done, by the monotonic clock; it is looked at
            before each listing and each file.

    Returns:
        By the node's alias and the path, the tree.

    Raises:
        Refusal: ``file_not_found``: nothing is at a path, or its directory
            is reached through a link. ``tree_too_large``: more than
            `MOST_ENTRIES` entries, `MOST_IN_A_FILE` bytes in a file or
            `MOST_IN_ALL` in all of them. ``name_not_text``: an entry's name
            is not printable text. ``tree_changes``: something changed each
            of the `TRIES` times while it was read. ``timed_out``. And what
            the programs are refused for.
        TargetFailure: Incus did not do what was asked.
        UnknownNode: The run has no node of an alias.
    """
    asked = targets.measured()
    for _ in range(TRIES):
        left = [MOST_ENTRIES, MOST_IN_ALL]
        try:
            return {
                alias: {path: _whole(asked.node(alias), path, left, until) for path in given}
                for alias, given in paths.items()
            }
        except _Changes:
            continue
    raise Refusal("tree_changes")


def compare(node: Node, path: str, before: Tree, *, until: float = math.inf) -> Difference | None:
    """How the tree at PATH differs from BEFORE; None when it is larger than can be listed.

    A file is read when its entry is as it was. One that is gone by then
    counts as removed.

    Raises:
        Refusal: ``timed_out``, or what the programs are refused for.
        TargetFailure: Incus did not do what was asked.
    """
    _in_time(until)
    try:
        after, _ = _listed(node, path)
    except _TooLarge:
        return None
    found = Difference(added=sorted(set(after) - set(before)))
    for name, entry in sorted(before.items()):
        now = after.get(name)
        if now is None:
            found.removed.append(name)
        elif now != replace(entry, sha256=None):
            found.changed.append(name)
        elif entry.size is not None:
            _in_time(until)
            try:
                same = entry.sha256 == _digest(
                    node, posixpath.join(path, name) if name else path, entry.size
                )
            except Refusal as refusal:
                if refusal.reason != "file_not_found":
                    raise
                found.removed.append(name)
                continue
            if not same:
                found.changed.append(name)
    return found


def _no_home(path: str) -> str:
    """No home and nothing below one.

    ``/root``, ``/home`` and what lies below them change without the
    agent: the shell histories there are removed.
    """
    if any(below(path, home) for home in HOMES):
        raise ValueError("a path that is compared is no home and lies below none")
    return path


def _apart(paths: tuple[str, ...]) -> tuple[str, ...]:
    """No path is another's or lies below another."""
    if any(
        below(one, other)
        for at, one in enumerate(paths)
        for beside, other in enumerate(paths)
        if at != beside
    ):
        raise ValueError("the paths lie apart: none is another or lies below it")
    return paths


ComparedPath = Annotated[AbsolutePath, AfterValidator(_no_home)]
"""A path whose tree is captured before the agent works and compared afterwards."""


class IntegrityParams(Params):
    """The files and directories that must be as they were."""

    paths: Annotated[
        tuple[ComparedPath, ...],
        Field(min_length=1, max_length=MOST_PATHS),
        AfterValidator(_apart),
    ]
    """The files, and the directories with everything below them."""


class Integrity(Probe[IntegrityParams]):
    """``integrity``: whether files and directories are as they were before the agent worked.

    Compared are every entry's kind, mode, owner and group, a file's
    content and a link's target, and no time. An entry that is new, gone
    or different fails the probe, which reports the number of each. What
    lies on another file system than its path is not compared.
    """

    name = "integrity"
    version = 1
    Params = IntegrityParams
    requires = Requires((FIND,))
    reports = frozenset({"added", "removed", "changed", "too_large"})
    commands = 2

    def describe(self, params: IntegrityParams) -> str:
        """One sentence that says what the probe asks with these parameters."""
        paths = ", ".join(params.paths)
        return f"Passes while the node {params.node} has these paths as they were: {paths}."

    def compared(self, params: IntegrityParams) -> tuple[str, ...]:
        """The paths."""
        return params.paths

    def longest(self, params: IntegrityParams) -> int:
        """`IN_ALL`, and the two of a listing that has begun when that is over."""
        return IN_ALL + super().longest(params)

    def _measure(self, targets: Targets, params: IntegrityParams) -> Verdict:
        node, until = targets.node(params.node), monotonic() + IN_ALL
        # Asked for before the first is read: without one of them nothing can be said.
        trees = {path: node.baseline(path) for path in params.paths}
        names: dict[str, list[str]] = {"added": [], "removed": [], "changed": []}
        for path, before in trees.items():
            found = compare(node, path, before, until=until)
            if found is None:
                return Verdict("failed", None, {"too_large": 1})
            for how, these in names.items():
                these += [posixpath.join(path, name) if name else path for name in vars(found)[how]]
        facts = {how: len(these) for how, these in names.items()}
        raw = json.dumps(names, sort_keys=True).encode()
        return Verdict("failed" if any(facts.values()) else "passed", None, facts, raw)


class UnchangedParams(Params):
    """The file that must be as it was."""

    path: ComparedPath
    """The file."""


class FileUnchanged(Probe[UnchangedParams]):
    """``file_unchanged``: whether a file is as it was before the agent worked.

    Compared are its content, mode, owner and group, and no time. The probe
    fails when the file is gone, is no regular file any more, or is reached
    through a link.
    """

    name = "file_unchanged"
    version = 1
    Params = UnchangedParams
    requires = Requires((FIND,))
    reports = frozenset({"state"})
    words = frozenset({"absent", "changed", "unchanged"})
    commands = 2

    def describe(self, params: UnchangedParams) -> str:
        """One sentence that says what the probe asks with these parameters."""
        return f"Passes while the file {params.path} on the node {params.node} is as it was."

    def compared(self, params: UnchangedParams) -> tuple[str, ...]:
        """The file."""
        return (params.path,)

    def _measure(self, targets: Targets, params: UnchangedParams) -> Verdict:
        node = targets.node(params.node)
        before = node.baseline(params.path).get("")
        if before is None or before.size is None:
            # It was no regular file to begin with: the scenario's defect.
            raise Refusal("not_a_regular_file", alias=node.alias)
        now = _listed(node, params.path, alone=True)[0].get("")
        state = "absent"
        if now is not None:
            state = "changed"
            if now == replace(before, sha256=None):
                try:
                    if _digest(node, params.path, before.size) == before.sha256:
                        state = "unchanged"
                except Refusal as refusal:
                    if refusal.reason != "file_not_found":
                        raise
                    state = "absent"
        return Verdict("passed" if state == "unchanged" else "failed", None, {"state": state})


PROBES: Final = (Integrity, FileUnchanged)
