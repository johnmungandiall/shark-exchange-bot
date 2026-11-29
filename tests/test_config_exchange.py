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

    def test_sideways_skip_filters_default_to_off(self):
        config = _load({})
        self.assertEqual(config.engine.chop_window_s, 60.0)
        self.assertEqual(config.engine.min_efficiency_ratio, 0.0)
        self.assertEqual(config.engine.min_range_pct, 0.0)
        self.assertEqual(config.engine.chop_max_crosses, 0)
        self.assertEqual(config.engine.chop_cooldown_s, 0.0)

    def test_sideways_skip_filters_map_from_env(self):
        tuned = _load({
            "INDEX_CROSS_CHOP_WINDOW_S": "30",
            "INDEX_CROSS_MIN_EFFICIENCY_RATIO": "0.3",
            "INDEX_CROSS_MIN_RANGE_PCT": "0.04",
            "INDEX_CROSS_CHOP_MAX_CROSSES": "4",
            "INDEX_CROSS_CHOP_COOLDOWN_S": "60",
        })
        self.assertEqual(tuned.engine.chop_window_s, 30.0)
        self.assertAlmostEqual(tuned.engine.min_efficiency_ratio, 0.3)
        self.assertAlmostEqual(tuned.engine.min_range_pct, 0.04)
        self.assertEqual(tuned.engine.chop_max_crosses, 4)
        self.assertEqual(tuned.engine.chop_cooldown_s, 60.0)

    def test_sideways_mode_defaults_to_off_without_manual_env(self):
        config = _load({})
        self.assertEqual(config.engine.sideways_mode, "off")

    def test_sideways_mode_defaults_to_manual_when_manual_env_present(self):
        config = _load({"INDEX_CROSS_MIN_EFFICIENCY_RATIO": "0.3"})
        self.assertEqual(config.engine.sideways_mode, "manual")

    def test_sideways_mode_explicit_choices(self):
        self.assertEqual(
            _load({"INDEX_CROSS_SIDEWAYS_MODE": "off"}).engine.sideways_mode, "off"
        )
        self.assertEqual(
            _load({"INDEX_CROSS_SIDEWAYS_MODE": "auto"}).engine.sideways_mode, "auto"
        )
        self.assertEqual(
            _load({"INDEX_CROSS_SIDEWAYS_MODE": "manual"}).engine.sideways_mode, "manual"
        )

    def test_sideways_mode_invalid_value_is_refused(self):
        with self.assertRaises(ConfigError):
            _load({"INDEX_CROSS_SIDEWAYS_MODE": "sometimes"})


if __name__ == "__main__":
    unittest.main()
