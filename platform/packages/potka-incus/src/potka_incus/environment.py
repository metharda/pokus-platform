"""The environment every command of the platform runs with in an instance.

The command path and the locale ``C``, so that neither a profile's
settings nor a target's locale decides which program runs or how its
errors read. Whatever runs a command through the client gives it these
variables and no others.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

# The directories a command's program is looked for in, in order: Incus's own default.
PATH: Final = ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")
ENVIRONMENT: Final[Mapping[str, str]] = MappingProxyType({"PATH": ":".join(PATH), "LC_ALL": "C"})
