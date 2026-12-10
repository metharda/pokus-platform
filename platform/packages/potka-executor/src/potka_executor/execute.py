"""A tool's command in a target: run through Incus, and what its end means.

The pipeline starts a command here (`potka_executor.pipeline.Commands`)
and nowhere else, under the call's permit. The command is the list of
arguments potka-tools made, under ``timeout``; it runs as root in the
instance the pipeline names, and no shell reads it. The environment that
is asked for it is the one every command of the platform is given and
nothing else; what Incus and the instance add of their own is not the
executor's. The Incus client is synchronous, so each command runs in a
thread, which touches no run.

How it ended is read from its exit status (GNU ``timeout``'s statuses):

- 0 is ``ok``.
- 124 or 137 once the tool's time limit has passed is ``timeout``: the
  command was ended at its limit, or killed after it. Before the limit
  the same status is the command's own, or a kill by something else,
  and an ``error`` like any other status.
- 125 says ``timeout`` itself failed: the target is unusable. So is a
  status no command under ``timeout`` ends with (below 0, above 255).
- Any other status is an ``error``: 126 and 127 too, the program the
  model asked for that is not there or cannot be run.

``ok``, ``error`` and ``timeout`` are results for the model, and the run
goes on. A command that has not ended when the client's wait does (the
tool's two limits and a grace) cannot be stopped through Incus: the
target is unusable, and the pipeline closes the run. So it is when the
client cannot say whether the command runs: no answer came to the
request to run it, or the wait for it broke.

A failure after a command ran carries what is known of the command (its
status, its outputs when they were read, that its check was started), so
that the row of what was done says it.

No more than the artifact cap is kept of each output, and what is known
of the rest is its size (`potka_incus.client.Incus.exec_capped`).

The tool's check runs after a command that ended by itself, never after
one that reached its time limit. It runs where the command ran, with the
same limits. Its result is told as it is, whatever its status, except
125. Its outputs are no artifacts: no more of them is kept than the
model is shown, and their sizes are known as the command's are.

A command of the executor's own (a helper: the check of a path, a
validator) runs the same way in the call's node, under the same permit.
It is no tool's, so its end is read otherwise: a helper must run to an
answer of its own. Status 0 is ``ok``; any status but those below is the
helper's own answer, given back as an ``error`` with the status for
whoever asked to read. A validator that ends with 124 or 137 once its
time limit has passed is ``timeout``, as a tool's command is: the check
took longer than it may, which its caller reads as a check that failed.
Any other status of ``timeout``'s (124 or 137 before the limit, and
every 124 or 137 of a question about a path), and 126 or 127, a helper
that is not there or cannot be run, say that the target is unusable, as
125 does.

Only two kinds of helper are run, whoever asks: a question about the
path of the permit's call, as root; and the validator of a path that a
tool may patch in the call's node, as the user and the group that path
names for it, which are never root's (`potka_executor.patch.validates`).

A call that is ended from outside while its command runs does not end
the command: it runs on in the target to its own limits, the thread
waits for it and removes its records, and the pipeline closes the run.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Executor
from functools import partial
from typing import Final, Protocol

from potka_incus import client as incus
from potka_incus.environment import ENVIRONMENT
from potka_tools.arguments import Call
from potka_tools.render import render

from potka_executor import paths
from potka_executor.errors import Failure, Word
from potka_executor.outputs import Stream
from potka_executor.patch import validates
from potka_executor.pipeline import MAX_STATUS, Checked, Done, Helper, Known, NoPermit, Permit

AT_THE_LIMIT: Final = (124, 137)
"""The statuses of a command that ``timeout`` ended, or killed after its limit."""
TIMEOUT_FAILED: Final = 125
"""The status with which ``timeout`` says that it failed itself."""
STATUSES: Final = range(256)
"""The statuses a command under ``timeout`` can end with."""
NO_ANSWER: Final = (124, 137, 126, 127)
"""The statuses with which a helper did not run to an answer of its own."""


class Target(Protocol):
    """What runs a command in an instance: the Incus client's one call that is used here."""

    def exec_capped(
        self,
        name: str,
        argv: list[str],
        *,
        keep: int,
        count: int,
        environment: dict[str, str],
        user: int,
        group: int,
        wait: int,
    ) -> incus.Capped:
        """Run ARGV in the instance NAME as USER and GROUP; no more than KEEP of an output."""


def _stream(output: incus.Output) -> Stream:
    return Stream(output.kept, output.size, at_least=output.at_least)


def _no_result(status: int) -> bool:
    """Whether STATUS says that ``timeout`` failed, or is none a command under it ends with."""
    return status == TIMEOUT_FAILED or status not in STATUSES


def _recorded(status: int | None) -> int | None:
    """STATUS when a row can hold it, else None: it is not known in a form that can be kept."""
    return status if status is not None and -MAX_STATUS - 1 <= status <= MAX_STATUS else None


class InTarget:
    """The runner of the tools' commands: each in its call's instance, through Incus."""

    def __init__(
        self,
        client: Target,
        *,
        artifact_cap_bytes: int,
        count_limit_bytes: int,
        grace_s: int,
        threads: Executor | None = None,
    ) -> None:
        """Run commands through CLIENT.

        Args:
            client: The Incus client of the executor's project.
            artifact_cap_bytes: The most bytes that are kept of one
                stream of a command's output.
            count_limit_bytes: How far an output whose size is not
                stated is read on, unkept, to count it.
            grace_s: The seconds a command's end is waited for beyond
                its own two limits, at least one.
            threads: The threads the commands wait in, so that they
                take none from the executor's other work; the event
                loop's own without them.

        Raises:
            ValueError: The two limits are not a cap and a count that
                is no less, or the grace is no number of seconds.
        """
        if type(grace_s) is not int or grace_s < 1:
            raise ValueError("not the seconds of a grace")
        self._client: Final = client
        self._cap, self._count = incus.checked_caps(artifact_cap_bytes, count_limit_bytes)
        self._grace_s: Final = grace_s
        self._threads: Final = threads

    async def __call__(self, permit: Permit, call: Call, instance: str) -> Done:
        """Run the command of CALL in INSTANCE under PERMIT, and its check after it.

        Raises:
            NoPermit: The permit's work was not started; CALL is not the
                permit's, nor it with its path as a target may have
                resolved it; CALL has no command; or INSTANCE is not
                where it runs. Nothing is run.
            Failure: ``target_unusable`` (not ended after its wait, not
                known to have ended, or ``timeout`` failed),
                ``output_lost``, ``incus_unavailable``; with what is
                known of the command when it had run.
        """
        run = permit.admitted.run
        command = render(call)
        where = run.instances.get(call.node or "")
        if command is not None and command.on == "probe_client":
            where = run.conditions.probe_client
        own = permit.used and paths.its_own(call, permit.call, run.context)
        if command is None or not own or instance != where:
            # Never: the pipeline starts a call's own command, where the call runs.
            raise NoPermit("not_allowed")
        wait = command.timeout_s + command.kill_after_s + self._grace_s
        ran = await self._run(instance, wait, command.argv, self._cap, self._count)
        out, err = _stream(ran.stdout), _stream(ran.stderr)
        if ran.exit_code in AT_THE_LIMIT and ran.seconds >= command.timeout_s:
            return Done(status="timeout", stdout=out, stderr=err, exit_code=ran.exit_code)
        check: Checked | None = None
        if command.post_check is not None:
            # No more of the check's outputs is kept than its result shows.
            keep = min(command.max_output_bytes, self._cap)
            checked: incus.Capped | None = None
            lost: Word = "incus_unavailable"
            try:
                checked = await self._run(instance, wait, command.post_check, keep, self._count)
            except Failure as failed:
                lost = failed.failure
            if checked is None:
                # The command had ended: its status and outputs are kept with the check's failure.
                raise Known(lost, exit_code=ran.exit_code, outputs=(out, err), check=True)
            check = Checked(checked.exit_code, _stream(checked.stdout), _stream(checked.stderr))
        if ran.exit_code == 0:
            return Done(status="ok", stdout=out, stderr=err, exit_code=0, post_check=check)
        return Done(
            status="error", stdout=out, stderr=err, exit_code=ran.exit_code, post_check=check
        )

    async def helper(self, permit: Permit, helper: Helper, instance: str) -> Done:
        """Run HELPER in INSTANCE, the node of PERMIT's call; how it ended.

        Returns:
            ``ok`` for status 0; ``timeout`` for a validator ended at its
            time limit; an ``error`` with its status for any other status
            that is the helper's own answer.

        Raises:
            NoPermit: The permit's work was not started, INSTANCE is not
                the node of its call, or HELPER is neither a question
                about the path of its call, as root, nor the validator
                of a path the call's tool may patch in that node, as
                that path's user: nothing is run.
            Failure: As a command's; and ``target_unusable`` for a
                helper that did not run to an answer of its own, nor is
                a validator ended at its time limit, with its status and
                what it wrote.
        """
        call, run = permit.call, permit.admitted.run
        there = call.node is not None and instance == run.instances.get(call.node)
        question = paths.asks(call, helper.program) and (helper.uid, helper.gid) == (0, 0)
        validator = validates(call, run.context, helper)
        if not permit.used or not there or not (question or validator):
            # Never: the pipeline starts a helper for a call whose work it started, in its
            # node, and the helper is a question about that call's own path, or the
            # validator of a path its tool may patch there.
            raise NoPermit("not_allowed")
        wait = helper.timeout_s + helper.kill_after_s + self._grace_s
        keep = min(helper.keep, self._cap)
        ran = await self._run(
            instance, wait, helper.argv, keep, self._count, user=helper.uid, group=helper.gid
        )
        out, err = _stream(ran.stdout), _stream(ran.stderr)
        if validator and ran.exit_code in AT_THE_LIMIT and ran.seconds >= helper.timeout_s:
            # The check took longer than it may: an end its caller reads, as a command's.
            return Done(status="timeout", stdout=out, stderr=err, exit_code=ran.exit_code)
        if ran.exit_code in NO_ANSWER:
            raise Known("target_unusable", exit_code=ran.exit_code, outputs=(out, err))
        if ran.exit_code == 0:
            return Done(status="ok", stdout=out, stderr=err, exit_code=0)
        return Done(status="error", stdout=out, stderr=err, exit_code=ran.exit_code)

    async def _run(
        self,
        instance: str,
        wait: int,
        argv: tuple[str, ...],
        keep: int,
        count: int,
        *,
        user: int = 0,
        group: int = 0,
    ) -> incus.Capped:
        """Run ARGV in INSTANCE, off the event loop, and wait WAIT seconds for its end.

        As root, unless USER and GROUP say who runs it.

        Raises:
            Failure: The client's error, as its word; or a status that
                says ``timeout`` itself failed, or that no command under
                it has. With the status and the outputs where they are
                known.
        """
        start = partial(
            self._client.exec_capped,
            instance,
            list(argv),
            keep=keep,
            count=count,
            environment=dict(ENVIRONMENT),
            user=user,
            group=group,
            wait=wait,
        )
        ended: incus.Capped | None = None
        failed: Word = "incus_unavailable"
        status: int | None = None
        try:
            ended = await asyncio.get_running_loop().run_in_executor(self._threads, start)
        except (incus.OperationTimeout, incus.Unsettled):
            # Not ended after its limit, its kill and the grace, or not known to have ended:
            # Incus cannot stop it.
            failed = "target_unusable"
        except incus.OutputLost as lost:
            # It ran, and the client knows how it ended.
            failed, status = "output_lost", lost.exit_code
        except incus.IncusError:
            failed = "incus_unavailable"
        # Raised outside the handlers: the client's error, which names the instance, is not
        # carried along.
        if ended is None:
            if status is not None and _no_result(status):
                # The same status with its output lost says the same of the target.
                failed = "target_unusable"
            raise Known(failed, exit_code=_recorded(status))
        if _no_result(ended.exit_code):
            raise Known(
                "target_unusable",
                exit_code=_recorded(ended.exit_code),
                outputs=(_stream(ended.stdout), _stream(ended.stderr)),
            )
        return ended
