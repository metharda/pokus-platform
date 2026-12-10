"""The runs the executor knows, each from its registration to its end.

A run is registered by the orchestrator with its targets, its policy
conditions and a session token; it is told the run's latest diagnosis; the
agent's session is ended before the run leaves the agent's hands; and at
last the run is ended and forgotten. All of it is held in memory: a restart
forgets every run, and every call is then a call of no run.

What is held to here:

- **The token.** Only its SHA-256 is kept, and a token is compared with
  the kept ones in constant time. Nothing here logs or returns one.
- **One call of a run at a time**, a ``tool_call_id`` once in a run, and
  a cap on each caller's calls of a run: the counters need an order,
  nothing runs twice, a run cannot make the executor keep IDs without end,
  and the agent's calls take none of the orchestrator's.
- **The agent's session ends before the run does.** From the moment the
  end is asked for, no call of the agent's is taken for the run; whoever
  waits on `Run.session_ended` learns of it; and `Sessions.end_session`
  returns only when nothing of the agent's is in flight.
- **The counters** of the policy input: a caller's calls of the run, the
  run's mutating calls that were carried out, and its carried-out calls
  with one tool and one set of checked arguments.

A run's state is read and changed on the event loop alone, between two
awaits. Work that blocks runs elsewhere and holds no `Run`.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any, Final, Literal

from potka_core.canonical import canonical_json
from potka_core.ids import Id
from potka_incus.client import NAME_RE
from potka_tools.arguments import Call
from potka_tools.context import Context, NodeContext
from potka_tools.registry import Label, Name, Registry
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from potka_executor.errors import Failure, Refused
from potka_executor.policy import (
    NO_DIAGNOSIS,
    Budgets,
    Caller,
    Counters,
    Diagnosis,
    Mode,
    Sha256,
    Share,
    Thresholds,
)

AGENT: Final[Caller] = "agent"
ORCHESTRATOR: Final[Caller] = "orchestrator"


class Model(BaseModel):
    """A part of a request: no key it does not know, nothing converted, no input in an error."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


def _instance(value: str) -> str:
    if NAME_RE.fullmatch(value) is None:
        raise ValueError("not an instance's name")
    return value


Token = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32,128}$")]
"""A session token: 32 to 128 characters of the URL-safe alphabet."""
InstanceName = Annotated[str, AfterValidator(_instance)]
"""An instance's name, in the form the Incus client takes."""
TOOL_CALL_ID_RE: Final = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
ToolCallId = Annotated[str, Field(pattern=f"^{TOOL_CALL_ID_RE.pattern}$")]
"""A call's ID as its caller gives it."""


class Node(NodeContext):
    """A node of a run as it is registered: what a tool may name on it, and its instance."""

    instance: InstanceName
    """The instance behind the alias. No model is ever told it."""
    kind: Literal["container", "virtual-machine"]
    """What kind of instance it is."""


def _twice(what: str, values: tuple[str, ...]) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{what} given twice")


class Conditions(Model):
    """What a run is registered with, but for its token."""

    run_id: Id
    """The run."""
    nodes: Annotated[tuple[Node, ...], Field(min_length=1)]
    """The run's nodes, each under its alias."""
    probe_client: InstanceName
    """The instance of the run's probe client."""
    registry_hash: Sha256
    """The hash of the registry the run's agent config was made with."""
    tools: tuple[Name, ...]
    """The tools the agent may call."""
    evidence_tools: tuple[Name, ...]
    """The tools of the evidence profile, which the orchestrator may call."""
    mode: Mode
    """The run's mode."""
    budgets: Budgets
    """Its budgets."""
    thresholds: Thresholds
    """Its thresholds."""
    approval_timeout_s: Annotated[int, Field(ge=1, le=86_400)]
    """The seconds after which the orchestrator answers an approval request by itself."""

    @model_validator(mode="after")
    def _distinct(self) -> Conditions:
        _twice("an alias", tuple(node.alias for node in self.nodes))
        _twice("an instance", (*(node.instance for node in self.nodes), self.probe_client))
        _twice("a tool", self.tools)
        _twice("an evidence tool", self.evidence_tools)
        return self


class Registration(Conditions):
    """A run's registration: its conditions and its session token."""

    session_token: Token
    """The token the agent's calls of this run carry."""


class Diagnosed(Model):
    """A run's latest diagnosis, as the orchestrator gives it."""

    label: Label
    """The diagnosis: a label of the form the registry's labels have."""
    confidence: Share
    """How confident the agent said it is, as a share."""


def context_of(conditions: Conditions) -> Context:
    """A run's nodes as potka-tools checks a call against them: nothing of an instance."""
    return Context(
        nodes=tuple(
            NodeContext.model_validate(node.model_dump(exclude={"instance", "kind"}))
            for node in conditions.nodes
        )
    )


def digest(token: str) -> bytes:
    """The SHA-256 of TOKEN, which is all that is kept of one.

    Any string has one: a text that is no token, and one that UTF-8 cannot
    hold, is only a token that names no run.
    """
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()


def action_key(call: Call) -> str:
    """What makes two checked calls one action: the tool and the checked arguments."""
    said: dict[str, Any] = {"tool": call.tool.name, "args": dict(call.args)}
    return hashlib.sha256(canonical_json(said)).hexdigest()


@dataclass(eq=False)
class Run:
    """A registered run. Its `repr` is its ID: nothing of an instance or the token.

    Attributes:
        conditions: What it was registered with.
        token: The SHA-256 of its session token.
        context: Its nodes as potka-tools checks a call against them:
            nothing of an instance.
        instances: The instance behind each alias.
        session_open: Whether the agent's calls are taken.
        session_ended: Set when the agent's session is ended, for
            whoever waits meanwhile.
        ending: Whether the run's end was asked for: no call is taken.
        unusable: Whether a target of the run was found unusable: the
            run is closed, and every later call is that failure.
        diagnosis: The latest diagnosis the orchestrator gave.
        steps: Each caller's calls of the run so far.
        mutating_calls: The mutating calls that were carried out.
        actions: The carried-out calls by `action_key`.
        seen: The IDs of the calls that were taken.
        in_flight: The call in flight; None when there is none.
        worked: The call whose work was started last; None before the
            first. A call's work is started once.
        waiting: Whoever waits for the call in flight to end.
    """

    conditions: Conditions
    token: bytes
    context: Context
    instances: dict[str, str]
    session_open: bool = True
    session_ended: asyncio.Event = field(default_factory=asyncio.Event)
    ending: bool = False
    unusable: bool = False
    diagnosis: Diagnosis = NO_DIAGNOSIS
    steps: dict[Caller, int] = field(default_factory=lambda: {AGENT: 0, ORCHESTRATOR: 0})
    mutating_calls: int = 0
    actions: Counter[str] = field(default_factory=Counter)
    seen: set[str] = field(default_factory=set)
    in_flight: Admitted | None = None
    worked: Admitted | None = None
    waiting: list[asyncio.Future[None]] = field(default_factory=list)

    def __repr__(self) -> str:
        """The run's ID alone."""
        return f"Run({self.run_id})"

    async def idle(self, of: Caller | None = None) -> None:
        """Return when no call is in flight; with OF, when none of that caller's is.

        Each turn of the wait gives way to the event loop: it is woken
        when a call ends, looks again, and waits anew for the next end.
        """
        while self.in_flight is not None and of in (None, self.in_flight.caller):
            waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self.waiting.append(waiter)
            await waiter

    @property
    def run_id(self) -> str:
        """The run's ID."""
        return self.conditions.run_id

    def offered(self, caller: Caller, tool: str) -> bool:
        """Whether TOOL is offered to CALLER in this run.

        To the agent, the run's tool subset; to the orchestrator, the
        evidence profile's tools.
        """
        names = self.conditions.tools if caller == AGENT else self.conditions.evidence_tools
        return tool in names

    def counters(self, step: int, call: Call | None) -> Counters:
        """What the run has done before the call that is its caller's STEP-th.

        Args:
            step: The call's number among its caller's calls, from 1.
            call: The checked call; None for a call that is none.
        """
        return Counters(
            steps=step - 1,
            mutating_calls=self.mutating_calls,
            same_action_repeats=0 if call is None else self.actions[action_key(call)],
        )

    def executed(self, call: Call) -> None:
        """Count CALL as carried out: its tool's command or handler was started."""
        self.actions[action_key(call)] += 1
        if call.tool.mutating:
            self.mutating_calls += 1


@dataclass(frozen=True)
class Admitted:
    """A call that was taken.

    Attributes:
        run: Its run.
        caller: Who called.
        step: Its number among its caller's calls of the run, from 1.
    """

    run: Run
    caller: Caller
    step: int


class Sessions:
    """The runs the executor knows."""

    def __init__(self, registry: Registry, max_calls: int) -> None:
        """Hold no run yet.

        Args:
            registry: The release's registry: a run made with another is
                not registered.
            max_calls: The most calls of one run each of its two callers
                may make.
        """
        self._registry: Final = registry
        self._max_calls: Final = max_calls
        self._runs: dict[str, Run] = {}

    def __len__(self) -> int:
        """How many runs are known."""
        return len(self._runs)

    def _of_token(self, token: bytes) -> Run | None:
        """The run whose token's SHA-256 is TOKEN; every kept one is compared."""
        found: Run | None = None
        for run in self._runs.values():
            if hmac.compare_digest(run.token, token):
                found = run
        return found

    def register(self, registration: Registration) -> bool:
        """Register a run.

        Returns:
            True for a new run; False for the registration a known run
            was made with, sent again, which changes nothing. Again
            means the same values in the same order: a list in another
            order is another registration.

        Raises:
            Refused: ``registry_mismatch``: the run was made with another
                registry than the release's. ``tool_not_in_registry``: it
                names a tool the registry has not. ``run_registered``:
                the run is known with another registration.
                ``token_in_use``: the token is another run's.
        """
        if self.again(registration):
            return False
        conditions = Conditions.model_validate(
            registration.model_dump(exclude={"session_token"}), strict=True
        )
        token = digest(registration.session_token)
        if conditions.registry_hash != self._registry.hash:
            raise Refused("registry_mismatch")
        names = {tool.name for tool in self._registry.tools}
        if not names.issuperset((*conditions.tools, *conditions.evidence_tools)):
            raise Refused("tool_not_in_registry")
        if self._of_token(token) is not None:
            raise Refused("token_in_use")
        instances = {node.alias: node.instance for node in conditions.nodes}
        self._runs[conditions.run_id] = Run(conditions, token, context_of(conditions), instances)
        return True

    def again(self, registration: Registration) -> bool:
        """Whether REGISTRATION is the one a known run was made with, sent again.

        Returns:
            False for a run that is not known.

        Raises:
            Refused: ``run_registered``: the run is known with another
                registration, or its end was asked for.
        """
        known = self._runs.get(registration.run_id)
        if known is None:
            return False
        conditions = Conditions.model_validate(
            registration.model_dump(exclude={"session_token"}), strict=True
        )
        token = digest(registration.session_token)
        same = hmac.compare_digest(known.token, token) and known.conditions == conditions
        if not same or known.ending:
            raise Refused("run_registered")
        return True

    def _known(self, run_id: str) -> Run:
        run = self._runs.get(run_id)
        if run is None:
            raise Refused("unknown_run")
        return run

    def diagnosed(self, run_id: str, said: Diagnosed) -> None:
        """Keep SAID as the run's latest diagnosis.

        Raises:
            Refused: ``unknown_run``: no such run, or its end was asked for.
        """
        run = self._known(run_id)
        if run.ending:
            raise Refused("unknown_run")
        run.diagnosis = Diagnosis(present=True, label=said.label, confidence=said.confidence)

    async def end_session(self, run_id: str) -> None:
        """End the agent's session of a run, and return when nothing of the agent's is in flight.

        From its first moment no call of the agent's is taken for the
        run. Ending an ended session again waits the same and changes
        nothing.

        Raises:
            Refused: ``unknown_run``: no such run.
            Failure: ``target_unusable``: the run was closed. Its session is
                ended like any other, and the end is not confirmed: what
                closed the run may have left a command running in a target,
                which the executor no longer waits for. Asked for again
                after an end that was confirmed, a run closed since
                answers so, too.
        """
        run = self._known(run_id)
        run.session_open = False
        run.session_ended.set()
        await run.idle(AGENT)
        # Looked at after the wait: the call that was in flight may be what closed the run.
        if run.unusable:
            raise Failure("target_unusable")

    async def end_run(self, run_id: str) -> None:
        """End a run: refuse its new calls at once, wait for the one in flight, forget the run.

        Raises:
            Refused: ``unknown_run``: no such run.
        """
        run = self._known(run_id)
        run.ending = True
        run.session_open = False
        run.session_ended.set()
        await run.idle()
        # Asked for twice at once, the run is forgotten once; a run registered anew under
        # the ID meanwhile is another run, and stays.
        if self._runs.get(run_id) is run:
            del self._runs[run_id]

    def begin(self, caller: Caller, name: str, tool_call_id: str) -> Admitted:
        """Take a call, when it is one of a run that takes calls.

        Args:
            caller: Who called: the socket's word.
            name: What names the run: the session token for the agent,
                the run's ID for the orchestrator.
            tool_call_id: The call's ID, in its form.

        Returns:
            The call as taken. `finish` must follow, however it ends:
            `call` does both.

        Raises:
            Refused: ``bad_request`` (the ID is not in its form),
                ``unknown_session`` (the agent's token names no run
                whose session is open), ``unknown_run`` (the
                orchestrator's ID names no run, or one whose end was
                asked for), ``call_in_flight``, ``tool_call_id_seen``,
                ``too_many_calls`` (the caller made as many calls of the
                run as one caller may).
            Failure: ``target_unusable``: the run was closed.
        """
        # What is kept of a call is its ID: only one of the form is kept.
        if TOOL_CALL_ID_RE.fullmatch(tool_call_id) is None:
            raise Refused("bad_request")
        if caller == AGENT:
            found = self._of_token(digest(name))
            # A run whose end was asked for has no open session either.
            if found is None or not found.session_open:
                raise Refused("unknown_session")
            run = found
        else:
            run = self._known(name)
            if run.ending:
                raise Refused("unknown_run")
        if run.unusable:
            raise Failure("target_unusable")
        if run.in_flight is not None:
            raise Refused("call_in_flight")
        if tool_call_id in run.seen:
            raise Refused("tool_call_id_seen")
        # Each caller has its own count: the agent's calls take none of the orchestrator's.
        if run.steps[caller] >= self._max_calls:
            raise Refused("too_many_calls")
        run.seen.add(tool_call_id)
        run.steps[caller] += 1
        run.in_flight = Admitted(run, caller, run.steps[caller])
        return run.in_flight

    def finish(self, admitted: Admitted) -> None:
        """A taken call has ended: the run may take its next, and whoever waits is told.

        Said again of a call that ended, it changes nothing: the call
        in flight then is another, and stays in flight.
        """
        run = admitted.run
        if run.in_flight is not admitted:
            return
        run.in_flight = None
        waiting, run.waiting = run.waiting, []
        for waiter in waiting:
            # A waiter that gave up meanwhile is done already.
            if not waiter.done():
                waiter.set_result(None)

    @contextmanager
    def call(self, caller: Caller, name: str, tool_call_id: str) -> Iterator[Admitted]:
        """Take a call for as long as the block lasts: `begin`, and `finish` however it ends.

        Raises:
            Refused: As `begin`.
            Failure: As `begin`.
        """
        admitted = self.begin(caller, name, tool_call_id)
        try:
            yield admitted
        finally:
            self.finish(admitted)
