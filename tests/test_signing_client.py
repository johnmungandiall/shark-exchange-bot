"""Signing and REST client tests — the parts that must match the docs exactly."""

from __future__ import annotations

import hashlib
import hmac
import json
import unittest

from sharkbot.client import RateLimiter, SharkClient, redact
from sharkbot.signing import compact_json, query_string, sign


class SigningTests(unittest.TestCase):
    def test_signature_matches_a_hand_computed_hmac(self):
        secret = "s3cr3t"
        payload = "timestamp=1700000000000&pageSize=100"
        expected = hmac.new(
            secret.encode(), payload.encode(), hashlib.sha256
        ).hexdigest()
        self.assertEqual(sign(secret, payload), expected)

    def test_compact_json_has_no_spaces(self):
        text = compact_json({"a": 1, "b": "x", "c": True})
        self.assertEqual(text, '{"a":1,"b":"x","c":true}')

    def test_query_string_preserves_order_and_booleans(self):
        self.assertEqual(
            query_string({"pageSize": 100, "symbol": "SOLINR", "x": True}),
            "pageSize=100&symbol=SOLINR&x=true",
        )

    def test_query_string_encodes_special_characters(self):
        self.assertEqual(query_string({"symbol": "SOL INR"}), "symbol=SOL+INR")


class FakeTransport:
    """Captures the exact request the client would have sent."""

    def __init__(self, response=None):
        self.calls = []
        self.response = response if response is not None else {"ok": True}

    def __call__(self, method, url, *, body=None, headers=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "body": body.decode() if isinstance(body, bytes) else body,
                "headers": dict(headers or {}),
            }
        )
        return self.response


class ClientTests(unittest.TestCase):
    def build(self, transport, **kwargs):
        client = SharkClient(
            "key123",
            "secret123",
            "https://api.example.test",
            timeout=1.0,
            max_retries=1,
            **kwargs,
        )
        client._execute = transport  # noqa: SLF001 - test seam
        return client

    def test_get_signs_the_query_string_and_sends_the_api_key(self):
        transport = FakeTransport()
        client = self.build(transport, clock=lambda: 1700000000.0)
        client.get("/v1/order/open-orders", {"symbol": "SOLINR"})
        call = transport.calls[0]
        self.assertEqual(call["method"], "GET")
        query = call["url"].split("?", 1)[1]
        self.assertIn("symbol=SOLINR", query)
        self.assertIn("timestamp=1700000000000", query)
        self.assertEqual(call["headers"]["api-key"], "key123")
        self.assertEqual(call["headers"]["signature"], sign("secret123", query))

    def test_post_signs_the_compact_body_it_sends(self):
        transport = FakeTransport()
        client = self.build(transport, clock=lambda: 1700000000.0)
        client.post("/v1/order/place-order", {"symbol": "SOLINR", "quantity": 1})
        call = transport.calls[0]
        self.assertEqual(call["method"], "POST")
        sent = json.loads(call["body"])
        self.assertEqual(sent["timestamp"], "1700000000000")
        self.assertEqual(call["headers"]["signature"], sign("secret123", call["body"]))
        self.assertNotIn(" ", call["body"])

    def test_public_market_call_is_not_signed(self):
        transport = FakeTransport()
        client = self.build(transport)
        client.get("/v1/market/ticker24Hr/SOLINR")
        call = transport.calls[0]
        self.assertEqual(call["headers"], {})
        self.assertNotIn("signature", call["url"])
        self.assertNotIn("timestamp", call["url"])

    def test_credentials_never_appear_in_the_url(self):
        transport = FakeTransport()
        client = self.build(transport)
        client.get("/v1/positions/OPEN", {"symbol": "SOLINR"})
        url = transport.calls[0]["url"]
        self.assertNotIn("secret123", url)
        self.assertNotIn("key123", url)

    def test_redact_keeps_only_the_tail(self):
        key = "aabf128a1879799774b5b89e23d574d8"
        redacted = redact(key)
        self.assertTrue(redacted.endswith("74d8"))
        self.assertEqual(len(redacted), len(key))
        self.assertNotIn("aabf128a", redacted)


class RateLimiterTests(unittest.TestCase):
    def test_place_order_uses_the_20_per_second_bucket(self):
        limiter = RateLimiter()
        self.assertEqual(limiter.bucket_for("POST", "/v1/order/place-order"), "place-order")

    def test_delete_order_uses_the_30_per_minute_bucket(self):
        limiter = RateLimiter()
        self.assertEqual(
            limiter.bucket_for("DELETE", "/v1/order/delete-order"), "delete-order"
        )

    def test_everything_else_uses_the_default_bucket(self):
        limiter = RateLimiter()
        self.assertEqual(limiter.bucket_for("GET", "/v1/positions/OPEN"), "default")


if __name__ == "__main__":
    unittest.main()
