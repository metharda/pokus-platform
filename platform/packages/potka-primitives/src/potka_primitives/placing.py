"""Where a node's declared paths and the places whose files are run really lead.

The paths a fault may write, the paths a tool may patch and the places
whose files are run are all written down before there is a target. In the
target each can be, or hold, a symbolic link. `survey` resolves them there
before anything is changed, and keeps on the nodes what it found:

* a declared path counts as written and as resolved, so a fault may write
  where its declared path really leads;
* a place whose files are run counts as written, as resolved, and with
  whatever a link inside it leads to, so no fault writes there by another
  name (`files.placed` holds a fault to both).

A node on which such a place, or a link inside one, leads to a path a tool
may patch, into one, or to a directory that holds one is refused: what the
agent patches there would be run as a command.

The places are those of `potka_core.places`, and the two directories in
which systemd reads a user's units in the home of every user of the node's
``/etc/passwd``. What a link leads to is a place too, and the links inside
it are followed in turn, until no new one is found. Only symbolic links are:
a hard link of a file, or a directory mounted in two places, is not told.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Final

from potka_core.places import COMMAND_PLACES, SYSTEMD_DIRECTORIES

from potka_primitives.base import Program, under
from potka_primitives.context import Node, Targets
from potka_primitives.errors import Refusal
from potka_primitives.files import REALPATH
from potka_primitives.trees import FIND, GONE
from potka_primitives.values import below

# What the survey runs in every node, beside what the steps of a run name.
PROGRAMS: Final[tuple[Program, ...]] = (REALPATH, FIND)
# Below a home, where systemd reads the user's units.
UNITS_IN_A_HOME: Final = (".config/systemd", ".local/share/systemd")
USERS: Final = "/etc/passwd"
MOST_OF_USERS: Final = 1024 * 1024
# The seconds each of the survey's commands may take.
LIMIT: Final = 10
# How many paths one command is given.
AT_ONCE: Final = 500
_USER: Final = re.compile(rb"(?:[^:\n]*:){5}(/[^:\n]*):[^:\n]*")


def _text(node: Node, said: bytes) -> str:
    """SAID as text; a name that is none could not be asked for again."""
    text = said.decode("utf-8", "replace")
    if text.encode() != said:
        raise Refusal("name_not_text", alias=node.alias)
    return text


def _paths(node: Node, said: bytes, program: str) -> list[str]:
    """The absolute paths in SAID, each ended by a NUL."""
    found = _text(node, said).split("\0")
    if found.pop() != "" or not all(one.startswith("/") for one in found):
        raise Refusal("unexpected_output", alias=node.alias, program=program, status=0)
    return found


def led(node: Node, paths: Sequence[str]) -> list[str]:
    """Where each of PATHS leads in the node, one that is not there as far as it goes.

    Raises:
        Refusal: ``name_not_text``: where one leads is no UTF-8.
            ``command_failed``, ``unexpected_output``, ``timed_out`` or
            ``tool_missing``: it was not learnt.
        TargetFailure: Incus did not do what was asked.
    """
    found: list[str] = []
    for at in range(0, len(paths), AT_ONCE):
        some = paths[at : at + AT_ONCE]
        ran = node.run(["realpath", "-m", "--zero", "--", *some], limit=LIMIT).expect(0)
        ends = _paths(node, ran.stdout, "realpath")
        if len(ends) != len(some):
            raise Refusal("unexpected_output", alias=node.alias, program="realpath", status=0)
        found += ends
    return found


def _links(node: Node, places: Sequence[str]) -> list[str]:
    """Every symbolic link at or below PLACES, of which some may not be there."""
    found: list[str] = []
    for at in range(0, len(places), AT_ONCE):
        some = places[at : at + AT_ONCE]
        ran = node.run(["find", "-P", *some, "-type", "l", "-print0"], limit=LIMIT)
        if ran.exit_code != 1 or GONE.fullmatch(ran.stderr) is None:
            ran.expect(0)
        found += _paths(node, ran.stdout, "find")
    return found


def homes(node: Node) -> list[str]:
    """The home of every user of the node, and root's.

    Raises:
        Refusal: ``file_not_found`` or ``unexpected_output``: the node has no
            ``/etc/passwd`` that could be read. ``name_not_text``.
        TargetFailure: Incus did not give it.
    """
    content = node.read(USERS, most=MOST_OF_USERS + 1).content
    if len(content) > MOST_OF_USERS:
        raise Refusal("unexpected_output", alias=node.alias)
    users = [_USER.fullmatch(line) for line in content.split(b"\n")]
    # Only the home has to be text: a user's own name may be written in any way.
    found = [_text(node, user[1]) for user in users if user is not None]
    return ["/root", *(posixpath.normpath("/" + home.lstrip("/")) for home in found)]


def _in(path: str, places: Collection[str]) -> bool:
    return any(below(path, place) for place in places)


def _surveyed(node: Node, patchable: Sequence[str]) -> Node:
    of_users = [posixpath.join(home, units) for home in homes(node) for units in UNITS_IN_A_HOME]
    written = tuple(dict.fromkeys((*COMMAND_PLACES, *SYSTEMD_DIRECTORIES, *of_users)))
    declared = (*node.writable, *patchable)
    ends_at = led(node, (*declared, *written))
    paths, found = ends_at[: len(declared)], tuple(dict.fromkeys(ends_at[len(declared) :]))
    ends = {*patchable, *paths[len(node.writable) :]}
    run: set[str] = set()
    while found:
        # Held against the patchable paths first: a link to what is above one is not followed.
        if any(below(place, end) or below(end, place) for place in found for end in ends):
            raise Refusal("patch_would_be_run", alias=node.alias)
        looked = run | set(found)
        links = led(node, _links(node, found))
        # Below a place whose links were asked for there is none that is new.
        found = tuple(one for one in dict.fromkeys(links) if not _in(one, looked))
        run = looked | set(links)
    return node.surveyed(
        writable=(*node.writable, *paths[: len(node.writable)]), run={*written, *run}
    )


def survey(
    targets: Targets,
    patchable: Mapping[str, Sequence[str]],
    before: Callable[[], object] = lambda: None,
) -> Targets:
    """The same nodes, each with what its declared paths and command places lead to.

    Only reading commands run, and nothing is changed.

    Args:
        targets: The run's nodes, with the paths a fault may write.
        patchable: By a node's alias, the paths a tool may patch there; a
            node without an entry has none.
        before: Called before each node is asked; what it raises ends the
            survey.

    Raises:
        Refusal: With the node's alias. ``patch_would_be_run``: see the module's first lines.
            ``file_not_found``: the node has no ``/etc/passwd``.
            ``name_not_text``: a home, or a link or where one leads, is no
            UTF-8.
            ``command_failed``, ``unexpected_output``, ``timed_out`` or
            ``tool_missing``: where a path leads was not learnt.
        TargetFailure: Incus did not do what was asked.
        UnknownNode: PATCHABLE names an alias that is no node.
    """
    for alias in patchable:
        targets.node(alias)

    def one(node: Node) -> Node:
        before()
        return under(Refusal, node, lambda: _surveyed(node, patchable.get(node.alias, ())))

    return targets.each(one)
