"""CLI analyzer + tuning advisor for the perf JSONL logs.

Usage::

    python -m sharkbot.perf_report <file_or_dir> [--csv out.csv]

Reads the append-only JSONL records written by :mod:`sharkbot.perf_log`
(a file or a whole directory of ``perf_*.jsonl``) and prints a clean,
section-by-section report matching every dashboard group:

1. overall & order/fee health
2. strategy-inputs audit
3. sideways-filter audit
4. target-ladder audit
5. pair & time-of-day (IST hour buckets)
6. automated suggested tuning flags (rule-based, sample floor 10)

``--csv`` additionally flattens every ``trade_closed`` record into a CSV
for Excel/Sheets.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

SAMPLE_FLOOR = 10

# ------------------------------------------------------------------ loading
def load_events(path: str | Path) -> list[dict[str, Any]]:
    """Load every JSONL event from a file or a directory of perf files."""
    p = Path(path)
    files: list[Path] = []
    if p.is_dir():
        files = sorted(p.glob("perf_*.jsonl"))
    elif p.is_file():
        files = [p]
    else:
        raise SystemExit(f"not a file or directory: {path}")

    events: list[dict[str, Any]] = []
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError as exc:
            print(f"warning: could not read {f}: {exc}", file=sys.stderr)
    events.sort(key=lambda e: e.get("ts", 0.0))
    return events


def _fmt_money(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:+,.2f}"


def _pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100.0:.1f}%"


def _entry_er(trade: dict[str, Any]) -> float | None:
    sw = trade.get("entry_sideways") or {}
    er = sw.get("efficiency_ratio")
    return float(er) if isinstance(er, (int, float)) else None


def _entry_mode(trade: dict[str, Any]) -> str:
    sw = trade.get("entry_sideways") or {}
    return str(sw.get("mode") or "unknown")


def _ist_hour(event: dict[str, Any]) -> int | None:
    iso = event.get("iso_ist") or ""
    if len(iso) >= 13 and iso[11:13].isdigit():
        return int(iso[11:13])
    return None


# ---------------------------------------------------------------- sections
def section_overall(trades: list[dict[str, Any]]) -> None:
    print("1. Overall & Order/Fee health")
    if not trades:
        print("   no closed trades logged")
        return
    n = len(trades)
    wins = sum(1 for t in trades if (t.get("net_pnl_inr") or 0) > 0)
    gross = sum(t.get("gross_pnl_inr") or 0.0 for t in trades)
    fees = sum(t.get("fees_inr") or 0.0 for t in trades)
    net = sum(t.get("net_pnl_inr") or 0.0 for t in trades)
    fee_pct_gross = (fees / gross * 100.0) if gross > 0 else None
    max_dd = max(
        (t.get("peak_margin_dd_pct") for t in trades
         if t.get("peak_margin_dd_pct") is not None),
        default=None,
    )
    print(f"   trades           : {n}")
    print(f"   win rate         : {_pct(wins / n)}")
    print(f"   gross PnL       : {_fmt_money(gross)} INR")
    print(f"   fees            : {_fmt_money(fees)} INR")
    print(f"   net PnL         : {_fmt_money(net)} INR")
    if fee_pct_gross is None:
        print("   fee % of gross  : n/a (gross <= 0)")
    else:
        print(f"   fee % of gross  : {fee_pct_gross:.1f}%")
    if max_dd is not None:
        flag = "  <-- leverage risk" if max_dd >= 60.0 else ""
        print(f"   max margin DD    : {max_dd:.1f}%{flag}")
    else:
        print("   max margin DD    : —")


def section_strategy(trades: list[dict[str, Any]]) -> None:
    print("2. Strategy Inputs audit")
    if not trades:
        print("   no closed trades logged")
        return
    n = len(trades)
    mfes = [t["mfe_pct"] for t in trades if t.get("mfe_pct") is not None]
    maes = [t["mae_pct"] for t in trades if t.get("mae_pct") is not None]
    realized = [t["realized_move_pct"] for t in trades
                if t.get("realized_move_pct") is not None]
    givebacks = [t["giveback_pct"] for t in trades
                 if t.get("giveback_pct") is not None]
    holds = [t["hold_s"] for t in trades if t.get("hold_s") is not None]
    trails = [t["bottom_trail_moves"] for t in trades
              if t.get("bottom_trail_moves") is not None]
    overshoots = [t["entry_overshoot_pct"] for t in trades
                  if t.get("entry_overshoot_pct") is not None]

    avg = lambda xs: sum(xs) / len(xs) if xs else None  # noqa: E731
    avg_mfe, avg_realized, avg_giveback = avg(mfes), avg(realized), avg(givebacks)
    print(f"   avg MFE          : {avg_mfe:.3f}%" if avg_mfe is not None else "   avg MFE          : —")
    print(f"   avg realized move : {avg_realized:.3f}%" if avg_realized is not None else "   avg realized move : —")
    print(f"   avg giveback     : {avg_giveback:.3f}%" if avg_giveback is not None else "   avg giveback     : —")
    if avg_mfe is not None and avg_giveback is not None and n >= SAMPLE_FLOOR:
        if avg_giveback > 0.5 * avg_mfe:
            print("   <-- trail gives back >50% of MFE (trail_pct/bottom_trail_pct)")
    fast_losers = sum(
        1
        for t in trades
        if t.get("hold_s") is not None
        and t["hold_s"] < 10.0
        and (t.get("net_pnl_inr") or 0.0) < 0
    )
    rate = fast_losers / len(holds) if holds else 0.0
    print(f"   fast-losers (<10s): {fast_losers}/{len(holds) if holds else 0} ({_pct(rate)})")
    if holds and n >= SAMPLE_FLOOR and rate > 0.25:
        print("   <-- offset_pct likely too tight (fast-loser rate >25%)")
    if trails:
        print(f"   avg bottom-trail moves : {avg(trails):.2f}")
    if overshoots:
        print(f"   avg entry overshoot    : {avg(overshoots):.3f}%")


def section_sideways(trades: list[dict[str, Any]], events: list[dict[str, Any]]) -> None:
    print("3. Sideways Filter audit")
    by_mode: dict[str, list[float]] = defaultdict(list)
    buckets = {"<0.25": [], "0.25-0.4": [], ">0.4": []}
    for t in trades:
        net = t.get("net_pnl_inr") or 0.0
        by_mode[_entry_mode(t)].append(net)
        er = _entry_er(t)
        if er is None:
            continue
        if er < 0.25:
            buckets["<0.25"].append(net)
        elif er < 0.4:
            buckets["0.25-0.4"].append(net)
        else:
            buckets[">0.4"].append(net)
    for mode, nets in sorted(by_mode.items()):
        if len(nets) >= SAMPLE_FLOOR:
            print(f"   mode {mode:<8}: n={len(nets):>3} net {_fmt_money(sum(nets))} INR")
        else:
            print(f"   mode {mode:<8}: n={len(nets)} (sample < {SAMPLE_FLOOR})")
    for label, nets in buckets.items():
        if not nets:
            continue
        if len(nets) >= SAMPLE_FLOOR:
            print(f"   entry ER {label:<9}: n={len(nets):>3} net {_fmt_money(sum(nets))} INR")
        else:
            print(f"   entry ER {label:<9}: n={len(nets)} (sample < {SAMPLE_FLOOR})")

    # skip outcome accuracy: join each outcome to its signal (same side, nearest
    # prior signal timestamp).
    outcomes = [e for e in events if e["event"] == "skip_outcome"]
    if not outcomes:
        print("   no skip outcomes yet (30s/60s follow-ups pending)")
        return
    trended = 0
    reverted = 0
    by_reason: dict[str, list[bool]] = defaultdict(list)
    for oc in outcomes:
        move60 = oc.get("move_60s_pct")
        if move60 is None:
            continue
        reason = str(oc.get("reason") or "unknown")
        ok = move60 > 0
        trended += ok
        reverted += not ok
        by_reason[reason].append(ok)
    total = trended + reverted
    if total:
        print(f"   skip outcomes (60s): {total} — trended {trended} ({_pct(trended / total)}), reverted/chop-saved {reverted} ({_pct(reverted / total)})")
        for reason, flags in sorted(by_reason.items()):
            hits = sum(flags)
            print(f"     reason {reason:<10}: trended {hits}/{len(flags)} ({_pct(hits / len(flags))})")


def section_ladder(trades: list[dict[str, Any]], events: list[dict[str, Any]]) -> None:
    print("4. Target Ladder audit")
    hits = [e for e in events if e.get("event") == "ladder_event" and e.get("kind") == "rung_hit"]
    clamps = [e for e in events if e.get("event") == "ladder_event" and e.get("kind") == "max_gap_clamped"]
    near = sum(1 for t in trades if t.get("ladder_near_miss"))
    print(f"   rungs hit        : {len(hits)}")
    print(f"   max-gap clamps   : {len(clamps)}")
    print(f"   ladder near-misses: {near} (peaked >=70% toward rung)")
    if near >= 3 and not hits:
        print("   <-- near-misses without any rung hit — lower step / relax max gap")


def section_pair_time(trades: list[dict[str, Any]]) -> None:
    print("5. Pair & Time-of-Day (IST hour buckets)")
    per_symbol: dict[str, list[float]] = defaultdict(list)
    per_hour: dict[int, list[float]] = defaultdict(list)
    for t in trades:
        net = t.get("net_pnl_inr") or 0.0
        per_symbol[t.get("symbol") or "?"].append(net)
        hour = _ist_hour(t)
        if hour is not None:
            per_hour[hour].append(net)
    for sym, nets in sorted(per_symbol.items()):
        wins = sum(1 for v in nets if v > 0)
        print(f"   {sym:<8}: n={len(nets):>3} win {_pct(wins / len(nets))} net {_fmt_money(sum(nets))} INR")
    for hour in sorted(per_hour):
        nets = per_hour[hour]
        wins = sum(1 for v in nets if v > 0)
        print(f"   IST {hour:02d}:00  : n={len(nets):>3} win {_pct(wins / len(nets))} net {_fmt_money(sum(nets))} INR")


def section_flags(trades: list[dict[str, Any]], events: list[dict[str, Any]]) -> None:
    print("6. Suggested Tuning Flags")
    n = len(trades)
    flags: list[str] = []
    if n >= SAMPLE_FLOOR:
        mfes = [t["mfe_pct"] for t in trades if t.get("mfe_pct") is not None]
        gbs = [t["giveback_pct"] for t in trades if t.get("giveback_pct") is not None]
        if mfes and gbs:
            avg_mfe = sum(mfes) / len(mfes)
            avg_gb = sum(gbs) / len(gbs)
            if avg_mfe > 0 and avg_gb > 0.5 * avg_mfe:
                flags.append("Trailing gives back >50% of MFE — tighten trail_pct / bottom_trail_pct.")
        holds = [t["hold_s"] for t in trades if t.get("hold_s") is not None]
        if holds:
            fast = sum(
                1
                for t in trades
                if t.get("hold_s") is not None
                and t["hold_s"] < 10.0
                and (t.get("net_pnl_inr") or 0.0) < 0
            )
            if fast / len(holds) > 0.25:
                flags.append(f"Fast-loser rate {fast}/{len(holds)} (>25%) — offset_pct likely too tight.")
        gross = sum(t.get("gross_pnl_inr") or 0.0 for t in trades)
        fees = sum(t.get("fees_inr") or 0.0 for t in trades)
        if gross > 0 and fees / gross > 0.10:
            flags.append("Fees are >10% of gross — churn heavy; widen offset or strengthen sideways filter.")
        elif gross <= 0 and fees > 0:
            flags.append("Fees non-zero with gross <= 0 — pure churn; widen offset or strengthen sideways filter.")
        near = sum(1 for t in trades if t.get("ladder_near_miss"))
        hits = [e for e in events if e.get("event") == "ladder_event" and e.get("kind") == "rung_hit"]
        if near >= 3 and not hits:
            flags.append(f"{near} ladder near-misses with no rung hit — lower ladder step or relax max gap.")
        # sideways mode comparison
        by_mode: dict[str, list[float]] = defaultdict(list)
        for t in trades:
            by_mode[_entry_mode(t)].append(t.get("net_pnl_inr") or 0.0)
        if len(by_mode) >= 2 and all(len(v) >= SAMPLE_FLOOR for v in by_mode.values()):
            best = max(by_mode, key=lambda m: sum(by_mode[m]))
            worst = min(by_mode, key=lambda m: sum(by_mode[m]))
            if best != worst and sum(by_mode[worst]) < 0 and sum(by_mode[best]) > 0:
                flags.append(f"Sideways mode '{worst}' is net-negative while '{best}' is net-positive — consider switching.")
        # ER bucket
        low_er = [t for t in trades if (er := _entry_er(t)) is not None and er < 0.25]
        if len(low_er) >= SAMPLE_FLOOR:
            low_net = sum(t.get("net_pnl_inr") or 0.0 for t in low_er)
            if low_net < 0:
                flags.append(f"Entries in low-ER regime (<0.25) are net {_fmt_money(low_net)} — raise eff_min_er / keep auto mode.")
        # worst hour
        per_hour: dict[int, list[float]] = defaultdict(list)
        for t in trades:
            hour = _ist_hour(t)
            if hour is not None:
                per_hour[hour].append(t.get("net_pnl_inr") or 0.0)
        bad = [(h, sum(v)) for h, v in per_hour.items() if len(v) >= SAMPLE_FLOOR and sum(v) < 0]
        if len(bad) >= 3:
            worst_hours = sorted(bad, key=lambda item: item[1])[:3]
            hours_txt = ", ".join(f"{h:02d}:00" for h, _ in worst_hours)
            flags.append(f"Weak IST hours: {hours_txt} — schedule Auto Rounds / First start away from them.")
    else:
        flags.append(f"(sample {n} < {SAMPLE_FLOOR} — no tuning flags issued)")
    if not flags:
        print("   no flags — data looks healthy (or sample too small)")
    for f in flags:
        print(f"   - {f}")


# ------------------------------------------------------------------- dump
TRADE_CSV_COLUMNS = [
    "ts", "iso_ist", "mode", "symbol", "session_id",
    "side", "qty", "entry_price", "exit_price", "hold_s",
    "gross_pnl_inr", "fees_inr", "net_pnl_inr", "exit_reason",
    "baseline_at_entry", "baseline_at_exit", "trailed_into_profit",
    "mfe_pct", "mae_pct", "realized_move_pct", "giveback_pct",
    "entry_overshoot_pct", "bottom_trail_moves", "trade_ticks",
    "leverage", "margin_mode", "margin_inr", "notional_inr",
    "peak_margin_dd_pct", "peak_upnl_inr", "next_rung_target_inr",
    "ladder_near_miss", "entry_sideways_mode", "entry_er",
]


def export_csv(trades: list[dict[str, Any]], out_path: str | Path) -> None:
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=TRADE_CSV_COLUMNS)
        writer.writeheader()
        for t in trades:
            row = {col: t.get(col) for col in TRADE_CSV_COLUMNS}
            sw = t.get("entry_sideways") or {}
            row["entry_sideways_mode"] = sw.get("mode")
            row["entry_er"] = sw.get("efficiency_ratio")
            writer.writerow(row)


# ------------------------------------------------------------------- main
def run(path: str, csv_path: str | None = None) -> int:
    events = load_events(path)
    trades = [e for e in events if e.get("event") == "trade_closed"]
    print(f"perf report — {len(events)} events, {len(trades)} closed trades\n")
    section_overall(trades)
    print()
    section_strategy(trades)
    print()
    section_sideways(trades, events)
    print()
    section_ladder(trades, events)
    print()
    section_pair_time(trades)
    print()
    section_flags(trades, events)
    if csv_path:
        export_csv(trades, csv_path)
        print(f"\nCSV written to {csv_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sharkbot.perf_report",
        description="Audit perf JSONL logs and suggest tuning flags.",
    )
    parser.add_argument("path", help="perf .jsonl file or directory of perf files")
    parser.add_argument("--csv", metavar="out.csv", default=None,
                        help="export flattened trade_closed rows to CSV")
    args = parser.parse_args(argv)
    return run(args.path, args.csv)


if __name__ == "__main__":
    raise SystemExit(main())
