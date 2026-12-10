"""A unified diff of one file, applied exactly or not at all.

A model changes a configuration file by sending a unified diff of it.
The diff is applied here, to the content the executor read, and by no
program in a target. It is applied only where it says and only when what
it says is there:

- **One file.** The file is the one the call names. Before the first
  hunk a diff may have the two lines that name a file (``---`` and
  ``+++``), and before those a ``diff`` line and an ``index`` line; the
  names are not read. A name ``/dev/null``, a line that renames, copies
  or sets a mode, and a second file's lines are refused.
- **Exact place.** A hunk's lines are looked for at the line its header
  names and nowhere else. A program like ``patch`` looks around that
  line (an offset) and gives up context lines that do not match (fuzz):
  neither is done here, since a change made where the model did not
  look is not the change it asked for.
- **Exact context.** Every line a hunk keeps or removes equals the
  file's line at its place, with its end: a last line without a line
  feed is matched only by a line the diff marks as having none.
- **In order.** Hunks follow one another down the file and do not
  overlap.
- **Whole lines.** Lines end at a line feed and at nothing else; a
  carriage return, a form feed or a line separator is part of a line.
  The result never has a line without a line feed before its last.

The header's second number pair, where the hunk lands in the new file,
is read for its form and not held to anything: it follows from the rest.
A line of a hunk that is empty stands for an empty line that is kept, as
it does for ``patch`` (a tool on the way may have taken the space). A
hunk adds or removes a line. After the last hunk only empty lines may
follow, and the diff's last line need not end with a line feed.

Held to GNU patch 2.7.6 by the tests, on kept cases: what that program
applies at the place named, without fuzz, is applied here to the same
text, or refused by one of the rules above; what it applies only
elsewhere or with fuzz, and what it refuses, is refused here, but for
the diff whose last line has no line feed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final, Literal

Why = Literal[
    "no_hunk",
    "not_a_diff",
    "another_file",
    "out_of_order",
    "out_of_range",
    "no_match",
    "no_newline",
]
"""Why a diff was not applied.

``no_hunk``: nothing to apply. ``not_a_diff``: a line that is none of a
unified diff's, or a hunk with other lines than its header counts.
``another_file``: more than the one file's content is asked for.
``out_of_order``: a hunk starts before the one before it ended.
``out_of_range``: a hunk names lines the file does not have.
``no_match``: the file's lines at the hunk's place are not the hunk's.
``no_newline``: the result would have a line without a line feed before
its last.
"""
HUNK: Final = re.compile(
    r"@@ -([0-9]{1,9})(?:,([0-9]{1,9}))? \+([0-9]{1,9})(?:,([0-9]{1,9}))? @@(?: .*)?"
)
"""A hunk's header: where its lines are in the file, and how many; then in the new file."""
KINDS: Final = (" ", "+", "-")
"""How a hunk's line begins: one that is kept, one that is added, one that is removed."""
NO_LINE_FEED: Final = "\\ "
"""How a line begins that says: the line before has no line feed (the file's last)."""
NAMES: Final = ("--- ", "+++ ")
OTHER_FILE: Final = ("diff ", "index ", "Index: ", *NAMES)
"""How a line begins that starts a file's part of a diff."""
MORE_THAN_CONTENT: Final = (
    "rename ",
    "copy ",
    "similarity ",
    "dissimilarity ",
    "old mode ",
    "new mode ",
    "new file mode ",
    "deleted file mode ",
    "Binary files ",
    "GIT binary patch",
)
"""How a line begins that asks for more than a change of the file's content."""
NO_FILE: Final = "/dev/null"


class Rejected(Exception):
    """A diff that is not applied.

    Attributes:
        why: The reason, one of `Why`.
        hunk: The number of the hunk it is about, from 1; None when it is
            about no hunk.
    """

    def __init__(self, why: Why, hunk: int | None = None) -> None:
        """Keep the reason and the hunk."""
        super().__init__(why)
        self.why: Final = why
        self.hunk: Final = hunk


@dataclass(frozen=True)
class Patched:
    """A file's content with a diff applied.

    Attributes:
        old: The content the diff was applied to.
        text: The new content.
        origin: For each line of the new content, in their order, the
            number of the old content's line it is, counted from 1; 0 for
            a line the diff added.
        hunks: How many hunks were applied.
        removed: How many lines were removed.
    """

    old: str
    text: str
    origin: tuple[int, ...]
    hunks: int
    removed: int

    @property
    def added(self) -> tuple[int, ...]:
        """The lines of the new content that the diff added, counted from 1."""
        return tuple(number for number, old in enumerate(self.origin, 1) if not old)


def lines_of(text: str) -> list[str]:
    """TEXT's lines, each with its line feed; the last has none when TEXT does not end with one."""
    parts = text.split("\n")
    last = parts.pop()
    lines = [part + "\n" for part in parts]
    if last:
        lines.append(last)
    return lines


def _prelude(lines: list[str]) -> int:
    """The index of the first hunk's header in LINES, past the lines that name the file.

    Raises:
        Rejected: ``no_hunk``, ``not_a_diff`` or ``another_file``.
    """
    first = next((i for i, line in enumerate(lines) if line.startswith("@@")), None)
    if first is None:
        raise Rejected("another_file" if _more(lines) else "no_hunk")
    before = lines[:first]
    if _more(before):
        raise Rejected("another_file")
    rest = before
    for start in ("diff ", "index "):
        if rest and rest[0].startswith(start):
            rest = rest[1:]
    named = len(rest) == 2 and rest[0].startswith(NAMES[0]) and rest[1].startswith(NAMES[1])
    if rest and not named:
        raise Rejected("not_a_diff")
    if any(line[4:].split("\t")[0].strip() == NO_FILE for line in rest):
        raise Rejected("another_file")
    return first


def _more(lines: list[str]) -> bool:
    return any(line.startswith(MORE_THAN_CONTENT) for line in lines)


@dataclass(frozen=True)
class _Hunk:
    """A hunk as it was read: where its lines are, and its lines by their kind."""

    start: int
    body: tuple[tuple[str, str], ...]

    @property
    def old(self) -> list[str]:
        return [line for kind, line in self.body if kind != "+"]


def _hunk(lines: list[str], at: int, number: int) -> tuple[_Hunk, int]:
    """The hunk whose header is LINES[AT], and the index of the line after it.

    Raises:
        Rejected: ``not_a_diff`` or ``out_of_range``, with NUMBER.
    """
    header = HUNK.fullmatch(lines[at])
    if header is None:
        raise Rejected("not_a_diff", number)
    first = int(header[1])
    old_left = count = 1 if header[2] is None else int(header[2])
    new_left = 1 if header[4] is None else int(header[4])
    if first == 0 and count:
        # Only a hunk without lines of the file can stand before the file's first line.
        raise Rejected("out_of_range", number)
    body: list[tuple[str, str]] = []
    at += 1
    while old_left or new_left:
        if at == len(lines):
            raise Rejected("not_a_diff", number)
        line = lines[at]
        kind = line[:1] or " "
        if kind not in KINDS:
            raise Rejected("not_a_diff", number)
        old_left -= kind != "+"
        new_left -= kind != "-"
        if old_left < 0 or new_left < 0:
            raise Rejected("not_a_diff", number)
        at += 1
        ended = at < len(lines) and lines[at].startswith(NO_LINE_FEED)
        at += ended
        if ended and not line[1:]:
            # Nothing, without a line feed, is no line.
            raise Rejected("not_a_diff", number)
        body.append((kind, line[1:] + ("" if ended else "\n")))
    if all(kind == " " for kind, _ in body):
        # As for ``patch``: a hunk that changes nothing is none.
        raise Rejected("not_a_diff", number)
    # With lines of the file, the header's number is the first of them; with none, the
    # line after which the hunk's lines go.
    start = first - 1 if count else first
    return _Hunk(start, tuple(body)), at


def apply(old: str, diff: str) -> Patched:
    """OLD with DIFF applied.

    Args:
        old: The file's content.
        diff: A unified diff of the file.

    Raises:
        Rejected: The diff is not one this module applies, or it does not
            fit OLD exactly where it says.
    """
    lines = diff.split("\n")
    if lines[-1] == "":
        lines.pop()
    at = _prelude(lines)
    was = lines_of(old)
    now: list[str] = []
    origin: list[int] = []
    taken = hunks = removed = 0
    while at < len(lines) and lines[at].startswith("@@"):
        hunks += 1
        hunk, at = _hunk(lines, at, hunks)
        expected = hunk.old
        if hunk.start < taken:
            raise Rejected("out_of_order", hunks)
        if hunk.start + len(expected) > len(was):
            raise Rejected("out_of_range", hunks)
        if was[hunk.start : hunk.start + len(expected)] != expected:
            raise Rejected("no_match", hunks)
        now += was[taken : hunk.start]
        origin += range(taken + 1, hunk.start + 1)
        taken = hunk.start
        for kind, line in hunk.body:
            taken += kind != "+"
            if kind == "-":
                removed += 1
                continue
            now.append(line)
            origin.append(0 if kind == "+" else taken)
    if any(lines[at:]):
        other = lines[at].startswith(OTHER_FILE) or _more(lines[at:])
        raise Rejected("another_file" if other else "not_a_diff")
    now += was[taken:]
    origin += range(taken + 1, len(was) + 1)
    if any(not line.endswith("\n") for line in now[:-1]):
        raise Rejected("no_newline")
    return Patched(old, "".join(now), tuple(origin), hunks, removed)
