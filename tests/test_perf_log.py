"""Tests for the perf logger, engine/orchestrator instrumentation, and the
``perf_report`` CLI analyzer."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from sharkbot.engine import Decision, EngineParams, IndexCrossEngine, Side, SideMode
from sharkbot.guards import AutoRounds, TargetLadder
from sharkbot.perf_log import PerfLog, ist_iso
from sharkbot.perf_report import TRADE_CSV_COLUMNS, run as perf_report_run

from tests.test_orchestrator import build
from tests.test_service_ui import make_service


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
        sideways_mode="manual",
        chop_window_s=60.0,
        min_efficiency_ratio=0.0,
        min_range_pct=0.0,
        chop_max_crosses=0,
        chop_cooldown_s=0.0,
    )
    base.update(overrides)
    return EngineParams(**base)


class PerfLogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def read_lines(self, logs: Path) -> list[dict]:
        out = []
        for f in sorted(logs.glob("perf_*.jsonl")):
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    out.append(json.loads(line))
        return out

    def test_record_writes_jsonl_envelope(self):
        log = PerfLog(enabled=True, directory=self.tmp / "logs")
        self.addCleanup(log.close)
        log.record("trade_closed", mode="paper", symbol="SOLINR", side="LONG", qty=1.0)

        events = self.read_lines(self.tmp / "logs")
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["event"], "trade_closed")
        self.assertEqual(ev["mode"], "paper")
        self.assertEqual(ev["symbol"], "SOLINR")
        self.assertEqual(ev["side"], "LONG")
        self.assertEqual(ev["qty"], 1.0)
        self.assertIn("ts", ev)
        self.assertIn("iso_ist", ev)
        self.assertIn("session_id", ev)
        self.assertRegex(ev["iso_ist"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+0530$")

    def test_daily_filename_pattern(self):
        log = PerfLog(enabled=True, directory=self.tmp / "logs")
        self.addCleanup(log.close)
        log.record("session_summary", mode="paper", symbol="SOLINR")
        files = list((self.tmp / "logs").glob("perf_*.jsonl"))
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0].name, r"^perf_\d{4}-\d{2}-\d{2}\.jsonl$")

    def test_disabled_writes_nothing(self):
        log = PerfLog(enabled=False, directory=self.tmp / "logs")
        log.record("trade_closed", mode="paper", symbol="SOLINR")
        self.assertFalse((self.tmp / "logs").exists())

    def test_from_env_defaults_enabled_when_unset(self):
        os.environ.pop("PERF_LOG_ENABLED", None)
        os.environ.pop("PERF_LOG_DIR", None)
        self.addCleanup(os.environ.pop, "PERF_LOG_ENABLED", None)
        self.addCleanup(os.environ.pop, "PERF_LOG_DIR", None)
        log = PerfLog.from_env(default_dir=self.tmp / "logs")
        self.addCleanup(log.close)
        self.assertTrue(log.enabled)
        log.record("session_summary", mode="paper", symbol="SOLINR")
        self.assertTrue(list((self.tmp / "logs").glob("perf_*.jsonl")))

    def test_io_fault_never_raises(self):
        # a file where the directory should be => every open fails
        blocker = self.tmp / "blocker"
        blocker.write_text("x", encoding="utf-8")
        log = PerfLog(enabled=True, directory=blocker / "sub")
        self.addCleanup(log.close)
        for _ in range(6):  # must never raise, only warn (bounded)
            log.record("trade_closed", mode="paper", symbol="SOLINR")

    def test_from_env_honors_env(self):
        os.environ["PERF_LOG_ENABLED"] = "true"
        os.environ["PERF_LOG_DIR"] = str(self.tmp / "envlogs")
        self.addCleanup(os.environ.pop, "PERF_LOG_ENABLED", None)
        self.addCleanup(os.environ.pop, "PERF_LOG_DIR", None)
        log = PerfLog.from_env(default_dir=self.tmp / "ignored")
        self.addCleanup(log.close)
        self.assertTrue(log.enabled)
        self.assertEqual(log.directory, self.tmp / "envlogs")
        log.record("session_summary", mode="paper", symbol="SOLINR")
        files = list((self.tmp / "envlogs").glob("perf_*.jsonl"))
        self.assertTrue(files, "perf file was not written")
        self.assertIn(
            '"event": "session_summary"', files[0].read_text(encoding="utf-8")
        )


class EngineTelemetryTests(unittest.TestCase):
    def test_peaks_track_extremes_and_reset_on_open(self):
        engine = IndexCrossEngine(params(exit_delay_s=5.0))
        engine.on_tick(100.0, 0.0)          # line forms
        self.assertIs(engine.on_tick(100.006, 1.0), Decision.ENTER_CALL)
        engine.on_tick(100.01, 2.0)
        engine.on_tick(99.998, 3.0)         # adverse, exit armed (delayed)
        engine.on_tick(100.02, 4.0)         # favorable, recovers above baseline
        self.assertAlmostEqual(engine._peak_favorable_price, 100.02)
        self.assertAlmostEqual(engine._peak_adverse_price, 99.998)
        # a fresh open resets the per-trade telemetry
        engine.reset()
        self.assertIsNone(engine._peak_favorable_price)
        self.assertIsNone(engine._peak_adverse_price)
        self.assertIsNone(engine._baseline_at_entry)

    def test_bottom_trail_moves_counted_only_when_baseline_moves(self):
        engine = IndexCrossEngine(
            params(trail_pct=0.05, bottom_trail_pct=0.05, exit_delay_s=5.0)
        )
        engine.on_tick(100.0, 0.0)          # line forms at 100
        engine.on_tick(100.006, 1.0)        # enter CALL
        self.assertEqual(engine._bottom_trail_moves, 0)
        engine.on_tick(100.2, 2.0)
        self.assertEqual(engine._bottom_trail_moves, 0)
        # a deep dip pulls the baseline down via the bottom trail (exit still
        # delayed, so the position is open when the trail runs)
        engine.on_tick(99.95, 3.0)
        self.assertGreaterEqual(engine._bottom_trail_moves, 1)
        self.assertLess(engine.baseline, 100.14489)
        engine.reset()
        self.assertEqual(engine._bottom_trail_moves, 0)

    def test_entry_overshoot_and_baseline_at_entry(self):
        engine = IndexCrossEngine(params())
        engine.on_tick(100.0, 0.0)
        self.assertIs(engine.on_tick(100.05, 1.0), Decision.ENTER_CALL)
        self.assertAlmostEqual(engine._baseline_at_entry, 100.0)
        # above = 100 * (1 + 0.005/100) = 100.005
        expected = (100.05 - 100.005) / 100.005 * 100.0
        self.assertAlmostEqual(engine._entry_overshoot_pct, expected, places=6)

    def test_zone_events_arm_and_timeout(self):
        engine = IndexCrossEngine(
            params(entry_delay_s=0.2, entry_zone_pct=0.01, entry_zone_timeout_s=1.0)
        )
        engine.on_tick(100.0, 0.0)          # line forms
        self.assertIs(engine.on_tick(100.5, 1.0), Decision.NONE)  # armed
        self.assertTrue(any(ev["kind"] == "delay" for ev in engine._zone_events))
        # still outside the zone well past delay+timeout => reform
        self.assertIs(engine.on_tick(100.5, 5.0), Decision.NONE)
        self.assertTrue(
            any(ev["kind"] == "timeout_reform" for ev in engine._zone_events)
        )

    def test_skip_signal_set_when_blocked_crossing(self):
        engine = IndexCrossEngine(params(min_efficiency_ratio=0.99))
        engine.on_tick(100.0, 0.0)          # line forms
        self.assertIs(engine.on_tick(100.006, 1.0), Decision.NONE)  # blocked
        self.assertIsNotNone(engine._skip_signal)
        self.assertEqual(engine._skip_signal["side"], "call")
        self.assertAlmostEqual(engine._skip_signal["price"], 100.006)


class OrchestratorPerfTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._logs: list[PerfLog] = []
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._close_logs)

    def _close_logs(self):
        for log in self._logs:
            try:
                log.close()
            except Exception:
                pass

    def logs(self) -> Path:
        return self.tmp / "logs"

    def log(self) -> PerfLog:
        log = PerfLog(enabled=True, directory=self.logs())
        self._logs.append(log)
        return log

    def read_events(self) -> list[dict]:
        out = []
        for f in sorted(self.logs().glob("perf_*.jsonl")):
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    out.append(json.loads(line))
        return out

    def test_trade_closed_event_with_diagnostics(self):
        bot, feed, clock, _broker, _client = build(self.tmp, perf_log=self.log())
        bot.bootstrap()
        feed.push(600.0)
        clock.advance(1)
        bot.cycle()  # line forms (above = 600.03)
        feed.push(601.0)
        clock.advance(1)
        bot.cycle()  # enter (notional 601 above the exchange minimum)
        feed.push(650.0)
        clock.advance(1)
        bot.cycle()  # ride up
        feed.push(599.0)
        clock.advance(1)
        bot.cycle()  # back below baseline -> exit

        trades = [e for e in self.read_events() if e["event"] == "trade_closed"]
        self.assertEqual(len(trades), 1)
        t = trades[0]
        self.assertEqual(t["side"], "LONG")
        self.assertEqual(t["qty"], 1.0)
        self.assertAlmostEqual(t["entry_price"], 601.0)
        self.assertAlmostEqual(t["exit_price"], 599.0)
        self.assertEqual(t["exit_reason"], "baseline")
        self.assertIsNotNone(t["hold_s"])
        self.assertGreater(t["mfe_pct"], 0)
        self.assertLess(t["mae_pct"], 0)
        self.assertIsNotNone(t["giveback_pct"])
        self.assertIn("entry_overshoot_pct", t)
        self.assertIn("bottom_trail_moves", t)
        self.assertEqual(t["leverage"], 20)
        self.assertEqual(t["margin_inr"], 100.0)
        self.assertAlmostEqual(t["notional_inr"], 601.0, places=1)
        self.assertEqual(t["entry_sideways"]["mode"], "manual")

    def test_skip_signal_dedupe_and_30_60_outcomes(self):
        bot, feed, clock, _broker, _client = build(self.tmp, perf_log=self.log())
        bot.engine.params = params(min_efficiency_ratio=0.99)
        bot.bootstrap()

        # warm-up: 5 in-band ticks (line forms on the first)
        for p in (100.0, 99.999, 100.001, 99.999, 100.001):
            feed.push(p)
            clock.advance(1)
            bot.cycle()
        # blocked breakout repeated on the same second => one signal (dedupe)
        for _ in range(3):
            feed.push(100.006)
            clock.advance(1)
            bot.cycle()
        events = self.read_events()
        skips = [e for e in events if e["event"] == "signal_skipped"]
        self.assertEqual(len(skips), 1)
        self.assertEqual(skips[0]["side"], "call")
        self.assertEqual(skips[0]["sideways_mode"], "manual")

        # ride past the 30s mark
        for _ in range(16):
            feed.push(100.006)
            clock.advance(2)
            bot.cycle()
        events = self.read_events()
        outcomes = [e for e in events if e["event"] == "skip_outcome"]
        self.assertTrue(any(o.get("move_30s_pct") is not None for o in outcomes))

        # ride past the 60s mark -> final outcome with trended + move_60s_pct
        for _ in range(25):
            feed.push(100.006)
            clock.advance(2)
            bot.cycle()
        events = self.read_events()
        outcomes = [e for e in events if e["event"] == "skip_outcome"]
        self.assertTrue(any(o.get("move_60s_pct") is not None for o in outcomes))
        self.assertTrue(any(o.get("trended") is not None for o in outcomes))

    def test_settings_snapshot_on_bootstrap(self):
        bot, _feed, _clock, _broker, _client = build(self.tmp, perf_log=self.log())
        bot.bootstrap()
        snaps = [e for e in self.read_events() if e["event"] == "settings_snapshot"]
        self.assertEqual(len(snaps), 1)
        s = snaps[0]
        self.assertAlmostEqual(s["strategy"]["offset_pct"], 0.005)
        self.assertIn("sideways_mode", s["strategy"])
        self.assertEqual(s["order"]["leverage"], 20)
        self.assertEqual(s["ladder"]["enabled"], bot.config.ladder_enabled)
        self.assertIn("auto_rounds", s)
        self.assertEqual(s["symbol"], "SOLINR")

    def test_service_update_params_emits_settings_snapshot(self):
        os.environ["PERF_LOG_ENABLED"] = "true"
        os.environ["PERF_LOG_DIR"] = str(self.logs())
        self.addCleanup(os.environ.pop, "PERF_LOG_ENABLED", None)
        self.addCleanup(os.environ.pop, "PERF_LOG_DIR", None)

        service = make_service(self.tmp)
        self.addCleanup(service.perf_log.close)
        result = service.update_params({"offset_pct": 0.9})
        self.assertTrue(result["ok"], result.get("message"))

        snaps = [e for e in self.read_events() if e["event"] == "settings_snapshot"]
        self.assertEqual(len(snaps), 1)
        self.assertIn("offset_pct", snaps[0]["changed_keys"])
        self.assertAlmostEqual(snaps[0]["strategy"]["offset_pct"], 0.9)

    def test_ladder_rung_hit_event(self):
        ladder = TargetLadder(enabled=True, step=10.0, max_gap_enabled=False, seed_ticks=1)
        bot, feed, clock, _broker, _client = build(
            self.tmp, perf_log=self.log(), ladder=ladder
        )
        bot.bootstrap()
        feed.push(600.0)
        clock.advance(1)
        bot.cycle()  # line (above = 600.03)
        feed.push(605.0)
        clock.advance(1)
        bot.cycle()  # enter (notional 605 above the exchange minimum)
        feed.push(615.0)  # unrealised 10 -> rung hit
        clock.advance(1)
        bot.cycle()

        events = self.read_events()
        hits = [
            e for e in events
            if e["event"] == "ladder_event" and e.get("kind") == "rung_hit"
        ]
        self.assertEqual(len(hits), 1)
        closed = [e for e in events if e["event"] == "trade_closed"]
        self.assertTrue(closed)
        self.assertEqual(closed[0]["exit_reason"], "ladder_rung")

    def test_profit_factor_never_serializes_infinity(self):
        bot, _feed, _clock, _broker, _client = build(self.tmp, perf_log=self.log())
        bot._session_trades = [
            {
                "net": 4.7,
                "gross": 5.0,
                "fees": 0.3,
                "hold_s": 30.0,
                "mfe_pct": 5.0,
                "mae_pct": -1.0,
                "giveback_pct": 2.0,
                "near_miss": False,
                "exit_reason": "baseline",
                "side": "LONG",
            }
        ]
        bot.emit_session_summary("stop")
        summaries = [
            e for e in self.read_events() if e["event"] == "session_summary"
        ]
        self.assertEqual(len(summaries), 1)
        self.assertIsNone(summaries[0]["profit_factor"])
        raw = json.dumps(summaries[0])
        self.assertNotIn("Infinity", raw)
        self.assertNotIn("inf", raw)

    def test_clear_session_perf_resets_accumulators(self):
        bot, _feed, _clock, _broker, _client = build(self.tmp, perf_log=self.log())
        bot._session_trades = [
            {
                "net": 4.7,
                "gross": 5.0,
                "fees": 0.3,
                "hold_s": 30.0,
                "mfe_pct": 5.0,
                "mae_pct": -1.0,
                "giveback_pct": 2.0,
                "near_miss": False,
                "exit_reason": "baseline",
                "side": "LONG",
            }
        ]
        bot._skip_total = 3
        bot._skip_by_reason = {"low_er": 3}
        bot.clear_session_perf()
        self.assertEqual(bot._session_trades, [])
        self.assertEqual(bot._skip_total, 0)
        self.assertEqual(bot._skip_by_reason, {})
        bot.emit_session_summary("pnl_reset")
        summaries = [
            e for e in self.read_events() if e["event"] == "session_summary"
        ]
        self.assertEqual(summaries[0]["trades"], 0)

    def test_live_update_params_logs_new_values(self):
        os.environ["PERF_LOG_ENABLED"] = "true"
        os.environ["PERF_LOG_DIR"] = str(self.logs())
        self.addCleanup(os.environ.pop, "PERF_LOG_ENABLED", None)
        self.addCleanup(os.environ.pop, "PERF_LOG_DIR", None)

        service = make_service(self.tmp)
        self.addCleanup(service.stop)
        started = service.start(live=False)
        self.assertTrue(started["ok"], started.get("message"))
        deadline = time.time() + 5.0
        while time.time() < deadline and not service.running:
            time.sleep(0.02)
        self.assertTrue(service.running, "the loop thread did not start")

        result = service.update_params({"offset_pct": 0.9})
        self.assertTrue(result["ok"], result.get("message"))

        snaps = [
            e for e in self.read_events() if e["event"] == "settings_snapshot"
        ]
        live_snaps = [
            s for s in snaps if "offset_pct" in (s.get("changed_keys") or [])
        ]
        self.assertTrue(live_snaps, "no settings snapshot from live update")
        self.assertAlmostEqual(live_snaps[-1]["strategy"]["offset_pct"], 0.9)

    def test_stop_then_start_reuses_logs(self):
        os.environ["PERF_LOG_ENABLED"] = "true"
        os.environ["PERF_LOG_DIR"] = str(self.logs())
        self.addCleanup(os.environ.pop, "PERF_LOG_ENABLED", None)
        self.addCleanup(os.environ.pop, "PERF_LOG_DIR", None)

        service = make_service(self.tmp)
        self.addCleanup(service.stop)
        self.assertTrue(service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not service.running:
            time.sleep(0.02)
        time.sleep(1.0)
        self.assertTrue(service.stop()["ok"])
        # chart log is closed by stop; the perf file holds the first session
        self.assertTrue(service.chart_log.enabled)
        # second session must re-open both logs lazily
        self.assertTrue(service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not service.running:
            time.sleep(0.02)
        time.sleep(1.0)
        before = len(self.read_events())
        result = service.update_params({"offset_pct": 0.9})
        self.assertTrue(result["ok"], result.get("message"))
        after = self.read_events()
        # the snapshot must be produced AFTER the second start (perf log was
        # re-opened), not left over from session 1
        self.assertGreater(len(after), before)
        snaps = [e for e in after if e["event"] == "settings_snapshot"]
        self.assertTrue(snaps)
        self.assertAlmostEqual(snaps[-1]["strategy"]["offset_pct"], 0.9)

    def test_atexit_hook_closes_live_chart_logs(self):
        from sharkbot.chartlog import ChartLog
        from sharkbot.service import _ATEXIT_REGISTRY, _atexit_close_chart_logs
        import weakref

        log = ChartLog(enabled=True, directory=self.tmp / "chartlogs")
        log.write_tick(time.time(), 100.0, None, None, None)
        self.assertIsNotNone(log._fh)

        class Stub:
            def __init__(self, chart_log):
                self.chart_log = chart_log

            def _close_chart_log(self):
                self.chart_log.close()

        stub = Stub(log)
        _ATEXIT_REGISTRY.append(weakref.ref(stub))
        try:
            _atexit_close_chart_logs()
            self.assertIsNone(log._fh)  # the hook actually closed the log
            self.assertEqual(_ATEXIT_REGISTRY, [])  # and pruned the registry
        finally:
            log.close()

    def test_round_start_end_events(self):
        bot, feed, clock, _broker, _client = build(self.tmp, perf_log=self.log())
        bot.guards.rounds = AutoRounds(
            enabled=True, mode="time", seconds=2.0, profit=0.0, pause_seconds=0.0
        )
        bot.bootstrap()
        for _ in range(6):
            feed.push(100.0)
            clock.advance(1)
            bot.cycle()

        events = self.read_events()
        starts = [e for e in events if e["event"] == "round_event" and e.get("kind") == "round_start"]
        ends = [e for e in events if e["event"] == "round_event" and e.get("kind") == "round_end"]
        self.assertGreaterEqual(len(starts), 1)
        self.assertGreaterEqual(len(ends), 1)
        self.assertIn("end_reason", ends[0])


class PerfReportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _write_fixture(
        self, trades: int, with_skip: bool = True, overrides: dict | None = None
    ) -> Path:
        path = self.tmp / f"perf_{trades}.jsonl"
        lines = []
        base = 1_700_000_000.0
        overrides = overrides or {}
        for i in range(trades):
            lines.append(json.dumps({
                "ts": base + i * 60,
                "iso_ist": ist_iso(base + i * 60),
                "event": "trade_closed",
                "mode": "paper",
                "symbol": "SOLINR",
                "session_id": "s1",
                "side": "LONG" if i % 2 == 0 else "SHORT",
                "qty": 1.0,
                "entry_price": 100.0,
                "exit_price": 105.0 - (i % 3) * 5.0,
                "hold_s": 30.0 + i,
                "gross_pnl_inr": 3.0,
                "fees_inr": 0.3,
                "net_pnl_inr": 2.7,
                "exit_reason": "baseline",
                "baseline_at_entry": 100.0,
                "baseline_at_exit": 103.0,
                "trailed_into_profit": True,
                "mfe_pct": 5.0,
                "mae_pct": -1.0,
                "realized_move_pct": 3.0,
                "giveback_pct": 2.0,
                "entry_overshoot_pct": 0.1,
                "bottom_trail_moves": 2,
                "trade_ticks": 50,
                "leverage": 20,
                "margin_mode": "ISOLATED",
                "margin_inr": 100.0,
                "notional_inr": 100.0,
                "peak_margin_dd_pct": 20.0,
                "peak_upnl_inr": 5.0,
                "next_rung_target_inr": 200.0,
                "ladder_near_miss": False,
                "entry_sideways": {"mode": "manual", "efficiency_ratio": 0.3},
                **overrides,
            }))
        if with_skip:
            lines.append(json.dumps({
                "ts": base + trades * 60,
                "iso_ist": ist_iso(base + trades * 60),
                "event": "signal_skipped",
                "mode": "paper",
                "symbol": "SOLINR",
                "session_id": "s1",
                "side": "call",
                "price": 100.006,
                "baseline": 100.0,
                "reason": "low_er",
                "sideways_mode": "manual",
                "er": 0.2,
                "range_pct": 0.03,
                "crosses": 0,
                "eff_min_er": 0.3,
                "eff_min_range_pct": 0.04,
            }))
            lines.append(json.dumps({
                "ts": base + (trades + 1) * 60,
                "iso_ist": ist_iso(base + (trades + 1) * 60),
                "event": "skip_outcome",
                "mode": "paper",
                "symbol": "SOLINR",
                "session_id": "s1",
                "side": "call",
                "t0": base + trades * 60,
                "reason": "low_er",
                "move_30s_pct": 0.1,
                "move_60s_pct": 0.5,
                "trended": True,
            }))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_positive_peak_margin_dd_triggers_leverage_risk(self):
        path = self._write_fixture(
            12, with_skip=False, overrides={"peak_margin_dd_pct": 75.0}
        )
        out = StringIO()
        with redirect_stdout(out):
            perf_report_run(str(path))
        self.assertIn("leverage risk", out.getvalue())

    def test_fast_winner_not_counted_as_fast_loser(self):
        path = self._write_fixture(
            12,
            with_skip=False,
            overrides={
                "hold_s": 5.0,
                "net_pnl_inr": 5.0,
                "gross_pnl_inr": 6.0,
            },
        )
        out = StringIO()
        with redirect_stdout(out):
            perf_report_run(str(path))
        text = out.getvalue()
        self.assertIn("fast-losers (<10s): 0/12", text)
        self.assertNotIn("- Fast-loser rate", text)

    def test_skip_outcome_carries_reason(self):
        path = self._write_fixture(12)
        out = StringIO()
        with redirect_stdout(out):
            perf_report_run(str(path))
        self.assertIn("reason low_er", out.getvalue())

    def test_report_prints_all_sections(self):
        path = self._write_fixture(12)
        out = StringIO()
        with redirect_stdout(out):
            perf_report_run(str(path))
        text = out.getvalue()
        for marker in (
            "1. Overall & Order/Fee health",
            "2. Strategy Inputs audit",
            "3. Sideways Filter audit",
            "4. Target Ladder audit",
            "5. Pair & Time-of-Day (IST hour buckets)",
            "6. Suggested Tuning Flags",
        ):
            self.assertIn(marker, text)
        self.assertIn("win rate", text)
        self.assertIn("trended", text)

    def test_csv_export_flattens_trades(self):
        path = self._write_fixture(12)
        csv_path = self.tmp / "out.csv"
        perf_report_run(str(path), csv_path=str(csv_path))
        rows = csv_path.read_text(encoding="utf-8").strip().splitlines()
        header = rows[0].split(",")
        self.assertIn("side", header)
        self.assertIn("net_pnl_inr", header)
        self.assertEqual(len(rows) - 1, 12)  # only trade_closed rows
        self.assertTrue(set(TRADE_CSV_COLUMNS) <= set(header))

    def test_sample_floor_suppresses_flags(self):
        path = self._write_fixture(5, with_skip=False)
        out = StringIO()
        with redirect_stdout(out):
            perf_report_run(str(path))
        text = out.getvalue()
        self.assertIn("(sample 5 < 10", text)
        self.assertNotIn("- Trailing gives back", text)


if __name__ == "__main__":
    unittest.main()
