"""sk.geoblock.polymarket(): the venue's own answer, unknown on any failure."""

from __future__ import annotations

import httpx
import pytest

from skewtape import geoblock


def client(handler: object) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


def test_allowed_and_blocked() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"blocked": False, "ip": "203.0.113.42", "country": "PT", "region": "11"})

    r = geoblock.polymarket(http=client(handler))
    assert (r.status, r.allowed, r.country, r.region, r.ip) == ("allowed", True, "PT", "11", "203.0.113.42")
    assert str(seen[0].url) == "https://polymarket.com/api/geoblock" and seen[0].method == "GET"
    # Nothing of Skewtape's goes with it: no key, no order.
    assert "x-api-key" not in {k.lower() for k in seen[0].headers} and seen[0].content == b""

    r = geoblock.polymarket(http=client(lambda req: httpx.Response(200, json={"blocked": True, "ip": "203.0.113.42", "country": "US", "region": "NY"})))
    assert (r.status, r.allowed, r.country) == ("blocked", False, "US")


def _raise(exc: Exception) -> object:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


@pytest.mark.parametrize(
    "handler",
    [
        _raise(httpx.ConnectError("no route")),
        _raise(httpx.ReadTimeout("slow")),
        _raise(RuntimeError("anything")),
        lambda req: httpx.Response(500, json={"blocked": False}),
        lambda req: httpx.Response(403, text="forbidden"),
        lambda req: httpx.Response(200, text="<html>not json</html>"),
        lambda req: httpx.Response(200, json={"blocked": "false"}),
        lambda req: httpx.Response(200, json={"country": "FR"}),
        lambda req: httpx.Response(200, json=[{"blocked": False}]),
    ],
)
def test_unknown_on_any_failure(handler: object) -> None:
    """A network failure, a timeout, a status other than 200, a body that is
    not JSON or has no boolean blocked: unknown, never allowed."""
    r = geoblock.polymarket(http=client(handler))
    assert r.status == "unknown" and not r.allowed and r.detail


def test_a_redirect_is_not_followed() -> None:
    """A 3xx is unknown, even through a client that follows redirects: the
    answer must be polymarket.com's own (the TypeScript SDK asks fetch for a
    manual redirect too)."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "polymarket.com":
            return httpx.Response(301, headers={"location": "https://www.polymarket.com/api/geoblock"})
        return httpx.Response(200, json={"blocked": False})

    following = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    r = geoblock.polymarket(http=following)
    assert (r.status, r.detail) == ("unknown", "HTTP 301")
    assert seen == ["https://polymarket.com/api/geoblock"]


def test_closes_its_own_client(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[bool] = []

    class Fake(httpx.Client):
        def close(self) -> None:
            closed.append(True)
            super().close()

    monkeypatch.setattr(geoblock.httpx, "Client", lambda **kw: Fake(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"blocked": True}))))
    assert geoblock.polymarket().status == "blocked"
    assert closed == [True]
