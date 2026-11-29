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
from .tunables import (
    apply_tunables,
    describe_params,
    feasibility_problems,
    params_dict,
    tick_size,
)

from collections import deque
from .chartlog import ChartLog
from .perf_log import PerfLog, settings_snapshot

LOGGER = logging.getLogger("sharkbot.orchestrator")

# how long to wait before retrying a failed square-off
CLOSE_RETRY_BACKOFF_S = (0.0, 1.0, 2.0, 5.0, 10.0)

# a Stop must never turn into an unbounded close loop; the exchange allows one
# position per pair, so this is already generous headroom for stray legs
MAX_POSITIONS_TO_CLOSE = 5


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
        live: bool | None = None,
        perf_log: Any | None = None,
        chart_log: Any | None = None,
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

        # the dashboard can start the bot in a mode that differs from the
        # configured default — the mode the BROKER was built for must be the
        # mode we report, never the config default
        self.live = config.live if live is None else live
        self.perf_log = perf_log or PerfLog(enabled=False)
        self._chart_log = chart_log or ChartLog(enabled=False)
        # per-session perf-log bookkeeping
        self._open_at: float | None = None
        self._realised_at_entry: float | None = None
        self._entry_ticks = 0
        self._last_skip_log: dict[str, float] = {}
        self._pending_skips: deque[dict[str, Any]] = deque(maxlen=50)
        self._skip_total = 0
        self._skip_by_reason: dict[str, int] = {}
        self._session_trades: list[dict[str, Any]] = []
        self._round_start_at: float | None = None
        self._round_start_trades = 0
        self._round_base_realised: float | None = None
        self._round_peak_total: float | None = None
        self.realised_pnl = 0.0
        self.trades = 0
        # how many entry orders were actually sent and accepted — "trades"
        # below counts CLOSED round trips, so it stays 0 while a position is
        # open even though an order was placed
        self.orders_placed = 0
        self._busy = False
        self._close_attempts = 0
        self._close_not_before = 0.0
        self._started_at = self.clock()
        self._last_save = 0.0
        self._pending_restart = False
        # whole minutes already reported while waiting for a scheduled start,
        # so the log says it once a minute instead of on every tick
        self._schedule_logged: int | None = None
        self._halted_reason: str | None = None
        self._mark_price: float | None = None
        # bounded tick history for the dashboard chart (age + count capped)
        self._chart_ticks: deque = deque(maxlen=self.CHART_MAX_TICKS)
        # seed the live ring from the persisted log so a restart does not leave
        # the live chart empty (best-effort; never blocks startup)
        try:
            if self._chart_log.enabled:
                _now = self.clock()
                for _tick in self._chart_log.read_range(
                    _now - self.CHART_RETENTION_S, _now
                ):
                    self._chart_ticks.append(_tick)
        except Exception:  # noqa: BLE001
            pass

        # --- cooperative control + telemetry (used by the web UI) ---------
        self._stop_requested = False
        self._square_off_on_stop = False
        self._stop_square_off_result: str | None = None
        self._force_square_off = False
        self._cycles = 0
        self.last_action: str | None = None
        self.last_error: str | None = None
        self.last_price: float | None = None
        self.last_price_at: float | None = None
        self._cached_position: dict[str, Any] | None = None
        self._cached_position_obj: Position | None = None

        # The price grid, learned from the contract: a band narrower than one
        # step can never trigger, and that must be reported, never silent.
        self._tick_size: float | None = None
        self._price_precision: int | None = None
        # the parameter set already warned about, so the log says it once
        self._feasibility_warned_for: tuple[float, ...] | None = None

    # ------------------------------------------------------------------ boot
    def bootstrap(self) -> None:
        """Load the saved state and reconcile it with the live broker book."""
        self.state = self.store.load()
        # learn the contract's price grid FIRST, so saved inputs can be judged
        self.broker.ensure_preferences()
        self._load_contract_resolution()
        self._apply_saved_params()
        self._emit_settings_snapshot()
        self._maybe_preload_sideways_history()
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
        # the saved counter can be stale or zero (a restart, a day boundary, a
        # trade the Stop sweep closed) — the exchange's settled history wins
        self._reconcile_realised()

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
            self._cache_position(position)
        self._save(force=True)

    def _maybe_preload_sideways_history(self) -> None:
        """Backfill recent tick history for the sideways filters when possible.

        Uses a market-history endpoint if the client exposes one.  The current
        exchange client has NO kline / recent-trades / candle endpoint (only
        order and closed-position history), so backfill is skipped with a clear
        message and the filters warm up live instead.
        """
        eng = self.engine
        p = eng.params
        active = (
            p.sideways_mode == "auto"
            or (
                p.sideways_mode == "manual"
                and (
                    p.min_efficiency_ratio > 0
                    or p.min_range_pct > 0
                    or p.chop_max_crosses > 0
                )
            )
        )
        if not active:
            return
        source = None
        for name in ("recent_trades", "kline", "klines", "candles", "candle"):
            fn = getattr(self.client, name, None)
            if callable(fn):
                source = fn
                break
        if source is None:
            LOGGER.info(
                "sideways filters active (%s) but the client exposes no "
                "market-history endpoint (kline/recent-trades) — skipping "
                "history backfill; the filters warm up live",
                p.sideways_mode,
            )
            return
        try:
            raw = source(self.config.symbol)  # best-effort probe
        except Exception as exc:  # noqa: BLE001 - never fail startup
            LOGGER.warning("sideways history backfill unavailable: %s", exc)
            return
        ticks = [
            (t, px)
            for t, px in raw
            if isinstance(t, (int, float)) and isinstance(px, (int, float))
        ]
        if not ticks:
            return
        eng.preload_ticks(ticks)
        LOGGER.info("preloaded %d historical ticks for the sideways filters", len(ticks))

    def _load_contract_resolution(self) -> None:
        """Learn the smallest price step this contract can make."""
        try:
            rules = self.broker.rules
            self._price_precision = int(rules.price_precision)
            self._tick_size = tick_size(self._price_precision)
            LOGGER.info(
                "%s price grid: %g (pricePrecision=%d)",
                self.config.symbol,
                self._tick_size,
                self._price_precision,
            )
        except Exception as exc:  # noqa: BLE001 - a diagnostic, never fatal
            LOGGER.debug("could not read the price grid: %s", exc)

    def feasibility(self) -> list[str]:
        """Reasons no trade could trigger with the current inputs (empty = fine)."""
        return feasibility_problems(
            self.engine.params, price=self._mark_price, tick=self._tick_size
        )

    def _warn_if_infeasible(self) -> None:
        """Say it loudly ONCE per parameter set, instead of never trading.

        Keyed on the settings, not on the message: the message quotes the live
        price, so comparing text would re-log on every single tick.
        """
        problems = self.feasibility()
        if not problems:
            self._feasibility_warned_for = None
            return
        params = self.engine.params
        signature = (params.offset_pct, params.entry_zone_pct, self._tick_size or 0.0)
        if signature == self._feasibility_warned_for:
            return
        self._feasibility_warned_for = signature
        for problem in problems:
            LOGGER.error("NO TRADE CAN TRIGGER — %s", problem)

    def _apply_saved_params(self) -> None:
        """Restart on the strategy inputs the operator last saved."""
        saved = self.state.engine_params
        if not saved:
            return
        try:
            params = apply_tunables(
                self.engine.params,
                saved,
                price=self._mark_price,
                tick=self._tick_size,
            )
        except (ValueError, TypeError) as exc:
            LOGGER.error(
                "saved strategy inputs are unusable (%s) — keeping the configured ones",
                exc,
            )
            return
        self.engine.params = params
        LOGGER.info("restored saved strategy inputs: %s", describe_params(params))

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
            while self._halted_reason is None and not self._stop_requested:
                self.cycle()
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                self._wait_next_feed_tick()
            if self._stop_requested:
                LOGGER.warning("stop requested — leaving the loop")
                # The Stop flow: every open position is squared off ON THIS
                # THREAD first, and only then does the loop exit.  Ctrl+C does
                # NOT take this path (it reports the position instead), so the
                # documented interrupt behaviour is unchanged.
                if self._square_off_on_stop:
                    self._stop_square_off_result = self._square_off_before_stop()
        except KeyboardInterrupt:
            LOGGER.warning("interrupted — saving state and shutting down")
            print()
            return 130
        finally:
            self._save(force=True)
            self._shutdown_report()
            self.emit_session_summary("stop")
        return 0

    def cycle(self) -> CycleResult:
        """One iteration, with telemetry recorded for the UI."""
        try:
            result = self._cycle_inner()
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI, then re-raised
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise
        self._cycles += 1
        self.last_action = result.action
        if result.error:
            self.last_error = result.error
        elif result.action:
            self.last_error = None
        return result

    def _cycle_inner(self) -> CycleResult:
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
        self.last_price = price
        self.last_price_at = now
        self._mark(price)
        self._warn_if_infeasible()

        if self._force_square_off:
            self._force_square_off = False
            LOGGER.warning("square-off requested from the dashboard")
            action = self._close_position("manual square-off", price=price)
            self.engine.reset()
            return CycleResult(tick=tick, decision=Decision.NONE, action=action)

        if self.guards.outage.observe_tick(now):
            self._reconcile()

        # Auto rounds: one trading stretch, then square off, rest, repeat.
        # Checked BEFORE the strategy so a finished round can never open a new
        # position on the same tick it is being closed.
        round_action = self._round_step(price, now)
        if round_action is not None:
            self._save()
            return CycleResult(tick=tick, decision=Decision.NONE, action=round_action)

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

        self._drain_telemetry(price, now)
        self._record_chart_tick(now, price)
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
            position = self.broker.open(side, price)
            self.state.believed_open_side = (
                Side.CALL.value if side == "LONG" else Side.PUT.value
            )
            self.state.believed_quantity = position.quantity
            self._cache_position(position)
            self._open_at = self.clock()
            self._realised_at_entry = self.realised_pnl
            self._entry_ticks = self.engine.ticks
            try:
                self.engine._entry_sideways = self.engine.sideways_status(self._open_at)
            except Exception:  # noqa: BLE001 - telemetry only
                self.engine._entry_sideways = None
            self.orders_placed += 1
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
        self._cache_position(None)
        self._record_result(position, price, reason)
        self._emit_trade_closed(position, price, reason)
        return f"closed ({reason})"

    def _record_result(self, position: Position, price: float | None, reason: str) -> None:
        pnl = self._settle_pnl(position, price)
        if pnl is None:
            LOGGER.error(
                "the exchange has not settled the result of %s %s yet — realised P&L "
                "keeps its last known value instead of a guessed one",
                position.side,
                position.position_id or "(no id)",
            )
        else:
            self.realised_pnl += pnl
            self.trades += 1
            self.state.realised_pnl = self.realised_pnl
            self.log(
                f"CLOSE {position.side} {position.quantity} ({reason}) "
                f"pnl {_money(pnl)} — total {_money(self.realised_pnl)}"
            )
        self._reconcile_realised()
        self._apply_daily_reset()

    # ------------------------------------------------------------ perf log
    def _perf_record(self, event: str, **fields: Any) -> None:
        self.perf_log.record(
            event,
            mode="live" if self.live else "paper",
            symbol=self.config.symbol,
            **fields,
        )

    def _emit_settings_snapshot(
        self, changed_keys: list[str] | None = None
    ) -> None:
        try:
            self._perf_record(
                "settings_snapshot",
                **settings_snapshot(self.config),
                changed_keys=changed_keys or [],
            )
        except Exception as exc:  # noqa: BLE001 - logging must never break the loop
            LOGGER.warning("perf settings snapshot failed: %s", exc)

    def _map_exit_reason(self, reason: str) -> str:
        if self.engine.flip_target is not None:
            return "flip"
        if reason == "strategy exit":
            return "baseline"
        if reason == "target ladder":
            return "ladder_rung"
        if isinstance(reason, str) and reason.startswith("auto round"):
            return "round_end"
        if reason in (
            "stop — square off before shutdown",
            "manual square-off",
            "price-frozen watchdog",
        ):
            return "square_off"
        return "manual"

    def _emit_trade_closed(
        self, position: Position, price: float | None, reason: str
    ) -> None:
        """One closed trade with full strategy/order/ladder/sideways diagnostics."""
        try:
            self._build_trade_closed(position, price, reason)
        except Exception as exc:  # noqa: BLE001 - logging must never crash the loop
            LOGGER.warning("perf trade_closed record failed: %s", exc)

    def _build_trade_closed(
        self, position: Position, price: float | None, reason: str
    ) -> None:
        entry = position.entry_price
        exit_price = price if price is not None else entry
        qty = position.quantity
        side_long = position.side == "LONG"
        notional = qty * entry
        gross = (exit_price - entry) * qty if side_long else (entry - exit_price) * qty

        fee_rate = 0.0
        rules = getattr(self.broker, "rules", None)
        if rules is not None:
            try:
                fee_rate = float(getattr(rules, "taker_fee_pct", 0.0)) / 100.0
            except (TypeError, ValueError):
                fee_rate = 0.0
        fees = (notional + qty * exit_price) * fee_rate
        net = gross - fees

        eng = self.engine
        fav = eng._peak_favorable_price
        adv = eng._peak_adverse_price
        mfe_pct = mae_pct = realized_pct = giveback_pct = None
        if entry and entry > 0:
            if side_long:
                mfe_pct = (fav - entry) / entry * 100.0 if fav is not None else 0.0
                mae_pct = (adv - entry) / entry * 100.0 if adv is not None else 0.0
                realized_pct = (exit_price - entry) / entry * 100.0
            else:
                mfe_pct = (entry - fav) / entry * 100.0 if fav is not None else 0.0
                mae_pct = (entry - adv) / entry * 100.0 if adv is not None else 0.0
                realized_pct = (entry - exit_price) / entry * 100.0
            giveback_pct = mfe_pct - realized_pct

        base_entry = eng._baseline_at_entry
        base_exit = eng.baseline
        trailed_into_profit = False
        if base_entry is not None and base_exit is not None and entry and entry > 0:
            if side_long and base_exit > entry:
                trailed_into_profit = True
            elif not side_long and base_exit < entry:
                trailed_into_profit = True

        peak_upnl = 0.0
        if fav is not None and entry and entry > 0:
            peak_upnl = (fav - entry) * qty if side_long else (entry - fav) * qty

        rung = self.guards.ladder.rung
        near_miss = False
        if rung is not None and self._realised_at_entry is not None:
            base = self._realised_at_entry
            peak_total = base + peak_upnl
            target_dist = rung - base
            if target_dist > 0 and peak_total >= base + 0.7 * target_dist:
                if self.realised_pnl < rung:
                    near_miss = True

        hold_s = None
        if self._open_at is not None:
            hold_s = round(self.clock() - self._open_at, 1)

        leverage = self.config.leverage or 1
        peak_margin_dd = (
            abs(min(0.0, mae_pct)) * leverage
        ) if mae_pct is not None else None
        trade_ticks = eng.ticks - eng._ticks_at_entry

        self._perf_record(
            "trade_closed",
            side=position.side,
            qty=qty,
            entry_price=entry,
            exit_price=exit_price,
            hold_s=hold_s,
            gross_pnl_inr=round(gross, 2),
            fees_inr=round(fees, 2),
            net_pnl_inr=round(net, 2),
            exit_reason=self._map_exit_reason(reason),
            baseline_at_entry=base_entry,
            baseline_at_exit=base_exit,
            trailed_into_profit=trailed_into_profit,
            mfe_pct=round(mfe_pct, 4) if mfe_pct is not None else None,
            mae_pct=round(mae_pct, 4) if mae_pct is not None else None,
            realized_move_pct=round(realized_pct, 4) if realized_pct is not None else None,
            giveback_pct=round(giveback_pct, 4) if giveback_pct is not None else None,
            entry_overshoot_pct=eng._entry_overshoot_pct,
            bottom_trail_moves=eng._bottom_trail_moves,
            trade_ticks=trade_ticks,
            leverage=leverage,
            margin_mode=self.config.margin_mode,
            margin_inr=self.config.margin_per_trade_inr,
            notional_inr=round(notional, 2),
            peak_margin_dd_pct=(
                round(peak_margin_dd, 4) if peak_margin_dd is not None else None
            ),
            peak_upnl_inr=round(peak_upnl, 2),
            next_rung_target_inr=rung,
            ladder_near_miss=near_miss,
            entry_sideways=eng._entry_sideways,
        )
        self._session_trades.append(
            {
                "net": net,
                "gross": gross,
                "fees": fees,
                "hold_s": hold_s,
                "mfe_pct": mfe_pct,
                "mae_pct": mae_pct,
                "giveback_pct": giveback_pct,
                "near_miss": near_miss,
                "exit_reason": self._map_exit_reason(reason),
                "side": position.side,
            }
        )
        # per-trade telemetry is consumed; reset for the next trade
        eng._peak_favorable_price = None
        eng._peak_adverse_price = None
        eng._baseline_at_entry = None
        eng._entry_overshoot_pct = None
        eng._bottom_trail_moves = 0
        eng._ticks_at_entry = 0
        eng._entry_sideways = None
        self._open_at = None
        self._realised_at_entry = None

    def _drain_telemetry(self, price: float, now: float) -> None:
        self._emit_skip_signal(price, now)
        self._emit_skip_outcomes(price, now)
        self._drain_zone_events()
        self._track_round_peak(price)

    def _emit_skip_signal(self, price: float, now: float) -> None:
        sig = self.engine._skip_signal
        if sig is None:
            return
        self.engine._skip_signal = None
        side = sig["side"]
        last = self._last_skip_log.get(side)
        if last is not None and now - last < 15.0:
            return
        self._last_skip_log[side] = now
        status = self.engine.sideways_status(now)
        reason = status.get("reason") or "none"
        self._skip_total += 1
        self._skip_by_reason[reason] = self._skip_by_reason.get(reason, 0) + 1
        self._perf_record(
            "signal_skipped",
            side=side,
            price=sig["price"],
            baseline=sig.get("baseline"),
            reason=status.get("reason"),
            sideways_mode=status.get("mode"),
            er=status.get("efficiency_ratio"),
            range_pct=status.get("range_pct"),
            crosses=status.get("crosses"),
            eff_min_er=status.get("eff_min_er"),
            eff_min_range_pct=status.get("eff_min_range_pct"),
        )
        sign = 1.0 if side == "call" else -1.0
        self._pending_skips.append(
            {
                "t0": now,
                "p0": sig["price"],
                "sign": sign,
                "reason": reason,
                "m30": None,
                "sent30": False,
                "sent60": False,
            }
        )

    def _emit_skip_outcomes(self, price: float, now: float) -> None:
        kept = []
        for item in self._pending_skips:
            dt = now - item["t0"]
            p0 = item["p0"]
            move = (item["sign"] * (price - p0) / p0 * 100.0) if p0 else 0.0
            side_label = "call" if item["sign"] > 0 else "put"
            if dt >= 60.0 and not item["sent60"]:
                m30 = item["m30"] if item["sent30"] else None
                self._perf_record(
                    "skip_outcome",
                    side=side_label,
                    reason=item["reason"],
                    t0=item["t0"],
                    move_30s_pct=round(m30, 4) if m30 is not None else None,
                    move_60s_pct=round(move, 4),
                    trended=move > 0,
                )
                continue
            if dt >= 30.0 and not item["sent30"]:
                item["sent30"] = True
                item["m30"] = round(move, 4)
                self._perf_record(
                    "skip_outcome",
                    side=side_label,
                    reason=item["reason"],
                    t0=item["t0"],
                    move_30s_pct=round(move, 4),
                    move_60s_pct=None,
                    trended=None,
                )
            kept.append(item)
        self._pending_skips = deque(kept, maxlen=50)

    def _drain_zone_events(self) -> None:
        events = self.engine._zone_events
        if not events:
            return
        self.engine._zone_events = []
        for ev in events:
            self._perf_record("zone_event", **ev)

    def _track_round_peak(self, price: float) -> None:
        rounds = self.guards.rounds
        if not rounds.enabled or rounds.started_at is None:
            return
        position = self._cached_position_obj
        unrealised = None if position is None else self._position_pnl(position, price)
        total = self.realised_pnl + (unrealised or 0.0)
        if self._round_peak_total is None or total > self._round_peak_total:
            self._round_peak_total = total

    def emit_session_summary(self, reason: str = "stop") -> None:
        trades = self._session_trades
        n = len(trades)
        summary: dict[str, Any] = {"reason": reason, "trades": n}
        if n:
            wins = sum(1 for t in trades if t["net"] > 0)
            gross = sum(t["gross"] for t in trades)
            fees = sum(t["fees"] for t in trades)
            net = sum(t["net"] for t in trades)
            gross_pos = sum(t["gross"] for t in trades if t["gross"] > 0)
            gross_neg = abs(sum(t["gross"] for t in trades if t["gross"] < 0))
            profit_factor = None
            if gross_neg > 0:
                profit_factor = gross_pos / gross_neg
            holds = [t["hold_s"] for t in trades if t["hold_s"] is not None]
            mfes = [t["mfe_pct"] for t in trades if t["mfe_pct"] is not None]
            maes = [t["mae_pct"] for t in trades if t["mae_pct"] is not None]
            gbs = [t["giveback_pct"] for t in trades if t["giveback_pct"] is not None]
            summary.update(
                {
                    "win_rate": round(wins / n, 4),
                    "gross_pnl_inr": round(gross, 2),
                    "fees_inr": round(fees, 2),
                    "net_pnl_inr": round(net, 2),
                    "profit_factor": profit_factor,
                    "avg_hold_s": round(sum(holds) / len(holds), 1) if holds else None,
                    "avg_mfe_pct": round(sum(mfes) / len(mfes), 4) if mfes else None,
                    "avg_mae_pct": round(sum(maes) / len(maes), 4) if maes else None,
                    "avg_giveback_pct": round(sum(gbs) / len(gbs), 4) if gbs else None,
                    "ladder_near_misses": sum(1 for t in trades if t["near_miss"]),
                }
            )
        elapsed_min = max((self.clock() - self._started_at) / 60.0, 1e-9)
        summary["ticks_per_min"] = round(self.engine.ticks / elapsed_min, 2)
        summary["skips_total"] = self._skip_total
        summary["skips_by_reason"] = dict(self._skip_by_reason)
        self._perf_record("session_summary", **summary)

    def clear_session_perf(self) -> None:
        """Reset per-session perf accumulators after a P&L reset."""
        self._session_trades = []
        self._skip_total = 0
        self._skip_by_reason = {}
        self._pending_skips = deque(maxlen=50)
        self._last_skip_log = {}

    def _settle_pnl(self, position: Position, price: float | None) -> float | None:
        """One closed trade's result.

        LIVE: the exchange's own ``realizedProfit`` for that position — the only
        figure that is a realised result rather than an estimate.  PAPER: the
        simulated fill's price move, which is exact for a paper account.
        """
        if self.live:
            reader = getattr(self.broker, "realised_pnl_for", None)
            if callable(reader):
                # A short bounded wait, not an 8s block: the exchange settles the
                # close quickly, and any figure still missing here is corrected by
                # _reconcile_realised() on the next cycle.  A long synchronous
                # poll here stalls the whole loop after every exit, which is
                # exactly the delay that costs ticks (and money).
                return reader(
                    position.position_id, symbol=position.symbol, timeout=0.5
                )
            LOGGER.warning(
                "this broker cannot report a settled result — the P&L for %s stays "
                "unknown",
                position.position_id or "(no id)",
            )
            return None
        return self._price_move_pnl(position, price)

    def _price_move_pnl(self, position: Position, price: float | None) -> float | None:
        """PAPER result from the simulated fill, never used for a live trade."""
        mark = price if price is not None else self._last_mark
        if mark is None or not math.isfinite(mark) or mark <= 0:
            return None
        notional = position.quantity * position.entry_price
        if position.side == "LONG":
            return (mark - position.entry_price) / position.entry_price * notional
        return (position.entry_price - mark) / position.entry_price * notional

    def _reconcile_realised(self) -> None:
        """Replace the running tally with the exchange's own settled total.

        A counter kept only in memory drifts: a restart zeroes it, a trade
        closed by the Stop sweep never reaches it, and a day boundary cuts it.
        Reading the exchange's closed-position history makes the dashboard show
        what the account actually banked.  An unreadable history leaves the
        current figure exactly as it is — unknown is never zero.
        """
        if not self.live:
            return
        reader = getattr(self.broker, "closed_realised_pnl", None)
        if not callable(reader):
            return
        try:
            settled = reader(since_ts=self._day_start_epoch())
        except Exception as exc:  # noqa: BLE001 - reporting must never stop trading
            LOGGER.warning("could not reconcile realised P&L with the exchange: %s", exc)
            return
        if settled is None:
            return
        total, count = settled
        if abs(total - self.realised_pnl) > 0.01 or count != self.trades:
            LOGGER.info(
                "realised P&L taken from the exchange: %s over %d trade(s) "
                "(the local tally said %s over %d)",
                _money(total),
                count,
                _money(self.realised_pnl),
                self.trades,
            )
        self.realised_pnl = total
        self.trades = count
        self.state.realised_pnl = total

    def _day_start_epoch(self) -> float:
        """Local midnight of the current trading day, in epoch seconds."""
        start = datetime.fromtimestamp(self.clock()).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return start.timestamp()

    # -------------------------------------------------------------- rounds
    def _money_in_hand(self, price: float) -> float | None:
        """Realised + this open leg's unrealised result, in account money."""
        position = self.broker.open_position()
        if position is None:
            return self.realised_pnl
        unrealised = self._position_pnl(position, price)
        if unrealised is None:
            return None
        return self.realised_pnl + unrealised

    def _round_step(self, price: float, now: float) -> str | None:
        """One step of the periodic start/stop.  ``None`` = keep trading.

        The cycle is: trade a round -> the round's time or profit limit is hit
        -> square off every position -> rest -> start the next round with a
        fresh Base Line.  The profit limit is measured from the money in hand
        at the round's own start, so an earlier round's loss can never make the
        next round's target unreachable, and a banked profit can never be
        counted twice.
        """
        rounds = self.guards.rounds
        if not rounds.enabled:
            return None

        # Scheduled first start: nothing trades until the chosen clock time.
        if rounds.waiting_to_start(now):
            if self.engine.baseline is not None or self.engine.side is not Side.NONE:
                self.engine.reset()
            remaining = int(rounds.start_wait_remaining(now))
            minutes_left = max(0, remaining // 60)
            if self._schedule_logged != minutes_left:
                self._schedule_logged = minutes_left
                LOGGER.info(
                    "auto rounds: waiting for the scheduled start at %s (%d min to go)",
                    rounds.start_at,
                    minutes_left,
                )
            return "round-scheduled-wait"

        if rounds.in_rest(now):
            # the line must not survive the rest: the next round starts clean
            if self.engine.baseline is not None or self.engine.side is not Side.NONE:
                self.engine.reset()
            return "round-rest"

        total = self._money_in_hand(price)
        if rounds.started_at is None:
            self.engine.reset()
            rounds.begin(now, total)
            self._round_start_at = now
            self._round_start_trades = self.trades
            self._round_base_realised = self.realised_pnl
            self._round_peak_total = total
            self._perf_record(
                "round_event",
                kind="round_start",
                index=rounds.index,
                time_limit_s=rounds.seconds,
                profit_limit_inr=rounds.profit,
                rest_s=rounds.pause_seconds,
            )
            LOGGER.info(
                "auto round %d started (time limit %s, profit target %s)",
                rounds.index,
                f"{rounds.seconds:.0f}s" if rounds.time_limit_on else "off",
                f"{rounds.profit:.2f}" if rounds.profit_limit_on else "off",
            )
            return "round-start"

        reason = rounds.limit_reason(now, total)
        if reason is None:
            return None

        LOGGER.warning(
            "auto round %d ended — %s reached; squaring off every position",
            rounds.index,
            reason,
        )
        outcome = self._close_every_position(f"auto round — {reason}")
        # The round may only end on a book that is READABLY flat: an unsettled
        # close must not let the bot walk into a rest with a live leg open and
        # its line forgotten.  Retry on the next tick instead.
        if not self._stop_flow_flat():
            LOGGER.error(
                "auto round %d: square-off did not settle (%s) — retrying on the "
                "next tick; the position stays tracked",
                rounds.index,
                outcome,
            )
            return "round-close-retry"
        self.engine.reset()
        rounds.finish(now, reason)
        started_at = self._round_start_at or now
        duration_s = now - started_at
        trades_count = self.trades - self._round_start_trades
        base = (
            self._round_base_realised
            if self._round_base_realised is not None
            else self.realised_pnl
        )
        round_pnl = self.realised_pnl - base
        peak = self._round_peak_total
        peak_round_pnl = (peak - base) if peak is not None else round_pnl
        self._perf_record(
            "round_event",
            kind="round_end",
            index=rounds.index,
            end_reason=reason,
            duration_s=round(duration_s, 1),
            round_pnl_inr=round(round_pnl, 2),
            peak_round_pnl_inr=round(peak_round_pnl, 2),
            trades_count=trades_count,
        )
        self._round_start_at = None
        self._round_peak_total = None
        LOGGER.info(
            "auto round %d closed (%s); pause %s, then round %d starts fresh",
            rounds.index,
            outcome,
            f"{rounds.pause_seconds:.0f}s" if rounds.pause_seconds > 0 else "none",
            rounds.index + 1,
        )
        return f"round-stop ({reason})"

    # -------------------------------------------------------------- guards
    def _adverse_stop_triggered(self, price: float) -> bool:
        guard = self.guards.adverse
        if not guard.enabled:
            return False
        # The cached book, not a fresh API read: this runs before every
        # engine decision, so a blocking HTTP round-trip here (measured
        # 150-800ms) would push every entry/exit one cycle late.  The
        # cache is refreshed on enter/close/reconcile.
        position = self._cached_position_obj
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
        """Fire when money in hand (realised + unrealised) reaches the rung.

        The rung is armed from the money in hand and the max-gap ceiling is
        re-applied on EVERY poll, before the comparison -- exactly like the
        reference ladder's ``capGap`` in ``refreshPnl``.  A losing cycle that
        left the rung frozen at an old high is therefore pulled back down to
        ``money in hand + max gap`` instead of asking for fresh profit that
        covers the whole loss.
        """
        ladder = self.guards.ladder
        if not ladder.enabled:
            return False
        # Cache, not API: this guard runs before every engine decision, and a
        # synchronous positions() call (150-800ms) here is exactly what delayed
        # every entry/exit to the next cycle.  The cached book is refreshed on
        # enter/close/reconcile.
        position = self._cached_position_obj
        unrealised = None if position is None else self._position_pnl(position, price)
        total = self.realised_pnl + (unrealised or 0.0)
        ladder.ensure_started(total)
        rung_before_clamp = ladder.rung
        ladder.cap_gap(total)
        if ladder.rung != rung_before_clamp:
            self._perf_record(
                "ladder_event",
                kind="max_gap_clamped",
                old_rung=rung_before_clamp,
                new_rung=ladder.rung,
            )
        if position is None or not ladder.reached(total):
            return False
        self._perf_record(
            "ladder_event",
            kind="rung_hit",
            rung=ladder.rung,
            step=ladder.step,
            total=round(total, 2),
        )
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
            self._cache_position(position)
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

    def _rounds_view(self, *, now: float, total: float | None) -> dict[str, Any]:
        """The auto-round state for the dashboard (no side effects)."""
        rounds = self.guards.rounds
        gained = rounds.round_pnl(total)
        waiting = rounds.waiting_to_start(now)
        return {
            "enabled": rounds.enabled,
            "mode": rounds.mode,
            "seconds": rounds.seconds,
            "profit": rounds.profit,
            "pause_seconds": rounds.pause_seconds,
            "start_at": rounds.start_at,
            "scheduled": waiting,
            "start_in_s": round(rounds.start_wait_remaining(now), 1) if waiting else None,
            "index": rounds.index,
            "trading": rounds.started_at is not None,
            "time_left_s": (
                None if rounds.time_left(now) is None else round(rounds.time_left(now) or 0.0, 1)
            ),
            "round_pnl": None if gained is None else round(gained, 2),
            "resting": rounds.in_rest(now),
            "rest_left_s": round(rounds.rest_remaining(now), 1),
            "last_reason": rounds.last_reason,
        }

    def describe(self) -> dict[str, Any]:        return {
            "mode": "LIVE" if self.live else "PAPER",
            "symbol": self.config.symbol,
            "leverage": self.config.leverage,
            "margin_mode": self.config.margin_mode,
            "margin_per_trade": self.config.margin_per_trade_inr,
            "realised_pnl": round(self.realised_pnl, 2),
            "trades": self.trades,
            "ladder_rung": self.guards.ladder.rung,
            "halted": self._halted_reason,
            "stop_square_off": self._stop_square_off_result,
            "engine": self.engine.describe(),
        }

    # ------------------------------------------------------- UI control API
    def update_params(self, updates: object) -> dict[str, Any]:
        """Apply validated strategy inputs to the live line.

        The replacement ``EngineParams`` is built and validated first, then
        swapped in with a single attribute assignment — so the bot thread sees
        either the old set or the new one, never a half-applied mix, and a
        rejected value leaves the engine untouched.
        """
        params = apply_tunables(
            self.engine.params, updates, price=self._mark_price, tick=self._tick_size
        )
        self.engine.params = params
        self.config.engine = params
        self.state.engine_params = params_dict(params)
        self._save(force=True)
        self._feasibility_warned_for = None
        self._warn_if_infeasible()
        self.log(f"strategy inputs updated: {describe_params(params)}")
        return params_dict(params)

    def sync_ladder_rung(self) -> float | None:
        """Re-arm the live rung from today's money in hand (settings applied).

        Called by the service after ladder settings are re-applied while the
        loop runs: the rung is re-derived from the CURRENT book, so the new
        step takes effect immediately instead of lingering as a stale level.
        Uses the cached position/last price — no network call on the UI thread.
        """
        ladder = self.guards.ladder
        if not ladder.enabled:
            return ladder.rung
        position = self._cached_position_obj
        unrealised = (
            None if position is None else self._position_pnl(position, self._mark_price)
        )
        total = self.realised_pnl + (unrealised or 0.0)
        before = ladder.rung
        ladder.resync(total)
        if ladder.rung != before:
            self.state.ladders_rung = ladder.rung
            self._save(force=True)
        return ladder.rung

    def request_stop(self, *, square_off: bool = False) -> None:
        """Ask the loop to finish the current cycle and exit (thread-safe).

        With ``square_off=True`` (the dashboard's Stop button) the loop first
        closes every open position and only then stops.  The default keeps the
        old behaviour — stop and REPORT the position — so an interrupt can
        never surprise-close a live leg.
        """
        self._square_off_on_stop = bool(square_off)
        self._stop_requested = True

    # -------------------------------------------------- stop: square off first
    def _stop_flow_flat(self) -> bool:
        """True only when the book is READABLY flat.  Unknown is not flat.

        The Stop flow must leave the ACCOUNT flat, so the check asks for every
        open position (all pairs), not just the one this bot trades.  A broker
        without the sweep falls back to the single-leg quantity.
        """
        try:
            lister = getattr(self.broker, "scan_positions", None)
            if callable(lister):
                readable, unreadable = lister()
                return not readable and not unreadable
            lister = getattr(self.broker, "open_positions", None)
            if callable(lister):
                return not lister()
            return self.broker.flat_quantity() == 0.0
        except Exception as exc:  # noqa: BLE001 - an unreadable book is unknown
            LOGGER.warning("stop flow: position book unreadable (%s)", exc)
            return False

    def _close_every_position(self, reason: str) -> str:
        """Close EVERY open position, then record each close in the PnL book.

        The sweep itself belongs to the broker (it can see legs on other pairs
        that this bot's engine knows nothing about); the orchestrator's job is
        to keep the strategy book honest afterwards — the tracked leg is flat,
        the engine is reset, and the state stops believing a position is open.
        """
        closer = getattr(self.broker, "close_all", None)
        if not callable(closer):
            last = self._close_position(reason)
            self.engine.reset()
            return last

        position = None
        try:
            position = self.broker.open_position()
        except Exception as exc:  # noqa: BLE001 - best-effort PnL bookkeeping
            LOGGER.warning("stop flow: could not read the tracked position (%s)", exc)

        try:
            sent, still_open = closer(reason)
        except BrokerError as exc:
            LOGGER.error("stop flow: the close-all sweep failed (%s)", exc)
            return f"close-failed: {exc}"

        if sent:
            # book the tracked leg's result exactly once, so realised PnL and the
            # trade count stay correct after a stop
            self.engine.set_flat_suppressed(True)
            if position is not None:
                self._record_result(position, self._last_mark, reason)
                self._emit_trade_closed(position, self._last_mark, reason)
            self._close_attempts = 0
            self._close_not_before = 0.0
            self.state.believed_open_side = None
            self.state.believed_quantity = None
            self._cache_position(None)
            self.engine.reset()

        if still_open == 0:
            return f"closed {sent} position(s)" if sent != 1 else "closed 1 position"
        if still_open < 0:
            return f"closing {sent} position(s) — the book could not be re-read"
        return f"close-unsettled ({still_open} still open)"

    def _square_off_before_stop(self) -> str:
        """Close the position(s) BEFORE the process stops, then report.

        Bounded retries (the same backoff a failed square-off already uses): a
        rejected or unsettled close must not be silently abandoned, and it must
        not spin forever either — after the last attempt the bot says plainly
        that the position is still open.
        """
        LOGGER.warning("stop flow: squaring off EVERY open position before stopping")
        self.engine.set_flat_suppressed(True)
        outcome = "nothing to close"
        for attempt, delay in enumerate(CLOSE_RETRY_BACKOFF_S[:3]):
            if delay:
                self.sleep(delay)
            if self._stop_flow_flat():
                outcome = "flat"
                break
            last = self._close_every_position("stop — square off before shutdown")
            LOGGER.info("stop flow: square-off attempt %d -> %s", attempt + 1, last)
            outcome = last
        self.engine.reset()
        self.engine.set_flat_suppressed(False)
        self.state.believed_open_side = None
        self.state.believed_quantity = None
        self._cache_position(None)
        if self._stop_flow_flat():
            LOGGER.warning("stop flow: every position is closed — stopping now")
            return "squared off"
        LOGGER.error(
            "stop flow: the position could NOT be closed — stopping anyway. "
            "Check the exchange UI; run close-all if a leg is still open."
        )
        return f"square-off failed ({outcome})"

    def request_square_off(self) -> None:
        """Queue a square-off on the bot's own thread (never on the UI's)."""
        self._force_square_off = True

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    def _wait_next_feed_tick(self) -> None:
        """Wait between cycles: a fresh tick (websocket) or the poll interval.

        With the websocket feed, a new price can land several times within one
        poll interval.  Waiting for that event (instead of sleeping the whole
        interval) means a breakout or a base-line touch is acted on the moment
        its tick arrives — never deferred to the next sample.
        """
        waiter = getattr(self.feed, "wait_for_new_tick", None)
        if waiter is None:
            self._sleep_interruptible(self.config.poll_interval_s)
            return
        deadline = time.monotonic() + max(0.05, self.config.poll_interval_s)
        while not self._stop_requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if waiter(min(remaining, 0.1)):
                return

    def _sleep_interruptible(self, seconds: float) -> None:
        """Sleep between cycles, but wake the moment a stop is requested."""
        deadline = time.monotonic() + max(0.0, seconds)
        while not self._stop_requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self.sleep(min(0.1, remaining))

    def _cache_position(self, position: Position | None) -> None:
        """Remember the last known position so the UI needs no broker call."""
        self._cached_position_obj = position
        if position is None:
            self._cached_position = None
            return
        self._cached_position = {
            "symbol": position.symbol,
            "side": position.side,
            "quantity": position.quantity,
            "entry_price": position.entry_price,
            "margin": round(position.margin, 2),
        }

    def _position_view(self) -> dict[str, Any] | None:
        cached = self._cached_position
        if cached is None:
            return None
        view = dict(cached)
        view["notional"] = round(cached["quantity"] * cached["entry_price"], 2)
        view["mark"] = self._mark_price
        view["unrealised_pnl"] = None
        if (
            self._mark_price
            and cached["entry_price"] > 0
            and math.isfinite(cached["entry_price"])
        ):
            notional = cached["quantity"] * cached["entry_price"]
            move = (self._mark_price - cached["entry_price"]) / cached["entry_price"]
            if cached["side"] != "LONG":
                move = -move
            view["unrealised_pnl"] = round(move * notional, 2)
        return view

    # -------------------------------------------------------- chart history
    CHART_RETENTION_S = 7200
    CHART_MAX_TICKS = 20000
    CHART_DEFAULT_MAX_POINTS = 600

    def _record_chart_tick(self, now: float, price: float) -> None:
        """Keep a bounded price history for the dashboard chart.

        Stores the latest price plus the strategy levels visible at that moment
        (upper/lower breakout, baseline), so every timeframe can overlay the
        same lines over history without extra queries.  Retention is bounded by
        age (2h) and maxlen, so memory stays flat; eviction is O(1) via
        ``popleft``.
        """
        if not (price > 0):
            return
        ticks = self._chart_ticks
        cutoff = now - self.CHART_RETENTION_S
        while ticks and ticks[0][0] < cutoff:
            ticks.popleft()
        ticks.append(
            (
                now,
                price,
                self.engine.above,
                self.engine.baseline,
                self.engine.below,
            )
        )
        self._chart_log.write_tick(
            now, price, self.engine.above, self.engine.baseline, self.engine.below
        )

    def chart_series(
        self,
        window_s: int = 7200,
        max_points: int | None = None,
        offset_s: int = 0,
        end_s: float | None = None,
        bucket_s: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Downsampled chart history for the dashboard.

        The visible window ends at ``end_s`` when given (absolute epoch — a
        stable anchor while paging), otherwise ``now - offset_s`` (offset_s=0
        is the live tail).  ``bucket_s`` > 0 aggregates raw ticks into
        server-side OHLC bars (open/high/low/close) instead of stride-slicing,
        so historical highs/lows survive downsampling.  First and last points
        are always included; cheap enough for every /api/state poll.
        """
        limit = self.CHART_DEFAULT_MAX_POINTS if max_points is None else max_points
        if limit <= 0:
            return []
        now = self.clock()
        if end_s is None:
            end = now - max(0, int(offset_s))
        else:
            end = float(end_s)
        start = end - max(0, int(window_s))
        if end_s is None and offset_s <= 0:
            # live tail: the fast in-memory ring
            snapshot = list(self._chart_ticks)
            ticks = [t for t in snapshot if t[0] >= start]
        else:
            ticks = self._chart_log.read_range(start, end)
            if not ticks:
                # fall back to the in-memory ring while the range is still held
                snapshot = list(self._chart_ticks)
                ticks = [t for t in snapshot if start <= t[0] <= end]
        if not ticks:
            return []
        if bucket_s > 0:
            return self._ohlc_buckets(ticks, bucket_s, limit)
        return self._sample_with_gaps(ticks, limit)

    @staticmethod
    def _sample_with_gaps(ticks, limit):
        """Stride-sample within segments, splitting the series at large gaps.

        A break (price=None) separates consecutive ticks farther apart than 5x
        the median interval (min 2s).  Break markers are ALWAYS preserved —
        they are the reason this sampler exists — so the total-point clamp
        below never strides across a marker.  Each segment receives a
        proportional share of the budget left after the markers.  Only when
        the markers alone exhaust the budget (more breaks than points) does it
        degrade to a plain stride sample, which is the documented fallback.
        """
        if not ticks:
            return []
        diffs = [
            b[0] - a[0]
            for a, b in zip(ticks, ticks[1:])
            if b[0] > a[0]
        ]
        threshold = 2.0
        if diffs:
            diffs.sort()
            median = diffs[len(diffs) // 2]
            threshold = max(2.0, 5.0 * median)
        segments: list[list] = []
        current: list = []
        prev = None
        for tick in ticks:
            if prev is not None and tick[0] - prev[0] > threshold:
                segments.append(current)
                current = []
            current.append(tick)
            prev = tick
        if current:
            segments.append(current)

        k = len(segments) - 1  # number of break markers
        if k >= limit:
            # markers alone exhaust the budget — degrade to a plain stride
            n = len(ticks)
            step = (n + limit - 1) // limit if n > limit else 1
            picked = ticks[::step]
            last = ticks[-1]
            if picked[-1][0] != last[0]:
                if len(picked) >= limit:
                    picked[-1] = last
                else:
                    picked.append(last)
            return [
                {
                    "t": round(t, 3),
                    "price": price,
                    "above": above,
                    "baseline": baseline,
                    "below": below,
                }
                for t, price, above, baseline, below in picked
            ]

        budget = limit - k
        total = sum(len(s) for s in segments) or 1
        budgets = [max(1, (budget * len(s)) // total) for s in segments]
        while sum(budgets) > budget:
            m = max(range(len(budgets)), key=lambda i: budgets[i])
            if budgets[m] <= 1:
                break
            budgets[m] -= 1
        if sum(budgets) > budget:
            # still over after trimming (every segment at its floor) — degrade
            n = len(ticks)
            step = (n + limit - 1) // limit if n > limit else 1
            picked = ticks[::step]
            last = ticks[-1]
            if picked[-1][0] != last[0]:
                if len(picked) >= limit:
                    picked[-1] = last
                else:
                    picked.append(last)
            return [
                {
                    "t": round(t, 3),
                    "price": price,
                    "above": above,
                    "baseline": baseline,
                    "below": below,
                }
                for t, price, above, baseline, below in picked
            ]

        out: list[tuple] = []
        for idx, seg in enumerate(segments):
            if idx:
                mid = (segments[idx - 1][-1][0] + seg[0][0]) / 2.0
                out.append((mid, None, None, None, None))  # break marker
            b = budgets[idx]
            n = len(seg)
            step = (n + b - 1) // b if n > b else 1
            picked = seg[::step]
            last = seg[-1]
            if picked[-1][0] != last[0]:
                if len(picked) >= b:
                    picked[-1] = last
                else:
                    picked.append(last)
            out.extend(picked)
        return [
            {
                "t": round(t, 3),
                "price": price,
                "above": above,
                "baseline": baseline,
                "below": below,
            }
            for t, price, above, baseline, below in out
        ]

    @staticmethod
    def _ohlc_buckets(ticks, bucket_s, limit):
        """Aggregate raw ticks into OHLC bars (t = bucket start, seconds)."""
        buckets: dict[int, dict[str, float | None]] = {}
        order: list[int] = []
        for t, price, above, baseline, below in ticks:
            b = int(t // bucket_s) * int(bucket_s)
            bar = buckets.get(b)
            if bar is None:
                buckets[b] = bar = {
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "above": above,
                    "baseline": baseline,
                    "below": below,
                }
                order.append(b)
            else:
                if price > bar["high"]:
                    bar["high"] = price
                if price < bar["low"]:
                    bar["low"] = price
                bar["close"] = price
                if above is not None:
                    bar["above"] = above
                if baseline is not None:
                    bar["baseline"] = baseline
                if below is not None:
                    bar["below"] = below
        out = [{**buckets[b], "t": float(b)} for b in order]
        if len(out) > limit:
            step = (len(out) + limit - 1) // limit
            out = out[::step]
            if out[-1]["t"] != order[-1]:
                if len(out) >= limit:
                    out[-1] = {**buckets[order[-1]], "t": float(order[-1])}
                else:
                    out.append({**buckets[order[-1]], "t": float(order[-1])})
        return out

    def chart_earliest(self) -> float | None:
        """Oldest tick available to the chart (memory ring or persisted log)."""
        if self._chart_ticks:
            return self._chart_ticks[0][0]
        return self._chart_log.earliest_t()

    def snapshot(self) -> dict[str, Any]:
        """A complete, side-effect-free view for the dashboard.

        It reads only cached values: no network call is made from the UI thread,
        so polling the page can never race the trading loop.
        """
        position = self._position_view()
        unrealised = None if position is None else position.get("unrealised_pnl")
        total = self.realised_pnl + (unrealised or 0.0)
        return {
            "mode": "LIVE" if self.live else "PAPER",
            "running": not self._stop_requested,
            "symbol": self.config.symbol,
            "margin_asset": self.config.margin_asset,
            "leverage": self.config.leverage,
            "margin_mode": self.config.margin_mode,
            "margin_per_trade": self.config.margin_per_trade_inr,
            "poll_interval_s": self.config.poll_interval_s,
            "price": self._mark_price,
            "price_at": self.last_price_at,
            "engine": self.engine.describe(),
            "position": position,
            "realised_pnl": round(self.realised_pnl, 2),
            "unrealised_pnl": unrealised,
            "total_pnl": round(total, 2),
            "trades": self.trades,
            "orders_placed": self.orders_placed,
            "cycles": self._cycles,
            "ladder": {
                "enabled": self.guards.ladder.enabled,
                "rung": self.guards.ladder.rung,
                "step": self.guards.ladder.step,
                "pending_restart": self._pending_restart,
            },
            "rounds": self._rounds_view(now=self.clock(), total=total),
            "guards": {
                "price_frozen": self.guards.feed.fired,
                "outage": self.guards.outage.in_outage,
                "adverse_stop": self.guards.adverse.enabled,
                "entry_blocked_reason": self.guards.blocked_entry_reason(
                    self._clock_text(self.clock())
                ),
            },
            "params": params_dict(self.engine.params),
            "sideways": self.engine.sideways_status(self.clock()),
            "tick_size": self._tick_size,
            "price_precision": self._price_precision,
            "feasibility": self.feasibility(),
            "halted": self._halted_reason,
            "stop_square_off": self._stop_square_off_result,
            "last_action": self.last_action,
            "last_error": self.last_error,
            "started_at": self._started_at,
            "uptime_s": round(self.clock() - self._started_at, 1),
        }
