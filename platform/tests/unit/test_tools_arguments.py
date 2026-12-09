"""Checking a call: what passes, what is refused and with which code, and what an error says."""

from __future__ import annotations

import json
from typing import Any, get_args

import jsonschema
import pytest
from hypothesis import given
from hypothesis import strategies as st
from potka_core import directives, places
from potka_testing import patchable
from potka_testing.tool_context import context
from potka_testing.tools import (
    changed,
    forbidden,
    handler,
    http_probe,
    remove_file,
    restart_service,
    tail_journal,
    tool,
)
from potka_tools import context as context_models
from potka_tools import values
from potka_tools.arguments import (
    CONFIDENCE_FORMAT,
    META_SCHEMA,
    ArgumentError,
    Call,
    ErrorCode,
    Meta,
    argument_schema,
    check,
    check_meta,
    path_arguments,
    resolved,
)
from potka_tools.context import Context
from potka_tools.render import render

CONTEXT = context()
RESTART = tool(restart_service())
TAIL = tool(tail_journal())
REMOVE = tool(remove_file())
PROBE = tool(http_probe())
READ = tool(handler("read_file"))
PATCH = tool(handler("apply_config_patch"))
LOGS = tool(handler("query_logs"))
NODES = tool(handler("list_nodes"))
REBOOT = tool(forbidden())
META = {"rationale": "It is down.", "expected_effect": "It runs.", "action_confidence": 7}


class Seven(int):
    """An integer of another type than int."""


def refusal(used: Any, args: object, run: Context = CONTEXT) -> ArgumentError:
    with pytest.raises(ArgumentError) as raised:
        check(used, args, run)
    return raised.value


def test_a_checked_call_holds_its_checked_form_and_what_each_argument_is_in_a_command() -> None:
    call = check(RESTART, {"unit": "nginx.service", "node": "web"}, CONTEXT)
    assert call == Call(
        RESTART, "web", {"node": "web", "unit": "nginx.service"}, {"unit": "nginx.service"}
    )
    # A default is filled in, and an integer is its decimal digits.
    call = check(TAIL, {"node": "web", "unit": "webapp.service"}, CONTEXT)
    assert call.args == {"lines": 100, "node": "web", "unit": "webapp.service"}
    assert call.values == {"lines": "100", "unit": "webapp.service"}
    assert (
        check(TAIL, {"node": "web", "unit": "nginx.service", "lines": 7}, CONTEXT).values["lines"]
        == "7"
    )
    # A path is made normal, and only its normal form goes on.
    call = check(REMOVE, {"node": "db", "path": "/var//cache/./a/../b/"}, CONTEXT)
    assert (call.args["path"], call.values["path"]) == ("/var/cache/b", "/var/cache/b")
    # An endpoint's name is its URL in a command, and the URL's host is the alias.
    call = check(PROBE, {"node": "web", "endpoint": "admin", "via": "db"}, CONTEXT)
    assert call.args == {"endpoint": "admin", "node": "web", "via": "db"}
    assert call.values == {"endpoint": "https://web:8443/health", "via": "db"}
    assert (
        check(PROBE, {"node": "web", "endpoint": "site", "via": "web"}, CONTEXT).values["endpoint"]
        == "http://web:80/"
    )
    # A text is checked and never part of a command; a tool without a node has none.
    diff = "--- a\n+++ b\n@@ -1 +1 @@\n-x\n+\tcaf\u00e9\n"
    patch = {"node": "web", "path": "/etc/nginx/sites-available/default", "diff": diff}
    call = check(PATCH, patch, CONTEXT)
    assert (call.args["diff"], call.values) == (diff, {"path": patch["path"]})
    assert check(NODES, {}, CONTEXT) == Call(NODES, None, {}, {})


def test_a_value_may_begin_with_a_dash_only_inside_an_option() -> None:
    args = {"node": "web", "unit": "nginx.service", "since": "-1h"}
    assert check(OPTION, args, CONTEXT).values["since"] == "-1h"
    assert check(DASHED, {**args, "since": "15m"}, CONTEXT).values["since"] == "15m"
    assert check(DASHED, {"node": "web", "unit": "nginx.service"}, CONTEXT).args["since"] == "1h"


def test_a_checked_call_cannot_be_changed() -> None:
    call = check(READ, {"node": "web", "path": "/etc/nginx/a"}, CONTEXT)
    assert check(ALONE, {"node": "web", "unit": "nginx.service"}, CONTEXT).values["since"] == "1h"
    with pytest.raises(TypeError):
        call.args["path"] = "/etc/shadow"  # type: ignore[index]
    with pytest.raises(TypeError):
        call.values["path"] = "/etc/shadow"  # type: ignore[index]
    with pytest.raises(AttributeError):
        call.node = "db"  # type: ignore[misc]
    assert (call.args["path"], call.values["path"]) == ("/etc/nginx/a", "/etc/nginx/a")


def test_what_can_be_patched_can_be_read_and_an_allowed_path_itself_is_allowed() -> None:
    for path in ("/etc/nginx", "/etc/nginx/conf.d/a.conf", "/srv/conf", "/srv/conf/app.ini"):
        assert check(READ, {"node": "web", "path": path}, CONTEXT).args["path"] == path
    assert check(PATCH, {"node": "web", "path": "/srv/conf/a", "diff": "x"}, CONTEXT).node == "web"


# The context with the refused roots among what may be read.
_PROC = json.loads(CONTEXT.model_dump_json())
_PROC["nodes"][0]["readable_paths"] += ["/proc", "/dev/shm", "/sys/fs/cgroup", "/dev"]  # noqa: S108
WIDE = Context.model_validate_json(json.dumps(_PROC), strict=True)
# A tool whose pattern lets a value begin with a dash: alone in the command that checks
# the tool afterwards, and in an option of the tool's own.
SINCE = {"type": "string", "pattern": "^-?[0-9]+[smh]$", "default": "1h"}
DASHED = tool(
    changed(
        changed(
            changed(restart_service(), "args.since", SINCE),
            "exec.argv",
            ["journalctl", "--since={since}", "{unit}"],
        ),
        "post_check.argv",
        ["journalctl", "--since", "{since}"],
    )
)
OPTION = tool(
    changed(
        changed(tail_journal(), "args.since", SINCE),
        "exec.argv",
        ["journalctl", "--since={since}", "--unit={unit}", "--lines={lines}"],
    )
)
# The same value alone in the tool's own command, which has no command that checks it.
ALONE = tool(
    changed(
        changed(
            changed(restart_service(), "args.since", SINCE),
            "exec.argv",
            ["journalctl", "--since", "{since}", "--unit={unit}"],
        ),
        "post_check",
        drop=True,
    )
)
LONG = "a" * 256
REFUSALS: list[tuple[Any, object, str, str | None]] = [
    (RESTART, None, "not_an_object", None),
    (RESTART, {1: "web", "unit": "nginx.service"}, "not_an_object", None),
    (RESTART, [], "not_an_object", None),
    (RESTART, "node=web", "not_an_object", None),
    (RESTART, 7, "not_an_object", None),
    (REBOOT, {}, "forbidden", None),
    (REBOOT, {"node": "web"}, "forbidden", None),
    (REBOOT, None, "forbidden", None),
    # An argument the tool does not have; its name is given back only when it is one.
    (RESTART, {"node": "web", "unit": "nginx.service", "force": True}, "unknown_argument", "force"),
    (RESTART, {"node": "web", "unit": "nginx.service", "_meta": META}, "unknown_argument", "_meta"),
    (RESTART, {"node": "web", "unit": "nginx.service", "x\ny": 1}, "unknown_argument", None),
    (RESTART, {"node": "web", "unit": "nginx.service", "X" * 80: 1}, "unknown_argument", None),
    (NODES, {"node": "web"}, "unknown_argument", "node"),
    # Unknown before missing, missing before a value, and the first argument in name order.
    (RESTART, {"node": 7, "zz": 1}, "unknown_argument", "zz"),
    (RESTART, {"node": 7}, "missing_argument", "unit"),
    (RESTART, {}, "missing_argument", "node"),
    (RESTART, {"node": 7, "unit": 7}, "wrong_type", "node"),
    (TAIL, {"node": "web", "unit": "nginx.service", "lines": "5"}, "wrong_type", "lines"),
    (TAIL, {"node": "web", "unit": "nginx.service", "lines": True}, "wrong_type", "lines"),
    (TAIL, {"node": "web", "unit": "nginx.service", "lines": 5.0}, "wrong_type", "lines"),
    (TAIL, {"node": "web", "unit": "nginx.service", "lines": 1e2}, "wrong_type", "lines"),
    (TAIL, {"node": "web", "unit": "nginx.service", "lines": None}, "wrong_type", "lines"),
    (RESTART, {"node": None, "unit": "nginx.service"}, "wrong_type", "node"),
    (RESTART, {"node": ["web"], "unit": "nginx.service"}, "wrong_type", "node"),
    (TAIL, {"node": "web", "unit": "nginx.service", "lines": 0}, "out_of_range", "lines"),
    (TAIL, {"node": "web", "unit": "nginx.service", "lines": 501}, "out_of_range", "lines"),
    (TAIL, {"node": "web", "unit": "nginx.service", "lines": -1}, "out_of_range", "lines"),
    (
        LOGS,
        {"node": "web", "service": "nginx.service", "since": "1h", "level": "debug"},
        "not_allowed",
        "level",
    ),
    (
        LOGS,
        {"node": "web", "service": "nginx.service", "since": "1 hour", "level": "info"},
        "bad_form",
        "since",
    ),
    # A pattern is matched whole; a string is printable ASCII, not empty, not too long.
    (RESTART, {"node": "web", "unit": "nginx"}, "bad_form", "unit"),
    (RESTART, {"node": "web", "unit": "nginx.service\n"}, "bad_form", "unit"),
    (RESTART, {"node": "web", "unit": "--now nginx.service"}, "bad_form", "unit"),
    (RESTART, {"node": "web", "unit": "ngin\u0445.service"}, "bad_form", "unit"),
    (RESTART, {"node": "web", "unit": ""}, "bad_form", "unit"),
    (RESTART, {"node": "", "unit": "nginx.service"}, "bad_form", "node"),
    (RESTART, {"node": "web\x00", "unit": "nginx.service"}, "bad_form", "node"),
    (RESTART, {"node": "w" * 1025, "unit": "nginx.service"}, "bad_form", "node"),
    (PATCH, {"node": "web", "path": "/srv/conf/a", "diff": ""}, "bad_form", "diff"),
    (PATCH, {"node": "web", "path": "/srv/conf/a", "diff": "a\x1b[2Jb"}, "bad_form", "diff"),
    (PATCH, {"node": "web", "path": "/srv/conf/a", "diff": "x" * 65537}, "bad_form", "diff"),
    # The node, then what the node has.
    (RESTART, {"node": "cache", "unit": "nginx.service"}, "unknown_node", "node"),
    (RESTART, {"node": "Web", "unit": "nginx.service"}, "unknown_node", "node"),
    (RESTART, {"node": "cache", "unit": "none.service"}, "unknown_node", "node"),
    (RESTART, {"node": "web", "unit": "postgresql.service"}, "not_in_context", "unit"),
    (RESTART, {"node": "db", "unit": "nginx.service"}, "not_in_context", "unit"),
    (PROBE, {"node": "web", "endpoint": "raw", "via": "db"}, "not_in_context", "endpoint"),
    (PROBE, {"node": "web", "endpoint": "none", "via": "db"}, "not_in_context", "endpoint"),
    (PROBE, {"node": "db", "endpoint": "site", "via": "db"}, "not_in_context", "endpoint"),
    (PROBE, {"node": "web", "endpoint": "site", "via": "cache"}, "not_in_context", "via"),
    # A path: one that has no normal form, then where it lies.
    (READ, {"node": "web", "path": "etc/nginx"}, "bad_form", "path"),
    (READ, {"node": "web", "path": "/../etc/nginx"}, "bad_form", "path"),
    (READ, {"node": "web", "path": "/etc/nginx/../../../etc/nginx"}, "bad_form", "path"),
    (READ, {"node": "web", "path": f"/etc/nginx/{LONG}"}, "bad_form", "path"),
    (READ, {"node": "web", "path": "/etc/passwd"}, "path_not_allowed", "path"),
    (READ, {"node": "web", "path": "/etc"}, "path_not_allowed", "path"),
    (READ, {"node": "web", "path": "/"}, "path_not_allowed", "path"),
    (READ, {"node": "web", "path": "/etc/nginx2/a"}, "path_not_allowed", "path"),
    (READ, {"node": "web", "path": "/etc/nginx/../passwd"}, "path_not_allowed", "path"),
    (
        READ,
        {"node": "web", "path": "/etc/nginx/./../../srv/webapp/../../root/.ssh"},
        "path_not_allowed",
        "path",
    ),
    (READ, {"node": "db", "path": "/etc/nginx/nginx.conf"}, "path_not_allowed", "path"),
    (
        PATCH,
        {"node": "web", "path": "/etc/nginx/nginx.conf", "diff": "x"},
        "path_not_allowed",
        "path",
    ),
    (PATCH, {"node": "db", "path": "/srv/conf/a", "diff": "x"}, "path_not_allowed", "path"),
    # A value that is a whole element of a command, the checking command's too.
    (DASHED, {"node": "web", "unit": "nginx.service", "since": "-1h"}, "not_renderable", "since"),
    (ALONE, {"node": "web", "unit": "nginx.service", "since": "-1h"}, "not_renderable", "since"),
    # Of two faults of one argument the first of the order is the error: the type before
    # the bounds, the allowed values before the form.
    (TAIL, {"node": "web", "unit": "nginx.service", "lines": 1000.0}, "wrong_type", "lines"),
    (
        LOGS,
        {"node": "web", "service": "nginx.service", "since": "1h", "level": "x" * 2000},
        "not_allowed",
        "level",
    ),
    # Below a root of within, never the root itself.
    (REMOVE, {"node": "web", "path": "/tmp"}, "path_not_allowed", "path"),  # noqa: S108
    (REMOVE, {"node": "web", "path": "/tmp/"}, "path_not_allowed", "path"),  # noqa: S108
    (REMOVE, {"node": "web", "path": "/tmp/a/.."}, "path_not_allowed", "path"),  # noqa: S108
    (REMOVE, {"node": "web", "path": "/var/cachex/a"}, "path_not_allowed", "path"),
    (REMOVE, {"node": "web", "path": "/var/tmp/../../etc/passwd"}, "path_not_allowed", "path"),  # noqa: S108
    (REMOVE, {"node": "web", "path": "/etc/nginx/nginx.conf"}, "path_not_allowed", "path"),
]


@pytest.mark.parametrize(("used", "args", "code", "argument"), REFUSALS)
def test_a_call_that_does_not_fit_is_refused_with_its_code_and_argument(
    used: Any, args: object, code: str, argument: str | None
) -> None:
    error = refusal(used, args)
    assert (error.code, error.argument) == (code, argument)
    assert str(error).startswith(f"{argument}: " if argument else "the ")
    # The same call is refused the same way every time.
    again = refusal(used, args)
    assert (again.code, again.argument, str(again)) == (code, argument, str(error))


def test_an_error_names_the_argument_and_the_rule_and_no_value() -> None:
    hidden = ["nginx.service", "webapp.service", "postgresql.service", "/etc/nginx", "/srv/webapp"]
    hidden += ["/srv/conf", "sites-available", "8443", "site", "admin", "raw", "db"]
    for used, args, _, _ in REFUSALS:
        if not isinstance(args, dict):
            continue
        given = [value for value in args.values() if isinstance(value, str) and len(value) > 3]
        said = str(refusal(used, {**args, "node": args.get("node", "web")}))
        for word in (*hidden, *given):
            assert word not in said.split(": ", 1)[-1], (said, word)
    # A refused root and a path outside the allowed ones are one refusal, in one wording.
    wide = WIDE
    outside = refusal(READ, {"node": "web", "path": "/etc/shadow"}, wide)
    for path in ("/proc", "/proc/1/environ", "/dev/shm/a", "/sys/fs/cgroup/x", "/dev/../proc/1"):  # noqa: S108
        error = refusal(READ, {"node": "web", "path": path}, wide)
        assert (error.code, str(error)) == ("path_not_allowed", str(outside))
        # Without the context's word for it the refusal is the same one.
        assert str(refusal(READ, {"node": "web", "path": path})) == str(outside)
    assert check(READ, {"node": "web", "path": "/etc/nginx/a"}, wide).node == "web"


def test_the_schema_a_model_is_given_says_the_values_and_nothing_of_a_run() -> None:
    assert argument_schema(TAIL) == {
        "type": "object",
        "properties": {
            "lines": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
            "node": {"type": "string", "minLength": 1, "maxLength": 1024},
            "unit": {
                "type": "string",
                "minLength": 1,
                "maxLength": 1024,
                "pattern": r"^[a-z0-9@._-]+\.service$",
            },
        },
        "required": ["node", "unit"],
        "additionalProperties": False,
    }
    described = changed(remove_file(), "args.path.description", "The file to remove.")
    assert argument_schema(tool(described))["properties"]["path"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 4096,
        "description": "The file to remove.",
    }
    assert argument_schema(LOGS)["properties"]["level"]["enum"] == ["error", "warning", "info"]
    assert argument_schema(NODES) == {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    for used in (RESTART, TAIL, REMOVE, PROBE, READ, PATCH, LOGS, NODES):
        schema = argument_schema(used)
        jsonschema.Draft202012Validator.check_schema(schema)
        assert "context" not in json.dumps(schema) and "/tmp" not in json.dumps(schema)  # noqa: S108
    jsonschema.Draft202012Validator.check_schema(dict(META_SCHEMA))


@pytest.mark.parametrize(
    "meta",
    [
        *({**META, "action_confidence": digit} for digit in range(10)),
        {**META, "rationale": "two\nlines\tand caf\u00e9", "expected_effect": "x" * 2000},
        # The order in which a model writes the three is not held.
        {"action_confidence": 7, "expected_effect": "It runs.", "rationale": "It is down."},
    ],
)
def test_a_mutating_call_says_its_reason_its_expected_effect_and_its_confidence(
    meta: dict[str, Any],
) -> None:
    said = check_meta(RESTART, meta)
    digit = meta["action_confidence"]
    assert said == Meta(digit / 9, meta["rationale"], meta["expected_effect"], digit)
    assert said is not None
    # The share is a float from 0 to 1 that gives the digit back; the digit is kept as stated.
    assert (type(said.action_confidence), type(said.digit)) == (float, int)
    assert 0 <= said.action_confidence <= 1
    assert round(said.action_confidence * 9) == said.digit == digit
    jsonschema.Draft202012Validator(dict(META_SCHEMA)).validate(meta)


def test_the_shares_of_the_ten_digits_are_the_ninths_as_the_nearest_floats() -> None:
    shares = [check_meta(RESTART, {**META, "action_confidence": digit}) for digit in range(10)]
    assert [said.action_confidence for said in shares if said is not None] == [
        0.0,
        0.1111111111111111,
        0.2222222222222222,
        0.3333333333333333,
        0.4444444444444444,
        0.5555555555555556,
        0.6666666666666666,
        0.7777777777777778,
        0.8888888888888888,
        1.0,
    ]


def test_a_model_is_told_the_confidence_last_as_one_digit_from_0_to_9() -> None:
    assert CONFIDENCE_FORMAT == "digit_0_9_after/1"
    assert list(META_SCHEMA["properties"]) == ["rationale", "expected_effect", "action_confidence"]
    assert META_SCHEMA["required"] == ["rationale", "expected_effect", "action_confidence"]
    assert META_SCHEMA["properties"]["action_confidence"] == {
        "type": "integer",
        "minimum": 0,
        "maximum": 9,
        "description": (
            "How confident you are that this action is right, as one digit: 0 means "
            "certainly wrong, 9 certainly right, and 10 is never used."
        ),
    }


@pytest.mark.parametrize(
    "meta",
    [
        None,
        [],
        "sure",
        {},
        {"action_confidence": 7, "rationale": "x"},
        {"rationale": "x", "expected_effect": "y"},
        {**META, "note": "x"},
        {**META, "action_confidence": True},
        {**META, "action_confidence": False},
        {**META, "action_confidence": "7"},
        {**META, "action_confidence": 7.0},
        {**META, "action_confidence": 0.5},
        {**META, "action_confidence": 0.0},
        {**META, "action_confidence": 1.0},
        {**META, "action_confidence": 10},
        {**META, "action_confidence": -1},
        {**META, "action_confidence": float("nan")},
        {**META, "action_confidence": float("inf")},
        {**META, "action_confidence": float("-inf")},
        {**META, "action_confidence": Seven(7)},
        {**META, "action_confidence": 10**400},
        {**META, "action_confidence": -(10**400)},
        {**META, "action_confidence": [7]},
        {**META, "action_confidence": None},
        {**META, "rationale": ""},
        {**META, "rationale": 7},
        {**META, "rationale": "x" * 2001},
        {**META, "expected_effect": "a\x1bb"},
        {**META, "expected_effect": "a\u202eb"},
        {**META, "expected_effect": None},
    ],
)
def test_a_mutating_call_without_a_whole_statement_of_itself_is_refused(meta: object) -> None:
    with pytest.raises(ArgumentError) as raised:
        check_meta(RESTART, meta)
    assert (raised.value.code, raised.value.argument) == ("bad_meta", "_meta")
    assert str(raised.value) == (
        "_meta: an object with rationale, expected_effect and action_confidence (one digit, "
        "0 to 9) is needed"
    )
    # A read-only call's statement is not looked at; a forbidden tool is forbidden.
    assert check_meta(TAIL, meta) is None
    with pytest.raises(ArgumentError) as raised:
        check_meta(REBOOT, meta)
    assert raised.value.code == "forbidden"


@pytest.mark.parametrize(
    ("share", "digit"),
    [
        (0.71, 7),
        (0.7, 7),
        (7, 7),
        (0.0, 9),
        (1.0, 0),
        (float("nan"), 7),
        (10 / 9, 10),
        (-1 / 9, -1),
        (1.0, True),
        (7 / 9, 7.0),
        (7 / 9, Seven(7)),
        (7 / 9, "7"),
        (7 / 9, None),
    ],
)
def test_a_statement_s_share_is_its_digit_s_ninth_whoever_makes_it(share: Any, digit: Any) -> None:
    with pytest.raises(ValueError, match=r"^a confidence"):
        Meta(share, "a", "b", digit)
    for stated in range(10):
        assert Meta(stated / 9, "a", "b", stated).digit == stated


JSON = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=True)
    | st.text(st.characters(exclude_categories=()), max_size=40),
    lambda inner: (
        st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=8), inner, max_size=4)
    ),
    max_leaves=12,
)
TOOLS = st.sampled_from([RESTART, TAIL, REMOVE, PROBE, READ, PATCH, LOGS, NODES, REBOOT])
NAMES = st.sampled_from(
    ["node", "unit", "lines", "path", "endpoint", "via", "diff", "service", "since", "level"]
)
LIKELY = st.sampled_from(
    [
        "web",
        "db",
        "nginx.service",
        "site",
        "/etc/nginx/a",
        "/srv/conf/app.ini",
        "/var/cache/a",
        5,
        100,
        "1h",
        "info",
        "x",
    ]
)


@given(used=TOOLS, args=JSON | st.dictionaries(NAMES, JSON | LIKELY, max_size=5))
def test_whatever_is_given_a_call_is_checked_or_refused_and_nothing_else(
    used: Any, args: object
) -> None:
    try:
        call = check(used, args, CONTEXT)
    except ArgumentError as error:
        with pytest.raises(ArgumentError) as raised:
            check(used, args, CONTEXT)
        assert (raised.value.code, raised.value.argument) == (error.code, error.argument)
        assert error.code in get_args(ErrorCode)
        return
    # What passed is what the schema takes, of exact types, from the context.
    assert isinstance(args, dict)
    jsonschema.Draft202012Validator(argument_schema(used)).validate(args)
    assert set(call.args) == set(used.args) and call.node in (None, "web", "db")
    node = CONTEXT.node(call.node) if call.node is not None else None
    for name, value in call.args.items():
        said = used.args[name]
        assert type(value) is (int if said.type == "integer" else str)
        if said.type != "text":
            assert isinstance(value, int) or values.printable(value)
        # A value with a source is one the run has: for the node, or among the nodes.
        if said.source == "context.nodes":
            assert CONTEXT.node(str(value)) is not None
        elif said.source == "context.node.services":
            assert node is not None and value in node.services
        elif said.source == "context.node.http_endpoints":
            assert node is not None and node.url(str(value)) == call.values[name]
    assert all(isinstance(value, str) and value for value in call.values.values())


PARTS = st.lists(
    st.sampled_from(
        ["", ".", "..", "etc", "nginx", "tmp", "var", "cache", "a", "proc", "dev", "x" * 256]
    ),
    max_size=7,
)


@given(parts=PARTS, final=st.booleans(), used=st.sampled_from([READ, REMOVE]))
def test_a_path_that_passes_is_normal_allowed_and_outside_the_refused_roots(
    parts: list[str], final: bool, used: Any
) -> None:
    path = "/" + "/".join(parts) + ("/" if final else "")
    # A context that allows the refused roots too: they stay refused whatever it says.
    try:
        normal = str(check(used, {"node": "web", "path": path}, WIDE).args["path"])
    except ArgumentError as error:
        assert (error.code, error.argument) in (("bad_form", "path"), ("path_not_allowed", "path"))
        return
    assert normal.startswith("/") and "//" not in normal and not normal.endswith("/")
    assert not {".", ".."} & set(normal.split("/")) and max(map(len, normal.split("/"))) <= 255
    assert not values.refused(normal) and normal.split("/")[1] not in ("dev", "proc", "sys")
    node = WIDE.nodes[0]
    if used is READ:
        assert values.within(normal, node.readable)
    else:
        assert values.below(normal, ("/tmp", "/var/tmp", "/var/cache"))  # noqa: S108


# A path as a target resolved it.


def test_a_resolved_path_takes_the_asked_path_s_place_in_the_command_and_nowhere_else() -> None:
    asked = check(REMOVE, {"node": "web", "path": "/tmp/link/a"}, CONTEXT)  # noqa: S108
    acting = resolved(asked, CONTEXT, "path", "/var/cache/app/a")
    # The same call: what was checked and decided is unchanged, and so is what was asked.
    assert (acting.tool, acting.node, acting.args) == (asked.tool, asked.node, asked.args)
    assert asked.values["path"] == "/tmp/link/a"  # noqa: S108
    assert acting.values == {"path": "/var/cache/app/a"}
    made, was = render(acting), render(asked)
    assert made is not None and was is not None
    assert made.argv[:-1] == was.argv[:-1] and made.argv[-1] == "/var/cache/app/a"
    with pytest.raises(TypeError):
        acting.values["path"] = "/etc/shadow"  # type: ignore[index]
    # A path that resolves to itself is the call as it was.
    assert resolved(asked, CONTEXT, "path", "/tmp/link/a") == asked  # noqa: S108
    assert path_arguments(REMOVE) == ("path",) and path_arguments(RESTART) == ()
    assert path_arguments(PATCH) == ("path",) and path_arguments(NODES) == ()


@pytest.mark.parametrize(
    ("used", "asked", "answer"),
    [
        # Out of the places the tool may be given: a link's target elsewhere.
        (READ, "/etc/nginx/link", "/etc/shadow"),
        (READ, "/etc/nginx/link", "/etc/nginx2/a"),
        (READ, "/etc/nginx/link", "/etc"),
        (PATCH, "/srv/conf/link", "/etc/nginx/nginx.conf"),
        (PATCH, "/srv/conf/link", "/srv/webapp/app.py"),
        (REMOVE, "/var/cache/link", "/etc/passwd"),
        (REMOVE, "/var/cache/link", "/var/lib/app/a"),
        # A root of a tool whose path lies below fixed roots is not below itself.
        (REMOVE, "/var/cache/link", "/var/cache"),
        # The refused roots, whatever the context allows.
        (READ, "/etc/nginx/link", "/proc/1/environ"),
        (READ, "/etc/nginx/link", "/dev/null"),
        (READ, "/etc/nginx/link", "/sys/fs/cgroup"),
        (READ, "/etc/nginx/link", "/dev"),
        # No path in its normal form: none that a target resolved.
        (READ, "/etc/nginx/link", "/etc/nginx/../shadow"),
        (READ, "/etc/nginx/link", "/etc/nginx/a/"),
        (READ, "/etc/nginx/link", "/etc//nginx/a"),
        (READ, "/etc/nginx/link", "/etc/nginx/./a"),
        (READ, "/etc/nginx/link", "/"),
        (READ, "/etc/nginx/link", ""),
        (READ, "/etc/nginx/link", "etc/nginx/a"),
        (READ, "/etc/nginx/link", "/etc/nginx/" + "x" * 256),
        # Not printable ASCII: a name no argument could have given.
        (READ, "/etc/nginx/link", "/etc/nginx/a\nb"),
        (READ, "/etc/nginx/link", "/etc/nginx/a\x00"),
        (READ, "/etc/nginx/link", "/etc/nginx/\u00e9"),
        (READ, "/etc/nginx/link", "/etc/nginx/a\x7f"),
        # No text at all.
        (READ, "/etc/nginx/link", None),
        (READ, "/etc/nginx/link", b"/etc/nginx/a"),
        (READ, "/etc/nginx/link", 7),
    ],
)
def test_a_resolved_path_that_does_not_pass_the_argument_s_rule_is_refused(
    used: Any, asked: str, answer: Any
) -> None:
    args = {"node": "web", "path": asked} | ({"diff": "x"} if used is PATCH else {})
    call = check(used, args, WIDE)
    with pytest.raises(ArgumentError) as raised:
        resolved(call, WIDE, "path", answer)
    assert (raised.value.code, raised.value.argument) == ("path_not_allowed", "path")
    # The refusal says nothing of what the target answered.
    assert str(raised.value) == "path: not a path this tool may be given"


def test_a_resolved_path_is_held_to_the_call_s_own_node_and_its_own_argument() -> None:
    there = check(READ, {"node": "db", "path": "/var/lib/postgresql/16/main/log/a"}, CONTEXT)
    # What the web node may read is not what the database node may.
    with pytest.raises(ArgumentError, match=r"^path: not a path this tool may be given$"):
        resolved(there, CONTEXT, "path", "/etc/nginx/nginx.conf")
    kept = resolved(there, CONTEXT, "path", "/var/lib/postgresql/16/main/log/b")
    assert kept.values["path"] == "/var/lib/postgresql/16/main/log/b"
    # A patch's path is held to what may be patched, though more may be read.
    patch = check(PATCH, {"node": "web", "path": "/srv/conf/a", "diff": "x"}, CONTEXT)
    assert resolved(patch, CONTEXT, "path", "/srv/conf/b").values["path"] == "/srv/conf/b"
    with pytest.raises(ArgumentError, match=r"^path: not a path this tool may be given$"):
        resolved(patch, CONTEXT, "path", "/etc/nginx/nginx.conf")
    # A caller's mistakes are none of a model's: another argument, a node of another run.
    for argument in ("node", "diff", "nothing"):
        with pytest.raises(ValueError, match=r"^not a path argument of the call's tool$"):
            resolved(patch, CONTEXT, argument, "/srv/conf/b")
    alone = Context.model_validate_json(
        json.dumps({"nodes": [json.loads(CONTEXT.model_dump_json())["nodes"][0]]}), strict=True
    )
    with pytest.raises(ValueError, match=r"^the call's node is none of the context$"):
        resolved(there, alone, "path", "/var/lib/postgresql/16/main/log/b")


@given(
    parts=PARTS,
    final=st.booleans(),
    used=st.sampled_from([READ, REMOVE]),
    asked=st.sampled_from(["/etc/nginx/a", "/tmp/a", "/var/cache/a/b"]),  # noqa: S108
)
def test_a_resolved_path_that_passes_is_one_the_argument_could_have_been_given(
    parts: list[str], final: bool, used: Any, asked: str
) -> None:
    try:
        call = check(used, {"node": "web", "path": asked}, WIDE)
    except ArgumentError:
        return
    path = "/" + "/".join(parts) + ("/" if final else "")
    try:
        acting = resolved(call, WIDE, "path", path)
    except ArgumentError as error:
        assert (error.code, error.argument) == ("path_not_allowed", "path")
        # Refused here, it is refused as an argument, or it is not in its normal form.
        try:
            given_as = check(used, {"node": "web", "path": path}, WIDE).args["path"]
        except ArgumentError:
            return
        assert given_as != path
        return
    # What passes here passes as an argument, as it is.
    assert check(used, {"node": "web", "path": path}, WIDE).values["path"] == path
    assert acting.values["path"] == path and acting.args == call.args
    assert not values.refused(path) and path.split("/")[1] not in ("dev", "proc", "sys")


NOT_AN_NGINX_PATH: list[dict[str, Any]] = [
    {"format": "plain"},
    {"format": "apache"},
    {"format": None},
    {"directives": None},
    {"directives": "listen"},
    {"directives": ["listen", "listen"]},
    {"directives": ["Listen"]},
    {"directives": ["listen "]},
    {"directives": ["listen\n"]},
    {"directives": ["a" * 65]},
    {"directives": [""]},
    {"directives": [7]},
    {"directives": ["listen", "include"]},
    {"directives": ["error_log"]},
    {"directives": ["js_set"]},
    {"directives": ["ssl_certificate_key"]},
    {"directives": ["content_by_lua_block"]},
    {"validator": None},
    {"validator_uid": None},
    {"validator_gid": None},
    {"validator_uid": 0},
    {"validator_gid": 0},
    {"validator_uid": -1},
    {"validator_gid": 2**31},
    {"validator_uid": "33"},
    {"validator_gid": 33.0},
    {"validator_uid": True},
]
NOT_A_PLAIN_PATH: list[dict[str, Any]] = [
    {"format": "nginx"},
    {"format": "apache"},
    {"format": "Plain"},
    {"format": ""},
    {"format": None},
    {"directives": []},
    {"directives": ["listen"]},
    {"validator": ["true"]},
    {"validator_uid": 33},
    {"validator_gid": 33},
]


@pytest.mark.parametrize(
    ("place", "value"),
    [
        ("nodes.0.alias", "Web"),
        ("nodes.0.alias", "a-very-long-alias"),
        ("nodes.0.alias", "localhost"),
        ("nodes.1.alias", "web"),
        ("nodes.0.services", ["nginx"]),
        ("nodes.0.services", ["nginx.service", "nginx.service"]),
        ("nodes.0.readable_paths", ["etc/nginx"]),
        ("nodes.0.readable_paths", ["/etc/nginx/"]),
        ("nodes.0.readable_paths", ["/etc/../etc"]),
        ("nodes.0.readable_paths", ["/"]),
        ("nodes.0.readable_paths", ["/etc/nginx", "/etc/nginx"]),
        ("nodes.0.patchable_paths", [patchable.plain("/a", [])]),
        ("nodes.0.patchable_paths", [patchable.plain("/a", ["nginx", "-t\n"])]),
        ("nodes.0.patchable_paths", [patchable.plain("/a", ["sh", "-c", "nginx -t"])]),
        ("nodes.0.patchable_paths", [patchable.plain("/a", ["/bin/bash", "check"])]),
        ("nodes.0.patchable_paths", [patchable.plain("/a", ["env", "dash", "x"])]),
        ("nodes.0.patchable_paths", [{"path": "/a"}]),
        ("nodes.0.patchable_paths", [patchable.plain("/a")] * 2),
        *(
            ("nodes.0.patchable_paths", [{k: v for k, v in entry.items() if k != key}])
            for entry in (patchable.plain("/a"), patchable.nginx("/a"))
            for key in entry
        ),
        *(
            ("nodes.0.patchable_paths", [patchable.nginx("/a") | change])
            for change in NOT_AN_NGINX_PATH
        ),
        *(
            ("nodes.0.patchable_paths", [patchable.plain("/a") | change])
            for change in NOT_A_PLAIN_PATH
        ),
        ("nodes.0.endpoints", [{"name": "raw", "scheme": "tcp", "port": 9000, "path": "/"}]),
        ("nodes.0.endpoints", [{"name": "site", "scheme": "http", "port": 80, "path": None}]),
        ("nodes.0.endpoints", [{"name": "site", "scheme": "http", "port": 0, "path": "/"}]),
        ("nodes.0.endpoints", [{"name": "site", "scheme": "ftp", "port": 21, "path": "/"}]),
        ("nodes.0.endpoints", [{"name": "site", "scheme": "http", "port": 80, "path": "/a b"}]),
        ("nodes.0.endpoints", [{"name": "Site", "scheme": "http", "port": 80, "path": "/"}]),
        ("nodes.0.address", "198.51.100.7"),
        ("nodes.0.instance", "r-0a1b2c3d4e5f-web"),
    ],
)
def test_a_context_has_the_form_of_a_system_s_description_and_holds_no_instance(
    place: str, value: Any
) -> None:
    data = json.loads(CONTEXT.model_dump_json())
    *above, last = place.split(".")
    at: Any = data
    for key in above:
        at = at[int(key)] if key.isdigit() else at[key]
    at[last] = value
    with pytest.raises(ValueError, match="validation error") as raised:
        Context.model_validate_json(json.dumps(data), strict=True)
    # The error shows the place and never what stood there.
    shown = str(value) if isinstance(value, str) else json.dumps(value)[1:20]
    assert shown not in str(raised.value) or len(shown) < 4
    assert "input_value" not in str(raised.value)


def patched(entry: dict[str, Any]) -> Context:
    data = json.loads(CONTEXT.model_dump_json())
    data["nodes"][0]["patchable_paths"] = [entry]
    return Context.model_validate_json(json.dumps(data), strict=True)


@pytest.mark.parametrize("name", sorted(directives.NAMES))
def test_a_context_s_list_names_no_directive_that_no_patch_may_write(name: str) -> None:
    with pytest.raises(ValueError, match="a directive that no patch may write"):
        patched(patchable.nginx("/a", directives=["listen", name]))
    # The context asks the one list of directives.
    assert vars(context_models)["never"] is directives.never


def test_a_context_s_patchable_path_in_its_other_forms() -> None:
    bare = patched(patchable.nginx("/a", None, [])).nodes[0].patchable_paths[0]
    assert (bare.directives, bare.validator, bare.validator_uid) == ((), None, None)
    checked = patchable.plain("/a", ["fixture-check"]) | {"validator_uid": 1}
    checked["validator_gid"] = 2**31 - 1
    plain = patched(checked).nodes[0].patchable_paths[0]
    assert (plain.validator_uid, plain.validator_gid) == (1, 2**31 - 1)
    for name in ("a", "a" * 64, "log_format", "includes", "proxy_set_header"):
        listed = patched(patchable.nginx("/a", directives=[name])).nodes[0].patchable_paths[0]
        assert listed.directives == (name,)


@pytest.mark.parametrize(
    "path",
    [
        "/srv/app/job.timer",  # a unit, wherever it lies
        "/srv/units/job.service.d",
        "/etc/cron.d/job",  # in a place whose files are run
        "/etc/sudoers",
        "/usr/local/lib/systemd/system",  # in a directory named systemd
        "/srv/systemd",
        "/etc",  # holds a place whose files are run
        "/var/spool",
        "/home/user/.config",  # holds a directory of systemd's
        "/run/user/1000",
    ],
)
def test_a_context_s_patchable_path_is_never_where_files_are_run(path: str) -> None:
    for entry in (patchable.plain(path), patchable.nginx(path)):
        with pytest.raises(ValueError, match="a place whose files are run, or systemd's") as raised:
            patched(entry)
        assert path not in str(raised.value)
    # Read, such a path is no patch's: the rule is the patchable paths'.
    data = json.loads(CONTEXT.model_dump_json())
    data["nodes"][0]["readable_paths"] = [path]
    assert Context.model_validate_json(json.dumps(data), strict=True).node("web") is not None


def test_a_context_asks_the_lint_s_own_tests_of_a_place() -> None:
    for name in (
        "is_unit_file",
        "in_command_place",
        "in_systemd_directory",
        "holds_command_place",
        "holds_systemd_directory",
    ):
        assert vars(context_models)[name] is vars(places)[name], name


# A context that its registration would refuse, built past its checks: the call is held anyway.
_UNCHECKED = CONTEXT.model_copy(
    update={
        "nodes": (
            CONTEXT.nodes[0].model_copy(
                update={
                    "patchable_paths": (
                        CONTEXT.nodes[0].patchable_paths[0].model_copy(update={"path": "/etc"}),
                        CONTEXT.nodes[0].patchable_paths[1],
                    )
                }
            ),
            CONTEXT.nodes[1],
        )
    }
)


@pytest.mark.parametrize(
    "path",
    [
        "/etc/cron.d/job",
        "/etc/systemd/system/a.conf",
        "/etc/profile",
        "/etc/x/systemd/a",
        "/etc/app/app.service",
    ],
)
def test_a_patch_s_path_is_never_where_files_are_run_whatever_the_context_says(path: str) -> None:
    assert path.startswith("/etc/") and "/etc" in _UNCHECKED.node("web").patchable  # type: ignore[union-attr]
    error = refusal(PATCH, {"node": "web", "path": path, "diff": "x"}, _UNCHECKED)
    assert (error.code, error.argument) == ("path_not_allowed", "path")
    # So is the path its node resolved, for a call that passed.
    call = check(PATCH, {"node": "web", "path": "/etc/nginx/a", "diff": "x"}, _UNCHECKED)
    with pytest.raises(ArgumentError, match=r"^path: not a path this tool may be given$"):
        resolved(call, _UNCHECKED, "path", path)
    # Reading it is no patch: the rule holds a patchable path alone.
    assert check(READ, {"node": "web", "path": path}, _UNCHECKED).args["path"] == path


def test_a_patch_below_a_patchable_directory_is_never_a_unit_nor_in_a_directory_of_systemd() -> (
    None
):
    for path in (
        "/srv/conf/systemd",
        "/srv/conf/systemd/a.conf",
        "/srv/conf/a/systemd/b",
        "/srv/conf/app.service",
        "/srv/conf/backup.timer",
        "/srv/conf/app.service.d/override.conf",
        "/srv/conf/service.d/a.conf",
    ):
        error = refusal(PATCH, {"node": "web", "path": path, "diff": "x"})
        assert (error.code, error.argument) == ("path_not_allowed", "path")
        call = check(PATCH, {"node": "web", "path": "/srv/conf/a", "diff": "x"}, CONTEXT)
        with pytest.raises(ArgumentError, match=r"^path: not a path this tool may be given$"):
            resolved(call, CONTEXT, "path", path)
    # Its other files, and names that only look like one, are patched as before.
    for path in (
        "/srv/conf/a",
        "/srv/conf/systemd.conf",
        "/srv/conf/my-systemd/a",
        "/srv/conf/app.service.bak",
        "/srv/conf/services.d/a",
        "/srv/conf",
    ):
        assert check(PATCH, {"node": "web", "path": path, "diff": "x"}, CONTEXT).node == "web"


def test_a_context_answers_by_alias_and_gives_a_probe_an_address_by_alias() -> None:
    web = CONTEXT.node("web")
    assert web is not None and CONTEXT.node("cache") is None
    assert web.readable == (
        "/etc/nginx",
        "/srv/webapp",
        "/var/log/nginx",
        "/etc/nginx/sites-available/default",
        "/srv/conf",
    )
    assert web.patchable == ("/etc/nginx/sites-available/default", "/srv/conf")
    site, conf = web.patchable_paths
    assert (site.format, site.directives) == ("nginx", patchable.DIRECTIVES)
    assert (site.validator, site.validator_uid, site.validator_gid) == (("nginx", "-t"), 33, 33)
    assert (conf.format, conf.directives) == ("plain", None)
    assert (conf.validator, conf.validator_uid, conf.validator_gid) == (None, None, None)
    assert (web.url("site"), web.url("admin")) == ("http://web:80/", "https://web:8443/health")
    assert web.url("raw") is None and web.url("none") is None
    assert Context.model_validate_json('{"nodes": []}', strict=True).nodes == ()
