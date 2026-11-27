"""T5 — unit tests for sharkbot.streams with a MOCKED Socket.IO client.

Covers the reliability requirements:
  * reconnect with exponential backoff + jitter
  * duplicate message dedupe (fill store keyed by order id)
  * out-of-order messages (keyed upsert keeps idempotency)
  * sequence gap detection -> triggers REST backfill
  * stale feed detection -> reconnect + WARNING
No real network is used: the socket layer is replaced by a fake socketio
client object with the same registration surface (on/emit/connect/
disconnect/connected).
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sharkbot.streams import (  # noqa: E402
    BaseSocketClient,
    PrivateStreamClient,
    PublicStreamClient,
    RestCounter,
    WalletSnapshotter,
    WrappedClient,
)


class FakeSIO:
    """Minimal stand-in for a socketio.Client."""

    def __init__(self, connected=False):
        self.connected = connected
        self.handlers = {}
        self.emit_calls = []

    def on(self, event, handler=None):
        if handler is None:
            # decorator form: @sio.on("event")
            def _register(h):
                self.handlers[event] = h
                return h
            return _register
        self.handlers[event] = handler
        return handler

    def event(self, handler):
        name = handler.__name__
        self.handlers[name] = handler
        return handler

    def emit(self, event, data=None):
        self.emit_calls.append((event, data))

    def connect(self, url, **kw):
        self.connected = True

    def disconnect(self):
        self.connected = False


def make_fill_row(oid, side="BUY", price="1000", qty="1.0", ts="2026-11-27T12:00:00.000Z", pos="p1"):
    return {
        "id": oid, "side": side, "symbol": "SOLINR", "avgPrice": price,
        "executedQty": qty, "origQty": qty, "status": "FILLED",
        "updatedAt": ts, "positionId": pos,
    }


class RestCounterTests(unittest.TestCase):
    def test_counts_per_minute_and_total(self):
        c = RestCounter()
        self.assertEqual(c.total(), 0)
        c.note(); c.note(); c.note()
        self.assertEqual(c.total(), 3)
        self.assertGreaterEqual(c.per_minute(), 3)
        self.assertGreaterEqual(c.per_hour(), 3)


class BaseSocketTests(unittest.TestCase):
    def setUp(self):
        self.sio = FakeSIO()
        self.client = BaseSocketClient(url="https://x/", symbol="SOLINR")

    def test_reconnect_delay_backoff_and_jitter(self):
        d0 = self.client._reconnect_delay()
        self.assertGreaterEqual(d0, 0.5)
        self.assertLessEqual(d0, 0.5 * 2 + 0.6)
        self.client._connect_attempts = 3
        d3 = self.client._reconnect_delay()
        self.assertGreaterEqual(d3, 0.5 * 8)
        self.assertLessEqual(d3, 0.5 * 8 * 2 + 0.6)
        self.client._connect_attempts = 12
        d12 = self.client._reconnect_delay()
        self.assertLessEqual(d12, 30.0 * 2)  # capped at max * jitter

    def test_stale_detection(self):
        self.client._last_msg_at = 0.0
        self.assertFalse(self.client._stale())
        self.client._touch()
        self.client._last_msg_at = time_now() - 999
        self.assertTrue(self.client._stale())

    def test_stale_supervisor_reconnects(self):
        # stale connection must be torn down and supervisor returns
        self.sio.connected = True
        self.client._sio = self.sio
        self.client._last_msg_at = time_now() - 999
        self.client._supervise()
        self.assertFalse(self.sio.connected)  # disconnect() was called

    def test_msg_touch_marks_liveness(self):
        self.client._last_msg_at = 0.0
        self.client.on_message("x", {})
        self.assertGreater(self.client._last_msg_at, 0.0)

    def test_latency_recorded_from_exchange_ts(self):
        before = int(time_now() * 1000)
        self.client.log_latency(before - 500)
        self.assertTrue(self.client.latencies_ms)
        self.assertGreaterEqual(self.client.latencies_ms[-1], 400)


class PublicStreamTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.pub = PublicStreamClient(symbol="SOLINR", depth_grouping="0.01")
        self.pub._sock_gap_file = self.dir / "gaps.jsonl"
        self.pub._sio = FakeSIO(connected=True)
        # bind handlers to our fake
        self.pub._bind_events(self.pub._sio)

    def test_on_connect_subscribes_documented_topics(self):
        self.pub.on_connect()
        topics = self.pub._sio.emit_calls[-1][1]["params"]
        self.assertIn("solinr@ticker", topics)
        self.assertIn("solinr@aggTrade", topics)
        self.assertIn("solinr@kline_1m", topics)
        self.assertIn("solinr@markPrice", topics)
        self.assertIn("solinr@marketInfo", topics)
        self.assertIn("solinr@depth_0.01", topics)

    def test_ticker_updates_last_price(self):
        self.pub.on_message("24hrTicker", {"c": "7054", "E": int(time_now() * 1000)})
        self.assertEqual(self.pub.last_price, 7054.0)

    def test_mark_price_update_sets_mark(self):
        self.pub.on_message("markPriceUpdate", {"p": "7059", "E": int(time_now() * 1000)})
        self.assertEqual(self.pub.mark_price, 7059.0)

    def test_agg_trade_gap_detected(self):
        self.pub.on_message("aggTrade", {"p": "7053", "a": 100, "E": int(time_now() * 1000)})
        self.pub.on_message("aggTrade", {"p": "7053", "a": 105, "E": int(time_now() * 1000)})
        gaps = [json.loads(l) for l in self.dir.joinpath("gaps.jsonl").read_text().splitlines()]
        self.assertTrue(any(g["kind"] == "aggTrade" and g["expected_next"] == 101 for g in gaps))

    def test_depth_gap_detected(self):
        self.pub.on_message("depthUpdate", {"u": 1000, "E": int(time_now() * 1000)})
        self.pub.on_message("depthUpdate", {"u": 1003, "E": int(time_now() * 1000)})
        gaps = [json.loads(l) for l in self.dir.joinpath("gaps.jsonl").read_text().splitlines()]
        self.assertTrue(any(g["kind"] == "depthUpdate" for g in gaps))


class PrivateStreamTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.fills = self.dir / "fills.jsonl"
        self.wallet = self.dir / "wallet_ticks.jsonl"
        self.events = self.dir / "private_events.jsonl"
        self.priv = PrivateStreamClient(
            client=WrappedClient(_FakeClient(), RestCounter()),
            symbol="SOLINR", margin_asset="INR",
            fills_file=self.fills, wallet_ticks_file=self.wallet,
            private_events_file=self.events,
        )
        self.priv._sio = FakeSIO(connected=True)
        self.priv._bind_events(self.priv._sio)

    def test_duplicate_fill_deduped_by_order_id(self):
        row = make_fill_row(9001, side="BUY", price="1000", qty="2.0")
        self.priv.on_message("orderFilled", row)
        self.priv.on_message("orderFilled", row)  # duplicate
        self.priv.on_message("orderFilled", row)  # duplicate
        stored = [json.loads(l) for l in self.fills.read_text().splitlines()]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["id"], 9001)

    def test_out_of_order_fills_still_keyed_by_id(self):
        newer = make_fill_row(9100, price="1010", ts="2026-11-27T12:10:00.000Z")
        older = make_fill_row(9101, price="990", ts="2026-11-27T12:05:00.000Z")
        self.priv.on_message("orderFilled", newer)
        self.priv.on_message("orderFilled", older)  # arrives after newer
        stored = {json.loads(l)["id"]: json.loads(l) for l in self.fills.read_text().splitlines()}
        self.assertEqual(set(stored), {9100, 9101})
        self.assertEqual(stored[9100]["avgPrice"], "1010")
        self.assertEqual(stored[9101]["avgPrice"], "990")

    def test_balance_update_writes_wallet_tick(self):
        self.priv.on_message("balanceUpdate",
                             {"walletBalance": "1486.72",
                              "inrBalance": "1486.72",
                              "marginBalance": "1387.75"})
        ticks = [json.loads(l) for l in self.wallet.read_text().splitlines()]
        self.assertEqual(len(ticks), 1)
        self.assertEqual(ticks[0]["reason"], "balanceUpdate")
        self.assertEqual(ticks[0]["walletBalance"], 1486.72)

    def test_gap_then_backfill_upserts_order_history(self):
        # simulate a missed window: fake REST order-history returns rows
        fake = _FakeClient(orders=[make_fill_row(9200), make_fill_row(9201)])
        self.priv._client = WrappedClient(fake, RestCounter())
        added = self.priv.backfill_orders()
        self.assertEqual(added, 2)
        stored = [json.loads(l) for l in self.fills.read_text().splitlines()]
        self.assertEqual({s["id"] for s in stored}, {9200, 9201})


class _FakeClient:
    """Wire-level fake for the REST wrapper."""

    def __init__(self, orders=None):
        self.orders = orders or []

    def get(self, path, params=None):
        if "order-history" in path:
            return {"data": self.orders}
        return {}

    def post(self, path, payload=None):
        return {"listenKey": "key-test-1234"}

    def delete(self, path, payload=None):
        return b"Listen key deleted successfully."

    def futures_wallet(self, margin_asset):
        return {"walletBalance": "1486.72"}

    def positions(self, status, symbol):
        return []


def time_now():
    import time
    return time.time()


class WalletSnapshotterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.out = self.dir / "wallet_ticks.jsonl"
        self.fake = _FakeClient()
        self.snap = WalletSnapshotter(
            client=WrappedClient(self.fake, RestCounter()),
            symbol="SOLINR", margin_asset="INR", out_file=self.out,
            log_path=self.dir / "bot.log",
        )

    def test_snapshot_writes_all_balance_fields(self):
        self.snap.snapshot("test")
        tick = json.loads(self.out.read_text().splitlines()[0])
        self.assertEqual(tick["reason"], "test")
        self.assertEqual(tick["walletBalance"], 1486.72)
        self.assertIn("ts", tick)


if __name__ == "__main__":
    unittest.main()
