#!/usr/bin/env python3
"""Generate each fictional scenario, analyze it and compare with the known answers in expected.json.

  python run_examples.py                 all scenarios plus unit checks
  python run_examples.py --stress 40     also run 40 seeds of no_link and chatter_leads
  python run_examples.py --out DIR       also write the generated CSVs under DIR

Prints PASS/FAIL per check and exits 1 if any check fails. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
import time
from datetime import date, timedelta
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
    scenario_checks(chk, expected, Path(a.out) if a.out else None)
    if a.stress > 0:
        stress_checks(chk, expected, a.stress)
    print(f"\n{'ALL CHECKS PASSED' if not chk.failures else str(chk.failures) + ' CHECK(S) FAILED'} "
          f"in {time.time() - t0:.1f}s")
    return 1 if chk.failures else 0


if __name__ == "__main__":
    sys.exit(main())
