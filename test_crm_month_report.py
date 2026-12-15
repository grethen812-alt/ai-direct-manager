"""Rendering uses the saved period, guarded CPL and separate goal rows."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crm_month_report import as_html, render
from crm_leads import CRMError


class MonthlyReportTest(unittest.TestCase):
    def setUp(self):
        self.period = {"date_from": "2026-09-01", "date_to": "2026-09-30"}
        self.summary = {"period": self.period, "timezone": "Europe/Moscow", "cases": {"demo": {"status": "produced"}}}
        self.delivery = {"period": self.period, "campaigns": [
            {"product": "demo", "account": "demo-cab", "campaign_id": 101, "cost": "200",
             "impressions": 1000, "clicks": 20},
            {"product": "demo", "account": "demo-cab", "campaign_id": 102, "cost": "50",
             "impressions": 100, "clicks": 0},
        ]}
        self.config = {"campaigns": [
            {"project": "demo", "account": "demo-cab", "campaign_id": "101", "currency": "RUB"},
            {"project": "demo", "account": "demo-cab", "campaign_id": "102",
             "metrika_coverage": {"status": "unavailable", "reasons": {"missing_candidates": 1}}},
        ]}
        self.audits = {"demo": {"project": "demo", **self.period, "quality": {"gross_leads": 12},
            "attribution": {"campaigns": [{"account": "demo-cab", "campaign_id": "101",
                "gross_leads": None, "confirmed_leads_observed": {"gross_leads": 2},
                "gross_cpl": "999", "cost_status": "incomplete_attribution"}]},
            "metrika_goals": {"goals": [
                {"account": "demo-cab", "campaign_id": 101, "group": "direct_conversions", "counter_id": 20,
                 "scope": "first", "goal_id": 30, "status": "available", "reaches": 3},
                {"account": "demo-cab", "campaign_id": 101, "group": "direct_conversions", "counter_id": 20,
                 "scope": "second", "goal_id": 30, "status": "available", "reaches": 4},
                {"account": "demo-cab", "campaign_id": 101, "group": "deals", "counter_id": 20,
                 "scope": "first", "goal_id": 31, "status": "available", "reaches": 0},
            ]}}}

    def test_metrics_and_unavailable_data_stay_distinct(self):
        report = render(self.summary, self.delivery, self.config, self.audits)
        self.assertIn("2,00%", report)
        self.assertIn("10,00 RUB", report)
        self.assertIn("50,00 (валюта не указана)", report)
        self.assertIn("≥2", report)
        self.assertNotIn("999", report)
        self.assertIn("20/30 · first: 3; 20/30 · second: 4", report)
        self.assertIn("20/31 · first: 0", report)
        self.assertIn("нет подтверждённых кандидатов (1)", report)
        self.assertIn("<table>", as_html(report))

    def test_period_mismatch_and_safe_html(self):
        other_period = {**self.period, "date_from": "2026-10-01"}
        with self.assertRaises(CRMError):
            render(self.summary, {**self.delivery, "period": other_period}, self.config, self.audits)
        output = as_html("# Заголовок\n\n| Поле |\n| --- |\n| <script> |")
        self.assertIn("&lt;script&gt;", output)
        self.assertNotIn("<script>", output)

    def test_partial_delivery_keeps_known_metrics_and_does_not_invent_totals(self):
        first, second = self.delivery["campaigns"]
        delivery = {"period": self.period, "campaigns": [first, {
            "product": second["product"], "account": second["account"],
            "campaign_id": second["campaign_id"], "clicks": 0,
        }]}
        config = {"campaigns": [{**row, "currency": "RUB"} for row in self.config["campaigns"]]}
        partial_audit = {"demo": {"project": "demo", **self.period, "quality": {"gross_leads": 12},
                                  "attribution": None, "metrika_goals": None}}
        report = render({"cases": None}, delivery, config, partial_audit)
        self.assertIn("2026-09-01 — 2026-09-30", report)
        self.assertIn("| RUB | Нет данных | Нет данных | 20 | Нет данных | Нет данных |", report)
        self.assertIn("| demo-cab | 101 | 200,00 RUB | 1000 | 20 | 2,00% |", report)
        self.assertIn("| demo-cab | 102 | Нет данных | Нет данных | 0 | Нет данных |", report)
        self.assertIn("| Все лиды продукта в CRM | 12 | Нет данных |", report)

    def test_cli_renders_saved_delivery_without_optional_files(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            delivery = directory / "delivery.json"
            delivery.write_text(json.dumps(self.delivery), encoding="utf-8")
            delivery.chmod(0o600)
            result = subprocess.run([sys.executable, "-m", "crm_month_report", "--directory", name],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            output = directory / "report-ru.html"
            report = output.read_text(encoding="utf-8")
            self.assertIn("2026-09-01 — 2026-09-30", report)
            self.assertIn("отсутствует summary.json", report)
            self.assertIn("Нет данных", report)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_missing_delivery_preserves_saved_campaign_goals(self):
        report = render(self.summary, {}, self.config, self.audits, missing_files=("delivery.json",))
        self.assertIn("**Кампаний с показами** Нет данных", report)
        self.assertIn("| demo-cab | 101 | Нет данных | Нет данных | Нет данных |", report)
        self.assertIn("20/31 · first: 0", report)
