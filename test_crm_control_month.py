"""Regression coverage for actual delivery selection and historical month scopes."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from crm_ad_sources import collect_ad_sources
from crm_audit_periods import month_period
from crm_control_month import delivery_rows, run_month
from crm_metrika_discover import _save_json, _state_json
from phase1_routing import PROFILE_ENV, REGISTRY_ENV, Registry
from test_crm_sheets import settings


class MonthlyControlTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_positive_impressions_qualify_and_report_dates_match(self):
        scope = settings().registry.scopes["demo-cab"]
        with patch("crm_control_month._direct_report", new=AsyncMock(return_value=(
            "CampaignId\tImpressions\tClicks\tCost\n101\t15\t2\t8\n102\t0\t0\t5\n"
        ))) as direct:
            result = await delivery_rows(scope, [101, 102], month_period(2026, 9), None)
        self.assertEqual(result, {"101": {"impressions": 15, "clicks": 2, "cost": "8"}})
        self.assertEqual(direct.await_args.args[3]["date_from"], "2026-09-01")
        self.assertEqual(direct.await_args.args[3]["date_to"], "2026-09-30")

    async def test_historical_source_does_not_read_current_states_or_refetch_spend(self):
        setup = settings()
        scope = replace(setup.registry.scopes["demo-cab"], valid_from=date(2026, 1, 1))
        setup = replace(setup, registry=Registry({"demo-cab": scope}))
        with patch("crm_ad_sources._campaign_states", new=AsyncMock()) as states, \
                patch("crm_ad_sources._campaign_costs", new=AsyncMock()) as spend:
            sources = await collect_ad_sources(
                setup.config, setup.registry, {}, project="demo", start=date(2026, 9, 1),
                end=date(2026, 9, 30), zone=ZoneInfo("Europe/Moscow"), campaign_ids=[101],
                delivery={("demo-cab", "101"): {"impressions": 15, "clicks": 2, "cost": "8"}},
            )
        states.assert_not_called()
        spend.assert_not_called()
        self.assertEqual(sources.selection_mode, "delivered")
        self.assertEqual(sources.selected, {("demo-cab", "101"): "DELIVERED"})
        self.assertEqual(sources.spend[("demo-cab", "101")]["amount"], "8")

    async def test_archived_campaign_is_used_and_checkpoint_does_not_mix_discovery_with_delivery(self):
        period = month_period(2026, 9)
        setup = settings()
        cfg = setup.config
        for item in cfg["campaigns"]:
            item.pop("metrika_scope")
            item.pop("metrika_timezone")
        scope = replace(setup.registry.scopes["demo-cab"], valid_from=date(2026, 1, 1))
        setup = replace(setup, config=cfg, registry=Registry({"demo-cab": scope}))
        raw = {
            "version": 1, "accounts": {"demo-cab": {"client_id": 501, "token_env": "YD_PHASE1_SECRET_DIRECT"}},
            "counters": {"counter-202": {"id": 202, "token_env": "YD_PHASE1_SECRET_METRIKA_AUDITOR"}},
            "landings": {"demo": {"product": "demo", "entry_pages": [{"domain": "example.test", "path": "/x"}]}},
            "scopes": {"demo-cab": {"account": "demo-cab", "campaign_ids": [101, 102],
                                    "valid_from": "2026-01-01", "counters": {}}},
            "profiles": {"auditor-routes": ["demo-cab"]},
        }
        published = ({}, (period.start, period.end), ZoneInfo("Europe/Moscow"), period.end, 2)
        normal = ("demo", period.start, "unknown", ())
        extra = ("demo", date(2026, 10, 1), "unknown", ())
        response = {"coverage": {"ad_sources": {}}, "metrika_goals": {"status": "available"}}
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            folder = root / "auditor-next"
            folder.mkdir()
            _save_json(folder / "metrika-policy.json", {"current": {"demo": [202]}, "account_counters": {},
                                                       "historical": [], "excluded": []})
            _save_json(folder / "routes-evidence.json", {"access": {"202": {
                "status": "available", "time_zone_name": "Europe/Moscow", "goals": [],
            }}})
            with patch("crm_control_month.progress"), patch("crm_control_month.delivery_rows", new=AsyncMock(
                return_value={"101": {"impressions": 5, "clicks": 2, "cost": "8"}},
            )) as direct, patch("crm_control_month.discovery_for_scope", new=AsyncMock(return_value=[
                {"account": "demo-cab", "campaign_id": 101, "state": "ARCHIVED", "counter_ids": [202],
                 "entry_pages": [{"domain": "example.test", "path": "/x"}], "unresolved_destinations": 0,
                 "optimization_goal_ids": [10]},
            ])) as discovery, patch("crm_control_month.historical_visits", new=AsyncMock(
                return_value={"visits": 3, "status": "available"},
            )) as visits, patch("crm_control_month.read_crm_snapshot", new=AsyncMock(
                return_value=(published, {"sep": {normal}, "oct": {extra}}),
            )), patch("crm_control_month._report", new=AsyncMock(return_value=json.dumps(response))) as audit:
                env = {"YD_PHASE1_SECRET_DIRECT": "fixture-direct", "YD_PHASE1_SECRET_METRIKA_AUDITOR": "fixture-metrika",
                       REGISTRY_ENV: str(root / "registry.json"), PROFILE_ENV: "auditor-routes"}
                for _ in range(2):
                    result = await run_month(setup, raw, "auditor-routes", period, root, folder, env)
                self.assertEqual(result["delivered_campaigns"], 1)
                self.assertEqual(result["metrika_coverage"], {"ready": 1})
                self.assertEqual(audit.await_args.args[1]["campaign_ids"], [101])
                self.assertEqual(list(audit.await_args.kwargs["snapshot"][1]), ["sep"])
                self.assertEqual(direct.await_count, 1)
                self.assertEqual(discovery.await_count, 1)
                self.assertEqual(visits.await_count, 1)
                self.assertEqual(audit.await_count, 1)
                dictionary = _state_json(folder / "metrika-goal-dictionary.json")
                self.assertEqual(dictionary["optimization"]["demo-cab"]["101"], {})
