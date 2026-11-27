"""sharkbot.fee_monitor — read-only fee-rule watchdog.

Standalone process: `python -m sharkbot.fee_monitor --check`
Reads the stored ledgers (state/ledger_trades.jsonl + ledger_transactions.jsonl),
classifies each fill as OPEN/CLOSE by positionId chronology, and logs a WARNING
when a rule is violated:

  * a CLOSING fill carries COMMISSION/GST (expected: zero fee on closes)
  * an OPENING fill's effective fee/notional leaves 0.0472% ± 0.002%
    (expected: entry-only taker 0.04% + GST 18% = 0.0472%)

No network, no order placement — purely a check over already-stored data.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

LOGGER = logging.getLogger("sharkbot.fee_monitor")
ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATE = ROOT / "state"
TARGET_RATE = 0.000472
TOLERANCE = 0.00002


def _iso_epoch(s) -> float | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return None


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:  # noqa: BLE001
            continue
    return out


def audit() -> dict:
    trades = load_jsonl(STATE / "ledger_trades.jsonl")
    txs = load_jsonl(STATE / "ledger_transactions.jsonl")

    by_pos = defaultdict(list)
    for t in trades:
        by_pos[str(t.get("positionId") or "")].append(t)
    for rows in by_pos.values():
        rows.sort(key=lambda t: _iso_epoch(t.get("time")) or 0)

    def leg_kind(t):
        rows = by_pos.get(str(t.get("positionId") or ""), [])
        if not rows:
            return "?"
        return "OPEN" if t is rows[0] else "CLOSE"

    tx_by_trade = defaultdict(list)
    for x in txs:
        tx_by_trade[str(x.get("tradeId") or "")].append(x)

    warnings = []
    for t in trades:
        tid = str(t.get("id"))
        comm = gst = 0.0
        for x in tx_by_trade.get(tid, []):
            typ = str(x.get("type") or "")
            if typ == "COMMISSION":
                comm += float(x.get("amount") or 0)
            elif typ == "GST_ON_COMMISSION":
                gst += float(x.get("amount") or 0)
        fee = abs(comm) + abs(gst)
        kind = leg_kind(t)
        if kind == "CLOSE" and fee > 0:
            warnings.append(
                f"CLOSING fill {tid} carries fee ({comm:.2f}/{gst:.2f}) — "
                f"expected zero on close; time={t.get('time')} "
                f"pos={t.get('positionId')}"
            )
        if kind == "OPEN" and fee > 0:
            try:
                price = float(t.get("price") or 0)
                qty = float(t.get("quantity") or 0)
            except (TypeError, ValueError):
                continue
            notional = price * qty
            if notional > 0:
                rate = fee / notional
                if abs(rate - TARGET_RATE) > TOLERANCE:
                    warnings.append(
                        f"OPENING fill {tid} fee rate {rate:.6f} "
                        f"(fee {fee:.2f} / notional {notional:.2f}) deviates "
                        f"from 0.0472% ± 0.002%; time={t.get('time')} "
                        f"pos={t.get('positionId')}"
                    )
    for w in warnings:
        LOGGER.warning("%s", w)
    return {"trades": len(trades), "transactions": len(txs),
            "warnings": len(warnings)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="run one audit pass")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")
    result = audit()
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
