"""sharkbot.ledger — append-only exchange-record ledger (replaces fee estimation).

Backfills /v1/user-data/trade-history and /v1/user-data/transaction-history
into append-only JSONL stores, dedupe by id.  Per fill we record role
(MAKER/TAKER), fee, GST line, realizedProfit, and link to positionId via the
trade row.  Net P&L per position = exchange realizedProfit + sum(all ledger
lines linked to that position).  Values are MEASURED when taken from the
ledger, ESTIMATED otherwise.
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(ROOT))

STATE = ROOT / "state"
LEDGER_TRADES = STATE / "ledger_trades.jsonl"
LEDGER_TX = STATE / "ledger_transactions.jsonl"
MAX_PAGES = 60
PAGE_SIZE = 200


def load_ids(path: Path) -> set[int]:
    if not path.exists():
        return set()
    ids = set()
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            i = rec.get("id")
            if i is not None:
                try:
                    ids.add(int(i))
                except (TypeError, ValueError):
                    ids.add(str(i))
    return ids


def load_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def append_records(path: Path, records: list[dict]) -> int:
    existing = load_ids(path)
    added = 0
    with open(path, "a", encoding="utf-8") as fh:
        for rec in records:
            i = rec.get("id")
            if i is None:
                continue
            try:
                key = int(i)
            except (TypeError, ValueError):
                key = str(i)
            if key in existing:
                continue
            fh.write(json.dumps(rec, default=str) + "\n")
            existing.add(key)
            added += 1
    return added


def fetch_all(client, path: str, symbol: str) -> list[dict]:
    """Pagination walk using endTimestamp/nextTimestamp (Pi42 style).

    Stops when a page yields no NEW ids (the LIQUIDATED endpoint repeats its
    last row forever) — id-based progress detection, not just timestamp.
    """
    all_rows: list[dict] = []
    cursor = str(int(time.time() * 1000))
    seen_ids: set = set()
    for page in range(MAX_PAGES):
        params = {"sortOrder": "desc", "pageSize": str(PAGE_SIZE),
                  "symbol": symbol, "endTimestamp": cursor}
        payload = client.get(path, params)
        rows = payload.get("data") if isinstance(payload, dict) else payload
        rows = rows if isinstance(rows, list) else []
        if not rows:
            break
        new_rows = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            rid = r.get("id")
            if rid is not None:
                try:
                    key = int(rid)
                except (TypeError, ValueError):
                    key = str(rid)
                if key in seen_ids:
                    continue
                seen_ids.add(key)
            new_rows.append(r)
        if not new_rows:
            break  # no new ids — LIQUIDATED-style repeat, stop
        all_rows.extend(new_rows)
        # cursor = oldest row time in this page
        last = rows[-1]
        t = last.get("time") or last.get("updatedAt") or ""
        if not t:
            break
        from datetime import datetime
        try:
            ep = datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
            cursor = str(int(ep * 1000))
        except Exception:  # noqa: BLE001
            break
        if len(new_rows) < PAGE_SIZE and len(rows) < PAGE_SIZE:
            break
    return all_rows


def backfill(client, symbol: str = "SOLINR") -> dict:
    trades = fetch_all(client, "/v1/user-data/trade-history", symbol)
    txs = fetch_all(client, "/v1/user-data/transaction-history", symbol)
    added_trades = append_records(LEDGER_TRADES, trades)
    added_tx = append_records(LEDGER_TX, txs)
    return {"fetched_trades": len(trades), "fetched_tx": len(txs),
            "added_trades": added_trades, "added_tx": added_tx}


def join_ledger() -> dict:
    """Link transactions to trades by tradeId; build per-position ledger."""
    trades = load_records(LEDGER_TRADES)
    txs = load_records(LEDGER_TX)
    trade_by_id = {}
    for t in trades:
        i = t.get("id")
        if i is not None:
            trade_by_id[int(i)] = t

    tx_by_trade = defaultdict(list)
    for x in txs:
        tid = x.get("tradeId")
        if tid is not None:
            tx_by_trade[int(tid)].append(x)

    per_trade = {}
    for t in trades:
        i = int(t["id"])
        trade = dict(t)
        trade["ledger_lines"] = []
        fee = 0.0
        gst = 0.0
        realized = 0.0
        for x in tx_by_trade.get(i, []):
            typ = str(x.get("type") or "")
            amt = x.get("amount")
            try:
                amt = float(amt)
            except (TypeError, ValueError):
                amt = 0.0
            trade["ledger_lines"].append({"type": typ, "amount": amt,
                                          "tx_id": x.get("id"),
                                          "time": x.get("time")})
            if typ == "COMMISSION":
                fee += amt
            elif typ == "GST_ON_COMMISSION":
                gst += amt
            elif typ == "REALIZED_PNL":
                realized += amt
        trade["fee_ledger"] = fee
        trade["gst_ledger"] = gst
        trade["realized_ledger"] = realized
        per_trade[i] = trade

    # per-position net = exchange realizedProfit + sum ledger lines for trades
    # in that position (REALIZED_PNL rows have tradeId; trades have positionId)
    per_position = defaultdict(lambda: {"trades": [], "ledger_sum": 0.0,
                                        "realized_exchange": 0.0})
    for t in trades:
        pid = t.get("positionId")
        if not pid:
            continue
        p = per_position[pid]
        p["trades"].append(int(t["id"]))
        tot = 0.0
        for x in tx_by_trade.get(int(t["id"]), []):
            try:
                tot += float(x.get("amount") or 0)
            except (TypeError, ValueError):
                pass
        p["ledger_sum"] += tot
        rp = t.get("realizedProfit")
        try:
            rp = float(rp)
        except (TypeError, ValueError):
            rp = 0.0
        p["realized_exchange"] += rp
        p["net_pnl"] = p["realized_exchange"] + p["ledger_sum"]

    return {
        "trades": len(trades),
        "transactions": len(txs),
        "linked_trade_tx": sum(len(v) for v in tx_by_trade.values()),
        "per_position": {k: dict(v) for k, v in per_position.items()},
    }


def fee_analysis() -> dict:
    """Effective fee rate per fill by role; compares published & exchangeInfo."""
    trades = load_records(LEDGER_TRADES)
    rows = []
    for t in trades:
        try:
            price = float(t.get("price") or 0)
            qty = float(t.get("quantity") or 0)
            fee = float(t.get("fee") or 0)
        except (TypeError, ValueError):
            continue
        notional = price * qty
        if notional <= 0:
            continue
        role = str(t.get("role") or "UNKNOWN")
        rate = fee / notional
        rows.append({"trade_id": t.get("id"), "role": role,
                     "notional": notional, "fee": fee,
                     "effective_rate": rate})
    by_role = defaultdict(list)
    for r in rows:
        by_role[r["role"]].append(r["effective_rate"])
    summary = {}
    for role, rates in by_role.items():
        rates_sorted = sorted(rates)
        summary[role] = {
            "count": len(rates),
            "mean_pct": round(100 * sum(rates) / len(rates), 6),
            "median_pct": round(100 * rates_sorted[len(rates_sorted) // 2], 6),
            "min_pct": round(100 * rates_sorted[0], 6),
            "max_pct": round(100 * rates_sorted[-1], 6),
        }
    # GST check: GST_ON_COMMISSION amount vs -18% of COMMISSION
    txs = load_records(LEDGER_TX)
    gst_pairs = []
    tx_by_trade = defaultdict(list)
    for x in txs:
        tid = x.get("tradeId")
        if tid is not None:
            tx_by_trade[int(tid)].append(x)
    for tid, lines in tx_by_trade.items():
        fee = gst = None
        for x in lines:
            typ = str(x.get("type") or "")
            try:
                amt = float(x.get("amount") or 0)
            except (TypeError, ValueError):
                amt = 0.0
            if typ == "COMMISSION":
                fee = amt
            elif typ == "GST_ON_COMMISSION":
                gst = amt
        if fee is not None and gst is not None and fee != 0:
            gst_pairs.append({"tradeId": tid, "commission": fee,
                              "gst": gst, "ratio": gst / fee})
    ratios = [p["ratio"] for p in gst_pairs]
    return {
        "effective_rates_by_role": summary,
        "gst_ratio": {
            "count": len(ratios),
            "mean": round(sum(ratios) / len(ratios), 4) if ratios else None,
            "sample": gst_pairs[:8],
        },
    }


if __name__ == "__main__":
    from sharkbot.config import load_config
    from sharkbot.client import SharkClient
    cfg = load_config(require_credentials=False)
    client = SharkClient(cfg.api_key, cfg.api_secret, cfg.api_base,
                         timeout=cfg.request_timeout_s)
    res = backfill(client)
    print("BACKFILL", json.dumps(res, default=str))
    joined = join_ledger()
    print("JOINED positions=%d trades=%d tx=%d linked=%d"
          % (len(joined["per_position"]), joined["trades"],
             joined["transactions"], joined["linked_trade_tx"]))
    with open(STATE / "ledger_join.json", "w", encoding="utf-8") as fh:
        json.dump(joined, fh, indent=2, default=str)
    fee = fee_analysis()
    print("FEE_ANALYSIS")
    print(json.dumps(fee, indent=2, default=str)[:6000])
    with open(STATE / "fee_analysis.json", "w", encoding="utf-8") as fh:
        json.dump(fee, fh, indent=2, default=str)
