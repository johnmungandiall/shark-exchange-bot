"""Strategy inputs: validation, live application, persistence and the API.

The user asked that the breakout distance and trailing values be editable from
the dashboard, so the checks here cover the whole path: the validator itself,
the orchestrator applying it to a live engine, the value surviving a restart,
and the HTTP action that the page's Apply button calls.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sharkbot.engine import EngineParams, Side
from sharkbot.orchestrator import Orchestrator
from sharkbot.paper import PaperBroker
from sharkbot.service import BotService
from sharkbot.state import StateStore
from sharkbot.tunables import (
    TUNABLES,
    apply_tunables,
    describe_params,
    params_dict,
    tunables_view,
)
from sharkbot.ui import ACTION_HEADER, UiServer

from tests.test_service_ui import RULES, FakeClient, make_config, make_guards

EDITABLE = {spec.name for spec in TUNABLES}


class TunableValidationTests(unittest.TestCase):
    def base(self) -> EngineParams:
        return EngineParams(offset_pct=0.005, trail_pct=0.05, bottom_trail_pct=0.05, seed_ticks=1)

    def test_the_breakout_and_trailing_inputs_are_editable(self):
        self.assertIn("offset_pct", EDITABLE)
        self.assertIn("trail_pct", EDITABLE)

    def test_valid_update_returns_a_new_object(self):
        base = self.base()
        updated = apply_tunables(base, {"offset_pct": 0.25, "trail_pct": 1.5})
        self.assertIsNot(updated, base)
        self.assertAlmostEqual(updated.offset_pct, 0.25)
        self.assertAlmostEqual(updated.trail_pct, 1.5)
        # the caller's object is untouched: a rejected/partial edit can never
        # leave the live engine half-changed
        self.assertAlmostEqual(base.offset_pct, 0.005)
        self.assertAlmostEqual(base.trail_pct, 0.05)

    def test_strings_from_a_form_are_accepted(self):
        updated = apply_tunables(self.base(), {"offset_pct": " 0.75 ", "trail_pct": "2"})
        self.assertAlmostEqual(updated.offset_pct, 0.75)
        self.assertAlmostEqual(updated.trail_pct, 2.0)

    def test_integers_are_accepted(self):
        updated = apply_tunables(self.base(), {"offset_pct": 1, "trail_pct": 0})
        self.assertEqual(updated.offset_pct, 1.0)
        self.assertEqual(updated.trail_pct, 0.0)

    def test_trailing_may_be_zero_but_breakout_may_not(self):
        zero_trail = apply_tunables(self.base(), {"trail_pct": 0})
        self.assertEqual(zero_trail.trail_pct, 0.0)
        with self.assertRaises(ValueError):
            apply_tunables(self.base(), {"offset_pct": 0})

    def test_negative_values_are_refused(self):
        with self.assertRaises(ValueError):
            apply_tunables(self.base(), {"offset_pct": -1})
        with self.assertRaises(ValueError):
            apply_tunables(self.base(), {"trail_pct": -0.5})

    def test_non_numbers_are_refused(self):
        for bad in ("abc", "", "  ", None, {}, []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                apply_tunables(self.base(), {"offset_pct": bad})

    def test_non_finite_numbers_are_refused(self):
        for bad in ("nan", "inf", "-inf", float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                apply_tunables(self.base(), {"offset_pct": bad})

    def test_a_boolean_is_not_a_price_percentage(self):
        with self.assertRaises(ValueError):
            apply_tunables(self.base(), {"offset_pct": True})

    def test_values_beyond_the_allowed_range_are_refused(self):
        with self.assertRaises(ValueError):
            apply_tunables(self.base(), {"offset_pct": 5000})
        with self.assertRaises(ValueError):
            apply_tunables(self.base(), {"offset_pct": 0.0000001})

    def test_seed_ticks_must_be_a_whole_number(self):
        with self.assertRaises(ValueError):
            apply_tunables(self.base(), {"seed_ticks": 2.5})
        updated = apply_tunables(self.base(), {"seed_ticks": 3})
        self.assertEqual(updated.seed_ticks, 3)
        self.assertIsInstance(updated.seed_ticks, int)

    def test_unknown_names_are_refused_with_the_editable_list(self):
        with self.assertRaises(ValueError) as caught:
            apply_tunables(self.base(), {"not_a_param": 1})
        message = str(caught.exception)
        self.assertIn("not_a_param", message)
        self.assertIn("offset_pct", message)

    def test_an_empty_update_is_refused(self):
        with self.assertRaises(ValueError):
            apply_tunables(self.base(), {})
        with self.assertRaises(ValueError):
            apply_tunables(self.base(), "offset_pct=1")

    def test_the_descriptor_carries_bounds_for_the_page(self):
        view = {item["name"]: item for item in tunables_view()}
        self.assertIn("offset_pct", view)
        self.assertIn("trail_pct", view)
        offset = view["offset_pct"]
        for key in ("label", "unit", "min", "max", "step", "help"):
            self.assertIn(key, offset)
        self.assertGreater(offset["max"], offset["min"])

    def test_params_dict_reports_only_editable_values(self):
        values = params_dict(self.base())
        self.assertEqual(set(values), EDITABLE)

    def test_describe_mentions_the_effective_trailing_distance(self):
        text = describe_params(EngineParams(offset_pct=0.5, trail_pct=1.5))
        self.assertIn("2", text)  # 0.5 + 1.5
        self.assertIn("breakout", text)


class OrchestratorParamsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def build(self, config=None) -> tuple[Orchestrator, PaperBroker]:
        config = config or make_config(self.tmp)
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
        orchestrator = Orchestrator(
            config,
            client=client,
            broker=broker,
            feed=None,
            guards=make_guards(),
            store=StateStore(config.state_file),
            sleep=lambda _s: None,
            log=lambda _m: None,
        )
        return orchestrator, broker

    def test_update_params_changes_the_live_engine(self):
        orchestrator, _ = self.build()
        before = orchestrator.engine.params.offset_pct
        self.assertNotAlmostEqual(before, 0.42)

        applied = orchestrator.update_params({"offset_pct": 0.42, "trail_pct": 0.9})

        self.assertAlmostEqual(orchestrator.engine.params.offset_pct, 0.42)
        self.assertAlmostEqual(orchestrator.engine.params.trail_pct, 0.9)
        self.assertAlmostEqual(applied["offset_pct"], 0.42)

    def test_the_new_breakout_distance_moves_the_entry_levels(self):
        orchestrator, _ = self.build()
        orchestrator.engine.seed(1000.0)
        orchestrator.update_params({"offset_pct": 1.0})
        self.assertAlmostEqual(orchestrator.engine.above, 1010.0, places=6)
        self.assertAlmostEqual(orchestrator.engine.below, 990.0, places=6)

    def test_the_new_trailing_distance_changes_the_trail(self):
        orchestrator, _ = self.build()
        engine = orchestrator.engine
        orchestrator.update_params({"offset_pct": 0.5, "trail_pct": 2.0})
        engine.seed(1000.0, side=Side.CALL, price=1000.0)
        engine.on_tick(1100.0, 1.0)  # the line should follow the new high
        # distance = offset + trail = 2.5% -> 1100 * (1 - 0.025)
        self.assertAlmostEqual(engine.baseline, 1072.5, places=6)

    def test_a_rejected_value_leaves_the_engine_untouched(self):
        orchestrator, _ = self.build()
        good = orchestrator.engine.params
        with self.assertRaises(ValueError):
            orchestrator.update_params({"offset_pct": -5})
        self.assertIs(orchestrator.engine.params, good)
        self.assertAlmostEqual(orchestrator.engine.params.offset_pct, 0.005)

    def test_the_update_is_persisted_for_the_next_start(self):
        orchestrator, _ = self.build()
        orchestrator.update_params({"offset_pct": 0.33, "trail_pct": 1.25})

        saved = StateStore(orchestrator.config.state_file).load()
        self.assertIsNotNone(saved.engine_params)
        self.assertAlmostEqual(saved.engine_params["offset_pct"], 0.33)

    def test_bootstrap_restores_the_saved_inputs(self):
        config = make_config(self.tmp)
        store = StateStore(config.state_file)
        from sharkbot.state import BotState

        state = BotState()
        state.engine_params = {"offset_pct": 0.75, "trail_pct": 3.0, "seed_ticks": 2}
        store.save(state)

        orchestrator, _ = self.build(config)
        orchestrator.bootstrap()

        self.assertAlmostEqual(orchestrator.engine.params.offset_pct, 0.75)
        self.assertAlmostEqual(orchestrator.engine.params.trail_pct, 3.0)
        self.assertEqual(orchestrator.engine.params.seed_ticks, 2)

    def test_corrupt_saved_inputs_fall_back_to_the_configured_ones(self):
        config = make_config(self.tmp)
        store = StateStore(config.state_file)
        from sharkbot.state import BotState

        state = BotState()
        state.engine_params = {"offset_pct": "rubbish"}
        store.save(state)

        orchestrator, _ = self.build(config)
        orchestrator.bootstrap()  # must not raise

        self.assertAlmostEqual(orchestrator.engine.params.offset_pct, 0.005)

    def test_snapshot_exposes_the_current_inputs(self):
        orchestrator, _ = self.build()
        snapshot = orchestrator.snapshot()
        self.assertIn("params", snapshot)
        self.assertIn("offset_pct", snapshot["params"])
        self.assertIn("trail_pct", snapshot["params"])


class ServiceParamsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def service(self) -> BotService:
        from tests.test_service_ui import make_service

        return make_service(self.tmp)

    def test_update_params_before_the_first_start_is_saved(self):
        service = self.service()
        result = service.update_params({"offset_pct": 0.6, "trail_pct": 0.4})
        self.assertTrue(result["ok"], result.get("message"))
        self.assertAlmostEqual(result["params"]["offset_pct"], 0.6)

        saved = StateStore(service.config.state_file).load()
        self.assertAlmostEqual(saved.engine_params["offset_pct"], 0.6)

    def test_update_params_reports_a_bad_value_instead_of_raising(self):
        service = self.service()
        result = service.update_params({"offset_pct": "abc"})
        self.assertFalse(result["ok"])
        self.assertIn("number", result["message"])

    def test_update_params_applies_to_a_running_bot(self):
        service = self.service()
        self.addCleanup(service.stop)
        self.assertTrue(service.start(live=False)["ok"])
        time.sleep(0.2)

        result = service.update_params({"offset_pct": 0.9})
        self.assertTrue(result["ok"], result.get("message"))
        self.assertAlmostEqual(service.orchestrator.engine.params.offset_pct, 0.9)

        snapshot = service.snapshot()
        self.assertAlmostEqual(snapshot["bot"]["params"]["offset_pct"], 0.9)

    def test_snapshot_always_carries_the_descriptor(self):
        service = self.service()
        snapshot = service.snapshot()
        names = {item["name"] for item in snapshot["tunables"]}
        self.assertIn("offset_pct", names)
        self.assertIn("trail_pct", names)
        self.assertIn("offset_pct", snapshot["params"])


class UiParamsEndpointTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        from tests.test_service_ui import make_service

        self.service = make_service(self.tmp)
        self.addCleanup(self.service.stop)
        self.ui = UiServer(self.service, host="127.0.0.1", port=0)
        self.ui.start_background()
        self.addCleanup(self.ui.shutdown)
        self.base = f"http://127.0.0.1:{self.ui.port}"

    def post(self, payload: dict, *, header: bool = True):
        body = json.dumps(payload).encode()
        request = urllib.request.Request(self.base + "/api/params", data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        if header:
            request.add_header(ACTION_HEADER, "1")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_state_exposes_inputs_and_bounds(self):
        with urllib.request.urlopen(self.base + "/api/state", timeout=5) as response:
            payload = json.loads(response.read())
        self.assertIn("tunables", payload)
        self.assertIn("params", payload)
        self.assertIn("offset_pct", payload["params"])

    def test_posting_values_applies_them(self):
        status, payload = self.post({"offset_pct": 0.55, "trail_pct": 1.1})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload.get("message"))
        self.assertAlmostEqual(self.service.config.engine.offset_pct, 0.55)

    def test_values_may_arrive_nested_under_params(self):
        status, payload = self.post({"params": {"offset_pct": 0.6}})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload.get("message"))

    def test_an_invalid_value_is_a_clear_refusal(self):
        status, payload = self.post({"offset_pct": -2})
        self.assertEqual(status, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("Breakout distance", payload["message"])

    def test_the_action_needs_the_dashboard_header(self):
        status, payload = self.post({"offset_pct": 1.0}, header=False)
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])
        self.assertAlmostEqual(self.service.config.engine.offset_pct, 0.005)

    def test_the_page_has_the_input_panel(self):
        with urllib.request.urlopen(self.base + "/", timeout=5) as response:
            html = response.read().decode()
        self.assertIn("Strategy inputs", html)
        self.assertIn("btnApplyParams", html)
        # the page posts through act("params", …), which builds "/api/params"
        self.assertIn('act("params"', html)


if __name__ == "__main__":
    unittest.main()
