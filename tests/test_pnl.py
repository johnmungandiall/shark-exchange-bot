"""Phase 4 — unit tests for the Exchange-Reconciled P&L module.

Hand-calculated expectations, paise-level:
  (a) single buy + sell (futures)
  (b) partial fills
  (c) averaging up/down (weighted-average vs FIFO)
  (d) short option expiring OTM (EXPIRY_SETTLEMENT, no exercise STT)
  (e) long option expiring ITM (exercise STT on intrinsic value)
  (f) lot-size multiples
  (g) charges rounding (paise, half-up) + full charge breakdown
Plus: fill-ledger filtering/dedupe, per-expiry summary, reconciliation
tolerances (Rs 1/trade, Rs 10/day) against exchange-provided numbers.
"""
import unittest

from sharkbot.pnl import (
    Fill,
    PositionEngine,
    _round_paise,
    apply_charges,
    build_summaries,
    fills_from_order_history,
    group_fills_by_position,
    net_of_charges,
    reconcile_day_vs_wallet_delta,
    reconcile_vs_closed_positions,
    settle_expiry,
)

FILL_TS = "2026-11-27T10:00:00.000Z"


def fill(side, qty, price, oid, ts=FILL_TS, pos="p1", symbol="SOLINR"):
    return Fill(
        order_id=str(oid),
        client_order_id=f"c-{oid}",
        symbol=symbol,
        side=side,
        qty=qty,
        price=price,
        ts=ts,
        position_id=pos,
        device_type="API",
        order_type="MARKET",
        status="FILLED",
        leverage=20,
        reduce_only=False,
    )


class FillLedgerTests(unittest.TestCase):
    def test_only_filled_orders_become_fills_and_dedupe_by_id(self):
        rows = [
            {"id": "1", "status": "FILLED", "executedQty": "2.5", "avgPrice": "100",
             "side": "BUY", "symbol": "SOLINR", "updatedAt": FILL_TS,
             "clientOrderId": "a", "positionId": "p", "deviceType": "API",
             "type": "MARKET", "leverage": 20, "reduceOnly": False},
            {"id": "1", "status": "FILLED", "executedQty": "2.5", "avgPrice": "100",
             "side": "BUY", "symbol": "SOLINR", "updatedAt": FILL_TS,
             "clientOrderId": "a", "positionId": "p", "deviceType": "API",
             "type": "MARKET", "leverage": 20, "reduceOnly": False},  # dup id
            {"id": "2", "status": "NEW", "executedQty": "2.5", "avgPrice": "100",
             "side": "BUY", "symbol": "SOLINR", "updatedAt": FILL_TS,
             "clientOrderId": "b", "positionId": "p", "deviceType": "API",
             "type": "MARKET", "leverage": 20, "reduceOnly": False},
            {"id": "3", "status": "FILLED", "executedQty": "0", "avgPrice": "100",
             "side": "SELL", "symbol": "SOLINR", "updatedAt": FILL_TS,
             "clientOrderId": "c", "positionId": "p", "deviceType": "API",
             "type": "MARKET", "leverage": 20, "reduceOnly": False},
        ]
        fills = fills_from_order_history(rows)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].order_id, "1")


class RealisedWeightedAverageTests(unittest.TestCase):
    def test_a_single_buy_sell_futures(self):
        eng = PositionEngine("SOLINR")
        trades, open_pos = eng.realised_weighted_average(
            [fill("BUY", 10, 100.0, 1), fill("SELL", 10, 110.0, 2)]
        )
        self.assertIsNone(open_pos)
        self.assertEqual(len(trades), 1)
        t = trades[0]
        self.assertEqual(t.gross, 100.0)
        self.assertEqual(t.method, "weighted-average")
        # charges at 2026-11-27: STT futures sell 0.05% * 1100 = 0.55
        charges = apply_charges(t, as_of="2026-11-27")
        self.assertEqual(charges["stt"], 0.55)
        self.assertEqual(charges["exchange_txn"], 0.04)  # 0.00183% * 2100
        self.assertEqual(charges["sebi"], 0.00)  # 0.0001% * 2100 -> 0.0021
        self.assertEqual(charges["stamp"], 0.00)
        self.assertEqual(charges["gst"], 0.01)  # 18% of (0 + 0.04 + 0.00)
        self.assertEqual(net_of_charges(t, charges), 99.40)

    def test_b_partial_fills(self):
        eng = PositionEngine("SOLINR")
        trades, open_pos = eng.realised_weighted_average(
            [
                fill("BUY", 5, 100.0, 1),
                fill("BUY", 5, 102.0, 2),
                fill("SELL", 10, 105.0, 3),
            ]
        )
        self.assertIsNone(open_pos)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].gross, 40.0)  # (105 - 101) * 10
        self.assertEqual(trades[0].qty, 10)

    def test_c_averaging_down_weighted_vs_fifo(self):
        eng = PositionEngine("SOLINR")
        fills = [
            fill("BUY", 10, 100.0, 1),
            fill("BUY", 10, 90.0, 2),
            fill("SELL", 20, 95.0, 3),
        ]
        wa_trades, _ = eng.realised_weighted_average(fills)
        fifo_trades, _ = eng.realised_fifo_full(fills)
        self.assertEqual(sum(t.gross for t in wa_trades), 0.0)  # avg 95
        self.assertEqual(sum(t.gross for t in fifo_trades), 0.0)  # -50 + 50

    def test_c2_averaging_up_weighted(self):
        eng = PositionEngine("SOLINR")
        trades, _ = eng.realised_weighted_average(
            [
                fill("BUY", 10, 100.0, 1),
                fill("BUY", 10, 110.0, 2),
                fill("SELL", 20, 115.0, 3),
            ]
        )
        self.assertEqual(sum(t.gross for t in trades), 200.0)  # (115-105)*20

    def test_partial_close_keeps_average(self):
        eng = PositionEngine("SOLINR")
        trades, open_pos = eng.realised_weighted_average(
            [
                fill("BUY", 10, 100.0, 1),
                fill("BUY", 10, 120.0, 2),
                fill("SELL", 10, 110.0, 3),
            ]
        )
        self.assertEqual(len(trades), 1)
        # weighted average entry is 110; selling 10 @ 110 realises 0
        self.assertEqual(trades[0].gross, 0.0)
        self.assertIsNotNone(open_pos)
        self.assertEqual(open_pos.qty, 10)
        self.assertEqual(open_pos.avg_price, 110.0)


class ExpirySettlementTests(unittest.TestCase):
    def test_d_short_option_otm_expiry(self):
        eng = PositionEngine("NIFTY25000CE", lot_size=65)
        # open short: sell one lot at 50
        _, open_pos = eng.realised_weighted_average(
            [fill("SELL", 1, 50.0, 1, pos="p-short")]
        )
        self.assertEqual(open_pos.side, "SHORT")
        self.assertEqual(open_pos.qty, 65)
        trades = settle_expiry(
            eng, open_pos, settlement_price=24000.0, as_of="2026-11-27"
        )
        self.assertEqual(len(trades), 1)
        t = trades[0]
        self.assertEqual(t.tag, "EXPIRY_SETTLEMENT")
        self.assertEqual(t.gross, 3250.0)  # (50 - 0) * 65
        self.assertEqual(t.charges["stt"], 0.0)  # no exercise STT for short/OTM

    def test_e_long_option_itm_expiry_with_exercise_stt(self):
        eng = PositionEngine("NIFTY25000CE", lot_size=65)
        _, open_pos = eng.realised_weighted_average(
            [fill("BUY", 1, 50.0, 1, pos="p-long")]
        )
        trades = settle_expiry(
            eng, open_pos, settlement_price=26000.0, as_of="2026-11-27"
        )
        self.assertEqual(len(trades), 1)
        t = trades[0]
        # intrinsic = 1000, realised = (1000 - 50) * 65 = 61750
        self.assertEqual(t.gross, 61750.0)
        # exercise STT = 0.15% * (1000 * 65) = 97.50
        self.assertEqual(t.charges["stt"], 97.50)

    def test_f_lot_size_multiples(self):
        eng = PositionEngine("BANKNIFTY27000CE", lot_size=75)
        trades, _ = eng.realised_weighted_average(
            [
                fill("BUY", 2, 100.0, 1),
                fill("SELL", 2, 105.0, 2),
            ]
        )
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].qty, 150)  # 2 lots * 75
        self.assertEqual(trades[0].gross, 750.0)  # 5 * 150


class ChargesRoundingTests(unittest.TestCase):
    def test_g_paise_half_up_rounding(self):
        self.assertEqual(_round_paise(0.005), 0.01)
        self.assertEqual(_round_paise(0.0049), 0.00)
        self.assertEqual(_round_paise(6.235515), 6.24)
        self.assertEqual(_round_paise(14.625), 14.63)

    def test_g_full_charge_breakdown_options(self):
        # example from the NSE circular summary: buy 1 lot @120, sell @150,
        # lot 65 → premium turnover 7800 + 9750 = 17550
        t = Fill(
            order_id="1", client_order_id="c", symbol="NIFTY25000CE",
            side="SELL", qty=65, price=150.0, ts=FILL_TS,
            position_id="p", device_type="API", order_type="MARKET",
            status="FILLED",
        )
        # build a Trade directly to isolate charges
        from sharkbot.pnl import Trade
        trade = Trade(
            symbol="NIFTY25000CE", side="LONG", qty=65,
            entry=120.0, exit=150.0, gross=1950.0,
            method="weighted-average", kind="options",
        )
        charges = apply_charges(trade, as_of="2026-11-27")
        self.assertEqual(charges["exchange_txn"], 6.24)  # 0.03553% * 17550
        self.assertEqual(charges["sebi"], 0.02)  # 0.0001% * 17550
        self.assertEqual(charges["stamp"], 0.23)  # 0.003% * 7800
        self.assertEqual(charges["stt"], 14.63)  # 0.15% * 9750
        self.assertEqual(charges["gst"], 1.13)  # 18% * (0+6.24+0.02)
        self.assertEqual(net_of_charges(trade, charges), 1927.75)


class SummariesTests(unittest.TestCase):
    def test_per_expiry_summary_only_counts_expiry_trades(self):
        eng = PositionEngine("NIFTY25000CE", lot_size=65)
        _, open_pos = eng.realised_weighted_average(
            [fill("BUY", 1, 50.0, 1, pos="p")]
        )
        expiry_trades = settle_expiry(
            eng, open_pos, settlement_price=26000.0, as_of="2026-11-27"
        )
        days, expiries = build_summaries(expiry_trades)
        self.assertIn("NIFTY25000CE", expiries)
        self.assertEqual(expiries["NIFTY25000CE"].trades, 1)
        self.assertEqual(expiries["NIFTY25000CE"].gross, 61750.0)


    def test_short_entry_exit_attribution_matches_chronology(self):
        # SHORT round trip: SELL opens @7042, BUY closes @7048 → exit_avg must
        # be 7048 (entry 7042), not the SELL price. Regression for the qty-
        # majority tie-break that mislabeled exit for short positions.
        f1 = fill("SELL", 2.83, 7042.0, 1, pos="p-short")
        f2 = fill("BUY", 2.83, 7048.0, 2, pos="p-short")
        groups = group_fills_by_position([f1, f2])
        g = groups["p-short"]
        self.assertEqual(g.entry_avg, 7042.0)
        self.assertEqual(g.exit_avg, 7048.0)
        self.assertTrue(g.complete)
        eng = PositionEngine("SOLINR")
        trades, _ = eng.realised_weighted_average([f1, f2])
        self.assertEqual(round(sum(t.gross for t in trades), 2), -16.98)

    def test_long_entry_exit_attribution_matches_chronology(self):
        f1 = fill("BUY", 10, 100.0, 1, pos="p-long")
        f2 = fill("SELL", 10, 110.0, 2, pos="p-long")
        groups = group_fills_by_position([f1, f2])
        g = groups["p-long"]
        self.assertEqual(g.entry_avg, 100.0)
        self.assertEqual(g.exit_avg, 110.0)


class ReconciliationTests(unittest.TestCase):
    def test_trade_level_tolerance(self):
        # ours: -16.98 for position p1; exchange: -16.98 -> no mismatch
        eng = PositionEngine("SOLINR")
        trades, _ = eng.realised_weighted_average(
            [fill("BUY", 10, 100.0, 1, pos="p1"),
             fill("SELL", 10, 98.302, 2, pos="p1")]
        )
        closed = [{"positionId": "p1", "realizedProfit": -16.98}]
        mismatches = reconcile_vs_closed_positions(trades, closed)
        self.assertEqual(mismatches, [])

        # introduce a > Rs 1 difference
        trades2, _ = eng.realised_weighted_average(
            [fill("BUY", 10, 100.0, 1, pos="p1"),
             fill("SELL", 10, 98.0, 2, pos="p1")]
        )
        mismatches2 = reconcile_vs_closed_positions(trades2, closed)
        self.assertEqual(len(mismatches2), 1)
        self.assertGreater(abs(mismatches2[0]["diff"]), 1.0)

    def test_day_level_wallet_delta_tolerance(self):
        want = reconcile_day_vs_wallet_delta(
            "2026-11-27", 99.40, 0.0, 1000.0, 1099.40
        )
        self.assertEqual(want["status"], "ok")

        mismatch = reconcile_day_vs_wallet_delta(
            "2026-11-27", 99.40, 0.0, 1000.0, 1088.0
        )
        self.assertEqual(mismatch["status"], "mismatch")
        self.assertGreater(abs(mismatch["diff"]), 10.0)

        no_baseline = reconcile_day_vs_wallet_delta(
            "2026-11-27", 99.40, 0.0, None, 1099.40
        )
        self.assertEqual(no_baseline["status"], "no-start-baseline")


if __name__ == "__main__":
    unittest.main()
