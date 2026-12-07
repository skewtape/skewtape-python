"""An enum value this version does not name never fails a response.

The API adds values to its enums (a fill's side gained "unknown"). A client
released before such a value keeps it as it was sent: the page still decodes,
the value equals its string and writes back as it came. A request is still
held to the values this version names.
"""

from __future__ import annotations

import datetime as dt
import enum
import importlib
import pkgutil

import pytest

import skewtape
from conftest import MockAPI, golden
from skewtape._generated import models
from skewtape._generated.models.fill import Fill
from skewtape._generated.models.fill_side import FillSide

LATER = "a_value_a_later_version_added"


def generated_enums() -> list[type[enum.Enum]]:
    found: dict[str, type[enum.Enum]] = {}
    for info in pkgutil.iter_modules(models.__path__):
        module = importlib.import_module(f"{models.__name__}.{info.name}")
        for value in vars(module).values():
            if isinstance(value, type) and issubclass(value, enum.Enum) and value.__module__ == module.__name__:
                found[value.__name__] = value
    return [found[name] for name in sorted(found)]


def test_every_generated_enum_keeps_a_value_it_does_not_name() -> None:
    enums = generated_enums()
    assert len(enums) >= 30, "the generated models' enums were not found"
    for kind in enums:
        assert issubclass(kind, enum.StrEnum), f"{kind.__name__} is no string enum: open it too"
        kept = kind(LATER)
        assert isinstance(kept, kind), kind.__name__
        assert kept == LATER and kept.value == LATER and str(kept) == LATER, kind.__name__
        assert kept not in list(kind), f"{kind.__name__}: it is none of the named members"
        assert all(kind(member.value) is member for member in kind), f"{kind.__name__}: a named value is still its member"
        with pytest.raises(ValueError):
            kind(7)


def test_the_fill_side_names_unknown() -> None:
    assert FillSide("unknown") is FillSide.UNKNOWN
    assert [side.value for side in FillSide] == ["buy", "sell", "unknown"]


def test_a_fills_page_with_a_side_this_version_does_not_name_is_read(sk: skewtape.Skewtape, api: MockAPI) -> None:
    rows = golden("fills")["data"]
    later = dict(rows[0], side=LATER, tx_hash="0xlater")
    unknown = dict(rows[0], side="unknown", tx_hash="0xunknown")
    api.pages["/v1/fills"] = [{"_cursor": None, "data": [later, unknown, *rows], "next_cursor": None}]
    fills = list(sk.fills(venue=rows[0]["venue"], since=dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)))
    assert len(fills) == len(rows) + 2, "the whole page, not an error"
    assert fills[0].side == LATER and fills[0].side.value == LATER
    assert fills[0].to_dict()["side"] == LATER, "written back as it came"
    assert fills[1].side is FillSide.UNKNOWN
    assert fills[2].side is FillSide(rows[0]["side"])
    assert Fill.from_dict(fills[0].to_dict()).side == LATER


def test_a_matched_event_with_a_status_this_version_does_not_name_is_read(sk: skewtape.Skewtape, api: MockAPI) -> None:
    event = golden("matched_event")
    event["status"] = LATER
    event["members"][0]["status"] = LATER
    api.pages["/v1/matched_events/st_evt_00412"] = [{"_cursor": None, **event}]
    got = sk.events.get("st_evt_00412")
    assert got.status == LATER
    assert got.members[0].status == LATER
    assert got.members[1].status == event["members"][1]["status"]


def test_a_request_is_still_held_to_the_values_this_version_names(sk: skewtape.Skewtape, api: MockAPI) -> None:
    with pytest.raises(skewtape.ConfigurationError, match=f"'{LATER}' is not one of closed, open, resolved, voided"):
        sk.markets(status=[LATER])
    with pytest.raises(skewtape.ConfigurationError):
        sk.markets(sort=LATER)
    assert api.requests == [], "refused before any request"
