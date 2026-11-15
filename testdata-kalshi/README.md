# Kalshi fixtures for the SDK's Kalshi client

Built by hand, in the shape of Kalshi's API (its docs, read 14 Nov 2026), by `scripts/sdk-kalshi-fixtures.py`: rerun it to rebuild them. No row comes from a Kalshi recording. The tickers are made up (series `KXSAMPLE` and `KXSAMPLETEMP`), the text is neutral and the numbers are invented, because the release copies this folder into the public Python and TypeScript SDK repositories (as `testdata-kalshi/`) and no venue data may ship there. It sits apart from `sdk/testdata`, whose every file all four SDKs' tests check is one of the API's responses. Both `sdk/python/tests/test_kalshi.py` and `sdk/ts/test/kalshi.test.ts` serve them from a mock of `/trade-api/v2`.

| File | What |
| --- | --- |
| `markets_page1.json` | `GET /markets`, page 1: three markets of the event `KXSAMPLE-26NOV05`, every field Kalshi returns, and a cursor |
| `markets_page2.json` | Page 2: two threshold markets of `KXSAMPLETEMP-26NOV06` (`strike_type` `greater`, `floor_strike`), cursor empty (the end) |
| `market.json` | `GET /markets/{ticker}`: `{"market": ...}`, the first market of page 1 |
| `trades_page1.json` | `GET /markets/trades`, page 1: five trades of `KXSAMPLE-26NOV05-A` (one a block trade), and a cursor |
| `trades_page2.json` | Page 2: three trades, cursor empty |
| `candlesticks.json` | One-minute candlesticks of `KXSAMPLE-26NOV05-A` from 18:00 UTC on 11 Nov 2026: three with no trade (`price` holds `previous_dollars` only) and three traded |
| `orderbook.json` | `GET /markets/{ticker}/orderbook`: `orderbook_fp.yes_dollars` and `no_dollars`, `[dollars, count_fp]` pairs ascending by price, bids only |
| `error_429.json` | The rate-limit body the docs show, `{"error": {"code": "too_many_requests", ...}}`; Kalshi sends no `Retry-After` |
| `error_404_flat.json` | The flat `{"code", "message"}` shape of the docs' `ErrorResponse` schema |
