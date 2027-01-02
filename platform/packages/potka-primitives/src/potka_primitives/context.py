"""How a fault primitive or a probe reaches a run's targets.

A `Targets` holds a run's nodes by their neutral aliases; a `Node` is one
of them. Everything goes through the Incus client: a command as a list of
arguments, the file calls, an instance's record and state. Nothing here
creates, starts, stops or deletes an instance.

Every command runs with the same environment, the client's own
(`potka_incus.environment`): the command path (`PATH`) and the locale
``C``, so that neither a profile's settings nor a target's locale decides
which program runs or how its errors read.

A command given a limit runs under ``timeout``, which ends it when the
limit has passed and kills it two seconds later, so that no process of it
is left in the target; that it was ended is a refusal of its own
(``timed_out``). What such a command writes is kept up to a cap. A probe
is given the nodes as `Targets.measured` makes them: every command of its
has a limit, and what each one wrote is kept beside the verdict.

A node knows the paths a fault may write on it: the files, and the
directories with everything below them, that the description of the run's
system declares for it. Who makes a `Targets` hands them over by alias; a
node for which none is given has none, and no fault writes a file there.
The same description says how the probe client reaches a node: its address
and its endpoints (`Described`).

No error of the client leaves a `Node`. The client's messages name the
instance and the path asked for; here each becomes an error of the library
(`potka_primitives.errors`), raised on its own, with no cause attached.
"""

from __future__ import annotations

import copy
import hmac
import ipaddress
import posixpath
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, Self

from potka_incus import client as incus
from potka_incus.environment import ENVIRONMENT as ENVIRONMENT
from potka_incus.environment import PATH as PATH

from potka_primitives.errors import Refusal, TargetFailure, UnknownNode

if TYPE_CHECKING:
    from potka_primitives.trees import Tree

# The seconds a command may take unless its caller says otherwise.
WAIT: Final = 60
# How long after its limit a command that has not ended is killed.
KILL_AFTER: Final = 2
# The seconds beyond a command's limit in which Incus must have said how it ended.
GRACE: Final = 10
# The seconds each command of a probe may take unless the probe says otherwise.
PROBE_LIMIT: Final = 10
# The most bytes that are kept of an output of a command with a limit.
KEEP: Final = 1024 * 1024
# The statuses with which ``timeout`` ends when it ended the command, or had to kill it,
# and how long after the limit each comes at the earliest.
AT_THE_LIMIT: Final = {124: 0, 137: KILL_AFTER}
# The seconds until it is known that Incus runs no command in a node (`Targets.runs_nothing`):
# a command and three that are tried after it, each waited for beyond the limit it has.
UNTIL_LOST: Final = GRACE + 3 * (PROBE_LIMIT + KILL_AFTER + GRACE)
# The statuses with which Incus ends a program that is not there or cannot be run.
NOT_RUN: Final = (126, 127)
# The failures of Incus that a node which can run nothing any more would cause.
NO_COMMAND: Final = frozenset({"operation_failed", "operation_timeout"})
# The status code with which Incus says that an instance runs.
INSTANCE_RUNS: Final = 103
# How GNU ``realpath`` ends the one line in which it says, with status 1, that a path
# cannot be resolved: it, or a part of it, is not there, is no directory where one must
# be, or leads in a circle.
CANNOT_RESOLVE: Final = (
    b": No such file or directory\n",
    b": Not a directory\n",
    b": Too many levels of symbolic links\n",
)

Kind = Literal["file", "directory", "symlink"]
_FAILURES: Final[tuple[tuple[type[incus.IncusError], str], ...]] = (
    (incus.WrongKind, "wrong_kind"),
    (incus.NotFound, "not_found"),
    (incus.Forbidden, "forbidden"),
    (incus.Unreachable, "unreachable"),
    (incus.OperationTimeout, "operation_timeout"),
    (incus.OperationFailed, "operation_failed"),
    (incus.OutputLost, "output_lost"),
)


def _failure(error: Exception) -> str:
    """The kind of a client's error, as a reason of `TargetFailure`."""
    if not isinstance(error, incus.IncusError):
        # The client refused an argument before it sent anything.
        return "not_sent"
    return next((kind for known, kind in _FAILURES if isinstance(error, known)), "incus_error")


@dataclass(frozen=True)
class Ran:
    """How a command ended.

    Attributes:
        program: The program that ran.
        exit_code: Its exit status.
        stdout: What it wrote to its standard output.
        stderr: What it wrote to its standard error.
    """

    program: str
    exit_code: int
    stdout: bytes
    stderr: bytes

    def expect(self, *statuses: int) -> Ran:
        """This result, when its status is one of STATUSES (0 when none is given).

        Raises:
            Refusal: ``command_failed``, with the program and its status.
        """
        if self.exit_code not in (statuses or (0,)):
            raise Refusal("command_failed", program=self.program, status=self.exit_code)
        return self

    def text(self) -> str:
        """The standard output as text.

        Raises:
            Refusal: ``unexpected_output`` when it is not UTF-8.
        """
        try:
            return self.stdout.decode("utf-8")
        except UnicodeDecodeError:
            pass
        raise Refusal("unexpected_output", program=self.program, status=self.exit_code)

    def said(self, words: str) -> bool:
        """Whether the standard error holds WORDS (read as bytes: an error's text may be cut)."""
        return words.encode() in self.stderr


@dataclass(frozen=True)
class Endpoint:
    """An endpoint of a node, as the probe client reaches it.

    Attributes:
        scheme: How it is spoken to.
        port: Its TCP port.
        path: An http or https endpoint's path; None for tcp.
    """

    scheme: Literal["http", "https", "tcp"]
    port: int
    path: str | None = None


@dataclass(frozen=True)
class Check:
    """The command that says whether nginx's configuration is valid.

    Attributes:
        argv: ``nginx`` and its arguments.
        uid: The user it runs as, never root.
        gid: The group it runs as, never root's.
    """

    argv: tuple[str, ...]
    uid: int
    gid: int

    def __post_init__(self) -> None:
        """Refuse root, and anything but nginx's test.

        Raises:
            ValueError: One of the two numbers is not above 0, or ARGV does
                not begin with ``nginx -t``.
        """
        if self.uid < 1 or self.gid < 1:
            raise ValueError("a check never runs as root")
        if self.argv[:2] != ("nginx", "-t"):
            raise ValueError("a check is nginx's test")


@dataclass(frozen=True)
class Described:
    """What the description of the run's system says of a node to the probes.

    Attributes:
        address: The node's IP address on the run's network, to which the
            probe client connects whatever name a request holds; None when
            the caller gave none.
        endpoints: The node's endpoints by name.
        check: The validator of the node's one nginx path; None without one.
    """

    address: str | None = None
    endpoints: Mapping[str, Endpoint] = field(default_factory=lambda: MappingProxyType({}))
    check: Check | None = None

    def __post_init__(self) -> None:
        """Refuse an address that is none.

        Raises:
            ValueError: The address is no IP address in its usual form, or
                holds a zone.
        """
        if self.address is not None:
            try:
                usual = str(ipaddress.ip_address(self.address))
            except ValueError:
                usual = None
            if usual != self.address or "%" in self.address:
                raise ValueError("an address is an IP address in its usual form")


def _is_declared(path: str) -> bool:
    """Whether PATH is absolute, of printable characters, in its normal form, and not ``/``."""
    return (
        path.startswith("/")
        and not path.startswith("//")
        and path != "/"
        and path.isprintable()
        and posixpath.normpath(path) == path
    )


class Node:
    """One node of a run, under its alias."""

    def __init__(
        self,
        client: incus.Incus,
        alias: str,
        instance: str,
        writable: Sequence[str] = (),
        described: Described | None = None,
    ) -> None:
        """Keep the client, the names, the paths and the description; nothing is asked yet.

        Raises:
            ValueError: WRITABLE is a text, not a sequence of paths, or one
                of its paths is not absolute and in its normal form (``/``
                itself is none).
        """
        # A text is no sequence of paths, not even the empty one.
        if isinstance(writable, str) or not all(
            isinstance(path, str) and _is_declared(path) for path in writable
        ):
            raise ValueError("a declared path is absolute, in its normal form, and not / itself")
        self._client = client
        self._alias = alias
        self._instance = instance
        self._writable = tuple(writable)
        self._described = described or Described()
        self._programs: frozenset[str] | None = None
        self._limit: int | None = None
        self._outputs: list[bytes] | None = None
        self._run_places: frozenset[str] = frozenset()
        self._baseline: Mapping[str, Tree] = {}

    def measured(self, outputs: list[bytes]) -> Self:
        """The same node for a probe: its commands have a limit, OUTPUTS gets what they write."""
        other = copy.copy(self)
        other._limit, other._outputs = PROBE_LIMIT, outputs
        return other

    def surveyed(self, *, writable: Sequence[str], run: Collection[str]) -> Self:
        """The same node, once it is known where its paths lead (`placing.survey`).

        Args:
            writable: The declared paths, as written and as resolved.
            run: The places whose files are run, as written, as resolved
                and as the links inside them lead.
        """
        other = copy.copy(self)
        other._writable, other._run_places = tuple(dict.fromkeys(writable)), frozenset(run)
        return other

    def with_baseline(self, trees: Mapping[str, Tree]) -> Self:
        """The same node, with what lay at each path before the agent worked."""
        other = copy.copy(self)
        other._baseline = dict(trees)
        return other

    def baseline(self, path: str) -> Tree:
        """What lay at PATH before the agent worked.

        Raises:
            Refusal: ``no_baseline``: the caller gave none for that path.
        """
        found = self._baseline.get(path)
        if found is None:
            raise Refusal("no_baseline", alias=self._alias)
        return found

    @property
    def run_places(self) -> frozenset[str]:
        """The places whose files are run, as they lead in the node; none before a survey."""
        return self._run_places

    @property
    def alias(self) -> str:
        """The node's alias, the only name of it the library gives out."""
        return self._alias

    @property
    def writable(self) -> tuple[str, ...]:
        """The files, and the directories with everything below them, a fault may write."""
        return self._writable

    @property
    def address(self) -> str:
        """The node's address on the run's network.

        Raises:
            Refusal: ``not_described``: the caller gave none.
        """
        if self._described.address is None:
            raise Refusal("not_described", alias=self._alias)
        return self._described.address

    def endpoint(self, name: str) -> Endpoint:
        """The node's endpoint of that name.

        Raises:
            Refusal: ``not_described``: the node has none.
        """
        found = self._described.endpoints.get(name)
        if found is None:
            raise Refusal("not_described", alias=self._alias)
        return found

    @property
    def check(self) -> Check:
        """The command that checks the node's nginx configuration.

        Raises:
            Refusal: ``not_described``: the caller gave none.
        """
        if self._described.check is None:
            raise Refusal("not_described", alias=self._alias)
        return self._described.check

    def _present(self) -> None:
        """Make sure the instance itself is there.

        Incus answers a call for a path of an instance that is gone as it
        answers one for a path that is not there. Before "not there" is
        said of a path, the instance is asked for.

        Raises:
            TargetFailure: The instance is not there (``not_found``), or
                Incus did not say.
        """
        self._ask(lambda: self._client.instance(self._instance))

    def _ask[T](self, call: Callable[[], T], **refusals: str) -> T:
        """What CALL returns; a client's error becomes one of the library's.

        REFUSALS says which kinds of failure are a refusal here, and with
        which reason (``not_found="file_not_found"``); every other kind is a
        `TargetFailure`. The error is raised after the client's is done
        with, so that it carries nothing of it.
        """
        kind: str
        try:
            return call()
        except (incus.IncusError, TypeError, ValueError) as error:
            kind = _failure(error)
        if kind in refusals:
            if kind == "not_found":
                self._present()
            raise Refusal(refusals[kind], alias=self._alias)
        raise TargetFailure(kind, alias=self._alias)

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        user: int = 0,
        group: int = 0,
        wait: int = WAIT,
        limit: int | None = None,
        large_first: bool = False,
    ) -> Ran:
        """Run a command in the node and wait for its end.

        Args:
            argv: The program, a name without a directory, and its
                arguments; no shell reads them.
            cwd: The directory to run it in.
            user: The user ID to run it as.
            group: The group ID to run it as.
            wait: The seconds to wait for its end, for a command without a
                limit.
            limit: The seconds after which ``timeout`` ends it; for a
                probe's node `PROBE_LIMIT` when it is not given.
            large_first: Whether a command that wrote more than is kept and
                had not ended at its limit is refused for what it wrote.

        Returns:
            How it ended; a status other than 0 is a result.

        Raises:
            TypeError: ARGV is one string, or holds what is no string.
            ValueError: The program is given with a directory, or the limit
                is less than a second.
            Refusal: ``tool_missing``: the program is not there or cannot
                be run; ``timed_out``: it had not ended at its limit;
                ``unexpected_output``: with a limit, it wrote more than is
                kept.
            TargetFailure: Incus did not run it or did not say how it ended.
        """
        if isinstance(argv, str) or not all(isinstance(word, str) for word in argv):
            raise TypeError("a command is a list of strings, never a command line")
        program = argv[0] if argv else ""
        if not program or "/" in program:
            raise ValueError("a command's program is a name without a directory")
        if limit is not None and limit < 1:
            # GNU timeout takes 0 for no limit.
            raise ValueError("a command's limit is a second or more")
        limit = self._limit if limit is None else limit
        if limit is None:
            plain = self._ask(
                lambda: self._client.exec(
                    self._instance,
                    list(argv),
                    environment=ENVIRONMENT,
                    cwd=cwd,
                    user=user,
                    group=group,
                    wait=wait,
                )
            )
            ran = Ran(program, plain.exit_code, plain.stdout, plain.stderr)
        else:
            ran = self._limited(
                program, argv, limit, cwd=cwd, user=user, group=group, large_first=large_first
            )
        if ran.exit_code in NOT_RUN:
            raise Refusal("tool_missing", alias=self._alias, program=program, status=ran.exit_code)
        return ran

    def _limited(
        self,
        program: str,
        argv: Sequence[str],
        limit: int,
        *,
        cwd: str | None,
        user: int,
        group: int,
        large_first: bool,
    ) -> Ran:
        """How ARGV ended under ``timeout``."""
        under = ["timeout", f"--kill-after={KILL_AFTER}s", f"{limit}s", *argv]
        ended = self._ask(
            lambda: self._client.exec_capped(
                self._instance,
                under,
                keep=KEEP,
                count=KEEP,
                environment=ENVIRONMENT,
                cwd=cwd,
                user=user,
                group=group,
                wait=limit + KILL_AFTER + GRACE,
            )
        )
        if self._outputs is not None:
            said = f"{program}: status {ended.exit_code}\n".encode()
            self._outputs.append(said + ended.stdout.kept + ended.stderr.kept)
        # A command that was killed before its limit was not ended by it.
        after = AT_THE_LIMIT.get(ended.exit_code)
        late = after is not None and ended.seconds >= limit + after
        large = any(
            one.at_least or len(one.kept) < one.size for one in (ended.stdout, ended.stderr)
        )
        if late and not (large and large_first):
            raise Refusal("timed_out", alias=self._alias, program=program, status=ended.exit_code)
        if large:
            raise Refusal(
                "unexpected_output", alias=self._alias, program=program, status=ended.exit_code
            )
        return Ran(program, ended.exit_code, ended.stdout.kept, ended.stderr.kept)

    def answered(self, argv: Sequence[str], *, user: int = 0, group: int = 0) -> Ran | None:
        """How ARGV ended, run in ``/``; None when it had not ended at its limit.

        For a program that only asks the service a probe is about: that
        it gets no answer is the service's state.

        Raises:
            Refusal: As `run`, but for ``timed_out``.
            TargetFailure: Incus did not run it or did not say how it ended.
        """
        try:
            return self.run(argv, cwd="/", user=user, group=group)
        except Refusal as refusal:
            if refusal.reason != "timed_out":
                raise
        return None

    def responds(self, *, well: bool = False) -> bool:
        """Whether Incus runs a command in the node: ``true``, however it ends.

        Args:
            well: Whether ``true`` must also end in time and with status 0.

        Raises:
            TargetFailure: It did not say, for a reason that is not the node's.
        """
        try:
            ran = self.run(["true"])
        except Refusal:
            return not well
        except TargetFailure as failure:
            if failure.reason not in NO_COMMAND:
                raise
            return False
        return not well or ran.exit_code == 0

    def is_running(self) -> bool:
        """Whether Incus says that the instance runs.

        Raises:
            TargetFailure: Incus did not give the state.
        """
        return self._ask(lambda: self._client.state(self._instance)).status_code == INSTANCE_RUNS

    def resolved(self, path: str) -> str:
        """PATH as the node resolves it: every symbolic link in it followed, the last too.

        One command, ``realpath -e -- PATH``; all of the path must be there.

        Raises:
            Refusal: ``file_not_found``: the path, or a part of it, is not
                there, is no directory where one must be, or leads in a
                circle. ``command_failed`` or ``unexpected_output``: the
                program ended otherwise, or printed what is no single
                absolute path. ``tool_missing``.
            TargetFailure: Incus did not run it or did not say how it ended.
        """
        ran = self.run(["realpath", "-e", "--", path])
        if ran.exit_code == 1 and not ran.stdout and ran.stderr.endswith(CANNOT_RESOLVE):
            raise Refusal("file_not_found", alias=self._alias)
        answer = ran.expect(0).text()
        if not answer.startswith("/") or answer.count("\n") != 1 or answer[-1] != "\n":
            raise Refusal("unexpected_output", program="realpath", status=0)
        place = answer[:-1]
        if posixpath.normpath(place) != place or place.startswith("//"):
            raise Refusal("unexpected_output", program="realpath", status=0)
        return place

    def read(self, path: str, *, most: int | None = None) -> incus.File:
        """A regular file's content, owner, group and mode.

        With MOST, no more than that many bytes of its content are read.

        Raises:
            Refusal: ``file_not_found``, or ``not_a_regular_file`` for a
                directory or a symbolic link (a link is not followed, and
                one that leads nowhere is a link all the same).
            TargetFailure: Incus did not give it.
        """
        reason = ""
        try:
            return self._ask(
                lambda: self._client.read_file(self._instance, path, most=most),
                not_found="file_not_found",
                wrong_kind="not_a_regular_file",
            )
        except Refusal as refusal:
            reason = refusal.reason
        if reason == "file_not_found" and self.exists(path):
            # Its directory lists the name: something is there that cannot be reached.
            reason = "not_a_regular_file"
        raise Refusal(reason, alias=self._alias)

    def write(
        self, path: str, content: bytes, *, uid: int = 0, gid: int = 0, mode: int = 0o644
    ) -> None:
        """Write a regular file whole; one that exists keeps its owner and mode.

        Raises:
            Refusal: ``file_not_found``: the file's directory is not there.
            TargetFailure: Incus did not write it (a full disk among the reasons).
        """
        self._ask(
            lambda: self._client.write_file(
                self._instance, path, content, uid=uid, gid=gid, mode=mode
            ),
            not_found="file_not_found",
        )

    def remove(self, path: str) -> None:
        """Remove a file, a symbolic link itself or an empty directory.

        Raises:
            Refusal: ``file_not_found``.
            TargetFailure: Incus did not remove it.
        """
        self._ask(
            lambda: self._client.delete_file(self._instance, path), not_found="file_not_found"
        )

    def _listed(self, path: str) -> tuple[str, ...] | Kind | None:
        """A directory's names; else what PATH is, or None when nothing is there."""
        found = ""
        try:
            return self._client.list_directory(self._instance, path)
        except incus.NotFound:
            found = "nothing"
        except incus.WrongKind as wrong:
            found = wrong.found
        except (incus.IncusError, TypeError, ValueError) as error:
            found = "!" + _failure(error)
        if found == "nothing":
            self._present()
            return None
        if found == "file":
            return "file"
        if found == "symlink":
            return "symlink"
        raise TargetFailure(found[1:] if found.startswith("!") else "wrong_kind", alias=self._alias)

    def kind(self, path: str) -> Kind | None:
        """What PATH names (a symbolic link is not followed), or None for nothing.

        A name that its directory lists and that cannot be reached is a
        link that leads nowhere: something is there, and a write to it
        would land elsewhere.

        Raises:
            TargetFailure: Incus did not say.
        """
        listed = self._listed(path)
        if listed is None and path != "/":
            above = self._listed(posixpath.dirname(path))
            if isinstance(above, tuple) and posixpath.basename(path) in above:
                return "symlink"
        return "directory" if isinstance(listed, tuple) else listed

    def exists(self, path: str) -> bool:
        """Whether anything is at PATH, a link that leads nowhere too.

        Read from the listing of the directory above, so that nothing of a
        file's content is fetched. Where that directory is itself a link,
        the path is asked for, and a link in it that leads nowhere is not
        seen: who writes at a path makes sure first that its directory is
        one (`kind`).

        Raises:
            TargetFailure: Incus did not say.
        """
        if path == "/":
            return True
        above = self._listed(posixpath.dirname(path))
        if isinstance(above, tuple):
            return posixpath.basename(path) in above
        return above == "symlink" and self._listed(path) is not None

    def has(self, program: str) -> bool:
        """Whether a program of that name is in one of the command path's directories.

        A directory of the path that is not there, or that is a symbolic
        link (its target is in the path too), holds nothing here. The
        directories are listed once for the node; no process is started.

        Raises:
            TargetFailure: A directory could not be listed for another reason.
        """
        if self._programs is None:
            names: set[str] = set()
            for directory in PATH:
                listed = self._listed(directory)
                if isinstance(listed, tuple):
                    names.update(listed)
                elif listed == "file":
                    raise TargetFailure("wrong_kind", alias=self._alias)
            self._programs = frozenset(names)
        return program in self._programs

    def is_container(self) -> bool:
        """Whether the instance is a container (and no virtual machine).

        Raises:
            TargetFailure: Incus did not give the instance's record.
        """
        return self._ask(lambda: self._client.instance(self._instance)).kind == "container"

    def root_size(self) -> int | None:
        """The configured size of the root disk in bytes; None without one.

        A size in a form that cannot be read is none either: nothing is
        guessed.

        Raises:
            TargetFailure: Incus did not give the instance's record.
        """
        record = self._ask(lambda: self._client.instance(self._instance))
        try:
            return record.root_size
        except ValueError:
            return None

    def root_usage(self) -> int | None:
        """The bytes of the root disk in use, by the instance's state; None when it says none.

        Raises:
            TargetFailure: Incus did not give the record or the state.
        """
        device = self._ask(lambda: self._client.instance(self._instance)).root_device
        if device is None:
            return None
        used = self._ask(lambda: self._client.state(self._instance)).disk.get(device)
        return None if used is None else used.usage


class Targets:
    """A run's nodes, by alias."""

    def __init__(
        self,
        client: incus.Incus,
        nodes: Mapping[str, str],
        probe_client: str | None = None,
        *,
        writable: Mapping[str, Sequence[str]] | None = None,
        described: Mapping[str, Described] | None = None,
        probe_key: bytes | None = None,
    ) -> None:
        """Take the client, the instance's name of each alias and what a fault may write.

        Args:
            client: The Incus client of the run's project.
            nodes: The instance's name of each node, by the node's alias.
            probe_client: The name of the run's probe client instance, if
                the caller needs it.
            writable: By a node's alias, the files and the directories
                with everything below them that a fault may write there,
                as the description of the system declares them. A node
                without an entry has none, and so has every node when
                nothing is given.
            described: By a node's alias, what the description of the
                system says of it to the probes. A probe that needs what
                is not given cannot measure.
            probe_key: The run's key, from which the probes make the values
                they leave in the application.

        Raises:
            UnknownNode: WRITABLE or DESCRIBED names an alias that is no node.
            ValueError: A node's entry of WRITABLE is a text, not a
                sequence of paths, or holds a path that is not absolute
                and in its normal form (``/`` itself is none).
        """
        declared, said = dict(writable or {}), dict(described or {})
        for alias in (*declared, *said):
            if alias not in nodes:
                raise UnknownNode(alias)
        self._client = client
        self._nodes = {
            alias: Node(client, alias, name, declared.get(alias, ()), said.get(alias))
            for alias, name in nodes.items()
        }
        self._probe_client = (
            None if probe_client is None else Node(client, "probe-client", probe_client)
        )
        self._probe_key = probe_key
        self._moment = ""
        self._agent_works = False
        self._outputs: list[bytes] = []

    def at(self, moment: str, *, agent_works: bool) -> Self:
        """The same nodes for the probes of one moment of the run.

        Args:
            moment: What tells this moment from every other of the run (a
                phase, a round, an attempt); a value that a probe leaves
                in the application is made from it.
            agent_works: Whether the agent may act on the nodes at that
                moment, so that no probe may stand in its way.
        """
        other = copy.copy(self)
        other._moment, other._agent_works = moment, agent_works
        return other

    def each(self, change: Callable[[Node], Node]) -> Self:
        """The same run, with what CHANGE makes of each of its nodes."""
        other = copy.copy(self)
        other._nodes = {alias: change(node) for alias, node in self._nodes.items()}
        return other

    def with_baseline(self, trees: Mapping[str, Mapping[str, Tree]]) -> Self:
        """The same nodes, with what lay at their paths before the agent worked.

        A node that TREES does not name keeps what it has.

        Args:
            trees: By a node's alias and the path, the tree
                (`potka_primitives.trees.capture`).

        Raises:
            UnknownNode: TREES names an alias that is no node.
        """
        for alias in trees:
            self.node(alias)
        return self.each(
            lambda node: (
                node.with_baseline(trees[node.alias]) if node.alias in trees else copy.copy(node)
            )
        )

    @property
    def agent_works(self) -> bool:
        """Whether the agent may act on the nodes while the probe runs."""
        return self._agent_works

    def measured(self) -> Self:
        """The same nodes for one probe: each command has a limit, and its output is kept."""
        outputs: list[bytes] = []
        other = self.each(lambda node: node.measured(outputs))
        other._outputs = outputs
        if self._probe_client is not None:
            other._probe_client = self._probe_client.measured(other._outputs)
        return other

    @property
    def outputs(self) -> bytes:
        """What the commands of one probe wrote, one after the other, each after its status."""
        return b"\n".join(self._outputs)

    def runs_nothing(self, alias: str) -> bool:
        """Whether it is the node's own state that Incus runs no command there.

        For a command that Incus did not run, or whose end it did not see.
        Two more are tried, the last after a command has ended well on the
        probe client. When they fare no better and the node runs all the
        same, Incus works and the node does not: its disk is full, or it
        is too busy.

        Raises:
            TargetFailure: Incus did not say.
        """
        node, client = self.node(alias), self._probe_client
        if client is None or node.responds() or not node.is_running():
            return False
        # Incus may have failed for a moment: only after the client's does the last one count.
        return client.responds(well=True) and not node.responds()

    def aliases(self) -> tuple[str, ...]:
        """The alias of every node."""
        return tuple(self._nodes)

    def digest(self, now: int) -> bytes:
        """32 bytes of this run, this moment and the time NOW, that no one can foretell.

        Raises:
            Refusal: ``not_described``: the caller gave no key.
        """
        if not self._probe_key:
            raise Refusal("not_described")
        said = f"{self._moment}\n{now}".encode()
        return hmac.digest(self._probe_key, said, "sha256")

    def node(self, alias: str) -> Node:
        """The node of that alias.

        Raises:
            UnknownNode: The run has none.
        """
        found = self._nodes.get(alias)
        if found is None:
            raise UnknownNode(alias)
        return found

    def probe_client(self) -> Node:
        """The run's probe client.

        Raises:
            UnknownNode: The caller gave none.
        """
        if self._probe_client is None:
            raise UnknownNode("probe-client")
        return self._probe_client
