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
jump followed by a smaller echo the next day. Unless stated, a value is first seen on its own date.

| Scenario | Planted structure | Known answer | Pitfall it demonstrates |
|---|---|---|---|
| `chatter_leads` | 85% of shocks are preceded by a spike 1-3 bars earlier, plus 6 orphan spikes | `chatter_leads` | Basic lead, with misses and false alarms counted rather than ignored |
| `price_leads` | spikes follow shocks by 1-3 bars | `price_leads` | The mirror image: chatter that reacts to price must not be read as a signal |
| `simultaneous` | spike on the shock date (Monday shocks: Saturday, Sunday or Monday) | `simultaneous` | Daily bars cannot split one bar; weekend chatter lands in the Monday bar |
| `no_link` | 36 spikes at random days, independent of the 36 shocks | `no_link_visible` | Chance coincidences: placebo shifts show matching counts no higher than luck |
| `late_ingest` | dated like a lead (2-3 bars early) but each value first seen 7 days after its date | point in time: `price_leads`; `--leaky`: `chatter_leads` | Look-ahead trap: dating by publication day makes a late-ingested series look predictive |
| `null_gaps` | like `chatter_leads`, but about 60% of days around each shock are null | `inconclusive` | Null is unknown, not zero: poor coverage must not become "no chatter, so a miss" |
| `sparse` | 240 days, 4 shocks, 4 leading spikes | `inconclusive` | Too few events to conclude anything, even though every spike leads |
| `untracked_start` | like `chatter_leads`, but counts are 0 for the first 120 days (tracking had not started) | `chatter_leads` with `--tracking-start`; more misses reported without it | A zero before tracking began is not evidence of silence |

`run_examples.py` also has unit checks: `pit_view` returns the first vintage before a revision is seen and the
revised one afterwards; a baseline never uses a revision first seen later; a series with 30% null days gives the
identical mean, std and z-score as the compact series with the same non-null values (and zero-filling would not);
a missing `first_seen` column is refused unless `--assume-lag-days` is given (the run is then labelled
`approximate_pit`); the CSV round trip keeps nulls as nulls; a chatter onset 2 bars before and another 2 bars
after one price onset is one `ambiguous` match, never `chatter_first` (equal distances are not ranked by the sign
of the lag); `price_z`, `chatter_z`, `min_count` and `merge_gap` are validated and a duplicated price date is
rejected.

## Scope

The code analyzes **daily aggregate counts**: one number per date, with the day it was first seen. It does not
load individual news items or the time they were published or received, so it cannot test any order that depends
on article-level timestamps. Later revisions and backfills of a day's count are used only from their own
`first_seen` onward, never retroactively.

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
2024-01-05,21,2024-01-05
2024-01-06,,2024-01-06        <- empty count = null = unknown, never zero
2024-01-06,19,2024-01-09      <- a later vintage of the same date (a revision)
```

- `date` is the day the count refers to (publication day), `count` an integer, `first_seen` the day the value
  became available to you (on or after `date`). Several rows per date are vintages; the point-in-time view at
  time `t` takes, per date, the latest vintage with `first_seen <= t`.
- Without a `first_seen` column the analyzer refuses to run unless `--assume-lag-days N` is given; it then uses
  `first_seen = date + N` and labels the result `approximate_pit`. `N` must be 0 or more.

`prices.csv` - daily closes of your own price source, trading days only. Each close must be a finite positive
number, and each date may appear only once (a repeated date is rejected with an error); NaN and infinite values
are rejected with an error too:

```
date,close
2024-01-01,100.0000
```

`truth.json` (written next to the CSVs by `--out`) records the scenario, the known verdict, the shock dates and the
spike dates. The analyzer never reads it.
