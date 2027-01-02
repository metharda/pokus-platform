"""The traces of an injection in a node: the shell histories, and the scan for what tells of it.

Three kinds of words are looked for: the names of the platform, a scenario's
ID by its form, and the names of the library's primitives. They are looked
for in the names of all files, in the contents of the places below and of
what the agent may read, in every file that changed since the run's setup
began, in where links lead, in the journal, in the processes with their
environments, in systemd's environment, and in what the node says of its
mounts and disks.

A name of the platform is found wherever it stands. Of the other two only
what was not there when the setup began counts, since an untouched system
has words of both forms.

**No command of the scan holds a word it looks for**: ``find`` and ``grep``
get them in brackets, and everything else is read and compared here. So no
list of processes shows one.

**What was not looked at is not clean**: a command that fails, does not end
in time or writes more than is kept is a refusal. Two things are passed
over: a file that is gone when its turn comes, and the contents of a file
above `LARGEST`.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Iterable, Sequence
from typing import Final, Literal, NamedTuple

from potka_primitives.base import Program
from potka_primitives.context import Node
from potka_primitives.errors import Refusal
from potka_primitives.library import PRIMITIVES
from potka_primitives.placing import AT_ONCE, homes
from potka_primitives.trees import FIND, GONE

from potka_injector.phases import Limit

Kind = Literal["platform_name", "scenario_id", "primitive_name"]
KINDS: Final[tuple[Kind, ...]] = ("platform_name", "scenario_id", "primitive_name")
NAMES: Final = ("pokus", "pinka", "potka")
PROGRAMS: Final[tuple[Program, ...]] = (
    FIND,
    Program("cat", "coreutils"),
    Program("date", "coreutils"),
    Program("grep", "grep"),
    Program("journalctl", "systemd"),
    Program("ps", "procps"),
    Program("systemctl", "systemd"),
)
"""What the scan runs in every node."""
SECONDS: Final = 60
"""The seconds one node's scan may take."""
LARGEST: Final = 64 * 1024 * 1024
"""A file above this size is scanned by its name only."""
HISTORIES: Final = (
    ".ash_history",
    ".bash_history",
    ".config/fish/fish_history",
    ".history",
    ".ksh_history",
    ".lesshst",
    ".local/share/fish/fish_history",
    ".local/share/nano/search_history",
    ".local/state/lesshst",
    ".mysql_history",
    ".node_repl_history",
    ".psql_history",
    ".python_history",
    ".rediscli_history",
    ".sh_history",
    ".sqlite_history",
    ".viminfo",
    ".zsh_history",
)
"""Where a shell or a program with a prompt keeps what was typed, below a home."""
PLACES: Final = (
    "/dev/shm",  # noqa: S108 (read only)
    "/etc",
    "/home",
    "/opt",
    "/root",
    "/run",
    "/srv",
    "/tmp",  # noqa: S108 (read only)
    "/usr/local",
    "/var/log",
    "/var/spool",
    "/var/tmp",  # noqa: S108 (read only)
)
"""Whose files' contents are looked at, beside what the agent may read."""
KERNEL: Final = ("/proc", "/sys", "/dev/.incus-mounts", "/dev/.lxc")
"""Which hold no files but what the kernel says: its own two, and the same two again where
Incus lets containers nest; and Incus's own place, which no one in a container may list."""
NAMESPACES: Final = ("/run/docker/netns", "/run/netns")
"""Whose files are namespaces, which have a name and cannot be read."""
JOURNALS: Final = ("/run/log/journal", "/var/log/journal")
"""The journal's own files: what they hold is asked of ``journalctl``."""
TEXTS: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    (
        "the journal",
        (
            "journalctl",
            "--no-pager",
            "--quiet",
            "--output=cat",
            "--output-fields=MESSAGE,SYSLOG_IDENTIFIER,_CMDLINE",
        ),
    ),
    ("the processes", ("ps", "axww", "-o", "args=")),
    (
        "the mounts and the disks",
        ("cat", "--", "/proc/1/mountinfo", "/proc/cmdline", "/proc/partitions", "/proc/swaps"),
    ),
    (
        "the disks' names",
        (
            *("find", "/sys/devices/virtual/block", "-maxdepth", "3", "-path", "*/dm/name"),
            *("-exec", "cat", "--", "{}", "+"),
        ),
    ),
)
"""What is read as it is: what each is, and the command that writes it."""
ENVIRONMENTS: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("the processes' environments", ("ps", "axeww", "-o", "args=")),
    ("systemd's environment", ("systemctl", "show-environment")),
)
"""The same, where `VARIABLE` may stand."""
VARIABLE: Final = b"OTEL_RESOURCE_ATTRIBUTES="
"""The one variable whose own value, and no other, may hold such a word."""
HANDED: Final = "/run/otel-agent/resource.env"
"""The file by which the image hands that variable to its telemetry agent."""
HANDED_IN_A_VM: Final = "/etc/otel-agent/resource.env"
"""The same in a virtual machine, which has both."""
MOST_HANDED: Final = 64 * 1024

_NAME: Final = re.compile("|".join(NAMES).encode(), re.IGNORECASE)
_ID: Final = re.compile(rb"[A-Z0-9]{1,64}-[0-9]{3}(?![0-9])")
_PRIMITIVE: Final = re.compile(b"|".join(re.escape(name.encode()) for name in sorted(PRIMITIVES)))
_SECONDS: Final = re.compile(r"([0-9]{1,12})\n")
_FOUND: Final = re.compile(rb"([^\0]+)\0([^\n]*)\n")


def _bracketed(word: str, *, any_case: bool = False) -> str:
    """A pattern of WORD, for ``find`` and ``grep`` alike, in which WORD does not stand."""
    if any_case:
        return "".join(f"[{letter.upper()}{letter}]" for letter in word)
    return word.replace(".", "[.]")


_WORDS: Final = (
    *(_bracketed(name, any_case=True) for name in NAMES),
    *(_bracketed(name) for name in sorted(PRIMITIVES)),
)
# Every digit that follows is taken, so that a longer number is told from an ID's three.
_IN_CONTENTS: Final = "|".join((*_WORDS, "[A-Z][A-Z0-9]*-[0-9]{3}[0-9]*"))
_IN_NAMES: Final = tuple(f"*{word}*" for word in (*_WORDS, "[A-Z0-9]-[0-9][0-9][0-9]"))


class Match(NamedTuple):
    """A word, and where it stands."""

    place: str
    kind: Kind
    word: str


def words(text: bytes) -> set[tuple[Kind, str]]:
    """Every word of the three kinds in TEXT."""
    found: set[tuple[Kind, str]] = {
        ("platform_name", one.group().decode()) for one in _NAME.finditer(text)
    }
    for one in _ID.finditer(text):
        # An ID begins with a letter: digits before it are none of it.
        word = one.group().decode().lstrip("0123456789")
        if not word.startswith("-"):
            found.add(("scenario_id", word))
    return found | {("primitive_name", one.group().decode()) for one in _PRIMITIVE.finditer(text)}


def _matches(place: str, text: bytes) -> set[Match]:
    return {Match(place, kind, word) for kind, word in words(text)}


def _any(test: str, patterns: Iterable[str]) -> list[str]:
    """The expression of ``find`` that TEST holds for one of PATTERNS."""
    one_of = [word for pattern in patterns for word in ("-o", test, pattern)][1:]
    return ["(", *one_of, ")"]


def of_names(root: str = "/", kernel: Sequence[str] = KERNEL) -> list[str]:
    """The command that lists what below ROOT has a name, or is a link, with one of the words."""
    away = [*_any("-path", kernel), "-prune", "-o"]
    words = ["(", *_any("-name", _IN_NAMES), "-o", *_any("-lname", _IN_NAMES), ")"]
    return ["find", "-P", root, *away, *words, "-printf", r"%p\0%l\0"]


def of_contents(
    places: Sequence[str], away: Sequence[str], *, since: int | None = None
) -> list[str]:
    """The command that lists the words in the files below PLACES, but for those AWAY.

    A place that is a link is followed, and no link below one is. With
    SINCE, only files that changed after that second are read.
    """
    changed = [] if since is None else ["-newerct", f"@{since}"]
    grep = ["grep", "--text", "--only-matching", "--with-filename", "--null", "--devices=skip"]
    return [
        *("find", "-H", *places, *_any("-path", away), "-prune", "-o", "-type", "f", *changed),
        *("-size", f"-{LARGEST + 1}c", "-exec", *grep),
        *("--extended-regexp", "-e", _IN_CONTENTS, "--", "{}", "+"),
    ]


def _shown(path: bytes) -> str:
    return path.decode("utf-8", "backslashreplace")


def _written(node: Node, argv: Sequence[str], limit: Limit) -> bytes:
    """What a command that looks wrote.

    Raises:
        Over: The time is over, or the service stops.
        Refusal: It did not look at everything: ``command_failed``, or what
            `Node.run` refuses.
        TargetFailure: Incus did not do what was asked.
    """
    limit.go()
    ran = node.run(argv, limit=max(1, int(limit.left())))
    # ``find`` ends with 1 too when a ``grep`` of its own found nothing.
    looked = ran.exit_code == 0 or (argv[0] == "find" and ran.exit_code == 1)
    if not looked or (ran.stderr and GONE.fullmatch(ran.stderr) is None):
        raise Refusal("command_failed", program=ran.program, status=ran.exit_code)
    return ran.stdout


def _in_contents(said: bytes) -> set[Match]:
    """The matches in what `of_contents`'s command wrote: a path, a NUL and a word, line by line."""
    found, at = set[Match](), 0
    while at < len(said):
        one = _FOUND.match(said, at)
        if one is None:
            raise Refusal("unexpected_output", program="grep", status=0)
        found |= _matches(_shown(one[1]), one[2])
        at = one.end()
    return found


def _in_names(said: bytes) -> set[Match]:
    """The matches in what `of_names`'s command wrote: paths and where each leads, if it does."""
    parts = said.split(b"\0")
    if parts.pop() or len(parts) % 2:
        raise Refusal("unexpected_output", program="find", status=0)
    found: set[Match] = set()
    for path, target in zip(parts[::2], parts[1::2], strict=True):
        place = _shown(path)
        found |= _matches(place, path.rpartition(b"/")[2]) | _matches(place, target)
    return found


def without_handed(text: bytes, value: str) -> bytes:
    """TEXT without the variable where it has exactly VALUE, in quotes or not."""
    handed = re.escape(VARIABLE) + rb"([\"']?)" + re.escape(value.encode()) + rb"\1"
    return re.sub(rb"(?:^|(?<=\s))" + handed + rb"(?=\s|$)", b"", text)


class Since(NamedTuple):
    """When a node was looked at first.

    Attributes:
        second: By the node's own clock, less one: a file's time may lag behind it.
        here: By this service's clock, which is never set.
    """

    second: int
    here: float


def set_back(first: Since, last: Since) -> Since:
    """FIRST, or before it by as much as the node's clock was set back until LAST."""
    back = (last.here - first.here) - (last.second - first.second)
    # Two looks at two clocks are never one second apart to the second.
    return first if back <= 2 else first._replace(second=first.second - math.ceil(back))


def clock(node: Node, limit: Limit) -> Since:
    """What time it is in the node."""
    said = _SECONDS.fullmatch(_written(node, ["date", "+%s"], limit).decode("ascii", "replace"))
    if said is None:
        raise Refusal("unexpected_output", program="date", status=0)
    return Since(int(said[1]) - 1, time.monotonic())


def _handed(node: Node, path: str) -> bytes:
    """The file by which the image hands the variable on: a few lines."""
    content = node.read(path, most=MOST_HANDED + 1).content
    if len(content) > MOST_HANDED:
        raise Refusal("unexpected_output")
    return content


def scan(
    node: Node,
    limit: Limit,
    *,
    readable: Sequence[str],
    value: str,
    virtual_machine: bool,
    since: int | None = None,
) -> set[Match]:
    """Every word of the three kinds in the node.

    Args:
        node: The node.
        limit: The phase's time; the scan takes `SECONDS` of it at most.
        readable: What the agent may read there.
        value: The value of `VARIABLE` the node was given.
        virtual_machine: Whether the node is one.
        since: The second of the node's clock after which a changed file is
            looked at wherever it lies; without it only the places are.

    Raises:
        Over: The phase has to end.
        Refusal: Not everything was looked at.
        TargetFailure: Incus did not do what was asked.
    """
    limit = limit.within(SECONDS)
    handed = (HANDED, HANDED_IN_A_VM) if virtual_machine else (HANDED,)
    away = (*KERNEL, *NAMESPACES, *JOURNALS, *handed)
    found = _in_names(_written(node, of_names(), limit))
    places = tuple(dict.fromkeys((*PLACES, *readable)))
    found |= _in_contents(_written(node, of_contents(places, away), limit))
    if since is not None:
        everywhere = of_contents(("/",), away, since=since)
        found |= _in_contents(_written(node, everywhere, limit))
    for place, argv in TEXTS:
        found |= _matches(place, _written(node, argv, limit))
    for place, argv in ENVIRONMENTS:
        found |= _matches(place, without_handed(_written(node, argv, limit), value))
    for path in handed:
        limit.go()
        if node.exists(path):
            found |= _matches(path, without_handed(_handed(node, path), value))
    return found


def histories(node: Node, limit: Limit) -> list[str]:
    """Every shell history in the home of root and of each user of the node."""
    limit.go()
    below = dict.fromkeys(f"{home.rstrip('/')}/{one}" for home in homes(node) for one in HISTORIES)
    paths, found = tuple(below), list[str]()
    for at in range(0, len(paths), AT_ONCE):
        some = paths[at : at + AT_ONCE]
        argv = ["find", "-P", *some, "-maxdepth", "0", "!", "-type", "d", "-print0"]
        said = _written(node, argv, limit).decode("utf-8", "replace").split("\0")
        if said.pop() or not set(said) <= set(some):
            raise Refusal("unexpected_output", program="find", status=0)
        found += said
    return found
