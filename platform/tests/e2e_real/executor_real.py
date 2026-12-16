"""What the executor rests on, seen on a real Incus and a lab host. Not run by the gate or by CI.

The file's name keeps it out of every collected run: pytest reads it only
when it is named, as ``make e2e-real E2E=tests/e2e_real/executor_real.py``
does.

A person runs it, as a user who can read a service's certificate
directory, with the variables of ``incus_real.py`` (``POTKA_E2E_INCUS_URL``,
``POTKA_E2E_INCUS_CERTS``, ``POTKA_E2E_INCUS_PROJECT``,
``POTKA_E2E_INCUS_INSTANCE``: an instance of a golden image that may be
written to below ``/var/tmp/potka-e2e``), without which the checks that
use Incus fail, as ``incus_real.py``'s do; and, for the checks that need
them, each check skipping without its own:

* ``POTKA_E2E_NGINX_INSTANCE``: an instance of the golden image whose
  nginx a patch's validator checks, which may be written to below
  ``/var/tmp/potka-e2e``; it may be the first instance;
* ``POTKA_E2E_CONTAINER``: a container of the first instance's Docker, whose
  state is only read;
* ``POTKA_E2E_QUERY_SOCKET``, ``POTKA_E2E_RUN_ID``, ``POTKA_E2E_NODE``,
  ``POTKA_E2E_SERVICE``: the query proxy's socket, and a run, a node alias
  and a unit whose telemetry it holds;
* ``POTKA_E2E_ENDPOINTS``: the ``endpoints.toml`` the lab rendered for the
  executor;
* ``POTKA_E2E_EXEC_UNIT``: the executor's systemd unit on this host.

In the instances the checks run commands as root and as the validators'
user (33), write files only below ``/var/tmp/potka-e2e``, which must not
exist, and remove it at the end. Three things are left that a person may
want to clear: nginx's tests can write to nginx's error log, and as root
make its PID file and its logs where they are missing; the command whose
wait ends first leaves its output records on the Incus host, as the
executor's does; and Docker's programs are asked
about a container's name made for the check, which no container has. A
container that is there is only read.

Every check prints what it measured before it asserts anything: what only
a real host can show is the reason the check exists. What is printed can
name the instances' files, units and the host's settings; it is for the
person who runs the checks. Two points are not checked here and stay for
the person: whether the lab's policy engine writes its decision logs with
the input (the check that asks it prints a marker to look for in its
journal), and that a request held when the executor stops gets the
server's own answer 500.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from potka_core.endpoints import load_endpoints
from potka_executor import nginx, paths, queries
from potka_executor.opa import DECISION_PATH_RE
from potka_incus import client as incus
from potka_incus.environment import ENVIRONMENT

SCRATCH = "/var/tmp/potka-e2e"  # noqa: S108 (a directory inside the instance)
VARIABLES = ("URL", "CERTS", "PROJECT", "INSTANCE")
KEEP = 65_536
COUNT = 1024**3
WAIT = 60
RUNNER = 33
"""The user and the group a patch's validator runs as."""
MISSING = f"potka-e2e-none-{uuid.uuid4().hex}"
"""A container's name that no container has: made for the check."""
UNDER = ("timeout", "--kill-after=1s")


def variable(name: str) -> str:
    return os.environ.get(f"POTKA_E2E_{name}", "")


def needed(name: str) -> str:
    value = variable(name)
    if not value:
        pytest.skip(f"POTKA_E2E_{name} is not set")
    return value


def capped(
    client: incus.Incus, name: str, argv: list[str], *, user: int = 0, wait: int = WAIT
) -> incus.Capped:
    """ARGV run in NAME as the executor runs a command: its environment, its caps."""
    return client.exec_capped(
        name,
        argv,
        keep=KEEP,
        count=COUNT,
        environment=dict(ENVIRONMENT),
        user=user,
        group=user,
        wait=wait,
    )


def read_so_far() -> int:
    """The bytes this process has read, from its sockets and its files."""
    for line in Path("/proc/self/io").read_text(encoding="ascii").splitlines():
        if line.startswith("rchar: "):
            return int(line.removeprefix("rchar: "))
    raise AssertionError("/proc/self/io holds no rchar")


def shown(ran: incus.Capped) -> str:
    return (
        f"status {ran.exit_code} after {ran.seconds:.2f}s; stdout {ran.stdout.size} bytes"
        f" (at least: {ran.stdout.at_least}) {ran.stdout.kept[:200]!r};"
        f" stderr {ran.stderr.kept[:200]!r}"
    )


@pytest.fixture(scope="module")
def client() -> Iterator[incus.Incus]:
    missing = [f"POTKA_E2E_INCUS_{name}" for name in VARIABLES if not variable(f"INCUS_{name}")]
    if missing:
        pytest.fail(f"set {', '.join(missing)} (see this file's first lines)")
    certificate = incus.Certificate.of(Path(variable("INCUS_CERTS")))
    with incus.Incus(
        variable("INCUS_URL"), variable("INCUS_PROJECT"), certificate=certificate
    ) as made:
        yield made


def scratched(client: incus.Incus, name: str) -> Iterator[str]:
    made = client.exec(name, ["mkdir", SCRATCH])
    assert made.exit_code == 0, f"{SCRATCH} must not exist in {name}: {made.stderr!r}"
    yield name
    removed = client.exec(name, ["rm", "-rf", SCRATCH])
    assert removed.exit_code == 0, f"{SCRATCH} was not removed: {removed.stderr!r}"


@pytest.fixture(scope="module")
def target(client: incus.Incus) -> Iterator[str]:
    """The first instance, with the scratch directory made."""
    yield from scratched(client, variable("INCUS_INSTANCE"))


@pytest.fixture(scope="module")
def web(client: incus.Incus, target: str) -> Iterator[str]:
    """The instance whose nginx a validator checks, with the scratch directory made."""
    name = needed("NGINX_INSTANCE")
    if name == target:
        yield name
    else:
        yield from scratched(client, name)


# How a command under ``timeout`` ends, as the executor reads it.


def test_timeout_s_statuses_in_the_golden_image(client: incus.Incus, target: str) -> None:
    cases = {
        "ended at its limit": [*UNDER, "1s", "sleep", "5"],
        # A command that does not end on the signal at the limit is killed a second later.
        "killed after its limit": [*UNDER, "1s", "env", "--ignore-signal=TERM", "sleep", "5"],
        # Killed before the outer limit by something else, here a timeout of its own.
        "killed before its limit": [*UNDER, "10s", "timeout", "--signal=KILL", "1s", "sleep", "5"],
        "timeout's own failure": [*UNDER, "a-while", "sleep", "1"],
        "a program that is not there": [*UNDER, "5s", "potka-no-such-program"],
        "a file that cannot be run": [*UNDER, "5s", "/etc/hostname"],
    }
    seen: dict[str, int] = {}
    took: dict[str, float] = {}
    for what, argv in cases.items():
        ran = capped(client, target, argv)
        print(f"\n{what}: {shown(ran)}")
        seen[what], took[what] = ran.exit_code, ran.seconds
    assert seen["ended at its limit"] == 124
    assert seen["killed after its limit"] == 137 and took["killed after its limit"] >= 2
    assert seen["killed before its limit"] == 137 and took["killed before its limit"] < 10
    assert seen["timeout's own failure"] == 125
    assert (seen["a program that is not there"], seen["a file that cannot be run"]) == (127, 126)


def test_a_command_ended_by_a_signal_and_not_by_timeout(client: incus.Incus, target: str) -> None:
    # A sleep of its own length, so that the kill finds it and nothing else.
    length = "37.4161"
    ended: list[incus.Capped] = []
    sleeping = threading.Thread(
        target=lambda: ended.append(capped(client, target, ["sleep", length]))
    )
    sleeping.start()
    time.sleep(2)
    killed = capped(client, target, ["pkill", "--signal=KILL", "--full", f"^sleep {length}$"])
    sleeping.join(WAIT)
    print(f"\nthe kill: {shown(killed)}")
    print(f"the command it ended: {shown(ended[0]) if ended else 'no end was read'}")
    assert ended and ended[0].exit_code not in (0, 124)


def test_a_wait_that_ends_before_the_command(client: incus.Incus, target: str) -> None:
    began = time.monotonic()
    try:
        ran = capped(client, target, [*UNDER, "20s", "sleep", "10"], wait=2)
    except incus.IncusError as raised:
        print(f"\nafter {time.monotonic() - began:.2f}s: {type(raised).__name__}: {raised}")
        assert isinstance(raised, incus.OperationTimeout)
        return
    print(f"\nthe command's end was read: {shown(ran)}")
    pytest.fail("the wait ended before the command, and its end was read all the same")


def test_what_incus_and_the_instance_add_to_a_command_s_environment(
    client: incus.Incus, target: str
) -> None:
    ran = capped(client, target, ["env"])
    said = dict(line.split("=", 1) for line in ran.stdout.kept.decode().splitlines() if "=" in line)
    print(f"\nsent: {sorted(ENVIRONMENT)}; the command had: {sorted(said)}")
    print(f"added: {sorted(set(said) - set(ENVIRONMENT))}")
    assert all(said.get(name) == value for name, value in ENVIRONMENT.items())


def test_a_large_output_s_records_and_how_much_of_it_is_read(
    client: incus.Incus, target: str
) -> None:
    ran = capped(client, target, ["head", "--bytes=300000000", "/dev/zero"])
    print(f"\n{shown(ran)}")
    assert ran.exit_code == 0 and len(ran.stdout.kept) <= KEEP
    assert ran.stdout.size == 300_000_000 or ran.stdout.at_least
    # How much is read off the socket beyond what is counted: the bytes this process
    # read, before and after a capped read of a record that is far longer.
    count = 4 * 1024**2
    before = read_so_far()
    short = client.exec_capped(
        target,
        ["head", "--bytes=300000000", "/dev/zero"],
        keep=KEEP,
        count=count,
        environment=dict(ENVIRONMENT),
        user=0,
        group=0,
        wait=WAIT,
    )
    read = read_so_far() - before
    print(f"counting to {count}: {shown(short)}; read off the sockets: {read} bytes")
    assert short.stdout.at_least or short.stdout.size is not None
    assert read <= count + 4 * incus.PIECE + count // 20, "read far beyond the count"


def test_whether_incus_states_the_length_of_a_file_and_of_an_output_record(
    client: incus.Incus, target: str
) -> None:
    certificate = incus.Certificate.of(Path(variable("INCUS_CERTS")))
    transport = httpx.HTTPTransport(verify=certificate.context(), trust_env=False)
    project = {"project": variable("INCUS_PROJECT")}
    with httpx.Client(
        base_url=variable("INCUS_URL"), transport=transport, cert=None, timeout=WAIT
    ) as raw:
        files = raw.get(
            f"/1.0/instances/{target}/files",
            params={**project, "path": "/etc/hostname"},
            headers={"accept-encoding": "identity"},
        )
        print(f"\na file: {files.status_code} {dict(files.headers)}")
        body = {"command": ["head", "--bytes=5000", "/dev/zero"], "record-output": True}
        started = raw.post(f"/1.0/instances/{target}/exec", params=project, json=body)
        operation = started.json()["operation"]
        ended = raw.get(f"{operation}/wait", params={**project, "timeout": "30"}).json()
        output = ended["metadata"]["metadata"]["output"]
        record = raw.get(output["1"], params=project, headers={"accept-encoding": "identity"})
        print(f"an output record: {record.status_code} {dict(record.headers)}")
        for path in output.values():
            raw.delete(path, params=project)
    for answer in (files, record):
        assert (
            "content-encoding" not in answer.headers
            or answer.headers["content-encoding"] == "identity"
        )


# Paths: the question the executor asks, and Incus's file call.


def test_realpath_in_the_golden_image(client: incus.Incus, target: str) -> None:
    there = capped(client, target, [*UNDER, "10s", "realpath", "-e", "--", "/etc"])
    missing = capped(client, target, [*UNDER, "10s", "realpath", "-e", "--", f"{SCRATCH}/none"])
    would = capped(client, target, [*UNDER, "10s", "realpath", "-m", "--", f"{SCRATCH}/none"])
    version = capped(client, target, ["realpath", "--version"])
    print(f"\n{shown(version)}")
    print(f"there: {shown(there)}\nmissing: {shown(missing)}\nwould: {shown(would)}")
    assert (there.exit_code, there.stdout.kept) == (0, b"/etc\n")
    assert missing.exit_code == 1 and would.exit_code == 0
    # The executor's own reading of the program's words for a path it cannot resolve.
    assert paths.cannot(missing.stdout.kept, missing.stderr.kept)
    assert would.stdout.kept == f"{SCRATCH}/none\n".encode()


def test_the_file_call_on_a_pipe_a_device_and_a_link(client: incus.Incus, target: str) -> None:
    device = client.exec(target, ["mknod", f"{SCRATCH}/null", "c", "1", "3"])
    print(f"\nmaking a device: status {device.exit_code} {device.stderr!r}")
    made = [
        ["mkfifo", f"{SCRATCH}/pipe"],
        ["mkdir", f"{SCRATCH}/outside", f"{SCRATCH}/inside"],
        ["cp", "/etc/hostname", f"{SCRATCH}/outside/file"],
        ["ln", "-s", f"{SCRATCH}/outside/file", f"{SCRATCH}/inside/link"],
        ["ln", f"{SCRATCH}/outside/file", f"{SCRATCH}/inside/hard"],
    ]
    for argv in made:
        assert client.exec(target, argv).exit_code == 0, argv
    # An instance that may make no device (an unprivileged container) shows the pipe alone.
    for name in ("pipe", "null") if device.exit_code == 0 else ("pipe",):
        try:
            read = client.read_file(target, f"{SCRATCH}/{name}", most=KEEP)
            print(f"\nreading the {name}: {len(read.content)} bytes, mode {read.mode:o}")
        except incus.IncusError as raised:
            print(f"\nreading the {name}: {type(raised).__name__}: {raised}")
    before = client.read_file(target, f"{SCRATCH}/outside/file").content
    for name in ("link", "hard"):
        try:
            client.write_file(
                target, f"{SCRATCH}/inside/{name}", b"written\n", uid=0, gid=0, mode=0o644
            )
            outside = client.read_file(target, f"{SCRATCH}/outside/file").content
            kind = capped(client, target, ["stat", "--format=%F", f"{SCRATCH}/inside/{name}"])
            said = f"the file outside holds {outside!r}; it is {kind.stdout.kept!r}"
            print(f"writing over the {name}: {said}")
        except incus.IncusError as raised:
            print(f"writing over the {name}: {type(raised).__name__}: {raised}")
        client.write_file(target, f"{SCRATCH}/outside/file", before, uid=0, gid=0, mode=0o644)


# A patch's validator: nginx's test, without root.


PID_FILE = "/run/nginx.pid"
LOWEST_PORT = "/proc/sys/net/ipv4/ip_unprivileged_port_start"
CONFIG = "/etc/nginx/nginx.conf"


def whole(ran: incus.Capped) -> str:
    """How the program ended, and what is kept of its error output, as lines."""
    said = ran.stderr.kept.decode("utf-8", errors="replace")
    cut = f"; of {ran.stderr.size} bytes" if ran.stderr.size != len(ran.stderr.kept) else ""
    return f"status {ran.exit_code} after {ran.seconds:.2f}s{cut}\n{said}"


def test_nginx_s_test_as_the_validators_user(client: incus.Incus, web: str) -> None:
    where = capped(client, web, ["env"], user=RUNNER)
    here = capped(client, web, ["pwd"], user=RUNNER)
    print(f"\nas {RUNNER}: {where.stdout.kept!r}; in {here.stdout.kept!r}")
    # What the user's test needs beyond a right configuration: its PID file to write, and
    # a port it may bind. Looked at first: the test as root makes a PID file that is missing.
    owner = capped(client, web, ["stat", "--format=%U:%G %a", PID_FILE])
    lowest = capped(client, web, ["cat", LOWEST_PORT])
    print(f"{PID_FILE}: {owner.stdout.kept!r} {owner.stderr.kept!r}")
    print(f"the lowest port an ordinary user may bind: {lowest.stdout.kept!r}")
    checked = capped(client, web, [*UNDER, "30s", "nginx", "-t"], user=RUNNER)
    as_root = capped(client, web, [*UNDER, "30s", "nginx", "-t"])
    print(f"nginx -t as {RUNNER}: {whole(checked)}\nas root: {whole(as_root)}")
    if checked.exit_code != 0:
        # nginx stops at its first obstacle: the same without the PID file shows the next.
        # A relative include would be looked for beside the copy; the package's are absolute.
        was = client.read_file(web, CONFIG).content
        made = re.sub(rb"(?m)^[ \t]*pid[ \t][^;\n]*;", b"pid /dev/null;", was)
        print(f"{CONFIG} names a PID file: {made != was}")
        path = f"{SCRATCH}/without-pid.conf"
        client.write_file(web, path, made, uid=0, gid=0, mode=0o644)
        without = capped(client, web, [*UNDER, "30s", "nginx", "-t", "-c", path], user=RUNNER)
        print(f"as {RUNNER}, without the PID file: {whole(without)}")
    assert as_root.exit_code == 0
    assert checked.exit_code == 0, "the validator would reject every patch: see what it printed"


TOKENS = {
    "quoted": 'events {}\nhttp { server { listen 8081; server_name "a b"; } }\n',
    "a hash in quotes": 'events {}\nhttp { server { listen 8082; server_name "a#b"; } }\n',
    "an escaped quote": 'events {}\nhttp { server { listen 8083; server_name "a\\"b"; } }\n',
    "a comment after a value": "events {}\nhttp { server { listen 8084; # a comment\n } }\n",
    "a variable": "events {}\nhttp { server { listen 8085; root /srv/$host; } }\n",
    "an unclosed quote": 'events {}\nhttp { server { listen 8086; server_name "a; } }\n',
}


def test_nginx_s_own_reading_of_the_tokenizer_s_cases(client: incus.Incus, web: str) -> None:
    differences: list[str] = []
    for what, text in TOKENS.items():
        path = f"{SCRATCH}/{what.replace(' ', '-')}.conf"
        client.write_file(web, path, text.encode(), uid=0, gid=0, mode=0o644)
        ran = capped(client, web, [*UNDER, "30s", "nginx", "-t", "-c", path])
        problem = nginx.read(text).problem
        ours = "read" if problem is None else f"not read ({problem})"
        print(f"\n{what}: nginx {ran.exit_code} {ran.stderr.kept[:300]!r}; ours {ours}")
        if (ran.exit_code == 0) != (ours == "read"):
            differences.append(what)
    assert differences == [], f"nginx and the executor read these differently: {differences}"


def test_timeout_s_kill_ends_every_process_the_command_started(
    client: incus.Incus, target: str
) -> None:
    length = "41.2718"
    # find starts a child of its own and is ended at the limit, the child with it or not.
    argv = [*UNDER, "2s", "find", SCRATCH, "-maxdepth", "0", "-exec", "sleep", length, ";"]
    ran = capped(client, target, argv)
    left = capped(client, target, ["pgrep", "--full", f"^sleep {length}$"])
    print(f"\nthe command: {shown(ran)}\nleft running: {shown(left)}")
    if left.exit_code == 0:
        capped(client, target, ["pkill", "--signal=KILL", "--full", f"^sleep {length}$"])
    assert ran.exit_code == 124 and left.exit_code == 1


def test_whether_a_target_s_clock_follows_the_host_s(client: incus.Incus, target: str) -> None:
    before = time.time()
    ran = capped(client, target, ["date", "+%s.%N"])
    after = time.time()
    there = float(ran.stdout.kept.decode())
    print(f"\nthe host: {before:.3f} to {after:.3f}; the target: {there:.3f}")
    assert before - 2 <= there <= after + 2


# The docker programs the registry runs, as they end by themselves.


DOCKER = [
    ["docker", "ps", "--all"],
    ["docker", "logs", "--tail=5", MISSING],
    ["docker", "inspect", "--type=container", "--format={{.State.Status}}", MISSING],
    ["docker", "start", MISSING],
    ["docker", "restart", MISSING],
    ["docker", "rm", "--force", MISSING],
]


def test_the_docker_programs_statuses_of_their_own(client: incus.Incus, target: str) -> None:
    container = needed("CONTAINER")
    for argv in DOCKER:
        ran = capped(client, target, [*UNDER, "20s", *argv])
        print(f"\n{' '.join(argv)}: {shown(ran)}")
        assert ran.exit_code not in (124, 125, 137)
    state = capped(client, target, ["docker", "inspect", "--type=container", container])
    print(f"a container that is there: {shown(state)}")
    assert state.exit_code == 0


# The query proxy, the policy engine's path, and the executor's unit.


def test_the_query_proxy_s_answers_to_the_two_tools_queries() -> None:
    socket, run_id = needed("QUERY_SOCKET"), needed("RUN_ID")
    node, service = needed("NODE"), needed("SERVICE")
    end = int(time.time())
    asked = {
        queries.LOGS_PATH: {
            "query": queries.logs_query(run_id, node, service, "info"),
            "start": str((end - 3600) * 10**9),
            "end": str(end * 10**9),
            "limit": "20",
            "direction": "backward",
        },
        queries.METRICS_PATH: {
            "query": queries.metrics_query(run_id, node, "memory_usage"),
            "start": str(end - 3600),
            "end": str(end),
            "step": "60",
        },
    }
    kinds: dict[str, queries.Kind] = {queries.LOGS_PATH: "streams", queries.METRICS_PATH: "matrix"}
    transport = httpx.HTTPTransport(uds=socket, trust_env=False)
    headers = {"accept": "application/json", "accept-encoding": "identity"}
    with httpx.Client(transport=transport, base_url="http://proxy", timeout=30) as proxy:
        for path, params in asked.items():
            answer = proxy.get(path, params=params, headers=headers)
            print(f"\n{path} {params['query']}: {answer.status_code} {answer.text[:2000]}")
            assert answer.status_code == 200
            assert answer.headers.get("content-encoding", "identity") == "identity"
            # The executor's own reading: a store's answer of the kind, with something in it.
            text = queries._text(answer.content, kinds[path])
            print(f"shown to a model as: {text[:2000] if text is not None else None!r}")
            assert text, "no answer the executor reads, or nothing in it: the selector, a field"


def test_the_decision_path_the_lab_renders() -> None:
    endpoints = load_endpoints(Path(needed("ENDPOINTS")))
    said = endpoints.opa.decision_path if endpoints.opa is not None else None
    print(f"\nopa.decision_path: {said!r}")
    assert said is not None and DECISION_PATH_RE.fullmatch(said) is not None
    marker = f"potka-e2e-{int(time.time())}"
    print(f"look for {marker} in the policy engine's journal: it is in the input asked now")
    url = f"{endpoints.opa.url}/v1/data/{said}" if endpoints.opa is not None else ""
    headers = {"accept-encoding": "identity"}
    with httpx.Client(timeout=10, trust_env=False, headers=headers) as asker:
        answered = asker.post(url, json={"input": {"caller": marker}})
    print(f"answered {answered.status_code}: {answered.text[:500]}")


def test_the_executor_s_unit_stop_time() -> None:
    unit = needed("EXEC_UNIT")
    systemctl = shutil.which("systemctl")
    assert systemctl is not None
    shown_ = subprocess.run(  # noqa: S603 (the host's systemctl, fixed arguments)
        [systemctl, "show", unit, "--property=TimeoutStopUSec", "--property=KillMode"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    print(f"\n{unit}: {shown_.stdout.strip()} {shown_.stderr.strip()}")
    assert shown_.returncode == 0
