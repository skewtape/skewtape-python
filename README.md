# skewtape

Prediction-market data from every venue Skewtape serves, in one schema: markets, fills, candles, fees and resolutions, with matched events that link the same question across venues. This is the Python client for the [Skewtape API](https://docs.skewtape.com).

```bash
pip install skewtape
export SKEWTAPE_API_KEY=st_live_...   # a key from the dashboard, docs.skewtape.com/keys
```

```python
import skewtape

sk = skewtape.Skewtape()  # or Skewtape(api_key="st_live_...")

for venue in sk.venues():
    print(venue.key, venue.flags)

# Matched events: the same question across venues, with a confidence and
# whether every member resolves the same way.
for event in sk.events(min_confidence=0.9, resolution_equal=True):
    print(event.event_id, event.question_canonical, [m.venue for m in event.members])

event = sk.events.get("st_evt_00412")

# Markets of one venue; lists page themselves, iterate for every item.
for market in sk.markets(venue="kalshi"):
    print(market.market_id, market.status, market.fee_category)

# Fills of a matched event over a dated window (maker legs by default).
# Fills are on the Builder and Pro plans: a Free or History key gets a
# ForbiddenPlanError here.
from datetime import datetime, timezone

since = datetime(2026, 11, 2, tzinfo=timezone.utc)
until = datetime(2026, 11, 3, tzinfo=timezone.utc)
for fill in sk.fills(event_id="st_evt_00412", since=since, until=until):
    print(fill.venue, fill.ts, fill.price)

# Pairs: matched events with exactly two active members.
pairs = list(sk.pairs(min_confidence=0.9))
```

The quickstart above is run against a mock API by the package's tests, so it stays current.

- Every list (`markets`, `events`, `pairs`, `fills`, `candles`, `resolutions`, `fees`) returns a `Paginated`: iterate for every item across pages, `.pages()` for the pages, `.first()` for the first item. Nothing is fetched until you iterate. `markets(resolved=...)` filters on the client, so every page is still fetched: pass a venue or market ids with it.
- A `429 rate_limited` is retried with the server's `Retry-After` (three times by default, `max_retries=`). A `429 quota_exceeded` raises `QuotaExceededError` at once, with `resets_at` and `upgrade_url`. Any other error raises a `SkewtapeError` subclass (`AuthenticationError`, `ForbiddenPlanError` with `.plan`, `BlockedError` with `.block_reason_code`, `NotFoundError`, `RateLimitError`, `QuotaExceededError`, `ServerError`), carrying the API's `code`, `message`, `docs_url` and `request_id`.
- `sk.download(url, dest, sha256=...)` fetches a bundle file, resuming a partial download and checking its sha256; `sk.download.verify(folder)` checks a bundle folder against its `CHECKSUMS.sha256`.
- Withheld fields read `None` with `blocked` true and `block_reason_code` on the row: see [Data rights and geoblocking](https://docs.skewtape.com/rights).

`skewtape._generated` is generated from the public OpenAPI document and never edited by hand; the facade above is this package. The version's major and minor follow the API's version.
