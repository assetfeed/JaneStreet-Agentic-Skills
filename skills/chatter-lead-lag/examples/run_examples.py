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
import re
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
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
    chk.check("pit_view: nothing visible before the first vintage", lead_lag.pit_view(vint, d0 - timedelta(days=1)) == {})
    chk.check("pit_view: first vintage until the revision is seen",
              lead_lag.pit_view(vint, d0 + timedelta(days=2)) == {d0: 10})
    chk.check("pit_view: revised value once seen", lead_lag.pit_view(vint, d0 + timedelta(days=3)) == {d0: 14})

    # A revision seen after the evaluation time must not leak into the baseline.
    rows = [{"date": d0 + timedelta(days=i), "count": 10, "first_seen": d0 + timedelta(days=i)} for i in range(25)]
    rows.append({"date": d0, "count": 500, "first_seen": d0 + timedelta(days=40)})
    idx = lead_lag.VintageIndex(rows)
    day = d0 + timedelta(days=25)
    early = lead_lag.baseline_stats(idx, day, day, None)
    late = lead_lag.baseline_stats(idx, day, d0 + timedelta(days=40), None)
    chk.check("baseline ignores a revision first seen later", abs(early[0] - math.log1p(10)) < 1e-12 and early[2] == 25,
              f"mean {early[0]:.4f}, n {early[2]}")
    chk.check("baseline uses the revision once it is visible", late[0] > early[0] + 0.1)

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
    flagged = lead_lag.match_episodes_flagged([10, 14], [8, 12], 5)
    chk.check("ties: a chain of equal-distance candidates flags every pair it decides",
              len(flagged) == 2 and all(f for _, _, f in flagged), str(flagged))
    # Different distances are not a tie: the nearer partner wins and keeps its direction.
    chk.check("ties: unequal distances (2 vs 3) are not ambiguous", counts([40], [38, 43]) == (1, 0, 1, 0, 1, 0),
              str(counts([40], [38, 43])))
    chk.check("ties: a lone match keeps its direction",
              counts([40], [43]) == (1, 0, 0, 1, 0, 0) and counts([40], [40]) == (1, 0, 0, 0, 0, 0))
    chk.check("ties: match_episodes keeps returning plain (price, chatter) pairs",
              lead_lag.match_episodes([40], [38, 42], 5) == [(0, 0)])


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
    match = re.search(r"```python\n(import csv.*?)```", text, re.S)
    if match is None:
        raise SystemExit("assetfeed-adapter.md: append snippet not found")
    return match.group(1)


def adapter_checks(chk: Checker) -> None:
    """The documented append snippet stamps the pull date and drops the day that was still open then."""
    series = [{"date": d, "value": v} for d, v in (("2026-01-03", 10), ("2026-01-04", None), ("2026-01-05", 12))]
    payload = json.dumps({"success": True, "data": {"series": series}})
    pulled = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc).timestamp()   # long before this test runs
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as work:
        script = Path(work) / "append_pull.py"
        script.write_text(_adapter_snippet(), encoding="utf-8")
        raw = Path(tmp) / "raw_pull.json"
        raw.write_text(payload, encoding="utf-8")
        os.utime(raw, (pulled, pulled))
        out = Path(tmp) / "chatter.csv"
        subprocess.run([sys.executable, "-I", str(script), str(raw), str(out)], check=True)
        got = [(r["date"], r["count"], r["first_seen"]) for r in csv.DictReader(out.open(encoding="utf-8"))]
        want = [("2026-01-03", "10", "2026-01-05"), ("2026-01-04", "", "2026-01-05")]
        chk.check("adapter: first_seen is the pull date (file time), not the processing date; open day dropped",
                  got == want, str(got))
        out2 = Path(tmp) / "chatter2.csv"
        subprocess.run([sys.executable, "-I", str(script), str(raw), str(out2), "2026-01-04"], check=True)
        got2 = [(r["date"], r["count"], r["first_seen"]) for r in csv.DictReader(out2.open(encoding="utf-8"))]
        chk.check("adapter: an explicit pull date overrides the file time",
                  got2 == [("2026-01-03", "10", "2026-01-04")], str(got2))
        bad = subprocess.run([sys.executable, "-I", str(script), str(raw), str(Path(tmp) / "c3.csv"), "not-a-date"],
                             capture_output=True, text=True)
        chk.check("adapter: a malformed pull date is refused", bad.returncode != 0)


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
