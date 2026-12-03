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
from potka_tools.render import Command, render

from potka_executor.errors import Failure, Word
from potka_executor.outputs import Stream
from potka_executor.pipeline import MAX_STATUS, Checked, Done, Known, NoPermit, Permit

AT_THE_LIMIT: Final = (124, 137)
"""The statuses of a command that ``timeout`` ended, or killed after its limit."""
TIMEOUT_FAILED: Final = 125
"""The status with which ``timeout`` says that it failed itself."""
STATUSES: Final = range(256)
"""The statuses a command under ``timeout`` can end with."""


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
        wait: int,
    ) -> incus.Capped:
        """Run ARGV in the instance NAME and keep no more than KEEP bytes of each output."""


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

    async def __call__(self, permit: Permit, command: Command, instance: str) -> Done:
        """Run COMMAND in INSTANCE under PERMIT, and its check after it; how they ended.

        Raises:
            NoPermit: The permit's work was not started, or COMMAND or
                INSTANCE is not its call's: nothing is run.
            Failure: ``target_unusable`` (not ended after its wait, not
                known to have ended, or ``timeout`` failed),
                ``output_lost``, ``incus_unavailable``; with what is
                known of the command when it had run.
        """
        call, run = permit.call, permit.admitted.run
        where = run.instances.get(call.node or "")
        if command.on == "probe_client":
            where = run.conditions.probe_client
        if not permit.used or command != render(call) or instance != where:
            # Never: the pipeline starts a call's own command, where the call runs.
            raise NoPermit("not_allowed")
        ran = await self._run(instance, command, command.argv, self._cap, self._count)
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
                checked = await self._run(instance, command, command.post_check, keep, self._count)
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

    async def _run(
        self, instance: str, command: Command, argv: tuple[str, ...], keep: int, count: int
    ) -> incus.Capped:
        """Run ARGV in INSTANCE, off the event loop, and wait for its end.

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
            wait=command.timeout_s + command.kill_after_s + self._grace_s,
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
