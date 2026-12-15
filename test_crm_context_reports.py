"""Check conservative calculations and CRM replay from the existing visit cache."""

import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from crm_ad_sources import collect_ad_sources
from crm_audit_periods import month_period
from crm_context_reports import render, rows_for_product
from crm_contractor_history import parse_history
from crm_control_resume import Checkpoint
from crm_leads import lead_report
from phase1_routing import Registry
from test_crm_sheets import fixture_config, lead, settings, UTM_FIRST


class ContextReportsTest(unittest.IsolatedAsyncioTestCase):
    async def test_replay_preserves_proof_and_three_reports(self):
        period = month_period(2026, 9)
        config = fixture_config()
        config["stages"]["TRASH NEW"] = config["trash_category"]
        zone = ZoneInfo("Europe/Moscow")
        source = settings().registry.scopes["demo-cab"]
        scope = replace(source, valid_from=period.start, valid_to=period.end)
        registry = Registry({"demo-cab": scope})
        row = lead("a", "TRASH NEW", client="123", utm=UTM_FIRST)
        row[1] = "2026-09-10"
        original = tuple(row)
        leads = {"a": {("demo", date(2026, 9, 10), "advertising", original)}}
        saved = {"product": "demo", "account": "demo-cab", "campaign_id": 101,
                 "cost": "25", "impressions": 12, "clicks": 0}
        delivery = {("demo-cab", "101"): saved}
        with tempfile.TemporaryDirectory() as directory:
            cache = Checkpoint(Path(directory), ["demo", "month"])
            visit_key = ("visits", "demo-cab", "101", 202, scope.entry_urls, scope.entry_pages,
                         period.start.isoformat(), period.end.isoformat(), 7, False, ["123"])
            cache.write(visit_key, [["a", ["demo-cab", "101", "201"], ["client_id", "utm"]]])
            with patch("crm_ad_sources._visit_rows", side_effect=AssertionError("unexpected network")):
                before = await collect_ad_sources(config, registry, leads, project="demo", start=period.start,
                                                  end=period.end, zone=zone, campaign_ids=[101], delivery=delivery,
                                                  checkpoint=cache, cache_only=True)
                self.assertEqual(before.landing_evidence["a", "demo-cab", "101"], {("example.test", "/landing")})
                data = ({"dictionary_version": "fixture-v1"}, (period.start, period.end), zone, period.end, 1)
                replay = lead_report(config, data, leads, before, "0" * 64, project="demo",
                                     **period.as_dict(), confirmed_breakdowns=True)
                cache._file(visit_key).unlink()
                missing = await collect_ad_sources(config, registry, leads, project="demo", start=period.start,
                                                   end=period.end, zone=zone, campaign_ids=[101], delivery=delivery,
                                                   checkpoint=cache, cache_only=True)
                self.assertEqual(missing.failures[0]["error"], "missing_cached_batches")
                self.assertFalse(missing.evidence)
            history = parse_history({"version": 1, "accounts": [
                {"product": "demo", "account": "demo-cab", "login": "e-1234",
                 "assignments": [{"since": "2026-01-01", "contractor": "Подрядчик А"}]},
            ]})
            findings = [{"product": "demo", "account": "demo-cab", "campaign_id": 101,
                         "domain": "example.test", "path": "/landing", "evidence": [
                             {"counter_id": 202, "visit_count": 5, "visit_reason": "available"},
                             {"counter_id": 301, "visit_count": 3, "visit_reason": "available"},
                         ]}]
            result = rows_for_product("demo", period, [saved], {}, findings, {}, history, config, replay)
            campaign = result["campaigns"][0]
            self.assertEqual((campaign["ctr"], campaign["lower_bounds"]["trash_leads"]), (0, 1))
            self.assertIsNone(campaign["gross_cpl"])
            self.assertEqual(result["contractors"][-1]["cost"], 25)
            landing = result["landings"][0]
            self.assertIsNone(landing["visits"])
            self.assertIsNone(landing.get("cost"))
            self.assertEqual(landing["lower_bounds"]["gross_leads"], 1)
            document = {"period": period.as_dict(), "stage_dictionary": {"version": "stages-v2"},
                        "products": {"demo": {**result, "attribution_gaps": [], "saved_audit": False}}}
            self.assertIn("Подрядчик А", render("contractors", document))
            self.assertIn("0.00%", render("campaigns", document))
            self.assertIn('href="https://example.test/landing"', render("landings", document))
            self.assertNotIn("demo-cab", render("campaigns", document))
