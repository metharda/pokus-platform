"""The verifier's service: a phase to its end, whoever waits, and nothing kept of it."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from potka_core.bodies import Model
from potka_core.ids import new_id
from potka_core.limits import Limit
from potka_core.logging import CONTEXT
from potka_core.restricted import Restricted
from potka_core.service import now
from potka_db.probes import ProbeResult
from potka_testing.verifier import KEY, RUN, UNIT, Phases, Served, body, passed, seen, served
from potka_verifier import phases
from potka_verifier.answers import Decided, Entry, Refused
from potka_verifier.app import ROUTES
from potka_verifier.phases import Left, Phase
from potka_verifier.requests import Asked

pytestmark = pytest.mark.anyio
PHASES = tuple(ROUTES)
START, STOP = "resolution-poll/start", "resolution-poll/stop"
FAILED = Decided(
    result="failed", at=now(), probes=(Entry(index=0, passed=False, facts={"state": "inactive"}),)
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def until(reached: Callable[[], object]) -> None:
    for _ in range(500):
        if reached():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not come to that")


async def test_each_phase_is_done_as_asked_and_its_end_told_to_the_orchestrator(
    tmp_path: Path,
) -> None:
    async with served(tmp_path) as service:
        for phase in PHASES:
            status, said = await service.ask(phase)
            assert (status, said) == (200, service.phases.said[-1].model_dump(mode="json"))
        for phase, (name, asked, limit) in zip(PHASES, service.phases.given, strict=True):
            assert name == phase and isinstance(asked, Restricted)
            assert type(asked.reveal()) is ROUTES[phase][0]
            assert asked.reveal().model_dump(mode="json") == body(phase)
            assert 50 < limit.left() <= 60
        started, *ended = service.fake.taken
        assert started.type == "potka.verify.started"
        assert [(e.type, e.subject, dict(e.data)) for e in ended] == [
            ("potka.verify.phase", RUN, {"run_id": RUN, "phase": phase}) for phase in PHASES
        ]


async def test_what_was_found_is_in_the_answer_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    told: list[Any] = []
    for answer in (FAILED, None):
        directory = tmp_path / str(len(told))
        directory.mkdir()
        caplog.clear()
        async with served(directory) as service:
            if answer is not None:
                service.phases.answers = lambda: FAILED
            with caplog.at_level(logging.DEBUG, logger="potka"):
                status, said = await service.ask()
            assert (status, said["result"]) == (200, "passed" if answer is None else "failed")
            lines = [re.sub(r"[0-9.]+ s", "N s", one) for one in caplog.messages]
            told.append((lines, [(one.type, dict(one.data)) for one in service.fake.taken[1:]]))
        for word in (UNIT, KEY, "b-web-1", "10.0.0.2", "unit_state"):
            assert word not in caplog.text
    # The same lines but for how long it took, and the same event, whatever it came to.
    assert told[0] == told[1] and {"final begins", "final ended after N s"} <= set(told[0][0])


async def test_what_is_no_request_reaches_no_target(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        refused = (422, {"detail": "bad_request"})
        for phase in PHASES:
            assert await service.ask(phase, scenario="001") == refused
            whole = json.dumps(body(phase)).encode()
            for content in (b"", b"[]", whole + b" " * ROUTES[phase][1]):
                answer = await service.http.post(f"/runs/{RUN}/{phase}", content=content)
                assert (answer.status_code, answer.json()) == refused
        assert await service.ask(run_id="not-a-run") == refused
        answer = await service.http.post(f"/runs/{RUN}/setup", json=body())
        assert (answer.status_code, answer.json()) == (404, {"detail": "not_found"})
        answer = await service.http.get(f"/runs/{RUN}/final")
        assert (answer.status_code, answer.json()) == (405, {"detail": "method_not_allowed"})
        for asks in (START, STOP):
            assert await service.ask(asks, scenario="001") == refused
            assert await service.ask(asks, run_id="not-a-run") == refused
        assert not service.phases.given and not service.phases.polls
        assert len(service.fake.taken) == 1


async def test_a_baseline_has_more_room_than_any_other_request(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        for phase in PHASES:
            content = json.dumps(body(phase)).encode() + b" " * ROUTES["final"][1]
            answer = await service.http.post(f"/runs/{RUN}/{phase}", content=content)
            assert answer.status_code == (200 if phase == "collateral" else 422)


async def test_no_phase_begins_before_the_orchestrator_knows_of_the_start(tmp_path: Path) -> None:
    async with served(tmp_path, fault=(500, b"")) as service:
        unknown = (503, {"failure": "events_unavailable"})
        assert await service.ask() == unknown
        assert service.phases.given == []
        del service.fake.faults["event"]
        assert (await service.ask())[0] == 200


async def test_an_end_the_orchestrator_was_not_told_of_is_no_result(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        assert await service.verifier.standing.started()
        service.fake.faults["event"] = (500, b"")
        assert await service.ask() == (503, {"failure": "events_unavailable"})
        assert len(service.phases.given) == 1


async def test_a_run_has_one_phase_at_a_time_and_another_run_its_own(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        service.phases.go.clear()
        first = asyncio.ensure_future(service.ask("confirm"))
        await until(lambda: len(service.phases.given) == 1)
        for phase in PHASES:
            assert await service.ask(phase) == (409, {"detail": "call_in_flight"})
        other = asyncio.ensure_future(service.ask("confirm", run_id=new_id()))
        await until(lambda: len(service.phases.given) == 2)
        service.phases.go.set()
        assert ((await first)[0], (await other)[0]) == (200, 200)


async def left_alone(service: Served, phase: str) -> None:
    """Ask for PHASE and go away while it is at work."""
    before = len(service.phases.given)
    caller = asyncio.ensure_future(service.ask(phase))
    await until(lambda: len(service.phases.given) > before)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller


@pytest.mark.parametrize("phase", PHASES)
async def test_what_a_phase_without_its_caller_found_is_no_one_s_answer(
    tmp_path: Path, phase: str
) -> None:
    async with served(tmp_path) as service:
        ends = iter([FAILED])
        service.phases.answers = lambda: next(ends)
        service.phases.go.clear()
        await left_alone(service, phase)
        # It is not ended, and until it is over the run takes nothing else.
        assert service.phases.given[0][2].left() > 50
        for other in PHASES:
            assert await service.ask(other) == (409, {"detail": "call_in_flight"})
        service.phases.go.set()
        await until(lambda: len(service.fake.taken) == 2)
        assert service.phases.said == [FAILED]
        await until(lambda: not service.verifier._runs._running)
        # The same request again is measured again, and answered with that.
        again = passed()
        service.phases.answers = lambda: again
        assert await service.ask(phase) == (200, again.model_dump(mode="json"))
        assert [name for name, _, _ in service.phases.given] == [phase, phase]


async def test_an_error_of_the_verifier_s_own_is_named_by_its_kind_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def breaks() -> Any:
        raise RuntimeError(UNIT)

    async with served(tmp_path) as service:
        service.phases.answers = breaks
        with caplog.at_level(logging.DEBUG, logger="potka"):
            assert await service.ask() == (500, {"detail": "internal_error"})
        assert "final ended with an error of its own: RuntimeError" in caplog.messages
        assert UNIT not in caplog.text
        # No end is told that was none, and the run is not held by it.
        assert len(service.fake.taken) == 1
        service.phases.answers = lambda: FAILED
        assert (await service.ask())[0] == 200


@pytest.mark.parametrize("word", ["artifact_unavailable", "time_too_short"])
async def test_a_word_of_the_work_s_own_is_the_answer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, word: str
) -> None:
    def refuses() -> Any:
        raise Refused(word)

    async with served(tmp_path) as service:
        service.phases.answers = refuses
        with caplog.at_level(logging.DEBUG, logger="potka"):
            status, said = await service.ask()
        assert (status, said) == (Refused.STATUS[word], Refused(word).body())
        assert f"final has no result: {word}" in caplog.messages
        assert len(service.fake.taken) == 1


async def test_the_stop_ends_a_phase_early_and_waits_for_it(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        life = service.verifier.running()
        await life.__aenter__()
        service.phases.go.clear()
        caller = asyncio.ensure_future(service.ask())
        await until(lambda: service.phases.given)
        limit = service.phases.given[0][2]
        stopping = asyncio.ensure_future(life.__aexit__(None, None, None))
        await until(lambda: limit.left() == 0)
        await asyncio.sleep(0.05)
        assert not stopping.done()
        service.phases.go.set()
        await stopping
        assert dict(service.fake.taken[-1].data)["phase"] == "final"
        assert (await caller)[0] == 200


async def test_a_phase_s_time_runs_while_it_waits_for_a_thread(tmp_path: Path) -> None:
    async with served(tmp_path, threads=1) as service:
        service.phases.go.clear()
        first = asyncio.ensure_future(service.ask())
        await until(lambda: service.phases.given)
        second = asyncio.ensure_future(service.ask(run_id=new_id(), timeout_s=1))
        await asyncio.sleep(0.6)
        assert len(service.phases.given) == 1
        service.phases.go.set()
        await asyncio.gather(first, second)
        assert service.phases.given[1][2].left() < 0.5


async def test_the_work_s_own_log_lines_name_the_run(tmp_path: Path) -> None:
    seen: list[Any] = []

    class Seen(Phases):
        def __call__(
            self, phase: Phase, asked: Restricted[Asked], limit: Limit, left: Left
        ) -> Model:
            seen.append((dict(CONTEXT.get()), threading.current_thread().name[:5]))
            return super().__call__(phase, asked, limit, left)

    async with served(tmp_path, work=Seen()) as service:
        assert (await service.ask())[0] == 200
    assert seen == [({"run_id": RUN}, "phase")]


# The poll


async def test_a_poll_goes_on_by_itself_and_says_what_it_saw_when_it_is_stopped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with served(tmp_path) as service:
        with caplog.at_level(logging.DEBUG, logger="potka"):
            before = now()
            status, said = await service.ask(START, timeout_s=90)
            assert status == 200 and said["started_at"]["monotonic_ns"] >= before.monotonic_ns
            await until(lambda: service.phases.polls)
            ((asked, ends, whole),) = service.phases.polls
            assert asked.reveal().model_dump(mode="json") == body(START, timeout_s=90)
            # A round that has begun in the poll's time has all of its own beside it.
            assert 80 < ends.left() <= 90 and 168 < whole.left() <= 178
            # While there is a poll the run takes nothing else, and another run what it likes.
            for asks in (*PHASES, START):
                assert await service.ask(asks) == (409, {"detail": "poll_running"})
            assert (await service.ask(run_id=new_id()))[0] == 200
            assert await service.ask(STOP) == (200, seen(skipped=1).model_dump(mode="json"))
        assert ends.over() == "broken" and whole.over() is None
        assert await service.ask(STOP) == (404, {"detail": "no_poll"})
        assert (await service.ask())[0] == 200
        assert {"poll begins"} <= set(caplog.messages)
        assert UNIT not in caplog.text and "unit_state" not in caplog.text
        assert [one.type for one in service.fake.taken] == [
            "potka.verify.started",
            *["potka.verify.phase"] * 2,
        ]


async def test_the_stop_of_a_poll_waits_for_its_round(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        service.phases.go.clear()
        await service.ask(START)
        stopping = asyncio.ensure_future(service.ask(STOP))
        await until(lambda: service.phases.polls and service.phases.polls[0][1].left() == 0)
        for asks in ("final", STOP, START):
            assert await service.ask(asks) == (409, {"detail": "call_in_flight"})
        assert not stopping.done()
        service.phases.go.set()
        assert (await stopping)[0] == 200


async def test_a_stop_goes_on_without_its_caller_and_gives_what_it_saw_to_no_other(
    tmp_path: Path,
) -> None:
    async with served(tmp_path) as service:
        service.phases.go.clear()
        await service.ask(START)
        caller = asyncio.ensure_future(service.ask(STOP))
        await until(lambda: service.phases.polls and service.phases.polls[0][1].left() == 0)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert await service.ask(STOP) == (409, {"detail": "call_in_flight"})
        service.phases.go.set()
        await until(lambda: not service.verifier._runs._running)
        assert await service.ask(STOP) == (404, {"detail": "no_poll"})
        assert (await service.ask("final"))[0] == 200


async def test_a_poll_waits_for_no_thread_of_another_run(tmp_path: Path) -> None:
    async with served(tmp_path, threads=1) as service:
        other = new_id()
        for run_id in (RUN, other):
            await service.ask(START, run_id=run_id)
        await until(lambda: len(service.phases.polls) == 2)
        assert (await service.ask(STOP, run_id=other))[0] == 200
        assert (await service.ask(run_id=other))[0] == 200


async def test_a_poll_s_end_never_waits_for_its_thread_in_the_loop(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        service.phases.go.clear()
        await service.ask(START)
        await until(lambda: service.phases.polls)
        ended, poll = service.verifier._polls[RUN]

        def ends() -> None:
            ended.set()
            service.phases.go.set()

        # A loop that did wait for the thread would be held until then.
        held = threading.Timer(3, ends)
        held.start()
        began = time.monotonic()
        poll.cancel()
        await asyncio.wait([poll])
        took = time.monotonic() - began
        held.cancel()
        ends()
        assert poll.cancelled() and took < 2


async def test_a_poll_whose_time_has_ended_keeps_its_answer_for_the_stop(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        await service.ask(START, timeout_s=1)
        poll = service.verifier._polls[RUN][1]
        await asyncio.wait([poll], timeout=5)
        assert poll.done()
        assert await service.ask("final") == (409, {"detail": "poll_running"})
        assert (await service.ask(STOP))[0] == 200
        assert service.verifier._polls == {}


async def test_a_poll_that_ended_with_an_error_is_over_with_its_stop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with served(tmp_path) as service:
        service.phases.polls = None  # type: ignore[assignment]
        assert (await service.ask(START))[0] == 200
        assert await service.ask(STOP) == (500, {"detail": "internal_error"})
        assert await service.ask(STOP) == (404, {"detail": "no_poll"})
    assert "poll ended with an error of its own: AttributeError" in caplog.messages


async def test_the_stop_of_the_service_ends_every_poll_and_waits_for_it(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        life = service.verifier.running()
        await life.__aenter__()
        service.phases.go.clear()
        for run_id in (RUN, new_id()):
            await service.ask(START, run_id=run_id)
        await until(lambda: len(service.phases.polls) == 2)
        stopping = asyncio.ensure_future(life.__aexit__(None, None, None))
        await until(lambda: all(ends.left() == 0 for _, ends, _ in service.phases.polls))
        await asyncio.sleep(0.05)
        assert not stopping.done()
        service.phases.go.set()
        await stopping
        assert all(poll.done() for _, poll in service.verifier._polls.values())


# What a phase leaves behind.


@pytest.mark.parametrize("fault", [None, (500, b""), "silent"])
async def test_what_a_poll_saw_is_told_and_the_poll_goes_on_when_it_is_not_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fault: Any
) -> None:
    monkeypatch.setattr(phases, "AFTERWARDS", 0.3)
    async with served(tmp_path) as service:
        assert await service.verifier.standing.started()
        if fault is not None:
            service.fake.faults["event"] = fault
        since, began = now(), time.monotonic()

        def tells(left: Left) -> None:
            left.event("resolved", since)
            # It is not waited for before all is over.
            assert time.monotonic() - began < 0.25
            left.told()
            service.fake.faults.pop("event", None)

        assert (await worked_with(service, tells))[0] == 200
        # The orchestrator had two seconds of its own.
        assert time.monotonic() - began < 1.7
        told = [(one.type, one.subject, dict(one.data)) for one in service.fake.taken[1:-1]]
    event = ("potka.verify.resolved", RUN, {"run_id": RUN, "since": since.utc})
    assert told == ([event] if fault is None else [])
    assert ("an event of the poll was not taken" in caplog.messages) is (fault is not None)


def row() -> ProbeResult:
    return ProbeResult(
        phase="final",
        probe="unit_state",
        params={"node": "web"},
        passed=True,
        reason=None,
        facts={},
        round=1,
        attempt=1,
        counted=True,
        started_at=now().utc,
        started_ns=1,
        duration_ms=1,
        output_artifact=None,
    )


async def worked_with(service: Served, leaves: Callable[[Left], Any]) -> tuple[int, dict[str, Any]]:
    """The answer to a phase that does LEAVES with what it was given for that."""
    service.phases.answers = lambda: (leaves(service.phases.left[-1]), FAILED)[1]
    return await service.ask()


async def test_an_output_is_kept_once_in_a_phase_and_nothing_is_no_output(tmp_path: Path) -> None:
    names: list[str | None] = []
    async with served(tmp_path) as service:
        outputs = (b"one", b"", b"two", b"one")
        for _ in range(2):
            status, _said = await worked_with(
                service, lambda left: names.extend(left.output(one) for one in outputs)
            )
            assert status == 200
        puts = [path for method, path in service.fake.requests if method == "PUT"]
    one, two = (hashlib.sha256(text).hexdigest() for text in (b"one", b"two"))
    assert names == [one, None, two, one] * 2
    assert puts == [f"/artifacts/{name}" for name in (one, two)] * 2
    assert service.fake.artifacts == {one: b"one", two: b"two"}


async def test_an_output_that_was_not_kept_is_tried_again_when_it_comes_again(
    tmp_path: Path,
) -> None:
    async with served(tmp_path) as service:
        service.fake.faults["artifact"] = (500, b"")
        gone = (503, {"failure": "artifact_unavailable"})
        assert await worked_with(service, lambda left: left.output(b"one")) == gone

        def twice(left: Left) -> None:
            with pytest.raises(Refused, match="artifact_unavailable"):
                left.output(b"one")
            del service.fake.faults["artifact"]
            left.output(b"one")

        assert (await worked_with(service, twice))[0] == 200
        assert list(service.fake.artifacts.values()) == [b"one"]


@pytest.mark.parametrize("stops", [False, True])
async def test_an_output_ends_soon_after_the_time_of_its_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stops: bool
) -> None:
    monkeypatch.setattr(phases, "AFTERWARDS", 0.2)
    async with served(tmp_path) as service:
        assert await service.verifier.standing.started()
        service.fake.faults["artifact"] = "silent"
        if stops:
            service.verifier._stopping.set()
        began = time.monotonic()
        service.phases.answers = lambda: (service.phases.left[-1].output(b"one"), FAILED)[1]
        gone = (503, {"failure": "artifact_unavailable"})
        assert await service.ask(timeout_s=60 if stops else 1) == gone
        # The orchestrator had two seconds of its own.
        assert time.monotonic() - began < 1.7
        # One that answers has its output all the same, when the time is over.
        del service.fake.faults["artifact"]
        service.verifier._stopping.set()
        assert (await service.ask())[0] == 200


async def test_rows_are_the_run_s_and_those_that_were_not_taken_are_a_word(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        rows = (row(), row())
        assert (await worked_with(service, lambda left: left.rows(rows)))[0] == 200
        assert service.rows.taken == [(RUN, rows)]
        service.rows.fails = True
        errors: list[Refused] = []

        def fails(left: Left) -> None:
            try:
                left.rows(rows)
            except Refused as error:
                errors.append(error)
                raise

        gone = (503, {"failure": "database_unavailable"})
        assert await worked_with(service, fails) == gone
        assert errors[0].__cause__ is None and errors[0].__context__ is None
