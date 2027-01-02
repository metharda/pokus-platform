"""The poll: when what was broken is resolved, seen from beside while the agent works.

Rounds start at fixed times from the poll's start, whatever they find, and two
never overlap: a start that falls into a round is skipped and counted. Nothing
of a poll decides the run.

**What a round that passes says** depends on whether a probe that decides sends
a value and reads it back. That one is not asked in every round, so a round
without it that passes is held: the next round with it confirms it, and then
it counts from its own end, or drops it. A round that failed drops it too. One that
could not be measured changes nothing.
"""

from __future__ import annotations

import math
from typing import Final, Literal

from potka_core.limits import Limit
from potka_core.service import Moment

from potka_verifier.answers import Polled, Relapse
from potka_verifier.phases import Left
from potka_verifier.requests import Polls
from potka_verifier.rounds import Round, Rounds

type Outcome = Literal["passed", "failed", "not_measured"]
type Change = Literal["resolved", "relapsed"]


def outcome(last: Round) -> Outcome:
    """What a round came to: one that failed is enough, and a round that asked nothing says none."""
    found = {entry.passed for entry in last.entries}
    if False in found:
        return "failed"
    return "not_measured" if None in found or not found else "passed"


class Seen:
    """What the rounds of a poll come to, one after the other."""

    def __init__(
        self, state: Literal["never", "resolved", "relapsed"], held: Moment | None, sends: bool
    ) -> None:
        """Go on from STATE and HELD.

        Args:
            state: What an earlier poll's rounds came to.
            held: The end of a round of it that waits to be confirmed.
            sends: Whether a probe that decides sends a value.
        """
        self._state: Literal["never", "resolved", "relapsed"] = state
        # Without a probe that sends one no round waits for anything.
        self._held = held if sends else None
        self._sends: Final = sends
        self._first: Moment | None = None
        self.confirmed: Moment | None = None
        self.relapses: list[Relapse] = []

    @property
    def first(self) -> Moment | None:
        """The first round that passed, confirmed or not."""
        return self._held if self._state == "never" else self._first

    def take(self, found: Outcome, ended: Moment, *, sent: bool) -> tuple[Change, Moment] | None:
        """Take a round that came to FOUND; what it changed, and since when."""
        if found == "not_measured":
            return None
        if found == "failed":
            self._held = None
            if self._state != "resolved":
                return None
            self._state = "relapsed"
            self.relapses.append(Relapse(lost=ended, regained=None))
            return "relapsed", ended
        if self._state == "resolved":
            return None
        since = self._held or ended
        if self._sends and not sent:
            self._held = since
            return None
        if self._state == "never":
            self._first, self.confirmed = since, ended
        else:
            lost = self.relapses.pop().lost if self.relapses else None
            self.relapses.append(Relapse(lost=lost, regained=since))
        self._state = "resolved"
        return "resolved", since


def polled(
    rounds: Rounds,
    seen: Seen,
    asked: Polls,
    until: Limit,
    limit: Limit,
    left: Left,
    every: int,
) -> Polled:
    """Ask a round at each start until UNTIL is over, and the one that runs then to its end.

    LIMIT is the time of that one's end, and the clock: a stop leaves it as it is.
    """
    whole, began, number, due = until.left(), limit.left(), asked.first_round, 0
    skipped = not_measured = not_recorded = 0
    found: Outcome | None = None
    while until.over() is None:
        last = rounds.ask(number)
        found = outcome(last)
        not_measured += found == "not_measured"
        not_recorded += not last.recorded
        change = seen.take(found, last.ended, sent=rounds.sends(number))
        if change is not None:
            left.event(*change)
        number += 1
        # The next start that has not passed; none is due after the poll's own time.
        gone = min(whole, began - limit.left())
        following = max(due + 1, math.ceil(gone / asked.interval_s))
        skipped += following - due - 1
        due = following
        until.rest(due * asked.interval_s - gone)
    left.told()
    return Polled(
        first_resolved=seen.first,
        confirmed_at=seen.confirmed,
        relapses=tuple(seen.relapses),
        last=found,
        round_trip_every=every,
        run=number - asked.first_round,
        skipped=skipped,
        not_measured=not_measured,
        not_recorded=not_recorded,
    )
