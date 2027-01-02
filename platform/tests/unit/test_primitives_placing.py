"""Where declared paths and the places whose files are run lead in a node, and what follows."""

from __future__ import annotations

from typing import Any

import pytest
from potka_core.places import COMMAND_PLACES, SYSTEMD_DIRECTORIES
from potka_incus.fake import FakeIncus
from potka_incus.inside import Ended, Execution, Inside
from potka_primitives import placing
from potka_primitives.context import Targets
from potka_primitives.errors import Refusal, SetupRefused, UnknownNode
from potka_primitives.files import FileWrite, placed
from potka_primitives.placing import survey
from potka_testing.target_trees import Trees
from potka_testing.target_units import Files
from potka_testing.targets import inside, run, state

MARK = "zqmarked"
SITE = "/etc/nginx/sites-available/default"
USERS = """\
root:x:0:0:root:/root:/bin/bash
www-data:x:33:33:www-data:/var/www:/usr/sbin/nologin
nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin
sync:x:4:65534:sync:/:/bin/sync
app:x:1000:1000:App,,,:/home/app/:/bin/bash
"""


def lab(
    writable: tuple[str, ...] = ("/srv",), users: str = USERS
) -> tuple[FakeIncus, Targets, Inside]:
    """The node web with nginx's site and a few of systemd's links."""
    fake, targets = run(programs=("find", "realpath", "chmod", "chown"), writable={"web": writable})
    for alias in ("web", "db"):
        within = inside(fake, alias)
        Trees(within)
        within.write("/etc/passwd", users.encode())
        within.link("/lib", "usr/lib")
        within.mkdir("/usr/lib/systemd/system")
        within.mkdir("/etc/systemd/system/multi-user.target.wants")
        within.mkdir("/run/systemd/units")
        within.link("/run/systemd/units/invocation:nginx.service", "6f1c")
        within.link(
            "/etc/systemd/system/multi-user.target.wants/nginx.service",
            "/usr/lib/systemd/system/nginx.service",
        )
        within.link("/etc/systemd/system/masked.service", "/dev/null")
        within.mkdir("/etc/nginx/sites-available")
        within.write(SITE, b"server {}\n")
    return fake, targets, inside(fake, "web")


def refused(targets: Targets, reason: str = "patch_would_be_run", path: str = SITE) -> None:
    with pytest.raises(Refusal) as failed:
        survey(targets, {"web": (path,)})
    assert (str(failed.value), failed.value.alias) == (reason, "web")
    assert failed.value.__cause__ is None and failed.value.__context__ is None
    assert MARK not in f"{failed.value!r} {vars(failed.value)}"


def test_a_survey_reads_and_changes_nothing() -> None:
    fake, targets, within = lab()
    held = state(fake, "web"), state(fake, "db")
    seen = survey(targets, {"web": (SITE,)})
    assert (state(fake, "web"), state(fake, "db")) == held
    # Four commands in every node, each with a limit, of the programs that are named: the
    # last finds no link in what the links of the places lead to.
    for alias in ("web", "db"):
        asked = [one.argv for one in inside(fake, alias).executions]
        assert [one[:4] for one in asked] == [
            ("timeout", "--kill-after=2s", "10s", program)
            for program in ("realpath", "find", "realpath", "find")
        ]
    assert {one.name for one in placing.PROGRAMS} == {"realpath", "find"}
    # The nodes that were given know nothing of it.
    assert targets.node("web").run_places == frozenset() != seen.node("web").run_places
    assert within.executions[0].argv[-1].startswith("/")
    with pytest.raises(UnknownNode):
        survey(targets, {"other": ()})


def test_the_places_are_known_as_written_as_they_lead_and_by_the_links_inside() -> None:
    _, targets, within = lab()
    within.link("/etc/cron.d", f"/opt/{MARK}/cron")
    within.mkdir("/etc/profile.d")
    within.link("/etc/profile.d/x.sh", f"../../opt/{MARK}/x.sh")
    places = survey(targets, {}).node("web").run_places
    assert {*COMMAND_PLACES, *SYSTEMD_DIRECTORIES} <= places
    # A place that is not there counts too, and so does where one leads.
    assert {f"/opt/{MARK}/cron", f"/opt/{MARK}/x.sh", "/run/systemd/units/6f1c"} <= places
    # In the home of every user, whether it is there or not.
    for home in ("/root", "/var/www", "/nonexistent", "/home/app", ""):
        for units in (".config/systemd", ".local/share/systemd"):
            assert f"{home}/{units}" in places


@pytest.mark.parametrize(
    ("link", "target"),
    [
        # A place that leads to the path, into the directory that is patched, and above it.
        ("/etc/cron.d", "/etc/nginx/sites-available"),
        ("/etc/crontab", SITE),
        ("/etc/crontab", f"{SITE}/below"),
        ("/etc/cron.d", "/etc"),
        # The same of a link inside a place, by a relative target, and through another link.
        ("/etc/systemd/system/x.service", "../../nginx/sites-available/default"),
        ("/etc/systemd/system/x.service.d", "/etc/nginx"),
        ("/etc/systemd/system/multi-user.target.wants/x.service", "/way/sites-available/default"),
        # A user's units.
        ("/home/app/.config/systemd", "/etc/nginx"),
        ("/var/www/.local/share/systemd", "/etc/nginx/sites-available"),
    ],
)
def test_a_place_that_leads_to_what_is_patched_refuses_the_node(link: str, target: str) -> None:
    _, targets, within = lab()
    within.link("/way", "/etc/nginx")
    survey(targets, {"web": (SITE,)})
    within.mkdir(link.rpartition("/")[0])
    within.link(link, target)
    refused(targets)
    # On the other node nothing is patched, and what is patched elsewhere is no matter.
    assert survey(targets, {"db": (SITE,)}).node("db").run_places


def test_what_is_patched_is_held_as_written_and_as_it_leads() -> None:
    _, targets, within = lab()
    within.mkdir("/etc/app")
    within.link("/etc/app/unit", "/etc/systemd/system/app.service")
    refused(targets, path="/etc/app/unit")
    within.link("/etc/way", "/etc/systemd")
    refused(targets, path="/etc/way/system/app.service")
    # A home below what is patched: the user's units would be.
    refused(targets, path="/var/www")
    refused(targets, path="/home")
    survey(targets, {"web": ("/var/www/html", "/home/other")})


def write(targets: Targets, path: str) -> dict[str, Any]:
    fault = FileWrite()
    params = fault.parameters({"node": "web", "path": path, "content": "x"})
    fault.check(targets, params)
    fault.ready(targets, params)
    return dict(fault.apply(targets, params))


def test_a_fault_writes_where_its_declared_path_leads() -> None:
    _, targets, within = lab(writable=("/srv/app", "/etc/none"))
    Files(within)
    within.mkdir("/data/app/sub")
    within.link("/srv/app", "/data/app")
    # As it is written, the declared path is a link that leads out of it.
    with pytest.raises(SetupRefused) as failed:
        write(targets, "/srv/app/sub/x")
    assert str(failed.value) == "path_not_declared"
    # What a tool may patch is no fault's to write for that.
    seen = survey(targets, {"web": (SITE,)})
    assert seen.node("web").writable == ("/srv/app", "/etc/none", "/data/app")
    assert write(seen, "/srv/app/sub/x") == {"bytes": 1}
    assert within.nodes["/data/app/sub/x"].content == b"x"
    assert write(seen, "/data/app/y") == {"bytes": 1}
    for path in ("/data/z", "/srv/z"):
        with pytest.raises(SetupRefused) as failed:
            write(seen, path)
        assert str(failed.value) == "path_not_declared"


@pytest.mark.parametrize(
    "path",
    [
        # Where a place leads, by the link's name and by its own.
        "/srv/cron/job",
        "/srv/way/job",
        "/etc/cron.d/job",
        # What a link inside a place leads to, and below it.
        "/srv/units/app.conf",
        "/srv/extra/any/x.conf",
        # Units of a user, there or not.
        "/srv/home/.config/systemd/user/x",
        "/srv/home/.local/share/systemd/x",
    ],
)
def test_no_fault_writes_what_is_run_by_another_name(path: str) -> None:
    fake, targets, within = lab(
        writable=("/srv", "/etc"), users="app:x:1000:1000::/srv/home:/bin/sh\n"
    )
    Files(within)
    for made in ("/srv/cron", "/srv/units", "/srv/extra/any", "/etc/systemd/system/x.service.d"):
        within.mkdir(made)
    for made in ("/srv/home/.config/systemd/user", "/srv/home/.local/share/systemd"):
        within.mkdir(made)
    within.link("/srv/way", "/srv/cron")
    within.link("/etc/cron.d", "/srv/cron")
    within.link("/etc/systemd/system/x.service.d/app.conf", "/srv/units/app.conf")
    within.link("/etc/systemd/system/y.service.d", "/srv/extra")
    seen = survey(targets, {})
    held = state(fake, "web")
    with pytest.raises(Refusal, match=r"^path_refused$"):
        placed(seen.node("web"), path)
    assert state(fake, "web") == held
    # A neighbour of each is free.
    for free in ("/srv/units/other.conf", "/srv/home/.config/x", "/srv/crontab"):
        assert placed(seen.node("web"), free) == free


def test_a_place_is_refused_as_it_is_written_too_however_many_links_follow() -> None:
    _, targets, within = lab()
    for made in ("/srv/cron", "/srv/out", "/srv/far"):
        within.mkdir(made)
    within.link("/etc/cron.d", "/srv/cron")
    within.link("/srv/cron/a", "/srv/out")
    node = survey(targets, {}).node("web")
    # Made since the survey, which so does not know where it leads.
    within.link("/srv/out/b", "/srv/far")
    assert "/srv/out" in node.run_places and "/srv/far" not in node.run_places
    with pytest.raises(Refusal, match=r"^path_refused$"):
        placed(node, "/srv/cron/a/b/x")


def test_links_are_followed_until_none_is_new() -> None:
    _, targets, within = lab()
    for made in ("/etc/systemd/system/x.service.d", "/srv/one", "/srv/two", "/srv/three"):
        within.mkdir(made)
    within.link("/etc/systemd/system/x.service.d/a", "/srv/one")
    within.link("/srv/one/b", "/srv/two")
    # A circle ends the search all the same.
    within.link("/srv/two/back", "/srv/one")
    places = survey(targets, {"web": (SITE,)}).node("web").run_places
    assert {"/srv/one", "/srv/two"} <= places and "/srv/three" not in places
    within.link("/srv/two/c", "/srv/three")
    assert "/srv/three" in survey(targets, {"web": (SITE,)}).node("web").run_places
    within.link("/srv/three/a.conf", SITE)
    refused(targets)


@pytest.mark.parametrize("where", ["a home", "a link", "a target"])
def test_a_name_that_is_no_text_refuses_the_node(where: str) -> None:
    _, targets, within = lab()
    name = b"/srv/caf\xe9"
    if where == "a home":
        within.write("/etc/passwd", b"x:x:1:1::" + name + b":/bin/sh\n")
    else:
        program = "find" if where == "a link" else "realpath"
        said = {"find": Ended(0, name + b"\0"), "realpath": Ended(0, name + b"\0")}[program]
        within.answer(lambda _, asked: said if asked.argv[3] == program else None)
    refused(targets, "name_not_text")


def test_a_user_s_name_that_is_no_text_refuses_nothing() -> None:
    _, targets, within = lab()
    within.write("/etc/passwd", b"x:x:1:1:Ren\xe9:/home/x:/bin/sh\n")
    places = survey(targets, {"web": (SITE,)}).node("web").run_places
    assert "/home/x/.config/systemd" in places


def test_a_home_that_is_no_directory_refuses_nothing() -> None:
    _, targets, within = lab(users="x:x:9:9::/dev/null:/bin/false\n")
    within.mkdir("/dev")
    within.write("/dev/null", b"")
    places = survey(targets, {"web": (SITE,)}).node("web").run_places
    assert "/dev/null/.config/systemd" in places


@pytest.mark.parametrize(
    ("program", "ended", "reason"),
    [
        ("realpath", Ended(1, b"/a\0", b"realpath: /b: Input/output error\n"), "command_failed"),
        ("realpath", Ended(0, b"/a\0"), "unexpected_output"),
        ("realpath", Ended(0, b"a\0" * 200), "unexpected_output"),
        ("realpath", Ended(0, b"/a"), "unexpected_output"),
        ("find", Ended(1, b"", b"find: '/etc/cron.d': Permission denied\n"), "command_failed"),
        ("find", Ended(1, b"", b""), "command_failed"),
        ("find", Ended(0, b"/etc/cron.d/x"), "unexpected_output"),
        ("find", Ended(127), "tool_missing"),
    ],
)
def test_a_survey_that_did_not_learn_all_refuses(program: str, ended: Ended, reason: str) -> None:
    _, targets, within = lab()
    within.answer(lambda _, asked: ended if asked.argv[3:4] == (program,) else None)
    with pytest.raises(Refusal) as failed:
        survey(targets, {"web": (SITE,)})
    assert str(failed.value) == reason


def test_a_place_that_is_no_absolute_path_is_no_answer() -> None:
    _, targets, within = lab()

    def relative(_: Inside, asked: Execution) -> Ended | None:
        if asked.argv[3] != "realpath":
            return None
        # As many as were asked for, and each without its first slash.
        return Ended(0, b"".join(one[1:].encode() + b"\0" for one in asked.argv[7:]))

    within.answer(relative)
    refused(targets, "unexpected_output")


def test_the_users_are_read_as_far_as_they_have_the_form(monkeypatch: pytest.MonkeyPatch) -> None:
    odd = "\n# a line\nshort:x:1\nlong:x:1:1::/srv/long:/bin/sh:more\nrel:x:1:1::srv/rel:/bin/sh\n"
    _, targets, within = lab(users=odd + "ok:x:1:1::/srv/caf\xe9//x/:/bin/sh")
    places = survey(targets, {}).node("web").run_places
    assert "/srv/caf\xe9/x/.config/systemd" in places and "/root/.config/systemd" in places
    assert not [one for one in places if "/srv/long" in one or "/srv/rel" in one]
    monkeypatch.setattr(placing, "MOST_OF_USERS", 10)
    refused(targets, "unexpected_output")
    within.delete("/etc/passwd")
    refused(targets, "file_not_found")


def test_many_paths_are_asked_for_in_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    _, targets, within = lab()
    whole = survey(targets, {}).node("web").run_places
    monkeypatch.setattr(placing, "AT_ONCE", 7)
    within.executions.clear()
    assert survey(targets, {}).node("web").run_places == whole
    sent = [one.argv for one in within.executions if one.argv[3] == "realpath"]
    assert len(sent) > 5 and max(len(one) for one in sent) == 3 + 4 + 7
    sent = [one.argv for one in within.executions if one.argv[3] == "find"]
    assert len(sent) > 5 and max(len(one) for one in sent) == 3 + 2 + 7 + 3
