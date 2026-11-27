"""Tests for the append-only fill store (T1b)."""
import json
import tempfile
import unittest
from pathlib import Path

from sharkbot.fillstore import load_fills, upsert_fills


class FillStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "fills.jsonl"
        self.addCleanup(self._tmp.cleanup)

    def row(self, oid, side="BUY", qty=2.83, price=7042.0, pos="p1"):
        return {
            "id": oid,
            "clientOrderId": f"c-{oid}",
            "symbol": "SOLINR",
            "side": side,
            "executedQty": str(qty),
            "avgPrice": str(price),
            "updatedAt": "2026-11-27T11:52:28.057Z",
            "status": "FILLED",
            "positionId": pos,
        }

    def test_upsert_adds_and_dedupes_by_order_id(self):
        upsert_fills([self.row("1"), self.row("2")], self.path)
        self.assertEqual(len(load_fills(self.path)), 2)

        # same ids again → no growth; a new id added
        added = upsert_fills([self.row("1"), self.row("3")], self.path)
        self.assertEqual(added, 1)
        fills = load_fills(self.path)
        self.assertEqual(len(fills), 3)
        self.assertEqual({f["id"] for f in fills}, {"1", "2", "3"})

    def test_update_in_place_replaces_same_key(self):
        upsert_fills([self.row("1", price=7000.0)], self.path)
        upsert_fills([self.row("1", price=7040.0)], self.path)
        fills = load_fills(self.path)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["avgPrice"], "7040.0")

    def test_corrupt_line_is_skipped(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self.row("1")) + "\nnot-json\n" + json.dumps(self.row("2")) + "\n",
            encoding="utf-8",
        )
        fills = load_fills(self.path)
        self.assertEqual(len(fills), 2)


if __name__ == "__main__":
    unittest.main()
