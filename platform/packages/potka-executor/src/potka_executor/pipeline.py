"""A call's way through the executor: judged, recorded, decided, and only then carried out.

Every call that names a run whose session is open takes the same way:

1. It is **judged**: whether the registry has its tool, whether the run
   offers the tool to this caller, and, only then, whether its arguments
   and what it says of itself fit. Nothing of a call that does not fit is
   kept but a code and, where the checks give one, an argument's name.
2. It is **recorded**, as it was judged, before the policy is asked.
3. The **policy bundle decides** it, valid or not, and the decision is
   recorded before anything is done on it. No decision, a decision of
   another bundle than the release's, and a decision that says the bundle
   did not understand its input are failures of the infrastructure:
   nothing runs, and no model is told of them.
4. A decision that requires an **approval** waits for the orchestrator's
   answer, and no longer than the agent's session lasts.
5. A **permit** is made, and with it alone anything is carried out: a
   tool's command or its handler. The permit's use is what counts as an
   execution, for a handler as for a command.
6. A tool with a **path** has the call's node resolve it first, under the
   same permit, and acts on the answer or not at all
   (`potka_executor.paths`). The one or two commands that ask the node
   are the executor's own: each has a row of its own, like everything
   that is started in a target. So has a command that a handler has the
   call's node run for its work, a path's validator: the handler asks
   for it here, and it is started here. A handler whose work touches no
   instance, though its call names a node, is told apart: its row names
   no instance, and it has no node to ask.
7. What was carried out is **recorded**: its outputs as artifacts first,
   then its row, written once.
8. The orchestrator is sent the call's **event**, and the caller the
   result.

A call that is unknown, does not fit or is denied ends after the decision
with its result. A failure of the infrastructure ends the call where it
happens: its event is sent, and the caller is answered with the failure's
word.

A run's state is read and changed here only between two awaits, on the
event loop; the database and the policy engine are asked in a thread that
holds nothing of a run.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Final, Literal, Protocol, cast, get_args

from potka_core.logging import log_context
from potka_db.calls import Execution, PolicyDecision, RecordError, Records, ToolCall
from potka_db.calls import Status as RowStatus
from potka_tools.arguments import ArgumentError, Call, Meta, check, check_meta
from potka_tools.registry import FORBIDDEN, Name, Registry, Tool
from potka_tools.render import TIMEOUT, render
from pydantic import TypeAdapter, ValidationError

from potka_executor import paths
from potka_executor.errors import Failure, Refused, Word
from potka_executor.opa import AnotherBundle, Opa, PolicyUnavailable
from potka_executor.orchestrator import (
    Answer,
    ApprovalRequest,
    CallData,
    Orchestrator,
    call_event,
    failure_event,
)
from potka_executor.outputs import EMPTY, Stream, shown
from potka_executor.policy import (
    NOT_OFFERED,
    UNKNOWN_TOOL,
    Caller,
    Decision,
    Judged,
    input_hash,
    policy_input,
)
from potka_executor.results import (
    Code,
    HandlerCode,
    Policy,
    PostCheck,
    Result,
    denied,
    denied_by_approval,
    error,
    invalid,
)
from potka_executor.sessions import AGENT, ORCHESTRATOR, Admitted, Run, Sessions

log = logging.getLogger("potka.exec.pipeline")

ALLOW: Final = "allow"
DENY: Final = "deny"
REQUIRE_APPROVAL: Final = "require_approval"
APPROVED: Final = "approved"
NOT_UNDERSTOOD: Final = "input_not_understood"
"""The rule of a bundle that was given an input it does not understand."""
NO_END: Final = "an end its kind of work cannot have"
"""What the log says of work that ended as neither its kind's end nor a failure of work's."""
APPROVABLE: Final = ("low", "medium", "high")
"""The risks of the tools an approval can be asked for: the mutating ones'."""
_NAME: Final = TypeAdapter(Name)

Why = Literal["session_ended", "target_unusable", "not_allowed", "used"]


@dataclass(frozen=True)
class Asked:
    """A call as it came.

    Attributes:
        caller: Who sent it: the socket's word, never the request's.
        name: What names its run: the session token for the agent, the
            run's ID for the orchestrator.
        tool_call_id: The call's ID, as its caller gave it.
        tool: The tool's name as the model gave it: any JSON.
        args: The arguments as the model gave them: any JSON.
        meta: What the call says of itself, as the model gave it; None
            without it.
    """

    caller: Caller
    name: str = field(repr=False)
    tool_call_id: str = field(repr=False)
    tool: object = field(repr=False)
    args: object = field(repr=False)
    meta: object = field(default=None, repr=False)


@dataclass(frozen=True)
class Judgment:
    """A call as it was judged, with what the judging found beside it.

    Attributes:
        judged: The call as the policy bundle is asked about it.
        tool: The registry's tool; None for a tool it has not.
        argument: The argument the error of a call that does not fit is
            of, in the form the checks give it back; None without one.
    """

    judged: Judged
    tool: Tool | None = None
    argument: str | None = None


def _name(tool: object) -> str:
    """TOOL when it is a name of the registry's form; nothing otherwise."""
    if not isinstance(tool, str):
        return ""
    try:
        _NAME.validate_python(tool, strict=True)
    except ValidationError:
        return ""
    return tool


def judge(registry: Registry, run: Run, asked: Asked) -> Judgment:
    """Judge a call: its tool known, offered, and only then its arguments checked.

    The arguments of a tool that is unknown, not offered to this caller
    or forbidden are never looked at.
    """
    name = _name(asked.tool)
    tool = registry.tool(name) if name else None
    if tool is None:
        return Judgment(Judged(name, known=False, offered=False, error=UNKNOWN_TOOL))
    offered = run.offered(asked.caller, name)
    if tool.risk == FORBIDDEN:
        return Judgment(Judged(name, known=True, offered=offered, error=FORBIDDEN), tool)
    if not offered:
        return Judgment(Judged(name, known=True, offered=False, error=NOT_OFFERED), tool)
    call: Call | None = None
    meta: Meta | None = None
    code: str | None = None
    argument: str | None = None
    try:
        call = check(tool, asked.args, run.context)
        meta = check_meta(tool, asked.meta)
    except ArgumentError as wrong:
        code, argument = wrong.code, wrong.argument
    if code is not None or call is None:
        return Judgment(Judged(name, known=True, offered=True, error=code), tool, argument)
    return Judgment(Judged(name, known=True, offered=True, call=call, meta=meta), tool)


def kept_meta(meta: Meta | None) -> dict[str, Any]:
    """What is kept of a checked call's statement of itself: the confidence as it was stated."""
    if meta is None:
        return {}
    return {
        "rationale": meta.rationale,
        "expected_effect": meta.expected_effect,
        "action_confidence": meta.digit,
    }


def call_row(admitted: Admitted, judgment: Judgment) -> ToolCall:
    """The row of a call as it was judged: nothing of it that was not checked."""
    judged = judgment.judged
    wrong = judged.error
    if wrong is not None and judgment.argument is not None:
        wrong = f"{wrong}:{judgment.argument}"
    return ToolCall(
        run_id=admitted.run.run_id,
        step=admitted.step,
        caller=admitted.caller,
        tool=judged.name,
        tool_version="" if judgment.tool is None else str(judgment.tool.version),
        args={} if judged.call is None else dict(judged.call.args),
        meta=kept_meta(judged.meta),
        valid=judged.call is not None,
        validation_error=wrong,
    )


@dataclass(frozen=True)
class Recorded:
    """A decision whose row is written: made only after the row's insert returned.

    Attributes:
        tool_call: The ID of the call's row.
        decision: The decision as it was recorded.
        call: The checked call that was decided; None for a call that
            is none.
    """

    tool_call: int
    decision: Decision
    call: Call | None


class NoPermit(Exception):
    """A call may not be carried out.

    Attributes:
        why: The session has ended, the run's target is unusable, the
            decision does not allow it, or the permit was used already.
    """

    def __init__(self, why: Why) -> None:
        """Keep the reason; the message is the reason's word."""
        super().__init__(why)
        self.why: Why = why


@dataclass(frozen=True)
class Permit:
    """The right to carry out one call, once.

    It is made here and nowhere else, and only when all of this holds:
    the decision's row is written; the decision is of a checked call
    and of the release's bundle; it allows the call, or requires an
    approval that the orchestrator gave; the call is the one in flight
    of its run; the run's session is open to its caller and its target
    usable; and for the orchestrator's call, the tool changes nothing.

    Attributes:
        admitted: The call as it was taken.
        recorded: The decision, recorded, with the call it decided.
        approval: The orchestrator's answer to the approval request;
            None when none was asked for.
        release: The hash of the release's bundle.

    Raises:
        NoPermit: One of the conditions does not hold.
    """

    admitted: Admitted
    recorded: Recorded
    approval: Answer | None
    release: str

    def __post_init__(self) -> None:
        """Refuse a permit whose conditions do not hold."""
        decision = self.recorded.decision
        allowed = (decision.effect == ALLOW and self.approval is None) or (
            decision.effect == REQUIRE_APPROVAL and self.approval == APPROVED
        )
        if not allowed or decision.bundle_hash != self.release:
            raise NoPermit("not_allowed")
        call = self.recorded.call
        if call is None or (self.admitted.caller == ORCHESTRATOR and call.tool.mutating):
            raise NoPermit("not_allowed")
        self._open()

    @property
    def call(self) -> Call:
        """The checked call the decision is of: the one this permit is for."""
        call = self.recorded.call
        if call is None:
            # Never: no permit is made for a decision of no checked call.
            raise NoPermit("not_allowed")
        return call

    def _open(self) -> None:
        """Refuse when the run no longer takes this call's work."""
        run = self.admitted.run
        if run.in_flight is not self.admitted:
            raise NoPermit("session_ended")
        taken = run.session_open if self.admitted.caller == AGENT else not run.ending
        if not taken:
            raise NoPermit("session_ended")
        if run.unusable:
            raise NoPermit("target_unusable")

    def use(self) -> Call:
        """Use the permit: the call counts as carried out from here, however it ends.

        Returns:
            The call to carry out.

        Raises:
            NoPermit: It was used before, or the run no longer takes the
                call's work.
        """
        if self.used:
            raise NoPermit("used")
        self._open()
        run = self.admitted.run
        run.worked = self.admitted
        run.executed(self.call)
        return self.call

    @property
    def used(self) -> bool:
        """Whether the call's work was started: the run keeps it, for a copy of the permit too."""
        return self.admitted.run.worked is self.admitted


@dataclass(frozen=True)
class Checked:
    """How a tool's check after its command ended."""

    exit_code: int
    stdout: Stream
    stderr: Stream


@dataclass(frozen=True)
class Done:
    """What carrying a call out came to.

    Attributes:
        status: ``ok``, ``error`` or ``timeout``: a model's results.
        stdout: What it wrote.
        stderr: What it wrote as errors.
        exit_code: A command's status; None for a handler's work, and
            for a command that was ended at its time limit when it left
            no status of its own.
        error: A handler's refusal; None without one.
        post_check: How the tool's check after its command ended; None
            when none ran.
    """

    status: Literal["ok", "error", "timeout"]
    stdout: Stream = EMPTY
    stderr: Stream = EMPTY
    exit_code: int | None = None
    error: HandlerCode | None = None
    post_check: Checked | None = None

    def __post_init__(self) -> None:
        """Refuse an end that says of itself what cannot be, where it is made.

        Raises:
            ValueError: ``ok`` with a refusal or another status than 0, an
                error that is neither a refusal nor a status, a time
                limit reached by a command that ended with 0.
        """
        if self.status == "ok" and (self.error is not None or self.exit_code not in (None, 0)):
            raise ValueError("what ended with a refusal or another status than 0 is not ok")
        if self.status == "error" and self.error is None and self.exit_code in (None, 0):
            raise ValueError("an error is a handler's refusal or a command's status")
        if self.status == "timeout" and (self.error is not None or self.exit_code == 0):
            raise ValueError("a command that ended with 0 did not reach its time limit")


def _fits(done: Done, command: bool) -> bool:
    """Whether DONE is an end its kind of work can have: a command's, or a handler's own.

    A command has no refusal of a handler's; it has its status when it
    ended ``ok`` or with an error, and no check after it when it was
    ended at its time limit. A handler's own work has no status and no
    check after it.
    """
    if not command:
        return done.exit_code is None and done.post_check is None
    if done.error is not None:
        return False
    if done.status == "timeout":
        return done.post_check is None
    return done.exit_code is not None


MAX_STATUS: Final = 2**31 - 1


class Known(Failure):
    """A failure of the infrastructure of which more is known than its word.

    A command had ended, or had run, when the failure came: its status
    and its outputs, as far as they are known, go into the work's row.
    The answer is the failure's word like any other failure's.

    Attributes:
        exit_code: The command's status; None when it is not known.
        outputs: What was read of its two outputs; None when they were
            not read.
        check: Whether the tool's check after the command was started,
            and is what failed.
    """

    def __init__(
        self,
        failure: Word,
        *,
        exit_code: int | None = None,
        outputs: tuple[Stream, Stream] | None = None,
        check: bool = False,
    ) -> None:
        """Keep the word and what is known.

        Raises:
            ValueError: FAILURE is no word of the closed list, or the
                status is no number a row can hold.
        """
        super().__init__(failure)
        if exit_code is not None and (
            type(exit_code) is not int or not -MAX_STATUS - 1 <= exit_code <= MAX_STATUS
        ):
            raise ValueError("not a status a row can hold")
        self.exit_code: Final = exit_code
        self.outputs: Final = outputs
        self.check: Final = check


@dataclass(frozen=True)
class Helper:
    """A command of the executor's own, run in a call's node for the call: no tool's.

    Attributes:
        program: The program and its arguments.
        timeout_s: The seconds after which ``timeout`` ends it.
        kill_after_s: The seconds after that at which it kills it.
        keep: The most bytes that are kept of each of its outputs.
        uid: The user it runs as: root, unless it is said.
        gid: The group it runs as, likewise.
    """

    program: tuple[str, ...]
    timeout_s: int
    kill_after_s: int
    keep: int
    uid: int = 0
    gid: int = 0

    @property
    def argv(self) -> tuple[str, ...]:
        """What is run: the program under ``timeout``, as a tool's command is."""
        return (TIMEOUT, f"--kill-after={self.kill_after_s}s", f"{self.timeout_s}s", *self.program)


Ask = Callable[[Helper], Awaitable[Done]]
"""What a handler has the node of its call run: a helper, started by the pipeline.

The helper runs under the call's permit and has a row of its own. What
comes back is how it ended by itself: ``ok``, or an ``error`` with its
status; or, for a validator, ``timeout`` when it was ended at its time
limit. A helper that did not run to such an end is a failure, raised
with its row written.
"""
Handler = Callable[[Permit, Call, Ask], Awaitable[Done]]
"""A tool's handler: the executor's own work for a call, under its permit.

It is given the call its work is done on: the permit's, with its path as
the call's node resolved it; and what runs a helper in that node for it.
"""


class Commands(Protocol):
    """What runs a tool's command in a target, under the call's permit."""

    async def __call__(self, permit: Permit, call: Call, instance: str) -> Done:
        """Run the command of CALL in INSTANCE and say how it ended.

        CALL is the permit's call, or it with its path as the call's node
        resolved it.

        Raises:
            Failure: The infrastructure failed. A `Known` when the
                command had run before it: what is known of the command
                is recorded with the failure.
        """

    async def helper(self, permit: Permit, helper: Helper, instance: str) -> Done:
        """Run HELPER in INSTANCE, the node of the permit's call, and say how it ended.

        Returns:
            ``ok`` for status 0; ``timeout`` for a validator ended at its
            time limit; an ``error`` with its status for any other status
            that is the program's own answer.

        Raises:
            Failure: The infrastructure failed, or the helper did not
                run to an answer of its own (ended by ``timeout`` other
                than as a validator at its limit, not there, not
                runnable): the target is unusable. A `Known` when it had
                run.
        """


@dataclass(frozen=True)
class _Work:
    """Where a call's work is done, and with what: its row's own columns."""

    node_alias: str
    instance_name: str
    argv: tuple[str, ...]
    limit: int


@dataclass(frozen=True)
class _Said:
    """What a row says of how the work ended."""

    status: RowStatus
    exit_code: int | None = None
    stdout_artifact: str | None = None
    stderr_artifact: str | None = None
    truncated: bool = False
    post_check: Mapping[str, Any] | None = None


async def _or_failure[T](work: Awaitable[T]) -> T | Failure:
    """What WORK comes to, or the failure it ended as, given back and not raised."""
    try:
        return await work
    except Failure as failure:
        return failure


class Pipeline:
    """The way every call takes."""

    def __init__(
        self,
        *,
        sessions: Sessions,
        registry: Registry,
        opa: Opa,
        records: Records,
        orchestrator: Orchestrator,
        handlers: Mapping[str, Handler],
        commands: Commands,
        approval_grace_s: float,
        apart: Collection[str] = (),
        build_input: Callable[..., dict[str, Any]] = policy_input,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Take calls for the runs SESSIONS knows.

        Args:
            sessions: The runs.
            registry: The release's registry.
            opa: The policy engine, for the release's bundle.
            records: The writer of a call's records.
            orchestrator: The client of the orchestrator.
            handlers: The handlers by the name a tool gives.
            commands: What runs a tool's command.
            apart: The names of the handlers whose work touches no
                instance, whatever node their call names.
            approval_grace_s: The seconds an approval's answer is waited
                for beyond the run's own approval timeout.
            build_input: What makes the policy input.
            clock: A clock that never goes back, in seconds.
        """
        self._sessions: Final = sessions
        self._registry: Final = registry
        self._opa: Final = opa
        self._records: Final = records
        self._orchestrator: Final = orchestrator
        self._handlers: Final = handlers
        self._apart: Final = frozenset(apart)
        self._commands: Final = commands
        self._grace_s: Final = approval_grace_s
        self._build_input: Final = build_input
        self._clock: Final = clock

    def carries_out(self, tool: Tool) -> bool:
        """Whether this executor has what carries TOOL out.

        Its command or its handler, and, for a tool with a path, the way
        its path is resolved in the target before it acts.
        """
        return paths.known(tool) and (tool.command is not None or tool.handler in self._handlers)

    def _ms(self, since: float) -> int:
        return max(0, round((self._clock() - since) * 1000))

    async def call(self, asked: Asked) -> Result:
        """Take a call through to its result.

        Raises:
            Refused: The call is none this executor takes (as
                `Sessions.begin`), or its session ended while it waited.
            Failure: The infrastructure failed; the failure's event was
                sent when the orchestrator took it.
        """
        with self._sessions.call(asked.caller, asked.name, asked.tool_call_id) as admitted:
            failed: Word | None = None
            try:
                return await self._through(admitted, asked)
            except Failure as failure:
                failed = failure.failure
            except BaseException as ended:
                if admitted.run.worked is admitted:
                    # Its work was started, and the call ends as no call ends: ended from
                    # outside, or by an error of the executor's own. What is known of the
                    # target is not enough to go on in it.
                    admitted.run.unusable = True
                    with log_context(run_id=admitted.run.run_id):
                        log.error("a call whose work was started ended by %s", type(ended).__name__)
                raise
            # Raised anew, outside the handler: the failure carries no other error with it.
            await self._failed(admitted.run, failed)
            raise Failure(failed)

    async def _failed(self, run: Run, failed: Word) -> None:
        """Close the run when its target is unusable, and tell of the failure."""
        if failed == "target_unusable":
            run.unusable = True
        taken = True
        try:
            await self._orchestrator.event(failure_event(run.run_id, failed))
        except Failure:
            taken = False
        with log_context(run_id=run.run_id):
            log.warning("a call ended as the failure %s", failed)
            if not taken:
                log.warning("the event of the failure %s was not taken", failed)

    async def _written(self, write: Callable[..., Any], *row: object) -> Any:
        """Write a row in a thread; a row that is not written is the database's failure."""
        written = False
        made: Any = None
        try:
            made = await asyncio.to_thread(write, *row)
            written = True
        except RecordError:
            written = False
        if not written:
            raise Failure("database_unavailable")
        return made

    async def _through(self, admitted: Admitted, asked: Asked) -> Result:
        began = self._clock()
        judgment = judge(self._registry, admitted.run, asked)
        judged = judgment.judged
        tool_call = await self._written(self._records.tool_call, call_row(admitted, judgment))
        recorded = await self._decided(admitted, judged, tool_call)
        decision = recorded.decision
        policy = Policy(effect=decision.effect, reason=decision.reason)
        if recorded.call is None:
            if decision.effect != DENY:
                # The bundle denies every call that is none: this is no bundle to act on.
                raise Failure("policy_unavailable")
            if judged.error == FORBIDDEN:
                result = denied(policy, self._ms(began))
            else:
                # A tool the run does not offer is told like one the registry has not.
                code = UNKNOWN_TOOL if judged.error == NOT_OFFERED else judged.error
                result = invalid(cast("Code", code), judgment.argument, policy, self._ms(began))
            return await self._told(admitted, asked, judged, recorded, result)
        if decision.effect == DENY:
            return await self._told(
                admitted, asked, judged, recorded, denied(policy, self._ms(began))
            )
        if not self.carries_out(recorded.call.tool):
            raise RuntimeError("the tool's handler is not there")
        approval: Answer | None = None
        if decision.effect == REQUIRE_APPROVAL:
            approval = await self._approval(admitted, judged, recorded)
            if approval != APPROVED:
                result = denied_by_approval(self._ms(began))
                return await self._told(admitted, asked, judged, recorded, result)
        permit = self._permit(admitted, recorded, approval)
        done, work, took = await self._carried_out(permit)
        # A call that its path's check refused has no work of its tool's, and no output.
        limit = 1 if work is None else work.limit
        out, cut_out = shown(done.stdout, limit)
        err, cut_err = shown(done.stderr, limit)
        check: PostCheck | None = None
        cut_check = False
        if done.post_check is not None:
            check_out, cut_one = shown(done.post_check.stdout, limit)
            check_err, cut_two = shown(done.post_check.stderr, limit)
            check = PostCheck(
                exit_code=done.post_check.exit_code, stdout=check_out, stderr=check_err
            )
            cut_check = cut_one or cut_two
        # Cut for its artifact or cut for the caller: either is a cut, and the text says so.
        truncated = cut_out or cut_err or cut_check
        if work is not None:
            await self._ran(permit, work, took, done, check, truncated)
        result = Result(
            status=done.status,
            exit_code=done.exit_code,
            stdout=out,
            stderr=err,
            truncated=truncated,
            post_check=check,
            duration_ms=self._ms(began),
            policy=policy,
            error=None if done.error is None else error(done.error),
        )
        return await self._told(admitted, asked, judged, recorded, result, done)

    def _ask(self, value: Mapping[str, Any]) -> tuple[Decision | None, bool]:
        """The engine's decision and whether it is the release's bundle's; None without one."""
        try:
            return self._opa.decide(value), True
        except AnotherBundle as other:
            return other.decision, False
        except PolicyUnavailable:
            return None, False

    async def _decided(self, admitted: Admitted, judged: Judged, tool_call: int) -> Recorded:
        """Have the bundle decide the call, and record what it decided before anything else."""
        run = admitted.run
        value: dict[str, Any] | None = None
        hashed = ""
        try:
            value = self._build_input(
                caller=admitted.caller,
                mode=run.conditions.mode,
                budgets=run.conditions.budgets,
                thresholds=run.conditions.thresholds,
                diagnosis=run.diagnosis,
                counters=run.counters(admitted.step, judged.call),
                judged=judged,
            )
            hashed = input_hash(value)
        except ValueError:
            # An input that cannot be made or has no canonical form is the executor's own.
            value = None
        if value is None:
            raise Failure("policy_unavailable")
        decision, ours = await asyncio.to_thread(self._ask, value)
        if decision is None:
            raise Failure("policy_unavailable")
        row = PolicyDecision(
            effect=decision.effect,
            rule_id=decision.rule_id,
            reason=decision.reason,
            input_hash=hashed,
            bundle_hash=decision.bundle_hash,
        )
        await self._written(self._records.policy_decision, tool_call, row)
        if not ours or decision.rule_id == NOT_UNDERSTOOD:
            # Recorded with the hash it carried, and nothing is done on it.
            raise Failure("policy_unavailable")
        return Recorded(tool_call, decision, judged.call)

    async def _approval(self, admitted: Admitted, judged: Judged, recorded: Recorded) -> Answer:
        """The orchestrator's answer to the call's approval request.

        Raises:
            Refused: The agent's session ended while the answer was
                waited for: the call ends without running.
            Failure: ``approval_unavailable``; or ``policy_unavailable``
                for a call no approval can be asked for.
        """
        run, call = admitted.run, recorded.call
        if call is None or admitted.caller != AGENT or call.tool.risk not in APPROVABLE:
            # The bundle asks for an approval of the agent's mutating calls alone.
            raise Failure("policy_unavailable")
        if not run.session_open:
            # Ended while the call was recorded and decided: no one is asked for it.
            raise Refused("unknown_session")
        request = ApprovalRequest(
            run_id=run.run_id,
            tool_call=recorded.tool_call,
            tool=call.tool.name,
            args=dict(call.args),
            meta=kept_meta(judged.meta),
            risk=call.tool.risk,
            rule_id=recorded.decision.rule_id,
        )
        wait_s = run.conditions.approval_timeout_s + self._grace_s
        asking = asyncio.ensure_future(self._orchestrator.approval(request, wait_s))
        ended = asyncio.ensure_future(run.session_ended.wait())
        either: set[asyncio.Future[Any]] = {asking, ended}
        try:
            await asyncio.wait(either, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ended.cancel()
            if not asking.done():
                # The request ends with the wait: its answer would be no one's.
                asking.cancel()
                await asyncio.gather(asking, return_exceptions=True)
        if asking.cancelled():
            raise Refused("unknown_session")
        return asking.result()

    def _permit(self, admitted: Admitted, recorded: Recorded, approval: Answer | None) -> Permit:
        """The call's permit, or the answer of a call that gets none."""
        why: Why | None = None
        try:
            return Permit(admitted, recorded, approval, self._opa.bundle_hash)
        except NoPermit as refused:
            why = refused.why
        if why == "session_ended":
            raise Refused("unknown_session" if admitted.caller == AGENT else "unknown_run")
        if why == "target_unusable":
            raise Failure("target_unusable")
        # Allowed by a bundle that may not allow it: this is no bundle to act on.
        raise Failure("policy_unavailable")

    async def _carried_out(self, permit: Permit) -> tuple[Done, _Work | None, int]:
        """Carry the permitted call out: the one place where anything is started.

        A handler's work is started here as a command is, under the same
        permit, and counted alike. A tool with a path has the call's node
        resolve it first, and acts on the answer; a path that is not
        there, or leads out of the places the tool may be given, ends the
        call with the model's error and nothing of the tool is started.
        Work that ends as a failure of the infrastructure has its row
        with what is known.

        Returns:
            How it ended, where the tool's work was done (None when none
            was started), and the milliseconds that work took.
        """
        run, call = permit.admitted.run, permit.call
        said = call.tool.command
        asked = paths.question(call)
        # Where the call is carried out, found before anything is started.
        node = "" if call.node is None else run.instances[call.node]
        if said is not None and said.on == "probe_client":
            instance = run.conditions.probe_client
        elif said is not None:
            instance = run.instances[call.node or ""]
        else:
            # A handler's own work has no command; it is a node's when the call names one.
            instance = node
        permit.use()
        if asked is not None:
            acting = await self._resolved(permit, asked, node)
            if isinstance(acting, Done):
                return acting, None, 0
            call = acting
        command = render(call)
        start: Callable[[], Awaitable[Done]]
        if command is not None:
            work = _Work(call.node or "", instance, command.argv, command.max_output_bytes)
            start = partial(self._commands, permit, call, instance)
        else:
            handler = self._handlers[call.tool.handler or ""]
            if call.tool.handler in self._apart:
                # Its work is done outside the targets: no instance is its row's or its helper's.
                instance = node = ""
            work = _Work(call.node or "", instance, (), call.tool.max_output_bytes or 1)
            start = partial(handler, permit, call, partial(self._helped, permit, node))
        done, took = await self._started(permit, work, start, command is not None)
        return done, work, took

    async def _resolved(self, permit: Permit, asked: paths.Question, instance: str) -> Call | Done:
        """Have the call's node resolve the call's path, and hold the answer to the rule.

        The tool acts on what the first question resolved, when the rule
        passes it. Whenever it does not act, a second question is asked,
        where the path would lead, and that answer alone says which of
        the two words the model is told: ``link_outside`` for a path that
        would lead out of the places of its tool, ``not_found`` for one
        that would stay in them. A name that is there and one that is
        not, behind a link that leads out, so end alike.

        Returns:
            The call its tool acts on, with the resolved path; or the
            model's error, ``not_found`` or ``link_outside``, when the
            tool does not act.
        """
        run, call = permit.admitted.run, permit.call
        answered = await self._asked(permit, instance, paths.PROGRAM, asked.path)
        if answered is not None:
            acting = paths.settled(call, run.context, asked, answered)
            if acting is not None:
                return acting
        would = await self._asked(permit, instance, paths.WOULD, asked.path)
        inside = would is not None and paths.settled(call, run.context, asked, would) is not None
        return Done(status="error", error="not_found" if inside else "link_outside")

    async def _asked(
        self, permit: Permit, instance: str, program: tuple[str, ...], path: str
    ) -> str | None:
        """Ask the call's node one question about the call's path: the answer.

        The command is started like a tool's, under the used permit, and
        has its row: its status and its outputs, as artifacts. Only an
        answer of ``realpath``'s own is read; anything else is a failure
        that keeps what is known of the command.

        Returns:
            The path it answered; None when it said that the path cannot
            be resolved, which only the first question can say.
        """
        helper = Helper((*program, path), paths.TIMEOUT_S, paths.KILL_AFTER_S, paths.KEEP)
        work = _Work(permit.call.node or "", instance, helper.argv, helper.keep)

        async def ask() -> Done:
            ended = await self._commands.helper(permit, helper, instance)
            status, out, err = ended.exit_code, ended.stdout, ended.stderr
            whole = not out.cut and not err.cut
            if status == paths.RESOLVED and whole and paths.answer(out.kept) is not None:
                return ended
            cannot = status == paths.NOT_THERE and whole and paths.cannot(out.kept, err.kept)
            if cannot and program == paths.PROGRAM:
                return ended
            # It ran, and what it said is no answer of its own: nothing is done on it.
            raise Known("target_unusable", exit_code=status, outputs=(out, err))

        done, took = await self._started(permit, work, ask, command=True)
        await self._ran(permit, work, took, done, None, done.stdout.cut or done.stderr.cut)
        return None if done.exit_code != paths.RESOLVED else paths.answer(done.stdout.kept)

    async def _helped(self, permit: Permit, instance: str, helper: Helper) -> Done:
        """Run HELPER for the handler of the permit's call, in the call's node.

        It is started like the question about a path: under the used
        permit, with a row of its own that has its status and its
        outputs, as artifacts.

        Returns:
            How it ended by itself: ``ok``, or an ``error`` with its
            status; or ``timeout``, a validator ended at its time limit.

        Raises:
            Failure: It did not run to an end of its own, or what it
                came to was not recorded: its row says what is known.
            NoPermit: The handler has no node to ask: its call names
                none, or its work touches no instance. Nothing is
                started, and nothing is recorded of what did not run.
        """
        if not instance:
            raise NoPermit("not_allowed")
        work = _Work(permit.call.node or "", instance, helper.argv, helper.keep)
        start = partial(self._commands.helper, permit, helper, instance)
        done, took = await self._started(permit, work, start, command=True)
        await self._ran(permit, work, took, done, None, done.stdout.cut or done.stderr.cut)
        return done

    async def _started(
        self, permit: Permit, work: _Work, start: Callable[[], Awaitable[Done]], command: bool
    ) -> tuple[Done, int]:
        """Start work for the used permit's call and wait for its end.

        Returns:
            How it ended, and the milliseconds it took.

        Raises:
            Failure: It ended as a failure, or as no end its kind of
                work can have: its row is written with what is known.
        """
        run = permit.admitted.run
        began = self._clock()
        ended: object = None
        broke: str | None = None
        try:
            ended = await _or_failure(start())
        except Exception as wrong:
            # Not a failure the work knows of: an error of the executor's own.
            broke = type(wrong).__name__
        took = self._ms(began)
        if broke is None and isinstance(ended, Done) and _fits(ended, command):
            return ended, took
        failed: Word = "target_unusable"
        if broke is None and isinstance(ended, Failure) and ended.failure in get_args(RowStatus):
            failed = ended.failure
        else:
            # Started, and how it ended is not known: nothing more is done in this target.
            with log_context(run_id=run.run_id):
                log.error("the work of a call broke: %s", broke or NO_END)
        # What a command's failure knows of the command; a handler's own work has no status.
        known = ended if isinstance(ended, Known) and command else None
        await self._lost(permit, work, failed, took, known)
        raise Failure(failed)

    async def _lost(
        self, permit: Permit, work: _Work, failed: Word, took: int, known: Known | None = None
    ) -> None:
        """Write the row of work that ended as a failure, with what is known.

        FAILED is one of the row's statuses. Of a command that had run
        when the failure came (KNOWN), the row has the status and the
        outputs too, the outputs sent as artifacts like any; a check
        that was started and failed is said in the check's place, by
        the failure's word. A row that cannot be written closes the run
        (`_row`) and is logged; the work's own failure stays the call's,
        since it says what became of the target.
        """
        status = cast("RowStatus", failed)
        said = _Said(status=status)
        if known is not None:
            names: tuple[str | None, str | None] = (None, None)
            cut = False
            if known.outputs is not None:
                kept = await _or_failure(self._kept(*known.outputs))
                if isinstance(kept, Failure):
                    with log_context(run_id=permit.admitted.run.run_id):
                        log.error("the outputs of work that ended as %s were not kept", failed)
                else:
                    names, cut = kept, known.outputs[0].cut or known.outputs[1].cut
            said = _Said(
                status=status,
                exit_code=known.exit_code,
                stdout_artifact=names[0],
                stderr_artifact=names[1],
                truncated=cut,
                post_check={"failure": known.failure} if known.check else None,
            )
        written = await _or_failure(self._row(permit, work, said, took))
        if isinstance(written, Failure):
            with log_context(run_id=permit.admitted.run.run_id):
                log.error("the row of work that ended as the failure %s was not written", failed)

    async def _row(self, permit: Permit, work: _Work, said: _Said, took: int) -> None:
        """Write the row of what was started for the permit's call.

        Raises:
            Failure: ``database_unavailable``. Work that was started and
                has no row closes the run: its records are not whole.
        """
        row = Execution(
            node_alias=work.node_alias,
            instance_name=work.instance_name,
            argv=work.argv,
            duration_ms=took,
            status=said.status,
            exit_code=said.exit_code,
            stdout_artifact=said.stdout_artifact,
            stderr_artifact=said.stderr_artifact,
            truncated=said.truncated,
            post_check=said.post_check,
        )
        writing = self._written(self._records.execution, permit.recorded.tool_call, row)
        written = await _or_failure(writing)
        if isinstance(written, Failure):
            permit.admitted.run.unusable = True
            raise Failure(written.failure)

    async def _kept(self, stdout: Stream, stderr: Stream) -> tuple[str, str]:
        """Send both outputs to the orchestrator as artifacts; their names."""
        out = await self._orchestrator.artifact(stdout.kept)
        return out, await self._orchestrator.artifact(stderr.kept)

    async def _ran(
        self,
        permit: Permit,
        work: _Work,
        took: int,
        done: Done,
        check: PostCheck | None,
        truncated: bool,
    ) -> None:
        """Record what was carried out: its outputs as artifacts, then its row, once.

        Outputs that are not taken are the failure's: the row has its word
        and the status the work ended with, and names no artifact.
        """
        names = await _or_failure(self._kept(done.stdout, done.stderr))
        if isinstance(names, Failure):
            known = Known(names.failure, exit_code=done.exit_code)
            await self._lost(permit, work, names.failure, took, known)
            raise Failure(names.failure)
        said = _Said(
            status=done.status,
            exit_code=done.exit_code,
            stdout_artifact=names[0],
            stderr_artifact=names[1],
            truncated=truncated,
            post_check=None if check is None else check.model_dump(mode="json"),
        )
        await self._row(permit, work, said, took)

    async def _told(
        self,
        admitted: Admitted,
        asked: Asked,
        judged: Judged,
        recorded: Recorded,
        result: Result,
        done: Done | None = None,
    ) -> Result:
        """Send the call's event, and give its result.

        Raises:
            Failure: ``events_unavailable``: the event is the only record
                of the caller's ID for the call and of an output's cut.
        """
        data = CallData(
            run_id=admitted.run.run_id,
            tool_call_id=asked.tool_call_id,
            tool_call=recorded.tool_call,
            step=admitted.step,
            tool=judged.name,
            valid=judged.call is not None,
            effect=recorded.decision.effect,
            rule_id=recorded.decision.rule_id,
            status=result.status,
            stdout=None if done is None else done.stdout.counted(),
            stderr=None if done is None else done.stderr.counted(),
        )
        await self._orchestrator.event(call_event(data))
        return result
