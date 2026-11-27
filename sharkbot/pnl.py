"""Exchange-Reconciled P&L (broker-grade three-layer ledger).

Mimics the position-book + contract-note P&L Indian brokers publish, built
ONLY from exchange-confirmed data (no local price guesses for realised P&L):

  Layer A - Fills: immutable ledger from the exchange's order history
           (FILLED orders with executedQty > 0), deduplicated by order id.
           Never derived from our own order requests.
  Layer B - Positions & P&L: realised via weighted-average (broker position
           book style, default) AND FIFO (tax view); unrealised mark = LTP
           intraday, or the exchange's official closing/settlement price when
           one is supplied (otherwise flagged "estimated").  Cash-settled
           expiry books EXPIRY_SETTLEMENT entries; long ITM options held to
           expiry incur exercise STT on intrinsic value.
  Layer C - Charges: versioned config with effective dates and source URLs
           (brokerage flat per executed order - editable; STT; NSE exchange
           transaction charge per latest circular; SEBI turnover fee; stamp
           duty; GST 18% on brokerage+exchange txn+SEBI).  Paise rounding.

Outputs: per-trade P&L, per-day summary, per-expiry summary and a
contract-note-style daily statement.

Reconciliation: our computed figures are compared against the exchange's own
realised numbers (``realizedProfit`` per closed position) and, when a
start-of-day wallet snapshot exists, the funds/margin ledger balance delta as
ground truth.  Tolerance: > Rs 1 per trade, > Rs 10 per day.  A daily job
writes a report and raises an alert on any mismatch.

Backward compatible: this module is opt-in via the ``recon`` command; it never
touches the trading loop and never places orders.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable

from .fillstore import DEFAULT_PATH as FILL_STORE_DEFAULT_PATH
from .fillstore import load_fills, upsert_fills

LOGGER = logging.getLogger("sharkbot.pnl")

# --------------------------------------------------------------------------- #
# Charges (Layer C) - versioned config, effective dates, source URLs.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ChargeRate:
    """One charge rate effective from a given date."""

    effective_from: str  # YYYY-MM-DD
    rate: float  # decimal fraction, e.g. 0.0005 = 0.05%
    source: str = ""
    note: str = ""


def _pick_rate(rates: Iterable[ChargeRate], as_of: str) -> float:
    """The newest rate whose effective date is <= *as_of*."""
    best_epoch = -1.0
    best = 0.0
    for rr in rates:
        try:
            epoch = datetime.strptime(rr.effective_from, "%Y-%m-%d").timestamp()
        except ValueError:
            continue
        if epoch <= _asof_epoch(as_of) and epoch > best_epoch:
            best_epoch = epoch
            best = rr.rate
    return best


def _asof_epoch(as_of: str) -> float:
    try:
        return datetime.strptime(as_of, "%Y-%m-%d").timestamp()
    except ValueError:
        return 0.0


NSE_TXN_OPTIONS = ChargeRate(
    "2026-10-12", 0.0003553,
    source="https://stolo.in/glossary/nse-exchange-transaction-charges/ (UNVERIFIED — not an official NSE circular; official archive: https://archives.nseindia.com/content/circulars/FA73061.pdf)",
    note="0.03553% of premium, both sides (index options). RATE UNVERIFIED against official NSE circular.",
)
NSE_TXN_FUTURES = ChargeRate(
    "2026-10-12", 0.0000183,
    source="https://stolo.in/glossary/nse-exchange-transaction-charges/ (UNVERIFIED — not an official NSE circular; official archive: https://archives.nseindia.com/content/circulars/FA73061.pdf)",
    note="0.00183% of contract value, both sides (futures). RATE UNVERIFIED against official NSE circular.",
)
STT_FUTURES_SELL = ChargeRate(
    "2026-04-01", 0.0005,
    source="https://nsearchives.nseindia.com/content/circulars/FATAX73524.pdf",
    note="Futures sell STT 0.05% effective 1 Apr 2026 (NSE circular 31 Mar 2026).",
)
STT_OPTIONS_SELL = ChargeRate(
    "2026-01-01", 0.0015,
    source="https://support.zerodha.com/category/account-opening/resident-individual/ri-charges/articles/how-is-the-securities-transaction-tax-stt-calculated",
    note="Options sell STT 0.15% of premium.",
)
STT_EXERCISE = ChargeRate(
    "2026-01-01", 0.0015,
    source="https://support.zerodha.com/category/account-opening/resident-individual/ri-charges/articles/how-is-the-securities-transaction-tax-stt-calculated",
    note="Exercised (delivery/ITM held to expiry) STT 0.15% of intrinsic value.",
)
SEBI_TURNOVER = ChargeRate(
    "2018-01-01", 0.000001,
    source="https://www.sebi.gov.in",
    note="Rs 10 per crore of turnover = 0.0001% (both sides).",
)
STAMP_OPTIONS_BUY = ChargeRate(
    "2019-01-01", 0.00003,
    source="https://support.zerodha.com/category/account-opening/resident-individual/ri-charges",
    note="Stamp duty buy-side options 0.003% of premium.",
)
GST_RATE = 0.18
BROKERAGE_FLAT_PER_ORDER = 0.0  # editable: set to your broker's flat per executed order


ALL_RATES: dict[str, list[ChargeRate]] = {
    "txn_options": [NSE_TXN_OPTIONS],
    "txn_futures": [NSE_TXN_FUTURES],
    "stt_options_sell": [STT_OPTIONS_SELL],
    "stt_futures_sell": [STT_FUTURES_SELL],
    "stt_exercise": [STT_EXERCISE],
    "sebi": [SEBI_TURNOVER],
    "stamp_options_buy": [STAMP_OPTIONS_BUY],
}


def _round_paise(value: float) -> float:
    """Round to 2 decimals (paise), half-up — contract-note convention."""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# --------------------------------------------------------------------------- #
# Layer A - fills (exchange-confirmed only)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Fill:
    order_id: str
    client_order_id: str
    symbol: str
    side: str  # BUY / SELL
    qty: float
    price: float  # avg fill price
    ts: str  # ISO UTC
    position_id: str
    device_type: str
    order_type: str
    status: str
    leverage: int = 1
    reduce_only: bool = False


def fills_from_order_history(rows: Iterable[dict[str, Any]]) -> list[Fill]:
    """Layer A: the immutable trade ledger, from exchange-confirmed history.

    Only FILLED orders with executedQty > 0 are fills.  Deduplicated by order
    id (a record can appear once).  Sorted chronologically (oldest first).
    """
    seen: set[str] = set()
    fills: list[Fill] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "")
        if status.upper() != "FILLED":
            continue
        qty = _as_float(row.get("executedQty"))
        if qty is None or qty <= 0:
            continue
        order_id = str(row.get("id") or row.get("clientOrderId") or "")
        if not order_id or order_id in seen:
            continue
        seen.add(order_id)
        fills.append(
            Fill(
                order_id=order_id,
                client_order_id=str(row.get("clientOrderId") or ""),
                symbol=str(row.get("symbol") or "").upper(),
                side=str(row.get("side") or "").upper(),
                qty=qty,
                price=_as_float(row.get("avgPrice")) or 0.0,
                ts=str(row.get("updatedAt") or row.get("createdAt") or ""),
                position_id=str(row.get("positionId") or ""),
                device_type=str(row.get("deviceType") or ""),
                order_type=str(row.get("type") or "").upper(),
                status=status,
                leverage=int(row.get("leverage") or 1),
                reduce_only=bool(row.get("reduceOnly")),
            )
        )
    fills.sort(key=lambda f: (f.ts, f.order_id))
    return fills


def _as_float(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return v


# --------------------------------------------------------------------------- #
# Layer B - positions & P&L
# --------------------------------------------------------------------------- #


@dataclass
class OpenPosition:
    symbol: str
    side: str  # LONG / SHORT / OPT_LONG / OPT_SHORT
    qty: float  # in units (already multiplied by lot size when options)
    avg_price: float
    premium_total: float = 0.0  # for options: total premium paid/received
    kind: str = "futures"  # futures | options


@dataclass
class Trade:
    symbol: str
    side: str  # LONG / SHORT (net direction of the closed leg)
    qty: float
    entry: float
    exit: float
    gross: float
    method: str  # weighted-average | fifo | expiry-settlement
    open_fill: str = ""
    close_fill: str = ""
    open_ts: str = ""
    close_ts: str = ""
    position_id: str = ""
    tag: str = ""  # e.g. EXPIRY_SETTLEMENT
    kind: str = "futures"
    charges: dict[str, float] = field(default_factory=dict)
    net: float = 0.0


_OPTION_RE = re.compile(r"^(?P<root>[A-Z]+)(?P<expiry>\d{2}[A-Z]{3}\d{2})?(?P<strike>\d{4,7})(?P<cp>CE|PE)$", re.IGNORECASE)
STOCK_OPTION_RE = re.compile(r"^(?P<root>[A-Z]+)(?P<strike>\d{4,7})(?P<cp>CE|PE)$", re.IGNORECASE)


def parse_option_symbol(symbol: str) -> dict[str, Any] | None:
    """Best-effort option-symbol parsing (NIFTY / stock options).

    Accepts NIFTY24DEC25000CE style and simple STK25000CE style.  Returns None
    when the symbol does not look like an option (futures/perp).
    """
    s = symbol.strip().upper()
    m = _OPTION_RE.match(s) or STOCK_OPTION_RE.match(s)
    if not m:
        return None
    try:
        strike = int(m.group("strike"))
    except (TypeError, ValueError):
        return None
    return {
        "root": m.group("root"),
        "expiry": m.group("expiry"),
        "strike": strike,
        "cp": m.group("cp").upper(),
    }


def option_lot_size(symbol: str, default: float = 65.0) -> float:
    """NIFTY options trade in lots (default 65).  Overridable by config."""
    if parse_option_symbol(symbol):
        return default
    return 1.0


class PositionEngine:
    """Layer B: realised P&L under weighted-average and FIFO, plus unrealised.

    One engine instance covers one symbol's fills.  Realised figures are
    computed from fills only — never from a price estimate.
    """

    def __init__(self, symbol: str, lot_size: float = 1.0) -> None:
        self.symbol = symbol.upper()
        self.lot_size = float(lot_size or 1.0)
        parsed = parse_option_symbol(self.symbol)
        self.kind = "options" if parsed else "futures"
        self._option = parsed

    # -- helpers ------------------------------------------------------------
    def _units(self, qty: float) -> float:
        return qty * self.lot_size

    def _is_short_option(self, side: str) -> bool:
        return self.kind == "options" and side == "SELL"

    # -- weighted average ----------------------------------------------------
    def realised_weighted_average(self, fills: Iterable[Fill]) -> tuple[list[Trade], OpenPosition | None]:
        """Realised P&L, weighted-average method (broker position-book style).

        For futures/perp: net position (LONG/SHORT) with a weighted average
        entry price; closing a portion realises (exit - avg) * qty.  For
        options: same on premium, with qty in lots and a premium total.
        """
        qty = 0.0  # signed: + long/bought, - short/sold
        avg = 0.0
        premium_total = 0.0
        trades: list[Trade] = []
        open_side = "LONG" if qty > 0 else "SHORT" if qty < 0 else None
        for f in fills:
            fill_qty = self._units(f.qty) if self.kind == "options" else f.qty
            signed = fill_qty if f.side == "BUY" else -fill_qty
            if qty == 0.0:
                avg = f.price
                qty = signed
                premium_total = f.price * fill_qty if self.kind == "options" else 0.0
                open_side = "LONG" if signed > 0 else "SHORT"
                continue
            if (qty > 0 and signed > 0) or (qty < 0 and signed < 0):
                # adding to the same side: update weighted average
                new_qty = abs(qty) + abs(signed)
                avg = (abs(qty) * avg + abs(signed) * f.price) / new_qty
                qty += signed
                if self.kind == "options":
                    premium_total += f.price * fill_qty
                continue
            # reducing / flipping
            prev_qty = qty
            reduce = min(abs(prev_qty), abs(signed))
            entry = avg
            exit_ = f.price
            close_side = "LONG" if prev_qty > 0 else "SHORT"
            if close_side == "LONG":
                gross = (exit_ - entry) * reduce
            else:
                gross = (entry - exit_) * reduce
            trade = Trade(
                symbol=self.symbol,
                side=close_side,
                qty=reduce,
                entry=entry,
                exit=exit_,
                gross=round(gross, 4),
                method="weighted-average",
                open_fill="",
                close_fill=f.order_id,
                open_ts="",
                close_ts=f.ts,
                position_id=f.position_id,
                kind=self.kind,
            )
            trades.append(trade)
            # net signed position always moves by the full fill amount
            qty += signed
            if abs(qty) < 1e-9:
                qty = 0.0
                avg = 0.0
                premium_total = 0.0
                open_side = None
            elif prev_qty * qty < 0.0:
                # flipped to the other side; the remainder is the new open
                avg = f.price
                open_side = "LONG" if qty > 0 else "SHORT"
                if self.kind == "options":
                    premium_total = f.price * abs(qty)
            else:
                # partial reduction, same side stays open
                open_side = "LONG" if qty > 0 else "SHORT"
                if self.kind == "options":
                    premium_total = avg * abs(qty)
        if abs(qty) < 1e-9:
            return trades, None
        side = "LONG" if qty > 0 else "SHORT"
        pos = OpenPosition(
            symbol=self.symbol,
            side=side,
            qty=abs(qty),
            avg_price=avg,
            premium_total=premium_total if self.kind == "options" else 0.0,
            kind=self.kind,
        )
        return trades, pos

    # -- FIFO ----------------------------------------------------------------
    def realised_fifo(self, fills: Iterable[Fill]) -> tuple[list[Trade], OpenPosition | None]:
        """Realised P&L, FIFO method (tax view).  See ``realised_fifo_full``."""
        return self.realised_fifo_full(fills)

    # -- full FIFO with both sides ------------------------------------------
    def realised_fifo_full(self, fills: Iterable[Fill]) -> tuple[list[Trade], OpenPosition | None]:
        """Correct FIFO with independent long and short queues."""
        longs: list[dict[str, Any]] = []
        shorts: list[dict[str, Any]] = []
        trades: list[Trade] = []
        for f in fills:
            fill_qty = self._units(f.qty) if self.kind == "options" else f.qty
            if f.side == "BUY":
                remaining = fill_qty
                while remaining > 1e-9 and shorts:
                    lot = shorts[0]
                    take = min(lot["qty"], remaining)
                    gross = (lot["price"] - f.price) * take
                    trades.append(
                        Trade(
                            symbol=self.symbol,
                            side="SHORT",
                            qty=take,
                            entry=lot["price"],
                            exit=f.price,
                            gross=round(gross, 4),
                            method="fifo",
                            open_fill=lot["fill"],
                            close_fill=f.order_id,
                            open_ts=lot["ts"],
                            close_ts=f.ts,
                            position_id=f.position_id,
                            kind=self.kind,
                        )
                    )
                    lot["qty"] -= take
                    remaining -= take
                    if lot["qty"] <= 1e-9:
                        shorts.pop(0)
                if remaining > 1e-9:
                    longs.append({"qty": remaining, "price": f.price, "fill": f.order_id, "ts": f.ts})
            else:  # SELL
                remaining = fill_qty
                while remaining > 1e-9 and longs:
                    lot = longs[0]
                    take = min(lot["qty"], remaining)
                    gross = (f.price - lot["price"]) * take
                    trades.append(
                        Trade(
                            symbol=self.symbol,
                            side="LONG",
                            qty=take,
                            entry=lot["price"],
                            exit=f.price,
                            gross=round(gross, 4),
                            method="fifo",
                            open_fill=lot["fill"],
                            close_fill=f.order_id,
                            open_ts=lot["ts"],
                            close_ts=f.ts,
                            position_id=f.position_id,
                            kind=self.kind,
                        )
                    )
                    lot["qty"] -= take
                    remaining -= take
                    if lot["qty"] <= 1e-9:
                        longs.pop(0)
                if remaining > 1e-9:
                    shorts.append({"qty": remaining, "price": f.price, "fill": f.order_id, "ts": f.ts})
        open_lots = longs + shorts
        if not open_lots:
            return trades, None
        side = "LONG" if (longs and not shorts) else "SHORT" if (shorts and not longs) else "BOTH"
        total_qty = sum(l["qty"] for l in open_lots)
        pos = OpenPosition(
            symbol=self.symbol,
            side=side,
            qty=total_qty,
            avg_price=sum(l["price"] * l["qty"] for l in open_lots) / total_qty,
            premium_total=0.0,
            kind=self.kind,
        )
        return trades, pos


# --------------------------------------------------------------------------- #
# Charges (Layer C) — applied per closed trade, paise-rounded
# --------------------------------------------------------------------------- #


def apply_charges(
    trade: Trade,
    *,
    as_of: str = "",
    config: dict[str, Any] | None = None,
) -> dict[str, float]:
    """Charge breakdown for one closed trade — each line item paise-rounded.

    Fractions are of traded value for futures and of premium for options,
    matching NSE contract-note practice:
      - brokerage: flat per executed order (editable, default 0)
      - STT sell: options 0.15% of premium; futures 0.05% of contract value
        (futures sell rate effective 1 Apr 2026 per NSE circular FATAX73524)
      - exchange transaction charge: options 0.03553% of premium, futures
        0.00183% of contract value — both sides (latest NSE rates)
      - SEBI turnover fee: 0.0001% of combined turnover (both sides)
      - stamp duty: options buy side 0.003% of premium
      - GST: 18% on (brokerage + exchange txn + SEBI)
    """
    cfg = config or {}
    as_of = as_of or date.today().isoformat()
    # trade.qty is ALREADY in units (the engine multiplies lots); turnover is
    # qty × price for futures and qty × premium for options.
    turnover_buy = trade.entry * trade.qty
    turnover_sell = trade.exit * trade.qty
    if trade.kind == "options":
        txn_rate = _pick_rate(ALL_RATES["txn_options"], as_of)
        stt_rate = _pick_rate(ALL_RATES["stt_options_sell"], as_of)
        sebi_base = turnover_buy + turnover_sell
        stamp = turnover_buy * _pick_rate(ALL_RATES["stamp_options_buy"], as_of)
    else:
        txn_rate = _pick_rate(ALL_RATES["txn_futures"], as_of)
        stt_rate = _pick_rate(ALL_RATES["stt_futures_sell"], as_of)
        sebi_base = turnover_buy + turnover_sell
        stamp = 0.0
    brokerage = cfg.get("brokerage_flat_per_order", BROKERAGE_FLAT_PER_ORDER) * 2.0
    # no sell-side STT on a cash-settlement entry itself (exercise STT is
    # applied separately for long ITM); STT applies to the actual sell fills
    stt = 0.0 if trade.tag == "EXPIRY_SETTLEMENT" else turnover_sell * stt_rate
    txn = (turnover_buy + turnover_sell) * txn_rate
    sebi = sebi_base * _pick_rate(ALL_RATES["sebi"], as_of)
    gst = (brokerage + txn + sebi) * GST_RATE
    charges = {
        "brokerage": _round_paise(brokerage),
        "stt": _round_paise(stt),
        "exchange_txn": _round_paise(txn),
        "sebi": _round_paise(sebi),
        "stamp": _round_paise(stamp),
        "gst": _round_paise(gst),
    }
    return charges


def net_of_charges(trade: Trade, charges: dict[str, float]) -> float:
    return round(trade.gross - sum(charges.values()), 4)


# --------------------------------------------------------------------------- #
# Expiry cash settlement (Layer B) — tagged EXPIRY_SETTLEMENT
# --------------------------------------------------------------------------- #


def settle_expiry(
    engine: PositionEngine,
    open_pos: OpenPosition | None,
    *,
    settlement_price: float,
    as_of: str = "",
    config: dict[str, Any] | None = None,
) -> list[Trade]:
    """Cash-settle remaining positions on expiry.

    Nifty options are cash-settled: an ITM long settles at intrinsic value,
    an OTM option expires worthless.  Exercise STT (0.15% of intrinsic) is
    charged on long ITM options held to expiry.  Every entry is tagged
    ``EXPIRY_SETTLEMENT`` so it is visible as a separate ledger entry.
    """
    if engine.kind != "options" or open_pos is None:
        return []
    parsed = engine._option
    if not parsed:
        return []
    as_of = as_of or date.today().isoformat()
    strike = parsed["strike"]
    cp = parsed["cp"]
    qty = open_pos.qty
    if cp == "CE":
        intrinsic = max(settlement_price - strike, 0.0)
    else:
        intrinsic = max(strike - settlement_price, 0.0)
    is_long = open_pos.side == "LONG"
    if is_long:
        realised = (intrinsic - open_pos.avg_price) * qty
    else:
        # short option: premium collected; OTM → keep it, ITM → pay intrinsic
        realised = (open_pos.avg_price - intrinsic) * qty
    trade = Trade(
        symbol=engine.symbol,
        side=open_pos.side,
        qty=qty,
        entry=open_pos.avg_price,
        exit=intrinsic,
        gross=round(realised, 4),
        method="expiry-settlement",
        close_ts=as_of,
        tag="EXPIRY_SETTLEMENT",
        kind="options",
    )
    charges = apply_charges(trade, as_of=as_of, config=config)
    if is_long and intrinsic > 0:
        # exercise STT on intrinsic value
        charges["stt"] = _round_paise(intrinsic * qty * _pick_rate(ALL_RATES["stt_exercise"], as_of))
    trade.charges = charges
    trade.net = net_of_charges(trade, charges)
    return [trade]


# --------------------------------------------------------------------------- #
# Outputs — per-trade, per-day, per-expiry, contract-note-style statement
# --------------------------------------------------------------------------- #


@dataclass
class DaySummary:
    day: str
    gross: float = 0.0
    charges: float = 0.0
    net: float = 0.0
    trades: int = 0
    unrealised: float = 0.0


@dataclass
class ExpirySummary:
    expiry: str
    symbol: str
    gross: float = 0.0
    net: float = 0.0
    trades: int = 0


def day_of(ts: str) -> str:
    """UTC date of an ISO timestamp (IST-aware callers may convert first)."""
    if not ts:
        return date.today().isoformat()
    return ts[:10]


def build_summaries(trades: Iterable[Trade]) -> tuple[dict[str, DaySummary], dict[str, ExpirySummary]]:
    days: dict[str, DaySummary] = {}
    expiries: dict[str, ExpirySummary] = {}
    for t in trades:
        d = day_of(t.close_ts or t.open_ts)
        ds = days.setdefault(d, DaySummary(day=d))
        ds.gross += t.gross
        ds.charges += sum(t.charges.values()) if t.charges else 0.0
        ds.net += t.net
        ds.trades += 1
        if t.tag == "EXPIRY_SETTLEMENT":
            key = (t.symbol, d)
            es = expiries.setdefault(key[0], ExpirySummary(expiry=d, symbol=t.symbol))
            es.gross += t.gross
            es.net += t.net
            es.trades += 1
    return days, expiries


def contract_note(day: str, trades: Iterable[Trade], day_summary: DaySummary | None = None) -> str:
    """A contract-note-style daily statement (text)."""
    lines: list[str] = []
    lines.append(f"CONTRACT NOTE — {day} (UTC)")
    lines.append("=" * 78)
    lines.append(f"{'Symbol':<12}{'Side':<8}{'Qty':>10}{'Entry':>10}{'Exit':>10}{'Gross':>12}{'Net':>12}")
    for t in sorted(trades, key=lambda x: x.close_ts):
        if day_of(t.close_ts or t.open_ts) != day:
            continue
        lines.append(
            f"{t.symbol:<12}{t.side:<8}{t.qty:>10.2f}{t.entry:>10.2f}"
            f"{t.exit:>10.2f}{t.gross:>12.2f}{t.net:>12.2f}"
        )
    if day_summary:
        lines.append("-" * 78)
        lines.append(f"Gross P&L: {day_summary.gross:>10.2f}   Charges: {day_summary.charges:>10.2f}   Net: {day_summary.net:>10.2f}")
    lines.append("=" * 78)
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# Phase 3 — reconciliation (what makes the P&L "real")
# --------------------------------------------------------------------------- #

TOL_TRADE_INR = 1.0
TOL_DAY_INR = 10.0


def _position_id_of(trade: Trade) -> str:
    return trade.position_id or (trade.close_fill or trade.open_fill)


def reconcile_vs_closed_positions(
    trades: Iterable[Trade],
    closed_positions: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compare our computed realised P&L per position against the exchange's own
    ``realizedProfit`` for the same CLOSED position (authoritative).

    Returns one row per position where our figure differs from the exchange's
    by more than TOL_TRADE_INR, with a likely cause.
    """
    exchange_by_pos: dict[str, float] = {}
    for rec in closed_positions:
        if not isinstance(rec, dict):
            continue
        pid = str(rec.get("positionId") or rec.get("id") or "")
        if not pid:
            continue
        realised = _as_float(rec.get("realizedProfit") or rec.get("realisedProfit"))
        if realised is None:
            continue
        exchange_by_pos[pid] = exchange_by_pos.get(pid, 0.0) + realised
    ours_by_pos: dict[str, float] = {}
    for t in trades:
        if t.tag == "EXPIRY_SETTLEMENT":
            continue  # the exchange has no position record for a settlement entry
        pid = _position_id_of(t)
        if not pid:
            continue
        ours_by_pos[pid] = ours_by_pos.get(pid, 0.0) + t.gross
    mismatches: list[dict[str, Any]] = []
    for pid, theirs in exchange_by_pos.items():
        ours = ours_by_pos.get(pid, 0.0)
        diff = ours - theirs
        if abs(diff) <= TOL_TRADE_INR:
            continue
        mismatches.append(
            {
                "scope": "trade",
                "position_id": pid,
                "ours": round(ours, 2),
                "exchange": round(theirs, 2),
                "diff": round(diff, 2),
                "likely_cause": _classify_trade_diff(diff, ours, theirs),
            }
        )
    # our computed trades that have no exchange counterpart at all
    for pid, ours in ours_by_pos.items():
        if pid not in exchange_by_pos:
            mismatches.append(
                {
                    "scope": "trade",
                    "position_id": pid,
                    "ours": round(ours, 2),
                    "exchange": None,
                    "diff": round(ours, 2),
                    "likely_cause": "no exchange CLOSED record — missing fill or not yet settled",
                }
            )
    return mismatches


def _classify_trade_diff(diff: float, ours: float, theirs: float) -> str:
    if ours == 0.0:
        return "our ledger has no realised trade for this position"
    ratio = abs(diff / ours)
    if ratio < 0.02:
        return "rounding / paise difference"
    if abs(theirs) > 0 and abs(diff) > abs(theirs) * 0.5:
        return "likely avg-price method mismatch (weighted-average vs exchange's method)"
    return "missing fill or partial-fill accounting difference"


def reconcile_day_vs_wallet_delta(
    day: str,
    computed_net: float,
    computed_unrealised_change: float,
    start_wallet: float | None,
    end_wallet: float,
    *,
    deposits: float = 0.0,
    withdrawals: float = 0.0,
) -> dict[str, Any] | None:
    """Ground truth when the exchange exposes no P&L report: the funds/margin
    ledger balance delta, adjusted for deposits/withdrawals, must equal our net
    P&L + unrealised change.  Needs a start-of-day wallet baseline.
    """
    if start_wallet is None:
        return {
            "scope": "day",
            "day": day,
            "status": "no-start-baseline",
            "message": "no start-of-day wallet snapshot saved — cannot reconcile balance delta",
        }
    ledger_delta = (end_wallet - start_wallet) - (deposits - withdrawals)
    ours_total = computed_net + computed_unrealised_change
    diff = ours_total - ledger_delta
    if abs(diff) <= TOL_DAY_INR:
        return {
            "scope": "day",
            "day": day,
            "status": "ok",
            "ours_total": round(ours_total, 2),
            "ledger_delta": round(ledger_delta, 2),
            "diff": round(diff, 2),
        }
    return {
        "scope": "day",
        "day": day,
        "status": "mismatch",
        "ours_total": round(ours_total, 2),
        "ledger_delta": round(ledger_delta, 2),
        "diff": round(diff, 2),
        "likely_cause": (
            "unknown deposit/withdrawal not accounted, charge rate drift, "
            "or an unsettled position difference"
        ),
    }


def _wallet_balance(wallet: dict[str, Any] | None) -> float | None:
    if not wallet:
        return None
    value = _as_float(wallet.get("walletBalance") or wallet.get("inrBalance"))
    return value


class DailyReconJob:
    """Daily automated reconciliation job.

    Fetches exchange-confirmed order history + closed positions + a wallet
    snapshot (read-only), runs the three-layer ledger, and writes a report
    (JSON + contract-note-style text).  Raises a WARNING log for every
    mismatch past tolerance, and saves today's wallet as tomorrow's baseline.
    """

    def __init__(
        self,
        client: Any,
        symbol: str,
        margin_asset: str,
        *,
        workdir: Path = Path("state/recon"),
        lot_size: float = 65.0,
        broker_cfg: dict[str, Any] | None = None,
        fill_store: Path = FILL_STORE_DEFAULT_PATH,
    ) -> None:
        self.client = client
        self.symbol = symbol.upper()
        self.margin_asset = margin_asset
        self.workdir = Path(workdir)
        self.lot_size = float(lot_size)
        self.broker_cfg = broker_cfg or {}
        self.fill_store = Path(fill_store)

    # -- data collection (read-only) ----------------------------------------
    def fetch_order_history(self, page_size: int = 200) -> list[dict[str, Any]]:
        payload = self.client.get(
            "/v1/order/order-history",
            {"symbol": self.symbol, "sortOrder": "desc", "pageSize": str(page_size)},
        )
        rows = payload.get("data") if isinstance(payload, dict) else payload
        return rows if isinstance(rows, list) else []

    def fetch_closed_positions(self, page_size: int = 200) -> list[dict[str, Any]]:
        payload = self.client.get(
            "/v1/positions/CLOSED",
            {"symbol": self.symbol, "sortOrder": "desc", "pageSize": str(page_size)},
        )
        rows = payload.get("data") if isinstance(payload, dict) else payload
        return rows if isinstance(rows, list) else []

    def fetch_wallet(self) -> dict[str, Any] | None:
        try:
            return self.client.futures_wallet(self.margin_asset)
        except Exception:  # noqa: BLE001
            return None

    # -- baseline persistence ------------------------------------------------
    def _baseline_path(self) -> Path:
        return self.workdir / "wallet-baseline.json"

    def load_baseline(self) -> float | None:
        try:
            data = json.loads(self._baseline_path().read_text(encoding="utf-8"))
            return float(data.get("walletBalance"))
        except Exception:  # noqa: BLE001
            return None

    def load_baseline_full(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self._baseline_path().read_text(encoding="utf-8"))
            data["date"] = str(data.get("date") or "")
            return data
        except Exception:  # noqa: BLE001
            return None

    def save_baseline(self, wallet: dict[str, Any] | None) -> None:
        if wallet is None:
            return
        self.workdir.mkdir(parents=True, exist_ok=True)
        baseline = {
            "date": date.today().isoformat(),
            "walletBalance": wallet.get("walletBalance"),
            "lockedBalance": wallet.get("lockedBalance"),
            "unrealisedPnlIsolated": wallet.get("unrealisedPnlIsolated"),
        }
        self._baseline_path().write_text(
            json.dumps(baseline, indent=2, default=str), encoding="utf-8"
        )

    # -- run ----------------------------------------------------------------
    def run(
        self,
        *,
        settlement_price: float | None = None,
        as_of: str = "",
    ) -> dict[str, Any]:
        as_of = as_of or date.today().isoformat()
        self.workdir.mkdir(parents=True, exist_ok=True)

        history = self.fetch_order_history()
        closed = self.fetch_closed_positions()
        wallet = self.fetch_wallet()
        fills = fills_from_order_history(history)

        engine = PositionEngine(self.symbol, lot_size=self.lot_size)
        wa_trades, wa_open = engine.realised_weighted_average(fills)
        fifo_trades, fifo_open = engine.realised_fifo_full(fills)
        trades = wa_trades
        for t in fifo_trades:
            t.charges = apply_charges(t, as_of=as_of, config=self.broker_cfg)
            t.net = net_of_charges(t, t.charges)
        for t in wa_trades:
            t.charges = apply_charges(t, as_of=as_of, config=self.broker_cfg)
            t.net = net_of_charges(t, t.charges)
        if settlement_price is not None:
            trades += settle_expiry(
                engine, wa_open, settlement_price=settlement_price, as_of=as_of,
                config=self.broker_cfg,
            )

        days, expiries = build_summaries(trades)
        mismatches = reconcile_vs_closed_positions(trades, closed)
        day_mismatches: list[dict[str, Any]] = []
        start_wallet = self.load_baseline()
        end_wallet = _wallet_balance(wallet)
        if end_wallet is not None:
            for d, ds in sorted(days.items()):
                row = reconcile_day_vs_wallet_delta(
                    d, ds.net, 0.0, start_wallet, end_wallet,
                    deposits=0.0, withdrawals=0.0,
                )
                if row and row.get("status") != "ok":
                    day_mismatches.append(row)
        self.save_baseline(wallet)

        report = {
            "as_of": as_of,
            "symbol": self.symbol,
            "fills": len(fills),
            "trades": [
                {
                    "symbol": t.symbol,
                    "side": t.side,
                    "qty": t.qty,
                    "entry": t.entry,
                    "exit": t.exit,
                    "gross": t.gross,
                    "net": t.net,
                    "method": t.method,
                    "tag": t.tag,
                    "close_ts": t.close_ts,
                }
                for t in trades
            ],
            "day_summaries": {
                d: {
                    "gross": ds.gross,
                    "charges": ds.charges,
                    "net": ds.net,
                    "trades": ds.trades,
                }
                for d, ds in sorted(days.items())
            },
            "expiry_summaries": {
                sym: {
                    "expiry": es.expiry,
                    "gross": es.gross,
                    "net": es.net,
                    "trades": es.trades,
                }
                for sym, es in sorted(expiries.items())
            },
            "mismatches": mismatches + day_mismatches,
            "open_position": (
                None
                if wa_open is None
                else {
                    "side": wa_open.side,
                    "qty": wa_open.qty,
                    "avg_price": wa_open.avg_price,
                    "kind": wa_open.kind,
                }
            ),
        }

        report_path = self.workdir / f"recon-{as_of}.json"
        report_path.write_text(
            json.dumps(report, indent=2, default=str), encoding="utf-8"
        )
        note_path = self.workdir / f"recon-{as_of}.txt"
        note_path.write_text(
            contract_note(as_of, trades, days.get(as_of)), encoding="utf-8"
        )

        if report["mismatches"]:
            for m in report["mismatches"]:
                LOGGER.warning(
                    "recon mismatch [%s] %s: ours=%s exchange=%s diff=%s (%s)",
                    m.get("scope"), m.get("position_id") or m.get("day") or "?",
                    m.get("ours"), m.get("exchange") or m.get("ledger_delta"),
                    m.get("diff"), m.get("likely_cause") or m.get("status"),
                )
        else:
            LOGGER.info("recon OK for %s — no mismatches past tolerance", as_of)
        report["report_path"] = str(report_path)
        report["note_path"] = str(note_path)
        return report

    # -- T1b/T2/T3/T4/T5 — review run (fill store + coverage + fit + delta) --
    def run_review(
        self,
        *,
        settlement_price: float | None = None,
        as_of: str = "",
        profile: Profile | None = None,
    ) -> dict[str, Any]:
        """Full review reconciliation:

        - T1b: upsert the newest history into the append-only fill store and
          reconcile from the WHOLE store (history never lost when the API
          window rolls).
        - T1c: fills are linked to positions by positionId; coverage report
          lists CLOSED positions with zero or incomplete fills.
        - T2: full per-position table (ours gross/fees vs exchange
          realizedProfit) with totals and matched/mismatched/no-fills counts,
          plus the empirical gross-vs-net fit.
        - T4: wallet-delta ground truth — a start-of-day baseline is stored on
          the first run of a day; later runs decompose the delta against
          sum(realizedProfit + fees + funding).
        - T5: the active profile is recorded on the report; NSE options logic
          is never applied to the live perp path.
        """
        profile = profile or PROFILE_PERP_SHARKEXCHANGE
        as_of = as_of or date.today().isoformat()
        self.workdir.mkdir(parents=True, exist_ok=True)

        history = self.fetch_order_history(page_size=200)
        added = upsert_fills(history, self.fill_store)
        fills = fills_from_order_history(load_fills(self.fill_store))
        closed = self.fetch_closed_positions(page_size=200)
        wallet = self.fetch_wallet()

        # T1c: linkage by positionId + coverage
        groups = group_fills_by_position(fills)
        coverage = coverage_report(closed, groups)

        # T2: per-position reconciliation table + empirical fit
        table = per_position_reconciliation(
            closed, groups, profile, as_of=as_of,
        )
        fit = fit_gross_vs_net(table["rows"])

        # T4: wallet-delta ground truth
        baseline = self.load_baseline_full()
        end_balance = _wallet_balance(wallet)
        wallet_delta: dict[str, Any] | None = None
        if baseline is not None and baseline.get("date") == as_of and end_balance is not None:
            start_balance = float(baseline.get("walletBalance") or 0.0)
            delta = end_balance - start_balance
            fees_total = round(
                sum(v for row in table["rows"] for v in row.get("ours_fees", {}).values()),
                2,
            )
            exch_total = float(table["totals"]["exchange_realizedProfit"])
            residual = round(delta - (exch_total + fees_total + 0.0), 2)
            wallet_delta = {
                "start_balance": round(start_balance, 2),
                "end_balance": round(end_balance, 2),
                "delta": round(delta, 2),
                "deposits": 0.0,
                "withdrawals": 0.0,
                "decomposition": {
                    "sum_exchange_realizedProfit": exch_total,
                    "fees_estimated": fees_total,
                    "funding_estimated": 0.0,
                },
                "residual": residual,
                "residual_target_lt": 10.0,
            }
        else:
            # first run of the day — store today's start baseline
            self.save_baseline(wallet)

        report = {
            "as_of": as_of,
            "profile": profile.name,
            "venue": profile.venue,
            "symbol": self.symbol,
            "fills_total_stored": len(fills),
            "fills_new_this_run": added,
            "closed_positions_fetched": len([r for r in closed if isinstance(r, dict)]),
            "coverage": coverage,
            "reconciliation": {
                "counts": table["counts"],
                "totals": table["totals"],
                "rows": table["rows"],
            },
            "fit": fit,
            "wallet_delta": wallet_delta,
        }

        report_path = self.workdir / f"recon-review-{as_of}.json"
        report_path.write_text(
            json.dumps(report, indent=2, default=str), encoding="utf-8"
        )
        report["report_path"] = str(report_path)
        return report


# --------------------------------------------------------------------------- #
# T5 — profiles: live venue vs NSE options (options logic never in live path)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Profile:
    name: str
    venue: str  # perp_sharkexchange | nse_options
    lot_size: float
    taker_fee_rate: float  # fraction of notional, per executed order
    maker_fee_rate: float
    charge_stt_sell: bool
    charge_stamp: bool
    charge_exercise_stt: bool
    use_nse_txn: bool
    funding_model: str  # "none" | "estimated"
    note: str = ""


PROFILE_PERP_SHARKEXCHANGE = Profile(
    name="perp_sharkexchange",
    venue="perp_sharkexchange",
    lot_size=1.0,
    taker_fee_rate=0.0004,  # 0.040% — published taker (30-Day page); preview ESTIMATED
    maker_fee_rate=0.00016,  # 0.016% — published maker
    charge_stt_sell=False,
    charge_stamp=False,
    charge_exercise_stt=False,
    use_nse_txn=False,
    funding_model="estimated",
    note=(
        "Live venue: SOLINR perpetual on SharkExchange. Preview fees use the "
        "PUBLISHED taker 0.040% / maker 0.016% rates + 18% GST (ESTIMATED for "
        "pre-trade preview only). Ledger values are MEASURED from exchange "
        "trade-history/transactions and are canonical. STT, stamp duty, NSE "
        "txn charges and exercise STT are NOT applied in the live path."
    ),
)

PROFILE_NSE_OPTIONS = Profile(
    name="nse_options",
    venue="nse_options",
    lot_size=65.0,
    taker_fee_rate=0.0,
    maker_fee_rate=0.0,
    charge_stt_sell=True,
    charge_stamp=True,
    charge_exercise_stt=True,
    use_nse_txn=True,
    funding_model="none",
    note=(
        "NSE index-options profile — kept and tested, NEVER used for the live "
        "perp path. STT/stamp/NSE txn/GST apply here."
    ),
)

PROFILES = {
    PROFILE_PERP_SHARKEXCHANGE.name: PROFILE_PERP_SHARKEXCHANGE,
    PROFILE_NSE_OPTIONS.name: PROFILE_NSE_OPTIONS,
}


def apply_profile_charges(
    trade: Trade,
    profile: Profile,
    *,
    as_of: str = "",
    taker_rate: float | None = None,
    maker_rate: float | None = None,
) -> dict[str, float]:
    """Charges for one trade under a profile.

    Perp (live): fee = notional × taker rate per executed leg (both legs are
    MARKET here, so taker applies to both; LIMIT fills would use maker — we
    cannot distinguish per fill, so this is ESTIMATED).  No STT/stamp/NSE.
    NSE options: delegate to the existing ``apply_charges``.
    """
    if profile.venue == "nse_options":
        return apply_charges(trade, as_of=as_of)

    taker = taker_rate if taker_rate is not None else profile.taker_fee_rate
    maker = maker_rate if maker_rate is not None else profile.maker_fee_rate
    # one executed order per leg; we assume taker for both (MARKET fills)
    turnover_buy = trade.entry * trade.qty
    turnover_sell = trade.exit * trade.qty
    fee_buy = turnover_buy * taker
    fee_sell = turnover_sell * taker
    # published rates are exclusive of GST; 18% GST applies per fee line
    # (ESTIMATED preview — the ledger's GST_ON_COMMISSION rows are MEASURED).
    gst_buy = fee_buy * GST_RATE
    gst_sell = fee_sell * GST_RATE
    return {
        "brokerage": 0.0,
        "fee_buy_maker_taker": _round_paise(fee_buy),
        "fee_sell_maker_taker": _round_paise(fee_sell),
        "stt": 0.0,
        "exchange_txn": 0.0,
        "sebi": 0.0,
        "stamp": 0.0,
        "gst": _round_paise(gst_buy + gst_sell),
        "funding_estimated": 0.0,
    }


# --------------------------------------------------------------------------- #
# T1c/T2 — coverage + per-position reconciliation
# --------------------------------------------------------------------------- #


@dataclass
class PositionCoverage:
    position_id: str
    fills: list[Fill] = field(default_factory=list)
    buy_qty: float = 0.0
    sell_qty: float = 0.0
    entry_avg: float | None = None
    exit_avg: float | None = None
    complete: bool = False


def group_fills_by_position(fills: Iterable[Fill]) -> dict[str, PositionCoverage]:
    """Link fills to positions by positionId only (never by time)."""
    groups: dict[str, PositionCoverage] = {}
    for f in fills:
        if not f.position_id:
            continue
        g = groups.setdefault(f.position_id, PositionCoverage(position_id=f.position_id))
        g.fills.append(f)
        if f.side == "BUY":
            g.buy_qty += f.qty
        else:
            g.sell_qty += f.qty
    for g in groups.values():
        g.fills.sort(key=lambda f: (f.ts, f.order_id))
        # opening side = the side of the FIRST fill chronologically (for a
        # SHORT the first fill is the SELL; for a LONG the first BUY).  Using
        # qty majority is wrong when a closed round trip has equal qty.
        if not g.fills:
            continue
        opening_side = g.fills[0].side
        opening_fills = [f for f in g.fills if f.side == opening_side]
        closing_fills = [f for f in g.fills if f.side != opening_side]
        open_qty = g.buy_qty if opening_side == "BUY" else g.sell_qty
        close_qty = g.sell_qty if opening_side == "BUY" else g.buy_qty
        g.entry_avg = (
            sum(f.price * f.qty for f in opening_fills) / open_qty
            if open_qty else None
        )
        g.exit_avg = (
            sum(f.price * f.qty for f in closing_fills) / close_qty
            if close_qty else None
        )
        g.complete = (
            g.entry_avg is not None
            and g.exit_avg is not None
            and abs(g.buy_qty - g.sell_qty) < 1e-9
        )
    return groups


def coverage_report(
    closed_positions: Iterable[dict[str, Any]],
    fills_by_pos: dict[str, PositionCoverage],
) -> dict[str, Any]:
    total = 0
    with_fills = 0
    zero: list[str] = []
    incomplete: list[str] = []
    for rec in closed_positions:
        if not isinstance(rec, dict):
            continue
        pid = str(rec.get("positionId") or rec.get("id") or "")
        if not pid:
            continue
        total += 1
        g = fills_by_pos.get(pid)
        if g is None or not g.fills:
            zero.append(pid)
            continue
        with_fills += 1
        if not g.complete:
            incomplete.append(pid)
    return {
        "total_closed_positions": total,
        "with_fills": with_fills,
        "zero_fills_positions": zero,
        "incomplete_fills_positions": incomplete,
    }


def per_position_reconciliation(
    closed_positions: Iterable[dict[str, Any]],
    fills_by_pos: dict[str, PositionCoverage],
    profile: Profile,
    *,
    as_of: str = "",
    taker_rate: float | None = None,
    maker_rate: float | None = None,
) -> dict[str, Any]:
    """Full table for EVERY CLOSED position: ours vs exchange realizedProfit."""
    rows: list[dict[str, Any]] = []
    matched = mismatched = no_fills = 0
    tot_ours = tot_exchange = tot_diff = 0.0
    for rec in closed_positions:
        if not isinstance(rec, dict):
            continue
        pid = str(rec.get("positionId") or rec.get("id") or "")
        if not pid:
            continue
        exchange_realised = _as_float(rec.get("realizedProfit") or rec.get("realisedProfit"))
        side = str(rec.get("positionType") or "")
        entry = _as_float(rec.get("entryPrice"))
        qty = _as_float(rec.get("quantity"))
        g = fills_by_pos.get(pid)

        ours_gross = 0.0
        fees: dict[str, float] = {}
        if g is None or not g.fills:
            no_fills += 1
            status = "no-fills"
        else:
            # our gross = weighted-average realisation from this position's fills
            eng = PositionEngine(str(rec.get("contractPair") or "SOLINR"),
                                 lot_size=profile.lot_size)
            trades, _ = eng.realised_weighted_average(g.fills)
            ours_gross = round(sum(t.gross for t in trades), 4)
            if trades:
                fees = apply_profile_charges(
                    trades[-1], profile, as_of=as_of,
                    taker_rate=taker_rate, maker_rate=maker_rate,
                )
            diff = ours_gross - (exchange_realised or 0.0)
            if abs(diff) <= 0.05:
                matched += 1
                status = "matched"
            else:
                mismatched += 1
                status = "mismatched"
        if exchange_realised is None:
            exchange_realised = 0.0
        diff = ours_gross - exchange_realised
        tot_ours += ours_gross
        tot_exchange += exchange_realised
        tot_diff += diff
        rows.append(
            {
                "position_id": pid,
                "side": side,
                "entry": entry,
                "exit_avg": g.exit_avg if g else None,
                "qty": qty,
                "fills": len(g.fills) if g else 0,
                "ours_gross": round(ours_gross, 2),
                "ours_fees": {k: round(v, 2) for k, v in fees.items()},
                "exchange_realizedProfit": round(exchange_realised, 2),
                "diff": round(diff, 2),
                "status": status,
            }
        )
    return {
        "profile": profile.name,
        "rows": rows,
        "counts": {"matched": matched, "mismatched": mismatched, "no_fills": no_fills},
        "totals": {
            "ours_gross": round(tot_ours, 2),
            "exchange_realizedProfit": round(tot_exchange, 2),
            "diff": round(tot_diff, 2),
        },
    }


def fit_gross_vs_net(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Empirical fit: which hypothesis matches exchange realizedProfit?

    H1: realizedProfit == gross
    H2: realizedProfit == gross - fee*notional (taker both legs)
    H3: realizedProfit == gross - fees - funding (funding=0 when unseen)
    A hypothesis fits when |our_estimate - exchange| <= 0.05 on EVERY position
    that has fills (positions without fills are excluded from the fit).
    """
    h1 = h2 = h3 = 0
    total = 0
    for row in rows:
        if row["status"] == "no-fills":
            continue
        total += 1
        gross = row["ours_gross"]
        fees = row.get("ours_fees") or {}
        fee_total = sum(v for k, v in fees.items()
                        if k.startswith("fee_"))
        h1_ok = abs(gross - row["exchange_realizedProfit"]) <= 0.05
        h2_ok = abs(gross - fee_total - row["exchange_realizedProfit"]) <= 0.05
        h3_ok = h2_ok  # funding unseen -> 0
        h1 += 1 if h1_ok else 0
        h2 += 1 if h2_ok else 0
        h3 += 1 if h3_ok else 0
    return {
        "positions_with_fills": total,
        "H1_gross": {"fit": h1, "rate": round(h1 / total, 3) if total else None},
        "H2_gross_minus_fees": {"fit": h2, "rate": round(h2 / total, 3) if total else None},
        "H3_gross_minus_fees_minus_funding": {"fit": h3, "rate": round(h3 / total, 3) if total else None},
    }


