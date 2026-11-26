"""The safety layer that sits ON TOP of the strategy.

Nothing in this module changes an entry or exit rule.  Each guard only answers
one question: "should the bot be allowed to keep doing what it is doing?"

Every guard follows the same refusal rule from the playbook: **unreadable input
never fires a guard**.  A dead feed, a failed balance read or a ``None``
quantity is *unknown*, not zero, and unknown must never close a live position.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

LOGGER = logging.getLogger("sharkbot.guards")


def _readable(value: object) -> bool:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return math.isfinite(number)


@dataclass
class FeedWatchdog:
    """Detects a feed that is alive but frozen (the same price forever)."""

    freeze_after_s: float = 60.0
    last_price: float | None = None
    last_change_at: float = 0.0
    started_at: float | None = None
    fired: bool = False

    def observe(self, price: float, now: float) -> bool:
        """Return True when the price has not moved for ``freeze_after_s``."""
        if not _readable(price) or not math.isfinite(now):
            # unreadable tick => never fire
            return False
        price = float(price)
        if self.started_at is None:
            self.started_at = now
            self.last_change_at = now
            self.last_price = price
            return False
        if self.last_price is None or price != self.last_price:
            self.last_price = price
            self.last_change_at = now
            if self.fired:
                LOGGER.info("price feed started moving again (%.8g)", price)
            self.fired = False
            return False
        if self.freeze_after_s <= 0:
            return False
        if now - self.last_change_at >= self.freeze_after_s:
            if not self.fired:
                self.fired = True
                LOGGER.error(
                    "price frozen at %.8g for %.0fs — square-off required",
                    price,
                    now - self.last_change_at,
                )
            return True
        return False

    def reset_motion(self, now: float) -> None:
        self.last_change_at = now
        self.fired = False


@dataclass
class OutageTracker:
    """Feed-gap detection and the post-outage reconcile decision.

    ``gap_s`` 3 s marks an outage; after ``giveup_s`` 15 s without the book the
    bot changes nothing.  A reconciled book decides the rest: believed-open but
    actually flat means the engine must be reset, an unknown quantity always
    means "do nothing".
    """

    gap_s: float = 3.0
    giveup_s: float = 15.0
    last_tick_at: float | None = None
    outage_started_at: float | None = None
    ever_received: bool = False

    def observe_tick(self, now: float) -> bool:
        """Called on every successful price read.  True = outage just ended."""
        if not math.isfinite(now):
            return False
        ended = False
        if self.last_tick_at is not None and now - self.last_tick_at >= self.gap_s:
            if self.outage_started_at is None:
                self.outage_started_at = self.last_tick_at
                LOGGER.warning(
                    "price feed gap of %.1fs — treating as an outage", now - self.last_tick_at
                )
            ended = True
        self.last_tick_at = now
        self.ever_received = True
        return ended

    def note_miss(self, now: float) -> None:
        """Called when a price read fails."""
        if not math.isfinite(now):
            return
        if self.outage_started_at is None and self.last_tick_at is not None:
            if now - self.last_tick_at >= self.gap_s:
                self.outage_started_at = self.last_tick_at
                LOGGER.warning("price feed silent for %.1fs — outage armed", now - self.last_tick_at)

    @property
    def in_outage(self) -> bool:
        return self.outage_started_at is not None

    def clear(self) -> None:
        self.outage_started_at = None

    def give_up(self, now: float) -> bool:
        """True when the outage has lasted longer than the give-up window."""
        if self.outage_started_at is None:
            return False
        return now - self.outage_started_at >= self.giveup_s

    def decide(
        self,
        *,
        believed_open: bool,
        book_quantity: float | None,
        book_read_ok: bool,
    ) -> str:
        """What to do after the feed returns.

        Returns one of ``"none"``, ``"reset"``, ``"retain"``.
        """
        if not book_read_ok or book_quantity is None:
            LOGGER.warning(
                "position book unreadable after the outage — leaving the engine "
                "untouched (a later exit/start will repair it)"
            )
            return "retain"
        actually_open = book_quantity > 0
        if believed_open and not actually_open:
            LOGGER.warning(
                "engine believed a position was open but the broker book is flat — "
                "resetting the line so trading can resume"
            )
            return "reset"
        if not believed_open and actually_open:
            LOGGER.warning(
                "broker holds %s but the engine is flat — adopting the live position",
                book_quantity,
            )
            return "adopt"
        return "none"


@dataclass
class AdverseStop:
    """Close a losing position once it gives back ``pct`` of its margin.

    Disabled by default: the shipped calibration does not configure a premium
    stop, so switching it on is a deliberate choice by the operator.
    """

    enabled: bool = False
    pct: float = 10.0
    fired: bool = False

    def should_fire(self, *, margin: float | None, unrealised_pnl: float | None) -> bool:
        if not self.enabled or self.pct <= 0:
            return False
        if not _readable(margin) or not _readable(unrealised_pnl):
            return False  # unreadable => never fire
        margin = float(margin)  # type: ignore[arg-type]
        if margin <= 0:
            return False
        loss_pct = (-float(unrealised_pnl)) / margin * 100.0  # type: ignore[arg-type]
        if loss_pct >= self.pct:
            self.fired = True
            LOGGER.error(
                "adverse stop: position is down %.2f%% of its margin (limit %.2f%%)",
                loss_pct,
                self.pct,
            )
            return True
        return False

    def reset(self) -> None:
        self.fired = False


@dataclass
class TargetLadder:
    """Book the profit, then restart the hunt one step higher.

    ``next = money in hand + step``; a loss closes at ``step + loss`` to
    recover it first.  With ``max_gap`` enabled the rung is capped at
    ``max_gap`` -- it never exceeds it.
    """

    enabled: bool = True
    step: float = 200.0
    max_gap_enabled: bool = True
    max_gap: float = 400.0
    rung: float | None = None
    pending_restart: bool = False
    seed_ticks: int = 3
    _seeded: int = 0
    _loss_recovery: bool = False

    def ensure_started(self, pnl: float) -> float | None:
        if not self.enabled or self.step <= 0:
            return None
        if self.rung is None:
            self.rung = float(self.step)
        # A rung that sits unreachably high (the account went deep negative, or
        # the step was lowered after the rung was set) must be re-anchored to
        # ``pnl + step``, otherwise ``reached()`` can never be true and the
        # ladder deadlocks -- it never fires, so the rung is never re-based.
        # A loss-recovery rung is intentionally ABOVE ``pnl + step``, so it is
        # re-anchored to the recovery level ``step + loss`` instead.
        if _readable(pnl):
            realised = float(pnl)
            if self._loss_recovery and realised < 0:
                floor = self.step - realised
            else:
                floor = realised + self.step
            if self.rung > floor:
                LOGGER.info(
                    "ladder rung re-anchored to pnl+%.0f (was %.0f)", self.step, self.rung
                )
                self.rung = floor
        return self.rung

    def reached(self, pnl: float | None) -> bool:
        if not self.enabled or self.step <= 0 or self.rung is None:
            return False
        if not _readable(pnl):
            return False
        pnl = float(pnl)  # type: ignore[arg-type]
        return pnl >= self.rung

    def on_square_off(self, pnl: float | None) -> float | None:
        """Called ONLY after a confirmed flat book."""
        if self.rung is None or not self.enabled:
            return self.rung
        if not _readable(pnl):
            # unknown PnL is not zero and not a loss: never advance the rung
            LOGGER.warning(
                "target ladder: unreadable pnl=%r; keeping rung %.2f", pnl, self.rung
            )
            return self.rung
        base = float(pnl)
        if base < 0:
            # closed at a loss: recover it before the next profit step
            # (loss 60 + step 100 -> rung 160)
            nxt = self.step - base
            self._loss_recovery = True
        else:
            nxt = base + self.step
            self._loss_recovery = False
        if self.max_gap_enabled and self.max_gap > 0 and nxt > self.max_gap:
            LOGGER.info(
                "ladder rung capped at max gap %.0f (was %.0f)", self.max_gap, nxt
            )
            nxt = self.max_gap
        self.rung = nxt
        self.pending_restart = True
        self._seeded = 0
        LOGGER.info("target ladder: next rung at %.2f", self.rung)
        return self.rung

    def note_seed_tick(self) -> bool:
        """Count ticks after a rung; True once the line may form again."""
        if not self.pending_restart:
            return False
        self._seeded += 1
        if self._seeded >= max(1, self.seed_ticks):
            self.pending_restart = False
            return True
        return False


@dataclass
class TradingWindow:
    """Session gate.  It blocks ENTRIES only -- an exit must always fire."""

    start: str | None = None
    end: str | None = None
    enabled: bool = True

    def allows_entry(self, clock_text: str) -> bool:
        if not self.enabled or not self.start or not self.end:
            return True
        return self.start <= clock_text <= self.end


@dataclass
class GuardSet:
    """Bundle so the orchestrator can hold one object."""

    feed: FeedWatchdog = field(default_factory=FeedWatchdog)
    outage: OutageTracker = field(default_factory=OutageTracker)
    adverse: AdverseStop = field(default_factory=AdverseStop)
    ladder: TargetLadder = field(default_factory=TargetLadder)
    window: TradingWindow = field(default_factory=TradingWindow)

    def blocked_entry_reason(self, clock_text: str) -> str | None:
        if not self.window.allows_entry(clock_text):
            return "outside the trading window"
        return None
