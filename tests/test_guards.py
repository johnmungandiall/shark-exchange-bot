"""Guard tests — every guard must refuse to fire on unreadable input."""

from __future__ import annotations

import unittest

from sharkbot.guards import (
    AdverseStop,
    FeedWatchdog,
    OutageTracker,
    TargetLadder,
    TradingWindow,
)


class FeedWatchdogTests(unittest.TestCase):
    def test_first_tick_starts_the_watch_without_firing(self):
        watchdog = FeedWatchdog(freeze_after_s=5.0)
        self.assertFalse(watchdog.observe(100.0, 1000.0))
        self.assertFalse(watchdog.observe(100.0, 1002.0))

    def test_fires_only_after_the_freeze_window(self):
        watchdog = FeedWatchdog(freeze_after_s=5.0)
        watchdog.observe(100.0, 0.0)
        self.assertFalse(watchdog.observe(100.0, 4.9))
        self.assertTrue(watchdog.observe(100.0, 5.1))

    def test_a_price_change_resets_the_watch(self):
        watchdog = FeedWatchdog(freeze_after_s=5.0)
        watchdog.observe(100.0, 0.0)
        self.assertFalse(watchdog.observe(100.5, 4.0))
        self.assertFalse(watchdog.observe(100.5, 8.0))

    def test_unreadable_price_never_fires(self):
        watchdog = FeedWatchdog(freeze_after_s=1.0)
        watchdog.observe(100.0, 0.0)
        for junk in (None, float("nan"), float("inf"), "abc"):
            self.assertFalse(watchdog.observe(junk, 100.0), msg=repr(junk))

    def test_fires_only_once_per_freeze(self):
        watchdog = FeedWatchdog(freeze_after_s=5.0)
        watchdog.observe(100.0, 0.0)
        self.assertTrue(watchdog.observe(100.0, 6.0))
        self.assertTrue(watchdog.observe(100.0, 7.0))  # still frozen


class OutageTrackerTests(unittest.TestCase):
    def test_gap_arms_the_outage(self):
        tracker = OutageTracker(gap_s=3.0, giveup_s=15.0)
        self.assertFalse(tracker.observe_tick(0.0))
        self.assertFalse(tracker.observe_tick(1.0))
        self.assertTrue(tracker.observe_tick(5.0))  # 4 s gap >= 3 s
        self.assertTrue(tracker.in_outage)

    def test_missing_ticks_arm_the_outage_without_a_returning_tick(self):
        tracker = OutageTracker(gap_s=3.0, giveup_s=15.0)
        tracker.observe_tick(0.0)
        tracker.note_miss(2.0)
        self.assertFalse(tracker.in_outage)
        tracker.note_miss(4.0)
        self.assertTrue(tracker.in_outage)

    def test_give_up_only_after_the_window(self):
        tracker = OutageTracker(gap_s=3.0, giveup_s=15.0)
        tracker.observe_tick(0.0)
        tracker.note_miss(4.0)
        self.assertFalse(tracker.give_up(10.0))
        self.assertTrue(tracker.give_up(20.0))

    def test_clear_ends_the_outage(self):
        tracker = OutageTracker()
        tracker.observe_tick(0.0)
        tracker.note_miss(10.0)
        self.assertTrue(tracker.in_outage)
        tracker.clear()
        self.assertFalse(tracker.in_outage)

    def test_unknown_book_changes_nothing(self):
        tracker = OutageTracker()
        self.assertEqual(
            tracker.decide(believed_open=True, book_quantity=None, book_read_ok=False),
            "retain",
        )
        self.assertEqual(
            tracker.decide(believed_open=False, book_quantity=None, book_read_ok=False),
            "retain",
        )

    def test_believed_open_but_flat_resets(self):
        tracker = OutageTracker()
        self.assertEqual(
            tracker.decide(believed_open=True, book_quantity=0.0, book_read_ok=True),
            "reset",
        )

    def test_flat_but_broker_holds_a_position_adopts_it(self):
        tracker = OutageTracker()
        self.assertEqual(
            tracker.decide(believed_open=False, book_quantity=2.0, book_read_ok=True),
            "adopt",
        )

    def test_agreeing_books_change_nothing(self):
        tracker = OutageTracker()
        self.assertEqual(
            tracker.decide(believed_open=True, book_quantity=2.0, book_read_ok=True),
            "none",
        )
        self.assertEqual(
            tracker.decide(believed_open=False, book_quantity=0.0, book_read_ok=True),
            "none",
        )


class AdverseStopTests(unittest.TestCase):
    def test_fires_when_the_loss_reaches_the_limit(self):
        stop = AdverseStop(enabled=True, pct=10.0)
        self.assertTrue(stop.should_fire(margin=100.0, unrealised_pnl=-11.0))

    def test_does_not_fire_before_the_limit(self):
        stop = AdverseStop(enabled=True, pct=10.0)
        self.assertFalse(stop.should_fire(margin=100.0, unrealised_pnl=-5.0))
        self.assertFalse(stop.should_fire(margin=100.0, unrealised_pnl=+5.0))

    def test_disabled_never_fires(self):
        stop = AdverseStop(enabled=False, pct=10.0)
        self.assertFalse(stop.should_fire(margin=100.0, unrealised_pnl=-99.0))

    def test_zero_or_junk_input_never_fires(self):
        stop = AdverseStop(enabled=True, pct=10.0)
        self.assertFalse(stop.should_fire(margin=0.0, unrealised_pnl=-99.0))
        self.assertFalse(stop.should_fire(margin=None, unrealised_pnl=-99.0))
        self.assertFalse(stop.should_fire(margin=100.0, unrealised_pnl=None))
        self.assertFalse(stop.should_fire(margin=100.0, unrealised_pnl=float("nan")))
        self.assertFalse(stop.should_fire(margin=100.0, unrealised_pnl="abc"))

    def test_zero_pct_is_treated_as_unconfigured(self):
        stop = AdverseStop(enabled=True, pct=0.0)
        self.assertFalse(stop.should_fire(margin=100.0, unrealised_pnl=-99.0))


class TargetLadderTests(unittest.TestCase):
    def test_first_rung_equals_the_step(self):
        ladder = TargetLadder(enabled=True, step=200.0)
        self.assertEqual(ladder.ensure_started(0.0), 200.0)
        self.assertFalse(ladder.reached(199.99))
        self.assertTrue(ladder.reached(200.0))

    def test_next_rung_is_money_in_hand_plus_step(self):
        ladder = TargetLadder(enabled=True, step=200.0, max_gap_enabled=False)
        ladder.ensure_started(0.0)
        self.assertEqual(ladder.on_square_off(200.0), 400.0)
        self.assertEqual(ladder.on_square_off(410.0), 610.0)

    def test_loss_recovery_target_is_step_plus_loss(self):
        ladder = TargetLadder(enabled=True, step=200.0, max_gap_enabled=False)
        ladder.ensure_started(0.0)
        self.assertEqual(ladder.on_square_off(-60.0), 260.0)  # 60 + 200
        self.assertEqual(ladder.on_square_off(-200.0), 400.0)
        self.assertEqual(ladder.on_square_off(200.0), 400.0)  # profit unchanged

    def test_max_gap_caps_the_rung_to_itself(self):
        # loss recovery 300 + step 200 = 500 -> capped at max_gap 400
        ladder = TargetLadder(
            enabled=True, step=200.0, max_gap_enabled=True, max_gap=400.0
        )
        ladder.ensure_started(0.0)
        self.assertEqual(ladder.on_square_off(-300.0), 400.0)
        # profit money + step = 1200 -> also capped at 400
        self.assertEqual(ladder.on_square_off(1000.0), 400.0)
        # doc example: step 100, max_gap 120, loss 60 -> computed 160 -> 120
        tight = TargetLadder(
            enabled=True, step=100.0, max_gap_enabled=True, max_gap=120.0
        )
        tight.ensure_started(0.0)
        self.assertEqual(tight.on_square_off(-60.0), 120.0)
        # max gap disabled -> no cap at all
        free = TargetLadder(enabled=True, step=200.0, max_gap_enabled=False)
        free.ensure_started(0.0)
        self.assertEqual(free.on_square_off(-300.0), 500.0)

    def test_loss_recovery_rung_survives_ensure_started(self):
        # a recovery rung sits above pnl + step on purpose; the re-anchor must
        # not drag it back down to pnl + step on the next cycle
        ladder = TargetLadder(enabled=True, step=200.0, max_gap_enabled=False)
        ladder.ensure_started(0.0)
        self.assertEqual(ladder.on_square_off(-60.0), 260.0)
        self.assertEqual(ladder.ensure_started(-60.0), 260.0)  # not 140
        # once the recovery is banked, the flag clears and the normal re-anchor
        # (pnl + step) applies again
        self.assertEqual(ladder.on_square_off(300.0), 500.0)
        self.assertFalse(ladder._loss_recovery)
        self.assertEqual(ladder.ensure_started(-400.0), -200.0)

    def test_capped_recovery_rung_survives_ensure_started(self):
        ladder = TargetLadder(
            enabled=True, step=100.0, max_gap_enabled=True, max_gap=120.0
        )
        ladder.ensure_started(0.0)
        self.assertEqual(ladder.on_square_off(-60.0), 120.0)  # capped
        self.assertEqual(ladder.ensure_started(-60.0), 120.0)  # stays capped

    def test_unreadable_pnl_never_advances_the_rung(self):
        ladder = TargetLadder(enabled=True, step=200.0, max_gap_enabled=False)
        ladder.ensure_started(0.0)
        ladder.on_square_off(300.0)
        self.assertEqual(ladder.rung, 500.0)
        for junk in (None, float("nan"), "abc"):
            self.assertEqual(ladder.on_square_off(junk), 500.0)
        self.assertTrue(ladder.pending_restart)
        self.assertEqual(ladder.rung, 500.0)

    def test_unreadable_pnl_never_reaches_the_rung(self):
        ladder = TargetLadder(enabled=True, step=200.0)
        ladder.ensure_started(0.0)
        for junk in (None, float("nan"), "abc"):
            self.assertFalse(ladder.reached(junk), msg=repr(junk))

    def test_seed_ticks_are_counted_after_a_rung(self):
        ladder = TargetLadder(enabled=True, step=200.0, seed_ticks=3)
        ladder.ensure_started(0.0)
        ladder.on_square_off(200.0)
        self.assertFalse(ladder.note_seed_tick())
        self.assertFalse(ladder.note_seed_tick())
        self.assertTrue(ladder.note_seed_tick())
        self.assertFalse(ladder.pending_restart)

    def test_rung_is_reanchored_when_unreachable(self):
        # account went deep negative after the rung was set: the rung must be
        # pulled down to pnl + step so the ladder can fire again
        ladder = TargetLadder(enabled=True, step=200.0)
        ladder.ensure_started(0.0)          # rung = 200
        self.assertEqual(ladder.rung, 200.0)
        ladder.ensure_started(-2506.0)     # deep loss -> re-anchor
        self.assertEqual(ladder.rung, -2306.0)
        self.assertTrue(ladder.reached(-2306.0))
        self.assertFalse(ladder.reached(-2400.0))

    def test_rung_is_not_pulled_up_when_pnl_rises(self):
        ladder = TargetLadder(enabled=True, step=200.0)
        ladder.ensure_started(0.0)          # rung = 200
        self.assertEqual(ladder.ensure_started(500.0), 200.0)  # never lifted

    def test_disabled_ladder_does_nothing(self):
        ladder = TargetLadder(enabled=False, step=200.0)
        self.assertIsNone(ladder.ensure_started(0.0))
        self.assertFalse(ladder.reached(10_000.0))


class TradingWindowTests(unittest.TestCase):
    def test_inside_the_window_allows_entry(self):
        window = TradingWindow(start="09:15:00", end="15:30:00")
        self.assertTrue(window.allows_entry("09:15:00"))
        self.assertTrue(window.allows_entry("12:00:00"))
        self.assertTrue(window.allows_entry("15:30:00"))

    def test_outside_the_window_blocks_entry(self):
        window = TradingWindow(start="09:15:00", end="15:30:00")
        self.assertFalse(window.allows_entry("09:14:59"))
        self.assertFalse(window.allows_entry("15:30:01"))

    def test_disabled_or_unset_window_always_allows(self):
        self.assertTrue(TradingWindow().allows_entry("03:00:00"))
        self.assertTrue(TradingWindow(start="09:15:00", end="15:30:00", enabled=False)
                        .allows_entry("03:00:00"))


if __name__ == "__main__":
    unittest.main()
