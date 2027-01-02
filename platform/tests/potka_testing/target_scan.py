"""The programs by which a node is scanned, answered from the stand-in's own files.

``find`` with the two expressions of `potka_injector.scan` (names, and
contents through a ``grep`` of its own), ``find`` for the shell histories,
``date``, and the texts of the other programs, which a test sets. The
expressions are read as far as the scan uses them and no further: a command
in another form is nobody's and fails its test. That the real programs read
them alike is another test's.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field

from potka_incus.inside import Ended, Execution, Inside

GREP = ("grep", "--text", "--only-matching", "--with-filename", "--null", "--devices=skip")
CONTENT = ("--extended-regexp", "-e")
TEXTS = {
    ("journalctl", "--no-pager"): "journal",
    ("ps", "axww"): "processes",
    ("ps", "axeww"): "environments",
    ("systemctl", "show-environment"): "environment",
    ("cat", "--"): "mounts",
    ("find", "/sys/devices/virtual/block"): "disks",
}


@dataclass
class Scanned:
    """A node's programs for the scan.

    Attributes:
        within: The node's inside.
        texts: What the other programs write, by a word for each; the
            journal has its writers' names and command lines beside its text.
        second: The node's clock.
        ends: A command's own end, by the first two words of its argv.
        gone: Files that vanish before ``grep`` comes to them.
        asked: Every command that was answered here, in order.
    """

    within: Inside
    texts: dict[str, bytes] = field(default_factory=dict)
    second: int = 1_800_000_000
    ends: dict[tuple[str, str], Ended] = field(default_factory=dict)
    gone: set[str] = field(default_factory=set)
    asked: list[tuple[str, ...]] = field(default_factory=list)
    _then: dict[int, dict[str, bytes]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Let this object end the node's commands."""
        self.within.answer(self._answer)

    def _files(self) -> dict[str, bytes]:
        return {path: one.content for path, one in self.within.nodes.items() if one.kind == "file"}

    def _below(self, places: list[str], expression: list[str]) -> tuple[list[str], list[str]]:
        """What lies below PLACES but for what EXPRESSION prunes, and the rest of it."""
        end = expression.index(")")
        tests = [one.split() for one in " ".join(expression[1:end]).split(" -o ")]
        # A directory that only has the name of a file that is put away is looked into.
        away = [one[-1] for one in tests if one[:-1] == ["-path"]]
        files = [one[-1] for one in tests if one[:-1] == ["-type", "f", "-path"]]
        assert len(away) + len(files) == len(tests), expression
        assert expression[end + 1 : end + 3] == ["-prune", "-o"], expression
        found = [
            path
            for path in sorted(self.within.nodes)
            if any(path == one or path.startswith(one.rstrip("/") + "/") for one in places)
            and not any(path == one or path.startswith(one + "/") for one in away)
            and not (
                self.within.nodes[path].kind == "file"
                and any(fnmatch.fnmatchcase(path, one) for one in files)
            )
        ]
        return found, expression[end + 3 :]

    def _missing(self, paths: list[str], program: str = "find") -> bytes:
        return "".join(f"{program}: '{one}': No such file or directory\n" for one in paths).encode()

    def _names(self, root: str, expression: list[str]) -> Ended:
        found, rest = self._below([root], expression)
        assert rest[0] == "(" and rest[-3:] == [")", "-printf", r"%p\0%l\0"], rest
        names, links = " ".join(rest[1:-3]).split(" ) -o ( ")
        said = b""
        for path in found:
            one = self.within.nodes[path]
            leads = one.content.decode() if one.kind == "symlink" else ""
            if self._any(names, "-name", path.rpartition("/")[2]) or (
                one.kind == "symlink" and self._any(links, "-lname", leads)
            ):
                said += path.encode() + b"\0" + leads.encode() + b"\0"
        return Ended(0, said)

    @staticmethod
    def _any(expression: str, test: str, text: str) -> bool:
        """Whether one of the patterns of EXPRESSION, all of TEST, is TEXT's."""
        patterns = expression.strip("() ").split(" -o ")
        assert all(one.startswith(f"{test} ") for one in patterns), expression
        return any(fnmatch.fnmatchcase(text, one.removeprefix(f"{test} ")) for one in patterns)

    @staticmethod
    def _grepped(pattern: str, text: bytes) -> list[bytes]:
        """What ``grep`` writes of TEXT: at each place the longest of the alternatives."""
        kinds, found, at = [re.compile(one.encode()) for one in pattern.split("|")], [], 0
        while at < len(text):
            longest = max((len(m[0]) for one in kinds if (m := one.match(text, at))), default=0)
            if longest:
                found.append(text[at : at + longest])
            at += longest or 1
        return found

    def _contents(self, asked: list[str]) -> Ended:
        at = asked.index("(")
        places = [
            self.within.canonical(one, missing=True) or one if one in self.within.nodes else one
            for one in asked[:at]
        ]
        found, rest = self._below(places, asked[at:])
        assert rest[:2] == ["-type", "f"], rest
        rest, files = rest[2:], self._files()
        if rest[0] == "-newerct":
            # A file changed in the second it was asked for counts as changed since the one
            # before; before the first second that was asked for, nothing was there.
            then = self._then.get(int(rest[1].removeprefix("@")) + 1, {})
            files = {path: held for path, held in files.items() if then.get(path) != held}
            rest = rest[2:]
        assert rest[:2] == ["-size", f"-{64 * 1024 * 1024 + 1}c"], rest
        assert tuple(rest[2:11]) == ("-exec", *GREP, *CONTENT), rest
        assert rest[12:] == ["--", "{}", "+"], rest
        looked = [path for path in found if path in files and path not in self.gone]
        said = b"".join(
            path.encode() + b"\0" + one + b"\n"
            for path in looked
            for one in self._grepped(rest[11], files[path])
        )
        lost = [one for one in places if one not in self.within.nodes and one != "/"]
        why = self._missing(lost) + self._missing(
            [one for one in found if one in self.gone], "grep"
        )
        return Ended(0 if said and not why else 1, said, why)

    def _answer(self, within: Inside, execution: Execution) -> Ended | None:
        argv = execution.argv[3:] if execution.argv[0] == "timeout" else execution.argv
        known = TEXTS.get((argv[0], argv[1] if len(argv) > 1 else ""))
        ended: Ended | None = None
        match argv:
            case ("date", "+%s"):
                self._then.setdefault(self.second, self._files())
                ended = Ended(0, f"{self.second}\n".encode())
            case ("find", "-P", root, "(", *expression) if expression[-2] == "-printf":
                ended = self._names(root, ["(", *expression])
            case ("find", "-H", *asked):
                ended = self._contents(asked)
            case ("find", "-P", *paths, "-maxdepth", "0", "!", "-type", "d", "-print0"):
                there = [one for one in paths if one in within.nodes]
                kept = [one for one in there if within.nodes[one].kind != "directory"]
                ended = Ended(
                    1 if len(there) < len(paths) else 0,
                    b"".join(one.encode() + b"\0" for one in kept),
                    self._missing([one for one in paths if one not in within.nodes]),
                )
            case ("journalctl", *_, "--namespace=*", _, fields) if fields.endswith(
                ",SYSLOG_IDENTIFIER,_COMM,_CMDLINE"
            ):
                said = [self.texts.get(one, b"") for one in ("journal", "writers", "command lines")]
                ended = Ended(0, b"\n".join(said))
            case _ if known is not None:
                ended = Ended(0, self.texts.get(known, b""))
        if ended is None:
            return None
        self.asked.append(tuple(argv))
        return self.ends.get((argv[0], argv[1]), ended)
