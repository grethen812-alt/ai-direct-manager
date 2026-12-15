"""Regression checks for the isolated auditor route bundle."""

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

from crm_auditor_routes import _PROFILE, _TOKEN_REF, compile_routes, publish_build
from crm_leads import CRMError
from crm_metrika_discover import _state_json, discover
from test_crm_sheets import fixture_config, settings


class AuditorRoutesTest(unittest.TestCase):
    def setUp(self):
        self.start, self.end = date(2026, 12, 1), date(2026, 12, 10)
        self.raw = {"version": 1, "accounts": {"demo-cab": {"client_id": 501, "token_env": "YD_PHASE1_SECRET_DIRECT"}},
                    "profiles": {"auditor-direct-next": ["demo-cab"]},
                    "scopes": {"demo-cab": {"account": "demo-cab", "campaign_ids": [101, 102],
                                            "valid_from": "2026-01-01", "counters": {}}}}
        self.key = ("demo", "demo-cab", 101)
        self.pages = [("one.example.test", "/landing"), ("two.example.test", "/keep")]
        self.rows = [(self.key, [202, 303], self.pages, 0)]
        self.report = {"findings": [
            {"product": "demo", "account": "demo-cab", "campaign_id": 101, "domain": domain, "path": path,
             "evidence": [{"counter_id": 202, "visits": True}, {"counter_id": 303, "visits": True}]}
            for domain, path in self.pages
        ], "access": {str(counter): {"time_zone_name": "Europe/Moscow", "goals": [{"id": counter + 1}]}
                      for counter in (202, 303)}}

    def test_isolated_profile_checked_by_existing_registry_and_config(self):
        approvals = {"202": {"203": "business_conversion"}, "303": {"304": "exclude"}}
        registry, config, outcomes = compile_routes(
            self.raw, fixture_config(), self.rows, self.report, self.start, self.end, approvals,
        )
        self.assertEqual(self.raw["scopes"]["demo-cab"]["counters"], {})
        self.assertEqual(registry["scopes"]["verified-101"]["counters"],
                         {"counter-202": [203], "counter-303": []})
        self.assertEqual(len(registry["profiles"][_PROFILE]), 2)
        self.assertEqual(outcomes[self.key]["status"], "ready")
        self.assertNotIn("metrika_scope", config["campaigns"][1])
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            output = publish_build(home, home, registry, config, [], {
                "YD_PHASE1_SECRET_DIRECT": "fixture-direct", _TOKEN_REF: "fixture-metrika",
            }, outcomes, approvals, self.start, self.end)
            self.assertTrue(output.is_dir())
            self.assertNotIn("fixture-metrika", (output / "launch.env").read_text())
            self.assertEqual(_state_json(output / "goal-approvals.json"), approvals)
            self.assertEqual(_state_json(output / "coverage.json")["aggregation"], "separate_per_counter")

    def test_incomplete_pairs_cannot_expand_the_scope(self):
        self.report["findings"][1]["evidence"][1]["visits"] = False
        registry, config, outcomes = compile_routes(
            self.raw, fixture_config(), self.rows, self.report, self.start, self.end, {},
        )
        self.assertEqual(outcomes[self.key]["status"], "no_complete_visit_evidence")
        self.assertEqual(registry["counters"], {})
        self.assertNotIn("metrika_scope", config["campaigns"][0])

    def test_goal_requires_observed_id_and_approved_role(self):
        with self.assertRaises(CRMError):
            compile_routes(self.raw, fixture_config(), self.rows, self.report, self.start, self.end,
                           {"202": {"999": "business_conversion"}})
        registry, _, outcomes = compile_routes(
            self.raw, fixture_config(), self.rows, self.report, self.start, self.end, {},
        )
        self.assertEqual(outcomes[self.key]["status"], "goal_list_unavailable")
        self.assertEqual(registry["scopes"]["verified-101"]["counters"], {"counter-202": [], "counter-303": []})


class AuditorRouteCollectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_saved_candidate_is_reused_and_only_new_active_campaign_is_collected(self):
        day = date(2026, 12, 4)
        kept = {"account": "demo-cab", "campaign_id": 101, "state": "ON", "counter_ids": [202],
                "entry_pages": [{"domain": "example.test", "path": "/landing"}],
                "unresolved_destinations": 0, "observed_at": "2026-12-03T00:00:00+00:00"}
        states = {("demo-cab", "101"): "ON", ("demo-cab", "102"): "ON"}
        with tempfile.TemporaryDirectory() as root, patch("crm_metrika_discover._campaign_states",
                                                          new=AsyncMock(return_value=states)) as campaign_states, \
                patch("crm_metrika_discover.discovery_for_scope",
                      new=AsyncMock(return_value=[{**kept, "campaign_id": 102}])) as scan:
            report = await discover(settings(), day, mode="active",
                                    checkpoint=Path(root) / "checkpoint.json", prior_rows=[kept])
        self.assertEqual(report["state"], "review_required")
        self.assertEqual([row["campaign_id"] for row in scan.await_args.args[1]], ["102"])
        self.assertEqual(campaign_states.await_count, 1)
        self.assertEqual(report["candidates"]["demo"][0]["observed_at"], kept["observed_at"])
