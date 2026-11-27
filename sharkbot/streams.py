"""sharkbot.streams — WebSocket-first market/account layer (separate process).

Design (review-round constraints):
  * NEVER part of the trading loop; run alone:  python -m sharkbot.streams
  * Read-only: no order placement/cancellation, no settings changes.
  * WebSocket is preferred for prices and (when available) private account
    streams; REST stays the source of truth for reconciliation (realizedProfit,
    wallet snapshot) and the fallback whenever a stream is unavailable.
  * One writer per file: the fill store is only written by upsert_fills()
    (idempotent, dedupe by order id); wallet ticks are only appended here;
    gap/gap records are append-only JSONL files.
  * Reconnect with exponential backoff + jitter; stale-feed detection; REST
    backfill after every reconnect; sequence/timestamp gap detection.
"""
from __future__ import annotations

import json
import logging
import os
import random
import sys
import threading
import time
from collections import Counter
from pathlib import Path

LOGGER = logging.getLogger("sharkbot.streams")

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATE = ROOT / "state"

PUBLIC_URL = "https://fawss.sharkexchange.in/"
PRIVATE_URL = "https://fawss-uds.sharkexchange.in/auth-stream/"
PRIVATE_URL_OPTIONS = "https://fawss-uds-options.sharkexchange.in/auth-stream"
LISTEN_KEY_PATH = "/v1/retail/listen-key"
PUBLIC_TOPICS = ("ticker", "aggTrade", "kline_1m", "markPrice", "marketInfo")
PRIVATE_EVENTS = (
    "newPosition", "orderFilled", "orderPartiallyFilled", "orderCancelled",
    "orderFailed", "newOrder", "updateOrder", "updatePosition",
    "closePosition", "balanceUpdate", "newTrade", "sessionExpired",
)

STALE_AFTER_S = 30.0
BACKOFF_BASE_S = 0.5
BACKOFF_MAX_S = 30.0
SAFETY_NET_INTERVAL_S = 60.0
SNAPSHOT_DELAYS = (1.0, 3.0, 10.0)

STREAMS_LOG = STATE / "streams.log"
STREAMS_STATUS = STATE / "streams_status.json"
_STREAMS_LOG_LOCK = threading.Lock()
_STREAMS_START = time.time()


def _streams_log(msg: str) -> None:
    """Append one timestamped line to state/streams.log (thread-safe)."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())} {msg}\n"
    with _STREAMS_LOG_LOCK:
        try:
            with open(STREAMS_LOG, "a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:  # noqa: BLE001 - logging must never break the stream
            pass


def _heartbeat_snapshot(public, private, snap) -> dict:
    """Assemble the 5s status document for state/streams_status.json."""
    def conn_state(cl):
        sio = getattr(cl, "_sio", None)
        if sio is None:
            return "never"
        try:
            return "connected" if getattr(sio, "connected", False) else "disconnected"
        except Exception:  # noqa: BLE001
            return "unknown"
    return {
        "pid": os.getpid(),
        "start_time": time.strftime("%Y-%m-%d %H:%M:%S",
                                     time.localtime(_STREAMS_START)),
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "public": {"connection": conn_state(public),
                     "subscribed": list(getattr(public, "topics", []) or []),
                     "event_counts": dict(getattr(public, "event_counts", {})),
                     "last_event_time": getattr(public, "last_event_time", None)},
        "private": {"connection": conn_state(private),
                      "subscribed": list(PRIVATE_EVENTS),
                      "event_counts": dict(getattr(private, "event_counts", {})),
                      "last_event_time": getattr(private, "last_event_time", None),
                      "listen_key": bool(getattr(private, "listen_key", None))},
        "wallet_ticks": {"state": getattr(snap, "last_wallet", None)},
    }


def _write_heartbeat(public, private, snap) -> None:
    try:
        doc = _heartbeat_snapshot(public, private, snap)
        with open(STREAMS_STATUS, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, default=str, indent=1)
    except Exception:  # noqa: BLE001
        pass


def _jitter(delay: float) -> float:
    return delay * (1.0 + random.random())


def _now_ms() -> int:
    return int(time.time() * 1000)


class RestCounter:
    """Counts REST calls per minute/hour so we can report load before/after."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: list[float] = []

    def note(self) -> None:
        with self._lock:
            self._calls.append(time.time())

    def per_minute(self) -> float:
        with self._lock:
            cutoff = time.time() - 60
            n = sum(1 for t in self._calls if t >= cutoff)
        return n

    def per_hour(self) -> float:
        with self._lock:
            cutoff = time.time() - 3600
            n = sum(1 for t in self._calls if t >= cutoff)
        return n

    def total(self) -> int:
        with self._lock:
            return len(self._calls)


class WrappedClient:
    """Thin read-only facade over SharkClient that counts REST calls."""

    def __init__(self, client, counter: RestCounter) -> None:
        self._c = client
        self._counter = counter

    def _count(self):
        self._counter.note()

    def get(self, path: str, params=None):
        self._count()
        return self._c.get(path, params or {})

    def post(self, path: str, payload=None):
        self._count()
        return self._c.post(path, payload or {})

    def delete(self, path: str, payload=None):
        """Delete with tolerance for plain-text success replies (the listen-key
        API answers e.g. ``b'Listen key deleted successfully.'`` which the
        JSON-expecting client would otherwise surface as an error)."""
        self._count()
        return self._c.delete(path, payload or {}, raw_ok=True)

    def put(self, path: str, payload=None):
        """Listen-key keep-alive: PUT the key to extend its expiry.  The API
        answers with plain text (e.g. ``b'Listen Key expiry time updated
        successfully.'``), so raw_ok=True is required, exactly like DELETE."""
        self._count()
        return self._c.put(path, payload or {}, raw_ok=True)

    def futures_wallet(self, margin_asset: str):
        self._count()
        return self._c.futures_wallet(margin_asset)

    def positions(self, status: str, symbol: str):
        self._count()
        return self._c.positions(status, symbol)


def _append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=str) + "\n")


_SECRET_HINTS = ("key", "secret", "token", "auth", "cookie", "session")


def _redact_secrets(record: dict) -> dict:
    """Deep-redact secret-shaped values (API keys, tokens, cookies) from a raw
    event payload before it is written to disk.  Non-secret fields are kept."""
    out = dict(record)
    for k, v in list(out.items()):
        if any(h in str(k).lower() for h in _SECRET_HINTS) and \
                not isinstance(v, (dict, list)):
            out[k] = "[REDACTED]"
        elif isinstance(v, dict):
            out[k] = _redact_secrets(v)
        elif isinstance(v, list):
            out[k] = [_redact_secrets(x) if isinstance(x, dict) else x
                      for x in v]
    return out


class BaseSocketClient:
    """Shared socket lifecycle: connect, reconnect w/ backoff+jitter, stale
    detection, REST backfill hook, and latency/gap logging."""

    def __init__(self, *, url: str, symbol: str, clock=time.time,
                 stale_after_s: float = STALE_AFTER_S,
                 backoff_base_s: float = BACKOFF_BASE_S,
                 backoff_max_s: float = BACKOFF_MAX_S) -> None:
        self.url = url
        self.symbol = symbol.upper()
        self.clock = clock
        self.stale_after_s = stale_after_s
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self._sio = None
        self._lock = threading.Lock()
        self._closed = False
        self._last_msg_at = 0.0
        self._connect_attempts = 0
        self.reconnects = 0
        self.latencies_ms: list[float] = []
        self._sock_gap_file = STATE / "stream_gaps.jsonl"
        self.event_counts = Counter()
        self.last_event_time: float | None = None
        self.topics: tuple = ()

    # -- callbacks ------------------------------------------------------
    def on_connect(self) -> None:
        pass

    def on_message(self, event: str, data) -> None:
        self._touch()
        self.event_counts[event] += 1
        self.last_event_time = time.time()

    def on_stale(self) -> None:
        LOGGER.warning("stale feed (no message for %.0fs) — reconnecting",
                       self.stale_after_s)

    def backfill(self) -> None:
        """REST backfill after (re)connect: order-history (200) upserted into
        the fill store (dedupe by order id), positions re-read, and a wallet
        snapshot taken.  Overridden by subclasses."""

    def backfill_orders(self) -> int:
        """Shared order-history -> fill-store backfill.  Returns how many
        rows were upserted (0 on failure)."""
        try:
            payload = self._client.get(
                "/v1/order/order-history",
                {"symbol": self.symbol, "sortOrder": "desc",
                 "pageSize": "200"},
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("order-history backfill failed: %s", exc)
            return 0
        rows = payload.get("data") if isinstance(payload, dict) else payload
        rows = rows if isinstance(rows, list) else []
        from sharkbot.fillstore import upsert_fills
        try:
            return upsert_fills(rows, self.fills_file)
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("fill-store backfill upsert failed: %s", exc)
            return 0

    def _touch(self) -> None:
        with self._lock:
            self._last_msg_at = self.clock()

    def _stale(self) -> bool:
        with self._lock:
            return (self._last_msg_at > 0 and
                    self.clock() - self._last_msg_at > self.stale_after_s)

    # -- connection ------------------------------------------------------
    def start(self) -> None:
        t = threading.Thread(target=self._run, daemon=True,
                             name="streams-socket")
        t.start()

    def stop(self) -> None:
        self._closed = True
        sio = self._sio
        if sio is not None:
            try:
                sio.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def _reconnect_delay(self) -> float:
        n = self._connect_attempts
        delay = min(self.backoff_max_s,
                    self.backoff_base_s * (2 ** min(n, 8)))
        return _jitter(delay)

    def _ensure_sio(self):
        if self._sio is not None and getattr(self._sio, "connected", False):
            return self._sio
        import socketio
        sio = socketio.Client(reconnection=False)
        self._sio = sio
        return sio

    def _run(self) -> None:
        while not self._closed:
            try:
                ok = self._connect_once()
            except Exception as exc:  # noqa: BLE001
                LOGGER.error("socket connect error: %s", exc)
                ok = False
            if ok:
                self._connect_attempts = 0
                self.reconnects += 1
                # keep the connection alive: supervise + serve until disconnect
                self._supervise()
            else:
                self._connect_attempts += 1
                delay = self._reconnect_delay()
                LOGGER.warning("connect failed; retrying in %.1fs", delay)
                time.sleep(delay)

    def _connect_once(self) -> bool:
        sio = self._ensure_sio()
        self._bind_events(sio)
        try:
            sio.connect(self.url, transports=["websocket"], wait_timeout=15)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("connect attempt failed: %s", exc)
            return False
        self.on_connect()
        self.backfill()
        return True

    def _supervise(self) -> None:
        sio = self._sio
        while not self._closed:
            try:
                connected = bool(sio.connected)
            except Exception:  # noqa: BLE001
                connected = False
            if not connected or self._stale():
                if not connected:
                    LOGGER.warning("socket disconnected — reconnecting")
                else:
                    self.on_stale()
                try:
                    sio.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                return
            time.sleep(2.0)

    def _bind_events(self, sio) -> None:
        @sio.event
        def connect():  # type: ignore[no-redef]
            LOGGER.info("socket connected: %s", self.url)

        @sio.event
        def connect_error(data):  # type: ignore[no-redef]
            LOGGER.warning("socket connect_error: %s", data)

    def log_latency(self, exchange_ms: int | None) -> None:
        """Record raw receive-vs-exchange delta.  Because the local machine
        clock is known to be offset from the exchange clock (the client logs
        this skew and corrects timestamps automatically), raw deltas include
        that skew; ``latency_summary`` reports both raw and skew-corrected
        (min-raw) values."""
        if exchange_ms is None:
            return
        latency = _now_ms() - int(exchange_ms)
        self.latencies_ms.append(latency)

    def latency_summary(self) -> dict:
        if not self.latencies_ms:
            return {"count": 0}
        raw = sorted(self.latencies_ms)
        skew_est = raw[0]  # best-case delta approximates the clock offset
        corrected = [v - skew_est for v in raw]
        return {
            "count": len(raw),
            "raw_min_ms": round(raw[0], 1),
            "raw_median_ms": round(raw[len(raw) // 2], 1),
            "skew_estimate_ms": round(skew_est, 1),
            "corrected_min_ms": round(corrected[0], 1),
            "corrected_median_ms": round(corrected[len(corrected) // 2], 1),
        }

    def log_gap(self, kind: str, detail: dict) -> None:
        _append_jsonl(self._sock_gap_file,
                      {"kind": kind, "ts": time.time(), **detail})


class PublicStreamClient(BaseSocketClient):
    """Subscribes to ticker/aggTrade/kline/markPrice/marketInfo/depth."""

    def __init__(self, *, symbol: str, depth_grouping: str = "0.01",
                 client: WrappedClient | None = None, **kw) -> None:
        super().__init__(url=PUBLIC_URL, symbol=symbol, **kw)
        self.depth_grouping = depth_grouping
        self._client = client
        self._latest: dict[str, float] = {}
        self._agg_last: int | None = None
        self._depth_last_u: int | None = None

    @property
    def last_price(self) -> float | None:
        return self._latest.get("last")

    @property
    def mark_price(self) -> float | None:
        return self._latest.get("mark")

    def on_message(self, event: str, data) -> None:
        super().on_message(event, data)
        if not isinstance(data, dict):
            return
        if event == "24hrTicker":
            try:
                self._latest["last"] = float(data.get("c"))
            except (TypeError, ValueError):
                pass
            self.log_latency(data.get("E"))
        elif event == "aggTrade":
            try:
                self._latest["last"] = float(data.get("p"))
            except (TypeError, ValueError):
                pass
            self.log_latency(data.get("E"))
            a = data.get("a")
            if isinstance(a, int) and self._agg_last is not None \
                    and a > self._agg_last + 1:
                self.log_gap("aggTrade", {"expected_next": self._agg_last + 1,
                                          "got": a})
            if isinstance(a, int):
                self._agg_last = a
        elif event == "markPriceUpdate":
            try:
                self._latest["mark"] = float(data.get("p"))
            except (TypeError, ValueError):
                pass
            self.log_latency(data.get("E"))
        elif event == "depthUpdate":
            self.log_latency(data.get("E"))
            u = data.get("u")
            if isinstance(u, int) and self._depth_last_u is not None \
                    and u > self._depth_last_u + 1:
                self.log_gap("depthUpdate", {"expected_next": self._depth_last_u + 1,
                                             "got": u})
            if isinstance(u, int):
                self._depth_last_u = u
        elif event == "marketInfo":
            try:
                self._latest["last"] = float(data.get("lastPrice"))
                self._latest["mark"] = float(data.get("marketPrice"))
            except (TypeError, ValueError):
                pass

    def _bind_events(self, sio) -> None:
        super()._bind_events(sio)

        @sio.on("24hrTicker")
        def on_ticker(data):
            self.on_message("24hrTicker", data)

        @sio.on("aggTrade")
        def on_agg(data):
            self.on_message("aggTrade", data)

        @sio.on("markPriceUpdate")
        def on_mark(data):
            self.on_message("markPriceUpdate", data)

        @sio.on("depthUpdate")
        def on_depth(data):
            self.on_message("depthUpdate", data)

        @sio.on("marketInfo")
        def on_market(data):
            self.on_message("marketInfo", data)

        @sio.on("kline")
        def on_kline(data):
            self.on_message("kline", data)

    def on_connect(self) -> None:
        topics = [f"{self.symbol.lower()}@ticker",
                  f"{self.symbol.lower()}@aggTrade",
                  f"{self.symbol.lower()}@kline_1m",
                  f"{self.symbol.lower()}@markPrice",
                  f"{self.symbol.lower()}@marketInfo",
                  f"{self.symbol.lower()}@depth_{self.depth_grouping}"]
        self.topics = tuple(topics)
        sio = self._sio
        if sio is not None:
            sio.emit("subscribe", {"params": topics})

    def backfill(self) -> None:
        # public stream has no account data; order-history backfill is not
        # applicable — keep a REST sanity snapshot of the ticker only.
        try:
            payload = self._client.get(f"/v1/market/ticker24Hr/{self.symbol.lower()}")
            if isinstance(payload, dict):
                c = payload.get("c") or payload.get("data", {}).get("c")
                try:
                    self._latest["last"] = float(c)
                except (TypeError, ValueError):
                    pass
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("ticker backfill failed: %s", exc)


class PrivateStreamClient(BaseSocketClient):
    """Uses the documented listen-key API and auth-stream namespace.

    Listen key lifecycle: POST /v1/retail/listen-key to create, DELETE to
    clean up on exit.  Events (documented): newPosition, orderFilled,
    orderPartiallyFilled, orderCancelled, orderFailed, newOrder, updateOrder,
    updatePosition, closePosition, balanceUpdate, newTrade, sessionExpired.
    """

    def __init__(self, *, client: WrappedClient, symbol: str,
                 margin_asset: str, fills_file: Path,
                 wallet_ticks_file: Path, private_events_file: Path,
                 **kw) -> None:
        super().__init__(url="", symbol=symbol, **kw)
        self._client = client
        self.margin_asset = margin_asset
        self.fills_file = fills_file
        self.wallet_ticks_file = wallet_ticks_file
        self.private_events_file = private_events_file
        self.listen_key: str | None = None
        self._session_expired = False
        self._keepalive_thread: threading.Thread | None = None

    # -- listen key management ------------------------------------------
    def _create_listen_key(self) -> str | None:
        try:
            payload = self._client.post(LISTEN_KEY_PATH, {})
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("create listen key failed: %s", exc)
            _streams_log(f"listen-key CREATE failed: {exc}")
            return None
        _streams_log(f"listen-key CREATE ok (payload_type={type(payload).__name__})")
        if isinstance(payload, dict):
            for k in ("listenKey", "listen_key"):
                if payload.get(k):
                    return str(payload[k])
            data = payload.get("data")
            if isinstance(data, dict):
                for k in ("listenKey", "listen_key"):
                    if data.get(k):
                        return str(data[k])
        return None

    def _delete_listen_key(self) -> None:
        if not self.listen_key:
            return
        try:
            payload = self._client.delete(LISTEN_KEY_PATH,
                                          {"listenKey": self.listen_key})
            if isinstance(payload, (bytes, bytearray)):
                LOGGER.info("delete listen key reply: %s",
                            payload.decode("utf-8", "replace")[:80])
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("delete listen key failed: %s", exc)
            _streams_log(f"listen-key DELETE failed: {exc}")
        else:
            _streams_log(f"listen-key DELETE ok (key=[REDACTED])")

    def _keep_alive(self) -> None:
        """PUT the listen key to extend its expiry (documented keep-alive)."""
        if not self.listen_key:
            return
        try:
            payload = self._client.put(LISTEN_KEY_PATH,
                                       {"listenKey": self.listen_key})
            LOGGER.info("listen key keep-alive OK: %s",
                        str(payload)[:120] if payload else "")
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("listen key keep-alive failed: %s", exc)
            # expired session → the stream will error; force a recreate
            self._session_expired = True

    # -- connection ------------------------------------------------------
    def _keepalive_loop(self) -> None:
        """PUT the listen key every 60 s while the private stream is up."""
        while not self._closed and self.listen_key:
            time.sleep(60.0)
            if self._closed or not self.listen_key:
                break
            self._keep_alive()
            _streams_log("listen-key keep-alive PUT (key=[REDACTED])")

    def start(self) -> None:
        key = self._create_listen_key()
        if not key:
            LOGGER.error("no listen key — private stream unavailable")
            return
        self.listen_key = key
        self.url = PRIVATE_URL + key
        LOGGER.info("private stream listen key created (redacted)")
        super().start()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop, daemon=True,
            name="streams-listen-key-keepalive")
        self._keepalive_thread.start()

    def stop(self) -> None:
        super().stop()
        self._delete_listen_key()
        self.listen_key = None
    def _bind_events(self, sio) -> None:
        super()._bind_events(sio)

        @sio.event
        def connect():  # type: ignore[no-redef]
            LOGGER.info("private socket connected: %s", self.url)
            _streams_log(
                "private connect ok url="
                + self.url.replace(self.listen_key or "", "[REDACTED]")
            )

        @sio.event
        def disconnect(*args):  # type: ignore[no-redef]
            reason = args[0] if args else "client disconnect"
            LOGGER.warning("private socket disconnected: %s", reason)
            _streams_log(f"private disconnect reason={reason!r}")

        def _mk(n):
            def handler(*args):
                data = args[0] if args else None
                self.on_message(n, data)
            return handler

        for n in PRIVATE_EVENTS:
            sio.on(n, _mk(n))

    def on_message(self, event: str, data) -> None:
        super().on_message(event, data)
        if not isinstance(data, dict):
            data = {"raw": str(data)[:400]}
        # eventTime unit note (verbatim payload is preserved; only annotate)
        if "eventTime" in data and isinstance(data["eventTime"], str) and \
                data["eventTime"].lower().endswith(("ms", "ns", "us")):
            data["_event_time_unit"] = data["eventTime"].lower()[-2:]
        elif "eventTime" in data:
            data["_event_time_unit"] = "ms"
        # secret-shaped fields are redacted before the raw event hits disk
        data = _redact_secrets(data)
        data.setdefault("_event", event)
        data.setdefault("_received_ms", _now_ms())
        _append_jsonl(self.private_events_file, data)
        if event == "sessionExpired":
            self._session_expired = True
            LOGGER.warning("sessionExpired — will recreate listen key")
        elif event in ("orderFilled", "orderPartiallyFilled", "newTrade"):
            self._handle_fill_event(event, data)
        elif event == "balanceUpdate":
            self._handle_balance_event(data)
        elif event in ("newPosition", "updatePosition", "closePosition"):
            self._handle_position_event(event, data)

    # -- normalisation (never guessed; only mapped when fields exist) -----
    def _handle_fill_event(self, event: str, data: dict) -> None:
        row = {}
        # order-id key for dedupe
        oid = data.get("orderId") or data.get("order_id") or data.get("id")
        if oid is None:
            return  # cannot dedupe safely; keep raw event only
        row["id"] = oid
        row["side"] = data.get("side")
        row["symbol"] = data.get("symbol") or self.symbol
        for src, dst in (("updatedAt", "updatedAt"), ("time", "updatedAt"),
                         ("avgPrice", "avgPrice"), ("price", "avgPrice"),
                         ("executedQty", "executedQty"),
                         ("origQty", "origQty"),
                         ("status", "status"), ("positionId", "positionId")):
            if src in data:
                row[dst] = data[src]
        if row.get("executedQty") is None and "qty" in data:
            row["executedQty"] = data["qty"]
        if row.get("avgPrice") is not None and row.get("side") is not None:
            # upsert into the fill store (idempotent, dedupe by order id)
            from sharkbot.fillstore import upsert_fills
            try:
                upsert_fills([row], self.fills_file)
            except Exception as exc:  # noqa: BLE001
                LOGGER.error("fill store upsert failed: %s", exc)
        else:
            LOGGER.warning("fill event missing required fields; raw kept: %s",
                           event)

    def _handle_balance_event(self, data: dict) -> None:
        tick = {"ts": time.time(), "reason": "balanceUpdate",
                "source": "private-stream"}
        for key in ("walletBalance", "inrBalance", "marginBalance",
                     "lockedBalance", "unrealisedPnlIsolated",
                     "unrealisedPnlCross", "withdrawableBalance",
                     "maxWithdrawableBalance", "maintenanceMargin"):
            if key in data:
                try:
                    tick[key] = float(data[key])
                except (TypeError, ValueError):
                    tick[key] = None
        _append_jsonl(self.wallet_ticks_file, tick)

    def _handle_position_event(self, event: str, data: dict) -> None:
        _append_jsonl(STATE / "position_events.jsonl",
                      {"event": event, "ts": time.time(), **data})

    def backfill(self) -> None:
        """After (re)connect: order-history (200) into the fill store, then a
        fresh positions + wallet read (REST source of truth)."""
        added = self.backfill_orders()
        LOGGER.info("private backfill: order-history upserted=%d", added)
        try:
            self._client.positions("OPEN", self.symbol)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("positions backfill failed: %s", exc)
        try:
            self._client.futures_wallet(self.margin_asset)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("wallet backfill failed: %s", exc)


class WalletSnapshotter:
    """Event-driven REST wallet snapshots with a slow safety-net poll.

    Triggered: (a) on private balanceUpdate events (handled by
    PrivateStreamClient), (b) around bot order activity observed in bot.log
    (event-driven REST at +1s/+3s/+10s), (c) safety net every 60s.
    """

    def __init__(self, *, client: WrappedClient, symbol: str,
                 margin_asset: str, out_file: Path,
                 safety_net_interval_s: float = SAFETY_NET_INTERVAL_S,
                 log_path: Path | None = None) -> None:
        self._client = client
        self.symbol = symbol
        self.margin_asset = margin_asset
        self.out_file = out_file
        self.safety_net_interval_s = safety_net_interval_s
        self.log_path = log_path or ROOT / "state" / "bot.log"
        self._last_log_pos = 0
        self._lock = threading.Lock()
        self._stop = False
        self.last_wallet: dict | None = None

    def snapshot(self, reason: str) -> None:
        try:
            w = self._client.futures_wallet(self.margin_asset)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("wallet snapshot failed: %s", exc)
            return
        tick = {"ts": time.time(), "reason": reason, "source": "rest"}
        if isinstance(w, dict):
            for key in ("walletBalance", "inrBalance", "marginBalance",
                         "lockedBalance", "lockedBalanceCross",
                         "lockedBalanceIsolated", "unrealisedPnlCross",
                         "unrealisedPnlIsolated", "pnlPercentCross",
                         "pnlPercentIsolated", "maintenanceMargin",
                         "withdrawableBalance", "maxWithdrawableBalance",
                         "marginAsset"):
                if key in w:
                    try:
                        tick[key] = float(w[key])
                    except (TypeError, ValueError):
                        tick[key] = None
        self.last_wallet = tick
        _append_jsonl(self.out_file, tick)

    def _scan_log_for_order_events(self) -> list[float]:
        """Find timestamps of recent bot order activity in bot.log."""
        events = []
        try:
            with open(self.log_path, "r", encoding="utf-8") as fh:
                fh.seek(self._last_log_pos)
                lines = fh.readlines()
                self._last_log_pos = fh.tell()
        except Exception:  # noqa: BLE001
            return events
        for line in lines:
            low = line.lower()
            if any(k in low for k in ("order placed", "order updated",
                                      "order cancelled", "cancel",
                                      "place-order", "trade", "filled")):
                events.append(time.time())
        return events

    def run(self) -> None:
        while not self._stop:
            triggers = self._scan_log_for_order_events()
            if triggers:
                self.snapshot("bot-order-event")
                for delay in SNAPSHOT_DELAYS:
                    time.sleep(delay)
                    self.snapshot(f"bot-order-event+{int(delay)}s")
            else:
                self.snapshot("safety-net")
                time.sleep(self.safety_net_interval_s)

    def stop(self) -> None:
        self._stop = True


class StreamsProcess:
    """Wires everything for the standalone read-only WS process."""

    def __init__(self, *, symbol: str, margin_asset: str,
                 depth_grouping: str = "0.01") -> None:
        self.symbol = symbol.upper()
        self.margin_asset = margin_asset
        from sharkbot.config import load_config
        from sharkbot.client import SharkClient
        cfg = load_config(require_credentials=False)
        self.counter = RestCounter()
        raw = SharkClient(cfg.api_key, cfg.api_secret, cfg.api_base,
                          timeout=cfg.request_timeout_s)
        self.client = WrappedClient(raw, self.counter)
        self.public = PublicStreamClient(
            symbol=self.symbol, depth_grouping=depth_grouping,
            client=self.client)
        self.private = PrivateStreamClient(
            client=self.client, symbol=self.symbol,
            margin_asset=self.margin_asset,
            fills_file=STATE / "fills.jsonl",
            wallet_ticks_file=STATE / "wallet_ticks.jsonl",
            private_events_file=STATE / "private_events.jsonl")
        self.snap = WalletSnapshotter(
            client=self.client, symbol=self.symbol,
            margin_asset=self.margin_asset,
            out_file=STATE / "wallet_ticks.jsonl")

    def run(self, duration_s: float = 120.0) -> None:
        self.public.start()
        self.private.start()
        snap_thread = threading.Thread(target=self.snap.run, daemon=True)
        snap_thread.start()
        _write_heartbeat(self.public, self.private, self.snap)
        deadline = time.time() + duration_s
        last_hb = 0.0
        while time.time() < deadline:
            time.sleep(2.0)
            now = time.time()
            if now - last_hb >= 5.0:
                _write_heartbeat(self.public, self.private, self.snap)
                last_hb = now
        _write_heartbeat(self.public, self.private, self.snap)
        # final report
        print(f"PUBLIC reconnects={self.public.reconnects} "
              f"latencies_ms={self.public.latencies_ms[-20:]}")
        print(f"PRIVATE events_count={len(self.private.private_events_file.read_bytes()) if self.private.private_events_file.exists() else 0}")
        print(f"REST calls total={self.counter.total()} "
              f"per_minute={self.counter.per_minute():.1f} "
              f"per_hour={self.counter.per_hour():.1f}")
        self.private.stop()
        self.public.stop()
        self.snap.stop()


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="SOLINR")
    ap.add_argument("--margin-asset", default="INR")
    ap.add_argument("--depth-grouping", default="0.01")
    ap.add_argument("--duration", type=float, default=120.0)
    args = ap.parse_args(argv)
    process = StreamsProcess(symbol=args.symbol, margin_asset=args.margin_asset,
                             depth_grouping=args.depth_grouping)
    process.run(duration_s=args.duration)
    return 0


if __name__ == "__main__":
    sys.exit(main())
