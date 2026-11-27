"""Auto rounds (periodic start / stop) — guard, settings and loop wiring.

A round is one trading stretch.  It ends when the operator's time limit, profit
target, or (mode ``either``) whichever comes first is reached; the bot then
squares off every position, rests for the configured pause, and starts the next
round with a fresh Base Line.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from sharkbot.config import BotConfig, ConfigError
from sharkbot.engine import EngineParams, IndexCrossEngine, SideMode
from sharkbot.feed import Tick
from sharkbot.guards import (
    AdverseStop,
    AutoRounds,
    FeedWatchdog,
    GuardSet,
    OutageTracker,
    TargetLadder,
    TradingWindow,
    clock_seconds,
)
from sharkbot.orchestrator import Orchestrator
from sharkbot.paper import PaperBroker
from sharkbot.roundsettings import (
    apply_to_config,
    round_settings_view,
    validate_round_updates,
)
from sharkbot.state import StateStore


class Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeFeed:
    def __init__(self, clock: Clock) -> None:
        self.prices: list[float | None] = []
        self.clock = clock
        self.symbol = "SOLINR"
        self.last_error = None

    def push(self, *prices) -> None:
        self.prices.extend(prices)

    def read(self):
        if not self.prices:
            return None
        price = self.prices.pop(0)
        if price is None:
            return None
        return Tick(price=price, at=self.clock(), symbol=self.symbol, raw={})


class FakeClient:
    def __init__(self) -> None:
        self.orders: list[dict] = []

    def exchange_info(self, market=None):
        return {"markets": ["INR"], "contracts": []}

    def ticker(self, symbol):
        return {"c": "1000"}

    def place_order(self, payload):
        self.orders.append(payload)
        return {"ok": True}


# --------------------------------------------------------------------- guard
class AutoRoundsGuardTests(unittest.TestCase):
    def test_a_disabled_guard_never_limits(self):
        rounds = AutoRounds(enabled=False, seconds=1.0)
        rounds.begin(100.0, 0.0)
        self.assertIsNone(rounds.limit_reason(100.0 + 999, 500.0))

    def test_the_time_limit_fires_after_the_configured_seconds(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=60.0)
        rounds.begin(100.0, 0.0)
        self.assertIsNone(rounds.limit_reason(159.0, 0.0))
        self.assertEqual(rounds.limit_reason(160.0, 0.0), "round time limit")

    def test_the_profit_limit_is_measured_from_the_round_start(self):
        rounds = AutoRounds(enabled=True, mode="profit", profit=50.0)
        rounds.begin(100.0, total=-266.50)  # a round starting in loss
        self.assertIsNone(rounds.limit_reason(101.0, -220.0))   # +46.5 gained
        self.assertEqual(
            rounds.limit_reason(101.0, -216.50), "round profit target"
        )  # exactly +50

    def test_either_mode_takes_whichever_comes_first(self):
        rounds = AutoRounds(enabled=True, mode="either", seconds=60.0, profit=50.0)
        rounds.begin(100.0, 0.0)
        self.assertEqual(rounds.limit_reason(105.0, 60.0), "round profit target")
        rounds2 = AutoRounds(enabled=True, mode="either", seconds=60.0, profit=50.0)
        rounds2.begin(100.0, 0.0)
        self.assertEqual(rounds2.limit_reason(200.0, 10.0), "round time limit")

    def test_an_unreadable_total_never_fires_the_profit_limit(self):
        rounds = AutoRounds(enabled=True, mode="profit", profit=10.0)
        rounds.begin(100.0, 0.0)
        self.assertIsNone(rounds.limit_reason(101.0, None))

    def test_the_pause_is_counted_and_ends(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=10.0, pause_seconds=30.0)
        rounds.begin(100.0, 0.0)
        rounds.finish(110.0, "round time limit")
        self.assertTrue(rounds.in_rest(120.0))
        self.assertAlmostEqual(rounds.rest_remaining(120.0), 20.0)
        self.assertFalse(rounds.in_rest(140.0))
        self.assertEqual(rounds.last_reason, "round time limit")

    def test_a_zero_pause_means_no_rest(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=10.0, pause_seconds=0.0)
        rounds.begin(100.0, 0.0)
        rounds.finish(110.0, "round time limit")
        self.assertFalse(rounds.in_rest(110.0))

    def test_begin_advances_the_round_index(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=10.0)
        rounds.begin(100.0, 0.0)
        rounds.finish(110.0, "round time limit")
        rounds.begin(140.0, 0.0)
        self.assertEqual(rounds.index, 2)


class ScheduledStartTests(unittest.TestCase):
    """The VERY FIRST round waits for a chosen clock time; the rest do not."""

    def _now(self, hour: int, minute: int, second: int = 0) -> float:
        return datetime(2026, 11, 27, hour, minute, second).timestamp()

    def test_nothing_waits_when_no_start_time_is_set(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=60.0, start_at="")
        self.assertIsNone(rounds.schedule_wait_until(self._now(9, 0)))
        self.assertFalse(rounds.waiting_to_start(self._now(9, 0)))

    def test_the_first_round_waits_until_the_chosen_time(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=600.0, start_at="09:15")
        early = self._now(8, 0)
        self.assertTrue(rounds.waiting_to_start(early))
        self.assertAlmostEqual(rounds.start_wait_remaining(early), 75 * 60.0, places=1)
        # at the due moment the wait is over
        self.assertFalse(rounds.waiting_to_start(self._now(9, 15)))
        self.assertFalse(rounds.waiting_to_start(self._now(9, 16)))

    def test_a_time_already_past_today_starts_immediately(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=600.0, start_at="09:15")
        self.assertFalse(rounds.waiting_to_start(self._now(11, 0)))

    def test_the_schedule_applies_to_the_first_round_only(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=600.0, start_at="09:15")
        start = self._now(9, 15)
        rounds.begin(start, 0.0)
        rounds.finish(start + 600, "round time limit")
        # a later round must NOT wait for tomorrow's 09:15
        later = self._now(23, 0)
        self.assertFalse(rounds.waiting_to_start(later))

    def test_a_disabled_guard_never_waits(self):
        rounds = AutoRounds(enabled=False, mode="time", seconds=60.0, start_at="09:15")
        self.assertFalse(rounds.waiting_to_start(self._now(8, 0)))

    def test_an_unparseable_start_time_never_waits(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=60.0, start_at="soon")
        self.assertFalse(rounds.waiting_to_start(self._now(8, 0)))

    def test_rearm_schedule_makes_the_start_time_gate_again(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=600.0, start_at="09:15")
        rounds.begin(self._now(9, 15), 0.0)
        self.assertFalse(rounds.waiting_to_start(self._now(23, 0)))
        rounds.rearm_schedule()
        self.assertTrue(rounds.waiting_to_start(self._now(8, 0)))

    def test_clock_seconds_parses_the_documented_shapes(self):
        self.assertEqual(clock_seconds("09:15"), 9 * 3600 + 15 * 60)
        self.assertEqual(clock_seconds("09:15:30"), 9 * 3600 + 15 * 60 + 30)
        self.assertEqual(clock_seconds("23:59"), 23 * 3600 + 59 * 60)
        for bad in ("", "  ", "off", "24:00", "09:60", "0915", "abc", None, 930):
            self.assertIsNone(clock_seconds(bad), bad)


# ------------------------------------------------------------------ settings
class RoundSettingsTests(unittest.TestCase):
    def test_a_full_valid_update_is_accepted(self):
        values = validate_round_updates(
            {"enabled": True, "mode": "either", "seconds": 600,
             "profit": 250, "pause_seconds": 60}
        )
        self.assertTrue(values["enabled"])
        self.assertEqual(values["mode"], "either")
        self.assertEqual(values["seconds"], 600.0)
        self.assertEqual(values["profit"], 250.0)
        self.assertEqual(values["pause_seconds"], 60.0)

    def test_seconds_may_arrive_as_a_string(self):
        values = validate_round_updates(
            {"enabled": "yes", "mode": "TIME", "seconds": " 90 ",
             "profit": "0", "pause_seconds": "30"}
        )
        self.assertTrue(values["enabled"])
        self.assertEqual(values["mode"], "time")
        self.assertEqual(values["seconds"], 90.0)

    def test_every_kind_of_bad_input_is_refused(self):
        good = {"enabled": True, "mode": "either", "seconds": 60,
                "profit": 10, "pause_seconds": 0}
        bad_cases = [
            {**good, "mode": "sometimes"},
            {**good, "seconds": -1},
            {**good, "profit": -5},
            {**good, "pause_seconds": -1},
            {**good, "enabled": "maybe"},
            {**good, "seconds": "abc"},
            {"enabled": True},                      # missing keys
            {"enabled": True, **good, "nonsense": 1},  # unknown key
        ]
        for bad in bad_cases:
            with self.assertRaises(ValueError, msg=bad):
                validate_round_updates(bad)
        with self.assertRaises(ValueError):
            validate_round_updates("not a dict")

    def test_switching_on_without_a_usable_limit_is_refused(self):
        with self.assertRaises(ValueError):
            validate_round_updates({"enabled": True, "mode": "time", "seconds": 0,
                                    "profit": 100, "pause_seconds": 0})
        with self.assertRaises(ValueError):
            validate_round_updates({"enabled": True, "mode": "profit", "seconds": 60,
                                    "profit": 0, "pause_seconds": 0})
        with self.assertRaises(ValueError):
            validate_round_updates({"enabled": True, "mode": "either", "seconds": 0,
                                    "profit": 0, "pause_seconds": 0})
        # off is always allowed, even with no limit
        self.assertFalse(
            validate_round_updates({"enabled": False, "mode": "either", "seconds": 0,
                                    "profit": 0, "pause_seconds": 0})["enabled"]
        )

    def test_apply_and_view_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = BotConfig(api_key="k", api_secret="s",
                               state_file=Path(tmp) / "s.json",
                               log_file=Path(tmp) / "b.log")
            apply_to_config(config, {"enabled": True, "mode": "profit",
                                     "seconds": 0.0, "profit": 75.0,
                                     "pause_seconds": 30.0})
            view = round_settings_view(config)
            self.assertEqual(view["mode"], "profit")
            self.assertEqual(view["profit"], 75.0)
            self.assertEqual(view["pause_seconds"], 30.0)


class ConfigValidationTests(unittest.TestCase):
    def _config(self, **overrides):
        base = dict(api_key="k", api_secret="s", rounds_enabled=True,
                    round_limit_mode="either", round_seconds=60.0,
                    round_profit_inr=10.0,
                    state_file=Path("state.json"), log_file=Path("bot.log"))
        base.update(overrides)
        return BotConfig(**base)

    def test_a_usable_round_configuration_validates(self):
        self._config().validate()

    def test_an_unknown_mode_is_refused(self):
        with self.assertRaises(ConfigError):
            self._config(round_limit_mode="sometimes").validate()

    def test_an_enabled_round_needs_a_limit(self):
        with self.assertRaises(ConfigError):
            self._config(round_seconds=0.0, round_profit_inr=0.0).validate()
        with self.assertRaises(ConfigError):
            self._config(round_limit_mode="time", round_seconds=0.0).validate()
        with self.assertRaises(ConfigError):
            self._config(round_limit_mode="profit", round_profit_inr=0.0).validate()

    def test_a_disabled_round_needs_nothing(self):
        self._config(rounds_enabled=False, round_seconds=0.0,
                     round_profit_inr=0.0).validate()


# --------------------------------------------------------------------- wiring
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


class FakeRulesClient(FakeClient):
    def exchange_info(self, market=None):
        return RULES


def build(tmp: Path, *, rounds: AutoRounds, clock_start: float | None = None):
    clock = Clock() if clock_start is None else Clock(clock_start)
    feed = FakeFeed(clock)
    client = FakeRulesClient()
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
        live=False,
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
        ladder=TargetLadder(enabled=False),
        window=TradingWindow(),
        rounds=rounds,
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
    )
    return orchestrator, feed, clock, broker


class RoundLoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_the_first_tick_opens_round_one_on_a_fresh_line(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=600.0)
        bot, feed, _, _ = build(self.tmp, rounds=rounds)
        bot.bootstrap()
        feed.push(1000.0)
        result = bot.cycle()
        self.assertEqual(result.action, "round-start")
        self.assertEqual(rounds.index, 1)
        self.assertIsNone(bot.engine.baseline)  # the round begins clean

    def test_the_time_limit_squares_off_and_stops_the_round(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=60.0, pause_seconds=30.0)
        bot, feed, clock, broker = build(self.tmp, rounds=rounds)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()          # round 1 starts
        feed.push(1000.0)
        bot.cycle()          # line forms
        feed.push(1000.5)
        clock.advance(1)
        bot.cycle()          # enters LONG
        self.assertIsNotNone(broker.open_position())

        clock.advance(60)
        feed.push(1001.0)
        result = bot.cycle()
        self.assertIn("round-stop", result.action or "")
        self.assertIsNone(broker.open_position())  # squared off first
        self.assertTrue(rounds.in_rest(clock.now))

    def test_the_profit_target_ends_the_round(self):
        rounds = AutoRounds(enabled=True, mode="profit", profit=5.0)
        bot, feed, clock, broker = build(self.tmp, rounds=rounds)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()          # round 1 starts
        feed.push(1000.0)
        bot.cycle()          # line forms
        feed.push(1000.5)
        clock.advance(1)
        bot.cycle()          # enters LONG at 1000.5
        self.assertIsNotNone(broker.open_position())

        # qty 1.0: +6 INR unrealised at 1006.5 clears the +5 target
        feed.push(1006.5)
        clock.advance(1)
        result = bot.cycle()
        self.assertIn("round profit target", result.action or "")
        self.assertIsNone(broker.open_position())

    def test_a_rest_tick_keeps_the_book_flat_and_the_line_clean(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=10.0, pause_seconds=60.0)
        bot, feed, clock, broker = build(self.tmp, rounds=rounds)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()          # round 1 starts
        feed.push(1000.0)
        bot.cycle()          # line forms
        clock.advance(10)
        feed.push(1000.0)
        self.assertIn("round-stop", bot.cycle().action or "")
        feed.push(1000.0)
        result = bot.cycle()
        self.assertEqual(result.action, "round-rest")
        self.assertIsNone(broker.open_position())
        self.assertIsNone(bot.engine.baseline)

    def test_the_next_round_starts_after_the_pause(self):
        rounds = AutoRounds(enabled=True, mode="time", seconds=10.0, pause_seconds=30.0)
        bot, feed, clock, _ = build(self.tmp, rounds=rounds)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        clock.advance(10)
        feed.push(1000.0)
        self.assertIn("round-stop", bot.cycle().action or "")
        clock.advance(30)
        feed.push(1000.0)
        result = bot.cycle()
        self.assertEqual(result.action, "round-start")
        self.assertEqual(rounds.index, 2)

    def test_a_disabled_guard_changes_nothing(self):
        rounds = AutoRounds(enabled=False)
        bot, feed, clock, _ = build(self.tmp, rounds=rounds)
        bot.bootstrap()
        feed.push(1000.0)
        result = bot.cycle()
        self.assertIsNone(result.action)
        self.assertEqual(rounds.index, 0)

    def test_the_snapshot_exposes_the_round_state(self):
        rounds = AutoRounds(enabled=True, mode="either", seconds=600.0, profit=250.0,
                            pause_seconds=60.0)
        bot, feed, clock, _ = build(self.tmp, rounds=rounds)
        bot.bootstrap()
        feed.push(1000.0)
        bot.cycle()
        view = bot.snapshot()["rounds"]
        self.assertTrue(view["enabled"])
        self.assertEqual(view["mode"], "either")
        self.assertEqual(view["seconds"], 600.0)
        self.assertEqual(view["profit"], 250.0)
        self.assertEqual(view["index"], 1)
        self.assertTrue(view["trading"])
        self.assertAlmostEqual(view["time_left_s"], 600.0, places=1)
        self.assertFalse(view["resting"])
        self.assertIsNone(view["last_reason"])

    def test_the_first_round_waits_for_the_scheduled_start_time(self):
        start = datetime(2026, 11, 27, 8, 0).timestamp()
        rounds = AutoRounds(enabled=True, mode="time", seconds=600.0, start_at="09:15")
        bot, feed, clock, broker = build(self.tmp, rounds=rounds, clock_start=start)
        bot.bootstrap()
        feed.push(1000.0)
        result = bot.cycle()
        self.assertEqual(result.action, "round-scheduled-wait")
        self.assertEqual(rounds.index, 0)          # no round has begun
        self.assertIsNone(bot.engine.baseline)     # and no line was formed

        view = bot.snapshot()["rounds"]
        self.assertTrue(view["scheduled"])
        self.assertAlmostEqual(view["start_in_s"], 75 * 60.0, places=0)

        # still early: it keeps waiting and opens nothing
        clock.advance(70 * 60)
        feed.push(1000.0)
        self.assertEqual(bot.cycle().action, "round-scheduled-wait")
        self.assertIsNone(broker.open_position())

        # the due time arrives -> round 1 begins
        clock.advance(5 * 60)
        feed.push(1000.0)
        result = bot.cycle()
        self.assertEqual(result.action, "round-start")
        self.assertEqual(rounds.index, 1)
        self.assertFalse(bot.snapshot()["rounds"]["scheduled"])

    def test_the_round_pnl_is_measured_from_the_round_start(self):
        rounds = AutoRounds(enabled=True, mode="profit", profit=10.0)
        bot, feed, clock, _ = build(self.tmp, rounds=rounds)
        bot.bootstrap()
        bot.realised_pnl = -100.0
        feed.push(1000.0)
        bot.cycle()
        self.assertEqual(bot.snapshot()["rounds"]["round_pnl"], 0.0)
        bot.realised_pnl = -60.0
        feed.push(1000.0)
        clock.advance(1)
        bot.cycle()
        self.assertAlmostEqual(bot.snapshot()["rounds"]["round_pnl"], 40.0)


if __name__ == "__main__":
    unittest.main()
