# Runnable examples for `chatter-lead-lag`

These examples answer one question on **fictional, generated data with a known planted answer**: does the
analysis code recover that answer, including the answer "no link"?

- `lead_lag.py` - the analyzer (library and CLI, Python 3.10+, standard library only).
- `synth.py` - seeded generator for the fictional ticker `FAKE` (daily data from 2024-01-01).
- `run_examples.py` - generates every scenario in memory, analyzes it and compares with `expected.json`.
- `expected.json` - the known answer per scenario, the fixed seed and the stress thresholds.

All data is fictional and produced at run time by `random.Random(seed)`. No data files are committed.
Passing these examples shows that the code recovers **planted structure**. It does not show that any real
market effect exists, and it says nothing about how a real chatter source behaves.

## Run

```bash
python skills/chatter-lead-lag/examples/run_examples.py                 # about a second
python skills/chatter-lead-lag/examples/run_examples.py --stress 40     # 40 more seeds of no_link and chatter_leads
python skills/chatter-lead-lag/examples/run_examples.py --out /tmp/demo # also write the generated CSVs
python skills/chatter-lead-lag/examples/synth.py --scenario late_ingest --out /tmp/demo
python skills/chatter-lead-lag/examples/lead_lag.py --chatter /tmp/demo/late_ingest/chatter.csv \
       --prices /tmp/demo/late_ingest/prices.csv            # add --json, or --leaky to see the look-ahead trap
```

The script prints `PASS` or `FAIL` per check and exits 1 if any check fails.
`--stress N` runs seeds `1000..1000+N-1` (not the fixed seed 7) and requires a false-positive rate of at most
0.10 on `no_link` (a `chatter_leads` or `price_leads` verdict is a false positive) and a `chatter_leads` rate of
at least 0.85 on `chatter_leads`.

## Scenarios

Common setup: 730 calendar days, prices on Mon-Fri, 1% daily volatility, 36 price shocks (8-9% moves, at least
8 bars apart), chatter around 20 per day with weekend dips and noise. A chatter spike is a very large one-day
jump followed by a smaller echo the next day. Unless stated, a value is first seen at 09:30 on its own date, before
the default 16:00 bar close, so it is usable on its own bar (the generator writes `first_seen` with a time for
this reason: a bare date would make every value usable only from the next bar, see "Availability of `first_seen`").

| Scenario | Planted structure | Known answer | Pitfall it demonstrates |
|---|---|---|---|
| `chatter_leads` | 85% of shocks are preceded by a spike 1-3 bars earlier, plus 6 orphan spikes | `chatter_leads` | Basic lead, with misses and false alarms counted rather than ignored |
| `price_leads` | spikes follow shocks by 1-3 bars | `price_leads` | The mirror image: chatter that reacts to price must not be read as a signal |
| `simultaneous` | spike on the shock date (Monday shocks: Saturday, Sunday or Monday) | `simultaneous` | Daily bars cannot split one bar; weekend chatter lands in the Monday bar |
| `no_link` | 36 spikes at random days, independent of the 36 shocks | `no_link_visible` | Chance coincidences: placebo shifts show matching counts no higher than luck |
| `late_ingest` | dated like a lead (2-3 bars early) but each value first seen 7 days after its date (09:30) | point in time: `price_leads`; `--leaky`: `chatter_leads` | Look-ahead trap: dating by publication day makes a late-ingested series look predictive |
| `null_gaps` | like `chatter_leads`, but about 60% of days around each shock are null | `inconclusive` | Null is unknown, not zero: poor coverage must not become "no chatter, so a miss" |
| `sparse` | 240 days, 4 shocks, 4 leading spikes | `inconclusive` | Too few events to conclude anything, even though every spike leads |
| `untracked_start` | like `chatter_leads`, but counts are 0 for the first 120 days (tracking had not started) | `chatter_leads` with `--tracking-start`; more misses reported without it | A zero before tracking began is not evidence of silence |

`run_examples.py` also has unit checks: `pit_view` returns the first vintage before a revision is seen and the
revised one afterwards (a date-only `first_seen` counts from the next bar); a baseline never uses a revision first
seen later; a series with 30% null days gives the
identical mean, std and z-score as the compact series with the same non-null values (and zero-filling would not);
a missing `first_seen` column is refused unless `--assume-lag-days` is given (the run is then labelled
`approximate_pit`); the CSV round trip keeps nulls as nulls; a day with several versions inside one bar counts as
its last version (400 at 15:00 then 10 at 15:30 is no event, 10 then 400 is one, 400 then 10 after the close
is still an event); an event is judged against the baseline known at the bar that receives it, not at the earlier
date on which the value became usable; matching does not depend on the direction of time
(price `[40, 42, 46]`, chatter `[41, 44, 49, 50]`, window 4 gives 3 matches, and so does the same case reflected
around 99, price `[53, 57, 59]`, chatter `[49, 50, 55, 58]`; 300 random cases are also compared with a brute force
over every matching); the matching uses as many pairs as possible, then the least total distance, and a pair is
`ambiguous` only if some equally good matching does not contain it (a chatter onset 2 bars before and another 2
bars after one price onset is one `ambiguous` match, never `chatter_first`), while a pair that every best
matching contains keeps its direction (price `[40, 44]`, chatter `[42, 49]`, window 5: both pairs are forced);
an export made after the close does not touch that day's signal (a spike and a price shock on the same date are
`simultaneous` only if the spike was first seen at or before the bar close; a bare date or a later time makes the
pair `price_first`); `price_z`, `chatter_z`, `min_count`, `merge_gap` and `bar_close` are validated and a
duplicated price date is rejected.

## Availability of `first_seen`

One rule is used everywhere `first_seen` is read (event detection, trailing baselines, coverage, revisions). The
decision time of a daily bar is its close, `--bar-close` (default `16:00`, exchange-local):

| `first_seen` | usable from |
|---|---|
| a bare date `2024-03-01` | the **next** price bar (a bare date cannot tell a morning pull from an after-close export) |
| a timestamp at or before the close, `2024-03-01T15:30` | the bar of the same day |
| a timestamp after the close, `2024-03-01T20:00` | the next price bar |
| any date or time on a weekend or holiday | the next price bar |

Timestamps are exchange-local wall-clock time without a UTC offset; a value with an offset (`+00:00`, `Z`) is
rejected rather than guessed, because a fixed offset would be wrong for half of the year around daylight saving
time. The close time is given in whole seconds (`16:00` or `16:00:30`); a fraction of a second is rejected with an error, so the value in the report is always exactly the one that was used. There is one close time for all bars: early-close days are not modeled, so for such data set `--bar-close` to
the earliest close. `--assume-lag-days N` produces a bare date `date + N`, so even `N = 0` makes a value usable
from the next bar.

## Scope

The code analyzes **daily aggregate counts**: one number per date, with when it was first seen (a date, or a date
with a time of day). It does not
load individual news items or the time they were published or received, so it cannot test any order that depends
on article-level timestamps. Later revisions and backfills of a day's count are used only from their own
`first_seen` onward, never retroactively. At the close of a bar each day counts as its latest version usable by
then (several versions inside one bar: the last one), and a chatter event is judged on the bar that receives it,
with its trailing baseline taken as of that bar (a weekend or holiday value falls to the next bar).

## Tuned generator parameters

The first version of the generator (6-7% shocks, spikes of 6x) was too weak to be detected reliably, because the
trailing baselines already contain earlier shocks and spikes and so inflate the standard deviation. The generator
now uses 8-9% shocks and 25x spikes. `late_ingest` leads by 2-3 bars (not 1-3) so that the delayed series trails
by 2-3 bars, inside the 3-bar window. The analyzer was not changed to fit the answers. Detection thresholds,
windows and tests are the method defaults.

## CSV formats

`chatter.csv` - one row per vintage of a day:

```
date,count,first_seen
2024-01-05,21,2024-01-05T09:30    <- seen before the close: usable on the 2024-01-05 bar
2024-01-06,,2024-01-06            <- empty count = null = unknown, never zero; bare date: usable from the next bar
2024-01-06,19,2024-01-09          <- a later vintage of the same date (a revision), usable from 2024-01-10
2024-01-08,40,2024-01-08T20:15    <- exported after the 16:00 close: usable from the 2024-01-09 bar
```

- `date` is the day the count refers to (publication day), `count` an integer, `first_seen` when the value
  became available to you (on or after `date`): a bare date or an exchange-local `YYYY-MM-DDTHH:MM` (see
  "Availability of `first_seen`"). Several rows per date are vintages; the point-in-time view at the close of a
  bar takes, per date, the latest vintage already usable by then.
- Without a `first_seen` column the analyzer refuses to run unless `--assume-lag-days N` is given; it then uses
  `first_seen = date + N` (a bare date) and labels the result `approximate_pit`. `N` must be 0 or more.

`prices.csv` - daily closes of your own price source, trading days only. Each close must be a finite positive
number, and each date may appear only once (a repeated date is rejected with an error); NaN and infinite values
are rejected with an error too:

```
date,close
2024-01-01,100.0000
```

`truth.json` (written next to the CSVs by `--out`) records the scenario, the known verdict, the shock dates and the
spike dates. The analyzer never reads it.
