"""What becomes of an output once it was read: the model's text, and what is told of the rest.

An output is read with a cap, so what is held of it is the bytes that were
kept and how many there were in all, exactly or at least. From that:

- **The model's text** is the kept bytes up to the tool's limit, read as
  UTF-8, a byte that is none becoming U+FFFD. Where more follows, it ends
  on a character's boundary, and a marker says how many bytes were left out:
  ``[truncated N bytes]``, or ``[truncated at least N bytes]`` when the
  full size is only known to be no less.
- **What the call's event says of it**: the full size, the bytes kept,
  their SHA-256 and whether it was cut. A cut is never silent.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Final

from potka_executor.orchestrator import Output

LEAD: Final = 0xC0
CONTINUES: Final = 0x80
LONGEST: Final = 4
"""The most bytes one character has in UTF-8."""


@dataclass(frozen=True)
class Stream:
    """One output as it was read.

    Attributes:
        kept: The bytes that were kept, from its beginning.
        size: How many bytes it had in all.
        at_least: Whether SIZE is only a lower bound: the reading stopped
            counting there.

    Raises:
        ValueError: More is kept than there was, or a size below 0.
    """

    kept: bytes
    size: int
    at_least: bool = False

    def __post_init__(self) -> None:
        """Refuse an output that is miscounted."""
        if type(self.kept) is not bytes or type(self.size) is not int:
            raise ValueError("an output is bytes and their count")
        if type(self.at_least) is not bool or not len(self.kept) <= self.size:
            raise ValueError("no more is kept of an output than it had")

    @classmethod
    def whole(cls, content: bytes) -> Stream:
        """An output of which everything is kept."""
        return cls(content, len(content))

    def sha256(self) -> str:
        """The SHA-256 of the kept bytes: the name of their artifact."""
        return hashlib.sha256(self.kept).hexdigest()

    @property
    def cut(self) -> bool:
        """Whether less is kept than there was, or it is not known how much there was."""
        return self.at_least or len(self.kept) < self.size

    def counted(self) -> Output:
        """What the call's event says of this output."""
        return Output(
            size=self.size,
            at_least=self.at_least,
            kept=len(self.kept),
            sha256=self.sha256(),
            cut=self.cut,
        )


EMPTY: Final = Stream(b"", 0)
"""An output of no bytes."""


def _boundary(data: bytes, end: int) -> int:
    """The last character's boundary of DATA at or before END, which is inside DATA."""
    for back in range(1, min(LONGEST, end + 1)):
        byte = data[end - back]
        if byte & LEAD == CONTINUES:
            # Inside a character: its first byte is further back.
            continue
        length = 1 + (byte >= LEAD) + (byte >= 0xE0) + (byte >= 0xF0)
        # A character that begins here and needs more bytes than follow is cut: it is left out.
        return end - back if length > back else end
    return end


def shown(stream: Stream, limit: int) -> tuple[str, bool]:
    """The model's text of an output, and whether anything of the output is missing from it.

    Args:
        stream: The output as it was read.
        limit: The most bytes of the output the model is given. The
            text can be longer in bytes: a byte that is no text is
            shown as a character of three.

    Returns:
        The text, with the marker at its end when bytes were left out,
        and whether they were.
    """
    end = min(len(stream.kept), limit)
    if end < stream.size or stream.at_least:
        # More follows what is shown: a character that is cut there is left out with it.
        end = _boundary(stream.kept, end)
    text = stream.kept[:end].decode("utf-8", errors="replace")
    left = stream.size - end
    if left == 0 and not stream.at_least:
        return text, False
    bound = "at least " if stream.at_least else ""
    line = "" if text == "" or text.endswith("\n") else "\n"
    return f"{text}{line}[truncated {bound}{left} bytes]", True
