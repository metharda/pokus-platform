"""``find`` and ``realpath`` of a target, answered from the stand-in's own files.

Only the forms the library calls are answered: what several paths are, the
listing of a tree, the links below several places, and where several paths lead. A command in
another form is nobody's and fails its test. A test holds the answers to
those of the real programs on the same tree.

The stand-in has files, directories and links. A pipe, a socket or a device
is a file of it that `Trees.others` names, and a directory on another file
system one that `Trees.mounts` names.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field

from potka_incus.inside import REALPATH_SAYS, Ended, Execution, Inside, Node, Problem

LISTING = r"%y %m %U %G %s %P\0%l\0"
KINDS = r"%y\0"
LETTERS = {"file": "f", "directory": "d", "symlink": "l"}


@dataclass
class Trees:
    """A node's ``find`` and its ``realpath`` of several paths.

    Attributes:
        within: The node's inside.
        others: Files that are something else, each with the letter ``find``
            has for it (``p`` for a pipe).
        mounts: Directories on which another file system lies.
        lost: Entries that are gone when ``find`` comes to them.
    """

    within: Inside
    others: dict[str, str] = field(default_factory=dict)
    mounts: set[str] = field(default_factory=set)
    lost: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        """Let this object end the node's commands."""
        self.within.answer(self._answer)

    def _at(self, path: str) -> str:
        """Where PATH is: its directory's links are followed, its own name's is not."""
        above, name = posixpath.split(path)
        try:
            return posixpath.join(self.within.realpath(above), name)
        except (Problem, UnicodeDecodeError):
            # A link whose target is no text leads to nothing the stand-in has.
            return path

    def _below(self, path: str, *, stay: bool = False) -> list[str]:
        """The entries at and below PATH, which is not followed; with STAY on its file system."""
        away = tuple(f"{one}/" for one in self.mounts) if stay else ()
        return [
            one
            for one in sorted(self.within.nodes)
            if (one == path or one.startswith(path + "/")) and not one.startswith(away)
        ]

    def _entry(self, path: str, name: str, node: Node) -> bytes:
        kind = self.others.get(path, LETTERS[node.kind])
        size = len(node.content) if kind in "fl" else 0
        mode = 0o777 if kind == "l" else node.mode
        target = node.content if kind == "l" else b""
        said = f"{kind} {mode:o} {node.uid} {node.gid} {size} {name}\0".encode()
        return said + target + b"\0"

    def _why(self, path: str) -> str:
        """The error of a PATH that is not there: below what is no directory it is another."""
        try:
            self.within.realpath(f"{posixpath.dirname(path)}/")
        except Problem as problem:
            return problem.error
        except UnicodeDecodeError:
            pass
        return "ENOENT"

    def _gone(self, paths: list[str]) -> bytes:
        said = (f"find: '{path}': {REALPATH_SAYS[self._why(path)]}\n" for path in paths)
        return "".join(said).encode()

    def _answer(self, within: Inside, asked: Execution) -> Ended | None:
        match asked.argv[3:] if asked.argv[0] == "timeout" else asked.argv:
            case ("find", "-P", *paths, "-maxdepth", "0", "-printf", form) if form == KINDS:
                there = {path: self._below(self._at(path))[:1] for path in paths}
                gone = [path for path, found in there.items() if not found]
                said = b"".join(
                    self._entry(one, "", within.nodes[one])[:1] + b"\0"
                    for found in there.values()
                    for one in found
                )
                return Ended(1 if gone else 0, said, self._gone(gone))
            case ("find", "-P", path, *depth, "-xdev", "-printf", form) if form == LISTING:
                assert depth in ([], ["-maxdepth", "0"]), depth
                at = self._at(path)
                found = self._below(at, stay=True)
                if depth:
                    found = found[:1]
                here = [one for one in found if one not in self.lost]
                gone = [one for one in found if one in self.lost] or ([] if found else [path])
                said = b"".join(
                    self._entry(one, one[len(at) + 1 :], within.nodes[one]) for one in here
                )
                return Ended(1 if gone else 0, said, self._gone(gone))
            case ("find", "-P", *places, "-type", "l", "-print0"):
                gone = [place for place in places if place not in within.nodes]
                links = [
                    one
                    for place in places
                    for one in self._below(place)
                    if within.nodes[one].kind == "symlink"
                ]
                said = b"".join(one.encode() + b"\0" for one in links)
                return Ended(1 if gone else 0, said, self._gone(gone))
            case ("realpath", "-m", "--zero", "--", *paths):
                led, wrong = b"", b""
                for path in paths:
                    try:
                        real = within.canonical(path, missing=True)
                    except Problem:
                        wrong += f"realpath: {path}: Too many levels of symbolic links\n".encode()
                    else:
                        assert real is not None, path
                        led += real.encode() + b"\0"
                return Ended(1 if wrong else 0, led, wrong)
        return None
