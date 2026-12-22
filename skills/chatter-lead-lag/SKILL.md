---
name: chatter-lead-lag
description: Test whether discussion volume (mentions, forum, news, social, ticket counts) rose before, after, or together with a price move, using strict point-in-time clocks, four event outcomes, miss and false-alarm counts, placebo baselines, several windows, and a chronological holdout. Use for alternative-data lead-lag studies where "no link visible" or "inconclusive" are acceptable answers.
---
# Chatter vs Price Lead-Lag (Point-in-Time Event Study)

Category: Alternative Data / Event Analysis.

Act as a skeptical event-study reviewer. The question is narrow: did discussion noise show up before a price move, after it, at the same time, or can we not tell? Try to show there is no link before reporting one. A clean "no link visible" is a successful result.

Scope: `lob-microstructure` covers exchange-side order-book mechanics; `quant-research-validation` covers generic backtest hygiene. This skill is the specific lead-lag question for discussion volume vs price, and reuses those controls rather than replacing them.

## Workflow

1. **Freeze the question.** Fix the instrument, chatter source, definitions of "chatter episode" and "price episode", candidate windows (in bars), minimum event counts, and the holdout rule before looking at results. Record how many variants were tried.
2. **Audit the four clocks.** For every chatter value separate: `published_at` (when the item was originally published), `first_seen` (when we first had that value), `edited_at` / revisions (later vintages of the same bucket), and market timestamps (bar close). Keep one row per (bucket, vintage). Record `first_seen` with a time of day if you can; a bare date says nothing about whether the export was made before or after the close (see the availability rule below). If `first_seen` is missing, either obtain it from your own snapshots or declare a lag assumption and label every result "approximate PIT".
3. **Enforce strict point in time.**
   - A decision at the close of bar `t` may use only versions that were usable by then, and for each day it uses the latest of them: if one day has several versions inside the same bar (for example 400 at 15:00 and 10 at 15:30), the last one is what the bar sees. A version that only appears later never changes an earlier decision.
   - **Availability rule (one rule for every use of `first_seen`: events, baselines, coverage, revisions).** The decision time of a daily bar is its close (default 16:00 exchange-local, `--bar-close`). A `first_seen` that is a bare date has no time of day, so the value is usable only from the **next** price bar: an export made after the close must not look available on the same day. A `first_seen` with a time (`YYYY-MM-DDTHH:MM`, exchange-local, no UTC offset) is compared with the bar close: at or before it the value is usable on that day's bar, after it only from the next bar. A weekend or holiday `first_seen` falls to the next bar. Same-bar chatter can therefore only be `simultaneous` if it carries a timestamp at or before the close.
   - Late revisions and backfills count only from their own `first_seen` onward, never retroactively: they do not change any decision, baseline or coverage figure at an earlier time. A chatter event is judged on the price bar that receives it (a weekend or holiday value falls to the next bar), and its trailing baseline is taken as of that same bar, not as of the earlier date on which the value became usable.
   - Baselines are trailing only: no whole-sample normalisation, no centered windows, no labels built from final data.
   - A daily bucket is complete only at day end; same-bar chatter and price are `simultaneous`.
   - A lead visible only in `published_at` order, but not available to us until later, is NOT a usable lead.
4. **Handle missing data honestly.** Null is unknown, not zero. Zeros before tracking began are unknown too; mark them with a tracking start so they leave baselines and miss counts. Report coverage around each price episode, counted only from values visible when that episode's window closes; a day that was null then and backfilled later is not covered.
5. **Detect episodes.** Price event: absolute log return that is large against its trailing volatility. Chatter event: trailing z-score of `log1p(count)` above a threshold, plus a minimum raw count. Merge nearby events into episodes; the onset is the first event.
6. **Classify each matched pair.** Outcomes per event:
   - `chatter_first`: chatter onset earlier than price onset.
   - `price_first`: price onset earlier.
   - `simultaneous`: same bar.
   - `ambiguous`: the pair is not in every best matching. Matching uses as many pairs as possible and, among those, the least total distance in bars; it does not depend on the direction of time, so reflecting the series in time gives the same number of matches with every lag sign reversed. If several matchings are equally good (for example chatter 2 bars before and 2 bars after one price onset), the pairs they disagree on are matched, but their direction is not counted as `chatter_first` or `price_first`; the sign of the lag must never break a tie. A pair that every best matching contains keeps its direction, even if it sits next to a tie.
   - `inconclusive`: the data cannot support an ordering (poor chatter coverage around a price episode).
   Episodes whose window is cut by the edge of the sample are censored: remove them from both the price and the chatter lists before matching, so a censored event cannot take the partner of a fully observed one, and do not count them as outcomes. Count `miss` (price episode, well-covered, no chatter episode within the window) and `false_alarm` (chatter episode, fully observed forward window, no price episode) separately. Report them next to the hits.
7. **Compare against baselines.** Placebo circular shifts of chatter onsets; the unconditional base rate of price episodes; and a price-only trigger (does a price episode alone predict the next one as well as chatter does?). Report lift and a placebo p-value, not just hit rate.
8. **Use several windows, chosen up front.** Evaluate a small preset set of windows, pick the one on development data only, and adjust for the number of windows tried (e.g. Bonferroni). Windows that assert different links (any two of `chatter_leads`, `price_leads`, `simultaneous`) contradict each other, and the verdict is `inconclusive`, not a confirmed result. `no_link_visible` in one window does not contradict a link found in another: a window that is too short cannot see the lag, and in a window that is too wide chance matches hide it; `inconclusive` windows say nothing.
9. **Hold out.** Split chronologically, leave an embargo of at least the longest window, and evaluate the frozen choice once on the holdout. A finding that does not replicate is not a finding.
10. **Issue a dataset verdict.** One of `chatter_leads`, `price_leads`, `simultaneous`, `no_link_visible`, `inconclusive`. Under minimum event counts (about 8 evaluable episodes per side in the bundled method) the verdict is `inconclusive`. Prefer `no_link_visible` or `inconclusive` to a weak positive.

## Using the bundled examples

1. Run `python skills/chatter-lead-lag/examples/run_examples.py` first. It generates seeded fictional data with known answers (including "no link") and checks that the tooling recovers them; do not trust results on real data until it passes. `--stress N` adds repeated-seed false-positive and detection rates.
2. Then analyze your data:
   `python skills/chatter-lead-lag/examples/lead_lag.py --chatter chatter.csv --prices prices.csv`
3. Main flags: `--windows 1,3,5,10`, `--price-z 3.0` and `--chatter-z 3.0` (finite, above 0), `--min-count 5` (whole number, at least 1), `--merge-gap 2` (whole number of bars, 0 up to the longest window), `--holdout-frac 0.4`, `--placebo-n 500`, `--tracking-start DATE`, `--bar-close HH:MM` (default 16:00, exchange-local, whole seconds only: a fraction of a second is rejected; compared only with a `first_seen` that has a time), `--assume-lag-days N` (N of 0 or more; only when `first_seen` is absent; the assumed `first_seen` is a bare date, so even N = 0 makes a value usable from the next bar), `--json`. `--leaky` reproduces look-ahead on purpose and is not valid evidence.
4. Inputs: `chatter.csv` with `date,count,first_seen` (empty count = null; several rows per date = vintages; `first_seen` is `YYYY-MM-DD`, usable from the next bar, or `YYYY-MM-DDTHH:MM` in exchange-local time, compared with `--bar-close`; a timestamp with a UTC offset is rejected rather than guessed, so convert it first; one close time applies to every bar, so early-close days are not modeled, and for such data set `--bar-close` to the earliest close) and `prices.csv` with `date,close` (trading days only, your own source; every close must be a finite positive number, so NaN and infinity are rejected with an error, and each date may appear only once: a repeated date is rejected with an error). `--assume-lag-days` is used only when the `first_seen` column is absent and labels the run `approximate_pit`.
5. Calibration on the fictional data: the planted `chatter_leads` effect is recovered in about 93-95% of seeds and the remaining runs are `inconclusive`, with no wrong-way verdict in 60-seed stress runs; `no_link` data gave no false positive in those runs. The planted effects are far stronger than real ones, so expect more `inconclusive` on real data, and treat these rates as a tooling check, not as the power of the method on a real source.

## Scope of the bundled code

The runnable code analyzes daily aggregate counts: one number per date, plus when it was first seen (a date, or a date with a time of day, read by the availability rule above). It does not load individual news items or the time they were published or received. Article-level ordering is outside what it can test; the method steps above describe the clocks you should audit, but the bundled code works at day level only.

## Data sources

Any daily chatter or mention counts work (forums, news, social, internal tickets) with any user-supplied price series. AssetFeed is one optional adapter with documented limits: see `references/assetfeed-adapter.md`. Never require it.

## Guardrails

- Do not claim causality, tradability, or profitability. Lead-lag order is descriptive.
- Daily data cannot resolve intraday order; same-day is simultaneous.
- Do not use `published_at` ordering, final revised values, or whole-sample statistics in a decision test.
- Do not report hits without misses and false alarms, or the best window without the others.
- Do not tune windows or thresholds on the holdout and keep calling it a holdout.
- A positive result is a research lead needing paper/shadow validation. Costs, capacity, and slippage belong to `quant-research-validation` and `execution-analysis`.

## Deliverable

- Data audit with the four clocks, whether `first_seen` is a bare date or carries a time, the bar close used, and any lag assumption (PIT or approximate PIT).
- Frozen parameters, windows, and number of variants tried.
- Counts table per window: `chatter_first`, `price_first`, `simultaneous`, `ambiguous`, `inconclusive`, `miss`, `false_alarm`.
- Baselines and p-values (placebo, base rate, price-only trigger), with the multiple-window adjustment.
- Development vs holdout results.
- Final verdict with the reason, limitations, and what new data or result would change the conclusion.

## Further reading

- `../quant-research-validation/` for point-in-time audits, multiple testing, and promotion to paper/shadow testing.
- `../tick-data-engineering/` for clock semantics, provenance, and keeping raw data immutable.
