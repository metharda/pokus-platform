"""A tool's command in a target: how it is run through Incus, and what each end means."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from potka_executor.bundle import bundle_hash
from potka_executor.errors import Failure
from potka_executor.execute import InTarget
from potka_executor.outputs import EMPTY, Stream
from potka_executor.pipeline import Done, Known, NoPermit, Permit, Recorded
from potka_executor.policy import Decision
from potka_executor.sessions import Diagnosed
from potka_incus import client as incus
from potka_incus.environment import ENVIRONMENT
from potka_incus.fake import PIECE, URL, FakeIncus
from potka_incus.inside import Ended, Execution, Inside
from potka_testing.contract import Database
from potka_testing.fake_incus import lab, running
from potka_testing.opa import BUNDLE
from potka_testing.pipelines import Rig, rig
from potka_testing.registrations import INSTANCES, PROBE_CLIENT, REGISTRY, RUN, TOKEN
from potka_tools.arguments import check
from potka_tools.render import render

pytestmark = pytest.mark.anyio
RELEASE = bundle_hash(BUNDLE)
WEB = INSTANCES["web"]
STATUS = {"node": "web", "unit": "nginx.service"}
META = {"rationale": "the unit is stopped", "expected_effect": "it runs", "action_confidence": 7}
STOPPED = Diagnosed(label="service.stopped", confidence=8 / 9)
# The commands of the three tools these tests call, as the registry makes them.
SHOW = ("timeout", "--kill-after=5s", "15s", "systemctl", "status", "--no-pager", "--full")
START = ("timeout", "--kill-after=5s", "120s", "systemctl", "start", "nginx.service")
IS_ACTIVE = ("timeout", "--kill-after=5s", "120s", "systemctl", "is-active", "nginx.service")
CAP, COUNT, GRACE = 1000, 5000, 15


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Lab:
    """A run's instances in an Incus of the tests, and the runner that reaches them.

    Attributes:
        fake: The Incus.
        now: The client's clock, which a scripted command moves on.
        asked: What the runner asked of the client, call by call.
        ends: How the next commands end, by their first words after
            ``timeout``'s three; a command no entry names ends with 0.
        takes: The seconds each command takes, by the same words.
    """

    fake: FakeIncus
    client: incus.Incus | None = None
    now: float = 1000.0
    asked: list[dict[str, Any]] = field(default_factory=list)
    ends: dict[tuple[str, ...], Ended] = field(default_factory=dict)
    takes: dict[tuple[str, ...], float] = field(default_factory=dict)

    def inside(self, instance: str = WEB) -> Inside:
        return self.fake.instance("bench", instance).inside

    def ran(self, instance: str = WEB) -> list[Execution]:
        return self.inside(instance).executions

    def answer(self, inside: Inside, asked: Execution) -> Ended:
        words = asked.argv[3:5]
        self.now += self.takes.get(words, 0.25)
        return self.ends.get(words, Ended(0, b"active\n"))

    def exec_capped(self, name: str, argv: list[str], **more: Any) -> incus.Capped:
        """Ask the client, keeping what was asked."""
        self.asked.append({"name": name, "argv": argv, **more})
        assert self.client is not None
        return self.client.exec_capped(name, argv, **more)

    def runner(self, **more: Any) -> InTarget:
        limits = {"artifact_cap_bytes": CAP, "count_limit_bytes": COUNT, "grace_s": GRACE}
        return InTarget(self, **{**limits, **more})


@pytest.fixture
def targets() -> Iterator[Lab]:
    made = Lab(lab())
    for instance in (*INSTANCES.values(), PROBE_CLIENT):
        running(made.fake, instance)
        made.inside(instance).answer(made.answer)
    # One client for every call, as the service has one.
    transport = made.fake.transport("bench")
    with incus.Incus(URL, "bench", transport=transport, clock=lambda: made.now) as client:
        made.client = client
        yield made


@pytest.fixture
async def made(migrated_database: Database, opa_server: str, targets: Lab) -> AsyncIterator[Rig]:
    async with rig(migrated_database, opa_server, commands=targets.runner()) as ready:
        ready.sessions.diagnosed(RUN, STOPPED)
        yield ready


async def fails(word: str, call: Any) -> None:
    with pytest.raises(Failure) as raised:
        await asyncio.wait_for(call, 20)
    assert (raised.value.failure, raised.value.status) == (word, 503)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def failures(made: Rig) -> list[str]:
    return [str(e.data["failure"]) for e in made.fake.taken if e.type == "potka.exec.failure"]


def calls(made: Rig) -> list[dict[str, Any]]:
    return [dict(e.data) for e in made.fake.taken if e.type == "potka.exec.tool-call"]


async def test_a_command_runs_as_root_in_its_node_with_the_platform_s_environment(
    made: Rig, targets: Lab
) -> None:
    result = await made.agent("get_service_status", STATUS)
    assert (result.status, result.exit_code, result.stdout) == ("ok", 0, "active\n")
    (ran,) = targets.ran()
    assert ran.argv == (*SHOW, "--lines=20", "nginx.service")
    assert (ran.environment, ran.cwd, ran.user, ran.group) == (
        tuple(sorted(ENVIRONMENT.items())),
        None,
        0,
        0,
    )
    # Nothing ran anywhere else.
    assert targets.ran(INSTANCES["db"]) == [] and targets.ran(PROBE_CLIENT) == []
    # The wait is the tool's two limits and the grace; the caps are the service's.
    assert targets.asked == [
        {
            "name": WEB,
            "argv": list(ran.argv),
            "keep": CAP,
            "count": COUNT,
            "environment": dict(ENVIRONMENT),
            "wait": 15 + 5 + GRACE,
        }
    ]
    (row,) = made.rows("executions")
    assert (row["node_alias"], row["instance_name"], row["argv"]) == ("web", WEB, list(ran.argv))
    assert (row["status"], row["exit_code"], row["post_check"]) == ("ok", 0, None)
    # Its records were fetched and removed.
    assert made.fake.artifacts[row["stdout_artifact"]] == b"active\n"
    assert targets.fake.instance("bench", WEB).logs == {}


async def test_a_command_on_the_probe_client_runs_there_and_nowhere_else(
    made: Rig, targets: Lab
) -> None:
    result = await made.agent("http_probe", {"node": "web", "endpoint": "site"})
    assert result.status == "ok"
    (ran,) = targets.ran(PROBE_CLIENT)
    assert ran.argv[3] == "curl" and targets.ran() == []
    assert targets.asked[0]["name"] == PROBE_CLIENT and targets.asked[0]["wait"] == 20 + 5 + GRACE


@pytest.mark.parametrize(
    ("code", "seconds", "status"),
    [
        (0, 1.0, "ok"),
        (1, 1.0, "error"),
        (3, 1.0, "error"),
        (255, 1.0, "error"),
        # The program the model asked for is not there, or cannot be run.
        (126, 0.1, "error"),
        (127, 0.1, "error"),
        # Ended at the time limit, or killed after it.
        (124, 15.0, "timeout"),
        (124, 15.5, "timeout"),
        (137, 20.0, "timeout"),
        (137, 34.0, "timeout"),
        # The same statuses before the limit are the command's own, or another's kill.
        (124, 14.5, "error"),
        (137, 1.0, "error"),
        (137, 14.99, "error"),
    ],
)
async def test_a_command_s_exit_status_is_read_as_its_result_and_the_run_goes_on(
    made: Rig, targets: Lab, code: int, seconds: float, status: str
) -> None:
    targets.ends["systemctl", "status"] = Ended(code, b"out\n", b"err\n")
    targets.takes["systemctl", "status"] = seconds
    result = await made.agent("get_service_status", STATUS)
    assert (result.status, result.exit_code) == (status, code)
    assert (result.stdout, result.stderr, result.post_check) == ("out\n", "err\n", None)
    (row,) = made.rows("executions")
    assert (row["status"], row["exit_code"]) == (status, code)
    assert calls(made)[0]["status"] == status and failures(made) == []
    # A model's result, whatever it is: the run is valid, and its next call runs.
    assert made.run.unusable is False
    targets.ends.clear()
    assert (await made.agent("get_service_status", STATUS)).status == "ok"


async def test_timeout_s_own_failure_is_no_result_and_closes_the_run(
    made: Rig, targets: Lab
) -> None:
    said = b"timeout: cannot set limits\n"
    targets.ends["systemctl", "status"] = Ended(125, b"", said)
    await fails("target_unusable", made.agent("get_service_status", STATUS))
    # No result, and the row of what ran has all that is known of it.
    (row,) = made.rows("executions")
    assert (row["status"], row["exit_code"], row["post_check"]) == ("target_unusable", 125, None)
    assert (row["stdout_artifact"], row["stderr_artifact"], row["truncated"]) == (
        hashlib.sha256(b"").hexdigest(),
        hashlib.sha256(said).hexdigest(),
        False,
    )
    assert made.fake.artifacts[row["stderr_artifact"]] == said
    assert made.run.unusable is True and failures(made) == ["target_unusable"]
    assert calls(made) == []


@pytest.mark.parametrize(("code", "kept"), [(-1, -1), (256, 256), (2**31, None), (-(2**40), None)])
async def test_a_status_no_command_under_timeout_has_closes_the_run(
    made: Rig, targets: Lab, code: int, kept: int | None
) -> None:
    targets.ends["systemctl", "status"] = Ended(code, b"out\n", b"")
    await fails("target_unusable", made.agent("get_service_status", STATUS))
    (row,) = made.rows("executions")
    # The status is kept when a row can hold it; the outputs are kept in any case.
    assert (row["status"], row["exit_code"]) == ("target_unusable", kept)
    assert made.fake.artifacts[row["stdout_artifact"]] == b"out\n"
    assert made.run.unusable is True and calls(made) == []


async def test_a_command_that_outlives_its_wait_closes_the_run(made: Rig, targets: Lab) -> None:
    with targets.fake.outliving():
        await fails("target_unusable", made.agent("get_service_status", STATUS))
    # It was started, and Incus goes on with it: its records stay there.
    assert len(targets.ran()) == 1 and len(targets.fake.instance("bench", WEB).logs) == 2
    (row,) = made.rows("executions")
    assert (row["status"], row["exit_code"]) == ("target_unusable", None)
    assert made.run.unusable is True and failures(made) == ["target_unusable"]
    # Every later call of the run answers the same, and nothing more is started.
    await fails("target_unusable", made.agent("get_service_status", STATUS))
    assert len(targets.ran()) == 1 and made.counts() == (1, 1, 1)


@dataclass
class Broken:
    """A client whose one call ends as an error."""

    error: Exception
    asked: int = 0

    def exec_capped(self, name: str, argv: list[str], **more: Any) -> incus.Capped:
        self.asked += 1
        raise self.error


def lost(status: int) -> incus.OutputLost:
    """The client's error for a command that ended with STATUS and whose output is gone."""
    return incus.OutputLost("GET /1.0/instances/t-4f9a1c/logs: 500", 500, status)


@pytest.mark.parametrize(
    ("error", "word", "code"),
    [
        (incus.OperationTimeout("exec: not ended after 35 s", {}), "target_unusable", None),
        # It may run: no answer came to the request, or the wait for its end broke.
        (
            incus.Unsettled("POST /1.0/instances/t-4f9a1c/exec: ReadTimeout"),
            "target_unusable",
            None,
        ),
        # It ran, and the client knows how it ended.
        (lost(3), "output_lost", 3),
        (lost(0), "output_lost", 0),
        # With its output lost too, a status that is no result says the same of the target.
        (lost(125), "target_unusable", 125),
        (lost(256), "target_unusable", 256),
        (lost(-1), "target_unusable", -1),
        (lost(2**31), "target_unusable", None),
        (
            incus.Unreachable("POST /1.0/instances/t-4f9a1c/exec: ConnectError"),
            "incus_unavailable",
            None,
        ),
        (incus.Forbidden("POST /1.0/instances/t-4f9a1c/exec: 403", 403), "incus_unavailable", None),
        (incus.NotFound("POST /1.0/instances/t-4f9a1c/exec: 404", 404), "incus_unavailable", None),
        (incus.OperationFailed("Executing command: failed", {}), "incus_unavailable", None),
        (incus.WrongKind("/a: a directory, not a file", "directory"), "incus_unavailable", None),
        (incus.IncusError("an answer that is not in Incus's form", 200), "incus_unavailable", None),
    ],
)
async def test_the_client_s_error_is_a_failure_by_its_word_and_carries_nothing_of_it(
    migrated_database: Database, opa_server: str, error: Exception, word: str, code: int | None
) -> None:
    broken = Broken(error)
    runner = InTarget(broken, artifact_cap_bytes=CAP, count_limit_bytes=COUNT, grace_s=GRACE)
    async with rig(migrated_database, opa_server, commands=runner) as made:
        # The failure is raised with no cause: the client's text names the instance.
        await fails(word, made.agent("get_service_status", STATUS))
        (row,) = made.rows("executions")
        assert (row["status"], row["exit_code"]) == (word, code)
        assert (row["stdout_artifact"], row["post_check"]) == (None, None)
        assert failures(made) == [word] and broken.asked == 1
        # Only a target that is unusable closes the run.
        assert made.run.unusable is (word == "target_unusable")


async def test_the_runner_s_own_failure_has_no_cause_whoever_calls_it(made: Rig) -> None:
    lost = incus.OutputLost(f"GET /1.0/instances/{WEB}/logs: 500", 500, 0)
    runner = InTarget(Broken(lost), artifact_cap_bytes=CAP, count_limit_bytes=COUNT, grace_s=GRACE)
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(made, admitted, "get_service_status", STATUS)
        command = render(permit.call)
        assert command is not None
        permit.use()
        with pytest.raises(Failure) as raised:
            await runner(permit, command, WEB)
    # Not only because the pipeline raises a failure anew: the runner's own carries nothing.
    assert raised.value.failure == "output_lost"
    assert raised.value.__cause__ is None and raised.value.__context__ is None


async def test_the_real_client_s_failures_end_as_the_same_words(made: Rig, targets: Lab) -> None:
    exec_path = f"/1.0/instances/{WEB}/exec"
    with targets.fake.refusing("POST", exec_path, 403, "not authorized"):
        await fails("incus_unavailable", made.agent("get_service_status", STATUS))
    with targets.fake.failing("Failed to run the command"):
        await fails("incus_unavailable", made.agent("get_service_status", STATUS))
    # A record that cannot be fetched: the command ran, and its output is gone.
    record = f"/1.0/instances/{WEB}/logs/exec-output/exec_{_operation(targets.fake)}.stdout"
    with targets.fake.refusing("GET", record, 500, "busy"):
        await fails("output_lost", made.agent("get_service_status", STATUS))
    # The request to run it was never sent: nothing runs.
    with targets.fake.losing(httpx.ConnectError("refused")):
        await fails("incus_unavailable", made.agent("get_service_status", STATUS))
    assert [(row["status"], row["exit_code"]) for row in made.rows("executions")] == [
        ("incus_unavailable", None),
        ("incus_unavailable", None),
        ("output_lost", 0),
        ("incus_unavailable", None),
    ]
    assert made.run.unusable is False
    assert (await made.agent("get_service_status", STATUS)).status == "ok"


async def test_a_command_of_which_it_is_not_known_whether_it_runs_closes_the_run(
    made: Rig, targets: Lab
) -> None:
    # No answer came to the request to run it: it may have been taken all the same.
    with targets.fake.losing(httpx.ReadTimeout("no answer")):
        await fails("target_unusable", made.agent("get_service_status", STATUS))
    (row,) = made.rows("executions")
    assert (row["status"], row["exit_code"]) == ("target_unusable", None)
    assert made.run.unusable is True and failures(made) == ["target_unusable"]
    await fails("target_unusable", made.agent("get_service_status", STATUS))
    assert targets.ran() == []


def _operation(fake: FakeIncus) -> str:
    """The identifier of the operation FakeIncus starts next: it numbers them."""
    last = max(asked.path.split("/")[3] for asked in fake.asked if "/operations/" in asked.path)
    return str(uuid.UUID(int=uuid.UUID(last).int + 1))


# The tool's check after its command.


async def test_the_tool_s_check_runs_after_its_command_where_the_command_ran(
    made: Rig, targets: Lab
) -> None:
    result = await made.agent("start_service", STATUS, META)
    assert (result.status, result.exit_code) == ("ok", 0)
    assert result.post_check is not None
    assert result.post_check.model_dump() == {"exit_code": 0, "stdout": "active\n", "stderr": ""}
    first, second = targets.ran()
    assert (first.argv, second.argv) == (START, IS_ACTIVE)
    # The check runs as the command does: as root, with the same environment and wait.
    assert (second.environment, second.user, second.cwd) == (first.environment, 0, None)
    assert [asked["wait"] for asked in targets.asked] == [120 + 5 + GRACE] * 2
    # No more of the check's outputs is kept than its result shows, nor than the cap.
    assert [(asked["keep"], asked["count"]) for asked in targets.asked] == [
        (CAP, COUNT),
        (min(16384, CAP), COUNT),
    ]
    # One row for the call's work: the command's, with the check's result in it.
    (row,) = made.rows("executions")
    assert (row["argv"], row["status"]) == (list(START), "ok")
    assert row["post_check"] == {"exit_code": 0, "stdout": "active\n", "stderr": ""}


@pytest.mark.parametrize("code", [1, 3, 124, 126, 127, 137, 255])
async def test_the_check_s_result_is_told_as_it_is_whatever_its_status(
    made: Rig, targets: Lab, code: int
) -> None:
    # The command failed, and the check says how things are after it.
    targets.ends["systemctl", "start"] = Ended(1, b"", b"Job for nginx.service failed\n")
    targets.ends["systemctl", "is-active"] = Ended(code, b"failed\n", b"")
    targets.takes["systemctl", "is-active"] = 200.0
    result = await made.agent("start_service", STATUS, META)
    assert (result.status, result.exit_code) == ("error", 1)
    assert result.post_check is not None
    assert (result.post_check.exit_code, result.post_check.stdout) == (code, "failed\n")
    assert made.run.unusable is False and failures(made) == []
    assert made.rows("executions")[0]["post_check"]["exit_code"] == code


async def test_no_check_runs_after_a_command_that_reached_its_time_limit(
    made: Rig, targets: Lab
) -> None:
    targets.ends["systemctl", "start"] = Ended(124, b"Starting\n", b"")
    targets.takes["systemctl", "start"] = 120.0
    result = await made.agent("start_service", STATUS, META)
    assert (result.status, result.exit_code, result.post_check) == ("timeout", 124, None)
    assert [ran.argv for ran in targets.ran()] == [START]
    # Carried out, so counted, though it did not end by itself.
    assert made.run.mutating_calls == 1 and made.run.unusable is False


async def test_a_check_that_cannot_be_run_to_its_end_is_a_failure_of_the_target_s(
    made: Rig, targets: Lab
) -> None:
    targets.ends["systemctl", "start"] = Ended(0, b"started\n", b"")
    targets.ends["systemctl", "is-active"] = Ended(125, b"", b"timeout: failed\n")
    await fails("target_unusable", made.agent("start_service", STATUS, META))
    assert [ran.argv for ran in targets.ran()] == [START, IS_ACTIVE]
    # The command had ended: its row says how, and that its check was started and failed.
    (row,) = made.rows("executions")
    assert (row["status"], row["argv"], row["exit_code"]) == ("target_unusable", list(START), 0)
    assert row["post_check"] == {"failure": "target_unusable"}
    assert made.fake.artifacts[row["stdout_artifact"]] == b"started\n"
    assert made.fake.artifacts[row["stderr_artifact"]] == b""
    assert made.run.unusable is True and made.run.mutating_calls == 1


@dataclass
class Second:
    """The client, whose second command ends as the test says."""

    lab: Lab
    error: Exception | None = None
    seen: int = 0

    def exec_capped(self, name: str, argv: list[str], **more: Any) -> incus.Capped:
        self.seen += 1
        if self.seen < 2:
            return self.lab.exec_capped(name, argv, **more)
        if self.error is not None:
            raise self.error
        with self.lab.fake.outliving():
            return self.lab.exec_capped(name, argv, **more)


@pytest.mark.parametrize(
    ("error", "word"),
    [
        (incus.OutputLost("GET /1.0/instances/t-4f9a1c/logs: 500", 500, 3), "output_lost"),
        (incus.Unreachable("POST /1.0/instances/t-4f9a1c/exec: ConnectError"), "incus_unavailable"),
        (incus.Unsettled("GET /1.0/operations/1/wait: ReadTimeout"), "target_unusable"),
    ],
)
async def test_a_check_s_failure_leaves_the_command_s_end_in_its_row(
    migrated_database: Database, opa_server: str, targets: Lab, error: Exception, word: str
) -> None:
    targets.ends["systemctl", "start"] = Ended(1, b"x" * (CAP + 5), b"Job failed\n")
    runner = InTarget(
        Second(targets, error), artifact_cap_bytes=CAP, count_limit_bytes=COUNT, grace_s=GRACE
    )
    async with rig(migrated_database, opa_server, commands=runner) as made:
        made.sessions.diagnosed(RUN, STOPPED)
        await fails(word, made.agent("start_service", STATUS, META))
        (row,) = made.rows("executions")
        # The command's own status and outputs, cut as they were; the check's failure by its word.
        assert (row["status"], row["exit_code"], row["truncated"]) == (word, 1, True)
        assert row["post_check"] == {"failure": word}
        assert made.fake.artifacts[row["stdout_artifact"]] == b"x" * CAP
        assert made.fake.artifacts[row["stderr_artifact"]] == b"Job failed\n"
        # It was carried out and counted; only an unusable target closes the run.
        assert made.run.mutating_calls == 1 and failures(made) == [word]
        assert made.run.unusable is (word == "target_unusable")


async def test_a_failure_knows_only_what_a_row_can_hold_and_a_handler_s_has_no_status(
    migrated_database: Database, opa_server: str
) -> None:
    for status in (2**31, -(2**31) - 1, True, 1.0):
        with pytest.raises(ValueError, match=r"^not a status a row can hold$"):
            Known("output_lost", exit_code=status)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=r"^not a failure of the closed list$"):
        Known("lost")  # type: ignore[arg-type]
    # It is answered as any failure: by its word and nothing else.
    known = Known("output_lost", exit_code=-(2**31), outputs=(Stream.whole(b"secret"), EMPTY))
    assert (known.failure, known.status, str(known)) == ("output_lost", 503, "output_lost")
    assert known.body() == {"failure": "output_lost"} and "secret" not in repr(known)

    async def handler(permit: Permit) -> Done:
        raise Known("incus_unavailable", exit_code=3, outputs=(Stream.whole(b"a"), EMPTY))

    async with rig(migrated_database, opa_server, handlers={"list_nodes": handler}) as made:
        await fails("incus_unavailable", made.agent("list_nodes", {}))
        (row,) = made.rows("executions")
        # A handler's own work has no command: no status and no outputs of one.
        assert (row["status"], row["exit_code"], row["argv"]) == ("incus_unavailable", None, [])
        assert row["stdout_artifact"] is None and made.fake.artifacts == {}


async def test_outputs_that_are_not_taken_leave_the_failure_s_row_with_the_status(
    made: Rig, targets: Lab, caplog: pytest.LogCaptureFixture
) -> None:
    targets.ends["systemctl", "status"] = Ended(125, b"out\n", b"")
    made.fake.faults["artifact"] = (500, b"")
    await fails("target_unusable", made.agent("get_service_status", STATUS))
    (row,) = made.rows("executions")
    assert (row["status"], row["exit_code"], row["stdout_artifact"], row["stderr_artifact"]) == (
        "target_unusable",
        125,
        None,
        None,
    )
    # Nothing was kept, so nothing is said to be cut; the failure is the work's own.
    assert row["truncated"] is False and made.fake.artifacts == {}
    assert made.run.unusable is True and failures(made) == ["target_unusable"]
    said = [record.getMessage() for record in caplog.records]
    assert "the outputs of work that ended as target_unusable were not kept" in said


async def test_a_check_that_outlives_its_wait_closes_the_run_like_a_command(
    migrated_database: Database, opa_server: str, targets: Lab
) -> None:
    runner = InTarget(
        Second(targets), artifact_cap_bytes=CAP, count_limit_bytes=COUNT, grace_s=GRACE
    )
    async with rig(migrated_database, opa_server, commands=runner) as made:
        made.sessions.diagnosed(RUN, STOPPED)
        await fails("target_unusable", made.agent("start_service", STATUS, META))
        assert [ran.argv for ran in targets.ran()] == [START, IS_ACTIVE]
        (row,) = made.rows("executions")
        assert (row["status"], row["argv"], row["exit_code"]) == ("target_unusable", list(START), 0)
        assert row["post_check"] == {"failure": "target_unusable"}
        # The command's outputs, as the tests' Incus gives them for a command it knows nothing of.
        assert made.fake.artifacts[row["stdout_artifact"]] == b"active\n"
        assert made.fake.artifacts[row["stderr_artifact"]] == b""
        assert made.run.unusable is True and failures(made) == ["target_unusable"]


@pytest.mark.parametrize(
    ("size", "sized", "marker"),
    [
        (50_000, True, "[truncated 33616 bytes]"),
        # Without a stated length the rest is counted, unkept, to the count's limit.
        (50_000, False, "[truncated 33616 bytes]"),
        (400_000, False, "[truncated at least 283616 bytes]"),
    ],
)
async def test_a_check_s_long_output_is_kept_to_what_its_result_shows_and_the_cut_is_said(
    migrated_database: Database, opa_server: str, targets: Lab, size: int, sized: bool, marker: str
) -> None:
    # A service whose cap is far above what a tool's result shows.
    runner = InTarget(targets, artifact_cap_bytes=100_000, count_limit_bytes=300_000, grace_s=GRACE)
    targets.ends["systemctl", "is-active"] = Ended(0, b"line\n" * (size // 5), b"")
    targets.fake.sized = sized
    async with rig(migrated_database, opa_server, commands=runner) as made:
        made.sessions.diagnosed(RUN, STOPPED)
        result = await made.agent("start_service", STATUS, META)
        assert result.post_check is not None and result.truncated is True
        shown = result.post_check.stdout
        assert shown == "line\n" * (16384 // 5) + "line" + "\n" + marker
        assert made.rows("executions")[0]["truncated"] is True
        assert made.rows("executions")[0]["post_check"]["stdout"] == shown
        # The tool's own limit, not the cap of an artifact: the check's outputs are none.
        assert [(asked["keep"], asked["count"]) for asked in targets.asked] == [
            (100_000, 300_000),
            (16384, 300_000),
        ]
        assert len(made.fake.artifacts) == 2
        # No more was taken from Incus than a piece beyond what is kept or counted.
        taken = targets.fake.instance("bench", WEB).taken
        most = max(count for name, count in taken.items() if name.endswith(".stdout"))
        assert 16384 <= most <= min(size, (16384 if sized else 300_000) + PIECE)


# The caps: no more is kept than the cap, and a cut is never silent.


@pytest.mark.parametrize(
    ("size", "sized", "said", "at_least", "marker"),
    [
        (3000, True, 3000, False, "[truncated 2000 bytes]"),
        (3000, False, 3000, False, "[truncated 2000 bytes]"),
        (9000, True, 9000, False, "[truncated 8000 bytes]"),
        # No length was stated, and the count stopped at its limit.
        (9000, False, COUNT, True, "[truncated at least 4000 bytes]"),
        (5 * PIECE, True, 5 * PIECE, False, f"[truncated {5 * PIECE - CAP} bytes]"),
    ],
)
async def test_an_output_over_the_cap_is_kept_to_the_cap_and_the_event_says_what_was_cut(
    made: Rig, targets: Lab, size: int, sized: bool, said: int, at_least: bool, marker: str
) -> None:
    content = bytes(65 + index % 26 for index in range(size))
    targets.ends["systemctl", "status"] = Ended(0, content, b"warn\n")
    targets.fake.sized = sized
    result = await made.agent("get_service_status", STATUS)
    kept = content[:CAP]
    # The model is given what was kept, and told how much there was beyond it.
    assert result.stdout == f"{kept.decode()}\n{marker}" and result.truncated is True
    assert result.stderr == "warn\n"
    (told,) = calls(made)
    assert told["stdout"] == {
        "size": said,
        "at_least": at_least,
        "kept": CAP,
        "sha256": hashlib.sha256(kept).hexdigest(),
        "cut": True,
    }
    assert told["stderr"] == {
        "size": 5,
        "at_least": False,
        "kept": 5,
        "sha256": hashlib.sha256(b"warn\n").hexdigest(),
        "cut": False,
    }
    # The artifact is what was kept, by its own name.
    (row,) = made.rows("executions")
    assert row["truncated"] is True
    assert made.fake.artifacts[row["stdout_artifact"]] == kept
    # No more was taken from Incus than a piece beyond what the cap or the count needs.
    taken = targets.fake.instance("bench", WEB).taken
    (out,) = (count for name, count in taken.items() if name.endswith(".stdout"))
    assert out <= min(size, (CAP if sized else COUNT) + PIECE)


async def test_an_output_within_the_cap_is_whole_and_no_cut_is_said(
    made: Rig, targets: Lab
) -> None:
    content = b"x" * CAP
    targets.ends["systemctl", "status"] = Ended(0, content, b"")
    for sized in (True, False):
        targets.fake.sized = sized
        result = await made.agent("get_service_status", STATUS)
        assert (result.stdout, result.truncated) == (content.decode(), False)
    assert [told["stdout"]["cut"] for told in calls(made)] == [False, False]
    assert [told["stdout"]["size"] for told in calls(made)] == [CAP, CAP]


# The permit, and where the work is done.


def permit_for(made: Rig, admitted: Any, tool: str, args: dict[str, str]) -> Permit:
    found = REGISTRY.tool(tool)
    assert found is not None
    call = check(found, args, admitted.run.context)
    allowed = Decision(effect="allow", rule_id="read_only", reason="read_only", bundle_hash=RELEASE)
    return Permit(admitted, Recorded(1, allowed, call), None, RELEASE)


async def test_nothing_is_run_without_a_permit_whose_work_was_started_for_this_very_command(
    made: Rig, targets: Lab
) -> None:
    runner = targets.runner()
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(made, admitted, "get_service_status", STATUS)
        command = render(permit.call)
        assert command is not None
        # The permit is there, and its work was not started.
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await runner(permit, command, WEB)
        permit.use()
        # Another call's command, and another instance than the call's node.
        other = render(
            check(permit.call.tool, {"node": "web", "unit": "webapp.service"}, made.run.context)
        )
        probe = render(
            permit_for(made, admitted, "http_probe", {"node": "web", "endpoint": "site"}).call
        )
        assert other is not None and probe is not None
        for wrong, where in (
            (other, WEB),
            (probe, PROBE_CLIENT),
            (command, INSTANCES["db"]),
            (command, PROBE_CLIENT),
            (command, "t-000000"),
        ):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await runner(permit, wrong, where)
        assert targets.asked == [] and targets.ran() == []
        done = await runner(permit, command, WEB)
        assert (done.status, done.exit_code) == ("ok", 0) and len(targets.ran()) == 1


async def test_a_command_runs_off_the_event_loop(made: Rig, targets: Lab) -> None:
    idents: list[int] = []

    def where(inside: Inside, asked: Execution) -> Ended:
        idents.append(threading.get_ident())
        return Ended(0)

    targets.inside().answer(where)
    await made.agent("get_service_status", STATUS)
    assert len(idents) == 1 and threading.get_ident() not in idents


async def test_a_call_ended_from_outside_leaves_its_command_to_end_and_its_run_closed(
    made: Rig, targets: Lab
) -> None:
    started, release = threading.Event(), threading.Event()

    def held(inside: Inside, asked: Execution) -> Ended:
        started.set()
        assert release.wait(20)
        return Ended(0, b"late\n")

    targets.inside().answer(held)
    calling = asyncio.ensure_future(made.agent("get_service_status", STATUS))
    assert await asyncio.to_thread(started.wait, 20)
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    # What the command does from here is not known to the call: the run is closed.
    assert made.run.unusable is True and made.rows("executions") == []
    release.set()
    # The thread waits for the command's end, fetches its records and removes them.
    web = targets.fake.instance("bench", WEB)
    for _ in range(2000):
        if len(web.taken) == 2 and web.logs == {}:
            break
        await asyncio.sleep(0.01)
    assert len(web.taken) == 2 and web.logs == {}
    await fails("target_unusable", made.agent("get_service_status", STATUS))


async def test_the_commands_wait_in_the_threads_the_runner_was_given(
    migrated_database: Database, opa_server: str, targets: Lab
) -> None:
    names: list[str] = []

    def where(inside: Inside, asked: Execution) -> Ended:
        names.append(threading.current_thread().name)
        return Ended(0)

    targets.inside().answer(where)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="commands") as threads:
        runner = targets.runner(threads=threads)
        async with rig(migrated_database, opa_server, commands=runner) as made:
            await made.agent("get_service_status", STATUS)
    assert names == ["commands_0"]


@pytest.mark.parametrize("limits", [(0, 5), (10, 5), (True, 5), (5, None)])
def test_a_runner_is_made_only_with_a_cap_and_a_count_that_is_no_less(limits: Any) -> None:
    make: Callable[[], InTarget] = lambda: InTarget(  # noqa: E731
        Broken(RuntimeError()),
        artifact_cap_bytes=limits[0],
        count_limit_bytes=limits[1],
        grace_s=GRACE,
    )
    with pytest.raises(ValueError, match=r"^not the limits of a capped read"):
        make()


@pytest.mark.parametrize("grace", [0, -1, True, 1.5, None])
def test_a_runner_is_made_only_with_a_grace_of_whole_seconds(grace: Any) -> None:
    with pytest.raises(ValueError, match=r"^not the seconds of a grace$"):
        InTarget(
            Broken(RuntimeError()), artifact_cap_bytes=CAP, count_limit_bytes=COUNT, grace_s=grace
        )
