"""A mock API from the shared goldens in sdk/testdata (the docs pages' sample
responses, which tape's tests keep valid against the spec). Both SDKs read
the same files, so they are tested on the same bytes."""

from __future__ import annotations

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


def golden(name: str) -> dict:
    return json.loads((TESTDATA / f"{name}.json").read_text())


class MockAPI:
    """Serves the goldens by path, records every request, and can answer with
    an error envelope or a 429 for the next N calls."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.rate_limit_next = 0
        self.retry_after = "2"
        self.pages: dict[str, list[dict]] = {}
        self.errors: dict[str, tuple[int, dict]] = {}
        self.files: dict[str, bytes] = {}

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
