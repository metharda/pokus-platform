"""The verifier's work: what each phase asks of a run's targets, and when it has its answer.

- **preconditions**: rounds until every probe passes in one.
- **baseline**: what lies in the nodes before the agent works.
- **confirm**: rounds until every probe that looks for the fault passes in
  one, and `LEAST` of them in every run, so that a run in which a fault shows
  within that time looks like one without a fault.
- **the poll**: rounds while the agent works (`potka_verifier.poll`).
- **final** and **collateral**: every probe once, and again, twice at most,
  only what could not be measured.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Final

from potka_core.bodies import Model
from potka_core.limits import Limit
from potka_core.restricted import Restricted
from potka_core.service import Moment
from potka_db.probes import Phase as ProbePhase
from potka_incus.client import Incus
from potka_primitives.context import Targets

from potka_verifier.answers import Captured, Decided, Entry, Polled, Refused, Until, decided
from potka_verifier.baseline import NotCaptured, captured
from potka_verifier.phases import Left, Phase
from potka_verifier.poll import Seen, polled
from potka_verifier.requests import (
    Asked,
    Captures,
    Compares,
    Confirmed,
    Polls,
    Prepared,
    Probed,
    Settled,
)
from potka_verifier.rounds import Rounds, goes_on, questions

PACE: Final = 2
"""The seconds from one round's start to the next one's, where a phase waits for its probes."""
LEAST: Final = 3
"""The fewest rounds that confirm a fault."""
TRIES: Final = 3
"""How often a probe that decides the run is asked in all, while it cannot measure."""
AGAIN: Final = 2
"""The seconds before it is asked again."""


def until_all_pass(rounds: Rounds, limit: Limit, *, least: int = 1) -> Until:
    """Ask round after round until all probes pass in one, the LEAST-th at the earliest.

    A round that passes counts when it ended in the phase's time. A probe that is
    not due in a round, or whose turn did not come in the last one, stands there
    as it last came to.
    """
    number = 0
    latest: dict[int, Entry] = {}
    passed_at: Moment | None = None
    while passed_at is None and goes_on(limit):
        number, left = number + 1, limit.left()
        last = rounds.ask(number)
        last.onto(latest)
        if last.in_time and number >= least and all(one.passed for one in latest.values()):
            passed_at = last.ended
        else:
            limit.rest(PACE - (left - limit.left()))
    return Until(
        result="failed" if passed_at is None else "passed",
        rounds=number,
        passed_at=passed_at,
        probes=tuple(latest.values()),
    )


class Judge:
    """What does the phases, through one Incus client."""

    def __init__(self, client: Incus, round_trip_every: int) -> None:
        """Ask through CLIENT; send a value in every ROUND_TRIP_EVERY-th round."""
        self._client: Final = client
        self._every: Final = round_trip_every
        self._phases: Final[Mapping[Phase, Callable[[Any, Limit, Left], Model]]] = {
            "preconditions": self._preconditions,
            "baseline": self._baseline,
            "confirm": self._confirm,
            "final": self._final,
            "collateral": self._collateral,
        }

    def __call__(self, phase: Phase, asked: Restricted[Asked], limit: Limit, left: Left) -> Model:
        """Do PHASE, and say how it ended."""
        return self._phases[phase](asked.reveal(), limit, left)

    def watch(self, asked: Restricted[Polls], until: Limit, limit: Limit, left: Left) -> Polled:
        """Poll until UNTIL is over; each round has to end in LIMIT."""
        given = asked.reveal()
        every = questions(given.probes, given.health)
        rounds = Rounds(
            "poll",
            every,
            given.run.targets(self._client),
            limit,
            left,
            sends_every=self._every,
            agent_works=True,
            must_record=False,
        )
        sends = any(one.sends and one.index is not None for one in every)
        seen = Seen(given.state, given.held, sends)
        return polled(rounds, seen, given, until, limit, left, self._every)

    def _preconditions(self, asked: Prepared, limit: Limit, left: Left) -> Until:
        every = questions(asked.probes, asked.health, health_decides=True)
        targets = asked.run.targets(self._client)
        return until_all_pass(Rounds("preconditions", every, targets, limit, left), limit)

    def _confirm(self, asked: Confirmed, limit: Limit, left: Left) -> Until:
        if asked.timeout_s <= (LEAST - 1) * PACE:
            raise Refused("time_too_short")
        targets = asked.run.targets(self._client)
        every = questions(asked.probes, asked.health)
        rounds = Rounds("confirm", every, targets, limit, left, sends_every=self._every)
        return until_all_pass(rounds, limit, least=LEAST)

    def _baseline(self, asked: Captures, limit: Limit, left: Left) -> Captured:
        nodes = asked.run.nodes
        if any(node.components for node in nodes.values()):
            # A run must not go on without the load they make, which nothing here can measure.
            return Captured(result="failed", reason="component_not_measured")
        services = {alias: node.services for alias, node in nodes.items()}
        targets = asked.run.targets(self._client)
        try:
            content = captured(targets, asked.paths, services, limit, goes_on)
        except NotCaptured as none:
            return Captured(result="failed", reason=none.reason)
        return Captured(result="captured", artifact=left.output(content))

    def _final(self, asked: Settled, limit: Limit, left: Left) -> Decided:
        targets = asked.run.targets(self._client)
        return _decided("final", asked, targets, limit, left, settle=asked.settle_s)

    def _collateral(self, asked: Compares, limit: Limit, left: Left) -> Decided:
        targets = asked.run.targets(self._client).with_baseline(asked.baseline.trees)
        return _decided("collateral", asked, targets, limit, left)


def _decided(
    phase: ProbePhase, asked: Probed, targets: Targets, limit: Limit, left: Left, settle: int = 0
) -> Decided:
    """Ask each probe once, and only what could not be measured again.

    Raises:
        Refused: ``time_too_short``: a target that is slow to answer, or that runs no
            command any more, could use the time up.
    """
    # A probe says ``failed`` of a node that runs nothing, and is then not asked again.
    most = TRIES * asked.longest() + asked.until_lost()
    if asked.timeout_s < settle + most + (TRIES - 1) * AGAIN:
        raise Refused("time_too_short")
    limit.rest(settle)
    rounds = Rounds(phase, questions(asked.probes), targets, limit, left)
    latest: dict[int, Entry] = {}
    last = rounds.ask(1)
    last.onto(latest)
    for attempt in range(2, TRIES + 1):
        missing = {index for index, entry in latest.items() if entry.passed is None}
        if not missing:
            break
        limit.rest(AGAIN)
        last = rounds.ask(1, attempt=attempt, only=missing)
        last.onto(latest)
    return Decided(
        result=decided(entry.passed for entry in latest.values()),
        at=last.ended,
        probes=tuple(latest.values()),
    )
