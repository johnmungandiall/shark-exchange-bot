"""Exchange-selection tests — the EXCHANGE option must pick the right hosts.

The API contract is identical across the supported exchanges; only the REST
hosts and the public stream URL differ.  ``EXCHANGE`` selects them, and an
explicit URL override always wins.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sharkbot.config import ConfigError, load_config


def _load(env: dict[str, str]) -> object:
    """Build a BotConfig from a fake environment, with no on-disk .env."""
    with tempfile.TemporaryDirectory() as tmp:
        old = dict(os.environ)
        os.environ.clear()
        try:
            os.environ.update(env)
            os.environ["STATE_FILE"] = str(Path(tmp) / "state.json")
            os.environ["LOG_FILE"] = str(Path(tmp) / "bot.log")
            return load_config(require_credentials=False)
        finally:
            os.environ.clear()
            os.environ.update(old)


class ExchangeSelectionTests(unittest.TestCase):
    def test_shark_is_the_default(self):
        config = _load({})
        self.assertEqual(config.exchange, "SHARK")
        self.assertEqual(config.api_base, "https://api.sharkexchange.in")
        self.assertEqual(config.public_api_base, "")
        self.assertEqual(config.feed_url, "https://fawss.sharkexchange.in/")

    def test_pi42_switches_all_hosts(self):
        config = _load({"EXCHANGE": "PI42"})
        self.assertEqual(config.exchange, "PI42")
        self.assertEqual(config.api_base, "https://fapi.pi42.com")
        self.assertEqual(config.public_api_base, "https://api.pi42.com")
        self.assertEqual(config.feed_url, "https://fawss.pi42.com/")

    def test_pi42_selection_is_case_insensitive(self):
        config = _load({"EXCHANGE": "pi42"})
        self.assertEqual(config.exchange, "PI42")
        self.assertEqual(config.api_base, "https://fapi.pi42.com")

    def test_explicit_api_base_overrides_the_exchange_preset(self):
        config = _load({"EXCHANGE": "PI42", "API_BASE_URL": "https://custom.example"})
        self.assertEqual(config.api_base, "https://custom.example")
        # the public host still falls back to the Pi42 preset
        self.assertEqual(config.public_api_base, "https://api.pi42.com")

    def test_explicit_public_base_overrides_the_preset(self):
        config = _load(
            {"EXCHANGE": "PI42", "PUBLIC_API_BASE_URL": "https://pub.example"}
        )
        self.assertEqual(config.public_api_base, "https://pub.example")

    def test_invalid_exchange_is_refused(self):
        with self.assertRaises(ConfigError):
            _load({"EXCHANGE": "BOGUS"})


    def test_usdt_margin_asset_and_symbol_are_configurable(self):
        config = _load({"SYMBOL": "SOXLUSDT", "MARGIN_ASSET": "USDT", "LEVERAGE": "20"})
        self.assertEqual(config.symbol, "SOXLUSDT")
        self.assertEqual(config.margin_asset, "USDT")
        self.assertEqual(config.leverage, 20)


if __name__ == "__main__":
    unittest.main()
