"""Price feed for the bot.

The public market endpoints need no signature.  ``/v1/market/ticker24Hr/{pair}``
returns a ``data`` object whose ``c`` field is the last traded price.

Polling is used instead of the Socket.IO stream on purpose: the stream speaks
the Socket.IO protocol (not plain websockets), and a poller that respects the
documented 60 requests/minute budget is far easier to verify and to recover
from than a hand-rolled Socket.IO client.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .client import SharkClient, SharkError

LOGGER = logging.getLogger("sharkbot.feed")


@dataclass
class Tick:
    price: float
    at: float
    symbol: str
    raw: dict[str, Any]


class PriceFeed:
    """Reads the last price for one contract pair."""

    def __init__(
        self,
        client: SharkClient,
        symbol: str,
        *,
        clock: Callable[[], float],
    ) -> None:
        self.client = client
        self.symbol = symbol.upper()
        self.clock = clock
        self.last_error: str | None = None
        self.reads = 0
        self.failures = 0

    def read(self) -> Tick | None:
        """One last-price read, or ``None`` when the price is unreadable."""
        self.reads += 1
        try:
            payload = self.client.ticker(self.symbol)
        except SharkError as exc:
            self.failures += 1
            self.last_error = str(exc)
            LOGGER.warning("ticker read failed: %s", exc)
            return None
        price = _last_price(payload)
        if price is None:
            self.failures += 1
            self.last_error = f"no usable last price in {payload!r}"[:300]
            LOGGER.warning("ticker payload had no usable last price")
            return None
        self.last_error = None
        return Tick(price=price, at=self.clock(), symbol=self.symbol, raw=payload)

    def last_price(self) -> float | None:
        tick = self.read()
        return None if tick is None else tick.price


def _last_price(payload: dict[str, Any]) -> float | None:
    """Extract the last traded price, refusing anything non-numeric."""
    if not isinstance(payload, dict):
        return None
    for key in ("c", "lastPrice", "last", "close", "price"):
        if key in payload:
            try:
                value = float(payload[key])
            except (TypeError, ValueError):
                continue
            if value > 0 and value == value and value not in (float("inf"), float("-inf")):
                return value
    data = payload.get("data")
    if isinstance(data, dict):
        return _last_price(data)
    return None


def _socket_tick(
    data: Any, symbol: str, clock: Callable[[], float]
) -> Tick | None:
    """Turn one Socket.IO ``24hrTicker`` payload into a :class:`Tick`.

    The public stream sends the same 24-hour ticker object as the REST
    endpoint, so the last traded price is the ``c`` field (the shared
    ``_last_price`` parser already recognises it).
    """
    if not isinstance(data, dict):
        return None
    price = _last_price(data)
    if price is None:
        return None
    sym = str(data.get("s") or symbol).upper() or symbol
    return Tick(price=price, at=clock(), symbol=sym, raw=data)


def _agg_trade_tick(
    data: Any, symbol: str, clock: Callable[[], float]
) -> Tick | None:
    """Turn one ``aggTrade`` payload into a :class:`Tick`.

    The per-trade stream is the finest price update the exchange publishes: it
    fires on every fill, while the ``24hrTicker`` snapshot only refreshes every
    few seconds.  Relying on the snapshot alone means a base-line touch or a
    breakout between snapshots is only acted on the next snapshot -- the
    "next tick" delay.  The trade stream closes that gap.
    """
    if not isinstance(data, dict):
        return None
    price = _last_price(data)
    if price is None:
        # aggTrade carries the price in ``p`` (string); the generic parser
        # recognises the common keys, so fall back to it explicitly.
        try:
            raw_price = data.get("p")
            if raw_price is None:
                return None
            price = float(raw_price)
        except (TypeError, ValueError):
            return None
        if (
            price <= 0
            or price != price
            or price in (float("inf"), float("-inf"))
        ):
            return None
    sym = str(data.get("s") or symbol).upper() or symbol
    return Tick(price=price, at=clock(), symbol=sym, raw=data)


class SocketPriceFeed:
    """Real-time last-price feed over the exchange's public Socket.IO stream.

    A Socket.IO client runs in a background daemon thread, subscribes to the
    ``<symbol>@ticker`` topic and caches the newest ``24hrTicker`` payload.
    The :meth:`read` contract matches :class:`PriceFeed` — it returns the
    latest tick immediately (no HTTP polling, no 60 req/min limit), or
    ``None`` until a price has arrived.
    """

    DEFAULT_URL = "https://fawss.sharkexchange.in/"

    def __init__(
        self,
        symbol: str,
        *,
        url: str = DEFAULT_URL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.symbol = symbol.upper()
        self.url = url.rstrip("/") + "/"
        self.clock = clock
        self.last_error: str | None = None
        self.reads = 0
        self.failures = 0
        self._latest: Tick | None = None
        self._lock = threading.Lock()
        self._sio: Any = None
        self._thread: threading.Thread | None = None
        self._supervisor: threading.Thread | None = None
        self._closed = False
        # Connection-alive maintainer: check every N seconds, and force a
        # reconnect when the socket is down or has been silent (no tick) for
        # too long, so a dead connection cannot silently starve the feed.
        self._check_interval_s = 10.0
        self._stale_after_s = 30.0
        self._last_tick_at = 0.0
        # Fired on every freshly cached tick so the bot loop can wake the
        # moment a new price arrives instead of waiting out the poll interval.
        self._new_tick_event = threading.Event()

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Open the socket connection on a background daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="sharkbot-feed-socket", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Close the socket connection (best effort)."""
        self._closed = True
        sio = self._sio
        if sio is not None:
            try:
                sio.disconnect()
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass

    # ------------------------------------------------------------- feed API
    def read(self) -> Tick | None:
        """Return the newest cached tick, or ``None`` before the first one."""
        self.reads += 1
        with self._lock:
            return self._latest

    def last_price(self) -> float | None:
        tick = self.read()
        return None if tick is None else tick.price

    def wait_for_new_tick(self, timeout: float) -> bool:
            """Block up to ``timeout`` seconds for a freshly cached tick.

            Returns True when a new tick arrived within the window (the caller
            should then re-read immediately), False on timeout.  This lets the
            bot react to each price move as it lands instead of sampling on a
            fixed slow cadence.
            """
            fired = self._new_tick_event.wait(max(0.0, timeout))
            self._new_tick_event.clear()
            return fired

        # ------------------------------------------------------------- socket
    def _run(self) -> None:
        try:
            import socketio
            import ssl
        except ImportError as exc:
            self.last_error = f"socket.io unavailable: {exc}"
            LOGGER.warning(self.last_error)
            return

        ca_certs = None
        try:
            import certifi

            ca_certs = certifi.where()
        except Exception:  # noqa: BLE001 - TLS fallback is fine
            pass
        sslopt = {"cert_reqs": ssl.CERT_REQUIRED}
        if ca_certs:
            sslopt["ca_certs"] = ca_certs

        sio = socketio.Client(
            reconnection=True,
            websocket_extra_options={"sslopt": sslopt},
        )
        self._sio = sio

        @sio.event
        def connect():  # type: ignore[no-redef]
            topic = f"{self.symbol.lower()}@ticker"
            trade_topic = f"{self.symbol.lower()}@aggTrade"
            sio.emit("subscribe", {"params": [topic, trade_topic]})
            LOGGER.info(
                "feed socket connected; subscribed to %s and %s",
                topic,
                trade_topic,
            )

        @sio.event
        def connect_error(data):  # type: ignore[no-redef]
            self.last_error = f"socket connect error: {data}"
            LOGGER.warning(self.last_error)

        @sio.on("24hrTicker")
        def on_ticker(data):
            tick = _socket_tick(data, self.symbol, self.clock)
            if tick is not None:
                with self._lock:
                    self._latest = tick
                    self._last_tick_at = time.time()
                self._new_tick_event.set()

        @sio.on("aggTrade")
        def on_agg_trade(data):
            """Per-trade price updates: the primary price source."""
            tick = _agg_trade_tick(data, self.symbol, self.clock)
            if tick is not None:
                with self._lock:
                    self._latest = tick
                    self._last_tick_at = time.time()
                self._new_tick_event.set()

        connected = False
        try:
            sio.connect(self.url, transports=["websocket"], wait_timeout=10)
            self.last_error = None
            connected = True
        except Exception as exc:  # noqa: BLE001 - surfaced on read()/logs
            self.last_error = f"socket error: {exc}"
            LOGGER.warning(self.last_error)

        # Keep the connection alive in the background: reconnect when it drops
        # or goes silent, even if the first connect attempt above failed.
        self._supervisor = threading.Thread(
            target=self._supervise, args=(sio,), name="sharkbot-feed-keepalive", daemon=True
        )
        self._supervisor.start()
        if connected:
            sio.wait()

    def _supervise(self, sio: Any) -> None:
        """Connection-alive maintainer: monitor and reconnect the socket.

        Runs for the life of the feed.  Every ``_check_interval_s`` seconds it
        checks whether the socket is still connected and actually delivering
        ticks.  A dropped connection (or a connected socket that has not
        produced a tick within ``_stale_after_s``) is torn down and reconnected
        with a short backoff, so a dead link cannot silently keep the feed
        empty.
        """
        while not self._closed:
            time.sleep(self._check_interval_s)
            if self._closed:
                break
            try:
                connected = bool(sio.connected)
            except Exception:  # noqa: BLE001 - treat a broken state as down
                connected = False
            stale = connected and self._last_tick_at > 0 and (
                time.time() - self._last_tick_at
            ) > self._stale_after_s
            if connected and not stale:
                continue
            reason = "stale (no tick received)" if stale else "disconnected"
            LOGGER.warning("feed websocket %s — reconnecting", reason)
            self.last_error = f"socket {reason}; reconnecting"
            try:
                sio.disconnect()
            except Exception:  # noqa: BLE001 - best effort before reconnect
                pass
            try:
                sio.connect(self.url, transports=["websocket"], wait_timeout=10)
                self.last_error = None
                LOGGER.info("feed websocket reconnected")
            except Exception as exc:  # noqa: BLE001 - surfaced on read()/logs
                self.last_error = f"socket reconnect error: {exc}"
                LOGGER.warning(self.last_error)
                time.sleep(2.0)
