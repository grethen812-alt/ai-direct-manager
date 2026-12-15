"""Bounded source execution and resume from a published control snapshot."""

import asyncio
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from crm_ad_sources import _ads_catalog, collect_ad_sources
from crm_audit_periods import Period, audit_periods, month_period, rolling_period, snapshot_coverage
from crm_control_resume import Checkpoint, run_control
from crm_sheets import read_crm_snapshot
from test_crm_sheets import Fixture, settings


class AuditPeriodsTest(unittest.TestCase):
    def test_calendar_comparison_buckets_and_lag_coverage(self):
        march = month_period(2024, 3)
        plan = audit_periods(march, previous=True, calendar_month=True, dynamics="week", seasonal=True)
        self.assertEqual(plan["comparison"], {"date_from": "2024-02-01", "date_to": "2024-02-29"})
        self.assertFalse(plan["comparison_same_day_count"])
        self.assertTrue(plan["dynamics"][0]["partial"])
        self.assertEqual(plan["seasonal_baseline"]["period"]["date_from"], "2023-03-01")
        for days in (7, 14, 30):
            period = rolling_period(days, date(2026, 12, 1))
            self.assertEqual(period.days, days)
            self.assertEqual(period.end, date(2026, 11, 30))
        comparison = audit_periods(Period(date(2026, 11, 21), date(2026, 12, 7)),
                                   comparison=month_period(2026, 10), dynamics="month")
        self.assertFalse(comparison["comparison_same_day_count"])
        self.assertTrue(all(bucket["partial"] for bucket in comparison["dynamics"]))
        self.assertFalse(snapshot_coverage(march, date(2024, 3, 1), date(2024, 3, 30),
                                           date(2024, 4, 1), date(2024, 4, 2))["complete"])


class ControlResumeTest(unittest.IsolatedAsyncioTestCase):
    async def test_published_snapshot_is_read_once_and_rebuilt_from_closed_pages(self):
        fixture = Fixture()
        fixture_settings = settings()
        calls = []

        def upstream(request):
            calls.append(request.url.host)
            return fixture.respond(request)

        with tempfile.TemporaryDirectory() as root:
            checkpoint = Checkpoint(Path(root), "snapshot-test")
            day = date(2026, 12, 4)
            transport = httpx.MockTransport(upstream)
            first = await read_crm_snapshot(fixture_settings, fixture_settings.config, day, day, transport,
                                            checkpoint=checkpoint)
            self.assertIn("oauth2.googleapis.com", calls)
            self.assertIn("sheets.googleapis.com", calls)
            calls.clear()
            second = await read_crm_snapshot(fixture_settings, fixture_settings.config, day, day, transport,
                                             checkpoint=checkpoint)
            self.assertEqual(calls, [])
            self.assertEqual(first, second)

    async def test_resume_reuses_successful_preflight_and_previously_complete_case(self):
        period = {"date_from": "2026-12-01", "date_to": "2026-12-10"}
        setup = settings()
        preceding = {**period, "direct": {"passed": True}, "crm_published": True, "metrika": {
            name: {"crm": "configured", "metrika_verified": 1, "metrika_scopes": 1}
            for name in ("demo", "other")
        }}
        coverage = {**period, "campaigns": [
            {"product": "demo", "campaign_id": 101, "status": "ready"},
            {"product": "other", "campaign_id": 102, "status": "partial"},
        ]}
        payload = {"attribution": {"campaign_selection": {"status": "verified"}},
                   "coverage": {"ad_sources": {"metrika": "incomplete"}, "campaign_spend_available": True}}
        from zoneinfo import ZoneInfo
        snapshot = (({}, (date(2026, 12, 1), date(2026, 12, 10)), ZoneInfo("Europe/Moscow"),
                     date(2026, 12, 11), 0), {})
        with tempfile.TemporaryDirectory() as root, patch("crm_control_resume.progress"), \
                patch("crm_control_resume.check_direct", new=AsyncMock()) as direct, \
                patch("crm_control_resume.check_services", new=AsyncMock()) as metrika, \
                patch("crm_control_resume.read_crm_snapshot", new=AsyncMock(return_value=snapshot)) as crm, \
                patch("crm_control_resume._report", new=AsyncMock(side_effect=[
                    json.dumps(payload), TimeoutError, json.dumps(payload),
                ])) as reports:
            first = await run_control(setup, {}, preceding, coverage, Path(root))
            self.assertFalse(first["passed"])
            second = await run_control(setup, {}, preceding, coverage, Path(root))
            self.assertTrue(second["passed"])
            self.assertEqual([call.args[1]["project"] for call in reports.await_args_list],
                             ["demo", "other", "other"])
            direct.assert_not_awaited()
            metrika.assert_not_awaited()
            self.assertEqual(crm.await_count, 2)

    async def test_completed_spend_survives_timeout_and_is_reused_on_resume(self):
        setup = settings()
        day = date(2026, 12, 4)
        spend = {("demo-cab", "101"): {"amount": "7", "vat": "included", "currency": "RUB"}}

        async def stalled(*args, **kwargs):
            await asyncio.sleep(1)

        with tempfile.TemporaryDirectory() as root, \
                patch("crm_ad_sources._campaign_states", new=AsyncMock(
                    return_value={("demo-cab", "101"): "ON"})) as selection, \
                patch("crm_ad_sources._campaign_costs", new=AsyncMock(return_value=spend)) as costs, \
                patch("crm_ad_sources._visit_evidence", side_effect=stalled):
            for _ in range(2):
                result = await collect_ad_sources(
                    setup.config, setup.registry, {}, project="demo", start=day, end=day,
                    zone=None, campaign_mode="explicit", campaign_ids=[101], budget=0.1,
                    checkpoint=Checkpoint(Path(root), "resume-test"),
                )
                self.assertEqual(result.status["direct_spend"], "available")
                self.assertEqual(result.spend, spend)
                self.assertEqual(result.status["metrika"], "incomplete")
                self.assertTrue(any(failure["error"] == "TimeoutError" for failure in result.failures))
            self.assertEqual(selection.await_count, 1)
            self.assertEqual(costs.await_count, 1)


    async def test_ad_pagination_resumes_after_completed_page(self):
        setup = settings()
        scope = setup.registry.scopes["demo-cab"]

        async def upstream(*args, **kwargs):
            offset = args[2]["Page"]["Offset"]
            offsets.append(offset)
            if offset == 1 and len(offsets) == 2:
                raise ValueError("synthetic API error")
            if offset == 0:
                return {"result": {"Ads": [{"CampaignId": 101, "Id": 201, "TextAd": {
                    "Href": "https://example.test/landing?utm_source=direct&other_parameter=discard",
                }}], "LimitedBy": 1}}
            return {"result": {"Ads": []}}

        offsets = []
        args = scope, setup.config["campaigns"], None
        with tempfile.TemporaryDirectory() as root, patch("crm_ad_sources._require_direct_cabinet",
                                                          new=AsyncMock()), patch("crm_ad_sources._direct_json",
                                                                                  side_effect=upstream):
            checkpoint = Checkpoint(Path(root), "ads-test")
            with self.assertRaises(ValueError):
                await _ads_catalog(*args, checkpoint=checkpoint, scope_name="demo-cab")
            rows = await _ads_catalog(*args, checkpoint=checkpoint, scope_name="demo-cab")
        self.assertEqual(offsets, [0, 1, 1])
        self.assertEqual(rows[0][1], {"utm_source": "direct"})
