<!-- Rendered from tape's sdk/agents/AGENTS.md.tmpl by scripts/sdk-agents.py. Do not edit: change the template in tape. -->

# AGENTS.md: skewtape (Python)

For a coding agent working in this repository, or with the `skewtape` package in another one. Skewtape serves prediction-market history from every venue it covers in one schema: markets, fills, candles, fees and resolutions, and matched events that link the same question across venues. This package is the Python client of its API ([docs.skewtape.com](https://docs.skewtape.com)).

## Install

```bash
pip install skewtape
```

Python 3.11 or later. The dependencies are httpx and attrs; `pip install 'skewtape[kalshi]'` adds what signing requests with a Kalshi key needs.

## Authenticate

Every call sends the key in the `X-API-Key` header. The client reads it from `SKEWTAPE_API_KEY`, or takes it as an argument. Keys start with `st_live_` and come from the dashboard ([docs.skewtape.com/keys](https://docs.skewtape.com/keys)). Never commit a key, print it or put it in a URL.

```bash
export SKEWTAPE_API_KEY=st_live_...
```

```python
import datetime as dt

import skewtape

sk = skewtape.Skewtape()  # the key from SKEWTAPE_API_KEY, or skewtape.Skewtape(api_key=...)
```

## The five most common calls

The examples use a dated window, 2 to 3 November 2026: keep examples static and dated, never live.

1. **Matched events**: the same question across venues, with a confidence and whether every member resolves the same way. One by id with `get`.

```python
for event in sk.events(min_confidence=0.9, resolution_equal=True):
    print(event.event_id, [m.venue for m in event.members])
event = sk.events.get("st_evt_00412")
```

2. **Markets** of one venue, with their outcomes, status and `fee_category`. `limit` is the most items a list returns, and up to 1,000 is one call. Without it a list is every item, a page a call, each against the plan's monthly calls, so pass a limit unless you need them all: this reads five markets in one call.

```python
for market in sk.markets(venue="kalshi", limit=5):
    print(market.market_id, market.status, market.fee_category)
```

3. **Fills** of a matched event (or of a venue and market) over a window, maker legs by default. Sizes and notionals are exact integers in raw units: divide by `10 ** decimals`. Fills are on the Builder and Pro plans.

```python
since = dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc)
until = dt.datetime(2026, 11, 3, tzinfo=dt.timezone.utc)
for fill in sk.fills(event_id="st_evt_00412", since=since, until=until):
    print(fill.venue, fill.ts, fill.price, fill.size_raw, fill.decimals)
```

4. **Candles** of one size (1m, 1h or 1d) over the same window. Builder and Pro read every venue at every size; Free and History read Polymarket `1d` candles only, so this `1h` read is `403 forbidden_plan` there. The generated model names the open price `open_`, since `open` is a Python builtin.

```python
for candle in sk.candles(res="1h", event_id="st_evt_00412", since=since, until=until):
    print(candle.ts, candle.open_, candle.close, candle.volume)
```

5. **Fee schedules**, to net fees out of a fill: the row in force for a market's `fee_category` at the fill's time, and the fee it gives.

```python
rows = list(sk.fees(venue="kalshi"))
row = skewtape.select_fee_row(rows, "kalshi", "quadratic:1", since)
if row is not None:
    print(row.category, skewtape.taker_fee_raw(row, 10_000_000_000, 4_000_000_000, 8))
```

Every list pages itself: iterate for the items, `.pages()` for the pages, `.first()` for the first item (one call). Nothing is fetched until you iterate. `limit=` caps the items a list returns; `page_size=` (1 to 1,000, 100 by default) sets how many one call asks for, and changes the number of calls, never the items. Until 0.1.12 `limit` was the page size and a list always ran to its end.

## More

- `sk.venues()`: the venues and their flags. `sk.resolutions(venue=..., market_id=[...])`: how and when each market resolved, of up to 100 markets at a time. `sk.pairs(...)`: matched events with exactly two active members.
- `sk.quote(event_id, outcome=..., side=..., size=...)`: the best venue, or a split across venues, for a size of one outcome of a matched event once each venue's taker fee is counted. One metered call reads the quote context; the books are read from each venue by a client that never carries the key. It places nothing.
- `sk.stream([topics], venues=..., markets=..., resume_from=...)`: the live feed (Builder and Pro) as an iterator that reconnects by itself, resuming from the last seq it gave, and drops a trade it already gave, by `(venue, tx_hash, log_index)`. It needs the `stream` extra.
- `sk.backtest(trades)`: fee-aware P&L for trades you supply, over the recorded history. It is arithmetic on history: it forecasts nothing, suggests no trade and optimises nothing. A trade no fee row covers is refused: give its `fee_category` on the trade, or pass `on_missing_fee="zero"` to count its fee as zero with a warning.
- `sk.download(url, dest)` and `sk.download.verify(folder)`: bundle files, resumed and checked against their sha256.
- `sk.kalshi()`: an optional read-only client of Kalshi's own API, under your own Kalshi membership. It is not how Skewtape's Kalshi data is delivered.
- `skewtape.route(venue=..., ...)` (also `sk.route`): an unsigned order for Polymarket or Hyperliquid with your own builder code or fee. It never signs, never sends and never takes a private key; you sign and send it. `skewtape.geoblock.polymarket()` asks Polymarket whether it takes orders from this machine's location: one indication, not a licence.

## Errors and limits

A `429 rate_limited` is retried after the server's `Retry-After`; a `429 lookup_rate_limited` (too many invalid keys from the address) is not, and raises `AuthenticationError`: fix the key. Every other error raises a `SkewtapeError` subclass with the API's `code`, `message`, `docs_url` and `request_id`: `ForbiddenPlanError` names the plan a route needs, `QuotaExceededError` says when the monthly quota resets. Quote the `request_id` to support.

## Generated code

`src/skewtape/_generated/` is generated from Skewtape's public OpenAPI document by pinned generators, in the tape repository, and replaced whole on every release. Never edit it: a change there is lost and fails the release's check. Hand-written code lives beside it (`src/skewtape/client.py`, `quote.py`, `quote_math.py`, `route.py`, `route_hyperliquid.py`, `geoblock.py`, `backtest.py`, `fees.py`, `kalshi.py`, `download.py`, `errors.py`); a change the API needs goes to the API first. This file is rendered from a template in tape too.

## Rules

- **No custody.** Skewtape never holds funds, wallets, keys to them or orders. This package reads data and builds unsigned orders (`route`): it has no call that places an order, moves funds or signs a transaction. `sk.kalshi()` signs read requests with your own Kalshi key, which stays on your machine. Do not add code that sends funds or orders through Skewtape.
- **Static, dated examples.** Examples and docs use dated windows and recorded data, never live prices.
- **Copy.** Say "matched event" (a pair is a matched event with exactly two active members).

## Tests

```bash
uv run --locked --group dev pytest
```

The tests run against a mock API and recorded data in `testdata/` and `conformance/`; they make no network call. The code blocks of this file are among them.
