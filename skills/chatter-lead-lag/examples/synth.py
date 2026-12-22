#!/usr/bin/env python3
"""Seeded generator of FICTIONAL chatter and price series with a known planted answer.

Ticker "FAKE", calendar days from 2024-01-01 (a Monday), prices on Mon-Fri only.
Every scenario returns (chatter_rows, price_rows, truth); nothing here resembles real data.

CLI: python synth.py --scenario chatter_leads --seed 7 --out DIR   (--scenario all for every scenario)
Standard library only; every random draw comes from random.Random(seed).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

START = date(2024, 1, 1)
SEEN_AT = time(9, 30)  # every value is first seen at this time of day, before the default 16:00 bar close, so a
#                        value dated D is usable on bar D (a date-only first_seen would shift it to the next bar)
N_DAYS = 730
N_SHOCKS = 36
SHOCK_MIN_BAR = 70
SHOCK_GAP = 8
HIT_PROB = 0.85
N_ORPHANS = 6
BASE_COUNT = 20.0
WEEKEND_FACTOR = 0.7
DAILY_VOL = 0.01
SHOCK_SIZE = (0.08, 0.09)  # tuned up from 6-7%: trailing 60-bar std already contains earlier shocks
SPIKE_MULT = 25.0  # tuned up from x6 so spikes clear z >= 3 against a baseline that contains earlier spikes
ECHO_MULT = 2.5
LATE_INGEST_DAYS = 7
LATE_OFFSETS = (2, 3)  # late_ingest spikes lead by 2-3 bars: after the 5-bar ingest delay they trail by 2-3
UNTRACKED_DAYS = 120
SCENARIOS = ("chatter_leads", "price_leads", "simultaneous", "no_link", "late_ingest",
             "null_gaps", "sparse", "untracked_start")

Row = dict[str, Any]


def _scatter(rng: random.Random, lo: int, hi: int, n: int, gap: int, avoid: list[int] | None = None,
             avoid_gap: int = 0) -> list[int]:
    """n distinct integers in [lo, hi], pairwise >= gap apart and >= avoid_gap from `avoid`."""
    chosen: list[int] = []
    for _ in range(n * 2000):
        if len(chosen) == n:
            break
        x = rng.randint(lo, hi)
        if all(abs(x - c) >= gap for c in chosen) and all(abs(x - a) >= avoid_gap for a in avoid or []):
            chosen.append(x)
    if len(chosen) < n:
        raise RuntimeError("could not place all events; widen the range")
    return sorted(chosen)


def _prices(rng: random.Random, bar_dates: list[date], shocks: list[int]) -> list[Row]:
    """Close series: normal 1% daily returns, plus +-6-7% shocks on the given bars."""
    rows, close = [], 100.0
    for b, d in enumerate(bar_dates):
        if b:
            r = rng.gauss(0.0, DAILY_VOL)
            if b in shocks:
                r = rng.choice((-1, 1)) * rng.uniform(*SHOCK_SIZE)
            close *= math.exp(r)
        rows.append({"date": d, "close": round(close, 4)})
    return rows


def _chatter(rng: random.Random, days: list[date], spikes: list[date], seen_lag: int = 0) -> list[Row]:
    """Poisson-like ~20/day counts, weekend x0.7, lognormal noise; spike day xSPIKE_MULT, next day xECHO_MULT."""
    mult: dict[date, float] = {}
    for d in spikes:
        mult[d] = max(mult.get(d, 1.0), SPIKE_MULT)
        mult[d + timedelta(days=1)] = max(mult.get(d + timedelta(days=1), 1.0), ECHO_MULT)
    rows = []
    for d in days:
        lam = BASE_COUNT * (WEEKEND_FACTOR if d.weekday() >= 5 else 1.0)
        lam *= rng.lognormvariate(0.0, 0.25) * mult.get(d, 1.0)
        count = max(0, round(rng.gauss(lam, math.sqrt(lam))))
        rows.append({"date": d, "count": count, "first_seen": datetime.combine(d + timedelta(days=seen_lag), SEEN_AT)})
    return rows


def _spikes_around(rng: random.Random, bars: list[date], shocks: list[int], kind: str,
                   orphans: int, offsets: tuple[int, int] = (1, 3)) -> list[date]:
    """Spike dates relative to shocks (kind: lead | lag | sync) plus orphan spikes far from any shock."""
    spikes = []
    for s in shocks:
        if rng.random() >= HIT_PROB:
            continue
        if kind == "sync":
            d = bars[s]
            if d.weekday() == 0:
                d -= timedelta(days=rng.choice((0, 1, 2)))  # Mon, Sun or Sat
            spikes.append(d)
            continue
        b = s - rng.randint(*offsets) if kind == "lead" else s + rng.randint(*offsets)
        if 0 < b < len(bars):
            spikes.append(bars[b])
    for b in _scatter(rng, 25, len(bars) - 1, orphans, SHOCK_GAP, avoid=shocks, avoid_gap=SHOCK_GAP):
        spikes.append(bars[b])
    return spikes


def generate(scenario: str, seed: int) -> tuple[list[Row], list[Row], dict[str, Any]]:
    """Build one scenario: (chatter_rows, price_rows, truth)."""
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}; choose from {SCENARIOS}")
    rng = random.Random(seed)
    sparse = scenario == "sparse"
    n_days = 240 if sparse else N_DAYS
    days = [START + timedelta(days=i) for i in range(n_days)]
    bars = [d for d in days if d.weekday() < 5]
    n_shocks = 4 if sparse else N_SHOCKS

    forced: list[int] = []  # untracked_start: two early shocks that fall inside the untracked period
    if scenario == "untracked_start":
        first = rng.randint(SHOCK_MIN_BAR, 76)
        forced = [first, rng.randint(first + SHOCK_GAP, 84)]
    shocks = sorted(forced + _scatter(rng, SHOCK_MIN_BAR, len(bars) - 1, n_shocks - len(forced), SHOCK_GAP,
                                      avoid=forced, avoid_gap=SHOCK_GAP))
    prices = _prices(rng, bars, shocks)

    truth: dict[str, Any] = {"scenario": scenario,
                             "shock_dates": [bars[s].isoformat() for s in shocks], "notes": ""}
    kind = {"price_leads": "lag", "simultaneous": "sync"}.get(scenario, "lead")
    seen_lag = LATE_INGEST_DAYS if scenario == "late_ingest" else 0
    if scenario == "no_link":
        spikes = [days[i] for i in _scatter(rng, 20, n_days - 1, N_SHOCKS, SHOCK_GAP)]
    elif sparse:
        spikes = [bars[s - rng.randint(1, 3)] for s in shocks]
    else:
        spikes = _spikes_around(rng, bars, shocks, kind, N_ORPHANS, LATE_OFFSETS if seen_lag else (1, 3))
    chatter = _chatter(rng, days, spikes, seen_lag)

    if scenario == "null_gaps":
        for s in shocks:
            first, last = bars[s - 6], bars[min(s + 3, len(bars) - 1)]
            for k in range((last - first).days + 1):
                if rng.random() < 0.6:
                    chatter[(first - START).days + k]["count"] = None
    if scenario == "untracked_start":
        for r in chatter[:UNTRACKED_DAYS]:
            r["count"] = 0
        truth["tracking_start"] = (START + timedelta(days=UNTRACKED_DAYS)).isoformat()

    truth["spike_dates"] = sorted(d.isoformat() for d in spikes)
    truth["verdict"] = {"price_leads": "price_leads", "simultaneous": "simultaneous", "no_link": "no_link_visible",
                        "late_ingest": "price_leads", "null_gaps": "inconclusive",
                        "sparse": "inconclusive"}.get(scenario, "chatter_leads")
    if scenario == "late_ingest":
        truth["verdict_leaky"] = "chatter_leads"
    truth["notes"] = {
        "chatter_leads": "85% of shocks are preceded by a spike 1-3 bars earlier; 6 orphan spikes",
        "price_leads": "85% of shocks are followed by a spike 1-3 bars later; 6 orphan spikes",
        "simultaneous": "85% of shocks have a spike on the same date (Monday shocks: Sat, Sun or Mon)",
        "no_link": "36 spikes at random days, independent of the 36 shocks",
        "late_ingest": f"leading spikes, but each value first seen {LATE_INGEST_DAYS} days after its date",
        "null_gaps": "leading spikes, but ~60% of days around each shock are null (unknown)",
        "sparse": "240 days, 4 shocks, 4 leading spikes: too little data to conclude",
        "untracked_start": f"leading spikes, but counts are 0 (not tracked) for the first {UNTRACKED_DAYS} days",
    }[scenario]
    return chatter, prices, truth


def write_scenario(out_dir: Path, chatter: list[Row], prices: list[Row], truth: dict[str, Any]) -> Path:
    """Write chatter.csv, prices.csv and truth.json under out_dir/<scenario>/."""
    target = out_dir / truth["scenario"]
    target.mkdir(parents=True, exist_ok=True)
    with open(target / "chatter.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "count", "first_seen"])
        for r in chatter:
            w.writerow([r["date"].isoformat(), "" if r["count"] is None else r["count"],
                        r["first_seen"].isoformat(timespec="minutes")])
    with open(target / "prices.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "close"])
        for r in prices:
            w.writerow([r["date"].isoformat(), f"{r['close']:.4f}"])
    (target / "truth.json").write_text(json.dumps(truth, indent=2) + "\n", encoding="utf-8")
    return target


def main() -> None:
    """CLI: write one or all scenarios as CSV."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario", default="all", help=f"one of {', '.join(SCENARIOS)} or 'all'")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", required=True, help="output directory (one subfolder per scenario)")
    a = ap.parse_args()
    for name in (SCENARIOS if a.scenario == "all" else (a.scenario,)):
        print(write_scenario(Path(a.out), *generate(name, a.seed)))


if __name__ == "__main__":
    main()
