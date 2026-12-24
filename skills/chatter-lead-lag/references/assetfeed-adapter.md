# AssetFeed adapter (optional)

AssetFeed is one possible source of daily discussion counts for `chatter-lead-lag`. The skill works with any chatter data; nothing here is required. Read the limits below before using it, because several of them change what conclusions are possible.

## Endpoint

```
GET https://api.assetfeed.com/api/v2/get_chart_data?class=<class>&identifier=<identifier>&kind=<mentions|index>&days=<days>
```

- Auth: header `X-Api-Token`.
- `class`: `crypto`, `stock`, `etf`, `forex` or `commodity`.
- `identifier`: a coin as symbol or slug (`BTC` or `bitcoin`, not `BTCUSDT`), a stock or ETF ticker (`AAPL`, `SPY`), a forex pair (`EUR-USD`), a commodity slug or ticker.
- `days`: one of 3, 7, 14, 30, 90, 180, 365. How many of them a request may use depends on the key; a longer window than that is refused with 403. The examples below ask for 7 unless `ASSETFEED_DAYS` is set. With a key that includes more days, set it to 14, 30, 90, 180 or 365.
- `kind=mentions`: count of discussion mentions per day.
- `kind=index`: a sentiment-style index; values can be null.
- The key must come from the environment variable `ASSETFEED_API_KEY`. Never write it to a file, a log, a committed output, or an example command with a literal key. If the variable is not set, ask the user once to set it; do not guess or fall back to anything else.

bash:

```bash
curl -s -H "X-Api-Token: $ASSETFEED_API_KEY" \
  "https://api.assetfeed.com/api/v2/get_chart_data?class=CLASS&identifier=IDENTIFIER&kind=mentions&days=${ASSETFEED_DAYS:-7}" \
  -o raw_pull.json
```

PowerShell:

```powershell
$days = if ($env:ASSETFEED_DAYS) { $env:ASSETFEED_DAYS } else { 7 }
curl.exe -s -H "X-Api-Token: $env:ASSETFEED_API_KEY" "https://api.assetfeed.com/api/v2/get_chart_data?class=CLASS&identifier=IDENTIFIER&kind=mentions&days=$days" -o raw_pull.json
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

Errors come with `success: false` and an `error` object with a `message`. The HTTP status is 401 for a missing or wrong key, 403 when `days` is longer than the key allows, 422 for an unknown asset or bad parameters, and 429 when the key has no requests left or requests come too fast. The append snippet below turns these into a short message with what to do, and writes nothing.

## Append a pull to chatter.csv

Standard library only. It takes a saved `kind=mentions` response and the CSV to append to. Two different dates are involved, and they are not the same thing:

- **Which days to keep (UTC).** The API buckets are UTC calendar days. The UTC day on which the data was fetched was still open then, so that day and later ones are left out. This uses the **UTC pull date** only.
- **What `first_seen` says (exchange-local).** It has to be on the exchange's clock, because the price bars are. So the snippet converts the pull moment to the **exchange time zone** and writes the full local time, without an offset. The availability rule in `SKILL.md` then compares it with the bar close, and two pulls made on one day stay in the order they were made. Example: a pull saved at 2026-01-06 01:30 UTC is 2026-01-05 20:30 in New York, so `first_seen` is `2026-01-05T20:30:00` (after the close, so usable from the 2026-01-06 bar) while the UTC day 2026-01-06 is still dropped. A fraction of a second is rounded up.

The pull moment is the raw file's last-modified time (UTC, which is when the pull was saved), or the UTC moment you pass as the third argument (`2026-01-06T01:30`). Pass the exchange zone with `--exchange-tz`, as an IANA name (`America/New_York`) or a fixed offset (`-05:00`); write it with an equals sign, `--exchange-tz=-05:00`, because a value that starts with a minus sign would be read as another option. A fixed offset is exact only for the part of the year it describes; use the name where you can. On Windows the names need `pip install tzdata`.

If the local time is unclear, the snippet takes the cautious value: **the day after the UTC pull date**, as a bare date. That happens when no `--exchange-tz` is given, or when the pull is given as a date without a time (a date has no time of day, so the local date cannot be worked out). The local date can never be later than that, so the value is never treated as known earlier than it was; the cost is that it can count up to two bars later than necessary. Bare dates cannot put two pulls of one day in order, so the script then refuses to add a different value for a day and `first_seen` that are already in the file. An unknown zone name, a malformed offset or an offset outside -12:00 to +14:00 stops the script; it never falls back to a guess. In the hour that repeats when clocks go back, local time cannot tell two pulls apart, so schedule the daily pull outside it.

```python
import argparse, csv, json, pathlib, re, sys
from datetime import date, datetime, timedelta, timezone

ap = argparse.ArgumentParser()
ap.add_argument("raw", help="saved kind=mentions response")
ap.add_argument("out", help="chatter.csv to append to")
ap.add_argument("pulled", nargs="?", help="UTC pull date YYYY-MM-DD or UTC pull time YYYY-MM-DDTHH:MM "
                "(default: last-modified time of raw)")
ap.add_argument("--exchange-tz", help="exchange time zone: IANA name or fixed offset such as -05:00")
args = ap.parse_args()


def zone(text):
    fixed = re.fullmatch(r"([+-])([0-9]{2}):([0-9]{2})", text)
    if fixed:
        hours, minutes = int(fixed[2]), int(fixed[3])
        delta = timedelta(hours=hours, minutes=minutes)
        if minutes > 59 or delta > timedelta(hours=12 if fixed[1] == "-" else 14):
            sys.exit(f"bad offset {text!r}: minutes are 00 to 59 and real offsets run from -12:00 to +14:00")
        return timezone(-delta if fixed[1] == "-" else delta)
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(text)
    except Exception:
        sys.exit(f"unknown exchange zone {text!r}: use an IANA name such as America/New_York "
                 "(on Windows: pip install tzdata) or a fixed offset such as -05:00")


tz = zone(args.exchange_tz) if args.exchange_tz else None
raw, out = pathlib.Path(args.raw), pathlib.Path(args.out)
NO_REQUESTS = "AssetFeed: this key has no requests left for now. Pull again later or check your account."
BAD_KEY = "AssetFeed: the key was not accepted. Check ASSETFEED_API_KEY and pull again."
HELP = {
    "tier_restricted": "AssetFeed: this key does not include that many days. Set ASSETFEED_DAYS to 7 or fewer and pull again.",
    "credits_exhausted": NO_REQUESTS,
    "insufficient_credits": NO_REQUESTS,
    "member_limit_reached": NO_REQUESTS,
    "rate_limited": "AssetFeed: too many requests in a short time. Wait a while and pull again.",
    "unauthenticated": BAD_KEY,
    "invalid_api_key": BAD_KEY,
    "too_many_invalid_keys": "AssetFeed: too many tries with a wrong key. Check ASSETFEED_API_KEY, wait, then pull again.",
}
try:
    payload = json.loads(raw.read_text(encoding="utf-8-sig"))
except (OSError, ValueError):
    payload = None
if not isinstance(payload, dict):
    sys.exit("AssetFeed: no readable response was saved (missing, empty or not JSON). Nothing was written; pull again later.")
if not payload.get("success"):
    error = payload.get("error")
    detail = error if isinstance(error, dict) else {"code": error, "message": payload.get("message")}
    code = str(detail.get("code"))
    sys.exit(HELP.get(code) or f"AssetFeed: the request was refused ({detail.get('message') or code}). Nothing was written.")

pulled_at = None  # the pull moment in UTC, when it is known
if args.pulled is None:
    pulled_at = datetime.fromtimestamp(raw.stat().st_mtime, timezone.utc)
elif len(args.pulled) == 10:
    utc_day = date.fromisoformat(args.pulled)  # a malformed date stops the script
else:
    pulled_at = datetime.fromisoformat(args.pulled)
    pulled_at = pulled_at.replace(tzinfo=timezone.utc) if pulled_at.tzinfo is None else pulled_at.astimezone(timezone.utc)
if pulled_at is not None:
    utc_day = pulled_at.date()

if tz is not None and pulled_at is not None:
    local = pulled_at.astimezone(tz).replace(tzinfo=None)  # wall-clock time on the exchange
    if local.microsecond:  # round up: never earlier than the pull really was
        local = local.replace(microsecond=0) + timedelta(seconds=1)
    first_seen = local
else:
    first_seen = utc_day + timedelta(days=1)  # local time unclear: the latest date it can be
stamp, open_day = first_seen.isoformat(), utc_day.isoformat()
is_new = not out.exists() or out.stat().st_size == 0  # missing or empty file: write the header
new_rows = [[row["date"], "" if row["value"] is None else str(row["value"]), stamp]
            for row in payload["data"]["series"]
            if row["date"] < open_day]  # the UTC pull day was still open when the data was fetched
if isinstance(first_seen, date) and not isinstance(first_seen, datetime) and not is_new:
    with out.open(newline="", encoding="utf-8") as fh:
        saved = {(r["date"], r["first_seen"]): r["count"] for r in csv.DictReader(fh)}
    if any(saved.get((day, seen), count) != count for day, count, seen in new_rows):
        sys.exit("a different value is already saved for this day and first_seen, and bare dates cannot tell "
                 "which pull is newer: nothing was written; pass the pull time and --exchange-tz")
with out.open("a", newline="", encoding="utf-8") as fh:
    writer = csv.writer(fh)
    if is_new:
        writer.writerow(["date", "count", "first_seen"])
    writer.writerows(new_rows)
```

The header line `date,count,first_seen` is written when the file does not exist or is empty, and never again. Run it once per pull, for example `python append_pull.py raw_pull.json chatter.csv --exchange-tz=America/New_York`. If the raw file was copied, re-downloaded or touched after the pull, its file time is no longer the pull moment: pass the real UTC time, for example `python append_pull.py raw_pull.json chatter.csv 2026-01-06T01:30 --exchange-tz=America/New_York`.

## Mapping notes

- `data.series[].date` is a UTC calendar day -> `date`. Align it with your price calendar.
- `data.series[].value` with `kind=mentions` -> `count`. Leave `count` empty for a missing or null value; never write 0 for it.
- `first_seen` is when you pulled the data, on the exchange's clock (see the append recipe), not `date` and not the UTC pull date. A bare date is usable from the next price bar. An exact pull time is written as exchange-local wall-clock time without a UTC offset (`2026-01-05T15:30`): it is then compared with the bar close (`--bar-close`, default 16:00), so a pull at or before the close counts for that day's bar and a later one for the next bar. A UTC time such as the raw file's modification time must be converted to the exchange's local time first; values with an offset are rejected.
- Keep days with no data out of the file or empty, rather than inventing rows.

## Limits and what they mean for this skill

1. **Daily data only.** Intraday order cannot be resolved. Same-day chatter and price are `simultaneous` only when `first_seen` carries a time at or before the bar close; with a bare pull date a value is usable from the next price bar.
2. **No publication time per row.** `published_at` is unavailable per row. Only the day bucket and our own `first_seen` are known.
3. **Past values can change.** Recent days are refreshed often and older days can be corrected later, so a historical pull cannot reconstruct what was visible on the day. `first_seen` must therefore come from your own daily snapshots (store each day's pull with its exchange-local pull time as `first_seen`), or be approximated with `--assume-lag-days 3` or more (the assumed `first_seen` is a bare date, so it is usable from the next price bar). Results from an assumed lag are labelled approximate PIT.
4. **0 mentions can mean "not tracked yet".** It can also mean nobody talked. Use `--tracking-start DATE` for days before tracking began; never treat them as true zeros.
5. **A null in `index` means too few posts that day.** It is not neutral and not zero.
6. **History depth and freshness depend on the plan.** How many days a key can request and how recent the latest day is vary by plan; see https://assetfeed.com/docs/market-data for the current rules. The bundled method needs on the order of hundreds of days (baselines of at least 60 days plus dozens of events), so check what your key returns before you plan a study. If it returns only a short history, use it to test connectivity and response shape, not to draw conclusions.
7. **The longest request window is 365 days**, about one year. Plan the event count accordingly. A year can easily give too few price episodes to conclude anything; when it does, the correct verdict is `inconclusive`, and building your own snapshot history over time is the way to get more.
8. **Bring your own prices.** This adapter reads discussion counts only. Make sure dates, time zone, and the session calendar line up with the chatter buckets.
9. **Freshness is part of the data.** If your key's latest day lags behind today, that lag is in every pull; record the exchange-local pull time as `first_seen` as described above and do not assume a day was visible earlier than the pull that first returned it (a bare pull date counts from the next price bar, so a pull made after the close never influences that day's bar).
10. **Daily totals only, no individual news items.** The adapter and the bundled code work on one aggregate number per day. They do not load individual news items or the time each was published or received.

## Snapshot recipe

1. A daily job pulls the series (7 days are enough, the pulls overlap, so the file grows by one new day per pull) and saves the raw response together with the pull moment (UTC). Keep raw responses outside the repository.
2. Build `chatter.csv` with one row per (date, pull) vintage: `date` = the bucket day, `count` = value in that pull, `first_seen` = the exchange-local pull time (or the cautious bare date). Later pulls of the same day add vintages; do not overwrite earlier ones.
3. Run `lead_lag.py` on the vintage file. For each day it uses the latest version usable at the close of a bar, and a version only from the price bar the availability rule allows (a bare pull date: the next bar; a pull time: compared with `--bar-close`), so provisional values stay provisional until a later pull replaces them.
4. Never commit real exports or keys.
