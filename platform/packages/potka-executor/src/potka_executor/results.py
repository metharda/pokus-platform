"""A call's result: what a model is told of what its call came to.

A result is the answer to a call that was taken and decided: the output of
what ran, a denial, or an error the model made or can act on. It is always
answered 200; what is no result (a caller's mistake, a failure of the
infrastructure) is in `potka_executor.errors`.

- **`ok`**: the command ended with status 0, or the handler did its work.
- **`error`**: an unknown tool, an invalid call, a handler's refusal, or a
  command that ended with another status than 0. Where the error is the
  executor's own finding it has a code of a closed list, and for an
  argument's error the argument's name.
- **`denied`**: the policy denied the call, or its approval was denied or
  timed out.
- **`timeout`**: the command reached its time limit.

What the executor itself says in a result is fixed: a code of the closed
list with the words that belong to it (`WORDS`). They hold nothing of the
call, of a target or of another run. What a target printed is the target's
and stands in `stdout` and `stderr`, never among the executor's words.

A result cannot say what did not happen: under a decision that denied,
nothing ran, so there is no exit status, no output and no check's result.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Final, Literal, Self, get_args

from potka_tools.arguments import ErrorCode
from pydantic import BaseModel, ConfigDict, Field, model_validator

from potka_executor.policy import Effect, Word

Status = Literal["ok", "error", "denied", "timeout"]
HandlerCode = Literal[
    "not_found",
    "not_a_file",
    "link_outside",
    "too_large",
    "not_text",
    "patch_rejected",
    "directive_not_allowed",
    "validation_failed",
]
"""Why a handler did not do what was asked."""
UnknownTool = Literal["unknown_tool"]
Code = ErrorCode | UnknownTool | HandlerCode
"""Every code a result's error can have."""

CODES: Final[tuple[str, ...]] = (
    *get_args(ErrorCode),
    *get_args(UnknownTool),
    *get_args(HandlerCode),
)
UNKNOWN_TOOL: Final = "unknown_tool"
NEVER_RAN: Final[frozenset[str]] = frozenset((*get_args(ErrorCode), *get_args(UnknownTool)))
"""The codes of a call that is none its tool takes: the policy denies it,
and nothing runs. Every other code is a handler's, which had its permit."""
DENIED_BY_APPROVAL: Final = "denied_by_approval"
REQUIRE_APPROVAL: Final = "require_approval"
DENY: Final = "deny"

WORDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "not_an_object": "the arguments are not an object",
        "forbidden": "this tool may not be called",
        "unknown_argument": "the tool has no such argument",
        "missing_argument": "a required argument is missing",
        "wrong_type": "the argument's value is of the wrong type",
        "not_allowed": "the argument's value is not one of the allowed values",
        "out_of_range": "the argument's value is out of its range",
        "bad_form": "the argument's value has not the required form",
        "unknown_node": "the run has no such node",
        "not_in_context": "the node has nothing of that name",
        "path_not_allowed": "the path is not in a place the tool may use",
        "not_renderable": "the arguments make no command",
        "bad_meta": "what a changing call must state of itself is missing or malformed",
        "unknown_tool": "no such tool",
        "not_found": "no such file or directory",
        "not_a_file": "not a regular file",
        "link_outside": "the path leads out of the places the tool may use",
        "too_large": "the file is larger than the tool reads",
        "not_text": "the file is not text",
        "patch_rejected": "the patch does not apply to the file",
        "directive_not_allowed": "the patch writes a directive it may not write",
        "validation_failed": "the check of the changed file failed, and the file is as it was",
    }
)
"""What the executor says for each code: the same words every time."""

Argument = Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]{0,62}$")]
"""An argument's name as the tools' checks give it back: lowercase words,
with or without an underscore before them."""


class Model(BaseModel):
    """A part of a result: no key it does not know, nothing converted, nothing changed.

    An error about one names what is wrong and never repeats what was
    given: that can be a target's output.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class Policy(Model):
    """What the policy decided about the call."""

    effect: Effect
    reason: Word


class Error(Model):
    """The executor's own finding about a call."""

    code: Code
    argument: Argument | None = None
    """The argument that was refused, where the error is of one."""
    message: str
    """The code's words."""

    @model_validator(mode="after")
    def _fixed(self) -> Self:
        if self.message != WORDS[self.code]:
            raise ValueError("an error's words are the ones of its code")
        return self


class PostCheck(Model):
    """What the tool's check after its command came to."""

    exit_code: int
    stdout: str
    stderr: str


class Result(Model):
    """What a call came to."""

    status: Status
    exit_code: int | None = None
    """The command's status; None when no command ended."""
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False
    """Whether an output was cut."""
    post_check: PostCheck | None = None
    duration_ms: Annotated[int, Field(ge=0)]
    policy: Policy
    error: Error | None = None

    @model_validator(mode="after")
    def _happened(self) -> Self:
        effect, reason = self.policy.effect, self.policy.reason
        by_approval = effect == REQUIRE_APPROVAL and reason == DENIED_BY_APPROVAL
        if reason == DENIED_BY_APPROVAL and effect != REQUIRE_APPROVAL:
            raise ValueError("only an approval that was required can deny by approval")
        if effect == DENY or by_approval:
            ran = (self.exit_code, self.stdout, self.stderr, self.truncated, self.post_check)
            if ran != (None, "", "", False, None):
                raise ValueError("nothing ran under a denial")
            if self.status not in ("denied", "error"):
                raise ValueError("a denial is told as one, or as the call's error")
        elif self.status == "denied":
            raise ValueError("a call that was not denied is not told as denied")
        if by_approval and self.status != "denied":
            raise ValueError("a denial by approval is told as one")
        if self.status != "error" and self.error is not None:
            raise ValueError("only an error has an error's code")
        if self.status == "error" and self.error is None and self.exit_code in (None, 0):
            raise ValueError("an error is the executor's finding or a command's status")
        if self.error is not None and (effect == DENY) != (self.error.code in NEVER_RAN):
            raise ValueError("a call that is none is denied, and only a call that ran is refused")
        if self.status == "timeout" and self.exit_code == 0:
            raise ValueError("a command that ended with 0 did not reach its time limit")
        if self.status == "ok" and self.exit_code not in (None, 0):
            raise ValueError("a command that ended otherwise than with 0 is not ok")
        return self


def error(code: Code, argument: str | None = None) -> Error:
    """The error of CODE, with its words.

    Raises:
        pydantic.ValidationError: CODE is none of the list, or ARGUMENT
            is no argument's name.
    """
    return Error(code=code, argument=argument, message=WORDS.get(code, ""))


def invalid(code: Code, argument: str | None, policy: Policy, duration_ms: int) -> Result:
    """The result of a call that is none its tool takes, as the policy denied it.

    Raises:
        pydantic.ValidationError: POLICY is no denial, or CODE is a
            handler's.
    """
    return Result(
        status="error", duration_ms=duration_ms, policy=policy, error=error(code, argument)
    )


def denied(policy: Policy, duration_ms: int) -> Result:
    """The result of a call the policy denied."""
    return Result(status="denied", duration_ms=duration_ms, policy=policy)


def denied_by_approval(duration_ms: int) -> Result:
    """The result of a call whose approval was denied or timed out."""
    policy = Policy(effect=REQUIRE_APPROVAL, reason=DENIED_BY_APPROVAL)
    return Result(status="denied", duration_ms=duration_ms, policy=policy)
