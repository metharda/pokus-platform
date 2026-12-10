from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from potka_ci import repo
from potka_ci.repo import GitError, git, git_bytes

TWO_LINES = (
    b"fatal: not a git repository (or any parent up to mount point /)\n"
    b"Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n"
)


def refusing(stderr: bytes) -> Callable[[Path, Sequence[str]], subprocess.CompletedProcess[bytes]]:
    """A stand-in for git that refuses every command with STDERR."""

    def run(root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(["git", "-C", str(root), *args], 128, b"", stderr)

    return run


@pytest.mark.parametrize(
    ("stderr", "said"),
    [
        (
            TWO_LINES,
            "fatal: not a git repository (or any parent up to mount point /) "
            "Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).",
        ),
        (b"\n  fatal: one\r\n\r\n\tand  two  \r\n\n", "fatal: one and  two"),
        (
            b"fatal: this operation must be run in a work tree\n",
            "fatal: this operation must be run in a work tree",
        ),
    ],
    ids=["two lines", "empty lines and carriage returns", "one line"],
)
def test_a_refusal_of_git_s_is_one_line_after_its_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stderr: bytes, said: str
) -> None:
    monkeypatch.setattr(repo, "_run", refusing(stderr))
    for call in (git_bytes, git):
        with pytest.raises(GitError) as raised:
            call(tmp_path, ["rev-parse", "--show-toplevel"])
        assert str(raised.value) == f"git rev-parse --show-toplevel: {said}"
