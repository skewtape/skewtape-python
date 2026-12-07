"""AGENTS.md's code blocks run, in order, against the mock API: the key from
the environment, httpx pointed at the mock. A call that does not exist, or a
field that does not, fails here (E17-T2: an agent with only the repository
completes the five calls)."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from conftest import MockAPI

AGENTS = Path(__file__).resolve().parents[1] / "AGENTS.md"
KALSHI_ROW = {
    "category": "quadratic:1",
    "effective_from": "2026-07-07T00:00:00Z",
    "effective_to": None,
    "formula": "quadratic",
    "maker_rebate_params": {},
    "min_fee_micros": None,
    "rounding": "up",
    "schema_version": "1.0.0",
    "source_url": "https://kalshi.com/docs/kalshi-fee-schedule.pdf",
    "taker_params": {"rate_micros": 70000, "round_step_micros": 1},
    "venue": "kalshi",
}


def test_agents_md_runs_against_the_mock(api: MockAPI, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    text = AGENTS.read_text()
    assert text.startswith("<!-- Rendered from tape's sdk/agents/AGENTS.md.tmpl")
    assert "st_live_" in text and "sk_live_" not in text
    for heading in ("## Install", "## Authenticate", "## The five most common calls", "## Generated code", "## Rules", "**No custody.**"):
        assert heading in text, heading
    blocks = re.findall(r"```python\n(.*?)\n```", text, re.S)
    assert len(blocks) == 6, "the client, then the five calls"
    monkeypatch.setenv("SKEWTAPE_API_KEY", "st_test_key")
    api.pages["/v1/fees"] = [{"_cursor": None, "data": [KALSHI_ROW], "next_cursor": None}]
    real_client = httpx.Client

    class MockClient(real_client):  # type: ignore[misc,valid-type]
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            kwargs.setdefault("transport", api.transport())
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", MockClient)
    scope: dict = {"__name__": "agents_md"}
    for block in blocks:
        exec(compile(block, str(AGENTS), "exec"), scope)  # noqa: S102
    paths = [r.url.path for r in api.requests]
    for path in ("/v1/matched_events", "/v1/matched_events/st_evt_00412", "/v1/markets", "/v1/fills", "/v1/candles", "/v1/fees"):
        assert path in paths, path
    markets = [r for r in api.requests if r.url.path == "/v1/markets"]
    assert [r.url.params["limit"] for r in markets] == ["5"], "the markets example is one call, for five"
    out = capsys.readouterr().out
    assert "quadratic:1 168000000" in out, "the fee example prints the row and its fee"
