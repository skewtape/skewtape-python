#!/usr/bin/env python3
"""skewtape's static charts (SPEC I3, E19-T2): five dated charts drawn with
the Python SDK from a skewtape bundle, for the website, each with its code.

1. parity_spread: the parity gap of one matched event's two members, hour by
   hour, before and after each venue's taker fee (notebook 01's measure).
2. same_question_rules: one matched event whose members do not resolve alike:
   each member's Yes, hour by hour, with the rule note that says how their
   rules differ.
3. fee_impact: a simple backtest on one venue: one Yes contract bought at
   every hourly close, valued at the last close, before and after the
   venue's taker fee.
4. same_news: one matched event's members on two venues over a few hours,
   each venue's own Yes close hour by hour, and a market's close where the
   window holds it: when each venue's price moved on the same news.
5. fee_by_price: the taker fee of one contract at each price from 1 to 99
   cents, for every fee row in force at the end of the bundle's period. It
   reads the fee table alone, no market's price.

Static and dated: the script reads the Parquet files of an unzipped bundle
(the free sample, or a bundle fetched with sk.download), checks them against
the bundle's CHECKSUMS.sha256 with skewtape.verify_checksums, and makes no
network call. A History snapshot is read from the part of it the charts
need: its manifest, CHECKSUMS.sha256, matched events, markets and fees, and
the 1h candle files of the events' members, which --plan names (each file
present is checked against CHECKSUMS.sha256; the others may be absent).
Only approved matched events are drawn. The fees come from the bundle's fee rows through the SDK's own
fee arithmetic (skewtape.quote_math). Every chart carries the bundle's date
and period in the image and in its caption (the fee-by-price chart, the
bundle's date and the day its fee rows were in force); venue names are
text, with no logo; the colours are the brand's. It draws recorded hourly
closes and fee rows only, never live prices, and suggests no trade. A fee the bundle withholds (a
masked fee category, or no fee row in force) is unknown and never counted as
zero: the chart says so and draws no after-fee line.

Usage:
    python charts.py BUNDLE_DIR OUT_DIR [--charts NAMES] [--event ID] [--rules-event ID]
                     [--backtest-event ID] [--backtest-venue VENUE] [--skip-missing]
                     [--min-hours N] [--news-event ID [--news-from UTC_TIME --news-to UTC_TIME]]
    python charts.py --plan HISTORY_DIR [--event ID] [--rules-event ID]
                     [--backtest-event ID]
    python charts.py --survey BUNDLE_DIR

Without an event id, each chart takes the event with the most hours where
both venues traded (for the parity chart, among those with every fee known
when there is one; for the backtest, a member whose taker fee is known at
every hour, the parity chart's event's first, else the rules chart's, else
any event's). A fee chart is never drawn with an unknown fee. --min-hours
sets the common hours an event needs for the parity or rules chart, and the
hours a member needs for the backtest. A line joins two closes at most
GAP_HOURS (6) apart and breaks across a longer stretch with no close; a lone
close is a dot. The same-news chart takes the event and the hours named, or
else the hour where two venues' Yes closes of one event lie furthest apart
and four hours either side (within the hours its members closed);
--min-hours does not apply to it, nor to the fee-by-price chart. --charts
draws the charts it names (all five by default); of the parity and rules
charts, when both are asked for, one must be drawn. A rule note that names
the venues A and B (the matcher's letters) stops the script, saying which
venue each stands for: --rule-note gives it in the venues' names. It writes
OUT_DIR/<chart>.svg and .png for each chart, OUT_DIR/<chart>.csv with the
hours it draws (the prices, for the fee-by-price chart), and
OUT_DIR/charts.json: each chart's title, caption, date, venues, the events
and figures it shows, and the code that draws it. A member's Yes and No are
the event's outcomes its outcome map names yes and no, in any case, or else
the ones a member's own Yes and No map to (an event can name its outcomes
"1" and "2", after a member's labels). --skip-missing leaves out, and says
so, the parity chart when no event resolving alike has the common hours, the
rules chart when no event whose members differ has, the fee chart when no
member's fee is known at every hour, the same-news chart when no event has
an hour where two venues' Yes both closed, or the fee-by-price chart when no
fee row in force charges a taker fee; a chart named by its event is never
left out.

--plan reads a History snapshot's manifest, matched events and markets
(fetched first) and prints the 1h candle files the charts read, one path a
line: for each event with members on two venues or more that hold 1h
candles in the snapshot, each member's months from its first to its last
trade (its open and close times when no trade is recorded), within the
snapshot's period and the span of the event's members on other venues.
Lines starting with "#" say how many events could fill each chart, what is
left out, and the bytes to fetch.

--survey prints, for each approved event with members on two venues or
more, its members' hours and the common hours of its two members with the
most, which the charts choose from: a way to name --event, --rules-event or
--backtest-event.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import os
import re
import sys
import textwrap
import traceback
from dataclasses import dataclass, field
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402
from matplotlib import dates as mdates, font_manager, ticker  # noqa: E402

from skewtape import verify_checksums  # noqa: E402
from skewtape.quote_math import MICRO, FeeSchedule, compute_taker_fee, exact_taker_fee  # noqa: E402

# The brand's tokens (skewtape/design-system, tokens.json, version 3), the
# carbon theme: the ground, text, lines and the one accent.
CARBON_950 = "#0b0c10"  # ground
CARBON_800 = "#1a1d25"  # raised surface: the fee band
CARBON_700 = "#282c36"  # 1 px lines and rules
FOG_400 = "#8c92a0"  # muted text, labels, axis ticks
PAPER_50 = "#f4f5f7"  # primary text
VOLT_400 = "#dbff3b"  # the accent: the line that matters
BRAND_COLOURS = (CARBON_950, CARBON_800, CARBON_700, FOG_400, PAPER_50, VOLT_400)

# The brand's typeface first, then its fallbacks; the first one installed
# draws the PNG. SVG text stays text (svg.fonttype none) and names the
# brand's stack, so a page with Recursive loaded shows it whatever machine
# drew the file.
FONTS = ("Recursive", "Helvetica Neue", "Arial", "DejaVu Sans")
SVG_FONTS = "Recursive, 'Helvetica Neue', Arial, sans-serif"

# Venue names as text, never a logo.
VENUE_NAMES = {
    "polymarket": "Polymarket",
    "kalshi": "Kalshi",
    "limitless": "Limitless",
    "myriad": "Myriad",
    "predictfun": "predict.fun",
    "opinion": "Opinion",
    "hyperliquid": "Hyperliquid",
    "polymarket_us": "Polymarket US",
}

# The charts, in the order charts.json lists them; --charts draws some.
CHART_NAMES = ("parity_spread", "same_question_rules", "fee_impact", "same_news", "fee_by_price")

# Kalshi quotes Yes and No from one book: its No is one dollar less its Yes.
ONE_BOOK_VENUES = {"kalshi"}

WIDTH_IN, HEIGHT_IN, DPI = 8.0, 4.5, 150  # 1200 x 675 pixels

# A line joins two recorded closes at most this many hours apart; across a
# longer stretch with no close it breaks, and a close with no other within
# it is a dot. Hourly closes are recorded only for hours that traded, so a
# line drawn across days without one would show prices nobody recorded.
GAP_HOURS = 6
GAP_WORDS = f"A line breaks where no close was recorded for more than {GAP_HOURS} hours; a lone close is a dot."

# Printed wherever Kalshi data shows (Kalshi's data licence).
KALSHI_CREDIT = "powered by kalshi research"

# The copy rules: no title, caption or note this script writes may hold one
# of these words, nor an em dash, an en dash or a middot. A real question or
# rule note can (a headline race's usual verb): the script stops and names
# it, and --title or --rule-note replaces the text.
BANNED = re.compile(r"\b(odds|bet|bets|betting|bettor|bettors|picks?|picked|picking|signals?|signalled|signalling|edges?|tips?|win|wins|winning|winners?|won|ai-powered|llm|euros?|arbitrage|profits?|probabilit(y|ies))\b", re.I)  # copy rules: the word list
MARKS = ("\u2014", "\u2013", "\u00b7")  # em dash, en dash, middot

# A matcher's rule note names a link's two markets A and B, A on the venue
# whose key sorts first (tape's matcher.newLink). The charts name venues, so
# a rule note that says B stops the script, saying which venue each letter
# stands for, and --rule-note gives the note in the venues' names.
LETTER_VENUE = re.compile(r"\bB\b")


def copy_rules(where: str, text: str) -> None:
    """Stops when text breaks the copy rules, naming where and what."""
    m = BANNED.search(text)
    if m:
        raise SystemExit(f"charts: {where} uses the word {m.group(0)!r}; replace it with --title EVENT_ID=TEXT "
                         f"(or --rule-note TEXT for the rules chart)")
    for mark in MARKS:
        if mark in text:
            raise SystemExit(f"charts: {where} uses U+{ord(mark):04X}; replace it with --title or --rule-note")


def venue_name(venue: str) -> str:
    return VENUE_NAMES.get(venue, venue)


# ---- the bundle ---------------------------------------------------------------


@dataclass
class Bundle:
    """The tables the charts read, from one unzipped bundle."""

    manifest: dict
    events: pd.DataFrame
    markets: pd.DataFrame
    fees: pd.DataFrame
    hourly: pd.DataFrame  # the 1h candles

    @property
    def stamp(self) -> str:
        """The date line every chart carries, in the image and the caption."""
        period = self.manifest["period"]
        return (f"skewtape {self.manifest['kind']} {self.manifest['date']}. "
                f"Data {period_day(period['from'])} to {period_day(period['to'])} UTC, recorded hourly closes, "
                f"not live prices.")


def fee_stamp(b: "Bundle", at: pd.Timestamp) -> str:
    """The fee-by-price chart's date line: it draws the fee table, not closes."""
    return (f"skewtape {b.manifest['kind']} {b.manifest['date']}. Fee table rows in force on {at.day} {at:%b %Y}, "
            f"not live fees.")


def period_day(ts: str) -> str:
    return pd.Timestamp(ts).strftime("%Y-%m-%d %H:%M")


def read_parquet(path: Path) -> pd.DataFrame:
    """A Parquet file as a DataFrame, read by pyarrow from its path.

    pandas.read_parquet hands pyarrow an open Python file, so the buffers it
    reads are Python objects, and pyarrow's IO threads can release the last
    of them after the read returns. When the script stops right after
    reading (a --title naming no event of the bundle), the interpreter exits
    while such a release waits for the GIL, and pyarrow's thread pool waits
    for it at exit: the process hangs until killed (seen once in CI;
    reproduced on Linux 2 times in 2,000 runs, 12 at a time). Read from the path, the
    buffers are pyarrow's own. A loaded machine could still stall in the
    interpreter's teardown now and then, so run() leaves without it.
    """
    return pq.read_table(str(path)).to_pandas()


def load(folder: Path) -> Bundle:
    """Reads an unzipped bundle, once its files match CHECKSUMS.sha256, or the
    part of a History snapshot the charts read (load_history)."""
    manifest = json.loads((folder / "manifest.json").read_text())
    if manifest.get("kind") == "history":
        return load_history(folder, manifest)
    verify_checksums(folder)
    candles = read_parquet(folder / "candles.parquet")
    return Bundle(
        manifest=manifest,
        events=read_parquet(folder / "matched_events.parquet"),
        markets=read_parquet(folder / "markets.parquet"),
        fees=read_parquet(folder / "fees.parquet"),
        hourly=candles[candles["res"] == "1h"][["venue", "market_id", "token_id", "ts", "close"]],
    )


# ---- a History snapshot, fetched in part -----------------------------------------

# The tables every History run reads, beside its manifest and the 1h candle
# files --plan names.
HISTORY_TABLES = ("matched_events.parquet", "markets.parquet", "fees.parquet")
HOURLY_COLUMNS = ["venue", "market_id", "token_id", "ts", "close"]
# What the charts read of a market: a History's markets table holds every
# market of every venue, rules text included.
MARKET_COLUMNS = ["venue", "market_id", "outcomes", "fee_category", "open_at", "close_at", "first_trade_at", "last_trade_at"]


def history_tables(folder: Path, manifest: dict) -> Bundle:
    """A History's matched events and fees, and the markets of the approved
    events' members alone, with the columns the charts read."""
    events = read_parquet(folder / "matched_events.parquet")
    ids = sorted({m["market_id"] for ev in events.itertuples(index=False)
                  if getattr(ev, "status", "approved") == "approved" for m in ev.members})
    markets = pq.read_table(str(folder / "markets.parquet"), columns=MARKET_COLUMNS,
                            filters=[("market_id", "in", ids)] if ids else None).to_pandas()
    if not ids:
        markets = markets.iloc[0:0]
    return Bundle(manifest=manifest, events=events, markets=markets, fees=read_parquet(folder / "fees.parquet"),
                  hourly=pd.DataFrame(columns=HOURLY_COLUMNS))


def checksum_lines(folder: Path) -> dict[str, str]:
    """CHECKSUMS.sha256 as path to digest; a path that leaves the folder stops
    the script, as skewtape.verify_checksums refuses it."""
    listed = {}
    for line in (folder / "CHECKSUMS.sha256").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        digest, _, rel = line.partition(" ")
        rel = rel.strip().lstrip("*")
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise SystemExit(f"charts: CHECKSUMS.sha256 names {rel}, a path outside the folder")
        listed[rel] = digest.lower()
    return listed


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_present(folder: Path, candles: bool) -> None:
    """The part of a History snapshot that is in the folder: the manifest and
    the tables the charts read are there, every file CHECKSUMS.sha256 lists
    that is in the folder matches it, and no Parquet file is there that it
    does not list. With candles, at least one 1h candle file is there too.
    The snapshot's other files may be absent: the charts do not read them."""
    listed = checksum_lines(folder)
    for rel in ("manifest.json", *HISTORY_TABLES):
        if rel not in listed:
            raise SystemExit(f"charts: CHECKSUMS.sha256 does not list {rel}: not a History snapshot's")
        if not (folder / rel).is_file():
            raise SystemExit(f"charts: {rel} is missing: fetch it before the candle files")
    present = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())
    for rel in present:
        if rel == "CHECKSUMS.sha256":
            continue
        if rel not in listed:
            if rel.endswith(".parquet"):
                raise SystemExit(f"charts: {rel} is not in CHECKSUMS.sha256: not this snapshot's")
            continue  # a file the charts never read
        if sha256_of(folder / rel) != listed[rel]:
            raise SystemExit(f"charts: {rel} does not match CHECKSUMS.sha256: fetch it again")
    if candles and not any(rel.startswith("candles/1h/") for rel in present):
        raise SystemExit("charts: no 1h candle file in the folder: fetch the files charts.py --plan names")


def load_history(folder: Path, manifest: dict) -> Bundle:
    """The part of a History snapshot the charts read, once each file of it
    matches CHECKSUMS.sha256 (verify_present): the members' markets and 1h
    closes, read with their market ids alone (history_tables), so neither
    the markets table nor a busy venue's month file is ever held whole."""
    verify_present(folder, candles=True)
    b = history_tables(folder, manifest)
    mem = members(b)
    frames = []
    for venue, ids in mem.groupby("venue")["market_id"]:
        wanted = sorted(set(ids))
        for path in sorted((folder / "candles" / "1h" / venue).glob("*.parquet")):
            t = pq.read_table(str(path), columns=[*HOURLY_COLUMNS, "res"], filters=[("market_id", "in", wanted)])
            frames.append(t.to_pandas())
    if frames:
        hourly = pd.concat(frames, ignore_index=True)
        b.hourly = hourly[hourly["res"] == "1h"][HOURLY_COLUMNS].reset_index(drop=True)
    return b


def months(start: pd.Timestamp, end: pd.Timestamp) -> list[str]:
    """Every month from start's to end's, as YYYY-MM."""
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def when(value, fallback: pd.Timestamp) -> pd.Timestamp:
    return fallback if value is None or pd.isna(value) else pd.Timestamp(value)


def plan(folder: Path, events: list[str]) -> int:
    """--plan: the 1h candle files the charts read from a History snapshot,
    for the events named, or else every approved event with members on two
    venues or more. Reads the manifest, CHECKSUMS.sha256 and the three tables
    (verify_present); prints one path a line, then "#" lines."""
    manifest = json.loads((folder / "manifest.json").read_text())
    if manifest.get("kind") != "history":
        raise SystemExit("charts: --plan reads a History snapshot; a sample holds its candles whole")
    verify_present(folder, candles=False)
    b = history_tables(folder, manifest)
    mem = members(b)
    for event in events:
        if not (mem["event_id"] == event).any():
            raise SystemExit(f"charts: {event} is not an approved event of this snapshot with an active member")
    approved = set(b.events.loc[b.events["status"] == "approved", "event_id"]) if "status" in b.events else set(b.events["event_id"])
    market_of = {(m.venue, m.market_id): m for m in b.markets.itertuples(index=False)}
    listed = sum(1 for ev in b.events.itertuples(index=False) if ev.event_id in approved for m in ev.members
                 if m["status"] == "active" and (m["venue"], m["market_id"]) in market_of)
    no_yes = listed - len(mem)
    if events:
        approved &= set(events)
        mem = mem[mem["event_id"].isin(events)]
    sizes = {f["path"]: int(f["bytes"]) for f in manifest.get("files", [])}
    held = {p.split("/")[2] for p in sizes if p.startswith("candles/1h/") and p.count("/") == 3}
    without = sorted(set(mem["venue"]) - held)
    mem = mem[mem["venue"].isin(held)]
    venues = mem.groupby("event_id")["venue"].nunique()
    shown = venues[venues >= 2].index
    mem = mem[mem["event_id"].isin(shown)]
    period_from = pd.Timestamp(manifest["period"]["from"])
    last = pd.Timestamp(manifest["period"]["to"]) - pd.Timedelta(1, unit="us")
    spans = []
    for m in mem.itertuples(index=False):
        mk = market_of[(m.venue, m.market_id)]
        start = max(when(mk.first_trade_at, when(mk.open_at, period_from)), period_from)
        end = min(when(mk.last_trade_at, when(mk.close_at, last)), last)
        spans.append((m.event_id, m.venue, start, end))
    need = set()
    for event, venue, start, end in spans:
        # Only the months the event's members on other venues span too: an
        # hour outside them has no second venue to compare with.
        others = [(s, e) for ev, v, s, e in spans if ev == event and v != venue]
        start, end = max(start, min(s for s, _ in others)), min(end, max(e for _, e in others))
        for month in months(start, end) if start <= end else []:
            path = f"candles/1h/{venue}/{month}.parquet"
            if path in sizes:
                need.add(path)
    alike = b.events.set_index("event_id").loc[list(shown), "resolution_equal"] if len(shown) else pd.Series(dtype=bool)
    for path in sorted(need):
        print(path)
    print(f"# events: {len(shown)} approved with members on two venues or more that hold 1h candles: {int(alike.sum())} "
          f"resolve alike (parity and backtest charts), {int((~alike.astype(bool)).sum())} do not (rules chart)")
    print(f"# left out: {len(approved) - len(shown)} approved events without two such venues "
          f"(no 1h candles in this snapshot: {', '.join(without) or 'none'}); "
          f"{no_yes} active members with no Yes outcome in their outcome map")
    print(f"# files: {len(need)}, {sum(sizes[p] for p in need):,} bytes")
    return 0


def outcome_names(outcomes) -> dict[str, str]:
    """Each outcome's name in an outcome map (its label, or its token id when
    the market gives two outcomes the same label), to its token id."""
    labels = [o["label"] for o in outcomes]
    repeated = len(set(labels)) != len(labels)
    return {(o["token_id"] if repeated else o["label"]): o["token_id"] for o in outcomes}


def event_side(event_members, side: str) -> str | None:
    """The event's outcome for side ("yes" or "no"), as its members' outcome
    maps name it, folded to lower case. A matched event names its outcomes
    after one member's labels: "yes", "Yes" or "YES", or "1" and "2" where
    that member's labels are ordinal; so the outcome named side, else the one
    a member's own outcome named side maps to. None when the maps name none,
    or more than one."""
    entries = [(str(e["key"]).casefold(), str(e["value"]).casefold()) for m in event_members for e in m["outcome_map"]]
    named = {v for _, v in entries if v == side} or {v for k, v in entries if k == side}
    return named.pop() if len(named) == 1 else None


def members(b: Bundle) -> pd.DataFrame:
    """Every active member of an approved event, with a market and a Yes
    token: its event, venue, market, Yes and No tokens and fee category. An
    event under review again (needs_rereview) or retired is not drawn. A
    member's Yes and No are the outcomes its map sends to the event's
    (event_side)."""
    market_of = {(m.venue, m.market_id): m for m in b.markets.itertuples(index=False)}
    rows = []
    for ev in b.events.itertuples(index=False):
        if getattr(ev, "status", "approved") != "approved":
            continue
        yes, no = event_side(ev.members, "yes"), event_side(ev.members, "no")
        for m in ev.members:
            market = market_of.get((m["venue"], m["market_id"]))
            if m["status"] != "active" or market is None:
                continue
            names = outcome_names(market.outcomes)
            token_of = {str(e["value"]).casefold(): names.get(e["key"]) for e in m["outcome_map"]}
            if yes is None or token_of.get(yes) is None:
                continue
            rows.append({"event_id": ev.event_id, "venue": m["venue"], "market_id": m["market_id"],
                         "yes_token": token_of[yes], "no_token": None if no is None else token_of.get(no),
                         "fee_category": market.fee_category})
    return pd.DataFrame(rows, columns=["event_id", "venue", "market_id", "yes_token", "no_token", "fee_category"])


def prices(b: Bundle, mem: pd.DataFrame) -> pd.DataFrame:
    """Each member's hourly Yes and No closes; Kalshi's No is one dollar less
    its Yes. An hour without a Yes, or without a No on a two-book venue, is
    left out: no price is carried forward."""
    keys = ["event_id", "venue", "market_id", "ts"]
    on = ["venue", "market_id", "token_id"]
    yes = mem.merge(b.hourly, left_on=["venue", "market_id", "yes_token"], right_on=on)
    no = mem.merge(b.hourly, left_on=["venue", "market_id", "no_token"], right_on=on)
    out = yes[keys + ["close"]].rename(columns={"close": "yes"}).merge(
        no[keys + ["close"]].rename(columns={"close": "no"}), on=keys, how="left")
    one_book = out["venue"].isin(ONE_BOOK_VENUES)
    out.loc[one_book, "no"] = 1 - out.loc[one_book, "yes"]
    out = out.dropna(subset=["no"])
    return out.merge(mem[["event_id", "venue", "market_id", "fee_category"]], on=["event_id", "venue", "market_id"])


def fee_withheld(b: Bundle, venue: str) -> bool:
    """Whether the bundle withholds venue's fee category: the data policy
    masks it (the manifest's mask_fields), so its markets' fees are unknown."""
    return any(v.get("venue") == venue and "fee_category" in (v.get("mask_fields") or [])
               for v in b.manifest.get("venues", []))


def is_joined(venue: str, category) -> bool:
    """Whether a fee_category joins several rows' names ("finance|mentions"),
    as a Polymarket market's can (the Fees page)."""
    return venue == "polymarket" and isinstance(category, str) and "|" in category


def charges(row: pd.Series):
    """What a fee row charges by: everything but its name, period and source."""
    params = [tuple(sorted((p["key"], int(p["value"])) for p in row.get(c, []))) for c in ("taker_params", "maker_rebate_params")]
    return row["formula"], row["rounding"], None if pd.isna(row["min_fee_micros"]) else int(row["min_fee_micros"]), *params


def row_in_force(b: Bundle, venue: str, category: str, ts: pd.Timestamp) -> pd.Series | None:
    rows = b.fees[(b.fees["venue"] == venue) & (b.fees["category"] == category) & (b.fees["effective_from"] <= ts)]
    rows = rows[rows["effective_to"].isna() | (rows["effective_to"] > ts)]
    return None if rows.empty else rows.sort_values("effective_from").iloc[-1]


def fee_row(b: Bundle, venue: str, category, ts: pd.Timestamp) -> pd.Series | None:
    """The fee row in force for a market of venue and category at ts, as the
    Fees page and tape's fees.Select choose it: the category's row, or else
    the venue's "*" row, which covers every category; for joined names, the
    terms their rows share while every one is in force and charges alike,
    never the "*" row's. None when the fee is unknown: a category the bundle
    withholds (never the "*" row's), or no row in force."""
    missing = category is None or pd.isna(category)
    if missing and fee_withheld(b, venue):
        return None
    if is_joined(venue, category):
        rows = [row_in_force(b, venue, name, ts) for name in category.split("|")]
        if any(r is None for r in rows) or len({charges(r) for r in rows}) != 1:
            return None
        return rows[0].copy()
    for cat in ([] if missing else [category]) + ["*"]:
        row = row_in_force(b, venue, cat, ts)
        if row is not None:
            return row
    return None


def fee_schedule(b: Bundle, venue: str, category, ts: pd.Timestamp) -> FeeSchedule | None:
    """The fee row in force (fee_row) as the SDK's FeeSchedule; None when the
    fee is unknown."""
    row = fee_row(b, venue, category, ts)
    if row is None:
        return None
    min_fee = None if pd.isna(row["min_fee_micros"]) else int(row["min_fee_micros"])
    return FeeSchedule(formula=row["formula"], rounding=row["rounding"],
                       taker_params={p["key"]: int(p["value"]) for p in row["taker_params"]}, min_fee_micros=min_fee)


def micros(price: float) -> int:
    return int(round(price * MICRO))


def fee_per_contract(fee: FeeSchedule | None, price: float) -> float:
    """The taker fee of one contract at price, in dollars, before the venue
    rounds an order's fee (notebook 01's figure); NaN when unknown."""
    if fee is None:
        return float("nan")
    return float(exact_taker_fee(fee, MICRO, micros(price))) / MICRO


def fee_known(b: Bundle, venue: str, category) -> bool:
    """Whether a market of venue and category has any fee row, its
    category's or the venue's "*" row (for joined names, a row of each), and
    the bundle does not withhold its category: the event selection's test;
    each hour still reads the row in force."""
    missing = category is None or pd.isna(category)
    if missing and fee_withheld(b, venue):
        return False
    if is_joined(venue, category):
        mine = b.fees.loc[b.fees["venue"] == venue, "category"]
        return all((mine == name).any() for name in category.split("|"))
    cats = ["*"] if missing else [category, "*"]
    return bool(((b.fees["venue"] == venue) & b.fees["category"].isin(cats)).any())


# ---- the measures ---------------------------------------------------------------


def link_hours(px: pd.DataFrame) -> pd.DataFrame:
    """Every two members of one event on different venues, at the hours both
    have a price: one row a link and hour, i before j by venue and market."""
    links = px.merge(px, on=["event_id", "ts"], suffixes=("_i", "_j"))
    return links[(links["venue_i"] != links["venue_j"])
                 & ((links["venue_i"] + links["market_id_i"]) < (links["venue_j"] + links["market_id_j"]))]


def choose_link(b: Bundle, links: pd.DataFrame, event: str | None, alike: bool | None, prefer_fees: bool,
                min_hours: int = 1) -> pd.Series:
    """The link a chart shows: event's (its link with the most hours), or the
    link with the most hours among the events that resolve alike (alike True)
    or not (False), preferring every fee known when prefer_fees; ties go to
    the lower event id. The two members need min_hours common hours at least."""
    hours = links.groupby(["event_id", "venue_i", "market_id_i", "venue_j", "market_id_j",
                           "fee_category_i", "fee_category_j"], dropna=False).size().rename("hours").reset_index()
    equal = b.events.set_index("event_id")["resolution_equal"]
    hours["resolution_equal"] = hours["event_id"].map(equal)
    hours = hours[hours["hours"] >= min_hours]
    common = "common hours" if min_hours <= 1 else f"{min_hours} common hours"
    if event is not None:
        hours = hours[hours["event_id"] == event]
        if hours.empty:
            raise SystemExit(f"charts: event {event} has no two members on different venues with {common}")
    elif alike is not None:
        hours = hours[hours["resolution_equal"] == alike]
        if hours.empty:
            raise SystemExit(f"charts: no event {'resolving alike' if alike else 'whose members differ'} has {common}")
    hours = hours.assign(fees=[fee_known(b, r.venue_i, r.fee_category_i) and fee_known(b, r.venue_j, r.fee_category_j)
                               for r in hours.itertuples(index=False)])
    if prefer_fees and hours["fees"].any():
        hours = hours[hours["fees"]]
    return hours.sort_values(["hours", "event_id"], ascending=[False, True]).iloc[0]


def survey(b: Bundle) -> int:
    """--survey: each approved event with members on two venues or more, the
    hours each member has a price, and the common hours of its two members
    on different venues with the most (the ones the charts choose from):
    events that resolve alike first, then the others, each by common hours."""
    mem = members(b)
    px = prices(b, mem)
    keys = ["event_id", "venue_i", "market_id_i", "venue_j", "market_id_j", "fee_category_i", "fee_category_j"]
    common = link_hours(px).groupby(keys, dropna=False)["ts"].agg(["size", "min", "max"]).reset_index()
    best = common.sort_values(["size", "venue_i", "venue_j"], ascending=[False, True, True]).drop_duplicates("event_id")
    best = best.set_index("event_id")
    own = px.groupby(["event_id", "venue"]).size()
    equal = b.events.set_index("event_id")["resolution_equal"]
    rows = []
    for event, venues in mem.groupby("event_id")["venue"]:
        if venues.nunique() < 2:
            continue
        priced = ", ".join(f"{v} {int(own.get((event, v), 0))}" for v in sorted(set(venues)))
        if event in best.index:
            c = best.loc[event]
            fees = fee_known(b, c["venue_i"], c["fee_category_i"]) and fee_known(b, c["venue_j"], c["fee_category_j"])
            text = (f"{int(c['size'])} common hours, {c['min']:%Y-%m-%d %H:00} to {c['max']:%Y-%m-%d %H:00} UTC, "
                    f"{c['venue_i']} and {c['venue_j']}, {'every fee known' if fees else 'a fee unknown'}")
            hours = int(c["size"])
        else:
            text, hours = "0 common hours", 0
        alike = bool(equal.get(event, False))
        rows.append((not alike, -hours, event, f"survey: {event} {'alike' if alike else 'differ'}: {text}; hours with a price: {priced}"))
    for row in sorted(rows):
        print(row[3])
    print(f"survey: {len(rows)} approved events with members on two venues or more")
    return 0


def series(links: pd.DataFrame, chosen: pd.Series) -> pd.DataFrame:
    return links[(links["event_id"] == chosen["event_id"]) & (links["market_id_i"] == chosen["market_id_i"])
                 & (links["market_id_j"] == chosen["market_id_j"])].sort_values("ts").reset_index(drop=True)


@dataclass
class Parity:
    event_id: str
    question: str
    venues: tuple[str, str]
    hours: pd.DataFrame  # ts, gap, gap_after_fees
    fee_unknown: list[str] = field(default_factory=list)


def parity(b: Bundle, links: pd.DataFrame, event: str | None, min_hours: int = 1) -> Parity:
    """The parity gap of one link, hour by hour: one dollar less the lower of
    yes(i) + no(j) and yes(j) + no(i); after fees, each side's taker fee of
    one contract is added to its sum first (notebook 01)."""
    chosen = choose_link(b, links, event, alike=None if event else True, prefer_fees=True, min_hours=min_hours)
    if not chosen["resolution_equal"]:
        raise SystemExit(f"charts: event {chosen['event_id']} does not resolve alike: its members do not pay alike, "
                         f"so their gap measures nothing about one price (draw it as the rules chart)")
    s = series(links, chosen)
    fee = {}
    for side in ("i", "j"):
        for leg in ("yes", "no"):
            fee[side, leg] = [fee_per_contract(fee_schedule(b, v, c, ts), p)
                              for v, c, ts, p in zip(s[f"venue_{side}"], s[f"fee_category_{side}"], s["ts"], s[f"{leg}_{side}"])]
    s_ij, s_ji = s["yes_i"] + s["no_j"], s["yes_j"] + s["no_i"]
    out = pd.DataFrame({"ts": s["ts"], "gap": 1 - np.minimum(s_ij, s_ji)})
    out["gap_after_fees"] = 1 - np.minimum(s_ij + np.array(fee["i", "yes"]) + np.array(fee["j", "no"]),
                                           s_ji + np.array(fee["j", "yes"]) + np.array(fee["i", "no"]))
    unknown = [venue_name(chosen[f"venue_{side}"]) for side in ("i", "j") if np.isnan(fee[side, "yes"]).any()]
    question = b.events.set_index("event_id").loc[chosen["event_id"], "question_canonical"]
    return Parity(chosen["event_id"], question, (chosen["venue_i"], chosen["venue_j"]), out, unknown)


@dataclass
class Rules:
    event_id: str
    question: str
    rule_note: str
    venues: tuple[str, str]
    hours: pd.DataFrame  # ts, yes_i, yes_j


def rules(b: Bundle, links: pd.DataFrame, event: str | None, min_hours: int = 1) -> Rules:
    """One event whose members do not resolve alike: each member's Yes, hour
    by hour, and the rule note."""
    chosen = choose_link(b, links, event, alike=None if event else False, prefer_fees=False, min_hours=min_hours)
    ev = b.events.set_index("event_id").loc[chosen["event_id"]]
    if ev["resolution_equal"]:
        raise SystemExit(f"charts: event {chosen['event_id']} resolves alike; the rules chart needs one that does not")
    s = series(links, chosen)
    note = "" if pd.isna(ev["rule_note"]) else str(ev["rule_note"])
    return Rules(chosen["event_id"], ev["question_canonical"], note,
                 (chosen["venue_i"], chosen["venue_j"]), s[["ts", "yes_i", "yes_j"]].copy())


@dataclass
class Backtest:
    event_id: str
    question: str
    venue: str
    fee_known: bool
    hours: pd.DataFrame  # ts, price, bought, value, result, fees, result_after_fees (dollars, cumulative)

    def figures(self) -> dict:
        last = self.hours.iloc[-1]
        fees = None if not self.fee_known else round(float(last["fees"]), 6)
        return {
            "contracts": int(len(self.hours)),
            "bought_usd": round(float(last["bought"]), 6),
            "value_usd": round(float(last["value"]), 6),
            "result_before_fees_usd": round(float(last["result"]), 6),
            "fees_usd": fees,
            "result_after_fees_usd": None if fees is None else round(float(last["result_after_fees"]), 6),
        }


def backtest(b: Bundle, px: pd.DataFrame, default_event: str | None, event: str | None, venue: str | None,
             min_hours: int = 1) -> Backtest:
    """A simple backtest: one Yes contract of one member bought at every
    hourly close where it has a price (on a venue with a book per outcome,
    the hours its No also closed, as the parity chart reads them), each
    paying the taker fee of a one-contract order as the venue rounds it
    (skewtape.quote_math.compute_taker_fee), and the position valued at each
    close. Cumulative, in dollars.

    Only a member whose taker fee is known at every hour it draws: a fee
    chart with an unknown fee cannot show what fees do, so none is drawn
    (an unknown fee is never counted as zero). The member is event's (and
    venue's) when named; else default_event's (the parity chart's, else the
    rules chart's) when one of its members qualifies, else any approved
    event's; among them, a member whose fee at its first hour is charged
    first, then by venue, then the most hours. It needs min_hours hours."""
    rows = px if event is None else px[px["event_id"] == event]
    if venue is not None:
        rows = rows[rows["venue"] == venue]
    where = f"{event}{f' on {venue}' if venue else ''}" if event else "any approved event"
    if rows.empty:
        raise SystemExit(f"charts: the backtest finds no member with hourly prices for {where}")
    members = []
    for (ev, v, m), s in rows.groupby(["event_id", "venue", "market_id"]):
        s = s.sort_values("ts").reset_index(drop=True)
        if len(s) < min_hours:
            continue
        first = fee_schedule(b, v, s["fee_category"].iloc[0], s["ts"].iloc[0])
        charging = first is not None and compute_taker_fee(first, MICRO, MICRO // 2) > 0
        members.append(((ev != (event or default_event), not charging, v, -len(s), m), ev, v, s))
    for _, ev, v, s in sorted(members, key=lambda c: c[0]):
        fees_micros = []
        for ts, price, cat in zip(s["ts"], s["yes"], s["fee_category"]):
            fee = fee_schedule(b, v, cat, ts)
            if fee is None:
                break
            fees_micros.append(compute_taker_fee(fee, MICRO, micros(price)))
        else:
            out = pd.DataFrame({"ts": s["ts"], "price": s["yes"]})
            out["bought"] = out["price"].cumsum()
            out["value"] = np.arange(1, len(out) + 1) * out["price"]
            out["result"] = out["value"] - out["bought"]
            out["fees"] = np.cumsum(fees_micros) / MICRO
            out["result_after_fees"] = out["result"] - out["fees"]
            question = b.events.set_index("event_id").loc[ev, "question_canonical"]
            return Backtest(ev, question, v, True, out)
    hours = "" if min_hours <= 1 else f" with {min_hours} hours"
    raise SystemExit(f"charts: no member of {where}{hours} has its taker fee known at every hour; "
                     f"the fee chart draws known fees only")


# Without --news-from and --news-to, the same-news chart spans the hour where
# its event's two venues' Yes closes lie furthest apart and this many hours
# either side; without --news-event, that hour across every approved event.
NEWS_PAD_HOURS = 4
# The longest window it draws.
NEWS_MAX_HOURS = 72
# After that widest hour, a venue "comes within" the other once its Yes
# closes this near the other's close in the widest hour.
NEWS_NEAR = 0.05


def yes_closes(b: Bundle, mem: pd.DataFrame) -> pd.DataFrame:
    """Each member's own hourly Yes closes (event_id, venue, market_id, ts,
    yes): every hour its Yes traded, whether or not another member's did."""
    y = mem.merge(b.hourly, left_on=["venue", "market_id", "yes_token"], right_on=["venue", "market_id", "token_id"])
    return (y[["event_id", "venue", "market_id", "ts", "close"]].rename(columns={"close": "yes"})
            .sort_values(["event_id", "venue", "market_id", "ts"]).reset_index(drop=True))


def widest_hours(closes: pd.DataFrame) -> pd.DataFrame:
    """The hours two members of one event on different venues both closed,
    furthest apart first (ties: the earlier hour, then by event, venue and
    market)."""
    both = closes.merge(closes, on=["event_id", "ts"], suffixes=("_i", "_j"))
    both = both[both["venue_i"] < both["venue_j"]]
    both = both.assign(apart=(both["yes_i"] - both["yes_j"]).abs())
    keys = ["apart", "ts", "event_id", "venue_i", "venue_j", "market_id_i", "market_id_j"]
    return both.sort_values(keys, ascending=[False] + [True] * 6).reset_index(drop=True)


@dataclass
class News:
    event_id: str
    question: str
    venues: tuple[str, str]
    start: pd.Timestamp
    end: pd.Timestamp
    hours: pd.DataFrame  # ts, yes_<venue> for each venue: its own close, NaN where it has none
    widest: dict  # the hour both closed furthest apart: ts, and each venue's Yes
    behind: str | None  # the venue that came within NEWS_NEAR of the other after it
    reached: dict | None  # the first hour it did: ts, yes
    market_close: dict  # venue: its market's close time, where the window holds it
    resolution_equal: bool

    def one_day(self) -> bool:
        return self.start.date() == self.end.date()

    def clock(self, ts: pd.Timestamp) -> str:
        """An hour as the chart words it: 14:00, or 23 Nov 14:00 over days."""
        return f"{ts:%H:%M}" if self.one_day() else f"{ts.day} {ts:%b %H:%M}"

    def window(self) -> str:
        if self.one_day():
            return f"{self.start.day} {self.start:%b %Y}, {self.start:%H:%M} to {self.end:%H:%M} UTC"
        return f"{self.start.day} {self.start:%b %Y %H:%M} to {self.end.day} {self.end:%b %Y %H:%M} UTC"


def same_news(b: Bundle, mem: pd.DataFrame, event: str | None, start: pd.Timestamp | None,
              end: pd.Timestamp | None) -> News:
    """Same news, two venues: one event's members on two venues, each with
    its own Yes close hour by hour over a window of hours (its last trade in
    the hour; no price is carried forward), and a market's close where the
    window holds it. The event and the window are named, or else the hour
    where two venues' Yes closes of one event lie furthest apart
    (widest_hours) and NEWS_PAD_HOURS either side, within the hours its
    members closed. Of an event on more than
    two venues, the two with the most closes in the window; of a venue's
    members, the one with the most."""
    closes = yes_closes(b, mem)
    if event is not None:
        closes = closes[closes["event_id"] == event]
        if closes.empty:
            raise SystemExit(f"charts: event {event} has no member with hourly Yes closes")
    if start is None:
        wide = widest_hours(closes)
        if wide.empty:
            raise SystemExit(f"charts: event {event} has no hour where two venues' Yes both closed" if event
                             else "charts: no approved event has an hour where two venues' Yes both closed")
        event, at = wide["event_id"].iloc[0], wide["ts"].iloc[0]
        pad, own = pd.Timedelta(NEWS_PAD_HOURS, unit="h"), closes.loc[closes["event_id"] == event, "ts"]
        start, end = max(at - pad, own.min()), min(at + pad, own.max())
    window = closes[(closes["event_id"] == event) & (closes["ts"] >= start) & (closes["ts"] <= end)]
    span_words = f"from {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC"
    count = window.groupby(["venue", "market_id"]).size().rename("n").reset_index()
    count = count.sort_values(["n", "market_id"], ascending=[False, True]).drop_duplicates("venue")
    count = count.sort_values(["n", "venue"], ascending=[False, True]).head(2).sort_values("venue")
    if len(count) < 2:
        raise SystemExit(f"charts: event {event} has no two venues with a Yes close {span_words}")
    venues = tuple(count["venue"])
    hours = None
    for v, m in zip(count["venue"], count["market_id"]):
        own = window[(window["venue"] == v) & (window["market_id"] == m)][["ts", "yes"]].rename(columns={"yes": f"yes_{v}"})
        hours = own if hours is None else hours.merge(own, on="ts", how="outer")
    hours = hours.sort_values("ts").reset_index(drop=True)
    a, c = (f"yes_{v}" for v in venues)
    both = hours.dropna(subset=[a, c])
    if both.empty:
        raise SystemExit(f"charts: event {event} has no hour {span_words} where {venue_name(venues[0])}'s and "
                         f"{venue_name(venues[1])}'s Yes both closed")
    w = both.loc[(both[a] - both[c]).abs().idxmax()]
    widest = {"ts": w["ts"], venues[0]: float(w[a]), venues[1]: float(w[c])}
    behind = reached = None
    if abs(widest[venues[0]] - widest[venues[1]]) > NEWS_NEAR:
        later = hours[hours["ts"] > w["ts"]]
        for v, other in ((venues[0], venues[1]), (venues[1], venues[0])):
            near = later[(later[f"yes_{v}"] - widest[other]).abs() <= NEWS_NEAR + 1e-9]
            if not near.empty and (reached is None or near["ts"].iloc[0] < reached["ts"]):
                behind, reached = v, {"ts": near["ts"].iloc[0], "yes": float(near[f"yes_{v}"].iloc[0])}
    market_close = {}
    for v, m in zip(count["venue"], count["market_id"]):
        row = b.markets[(b.markets["venue"] == v) & (b.markets["market_id"] == m)]
        at = None if row.empty else row["close_at"].iloc[0]
        if at is not None and not pd.isna(at) and start <= pd.Timestamp(at) < end + pd.Timedelta(1, unit="h"):
            market_close[v] = pd.Timestamp(at)
    ev = b.events.set_index("event_id").loc[event]
    return News(event, ev["question_canonical"], venues, start, end, hours, widest, behind, reached, market_close,
                bool(ev["resolution_equal"]))


def utc_time(value: str, flag: str) -> pd.Timestamp:
    """A time given on the command line, in UTC (a time with no zone is UTC)."""
    try:
        ts = pd.Timestamp(value)
    except ValueError:
        raise SystemExit(f"charts: {flag} wants a UTC time such as 2026-11-23T10:00Z, got {value!r}") from None
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def cents_words(price: float) -> str:
    """A price in cents with the decimals it needs: 99, 22.5, 99.9."""
    return f"{100 * price:.1f}".rstrip("0").rstrip(".")


def news_words(n: News) -> str:
    """What the same-news chart shows, in a sentence: each venue's Yes in the
    widest hour, then when the venue behind came within NEWS_NEAR of it."""
    w = n.widest
    lead, lag = n.venues if n.behind != n.venues[0] else n.venues[::-1]
    text = (f"In the {n.clock(w['ts'])} UTC hour {venue_name(lead)}'s Yes closed at {cents_words(w[lead])} cents and "
            f"{venue_name(lag)}'s at {cents_words(w[lag])}")
    near = f"{100 * NEWS_NEAR:.0f} cents"
    if n.reached is not None:
        text += (f"; {venue_name(lag)}'s first came within {near} of that in the {n.clock(n.reached['ts'])} hour, "
                 f"at {cents_words(n.reached['yes'])}")
    elif abs(w[lead] - w[lag]) > NEWS_NEAR:
        text += f"; neither came within {near} of the other's by {n.clock(n.end)}"
    return text + "."


# The fee chart's prices: every cent from 1 to 99.
FEE_PRICES = tuple(round(c / 100, 2) for c in range(1, 100))
# Kalshi names a series' fee by its type and multiplier ("quadratic:1",
# "quadratic_with_maker_fees:0.5"); its taker fee follows the multiplier
# alone, so the fee chart names Kalshi's rows by multiplier.
KALSHI_MULTIPLIERS = {"1": "Kalshi full rate", "0.5": "Kalshi half rate"}
# A fee category's name in plain words where the fee table's is a row name,
# as tape's internal/fees/fees.yaml describes the row ("Sports fees v2 on
# polymarket.com/fees"; "NFL and NCAAF (CFB) at 0.03"); any other name with
# its underscores as spaces.
CATEGORY_WORDS = {"sports_v2": "sports (fees v2)", "nfl_ncaaf": "NFL and NCAAF"}


# A Polymarket row named by the terms it charges, not by a category of the
# venue's: "terms:RATE:REBATE" in micros (the Fees page).
TERMS_CATEGORY = re.compile(r"terms:(\d+):(\d+)")


def category_words(category: str) -> str:
    """A fee category in plain words: the venue's own name, or for a row
    named by its terms what it charges ("markets at 1% with a 20% rebate")."""
    terms = TERMS_CATEGORY.fullmatch(category)
    if terms:
        rate, share = int(terms.group(1)), int(terms.group(2))
        if rate == 0 and share == 0:
            return "markets that state no fee"
        return f"markets at {rate / 1e4:g}% with a {share / 1e4:g}% rebate"
    return CATEGORY_WORDS.get(category, category.replace("_", " "))


def fee_names(rows: list[tuple[str, str]]) -> str:
    """Fee rows (venue, category) as the fee chart names them: Kalshi's by
    multiplier, a venue's "*" row by the venue alone, the others by venue
    with their categories in plain words (category_words)."""
    words = []
    for venue in sorted({v for v, _ in rows}):
        cats = sorted({c for v, c in rows if v == venue})
        if venue == "kalshi":
            mult = sorted({c.rsplit(":", 1)[-1] for c in cats},
                          key=lambda m: (0, -float(m)) if re.fullmatch(r"\d+(\.\d+)?", m) else (1, m))
            words += [KALSHI_MULTIPLIERS.get(m, f"Kalshi fee multiplier {m}") for m in mult]
        elif cats == ["*"]:
            words.append(venue_name(venue))
        else:
            words.append(f"{venue_name(venue)} {', '.join('every other category' if c == '*' else category_words(c) for c in cats)}")
    return ", ".join(words)


@dataclass
class FeeCurves:
    at: pd.Timestamp  # the rows in force then
    curves: list[dict]  # rate, rows, names, fees (dollars a contract at each of FEE_PRICES), highest first
    free: list[tuple[str, str]]  # rows in force that charge nothing
    no_row: list[str]  # the bundle's venues with no row in force

    def day(self) -> str:
        return f"{self.at.day} {self.at:%b %Y}"

    def venues(self) -> list[str]:
        return sorted({v for c in self.curves for v, _ in c["rows"]})


def fee_curves(b: Bundle, at: pd.Timestamp) -> FeeCurves:
    """What a taker fee takes, by price: for every row of the bundle's fee
    table in force at `at` (row_in_force), the taker fee of one contract at
    each price from 1 to 99 cents, as the SDK computes it before the venue
    rounds an order's fee (fee_per_contract). Rows whose fees are equal at
    every price share a curve; a row that charges nothing is listed, not
    drawn. A venue with no row in force has no known fee: it is not drawn,
    and never counted as zero. No market's price is read."""
    groups: dict[tuple, dict] = {}
    free, held = [], set()
    for venue, category in sorted(set(zip(b.fees["venue"], b.fees["category"]))):
        row = row_in_force(b, venue, category, at)
        if row is None:
            continue
        held.add(venue)
        fee = fee_schedule(b, venue, category, at)
        fees = tuple(round(fee_per_contract(fee, p), 12) for p in FEE_PRICES)
        if not any(fees):
            free.append((venue, category))
            continue
        rate = dict(fee.taker_params).get("rate_micros")
        g = groups.setdefault(fees, {"formula": fee.formula, "rate": f"{rate / 1e4:g}%" if fee.formula in RATED and rate
                                     else fee.formula, "rows": [], "fees": list(fees)})
        g["rows"].append((venue, category))
    if not groups:
        raise SystemExit(f"charts: no fee row in force on {at.day} {at:%b %Y} charges a taker fee; "
                         f"the fee-by-price chart draws known fees only")
    curves = sorted(groups.values(), key=lambda g: (-max(g["fees"]), g["rate"]))
    for g in curves:
        g["names"] = fee_names(g["rows"])
    listed = [v["venue"] for v in b.manifest.get("venues", []) if v.get("effect") != "block"]
    no_row = sorted(venue_name(v) for v in set(listed) - held)
    return FeeCurves(at, curves, free, no_row)


# The formulas a fee curve is named by its rate ("7%"); min_price's curve is
# the rate of the cheaper side's price, so its label and column say so.
RATED = ("quadratic", "min_price")
CHEAPER_SIDE = " of the cheaper side"


def curve_label(c: dict) -> str:
    """A curve's label on the fee chart: its rate, and for min_price what the
    rate is taken of."""
    return c["rate"] + (CHEAPER_SIDE if c["formula"] == "min_price" else "")


def fee_column(rate: str, taken: set[str]) -> str:
    """A curve's column in the fee chart's CSV: fee_7pct, fee_3.5pct,
    fee_2pct_min_price."""
    name = "fee_" + rate.replace("%", "pct")
    while name in taken:
        name += "_2"
    taken.add(name)
    return name


# ---- the drawing ----------------------------------------------------------------


def style() -> None:
    """The brand's carbon theme for every chart."""
    installed = {f.name for f in font_manager.fontManager.ttflist}
    plt.rcParams.update({
        "font.family": [next(f for f in FONTS if f in installed)],
        "font.size": 10,
        "figure.facecolor": CARBON_950, "savefig.facecolor": CARBON_950, "axes.facecolor": CARBON_950,
        "axes.edgecolor": CARBON_700, "axes.labelcolor": FOG_400, "axes.linewidth": 1,
        "axes.spines.top": False, "axes.spines.right": False,
        "xtick.color": FOG_400, "ytick.color": FOG_400, "text.color": PAPER_50,
        "grid.color": CARBON_700, "grid.linewidth": 0.6,
        "legend.frameon": False, "legend.labelcolor": PAPER_50,
        "lines.linewidth": 1.8,
        "svg.fonttype": "none", "svg.hashsalt": "skewtape-charts",
        # A dollar sign is a dollar sign, not mathematics.
        "text.parse_math": False,
    })


def frame(title: str, subtitle: str, stamp: str, venues=()) -> tuple[plt.Figure, plt.Axes]:
    """A 1200 x 675 figure with the title, a subtitle and the date line in the
    image, and Kalshi's credit when the chart shows Kalshi data."""
    fig = plt.figure(figsize=(WIDTH_IN, HEIGHT_IN), dpi=DPI)
    ax = fig.add_axes((0.08, 0.2, 0.86, 0.52))
    fig.text(0.03, 0.94, title, fontsize=13, fontweight="bold", color=PAPER_50, va="top")
    fig.text(0.03, 0.865, subtitle, fontsize=9.5, color=FOG_400, va="top")
    fig.text(0.03, 0.035, stamp, fontsize=8, color=FOG_400, va="bottom")
    if "kalshi" in venues:
        fig.text(0.97, 0.035, KALSHI_CREDIT, fontsize=8, color=FOG_400, va="bottom", ha="right")
    ax.grid(True, axis="y")
    ax.tick_params(length=0)
    return fig, ax


def far_apart(ts: pd.Series) -> np.ndarray:
    """For each hour, whether the hour before it in ts is more than GAP_HOURS
    earlier (False for the first)."""
    ts = pd.to_datetime(pd.Series(ts)).reset_index(drop=True)
    return (ts.diff().dt.total_seconds() > GAP_HOURS * 3600).to_numpy()


def has_gap(ts: pd.Series) -> bool:
    return bool(far_apart(ts).any())


def broken(ts: pd.Series, *columns) -> tuple[list, list[np.ndarray]]:
    """The hours and each column, with a NaN between two hours more than
    GAP_HOURS apart, where a line drawn through them breaks."""
    ts = pd.to_datetime(pd.Series(ts)).reset_index(drop=True)
    far = far_apart(ts)
    xs, ys = [], [[] for _ in columns]
    values = [np.asarray(c, dtype=float) for c in columns]
    for i in range(len(ts)):
        if far[i]:
            xs.append(ts[i - 1] + (ts[i] - ts[i - 1]) / 2)
            for y in ys:
                y.append(np.nan)
        xs.append(ts[i])
        for y, v in zip(ys, values):
            y.append(v[i])
    return xs, [np.asarray(y) for y in ys]


def lone(ts: pd.Series) -> np.ndarray:
    """The hours with no other within GAP_HOURS: drawn as dots, as a line
    through one hour shows nothing."""
    far = far_apart(ts)
    starts = far.copy()
    if len(far):
        starts[0] = True
    ends = np.append(far[1:], True) if len(far) else far
    return starts & ends


def series_line(ax: plt.Axes, ts: pd.Series, values, color: str, label: str) -> None:
    """One series: a line broken where hours are more than GAP_HOURS apart,
    and a dot for each lone hour."""
    xs, (ys,) = broken(ts, values)
    ax.plot(xs, ys, color=color, label=label)
    alone = lone(ts)
    if alone.any():
        ts = pd.to_datetime(pd.Series(ts)).reset_index(drop=True)
        ax.plot(ts[alone], np.asarray(values, dtype=float)[alone], linestyle="none", marker="o", markersize=3.5, color=color)


def gap_note(fig: plt.Figure, ts: pd.Series) -> None:
    """GAP_WORDS above the date line, when the chart has a gap."""
    if has_gap(ts):
        fig.text(0.03, 0.075, GAP_WORDS, fontsize=8, color=FOG_400, va="center")


def shorten(text: str, width: int = 78) -> str:
    return textwrap.shorten(text, width=width, placeholder=" ...")


def hour_axis(ax: plt.Axes, ts: pd.Series) -> None:
    """Hours along the bottom, from the first hour drawn to the last, with a
    margin so a dot at either end is drawn whole."""
    pad = pd.Timedelta(int(max((ts.max() - ts.min()).total_seconds() * 0.01, 1800)), unit="s")
    ax.set_xlim(ts.min() - pad, ts.max() + pad)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b %H:%M"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=6))


def legend(ax: plt.Axes, columns: int) -> None:
    """The legend above the plot, under the subtitle, clear of the lines."""
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.01), ncols=columns, borderaxespad=0, handlelength=1.6)


def note(fig: plt.Figure, text: str, color: str = PAPER_50) -> None:
    """The line under the plot: what the reader needs to read it right, in
    two lines at most, wrapped narrower until it ends inside the image's
    right margin as drawn (a count of characters alone let a line of 150 run
    out of the image)."""
    renderer = fig.canvas.get_renderer()
    for width in range(150, 39, -5):
        t = fig.text(0.03, 0.12, textwrap.fill(text, width=width, max_lines=2, placeholder=" ..."), fontsize=8.5,
                     color=color, va="center")
        if t.get_window_extent(renderer).x1 <= 0.97 * fig.bbox.x1:
            return
        t.remove()
    fig.text(0.03, 0.12, textwrap.fill(text, width=40, max_lines=2, placeholder=" ..."), fontsize=8.5, color=color, va="center")


def dollars(x: float) -> str:
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def draw_parity_spread(p: Parity, stamp: str) -> plt.Figure:
    """Chart 1: the parity gap, in cents per Yes and No combination, before
    and after the two venues' taker fees."""
    a, b = (venue_name(v) for v in p.venues)
    fig, ax = frame(shorten(p.question), f"Parity gap between {a} and {b}, hour by hour: one dollar less the "
                                         f"cheaper Yes and No combination across the two venues", stamp, p.venues)
    ax.axhline(0, color=FOG_400, linewidth=0.8)
    series_line(ax, p.hours["ts"], 100 * p.hours["gap"], PAPER_50, "Before fees")
    if not p.fee_unknown:
        series_line(ax, p.hours["ts"], 100 * p.hours["gap_after_fees"], VOLT_400, "After taker fees")
    else:
        note(fig, f"{' and '.join(p.fee_unknown)}: taker fee unknown in this bundle, so no after-fee line is drawn "
                  f"(an unknown fee is never counted as zero).", FOG_400)
    ax.set_ylabel("Cents per Yes and No combination")
    hour_axis(ax, p.hours["ts"])
    legend(ax, 2)
    gap_note(fig, p.hours["ts"])
    return fig


def draw_same_question_rules(r: Rules, stamp: str) -> plt.Figure:
    """Chart 2: each venue's Yes, in cents, for a question whose rules differ,
    with the rule note."""
    a, b = (venue_name(v) for v in r.venues)
    fig, ax = frame(shorten(r.question), f"Same question, different rules: the Yes on {a} and on {b}, "
                                         f"hour by hour", stamp, r.venues)
    series_line(ax, r.hours["ts"], 100 * r.hours["yes_i"], VOLT_400, f"{a} Yes")
    series_line(ax, r.hours["ts"], 100 * r.hours["yes_j"], PAPER_50, f"{b} Yes")
    ax.set_ylabel("Cents per contract")
    hour_axis(ax, r.hours["ts"])
    legend(ax, 2)
    note(fig, f"How the rules differ: {r.rule_note or 'no rule note'}")
    gap_note(fig, r.hours["ts"])
    return fig


def draw_fee_impact(t: Backtest, stamp: str) -> plt.Figure:
    """Chart 3: the backtest's result in dollars before and after the venue's
    taker fee, the fees between them."""
    v = venue_name(t.venue)
    f = t.figures()
    fig, ax = frame(shorten(t.question), f"Fee impact on a simple backtest: one Yes contract bought on {v} at "
                                         f"each of {f['contracts']} hourly closes, valued at the close", stamp, (t.venue,))
    ax.axhline(0, color=FOG_400, linewidth=0.8)
    xs, (before, after) = broken(t.hours["ts"], t.hours["result"], t.hours["result_after_fees"])
    series_line(ax, t.hours["ts"], t.hours["result"], PAPER_50, "Result before fees")
    ax.fill_between(xs, after, before, color=CARBON_800, linewidth=0, label=f"{v} taker fees")
    series_line(ax, t.hours["ts"], t.hours["result_after_fees"], VOLT_400, "Result after fees")
    share = 100 * f["fees_usd"] / f["bought_usd"] if f["bought_usd"] else 0.0
    note(fig, f"Taker fees {dollars(f['fees_usd'])} on {dollars(f['bought_usd'])} bought ({share:.1f}%): the result "
              f"goes from {dollars(f['result_before_fees_usd'])} to {dollars(f['result_after_fees_usd'])} at the "
              f"last close. An illustration of fees, not a strategy.")
    ax.set_ylabel("Dollars")
    hour_axis(ax, t.hours["ts"])
    legend(ax, 3)
    gap_note(fig, t.hours["ts"])
    return fig


def draw_same_news(n: News, stamp: str) -> plt.Figure:
    """Chart 4: each venue's own Yes, in cents, hour by hour over the window,
    each recorded close a dot, and a market's close where the window holds
    it."""
    day = f"{n.start.day} {n.start:%b %Y} (UTC)" if n.one_day() else "UTC"
    fig, ax = frame(shorten(n.question), f"Same news, two venues: each venue's Yes, hour by hour, {day}", stamp, n.venues)
    owns = []
    for venue, colour in zip(n.venues, (VOLT_400, PAPER_50)):
        own = n.hours[["ts", f"yes_{venue}"]].dropna()
        owns.append(own["ts"])
        series_line(ax, own["ts"], 100 * own[f"yes_{venue}"], colour, f"{venue_name(venue)} Yes")
        ax.plot(own["ts"], 100 * own[f"yes_{venue}"], linestyle="none", marker="o", markersize=3.5, color=colour)
    for venue, at in n.market_close.items():
        ax.axvline(at, color=FOG_400, linewidth=0.8, linestyle=(0, (3, 3)))
        ax.text(at, 6, f"  {venue_name(venue)} closes the market, {n.clock(at)} UTC", color=FOG_400, fontsize=8.5,
                va="center", ha="left")
    ax.set_ylabel("Cents per contract")
    ax.set_ylim(0, 105)
    hour_axis(ax, pd.Series([n.start, n.end]))
    if n.one_day():
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    legend(ax, 2)
    note(fig, f"{news_words(n)} Each point is a venue's last trade in the hour.")
    for ts in owns:
        if has_gap(ts):
            gap_note(fig, ts)
            break
    return fig


def draw_fee_by_price(f: FeeCurves, stamp: str) -> plt.Figure:
    """Chart 5: the taker fee of one contract, in cents, at each price, one
    curve for the rows that charge alike, each labelled over its highest
    point (below it, or between it and the next, where the curves crowd)."""
    fig, ax = frame("What a taker fee takes, by price", f"The taker fee of one contract, in cents, at each price from 1 to "
                                                       f"99 cents: the fee rows in force on {f.day()}", stamp, f.venues())
    styles = [(PAPER_50, "-"), (PAPER_50, (0, (4, 2))), (FOG_400, "-"), (FOG_400, (0, (4, 2)))]
    xs = [100 * p for p in FEE_PRICES]
    peaks = [100 * max(c["fees"]) for c in f.curves]
    top = 1.17 * peaks[0]
    room = 0.1 * top
    for i, c in enumerate(f.curves):
        colour, dash = (VOLT_400, "-") if i == 0 else styles[(i - 1) % len(styles)]
        ys = [100 * v for v in c["fees"]]
        ax.plot(xs, ys, color=colour, linestyle=dash, linewidth=1.8 if i == 0 else 1.3)
        lower = peaks[i + 1] if i + 1 < len(peaks) else 0.0
        if i == 0 or peaks[i - 1] - peaks[i] >= room:
            y, va = peaks[i] + 0.15 * room, "bottom"
        elif peaks[i] - lower >= room:
            y, va = peaks[i] - 0.15 * room, "top"
        else:
            y, va = (peaks[i] + lower) / 2, "center"
        ax.text(xs[int(np.argmax(ys))], y, f"{curve_label(c)}: {shorten(c['names'], 70)}", color=colour, fontsize=7.5,
                ha="center", va=va)
    ax.set_xlim(0, 100)
    ax.set_ylim(0, top)
    ax.xaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: f"{v:.0f}\u00a2"))
    ax.set_ylabel("Cents per contract")
    note(fig, fee_note(f))
    return fig


def fee_note(f: FeeCurves) -> str:
    """The line under the fee chart: the highest curve at 50 and 95 cents,
    what charges nothing, and what is not drawn."""
    c = f.curves[0]
    mid, high = (100 * c["fees"][FEE_PRICES.index(p)] for p in (0.5, 0.95))
    text = (f"A quadratic fee is rate x price x (1 - price): at {c['rate']} it takes" if c["formula"] == "quadratic"
            else f"A min_price fee is rate x the cheaper of price and 1 - price: at {c['rate']} it takes"
            if c["formula"] == "min_price" else f"The {c['rate']} curve takes")
    text += f" {mid:.2f} cents at 50 cents and {high:.2f} at 95."
    if f.free:
        text += f" No fee: {fee_names(f.free)}."
    if f.no_row:
        text += " Venues with no row in this snapshot's fee table are not drawn."
    return text


# ---- the captions and the files -------------------------------------------------


def span(hours: pd.DataFrame) -> str:
    return f"{hours['ts'].min():%Y-%m-%d %H:%M} to {hours['ts'].max():%Y-%m-%d %H:%M} UTC"


def sources(*functions) -> str:
    """The code a reader needs beside a chart: the measure that makes its
    figures, the fee lookup it uses, and the drawing."""
    return "\n\n".join(inspect.getsource(f) for f in functions)


def first_hour(hours: pd.DataFrame) -> dict:
    """The first hour drawn, for a reader who checks one hour by hand."""
    first = hours.iloc[0]
    after = float(first["gap_after_fees"])
    return {"ts": f"{first['ts']:%Y-%m-%dT%H:%MZ}", "gap": round(float(first["gap"]), 6),
            "gap_after_fees": None if math.isnan(after) else round(after, 6)}


def write_table(table: pd.DataFrame, out: Path, name: str) -> str:
    """The rows a chart draws (its hours, or the fee chart's prices), as
    OUT_DIR/<name>.csv: times in UTC, values to six decimals, an unknown
    value empty."""
    t = table.copy()
    if "ts" in t:
        t["ts"] = pd.to_datetime(t["ts"], utc=True).dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    t.to_csv(out / f"{name}.csv", index=False, float_format="%.6f", na_rep="")
    return f"{name}.csv"


def save(fig: plt.Figure, out: Path, name: str) -> list[str]:
    fig.savefig(out / f"{name}.svg", metadata={"Date": None, "Creator": None})
    svg = out / f"{name}.svg"
    svg.write_text(re.sub(r"font-family: [^;\"]+", f"font-family: {SVG_FONTS}", svg.read_text()))
    fig.savefig(out / f"{name}.png", dpi=DPI, metadata={"Software": None})
    plt.close(fig)
    return [f"{name}.svg", f"{name}.png"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Draw skewtape's static, dated charts from an unzipped bundle.")
    ap.add_argument("bundle", type=Path, nargs="?",
                    help="an unzipped skewtape bundle (the free sample or a download), or the part of a History snapshot --plan names")
    ap.add_argument("out", type=Path, nargs="?", help="where the charts and charts.json go")
    ap.add_argument("--plan", type=Path, metavar="HISTORY_DIR",
                    help="print the 1h candle files of a History snapshot the charts read, and draw nothing")
    ap.add_argument("--event", help="the parity chart's matched event (default: the most hours, every fee known)")
    ap.add_argument("--rules-event", help="the rules chart's matched event, whose members do not resolve alike")
    ap.add_argument("--backtest-event", help="the backtest's matched event (default: the parity chart's, else the rules chart's)")
    ap.add_argument("--backtest-venue", help="the backtest's venue (default: the first whose fee is charged)")
    ap.add_argument("--title", action="append", default=[], metavar="EVENT_ID=TEXT",
                    help="the title to show for a matched event instead of its question (repeatable)")
    ap.add_argument("--rule-note", help="the rules chart's note instead of the event's rule note")
    ap.add_argument("--skip-missing", action="store_true",
                    help="leave a chart out, said on stdout, when no event can fill it (the parity or the rules chart, "
                         "or the fee chart when no member's fee is known at every hour)")
    ap.add_argument("--min-hours", type=int, default=1, metavar="N",
                    help="the common hours an event needs for the parity or rules chart, and the hours a member needs "
                         "for the backtest (default 1)")
    ap.add_argument("--survey", type=Path, metavar="BUNDLE_DIR",
                    help="print each approved event's hours and common hours, and draw nothing")
    ap.add_argument("--charts", default=",".join(CHART_NAMES), metavar="NAMES",
                    help=f"the charts to draw, comma separated (default: all five, {', '.join(CHART_NAMES)})")
    ap.add_argument("--news-event", help="the same-news chart's matched event (default: the hour two venues' Yes closes "
                                         "of one event lie furthest apart)")
    ap.add_argument("--news-from", metavar="UTC_TIME", help="the same-news chart's first hour, such as 2026-11-23T10:00Z "
                                                            "(with --news-to; default: the widest hour less 4 hours)")
    ap.add_argument("--news-to", metavar="UTC_TIME", help="the same-news chart's last hour (default: the widest hour and 4 more)")
    args = ap.parse_args(argv)
    if args.plan is not None:
        if args.bundle is not None or args.out is not None:
            ap.error("--plan takes the snapshot's folder alone, with no BUNDLE_DIR or OUT_DIR")
        return plan(args.plan, [e for e in (args.event, args.rules_event, args.backtest_event) if e])
    if args.survey is not None:
        if args.bundle is not None or args.out is not None:
            ap.error("--survey takes the bundle's folder alone, with no BUNDLE_DIR or OUT_DIR")
        return survey(load(args.survey))
    if args.bundle is None or args.out is None:
        ap.error("BUNDLE_DIR and OUT_DIR are required")

    b = load(args.bundle)
    for spec in args.title:
        event_id, sep, text = spec.partition("=")
        if not sep or not text.strip():
            raise SystemExit(f"charts: --title wants EVENT_ID=TEXT, got {spec!r}")
        known = b.events["event_id"] == event_id
        if not known.any():
            raise SystemExit(f"charts: --title names {event_id}, which is not in this bundle")
        b.events.loc[known, "question_canonical"] = text.strip()
    wanted = [c.strip() for c in args.charts.split(",") if c.strip()]
    unknown = [c for c in wanted if c not in CHART_NAMES]
    if unknown or not wanted:
        raise SystemExit(f"charts: --charts names {', '.join(unknown) or 'no chart'}; the charts are {', '.join(CHART_NAMES)}")
    if (args.news_from is None) != (args.news_to is None):
        raise SystemExit("charts: --news-from and --news-to go together")
    start = end = None
    if args.news_from is not None:
        if args.news_event is None:
            raise SystemExit("charts: --news-from and --news-to need --news-event")
        start, end = utc_time(args.news_from, "--news-from"), utc_time(args.news_to, "--news-to")
        if end <= start or end - start > pd.Timedelta(NEWS_MAX_HOURS, unit="h"):
            raise SystemExit(f"charts: --news-to comes after --news-from, by {NEWS_MAX_HOURS} hours at most")
    mem = members(b)
    px = prices(b, mem)
    links = link_hours(px)
    left_out = {}

    def optional(name: str, named: str | None, measure):
        """A chart's measure; with --skip-missing and no event named for it,
        None when no event can fill it, said in left_out."""
        try:
            return measure()
        except SystemExit as stop:
            if not args.skip_missing or named:
                raise
            left_out[name] = str(stop.code).removeprefix("charts: ")
            return None

    if args.min_hours < 1:
        raise SystemExit("charts: --min-hours is 1 or more")
    hours = args.min_hours

    def chart(name: str, named: str | None, measure):
        return optional(name, named, measure) if name in wanted else None

    p = chart("parity_spread", args.event, lambda: parity(b, links, args.event, hours))
    r = chart("same_question_rules", args.rules_event, lambda: rules(b, links, args.rules_event, hours))
    if "parity_spread" in wanted and "same_question_rules" in wanted and p is None and r is None:
        raise SystemExit(f"charts: neither the parity chart nor the rules chart can be drawn: {'; '.join(left_out.values())}")
    if args.rule_note is not None and r is not None:
        r.rule_note = args.rule_note.strip()
    if r is not None and LETTER_VENUE.search(r.rule_note):
        a, c = (venue_name(v) for v in sorted(r.venues))
        raise SystemExit(f"charts: the rules chart's rule note ({r.event_id}) names the venues A and B (A is {a}, B is {c}); "
                         f"give --rule-note in the venues' names")
    default_event = (p or r).event_id if (p or r) is not None else None
    t = chart("fee_impact", args.backtest_event or args.backtest_venue,
              lambda: backtest(b, px, default_event, args.backtest_event, args.backtest_venue, hours))
    n = chart("same_news", args.news_event, lambda: same_news(b, mem, args.news_event, start, end))
    last = pd.Timestamp(b.manifest["period"]["to"]) - pd.Timedelta(1, unit="us")
    f = chart("fee_by_price", None, lambda: fee_curves(b, last))
    if not any(x is not None for x in (p, r, t, n, f)):
        raise SystemExit(f"charts: no chart can be drawn: {'; '.join(left_out.values())}")

    stamp = b.stamp
    date = b.manifest["date"]

    def gaps(ts: pd.Series) -> str:
        return f" {GAP_WORDS}" if has_gap(ts) else ""

    charts, texts = [], []
    if p is not None:
        a, c = (venue_name(v) for v in p.venues)
        after = ("before and after each venue's taker fee" if not p.fee_unknown
                 else f"before fees ({' and '.join(p.fee_unknown)}: taker fee unknown in this bundle)")
        charts.append({
            "name": "parity_spread",
            "title": p.question,
            "caption": (f"The parity gap of one question listed on {a} and {c}: one dollar less the cheaper Yes and No "
                        f"combination across the two venues, hour by hour from {span(p.hours)}, {after}.{gaps(p.hours['ts'])} "
                        f"{stamp}"),
            "event_ids": [p.event_id],
            "venues": list(p.venues),
            "figures": {
                "hours": int(len(p.hours)),
                "first_hour": first_hour(p.hours),
                "median_gap": round(float(p.hours["gap"].median()), 6),
                "median_gap_after_fees": None if p.fee_unknown else round(float(p.hours["gap_after_fees"].median()), 6),
                "fee_unknown": p.fee_unknown,
            },
            "draw": lambda: draw_parity_spread(p, stamp),
            "table": p.hours,
            "code": sources(parity, fee_per_contract, fee_schedule, fee_row, draw_parity_spread),
        })
        texts.append((f"the parity chart's title ({p.event_id})", p.question))
    if r is not None:
        ra, rc = (venue_name(v) for v in r.venues)
        rule_note = r.rule_note.rstrip(".") or "no rule note"
        charts.append({
            "name": "same_question_rules",
            "title": r.question,
            "caption": (f"One question, two sets of rules: {ra} and {rc} list it, but they do not resolve alike "
                        f"({rule_note}), so their two Yes prices need not agree. Hourly closes from "
                        f"{span(r.hours)}.{gaps(r.hours['ts'])} {stamp}"),
            "event_ids": [r.event_id],
            "venues": list(r.venues),
            "figures": {"hours": int(len(r.hours)), "rule_note": r.rule_note},
            "draw": lambda: draw_same_question_rules(r, stamp),
            "table": r.hours.rename(columns={"yes_i": f"yes_{r.venues[0]}", "yes_j": f"yes_{r.venues[1]}"}),
            "code": sources(rules, draw_same_question_rules),
        })
        texts += [(f"the rules chart's title ({r.event_id})", r.question),
                  (f"the rules chart's rule note ({r.event_id})", r.rule_note)]
    if t is not None:
        tv = venue_name(t.venue)
        tf = t.figures()
        charts.append({
            "name": "fee_impact",
            "title": "Fee impact on a simple backtest",
            "caption": (f"A simple backtest on recorded prices: one Yes contract of \"{t.question}\" bought on {tv} at "
                        f"each of {tf['contracts']} hourly closes from {span(t.hours)}, valued at the last close. "
                        f"{tv}'s taker fee comes to {dollars(tf['fees_usd'])} on {dollars(tf['bought_usd'])} bought, and "
                        f"takes the result from {dollars(tf['result_before_fees_usd'])} to "
                        f"{dollars(tf['result_after_fees_usd'])}. An illustration of fees, not a strategy."
                        f"{gaps(t.hours['ts'])} {stamp}"),
            "event_ids": [t.event_id],
            "venue": t.venue,
            "venues": [t.venue],
            "figures": tf,
            "draw": lambda: draw_fee_impact(t, stamp),
            "table": t.hours,
            "code": sources(backtest, fee_schedule, fee_row, draw_fee_impact),
        })
        texts.append((f"the backtest chart's title ({t.event_id})", t.question))
    if n is not None:
        na, nc = (venue_name(v) for v in n.venues)
        closed = "".join(f" {venue_name(v)} closed the market at {n.clock(at)} UTC." for v, at in n.market_close.items())
        differ = ("" if n.resolution_equal else " The two markets' rules are not identical (resolution_equal false), so "
                  "their prices need not agree at every hour.")
        owns = [n.hours[["ts", f"yes_{v}"]].dropna()["ts"] for v in n.venues]
        charts.append({
            "name": "same_news",
            "title": n.question,
            "caption": (f"Same news, two venues: \"{n.question}\" on {na} and {nc}, {n.window()}. {news_words(n)}{closed} "
                        f"Each point is a venue's last recorded trade in the hour.{differ}"
                        f"{f' {GAP_WORDS}' if any(has_gap(ts) for ts in owns) else ''} {stamp}"),
            "event_ids": [n.event_id],
            "venues": list(n.venues),
            "figures": {
                "window": {"from": f"{n.start:%Y-%m-%dT%H:%MZ}", "to": f"{n.end:%Y-%m-%dT%H:%MZ}"},
                "hours": int(len(n.hours)),
                "closes": {v: int(n.hours[f"yes_{v}"].notna().sum()) for v in n.venues},
                "widest_hour": {"ts": f"{n.widest['ts']:%Y-%m-%dT%H:%MZ}", **{v: round(n.widest[v], 6) for v in n.venues}},
                "came_within": None if n.reached is None else {
                    "venue": n.behind, "ts": f"{n.reached['ts']:%Y-%m-%dT%H:%MZ}", "yes": round(n.reached["yes"], 6)},
                "market_close": {v: f"{at:%Y-%m-%dT%H:%M:%SZ}" for v, at in n.market_close.items()},
                "resolution_equal": n.resolution_equal,
                "words": news_words(n),
            },
            "draw": lambda: draw_same_news(n, stamp),
            "table": n.hours,
            "code": sources(same_news, yes_closes, widest_hours, draw_same_news),
        })
        texts.append((f"the same-news chart's title ({n.event_id})", n.question))
    if f is not None:
        f_stamp = fee_stamp(b, f.at)
        columns: set[str] = set()
        table = pd.DataFrame({"price": FEE_PRICES})
        for c in f.curves:
            c["column"] = fee_column(c["rate"] + ("_min_price" if c["formula"] == "min_price" else ""), columns)
            table[c["column"]] = c["fees"]
        held = " and ".join(venue_name(v) for v in f.venues())
        free = f" No fee: {fee_names(f.free)}." if f.free else ""
        charts.append({
            "name": "fee_by_price",
            "title": "What a taker fee takes, by price",
            "caption": (f"What a taker fee takes, by price: the taker fee of one contract at each price from 1 to 99 cents, "
                        f"for every row of the bundle's fee table in force on {f.day()} ({held}), as the SDK computes it "
                        f"before the venue rounds an order's fee.{free} A venue with no row in force is not drawn: its fee "
                        f"is unknown here, never zero. {f_stamp}"),
            "stamp": f_stamp,
            "event_ids": [],
            "venues": f.venues(),
            "figures": {
                "at": f"{f.at:%Y-%m-%dT%H:%M:%S.%fZ}",
                "curves": [{"rate": c["rate"], "formula": c["formula"], "names": c["names"], "column": c["column"],
                            "rows": [{"venue": v, "category": k} for v, k in c["rows"]],
                            "fee_at_50c": round(c["fees"][FEE_PRICES.index(0.5)], 6),
                            "fee_at_95c": round(c["fees"][FEE_PRICES.index(0.95)], 6)} for c in f.curves],
                "no_fee": [{"venue": v, "category": k} for v, k in f.free],
                "no_fee_names": fee_names(f.free),
                "no_row": f.no_row,
            },
            "draw": lambda: draw_fee_by_price(f, f_stamp),
            "table": table,
            "code": sources(fee_curves, fee_per_contract, fee_schedule, draw_fee_by_price),
        })
        texts += [("the fee chart's labels", " ".join(f"{c['rate']} {c['names']}" for c in f.curves)),
                  ("the fee chart's note", fee_note(f))]
    if n is not None:
        texts.append(("the same-news chart's note", news_words(n)))
    # Every text the charts and charts.json carry, before anything is drawn.
    texts += [(f"{ch['name']}'s caption", ch["caption"]) for ch in charts]
    for where, text in texts:
        copy_rules(where, text)

    style()
    args.out.mkdir(parents=True, exist_ok=True)
    for ch in charts:
        ch["files"] = save(ch.pop("draw")(), args.out, ch["name"])
        ch["data"] = write_table(ch.pop("table"), args.out, ch["name"])
        ch["code"] = ch.pop("code")  # keeps charts.json's order: files, data, then code
    doc = {
        "bundle_id": b.manifest["bundle_id"],
        "date": date,
        "period": b.manifest["period"],
        "stamp": stamp,
        "script": "charts.py",
        "charts": charts,
    }
    if left_out:
        doc["left_out"] = left_out
    (args.out / "charts.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    for ch in charts:
        print(f"charts: {ch['name']}: {', '.join(ch['files'])} ({', '.join(ch['event_ids']) or 'the fee table'})")
    for name, why in left_out.items():
        print(f"charts: {name}: left out ({why})")
    return 0


def run(argv: list[str] | None = None) -> None:
    """Runs main and leaves the process without the interpreter's teardown,
    which could leave a finished run hanging: a refused --title hung there
    in CI on 16 Nov, and on Linux under load with either Parquet read.
    Everything the script writes is closed by then; stdout and stderr are
    flushed here. The exit codes are Python's: main's, a SystemExit's, 1 for
    an error (its traceback printed) and 130 for Ctrl-C. In a person's
    session (IPython's %run in a notebook, a REPL, python -i) it returns
    when the code is 0 and raises SystemExit otherwise, so the kernel or the
    prompt lives on, with no traceback after a run that went well."""
    try:
        code = main(argv)
    except SystemExit as stop:
        code = stop.code
    except KeyboardInterrupt:
        code = 130
    except BaseException:  # noqa: BLE001 - reported, then the same exit
        traceback.print_exc()
        code = 1
    if isinstance(code, str):
        print(code, file=sys.stderr)
        code = 1
    code = 0 if code is None else int(code)
    sys.stdout.flush()
    sys.stderr.flush()
    if interactive():
        if code:
            raise SystemExit(code)
        return
    os._exit(code)


def interactive() -> bool:
    """Whether a person's session runs the script, which os._exit would end:
    IPython (Jupyter's %run), an interactive interpreter, or one that opens
    its prompt after the script (python -i, PYTHONINSPECT), which sets no
    sys.ps1 until then."""
    return hasattr(sys, "ps1") or bool(sys.flags.inspect) or "IPython" in sys.modules


if __name__ == "__main__":
    run()
