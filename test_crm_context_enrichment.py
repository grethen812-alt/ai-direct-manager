"""Regression checks for the narrow read-only backfill."""

import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx

from crm_ad_sources import AdSources
from crm_audit_periods import month_period
from crm_context_enrichment import cabinet_currency, landing_metrics, settings_values
from crm_context_roistat import apply_reviewed_links
from crm_leads import CRMError, lead_report
from phase1_routing import Registry
from test_crm_sheets import fixture_config, lead, settings


class ContextEnrichmentTest(unittest.IsolatedAsyncioTestCase):
    async def test_currency_response_must_belong_to_requested_account(self):
        scope = settings().registry.scopes["demo-cab"]

        def reply(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(json.loads(request.content), {
                "method": "get", "params": {"FieldNames": ["ClientId", "Currency"]},
            })
            return httpx.Response(200, json={"result": {"Clients": [{"ClientId": scope.client_id, "Currency": "RUB"}]}})

        self.assertEqual(await cabinet_currency(scope, httpx.MockTransport(reply)), "RUB")
        with self.assertRaises(ValueError):
            await cabinet_currency(replace(scope, client_id=scope.client_id + 1), httpx.MockTransport(reply))

    async def test_landing_metrics_use_verified_counter_and_unique_goal_visits(self):
        scope = settings().registry.scopes["demo-cab"]
        report = {"sampled": False, "pagination": {"next_offset": None}, "data": [{"metrics": [20, 25, 30]}]}
        approved = replace(scope.counters[202], goals=frozenset({60}))
        goal = {**report, "data": [{"metrics": [20, 3]}]}
        with patch("crm_context_enrichment._metrika_report", new=AsyncMock(side_effect=[json.dumps(report), json.dumps(goal)])) as upstream:
            base = await landing_metrics(scope, approved, [101], month_period(2026, 9), None, None)
            result = await landing_metrics(scope, approved, [101], month_period(2026, 9), 60, None)
        self.assertEqual(base["bounce"], 0.25)
        self.assertEqual(base["visits"], result["conversion_visits"])
        self.assertEqual(result["conversion"], 0.15)
        arguments = upstream.await_args.args[3]
        self.assertIn("ym:s:goal60visits", arguments["metrics"])
        self.assertIn("ym:s:lastDirectClickOrder==101", arguments["filters"])
        self.assertIn("ym:s:startURLDomain=='example.test'", arguments["filters"])

    def test_primary_roistat_link_can_confirm_account_without_campaign(self):
        config = fixture_config()
        period = month_period(2026, 12)
        zone = ZoneInfo("Europe/Moscow")
        row = tuple(lead("fixture", roistat="17") + [""] * 5)
        leads = {"fixture": {("demo", period.start, "advertising", row)}}
        source = AdSources()
        data = {"schema": "reviewed-roistat-visits-v1", "period": period.as_dict(), "links": [
            {"project": "demo", "lead_id": "fixture", "visit_id": "17", "account": "demo-cab",
             "visit_at": "2026-12-01T10:00:00+03:00"},
        ]}
        registry = Registry(settings().registry.scopes)
        apply_reviewed_links(data, "demo", period, config, registry, leads, source, zone)
        manifest = ({"dictionary_version": "fixture"}, (period.start, period.end), zone, period.end, 1)
        result = lead_report(config, manifest, leads, source, "0" * 64, project="demo",
                             **period.as_dict(), confirmed_breakdowns=True)
        self.assertEqual(result["confirmed_accounts"]["demo-cab"]["gross_leads"], 1)
        self.assertFalse(result["confirmed_campaigns"])
        data["links"][0]["visit_id"] = "18"
        with self.assertRaises(CRMError):
            apply_reviewed_links(data, "demo", period, config, registry, leads, source, zone)

    def test_campaign_metadata_does_not_infer_payment_model(self):
        data = settings_values({"Id": 123, "Name": "Test", "Type": "UNIFIED_CAMPAIGN",
                                "DailyBudget": {"Amount": 3000000}, "State": "ON"})
        self.assertEqual(data["campaign_type"], "UNIFIED_CAMPAIGN")
        self.assertEqual(data["budget"], "3 / день")
        self.assertIsNone(data["payment"])
        self.assertIsNotNone(data["observed_at"])
