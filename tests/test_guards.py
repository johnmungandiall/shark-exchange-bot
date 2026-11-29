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

    def test_a_loss_cycle_is_armed_from_the_money_in_hand_too(self):
        """Reference rule: EVERY rung is pnl + step, win or loss.

        The old ``step + loss`` recovery rung is gone, so a losing cycle can
        never demand that the whole loss be re-earned before the next step.
        """
        ladder = TargetLadder(enabled=True, step=200.0, max_gap_enabled=False)
        ladder.ensure_started(0.0)
        self.assertEqual(ladder.on_square_off(-60.0), 140.0)   # -60 + 200
        self.assertEqual(ladder.on_square_off(-200.0), 0.0)    # -200 + 200
        self.assertEqual(ladder.on_square_off(200.0), 400.0)   # profit unchanged

    def test_max_gap_is_a_ceiling_from_the_money_in_hand(self):
        """The reported case: pnl -266.50 with a 500 gap => next 233.50.

        Not 500 (an absolute cap) and not 1491 (a frozen high) -- the ceiling
        is measured FROM the money in hand, exactly like the reference
        ``IndexCrossTargetLadder.capGap``.
        """
        ladder = TargetLadder(
            enabled=True, step=100.0, max_gap_enabled=True, max_gap=500.0
        )
        ladder.rung = 1491.0
        self.assertEqual(ladder.cap_gap(-266.50), 233.50)
        self.assertEqual(ladder.rung, 233.50)

    def test_cap_gap_leaves_an_honest_rung_alone(self):
        ladder = TargetLadder(
            enabled=True, step=100.0, max_gap_enabled=True, max_gap=500.0
        )
        ladder.rung = 300.0
        self.assertIsNone(ladder.cap_gap(250.0))  # 300 <= 250 + 500
        self.assertEqual(ladder.rung, 300.0)

    def test_cap_gap_is_exactly_the_ceiling_at_the_boundary(self):
        ladder = TargetLadder(
            enabled=True, step=100.0, max_gap_enabled=True, max_gap=500.0
        )
        ladder.rung = 750.0
        self.assertIsNone(ladder.cap_gap(250.0))  # exactly money + max gap
        self.assertEqual(ladder.rung, 750.0)

    def test_cap_gap_never_pushes_a_rung_up(self):
        ladder = TargetLadder(
            enabled=True, step=100.0, max_gap_enabled=True, max_gap=500.0
        )
        ladder.rung = 100.0
        # money in hand 500 => ceiling 1000, well ABOVE the rung: untouched
        self.assertIsNone(ladder.cap_gap(500.0))
        self.assertEqual(ladder.rung, 100.0)
        # and a deep loss pulls it DOWN to the ceiling, never up
        self.assertEqual(ladder.cap_gap(-900.0), -400.0)
        self.assertEqual(ladder.rung, -400.0)

    def test_cap_gap_is_a_noop_when_unconfigured_or_disabled(self):
        # OFF switch, blank/0 amount, and nonsense rung/PnL all mean "nothing to cap"
        off = TargetLadder(enabled=True, step=100.0, max_gap_enabled=False, max_gap=500.0)
        off.rung = 1491.0
        self.assertIsNone(off.cap_gap(-266.50))
        self.assertEqual(off.rung, 1491.0)

        blank = TargetLadder(enabled=True, step=100.0, max_gap_enabled=True, max_gap=0.0)
        blank.rung = 1491.0
        self.assertIsNone(blank.cap_gap(-266.50))

        junk = TargetLadder(enabled=True, step=100.0, max_gap_enabled=True, max_gap=500.0)
        junk.rung = 1491.0
        for bad in (None, float("nan"), "abc"):
            self.assertIsNone(junk.cap_gap(bad), msg=repr(bad))
        self.assertEqual(junk.rung, 1491.0)

    def test_square_off_applies_the_ceiling_to_the_fresh_rung(self):
        # pnl 1000 + step 200 = 1200, ceiling 500 above the money => 1500, so the
        # honest rung survives; a tiny step with a tight gap gets pulled down
        roomy = TargetLadder(enabled=True, step=200.0, max_gap_enabled=True, max_gap=500.0)
        roomy.ensure_started(0.0)
        self.assertEqual(roomy.on_square_off(1000.0), 1200.0)

        tight = TargetLadder(enabled=True, step=900.0, max_gap_enabled=True, max_gap=500.0)
        tight.ensure_started(0.0)
        self.assertEqual(tight.on_square_off(1000.0), 1500.0)  # 1900 -> ceiling

    def test_rung_is_reanchored_by_the_ceiling_not_by_ensure_started(self):
        # a deep loss pulls the rung down through cap_gap on the next poll, so
        # the ladder keeps climbing instead of deadlocking on an old high
        ladder = TargetLadder(enabled=True, step=200.0, max_gap_enabled=False)
        ladder.ensure_started(0.0)          # rung = 200
        self.assertEqual(ladder.rung, 200.0)
        self.assertEqual(ladder.ensure_started(-2506.0), 200.0)  # arming is one-shot
        self.assertIsNone(ladder.cap_gap(-2506.0))               # no ceiling configured
        self.assertEqual(ladder.rung, 200.0)

        capped = TargetLadder(enabled=True, step=200.0, max_gap_enabled=True, max_gap=400.0)
        capped.ensure_started(0.0)
        capped.rung = 200.0
        self.assertEqual(capped.cap_gap(-2506.0), -2106.0)  # money + 400
        self.assertTrue(capped.reached(-2106.0))
        self.assertFalse(capped.reached(-2200.0))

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

    def test_the_first_rung_is_armed_from_the_money_in_hand(self):
        # a fresh start with money already banked arms at pnl + step, never at
        # the bare step -- the level is measured from the money in hand
        ladder = TargetLadder(enabled=True, step=200.0)
        self.assertEqual(ladder.ensure_started(150.0), 350.0)
        self.assertEqual(ladder.ensure_started(900.0), 350.0)  # armed once, never lifted

    def test_arming_needs_a_readable_pnl(self):
        ladder = TargetLadder(enabled=True, step=200.0)
        for junk in (None, float("nan"), "abc"):
            self.assertIsNone(ladder.ensure_started(junk), msg=repr(junk))
        self.assertIsNone(ladder.rung)

    def test_resync_recalibrates_the_rung_to_money_plus_step(self):
        ladder = TargetLadder(enabled=True, step=200.0, max_gap_enabled=False)
        ladder.ensure_started(0.0)
        self.assertEqual(ladder.rung, 200.0)
        # a stale rung from an earlier step/PnL is replaced by money + step
        ladder.rung = 105.71
        self.assertEqual(ladder.resync(0.0), 200.0)
        self.assertEqual(ladder.resync(-94.29), 105.71)
        self.assertEqual(ladder.resync(500.0), 700.0)

    def test_resync_applies_the_ceiling(self):
        ladder = TargetLadder(enabled=True, step=900.0, max_gap_enabled=True, max_gap=500.0)
        ladder.ensure_started(0.0)
        self.assertEqual(ladder.resync(1000.0), 1500.0)  # 1900 -> ceiling

    def test_resync_is_a_noop_when_disabled_or_unreadable(self):
        off = TargetLadder(enabled=False, step=200.0)
        off.rung = 105.71
        self.assertEqual(off.resync(0.0), 105.71)
        good = TargetLadder(enabled=True, step=200.0)
        good.rung = 105.71
        for junk in (None, float("nan"), "abc"):
            self.assertEqual(good.resync(junk), 105.71, msg=repr(junk))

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
