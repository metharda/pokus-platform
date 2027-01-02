"""The verifier's settings: its waits, its threads and its pace, each with a default."""

from __future__ import annotations

from typing import Annotated, Final

from potka_core.settings import Settings
from pydantic import Field

MIB: Final = 1024 * 1024
BODY_LIMIT: Final = MIB
"""The most bytes of a request's body that are read."""
BASELINE_LIMIT: Final = 8 * MIB
"""The same where a baseline comes with the request."""


class VerifierSettings(Settings):
    """The settings of the `verify` service."""

    orchestrator_timeout_s: Annotated[int, Field(ge=1, le=300)] = 30
    """The seconds the orchestrator has to take an artifact or an event."""
    phase_threads: Annotated[int, Field(ge=1, le=64)] = 32
    """How many runs are worked on at once, each in a thread of its own; a
    phase beyond this number waits for a thread, and its time runs
    meanwhile. The most is below the 100 connections the one Incus client
    opens. A poll has a thread beside these, and like a phase one connection:
    beyond 100 runs at once, each with one of the two, they wait for one."""
    round_trip_every: Annotated[int, Field(ge=1, le=1000)] = 12
    """In which rounds of a poll, and of those that confirm a fault, a value
    is sent and read back: the first, and then each that comes this many
    rounds after the last such. It is the same in every run, whatever a
    round finds, or the model could read the verdict from the requests its
    target gets."""
