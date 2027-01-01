"""A run's nodes on the in-memory lab, for the tests of the fault primitives and probes.

Each node is an instance of the lab's golden image whose inside has the
directories of a command's path, laid out as on the lab's images (``/bin``
and ``/sbin`` are links), and an empty file for every program a test says
is installed. An instance's name is nothing like its alias, so that a test
can look for the name where only the alias may be.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from potka_incus.fake import FakeIncus
from potka_incus.inside import Ended, Execution, Inside
from potka_primitives.context import Check, Described, Endpoint, Targets

from potka_testing.fake_incus import FINGERPRINT, TARGET, client, lab

PROJECT = "bench"
# Each alias's instance; the names are what no error and no fact may hold.
INSTANCES: Mapping[str, str] = {"web": "t-7f3a91c2-n1", "db": "t-7f3a91c2-n2"}
# The run's probe client, and what the description of the run says of each node to it.
PROBE_CLIENT = "t-7f3a91c2-p0"
DESCRIBED: Mapping[str, Described] = {
    "web": Described(
        "192.0.2.11",
        {
            "site": Endpoint("http", 80, "/"),
            "items": Endpoint("http", 8080, "/api/items"),
            "secure": Endpoint("https", 8443, "/health"),
            "raw": Endpoint("tcp", 9000),
        },
        Check(("nginx", "-t"), 987, 986),
    ),
    "db": Described(
        "2001:db8::12", {"sql": Endpoint("tcp", 5432), "page": Endpoint("http", 80, "/")}
    ),
}
PROBE_KEY = b"k" * 32
DIRECTORIES = ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/etc", "/srv")
LINKS = {"/sbin": "usr/sbin", "/bin": "usr/bin"}
# Where the lab's images have the programs the tests install.
SBIN = frozenset({"tc", "nginx"})
# What stands before every command of a probe that gives no limit of its own.
LIMITED = ("timeout", "--kill-after=2s", "10s")


@dataclass
class Clock:
    """A clock that a test moves: the seconds the client measures."""

    now: float = 100.0

    def __call__(self) -> float:
        """The time."""
        return self.now


def run(
    *,
    programs: Iterable[str] = (),
    aliases: Iterable[str] = ("web", "db"),
    writable: Mapping[str, Sequence[str]] | None = None,
    asked_from: Iterable[str] | None = None,
    described: Mapping[str, Described] = DESCRIBED,
    clock: Callable[[], float] | None = None,
) -> tuple[FakeIncus, Targets]:
    """A lab with one running instance for each alias, and the run's targets.

    WRITABLE is what a fault may write on each node; without it, nothing anywhere.
    With ASKED_FROM the run has its probe client, with those programs, and the
    nodes are described to it as DESCRIBED says.
    """
    fake = lab()
    incus = client(fake, PROJECT, clock=clock)
    nodes = {alias: INSTANCES[alias] for alias in aliases}
    installed = {name: tuple(programs) for name in nodes.values()}
    if asked_from is not None:
        installed[PROBE_CLIENT] = tuple(asked_from)
    for name, brought in installed.items():
        incus.create(name, fingerprint=FINGERPRINT, profiles=(TARGET,))
        incus.start(name)
        within = fake.instance(PROJECT, name).inside
        within.answer(under_timeout)
        for directory in DIRECTORIES:
            within.mkdir(directory)
        for link, target in LINKS.items():
            within.link(link, target)
        for program in brought:
            install(within, program)
    if asked_from is None:
        return fake, Targets(incus, nodes, writable=writable)
    return fake, Targets(
        incus,
        nodes,
        PROBE_CLIENT,
        writable=writable,
        described={alias: described[alias] for alias in nodes if alias in described},
        probe_key=PROBE_KEY,
    )


def under_timeout(within: Inside, asked: Execution) -> Ended | None:
    """End a probe's command as the command under ``timeout`` is scripted to end."""
    if asked.argv[: len(LIMITED)] != LIMITED:
        return None
    try:
        return within.run(replace(asked, argv=asked.argv[len(LIMITED) :]))
    finally:
        # The node was asked once.
        within.executions.pop()


def of_probe(argv: Sequence[str]) -> tuple[str, ...]:
    """The command under ``timeout`` in ARGV, which a probe ran with its usual limit."""
    assert tuple(argv[: len(LIMITED)]) == LIMITED, argv
    return tuple(argv[len(LIMITED) :])


def install(within: Inside, program: str) -> None:
    """Put an empty executable of that name where the lab's images have it."""
    directory = "/usr/sbin" if program in SBIN else "/usr/bin"
    within.write(f"{directory}/{program}", b"", mode=0o755)


def inside(fake: FakeIncus, alias: str) -> Inside:
    """The inside of the node of that alias."""
    return fake.instance(PROJECT, INSTANCES[alias]).inside


def asking(fake: FakeIncus) -> Inside:
    """The inside of the run's probe client."""
    return fake.instance(PROJECT, PROBE_CLIENT).inside


def state(fake: FakeIncus, alias: str) -> tuple[dict[str, tuple[object, ...]], int]:
    """What a node holds: each file, directory and link with content, owner and mode; its use."""
    within = inside(fake, alias)
    nodes: dict[str, tuple[object, ...]] = {
        path: (node.kind, node.content, node.uid, node.gid, node.mode)
        for path, node in within.nodes.items()
    }
    return nodes, within.usage
