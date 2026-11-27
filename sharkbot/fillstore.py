"""Append-only fill store.

Purpose: history must never be lost when the exchange's order-history window
rolls.  The API has no pagination beyond ``pageSize`` and no time filters, so
each poll takes the newest snapshot; this store upserts every observed order by
its id (``id`` or ``clientOrderId``) into a JSONL file, so older fills persist
across runs.

Design:
- file: ``state/fills.jsonl`` (one JSON object per line, keyed by order id)
- ``load_fills()``  — read all records, dedupe by key, newest first
- ``upsert_fills(rows)`` — merge new/updated records, write atomically (tmp +
  rename), preserving every previously seen record
- keys are stable: ``id`` preferred, ``clientOrderId`` fallback
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable

LOGGER = logging.getLogger("sharkbot.fillstore")

DEFAULT_PATH = Path("state") / "fills.jsonl"


def _key(row: dict[str, Any]) -> str:
    return str(row.get("id") or row.get("clientOrderId") or "")


def load_fills(path: Path = DEFAULT_PATH) -> list[dict[str, Any]]:
    """All stored order records, deduplicated by key, newest first."""
    if not path.exists():
        return []
    records: dict[str, dict[str, Any]] = {}
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, TypeError):
                LOGGER.warning("skipping unreadable fills line")
                continue
            if not isinstance(row, dict):
                continue
            key = _key(row)
            if not key:
                continue
            records[key] = row
    return list(records.values())


def upsert_fills(
    rows: Iterable[dict[str, Any]], path: Path = DEFAULT_PATH
) -> int:
    """Merge *rows* into the store (keyed by order id), atomically.

    Returns the number of new records added (records already present are
    updated in place, never duplicated).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_fills(path)
    by_key = {_key(r): r for r in existing if _key(r)}
    added = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = _key(row)
        if not key:
            continue
        if key not in by_key:
            added += 1
        by_key[key] = row

    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for row in by_key.values():
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    LOGGER.info("fill store: %d records (added %d)", len(by_key), added)
    return added
