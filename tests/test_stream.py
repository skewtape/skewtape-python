"""sk.stream against a scripted feed server: each connection runs one step of
the script, the server's messages as docs/public/feed.md gives them."""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from websockets.sync.server import ServerConnection, serve

import skewtape
from skewtape.stream import Stream, feed_url

Step = Callable[[ServerConnection, "Feed"], None]


class Feed:
    """A WebSocket server that runs script[i] on its i-th connection (the
    last step again past the end) and keeps what each connection sent."""

    def __init__(self, script: list[Step]):
        self.script = script
        self.connections = 0
        self.received: list[list[dict[str, Any]]] = []
        self.headers: list[dict[str, str]] = []
        self._server = serve(self._handle, "127.0.0.1", 0)
        self.port = self._server.socket.getsockname()[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v1/feed"

    def _handle(self, ws: ServerConnection) -> None:
        i = self.connections
        self.connections += 1
        self.received.append([])
        self.headers.append({k: v for k, v in ws.request.headers.raw_items()})
        self.script[min(i, len(self.script) - 1)](ws, self)

    def recv(self, ws: ServerConnection) -> dict[str, Any]:
        msg = json.loads(ws.recv())
        self.received[-1].append(msg)
        return msg

    def stop(self) -> None:
        self._server.shutdown()


def hello(ws: ServerConnection) -> None:
    ws.send(json.dumps({"op": "hello", "connection_id": "c", "plan": "builder", "seq": 0}))


def event(seq: int, kind: str, payload: dict[str, Any], venue: str = "limitless", topic: str = "trades") -> str:
    return json.dumps({"op": "event", "seq": seq, "topic": topic, "kind": kind, "venue": venue, "market_id": "m1", "at": "2026-11-15T12:00:00Z", "payload": payload})


def fill(tx: str, index: int) -> dict[str, Any]:
    return {"venue": "limitless", "market_id": "m1", "tx_hash": tx, "log_index": index, "price": 0.5}


@pytest.fixture
def run_feed():
    feeds: list[Feed] = []

    def start(script: list[Step]) -> Feed:
        f = Feed(script)
        feeds.append(f)
        return f

    yield start
    for f in feeds:
        f.stop()


def stream_on(feed: Feed, sleeps: list[float], **kw: Any) -> Stream:
    return Stream(url=feed.url, api_key="st_live_test", user_agent="skewtape-python/test", topics=["trades"], sleep=sleeps.append, jitter=lambda: 1.0, **kw)


def test_stream_dedupes_trades_and_resumes_after_a_reconnect(run_feed) -> None:
    def first(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.send(json.dumps({"op": "subscribed", "topics": ["trades"]}))
        ws.send(event(10, "trade", fill("0xA", 1)))
        ws.send(event(11, "trade", fill("0xa", 1)))  # the same trade again, the hash in another case
        ws.send(event(12, "trades_batch", {"venue": "limitless", "count": 2, "fills": [fill("0xA", 1), fill("0xB", 2)]}))
        ws.send(event(13, "trade_withdrawn", {"venue": "limitless", "market_id": "m1", "tx_hash": "0xB", "log_index": 2, "reason": "reorg"}))
        ws.send(event(14, "trade", fill("0xB", 2)))  # sent again after its withdrawal
        ws.close(4000, "the connection reached its age limit")

    def second(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.send(json.dumps({"op": "subscribed", "topics": ["trades"]}))
        ws.send(event(14, "trade", fill("0xB", 2)))  # a replay that overlaps
        ws.send(event(15, "market_new", {"venue": "limitless", "market_id": "m2"}, topic="markets"))
        ws.close(4001, "the API key was revoked")

    feed = run_feed([first, second])
    sleeps: list[float] = []
    got: list[dict[str, Any]] = []
    with pytest.raises(skewtape.AuthenticationError) as info:
        for msg in stream_on(feed, sleeps):
            got.append(msg)
    assert "4001" in str(info.value)
    assert [m["seq"] for m in got] == [10, 12, 13, 14, 15], "the duplicate and the replayed seq are dropped"
    assert [f["tx_hash"] for f in got[1]["payload"]["fills"]] == ["0xB"], "the batch keeps the fill not yet yielded"
    assert got[1]["payload"]["count"] == 1
    assert got[2]["kind"] == "trade_withdrawn"
    assert feed.received[0][0] == {"op": "subscribe", "topics": ["trades"]}
    assert feed.received[1][0] == {"op": "subscribe", "topics": ["trades"], "resume_from": 14}, "resumes from the last seq yielded"
    assert feed.headers[0]["X-API-Key"] == "st_live_test"
    assert sleeps == [1.0], "one wait before the reconnect"


def test_a_reconnect_notice_reconnects_at_once(run_feed) -> None:
    def first(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.send(json.dumps({"op": "subscribed", "topics": ["trades"]}))  # the notice's seq is trusted once subscribed
        ws.send(event(5, "trade", fill("0xC", 0)))
        ws.send(json.dumps({"op": "reconnect", "in_seconds": 240, "resume_from": 7}))
        try:
            ws.recv()  # the client leaves
        except Exception:  # noqa: BLE001
            pass

    def second(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.send(event(8, "trade", fill("0xD", 0)))
        ws.close(4003, "the account moved to the free plan")

    feed = run_feed([first, second])
    sleeps: list[float] = []
    got = []
    with pytest.raises(skewtape.ForbiddenPlanError):
        for msg in stream_on(feed, sleeps, markets=[{"venue": "limitless", "market_id": "m1"}], resume_from=3):
            got.append(msg["seq"])
    assert got == [5, 8]
    assert feed.received[0][0]["resume_from"] == 3, "the resume_from it was given"
    assert feed.received[0][0]["markets"] == [{"venue": "limitless", "market_id": "m1"}]
    assert feed.received[1][0]["resume_from"] == 7, "the notice's resume_from"
    assert sleeps == [], "a reconnect notice waits for nothing"


def test_errors_that_end_the_stream_and_errors_that_do_not(run_feed) -> None:
    def refuse(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.send(json.dumps({"op": "error", "code": "topic_not_in_plan", "message": "The event_spread topic needs the pro plan.", "upgrade_url": "https://www.skewtape.com/#pricing"}))

    feed = run_feed([refuse])
    with pytest.raises(skewtape.ForbiddenPlanError) as info:
        list(stream_on(feed, []))
    assert info.value.code == "topic_not_in_plan"
    assert info.value.upgrade_url == "https://www.skewtape.com/#pricing"

    def not_ready(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.send(json.dumps({"op": "error", "code": "not_ready", "message": "the server is still starting"}))
        f.recv(ws)
        ws.send(json.dumps({"op": "subscribed", "topics": ["trades"]}))
        ws.send(json.dumps({"op": "error", "code": "superseded", "message": "subscribe replaced"}))
        ws.send(json.dumps({"op": "error", "code": "topic_not_in_plan", "message": "event_spread stops: your plan changed"}))
        ws.send(event(3, "trade", fill("0xE", 0)))
        ws.close(4003, "the account moved to the free plan")

    feed = run_feed([not_ready])
    sleeps: list[float] = []
    got = []
    with pytest.raises(skewtape.ForbiddenPlanError):
        for msg in stream_on(feed, sleeps):
            got.append(msg)
    assert [m["op"] for m in got] == ["error", "error", "event"], "superseded and a topic taken away mid-connection are told, not raised"
    assert len(feed.received[0]) == 2, "subscribed again after not_ready"
    assert sleeps == [1.0]


def test_failed_connections_back_off_up_to_max_reconnects() -> None:
    sleeps: list[float] = []
    stream = Stream(url="ws://127.0.0.1:9/v1/feed", api_key="k", user_agent="t", topics=["trades"], max_reconnects=3, sleep=sleeps.append, jitter=lambda: 0.0, open_timeout=1)
    with pytest.raises(skewtape.SkewtapeError, match="did not answer after 4 tries"):
        list(stream)
    assert sleeps == [0.5, 1.0, 2.0], "doubling from 1 s, with the jitter taking up to half off"


def test_close_ends_the_iteration(run_feed) -> None:
    def forever(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        for seq in range(1, 1000):
            ws.send(event(seq, "trade", fill(f"0x{seq:x}", 0)))

    feed = run_feed([forever])
    stream = stream_on(feed, [])
    seen = 0
    for _ in stream:
        seen += 1
        if seen == 3:
            stream.close()
    assert seen == 3, "nothing is yielded after close(), the frames already read included"
    assert stream.last_seq == 3
    assert feed.connections == 1, "no reconnect after close"


def test_sk_stream_builds_the_feed_url_and_sends_the_key() -> None:
    sk = skewtape.Skewtape(api_key="st_live_key", base_url="https://api.example.test/")
    s = sk.stream(["trades", "markets"], venues=["kalshi"])
    assert s.url == "wss://api.example.test/v1/feed"
    assert s._headers["X-API-Key"] == "st_live_key"
    assert s._subscription == {"op": "subscribe", "topics": ["trades", "markets"], "venues": ["kalshi"]}
    assert feed_url("http://localhost:8080") == "ws://localhost:8080/v1/feed"
    with pytest.raises(skewtape.ConfigurationError):
        feed_url("ftp://x")
    with pytest.raises(skewtape.ConfigurationError):
        sk.stream([])
    sk.close()


def hello_at(ws: ServerConnection, seq: int) -> None:
    ws.send(json.dumps({"op": "hello", "connection_id": "c", "plan": "builder", "seq": seq}))


def subscribed(ws: ServerConnection) -> None:
    ws.send(json.dumps({"op": "subscribed", "topics": ["trades"]}))


def test_a_stream_with_no_event_yet_resumes_from_hello_or_the_close_reason(run_feed) -> None:
    """B1 of #112's review: before any event is yielded, a reconnect resumes
    from the first hello's seq, or from a close reason's resume_from (1001 in
    a deploy, 4009), never from nothing."""

    def deploy(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 100)
        f.recv(ws)
        subscribed(ws)
        ws.close(1001, "server restarting; resume_from=104")

    def dropped(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 120)
        f.recv(ws)
        subscribed(ws)
        ws.close(1011, "internal error")

    def slow(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 130)
        f.recv(ws)
        subscribed(ws)
        ws.send(event(131, "trade", fill("0xF", 0)))
        ws.close(4009, "slow consumer; resume_from=133")

    def last(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 140)
        f.recv(ws)
        ws.close(4001, "the API key was revoked")

    feed = run_feed([deploy, dropped, slow, last])
    sleeps: list[float] = []
    got = []
    with pytest.raises(skewtape.AuthenticationError):
        for msg in stream_on(feed, sleeps):
            got.append(msg["seq"])
    assert got == [131]
    assert "resume_from" not in feed.received[0][0], "the first connection subscribes from now"
    assert feed.received[1][0]["resume_from"] == 104, "the 1001 reason's seq, past the first hello's 100"
    assert feed.received[2][0]["resume_from"] == 104, "a close with no seq keeps the floor, not the new hello's 120"
    assert feed.received[3][0]["resume_from"] == 133, "the 4009 reason's seq, past the last event"


def test_a_quiet_stream_resumes_from_the_first_hello(run_feed) -> None:
    def first(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 100)
        f.recv(ws)
        subscribed(ws)
        ws.close(1011, "internal error")

    def second(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 150)
        f.recv(ws)
        ws.close(4001, "revoked")

    feed = run_feed([first, second])
    with pytest.raises(skewtape.AuthenticationError):
        list(stream_on(feed, []))
    assert feed.received[1][0]["resume_from"] == 100


def test_a_resync_moves_the_resume_point_past_its_head(run_feed) -> None:
    def first(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 9000)
        f.recv(ws)
        ws.send(json.dumps({"op": "resync", "floor": 5000, "head": 9000}))
        subscribed(ws)
        ws.close(1001, "server restarting")

    def second(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 9100)
        f.recv(ws)
        ws.close(4001, "revoked")

    feed = run_feed([first, second])
    with pytest.raises(skewtape.AuthenticationError):
        list(stream_on(feed, [], resume_from=10))
    assert feed.received[0][0]["resume_from"] == 10
    assert feed.received[1][0]["resume_from"] == 9000, "past the resync's head, not the old seq again"


def test_1009_raises(run_feed) -> None:
    def big(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.close(1009, "message too big")

    feed = run_feed([big])
    with pytest.raises(skewtape.InvalidRequestError, match="1009"):
        list(stream_on(feed, []))
    assert feed.connections == 1


def test_a_connection_that_worked_resets_the_backoff(run_feed) -> None:
    """S2: a quiet connection that subscribed and later ended is no failure:
    each deploy waits the first delay, and max_reconnects counts failures in
    a row only."""

    def quiet(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        subscribed(ws)
        ws.close(1001, "server restarting")

    def last(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.close(4001, "revoked")

    feed = run_feed([quiet, quiet, quiet, quiet, last])
    sleeps: list[float] = []
    with pytest.raises(skewtape.AuthenticationError):
        list(stream_on(feed, sleeps, max_reconnects=1))
    assert sleeps == [1.0, 1.0, 1.0, 1.0]


def test_the_connection_limit_on_a_reconnect_is_tried_again(run_feed) -> None:
    """S3: after a move, the stream's old connection can count for 90 s, so
    a reconnect refused for the limit tries again for two minutes; on the
    first connection, or past the two minutes, it raises."""

    def worked(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        subscribed(ws)
        ws.close(1001, "server restarting")

    def limited(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.send(json.dumps({"op": "error", "code": "connection_limit", "message": "connection limit reached: 3 of 3 in use"}))
        ws.close(4008, "connection limit reached: 3 of 3 in use")

    def back(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        subscribed(ws)
        ws.send(event(1, "trade", fill("0x1", 0)))
        ws.close(4001, "revoked")

    feed = run_feed([worked, limited, limited, back])
    sleeps: list[float] = []
    got = []
    with pytest.raises(skewtape.AuthenticationError):
        for msg in stream_on(feed, sleeps, clock=lambda: 0.0):
            got.append(msg["seq"])
    assert got == [1]
    assert feed.connections == 4

    feed = run_feed([limited])
    with pytest.raises(skewtape.ForbiddenPlanError):
        list(stream_on(feed, []))
    assert feed.connections == 1, "the first connection's limit raises at once"

    now = [0.0]

    def clock() -> float:
        now[0] += 61.0
        return now[0]

    feed = run_feed([worked, limited])
    with pytest.raises(skewtape.ForbiddenPlanError):
        list(stream_on(feed, [], clock=clock))
    assert feed.connections == 4, "tried again within the two minutes, then raised"


def test_a_subscribe_on_a_closed_connection_reconnects(run_feed) -> None:
    """S6: the server closes during a replay_limited wait; the subscribe
    that follows fails, and the stream reconnects rather than raise a
    websockets error."""
    closed = threading.Event()

    def limited(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.send(json.dumps({"op": "error", "code": "replay_limited", "message": "too many replays; again in 5 seconds"}))
        ws.close(1001, "server restarting")
        closed.set()

    def last(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.close(4001, "revoked")

    def sleep(seconds: float) -> None:
        closed.wait(5)
        time.sleep(0.2)  # the close frame reaches the client

    feed = run_feed([limited, last])
    stream = Stream(url=feed.url, api_key="k", user_agent="t", topics=["trades"], sleep=sleep, jitter=lambda: 1.0)
    with pytest.raises(skewtape.AuthenticationError):
        list(stream)
    assert feed.connections == 2


def test_a_topic_the_plan_took_away_is_left_out_of_the_next_subscription(run_feed) -> None:
    """N3: the server drops the topic and keeps the others; the next
    connection subscribes without it, so its first subscribe is not refused."""

    def first(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        subscribed(ws)
        ws.send(json.dumps({"op": "error", "code": "topic_not_in_plan", "message": "topic event_spread needs the Pro plan or above; this key is on Builder; the subscription keeps its other topics"}))
        ws.close(1001, "server restarting")

    def second(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        ws.close(4001, "revoked")

    feed = run_feed([first, second])
    got = []
    stream = Stream(url=feed.url, api_key="k", user_agent="t", topics=["trades", "event_spread"], sleep=lambda s: None, jitter=lambda: 1.0)
    with pytest.raises(skewtape.AuthenticationError):
        for msg in stream:
            got.append(msg)
    assert got[0]["code"] == "topic_not_in_plan"
    assert feed.received[0][0]["topics"] == ["trades", "event_spread"]
    assert feed.received[1][0]["topics"] == ["trades"]


def test_close_during_the_handshake_ends_the_stream() -> None:
    """N1: close() from another thread while a connection opens: the new
    connection is closed and nothing streams."""

    class Conn:
        closed = False

        def close(self) -> None:
            self.closed = True

    conn = Conn()
    stream: Stream

    def connect(url: str, headers: dict[str, str], timeout: float) -> Any:
        stream.close()
        return conn

    stream = Stream(url="ws://x/v1/feed", api_key="k", user_agent="t", topics=["trades"], connect=connect)
    assert list(stream) == []
    assert conn.closed


def test_close_ends_a_wait_at_once() -> None:
    """N4: close() during a backoff ends it at once, not when the wait is
    over."""
    calls = threading.Event()
    tries = [0]

    def connect(url: str, headers: dict[str, str], timeout: float) -> Any:
        tries[0] += 1
        if tries[0] == 4:
            calls.set()  # the next wait is 4 to 8 s
        raise OSError("refused")

    stream = Stream(url="ws://x/v1/feed", api_key="k", user_agent="t", topics=["trades"], connect=connect, jitter=lambda: 1.0)
    done = threading.Event()
    t = threading.Thread(target=lambda: (list(stream), done.set()), daemon=True)
    started = time.monotonic()
    t.start()
    assert calls.wait(30)
    stream.close()
    assert done.wait(2), "close() ended the 8 s wait"
    assert time.monotonic() - started < 1.0 + 2.0 + 4.0 + 2.0


def test_the_key_stays_out_of_a_debug_log(run_feed, caplog) -> None:
    """B2 of #112's review: under DEBUG logging, websockets would log the
    upgrade's X-API-Key header and each frame; the stream's own logger, at
    INFO, keeps them out."""

    def step(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        subscribed(ws)
        ws.send(event(1, "trade", fill("0x1", 0)))
        ws.close(4001, "revoked")

    feed = run_feed([step])
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="websockets")
    with pytest.raises(skewtape.AuthenticationError):
        list(stream_on(feed, []))
    assert feed.headers[0]["X-API-Key"] == "st_live_test"
    # The test's own server (websockets.server) logs what it receives; every
    # other record is the client's.
    client = [r for r in caplog.records if r.name != "websockets.server"]
    assert not [r.getMessage() for r in client if "st_live_test" in r.getMessage()]
    assert any(r.name == "websockets.server" and "st_live_test" in r.getMessage() for r in caplog.records), "the log is at DEBUG"


def refuse_replays(ws: ServerConnection, f: Feed, wait: int = 300) -> None:
    ws.send(json.dumps({"op": "error", "code": "replay_limited", "message": f"too many replays for this account, across its keys: 6 a minute and 36 an hour on its plan. Resume less often; subscribe without resume_from to go on from now, or with it again in {wait} seconds"}))


def test_a_seq_from_a_connection_whose_subscription_never_ran_is_not_trusted(run_feed) -> None:
    """B1 of #112's round 2 review: a connection whose subscribe was refused
    (replay_limited) sits at its hello's head; a deploy's close reason or a
    reconnect notice there names that head, not what the client holds. The
    next subscribe still resumes from the last event yielded."""

    def first(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 100)
        f.recv(ws)
        subscribed(ws)
        ws.send(event(101, "trade", fill("0x65", 0)))
        ws.close(1001, "server restarting; resume_from=101")

    def refused_then_deploy(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 200)
        f.recv(ws)
        refuse_replays(ws, f)
        ws.close(1001, "server restarting; resume_from=200")

    def refused_then_notice(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 250)
        f.recv(ws)
        refuse_replays(ws, f)
        ws.send(json.dumps({"op": "reconnect", "in_seconds": 240, "resume_from": 250}))
        try:
            while True:
                ws.recv()
        except Exception:  # noqa: BLE001 - the client leaves
            pass

    def last(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 300)
        f.recv(ws)
        ws.close(4001, "revoked")

    feed = run_feed([first, refused_then_deploy, refused_then_notice, last])
    sleeps: list[float] = []
    got = []
    stream = stream_on(feed, sleeps)
    with pytest.raises(skewtape.AuthenticationError):
        for msg in stream:
            got.append(msg)
    assert [m.get("seq") or m.get("code") for m in got] == [101, "replay_limited", "replay_limited"], "each refusal is told"
    assert feed.received[1][0]["resume_from"] == 101
    assert feed.received[2][0]["resume_from"] == 101, "not the refused connection's 200"
    assert feed.received[3][0]["resume_from"] == 101, "not the notice's 250 on a connection never subscribed"
    assert stream.resume_from == 101
    assert 300.0 in sleeps, "the wait the refusal names"


def test_replay_limited_refusals_in_a_row_count_toward_max_reconnects(run_feed) -> None:
    """S1: a refusal is told before its wait, and refusals in a row are
    bounded by max_reconnects rather than waited out without end."""

    def refusing(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        f.recv(ws)
        refuse_replays(ws, f, 5)
        f.recv(ws)
        refuse_replays(ws, f, 5)
        try:
            # A stream that waited a third time would subscribe again, and
            # end here.
            f.recv(ws)
            ws.close(4001, "revoked")
        except Exception:  # noqa: BLE001 - the client left, as it should
            pass

    feed = run_feed([refusing])
    sleeps: list[float] = []
    got = []
    with pytest.raises(skewtape.SkewtapeError, match="refused 2 replays in a row"):
        for msg in stream_on(feed, sleeps, resume_from=10, max_reconnects=1):
            got.append(msg["code"])
    assert got == ["replay_limited", "replay_limited"]
    assert sleeps == [5.0]


def test_resume_from_is_the_point_to_keep(run_feed) -> None:
    """N1: before the first event the resume point is the first hello's
    seq, after events the last one, past a resync its head; last_seq stays
    the last event's seq only."""
    seen: list[tuple[int | None, int | None]] = []

    def step(ws: ServerConnection, f: Feed) -> None:
        hello_at(ws, 40)
        f.recv(ws)
        subscribed(ws)
        ws.send(json.dumps({"op": "snapshot", "event_id": "e"}))
        ws.send(event(41, "trade", fill("0x29", 0)))
        ws.send(json.dumps({"op": "resync", "floor": 60, "head": 90}))
        ws.close(4001, "revoked")

    feed = run_feed([step])
    stream = stream_on(feed, [])
    with pytest.raises(skewtape.AuthenticationError):
        for _ in stream:
            seen.append((stream.last_seq, stream.resume_from))
    assert seen == [(None, 40), (41, 41), (41, 90)]


def test_not_ready_backs_off(run_feed) -> None:
    """N3: not_ready names no wait, so the failure backoff applies, with
    jitter, growing while it lasts."""

    def step(ws: ServerConnection, f: Feed) -> None:
        hello(ws)
        for _ in range(3):
            f.recv(ws)
            ws.send(json.dumps({"op": "error", "code": "not_ready", "message": "the server is still starting"}))
        f.recv(ws)
        ws.close(4001, "revoked")

    feed = run_feed([step])
    sleeps: list[float] = []
    with pytest.raises(skewtape.AuthenticationError):
        list(stream_on(feed, sleeps))
    assert sleeps == [1.0, 2.0, 4.0]


def test_unknown_plan_or_topic_on_a_first_subscribe_ends_the_stream(run_feed) -> None:
    """N4: nothing runs on a connection whose first subscribe is refused for
    an unknown plan or topic, so the stream ends rather than read nothing."""
    for code, cls in (("unknown_topic", skewtape.InvalidRequestError), ("unknown_plan", skewtape.ForbiddenPlanError)):

        def step(ws: ServerConnection, f: Feed, code: str = code) -> None:
            hello(ws)
            f.recv(ws)
            ws.send(json.dumps({"op": "error", "code": code, "message": "not known"}))
            # A stream that read on would end here, on another error.
            time.sleep(0.3)
            ws.close(4001, "revoked")

        feed = run_feed([step])
        with pytest.raises(cls):
            list(stream_on(feed, []))
        assert feed.connections == 1


def test_a_refused_upgrade_raises(run_feed) -> None:
    """N5: a 4xx at the upgrade (a wrong base_url, a proxy) is not retried
    forever: the stream raises ConfigurationError; 429 is retried."""
    import http

    def refuse(connection: Any, request: Any) -> Any:
        return connection.respond(http.HTTPStatus.NOT_FOUND, "not here\n")

    server = serve(lambda ws: None, "127.0.0.1", 0, process_request=refuse)
    port = server.socket.getsockname()[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        sleeps: list[float] = []
        stream = Stream(url=f"ws://127.0.0.1:{port}/v1/feed", api_key="k", user_agent="t", topics=["trades"], sleep=sleeps.append, jitter=lambda: 1.0)
        with pytest.raises(skewtape.ConfigurationError, match="HTTP 404"):
            list(stream)
        assert sleeps == [], "no retry"
    finally:
        server.shutdown()


def test_wss_verifies_with_the_rest_clients_ca_bundle(tmp_path, monkeypatch) -> None:
    """A wss connection trusts certifi's bundle, as httpx does for the REST
    calls, so it connects where Python's own default holds no CA (the
    python.org builds for macOS); SSL_CERT_FILE names other CAs."""
    import certifi

    from skewtape.stream import tls_context

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    ctx = tls_context()
    want = ssl.create_default_context(cafile=certifi.where()).cert_store_stats()["x509_ca"]
    assert want > 100
    assert ctx.cert_store_stats()["x509_ca"] == want, "certifi's CAs, whatever Python's default holds"

    cert, _ = _self_signed(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    assert tls_context().cert_store_stats()["x509_ca"] == 1, "the CA SSL_CERT_FILE names, alone"


def _self_signed(tmp_path: Any) -> tuple[Any, Any]:
    """A self-signed CA certificate and key for 127.0.0.1, as PEM files."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "skewtape test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_path, key_path


def test_a_certificate_that_cannot_be_verified_raises_at_once(tmp_path, monkeypatch) -> None:
    """A wss server whose certificate this Python cannot verify is not
    retried without end in silence: the stream raises ConfigurationError at
    once, naming the fix."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    cert, key = _self_signed(tmp_path)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)
    server = serve(lambda ws: ws.close(), "127.0.0.1", 0, ssl=server_ctx)
    port = server.socket.getsockname()[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        sleeps: list[float] = []
        stream = Stream(url=f"wss://127.0.0.1:{port}/v1/feed", api_key="k", user_agent="t", topics=["trades"], sleep=sleeps.append, jitter=lambda: 1.0)
        with pytest.raises(skewtape.ConfigurationError, match="could not be verified"):
            list(stream)
        assert sleeps == [], "no retry"
    finally:
        server.shutdown()


def test_the_stream_connects_with_the_bundle_it_trusts(tmp_path, monkeypatch) -> None:
    """The wss connection itself uses tls_context: with certifi's bundle
    pointed at a local CA, the stream connects to a server that CA signed
    (and reads its hello, then its 4001), where Python's default would not."""
    import certifi

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    cert, key = _self_signed(tmp_path)
    monkeypatch.setattr(certifi, "where", lambda: str(cert))
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)

    def step(ws: ServerConnection) -> None:
        hello(ws)
        ws.recv()
        ws.close(4001, "revoked")

    server = serve(step, "127.0.0.1", 0, ssl=server_ctx)
    port = server.socket.getsockname()[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        stream = Stream(url=f"wss://127.0.0.1:{port}/v1/feed", api_key="k", user_agent="t", topics=["trades"], sleep=lambda s: None, jitter=lambda: 1.0)
        with pytest.raises(skewtape.AuthenticationError):
            list(stream)
        assert stream.hello is not None, "the TLS handshake passed and the feed said hello"
    finally:
        server.shutdown()
