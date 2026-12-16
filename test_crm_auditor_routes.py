"""Regression checks for the isolated auditor route bundle."""

import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

from crm_ad_sources import collect_ad_sources
from crm_auditor_routes import _PROFILE, _TOKEN_REF, compile_routes, publish_build
from crm_leads import CRMError
from crm_metrika_discover import _state_json, discover
from phase1_routing import Registry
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
        self.assertEqual(registry["scopes"]["verified-101-202-1"]["counters"], {"counter-202": [203]})
        self.assertEqual(registry["scopes"]["verified-101-303-1"]["counters"], {"counter-303": []})
        self.assertEqual(len(registry["profiles"][_PROFILE]), 3)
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
        outcome = outcomes[self.key]
        self.assertEqual(outcome["status"], "partial")
        self.assertEqual(outcome["reasons"]["no_visits"], 1)
        self.assertEqual(registry["landings"]["verified-101-303-1"]["entry_pages"],
                         [{"domain": "one.example.test", "path": "/landing"}])
        self.assertEqual(len(config["campaigns"][0]["metrika_routes"]), 2)

    def test_goal_requires_observed_id_and_approved_role(self):
        with self.assertRaises(CRMError):
            compile_routes(self.raw, fixture_config(), self.rows, self.report, self.start, self.end,
                           {"202": {"999": "business_conversion"}})
        registry, _, outcomes = compile_routes(
            self.raw, fixture_config(), self.rows, self.report, self.start, self.end, {},
        )
        self.assertEqual(outcomes[self.key]["status"], "goal_list_unavailable")
        self.assertEqual(registry["scopes"]["verified-101-202-1"]["counters"], {"counter-202": []})
        self.assertEqual(registry["scopes"]["verified-101-303-1"]["counters"], {"counter-303": []})

    def test_missing_visits_with_exact_counter_tag_can_authorize_page(self):
        self.report["findings"][0]["evidence"][0].update(visits=False, tag="found")
        self.report["findings"][0]["evidence"][1].update(visits=False, tag="not_seen_in_html")
        self.report["findings"][1]["evidence"][1]["visits"] = None
        registry, _, outcomes = compile_routes(
            self.raw, fixture_config(), self.rows, self.report, self.start, self.end, {},
        )
        outcome = outcomes[self.key]
        self.assertEqual(outcome["reasons"], {
            "no_visits": 1, "possible_mapping_mismatch": 1, "observed_visits": 1, "incomplete_data": 1,
        })
        self.assertEqual(outcome["pairs"][0]["authorization_basis"], "corroborated_settings")
        self.assertEqual(len(registry["landings"]["verified-101-202-1"]["entry_pages"]), 2)
        self.assertNotIn("verified-101-303-1", registry["scopes"])

    def test_short_period_requires_a_saved_campaign_start(self):
        self.report["findings"][0]["evidence"][0].update(visits=False, tag="found")
        _, _, outcomes = compile_routes(
            self.raw, fixture_config(), self.rows, self.report, self.start, self.end, {},
            campaign_starts={("demo-cab", 101): date(2026, 12, 12)},
        )
        self.assertEqual(outcomes[self.key]["observable_days"], 0)
        self.assertEqual(outcomes[self.key]["reasons"]["insufficient_observation_period"], 1)
        self.assertEqual(outcomes[self.key]["pairs"][0]["authorization_basis"], "corroborated_settings")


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


class AuditorPartialCoverageTest(unittest.IsolatedAsyncioTestCase):
    async def test_metrika_range_and_partial_failure_do_not_drop_direct_or_confirmed_links(self):
        env = settings()
        direct = replace(env.registry.scopes["demo-cab"], valid_from=date(2026, 11, 1))
        good = replace(direct, valid_from=date(2026, 12, 2))
        bad = replace(good)
        registry = Registry({"demo-cab": direct, "good": good, "bad": bad})
        config = fixture_config()
        item = config["campaigns"][0]
        item.pop("metrika_scope")
        item.pop("metrika_timezone")
        item["metrika_routes"] = [{"scope": "good", "timezone": "Europe/Moscow"},
                                   {"scope": "bad", "timezone": "Europe/Moscow"}]
        item["metrika_coverage"] = {"status": "ready", "reasons": {"observed_visits": 1}}
        selected = {("demo-cab", "101"): "ON", ("demo-cab", "102"): "ON"}
        spend = {("demo-cab", "101"): {"amount": "10", "currency": "RUB", "vat": "included"}}

        async def visits(scope, item, *_args, by_roistat, **_kwargs):
            if scope is bad:
                raise TimeoutError
            if scope is good and not by_roistat:
                return [("lead-seen", ("demo-cab", item["campaign_id"], "201"), {"client_id"}, ("example.test", "/landing"))]
            return []

        with patch("crm_ad_sources._campaign_states", new=AsyncMock(return_value=selected)), \
                patch("crm_ad_sources._campaign_costs", new=AsyncMock(return_value=spend)), \
                patch("crm_ad_sources._visit_evidence", side_effect=visits):
            sources = await collect_ad_sources(
                config, registry, {}, project="demo", start=date(2026, 12, 1), end=date(2026, 12, 4), zone=None,
            )
        self.assertEqual(sources.selection_status, "verified")
        self.assertEqual(sources.spend, spend)
        self.assertEqual(sources.status["direct_spend"], "incomplete")
        self.assertEqual(sources.status["metrika"], "incomplete")
        self.assertEqual(sources.evidence["lead-seen"][("demo-cab", "101", "201")], {"client_id"})
        self.assertEqual(sources.metrika_coverage[("demo-cab", "101")]["reasons"]["route_request_failed"], 1)
        self.assertEqual(sources.metrika_coverage[("demo-cab", "101")]["reasons"]["period_not_fully_covered"], 2)

    async def test_empty_direct_report_does_not_create_zero_spend(self):
        from crm_ad_sources import _campaign_costs

        scope = settings().registry.scopes["demo-cab"]
        with patch("crm_ad_sources._direct_report", new=AsyncMock(return_value="Date\tCampaignId\tCost\n")):
            result = await _campaign_costs(scope, fixture_config()["campaigns"], date(2026, 12, 1),
                                           date(2026, 12, 4), None)
        self.assertEqual(result, {})
