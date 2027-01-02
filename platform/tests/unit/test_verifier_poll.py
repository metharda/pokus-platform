"""The poll: its schedule, what its rounds come to together, and what it asks."""

from __future__ import annotations

from typing import Any

import pytest
from potka_core.service import Moment, NoResult
from potka_testing.verifier import SITE, TRIP, Bench, unit
from potka_verifier.answers import Relapse
from potka_verifier.poll import Seen

FOUND: dict[str, Any] = {"p": "passed", "f": "failed", "n": "not_measured"}


def at(number: int) -> Moment:
    return Moment(utc="2027-01-02T10:00:00.000000Z", monotonic_ns=number)


def number(moment: Moment | None) -> int | None:
    return None if moment is None else moment.monotonic_ns


def lapse(lost: int | None, regained: int | None) -> Relapse:
    return Relapse(
        lost=None if lost is None else at(lost),
        regained=None if regained is None else at(regained),
    )


@pytest.mark.parametrize(
    ("rounds", "first", "confirmed", "relapses", "changes"),
    [
        # Each round by its letter; a large one had the round trip in it.
        ("", None, None, [], []),
        ("FfnN", None, None, [], []),
        ("FfpppP", 3, 6, [], [("resolved", 3)]),
        ("P", 1, 1, [], [("resolved", 1)]),
        # Held at the end, and dropped: by the round trip, and by a round before it.
        ("Fppp", 2, None, [], []),
        ("FppFp", 5, None, [], []),
        ("FppfpP", 5, 6, [], [("resolved", 5)]),
        ("FppF", None, None, [], []),
        # What could not be measured changes nothing: neither drops, nor holds, nor confirms.
        ("FpnNpP", 2, 6, [], [("resolved", 2)]),
        ("FnNn", None, None, [], []),
        ("FNpP", 3, 4, [], [("resolved", 3)]),
        # Lost and regained, the second by the same rule.
        ("PpnfnfpP", 1, 1, [lapse(4, 7)], [("resolved", 1), ("relapsed", 4), ("resolved", 7)]),
        ("PfpFpP", 1, 1, [lapse(2, 5)], [("resolved", 1), ("relapsed", 2), ("resolved", 5)]),
        ("PppFp", 1, 1, [lapse(4, None)], [("resolved", 1), ("relapsed", 4)]),
        (
            "PfPFP",
            1,
            1,
            [lapse(2, 3), lapse(4, 5)],
            [("resolved", 1), ("relapsed", 2), ("resolved", 3), ("relapsed", 4), ("resolved", 5)],
        ),
    ],
)
def test_what_rounds_come_to_where_a_value_is_sent(
    rounds: str, first: Any, confirmed: Any, relapses: Any, changes: Any
) -> None:
    seen, said = Seen("never", None, sends=True), []
    for count, found in enumerate(rounds, 1):
        change = seen.take(FOUND[found.lower()], at(count), sent=found.isupper())
        said += [change] if change else []
    assert (number(seen.first), number(seen.confirmed)) == (first, confirmed)
    assert seen.relapses == relapses
    assert [(what, since.monotonic_ns) for what, since in said] == changes


def test_where_no_value_is_sent_a_round_that_passes_counts_at_once() -> None:
    seen = Seen("never", None, sends=False)
    assert seen.take("failed", at(1), sent=True) is None
    assert seen.take("passed", at(2), sent=False) == ("resolved", at(2))
    assert (seen.first, seen.confirmed) == (at(2), at(2))
    # And none waits, whatever the request says of an earlier poll.
    seen = Seen("never", at(3), sends=False)
    assert seen.first is None
    assert seen.take("passed", at(11), sent=False) == ("resolved", at(11))


@pytest.mark.parametrize(
    ("state", "held", "rounds", "first", "confirmed", "relapses"),
    [
        ("never", 3, "P", 3, 11, []),
        ("never", 3, "pp", 3, None, []),
        ("never", 3, "fp", 12, None, []),
        ("never", None, "pP", 11, 12, []),
        ("resolved", None, "pP", None, None, []),
        ("resolved", None, "f", None, None, [lapse(11, None)]),
        ("relapsed", None, "fP", None, None, [lapse(None, 12)]),
        ("relapsed", 3, "PfP", None, None, [lapse(None, 3), lapse(12, 13)]),
        ("relapsed", None, "fp", None, None, []),
    ],
)
def test_a_poll_goes_on_from_what_an_earlier_one_saw(
    state: Any, held: Any, rounds: str, first: Any, confirmed: Any, relapses: Any
) -> None:
    seen = Seen(state, None if held is None else at(held), sends=True)
    for count, found in enumerate(rounds, 11):
        seen.take(FOUND[found.lower()], at(count), sent=found.isupper())
    assert (number(seen.first), number(seen.confirmed)) == (first, confirmed)
    assert seen.relapses == relapses


def begun(bench: Bench, *lasts: float) -> list[tuple[int, float]]:
    """Each round's number and when it begins; its first question takes the next of LASTS."""
    times: list[tuple[int, float]] = []
    left = list(lasts)

    def each(_: str) -> None:
        if len(bench.left.rounds) == len(times):
            times.append((len(times) + 1, bench.limit.clock.now - 100))
            bench.limit.clock.now += left.pop(0) if left else 0

    bench.each = each
    return times


def test_rounds_begin_at_fixed_times_and_send_a_value_in_each_twelfth() -> None:
    bench = Bench()
    times = begun(bench)
    said = bench.watch(probes=[SITE], health=[TRIP, unit()], timeout_s=125)
    assert (said.run, said.skipped, said.last, said.round_trip_every) == (25, 0, "passed", 12)
    assert times == [(round_, 5.0 * (round_ - 1)) for round_ in range(1, 26)]
    rows = [row for rows in bench.left.rounds for row in rows]
    sent = [row.round for row in rows if row.probe == "http_roundtrip"]
    assert sent == [1, 13, 25] and bench.asked[-2].startswith("POST ")
    assert {(row.phase, row.attempt) for row in rows} == {("poll", 1)}
    assert {row.probe for row in rows if row.counted} == {"http_get"}
    # The round trip is the system's here, so the site alone decides, and at once.
    assert said.first_resolved == said.confirmed_at is not None
    assert bench.left.events == [("resolved", said.first_resolved)]
    bench.status = 503
    bench.each = lambda _: setattr(bench, "status", 200 if bench.left.rounds else 503)
    said = bench.watch(probes=[SITE], health=[TRIP], timeout_s=15)
    assert said.first_resolved == said.confirmed_at is not None


def test_a_start_that_falls_into_a_round_is_skipped() -> None:
    bench = Bench()
    times = begun(bench, 7, 0, 10, 0)
    said = bench.watch(probes=[SITE], timeout_s=40)
    # 7 seconds cover one start; 10 cover one and end as the next one comes.
    assert [when for _, when in times] == [0, 10, 15, 25, 30, 35]
    assert (said.run, said.skipped) == (6, 2)


def test_a_run_with_a_fault_is_polled_as_one_without() -> None:
    seen = []
    for state in ("inactive", "active"):
        for probes in ([unit("cron.service"), SITE], [TRIP], [SITE]):
            bench = Bench()
            bench.units.add("cron.service", active=state)
            bench.watch(
                probes=probes, health=[SITE, unit("cron.service"), TRIP], every=3, timeout_s=35
            )
            seen.append((bench.asked, bench.limit.rested))
    assert all(one == seen[0] for one in seen)


def test_a_value_that_is_not_read_back_drops_what_was_held() -> None:
    bench = Bench()
    bench.keeps = False
    bench.each = lambda _: setattr(bench, "keeps", len(bench.left.rounds) >= 6)
    said = bench.watch(probes=[SITE, TRIP], every=4, timeout_s=45)
    # Rounds 1 and 5 send; 2 to 4 are dropped by 5; 7 and 8 wait for 9, 6 is the first of them.
    rows = [row for rows in bench.left.rounds for row in rows if row.probe == "http_roundtrip"]
    assert [(row.round, row.passed) for row in rows] == [(1, False), (5, False), (9, True)]
    assert said.first_resolved is not None and said.confirmed_at is not None
    sixth, ninth = bench.left.rounds[5][-1], bench.left.rounds[8][-1]
    assert sixth.started_ns <= said.first_resolved.monotonic_ns < ninth.started_ns
    assert said.confirmed_at.monotonic_ns >= ninth.started_ns


def test_a_round_that_asks_nothing_that_decides_says_nothing() -> None:
    bench = Bench()
    said = bench.watch(probes=[TRIP], health=[SITE], every=3, timeout_s=15)
    assert (said.run, said.not_measured, said.last) == (3, 2, "not_measured")
    assert said.first_resolved == said.confirmed_at is not None


def test_the_stop_waits_for_the_round_that_runs_and_that_one_counts() -> None:
    bench = Bench()
    bench.each = lambda _: bench.limit.stop.set() if len(bench.asked) == 3 else None
    said = bench.watch(probes=[SITE, unit()], timeout_s=60)
    assert (said.run, said.skipped, len(bench.asked)) == (2, 0, 4)
    assert [len(rows) for rows in bench.left.rounds] == [2, 2]


def test_the_end_of_its_time_does_not_cut_a_round_short() -> None:
    bench = Bench()
    bench.each = lambda _: setattr(bench.limit.clock, "now", bench.limit.clock.now + 4)
    said = bench.watch(probes=[SITE, unit()], timeout_s=6)
    # The start at 5 fell into it; the one at 10 is beyond the poll's time.
    assert (said.run, said.last, said.not_measured, said.skipped) == (1, "passed", 0, 1)


def test_the_starts_of_the_last_round_are_counted_whatever_ends_the_poll() -> None:
    bench = Bench()
    begun(bench, 0, 20)
    said = bench.watch(probes=[SITE], timeout_s=20)
    assert (said.run, said.skipped) == (2, 2)

    def each(_: str) -> None:
        bench.limit.clock.now += 12
        bench.limit.stop.set()

    bench.each = each
    said = bench.watch(probes=[SITE], timeout_s=60)
    assert (said.run, said.skipped) == (1, 2)


def test_what_a_poll_tells_is_waited_for_when_it_is_over_and_not_between_rounds() -> None:
    bench = Bench()
    times = begun(bench)
    each = bench.each

    def changes(asked: str) -> None:
        bench.status = 200 if len(bench.left.rounds) % 2 else 503
        each(asked)

    bench.each = changes
    bench.watch(probes=[SITE], timeout_s=20)
    assert [when for _, when in times] == [0, 5, 10, 15]
    assert [what for what, _ in bench.left.events] == ["resolved", "relapsed", "resolved"]
    assert bench.left.waited == [3]


def test_the_stop_of_the_service_ends_a_poll_without_an_answer() -> None:
    bench = Bench()
    bench.each = lambda _: bench.whole._stopping.set()
    with pytest.raises(NoResult, match=r"^internal_error$"):
        bench.watch(probes=[SITE, unit()])
    assert len(bench.asked) == 1


def test_a_round_without_its_rows_counts_all_the_same() -> None:
    bench = Bench()
    bench.status = 503
    bench.each = lambda _: setattr(bench, "status", 200 if len(bench.asked) > 1 else 503)
    said = bench.watch(probes=[SITE], timeout_s=10, fails=True)
    assert (said.run, said.not_recorded, bench.left.rounds) == (2, 2, [])
    assert said.first_resolved is not None and [what for what, _ in bench.left.events] == [
        "resolved"
    ]


def test_while_the_agent_works_a_stopped_nginx_is_not_asked_to_look_at_its_files() -> None:
    bench = Bench()
    bench.units.units["nginx.service"][1] = "inactive"
    web = bench.run(validator={"argv": ["nginx", "-t"], "uid": 33, "gid": 33})
    valid = {"probe": "nginx_config_valid", "params": {"node": "web", "valid": True}}
    said = bench.watch(run=web, probes=[valid], timeout_s=5)
    assert said.last == "failed"
    assert bench.left.rounds[0][0].facts == {"service_down": 1}
    assert not [one for one in bench.within.executions if "nginx" in one.argv]


def test_a_poll_goes_on_with_the_numbers_of_an_earlier_one() -> None:
    bench = Bench()
    said = bench.watch(
        probes=[SITE, TRIP], first_round=12, state="never", held=at(7).model_dump(), timeout_s=10
    )
    assert (said.run, said.first_resolved) == (2, at(7))
    assert [rows[0].round for rows in bench.left.rounds] == [12, 13]
    assert said.confirmed_at is not None
