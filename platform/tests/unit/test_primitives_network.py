"""The probes that ask over the network: their commands, and what each end of one says."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from potka_incus.fake import FakeIncus
from potka_incus.inside import Ended, Execution, Inside
from potka_primitives import library, network, words
from potka_primitives.base import Requires, Verdict
from potka_primitives.context import Described, Endpoint, Targets
from potka_primitives.errors import TargetFailure, UnknownNode
from potka_primitives.network import CURL, GREP, NC, new_value, parsed
from potka_testing.fake_incus import client
from potka_testing.targets import DESCRIBED, INSTANCES, PROBE_CLIENT, Clock, asking, inside, run
from pydantic import ValidationError

MARK = "zqmarked"
OUT = "%{stderr}%{http_code} %{time_total} %{size_download} %{redirect_url}"


def lab(**given: Any) -> tuple[FakeIncus, Targets]:
    return run(asked_from=("curl", "nc", "grep"), **given)


def commands(fake: FakeIncus) -> list[tuple[str, ...]]:
    """What the probe client was asked to run; the nodes themselves were asked nothing."""
    assert all(inside(fake, alias).executions == [] for alias in INSTANCES)
    return [one.argv for one in asking(fake).executions]


def curl(url: str, address: str, *more: str, time: str = "3.000", limit: int = 5) -> list[str]:
    """The whole command for one request, as it is meant to be."""
    return [
        *("timeout", "--kill-after=2s", f"{limit}s"),
        *("curl", "--disable", "--silent", "--globoff", "--noproxy", "*"),
        *("--proto", "=http,https", "--max-time", time, "--max-filesize", "262144"),
        *("--connect-to", f"::{address}", "--write-out", OUT, *more, "--", url),
    ]


def said(status: int, body: bytes = b"", location: str = "", seconds: str = "0.012345") -> Ended:
    """How curl ends with an answer."""
    return Ended(0, body, f"{status} {seconds} {len(body)} {location}".encode())


def answering(fake: FakeIncus, answer: Callable[[str, tuple[str, ...]], Ended]) -> None:
    """Let ANSWER, given the URL and the command, end every curl command."""

    def ends(_: Inside, asked: Execution) -> Ended | None:
        return answer(asked.argv[-1], asked.argv) if "curl" in asked.argv else None

    asking(fake).answer(ends)


def ask(targets: Targets, name: str, **params: Any) -> Verdict:
    probe = library.probe(name)
    return probe.run(targets, probe.parameters({"node": "web", **params}))


def test_the_five_probes_run_nothing_in_a_node() -> None:
    assert [probe.name for probe in network.PROBES] == [
        "http_get",
        "http_post",
        "http_redirect_chain",
        "http_roundtrip",
        "tcp_connect",
    ]
    assert network.HttpGet.requires == Requires(from_client=(CURL, GREP))
    for probe in (network.HttpPost, network.HttpRedirectChain, network.HttpRoundtrip):
        assert probe.requires == Requires(from_client=(CURL,))
    assert network.TcpConnect.requires == Requires(from_client=(NC,))
    assert {probe.version for probe in network.PROBES} == {1}


# One request


def test_a_request_goes_to_the_node_s_address_under_its_alias() -> None:
    fake, targets = lab()
    answering(fake, lambda *_: said(200, b"hello\n"))
    facts = {"status": 200, "milliseconds": 12, "bytes": 6}
    assert ask(targets, "http_get", endpoint="site", status=200) == Verdict("passed", None, facts)
    more = {"host": "shop.example:8080", "within_ms": 1500}
    assert ask(targets, "http_get", endpoint="items", status=200, **more).outcome == "passed"
    assert ask(targets, "http_get", endpoint="secure", status=200).outcome == "passed"
    probe = library.probe("http_get")
    page = probe.parameters({"node": "db", "endpoint": "page", "status": 200})
    assert probe.run(targets, page).outcome == "passed"
    header = ("--header", "Host: shop.example:8080")
    assert commands(fake) == [
        tuple(curl("http://web:80/", "192.0.2.11:80")),
        tuple(
            curl(
                "http://shop.example:8080/api/items",
                "192.0.2.11:8080",
                *header,
                time="1.500",
                limit=4,
            )
        ),
        tuple(curl("https://web:8443/health", "192.0.2.11:8443", "--insecure")),
        # An address of IPv6 stands in brackets.
        tuple(curl("http://db:80/", "[2001:db8::12]:80")),
    ]


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (7, "no_connection"),
        (28, "no_answer"),
        *((status, "broken") for status in (1, 8, 16, 18, 27, 35, 52, 55, 56, 61, 92, 95, 100)),
    ],
)
def test_no_answer_is_the_target_s_state_and_may_be_what_is_expected(
    status: int, error: str
) -> None:
    fake, targets = lab()
    answering(fake, lambda *_: Ended(status, b"half", b"000 3.000412 4 "))
    facts: dict[str, int | str] = {"error": error, "milliseconds": 3000}
    assert ask(targets, "http_get", endpoint="site", status=200) == Verdict("failed", None, facts)
    for expected in network.ERRORS:
        outcome = "passed" if expected == error else "failed"
        assert ask(targets, "http_get", endpoint="site", error=expected).outcome == outcome
    sent = ask(targets, "http_post", endpoint="items", body="{}", status=200)
    assert sent == Verdict("failed", None, facts)
    chain = ask(targets, "http_redirect_chain", endpoint="site", status=200)
    assert chain == Verdict("failed", None, facts | {"redirects": 0, "stopped_by": "request"})
    trip = ask(targets, "http_roundtrip", send="items", read="items", field="name")
    assert trip == Verdict("failed", None, facts | {"stopped_by": "send"})
    # What was sent is taken, and then no answer comes to the question.
    answering(
        fake,
        lambda _, argv: (
            said(201) if "--data-raw" in argv else Ended(status, b"", b"000 3.000412 0 ")
        ),
    )
    trip = ask(targets, "http_roundtrip", send="items", read="items", field="name")
    assert trip == Verdict("failed", None, facts | {"stopped_by": "read"})


@pytest.mark.parametrize(
    ("ended", "reason"),
    [
        # What curl could not do itself says nothing of the target: every other status.
        *((Ended(status), "command_failed") for status in (2, 3, 5, 6, 22, 23, 43, 60, 125)),
        (Ended(124), "command_failed"),
        (Ended(137), "command_failed"),
        (Ended(126), "tool_missing"),
        (Ended(127), "tool_missing"),
        (Ended(0, b"hello"), "unexpected_output"),
        (Ended(0, b"hello", b"200 0.1 5"), "unexpected_output"),
        (Ended(0, b"hello", b"warning\n200 0.012345 5 "), "unexpected_output"),
        (Ended(28, b"", b"no time"), "unexpected_output"),
    ],
)
def test_any_other_end_of_curl_is_an_error(ended: Ended, reason: str) -> None:
    fake, targets = lab()
    answering(fake, lambda *_: ended)
    for name, params in (
        ("http_get", {"endpoint": "site", "status": 200}),
        ("http_get", {"endpoint": "site", "error": "no_answer"}),
        ("http_post", {"endpoint": "items", "body": "{}", "status": 200}),
        ("http_redirect_chain", {"endpoint": "site", "cycle": True}),
        ("http_roundtrip", {"send": "items", "read": "items", "field": "name"}),
    ):
        assert ask(targets, name, **params) == Verdict("error", reason), name


def test_a_client_program_that_had_to_be_ended_is_an_error() -> None:
    clock = Clock()
    fake, targets = lab(clock=clock)

    def hangs(_: Inside, asked: Execution) -> Ended:
        clock.now += int(asked.argv[2].removesuffix("s"))
        return Ended(124)

    asking(fake).answer(hangs)
    late = Verdict("error", "timed_out")
    assert ask(targets, "http_get", endpoint="site", error="no_answer") == late
    assert ask(targets, "tcp_connect", endpoint="site", open=False) == late
    assert [argv[2] for argv in commands(fake)] == ["5s", "5s"]
    asking(fake).mkdir("/tmp")  # noqa: S108
    asking(fake).answer(
        lambda within, asked: said(200, b"a") if "curl" in asked.argv else hangs(within, asked)
    )
    asked = ask(targets, "http_get", endpoint="site", status=200, body_matches="(a|a)*b")
    assert asked == late and commands(fake)[-1][3] == "grep"


def test_an_answer_too_large_has_its_status_and_no_body() -> None:
    fake, targets = lab()
    answering(fake, lambda *_: Ended(63, b"hello", b"200 0.001053 0 "))
    assert ask(targets, "http_get", endpoint="site", status=200).outcome == "passed"
    assert ask(targets, "http_get", endpoint="site", status=404).outcome == "failed"
    for body in ("body_equals", "body_contains", "body_matches"):
        asked = ask(targets, "http_get", endpoint="site", status=200, **{body: "hello"})
        assert asked.outcome == "failed"
    # Nothing was looked for in a body that is not whole.
    assert all("grep" not in argv for argv in commands(fake))


@pytest.mark.parametrize(
    ("params", "outcome"),
    [
        ({"status": 200, "body_equals": "one\ntwo\n"}, "passed"),
        ({"status": 200, "body_equals": "one\ntwo"}, "failed"),
        ({"status": 200, "body_contains": "e\nt"}, "passed"),
        ({"status": 200, "body_contains": "three"}, "failed"),
        ({"status": 201, "body_contains": "one"}, "failed"),
        ({"error": "no_answer"}, "failed"),
    ],
)
def test_an_answer_is_compared_with_the_status_and_one_body(
    params: dict[str, Any], outcome: str
) -> None:
    fake, targets = lab()
    answering(fake, lambda *_: said(200, b"one\ntwo\n"))
    assert ask(targets, "http_get", endpoint="site", **params).outcome == outcome


def test_a_pattern_is_looked_for_on_the_probe_client() -> None:
    fake, targets = lab()
    answering(fake, lambda *_: said(200, b"\xffone\n"))
    within = asking(fake)
    within.mkdir("/tmp")  # noqa: S108
    grep = ["timeout", "--kill-after=2s", "10s", "grep", "--extended-regexp", "--text", "--quiet"]
    grep += [f"--regexp=-{MARK}+$", "--", "/tmp/answer"]  # noqa: S108
    asked = {"endpoint": "site", "status": 200, "body_matches": f"-{MARK}+$"}
    for status, verdict in (
        (0, Verdict("passed", None, {"status": 200, "milliseconds": 12, "bytes": 5})),
        (1, Verdict("failed", None, {"status": 200, "milliseconds": 12, "bytes": 5})),
        # The pattern is refused, or grep could not read: nothing is known.
        (2, Verdict("error", "command_failed")),
        (127, Verdict("error", "tool_missing")),
    ):
        within.on(grep, status)
        assert ask(targets, "http_get", **asked) == verdict
        assert commands(fake)[-1] == tuple(grep)
    kept = within.nodes["/tmp/answer"]  # noqa: S108
    assert (kept.content, kept.mode) == (b"\xffone\n", 0o600)
    # Another status is another answer: its body is not looked at.
    asked_before = len(commands(fake))
    assert ask(targets, "http_get", **(asked | {"status": 404})).outcome == "failed"
    assert len(commands(fake)) == asked_before + 1


def test_a_post_sends_its_body_as_it_is() -> None:
    fake, targets = lab()
    answering(fake, lambda *_: said(413))
    body = "@/etc/passwd\nzwei: \u00e4"
    more = {"body": body, "content_type": "text/plain", "host": "shop.example"}
    assert ask(targets, "http_post", endpoint="items", status=413, **more).outcome == "passed"
    assert ask(targets, "http_post", endpoint="items", status=201, **more).outcome == "failed"
    header = ("--header", "Host: shop.example", "--header", "Content-Type: text/plain")
    url = "http://shop.example:8080/api/items"
    sent = curl(url, "192.0.2.11:8080", *header, "--data-raw", body)
    assert commands(fake) == [tuple(sent)] * 2


# Redirects


def chain(targets: Targets, **params: Any) -> tuple[str, Any, Any]:
    verdict = ask(targets, "http_redirect_chain", endpoint="site", **params)
    return verdict.outcome, verdict.facts.get("stopped_by"), verdict.facts.get("redirects")


def leading(fake: FakeIncus, **where: str) -> None:
    """Let the server answer each path of WHERE with a redirect, any other with 200."""

    def answer(url: str, _: tuple[str, ...]) -> Ended:
        path = url.split("/", 3)[3]
        return said(301, location=where[path]) if path in where else said(200)

    answering(fake, answer)


def asked_urls(fake: FakeIncus) -> list[tuple[str, str, str]]:
    """Each request's URL, the address it went to and its Host header (empty without one)."""
    found = []
    for argv in commands(fake):
        header = argv[argv.index("--header") + 1] if "--header" in argv else ""
        found.append((argv[-1], argv[argv.index("--connect-to") + 1], header))
    return found


def test_redirects_are_followed_one_by_one_to_the_same_node() -> None:
    fake, targets = lab()
    leading(fake, **{"": "http://web/new", "new": "http://web:8080/last"})
    assert chain(targets, status=200, first="/new") == ("passed", "answer", 2)
    assert asked_urls(fake) == [
        ("http://web:80/", "::192.0.2.11:80", ""),
        ("http://web:80/new", "::192.0.2.11:80", ""),
        # Another port is asked as the URL says, on the same node.
        ("http://web:8080/last", "::192.0.2.11:8080", ""),
    ]
    assert chain(targets, status=404) == ("failed", "answer", 2)
    assert chain(targets, cycle=True) == ("failed", "answer", 2)


@pytest.mark.parametrize("status", [300, 304, 305, 400])
def test_only_five_statuses_are_a_redirect(status: int) -> None:
    fake, targets = lab()
    answering(fake, lambda *_: said(status, location="http://web/new"))
    assert chain(targets, status=status) == ("passed", "answer", 0)
    for other in network.REDIRECTS:
        fake, targets = lab()
        # Without a place to go a redirect's status is an answer like any other.
        answering(fake, lambda *_, other=other: said(other))
        assert chain(targets, status=other) == ("passed", "answer", 0)


@pytest.mark.parametrize(
    ("first", "outcome"),
    [
        ("/new", "passed"),
        ("http://web/new", "passed"),
        ("http://web:80/new", "passed"),
        ("HTTP://WEB/new", "passed"),
        ("/", "failed"),
        ("/new?x=1", "failed"),
        ("https://web/new", "failed"),
        ("http://web:81/new", "failed"),
        ("http://db/new", "failed"),
        ("http://shop.example/new", "failed"),
    ],
)
def test_the_first_redirect_leads_where_it_is_asked_to(first: str, outcome: str) -> None:
    fake, targets = lab()
    leading(fake, **{"": "http://web/new", "new": "http://web/last"})
    assert chain(targets, status=200, first=first) == (outcome, "answer", 2)
    # What is asked of the target is the same whatever is expected of it.
    assert len(commands(fake)) == 3
    fake, targets = lab()
    leading(fake)
    assert chain(targets, status=200, first="/new") == ("failed", "answer", 0)


def test_the_header_s_host_is_the_host_that_is_asked() -> None:
    fake, targets = lab()
    leading(
        fake, **{"": "http://shop.example/new", "new": "http://shop.example/a", "a": "http://WEB/b"}
    )
    asked = {"host": "Shop.example", "status": 200}
    assert chain(targets, first="/new", **asked) == ("passed", "answer", 3)
    assert asked_urls(fake) == [
        # The host just asked is asked again: its header stays.
        ("http://shop.example:80/", "::192.0.2.11:80", "Host: Shop.example"),
        ("http://shop.example:80/new", "::192.0.2.11:80", "Host: Shop.example"),
        ("http://shop.example:80/a", "::192.0.2.11:80", "Host: Shop.example"),
        ("http://web:80/b", "::192.0.2.11:80", ""),
    ]
    assert chain(targets, first="http://shop.example/new", **asked)[0] == "passed"
    assert chain(targets, first="http://web/new", **asked)[0] == "failed"


def test_a_redirect_to_the_alias_is_none_to_the_host_that_was_asked() -> None:
    fake, targets = lab()
    leading(fake, **{"": "http://web/", "new": "http://shop.example/last"})
    asked = {"host": "shop.example"}
    # The alias answers with the same redirect, and only then it is a circle.
    assert chain(targets, cycle=True, **asked) == ("passed", "cycle", 2)
    assert [(url, header) for url, _, header in asked_urls(fake)] == [
        ("http://shop.example:80/", "Host: shop.example"),
        ("http://web:80/", ""),
    ]
    fake, targets = lab()
    leading(fake, **{"": "http://web/new", "new": "http://shop.example/last"})
    # From the alias back to the step's own host.
    for first, outcome in (
        ("http://web/new", "passed"),
        ("/new", "failed"),
        ("http://shop.example/new", "failed"),
    ):
        assert chain(targets, status=200, first=first, **asked) == (outcome, "answer", 2)


@pytest.mark.parametrize(
    ("host", "location", "first", "outcome"),
    [
        # A server names itself by the port of the header, or by the one it is reached at.
        ("shop.example:8080", "http://shop.example:8080/new", "/new", "passed"),
        ("shop.example:8080", "http://shop.example/new", "/new", "passed"),
        ("shop.example:8080", "http://shop.example:81/new", "/new", "failed"),
        ("shop.example:8080", "http://web:8080/new", "/new", "failed"),
        ("shop.example", "http://shop.example:8080/new", "/new", "failed"),
        ("shop.example", "http://shop.example/new?", "/new?", "passed"),
        ("shop.example", "https://shop.example/new", "/new", "failed"),
    ],
)
def test_a_first_path_is_on_the_host_that_was_asked(
    host: str, location: str, first: str, outcome: str
) -> None:
    fake, targets = lab()
    leading(fake, **{"": location})
    assert chain(targets, status=200, host=host, first=first) == (outcome, "answer", 1)


def test_a_redirect_with_too_large_a_body_is_not_followed() -> None:
    fake, targets = lab()
    answering(fake, lambda *_: Ended(63, b"", b"301 0.001053 0 "))
    for wanted in ({"status": 301}, {"status": 200}, {"cycle": True}):
        assert chain(targets, **wanted) == ("failed", "target", 1)


def test_a_redirect_to_another_alias_goes_to_that_node() -> None:
    fake, targets = lab()
    leading(fake, **{"": "http://db/there", "there": "http://web/back"})
    assert chain(targets, status=200, first="http://db/there") == ("passed", "answer", 2)
    assert [address for _, address, _ in asked_urls(fake)] == [
        "::192.0.2.11:80",
        "::[2001:db8::12]:80",
        "::192.0.2.11:80",
    ]


@pytest.mark.parametrize(
    "location",
    [
        "http://example.org/new",
        "http://192.0.2.11/new",
        "http://[2001:db8::12]/new",
        "http://user@web/new",
        "http://user:pw@web/new",
        "http://web@example.org/new",
        "ftp://web/new",
        "file:///etc/passwd",
        "http://web/a b",
        "http://web/\u00e4",
        "http://web:0/new",
        "http://web:99999/new",
        "http://web:x/new",
        "http://web\\@example.org/",
        "http:///new",
        "http://web/" + "a" * 2048,
    ],
)
def test_a_redirect_out_of_the_run_or_in_another_form_sends_nothing(location: str) -> None:
    fake, targets = lab()
    leading(fake, **{"": location})
    assert chain(targets, status=200) == ("failed", "target", 1)
    assert chain(targets, cycle=True) == ("failed", "target", 1)
    assert [url for url, _, _ in asked_urls(fake)] == ["http://web:80/"] * 2


def test_a_cycle_is_a_url_that_was_asked_before() -> None:
    fake, targets = lab()
    leading(fake, **{"": "http://web/a", "a": "http://web:80/b", "b": "http://WEB/a#x"})
    # / then /a, /b and /a again: three redirects.
    assert chain(targets, cycle=True, most=3) == ("passed", "cycle", 3)
    assert len(commands(fake)) == 3
    assert chain(targets, cycle=True, most=2) == ("failed", "most", 2)
    assert chain(targets, cycle=True, most=3, first="/a")[0] == "passed"
    assert chain(targets, cycle=True, most=3, first="/b")[0] == "failed"
    assert chain(targets, status=301) == ("failed", "cycle", 3)
    # The same path on another port, or another query, is another URL.
    fake, targets = lab()
    leading(fake, **{"": "http://web/?a=1", "?a=1": "http://web:8080/?a=2"})
    assert chain(targets, status=200) == ("passed", "answer", 2)


def test_more_redirects_than_allowed_are_a_failure() -> None:
    fake, targets = lab()
    leading(fake, **{"": "http://web/1"} | {f"{n}": f"http://web/{n + 1}" for n in range(1, 20)})
    assert chain(targets, status=200) == ("failed", "most", 5)
    assert len(commands(fake)) == 6
    assert chain(targets, status=200, most=1) == ("failed", "most", 1)


def test_a_url_has_one_form() -> None:
    url = parsed("HTTP://Web:80/a?b=1#c")
    assert url is not None and url.text() == "http://web:80/a?b=1"
    assert parsed("https://web") == network.Url("https", "web", 443, "/")
    assert parsed("http://web/") == parsed("http://web:80")
    assert parsed("") is None and parsed("/new") is None


# The round trip


class Shop:
    """An application that keeps the names it is sent, as a test wants it to."""

    def __init__(self) -> None:
        self.names: list[str] = []
        self.keeps, self.created, self.shown = True, 201, 200

    def __call__(self, _: str, argv: tuple[str, ...]) -> Ended:
        if "--data-raw" in argv:
            body = json.loads(argv[argv.index("--data-raw") + 1])
            assert list(body) == ["name"]
            if self.keeps:
                self.names.append(body["name"])
            return said(self.created)
        return said(self.shown, json.dumps(self.names).encode())


def trip(targets: Targets) -> tuple[str, Any]:
    verdict = ask(targets, "http_roundtrip", send="items", read="site", field="name")
    return verdict.outcome, verdict.facts["stopped_by"]


def test_a_value_is_sent_and_read_again() -> None:
    fake, targets = lab()
    shop = Shop()
    answering(fake, shop)
    assert trip(targets) == ("passed", "nothing")
    (value,) = shop.names
    to = ("--header", "Content-Type: application/json", "--data-raw", f'{{"name":"{value}"}}')
    assert commands(fake) == [
        tuple(curl("http://web:8080/api/items", "192.0.2.11:8080", *to)),
        tuple(curl("http://web:80/", "192.0.2.11:80")),
    ]
    for status, outcome in ((200, "passed"), (299, "passed"), (302, "failed"), (500, "failed")):
        shop.created = status
        assert trip(targets) == (outcome, "nothing" if outcome == "passed" else "send")
    shop.created, shop.shown = 201, 201
    assert trip(targets) == ("failed", "read")
    shop.shown, shop.keeps = 200, False
    assert trip(targets) == ("failed", "value")


def test_an_answer_kept_from_before_or_a_part_of_the_value_does_not_pass() -> None:
    fake, targets = lab()
    shop = Shop()
    answering(fake, shop)
    assert trip(targets)[0] == "passed"
    kept = json.dumps(shop.names).encode()

    def stale(url: str, argv: tuple[str, ...]) -> Ended:
        return shop(url, argv) if "--data-raw" in argv else said(200, kept)

    answering(fake, stale)
    assert trip(targets) == ("failed", "value")

    def longer(url: str, argv: tuple[str, ...]) -> Ended:
        return (
            shop(url, argv)
            if "--data-raw" in argv
            else said(200, f'["x{shop.names[-1]}", "{shop.names[-1]}x"]'.encode())
        )

    answering(fake, longer)
    assert trip(targets) == ("failed", "value")

    def cut(url: str, argv: tuple[str, ...]) -> Ended:
        ended = shop(url, argv)
        return ended if "--data-raw" in argv else Ended(63, ended.stdout, b"200 0.001053 0 ")

    # What is not all there is not looked at, though the value stands in what came.
    answering(fake, cut)
    assert trip(targets) == ("failed", "value")


def test_every_value_is_new_and_looks_like_an_item(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, targets = lab()
    shop = Shop()
    answering(fake, shop)
    monkeypatch.setattr(network, "time_ns", lambda: 5)
    for moment in ("poll 1 1", "poll 13 1", "final 0 1", "poll 1 1"):
        assert trip(targets.at(moment, agent_works=False))[0] == "passed"
    first, *others, again = shop.names
    # The key, the moment and the time make it; the same three give the same.
    assert again == first and len({first, *others}) == 3
    monkeypatch.setattr(network, "time_ns", lambda: 6)
    trip(targets.at("poll 1 1", agent_works=False))
    assert shop.names[-1] != first
    for value in shop.names:
        one, two, number = value.split("-")
        assert one in words.WORDS and two in words.WORDS
        assert len(number) == 5 and number.isdigit()
    assert new_value(bytes(32)) == "acorn-acorn-00000"
    assert len(set(words.WORDS)) == len(words.WORDS) == 256
    assert all(word.isalpha() and word.islower() for word in words.WORDS)


def test_without_the_run_s_key_nothing_is_sent() -> None:
    fake, targets = lab()
    targets._probe_key = None
    asked = ask(targets, "http_roundtrip", send="items", read="site", field="name")
    assert asked == Verdict("error", "not_described") and commands(fake) == []


# A connection


def test_a_connection_is_taken_or_not() -> None:
    fake, targets = lab()
    within = asking(fake)
    argv = ["timeout", "--kill-after=2s", "6s", "nc", "-n", "-z", "-w", "4", "--"]
    argv += ["192.0.2.11", "9000"]
    asked = {"endpoint": "raw", "within_s": 4}
    within.on(argv, 0, b"", b"Connection to 192.0.2.11 9000 port [tcp/*] succeeded!\n")
    taken = {"status": 0}
    assert ask(targets, "tcp_connect", **asked) == Verdict("passed", None, taken)
    assert ask(targets, "tcp_connect", open=False, **asked) == Verdict("failed", None, taken)
    within.on(argv, 1)
    refused = {"status": 1}
    assert ask(targets, "tcp_connect", **asked) == Verdict("failed", None, refused)
    assert ask(targets, "tcp_connect", open=False, **asked) == Verdict("passed", None, refused)
    # A word beside the status 1 says that nc could not even try.
    for ended in ((1, b"", b"nc: bad address\n"), (2, b"", b""), (125, b"", b"")):
        within.on(argv, *ended)
        for wanted in (True, False):
            verdict = ask(targets, "tcp_connect", open=wanted, **asked)
            assert verdict == Verdict("error", "command_failed")
    assert set(commands(fake)) == {tuple(argv)}


# What is not known, and what is no parameter


def test_what_is_not_described_cannot_be_measured() -> None:
    described = {"web": Described(None, {"site": Endpoint("http", 80, "/")})}
    asked: tuple[tuple[str, dict[str, Any]], ...] = (
        ("http_get", {"endpoint": "gone", "status": 200}),
        ("http_get", {"endpoint": "raw", "status": 200}),
        ("tcp_connect", {"endpoint": "gone"}),
    )
    fake, targets = lab()
    for name, params in asked:
        assert ask(targets, name, **params) == Verdict("error", "not_described"), name
    fake, targets = lab(described=described)
    for name, params in (
        ("http_get", {"endpoint": "site", "status": 200}),
        ("tcp_connect", {"endpoint": "site"}),
    ):
        assert ask(targets, name, **params) == Verdict("error", "not_described"), name
    assert commands(fake) == []
    # A run without a probe client asks nothing over the network.
    _, targets = run()
    with pytest.raises(UnknownNode):
        targets.probe_client()


@pytest.mark.parametrize(
    "address", ["", "web", "192.0.2", "192.0.2.011", "2001:DB8::12", "fe80::1%eth0"]
)
def test_an_address_is_an_ip_address_in_its_usual_form(address: str) -> None:
    with pytest.raises(ValueError, match="an address is an IP address in its usual form"):
        Described(address)


def test_a_failure_of_incus_on_the_probe_client_is_no_verdict() -> None:
    fake, targets = lab()
    path = f"/1.0/instances/{PROBE_CLIENT}/exec"
    for name, params in (
        ("http_get", {"endpoint": "site", "status": 200}),
        ("tcp_connect", {"endpoint": "site"}),
    ):
        with fake.refusing("POST", path, 500, MARK), pytest.raises(TargetFailure) as failed:
            ask(targets, name, **params)
        assert (str(failed.value), failed.value.alias) == ("incus_error", "probe-client")
        assert MARK not in f"{failed.value!r} {vars(failed.value)}"


GET: dict[str, Any] = {"endpoint": "site", "status": 200}
POST: dict[str, Any] = {"endpoint": "items", "body": "{}", "status": 201}
CHAIN: dict[str, Any] = {"endpoint": "site", "status": 200}
TRIP: dict[str, Any] = {"send": "items", "read": "items", "field": "name"}


@pytest.mark.parametrize(
    ("name", "fitting", "wrong"),
    [
        *(
            ("http_get", GET, wrong)
            for wrong in (
                {"status": None},
                {"error": "broken"},
                {"status": None, "error": "broken", "body_contains": "x"},
                {"status": 99},
                {"status": 600},
                {"status": "200"},
                {"status": None, "error": "refused"},
                {"body_contains": "a", "body_equals": "a"},
                {"body_contains": "a", "body_matches": "a"},
                {"body_contains": ""},
                {"body_contains": "a\r\nb"},
                {"body_contains": "\u0000"},
                {"body_contains": "x" * 4097},
                {"body_matches": "a\nb"},
                {"body_matches": "x" * 257},
                {"within_ms": 99},
                {"within_ms": 30_001},
                {"host": ""},
                {"host": "a b"},
                {"host": "a\r\nX: y"},
                {"host": "-a"},
                {"host": "a:b"},
                {"host": "a/b"},
                {"host": "a" * 254},
                {"endpoint": ""},
                {"url": "http://web/"},
            )
        ),
        *(
            ("http_post", POST, wrong)
            for wrong in (
                {"body": ""},
                {"body": "a\u0000b"},
                {"body": "x" * 65_537},
                {"body": "\u00e4" * 32_769},
                {"content_type": "json"},
                {"content_type": "text/plain; charset=utf-8"},
                {"content_type": "a/b\r\nX: y"},
                {"status": None},
            )
        ),
        *(
            ("http_redirect_chain", CHAIN, wrong)
            for wrong in (
                {"cycle": True},
                {"status": None},
                {"status": None, "cycle": False},
                {"most": 0},
                {"most": 11},
                {"first": "new"},
                {"first": "//example.org/new"},
                {"first": "/a b"},
                {"first": "/a#b"},
                {"first": "http://web/a#b"},
                {"first": "http://user@web/"},
                {"first": "ftp://web/"},
                {"first": "/" + "a" * 2048},
                {"first": "/a/../b"},
                {"first": "http://web/./b"},
            )
        ),
        *(
            ("http_roundtrip", TRIP, wrong)
            for wrong in ({"field": "a b"}, {"field": 'a"'}, {"field": ""}, {"field": "a" * 33})
        ),
        *(
            ("tcp_connect", {"endpoint": "raw"}, wrong)
            for wrong in ({"within_s": 0}, {"within_s": 31}, {"within_s": 1.5}, {"open": 1})
        ),
    ],
)
def test_a_parameter_of_another_form_is_refused(
    name: str, fitting: dict[str, Any], wrong: dict[str, Any]
) -> None:
    probe = library.probe(name)
    probe.parameters({"node": "web", **fitting})
    given = {key: value for key, value in {**fitting, **wrong}.items() if value is not None}
    with pytest.raises(ValidationError):
        probe.parameters({"node": "web", **given})


def test_the_largest_values_fit() -> None:
    post = library.probe("http_post")
    for body in ("x" * 65_536, "\u00e4" * 32_768):
        assert post.parameters({"node": "web", **POST, "body": body}).body == body
    get = library.probe("http_get")
    params: dict[str, Any] = {
        "within_ms": 30_000,
        "host": "a" * 253,
        "body_equals": "\u00e4\n" * 2048,
    }
    assert get.parameters({"node": "web", **GET, **params}).within_ms == 30_000


def test_what_a_probe_says_of_itself_is_one_sentence_without_what_it_sends() -> None:
    for name, params in (
        ("http_get", GET | {"body_contains": MARK}),
        *(("http_get", {"endpoint": "site", "error": error}) for error in network.ERRORS),
        ("http_post", POST | {"body": MARK}),
        ("http_redirect_chain", CHAIN | {"first": f"/{MARK}"}),
        ("http_redirect_chain", {"endpoint": "site", "cycle": True}),
        ("http_roundtrip", TRIP),
        ("tcp_connect", {"endpoint": "raw"}),
        ("tcp_connect", {"endpoint": "raw", "open": False}),
    ):
        probe = library.probe(name)
        sentence = probe.describe(probe.parameters({"node": "web", **params}))
        assert sentence.startswith("Passes while ")
        assert sentence.endswith(".") and sentence.count(". ") == 0 and " web " in sentence
        assert MARK not in sentence


def test_a_run_s_nodes_know_what_is_described_of_them() -> None:
    fake, targets = lab()
    web = targets.node("web")
    assert (web.address, web.endpoint("raw")) == ("192.0.2.11", Endpoint("tcp", 9000))
    # The probe client is no node of the run, so no redirect leads to it by name.
    assert targets.aliases() == ("web", "db")
    with pytest.raises(UnknownNode):
        Targets(client(fake), {"web": INSTANCES["web"]}, described={"db": DESCRIBED["db"]})
