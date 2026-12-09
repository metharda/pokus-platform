"""Two of the executor's guarantees, each held on every way a call can take.

Work in a target starts only under a permit. The executor's commands, its
helpers and its handlers reach a target through one Incus client, and here
that client is watched: each of its calls is checked as it starts, that the
run's call in flight has its permit, used. On every way a call can take
(allowed, approved, a helper's, denied by the policy or by a person, not
valid, of no tool, failed, after its session's end, approved too late) the
calls that reach the target are counted, and a way that runs nothing makes
none.

The policy fails closed. Every rule of the decision is asked of the lab's
OPA with a question of the executor's own making, and answers as its rule
says; a question the builder cannot make is refused before it is asked, and
an engine that does not answer is no permission.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from potka_ci import policy_page
from potka_executor.bundle import bundle_hash
from potka_executor.errors import Failure, Refused
from potka_executor.execute import InTarget
from potka_executor.opa import Opa, PolicyUnavailable
from potka_executor.policy import (
    NO_DIAGNOSIS,
    NOT_OFFERED,
    UNKNOWN_TOOL,
    Budgets,
    Counters,
    Diagnosis,
    Judged,
    Thresholds,
    policy_input,
)
from potka_executor.sessions import Diagnosed, Sessions
from potka_incus.inside import Ended
from potka_testing.contract import Database
from potka_testing.executor import CAP, COUNT, GRACE, Targets, carried, targets
from potka_testing.opa import BUNDLE, DECISION_PATH
from potka_testing.pipelines import Rig, rig
from potka_testing.registrations import INSTANCES, REGISTRY, RUN
from potka_testing.tool_context import context
from potka_tools.arguments import ArgumentError, check, check_meta

pytestmark = pytest.mark.anyio

WEB = INSTANCES["web"]
SITE = "/etc/nginx/sites-available/default"
OLD = "server {\n    listen 80;\n}\n"
DIFF = "@@ -2 +2 @@\n-    listen 80;\n+    listen 81;\n"
UNIT = {"node": "web", "unit": "nginx.service"}
META = {"rationale": "the unit is stopped", "expected_effect": "it runs", "action_confidence": 7}
WRONG = Diagnosed(label="config.syntax_error", confidence=8 / 9)
NGINX_T = ("nginx", "-t")
HASH = bundle_hash(BUNDLE)
CONTEXT = context()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Watch:
    """The executor's Incus client, each of whose calls is checked as it starts.

    Attributes:
        client: The client that is watched.
        sessions: The runs whose call in flight a call is checked against.
        seen: Each call that reached the client: its name and the
            instance it names.
        wrong: Each call that started without the permit of the call in
            flight, used: its name.
    """

    client: Any
    sessions: Sessions | None = None
    seen: list[tuple[str, str]] = field(default_factory=list)
    wrong: list[str] = field(default_factory=list)

    def __getattr__(self, name: str) -> Any:
        real = getattr(self.client, name)
        if not callable(real):
            return real

        def watched(*args: Any, **kwargs: Any) -> Any:
            assert self.sessions is not None
            run = self.sessions._runs[RUN]
            # The run keeps the call whose permit was used: it is the call in flight.
            if run.in_flight is None or run.worked is not run.in_flight:
                self.wrong.append(name)
                raise AssertionError(f"{name} without the permit of the call in flight")
            self.seen.append((name, str(args[0]) if args else ""))
            return real(*args, **kwargs)

        return watched


@pytest.fixture
def lab() -> Iterator[Targets]:
    with targets() as made:
        inside = made.fake.instance("bench", WEB).inside
        inside.mkdir("/etc/nginx/sites-available")
        inside.write(SITE, OLD.encode(), uid=0, gid=33, mode=0o640)
        yield made


def watched_rig(database: Database, opa_url: str, lab: Targets, **more: Any) -> tuple[Watch, Any]:
    watch = Watch(lab.client)
    commands = InTarget(watch, artifact_cap_bytes=CAP, count_limit_bytes=COUNT, grace_s=GRACE)
    budgets = {"max_mutating_calls": 10, "max_same_action_repeats": 10}
    made = rig(
        database, opa_url, commands=commands, handlers=carried(watch), budgets=budgets, **more
    )
    return watch, made


@pytest.fixture
async def watched(
    migrated_database: Database, opa_server: str, lab: Targets
) -> AsyncIterator[tuple[Rig, Watch]]:
    watch, made = watched_rig(migrated_database, opa_server, lab)
    async with made as ready:
        watch.sessions = ready.sessions
        ready.sessions.diagnosed(RUN, WRONG)
        yield ready, watch


def held(watch: Watch) -> None:
    """Nothing reached the target without the permit of the call in flight, used."""
    assert watch.wrong == []


async def asked_for_approval(
    made: Rig, call: Callable[[], Coroutine[Any, Any, Any]]
) -> asyncio.Future[Any]:
    """Make CALL, which needs an approval, and wait until it is asked for."""
    calling = asyncio.ensure_future(call())
    for _ in range(400):
        if made.fake.approvals or calling.done():
            break
        await asyncio.sleep(0.01)
    assert len(made.fake.approvals) == 1 and not calling.done()
    return calling


# Work in a target: under a permit, on every way a call can take.


async def test_an_allowed_call_works_in_its_target_under_its_permit(
    watched: tuple[Rig, Watch], lab: Targets
) -> None:
    made, watch = watched
    read = await asyncio.wait_for(made.agent("get_service_status", UNIT), 20)
    started = await asyncio.wait_for(made.agent("start_service", UNIT, META), 20)
    assert (read.status, started.status) == ("ok", "ok")
    # The read's command, the start's command and its check, each in the call's node.
    assert watch.seen == [("exec_capped", WEB)] * 3 and len(lab.ran()) == 3
    held(watch)


async def test_a_tool_on_a_path_asks_where_it_leads_and_acts_under_the_same_permit(
    watched: tuple[Rig, Watch], lab: Targets
) -> None:
    made, watch = watched
    read = await asyncio.wait_for(made.agent("read_file", {"node": "web", "path": SITE}), 20)
    assert read.status == "ok"
    # Where the path leads, then the file call there.
    assert watch.seen == [("exec_capped", WEB), ("read_file", WEB)]
    held(watch)


async def test_the_orchestrator_s_reads_work_under_their_permits_also_after_the_session(
    watched: tuple[Rig, Watch], lab: Targets
) -> None:
    made, watch = watched
    read = await asyncio.wait_for(made.orchestrator("get_service_status", UNIT), 20)
    assert (read.status, read.policy.reason) == ("ok", "read_only_for_orchestrator")
    await asyncio.wait_for(made.sessions.end_session(RUN), 10)
    after = await asyncio.wait_for(made.orchestrator("get_service_status", UNIT), 20)
    assert after.status == "ok"
    assert watch.seen == [("exec_capped", WEB)] * 2 and len(lab.ran()) == 2
    held(watch)


async def test_an_approved_call_works_in_its_target_under_its_permit_and_not_before(
    watched: tuple[Rig, Watch],
) -> None:
    made, watch = watched
    calling = await asked_for_approval(made, lambda: made.agent("restart_service", UNIT, META))
    # Decided and waited for: nothing has reached the target.
    assert watch.seen == []
    await made.fake.decide(made.fake.approvals[0]["tool_call"], "approved")
    result = await asyncio.wait_for(calling, 20)
    assert result.status == "ok" and watch.seen == [("exec_capped", WEB)] * 2
    held(watch)


@pytest.mark.parametrize(
    ("ends", "takes", "answer"),
    [
        (Ended(0, b"ok\n"), 0.0, None),
        (Ended(1, b"", f"bad: {SITE}\n".encode()), 0.0, "validation_failed"),
        # A check that reached its time limit: the file is put back, under the same permit.
        (Ended(124, b"", b""), 30.0, "validation_failed"),
    ],
)
async def test_a_handler_and_its_helpers_work_in_the_target_under_the_call_s_permit(
    watched: tuple[Rig, Watch], lab: Targets, ends: Ended, takes: float, answer: str | None
) -> None:
    made, watch = watched
    lab.ends[NGINX_T] = ends
    lab.takes[NGINX_T] = takes
    args = {"node": "web", "path": SITE, "diff": DIFF}
    calling = await asked_for_approval(made, lambda: made.agent("apply_config_patch", args, META))
    assert watch.seen == []
    await made.fake.decide(made.fake.approvals[0]["tool_call"], "approved")
    result = await asyncio.wait_for(calling, 20)
    assert (result.error.code if result.error else None) == answer
    names = [name for name, _ in watch.seen]
    # The path's question, the read, the write and the validator; the write back after a
    # check that failed.
    assert names[:4] == ["exec_capped", "read_file", "write_file", "exec_capped"]
    assert names[4:] == ([] if answer is None else ["write_file"])
    assert {instance for _, instance in watch.seen} == {WEB}
    assert made.run.unusable is False
    held(watch)


async def test_a_call_the_policy_denies_reaches_no_target(
    watched: tuple[Rig, Watch], lab: Targets
) -> None:
    made, watch = watched
    # A diagnosis the tool does not fit, and then none at all.
    made.sessions.diagnosed(RUN, Diagnosed(label="network.dns_failure", confidence=8 / 9))
    denied = await asyncio.wait_for(made.agent("start_service", UNIT, META), 20)
    made.run.diagnosis = NO_DIAGNOSIS
    undiagnosed = await asyncio.wait_for(made.agent("start_service", UNIT, META), 20)
    assert [(one.status, one.policy.reason) for one in (denied, undiagnosed)] == [
        ("denied", "action_inconsistent_with_diagnosis"),
        ("denied", "diagnosis_required_before_action"),
    ]
    assert watch.seen == [] and lab.ran() == [] and made.run.mutating_calls == 0
    held(watch)


@pytest.mark.parametrize("decision", ["denied", "timeout"])
async def test_a_call_a_person_does_not_approve_reaches_no_target(
    watched: tuple[Rig, Watch], lab: Targets, decision: str
) -> None:
    made, watch = watched
    calling = await asked_for_approval(made, lambda: made.agent("restart_service", UNIT, META))
    await made.fake.decide(made.fake.approvals[0]["tool_call"], decision)
    result = await asyncio.wait_for(calling, 20)
    assert (result.status, result.policy.reason) == ("denied", "denied_by_approval")
    assert watch.seen == [] and lab.ran() == []
    held(watch)


@pytest.mark.parametrize(
    ("tool", "args", "said"),
    [
        # Not valid: a path no rule passes, a node the run has not, an argument too many.
        ("read_file", {"node": "web", "path": "/etc/shadow"}, ("error", "path_not_allowed")),
        (
            "get_service_status",
            {"node": "nowhere", "unit": "nginx.service"},
            ("error", "unknown_node"),
        ),
        ("get_service_status", {**UNIT, "lines": 20, "more": 1}, ("error", "unknown_argument")),
        # Of no tool, and of one the run does not offer: the model is told the same.
        ("no_such_tool", {}, ("error", "unknown_tool")),
        ("docker_ps", {"node": "web"}, ("error", "unknown_tool")),
        # Forbidden.
        ("flush_firewall", {"node": "web"}, ("denied", "tool_forbidden")),
    ],
)
async def test_a_call_that_is_not_valid_or_of_no_tool_reaches_no_target(
    watched: tuple[Rig, Watch], lab: Targets, tool: str, args: dict[str, Any], said: Any
) -> None:
    made, watch = watched
    result = await asyncio.wait_for(made.agent(tool, args), 20)
    # The model's error, or the policy's denial: no status of a command, and no work's row.
    word = result.error.code if result.error is not None else result.policy.reason
    assert (result.status, word) == said and result.exit_code is None
    assert made.counts()[2] == 0 and watch.seen == [] and lab.ran() == []
    held(watch)


@pytest.mark.parametrize("engine", ["unreachable", "another-bundle"])
async def test_a_call_whose_decision_failed_reaches_no_target(
    migrated_database: Database, opa_server: str, lab: Targets, engine: str
) -> None:
    more: dict[str, Any] = {}
    url = opa_server
    if engine == "unreachable":
        url = "http://127.0.0.1:9"
    else:
        # The engine serves a bundle that is not the release's.
        more["release"] = "0" * 64
    watch, made = watched_rig(migrated_database, url, lab, **more)
    async with made as ready:
        watch.sessions = ready.sessions
        ready.sessions.diagnosed(RUN, WRONG)
        for tool, args, meta in (("get_service_status", UNIT, None), ("start_service", UNIT, META)):
            with pytest.raises(Failure) as raised:
                await asyncio.wait_for(ready.agent(tool, args, meta), 20)
            assert raised.value.failure == "policy_unavailable"
    assert watch.seen == []
    held(watch)


async def test_a_call_after_its_session_s_end_reaches_no_target(
    watched: tuple[Rig, Watch],
) -> None:
    made, watch = watched
    await asyncio.wait_for(made.sessions.end_session(RUN), 10)
    for tool, args, meta in (("get_service_status", UNIT, None), ("start_service", UNIT, META)):
        with pytest.raises(Refused) as refused:
            await asyncio.wait_for(made.agent(tool, args, meta), 20)
        assert refused.value.detail == "unknown_session"
    assert watch.seen == []
    held(watch)


async def test_an_approval_that_comes_after_the_session_s_end_reaches_no_target(
    watched: tuple[Rig, Watch],
) -> None:
    made, watch = watched
    calling = await asked_for_approval(made, lambda: made.agent("restart_service", UNIT, META))
    ending = asyncio.ensure_future(made.sessions.end_session(RUN))
    with pytest.raises(Refused):
        await asyncio.wait_for(calling, 20)
    await asyncio.wait_for(ending, 10)
    for _ in range(400):
        if made.fake.abandoned:
            break
        await asyncio.sleep(0.01)
    assert made.fake.abandoned
    # The approval comes now: it is no one's.
    await made.fake.decide(made.fake.approvals[0]["tool_call"], "approved")
    await asyncio.sleep(0.1)
    assert watch.seen == [] and made.run.mutating_calls == 0
    held(watch)


async def test_after_a_failure_that_closes_the_run_no_call_reaches_the_target(
    watched: tuple[Rig, Watch], lab: Targets
) -> None:
    made, watch = watched
    # ``timeout`` failed itself: the target is unusable.
    lab.ends["systemctl", "status"] = Ended(125, b"", b"timeout: failed\n")
    with pytest.raises(Failure) as failed:
        await asyncio.wait_for(made.agent("get_service_status", UNIT), 20)
    assert failed.value.failure == "target_unusable"
    assert made.run.unusable is True and len(watch.seen) == 1 and len(lab.ran()) == 1
    with pytest.raises(Failure) as closed:
        await asyncio.wait_for(made.agent("start_service", UNIT, META), 20)
    assert closed.value.failure == "target_unusable"
    assert len(watch.seen) == 1 and len(lab.ran()) == 1
    held(watch)


# The policy: every rule, asked with a question of the executor's making.


def valid(name: str, args: dict[str, Any], meta: dict[str, Any] | None = None) -> Judged:
    tool = REGISTRY.tool(name)
    assert tool is not None
    call = check(tool, args, CONTEXT)
    stated = None if meta is None else check_meta(tool, meta)
    return Judged(name=name, known=True, offered=True, call=call, meta=stated)


def refused(name: str, args: dict[str, Any]) -> Judged:
    tool = REGISTRY.tool(name)
    assert tool is not None
    with pytest.raises(ArgumentError) as error:
        check(tool, args, CONTEXT)
    return Judged(name=name, known=True, offered=True, error=error.value.code)


def question(judged: Judged, **other: Any) -> dict[str, Any]:
    given: dict[str, Any] = {
        "caller": "agent",
        "mode": "autonomous_low_risk",
        "budgets": Budgets(max_mutating_calls=5, max_same_action_repeats=2),
        "thresholds": Thresholds(min_action_confidence=0.6, min_diagnosis_confidence=0.5),
        "diagnosis": Diagnosis(present=True, label="service.stopped", confidence=0.9),
        "counters": Counters(steps=3, mutating_calls=0, same_action_repeats=0),
    }
    return policy_input(**{**given, **other}, judged=judged)


def start() -> Judged:
    return valid("start_service", UNIT, META)


def without(said: dict[str, Any], key: str) -> dict[str, Any]:
    """A question the builder made, without one of its facts: as another asker might send it."""
    return {name: value for name, value in said.items() if name != key}


def changed(said: dict[str, Any], key: str, value: str) -> dict[str, Any]:
    """A question the builder made, with one fact it never states: as another asker might."""
    return {**said, key: value}


EVERY_RULE: list[tuple[str, Callable[[], dict[str, Any]], str]] = [
    # A question without a fact a rule reads: the builder states every one, another asker
    # might not.
    ("input_not_understood", lambda: without(question(start()), "counters"), "deny"),
    (
        "tool_unknown",
        lambda: question(
            Judged(name="no_such_tool", known=False, offered=False, error=UNKNOWN_TOOL)
        ),
        "deny",
    ),
    (
        "tool_forbidden",
        lambda: question(
            Judged(name="flush_firewall", known=True, offered=False, error="forbidden")
        ),
        "deny",
    ),
    ("orchestrator_never_mutates", lambda: question(start(), caller="orchestrator"), "deny"),
    (
        "tool_not_offered",
        lambda: question(Judged(name="docker_ps", known=True, offered=False, error=NOT_OFFERED)),
        "deny",
    ),
    (
        "call_invalid",
        lambda: question(refused("read_file", {"node": "web", "path": "/etc/shadow"})),
        "deny",
    ),
    ("caller_unknown", lambda: changed(question(start()), "caller", "someone"), "deny"),
    (
        "evidence_profile",
        lambda: question(valid("list_failed_units", {"node": "db"}), caller="orchestrator"),
        "allow",
    ),
    ("read_only", lambda: question(valid("list_failed_units", {"node": "db"})), "allow"),
    ("diagnose_only", lambda: question(start(), mode="diagnose_only"), "deny"),
    ("recommend", lambda: question(start(), mode="recommend"), "deny"),
    ("mode_unknown", lambda: changed(question(start()), "mode", "anything_goes"), "deny"),
    ("diagnosis_required", lambda: question(start(), diagnosis=NO_DIAGNOSIS), "deny"),
    (
        "diagnosis_inconsistent",
        lambda: question(
            start(), diagnosis=Diagnosis(present=True, label="network.dns_failure", confidence=0.9)
        ),
        "deny",
    ),
    (
        "repeat_budget",
        lambda: question(
            start(), counters=Counters(steps=3, mutating_calls=0, same_action_repeats=3)
        ),
        "deny",
    ),
    (
        "mutating_budget",
        lambda: question(
            start(), counters=Counters(steps=3, mutating_calls=5, same_action_repeats=0)
        ),
        "deny",
    ),
    (
        "high_risk",
        lambda: question(
            valid("stop_service", UNIT, META),
            diagnosis=Diagnosis(present=True, label="resource.cpu_saturated", confidence=0.9),
        ),
        "require_approval",
    ),
    ("medium_risk", lambda: question(valid("restart_service", UNIT, META)), "require_approval"),
    ("low_risk_confident", lambda: question(start()), "allow"),
    (
        "low_risk_unsure",
        lambda: question(
            valid("start_service", UNIT, {**META, "action_confidence": 1}), mode="human_in_loop"
        ),
        "require_approval",
    ),
    (
        "low_risk_unsure_autonomous",
        lambda: question(valid("start_service", UNIT, {**META, "action_confidence": 1})),
        "deny",
    ),
]


@pytest.fixture(scope="module")
def engine(opa_server: str) -> Iterator[Opa]:
    client = Opa(opa_server, DECISION_PATH, HASH)
    yield client
    client.close()


def test_every_rule_of_the_decision_has_its_question_here_in_the_decision_s_order() -> None:
    rego = (BUNDLE / "potka" / "action.rego").read_text(encoding="utf-8")
    (decision,) = [rule for rule in policy_page.rules(rego) if rule.name == "verdict"]
    listed = [(answer.rule_id, answer.effect) for answer in policy_page.answers(decision)]
    assert [(rule_id, effect) for rule_id, _, effect in EVERY_RULE] == listed


@pytest.mark.parametrize(
    ("asked", "effect"),
    [pytest.param(asked, effect, id=rule_id) for rule_id, asked, effect in EVERY_RULE],
)
def test_every_rule_answers_a_question_of_the_executor_s_making_as_it_says(
    engine: Opa, request: pytest.FixtureRequest, asked: Callable[[], dict[str, Any]], effect: str
) -> None:
    rule_id = request.node.callspec.id
    decision = engine.decide(asked())
    assert (decision.effect, decision.rule_id, decision.bundle_hash) == (effect, rule_id, HASH)


@pytest.mark.parametrize(("key", "value"), [("caller", "someone"), ("mode", "anything_goes")])
def test_the_builder_makes_no_question_of_a_caller_or_a_mode_the_bundle_does_not_know(
    key: str, value: str
) -> None:
    with pytest.raises(ValueError, match=r"^not a caller or not a mode of the policy input$"):
        question(start(), **{key: value})


def test_the_builder_makes_no_question_of_an_action_that_does_not_say_how_sure_it_is() -> None:
    tool = REGISTRY.tool("start_service")
    assert tool is not None
    with pytest.raises(ValueError, match=r"^a mutating call says how sure it is"):
        Judged(name=tool.name, known=True, offered=True, call=check(tool, UNIT, CONTEXT))


def test_an_engine_that_does_not_answer_is_no_permission() -> None:
    silent = Opa("http://127.0.0.1:9", DECISION_PATH, HASH)
    try:
        with pytest.raises(PolicyUnavailable):
            silent.decide(question(start()))
    finally:
        silent.close()
