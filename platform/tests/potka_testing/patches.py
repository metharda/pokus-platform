"""Unified diffs, and what GNU patch made of each, for the tests of the executor's applier.

`CASES` are files and diffs: written by hand for each thing a diff can
be or get wrong, and made by rule (`made`) for the many ordinary ones.
``tests/fixtures/patch/gnu-patch.jsonl`` keeps what the real program made
of every case, run twice: without fuzz (``--fuzz=0``), and as it runs by
default. Its first line names the program and the two commands; each
other line is one case: its name, a hash of its file and diff, and for
each run the exit status, what the program said and a hash of the file
it wrote.

The kept file is written by this module on a machine that has that
program, and by nothing else, with the package the program is of and the
day::

    python -m potka_testing.patches tests/fixtures/patch/gnu-patch.jsonl \\
        "2.7.6-7build3 (Ubuntu 24.04)" 2026-12-03
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

KEPT: Final = Path(__file__).resolve().parents[1] / "fixtures" / "patch" / "gnu-patch.jsonl"
PROGRAM: Final = "GNU patch 2.7.6"
"""The first line of ``patch --version`` of the program the kept file is of."""
RUN: Final = ("patch", "--force", "--no-backup-if-mismatch", "--reject-file=-", "--output=new")
"""How the program is run on a case's file ``f`` with its diff ``d``; the result is ``new``."""
STRICT: Final = (*RUN, "--fuzz=0", "f", "d")
LOOSE: Final = (*RUN, "f", "d")
TEXT: Final = "one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\nnine\nten\n"
NAMED: Final = ("--- a/f", "+++ b/f")
END: Final = "\\ No newline at end of file"


@dataclass(frozen=True)
class Case:
    """A file's content and a diff for it.

    Attributes:
        name: What the case is.
        old: The file's content.
        diff: The diff.
    """

    name: str
    old: str
    diff: str

    @property
    def inputs(self) -> str:
        """A hash of the content and the diff: the kept file says which case it ran."""
        return digest(f"{self.old}\x00{self.diff}".encode())


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:16]


def split(text: str) -> list[str]:
    """TEXT's lines with their line feeds; lines end at a line feed and at nothing else."""
    parts = text.split("\n")
    last = parts.pop()
    return [part + "\n" for part in parts] + ([last] if last else [])


def unified(old: str, new: str, context: int = 3, *, named: bool = True) -> str:
    """The unified diff that makes NEW of OLD, with CONTEXT lines around each change."""

    def span(start: int, stop: int) -> str:
        length = stop - start
        if length == 1:
            return str(start + 1)
        return f"{start + 1 if length else start},{length}"

    def line(kind: str, text: str) -> str:
        return f"{kind}{text}" if text.endswith("\n") else f"{kind}{text}\n{END}\n"

    was, now = split(old), split(new)
    out = [f"{name}\n" for name in NAMED] if named else []
    matcher = difflib.SequenceMatcher(None, was, now, autojunk=False)
    for group in matcher.get_grouped_opcodes(context):
        first, last = group[0], group[-1]
        out.append(f"@@ -{span(first[1], last[2])} +{span(first[3], last[4])} @@\n")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                out += [line(" ", text) for text in was[i1:i2]]
                continue
            out += [line("-", text) for text in was[i1:i2]]
            out += [line("+", text) for text in now[j1:j2]]
    return "".join(out)


def diff(lines: str) -> str:
    """The diff of LINES, which are written with ``|`` between them; each ends with a line feed."""
    return "".join(f"{line}\n" for line in lines.split("|"))


N: Final = "--- a/f|+++ b/f|"
CHANGED: Final = "@@ -3,3 +3,3 @@| three|-four|+FOUR| five"
FOUR: Final = "@@ -4 +4 @@|-four|+FOUR"
BY_HAND: Final[tuple[tuple[str, str, str], ...]] = (
    ("a line changed", TEXT, N + CHANGED),
    ("no names before the hunk", TEXT, CHANGED),
    ("a diff line and an index line before the names", TEXT,
     "diff --git a/f b/f|index 1111111..2222222 100644|" + N + CHANGED),
    ("words after the header", TEXT, N + "@@ -3,3 +3,3 @@ one| three|-four|+FOUR| five"),
    ("a count left out", TEXT, N + FOUR),
    ("lines added at the start", TEXT, N + "@@ -0,0 +1,2 @@|+zero|+half"),
    ("lines added at the end", TEXT, N + "@@ -10,0 +11 @@|+eleven"),
    ("lines added in the middle", TEXT, N + "@@ -5,0 +6,2 @@|+a|+b"),
    ("lines removed", TEXT, N + "@@ -2,4 +2,2 @@| two|-three|-four| five"),
    ("every line removed", "one\ntwo\n", N + "@@ -1,2 +0,0 @@|-one|-two"),
    ("a file that was empty", "", N + "@@ -0,0 +1,2 @@|+one|+two"),
    ("two hunks", TEXT, N + "@@ -2,2 +2,2 @@|-two|+TWO| three|@@ -8,2 +8,3 @@| eight|+and| nine"),
    ("two hunks that touch", TEXT, N + "@@ -2 +2 @@|-two|+TWO|@@ -3 +3 @@|-three|+THREE"),
    ("the second hunk first", TEXT,
     N + "@@ -8,2 +8,3 @@| eight|+and| nine|@@ -2,2 +2,2 @@|-two|+TWO| three"),
    ("two hunks over the same lines", TEXT,
     N + "@@ -2,3 +2,3 @@| two|-three|+THREE| four|@@ -4,2 +4,2 @@|-four|+FOUR| five"),
    ("the same hunk twice", TEXT, N + FOUR + "|" + FOUR),
    ("a hunk that changes nothing", TEXT, N + "@@ -3,2 +3,2 @@| three| four"),
    ("the hunk two lines too early", TEXT, N + "@@ -1,3 +1,3 @@| three|-four|+FOUR| five"),
    ("the hunk two lines too late", TEXT, N + "@@ -5,3 +5,3 @@| three|-four|+FOUR| five"),
    ("a kept line that is not the file's", TEXT,
     N + "@@ -2,4 +2,4 @@| TWO| three|-four|+FOUR| five"),
    ("a removed line that is not the file's", TEXT, N + "@@ -4 +4 @@|-fourth|+FOUR"),
    ("a hunk beyond the file's end", TEXT, N + "@@ -10,2 +10,2 @@| ten|-eleven|+ELEVEN"),
    ("lines added beyond the file's end", TEXT, N + "@@ -12,0 +13 @@|+thirteen"),
    ("the first line counted as line 0", TEXT, N + "@@ -0,1 +0,1 @@|-one|+ONE"),
    ("where it lands in the new file is wrong", TEXT,
     N + "@@ -3,3 +7,3 @@| three|-four|+FOUR| five"),
    ("fewer lines than the header counts", TEXT, N + "@@ -3,4 +3,4 @@| three|-four|+FOUR| five"),
    ("more lines than the header counts", TEXT, N + "@@ -3,2 +3,2 @@| three|-four|+FOUR| five"),
    ("a header that is none", TEXT, N + "@@ -3,3 @@| three|-four|+FOUR| five"),
    ("no hunk", TEXT, N[:-1]),
    ("a line of words before the names", TEXT, "Change four.|" + N + CHANGED),
    ("a line of words between the hunks", TEXT, N + "@@ -2 +2 @@|-two|+TWO|and then|" + FOUR),
    ("empty lines after the last hunk", TEXT, N + CHANGED + "||"),
    ("an empty line for an empty line that is kept", "one\n\nthree\n",
     N + "@@ -1,3 +1,3 @@| one||-three|+THREE"),
    ("a second file", TEXT, N + FOUR + "|--- a/g|+++ b/g|@@ -1 +1 @@|-one|+ONE"),
    ("the old name is no file", TEXT, "--- /dev/null|+++ b/f|@@ -0,0 +1 @@|+zero"),
    ("the new name is no file", "one\n", "--- a/f|+++ /dev/null|@@ -1 +0,0 @@|-one"),
    ("a new name", TEXT, "diff --git a/f b/g|rename from f|rename to g|--- a/f|+++ b/g|" + FOUR),
    ("a new mode", TEXT, "diff --git a/f b/f|old mode 100644|new mode 100755|" + N + FOUR),
    ("a removed line that looks like a name", "- a\ntwo\n", N + "@@ -1,2 +1 @@|-- a| two"),
    ("an added line that looks like a name", "one\n", N + "@@ -1 +1,2 @@| one|+++ b"),
    ("the last line has no line feed and is changed", "one\ntwo",
     N + f"@@ -1,2 +1,2 @@| one|-two|{END}|+TWO|{END}"),
    ("the last line gets its line feed", "one\ntwo", N + f"@@ -1,2 +1,2 @@| one|-two|{END}|+two"),
    ("the last line loses its line feed", "one\ntwo\n",
     N + f"@@ -1,2 +1,2 @@| one|-two|+two|{END}"),
    ("a last line without a line feed, not said", "one\ntwo", N + "@@ -1,2 +1,2 @@|-one|+ONE| two"),
    ("a line said to have no line feed that has one", "one\ntwo\n",
     N + f"@@ -1,2 +1,2 @@|-one|+ONE| two|{END}"),
    ("a line added after a last line without a line feed", "one\ntwo", N + "@@ -2,0 +3 @@|+three"),
    ("a line without a line feed added before the last", TEXT,
     N + f"@@ -4,2 +4,3 @@| four|+half|{END}| five"),
    ("no line before the words on a line feed", TEXT, N + f"@@ -4 +4 @@|{END}|-four|+FOUR"),
    ("a file with carriage returns and a diff without", "one\r\ntwo\r\nthree\r\n",
     N + "@@ -1,3 +1,3 @@| one|-two|+TWO| three"),
    ("a form feed in a line", "one\x0ctwo\nthree\n",
     N + "@@ -1,2 +1,2 @@| one\x0ctwo|-three|+THREE"),
    ("spaces where the file has a tab", "one\n\ttwo\nthree\n",
     N + "@@ -1,3 +1,3 @@| one|         two|-three|+THREE"),
    ("letters beyond ASCII", "größe 1\nµ 文字\nende\n",
     N + "@@ -1,3 +1,3 @@| größe 1|-µ 文字|+µ 文字 🙂| ende"),
)  # fmt: skip
"""The cases written by hand: a name, the file's content, the diff's lines."""


def _by_hand() -> list[Case]:
    cases = [Case(name, old, diff(lines)) for name, old, lines in BY_HAND]
    cases.append(Case("nothing", TEXT, ""))
    cases.append(Case("the diff has no line feed at its end", TEXT, diff(N + FOUR)[:-1]))
    return cases


WORDS: Final = (
    "worker_processes 2;",
    "events {",
    "    worker_connections 64;",
    "}",
    "http {",
    "    server {",
    "        listen 80;",
    "        root /srv/www;",
    "    }",
    "",
    "# a note",
    "    keepalive_timeout 5;",
)


def _number(*seed: object) -> int:
    """A number that follows from SEED alone, on any machine."""
    return int.from_bytes(hashlib.sha256(repr(seed).encode()).digest()[:8], "big")


def made(index: int) -> Case:
    """The case of number INDEX that is made by rule.

    A file of the lines of `WORDS`, many of them more than once; one to
    three changes; the diff of them with zero to three lines of context.
    Every third case then has its hunks' places moved by a few lines, and
    every third another has one kept line of the diff changed: a program
    that looks around, or gives context up, applies those all the same.
    """
    size = 8 + _number(index, "size") % 24
    was = [WORDS[_number(index, "line", at) % len(WORDS)] for at in range(size)]
    now = list(was)
    for change in range(1 + _number(index, "changes") % 3):
        at = _number(index, "at", change) % len(now)
        kind = _number(index, "kind", change) % 3
        if kind == 0:
            now[at] = f"changed {index}.{change};"
        elif kind == 1:
            now.insert(at, f"added {index}.{change};")
        else:
            del now[at]
    old, new = "".join(f"{line}\n" for line in was), "".join(f"{line}\n" for line in now)
    text = unified(old, new, _number(index, "context") % 4)
    how = ("as it is", "moved", "a kept line changed")[index % 3]
    lines = text.split("\n")
    if how == "moved":
        by = 1 + _number(index, "by") % 3
        lines = [_moved(line, by) if line.startswith("@@") else line for line in lines]
    elif how == "a kept line changed":
        kept = [at for at, line in enumerate(lines) if line.startswith(" ")]
        if kept:
            at = kept[_number(index, "kept") % len(kept)]
            lines[at] = f"{lines[at]} #"
    return Case(f"made {index:02d}, {how}", old, "\n".join(lines))


def _moved(header: str, by: int) -> str:
    """HEADER with both of its places BY lines further down."""
    old, new = header.split(" ")[1:3]

    def down(span: str) -> str:
        start, _, count = span[1:].partition(",")
        return f"{span[0]}{int(start) + by}{',' + count if count else ''}"

    return f"@@ {down(old)} {down(new)} @@"


CASES: Final[tuple[Case, ...]] = (*_by_hand(), *(made(index) for index in range(36)))


def kept() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The kept file: its first line, and its cases by their names."""
    first, *rest = (json.loads(line) for line in KEPT.read_text(encoding="utf-8").splitlines())
    return first, {case["name"]: case for case in rest}


def _ran(case: Case, command: tuple[str, ...]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="potka-patch-") as directory:
        base = Path(directory)
        (base / "f").write_bytes(case.old.encode())
        (base / "d").write_bytes(case.diff.encode())
        ended = subprocess.run(  # noqa: S603 (the machine's own program, on the case's files)
            command,
            cwd=base,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env={"LC_ALL": "C", "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            timeout=30,
            check=False,
        )
        new = base / "new"
        wrote = digest(new.read_bytes()) if ended.returncode == 0 and new.exists() else None
    said = (ended.stdout + ended.stderr).decode("utf-8", errors="replace")
    return {"status": ended.returncode, "said": said, "new": wrote}


def record(path: Path, package: str, day: str) -> None:
    """Run the program on every case and write what it made of each to PATH.

    Raises:
        RuntimeError: The machine's ``patch`` is not the program the kept
            file is of.
    """
    asked = (RUN[0], "--version")
    version = subprocess.run(asked, capture_output=True, check=True, timeout=30).stdout.decode()  # noqa: S603
    if version.splitlines()[0] != PROGRAM:
        raise RuntimeError(f"not {PROGRAM}: {version.splitlines()[0]}")
    first = {
        "program": PROGRAM,
        "package": package,
        "recorded": day,
        "strict": list(STRICT),
        "loose": list(LOOSE),
    }
    lines = [json.dumps(first, ensure_ascii=False)]
    for case in CASES:
        ran = {"strict": _ran(case, STRICT), "loose": _ran(case, LOOSE)}
        lines.append(
            json.dumps({"name": case.name, "inputs": case.inputs, **ran}, ensure_ascii=False)
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


if __name__ == "__main__":
    record(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
