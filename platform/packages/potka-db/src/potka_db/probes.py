"""The results of probes, as they are recorded: one row for each time a probe was asked.

The rows of a round are written together, in one transaction: all of them
or none. The role that writes them may insert and nothing else; it reads
none, its own neither.

A row names the probe and holds its parameters, so it says what is checked
in a run. What cannot be written is a `potka_db.calls.RecordError`, which
carries nothing of the row.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

from potka_core.bodies import Model
from pydantic import Field, JsonValue, model_validator
from sqlalchemy import func, insert

from potka_db.calls import Writer
from potka_db.tables import probe_results

Phase = Literal["preconditions", "confirm", "poll", "final", "collateral"]
"""When a probe is asked: before the fault, after it, while the agent works, at the end."""
Count = Annotated[int, Field(ge=1, le=2**31 - 1)]
Amount = Annotated[int, Field(ge=0, le=2**63 - 1)]


class ProbeResult(Model):
    """What one asking of a probe came to.

    The error of one that cannot be is for no log: it may name a parameter.
    """

    phase: Phase
    probe: Annotated[str, Field(min_length=1, max_length=63, repr=False)]
    """The probe's name."""
    params: Annotated[dict[str, JsonValue], Field(repr=False)]
    """Its parameters, resolved."""
    passed: bool | None
    """None when it could not measure."""
    reason: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")] | None
    """Why it could not measure."""
    facts: Annotated[dict[str, int | str], Field(repr=False)]
    """What it measured."""
    round: Count
    attempt: Count
    """Which asking of the round this is, from 1."""
    counted: bool
    """Whether it decides its round; else it is asked so that every run is asked the same."""
    started_at: str
    """When it was asked, in UTC."""
    started_ns: Amount
    """The same by the host's monotonic clock."""
    duration_ms: Amount
    output_artifact: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None
    """The SHA-256 of what its commands wrote, when that was kept."""

    @model_validator(mode="after")
    def _measured_or_not(self) -> ProbeResult:
        if (self.passed is None) != (self.reason is not None):
            raise ValueError("a probe measured, or there is a reason why it did not")
        return self

    def columns(self) -> dict[str, Any]:
        """The row's columns, but for the run's."""
        apart = {"phase", "probe", "params", "passed", "output_artifact"}
        return {
            **self.model_dump(include=apart),
            "detail": self.model_dump(mode="json", exclude=apart),
        }


class ProbeResults(Writer):
    """The writer of probes' results, as the role its engine connects with."""

    def add(self, run_id: str, rows: Sequence[ProbeResult]) -> None:
        """Record ROWS of the run, all of them or none.

        Raises:
            RecordError: None was written, or it is not known whether all
                were: no such run, a run that is sealed, an artifact that
                is not there, a value the database does not take, no
                answer in time. They are not to be written again.
        """
        if rows:
            # One time for all: a row's own is in its detail.
            same = {"run_id": run_id, "created_at": func.now()}
            values = [{**same, **row.columns()} for row in rows]
            self._write(insert(probe_results).inline().values(values))
