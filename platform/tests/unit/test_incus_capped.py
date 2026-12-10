"""Reading with a cap: no more is kept than the cap, and the size of the rest is said."""

from __future__ import annotations

import gzip
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st
from potka_incus import client as incus
from potka_incus.fake import PIECE, URL, FakeIncus
from potka_testing.fake_incus import lab, running
from potka_testing.incus import OPERATION, PROJECT, Script, ended, error, started, sync

EXEC = "/1.0/instances/web/exec"
FILES = "/1.0/instances/web/files"
WAIT = f"/1.0/operations/{OPERATION}/wait"
LOGS = "/1.0/instances/web/logs/exec-output"
OUT, ERR = f"{LOGS}/exec_{OPERATION}.stdout", f"{LOGS}/exec_{OPERATION}.stderr"
EMPTY = httpx.Response(200, json={"type": "sync", "status": "Success", "status_code": 200})
OWNED = {"X-Incus-type": "file", "X-Incus-uid": "33", "X-Incus-gid": "0", "X-Incus-mode": "0640"}
TEN = b"0123456789"


def stated(content: bytes, **headers: str) -> httpx.Response:
    """An answer that states its content's length."""
    return httpx.Response(200, content=content, headers=headers)


def unstated(content: bytes, **headers: str) -> httpx.Response:
    """An answer that states no length."""
    return httpx.Response(200, stream=httpx.ByteStream(content), headers=headers)


class Clock:
    """A clock that gives the times a test set, and the last of them again and again."""

    def __init__(self, *times: float) -> None:
        self.times = list(times)

    def __call__(self) -> float:
        return self.times.pop(0) if len(self.times) > 1 else self.times[0]


class Unread(httpx.SyncByteStream):
    """A content that fails the test when it is read."""

    def __iter__(self) -> Iterator[bytes]:
        raise AssertionError("read")


def command(out: httpx.Response, err: httpx.Response, code: int = 0) -> Script:
    done = ended(metadata={"return": code, "output": {"1": OUT, "2": ERR}})
    script = Script().on("POST", EXEC, started()).on("GET", WAIT, done)
    script.on("GET", OUT, out).on("GET", ERR, err)
    return script.on("DELETE", OUT, EMPTY).on("DELETE", ERR, EMPTY)


def test_a_capped_command_is_run_as_any_and_its_records_are_read_as_they_are_and_removed() -> None:
    script = command(stated(TEN), stated(b"ab"), 3)
    got = script.client(clock=Clock(100.0, 102.5)).exec_capped(
        "web", ["printf", "a b"], keep=4, count=8, environment={"LANG": "C"}, cwd="/srv", user=33
    )
    # Four bytes are kept of ten, and the ten are said; the wait took what the clock says.
    assert got == incus.Capped(3, incus.Output(b"0123", 10), incus.Output(b"ab", 2), 2.5)
    assert script.body(0) == {
        "command": ["printf", "a b"],
        "environment": {"LANG": "C"},
        "interactive": False,
        "wait-for-websocket": False,
        "record-output": True,
        "user": 33,
        "group": 0,
        "cwd": "/srv",
    }
    assert script.asked() == [
        ("POST", EXEC, {"project": PROJECT}),
        ("GET", WAIT, {"timeout": str(incus.EXEC_TIMEOUT)}),
        ("GET", OUT, {"project": PROJECT}),
        ("GET", ERR, {"project": PROJECT}),
        ("DELETE", OUT, {"project": PROJECT}),
        ("DELETE", ERR, {"project": PROJECT}),
    ]
    # A length is the content's only when the content comes as it is.
    assert [r.headers["accept-encoding"] for r in script.requests[2:4]] == ["identity"] * 2


@pytest.mark.parametrize(
    ("keep", "count", "kept", "size", "at_least"),
    [
        (4, 8, b"0123", 10, False),
        (9, 9, TEN[:9], 10, False),
        (10, 10, TEN, 10, False),
        (11, 11, TEN, 10, False),
        # A stated length is the size, however far a count would have gone.
        (1, 1, b"0", 10, False),
    ],
)
def test_a_record_that_states_its_length_has_that_size(
    keep: int, count: int, kept: bytes, size: int, at_least: bool
) -> None:
    got = (
        command(stated(TEN), stated(b""))
        .client()
        .exec_capped("web", ["true"], keep=keep, count=count)
    )
    assert got.stdout == incus.Output(kept, size, at_least)
    assert got.stderr == incus.Output(b"", 0)


@pytest.mark.parametrize(
    ("keep", "count", "kept", "size", "at_least"),
    [
        (4, 10, b"0123", 10, False),
        (4, 11, b"0123", 10, False),
        (10, 10, TEN, 10, False),
        (16, 16, TEN, 10, False),
        # Past the count's limit the size is only known to be no less.
        (4, 9, b"0123", 9, True),
        (4, 4, b"0123", 4, True),
        (1, 1, b"0", 1, True),
    ],
)
def test_a_record_that_states_no_length_is_counted_and_only_to_a_limit(
    keep: int, count: int, kept: bytes, size: int, at_least: bool
) -> None:
    got = (
        command(unstated(TEN), unstated(b""))
        .client()
        .exec_capped("web", ["true"], keep=keep, count=count)
    )
    assert got.stdout == incus.Output(kept, size, at_least)
    assert got.stderr == incus.Output(b"", 0)


@given(
    length=st.integers(0, 3 * PIECE + 7),
    keep=st.integers(1, 3 * PIECE + 9),
    more=st.integers(0, PIECE + 3),
    said=st.booleans(),
)
def test_whatever_the_sizes_no_more_is_kept_than_the_cap_and_the_size_is_never_too_large(
    length: int, keep: int, more: int, said: bool
) -> None:
    content = bytes(index % 251 for index in range(length))
    answer = stated(content) if said else unstated(content)
    count = keep + more
    got = command(answer, stated(b"")).client().exec_capped("web", ["true"], keep=keep, count=count)
    out = got.stdout
    assert out.kept == content[:keep]
    if said or length <= count:
        assert (out.size, out.at_least) == (length, False)
    else:
        assert (out.size, out.at_least) == (count, True)


@pytest.mark.parametrize(
    "limits",
    [(0, 4), (-1, 4), (5, 4), (True, 4), (4, True), (1.0, 4), ("4", 4), (4, None), (4, 4.0)],
)
def test_the_limits_of_a_capped_read_are_checked_before_anything_is_sent(limits: Any) -> None:
    script = command(stated(TEN), stated(b""))
    with pytest.raises(ValueError, match=r"^not the limits of a capped read: "):
        script.client().exec_capped("web", ["true"], keep=limits[0], count=limits[1])
    if type(limits[0]) is not int or limits[0] < 1:
        # A file's read has the one limit.
        with pytest.raises(ValueError, match=r"^not the limits of a capped read: "):
            script.client().read_file("web", "/etc/hostname", most=limits[0])
    assert script.requests == []
    # What a command is, is checked as for any command.
    with pytest.raises(TypeError, match="never a command line"):
        script.client().exec_capped("web", "true", keep=1, count=1)
    with pytest.raises(ValueError, match="not a number of seconds to wait"):
        script.client().exec_capped("web", ["true"], keep=1, count=1, wait=-1)
    assert script.requests == []


def test_a_record_that_ends_before_its_stated_length_or_comes_encoded_is_lost() -> None:
    short = httpx.Response(200, stream=httpx.ByteStream(b"0123"), headers={"Content-Length": "10"})
    script = command(short, stated(b"err"), 2)
    with pytest.raises(incus.OutputLost) as lost:
        script.bare().exec_capped("web", ["true"], keep=8, count=8)
    assert str(lost.value) == (
        f"GET {OUT}: an answer that ends before the length it states (the command ended with 2)"
    )
    assert (lost.value.status, lost.value.exit_code) == (200, 2)
    # Both records are removed all the same.
    assert [(method, path) for method, path, _ in script.asked()[4:]] == [
        ("DELETE", OUT),
        ("DELETE", ERR),
    ]
    # Short of its length, and still as long as the cap: nothing is missing from what is kept.
    whole = httpx.Response(200, stream=httpx.ByteStream(b"0123"), headers={"Content-Length": "10"})
    got = command(whole, stated(b"")).bare().exec_capped("web", ["true"], keep=4, count=4)
    assert got.stdout == incus.Output(b"0123", 10)
    packed = stated(gzip.compress(TEN), **{"Content-Encoding": "gzip"})
    script = command(stated(b"out"), packed)
    with pytest.raises(incus.OutputLost, match="an answer in an encoding that was not asked for"):
        script.bare().exec_capped("web", ["true"], keep=64, count=64)
    assert script.asked()[-1][:2] == ("DELETE", ERR)


@pytest.mark.parametrize("length", ["ten", "-5", "0x0a", "1e1"])
def test_a_length_that_is_no_number_is_read_as_not_stated(length: str) -> None:
    odd = httpx.Response(200, stream=httpx.ByteStream(TEN), headers={"Content-Length": length})
    got = command(odd, stated(b"")).bare().exec_capped("web", ["true"], keep=4, count=10)
    # Counted, like an answer that states none.
    assert got.stdout == incus.Output(b"0123", 10)
    odd = httpx.Response(200, stream=httpx.ByteStream(TEN), headers={"Content-Length": length})
    got = command(odd, stated(b"")).bare().exec_capped("web", ["true"], keep=4, count=9)
    assert got.stdout == incus.Output(b"0123", 9, at_least=True)


def test_an_answer_that_holds_more_than_the_length_it_states_is_kept_to_that_length() -> None:
    long = httpx.Response(200, stream=httpx.ByteStream(TEN), headers={"Content-Length": "4"})
    got = command(long, stated(b"")).bare().exec_capped("web", ["true"], keep=8, count=8)
    # Never more bytes than the size that is said.
    assert got.stdout == incus.Output(b"0123", 4)


LONG = bytes(index % 251 for index in range(3 * PIECE))


@pytest.mark.parametrize(
    ("answer", "looked", "size", "at_least"),
    [
        # The fetch began at 100: its time is over at 160, and not before.
        (stated, 159.9, 3 * PIECE, False),
        (unstated, 159.9, 3 * PIECE, False),
        # What is kept had come; the count was still going on, and stops where it is.
        (unstated, 160.0, PIECE, True),
        (unstated, 500.0, PIECE, True),
        # With a stated length nothing is read on, so nothing is late.
        (stated, 500.0, 3 * PIECE, False),
    ],
)
def test_a_count_that_is_still_going_on_when_the_fetch_s_time_is_over_stops_there(
    answer: Callable[[bytes], httpx.Response], looked: float, size: int, at_least: bool
) -> None:
    script = command(answer(LONG), stated(b""))
    # The wait takes a second; the fetch begins at 100 and next looks at the clock at LOOKED.
    clock = Clock(0.0, 1.0, 100.0, looked)
    got = script.client(clock=clock).exec_capped("web", ["true"], keep=4, count=10 * PIECE)
    assert got.stdout == incus.Output(LONG[:4], size, at_least)
    assert got.seconds == 1.0


@pytest.mark.parametrize("answer", [stated, unstated])
def test_what_is_kept_of_an_answer_must_have_come_within_the_fetch_s_time(
    answer: Callable[[bytes], httpx.Response],
) -> None:
    script = command(answer(LONG), stated(b"err"), 2)
    clock = Clock(0.0, 1.0, 100.0, 100.0 + incus.FETCH_TIMEOUT)
    with pytest.raises(incus.OutputLost) as lost:
        script.client(clock=clock).exec_capped("web", ["true"], keep=2 * PIECE, count=4 * PIECE)
    assert str(lost.value) == (
        f"GET {OUT}: an answer that did not come in time (the command ended with 2)"
    )
    # Both records are removed all the same.
    assert [(method, path) for method, path, _ in script.asked()[4:]] == [
        ("DELETE", OUT),
        ("DELETE", ERR),
    ]
    # In time, the same answer is kept to the cap.
    script = command(answer(LONG), stated(b""))
    clock = Clock(0.0, 1.0, 100.0, 159.0)
    got = script.client(clock=clock).exec_capped("web", ["true"], keep=2 * PIECE, count=4 * PIECE)
    assert got.stdout == incus.Output(LONG[: 2 * PIECE], 3 * PIECE)


def test_a_capped_command_that_may_run_is_told_from_one_that_does_not() -> None:
    # No answer came to the request to run it: it may have been taken all the same.
    script = Script().on("POST", EXEC, httpx.ReadTimeout("no answer"))
    with pytest.raises(incus.Unsettled, match=rf"^POST {EXEC}: ReadTimeout$") as unsettled:
        script.client().exec_capped("web", ["true"], keep=1, count=1)
    assert unsettled.value.status is None
    # No connection was made for it: it was never sent, and nothing runs.
    for never in (
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("slow"),
        httpx.PoolTimeout("full"),
    ):
        script = Script().on("POST", EXEC, never)
        with pytest.raises(incus.Unreachable) as unreachable:
            script.client().exec_capped("web", ["true"], keep=1, count=1)
        assert type(unreachable.value) is incus.Unreachable
    # Incus refused it: nothing runs.
    script = Script().on("POST", EXEC, error(403, "not authorized"))
    with pytest.raises(incus.Forbidden):
        script.client().exec_capped("web", ["true"], keep=1, count=1)
    # The wait for its end broke: no answer, a refusal, an answer that is no operation's.
    for broken, status in (
        (httpx.ReadTimeout("no answer"), None),
        (error(404, "Operation not found"), 404),
        (sync([]), 200),
    ):
        script = Script().on("POST", EXEC, started()).on("GET", WAIT, broken)
        with pytest.raises(incus.Unsettled) as unsettled:
            script.bare().exec_capped("web", ["true"], keep=1, count=1)
        assert unsettled.value.status == status
        assert [path for _, path, _ in script.asked()] == [EXEC, WAIT]
    # A command that has not ended, and an operation that failed by itself, stay what they are.
    script = Script().on("POST", EXEC, started()).on("GET", WAIT, ended(103))
    with pytest.raises(incus.OperationTimeout):
        script.client().exec_capped("web", ["true"], keep=1, count=1)
    script = command(stated(b""), stated(b""))
    script.answers[("GET", WAIT)] = [ended(400, err="Instance is not running")]
    with pytest.raises(incus.OperationFailed):
        script.client().exec_capped("web", ["true"], keep=1, count=1)
    # The command that is read whole is told nothing new.
    first: httpx.Response | Exception
    for first in (httpx.ReadTimeout("no answer"), started()):
        script = Script().on("POST", EXEC, first)
        script.on("GET", WAIT, httpx.ReadTimeout("no answer"))
        with pytest.raises(incus.Unreachable) as plain:
            script.client().exec("web", ["true"])
        assert type(plain.value) is incus.Unreachable


def test_an_encoded_refusal_is_not_read_and_one_nested_too_deep_has_no_text() -> None:
    packed = httpx.Response(500, stream=Unread(), headers={"Content-Encoding": "gzip"})
    with pytest.raises(incus.OutputLost, match=rf"^GET {OUT}: 500 \(the command"):
        command(packed, stated(b"")).bare().exec_capped("web", ["true"], keep=4, count=4)
    deep = httpx.Response(500, content=b"[" * 50_000)
    with pytest.raises(incus.OutputLost, match=rf"^GET {OUT}: 500 \(the command"):
        command(deep, stated(b"")).bare().exec_capped("web", ["true"], keep=4, count=4)
    # The same for a call that is read whole.
    deep = httpx.Response(500, content=b"[" * 50_000)
    with pytest.raises(incus.IncusError, match=r"^GET /1.0/instances/web/files: 500$"):
        Script().on("GET", FILES, deep).bare().read_file("web", "/etc/hostname")


def test_a_capped_command_fails_and_loses_its_output_as_any_command_does() -> None:
    # A program that is not there is a result, with its records read to the cap.
    failed = ended(
        400, err="Command not found", metadata={"return": 127, "output": {"1": OUT, "2": ERR}}
    )
    script = command(stated(b""), stated(TEN))
    script.answers[("GET", WAIT)] = [failed]
    got = script.client().exec_capped("web", ["no-such-program"], keep=4, count=4)
    assert (got.exit_code, got.stdout, got.stderr) == (
        127,
        incus.Output(b"", 0),
        incus.Output(b"0123", 10),
    )
    # A command that has not ended is not waited for again, and nothing is fetched.
    script = command(stated(TEN), stated(TEN))
    script.answers[("GET", WAIT)] = [ended(103)]
    with pytest.raises(incus.OperationTimeout):
        script.client().exec_capped("web", ["sleep", "100"], keep=4, count=4, wait=1)
    assert [path for _, path, _ in script.asked()] == [EXEC, WAIT]
    # A record that is refused: the refusal is told, and both records are removed.
    gone = error(404, "Log file not found")
    script = command(gone, stated(TEN), 1)
    with pytest.raises(incus.OutputLost) as lost:
        script.client().exec_capped("web", ["true"], keep=4, count=4)
    assert str(lost.value) == f"GET {OUT}: 404 Log file not found (the command ended with 1)"
    assert (lost.value.status, lost.value.exit_code) == (404, 1)
    assert [method for method, _, _ in script.asked()[2:]] == ["GET", "GET", "DELETE", "DELETE"]
    script = command(httpx.ReadTimeout("no answer"), stated(TEN))  # type: ignore[arg-type]
    with pytest.raises(incus.OutputLost, match=r"GET .*stdout: ReadTimeout") as silent:
        script.client().exec_capped("web", ["true"], keep=4, count=4)
    assert silent.value.status is None


def test_of_a_refusal_one_piece_is_read_and_no_more() -> None:
    long = b'{"error": "busy", "padding": "' + b"x" * (3 * PIECE) + b'"}'
    script = command(httpx.Response(500, stream=httpx.ByteStream(long)), stated(b""))
    with pytest.raises(incus.OutputLost, match=rf"^GET {OUT}: 500 \(the command") as lost:
        script.bare().exec_capped("web", ["true"], keep=4, count=4)
    # What was read of it is no JSON, so the refusal has its status and no text.
    assert lost.value.status == 500


@pytest.mark.parametrize(
    ("answer", "most", "content"),
    [
        (stated(TEN, **OWNED), 4, b"0123"),
        (stated(TEN, **OWNED), 10, TEN),
        (stated(TEN, **OWNED), 11, TEN),
        (unstated(TEN, **OWNED), 4, b"0123"),
        (unstated(TEN, **OWNED), 11, TEN),
        (stated(b"", **OWNED), 1, b""),
    ],
)
def test_a_file_is_read_to_the_most_bytes_its_caller_takes(
    answer: httpx.Response, most: int, content: bytes
) -> None:
    script = Script().on("GET", FILES, answer)
    found = script.client().read_file("web", "/var/log/syslog", most=most)
    assert found == incus.File(content, 33, 0, 0o640)
    assert script.asked() == [("GET", FILES, {"path": "/var/log/syslog", "project": PROJECT})]
    assert script.requests[0].headers["accept-encoding"] == "identity"


def test_a_capped_read_of_what_is_no_file_fails_as_any_read_of_it() -> None:
    listing = {"type": "sync", "status": "Success", "status_code": 200, "metadata": ["a"]}
    directory = httpx.Response(200, json=listing, headers={**OWNED, "X-Incus-type": "directory"})
    with pytest.raises(incus.WrongKind, match="/etc: a directory, not a file") as wrong:
        Script().on("GET", FILES, directory).client().read_file("web", "/etc", most=4)
    assert wrong.value.found == "directory"
    with pytest.raises(incus.NotFound, match=r"^GET .*files: 404 Not Found$"):
        Script().on("GET", FILES, error(404, "Not Found")).client().read_file(
            "web", "/nothing", most=4
        )
    bare = stated(TEN, **{"X-Incus-type": "file", "X-Incus-uid": "33"})
    with pytest.raises(incus.IncusError, match="/a: a file without its owner and mode"):
        Script().on("GET", FILES, bare).client().read_file("web", "/a", most=4)
    script = Script()
    for path in ("etc/passwd", "/etc/../shadow", "/a//b"):
        with pytest.raises(ValueError, match="not a"):
            script.client().read_file("web", path, most=4)
    with pytest.raises(ValueError, match="not an instance name"):
        script.client().read_file("web/../db", "/a", most=4)
    assert script.requests == []


# FakeIncus's levers for it: what a client took is counted, a length may go unstated, and
# an operation may outlive the wait for it.


def big(fake: FakeIncus, size: int) -> tuple[incus.Incus, bytes]:
    """A running instance whose command ``big`` writes SIZE bytes, and a client that streams."""
    running(fake)
    content = bytes(index % 251 for index in range(size))
    fake.instance("bench", "web").inside.on(["big"], stdout=content, stderr=b"e")
    # The client of the tests compares each answer with the extract and so reads it whole;
    # this one takes an answer as the client itself reads it.
    return fake.client("bench"), content


def taken(fake: FakeIncus, suffix: str) -> int:
    counts = fake.instance("bench", "web").taken
    return sum(count for name, count in counts.items() if name.endswith(suffix))


def test_a_client_that_reads_with_a_cap_takes_no_more_than_a_piece_beyond_it() -> None:
    fake = lab()
    bench, content = big(fake, 5 * PIECE)
    # Without a cap everything is taken.
    assert bench.exec("web", ["big"]).stdout == content
    assert taken(fake, ".stdout") == 5 * PIECE
    got = bench.exec_capped("web", ["big"], keep=PIECE + 10, count=4 * PIECE)
    assert got.stdout == incus.Output(content[: PIECE + 10], 5 * PIECE)
    assert (got.stderr, got.exit_code) == (incus.Output(b"e", 1), 0)
    # The length was stated: two pieces hold the cap, and the third was never asked for.
    assert taken(fake, ".stdout") == 5 * PIECE + 2 * PIECE
    assert fake.instance("bench", "web").logs == {}


def test_without_a_stated_length_a_client_reads_on_to_its_limit_and_stops_there() -> None:
    fake = lab()
    bench, content = big(fake, 5 * PIECE)
    fake.sized = False
    got = bench.exec_capped("web", ["big"], keep=10, count=2 * PIECE)
    assert got.stdout == incus.Output(content[:10], 2 * PIECE, at_least=True)
    # One piece past the limit tells that there is more; the last two were never taken.
    assert taken(fake, ".stdout") == 3 * PIECE
    got = bench.exec_capped("web", ["big"], keep=10, count=5 * PIECE)
    assert got.stdout == incus.Output(content[:10], 5 * PIECE)
    assert taken(fake, ".stdout") == 3 * PIECE + 5 * PIECE


def test_a_file_s_capped_read_takes_one_piece_of_a_large_file() -> None:
    fake = lab()
    bench, content = big(fake, 3 * PIECE)
    bench.write_file("web", "/big", content)
    for sized in (True, False):
        fake.sized = sized
        assert bench.read_file("web", "/big", most=5).content == content[:5]
    assert fake.instance("bench", "web").taken["/big"] == 2 * PIECE
    assert bench.read_file("web", "/big").content == content
    assert fake.instance("bench", "web").taken["/big"] == 5 * PIECE


def test_an_answer_with_content_states_its_length_unless_the_test_says_otherwise() -> None:
    fake = lab()
    bench, _ = big(fake, 3)
    bench.write_file("web", "/three", b"abc")
    files = "/1.0/instances/web/files"
    with httpx.Client(transport=fake.transport("bench"), base_url=URL) as http:
        said = http.get(files, params={"path": "/three", "project": "bench"})
        fake.sized = False
        unsaid = http.get(files, params={"path": "/three", "project": "bench"})
    assert (said.content, said.headers.get("Content-Length")) == (b"abc", "3")
    assert (unsaid.content, unsaid.headers.get("Content-Length")) == (b"abc", None)
    assert said.headers["X-Incus-type"] == unsaid.headers["X-Incus-type"] == "file"


def test_an_operation_can_outlive_the_wait_for_it_and_its_work_is_done_all_the_same() -> None:
    fake = lab()
    bench, _ = big(fake, 3)
    instance = fake.instance("bench", "web")
    with fake.outliving(), pytest.raises(incus.OperationTimeout, match="not ended after 7 s"):
        bench.exec_capped("web", ["big"], keep=4, count=4, wait=7)
    # The command was started, and its records stay: nobody fetched or removed them.
    assert [ran.argv for ran in instance.inside.executions] == [("big",)]
    assert sorted(name.rsplit(".", 1)[1] for name in instance.logs) == ["stderr", "stdout"]
    assert instance.taken == {}
    # Once: the next command ends within its wait.
    assert bench.exec("web", ["big"]).exit_code == 0
    with fake.outliving(), pytest.raises(incus.OperationTimeout):
        bench.stop("web")
    assert instance.running is False
    # A block in which no operation outlived its wait fails the test; one that fails by
    # itself did not outlive it.
    with pytest.raises(AssertionError, match="FakeIncus let no operation outlive its wait"):
        with fake.outliving():
            bench.instances()
    bench.start("web")
    instance.inside.on(["gone"], exit_code=127)
    with pytest.raises(AssertionError, match="FakeIncus let no operation outlive its wait"):
        with fake.outliving():
            assert bench.exec("web", ["gone"]).exit_code == 127
