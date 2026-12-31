"""nginx's configuration as the executor reads it, and the directives a patch may write.

The cases are written from nginx's description of its configuration and
of how its reader takes a file apart. One thing is recorded from the
program: which addresses of a ``listen`` it takes as a socket in the file
system (`potka_testing.nginx_listen`).
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from potka_executor.diffs import Patched, apply
from potka_executor.nginx import Directive, NotAllowed, Read, check, read
from potka_testing import nginx_listen
from potka_testing.patches import unified


def shape(found: Read) -> list[str]:
    """Each directive read as a line: the blocks it is in, its words, how it ends."""
    return [
        ">".join(d.inside) + ":" + " ".join(d.words) + (" {" if d.block else ";")
        for d in found.directives
    ]


READ = [
    ("nothing", "", []),
    ("only spaces and lines", " \t\r\n\n", []),
    ("a directive", "listen 80;", [":listen 80;"]),
    ("a directive of one word", "internal;", [":internal;"]),
    ("two on a line", "a 1; b 2;", [":a 1;", ":b 2;"]),
    ("two with nothing between", "a 1;b 2;", [":a 1;", ":b 2;"]),
    ("one over several lines", "a\n  1\n\t2\r\n;", [":a 1 2;"]),
    ("a space before the end", "a 1 ;", [":a 1;"]),
    ("a block", "server {\n listen 80;\n}\n", [":server {", "server:listen 80;"]),
    ("a block on one line", "a{b;}c;", [":a {", "a:b;", ":c;"]),
    ("an empty block", "events {}", [":events {"]),
    ("blocks in blocks", "a { b x { c; } d; } e;",
     [":a {", "a:b x {", "a>b:c;", "a:d;", ":e;"]),
    ("a comment on a line of its own", "# a; b {\nc;", [":c;"]),
    ("a comment after a directive", "a; # b;\nc;", [":a;", ":c;"]),
    ("a comment right after the end", "a;#b;\nc;", [":a;", ":c;"]),
    ("a comment between a directive's words", "a # x;\n 1;", [":a 1;"]),
    ("a comment at the file's end", "a;\n# b", [":a;"]),
    ("a comment sign inside a word", "a#b c#; d;", [":a#b c#;", ":d;"]),
    ("a word in double quotes", 'a "b c; { } # d";', [':a "b c; { } # d";']),
    ("a word in single quotes", "a 'b \"c\" ;';", [":a 'b \"c\" ;';"]),
    ("a quoted word over lines", 'a "b\nc;\n";d;', [':a "b\nc;\n";', ":d;"]),
    ("a quote taken by a backslash", 'a "b\\"c;" d;', [':a "b\\"c;" d;']),
    ("a backslash taken by a backslash", 'a "b\\\\"; c;', [':a "b\\\\";', ":c;"]),
    ("a quoted name", '"a" 1;', [':"a" 1;']),
    ("a quote inside a word", 'a"b c";', [':a"b c";']),
    ("a block after a quoted word", 'a "b"{c;}', [':a "b" {', "a:c;"]),
    ("a bracket after a quoted word", 'if ($a = "b") { c; }', [':if ($a = "b" ) {', "if:c;"]),
    ("a space taken by a backslash", "a b\\ c;", [":a b\\ c;"]),
    ("an end taken by a backslash", "a b\\;c\\{d;", [":a b\\;c\\{d;"]),
    ("a line feed taken by a backslash", "a\\\nb;", [":a\\\nb;"]),
    ("a comment sign taken by a backslash", "a \\# b;", [":a \\# b;"]),
    ("a backslash where a word begins", "\\a b;", [":\\a b;"]),
    ("a variable in braces", "set $a ${b}c;", [":set $a ${b}c;"]),
    ("a variable in braces first", "${a} b;", [":${a} b;"]),
    ("more braces after a variable's sign", "a ${{b;", [":a ${{b;"]),
    ("a brace after a variable's name", "a $b{ c; }", [":a $b {", "a:c;"]),
    ("a brace after a sign and a space", "a $ { c; }", [":a $ {", "a:c;"]),
    ("a variable's sign taken by a backslash", "a \\${ c; }", [":a \\$ {", "a:c;"]),
    ("a block's end inside a word", "a b}c; d};", [":a b}c;", ":d};"]),
    ("a carriage return between words", "a\rb;", [":a b;"]),
    ("other blank characters are of a word", "a\x0bb\x0cc\xa0d;", [":a\x0bb\x0cc\xa0d;"]),
    ("letters beyond ASCII", "größe 文字;", [":größe 文字;"]),
    ("a directive of Lua's that opens no block", "content_by_lua 'x = {}'; a;",
     [":content_by_lua 'x = {}';", ":a;"]),
    ("a comment right after a block's end", "a { b; }# c;\nd;", [":a {", "a:b;", ":d;"]),
    ("a comment right after a block's start", "a {# b;\n}", [":a {"]),
    ("a comment that a carriage return does not end", "a; # b\rc;\nd;", [":a;", ":d;"]),
]  # fmt: skip
NOT_READ = [
    ("an end before any word", "a;\n;", [":a;"], "unexpected", 2),
    ("a block's start before any word", "{ a; }", [], "unexpected", 1),
    ("a block's start right after one", "a {{ b; } }", [":a {"], "unexpected", 1),
    ("a block's end inside a directive", "a {\n b }", [":a {"], "unexpected", 2),
    ("a block's end where none is open", "a;\n}\nb;", [":a;"], "unopened", 2),
    ("one block's end too many", "a { b; }\n\n}", [":a {", "a:b;"], "unopened", 3),
    ("a word right after a quoted one", 'a "b"c;', [], "unexpected", 1),
    ("a quote right after a quoted word", "a 'b''c';", [], "unexpected", 1),
    ("a block's end right after a quoted word", 'a { b "c"}', [":a {"], "unexpected", 1),
    ("a comment sign right after a quoted word", 'a "b"# c\n;', [], "unexpected", 1),
    ("the file ends in a directive", "a;\nb 1", [":a;"], "unended", 2),
    ("the file ends in a directive, at a line's end", "a;\nb 1\n", [":a;"], "unended", 3),
    ("the file ends in a quoted word", 'a "b;\n}\n', [], "unended", 3),
    ("the file ends after a quoted word", 'a "b"', [], "unended", 1),
    ("the file ends after a backslash", "a;\n\\", [":a;"], "unended", 2),
    ("the file ends in a block", "a {\n b;\n", [":a {", "a:b;"], "unclosed", 3),
    ("the file ends in a block in a block", "a { b { c; }", [":a {", "a:b {", "a>b:c;"],
     "unclosed", 1),
    ("a block that its module reads", "a;\ncontent_by_lua_block {\n x = {}\n}\nb;",
     [":a;", ":content_by_lua_block {"], "own_reader", 2),
    ("such a block in a block", "a { init_by_lua_block { } }",
     [":a {", "a:init_by_lua_block {"], "own_reader", 1),
    ("such a block with its name in quotes", 'a;\n"content_by_lua_block" {\n}',
     [":a;", ':"content_by_lua_block" {'], "own_reader", 2),
    ("such a block with its name in single quotes", "'set_by_lua_block' $a { }",
     [":'set_by_lua_block' $a {"], "own_reader", 1),
    ("any block with those words in its name", "x_by_lua_y { }", [":x_by_lua_y {"],
     "own_reader", 1),
]  # fmt: skip


@pytest.mark.parametrize(("name", "text", "directives"), READ, ids=[row[0] for row in READ])
def test_a_file_is_read_to_its_end_into_its_directives(
    name: str, text: str, directives: list[str]
) -> None:
    found = read(text)
    assert (shape(found), found.problem, found.line) == (directives, None, 0), name


@pytest.mark.parametrize(
    ("name", "text", "directives", "problem", "line"), NOT_READ, ids=[row[0] for row in NOT_READ]
)
def test_what_is_not_read_to_its_end_is_told_with_its_line_and_what_was_read(
    name: str, text: str, directives: list[str], problem: str, line: int
) -> None:
    found = read(text)
    assert (shape(found), found.problem, found.line) == (directives, problem, line), name


def test_a_directive_knows_where_its_words_and_its_end_stand() -> None:
    found = read("a b;\n  'c d'\n\te {\n f\n;}\n")
    assert found == Read(
        (
            Directive(("a", "b"), ((1, 0), (1, 2)), (1, 3), False, ()),
            Directive(("'c d'", "e"), ((2, 2), (3, 1)), (3, 3), True, ()),
            Directive(("f",), ((4, 1),), (5, 0), False, ("'c d'",)),
        )
    )
    assert [(d.name, d.line) for d in found.directives] == [("a", 1), ("'c d'", 2), ("f", 4)]
    # A word that begins on one line and ends on another stands where it begins.
    (over,) = read('\n a "b\nc" d;').directives
    assert (over.at, over.end) == (((2, 1), (2, 3), (3, 3)), (3, 4))


def test_a_directive_that_a_block_s_end_cuts_short_is_read_past_only_when_asked() -> None:
    cut = "a {\n b {\n  c 1\n }\n d;\n}\ne;\n"
    assert (shape(read(cut)), read(cut).problem, read(cut).line) == (
        [":a {", "a:b {"], "unexpected", 4,
    )  # fmt: skip
    past = read(cut, cut_short=True)
    assert shape(past) == [":a {", "a:b {", "a:d;", ":e;"]
    # The file is still one that is not read to its end, for its first such place.
    assert (past.problem, past.line) == ("unexpected", 4)
    twice = read("a { b }\nc { d }\n", cut_short=True)
    assert (shape(twice), twice.problem, twice.line) == ([":a {", ":c {"], "unexpected", 1)
    # Nothing else is read past, and a file without such a place is read as ever.
    for other in ("a;\n;\nb;", "a;\n}\nb;", 'a "b"c;\nd;', "a {\n b }\n}\nc;", "a { b"):
        assert read(other, cut_short=True) == read(other), other
    assert read("a }", cut_short=True) == read("a }") == Read((), "unexpected", 1)
    assert read(SITE, cut_short=True) == read(SITE) and read(SITE).problem is None


def text(*lines: str) -> str:
    return "".join(line + "\n" for line in lines)


SITE = text(
    "# the site",
    "upstream app {",
    "    server 127.0.0.1:8000;",
    "}",
    "server {",
    "    listen 80;",
    "    server_name example.test;",
    "    access_log /var/log/nginx/site.log;",
    "    include snippets/headers.conf;",
    "    location / {",
    "        proxy_pass http://app;",
    "        proxy_set_header Host",
    "            $host;",
    "    }",
    "    types {",
    "        text/html html;",
    "    }",
    "}",
)
L = ("", *SITE.splitlines())
"""The site file's lines by their numbers."""
LIST = frozenset({"listen", "location", "proxy_pass", "return", "server", "set", "upstream"})
"""What a patch of the site file may write; four of the file's directives are not on it."""
NONE: frozenset[str] = frozenset()


def put(old: str, number: int, *lines: str) -> str:
    """OLD with LINES in the place of its line NUMBER."""
    was = old.splitlines()
    return text(*was[: number - 1], *lines, *was[number:])


def patch(old: str, new: str) -> Patched:
    made = apply(old, unified(old, new))
    assert made.text == new
    return made


def refused(old: str, new: str, allowed: frozenset[str]) -> tuple[str, int, str | None]:
    with pytest.raises(NotAllowed) as caught:
        check(patch(old, new), allowed)
    return caught.value.why, caught.value.line, caught.value.name


MERGED = text("server {", "    gzip on;", "}", "server {", "    gzip off;", "}")
ALLOWED = [
    ("a listed directive's line changed", SITE, put(SITE, 3, "    server 127.0.0.1:8001;"), LIST),
    ("a listed directive added", SITE, put(SITE, 6, L[6], "    listen 8080;"), LIST),
    ("a block of listed directives added", SITE,
     put(SITE, 14, L[14], "    location /up {", "        return 204;", "    }"), LIST),
    ("a block's first line changed, what it holds as it was", SITE,
     put(SITE, 10, "    location /app {"), LIST),
    ("lines added above directives that are not listed", SITE, put(SITE, 6, L[6], "", ""), NONE),
    ("a comment added", SITE, put(SITE, 9, L[9], "    # and no more"), NONE),
    ("directives taken away", SITE, put(put(SITE, 9), 8), NONE),
    ("a block taken away whole", SITE, put(put(put(SITE, 17), 16), 15), NONE),
    ("two blocks of one name made one", MERGED, put(put(MERGED, 4), 3), NONE),
    ("a file that ended inside a block, closed", put(SITE, 18), SITE, NONE),
    ("a block's end too many, taken away", put(SITE, 18, L[18], "}"), SITE, NONE),
    ("a missing end written, the next directive listed", put(SITE, 6, "    listen 80"), SITE,
     LIST | {"server_name"}),
    ("a missing end before a block's end written, what follows as it was",
     put(SITE, 3, "    server 127.0.0.1:8000"), SITE, LIST),
    ("the same, in a block in a block", put(SITE, 13, "            $host"), SITE,
     LIST | {"proxy_set_header"}),
]  # fmt: skip


@pytest.mark.parametrize(
    ("name", "old", "new", "allowed"), ALLOWED, ids=[row[0] for row in ALLOWED]
)
def test_a_patch_may_write_listed_directives_and_leave_the_others_as_they_were(
    name: str, old: str, new: str, allowed: frozenset[str]
) -> None:
    check(patch(old, new), allowed)


REFUSED = [
    ("on a line of its own", SITE, put(SITE, 6, L[6], "    gzip on;"), (7, "gzip")),
    ("the second on a line", SITE, put(SITE, 6, "    listen 80; gzip on;"), (6, "gzip")),
    ("the first on a line", SITE, put(SITE, 6, "    gzip on; listen 80;"), (6, "gzip")),
    ("right after another's end", SITE, put(SITE, 6, "    listen 80;gzip on;"), (6, "gzip")),
    ("over several lines", SITE, put(SITE, 6, L[6], "    gzip", "        on", "    ;"),
     (7, "gzip")),
    ("in a block that is added", SITE,
     put(SITE, 14, L[14], "    location /up {", "        gzip on;", "    }"), (16, "gzip")),
    ("a block that is added", SITE, put(SITE, 14, L[14], "    if ($a) {", "    }"), (15, "if")),
    ("after a string that holds an end", SITE, put(SITE, 6, '    set $a "x;"; gzip on;'),
     (6, "gzip")),
    ("after a string over lines", SITE, put(SITE, 6, '    set $a "', '    "; gzip on;'),
     (7, "gzip")),
    ("after a comment", SITE, put(SITE, 6, L[6], "    # gzip off;", "    gzip on;"),
     (8, "gzip")),
    ("after a word that holds a comment sign", SITE, put(SITE, 6, "    listen 80#; gzip on;"),
     (6, "gzip")),
    ("its name in quotes", SITE, put(SITE, 6, '    "listen" 80;'), (6, '"listen"')),
    ("its name with a backslash", SITE, put(SITE, 6, "    li\\sten 80;"), (6, "li\\sten")),
    ("its name in capitals", SITE, put(SITE, 6, "    Listen 80;"), (6, "Listen")),
    ("its second line changed", SITE, put(SITE, 13, "            $http_host;"),
     (12, "proxy_set_header")),
    ("a comment written between its lines", SITE, put(SITE, 12, L[12], "            # the name"),
     (12, "proxy_set_header")),
    ("a comment written on its line", SITE, put(SITE, 16, L[16] + "  # pages"),
     (16, "text/html")),
    ("a comment sign taken off", put(SITE, 6, L[6], "    # gzip on;"),
     put(SITE, 6, L[6], "    gzip on;"), (7, "gzip")),
    ("a missing end written, the next directive not listed", put(SITE, 6, "    listen 80"), SITE,
     (7, "server_name")),
    ("a block's first and last line taken away", SITE, put(put(SITE, 17), 15),
     (15, "text/html")),
    ("a block's first line given another name", SITE, put(SITE, 15, "    server {"),
     (16, "text/html")),
    ("a block put around it", SITE, put(put(SITE, 13, L[13], "    }"), 11, "    location /a {",
     L[11]), (13, "proxy_set_header")),
]  # fmt: skip


@pytest.mark.parametrize(("name", "old", "new", "what"), REFUSED, ids=[row[0] for row in REFUSED])
def test_a_directive_that_is_not_listed_is_refused_wherever_the_patch_writes_it(
    name: str, old: str, new: str, what: tuple[int, str]
) -> None:
    assert refused(old, new, LIST) == ("not_listed", *what), name
    # The same directive, listed, is written.
    plain = what[1].isascii() and what[1].replace("_", "").isalnum() and what[1].islower()
    if plain:
        check(patch(old, new), LIST | {what[1], "server_name"})
    else:
        assert refused(old, new, LIST | {what[1]}) == ("not_listed", *what), name


@pytest.mark.parametrize(
    "name",
    ["include", "load_module", "access_log", "error_log", "pid", "perl_set", "js_import",
     "proxy_store", "proxy_temp_path", "fastcgi_param", "content_by_lua_file"],
)  # fmt: skip
def test_a_directive_no_list_may_name_is_refused_though_the_list_names_it(name: str) -> None:
    new = put(SITE, 6, L[6], f"    {name} /tmp/x;")
    assert refused(SITE, new, LIST | {name}) == ("never", 7, name)
    assert refused(SITE, new, LIST) == ("never", 7, name)


def test_a_directive_no_list_may_name_stays_only_where_and_as_it_was() -> None:
    always = LIST | {"access_log", "include"}
    # Its line written again with another end, and with a comment.
    assert refused(SITE, put(SITE, 8, L[8] + " # kept"), always) == ("never", 8, "access_log")
    assert refused(SITE, put(SITE, 8, L[8].replace("site", "x")), always) == (
        "never", 8, "access_log",
    )  # fmt: skip
    # Taken from its place and written in another block.
    moved = put(put(SITE, 11, L[11], "    " + L[9]), 9)
    assert refused(SITE, moved, always) == ("never", 11, "include")
    # A second one like it: the one of the two that the diff adds.
    twice = put(SITE, 9, L[9], L[9])
    (added,) = patch(SITE, twice).added
    assert refused(SITE, twice, always) == ("never", added, "include") and added in (9, 10)


def test_every_address_nginx_takes_as_a_socket_in_the_file_system_is_refused() -> None:
    first, kept = nginx_listen.kept()
    assert first["program"].startswith("nginx version: nginx/1.24.0")
    assert tuple(kept) == nginx_listen.CASES
    sockets = [
        argument
        for argument, case in kept.items()
        if (case["said"] or "").startswith(nginx_listen.SOCKET)
    ]
    assert len(sockets) == 14
    for argument in sockets:
        new = put(SITE, 6, L[6], *f"    listen {argument};".split("\n"))
        assert refused(SITE, new, LIST) == ("unix_address", 7, "listen"), argument
    # What else is refused nginx takes in no file: an address without a path, and one that
    # is not the first argument.
    others = [argument for argument in kept if argument not in sockets]
    beyond = []
    for argument in others:
        try:
            check(patch(SITE, put(SITE, 6, L[6], f"    listen {argument};")), LIST)
        except NotAllowed as caught:
            assert caught.why == "unix_address"
            beyond.append(argument)
    assert [kept[argument]["status"] for argument in beyond] == [1, 1, 1]
    assert [argument.split("unix:")[0] for argument in beyond] == [
        "", "127.0.0.1:8099 ", "127.0.0.1:8099 default_server ",
    ]  # fmt: skip
    # What nginx takes as an ordinary address is written.
    fine = [argument for argument in others if kept[argument]["status"] == 0]
    assert len(fine) == 2 and not set(fine) & set(beyond)


def test_a_unix_address_is_refused_in_listen_alone_and_first_for_what_the_list_says() -> None:
    to = put(SITE, 11, "        proxy_pass http://unix:/run/app.sock;")
    check(patch(SITE, to), LIST)
    check(patch(SITE, put(SITE, 6, L[6], "    set $a unix:/x;")), LIST)
    check(patch(SITE, put(SITE, 6, L[6], "    # listen unix:/x;")), LIST)
    check(patch(SITE, put(SITE, 6, L[6], "    listen unix.example.test:80;")), LIST)
    added = put(SITE, 6, L[6], "    listen unix:/x;")
    assert refused(SITE, added, LIST - {"listen"}) == ("not_listed", 7, "listen")
    quoted = put(SITE, 6, L[6], '    "listen" unix:/x;')
    assert refused(SITE, quoted, LIST) == ("not_listed", 7, '"listen"')
    # Over several lines the directive is told by its first.
    over = put(SITE, 6, L[6], "    listen", "        # a note", "        'UNIX:/x'", "    ;")
    assert refused(SITE, over, LIST) == ("unix_address", 7, "listen")


def test_a_listen_with_a_unix_address_stays_only_where_and_as_it_was() -> None:
    had = put(SITE, 6, L[6], "    listen unix:/run/site.sock;")
    # Left alone, with lines written around it, also where no list names listen.
    check(patch(had, put(had, 8, "    server_name other.test;")), LIST | {"server_name"})
    check(patch(had, put(had, 6, "", "    # a note", L[6], "")), LIST)
    check(patch(had, put(had, 6, L[6], "    # a note")), NONE)
    # Taken away, or made an ordinary one.
    check(patch(had, SITE), LIST)
    check(patch(had, put(had, 7, "    listen 8080;")), LIST)
    # Another path, another end, a comment on its line.
    for line in (
        "listen unix:/run/x;",
        "listen unix:/run/site.sock ;",
        "listen unix:/run/site.sock; #",
    ):
        assert refused(had, put(had, 7, f"    {line}"), LIST) == ("unix_address", 7, "listen")
    # Written in another block of the same file, the first one taken away.
    moved = put(put(had, 4, L[4], "server {", "    listen unix:/run/site.sock;", "}"), 10)
    assert refused(had, moved, LIST) == ("unix_address", 6, "listen")
    # Written a second time: the one of the two that the diff adds.
    twice = put(had, 7, *["    listen unix:/run/site.sock;"] * 2)
    (added,) = patch(had, twice).added
    assert refused(had, twice, LIST) == ("unix_address", added, "listen")
    # One that a comment sign held, or a string.
    note = put(SITE, 6, L[6], "    # listen unix:/x;")
    assert refused(note, note.replace("# listen", "listen"), LIST) == ("unix_address", 7, "listen")
    held = put(SITE, 6, L[6], '    set $a "', "    listen unix:/x;", '    ";')
    check(patch(SITE, held), LIST)
    assert refused(held, put(put(held, 9), 7), LIST) == ("unix_address", 7, "listen")
    # One that the file's reading took for a part of the directive above, or did not
    # reach, is none the file had, as with any other directive.
    joined = put(had, 6, "    listen 80")
    assert refused(joined, had, LIST) == ("unix_address", 7, "listen")
    stray = put(had, 4, L[4], ";")
    assert refused(stray, had, LIST | {"server_name"}) == ("unix_address", 7, "listen")


def test_a_directive_made_by_taking_lines_away_counts_as_written() -> None:
    hidden = put(SITE, 6, L[6], '    set $a "', "    load_module /tmp/m.so;", '    ";')
    # A string is the listed directive's word, whatever it holds.
    check(patch(SITE, hidden), LIST)
    # Without the string's first and last line, what it held is a directive on a line
    # that no patch wrote.
    bare = put(put(hidden, 9), 7)
    made = patch(hidden, bare)
    assert made.added == () and made.origin[6] == 8
    assert refused(hidden, bare, LIST) == ("never", 7, "load_module")
    # The same with a word that is listed: nothing is refused.
    quiet = hidden.replace("load_module /tmp/m.so", "listen 81")
    check(patch(quiet, put(put(quiet, 9), 7)), LIST)
    # One made of two that were alike, the first one's word and the second one's end, is
    # neither of the two.
    two = text("gzip", " ;", " gzip", ";")
    one = patch(two, text("gzip", ";"))
    assert one.origin == (1, 4)
    assert refused(two, one.text, LIST) == ("not_listed", 1, "gzip")
    # And a line taken out of a directive's middle makes another directive of it.
    assert refused(hidden, put(hidden, 8), LIST - {"set"}) == ("not_listed", 7, "set")


def test_what_follows_the_place_an_old_file_s_reading_stopped_at_counts_as_written() -> None:
    # An end before any word: nothing after it is what the file had.
    stray = put(SITE, 4, L[4], ";")
    assert (read(stray, cut_short=True).problem, read(stray).line) == ("unexpected", 5)
    assert refused(stray, SITE, LIST) == ("not_listed", 7, "server_name")
    assert refused(stray, SITE, LIST | {"server_name"}) == ("never", 8, "access_log")
    short = text(*L[1:5])
    check(patch(put(short, 4, L[4], ";"), short), NONE)
    # A block that its module reads: the file is refused before and after any patch.
    lua = put(SITE, 9, '    "content_by_lua_block" {', "    }")
    assert read(lua).problem == "own_reader"
    hidden = put(lua, 10, '        set $a --[[ "', "    }", "    include /tmp/x;", '    # " ;')
    assert refused(lua, hidden, LIST) == ("not_read", 9, None)
    assert refused(lua, put(lua, 10, "    }", "    listen 81;"), LIST) == ("not_read", 9, None)


NO_FILE = [
    ("a block's end taken away", SITE, put(SITE, 18), 18),
    ("a block's end too many", SITE, put(SITE, 4, "}", "}"), 5),
    ("a word right after a quoted one", SITE, put(SITE, 6, '    set $a "x"y;'), 6),
    ("a directive without its end at the file's end", SITE, put(SITE, 18, L[18], "listen 80"), 20),
    ("a block that its module reads, in the file before",
     put(SITE, 9, "    content_by_lua_block {", "    }"),
     put(put(SITE, 9, "    content_by_lua_block {", "    }"), 3, "    server 127.0.0.1:1;"), 9),
    ("a directive that a block's end cuts short", SITE, put(SITE, 3, "    server 127.0.0.1:1"), 4),
]  # fmt: skip


@pytest.mark.parametrize(("name", "old", "new", "line"), NO_FILE, ids=[row[0] for row in NO_FILE])
def test_a_patched_file_that_is_not_read_to_its_end_is_refused(
    name: str, old: str, new: str, line: int
) -> None:
    listed = LIST | {"server_name", "content_by_lua_block"}
    assert refused(old, new, listed) == ("not_read", line, None), name


PLAIN = st.text(alphabet="abcxyz019_/.:=~^*-", min_size=1, max_size=5)
TAKEN = st.sampled_from(" ;{}\"'#\\$\nq").map(lambda taken: "\\" + taken)
INSIDE = st.one_of(PLAIN, TAKEN, st.sampled_from(["$", "${", "#", "}", '"', "'", ")"]))
BARE = st.tuples(st.one_of(PLAIN, TAKEN, st.just("$"), st.just("${")), st.lists(INSIDE, max_size=3))
QUOTED = st.tuples(
    st.sampled_from("\"'"),
    st.lists(st.one_of(PLAIN, TAKEN, st.sampled_from(" ;{}#$\n\t\r\"')")), max_size=4),
).map(lambda made: made[0] + "".join(part for part in made[1] if part != made[0]) + made[0])
WORD = st.one_of(BARE.map(lambda made: made[0] + "".join(made[1])), QUOTED)
"""A word as it may be written: bare or quoted, with what a backslash takes and variables."""
GAP = st.sampled_from(
    [" ", "  ", "\t", "\n", "\r", "\r\n", " \n  ", " # note\n", "\n# a; b { }\n\t", " #\r;\n"]
)
MAYBE = st.one_of(st.just(""), GAP)
BEGIN = st.one_of(MAYBE, st.sampled_from(["# c\n", "#\n", "# ;{}\"'\\\n"]))
"""What may stand where a word could begin: nothing, a gap, or a comment at once."""


def trees(names: st.SearchStrategy[str], words: st.SearchStrategy[str]) -> Any:
    """Directives with their blocks: a list of words and, for a block, what it holds."""
    line = st.tuples(names, st.lists(words, max_size=3)).map(lambda made: [made[0], *made[1]])
    return st.recursive(
        st.lists(st.tuples(line, st.none()), max_size=4),
        lambda inner: st.lists(st.tuples(line, st.one_of(st.none(), inner)), max_size=4),
        max_leaves=12,
    )


def written(tree: Any, data: st.DataObject) -> tuple[str, list[int], list[tuple[Any, ...]]]:
    """TREE as a file's text, where a directive could be put in it, and what a reader finds."""
    out: list[str] = []
    places = [0]
    found: list[tuple[Any, ...]] = []

    def block(items: Any, inside: tuple[str, ...]) -> None:
        for words, inner in items:
            out.append(data.draw(BEGIN))
            out.append(data.draw(GAP).join(words))
            # A block's start stands apart from a word, which may end with a variable's sign.
            out.append(data.draw(MAYBE if inner is None else GAP))
            out.append(";" if inner is None else "{")
            found.append((tuple(words), inner is not None, inside))
            places.append(sum(map(len, out)))
            if inner is not None:
                block(inner, (*inside, words[0]))
                out.append(data.draw(BEGIN) + "}")
                places.append(sum(map(len, out)))

    block(tree, ())
    out.append(data.draw(BEGIN))
    return "".join(out), places, found


@settings(max_examples=400, deadline=None, derandomize=True, database=None)
@given(tree=trees(WORD, WORD), data=st.data())
def test_whatever_is_written_of_words_blocks_and_comments_is_read_as_it_was_written(
    tree: Any, data: st.DataObject
) -> None:
    content, _, expected = written(tree, data)
    found = read(content)
    assert found.problem is None
    assert [(d.words, d.block, d.inside) for d in found.directives] == expected
    lines = content.split("\n")
    for directive in found.directives:
        for word, (line, column) in zip(directive.words, directive.at, strict=True):
            assert "\n".join(lines[line - 1 :])[column:].startswith(word)
        assert lines[directive.end[0] - 1][directive.end[1]] == ("{" if directive.block else ";")


LISTED = st.sampled_from(sorted(LIST))
WRITES = st.sampled_from(
    [
        ("gzip on;", "gzip"),
        ("gzip\n on\n;", "gzip"),
        ('gzip "a;b" ;', "gzip"),
        ("gzip {\n}", "gzip"),
        ("gzip { listen 80; }", "gzip"),
        ('"listen" 80;', '"listen"'),
        ("include /tmp/x;", "include"),
        ("load_module\n/tmp/m.so;", "load_module"),
        ("listen unix:/x;", "listen"),
        ("listen # c\n 'Unix:/x y'\n;", "listen"),
    ]
)
BEFORE = st.sampled_from(["", " ", "\t", "\n", "\n\n  ", " # c\n", "\n# listen 1;\n"])


@settings(max_examples=400, deadline=None, derandomize=True, database=None)
@given(tree=trees(LISTED, PLAIN), write=WRITES, before=BEFORE, data=st.data())
def test_a_directive_outside_the_list_is_refused_wherever_in_a_file_a_patch_puts_it(
    tree: Any, write: tuple[str, str], before: str, data: st.DataObject
) -> None:
    old, places, _ = written(tree, data)
    place = data.draw(st.sampled_from(places))
    words, name = write
    new = old[:place] + before + words + old[place:]
    line = 1 + (old[:place] + before).count("\n")
    why = "never" if name in ("include", "load_module") else "not_listed"
    why = "unix_address" if name == "listen" else why
    assert refused(old, new, LIST | {"include", "load_module"}) == (why, line, name)
    # Listed directives in the same place, in the same words, are written.
    fine = old[:place] + before + "listen 80;return\n 204\n;set { }" + old[place:]
    check(patch(old, fine), LIST)


LINES = st.sampled_from(["", "   ", "# note", "\t# a; b { }", "#"])


@settings(max_examples=400, deadline=None, derandomize=True, database=None)
@given(tree=trees(st.one_of(LISTED, WORD), WORD), written_line=LINES, data=st.data())
def test_a_line_written_inside_a_directive_makes_it_written_and_one_between_them_none(
    tree: Any, written_line: str, data: st.DataObject
) -> None:
    old, _, _ = written(tree, data)
    was = read(old)
    lines = old.split("\n")
    after = data.draw(st.integers(0, len(lines) - 1))
    new = "\n".join([*lines[:after], written_line, *lines[after:]])
    # The directives that have a line before the written one and a line after it.
    around = [d for d in was.directives if d.line <= after < d.end[0]]
    assert len(around) <= 1
    if not around:
        check(patch(old, new), NONE)
        now = read(new)
        assert [(d.words, d.inside) for d in now.directives] == [
            (d.words, d.inside) for d in was.directives
        ]
        # Taken away again, the file is as it was, and nothing is written.
        check(patch(new, old), NONE)
        return
    (cut,) = around
    why, line, _ = refused(old, new, NONE)
    assert (why, line) == ("not_listed", cut.line)
    # With every name of the file on the list but that directive's, it is still refused.
    others = frozenset(d.name for d in was.directives) - {cut.name}
    if read(new).problem is None and cut.name not in LIST:
        assert refused(old, new, LIST | others)[1] == cut.line
