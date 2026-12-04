"""The executor's service: what each socket answers, to whom, and what a request can do."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import itertools
import json
import logging
import shutil
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, get_args

import httpx
import pytest
from fastapi.exceptions import RequestValidationError
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from potka_core.server import PEER
from potka_executor.app import AgentCall, Probe, Probed, read
from potka_executor.errors import Detail, Failure, Refused, Word
from potka_executor.handlers import nodes_text
from potka_executor.release import Release
from potka_executor.results import Result
from potka_executor.sessions import context_of
from potka_executor.settings import BODY_LIMIT
from potka_incus.inside import Ended
from potka_testing.contract import Database
from potka_testing.executor import AGENT, ORCHESTRATOR, OTHERS, Served, carried, served, targets
from potka_testing.opa import BUNDLE
from potka_testing.pipelines import MIGRATOR
from potka_testing.records import insert_run
from potka_testing.registrations import (
    INSTANCES,
    OTHER_RUN,
    OTHER_TOKEN,
    PROBE_CLIENT,
    REGISTRY,
    RUN,
    TOKEN,
    registered,
    registration,
)
from potka_testing.suites import (
    SESSION_ENDED,
    SESSION_ENDS,
    SESSION_OF_A_CLOSED_RUN,
    SESSION_OF_NO_RUN,
)

pytestmark = pytest.mark.anyio
TOOLS = (
    "list_nodes",
    "get_service_status",
    "http_probe",
    "start_service",
    "restart_service",
    "reboot",
)
"""What the run's agent is offered: a handler's tool, commands of each risk, a forbidden one."""
EVIDENCE = ("get_service_status", "list_nodes")
STATUS = {"node": "web", "unit": "nginx.service"}
PROBE = {"node": "web", "endpoint": "site"}
META = {"rationale": "the unit is stopped", "expected_effect": "it runs", "action_confidence": 7}
STOPPED = {"label": "service.stopped", "confidence": 8 / 9}
SENT = "S3cret of-the-caller"
"""A text of a caller's that no answer may repeat; in no form the executor gives back."""
BAD = (422, {"detail": "bad_request"})
WORDS = ("policy_unavailable", "database_unavailable", "incus_unavailable")
RUN_REQUESTS = (
    ("POST", "/targets"),
    ("PUT", f"/targets/{RUN}/diagnosis"),
    ("DELETE", f"/targets/{RUN}/session"),
    ("DELETE", f"/targets/{RUN}"),
)
"""What only the orchestrator's socket has."""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def service(migrated_database: Database, opa_server: str) -> AsyncIterator[Served]:
    """The service, its start's event taken, with no run registered."""
    async with served(migrated_database, opa_server) as ready:
        assert await ready.executor.started()
        yield ready


@pytest.fixture
async def run(service: Served) -> Served:
    """The service with the tests' run registered."""
    assert said(await service.api.post("/targets", content=target())) == (201, REGISTERED)
    return service


REGISTERED = {"status": "registered"}


def said(answer: httpx.Response) -> tuple[int, Any]:
    return answer.status_code, answer.json()


def target(**changes: Any) -> bytes:
    """The body of the run's registration, with CHANGES to its keys."""
    given = {"tools": list(TOOLS), "evidence_tools": list(EVIDENCE), **changes}
    return json.dumps(registration(**given)).encode()


def agent_call(
    tool: object,
    args: object,
    meta: object = None,
    *,
    ident: object = "call-1",
    token: object = TOKEN,
    **more: object,
) -> bytes:
    """The body of a call as the agent runner sends it."""
    call = {"session_token": token, "tool": tool, "args": args, "_meta": meta}
    return json.dumps({**call, "tool_call_id": ident, **more}).encode()


def own_call(tool: object, args: object, *, ident: object = "own-1", run_id: str = RUN) -> bytes:
    """The body of a call of the orchestrator's own."""
    return json.dumps(
        {"run_id": run_id, "tool": tool, "args": args, "tool_call_id": ident}
    ).encode()


async def until(reached: Callable[[], object]) -> None:
    for _ in range(600):
        if reached():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("not reached")


async def raw(
    app: Any, name: str, peer: object, messages: list[dict[str, Any]], **scope: Any
) -> tuple[int, bytes, int]:
    """Ask APP as a server's protocol does; the status, the body, and how many messages it took."""
    asked = {
        "type": "http",
        "method": "POST",
        "path": "/tool-calls",
        "raw_path": b"/tool-calls",
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "http_version": "1.1",
        "scheme": "http",
        "server": None,
        "client": None,
        "extensions": {} if peer is None else {PEER: (name, peer)},
        **scope,
    }
    left, sent = list(messages), []

    async def receive() -> dict[str, Any]:
        return left.pop(0) if left else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(asked, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, body, len(messages) - len(left)


# Its health and its readiness.


async def test_both_sockets_answer_the_health_and_a_service_with_all_it_needs_is_ready(
    service: Served,
) -> None:
    for asks in (service.agent, service.api):
        assert said(await asks.get("/healthz")) == (200, {"status": "ok"})
        assert said(await asks.get("/readyz")) == (200, {"status": "ready"})


def probes(*failing: str, where: list[int] | None = None) -> dict[Probed, Probe]:
    """A probe for each of the three sides; those of FAILING end with an error."""

    def probe(word: str) -> Probe:
        def asked() -> None:
            if where is not None:
                where.append(threading.get_ident())
            if word in failing:
                raise RuntimeError(SENT)

        return asked

    made: dict[Probed, Probe] = {
        "policy_unavailable": probe(WORDS[0]),
        "database_unavailable": probe(WORDS[1]),
        "incus_unavailable": probe(WORDS[2]),
    }
    return made


@pytest.mark.parametrize(
    ("failing", "reason"),
    [(WORDS, WORDS[0]), (WORDS[1:], WORDS[1]), (WORDS[2:], WORDS[2]), (WORDS[:1], WORDS[0])],
)
async def test_what_does_not_answer_is_the_reason_the_first_of_them_in_their_order(
    migrated_database: Database,
    opa_server: str,
    caplog: pytest.LogCaptureFixture,
    failing: tuple[str, ...],
    reason: str,
) -> None:
    async with served(migrated_database, opa_server, probes=probes(*failing)) as service:
        assert await service.executor.started()
        with caplog.at_level(logging.WARNING, logger="potka.exec.app"):
            answer = await service.agent.get("/readyz")
        assert said(answer) == (503, {"status": "not ready", "reason": reason})
        # The service is up all the same.
        assert said(await service.api.get("/healthz")) == (200, {"status": "ok"})
    # What the probe ended with is named by its kind, and nothing of it is told.
    assert [r.getMessage() for r in caplog.records] == [f"not ready: {reason} (RuntimeError)"]
    assert SENT not in answer.text


async def test_the_readiness_is_logged_when_it_is_another_and_not_at_every_look(
    migrated_database: Database, opa_server: str, caplog: pytest.LogCaptureFixture
) -> None:
    down = [True]

    def incus() -> None:
        if down[0]:
            raise RuntimeError(SENT)

    asked: dict[Probed, Probe] = {**probes(), "incus_unavailable": incus}
    async with served(migrated_database, opa_server, probes=asked) as service:
        assert await service.executor.started()
        with caplog.at_level(logging.INFO, logger="potka.exec.app"):
            for asks in (service.agent, service.api, service.agent):
                assert (await asks.get("/readyz")).status_code == 503
            down[0] = False
            for asks in (service.api, service.agent):
                assert (await asks.get("/readyz")).status_code == 200
            down[0] = True
            assert (await service.api.get("/readyz")).status_code == 503
    assert [r.getMessage() for r in caplog.records] == [
        "not ready: incus_unavailable (RuntimeError)",
        "ready",
        "not ready: incus_unavailable (RuntimeError)",
    ]


async def test_the_readiness_asks_each_side_at_once_in_a_thread_of_its_own(
    migrated_database: Database, opa_server: str
) -> None:
    where: list[int] = []
    together = threading.Barrier(3, timeout=5)

    def side() -> None:
        where.append(threading.get_ident())
        # Each waits for the two others: asked one after the other, none would come through.
        together.wait()

    asked: dict[Probed, Probe] = {
        "policy_unavailable": side,
        "database_unavailable": side,
        "incus_unavailable": side,
    }
    async with served(migrated_database, opa_server, probes=asked) as service:
        assert await service.executor.started()
        assert (await service.api.get("/readyz")).status_code == 200
    assert len(set(where)) == 3 and threading.get_ident() not in where


async def test_looks_that_come_while_one_is_out_take_its_answer(
    migrated_database: Database, opa_server: str
) -> None:
    asked: list[int] = []
    answer = threading.Event()

    def incus() -> None:
        asked.append(1)
        answer.wait(10)

    sides: dict[Probed, Probe] = {**probes(), "incus_unavailable": incus}
    try:
        async with served(migrated_database, opa_server, probes=sides) as service:
            assert await service.executor.started()
            looks = [
                asyncio.ensure_future(asks.get("/readyz"))
                for asks in (service.agent, service.api) * 4
            ]
            await until(lambda: asked)
            await asyncio.sleep(0.05)
            # One of those who wait goes away: the look goes on for the others.
            looks[0].cancel()
            await asyncio.sleep(0.05)
            assert len(asked) == 1 and not any(look.done() for look in looks[1:])
            answer.set()
            answers = await asyncio.gather(*looks, return_exceptions=True)
            assert isinstance(answers[0], asyncio.CancelledError)
            assert [said(one) for one in answers[1:]] == [(200, {"status": "ready"})] * 7  # type: ignore[arg-type]
            assert len(asked) == 1
            # A look after it asks anew.
            assert (await service.agent.get("/readyz")).status_code == 200 and len(asked) == 2
    finally:
        answer.set()


async def test_a_look_that_is_out_does_not_hold_the_stop(
    migrated_database: Database, opa_server: str
) -> None:
    asked: list[int] = []
    answer = threading.Event()

    def incus() -> None:
        asked.append(1)
        answer.wait(10)

    sides: dict[Probed, Probe] = {**probes(), "incus_unavailable": incus}
    try:
        async with served(migrated_database, opa_server, probes=sides) as service:
            assert await service.executor.started()
            look = asyncio.ensure_future(service.api.get("/readyz"))
            await until(lambda: asked)
            began = time.monotonic()
        assert time.monotonic() - began < 1.5
        with pytest.raises(asyncio.CancelledError):
            await look
    finally:
        answer.set()


# The start's event.


async def test_the_start_s_event_names_the_start_and_is_sent_no_more_once_it_is_taken(
    service: Served,
) -> None:
    assert service.started() == [{"boot": service.executor.boot, "fault": None}]
    assert (await service.api.get("/readyz")).status_code == 200
    assert (await service.api.post("/targets", content=target())).status_code == 201
    assert service.made.fake.requests.count(("POST", "/events")) == 1


async def test_no_run_is_registered_before_the_start_s_event_is_taken(
    migrated_database: Database, opa_server: str, caplog: pytest.LogCaptureFixture
) -> None:
    def refusing(fake: Any) -> None:
        fake.faults["event"] = (500, b"")

    async with served(migrated_database, opa_server, fake_first=refusing) as service:
        fake = service.made.fake
        # The start's own sending has ended: once, or twice with this asking.
        assert not await service.executor.started()
        sent = len(fake.requests)
        assert fake.requests == [("POST", "/events")] * sent and sent in (1, 2)
        with caplog.at_level(logging.WARNING, logger="potka.exec.app"):
            for asks in (service.api, service.agent):
                assert said(await asks.get("/readyz")) == (
                    503,
                    {"status": "not ready", "reason": "start_event_not_taken"},
                )
        assert said(await service.api.post("/targets", content=target())) == (
            503,
            {"failure": "events_unavailable"},
        )
        assert len(service.made.sessions) == 0 and service.started() == []
        # Sent again at each look and at the registration.
        assert fake.requests == [("POST", "/events")] * (sent + 3)
        del fake.faults["event"]
        assert said(await service.api.post("/targets", content=target())) == (201, REGISTERED)
        assert service.started() == [{"boot": service.executor.boot, "fault": None}]
        assert (await service.agent.get("/readyz")).status_code == 200
        assert fake.requests.count(("POST", "/events")) == sent + 4
    assert [r.getMessage() for r in caplog.records] == ["not ready: start_event_not_taken"]


async def test_looks_that_wait_while_the_start_s_event_is_sent_take_its_answer(
    migrated_database: Database, opa_server: str
) -> None:
    def silent(fake: Any) -> None:
        fake.faults["event"] = "silent"

    async with served(migrated_database, opa_server, fake_first=silent) as service:
        fake = service.made.fake
        await until(lambda: fake.requests)
        began = time.monotonic()
        looks = [service.api.get("/readyz"), service.agent.get("/readyz")] * 3
        looks.append(service.api.post("/targets", content=target()))
        answers = [said(answer) for answer in await asyncio.gather(*looks)]
        assert answers == [
            *[(503, {"status": "not ready", "reason": "start_event_not_taken"})] * 6,
            (503, {"failure": "events_unavailable"}),
        ]
        # They waited for the one answer that did not come, and none of them asked again.
        assert time.monotonic() - began < 3 and fake.requests == [("POST", "/events")]
        # Who asks when no other does is the one that sends it.
        fake.faults["event"] = (500, b"")
        assert (await service.api.get("/readyz")).status_code == 503
        assert fake.requests == [("POST", "/events")] * 2
        del fake.faults["event"]
        assert (await service.agent.get("/readyz")).status_code == 200
        assert fake.requests == [("POST", "/events")] * 3


async def test_a_start_s_event_that_says_a_bundle_s_fault_is_sent_again_at_a_look(
    migrated_database: Database, opa_server: str, tmp_path: Path
) -> None:
    def refusing(fake: Any) -> None:
        fake.faults["event"] = (500, b"")

    not_ready = (503, {"status": "not ready", "reason": "bundle_unreadable"})
    bundle = tmp_path / "none"
    async with served(migrated_database, opa_server, bundle=bundle, fake_first=refusing) as service:
        fake = service.made.fake
        assert not await service.executor.started()
        sent = len(fake.requests)
        assert said(await service.api.get("/readyz")) == not_ready
        assert service.started() == [] and len(fake.requests) == sent + 1
        del fake.faults["event"]
        assert said(await service.agent.get("/readyz")) == not_ready
        assert service.started() == [{"boot": service.executor.boot, "fault": "bundle_unreadable"}]
        # Once taken, it is sent no more.
        assert said(await service.api.get("/readyz")) == not_ready
        assert fake.requests == [("POST", "/events")] * (sent + 2)


async def test_a_start_s_event_that_gets_no_answer_does_not_hold_the_stop(
    migrated_database: Database, opa_server: str
) -> None:
    def silent(fake: Any) -> None:
        fake.faults["event"] = "silent"

    async with served(migrated_database, opa_server, fake_first=silent) as service:
        await until(lambda: service.made.fake.requests)
        began = time.monotonic()
    # The orchestrator's client waits two seconds for an answer.
    assert time.monotonic() - began < 1.5 and service.started() == []


# The release's bundle.


def changed(directory: Path) -> Path:
    """A copy of the release's bundle whose files are no longer what it states."""
    copy = directory / "policy"
    shutil.copytree(BUNDLE, copy)
    with (copy / "potka" / "action.rego").open("a", encoding="utf-8") as rules:
        rules.write("\n# changed\n")
    return copy


@pytest.mark.parametrize("fault", ["bundle_unreadable", "bundle_changed"])
async def test_a_bundle_that_is_none_to_act_on_leaves_the_service_up_not_ready_and_without_runs(
    migrated_database: Database,
    opa_server: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    fault: str,
) -> None:
    bundle = tmp_path / "none" if fault == "bundle_unreadable" else changed(tmp_path)
    with caplog.at_level(logging.ERROR, logger="potka.exec.app"):
        async with served(migrated_database, opa_server, bundle=bundle) as service:
            assert await service.executor.started()
            # The orchestrator is told with the start.
            assert service.started() == [{"boot": service.executor.boot, "fault": fault}]
            for asks in (service.agent, service.api):
                assert said(await asks.get("/healthz")) == (200, {"status": "ok"})
                assert said(await asks.get("/readyz")) == (
                    503,
                    {"status": "not ready", "reason": fault},
                )
            assert said(await service.api.post("/targets", content=target())) == (
                503,
                {"failure": "policy_unavailable"},
            )
            assert len(service.made.sessions) == 0
            assert service.failures() == [{"run_id": RUN, "failure": "policy_unavailable"}]
            call = agent_call("get_service_status", STATUS)
            assert said(await service.agent.post("/tool-calls", content=call)) == (
                404,
                {"detail": "unknown_session"},
            )
            assert service.made.counts() == (0, 0, 0)
    assert [r.getMessage() for r in caplog.records] == [
        f"no run will be registered: {fault}",
        "a run was not registered: policy_unavailable",
    ]


async def test_a_bundle_that_changed_since_the_start_stops_new_runs_and_no_run_that_is_registered(
    migrated_database: Database, opa_server: str, tmp_path: Path
) -> None:
    bundle = tmp_path / "policy"
    shutil.copytree(BUNDLE, bundle)
    async with served(migrated_database, opa_server, bundle=bundle) as service:
        assert await service.executor.started()
        assert said(await service.api.post("/targets", content=target())) == (201, REGISTERED)
        assert (await service.api.get("/readyz")).status_code == 200
        with (bundle / "potka" / "action.rego").open("a", encoding="utf-8") as rules:
            rules.write("\n# changed\n")
        assert said(await service.api.get("/readyz")) == (
            503,
            {"status": "not ready", "reason": "bundle_changed"},
        )
        other = target(run_id=OTHER_RUN, session_token=OTHER_TOKEN)
        assert said(await service.api.post("/targets", content=other)) == (
            503,
            {"failure": "policy_unavailable"},
        )
        assert len(service.made.sessions) == 1
        assert service.failures() == [{"run_id": OTHER_RUN, "failure": "policy_unavailable"}]
        # The run that is registered stays so: its registration again is answered as
        # before, and no one is told that it failed.
        assert said(await service.api.post("/targets", content=target())) == (200, REGISTERED)
        another = target(approval_timeout_s=301)
        assert said(await service.api.post("/targets", content=another)) == (
            409,
            {"detail": "run_registered"},
        )
        assert service.failures() == [{"run_id": OTHER_RUN, "failure": "policy_unavailable"}]
        # The run that is registered is decided by the bundle the engine serves, as before.
        call = agent_call("get_service_status", STATUS)
        assert (await service.agent.post("/tool-calls", content=call)).json()["status"] == "ok"


async def test_a_failure_s_event_that_is_not_taken_is_logged(
    migrated_database: Database,
    opa_server: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with served(migrated_database, opa_server, bundle=changed(tmp_path)) as service:
        assert await service.executor.started()
        service.made.fake.faults["event"] = (500, b"")
        caplog.clear()
        assert said(await service.api.post("/targets", content=target())) == (
            503,
            {"failure": "policy_unavailable"},
        )
        assert service.failures() == []
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
        "a run was not registered: policy_unavailable",
        "the event of the failure policy_unavailable was not taken",
    ]


async def test_the_bundle_s_files_are_read_again_at_every_registration_and_look_in_a_thread(
    service: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    where: list[int] = []
    verify = Release.verify

    def kept(self: Release) -> str:
        where.append(threading.get_ident())
        return verify(self)

    monkeypatch.setattr(Release, "verify", kept)
    assert (await service.api.post("/targets", content=target())).status_code == 201
    assert len(where) == 1
    # The same registration again is no new run and asks nothing anew.
    assert (await service.api.post("/targets", content=target())).status_code == 200
    assert len(where) == 1
    other = target(run_id=OTHER_RUN, session_token=OTHER_TOKEN)
    assert (await service.api.post("/targets", content=other)).status_code == 201
    assert len(where) == 2
    assert (await service.agent.get("/readyz")).status_code == 200
    assert len(where) == 3 and threading.get_ident() not in where


# A run's registration.


async def test_a_run_is_registered_once_and_its_registration_again_changes_nothing(
    service: Served,
) -> None:
    assert said(await service.api.post("/targets", content=target())) == (201, REGISTERED)
    assert said(await service.api.post("/targets", content=target())) == (200, REGISTERED)
    assert len(service.made.sessions) == 1
    another = target(approval_timeout_s=301)
    assert said(await service.api.post("/targets", content=another)) == (
        409,
        {"detail": "run_registered"},
    )
    # A run that is known is refused as that, whatever else its other registration lacks.
    for lacking in ({"tools": [*TOOLS, "apply_config_patch"]}, {"nodes": nodes_of(16385)}):
        assert said(await service.api.post("/targets", content=target(**lacking))) == (
            409,
            {"detail": "run_registered"},
        )
    taken = target(run_id=OTHER_RUN)
    assert said(await service.api.post("/targets", content=taken)) == (
        422,
        {"detail": "token_in_use"},
    )
    assert len(service.made.sessions) == 1 and service.made.run.conditions.approval_timeout_s == 300
    # A forbidden tool may be named: nothing carries it out, and the bundle denies it.
    assert "reboot" in service.made.run.conditions.tools


@pytest.mark.parametrize(
    ("changes", "detail"),
    [
        ({"registry_hash": "0" * 64}, "registry_mismatch"),
        ({"tools": ["no_such_tool"]}, "tool_not_in_registry"),
        ({"evidence_tools": ["no_such_tool"]}, "tool_not_in_registry"),
        ({"tools": [*TOOLS, "apply_config_patch"]}, "tool_not_carried_out"),
        ({"evidence_tools": ["read_file"]}, "tool_not_carried_out"),
        # Another registry's names say nothing of what this executor carries out.
        ({"registry_hash": "0" * 64, "tools": ["apply_config_patch"]}, "registry_mismatch"),
    ],
)
async def test_a_run_this_executor_could_not_serve_is_not_registered(
    service: Served, changes: dict[str, Any], detail: str
) -> None:
    for name in ("apply_config_patch", "read_file"):
        tool = REGISTRY.tool(name)
        assert tool is not None and not service.made.pipeline.carries_out(tool)
    answer = await service.api.post("/targets", content=target(**changes))
    assert said(answer) == (422, {"detail": detail})
    assert len(service.made.sessions) == 0 and service.failures() == []


def nodes_of(size: int) -> list[dict[str, Any]]:
    """The run's nodes, with services enough on one that ``list_nodes`` says SIZE bytes."""
    nodes: list[dict[str, Any]] = registration()["nodes"]

    def measured() -> int:
        return len(nodes_text(context_of(registered(nodes=nodes))))

    while measured() < size - 150:
        nodes[0]["services"].append(f"filler-{len(nodes[0]['services']):05}.service")
    nodes[0]["services"].append("x.service")
    nodes[0]["services"][-1] = "x" * (size - measured()) + "x.service"
    assert measured() == size
    return nodes


async def test_a_run_whose_nodes_the_tool_could_not_show_whole_is_not_registered(
    service: Served,
) -> None:
    told = REGISTRY.tool("list_nodes")
    assert told is not None and told.max_output_bytes == 16384
    large = nodes_of(told.max_output_bytes + 1)
    for changes in ({}, {"tools": ["get_service_status"]}):
        # Offered to the agent, or to the orchestrator alone.
        answer = await service.api.post("/targets", content=target(nodes=large, **changes))
        assert said(answer) == (422, {"detail": "nodes_too_large"})
    assert len(service.made.sessions) == 0
    # A run that offers the tool to no one has nothing to show.
    unasked = target(nodes=large, tools=["get_service_status"], evidence_tools=[])
    assert (await service.api.post("/targets", content=unasked)).status_code == 201
    assert (await service.api.delete(f"/targets/{RUN}")).status_code == 204
    # The most the tool shows is shown whole.
    whole = target(nodes=nodes_of(told.max_output_bytes))
    assert (await service.api.post("/targets", content=whole)).status_code == 201
    answer = await service.agent.post("/tool-calls", content=agent_call("list_nodes", {}))
    result = answer.json()
    assert (result["status"], result["truncated"]) == ("ok", False)
    assert len(result["stdout"].encode()) == told.max_output_bytes


# A request of the wrong shape.

NO_OBJECT = (
    b"",
    b"{",
    b"null",
    b"[]",
    b"{}",
    b'"text"',
    b"\xff\xfe",
    b'{"a": 1, "a": 1}',
)


def wrong(good: bytes, name: str) -> list[bytes]:
    """Bodies made from GOOD, each wrong in one thing; NAME is a key of GOOD that holds text."""
    whole: dict[str, Any] = json.loads(good)
    text = good.decode()
    once = json.dumps(whole[name])
    assert text.count(f'"{name}": {once}') == 1
    bodies = [json.dumps({**whole, "more": 1}).encode()]
    # What a call says of itself may be left out; every other key must be there.
    needed = [key for key in whole if key != "_meta"]
    bodies += [json.dumps({k: v for k, v in whole.items() if k != key}).encode() for key in needed]
    others: tuple[Any, ...] = (1, None, [], {}, True)
    bodies += [json.dumps({**whole, name: value}).encode() for value in others]
    # A key twice with the same value, which the model alone would read as one.
    bodies.append(text.replace(f'"{name}": {once}', f'"{name}": {once}, "{name}": {once}').encode())
    return bodies


def numbers(good: bytes, name: str) -> list[bytes]:
    """GOOD with what is no JSON, or none that can be held, in the place of the value of NAME."""
    whole: dict[str, Any] = json.loads(good)
    held = json.dumps(whole[name])
    text = good.decode()
    assert text.count(held) == 1
    values = ["NaN", "Infinity", "-Infinity", "1" * 5000, "[" * 100_000 + "]" * 100_000]
    values += ['{"a": {"b": 1, "b": 2}}', '[{"a": 1, "a": 1}]']
    return [text.replace(held, value).encode() for value in values]


async def test_a_request_of_the_wrong_shape_is_none_whatever_it_asks_for(run: Served) -> None:
    call = agent_call("get_service_status", STATUS, META)
    own = own_call("get_service_status", STATUS)
    diagnosis = json.dumps(STOPPED).encode()
    other = target(run_id=OTHER_RUN, session_token=OTHER_TOKEN)
    requests = [
        (run.agent, "POST", "/tool-calls", [*wrong(call, "session_token"), *numbers(call, "args")]),
        (run.agent, "POST", "/tool-calls", wrong(call, "tool_call_id")),
        (run.agent, "POST", "/tool-calls", numbers(call, "_meta")),
        (run.api, "POST", "/tool-calls", [*wrong(own, "run_id"), *numbers(own, "args")]),
        (run.api, "POST", "/targets", [*wrong(other, "session_token"), *numbers(other, "nodes")]),
        (run.api, "PUT", f"/targets/{RUN}/diagnosis", wrong(diagnosis, "label")),
    ]
    asked = 0
    for asks, method, path, bodies in requests:
        for body in (*NO_OBJECT, *bodies):
            answer = await asks.request(method, path, content=body)
            assert said(answer) == BAD, (path, body[:200])
            asked += 1
    assert asked > 120
    # Nothing was registered, kept or called for them.
    assert len(run.made.sessions) == 1 and run.made.run.diagnosis.present is False
    assert run.made.counts() == (0, 0, 0)


@pytest.mark.parametrize(
    "changes",
    [
        {"session_token": "short"},
        {"session_token": TOKEN + " "},
        {"run_id": "no-id"},
        {"nodes": []},
        {"tools": ["get_service_status", "get_service_status"]},
        {"tools": ["Not A Name"]},
        {"mode": "anything_goes"},
        {"approval_timeout_s": 0},
        {"approval_timeout_s": 300.0},
        {"probe_client": INSTANCES["web"]},
        {"probe_client": "../x"},
        {"thresholds": {"min_action_confidence": 2, "min_diagnosis_confidence": 0.5}},
        {"budgets": {"max_mutating_calls": -1, "max_same_action_repeats": 1}},
    ],
)
async def test_a_registration_whose_values_are_none_is_of_the_wrong_shape(
    service: Served, changes: dict[str, Any]
) -> None:
    assert said(await service.api.post("/targets", content=target(**changes))) == BAD
    assert len(service.made.sessions) == 0


def test_a_refused_body_carries_nothing_of_itself() -> None:
    for body in (b'{"session_token": "' + SENT.encode() + b'"}', b"{" + SENT.encode()):
        with pytest.raises(Refused) as refused:
            read(AgentCall, body)
        error = refused.value
        assert (error.detail, error.status, error.args) == ("bad_request", 422, ("bad_request",))
        assert error.__cause__ is None and error.__context__ is None
    call = read(AgentCall, agent_call("get_service_status", STATUS, META))
    assert (call.tool, call.args, call.meta) == ("get_service_status", STATUS, META)
    assert (call.session_token, call.tool_call_id) == (TOKEN, "call-1")


def padded(size: int) -> bytes:
    """A call whose body is SIZE bytes: an argument too many, which makes it no fitting call."""
    empty = agent_call("get_service_status", {**STATUS, "pad": ""})
    made = agent_call("get_service_status", {**STATUS, "pad": "x" * (size - len(empty))})
    assert len(made) == size
    return made


async def pieces(body: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(body), 65536):
        yield body[start : start + 65536]


async def test_a_body_is_read_to_its_limit_and_no_further(run: Served) -> None:
    assert BODY_LIMIT == 1024 * 1024
    large = padded(BODY_LIMIT + 1)
    # Stated, or sent in pieces with no length stated.
    assert said(await run.agent.post("/tool-calls", content=large)) == BAD
    assert said(await run.agent.post("/tool-calls", content=pieces(large))) == BAD
    assert run.made.counts() == (0, 0, 0)
    # A body that is said to be larger is not read at all.
    stated = [(b"content-length", str(BODY_LIMIT + 1).encode())]
    whole = [{"type": "http.request", "body": large, "more_body": False}]
    status, body, took = await raw(run.gate, "agent", AGENT, whole, headers=stated)
    assert (status, json.loads(body), took) == (*BAD, 0)
    # A length that is no number is none, nor is one of more digits than a size has.
    for length in (b"+5", b"-1", b"1e3", b"0x10", b"", b"\xb2", b"0" * 20 + b"5", b"9" * 5000):
        status, body, took = await raw(
            run.gate, "agent", AGENT, whole, headers=[(b"content-length", length)]
        )
        assert (status, json.loads(body), took) == (*BAD, 0), length
    # A body that says less than it sends is read to the limit, piece by piece.
    sent = [
        {"type": "http.request", "body": large[:BODY_LIMIT], "more_body": True},
        {"type": "http.request", "body": large[BODY_LIMIT:], "more_body": True},
        {"type": "http.request", "body": b"x", "more_body": False},
    ]
    for headers in ([], [(b"content-length", b"10")]):
        status, body, took = await raw(run.gate, "agent", AGENT, list(sent), headers=headers)
        assert (status, json.loads(body), took) == (*BAD, 2)
    assert run.made.counts() == (0, 0, 0)
    # The largest body that is read is a call like any other.
    largest: tuple[bytes | AsyncIterator[bytes], ...] = (
        padded(BODY_LIMIT),
        pieces(padded(BODY_LIMIT)),
    )
    for number, content in enumerate(largest):
        answer = await run.agent.post("/tool-calls", content=content)
        assert answer.status_code == 200 and answer.json()["error"]["code"] == "unknown_argument"
        assert run.made.counts() == (number + 1, number + 1, 0)
        run.made.run.seen.clear()
    # A length of as many digits as a size may have is read as the number it is.
    call = agent_call("get_service_status", STATUS, ident="stated")
    stated = [(b"content-length", str(len(call)).zfill(20).encode())]
    whole = [{"type": "http.request", "body": call, "more_body": False}]
    status, body, took = await raw(run.gate, "agent", AGENT, whole, headers=stated)
    assert (status, json.loads(body)["status"], took) == (200, "ok", 1)


async def test_a_caller_that_goes_away_before_its_body_is_whole_has_asked_nothing(
    run: Served,
) -> None:
    # What came is a whole call, and more was to come: it is not taken for the request.
    call = agent_call("get_service_status", STATUS)
    sent = [{"type": "http.request", "body": call, "more_body": True}]
    status, body, took = await raw(run.gate, "agent", AGENT, sent)
    assert (status, json.loads(body), took) == (*BAD, 1)
    # The same from its first piece on.
    status, body, took = await raw(run.gate, "agent", AGENT, [])
    assert (status, json.loads(body)) == BAD
    assert run.made.counts() == (0, 0, 0)


# A call.


async def test_a_call_s_result_is_answered_as_it_is(run: Served) -> None:
    call = agent_call("get_service_status", STATUS)
    answer = await run.agent.post("/tool-calls", content=call)
    assert answer.status_code == 200 and answer.headers["content-type"] == "application/json"
    result = answer.json()
    assert result == {
        "status": "ok",
        "exit_code": 0,
        "stdout": "active\n",
        "stderr": "",
        "truncated": False,
        "post_check": None,
        "duration_ms": result["duration_ms"],
        "policy": {"effect": "allow", "reason": "read_only"},
        "error": None,
    }
    assert Result.model_validate_json(answer.content, strict=True).status == "ok"
    ((command, instance),) = run.made.runner.started
    assert instance == INSTANCES["web"] and command.argv[-1] == "nginx.service"
    (row,) = run.made.rows("tool_calls")
    assert (row["run_id"], row["caller"], row["tool"]) == (RUN, "agent", "get_service_status")
    assert run.made.counts() == (1, 1, 1)


async def test_the_orchestrator_s_own_call_names_its_run_and_a_handler_s_work_is_an_execution(
    run: Served,
) -> None:
    answer = await run.api.post("/tool-calls", content=own_call("list_nodes", {}))
    assert answer.status_code == 200
    result = answer.json()
    assert (result["status"], result["policy"]) == (
        "ok",
        {"effect": "allow", "reason": "read_only_for_orchestrator"},
    )
    assert result["stdout"].encode() == nodes_text(run.made.run.context)
    assert json.loads(result["stdout"])["nodes"][0]["alias"] == "web"
    (row,) = run.made.rows("tool_calls")
    assert (row["run_id"], row["caller"], row["tool"]) == (RUN, "orchestrator", "list_nodes")
    # The handler was started under a permit, and what it did is a row like a command's.
    assert len(run.made.handled) == 1 and run.made.counts() == (1, 1, 1)
    assert run.made.runner.started == []
    (done,) = run.made.rows("executions")
    assert (done["argv"], done["status"], done["exit_code"]) == ([], "ok", None)
    assert sum(run.made.run.actions.values()) == 1 and run.made.run.mutating_calls == 0
    # The agent's call of the same tool is another caller's, counted by itself.
    answer = await run.agent.post("/tool-calls", content=agent_call("list_nodes", {}))
    assert answer.json()["stdout"] == result["stdout"]
    assert [row["caller"] for row in run.made.rows("tool_calls")] == ["orchestrator", "agent"]
    assert [row["step"] for row in run.made.rows("tool_calls")] == [1, 1]


async def test_what_a_model_got_wrong_is_a_call_with_a_result_and_what_a_runner_got_wrong_is_none(
    run: Served,
) -> None:
    mistakes = [
        (17, STATUS, None),
        (None, None, None),
        (["get_service_status"], {}, None),
        ("no_such_tool", {}, None),
        ("get_service_status", "text", None),
        ("get_service_status", [1, {"a": []}], [1.5, True]),
        ("get_service_status", {**STATUS, "unit": 5}, None),
        ("restart_service", STATUS, {**META, "action_confidence": "high"}),
        ("restart_service", STATUS, None),
        ("reboot", {"node": "web"}, META),
    ]
    for number, (tool, args, meta) in enumerate(mistakes):
        call = agent_call(tool, args, meta, ident=f"call-{number}")
        answer = await run.agent.post("/tool-calls", content=call)
        assert answer.status_code == 200, call
        result = Result.model_validate_json(answer.content, strict=True)
        # A forbidden tool is denied and not checked; every other mistake has its code.
        assert (result.status, result.error is None) == (
            ("denied", True) if tool == "reboot" else ("error", False)
        )
    # A number that JSON has and nothing holds exactly is a model's mistake like the others.
    huge = agent_call("get_service_status", STATUS, ident="huge").replace(
        json.dumps(STATUS).encode(), b'{"node": "web", "unit": 1e999}'
    )
    assert b"1e999" in huge
    assert (await run.agent.post("/tool-calls", content=huge)).json()["status"] == "error"
    count = len(mistakes) + 1
    long = b"9" * 4000
    for number, (tool, old, new) in enumerate(
        [
            ("restart_service", b'"action_confidence": 7', b'"action_confidence": 1e999'),
            ("restart_service", b'"action_confidence": 7', b'"action_confidence": ' + long),
            ("get_service_status", b'"unit": "nginx.service"', b'"unit": ' + long),
            ("get_service_status", b'"tool": "get_service_status"', b'"tool": 1e999'),
            ("get_service_status", b'"tool": "get_service_status"', b'"tool": ' + long),
        ]
    ):
        call = agent_call(tool, STATUS, META, ident=f"number-{number}")
        assert call.count(old) == 1
        answer = await run.agent.post("/tool-calls", content=call.replace(old, new))
        assert answer.status_code == 200 and answer.json()["status"] == "error", (old, new)
        count += 1
    assert run.made.counts() == (count, count, 0) and run.made.runner.started == []
    # What a call says of itself may be left out, and is then nothing.
    bare = {k: v for k, v in json.loads(agent_call("list_nodes", {}, ident="bare")).items()}
    assert bare.pop("_meta") is None
    answer = await run.agent.post("/tool-calls", content=json.dumps(bare).encode())
    assert answer.json()["status"] == "ok"
    run.made.handled.clear()
    count += 1
    good = json.loads(agent_call("get_service_status", STATUS))
    for change in (
        {"tool_call_id": "an id"},
        {"tool_call_id": ""},
        {"tool_call_id": "x" * 129},
        {"tool_call_id": 5},
        {"session_token": 5},
        {"session_token": None},
    ):
        body = json.dumps({**good, **change}).encode()
        assert said(await run.agent.post("/tool-calls", content=body)) == BAD
    for key in ("tool", "args", "tool_call_id", "session_token"):
        body = json.dumps({k: v for k, v in good.items() if k != key}).encode()
        assert said(await run.agent.post("/tool-calls", content=body)) == BAD
    assert run.made.counts() == (count, count, 1)


async def test_who_calls_is_the_socket_and_nothing_in_a_request_says_otherwise(run: Served) -> None:
    call, own = agent_call("http_probe", PROBE), own_call("http_probe", PROBE)
    # Each socket reads its own caller's request and no other's.
    assert said(await run.api.post("/tool-calls", content=call)) == BAD
    assert said(await run.agent.post("/tool-calls", content=own)) == BAD
    for more in ({"caller": "orchestrator"}, {"run_id": RUN}):
        named = agent_call("http_probe", PROBE, **more)
        assert said(await run.agent.post("/tool-calls", content=named)) == BAD
    with_meta = json.dumps({**json.loads(own), "_meta": META}).encode()
    assert said(await run.api.post("/tool-calls", content=with_meta)) == BAD
    # A run's ID is no token, and a token no run's ID.
    as_token = agent_call("http_probe", PROBE, token=RUN + "A" * 6)
    assert said(await run.agent.post("/tool-calls", content=as_token)) == (
        404,
        {"detail": "unknown_session"},
    )
    as_run = own_call("http_probe", PROBE, run_id=TOKEN)
    assert said(await run.api.post("/tool-calls", content=as_run)) == (
        404,
        {"detail": "unknown_run"},
    )
    assert run.made.counts() == (0, 0, 0)
    # The same call is the agent's on one socket and the orchestrator's on the other: the
    # tool is offered to the agent alone.
    theirs = (await run.agent.post("/tool-calls", content=call)).json()
    ours = (await run.api.post("/tool-calls", content=own)).json()
    assert (theirs["status"], theirs["policy"]["reason"]) == ("ok", "read_only")
    assert (ours["status"], ours["error"]["code"], ours["policy"]) == (
        "error",
        "unknown_tool",
        {"effect": "deny", "reason": "tool_not_offered"},
    )
    assert [row["caller"] for row in run.made.rows("tool_calls")] == ["agent", "orchestrator"]
    ((_, instance),) = run.made.runner.started
    assert instance == PROBE_CLIENT


async def test_the_agent_s_socket_has_none_of_a_run_s_requests(run: Served) -> None:
    bodies = {"POST": target(run_id=OTHER_RUN, session_token=OTHER_TOKEN), "PUT": b"{}"}
    for method, path in RUN_REQUESTS:
        answer = await run.agent.request(method, path, content=bodies.get(method, b""))
        assert said(answer) == (404, {"detail": "not_found"}), path
    assert len(run.made.sessions) == 1 and run.made.run.session_open
    assert run.made.run.ending is False and run.made.run.diagnosis.present is False


async def test_a_call_while_another_is_in_flight_and_an_id_twice_are_refused(run: Served) -> None:
    run.made.runner.hold = asyncio.Event()
    call = agent_call("get_service_status", STATUS)
    first = asyncio.ensure_future(run.agent.post("/tool-calls", content=call))
    await until(lambda: run.made.runner.started)
    second = agent_call("get_service_status", STATUS, ident="call-2")
    for asks, body in ((run.agent, second), (run.api, own_call("list_nodes", {}))):
        assert said(await asks.post("/tool-calls", content=body)) == (
            409,
            {"detail": "call_in_flight"},
        )
    run.made.runner.hold.set()
    assert (await asyncio.wait_for(first, 10)).json()["status"] == "ok"
    assert said(await run.agent.post("/tool-calls", content=call)) == (
        409,
        {"detail": "tool_call_id_seen"},
    )
    assert run.made.counts() == (1, 1, 1)


async def test_more_calls_than_a_caller_may_make_are_refused(run: Served) -> None:
    run.made.run.steps["agent"] = 50
    call = agent_call("get_service_status", STATUS)
    assert said(await run.agent.post("/tool-calls", content=call)) == (
        429,
        {"detail": "too_many_calls"},
    )
    # The orchestrator's calls are counted by themselves.
    assert (await run.api.post("/tool-calls", content=own_call("list_nodes", {}))).is_success
    assert run.made.counts() == (1, 1, 1)


# A run's diagnosis, and its two ends.


async def test_a_run_s_diagnosis_is_kept_and_decides_what_follows(run: Served) -> None:
    async def start(ident: str) -> Any:
        call = agent_call("start_service", STATUS, META, ident=ident)
        return (await run.agent.post("/tool-calls", content=call)).json()

    before = await start("call-1")
    assert (before["status"], before["policy"]) == (
        "denied",
        {"effect": "deny", "reason": "diagnosis_required_before_action"},
    )
    answer = await run.api.put(f"/targets/{RUN}/diagnosis", content=json.dumps(STOPPED))
    assert (answer.status_code, answer.content) == (204, b"")
    after = await start("call-2")
    assert (after["status"], after["policy"]["effect"]) == ("ok", "allow")
    assert run.made.run.mutating_calls == 1
    # A diagnosis of the wrong shape, or of no run, changes nothing.
    for body in (b'{"label": "service.stopped"}', b'{"label": "disk.full", "confidence": 1.5}'):
        assert said(await run.api.put(f"/targets/{RUN}/diagnosis", content=body)) == BAD
    unknown = await run.api.put(f"/targets/{OTHER_RUN}/diagnosis", content=json.dumps(STOPPED))
    assert said(unknown) == (404, {"detail": "unknown_run"})
    assert run.made.run.diagnosis.label == "service.stopped"


async def approval(run: Served) -> asyncio.Future[httpx.Response]:
    """A call of the agent's that waits for its approval."""
    await run.api.put(f"/targets/{RUN}/diagnosis", content=json.dumps(STOPPED))
    call = agent_call("restart_service", STATUS, META)
    calling = asyncio.ensure_future(run.agent.post("/tool-calls", content=call))
    await until(lambda: run.made.fake.approvals or calling.done())
    assert not calling.done()
    return calling


async def test_the_session_s_end_ends_a_call_that_waits_for_its_approval_and_is_confirmed_after_it(
    run: Served,
) -> None:
    calling = await approval(run)
    ending = asyncio.ensure_future(run.api.delete(f"/targets/{RUN}/session"))
    assert said(await asyncio.wait_for(calling, 10)) == (404, {"detail": "unknown_session"})
    answer = await asyncio.wait_for(ending, 10)
    assert (answer.status_code, answer.content) == (204, b"")
    assert run.made.runner.started == [] and run.made.counts() == (1, 1, 0)
    # An approval that comes now is no one's.
    await run.made.fake.decide(run.made.fake.approvals[0]["tool_call"], "approved")
    await asyncio.sleep(0.05)
    assert run.made.runner.started == []
    # The agent calls no more; the orchestrator does, until the run ends.
    call = agent_call("get_service_status", STATUS, ident="call-2")
    assert said(await run.agent.post("/tool-calls", content=call)) == (
        404,
        {"detail": "unknown_session"},
    )
    own = own_call("get_service_status", STATUS)
    assert (await run.api.post("/tool-calls", content=own)).json()["status"] == "ok"
    # Ended again, it is ended; and no run has no session.
    assert (await run.api.delete(f"/targets/{RUN}/session")).status_code == 204
    assert said(await run.api.delete(f"/targets/{OTHER_RUN}/session")) == (
        404,
        {"detail": "unknown_run"},
    )


async def test_the_session_s_end_is_confirmed_only_when_the_agent_s_command_has_ended(
    run: Served,
) -> None:
    run.made.runner.hold = asyncio.Event()
    call = agent_call("get_service_status", STATUS)
    calling = asyncio.ensure_future(run.agent.post("/tool-calls", content=call))
    await until(lambda: run.made.runner.started)
    ending = asyncio.ensure_future(run.api.delete(f"/targets/{RUN}/session"))
    await asyncio.sleep(0.1)
    assert not ending.done() and not calling.done()
    run.made.runner.hold.set()
    assert (await asyncio.wait_for(calling, 10)).json()["status"] == "ok"
    assert (await asyncio.wait_for(ending, 10)).status_code == 204
    assert run.made.counts() == (1, 1, 1)


async def test_the_run_s_end_waits_for_its_call_and_forgets_the_run(run: Served) -> None:
    run.made.runner.hold = asyncio.Event()
    own = own_call("get_service_status", STATUS)
    calling = asyncio.ensure_future(run.api.post("/tool-calls", content=own))
    await until(lambda: run.made.runner.started)
    ending = asyncio.ensure_future(run.api.delete(f"/targets/{RUN}"))
    await asyncio.sleep(0.1)
    assert not ending.done() and not calling.done()
    # From its first moment the run takes nothing new.
    call = agent_call("get_service_status", STATUS)
    assert said(await run.agent.post("/tool-calls", content=call)) == (
        404,
        {"detail": "unknown_session"},
    )
    again = own_call("list_nodes", {}, ident="own-2")
    assert said(await run.api.post("/tool-calls", content=again)) == (
        404,
        {"detail": "unknown_run"},
    )
    stated = await run.api.put(f"/targets/{RUN}/diagnosis", content=json.dumps(STOPPED))
    assert said(stated) == (404, {"detail": "unknown_run"})
    assert said(await run.api.post("/targets", content=target())) == (
        409,
        {"detail": "run_registered"},
    )
    run.made.runner.hold.set()
    assert (await asyncio.wait_for(calling, 10)).json()["status"] == "ok"
    answer = await asyncio.wait_for(ending, 10)
    assert (answer.status_code, answer.content) == (204, b"")
    assert len(run.made.sessions) == 0 and run.made.counts() == (1, 1, 1)
    for path in (f"/targets/{RUN}", f"/targets/{RUN}/session"):
        assert said(await run.api.delete(path)) == (404, {"detail": "unknown_run"})
    assert said(await run.agent.post("/tool-calls", content=call)) == (
        404,
        {"detail": "unknown_session"},
    )
    # The ID may name a run again.
    assert said(await run.api.post("/targets", content=target())) == (201, REGISTERED)


# What ends a call.


async def test_a_caller_that_goes_away_does_not_end_its_call(run: Served) -> None:
    run.made.runner.hold = asyncio.Event()
    call = agent_call("get_service_status", STATUS)
    calling = asyncio.ensure_future(run.agent.post("/tool-calls", content=call))
    await until(lambda: run.made.runner.started)
    # The request's own task is ended, as a server ends it for a caller that is gone.
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    kept = run.made.run
    assert kept.in_flight is not None and kept.unusable is False
    assert run.made.counts() == (1, 1, 0)
    run.made.runner.hold.set()
    await until(lambda: kept.in_flight is None)
    # The call went on to its row and its event, and the run is as usable as before.
    assert run.made.counts() == (1, 1, 1) and kept.unusable is False
    events = [event for event in run.made.fake.taken if event.type == "potka.exec.tool-call"]
    assert [event.data["status"] for event in events] == ["ok"]
    again = agent_call("get_service_status", STATUS, ident="call-2")
    assert (await run.agent.post("/tool-calls", content=again)).json()["status"] == "ok"


async def test_a_call_that_fails_after_its_caller_went_away_leaves_no_error_unseen(
    run: Served, caplog: pytest.LogCaptureFixture
) -> None:
    unseen: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: unseen.append(context))
    run.made.runner.hold = asyncio.Event()
    run.made.runner.ends = Failure("incus_unavailable")
    call = agent_call("get_service_status", STATUS)
    calling = asyncio.ensure_future(run.agent.post("/tool-calls", content=call))
    await until(lambda: run.made.runner.started)
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    run.made.runner.hold.set()
    await until(lambda: run.made.run.in_flight is None)
    await asyncio.sleep(0.05)
    gc.collect()
    assert unseen == []
    assert run.failures() == [{"run_id": RUN, "failure": "incus_unavailable"}]
    # A failure of the infrastructure is no error of the executor's own, and not logged as one.
    assert "of the executor's own" not in caplog.text


async def test_an_error_of_the_executor_s_own_in_a_call_whose_caller_went_away_is_logged(
    run: Served, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    unseen: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: unseen.append(context))
    began, go = asyncio.Event(), asyncio.Event()

    async def broken(asked: object) -> Result:
        began.set()
        await go.wait()
        raise RuntimeError(f"{SENT} {TOKEN}")

    monkeypatch.setattr(run.made.pipeline, "call", broken)
    call = agent_call("get_service_status", STATUS)
    calling = asyncio.ensure_future(run.agent.post("/tool-calls", content=call))
    await began.wait()
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    caplog.clear()
    go.set()
    await until(lambda: caplog.records)
    await asyncio.sleep(0.05)
    gc.collect()
    assert unseen == []
    assert [r.getMessage() for r in caplog.records] == [
        "a call ended with an error of the executor's own: RuntimeError"
    ]
    assert SENT not in caplog.text and TOKEN not in caplog.text


async def test_the_calls_that_run_at_the_service_s_stop_are_ended_and_their_runs_closed(
    run: Served, caplog: pytest.LogCaptureFixture
) -> None:
    kept = run.made.run
    run.made.runner.hold = asyncio.Event()
    call = agent_call("get_service_status", STATUS)
    calling = asyncio.ensure_future(run.agent.post("/tool-calls", content=call))
    await until(lambda: run.made.runner.started)
    try:
        async with contextlib.AsyncExitStack() as stop:
            # The service's stop, as its server makes it.
            await stop.enter_async_context(run.executor.running())
            with caplog.at_level(logging.WARNING, logger="potka.exec.pipeline"):
                await asyncio.wait_for(stop.aclose(), 10)
            # Back from the stop, the call has ended: what the command did is not known,
            # so the run is closed, with the row of its call.
            assert kept.unusable is True and kept.in_flight is None
    finally:
        # A call that was not ended would hold the test's own end.
        run.made.runner.hold.set()
    await asyncio.gather(calling, return_exceptions=True)
    assert calling.cancelled() and run.made.counts() == (1, 1, 0)
    assert [r.getMessage() for r in caplog.records] == [
        "a call whose work was started ended by CancelledError"
    ]


async def test_an_error_of_the_executor_s_own_is_answered_with_its_word_and_nothing_of_the_error(
    run: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(asked: object) -> Result:
        raise RuntimeError(f"{SENT} {TOKEN}")

    monkeypatch.setattr(run.made.pipeline, "call", broken)
    for asks, body in (
        (run.agent, agent_call("get_service_status", STATUS)),
        (run.api, own_call("list_nodes", {})),
    ):
        answer = await asks.post("/tool-calls", content=body)
        assert said(answer) == (500, {"detail": "internal_error"})
    monkeypatch.undo()
    # The service answers on.
    call = agent_call("get_service_status", STATUS)
    assert (await run.agent.post("/tool-calls", content=call)).json()["status"] == "ok"


async def test_a_refusal_that_would_repeat_a_request_is_answered_with_the_executor_s_word(
    run: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refusing() -> None:
        raise RequestValidationError([{"loc": ("body",), "msg": SENT, "input": TOKEN}])

    # No route leaves a request to the framework to read; this is what one that did would raise.
    monkeypatch.setattr(run.executor, "ready", refusing)
    for asks in (run.agent, run.api):
        answer = await asks.get("/readyz")
        assert said(answer) == BAD


# What an answer holds, and who gets one.

IDS = itertools.count(1)
PATHS = (
    "/tool-calls",
    "/tool-calls/",
    "/targets",
    "/targets/",
    f"/targets/{RUN}/diagnosis",
    f"/targets/{SENT}/diagnosis",
    f"/targets/{SENT}/session",
    f"/targets/{SENT}",
    f"/{SENT}",
    f"/healthz/{SENT}",
    f"/tool-calls?{SENT}={SENT}",
    f"//{SENT}/..",
)
ANSWERS = frozenset({200, 201, 204, 404, 405, 409, 422})
texts = st.sampled_from((SENT, f"{SENT}\n", TOKEN, "get_service_status", "web", "", "a b"))
values = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(-5, 5), st.floats(0, 1), texts),
    lambda inner: st.one_of(st.lists(inner, max_size=3), st.dictionaries(texts, inner, max_size=3)),
    max_leaves=8,
)
tools = st.one_of(st.sampled_from((*TOOLS, "read_file", SENT)), values)
agent_calls = st.builds(
    lambda tool, args, meta, token: agent_call(
        tool, args, meta, token=token, ident=f"sent-{next(IDS)}"
    ),
    tools,
    st.one_of(st.just(STATUS), st.just({**STATUS, SENT: SENT}), st.just({}), values),
    st.one_of(st.just(META), st.just({**META, "rationale": SENT}), values),
    st.sampled_from((TOKEN, TOKEN, TOKEN, OTHER_TOKEN, SENT)),
)
own_calls = st.builds(
    lambda tool, args, name: own_call(tool, args, ident=f"sent-{next(IDS)}", run_id=name),
    tools,
    st.one_of(st.just(STATUS), st.just({}), values),
    st.sampled_from((RUN, RUN, RUN, OTHER_RUN, SENT)),
)
bodies = st.one_of(
    agent_calls,
    own_calls,
    st.builds(lambda value: json.dumps(value).encode(), values),
    st.builds(lambda label: json.dumps({"label": label, "confidence": 0.5}).encode(), texts),
    st.builds(lambda changes: target(**changes), st.dictionaries(texts, values, max_size=2)),
    st.sampled_from((b"", SENT.encode(), b'{"' + SENT.encode() + b'": 1', b"\xff" + SENT.encode())),
)
methods = st.sampled_from(("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"))
asked = st.one_of(
    # A call on its caller's socket, a registration and a diagnosis, each as it is asked;
    st.tuples(st.just("agent"), st.just("POST"), st.just("/tool-calls"), agent_calls),
    st.tuples(st.just("api"), st.just("POST"), st.just("/tool-calls"), own_calls),
    st.tuples(st.just("api"), st.just("POST"), st.just("/targets"), bodies),
    st.tuples(st.just("api"), st.just("PUT"), st.just(f"/targets/{RUN}/diagnosis"), bodies),
    # a path with a method that is none of its own;
    st.tuples(
        st.sampled_from(("agent", "api")),
        st.sampled_from(("GET", "PUT", "DELETE", "PATCH")),
        st.just("/tool-calls"),
        bodies,
    ),
    # and anything on any socket.
    st.tuples(st.sampled_from(("agent", "api")), methods, st.sampled_from(PATHS), bodies),
)


headers = st.sampled_from(("x-sent", "content-type", "accept", "origin", "host"))
BUNDLE_HASH = Release(BUNDLE).hash or ""
SAID = frozenset(
    {*get_args(Detail), *get_args(Word), "not_found", "method_not_allowed", "internal_error"}
)
"""Every word the executor answers with when it answers no result."""


async def looked_at(run: Served, request: tuple[str, str, str, bytes], header: str) -> int:
    """Ask REQUEST and hold its answer to what every answer must be; the answer's status."""
    socket, method, path, body = request
    asks = run.agent if socket == "agent" else run.api
    # A call that comes to ask for an approval is answered soon: no one decides here.
    run.made.fake.approval_timeout_s = 0.05
    answer = await asks.request(method, path, content=body, headers={header: "S3cret of-a-header"})
    assert answer.status_code in ANSWERS, (method, path, body)
    told = answer.text + repr(sorted(answer.headers.items()))
    kept = [SENT, "S3cret of-a-header", TOKEN, OTHER_TOKEN, *INSTANCES.values(), PROBE_CLIENT]
    # Nor does the agent's socket name a run, or any answer the registry or the bundle.
    kept += [REGISTRY.hash, BUNDLE_HASH]
    kept += [RUN, OTHER_RUN] if socket == "agent" else []
    for one in kept:
        assert one not in told, (method, path, body, told)
    assert "location" not in answer.headers
    if answer.status_code not in (200, 201):
        # What is no result is one of the executor's own words and nothing else.
        word = answer.json() if answer.content else {"detail": "not_found"}
        assert list(word) in (["detail"], ["failure"]) and set(word.values()) <= SAID, word
    # The run stays registered and open, whatever was asked.
    assert len(run.made.sessions) == 1 and run.made.run.session_open
    run.made.run.steps.update({"agent": 0, "orchestrator": 0})
    return answer.status_code


@settings(
    max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(request=asked, header=headers)
async def test_no_answer_repeats_anything_of_its_request_or_names_what_a_run_is_made_of(
    run: Served, request: tuple[str, str, str, bytes], header: str
) -> None:
    await looked_at(run, request, header)


async def test_the_same_holds_for_requests_of_every_kind_of_answer(run: Served) -> None:
    drawn: list[tuple[tuple[str, str, str, bytes], str]] = []

    # The same requests in every run, so that the count of their answers is no chance.
    @settings(max_examples=200, deadline=None, derandomize=True, database=None)
    @given(request=asked, header=headers)
    def draw(request: tuple[str, str, str, bytes], header: str) -> None:
        drawn.append((request, header))

    draw()
    answered = Counter([await looked_at(run, request, header) for request, header in drawn])
    # The test above has shown nothing if its requests were all refused the same way.
    assert answered[200] >= 30 and answered[422] >= 20, answered
    assert answered[404] >= 10 and answered[405] >= 5, answered


REQUESTS = (
    ("GET", "/healthz"),
    ("GET", "/readyz"),
    ("POST", "/tool-calls"),
    *RUN_REQUESTS,
    ("GET", "/no-such-path"),
)


async def test_each_socket_answers_its_own_caller_and_no_other(run: Served) -> None:
    strangers = {"agent": (ORCHESTRATOR, *OTHERS, None), "api": (AGENT, *OTHERS, None)}
    assert len(OTHERS) >= 3
    bodies = {
        ("agent", "/tool-calls"): agent_call("get_service_status", STATUS),
        ("api", "/tool-calls"): own_call("get_service_status", STATUS),
        ("api", "/targets"): target(run_id=OTHER_RUN, session_token=OTHER_TOKEN),
        ("api", f"/targets/{RUN}/diagnosis"): json.dumps(STOPPED).encode(),
    }
    asked = 0
    for name, peers in strangers.items():
        for peer in peers:
            for method, path in REQUESTS:
                body = bodies.get((name, path), b"")
                whole = [{"type": "http.request", "body": body, "more_body": False}]
                status, _, took = await raw(
                    run.gate, name, peer, whole, method=method, path=path, raw_path=path.encode()
                )
                # Refused before anything of the request is read.
                assert (status, took) == (403, 0), (name, peer, method, path)
                asked += 1
    assert asked == 2 * (len(OTHERS) + 2) * len(REQUESTS)
    # Nothing was done for them: the run is there, undiagnosed, its session open, uncalled.
    kept = run.made.run
    assert len(run.made.sessions) == 1 and kept.session_open and not kept.ending
    assert kept.diagnosis.present is False and run.made.counts() == (0, 0, 0)
    # The same requests from each socket's own caller are answered.
    for name, peer in (("agent", AGENT), ("api", ORCHESTRATOR)):
        body = bodies[name, "/tool-calls"]
        whole = [{"type": "http.request", "body": body, "more_body": False}]
        status, _, took = await raw(run.gate, name, peer, whole)
        assert (status, took) == (200, 1)


async def test_a_path_or_a_method_that_is_none_has_the_executor_s_own_answer_and_no_redirect(
    run: Served,
) -> None:
    none = (404, {"detail": "not_found"})
    other = (405, {"detail": "method_not_allowed"})
    cases = {
        ("GET", "/"): none,
        ("GET", "/docs"): none,
        ("GET", "/redoc"): none,
        ("GET", "/openapi.json"): none,
        ("POST", "/tool-calls/"): none,
        ("POST", "/targets/"): none,
        ("GET", "/healthz/"): none,
        ("DELETE", f"/targets/{RUN}/"): none,
        ("DELETE", f"/targets/{RUN}/session/"): none,
        ("PUT", f"/targets/{RUN}/diagnosis/x"): none,
        ("GET", "/tool-calls"): other,
        ("PUT", "/tool-calls"): other,
        ("GET", "/targets"): other,
        ("GET", f"/targets/{RUN}"): other,
        ("POST", f"/targets/{RUN}/session"): other,
        ("DELETE", f"/targets/{RUN}/diagnosis"): other,
        ("POST", "/healthz"): other,
    }
    for (method, path), expected in cases.items():
        answer = await run.api.request(method, path, content=target())
        assert said(answer) == expected, (method, path)
        assert "location" not in answer.headers
    assert len(run.made.sessions) == 1 and run.made.run.session_open


# With an Incus of the tests behind it.


async def test_a_call_runs_its_command_in_the_instance_of_the_node_it_names(
    migrated_database: Database, opa_server: str
) -> None:
    with targets() as lab:
        async with served(migrated_database, opa_server, commands=lab.runner()) as service:
            assert await service.executor.started()
            assert (await service.api.post("/targets", content=target())).status_code == 201
            call = agent_call("get_service_status", {"node": "db", "unit": "postgresql.service"})
            result = (await service.agent.post("/tool-calls", content=call)).json()
            assert (result["status"], result["exit_code"], result["stdout"]) == (
                "ok",
                0,
                "active\n",
            )
            (ran,) = lab.ran(INSTANCES["db"])
            assert ran.argv[0] == "timeout" and ran.argv[3:5] == ("systemctl", "status")
            assert lab.ran(INSTANCES["web"]) == [] and lab.ran(PROBE_CLIENT) == []
            probe = agent_call("http_probe", PROBE, ident="call-2")
            assert (await service.agent.post("/tool-calls", content=probe)).json()["status"] == "ok"
            assert len(lab.ran(PROBE_CLIENT)) == 1 and lab.ran(INSTANCES["web"]) == []
            assert service.made.counts() == (2, 2, 2)


async def test_a_file_s_text_is_the_result_of_the_tool_that_reads_one_and_a_link_out_gives_none(
    migrated_database: Database, opa_server: str
) -> None:
    site = b"server { listen 80; }\n"
    with targets() as lab:
        inside = lab.fake.instance("bench", INSTANCES["web"]).inside
        inside.mkdir("/etc/nginx/conf.d")
        inside.write("/etc/nginx/conf.d/site.conf", site)
        inside.mkdir("/etc/ssl/private")
        inside.write("/etc/ssl/private/server.key", b"S3cret\n")
        inside.link("/etc/nginx/key", "/etc/ssl/private/server.key")
        reads = carried(lab.client)
        offered = served(migrated_database, opa_server, commands=lab.runner(), handlers=reads)
        async with offered as service:
            assert await service.executor.started()
            offer = target(tools=[*TOOLS, "read_file"])
            assert (await service.api.post("/targets", content=offer)).status_code == 201
            call = agent_call("read_file", {"node": "web", "path": "/etc/nginx/conf.d/site.conf"})
            answer = await service.agent.post("/tool-calls", content=call)
            result = answer.json()
            assert (answer.status_code, result["status"], result["error"]) == (200, "ok", None)
            assert (result["stdout"], result["stderr"]) == (site.decode(), "")
            assert (result["exit_code"], result["truncated"]) == (None, False)
            out = agent_call("read_file", {"node": "web", "path": "/etc/nginx/key"}, ident="call-2")
            refused = await service.agent.post("/tool-calls", content=out)
            told = refused.json()
            assert (refused.status_code, told["status"], told["stdout"]) == (200, "error", "")
            assert told["error"]["code"] == "link_outside"
            assert "S3cret" not in refused.text and "ssl" not in refused.text
            # The node resolved each path; the file was read by no command.
            asked = [ran.argv[3:5] for ran in lab.ran(INSTANCES["web"])]
            assert asked == [("realpath", "-e"), ("realpath", "-e"), ("realpath", "-m")]
            assert service.made.counts() == (2, 2, 4)


async def test_a_patch_stands_when_its_check_passes_and_is_put_back_when_it_fails(
    migrated_database: Database, opa_server: str
) -> None:
    path = "/etc/nginx/sites-available/default"
    site = "server {\n    listen 80;\n}\n"
    wrong = {"label": "config.wrong_value", "confidence": 8 / 9}

    def change(old: str, new: str) -> dict[str, str]:
        diff = f"@@ -2 +2 @@\n-    listen {old};\n+    listen {new};\n"
        return {"node": "web", "path": path, "diff": diff}

    with targets() as lab:
        inside = lab.fake.instance("bench", INSTANCES["web"]).inside
        inside.mkdir("/etc/nginx/sites-available")
        inside.write(path, site.encode(), uid=0, gid=33, mode=0o640)
        patches = carried(lab.client)
        offered = served(migrated_database, opa_server, commands=lab.runner(), handlers=patches)
        async with offered as service:
            assert await service.executor.started()
            offer = target(tools=[*TOOLS, "apply_config_patch"])
            assert (await service.api.post("/targets", content=offer)).status_code == 201
            stated = await service.api.put(f"/targets/{RUN}/diagnosis", content=json.dumps(wrong))
            assert stated.status_code == 204
            for number in (1, 2):
                await service.made.fake.decide(number, "approved")
            call = agent_call("apply_config_patch", change("80", "8080"), META)
            answer = await service.agent.post("/tool-calls", content=call)
            result = answer.json()
            assert (answer.status_code, result["status"], result["error"]) == (200, "ok", None)
            told = json.loads(result["stdout"])
            assert (told["path"], told["hunks"], told["checked"]) == (path, 1, True)
            assert (result["stderr"], result["exit_code"], result["truncated"]) == ("", None, False)
            patched = site.replace("80", "8080").encode()
            file = inside.nodes[path]
            assert (file.content, file.uid, file.gid, file.mode) == (patched, 0, 33, 0o640)
            # A check that fails: the file is as it was before this patch, and the model is
            # told the validator's line about it and no other.
            said_of_it = f"nginx: [emerg] invalid port in {path}:2\nS3cret of another file\n"
            lab.ends["nginx", "-t"] = Ended(1, b"", said_of_it.encode())
            again = agent_call("apply_config_patch", change("8080", "80800"), META, ident="call-2")
            refused = await service.agent.post("/tool-calls", content=again)
            told = refused.json()
            assert (refused.status_code, told["status"]) == (200, "error")
            assert told["error"]["code"] == "validation_failed"
            assert told["stderr"] == f"nginx: [emerg] invalid port in {path}:2\n"
            assert "S3cret" not in refused.text and inside.nodes[path].content == patched
            # Each patch had its path resolved and its check run, as the path's user.
            ran = [(done.argv[3:5], done.user) for done in lab.ran(INSTANCES["web"])]
            assert ran == [(("realpath", "-e"), 0), (("nginx", "-t"), 33)] * 2
            # A question, a check and the handler's own work, for each call.
            assert service.made.counts() == (2, 2, 6)


async def test_a_target_that_is_unusable_closes_its_run_and_no_other(
    migrated_database: Database, opa_server: str
) -> None:
    unusable = (503, {"failure": "target_unusable"})
    with targets() as lab:
        async with served(migrated_database, opa_server, commands=lab.runner()) as service:
            assert await service.executor.started()
            with migrated_database.connect(MIGRATOR) as conn:
                insert_run(conn, id=OTHER_RUN, repetition=1)
            other = target(run_id=OTHER_RUN, session_token=OTHER_TOKEN)
            for body in (target(), other):
                assert (await service.api.post("/targets", content=body)).status_code == 201
            # ``timeout`` itself failed in the target.
            lab.ends["systemctl", "status"] = Ended(125, b"", b"timeout: failed\n")
            call = agent_call("get_service_status", STATUS)
            assert said(await service.agent.post("/tool-calls", content=call)) == unusable
            del lab.ends["systemctl", "status"]
            # No call of the run is taken from then on, whoever makes it.
            again = agent_call("list_nodes", {}, ident="call-2")
            assert said(await service.agent.post("/tool-calls", content=again)) == unusable
            own = own_call("list_nodes", {})
            assert said(await service.api.post("/tool-calls", content=own)) == unusable
            assert service.failures() == [{"run_id": RUN, "failure": "target_unusable"}]
            # Another run's calls go on.
            theirs = agent_call("get_service_status", STATUS, token=OTHER_TOKEN)
            answer = await service.agent.post("/tool-calls", content=theirs)
            assert answer.json()["status"] == "ok"
            assert [row["run_id"] for row in service.made.rows("tool_calls")] == [RUN, OTHER_RUN]
            # The end of its session is not confirmed, asked for once or again: a command
            # may still run in the target. The session is ended all the same.
            ends = []
            for _ in range(2):
                ended = await service.api.delete(f"/targets/{RUN}/session")
                assert (ended.status_code, ended.content) == SESSION_OF_A_CLOSED_RUN[:2]
                ends.append(ended)
            third = agent_call("list_nodes", {}, ident="call-3")
            assert said(await service.agent.post("/tool-calls", content=third)) == (
                404,
                {"detail": "unknown_session"},
            )
            assert said(await service.api.post("/tool-calls", content=own)) == unusable
            assert service.failures() == [{"run_id": RUN, "failure": "target_unusable"}]
            # The other run's session ends as any does.
            ended = await service.api.delete(f"/targets/{OTHER_RUN}/session")
            assert (ended.status_code, ended.content) == SESSION_ENDED[:2]
            ends.append(ended)
            # Its end is asked for as any run's.
            assert (await service.api.delete(f"/targets/{RUN}")).status_code == 204
            assert len(service.made.sessions) == 1
            gone = await service.api.delete(f"/targets/{RUN}/session")
            assert (gone.status_code, gone.content) == SESSION_OF_NO_RUN[:2]
            ends.append(gone)
            # Each answer the suite names is one the service gave here, and only the 204
            # confirms.
            given = {(end.status_code, end.content) for end in ends}
            assert given == {(end.status, end.body) for end in SESSION_ENDS}
            assert [end.status for end in SESSION_ENDS if end.confirmed] == [204]
