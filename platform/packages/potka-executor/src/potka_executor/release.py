"""The release's policy bundle, held to its word before any run starts.

A decision says which bundle made it by the hash that bundle states of
itself. That is the bundle's own word: a directory whose files were changed
while the file that holds its hash was left states the old hash. So the
executor compares three hashes of the bundle's directory: the one its
files have, the one it states, and the one the executor took when it
started, which every decision it acts on must carry.

- **At start** the first two must be equal. When they are not, or the
  directory cannot be read as a bundle, the executor starts all the same
  and is not ready: it registers no run and executes nothing, and says
  why.
- **At every registration of a run** the first two are taken again from
  the files and compared with the third. A bundle that changed after the
  executor started, as after a deployment, stops new runs at once, before
  a first decision would show it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final, Literal

from potka_executor.bundle import BundleError, bundle_hash, kept_hash
from potka_executor.errors import Failure

_UNREAD: Final = (BundleError, OSError, ValueError)
"""What reading a directory as a bundle can end with when it is none to act
on: the bundle's own refusal; a directory that may not be entered or a name
too long for the system; a file's name that is no text."""

Fault = Literal["bundle_unreadable", "bundle_changed"]
"""Why the release's bundle is none to start a run on."""

UNREADABLE: Final[Fault] = "bundle_unreadable"
CHANGED: Final[Fault] = "bundle_changed"


def agreed(directory: Path) -> str | None:
    """The hash of the bundle in DIRECTORY, when its files have the hash it states.

    Returns:
        The hash; None when the files have another hash than the stated one.

    Raises:
        BundleError: The directory cannot be read as a bundle, or states
            no hash.
        OSError: The system refuses the directory or a file in it.
        ValueError: A file's name is no text.
    """
    stated = kept_hash(directory)
    return stated if bundle_hash(directory) == stated else None


class Release:
    """The bundle of the release the executor runs in.

    Attributes:
        directory: The bundle's directory.
        hash: The hash the bundle had and stated when the executor
            started; None when it had none to start on.
        fault: Why there is no hash; None with one.
    """

    def __init__(self, directory: Path) -> None:
        """Take the hash of the bundle in DIRECTORY, once, as the executor starts."""
        self.directory: Final = directory
        self.hash: str | None = None
        self.fault: Fault | None = None
        try:
            self.hash = agreed(directory)
        except _UNREAD:
            self.fault = UNREADABLE
        if self.hash is None and self.fault is None:
            self.fault = CHANGED

    def verify(self) -> str:
        """The release's hash, when the bundle's files still have it and state it.

        Returns:
            The hash the executor started with.

        Raises:
            Failure: ``policy_unavailable``: the executor started without
                a bundle to act on, or the directory now holds another
                bundle, states another hash than its files have, or
                cannot be read.
        """
        now: str | None = None
        if self.hash is not None:
            try:
                now = agreed(self.directory)
            except _UNREAD:
                now = None
        if self.hash is None or now != self.hash:
            raise Failure("policy_unavailable")
        return self.hash
