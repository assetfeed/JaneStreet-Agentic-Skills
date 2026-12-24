#!/usr/bin/env python3
"""Generate each fictional scenario, analyze it and compare with the known answers in expected.json.

  python run_examples.py                 all scenarios plus unit checks
  python run_examples.py --stress 40     also run 40 seeds of no_link and chatter_leads
  python run_examples.py --out DIR       also write the generated CSVs under DIR

Prints PASS/FAIL per check and exits 1 if any check fails. Standard library only.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any

import lead_lag
import synth

HERE = Path(__file__).resolve().parent


class Checker:
    """Collects PASS/FAIL lines."""

    def __init__(self) -> None:
        self.failures = 0

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        if not ok:
            self.failures += 1
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def window_sum(res: dict[str, Any], key: str) -> int:
    """Sum a per-window count over all development windows."""
    return sum(w[key] for w in res["windows"])


# ---------------------------------------------------------------- unit checks

def unit_checks(chk: Checker) -> None:
    """Hand-made cases for the point-in-time and null-handling rules."""
    d0 = date(2024, 3, 1)
    vint = [{"date": d0, "count": 10, "first_seen": d0}, {"date": d0, "count": 14, "first_seen": d0 + timedelta(days=3)}]
    # A date-only first_seen is usable only from the next bar, so a revision first seen on d0+3 counts from d0+4.
    chk.check("pit_view: nothing visible before the first vintage", lead_lag.pit_view(vint, d0 - timedelta(days=1)) == {})
    chk.check("pit_view: a date-only first_seen is not visible on its own day (usable from the next bar)",
              lead_lag.pit_view(vint, d0) == {} and lead_lag.pit_view(vint, d0 + timedelta(days=1)) == {d0: 10})
    chk.check("pit_view: first vintage until the revision is seen",
              lead_lag.pit_view(vint, d0 + timedelta(days=3)) == {d0: 10})
    chk.check("pit_view: revised value once seen", lead_lag.pit_view(vint, d0 + timedelta(days=4)) == {d0: 14})

    # A revision seen after the evaluation time must not leak into the baseline.
    rows = [{"date": d0 + timedelta(days=i), "count": 10, "first_seen": d0 + timedelta(days=i)} for i in range(25)]
    rows.append({"date": d0, "count": 500, "first_seen": d0 + timedelta(days=40)})
    idx = lead_lag.VintageIndex(rows)
    day = d0 + timedelta(days=25)
    early = lead_lag.baseline_stats(idx, day, day, None)
    on_day = lead_lag.baseline_stats(idx, day, d0 + timedelta(days=40), None)  # seen that day, date only: not yet usable
    late = lead_lag.baseline_stats(idx, day, d0 + timedelta(days=41), None)
    chk.check("baseline ignores a revision first seen later", abs(early[0] - math.log1p(10)) < 1e-12 and early[2] == 25,
              f"mean {early[0]:.4f}, n {early[2]}")
    chk.check("baseline ignores a date-only revision on the day it is first seen", on_day == early)
    chk.check("baseline uses the revision from the next bar after its first_seen", late[0] > early[0] + 0.1)

    # Null days are unknown, not zero: 30% nulls leave mean, std and z identical to the compact series.
    values = [10, 14] * 10
    compact = [{"date": d0 + timedelta(days=i), "count": v, "first_seen": d0 + timedelta(days=i)}
               for i, v in enumerate(values)]
    gappy, it = [], iter(values)
    for i in range(29):
        v = None if i % 3 == 2 else next(it)
        gappy.append({"date": d0 + timedelta(days=i), "count": v, "first_seen": d0 + timedelta(days=i)})
    m1, s1, n1 = lead_lag.baseline_stats(lead_lag.VintageIndex(compact), d0 + timedelta(days=20), date(2030, 1, 1), None)
    m2, s2, n2 = lead_lag.baseline_stats(lead_lag.VintageIndex(gappy), d0 + timedelta(days=29), date(2030, 1, 1), None)
    expected_mean = (math.log1p(10) + math.log1p(14)) / 2
    chk.check("null days: same mean/std/count as the compact series",
              abs(m1 - m2) < 1e-12 and abs(s1 - s2) < 1e-12 and n1 == n2 == 20 and abs(m1 - expected_mean) < 1e-12,
              f"mean {m2:.4f}, n {n2}")
    chk.check("null days: identical z-score", lead_lag.chatter_z(30, m1, s1) == lead_lag.chatter_z(30, m2, s2))
    zero_filled_mean = sum(math.log1p(r["count"] or 0) for r in gappy) / len(gappy)
    chk.check("null days: zero-filling would change the baseline", abs(zero_filled_mean - m2) > 0.5,
              f"zero-filled mean {zero_filled_mean:.3f} vs {m2:.3f}")

    start = d0 + timedelta(days=10)
    _, _, n_start = lead_lag.baseline_stats(lead_lag.VintageIndex(compact), d0 + timedelta(days=20), date(2030, 1, 1), start)
    chk.check("tracking_start: earlier days are excluded, not zeroed", n_start == 10, f"n {n_start}")

    pairs = lead_lag.match_episodes([10, 30, 50], [8, 30, 53, 70], 3)
    chk.check("match_episodes: one-to-one, smallest |lag| first", pairs == [(1, 1), (0, 0), (2, 2)], str(pairs))
    chk.check("sign test: 5 vs 0 is 0.0625, 3 vs 3 is 1",
              abs(lead_lag.sign_test_p(5, 0) - 0.0625) < 1e-12 and lead_lag.sign_test_p(3, 3) == 1.0)
    chk.check("episodes: gap of 3 bars starts a new episode", lead_lag.episode_onsets([5, 6, 8, 11, 12], 2) == [5, 11])


def input_checks(chk: Checker, seed: int) -> None:
    """Missing first_seen is refused; assumed lag is labelled approximate; CSV round trip keeps nulls."""
    chatter, prices, _ = synth.generate("chatter_leads", seed)
    bare = [{"date": r["date"], "count": r["count"], "first_seen": None} for r in chatter]
    try:
        lead_lag.analyze(bare, prices)
        refused = False
    except lead_lag.InputError:
        refused = True
    chk.check("no first_seen column: refused without --assume-lag-days", refused)
    approx = lead_lag.analyze(bare, prices, assume_lag_days=0)
    chk.check("assumed lag: mode is approximate_pit and says so", approx["mode"] == "approximate_pit"
              and any("approximate PIT" in c for c in approx["caveats"]), approx["verdict"])

    chatter, prices, truth = synth.generate("null_gaps", seed)
    with tempfile.TemporaryDirectory() as tmp:
        folder = synth.write_scenario(Path(tmp), chatter, prices, truth)
        back = lead_lag.load_chatter(str(folder / "chatter.csv"))
        same = lead_lag.analyze(back, lead_lag.load_prices(str(folder / "prices.csv")))
    direct = lead_lag.analyze(chatter, prices)
    chk.check("CSV round trip keeps nulls as null and gives the same verdict",
              sum(r["count"] is None for r in back) == sum(r["count"] is None for r in chatter)
              and same["verdict"] == direct["verdict"] and same["windows"] == direct["windows"])


def _rejects(fn: Any) -> bool:
    """True if fn() raises InputError (any other outcome, including another exception, is False)."""
    try:
        fn()
    except lead_lag.InputError:
        return True
    except Exception:  # noqa: BLE001 - a crash is not a clear input error
        return False
    return False


def review_checks(chk: Checker, seed: int) -> None:
    """Regression checks for input validation, edge censoring, point-in-time coverage and the adapter."""
    chatter, prices, _ = synth.generate("chatter_leads", seed)

    with tempfile.TemporaryDirectory() as tmp:
        for bad in ("nan", "inf", "-inf"):
            path = Path(tmp) / "prices.csv"
            path.write_text(f"date,close\n2024-01-01,{bad}\n2024-01-02,10\n", encoding="utf-8")
            chk.check(f"load_prices: close '{bad}' is rejected with a clear error",
                      _rejects(lambda: lead_lag.load_prices(str(path))))
    for bad in (math.nan, math.inf, -math.inf):
        broken = [dict(r) for r in prices]
        broken[50]["close"] = bad
        chk.check(f"analyze: non-finite close {bad} is rejected with InputError",
                  _rejects(lambda: lead_lag.analyze(chatter, broken)))

    # Segment 0..99, window 5: price onset 4 is cut by the start edge. It must not take chatter onset 8
    # away from the fully observed price onset 13.
    seg, window = lead_lag.Segment(0, 99), 5
    stats = lead_lag.evaluate_window([4, 13], [8], seg, window, lambda b, w: 1.0, None)
    chk.check("edge censoring: a censored price onset does not take the partner of an observed one",
              stats["matched"] == 1 and stats["miss"] == 0 and stats["n_price_ep"] == 1,
              f"matched {stats['matched']}, miss {stats['miss']}, n_price_ep {stats['n_price_ep']}")
    stats = lead_lag.evaluate_window([6], [4, 9], seg, window, lambda b, w: 1.0, None)
    chk.check("edge censoring: a censored chatter onset does not take the partner of an observed one",
              stats["matched"] == 1 and stats["false_alarm"] == 0 and stats["n_chatter_ep"] == 1,
              f"matched {stats['matched']}, false_alarm {stats['false_alarm']}")
    chk.check("edge censoring: _count_valid_pairs filters before matching",
              lead_lag._count_valid_pairs([4, 13], [8], seg, window) == 1)

    bare = [{"date": r["date"], "count": r["count"], "first_seen": None} for r in chatter]
    chk.check("assume_lag_days: negative lag is rejected", _rejects(lambda: lead_lag.analyze(bare, prices, assume_lag_days=-3)))
    chk.check("assume_lag_days: zero is still allowed",
              lead_lag.analyze(bare, prices, assume_lag_days=0)["mode"] == "approximate_pit")

    # Every day is null when first seen and backfilled 40 days later: at the time of each price episode
    # the chatter around it was unknown, so no episode may be called a miss.
    backfilled = []
    for r in chatter:
        backfilled.append({"date": r["date"], "count": None, "first_seen": r["date"]})
        backfilled.append({"date": r["date"], "count": r["count"], "first_seen": r["date"] + timedelta(days=40)})
    res = lead_lag.analyze(backfilled, prices)
    miss, inc = window_sum(res, "miss"), window_sum(res, "inconclusive")
    chk.check("coverage uses data visible at the time: later backfill does not turn unknown into a miss",
              miss == 0 and inc > 0, f"miss {miss}, inconclusive {inc}")

    tie_checks(chk)
    availability_checks(chk)
    bar_version_checks(chk)
    parameter_checks(chk, chatter, prices)
    duplicate_price_checks(chk, chatter, prices)
    contradiction_checks(chk)
    adapter_checks(chk)


def tie_checks(chk: Checker) -> None:
    """Equal-distance partners are ambiguous: the sign of the lag must not decide the direction."""
    seg, window = lead_lag.Segment(0, 99), 5
    free = lambda b, w: 1.0  # noqa: E731 - full coverage, irrelevant here

    def counts(price_on: list[int], chat_on: list[int]) -> tuple[int, int, int, int, int, int]:
        s = lead_lag.evaluate_window(price_on, chat_on, seg, window, free, None)
        return (s["matched"], s["ambiguous"], s["chatter_first"], s["price_first"], s["false_alarm"], s["miss"])

    # One price onset, chatter 2 bars before and 2 bars after: one match, direction not counted, one false alarm.
    chk.check("ties: chatter at -2 and +2 around a price onset is matched but ambiguous, not chatter_first",
              counts([40], [38, 42]) == (1, 1, 0, 0, 1, 0), str(counts([40], [38, 42])))
    # Mirror image in time (x -> 99 - x): the result must be identical, so the code has no direction preference.
    chk.check("ties: the time-reversed case gives the same counts",
              counts([59], [57, 61]) == counts([40], [38, 42]))
    # Same with the roles swapped: one chatter onset, price onsets 2 bars before and after.
    chk.check("ties: one chatter onset between two price onsets 2 bars away is ambiguous too",
              counts([38, 42], [40]) == (1, 1, 0, 0, 0, 1), str(counts([38, 42], [40])))
    chk.check("ties: reversing that case gives the same counts", counts([57, 61], [59]) == counts([38, 42], [40]))
    # A chain of equal distances (price 10 and 14 both 2 away from chatter 12; price 10 also 2 from chatter 8).
    # Only one maximum matching exists (10-8 and 14-12), so both pairs are determined, not ambiguous.
    flagged = lead_lag.match_episodes_flagged([10, 14], [8, 12], 5)
    chk.check("ties: a chain whose only maximum matching is 10-8, 14-12 has no ambiguous pair",
              sorted(flagged) == [(0, 0, False), (1, 1, False)], str(flagged))
    # Different distances are not a tie: the nearer partner wins and keeps its direction.
    chk.check("ties: unequal distances (2 vs 3) are not ambiguous", counts([40], [38, 43]) == (1, 0, 1, 0, 1, 0),
              str(counts([40], [38, 43])))
    chk.check("ties: a lone match keeps its direction",
              counts([40], [43]) == (1, 0, 0, 1, 0, 0) and counts([40], [40]) == (1, 0, 0, 0, 0, 0))
    chk.check("ties: match_episodes keeps returning plain (price, chatter) pairs",
              lead_lag.match_episodes([40], [38, 42], 5) == [(0, 0)])

    # Price 40 and 44 both reach chatter 42, and chatter 49 can only pair with price 44. Matching 44-42 would
    # strand 40 and 49, so the only maximum matching is 40-42, 44-49: both pairs are determined and keep their
    # direction (lags +2 and +5, price first). Nothing is arbitrary here, so nothing is flagged.
    # Counts are (matched, ambiguous, chatter_first, price_first, false_alarm, miss).
    chk.check("forced pairs: price [40, 44], chatter [42, 49] has one maximum matching, directions counted",
              counts([40, 44], [42, 49]) == (2, 0, 0, 2, 0, 0), str(counts([40, 44], [42, 49])))
    # Mirror in time (x -> 99 - x): price [55, 59], chatter [50, 57]. Chatter now comes first.
    chk.check("forced pairs: the time-mirrored case [55, 59] / [50, 57] swaps the two directions",
              counts([55, 59], [50, 57]) == (2, 0, 2, 0, 0, 0), str(counts([55, 59], [50, 57])))
    # The same shape on the chatter side: chatter 38 and 42 both reach price 40, price 46 can only use 42.
    chk.check("forced pairs: price [40, 46], chatter [38, 42] is forced as well",
              counts([40, 46], [38, 42]) == (2, 0, 2, 0, 0, 0), str(counts([40, 46], [38, 42])))
    chk.check("forced pairs: and its mirror (price [53, 59], chatter [57, 61]) swaps the directions",
              counts([53, 59], [57, 61]) == (2, 0, 0, 2, 0, 0), str(counts([53, 59], [57, 61])))
    # A later pair that shares no onset with the tie keeps its direction: price 60 / chatter 63 is price_first.
    chk.check("ties: an unrelated later pair keeps its direction",
              counts([40, 60], [38, 42, 63]) == (2, 1, 0, 1, 1, 0), str(counts([40, 60], [38, 42, 63])))
    # Two maximum matchings of equal total distance (40-42, 41-43 and 40-43, 41-42): neither is preferred.
    chk.check("ties: price [40, 41], chatter [42, 43] has two equally good matchings, both pairs ambiguous",
              counts([40, 41], [42, 43]) == (2, 2, 0, 0, 0, 0), str(counts([40, 41], [42, 43])))
    chk.check("ties: and its mirror, price [58, 59], chatter [56, 57], gives the same",
              counts([58, 59], [56, 57]) == (2, 2, 0, 0, 0, 0), str(counts([58, 59], [56, 57])))

    mirror_checks(chk)
    leftover_checks(chk)


def leftover_checks(chk: Checker) -> None:
    """open_price lists only price onsets that an equally good matching can really leave without a partner."""
    # Price 40 takes chatter 40 in every best matching; 44 and 48 compete for chatter 46 and one of them is left.
    got = lead_lag.match_onsets([40, 44, 48], [40, 46], 4).open_price
    chk.check("open_price: a forced-matched price is not listed among the possible leftovers", got == [(1, 2)], str(got))
    got = lead_lag.match_onsets([51, 55, 59], [53, 59], 4).open_price
    chk.check("open_price: the time-mirrored case [51, 55, 59] / [53, 59] lists the other two", got == [(0, 1)], str(got))
    # The forced onset is poorly covered, the two candidates are well covered: the leftover is a miss.
    seg = lead_lag.Segment(0, 99)
    res = lead_lag.evaluate_window([40, 44, 48], [40, 46], seg, 4, lambda b, w: 0.0 if b == 40 else 1.0, None)
    chk.check("open_price: poor coverage of a forced-matched price does not turn a miss into inconclusive",
              (res["miss"], res["inconclusive"]) == (1, 0), str((res["miss"], res["inconclusive"])))
    res = lead_lag.evaluate_window([40, 44, 48], [40, 46], seg, 4, lambda b, w: 0.0 if b == 48 else 1.0, None)
    chk.check("open_price: poor coverage of a real candidate still makes it inconclusive",
              (res["miss"], res["inconclusive"]) == (0, 1), str((res["miss"], res["inconclusive"])))

    # Random small inputs against brute force over every best matching.
    rng, wrong = random.Random(7), []
    for _ in range(300):
        price_on = sorted(rng.sample(range(20), rng.randint(1, 6)))
        chat_on = sorted(rng.sample(range(20), rng.randint(1, 6)))
        window = rng.randint(1, 5)
        edges = {(i, j): abs(c - p) for i, p in enumerate(price_on) for j, c in enumerate(chat_on)
                 if abs(c - p) <= window}
        best = _optimal_matchings(edges) if edges else [frozenset()]
        can_be_left = set()
        for m in best:
            can_be_left |= set(range(len(price_on))) - {i for i, _ in m}
        open_price = lead_lag.match_onsets(price_on, chat_on, window).open_price
        listed = {i for entry in open_price for i in entry}
        if listed != can_be_left or len(open_price) != len(price_on) - len(best[0]):
            wrong.append((price_on, chat_on, window, open_price, sorted(can_be_left)))
    chk.check("open_price: matches brute force on 300 random inputs", not wrong, str(wrong[:2]))


def mirror_checks(chk: Checker) -> None:
    """Matching must not depend on the direction of time: x -> 99 - x gives the same counts, directions swapped."""
    seg = lead_lag.Segment(0, 99)

    def run(price_on: list[int], chat_on: list[int], window: int, cover: dict[int, float] | None = None) -> dict[str, Any]:
        coverage = (lambda b, w: 1.0) if cover is None else (lambda b, w: cover[b])
        return lead_lag.evaluate_window(price_on, chat_on, seg, window, coverage, None)

    def mirror(xs: list[int]) -> list[int]:
        return sorted(99 - x for x in xs)

    def same_when_mirrored(price_on: list[int], chat_on: list[int], window: int,
                           cover: dict[int, float] | None = None) -> bool:
        a = run(price_on, chat_on, window, cover)
        b = run(mirror(price_on), mirror(chat_on), window,
                None if cover is None else {99 - k: v for k, v in cover.items()})
        keys = ("matched", "ambiguous", "simultaneous", "miss", "inconclusive", "false_alarm")
        return all(a[k] == b[k] for k in keys) and a["chatter_first"] == b["price_first"] \
            and a["price_first"] == b["chatter_first"]

    # The case from the review: a greedy pass takes 3 matches one way and only 2 the other way.
    forward = run([40, 42, 46], [41, 44, 49, 50], 4)
    backward = run([53, 57, 59], [49, 50, 55, 58], 4)
    chk.check("mirror: price [40, 42, 46], chatter [41, 44, 49, 50], window 4 gives 3 matches",
              forward["matched"] == 3 and forward["false_alarm"] == 1 and forward["price_first"] == 3, str(forward["matched"]))
    chk.check("mirror: the same series reflected around 99 (price [53, 57, 59], chatter [49, 50, 55, 58]) gives 3 too",
              backward["matched"] == 3 and backward["false_alarm"] == 1 and backward["chatter_first"] == 3,
              str(backward["matched"]))
    chk.check("mirror: the review case counts are identical when mirrored (directions swapped)",
              same_when_mirrored([40, 42, 46], [41, 44, 49, 50], 4))
    chk.check("mirror: unmatched onsets are mirror-invariant too (price [38, 42], chatter [40])",
              same_when_mirrored([38, 42], [40], 5, {38: 1.0, 42: 1.0}))

    # Random small cases against an independent brute force over every matching.
    rng = random.Random(20240601)
    bad_mirror, bad_oracle, bad_total = [], [], []
    for _ in range(300):
        window = rng.randint(1, 6)
        price_on = sorted(rng.sample(range(10, 60), rng.randint(0, 5)))
        chat_on = sorted(rng.sample(range(10, 60), rng.randint(0, 5)))
        cover = {k: rng.choice((0.4, 1.0)) for k in range(100)}
        if not same_when_mirrored(price_on, chat_on, window, cover):
            bad_mirror.append((price_on, chat_on, window))
        edges = {(i, j): abs(c - p) for i, p in enumerate(price_on) for j, c in enumerate(chat_on)
                 if abs(c - p) <= window}
        best = _optimal_matchings(edges)
        flagged = lead_lag.match_episodes_flagged(price_on, chat_on, window)
        got = {(i, j) for i, j, _ in flagged}
        determined = {(i, j) for i, j, amb in flagged if not amb}
        forced = set.intersection(*(set(m) for m in best)) if best else set()
        if len(flagged) != len(best[0]) or got not in best or determined != forced:
            bad_oracle.append((price_on, chat_on, window))
        stats = run(price_on, chat_on, window, cover)
        if stats["matched"] + stats["miss"] + stats["inconclusive"] != len(price_on) \
                or stats["matched"] + stats["false_alarm"] != len(chat_on) \
                or lead_lag._count_valid_pairs(price_on, chat_on, seg, window) != stats["matched"]:
            bad_total.append((price_on, chat_on, window))
    chk.check("mirror: 300 random cases give identical counts forward and reflected", not bad_mirror, str(bad_mirror[:2]))
    chk.check("matching: 300 random cases agree with a brute force (maximum size, least total distance, "
              "a pair is unambiguous only if every optimal matching contains it)", not bad_oracle, str(bad_oracle[:2]))
    chk.check("matching: matched + unmatched add up to the onsets, and the placebo counter agrees with the matcher",
              not bad_total, str(bad_total[:2]))


def _optimal_matchings(edges: dict[tuple[int, int], int]) -> list[frozenset[tuple[int, int]]]:
    """Every matching with the most pairs and, among those, the least total distance (brute force, tiny inputs)."""
    by_price: dict[int, list[int]] = {}
    for i, j in sorted(edges):
        by_price.setdefault(i, []).append(j)
    prices = sorted(by_price)
    found: list[tuple[int, int, frozenset[tuple[int, int]]]] = []

    def walk(k: int, used: frozenset[int], pairs: tuple[tuple[int, int], ...]) -> None:
        if k == len(prices):
            found.append((-len(pairs), sum(edges[e] for e in pairs), frozenset(pairs)))
            return
        walk(k + 1, used, pairs)
        for j in by_price[prices[k]]:
            if j not in used:
                walk(k + 1, used | {j}, pairs + ((prices[k], j),))

    walk(0, frozenset(), ())
    best = min((c, d) for c, d, _ in found)
    return [m for c, d, m in found if (c, d) == best]


def _shock_dataset(spike_seen: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """200 weekday bars with one +12% shock on bar 102 and flat chatter with one spike dated that same bar.

    Every ordinary day is first seen at 09:30 on its own date (before the close). Only the spike's first_seen varies.
    Returns (chatter_rows, price_rows, shock_bar).
    """
    bars: list[date] = []
    day = date(2024, 1, 1)
    while len(bars) < 200:
        if day.weekday() < 5:
            bars.append(day)
        day += timedelta(days=1)
    shock = 102
    close, prices = 100.0, []
    for b, d in enumerate(bars):
        if b:
            close *= math.exp(0.12 if b == shock else (0.005 if b % 2 else -0.005))
        prices.append({"date": d, "close": close})
    chatter = []
    for k in range((bars[-1] - bars[0]).days + 1):
        d = bars[0] + timedelta(days=k)
        seen = spike_seen if d == bars[shock] else datetime.combine(d, dtime(9, 30))
        chatter.append({"date": d, "count": 400 if d == bars[shock] else 10 + k % 3, "first_seen": seen})
    return chatter, prices, shock


def availability_checks(chk: Checker) -> None:
    """One rule for first_seen: date only -> next price bar; with a time -> compared with the bar close."""
    fri = date(2024, 3, 1)   # a Friday
    close = lead_lag.DEFAULT_BAR_CLOSE
    chk.check("available_from: a date-only first_seen is usable from the next day, the close time does not matter",
              lead_lag.available_from(fri, close) == fri + timedelta(days=1)
              and lead_lag.available_from(fri, dtime(23, 59)) == fri + timedelta(days=1))
    chk.check("available_from: a time at or before the close counts for that day, a later one for the next day",
              lead_lag.available_from(datetime(2024, 3, 1, 15, 59), close) == fri
              and lead_lag.available_from(datetime(2024, 3, 1, 16, 0), close) == fri
              and lead_lag.available_from(datetime(2024, 3, 1, 16, 1), close) == fri + timedelta(days=1))
    chk.check("available_from: the bar close is a parameter",
              lead_lag.available_from(datetime(2024, 3, 1, 20, 0), dtime(21, 0)) == fri)
    chk.check("available_from: a timestamp with a UTC offset is refused, not guessed",
              _rejects(lambda: lead_lag.available_from(datetime(2024, 3, 1, 15, 0, tzinfo=timezone.utc), close)))

    # Index level: a value exported after the close of D is not known at D's close, only from the next bar.
    for label, seen in (("date-only", fri), ("20:00 timestamp", datetime(2024, 3, 1, 20, 0))):
        idx = lead_lag.VintageIndex([{"date": fri, "count": 50, "first_seen": seen}])
        chk.check(f"after-close export ({label}): unknown at that day's close, known at the next bar's",
                  idx.value_at(fri, fri) is None and idx.value_at(fri, fri + timedelta(days=1)) == 50
                  and not idx.is_known(fri, fri, None) and idx.is_known(fri, fri + timedelta(days=1), None))
    idx = lead_lag.VintageIndex([{"date": fri, "count": 50, "first_seen": datetime(2024, 3, 1, 15, 30)}])
    chk.check("a timestamp before the close is known at that day's close", idx.value_at(fri, fri) == 50)

    # A Friday after-close export belongs to Monday's bar (Saturday maps to the next bar by date lookup).
    bars = [date(2024, 2, 29), fri, date(2024, 3, 4)]
    ev = [(lead_lag.available_from(datetime(2024, 3, 1, 20, 0)), fri)]
    chk.check("event_bars: a Friday after-close export lands on Monday's bar",
              lead_lag.event_bars(ev, bars) == [2] and lead_lag.event_bars([(fri, fri)], bars) == [1])

    # End to end: spike and shock share a date. Only the first_seen of the spike differs between the runs.
    def outcome(spike_seen: Any, **kw: Any) -> tuple[str, str]:
        chatter, prices, _ = _shock_dataset(spike_seen)
        res = lead_lag.analyze(chatter, prices, **kw)
        c = res["counts"]
        if c["price_episodes"] != 1 or c["chatter_episodes"] != 1:  # the fixture itself is broken
            return (f"fixture: {c}", "")
        seen = {("simultaneous" if w["simultaneous"] else "price_first" if w["price_first"]
                 else "chatter_first" if w["chatter_first"] else "unmatched") for w in res["windows"]}
        return (",".join(sorted(seen)), res["parameters"]["bar_close"])

    shock_day = _shock_dataset(date(2024, 1, 1))[1][102]["date"]
    runs = [
        ("date-only first_seen on the shock day", shock_day, {}, "price_first"),
        ("first_seen 20:00 on the shock day (after the 16:00 close)", datetime.combine(shock_day, dtime(20, 0)), {},
         "price_first"),
        ("first_seen 15:30 on the shock day (before the close)", datetime.combine(shock_day, dtime(15, 30)), {},
         "simultaneous"),
        ("first_seen exactly at the 16:00 close", datetime.combine(shock_day, dtime(16, 0)), {}, "simultaneous"),
        ("first_seen 20:00 with --bar-close 21:00", datetime.combine(shock_day, dtime(20, 0)), {"bar_close": "21:00"},
         "simultaneous"),
    ]
    for label, seen, kw, want in runs:
        got = outcome(seen, **kw)[0]
        chk.check(f"after-close: {label}: the same-day pair is {want} in every window", got == want, f"got {got}")
    chk.check("after-close: the bar close is reported in the parameters",
              outcome(shock_day, bar_close=dtime(15, 0))[1] == "15:00" and outcome(shock_day)[1] == "16:00")

    # An assumed lag is date-only too: lag 0 means usable from the next bar, so the same-day pair is price_first.
    chk.check("assume_lag_days 0 means date-only: usable from the next bar (labelled approximate PIT)",
              lead_lag.analyze([{"date": r["date"], "count": r["count"], "first_seen": None}
                                for r in _shock_dataset(shock_day)[0]], _shock_dataset(shock_day)[1],
                               assume_lag_days=0)["windows"][0]["price_first"] == 1)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "chatter.csv"
        path.write_text("date,count,first_seen\n2024-03-01,10,2024-03-01\n2024-03-01,12,2024-03-01T20:00\n"
                        "2024-03-02,11,2024-03-02 09:30\n", encoding="utf-8")
        rows = lead_lag.load_chatter(str(path))
        chk.check("load_chatter: first_seen may be a date or an exchange-local datetime",
                  [type(r["first_seen"]) for r in rows] == [date, datetime, datetime]
                  and rows[1]["first_seen"] == datetime(2024, 3, 1, 20, 0))
        for bad, why in (("2024-03-01T20:00+00:00", "UTC offset"), ("2024-03-01T20:00Z", "UTC offset (Z)"),
                         ("2024-02-29T20:00", "before the date"), ("yesterday", "not a date")):
            path.write_text(f"date,count,first_seen\n2024-03-01,10,{bad}\n", encoding="utf-8")
            chk.check(f"load_chatter: first_seen {bad!r} is rejected ({why})",
                      _rejects(lambda: lead_lag.load_chatter(str(path))))


def _chatter_events(chatter: list[dict[str, Any]], prices: list[dict[str, Any]]) -> int:
    return lead_lag.analyze(chatter, prices)["counts"]["chatter_events"]


def bar_version_checks(chk: Checker) -> None:
    """An event is judged on the bar that receives it, with the latest version usable at that bar's close."""
    # Several versions of one day inside the same bar: only the last one counts (README: latest version at the close).
    base, prices, shock = _shock_dataset(date(2024, 1, 1))
    spike_day = prices[shock]["date"]
    others = [r for r in base if r["date"] != spike_day]

    def with_versions(*versions: tuple[int, Any]) -> list[dict[str, Any]]:
        return others + [{"date": spike_day, "count": c, "first_seen": seen} for c, seen in versions]

    at = lambda h, m: datetime.combine(spike_day, dtime(h, m))  # noqa: E731 - exchange-local time on the spike day
    chk.check("same bar: 400 at 15:00 then 10 at 15:30 gives no chatter event (the close sees 10)",
              _chatter_events(with_versions((400, at(15, 0)), (10, at(15, 30))), prices) == 0)
    chk.check("same bar: 10 at 15:00 then 400 at 15:30 gives the event (the close sees 400)",
              _chatter_events(with_versions((10, at(15, 0)), (400, at(15, 30))), prices) == 1)
    chk.check("same bar: 400 at 15:00 then 10 at 17:00 (after the close) keeps the event: the revision counts from the next bar",
              _chatter_events(with_versions((400, at(15, 0)), (10, at(17, 0))), prices) == 1)
    chk.check("same bar: the order of the rows in the file does not matter",
              _chatter_events(with_versions((10, at(15, 30)), (400, at(15, 0))), prices) == 0)
    # Two bare dates on the weekend before a Monday bar: both become usable Monday, the later one wins.
    bars = [r["date"] for r in prices]
    friday = next(d for d in bars if d.weekday() == 4 and d > bars[110])
    sat, sun = friday + timedelta(days=1), friday + timedelta(days=2)
    wk = [r for r in others if r["date"] != friday]
    wk += [{"date": friday, "count": 400, "first_seen": sat}, {"date": friday, "count": 10, "first_seen": sun}]
    chk.check("same bar: two weekend exports before one Monday bar: the later one (10) is what the bar sees, no event",
              _chatter_events(wk, prices) == 0)

    # The baseline of an event is taken on the bar that receives it, not on the date the value became available.
    # Friday's spike is a bare date: usable from Saturday, so it lands on Monday's bar. The 60 days before it were
    # null when first seen and were backfilled on Sunday. At Monday's close the backfill is known, at Saturday's not.
    spike_friday = {"date": friday, "count": 400, "first_seen": friday}
    backfilled = []
    for r in others:
        if r["date"] < friday:
            backfilled.append({"date": r["date"], "count": None, "first_seen": r["first_seen"]})
            backfilled.append({"date": r["date"], "count": r["count"], "first_seen": datetime.combine(sun, dtime(9, 0))})
        elif r["date"] != friday:
            backfilled.append(r)
    backfilled.append(spike_friday)
    chk.check("baseline date: a weekend value is judged against the baseline known at the Monday bar that gets it",
              _chatter_events(backfilled, prices) == 1)
    no_baseline = [r for r in others if r["date"] > friday] + [spike_friday]
    chk.check("baseline date: control, with no earlier days at all the spike has no baseline and is not an event",
              _chatter_events(no_baseline, prices) == 0)


def parameter_checks(chk: Checker, chatter: list[dict[str, Any]], prices: list[dict[str, Any]]) -> None:
    """price_z, chatter_z, min_count and merge_gap are validated with errors that name the parameter."""

    def refused(name: str, value: Any) -> bool:
        try:
            lead_lag.analyze(chatter, prices, **{name: value})
        except lead_lag.InputError as exc:
            return name in str(exc)
        except Exception:  # noqa: BLE001 - a crash is not a clear input error
            return False
        return False

    for name in ("price_z", "chatter_z"):
        bad = [0, 0.0, -1.5, math.nan, math.inf, -math.inf, "3", None, True]
        chk.check(f"{name}: zero, negative, NaN, infinite, non-numeric and boolean values are rejected by name",
                  all(refused(name, v) for v in bad), str([v for v in bad if not refused(name, v)]))
    bad = [0, -1, 2.5, "5", None, True]
    chk.check("min_count: zero, negative, fractional, non-numeric and boolean values are rejected by name",
              all(refused("min_count", v) for v in bad), str([v for v in bad if not refused("min_count", v)]))
    bad = [-1, 11, 2.5, "2", None, True]
    chk.check("merge_gap: negative, above the longest window, fractional, non-numeric and boolean are rejected",
              all(refused("merge_gap", v) for v in bad), str([v for v in bad if not refused("merge_gap", v)]))
    bad = ["4pm", "25:00", "", None, 16, True, dtime(16, 0, tzinfo=timezone.utc)]
    chk.check("bar_close: malformed, non-time and offset-carrying values are rejected by name",
              all(refused("bar_close", v) for v in bad), str([v for v in bad if not refused("bar_close", v)]))
    frac = ["16:00:00.5", "16:00:00.000001", dtime(16, 0, 0, 500000), dtime(15, 59, 59, 1)]
    chk.check("bar_close: fractional seconds are rejected by name (the report keeps whole seconds only)",
              all(refused("bar_close", v) for v in frac), str([v for v in frac if not refused("bar_close", v)]))
    chk.check("bar_close: whole seconds are still accepted and reported exactly",
              lead_lag.analyze(chatter, prices, bar_close="16:00:01")["parameters"]["bar_close"] == "16:00:01")
    chk.check("bar_close: HH:MM text and time objects are accepted",
              all(lead_lag.analyze(chatter, prices, bar_close=v)["parameters"]["bar_close"] == want
                  for v, want in (("09:30", "09:30"), (dtime(16, 0), "16:00"), ("16:00:30", "16:00:30"))))
    chk.check("merge_gap: the bound follows the windows (11 is fine with a window of 12)",
              lead_lag.analyze(chatter, prices, windows=(1, 3, 12), merge_gap=11)["parameters"]["merge_gap"] == 11)
    chk.check("parameters: the smallest sensible values are accepted",
              lead_lag.analyze(chatter, prices, price_z=0.5, chatter_z=1, min_count=1, merge_gap=0)
              ["parameters"]["min_count"] == 1)

    with tempfile.TemporaryDirectory() as tmp:
        folder = synth.write_scenario(Path(tmp), chatter, prices, {"scenario": "cli_params"})
        base = ["--chatter", str(folder / "chatter.csv"), "--prices", str(folder / "prices.csv")]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            codes = [lead_lag.main(base + flags) for flags in
                     (["--price-z", "0"], ["--chatter-z", "nan"], ["--min-count", "0"], ["--merge-gap", "-1"])]
        chk.check("CLI: invalid parameters exit with code 2 and an error message",
                  codes == [2, 2, 2, 2] and err.getvalue().count("error:") == 4, f"codes {codes}")
        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()) as out:
            bad_code = lead_lag.main(base + ["--bar-close", "25:00"])
            ok_code = lead_lag.main(base + ["--bar-close", "21:00", "--json"])
        chk.check("CLI: --bar-close is validated and passed through",
                  bad_code == 2 and "bar_close" in err.getvalue() and ok_code == 0
                  and json.loads(out.getvalue())["parameters"]["bar_close"] == "21:00")
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            frac_code = lead_lag.main(base + ["--bar-close", "16:00:00.5"])
        chk.check("CLI: --bar-close with fractional seconds exits with code 2", frac_code == 2)


def duplicate_price_checks(chk: Checker, chatter: list[dict[str, Any]], prices: list[dict[str, Any]]) -> None:
    """A date that appears twice in the daily closes is rejected, in the CSV loader and in analyze()."""
    twice = prices + [{"date": prices[10]["date"], "close": prices[10]["close"] * 1.01}]
    chk.check("analyze: a duplicated price date is rejected with InputError", _rejects(lambda: lead_lag.analyze(chatter, twice)))
    same = prices + [dict(prices[10])]
    chk.check("analyze: an exact duplicate row is rejected too", _rejects(lambda: lead_lag.analyze(chatter, same)))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "prices.csv"
        path.write_text("date,close\n2024-01-02,10\n2024-01-03,11\n2024-01-02,10.5\n", encoding="utf-8")
        try:
            lead_lag.load_prices(str(path))
            msg = ""
        except lead_lag.InputError as exc:
            msg = str(exc)
        chk.check("load_prices: a duplicated date is rejected and the message names the date",
                  "duplicate" in msg and "2024-01-02" in msg, msg)


def contradiction_checks(chk: Checker) -> None:
    """Windows that assert different links contradict each other; a narrow window seeing nothing does not."""
    contradict = lead_lag.windows_contradict
    chk.check("windows: chatter_leads vs price_leads contradict", contradict(["chatter_leads", "price_leads", "inconclusive"]))
    chk.check("windows: chatter_leads vs simultaneous contradict", contradict(["inconclusive", "chatter_leads", "simultaneous"]))
    chk.check("windows: price_leads vs simultaneous contradict", contradict(["price_leads", "simultaneous"]))
    chk.check("windows: one link verdict plus inconclusive is not a contradiction",
              not contradict(["inconclusive", "chatter_leads", "chatter_leads"]) and not contradict(["simultaneous"]))
    chk.check("windows: a lead at a wider window with no_link_visible at a narrower one is not a contradiction "
              "(the narrow window cannot see the lag)",
              not contradict(["no_link_visible", "chatter_leads", "chatter_leads", "inconclusive"])
              and not contradict(["no_link_visible", "inconclusive"]))


def _adapter_snippet() -> str:
    text = (HERE.parent / "references" / "assetfeed-adapter.md").read_text(encoding="utf-8")
    match = re.search(r"```python\n(import argparse.*?)```", text, re.S)
    if match is None:
        raise SystemExit("assetfeed-adapter.md: append snippet not found")
    return match.group(1)


def adapter_checks(chk: Checker) -> None:
    """The documented append snippet: UTC pull day filters the open day, the exchange-local time stamps first_seen."""
    series = [{"date": d, "value": v} for d, v in
              (("2026-01-03", 10), ("2026-01-04", None), ("2026-01-05", 12), ("2026-01-06", 14))]
    payload = json.dumps({"success": True, "data": {"series": series}})
    noon_jan5 = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc).timestamp()   # long before this test runs
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as work:
        script = Path(work) / "append_pull.py"
        script.write_text(_adapter_snippet(), encoding="utf-8")
        raw = Path(tmp) / "raw_pull.json"
        raw.write_text(payload, encoding="utf-8")
        runs = iter(range(1000))

        def pull(*args: str, mtime: float = noon_jan5) -> tuple[int, list[tuple[str, str, str]] | None]:
            """Run the snippet on a fresh output file; (exit code, rows as (date, count, first_seen) or None)."""
            os.utime(raw, (mtime, mtime))
            out = Path(tmp) / f"chatter{next(runs)}.csv"
            done = subprocess.run([sys.executable, "-I", str(script), str(raw), str(out), *args],
                                  capture_output=True, text=True)
            if done.returncode != 0 or not out.exists():
                return done.returncode, None
            with out.open(encoding="utf-8") as fh:
                return done.returncode, [(r["date"], r["count"], r["first_seen"]) for r in csv.DictReader(fh)]

        def at(day: int, hour: int, minute: int = 0) -> float:
            return datetime(2026, 1, day, hour, minute, tzinfo=timezone.utc).timestamp()

        three = lambda stamp: [("2026-01-03", "10", stamp), ("2026-01-04", "", stamp), ("2026-01-05", "12", stamp)]  # noqa: E731
        two = lambda stamp: [("2026-01-03", "10", stamp), ("2026-01-04", "", stamp)]  # noqa: E731

        # Pulled 2026-01-06 01:30 UTC = 2026-01-05 20:30 in New York (-05:00): the UTC day 01-06 was still open,
        # but the pull happened on the local date 01-05.
        got = pull("--exchange-tz=-05:00", mtime=at(6, 1, 30))[1]
        chk.check("adapter: first_seen is the exchange-local time of the pull, the open UTC day is still dropped",
                  got == three("2026-01-05T20:30:00"), str(got))
        # Local date later than the UTC date: 2026-01-05 20:00 UTC = 2026-01-06 05:00 in Tokyo (+09:00).
        got = pull("--exchange-tz=+09:00", mtime=at(5, 20))[1]
        chk.check("adapter: a zone ahead of UTC stamps the later local date while the UTC day (01-05) is dropped",
                  got == two("2026-01-06T05:00:00"), str(got))
        # Zone unknown: the local date can be one day later than the UTC date, so take the next date (careful).
        got = pull(mtime=at(6, 1, 30))[1]
        chk.check("adapter: without an exchange zone first_seen is the day after the UTC pull date (cautious)",
                  got == three("2026-01-07"), str(got))
        got = pull()[1]
        chk.check("adapter: file time 2026-01-05 12:00 UTC without a zone: open day dropped, first_seen 2026-01-06",
                  got == two("2026-01-06"), str(got))
        # An explicit pull moment replaces the file time.
        got = pull("2026-01-06T01:30", "--exchange-tz=-05:00", mtime=at(20, 0))[1]
        chk.check("adapter: an explicit UTC pull time overrides the file time and still maps to the local date",
                  got == three("2026-01-05T20:30:00"), str(got))
        # A bare pull date has no time of day, so the local date is unclear: cautious next date, whatever the zone.
        got = pull("2026-01-04", "--exchange-tz=-05:00")[1]
        chk.check("adapter: an explicit pull date without a time is cautious: next date; the UTC day still filters",
                  got == [("2026-01-03", "10", "2026-01-05")], str(got))
        try:
            import zoneinfo
            zoneinfo.ZoneInfo("America/New_York")
        except Exception:  # noqa: BLE001 - no time zone database on this machine (Windows without tzdata)
            print("SKIP  adapter: IANA zone name (no time zone database installed here)")
        else:
            got = pull("--exchange-tz=America/New_York", mtime=at(6, 1, 30))[1]
            chk.check("adapter: an IANA zone name works like the fixed offset (winter time)",
                      got == three("2026-01-05T20:30:00"), str(got))
        chk.check("adapter: a malformed pull date is refused", pull("not-a-date")[0] != 0)
        chk.check("adapter: an unknown exchange zone is refused, not guessed",
                  pull("--exchange-tz=Mars/Base")[0] != 0 and pull("--exchange-tz=-5")[0] != 0)
        bad = ("-05:99", "+05:60", "+15:00", "+14:30", "-12:30", "+24:00", "+99:00")
        results = {z: pull(f"--exchange-tz={z}") for z in bad}
        chk.check("adapter: an offset with impossible hours or minutes is refused and nothing is written",
                  all(code != 0 and rows is None for code, rows in results.values()), str(results))
        good = ("-12:00", "+14:00", "+05:45", "+00:00")
        chk.check("adapter: real offsets at the edges are accepted",
                  all(pull(f"--exchange-tz={z}")[0] == 0 for z in good))

        # The curl examples ask for a window that every key can request.
        doc = (HERE.parent / "references" / "assetfeed-adapter.md").read_text(encoding="utf-8")
        asked = re.findall(r'kind=mentions&days=([^"]+)"', doc)
        chk.check("adapter: both curl examples take the number of days from a setting",
                  asked == ["${ASSETFEED_DAYS:-7}", "$days"], str(asked))
        chk.check("adapter: without the setting the PowerShell example asks for 7 days",
                  "$days = if ($env:ASSETFEED_DAYS) { $env:ASSETFEED_DAYS } else { 7 }" in doc)

        # Refusals as the API sends them: a short message saying what to do, no traceback, nothing written.
        def refused(body: str) -> tuple[int, str, bool]:
            saved = Path(tmp) / f"refused{next(runs)}.json"
            saved.write_text(body, encoding="utf-8")
            out = Path(tmp) / f"refused{next(runs)}.csv"
            done = subprocess.run([sys.executable, "-I", str(script), str(saved), str(out)],
                                  capture_output=True, text=True)
            return done.returncode, done.stderr.strip(), out.exists()

        cases = (  # HTTP status, error code, words the message must contain
            (401, "unauthenticated", "key was not accepted"),
            (401, "invalid_api_key", "key was not accepted"),
            (403, "tier_restricted", "ASSETFEED_DAYS to 7 or fewer"),
            (429, "credits_exhausted", "no requests left"),
            (429, "insufficient_credits", "no requests left"),
            (429, "member_limit_reached", "no requests left"),
            (429, "rate_limited", "Wait a while"),
            (429, "too_many_invalid_keys", "wrong key"),
            (422, "unavailable", "server text"),
        )
        for status, code, words in cases:
            got = refused(json.dumps({"success": False, "error": {"code": code, "message": "server text"}}))
            chk.check(f"adapter: HTTP {status} {code} gives a clear message and writes nothing",
                      got[0] != 0 and words in got[1] and "Traceback" not in got[1] and not got[2], str(got))
        for name, body, words in (("a blocked account", '{"error": "account_blocked"}', "account_blocked"),
                                  ("a rejected parameter", '{"message": "The days must be 3 or 7."}', "days must be"),
                                  ("an empty file", "", "no readable response"),
                                  ("an HTML error page", "<html>502</html>", "no readable response")):
            got = refused(body)
            chk.check(f"adapter: {name} gives a clear message and writes nothing",
                      got[0] != 0 and words in got[1] and "Traceback" not in got[1] and not got[2], str(got))
        # Daily 7-day pulls that end two days before the pull: the file grows by one new day per pull.
        history = Path(tmp) / "history.csv"
        for first, pulled in ((1, "2026-02-09T21:00"), (2, "2026-02-10T21:00")):
            week = Path(tmp) / f"week{first}.json"
            week.write_text(json.dumps({"success": True, "data": {"series": [
                {"date": f"2026-02-{day:02d}", "value": day} for day in range(first, first + 7)]}}), encoding="utf-8")
            subprocess.run([sys.executable, "-I", str(script), str(week), str(history), pulled,
                            "--exchange-tz=-05:00"], capture_output=True, text=True, check=True)
        rows = lead_lag.load_chatter(str(history))
        chk.check("adapter: two 7-day pulls a day apart give 8 days, each pull kept as its own vintage",
                  len(rows) == 14 and len({r["date"] for r in rows}) == 8, str(len(rows)))

        # Two pulls on one local day keep their order, whatever order they are appended in.
        def append(out: Path, value: int, pulled: str, *args: str) -> int:
            saved = Path(tmp) / f"same_day{next(runs)}.json"
            saved.write_text(json.dumps({"success": True, "data": {"series": [
                {"date": "2026-01-03", "value": value}]}}), encoding="utf-8")
            return subprocess.run([sys.executable, "-I", str(script), str(saved), str(out), pulled, *args],
                                  capture_output=True, text=True).returncode

        def latest(out: Path) -> int | None:
            return lead_lag.VintageIndex(lead_lag.load_chatter(str(out))).value_at(date(2026, 1, 3), date(2026, 1, 9))

        newest_first = Path(tmp) / "newest_first.csv"
        append(newest_first, 90, "2026-01-05T20:00", "--exchange-tz=-05:00")
        append(newest_first, 50, "2026-01-05T14:00", "--exchange-tz=-05:00")
        chk.check("adapter: an older same-day pull appended later does not replace the newer value",
                  latest(newest_first) == 90, str(latest(newest_first)))
        rows = lead_lag.load_chatter(str(newest_first))
        chk.check("adapter: first_seen keeps the exchange-local time of each pull",
                  [r["first_seen"] for r in rows] == [datetime(2026, 1, 5, 15, 0), datetime(2026, 1, 5, 9, 0)],
                  str([r["first_seen"] for r in rows]))
        edge = Path(tmp) / "edge.csv"
        append(edge, 1, "2026-01-05T21:00:00.500000", "--exchange-tz=-05:00")
        seen = lead_lag.load_chatter(str(edge))[0]["first_seen"]
        chk.check("adapter: a fraction of a second is rounded up, so a pull is never seen earlier than it was",
                  seen == datetime(2026, 1, 5, 16, 0, 1), str(seen))

        # Without a zone there is no local time: a second, different value for the same date stamp is refused.
        no_zone = Path(tmp) / "no_zone.csv"
        append(no_zone, 90, "2026-01-05T20:00")
        before = no_zone.read_text(encoding="utf-8")
        code = append(no_zone, 50, "2026-01-05T14:00")
        chk.check("adapter: without a zone an older same-day pull cannot overwrite the value already saved",
                  code != 0 and no_zone.read_text(encoding="utf-8") == before and latest(no_zone) == 90, str(code))
        chk.check("adapter: appending the same values again is still allowed",
                  append(no_zone, 90, "2026-01-05T20:00") == 0)

        # The header is written when the file is missing or empty, and only then.
        header = "date,count,first_seen"
        blank = Path(tmp) / "blank.csv"
        blank.write_text("", encoding="utf-8")
        os.utime(raw, (noon_jan5, noon_jan5))
        subprocess.run([sys.executable, "-I", str(script), str(raw), str(blank)], check=True)
        lines = blank.read_text(encoding="utf-8").splitlines()
        chk.check("adapter: an existing but empty file gets the header", lines[:1] == [header] and len(lines) == 3,
                  str(lines))
        subprocess.run([sys.executable, "-I", str(script), str(raw), str(blank)], check=True)
        lines = blank.read_text(encoding="utf-8").splitlines()
        chk.check("adapter: a second pull appends rows and does not repeat the header",
                  lines.count(header) == 1 and len(lines) == 5, str(lines))
        absent = Path(tmp) / "absent.csv"
        subprocess.run([sys.executable, "-I", str(script), str(raw), str(absent)], check=True)
        chk.check("adapter: a missing file gets the header",
                  absent.read_text(encoding="utf-8").splitlines()[:1] == [header])


# ---------------------------------------------------------------- scenarios

def scenario_checks(chk: Checker, expected: dict[str, Any], out_dir: Path | None) -> None:
    """Run every scenario at the fixed seed and compare with expected.json."""
    seed = expected["seed"]
    for name, exp in expected["scenarios"].items():
        chatter, prices, truth = synth.generate(name, seed)
        if out_dir is not None:
            synth.write_scenario(out_dir, chatter, prices, truth)
        chk.check(f"{name}: generator truth agrees with expected.json", truth["verdict"] == exp["verdict"]
                  and truth.get("verdict_leaky") == exp.get("verdict_leaky"))
        kw: dict[str, Any] = {}
        if "tracking_start_day" in exp:
            kw["tracking_start"] = synth.START + timedelta(days=exp["tracking_start_day"])
        res = lead_lag.analyze(chatter, prices, **kw)
        c = res["counts"]
        chk.check(f"{name}: verdict {exp['verdict']}", res["verdict"] == exp["verdict"],
                  f"got {res['verdict']} ({res['reason']}); episodes price {c['price_episodes']}, "
                  f"chatter {c['chatter_episodes']}; window {res['selected_window']}")
        if "window_reason" in exp:
            reasons = {w["reason"] for w in res["windows"]}
            chk.check(f"{name}: development windows report '{exp['window_reason']}'",
                      exp["window_reason"] in reasons, f"reasons {sorted(reasons)}")
        if "verdict_leaky" in exp:
            leaky = lead_lag.analyze(chatter, prices, leaky=True)
            chk.check(f"{name}: leaky run says {exp['verdict_leaky']} (look-ahead trap), PIT says {exp['verdict']}",
                      leaky["verdict"] == exp["verdict_leaky"] and leaky["mode"] == "leaky"
                      and lead_lag.LEAKY_HEADER in lead_lag.format_report(leaky),
                      f"leaky {leaky['verdict']}, pit {res['verdict']}")
        if "tracking_start_day" in exp:
            without = lead_lag.analyze(chatter, prices)
            miss_with, miss_without = window_sum(res, "miss"), window_sum(without, "miss")
            inc_with = window_sum(res, "inconclusive")
            chk.check(f"{name}: without --tracking-start more misses are reported (zeros read as silence)",
                      miss_without > miss_with, f"misses {miss_without} vs {miss_with}")
            chk.check(f"{name}: with --tracking-start early shocks are inconclusive, not misses", inc_with > 0,
                      f"inconclusive {inc_with}")


# ---------------------------------------------------------------- stress

def stress_checks(chk: Checker, expected: dict[str, Any], n: int) -> None:
    """False-positive rate on no_link and hit rate on chatter_leads over n fresh seeds."""
    start = expected["stress"]["seed_start"]
    seeds = range(start, start + n)

    def verdicts(name: str) -> list[str]:
        return [lead_lag.analyze(*synth.generate(name, s)[:2])["verdict"] for s in seeds]

    nl = verdicts("no_link")
    fp = sum(v in ("chatter_leads", "price_leads") for v in nl) / n
    limit = expected["stress"]["no_link"]["max_false_positive_rate"]
    chk.check(f"stress no_link x{n}: false-positive rate <= {limit}", fp <= limit,
              f"rate {fp:.3f}; no_link_visible {nl.count('no_link_visible')}/{n}")
    cl = verdicts("chatter_leads")
    hit = cl.count("chatter_leads") / n
    floor = expected["stress"]["chatter_leads"]["min_hit_rate"]
    chk.check(f"stress chatter_leads x{n}: chatter_leads rate >= {floor}", hit >= floor,
              f"rate {hit:.3f}; wrong-way verdicts {sum(v == 'price_leads' for v in cl)}")


def main() -> int:
    """Entry point."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stress", type=int, default=0, metavar="N", help="also run N seeds of no_link and chatter_leads")
    ap.add_argument("--out", help="directory to write the generated CSVs (one subfolder per scenario)")
    a = ap.parse_args()
    expected = json.loads((HERE / "expected.json").read_text(encoding="utf-8"))
    chk, t0 = Checker(), time.time()
    unit_checks(chk)
    input_checks(chk, expected["seed"])
    review_checks(chk, expected["seed"])
    scenario_checks(chk, expected, Path(a.out) if a.out else None)
    if a.stress > 0:
        stress_checks(chk, expected, a.stress)
    print(f"\n{'ALL CHECKS PASSED' if not chk.failures else str(chk.failures) + ' CHECK(S) FAILED'} "
          f"in {time.time() - t0:.1f}s")
    return 1 if chk.failures else 0


if __name__ == "__main__":
    sys.exit(main())
