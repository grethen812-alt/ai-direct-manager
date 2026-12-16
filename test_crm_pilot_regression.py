"""Public synthetic equivalent of the accepted two-counter pilot."""

import unittest
from datetime import date

from crm_auditor_routes import compile_routes
from crm_context_reports import offline_registry, rows_for_product
from crm_control_month import historical_candidates
from crm_audit_periods import Period
from phase1_routing import RequestDenied
from test_crm_sheets import fixture_config


class PilotRegressionTest(unittest.TestCase):
    def setUp(self):
        self.period = Period(date(2026, 3, 1), date(2026, 3, 31))
        self.config = fixture_config()
        self.config["campaigns"].append(
            {"project": "other", "account": "other-cab", "campaign_id": "301", "ad_ids": [], "currency": "RUB"}
        )
        self.key = ("demo", "demo-cab", 101)
        self.other = ("other", "other-cab", 301)
        self.policy = {"current": {"demo": [202, 203], "other": [202]},
                       "account_counters": {}, "historical": [], "excluded": []}
        self.access = {str(counter): {"status": "available", "time_zone_name": "Europe/Moscow", "goals": []}
                       for counter in (202, 203)}
        self.raw = {
            "version": 1,
            "accounts": {"demo-cab": {"client_id": 501, "token_env": "YD_PHASE1_SECRET_DIRECT"},
                         "other-cab": {"client_id": 502, "token_env": "YD_PHASE1_SECRET_OTHER"}},
            "scopes": {"demo-cab": {"account": "demo-cab", "campaign_ids": [101, 102],
                                    "valid_from": "2026-01-01", "counters": {}},
                       "other-cab": {"account": "other-cab", "campaign_ids": [301],
                                     "valid_from": "2026-01-01", "counters": {}}},
            "profiles": {"auditor-direct-next": ["demo-cab", "other-cab"]},
        }

    def run_pilot(self, secondary_visits):
        discovered = {
            ("demo", "demo-cab", 101): [
                {"campaign_id": 101, "account": "demo-cab", "state": "ARCHIVED", "counter_ids": [202, 203],
                 "entry_pages": [{"domain": "example.test", "path": "/pilot"}], "unresolved_destinations": 0}
            ],
            ("other", "other-cab", 301): [
                {"campaign_id": 301, "account": "other-cab", "state": "ON", "counter_ids": [202],
                 "entry_pages": [{"domain": "example.test", "path": "/neighbor"}], "unresolved_destinations": 0}
            ],
        }
        delivered = {self.key: {"impressions": 120, "clicks": 8, "cost": "10"},
                     self.other: {"impressions": 20, "clicks": 1, "cost": "8"}}
        rows, access, _ = historical_candidates(delivered, discovered, set(delivered), self.policy,
                                                 "Europe/Moscow", self.access)

        def observed(counter, count):
            return {"counter_id": counter, "visits": True if count is not None else None, "visit_count": count,
                    "visit_reason": "available" if count is not None else "no_rows"}

        findings = [
            {"product": "demo", "account": "demo-cab", "campaign_id": 101, "domain": "example.test", "path": "/pilot",
             "evidence": [observed(202, 24), observed(203, secondary_visits)]},
            {"product": "other", "account": "other-cab", "campaign_id": 301, "domain": "example.test",
             "path": "/neighbor", "evidence": [observed(202, 7)]},
        ]
        registry, config, outcomes = compile_routes(
            self.raw, self.config, rows, {"access": access, "findings": findings},
            self.period.start, self.period.end, {"202": {}, "203": {}},
        )
        return registry, config, outcomes, findings

    def test_archived_campaign_retains_primary_route_and_keeps_shared_scope_separate(self):
        raw, _, outcomes, _ = self.run_pilot(None)
        registry = offline_registry(raw, "auditor-routes")
        routes = outcomes[self.key]["routes"]
        self.assertEqual(len(routes), 1)
        scope = registry.scopes[routes[0]["scope"]]
        self.assertEqual(set(scope.counters), {202})
        self.assertEqual(scope.entry_pages, (("example.test", "/pilot"),))
        self.assertEqual((scope.valid_from, scope.valid_to), (self.period.start, self.period.end))
        request = scope.scope_metrika({"campaign_ids": [101], "metrics": ["ym:s:visits"]}, scope.counters[202])
        self.assertIn("ym:s:lastDirectClickOrder==101", request["filters"])
        self.assertIn("ym:s:startURLPath=='/pilot'", request["filters"])
        self.assertNotIn("/neighbor", request["filters"])
        with self.assertRaises(RequestDenied):
            scope.scope_metrika({"campaign_ids": [301], "metrics": ["ym:s:visits"]}, scope.counters[202])

    def test_two_confirmed_counters_keep_detail_without_adding_visits(self):
        raw, config, outcomes, findings = self.run_pilot(12)
        self.assertEqual(len(outcomes[self.key]["routes"]), 2)
        delivery = [{"product": "demo", "account": "demo-cab", "campaign_id": 101,
                     "impressions": 120, "clicks": 8, "cost": "10"}]
        replay = {"quality": {}, "coverage": {}, "confirmed_campaigns": {}, "confirmed_landings": {},
                  "attribution": {"campaigns": [], "without_confirmed_campaign": {}}}
        report = rows_for_product("demo", self.period, delivery, {}, findings, raw, {}, config, replay)
        landing, = report["landings"]
        detail, = landing["campaign_details"]
        self.assertIsNone(landing["visits"])
        self.assertEqual([row["visit_count"] for row in detail["visit_evidence"]], [24, 12])
