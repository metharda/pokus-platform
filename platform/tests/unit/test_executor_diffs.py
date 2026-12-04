"""The executor's applier of a unified diff: exact, held to what GNU patch made of kept cases."""

from __future__ import annotations

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from potka_executor.diffs import HUNK, Patched, Rejected, apply, lines_of
from potka_testing import patches
from potka_testing.patches import CASES, END, TEXT, Case, N, digest, kept, unified
from potka_testing.patches import diff as lines

KEPT_FIRST, KEPT = kept()
BY_NAME = {case.name: case for case in CASES}
STRICTER = {
    "two hunks over the same lines": ("out_of_order", 2),
    "lines added beyond the file's end": ("out_of_range", 1),
    "a line of words before the names": ("not_a_diff", None),
    "a line of words between the hunks": ("not_a_diff", None),
    "a second file": ("another_file", None),
    "the new name is no file": ("another_file", None),
    "a new name": ("another_file", None),
    "a new mode": ("another_file", None),
    "a line added after a last line without a line feed": ("no_newline", None),
    "nothing": ("no_hunk", None),
}
"""What the program applies at the place named and the applier refuses, by a rule of its own."""
MORE = {
    "the diff has no line feed at its end": TEXT.replace("four", "FOUR"),
}
"""What the program calls malformed and the applier applies: its last line is read as a line."""
WHY = {
    "the second hunk first": ("out_of_order", 2),
    "the same hunk twice": ("out_of_order", 2),
    "a hunk that changes nothing": ("not_a_diff", 1),
    "the hunk two lines too early": ("no_match", 1),
    "the hunk two lines too late": ("no_match", 1),
    "a kept line that is not the file's": ("no_match", 1),
    "a removed line that is not the file's": ("no_match", 1),
    "a hunk beyond the file's end": ("out_of_range", 1),
    "the first line counted as line 0": ("out_of_range", 1),
    "fewer lines than the header counts": ("not_a_diff", 1),
    "more lines than the header counts": ("not_a_diff", None),
    "a header that is none": ("not_a_diff", 1),
    "no hunk": ("no_hunk", None),
    "the old name is no file": ("another_file", None),
    "a last line without a line feed, not said": ("no_match", 1),
    "a line said to have no line feed that has one": ("no_match", 1),
    "a line without a line feed added before the last": ("no_newline", None),
    "no line before the words on a line feed": ("not_a_diff", 1),
    "a file with carriage returns and a diff without": ("no_match", 1),
    "spaces where the file has a tab": ("no_match", 1),
    **STRICTER,
}
"""Why each case written by hand is refused, and at which hunk."""


def at_its_place(ran: dict[str, object]) -> bool:
    """Whether the program applied a case where its hunks say, giving no context up."""
    said = str(ran["said"])
    return ran["status"] == 0 and "offset" not in said and "fuzz" not in said


# The kept file.


def test_the_kept_file_is_of_the_program_and_of_these_cases() -> None:
    strict, loose = patches.STRICT, patches.LOOSE
    assert (KEPT_FIRST["program"], patches.PROGRAM) == ("GNU patch 2.7.6", "GNU patch 2.7.6")
    assert (KEPT_FIRST["strict"], KEPT_FIRST["loose"]) == (list(strict), list(loose))
    # The two runs differ in the fuzz alone.
    assert [word for word in strict if word not in loose] == ["--fuzz=0"]
    assert [word for word in strict if word != "--fuzz=0"] == list(loose)
    assert set(KEPT_FIRST) == {"program", "package", "recorded", "strict", "loose"}
    # Every case as it is now is the one the program was run on, and no other is kept.
    assert list(KEPT) == [case.name for case in CASES] and len(KEPT) == len(CASES) == 90
    assert [KEPT[case.name]["inputs"] for case in CASES] == [case.inputs for case in CASES]
    for ran in KEPT.values():
        assert set(ran) == {"name", "inputs", "strict", "loose"}
        for run in (ran["strict"], ran["loose"]):
            assert set(run) == {"status", "said", "new"} and run["status"] in (0, 1, 2)
            assert (run["new"] is None) == (run["status"] != 0)


def test_the_kept_cases_have_each_kind_of_them() -> None:
    strict = {name: ran["strict"] for name, ran in KEPT.items()}
    loose = {name: ran["loose"] for name, ran in KEPT.items()}
    clean = [name for name in KEPT if at_its_place(strict[name])]
    moved = [
        name for name in KEPT if strict[name]["status"] == 0 and "offset" in strict[name]["said"]
    ]
    fuzzy = [
        name
        for name in KEPT
        if strict[name]["status"] == 1
        and loose[name]["status"] == 0
        and "fuzz" in loose[name]["said"]
    ]
    refused = [name for name in KEPT if loose[name]["status"] != 0]
    # Applied where it says; applied only elsewhere; only with context given up; never.
    assert (len(clean), len(moved), len(fuzzy), len(refused)) == (47, 15, 16, 12)
    assert len(clean) + len(moved) + len(fuzzy) + len(refused) == len(KEPT)
    # Without fuzz the program gives no context up, so "fuzz" is in none of those runs.
    assert not any("fuzz" in ran["said"] for ran in strict.values())
    assert set(STRICTER) <= set(clean) and not set(MORE) & set(clean)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_a_case_ends_as_the_program_s_did_at_the_place_named_or_is_refused(case: Case) -> None:
    ran = KEPT[case.name]["strict"]
    if case.name in MORE:
        assert ran["status"] == 2 and apply(case.old, case.diff).text == MORE[case.name]
    elif at_its_place(ran) and case.name not in STRICTER:
        assert digest(apply(case.old, case.diff).text.encode()) == ran["new"]
    else:
        with pytest.raises(Rejected) as refused:
            apply(case.old, case.diff)
        if case.name in WHY:
            assert (refused.value.why, refused.value.hunk) == WHY[case.name]
        else:
            # A case made by rule: its place moved, or a kept line changed.
            assert refused.value.why in ("no_match", "out_of_range") and refused.value.hunk


def test_every_case_by_hand_that_is_refused_says_why() -> None:
    by_hand = [case.name for case in CASES if not case.name.startswith("made ")]
    refused = set()
    for name in by_hand:
        try:
            apply(BY_NAME[name].old, BY_NAME[name].diff)
        except Rejected:
            refused.add(name)
    assert refused == set(WHY) and len(by_hand) == 54 and len(refused) == 30


# What a diff makes of a file.


@pytest.mark.parametrize(
    ("name", "text", "origin", "removed"),
    [
        ("a line changed", TEXT.replace("four", "FOUR"), (1, 2, 3, 0, 5, 6, 7, 8, 9, 10), 1),
        ("lines added at the start", "zero\nhalf\n" + TEXT, (0, 0, *range(1, 11)), 0),
        ("lines added at the end", TEXT + "eleven\n", (*range(1, 11), 0), 0),
        ("lines added in the middle", TEXT.replace("six\n", "a\nb\nsix\n"),
         (1, 2, 3, 4, 5, 0, 0, 6, 7, 8, 9, 10), 0),
        ("lines removed", TEXT.replace("three\nfour\n", ""), (1, 2, 5, 6, 7, 8, 9, 10), 2),
        ("every line removed", "", (), 2),
        ("a file that was empty", "one\ntwo\n", (0, 0), 0),
        ("two hunks", TEXT.replace("two", "TWO").replace("eight\n", "eight\nand\n"),
         (1, 0, 3, 4, 5, 6, 7, 8, 0, 9, 10), 1),
        ("two hunks that touch", TEXT.replace("two", "TWO").replace("three", "THREE"),
         (1, 0, 0, 4, 5, 6, 7, 8, 9, 10), 2),
        ("where it lands in the new file is wrong", TEXT.replace("four", "FOUR"),
         (1, 2, 3, 0, 5, 6, 7, 8, 9, 10), 1),
        ("empty lines after the last hunk", TEXT.replace("four", "FOUR"),
         (1, 2, 3, 0, 5, 6, 7, 8, 9, 10), 1),
        ("an empty line for an empty line that is kept", "one\n\nTHREE\n", (1, 2, 0), 1),
        ("a removed line that looks like a name", "two\n", (2,), 1),
        ("an added line that looks like a name", "one\n++ b\n", (1, 0), 0),
        ("the last line has no line feed and is changed", "one\nTWO", (1, 0), 1),
        ("the last line gets its line feed", "one\ntwo\n", (1, 0), 1),
        ("the last line loses its line feed", "one\ntwo", (1, 0), 1),
        ("a form feed in a line", "one\x0ctwo\nTHREE\n", (1, 0), 1),
        ("letters beyond ASCII", "größe 1\nµ 文字 🙂\nende\n", (1, 0, 3), 1),
    ],
)  # fmt: skip
def test_a_diff_is_applied_where_it_says_and_each_line_s_origin_is_known(
    name: str, text: str, origin: tuple[int, ...], removed: int
) -> None:
    case = BY_NAME[name]
    hunks = sum(line.startswith("@@") for line in case.diff.split("\n"))
    made = apply(case.old, case.diff)
    assert made == Patched(case.old, text, origin, hunks, removed)
    assert made.added == tuple(number for number, old in enumerate(origin, 1) if old == 0)


def test_two_hunks_that_only_add_at_one_place_are_applied_in_their_order() -> None:
    made = apply(TEXT, lines("@@ -4,0 +5 @@|+a|@@ -4,0 +6 @@|+b|@@ -4,0 +7,2 @@|+c|+d"))
    assert made.text == TEXT.replace("four\n", "four\na\nb\nc\nd\n")
    assert made.origin == (1, 2, 3, 4, 0, 0, 0, 0, 5, 6, 7, 8, 9, 10)
    assert (made.old, made.hunks, made.removed, made.added) == (TEXT, 3, 0, (5, 6, 7, 8))


def test_every_line_of_a_result_has_its_origin_and_no_other_line_has_one() -> None:
    # A last line without a line feed, kept, changed, and given one.
    for old, diff, text, origin in (
        ("a\nb", f"@@ -1,2 +1,2 @@|-a|+A| b|{END}", "A\nb", (0, 2)),
        ("a\nb", f"@@ -2 +2 @@|-b|{END}|+B|{END}", "a\nB", (1, 0)),
        ("a\nb", f"@@ -2 +2,2 @@|-b|{END}|+b|+c", "a\nb\nc\n", (1, 0, 0)),
        ("a\n", f"@@ -1 +1 @@|-a|+a|{END}", "a", (0,)),
        ("a\n", "@@ -1 +0,0 @@|-a", "", ()),
    ):
        made = apply(old, lines(diff).removesuffix("\n"))
        assert (made.text, made.origin) == (text, origin), diff
        assert len(made.origin) == len(lines_of(made.text)), diff


def test_lines_removed_and_added_in_one_hunk_keep_the_other_lines_origins() -> None:
    made = apply(TEXT, lines(N + "@@ -8,3 +8 @@| eight|-nine|-ten"))
    assert made == Patched(TEXT, TEXT.replace("nine\nten\n", ""), tuple(range(1, 9)), 1, 2)
    again = apply(TEXT, lines(N + "@@ -2,4 +2,3 @@|-two|+a|+b|-three| four|-five"))
    assert again.text == "one\na\nb\nfour\nsix\nseven\neight\nnine\nten\n"
    assert (again.origin, again.added, again.removed) == ((1, 0, 0, 4, 6, 7, 8, 9, 10), (2, 3), 3)


@pytest.mark.parametrize(
    "ending", ["\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
)
def test_a_line_ends_at_a_line_feed_and_at_nothing_else(ending: str) -> None:
    old = f"a{ending}b\nc\n"
    assert lines_of(old) == [f"a{ending}b\n", "c\n"]
    # The diff names the whole line, with what a reader of text would take for its end.
    whole = apply(old, f"@@ -1,2 +1,2 @@\n a{ending}b\n-c\n+C\n")
    assert whole.text == f"a{ending}b\nC\n" and whole.added == (2,)
    # Split there, the diff's lines are not the file's: it has two, and its first is neither.
    with pytest.raises(Rejected, match=r"^out_of_range$"):
        apply(old, "@@ -1,3 +1,3 @@\n a\n b\n-c\n+C\n")
    with pytest.raises(Rejected, match=r"^no_match$"):
        apply(old, "@@ -1,2 +1,2 @@\n a\n-c\n+C\n")
    added = apply(old, f"@@ -2 +2 @@\n-c\n+x{ending}y\n")
    assert added.text == f"a{ending}b\nx{ending}y\n" and lines_of(added.text)[1] == f"x{ending}y\n"


def test_a_text_s_lines_are_its_own_with_their_line_feeds() -> None:
    assert lines_of("") == [] and lines_of("\n") == ["\n"] and lines_of("a") == ["a"]
    assert lines_of("a\n\nb") == ["a\n", "\n", "b"] and lines_of("a\nb\n") == ["a\n", "b\n"]
    for text in ("", "a", "a\n", "\n\n", "a\r\nb", "a\nb\n\n"):
        assert "".join(lines_of(text)) == text


# What is refused.


@pytest.mark.parametrize(
    ("diff", "why", "hunk"),
    [
        # A header's numbers, and what else it may hold.
        ("@@ -4 +4 @@x|-four|+FOUR", "not_a_diff", 1),
        ("@@ -4 +4 @@|-four|+FOUR", None, None),
        ("@@ -4 +4 @@ |-four|+FOUR", None, None),
        ("@@ -4,1 +4,1 @@ any words @@ here|-four|+FOUR", None, None),
        ("@@ -1234567890 +4 @@|-four|+FOUR", "not_a_diff", 1),
        ("@@ -4 +1234567890 @@|-four|+FOUR", "not_a_diff", 1),
        ("@@ -4,1234567890 +4 @@|-four|+FOUR", "not_a_diff", 1),
        ("@@ -999999999 +4 @@|-four|+FOUR", "out_of_range", 1),
        ("@@ -4,999999999 +4 @@|-four|+FOUR", "not_a_diff", 1),
        ("@@ -4 +4,999999999 @@|-four|+FOUR", "not_a_diff", 1),
        ("@@ - 4 +4 @@|-four|+FOUR", "not_a_diff", 1),
        ("@@ -+4 +4 @@|-four|+FOUR", "not_a_diff", 1),
        ("@@ -4 +4|-four|+FOUR", "not_a_diff", 1),
        ("@@@ -4 -4 +4 @@@|-four|+FOUR", "not_a_diff", 1),
        (" @@ -4 +4 @@|-four|+FOUR", "no_hunk", None),
        # A hunk's lines.
        ("@@ -4 +4 @@|-four|+FOUR|@@ -6 +6 @@|-six|*SIX", "not_a_diff", 2),
        ("@@ -4 +4 @@|-four|\tFOUR", "not_a_diff", 1),
        ("@@ -4 +4 @@|*four", "not_a_diff", 1),
        ("@@ -4 +4 @@\r|-four|+FOUR", "not_a_diff", 1),
        (f"@@ -10 +10,2 @@| ten|+|{END}", "not_a_diff", 1),
        (f"@@ -10 +10 @@|-ten|+|{END}", "not_a_diff", 1),
        (f"@@ -4,2 +4,2 @@|-four|+FOUR||{END}", "not_a_diff", 1),
        (f"@@ -4,2 +4,2 @@| four|{END}|-five|+FIVE", "no_match", 1),
        (f"@@ -4 +4 @@|{END}|-four|+FOUR", "not_a_diff", 1),
        ("@@ -4,2 +4,2 @@|*four|-five|+FIVE", "not_a_diff", 1),
        ("@@ -4,2 +4,2 @@|\\four|-five|+FIVE", "not_a_diff", 1),
        ("@@ -4 +4 @@|-four", "not_a_diff", 1),
        ("@@ -4,0 +5 @@", "not_a_diff", 1),
        ("@@ -4,0 +5,0 @@", "not_a_diff", 1),
        ("@@ -4,2 +4,2 @@| four| five", "not_a_diff", 1),
        ("@@ -4 +4 @@|-four|+FOUR|+more", "not_a_diff", None),
        (f"@@ -4 +4 @@|-four|+FOUR|{END}|{END}", "not_a_diff", None),
        # Where a hunk is.
        ("@@ -0 +1 @@|-one|+ONE", "out_of_range", 1),
        ("@@ -0,2 +1 @@|-one|-two|+ONE", "out_of_range", 1),
        ("@@ -10,2 +10 @@|-ten|-eleven|+TEN", "out_of_range", 1),
        ("@@ -11 +11 @@|-eleven|+ELEVEN", "out_of_range", 1),
        ("@@ -11,0 +12 @@|+twelve", "out_of_range", 1),
        ("@@ -10,0 +11 @@|+eleven", None, None),
        ("@@ -4 +4 @@|-four|+FOUR|@@ -4,0 +5 @@|+more", None, None),
        ("@@ -4 +4 @@|-four|+FOUR|@@ -3,0 +5 @@|+more", "out_of_order", 2),
        ("@@ -4,2 +4,2 @@|-four|+FOUR| five|@@ -5 +5 @@|-five|+FIVE", "out_of_order", 2),
        # What is there.
        ("@@ -4 +4 @@|-four |+FOUR", "no_match", 1),
        ("@@ -4 +4 @@|-Four|+FOUR", "no_match", 1),
        ("@@ -4 +4 @@|- four|+FOUR", "no_match", 1),
        ("@@ -2 +2 @@|-two|+TWO|@@ -4,2 +4,2 @@| four|-fife|+FIVE", "no_match", 2),
        # The lines that name the file, and what asks for more than its content.
        ("--- a/f|@@ -4 +4 @@|-four|+FOUR", "not_a_diff", None),
        ("+++ b/f|--- a/f|@@ -4 +4 @@|-four|+FOUR", "not_a_diff", None),
        ("--- a/f|+++ b/f|+++ b/g|@@ -4 +4 @@|-four|+FOUR", "not_a_diff", None),
        ("index 1..2|diff --git a/f b/f|" + N + "@@ -4 +4 @@|-four|+FOUR", "not_a_diff", None),
        ("diff a b|diff a b|" + N + "@@ -4 +4 @@|-four|+FOUR", "not_a_diff", None),
        ("diff --git a/f b/f|@@ -4 +4 @@|-four|+FOUR", None, None),
        ("Index: f|" + N + "@@ -4 +4 @@|-four|+FOUR", "not_a_diff", None),
        ("--- /dev/null\t1970-01-01|+++ b/f|@@ -4 +4 @@|-four|+FOUR", "another_file", None),
        ("--- a/f|+++  /dev/null |@@ -4 +4 @@|-four|+FOUR", "another_file", None),
        ("--- a/dev/null|+++ b/dev/null|@@ -4 +4 @@|-four|+FOUR", None, None),
        ("new file mode 100644|" + N + "@@ -4 +4 @@|-four|+FOUR", "another_file", None),
        ("deleted file mode 100644|" + N + "@@ -4 +4 @@|-four|+FOUR", "another_file", None),
        (
            "similarity index 90%|copy from f|copy to g|" + N + "@@ -4 +4 @@|-four|+FOUR",
            "another_file",
            None,
        ),
        ("Binary files a/f and b/f differ", "another_file", None),
        ("GIT binary patch|literal 3", "another_file", None),
        (N + "@@ -4 +4 @@|-four|+FOUR|diff --git a/g b/g", "another_file", None),
        (N + "@@ -4 +4 @@|-four|+FOUR|Index: g", "another_file", None),
        (N + "@@ -4 +4 @@|-four|+FOUR||rename from f", "another_file", None),
        (N + "@@ -4 +4 @@|-four|+FOUR||words", "not_a_diff", None),
        (N + "@@ -4 +4 @@|-four|+FOUR| ", "not_a_diff", None),
    ],
)
def test_a_diff_that_is_none_or_does_not_fit_is_refused_with_its_reason(
    diff: str, why: str | None, hunk: int | None
) -> None:
    if why is None:
        assert apply(TEXT, lines(diff)).text != TEXT
        return
    with pytest.raises(Rejected) as refused:
        apply(TEXT, lines(diff))
    assert (refused.value.why, refused.value.hunk, str(refused.value)) == (why, hunk, why)


def test_a_header_is_matched_whole_and_its_numbers_are_ascii_and_bounded() -> None:
    whole, short = HUNK.fullmatch("@@ -1,2 +3,4 @@"), HUNK.fullmatch("@@ -1 +3 @@ x")
    assert whole is not None and whole.groups() == ("1", "2", "3", "4")
    assert short is not None and short.groups() == ("1", None, "3", None)
    nones = (
        "@@ -1,2 +3,4 @@\n",
        "@@ -1,2  +3,4 @@",
        "@@ -1,2 +3,4 @@x",
        "@@ -\u0661 +3 @@",
        "@@ -1, +3 @@",
    )
    for none in nones:
        assert HUNK.fullmatch(none) is None, none


# Whatever the file and the change.

ALPHABET = ["a", "b", " ", "\t", "-", "+", "@", "\\", "\r", "\x0c", "é", "{", "}", ";", "#", '"']
LINE = st.text(alphabet=ALPHABET, max_size=4)
TEXTS = st.builds(
    lambda body, last: "".join(f"{line}\n" for line in body) + last,
    st.lists(LINE, max_size=12),
    st.one_of(st.just(""), LINE),
)


@settings(max_examples=500, deadline=None, derandomize=True, database=None)
@given(old=TEXTS, new=TEXTS, context=st.integers(0, 3), named=st.booleans())
def test_the_diff_of_two_texts_makes_the_second_of_the_first(
    old: str, new: str, context: int, named: bool
) -> None:
    diff = unified(old, new, context, named=named)
    if old == new:
        assert diff == ("--- a/f\n+++ b/f\n" if named else "")
        with pytest.raises(Rejected, match=r"^no_hunk$"):
            apply(old, diff)
        return
    made = apply(old, diff)
    assert made.text == new
    now = lines_of(new)
    # Every added line is one of the diff's, in its place; the counts are the diff's.
    body = [line for line in diff.split("\n")[2 if named else 0 :] if line[:2] not in ("@@", "\\ ")]
    plus = [line[1:] for line in body if line.startswith("+")]
    assert [now[number - 1].rstrip("\n") for number in made.added] == plus
    assert made.removed == sum(line.startswith("-") for line in body)
    assert made.hunks == sum(line.startswith("@@") for line in diff.split("\n"))
    # Every other line is the old content's line of its number, and those go up.
    was = lines_of(old)
    assert len(made.origin) == len(now)
    kept = [number for number in made.origin if number]
    assert kept == sorted(set(kept)) and made.removed == len(was) - len(kept)
    assert all(now[at] == was[number - 1] for at, number in enumerate(made.origin) if number)
    assert made.added == tuple(at for at, number in enumerate(made.origin, 1) if not number)


NUMBERED = st.lists(st.integers(0, 2), min_size=1, max_size=14)


def numbered(kinds: list[int]) -> str:
    """A text no two lines of which are the same: each has its number."""
    return "".join(f"{number} {kind}\n" for number, kind in enumerate(kinds))


@settings(max_examples=300, deadline=None, derandomize=True, database=None)
@given(was=NUMBERED, now=NUMBERED, context=st.integers(1, 3), data=st.data())
def test_a_diff_fits_only_the_text_it_was_made_of(
    was: list[int], now: list[int], context: int, data: st.DataObject
) -> None:
    old, new = numbered(was), numbered(now)
    assume(old != new)
    diff = unified(old, new, context)
    assert apply(old, diff).text == new
    # One line more before it all: every hunk is one line off, and fits nowhere else.
    with pytest.raises(Rejected) as moved:
        apply("more\n" + old, diff)
    assert moved.value.why in ("no_match", "out_of_range")
    # One line of the file that a hunk holds is another: that hunk does not fit.
    held = []
    for line in diff.split("\n"):
        header = HUNK.fullmatch(line)
        if header is not None:
            first, count = int(header[1]), 1 if header[2] is None else int(header[2])
            held += list(range(first - 1, first - 1 + count))
    if held:
        other = lines_of(old)
        other[data.draw(st.sampled_from(held))] = "other\n"
        with pytest.raises(Rejected, match=r"^no_match$"):
            apply("".join(other), diff)
