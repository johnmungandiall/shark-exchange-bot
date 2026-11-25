"""Closing an order must name the position it reduces.

The bot opened a LONG and then could not close it: every square-off failed with
``HTTP 400: 3018 Insufficient margin`` and the position stayed open, so the bot
never placed another order.  ``/v1/order/place-order`` documents the fix — to
trade FROM a position you pass ``placeType: "POSITION"`` and the ``positionId``
obtained from the positions feed.  The bot sent ``ORDER_FORM`` + ``reduceOnly``
with no id, so the exchange priced it as a fresh order for the whole notional
and refused it for margin.
"""

from __future__ import annotations

import unittest

from sharkbot.broker import Broker, BrokerError, ContractRules

RULES = ContractRules(
    symbol="SOLINR",
    price_precision=0,
    quantity_precision=2,
    min_qty=0.01,
    max_qty=1500.0,
    min_notional=554.9325,
    max_leverage=100,
    taker_fee_pct=0.1,
)

POSITION_ID = "cfe4fef5-8c6c-4f5e-a2a7-1478ff185f63"


def position_record(side="LONG", quantity=0.23, position_id=POSITION_ID):
    return {
        "contractPair": "SOLINR",
        "positionType": side,
        "quantity": quantity,
        "entryPrice": 6648,
        "leverage": 20,
        "marginInMarginAsset": 76.53,
        "positionId": position_id,
        "positionStatus": "OPEN",
    }


class FakeClient:
    """Records the payloads it is given; flattens the book on a close."""

    def __init__(self, records, flatten_on_place=True):
        self.records = list(records)
        self.flatten_on_place = flatten_on_place
        self.placed: list[dict] = []
        self.cancelled = 0

    def exchange_info(self, market=None):
        return {"contracts": []}

    def positions(self, status="OPEN", symbol=None):
        return list(self.records)

    def open_orders(self, symbol=None):
        return []

    def futures_wallet(self, margin_asset="INR"):
        return {"walletBalance": "1000", "maxWithdrawableBalance": "1000"}

    def cancel_all_orders(self):
        self.cancelled += 1
        return {"ok": True}

    def place_order(self, payload):
        self.placed.append(dict(payload))
        if payload.get("placeType") == "POSITION":
            if self.flatten_on_place:
                self.records = []
        else:
            # a new opening order creates the position
            self.records = [
                position_record(
                    side="LONG" if payload.get("side") == "BUY" else "SHORT",
                    quantity=payload.get("quantity", 0.23),
                )
            ]
        return {"ok": True}


def make_broker(client) -> Broker:
    return Broker(
        client,
        symbol="SOLINR",
        margin_asset="INR",
        leverage=20,
        margin_mode="ISOLATED",
        margin_per_trade=100.0,
        rules=RULES,
        sleep=lambda _s: None,
    )


class ClosePayloadTests(unittest.TestCase):
    def test_close_names_the_position_and_its_id(self):
        client = FakeClient([position_record()])
        broker = make_broker(client)
        self.assertTrue(broker.close("strategy exit"))

        self.assertEqual(len(client.placed), 1)
        payload = client.placed[0]
        self.assertEqual(payload["placeType"], "POSITION")
        self.assertEqual(payload["positionId"], POSITION_ID)

    def test_close_never_looks_like_a_fresh_order(self):
        """ORDER_FORM here is what caused error 3018 and the stuck position."""
        client = FakeClient([position_record()])
        make_broker(client).close()
        payload = client.placed[0]
        self.assertNotEqual(payload["placeType"], "ORDER_FORM")
        self.assertTrue(payload["reduceOnly"])

    def test_close_sends_the_position_quantity_and_market_sell(self):
        client = FakeClient([position_record()])
        make_broker(client).close()
        payload = client.placed[0]
        self.assertEqual(payload["quantity"], 0.23)
        self.assertEqual(payload["side"], "SELL")
        self.assertEqual(payload["type"], "MARKET")
        self.assertEqual(payload["symbol"], "SOLINR")
        self.assertEqual(payload["marginAsset"], "INR")

    def test_closing_a_short_buys_it_back(self):
        client = FakeClient([position_record(side="SHORT")])
        make_broker(client).close()
        self.assertEqual(client.placed[0]["side"], "BUY")

    def test_a_position_without_an_id_is_refused_not_sent(self):
        client = FakeClient([position_record(position_id="")])
        with self.assertRaises(BrokerError) as caught:
            make_broker(client).close()
        self.assertIn("positionId", str(caught.exception))
        self.assertEqual(client.placed, [], "nothing may be sent without an id")

    def test_closing_when_already_flat_sends_nothing(self):
        client = FakeClient([])
        self.assertTrue(make_broker(client).close())
        self.assertEqual(client.placed, [])

    def test_the_id_is_taken_from_the_positions_feed(self):
        """The exchange uses ``positionId``; ``id`` is the numeric fallback."""
        record = position_record(position_id="")
        record.pop("positionId")
        record["id"] = 11767694
        client = FakeClient([record])
        make_broker(client).close()
        self.assertEqual(client.placed[0]["positionId"], "11767694")


class OpenPayloadRegressionTests(unittest.TestCase):
    """Opening is unchanged: it is a new order, not a position reduction."""

    def test_open_still_uses_order_form_without_a_position_id(self):
        client = FakeClient([])
        broker = make_broker(client)
        client.records = []  # flat at entry
        broker.open("LONG", 6650.0)

        payload = client.placed[0]
        self.assertEqual(payload["placeType"], "ORDER_FORM")
        self.assertNotIn("positionId", payload)
        self.assertFalse(payload["reduceOnly"])


if __name__ == "__main__":
    unittest.main()
