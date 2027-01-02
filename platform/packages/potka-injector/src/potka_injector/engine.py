"""The work of a phase: the looks, the steps, the traces, and the record of all.

``setup`` looks first at every node and holds every step of the run against
it, those of the fault too, and changes nothing until all of that is done.
Then it applies its own steps; ``inject`` applies the fault's. A step is
applied right after it was found ready and the record has where its paths
lead. The first that cannot be taken or made ends the phase, and nothing is
undone: the run is invalid, and its targets are deleted.

Both look at where the nodes' paths lead (`potka_primitives.placing`), the
second time because the setup changed the nodes.

``cleanup-traces`` removes the shell histories, the one thing beside the
declared effects of the steps that could tell of them, and scans the nodes
(`potka_injector.scan`). What the scan is compared with was found by the
setup's, before its first change, and is kept until the run has ended or
the service does.

The record says what was done and found, up to where the phase ended. It
names the fault, so it goes back in the answer and nowhere else.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, Final

from potka_core.limits import Limit, Over
from potka_core.restricted import Restricted
from potka_core.service import now
from potka_incus.client import Incus
from potka_primitives.base import Params, Primitive, under
from potka_primitives.context import Node, Targets
from potka_primitives.disk import FINDMNT
from potka_primitives.errors import (
    FaultFailed,
    PrimitiveError,
    Refusal,
    SetupRefused,
    TargetFailure,
)
from potka_primitives.placing import LIMIT, led, survey
from potka_primitives.traces import KINDS, Kind

from potka_injector.phases import PHASES, Cause, Failure, Outcome, Phase
from potka_injector.requests import Asked
from potka_injector.scan import Match, Since, clock, histories, scan, set_back

CAUSES: Final[Mapping[type[PrimitiveError], Cause]] = {
    Refusal: "refused",
    SetupRefused: "refused",
    FaultFailed: "not_applied",
    TargetFailure: "target_failure",
}
"""What a phase ended with, by the library's error."""
SHOWN: Final = 200
"""The most new matches of a node that a record names; it counts them all."""
_FILE_SYSTEM: Final = re.compile(r"([a-z0-9][a-z0-9._-]{0,31})\n")


@dataclass(frozen=True)
class Before:
    """What a node was like when the setup began.

    Attributes:
        since: What time it was.
        found: What the scan found.
    """

    since: Since
    found: frozenset[Match]


class Traced(Exception):
    """The scan found what may not be there.

    Attributes:
        alias: The node.
        kind: The kind of word.
    """

    def __init__(self, alias: str, kind: Kind) -> None:
        """Keep both; the text holds neither."""
        super().__init__("trace_found")
        self.alias: Final = alias
        self.kind: Final = kind


def file_system(node: Node) -> str:
    """The type of the node's root file system, as the kernel names it.

    Raises:
        Refusal: ``unexpected_output``, or what `Node.run` refuses.
        TargetFailure: Incus did not do what was asked.
    """
    argv = [FINDMNT.name, "--noheadings", "--output", "FSTYPE", "--target=/"]
    said = _FILE_SYSTEM.fullmatch(node.run(argv, limit=LIMIT).expect(0).text())
    if said is None:
        raise Refusal("unexpected_output", program=FINDMNT.name, status=0)
    return said[1]


class Engine:
    """What does a phase of a run through Incus, and nothing else."""

    def __init__(self, client: Incus) -> None:
        """Act through CLIENT, which is of the project of the runs' targets."""
        self._client: Final = client
        self._before: Final[dict[str, dict[str, Before]]] = {}

    def __call__(
        self, phase: Phase, run_id: str, asked: Restricted[Asked], limit: Limit
    ) -> Outcome:
        """Do PHASE, to its end or to the first thing that ends it early."""
        before = self._before.pop(run_id, {})
        outcome = _Work(self._client, asked.reveal(), limit, before).ended(phase)
        if outcome.done and phase != PHASES[-1]:
            self._before[run_id] = before
        return outcome


class _Work:
    """One phase of one run, and what is known of it so far."""

    def __init__(
        self, client: Incus, asked: Asked, limit: Limit, before: dict[str, Before]
    ) -> None:
        nodes = asked.run.nodes
        self._asked = asked
        self._before = before
        self._targets = Targets(
            client,
            {alias: node.instance for alias, node in nodes.items()},
            writable={alias: node.fault_write_paths for alias, node in nodes.items()},
        )
        self._patchable = {alias: node.patchable_paths for alias, node in nodes.items()}
        self._steps = [step.made() for step in (*asked.setup, *asked.inject)]
        self._prepares = len(asked.setup)
        self._limit = limit
        self._at: int | None = None
        self._record: dict[str, Any] = {"began": now().model_dump(), "nodes": {}, "steps": []}

    def ended(self, phase: Phase) -> Outcome:
        """PHASE's outcome, with the record as far as it came."""
        failure: Failure | None = None
        try:
            if phase == "cleanup-traces":
                self._clean()
            else:
                self._look()
            if phase == "setup":
                self._scan(first=True)
                self._check()
                self._apply(0, self._prepares)
            if phase == "inject":
                self._apply(self._prepares, len(self._steps))
        except Over as over:
            failure = Failure(cause=over.cause, step=self._at, alias=over.alias)
        except Traced as trace:
            failure = Failure(cause="trace_found", alias=trace.alias, reason=trace.kind)
        except PrimitiveError as error:
            failure = Failure(
                cause=CAUSES[type(error)],
                step=self._at,
                alias=error.alias,
                reason=error.reason,
                program=error.program,
                status=error.status,
            )
        self._record["ended"] = now().model_dump()
        return Outcome(done=failure is None, record=self._record, failure=failure)

    def _look(self) -> None:
        """Every node's file system, and where its declared paths and command places lead."""
        for alias in self._targets.aliases():
            self._limit.go()
            node = self._targets.node(alias)
            kind = under(Refusal, node, partial(file_system, node))
            self._record["nodes"][alias] = {"root_file_system": kind}
        self._targets = survey(self._targets, self._patchable, self._limit.go)

    def _clean(self) -> None:
        """Remove every shell history of every node, and look for what still tells of the run."""
        for alias in self._targets.aliases():
            node = self._targets.node(alias)
            removed = self._record["nodes"].setdefault(alias, {})["removed"] = []
            for path in under(Refusal, node, partial(histories, node, self._limit)):
                self._limit.go()
                # Two homes may be one directory.
                if node.exists(path):
                    node.remove(path)
                    removed.append(path)
        self._scan(first=False)

    def _scan(self, *, first: bool) -> None:
        """Scan every node; then refuse the first with a word that may not be there.

        The FIRST scan of a run refuses the platform's names alone, and
        keeps what it found. A later one also refuses what the first did
        not find, and cannot be made without it.
        """
        traced: list[Traced] = []
        for alias in self._targets.aliases():
            node, before = self._targets.node(alias), None if first else self._before[alias]
            now_there = under(Refusal, node, partial(self._scanned, node, before))
            known = now_there.found if before is None else before.found
            wrong = {
                one for one in now_there.found if one.kind == "platform_name" or one not in known
            }
            self._before[alias] = now_there
            self._record["nodes"].setdefault(alias, {})["scan"] = {
                "matches": len(now_there.found),
                "wrong": len(wrong),
                "named": [one._asdict() for one in sorted(wrong)[:SHOWN]],
            }
            kinds = {one.kind for one in wrong}
            traced += [Traced(alias, kind) for kind in KINDS if kind in kinds]
        if traced:
            raise traced[0]

    def _scanned(self, node: Node, before: Before | None) -> Before:
        """What the scan finds in NODE, in the files that changed since BEFORE too."""
        asked = self._asked.run.nodes[node.alias]
        since = clock(node, self._limit)
        try:
            found = scan(
                node,
                self._limit,
                readable=asked.readable_paths,
                value=self._asked.otel[node.alias],
                virtual_machine=asked.kind == "virtual-machine",
                since=None if before is None else set_back(before.since, since).second,
            )
        except Over as over:
            raise Over(over.cause, node.alias) from None
        return Before(since, frozenset(found))

    def _check(self) -> None:
        """Whether every step of the run can be taken by its node, before the first is."""
        for at, (primitive, params) in enumerate(self._steps):
            self._at = at
            self._limit.go()
            primitive.check(self._targets, params)

    def _apply(self, first: int, end: int) -> None:
        """Apply the steps from FIRST to before END, each recorded before it is begun."""
        for at in range(first, end):
            self._at = at
            self._limit.go()
            primitive, params = self._steps[at]
            primitive.ready(self._targets, params)
            said = self._declared(at, primitive, params)
            self._record["steps"].append(said)
            said["facts"] = dict(primitive.apply(self._targets, params))
            said["ended"] = now().model_dump()

    def _declared(self, place: int, primitive: Primitive[Any], params: Params) -> dict[str, Any]:
        """What is known of a step before it is applied."""
        effects = primitive.side_effects(params)
        node = self._targets.node(params.node)
        paths = under(Refusal, node, partial(led, node, effects.files))
        return {
            "step": place,
            "primitive": primitive.name,
            "version": primitive.version,
            "node": params.node,
            "files": dict(zip(effects.files, paths, strict=True)),
            "units": list(effects.units),
            "other": list(effects.other),
            "began": now().model_dump(),
            "ended": None,
            "facts": None,
        }
