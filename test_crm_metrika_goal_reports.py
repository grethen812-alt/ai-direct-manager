"""Goal reach reports must keep campaigns, counters and goals separate."""

import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx

from crm_metrika_discover import _save_json
from crm_metrika_goal_reports import collect_goal_report
from crm_metrika_goals import build_dictionary
from phase1_routing import Counter, Registry
from test_crm_sheets import settings


class MetrikaGoalReportTest(unittest.IsolatedAsyncioTestCase):
    async def test_report_keeps_ambiguous_goal_and_does_not_sum_overlapping_counters(self):
        setup = settings()
        scope = setup.registry.scopes["demo-cab"]
        registry = Registry({"demo-cab": replace(scope, counters={
            202: Counter(202, "fixture-metrika", frozenset({301, 302})),
            203: Counter(203, "fixture-metrika", frozenset({301})),
        })})
        direct = {"id": 301, "type": "action", "name": "Заявка отправлена", "exact_event": "lead_submitted"}
        report = {"access": {
            "202": {"status": "available", "goals": [direct, {"id": 302, "name": "??", "type": "action"}]},
            "203": {"status": "available", "goals": [direct]},
        }}
        requests = []

        def upstream(request):
            self.assertEqual(request.method, "GET")
            self.assertIn("ym:s:lastDirectClickOrder==101", request.url.params["filters"])
            self.assertIn("ym:s:startURLDomain=='example.test'", request.url.params["filters"])
            self.assertIn("ym:s:startURLPath=='/landing'", request.url.params["filters"])
            params = request.url.params
            ids = params["metrics"].split(",")
            requests.append((params["id"], ids))
            return httpx.Response(200, json={"data": [{"metrics": [5] * len(ids)}],
                                             "sampled": False, "total_rows": 1})

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "goals.json"
            _save_json(path, build_dictionary(report, {202, 203}, {}))
            result = await collect_goal_report(
                path, setup.config, registry, "demo", date(2026, 12, 1), date(2026, 12, 4),
                {("demo-cab", "101"): "ON"}, httpx.MockTransport(upstream),
            )
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["aggregation"], "per_campaign_counter_goal_only")
        self.assertNotIn("total", result)
        self.assertEqual(requests, [("202", ["ym:s:goal301reaches", "ym:s:goal302reaches"]),
                                    ("203", ["ym:s:goal301reaches"])])
        self.assertEqual([row["group"] for row in result["goals"]],
                         ["direct_conversions", "supplemental", "direct_conversions"])
        self.assertEqual([row["reaches"] for row in result["goals"]], [5, 5, 5])
        self.assertEqual(result["goals"][1]["classification"], "ambiguous")
