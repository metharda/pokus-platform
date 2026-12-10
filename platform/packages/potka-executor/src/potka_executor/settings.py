"""The executor's settings: its caps, its waits and where the release's bundle lies.

They come from the service's own file (`potka_core.settings`); every one
has a default, so a service without a file runs on the defaults. A cap
bounds what one run can make the executor keep or read: a command can
write without end, and a run can call without end.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Final, Self

from potka_core.settings import Settings
from pydantic import Field, model_validator

MIB: Final = 1024 * 1024
BODY_LIMIT: Final = MIB
"""The most bytes of a request's body that are read. The largest valid call
is far below it; a larger body is a request of the wrong shape."""
BUNDLE: Final = "policy"
"""The bundle's directory in a release."""


class ExecutorSettings(Settings):
    """The settings of the `exec` service."""

    artifact_cap_bytes: Annotated[int, Field(ge=1, le=1024 * MIB)] = 16 * MIB
    """The most bytes that are kept of one stream of a command's output."""
    count_limit_bytes: Annotated[int, Field(ge=1, le=1024 * 1024 * MIB)] = 1024 * MIB
    """How far an output whose size is not stated is read on, unkept, to
    count it; past it the size is recorded as at least this. Never less
    than what is kept."""
    max_calls_per_run: Annotated[int, Field(ge=1, le=1_000_000)] = 10_000
    """The most calls of one run each of its two callers may make."""
    approval_grace_s: Annotated[int, Field(ge=1, le=300)] = 10
    """The seconds an approval's answer is waited for beyond the run's own
    approval timeout, at which the other side answers by itself. Never
    none: the two waits would end together, and which answer came first
    would be chance."""
    command_grace_s: Annotated[int, Field(ge=1, le=300)] = 15
    """The seconds a command's end is waited for beyond its own two limits."""
    orchestrator_timeout_s: Annotated[int, Field(ge=1, le=300)] = 30
    """The seconds the orchestrator has to take an artifact or an event."""
    validator_timeout_s: Annotated[int, Field(ge=1, le=300)] = 30
    """The seconds the check of a patched file has before it is ended."""
    telemetry_timeout_s: Annotated[int, Field(ge=1, le=300)] = 30
    """The seconds the query proxy has for its whole answer to a query."""
    command_threads: Annotated[int, Field(ge=1, le=1024)] = 32
    """How many commands wait for their end at once, each in a thread of
    its own kind; a run has one at a time, and a command beyond this
    number waits for a thread."""
    bundle_dir: Path | None = None
    """The directory of the bundle the policy engine serves, as an
    absolute path; None for the release's own, beside the running
    environment."""

    @model_validator(mode="after")
    def _fit(self) -> Self:
        if self.count_limit_bytes < self.artifact_cap_bytes:
            raise ValueError("count_limit_bytes is below artifact_cap_bytes")
        if self.bundle_dir is not None and not self.bundle_dir.is_absolute():
            raise ValueError("bundle_dir is not an absolute path")
        return self

    def bundle(self) -> Path:
        """The bundle's directory: the one that is set, or the release's own."""
        if self.bundle_dir is not None:
            return self.bundle_dir
        return Path(sys.prefix).parent / BUNDLE
