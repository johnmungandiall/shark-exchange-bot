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
