"""Direct unit tests for ChartLog — the persisted tick store.

Cover the failure modes the chart depends on: malformed/partial lines, null
prices, midnight rollover across day files, an unwritable directory, and
concurrent write+read.  All must never raise into callers.
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sharkbot.chartlog import ChartLog, _day_of


class ChartLogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.log = ChartLog(enabled=True, directory=self.tmp)
        self.addCleanup(self.log.close)

    def _day_path(self, day: str) -> Path:
        return self.tmp / f"chart_{day}.jsonl"

    def test_write_and_read_roundtrip(self):
        self.log.write_tick(1000.0, 100.5, 101.0, 100.0, 99.0)
        self.log.write_tick(1001.0, 100.75, None, 100.1, None)
        rows = self.log.read_range(999.0, 1002.0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][:2], (1000.0, 100.5))
        self.assertEqual(rows[1][0], 1001.0)
        self.assertIsNone(rows[1][4])

    def test_malformed_lines_are_skipped(self):
        self.log.write_tick(1000.0, 100.5, None, None, None)
        path = self._day_path("1970-01-01")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("this is not json\n")
            fh.write('{"t": "not-a-number", "price": 1}\n')
            fh.write('{"t": 1001, "price": null}\n')  # null price -> skipped
            fh.write('{"t": 1002}\n')  # missing price -> skipped
            fh.write('{"t": 1003, "price": 101.0}\n')
        rows = self.log.read_range(999.0, 2000.0)
        self.assertEqual([r[1] for r in rows], [100.5, 101.0])

    def test_midnight_rollover_spans_two_day_files(self):
        # two ticks one second apart across a UTC midnight
        mid = datetime(2026, 11, 29, tzinfo=timezone.utc)
        t1 = mid.timestamp() - 1.0
        t2 = mid.timestamp() + 1.0
        self.log.write_tick(t1, 100.0, None, None, None)
        self.log.write_tick(t2, 101.0, None, None, None)
        rows = self.log.read_range(t1 - 10, t2 + 10)
        self.assertEqual([r[1] for r in rows], [100.0, 101.0])
        # two different day files must exist
        names = sorted(p.name for p in self.tmp.glob("chart_*.jsonl"))
        self.assertEqual(len(names), 2)
        self.assertAlmostEqual(self.log.earliest_t(), t1, places=3)

    def test_unwritable_directory_never_raises(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("i am a file, not a directory", encoding="utf-8")
        log = ChartLog(enabled=True, directory=blocker)
        self.addCleanup(log.close)
        log.write_tick(1000.0, 100.0, None, None, None)  # must not raise
        self.assertEqual(log.read_range(0, 2000), [])
        self.assertIsNone(log.earliest_t())
        log.close()

    def test_disabled_log_reads_nothing(self):
        log = ChartLog(enabled=False, directory=self.tmp)
        self.assertEqual(log.read_range(0, 10_000), [])
        self.assertIsNone(log.earliest_t())

    def test_retention_prunes_old_files(self):
        old = self.tmp / "chart_2020-01-01.jsonl"
        old.write_text('{"t": 1577836800, "price": 100}\n', encoding="utf-8")
        log = ChartLog(enabled=True, directory=self.tmp, retention_days=1)
        self.addCleanup(log.close)
        log.write_tick(time.time(), 101.0, None, None, None)
        self.assertFalse(old.exists())
        today = self.tmp / f"chart_{_day_of(time.time())}.jsonl"
        self.assertTrue(today.exists())

    def test_unflushed_buffer_is_visible_to_read(self):
        # 50 ticks stay buffered (below the 128-line flush chunk); read_range
        # must flush first so they are visible without an explicit close()
        for i in range(50):
            self.log.write_tick(5000.0 + i, 100.0 + i, None, None, None)
        rows = self.log.read_range(4999.0, 5100.0)
        self.assertEqual(len(rows), 50)

    def test_index_extends_incrementally_after_append(self):
        for i in range(20):
            self.log.write_tick(6000.0 + i, 100.0 + i, None, None, None)
        self.assertEqual(len(self.log.read_range(6000.0, 6020.0)), 20)
        # append more ticks after the index was built, then read again
        for i in range(20, 40):
            self.log.write_tick(6000.0 + i, 100.0 + i, None, None, None)
        self.assertEqual(len(self.log.read_range(6000.0, 6040.0)), 40)

    def test_multi_day_read_range_stays_sorted(self):
        base = datetime(2026, 11, 28, tzinfo=timezone.utc)
        stamps = [
            base.timestamp() + 3600,
            base.timestamp() + 86400 + 1,
            base.timestamp() + 2 * 86400 + 2,
        ]
        for k, ts in enumerate(stamps):
            self.log.write_tick(ts, 100.0 + k, None, None, None)
        rows = self.log.read_range(stamps[0] - 10, stamps[-1] + 10)
        self.assertEqual([r[1] for r in rows], [100.0, 101.0, 102.0])
        times = [r[0] for r in rows]
        self.assertEqual(times, sorted(times))

    def test_concurrent_write_and_read(self):
        errors = []

        def writer():
            try:
                for i in range(200):
                    self.log.write_tick(2000.0 + i, 100.0 + i * 0.01, None, None, None)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def reader():
            try:
                for _ in range(20):
                    self.log.read_range(2000.0, 2200.0)
                    self.log.earliest_t()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        rows = self.log.read_range(2000.0, 2200.0)
        self.assertEqual(len(rows), 200)


if __name__ == "__main__":
    unittest.main()
