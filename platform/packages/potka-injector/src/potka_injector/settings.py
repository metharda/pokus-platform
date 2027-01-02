"""The injector's settings: its waits and its threads, each with a default."""

from __future__ import annotations

from typing import Annotated, Final

from potka_core.settings import Settings
from pydantic import Field

BODY_LIMIT: Final = 1024 * 1024
"""The most bytes of a request's body that are read."""


class InjectorSettings(Settings):
    """The settings of the `inject` service."""

    orchestrator_timeout_s: Annotated[int, Field(ge=1, le=300)] = 30
    """The seconds the orchestrator has to take an event."""
    phase_threads: Annotated[int, Field(ge=1, le=64)] = 32
    """How many runs' phases are worked on at once, each in a thread of its own; a phase
    beyond this number waits for a thread, and its time runs meanwhile. The most is below the
    100 connections the one Incus client opens."""
