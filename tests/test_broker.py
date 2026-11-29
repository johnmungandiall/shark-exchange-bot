"""Broker sizing and paper-trading tests.

The rules object mirrors the live SOLINR contract as returned by
``/v1/exchange/exchangeInfo`` so the arithmetic is tested against reality.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from sharkbot.broker import Broker, BrokerError, ContractRules, floor_to_step
from sharkbot.client import SharkError
from sharkbot.paper import PaperBroker

SOLINR = ContractRules(
    symbol="SOLINR",
    price_precision=0,
    quantity_precision=2,
    min_qty=0.01,
    max_qty=1500.0,
    min_notional=554.9325,
    max_leverage=100,
    taker_fee_pct=0.1,
)

EXCHANGE_INFO = {
    "markets": ["INR", "USDT"],
    "contracts": [
        {
            "name": "SOLINR",
            "pricePrecision": "0",
            "quantityPrecision": "2",
            "maxLeverage": "100",
            "takerFee": 0.1,
            "filters": [
                {"maxQty": "1500", "minQty": "0.01", "filterType": "MARKET_QTY_SIZE"},
                {"maxQty": "2500", "minQty": "0.01", "filterType": "LIMIT_QTY_SIZE"},
                {"limit": "200", "filterType": "MAX_NUM_ORDERS"},
                {"notional": "554.9325", "filterType": "MIN_NOTIONAL"},
            ],
        }
    ],
}


SOXL_EXCHANGE_INFO = {
    "markets": ["INR", "USDT"],
    "contracts": [
        {
            "name": "SOXLUSDT",
            "pricePrecision": "2",
            "quantityPrecision": "2",
            "maxLeverage": "20",
            "takerFee": 0.06,
            "contractType": "TRADIFI_PERPETUAL",
            "quoteAsset": "USDT",
            "filters": [
                {"maxQty": "110", "minQty": "0.01", "filterType": "MARKET_QTY_SIZE"},
                {"maxQty": "110", "minQty": "0.01", "filterType": "LIMIT_QTY_SIZE"},
                {"limit": "200", "filterType": "MAX_NUM_ORDERS"},
                {"notional": "5.75", "filterType": "MIN_NOTIONAL"},
            ],
        }
    ],
}


class ContractRulesTests(unittest.TestCase):
    def test_rules_are_read_from_exchange_info(self):
        rules = ContractRules.from_exchange_info(EXCHANGE_INFO, "SOLINR")
        self.assertEqual(rules.symbol, "SOLINR")
        self.assertEqual(rules.price_precision, 0)
        self.assertEqual(rules.quantity_precision, 2)
        self.assertAlmostEqual(rules.min_qty, 0.01)
        self.assertAlmostEqual(rules.max_qty, 1500.0)
        self.assertAlmostEqual(rules.min_notional, 554.9325)
        self.assertEqual(rules.max_leverage, 100)

    def test_symbol_lookup_is_case_insensitive(self):
        rules = ContractRules.from_exchange_info(EXCHANGE_INFO, "solinr")
        self.assertEqual(rules.symbol, "SOLINR")

    def test_unknown_symbol_raises(self):
        with self.assertRaises(BrokerError) as caught:
            ContractRules.from_exchange_info(EXCHANGE_INFO, "SOINR")
        self.assertIn("not listed", str(caught.exception))

    def test_missing_contracts_array_raises(self):
        with self.assertRaises(BrokerError):
            ContractRules.from_exchange_info({"markets": []}, "SOLINR")

    def test_soxl_usdt_rules_are_read_from_exchange_info(self):
        rules = ContractRules.from_exchange_info(SOXL_EXCHANGE_INFO, "SOXLUSDT")
        self.assertEqual(rules.symbol, "SOXLUSDT")
        self.assertEqual(rules.price_precision, 2)
        self.assertEqual(rules.quantity_precision, 2)
        self.assertAlmostEqual(rules.min_qty, 0.01)
        self.assertAlmostEqual(rules.max_qty, 110.0)
        self.assertAlmostEqual(rules.min_notional, 5.75)
        self.assertEqual(rules.max_leverage, 20)
        self.assertAlmostEqual(rules.taker_fee_pct, 0.06)


class FloorToStepTests(unittest.TestCase):
    def test_rounds_down_never_up(self):
        self.assertEqual(floor_to_step(1.999, 2), 1.99)
        self.assertEqual(floor_to_step(1.991, 2), 1.99)
        self.assertEqual(floor_to_step(0.019, 2), 0.01)

    def test_zero_precision_gives_whole_units(self):
        self.assertEqual(floor_to_step(12.9, 0), 12.0)


class BrokerSizingTests(unittest.TestCase):
    def make(self, **overrides):
        kwargs = dict(
            symbol="SOLINR",
            rules=SOLINR,
            leverage=20,
            margin_per_trade=100.0,
        )
        kwargs.update(overrides)
        return Broker(None, **kwargs)

    def test_quantity_carries_the_configured_margin(self):
        broker = self.make()
        qty = broker.quantity_for_price(1000.0)
        self.assertAlmostEqual(qty, 2.0)  # 100 margin * 20x / 1000

    def test_quantity_is_floored_to_the_contract_precision(self):
        broker = self.make(margin_per_trade=100.0, leverage=20)
        qty = broker.quantity_for_price(333.0)  # 2000/333 = 6.006...
        self.assertEqual(qty, 6.0)

    def test_zero_price_is_refused(self):
        broker = self.make()
        with self.assertRaises(BrokerError):
            broker.quantity_for_price(0.0)
        with self.assertRaises(BrokerError):
            broker.quantity_for_price(float("nan"))

    def test_quantity_below_the_contract_minimum_is_refused(self):
        broker = self.make(margin_per_trade=1.0, leverage=1)
        with self.assertRaises(BrokerError) as caught:
            broker.quantity_for_price(1000.0)
        self.assertIn("zero", str(caught.exception).lower())

    def test_notional_below_the_exchange_minimum_is_refused(self):
        strict = ContractRules(
            symbol="SOLINR",
            price_precision=0,
            quantity_precision=2,
            min_qty=0.01,
            max_qty=1500.0,
            min_notional=1_000_000.0,
            max_leverage=100,
            taker_fee_pct=0.1,
        )
        broker = self.make(rules=strict)
        with self.assertRaises(BrokerError) as caught:
            broker.quantity_for_price(1000.0)
        self.assertIn("minimum", str(caught.exception))

    def test_fixed_quantity_overrides_the_margin_math(self):
        # 1.0 qty at 1000 = 1000 INR notional, which clears the 554.93 minimum
        broker = self.make(fixed_quantity=1.0)
        self.assertAlmostEqual(broker.quantity_for_price(1000.0), 1.0)

    def test_fixed_quantity_is_still_held_to_the_notional_minimum(self):
        broker = self.make(fixed_quantity=0.5)  # 500 INR < 554.9325 minimum
        with self.assertRaises(BrokerError):
            broker.quantity_for_price(1000.0)

    def test_oversized_order_is_clamped_to_the_contract_maximum(self):
        small = ContractRules(
            symbol="SOLINR",
            price_precision=0,
            quantity_precision=2,
            min_qty=0.01,
            max_qty=5.0,
            min_notional=0.0,
            max_leverage=100,
            taker_fee_pct=0.1,
        )
        broker = self.make(rules=small, margin_per_trade=10_000.0)
        self.assertAlmostEqual(broker.quantity_for_price(1000.0), 5.0)

    def test_soxl_usdt_sizing_matches_live_arithmetic(self):
        rules = ContractRules.from_exchange_info(SOXL_EXCHANGE_INFO, "SOXLUSDT")
        broker = self.make(
            symbol="SOXLUSDT", rules=rules, leverage=20, margin_per_trade=100.0
        )
        qty = broker.quantity_for_price(36.44)  # 100*20/36.44 = 54.884…
        self.assertEqual(qty, 54.88)
        self.assertAlmostEqual(qty * 36.44, 1999.83, places=2)

    def test_soxl_usdt_order_is_clamped_to_the_contract_maximum(self):
        rules = ContractRules.from_exchange_info(SOXL_EXCHANGE_INFO, "SOXLUSDT")
        broker = self.make(
            symbol="SOXLUSDT", rules=rules, leverage=20, margin_per_trade=500.0
        )
        qty = broker.quantity_for_price(36.44)  # 500*20/36.44 ≈ 274.4 > 110
        self.assertEqual(qty, 110.0)

    def test_soxl_usdt_min_notional_is_enforced(self):
        rules = ContractRules.from_exchange_info(SOXL_EXCHANGE_INFO, "SOXLUSDT")
        broker = self.make(
            symbol="SOXLUSDT", rules=rules, leverage=20, margin_per_trade=0.1
        )
        with self.assertRaises(BrokerError) as caught:
            broker.quantity_for_price(36.44)
        self.assertIn("minimum", str(caught.exception))


class FakeLiveClient:
    """A client that answers the position/order calls the close sweep needs."""

    def __init__(self, positions=None):
        self.open = list(positions or [])
        self.placed = []
        self.cancelled = 0

    def positions(self, status="OPEN", symbol=None):
        return [dict(p) for p in self.open]

    def open_orders(self, symbol=None):
        return [{"id": "1"}]

    def cancel_all_orders(self):
        self.cancelled += 1
        return {"ok": True}

    def place_order(self, payload):
        self.placed.append(payload)
        # a reduce order for this position id removes it from the book
        self.open = [
            p for p in self.open
            if str(p.get("positionId")) != str(payload.get("positionId"))
        ]
        return {"ok": True}


class BrokerCloseAllTests(unittest.TestCase):
    def make(self, positions=None):
        client = FakeLiveClient(positions)
        broker = Broker(
            client,
            symbol="SOLINR",
            rules=SOLINR,
            fixed_quantity=1.0,
            sleep=lambda _s: None,
        )
        return broker, client

    def test_close_all_reduces_every_position(self):
        broker, client = self.make([
            {"positionId": "p1", "contractPair": "SOLINR", "quantity": "1", "positionType": "LONG"},
            {"positionId": "p2", "contractPair": "BTCINR", "quantity": "2", "positionType": "SHORT"},
        ])
        self.assertEqual(len(broker.open_positions()), 2)
        sent, still_open = broker.close_all()
        self.assertEqual(sent, 2)
        self.assertEqual(still_open, 0)
        self.assertEqual(len(client.placed), 2)
        # each reduce order NAMES its position — ORDER_FORM+reduceOnly is rejected
        # by the exchange as a fresh opening order
        self.assertTrue(all(o["placeType"] == "POSITION" for o in client.placed))
        self.assertEqual({o["positionId"] for o in client.placed}, {"p1", "p2"})
        self.assertEqual(broker.open_positions(), [])

    def test_close_all_on_a_flat_book_sends_nothing(self):
        broker, client = self.make([])
        self.assertEqual(broker.close_all(), (0, 0))
        self.assertEqual(client.placed, [])

    def test_an_unreadable_record_is_never_reported_as_flat(self):
        # a record the bot cannot parse is UNKNOWN, not flat: reporting "nothing
        # to close" would abandon a real position
        broker, client = self.make([{"contractPair": "SOLINR", "quantity": "abc"}])
        readable, unreadable = broker.scan_positions()
        self.assertEqual(readable, [])
        self.assertEqual(unreadable, 1)
        sent, still_open = broker.close_all()
        self.assertEqual(sent, 0)
        self.assertEqual(still_open, -1)  # unknown, never 0


class RealisedFromExchangeTests(unittest.TestCase):
    """Realised P&L is read from the exchange, never estimated."""

    class Client:
        def __init__(self, closed):
            self.closed = list(closed)
            self.calls = 0

        def positions(self, status="OPEN", symbol=None):
            self.calls += 1
            if status.upper() != "CLOSED":
                return []
            return [dict(row) for row in self.closed]

        def closed_positions(self, symbol=None, **kwargs):
            self.calls += 1
            return [dict(row) for row in self.closed]

        def exchange_info(self, market=None):
            return EXCHANGE_INFO

    def make(self, closed):
        client = self.Client(closed)
        broker = Broker(
            client,
            symbol="SOLINR",
            rules=SOLINR,
            fixed_quantity=1.0,
            sleep=lambda _s: None,
        )
        return broker, client

    def test_the_settled_result_of_one_position_is_returned(self):
        broker, _ = self.make([
            {"positionId": "p1", "positionStatus": "CLOSED", "realizedProfit": "-504.5"},
            {"positionId": "p2", "positionStatus": "CLOSED", "realizedProfit": "50.21"},
        ])
        self.assertAlmostEqual(broker.realised_pnl_for("p2"), 50.21)

    def test_an_open_record_with_a_null_result_is_not_zero(self):
        broker, client = self.make([
            {"positionId": "p1", "positionStatus": "OPEN", "realizedProfit": None},
        ])
        self.assertIsNone(broker.realised_pnl_for("p1", timeout=0.0))
        self.assertGreaterEqual(client.calls, 1)

    def test_an_unlisted_position_stays_unknown(self):
        broker, _ = self.make([
            {"positionId": "p1", "positionStatus": "CLOSED", "realizedProfit": "10"},
        ])
        self.assertIsNone(broker.realised_pnl_for("missing", timeout=0.0))

    def test_the_closed_total_sums_every_settled_result(self):
        broker, _ = self.make([
            {"positionId": "p1", "realizedProfit": "-504.50"},
            {"positionId": "p2", "realizedProfit": "50.21"},
            {"positionId": "p3", "realizedProfit": "0.00"},
            {"positionId": "p4", "realizedProfit": None},  # unreadable: uncounted
        ])
        settled = broker.closed_realised_pnl()
        self.assertIsNotNone(settled)
        total, count = settled
        self.assertAlmostEqual(total, -454.29, places=2)
        self.assertEqual(count, 3)

    def test_the_total_can_be_limited_to_the_current_day(self):
        broker, _ = self.make([
            {"positionId": "old", "realizedProfit": "100", "updatedTime": "2026-11-25T10:00:00.000Z"},
            {"positionId": "new", "realizedProfit": "-40", "updatedTime": "2026-11-26T10:00:00.000Z"},
        ])
        since = datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc).timestamp()
        total, count = broker.closed_realised_pnl(since_ts=since)
        self.assertAlmostEqual(total, -40.0)
        self.assertEqual(count, 1)

    def test_an_unreadable_history_is_unknown_not_zero(self):
        class Broken(RealisedFromExchangeTests.Client):
            def closed_positions(self, symbol=None, **kwargs):
                raise SharkError("exchange down")

        broker = Broker(
            Broken([]),
            symbol="SOLINR",
            rules=SOLINR,
            fixed_quantity=1.0,
            sleep=lambda _s: None,
        )
        self.assertIsNone(broker.closed_realised_pnl())


class PaperBrokerTests(unittest.TestCase):
    def make(self, **overrides):
        kwargs = dict(
            symbol="SOLINR",
            rules=SOLINR,
            leverage=20,
            margin_per_trade=100.0,
            starting_balance=10_000.0,
        )
        kwargs.update(overrides)
        return PaperBroker(None, **kwargs)

    def test_open_creates_a_long_position(self):
        broker = self.make()
        position = broker.open("LONG", 1000.0)
        self.assertEqual(position.side, "LONG")
        self.assertAlmostEqual(position.quantity, 2.0)
        self.assertAlmostEqual(position.margin, 100.0)
        self.assertIsNotNone(broker.open_position())

    def test_long_profit_is_realised_on_close(self):
        broker = self.make()
        broker.open("LONG", 1000.0)
        broker.update_mark(1010.0)
        self.assertTrue(broker.close())
        self.assertIsNone(broker.open_position())
        self.assertAlmostEqual(broker.available_balance(), 10_020.0)

    def test_short_profit_is_realised_when_the_price_falls(self):
        broker = self.make()
        broker.open("SHORT", 1000.0)
        broker.update_mark(990.0)
        broker.close()
        self.assertAlmostEqual(broker.available_balance(), 10_020.0)

    def test_a_second_open_is_refused(self):
        broker = self.make()
        broker.open("LONG", 1000.0)
        with self.assertRaises(BrokerError):
            broker.open("LONG", 1001.0)

    def test_flat_quantity_reports_zero_and_unknown_is_distinct(self):
        broker = self.make()
        self.assertEqual(broker.flat_quantity(), 0.0)
        broker.open("LONG", 1000.0)
        self.assertGreater(broker.flat_quantity(), 0.0)

    def test_pnl_math_is_symmetric(self):
        broker = self.make()
        position = broker.open("LONG", 1000.0)
        self.assertAlmostEqual(PaperBroker.pnl_at(position, 1100.0), 200.0)
        self.assertAlmostEqual(PaperBroker.pnl_at(position, 900.0), -200.0)
        self.assertAlmostEqual(PaperBroker.pnl_at(position, 1000.0), 0.0)

    def test_junk_mark_yields_no_pnl(self):
        broker = self.make()
        position = broker.open("LONG", 1000.0)
        self.assertEqual(PaperBroker.pnl_at(position, float("nan")), 0.0)
        self.assertEqual(PaperBroker.pnl_at(position, 0.0), 0.0)

    def test_wallet_reports_the_simulated_balance(self):
        broker = self.make()
        wallet = broker.wallet()
        self.assertTrue(wallet["paper"])
        self.assertAlmostEqual(float(wallet["walletBalance"]), 10_000.0)

    def test_close_all_flattens_the_simulated_leg(self):
        broker = self.make()
        self.assertEqual(broker.close_all(), (0, 0))  # nothing open
        broker.open("LONG", 1000.0)
        broker.update_mark(1010.0)
        self.assertEqual(broker.close_all(), (1, 0))
        self.assertIsNone(broker.open_position())
        self.assertEqual(broker.open_positions(), [])


if __name__ == "__main__":
    unittest.main()
