"""Automatic period planning, cache reuse, and source-failure isolation."""

import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from crm_audit_periods import Period
from crm_context_auditor import crm_snapshot, intervals, report_folder, run_audit
from crm_context_quality import audit_quality
from crm_context_reports import verify_crm_totals
from crm_control_resume import Checkpoint
from crm_metrika_discover import _save_json
from phase1_routing import PROFILE_ENV, REGISTRY_ENV
from test_crm_sheets import settings


class ContextAuditorTest(unittest.IsolatedAsyncioTestCase):
    def test_quality_gate_does_not_count_lower_bound_or_zero_as_missing_equivalently(self):
        result = audit_quality({"products": {"demo": {
            "campaigns": [{"clicks": 0, "lower_bounds": {"gross_leads": 7}}], "contractors": [], "landings": [],
            "source_coverage": {"crm_snapshot": True, "statuses": {"utm": "historical_ads_unverified"}},
        }}})
        self.assertEqual(result["status"], "blocked")
        columns = result["products"]["demo"]["field_coverage"]["campaigns"]
        self.assertEqual(columns["clicks"]["filled"], 1)
        self.assertEqual(columns["gross_leads"]["confirmed_lower_bound"], 1)
        self.assertEqual(columns["gross_leads"]["missing"], {"historical_utm_unverified": 1})

    def test_inconsistent_calculation_keeps_available_traffic(self):
        row = {"gross_leads": 5, "trash_leads": 2, "quality_leads": 4, "clicks": 17}
        total = dict(row)
        result = {"campaigns": [row], "contractors": [], "landings": [], "campaign_total": total}
        self.assertEqual(len(verify_crm_totals(result)), 1)
        self.assertIsNone(total["quality_leads"])
        self.assertEqual(row["clicks"], 17)

    def test_splits_provider_windows_and_scope_boundaries_without_overlap(self):
        period = Period(date(2026, 8, 1), date(2026, 10, 4))
        windows = list(intervals(period, [date(2026, 8, 10)]))
        self.assertEqual(windows[0].end, date(2026, 8, 9))
        self.assertEqual(windows[-1].end, period.end)
        self.assertEqual(sum(window.days for window in windows), period.days)
        self.assertTrue(all(window.days <= 31 for window in windows))

    async def test_unavailable_crm_falls_back_to_published_copy_without_network_retry_loop(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            period = Period(date(2026, 9, 1), date(2026, 9, 30))
            cfg = {}
            checkpoint = Checkpoint(folder, ["crm", cfg, None])
            checkpoint.write(("crm-published",), ["test"])
            remote = AsyncMock(side_effect=[httpx.ConnectTimeout("test"), ("manifest", {})])
            with patch("crm_context_auditor.read_crm_snapshot", remote):
                snapshot, limitation = await crm_snapshot(None, cfg, None, period, folder, folder, None)
            self.assertEqual(snapshot, ("manifest", {}))
            self.assertIn("предыдущий опубликованный срез", limitation["impact"])
            self.assertTrue(remote.await_args.kwargs["cache_only"])

    async def test_existing_september_skips_preparation_but_automatically_repairs(self):
        period = Period(date(2026, 9, 1), date(2026, 9, 30))
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            profile = root / "auditor-next" / "routes-test"
            profile.mkdir(mode=0o700, parents=True)
            _save_json(profile / "registry.json", {})
            directory = report_folder(profile, period)
            directory.mkdir(mode=0o700)
            _save_json(directory / "summary.json", {"period": period.as_dict(), "failed_batches": {"direct": 0}})
            for filename in ("delivery", "metrika-visits", "crm-config", "registry", "metrika-goal-dictionary"):
                _save_json(directory / f"{filename}.json", {})
            env = {REGISTRY_ENV: str(profile / "registry.json"), PROFILE_ENV: "auditor-routes"}
            defaults = replace(settings(), source_dictionary_dir=root / "sources")
            with patch("crm_context_auditor.Settings.from_env", return_value=defaults), \
                 patch.object(type(defaults), "source_configuration", return_value=(defaults.config, {"version": "sources-v1"}, set())), \
                 patch("crm_context_auditor.read_rules", return_value=({"version": "stages-v2"}, {})), \
                 patch("crm_context_auditor.crm_snapshot", new=AsyncMock(return_value=(None, {
                     "reason": "Срез вне периода", "impact": "CRM отсутствует", "action": "Опубликуйте новый срез",
                 }))), patch("crm_context_auditor.run_month", new=AsyncMock()) as prepare, \
                 patch("crm_context_auditor.build", new=AsyncMock(return_value={
                     "failed_batches": {}, "unavailable_scopes": [], "products": {},
                 })) as build, patch("crm_context_auditor.write_reports") as write:
                result = await run_audit(period, env, contractors=root / "contractors", stage_directory=root / "stages",
                                         today=date(2026, 12, 1))
            prepare.assert_not_awaited()
            self.assertTrue(build.await_args.kwargs["repair"])
            self.assertTrue(build.await_args.kwargs["allow_partial_crm"])
            self.assertEqual(result["intervals"][0]["status"], "blocked")
            self.assertEqual(result["intervals"][0]["limitations"][0]["action"], "Опубликуйте новый срез")
            self.assertTrue((directory / "context-acceptance.json").exists())
            write.assert_not_called()
