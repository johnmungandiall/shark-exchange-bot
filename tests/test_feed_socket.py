"""Unit tests for the Socket.IO price feed (no network needed)."""

import unittest

from sharkbot.feed import SocketPriceFeed, Tick, _socket_tick


class SocketTickParsingTests(unittest.TestCase):
    """_socket_tick should turn a 24hrTicker payload into a Tick."""

    def _msg(self):
        return {
            "e": "24hrTicker",
            "E": 1795750340327,
            "s": "SOLINR",
            "ps": "SOLUSDT",
            "p": "204",
            "P": "2.971",
            "w": "6871",
            "c": "7058",
            "Q": "0.08",
            "o": "6855",
            "h": "7063",
            "l": "6730",
            "v": "13042532.94",
            "q": "89608223289",
            "O": 1795663920000,
            "C": 1795750340086,
            "F": 3672062228,
            "L": 3673300929,
            "n": 1238546,
            "st": 1,
        }

    def test_parses_last_price_field(self):
        tick = _socket_tick(self._msg(), "SOLINR", clock=lambda: 123.0)
        self.assertIsInstance(tick, Tick)
        self.assertEqual(tick.price, 7058.0)
        self.assertEqual(tick.symbol, "SOLINR")
        self.assertEqual(tick.at, 123.0)
        self.assertEqual(tick.raw["c"], "7058")

    def test_uses_configured_symbol_when_payload_has_none(self):
        msg = self._msg()
        msg.pop("s")
        tick = _socket_tick(msg, "SOLINR", clock=lambda: 0.0)
        self.assertEqual(tick.symbol, "SOLINR")

    def test_rejects_non_dict(self):
        self.assertIsNone(_socket_tick("junk", "SOLINR", clock=lambda: 0.0))
        self.assertIsNone(_socket_tick(None, "SOLINR", clock=lambda: 0.0))

    def test_rejects_missing_or_bad_price(self):
        msg = self._msg()
        msg["c"] = "nan"
        self.assertIsNone(_socket_tick(msg, "SOLINR", clock=lambda: 0.0))
        msg2 = self._msg()
        del msg2["c"]
        self.assertIsNone(_socket_tick(msg2, "SOLINR", clock=lambda: 0.0))


class SocketPriceFeedTests(unittest.TestCase):
    """Feed-level behaviour: read() returns cached tick without network."""

    def test_read_returns_none_before_start(self):
        feed = SocketPriceFeed("SOLINR")
        self.assertIsNone(feed.read())
        self.assertEqual(feed.symbol, "SOLINR")

    def test_read_returns_cached_tick(self):
        feed = SocketPriceFeed("SOLINR")
        feed._latest = Tick(price=7058.0, at=1.0, symbol="SOLINR", raw={})
        self.assertEqual(feed.read().price, 7058.0)
        self.assertEqual(feed.last_price(), 7058.0)

    def test_url_is_normalised_with_slash(self):
        feed = SocketPriceFeed("SOLINR", url="https://fawss.sharkexchange.in")
        self.assertEqual(feed.url, "https://fawss.sharkexchange.in/")


if __name__ == "__main__":
    unittest.main()
