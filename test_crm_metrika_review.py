"""Offline checks for ambiguous Metrika candidate evidence."""
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx

from crm_metrika_review import PublicHTTPSConnection, _TAG, pilot_counters, review
from test_crm_sheets import settings


class MetrikaReviewTest(unittest.IsolatedAsyncioTestCase):
    async def test_pilot_goals_and_overlap_are_kept_separate(self):
        day = date(2026, 12, 4)
        key = ("demo", "demo-cab", 101)
        rows = [(key, [202, 303], [("example.test", "/landing")], 0)]
        pilot = pilot_counters({
            "landings": {"pilot": {"product": "mysnab"}},
            "scopes": {"pilot": {"landing": "pilot", "counters": {"main": []}},
                       "direct": {"counters": {}}},
            "counters": {"main": {"id": 404}},
        })
        seen = []

        def upstream(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.headers["authorization"], "OAuth fixture")
            if request.url.path.endswith("/goals"):
                return httpx.Response(200, json={"goals": [{"id": 123, "type": "action", "name": "fixture"}]})
            if request.url.path == "/stat/v1/data":
                seen.append(int(request.url.params["id"]))
                self.assertIn("lastDirectClickOrder==101", request.url.params["filters"])
                self.assertIn("startURLPath=='/landing'", request.url.params["filters"])
                return httpx.Response(200, json={"data": [{"metrics": [9]}], "sampled": False, "total_rows": 1})
            counter = int(request.url.path.split("/")[-1])
            return httpx.Response(200, json={"counter": {"id": counter, "site": "example.test"}})

        with tempfile.TemporaryDirectory() as root, redirect_stdout(io.StringIO()):
            target = Path(root) / "review.json"
            result = await review(
                {key: settings().registry.scopes["demo-cab"]}, rows, pilot, "fixture", day, day, target,
                transport=httpx.MockTransport(upstream), inspect_page=lambda *_: {202, 303},
            )
            self.assertEqual(result["findings"][0]["status"], "overlap_possible")
            self.assertEqual(result["aggregation"], "do_not_sum_across_counters")
            self.assertEqual(result["mysnab_pilot_ids"], [404])
            self.assertEqual(result["access"][404]["goals"][0]["id"], 123)
            self.assertEqual(sorted(seen), [202, 303])
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_static_markers_and_private_destination(self):
        self.assertEqual(_TAG.findall("ym(202, 'init', {});"), [("202", "", "")])
        self.assertEqual(_TAG.findall('https://mc.yandex.ru/watch/303'), [("", "", "303")])
        with patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("127.0.0.1", 443))]), \
                patch("socket.create_connection") as connect:
            with self.assertRaises(ValueError):
                PublicHTTPSConnection("example.test").connect()
            connect.assert_not_called()
