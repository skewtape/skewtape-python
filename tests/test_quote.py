"""sk.quote: the conformance vectors tape writes (conformance/quote.json), and
the call itself over the quote context golden and hand-built books. No venue
is called: the venue client is a mock transport."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import httpx
import pytest
from conftest import MockAPI, golden

import skewtape
from skewtape.quote import BookRequest, BookUnavailable, micros
from skewtape.quote_math import Book, Level, compute_quote, input_from_dict, result_to_dict

PACKAGE = Path(__file__).resolve().parents[1]
# conformance/ beside the package in the SDK repository (the release copies
# it there), the repository's own conformance/ when the package is staged in
# tape.
CONFORMANCE = next(
    (p for p in (PACKAGE / "conformance" / "quote.json", PACKAGE.parents[1] / "conformance" / "quote.json") if p.is_file()),
    PACKAGE / "conformance" / "quote.json",
)

EVENT = "st_evt_00412"
CONTEXT_PATH = f"/v1/quote-context/{EVENT}"
PM_YES = "48331043336612883890938759509493159234755048973500640148014422747788308965732"


def vectors() -> list[dict]:
    return json.loads(CONFORMANCE.read_text())["vectors"]


def test_conformance_vectors() -> None:
    vs = vectors()
    assert len(vs) >= 30
    codes = set()
    for v in vs:
        q = input_from_dict(v["input"])
        if v.get("want_error"):
            with pytest.raises(skewtape.QuoteError) as err:
                compute_quote(q)
            assert err.value.code == v["want_error"], v["name"]
            codes.add(v["want_error"])
        else:
            assert result_to_dict(compute_quote(q)) == v["want"], v["name"]
    assert codes == {"rule_mismatch", "venue_unreachable", "invalid_input"}


def test_a_changed_result_fails_the_vectors() -> None:
    v = next(v for v in vectors() if v["name"] == "split_ranks_by_fee")
    want = copy.deepcopy(v["want"])
    want["net_micros"] += 1
    assert result_to_dict(compute_quote(input_from_dict(v["input"]))) != want


def test_errors_carry_the_note_and_the_venues() -> None:
    by_name = {v["name"]: v for v in vectors()}
    with pytest.raises(skewtape.RuleMismatchError) as err:
        compute_quote(input_from_dict(by_name["rule_mismatch_refused"]["input"]))
    assert "Polymarket resolves on the AP call" in err.value.detail
    assert isinstance(err.value, skewtape.SkewtapeError)
    with pytest.raises(skewtape.VenueUnreachableError) as err:
        compute_quote(input_from_dict(by_name["every_venue_unreachable"]["input"]))
    assert err.value.detail == "polymarket (dns: clob.polymarket.com does not resolve from this network); kalshi (connection refused)"


# The context golden's Kalshi member. The book served under it is the Kalshi
# client's fixture (sdk/testdata-kalshi/orderbook.json), whose numbers are
# invented: it is not that market's book.
KALSHI_TICKER = "KXKBORFI-26NOV030430SAMKTW-Y"
KALSHI_BOOK_PATH = f"/trade-api/v2/markets/{KALSHI_TICKER}/orderbook"
EMPTY_KALSHI_BOOK = {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}


class Venues:
    """The venues' hosts, mocked: Polymarket's CLOB serves the books given by
    token id, and Kalshi's Trade API the books given by ticker (an unknown one
    is two empty sides, as Kalshi answers); every request is recorded."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.books: dict[str, dict] = {}
        self.kalshi_books: dict[str, httpx.Response] = {}
        self.fail: Exception | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        if request.url.host == "clob.polymarket.com" and request.url.path == "/book":
            book = self.books.get(request.url.params["token_id"])
            if book is None:
                return httpx.Response(404, json={"error": "No orderbook exists for the requested token id"})
            return httpx.Response(200, json=book)
        path = request.url.path
        if request.url.host == "external-api.kalshi.com" and path.startswith("/trade-api/v2/markets/") and path.endswith("/orderbook"):
            ticker = path[len("/trade-api/v2/markets/") : -len("/orderbook")]
            return self.kalshi_books.get(ticker, httpx.Response(200, json=EMPTY_KALSHI_BOOK))
        return httpx.Response(404)


@pytest.fixture
def venues(sk: skewtape.Skewtape, api: MockAPI) -> Venues:
    v = Venues()
    sk.quote.venue_client = httpx.Client(transport=httpx.MockTransport(v.handler))
    api.pages[CONTEXT_PATH] = [golden("quote_context")]
    return v


def pm_book(asks: list[tuple[str, str]], bids: list[tuple[str, str]] | None = None, min_size: str = "5") -> dict:
    # The CLOB's levels: decimal strings in dollars and contracts.
    return {
        "market": "0x8b2e5f0c4d7a19e3b6f2c8a0d4e7b1f39c5a2d8e6b0f4c7a1d9e3b5f8c2a6d40",
        "asset_id": PM_YES,
        "bids": [{"price": p, "size": s} for p, s in (bids or [])],
        "asks": [{"price": p, "size": s} for p, s in asks],
        "min_order_size": min_size,
        "tick_size": "0.01",
    }


def test_quote_reads_the_context_and_polymarkets_book(sk: skewtape.Skewtape, api: MockAPI, venues: Venues) -> None:
    venues.books[PM_YES] = pm_book([("0.55", "40"), ("0.52", "100")])
    r = sk.quote(EVENT, outcome="yes", side="buy", size=10)
    assert r.plan == "venue"
    assert [(leg.venue, leg.token_id, leg.size_micro, leg.notional_micros) for leg in r.legs] == [("polymarket", PM_YES, 10_000_000, 5_200_000)]
    assert r.fee_micros == 0
    # Kalshi's book is read too, and has nothing on the side: no leg there.
    assert r.skipped == []
    # Polymarket's fee category is masked under today's policy: its fee is
    # unknown, never counted as zero.
    assert r.warnings == ["fee_unknown: polymarket (masked): its fee is not counted"]
    assert {v.venue: v.depth_micro for v in r.venues}["polymarket"] == 140_000_000
    # One metered call to Skewtape; one book read on each venue: Kalshi's by
    # ticker, the CLOB's for the yes token.
    assert [req.url.path for req in api.requests] == [CONTEXT_PATH]
    assert [(req.url.host, req.url.path, dict(req.url.params)) for req in venues.requests] == [
        ("external-api.kalshi.com", KALSHI_BOOK_PATH, {}),
        ("clob.polymarket.com", "/book", {"token_id": PM_YES}),
    ]


def test_a_sell_reads_the_bids_and_the_no_token(sk: skewtape.Skewtape, venues: Venues) -> None:
    pm_no = golden("quote_context")["members"][1]["tokens"][1]["token_id"]
    venues.books[pm_no] = pm_book([("0.60", "10")], bids=[("0.47", "3"), ("0.48", "4")], min_size="1")
    r = sk.quote(EVENT, outcome="no", side="sell", size="5")
    assert r.legs[0].token_id == pm_no
    # Best bid first: 4 at 0.48 and 1 at 0.47.
    assert (r.filled_micro, r.notional_micros) == (5_000_000, 2_390_000)


def test_the_venue_requests_carry_no_skewtape_key_and_place_nothing(sk: skewtape.Skewtape, api: MockAPI, venues: Venues) -> None:
    venues.books[PM_YES] = pm_book([("0.52", "100")])
    venues.kalshi_books[KALSHI_TICKER] = httpx.Response(200, json=golden("kalshi/orderbook"))
    sk.quote(EVENT, outcome="yes", side="buy", size=10)
    assert api.requests[0].headers["X-API-Key"] == "st_test_key"
    assert {req.url.host for req in venues.requests} == {"external-api.kalshi.com", "clob.polymarket.com"}
    for req in venues.requests:
        assert req.method == "GET"
        assert "X-API-Key" not in req.headers
        assert "st_test_key" not in str(req.headers)
        # Kalshi's book is public: no Kalshi key either.
        assert not any(h.lower().startswith("kalshi-access") for h in req.headers)
        assert req.url.host != "api.skewtape.com"


def kalshi_only(sk: skewtape.Skewtape, venues: Venues, book: dict, **kw: object) -> skewtape.QuoteResult:
    """A quote with Kalshi's book given and Polymarket's left unserved."""
    venues.kalshi_books[KALSHI_TICKER] = httpx.Response(200, json=book)
    return sk.quote(EVENT, **kw)


def test_kalshis_book_is_read_from_its_bids(sk: skewtape.Skewtape, venues: Venues) -> None:
    # The fixture: no bids 8.50 at 0.59 and 20.00 at 0.61; yes bids 15.00 at
    # 0.34 and 64.00 at 0.36.
    book = golden("kalshi/orderbook")
    # A buy of yes takes the no bids at 1 - p: 20 at 0.39, then 5 at 0.41.
    r = kalshi_only(sk, venues, book, outcome="yes", side="buy", size=25)
    assert [(s.venue, s.detail) for s in r.skipped] == [("polymarket", "clob.polymarket.com answered HTTP 404")]
    assert (r.plan, r.filled_micro, r.notional_micros) == ("venue", 25_000_000, 9_850_000)
    # Kalshi's fee per level, 7% quadratic: 0.07 x 0.39 x 0.61 x 20 = 0.33306
    # and 0.07 x 0.41 x 0.59 x 5 = 0.084665.
    assert r.fee_micros == 333_060 + 84_665
    assert r.legs[0].token_id == "yes"
    # A sell of yes takes the yes bids: 30 at 0.36.
    r = kalshi_only(sk, venues, book, outcome="yes", side="sell", size=30)
    assert (r.filled_micro, r.notional_micros) == (30_000_000, 10_800_000)
    # A buy of no takes the yes bids at 1 - p: 10 at 0.64.
    r = kalshi_only(sk, venues, book, outcome="no", side="buy", size=10)
    assert (r.filled_micro, r.notional_micros, r.legs[0].token_id) == (10_000_000, 6_400_000, "no")
    # A sell of no takes the no bids: 9 at 0.61.
    r = kalshi_only(sk, venues, book, outcome="no", side="sell", size=9)
    assert (r.filled_micro, r.notional_micros) == (9_000_000, 5_490_000)
    # One GET per quote, to the ticker's orderbook, every level.
    assert {(req.url.path, str(req.url.params)) for req in venues.requests if req.url.host == "external-api.kalshi.com"} == {(KALSHI_BOOK_PATH, "")}


def test_kalshis_size_step_follows_its_book(sk: skewtape.Skewtape, venues: Venues) -> None:
    # The fixture has fractional counts (8.50): hundredths of a contract.
    r = kalshi_only(sk, venues, golden("kalshi/orderbook"), outcome="yes", side="buy", size="8.25")
    assert (r.filled_micro, r.notional_micros) == (8_250_000, 3_217_500)
    # A book of whole counts only is taken in whole contracts: 8 of 8.25.
    whole = {"orderbook_fp": {"yes_dollars": [["0.3600", "64.00"]], "no_dollars": [["0.6100", "20.00"]]}}
    r = kalshi_only(sk, venues, whole, outcome="yes", side="buy", size="8.25")
    assert r.filled_micro == 8_000_000
    # Sub-cent prices are exact: 1 - 0.6125 = 0.3875.
    fine = {"orderbook_fp": {"yes_dollars": [], "no_dollars": [["0.6125", "10.00"]]}}
    r = kalshi_only(sk, venues, fine, outcome="yes", side="buy", size=10)
    assert r.notional_micros == 3_875_000
    # Past six decimals an ask rounds up and a bid down: 1 - 0.61234567 is
    # 0.38765433, taken at 0.387655; the bid 0.61234567 at 0.612345.
    odd = {"orderbook_fp": {"yes_dollars": [], "no_dollars": [["0.61234567", "1.00"]]}}
    r = kalshi_only(sk, venues, odd, outcome="yes", side="buy", size=1)
    assert r.notional_micros == 387_655
    r = kalshi_only(sk, venues, odd, outcome="no", side="sell", size=1)
    assert r.notional_micros == 612_345


def test_a_kalshi_book_that_cannot_be_read_is_unreachable(sk: skewtape.Skewtape, venues: Venues) -> None:
    for response, detail in [
        (httpx.Response(429, json={"error": {"code": "too_many_requests", "message": "slow down"}}), "Kalshi's orderbook for " + KALSHI_TICKER + ": "),
        (httpx.Response(200, json={"orderbook": {"yes": [[34, 15]]}}), "Kalshi's orderbook for " + KALSHI_TICKER + ": "),
        (httpx.Response(200, json={"orderbook_fp": {"yes_dollars": [], "no_dollars": [["1.0000", "5.00"]]}}), "Kalshi sent a book this version cannot read (price 1.0000 is outside (0, 1))"),
        (httpx.Response(200, json={"orderbook_fp": {"yes_dollars": [], "no_dollars": [["0.5000", "x"]]}}), "Kalshi sent a book this version cannot read"),
        # A row of a shape the Kalshi client drops is not a thinner side.
        (
            httpx.Response(200, json={"orderbook_fp": {"yes_dollars": [], "no_dollars": [["0.5900", "8.50"], [59, 8]]}}),
            "Kalshi sent a book this version cannot read (a row of no_dollars is not [price, count])",
        ),
    ]:
        venues.requests.clear()
        venues.books[PM_YES] = pm_book([("0.52", "100")])
        venues.kalshi_books[KALSHI_TICKER] = response
        r = sk.quote(EVENT, outcome="yes", side="buy", size=10)
        assert [s.venue for s in r.skipped] == ["kalshi"], response
        assert r.skipped[0].reason == "venue_unreachable"
        assert r.skipped[0].detail.startswith(detail), r.skipped[0].detail
        # One try: a 429 is not retried.
        assert len([req for req in venues.requests if req.url.host == "external-api.kalshi.com"]) == 1


def test_a_retired_venue_has_no_book_reader(sk: skewtape.Skewtape, api: MockAPI, venues: Venues) -> None:
    """kalshi_dflow was retired on 20 Nov 2026: a stored member of it is left
    out with the reason every venue without a reader gets."""
    ctx = golden("quote_context")
    ctx["members"][0]["venue"] = "kalshi_dflow"
    api.pages[CONTEXT_PATH] = [ctx]
    venues.books[PM_YES] = pm_book([("0.52", "100")])
    r = sk.quote(EVENT, outcome="yes", side="buy", size=10)
    assert [(s.venue, s.reason) for s in r.skipped] == [("kalshi_dflow", "venue_unreachable")]
    assert "no book reader for kalshi_dflow" in r.skipped[0].detail
    assert {req.url.host for req in venues.requests} == {"clob.polymarket.com"}


def test_a_masked_fee_is_never_compared_with_a_known_one(sk: skewtape.Skewtape, venues: Venues) -> None:
    venues.books[PM_YES] = pm_book([("0.50", "40"), ("0.60", "100")], min_size="1")
    asked: list[BookRequest] = []

    def kalshi(req: BookRequest, http: httpx.Client) -> Book:
        asked.append(req)
        return Book([Level(520_000, 100_000_000)])

    r = sk.quote(EVENT, outcome="yes", side="buy", size=100, book_readers={"kalshi": kalshi})
    assert asked == [BookRequest("kalshi", KALSHI_TICKER, "yes", "buy")]
    # Polymarket's fee is masked: its 0.50 before fees is never set against
    # Kalshi's 0.52 with its fee (0.07 x 0.52 x 0.48 x 100 = 1.7472). The
    # plan is Kalshi's; Polymarket is quoted alone, before fees.
    assert r.plan == "venue"
    assert [(leg.venue, leg.size_micro, leg.fee_micros) for leg in r.legs] == [("kalshi", 100_000_000, 1_747_200)]
    pm = {v.venue: v for v in r.venues}["polymarket"]
    assert (pm.fee_status, pm.size_micro, pm.fee_micros, pm.net_micros) == ("masked", 100_000_000, 0, 56_000_000)
    assert r.warnings == ["fee_unknown: polymarket (masked): its fee is unknown, so it is left out of the plan; venues shows it alone, before fees"]
    assert r.skipped == []


def test_with_both_fees_known_the_split(sk: skewtape.Skewtape, api: MockAPI, venues: Venues) -> None:
    # The context with Polymarket's fee row given (a sports row, 5%).
    ctx = golden("quote_context")
    fee = copy.deepcopy(ctx["members"][0]["fee"])
    fee.update({"venue": "polymarket", "category": "sports", "rounding": "down", "taker_params": {"rate_micros": 50_000, "round_step_micros": 10}})
    ctx["members"][1].update({"fee_status": "ok", "fee": fee, "fee_category": "sports"})
    api.pages[CONTEXT_PATH] = [ctx]
    venues.books[PM_YES] = pm_book([("0.50", "40"), ("0.60", "100")], min_size="1")

    def kalshi(req: BookRequest, http: httpx.Client) -> Book:
        return Book([Level(520_000, 100_000_000)])

    r = sk.quote(EVENT, outcome="yes", side="buy", size=100, book_readers={"kalshi": kalshi})
    # Polymarket's 40 at 0.50 nets 0.5125 a contract (fee 0.05 x 0.5 x 0.5),
    # below Kalshi's 0.537472: the split takes them, then Kalshi's 60.
    assert r.plan == "split"
    assert [(leg.venue, leg.size_micro, leg.fee_micros) for leg in r.legs] == [("kalshi", 60_000_000, 1_048_320), ("polymarket", 40_000_000, 500_000)]
    assert r.warnings == []


def test_an_unreachable_venue_is_named_and_none_reachable_raises(sk: skewtape.Skewtape, venues: Venues) -> None:
    venues.fail = httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known")
    with pytest.raises(skewtape.VenueUnreachableError) as err:
        sk.quote(EVENT, outcome="yes", side="buy", size=10)
    detail = err.value.detail
    assert detail == "kalshi (ConnectError: [Errno 8] nodename nor servname provided, or not known); polymarket (ConnectError: [Errno 8] nodename nor servname provided, or not known)"
    # One try per venue: nothing reads the book another way.
    assert len(venues.requests) == 2


def test_a_book_the_clob_refuses_is_unreachable(sk: skewtape.Skewtape, venues: Venues) -> None:
    def kalshi(req: BookRequest, http: httpx.Client) -> Book:
        return Book([Level(520_000, 100_000_000)])

    r = sk.quote(EVENT, outcome="yes", side="buy", size=10, book_readers={"kalshi": kalshi})
    assert [(s.venue, s.detail) for s in r.skipped] == [("polymarket", "clob.polymarket.com answered HTTP 404")]
    assert r.legs[0].venue == "kalshi"


def test_a_reader_says_why_it_cannot_read(sk: skewtape.Skewtape, venues: Venues) -> None:
    venues.books[PM_YES] = pm_book([("0.52", "100")])

    def kalshi(req: BookRequest, http: httpx.Client) -> Book:
        raise BookUnavailable("timed out after 10 s")

    r = sk.quote(EVENT, outcome="yes", side="buy", size=10, book_readers={"kalshi": kalshi})
    assert [(s.venue, s.detail) for s in r.skipped] == [("kalshi", "timed out after 10 s")]


def test_a_rule_mismatch_raises_unless_allowed(sk: skewtape.Skewtape, api: MockAPI, venues: Venues) -> None:
    ctx = golden("quote_context")
    ctx["resolution_equal"] = False
    api.pages[CONTEXT_PATH] = [ctx]
    venues.books[PM_YES] = pm_book([("0.52", "100")])
    with pytest.raises(skewtape.RuleMismatchError) as err:
        sk.quote(EVENT, outcome="yes", side="buy", size=10)
    assert err.value.detail == ctx["rule_note"]
    assert venues.requests == [], "no book is read for a refused quote"
    r = sk.quote(EVENT, outcome="yes", side="buy", size=10, allow_rule_mismatch=True)
    assert r.warnings[0] == "rule_mismatch: " + ctx["rule_note"]


def test_a_blocked_member_is_left_out_unread(sk: skewtape.Skewtape, api: MockAPI, venues: Venues) -> None:
    ctx = golden("quote_context")
    pm = ctx["members"][1]
    pm.update({"fee_status": "blocked", "tokens": [], "outcome_map": {}, "side_yes_label": None, "side_no_label": None})
    api.pages[CONTEXT_PATH] = [ctx]
    # Kalshi down too: no venue left, and the blocked one's book never read.
    venues.kalshi_books[KALSHI_TICKER] = httpx.Response(503)
    with pytest.raises(skewtape.VenueUnreachableError):
        sk.quote(EVENT, outcome="yes", side="buy", size=10)
    assert {req.url.host for req in venues.requests} == {"external-api.kalshi.com"}

    def kalshi(req: BookRequest, http: httpx.Client) -> Book:
        return Book([Level(520_000, 100_000_000)])

    r = sk.quote(EVENT, outcome="yes", side="buy", size=10, book_readers={"kalshi": kalshi})
    assert [(s.venue, s.reason) for s in r.skipped] == [("polymarket", "blocked")]


def test_a_blocked_member_is_never_read_even_with_tokens(sk: skewtape.Skewtape, api: MockAPI, venues: Venues) -> None:
    # A context that kept a blocked member's tokens (it should not) still
    # does not get that venue's book read.
    ctx = golden("quote_context")
    ctx["members"][1]["fee_status"] = "blocked"
    api.pages[CONTEXT_PATH] = [ctx]
    venues.books[PM_YES] = pm_book([("0.52", "100")])

    def kalshi(req: BookRequest, http: httpx.Client) -> Book:
        return Book([Level(520_000, 100_000_000)])

    r = sk.quote(EVENT, outcome="yes", side="buy", size=10, book_readers={"kalshi": kalshi})
    assert venues.requests == []
    assert [(s.venue, s.reason) for s in r.skipped] == [("polymarket", "blocked")]


def test_inputs_the_quote_refuses(sk: skewtape.Skewtape, venues: Venues) -> None:
    with pytest.raises(skewtape.InvalidQuoteInputError, match="'maybe' is not one of the event's: yes, no"):
        sk.quote(EVENT, outcome="maybe", side="buy", size=10)
    with pytest.raises(skewtape.InvalidQuoteInputError, match="more than six decimals"):
        sk.quote(EVENT, outcome="yes", side="buy", size="0.0000001")
    with pytest.raises(skewtape.InvalidQuoteInputError, match="neither buy nor sell"):
        sk.quote(EVENT, outcome="yes", side="hold", size=10)
    assert venues.requests == []


def test_the_context_alone(sk: skewtape.Skewtape, venues: Venues) -> None:
    ctx = sk.quote.context(EVENT)
    assert ctx.event_id == EVENT
    assert [m.venue for m in ctx.members] == ["kalshi", "polymarket"]
    assert [str(m.fee_status) for m in ctx.members] == ["ok", "masked"]


def test_the_readme_quote_runs(sk: skewtape.Skewtape, venues: Venues, capsys: pytest.CaptureFixture[str]) -> None:
    readme = PACKAGE / "README.md"
    block = next(b for b in re.findall(r"```python\n(.*?)\n```", readme.read_text(), re.S) if "sk.quote(" in b)
    venues.books[PM_YES] = pm_book([("0.52", "200")])
    venues.kalshi_books[KALSHI_TICKER] = httpx.Response(200, json=golden("kalshi/orderbook"))
    exec(compile(block, str(readme), "exec"), {"sk": sk})  # noqa: S102
    lines = capsys.readouterr().out.splitlines()
    # Kalshi's 28.50 (20 at 0.39 and 8.50 at 0.41 from the fixture's no
    # bids): 11.285 with a fee of 0.476991 on its levels, 0.412702 a contract.
    # Polymarket's fee is masked, so its 0.52 is left out of the plan.
    assert lines == [
        "venue 28500000 412702 [('kalshi', 28500000)]",
        "warning: fee_unknown: polymarket (masked): its fee is unknown, so it is left out of the plan; venues shows it alone, before fees",
        "warning: partial: the plan fills 28500000 of 100000000 micro-contracts on this side, without the venues whose fee is unknown",
    ]


def test_micros() -> None:
    assert micros("0.52") == 520_000
    assert micros("0.5200001") == 520_000
    assert micros("0.5200001", up=True) == 520_001
    assert micros(100) == 100_000_000
    with pytest.raises(ValueError):
        micros("abc")
