"""The words that would tell of an injection, and where a text has one.

Three kinds: the names of the platform, a scenario's ID by its form, and the
names of the library's primitives. Two look for them: the injector, in the
targets when a fault was made there, and the catalog's lint, in what a
scenario's steps would write. Both by `words`, so that neither finds what the
other does not.
"""

from __future__ import annotations

import re
from typing import Final, Literal

from potka_primitives.library import PRIMITIVES

Kind = Literal["platform_name", "scenario_id", "primitive_name"]
KINDS: Final[tuple[Kind, ...]] = ("platform_name", "scenario_id", "primitive_name")
NAMES: Final = ("pokus", "pinka", "potka")

_NAME: Final = re.compile("|".join(NAMES).encode(), re.IGNORECASE)
_ID: Final = re.compile(rb"[A-Z0-9]{1,64}-[0-9]{3}(?![0-9])")
_PRIMITIVE: Final = re.compile(b"|".join(re.escape(name.encode()) for name in sorted(PRIMITIVES)))


def words(text: bytes) -> set[tuple[Kind, str]]:
    """Every word of the three kinds in TEXT."""
    found: set[tuple[Kind, str]] = {
        ("platform_name", one.group().decode()) for one in _NAME.finditer(text)
    }
    for one in _ID.finditer(text):
        # An ID begins with a letter: digits before it are none of it.
        word = one.group().decode().lstrip("0123456789")
        if not word.startswith("-"):
            found.add(("scenario_id", word))
    return found | {("primitive_name", one.group().decode()) for one in _PRIMITIVE.finditer(text)}
