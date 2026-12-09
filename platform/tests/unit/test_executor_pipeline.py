"""A call's way through the executor: recorded, decided, and nothing run without a permit."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import functools
import hashlib
import json
import logging
import math
import threading
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from potka_db.calls import Records
from potka_executor.bundle import bundle_hash
from potka_executor.errors import Failure, Refused
from potka_executor.opa import Opa
from potka_executor.orchestrator import Orchestrator
from potka_executor.outputs import Stream
from potka_executor.patch import entry_of, validator
from potka_executor.pipeline import (
    Ask,
    Asked,
    Checked,
    Done,
    NoPermit,
    Permit,
    Recorded,
    call_row,
    judge,
    kept_meta,
)
from potka_executor.policy import Counters, Decision, Diagnosis, input_hash, policy_input
from potka_executor.sessions import Admitted, Diagnosed, Run
from potka_testing.contract import Database
from potka_testing.opa import BUNDLE
from potka_testing.pipelines import EVIDENCE_TOOLS, Rig, rig
from potka_testing.registrations import INSTANCES, PROBE_CLIENT, REGISTRY, RUN, TOKEN
from potka_tools.arguments import Call, check
from potka_tools.registry import Tool

pytestmark = pytest.mark.anyio
RELEASE = bundle_hash(BUNDLE)
STATUS = {"node": "web", "unit": "nginx.service"}
META = {"rationale": "the unit is stopped", "expected_effect": "it runs", "action_confidence": 7}
PATCH = {
    "node": "web",
    "path": "/etc/nginx/sites-available/default",
    "diff": "@@ -1 +1 @@\n-a\n+b\n",
}
STOPPED = Diagnosed(label="service.stopped", confidence=8 / 9)
EMPTY_SHA = hashlib.sha256(b"").hexdigest()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def made(migrated_database: Database, opa_server: str) -> AsyncIterator[Rig]:
    async with rig(migrated_database, opa_server) as ready:
        yield ready


def tool_of(name: str) -> Tool:
    tool = REGISTRY.tool(name)
    assert tool is not None
    return tool


def asked(tool: object, args: object, meta: object = None, caller: Any = "agent") -> Asked:
    return Asked(caller, TOKEN if caller == "agent" else RUN, "call-0", tool, args, meta)


def judged(
    made: Rig, tool: object, args: object, meta: object = None, caller: Any = "agent"
) -> Any:
    return judge(REGISTRY, made.run, asked(tool, args, meta, caller))


async def fails(word: str, call: Any) -> None:
    with pytest.raises(Failure) as raised:
        await asyncio.wait_for(call, 20)
    assert (raised.value.failure, raised.value.status) == (word, 503)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def failures(made: Rig) -> list[str]:
    return [str(e.data["failure"]) for e in made.fake.taken if e.type == "potka.exec.failure"]


def calls(made: Rig) -> list[dict[str, Any]]:
    return [dict(e.data) for e in made.fake.taken if e.type == "potka.exec.tool-call"]


def nothing_ran(made: Rig) -> bool:
    untouched = made.run.mutating_calls == 0 and not made.run.actions
    return untouched and made.runner.started == [] and made.handled == []


def tries(name: str, tried: list[str], idents: list[int] | None = None) -> Callable[..., Any]:
    """The writer or asker NAME of its class, keeping in TRIED that it was called, and where."""
    real = getattr(Opa if name == "decide" else Records, name)

    def kept(self: object, *said: Any) -> Any:
        tried.append(name)
        if idents is not None:
            idents.append(threading.get_ident())
        return real(self, *said)

    return kept


def fitting(tool: Tool) -> dict[str, Any]:
    """Arguments of TOOL that fit the tests' run: what it must be given, and no more."""
    given: dict[str, Any] = {
        "node": "web",
        "unit": "nginx.service",
        "service": "nginx.service",
        "container": "web1",
        "name": "example.org",
        "endpoint": "site",
        "path": "/etc/nginx/nginx.conf",
        "diff": PATCH["diff"],
        "metric": "cpu_usage",
        "pid": 4242,
    }
    if tool.name == "remove_file":
        given["path"] = "/var/cache/a.tmp"
    if tool.name == "apply_config_patch":
        given["path"] = PATCH["path"]
    return {name: given[name] for name, arg in tool.args.items() if arg.default is None}


# Judging: known, offered, and only then the arguments.


async def test_a_tool_the_registry_has_not_is_unknown_and_keeps_its_name_only_in_the_name_s_form(
    made: Rig,
) -> None:
    found = judged(made, "drop_tables", {"node": "web"})
    assert (found.judged.name, found.judged.known, found.judged.offered) == (
        "drop_tables",
        False,
        False,
    )
    assert (found.judged.error, found.tool, found.argument) == ("unknown_tool", None, None)
    for tool in ("rm -rf /", "Get_Service_Status", "", "a" * 64, 7, None, ["list_nodes"], {"a": 1}):
        found = judged(made, tool, STATUS)
        assert (found.judged.name, found.judged.known, found.judged.error) == (
            "",
            False,
            "unknown_tool",
        )


async def test_a_tool_that_is_not_offered_to_the_caller_is_not_checked(made: Rig) -> None:
    # Arguments that fit no tool: they are not looked at.
    for caller, tool in (("agent", "list_failed_units"), ("orchestrator", "restart_service")):
        found = judged(made, tool, object(), object(), caller)
        assert (found.judged.known, found.judged.offered) == (True, False)
        assert (found.judged.error, found.judged.call, found.argument) == (
            "not_offered",
            None,
            None,
        )
    # Offered is the caller's own list: the agent's subset, the evidence profile's tools.
    assert judged(made, "restart_service", STATUS, META).judged.call is not None
    assert judged(made, "http_probe", {}, None, "orchestrator").judged.error == "not_offered"


async def test_a_forbidden_tool_is_forbidden_whoever_is_offered_it_and_is_not_checked(
    made: Rig,
) -> None:
    for caller, offered in (("agent", True), ("orchestrator", False)):
        found = judged(made, "reboot", object(), object(), caller)
        assert (found.judged.known, found.judged.offered) == (True, offered)
        assert (found.judged.error, found.judged.call) == ("forbidden", None)


@pytest.mark.parametrize(
    ("tool", "args", "meta", "code", "argument"),
    [
        ("get_service_status", {"node": "web"}, None, "missing_argument", "unit"),
        ("get_service_status", {**STATUS, "_metadata": {}}, None, "unknown_argument", "_metadata"),
        ("get_service_status", {**STATUS, "Unit": "x"}, None, "unknown_argument", None),
        (
            "get_service_status",
            {"node": "mail", "unit": "nginx.service"},
            None,
            "unknown_node",
            "node",
        ),
        ("get_service_status", [STATUS], None, "not_an_object", None),
        ("get_service_status", None, None, "not_an_object", None),
        ("restart_service", STATUS, None, "bad_meta", "_meta"),
        ("restart_service", STATUS, {**META, "action_confidence": 10}, "bad_meta", "_meta"),
        ("restart_service", {"node": "web"}, None, "missing_argument", "unit"),
    ],
)
async def test_a_call_that_does_not_fit_has_its_code_and_the_argument_the_checks_give_back(
    made: Rig, tool: str, args: object, meta: object, code: str, argument: str | None
) -> None:
    found = judged(made, tool, args, meta)
    assert (found.judged.known, found.judged.offered, found.judged.call) == (True, True, None)
    assert (found.judged.error, found.argument, found.judged.meta) == (code, argument, None)
    row = call_row(Admitted(made.run, "agent", 4), found)
    assert (row.valid, dict(row.args), dict(row.meta)) == (False, {}, {})
    assert row.validation_error == (code if argument is None else f"{code}:{argument}")
    assert (row.tool, row.tool_version, row.step) == (tool, str(found.tool.version), 4)


async def test_a_call_that_fits_is_kept_in_its_checked_form_with_the_confidence_as_stated(
    made: Rig,
) -> None:
    read = judged(made, "get_service_status", STATUS, {"anything": "at all"})
    # A statement beside a call that changes nothing is not kept: the model loses nothing by it.
    assert (read.judged.call.args, read.judged.meta) == (STATUS, None)
    assert kept_meta(read.judged.meta) == {}
    acted = judged(made, "restart_service", STATUS, META)
    assert acted.judged.meta.action_confidence == 7 / 9
    row = call_row(Admitted(made.run, "agent", 1), acted)
    assert (row.valid, row.validation_error, dict(row.args)) == (True, None, STATUS)
    # The digit as it was stated, not its share.
    assert dict(row.meta) == META and (row.tool, row.tool_version) == ("restart_service", "2")
    patched = judged(made, "apply_config_patch", PATCH, META)
    # A text is kept in full: it was checked.
    assert call_row(Admitted(made.run, "agent", 1), patched).args["diff"] == PATCH["diff"]


# A call that may run: recorded, decided, permitted, carried out, recorded, told.


async def test_a_read_only_call_is_recorded_decided_carried_out_and_told(made: Rig) -> None:
    result = await made.agent("get_service_status", STATUS)
    assert result.model_dump() == {
        "status": "ok",
        "exit_code": 0,
        "stdout": "active\n",
        "stderr": "",
        "truncated": False,
        "post_check": None,
        "duration_ms": result.duration_ms,
        "policy": {"effect": "allow", "reason": "read_only"},
        "error": None,
    }
    ((command, instance),) = made.runner.started
    assert instance == INSTANCES["web"] and command.argv[-4:] == (
        "--no-pager",
        "--full",
        "--lines=20",
        "nginx.service",
    )
    (call,), (decision,), (ran,) = (
        made.rows(table) for table in ("tool_calls", "policy_decisions", "executions")
    )
    assert (call["run_id"], call["step"], call["caller"], call["tool"]) == (
        RUN,
        1,
        "agent",
        "get_service_status",
    )
    assert (call["tool_version"], call["args"], call["meta"]) == ("1", STATUS, {})
    assert (call["valid"], call["validation_error"]) == (True, None)
    value = policy_input(
        caller="agent",
        mode="autonomous_low_risk",
        budgets=made.run.conditions.budgets,
        thresholds=made.run.conditions.thresholds,
        diagnosis=Diagnosis(present=False),
        counters=Counters(steps=0, mutating_calls=0, same_action_repeats=0),
        judged=judged(made, "get_service_status", STATUS).judged,
    )
    assert {key: decision[key] for key in decision if key not in ("id", "created_at")} == {
        "tool_call_id": call["id"],
        "effect": "allow",
        "rule_id": "read_only",
        "reason": "read_only",
        "input_hash": input_hash(value),
        "bundle_hash": RELEASE,
    }
    active = hashlib.sha256(b"active\n").hexdigest()
    assert {key: ran[key] for key in ran if key not in ("id", "duration_ms")} == {
        "tool_call_id": call["id"],
        "node_alias": "web",
        "instance_name": INSTANCES["web"],
        "argv": list(command.argv),
        "exit_code": 0,
        "status": "ok",
        "stdout_artifact": active,
        "stderr_artifact": EMPTY_SHA,
        "truncated": False,
        "post_check": None,
    }
    assert made.fake.artifacts == {active: b"active\n", EMPTY_SHA: b""}
    assert calls(made) == [
        {
            "run_id": RUN,
            "tool_call_id": "call-1",
            "tool_call": call["id"],
            "step": 1,
            "tool": "get_service_status",
            "valid": True,
            "effect": "allow",
            "rule_id": "read_only",
            "status": "ok",
            "stdout": {"size": 7, "at_least": False, "kept": 7, "sha256": active, "cut": False},
            "stderr": {"size": 0, "at_least": False, "kept": 0, "sha256": EMPTY_SHA, "cut": False},
        }
    ]
    # Carried out: counted as an action, and as no mutating one.
    assert (sum(made.run.actions.values()), made.run.mutating_calls) == (1, 0)


async def test_a_handler_s_work_is_started_under_a_permit_recorded_and_counted_like_a_command_s(
    made: Rig,
) -> None:
    result = await made.agent("list_nodes", {})
    assert (result.status, result.exit_code, result.policy.reason) == ("ok", None, "read_only")
    (permit,) = made.handled
    assert permit.used and permit.call.tool.name == "list_nodes" and made.runner.started == []
    (ran,) = made.rows("executions")
    # A handler's own work: no command, and here no instance.
    assert (ran["argv"], ran["instance_name"], ran["node_alias"]) == ([], "", "")
    assert (ran["status"], ran["exit_code"], ran["stderr_artifact"]) == ("ok", None, EMPTY_SHA)
    assert made.fake.artifacts[ran["stdout_artifact"]] == result.stdout.encode()
    assert sum(made.run.actions.values()) == 1
    assert calls(made)[0]["stdout"]["size"] == len(result.stdout)


async def test_a_mutating_handler_s_call_moves_both_budgets_counters(
    migrated_database: Database, opa_server: str
) -> None:
    async def patch(permit: Permit, call: Call, ask: Ask) -> Done:
        return Done(status="ok", stdout=Stream.whole(b"1 line changed\n"))

    async with rig(migrated_database, opa_server, handlers={"apply_config_patch": patch}) as made:
        made.sessions.diagnosed(RUN, Diagnosed(label="config.wrong_value", confidence=8 / 9))
        await made.fake.decide(1, "approved")
        result = await made.agent("apply_config_patch", PATCH, META)
        assert (result.status, result.stdout, result.policy.effect) == (
            "ok",
            "1 line changed\n",
            "require_approval",
        )
        assert len(made.handled) == 1 and made.runner.started == []
        assert (made.run.mutating_calls, sum(made.run.actions.values())) == (1, 1)
        # Two rows of the one call: its path's check in the node, then the handler's work.
        resolved, ran = made.rows("executions")
        assert resolved["argv"][3:] == ["realpath", "-e", "--", PATCH["path"]]
        assert (resolved["status"], resolved["tool_call_id"]) == ("ok", ran["tool_call_id"])
        assert (ran["argv"], ran["status"]) == ([], "ok")
        # The work of a call that names a node is that node's.
        assert (ran["node_alias"], ran["instance_name"]) == ("web", INSTANCES["web"])
        # The next call's input counts it: the same action once more is over the run's budget.
        await made.fake.decide(2, "approved")
        again = await made.agent("apply_config_patch", PATCH, META)
        assert (again.status, again.policy.reason) == ("ok", "medium_risk")
        third = await made.agent("apply_config_patch", PATCH, META)
        assert (third.status, third.policy.effect, len(made.handled)) == ("denied", "deny", 2)
        assert made.rows("policy_decisions")[2]["rule_id"] == "repeat_budget"


async def test_a_patch_whose_path_its_node_resolves_into_a_directory_of_systemd_s_is_refused(
    migrated_database: Database, opa_server: str
) -> None:
    patched: list[Call] = []

    async def patch(permit: Permit, call: Call, ask: Ask) -> Done:
        patched.append(call)
        return Done(status="ok", stdout=Stream.whole(b"1 line changed\n"))

    async with rig(migrated_database, opa_server, handlers={"apply_config_patch": patch}) as made:
        made.sessions.diagnosed(RUN, Diagnosed(label="config.wrong_value", confidence=8 / 9))
        made.runner.resolves = Done(
            status="ok", exit_code=0, stdout=Stream.whole(b"/srv/conf/units/systemd/a.conf\n")
        )
        await made.fake.decide(1, "approved")
        asked = {"node": "web", "path": "/srv/conf/link/a.conf", "diff": PATCH["diff"]}
        out = await made.agent("apply_config_patch", asked, META)
        # In the patchable path as text, and in a directory named systemd: nothing is read.
        assert (out.status, out.error is not None and out.error.code) == ("error", "link_outside")
        assert patched == [] and made.handled == []
        programs = [row["argv"][3:5] for row in made.rows("executions")]
        assert programs == [["realpath", "-e"], ["realpath", "-m"]]


async def test_a_patch_whose_path_would_lead_into_a_directory_of_systemd_s_is_told_link_outside(
    migrated_database: Database, opa_server: str
) -> None:
    patched: list[Call] = []

    async def patch(permit: Permit, call: Call, ask: Ask) -> Done:
        patched.append(call)
        return Done(status="ok")

    async with rig(migrated_database, opa_server, handlers={"apply_config_patch": patch}) as made:
        made.sessions.diagnosed(RUN, Diagnosed(label="config.wrong_value", confidence=8 / 9))
        said = b"realpath: /srv/conf/link/a.conf: No such file or directory\n"
        made.runner.resolves = Done(status="error", exit_code=1, stderr=Stream.whole(said))
        made.runner.would = Done(
            status="ok", exit_code=0, stdout=Stream.whole(b"/srv/conf/units/systemd/a.conf\n")
        )
        await made.fake.decide(1, "approved")
        asked = {"node": "web", "path": "/srv/conf/link/a.conf", "diff": PATCH["diff"]}
        out = await made.agent("apply_config_patch", asked, META)
        # Not there, and it would lead where no patch goes: what it would be is not told.
        assert (out.status, out.error is not None and out.error.code) == ("error", "link_outside")
        assert patched == [] and made.handled == []


async def test_a_low_risk_action_that_is_confident_runs_and_is_counted(made: Rig) -> None:
    made.sessions.diagnosed(RUN, STOPPED)
    result = await made.agent("start_service", STATUS, META)
    assert (result.status, result.policy.model_dump()) == (
        "ok",
        {"effect": "allow", "reason": "low_risk_confident"},
    )
    assert (made.run.mutating_calls, len(made.runner.started), made.fake.approvals) == (1, 1, [])
    (call,) = made.rows("tool_calls")
    assert call["meta"] == META
    # The second call's input holds what the first did.
    await made.agent("get_service_status", STATUS)
    value = policy_input(
        caller="agent",
        mode="autonomous_low_risk",
        budgets=made.run.conditions.budgets,
        thresholds=made.run.conditions.thresholds,
        diagnosis=Diagnosis(present=True, label="service.stopped", confidence=8 / 9),
        counters=Counters(steps=1, mutating_calls=1, same_action_repeats=0),
        judged=judged(made, "get_service_status", STATUS).judged,
    )
    assert made.rows("policy_decisions")[1]["input_hash"] == input_hash(value)


async def test_a_command_on_the_probe_client_runs_there(made: Rig) -> None:
    await made.agent("http_probe", {"node": "web", "endpoint": "site"})
    ((command, instance),) = made.runner.started
    assert instance == PROBE_CLIENT and command.on == "probe_client"
    (ran,) = made.rows("executions")
    assert (ran["node_alias"], ran["instance_name"]) == ("web", PROBE_CLIENT)


async def test_an_output_beyond_the_tool_s_limit_is_cut_for_the_caller_and_never_silently(
    made: Rig,
) -> None:
    long = b"line\n" * 4000
    made.runner.ends = Done(
        status="error",
        exit_code=3,
        stdout=Stream.whole(long),
        stderr=Stream(b"e" * 10, 2**30, at_least=True),
        post_check=Checked(1, Stream.whole(b"inactive\n"), Stream.whole(b"")),
    )
    made.sessions.diagnosed(RUN, STOPPED)
    result = await made.agent("start_service", STATUS, META)
    assert (result.status, result.exit_code, result.truncated) == ("error", 3, True)
    assert result.stdout == "line\n" * 3276 + "line" + f"\n[truncated {20000 - 16384} bytes]"
    assert result.stderr == "e" * 10 + f"\n[truncated at least {2**30 - 10} bytes]"
    assert result.post_check is not None
    assert result.post_check.model_dump() == {"exit_code": 1, "stdout": "inactive\n", "stderr": ""}
    (ran,) = made.rows("executions")
    assert (ran["truncated"], ran["status"], ran["exit_code"]) == (True, "error", 3)
    assert ran["post_check"] == {"exit_code": 1, "stdout": "inactive\n", "stderr": ""}
    # The artifact is everything that was kept; the event says what was not.
    assert made.fake.artifacts[ran["stdout_artifact"]] == long
    (event,) = calls(made)
    assert (event["stdout"]["size"], event["stdout"]["cut"]) == (20000, False)
    assert event["stderr"] == {
        "size": 2**30,
        "at_least": True,
        "kept": 10,
        "sha256": hashlib.sha256(b"e" * 10).hexdigest(),
        "cut": True,
    }


CUT = Stream(b"x" * 10, 2**25)
WHOLE = Stream.whole(b"active\n")


@pytest.mark.parametrize(
    "ends",
    [
        Done(status="ok", exit_code=0, stdout=CUT),
        Done(status="ok", exit_code=0, stderr=CUT),
        Done(status="ok", exit_code=0, post_check=Checked(0, CUT, WHOLE)),
        Done(status="ok", exit_code=0, post_check=Checked(0, WHOLE, CUT)),
    ],
)
async def test_an_output_that_was_cut_for_its_artifact_alone_is_a_cut_wherever_it_is(
    made: Rig, ends: Done
) -> None:
    made.runner.ends = ends
    made.sessions.diagnosed(RUN, STOPPED)
    result = await made.agent("start_service", STATUS, META)
    assert result.truncated is True and made.rows("executions")[0]["truncated"] is True
    made.runner.ends = Done(status="ok", exit_code=0, post_check=Checked(0, WHOLE, WHOLE))
    whole = await made.agent("get_service_status", STATUS)
    assert whole.truncated is False and made.rows("executions")[1]["truncated"] is False


# A call that is none, or is denied: recorded, decided, told, and nothing run.


@pytest.mark.parametrize(
    ("tool", "args", "meta", "kept", "wrong", "rule", "reason", "told"),
    [
        (
            "drop_tables",
            STATUS,
            None,
            "drop_tables",
            "unknown_tool",
            "tool_unknown",
            "tool_unknown",
            ("error", "unknown_tool", None),
        ),
        (
            "rm -rf /",
            STATUS,
            None,
            "",
            "unknown_tool",
            "tool_unknown",
            "tool_unknown",
            ("error", "unknown_tool", None),
        ),
        (
            "list_failed_units",
            {"node": "web"},
            None,
            "list_failed_units",
            "not_offered",
            "tool_not_offered",
            "tool_not_offered",
            ("error", "unknown_tool", None),
        ),
        (
            "reboot",
            {},
            None,
            "reboot",
            "forbidden",
            "tool_forbidden",
            "tool_forbidden",
            ("denied", None, None),
        ),
        (
            "get_service_status",
            {"node": "web"},
            None,
            "get_service_status",
            "missing_argument:unit",
            "call_invalid",
            "invalid_call:missing_argument",
            ("error", "missing_argument", "unit"),
        ),
        (
            "get_service_status",
            {**STATUS, "_x": 1},
            None,
            "get_service_status",
            "unknown_argument:_x",
            "call_invalid",
            "invalid_call:unknown_argument",
            ("error", "unknown_argument", "_x"),
        ),
        (
            "restart_service",
            STATUS,
            None,
            "restart_service",
            "bad_meta:_meta",
            "call_invalid",
            "invalid_call:bad_meta",
            ("error", "bad_meta", "_meta"),
        ),
    ],
)
async def test_a_call_that_is_none_is_recorded_denied_by_the_bundle_and_told_as_what_it_is(
    made: Rig,
    tool: str,
    args: object,
    meta: object,
    kept: str,
    wrong: str,
    rule: str,
    reason: str,
    told: tuple[str, str | None, str | None],
) -> None:
    result = await made.agent(tool, args, meta)
    error = result.error
    assert (result.status, error and error.code, error and error.argument) == told
    assert result.policy.model_dump() == {"effect": "deny", "reason": reason}
    assert (result.exit_code, result.stdout, result.stderr) == (None, "", "")
    (call,), (decision,), ran = (
        made.rows(table) for table in ("tool_calls", "policy_decisions", "executions")
    )
    assert (call["tool"], call["valid"], call["validation_error"]) == (kept, False, wrong)
    assert (call["args"], call["meta"], call["step"]) == ({}, {}, 1)
    assert (decision["effect"], decision["rule_id"], decision["bundle_hash"]) == (
        "deny",
        rule,
        RELEASE,
    )
    assert ran == [] and nothing_ran(made) and made.fake.artifacts == {}
    (event,) = calls(made)
    assert (event["tool"], event["valid"], event["rule_id"], event["status"]) == (
        kept,
        False,
        rule,
        result.status,
    )
    assert (event["stdout"], event["stderr"], event["tool_call_id"]) == (None, None, "call-1")


@pytest.mark.parametrize(
    "confidence", ["absent", "7", True, 1.5, -0.1, 7.0, 10, -1, math.nan, None, [7], {"digit": 7}]
)
async def test_a_confidence_stated_wrongly_is_an_invalid_call_and_never_the_bundle_s_trouble(
    made: Rig, confidence: object
) -> None:
    made.sessions.diagnosed(RUN, STOPPED)
    meta = {key: value for key, value in META.items() if key != "action_confidence"}
    if confidence != "absent":
        meta["action_confidence"] = confidence
    result = await made.agent("start_service", STATUS, meta)
    assert result.status == "error" and result.error is not None
    assert (result.error.code, result.error.argument) == ("bad_meta", "_meta")
    (decision,) = made.rows("policy_decisions")
    assert (decision["rule_id"], decision["reason"]) == ("call_invalid", "invalid_call:bad_meta")
    assert nothing_ran(made) and failures(made) == []


async def test_a_valid_call_the_bundle_denies_is_told_the_denial_and_moves_no_budget(
    made: Rig,
) -> None:
    # No diagnosis yet: no action.
    result = await made.agent("start_service", STATUS, META)
    assert (result.status, result.error) == ("denied", None)
    assert result.policy.model_dump() == {
        "effect": "deny",
        "reason": "diagnosis_required_before_action",
    }
    assert made.counts() == (1, 1, 0) and nothing_ran(made)
    (call,) = made.rows("tool_calls")
    assert (call["valid"], call["args"], call["meta"]) == (True, STATUS, META)
    assert calls(made)[0]["status"] == "denied" and made.run.steps["agent"] == 1


async def test_the_orchestrator_s_calls_are_decided_like_any_and_never_mutate(made: Rig) -> None:
    result = await made.orchestrator("get_service_status", STATUS)
    assert (result.status, result.policy.reason) == ("ok", "read_only_for_orchestrator")
    made.sessions.diagnosed(RUN, STOPPED)
    # The run's own list offers it to the orchestrator; the bundle denies it all the same.
    assert "start_service" in EVIDENCE_TOOLS
    denied = await made.orchestrator("start_service", STATUS, META)
    assert (denied.status, denied.error) == ("denied", None)
    assert denied.policy.model_dump() == {"effect": "deny", "reason": "orchestrator_never_mutates"}
    # Without the statement the call is no valid one either, and is told as that; the rule
    # that denies it is the same, and it comes before the one of a call that does not fit.
    unfit = await made.orchestrator("start_service", STATUS)
    assert unfit.status == "error" and unfit.error is not None and unfit.error.code == "bad_meta"
    assert unfit.policy.model_dump() == {"effect": "deny", "reason": "orchestrator_never_mutates"}
    calls_, decisions = made.rows("tool_calls"), made.rows("policy_decisions")
    assert [(row["caller"], row["step"], row["valid"]) for row in calls_] == [
        ("orchestrator", 1, True),
        ("orchestrator", 2, True),
        ("orchestrator", 3, False),
    ]
    assert [row["rule_id"] for row in decisions[1:]] == ["orchestrator_never_mutates"] * 2
    assert len(made.runner.started) == 1 and made.run.mutating_calls == 0
    assert made.counts() == (3, 3, 1) and made.fake.approvals == []
    # Each caller's calls are numbered by themselves.
    await made.agent("get_service_status", STATUS)
    assert made.rows("tool_calls")[3]["step"] == 1


# An approval.


async def approval(made: Rig, decision: str | None) -> Any:
    """Ask for a restart, which needs an approval, and decide it when it has arrived."""
    made.sessions.diagnosed(RUN, STOPPED)
    calling = asyncio.ensure_future(made.agent("restart_service", STATUS, META))
    for _ in range(400):
        if made.fake.approvals or calling.done():
            break
        await asyncio.sleep(0.01)
    assert len(made.fake.approvals) == 1 and not calling.done()
    # Recorded and decided, and nothing run while the answer is waited for.
    assert made.counts() == (1, 1, 0) and nothing_ran(made)
    if decision is not None:
        await made.fake.decide(made.fake.approvals[0]["tool_call"], decision)
    return calling


async def test_an_approved_call_runs_after_its_approval_and_the_request_carries_the_checked_call(
    made: Rig,
) -> None:
    result = await asyncio.wait_for(await approval(made, "approved"), 10)
    (call,) = made.rows("tool_calls")
    assert made.fake.approvals == [
        {
            "run_id": RUN,
            "tool_call": call["id"],
            "tool": "restart_service",
            "args": STATUS,
            "meta": META,
            "risk": "medium",
            "rule_id": "medium_risk",
        }
    ]
    assert (result.status, result.policy.model_dump()) == (
        "ok",
        {"effect": "require_approval", "reason": "medium_risk"},
    )
    assert (len(made.runner.started), made.run.mutating_calls, made.counts()) == (1, 1, (1, 1, 1))
    assert (calls(made)[0]["effect"], calls(made)[0]["status"]) == ("require_approval", "ok")


@pytest.mark.parametrize("decision", ["denied", "timeout"])
async def test_an_approval_that_is_denied_or_times_out_is_a_denial_and_runs_nothing(
    made: Rig, decision: str
) -> None:
    result = await asyncio.wait_for(await approval(made, decision), 10)
    assert (result.status, result.policy.model_dump()) == (
        "denied",
        {"effect": "require_approval", "reason": "denied_by_approval"},
    )
    assert made.counts() == (1, 1, 0) and nothing_ran(made)
    assert (calls(made)[0]["effect"], calls(made)[0]["status"]) == ("require_approval", "denied")


async def test_no_answer_to_an_approval_request_is_a_failure_and_no_denial(made: Rig) -> None:
    made.fake.faults["approval"] = "drop"
    made.sessions.diagnosed(RUN, STOPPED)
    await fails("approval_unavailable", made.agent("restart_service", STATUS, META))
    assert made.counts() == (1, 1, 0) and nothing_ran(made)
    assert failures(made) == ["approval_unavailable"] and calls(made) == []
    # The run is not closed by it.
    assert made.run.unusable is False


async def test_a_session_that_ends_while_an_approval_is_waited_for_ends_the_call_without_running_it(
    made: Rig,
) -> None:
    calling = await approval(made, None)
    ending = asyncio.ensure_future(made.sessions.end_session(RUN))
    with pytest.raises(Refused) as refused:
        await asyncio.wait_for(calling, 10)
    assert refused.value.detail == "unknown_session"
    # The end is confirmed only now, when nothing of the agent's is in flight.
    await asyncio.wait_for(ending, 10)
    assert made.run.in_flight is None
    # The request was given up: the orchestrator sees its asker gone.
    for _ in range(400):
        if made.fake.abandoned:
            break
        await asyncio.sleep(0.01)
    assert made.fake.abandoned == 1
    # An approval that arrives later is no one's: nothing runs on it.
    await made.fake.decide(made.fake.approvals[0]["tool_call"], "approved")
    await asyncio.sleep(0.05)
    assert made.counts() == (1, 1, 0) and nothing_ran(made)
    assert calls(made) == [] and failures(made) == []


async def test_an_approval_that_comes_as_the_session_ends_runs_nothing(
    made: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked_for: list[object] = []

    async def at_once(self: object, request: object, wait_s: float) -> str:
        # Both in one turn of the event loop: the answer is there, and the session is over.
        asked_for.append(request)
        made.run.session_open = False
        made.run.session_ended.set()
        return "approved"

    monkeypatch.setattr(Orchestrator, "approval", at_once)
    made.sessions.diagnosed(RUN, STOPPED)
    with pytest.raises(Refused) as refused:
        await asyncio.wait_for(made.agent("restart_service", STATUS, META), 10)
    assert refused.value.detail == "unknown_session" and len(asked_for) == 1
    assert made.counts() == (1, 1, 0) and nothing_ran(made)
    assert calls(made) == [] and failures(made) == []


async def test_the_permit_s_own_look_holds_when_the_wait_did_not_see_the_session_end(
    made: Rig,
) -> None:
    calling = await approval(made, None)
    await made.fake.decide(made.fake.approvals[0]["tool_call"], "approved")
    # The session is over, and the wait is not told: the permit looks for itself.
    made.run.session_open = False
    with pytest.raises(Refused) as refused:
        await asyncio.wait_for(calling, 10)
    assert refused.value.detail == "unknown_session"
    assert made.counts() == (1, 1, 0) and nothing_ran(made) and calls(made) == []


async def test_no_approval_is_asked_for_a_session_that_ended_while_the_call_was_decided(
    migrated_database: Database, opa_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended: list[Rig] = []
    asked_for: list[object] = []

    def build(**facts: Any) -> dict[str, Any]:
        # The session ends between the call's row and its decision.
        ended[0].run.session_open = False
        ended[0].run.session_ended.set()
        return policy_input(**facts)

    async def answered(self: object, request: object, wait_s: float) -> str:
        # Whoever is asked answers at once: an approval, for a session that is over.
        asked_for.append(request)
        return "approved"

    monkeypatch.setattr(Orchestrator, "approval", answered)
    async with rig(migrated_database, opa_server, build_input=build) as made:
        ended.append(made)
        made.sessions.diagnosed(RUN, STOPPED)
        with pytest.raises(Refused) as refused:
            await asyncio.wait_for(made.agent("restart_service", STATUS, META), 10)
        assert refused.value.detail == "unknown_session"
        # Recorded and decided, and no one was asked to approve it.
        assert asked_for == []
        assert made.counts() == (1, 1, 0) and nothing_ran(made)
        assert calls(made) == [] and failures(made) == []


async def test_the_orchestrator_s_calls_are_taken_after_the_agent_s_session_until_the_run_ends(
    made: Rig,
) -> None:
    await asyncio.wait_for(made.sessions.end_session(RUN), 10)
    with pytest.raises(Refused, match=r"^unknown_session$"):
        await made.agent("get_service_status", STATUS)
    # The evidence is read after the agent has gone, and nothing is changed for it.
    result = await made.orchestrator("get_service_status", STATUS)
    assert (result.status, result.policy.reason) == ("ok", "read_only_for_orchestrator")
    made.sessions.diagnosed(RUN, STOPPED)
    denied = await made.orchestrator("start_service", STATUS, META)
    assert (denied.status, denied.policy.reason) == ("denied", "orchestrator_never_mutates")
    assert made.counts() == (2, 2, 1) and len(made.runner.started) == 1
    made.run.ending = True
    with pytest.raises(Refused, match=r"^unknown_run$"):
        await made.orchestrator("get_service_status", STATUS)
    assert made.counts() == (2, 2, 1)


@pytest.mark.parametrize(
    ("tool", "args", "meta", "code"),
    [
        # A lone surrogate, in a string, in a text and in what the call says of itself.
        ("get_service_status", {"node": "web", "unit": "nginx\ud800.service"}, None, "bad_form"),
        ("apply_config_patch", {**PATCH, "diff": "@@ -1 +1 @@\n-a\n+\udfff\n"}, META, "bad_form"),
        ("restart_service", STATUS, {**META, "rationale": "it is \ud83d stopped"}, "bad_meta"),
        # Numbers JSON cannot hold exactly, and none at all.
        ("tail_journal", {**STATUS, "lines": 2**70}, None, "out_of_range"),
        ("tail_journal", {**STATUS, "lines": math.nan}, None, "wrong_type"),
        ("tail_journal", {**STATUS, "lines": math.inf}, None, "wrong_type"),
        ("restart_service", STATUS, {**META, "action_confidence": 2**70}, "bad_meta"),
    ],
)
async def test_a_value_of_a_model_s_that_has_no_canonical_form_is_an_invalid_call_and_no_failure(
    migrated_database: Database,
    opa_server: str,
    tool: str,
    args: dict[str, Any],
    meta: object,
    code: str,
) -> None:
    offered = ["get_service_status", "apply_config_patch", "restart_service", "tail_journal"]
    async with rig(migrated_database, opa_server, tools=offered) as made:
        made.sessions.diagnosed(RUN, STOPPED)
        result = await made.agent(tool, args, meta)
        # The model's mistake, told to the model: never a failure of the infrastructure.
        assert result.status == "error" and result.error is not None
        assert result.error.code == code
        (decided,) = made.rows("policy_decisions")
        assert decided["rule_id"] == "call_invalid" and failures(made) == []
        assert nothing_ran(made)


def test_a_call_as_it_came_shows_nothing_of_what_was_sent() -> None:
    sent = "S3cret of-the-caller"
    call = Asked("agent", sent, sent, sent, {sent: sent}, {sent: sent})
    assert sent not in repr(call) and repr(call) == "Asked(caller='agent')"


async def test_an_approval_is_asked_only_for_the_agent_s_mutating_call(
    made: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bundle that would ask for one of anything else is none to act on. The release's own
    # bundle never does, so the answer is put in the engine's place.
    ask = Decision(
        effect="require_approval", rule_id="medium_risk", reason="medium_risk", bundle_hash=RELEASE
    )
    monkeypatch.setattr(made.opa, "decide", lambda value: ask)
    made.sessions.diagnosed(RUN, STOPPED)
    await fails("policy_unavailable", made.agent("get_service_status", STATUS))
    await fails("policy_unavailable", made.agent("list_nodes", {}))
    await fails("policy_unavailable", made.orchestrator("get_service_status", STATUS))
    await fails("policy_unavailable", made.orchestrator("start_service", STATUS, META))
    # Each was recorded with what was answered; no one was asked, and nothing ran.
    assert made.counts() == (4, 4, 0) and nothing_ran(made)
    assert made.fake.approvals == [] and failures(made) == ["policy_unavailable"] * 4
    assert {row["effect"] for row in made.rows("policy_decisions")} == {"require_approval"}


# The permit: made in one place, under every one of its conditions.


def checked(made: Rig, tool: str = "get_service_status") -> Call:
    meta = META if tool_of(tool).mutating else None
    call: Call | None = judged(made, tool, STATUS, meta).judged.call
    assert call is not None
    return call


def decision(call: Call | None, effect: Any = "allow", bundle: str = RELEASE) -> Recorded:
    said = Decision(effect=effect, rule_id="read_only", reason="read_only", bundle_hash=bundle)
    return Recorded(41, said, call)


def permitted(
    made: Rig,
    admitted: Admitted,
    tool: str = "get_service_status",
    *,
    effect: str = "allow",
    bundle: str = RELEASE,
    approval: Any = None,
    release: str = RELEASE,
    none: bool = False,
) -> Permit:
    call = None if none else checked(made, tool)
    return Permit(admitted, decision(call, effect, bundle), approval, release)


def refused(why: str, make: Callable[[], object]) -> None:
    with pytest.raises(NoPermit) as raised:
        make()
    assert (raised.value.why, str(raised.value)) == (why, why)


async def test_a_permit_is_made_for_an_allowed_or_an_approved_call_of_the_release_s_bundle_alone(
    made: Rig,
) -> None:
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        assert permitted(made, admitted).used is False
        approved = permitted(made, admitted, effect="require_approval", approval="approved")
        assert approved.approval == "approved"
        # The permit's call is the one that was decided, and no other can be put beside it.
        assert approved.call is approved.recorded.call
        assert approved.call.tool.name == "get_service_status"
        changed: tuple[dict[str, Any], ...] = (
            {"effect": "deny"},
            {"effect": "require_approval"},
            {"effect": "require_approval", "approval": "denied"},
            {"effect": "require_approval", "approval": "timeout"},
            {"effect": "deny", "approval": "approved"},
            # An approval of what needed none is no decision's.
            {"approval": "approved"},
            {"bundle": "b" * 64},
            {"release": "b" * 64},
            # A decision of a call that is none permits nothing, whatever it says.
            {"none": True},
            {"none": True, "effect": "require_approval", "approval": "approved"},
        )
        for changes in changed:
            refused("not_allowed", functools.partial(permitted, made, admitted, **changes))


async def test_a_permit_is_made_only_for_the_call_in_flight_of_an_open_session_and_a_usable_target(
    made: Rig,
) -> None:
    run: Run = made.run
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        held = permitted(made, admitted)
        run.session_open = False
        refused("session_ended", lambda: permitted(made, admitted))
        # A permit made before the end cannot be used after it.
        refused("session_ended", held.use)
        run.session_open = True
        run.unusable = True
        refused("target_unusable", lambda: permitted(made, admitted))
        refused("target_unusable", held.use)
        run.unusable = False
        assert held.use().tool.name == "get_service_status" and held.used
        # Once, and a copy of the permit is the same permit.
        refused("used", held.use)
        refused("used", dataclasses.replace(held).use)
        refused("used", copy.copy(held).use)
        assert dataclasses.replace(held).used
        assert sum(run.actions.values()) == 1
    # The call has ended: it is no longer the one in flight.
    refused("session_ended", lambda: permitted(made, admitted))
    with made.sessions.call("orchestrator", RUN, "call-2") as admitted:
        # The orchestrator's calls outlast the agent's session, not the run's end.
        run.session_open = False
        assert permitted(made, admitted).used is False
        run.ending = True
        refused("session_ended", lambda: permitted(made, admitted))


async def test_no_permit_is_made_for_a_mutating_call_of_the_orchestrator_s_whatever_was_decided(
    made: Rig,
) -> None:
    with made.sessions.call("orchestrator", RUN, "call-1") as admitted:
        assert permitted(made, admitted).call.tool.mutating is False
        for tool in ("start_service", "restart_service"):
            refused("not_allowed", functools.partial(permitted, made, admitted, tool))
            approved: dict[str, Any] = {"effect": "require_approval", "approval": "approved"}
            refused("not_allowed", functools.partial(permitted, made, admitted, tool, **approved))
    with made.sessions.call("agent", TOKEN, "call-2") as admitted:
        assert permitted(made, admitted, "start_service").call.tool.mutating is True


async def test_a_call_that_gets_no_permit_is_answered_as_what_stopped_it(made: Rig) -> None:
    with made.sessions.call("orchestrator", RUN, "call-1") as admitted:
        call = judged(made, "get_service_status", STATUS).judged.call
        made.run.unusable = True
        with pytest.raises(Failure, match=r"^target_unusable$"):
            made.pipeline._permit(admitted, decision(call), None)
        made.run.unusable = False
        with pytest.raises(Failure, match=r"^policy_unavailable$"):
            made.pipeline._permit(admitted, decision(call, "deny"), None)
        made.run.ending = True
        with pytest.raises(Refused, match=r"^unknown_run$"):
            made.pipeline._permit(admitted, decision(call), None)


# Failures of the infrastructure: nothing runs, and no model is told.


async def test_a_decision_of_another_bundle_is_recorded_with_its_hash_and_nothing_runs(
    migrated_database: Database, opa_server: str
) -> None:
    async with rig(migrated_database, opa_server, release="b" * 64) as made:
        await fails("policy_unavailable", made.agent("get_service_status", STATUS))
        (decision,) = made.rows("policy_decisions")
        # What was answered, with the hash it carried: the engine's bundle's, not the release's.
        assert (decision["effect"], decision["rule_id"], decision["bundle_hash"]) == (
            "allow",
            "read_only",
            RELEASE,
        )
        assert made.counts() == (1, 1, 0) and nothing_ran(made)
        assert failures(made) == ["policy_unavailable"] and calls(made) == []
        # A denial of that bundle's is no decision either: no model is told it.
        await fails("policy_unavailable", made.agent("drop_tables", {}))
        await fails("policy_unavailable", made.agent("start_service", STATUS, META))
        assert [row["effect"] for row in made.rows("policy_decisions")[1:]] == ["deny", "deny"]
        assert made.counts() == (3, 3, 0) and calls(made) == []


@pytest.mark.parametrize(
    "spoil",
    [
        lambda value: value.pop("counters"),
        lambda value: value["counters"].update(mutating_calls="0"),
        lambda value: value["tool"].pop("version"),
        lambda value: value.update(budgets={}),
        lambda value: value["thresholds"].update(min_action_confidence=7),
    ],
)
async def test_an_input_the_executor_built_wrongly_is_its_own_failure_recorded_and_runs_nothing(
    migrated_database: Database, opa_server: str, spoil: Callable[[dict[str, Any]], object]
) -> None:
    def build(**facts: Any) -> dict[str, Any]:
        value = policy_input(**facts)
        spoil(value)
        return value

    async with rig(migrated_database, opa_server, build_input=build) as made:
        await fails("policy_unavailable", made.agent("get_service_status", STATUS))
        (decision,) = made.rows("policy_decisions")
        assert (decision["effect"], decision["rule_id"]) == ("deny", "input_not_understood")
        assert decision["bundle_hash"] == RELEASE
        assert made.counts() == (1, 1, 0) and nothing_ran(made)
        # No result for a model, and no call's event: the failure's alone.
        assert failures(made) == ["policy_unavailable"] and calls(made) == []


@pytest.mark.parametrize("wrong", [math.nan, 2**70, {"a": {1, 2}}])
async def test_an_input_that_cannot_be_sent_is_the_same_failure_and_the_engine_is_not_asked(
    migrated_database: Database, opa_server: str, wrong: object
) -> None:
    def build(**facts: Any) -> dict[str, Any]:
        return {**policy_input(**facts), "extra": wrong}

    async with rig(migrated_database, opa_server, build_input=build) as made:
        await fails("policy_unavailable", made.agent("get_service_status", STATUS))
        assert made.counts() == (1, 0, 0) and nothing_ran(made)


async def test_no_decision_leaves_the_call_s_row_and_no_other(migrated_database: Database) -> None:
    # No engine at that address.
    async with rig(migrated_database, "http://127.0.0.1:9") as made:
        await fails("policy_unavailable", made.agent("get_service_status", STATUS))
        assert made.counts() == (1, 0, 0) and nothing_ran(made)
        assert failures(made) == ["policy_unavailable"]


async def test_a_bundle_that_does_not_deny_a_call_that_is_none_is_no_bundle_to_act_on(
    made: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The release's bundle denies every such call, so the answer is put in the engine's place.
    allow = Decision(effect="allow", rule_id="read_only", reason="read_only", bundle_hash=RELEASE)
    monkeypatch.setattr(made.opa, "decide", lambda value: allow)
    for tool in ("drop_tables", "reboot", "get_service_status"):
        await fails("policy_unavailable", made.agent(tool, {}))
    assert made.counts() == (3, 3, 0) and nothing_ran(made)


async def test_a_row_that_is_not_written_ends_the_call_before_its_next_step(
    made: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked_engine: list[object] = []
    decide = made.opa.decide

    def counted(value: dict[str, Any]) -> Decision:
        asked_engine.append(value)
        return decide(value)

    monkeypatch.setattr(made.opa, "decide", counted)
    tried: list[str] = []
    for name in ("tool_call", "policy_decision", "execution"):
        monkeypatch.setattr(Records, name, tries(name, tried))
    with made.database.connect("potka_migrator") as conn:
        conn.execute("REVOKE INSERT ON policy_decisions FROM potka_sandbox_operator")
    # The decision is had and cannot be recorded: nothing is done on it.
    await fails("database_unavailable", made.agent("get_service_status", STATUS))
    assert made.counts() == (1, 0, 0) and nothing_ran(made) and len(asked_engine) == 1
    # No write is tried a second time.
    assert tried == ["tool_call", "policy_decision"]
    with made.database.connect("potka_migrator") as conn:
        conn.execute("REVOKE INSERT ON tool_calls FROM potka_sandbox_operator")
    # The call cannot be recorded: the engine is not even asked.
    await fails("database_unavailable", made.agent("get_service_status", STATUS))
    assert made.counts() == (1, 0, 0) and len(asked_engine) == 1 and tried[2:] == ["tool_call"]
    # Nothing was started for either call, so the run goes on.
    assert failures(made) == ["database_unavailable"] * 2 and made.run.unusable is False


async def test_work_whose_row_is_not_written_is_a_failure_and_closes_the_run(
    made: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    tried: list[str] = []
    monkeypatch.setattr(Records, "execution", tries("execution", tried))
    with made.database.connect("potka_migrator") as conn:
        conn.execute("REVOKE INSERT ON executions FROM potka_sandbox_operator")
    # The work was done and cannot be recorded: the call is a failure, and no result is told.
    await fails("database_unavailable", made.agent("get_service_status", STATUS))
    assert made.counts() == (1, 1, 0) and len(made.runner.started) == 1 and calls(made) == []
    assert tried == ["execution"] and failures(made) == ["database_unavailable"]
    # A run with work that has no row is not gone on with.
    assert made.run.unusable is True
    with made.database.connect("potka_migrator") as conn:
        conn.execute("GRANT INSERT ON executions TO potka_sandbox_operator")
    await fails("target_unusable", made.agent("get_service_status", STATUS))
    assert made.counts() == (1, 1, 0) and len(made.runner.started) == 1


async def test_an_artifact_that_is_not_taken_stays_the_failure_though_the_row_is_not_written(
    made: Rig,
) -> None:
    made.fake.faults["artifact"] = (500, b"")
    with made.database.connect("potka_migrator") as conn:
        conn.execute("REVOKE INSERT ON executions FROM potka_sandbox_operator")
    await fails("artifact_unavailable", made.agent("get_service_status", STATUS))
    assert made.counts() == (1, 1, 0) and failures(made) == ["artifact_unavailable"]
    assert made.run.unusable is True


@pytest.mark.parametrize(
    ("word", "closes"),
    [
        ("target_unusable", True),
        ("incus_unavailable", False),
        ("output_lost", False),
        ("telemetry_unavailable", False),
    ],
)
async def test_work_that_ends_as_a_failure_has_its_row_and_a_target_that_is_unusable_closes_the_run(
    made: Rig, word: str, closes: bool
) -> None:
    made.runner.ends = Failure(word)  # type: ignore[arg-type]
    await fails(word, made.agent("get_service_status", STATUS))
    (ran,) = made.rows("executions")
    assert (ran["status"], ran["exit_code"], ran["stdout_artifact"]) == (word, None, None)
    assert (ran["instance_name"], ran["argv"][0]) == (INSTANCES["web"], "timeout")
    # It was started: it counts, however it ended.
    assert sum(made.run.actions.values()) == 1
    assert failures(made) == [word] and calls(made) == [] and made.run.unusable is closes
    if closes:
        # Every later call of the run is that failure, and is no call.
        await fails(word, made.agent("get_service_status", STATUS))
        assert made.counts() == (1, 1, 1) and failures(made) == [word]
    else:
        made.runner.ends = Done(status="ok", exit_code=0)
        assert (await made.agent("get_service_status", STATUS)).status == "ok"


async def test_an_artifact_that_is_not_taken_is_a_failure_with_the_work_s_row(made: Rig) -> None:
    made.fake.faults["artifact"] = (500, b"")
    made.runner.ends = Done(status="error", exit_code=3, stdout=Stream.whole(b"inactive\n"))
    await fails("artifact_unavailable", made.agent("get_service_status", STATUS))
    (ran,) = made.rows("executions")
    # The status the command ended with is known, and is kept; no artifact is named.
    assert (ran["status"], ran["exit_code"], ran["stdout_artifact"], ran["stderr_artifact"]) == (
        "artifact_unavailable",
        3,
        None,
        None,
    )
    assert ran["truncated"] is False and ran["post_check"] is None
    assert len(made.runner.started) == 1 and failures(made) == ["artifact_unavailable"]


async def test_the_row_of_a_path_s_question_whose_outputs_are_not_taken_keeps_its_status(
    migrated_database: Database, opa_server: str
) -> None:
    patched: list[Call] = []

    async def patch(permit: Permit, call: Call, ask: Ask) -> Done:
        patched.append(call)
        return Done(status="ok", stdout=Stream.whole(b"1 line changed\n"))

    async with rig(migrated_database, opa_server, handlers={"apply_config_patch": patch}) as made:
        made.sessions.diagnosed(RUN, Diagnosed(label="config.wrong_value", confidence=8 / 9))
        await made.fake.decide(1, "approved")
        made.fake.faults["artifact"] = (500, b"")
        await fails("artifact_unavailable", made.agent("apply_config_patch", PATCH, META))
        (asked,) = made.rows("executions")
        assert asked["argv"][3:] == ["realpath", "-e", "--", PATCH["path"]]
        # The question was answered with 0, and that is kept; no artifact is named.
        assert (asked["status"], asked["exit_code"]) == ("artifact_unavailable", 0)
        assert (asked["stdout_artifact"], asked["stderr_artifact"]) == (None, None)
        # The handler acts on a question whose answer is recorded, or not at all.
        assert patched == [] and failures(made) == ["artifact_unavailable"]


async def test_the_row_of_a_validator_whose_outputs_are_not_taken_keeps_its_status(
    migrated_database: Database, opa_server: str
) -> None:
    held: dict[str, Rig] = {}

    async def patch(permit: Permit, call: Call, ask: Ask) -> Done:
        node = permit.admitted.run.context.node("web")
        assert node is not None
        entry = entry_of(node, call.values["path"])
        assert entry is not None
        helper = validator(entry, 10)
        assert helper is not None
        held["made"].fake.faults["artifact"] = (500, b"")
        return await ask(helper)

    async with rig(migrated_database, opa_server, handlers={"apply_config_patch": patch}) as made:
        held["made"] = made
        made.sessions.diagnosed(RUN, Diagnosed(label="config.wrong_value", confidence=8 / 9))
        made.runner.checks = Done(status="error", exit_code=1, stderr=Stream.whole(b"bad\n"))
        await made.fake.decide(1, "approved")
        await fails("artifact_unavailable", made.agent("apply_config_patch", PATCH, META))
        asked, checked, handled = made.rows("executions")
        assert (asked["status"], asked["exit_code"]) == ("ok", 0)
        # The handler's own work ends as the failure its validator's row did.
        assert (handled["argv"], handled["status"]) == ([], "artifact_unavailable")
        # The validator ended with 1, and that is kept; no artifact is named.
        assert checked["argv"][-2:] == ["nginx", "-t"]
        assert (checked["status"], checked["exit_code"]) == ("artifact_unavailable", 1)
        assert (checked["stdout_artifact"], checked["stderr_artifact"]) == (None, None)


async def test_an_event_that_is_not_taken_is_a_failure_though_the_work_was_done(made: Rig) -> None:
    made.fake.faults["event"] = "drop"
    await fails("events_unavailable", made.agent("get_service_status", STATUS))
    assert made.counts() == (1, 1, 1) and made.rows("executions")[0]["status"] == "ok"
    # The failure's own event was tried and not taken either; the call ends all the same.
    assert made.fake.taken == [] and made.run.in_flight is None


async def test_a_failure_whose_event_is_not_taken_is_still_that_failure(made: Rig) -> None:
    made.fake.faults["event"] = "drop"
    made.runner.ends = Failure("output_lost")
    await fails("output_lost", made.agent("get_service_status", STATUS))
    assert made.rows("executions")[0]["status"] == "output_lost" and made.fake.taken == []


@pytest.mark.parametrize("word", ["database_unavailable", "events_unavailable"])
async def test_work_that_ends_as_a_failure_no_row_can_say_closes_the_run_and_has_its_row(
    made: Rig, caplog: pytest.LogCaptureFixture, word: str
) -> None:
    made.runner.ends = Failure(word)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="potka.exec.pipeline"):
        await fails("target_unusable", made.agent("get_service_status", STATUS))
    # Started under its permit, so counted, and recorded as what is known: nothing.
    assert made.counts() == (1, 1, 1) and sum(made.run.actions.values()) == 1
    assert made.rows("executions")[0]["status"] == "target_unusable"
    assert failures(made) == ["target_unusable"] and made.run.unusable is True
    assert logged(caplog)[0] == "the work of a call broke: an end its kind of work cannot have"


async def test_a_tool_whose_handler_this_executor_has_not_is_not_started(made: Rig) -> None:
    assert not made.pipeline.carries_out(tool_of("read_file"))
    assert all(made.pipeline.carries_out(tool_of(name)) for name in ("list_nodes", "start_service"))
    with pytest.raises(RuntimeError, match="handler is not there"):
        await made.agent("read_file", {"node": "web", "path": "/etc/nginx/nginx.conf"})
    assert made.counts() == (1, 1, 0) and nothing_ran(made) and made.run.in_flight is None


# What holds on every way.


async def test_a_call_s_id_is_taken_once_and_the_second_is_no_call(made: Rig) -> None:
    first = Asked("agent", TOKEN, "the-one", "get_service_status", STATUS)
    await made.pipeline.call(first)
    with pytest.raises(Refused, match=r"^tool_call_id_seen$"):
        await made.pipeline.call(first)
    with pytest.raises(Refused, match=r"^unknown_session$"):
        await made.pipeline.call(Asked("agent", "not-the-token" * 4, "another", "list_nodes", {}))
    assert (
        made.counts() == (1, 1, 1) and len(made.runner.started) == 1 and len(made.fake.taken) == 1
    )


async def test_one_call_of_a_run_at_a_time_and_a_session_s_end_waits_for_a_command_that_runs(
    made: Rig,
) -> None:
    made.runner.hold = asyncio.Event()
    calling = asyncio.ensure_future(made.agent("get_service_status", STATUS))
    for _ in range(400):
        if made.runner.started:
            break
        await asyncio.sleep(0.01)
    with pytest.raises(Refused, match=r"^call_in_flight$"):
        await made.agent("list_nodes", {})
    ending = asyncio.ensure_future(made.sessions.end_session(RUN))
    await asyncio.sleep(0.05)
    # The command runs on, and the end is not confirmed before it has ended.
    assert not ending.done() and not calling.done()
    made.runner.hold.set()
    assert (await asyncio.wait_for(calling, 10)).status == "ok"
    await asyncio.wait_for(ending, 10)
    assert made.counts() == (1, 1, 1)
    with pytest.raises(Refused, match=r"^unknown_session$"):
        await made.agent("list_nodes", {})


async def test_a_call_s_time_is_the_clock_s(migrated_database: Database, opa_server: str) -> None:
    ticks = iter(range(0, 1000, 2))
    async with rig(migrated_database, opa_server, clock=lambda: float(next(ticks))) as made:
        result = await made.agent("get_service_status", STATUS)
        # Read at the call's start, around the work, and at its end: two seconds apart each.
        assert result.duration_ms == 6000 and made.rows("executions")[0]["duration_ms"] == 2000


@pytest.mark.parametrize(
    "said",
    [
        {"status": "ok", "exit_code": 1},
        {"status": "ok", "error": "not_found"},
        {"status": "error"},
        {"status": "error", "exit_code": 0},
        {"status": "timeout", "exit_code": 0},
        {"status": "timeout", "error": "not_found"},
    ],
)
def test_an_end_that_says_what_cannot_be_is_refused_where_it_is_made(said: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"^(what ended|an error|a command)"):
        Done(**said)
    assert Done(status="error", error="not_found").exit_code is None
    assert Done(status="timeout", exit_code=124).status == "timeout"


async def test_every_call_the_registry_s_checks_pass_has_its_row_and_its_decision(
    migrated_database: Database, opa_server: str
) -> None:
    tools = [tool for tool in REGISTRY.tools if tool.risk != "forbidden"]
    assert len(tools) > 30
    async with rig(migrated_database, opa_server, tools=[tool.name for tool in tools]) as made:
        for number, tool in enumerate(tools, 1):
            args = fitting(tool)
            checked = check(tool, args, made.run.context)
            try:
                result = await made.agent(tool.name, args, META if tool.mutating else None)
            except RuntimeError:
                # Recorded and decided all the same: only the work is not this executor's yet.
                assert not made.pipeline.carries_out(tool)
            else:
                # No diagnosis was stated: what changes something is denied, and the rest runs.
                assert result.status == ("denied" if tool.mutating else "ok")
            call = made.rows("tool_calls")[-1]
            assert (call["id"], call["tool"], call["tool_version"]) == (
                number,
                tool.name,
                str(tool.version),
            )
            assert (call["valid"], call["args"]) == (True, dict(checked.args))
            assert call["meta"] == (META if tool.mutating else {})
            decided = made.rows("policy_decisions")[-1]
            assert decided["tool_call_id"] == number
            assert decided["rule_id"] == ("diagnosis_required" if tool.mutating else "read_only")
        assert made.counts()[:2] == (len(tools), len(tools)) and made.run.mutating_calls == 0


async def test_nothing_a_caller_sent_with_a_call_that_is_none_is_kept_or_told(made: Rig) -> None:
    # Not in the form of an argument's name, which alone is given back.
    sent = "S3cret of-the-caller"
    for tool, args, meta in (
        (f"x {sent}", {sent: sent}, {"rationale": sent}),
        ("get_service_status", {"node": "web", "unit": sent, sent: 1}, None),
        ("get_service_status", {"node": sent, "unit": "nginx.service"}, sent),
        ("get_service_status", sent, None),
        ("restart_service", STATUS, {**META, "rationale": sent, "action_confidence": sent}),
        ("restart_service", STATUS, {**META, sent: sent}),
        ("list_failed_units", {"node": sent}, {sent: sent}),
        ("reboot", {sent: sent}, sent),
    ):
        result = await made.agent(tool, args, meta)
        assert result.status in ("error", "denied") and sent not in result.model_dump_json()
    rows = [made.rows(table) for table in ("tool_calls", "policy_decisions", "executions")]
    events = [event.model_dump_json() for event in made.fake.taken]
    assert sent not in json.dumps(rows, default=str) and sent not in "".join(events)
    assert made.counts() == (8, 8, 0) and len(events) == 8 and nothing_ran(made)


async def test_the_database_and_the_engine_are_asked_off_the_event_loop_each_once_in_their_order(
    made: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    tried: list[str] = []
    idents: list[int] = []
    for name in ("tool_call", "policy_decision", "execution"):
        monkeypatch.setattr(Records, name, tries(name, tried, idents))
    monkeypatch.setattr(Opa, "decide", tries("decide", tried, idents))
    await made.agent("get_service_status", STATUS)
    # The call's row before the engine is asked, the decision's before anything runs.
    assert tried == ["tool_call", "decide", "policy_decision", "execution"]
    assert threading.get_ident() not in idents


# Work that breaks: the run is closed, and what is known of the work is recorded.


def logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage() for record in caplog.records if record.name == "potka.exec.pipeline"
    ]


async def test_a_handler_that_breaks_closes_the_run_and_leaves_its_row(
    migrated_database: Database, opa_server: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(permit: Permit, call: Call, ask: Ask) -> Done:
        raise RuntimeError("S3cret of-the-handler")

    async with rig(migrated_database, opa_server, handlers={"list_nodes": broken}) as made:
        with caplog.at_level(logging.WARNING, logger="potka.exec.pipeline"):
            await fails("target_unusable", made.agent("list_nodes", {}))
        (ran,) = made.rows("executions")
        assert (ran["status"], ran["argv"], ran["exit_code"]) == ("target_unusable", [], None)
        # Started under its permit: counted, once, though it broke.
        assert sum(made.run.actions.values()) == 1 and made.run.unusable is True
        assert failures(made) == ["target_unusable"] and calls(made) == []
        # The log says what kind of error it was, and nothing of what the error said.
        assert logged(caplog) == [
            "the work of a call broke: RuntimeError",
            "a call ended as the failure target_unusable",
        ]
        await fails("target_unusable", made.agent("get_service_status", STATUS))
        assert made.counts() == (1, 1, 1)


@pytest.mark.parametrize(
    "ends",
    [
        KeyError("web"),
        # A command that says no status of its own, and one with a handler's refusal.
        Done(status="ok"),
        Done(status="error", error="not_found"),
        Done(status="error", exit_code=2, error="not_found"),
        # No check runs after a command that was ended at its time limit.
        Done(status="timeout", exit_code=124, post_check=Checked(0, WHOLE, WHOLE)),
        # No end at all.
        None,
        "ok",
    ],
)
async def test_a_command_that_breaks_or_ends_as_no_command_can_closes_the_run(
    made: Rig, ends: Any
) -> None:
    made.runner.ends = ends
    await fails("target_unusable", made.agent("get_service_status", STATUS))
    (ran,) = made.rows("executions")
    assert (ran["status"], ran["argv"][0], ran["exit_code"]) == ("target_unusable", "timeout", None)
    assert (ran["stdout_artifact"], made.fake.artifacts) == (None, {})
    assert made.run.unusable is True and failures(made) == ["target_unusable"]
    assert calls(made) == [] and sum(made.run.actions.values()) == 1


@pytest.mark.parametrize(
    "ends",
    [
        Done(status="ok", exit_code=0),
        Done(status="error", exit_code=1),
        Done(status="ok", post_check=Checked(0, WHOLE, WHOLE)),
    ],
)
async def test_a_handler_s_end_with_a_command_s_status_or_check_closes_the_run(
    migrated_database: Database, opa_server: str, ends: Done
) -> None:
    async def odd(permit: Permit, call: Call, ask: Ask) -> Done:
        return ends

    async with rig(migrated_database, opa_server, handlers={"list_nodes": odd}) as made:
        await fails("target_unusable", made.agent("list_nodes", {}))
        (ran,) = made.rows("executions")
        assert (ran["status"], ran["exit_code"], ran["post_check"]) == (
            "target_unusable",
            None,
            None,
        )
        assert made.run.unusable is True and made.fake.artifacts == {}


@pytest.mark.parametrize("word", ["target_unusable", "output_lost"])
async def test_work_s_own_failure_stays_the_call_s_though_its_row_is_not_written(
    made: Rig, caplog: pytest.LogCaptureFixture, word: str
) -> None:
    with made.database.connect("potka_migrator") as conn:
        conn.execute("REVOKE INSERT ON executions FROM potka_sandbox_operator")
    made.runner.ends = Failure(word)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="potka.exec.pipeline"):
        await fails(word, made.agent("get_service_status", STATUS))
    # The orchestrator is told what became of the work; work without its row closes the run.
    assert made.run.unusable is True and made.counts() == (1, 1, 0)
    assert failures(made) == [word]
    assert logged(caplog) == [
        f"the row of work that ended as the failure {word} was not written",
        f"a call ended as the failure {word}",
    ]
    with made.database.connect("potka_migrator") as conn:
        conn.execute("GRANT INSERT ON executions TO potka_sandbox_operator")
    # The database is back, and the run stays closed.
    await fails("target_unusable", made.agent("get_service_status", STATUS))
    assert made.counts() == (1, 1, 0) and len(made.runner.started) == 1


async def test_a_call_ended_from_outside_while_its_work_runs_closes_the_run(
    made: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    made.runner.hold = asyncio.Event()
    calling = asyncio.ensure_future(made.agent("get_service_status", STATUS))
    for _ in range(400):
        if made.runner.started:
            break
        await asyncio.sleep(0.01)
    calling.cancel()
    with caplog.at_level(logging.WARNING, logger="potka.exec.pipeline"):
        with pytest.raises(asyncio.CancelledError):
            await calling
    # What the command did is not known: no later call runs in this target.
    assert made.run.unusable is True and made.run.in_flight is None
    assert logged(caplog) == ["a call whose work was started ended by CancelledError"]
    assert made.counts() == (1, 1, 0)
    await fails("target_unusable", made.agent("list_nodes", {}))
    assert made.counts() == (1, 1, 0) and made.handled == []


async def test_a_call_ended_from_outside_before_its_work_closes_nothing(made: Rig) -> None:
    calling = await approval(made, None)
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    assert made.run.unusable is False and made.run.in_flight is None and nothing_ran(made)
    # The request for the approval ended with the call.
    for _ in range(400):
        if made.fake.abandoned:
            break
        await asyncio.sleep(0.01)
    assert made.fake.abandoned == 1
    assert (await made.agent("get_service_status", STATUS)).status == "ok"


async def test_an_error_of_the_executor_s_own_after_the_work_closes_the_run(
    made: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(self: object, event: object) -> None:
        raise LookupError("no event")

    monkeypatch.setattr(Orchestrator, "event", broken)
    # Before any work was started for the call, such an error closes nothing.
    with pytest.raises(LookupError):
        await made.agent("drop_tables", {})
    assert made.run.unusable is False and made.run.in_flight is None
    with caplog.at_level(logging.WARNING, logger="potka.exec.pipeline"):
        with pytest.raises(LookupError):
            await made.agent("get_service_status", STATUS)
    assert made.run.unusable is True and made.run.in_flight is None
    assert logged(caplog) == ["a call whose work was started ended by LookupError"]
    assert made.counts() == (2, 2, 1) and len(made.runner.started) == 1
