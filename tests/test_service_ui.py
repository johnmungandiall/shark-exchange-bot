"""UI + service tests: the dashboard must drive the bot safely.

These run a real HTTP server on an ephemeral port and a real bot thread, but
never touch the network — the broker and feed are fakes that cannot place an
order.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sharkbot.broker import ContractRules
from sharkbot.config import BotConfig
from sharkbot.engine import EngineParams, SideMode
from sharkbot.guards import AdverseStop, FeedWatchdog, GuardSet, OutageTracker, TargetLadder, TradingWindow
from sharkbot.orchestrator import Orchestrator
from sharkbot.paper import PaperBroker
from sharkbot.service import BotService, MemoryLogHandler
from sharkbot.state import StateStore
from sharkbot.ui import ACTION_HEADER, UiServer

RULES = ContractRules(
    symbol="SOLINR",
    price_precision=0,
    quantity_precision=2,
    min_qty=0.01,
    max_qty=1500.0,
    min_notional=100.0,
    max_leverage=100,
    taker_fee_pct=0.1,
)


class FakeClient:
    """A client that answers the two calls the feed and broker need."""

    def __init__(self) -> None:
        self.price = 1000.0
        self.orders = []

    def exchange_info(self, market=None):
        return {"markets": ["INR"], "contracts": []}

    def ticker(self, symbol):
        # a slow, steady climb so the engine forms a line and can trade
        self.price += 1.0
        return {"c": str(self.price)}

    def place_order(self, payload):
        self.orders.append(payload)
        return {"ok": True}


def make_config(tmp: Path) -> BotConfig:
    return BotConfig(
        api_key="k",
        api_secret="s",
        symbol="SOLINR",
        margin_asset="INR",
        leverage=20,
        margin_per_trade_inr=100.0,
        fixed_quantity=1.0,
        live=False,
        state_file=tmp / "state.json",
        log_file=tmp / "bot.log",
        poll_interval_s=1.0,
        engine=EngineParams(
            offset_pct=0.005,
            trail_pct=0.0,
            bottom_trail_pct=0.0,
            seed_ticks=1,
            entry_zone_pct=0.0,
            entry_zone_timeout_s=0.0,
            entry_delay_s=0.0,
            exit_delay_s=0.0,
            side_mode=SideMode.BOTH,
        ),
    )


def make_guards() -> GuardSet:
    return GuardSet(
        feed=FeedWatchdog(freeze_after_s=600.0),
        outage=OutageTracker(gap_s=3.0, giveup_s=15.0),
        adverse=AdverseStop(enabled=False),
        ladder=TargetLadder(enabled=False),
        window=TradingWindow(),
    )


def make_service(tmp: Path, handler: MemoryLogHandler | None = None) -> BotService:
    config = make_config(tmp)
    shared = FakeClient()

    def builder(want_live: bool):
        broker = PaperBroker(
            shared,
            symbol="SOLINR",
            margin_asset="INR",
            leverage=20,
            margin_per_trade=100.0,
            fixed_quantity=1.0,
            rules=RULES,
            starting_balance=10_000.0,
        )
        return shared, broker

    return BotService(
        config,
        builder=builder,
        guards_factory=make_guards,
        log_handler=handler,
    )


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_start_runs_the_loop_and_stop_ends_it(self):
        service = make_service(self.tmp)
        self.addCleanup(service.stop)
        self.assertFalse(service.running)

        started = service.start(live=False)
        self.assertTrue(started["ok"], started.get("message"))
        deadline = time.time() + 5.0
        while time.time() < deadline and not service.running:
            time.sleep(0.02)
        self.assertTrue(service.running, "the loop thread did not start")

        stopped = service.stop()
        self.assertTrue(stopped["ok"], stopped.get("message"))
        self.assertFalse(service.running)

    def test_starting_twice_is_refused(self):
        service = make_service(self.tmp)
        self.addCleanup(service.stop)
        self.assertTrue(service.start(live=False)["ok"])
        time.sleep(0.15)
        second = service.start(live=False)
        self.assertFalse(second["ok"])
        self.assertIn("already running", second["message"])

    def test_snapshot_reports_the_bot_view(self):
        service = make_service(self.tmp)
        self.addCleanup(service.stop)
        service.start(live=False)
        time.sleep(0.3)
        snapshot = service.snapshot()
        self.assertTrue(snapshot["running"])
        self.assertIn("config", snapshot)
        self.assertIsNotNone(snapshot["bot"])
        self.assertEqual(snapshot["bot"]["symbol"], "SOLINR")
        self.assertEqual(snapshot["bot"]["leverage"], 20)
        self.assertIn("engine", snapshot["bot"])

    def test_snapshot_is_safe_before_the_bot_ever_starts(self):
        service = make_service(self.tmp)
        snapshot = service.snapshot()
        self.assertFalse(snapshot["running"])
        self.assertIsNone(snapshot["bot"])

    def test_stop_when_idle_is_not_an_error(self):
        service = make_service(self.tmp)
        result = service.stop()
        self.assertTrue(result["ok"])

    def test_saved_settings_survive_a_restart_of_the_service(self):
        """The user's preferences must come back after the server restarts.

        A new ``BotService`` is a brand-new process: it starts from the .env
        defaults, so only the state file can carry the operator's values back.
        """
        first = make_service(self.tmp)
        self.assertTrue(first.update_order_settings({
            "leverage": 42,
            "margin_mode": "CROSS",
            "margin_per_trade_inr": 777.0,
            "fixed_quantity": None,
        })["ok"])
        self.assertTrue(first.update_ladder_settings({
            "enabled": True, "step": 350.0, "max_gap_enabled": True,
            "max_gap": 900.0, "seed_ticks": 5,
        })["ok"])
        self.assertTrue(first.update_symbol_settings({"symbol": "SOLINR"})["ok"])

        # a fresh service = the dashboard process starting again
        restarted = make_service(self.tmp)
        snapshot = restarted.snapshot()

        self.assertEqual(snapshot["order_settings"]["leverage"], 42)
        self.assertEqual(snapshot["order_settings"]["margin_mode"], "CROSS")
        self.assertAlmostEqual(snapshot["order_settings"]["margin_per_trade_inr"], 777.0)
        self.assertAlmostEqual(snapshot["ladder_settings"]["step"], 350.0)
        self.assertAlmostEqual(snapshot["ladder_settings"]["max_gap"], 900.0)
        self.assertEqual(snapshot["ladder_settings"]["seed_ticks"], 5)
        self.assertEqual(snapshot["symbol_settings"]["symbol"], "SOLINR")

    def test_a_corrupt_saved_block_is_skipped_not_fatal(self):
        """One unusable block must not stop the others — or the dashboard."""
        seed = make_service(self.tmp)
        seed.update_order_settings({
            "leverage": 33, "margin_mode": "ISOLATED",
            "margin_per_trade_inr": 250.0, "fixed_quantity": None,
        })
        store = StateStore(self.tmp / "state.json")
        state = store.load()
        state.ladder_params = {"enabled": "maybe", "step": "junk"}
        store.save(state)

        restarted = make_service(self.tmp)  # must not raise
        snapshot = restarted.snapshot()
        self.assertEqual(snapshot["order_settings"]["leverage"], 33)

    def test_export_carries_the_pair_and_import_restores_it(self):
        """The chosen symbol pair must travel in BOTH directions of the file."""
        service = make_service(self.tmp)
        service._symbols_fetcher = lambda: ["SOLINR", "BTCINR", "XAUINR"]
        service.refresh_symbols()
        self.assertTrue(service.update_symbol_settings({"symbol": "BTCINR"})["ok"])

        document = service.export_settings()
        # the exported file names the pair it was taken with
        self.assertEqual(
            document["settings"]["symbol_settings"], {"symbol": "BTCINR"}
        )

        # moving away, then importing the file, must bring the pair back
        self.assertTrue(service.update_symbol_settings({"symbol": "SOLINR"})["ok"])
        self.assertEqual(service.snapshot()["symbol_settings"], {"symbol": "SOLINR"})

        result = service.import_settings(document)
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(service.snapshot()["symbol_settings"], {"symbol": "BTCINR"})
        self.assertEqual(service.config.symbol, "BTCINR")
        # and it is persisted, so the next start trades the imported pair
        saved = StateStore(self.tmp / "state.json").load()
        self.assertEqual(saved.symbol_params, {"symbol": "BTCINR"})

    def test_an_imported_file_naming_an_unlisted_pair_is_refused(self):
        """A file from another exchange must not silently set an unlisted pair."""
        service = make_service(self.tmp)
        service._symbols_fetcher = lambda: ["SOLINR", "BTCINR"]
        service.refresh_symbols()
        self.assertTrue(service.update_symbol_settings({"symbol": "SOLINR"})["ok"])

        result = service.import_settings(
            {"settings": {"symbol_settings": {"symbol": "DOGEINR"}}}
        )
        self.assertFalse(result["ok"])
        self.assertIn("DOGEINR", result["message"])
        self.assertEqual(service.snapshot()["symbol_settings"], {"symbol": "SOLINR"})

    def test_contract_list_feeds_the_picker_and_the_validator(self):
        """One fetch supplies both the picker's rows and the symbol validator."""
        service = make_service(self.tmp)
        service._contracts_fetcher = lambda: [
            {"symbol": "SOLINR", "name": "Solana", "max_leverage": "100",
             "last_price": "6838", "change_pct": "4.823"},
            {"symbol": "btcinr", "contractName": "Bitcoin", "maxLeverage": 150},
            {"contractName": "no symbol at all"},
            "not a dict",
        ]
        rows = service.refresh_contracts()

        self.assertEqual([r["symbol"] for r in rows], ["BTCINR", "SOLINR"])
        sol = next(r for r in rows if r["symbol"] == "SOLINR")
        self.assertEqual(sol["name"], "Solana")
        self.assertAlmostEqual(sol["leverage"], 100.0)
        self.assertAlmostEqual(sol["last_price"], 6838.0)
        self.assertAlmostEqual(sol["change_pct"], 4.823)
        btc = next(r for r in rows if r["symbol"] == "BTCINR")
        self.assertEqual(btc["name"], "Bitcoin")
        self.assertAlmostEqual(btc["leverage"], 150.0)
        self.assertIsNone(btc["last_price"])

        snapshot = service.snapshot()
        self.assertEqual(snapshot["available_contracts"], rows)
        self.assertIsNone(snapshot["contracts_error"])
        # the validator must agree with the picker about what can be traded
        self.assertEqual(snapshot["available_symbols"], ["BTCINR", "SOLINR"])
        self.assertTrue(service.update_symbol_settings({"symbol": "SOLINR"})["ok"])
        self.assertFalse(service.update_symbol_settings({"symbol": "NOPEINR"})["ok"])

    def test_a_failed_contract_fetch_is_reported_not_fatal(self):
        service = make_service(self.tmp)
        service._contracts_fetcher = lambda: (_ for _ in ()).throw(RuntimeError("feed down"))
        self.assertEqual(service.refresh_contracts(), [])
        snapshot = service.snapshot()
        self.assertEqual(snapshot["available_contracts"], [])
        self.assertIn("feed down", snapshot["contracts_error"])

    def test_stop_with_square_off_closes_the_open_position_first(self):
        """The requested flow, through the service the dashboard calls."""
        service = make_service(self.tmp)
        self.addCleanup(service.stop)
        self.assertTrue(service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not service.running:
            time.sleep(0.02)
        self.assertTrue(service.running, "the loop thread did not start")

        orchestrator = service.orchestrator
        broker = orchestrator.broker
        broker.update_mark(1000.0)
        broker.open("LONG", 1000.0)

        result = service.stop(square_off=True)

        self.assertTrue(result["ok"], result.get("message"))
        self.assertFalse(service.running)
        self.assertIsNone(broker.open_position())          # squared off first
        self.assertEqual(result.get("square_off"), "squared off")

    def test_square_off_when_flat_reports_nothing_to_close(self):
        service = make_service(self.tmp)
        result = service.square_off()
        self.assertTrue(result["ok"], result.get("message"))
        self.assertIn("flat", result["message"].lower())

    def test_reset_pnl_zeroes_saved_pl_in_paper_mode(self):
        from sharkbot.state import StateStore

        service = make_service(self.tmp)
        store = StateStore(service.config.state_file)
        state = store.load()
        state.realised_pnl = -1234.56
        state.ladders_rung = 500.0
        store.save(state)
        result = service.reset_pnl()
        self.assertTrue(result["ok"], result.get("message"))
        fresh = store.load()
        self.assertEqual(fresh.realised_pnl, 0.0)
        self.assertIsNone(fresh.ladders_rung)

    def test_reset_pnl_is_rejected_in_live_mode(self):
        service = make_service(self.tmp)
        service.config.live = True
        result = service.reset_pnl()
        self.assertFalse(result["ok"])
        self.assertIn("PAPER", result["message"])

    def test_a_builder_failure_is_reported_not_raised(self):
        config = make_config(self.tmp)

        def broken(_want_live):
            raise RuntimeError("no exchange")

        service = BotService(config, builder=broken, guards_factory=make_guards)
        result = service.start(live=False)
        self.assertFalse(result["ok"])
        self.assertIn("no exchange", service.last_start_error)

    def test_update_order_settings_applies_and_persists(self):
        service = make_service(self.tmp)
        result = service.update_order_settings(
            {
                "leverage": 25,
                "margin_mode": "CROSS",
                "margin_per_trade_inr": 150.0,
                "fixed_quantity": "",
            }
        )
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(service.config.leverage, 25)
        self.assertEqual(service.config.margin_mode, "CROSS")
        self.assertEqual(service.config.margin_per_trade_inr, 150.0)
        self.assertIsNone(service.config.fixed_quantity)
        self.assertEqual(service.snapshot()["order_settings"]["leverage"], 25)
        # persisted for the next start
        from sharkbot.state import StateStore

        saved = StateStore(service.config.state_file).load().order_params
        self.assertIsNotNone(saved)
        self.assertEqual(saved["leverage"], 25)

    def test_update_order_settings_rejects_bad_values(self):
        service = make_service(self.tmp)
        good = {"leverage": 20, "margin_mode": "ISOLATED",
                "margin_per_trade_inr": 100.0, "fixed_quantity": ""}
        self.assertFalse(service.update_order_settings({**good, "leverage": 0})["ok"])
        self.assertFalse(
            service.update_order_settings({**good, "margin_mode": "WEIRD"})["ok"]
        )
        self.assertFalse(
            service.update_order_settings(
                {**good, "margin_per_trade_inr": "0"}
            )["ok"]
        )
        self.assertFalse(
            service.update_order_settings({"leverage": 20})["ok"]
        )
        # config untouched after a rejected edit
        self.assertEqual(service.config.leverage, 20)

    def test_user_settings_survive_a_restart(self):
        """Saved user settings must win over env defaults after a restart."""
        service1 = make_service(self.tmp)
        r1 = service1.update_params({"offset_pct": 0.25, "trail_pct": 1.5})
        self.assertTrue(r1["ok"], r1.get("message"))
        r2 = service1.update_order_settings(
            {
                "leverage": 33,
                "margin_mode": "CROSS",
                "margin_per_trade_inr": 250.0,
                "fixed_quantity": "0.5",
            }
        )
        self.assertTrue(r2["ok"], r2.get("message"))

        # simulate a server restart: a brand-new service on the same state file
        service2 = make_service(self.tmp)
        started = service2.start(live=False)
        self.assertTrue(started["ok"], started.get("message"))
        self.addCleanup(service2.stop)
        deadline = time.time() + 5.0
        while time.time() < deadline and not service2.running:
            time.sleep(0.02)
        self.assertTrue(service2.running)

        # the saved engine inputs are applied during bootstrap, so poll until
        # the snapshot reflects them rather than reading too early
        snapshot = None
        while time.time() < deadline:
            snap = service2.snapshot()
            params = (snap.get("bot") or {}).get("params") or {}
            if params.get("offset_pct") == 0.25:
                snapshot = snap
                break
            time.sleep(0.05)
        self.assertIsNotNone(snapshot, "engine params were not restored after restart")
        params = snapshot["bot"]["params"]
        self.assertAlmostEqual(params["offset_pct"], 0.25)
        self.assertAlmostEqual(params["trail_pct"], 1.5)
        order = snapshot["order_settings"]
        self.assertEqual(order["leverage"], 33)
        self.assertEqual(order["margin_mode"], "CROSS")
        self.assertAlmostEqual(order["margin_per_trade_inr"], 250.0)
        self.assertAlmostEqual(order["fixed_quantity"], 0.5)

    def test_update_ladder_settings_applies_and_persists(self):
        service = make_service(self.tmp)
        result = service.update_ladder_settings(
            {
                "enabled": True,
                "step": 250.0,
                "max_gap_enabled": False,
                "max_gap": 500.0,
                "seed_ticks": 5,
            }
        )
        self.assertTrue(result["ok"], result.get("message"))
        self.assertTrue(service.config.ladder_enabled)
        self.assertEqual(service.config.ladder_step, 250.0)
        self.assertFalse(service.config.ladder_max_gap_enabled)
        self.assertEqual(service.config.ladder_max_gap, 500.0)
        self.assertEqual(service.config.ladder_seed_ticks, 5)
        self.assertEqual(service.snapshot()["ladder_settings"]["step"], 250.0)
        from sharkbot.state import StateStore

        saved = StateStore(service.config.state_file).load().ladder_params
        self.assertIsNotNone(saved)
        self.assertEqual(saved["step"], 250.0)

    def test_update_ladder_settings_rejects_bad_values(self):
        service = make_service(self.tmp)
        good = {"enabled": True, "step": 200.0, "max_gap_enabled": True,
                "max_gap": 400.0, "seed_ticks": 3}
        self.assertFalse(service.update_ladder_settings({**good, "step": 0})["ok"])
        self.assertFalse(
            service.update_ladder_settings({**good, "seed_ticks": 0})["ok"]
        )
        self.assertFalse(
            service.update_ladder_settings({**good, "max_gap": -1})["ok"]
        )
        self.assertFalse(
            service.update_ladder_settings({**good, "enabled": "maybe"})["ok"]
        )
        self.assertFalse(service.update_ladder_settings({"step": 200.0})["ok"])
        self.assertEqual(service.config.ladder_step, 200.0)

    def test_update_ladder_settings_recalibrates_the_saved_rung_when_stopped(self):
        service = make_service(self.tmp)
        from sharkbot.state import StateStore

        store = StateStore(service.config.state_file)
        state = store.load()
        state.realised_pnl = 0.0
        state.ladders_rung = 105.71  # stale from an earlier session
        store.save(state)

        result = service.update_ladder_settings({
            "enabled": True, "step": 200.0, "max_gap_enabled": False,
            "max_gap": 0.0, "seed_ticks": 3,
        })
        self.assertTrue(result["ok"], result.get("message"))
        saved = StateStore(service.config.state_file).load()
        self.assertEqual(saved.ladders_rung, 200.0)

    def test_update_ladder_settings_recalibrates_the_live_rung_while_running(self):
        service = make_service(self.tmp)
        self.addCleanup(service.stop)
        self.assertTrue(service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not service.running:
            time.sleep(0.02)
        self.assertTrue(service.running)

        ladder = service.orchestrator.guards.ladder
        ladder.rung = 105.71  # stale level from an earlier step/PnL
        result = service.update_ladder_settings({
            "enabled": True, "step": 200.0, "max_gap_enabled": False,
            "max_gap": 0.0, "seed_ticks": 3,
        })
        self.assertTrue(result["ok"], result.get("message"))
        total = service.snapshot()["bot"]["total_pnl"]
        self.assertAlmostEqual(ladder.rung, total + 200.0, delta=5.0)

    def test_update_round_settings_applies_and_persists(self):
        service = make_service(self.tmp)
        result = service.update_round_settings(
            {
                "enabled": True,
                "mode": "either",
                "seconds": 1800.0,
                "profit": 250.0,
                "pause_seconds": 120.0,
            }
        )
        self.assertTrue(result["ok"], result.get("message"))
        self.assertTrue(service.config.rounds_enabled)
        self.assertEqual(service.config.round_limit_mode, "either")
        self.assertEqual(service.config.round_seconds, 1800.0)
        self.assertEqual(service.config.round_profit_inr, 250.0)
        self.assertEqual(service.config.round_pause_seconds, 120.0)
        self.assertEqual(service.snapshot()["round_settings"]["seconds"], 1800.0)
        from sharkbot.state import StateStore

        saved = StateStore(service.config.state_file).load().round_params
        self.assertIsNotNone(saved)
        self.assertEqual(saved["profit"], 250.0)

    def test_update_round_settings_saves_the_first_start_time(self):
        service = make_service(self.tmp)
        result = service.update_round_settings(
            {
                "enabled": True,
                "mode": "time",
                "seconds": 1800.0,
                "profit": 0.0,
                "pause_seconds": 60.0,
                "start_at": "09:15",
            }
        )
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(result["round_settings"]["start_at"], "09:15:00")
        self.assertEqual(service.config.round_start_at, "09:15:00")
        # and a full round-trip through the state file
        self.assertTrue(make_service(self.tmp).snapshot()["round_settings"]["start_at"])

    def test_update_round_settings_rejects_a_bad_start_time(self):
        service = make_service(self.tmp)
        good = {"enabled": True, "mode": "time", "seconds": 600.0,
                "profit": 0.0, "pause_seconds": 0.0, "start_at": "09:15"}
        for bad in ("25:00", "09:70", "0915", "soon"):
            self.assertFalse(
                service.update_round_settings({**good, "start_at": bad})["ok"], bad
            )
        # blank means "start immediately", which is always allowed
        self.assertTrue(
            service.update_round_settings({**good, "start_at": ""})["ok"]
        )
        self.assertEqual(service.config.round_start_at, "")

    def test_update_round_settings_rejects_bad_values(self):
        service = make_service(self.tmp)
        good = {"enabled": True, "mode": "either", "seconds": 600.0,
                "profit": 100.0, "pause_seconds": 0.0}
        self.assertFalse(service.update_round_settings({**good, "mode": "x"})["ok"])
        self.assertFalse(service.update_round_settings({**good, "seconds": -1})["ok"])
        self.assertFalse(service.update_round_settings({**good, "profit": -1})["ok"])
        self.assertFalse(service.update_round_settings({**good, "pause_seconds": -1})["ok"])
        self.assertFalse(service.update_round_settings({"enabled": True})["ok"])
        self.assertFalse(
            service.update_round_settings(
                {"enabled": True, "mode": "either", "seconds": 0,
                 "profit": 0, "pause_seconds": 0}
            )["ok"]
        )
        self.assertFalse(service.config.rounds_enabled)

    def test_a_saved_round_setting_survives_a_restart(self):
        service1 = make_service(self.tmp)
        self.assertTrue(
            service1.update_round_settings(
                {"enabled": True, "mode": "profit", "seconds": 0.0,
                 "profit": 75.0, "pause_seconds": 60.0}
            )["ok"]
        )
        # a brand-new service on the same state file (a dashboard restart)
        service2 = make_service(self.tmp)
        view = service2.snapshot()["round_settings"]
        self.assertTrue(view["enabled"])
        self.assertEqual(view["mode"], "profit")
        self.assertEqual(view["profit"], 75.0)
        self.assertEqual(view["pause_seconds"], 60.0)

    def test_update_api_settings_applies_and_persists_and_masks(self):
        service = make_service(self.tmp)
        result = service.update_api_settings({"api_key": "new-key-1234", "api_secret": "s3cret"})
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(service.config.api_key, "new-key-1234")
        self.assertEqual(service.config.api_secret, "s3cret")
        # the snapshot never echoes the raw secret
        view = service.snapshot()["api_settings"]
        self.assertTrue(view["configured"])
        self.assertNotIn("new-key-1234", view["api_key"])
        self.assertNotIn("s3cret", view["api_secret"])
        self.assertEqual(view["api_secret"], "•••cret")
        # persisted for the next start
        from sharkbot.state import StateStore

        saved = StateStore(service.config.state_file).load().api_params
        self.assertIsNotNone(saved)
        self.assertEqual(saved["api_key"], "new-key-1234")
        self.assertEqual(saved["api_secret"], "s3cret")

    def test_update_api_settings_partial_edit_keeps_the_other_field(self):
        service = make_service(self.tmp)
        service.update_api_settings({"api_key": "k1", "api_secret": "s1"})
        result = service.update_api_settings({"api_key": "k2"})
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(service.config.api_key, "k2")
        self.assertEqual(service.config.api_secret, "s1")
        saved = StateStore(service.config.state_file).load().api_params
        self.assertEqual(saved, {"api_key": "k2", "api_secret": "s1"})

    def test_update_api_settings_rejects_bad_values(self):
        service = make_service(self.tmp)
        self.assertFalse(service.update_api_settings({})["ok"])
        self.assertFalse(service.update_api_settings({"api_key": ""})["ok"])
        self.assertFalse(service.update_api_settings({"api_secret": ""})["ok"])
        self.assertFalse(service.update_api_settings({"api_key": 123})["ok"])
        self.assertFalse(service.update_api_settings({"api_key": True})["ok"])
        self.assertFalse(service.update_api_settings({"api_key": "k", "bogus": "x"})["ok"])
        # config untouched after a rejected edit
        self.assertEqual(service.config.api_key, "k")
        self.assertEqual(service.config.api_secret, "s")

    def test_saved_api_settings_survive_a_restart(self):
        first = make_service(self.tmp)
        self.assertTrue(
            first.update_api_settings({"api_key": "persist-key", "api_secret": "persist-secret"})["ok"]
        )
        restarted = make_service(self.tmp)
        self.assertEqual(restarted.config.api_key, "persist-key")
        self.assertEqual(restarted.config.api_secret, "persist-secret")
        view = restarted.snapshot()["api_settings"]
        self.assertTrue(view["configured"])
        self.assertNotIn("persist-secret", view["api_secret"])

    def test_corrupt_saved_api_block_is_skipped_not_fatal(self):
        seed = make_service(self.tmp)
        seed.update_api_settings({"api_key": "good", "api_secret": "good-secret"})
        store = StateStore(self.tmp / "state.json")
        state = store.load()
        state.api_params = {"api_key": 123}
        store.save(state)
        restarted = make_service(self.tmp)  # must not raise
        # the corrupt block is skipped, so the env default is kept
        self.assertEqual(restarted.config.api_key, "k")
        self.assertEqual(restarted.config.api_secret, "s")

    def test_clear_api_settings_removes_saved_credentials(self):
        service = make_service(self.tmp)
        self.assertTrue(service.update_api_settings(
            {"api_key": "k1", "api_secret": "s1"}
        )["ok"])
        self.assertTrue(service.config.api_key)

        result = service.clear_api_settings()
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(service.config.api_key, "")
        self.assertEqual(service.config.api_secret, "")
        saved = StateStore(service.config.state_file).load().api_params
        self.assertIsNone(saved)
        self.assertFalse(service.snapshot()["api_settings"]["configured"])

    def test_clear_api_settings_blocks_start_until_readded(self):
        service = make_service(self.tmp)
        service.clear_api_settings()
        result = service.start(live=False)
        self.assertFalse(result["ok"])
        self.assertIn("Config", result["message"])

    def test_update_symbol_settings_applies_and_persists(self):
        service = make_service(self.tmp)
        result = service.update_symbol_settings({"symbol": "btcinr"})
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(service.config.symbol, "BTCINR")
        self.assertEqual(service.snapshot()["symbol_settings"]["symbol"], "BTCINR")
        from sharkbot.state import StateStore
        saved = StateStore(service.config.state_file).load().symbol_params
        self.assertEqual(saved["symbol"], "BTCINR")

    def test_update_symbol_settings_rejects_bad_values(self):
        service = make_service(self.tmp)
        self.assertFalse(service.update_symbol_settings({})["ok"])
        self.assertFalse(service.update_symbol_settings({"symbol": ""})["ok"])
        self.assertFalse(service.update_symbol_settings({"symbol": "sol inr"})["ok"])
        self.assertFalse(service.update_symbol_settings({"symbol": 123})["ok"])
        self.assertFalse(service.update_symbol_settings({"symbol": ["SOLINR"]})["ok"])
        self.assertEqual(service.config.symbol, "SOLINR")

    def test_update_symbol_settings_validates_against_listed_pairs(self):
        service = make_service(self.tmp)
        service._symbols_fetcher = lambda: ["SOLINR", "BTCINR"]
        service.refresh_symbols()
        self.assertFalse(
            service.update_symbol_settings({"symbol": "NOTAPAIR"})["ok"]
        )
        self.assertTrue(service.update_symbol_settings({"symbol": "BTCINR"})["ok"])

    def test_update_symbol_settings_refused_while_running(self):
        service = make_service(self.tmp)
        self.addCleanup(service.stop)
        self.assertTrue(service.start(live=False)["ok"])
        time.sleep(0.15)
        result = service.update_symbol_settings({"symbol": "BTCINR"})
        self.assertFalse(result["ok"])
        self.assertIn("stop the bot", result["message"])

    def test_export_settings_shapes_a_self_contained_document(self):
        service = make_service(self.tmp)
        export = service.export_settings()
        self.assertEqual(export["version"], 1)
        settings = export["settings"]
        self.assertIn("params", settings)
        self.assertIn("order_settings", settings)
        self.assertIn("ladder_settings", settings)
        self.assertAlmostEqual(settings["params"]["offset_pct"], 0.005)
        self.assertEqual(settings["order_settings"]["leverage"], 20)
        self.assertIn("enabled", settings["ladder_settings"])

    def test_import_settings_applies_every_block(self):
        service = make_service(self.tmp)
        doc = {
            "version": 1,
            "settings": {
                "params": {"offset_pct": 0.25, "trail_pct": 1.5},
                "order_settings": {
                    "leverage": 33,
                    "margin_mode": "CROSS",
                    "margin_per_trade_inr": 250.0,
                    "fixed_quantity": "0.5",
                },
                "ladder_settings": {
                    "enabled": True,
                    "step": 250.0,
                    "max_gap_enabled": False,
                    "max_gap": 500.0,
                    "seed_ticks": 5,
                },
            },
        }
        result = service.import_settings(doc)
        self.assertTrue(result["ok"], result.get("message"))
        self.assertEqual(service.config.leverage, 33)
        self.assertEqual(service.config.margin_mode, "CROSS")
        self.assertTrue(service.config.ladder_enabled)
        self.assertEqual(service.config.ladder_step, 250.0)
        from sharkbot.state import StateStore

        saved = StateStore(service.config.state_file).load().engine_params
        self.assertIsNotNone(saved)
        self.assertAlmostEqual(saved["offset_pct"], 0.25)
        self.assertAlmostEqual(saved["trail_pct"], 1.5)

    def test_import_settings_stops_at_the_first_bad_block(self):
        service = make_service(self.tmp)
        doc = {
            "settings": {
                "params": {"offset_pct": 0.25},
                "order_settings": {"leverage": 999},
            }
        }
        result = service.import_settings(doc)
        self.assertFalse(result["ok"])
        self.assertIn("order settings", result["message"])
        # the bad block must not have changed anything
        self.assertEqual(service.config.leverage, 20)
        self.assertEqual(service.config.margin_mode, "ISOLATED")

    def test_import_settings_rejects_non_object(self):
        service = make_service(self.tmp)
        self.assertFalse(service.import_settings([])["ok"])
        self.assertFalse(service.import_settings(None)["ok"])
        self.assertFalse(service.import_settings({"settings": {"params": 42}})["ok"])

    def test_memory_log_handler_keeps_a_bounded_history(self):
        handler = MemoryLogHandler(capacity=3)
        import logging

        logger = logging.getLogger("test.memory.handler")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            for index in range(5):
                logger.info("line %d", index)
        finally:
            logger.removeHandler(handler)
        entries = handler.entries()
        self.assertEqual(len(entries), 3)
        self.assertIn("line 4", entries[-1]["message"])
        self.assertEqual(len(handler.entries(1)), 1)


class UiServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.service = make_service(self.tmp)
        self.addCleanup(self.service.stop)
        self.ui = UiServer(self.service, host="127.0.0.1", port=0)
        self.ui.start_background()
        self.addCleanup(self.ui.shutdown)
        self.base = f"http://127.0.0.1:{self.ui.port}"

    def _get(self, path: str):
        with urllib.request.urlopen(self.base + path, timeout=5) as response:
            return response.status, response.read()

    def _post(self, path: str, payload: dict, *, header: bool):
        body = json.dumps(payload).encode()
        request = urllib.request.Request(self.base + path, data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        if header:
            request.add_header(ACTION_HEADER, "1")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_page_is_served(self):
        status, body = self._get("/")
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertIn("Index Cross", text)
        self.assertIn("/api/state", text)

    def test_state_endpoint_returns_json(self):
        status, body = self._get("/api/state")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("running", payload)
        self.assertIn("config", payload)

    def test_health_endpoint(self):
        status, body = self._get("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

    def test_unknown_route_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._get("/api/nope")
        self.assertEqual(caught.exception.code, 404)

    def test_action_without_the_header_is_refused(self):
        """A cross-site form post must not be able to start the bot."""
        status, payload = self._post("/api/start", {"live": False}, header=False)
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])
        self.assertFalse(self.service.running)

    def test_action_with_the_header_starts_and_stops(self):
        status, payload = self._post("/api/start", {"live": False}, header=True)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload.get("message"))
        deadline = time.time() + 5.0
        while time.time() < deadline and not self.service.running:
            time.sleep(0.02)
        self.assertTrue(self.service.running)

        status, payload = self._post("/api/stop", {}, header=True)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload.get("message"))
        self.assertFalse(self.service.running)

    def test_unknown_action_is_reported(self):
        status, payload = self._post("/api/explode", {}, header=True)
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("unknown action", payload["message"])

    def test_square_off_action_is_accepted(self):
        status, payload = self._post("/api/square-off", {}, header=True)
        self.assertEqual(status, 200)
        self.assertIn("flat", str(payload.get("message", "")).lower())

    def test_order_settings_endpoint_requires_the_header(self):
        body = {"leverage": 30, "margin_mode": "ISOLATED",
                "margin_per_trade_inr": 200.0, "fixed_quantity": ""}
        status, payload = self._post("/api/order-settings", body, header=False)
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])

    def test_ladder_settings_endpoint_requires_the_header(self):
        body = {"enabled": True, "step": 200.0, "max_gap_enabled": True,
                "max_gap": 400.0, "seed_ticks": 3}
        status, payload = self._post("/api/ladder-settings", body, header=False)
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])

    def test_ladder_settings_endpoint_updates(self):
        body = {"enabled": True, "step": 250.0, "max_gap_enabled": True,
                "max_gap": 500.0, "seed_ticks": 3}
        status, payload = self._post("/api/ladder-settings", body, header=True)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload.get("message"))
        self.assertEqual(payload["ladder_settings"]["step"], 250.0)
        self.assertEqual(self.service.config.ladder_step, 250.0)

    def test_round_settings_endpoint_requires_the_header(self):
        body = {"enabled": True, "mode": "either", "seconds": 600.0,
                "profit": 100.0, "pause_seconds": 0.0}
        status, payload = self._post("/api/round-settings", body, header=False)
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])

    def test_round_settings_endpoint_updates(self):
        body = {"enabled": True, "mode": "time", "seconds": 900.0,
                "profit": 0.0, "pause_seconds": 60.0}
        status, payload = self._post("/api/round-settings", body, header=True)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload.get("message"))
        self.assertEqual(payload["round_settings"]["seconds"], 900.0)
        self.assertEqual(self.service.config.round_seconds, 900.0)

    def test_order_settings_endpoint_updates(self):
        body = {"leverage": 30, "margin_mode": "ISOLATED",
                "margin_per_trade_inr": 200.0, "fixed_quantity": ""}
        status, payload = self._post("/api/order-settings", body, header=True)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload.get("message"))
        self.assertEqual(payload["order_settings"]["leverage"], 30)
        self.assertEqual(self.service.config.leverage, 30)

    def test_symbol_settings_endpoint_requires_the_header(self):
        body = {"symbol": "BTCINR"}
        status, payload = self._post("/api/symbol-settings", body, header=False)
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])

    def test_symbol_settings_endpoint_updates(self):
        body = {"symbol": "BTCINR"}
        status, payload = self._post("/api/symbol-settings", body, header=True)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload.get("message"))
        self.assertEqual(payload["symbol_settings"]["symbol"], "BTCINR")
        self.assertEqual(self.service.config.symbol, "BTCINR")

    def test_symbol_settings_endpoint_rejects_non_dict_symbol_settings(self):
        status, payload = self._post(
            "/api/symbol-settings", {"symbol_settings": "BTCINR"}, header=True
        )
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["ok"])
        self.assertIn("must be an object", payload["message"])

    def test_export_endpoint_returns_current_settings(self):
        status, body = self._get("/api/settings/export")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("version", payload)
        settings = payload["settings"]
        self.assertIn("params", settings)
        self.assertIn("order_settings", settings)
        self.assertIn("ladder_settings", settings)

    def test_import_endpoint_requires_the_header(self):
        doc = {"settings": {"params": {"offset_pct": 0.25}}}
        status, payload = self._post("/api/import", doc, header=False)
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])

    def test_import_endpoint_applies_settings(self):
        doc = {
            "settings": {
                "order_settings": {
                    "leverage": 30,
                    "margin_mode": "ISOLATED",
                    "margin_per_trade_inr": 200.0,
                    "fixed_quantity": "",
                },
            }
        }
        status, payload = self._post("/api/import", doc, header=True)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload.get("message"))
        self.assertEqual(self.service.config.leverage, 30)


class OrchestratorControlTests(unittest.TestCase):
    """The UI drives these three hooks, so they get their own checks."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def build(self):
        config = make_config(self.tmp)
        client = FakeClient()
        broker = PaperBroker(
            client,
            symbol="SOLINR",
            margin_asset="INR",
            leverage=20,
            margin_per_trade=100.0,
            fixed_quantity=1.0,
            rules=RULES,
            starting_balance=10_000.0,
        )
        from sharkbot.state import StateStore

        orchestrator = Orchestrator(
            config,
            client=client,
            broker=broker,
            feed=None,
            engine=None,
            guards=make_guards(),
            store=StateStore(config.state_file),
            sleep=lambda _s: None,
            log=lambda _m: None,
        )
        return orchestrator, broker

    def test_snapshot_is_readable_without_a_broker_call(self):
        orchestrator, _ = self.build()
        view = orchestrator.snapshot()
        self.assertEqual(view["symbol"], "SOLINR")
        self.assertIn("engine", view)
        self.assertIn("guards", view)
        self.assertIsNone(view["position"])

    def test_request_stop_is_visible(self):
        orchestrator, _ = self.build()
        self.assertFalse(orchestrator.stop_requested)
        orchestrator.request_stop()
        self.assertTrue(orchestrator.stop_requested)
        self.assertFalse(orchestrator.snapshot()["running"])

    def test_square_off_is_queued_not_performed_on_the_ui_thread(self):
        orchestrator, broker = self.build()
        orchestrator.request_square_off()
        # nothing has happened yet: the flag is picked up by the bot's own loop
        self.assertIsNone(broker.open_position())

    def test_position_view_computes_unrealised_pnl(self):
        orchestrator, broker = self.build()
        broker.open("LONG", 1000.0)
        orchestrator._cache_position(broker.open_position())  # noqa: SLF001
        orchestrator._mark(1010.0)  # noqa: SLF001
        view = orchestrator.snapshot()["position"]
        self.assertIsNotNone(view)
        self.assertEqual(view["side"], "LONG")
        self.assertAlmostEqual(view["unrealised_pnl"], 10.0, places=6)

    def test_short_position_pnl_moves_the_other_way(self):
        orchestrator, broker = self.build()
        broker.open("SHORT", 1000.0)
        orchestrator._cache_position(broker.open_position())  # noqa: SLF001
        orchestrator._mark(990.0)  # noqa: SLF001
        view = orchestrator.snapshot()["position"]
        self.assertAlmostEqual(view["unrealised_pnl"], 10.0, places=6)


class ChartRouteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.service = make_service(self.tmp)
        self.addCleanup(self.service.stop)
        self.ui = UiServer(self.service, host="127.0.0.1", port=0)
        self.ui.start_background()
        self.addCleanup(self.ui.shutdown)
        self.base = f"http://127.0.0.1:{self.ui.port}"

    def test_state_carries_bounded_chart_when_window_requested(self):
        self.assertTrue(self.service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not self.service.running:
            time.sleep(0.02)
        time.sleep(1.2)  # let a few cycles record ticks
        with urllib.request.urlopen(
            self.base + "/api/state?chart_window=300", timeout=5
        ) as response:
            state = json.loads(response.read())
        chart = state["bot"]["chart"]
        self.assertIsInstance(chart, list)
        self.assertTrue(chart)
        self.assertLessEqual(len(chart), 600)
        for key in ("t", "price", "above", "baseline", "below"):
            self.assertIn(key, chart[0])

    def test_state_without_window_param_omits_chart(self):
        self.assertTrue(self.service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not self.service.running:
            time.sleep(0.02)
        with urllib.request.urlopen(self.base + "/api/state", timeout=5) as response:
            state = json.loads(response.read())
        self.assertIsNotNone(state["bot"])
        self.assertNotIn("chart", state["bot"])

    def test_state_rejects_garbage_window_gracefully(self):
        self.assertTrue(self.service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not self.service.running:
            time.sleep(0.02)
        with urllib.request.urlopen(
            self.base + "/api/state?chart_window=abc", timeout=5
        ) as response:
            state = json.loads(response.read())
        self.assertNotIn("chart", state["bot"])

    def test_page_has_timeframe_and_style_controls(self):
        with urllib.request.urlopen(self.base + "/", timeout=5) as response:
            html = response.read().decode()
        for tf in ("1m", "5m", "15m", "30m", "1h", "All"):
            self.assertIn(f'data-chart-timeframe="{tf}"', html)
        self.assertIn('data-chart-style="line"', html)
        self.assertIn('data-chart-style="candles"', html)
        self.assertIn("chartTimeframe", html)
        self.assertIn("chartStyle", html)

    def test_state_accepts_chart_offset_s(self):
        self.assertTrue(self.service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not self.service.running:
            time.sleep(0.02)
        time.sleep(1.2)
        with urllib.request.urlopen(
            self.base + "/api/state?chart_window=300&chart_offset_s=15", timeout=5
        ) as response:
            state = json.loads(response.read())
        chart = state["bot"]["chart"]
        self.assertIsInstance(chart, list)
        self.assertLessEqual(len(chart), 600)

    def test_page_has_chart_history_navigation_controls(self):
        with urllib.request.urlopen(self.base + "/", timeout=5) as response:
            html = response.read().decode()
        self.assertIn('id="btnChartOlder"', html)
        self.assertIn('id="btnChartNewer"', html)
        self.assertIn('id="btnChartLive"', html)
        self.assertIn("chartEndMs", html)

    def test_state_accepts_absolute_chart_end_and_earliest(self):
        self.assertTrue(self.service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not self.service.running:
            time.sleep(0.02)
        time.sleep(1.2)
        now = time.time()
        with urllib.request.urlopen(
            self.base + "/api/state?chart_window=300&chart_end=" + str(now),
            timeout=5,
        ) as response:
            state = json.loads(response.read())
        chart = state["bot"]["chart"]
        self.assertIsInstance(chart, list)
        self.assertTrue(chart)
        self.assertLessEqual(len(chart), 600)
        # the returned window must actually be anchored at chart_end
        self.assertLessEqual(chart[0]["t"], now)
        self.assertGreaterEqual(chart[0]["t"], now - 300)
        self.assertLessEqual(chart[-1]["t"], now)
        # earliest cannot be newer than the first window point
        self.assertLessEqual(state["bot"]["chart_earliest"], chart[0]["t"])

    def test_state_caps_huge_query_values(self):
        self.assertTrue(self.service.start(live=False)["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not self.service.running:
            time.sleep(0.02)
        with urllib.request.urlopen(
            self.base + "/api/state?chart_window=99999999&chart_offset_s=99999999",
            timeout=5,
        ) as response:
            state = json.loads(response.read())
        self.assertIsInstance(state["bot"]["chart"], list)
        self.assertLessEqual(len(state["bot"]["chart"]), 600)


if __name__ == "__main__":
    unittest.main()
