"""nginx's configuration read to its end, and the directives a patch may write in it.

A patch of a file in nginx's format is held to its path's list of
directives. For that the file is read here as nginx reads one, into its
directives, each with its words as they are written, where each stands,
and the names of the blocks it is in.

**The reading** follows nginx's own reader of a configuration file:

- A directive is its words up to a ``;``, or up to the ``{`` that opens
  its block; ``}`` closes a block where a word could begin.
- Words are apart by a space, a tab, a carriage return or a line feed,
  and by nothing else.
- A word that begins with a quote (``"`` or ``'``) ends at the next same
  quote; after it comes a space, a ``;``, a ``{`` or a ``)``. A quote
  inside a word is a character of it.
- A backslash takes the next character with it, in a quoted word and in
  any other.
- ``#`` begins a comment, to its line's end, only where a word could
  begin.
- ``${`` in a word opens no block.

What is not read to its end is told with its line: a ``;`` or ``{``
before any word, a ``}`` inside a directive or where no block is open, a
character after a closing quote that may not follow one, a file that
ends inside a directive or a block, and a block whose module reads it by
rules of its own, which this reader does not know: Lua's, any block with
``_by_lua`` in its name as it is written, in quotes too.
A block's entries that are no directives to nginx (a map's, a list of
types) are read as directives all the same, each by its first word.

**The rule for a patch** (`check`): the patched file is read to its end,
and every directive in it either has a name on the path's list (plain,
with no quote and no backslash, not one that no list may name, and no
``listen`` with a ``unix:`` address), or is one the file had before: the
same words at the same places, on lines the patch did not write, in
blocks of the same names. So a directive counts
as written by the patch when a line it stands on was added, wherever on
the line it stands, and also when the patch made it one by taking lines
away around it (the end of a string above it, a block's first line).

The file before the patch may be one that is not read to its end: a patch
may be the repair of one. What was read of it before the reading stopped
is what it had. One thing is read past in it, and only in it: a directive
that a block's end cuts short (its ``;`` is missing). The directive is
left out, the block ends, and the reading goes on, so that what stands
after such a place is still what the file had.

**Where a server listens.** A ``listen`` may be on the list, but no patch
writes one with a ``unix:`` address, on any list: nginx's master runs as
root and makes a socket at that path, wherever it is. nginx takes the
quotes off first and reads ``unix:`` in any letter case; a backslash
yields neither a letter nor the colon, and a variable is none to
``listen``. So an argument is such an address when it begins with
``unix:`` after its opening quote, in any letter case. Every argument is
looked at, though nginx takes an address only as the first. A ``listen``
of this kind that the file had stays as any other directive it had, and
counts as written where any other would: also when the file's reading
stopped before it, or took it for a part of the directive above.

Nothing here is nginx's parser: which directives exist, what they take
and where they may stand is for the path's validator, which runs nginx.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import Final, Literal

from potka_core.directives import is_name, never

from potka_executor.diffs import Patched

SPACE: Final = frozenset(" \t\r\n")
QUOTES: Final = frozenset("\"'")
ENDS: Final = frozenset(";{")
OWN_READER: Final = "_by_lua"
"""What the name of a block holds whose content its module reads by rules of its own."""

Place = tuple[int, int]
"""A line, counted from 1, and a character of it, counted from 0."""
Problem = Literal["unexpected", "unended", "unclosed", "unopened", "own_reader"]
"""Why a file was not read to its end.

``unexpected``: a character where it may not stand. ``unended``: the file
ends inside a directive. ``unclosed``: the file ends inside a block.
``unopened``: a block's end where no block is open. ``own_reader``: a
block that is read by rules of its module's own.
"""
Why = Literal["not_read", "not_listed", "never", "unix_address"]
"""Why a patch is refused.

``not_read``: the patched file is not read to its end. ``not_listed``: a
directive the patch writes is not on the path's list. ``never``: it is
one that no list may name. ``unix_address``: it is a ``listen`` with a
``unix:`` address.
"""
LISTEN: Final = "listen"
"""The directive that says where a server listens."""
UNIX: Final = "unix:"
"""How the address of a socket in the file system begins, in any letter case."""


@dataclass(frozen=True)
class Directive:
    """A directive as it stands in a file.

    Attributes:
        words: Its words as they are written, a quoted one with its
            quotes; the first is its name.
        at: Where each word begins.
        end: Where its ``;`` stands, or the ``{`` that opens its block.
        block: Whether it opens a block.
        inside: The names of the blocks it is in, the outermost first.
    """

    words: tuple[str, ...]
    at: tuple[Place, ...]
    end: Place
    block: bool
    inside: tuple[str, ...]

    @property
    def name(self) -> str:
        """Its first word."""
        return self.words[0]

    @property
    def line(self) -> int:
        """The line its first word begins on."""
        return self.at[0][0]


@dataclass(frozen=True)
class Read:
    """What was read of a file.

    Attributes:
        directives: The directives read, in the file's order; a block's
            follow the directive that opens it.
        problem: Why the file was not read to its end, the first reason
            when the reading went on; None when it was read to its end.
        line: The line of the problem; 0 with none.
    """

    directives: tuple[Directive, ...]
    problem: Problem | None = None
    line: int = 0


class NotAllowed(Exception):
    """A patch that writes what it may not, or leaves a file that is not read.

    Attributes:
        why: The reason, one of `Why`.
        line: The line of the patched file it is about.
        name: The directive's name as it is written; None for a file that
            is not read.
    """

    def __init__(self, why: Why, line: int, name: str | None = None) -> None:
        """Keep the reason, the line and the name."""
        super().__init__(why)
        self.why: Final = why
        self.line: Final = line
        self.name: Final = name


def read(text: str, *, cut_short: bool = False) -> Read:
    """TEXT's directives, read as far as it can be read.

    Args:
        text: The content of a file of nginx's configuration.
        cut_short: Whether to read on after a directive that a block's
            end cuts short. The directive is left out and is the problem
            told, with its line; the directives after it are read.
    """
    found: list[Directive] = []
    inside: list[str] = []
    words: list[str] = []
    at: list[Place] = []
    line, column = 1, 0
    start, begun = 0, (1, 0)
    # Where a word could begin; after a closing quote; in a comment; after a backslash;
    # after a ``$``; the quote the word began with.
    apart, closed, comment, taken, variable, quote = True, False, False, False, False, ""
    first: tuple[Problem, int] | None = None

    def stopped(problem: Problem, line: int) -> Read:
        # The first problem is the one told, also when the reading went on after it.
        return Read(tuple(found), *(first or (problem, line)))

    for index, ch in enumerate(text):
        here = (line, column)
        line, column = (line + 1, 0) if ch == "\n" else (line, column + 1)
        comment = comment and ch != "\n"
        if comment:
            continue
        if taken:
            taken = False
            continue
        ended = False
        if closed:
            if ch in SPACE:
                apart, closed = True, False
                continue
            if ch in ENDS:
                ended = True
            elif ch == ")":
                apart, closed = True, False
            else:
                return stopped("unexpected", here[0])
        if ended:
            pass
        elif apart:
            start, begun = index, here
            if ch in SPACE:
                continue
            if ch == "#":
                comment = True
                continue
            if ch == "}":
                if not inside or (words and not cut_short):
                    return stopped("unexpected" if words else "unopened", here[0])
                if words:
                    first = first or ("unexpected", here[0])
                    words, at = [], []
                inside.pop()
                continue
            if ch not in ENDS:
                apart, taken, variable = False, ch == "\\", ch == "$"
                quote = ch if ch in QUOTES else ""
                continue
            if not words:
                return stopped("unexpected", here[0])
        else:
            if ch == "{" and variable:
                continue
            variable = ch == "$"
            taken = ch == "\\"
            if taken or variable:
                continue
            if quote:
                if ch == quote:
                    quote, closed = "", True
                    words.append(text[start : index + 1])
                    at.append(begun)
                continue
            if ch not in SPACE and ch not in ENDS:
                continue
            apart = True
            words.append(text[start:index])
            at.append(begun)
            if ch in SPACE:
                continue
        # A directive's end, at a ``;`` or at the ``{`` of its block.
        block = ch == "{"
        found.append(Directive(tuple(words), tuple(at), here, block, tuple(inside)))
        if block:
            if OWN_READER in words[0]:
                return stopped("own_reader", here[0])
            inside.append(words[0])
        words, at = [], []
        apart, closed, variable = True, False, False
    if words or not apart:
        return stopped("unended", line)
    if inside:
        return stopped("unclosed", line)
    return Read(tuple(found)) if first is None else Read(tuple(found), *first)


def _as_it_was(directive: Directive, origin: tuple[int, ...]) -> Directive | None:
    """DIRECTIVE at the places its lines had before a patch; None when the patch wrote one.

    Args:
        directive: A directive of the patched file.
        origin: For each line of the patched file, the old file's line it
            is, or 0 for a line the patch added.
    """
    lines = range(directive.line, directive.end[0] + 1)
    if not all(origin[line - 1] for line in lines):
        return None
    at = tuple((origin[line - 1], column) for line, column in directive.at)
    return replace(directive, at=at, end=(origin[directive.end[0] - 1], directive.end[1]))


def _refusal(directive: Directive, allowed: Collection[str]) -> Why | None:
    """Why a patch may not write DIRECTIVE where only ALLOWED may be written; None if it may."""
    name = directive.name
    if never(name):
        return "never"
    if not is_name(name) or name not in allowed:
        return "not_listed"
    if name == LISTEN and any(_is_unix(word) for word in directive.words[1:]):
        return "unix_address"
    return None


def _is_unix(word: str) -> bool:
    """Whether WORD, as it is written, is a ``unix:`` address to nginx."""
    bare = word[1:] if word[0] in QUOTES else word
    return bare.lower().startswith(UNIX)


def check(made: Patched, allowed: Collection[str]) -> None:
    """Hold a patch to the directives it may write.

    Args:
        made: The patch applied to the file's content.
        allowed: The names of the directives a patch may write there.

    Raises:
        NotAllowed: The patched file is not read to its end, or a
            directive in it that the file did not have is not on the
            list, or is a ``listen`` with a ``unix:`` address.
    """
    now = read(made.text)
    if now.problem is not None:
        raise NotAllowed("not_read", now.line)
    # What was read of the old file, also when it is not read to its end: a file that a
    # patch repairs may be one.
    had = set(read(made.old, cut_short=True).directives)
    for directive in now.directives:
        why = _refusal(directive, allowed)
        if why is not None and _as_it_was(directive, made.origin) not in had:
            raise NotAllowed(why, directive.line, directive.name)
