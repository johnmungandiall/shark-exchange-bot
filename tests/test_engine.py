"""Engine tests — the nine groups listed in the playbook's checklist.

No market, no broker, no clock: every test drives ``on_tick`` directly.
"""

from __future__ import annotations

import math
import unittest

from sharkbot.engine import (
    Decision,
    EngineParams,
    IndexCrossEngine,
    Side,
    SideMode,
)


def params(**overrides) -> EngineParams:
    base = dict(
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
    )
    base.update(overrides)
    return EngineParams(**base)


class LineFormationTests(unittest.TestCase):
    def test_first_tick_forms_the_line_with_one_seed(self):
        engine = IndexCrossEngine(params())
        self.assertIs(engine.on_tick(100.0, 0.0), Decision.NONE)
        self.assertEqual(engine.baseline, 100.0)

    def test_seed_ticks_counts_distinct_prices_only(self):
        engine = IndexCrossEngine(params(seed_ticks=3))
        self.assertIs(engine.on_tick(100.0, 0.0), Decision.NONE)
        self.assertIsNone(engine.baseline)
        # a repeated price is a stale replay and must not count
        self.assertIs(engine.on_tick(100.0, 1.0), Decision.NONE)
        self.assertIsNone(engine.baseline)
        self.assertIs(engine.on_tick(101.0, 2.0), Decision.NONE)
        self.assertIsNone(engine.baseline)
        self.assertIs(engine.on_tick(102.0, 3.0), Decision.NONE)
        self.assertEqual(engine.baseline, 102.0)

    def test_junk_prices_never_decide_anything(self):
        engine = IndexCrossEngine(params())
        for junk in (0, -1, None, "abc", float("nan"), float("inf"), float("-inf")):
            self.assertIs(engine.on_tick(junk, 0.0), Decision.NONE, msg=repr(junk))
        self.assertIsNone(engine.baseline)
        self.assertEqual(engine.ticks, 7)

    def test_reset_forgets_the_line(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        engine.reset()
        self.assertIsNone(engine.baseline)
        self.assertIs(engine.side, Side.NONE)


class EntryTests(unittest.TestCase):
    def test_call_breakout_enters_long(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(100.01, 1.0), Decision.ENTER_CALL)
        self.assertIs(engine.side, Side.CALL)

    def test_put_breakout_enters_short(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(99.99, 1.0), Decision.ENTER_PUT)
        self.assertIs(engine.side, Side.PUT)

    def test_no_entry_inside_the_offset_band(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(100.001, 1.0), Decision.NONE)
        self.assertIs(engine.side, Side.NONE)

    def test_entry_delay_requires_a_hold(self):
        engine = IndexCrossEngine(params(entry_delay_s=1.0))
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(100.01, 1.0), Decision.NONE)  # armed
        self.assertIs(engine.on_tick(100.02, 1.5), Decision.NONE)  # still holding
        self.assertIs(engine.on_tick(100.03, 2.1), Decision.ENTER_CALL)

    def test_entry_delay_is_cancelled_when_price_slips_back(self):
        engine = IndexCrossEngine(params(entry_delay_s=1.0))
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)  # armed
        self.assertIsNotNone(engine._pending_enter_side)  # noqa: SLF001
        self.assertIs(engine.on_tick(100.0, 1.2), Decision.NONE)  # slipped inside
        self.assertIsNone(engine._pending_enter_side)  # noqa: SLF001 - arm cancelled
        # while the price stays inside the band nothing may open
        for step in range(1, 10):
            self.assertIs(engine.on_tick(100.0, 1.2 + step), Decision.NONE)
        self.assertIs(engine.side, Side.NONE)

    def test_side_mode_up_ignores_put_breakouts(self):
        engine = IndexCrossEngine(params(side_mode=SideMode.UP))
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(99.0, 1.0), Decision.NONE)
        self.assertIs(engine.side, Side.NONE)
        self.assertIs(engine.on_tick(100.02, 2.0), Decision.ENTER_CALL)

    def test_side_mode_down_ignores_call_breakouts(self):
        engine = IndexCrossEngine(params(side_mode=SideMode.DOWN))
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(101.0, 1.0), Decision.NONE)
        self.assertIs(engine.side, Side.NONE)
        self.assertIs(engine.on_tick(99.9, 2.0), Decision.ENTER_PUT)


class ExitTests(unittest.TestCase):
    def test_exit_on_base_line_touch_is_immediate(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)
        self.assertIs(engine.on_tick(100.0, 2.0), Decision.EXIT)
        self.assertIs(engine.side, Side.NONE)

    def test_exit_delay_holds_until_the_window_elapses(self):
        engine = IndexCrossEngine(params(exit_delay_s=0.5))
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)
        self.assertIs(engine.on_tick(100.0, 2.0), Decision.NONE)  # armed
        self.assertIs(engine.on_tick(99.99, 2.3), Decision.NONE)  # still holding
        self.assertIs(engine.on_tick(99.99, 2.6), Decision.EXIT)

    def test_exit_delay_is_cancelled_when_price_recovers(self):
        engine = IndexCrossEngine(params(exit_delay_s=0.5))
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)
        engine.on_tick(100.0, 2.0)   # armed exit
        engine.on_tick(100.05, 2.2)  # back above the line
        self.assertIs(engine.on_tick(100.08, 3.0), Decision.NONE)
        self.assertIs(engine.side, Side.CALL)

    def test_put_exits_when_price_returns_up_to_the_line(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        engine.on_tick(99.9, 1.0)
        self.assertIs(engine.side, Side.PUT)
        self.assertIs(engine.on_tick(100.0, 2.0), Decision.EXIT)


class TrailingTests(unittest.TestCase):
    def test_line_does_not_move_at_the_entry_moment(self):
        engine = IndexCrossEngine(params(trail_pct=0.05))
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)
        self.assertEqual(engine.baseline, 100.0)

    def test_trailing_distance_is_offset_plus_trail(self):
        offset, trail = 0.005, 0.05
        engine = IndexCrossEngine(params(offset_pct=offset, trail_pct=trail))
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)
        engine.on_tick(101.0, 2.0)
        expected = 101.0 * (1 - (offset + trail) / 100.0)
        self.assertAlmostEqual(engine.baseline, expected, places=9)
        engine.on_tick(102.0, 3.0)
        expected = 102.0 * (1 - (offset + trail) / 100.0)
        self.assertAlmostEqual(engine.baseline, expected, places=9)

    def test_call_trail_never_moves_down(self):
        engine = IndexCrossEngine(params(trail_pct=0.05))
        engine.on_tick(100.0, 0.0)
        engine.on_tick(101.0, 1.0)
        high_line = engine.baseline
        engine.on_tick(100.9, 2.0)
        self.assertGreaterEqual(engine.baseline, high_line)

    def test_put_trail_never_moves_up(self):
        engine = IndexCrossEngine(params(trail_pct=0.05))
        engine.on_tick(100.0, 0.0)
        engine.on_tick(99.0, 1.0)
        low_line = engine.baseline
        engine.on_tick(99.2, 2.0)
        self.assertLessEqual(engine.baseline, low_line)

    def test_flat_line_freezes_while_flat(self):
        engine = IndexCrossEngine(
            params(trail_pct=0.05, bottom_trail_pct=0.5)
        )
        engine.on_tick(100.0, 0.0)
        # small dips/rises inside the breakout band: no entry, and the flat
        # line must not follow price (it freezes)
        engine.on_tick(99.999, 1.0)
        self.assertEqual(engine.baseline, 100.0)
        engine.on_tick(100.001, 2.0)
        self.assertEqual(engine.baseline, 100.0)

    def test_call_bottom_band_does_not_block_the_profit_trail(self):
        engine = IndexCrossEngine(
            params(trail_pct=0.05, bottom_trail_pct=0.5)
        )
        engine.on_tick(100.0, 0.0)          # line forms at 100
        engine.on_tick(100.01, 1.0)         # CALL entry at 100.01
        engine.on_tick(101.0, 2.0)          # new high: profit trail locks ~100.944
        expected = 101.0 * (1 - (0.005 + 0.05) / 100.0)
        self.assertAlmostEqual(engine.baseline, expected, places=9)
        # pullback below the trailed line exits on that very tick
        self.assertIs(engine.on_tick(100.4, 3.0), Decision.EXIT)

    def test_put_bottom_band_does_not_block_the_profit_trail(self):
        engine = IndexCrossEngine(
            params(trail_pct=0.05, bottom_trail_pct=0.5)
        )
        engine.on_tick(100.0, 0.0)          # line forms at 100
        engine.on_tick(99.99, 1.0)          # PUT entry at 99.99
        engine.on_tick(98.0, 2.0)           # new low: profit trail locks ~98.0539
        expected = 98.0 * (1 + (0.005 + 0.05) / 100.0)
        self.assertAlmostEqual(engine.baseline, expected, places=9)
        # rally back above the trailed line exits on that very tick
        self.assertIs(engine.on_tick(99.5, 3.0), Decision.EXIT)

    def test_call_bottom_band_pulls_the_line_down_on_a_dip_with_exit_delay(self):
        engine = IndexCrossEngine(
            params(trail_pct=0.05, bottom_trail_pct=0.3, exit_delay_s=1.0)
        )
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)         # CALL entry
        engine.on_tick(102.0, 2.0)          # rally: line trails up to ~101.9439
        self.assertAlmostEqual(engine.baseline, 102.0 * (1 - 0.00055), places=9)
        # dip below the trailed line: exit is armed but delayed, and the bottom
        # band pulls the line down toward the live dip instead of stranding it
        engine.on_tick(101.3, 3.0)
        self.assertIsNot(engine.last_decision, Decision.EXIT)
        self.assertLessEqual(engine.baseline, 101.3 * (1 + 0.003) + 1e-9)
        self.assertGreaterEqual(engine.baseline, 101.3 * (1 + 0.003) - 1e-9)
        # delay elapses while price stays below the (pulled-down) line -> exit
        self.assertIs(engine.on_tick(101.3, 4.0), Decision.EXIT)

    def test_put_bottom_band_pulls_the_line_up_on_a_rally_with_exit_delay(self):
        engine = IndexCrossEngine(
            params(trail_pct=0.05, bottom_trail_pct=0.3, exit_delay_s=1.0)
        )
        engine.on_tick(100.0, 0.0)
        engine.on_tick(99.99, 1.0)         # PUT entry
        engine.on_tick(98.0, 2.0)          # sell-off: line trails down to ~98.0539
        self.assertAlmostEqual(engine.baseline, 98.0 * (1 + 0.00055), places=9)
        # rally above the trailed line: exit armed but delayed; band pulls the
        # line up toward the live rally
        engine.on_tick(98.7, 3.0)
        self.assertIsNot(engine.last_decision, Decision.EXIT)
        self.assertGreaterEqual(engine.baseline, 98.7 * (1 - 0.003) - 1e-9)
        self.assertLessEqual(engine.baseline, 98.7 * (1 - 0.003) + 1e-9)
        self.assertIs(engine.on_tick(98.7, 4.0), Decision.EXIT)

    def test_no_trail_in_position_when_trail_is_zero(self):
        engine = IndexCrossEngine(
            params(trail_pct=0.0, bottom_trail_pct=0.5)
        )
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)         # CALL entry
        engine.on_tick(101.0, 2.0)
        self.assertEqual(engine.baseline, 100.0)  # no trailing at all


class EntryZoneTests(unittest.TestCase):
    def test_inside_the_band_enters_without_waiting(self):
        engine = IndexCrossEngine(params(entry_zone_pct=0.01))
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(100.005, 1.0), Decision.ENTER_CALL)

    def test_outside_the_band_waits_for_a_pullback(self):
        engine = IndexCrossEngine(params(entry_zone_pct=0.01, entry_delay_s=1.0))
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(100.5, 1.0), Decision.NONE)  # far above
        self.assertIs(engine.on_tick(100.4, 2.0), Decision.NONE)  # still far
        self.assertIs(engine.on_tick(100.005, 3.0), Decision.ENTER_CALL)

    def test_zone_timeout_reforms_the_line_at_the_live_price(self):
        engine = IndexCrossEngine(
            params(entry_zone_pct=0.01, entry_zone_timeout_s=5.0, entry_delay_s=0.1)
        )
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(100.5, 1.0), Decision.NONE)   # armed at t=1
        self.assertIs(engine.on_tick(100.5, 3.0), Decision.NONE)   # still far
        self.assertAlmostEqual(engine.baseline, 100.0, places=9)
        # the clock starts after the 0.1 s delay, so the timeout is at t=6.1
        self.assertIs(engine.on_tick(100.5, 6.0), Decision.NONE)
        self.assertAlmostEqual(engine.baseline, 100.0, places=9)
        self.assertIs(engine.on_tick(100.5, 6.2), Decision.NONE)
        self.assertAlmostEqual(engine.baseline, 100.5, places=9)

    def test_zone_clock_starts_after_the_entry_delay(self):
        """A 5 s zone timeout must not expire 5 s after the breakout if the
        entry delay itself consumed part of that window."""
        engine = IndexCrossEngine(
            params(entry_zone_pct=0.01, entry_zone_timeout_s=5.0, entry_delay_s=1.0)
        )
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.5, 0.0)  # armed at t=0
        engine.on_tick(100.5, 5.5)  # 5.5 s: past the delay but inside delay+timeout
        self.assertAlmostEqual(engine.baseline, 100.0, places=9)
        engine.on_tick(100.5, 6.1)  # 6.1 s > 1.0 + 5.0
        self.assertAlmostEqual(engine.baseline, 100.5, places=9)


class GuardsInsideEngineTests(unittest.TestCase):
    def test_entry_blocked_stops_the_line_forming(self):
        engine = IndexCrossEngine(params())
        engine.set_entry_blocked(True)
        for step in range(5):
            self.assertIs(engine.on_tick(100.0 + step, float(step)), Decision.NONE)
        self.assertIsNone(engine.baseline)

    def test_entry_blocked_never_touches_an_open_position(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)
        engine.set_entry_blocked(True)
        self.assertIs(engine.on_tick(100.0, 2.0), Decision.EXIT)
        self.assertIs(engine.side, Side.NONE)


class FlipTests(unittest.TestCase):
    def test_flip_closes_and_opens_the_opposite_side(self):
        engine = IndexCrossEngine(params(flip_on_opposite=True))
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)
        self.assertIs(engine.on_tick(99.9, 2.0), Decision.EXIT)
        self.assertIs(engine.side, Side.PUT)
        self.assertAlmostEqual(engine.baseline, 99.9 * (1 - 0.005 / 100.0), places=9)

    def test_flip_respects_the_side_mode(self):
        engine = IndexCrossEngine(
            params(flip_on_opposite=True, side_mode=SideMode.UP)
        )
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)
        self.assertIs(engine.on_tick(99.9, 2.0), Decision.EXIT)
        self.assertIs(engine.side, Side.NONE)


class StateTests(unittest.TestCase):
    def test_snapshot_and_restore_keep_the_line(self):
        engine = IndexCrossEngine(params(trail_pct=0.05))
        engine.on_tick(100.0, 0.0)
        engine.on_tick(101.0, 1.0)
        snapshot = engine.snapshot()
        other = IndexCrossEngine(params(trail_pct=0.05))
        other.restore(snapshot)
        self.assertAlmostEqual(other.baseline, engine.baseline, places=9)
        self.assertIs(other.side, engine.side)

    def test_seed_arms_a_known_line(self):
        engine = IndexCrossEngine(params())
        engine.seed(200.0, Side.NONE, 200.0)
        self.assertEqual(engine.baseline, 200.0)
        self.assertIs(engine.on_tick(201.0, 1.0), Decision.ENTER_CALL)

    def test_abort_entry_returns_to_flat_but_keeps_the_line(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        engine.on_tick(100.01, 1.0)
        baseline = engine.baseline
        engine.abort_entry(100.01)
        self.assertIs(engine.side, Side.NONE)
        self.assertEqual(engine.baseline, baseline)

    def test_describe_reports_a_readable_view(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        described = engine.describe()
        self.assertEqual(described["baseline"], 100.0)
        self.assertEqual(described["side"], "none")
        self.assertTrue(math.isfinite(described["above"]))


class ParameterValidationTests(unittest.TestCase):
    def test_zero_offset_is_rejected(self):
        with self.assertRaises(ValueError):
            IndexCrossEngine(EngineParams(offset_pct=0.0))

    def test_negative_trail_is_rejected(self):
        with self.assertRaises(ValueError):
            IndexCrossEngine(EngineParams(trail_pct=-1.0))

    def test_seed_ticks_below_one_is_rejected(self):
        with self.assertRaises(ValueError):
            IndexCrossEngine(EngineParams(seed_ticks=0))

    def test_non_finite_offset_is_rejected(self):
        with self.assertRaises(ValueError):
            IndexCrossEngine(EngineParams(offset_pct=float("nan")))


if __name__ == "__main__":
    unittest.main()
