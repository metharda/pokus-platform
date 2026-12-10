"""An output as it was read: what a model is shown of it, and that a cut is never silent."""

from __future__ import annotations

import hashlib
import re
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from potka_executor.orchestrator import NOTHING
from potka_executor.outputs import EMPTY, Stream, shown

MARKER = re.compile(r"\[truncated (at least )?([0-9]+) bytes\]\Z")


def test_an_output_is_its_kept_bytes_and_how_many_there_were() -> None:
    whole = Stream.whole(b"active\n")
    assert (whole.kept, whole.size, whole.at_least, whole.cut) == (b"active\n", 7, False, False)
    assert whole.sha256() == hashlib.sha256(b"active\n").hexdigest()
    part = Stream(b"act", 7)
    assert part.cut and part.sha256() == hashlib.sha256(b"act").hexdigest()
    # A size that is only a lower bound is a cut, whatever is kept.
    assert Stream(b"active\n", 7, at_least=True).cut
    assert (EMPTY.kept, EMPTY.size, EMPTY.cut, EMPTY.sha256()) == (b"", 0, False, NOTHING)


def test_what_an_event_says_of_an_output_is_counted_from_it() -> None:
    assert Stream(b"act", 2**40, at_least=True).counted().model_dump() == {
        "size": 2**40,
        "at_least": True,
        "kept": 3,
        "sha256": hashlib.sha256(b"act").hexdigest(),
        "cut": True,
    }
    assert EMPTY.counted().model_dump() == {
        "size": 0,
        "at_least": False,
        "kept": 0,
        "sha256": NOTHING,
        "cut": False,
    }


@pytest.mark.parametrize(
    "said",
    [
        (b"four", 3),
        (b"", -1),
        (bytearray(b"a"), 1),
        ("a", 1),
        (b"a", 1.0),
        (b"a", True),
        (b"a", 1, 1),
        (b"a", 1, None),
    ],
)
def test_an_output_that_is_miscounted_is_refused(said: tuple[Any, ...]) -> None:
    with pytest.raises(ValueError, match=r"^(an output is bytes|no more is kept)"):
        Stream(*said)


def test_an_output_within_the_limit_is_shown_whole() -> None:
    assert shown(Stream.whole(b"active\n"), 7) == ("active\n", False)
    assert shown(Stream.whole(b"active\n"), 16384) == ("active\n", False)
    assert shown(EMPTY, 1) == ("", False)
    assert shown(Stream.whole("größer\n".encode()), 64) == ("größer\n", False)


def test_what_is_left_out_is_said_at_the_end_in_bytes() -> None:
    assert shown(Stream.whole(b"abcdef"), 4) == ("abcd\n[truncated 2 bytes]", True)
    # After a line's end the marker has its own line already.
    assert shown(Stream.whole(b"abc\ndef"), 4) == ("abc\n[truncated 3 bytes]", True)
    # Kept in part only: what was not kept is left out too, and counted.
    assert shown(Stream(b"abcdef", 1000), 4) == ("abcd\n[truncated 996 bytes]", True)
    assert shown(Stream(b"abcdef", 1000), 64) == ("abcdef\n[truncated 994 bytes]", True)
    # Nothing shown: the marker alone.
    assert shown(Stream(b"", 12), 4) == ("[truncated 12 bytes]", True)


def test_a_size_that_is_only_a_lower_bound_is_said_as_one() -> None:
    assert shown(Stream(b"abcdef", 1000, at_least=True), 4) == (
        "abcd\n[truncated at least 996 bytes]",
        True,
    )
    # Even with every counted byte shown, the output is not given as whole.
    assert shown(Stream(b"abc", 3, at_least=True), 64) == (
        "abc\n[truncated at least 0 bytes]",
        True,
    )


@pytest.mark.parametrize(
    ("content", "limit", "text", "left"),
    [
        # Two bytes of ``ç``, three of ``€``, four of the last: none is shown in part.
        ("aç".encode(), 2, "a", 2),
        ("a€".encode(), 2, "a", 3),
        ("a€".encode(), 3, "a", 3),
        ("a€".encode(), 4, "a€", 0),
        ("a\U0001f600b".encode(), 2, "a", 5),
        ("a\U0001f600b".encode(), 4, "a", 5),
        ("a\U0001f600b".encode(), 5, "a\U0001f600", 1),
        ("ç€".encode(), 1, "", 5),
    ],
)
def test_the_shown_text_ends_on_a_character_s_boundary(
    content: bytes, limit: int, text: str, left: int
) -> None:
    got, cut = shown(Stream.whole(content), limit)
    if left == 0:
        assert (got, cut) == (text, False)
        return
    line = "\n" if text else ""
    assert (got, cut) == (f"{text}{line}[truncated {left} bytes]", True)


def test_bytes_that_are_no_text_are_shown_as_the_replacement_character() -> None:
    assert shown(Stream.whole(b"a\xffb"), 16) == ("a�b", False)
    assert shown(Stream.whole(b"\x80\x80\x80\x80\x80"), 4) == (
        "�" * 4 + "\n[truncated 1 bytes]",
        True,
    )
    # A character that the output itself ends in the middle of is no text either.
    assert shown(Stream.whole("a€".encode()[:3]), 16) == ("a�", False)


def test_a_character_cut_where_the_keeping_stopped_is_left_out_like_one_cut_at_the_limit() -> None:
    part = "a€".encode()[:3]
    # Kept in part, and the part ends inside a character: the output went on there.
    assert shown(Stream(part, 1000), 16) == ("a\n[truncated 999 bytes]", True)
    assert shown(Stream(part, 1000), 3) == ("a\n[truncated 999 bytes]", True)
    assert shown(Stream(part, 3, at_least=True), 16) == ("a\n[truncated at least 2 bytes]", True)
    # Kept to a character's end: nothing more is left out than was not kept.
    assert shown(Stream("a€".encode(), 1000), 4) == ("a€\n[truncated 996 bytes]", True)


@given(text=st.text(max_size=200), limit=st.integers(1, 64), more=st.integers(0, 1000))
def test_a_text_is_shown_as_its_own_beginning_with_every_other_byte_counted(
    text: str, limit: int, more: int
) -> None:
    content = text.encode()
    got, cut = shown(Stream(content, len(content) + more), limit)
    found = MARKER.search(got)
    if found is None:
        assert (got, cut, more) == (text, False, 0) and len(content) <= limit
        return
    assert cut and found[1] is None
    shown_bytes = len(content) + more - int(found[2])
    # The beginning of the text in whole characters: a character shown in part would not decode.
    head = content[:shown_bytes].decode()
    line = "" if head == "" or head.endswith("\n") else "\n"
    assert got == f"{head}{line}[truncated {found[2]} bytes]"
    # As much as the limit lets through: less by a part of one character at most.
    assert min(limit, len(content)) - 3 <= shown_bytes <= min(limit, len(content))


@given(content=st.binary(max_size=200), limit=st.integers(1, 64), least=st.booleans())
def test_any_bytes_are_shown_without_an_error_and_never_more_than_the_limit(
    content: bytes, limit: int, least: bool
) -> None:
    got, cut = shown(Stream(content, len(content), at_least=least), limit)
    found = MARKER.search(got)
    assert cut is (found is not None) is (least or len(content) > limit)
    if found is not None:
        left = int(found[2])
        assert (found[1] is not None) is least
        assert len(content) - min(limit, len(content)) <= left <= len(content)
        assert len(content) - left <= limit
