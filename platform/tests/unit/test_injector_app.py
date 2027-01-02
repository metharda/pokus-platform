"""The injector's service: its three phases on its socket, one at a time for a run."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from potka_core.ids import new_id
from potka_core.limits import Limit
from potka_core.logging import CONTEXT
from potka_core.restricted import Restricted
from potka_injector.phases import PHASES, Failure, Outcome
from potka_injector.requests import Asked
from potka_injector.settings import BODY_LIMIT
from potka_testing.injector import RUN, UNIT, body, served

pytestmark = pytest.mark.anyio
FAILED = Outcome(
    done=False,
    record={"steps": [UNIT]},
    failure=Failure(cause="not_applied", step=0, alias="web", reason="failed", status=3),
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


async def test_each_phase_is_done_once_asked_and_told_to_the_orchestrator(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        for phase in PHASES:
            service.phases.outcome = Outcome(done=True, record={"phase": phase})
            assert await service.ask(phase) == (200, {"done": True, "record": {"phase": phase}})
        assert [(phase, run) for phase, run, _, _ in service.phases.given] == [
            (phase, RUN) for phase in ("setup", "inject", "cleanup-traces")
        ]
        asked = service.phases.given[0][2]
        assert isinstance(asked, Restricted) and isinstance(asked.reveal(), Asked)
        assert asked.reveal().model_dump(mode="json") == body()
        assert 50 < service.phases.given[0][3].left() <= 60
        assert all(name.startswith("phase") for name in service.phases.seen)
        started, *ended = service.fake.taken
        assert started.type == "potka.inject.started"
        assert [(e.type, e.subject, dict(e.data)) for e in ended] == [
            ("potka.inject.phase", RUN, {"run_id": RUN, "phase": phase, "done": True})
            for phase in PHASES
        ]


async def test_a_phase_that_was_not_done_is_an_answer_and_only_there_is_its_reason(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with served(tmp_path) as service:
        service.phases.outcome = FAILED
        with caplog.at_level(logging.DEBUG, logger="potka"):
            status, said = await service.ask()
        assert (status, said["done"], said["record"]) == (200, False, {"steps": [UNIT]})
        assert said["failure"] == {
            "cause": "not_applied",
            "step": 0,
            "alias": "web",
            "reason": "failed",
            "program": None,
            "status": 3,
        }
        event = service.fake.taken[-1]
        assert dict(event.data) == {"run_id": RUN, "phase": "setup", "done": False}
    lines = [record.getMessage() for record in caplog.records]
    assert "setup begins" in lines
    assert next(line for line in lines if line.startswith("setup ended after")).endswith(
        " s: not_applied"
    )
    assert UNIT not in caplog.text and "web" not in caplog.text
    assert UNIT not in repr(FAILED) and "not_applied" not in repr(FAILED)


async def test_what_is_no_request_reaches_no_target(tmp_path: Path) -> None:
    assert BODY_LIMIT == 1_048_576
    async with served(tmp_path) as service:
        refused = (422, {"detail": "bad_request"})
        assert await service.ask(scenario="001") == refused
        assert await service.ask(run_id="not-a-run") == refused
        for content in (b"", b"[]", json.dumps(body()).encode() + b" " * BODY_LIMIT):
            answer = await service.http.post(f"/runs/{RUN}/inject", content=content)
            assert (answer.status_code, answer.json()) == refused
        assert await service.ask("verify") == (404, {"detail": "not_found"})
        answer = await service.http.get(f"/runs/{RUN}/inject")
        assert (answer.status_code, answer.json()) == (405, {"detail": "method_not_allowed"})
        assert service.phases.given == [] and len(service.fake.taken) == 1


async def test_no_phase_begins_before_the_orchestrator_knows_of_the_start(tmp_path: Path) -> None:
    async with served(tmp_path, fault=(500, b"")) as service:
        unknown = (503, {"failure": "events_unavailable"})
        assert await service.ask() == unknown
        assert service.phases.given == []
        del service.fake.faults["event"]
        assert (await service.ask())[0] == 200


async def test_an_end_the_orchestrator_was_not_told_of_is_no_result(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        assert await service.injector.standing.started()
        service.fake.faults["event"] = (500, b"")
        assert await service.ask() == (503, {"failure": "events_unavailable"})
        assert len(service.phases.given) == 1


async def test_a_phase_is_done_once_and_after_the_one_before_it(tmp_path: Path) -> None:
    taken, another = (409, {"detail": "phase_taken"}), (409, {"detail": "another_instance"})
    async with served(tmp_path) as service:
        # A run that this start of the service does not know begins with its setup.
        assert await service.ask("inject") == await service.ask("cleanup-traces") == taken
        assert (await service.ask("setup"))[0] == 200
        assert await service.ask("setup") == await service.ask("cleanup-traces") == taken
        assert await service.ask("inject", inject=[]) == another
        # Another time is no other request, and a refusal takes no phase.
        assert (await service.ask("inject", timeout_s=61))[0] == 200
        assert await service.ask("inject") == await service.ask("setup") == taken
        assert (await service.ask("cleanup-traces"))[0] == 200
        for phase in PHASES:
            assert await service.ask(phase) == taken
        assert [phase for phase, _, _, _ in service.phases.given] == list(PHASES)
        assert (await service.ask("setup", run_id=new_id()))[0] == 200


@pytest.mark.parametrize("outcome", [FAILED, RuntimeError()], ids=["failed", "broke"])
async def test_after_a_phase_that_was_not_done_there_is_no_other(
    tmp_path: Path, outcome: Any
) -> None:
    async with served(tmp_path) as service:
        service.phases.outcome = outcome
        await service.ask("setup")
        service.phases.outcome = Outcome(done=True, record={})
        for phase in PHASES:
            assert await service.ask(phase) == (409, {"detail": "phase_taken"})
        assert len(service.phases.given) == 1


async def test_a_run_has_one_phase_at_a_time_and_another_run_its_own(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        service.phases.go.clear()
        first = asyncio.ensure_future(service.ask("setup"))
        await until(lambda: len(service.phases.given) == 1)
        for phase in PHASES:
            assert await service.ask(phase) == (409, {"detail": "call_in_flight"})
        other = asyncio.ensure_future(service.ask("setup", run_id=new_id()))
        await until(lambda: len(service.phases.given) == 2)
        service.phases.go.set()
        assert ((await first)[0], (await other)[0]) == (200, 200)
        assert (await service.ask("inject"))[0] == 200


async def test_a_phase_goes_on_when_its_caller_goes_away(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        service.phases.go.clear()
        caller = asyncio.ensure_future(service.ask("setup"))
        await until(lambda: service.phases.given)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert await service.ask("inject") == (409, {"detail": "call_in_flight"})
        service.phases.go.set()
        await until(lambda: len(service.fake.taken) == 2)
        assert dict(service.fake.taken[-1].data)["phase"] == "setup"


async def test_an_error_of_the_injector_s_own_is_named_by_its_kind_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with served(tmp_path) as service:
        service.phases.outcome = RuntimeError(UNIT)
        with caplog.at_level(logging.DEBUG, logger="potka"):
            assert await service.ask() == (500, {"detail": "internal_error"})
        assert "setup ended with an error of its own: RuntimeError" in caplog.messages
        assert UNIT not in caplog.text
        # No end is told that was none, and the run is not held by it: its phase is taken.
        assert len(service.fake.taken) == 1
        assert await service.ask() == (409, {"detail": "phase_taken"})


async def test_the_stop_ends_a_phase_before_its_next_step_and_waits_for_it(tmp_path: Path) -> None:
    async with served(tmp_path) as service:
        life = service.injector.running()
        await life.__aenter__()
        service.phases.go.clear()
        caller = asyncio.ensure_future(service.ask())
        await until(lambda: service.phases.given)
        limit = service.phases.given[0][3]
        assert limit.left() > 50
        stopping = asyncio.ensure_future(life.__aexit__(None, None, None))
        await until(lambda: limit.left() == 0)
        await asyncio.sleep(0.05)
        assert not stopping.done()
        service.phases.go.set()
        await stopping
        # Its end was told before the stop was over.
        assert dict(service.fake.taken[-1].data)["phase"] == "setup"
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
        assert service.phases.given[1][3].left() < 0.5


def test_a_limit_is_over_by_the_clock_and_never_below_nothing() -> None:
    at = [100.0]
    limit = Limit(5, threading.Event(), lambda: at[0])
    assert limit.left() == 5
    # A part of it ends with it at the latest.
    assert (limit.within(3).left(), limit.within(7).left()) == (3, 5)
    at[0] = 104.0
    assert (limit.left(), limit.over()) == (1, None)
    at[0] = 106.0
    assert (limit.left(), limit.over()) == (0, "timeout")


def test_a_rest_ends_with_the_limit_and_with_the_stop() -> None:
    waited: list[float | None] = []

    class Stop(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            waited.append(timeout)
            return True

    limit = Limit(5, Stop(), lambda: 100.0)
    for seconds in (2, 7, -1):
        limit.rest(seconds)
    assert waited == [2, 5, 0]


def test_a_stop_that_comes_while_it_is_asked_for_is_not_told_as_the_time() -> None:
    class Late(threading.Event):
        def is_set(self) -> bool:
            was = super().is_set()
            self.set()
            return was

    limit = Limit(5, Late(), lambda: 100.0)
    assert (limit.over(), limit.over()) == (None, "broken")


@pytest.mark.parametrize(
    "more", [{"done": True, "failure": Failure(cause="timeout")}, {"done": False}]
)
def test_a_phase_is_done_or_has_a_failure(more: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="a phase is done, or it has a failure"):
        Outcome(record={}, **more)


async def test_the_work_s_own_log_lines_name_the_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[Any] = []
    async with served(tmp_path) as service:

        class Seen(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                seen.append(dict(CONTEXT.get()))

        log, handler = logging.getLogger("potka.tests.phases"), Seen()
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        try:
            await service.ask()
        finally:
            log.removeHandler(handler)
            log.setLevel(logging.NOTSET)
    assert seen == [{"run_id": RUN}]
