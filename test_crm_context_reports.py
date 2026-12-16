"""Check conservative calculations and CRM replay from the existing visit cache."""

import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from crm_ad_sources import collect_ad_sources
from crm_audit_periods import month_period
from crm_context_reports import RequiredCRMCheckpoint, render, rows_for_product
from crm_contractor_history import parse_history
from crm_control_resume import Checkpoint
from crm_leads import lead_report
from phase1_routing import Registry
from test_crm_sheets import fixture_config, lead, settings, UTM_FIRST


class ContextReportsTest(unittest.IsolatedAsyncioTestCase):
    def test_cli_lists_missing_files_and_seeds_history_without_overwriting(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            directory = root / "auditor-next" / "routes-demo" / "control-month-2026-09"
            directory.mkdir(parents=True, mode=0o700)
            contractors = root / "contractor-history.json"
            stages = root / "stages"
            args = [sys.executable, "-m", "crm_context_reports", "--month", "2026-09", "--directory", str(directory),
                    "--source-directory", str(root / "sources"), "--stage-directory", str(stages),
                    "--contractors", str(contractors)]
            missing = subprocess.run(args, capture_output=True, text=True, timeout=15)
            self.assertEqual(missing.returncode, 1)
            for file in (contractors, directory / "delivery.json", stages / "stages-v2.json",
                         directory.parent / "registry.json", directory.parent.parent / "routes-evidence.json"):
                self.assertIn(f"Отсутствует {file.name} — {file}", missing.stderr)

            data = {"version": 1, "accounts": [{"product": "demo", "account": "cab", "login": "e-1234",
                                                "assignments": [{"since": "2026-01-01", "contractor": "Пример"}]}]}
            seeded = subprocess.run([*args, "--initialize-contractors"], input=json.dumps(data),
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(seeded.returncode, 1)  # Other required files are still absent.
            self.assertNotIn(str(contractors), seeded.stderr)
            self.assertEqual(contractors.stat().st_mode & 0o777, 0o600)
            data["accounts"][0]["assignments"][0]["contractor"] = "Другое значение"
            repeated = subprocess.run([*args, "--initialize-contractors"], input=json.dumps(data),
                                      capture_output=True, text=True, timeout=15)
            self.assertIn("Используется существующий справочник", repeated.stdout)
            self.assertEqual(json.loads(contractors.read_text())["accounts"][0]["assignments"][0]["contractor"], "Пример")

            cache = RequiredCRMCheckpoint(directory, ["demo"])
            with self.assertRaises(FileNotFoundError) as error:
                cache.read(("crm-published",))
            self.assertEqual(Path(error.exception.filename), cache._file(("crm-published",)))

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
        unresolved = ("b", *original[1:7], "", *original[8:])
        leads["b"] = {("demo", date(2026, 9, 10), "advertising", unresolved)}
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
                complete = lead_report(config, data, {"a": leads["a"]}, before, "0" * 64, project="demo",
                                       **period.as_dict(), confirmed_breakdowns=True)
                self.assertEqual(complete["attribution"]["campaigns"][0]["gross_leads"], 1)
                self.assertEqual(complete["attribution"]["campaigns"][0]["gross_cpl"], "25.00")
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
