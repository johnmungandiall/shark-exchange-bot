"""Append-only JSONL performance & strategy-tuning debug logger.

Writes one JSON object per line into a daily file (``perf_YYYY-MM-DD.jsonl``
under the configured directory).  Every dashboard setting group — strategy
inputs, trading pair, order settings, target ladder, auto rounds, sideways
filter — can be audited from these records.

The logger is deliberately defensive: it NEVER raises.  Any IO failure is
degraded to a bounded warning, so logging can never block or crash the trading
loop.  All records share a common envelope (``ts``, ``iso_ist``, ``event``,
``mode``, ``symbol``, ``session_id``); event-specific fields ride alongside.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, _load_dotenv

LOGGER = logging.getLogger("sharkbot.perf_log")

IST = timezone(timedelta(hours=5, minutes=30))

ENV_ENABLED = "PERF_LOG_ENABLED"
ENV_DIR = "PERF_LOG_DIR"


def ist_iso(ts: float | None = None) -> str:
    """IST timestamp (``YYYY-MM-DDTHH:MM:SS+0530``) for hour-of-day analysis."""
    moment = datetime.fromtimestamp(ts, IST) if ts is not None else datetime.now(IST)
    return moment.strftime("%Y-%m-%dT%H:%M:%S%z")


class PerfLog:
    """Thread-safe append-only daily JSONL writer.  Never raises."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        directory: str | Path | None = None,
        session_id: str | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.directory = Path(directory) if directory else None
        self.session_id = session_id or os.urandom(6).hex()
        self._lock = threading.Lock()
        self._day: str | None = None
        self._fh = None
        self._io_warns = 0

    # ------------------------------------------------------------------ env
    @classmethod
    def from_env(cls, default_dir: str | Path | None = None) -> "PerfLog":
        """Build from ``PERF_LOG_ENABLED`` / ``PERF_LOG_DIR`` environment vars."""
        dotenv = _load_dotenv(PROJECT_ROOT / ".env")
        raw = (
            os.environ.get(ENV_ENABLED) or dotenv.get(ENV_ENABLED) or ""
        ).strip().lower()
        enabled = raw not in ("0", "false", "no", "off")
        directory = (
            os.environ.get(ENV_DIR) or dotenv.get(ENV_DIR) or ""
        ).strip() or default_dir
        return cls(enabled=enabled, directory=directory)

    # ------------------------------------------------------------- internals
    def _warn(self, message: str, exc: BaseException) -> None:
        if self._io_warns < 5:
            LOGGER.warning("%s: %s", message, exc)
            self._io_warns += 1

    def _ensure_open(self) -> bool:
        """Open today's file on first use (or roll over at midnight)."""
        if not self.enabled or self.directory is None:
            return False
        day = datetime.now(IST).strftime("%Y-%m-%d")
        if self._fh is not None and day == self._day:
            return True
        try:
            if self._fh is not None:
                self._fh.close()
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / f"perf_{day}.jsonl"
            self._fh = open(path, "a", encoding="utf-8")
            self._day = day
            return True
        except OSError as exc:
            self._warn("perf log unavailable", exc)
            return False

    # ----------------------------------------------------------------- write
    def record(
        self,
        event: str,
        *,
        mode: str,
        symbol: str,
        **fields: Any,
    ) -> None:
        """Append one record.  Never raises into the caller."""
        payload = {
            "ts": time.time(),
            "iso_ist": ist_iso(),
            "event": event,
            "mode": mode.lower(),
            "symbol": symbol,
            "session_id": self.session_id,
            **fields,
        }
        line = json.dumps(payload, default=str) + "\n"
        with self._lock:
            if not self._ensure_open():
                return
            if self._fh is None:
                return
            try:
                self._fh.write(line)
                self._fh.flush()
            except OSError as exc:
                self._warn("perf log write failed", exc)

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
            self._day = None


# ------------------------------------------------------------------ snapshot
def settings_snapshot(config: Any) -> dict[str, Any]:
    """Full settings snapshot for ``settings_snapshot`` records.

    Field names follow the dashboard groups exactly, so the analyzer can
    attribute results to the exact configuration that produced them.
    """
    eng = config.engine
    return {
        "strategy": {
            "offset_pct": eng.offset_pct,
            "trail_pct": eng.trail_pct,
            "bottom_trail_pct": eng.bottom_trail_pct,
            "seed_ticks": eng.seed_ticks,
            "entry_zone_pct": eng.entry_zone_pct,
            "entry_delay_s": eng.entry_delay_s,
            "exit_delay_s": eng.exit_delay_s,
            "sideways_mode": eng.sideways_mode,
            "chop_window_s": eng.chop_window_s,
            "min_efficiency_ratio": eng.min_efficiency_ratio,
            "min_range_pct": eng.min_range_pct,
            "chop_max_crosses": eng.chop_max_crosses,
            "chop_cooldown_s": eng.chop_cooldown_s,
        },
        "order": {
            "leverage": config.leverage,
            "margin_mode": config.margin_mode,
            "margin_inr": config.margin_per_trade_inr,
            "fixed_qty": config.fixed_quantity,
        },
        "ladder": {
            "enabled": config.ladder_enabled,
            "step_inr": config.ladder_step,
            "max_gap_enabled": config.ladder_max_gap_enabled,
            "max_gap_inr": config.ladder_max_gap,
            "seed_ticks": config.ladder_seed_ticks,
        },
        "auto_rounds": {
            "enabled": config.rounds_enabled,
            "end_mode": config.round_limit_mode,
            "round_time_min": round(config.round_seconds / 60.0, 2),
            "round_profit_inr": config.round_profit_inr,
            "rest_min": round(config.round_pause_seconds / 60.0, 2),
            "first_start": config.round_start_at or "",
        },
    }
