# AssetFeed adapter (optional)

AssetFeed is one possible source of daily discussion counts for `chatter-lead-lag`. The skill works with any chatter data; nothing here is required. Read the limits below before using it, because several of them change what conclusions are possible.

## Endpoint

```
GET https://api.assetfeed.com/api/v2/get_chart_data?class=<class>&identifier=<identifier>&kind=<mentions|index>&days=<days>
```

- Auth: header `X-Api-Token`.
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

Write the output outside the repository. Inspect the response yourself: this document does not describe its JSON shape.

## Mapping checklist (shape-agnostic)

Inspect the response, then map the returned daily series to the CSV columns the skill expects: `date,count,first_seen`.

- Find the field that holds the calendar day and convert it to an ISO date (`YYYY-MM-DD`) -> `date`.
- Find the per-day mention value -> `count`. Leave `count` empty for a missing or null value; never write 0 for it.
- Set `first_seen` to the date you pulled the data (see snapshot recipe), not to `date`.
- Confirm the time zone the daily buckets use; do not assume it. Align it with your price calendar.
- Keep days with no data out of the file or empty, rather than inventing rows.

## Limits and what they mean for this skill

1. **Daily data only.** Intraday order cannot be resolved. Same-day chatter and price are `simultaneous`.
2. **No publication time per row.** `published_at` is unavailable per row. Only the day bucket and our own `first_seen` are known.
3. **The last 3 days are recomputed.** Recent values are provisional, and a historical pull cannot reconstruct what was visible on the day. `first_seen` must therefore come from your own daily snapshots (store each day's pull with its pull date as `first_seen`), or be approximated with `--assume-lag-days 3` or more. Results from an assumed lag are labelled approximate PIT.
4. **0 mentions can mean "not tracked yet".** It can also mean nobody talked. Use `--tracking-start DATE` for days before tracking began; never treat them as true zeros.
5. **A null in `index` means no data.** It is not neutral and not zero.
6. **A free key returns only 7 days.** That is far too short for this research: the bundled method needs on the order of hundreds of days (baselines of at least 60 days plus dozens of events). Use a free key only to test connectivity and response shape.
7. **The longest window is 365 days**, about one year. Plan the event count accordingly. A year can easily give too few price episodes to conclude anything; when it does, the correct verdict is `inconclusive`, and building your own snapshot history over time is the way to get more.
8. **Prices are not provided.** Bring your own daily closes. Make sure dates, time zone, and the session calendar line up with the chatter buckets.

## Snapshot recipe

1. A daily job pulls the series and saves the raw response together with the pull date. Keep raw responses outside the repository.
2. Build `chatter.csv` with one row per (date, pull) vintage: `date` = the bucket day, `count` = value in that pull, `first_seen` = pull date. Later pulls of the same day add vintages; do not overwrite earlier ones.
3. Run `lead_lag.py` on the vintage file. It reads each value as first seen, so provisional values stay provisional.
4. Never commit real exports or keys.
