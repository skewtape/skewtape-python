# skewtape

Prediction-market data from every venue skewtape serves, in one schema: markets, fills, candles, fees and resolutions, with matched events that link the same question across venues. This is the Python client for the [skewtape API](https://docs.skewtape.com).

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

# Five markets of one venue, in one call. limit is the most items a list
# returns; without it a list is every item, read a page a call, each
# against your plan's monthly calls.
for market in sk.markets(venue="kalshi", limit=5):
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

- Every list (`markets`, `events`, `pairs`, `fills`, `candles`, `resolutions`, `fees`) returns a `Paginated`: iterate for the items across pages, `.pages()` for the pages, `.first()` for the first item (one call). Nothing is fetched until you iterate. `limit=` is the most items the list returns: `sk.markets(limit=2)` is two markets in one call, and any limit up to 1,000 is one call. Without it the list is every item, a page a call, each against your plan's monthly calls. `page_size=` (1 to 1,000, 100 by default) is how many items one call asks for: it changes the number of calls, never the items. `sk.pairs(limit=...)` caps the matched events it returns, and reads whole pages to find them, since its two-member filter runs in the client. `markets(...)` filters on the server: `status=[...]` (any of open, closed, resolved and voided), `category=[...]` (exact labels, at most 20), `venue_event_id=` (with `venue=`), `close_after=` and `close_before=` (close_at at or after the one, before the other), `q=` (a keyword search on the question), and `sort=` (`venue` by default, `close_at`, `updated_at`, `first_seen_at`) with `order=` (`asc` by default, or `desc`). `resolved=True` is `status=["resolved"]` and `resolved=False` the three others, so it is one request per page; pass `resolved` or `status`, not both. `resolutions(...)` takes `resolved_after=`, `resolved_before=`, `sort=` (`venue` or `resolved_at`) and `order=`; `events(...)` and `pairs(...)` take `sort=` (`event_id` or `published_at`) and `order=`.
- A `429 rate_limited`, or a `429` with no error body as a proxy sends, is retried with the server's `Retry-After` (three times by default, `max_retries=`). A `429 lookup_rate_limited` (too many invalid keys from your address) raises `AuthenticationError` at once: fix the key. A `429 quota_exceeded` raises `QuotaExceededError` at once, with `resets_at` and `upgrade_url`. Any other error raises a `SkewtapeError` subclass (`AuthenticationError`, `ForbiddenPlanError` with `.plan`, `BlockedError` with `.block_reason_code`, `NotFoundError`, `RateLimitError`, `QuotaExceededError`, `ServerError`), carrying the API's `code`, `message`, `docs_url` and `request_id`.
- `sk.download.bundles()` lists the History snapshots and monthly deltas your account may download, and `sk.download.bundle(bundle_id, folder)` fetches one whole, resuming a partial download, checking each file's sha256 and the folder's `CHECKSUMS.sha256`; `sk.download.file(bundle_id, path, dest)` fetches one file. They need a key on the Builder or Pro plan (a History purchase downloads from the dashboard), and the file host never sees the key. `sk.download(url, dest, sha256=...)` fetches a link you already hold; `sk.download.verify(folder)` checks a folder.
- Withheld fields read `None` with `blocked` true and `block_reason_code` on the row: see [Data rights and geoblocking](https://docs.skewtape.com/rights).
- The API adds values to its enums over time: a fill's `side` gained `unknown`, for a venue that publishes no side. A value this version does not name never fails a response. It is kept as it was sent: it equals its string (`fill.side == "a_new_value"`), is none of the enum's members, and writes back unchanged. Handle the members you know and leave the rest to a default branch. A filter you pass (`status=`, `sort=`, `order=`) is still held to the values this version names.
- `sk.quote(event_id, outcome=..., side=..., size=...)` is the best venue, or split across venues, for a size of one outcome of a matched event once each venue's taker fee is counted ([Quotes](https://docs.skewtape.com/quote)). It places nothing. One metered call reads the quote context; the books are read from each venue, from your machine, by a client that never carries your key. Amounts are integers in millionths (`net_micros`, `net_avg_price_micros`, ...). A venue that cannot be reached is left out and named in `skipped`, and none reachable raises `VenueUnreachableError`; members that do not resolve alike raise `RuleMismatchError` unless `allow_rule_mismatch=True`; a venue whose fee is unknown (no fee row, or one the data policy withholds) is never compared with one whose fee is known: when a venue whose fee is known can fill some of the size, it is left out of the plan, quoted alone in `venues` before fees, and `warnings` says so (otherwise they are compared before fees, and `warnings` says the fee is not counted). Kalshi's book is Kalshi's public orderbook, read with no key (a member of a venue with no reader, such as the retired `kalshi_dflow`, is left out); any venue's reader can be replaced in `book_readers`.

```python
# The best venue, or split, for 100 contracts of "yes" once each taker fee is
# counted: one metered call, then each venue's book. It places nothing.
q = sk.quote("st_evt_00412", outcome="yes", side="buy", size=100)
print(q.plan, q.filled_micro, q.net_avg_price_micros, [(leg.venue, leg.size_micro) for leg in q.legs])
for skip in q.skipped:
    print("left out:", skip.venue, skip.reason, skip.detail)
for warning in q.warnings:
    print("warning:", warning)
```

## Upgrade from 0.1.12 or earlier

0.1.13 changes what `limit` means on every list (`sk.markets`, `sk.events`, `sk.pairs`, `sk.fills`, `sk.candles`, `sk.resolutions`, `sk.fees`, and `kalshi.markets` and `kalshi.trades`): it is now the most items the list returns. Until 0.1.12 it was the size of one page and a list always ran to its end, so `list(sk.markets(limit=2))` read every market, two a call. If you passed `limit` to set the page size, pass `page_size` now: `sk.fills(..., limit=1000)` returns 1,000 fills and stops, and `sk.fills(..., page_size=1000)` returns every fill in pages of 1,000.

```bash
pip install --upgrade "skewtape>=0.1.13"
```

## Upgrade from 0.1.11 or earlier

From a date the [changelog](https://docs.skewtape.com/changelog) gives, skewtape serves Polymarket US fills, whose `side` is `unknown`: the venue publishes no side. Version 0.1.11 and earlier of this package do not know that value and fail the whole response. A fills page that holds one raises `SkewtapeError` ("a response this client version cannot read"), and `sk.fills(...)` stops there. A fee formula they do not name breaks them the same way once its rows are served: `cent_bucket_bps`, Myriad's order book, fails `sk.fees(...)` and `sk.quote(...)`. Upgrade before that date:

```bash
pip install --upgrade "skewtape>=0.1.12"
```

From 0.1.12 on, a value the API adds to any enum is kept as it was sent, so a later one never fails a response.

## Backtest: fee-aware P&L on the record

`sk.backtest(trades)` replays trades you supply over the history skewtape records and gives their P&L before and after fees. It is arithmetic on history: it forecasts nothing, suggests no trade and optimises nothing.

```python
# Two trades on a real Kalshi market that resolved yes on 3 Nov 2026; the prices are illustrative, not the market's.
trades = [
    {"venue": "kalshi", "market_id": "KXKBORFI-26NOV030430SAMKTW-Y", "token_id": "yes", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "100", "price": "0.40"},
    {"venue": "kalshi", "market_id": "KXKBORFI-26NOV030430SAMKTW-Y", "token_id": "yes", "side": "sell", "ts": "2026-11-02T20:00:00Z", "size": "30", "price": "0.62"},
]
result = sk.backtest(trades, as_of=datetime(2026, 11, 4, tzinfo=timezone.utc))
print(result.totals.pnl, result.totals.pnl_before_fees, result.totals.fees)
for position in result.positions:
    print(position.token_id, position.status, position.outcome, position.pnl_raw)
```

- **Prices.** A trade carries `price` (0 to 1) or an exact `notional_raw`, or neither: then the last fill (`history="fills"`, the default, Builder and Pro) or candle (`history="candles"`, `candle_res=`, `1h` by default; any size on Builder and Pro, Polymarket `1d` only on Free and History) at or before its time prices it. A candle prices a time only once its bucket has ended. `lookback` (a day by default) is how far back it looks, a candle more for candles. An open position at `as_of` is marked the same way. Trades that all carry a price, on markets resolved by `as_of`, read no fills or candles, so they run on every plan.
- **What it reads.** The fee rows of the trades' venues, their markets and those markets' resolutions (a request per 100 markets), and the history windows above. Pass any of them (`fees=`, `markets=`, `resolutions=`, `fills=`, `candles=`) to read nothing for it.
- **Fees.** The schedule row in force for the market's `fee_category` at the trade's time, as on [Fees](https://docs.skewtape.com/fees); `role="maker"` pays the maker fee where the venue charges one. A trade no row covers is refused, and the error names it. Where the data policy withholds a market's `fee_category` (the market row reads `blocked` true), give it on the trade (`fee_category=`), or pass `on_missing_fee="zero"` to count the fee as zero with a warning.
- **Value.** At `as_of` (now by default), each position is worth what its market resolved to (1 a share for the outcome it resolved to, 0 for the other), or, still open, the last price on record. A market whose current word is a reversal (it resolved, then the venue's word changed) is valued as open, at the last price on record, so it needs the history read on its window. A voided market is valued only with `void_payout=`, since what a venue pays on a void is its rule. Nothing after `as_of` is read.
- **Exact.** Amounts are integers in raw units (`totals.decimals`), prices exact fractions; `run_backtest(...)` is the same arithmetic over data you pass in, with no request. `conformance/backtest.json` pins it; the TypeScript SDK passes the same vectors, and every fee in them is checked against skewtape's own fee code. `taker_fee_raw`, `maker_fee_raw` and `select_fee_row` are exported for fills you price yourself.

## Live feed

`sk.stream(topics)` reads the live feed (Builder and Pro) and reconnects by itself: it resumes from the last event it gave you, so nothing is missed or given twice, waits longer after each failed connection, and drops a trade it already gave you, by `(venue, tx_hash, log_index)`. It yields the server's messages as dicts: `event`, `snapshot`, `resync`, and the errors that leave the connection running. An error reconnecting cannot fix (a bad key, a plan without the feed or the topic) raises. It needs the `stream` extra: `pip install "skewtape[stream]"`.

```python
with sk.stream(["trades"], venues=["limitless"]) as stream:
    for msg in stream:
        if msg["op"] == "event" and msg["kind"] == "trade":
            fill = msg["payload"]
            print(fill["market_id"], fill["price"], fill["size_raw"])
        elif msg["op"] == "event" and msg["kind"] == "trade_withdrawn":
            ...  # drop the trade it names: its block left the chain
```

`stream.resume_from` is where the stream would resume: keep it, and pass it as `resume_from=` to go on later from there (`stream.last_seq` is the last event's seq only, unset before the first event). Before the first event it resumes from where the first connection started, so a quiet stream misses nothing across a deploy either. If the account resumes more often than its plan allows, the feed refuses with `replay_limited`: the stream yields that error, which says how long the wait is, then waits and subscribes again. A topic your plan no longer covers is told once as an error and left out when it reconnects; the other topics go on. The key never reaches your logs: the websockets library's debug log, which prints headers, is held at INFO for the stream's connections. The connection is verified with the same CA certificates as the REST calls (certifi's bundle, or the ones `SSL_CERT_FILE` names), and a certificate it cannot verify raises `ConfigurationError` rather than retrying. `stream.close()` ends it, a wait included.

## Kalshi, live and optional

skewtape's Kalshi data (markets, fills, candles, resolutions) comes from the calls above, under the Kalshi data licence. `sk.kalshi()` is something else: an optional live client that calls Kalshi's Trade API from your machine, under your own Kalshi membership, for a reading of the live venue beside that history. It is read only, writes nothing to disk, and never talks to a skewtape host.

```python
kalshi = sk.kalshi()  # public requests; with your own key: sk.kalshi(access_key=key_id, private_key=pem)

# The live Kalshi markets of a matched event, found by the ticker its kalshi
# members carry.
event = sk.events.get("st_evt_00412")
for market in kalshi.markets_for(event):
    print(market.ticker, market.status, market.yes_bid_dollars, market.yes_ask_dollars)

book = kalshi.orderbook("KXKBORFI-26NOV030430SAMKTW-Y", depth=5)
print(book.best_yes_bid, book.best_no_bid)

for trade in kalshi.trades(ticker="KXKBORFI-26NOV030430SAMKTW-Y", since=since):
    print(trade.created_time, trade.taker_outcome_side, trade.yes_price_dollars, trade.count_fp)

sticks = kalshi.candlesticks("KXKBORFI-26NOV030430SAMKTW-Y", period="1h", since=since)
```

- `kalshi.markets(status=, series_ticker=, event_ticker=, tickers=)`, `kalshi.market(ticker)`, `kalshi.trades(ticker=, since=, until=)`, `kalshi.orderbook(ticker, depth=)` and `kalshi.candlesticks(ticker, period=, since=, until=)` (`1m`, `1h` or `1d`; a Kalshi `1d` stick is a New York day). The two lists take `limit=` (the most items) and `page_size=` as the lists above do. `kalshi.tickers(event)` and `kalshi.markets_for(event)` read a matched event's `kalshi` members, whose `market_id` is the Kalshi ticker.
- Prices and counts are Kalshi's own strings; every row keeps the whole JSON object in `.raw`.
- Kalshi serves older trades and settled markets from its `/historical` routes, past a cutoff that moves, and this client does not call them: for that history use `sk.fills` and `sk.markets`.
- Your key goes in the arguments, from wherever you keep it; the client reads no environment variable. With one, every request is signed as Kalshi's docs describe (Ed25519 or RSA; `pip install 'skewtape[kalshi]'` brings the signing) and counts against your account's rate-limit tier. Without one the calls are public requests. Kalshi's terms and rate limits apply to them, not your skewtape plan.
- A `429` is retried with a backoff (0.5, 1 and 2 seconds); any other error raises `KalshiError`, a `SkewtapeError` with Kalshi's `code`, `message` and `details`.

## Notebooks

[`notebooks/01_parity_spread.ipynb`](https://github.com/skewtape/skewtape-python/blob/main/notebooks/01_parity_spread.ipynb) measures the cross-venue parity spread on the free sample: for the members of a matched event that resolve alike, how far a Yes on one venue and a No on another stray from the one dollar they pay together, hour by hour, before and after each venue's taker fee. It reads the sample's Parquet files with pandas and makes no network call. Download the sample from [api.skewtape.com/sample/latest](https://api.skewtape.com/sample/latest) ([docs.skewtape.com/history](https://docs.skewtape.com/history)); each sample ships the notebook too: unzip it and run the notebook there, or point `SKEWTAPE_SAMPLE_DIR` at the folder.

Two more read a History snapshot (the History plan's files, or the latest snapshot on Pro), with pandas and DuckDB, and make no network call. Run them in the snapshot's folder, or point `SKEWTAPE_HISTORY_DIR` at it:

- [`notebooks/02_longshot_pattern.ipynb`](https://github.com/skewtape/skewtape-python/blob/main/notebooks/02_longshot_pattern.ipynb): price and outcome. Every trade in a market with a known result, in ten-cent price bins, with how often its token paid, after Qin and Yang (arXiv 2606.04217, Table 3).
- [`notebooks/03_maker_rebates.ipynb`](https://github.com/skewtape/skewtape-python/blob/main/notebooks/03_maker_rebates.ipynb): the fee table's maker rebates and maker fees, applied to every trade by venue, fee category and month, and the fee a venue reports set against the schedule's.

They describe what happened in the data; they are not forecasts. `pip install pandas pyarrow matplotlib duckdb notebook` runs all three.

`notebooks/charts.py` draws the website's five static charts from an unzipped bundle with this package: the parity spread of one matched event over time, a question two venues list under different rules, the fee impact on a simple backtest, one event's price on two venues hour by hour around the same news, and what a taker fee takes at each price. `--charts` draws some of them. Each is an SVG and a PNG with the bundle's date in the image, and `charts.json` gives its caption and the code that draws it. It checks the bundle against its checksums, prices fees with the SDK's fee arithmetic, and makes no network call: `pip install skewtape pandas pyarrow matplotlib`, then `python notebooks/charts.py <unzipped bundle> <output folder>`. It holds every title, caption and rule note to the copy rules and stops on a break; `--title EVENT_ID=TEXT` and `--rule-note TEXT` replace the text.

`skewtape._generated` is generated from the public OpenAPI document and never edited by hand; the facade above is this package. `AGENTS.md` tells a coding agent how to use it. The version's major and minor follow the API's version.

## Routing an order with your own code

`skewtape.route(...)` (also `sk.route`) builds an unsigned order and stops there: it never signs, never sends, never takes a private key, and needs no skewtape key. The builder code or fee it carries is yours; omit it and the order carries none. The package holds no skewtape code or account, and a test keeps it that way.

```python
import skewtape

# Polymarket: a V2 order to sign as EIP-712 typed data. exchange is the book's
# ("ctf", "neg_risk" or "protocol_v2"); tick_size is the book's tick.
order = skewtape.route(
    venue="polymarket", exchange="ctf", token_id="71321045679252212594626385532706912750332728571942532289631379312455583992563",
    side="BUY", price="0.52", size="10", tick_size="0.01", maker=your_address,
    builder=your_builder_code,  # optional: your bytes32 code from your Polymarket profile
)
signature = your_signer(order.typed_data)  # your wallet signs; the SDK never sees a key
body = order.post_body(signature=signature, owner=your_clob_api_key_id)  # POST /order, with your CLOB credentials

# Hyperliquid HIP-4 outcomes: an order on side 0 or 1 of an outcome (coin
# "#960" is outcome 96, side 0), signed by the key that trades (an API wallet).
hl = skewtape.route(
    venue="hyperliquid", outcome=96, side=0, is_buy=False, price="0.55", size="20",
    builder=your_builder_address, builder_fee=10,  # optional, yours: 10 is 1 basis point
)
body = hl.post_body(your_api_wallet_signer(hl.typed_data))  # POST to hl.exchange_url

# Once per builder, the user's main wallet approves your maximum fee.
approval = skewtape.hyperliquid_approve_builder_fee(builder=your_builder_address, max_fee_rate="0.01%", signature_chain_id=42161)
# The wallet signs approval.typed_data; a signer that signs a hash signs approval.digest.
```

- **Polymarket:** the order is the V2 `Order` (salt, maker, signer, tokenId, makerAmount, takerAmount, side, signatureType, timestamp, metadata, builder), on the exchange's EIP-712 domain: "Polymarket CTF Exchange", version "2" for `ctf` and `neg_risk`, "3" for a Protocol V2 book (`protocol_v2`), Polygon. Amounts follow Polymarket's rounding by tick size. A limit order (`GTC`, `GTD` with `expiration` in Unix seconds) and a market SELL (`FOK`, `FAK`) take `size` in shares; a market BUY takes `amount`, the USD to spend, with `price` the most you pay. `signature_type` is `EOA` (the default; `signer` is the maker), `POLY_PROXY` or `POLY_GNOSIS_SAFE` (pass `signer`). A Deposit Wallet order (`POLY_1271`) is signed through an ERC-7739 wrapper this builder does not produce. Builder fee rates are set on your Polymarket profile, not in the order.
- **Hyperliquid (HIP-4 outcomes):** the order is an L1 action, signed as a "phantom agent" on the EIP-712 domain "Exchange", chain 1337, so it is signed by a key you hold (usually an API wallet your user approved), not a browser wallet on its own chain. `builder` and `builder_fee` (tenths of a basis point, at most 1000) are yours, both or neither; your user first approves your maximum fee with their main wallet (`hyperliquid_approve_builder_fee`). Prices have at most 5 significant figures and 8 decimals less `sz_decimals` (pass it if you have it: the docs do not give one for outcomes); `tif` is `Gtc`, `Ioc` or `Alo`; `nonce` is now in milliseconds by default. Hyperliquid's HIP-4 page says outcome fees are zero for testing and builders earn on sell orders, its fees page that fees are charged on closing or settling: the order is the same either way.
- **Your users are your responsibility:** who may trade on which venue, from where, under which terms. `skewtape.geoblock.polymarket()` asks Polymarket whether it would take orders from this machine's network location: `status` is `"allowed"`, `"blocked"` or `"unknown"`, and any failure (network, timeout, an unexpected reply) is `"unknown"`, never `"allowed"`. It is one indication, not a licence.

## Licence

MIT, copyright 2026 Blockbrainers SAS (skewtape): see [LICENSE](LICENSE).
