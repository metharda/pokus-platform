"""The executor's client of the orchestrator: what was agreed, and every other answer a failure."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from potka_core.client import BASE_URL, async_client
from potka_executor.errors import Failure
from potka_executor.orchestrator import (
    MAX_ANSWER,
    NOTHING,
    CallData,
    Orchestrator,
    Output,
    call_event,
    connected,
    failure_event,
    started_event,
)
from potka_testing.orchestrator import FakeOrchestrator, Fault, Route, answer
from potka_testing.registrations import RUN
from potka_testing.suites import (
    APPROVAL_TIMEOUTS,
    APPROVALS,
    ARTIFACTS,
    BOOT,
    EVENTS,
    Check,
    call_data,
    request,
)
from pydantic import ValidationError

pytestmark = pytest.mark.anyio
SHA = hashlib.sha256(b"active\n").hexdigest()
DECIDED = b'{"decision": "approved"}'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def fake() -> AsyncIterator[FakeOrchestrator]:
    # A socket's path has a short limit: a directory of its own, with a short name.
    with tempfile.TemporaryDirectory(prefix="potka-") as directory:
        async with FakeOrchestrator(Path(directory)) as serving:
            yield serving


@pytest.fixture
async def http(fake: FakeOrchestrator) -> AsyncIterator[httpx.AsyncClient]:
    async with async_client(fake.socket) as made:
        yield made


@pytest.fixture
def client(http: httpx.AsyncClient) -> Orchestrator:
    return Orchestrator(http, timeout_s=0.5)


def name(check: Check) -> str:
    return str(getattr(check, "__name__", check))


async def fails(word: str, asked: Any) -> None:
    with pytest.raises(Failure) as raised:
        await asyncio.wait_for(asked, 10)
    error = raised.value
    assert (error.failure, error.status, str(error)) == (word, 503, word)
    assert error.__cause__ is None and error.__context__ is None


def asks(client: Orchestrator, route: Route) -> Any:
    if route == "approval":
        return client.approval(request(), 0.5)
    if route == "artifact":
        return client.artifact(b"active\n")
    return client.event(failure_event(RUN, "output_lost"))


WORDS: dict[Route, str] = {
    "approval": "approval_unavailable",
    "artifact": "artifact_unavailable",
    "event": "events_unavailable",
}

# What was agreed: the suites, with the tests' own orchestrator as the other side.


@pytest.mark.parametrize("check", [*APPROVALS, *ARTIFACTS, *EVENTS], ids=name)
async def test_the_orchestrator_s_side(
    check: Check, client: Orchestrator, fake: FakeOrchestrator
) -> None:
    await check(client, fake)


@pytest.mark.parametrize("check", APPROVAL_TIMEOUTS, ids=name)
async def test_the_orchestrator_s_side_with_a_moment_for_an_approval(
    check: Check, client: Orchestrator, fake: FakeOrchestrator
) -> None:
    fake.approval_timeout_s = 0.1
    await check(client, fake)


async def test_each_request_goes_once_to_its_path_as_what_it_is(
    client: Orchestrator, fake: FakeOrchestrator
) -> None:
    await fake.decide(41, "approved")
    await client.approval(request(), 5)
    await client.artifact(b"active\n")
    await client.event(started_event(BOOT))
    assert fake.requests == [
        ("POST", "/approval-requests"),
        ("PUT", f"/artifacts/{SHA}"),
        ("POST", "/events"),
    ]
    kinds = {route: [sent["content-type"] for sent in fake.headers[route]] for route in WORDS}
    assert kinds == {
        "approval": ["application/json"],
        "artifact": ["application/octet-stream"],
        "event": ["application/cloudevents+json"],
    }
    # An answer is asked for as it is: none that would have to be unpacked.
    assert [sent["accept-encoding"] for route in WORDS for sent in fake.headers[route]] == [
        "identity"
    ] * 3


@pytest.mark.parametrize(
    "changes",
    [
        {"risk": "read"},
        {"risk": None},
        {"run_id": "run-1"},
        {"tool_call": 0},
        {"tool_call": "41"},
        {"tool_call": True},
        {"tool": "Restart Service"},
        {"rule_id": ""},
        {"args": []},
        {"meta": "{}"},
        {"caller": "agent"},
    ],
)
async def test_the_tests_own_orchestrator_takes_no_approval_request_of_another_form(
    http: httpx.AsyncClient, fake: FakeOrchestrator, changes: dict[str, Any]
) -> None:
    # What the suites show of the executor's requests rests on it. One it took would
    # be answered by itself in a moment, and not with this status.
    fake.approval_timeout_s = 0.2
    said = {**request().model_dump(mode="json"), **changes}
    answered = await http.post("/approval-requests", content=json.dumps(said).encode())
    assert answered.status_code == 422 and fake.approvals == []


async def test_an_orchestrator_of_the_tests_that_breaks_fails_its_test() -> None:
    with tempfile.TemporaryDirectory(prefix="potka-") as directory:
        with pytest.raises(AssertionError, match="the orchestrator of the tests broke"):
            async with FakeOrchestrator(Path(directory)) as serving:
                # A fault it cannot carry out: an answer's body that is no bytes.
                serving.faults["artifact"] = (200, "no bytes")  # type: ignore[assignment]
                async with async_client(serving.socket) as made:
                    side = Orchestrator(made, timeout_s=0.5)
                    await fails("artifact_unavailable", side.artifact(b"active\n"))
        assert len(serving.errors) == 1


# Every other answer is the interface's failure, and nothing is tried twice.

OTHER_ANSWERS: dict[Route, list[Fault]] = {
    "approval": [
        (500, b""),
        (201, DECIDED),
        (202, DECIDED),
        (404, DECIDED),
        (200, b""),
        (200, b"approved"),
        (200, b'"approved"'),
        (200, b'["approved"]'),
        (200, b'{"decision": "maybe"}'),
        (200, b'{"decision": "Approved"}'),
        (200, b'{"decision": true}'),
        (200, b'{"decision": ["approved"]}'),
        (200, b'{"decision": "approved", "by": "someone"}'),
        (200, b'{"decided": "approved"}'),
        (200, b'{"decision": "denied", "decision": "approved"}'),
        (200, b'{"decision": "approved", "decision": "approved"}'),
        (200, b'{"decision": "approved", "decision": "denied"}'),
        (200, b'{"decision": {"decision": "approved"}}'),
        (200, b'[["decision", "approved"]]'),
        (200, b"{}"),
        (200, DECIDED + b" " * MAX_ANSWER),
        (200, b"[" * 2000),
        answer(301, DECIDED, {"location": "/approval-requests/1"}),
        answer(200, DECIDED, {"content-encoding": "gzip"}),
        b"not http at all\r\n\r\n",
    ],
    "artifact": [
        (500, b""),
        (202, b""),
        (204, b""),
        (404, b""),
        (422, b""),
        answer(301, b"", {"location": "/artifacts/elsewhere"}),
        answer(201, b"x" * (MAX_ANSWER + 1)),
    ],
    "event": [
        (500, b""),
        (200, b""),
        (201, b""),
        (204, b""),
        (422, b""),
        answer(301, b"", {"location": "/events/1"}),
    ],
}


@pytest.mark.parametrize(
    ("route", "fault"),
    [
        (route, fault)
        for route, faults in OTHER_ANSWERS.items()
        for fault in ("drop", "half", *faults)
    ],
)
async def test_any_other_answer_is_the_interface_s_failure(
    client: Orchestrator, fake: FakeOrchestrator, route: Route, fault: Fault
) -> None:
    fake.faults[route] = fault
    await fails(WORDS[route], asks(client, route))
    assert len(fake.requests) == 1
    assert (fake.approvals, fake.artifacts, fake.taken) == ([], {}, [])


@pytest.mark.parametrize("route", ["approval", "artifact", "event"])
async def test_a_redirect_is_not_followed_whatever_the_client_would_do(
    fake: FakeOrchestrator, route: Route
) -> None:
    transport = httpx.AsyncHTTPTransport(uds=fake.socket)
    following = httpx.AsyncClient(transport=transport, base_url=BASE_URL, follow_redirects=True)
    fake.faults[route] = answer(301, DECIDED, {"location": "/elsewhere"})
    async with following:
        await fails(WORDS[route], asks(Orchestrator(following, timeout_s=0.5), route))
    assert len(fake.requests) == 1


@pytest.mark.parametrize("route", ["approval", "artifact", "event"])
async def test_no_answer_in_time_is_the_interface_s_failure(
    client: Orchestrator, fake: FakeOrchestrator, route: Route
) -> None:
    fake.faults[route] = "silent"
    started = time.monotonic()
    await fails(WORDS[route], asks(client, route))
    assert 0.4 <= time.monotonic() - started < 5
    assert len(fake.requests) == 1


@pytest.mark.parametrize("route", ["approval", "artifact", "event"])
async def test_no_orchestrator_is_the_interface_s_failure(route: Route) -> None:
    with tempfile.TemporaryDirectory(prefix="potka-") as directory:
        async with async_client(str(Path(directory) / "none.sock")) as http:
            await fails(WORDS[route], asks(Orchestrator(http, timeout_s=0.5), route))


async def test_the_service_s_client_keeps_nothing_waiting_for_the_approvals_that_are_held(
    fake: FakeOrchestrator,
) -> None:
    # More than a client's own default of connections.
    held = 120
    async with connected(fake.socket, 0.5) as http:
        assert (http.base_url, http.trust_env) == (httpx.URL(BASE_URL), False)
        client = Orchestrator(http, timeout_s=0.5)
        waiting = [
            asyncio.ensure_future(client.approval(request(tool_call=number), 30))
            for number in range(1, held + 1)
        ]
        for _ in range(1000):
            if len(fake.approvals) == held:
                break
            await asyncio.sleep(0.01)
        assert len(fake.approvals) == held
        # Another run's event and artifact are taken in their own time all the same.
        await client.event(failure_event(RUN, "output_lost"))
        assert await client.artifact(b"active\n") == SHA
        for number in range(1, held + 1):
            await fake.decide(number, "approved")
        assert set(await asyncio.wait_for(asyncio.gather(*waiting), 20)) == {"approved"}
    assert http.is_closed


async def test_an_approval_that_is_not_decided_while_the_executor_waits_is_no_denial(
    client: Orchestrator, fake: FakeOrchestrator
) -> None:
    # The orchestrator would answer by itself only much later.
    started = time.monotonic()
    await fails("approval_unavailable", client.approval(request(), 0.3))
    assert 0.25 <= time.monotonic() - started < 5
    assert len(fake.approvals) == 1


@pytest.mark.parametrize("route", ["approval", "artifact", "event"])
async def test_an_answer_whose_head_comes_and_whose_body_never_does_is_none(
    client: Orchestrator, fake: FakeOrchestrator, route: Route
) -> None:
    fake.faults[route] = "stall"
    started = time.monotonic()
    await fails(WORDS[route], asks(client, route))
    assert 0.4 <= time.monotonic() - started < 5


async def test_a_wait_for_an_approval_that_is_given_up_ends_its_request(
    client: Orchestrator, fake: FakeOrchestrator
) -> None:
    waiting = asyncio.ensure_future(client.approval(request(), 30))
    for _ in range(100):
        if fake.approvals:
            break
        await asyncio.sleep(0.01)
    assert len(fake.approvals) == 1 and not waiting.done()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    for _ in range(100):
        if fake.abandoned:
            break
        await asyncio.sleep(0.01)
    # The orchestrator sees that no one waits any more.
    assert fake.abandoned == 1
    # A decision that comes later is no one's: the same call asked again is not decided by it.
    await fake.decide(41, "approved")
    await fails("approval_unavailable", client.approval(request(), 0.3))
    await fake.decide(42, "denied")
    assert await client.approval(request(tool_call=42), 5) == "denied"


@pytest.mark.parametrize("route", ["approval", "artifact", "event"])
async def test_an_answer_that_trickles_in_is_whole_in_time_or_it_is_none(
    client: Orchestrator, fake: FakeOrchestrator, route: Route
) -> None:
    # No step of it is slow, and it would be a good answer in the end: the whole is late.
    fake.faults[route] = "trickle"
    started = time.monotonic()
    await fails(WORDS[route], asks(client, route))
    assert 0.4 <= time.monotonic() - started < 1.2


# What may be sent.


@pytest.mark.parametrize(
    "changes",
    [
        {"run_id": "not-a-ulid"},
        {"tool_call": 0},
        {"tool_call": "41"},
        {"tool": "Restart Service"},
        {"tool": ""},
        {"args": {"node": 1.5}},
        {"args": {"node": None}},
        {"args": [["node", "web"]]},
        {"meta": {"action_confidence": float("nan")}},
        {"risk": "read"},
        {"risk": "forbidden"},
        {"risk": ""},
        {"rule_id": "Approval required"},
        {"rule_id": ""},
        {"caller": "agent"},
        {"session_token": "x" * 40},
    ],
)
def test_an_approval_request_of_another_form_is_not_made(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as raised:
        request(**changes)
    assert "input_value" not in str(raised.value)


def output(**changes: Any) -> Output:
    said: dict[str, Any] = {"size": 7, "at_least": False, "kept": 7, "sha256": SHA, "cut": False}
    said.update(changes)
    return Output(**said)


@pytest.mark.parametrize(
    "changes",
    [
        {"size": 100, "kept": 7, "cut": True},
        {"size": 0, "kept": 0, "sha256": NOTHING},
        {"size": 100, "kept": 0, "sha256": NOTHING, "cut": True},
        {"size": 7, "at_least": True, "cut": True},
        {"size": 2**40, "at_least": True, "kept": 2**24, "cut": True},
    ],
)
def test_an_output_is_cut_exactly_when_less_is_kept_than_was_written(
    changes: dict[str, Any],
) -> None:
    assert output(**changes).model_dump() == {**output().model_dump(), **changes}


@pytest.mark.parametrize(
    "changes",
    [
        {"size": 6},
        {"size": 100},
        {"cut": True},
        {"size": 100, "kept": 7, "cut": False},
        {"at_least": True},
        {"size": -1},
        {"kept": -1},
        {"kept": 7.0},
        {"sha256": "A" * 64},
        {"sha256": ""},
        # No byte kept has one name, and it is not another artifact's.
        {"size": 0, "kept": 0},
        {"size": 100, "kept": 0, "cut": True},
        {"size": 0, "kept": 0, "sha256": "0" * 64},
        {"cut": 1},
        {"path": "/var/log"},
    ],
)
def test_an_output_that_is_miscounted_is_not_sent(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        output(**changes)


def test_the_name_of_no_bytes_is_their_sha256() -> None:
    assert NOTHING == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    assert hashlib.sha256(b"").hexdigest() == NOTHING


def test_a_call_s_event_holds_what_it_names_and_no_argument_and_no_output() -> None:
    cut = output(size=100, kept=7, cut=True)
    event = call_event(call_data(stdout=cut, stderr=output(size=0, kept=0, sha256=NOTHING)))
    assert (event.type, event.source, event.subject) == ("potka.exec.tool-call", "/potka/exec", RUN)
    assert event.data == {
        "run_id": RUN,
        "tool_call_id": "call-1",
        "tool_call": 41,
        "step": 1,
        "tool": "restart_service",
        "valid": True,
        "effect": "allow",
        "rule_id": "low_risk_allowed",
        "status": "ok",
        "stdout": {"size": 100, "at_least": False, "kept": 7, "sha256": SHA, "cut": True},
        "stderr": {"size": 0, "at_least": False, "kept": 0, "sha256": NOTHING, "cut": False},
    }
    nothing_ran = call_event(call_data(tool="", valid=False, effect="deny", status="error"))
    assert (nothing_ran.data["stdout"], nothing_ran.data["stderr"]) == (None, None)
    assert nothing_ran.id != event.id


@pytest.mark.parametrize(
    "changes",
    [
        {"tool": "Restart Service"},
        {"tool": "rm -rf /"},
        {"tool": "a" * 64},
        {"tool_call_id": ""},
        {"tool_call_id": "call 1"},
        {"tool_call_id": "a" * 129},
        {"tool_call": 0},
        {"step": 0},
        {"effect": "permit"},
        {"rule_id": "the model's own words"},
        {"status": "failed"},
        {"valid": "yes"},
        {"run_id": "run-1"},
        {"args": {"node": "web"}},
        {"stdout": "active\n"},
        {"stdout": {"size": 7}},
    ],
)
def test_a_call_s_event_takes_no_free_text_and_no_key_of_its_own(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as raised:
        call_data(**changes)
    assert "input_value" not in str(raised.value)
    assert CallData.model_config.get("extra") == "forbid"


def test_a_failure_s_event_and_the_start_s() -> None:
    failed = failure_event(RUN, "policy_unavailable")
    assert (failed.type, failed.subject) == ("potka.exec.failure", RUN)
    assert failed.data == {"run_id": RUN, "failure": "policy_unavailable"}
    started = started_event(BOOT)
    # The start is about no run: every run registered before it is lost.
    assert (started.type, started.subject) == ("potka.exec.started", None)
    assert started.data == {"boot": BOOT, "fault": None}
    # A start without a bundle to act on says which of the two faults it is.
    for fault in ("bundle_unreadable", "bundle_changed"):
        assert started_event(BOOT, fault).data == {"boot": BOOT, "fault": fault}


@pytest.mark.parametrize(
    "made",
    [
        lambda: failure_event("the-run-s-own-text", "output_lost"),
        lambda: failure_event(RUN.lower(), "output_lost"),
        lambda: failure_event(RUN, "the-disk-s-own-text"),  # type: ignore[arg-type]
        lambda: failure_event(RUN, "too_many_calls"),  # type: ignore[arg-type]
        lambda: failure_event(RUN, ""),  # type: ignore[arg-type]
        lambda: started_event("the-start-s-own-text"),
        lambda: started_event(""),
        lambda: started_event(BOOT, "the-bundle-s-own-text"),  # type: ignore[arg-type]
        lambda: started_event(BOOT, "policy_unavailable"),  # type: ignore[arg-type]
    ],
)
def test_a_failure_s_event_and_the_start_s_take_no_free_text(made: Any) -> None:
    with pytest.raises(ValidationError) as raised:
        made()
    assert "own-text" not in str(raised.value) and "input_value" not in str(raised.value)
