"""Skewtape: prediction-market data across venues in one schema.

    import skewtape

    sk = skewtape.Skewtape()  # the key from SKEWTAPE_API_KEY, or api_key=...
    for event in sk.events(min_confidence=0.9, resolution_equal=True):
        print(event.event_id, event.question_canonical)

The hand-written facade lives in this package; the client the OpenAPI
document generates lives in skewtape._generated and is never edited.
"""

from .client import DEFAULT_BASE_URL, Client, Page, Paginated, Skewtape
from .download import ChecksumError, download_file, verify_checksums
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
from .version import __version__

__all__ = [
    "DEFAULT_BASE_URL",
    "AuthenticationError",
    "BlockedError",
    "ChecksumError",
    "Client",
    "ConfigurationError",
    "ForbiddenPlanError",
    "InvalidRequestError",
    "NotFoundError",
    "Page",
    "Paginated",
    "QuotaExceededError",
    "RateLimitError",
    "ServerError",
    "Skewtape",
    "SkewtapeError",
    "__version__",
    "download_file",
    "verify_checksums",
]
