"""Changing a configuration file of a target with a unified diff, for the tool that patches one.

The tool has no command. What it does is the executor's own work, on the
path the call's node resolved (`potka_executor.paths`), in this order:

1. The file is **read** through Incus's file call: its content, its owner,
   its group and its mode. It must be a text file of no more than
   `FILE_CAP` bytes, and so must the patched content.
2. The diff is **applied** here, to what was read, exactly where it says
   or not at all (`potka_executor.diffs`); no program in the target reads
   it.
3. **The directives.** Where the path's files are nginx's configuration,
   the patched content is held to the directives the path lets a patch
   write, never a ``listen`` with a ``unix:`` address among them, and to
   those the file had (`potka_executor.nginx`). A plain path has no such
   rule: the run's registration says of it that nothing a patch can write
   there is run as a command.
4. The content before, the content after and the diff are **kept as
   artifacts**, before anything is written: what the file was is not lost
   with its target.
5. The new content is **written over the file**, whole, through Incus's
   file call. Nothing else is made in the target: no temporary file and no
   backup. A file that exists keeps its owner, its group and its mode when
   it is written over.
6. The path's **validator** runs in the node, as the user and the group
   the path names for it, never as root, under ``timeout``. Status 0: the
   patch stands. Any other status of its own, or an end at its time limit:
   the content that was read is written back, and the model is told
   ``validation_failed`` with the validator's lines that name the file. A
   path without a validator is patched without a check, and the answer
   says so.

What the model is told is an account of fixed keys, as JSON:

- A patch that stands, and one whose check failed: the path as the model
  gave it, the number of hunks, of lines added and of lines removed,
  whether the path has a check, and the names of the three artifacts.
- ``patch_rejected``: the applier's reason and the hunk it is about.
- ``directive_not_allowed``: the reason, the line of the patched file, and
  the directive's name when it has the form of one.

The other errors have no account: ``not_found``, ``not_a_file``,
``too_large`` and ``not_text``, as for the tool that reads a file.

A file that was written and whose state is then not known is not left to
a run that goes on. A write that Incus did not confirm, a validator that
did not run to an end of its own nor to its time limit, a check whose end
was not recorded and a content that could not be written back all end
the call as ``target_unusable``, which closes the run. Nothing more is
tried in the target then.

Where the path as the model gave it and the path its node resolved lie in
patchable paths held to other rules (a link from nginx's configuration to
a plain path), the call is refused as ``link_outside``: nothing is read.
So is a path its node resolves to a unit's file, into a place whose files
are run or into a directory named ``systemd``, wherever the run's patchable
paths lie: the rule a patchable path is held to refuses those by itself.

Between the path's answer and the write the target can change, as for
every tool with a path: what was resolved is the path at that moment.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from concurrent.futures import Executor
from dataclasses import dataclass
from functools import partial
from typing import Any, Final, Protocol

from potka_core.directives import is_name
from potka_incus import client as incus
from potka_tools.arguments import Call, path_arguments
from potka_tools.context import Context, NodeContext, Patchable
from potka_tools.values import within

from potka_executor import diffs, nginx, paths
from potka_executor.errors import Failure
from potka_executor.files import Instead, Reader, content, is_text
from potka_executor.outputs import Stream
from potka_executor.pipeline import Ask, Done, Helper, NoPermit, Permit
from potka_executor.results import HandlerCode

PATCHES: Final = "apply_config_patch"
"""The handler's name, as the tool that patches a file gives it."""
FILE_CAP: Final = 262_144
"""The most bytes of a file that is patched: a configuration file is far below it."""
FORMATS: Final = frozenset({"nginx", "plain"})
"""The formats a patch is held to: nginx's configuration, and files of which nothing is run."""
KILL_AFTER_S: Final = 5
"""The seconds after a validator's time limit at which ``timeout`` kills it."""
KEEP: Final = 262_144
"""The most bytes that are kept of each of a validator's outputs."""
# What stands before and after a path that is named whole: nothing of a name.
_BEFORE: Final = rb"(?<![^\s\"'(\[<=:,;])"
_AFTER: Final = rb"(?![^\s\"')\]>:,;])"

Keep = Callable[[bytes], Awaitable[str]]
"""What has bytes kept as an artifact, and gives the artifact's name."""


class Target(Reader, Protocol):
    """What reads and writes a file of an instance: the Incus client's calls that are used here."""

    def write_file(
        self, name: str, path: str, content: bytes, *, uid: int, gid: int, mode: int
    ) -> None:
        """Write CONTENT over the file at PATH in the instance NAME."""


def entry_of(node: NodeContext, path: str) -> Patchable | None:
    """The patchable path of NODE that PATH is or lies below; None when it is in none.

    There is one at most: no patchable path of a node lies in another.
    """
    return next((entry for entry in node.patchable_paths if within(path, (entry.path,))), None)


def rules(entry: Patchable) -> tuple[object, ...]:
    """What a patch at ENTRY is held to: its format, its directives, its validator and its user.

    The directives are a set: two lists of the same names are the same rules.
    """
    return (
        entry.format,
        None if entry.directives is None else frozenset(entry.directives),
        entry.validator,
        entry.validator_uid,
        entry.validator_gid,
    )


def validator(entry: Patchable, timeout_s: int) -> Helper | None:
    """The command that checks a file patched at ENTRY; None for a path without a check.

    Args:
        entry: A patchable path of a run's registration.
        timeout_s: The seconds the check has before it is ended.
    """
    if entry.validator is None or entry.validator_uid is None or entry.validator_gid is None:
        return None
    return Helper(
        entry.validator, timeout_s, KILL_AFTER_S, KEEP, entry.validator_uid, entry.validator_gid
    )


def validates(call: Call, context: Context, helper: Helper) -> bool:
    """Whether HELPER is the validator of a path that CALL's tool may patch in CALL's node.

    Its program is that path's validator, word for word, and its user and
    its group are the ones the path names for it and not root's. So what
    is run as a validator is a command of the run's registration, as the
    user the registration gives it, and nothing else.
    """
    node = None if call.node is None else context.node(call.node)
    if call.tool.handler != PATCHES or node is None or 0 in (helper.uid, helper.gid):
        return False
    runs = (helper.program, helper.uid, helper.gid)
    return any(
        entry.validator is not None
        and (entry.validator, entry.validator_uid, entry.validator_gid) == runs
        for entry in node.patchable_paths
    )


def _names(path: str) -> re.Pattern[bytes]:
    return re.compile(_BEFORE + re.escape(path.encode()) + _AFTER)


def naming(output: bytes, resolved: str, given: str) -> bytes:
    """The lines of OUTPUT that name the patched file, each with the path as the model gave it.

    A line names the file when it holds the path as the node resolved it,
    or as the model gave it, whole: with nothing of a name before it or
    after it. The resolved path is shown as the given one. A line that
    names neither is left out: what a validator says of other files is
    not the answer to this patch. So is a line in which the resolved path
    still stands where it is not named whole: the model is never shown
    where a link leads. The lines are kept to `KEEP` bytes; the rest is
    left out.

    Args:
        output: What a validator wrote.
        resolved: The file's path as its node resolved it.
        given: The path the model gave.
    """
    there, asked = _names(resolved), _names(given)
    shown, hidden = given.encode(), resolved.encode()
    lines: list[bytes] = []
    size = 0
    for line in output.split(b"\n"):
        if not (there.search(line) or asked.search(line)):
            continue
        named = there.sub(lambda _: shown, line) + b"\n"
        if hidden in named.replace(shown, b""):
            continue
        size += len(named)
        if size > KEEP:
            break
        lines.append(named)
    return b"".join(lines)


def _said(account: dict[str, Any]) -> Stream:
    """ACCOUNT as the text a model is given."""
    text = json.dumps(account, indent=1, ensure_ascii=True) + "\n"
    return Stream.whole(text.encode("ascii"))


@dataclass(frozen=True)
class _Refused:
    """A patch that is not written: the model's error, and its account."""

    code: HandlerCode
    account: dict[str, Any]


def _made(old: str, diff: str, entry: Patchable) -> diffs.Patched | _Refused:
    """OLD with DIFF applied and held to what a patch may write at ENTRY, or why not."""
    try:
        made = diffs.apply(old, diff)
    except diffs.Rejected as rejected:
        return _Refused("patch_rejected", {"reason": rejected.why, "hunk": rejected.hunk})
    if entry.format == "nginx":
        try:
            nginx.check(made, entry.directives or ())
        except nginx.NotAllowed as refused:
            # A name is told only when it has the form of one: anything else is the file's text.
            name = refused.name if refused.name is not None and is_name(refused.name) else None
            account = {"reason": refused.why, "line": refused.line, "directive": name}
            return _Refused("directive_not_allowed", account)
    return made


class Patches:
    """The patcher of the tools' files: each in its call's instance, through Incus."""

    def __init__(
        self,
        client: Target,
        keep: Keep,
        *,
        validator_timeout_s: int,
        threads: Executor | None = None,
    ) -> None:
        """Patch files through CLIENT.

        Args:
            client: The Incus client of the executor's project.
            keep: What has bytes kept as an artifact.
            validator_timeout_s: The seconds a path's validator has
                before it is ended, at least one.
            threads: The threads the file calls wait in, and in which a
                diff is applied; the event loop's own without them.

        Raises:
            ValueError: The time limit is no number of seconds.
        """
        if type(validator_timeout_s) is not int or validator_timeout_s < 1:
            raise ValueError("not the seconds of a time limit")
        self._client: Final = client
        self._keep: Final = keep
        self._timeout_s: Final = validator_timeout_s
        self._threads: Final = threads

    async def patch(self, permit: Permit, call: Call, ask: Ask) -> Done:
        """Change the file CALL names with the diff CALL holds, in the node of CALL, under PERMIT.

        CALL is the permit's call with the path its node resolved: the
        file is read and written at that path, never at the permit's
        call's. The path's validator is run through ASK.

        Raises:
            NoPermit: The permit's work was not started; CALL is not the
                permit's, nor it with its path as a target may have
                resolved it; its tool is not one that patches a file
                with a text; or its path is in no place its node lets a
                tool patch. Nothing is read or written.
            Failure: ``incus_unavailable``: the file was not read.
                ``artifact_unavailable``: the three artifacts were not
                kept; nothing was written. ``target_unusable``: the file
                was written, or its write was asked for, and what it
                holds now is not known to be what a check passed or what
                it held before.
        """
        run, tool = permit.admitted.run, call.tool
        names = path_arguments(tool)
        texts = [name for name, arg in tool.args.items() if arg.type == "text"]
        instance = run.instances.get(call.node or "")
        node = None if call.node is None else run.context.node(call.node)
        own = permit.used and paths.its_own(call, permit.call, run.context)
        patches = tool.handler == PATCHES and len(names) == 1 and len(texts) == 1
        if not own or not patches or instance is None or node is None:
            # Never: the pipeline starts a call's own handler, for a tool that patches a file.
            raise NoPermit("not_allowed")
        path, given = call.values[names[0]], permit.call.values[names[0]]
        diff = call.args[texts[0]]
        entry, asked = entry_of(node, path), entry_of(node, given)
        if entry is None or asked is None or not isinstance(diff, str):
            # Never: both paths passed the rule of a place the tool may patch, and a text is one.
            raise NoPermit("not_allowed")
        if entry.format not in FORMATS:
            # Never: a registration names one of the two formats a patch is held to.
            raise NoPermit("not_allowed")
        if rules(asked) != rules(entry):
            # A link from a path of one kind to a path held to other rules: neither path's
            # rules alone are what the file is, so nothing is read or written.
            return Done(status="error", error="link_outside")
        file = await self._read(instance, path)
        if isinstance(file, str):
            return Done(status="error", error=file)
        if len(file.content) > FILE_CAP:
            return Done(status="error", error="too_large")
        if not is_text(file.content):
            return Done(status="error", error="not_text")
        # Every byte of the file is kept: no line end is read as another, no mark is taken off.
        old = file.content.decode("utf-8")
        made = await self._off(partial(_made, old, diff, entry))
        if isinstance(made, _Refused):
            return Done(status="error", error=made.code, stdout=_said(made.account))
        new = made.text.encode("utf-8")
        if len(new) > FILE_CAP:
            # What is written can be patched again: the patched file is held to the same size.
            return Done(status="error", error="too_large")
        # Kept before anything is written: what the file was is not lost with its target.
        before = await self._keep(file.content)
        after = await self._keep(new)
        change = await self._keep(diff.encode("utf-8"))
        helper = validator(entry, self._timeout_s)
        said = _said(
            {
                "path": given,
                "hunks": made.hunks,
                "lines_added": len(made.added),
                "lines_removed": made.removed,
                "checked": helper is not None,
                "before": before,
                "after": after,
                "diff": change,
            }
        )
        await self._write(instance, path, new, file)
        if helper is None:
            return Done(status="ok", stdout=said)
        checked = await self._checked(ask, helper)
        if checked.status == "ok":
            return Done(status="ok", stdout=said)
        await self._write(instance, path, file.content, file)
        lines = naming(checked.stdout.kept, path, given) + naming(checked.stderr.kept, path, given)
        return Done(
            status="error", error="validation_failed", stdout=said, stderr=Stream.whole(lines)
        )

    async def _off[T](self, work: Callable[[], T]) -> T:
        """What WORK comes to, done off the event loop."""
        return await asyncio.get_running_loop().run_in_executor(self._threads, work)

    async def _read(self, instance: str, path: str) -> incus.File | Instead:
        """The file at PATH in INSTANCE, to one byte more than is patched; or what is there instead.

        Raises:
            Failure: ``incus_unavailable``: Incus did not answer, or not
                about a file.
        """
        read = partial(content, self._client, instance, path, FILE_CAP + 1)
        file: incus.File | Instead | None = None
        try:
            file = await self._off(read)
        except incus.IncusError:
            pass
        if file is None:
            # Raised outside the handlers: the client's error, which names the instance, is
            # not carried along.
            raise Failure("incus_unavailable")
        return file

    async def _write(self, instance: str, path: str, data: bytes, file: incus.File) -> None:
        """Write DATA over the file at PATH in INSTANCE, as the file FILE was owned.

        Raises:
            Failure: ``target_unusable``: Incus did not confirm the
                write, so what the file holds is not known.
        """
        write = partial(
            self._client.write_file,
            instance,
            path,
            data,
            uid=file.uid,
            gid=file.gid,
            mode=file.mode,
        )
        written = False
        try:
            await self._off(write)
            written = True
        except incus.IncusError:
            pass
        if not written:
            raise Failure("target_unusable")

    async def _checked(self, ask: Ask, helper: Helper) -> Done:
        """How the validator HELPER ended, for a file that is written.

        Returns:
            Its end: ``ok``, an ``error`` with its own status, or
            ``timeout`` at its time limit, which fails the check as an
            ``error`` does.

        Raises:
            Failure: ``target_unusable``: it did not run to an end of its
                own nor to its time limit, or its end was not recorded.
                The file holds what no check passed, and nothing more is
                done in its target.
        """
        ended: Done | None = None
        try:
            ended = await ask(helper)
        except Failure:
            pass
        if ended is None:
            raise Failure("target_unusable")
        return ended
