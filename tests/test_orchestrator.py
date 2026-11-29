"""Orchestrator wiring tests — paper broker + fake feed, no network at all.

These cover the behaviour that only shows up once the pieces are joined:
entry blocking keeps the line, a square-off keeps the engine suppressed, a feed
outage reconciles against the broker book, and the target ladder restarts only
after a confirmed flat book.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sharkbot.broker import BrokerError
from sharkbot.config import BotConfig
from sharkbot.engine import Decision, EngineParams, IndexCrossEngine, Side, SideMode
from sharkbot.feed import Tick
from sharkbot.guards import (
    AdverseStop,
    FeedWatchdog,
    GuardSet,
    OutageTracker,
    TargetLadder,
    TradingWindow,
)
from sharkbot.orchestrator import Orchestrator
from sharkbot.chartlog import ChartLog
from sharkbot.paper import PaperBroker
from sharkbot.state import StateStore


class FakeFeed:
    """Feeds a scripted list of prices; ``None`` means 'read failed'."""

    def __init__(self, clock) -> None:
        self.prices: list[float | None] = []
        self.clock = clock
        self.symbol = "SOLINR"
        self.reads = 0
        self.failures = 0
        self.last_error = None

    def push(self, *prices) -> None:
        self.prices.extend(prices)

    def read(self):
        self.reads += 1
        if not self.prices:
            return None
        price = self.prices.pop(0)
        if price is None:
            self.failures += 1
            return None
        return Tick(price=price, at=self.clock(), symbol=self.symbol, raw={})


class Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


RULES = {
    "markets": ["INR"],
    "contracts": [
        {
            "name": "SOLINR",
            "pricePrecision": "0",
            "quantityPrecision": "2",
            "maxLeverage": "100",
            "takerFee": 0.1,
            "filters": [
                {"maxQty": "1500", "minQty": "0.01", "filterType": "MARKET_QTY_SIZE"},
                {"notional": "554.9325", "filterType": "MIN_NOTIONAL"},
            ],
        }
    ],
}


class FakeClient:
    def __init__(self) -> None:
        self.orders: list[dict] = []

    def exchange_info(self, market=None):
        return RULES

    def ticker(self, symbol):
        return {"c": "1000"}

    def place_order(self, payload):
        self.orders.append(payload)
        return {"ok": True}


def build(tmp: Path, *, price: float = 1000.0, live: bool = False, ladder=None, window=None, perf_log=None, chart_log=None):
    clock = Clock()
    feed = FakeFeed(clock)
    client = FakeClient()
    broker = PaperBroker(
        client,
        symbol="SOLINR",
        margin_asset="INR",
        leverage=20,
        margin_per_trade=100.0,
        starting_balance=10_000.0,
        fixed_quantity=1.0,
    )
    config = BotConfig(
        api_key="k",
        api_secret="s",
        symbol="SOLINR",
        margin_asset="INR",
        leverage=20,
        margin_per_trade_inr=100.0,
        fixed_quantity=1.0,
        live=live,
        state_file=tmp / "state.json",
        log_file=tmp / "bot.log",
        poll_interval_s=1.0,
        engine=EngineParams(
            offset_pct=0.005,
            trail_pct=0.0,
            bottom_trail_pct=0.0,
            seed_ticks=1,
            entry_zone_pct=0.0,
            entry_zone_timeout_s=0.0,
            entry_delay_s=0.0,
            exit_delay_s=0.0,
            flip_on_opposite=False,
            side_mode=SideMode.BOTH,
        ),
    )
    guards = GuardSet(
        feed=FeedWatchdog(freeze_after_s=600.0),
        outage=OutageTracker(gap_s=3.0, giveup_s=15.0),
        adverse=AdverseStop(enabled=False),
        ladder=ladder or TargetLadder(enabled=False),
        window=window or TradingWindow(),
    )
    orchestrator = Orchestrator(
        config,
        client=client,
        broker=broker,
        feed=feed,
        engine=IndexCrossEngine(config.engine),
        guards=guards,
        store=StateStore(config.state_file),
        clock=clock,
        sleep=lambda _s: None,
        log=lambda _m: None,
        perf_log=perf_log,
        chart_log=chart_log,
    )
    return orchestrator, feed, clock, broker, client


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_breakout_opens_a_paper_position(self):
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        self.assertIs(bot.engine.side, Side.NONE)
        feed.push(1000.5)  # > base * 1.00005
        clock.advance(1)
        result = bot.cycle()
        self.assertIs(result.decision, Decision.ENTER_CALL)
        self.assertEqual(result.action, "entered-long")
        position = broker.open_position()
        self.assertIsNotNone(position)
        self.assertEqual(position.side, "LONG")

    def test_base_line_return_closes_the_position(self):
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        feed.push(1000.5)
        clock.advance(1)
        bot.cycle()
        self.assertIsNotNone(broker.open_position())
        feed.push(1000.0)
        clock.advance(1)
        result = bot.cycle()
        self.assertIs(result.decision, Decision.EXIT)
        self.assertIn("closed", result.action or "")
        self.assertIsNone(broker.open_position())

    def test_entry_blocked_keeps_the_line_and_opens_nothing(self):
        window = TradingWindow(start="09:15:00", end="09:16:00")
        bot, feed, clock, broker, _ = build(self.tmp, window=window)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        baseline = bot.engine.baseline
        feed.push(1000.5)
        clock.advance(1)
        result = bot.cycle()
        self.assertIn("entry-blocked", result.action or "")
        self.assertIsNone(broker.open_position())
        # the line survives: only the entry was gated
        self.assertEqual(bot.engine.baseline, baseline)
        self.assertIs(bot.engine.side, Side.NONE)

    def test_exit_is_never_blocked_by_the_window(self):
        window = TradingWindow(start="09:15:00", end="09:16:00")
        bot, feed, clock, broker, _ = build(self.tmp, window=window)
        bot.bootstrap()
        # open a position while the window would allow it, then close outside it
        feed.push(1000.0)
        bot.cycle()
        bot.guards.window = TradingWindow(start="00:00:00", end="00:00:01")
        feed.push(1000.5)
        clock.advance(1)
        bot.cycle()
        self.assertIsNone(broker.open_position())  # entry blocked
        # now force an open position and confirm the exit still fires
        broker.open("LONG", 1000.0)
        bot.engine.seed(1000.0, Side.CALL, 1000.0)
        feed.push(999.0)
        clock.advance(1)
        result = bot.cycle()
        self.assertIs(result.decision, Decision.EXIT)
        self.assertIn("closed", result.action or "")
        self.assertIsNone(broker.open_position())

    def test_feed_outage_with_a_flat_book_resets_the_engine(self):
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        # engine believes a position is open, broker holds nothing
        bot.engine.seed(1000.0, Side.CALL, 1000.0)
        self.assertIsNotNone(bot.engine.baseline)
        clock.advance(10)  # a 10 s gap > 3 s outage threshold
        feed.push(1000.2)
        bot.cycle()
        # the stale CALL side is gone; a fresh line forms at the live price
        self.assertIs(bot.engine.side, Side.NONE)
        self.assertAlmostEqual(bot.engine.baseline, 1000.2, places=9)

    def test_unreadable_book_after_an_outage_leaves_the_engine_alone(self):
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        bot.engine.seed(1000.0, Side.CALL, 1000.0)

        def broken(symbol=None):
            raise RuntimeError("book down")

        broker.open_position = broken  # type: ignore[assignment]
        clock.advance(10)
        feed.push(1000.2)
        bot.cycle()
        # the seed must survive: an unreadable book is unknown, not flat
        self.assertIs(bot.engine.side, Side.CALL)

    def test_ladder_squares_off_and_waits_for_seed_ticks(self):
        ladder = TargetLadder(
            enabled=True, step=1.0, max_gap_enabled=False, seed_ticks=2
        )
        bot, feed, clock, broker, _ = build(self.tmp, ladder=ladder)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        feed.push(1001.0)
        clock.advance(1)
        bot.cycle()
        self.assertIsNotNone(broker.open_position())
        # 1.0 of quantity * a 10 point move = 10 INR profit > the 1 INR rung
        feed.push(1010.0)
        clock.advance(1)
        result = bot.cycle()
        self.assertEqual(result.action, "ladder-restart")
        self.assertIsNone(broker.open_position())
        self.assertTrue(ladder.pending_restart)
        feed.push(1010.0)
        clock.advance(1)
        self.assertEqual(bot.cycle().action, "ladder-seeding")
        feed.push(1010.5)
        clock.advance(1)
        self.assertEqual(bot.cycle().action, "ladder-seeding")
        self.assertFalse(ladder.pending_restart)

    def test_after_target_trigger_line_reforms_and_breakout_reenters(self):
        """Each target trigger must close the position, let the baseline form
        again, and re-enter on a fresh breakout."""
        ladder = TargetLadder(
            enabled=True, step=1.0, max_gap_enabled=False, seed_ticks=1
        )
        bot, feed, clock, broker, _ = build(self.tmp, ladder=ladder)
        bot.bootstrap()
        # form the baseline, then a breakout opens a position
        feed.push(1000.0)
        bot.cycle()
        feed.push(1001.0)
        clock.advance(1)
        bot.cycle()
        self.assertIsNotNone(broker.open_position())
        # a big up-move exceeds the 1 INR rung -> ladder fires, position closes
        feed.push(1010.0)
        clock.advance(1)
        result = bot.cycle()
        self.assertEqual(result.action, "ladder-restart")
        self.assertIsNone(broker.open_position())
        self.assertTrue(ladder.pending_restart)
        # seed completes (the ladder's own seed window)
        feed.push(1010.0)
        clock.advance(1)
        self.assertEqual(bot.cycle().action, "ladder-seeding")
        # a NEW baseline re-forms at a fresh price
        feed.push(1011.0)
        clock.advance(1)
        bot.cycle()
        self.assertIsNotNone(bot.engine.baseline)
        # and a breakout past the fresh line must re-enter a position
        feed.push(1012.0)
        clock.advance(1)
        result = bot.cycle()
        self.assertIs(result.decision, Decision.ENTER_CALL)
        self.assertEqual(result.action, "entered-long")
        self.assertIsNotNone(broker.open_position())

    def test_ladder_trigger_counts_unrealised_pnl(self):
        """A target must fire on unrealised PnL alone (realised can still be 0)."""
        ladder = TargetLadder(
            enabled=True, step=1.0, max_gap_enabled=False, seed_ticks=1
        )
        bot, feed, clock, broker, _ = build(self.tmp, ladder=ladder)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()  # baseline forms
        feed.push(1001.0)
        clock.advance(1)
        bot.cycle()  # enter LONG
        self.assertIsNotNone(broker.open_position())
        # Realised is still 0; only the open position's unrealised profit moves.
        self.assertEqual(bot.realised_pnl, 0.0)
        feed.push(1010.0)
        clock.advance(1)
        result = bot.cycle()
        self.assertEqual(result.action, "ladder-restart")
        self.assertIsNone(broker.open_position())

    def test_ladder_trigger_counts_unrealised_even_when_realised_negative(self):
        """With a realised loss, the rung is re-anchored and the trigger still
        counts the open position's unrealised profit toward it."""
        ladder = TargetLadder(
            enabled=True, step=30.0, max_gap_enabled=True, max_gap=30.0,
            seed_ticks=1,
        )
        bot, feed, clock, broker, _ = build(self.tmp, ladder=ladder)
        bot.bootstrap()
        # Simulate an account already deep in loss (the deadlock case).
        bot.realised_pnl = -2500.0
        feed.push(1000.0)
        bot.cycle()  # baseline forms
        feed.push(1001.0)
        clock.advance(1)
        bot.cycle()  # enter LONG
        self.assertIsNotNone(broker.open_position())
        self.assertEqual(bot.realised_pnl, -2500.0)
        # rung re-anchors to -2500 + 30 = -2470; the open position's
        # unrealised profit is what must cross it.
        feed.push(1040.0)  # ~39.6 INR unrealised profit on qty 1.0
        clock.advance(1)
        result = bot.cycle()
        self.assertEqual(result.action, "ladder-restart")
        self.assertIsNone(broker.open_position())

    def test_sync_ladder_rung_recalibrates_from_the_current_book(self):
        ladder = TargetLadder(enabled=True, step=200.0, max_gap_enabled=False)
        bot, feed, clock, broker, _ = build(self.tmp, ladder=ladder)
        bot.bootstrap()
        ladder.rung = 105.71  # stale from an earlier step/PnL
        bot.sync_ladder_rung()
        self.assertEqual(ladder.rung, 200.0)
        self.assertEqual(bot.state.ladders_rung, 200.0)

    def test_state_survives_a_restart(self):
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        bot._save(force=True)  # noqa: SLF001 - explicit save for the test
        bot2, _, _, _, _ = build(self.tmp)
        bot2.bootstrap()
        self.assertAlmostEqual(bot2.engine.baseline, 1000.0)

    def test_failed_feed_read_makes_no_decision(self):
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(None)
        result = bot.cycle()
        self.assertIs(result.decision, Decision.NONE)
        self.assertEqual(result.error, "feed")
        self.assertIsNone(bot.engine.baseline)

    def test_snapshot_carries_sideways_status(self):
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        snap = bot.snapshot()
        self.assertIn("sideways", snap)
        self.assertIn("enabled", snap["sideways"])
        self.assertIn("skipping", snap["sideways"])
        self.assertIn("reason", snap["sideways"])

    def test_snapshot_carries_sideways_mode_and_thresholds(self):
        from dataclasses import replace

        bot, feed, clock, broker, _ = build(self.tmp)
        bot.engine.params = replace(bot.engine.params, sideways_mode="auto")
        bot.bootstrap()
        snap = bot.snapshot()
        self.assertEqual(snap["sideways"]["mode"], "auto")
        self.assertIn("eff_min_er", snap["sideways"])
        self.assertIn("eff_min_range_pct", snap["sideways"])
        self.assertIn("eff_max_crosses", snap["sideways"])

    def test_bootstrap_backfill_skips_without_client_history_endpoint(self):
        from dataclasses import replace

        bot, feed, clock, broker, client = build(self.tmp)
        bot.engine.params = replace(bot.engine.params, sideways_mode="auto")
        bot.bootstrap()  # must not raise; client exposes no kline/recent_trades
        self.assertEqual(len(bot.engine._ticks), 0)

    def test_describe_reports_the_mode(self):
        bot, _, _, _, _ = build(self.tmp)
        described = bot.describe()
        self.assertEqual(described["mode"], "PAPER")
        self.assertEqual(described["symbol"], "SOLINR")
        self.assertEqual(described["leverage"], 20)

    # ------------------------------------------------ stop: square off, THEN stop
    def test_stop_squares_off_the_position_before_stopping(self):
        """The requested flow: Stop closes every position, then the loop ends."""
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        feed.push(1000.5)
        clock.advance(1)
        bot.cycle()
        self.assertIsNotNone(broker.open_position())

        bot.request_stop(square_off=True)
        bot.run(max_cycles=1)

        self.assertIsNone(broker.open_position())          # squared off first
        self.assertTrue(bot.stop_requested)                # ...then stopped
        self.assertEqual(bot.describe()["stop_square_off"], "squared off")
        self.assertEqual(bot.snapshot()["stop_square_off"], "squared off")

    def test_plain_stop_leaves_the_position_open(self):
        """Ctrl+C / a plain stop keeps the old behaviour: report, never close."""
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        feed.push(1000.5)
        clock.advance(1)
        bot.cycle()
        self.assertIsNotNone(broker.open_position())

        bot.request_stop()  # no square-off asked for
        bot.run(max_cycles=1)

        self.assertIsNotNone(broker.open_position())
        self.assertIsNone(bot.describe()["stop_square_off"])

    def test_stop_reports_honestly_when_the_close_fails(self):
        """A close that never lands must be SAID, not dressed up as success."""
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        feed.push(1000.5)
        clock.advance(1)
        bot.cycle()

        def broken(reason=None):
            raise BrokerError("exchange down")

        broker.close_all = broken  # type: ignore[assignment]
        bot.request_stop(square_off=True)
        bot.run(max_cycles=1)

        outcome = bot.describe()["stop_square_off"]
        self.assertTrue(outcome.startswith("square-off failed"), outcome)
        self.assertIn("exchange down", outcome)

    def test_stop_is_flat_when_nothing_was_open(self):
        bot, feed, clock, broker, _ = build(self.tmp)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        self.assertIsNone(broker.open_position())

        bot.request_stop(square_off=True)
        bot.run(max_cycles=1)
        self.assertEqual(bot.describe()["stop_square_off"], "squared off")


class LiveRealisedPnlTests(unittest.TestCase):
    """LIVE realised P&L must come from the exchange, never from an estimate."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _enter(self, bot, feed, clock):
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        feed.push(1001.0)
        clock.advance(1)
        bot.cycle()

    def test_the_exchange_result_is_what_gets_booked(self):
        bot, feed, clock, broker, _ = build(self.tmp, live=True)
        seen = {}

        def settled(position_id, symbol=None):
            seen["position_id"] = position_id
            return 42.5

        broker.realised_pnl_for = settled  # type: ignore[assignment]
        broker.closed_realised_pnl = lambda **_: (42.5, 1)  # type: ignore[assignment]
        self._enter(bot, feed, clock)
        position = broker.open_position()
        self.assertIsNotNone(position)

        feed.push(999.0)  # a price move that must NOT decide the P&L
        clock.advance(1)
        bot.cycle()

        self.assertEqual(seen["position_id"], position.position_id)
        self.assertAlmostEqual(bot.realised_pnl, 42.5)
        self.assertEqual(bot.trades, 1)

    def test_an_unsettled_close_does_not_invent_a_number(self):
        bot, feed, clock, broker, _ = build(self.tmp, live=True)
        broker.realised_pnl_for = lambda *_a, **_k: None  # type: ignore[assignment]
        broker.closed_realised_pnl = lambda **_: None  # type: ignore[assignment]
        self._enter(bot, feed, clock)

        feed.push(999.0)
        clock.advance(1)
        bot.cycle()

        # the price fell, but a price move is not a realised result
        self.assertEqual(bot.realised_pnl, 0.0)
        self.assertEqual(bot.trades, 0)

    def test_the_running_total_is_replaced_by_the_exchange_total(self):
        bot, feed, clock, broker, _ = build(self.tmp, live=True)
        bot.bootstrap()
        bot.realised_pnl = 500.0  # a stale local tally
        bot.trades = 9
        broker.closed_realised_pnl = lambda **_: (-120.25, 3)  # type: ignore[assignment]

        bot._reconcile_realised()  # noqa: SLF001 - the reconciliation itself

        self.assertAlmostEqual(bot.realised_pnl, -120.25)
        self.assertEqual(bot.trades, 3)
        self.assertAlmostEqual(bot.state.realised_pnl, -120.25)

    def test_an_unreadable_history_keeps_the_last_known_total(self):
        bot, feed, clock, broker, _ = build(self.tmp, live=True)
        bot.bootstrap()
        bot.realised_pnl = -75.0
        broker.closed_realised_pnl = lambda **_: None  # type: ignore[assignment]

        bot._reconcile_realised()  # noqa: SLF001

        self.assertEqual(bot.realised_pnl, -75.0)

    def test_paper_mode_still_scores_the_simulated_fill(self):
        bot, feed, clock, broker, _ = build(self.tmp, live=False)
        self._enter(bot, feed, clock)  # entered LONG at 1001 on qty 1.0
        feed.push(1000.0)  # the base line returns -> the strategy exits
        clock.advance(1)
        result = bot.cycle()

        self.assertIn("closed", result.action or "")
        # qty 1.0 entered at 1001 and closed at 1000 is exactly -1.00 INR
        self.assertAlmostEqual(bot.realised_pnl, -1.0)
        self.assertEqual(bot.trades, 1)


class StateStoreTests(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path)
            from sharkbot.state import BotState

            state = BotState(realised_pnl=12.5, ladders_rung=200.0, day="2026-11-25")
            state.engine.baseline = 1000.0
            state.engine.side = "call"
            store.save(state)
            loaded = store.load()
            self.assertEqual(loaded.realised_pnl, 12.5)
            self.assertEqual(loaded.ladders_rung, 200.0)
            self.assertEqual(loaded.engine.baseline, 1000.0)
            self.assertEqual(loaded.engine.side, "call")

    def test_corrupt_file_is_moved_aside(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{not json", encoding="utf-8")
            state = StateStore(path).load()
            self.assertIsNone(state.engine.baseline)
            self.assertTrue((Path(tmp) / "state.json.bak").exists())

    def test_missing_file_gives_a_fresh_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "nope.json").load()
            self.assertIsNone(state.engine.baseline)
            self.assertEqual(state.realised_pnl, 0.0)


class ChartSeriesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_empty_before_any_tick(self):
        bot, _feed, _clock, _broker, _ = build(self.tmp)
        self.assertEqual(bot.chart_series(window_s=300), [])

    def test_records_every_cycle_with_levels(self):
        bot, feed, clock, _broker, _ = build(self.tmp)
        feed.push(1000.0, 1001.0, 1002.0)
        bot.cycle()
        clock.advance(1.5)
        bot.cycle()
        clock.advance(1.5)
        bot.cycle()
        series = bot.chart_series(window_s=300)
        self.assertEqual(len(series), 3)
        self.assertEqual([p["price"] for p in series], [1000.0, 1001.0, 1002.0])
        for p in series:
            self.assertIn("t", p)
            self.assertIn("above", p)
            self.assertIn("baseline", p)
            self.assertIn("below", p)
        times = [p["t"] for p in series]
        self.assertEqual(times, sorted(times))

    def test_window_filters_out_old_ticks(self):
        bot, feed, clock, _broker, _ = build(self.tmp)
        feed.push(1000.0)
        bot.cycle()
        clock.advance(400)
        feed.push(1001.0)
        bot.cycle()
        series = bot.chart_series(window_s=300)
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["price"], 1001.0)

    def test_downsamples_to_max_points_and_keeps_edges(self):
        bot, feed, clock, _broker, _ = build(self.tmp)
        prices = [1000.0 + i * 0.01 for i in range(2000)]
        feed.push(*prices)
        for _i in range(2000):
            clock.advance(1.0)
            bot.cycle()
        series = bot.chart_series(window_s=7200, max_points=600)
        self.assertLessEqual(len(series), 600)
        self.assertEqual(series[0]["price"], prices[0])
        self.assertEqual(series[-1]["price"], prices[-1])
        times = [p["t"] for p in series]
        self.assertEqual(times, sorted(times))

    def test_retention_is_bounded_by_age(self):
        bot, feed, clock, _broker, _ = build(self.tmp)
        feed.push(1000.0)
        bot.cycle()
        self.assertEqual(len(bot._chart_ticks), 1)  # noqa: SLF001
        clock.advance(3 * 3600)
        feed.push(1001.0)
        bot.cycle()
        self.assertEqual(len(bot._chart_ticks), 1)  # noqa: SLF001
        self.assertEqual(bot._chart_ticks[0][1], 1001.0)  # noqa: SLF001

    def test_downsamples_at_exactly_limit_when_stride_misses_last(self):
        # 1200 ticks with a 600-point cap used to return 601 points (stride
        # sampling misses the newest tick, which was then appended)
        bot, feed, clock, _broker, _ = build(self.tmp)
        prices = [1000.0 + i * 0.01 for i in range(1200)]
        feed.push(*prices)
        for _i in range(1200):
            clock.advance(1.0)
            bot.cycle()
        series = bot.chart_series(window_s=7200, max_points=600)
        self.assertLessEqual(len(series), 600)
        self.assertEqual(series[0]["price"], prices[0])
        self.assertEqual(series[-1]["price"], prices[-1])

    def test_baseline_is_recorded_once_the_line_forms(self):
        bot, feed, clock, _broker, _ = build(self.tmp)
        # seed_ticks=1 -> the first distinct tick anchors the Base Line, so
        # every recorded tick must carry a non-None baseline
        feed.push(1000.0, 1001.0, 1002.0)
        for _i in range(3):
            clock.advance(1.0)
            bot.cycle()
        series = bot.chart_series(window_s=60)
        baselines = [p["baseline"] for p in series]
        self.assertTrue(all(b is not None for b in baselines))


class ChartHistoryOffsetTests(unittest.TestCase):
    """Offset-based chart history: persisted log reads + memory fallback."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_offset_reads_persisted_log_ticks(self):
        log = ChartLog(enabled=True, directory=self.tmp)
        self.addCleanup(log.close)
        bot, feed, clock, _broker, _ = build(self.tmp, chart_log=log)
        feed.push(1000.0)
        bot.cycle()
        clock.advance(60)
        feed.push(1001.0)
        bot.cycle()
        # window [now-350, now-50] holds only the first tick
        series = bot.chart_series(window_s=300, offset_s=50)
        self.assertEqual([p["price"] for p in series], [1000.0])

    def test_offset_falls_back_to_memory_when_no_log(self):
        bot, feed, clock, _broker, _ = build(self.tmp)  # chart_log disabled
        feed.push(1000.0)
        bot.cycle()
        clock.advance(60)
        feed.push(1001.0)
        bot.cycle()
        series = bot.chart_series(window_s=300, offset_s=50)
        self.assertEqual([p["price"] for p in series], [1000.0])

    def test_offset_beyond_recorded_history_is_empty(self):
        bot, feed, clock, _broker, _ = build(self.tmp)
        feed.push(1000.0)
        bot.cycle()
        self.assertEqual(bot.chart_series(window_s=300, offset_s=99999), [])

    def test_seeded_ring_from_log_at_startup(self):
        log = ChartLog(enabled=True, directory=self.tmp)
        self.addCleanup(log.close)
        t0 = 1_700_000_000.0
        log.write_tick(t0 - 500, 1000.0, None, None, None)
        log.write_tick(t0 - 400, 1001.0, None, None, None)
        bot, feed, clock, _broker, _ = build(self.tmp, chart_log=log)
        # no cycles have run — the ring was seeded from the log at startup
        series = bot.chart_series(window_s=600)
        self.assertEqual([p["price"] for p in series], [1000.0, 1001.0])

    def test_ohlc_buckets_returned_when_requested(self):
        bot, feed, clock, _broker, _ = build(self.tmp)
        feed.push(1000.0, 1002.0, 1001.0, 1005.0)
        for _i in range(4):
            clock.advance(1.0)
            bot.cycle()
        bars = bot.chart_series(window_s=120, bucket_s=30)
        self.assertTrue(bars)
        self.assertIn("open", bars[0])
        self.assertIn("high", bars[0])
        self.assertEqual(bars[0]["open"], 1000.0)
        self.assertEqual(bars[0]["high"], 1005.0)
        self.assertEqual(bars[0]["low"], 1000.0)
        self.assertEqual(bars[0]["close"], 1005.0)

    def test_chart_earliest_reflects_ring_or_log(self):
        log = ChartLog(enabled=True, directory=self.tmp)
        self.addCleanup(log.close)
        t0 = 1_700_000_000.0
        log.write_tick(t0 - 900, 1000.0, None, None, None)
        bot, feed, clock, _broker, _ = build(self.tmp, chart_log=log)
        # the oldest known tick is the seeded log tick, not the ring's newest
        self.assertEqual(bot.chart_earliest(), t0 - 900)
        feed.push(1000.0)
        bot.cycle()
        # a new cycle does not discard the older seeded tick
        self.assertEqual(bot.chart_earliest(), t0 - 900)

    def test_ohlc_buckets_from_persisted_log(self):
        log = ChartLog(enabled=True, directory=self.tmp)
        self.addCleanup(log.close)
        t0 = 1_700_000_000.0
        # older than the 2h ring retention -> only the log can serve it
        base = t0 - 8900
        for i, price in enumerate([1000.0, 1002.0, 1001.0, 1005.0]):
            log.write_tick(base + i, price, None, None, None)
        bot, feed, clock, _broker, _ = build(self.tmp, chart_log=log)
        bars = bot.chart_series(window_s=120, end_s=t0 - 8800, bucket_s=30)
        self.assertTrue(bars)
        self.assertEqual(bars[0]["open"], 1000.0)
        self.assertEqual(bars[0]["high"], 1005.0)
        self.assertEqual(bars[0]["low"], 1000.0)
        self.assertEqual(bars[0]["close"], 1005.0)

    def test_series_breaks_at_large_gap(self):
        log = ChartLog(enabled=True, directory=self.tmp)
        self.addCleanup(log.close)
        t0 = 1_700_000_000.0
        for i, price in enumerate([1000.0, 1001.0]):
            log.write_tick(t0 - 500 + i, price, None, None, None)
        for i, price in enumerate([1010.0, 1011.0]):
            log.write_tick(t0 - 100 + i, price, None, None, None)
        bot, feed, clock, _broker, _ = build(self.tmp, chart_log=log)
        series = bot.chart_series(window_s=600)
        prices = [p["price"] for p in series]
        self.assertIn(None, prices)  # break marker separates the two clusters

    def test_gap_markers_survive_total_clamp(self):
        log = ChartLog(enabled=True, directory=self.tmp)
        self.addCleanup(log.close)
        t0 = 1_700_000_000.0
        # five clusters, each of 10 ticks, separated by large gaps -> 5 segments
        for c in range(5):
            base = t0 - 5000 + c * 1000
            for i in range(10):
                log.write_tick(base + i, 1000.0 + c * 10 + i, None, None, None)
        bot, feed, clock, _broker, _ = build(self.tmp, chart_log=log)
        # a small limit forces the total clamp; every break marker must survive
        series = bot.chart_series(window_s=6000, max_points=12)
        self.assertLessEqual(len(series), 12)
        markers = [p for p in series if p["price"] is None]
        self.assertEqual(len(markers), 4)  # 5 segments -> 4 break markers kept

    def test_ohlc_buckets_are_epoch_aligned_and_include_boundaries(self):
        log = ChartLog(enabled=True, directory=self.tmp)
        self.addCleanup(log.close)
        t0 = 1_700_000_000.0
        # window is [t0-8920, t0-8800] (window_s=120, end_s=t0-8800)
        window_start = t0 - 8920
        window_end = t0 - 8800
        for t, price in [(window_start, 1000.0), (window_start + 1, 1001.0),
                         (window_end - 1, 1002.0), (window_end, 1003.0)]:
            log.write_tick(t, price, None, None, None)
        bot, feed, clock, _broker, _ = build(self.tmp, chart_log=log)
        bars = bot.chart_series(window_s=120, end_s=t0 - 8800, bucket_s=30)
        self.assertTrue(bars)
        # every bar aligns to an absolute epoch multiple of the bucket
        for bar in bars:
            self.assertEqual(bar["t"] % 30, 0.0)
        # both boundary ticks (exactly on start and end) are included
        lows = [bar["low"] for bar in bars]
        highs = [bar["high"] for bar in bars]
        self.assertIn(1000.0, lows)
        self.assertIn(1003.0, highs)


if __name__ == "__main__":
    unittest.main()
