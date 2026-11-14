"""The README's quickstart runs as written against the mock API (the first
python block of the README, exec'd with the key in the environment and
httpx.Client pointed at the mock), so a field that does not exist or a call
that does not fail make sdk-test, and the key format is the real one."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from conftest import MockAPI, golden

README = Path(__file__).resolve().parents[1] / "README.md"


def test_readme_quickstart_runs_against_the_mock(api: MockAPI, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    text = README.read_text()
    assert "st_live_" in text and "sk_live_" not in text, "Skewtape keys are st_live_; sk_live_ is Stripe's prefix"
    blocks = re.findall(r"```python\n(.*?)\n```", text, re.S)
    assert blocks, "the README has a python block"
    quickstart = blocks[0]
    monkeypatch.setenv("SKEWTAPE_API_KEY", "st_test_key")
    real_client = httpx.Client

    class MockClient(real_client):  # type: ignore[misc,valid-type]
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            kwargs.setdefault("transport", api.transport())
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", MockClient)
    exec(compile(quickstart, str(README), "exec"), {"__name__": "readme_quickstart"})  # noqa: S102
    out = capsys.readouterr().out
    paths = [r.url.path for r in api.requests]
    for path in ("/v1/venues", "/v1/matched_events", "/v1/matched_events/st_evt_00412", "/v1/markets", "/v1/fills"):
        assert path in paths, f"the quickstart calls {path}"
    fills = [r for r in api.requests if r.url.path == "/v1/fills"][0]
    assert fills.url.params["from"].startswith("2026-11-02T00:00:00"), "the fills window is the docs' dated one"
    assert fills.url.params["to"].startswith("2026-11-03T00:00:00")
    assert all(r.headers["X-API-Key"] == "st_test_key" for r in api.requests)
    assert golden("matched_event")["event_id"] in out
    assert str(golden("fills")["data"][0]["price"]) in out, "the fill line prints a field that exists"
