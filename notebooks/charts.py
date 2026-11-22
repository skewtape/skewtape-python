#!/usr/bin/env python3
"""Skewtape's static charts (SPEC I3, E19-T2): three dated charts drawn with
the Python SDK from a Skewtape bundle, for the website, each with its code.

1. parity_spread: the parity gap of one matched event's two members, hour by
   hour, before and after each venue's taker fee (notebook 01's measure).
2. same_question_rules: one matched event whose members do not resolve alike:
   each member's Yes, hour by hour, with the rule note that says how their
   rules differ.
3. fee_impact: a simple backtest on one venue: one Yes contract bought at
   every hourly close, valued at the last close, before and after the
   venue's taker fee.

Static and dated: the script reads the Parquet files of an unzipped bundle
(the free sample, or a bundle fetched with sk.download), checks them against
the bundle's CHECKSUMS.sha256 with skewtape.verify_checksums, and makes no
network call. The fees come from the bundle's fee rows through the SDK's own
fee arithmetic (skewtape.quote_math). Every chart carries the bundle's date
and period in the image and in its caption; venue names are text, with no
logo; the colours are the brand's. It draws recorded hourly closes only,
never live prices, and suggests no trade. A fee the bundle withholds (a
masked fee category, or no fee row in force) is unknown and never counted as
zero: the chart says so and draws no after-fee line.

Usage:
    python charts.py BUNDLE_DIR OUT_DIR [--event ID] [--rules-event ID]
                     [--backtest-event ID] [--backtest-venue VENUE]

Without an event id, each chart takes the event with the most hours where
both venues traded (for the parity chart, among those with every fee known
when there is one; for the backtest, the parity chart's event and its first
member whose fee is known). It writes OUT_DIR/<chart>.svg and .png for each
chart, and OUT_DIR/charts.json: each chart's title, caption, date, the events
and figures it shows, and the code that draws it.
"""

from __future__ import annotations

import argparse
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
from matplotlib import dates as mdates, font_manager  # noqa: E402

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
}

# Kalshi quotes Yes and No from one book: its No is one dollar less its Yes.
ONE_BOOK_VENUES = {"kalshi"}

WIDTH_IN, HEIGHT_IN, DPI = 8.0, 4.5, 150  # 1200 x 675 pixels

# The copy rules: no title, caption or note this script writes may hold one
# of these words, nor an em dash, an en dash or a middot. A real question or
# rule note can (a headline race's usual verb): the script stops and names
# it, and --title or --rule-note replaces the text.
BANNED = re.compile(r"\b(odds|bet|bets|betting|bettor|bettors|picks?|picked|picking|signals?|signalled|signalling|edges?|tips?|win|wins|winning|winners?|won|ai-powered|llm|euros?|arbitrage|profits?|probabilit(y|ies))\b", re.I)  # copy rules: the word list
MARKS = ("\u2014", "\u2013", "\u00b7")  # em dash, en dash, middot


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
        return (f"Skewtape {self.manifest['kind']} {self.manifest['date']}. "
                f"Data {period_day(period['from'])} to {period_day(period['to'])} UTC, recorded hourly closes, "
                f"not live prices.")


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
    """Reads an unzipped bundle, once its files match CHECKSUMS.sha256."""
    verify_checksums(folder)
    manifest = json.loads((folder / "manifest.json").read_text())
    candles = read_parquet(folder / "candles.parquet")
    return Bundle(
        manifest=manifest,
        events=read_parquet(folder / "matched_events.parquet"),
        markets=read_parquet(folder / "markets.parquet"),
        fees=read_parquet(folder / "fees.parquet"),
        hourly=candles[candles["res"] == "1h"][["venue", "market_id", "token_id", "ts", "close"]],
    )


def outcome_names(outcomes) -> dict[str, str]:
    """Each outcome's name in an outcome map (its label, or its token id when
    the market gives two outcomes the same label), to its token id."""
    labels = [o["label"] for o in outcomes]
    repeated = len(set(labels)) != len(labels)
    return {(o["token_id"] if repeated else o["label"]): o["token_id"] for o in outcomes}


def members(b: Bundle) -> pd.DataFrame:
    """Every active member with a market and a Yes token: its event, venue,
    market, Yes and No tokens and fee category."""
    market_of = {(m.venue, m.market_id): m for m in b.markets.itertuples(index=False)}
    rows = []
    for ev in b.events.itertuples(index=False):
        for m in ev.members:
            market = market_of.get((m["venue"], m["market_id"]))
            if m["status"] != "active" or market is None:
                continue
            names = outcome_names(market.outcomes)
            token_of = {pair["value"]: names.get(pair["key"]) for pair in m["outcome_map"]}
            if token_of.get("yes") is None:
                continue
            rows.append({"event_id": ev.event_id, "venue": m["venue"], "market_id": m["market_id"],
                         "yes_token": token_of["yes"], "no_token": token_of.get("no"),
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


def pair_hours(px: pd.DataFrame) -> pd.DataFrame:
    """Every two members of one event on different venues, at the hours both
    have a price: one row per pair hour, i before j by venue and market."""
    pairs = px.merge(px, on=["event_id", "ts"], suffixes=("_i", "_j"))
    return pairs[(pairs["venue_i"] != pairs["venue_j"])
                 & ((pairs["venue_i"] + pairs["market_id_i"]) < (pairs["venue_j"] + pairs["market_id_j"]))]


def choose_pair(b: Bundle, pairs: pd.DataFrame, event: str | None, alike: bool | None, prefer_fees: bool) -> pd.Series:
    """The pair a chart shows: event's (its pair with the most hours), or the
    pair with the most hours among the events that resolve alike (alike True)
    or not (False), preferring every fee known when prefer_fees; ties go to
    the lower event id."""
    hours = pairs.groupby(["event_id", "venue_i", "market_id_i", "venue_j", "market_id_j",
                           "fee_category_i", "fee_category_j"], dropna=False).size().rename("hours").reset_index()
    equal = b.events.set_index("event_id")["resolution_equal"]
    hours["resolution_equal"] = hours["event_id"].map(equal)
    if event is not None:
        hours = hours[hours["event_id"] == event]
        if hours.empty:
            raise SystemExit(f"charts: event {event} has no two members on different venues with common hours")
    elif alike is not None:
        hours = hours[hours["resolution_equal"] == alike]
        if hours.empty:
            raise SystemExit(f"charts: no event {'resolving alike' if alike else 'whose members differ'} has common hours")
    hours = hours.assign(fees=[fee_known(b, r.venue_i, r.fee_category_i) and fee_known(b, r.venue_j, r.fee_category_j)
                               for r in hours.itertuples(index=False)])
    if prefer_fees and hours["fees"].any():
        hours = hours[hours["fees"]]
    return hours.sort_values(["hours", "event_id"], ascending=[False, True]).iloc[0]


def series(pairs: pd.DataFrame, chosen: pd.Series) -> pd.DataFrame:
    return pairs[(pairs["event_id"] == chosen["event_id"]) & (pairs["market_id_i"] == chosen["market_id_i"])
                 & (pairs["market_id_j"] == chosen["market_id_j"])].sort_values("ts").reset_index(drop=True)


@dataclass
class Parity:
    event_id: str
    question: str
    venues: tuple[str, str]
    hours: pd.DataFrame  # ts, gap, gap_after_fees
    fee_unknown: list[str] = field(default_factory=list)


def parity(b: Bundle, pairs: pd.DataFrame, event: str | None) -> Parity:
    """The parity gap of one pair, hour by hour: one dollar less the lower of
    yes(i) + no(j) and yes(j) + no(i); after fees, each side's taker fee of
    one contract is added to its sum first (notebook 01)."""
    chosen = choose_pair(b, pairs, event, alike=None if event else True, prefer_fees=True)
    if not chosen["resolution_equal"]:
        raise SystemExit(f"charts: event {chosen['event_id']} does not resolve alike: its members do not pay alike, "
                         f"so their gap measures nothing about one price (draw it as the rules chart)")
    s = series(pairs, chosen)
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


def rules(b: Bundle, pairs: pd.DataFrame, event: str | None) -> Rules:
    """One event whose members do not resolve alike: each member's Yes, hour
    by hour, and the rule note."""
    chosen = choose_pair(b, pairs, event, alike=None if event else False, prefer_fees=False)
    ev = b.events.set_index("event_id").loc[chosen["event_id"]]
    if ev["resolution_equal"]:
        raise SystemExit(f"charts: event {chosen['event_id']} resolves alike; the rules chart needs one that does not")
    s = series(pairs, chosen)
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


def backtest(b: Bundle, px: pd.DataFrame, parity_event: str, event: str | None, venue: str | None) -> Backtest:
    """A simple backtest: one Yes contract of the event's member on venue
    bought at every hourly close where the member has a price (on a venue
    with a book per outcome, the hours its No also closed, as the parity
    chart reads them), each paying the taker fee of a one-contract order as
    the venue rounds it (skewtape.quote_math.compute_taker_fee), and the
    position valued at each close. Cumulative, in dollars. Without a venue,
    the first of the event's venues whose member's own fee row, in force at
    its first hour, charges a fee; else the first whose fee is known."""
    event = event or parity_event
    rows = px[px["event_id"] == event]
    if rows.empty:
        raise SystemExit(f"charts: event {event} has no member with hourly prices")
    if venue is None:
        venues = sorted(rows["venue"].unique())
        first_fee = {}
        for v in venues:
            first = rows[rows["venue"] == v].sort_values("ts").iloc[0]
            first_fee[v] = fee_schedule(b, v, first["fee_category"], first["ts"])
        known = [v for v in venues if first_fee[v] is not None]
        charging = [v for v in known if compute_taker_fee(first_fee[v], MICRO, MICRO // 2) > 0]
        venue = (charging or known or venues)[0]
    on_venue = rows[rows["venue"] == venue]
    if on_venue.empty:
        raise SystemExit(f"charts: event {event} has no member on {venue} with hourly prices")
    # One member: the venue's market with the most hours, then the lower id.
    market = on_venue.groupby("market_id").size().sort_index().sort_values(ascending=False, kind="stable").index[0]
    s = on_venue[on_venue["market_id"] == market].sort_values("ts").reset_index(drop=True)
    fees_micros = []
    for ts, p, cat in zip(s["ts"], s["yes"], s["fee_category"]):
        fee = fee_schedule(b, venue, cat, ts)
        fees_micros.append(np.nan if fee is None else compute_taker_fee(fee, MICRO, micros(p)))
    known = not np.isnan(fees_micros).any()
    out = pd.DataFrame({"ts": s["ts"], "price": s["yes"]})
    out["bought"] = out["price"].cumsum()
    out["value"] = np.arange(1, len(out) + 1) * out["price"]
    out["result"] = out["value"] - out["bought"]
    out["fees"] = np.cumsum(fees_micros) / MICRO
    out["result_after_fees"] = out["result"] - out["fees"]
    question = b.events.set_index("event_id").loc[event, "question_canonical"]
    return Backtest(event, question, venue, known, out)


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


def frame(title: str, subtitle: str, stamp: str) -> tuple[plt.Figure, plt.Axes]:
    """A 1200 x 675 figure with the title, a subtitle and the date line in the
    image."""
    fig = plt.figure(figsize=(WIDTH_IN, HEIGHT_IN), dpi=DPI)
    ax = fig.add_axes((0.08, 0.2, 0.86, 0.52))
    fig.text(0.03, 0.94, title, fontsize=13, fontweight="bold", color=PAPER_50, va="top")
    fig.text(0.03, 0.865, subtitle, fontsize=9.5, color=FOG_400, va="top")
    fig.text(0.03, 0.035, stamp, fontsize=8, color=FOG_400, va="bottom")
    ax.grid(True, axis="y")
    ax.tick_params(length=0)
    return fig, ax


def shorten(text: str, width: int = 78) -> str:
    return textwrap.shorten(text, width=width, placeholder=" ...")


def hour_axis(ax: plt.Axes, ts: pd.Series) -> None:
    """Hours along the bottom, from the first hour drawn to the last."""
    ax.set_xlim(ts.min(), ts.max())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b %H:%M"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=6))


def legend(ax: plt.Axes, columns: int) -> None:
    """The legend above the plot, under the subtitle, clear of the lines."""
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.01), ncols=columns, borderaxespad=0, handlelength=1.6)


def note(fig: plt.Figure, text: str, color: str = PAPER_50) -> None:
    """The line under the plot: what the reader needs to read it right."""
    fig.text(0.03, 0.105, textwrap.fill(text, width=150, max_lines=2, placeholder=" ..."), fontsize=8.5,
             color=color, va="center")


def dollars(x: float) -> str:
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def draw_parity_spread(p: Parity, stamp: str) -> plt.Figure:
    """Chart 1: the parity gap, in cents per Yes and No pair, before and
    after the two venues' taker fees."""
    a, b = (venue_name(v) for v in p.venues)
    fig, ax = frame(shorten(p.question), f"Parity gap between {a} and {b}, hour by hour: one dollar less the "
                                         f"cheaper Yes and No pair across the two venues", stamp)
    ax.axhline(0, color=FOG_400, linewidth=0.8)
    ax.plot(p.hours["ts"], 100 * p.hours["gap"], color=PAPER_50, label="Before fees")
    if not p.fee_unknown:
        ax.plot(p.hours["ts"], 100 * p.hours["gap_after_fees"], color=VOLT_400, label="After taker fees")
    else:
        note(fig, f"{' and '.join(p.fee_unknown)}: taker fee unknown in this bundle, so no after-fee line is drawn "
                  f"(an unknown fee is never counted as zero).", FOG_400)
    ax.set_ylabel("Cents per contract pair")
    hour_axis(ax, p.hours["ts"])
    legend(ax, 2)
    return fig


def draw_same_question_rules(r: Rules, stamp: str) -> plt.Figure:
    """Chart 2: each venue's Yes, in cents, for a question whose rules differ,
    with the rule note."""
    a, b = (venue_name(v) for v in r.venues)
    fig, ax = frame(shorten(r.question), f"Same question, different rules: the Yes on {a} and on {b}, "
                                         f"hour by hour", stamp)
    ax.plot(r.hours["ts"], 100 * r.hours["yes_i"], color=VOLT_400, label=f"{a} Yes")
    ax.plot(r.hours["ts"], 100 * r.hours["yes_j"], color=PAPER_50, label=f"{b} Yes")
    ax.set_ylabel("Cents per contract")
    hour_axis(ax, r.hours["ts"])
    legend(ax, 2)
    note(fig, f"How the rules differ: {r.rule_note or 'no rule note'}")
    return fig


def draw_fee_impact(t: Backtest, stamp: str) -> plt.Figure:
    """Chart 3: the backtest's result in dollars before and after the venue's
    taker fee, the fees between them."""
    v = venue_name(t.venue)
    f = t.figures()
    fig, ax = frame(shorten(t.question), f"Fee impact on a simple backtest: one Yes contract bought on {v} at "
                                         f"each of {f['contracts']} hourly closes, valued at the close", stamp)
    ax.axhline(0, color=FOG_400, linewidth=0.8)
    ax.plot(t.hours["ts"], t.hours["result"], color=PAPER_50, label="Result before fees")
    if t.fee_known:
        ax.fill_between(t.hours["ts"], t.hours["result_after_fees"], t.hours["result"], color=CARBON_800,
                        linewidth=0, label=f"{v} taker fees")
        ax.plot(t.hours["ts"], t.hours["result_after_fees"], color=VOLT_400, label="Result after fees")
        share = 100 * f["fees_usd"] / f["bought_usd"] if f["bought_usd"] else 0.0
        note(fig, f"Taker fees {dollars(f['fees_usd'])} on {dollars(f['bought_usd'])} bought ({share:.1f}%): the result "
                  f"goes from {dollars(f['result_before_fees_usd'])} to {dollars(f['result_after_fees_usd'])} at the "
                  f"last close. An illustration of fees, not a strategy.")
    else:
        note(fig, f"{v}: taker fee unknown in this bundle, so no after-fee line is drawn (an unknown fee is never "
                  f"counted as zero).", FOG_400)
    ax.set_ylabel("Dollars")
    hour_axis(ax, t.hours["ts"])
    legend(ax, 3)
    return fig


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


def save(fig: plt.Figure, out: Path, name: str) -> list[str]:
    fig.savefig(out / f"{name}.svg", metadata={"Date": None, "Creator": None})
    svg = out / f"{name}.svg"
    svg.write_text(re.sub(r"font-family: [^;\"]+", f"font-family: {SVG_FONTS}", svg.read_text()))
    fig.savefig(out / f"{name}.png", dpi=DPI, metadata={"Software": None})
    plt.close(fig)
    return [f"{name}.svg", f"{name}.png"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Draw Skewtape's three static, dated charts from an unzipped bundle.")
    ap.add_argument("bundle", type=Path, help="an unzipped Skewtape bundle (the free sample or a download)")
    ap.add_argument("out", type=Path, help="where the charts and charts.json go")
    ap.add_argument("--event", help="the parity chart's matched event (default: the most hours, every fee known)")
    ap.add_argument("--rules-event", help="the rules chart's matched event, whose members do not resolve alike")
    ap.add_argument("--backtest-event", help="the backtest's matched event (default: the parity chart's)")
    ap.add_argument("--backtest-venue", help="the backtest's venue (default: the first whose fee is charged)")
    ap.add_argument("--title", action="append", default=[], metavar="EVENT_ID=TEXT",
                    help="the title to show for a matched event instead of its question (repeatable)")
    ap.add_argument("--rule-note", help="the rules chart's note instead of the event's rule note")
    args = ap.parse_args(argv)

    b = load(args.bundle)
    for spec in args.title:
        event_id, sep, text = spec.partition("=")
        if not sep or not text.strip():
            raise SystemExit(f"charts: --title wants EVENT_ID=TEXT, got {spec!r}")
        known = b.events["event_id"] == event_id
        if not known.any():
            raise SystemExit(f"charts: --title names {event_id}, which is not in this bundle")
        b.events.loc[known, "question_canonical"] = text.strip()
    px = prices(b, members(b))
    pairs = pair_hours(px)
    p = parity(b, pairs, args.event)
    r = rules(b, pairs, args.rules_event)
    if args.rule_note is not None:
        r.rule_note = args.rule_note.strip()
    t = backtest(b, px, p.event_id, args.backtest_event, args.backtest_venue)

    stamp = b.stamp
    date = b.manifest["date"]
    a, c = (venue_name(v) for v in p.venues)
    ra, rc = (venue_name(v) for v in r.venues)
    tv = venue_name(t.venue)
    tf = t.figures()
    after = ("before and after each venue's taker fee" if not p.fee_unknown
             else f"before fees ({' and '.join(p.fee_unknown)}: taker fee unknown in this bundle)")
    if t.fee_known:
        fee_line = (f"{tv}'s taker fee comes to {dollars(tf['fees_usd'])} on {dollars(tf['bought_usd'])} bought, and "
                    f"takes the result from {dollars(tf['result_before_fees_usd'])} to "
                    f"{dollars(tf['result_after_fees_usd'])}.")
    else:
        fee_line = f"{tv}'s taker fee is unknown in this bundle, so only the result before fees is drawn."
    rule_note = r.rule_note.rstrip(".") or "no rule note"
    charts = [
        {
            "name": "parity_spread",
            "title": p.question,
            "caption": (f"The parity gap of one question listed on {a} and {c}: one dollar less the cheaper Yes and No "
                        f"pair across the two venues, hour by hour from {span(p.hours)}, {after}. {stamp}"),
            "event_ids": [p.event_id],
            "figures": {
                "hours": int(len(p.hours)),
                "first_hour": first_hour(p.hours),
                "median_gap": round(float(p.hours["gap"].median()), 6),
                "median_gap_after_fees": None if p.fee_unknown else round(float(p.hours["gap_after_fees"].median()), 6),
                "fee_unknown": p.fee_unknown,
            },
            "draw": lambda: draw_parity_spread(p, stamp),
            "code": sources(parity, fee_per_contract, fee_schedule, fee_row, draw_parity_spread),
        },
        {
            "name": "same_question_rules",
            "title": r.question,
            "caption": (f"One question, two sets of rules: {ra} and {rc} list it, but they do not resolve alike "
                        f"({rule_note}), so their two Yes prices need not agree. Hourly closes from "
                        f"{span(r.hours)}. {stamp}"),
            "event_ids": [r.event_id],
            "figures": {"hours": int(len(r.hours)), "rule_note": r.rule_note},
            "draw": lambda: draw_same_question_rules(r, stamp),
            "code": sources(rules, draw_same_question_rules),
        },
        {
            "name": "fee_impact",
            "title": "Fee impact on a simple backtest",
            "caption": (f"A simple backtest on recorded prices: one Yes contract of \"{t.question}\" bought on {tv} at "
                        f"each of {tf['contracts']} hourly closes from {span(t.hours)}, valued at the last close. "
                        f"{fee_line} An illustration of fees, not a strategy. {stamp}"),
            "event_ids": [t.event_id],
            "venue": t.venue,
            "figures": tf,
            "draw": lambda: draw_fee_impact(t, stamp),
            "code": sources(backtest, fee_schedule, fee_row, draw_fee_impact),
        },
    ]
    # Every text the charts and charts.json carry, before anything is drawn.
    texts = [(f"the parity chart's title ({p.event_id})", p.question), (f"the rules chart's title ({r.event_id})", r.question),
             (f"the rules chart's rule note ({r.event_id})", r.rule_note), (f"the backtest chart's title ({t.event_id})", t.question)]
    texts += [(f"{ch['name']}'s caption", ch["caption"]) for ch in charts]
    for where, text in texts:
        copy_rules(where, text)

    style()
    args.out.mkdir(parents=True, exist_ok=True)
    for ch in charts:
        ch["files"] = save(ch.pop("draw")(), args.out, ch["name"])
        ch["code"] = ch.pop("code")  # keeps charts.json's order: files, then code
    doc = {
        "bundle_id": b.manifest["bundle_id"],
        "date": date,
        "period": b.manifest["period"],
        "stamp": stamp,
        "script": "charts.py",
        "charts": charts,
    }
    (args.out / "charts.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    for ch in charts:
        print(f"charts: {ch['name']}: {', '.join(ch['files'])} ({', '.join(ch['event_ids'])})")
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
