"""sk.stream: the live feed (GET /v1/feed, a WebSocket) as an iterator that
reconnects by itself (ADR-0013: the SDK handles reconnects).

    for msg in sk.stream(topics=["trades"], venues=["kalshi"]):
        if msg["op"] == "event" and msg["kind"] == "trade":
            ...

It yields the server's messages of interest as dicts: every `event` (the
feed's own `gap` notices included), `snapshot`, `resync`, and the `error`s
that leave the connection running (a topic a plan change took away, a
subscription replaced). It handles the rest:

- it sends the key, subscribes, and on a reconnect subscribes again with
  `resume_from` set to the last seq it yielded, so the feed replays what was
  missed with no gap and no duplicate; before it yielded any event, it
  resumes from the seq the first connection's `hello` gave, or the one a
  close reason or a `reconnect` notice gave (`resume_from=N`) on a
  connection whose subscription ran, so a quiet stream misses nothing
  either; `stream.resume_from` is that point, the value to keep;
- a `replay_limited` refusal is yielded, then waited out (the message names
  the wait) and the subscription sent again; refusals in a row count toward
  max_reconnects; `not_ready` is retried with the failure backoff;
- it reconnects on the codes the feed says to reconnect on (4000, 4009, 1001,
  1011, a dropped connection), at once on a `reconnect` notice, and after a
  wait that doubles from 1 s to 30 s, with jitter, when a connection fails;
- it drops a trade it already yielded, by `(venue, tx_hash, log_index)`, as
  the feed repeats trades across a reconnect, and in a `trades_batch` the
  fills already yielded; a `trade_withdrawn` is yielded, and its identity
  forgotten, so the same trade sent again after it arrives;
- a topic a plan change took away is yielded as its error and left out of
  the next connection's subscription, which keeps the other topics;
- it raises on what reconnecting cannot fix: a bad key (4001, `unauthorized`,
  `lookup_rate_limited`), a plan without the feed or the topic (4003,
  `plan_no_feed`, `topic_not_in_plan` on the first subscribe), the account's
  connection limit (4008, `connection_limit`; on a reconnect only after about
  two minutes, as a moved connection can still count for 90 seconds), a
  refused subscription (`venue_blocked`, `invalid_subscription`), and a
  message the server could not read (4400, 1009).

The key goes in the upgrade's X-API-Key header. The websockets library logs
each header and frame at DEBUG; the stream hands it the logger
"skewtape.stream.websocket", held at INFO, so the key never reaches a log.

It needs the websockets package: pip install "skewtape[stream]".
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import ssl
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from typing import Any

from .errors import (
    AuthenticationError,
    BlockedError,
    ConfigurationError,
    ForbiddenPlanError,
    InvalidRequestError,
    SkewtapeError,
)

FEED_PATH = "/v1/feed"

# Close codes that reconnecting cannot fix. Every other end reconnects: the
# codes the feed says to reconnect on (4000 its age limit or a lost
# registration, 4009 a slow reader, 1001 a restart, 1011 a server error) and
# a connection dropped without a close frame.
FATAL_CLOSES: dict[int, type[SkewtapeError]] = {
    4001: AuthenticationError,
    4003: ForbiddenPlanError,
    4008: ForbiddenPlanError,
    4029: AuthenticationError,
    4400: InvalidRequestError,
    1009: InvalidRequestError,
}

# Error codes that end the stream: the subscription cannot run as it is.
FATAL_ERRORS: dict[str, type[SkewtapeError]] = {
    "unauthorized": AuthenticationError,
    "lookup_rate_limited": AuthenticationError,
    "plan_no_feed": ForbiddenPlanError,
    "connection_limit": ForbiddenPlanError,
    "venue_blocked": BlockedError,
    "invalid_subscription": InvalidRequestError,
    "unknown_op": InvalidRequestError,
    "bad_message": InvalidRequestError,
}

# Error codes that end the stream when they answer a connection's first
# subscribe: nothing runs on it. topic_not_in_plan later is a topic a plan
# change took away, and the others go on.
FIRST_SUBSCRIBE_FATAL: dict[str, type[SkewtapeError]] = {
    "topic_not_in_plan": ForbiddenPlanError,
    "unknown_plan": ForbiddenPlanError,
    "unknown_topic": InvalidRequestError,
}

# Error codes after which the server closes the connection: reconnect.
RECONNECT_ERRORS = frozenset({"slow_consumer", "connection_expired", "internal"})

# The websockets library logs every handshake header, the X-API-Key one
# included, and every frame at DEBUG. Its connections get this logger, held
# at INFO, so the key stays out of the log whatever the root level.
WEBSOCKET_LOGGER = logging.getLogger("skewtape.stream.websocket")
WEBSOCKET_LOGGER.setLevel(logging.INFO)

CLOSE_TIMEOUT = 2.0
BACKOFF_FIRST = 1.0
BACKOFF_MAX = 30.0
# DEDUPE_TRADES is how many trade identities are remembered; a trade older
# than that many trades is not checked again.
DEDUPE_TRADES = 100_000
# LIMIT_RETRY is how long a reconnect refused for the connection limit is
# tried again: a connection that moved can count for 90 seconds.
LIMIT_RETRY = 120.0
# Unreadable frames are quoted up to this many characters.
QUOTE_MAX = 200

_IN_SECONDS = re.compile(r"in (\d+) seconds")
_RESUME_FROM = re.compile(r"resume_from=(\d+)")
_LOST_TOPIC = re.compile(r"^topic (\w+) needs")


def feed_url(base_url: str) -> str:
    """The feed's WebSocket URL for an API base URL: https to wss, http to ws."""
    if base_url.startswith("https://"):
        return "wss://" + base_url[len("https://") :].rstrip("/") + FEED_PATH
    if base_url.startswith("http://"):
        return "ws://" + base_url[len("http://") :].rstrip("/") + FEED_PATH
    raise ConfigurationError(f"base_url {base_url!r} is not http or https")


def tls_context() -> ssl.SSLContext:
    """The TLS context of a wss connection: the CA certificates the REST
    client (httpx) trusts, certifi's bundle, unless SSL_CERT_FILE or
    SSL_CERT_DIR names others, as httpx does. Python's own default can hold
    none: the python.org builds for macOS ship without CA certificates until
    their Install Certificates step runs, and the REST calls would work
    while the stream could not connect."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return ssl.create_default_context()
    try:
        import certifi
    except ImportError:  # pragma: no cover - httpx depends on certifi
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def _connect_websocket(url: str, headers: dict[str, str], open_timeout: float) -> Any:
    try:
        from websockets.sync.client import connect
    except ImportError as exc:  # pragma: no cover - the extra is installed in the tests
        raise ConfigurationError('sk.stream needs the websockets package: pip install "skewtape[stream]"') from exc
    # close() waits at most CLOSE_TIMEOUT for the server's close frame. The
    # threading client pings every 20 s and closes a connection whose pong
    # does not come (websockets 15 and later), so a dead one reconnects.
    return connect(
        url,
        additional_headers=headers,
        open_timeout=open_timeout,
        close_timeout=CLOSE_TIMEOUT,
        max_size=None,
        logger=WEBSOCKET_LOGGER,
        ssl=tls_context() if url.startswith("wss://") else None,
    )


class Stream:
    """One subscription to the live feed, across as many connections as it
    takes. Iterate it for the messages; close() ends it, a wait included.
    last_seq is the seq of the last event it yielded (or was given as
    resume_from); resume_from is where the stream would resume, the value to
    keep."""

    def __init__(
        self,
        *,
        url: str,
        api_key: str,
        user_agent: str,
        topics: list[str],
        venues: list[str] | None = None,
        markets: list[dict[str, str]] | None = None,
        events: list[str] | None = None,
        resume_from: int | None = None,
        max_reconnects: int | None = None,
        open_timeout: float = 10.0,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[], float] = random.random,
        connect: Callable[[str, dict[str, str], float], Any] = _connect_websocket,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not topics:
            raise ConfigurationError("sk.stream needs at least one topic")
        if max_reconnects is not None and max_reconnects < 0:
            raise ConfigurationError("max_reconnects must not be negative")
        self.url = url
        self._headers = {"X-API-Key": api_key, "User-Agent": user_agent}
        self._subscription: dict[str, Any] = {"op": "subscribe", "topics": list(topics)}
        if venues:
            self._subscription["venues"] = list(venues)
        if markets:
            self._subscription["markets"] = [dict(m) for m in markets]
        if events:
            self._subscription["events"] = list(events)
        self.last_seq: int | None = resume_from
        # _floor is where to resume when no event was yielded since: the
        # first hello's seq, raised by a close reason's or a resync's.
        self._floor: int | None = None
        self.max_reconnects = max_reconnects
        self._open_timeout = open_timeout
        # sleep None waits on _woken, which close() sets.
        self._sleep = sleep
        self._woken = threading.Event()
        self._jitter = jitter
        self._connect = connect
        self._clock = clock
        self._seen: OrderedDict[tuple[str, str, int], None] = OrderedDict()
        self._conn: Any = None
        self._closed = False
        self._failures = 0
        # _worked: a connection of this stream was subscribed once, so a
        # connection limit after it may be its own connection, still counted.
        self._worked = False
        self._limited_since: float | None = None
        self.hello: dict[str, Any] | None = None
        self.subscribed: dict[str, Any] | None = None

    def close(self) -> None:
        """End the stream: the connection closes, a wait ends, and iteration
        stops."""
        self._closed = True
        self._woken.set()
        conn = self._conn
        if conn is not None:
            conn.close()

    def __enter__(self) -> Stream:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __iter__(self) -> Iterator[dict[str, Any]]:
        while not self._closed:
            try:
                conn = self._connect(self.url, self._headers, self._open_timeout)
            except SkewtapeError:
                raise
            except Exception as exc:  # noqa: BLE001 - any other failure to open is a reason to try again
                if _cert_failed(exc):
                    # Retrying cannot fix a certificate this Python cannot
                    # verify: say so rather than reconnect without end.
                    raise ConfigurationError(
                        f"the live feed's TLS certificate could not be verified ({exc}); "
                        "set SSL_CERT_FILE to a CA bundle, or on macOS run the python.org Install Certificates step"
                    ) from exc
                status = _upgrade_status(exc)
                if status is not None and 400 <= status < 500 and status != 429:
                    raise ConfigurationError(f"the live feed refused the connection with HTTP {status}: check base_url and the key ({self.url})") from exc
                self._wait(exc)
                continue
            self._conn = conn
            if self._closed:  # close() ran during the handshake
                self._conn = None
                conn.close()
                return
            try:
                for msg in self._session():
                    if self._closed:
                        return
                    if msg.get("op") != "error":
                        # Data ends a run of failures; a refusal told to the
                        # caller (replay_limited) does not.
                        self._failures = 0
                    yield msg
            except _Stop:
                return
            except _Reconnect as exc:
                if not exc.at_once:
                    self._wait(exc.cause)
            finally:
                conn, self._conn = self._conn, None
                if conn is not None:
                    conn.close()

    def _pause(self, seconds: float) -> None:
        """Waits seconds, or less when close() runs."""
        if self._sleep is not None:
            self._sleep(seconds)
        else:
            self._woken.wait(seconds)

    def _wait(self, cause: BaseException | None) -> None:
        """Counts a failed connection and waits before the next, or raises when
        max_reconnects is spent."""
        self._failures += 1
        failures = self._failures
        if self.max_reconnects is not None and failures > self.max_reconnects:
            raise SkewtapeError(f"the live feed did not answer after {failures} tries: {cause}") from cause
        delay = min(BACKOFF_FIRST * 2 ** (failures - 1), BACKOFF_MAX)
        self._pause(delay * (0.5 + 0.5 * self._jitter()))

    @property
    def resume_from(self) -> int | None:
        """The seq to resume from: the last one yielded, or the stream's
        position before its first event or past a resync, the later of the
        two. Keep this one, not last_seq, to go on later with
        sk.stream(..., resume_from=stream.resume_from)."""
        known = [n for n in (self.last_seq, self._floor) if n is not None]
        return max(known) if known else None

    def _resume_from(self) -> int | None:
        return self.resume_from

    def _raise_floor(self, seq: int) -> None:
        if self._floor is None or seq > self._floor:
            self._floor = seq

    def _subscribe(self, subscribed: bool) -> None:
        msg = dict(self._subscription)
        resume = self._resume_from()
        if resume is not None:
            msg["resume_from"] = resume
        try:
            self._conn.send(json.dumps(msg))
        except Exception as exc:  # noqa: BLE001 - the server closed meanwhile: its close says what next
            self._closed_with(exc, subscribed)

    def _session(self) -> Iterator[dict[str, Any]]:
        """One connection: hello, subscribe, then the messages until it ends.
        Raises _Reconnect when the stream should go on over a new connection."""
        subscribed = False
        sent = False
        while True:
            try:
                raw = self._conn.recv()
            except Exception as exc:  # noqa: BLE001 - the library's closed and transport errors
                self._closed_with(exc, subscribed)
            if self._closed:
                # A frame read after close() is not handled: last_seq stays
                # the last event yielded.
                raise _Stop()
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError) as exc:
                raise SkewtapeError(f"the live feed sent a message this client cannot read: {str(raw)[:QUOTE_MAX]!r}") from exc
            op = msg.get("op")
            if op == "hello":
                self.hello = msg
                if not sent:
                    self._subscribe(subscribed)
                    sent = True
                # The first connection subscribes from now; a later one,
                # before any event, from this seq.
                seq = msg.get("seq")
                if self.last_seq is None and self._floor is None and isinstance(seq, int):
                    self._floor = seq
            elif op == "subscribed":
                subscribed = True
                self.subscribed = msg
                # A connection that works ends a run of failures.
                self._failures = 0
                self._worked = True
                self._limited_since = None
            elif op == "event":
                out = self._event(msg)
                if out is not None:
                    yield out
            elif op == "snapshot":
                yield msg
            elif op == "resync":
                # What came before head cannot be replayed: resume past it.
                head = msg.get("head")
                if isinstance(head, int):
                    self._raise_floor(head)
                yield msg
            elif op == "reconnect":
                # The notice's seq is this connection's position: trusted
                # only once its subscription ran, else it is the hello's
                # head, past events never delivered.
                resume = msg.get("resume_from")
                if subscribed and isinstance(resume, int):
                    self._raise_floor(resume)
                raise _Reconnect(at_once=True)
            elif op == "error":
                yield from self._error(msg, subscribed)

    def _event(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        seq = msg.get("seq")
        if isinstance(seq, int):
            if self.last_seq is not None and seq <= self.last_seq:
                return None
            self.last_seq = seq
        kind = msg.get("kind")
        payload = msg.get("payload")
        if not isinstance(payload, dict):
            return msg
        venue = msg.get("venue") or payload.get("venue") or ""
        if kind == "trade":
            key = _identity(venue, payload)
            if key is None:
                return msg
            if key in self._seen:
                return None
            self._remember(key)
        elif kind == "trades_batch":
            fills = payload.get("fills")
            if isinstance(fills, list):
                fresh = []
                for f in fills:
                    key = _identity(venue, f) if isinstance(f, dict) else None
                    if key is not None and key in self._seen:
                        continue
                    if key is not None:
                        self._remember(key)
                    fresh.append(f)
                if not fresh:
                    return None
                if len(fresh) != len(fills):
                    msg = dict(msg, payload=dict(payload, fills=fresh, count=len(fresh)))
        elif kind == "trade_withdrawn":
            key = _identity(venue, payload)
            if key is not None:
                self._seen.pop(key, None)
        return msg

    def _remember(self, key: tuple[str, str, int]) -> None:
        self._seen[key] = None
        if len(self._seen) > DEDUPE_TRADES:
            self._seen.popitem(last=False)

    def _error(self, msg: dict[str, Any], subscribed: bool) -> Iterator[dict[str, Any]]:
        code = msg.get("code") or ""
        text = msg.get("message") or code
        if code == "connection_limit" and self._limit_retry():
            raise _Reconnect(at_once=False, cause=SkewtapeError(text, code=code))
        if code in FATAL_ERRORS or (code in FIRST_SUBSCRIBE_FATAL and not subscribed):
            cls = FATAL_ERRORS.get(code) or FIRST_SUBSCRIBE_FATAL[code]
            raise cls(text, code=code, docs_url=msg.get("docs_url"), upgrade_url=msg.get("upgrade_url"))
        if code == "replay_limited":
            # Told before the wait, which can last most of an hour: the
            # message names it. Refusals in a row count toward max_reconnects.
            yield msg
            self._failures += 1
            if self.max_reconnects is not None and self._failures > self.max_reconnects:
                raise SkewtapeError(f"the live feed refused {self._failures} replays in a row: {text}", code=code)
            wait = _IN_SECONDS.search(text)
            self._pause(float(wait.group(1)) if wait else BACKOFF_FIRST)
            if self._closed:
                raise _Stop()
            self._subscribe(subscribed)
            return
        if code == "not_ready":
            # No wait is named: the failure backoff, with jitter, so a new
            # instance's clients do not come back in lockstep.
            self._wait(SkewtapeError(text, code=code))
            if self._closed:
                raise _Stop()
            self._subscribe(subscribed)
            return
        if code == "topic_not_in_plan":
            # The server dropped the topic and kept the others: the next
            # connection subscribes without it.
            lost = _LOST_TOPIC.search(text)
            topics = self._subscription["topics"]
            if lost and lost.group(1) in topics and len(topics) > 1:
                self._subscription["topics"] = [t for t in topics if t != lost.group(1)]
        if code in RECONNECT_ERRORS:
            raise _Reconnect(at_once=False, cause=SkewtapeError(text, code=code))
        # superseded, a topic a plan change took away, and codes this version
        # does not know: the connection goes on, and the caller is told.
        yield msg

    def _limit_retry(self) -> bool:
        """Whether a connection limit is tried again: on a reconnect, for
        LIMIT_RETRY after the first refusal, as the stream's own connection
        that moved can still count."""
        if not self._worked:
            return False
        now = self._clock()
        if self._limited_since is None:
            self._limited_since = now
        return now - self._limited_since < LIMIT_RETRY

    def _closed_with(self, exc: BaseException, subscribed: bool) -> None:
        if self._closed:
            raise _Stop() from exc
        code = _close_code(exc)
        reason = _close_reason(exc)
        # A close reason's seq is this connection's position: trusted only
        # once its subscription ran (a refused or unread subscribe leaves it
        # at the hello's head, past events never delivered).
        resume = _RESUME_FROM.search(reason)
        if resume and subscribed:
            self._raise_floor(int(resume.group(1)))
        if code == 4008 and self._limit_retry():
            raise _Reconnect(at_once=False, cause=exc)
        if code in FATAL_CLOSES:
            raise FATAL_CLOSES[code](f"the live feed closed the connection ({code}): {reason}", code=str(code)) from exc
        # Any other end, the codes the feed says to reconnect on included.
        raise _Reconnect(at_once=False, cause=exc)


class _Reconnect(Exception):
    def __init__(self, *, at_once: bool, cause: BaseException | None = None):
        super().__init__("reconnect")
        self.at_once = at_once
        self.cause = cause


class _Stop(Exception):
    pass


def _identity(venue: str, row: dict[str, Any]) -> tuple[str, str, int] | None:
    tx, index = row.get("tx_hash"), row.get("log_index")
    if not isinstance(tx, str) or not isinstance(index, int):
        return None
    return (row.get("venue") or venue, tx.lower(), index)


def _cert_failed(exc: BaseException) -> bool:
    """Whether opening the connection failed on certificate verification,
    raised as is or wrapped."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return False


def _upgrade_status(exc: BaseException) -> int | None:
    """The HTTP status of a refused upgrade (websockets' InvalidStatus), or
    None for any other failure."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _close_code(exc: BaseException) -> int | None:
    rcvd = getattr(exc, "rcvd", None)
    return getattr(rcvd, "code", None)


def _close_reason(exc: BaseException) -> str:
    rcvd = getattr(exc, "rcvd", None)
    return getattr(rcvd, "reason", "") or str(exc)
