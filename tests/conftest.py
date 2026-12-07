"""A mock API from the shared goldens in sdk/testdata (the docs pages' sample
responses, which tape's tests keep valid against the spec). Both SDKs read
the same files, so they are tested on the same bytes."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

import skewtape

# The goldens: testdata/ beside the package in the SDK repository (the release
# mirrors sdk/testdata there), sdk/testdata when the package is staged in tape.
PACKAGE = Path(__file__).resolve().parents[1]
TESTDATA = next((p for p in (PACKAGE / "testdata", PACKAGE.parent / "testdata") if p.is_dir()), PACKAGE / "testdata")
# The conformance vectors: conformance/ beside the package in the SDK
# repository (the release copies them there), tape's conformance/ when staged.
CONFORMANCE = next((p for p in (PACKAGE / "conformance", PACKAGE.parents[1] / "conformance") if p.is_dir()), PACKAGE / "conformance")


def conformance(name: str) -> dict:
    return json.loads((CONFORMANCE / f"{name}.json").read_text())


# The Kalshi client's fixtures: testdata-kalshi/ beside the package in the SDK
# repository, sdk/testdata-kalshi when staged in tape. golden("kalshi/x") reads
# them, so the tests name them as before.
KALSHI_TESTDATA = next((p for p in (PACKAGE / "testdata-kalshi", PACKAGE.parent / "testdata-kalshi") if p.is_dir()), PACKAGE / "testdata-kalshi")


def golden(name: str) -> dict:
    if name.startswith("kalshi/"):
        return json.loads((KALSHI_TESTDATA / f"{name[len('kalshi/'):]}.json").read_text())
    return json.loads((TESTDATA / f"{name}.json").read_text())


class MockAPI:
    """Serves the goldens by path, records every request, and can answer with
    an error envelope or a 429 for the next N calls. Rows put in rows[path]
    are served filtered as the API filters them: venue, market_id (any of
    them), and ts in [from, to)."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.rate_limit_next = 0
        self.retry_after = "2"
        self.pages: dict[str, list[dict]] = {}
        self.errors: dict[str, tuple[int, dict]] = {}
        self.files: dict[str, bytes] = {}
        self.rows: dict[str, list[dict]] = {}
        # paged[path] are rows served as the API pages them: limit rows from
        # the cursor (100 without one), next_cursor the place of the next row,
        # None on the last page; a limit outside 1 to 1,000 is refused (400).
        self.paged: dict[str, list[dict]] = {}
        # bundles is GET /v1/bundles' list; a link asked for a file of one
        # (POST /v1/downloads/{bundle}/url) points at files[/{bundle}/{path}].
        self.bundles: list[dict] = []
        self.links: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path in self.files:
            return self._file(request, self.files[path])
        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            return httpx.Response(
                429,
                headers={"Retry-After": self.retry_after, "Content-Type": "application/json"},
                json={"error": {"code": "rate_limited", "message": "Slow down.", "docs_url": "https://docs.skewtape.com/errors#rate_limited", "request_id": "req_429"}},
            )
        if path in self.errors:
            status, envelope = self.errors[path]
            return httpx.Response(status, json=envelope, headers={"X-Request-Id": "req_err"})
        if path == "/v1/bundles" and self.bundles:
            return httpx.Response(200, json={"bundles": self.bundles, "locked_bundles": []})
        if path.startswith("/v1/downloads/") and path.endswith("/url") and request.method == "POST":
            bundle = path[len("/v1/downloads/") : -len("/url")]
            file_path = json.loads(request.content)["path"]
            self.links.append((bundle, file_path))
            return httpx.Response(200, json={"url": f"https://files.example/{bundle}/{file_path}", "expires_at": "2026-11-15T13:00:00Z"})
        if path in self.paged:
            rows = self.paged[path]
            size = int(request.url.params.get("limit") or 100)
            if not 1 <= size <= 1000:
                return httpx.Response(400, json={"error": {"code": "invalid_request", "message": "limit must be between 1 and 1000.", "docs_url": "https://docs.skewtape.com/errors#invalid_request", "request_id": "req_400"}})
            start = int(request.url.params.get("cursor") or 0)
            end = start + size
            return httpx.Response(200, json={"data": rows[start:end], "next_cursor": str(end) if end < len(rows) else None})
        if path in self.rows:
            return httpx.Response(200, json={"data": self._filtered(request, self.rows[path]), "next_cursor": None})
        if path in self.pages:
            cursor = parse_qs(request.url.query.decode()).get("cursor", [None])[0]
            for page in self.pages[path]:
                if page.get("_cursor") == cursor:
                    body = {k: v for k, v in page.items() if k != "_cursor"}
                    return httpx.Response(200, json=body)
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "No such page.", "docs_url": "", "request_id": "req_404"}})
        name = {
            "/v1/markets": "markets",
            "/v1/matched_events": "matched_events",
            "/v1/fills": "fills",
            "/v1/candles": "candles",
            "/v1/resolutions": "resolutions",
            "/v1/fees": "fees",
            "/v1/venues": "venues",
        }.get(path)
        if name:
            return httpx.Response(200, json=golden(name))
        if path.startswith("/v1/matched_events/"):
            event = golden("matched_event")
            if path.rsplit("/", 1)[1] == event["event_id"]:
                return httpx.Response(200, json=event)
        if path.startswith("/v1/markets/"):
            venue, market_id = path[len("/v1/markets/") :].split("/", 1)
            for m in golden("markets")["data"]:
                if m["venue"] == venue and m["market_id"] == market_id:
                    return httpx.Response(200, json=m)
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "No such thing.", "docs_url": "https://docs.skewtape.com/errors#not_found", "request_id": "req_404"}})

    @staticmethod
    def _filtered(request: httpx.Request, rows: list[dict]) -> list[dict]:
        params = request.url.params
        ids = params.get_list("market_id")
        start, end = params.get("from"), params.get("to")

        def at(s: str) -> dt.datetime:
            return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))

        out = []
        for row in rows:
            if params.get("venue") and row["venue"] != params["venue"]:
                continue
            if ids and row["market_id"] not in ids:
                continue
            if start and at(row["ts"]) < at(start):
                continue
            if end and at(row["ts"]) >= at(end):
                continue
            out.append(row)
        return out

    def _file(self, request: httpx.Request, content: bytes) -> httpx.Response:
        rng = request.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start = int(rng[len("bytes=") :].rstrip("-"))
            if start >= len(content):
                # The range starts past the end: the file host says so.
                return httpx.Response(416, headers={"Content-Range": f"bytes */{len(content)}"})
            return httpx.Response(
                206,
                content=content[start:],
                headers={"Content-Range": f"bytes {start}-{len(content) - 1}/{len(content)}"},
            )
        return httpx.Response(200, content=content, headers={"Content-Length": str(len(content))})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def api() -> MockAPI:
    return MockAPI()


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def sk(api: MockAPI, sleeps: list[float]) -> skewtape.Skewtape:
    return skewtape.Skewtape(
        api_key="st_test_key",
        httpx_client=httpx.Client(base_url=skewtape.DEFAULT_BASE_URL, transport=api.transport()),
        sleep=sleeps.append,
    )


KALSHI_PREFIX = "/trade-api/v2"


@pytest.fixture(autouse=True)
def _no_kalshi_key_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """tape's own Kalshi key variables are never set while the SDK tests run
    (the SDK does not read them; this keeps a machine that has them honest)."""
    monkeypatch.delenv("KALSHI_ACCESS_KEY", raising=False)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_PEM", raising=False)


class KalshiMock:
    """A mock of Kalshi's Trade API serving the hand-built fixtures in
    sdk/testdata-kalshi (scripts/sdk-kalshi-fixtures.py: made-up tickers,
    neutral text, the shapes of Kalshi's API docs). Records every request; can
    answer a 429 (Kalshi's body, no Retry-After) for the next N calls. Never a
    Skewtape host: the tests assert the client stays on this one."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.rate_limit_next = 0
        self.retry_after: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        q = request.url.params
        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            headers = {"Retry-After": self.retry_after} if self.retry_after else {}
            return httpx.Response(429, json=golden("kalshi/error_429"), headers=headers)
        if not path.startswith(KALSHI_PREFIX + "/"):
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "no such route"}})
        route = path[len(KALSHI_PREFIX) :]
        if route == "/markets":
            if q.get("tickers"):
                wanted = q["tickers"].split(",")
                rows = golden("kalshi/markets_page1")["markets"] + golden("kalshi/markets_page2")["markets"]
                return httpx.Response(200, json={"cursor": "", "markets": [m for m in rows if m["ticker"] in wanted]})
            return httpx.Response(200, json=golden("kalshi/markets_page2" if q.get("cursor") else "kalshi/markets_page1"))
        if route == "/markets/trades":
            return httpx.Response(200, json=golden("kalshi/trades_page2" if q.get("cursor") else "kalshi/trades_page1"))
        parts = route.strip("/").split("/")
        if parts[0] == "markets" and len(parts) == 2:
            market = golden("kalshi/market")
            if parts[1] == market["market"]["ticker"]:
                return httpx.Response(200, json=market)
            # The flat error shape of the docs' ErrorResponse schema.
            return httpx.Response(404, json=golden("kalshi/error_404_flat"))
        if parts[0] == "markets" and len(parts) == 3 and parts[2] == "orderbook":
            return httpx.Response(200, json=golden("kalshi/orderbook"))
        if parts[0] == "series" and len(parts) == 5 and parts[4] == "candlesticks":
            sticks = golden("kalshi/candlesticks")
            # Any market whose series is its ticker's first segment gets the
            # fixture's sticks under its own ticker; another series is a 404.
            if parts[1] == parts[3].split("-", 1)[0]:
                return httpx.Response(200, json=dict(sticks, ticker=parts[3]))
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "market not found"}})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "no such route"}})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def hosts(self) -> set[str]:
        return {r.url.host for r in self.requests}


@pytest.fixture
def kalshi_api() -> KalshiMock:
    return KalshiMock()
