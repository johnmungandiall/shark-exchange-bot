"""Append-only daily JSONL store of price ticks for the dashboard chart.

The chart needs *past* data even though the exchange offers no market-history
endpoint (Shark/Pi42 do not expose klines).  This module persists every tick
the orchestrator records — one JSON line per tick, one file per UTC day — so
the dashboard can page backward through time, including after restarts.

Assumptions (documented, not hidden):
- SINGLE WRITER per day file: one dashboard process owns the log, so a line
  order within a file is the order it was appended.  Two processes writing the
  same day file would interleave lines and break both the binary search and the
  gap/break detection — callers must not do that.
- Monotonic timestamps: ``write_tick`` silently DROPS a tick whose ``t`` is
  older than the last accepted tick (backwards clock jumps, NTP corrections).
  This keeps every day file time-ordered for the binary search.

Design notes:
- files are named by the TICK's own timestamp (UTC), not the wall clock;
- ``read_range`` never raises and skips malformed/partial lines (a null price
  is skipped, not fatal);
- reads use a per-file byte-offset index that is extended INCREMENTALLY from
  the last known byte offset (the current day's file grows on every flush, so
  a full rebuild per poll would defeat the point); the index is only rebuilt
  from scratch if the file shrank (truncation/replacement);
- writes are buffered and flushed in chunks / at most once per second, so a
  slow disk cannot stall the trading loop; ``read_range`` and ``earliest_t``
  flush first (only when the buffer is non-empty), and a public ``flush()``
  exists for the service's timer/close paths;
- old days are pruned at rollover (``CHART_LOG_RETENTION_DAYS``); a value of
  0 disables pruning entirely (all days are kept).
"""

from __future__ import annotations

import bisect
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("sharkbot.chartlog")

ENV_ENABLED = "CHART_LOG_ENABLED"
ENV_DIR = "CHART_LOG_DIR"
ENV_RETENTION = "CHART_LOG_RETENTION_DAYS"

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_FLUSH_CHUNK = 128          # flush after this many buffered lines
_FLUSH_INTERVAL_S = 1.0     # ... or this long
_MAX_DAY_SCAN = 31          # never walk more days than this per read
_DEFAULT_RETENTION_DAYS = 7


def _load_dotenv(path: Path) -> dict[str, str]:
    try:
        return {
            line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.lstrip().startswith("#")
        }
    except OSError:
        return {}


def _day_of(ts: float) -> str:
    """UTC calendar day of a timestamp — this is the day-file key."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _parse_day(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _day_from_path(path: Path) -> datetime | None:
    return _parse_day(path.stem.removeprefix("chart_"))


class ChartLog:
    """Thread-safe, append-only daily tick store.  Never raises into callers."""

    def __init__(
        self,
        enabled: bool = True,
        directory: str | Path | None = None,
        retention_days: int = _DEFAULT_RETENTION_DAYS,
    ) -> None:
        self.enabled = enabled
        self.directory = Path(directory) if directory else None
        self.retention_days = max(0, int(retention_days))
        self._lock = threading.Lock()
        self._fh = None
        self._day: str | None = None
        self._io_warns = 0
        self._buf: list[str] = []
        self._last_flush = 0.0
        self._last_t: float | None = None  # monotonic guard (single writer)
        # path -> [known_bytes, [(t, byte_offset), ...]]
        self._index_cache: dict[Path, list] = {}

    # ------------------------------------------------------------------ env
    @classmethod
    def from_env(cls, default_dir: str | Path | None = None) -> "ChartLog":
        """Build from ``CHART_LOG_*`` environment vars (with .env fallback)."""
        dotenv = _load_dotenv(PROJECT_ROOT / ".env")
        raw = (
            os.environ.get(ENV_ENABLED) or dotenv.get(ENV_ENABLED) or ""
        ).strip().lower()
        enabled = raw not in ("0", "false", "no", "off")
        directory = (
            os.environ.get(ENV_DIR) or dotenv.get(ENV_DIR) or ""
        ).strip() or default_dir
        raw_days = (
            os.environ.get(ENV_RETENTION) or dotenv.get(ENV_RETENTION) or ""
        ).strip()
        try:
            days = int(raw_days) if raw_days else _DEFAULT_RETENTION_DAYS
        except ValueError:
            days = _DEFAULT_RETENTION_DAYS
        return cls(enabled=enabled, directory=directory, retention_days=days)

    # ------------------------------------------------------------- internals
    def _warn(self, message: str, exc: BaseException) -> None:
        if self._io_warns < 5:
            LOGGER.warning("%s: %s", message, exc)
            self._io_warns += 1

    def _prune_old(self) -> None:
        """Delete chart day files older than the retention window (best-effort)."""
        if self.retention_days <= 0 or self.directory is None:
            return
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        try:
            for path in self.directory.glob("chart_*.jsonl"):
                day = _day_from_path(path)
                if day is not None and day < cutoff:
                    try:
                        path.unlink()
                    except OSError as exc:
                        self._warn("chart log prune failed", exc)
        except OSError as exc:
            self._warn("chart log prune scan failed", exc)

    def _read_tail_t(self, path: Path) -> float | None:
        """Last tick time already present in a file (bounded tail scan)."""
        try:
            with open(path, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                if not size:
                    return None
                fh.seek(max(0, size - 8192))
                data = fh.read().decode("utf-8", errors="replace")
        except OSError:
            return None
        for line in reversed(data.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                return float(obj["t"])
            except (ValueError, TypeError, KeyError):
                continue
        return None

    def _ensure_open_for_day(self, day: str) -> bool:
        if not self.enabled or self.directory is None:
            return False
        if self._fh is not None and day == self._day:
            return True
        try:
            if self._fh is not None:
                self._flush_locked()
                self._fh.close()
            self.directory.mkdir(parents=True, exist_ok=True)
            self._prune_old()
            path = self.directory / f"chart_{day}.jsonl"
            # newline="\n" so files and byte offsets are identical across OSes
            self._fh = open(path, "a", encoding="utf-8", newline="\n")
            self._day = day
            # init the monotonic guard from what the file already holds
            # (a restart with a clock behind the last logged tick must not
            # unsort today's file)
            if self._last_t is None:
                self._last_t = self._read_tail_t(path)
            return True
        except OSError as exc:
            self._warn("chart log unavailable", exc)
            return False

    def _flush_locked(self) -> None:
        if not self._buf or self._fh is None:
            return
        try:
            self._fh.writelines(self._buf)
            self._fh.flush()
        except OSError as exc:
            self._warn("chart log write failed", exc)
        self._buf.clear()
        self._last_flush = time.time()

    # ----------------------------------------------------------------- write
    def write_tick(
        self,
        now: float,
        price: float,
        above: Any,
        baseline: Any,
        below: Any,
    ) -> None:
        """Buffer one tick record.  Never raises into the caller.

        A tick whose timestamp is older than the last accepted one is dropped
        (monotonic guard) so every day file stays time-ordered.
        """
        now = float(now)
        day = _day_of(now)
        line = json.dumps(
            {
                "t": round(now, 3),
                "price": float(price),
                "above": above,
                "baseline": baseline,
                "below": below,
            },
            default=str,
        ) + "\n"
        with self._lock:
            if self._last_t is not None and now < self._last_t:
                return  # backwards clock jump / reorder — drop
            if not self._ensure_open_for_day(day):
                return
            # _ensure_open_for_day may have initialized _last_t from the file's
            # tail (restart with a clock behind the last logged tick) — re-check
            # after opening so that tick is still dropped
            if self._last_t is not None and now < self._last_t:
                return
            self._last_t = now
            self._buf.append(line)
            if (
                len(self._buf) >= _FLUSH_CHUNK
                or time.time() - self._last_flush >= _FLUSH_INTERVAL_S
            ):
                self._flush_locked()

    def flush(self) -> None:
        """Flush buffered ticks to disk.  Never raises."""
        with self._lock:
            self._flush_locked()

    # ------------------------------------------------------------------ read
    def _build_index(self, path: Path) -> list[tuple[float, int]]:
        """(t, byte_offset) per line, extended incrementally from last offset."""
        try:
            size = path.stat().st_size
        except OSError as exc:
            self._warn("chart log stat failed", exc)
            return []
        cached = self._index_cache.get(path)
        if cached is not None and cached[0] <= size:
            known, entries = cached
            if known == size:
                return entries
            # append-only growth: read only the new bytes, keep old entries
            extended = list(entries)
            new_known = known
            last_complete = known
            try:
                with open(path, "rb") as fh:
                    fh.seek(known)
                    while True:
                        offset = fh.tell()
                        line = fh.readline()
                        if not line:
                            break
                        if not line.endswith(b"\n"):
                            break  # partial trailing line — stop here
                        last_complete = offset + len(line)
                        try:
                            obj = json.loads(line.decode("utf-8"))
                            t = float(obj["t"])
                        except (ValueError, TypeError, KeyError):
                            continue
                        extended.append((t, offset))
                    new_known = fh.tell()
            except OSError as exc:
                self._warn("chart log index extend failed", exc)
                return entries
            # Roll the known offset back to the last COMPLETE line: if the scan
            # stopped on a partial trailing line (writer mid-flush), EOF is past
            # the last good line and advancing would make the finished line
            # invisible forever.
            if new_known > last_complete:
                new_known = last_complete
            if len(extended) > len(entries):
                self._index_cache[path] = [new_known, extended]
            return extended
        # full rebuild (also when the file shrank / was replaced)
        entries: list[tuple[float, int]] = []
        known = 0
        try:
            with open(path, "rb") as fh:
                while True:
                    offset = fh.tell()
                    line = fh.readline()
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        break
                    try:
                        obj = json.loads(line.decode("utf-8"))
                        t = float(obj["t"])
                    except (ValueError, TypeError, KeyError):
                        continue
                    entries.append((t, offset))
                known = fh.tell()
        except OSError as exc:
            self._warn("chart log index failed", exc)
            return []
        self._index_cache[path] = [known, entries]
        return entries

    def read_range(
        self, start: float, end: float
    ) -> list[tuple[float, float, Any, Any, Any]]:
        """Ticks with ``start <= t <= end``, ascending, from persisted files.

        Returns [] on any IO / parse problem; malformed lines and null prices
        are skipped, never fatal.  A per-file byte-offset index keeps each read
        proportional to the window size, not the file size.  Bufferred ticks
        are flushed first so unflushed writes are immediately visible.
        """
        if not self.enabled or self.directory is None:
            return []
        with self._lock:
            self._flush_locked()
        try:
            start_f = float(start)
            end_f = float(end)
        except (OverflowError, OSError, ValueError):
            return []
        # Clamp absurd spans to the 31-day scan horizon so a bad caller asking
        # for (0, now) gets the recent past, not a silent empty result.
        span_cap = _MAX_DAY_SCAN * 86400
        if end_f - start_f > span_cap:
            start_f = end_f - span_cap
        if end_f <= start_f:
            return []
        try:
            start_day = _parse_day(_day_of(start_f))
            end_day = _parse_day(_day_of(end_f))
        except (OverflowError, OSError, ValueError):
            return []
        if start_day is None or end_day is None:
            return []
        out: list[tuple[float, float, Any, Any, Any]] = []
        day = start_day
        guard = 0
        while day is not None and day <= end_day and guard <= _MAX_DAY_SCAN:
            path = self.directory / f"chart_{day.strftime('%Y-%m-%d')}.jsonl"
            if path.is_file():
                entries = self._build_index(path)
                if entries:
                    i = bisect.bisect_left(entries, (start_f, -1))
                    try:
                        with open(path, encoding="utf-8") as fh:
                            for t, offset in entries[i:]:
                                if t > end_f:
                                    break
                                fh.seek(offset)
                                line = fh.readline()
                                if not line.strip():
                                    continue
                                try:
                                    obj = json.loads(line)
                                    t2 = float(obj["t"])
                                except (ValueError, TypeError, KeyError):
                                    continue
                                if t2 < start_f:
                                    continue
                                if t2 > end_f:
                                    break
                                try:
                                    price = float(obj.get("price"))
                                except (ValueError, TypeError, KeyError):
                                    continue  # store price line, skip it
                                out.append(
                                    (
                                        t2,
                                        price,
                                        obj.get("above"),
                                        obj.get("baseline"),
                                        obj.get("below"),
                                    )
                                )
                    except OSError as exc:
                        self._warn("chart log read failed", exc)
            day += timedelta(days=1)
            guard += 1
        return out

    def earliest_t(self) -> float | None:
        """Timestamp of the oldest stored tick (across day files), or None."""
        if not self.enabled or self.directory is None:
            return None
        with self._lock:
            self._flush_locked()
        try:
            paths = sorted(self.directory.glob("chart_*.jsonl"))
        except OSError:
            return None
        for path in paths:
            try:
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        try:
                            obj = json.loads(line)
                            t = float(obj["t"])
                        except (ValueError, TypeError, KeyError):
                            continue
                        return t
            except OSError:
                continue
        return None

    def close(self) -> None:
        with self._lock:
            if self._buf:
                try:
                    if self._fh is not None:
                        self._fh.writelines(self._buf)
                        self._fh.flush()
                except OSError:
                    pass
                self._buf.clear()
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
            self._day = None
