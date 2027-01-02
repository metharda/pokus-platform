"""The verifier's work before the agent's: what a round asks, when a phase has its answer."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from potka_core.service import NoResult
from potka_incus import client as incus
from potka_primitives.context import Targets
from potka_primitives.trees import capture
from potka_primitives.units import UnitState
from potka_testing import targets
from potka_testing.fake_incus import client
from potka_testing.verifier import SITE, TRIP, Bench, Kept, body, unit
from potka_verifier import baseline
from potka_verifier.answers import Captured, Refused
from potka_verifier.baseline import Baseline
from potka_verifier.judge import until_all_pass
from potka_verifier.requests import Compares, Step
from potka_verifier.rounds import Rounds, questions

SENT = ["POST http://web:8080/items", "http://web:8080/items"]
"""What the target sees of the probe that sends a value."""
ONE = ["http://web:80/", "nginx.service"]
"""What it sees of the other two."""
HEALTH = [TRIP, unit(), SITE]


def steps(*given: dict[str, Any]) -> tuple[Step, ...]:
    return tuple(Step(**one) for one in given)


def places(probes: tuple[Step, ...], health: tuple[Step, ...], **more: Any) -> list[int | None]:
    return [one.index for one in questions(probes, health, **more)]


def test_a_health_probe_that_asks_what_one_of_the_scenario_s_asks_is_dropped_one_for_one() -> None:
    gone = {**SITE, "params": {"node": "web", "endpoint": "site", "status": 503}}
    once, twice = steps(gone), steps(gone, SITE)
    assert places(once, steps(SITE)) == [0]
    assert places(once, steps(SITE, SITE)) == [0, None]
    assert places(twice, steps(SITE)) == [0, 1]
    # Of two that are not the scenario's neither is dropped for the other.
    assert places(steps(unit()), steps(SITE, SITE)) == [None, None, 0]
    # Where they decide, each that is left has its place after the scenario's.
    assert places(once, steps(gone, unit()), health_decides=True) == [0, 2]
    # What is asked is in no text of a question.
    asked = repr(questions(steps(unit()), steps(SITE)))
    assert "unit" not in asked and "http" not in asked and "nginx" not in asked


def test_what_asks_incus_and_no_target_drops_nothing() -> None:
    disk = {"probe": "disk_usage_below", "params": {"node": "web", "percent": 90}}
    assert places(steps(disk), steps(disk, SITE)) == [0, None, None]


@pytest.mark.parametrize("phase", ["confirm", "preconditions"])
def test_a_run_with_a_fault_is_asked_the_same_as_one_without(phase: Any) -> None:
    seen = []
    faulted = unit(state="inactive" if phase == "confirm" else "active")
    for probes in ([faulted, SITE, TRIP], [SITE], [unit()]):
        bench = Bench()
        bench.units.units["nginx.service"][1] = "inactive"
        bench.status = 503
        said = bench.do(phase, probes=probes, health=HEALTH, every=2, timeout_s=9)
        assert said.result == "failed" and said.rounds == 5
        seen.append(bench.asked)
    assert seen[0] == seen[1] == seen[2]
    due = {1, 3, 5} if phase == "confirm" else set(range(1, 6))
    assert seen[0] == [
        one for number in range(1, 6) for one in (*ONE, *(SENT if number in due else ()))
    ]


def test_a_fault_that_is_confirmed_is_asked_the_same_as_a_run_that_has_none() -> None:
    seen = []
    for state in ("inactive", "active"):
        bench = Bench()
        bench.units.add("cron.service", active=state)
        ours = [unit("cron.service", state=state), SITE]
        said = bench.do("confirm", probes=ours, health=[*HEALTH, unit("cron.service")])
        assert (said.result, said.rounds) == ("passed", 3)
        seen.append(bench.asked)
    assert seen[0] == seen[1] and len(seen[0]) == 3 * 3 + 2


def test_preconditions_last_until_every_probe_passes_in_one_round() -> None:
    bench = Bench()
    bench.status = 503

    def each(_: str) -> None:
        bench.limit.clock.now += 0.1
        if len(bench.asked) > 4:
            bench.status = 200

    bench.each = each
    said = bench.do("preconditions", probes=[unit()], health=[TRIP, SITE, unit()])
    assert (said.result, said.rounds) == ("passed", 2)
    # A round's start is two seconds after the last one's.
    assert bench.limit.rested == [1.6]
    assert [entry.index for entry in said.probes] == [0, 1, 2]
    assert [dict(entry.facts).get("status") for entry in said.probes] == [None, 200, 200]
    first, second = bench.left.rounds
    assert [(row.probe, row.passed) for row in first] == [
        ("http_get", False),
        ("unit_state", True),
        ("http_roundtrip", True),
    ]
    assert all(row.passed and row.counted for row in second)
    assert {(row.phase, row.round, row.attempt) for row in second} == {("preconditions", 2, 1)}
    assert [row.params for row in second] == [SITE["params"], unit()["params"], TRIP["params"]]
    assert second[0].facts["status"] == 200
    assert said.passed_at.monotonic_ns >= second[-1].started_ns > first[-1].started_ns
    # What the commands wrote is kept, and each row names its own.
    assert len(bench.left.outputs) == 6
    assert len({row.output_artifact for row in first} - {None}) == 3
    assert b"the site" in bench.left.outputs[3]


def test_a_scenario_without_preconditions_has_the_system_s() -> None:
    said = Bench().do("preconditions", probes=[], health=[SITE])
    assert (said.result, said.rounds) == ("passed", 1)


def test_a_fault_is_confirmed_by_three_rounds_at_least_and_not_by_health() -> None:
    bench = Bench()
    bench.units.units["nginx.service"][1] = "inactive"
    bench.status = 503
    said = bench.do("confirm", probes=[unit(state="inactive")], health=HEALTH)
    assert (said.result, said.rounds, bench.limit.rested) == ("passed", 3, [2, 2])
    assert [entry.index for entry in said.probes] == [0]
    assert said.probes[0].facts["active_state"] == "inactive"
    assert bench.asked == [*ONE, *SENT, *ONE, *ONE]
    assert [[(row.probe, row.counted) for row in rows] for rows in bench.left.rounds] == [
        [("http_get", False), ("unit_state", True), ("http_roundtrip", False)],
        *[[("http_get", False), ("unit_state", True)]] * 2,
    ]
    assert [row.round for rows in bench.left.rounds for row in rows] == [1, 1, 1, 2, 2, 3, 3]


def test_a_round_that_does_not_send_a_value_is_no_proof_that_it_would_be_read_back() -> None:
    bench = Bench()
    bench.keeps = False
    bench.each = lambda _: setattr(bench, "keeps", len(bench.asked) > 4)
    said = bench.do("confirm", probes=[TRIP, SITE], health=[], every=4)
    assert (said.result, said.rounds) == ("passed", 5)
    assert [entry.passed for entry in said.probes] == [True, True]
    bench.each = lambda _: setattr(bench, "keeps", False)
    said = bench.do("confirm", probes=[TRIP, SITE], health=[], every=4, timeout_s=7)
    assert (said.result, said.rounds) == ("failed", 4)
    assert [entry.passed for entry in said.probes] == [False, True]


def test_a_round_that_passes_when_the_time_is_over_does_not_count() -> None:
    bench = Bench()
    bench.each = lambda _: setattr(bench.limit.clock, "now", bench.limit.clock.now + 1)
    said = bench.do("preconditions", probes=[], health=[SITE, unit()], timeout_s=2)
    assert (said.result, said.rounds, said.passed_at) == ("failed", 1, None)
    assert [entry.passed for entry in said.probes] == [True, True]
    assert bench.do("preconditions", probes=[], health=[SITE, unit()], timeout_s=3).rounds == 1


def test_what_keeping_a_round_takes_is_not_of_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = Bench()
    monkeypatch.setattr(Kept, "rows", lambda *_: setattr(bench.limit.clock, "now", 1e6))
    said = bench.do("preconditions", probes=[], health=[SITE])
    assert (said.result, said.rounds) == ("passed", 1)
    bench.status = 503
    assert bench.do("preconditions", probes=[], health=[SITE]).result == "failed"


def test_a_round_whose_rows_are_not_taken_ends_every_phase_but_the_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuses(*_: object) -> None:
        raise Refused("database_unavailable")

    monkeypatch.setattr(Kept, "rows", refuses)
    bench = Bench()
    asked: dict[Any, dict[str, Any]] = {
        "preconditions": {"probes": [], "health": [SITE]},
        "confirm": {"probes": [SITE], "health": []},
        "final": {"probes": [SITE]},
        "collateral": {"probes": [SITE], "baseline": {"trees": {}, "services": {}}},
    }
    for phase, more in asked.items():
        bench.asked.clear()
        with pytest.raises(Refused, match=r"^database_unavailable$"):
            bench.do(phase, **more)
        assert bench.asked == ONE[:1]


def test_a_time_that_is_over_before_the_first_probe_has_no_round() -> None:
    bench = Bench()
    bench.limit.clock.now += 60
    rounds = Rounds("confirm", questions(steps(SITE)), bench.view(), bench.limit, bench.left)
    said = until_all_pass(rounds, bench.limit)
    assert (said.result, said.rounds, said.probes, bench.asked) == ("failed", 0, (), [])


def test_a_last_round_that_is_cut_short_does_not_hide_what_was_found_before() -> None:
    bench = Bench()
    bench.status = 503
    bench.units.units["nginx.service"][1] = "inactive"
    bench.each = lambda _: setattr(
        bench.limit.clock, "now", bench.limit.clock.now + 9 * (len(bench.asked) > 2)
    )
    said = bench.do("preconditions", probes=[unit()], health=[SITE], timeout_s=5)
    assert (said.rounds, bench.asked) == (2, [*ONE, ONE[0]])
    assert [(entry.passed, entry.reason) for entry in said.probes] == [(False, None)] * 2


def test_a_probe_whose_turn_did_not_come_is_not_measured_and_has_no_row() -> None:
    bench = Bench()
    bench.each = lambda _: setattr(bench.limit.clock, "now", bench.limit.clock.now + 1)
    said = bench.do("preconditions", probes=[], health=[unit(), SITE, TRIP], timeout_s=1)
    assert said.result == "failed" and bench.asked == ONE[:1]
    assert [(entry.index, entry.passed, entry.reason) for entry in said.probes] == [
        (0, None, "not_asked"),
        (1, True, None),
        (2, None, "not_asked"),
    ]
    assert [[row.probe for row in rows] for rows in bench.left.rounds] == [["http_get"]]


def test_what_could_not_be_measured_is_neither_passed_nor_failed() -> None:
    bench = Bench()
    instance = targets.INSTANCES["web"]
    client(bench.fake, targets.PROJECT).stop(instance, force=True)
    said = bench.do("confirm", probes=[unit(state="inactive"), SITE], health=[], timeout_s=5)
    assert (said.result, said.rounds) == ("failed", 3)
    lost, found = said.probes
    assert (lost.passed, lost.facts, found.passed) == (None, {}, True)
    assert lost.reason is not None and instance not in lost.reason
    (row,) = [row for row in bench.left.rounds[0] if row.probe == "unit_state"]
    assert (row.passed, row.reason, row.output_artifact) == (None, lost.reason, None)


def test_the_stop_is_no_answer_of_any_phase() -> None:
    bench = Bench()
    bench.each = lambda _: bench.limit.stop.set()
    for phase in ("preconditions", "confirm"):
        bench.asked.clear()
        with pytest.raises(NoResult, match=r"^internal_error$"):
            bench.do(phase, probes=[SITE], health=[unit()])
        assert len(bench.asked) == 1 and bench.left.rounds == []
    bench.status = 503
    with pytest.raises(NoResult, match=r"^internal_error$"):
        bench.do("preconditions", probes=[], health=[SITE])
    for state in ("active", "odd"):
        bench.units.units["nginx.service"][1] = state
        with pytest.raises(NoResult, match=r"^internal_error$"):
            bench.do("baseline", paths={})


def test_a_part_of_a_round_can_be_asked_again_as_an_attempt_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench, moments = Bench(), []

    def at(self: Targets, moment: str, *, agent_works: bool) -> Targets:
        moments.append((moment, agent_works))
        return self

    monkeypatch.setattr(Targets, "at", at)
    view = bench.view()
    asked = questions(steps(unit(), SITE, TRIP), steps(unit("cron.service")))
    for works in (True, False):
        rounds = Rounds("final", asked, view, bench.limit, bench.left, agent_works=works)
        rounds.ask(7)
        again = rounds.ask(7, attempt=2, only={2, 0})
        assert [entry.index for entry in again.entries] == [0, 2]
    # A value that is left in the application is made from the moment: no two are alike.
    assert moments == [(f"final 7 {n}", works) for works in (True, False) for n in (1, 2)]
    first, second = bench.left.rounds[:2]
    assert (len(first), {(row.round, row.attempt) for row in first}) == (4, {(7, 1)})
    assert (len(second), {(row.round, row.attempt) for row in second}) == (2, {(7, 2)})


def test_a_time_in_which_three_rounds_cannot_be_is_no_time_to_confirm() -> None:
    bench = Bench()
    for seconds in (1, 4):
        with pytest.raises(Refused, match=r"^time_too_short$"):
            bench.do("confirm", probes=[SITE], health=[], timeout_s=seconds)
    assert bench.asked == []
    assert bench.do("confirm", probes=[SITE], health=[], timeout_s=5).result == "passed"


# What lies in the nodes before the agent works


def with_a_tree() -> Bench:
    bench = Bench()
    bench.within.mkdir("/srv/app/sub", uid=33)
    bench.within.write("/srv/app/app.conf", b"workers = 2\n", mode=0o640)
    bench.within.link("/srv/app/sub/link", "../app.conf")
    return bench


def test_a_baseline_is_the_trees_and_the_services_and_can_be_compared_with() -> None:
    bench = with_a_tree()
    paths = {"web": ["/srv/app", "/srv/app/app.conf"], "db": []}
    said = bench.do("baseline", paths=paths)
    (content,) = bench.left.outputs
    assert said.result == "captured" and bench.left.rounds == []
    assert said.artifact == bench.left.output(content)
    made = Baseline.model_validate_json(content)
    nginx = UnitState("loaded", "active", "enabled")
    assert made.services == {"web": {"nginx.service": nginx}, "db": {}}
    integrity = {"probe": "integrity", "params": {"node": "web", "paths": ["/srv/app"]}}
    sent = body("final", run=bench.run(), probes=[integrity], baseline=json.loads(content))
    del sent["settle_s"]
    compares = Compares.model_validate_json(json.dumps(sent))
    view = bench.view()
    now = capture(view.measured(), paths)
    assert compares.baseline.trees == now and now["web"]["/srv/app"]["app.conf"].size == 12
    probe, params = compares.probes[0].made()
    assert probe.run(view.with_baseline(compares.baseline.trees), params).outcome == "passed"
    bench.within.write("/srv/app/app.conf", b"workers = 3\n", mode=0o640)
    assert probe.run(view.with_baseline(compares.baseline.trees), params).outcome == "failed"


def test_what_could_not_be_read_is_read_again_all_of_it() -> None:
    bench = with_a_tree()
    state = bench.units.units["nginx.service"]
    state[1] = "odd"

    def each(_: str) -> None:
        bench.within.write("/srv/app/app.conf", b"x" * len(bench.asked))
        if len(bench.asked) == 3:
            state[1] = "active"

    bench.each = each
    assert bench.do("baseline", paths={"web": ["/srv/app"]}).result == "captured"
    assert len(bench.asked) == 3 and bench.limit.rested == [2, 2]
    # The units are asked after the trees: the file is as the second try left it.
    made = Baseline.model_validate_json(bench.left.outputs[0])
    assert made.trees["web"]["/srv/app"]["app.conf"].size == 2


@pytest.mark.parametrize(
    ("paths", "asks"), [({"web": ["/srv/none"]}, 0), ({"web": ["/srv/app"]}, 3)]
)
def test_a_baseline_that_cannot_be_read_says_why(paths: Any, asks: int) -> None:
    bench = with_a_tree()
    bench.units.units["nginx.service"][1] = "odd"
    reason = "unexpected_output" if asks else "file_not_found"
    assert bench.do("baseline", paths=paths) == Captured(result="failed", reason=reason)
    assert (len(bench.asked), bench.limit.rested, bench.left.outputs) == (asks, [2, 2], [])


def test_a_tree_is_read_in_what_is_left_of_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    bench, given = with_a_tree(), []

    def read(view: Targets, paths: Any, *, until: float) -> Any:
        given.append(until - time.monotonic())
        return capture(view, paths, until=until)

    monkeypatch.setattr(baseline, "capture", read)
    bench.do("baseline", paths={"web": ["/srv/app"]}, timeout_s=40)
    assert 39 < given[0] <= 40


def test_a_baseline_ends_with_its_time() -> None:
    bench = with_a_tree()
    bench.units.units["nginx.service"][1] = "odd"
    late = Captured(result="failed", reason="time")
    assert bench.do("baseline", paths={}, timeout_s=2) == late
    assert (len(bench.asked), bench.limit.rested) == (1, [2])
    bench.each = lambda _: setattr(bench.limit.clock, "now", bench.limit.clock.now + 1)
    assert bench.do("baseline", paths={}, timeout_s=7) == late
    assert len(bench.asked) == 1 + 3
    # Also one that is whole, when its time is over by then.
    bench.units.units["nginx.service"][1] = "active"
    assert bench.do("baseline", paths={}, timeout_s=1) == late
    assert bench.do("baseline", paths={}, timeout_s=2).result == "captured"


def test_what_another_try_would_find_again_is_read_once() -> None:
    bench = with_a_tree()
    bench.within.write("/srv/app/a\nb", b"")
    none = Captured(result="failed", reason="name_not_text")
    assert bench.do("baseline", paths={"web": ["/srv/app"]}) == none
    assert bench.limit.rested == []
    bench = with_a_tree()
    bench.within.nodes["/srv/app/sub/link"].content = b"\xff"
    assert bench.do("baseline", paths={"web": ["/srv/app"]}) == none


def test_a_node_that_incus_does_not_reach_has_no_baseline() -> None:
    bench = with_a_tree()
    client(bench.fake, targets.PROJECT).stop(targets.INSTANCES["web"], force=True)
    said = bench.do("baseline", paths={"web": ["/srv/app"]})
    assert said == Captured(result="failed", reason="incus_error")
    assert bench.limit.rested == [2, 2]


def test_a_baseline_has_a_size_it_may_not_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = with_a_tree()
    assert bench.do("baseline", paths={"web": ["/srv/app"]}).result == "captured"
    size = len(bench.left.outputs[0])
    monkeypatch.setattr(baseline, "MOST", size)
    assert bench.do("baseline", paths={"web": ["/srv/app"]}).result == "captured"
    monkeypatch.setattr(baseline, "MOST", size - 1)
    large = Captured(result="failed", reason="too_large")
    assert bench.do("baseline", paths={"web": ["/srv/app"]}) == large
    assert bench.left.outputs == [] and bench.limit.rested == []


def test_a_run_with_a_component_has_no_baseline() -> None:
    bench = with_a_tree()
    said = bench.do("baseline", paths={}, run=bench.run(components=["load"]))
    assert said == Captured(result="failed", reason="component_not_measured")
    assert bench.asked == []


# What decides the run


def test_the_last_check_asks_once_and_waits_first() -> None:
    bench = Bench()
    said = bench.do("final", probes=[TRIP, unit(), SITE], settle_s=30, timeout_s=300)
    assert (said.result, bench.limit.rested, bench.asked) == ("passed", [30], [*ONE, *SENT])
    assert [(entry.index, entry.passed) for entry in said.probes] == [
        (0, True),
        (1, True),
        (2, True),
    ]
    (rows,) = bench.left.rounds
    assert {(row.phase, row.round, row.attempt, row.counted) for row in rows} == {
        ("final", 1, 1, True)
    }
    assert said.at.monotonic_ns >= rows[-1].started_ns


def test_what_failed_is_never_asked_again_and_ends_no_probe_after_it() -> None:
    bench = Bench()
    bench.status = 503
    said = bench.do("final", probes=[SITE, unit()], timeout_s=140)
    assert (said.result, bench.asked, bench.limit.rested) == ("failed", ONE, [0])
    assert [entry.passed for entry in said.probes] == [False, True]


def test_only_what_could_not_be_measured_is_asked_again() -> None:
    bench = Bench()
    bench.status = 503
    state = bench.units.units["nginx.service"]
    state[1] = "odd"

    def each(_: str) -> None:
        bench.status = 200
        state[1] = "odd" if len(bench.asked) < 4 else "active"

    bench.each = each
    said = bench.do("final", probes=[SITE, unit()], timeout_s=140)
    assert (said.result, bench.asked) == ("passed", [ONE[0], *ONE[1:] * 3])
    assert bench.limit.rested == [0, 2, 2]
    assert [[(row.probe, row.attempt) for row in rows] for rows in bench.left.rounds] == [
        [("http_get", 1), ("unit_state", 1)],
        [("unit_state", 2)],
        [("unit_state", 3)],
    ]


@pytest.mark.parametrize("status", [200, 503])
def test_what_cannot_be_measured_three_times_leaves_the_run_undecided(status: int) -> None:
    bench = Bench()
    bench.units.units["nginx.service"][1] = "odd"
    bench.each = lambda _: setattr(bench, "status", status)
    said = bench.do("final", probes=[SITE, unit()], timeout_s=140)
    assert (said.result, len(bench.left.rounds)) == ("not_measured", 3)
    assert [(entry.passed, entry.reason) for entry in said.probes] == [
        (status == 200, None),
        (None, "unexpected_output"),
    ]


def test_a_time_that_a_slow_target_could_use_up_is_none() -> None:
    # A unit's question takes 12 seconds at most, three times, with two rests of two between;
    # that the node runs no command at all is known 76 seconds later, and is an answer.
    bench = Bench()
    for more in ({"timeout_s": 115}, {"timeout_s": 125, "settle_s": 10}):
        with pytest.raises(Refused, match=r"^time_too_short$"):
            bench.do("final", probes=[unit()], **more)
    assert bench.asked == [] and bench.limit.rested == []
    assert bench.do("final", probes=[unit()], timeout_s=126, settle_s=10).result == "passed"
    with pytest.raises(Refused, match=r"^time_too_short$"):
        bench.do("collateral", probes=[unit()], timeout_s=115)


def test_what_was_damaged_is_seen_beside_what_was_captured() -> None:
    bench = with_a_tree()
    integrity = {"probe": "integrity", "params": {"node": "web", "paths": ["/srv/app"]}}
    bench.do("baseline", paths={"web": ["/srv/app"]})
    asked = {"baseline": json.loads(bench.left.outputs[0]), "probes": [integrity]}
    said = bench.do("collateral", **asked, timeout_s=340)
    assert said.result == "passed" and bench.left.rounds[0][0].phase == "collateral"
    bench.within.write("/srv/app/app.conf", b"workers = 3\n", mode=0o640)
    said = bench.do("collateral", **asked, timeout_s=340)
    assert said.result == "failed" and said.probes[0].facts["changed"] == 1


def test_the_stop_is_no_answer_of_the_last_checks_either() -> None:
    bench = Bench()
    bench.units.units["nginx.service"][1] = "odd"
    bench.each = lambda _: bench.limit.stop.set()
    with pytest.raises(NoResult, match=r"^internal_error$"):
        bench.do("final", probes=[unit()], timeout_s=120)
    assert len(bench.asked) == 1


def test_a_node_that_runs_nothing_any_more_has_failed_every_probe_within_the_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench = Bench()

    def hangs(self: Any, name: str, *_: Any, **more: Any) -> Any:
        # Each command is waited for to the last second, in a node that never says its end.
        bench.limit.clock.now += more["wait"]
        if name == targets.INSTANCES["web"]:
            raise incus.OperationTimeout("x", {})
        return incus.Capped(0, incus.Output(b"", 0), incus.Output(b"", 0), 0.1)

    monkeypatch.setattr(incus.Incus, "exec_capped", hangs)
    units = [unit(), unit("cron.service"), unit("ssh.service")]
    least = 3 * 3 * 12 + 3 * 76 + 4
    with pytest.raises(Refused, match=r"^time_too_short$"):
        bench.do("final", probes=units, timeout_s=least - 1)
    said = bench.do("final", probes=units, timeout_s=least)
    assert said.result == "failed"
    assert [dict(entry.facts) for entry in said.probes] == [{"runs_no_command": 1}] * 3
