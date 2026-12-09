"""Checking one call: a tool's arguments, as a model gave them, against a run's context.

Nothing a model writes reaches a command or a handler unchecked. A call's
arguments are checked in a fixed order, and the first check that fails is
the error; within a check, the first argument in name order:

1. the arguments are a JSON object;
2. the tool's JSON Schema, the one the model was given (`argument_schema`),
   and the rules of each argument that need no context (`Arg.problem`): an
   unknown argument, else a missing one, else the first argument with a
   value that is of the wrong type, not allowed, out of range or of a bad
   form. The schema is what the model was told; the rules are what binds:
   a pattern matches the whole value, an integer is no boolean and no
   float, a string and a path are printable ASCII;
3. the node is one of the run's;
4. a value with a source is in that list of the node;
5. a path, made normal, is allowed: a patchable one never a unit of
   systemd's, in a place whose files are run or in a directory of systemd's
   (`potka_core.places`), whatever the node's patchable paths say;
6. a value that is a whole element of the tool's command, or of the command
   that checks it afterwards, is not empty and does not begin with ``-``.
   This is a floor under every tool, so that no value reads as an option;
   what a value may be to its program is its argument's pattern, enum or
   source.

A call is checked whole before anything is decided about it: what could
keep its command from being made is found here, and making the command
cannot fail afterwards.

A call that passes becomes a :class:`Call`: the arguments in their checked
form (defaults filled in, paths normal) and what each of them is in a
command. An :class:`ArgumentError` names the argument and the rule and
never a value: not the one given, and nothing of the context, so an error
tells a model nothing that a successful call would not.

A path is checked here as a text. What it is in a target (a link, and
where the link leads) only the target can say: whoever carries a call out
has the target resolve the path and holds the answer to the same rule
(:func:`resolved`), so that the path a command is made of is the one the
rule was applied to last.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal, cast

import jsonschema
from potka_core.places import in_command_place, in_systemd_directory, is_unit_file

from potka_tools.context import Context, NodeContext
from potka_tools.registry import FORBIDDEN, NODES, Arg, Tool
from potka_tools.template import standalone
from potka_tools.values import below, is_normal, is_text, normalize, refused, within

ErrorCode = Literal[
    "not_an_object",
    "forbidden",
    "unknown_argument",
    "missing_argument",
    "wrong_type",
    "not_allowed",
    "out_of_range",
    "bad_form",
    "unknown_node",
    "not_in_context",
    "path_not_allowed",
    "not_renderable",
    "bad_meta",
]
# Of one argument's problems the first of these is the one reported.
_ORDER: Final[tuple[ErrorCode, ...]] = ("wrong_type", "not_allowed", "out_of_range", "bad_form")
# What the schema's keywords say, in the words of the codes.
_KEYWORDS: Final[Mapping[str, ErrorCode]] = {
    "type": "wrong_type",
    "enum": "not_allowed",
    "minimum": "out_of_range",
    "maximum": "out_of_range",
    "pattern": "bad_form",
    "minLength": "bad_form",
    "maxLength": "bad_form",
}
_SAID: Final[Mapping[ErrorCode, str]] = {
    "wrong_type": "not of the type the tool asks for",
    "not_allowed": "not one of its allowed values",
    "out_of_range": "not within its bounds",
    "bad_form": "not of the form the tool asks for",
}
META: Final = "_meta"
META_TEXT_MAX: Final = 2000
# The form in which a model states a confidence, and where: one digit from 0 to 9, after
# what it judges. The schemas below and the compiled tools are of this form.
CONFIDENCE_FORMAT: Final = "digit_0_9_after/1"
CONFIDENCE_MAX: Final = 9
# The order of the properties and of ``required`` is part of what a model is told: the
# confidence comes last, after the reasons it rests on.
META_SCHEMA: Final[Mapping[str, Any]] = {
    "type": "object",
    "properties": {
        "rationale": {
            "type": "string",
            "minLength": 1,
            "maxLength": META_TEXT_MAX,
            "description": "Why you take this action.",
        },
        "expected_effect": {
            "type": "string",
            "minLength": 1,
            "maxLength": META_TEXT_MAX,
            "description": "What you expect the action to change.",
        },
        "action_confidence": {
            "type": "integer",
            "minimum": 0,
            "maximum": CONFIDENCE_MAX,
            "description": (
                "How confident you are that this action is right, as one digit: 0 means "
                "certainly wrong, 9 certainly right, and 10 is never used."
            ),
        },
    },
    "required": ["rationale", "expected_effect", "action_confidence"],
    "additionalProperties": False,
}
"""What a mutating call says of itself; the model writes it among the call's arguments."""


class ArgumentError(ValueError):
    """A call's arguments do not fit its tool or the run's context.

    Attributes:
        code: Which rule was broken; one of a closed list.
        argument: The argument's name, or None when the error is of none
            or of an argument the tool has not, whose name is not lowercase
            words (an unknown name of that form is given back, ``_meta``
            too, so that a model sees which of its arguments was refused).
    """

    def __init__(self, code: ErrorCode, argument: str | None, message: str) -> None:
        """Keep the code and the argument.

        Args:
            code: Which rule was broken.
            argument: The argument's name, or None.
            message: The rule in words; no value of the call or the context.
        """
        super().__init__(message if argument is None else f"{argument}: {message}")
        self.code = code
        self.argument = argument


@dataclass(frozen=True)
class Call:
    """A call whose arguments were checked.

    Attributes:
        tool: The tool.
        node: The alias of the node the call names, or None for a tool
            without one.
        args: The arguments in their checked form: defaults filled in,
            paths normal. Two calls are the same call when these are equal.
        values: What each argument is in a command: a string as it is, an
            integer in decimal digits, a path in its normal form, the name
            of an endpoint as its URL. The node and a text have none.
    """

    tool: Tool
    node: str | None
    args: Mapping[str, str | int]
    values: Mapping[str, str]


@dataclass(frozen=True)
class Meta:
    """What a mutating call says of itself.

    Attributes:
        action_confidence: The model's confidence in the action as a share,
            0 to 1: the digit it stated, divided by 9.
        rationale: Why the action is taken.
        expected_effect: What the action is expected to change.
        digit: The confidence as the model stated it, 0 to 9.

    Raises:
        ValueError: The digit is no integer from 0 to 9, or the share is
            not the digit's ninth.
    """

    action_confidence: float
    rationale: str
    expected_effect: str
    digit: int

    def __post_init__(self) -> None:
        """Refuse a statement whose share and digit do not agree."""
        digit = self.digit
        if type(digit) is not int or not 0 <= digit <= CONFIDENCE_MAX:
            raise ValueError("a confidence is stated as one digit, 0 to 9")
        if self.action_confidence != digit / CONFIDENCE_MAX:
            raise ValueError("a confidence's share is its digit's ninth")


def _property(arg: Arg) -> dict[str, Any]:
    said: dict[str, Any]
    if arg.type == "integer":
        said = {"type": "integer", "minimum": arg.minimum, "maximum": arg.maximum}
    else:
        said = {"type": "string", "minLength": 1, "maxLength": arg.length}
        if arg.pattern is not None:
            said["pattern"] = arg.pattern
        if arg.enum is not None:
            said["enum"] = list(arg.enum)
    if arg.default is not None:
        said["default"] = arg.default
    if arg.description is not None:
        said["description"] = arg.description
    return said


def argument_schema(tool: Tool) -> dict[str, Any]:
    """The JSON Schema of TOOL's arguments, as a model is given it.

    It says a value's type, bounds, length, pattern, enum and default. It
    says nothing of where a value must come from in a run: no source, no
    root of a path.
    """
    return {
        "type": "object",
        "properties": {name: _property(arg) for name, arg in sorted(tool.args.items())},
        "required": sorted(name for name, arg in tool.args.items() if arg.default is None),
        "additionalProperties": False,
    }


def _static(tool: Tool, args: Mapping[str, object]) -> None:
    """Step 2: the schema and the rules without a context; raise for the first problem."""
    unknown = sorted(name for name in args if name not in tool.args)
    if unknown:
        # The model's own text: given back only in the form of a name, with or without a
        # leading underscore.
        named = unknown[0] if re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", unknown[0]) else None
        raise ArgumentError("unknown_argument", named, "the tool has no such argument")
    missing = sorted(n for n, arg in tool.args.items() if arg.default is None and n not in args)
    if missing:
        raise ArgumentError("missing_argument", missing[0], "required")
    found: dict[str, set[ErrorCode]] = {}
    validator = jsonschema.Draft202012Validator(argument_schema(tool))
    for error in validator.iter_errors(args):
        if error.absolute_path and str(error.validator) in _KEYWORDS:
            found.setdefault(str(error.absolute_path[0]), set()).add(
                _KEYWORDS[str(error.validator)]
            )
    for name, value in args.items():
        problem = tool.args[name].problem(value)
        if problem is not None:
            found.setdefault(name, set()).add(problem)
    for name in sorted(found):
        code = next(code for code in _ORDER if code in found[name])
        raise ArgumentError(code, name, _SAID[code])


def _in_context(
    tool: Tool, args: Mapping[str, str | int], node: NodeContext | None, context: Context
) -> None:
    """Step 4: every value with a source is in that list: the run's nodes, or the node's."""
    for name, arg in sorted(tool.args.items()):
        value = args[name]
        if name == "node" or arg.source is None or arg.type != "string":
            continue
        if arg.source == NODES:
            listed = context.node(str(value)) is not None
        elif arg.source == "context.node.services":
            listed = node is not None and value in node.services
        else:
            listed = node is not None and node.url(str(value)) is not None
        if not listed:
            raise ArgumentError("not_in_context", name, "not one the run has for it")


def _allowed(arg: Arg, node: NodeContext | None, normal: str) -> bool:
    """Whether the normal path NORMAL is one the path argument ARG may be, on NODE."""
    if refused(normal):
        return False
    if arg.within is not None:
        return below(normal, arg.within)
    if node is None:
        return False
    if arg.source == "context.node.patchable_paths":
        # The run's registration holds its patchable paths to the same places; this holds the
        # path itself, as given and as its node resolved it. A unit's file is told by its name
        # wherever it lies: systemd can be given one from any directory.
        return (
            within(normal, node.patchable)
            and not is_unit_file(normal)
            and not in_command_place(normal)
            and not in_systemd_directory(normal)
        )
    return within(normal, node.readable)


def _paths(tool: Tool, args: dict[str, str | int], node: NodeContext | None) -> None:
    """Step 5: every path is made normal and is allowed; ARGS then holds the normal forms."""
    for name, arg in sorted(tool.args.items()):
        if arg.type != "path":
            continue
        normal = normalize(str(args[name]))
        if normal is None:
            raise ArgumentError("bad_form", name, _SAID["bad_form"])
        # One refusal for a refused place and a place that is not allowed, so that an
        # error does not say which it was.
        if not _allowed(arg, node, normal):
            raise ArgumentError("path_not_allowed", name, "not a path this tool may be given")
        args[name] = normal


def _values(tool: Tool, args: Mapping[str, str | int], node: NodeContext | None) -> dict[str, str]:
    values: dict[str, str] = {}
    for name, arg in tool.args.items():
        value = args[name]
        if name == "node" or arg.type == "text":
            continue
        if arg.source == "context.node.http_endpoints" and node is not None:
            values[name] = node.url(str(value)) or ""
        else:
            values[name] = str(value)
    return values


def _alone(tool: Tool, values: Mapping[str, str]) -> None:
    """Step 6: no value that is a whole element of a command reads as an option."""
    templates = [said.argv for said in (tool.command, tool.post_check) if said is not None]
    for name in sorted(frozenset[str]().union(*(standalone(template) for template in templates))):
        if not values[name] or values[name].startswith("-"):
            raise ArgumentError("not_renderable", name, "may not be empty or begin with a dash")


def check(tool: Tool, args: object, context: Context) -> Call:
    """Check a call's arguments against its tool and the run's context.

    Args:
        tool: The tool the call names.
        args: The call's arguments as they were given, without ``_meta``.
        context: The run's nodes.

    Returns:
        The checked call.

    Raises:
        ArgumentError: The tool is forbidden, or the arguments do not fit
            (the module's docstring has the order of the checks).
    """
    if tool.risk == FORBIDDEN:
        raise ArgumentError("forbidden", None, f"the tool {tool.name} is forbidden")
    if not isinstance(args, dict) or not all(isinstance(name, str) for name in args):
        raise ArgumentError("not_an_object", None, "the arguments are not an object")
    _static(tool, args)
    # After step 2 a given value is of its argument's type, and one left out has a default,
    # which was held to its argument's own rules when the registry was loaded. The steps
    # after this one read a default like a given value.
    checked = {
        name: cast("str | int", args.get(name, arg.default))
        for name, arg in sorted(tool.args.items())
    }
    node = None
    if "node" in tool.args:
        node = context.node(str(checked["node"]))
        if node is None:
            raise ArgumentError("unknown_node", "node", "not a node of this run")
    _in_context(tool, checked, node, context)
    _paths(tool, checked, node)
    values = _values(tool, checked, node)
    _alone(tool, values)
    # Read-only views: a holder of the call cannot change what was checked.
    return Call(
        tool,
        node.alias if node is not None else None,
        MappingProxyType(checked),
        MappingProxyType(values),
    )


def path_arguments(tool: Tool) -> tuple[str, ...]:
    """The names of TOOL's arguments that are paths, sorted."""
    return tuple(sorted(name for name, arg in tool.args.items() if arg.type == "path"))


def resolved(call: Call, context: Context, argument: str, path: str) -> Call:
    """CALL with its path ARGUMENT as a target resolved it, held to the argument's rule.

    The rule is the one `check` held the argument to: printable ASCII in
    its normal form, in a place the tool may be given on the call's node,
    never in ``/dev``, ``/proc`` or ``/sys``. PATH is not made normal
    here: what a target resolved is normal, and a path that is not is
    refused.

    Args:
        call: A checked call.
        context: The run's nodes, as `check` was given them.
        argument: The name of one of the tool's path arguments.
        path: What the target answered for the path, or for a part of
            it with the rest as it was asked.

    Returns:
        The call with PATH as what the argument is in a command. Its
        ``args`` are the ones that were checked and decided: it is the
        same call.

    Raises:
        ArgumentError: ``path_not_allowed``: PATH does not pass the rule.
        ValueError: ARGUMENT is no path argument of the call's tool, or
            the call's node is none of CONTEXT: a caller's mistake.
    """
    arg = call.tool.args.get(argument)
    if arg is None or arg.type != "path":
        raise ValueError("not a path argument of the call's tool")
    node = None if call.node is None else context.node(call.node)
    if call.node is not None and node is None:
        raise ValueError("the call's node is none of the context")
    # The argument's own rules first: what is no text of its form is not looked at further.
    if arg.problem(path) is not None or not is_normal(path) or not _allowed(arg, node, path):
        raise ArgumentError("path_not_allowed", argument, "not a path this tool may be given")
    values = {**call.values, argument: path}
    _alone(call.tool, values)
    return Call(call.tool, call.node, call.args, MappingProxyType(values))


def check_meta(tool: Tool, meta: object) -> Meta | None:
    """Check what a mutating call says of itself.

    Args:
        tool: The tool the call names.
        meta: The call's ``_meta``, or None when it has none.

    Returns:
        The checked statement; None for a read-only tool, whatever was
        given: a model that adds one to a read-only call loses nothing.

    Raises:
        ArgumentError: The tool is forbidden; or it is mutating and META is
            not an object with exactly a rationale and an expected effect,
            each a text of at most :data:`META_TEXT_MAX` characters, and a
            confidence that is an integer from 0 to 9. A boolean, a text
            and a float are no integer, 7.0 and 0.5 alike, though a JSON
            Schema takes 7.0 for one: a confidence is never rounded.
    """
    if tool.risk == FORBIDDEN:
        raise ArgumentError("forbidden", None, f"the tool {tool.name} is forbidden")
    if not tool.mutating:
        return None
    wrong = ArgumentError(
        "bad_meta",
        META,
        "an object with rationale, expected_effect and action_confidence (one digit, 0 to 9) "
        "is needed",
    )
    if not isinstance(meta, dict) or set(meta) != set(META_SCHEMA["required"]):
        raise wrong
    digit = meta["action_confidence"]
    # The type itself, not what it could be read as: True is an int to isinstance, and 7.0
    # equals 7.
    if type(digit) is not int or not 0 <= digit <= CONFIDENCE_MAX:
        raise wrong
    texts = (meta["rationale"], meta["expected_effect"])
    if not all(
        isinstance(text, str) and len(text) <= META_TEXT_MAX and is_text(text) for text in texts
    ):
        raise wrong
    return Meta(digit / CONFIDENCE_MAX, texts[0], texts[1], digit)
