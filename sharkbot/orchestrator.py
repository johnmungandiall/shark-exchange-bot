"""The bot itself: feed -> engine -> guards -> broker.

Responsibilities, in the order they run on every loop:

1. read a price; a failed read arms the outage tracker (no decisions are made
   from a price that does not exist);
2. when the feed returns after a gap, reconcile the engine against the broker's
   position book and only then resume;
3. ask the guards whether anything must override the strategy (frozen price,
   adverse stop, target ladder);
4. feed the price to the pure engine and act on its decision;
5. persist state so a restart keeps the Base Line and the ladder rung.

Only ENTRIES pass through the session gate -- an exit always fires.
"""

from __future__ import annotations

import contextlib
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from .broker import BrokerError, Position
from .config import BotConfig
from .engine import Decision, IndexCrossEngine, Side
from .feed import PriceFeed, Tick
from .guards import GuardSet
from .state import BotState, StateStore

LOGGER = logging.getLogger("sharkbot.orchestrator")

# how long to wait before retrying a failed square-off
CLOSE_RETRY_BACKOFF_S = (0.0, 1.0, 2.0, 5.0, 10.0)


def _money(value: float) -> str:
    return f"{value:+.2f}"


@dataclass
class CycleResult:
    """What one loop iteration did — used by ``--once`` and the tests."""

    tick: Tick | None
    decision: Decision
    action: str | None = None
    error: str | None = None


class Orchestrator:
    """Wires every piece together.  No strategy logic lives here."""

    def __init__(
        self,
        config: BotConfig,
        *,
        client: Any,
        broker: Any,
        feed: PriceFeed,
        engine: IndexCrossEngine | None = None,
        guards: GuardSet | None = None,
        store: StateStore | None = None,
        state: BotState | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        log: Callable[[str], None] = LOGGER.info,
    ) -> None:
        self.config = config
        self.client = client
        self.broker = broker
        self.feed = feed
        self.engine = engine or IndexCrossEngine(config.engine)
        self.guards = guards or GuardSet()
        self.store = store or StateStore(config.state_file)
        self.state = state or BotState()
        self.clock = clock
        self.sleep = sleep
        self.log = log

        self.live = config.live
        self.realised_pnl = 0.0
        self.trades = 0
        self._busy = False
        self._close_attempts = 0
        self._close_not_before = 0.0
        self._wallet_before_entry: float | None = None
        self._started_at = self.clock()
        self._last_save = 0.0
        self._pending_restart = False
        self._halted_reason: str | None = None
        self._mark_price: float | None = None

    # ------------------------------------------------------------------ boot
    def bootstrap(self) -> None:
        """Load the saved state and reconcile it with the live broker book."""
        self.state = self.store.load()
        if self.state.engine.baseline is not None:
            self.engine.restore(self.state.engine)
            LOGGER.info(
                "resumed the saved line: base=%.8g side=%s",
                self.state.engine.baseline,
                self.state.engine.side,
            )
        self.realised_pnl = self.state.realised_pnl
        if self.state.ladders_rung is not None:
            self.guards.ladder.rung = self.state.ladders_rung
        self._apply_daily_reset()

        self.broker.ensure_preferences()
        position = self.broker.open_position()
        believed_open = self.engine.side is not Side.NONE
        if position is None and believed_open:
            LOGGER.warning(
                "saved state says a position is open but the broker book is flat — "
                "resetting the line"
            )
            self.engine.reset()
            self.state.believed_open_side = None
            self.state.believed_quantity = None
        elif position is not None:
            expected = Side.CALL if position.side == "LONG" else Side.PUT
            LOGGER.info(
                "broker holds %s %s qty=%s @ %s — adopting it",
                position.side,
                position.symbol,
                position.quantity,
                position.entry_price,
            )
            if self.engine.side is not expected:
                self.engine.reset()
                self.engine.seed(position.entry_price, expected, position.entry_price)
            self.state.believed_open_side = expected.value
            self.state.believed_quantity = position.quantity
        self._save(force=True)

    def _apply_daily_reset(self) -> None:
        today = datetime.fromtimestamp(self.clock()).date().isoformat()
        if self.state.day and self.state.day != today:
            LOGGER.info("new trading day (%s) — resetting the realised PnL", today)
            self.realised_pnl = 0.0
            self.guards.ladder.rung = None
        self.state.day = today

    # ------------------------------------------------------------------- run
    def run(self, *, max_cycles: int | None = None) -> int:
        """The main loop.  Returns a process exit code."""
        self.bootstrap()
        LOGGER.info(
            "starting %s mode on %s (%sx %s, margin %.2f %s/trade)",
            "LIVE" if self.live else "PAPER",
            self.config.symbol,
            self.config.leverage,
            self.config.margin_mode,
            self.config.margin_per_trade_inr,
            self.config.margin_asset,
        )
        cycles = 0
        try:
            while self._halted_reason is None:
                self.cycle()
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                self.sleep(self.config.poll_interval_s)
        except KeyboardInterrupt:
            LOGGER.warning("interrupted — saving state and shutting down")
            print()
            return 130
        finally:
            self._save(force=True)
            self._shutdown_report()
        return 0

    def cycle(self) -> CycleResult:
        """One iteration: read, reconcile, guard, decide, act."""
        now = self.clock()
        tick = self.feed.read()

        if tick is None:
            self.guards.outage.note_miss(now)
            if self.guards.outage.give_up(now) and self._open_side() is not None:
                self._halted_reason = "feed outage exceeded the give-up window"
                LOGGER.error(
                    "no price for %.0fs — halting new decisions; the position is "
                    "left untouched so a dead feed can never close a trade",
                    now - (self.guards.outage.outage_started_at or now),
                )
            return CycleResult(tick=None, decision=Decision.NONE, error="feed")

        price = tick.price
        now = tick.at
        self._mark(price)

        if self.guards.outage.observe_tick(now):
            self._reconcile()

        if self.guards.feed.observe(price, now):
            LOGGER.error("price-frozen watchdog fired — squaring off")
            self._close_position("price-frozen watchdog")
            self.engine.reset()
            self.guards.feed.reset_motion(now)
            return CycleResult(tick=tick, decision=Decision.NONE, action="freeze-square-off")

        stop = self._adverse_stop_triggered(price)
        if stop:
            self._close_position("adverse stop")
            self.engine.reset()
            self.guards.adverse.reset()
            return CycleResult(tick=tick, decision=Decision.NONE, action="adverse-stop")

        if self._ladder_triggered(price):
            self._close_position("target ladder")
            self._restart_after_ladder(price)
            return CycleResult(tick=tick, decision=Decision.NONE, action="ladder-restart")

        if self._pending_restart:
            if self.guards.ladder.note_seed_tick():
                self._pending_restart = False
                LOGGER.info("target ladder: line may form again from %.8g", price)
            self._save()
            return CycleResult(tick=tick, decision=Decision.NONE, action="ladder-seeding")

        if self._close_not_before > now and self.engine.side is Side.NONE:
            # a square-off is still settling: keep the watermark frozen
            self.engine.set_flat_suppressed(True)

        decision = self.engine.on_tick(price, now)
        result = CycleResult(tick=tick, decision=decision)

        if decision in (Decision.ENTER_CALL, Decision.ENTER_PUT):
            reason = self.guards.blocked_entry_reason(self._clock_text(now))
            if reason is not None:
                LOGGER.info("entry blocked: %s", reason)
                # go back to flat but KEEP the line: only the entry is gated
                self.engine.abort_entry(price)
                result.action = f"entry-blocked ({reason})"
                self._save()
                return result
            side = "LONG" if decision is Decision.ENTER_CALL else "SHORT"
            result.action = self._enter(side, price)
        elif decision is Decision.EXIT:
            result.action = self._exit(price)
        elif self._close_not_before > now and self.engine.side is Side.NONE:
            self.engine.set_flat_suppressed(False)

        self._save()
        return result

    # ------------------------------------------------------------- actions
    def _enter(self, side: str, price: float) -> str:
        if self._busy:
            LOGGER.debug("entry skipped: another action is in flight")
            return "busy-skip"
        self._busy = True
        try:
            existing = self.broker.open_position()
            if existing is not None:
                if existing.side == side:
                    LOGGER.info("already holding %s — no second position opened", side)
                    return "already-open"
                LOGGER.warning(
                    "refusing to stack %s on top of %s — closing the old leg first",
                    side,
                    existing.side,
                )
                if not self.broker.close("switching side"):
                    self.engine.reset()
                    return "close-failed"
            self._wallet_before_entry = self.broker.available_balance()
            position = self.broker.open(side, price)
            self.state.believed_open_side = (
                Side.CALL.value if side == "LONG" else Side.PUT.value
            )
            self.state.believed_quantity = position.quantity
            self.log(
                f"ENTER {side} {position.quantity} {self.config.symbol} @ {price} "
                f"(margin {position.margin:.2f} {self.config.margin_asset})"
            )
            return f"entered-{side.lower()}"
        except BrokerError as exc:
            LOGGER.error("entry failed: %s — resetting the line", exc)
            self.engine.reset()
            return f"entry-failed: {exc}"
        finally:
            self._busy = False

    def _exit(self, price: float) -> str:
        if self._busy:
            LOGGER.debug("exit skipped: another action is in flight")
            return "busy-skip"
        self._busy = True
        try:
            return self._close_position("strategy exit", price=price)
        finally:
            self._busy = False

    def _close_position(self, reason: str, price: float | None = None) -> str:
        """Close with suppression on, so the line cannot drift under a live leg."""
        self.engine.set_flat_suppressed(True)
        self._close_not_before = self.clock() + 6.0
        position = self.broker.open_position()
        if position is None:
            self.engine.set_flat_suppressed(False)
            self._close_not_before = 0.0
            return "already-flat"
        try:
            settled = self.broker.close(reason)
        except BrokerError as exc:
            LOGGER.error("square-off failed: %s — will retry", exc)
            self._close_attempts += 1
            self.engine.set_flat_suppressed(False)
            return f"close-failed: {exc}"
        if not settled:
            LOGGER.error("square-off did not settle — keeping the engine suppressed")
            self._close_attempts += 1
            return "close-unsettled"

        self._close_attempts = 0
        self._close_not_before = 0.0
        self.engine.set_flat_suppressed(False)
        self.state.believed_open_side = None
        self.state.believed_quantity = None
        self._record_result(position, price, reason)
        return f"closed ({reason})"

    def _record_result(self, position: Position, price: float | None, reason: str) -> None:
        pnl = self._trade_pnl(position, price)
        if pnl is not None:
            self.realised_pnl += pnl
            self.trades += 1
            self.state.realised_pnl = self.realised_pnl
            self.log(
                f"CLOSE {position.side} {position.quantity} ({reason}) "
                f"pnl {_money(pnl)} — total {_money(self.realised_pnl)}"
            )
        self._apply_daily_reset()

    def _trade_pnl(self, position: Position, price: float | None) -> float | None:
        """Realised PnL: wallet delta when available, else the price move."""
        after = self.broker.available_balance()
        if self._wallet_before_entry is not None and after is not None:
            delta = after - self._wallet_before_entry
            self._wallet_before_entry = None
            return delta
        mark = price if price is not None else self._last_mark
        if mark is None or not math.isfinite(mark) or mark <= 0:
            return None
        notional = position.quantity * position.entry_price
        if position.side == "LONG":
            return (mark - position.entry_price) / position.entry_price * notional
        return (position.entry_price - mark) / position.entry_price * notional

    # -------------------------------------------------------------- guards
    def _adverse_stop_triggered(self, price: float) -> bool:
        guard = self.guards.adverse
        if not guard.enabled:
            return False
        position = self.broker.open_position()
        if position is None:
            return False
        pnl = self._position_pnl(position, price)
        margin = position.margin if position.margin > 0 else None
        return guard.should_fire(margin=margin, unrealised_pnl=pnl)

    def _position_pnl(self, position: Position, price: float) -> float | None:
        if not math.isfinite(price) or price <= 0:
            return None
        if position.entry_price <= 0 or not math.isfinite(position.entry_price):
            return None
        notional = position.quantity * position.entry_price
        if position.side == "LONG":
            return (price - position.entry_price) / position.entry_price * notional
        return (position.entry_price - price) / position.entry_price * notional

    def _ladder_triggered(self, price: float) -> bool:
        """Fire when money in hand (realised + unrealised) reaches the rung."""
        ladder = self.guards.ladder
        if not ladder.enabled:
            return False
        ladder.ensure_started(self.realised_pnl)
        position = self.broker.open_position()
        if position is None:
            return False
        unrealised = self._position_pnl(position, price)
        total = self.realised_pnl + (unrealised or 0.0)
        if not ladder.reached(total):
            return False
        LOGGER.info(
            "target ladder rung %.2f reached (total %.2f, realised %.2f) — squaring off",
            ladder.rung or 0.0,
            total,
            self.realised_pnl,
        )
        return True

    def _restart_after_ladder(self, price: float) -> None:
        """Square-off must be confirmed flat before the ladder advances."""
        if self.broker.flat_quantity() != 0.0:
            LOGGER.error("ladder restart deferred: the position has not settled flat")
            return
        # the rung counts FIRST, then the engine is reset again: ticks that
        # arrive during the square-off window must be thrown away
        self.engine.reset()
        self.guards.ladder.on_square_off(self.realised_pnl)
        self.state.ladders_rung = self.guards.ladder.rung
        self._pending_restart = True
        LOGGER.info(
            "ladder restarted near %.8g; waiting %d tick(s), next rung %.2f",
            price,
            max(1, self.guards.ladder.seed_ticks),
            self.guards.ladder.rung or 0.0,
        )

    def _reconcile(self) -> None:
        believed_open = self.engine.side is not Side.NONE
        try:
            position = self.broker.open_position()
            book_ok = True
            quantity = 0.0 if position is None else position.quantity
        except Exception as exc:  # noqa: BLE001 - any read failure means "unknown"
            LOGGER.warning("position book unreadable during reconcile: %s", exc)
            book_ok = False
            quantity = None
        verdict = self.guards.outage.decide(
            believed_open=believed_open, book_quantity=quantity, book_read_ok=book_ok
        )
        self.guards.outage.clear()
        if verdict == "reset":
            self.engine.reset()
            self.state.believed_open_side = None
            self.state.believed_quantity = None
        elif verdict == "adopt" and position is not None:
            side = Side.CALL if position.side == "LONG" else Side.PUT
            self.engine.reset()
            self.engine.seed(position.entry_price, side, position.entry_price)
        self._save(force=True)

    # -------------------------------------------------------------- helpers
    @property
    def _last_mark(self) -> float | None:
        return self._mark_price

    def _mark(self, price: float) -> None:
        self._mark_price = price
        if hasattr(self.broker, "update_mark"):
            with contextlib.suppress(Exception):
                self.broker.update_mark(price)

    def _open_side(self) -> str | None:
        return None if self.engine.side is Side.NONE else self.engine.side.value

    def _clock_text(self, now: float) -> str:
        return datetime.fromtimestamp(now).strftime("%H:%M:%S")

    def _save(self, *, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._last_save < 5.0:
            return
        self.state.engine = self.engine.snapshot()
        self.state.ladders_rung = self.guards.ladder.rung
        self.state.realised_pnl = self.realised_pnl
        self.state.updated_at = now
        try:
            self.store.save(self.state)
        except OSError as exc:
            LOGGER.error("could not persist state: %s", exc)
        self._last_save = now

    def _shutdown_report(self) -> None:
        position = None
        with contextlib.suppress(Exception):
            position = self.broker.open_position()
        LOGGER.info(
            "stopped after %.0fs: %d trade(s), realised %s, position %s",
            self.clock() - self._started_at,
            self.trades,
            _money(self.realised_pnl),
            "none" if position is None else f"{position.side} {position.quantity}",
        )
        if position is not None:
            LOGGER.warning(
                "a %s position of %s %s is still open — the bot did not close it on "
                "shutdown; run with --close-all to square off",
                position.side,
                position.quantity,
                position.symbol,
            )

    def describe(self) -> dict[str, Any]:
        return {
            "mode": "LIVE" if self.live else "PAPER",
            "symbol": self.config.symbol,
            "leverage": self.config.leverage,
            "margin_mode": self.config.margin_mode,
            "margin_per_trade": self.config.margin_per_trade_inr,
            "realised_pnl": round(self.realised_pnl, 2),
            "trades": self.trades,
            "ladder_rung": self.guards.ladder.rung,
            "halted": self._halted_reason,
            "engine": self.engine.describe(),
        }
