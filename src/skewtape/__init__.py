"""Skewtape: prediction-market data across venues in one schema.

    import skewtape

    sk = skewtape.Skewtape()  # the key from SKEWTAPE_API_KEY, or api_key=...
    for event in sk.events(min_confidence=0.9, resolution_equal=True):
        print(event.event_id, event.question_canonical)

sk.kalshi() is the optional live Kalshi client under the user's own Kalshi
membership (skewtape.kalshi), apart from the API: Skewtape's Kalshi data comes
from the calls above.

The hand-written facade lives in this package; the client the OpenAPI
document generates lives in skewtape._generated and is never edited.
"""

from . import geoblock
from .backtest import BacktestError, BacktestResult, BacktestWarning, PositionResult, Totals, Trade, TradeResult, run_backtest
from .client import DEFAULT_BASE_URL, Client, Page, Paginated, Skewtape
from .paginated import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from .stream import Stream
from .download import ChecksumError, download_file, verify_checksums
from .fees import FeeError, FeeRow, maker_fee_raw, select_fee_row, taker_fee_raw
from .errors import (
    AuthenticationError,
    BlockedError,
    ConfigurationError,
    ForbiddenPlanError,
    InvalidRequestError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    ServerError,
    SkewtapeError,
)
from .kalshi import (
    DEFAULT_KALSHI_BASE_URL,
    Kalshi,
    KalshiCandlestick,
    KalshiError,
    KalshiLevel,
    KalshiMarket,
    KalshiOHLC,
    KalshiOrderbook,
    KalshiTrade,
    kalshi_tickers,
    series_ticker_of,
)
from .quote import BookRequest, BookUnavailable, Quote, quote_from_context
from .quote_math import (
    InvalidQuoteInputError,
    QuoteError,
    QuoteResult,
    RuleMismatchError,
    VenueUnreachableError,
    compute_quote,
)
from .route import PolymarketOrder, RouteError, route
from .route_hyperliquid import HyperliquidApproveBuilderFee, HyperliquidOrder, hyperliquid_approve_builder_fee
from .version import __version__

__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_KALSHI_BASE_URL",
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "AuthenticationError",
    "BacktestError",
    "BacktestResult",
    "BacktestWarning",
    "BlockedError",
    "BookRequest",
    "BookUnavailable",
    "ChecksumError",
    "Client",
    "ConfigurationError",
    "FeeError",
    "FeeRow",
    "ForbiddenPlanError",
    "HyperliquidApproveBuilderFee",
    "HyperliquidOrder",
    "InvalidQuoteInputError",
    "InvalidRequestError",
    "Kalshi",
    "KalshiCandlestick",
    "KalshiError",
    "KalshiLevel",
    "KalshiMarket",
    "KalshiOHLC",
    "KalshiOrderbook",
    "KalshiTrade",
    "NotFoundError",
    "Page",
    "Paginated",
    "PolymarketOrder",
    "PositionResult",
    "QuotaExceededError",
    "Quote",
    "QuoteError",
    "QuoteResult",
    "RateLimitError",
    "RouteError",
    "RuleMismatchError",
    "ServerError",
    "Skewtape",
    "SkewtapeError",
    "Stream",
    "Totals",
    "Trade",
    "TradeResult",
    "VenueUnreachableError",
    "__version__",
    "compute_quote",
    "download_file",
    "geoblock",
    "hyperliquid_approve_builder_fee",
    "kalshi_tickers",
    "maker_fee_raw",
    "quote_from_context",
    "route",
    "run_backtest",
    "select_fee_row",
    "series_ticker_of",
    "taker_fee_raw",
    "verify_checksums",
]
