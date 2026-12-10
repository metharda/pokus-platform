"""A path in a target: resolved there, and held to the tool's rule again, before a tool acts.

A call's path was checked as a text (`potka_tools.arguments.check`): it is
normal, and it lies in a place its tool may be given. What the path is in
the target the text cannot say: a link on the way, or at its end, leads
wherever it was made to lead. So no tool acts on a path as a model gave
it. First the call's node resolves the path, with one command of the
executor's own::

    timeout --kill-after=5s 10s realpath -e -- <path>

and what it answers is held to the rule the argument passed
(`potka_tools.arguments.resolved`). The tool then acts on the answer: a
link to a place the tool may be given is followed, and a link out of
those places is refused.

How the command's end is read (GNU realpath, coreutils 9.4):

- Status 0 and one line that is an absolute path: the answer. It need not
  pass the rule; a path that does not (a place the tool may not be given,
  a refused root, a name that is not printable ASCII, for a patch a unit or
  a place whose files are run) is the model's ``link_outside``.
- Status 1 with nothing printed and one line of errors that ends with one
  of the three texts of `CANNOT`: the path, or a part of it, is not
  there, is no directory where one must be, or leads in a circle. The
  tool does not act.
- Anything else is no answer of ``realpath``'s: another status, status 0
  with an output that is no single absolute line, or status 1 with
  anything else (the program ends with 1 for an option it does not have,
  too). The target is unusable.

**A tool acts on the first answer or not at all, and why it does not is
read from a second question alone**, where the path would lead::

    timeout --kill-after=5s 10s realpath -m -- <path>

which the program answers whatever of the path exists. It is asked
whenever the tool does not act, whether the first question resolved the
path or not, and its answer is held to the rule like the first: a path
that would lead out of the tool's places is the model's ``link_outside``,
one that would stay in them its ``not_found``. So neither the word nor the
number of questions tells a model whether a name exists in a place its
tool may not be given: behind a link that leads out, a name that is there
and one that is not are both asked twice and are both ``link_outside``.

**A tool that removes has its directory resolved, and the last name is
never followed**: what it removes is the name in that directory, a link
itself and never what a link points to.

**Which tools have a path, and how each is resolved, is a closed table
here** (`RESOLVES`), by the tool's name. A tool with a path that the table
does not name is not carried out at all, so that a tool added to the
registry cannot act on a path nobody resolved.

Between the answer and the tool's act the target can change: what was
resolved is the path at that moment.
"""

from __future__ import annotations

import posixpath
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

from potka_tools.arguments import ArgumentError, Call, path_arguments, resolved
from potka_tools.context import Context
from potka_tools.registry import PATH_MAX, Tool

How = Literal["whole", "directory"]
"""What of a tool's path the target resolves: all of it, or the directory of its last name."""
RESOLVES: Final[Mapping[str, How]] = MappingProxyType(
    {
        "read_file": "whole",
        "list_dir": "whole",
        "apply_config_patch": "whole",
        "remove_file": "directory",
    }
)
"""The tools that have a path, and what is resolved of it."""
PROGRAM: Final = ("realpath", "-e", "--")
"""The command that resolves a path: every part must exist; the path follows."""
WOULD: Final = ("realpath", "-m", "--")
"""The command that says where a path would lead, whatever of it exists."""
TIMEOUT_S: Final = 10
KILL_AFTER_S: Final = 5
KEEP: Final = 4 * PATH_MAX + 256
"""The most bytes kept of the command's outputs: four times the longest path a call names.

The program quotes a path it cannot resolve in its line of errors, and
writes each ``'`` of it as four bytes, so the line is up to four times
the path, with the program's own words.

An answer that is longer is cut, and a cut answer is none: the target is
unusable.
"""
RESOLVED: Final = 0
NOT_THERE: Final = 1
"""The status with which ``realpath`` says that it cannot resolve the path."""
CANNOT: Final = (
    b"No such file or directory",
    b"Not a directory",
    b"Too many levels of symbolic links",
)
"""How ``realpath`` ends the one line in which it says that it cannot resolve a path."""


def known(tool: Tool) -> bool:
    """Whether TOOL has no path, or one that this module knows how to resolve.

    A tool with a path is known when the table names it, it has exactly
    one path argument and a node, and its command, if it has one, runs in
    that node: the path is resolved where the tool acts.
    """
    names = path_arguments(tool)
    if not names:
        return True
    in_node = tool.command is None or tool.command.on == "node"
    return len(names) == 1 and tool.name in RESOLVES and "node" in tool.args and in_node


@dataclass(frozen=True)
class Question:
    """What a call's node is asked to resolve.

    Attributes:
        argument: The name of the call's path argument.
        path: The path the node resolves: the call's path, or its
            directory.
        last: The call's last name, kept as it was asked, when only the
            directory is resolved; None when the whole path is.
    """

    argument: str
    path: str
    last: str | None


def question(call: Call) -> Question | None:
    """What CALL's node must resolve before the call's tool acts; None for a tool without a path.

    Raises:
        ValueError: The tool has a path this module does not know: such a
            tool is never carried out.
    """
    names = path_arguments(call.tool)
    if not names:
        return None
    if not known(call.tool):
        raise ValueError("a tool with a path that is not resolved is not carried out")
    argument = names[0]
    path = call.values[argument]
    if RESOLVES[call.tool.name] == "whole":
        return Question(argument, path, None)
    directory, last = posixpath.split(path)
    return Question(argument, directory, last)


def answer(stdout: bytes) -> str | None:
    """The path ``realpath`` printed with status 0, or None when STDOUT is no answer of its.

    An answer is one line: an absolute path and a line feed, without a
    NUL. A name is any bytes to Linux: one that is no text is given back
    in a form no rule passes, and a line feed inside a name likewise.
    """
    if not stdout.endswith(b"\n"):
        return None
    line = stdout[:-1]
    if not line.startswith(b"/") or b"\x00" in line:
        return None
    return line.decode("utf-8", errors="surrogateescape")


def cannot(stdout: bytes, stderr: bytes) -> bool:
    """Whether ``realpath`` with status 1 said that the path cannot be resolved.

    Nothing printed, and one line of errors: ``realpath: <the path, quoted
    where the program quotes>: <one of the texts of CANNOT>``. The program
    ends with 1 for other reasons too (an option it does not have), in
    other words: those say nothing of the path.
    """
    start = b"realpath: "
    one_line = stderr.endswith(b"\n") and stderr.count(b"\n") == 1
    if stdout or not one_line or not stderr.startswith(start):
        return False
    ends = (b": " + text + b"\n" for text in CANNOT)
    return any(stderr.endswith(end) and len(stderr) > len(start) + len(end) for end in ends)


def asks(call: Call, program: Sequence[str]) -> bool:
    """Whether PROGRAM is one of the two questions about CALL's own path."""
    try:
        asked = question(call)
    except ValueError:
        return False
    return asked is not None and tuple(program) in ((*PROGRAM, asked.path), (*WOULD, asked.path))


def settled(call: Call, context: Context, asked: Question, answered: str) -> Call | None:
    """CALL as its tool acts on it: with the path its node answered, held to the rule.

    Args:
        call: The checked call.
        context: The run's nodes.
        asked: What the node was asked.
        answered: What it answered (`answer`).

    Returns:
        The call with the resolved path, the last name joined on where
        only the directory was resolved; None when that path does not
        pass the argument's rule.
    """
    path = answered if asked.last is None else posixpath.join(answered, asked.last)
    try:
        return resolved(call, context, asked.argument, path)
    except ArgumentError:
        return None


def its_own(call: Call, permitted: Call, context: Context) -> bool:
    """Whether CALL is PERMITTED, or PERMITTED with its path as a target may have resolved it.

    The path CALL holds in the permitted path's place is held to the
    argument's rule once more here, so that whatever is asked to run a
    call runs the permitted one on a path the rule passes, or nothing.
    """
    if call == permitted:
        return True
    names = path_arguments(permitted.tool)
    if len(names) != 1 or set(call.values) != set(permitted.values):
        return False
    try:
        return resolved(permitted, context, names[0], call.values[names[0]]) == call
    except (ArgumentError, ValueError):
        return False
