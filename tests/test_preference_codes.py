"""Exchange error codes must survive their wire type.

The live bot crashed at startup with ``HTTP 400: 2314 Bad request`` before it
could place an order.  ``2314`` is "Cross margin is not enabled" — a preference
the router deliberately tolerates.  The tolerance never ran because the exchange
sends the code as the STRING ``"2314"`` while the guard compared it against a set
of ints, so ``isinstance(exc.code, int)`` was False and the error propagated.
"""

from __future__ import annotations

import unittest

from sharkbot.broker import ERR_LEVERAGE_LOCKED, Broker
from sharkbot.client import SharkClient, SharkError, _coerce_code


class CoerceCodeTests(unittest.TestCase):
    def test_numeric_strings_become_ints(self):
        self.assertEqual(_coerce_code("2314"), 2314)
        self.assertEqual(_coerce_code(" 2305 "), 2305)

    def test_ints_pass_through(self):
        self.assertEqual(_coerce_code(2314), 2314)

    def test_nothing_and_booleans_are_none(self):
        self.assertIsNone(_coerce_code(None))
        self.assertIsNone(_coerce_code(True))

    def test_non_numeric_text_is_preserved(self):
        self.assertEqual(_coerce_code("INVALID_LEVERAGE"), "INVALID_LEVERAGE")

    def test_a_string_code_lands_in_the_tolerated_set(self):
        """The whole bug in one assertion."""
        self.assertIn(_coerce_code("2314"), ERR_LEVERAGE_LOCKED)


class ApiErrorTests(unittest.TestCase):
    def test_a_string_code_in_the_body_is_coerced(self):
        error = SharkClient._api_error(400, '{"code": "2314", "message": "Bad request"}')
        self.assertEqual(error.code, 2314)
        self.assertEqual(error.status, 400)

    def test_a_numeric_code_in_the_body_is_kept(self):
        error = SharkClient._api_error(400, '{"code": 2313, "message": "locked"}')
        self.assertEqual(error.code, 2313)

    def test_a_body_without_a_code_is_still_an_error(self):
        error = SharkClient._api_error(500, "upstream exploded")
        self.assertIsNone(error.code)
        self.assertTrue(error.retryable)


class _Rules:
    price_precision = 0
    quantity_precision = 2
    min_qty = 0.01
    max_qty = 1500.0
    min_notional = 554.9325
    max_leverage = 100
    taker_fee_pct = 0.1


class _Client:
    """Raises exactly what the exchange raised, as a string code."""

    def __init__(self, code, *, status: int = 400) -> None:
        self.code = code
        self.status = status

    def exchange_info(self, market=None):
        return {"contracts": []}

    def update_preference(self, contract, leverage, margin_mode):
        detail = "Bad request" if self.status == 400 else "Access denied"
        raise SharkError(
            f"HTTP {self.status}: {self.code} {detail}",
            status=self.status,
            code=self.code,
        )


class EnsurePreferencesTests(unittest.TestCase):
    """A locked preference must never stop the bot from trading."""

    def broker(self, code, *, status=400) -> Broker:
        broker = Broker(
            _Client(code, status=status),
            symbol="SOLINR",
            margin_asset="INR",
            leverage=20,
            margin_mode="ISOLATED",
            margin_per_trade=100.0,
            rules=_Rules(),
        )
        return broker

    def test_a_string_locked_code_is_tolerated(self):
        result = self.broker("2314").ensure_preferences()
        self.assertTrue(result.get("skipped"), result)
        self.assertIn("2314", result.get("reason", ""))

    def test_a_string_leverage_code_is_tolerated(self):
        result = self.broker("2305").ensure_preferences()
        self.assertTrue(result.get("skipped"), result)

    def test_an_unrelated_error_still_raises(self):
        """Tolerance must stay narrow: a real failure is never swallowed."""
        with self.assertRaises(SharkError):
            self.broker("2310").ensure_preferences()

    def test_a_non_code_failure_still_raises(self):
        with self.assertRaises(SharkError):
            self.broker("something-else").ensure_preferences()

    def test_the_access_denied_pair_is_tolerated(self):
        """The reported LIVE failure: 403 with 4002 Access denied.

        The exchange refused to change the contract preference.  That is a
        refusal, not a broken account — the bot must keep the existing setting
        and start trading instead of dying at bootstrap.
        """
        result = self.broker("4002", status=403).ensure_preferences()
        self.assertTrue(result.get("skipped"), result)
        self.assertIn("4002", result.get("reason", ""))

    def test_a_plain_403_without_a_code_is_tolerated(self):
        # a refused write is still a refusal even when the body names no code
        result = self.broker(None, status=403).ensure_preferences()
        self.assertTrue(result.get("skipped"), result)

    def test_a_500_is_never_tolerated(self):
        # a server failure is a real problem: it must keep raising
        with self.assertRaises(SharkError):
            self.broker("4002", status=500).ensure_preferences()


if __name__ == "__main__":
    unittest.main()
