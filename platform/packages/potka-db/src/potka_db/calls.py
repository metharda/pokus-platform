"""The records of a tool call: the call, the policy's decision, what ran in a target.

The three tables the executor writes: ``tool_calls``, ``policy_decisions``
and ``executions``. Each writer is one insert in a transaction of its own,
committed before it returns, so that a call's row is there before its
decision is asked for, and a decision's row before anything is done on it.

The role that writes them may insert and nothing else: it changes no row,
removes none, and reads of them only a call's ID and its run. So a row is
written once, whole, when all of it is known.

What a row may hold is checked when the row is made (`ToolCall`,
`PolicyDecision`, `Execution`): a caller of the two, an effect of the
three, a status of the closed list, hashes that are hashes, and for a call
that is not valid no argument at all. A row that cannot be written is a
`RecordError`, which carries nothing of the row: the database's own error
repeats the statement and its values, an argument's text among them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, Literal, get_args

import psycopg
from potka_core.canonical import canonical_json
from sqlalchemy import Engine, Executable, func, insert, literal, null, select
from sqlalchemy.exc import SQLAlchemyError

from potka_db.tables import executions, policy_decisions, tool_calls

Caller = Literal["agent", "orchestrator"]
Effect = Literal["allow", "deny", "require_approval"]
Status = Literal[
    "ok",
    "error",
    "timeout",
    "target_unusable",
    "output_lost",
    "incus_unavailable",
    "artifact_unavailable",
    "telemetry_unavailable",
]
"""How what ran ended: a result's status, or the failure that ended it."""

TIMEOUT_S: Final = 10
"""The seconds the database has for one insert's statement. A row that
waits longer, as for a lock, is not written. It is the server that counts
them: a server that stops answering altogether is not bounded here."""
SHA256_RE: Final = re.compile(r"[0-9a-f]{64}")
TOOL_RE: Final = re.compile(r"([a-z][a-z0-9_]{0,62})?")
"""A tool's name, or nothing for a name that is none."""
ERROR_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,62}(:[a-z_][a-z0-9_]{0,62})?")
"""Why a call is not valid: a code, with an argument's name after a colon
where the error is of one."""
_MAX_INT: Final = 2**31 - 1
_MAX_BIGINT: Final = 2**63 - 1


class RecordError(Exception):
    """A row was not written, or it is not known whether it was.

    It carries no other error with it, neither as its cause nor as its
    context, and its message names no part of the row.
    """

    def __init__(self) -> None:
        """The message is fixed."""
        super().__init__("the record was not written")


def _plain(value: object, kind: type) -> bool:
    return type(value) is kind


def _require(holds: bool, what: str) -> None:
    if not holds:
        raise ValueError(what)


def _hash(value: object) -> bool:
    return _plain(value, str) and SHA256_RE.fullmatch(str(value)) is not None


def _json(value: Any) -> bool:
    """Whether VALUE is JSON as it stands: nothing in it would have to be converted."""
    try:
        canonical_json(value)
    except (ValueError, TypeError, RecursionError):
        return False
    return True


@dataclass(frozen=True, kw_only=True)
class ToolCall:
    """A call as it is recorded, whatever became of it.

    Attributes:
        run_id: The run.
        step: The call's number among its caller's calls of the run, from 1.
        caller: Who called.
        tool: The tool's name; empty for a name that is none.
        tool_version: The tool's version; empty for a tool that is not known.
        args: The checked arguments; empty for a call that is not valid.
        meta: The checked statement that came with the call; empty for
            a call that is not valid, and for a call that needs none.
        valid: Whether the call is one its tool takes.
        validation_error: Why it is not; None for a valid call.
    """

    run_id: str
    step: int
    caller: Caller
    tool: str
    tool_version: str
    args: Mapping[str, Any] = field(repr=False)
    meta: Mapping[str, Any] = field(repr=False)
    valid: bool
    validation_error: str | None

    def __post_init__(self) -> None:
        """Refuse a row that says of itself what cannot be.

        Raises:
            ValueError: A value of another type or one that is no JSON, a
                step below 1 or beyond the column, a caller that is none,
                a tool's name of another form, a valid call with an error
                or without a tool, an invalid one without an error or
                with arguments.
        """
        texts = (self.run_id, self.tool, self.tool_version)
        _require(all(_plain(text, str) for text in texts), "a call's names are plain strings")
        _require(_plain(self.step, int) and 1 <= self.step <= _MAX_INT, "a call's step is from 1")
        _require(self.caller in get_args(Caller), "a call's caller is one of the two")
        _require(TOOL_RE.fullmatch(self.tool) is not None, "a call's tool is a name or nothing")
        _require(
            isinstance(self.args, Mapping) and isinstance(self.meta, Mapping),
            "a call's arguments and its statement are objects",
        )
        _require(_json(dict(self.args)) and _json(dict(self.meta)), "a call's arguments are JSON")
        _require(_plain(self.valid, bool), "a call is valid or it is not")
        error = self.validation_error
        _require(
            error is None or (_plain(error, str) and ERROR_RE.fullmatch(error) is not None),
            "an error is a code, with an argument's name or without",
        )
        _require(self.valid == (error is None), "a call is valid or has an error, never both")
        _require(
            self.valid or (not self.args and not self.meta),
            "nothing of a call that is not valid is kept",
        )
        _require(
            not self.valid or (self.tool != "" and self.tool_version != ""),
            "a call that is valid is of a tool and its version",
        )
        # The row is what was checked: a later change to what it was made of is not in it.
        object.__setattr__(self, "args", MappingProxyType(deepcopy(dict(self.args))))
        object.__setattr__(self, "meta", MappingProxyType(deepcopy(dict(self.meta))))


@dataclass(frozen=True, kw_only=True)
class PolicyDecision:
    """A decision as the policy engine gave it.

    Attributes:
        effect: What it decided.
        rule_id: The rule that decided.
        reason: Its reason.
        input_hash: The SHA-256 of the input it was asked with.
        bundle_hash: The hash of the bundle that decided, as the decision
            carried it.
    """

    effect: Effect
    rule_id: str
    reason: str
    input_hash: str
    bundle_hash: str

    def __post_init__(self) -> None:
        """Refuse a row that is no decision.

        Raises:
            ValueError: An effect that is none of the three, a rule or a
                reason that is no text, a hash that is none.
        """
        _require(self.effect in get_args(Effect), "an effect is one of the three")
        _require(
            all(_plain(text, str) and text != "" for text in (self.rule_id, self.reason)),
            "a decision names its rule and its reason",
        )
        _require(
            _hash(self.input_hash) and _hash(self.bundle_hash), "a decision's hashes are SHA-256"
        )


@dataclass(frozen=True, kw_only=True)
class Execution:
    """What ran in a target for a call, written once, after its end.

    Attributes:
        node_alias: The node, as the run names it; empty for work that
            touches no node.
        instance_name: The instance it ran in; empty for work that
            touches none.
        argv: The command; empty for a handler's own work.
        exit_code: The command's status; None when there is none.
        status: How it ended.
        duration_ms: How long it took; None when that is not known.
        stdout_artifact: The SHA-256 of what was kept of its output, of
            no bytes too; None when there was no output to keep, as
            when no command ran.
        stderr_artifact: The same of its error output.
        truncated: Whether an output was cut, for the artifact or for
            the caller.
        post_check: What the tool's check after the command came to;
            None when none ran.
    """

    node_alias: str
    instance_name: str = field(repr=False)
    argv: Sequence[str] = field(repr=False)
    exit_code: int | None
    status: Status
    duration_ms: int | None
    stdout_artifact: str | None
    stderr_artifact: str | None
    truncated: bool
    post_check: Mapping[str, Any] | None = field(repr=False)

    def __post_init__(self) -> None:
        """Refuse a row that says of itself what cannot be.

        Raises:
            ValueError: A value of another type or one that is no JSON, a
                status that is none of the list, `ok` with another exit
                code than 0, an exit code without a command, a number
                beyond its column, an artifact's name that is no SHA-256.
        """
        _require(
            _plain(self.node_alias, str) and _plain(self.instance_name, str),
            "a node and an instance are named by plain strings",
        )
        _require(
            isinstance(self.argv, list | tuple) and all(_plain(part, str) for part in self.argv),
            "a command is a list of strings",
        )
        code = self.exit_code
        _require(
            code is None or (_plain(code, int) and -_MAX_INT - 1 <= code <= _MAX_INT),
            "an exit code is an integer",
        )
        _require(self.status in get_args(Status), "a status is one of the list")
        _require(
            self.status != "ok" or code in (None, 0), "a command that ended otherwise is not ok"
        )
        _require(code is None or len(self.argv) > 0, "an exit code is a command's")
        took = self.duration_ms
        _require(
            took is None or (_plain(took, int) and 0 <= took <= _MAX_BIGINT),
            "a duration is a count of milliseconds",
        )
        _require(
            all(
                name is None or _hash(name) for name in (self.stdout_artifact, self.stderr_artifact)
            ),
            "an artifact is named by its SHA-256",
        )
        _require(_plain(self.truncated, bool), "an output was cut or it was not")
        _require(
            self.post_check is None
            or (isinstance(self.post_check, Mapping) and _json(dict(self.post_check))),
            "a check's result is an object of JSON",
        )
        # The row is what was checked: a later change to what it was made of is not in it.
        object.__setattr__(self, "argv", tuple(self.argv))
        if self.post_check is not None:
            checked = MappingProxyType(deepcopy(dict(self.post_check)))
            object.__setattr__(self, "post_check", checked)


class Writer:
    """What writes records, as the role its engine connects with: each in one transaction."""

    def __init__(self, engine: Engine, timeout_s: int = TIMEOUT_S) -> None:
        """Write through ENGINE.

        Args:
            engine: An engine of the role that writes the records.
            timeout_s: The seconds one insert has.
        """
        self._engine: Final = engine
        self._timeout_ms: Final = str(timeout_s * 1000)

    def _write(self, statement: Executable) -> Any:
        """Run STATEMENT in a transaction of its own; what it returns, or None.

        An insert that asks for nothing back is made `inline`: left to
        itself the library asks for the new row's ID, which the role may
        read of a call's row alone.
        """
        written = False
        returned: Any = None
        try:
            with self._engine.begin() as conn:
                conn.execute(select(func.set_config("statement_timeout", self._timeout_ms, True)))
                result = conn.execute(statement)
                returned = result.scalar_one() if result.returns_rows else None
            written = True
        except (SQLAlchemyError, psycopg.Error, OSError):
            # The database's error holds the statement and its values: it goes no further.
            written = False
        if not written:
            raise RecordError
        return returned

    def check(self) -> None:
        """Ask the database for nothing but an answer, as the writer's role.

        Raises:
            RecordError: It did not answer.
        """
        self._write(select(literal(1)))


class Records(Writer):
    """The writer of a call's records."""

    def tool_call(self, row: ToolCall) -> int:
        """Record a call.

        Returns:
            The row's ID, which its decision and what ran for it name.

        Raises:
            RecordError: The row was not written: no such run, a run that
                is sealed, a value the database does not take, no answer
                in time.
        """
        statement = (
            insert(tool_calls)
            .values(
                run_id=row.run_id,
                step=row.step,
                caller=row.caller,
                tool=row.tool,
                tool_version=row.tool_version,
                args=dict(row.args),
                meta=dict(row.meta),
                valid=row.valid,
                validation_error=row.validation_error,
                created_at=func.now(),
            )
            .returning(tool_calls.c.id)
        )
        written = self._write(statement)
        if type(written) is not int:
            raise RecordError
        return written

    def policy_decision(self, tool_call: int, row: PolicyDecision) -> None:
        """Record the decision on the call whose row has the ID TOOL_CALL.

        Raises:
            RecordError: The row was not written: no such call, a run that
                is sealed, no answer in time.
        """
        self._write(
            insert(policy_decisions)
            .inline()
            .values(
                tool_call_id=tool_call,
                effect=row.effect,
                rule_id=row.rule_id,
                reason=row.reason,
                input_hash=row.input_hash,
                bundle_hash=row.bundle_hash,
                created_at=func.now(),
            )
        )

    def execution(self, tool_call: int, row: Execution) -> None:
        """Record what ran for the call whose row has the ID TOOL_CALL.

        Raises:
            RecordError: The row was not written: no such call, an
                artifact that is not there, a run that is sealed, a value
                the database does not take, no answer in time.
        """
        self._write(
            insert(executions)
            .inline()
            .values(
                tool_call_id=tool_call,
                node_alias=row.node_alias,
                instance_name=row.instance_name,
                argv=list(row.argv),
                exit_code=row.exit_code,
                status=row.status,
                duration_ms=row.duration_ms,
                stdout_artifact=row.stdout_artifact,
                stderr_artifact=row.stderr_artifact,
                truncated=row.truncated,
                # No check is no value: left to itself the column would take a JSON null.
                post_check=null() if row.post_check is None else dict(row.post_check),
            )
        )
