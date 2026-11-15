"""sk.geoblock: whether a venue would accept orders from this machine's
network location, as the venue itself says (ARCHITECTURE 13.3).

    result = skewtape.geoblock.polymarket()
    if result.status != "allowed":
        ...  # do not route this user's orders to Polymarket

It asks the venue, not Skewtape, and answers "unknown" on any failure: a
network error, a timeout, an unexpected status or body. It never answers
"allowed" unless the venue said so. The developer is responsible for their
users: this is one check for the machine it runs on, not a licence, and it
says nothing about the venue's terms or the law where the user is.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import httpx

# GET https://polymarket.com/api/geoblock answers {"blocked", "ip", "country",
# "region"} ("This endpoint is on polymarket.com, not the API servers",
# docs.polymarket.com/api-reference/geoblock.md, read 14 Nov 2026). The page
# lists blocked and close-only jurisdictions and does not say how close-only
# ones answer, so "allowed" means only that the venue answered blocked false.
POLYMARKET_GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
DEFAULT_TIMEOUT = 5.0

Status = Literal["allowed", "blocked", "unknown"]


@dataclass(frozen=True)
class GeoblockResult:
    """What the venue said: status "allowed" (it answered blocked false),
    "blocked" (blocked true), or "unknown" (anything else; detail says why).
    country (ISO 3166-1 alpha-2), region and ip are the venue's, when it gave
    them."""

    status: Status
    detail: str
    country: str | None = None
    region: str | None = None
    ip: str | None = None

    @property
    def allowed(self) -> bool:
        return self.status == "allowed"


def _text(v: object) -> str | None:
    return v if isinstance(v, str) and v else None


def polymarket(*, timeout: float = DEFAULT_TIMEOUT, http: httpx.Client | None = None) -> GeoblockResult:
    """Ask Polymarket whether it would take orders from this machine's
    network location. Sends nothing but the request: no Skewtape key, no
    order. http: an httpx client to use (tests pass one with a mock
    transport); by default a fresh one, closed after the call."""
    client = http or httpx.Client(timeout=timeout)
    try:
        # A redirect is not followed, even by a client passed in that would:
        # the answer must be polymarket.com's own.
        response = client.get(POLYMARKET_GEOBLOCK_URL, timeout=timeout, follow_redirects=False)
        if response.status_code != 200:
            return GeoblockResult("unknown", f"HTTP {response.status_code}")
        body = response.json()
    except Exception as exc:  # any failure is unknown, never allowed
        return GeoblockResult("unknown", f"{type(exc).__name__}: {exc}")
    finally:
        if http is None:
            client.close()
    if not isinstance(body, dict) or not isinstance(body.get("blocked"), bool):
        return GeoblockResult("unknown", "the reply carries no boolean blocked field")
    status: Status = "blocked" if body["blocked"] else "allowed"
    detail = "the venue answered blocked" if body["blocked"] else "the venue answered not blocked"
    return GeoblockResult(status, detail, country=_text(body.get("country")), region=_text(body.get("region")), ip=_text(body.get("ip")))


__all__ = ["POLYMARKET_GEOBLOCK_URL", "GeoblockResult", "polymarket"]
