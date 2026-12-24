#!/usr/bin/env python3
"""Point-in-time lead-lag analysis: did chatter appear before, after or with a price move?

Inputs (CSV, any source):
  chatter.csv  date,count,first_seen   (empty count = null = unknown, never zero;
                                        several rows per date = vintages/revisions;
                                        first_seen is YYYY-MM-DD or YYYY-MM-DDTHH:MM)
  prices.csv   date,close              (daily closes of your own price source)

Availability rule (one rule for every use of first_seen): a value is usable at the close of a price bar
only if it was seen by then. A date-only first_seen has no time of day, so it is usable only from the
NEXT price bar (an export made after the close must not look available on the same day). A first_seen with a
time (exchange-local wall clock, no UTC offset) is compared with the bar close time (--bar-close, default
16:00): at or before it the value is usable on that bar, after it only from the next bar.

Versions: for each day the bar sees the latest version usable at its close; several versions of one day inside the
same bar count as the last one. A chatter event is judged on the bar that receives it (weekend or holiday values
fall to the next bar) with the trailing baseline taken as of that bar.

Scope: the code analyzes daily aggregate counts (one number per date, with when it was first seen).
It does not load individual news items or their publication or receipt times.

Library API: analyze(chatter_rows, price_rows, **params) -> dict, load_chatter, load_prices, pit_view,
available_from.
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
from collections import deque
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Iterable, Sequence

LEAKY_HEADER = "LEAKY (publication-time, final values): not valid evidence"
DEFAULT_BAR_CLOSE = time(16, 0)  # exchange-local close of a price bar; see the availability rule above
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

    price_z: float = 3.0      # finite, > 0
    chatter_z: float = 3.0    # finite, > 0
    min_count: int = 5        # whole number >= 1
    merge_gap: int = 2        # whole number of bars, 0 .. longest window
    windows: tuple[int, ...] = (1, 3, 5, 10)
    holdout_frac: float = 0.4
    placebo_n: int = 500
    placebo_seed: int = 12345
    tracking_start: date | None = None
    assume_lag_days: int | None = None
    bar_close: time = DEFAULT_BAR_CLOSE  # time of day a first_seen timestamp is compared with
    leaky: bool = False

    def validated(self) -> "Params":
        """Normalise and sanity-check the values."""
        if isinstance(self.tracking_start, str):
            self.tracking_start = date.fromisoformat(self.tracking_start)
        if isinstance(self.bar_close, str):
            try:
                self.bar_close = time.fromisoformat(self.bar_close.strip())
            except ValueError as exc:
                raise InputError(f"bar_close must be a time of day such as 16:00, got {self.bar_close!r}") from exc
        if not isinstance(self.bar_close, time) or self.bar_close.tzinfo is not None:
            raise InputError(f"bar_close must be a time of day such as 16:00 (exchange-local, no UTC offset), "
                             f"got {self.bar_close!r}")
        if self.bar_close.microsecond:
            raise InputError(f"bar_close must be whole seconds (no fraction of a second), got {self.bar_close!r}")
        self.windows = tuple(sorted({int(w) for w in self.windows}))
        if not self.windows or self.windows[0] < 1:
            raise InputError("windows must be positive integers")
        for name in ("price_z", "chatter_z"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value) or value <= 0:
                raise InputError(f"{name} must be a finite number greater than 0 (a z-score threshold), "
                                 f"got {value!r}")
            setattr(self, name, float(value))
        if isinstance(self.min_count, bool) or not isinstance(self.min_count, int) or self.min_count < 1:
            raise InputError(f"min_count must be a whole number of at least 1 (a chatter event needs at "
                             f"least one mention), got {self.min_count!r}")
        if isinstance(self.merge_gap, bool) or not isinstance(self.merge_gap, int) \
                or not 0 <= self.merge_gap <= self.windows[-1]:
            raise InputError(f"merge_gap must be a whole number of bars from 0 (no merging) up to the "
                             f"longest window ({self.windows[-1]}): a larger gap would fuse episodes "
                             f"further apart than the matching window, got {self.merge_gap!r}")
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


def _parse_seen(text: str, where: str) -> date | datetime:
    """first_seen: a date (YYYY-MM-DD) or an exchange-local datetime without a UTC offset."""
    text = text.strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        seen = datetime.fromisoformat(text)
    except ValueError as exc:
        raise InputError(f"{where}: bad first_seen {text!r}; use YYYY-MM-DD or YYYY-MM-DDTHH:MM "
                         "(exchange-local time, no UTC offset)") from exc
    if seen.tzinfo is not None:
        raise InputError(f"{where}: first_seen {text!r} carries a UTC offset; write the exchange-local wall-clock "
                         "time without an offset so it can be compared with the bar close time (--bar-close)")
    return seen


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
            seen = _parse_seen(line["first_seen"], where) if has_seen else None
            if seen is not None and (seen.date() if isinstance(seen, datetime) else seen) < day:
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
    _reject_duplicate_dates(rows, path)
    return rows


def _reject_duplicate_dates(rows: Sequence[dict[str, Any]], where: str) -> None:
    """Daily closes must be unique per date: a repeated date has no defined close. rows must be date-sorted."""
    for prev, cur in zip(rows, rows[1:]):
        if prev["date"] == cur["date"]:
            raise InputError(f"{where}: duplicate price date {cur['date'].isoformat()}; "
                             "keep exactly one close per day")


# ---------------------------------------------------------------- point-in-time view

def available_from(first_seen: date | datetime, bar_close: time = DEFAULT_BAR_CLOSE) -> date:
    """First calendar date whose bar close can use a value seen at `first_seen` (the availability rule).

    A date-only first_seen carries no time of day, so the value is usable only from the next day's bar: an
    export made after the close must not look available on the same day. A first_seen with a time (exchange-local,
    no UTC offset) is compared with `bar_close`: at or before it the value is usable on that day's bar, after it
    only from the next day's. A date that is not a trading day maps to the next bar by the usual date lookup.
    """
    if isinstance(first_seen, datetime):
        if first_seen.tzinfo is not None:
            raise InputError(f"first_seen {first_seen.isoformat()} carries a UTC offset; use exchange-local time")
        day = first_seen.date()
        return day if first_seen.time() <= bar_close else day + timedelta(days=1)
    return first_seen + timedelta(days=1)


def _seen_instant(first_seen: date | datetime) -> datetime:
    """Ordering key between vintages: a date-only first_seen means 'some time that day', read as its end."""
    if isinstance(first_seen, datetime):
        return first_seen
    return datetime.combine(first_seen, time.max)


def pit_view(vintages: Iterable[dict[str, Any]], as_of: date,
             bar_close: time = DEFAULT_BAR_CLOSE) -> dict[date, int | None]:
    """Chatter as known at the close of bar `as_of`: per date, the latest vintage available by then.

    A vintage is available on `available_from(first_seen, bar_close)`: a date-only first_seen counts from the
    next day, a timestamp from its own day only if it is at or before `bar_close`.
    Dates with no vintage visible yet are absent; a visible null is kept as None.
    """
    best: dict[date, tuple[tuple[date, datetime], dict[str, Any]]] = {}
    for v in vintages:
        avail = available_from(v["first_seen"], bar_close)
        if avail <= as_of:
            key = (avail, _seen_instant(v["first_seen"]))
            cur = best.get(v["date"])
            if cur is None or key >= cur[0]:
                best[v["date"]] = (key, v)
    return {d: v["count"] for d, (_, v) in best.items()}


class VintageIndex:
    """Fast per-date vintage lookup: value_at(day, t) = what we knew about `day` at the close of bar t.

    Every vintage is keyed by the date it becomes available (`available_from`), not by its raw first_seen.
    """

    def __init__(self, rows: Sequence[dict[str, Any]], bar_close: time = DEFAULT_BAR_CLOSE) -> None:
        grouped: dict[date, list[tuple[date, datetime, int | None]]] = {}
        for r in rows:
            grouped.setdefault(r["date"], []).append(
                (available_from(r["first_seen"], bar_close), _seen_instant(r["first_seen"]), r["count"]))
        self._seen: dict[date, list[date]] = {}
        self._counts: dict[date, list[int | None]] = {}
        for d, items in grouped.items():
            items.sort(key=lambda it: it[:2])  # stable: file order breaks exact ties
            self._seen[d] = [it[0] for it in items]
            self._counts[d] = [it[2] for it in items]

    def days(self) -> list[date]:
        return sorted(self._seen)

    def vintages(self, day: date) -> list[tuple[date, int | None]]:
        """(date the vintage becomes available, count) in availability order."""
        return list(zip(self._seen[day], self._counts[day]))

    def value_at(self, day: date, as_of: date) -> int | None:
        """Count of `day` usable at the close of bar `as_of`; None if unknown, null or not yet available."""
        seen = self._seen.get(day)
        if not seen:
            return None
        i = bisect.bisect_right(seen, as_of)
        return self._counts[day][i - 1] if i else None

    def is_known(self, day: date, as_of: date, tracking_start: date | None) -> bool:
        """True if `day` had a non-null value usable at the close of bar `as_of` and lies inside the tracked period."""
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
    """Mean/std/count of log1p(count) over days day-60..day-1 as usable at the close of bar `as_of`.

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


def detect_chatter_events(index: VintageIndex, p: Params, bar_dates: Sequence[date]) -> list[tuple[date, date]]:
    """Return (bar_date, day) per chatter event, using only what is usable at the close of that bar.

    A vintage becomes usable on `available_from`, and the first price bar on or after that date is the bar that
    receives it (a weekend or holiday falls to the next bar). Each such bar is a decision time: the count of
    `day` is the latest version usable at that bar's close (several versions inside one bar: the last one
    counts), and the baseline is taken as of the same bar, not as of the earlier availability date. The first
    bar whose count passes the thresholds is the event; vintages that become usable after the last bar are
    ignored.
    """
    events = []
    for day in index.days():
        if p.tracking_start is not None and day < p.tracking_start:
            continue
        receiving = sorted({bar_dates[b] for avail, _ in index.vintages(day)
                            if (b := bisect.bisect_left(bar_dates, avail)) < len(bar_dates)})
        for bar in receiving:
            count = index.value_at(day, bar)
            if count is None or count < p.min_count:
                continue
            mean, std, n = baseline_stats(index, day, bar, p.tracking_start)
            if n >= MIN_BASELINE_DAYS and chatter_z(count, mean, std) >= p.chatter_z:
                events.append((bar, day))
                break
    return events


def event_bars(events: Iterable[tuple[date, date]], bar_dates: Sequence[date]) -> list[int]:
    """Bar index of each chatter event: the first bar on or after its effective date; later events are dropped."""
    bars = []
    for effective, _ in events:
        b = bisect.bisect_left(bar_dates, effective)
        if b < len(bar_dates):
            bars.append(b)
    return bars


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


def _optimal_pairs(edges: Sequence[tuple[int, int, int]]) -> tuple[int, list[tuple[int, int]]]:
    """Most pairs first, then least total distance, over edges (price_index, chatter_index, distance).

    Successive shortest paths on a unit-capacity flow network; returns (total distance, pairs).
    """
    prices = sorted({i for i, _, _ in edges})
    chats = sorted({j for _, j, _ in edges})
    p_node = {i: 1 + k for k, i in enumerate(prices)}
    c_node = {j: 1 + len(prices) + k for k, j in enumerate(chats)}
    src, snk = 0, 1 + len(prices) + len(chats)
    to: list[int] = []
    cap: list[int] = []
    cost: list[int] = []
    adj: list[list[int]] = [[] for _ in range(snk + 1)]

    def add(u: int, v: int, c: int) -> int:
        adj[u].append(len(to))
        to.append(v)
        cap.append(1)
        cost.append(c)
        adj[v].append(len(to))
        to.append(u)
        cap.append(0)
        cost.append(-c)
        return len(to) - 2

    for i in prices:
        add(src, p_node[i], 0)
    for j in chats:
        add(c_node[j], snk, 0)
    pair_edge = {add(p_node[i], c_node[j], d): (i, j) for i, j, d in edges}
    total = 0
    while True:
        dist = [math.inf] * (snk + 1)
        dist[src] = 0
        via = [-1] * (snk + 1)
        queue, queued = deque([src]), {src}
        while queue:
            u = queue.popleft()
            queued.discard(u)
            for e in adj[u]:
                if cap[e] and dist[u] + cost[e] < dist[to[e]]:
                    dist[to[e]] = dist[u] + cost[e]
                    via[to[e]] = e
                    if to[e] not in queued:
                        queue.append(to[e])
                        queued.add(to[e])
        if dist[snk] == math.inf:
            break
        v = snk
        while v != src:
            e = via[v]
            cap[e] -= 1
            cap[e ^ 1] += 1
            v = to[e ^ 1]
        total += int(dist[snk])
    return total, [pair for e, pair in pair_edge.items() if cap[e] == 0]


def _components(edges: Sequence[tuple[int, int, int]]) -> list[list[tuple[int, int, int]]]:
    """Split edges into connected components (a price and a chatter onset are linked by an edge)."""
    parent: dict[tuple[str, int], tuple[str, int]] = {}

    def find(x: tuple[str, int]) -> tuple[str, int]:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j, _ in edges:
        parent[find(("p", i))] = find(("c", j))
    groups: dict[tuple[str, int], list[tuple[int, int, int]]] = {}
    for edge in edges:
        groups.setdefault(find(("p", edge[0])), []).append(edge)
    return list(groups.values())


def _same_optimum(edges: Sequence[tuple[int, int, int]], size: int, cost: int) -> bool:
    """True if these edges, what is left of a component, still reach its optimum (size, total distance)."""
    rest_cost, rest = _optimal_pairs(edges)
    return (len(rest), rest_cost) == (size, cost)


@dataclass(frozen=True)
class Matching:
    """Result of match_onsets.

    pairs: (price_index, chatter_index, ambiguous) of one optimal matching, ordered by distance. Which optimal
        matching is shown carries no meaning; the pairs flagged ambiguous must not be read for direction.
    open_price: one entry per price onset left without a partner. The entry lists the price indices that may be
        the one left over, that is those some optimal matching leaves unmatched. A price onset that every optimal
        matching pairs is never listed.
    """

    pairs: list[tuple[int, int, bool]]
    open_price: list[tuple[int, ...]]


def match_onsets(price_on: Sequence[int], chat_on: Sequence[int], window: int) -> Matching:
    """Pair price and chatter onsets within +-window bars; the policy does not depend on the direction of time.

    Policy: use as many pairs as possible, and among such matchings the least total |lag|. A pair is
    unambiguous only if every matching of that kind contains it. If several matchings are equally good, the
    pairs they disagree on are flagged ambiguous: they are matched, but their direction must not be counted as
    chatter_first or price_first. The size, the set of unambiguous pairs and the left-over counts are properties
    of the onsets alone, so reflecting the series in time gives the same result with every lag sign reversed.

    chatter_index points into sorted(chat_on); lag = chatter onset - price onset.
    """
    chat = sorted(chat_on)
    edges: list[tuple[int, int, int]] = []
    for i, p in enumerate(price_on):
        lo = bisect.bisect_left(chat, p - window)
        hi = bisect.bisect_right(chat, p + window)
        edges.extend((i, j, abs(chat[j] - p)) for j in range(lo, hi))
    linked = {i for i, _, _ in edges}
    open_price: list[tuple[int, ...]] = [(i,) for i in range(len(price_on)) if i not in linked]
    pairs: list[tuple[int, int, bool, int]] = []
    for comp in _components(edges):
        best_cost, best = _optimal_pairs(comp) if len(comp) > 1 else (comp[0][2], [comp[0][:2]])
        dist = {(i, j): d for i, j, d in comp}
        # A pair is arbitrary if the matching can lose it and stay as large and as short.
        flags = {pair: len(comp) > 1 and _same_optimum([e for e in comp if e[:2] != pair], len(best), best_cost)
                 for pair in best}
        for pair in best:
            pairs.append((pair[0], pair[1], flags[pair], dist[pair]))
        comp_prices = sorted({i for i, _, _ in comp})
        left = len(comp_prices) - len(best)
        if left:  # only a price that some best matching does without may be the one left over
            spare = tuple(i for i in comp_prices
                          if _same_optimum([e for e in comp if e[0] != i], len(best), best_cost))
            open_price.extend([spare] * left)
    pairs.sort(key=lambda t: (t[3], t[0], t[1]))
    return Matching([(i, j, amb) for i, j, amb, _ in pairs], open_price)


def match_episodes_flagged(price_on: Sequence[int], chat_on: Sequence[int],
                           window: int) -> list[tuple[int, int, bool]]:
    """(price_index, chatter_index, ambiguous) for one optimal matching; see match_onsets for the policy."""
    return match_onsets(price_on, chat_on, window).pairs


def match_episodes(price_on: Sequence[int], chat_on: Sequence[int], window: int) -> list[tuple[int, int]]:
    """Same matching as match_episodes_flagged, as (price_index, chatter_index) pairs only."""
    return [(i, j) for i, j, _ in match_episodes_flagged(price_on, chat_on, window)]


def matching_size(price_on: Sequence[int], chat_on: Sequence[int], window: int) -> int:
    """Number of pairs of a maximum matching (the size match_onsets uses), by a linear greedy pass.

    Every price onset reaches the chatter onsets in [p - window, p + window], intervals of equal width, so taking
    for each price onset in time order the earliest chatter onset still free is optimal.
    """
    chat = sorted(chat_on)
    size = j = 0
    for p in sorted(price_on):
        while j < len(chat) and chat[j] < p - window:
            j += 1
        if j < len(chat) and chat[j] <= p + window:
            size += 1
            j += 1
    return size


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
    return matching_size(_observed(price_on, seg, window), _observed(chat_on, seg, window), window)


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
    match = match_onsets(p_ok, c_ok, window)
    out = {"window": window, "matched": 0, "chatter_first": 0, "price_first": 0, "simultaneous": 0,
           "ambiguous": 0, "inconclusive": 0, "miss": 0, "false_alarm": 0}
    for i, j, tied in match.pairs:
        out["matched"] += 1
        lag = c_ok[j] - p_ok[i]
        if tied:  # an optimal matching could have chosen another partner: the direction is not evidence either way
            out["ambiguous"] += 1
        else:
            out["chatter_first" if lag < 0 else "simultaneous" if lag == 0 else "price_first"] += 1
    for candidates in match.open_price:  # a miss only if every onset that may be the unmatched one was well covered
        well_covered = all(coverage(p_ok[i], window) >= COVERAGE_MIN for i in candidates)
        out["miss" if well_covered else "inconclusive"] += 1
    out["false_alarm"] = len(c_ok) - out["matched"]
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
            if cur is None or _seen_instant(r["first_seen"] or r["date"]) >= _seen_instant(cur["first_seen"] or cur["date"]):
                last[r["date"]] = r
        # Deliberate look-ahead: the final value is stamped at the start of its own day, so it is usable on that
        # day's bar whatever the bar close time is.
        return [{"date": d, "count": r["count"], "first_seen": datetime.combine(d, time.min)}
                for d, r in last.items()], "leaky"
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
             "Events and coverage use only values visible by their first_seen, as of the bar that receives the event (the latest version usable at its close); a later revision or backfill counts "
             "only from its own first_seen onward, never retroactively.",
             "Availability rule: a date-only first_seen is usable only from the next price bar; a first_seen with a "
             f"time is usable on its own bar if it is at or before the bar close ({p.bar_close.strftime('%H:%M')}), "
             "otherwise from the next bar. An export made after the close never counts for that day's bar.",
             "Input is daily aggregate counts per date: individual news items and their publication or "
             "receipt times are not loaded, so no ordering by article time is tested."]
    if mode == "leaky":
        notes.insert(0, LEAKY_HEADER)
    if mode == "approximate_pit":
        notes.insert(0, f"approximate PIT: first_seen assumed = date + {p.assume_lag_days} days (date only, so usable "
                        "from the next price bar), not observed")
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
    _reject_duplicate_dates(prices, "prices")
    if len(prices) < 100:
        raise InputError("need at least 100 price bars")
    for r in prices:
        close = r["close"]
        if isinstance(close, bool) or not isinstance(close, (int, float)) or not math.isfinite(close) or close <= 0:
            raise InputError(f"price bar {r['date']}: close must be a finite positive number, got {close!r}")
    bar_dates = [r["date"] for r in prices]
    closes = [r["close"] for r in prices]
    index = VintageIndex(rows, p.bar_close)

    def coverage(bar: int, window: int) -> float:
        """Share of days in bar+-window with a value usable at the close of the window's last bar (not the final value)."""
        d0, d1 = bar_dates[max(0, bar - window)], bar_dates[min(len(bar_dates) - 1, bar + window)]
        span = (d1 - d0).days + 1
        known = sum(index.is_known(d0 + timedelta(days=k), d1, p.tracking_start) for k in range(span))
        return known / span

    price_events = detect_price_events(closes, p.price_z)
    chat_events = detect_chatter_events(index, p, bar_dates)
    chat_bars = event_bars(chat_events, bar_dates)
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

    caveats = _caveats(mode, rows, p)
    if any(s["ambiguous"] for s in dev_stats) or (holdout is not None and holdout["ambiguous"]):
        caveats.append("Some matched episodes could be paired in more than one equally good way (for example "
                       "chatter 2 bars before and 2 bars after one price onset, or two onsets that can swap "
                       "partners at the same total distance): they are counted as matched and ambiguous, never "
                       "as chatter_first or price_first.")

    params = asdict(p)
    params["tracking_start"] = p.tracking_start.isoformat() if p.tracking_start else None
    params["bar_close"] = p.bar_close.isoformat(timespec="minutes" if p.bar_close.second == 0 else "seconds")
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
        "caveats": caveats,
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
    lines.append("window matched chat_first price_first simul ambig inconcl miss false_alarm p_link  p_sign  verdict")
    for s in res["windows"]:
        pl = "   -  " if s["p_link"] is None else f"{s['p_link']:.4f}"
        lines.append(f"{s['window']:>6} {s['matched']:>7} {s['chatter_first']:>10} {s['price_first']:>11} "
                     f"{s['simultaneous']:>5} {s['ambiguous']:>5} {s['inconclusive']:>7} {s['miss']:>4} "
                     f"{s['false_alarm']:>11} "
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
    ap.add_argument("--chatter", required=True, help="chatter.csv (date,count[,first_seen]); first_seen is "
                    "YYYY-MM-DD (usable from the next bar) or YYYY-MM-DDTHH:MM exchange-local (compared with --bar-close)")
    ap.add_argument("--prices", required=True, help="prices.csv (date,close)")
    ap.add_argument("--bar-close", default="16:00", help="HH:MM (whole seconds) exchange-local close of a price bar; a first_seen "
                    "time at or before it counts for that day's bar, a later one for the next bar (default 16:00)")
    ap.add_argument("--assume-lag-days", type=int, help="only if first_seen is absent: first_seen = date + N "
                    "(date only, so usable from the next bar)")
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
            assume_lag_days=a.assume_lag_days, bar_close=a.bar_close, leaky=a.leaky)
    except (InputError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res, indent=2) if a.json else format_report(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
