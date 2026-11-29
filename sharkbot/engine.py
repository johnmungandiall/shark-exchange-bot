"""Pure Index Cross decision engine.

A direct port of ``IndexCrossEngine.onTick`` described in
``copy stetegy/index-cross-bot-skill.md`` (sections 2 and 5) with the
calibration exported from the Qwantonomous app
(``qwantonomous-index-cross-NIFTY-2026-11-25T11-52-38.073331.json``).

The engine is deliberately pure: no sockets, no orders, no timers.  Feed it a
price and a monotonic timestamp and it answers with a decision.  Everything
else (order routing, guards, recovery) lives outside so it stays unit-testable
without a market.

Rules implemented, one to one with the skill document:

  * Base Line forms after ``seed_ticks`` *distinct* prices; a repeated price is
    treated as a stale broker replay and never anchors the line.
  * CALL entry above ``base * (1 + offset%)``, PUT entry below
    ``base * (1 - offset%)``; side mode and the entry window can veto an entry
    but never an exit.
  * Exit is always the Base Line (CALL ``price <= base``, PUT ``price >= base``).
  * Trailing distance is ``offset + trail`` -- never ``trail`` alone, which is
    the trap that puts the line on top of the entry price and square-offs on the
    next tick.
  * Flat bottom trail ratchets the line DOWN only (``min``) and never rises.
  * ``flat_suppressed`` stops the watermark being banked while an async
    square-off is still in flight.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Any, Sequence


class Decision(str, Enum):
    """What the orchestrator should do with this tick."""

    NONE = "NONE"
    ENTER_CALL = "ENTER_CALL"
    ENTER_PUT = "ENTER_PUT"
    EXIT = "EXIT"


class Side(str, Enum):
    NONE = "none"
    CALL = "call"
    PUT = "put"


class SideMode(str, Enum):
    """Which breakout directions are allowed to open."""

    BOTH = "both"
    UP = "up"
    DOWN = "down"

    @classmethod
    def parse(cls, raw: object) -> "SideMode":
        text = str(raw or "both").strip().lower()
        aliases = {"both": cls.BOTH, "up": cls.UP, "call": cls.UP, "down": cls.DOWN, "put": cls.DOWN}
        if text not in aliases:
            raise ValueError(f"side mode must be one of both/up/down, got {raw!r}")
        return aliases[text]


def _valid_price(price: object) -> bool:
    """A junk price (None, NaN, inf, zero, negative) must never decide anything."""
    try:
        value = float(price)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and value > 0.0


# Relative tolerance for the band comparisons.  ``base * (1 + pct/100)`` lands a
# hair away from the decimal level in binary floating point, so a price the
# operator sees as "exactly on the line" would otherwise decide on the last bit.
# 1e-9 relative is a million times smaller than any market tick.
_REL_EPS = 1e-9


def _ge(price: float, level: float) -> bool:
    """``price >= level`` allowing for representational noise."""
    return price >= level - abs(level) * _REL_EPS


def _le(price: float, level: float) -> bool:
    """``price <= level`` allowing for representational noise."""
    return price <= level + abs(level) * _REL_EPS


@dataclass
class EngineParams:
    """Tunables; defaults are the shipped Index Cross defaults."""

    offset_pct: float = 0.005
    trail_pct: float = 0.05
    bottom_trail_pct: float = 0.05
    bottom_offset_pct: float = 0.005  # display only -- never decides anything
    seed_ticks: int = 1
    entry_zone_pct: float = 0.01
    entry_zone_timeout_s: float = 5.0
    entry_delay_s: float = 0.0
    exit_delay_s: float = 0.0
    flip_on_opposite: bool = False
    side_mode: SideMode = SideMode.BOTH
    # --- sideways-market skip filters (0 = off, current behaviour) ---------
    chop_window_s: float = 60.0
    min_efficiency_ratio: float = 0.0
    min_range_pct: float = 0.0
    chop_max_crosses: int = 0
    chop_cooldown_s: float = 0.0
    # mode: "off" disables entirely (manual presets kept), "auto"
    # self-calibrates from recent ticks, "manual" uses the fields above
    sideways_mode: str = "manual"

    def validate(self) -> None:
        if not math.isfinite(self.offset_pct) or self.offset_pct <= 0:
            raise ValueError("offset_pct must be a finite number > 0")
        for name in ("trail_pct", "bottom_trail_pct", "bottom_offset_pct"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite number >= 0")
        if self.seed_ticks < 1:
            raise ValueError("seed_ticks must be >= 1")
        if not math.isfinite(self.entry_zone_pct) or self.entry_zone_pct < 0:
            raise ValueError("entry_zone_pct must be >= 0")
        if not math.isfinite(self.entry_zone_timeout_s) or self.entry_zone_timeout_s < 0:
            raise ValueError("entry_zone_timeout_s must be >= 0")
        if not math.isfinite(self.entry_delay_s) or self.entry_delay_s < 0:
            raise ValueError("entry_delay_s must be >= 0")
        if not math.isfinite(self.exit_delay_s) or self.exit_delay_s < 0:
            raise ValueError("exit_delay_s must be >= 0")
        if not math.isfinite(self.chop_window_s) or self.chop_window_s < 1.0:
            raise ValueError("chop_window_s must be a finite number >= 1")
        if (
            not math.isfinite(self.min_efficiency_ratio)
            or not (0.0 <= self.min_efficiency_ratio <= 1.0)
        ):
            raise ValueError("min_efficiency_ratio must be a finite number in [0, 1]")
        for name in ("min_range_pct", "chop_cooldown_s"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite number >= 0")
        if self.chop_max_crosses < 0:
            raise ValueError("chop_max_crosses must be >= 0")
        if self.sideways_mode not in ("off", "auto", "manual"):
            raise ValueError("sideways_mode must be one of off/auto/manual")


@dataclass
class _Pending:
    armed_at: float


@dataclass
class EngineState:
    """Serialisable snapshot, so a restart does not lose the Base Line."""

    baseline: float | None = None
    side: str = Side.NONE.value
    highest: float | None = None
    lowest: float | None = None
    lowest_flat: float | None = None
    distinct: int = 0
    last_price: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "baseline": self.baseline,
            "side": self.side,
            "highest": self.highest,
            "lowest": self.lowest,
            "lowest_flat": self.lowest_flat,
            "distinct": self.distinct,
            "last_price": self.last_price,
        }


class IndexCrossEngine:
    """``on_tick(price, now) -> Decision`` and nothing else."""

    def __init__(self, params: EngineParams | None = None) -> None:
        self.params = params or EngineParams()
        self.params.validate()
        self.baseline: float | None = None
        self.side: Side = Side.NONE
        self.highest: float | None = None
        self.lowest: float | None = None
        self.lowest_flat: float | None = None
        self.distinct = 0
        self.last_price: float | None = None
        self.last_decision: Decision = Decision.NONE
        self.flip_target: Side | None = None
        self._pending_enter: _Pending | None = None
        self._pending_enter_side: Side | None = None
        self._pending_exit: _Pending | None = None
        self.entry_blocked = False
        self.flat_suppressed = False
        self.ticks = 0
        self._ticks: deque[tuple[float, float]] = deque()
        self._cross_times: deque[float] = deque()
        self._last_base_sign = 0
        self._chop_until = 0.0
        self._range_samples: deque[tuple[float, float]] = deque(
            maxlen=self._RANGE_SAMPLES_MAX
        )
        self._last_range_sample_at: float | None = None
        # ---- per-trade telemetry (read by the orchestrator for the perf log) --
        self._peak_favorable_price: float | None = None
        self._peak_adverse_price: float | None = None
        self._baseline_at_entry: float | None = None
        self._entry_overshoot_pct: float | None = None
        self._bottom_trail_moves = 0
        self._ticks_at_entry = 0
        self._entry_sideways: dict[str, Any] | None = None
        # transient observations drained by the orchestrator each cycle
        self._skip_signal: dict[str, Any] | None = None
        self._zone_events: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ state
    def reset(self) -> None:
        """Forget the line.  Used by guards, recovery and expiry rollover."""
        self.baseline = None
        self.side = Side.NONE
        self.highest = None
        self.lowest = None
        self.lowest_flat = None
        self.distinct = 0
        self.last_price = None
        self.flip_target = None
        self._pending_enter = None
        self._pending_enter_side = None
        self._pending_exit = None
        self.last_decision = Decision.NONE
        self._ticks.clear()
        self._cross_times.clear()
        self._last_base_sign = 0
        self._chop_until = 0.0
        self._range_samples.clear()
        self._last_range_sample_at = None
        self._peak_favorable_price = None
        self._peak_adverse_price = None
        self._baseline_at_entry = None
        self._entry_overshoot_pct = None
        self._bottom_trail_moves = 0
        self._ticks_at_entry = 0
        self._entry_sideways = None
        self._skip_signal = None
        self._zone_events.clear()

    def seed(self, baseline: float, side: Side = Side.NONE, price: float | None = None) -> None:
        """Re-arm the line at a known price (restart after a target ladder)."""
        if not _valid_price(baseline):
            raise ValueError("baseline must be a positive finite price")
        anchor = float(price if _valid_price(price) else baseline)
        self.reset()
        self._cross_times.clear()
        self._last_base_sign = 0
        self._chop_until = 0.0
        self.baseline = float(baseline)
        self.side = side
        self.highest = anchor
        self.lowest = anchor
        self.lowest_flat = anchor
        self.last_price = anchor

    def snapshot(self) -> EngineState:
        return EngineState(
            baseline=self.baseline,
            side=self.side.value,
            highest=self.highest,
            lowest=self.lowest,
            lowest_flat=self.lowest_flat,
            distinct=self.distinct,
            last_price=self.last_price,
        )

    def restore(self, state: EngineState) -> None:
        self.reset()
        self.baseline = state.baseline
        self.side = Side(state.side)
        self.highest = state.highest
        self.lowest = state.lowest
        self.lowest_flat = state.lowest_flat
        self.distinct = state.distinct
        self.last_price = state.last_price

    def set_entry_blocked(self, blocked: bool) -> None:
        """IV-gate equivalent: blocks NEW entries and stops the line forming."""
        self.entry_blocked = blocked

    def set_flat_suppressed(self, suppressed: bool) -> None:
        """True while a square-off is in flight: bank no watermark."""
        self.flat_suppressed = suppressed

    # ------------------------------------------------------- sideways filters
    # Range samples are kept far longer than the filter window so auto mode can
    # see the market's usual volatility (median over ~10 minutes).
    _RANGE_SAMPLE_WINDOW_S = 600.0
    _RANGE_SAMPLES_MAX = 512

    def _record_tick(self, price: float, now: float) -> None:
        """Keep a rolling (time, price) window and baseline-cross events."""
        win = max(1.0, self.params.chop_window_s)
        cutoff = now - win
        self._ticks.append((now, price))
        while self._ticks and self._ticks[0][0] < cutoff:
            self._ticks.popleft()
        if self.side is Side.NONE and self.baseline is not None:
            sign = 1 if price > self.baseline else (-1 if price < self.baseline else 0)
            if sign != 0:
                if self._last_base_sign != 0 and sign != self._last_base_sign:
                    self._cross_times.append(now)
                self._last_base_sign = sign
        while self._cross_times and self._cross_times[0] < cutoff:
            self._cross_times.popleft()
        self._sample_range(now)

    def _sample_range(self, now: float) -> None:
        """Record one high-low range sample per window length (rolling ~10 min)."""
        win = max(1.0, self.params.chop_window_s)
        if (
            self._last_range_sample_at is not None
            and now - self._last_range_sample_at < win
        ):
            return
        if len(self._ticks) < 2:
            return
        prices = [px for _, px in self._ticks]
        lo, hi = min(prices), max(prices)
        if lo <= 0:
            return
        self._range_samples.append((now, (hi - lo) / lo * 100.0))
        self._last_range_sample_at = now
        old = now - self._RANGE_SAMPLE_WINDOW_S
        while self._range_samples and self._range_samples[0][0] < old:
            self._range_samples.popleft()

    def _median_recent_range(self, now: float) -> float | None:
        """Median high-low range % across fresh samples (None until 3+ exist)."""
        old = now - self._RANGE_SAMPLE_WINDOW_S
        samples = [rng for ts, rng in self._range_samples if ts >= old]
        if len(samples) < 3:
            return None
        values = sorted(samples)
        mid = len(values) // 2
        if len(values) % 2:
            return values[mid]
        return (values[mid - 1] + values[mid]) / 2.0

    def _thresholds(self, now: float) -> dict[str, float]:
        """The thresholds the current mode actually uses (manual or auto)."""
        p = self.params
        if p.sideways_mode == "manual":
            return {
                "eff_min_er": p.min_efficiency_ratio,
                "eff_min_range_pct": p.min_range_pct,
                "eff_max_crosses": p.chop_max_crosses,
                "eff_cooldown_s": p.chop_cooldown_s,
            }
        # auto: calibrate from the live window
        win = max(1.0, p.chop_window_s)
        cutoff = now - win
        ticks = [item for item in self._ticks if item[0] >= cutoff]
        steps = [
            abs(ticks[i][1] - ticks[i - 1][1])
            for i in range(1, len(ticks))
            if abs(ticks[i][1] - ticks[i - 1][1]) > 0
        ]
        n = len(steps)
        eff_min_er = min(0.65, max(0.18, 1.8 / math.sqrt(max(1, n))))
        fallback_range = 2.5 * p.offset_pct
        median = self._median_recent_range(now)
        eff_min_range_pct = (
            max(fallback_range, 0.5 * median) if median is not None else fallback_range
        )
        return {
            "eff_min_er": eff_min_er,
            "eff_min_range_pct": eff_min_range_pct,
            "eff_max_crosses": 3,
            "eff_cooldown_s": max(15.0, 0.5 * p.chop_window_s),
        }

    def _is_sideways(self, now: float) -> bool:
        """True when the recent ticks look choppy/flat — new entries are skipped.

        mode="off" never skips; mode="manual" keeps the historical field-driven
        behaviour; mode="auto" calibrates its thresholds from the recent window.
        """
        p = self.params
        if p.sideways_mode == "off":
            return False
        th = self._thresholds(now)
        eff_min_er = th["eff_min_er"]
        eff_min_range_pct = th["eff_min_range_pct"]
        eff_max_crosses = th["eff_max_crosses"]
        if p.sideways_mode == "manual" and (
            eff_min_er <= 0 and eff_min_range_pct <= 0 and eff_max_crosses <= 0
        ):
            return False
        if now < self._chop_until:
            return True
        # 1. whipsaw cross-frequency lockout
        if eff_max_crosses > 0 and len(self._cross_times) >= eff_max_crosses:
            if th["eff_cooldown_s"] > 0:
                self._chop_until = now + th["eff_cooldown_s"]
            return True
        # the 5-tick warm-up only gates the ER / min-range filters
        if eff_min_er <= 0 and eff_min_range_pct <= 0:
            return False
        if len(self._ticks) < 5:
            return True  # window warm-up: not enough history to judge
        # 2. Kaufman Efficiency Ratio: |net move| / total path
        if eff_min_er > 0:
            net = abs(self._ticks[-1][1] - self._ticks[0][1])
            path = sum(
                abs(self._ticks[i][1] - self._ticks[i - 1][1])
                for i in range(1, len(self._ticks))
            )
            if path <= 0 or (net / path) < eff_min_er:
                return True
        # 3. minimum range: dead-flat markets are unreadable
        if eff_min_range_pct > 0:
            prices = [px for _, px in self._ticks]
            lo, hi = min(prices), max(prices)
            if lo <= 0 or ((hi - lo) / lo * 100.0) < eff_min_range_pct:
                return True
        return False

    def preload_ticks(self, ticks: Sequence[tuple[float, float]]) -> None:
        """Seed ``_ticks`` and range history from a recent-trades snapshot.

        Never touches ``baseline``/``side`` — the line still forms from live
        ticks; only the sideways-filter history is warmed up.
        """
        win = max(1.0, self.params.chop_window_s)
        loaded: list[tuple[float, float]] = []
        for t, px in ticks:
            try:
                tm, val = float(t), float(px)
            except (TypeError, ValueError):
                continue
            if _valid_price(val) and math.isfinite(tm):
                loaded.append((tm, val))
        if not loaded:
            return
        ordered = sorted(loaded, key=lambda item: item[0])
        newest = ordered[-1][0]
        cutoff = newest - win
        self._ticks.extend(item for item in ordered if item[0] >= cutoff)

        # slice the series into window-length buckets; one range sample per bucket
        self._range_samples.clear()
        bucket_start = ordered[0][0]
        bucket: list[float] = []
        prev = ordered[0][0]

        def flush(bucket_end: float) -> None:
            if len(bucket) >= 2:
                lo, hi = min(bucket), max(bucket)
                if lo > 0:
                    mid = (bucket_start + bucket_end) / 2.0
                    self._range_samples.append((mid, (hi - lo) / lo * 100.0))

        for tm, px in ordered:
            if tm >= bucket_start + win:
                flush(prev)
                bucket_start = tm
                bucket = []
            bucket.append(px)
            prev = tm
        flush(newest)
        if self._range_samples:
            self._last_range_sample_at = self._range_samples[-1][0]

    def sideways_status(self, now: float) -> dict[str, Any]:
        """Read-only live diagnosis of the sideways-skip filters for the dashboard.

        Mirrors ``_is_sideways`` but never mutates guard state (no cooldown
        arming, no warm-up side effects).  Stale ticks/crosses outside the
        configured window are ignored.
        """
        p = self.params
        cutoff = now - max(1.0, p.chop_window_s)
        ticks = [item for item in self._ticks if item[0] >= cutoff]
        cross_times = [ts for ts in self._cross_times if ts >= cutoff]
        crosses = len(cross_times)
        cooldown_left = (
            max(0.0, self._chop_until - now) if self._chop_until > 0 else 0.0
        )

        mode = p.sideways_mode
        if mode == "off":
            enabled = False
            eff_min_er = eff_min_range_pct = 0.0
            eff_max_crosses = 0
            eff_cooldown_s = 0.0
        else:
            th = self._thresholds(now)
            eff_min_er = th["eff_min_er"]
            eff_min_range_pct = th["eff_min_range_pct"]
            eff_max_crosses = th["eff_max_crosses"]
            eff_cooldown_s = th["eff_cooldown_s"]
            enabled = (
                mode == "auto"
                or eff_min_er > 0
                or eff_min_range_pct > 0
                or eff_max_crosses > 0
            )

        efficiency_ratio: float | None = None
        range_pct: float | None = None
        if len(ticks) >= 2:
            net = abs(ticks[-1][1] - ticks[0][1])
            path = sum(
                abs(ticks[i][1] - ticks[i - 1][1])
                for i in range(1, len(ticks))
            )
            if path > 0:
                efficiency_ratio = net / path
        if ticks:
            lo = min(px for _, px in ticks)
            hi = max(px for _, px in ticks)
            if lo > 0:
                range_pct = (hi - lo) / lo * 100.0

        reason: str | None = None
        if enabled:
            if now < self._chop_until:
                reason = "cooldown"
            elif eff_max_crosses > 0 and crosses >= eff_max_crosses:
                reason = "crosses"
            elif eff_min_er <= 0 and eff_min_range_pct <= 0:
                reason = None
            elif len(ticks) < 5:
                reason = "warmup"
            elif eff_min_er > 0 and (
                efficiency_ratio is None or efficiency_ratio < eff_min_er
            ):
                reason = "low_er"
            elif eff_min_range_pct > 0 and (
                range_pct is None or range_pct < eff_min_range_pct
            ):
                reason = "low_range"

        return {
            "mode": mode,
            "enabled": enabled,
            "skipping": reason is not None,
            "reason": reason,
            "efficiency_ratio": (
                round(efficiency_ratio, 6) if efficiency_ratio is not None else None
            ),
            "range_pct": round(range_pct, 4) if range_pct is not None else None,
            "crosses": crosses,
            "cooldown_remaining_s": round(cooldown_left, 1),
            "eff_min_er": round(eff_min_er, 6),
            "eff_min_range_pct": round(eff_min_range_pct, 4),
            "eff_max_crosses": int(eff_max_crosses),
            "eff_cooldown_s": round(eff_cooldown_s, 1),
        }

    @property
    def above(self) -> float | None:
        if self.baseline is None:
            return None
        return self.baseline * (1 + self.params.offset_pct / 100.0)

    @property
    def below(self) -> float | None:
        if self.baseline is None:
            return None
        return self.baseline * (1 - self.params.offset_pct / 100.0)

    @property
    def is_flat(self) -> bool:
        return self.side is Side.NONE

    # ------------------------------------------------------------------- tick
    def on_tick(self, price: float, now: float) -> Decision:
        self.ticks += 1
        if not _valid_price(price):
            return Decision.NONE
        price = float(price)

        if not math.isfinite(now):
            return Decision.NONE

        # keep the sideways-filter window warm on every tick, across trades
        self._record_tick(price, now)

        # -- entry blocked: the line must not even form (IV-warmup rule) ---
        if self.entry_blocked and self.side is Side.NONE:
            self.reset()
            return Decision.NONE

        # -- Base Line formation ------------------------------------------
        if self.baseline is None:
            if self.last_price is not None and price == self.last_price:
                return Decision.NONE  # stale replay: never anchors the line
            self.distinct += 1
            if self.distinct < self.params.seed_ticks:
                self.last_price = price
                return Decision.NONE
            self.baseline = price
            self.distinct = 0
            self.highest = price
            self.lowest = price
            self.lowest_flat = price
            self.last_price = price
            self._pending_enter = None
            self._pending_enter_side = None
            self._pending_exit = None
            self.last_decision = Decision.NONE
            return Decision.NONE

        above = self.above
        below = self.below
        assert above is not None and below is not None

        if self.side is Side.NONE:
            decision = self._decide_flat(price, now, above, below)
        elif self.side is Side.CALL:
            self.highest = price if self.highest is None else max(self.highest, price)
            self.lowest = price if self.lowest is None else min(self.lowest, price)
            if self._peak_favorable_price is None or price > self._peak_favorable_price:
                self._peak_favorable_price = price
            if self._peak_adverse_price is None or price < self._peak_adverse_price:
                self._peak_adverse_price = price
            decision = self._decide_call(price, now)
        else:
            self.lowest = price if self.lowest is None else min(self.lowest, price)
            self.highest = price if self.highest is None else max(self.highest, price)
            if self._peak_favorable_price is None or price < self._peak_favorable_price:
                self._peak_favorable_price = price
            if self._peak_adverse_price is None or price > self._peak_adverse_price:
                self._peak_adverse_price = price
            decision = self._decide_put(price, now)

        self._trail(price)
        self.last_price = price
        self.last_decision = decision
        return decision

    # ---------------------------------------------------------------- flat
    def _decide_flat(self, price: float, now: float, above: float, below: float) -> Decision:
        if self._is_sideways(now):
            self._note_skip_signal(price, above, below)
            self._clear_arm()
            return Decision.NONE

        params = self.params
        if self._pending_enter is not None and self._pending_enter_side is not None:
            side = self._pending_enter_side
            # slipped back inside the offset band -> the arm is cancelled
            if side is Side.CALL and not _ge(price, above):
                self._clear_arm()
                return Decision.NONE
            if side is Side.PUT and not _le(price, below):
                self._clear_arm()
                return Decision.NONE

            if not self._inside_zone(side, price, above, below):
                if self._zone_timed_out(now):
                    # zone timeout: stop the arm AND re-form at the live price
                    self._reform(price)
                return Decision.NONE

            if now - self._pending_enter.armed_at >= params.entry_delay_s:
                return self._open(side, price)
            return Decision.NONE

        if _ge(price, above) and self._allows(Side.CALL):
            if params.entry_delay_s <= 0:
                # Immediate mode: open on the first crossing tick, even when the
                # move overshoots the entry zone.  The zone gate only applies
                # when a confirmation delay is configured.
                return self._open(Side.CALL, price)
            self._arm(Side.CALL, now)
            return Decision.NONE

        if _le(price, below) and self._allows(Side.PUT):
            if params.entry_delay_s <= 0:
                return self._open(Side.PUT, price)
            self._arm(Side.PUT, now)
            return Decision.NONE

        return Decision.NONE

    def _note_skip_signal(self, price: float, above: float, below: float) -> None:
        """Record a blocked breakout for the perf log (deduped upstream)."""
        if _ge(price, above) and self._allows(Side.CALL):
            self._skip_signal = {
                "side": "call",
                "price": price,
                "baseline": self.baseline,
            }
        elif _le(price, below) and self._allows(Side.PUT):
            self._skip_signal = {
                "side": "put",
                "price": price,
                "baseline": self.baseline,
            }

    # ---------------------------------------------------------------- call
    def _decide_call(self, price: float, now: float) -> Decision:
        params = self.params
        assert self.baseline is not None
        if params.flip_on_opposite and _le(price, self.baseline):
            return self._flip(Side.CALL, price)
        if _le(price, self.baseline):
            return self._maybe_exit(price, now)
        self._pending_exit = None
        return Decision.NONE

    # ----------------------------------------------------------------- put
    def _decide_put(self, price: float, now: float) -> Decision:
        params = self.params
        assert self.baseline is not None
        if params.flip_on_opposite and _ge(price, self.baseline):
            return self._flip(Side.PUT, price)
        if _ge(price, self.baseline):
            return self._maybe_exit(price, now)
        self._pending_exit = None
        return Decision.NONE

    # -------------------------------------------------------------- helpers
    def _maybe_exit(self, price: float, now: float) -> Decision:
        params = self.params
        if params.exit_delay_s <= 0:
            self._close(price)
            return Decision.EXIT
        if self._pending_exit is None:
            self._pending_exit = _Pending(armed_at=now)
            return Decision.NONE
        if now - self._pending_exit.armed_at >= params.exit_delay_s:
            self._close(price)
            return Decision.EXIT
        return Decision.NONE

    def _flip(self, from_side: Side, price: float) -> Decision:
        """Close and open the opposite side on the same tick (optional mode)."""
        target = Side.PUT if from_side is Side.CALL else Side.CALL
        if not self._allows(target):
            self._close(price)
            return Decision.EXIT
        self.side = target
        self.highest = price
        self.lowest = price
        self._pending_exit = None
        self._pending_enter = None
        self._pending_enter_side = None
        self.flip_target = target
        offset = self.params.offset_pct / 100.0
        # the exit line sits on the far side of the new entry price
        self.baseline = price * (1 - offset) if target is Side.PUT else price * (1 + offset)
        return Decision.EXIT

    def _close(self, price: float) -> None:
        self.side = Side.NONE
        self._pending_exit = None
        self._pending_enter = None
        self._pending_enter_side = None
        # reseed the flat watermark at the exit price so an old low cannot
        # drag the fresh line down to a level the market already left behind
        self.lowest_flat = price
        self.highest = price
        self.lowest = price

    def _open(self, side: Side, price: float) -> Decision:
        self.side = side
        self.highest = price
        self.lowest = price
        self._pending_enter = None
        self._pending_enter_side = None
        self._pending_exit = None
        # per-trade telemetry (perf log)
        self._peak_favorable_price = price
        self._peak_adverse_price = price
        self._baseline_at_entry = self.baseline
        self._entry_overshoot_pct = self._overshoot_at_entry(side, price)
        self._bottom_trail_moves = 0
        self._ticks_at_entry = self.ticks
        self._entry_sideways = None
        return Decision.ENTER_CALL if side is Side.CALL else Decision.ENTER_PUT

    def _overshoot_at_entry(self, side: Side, price: float) -> float | None:
        """Distance past the breakout line at entry, as % of that line."""
        if self.baseline is None:
            return None
        if side is Side.CALL:
            level = self.above
        else:
            level = self.below
        if level is None or level <= 0:
            return None
        if side is Side.CALL:
            return (price - level) / level * 100.0
        return (level - price) / level * 100.0

    def abort_entry(self, price: float) -> None:
        """Undo an entry the session gate refused, keeping the Base Line."""
        self._close(price)
        self.last_decision = Decision.NONE

    def _arm(self, side: Side, now: float) -> None:
        self._pending_enter = _Pending(armed_at=now)
        self._pending_enter_side = side
        self._zone_events.append({"kind": "delay", "side": side.value, "t": now})

    def _clear_arm(self) -> None:
        self._pending_enter = None
        self._pending_enter_side = None

    def _reform(self, price: float) -> None:
        """Zone timeout: adopt the live price as the new Base Line immediately."""
        self._zone_events.append({"kind": "timeout_reform", "price": price})
        self.baseline = price
        self.highest = price
        self.lowest = price
        self.lowest_flat = price
        self.distinct = 0
        self._cross_times.clear()
        self._last_base_sign = 0
        self._clear_arm()

    def _zone_timed_out(self, now: float) -> bool:
        params = self.params
        if params.entry_zone_timeout_s <= 0 or self._pending_enter is None:
            return False
        # the clock starts AFTER the entry delay, not at the breakout itself
        return now - self._pending_enter.armed_at >= (
            params.entry_delay_s + params.entry_zone_timeout_s
        )

    def _inside_zone(self, side: Side, price: float, above: float, below: float) -> bool:
        zone = self.params.entry_zone_pct
        if zone <= 0:
            return True
        if side is Side.CALL:
            return price <= above * (1 + zone / 100.0)
        return price >= below * (1 - zone / 100.0)

    def _allows(self, side: Side) -> bool:
        mode = self.params.side_mode
        if mode is SideMode.BOTH:
            return True
        return mode is SideMode.UP if side is Side.CALL else mode is SideMode.DOWN

    def _trail(self, price: float) -> None:
        params = self.params
        assert self.baseline is not None
        distance = (params.offset_pct + params.trail_pct) / 100.0
        if self.side is Side.CALL:
            if params.trail_pct > 0 and self.highest is not None:
                self.baseline = max(self.baseline, self.highest * (1 - distance))
            # Bottom trail anchors to the LIVE price, not the stale trade-wide
            # low: in an uptrend the trade low never moves, so an anchor on it
            # would pin the line at the entry and cancel the profit trail.  The
            # live anchor only binds while price is falling, pulling the line
            # down with a dip so a deep drop cannot leave it stranded high.
            if params.trail_pct > 0 and params.bottom_trail_pct > 0:
                new_baseline = min(
                    self.baseline,
                    price * (1 + params.bottom_trail_pct / 100.0),
                )
                if new_baseline != self.baseline:
                    self._bottom_trail_moves += 1
                    self.baseline = new_baseline
            return
        if self.side is Side.PUT:
            if params.trail_pct > 0 and self.lowest is not None:
                self.baseline = min(self.baseline, self.lowest * (1 + distance))
            if params.trail_pct > 0 and params.bottom_trail_pct > 0:
                new_baseline = max(
                    self.baseline,
                    price * (1 - params.bottom_trail_pct / 100.0),
                )
                if new_baseline != self.baseline:
                    self._bottom_trail_moves += 1
                    self.baseline = new_baseline
            return

        # flat: the line freezes — no trailing while no position is open
        return

    # -------------------------------------------------------------- reporting
    def describe(self) -> dict[str, Any]:
        return {
            "baseline": None if self.baseline is None else round(self.baseline, 8),
            "above": None if self.above is None else round(self.above, 8),
            "below": None if self.below is None else round(self.below, 8),
            "side": self.side.value,
            "highest": self.highest,
            "lowest": self.lowest,
            "lowest_flat": self.lowest_flat,
            "pending_entry": None if self._pending_enter_side is None else self._pending_enter_side.value,
            "pending_exit": self._pending_exit is not None,
            "entry_blocked": self.entry_blocked,
            "flat_suppressed": self.flat_suppressed,
            "last_price": self.last_price,
            "ticks": self.ticks,
            "distinct": self.distinct,
            "seed_ticks": self.params.seed_ticks,
        }
