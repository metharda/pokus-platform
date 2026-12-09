from __future__ import annotations

from pathlib import Path

import pytest

from potka_ci import policy_page
from potka_ci.policy_page import PageError, page, rules

ROOT = Path(__file__).resolve().parents[2]
# A Rego of two rules: the decision's, with two answers, and one it reads.
VERDICT = """# METADATA
# title: The answers
# description: >-
#   Tried in order.
# scope: document
# custom:
#   answers:
#     - rule_id: first
#       order: 1
#       condition: A | B.
#       effect: deny
#       rationale: >-
#         Why the
#         first.
#     - rule_id: second
#       order: 2
#       condition: Otherwise.
#       effect: allow
#       rationale: Why the second.
default verdict := {"effect": "deny", "rule_id": "first", "reason": "first"}

verdict := answer("deny", "first", "first") if {
	not ok
} else := answer("allow", "second", "second")
"""
OK = """
# METADATA
# title: Good
# description: It holds.
# scope: document
ok if input.ok == true

ok if input.fine == true
"""
SMALL = "package p\n\n" + VERDICT + OK


def answered(text: str) -> list[policy_page.Answer]:
    found = [rule for rule in rules(text) if rule.name == "verdict"]
    return policy_page.answers(found[0])


def test_every_rule_of_the_tree_s_rego_is_on_the_page_and_the_answers_in_their_order() -> None:
    text = (ROOT / policy_page.REGO).read_text(encoding="utf-8")
    made = policy_page.generate(ROOT)
    found = rules(text)
    listed = answered(text)
    assert [answer.order for answer in listed] == list(range(1, 22))
    others = [rule for rule in found if rule.name != "verdict"]
    assert len(others) == 23
    for answer in listed:
        assert f"| {answer.order} | `{answer.rule_id}` | {answer.effect} |" in made
    for rule in others:
        assert f"### `{rule.name}`: {rule.title}\n\n{rule.description}\n" in made
    # The page is the tree's, as the drift check compares it.
    assert (ROOT / policy_page.PAGE).read_text(encoding="utf-8") == made


def test_an_annotation_is_every_comment_line_after_its_start_and_is_of_the_next_rule() -> None:
    found = rules(SMALL)
    assert [(rule.name, rule.title, rule.description) for rule in found] == [
        ("verdict", "The answers", "Tried in order."),
        ("ok", "Good", "It holds."),
    ]
    assert answered(SMALL) == [
        policy_page.Answer("first", 1, "A | B.", "deny", "Why the first."),
        policy_page.Answer("second", 2, "Otherwise.", "allow", "Why the second."),
    ]


def test_the_page_shows_the_answers_in_a_table_and_the_other_rules_by_name() -> None:
    made = page(SMALL)
    assert made.startswith("---\ntitle: The policy's rules\ntype: reference\n")
    assert "Do not edit it by hand." in made
    assert (
        "| Order | Rule ID | Effect | Condition | Rationale |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 1 | `first` | deny | A \\| B. | Why the first. |\n"
        "| 2 | `second` | allow | Otherwise. | Why the second. |\n"
    ) in made
    assert "### `ok`: Good\n\nIt holds.\n" in made


@pytest.mark.parametrize(
    ("text", "said"),
    [
        # A rule without an annotation, among them a rule with an annotation's start elsewhere.
        (SMALL + "\nother if input.x\n", "rules without an annotation: other"),
        ("package p\n\n" + VERDICT + "\nok if input.ok\n", "rules without an annotation: ok"),
        (SMALL.replace("# METADATA\n# title: Good", "# title: Good"), "without an annotation: ok"),
        (SMALL + "\n# METADATA\n# title: Lost\n", "an annotation that is of no rule"),
        (SMALL.replace("# title: Good\n", ""), "ok, title: no text"),
        (SMALL.replace("# description: It holds.\n", ""), "ok, description: no text"),
        (SMALL.replace("# description: It holds.", "# description: ' '"), "description: no text"),
        (SMALL.replace("# title: Good", "# title: 3"), "ok, title: no text"),
        (SMALL.replace("# scope: document\nok", "# scope: rule\nok"), "not of the document's"),
        (SMALL.replace("# scope: document\nok", "ok"), "ok: not of the document's scope"),
        (SMALL.replace("# title: Good", "# title: Good\n# authors: [a]"), "not an annotation"),
        (SMALL.replace("# title: Good", "# title: [Good"), "ok: not YAML"),
        (
            SMALL.replace(
                "ok if input.fine",
                "# METADATA\n# title: T\n# description: D\n# scope: document\nok if input.fine",
            ),
            "a second annotation of the rule",
        ),
    ],
)
def test_a_rule_whose_annotation_is_missing_or_not_whole_makes_no_page(
    text: str, said: str
) -> None:
    with pytest.raises(PageError, match=said):
        page(text)


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ("#       order: 2", "#       order: 3", "answer 2: its order is not 2"),
        ("#       order: 2", "#       order: '2'", "answer 2: its order is not 2"),
        ("#       order: 1", "#       order: true", "answer 1: its order is not 1"),
        ("#       effect: allow", "#       effect: permit", "answer 2: no effect"),
        ("#     - rule_id: second", "#     - rule_id: first", "a rule ID listed twice"),
        ("#     - rule_id: second", "#     - rule_id: Second", "answer 2: no rule ID"),
        ("#       condition: Otherwise.\n", "", "answer 2: not the keys"),
        (
            "#       condition: Otherwise.\n#       effect: allow\n",
            "#       effect: allow\n#       condition: Otherwise.\n",
            "answer 2: not the keys rule_id, order, condition, effect, rationale",
        ),
        ("#       rationale: Why the second.", "#       rationale: ''", "rationale: no text"),
        ("#   answers:", "#   lists:", "custom does not list the answers"),
        ("# custom:\n#   answers:", "# custom:\n#   more: 1\n#   answers:", "does not list"),
        ("# custom:\n#   answers:", "# custom:\n#   - answers:", "custom is not a mapping"),
    ],
)
def test_an_answer_that_is_not_whole_or_out_of_its_order_makes_no_page(
    old: str, new: str, said: str
) -> None:
    assert SMALL.count(old) == 1
    with pytest.raises(PageError, match=said):
        page(SMALL.replace(old, new))


def test_a_rego_without_the_decision_s_rule_makes_no_page() -> None:
    with pytest.raises(PageError, match=r"^no rule verdict$"):
        page("package p\n" + OK)


def test_a_rego_that_cannot_be_read_makes_no_page(tmp_path: Path) -> None:
    with pytest.raises(PageError, match=r"^cannot be read \(FileNotFoundError\)$"):
        policy_page.generate(tmp_path)
