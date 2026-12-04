"""Reading a file of a target, for the tool that reads one.

The tool has no command: the file is read through Incus's file call, on
the path the call's node resolved (`potka_executor.paths`), so that no
link is followed here. What the model is given is a text file, whole,
and no larger than the tool shows; anything else is its error, in fixed
words:

- ``not_found``: nothing is at the path any more.
- ``not_a_file``: a directory is there, or a link (put there after the
  path was resolved).
- ``too_large``: the file has more bytes than the tool shows. Those
  bytes and one are asked for, and the client ends a read soon after
  them: no file is read to its end because it is large, and one that
  never ends is not read without end.
- ``not_text``: the bytes are not UTF-8, or a NUL is among them.

A file is not cut: the model is given all of it or none.

Each word is the model's only when Incus said that much of the path.
Incus answers "not found" for an instance that is gone as for a file
that is: so the instance is asked for before the word is given, and
an instance that is not there is Incus's failure, as it is for a
command. An answer that names no kind of thing at the path is no
answer about a file.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Executor
from functools import partial
from typing import Final, Literal, Protocol

from potka_incus import client as incus
from potka_tools.arguments import Call, path_arguments

from potka_executor import paths
from potka_executor.errors import Failure
from potka_executor.outputs import Stream
from potka_executor.pipeline import Ask, Done, NoPermit, Permit

READS: Final = "read_file"
"""The handler's name, as the tool that reads a file gives it."""
NO_FILES: Final = frozenset({"directory", "symlink"})
"""What Incus names at a path that is there and is no file."""
Instead = Literal["not_found", "not_a_file"]
"""The model's word for what is at a path instead of a file."""


class Reader(Protocol):
    """What reads a file of an instance: the Incus client's one call that is used here."""

    def read_file(self, name: str, path: str, *, most: int | None = None) -> incus.File:
        """The file at PATH in the instance NAME, no more than MOST bytes of it."""

    def instance(self, name: str) -> incus.Instance:
        """The record of the instance NAME, when the project has it."""


def content(client: Reader, instance: str, path: str, most: int) -> incus.File | Instead:
    """The file at PATH in INSTANCE, or the model's word for what is there instead.

    Args:
        client: The Incus client of the executor's project.
        instance: The instance.
        path: The file's path, as its node resolved it.
        most: The most bytes of it that are read.

    Raises:
        incus.IncusError: Incus did not answer, or not about a file: the
            instance is not there, or what is at the path has no kind
            Incus names.
    """
    try:
        return client.read_file(instance, path, most=most)
    except incus.NotFound:
        # Incus says so of an instance that is gone, too: asked for, such a one raises.
        client.instance(instance)
        return "not_found"
    except incus.WrongKind as wrong:
        if wrong.found not in NO_FILES:
            raise
        return "not_a_file"


def is_text(content: bytes) -> bool:
    """Whether CONTENT is text: UTF-8 without a NUL."""
    if b"\x00" in content:
        return False
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


class Files:
    """The reader of the tools' files: each in its call's instance, through Incus."""

    def __init__(self, client: Reader, *, threads: Executor | None = None) -> None:
        """Read files through CLIENT.

        Args:
            client: The Incus client of the executor's project.
            threads: The threads the reads wait in; the event loop's own
                without them.
        """
        self._client: Final = client
        self._threads: Final = threads

    async def read(self, permit: Permit, call: Call, ask: Ask) -> Done:
        """Read the file CALL names, in the node of CALL, under PERMIT.

        CALL is the permit's call with the path its node resolved: the
        path is read from it, never from the permit's call. Nothing is
        run in the node for it: ASK is not used.

        Raises:
            NoPermit: The permit's work was not started; CALL is not the
                permit's, nor it with its path as a target may have
                resolved it; or its tool is not one that reads a file
                and shows a number of bytes. Nothing is read.
            Failure: ``incus_unavailable``: Incus did not answer, or not
                in its time.
        """
        run = permit.admitted.run
        tool = call.tool
        names = path_arguments(tool)
        instance = run.instances.get(call.node or "")
        shown = tool.max_output_bytes
        own = permit.used and paths.its_own(call, permit.call, run.context)
        reads = tool.handler == READS and len(names) == 1
        if not own or not reads or instance is None or shown is None:
            # Never: the pipeline starts a call's own handler, for a tool that reads a file.
            raise NoPermit("not_allowed")
        # One byte more than is shown says whether the file is larger.
        read = partial(content, self._client, instance, call.values[names[0]], shown + 1)
        file: incus.File | Instead | None = None
        try:
            file = await asyncio.get_running_loop().run_in_executor(self._threads, read)
        except incus.IncusError:
            pass
        if file is None:
            # Raised outside the handlers: the client's error, which names the instance, is
            # not carried along.
            raise Failure("incus_unavailable")
        if isinstance(file, str):
            return Done(status="error", error=file)
        if len(file.content) > shown:
            return Done(status="error", error="too_large")
        if not is_text(file.content):
            return Done(status="error", error="not_text")
        return Done(status="ok", stdout=Stream.whole(file.content))
