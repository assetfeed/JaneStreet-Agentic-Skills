#!/usr/bin/env python3
"""Point-in-time lead-lag analysis: did chatter appear before, after or with a price move?

Inputs (CSV, any source):
  chatter.csv  date,count,first_seen   (empty count = null = unknown, never zero;
                                        several rows per date = vintages/revisions)
  prices.csv   date,close              (daily closes of your own price source)

Library API: analyze(chatter_rows, price_rows, **params) -> dict, load_chatter, load_prices, pit_view.
CLI: python lead_lag.py --chatter chatter.csv --prices prices.csv [--json]
Standard library only.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import random
import sys
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Any, Callable, Iterable, Sequence

LEAKY_HEADER = "LEAKY (publication-time, final values): not valid evidence"
STD_FLOOR = 0.15        # floor on the log-count baseline std, avoids z blow-ups on flat series
PRICE_LOOKBACK = 60     # trailing returns used for the price baseline
MIN_PRIOR_RETURNS = 30  # returns needed before a price event can be declared
CHATTER_LOOKBACK = 60   # calendar days of trailing chatter baseline
MIN_BASELINE_DAYS = 20  # valid baseline days needed before a chatter event can be declared
MIN_EPISODES = 8        # evaluable episodes needed per series
COVERAGE_MIN = 0.75     # share of valid chatter days needed to call an unmatched price episode a miss
INCONCLUSIVE_SHARE = 0.30
ALPHA = 0.05
LINK_VERDICTS = frozenset({"chatter_leads", "price_leads", "simultaneous"})


class InputError(ValueError):
    """Raised for unusable input files or parameters."""


@dataclass
class Params:
    """Analysis parameters (CLI flags map 1:1 onto these fields)."""

    price_z: float = 3.0
    chatter_z: float = 3.0
    min_count: int = 5
    merge_gap: int = 2
    windows: tuple[int, ...] = (1, 3, 5, 10)
    holdout_frac: float = 0.4
    placebo_n: int = 500
    placebo_seed: int = 12345
    tracking_start: date | None = None
    assume_lag_days: int | None = None
    leaky: bool = False

    def validated(self) -> "Params":
        """Normalise and sanity-check the values."""
        if isinstance(self.tracking_start, str):
            self.tracking_start = date.fromisoformat(self.tracking_start)
        self.windows = tuple(sorted({int(w) for w in self.windows}))
        if not self.windows or self.windows[0] < 1:
            raise InputError("windows must be positive integers")
        if not 0.05 <= self.holdout_frac <= 0.7:
            raise InputError("holdout_frac must be between 0.05 and 0.7")
        if self.placebo_n < 19:
            raise InputError("placebo_n must be at least 19")
        if self.assume_lag_days is not None and self.assume_lag_days < 0:
            raise InputError("assume_lag_days must be 0 or more: a negative lag would make a value "
                             "visible before the day it describes")
        return self


# ---------------------------------------------------------------- loading

def _parse_date(text: str, where: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError as exc:
        raise InputError(f"{where}: bad ISO date {text!r}") from exc


def load_chatter(path: str) -> list[dict[str, Any]]:
    """Read chatter.csv. first_seen is None for every row when the column is absent."""
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        fields = reader.fieldnames or []
        if "date" not in fields or "count" not in fields:
            raise InputError(f"{path}: need columns date,count[,first_seen]")
        has_seen = "first_seen" in fields
        rows = []
        for n, line in enumerate(reader, start=2):
            where = f"{path}:{n}"
            day = _parse_date(line["date"], where)
            raw = (line["count"] or "").strip()
            try:
                count = None if raw == "" else int(raw)
            except ValueError as exc:
                raise InputError(f"{where}: count must be an integer or empty") from exc
            if count is not None and count < 0:
                raise InputError(f"{where}: negative count")
            seen = _parse_date(line["first_seen"], where) if has_seen else None
            if seen is not None and seen < day:
                raise InputError(f"{where}: first_seen precedes date")
            rows.append({"date": day, "count": count, "first_seen": seen})
    return rows


def load_prices(path: str) -> list[dict[str, Any]]:
    """Read prices.csv (date,close), sorted by date."""
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if "date" not in (reader.fieldnames or []) or "close" not in (reader.fieldnames or []):
            raise InputError(f"{path}: need columns date,close")
        rows = []
        for n, line in enumerate(reader, start=2):
            where = f"{path}:{n}"
            try:
                close = float(line["close"])
            except ValueError as exc:
                raise InputError(f"{where}: close must be a number") from exc
            if not math.isfinite(close) or close <= 0:
                raise InputError(f"{where}: close must be a finite positive number, got {line['close']!r}")
            rows.append({"date": _parse_date(line["date"], where), "close": close})
    rows.sort(key=lambda r: r["date"])
    return rows


# ---------------------------------------------------------------- point-in-time view

def pit_view(vintages: Iterable[dict[str, Any]], as_of: date) -> dict[date, int | None]:
    """Chatter as known at `as_of`: per date, the latest vintage with first_seen <= as_of.

    Dates with no vintage visible yet are absent; a visible null is kept as None.
    """
    best: dict[date, dict[str, Any]] = {}
    for v in vintages:
        if v["first_seen"] <= as_of:
            cur = best.get(v["date"])
            if cur is None or v["first_seen"] >= cur["first_seen"]:
                best[v["date"]] = v
    return {d: v["count"] for d, v in best.items()}


class VintageIndex:
    """Fast per-date vintage lookup: value_at(day, t) = what we knew about `day` at time t."""

    def __init__(self, rows: Sequence[dict[str, Any]]) -> None:
        grouped: dict[date, list[tuple[date, int | None]]] = {}
        for r in rows:
            grouped.setdefault(r["date"], []).append((r["first_seen"], r["count"]))
        self._seen: dict[date, list[date]] = {}
        self._counts: dict[date, list[int | None]] = {}
        for d, items in grouped.items():
            items.sort(key=lambda it: it[0])  # stable: file order breaks first_seen ties
            self._seen[d] = [it[0] for it in items]
            self._counts[d] = [it[1] for it in items]

    def days(self) -> list[date]:
        return sorted(self._seen)

    def vintages(self, day: date) -> list[tuple[date, int | None]]:
        return list(zip(self._seen[day], self._counts[day]))

    def value_at(self, day: date, as_of: date) -> int | None:
        """Count of `day` visible at `as_of`; None if unknown, null or not yet seen."""
        seen = self._seen.get(day)
        if not seen:
            return None
        i = bisect.bisect_right(seen, as_of)
        return self._counts[day][i - 1] if i else None

    def is_known(self, day: date, as_of: date, tracking_start: date | None) -> bool:
        """True if `day` had a non-null value visible at `as_of` and lies inside the tracked period."""
        if tracking_start is not None and day < tracking_start:
            return False
        return self.value_at(day, as_of) is not None


# ---------------------------------------------------------------- event detection

def _mean_std(xs: Sequence[float]) -> tuple[float, float]:
    n = len(xs)
    if n == 0:
        return math.nan, 0.0
    mean = math.fsum(xs) / n
    if n < 2:
        return mean, 0.0
    return mean, math.sqrt(math.fsum((x - mean) ** 2 for x in xs) / (n - 1))


def baseline_stats(index: VintageIndex, day: date, as_of: date,
                   tracking_start: date | None) -> tuple[float, float, int]:
    """Mean/std/count of log1p(count) over days day-60..day-1 as seen at `as_of`.

    Null, missing and pre-tracking days are excluded, never treated as zero.
    """
    xs = []
    for k in range(1, CHATTER_LOOKBACK + 1):
        d = day - timedelta(days=k)
        if tracking_start is not None and d < tracking_start:
            break
        c = index.value_at(d, as_of)
        if c is not None:
            xs.append(math.log1p(c))
    mean, std = _mean_std(xs)
    return mean, std, len(xs)


def chatter_z(count: int, mean: float, std: float) -> float:
    """z-score of log1p(count) against a trailing baseline (std floored)."""
    return (math.log1p(count) - mean) / max(std, STD_FLOOR)


def detect_chatter_events(index: VintageIndex, p: Params) -> list[tuple[date, date]]:
    """Return (effective_day, day) per chatter event, using only data visible at each vintage.

    Each vintage of each day is judged against the baseline as seen when it first appeared;
    the first triggering vintage wins and its first_seen is the effective day.
    """
    events = []
    for day in index.days():
        if p.tracking_start is not None and day < p.tracking_start:
            continue
        for seen, count in index.vintages(day):
            if count is None or count < p.min_count:
                continue
            mean, std, n = baseline_stats(index, day, seen, p.tracking_start)
            if n >= MIN_BASELINE_DAYS and chatter_z(count, mean, std) >= p.chatter_z:
                events.append((seen, day))
                break
    return events


def detect_price_events(closes: Sequence[float], z_min: float) -> list[int]:
    """Bars whose |log return| is >= z_min trailing standard deviations (previous 60 returns)."""
    rets = [math.nan] + [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    events = []
    for b in range(1, len(closes)):
        prior = rets[max(1, b - PRICE_LOOKBACK):b]
        if len(prior) < MIN_PRIOR_RETURNS:
            continue
        _, std = _mean_std(prior)
        if std > 0 and abs(rets[b]) / std >= z_min:
            events.append(b)
    return events


def episode_onsets(bars: Iterable[int], merge_gap: int) -> list[int]:
    """Collapse event bars into episodes; a gap larger than merge_gap starts a new one."""
    onsets: list[int] = []
    last = None
    for b in sorted(set(bars)):
        if last is None or b - last > merge_gap:
            onsets.append(b)
        last = b
    return onsets


# ---------------------------------------------------------------- matching and statistics

@dataclass(frozen=True)
class Segment:
    """Inclusive range of bar indices."""

    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


def match_episodes(price_on: Sequence[int], chat_on: Sequence[int], window: int) -> list[tuple[int, int]]:
    """One-to-one greedy matching, smallest |lag| first (ties: more negative lag first).

    Returns (price_index, chatter_index) pairs; lag = chatter onset - price onset.
    """
    chat = sorted(chat_on)
    cands = []
    for i, p in enumerate(price_on):
        lo = bisect.bisect_left(chat, p - window)
        hi = bisect.bisect_right(chat, p + window)
        for j in range(lo, hi):
            cands.append((abs(chat[j] - p), chat[j] - p, i, j))
    cands.sort()
    used_p: set[int] = set()
    used_c: set[int] = set()
    pairs = []
    for _, _, i, j in cands:
        if i not in used_p and j not in used_c:
            used_p.add(i)
            used_c.add(j)
            pairs.append((i, j))
    return pairs


def censored(k: int, seg: Segment, window: int) -> bool:
    """True if the +-window span around bar k is cut by the segment edge."""
    return k - window < seg.start or k + window > seg.end


def sign_test_p(a: int, b: int) -> float:
    """Two-sided exact binomial test of a vs b under p = 0.5."""
    n = a + b
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(a, b) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def _observed(onsets: Sequence[int], seg: Segment, window: int) -> list[int]:
    """Sorted onsets whose +-window span is fully inside the segment."""
    return sorted(k for k in onsets if not censored(k, seg, window))


def _count_valid_pairs(price_on: Sequence[int], chat_on: Sequence[int], seg: Segment, window: int) -> int:
    """Matched pairs among fully observed onsets; censored ones are removed before matching."""
    return len(match_episodes(_observed(price_on, seg, window), _observed(chat_on, seg, window), window))


def placebo_shifts(seg: Segment, wmax: int, n: int, rng: random.Random) -> list[int] | None:
    """Circular shifts drawn from [2*wmax+1, nbars-2*wmax-1]; None if the segment is too short."""
    lo, hi = 2 * wmax + 1, seg.length - 2 * wmax - 1
    if hi < lo:
        return None
    return [rng.randint(lo, hi) for _ in range(n)]


def placebo_p_link(price_on: Sequence[int], chat_on: Sequence[int], seg: Segment, window: int,
                   shifts: Sequence[int], observed: int) -> tuple[float, float]:
    """(p_link, mean placebo matches) from circularly shifting chatter onsets inside the segment."""
    hits = 0
    total = 0
    for s in shifts:
        shifted = sorted(seg.start + (c - seg.start + s) % seg.length for c in chat_on)
        m = _count_valid_pairs(price_on, shifted, seg, window)
        total += m
        hits += m >= observed
    return (1 + hits) / (1 + len(shifts)), total / len(shifts)


def _has_onset_after(onsets: Sequence[int], k: int, window: int) -> bool:
    """True if a price onset lies in (k, k+window]."""
    i = bisect.bisect_right(onsets, k)
    return i < len(onsets) and onsets[i] <= k + window


def _rate(num: int, den: int) -> float | None:
    return num / den if den else None


def evaluate_window(price_on: Sequence[int], chat_on: Sequence[int], seg: Segment, window: int,
                    coverage: Callable[[int, int], float], shifts: Sequence[int] | None) -> dict[str, Any]:
    """Match episodes for one window and return counts, baselines and the (unrefined) statistics.

    Onsets whose +-window span is cut by the segment edge are removed from both lists before matching,
    so a censored event can never take the partner of a fully observed one.
    """
    p_ok = _observed(price_on, seg, window)
    c_ok = _observed(chat_on, seg, window)
    pairs = match_episodes(p_ok, c_ok, window)
    out = {"window": window, "matched": 0, "chatter_first": 0, "price_first": 0, "simultaneous": 0,
           "inconclusive": 0, "miss": 0, "false_alarm": 0}
    matched_p = {i for i, _ in pairs}
    matched_c = {j for _, j in pairs}
    for i, j in pairs:
        out["matched"] += 1
        lag = c_ok[j] - p_ok[i]
        out["chatter_first" if lag < 0 else "simultaneous" if lag == 0 else "price_first"] += 1
    for i, p in enumerate(p_ok):
        if i not in matched_p:
            out["miss" if coverage(p, window) >= COVERAGE_MIN else "inconclusive"] += 1
    for j in range(len(c_ok)):
        if j not in matched_c:
            out["false_alarm"] += 1
    out["n_price_ep"] = out["matched"] + out["miss"] + out["inconclusive"]
    out["n_chatter_ep"] = out["matched"] + out["false_alarm"]
    out["p_sign"] = sign_test_p(out["chatter_first"], out["price_first"])

    bars = range(seg.start, seg.end - window + 1)
    base = _rate(sum(_has_onset_after(price_on, k, window) for k in bars), len(bars))
    hit = _rate(sum(_has_onset_after(price_on, k, window) for k in c_ok), len(c_ok))
    out["baselines"] = {
        "base_rate": base,
        "chatter_hit_rate": hit,
        "lift": hit / base if hit is not None and base else None,
        "price_only_hit_rate": _rate(sum(_has_onset_after(price_on, k, window) for k in p_ok), len(p_ok)),
        "placebo_mean_matched": None,
    }
    out["p_link"] = None
    enough = out["n_price_ep"] >= MIN_EPISODES and out["n_chatter_ep"] >= MIN_EPISODES
    if enough and shifts is not None:
        out["p_link"], out["baselines"]["placebo_mean_matched"] = placebo_p_link(
            price_on, chat_on, seg, window, shifts, out["matched"])
    return out


def window_verdict(stats: dict[str, Any], alpha: float, has_shifts: bool) -> tuple[str, str]:
    """Verdict and reason for one window of one segment (rules of the method, step 6)."""
    if stats["n_price_ep"] < MIN_EPISODES or stats["n_chatter_ep"] < MIN_EPISODES:
        return "inconclusive", "too few events"
    if stats["inconclusive"] / stats["n_price_ep"] > INCONCLUSIVE_SHARE:
        return "inconclusive", "chatter coverage"
    if not has_shifts:
        return "inconclusive", "segment too short for the placebo test"
    if stats["p_link"] > alpha:
        return "no_link_visible", "matched episodes are not more frequent than in shifted placebos"
    if stats["simultaneous"] / stats["matched"] >= 0.5:
        return "simultaneous", "most matched episodes start on the same bar"
    if stats["p_sign"] <= alpha:
        cf, pf = stats["chatter_first"], stats["price_first"]
        return ("chatter_leads" if cf > pf else "price_leads"), f"sign test {cf} vs {pf}"
    return "inconclusive", "link present, order unresolved"


def windows_contradict(verdicts: Iterable[str]) -> bool:
    """True if the windows assert different links among chatter_leads, price_leads and simultaneous.

    `no_link_visible` in one window does not contradict a link found in another: a window that is too
    short cannot see the lag, and in a window that is too wide chance matches hide it. `inconclusive`
    says nothing.
    """
    return len({v for v in verdicts if v in LINK_VERDICTS}) > 1


# ---------------------------------------------------------------- analysis driver

def _prepare_chatter(rows: Sequence[dict[str, Any]], p: Params) -> tuple[list[dict[str, Any]], str]:
    """Apply the leaky / assumed-lag rules; return (rows with first_seen, mode)."""
    if p.leaky:
        last: dict[date, dict[str, Any]] = {}
        for r in rows:
            cur = last.get(r["date"])
            if cur is None or (r["first_seen"] or r["date"]) >= (cur["first_seen"] or cur["date"]):
                last[r["date"]] = r
        return [{"date": d, "count": r["count"], "first_seen": d} for d, r in last.items()], "leaky"
    if any(r["first_seen"] is None for r in rows):
        if p.assume_lag_days is None:
            raise InputError("chatter has no first_seen column: refusing to guess publication lag; "
                             "pass --assume-lag-days N for an approximate point-in-time run")
        lag = timedelta(days=p.assume_lag_days)
        return [{"date": r["date"], "count": r["count"], "first_seen": r["first_seen"] or r["date"] + lag}
                for r in rows], "approximate_pit"
    return [dict(r) for r in rows], "point_in_time"


def _segment_result(price_on: Sequence[int], chat_on: Sequence[int], seg: Segment, windows: Sequence[int],
                    coverage: Callable[[int, int], float], alpha: float, p: Params) -> list[dict[str, Any]]:
    """Evaluate every window on one segment (onsets are filtered to the segment first)."""
    po = [k for k in price_on if seg.start <= k <= seg.end]
    co = [k for k in chat_on if seg.start <= k <= seg.end]
    shifts = placebo_shifts(seg, max(p.windows), p.placebo_n, random.Random(p.placebo_seed + seg.start))
    results = []
    for w in windows:
        stats = evaluate_window(po, co, seg, w, coverage, shifts)
        stats["verdict"], stats["reason"] = window_verdict(stats, alpha, shifts is not None)
        results.append(stats)
    return results


def _caveats(mode: str, rows: Sequence[dict[str, Any]], p: Params) -> list[str]:
    notes = ["Daily bars: ordering inside one bar cannot be resolved; same-bar onsets count as simultaneous.",
             "Verdicts describe timing association in this sample only; a lead is not a causal or tradable claim.",
             "Events and coverage use only values visible by their first_seen; later revisions and backfills never count."]
    if mode == "leaky":
        notes.insert(0, LEAKY_HEADER)
    if mode == "approximate_pit":
        notes.insert(0, f"approximate PIT: first_seen assumed = date + {p.assume_lag_days} days, not observed")
    if any(r["count"] is None for r in rows):
        notes.append("Null days are unknown, not zero; they reduce coverage and are excluded from baselines.")
    by_day = sorted((r for r in rows if r["count"] is not None), key=lambda r: r["date"])
    run = 0
    for r in by_day:
        if r["count"] != 0:
            break
        run += 1
    if run >= 30 and p.tracking_start is None:
        notes.append(f"Series starts with {run} zero-count days; if tracking had not begun, "
                     "pass --tracking-start so they are treated as unknown, not zero.")
    return notes


def analyze(chatter_rows: Sequence[dict[str, Any]], price_rows: Sequence[dict[str, Any]],
            **overrides: Any) -> dict[str, Any]:
    """Run the full point-in-time lead-lag analysis and return the JSON-ready result dict."""
    p = Params(**overrides).validated()
    rows, mode = _prepare_chatter(chatter_rows, p)
    prices = sorted(price_rows, key=lambda r: r["date"])
    if len(prices) < 100:
        raise InputError("need at least 100 price bars")
    for r in prices:
        close = r["close"]
        if isinstance(close, bool) or not isinstance(close, (int, float)) or not math.isfinite(close) or close <= 0:
            raise InputError(f"price bar {r['date']}: close must be a finite positive number, got {close!r}")
    bar_dates = [r["date"] for r in prices]
    closes = [r["close"] for r in prices]
    index = VintageIndex(rows)

    def coverage(bar: int, window: int) -> float:
        """Share of days in bar+-window with a value visible when the window closes (not the final value)."""
        d0, d1 = bar_dates[max(0, bar - window)], bar_dates[min(len(bar_dates) - 1, bar + window)]
        span = (d1 - d0).days + 1
        known = sum(index.is_known(d0 + timedelta(days=k), d1, p.tracking_start) for k in range(span))
        return known / span

    price_events = detect_price_events(closes, p.price_z)
    chat_events = detect_chatter_events(index, p)
    chat_bars = []
    for effective, _ in chat_events:
        b = bisect.bisect_left(bar_dates, effective)
        if b < len(bar_dates):  # events after the last bar are dropped
            chat_bars.append(b)
    price_on = episode_onsets(price_events, p.merge_gap)
    chat_on = episode_onsets(chat_bars, p.merge_gap)

    n = len(bar_dates)
    wmax = max(p.windows)
    dev_seg = Segment(0, int(n * (1 - p.holdout_frac)) - 1)
    hold_seg = Segment(dev_seg.end + 1 + wmax, n - 1)
    dev_alpha = ALPHA / len(p.windows)
    dev_stats = _segment_result(price_on, chat_on, dev_seg, p.windows, coverage, dev_alpha, p)

    usable = [s for s in dev_stats if s["verdict"] != "inconclusive"]
    selected = None
    holdout: dict[str, Any] | None = None
    if windows_contradict(s["verdict"] for s in dev_stats):
        verdict, reason = "inconclusive", "contradictory across windows"
    elif not usable:
        verdict, reason = "inconclusive", "every window is inconclusive on the development segment"
    else:
        selected = min(usable, key=lambda s: (s["p_link"], s["window"]))
        hold = _segment_result(price_on, chat_on, hold_seg, [selected["window"]], coverage, ALPHA, p)[0] \
            if hold_seg.length > 0 else None
        holdout = hold
        if hold is None:
            verdict, reason = "inconclusive", "holdout too thin"
        elif hold["verdict"] == selected["verdict"] and hold["verdict"] != "inconclusive":
            verdict, reason = hold["verdict"], "replicated on the holdout segment"
        elif hold["verdict"] == "inconclusive" and hold["reason"] == "too few events":
            verdict, reason = "inconclusive", "holdout too thin"
        else:
            verdict, reason = "inconclusive", (
                f"not replicated out of sample (dev {selected['verdict']}, holdout {hold['verdict']})")

    def seg_info(seg: Segment) -> dict[str, Any]:
        return {"bars": [seg.start, seg.end], "start_date": bar_dates[seg.start].isoformat() if seg.length > 0 else None,
                "end_date": bar_dates[seg.end].isoformat() if seg.length > 0 else None}

    params = asdict(p)
    params["tracking_start"] = p.tracking_start.isoformat() if p.tracking_start else None
    params["windows"] = list(p.windows)
    return {
        "mode": mode,
        "parameters": params,
        "counts": {"price_events": len(price_events), "chatter_events": len(chat_events),
                   "price_episodes": len(price_on), "chatter_episodes": len(chat_on)},
        "windows": dev_stats,
        "selected_window": selected["window"] if selected else None,
        "dev": {**seg_info(dev_seg), "alpha_per_window": dev_alpha},
        "holdout": ({**seg_info(hold_seg), "alpha": ALPHA, **holdout} if holdout else seg_info(hold_seg)),
        "verdict": verdict,
        "reason": reason,
        "caveats": _caveats(mode, rows, p),
    }


# ---------------------------------------------------------------- reporting and CLI

def format_report(res: dict[str, Any]) -> str:
    """Human-readable report."""
    lines = ["Chatter lead-lag report", f"mode: {res['mode']}"]
    if res["mode"] == "leaky":
        lines.append(LEAKY_HEADER)
    c = res["counts"]
    lines.append(f"events: price {c['price_events']}, chatter {c['chatter_events']}; "
                 f"episodes: price {c['price_episodes']}, chatter {c['chatter_episodes']}")
    d = res["dev"]
    lines.append(f"development bars {d['bars'][0]}-{d['bars'][1]} ({d['start_date']} .. {d['end_date']}), "
                 f"alpha per window {d['alpha_per_window']:.4f}")
    lines.append("window matched chat_first price_first simul inconcl miss false_alarm p_link  p_sign  verdict")
    for s in res["windows"]:
        pl = "   -  " if s["p_link"] is None else f"{s['p_link']:.4f}"
        lines.append(f"{s['window']:>6} {s['matched']:>7} {s['chatter_first']:>10} {s['price_first']:>11} "
                     f"{s['simultaneous']:>5} {s['inconclusive']:>7} {s['miss']:>4} {s['false_alarm']:>11} "
                     f"{pl:>6} {s['p_sign']:.4f}  {s['verdict']} ({s['reason']})")
    sel = res["selected_window"]
    if sel is not None:
        h = res["holdout"]
        b = next(s for s in res["windows"] if s["window"] == sel)["baselines"]
        lift = "n/a" if b["lift"] is None else f"{b['lift']:.2f}"
        lines.append(f"selected window W={sel}; baselines on dev: base_rate {b['base_rate']:.3f}, "
                     f"chatter_hit_rate {b['chatter_hit_rate']:.3f}, lift {lift}, "
                     f"price_only_hit_rate {b['price_only_hit_rate']:.3f}")
        if "verdict" in h:
            lines.append(f"holdout bars {h['bars'][0]}-{h['bars'][1]}: {h['verdict']} ({h['reason']}); "
                         f"matched {h['matched']}, chatter_first {h['chatter_first']}, price_first "
                         f"{h['price_first']}, p_link {h['p_link']}")
    lines.append(f"VERDICT: {res['verdict']} ({res['reason']})")
    lines.extend(f"caveat: {note}" for note in res["caveats"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; exit code 2 on input errors, 0 otherwise."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chatter", required=True, help="chatter.csv (date,count[,first_seen])")
    ap.add_argument("--prices", required=True, help="prices.csv (date,close)")
    ap.add_argument("--assume-lag-days", type=int, help="only if first_seen is absent: first_seen = date + N")
    ap.add_argument("--tracking-start", help="ISO date; earlier chatter days are unknown, not zero")
    ap.add_argument("--price-z", type=float, default=3.0)
    ap.add_argument("--chatter-z", type=float, default=3.0)
    ap.add_argument("--min-count", type=int, default=5)
    ap.add_argument("--merge-gap", type=int, default=2)
    ap.add_argument("--windows", default="1,3,5,10", help="comma-separated bar windows")
    ap.add_argument("--holdout-frac", type=float, default=0.4)
    ap.add_argument("--placebo-n", type=int, default=500)
    ap.add_argument("--placebo-seed", type=int, default=12345)
    ap.add_argument("--leaky", action="store_true", help="demonstrate look-ahead; not valid evidence")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args(argv)
    try:
        res = analyze(
            load_chatter(a.chatter), load_prices(a.prices),
            price_z=a.price_z, chatter_z=a.chatter_z, min_count=a.min_count, merge_gap=a.merge_gap,
            windows=tuple(int(w) for w in a.windows.split(",")), holdout_frac=a.holdout_frac,
            placebo_n=a.placebo_n, placebo_seed=a.placebo_seed, tracking_start=a.tracking_start,
            assume_lag_days=a.assume_lag_days, leaky=a.leaky)
    except (InputError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res, indent=2) if a.json else format_report(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
