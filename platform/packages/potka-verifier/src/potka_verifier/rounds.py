"""A round: every probe of a phase asked once, one after the other, and what each came to.

**What a target is asked tells nothing of the scenario.** Beside a
scenario's own probes a round asks the system's health probes, sorted by
what they ask and not by whose they are, and a health probe that asks the
same as one of the scenario's is not asked beside it, one for one. So a run
with a fault and a run without one show the same requests in the same order.
The probe that sends a value and reads it back comes last, in every round in
which one is due, whatever the others came to.

**What could not be measured is neither passed nor failed**, whoever's fault
it is that it could not: a word for it stands in its place.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from potka_core.limits import Limit
from potka_core.service import BROKEN, Moment, NoResult, now
from potka_db.probes import Phase, ProbeResult
from potka_primitives.base import Params, Probe, Verdict
from potka_primitives.context import Targets
from potka_primitives.errors import TargetFailure
from potka_primitives.network import HttpRoundtrip

from potka_verifier.answers import Entry, Refused
from potka_verifier.phases import Left
from potka_verifier.requests import Step

NOT_ASKED: Final = "not_asked"
"""Why a probe has no measure whose turn did not come in the phase's time."""


@dataclass(frozen=True)
class Question:
    """A probe of a round.

    Attributes:
        index: Its place among those of its request that decide; None for
            one that decides nothing.
        step: The probe as it was sent.
        probe: The library's probe.
        params: The library's model of its parameters.
        asks: What it asks the target, whatever it expects; None when
            nothing of it reaches the target.
    """

    index: int | None
    step: Step
    probe: Probe[Any] = field(repr=False)
    params: Params = field(repr=False)
    asks: str | None = field(repr=False)

    @property
    def sends(self) -> bool:
        """Whether it leaves a value in the application."""
        return isinstance(self.probe, HttpRoundtrip)


def questions(
    probes: Sequence[Step], health: Sequence[Step] = (), *, health_decides: bool = False
) -> tuple[Question, ...]:
    """What a round asks, in its order.

    Args:
        probes: The scenario's probes, which decide.
        health: The system's.
        health_decides: Whether these decide too; their places then come
            after the scenario's.
    """
    found: list[Question] = []
    beside = Counter[str]()
    for index, step in enumerate((*probes, *health)):
        probe, params = step.made()
        asks = probe.asks(params)
        ours = index < len(probes)
        if asks is not None and ours:
            beside[asks] += 1
        elif asks is not None and beside[asks]:
            beside[asks] -= 1
            continue
        place = index if ours or health_decides else None
        found.append(Question(place, step, probe, params, asks))
    return tuple(sorted(found, key=lambda one: (one.sends, one.asks or "")))


def goes_on(limit: Limit) -> bool:
    """Whether the phase still has time.

    Raises:
        NoResult: ``internal_error``: the service stops, so what the phase
            came to so far is no answer.
    """
    why = limit.over()
    if why == "broken":
        raise NoResult(BROKEN)
    return why is None


@dataclass(frozen=True)
class Round:
    """What a round came to: an entry for each probe of it that decides, and when it ended."""

    entries: tuple[Entry, ...]
    ended: Moment
    in_time: bool
    """Whether it ended in the phase's time. What keeping it takes is no part of it."""
    recorded: bool
    """Whether its rows are written, as far as is known."""

    def onto(self, latest: dict[int, Entry]) -> None:
        """Put each probe's entry in the place of its last one, unless its turn did not come."""
        for entry in self.entries:
            if entry.reason != NOT_ASKED or entry.index not in latest:
                latest[entry.index] = entry


class Rounds:
    """The rounds of one phase of a run."""

    def __init__(
        self,
        phase: Phase,
        asked: Sequence[Question],
        targets: Targets,
        limit: Limit,
        left: Left,
        *,
        sends_every: int = 1,
        agent_works: bool = False,
        must_record: bool = True,
    ) -> None:
        """Ask TARGETS.

        Args:
            phase: The phase, as the rows say it.
            asked: What each round asks, in its order.
            targets: The run's nodes.
            limit: The phase's time.
            left: Where the outputs and the rows go.
            sends_every: In which rounds a value is sent and read back:
                the first, and each that comes this many after the last.
            agent_works: Whether the agent works on the nodes meanwhile.
            must_record: Whether a round without its rows is none.
        """
        self._phase: Final[Phase] = phase
        self._asked: Final = tuple(asked)
        self._targets: Final = targets
        self._limit: Final = limit
        self._left: Final = left
        self._every: Final = sends_every
        self._agent_works: Final = agent_works
        self._must_record: Final = must_record

    def sends(self, number: int) -> bool:
        """Whether a value is sent in the round NUMBER."""
        return (number - 1) % self._every == 0

    def ask(self, number: int, *, attempt: int = 1, only: Collection[int] | None = None) -> Round:
        """Ask the round NUMBER, and leave its outputs and its rows.

        A round that the stop cuts short leaves none.

        Args:
            number: The round's number, from 1.
            attempt: Which asking of the round this is, from 1.
            only: The places of the probes to ask; all without it.

        Raises:
            NoResult: An output or the rows were not taken, where they
                must be, or the service stops.
        """
        targets = self._targets.at(
            f"{self._phase} {number} {attempt}", agent_works=self._agent_works
        )
        entries: list[Entry] = []
        measured: list[tuple[Question, Verdict, Moment, int]] = []
        for one in self._asked:
            if (one.sends and not self.sends(number)) or (
                only is not None and one.index not in only
            ):
                continue
            verdict = Verdict("error", NOT_ASKED)
            if goes_on(self._limit):
                began = now()
                verdict = _measured(one, targets)
                took = (time.monotonic_ns() - began.monotonic_ns) // 1_000_000
                measured.append((one, verdict, began, took))
            if one.index is not None:
                entries.append(
                    Entry(
                        index=one.index,
                        passed=_passed(verdict),
                        reason=verdict.reason,
                        facts=dict(verdict.facts),
                    )
                )
        ended, in_time = now(), self._limit.over() is None
        # After the last probe: what keeping them takes is between no two requests of a round.
        recorded = True
        try:
            self._left.rows([self._row(number, attempt, *one) for one in measured])
        except Refused:
            if self._must_record:
                raise
            recorded = False
        found = tuple(sorted(entries, key=lambda entry: entry.index))
        return Round(found, ended, in_time, recorded)

    def _row(
        self, number: int, attempt: int, one: Question, verdict: Verdict, began: Moment, took: int
    ) -> ProbeResult:
        return ProbeResult(
            phase=self._phase,
            probe=one.probe.name,
            params=one.step.params,
            passed=_passed(verdict),
            reason=verdict.reason,
            facts=dict(verdict.facts),
            round=number,
            attempt=attempt,
            counted=one.index is not None,
            started_at=began.utc,
            started_ns=began.monotonic_ns,
            duration_ms=took,
            output_artifact=self._left.output(verdict.raw),
        )


def _passed(verdict: Verdict) -> bool | None:
    return None if verdict.outcome == "error" else verdict.outcome == "passed"


def _measured(one: Question, targets: Targets) -> Verdict:
    """What the probe found; that Incus did not do its part is no measure either."""
    try:
        return one.probe.run(targets, one.params)
    except TargetFailure as failure:
        return Verdict("error", failure.reason)
