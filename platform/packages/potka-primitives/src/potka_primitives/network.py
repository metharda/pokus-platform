"""The probes that ask over the network, from the run's probe client.

What a user of the system would see is asked from beside it: ``curl`` and
``nc`` run on the probe client and connect to the address the caller gave
for the node, so that nothing in a target decides where a request goes. A
URL holds the node's alias, or the host a step names, never its address or its
instance's name.

``curl`` reads no configuration file, takes no proxy, follows no redirect
by itself, keeps no more of an answer than a bound, and gives up when the
time the step allows has passed. How a request ended is read from curl's
exit status: an answer came, or none did for a reason that is the
target's (nothing listens, no answer in time, a connection that broke).
Any other end is an error of the probe. An ``https`` endpoint's
certificate is not checked.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace
from time import time_ns
from typing import Annotated, Final, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, model_validator

from potka_primitives.base import (
    Asked,
    Facts,
    Params,
    Probe,
    Program,
    Requires,
    Verdict,
)
from potka_primitives.context import KILL_AFTER, Node, Targets
from potka_primitives.errors import Refusal
from potka_primitives.words import WORDS

CURL: Final = Program("curl", "curl")
NC: Final = Program("nc", "netcat-openbsd")
GREP: Final = Program("grep", "grep")
# The most bytes of an answer's body that are read.
MOST_BODY: Final = 256 * 1024
# What curl writes to its error stream once it is done: the answer's status (000 without
# one), the seconds, the body's bytes, and where a redirect leads.
WRITTEN: Final = "%{stderr}%{http_code} %{time_total} %{size_download} %{redirect_url}"
_SAID: Final = re.compile(rb"([0-9]{3}) ([0-9]{1,6})\.([0-9]{3,9}) ([0-9]{1,12}) (.*)", re.DOTALL)
# What curl's exit statuses say of the target: nothing let a connection be made, no
# answer came in time, or what came broke off or was no answer that HTTP allows. 27 is
# also curl's own want of memory; a header line that is too long is the likelier cause.
NO_CONNECTION: Final = 7
NO_ANSWER: Final = 28
BROKEN: Final = (1, 8, 16, 18, 27, 35, 52, 55, 56, 61, 92, 95, 100)
# The answer's body is larger than was allowed.
TOO_LARGE: Final = 63
ERRORS: Final = ("no_connection", "no_answer", "broken")
REDIRECTS: Final = (301, 302, 303, 307, 308)
MOST_URL: Final = 2048
# The seconds beyond the time a step allows after which its program is ended.
SLACK: Final = 2
GREP_LIMIT: Final = 10
# Where the probe client keeps the body a pattern is looked for in.
BODY_FILE: Final = "/tmp/answer"  # noqa: S108 (on the probe client, which only the probes use)
_HOST_NAME: Final = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_URL: Final = re.compile(r"[Hh][Tt][Tt][Pp][Ss]?://[!-~]+")
_PORTS: Final = {"http": 80, "https": 443}


def _printable(text: str) -> str:
    """Printable characters and lines' ends."""
    if not all(sign == "\n" or sign.isprintable() for sign in text):
        raise ValueError("a text is of printable characters and lines' ends")
    return text


def _one_line(text: str) -> str:
    """Printable characters on one line."""
    if not text.isprintable():
        raise ValueError("a pattern is of printable characters on one line")
    return text


def _body(text: str) -> str:
    """At most 65,536 bytes of UTF-8, none of them zero."""
    if "\0" in text or len(text.encode()) > 65_536:
        raise ValueError("a body is at most 65536 bytes of UTF-8, none of them zero")
    return text


EndpointName = Annotated[str, Field(min_length=1, max_length=63)]
"""The name of an endpoint of the step's node."""
Host = Annotated[
    str, Field(max_length=253, pattern=r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?(:[0-9]{1,5})?$")
]
"""A host's name, with a port or without."""
Status = Annotated[int, Field(ge=100, le=599)]
"""A status of HTTP's."""
Within = Annotated[int, Field(ge=100, le=30_000)]
"""Milliseconds in which an answer must have come whole."""
BodyText = Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(_printable)]
"""A text that an answer's body is compared with."""


@dataclass(frozen=True)
class Url:
    """A URL that a request may be sent to: without user information and fragment."""

    scheme: str
    host: str
    port: int
    path: str

    def text(self) -> str:
        """The URL as curl is given it."""
        return f"{self.scheme}://{self.host}:{self.port}{self.path}"


def parsed(text: str) -> Url | None:
    """The URL that TEXT is, in one form for each URL; None for one no request is sent to.

    An http or https URL of at most 2,048 printable characters without a
    blank, whose host is a name (an address of IPv6 is none) and which
    holds no user information.
    """
    if len(text) > MOST_URL or _URL.fullmatch(text) is None:
        return None
    try:
        split = urlsplit(text)
        port = split.port
    except ValueError:
        return None
    host = split.hostname or ""
    if "@" in split.netloc or port == 0 or re.fullmatch(_HOST_NAME, host) is None:
        return None
    path = (split.path or "/") + (f"?{split.query}" if split.query else "")
    return Url(split.scheme, host.lower(), port or _PORTS[split.scheme], path)


@dataclass(frozen=True)
class Answer:
    """What came of one request.

    Attributes:
        error: Why no whole answer came (a word of `ERRORS`), or None.
        status: The answer's status; 0 without an answer.
        body: Its body.
        whole: Whether the body is all there; it is not when it is larger
            than is read.
        location: The URL a redirect leads to; empty without one.
        milliseconds: The time from the request to its end.
    """

    error: str | None
    status: int
    body: bytes
    whole: bool
    location: str
    milliseconds: int

    def facts(self) -> dict[str, int | str]:
        """The answer in numbers, or the word of the error with the time."""
        if self.error is not None:
            return {"error": self.error, "milliseconds": self.milliseconds}
        return {"status": self.status, "milliseconds": self.milliseconds, "bytes": len(self.body)}


def _limit(within_ms: int) -> int:
    """The seconds after which a request's command is ended."""
    return math.ceil(within_ms / 1000) + SLACK


def request(url: Url, address: str, within_ms: int, *more: str) -> list[str]:
    """The curl command for one request to URL at ADDRESS, whatever the URL's host is."""
    place = f"[{address}]" if ":" in address else address
    return [
        "curl",
        "--disable",
        "--silent",
        "--globoff",
        "--noproxy",
        "*",
        "--proto",
        "=http,https",
        "--max-time",
        f"{within_ms / 1000:.3f}",
        "--max-filesize",
        str(MOST_BODY),
        "--connect-to",
        f"::{place}:{url.port}",
        "--write-out",
        WRITTEN,
        *(["--insecure"] if url.scheme == "https" else []),
        *more,
        "--",
        url.text(),
    ]


def ask(
    targets: Targets,
    node: Node,
    url: Url,
    within_ms: int,
    *,
    host: str | None = None,
    post: tuple[str, str] | None = None,
) -> Answer:
    """Send one request to NODE from the probe client and wait for its answer.

    Args:
        targets: The run's nodes.
        node: The node that is connected to.
        url: What is asked for.
        within_ms: The milliseconds the whole answer may take.
        host: The Host header; the URL's own host without it.
        post: A body to send and its content type; a GET without it.

    Raises:
        Refusal: curl did not end in a way that says anything of the
            target; ``not_described``: the node has no address.
    """
    more = [] if host is None else ["--header", f"Host: {host}"]
    if post is not None:
        body, content_type = post
        more += ["--header", f"Content-Type: {content_type}", "--data-raw", body]
    ran = targets.probe_client().run(
        request(url, node.address, within_ms, *more), limit=_limit(within_ms)
    )
    said = _SAID.fullmatch(ran.stderr)
    known = (0, NO_CONNECTION, NO_ANSWER, TOO_LARGE, *BROKEN)
    if ran.exit_code not in known:
        raise Refusal("command_failed", program="curl", status=ran.exit_code)
    if said is None:
        raise Refusal("unexpected_output", program="curl", status=ran.exit_code)
    took = int(said[2]) * 1000 + int(said[3][:3])
    if ran.exit_code not in (0, TOO_LARGE):
        error = {NO_CONNECTION: "no_connection", NO_ANSWER: "no_answer"}.get(ran.exit_code)
        return Answer(error or "broken", 0, b"", False, "", took)
    # A header's bytes may be any; what is no printable text is no URL that is followed.
    location = said[5].decode("latin-1")
    return Answer(None, int(said[1]), ran.stdout, ran.exit_code == 0, location, took)


def _url(node: Node, name: str, host: str | None) -> Url:
    """The URL of the node's HTTP endpoint of that name.

    Its host is the Host header's, so that a server's redirect to the node's
    alias is told from one to the host it was asked for; the alias without
    a header.

    Raises:
        Refusal: ``not_described``: the node has none, or it is no HTTP one.
    """
    found = node.endpoint(name)
    if found.scheme == "tcp" or found.path is None:
        raise Refusal("not_described")
    named = node.alias if host is None else host.partition(":")[0].lower()
    return Url(found.scheme, named, found.port, found.path)


class HttpParams(Params):
    """What every HTTP probe is given."""

    host: Host | None = None
    """The Host header; the node's alias when it is not given."""
    within_ms: Within = 3_000
    """The milliseconds in which the whole answer must have come; a later one is none."""


class GetParams(HttpParams):
    """An HTTP endpoint and the answer it is asked to give."""

    endpoint: EndpointName
    """The http or https endpoint of the node."""
    status: Status | None = None
    """The status the answer must have."""
    error: Literal["no_connection", "no_answer", "broken"] | None = None
    """The way in which no answer must come: no connection is made, none comes in time, or
    the connection breaks off."""
    body_equals: BodyText | None = None
    """The answer's whole body, its last line's end included."""
    body_contains: BodyText | None = None
    """A text the answer's body must hold."""
    body_matches: (
        Annotated[str, Field(min_length=1, max_length=256), AfterValidator(_one_line)] | None
    ) = None
    """An extended regular expression that a line of the answer's body must match, as GNU
    ``grep`` reads it."""

    @model_validator(mode="after")
    def _one_expectation(self) -> GetParams:
        """One of ``status`` and ``error`` is given, and with ``status`` at most one of the bodies.

        The bodies are ``body_equals``, ``body_contains`` and ``body_matches``.
        """
        bodies = (self.body_equals, self.body_contains, self.body_matches)
        given = sum(one is not None for one in bodies)
        if (self.status is None) == (self.error is None):
            raise ValueError("one of status and error is given")
        if given > 1 or (given and self.status is None):
            raise ValueError("at most one of the three bodies is given, and only with a status")
        return self


class HttpGet(Probe[GetParams]):
    """``http_get``: whether an HTTP endpoint of the node answers as it should.

    The request is sent from the probe client, to the node's own address.
    A redirect is an answer like any other and is not followed. An answer
    of which more than 256 KiB would have to be read does not have the
    body that is asked for. The certificate of an https endpoint is not
    checked.
    """

    name = "http_get"
    version = 1
    Params = GetParams
    requires = Requires(from_client=(CURL, GREP))
    reports = frozenset({"status", "error", "bytes", "milliseconds"})
    words = frozenset(ERRORS)
    expects = frozenset({"status", "error", "body_equals", "body_contains", "body_matches"})
    commands = 0

    def describe(self, params: GetParams) -> str:
        """One sentence that says what the probe asks with these parameters."""
        way = {
            "no_connection": "takes no connection",
            "no_answer": "gives no answer in time",
            "broken": "breaks the connection off",
        }
        does = (
            f"answers with the status {params.status}"
            if params.error is None
            else way[params.error]
        )
        with_body = any((params.body_equals, params.body_contains, params.body_matches))
        return (
            f"Passes while the endpoint {params.endpoint} of the node {params.node} {does}"
            f"{' and the body it should have' if with_body else ''}."
        )

    def endpoints(self, params: GetParams) -> tuple[Asked, ...]:
        """The one endpoint, spoken to by HTTP."""
        return (Asked(params.endpoint, http=True),)

    def longest(self, params: GetParams) -> int:
        """The request, and the search for a pattern in what it brought."""
        search = 0 if params.body_matches is None else GREP_LIMIT + KILL_AFTER
        return _limit(params.within_ms) + KILL_AFTER + search

    def _measure(self, targets: Targets, params: GetParams) -> Verdict:
        node = targets.node(params.node)
        url = _url(node, params.endpoint, params.host)
        answer = ask(targets, node, url, params.within_ms, host=params.host)
        if answer.error is not None:
            as_asked = params.error == answer.error
        else:
            as_asked = params.status == answer.status and _has_body(targets, params, answer)
        return Verdict("passed" if as_asked else "failed", None, answer.facts())


def _has_body(targets: Targets, params: GetParams, answer: Answer) -> bool:
    """Whether the answer has the body the step asks for; true when it asks for none.

    The pattern is ``grep``'s to match, on the probe client and with a
    limit: matched here, a pattern could keep the caller busy for good.
    """
    if params.body_equals is not None:
        return answer.whole and answer.body == params.body_equals.encode()
    if params.body_contains is not None:
        return answer.whole and params.body_contains.encode() in answer.body
    if params.body_matches is None:
        return True
    if not answer.whole:
        return False
    client = targets.probe_client()
    client.write(BODY_FILE, answer.body, mode=0o600)
    pattern = f"--regexp={params.body_matches}"
    looked = client.run(
        ["grep", "--extended-regexp", "--text", "--quiet", pattern, "--", BODY_FILE],
        limit=GREP_LIMIT,
    )
    return looked.expect(0, 1).exit_code == 0


class PostParams(HttpParams):
    """An HTTP endpoint that keeps nothing, what is sent to it, and the status it must give."""

    endpoint: EndpointName
    """The http or https endpoint of the node; its description says that it keeps nothing."""
    body: Annotated[str, Field(min_length=1, max_length=65_536), AfterValidator(_body)]
    """What is sent."""
    content_type: Annotated[
        str, Field(pattern=r"^[a-z0-9][a-z0-9.+-]{0,62}/[a-z0-9][a-z0-9.+-]{0,62}$")
    ] = "application/json"
    """The type of what is sent."""
    status: Status
    """The status the answer must have."""


class HttpPost(Probe[PostParams]):
    """``http_post``: whether an HTTP endpoint of the node takes what is sent to it.

    The request is sent from the probe client, to the node's own address.
    The endpoint is one whose description says that it keeps nothing, so
    that the probe leaves nothing in the application. The certificate of
    an https endpoint is not checked.
    """

    name = "http_post"
    version = 1
    Params = PostParams
    requires = Requires(from_client=(CURL,))
    reports = frozenset({"status", "error", "bytes", "milliseconds"})
    words = frozenset(ERRORS)
    expects = frozenset({"status"})
    commands = 0

    def describe(self, params: PostParams) -> str:
        """One sentence that says what the probe asks with these parameters."""
        return (
            f"Passes while the endpoint {params.endpoint} of the node {params.node} answers a"
            f" POST of {len(params.body.encode())} bytes with the status {params.status}."
        )

    def endpoints(self, params: PostParams) -> tuple[Asked, ...]:
        """The one endpoint, spoken to by HTTP, which keeps nothing."""
        return (Asked(params.endpoint, http=True, keeps_nothing=True),)

    def longest(self, params: PostParams) -> int:
        """The request."""
        return _limit(params.within_ms) + KILL_AFTER

    def _measure(self, targets: Targets, params: PostParams) -> Verdict:
        node = targets.node(params.node)
        url = _url(node, params.endpoint, params.host)
        sent = (params.body, params.content_type)
        answer = ask(targets, node, url, params.within_ms, host=params.host, post=sent)
        as_asked = answer.status == params.status
        return Verdict("passed" if as_asked else "failed", None, answer.facts())


def _target(text: str) -> str:
    """A path on the same host, or a whole http or https URL.

    A path begins with one slash; either is of printable characters without a blank,
    without a fragment and without ``.`` and ``..`` as a segment.
    """
    is_path = re.fullmatch(r"/(?!/)[!-~]*", text) is not None
    url = parsed(f"http://host{text}" if is_path else text)
    if "#" in text or url is None:
        raise ValueError("a redirect's target is a path that begins with one slash, or a whole URL")
    if {".", ".."} & set(url.path.partition("?")[0].split("/")):
        raise ValueError("a redirect's target has no . and no .. as a segment")
    return text


class RedirectParams(HttpParams):
    """An HTTP endpoint, where it redirects to, and how the redirects must end."""

    endpoint: EndpointName
    """The http or https endpoint of the node that is asked first."""
    most: Annotated[int, Field(ge=1, le=10)] = 5
    """The most redirects that are followed."""
    first: Annotated[str, Field(max_length=MOST_URL), AfterValidator(_target)] | None = None
    """Where the first redirect must lead."""
    status: Status | None = None
    """The status of the answer that ends the redirects."""
    cycle: Literal[True] | None = None
    """That the redirects must lead back to a URL that was asked before."""

    @model_validator(mode="after")
    def _one_end(self) -> RedirectParams:
        """One of ``status`` and ``cycle`` is given."""
        if (self.status is None) == (self.cycle is None):
            raise ValueError("one of status and cycle is given")
        return self


@dataclass(frozen=True)
class _Hop:
    """One request of a chain of redirects.

    Attributes:
        alias: The node that is connected to.
        url: What is asked for.
        header: The Host header, where it is not made from the URL.
    """

    alias: str
    url: Url
    header: str | None


class HttpRedirectChain(Probe[RedirectParams]):
    """``http_redirect_chain``: whether an HTTP endpoint's redirects lead where they should.

    Each redirect is followed by a request of its own from the probe
    client. It is followed to the host just asked, to the step's ``host``
    and to a node's alias, always at the address of a node of the run: at
    the alias's node, else at the node just asked. A redirect to any other
    host, or by a URL that is not http or https, holds user information or
    is not of at most 2,048 printable characters, is not followed, nor is
    one whose body is larger than 256 KiB, and the probe fails.

    An endpoint that does not redirect has ended its redirects with its
    own answer. The redirects are followed to their end also when the
    first leads elsewhere than it should, so that what is asked of the
    target does not tell what is expected of it. ``within_ms`` holds for
    each request. The certificate of an https endpoint is not checked.
    """

    name = "http_redirect_chain"
    version = 1
    Params = RedirectParams
    requires = Requires(from_client=(CURL,))
    reports = frozenset({"redirects", "stopped_by", "status", "error", "bytes", "milliseconds"})
    words = frozenset({*ERRORS, "answer", "cycle", "most", "request", "target"})
    expects = frozenset({"first", "status", "cycle"})
    commands = 0

    def describe(self, params: RedirectParams) -> str:
        """One sentence that says what the probe asks with these parameters."""
        end = "lead in a circle" if params.cycle else f"end with the status {params.status}"
        first = " and first lead where they should" if params.first else ""
        return (
            f"Passes while the redirects of the endpoint {params.endpoint} of the node"
            f" {params.node} {end} within {params.most}{first}."
        )

    def endpoints(self, params: RedirectParams) -> tuple[Asked, ...]:
        """The endpoint asked first, spoken to by HTTP."""
        return (Asked(params.endpoint, http=True),)

    def longest(self, params: RedirectParams) -> int:
        """The first request, and one for each redirect."""
        return (params.most + 1) * (_limit(params.within_ms) + KILL_AFTER)

    @staticmethod
    def _next(targets: Targets, start: _Hop, hop: _Hop, location: str) -> _Hop | None:
        """The request that follows a redirect to LOCATION, or None when none is sent."""
        url = parsed(location)
        if url is None:
            return None
        if url.host == hop.url.host:
            return replace(hop, url=url)
        if url.host in targets.aliases():
            return _Hop(url.host, url, None)
        return _Hop(hop.alias, url, None) if url.host == start.url.host else None

    @staticmethod
    def _leads(start: _Hop, first: _Hop | None, target: str | None) -> bool:
        """Whether the first redirect led to TARGET; true when none is asked for."""
        if target is None:
            return True
        if first is None:
            return False
        if not target.startswith("/"):
            return parsed(target) == first.url
        url = parsed(start.url.text().removesuffix(start.url.path) + target)
        if url is None or start.header is None:
            return first.url == url
        # A server names itself by the port it was asked for, the header's, which need not
        # be the one that is connected to.
        port = int(start.header.partition(":")[2] or _PORTS[url.scheme])
        return first.url in (url, replace(url, port=port))

    def _measure(self, targets: Targets, params: RedirectParams) -> Verdict:
        node = targets.node(params.node)
        start = _Hop(node.alias, _url(node, params.endpoint, params.host), params.host)
        hop, first, asked = start, None, set[tuple[str, Url]]()
        redirects, facts = 0, {}
        while True:
            asked.add((hop.alias, hop.url))
            answer = ask(
                targets, targets.node(hop.alias), hop.url, params.within_ms, host=hop.header
            )
            facts = answer.facts()
            if answer.error is not None:
                stopped = "request"
                break
            # curl does not say where a redirect leads whose body is too large.
            if answer.status not in REDIRECTS or (answer.whole and not answer.location):
                stopped = "answer"
                break
            if redirects == params.most:
                stopped = "most"
                break
            redirects += 1
            following = self._next(targets, start, hop, answer.location)
            first = following if redirects == 1 else first
            if following is None:
                stopped = "target"
                break
            if (following.alias, following.url) in asked:
                stopped = "cycle"
                break
            hop = following
        if params.cycle:
            ended = stopped == "cycle"
        else:
            ended = stopped == "answer" and facts["status"] == params.status
        return Verdict(
            "passed" if ended and self._leads(start, first, params.first) else "failed",
            None,
            {**facts, "redirects": redirects, "stopped_by": stopped},
        )


class RoundtripParams(HttpParams):
    """Where a value is sent and where it must then be read."""

    send: EndpointName
    """The http or https endpoint of the node that takes the value by a POST."""
    read: EndpointName
    """The http or https endpoint of the node that then shows it; it may be the same one."""
    field: Annotated[str, Field(pattern=r"^[A-Za-z_]{1,32}$")]
    """The key of the JSON object under which the value is sent."""


def new_value(digest: bytes) -> str:
    """A value that looks like an application's own: two ordinary words and five digits."""
    first, second = WORDS[digest[0]], WORDS[digest[1]]
    return f"{first}-{second}-{int.from_bytes(digest[2:10]) % 100_000:05d}"


class HttpRoundtrip(Probe[RoundtripParams]):
    """``http_roundtrip``: whether what the application is given can be read from it again.

    A new value is sent by a POST as the JSON object with the one key
    ``field``, which must be answered with a status from 200 to 299; then
    ``read`` must answer a GET with the status 200 and hold the value as a
    whole JSON string. The value is made anew for every measurement and
    looks like one of the application's own, so an answer that was written
    or kept beforehand cannot hold it. It stays in the application: this
    is the one probe that leaves something there. Both requests are sent
    from the probe client to the node's own address. The certificate of an
    https endpoint is not checked.
    """

    name = "http_roundtrip"
    version = 1
    Params = RoundtripParams
    requires = Requires(from_client=(CURL,))
    reports = frozenset({"stopped_by", "status", "error", "bytes", "milliseconds"})
    words = frozenset({*ERRORS, "send", "read", "value", "nothing"})
    commands = 0

    def describe(self, params: RoundtripParams) -> str:
        """One sentence that says what the probe asks with these parameters."""
        return (
            f"Passes while a new value sent to the endpoint {params.send} of the node"
            f" {params.node} is read from its endpoint {params.read}."
        )

    def endpoints(self, params: RoundtripParams) -> tuple[Asked, ...]:
        """The two endpoints, spoken to by HTTP."""
        return (Asked(params.send, http=True), Asked(params.read, http=True))

    def longest(self, params: RoundtripParams) -> int:
        """Both requests."""
        return 2 * (_limit(params.within_ms) + KILL_AFTER)

    def _measure(self, targets: Targets, params: RoundtripParams) -> Verdict:
        node = targets.node(params.node)
        to = _url(node, params.send, params.host)
        back = _url(node, params.read, params.host)
        value = new_value(targets.digest(time_ns()))
        body = json.dumps({params.field: value}, separators=(",", ":"))
        wait, host = params.within_ms, params.host
        sent = ask(targets, node, to, wait, host=host, post=(body, "application/json"))
        if not 200 <= sent.status <= 299:
            return Verdict("failed", None, {**sent.facts(), "stopped_by": "send"})
        read = ask(targets, node, back, wait, host=host)
        if read.status != 200:
            stopped = "read"
        else:
            holds = read.whole and json.dumps(value).encode() in read.body
            stopped = "nothing" if holds else "value"
        return Verdict(
            "passed" if stopped == "nothing" else "failed",
            None,
            {**read.facts(), "stopped_by": stopped},
        )


class ConnectParams(Params):
    """An endpoint and whether it must take a connection."""

    endpoint: EndpointName
    """The endpoint of the node, of any scheme."""
    open: bool = True
    """Whether a connection must be taken (true) or must not (false)."""
    within_s: Annotated[int, Field(ge=1, le=30)] = 3
    """The seconds in which the connection must be taken."""


class TcpConnect(Probe[ConnectParams]):
    """``tcp_connect``: whether an endpoint of the node takes a TCP connection.

    The connection is made from the probe client to the node's own
    address, and nothing is sent through it.
    """

    name = "tcp_connect"
    version = 1
    Params = ConnectParams
    requires = Requires(from_client=(NC,))
    reports = frozenset({"status"})
    expects = frozenset({"open"})
    commands = 0

    def describe(self, params: ConnectParams) -> str:
        """One sentence that says what the probe asks with these parameters."""
        does = "takes" if params.open else "takes no"
        return (
            f"Passes while the endpoint {params.endpoint} of the node {params.node} {does}"
            f" {'a ' if params.open else ''}connection."
        )

    def endpoints(self, params: ConnectParams) -> tuple[Asked, ...]:
        """The one endpoint, whatever is spoken there."""
        return (Asked(params.endpoint),)

    def longest(self, params: ConnectParams) -> int:
        """The connection."""
        return params.within_s + SLACK + KILL_AFTER

    def _measure(self, targets: Targets, params: ConnectParams) -> Verdict:
        node = targets.node(params.node)
        port = node.endpoint(params.endpoint).port
        wait = str(params.within_s)
        ran = targets.probe_client().run(
            ["nc", "-n", "-z", "-w", wait, "--", node.address, str(port)],
            limit=params.within_s + SLACK,
        )
        # Without a word nc's status 1 says that no connection was made; with one, that nc
        # could not even try.
        if ran.exit_code not in (0, 1) or (ran.exit_code == 1 and ran.stderr):
            raise Refusal("command_failed", program="nc", status=ran.exit_code)
        facts: Facts = {"status": ran.exit_code}
        return Verdict("passed" if (ran.exit_code == 0) == params.open else "failed", None, facts)


PROBES: Final = (HttpGet, HttpPost, HttpRedirectChain, HttpRoundtrip, TcpConnect)
