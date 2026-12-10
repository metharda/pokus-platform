"""A run from its registration to its end: what is taken, in which order, and what is kept."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import Awaitable
from typing import Any, get_args

import pytest
from hypothesis import given
from hypothesis import strategies as st
from potka_executor import sessions as sessions_module
from potka_executor.errors import Failure, Refused
from potka_executor.policy import NO_DIAGNOSIS, Counters, Diagnosis
from potka_executor.sessions import (
    AGENT,
    ORCHESTRATOR,
    Admitted,
    Conditions,
    Diagnosed,
    Node,
    Registration,
    Run,
    Sessions,
    ToolCallId,
    action_key,
    context_of,
    digest,
)
from potka_incus.client import KINDS
from potka_testing.registrations import (
    EVIDENCE_TOOLS,
    INSTANCES,
    OTHER_RUN,
    OTHER_TOKEN,
    PROBE_CLIENT,
    REGISTRY,
    RUN,
    TOKEN,
    TOOLS,
    registered,
    registration,
)
from potka_testing.tool_context import context
from potka_testing.tools import handler, tool
from potka_tools.arguments import Call, check
from potka_tools.registry import Registry
from pydantic import TypeAdapter, ValidationError

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def sessions(max_calls: int = 100) -> Sessions:
    return Sessions(REGISTRY, max_calls)


def one_run(max_calls: int = 100, **changes: Any) -> tuple[Sessions, Run]:
    held = sessions(max_calls)
    assert held.register(registered(**changes)) is True
    # The run itself, for the tests to look into: no request gives it out.
    return held, held._runs[changes.get("run_id", RUN)]


def refused(detail: str, held: Sessions, *call: Any) -> None:
    with pytest.raises(Refused) as raised:
        held.begin(*call)
    assert (raised.value.detail, str(raised.value)) == (detail, detail)


def checked(run: Run, name: str, args: dict[str, Any]) -> Call:
    tool = REGISTRY.tool(name)
    assert tool is not None
    return check(tool, args, run.context)


# The registration's form.


def test_a_registration_is_read_whole_from_a_request_s_body() -> None:
    read = registered()
    assert (read.run_id, read.session_token) == (RUN, TOKEN)
    assert [(node.alias, node.instance, node.kind) for node in read.nodes] == [
        ("web", INSTANCES["web"], "container"),
        ("db", INSTANCES["db"], "container"),
    ]
    assert (read.probe_client, read.registry_hash) == (PROBE_CLIENT, REGISTRY.hash)
    assert (read.tools, read.evidence_tools) == (TOOLS, EVIDENCE_TOOLS)
    assert (read.mode, read.approval_timeout_s) == ("autonomous_low_risk", 300)
    assert read.budgets.model_dump() == {"max_mutating_calls": 3, "max_same_action_repeats": 1}
    assert read.thresholds.model_dump() == {
        "min_action_confidence": 5 / 9,
        "min_diagnosis_confidence": 4 / 9,
    }
    # A node holds what a tool may name on it, as the context of a call does.
    assert read.nodes[0].services == ("nginx.service", "webapp.service")
    assert read.nodes[0].patchable_paths[0].validator == ("nginx", "-t")


def node(**changes: Any) -> dict[str, Any]:
    return {**registration()["nodes"][0], **changes}


@pytest.mark.parametrize(
    "changes",
    [
        {"run_id": "01je4z7q8m5t2v9x3b6c1d0f4g"},
        {"run_id": "not-a-ulid"},
        {"run_id": 7},
        {"session_token": "a" * 31},
        {"session_token": "a" * 129},
        {"session_token": "a" * 31 + " "},
        {"session_token": "a" * 31 + "é"},
        {"session_token": "a" * 32 + "\n"},
        {"session_token": None},
        {"nodes": []},
        {"nodes": {"web": node()}},
        {"nodes": [node(), node(instance="t-other")]},
        {"nodes": [node(), node(alias="db")]},
        {"nodes": [node(instance=PROBE_CLIENT)]},
        {"nodes": [node(instance="-t")]},
        {"nodes": [node(instance="12345")]},
        {"nodes": [node(instance="t_4f9a1c")]},
        {"nodes": [node(instance="t/../x")]},
        {"nodes": [node(instance="a" * 64)]},
        {"nodes": [node(instance="")]},
        {"nodes": [node(kind="vm")]},
        {"nodes": [node(alias="Web")]},
        {"nodes": [node(readable_paths=["etc/nginx"])]},
        {"nodes": [node(address="10.0.0.7")]},
        {"nodes": [{k: v for k, v in node().items() if k != "instance"}]},
        {"nodes": [{k: v for k, v in node().items() if k != "kind"}]},
        {"probe_client": "p 0c3d5e"},
        {"probe_client": None},
        {"registry_hash": "abc"},
        {"registry_hash": "A" * 64},
        {"tools": ["restart_service", "restart_service"]},
        {"tools": ["Restart_Service"]},
        {"tools": "restart_service"},
        {"evidence_tools": ["tail_journal", "tail_journal"]},
        {"evidence_tools": [""]},
        {"mode": "autonomous"},
        {"mode": None},
        {"budgets": {"max_mutating_calls": -1, "max_same_action_repeats": 1}},
        {"budgets": {"max_mutating_calls": 3}},
        {"budgets": {"max_mutating_calls": 3, "max_same_action_repeats": 1, "more": 1}},
        {"budgets": {"max_mutating_calls": "3", "max_same_action_repeats": 1}},
        {"thresholds": {"min_action_confidence": 1.5, "min_diagnosis_confidence": 0.5}},
        {"thresholds": {"min_action_confidence": "0.5", "min_diagnosis_confidence": 0.5}},
        {"thresholds": {"min_action_confidence": 0.5}},
        {"approval_timeout_s": 0},
        {"approval_timeout_s": 86_401},
        {"approval_timeout_s": 30.5},
        {"approval_timeout_s": "300"},
        {"unknown": 1},
        {"caller": "orchestrator"},
    ],
)
def test_a_registration_of_another_form_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        registered(**changes)


@pytest.mark.parametrize("key", sorted(registration()))
def test_a_registration_without_one_of_its_keys_is_refused(key: str) -> None:
    said = registration()
    del said[key]
    with pytest.raises(ValidationError):
        Registration.model_validate_json(json.dumps(said))


def test_a_body_that_is_no_json_object_is_no_registration() -> None:
    for body in ("", "{", "[]", "null", '"x"', json.dumps(registration())[:-1], "NaN"):
        with pytest.raises(ValidationError):
            Registration.model_validate_json(body)
    nan = json.dumps(registration()).replace("0.5555555555555556", "NaN")
    with pytest.raises(ValidationError):
        Registration.model_validate_json(nan)


def test_an_error_of_a_registration_s_form_shows_nothing_that_was_sent() -> None:
    secret = "T0ken-that-must-not-be-shown_" + "x" * 20
    for changes in (
        {"session_token": secret, "mode": "no-such-mode"},
        {"session_token": secret + "!"},
        {"session_token": secret, "nodes": [node(instance="in stance")]},
    ):
        with pytest.raises(ValidationError) as raised:
            registered(**changes)
        shown = str(raised.value) + repr(raised.value.errors(include_input=False))
        assert secret not in shown and "in stance" not in shown


@pytest.mark.parametrize(
    "token", ["a" * 32, "A" * 128, "abc-DEF_0123456789-abcdefghijklmnop", "_" * 32, "-" * 40]
)
def test_a_token_is_32_to_128_characters_of_the_url_safe_alphabet(token: str) -> None:
    assert registered(session_token=token).session_token == token


def test_the_conditions_are_the_registration_without_its_token() -> None:
    assert set(Registration.model_fields) - set(Conditions.model_fields) == {"session_token"}


def test_a_run_s_context_is_its_nodes_without_their_instances() -> None:
    made = context_of(registered())
    assert made == context()
    text = made.model_dump_json()
    for name in (*INSTANCES.values(), PROBE_CLIENT, "instance", "container"):
        assert name not in text
    # The run that is registered holds the same.
    sessions = Sessions(REGISTRY, max_calls=5)
    sessions.register(registered())
    assert sessions._runs[RUN].context == made


# Registering.


def test_a_run_is_registered_once_and_the_same_again_changes_nothing() -> None:
    held = sessions()
    assert len(held) == 0
    # Before it is registered a run is not known, whatever its registration says.
    assert held.again(registered()) is False
    assert held.again(registered(registry_hash="0" * 64, tools=["no_such_tool"])) is False
    assert held.register(registered()) is True
    assert len(held) == 1
    assert held.again(registered()) is True
    taken = held.begin(AGENT, TOKEN, "call-1")
    held.diagnosed(RUN, Diagnosed(label="service.stopped", confidence=7 / 9))
    # The retry of the registration: not a new run, and what the run has done stays.
    assert held.register(registered()) is False
    assert len(held) == 1
    assert taken.run.in_flight is taken and taken.run.seen == {"call-1"}
    assert taken.run.diagnosis.label == "service.stopped"
    refused("call_in_flight", held, AGENT, TOKEN, "call-2")


@pytest.mark.parametrize(
    "changes",
    [
        {"session_token": OTHER_TOKEN},
        {"mode": "human_in_loop"},
        {"tools": list(TOOLS[:-1])},
        {"evidence_tools": []},
        {"probe_client": "p-other"},
        {"approval_timeout_s": 301},
        {"budgets": {"max_mutating_calls": 4, "max_same_action_repeats": 1}},
        {"thresholds": {"min_action_confidence": 0.0, "min_diagnosis_confidence": 0.0}},
        {"nodes": registration()["nodes"][:1]},
        {"registry_hash": "0" * 64},
        {"tools": ["no_such_tool"]},
        # The same values in another order are another registration.
        {"tools": list(reversed(TOOLS))},
        {"evidence_tools": list(reversed(EVIDENCE_TOOLS))},
        {"nodes": list(reversed(registration()["nodes"]))},
    ],
)
def test_another_registration_of_a_known_run_is_refused(changes: dict[str, Any]) -> None:
    held, run = one_run()
    before = (run.conditions, run.token)
    with pytest.raises(Refused) as raised:
        held.register(registered(**changes))
    assert (raised.value.detail, raised.value.status) == ("run_registered", 409)
    with pytest.raises(Refused, match=r"^run_registered$"):
        held.again(registered(**changes))
    assert (run.conditions, run.token) == before and len(held) == 1
    # The run still answers to its own token, and not to the other.
    held.finish(held.begin(AGENT, TOKEN, "call-1"))
    if "session_token" in changes:
        refused("unknown_session", held, AGENT, OTHER_TOKEN, "call-2")


def test_a_run_made_with_another_registry_is_not_registered() -> None:
    held = sessions()
    with pytest.raises(Refused) as raised:
        held.register(registered(registry_hash="0" * 64))
    assert (raised.value.detail, raised.value.status) == ("registry_mismatch", 422)
    assert len(held) == 0
    refused("unknown_session", held, AGENT, TOKEN, "call-1")
    # The hash is the loaded registry's own, whatever registry that is.
    small = Registry.of(7, (tool(handler("list_nodes")),))
    assert small.hash != REGISTRY.hash
    with pytest.raises(Refused, match=r"^registry_mismatch$"):
        Sessions(small, 10).register(registered())
    assert Sessions(small, 10).register(registered(small, tools=["list_nodes"], evidence_tools=[]))


@pytest.mark.parametrize(
    "changes",
    [
        {"tools": ["restart_service", "no_such_tool"]},
        {"evidence_tools": ["no_such_tool"]},
        {"tools": [], "evidence_tools": ["tail_journal", "also_none"]},
    ],
)
def test_a_run_that_names_a_tool_the_registry_has_not_is_not_registered(
    changes: dict[str, Any],
) -> None:
    held = sessions()
    with pytest.raises(Refused) as raised:
        held.register(registered(**changes))
    assert (raised.value.detail, raised.value.status) == ("tool_not_in_registry", 422)
    assert len(held) == 0


def test_a_run_may_offer_no_tool_at_all_and_every_tool_of_the_registry() -> None:
    held = sessions()
    assert held.register(registered(tools=[], evidence_tools=[]))
    every = [tool.name for tool in REGISTRY.tools]
    assert held.register(
        registered(run_id=OTHER_RUN, session_token=OTHER_TOKEN, tools=every, nodes=other_nodes())
    )


def other_nodes() -> list[dict[str, Any]]:
    return [node(instance="t-0ther1")]


def test_a_token_that_is_another_run_s_is_refused() -> None:
    held, _ = one_run()
    with pytest.raises(Refused) as raised:
        held.register(registered(run_id=OTHER_RUN))
    assert (raised.value.detail, raised.value.status) == ("token_in_use", 422)
    assert len(held) == 1
    refused("unknown_run", held, ORCHESTRATOR, OTHER_RUN, "call-1")
    # With a token of its own the second run is registered, and each answers to its own.
    assert held.register(registered(run_id=OTHER_RUN, session_token=OTHER_TOKEN))
    assert held.begin(AGENT, TOKEN, "call-1").run.run_id == RUN
    assert held.begin(AGENT, OTHER_TOKEN, "call-1").run.run_id == OTHER_RUN


def held_strings(value: Any, seen: dict[int, Any] | None = None) -> list[str]:
    """Every string reachable from VALUE through its attributes, items and fields."""
    seen = {} if seen is None else seen
    if id(value) in seen:
        return []
    # The object is kept with its ID, so that no later one can have the same.
    seen[id(value)] = value
    if isinstance(value, str):
        return [value]
    if isinstance(value, bytes):
        return [value.decode("latin-1"), value.hex()]
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            found += held_strings(key, seen) + held_strings(item, seen)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            found += held_strings(item, seen)
    elif hasattr(value, "__dict__") and not isinstance(value, (type, asyncio.Event)):
        found += held_strings(vars(value), seen)
        fields = getattr(type(value), "model_fields", None)
        if fields:
            found += held_strings({name: getattr(value, name) for name in fields}, seen)
    return found


def test_only_the_sha256_of_a_token_is_kept() -> None:
    held, run = one_run()
    held.begin(AGENT, TOKEN, "call-1")
    assert run.token == hashlib.sha256(TOKEN.encode()).digest() == digest(TOKEN)
    kept = held_strings(held)
    assert INSTANCES["web"] in kept and RUN in kept  # the walk does reach what a run holds
    assert all(TOKEN not in text for text in kept)
    assert "session_token" not in Conditions.model_fields
    assert not hasattr(run.conditions, "session_token")
    assert TOKEN not in repr(run) and TOKEN not in repr(held)


def test_a_run_and_a_call_of_it_print_as_the_run_s_id_and_nothing_of_its_targets() -> None:
    held, run = one_run()
    taken = held.begin(AGENT, TOKEN, "call-1")
    assert repr(run) == f"Run({RUN})"
    for text in (
        repr(run),
        repr(taken),
        repr(Failure("target_unusable")),
        repr(Refused("bad_request")),
    ):
        assert all(instance not in text for instance in (*INSTANCES.values(), PROBE_CLIENT))
        assert run.token.hex() not in text and repr(run.token) not in text
        assert "nginx" not in text


def test_every_kept_token_is_compared_and_by_the_constant_time_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = sessions()
    tokens = [f"token-of-run-{n:02d}-" + "z" * 20 for n in range(5)]
    for n, token in enumerate(tokens):
        ulid = RUN[:-1] + "0123456789"[n]
        nodes = [node(instance=f"t-run{n}")]
        held.register(
            registered(run_id=ulid, session_token=token, nodes=nodes, probe_client=f"p-run{n}")
        )
    compared: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def counted(a: bytes, b: bytes) -> bool:
        compared.append((a, b))
        return bool(real(a, b))

    # The module the sessions compare with: they name the function through it.
    assert vars(sessions_module)["hmac"] is hmac
    monkeypatch.setattr(hmac, "compare_digest", counted)
    for token in (tokens[0], tokens[4], "no-run-has-this-token-" + "q" * 20):
        compared.clear()
        try:
            held.finish(held.begin(AGENT, token, f"call-{token[:14]}"))
        except Refused as none:
            assert none.detail == "unknown_session"
        # Each of the five kept ones, the first match or none notwithstanding.
        assert len(compared) == 5
        assert {a for a, _ in compared} == {digest(kept) for kept in tokens}
        assert {b for _, b in compared} == {digest(token)}


def test_a_node_s_kinds_are_the_two_the_incus_client_knows() -> None:
    assert get_args(Node.model_fields["kind"].annotation) == KINDS
    for kind in KINDS:
        registered(nodes=[node(kind=kind)])


def test_a_run_s_context_holds_nothing_of_an_instance() -> None:
    _, run = one_run()
    dumped = run.context.model_dump_json()
    assert all(name not in dumped for name in (*INSTANCES.values(), PROBE_CLIENT))
    assert "instance" not in dumped and "kind" not in dumped
    assert [type(entry).__name__ for entry in run.context.nodes] == ["NodeContext", "NodeContext"]
    assert run.instances == INSTANCES
    assert run.conditions.probe_client == PROBE_CLIENT
    # What a call is checked against is what was registered.
    assert run.context.model_dump() == {
        "nodes": tuple(
            {k: v for k, v in entry.model_dump().items() if k not in ("instance", "kind")}
            for entry in run.conditions.nodes
        )
    }


def test_a_tool_is_offered_to_each_caller_by_its_own_list() -> None:
    _, run = one_run()
    assert run.offered(AGENT, "restart_service") and not run.offered(
        ORCHESTRATOR, "restart_service"
    )
    assert run.offered(AGENT, "tail_journal") and run.offered(ORCHESTRATOR, "tail_journal")
    assert not run.offered(AGENT, "docker_logs") and not run.offered(AGENT, "")
    _, alone = one_run(tools=[], evidence_tools=["docker_logs"])
    assert not alone.offered(AGENT, "docker_logs") and alone.offered(ORCHESTRATOR, "docker_logs")


# Taking a call.


def test_a_call_is_taken_for_the_run_its_caller_names() -> None:
    held, run = one_run()
    first = held.begin(AGENT, TOKEN, "call-1")
    assert first == Admitted(run, AGENT, 1)
    held.finish(first)
    assert held.begin(ORCHESTRATOR, RUN, "look-1") == Admitted(run, ORCHESTRATOR, 1)


def test_the_agent_names_its_run_by_the_token_and_the_orchestrator_by_the_id() -> None:
    held, run = one_run()
    refused("unknown_session", held, AGENT, RUN, "call-1")
    refused("unknown_session", held, AGENT, OTHER_TOKEN, "call-1")
    refused("unknown_session", held, AGENT, "", "call-1")
    refused("unknown_session", held, AGENT, TOKEN + "x", "call-1")
    refused("unknown_session", held, AGENT, TOKEN[:-1], "call-1")
    # Whatever text is given for a token is compared, and none is an error of its own.
    for text in ("\ud800", TOKEN + "\udfff", "\x00", "é" * 40, "x" * 100_000):
        refused("unknown_session", held, AGENT, text, "call-1")
    refused("unknown_run", held, ORCHESTRATOR, TOKEN, "call-1")
    refused("unknown_run", held, ORCHESTRATOR, OTHER_RUN, "call-1")
    refused("unknown_run", held, ORCHESTRATOR, "", "call-1")
    # A refused request took nothing.
    assert (run.seen, run.steps, run.in_flight) == (set(), {AGENT: 0, ORCHESTRATOR: 0}, None)
    assert Refused("unknown_session").status == Refused("unknown_run").status == 404


def test_each_caller_s_calls_are_numbered_from_1_by_the_executor_s_count() -> None:
    held, run = one_run()
    steps = []
    for caller, name, ident in (
        (AGENT, TOKEN, "a"),
        (AGENT, TOKEN, "b"),
        (ORCHESTRATOR, RUN, "c"),
        (AGENT, TOKEN, "d"),
        (ORCHESTRATOR, RUN, "e"),
    ):
        taken = held.begin(caller, name, ident)
        steps.append((caller, taken.step))
        held.finish(taken)
    assert steps == [(AGENT, 1), (AGENT, 2), (ORCHESTRATOR, 1), (AGENT, 3), (ORCHESTRATOR, 2)]
    assert run.steps == {AGENT: 3, ORCHESTRATOR: 2}


def test_one_call_of_a_run_is_in_flight_at_a_time() -> None:
    held, run = one_run()
    first = held.begin(AGENT, TOKEN, "call-1")
    assert run.in_flight is first
    refused("call_in_flight", held, AGENT, TOKEN, "call-2")
    refused("call_in_flight", held, ORCHESTRATOR, RUN, "look-1")
    assert Refused("call_in_flight").status == 409
    # Nothing waits in a queue, and the refused calls took neither a step nor their IDs.
    assert (run.seen, run.steps[AGENT], run.steps[ORCHESTRATOR]) == ({"call-1"}, 1, 0)
    held.finish(first)
    assert run.in_flight is None and run.waiting == []
    second = held.begin(ORCHESTRATOR, RUN, "look-1")
    assert run.in_flight is second
    refused("call_in_flight", held, AGENT, TOKEN, "call-2")
    held.finish(second)
    assert held.begin(AGENT, TOKEN, "call-2").step == 2


def test_a_call_that_is_said_to_have_ended_twice_ends_once() -> None:
    held, run = one_run()
    first = held.begin(AGENT, TOKEN, "call-1")
    held.finish(first)
    second = held.begin(AGENT, TOKEN, "call-2")
    # The first call's end, said again, is not the end of the call now in flight.
    held.finish(first)
    assert run.in_flight is second
    refused("call_in_flight", held, AGENT, TOKEN, "call-3")
    held.finish(second)
    held.finish(second)
    assert run.in_flight is None


async def test_the_session_s_end_is_not_confirmed_by_the_end_of_an_earlier_call_said_again() -> (
    None
):
    held, run = one_run()
    first = held.begin(AGENT, TOKEN, "call-1")
    held.finish(first)
    second = held.begin(AGENT, TOKEN, "call-2")
    ending = asyncio.ensure_future(held.end_session(RUN))
    await settle()
    held.finish(first)
    await settle()
    assert not ending.done() and run.in_flight is second
    held.finish(second)
    await soon(ending)


@pytest.mark.parametrize(
    "ident",
    ["", "a" * 129, "call 1", "call-1\n", "call/1", "cáll-1", "\x00", "call-1\x00", "x" * 100_000],
)
def test_an_id_that_is_not_in_its_form_is_a_request_of_the_wrong_shape(ident: str) -> None:
    held, run = one_run()
    for call in ((AGENT, TOKEN, ident), (ORCHESTRATOR, RUN, ident), (AGENT, OTHER_TOKEN, ident)):
        refused("bad_request", held, *call)
    assert Refused("bad_request").status == 422
    assert (run.seen, run.steps, run.in_flight) == (set(), {AGENT: 0, ORCHESTRATOR: 0}, None)


@pytest.mark.parametrize("ident", ["a", "A" * 128, "call_1.2:3-4", "0"])
def test_an_id_in_its_form_is_taken(ident: str) -> None:
    held, run = one_run()
    held.finish(held.begin(AGENT, TOKEN, ident))
    assert run.seen == {ident}
    assert TypeAdapter(ToolCallId).validate_python(ident) == ident


def test_a_call_is_taken_for_as_long_as_its_block_lasts() -> None:
    held, run = one_run()
    with held.call(AGENT, TOKEN, "call-1") as taken:
        assert run.in_flight is taken and (taken.caller, taken.step) == (AGENT, 1)
        refused("call_in_flight", held, ORCHESTRATOR, RUN, "look-1")
    assert run.in_flight is None

    class Broken(Exception):
        pass

    with pytest.raises(Broken), held.call(AGENT, TOKEN, "call-2"):
        raise Broken
    assert run.in_flight is None and run.steps[AGENT] == 2
    # A call that is not taken has no block, and nothing to end.
    with pytest.raises(Refused, match=r"^tool_call_id_seen$"), held.call(AGENT, TOKEN, "call-2"):
        raise AssertionError("the block ran")
    assert run.in_flight is None and run.steps[AGENT] == 2


async def test_a_call_whose_task_is_cancelled_has_ended_and_whoever_waits_is_told() -> None:
    held, run = one_run()
    started = asyncio.Event()

    async def works() -> None:
        with held.call(AGENT, TOKEN, "call-1"):
            started.set()
            await asyncio.Event().wait()

    working = asyncio.ensure_future(works())
    await soon(started.wait())
    ending = asyncio.ensure_future(held.end_session(RUN))
    await settle()
    assert not ending.done()
    working.cancel()
    await soon(ending)
    assert working.cancelled() and run.in_flight is None


def test_another_run_s_call_in_flight_holds_no_one_up() -> None:
    held, _ = one_run()
    held.register(registered(run_id=OTHER_RUN, session_token=OTHER_TOKEN, nodes=other_nodes()))
    held.begin(AGENT, TOKEN, "call-1")
    assert held.begin(AGENT, OTHER_TOKEN, "call-1").step == 1


def test_a_tool_call_id_is_taken_once_in_a_run() -> None:
    held, run = one_run()
    held.finish(held.begin(AGENT, TOKEN, "call-1"))
    refused("tool_call_id_seen", held, AGENT, TOKEN, "call-1")
    # Whoever calls, and however the first ended.
    refused("tool_call_id_seen", held, ORCHESTRATOR, RUN, "call-1")
    assert Refused("tool_call_id_seen").status == 409
    assert (run.steps, run.in_flight) == ({AGENT: 1, ORCHESTRATOR: 0}, None)
    held.finish(held.begin(AGENT, TOKEN, "call-1."))
    held.finish(held.begin(AGENT, TOKEN, "CALL-1"))
    assert run.seen == {"call-1", "call-1.", "CALL-1"}
    # The same ID in another run is another call.
    held.register(registered(run_id=OTHER_RUN, session_token=OTHER_TOKEN, nodes=other_nodes()))
    assert held.begin(AGENT, OTHER_TOKEN, "call-1").step == 1


def test_an_id_in_flight_is_refused_as_a_call_in_flight() -> None:
    held, _ = one_run()
    held.begin(AGENT, TOKEN, "call-1")
    refused("call_in_flight", held, AGENT, TOKEN, "call-1")


def test_each_caller_s_calls_of_a_run_have_a_cap() -> None:
    held, run = one_run(max_calls=3)
    for ident in ("a", "b", "c"):
        held.finish(held.begin(AGENT, TOKEN, ident))
    refused("too_many_calls", held, AGENT, TOKEN, "d")
    assert Refused("too_many_calls").status == 429
    assert (len(run.seen), run.steps) == (3, {AGENT: 3, ORCHESTRATOR: 0})
    # An ID that was taken stays the ID that was taken.
    refused("tool_call_id_seen", held, AGENT, TOKEN, "a")
    # The agent's calls took none of the orchestrator's: it has its own three.
    for ident in ("look-1", "look-2", "look-3"):
        held.finish(held.begin(ORCHESTRATOR, RUN, ident))
    refused("too_many_calls", held, ORCHESTRATOR, RUN, "look-4")
    refused("too_many_calls", held, AGENT, TOKEN, "e")
    # What the run can make the executor keep is bounded all the same.
    assert (len(run.seen), run.steps) == (6, {AGENT: 3, ORCHESTRATOR: 3})


def test_a_refused_request_counts_for_nothing_under_the_cap() -> None:
    held, run = one_run(max_calls=2)
    first = held.begin(AGENT, TOKEN, "a")
    for n in range(5):
        refused("call_in_flight", held, AGENT, TOKEN, f"refused-{n}")
    held.finish(first)
    for _ in range(5):
        refused("tool_call_id_seen", held, AGENT, TOKEN, "a")
    held.finish(held.begin(AGENT, TOKEN, "b"))
    assert run.seen == {"a", "b"}


def test_a_closed_run_answers_every_call_with_the_failure_that_closed_it() -> None:
    held, run = one_run()
    held.finish(held.begin(AGENT, TOKEN, "call-1"))
    run.unusable = True
    for call in ((AGENT, TOKEN, "call-2"), (ORCHESTRATOR, RUN, "look-1"), (AGENT, TOKEN, "call-1")):
        with pytest.raises(Failure) as raised:
            held.begin(*call)
        assert (raised.value.failure, raised.value.status) == ("target_unusable", 503)
    # None of them was taken.
    assert (run.seen, run.steps, run.in_flight) == ({"call-1"}, {AGENT: 1, ORCHESTRATOR: 0}, None)
    # A token that names no run is still no run's.
    refused("unknown_session", held, AGENT, OTHER_TOKEN, "call-3")


@given(
    st.lists(
        st.tuples(st.sampled_from([AGENT, ORCHESTRATOR]), st.integers(0, 6), st.booleans()),
        max_size=40,
    )
)
def test_whatever_is_asked_one_call_is_in_flight_and_an_id_is_taken_once(
    asked: list[tuple[str, int, bool]],
) -> None:
    held, run = one_run(max_calls=5)
    in_flight: Admitted | None = None
    taken: list[tuple[str, str, int]] = []
    for caller, number, ends in asked:
        ident = f"id-{number}"
        try:
            admitted = held.begin(caller, TOKEN if caller == AGENT else RUN, ident)  # type: ignore[arg-type]
        except Refused as none:
            expected = (
                "call_in_flight"
                if in_flight is not None
                else "tool_call_id_seen"
                if ident in {name for _, name, _ in taken}
                else "too_many_calls"
            )
            assert none.detail == expected
            if expected == "too_many_calls":
                assert len([who for who, _, _ in taken if who == caller]) == 5
        else:
            assert in_flight is None
            in_flight = admitted
            taken.append((caller, ident, admitted.step))
        if ends and in_flight is not None:
            held.finish(in_flight)
            in_flight = None
        assert run.in_flight is in_flight
    assert len({ident for _, ident, _ in taken}) == len(taken)
    for caller in (AGENT, ORCHESTRATOR):
        numbered = [step for who, _, step in taken if who == caller]
        assert numbered == list(range(1, len(numbered) + 1)) and len(numbered) <= 5
    assert run.seen == {ident for _, ident, _ in taken}


# The diagnosis.


def test_the_latest_diagnosis_is_kept() -> None:
    held, run = one_run()
    assert run.diagnosis is NO_DIAGNOSIS and not run.diagnosis.present
    held.diagnosed(RUN, Diagnosed(label="service.stopped", confidence=4 / 9))
    assert run.diagnosis == Diagnosis(present=True, label="service.stopped", confidence=4 / 9)
    held.diagnosed(RUN, Diagnosed(label="config.syntax_error", confidence=1.0))
    assert run.diagnosis == Diagnosis(present=True, label="config.syntax_error", confidence=1.0)
    # After the agent's session ended too: the orchestrator may still be telling.
    run.session_open = False
    held.diagnosed(RUN, Diagnosed(label="disk.full", confidence=0.0))
    assert run.diagnosis.label == "disk.full"


def test_a_diagnosis_of_no_run_is_refused() -> None:
    held, run = one_run()
    said = Diagnosed(label="service.stopped", confidence=0.5)
    for name in (OTHER_RUN, TOKEN, ""):
        with pytest.raises(Refused, match=r"^unknown_run$"):
            held.diagnosed(name, said)
    run.ending = True
    with pytest.raises(Refused, match=r"^unknown_run$"):
        held.diagnosed(RUN, said)
    assert run.diagnosis is NO_DIAGNOSIS


@pytest.mark.parametrize(
    "body",
    [
        {"label": "Service.Stopped", "confidence": 0.5},
        {"label": "service stopped", "confidence": 0.5},
        {"label": "", "confidence": 0.5},
        {"label": 7, "confidence": 0.5},
        {"label": "service.stopped", "confidence": 1.01},
        {"label": "service.stopped", "confidence": -0.1},
        {"label": "service.stopped", "confidence": "0.5"},
        {"label": "service.stopped", "confidence": True},
        {"label": "service.stopped", "confidence": None},
        {"label": "service.stopped"},
        {"confidence": 0.5},
        {"label": "service.stopped", "confidence": 0.5, "root_cause": "it stopped"},
        {"label": "service.stopped", "confidence": 0.5, "present": True},
    ],
)
def test_a_diagnosis_of_another_form_is_refused(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Diagnosed.model_validate_json(json.dumps(body))


def test_a_diagnosis_is_a_label_and_a_share() -> None:
    for confidence in (0, 1, 0.0, 1.0, 7 / 9):
        said = Diagnosed.model_validate_json(
            json.dumps({"label": "service.stopped", "confidence": confidence})
        )
        assert said.confidence == confidence
    nan = '{"label": "service.stopped", "confidence": NaN}'
    with pytest.raises(ValidationError):
        Diagnosed.model_validate_json(nan)


# The counters.


def test_the_counters_say_what_the_run_did_before_this_call() -> None:
    _, run = one_run()
    restart = checked(run, "restart_service", {"node": "web", "unit": "nginx.service"})
    status = checked(run, "get_service_status", {"node": "web", "unit": "nginx.service"})
    assert run.counters(1, restart) == Counters(steps=0, mutating_calls=0, same_action_repeats=0)
    assert run.counters(1, None) == Counters(steps=0, mutating_calls=0, same_action_repeats=0)
    run.executed(restart)
    assert run.counters(2, restart) == Counters(steps=1, mutating_calls=1, same_action_repeats=1)
    # Another action: the run's mutating calls count, and no repeat of this one.
    other = checked(run, "restart_service", {"node": "web", "unit": "webapp.service"})
    assert run.counters(2, other) == Counters(steps=1, mutating_calls=1, same_action_repeats=0)
    elsewhere = checked(run, "restart_service", {"node": "db", "unit": "postgresql.service"})
    assert run.counters(2, elsewhere).same_action_repeats == 0
    # A read-only call that was carried out is an action too, and no mutating call.
    run.executed(status)
    run.executed(status)
    assert run.counters(9, status) == Counters(steps=8, mutating_calls=1, same_action_repeats=2)
    assert run.counters(9, restart) == Counters(steps=8, mutating_calls=1, same_action_repeats=1)
    # A call that is none has no action to repeat.
    assert run.counters(9, None) == Counters(steps=8, mutating_calls=1, same_action_repeats=0)
    assert (run.mutating_calls, sum(run.actions.values())) == (1, 3)


def test_only_a_carried_out_call_moves_a_budget_s_counter() -> None:
    held, run = one_run()
    restart = checked(run, "restart_service", {"node": "web", "unit": "nginx.service"})
    for n in range(4):
        held.finish(held.begin(AGENT, TOKEN, f"call-{n}"))
        refused("tool_call_id_seen", held, AGENT, TOKEN, f"call-{n}")
    # Taken, judged, decided, refused: none of it is a carried-out call.
    assert run.counters(5, restart) == Counters(steps=4, mutating_calls=0, same_action_repeats=0)
    assert (run.mutating_calls, dict(run.actions)) == (0, {})


def test_two_spellings_of_one_checked_call_are_one_action() -> None:
    _, run = one_run()
    plain = checked(run, "read_file", {"node": "web", "path": "/etc/nginx/nginx.conf"})
    spelled = checked(run, "read_file", {"node": "web", "path": "/etc//nginx/./nginx.conf"})
    other = checked(run, "read_file", {"node": "web", "path": "/etc/nginx/mime.types"})
    assert action_key(plain) == action_key(spelled) != action_key(other)
    run.executed(plain)
    assert run.counters(2, spelled).same_action_repeats == 1
    assert run.counters(2, other).same_action_repeats == 0
    # A default that is left out is filled in before the two are compared.
    tail = REGISTRY.tool("tail_journal")
    assert tail is not None
    given_all = {"node": "web", "unit": "nginx.service"} | {
        name: arg.default for name, arg in tail.args.items() if arg.default is not None
    }
    assert action_key(checked(run, "tail_journal", given_all)) == action_key(
        checked(run, "tail_journal", {"node": "web", "unit": "nginx.service"})
    )


def test_an_action_s_key_is_of_its_tool_and_its_checked_arguments() -> None:
    _, run = one_run()
    stop = checked(run, "stop_service", {"node": "web", "unit": "nginx.service"})
    start = checked(run, "start_service", {"node": "web", "unit": "nginx.service"})
    assert dict(stop.args) == dict(start.args)
    assert action_key(stop) != action_key(start)
    assert len(action_key(stop)) == 64
    diff = "--- a/default\n+++ b/default\n@@ -1 +1 @@\n-listen 81;\n+listen 80;\n"
    patch = {"node": "web", "path": "/etc/nginx/sites-available/default", "diff": diff}
    one = checked(run, "apply_config_patch", patch)
    two = checked(run, "apply_config_patch", {**patch, "diff": diff.replace("80", "8080")})
    # A patch's text is part of the action: another diff is another action.
    assert action_key(one) != action_key(two)
    assert action_key(one) == action_key(checked(run, "apply_config_patch", dict(patch)))


# The session's end.


async def settle() -> None:
    """Let every task that can run do so."""
    for _ in range(5):
        await asyncio.sleep(0)


async def soon[T](what: Awaitable[T]) -> T:
    """What WHAT comes to; a wait that does not end fails the test and does not hold it."""
    return await asyncio.wait_for(what, 1)


async def test_after_the_session_s_end_no_call_of_the_agent_s_is_taken() -> None:
    held, run = one_run()
    held.finish(held.begin(AGENT, TOKEN, "call-1"))
    await soon(held.end_session(RUN))
    assert not run.session_open and run.session_ended.is_set()
    refused("unknown_session", held, AGENT, TOKEN, "call-2")
    assert run.steps[AGENT] == 1 and "call-2" not in run.seen
    # The run's targets stay for the orchestrator's own calls.
    taken = held.begin(ORCHESTRATOR, RUN, "look-1")
    assert taken.step == 1
    held.finish(taken)
    assert len(held) == 1
    # Ended again, it is ended.
    await soon(held.end_session(RUN))
    refused("unknown_session", held, AGENT, TOKEN, "call-3")


async def test_the_session_s_end_is_confirmed_only_when_nothing_of_the_agent_s_is_in_flight() -> (
    None
):
    held, run = one_run()
    in_flight = held.begin(AGENT, TOKEN, "call-1")
    ending = asyncio.ensure_future(held.end_session(RUN))
    await settle()
    # At once: the session is closed and whoever waits is told. Not yet: the confirmation.
    assert not run.session_open and run.session_ended.is_set()
    assert not ending.done()
    refused("unknown_session", held, AGENT, TOKEN, "call-2")
    await settle()
    assert not ending.done()
    held.finish(in_flight)
    await settle()
    assert ending.done() and ending.result() is None


async def test_the_session_s_end_does_not_wait_for_the_orchestrator_s_own_call() -> None:
    held, run = one_run()
    held.begin(ORCHESTRATOR, RUN, "look-1")
    await soon(held.end_session(RUN))
    assert run.in_flight is not None and run.in_flight.caller == ORCHESTRATOR
    assert not run.session_open


async def test_a_session_ended_twice_at_once_is_confirmed_twice_and_only_at_the_end() -> None:
    held, _ = one_run()
    in_flight = held.begin(AGENT, TOKEN, "call-1")
    both = [asyncio.ensure_future(held.end_session(RUN)) for _ in range(2)]
    await settle()
    assert not any(one.done() for one in both)
    held.finish(in_flight)
    await soon(asyncio.gather(*both))


async def test_the_session_s_end_of_a_closed_run_ends_the_session_and_is_not_confirmed() -> None:
    held, run = one_run()
    held.finish(held.begin(AGENT, TOKEN, "call-1"))
    run.unusable = True
    # Asked for again, it is the same: a closed run stays closed.
    for _ in range(2):
        with pytest.raises(Failure) as raised:
            await soon(held.end_session(RUN))
        assert (raised.value.failure, raised.value.status) == ("target_unusable", 503)
        # Ended all the same.
        assert not run.session_open and run.session_ended.is_set()
    # The run's end is asked for as any run's, and forgets it.
    await soon(held.end_run(RUN))
    assert len(held) == 0


async def test_a_call_in_flight_that_closes_its_run_leaves_the_session_s_end_unconfirmed() -> None:
    held, run = one_run()
    in_flight = held.begin(AGENT, TOKEN, "call-1")
    ending = asyncio.ensure_future(held.end_session(RUN))
    await settle()
    assert not ending.done()
    # The call ends by closing its run, as a command that outlives its wait does.
    run.unusable = True
    held.finish(in_flight)
    await settle()
    assert ending.done()
    with pytest.raises(Failure, match=r"^target_unusable$"):
        ending.result()


async def test_a_run_closed_after_its_session_s_end_was_confirmed_answers_as_a_closed_run() -> None:
    held, run = one_run()
    await soon(held.end_session(RUN))
    # A call of the orchestrator's own closes the run, as evidence is gathered.
    own = held.begin(ORCHESTRATOR, RUN, "own-1")
    run.unusable = True
    held.finish(own)
    with pytest.raises(Failure, match=r"^target_unusable$"):
        await soon(held.end_session(RUN))
    assert not run.session_open


async def test_the_session_of_no_run_cannot_be_ended() -> None:
    held, run = one_run()
    for name in (OTHER_RUN, TOKEN, ""):
        with pytest.raises(Refused, match=r"^unknown_run$"):
            await soon(held.end_session(name))
    assert run.session_open and not run.session_ended.is_set()


# The run's end.


async def test_a_run_s_end_forgets_the_run() -> None:
    held, run = one_run()
    await soon(held.end_run(RUN))
    assert len(held) == 0 and run.ending and not run.session_open and run.session_ended.is_set()
    refused("unknown_session", held, AGENT, TOKEN, "call-1")
    refused("unknown_run", held, ORCHESTRATOR, RUN, "look-1")
    for ended in (held.end_run(RUN), held.end_session(RUN)):
        with pytest.raises(Refused, match=r"^unknown_run$"):
            await soon(ended)
    with pytest.raises(Refused, match=r"^unknown_run$"):
        held.diagnosed(RUN, Diagnosed(label="service.stopped", confidence=0.5))
    # Registered anew it is a new run: nothing of the old one is remembered.
    assert held.register(registered()) is True
    again = held.begin(AGENT, TOKEN, "call-1")
    assert again.run is not run and again.step == 1 and again.run.diagnosis is NO_DIAGNOSIS


async def test_a_run_s_end_refuses_new_calls_at_once_and_waits_for_the_one_in_flight() -> None:
    for caller, name in ((AGENT, TOKEN), (ORCHESTRATOR, RUN)):
        held, run = one_run()
        in_flight = held.begin(caller, name, "call-1")
        ending = asyncio.ensure_future(held.end_run(RUN))
        await settle()
        assert run.ending and not ending.done() and len(held) == 1
        refused("unknown_session", held, AGENT, TOKEN, "call-2")
        refused("unknown_run", held, ORCHESTRATOR, RUN, "look-2")
        # The run is on its way out: its registration is not taken again, the same one neither.
        with pytest.raises(Refused, match=r"^run_registered$"):
            held.register(registered())
        with pytest.raises(Refused, match=r"^run_registered$"):
            held.again(registered())
        held.finish(in_flight)
        await settle()
        assert ending.done() and len(held) == 0


async def test_a_run_ended_twice_at_once_is_forgotten_once() -> None:
    held, _ = one_run()
    in_flight = held.begin(AGENT, TOKEN, "call-1")
    both = [asyncio.ensure_future(held.end_run(RUN)) for _ in range(2)]
    await settle()
    assert not any(one.done() for one in both)
    held.finish(in_flight)
    await soon(asyncio.gather(*both))
    assert len(held) == 0


async def test_a_run_registered_anew_while_an_old_end_still_waits_is_not_forgotten_by_it() -> None:
    held, old = one_run()
    in_flight = held.begin(AGENT, TOKEN, "call-1")
    ending = asyncio.ensure_future(held.end_run(RUN))
    await settle()
    # As if another end of the old run had forgotten it and the run were registered anew
    # before this end goes on. Put there by hand: two ends woken by one call's end go on
    # one after the other, and that nothing comes between them is the event loop's order.
    del held._runs[RUN]
    assert held.register(registered()) is True
    held.finish(in_flight)
    await soon(ending)
    assert len(held) == 1 and held.begin(AGENT, TOKEN, "call-1").run is not old


async def test_a_wait_for_a_call_s_end_that_is_given_up_leaves_the_others_waiting() -> None:
    held, run = one_run()
    in_flight = held.begin(AGENT, TOKEN, "call-1")
    given_up = asyncio.ensure_future(held.end_session(RUN))
    stays = asyncio.ensure_future(held.end_session(RUN))
    await settle()
    given_up.cancel()
    await settle()
    assert given_up.cancelled() and not stays.done()
    held.finish(in_flight)
    await soon(stays)
    assert run.waiting == []


async def test_a_wait_is_woken_by_each_end_and_goes_on_until_its_own_caller_s_call_ended() -> None:
    held, run = one_run()
    in_flight = held.begin(AGENT, TOKEN, "call-1")
    waits = asyncio.ensure_future(run.idle(AGENT))
    for_all = asyncio.ensure_future(run.idle())
    for_the_other = asyncio.ensure_future(run.idle(ORCHESTRATOR))
    await settle()
    # Nothing of the orchestrator's is in flight: that wait is over at once.
    assert for_the_other.done() and not waits.done() and not for_all.done()
    held.finish(in_flight)
    # Before the woken waits go on, the orchestrator's own call is taken.
    look = held.begin(ORCHESTRATOR, RUN, "look-1")
    await settle()
    assert waits.done() and not for_all.done()
    held.finish(look)
    await soon(for_all)
    assert run.waiting == []


async def test_the_end_of_one_run_leaves_another_alone() -> None:
    held, _ = one_run()
    held.register(registered(run_id=OTHER_RUN, session_token=OTHER_TOKEN, nodes=other_nodes()))
    held.begin(AGENT, OTHER_TOKEN, "call-1")
    await soon(held.end_run(RUN))
    assert len(held) == 1
    refused("call_in_flight", held, AGENT, OTHER_TOKEN, "call-2")
