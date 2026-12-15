"""Regression tests for versioned exact CRM rules and the offline recount."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crm_audit_periods import month_period
from crm_control_resume import Checkpoint
from crm_leads import CRMError, LEADS, parsed_leads
from crm_metrika_discover import _save_json, _state_json
from crm_month_inventory import stage_review
from crm_sheets import Settings
from crm_stage_recount import approval_diagnostics, recount
from crm_stage_rules import activate, apply_rules, publish_version, read_rules
from test_crm_sheets import Fixture, fixture_config, lead
from zoneinfo import ZoneInfo


class StageRulesTest(unittest.IsolatedAsyncioTestCase):
    def test_approval_diagnostics_reject_ambiguity_and_allow_explicit_exact_keys(self):
        first = "  (Пример) Строка!\u00a0/ Türkçe. "
        second = "(Пример) Строка | Başka çeviri"
        third = "(Пример) Строка совсем другая"
        observed = {"unknown": [{"stage": value, "lead_count": 1} for value in (first, second, third)]}
        approval = {"stage": "(Пример) строка", "category": None}
        result = approval_diagnostics(observed, [approval])
        self.assertEqual(result["approvals"][0]["status"], "ambiguous")
        self.assertEqual(result["approvals"][0]["candidates"], [first, second])
        result = approval_diagnostics(observed, [{**approval, "exact_stage": first}])
        self.assertEqual(result["approvals"][0]["status"], "matched")
        self.assertEqual(result["approvals"][0]["candidates"], [first])
        result = approval_diagnostics(observed, [approval, {**approval, "exact_stage": first},
                                                {"stage": "Нет такой строки", "exact_stage": first}])
        self.assertEqual([row["status"] for row in result["approvals"]], ["ambiguous", "ambiguous", "ambiguous"])
        result = approval_diagnostics(observed, [{**approval, "exact_stage": first.strip()}])
        self.assertEqual(result["approvals"][0]["status"], "missing")

    async def test_recount_verifies_actual_checkpoint_and_keeps_history(self):
        period = month_period(2026, 9)
        cfg = fixture_config()
        names = ["Сценарий А", "Сценарий Б", "Сценарий В", "Сценарий Г", "Сценарий Д",
                 "Сценарий Е", "Сценарий Ж", "Сценарий З", "Сценарий И"]
        samples = [313, 1, 1, 1, 1, 7, 7, 7, 7]
        originals = [f" {name} / Türkçe! " for name in names]
        originals[1] = " Сценарий\u00a0Б! — Türkçe açıklama. "
        originals[2] = "Сценарий В\nTürkçe açıklama"
        rows = [lead(f"id-{index}-{number}", name)
                for index, (name, size) in enumerate(zip(originals, samples)) for number in range(size)]
        for row in rows:
            row[1] = period.start.isoformat()
        fixture = Fixture()
        fixture.rows = rows
        manifest = fixture.manifest()
        for item in manifest:
            if item[0] in period.as_dict():
                item[1] = period.as_dict()[item[0]]
        approvals = {"approvals": [{"stage": name, "category": None if index < 5 else f"new-{index}"}
                                   for index, name in enumerate(names)],
                     "expected": {"total": 345, "trash": 317, "non_trash": 28, "unclassified": 0, "conflicts": 0}}
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            folder = root / "control"
            folder.mkdir(mode=0o700)
            versions = root / "stages"
            sources = root / "sources"
            sources.mkdir(mode=0o700)
            _save_json(root / "crm-config.json", cfg)
            _save_json(sources / "sources-v1.json", {
                "version": "sources-v1", "source_rules": cfg["source_rules"], "known_sources": ["WEB"],
            })
            settings = Settings({**cfg, "roistat_projects": {}}, "", "", "", "", source_dictionary_dir=sources)
            config, revision, _ = settings.source_configuration("sources-v1")
            cache = Checkpoint(folder, ["crm", config, revision])
            cache.write(("crm-published",), manifest)
            digest = hashlib.sha256(json.dumps(manifest, ensure_ascii=False).encode()).hexdigest()
            cache.write(("crm-page", digest, ("leads!A1:M1",)), [[list(LEADS)]])
            cache.write(("crm-page", digest, ("leads!A2:M346",)), [rows])
            cache.write(("crm-page", digest, ("leads!A347:M347",)), [[]])
            review = stage_review(parsed_leads(config, rows, ZoneInfo("Europe/Moscow"), (period.start, period.end)),
                                  config, period)
            _save_json(folder / "crm-stage-review.json", {
                "period": period.as_dict(), "snapshot_id": "fixture-snapshot", **review,
            })
            with patch("crm_sheets.httpx.AsyncClient", side_effect=AssertionError("network")):
                with self.assertRaises(CRMError):
                    await recount(folder, sources, "sources-v1", versions, period,
                                  approved={**approvals, "expected": {}})
                self.assertFalse(versions.exists())
                result = await recount(folder, sources, "sources-v1", versions, period, approved=approvals)
                self.assertEqual(result["control"], approvals["expected"])
                self.assertEqual(result["previously_unresolved"], names[1:3])
                report = _state_json(folder / "crm-stage-recount-stages-v2.json")
                quality = report["products"]["demo"]["quality"]
                self.assertEqual((quality["gross_leads"], quality["trash_leads"], quality["quality_leads"],
                                  quality["qualified_leads"], quality["quality_leads_provisional"]),
                                 (345, 317, 28, 0, False))
                rules, _ = read_rules(versions, "stages-v2")
                self.assertIn(" Сценарий А / Türkçe! ", rules["stages"])
                self.assertIn(originals[1], rules["stages"])
                self.assertIn(originals[2], rules["stages"])
                updated = {**rules, "version": "stages-v3", "parent": "stages-v2",
                           "categories": {**rules["categories"], "new-5": {"label": "New name", "trash": True}}}
                publish_version(versions, cfg, updated)
                self.assertIn("new-5", apply_rules(cfg, updated)["trash_categories"])
                activate(versions, "stages-v1")
                old = await recount(folder, sources, "sources-v1", versions, period)
                self.assertEqual(old["unknown_leads"], 345)
                self.assertTrue((versions / "stages-v2.json").exists())
