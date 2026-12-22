# AssetFeed adapter (optional)

AssetFeed is one possible source of daily discussion counts for `chatter-lead-lag`. The skill works with any chatter data; nothing here is required. Read the limits below before using it, because several of them change what conclusions are possible.

## Endpoint

```
GET https://api.assetfeed.com/api/v2/get_chart_data?class=<class>&identifier=<identifier>&kind=<mentions|index>&days=<days>
```

- Auth: header `X-Api-Token`.
- `class`: `crypto`, `stock`, `etf`, `forex` or `commodity`.
- `identifier`: a coin as symbol or slug (`BTC` or `bitcoin`, not `BTCUSDT`), a stock or ETF ticker (`AAPL`, `SPY`), a forex pair (`EUR-USD`), a commodity slug or ticker.
- `days`: one of 3, 7, 14, 30, 90, 180, 365. How many of them a request may use depends on the key.
- `kind=mentions`: count of discussion mentions per day.
- `kind=index`: a sentiment-style index; values can be null.
- The key must come from the environment variable `ASSETFEED_API_KEY`. Never write it to a file, a log, a committed output, or an example command with a literal key. If the variable is not set, ask the user once to set it; do not guess or fall back to anything else.

bash:

```bash
curl -s -H "X-Api-Token: $ASSETFEED_API_KEY" \
  "https://api.assetfeed.com/api/v2/get_chart_data?class=CLASS&identifier=IDENTIFIER&kind=mentions&days=365" \
  -o raw_pull.json
```

PowerShell:

```powershell
curl.exe -s -H "X-Api-Token: $env:ASSETFEED_API_KEY" "https://api.assetfeed.com/api/v2/get_chart_data?class=CLASS&identifier=IDENTIFIER&kind=mentions&days=365" -o raw_pull.json
```

Write the output outside the repository.

## Response

A successful answer (the values here are invented):

```json
{
  "success": true,
  "data": {
    "asset": {"class": "crypto", "identifier": "bitcoin", "name": "Bitcoin"},
    "kind": "mentions",
    "unit": "mentions per day",
    "days": 7,
    "series": [
      {"date": "2026-01-01", "value": 1200},
      {"date": "2026-01-02", "value": 950}
    ]
  },
  "meta": null
}
```

Errors come with `success: false` and an `error` object with a `message`. The HTTP status is 401 for a missing or wrong key, 403 when `days` is longer than the key allows, 422 for an unknown asset or bad parameters, and 429 when the request limit is reached.

## Append a pull to chatter.csv

Standard library only. It takes a saved `kind=mentions` response and the CSV to append to. Every row gets the **pull date** (the UTC day the data was fetched) as `first_seen`, a bare date, and the pull day itself is left out because that UTC day was still open when the data was fetched. A bare `first_seen` is usable only from the **next price bar** (the availability rule in `SKILL.md`): the date alone cannot tell a pull made before the close from one made after it, so the analysis assumes the later one and never lets a same-day pull influence that day's bar. The pull date is not the day you run this script: it is the UTC date of the raw file's last-modified time, which is when the pull was saved, or a date you pass as the third argument:

```python
import csv, json, pathlib, sys
from datetime import date, datetime, timezone

raw, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
payload = json.loads(raw.read_text(encoding="utf-8-sig"))
if not payload.get("success"):
    sys.exit(f"API error: {payload.get('error')}")

if len(sys.argv) > 3:
    pulled = date.fromisoformat(sys.argv[3])  # explicit pull date, UTC; a malformed date stops the script
else:
    pulled = datetime.fromtimestamp(raw.stat().st_mtime, timezone.utc).date()
stamp = pulled.isoformat()
is_new = not out.exists() or out.stat().st_size == 0  # missing or empty file: write the header
with out.open("a", newline="", encoding="utf-8") as fh:
    writer = csv.writer(fh)
    if is_new:
        writer.writerow(["date", "count", "first_seen"])
    for row in payload["data"]["series"]:
        if row["date"] >= stamp:
            continue  # the pull day was still open when the data was fetched
        value = row["value"]
        writer.writerow([row["date"], "" if value is None else value, stamp])
```

The header line `date,count,first_seen` is written when the file does not exist or is empty, and never again. Run it once per pull, for example `python append_pull.py raw_pull.json chatter.csv`. If the raw file was copied, re-downloaded or touched after the pull, its file time is no longer the pull date: pass the real date, for example `python append_pull.py raw_pull.json chatter.csv 2026-01-05`.

## Mapping notes

- `data.series[].date` is a UTC calendar day -> `date`. Align it with your price calendar.
- `data.series[].value` with `kind=mentions` -> `count`. Leave `count` empty for a missing or null value; never write 0 for it.
- `first_seen` is the date you pulled the data (see the snapshot recipe), not `date`. A bare date is usable from the next price bar. If you record the exact pull time instead, write it as exchange-local wall-clock time without a UTC offset (`2026-01-05T15:30`): it is then compared with the bar close (`--bar-close`, default 16:00), so a pull at or before the close counts for that day's bar and a later one for the next bar. A UTC time such as the raw file's modification time must be converted to the exchange's local time first; values with an offset are rejected.
- Keep days with no data out of the file or empty, rather than inventing rows.

## Limits and what they mean for this skill

1. **Daily data only.** Intraday order cannot be resolved. Same-day chatter and price are `simultaneous` only when `first_seen` carries a time at or before the bar close; with a bare pull date a value is usable from the next price bar.
2. **No publication time per row.** `published_at` is unavailable per row. Only the day bucket and our own `first_seen` are known.
3. **Past values can change.** Recent days are refreshed often and older days can be corrected later, so a historical pull cannot reconstruct what was visible on the day. `first_seen` must therefore come from your own daily snapshots (store each day's pull with its pull date as `first_seen`), or be approximated with `--assume-lag-days 3` or more (the assumed `first_seen` is a bare date, so it is usable from the next price bar). Results from an assumed lag are labelled approximate PIT.
4. **0 mentions can mean "not tracked yet".** It can also mean nobody talked. Use `--tracking-start DATE` for days before tracking began; never treat them as true zeros.
5. **A null in `index` means too few posts that day.** It is not neutral and not zero.
6. **History depth and freshness depend on the plan.** How many days a key can request and how recent the latest day is vary by plan; see https://assetfeed.com/docs/market-data for the current rules. The bundled method needs on the order of hundreds of days (baselines of at least 60 days plus dozens of events), so check what your key returns before you plan a study. If it returns only a short history, use it to test connectivity and response shape, not to draw conclusions.
7. **The longest request window is 365 days**, about one year. Plan the event count accordingly. A year can easily give too few price episodes to conclude anything; when it does, the correct verdict is `inconclusive`, and building your own snapshot history over time is the way to get more.
8. **Bring your own prices.** This adapter reads discussion counts only. Make sure dates, time zone, and the session calendar line up with the chatter buckets.
9. **Freshness is part of the data.** If your key's latest day lags behind today, that lag is in every pull; record the pull date as `first_seen` as described below and do not assume a day was visible earlier than the pull that first returned it (a bare pull date counts from the next price bar, so a pull made after the close never influences that day's bar).
10. **Daily totals only, no individual news items.** The adapter and the bundled code work on one aggregate number per day. They do not load individual news items or the time each was published or received.

## Snapshot recipe

1. A daily job pulls the series and saves the raw response together with the pull date. Keep raw responses outside the repository.
2. Build `chatter.csv` with one row per (date, pull) vintage: `date` = the bucket day, `count` = value in that pull, `first_seen` = pull date (or the exchange-local pull time). Later pulls of the same day add vintages; do not overwrite earlier ones.
3. Run `lead_lag.py` on the vintage file. For each day it uses the latest version usable at the close of a bar, and a version only from the price bar the availability rule allows (a bare pull date: the next bar; a pull time: compared with `--bar-close`), so provisional values stay provisional until a later pull replaces them.
4. Never commit real exports or keys.
