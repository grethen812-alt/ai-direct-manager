"""Regression tests for reading the monthly inventory without API access."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crm_audit_periods import month_period
from crm_control_resume import Checkpoint
from crm_leads import LEADS
from crm_metrika_discover import _save_json, _state_json
from crm_month_inventory import run
from crm_sheets import Settings
from test_crm_sheets import Fixture, fixture_config, lead


class MonthlyInventoryTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_saved_checkpoint_is_used(self):
        period = month_period(2026, 9)
        cfg = fixture_config()
        rows = [lead("a", "UNLISTED"), lead("a", "UNLISTED"), lead("b", "OPEN"),
                lead("b", "QUAL-1"), lead("c", "ARCHIVED"), lead("d", "OPEN")]
        for row in rows:
            row[1] = "2026-09-10"
        fixture = Fixture()
        fixture.rows = rows
        manifest = fixture.manifest()
        for row in manifest:
            if row[0] in period.as_dict():
                row[1] = period.as_dict()[row[0]]
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            folder = root / "control-month-2026-09"
            folder.mkdir(mode=0o700)
            _save_json(root / "crm-config.json", cfg)
            _save_json(folder / "delivery.json", {"period": period.as_dict(), "campaigns": [
                {"product": "demo", "account": "demo-cab", "campaign_id": 101, "cost": "0", "clicks": 0},
            ]})
            dictionary = root / "versions"
            dictionary.mkdir(mode=0o700)
            _save_json(dictionary / "sources-v1.json", {
                "version": "sources-v1", "source_rules": cfg["source_rules"], "known_sources": ["WEB"],
            })
            active = dictionary / "active"
            active.write_text("sources-v1\n")
            active.chmod(0o600)
            prepared = Settings({**cfg, "roistat_projects": {}}, "", "", "", "", source_dictionary_dir=dictionary)
            config, revision, _ = prepared.source_configuration()
            cache = Checkpoint(folder, ["crm", config, revision])
            cache.write(("crm-published",), manifest)
            digest = hashlib.sha256(json.dumps(manifest, ensure_ascii=False).encode()).hexdigest()
            cache.write(("crm-page", digest, ("leads!A1:M1",)), [[list(LEADS)]])
            cache.write(("crm-page", digest, ("leads!A2:M7",)), [rows])
            cache.write(("crm-page", digest, ("leads!A8:M8",)), [[]])
            with patch("crm_sheets.httpx.AsyncClient", side_effect=AssertionError("unexpected network")):
                result = await run(folder, period, dictionary)
                self.assertEqual(result["crm_checkpoint"]["status"], "available")
                self.assertEqual(result["products"]["demo"]["delivery_missing_fields"],
                                 {"cost": 0, "impressions": 1, "clicks": 0})
                self.assertIn("summary.json", result["missing_files"])
                review = _state_json(folder / "crm-stage-review.json")
                self.assertEqual(review["unknown"], [{"stage": "UNLISTED", "lead_count": 1}])
                self.assertEqual(review["conflicts"], [{"stages": ["OPEN", "QUAL-1"], "lead_count": 1}])
                self.assertEqual((folder / "crm-stage-review.json").stat().st_mode & 0o777, 0o600)
                cache._file(("crm-published",)).unlink()
                result = await run(folder, period, dictionary)
                self.assertEqual(result["crm_checkpoint"]["status"], "unavailable")
