"""What the verifier answers: how each phase ended, and why a request has no result.

An entry of a probe says which of the request's it is by its place, and
never what it is or asks. A probe that could not measure is neither passed
nor failed, and a phase that has to decide on one is ``not_measured``:
nothing that is ours, or Incus's, ever counts as the target's state.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Annotated, ClassVar, Literal

from potka_core.bodies import Model
from potka_core.service import FAILED, Moment, NoResult
from pydantic import Field, model_validator


class Entry(Model):
    """What one probe of a request came to.

    Only the probes that decide have one. The health probes that are asked beside
    them decide nothing, and only their rows tell of them.
    """

    index: Annotated[int, Field(ge=0)]
    """Its place among the request's ``probes``, from 0. Where the health probes
    decide too, theirs come after these."""
    passed: bool | None
    """None when it could not measure."""
    reason: str | None = None
    """Why it could not, a word of the library's, or ``not_asked``."""
    facts: dict[str, int | str] = Field(default_factory=dict, repr=False)
    """What it measured: numbers, and words of the library's. Their names tell which
    probe it was."""

    @model_validator(mode="after")
    def _measured_or_not(self) -> Entry:
        if (self.passed is None) != (self.reason is not None):
            raise ValueError("a probe measured, or there is a reason why it did not")
        return self


class Until(Model):
    """How a phase ended that asks again until all its probes pass in one round."""

    result: Literal["passed", "failed"]
    """Failed: its time was over before."""
    rounds: Annotated[int, Field(ge=0)]
    passed_at: Moment | None
    """The end of the round that passed."""
    probes: tuple[Entry, ...]
    """What each came to when it was last asked."""

    @model_validator(mode="after")
    def _when(self) -> Until:
        if (self.result == "passed") != (self.passed_at is not None):
            raise ValueError("a phase that passed has a time, and no other has")
        if self.passed_at is not None and not (
            self.rounds and self.probes and all(entry.passed for entry in self.probes)
        ):
            raise ValueError("a phase passes by a round in which every probe passed")
        return self


class Captured(Model):
    """How the baseline ended."""

    result: Literal["captured", "failed"]
    artifact: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    """The SHA-256 of what was captured, which the orchestrator has."""
    reason: str | None = None
    """Why it was not."""

    @model_validator(mode="after")
    def _one_of_two(self) -> Captured:
        captured = self.result == "captured"
        if captured != (self.artifact is not None) or captured != (self.reason is None):
            raise ValueError("a baseline has an artifact, or a reason why there is none")
        return self


def decided(passed: Iterable[bool | None]) -> Literal["passed", "failed", "not_measured"]:
    """What PASSED, each probe's, comes to where one that could not measure leaves it open."""
    known = tuple(passed)
    if None in known:
        return "not_measured"
    return "passed" if all(known) else "failed"


class Decided(Model):
    """How a phase ended that asks once and decides."""

    result: Literal["passed", "failed", "not_measured"]
    at: Moment
    probes: Annotated[tuple[Entry, ...], Field(min_length=1)]
    """All of them, whatever the first came to."""

    @model_validator(mode="after")
    def _by_its_probes(self) -> Decided:
        if self.result != decided(entry.passed for entry in self.probes):
            raise ValueError("a phase that asks once is what its probes came to")
        return self


class Started(Model):
    """A poll that runs."""

    started_at: Moment


class Relapse(Model):
    """A time in which what had been resolved was not."""

    lost: Moment | None
    """None when an earlier poll saw it, which this one goes on with."""
    regained: Moment | None
    """None when the poll ended before, or before a round trip confirmed it."""


class Polled(Model):
    """What a poll saw, from its start to its end.

    A poll that goes on with an earlier one may see a relapse of what that one saw
    resolved, and so has no first round of its own.
    """

    first_resolved: Moment | None
    """The first round that passed."""
    confirmed_at: Moment | None
    """The round that sent a value, read it back and so confirmed it; None while none has.
    Where no probe that decides sends one, the first round that passed."""
    relapses: tuple[Relapse, ...]
    last: Literal["passed", "failed", "not_measured"] | None
    """The last round; None when there was none."""
    round_trip_every: Annotated[int, Field(ge=1)]
    run: Annotated[int, Field(ge=0)]
    """How many rounds there were."""
    skipped: Annotated[int, Field(ge=0)]
    """How many were due while another ran."""
    not_measured: Annotated[int, Field(ge=0)]
    """Of those that ran, how many neither passed nor failed."""
    not_recorded: Annotated[int, Field(ge=0)]
    """Of those that ran, how many are not known to have rows."""

    @model_validator(mode="after")
    def _of_its_rounds(self) -> Polled:
        if (self.last is None) != (self.run == 0):
            raise ValueError("a poll has a last round when it had one")
        if max(self.not_measured, self.not_recorded) > self.run:
            raise ValueError("no more rounds than there were")
        if any(one.lost is None for one in self.relapses[1:]):
            raise ValueError("only the first relapse may have begun before the poll")
        return self


class Refused(NoResult):
    """A request that has no result, by the verifier's own words beside the shared ones."""

    STATUS: ClassVar[Mapping[str, int]] = {
        **NoResult.STATUS,
        "time_too_short": 422,
        "poll_running": 409,
        "no_poll": 404,
        "database_unavailable": FAILED,
        "artifact_unavailable": FAILED,
    }
