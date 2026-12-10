"""The page of the policy's rules (``platform/docs/policy.md``), from the rules' annotations.

Every rule of the decision's Rego (``platform/policy/potka/action.rego``)
has a METADATA annotation, of the document's scope, with a ``title`` and a
``description``. The decision's rule, ``verdict``, is one chain of answers
joined with ``else``, and OPA reads no annotation before an ``else``: its
annotation lists every answer in its ``custom`` instead, each with its rule
ID, its order, its condition, its effect and its rationale. The page shows
the answers in their order, then the other rules, which the answers read.

The annotations are read here as OPA reads them: a comment line that is
``# METADATA`` begins one, every comment line after it is its YAML, and the
first line that is no comment is the rule it is of. A test holds this
reading to OPA's own (``opa inspect``), and another holds the list of
answers to the chain's order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import yaml

REGO: Final = Path("platform") / "policy" / "potka" / "action.rego"
PAGE: Final = Path("platform") / "docs" / "policy.md"
DECISION: Final = "verdict"
"""The rule whose answers are chained with ``else``: the decision's."""
EFFECTS: Final = ("allow", "deny", "require_approval")
ANSWER_KEYS: Final = ("rule_id", "order", "condition", "effect", "rationale")
KEYS: Final = frozenset({"title", "description", "scope", "custom"})
START: Final = "# METADATA"
# A rule's head at the start of a line: its name, after ``default`` for a default.
HEAD: Final = re.compile(r"^(?:default\s+)?(?P<name>[a-z_][a-z0-9_]*)\b")
RULE_ID: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
NOT_RULES: Final = frozenset({"package", "import"})


class PageError(ValueError):
    """The annotations cannot make the page; the message says where."""


@dataclass(frozen=True)
class Answer:
    """One answer of the decision, as its rule's annotation lists it."""

    rule_id: str
    order: int
    condition: str
    effect: str
    rationale: str


@dataclass(frozen=True)
class Rule:
    """A rule of the Rego, with its annotation.

    Attributes:
        name: The rule's name.
        title: Its annotation's title.
        description: Its annotation's description.
        custom: Its annotation's ``custom``, empty without one.
    """

    name: str
    title: str
    description: str
    custom: dict[str, Any]


def _blocks(text: str) -> list[tuple[int, str, str]]:
    """Every annotation of TEXT: the line it begins on, its YAML, and the rule it is of."""
    lines = text.splitlines()
    found: list[tuple[int, str, str]] = []
    number = 0
    while number < len(lines):
        if lines[number].strip() != START:
            number += 1
            continue
        begins = number + 1
        body: list[str] = []
        number += 1
        while number < len(lines) and lines[number].lstrip().startswith("#"):
            comment = lines[number].lstrip()[1:]
            body.append(comment[1:] if comment.startswith(" ") else comment)
            number += 1
        head = HEAD.match(lines[number]) if number < len(lines) else None
        if head is None:
            raise PageError(f"line {begins}: an annotation that is of no rule")
        found.append((begins, "\n".join(body), head["name"]))
    return found


def names(text: str) -> list[str]:
    """The names of the rules TEXT defines, each once, in the order of their first definition."""
    seen: list[str] = []
    for line in text.splitlines():
        head = HEAD.match(line)
        if head is not None and head["name"] not in NOT_RULES and head["name"] not in seen:
            seen.append(head["name"])
    return seen


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PageError(f"{where}: no text")
    return " ".join(value.split())


def rules(text: str) -> list[Rule]:
    """The rules of the Rego TEXT with their annotations, in the order of the text.

    Raises:
        PageError: A rule has no annotation or more than one, an
            annotation is of no rule, is not of the document's scope, or
            lacks its title or its description, or has a key OPA's
            annotations have not here.
    """
    annotated: dict[str, Rule] = {}
    for begins, body, name in _blocks(text):
        where = f"line {begins}, {name}"
        try:
            said = yaml.safe_load(body)
        except yaml.YAMLError as exc:
            raise PageError(f"{where}: not YAML ({type(exc).__name__})") from None
        if not isinstance(said, dict) or not set(said) <= KEYS:
            raise PageError(f"{where}: not an annotation of a title, a description and custom")
        if said.get("scope") != "document":
            raise PageError(f"{where}: not of the document's scope")
        if name in annotated:
            raise PageError(f"{where}: a second annotation of the rule")
        custom = said.get("custom", {})
        if not isinstance(custom, dict):
            raise PageError(f"{where}: custom is not a mapping")
        annotated[name] = Rule(
            name,
            _text(said.get("title"), f"{where}, title"),
            _text(said.get("description"), f"{where}, description"),
            custom,
        )
    defined = names(text)
    missing = [name for name in defined if name not in annotated]
    if missing:
        raise PageError(f"rules without an annotation: {', '.join(missing)}")
    return [annotated[name] for name in defined]


def answers(rule: Rule) -> list[Answer]:
    """The answers RULE's annotation lists, in their order.

    Raises:
        PageError: It lists none, or one without exactly the five keys,
            one of whose values is not of its kind, or the orders are not
            1, 2, 3 and so on, or a rule ID is listed twice.
    """
    listed = rule.custom.get("answers")
    if set(rule.custom) != {"answers"} or not isinstance(listed, list) or not listed:
        raise PageError(f"{rule.name}: custom does not list the answers")
    made: list[Answer] = []
    for place, item in enumerate(listed, start=1):
        where = f"{rule.name}, answer {place}"
        if not isinstance(item, dict) or tuple(item) != ANSWER_KEYS:
            raise PageError(f"{where}: not the keys {', '.join(ANSWER_KEYS)}, in that order")
        rule_id, order, effect = item["rule_id"], item["order"], item["effect"]
        if not isinstance(rule_id, str) or RULE_ID.fullmatch(rule_id) is None:
            raise PageError(f"{where}: no rule ID")
        if type(order) is not int or order != place:
            raise PageError(f"{where}: its order is not {place}")
        if effect not in EFFECTS:
            raise PageError(f"{where}: no effect")
        made.append(
            Answer(
                rule_id,
                order,
                _text(item["condition"], f"{where}, condition"),
                effect,
                _text(item["rationale"], f"{where}, rationale"),
            )
        )
    ids = [answer.rule_id for answer in made]
    if len(set(ids)) != len(ids):
        raise PageError(f"{rule.name}: a rule ID listed twice")
    return made


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def page(text: str) -> str:
    """The page of the rules of the Rego TEXT.

    Raises:
        PageError: As `rules` and `answers`, or the decision's rule is
            not there.
    """
    found = rules(text)
    decision = next((rule for rule in found if rule.name == DECISION), None)
    if decision is None:
        raise PageError(f"no rule {DECISION}")
    listed = answers(decision)
    others = [rule for rule in found if rule is not decision]
    lines = [
        "---",
        "title: The policy's rules",
        "type: reference",
        "audience: [researcher, developer, reader]",
        'applies_to: {platform: ">=0.0"}',
        "last_verified: {date: null, rc: null, by: null}",
        "---",
        "",
        "<!-- Written by `make policy-page` from the rules' annotations in"
        " policy/potka/action.rego. Do not edit it by hand. -->",
        "",
        "# The policy's rules",
        "",
        "The executor asks the policy about every call before anything of it is carried out."
        " The answer is an effect (allow, deny or require_approval), the ID of the rule that"
        " gave it, a reason, and the hash of the bundle the policy engine served.",
        "",
        f"## {decision.title}",
        "",
        decision.description,
        "",
        "| Order | Rule ID | Effect | Condition | Rationale |",
        "| --- | --- | --- | --- | --- |",
        *(
            f"| {a.order} | `{a.rule_id}` | {a.effect} | {_cell(a.condition)}"
            f" | {_cell(a.rationale)} |"
            for a in listed
        ),
        "",
        "## The other rules",
        "",
        "The parts of the policy that the answers above are written with, and the decision"
        " that carries the answer to the executor with the bundle's hash; none of them"
        " decides a call by itself.",
        "",
    ]
    for rule in others:
        lines += [f"### `{rule.name}`: {rule.title}", "", rule.description, ""]
    return "\n".join(lines)


def generate(root: Path) -> str:
    """The page of the policy's rules of the working tree ROOT.

    Raises:
        PageError: As `page`, or the Rego cannot be read.
    """
    try:
        text = (root / REGO).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PageError(f"cannot be read ({type(exc).__name__})") from None
    return page(text)
