"""Offline checks for the CRM MCP and its private Google Sheets boundary."""

import asyncio
import json
import logging
import re
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

import crm_sheets
from crm_leads import CRMError, LEADS, LINKS, validate_config

ARGS = {"project": "demo", "date_from": "2026-12-01", "date_to": "2026-12-10"}
CLIENT = "98765432109876543210"
PRIVATE_MARKER = "fixture-contact@example.test"


def fixture_config():
    return validate_config({
        "spreadsheet_id": "synthetic-sheet",
        "dictionary_version": "fixture-v1",
        "projects": {"DEMO": "demo", "OTHER": "other"},
        "categories": ["cat-a", "cat-b", "cat-c", "cat-d", "cat-e", "cat-f", "cat-g", "cat-h"],
        "stages": {
            "QUAL-1": "cat-a", "QUAL-2": "cat-b", "OPEN": "cat-c", "TRASH": "cat-d",
            "DUP": "cat-e", "TEST": "cat-f", "CUSTOMER": "cat-g", "OTHER": "cat-h",
        },
        "archived_stages": ["ARCHIVED"],
        "qualified_stages": ["QUAL-1", "QUAL-2"],
        "test_category": "cat-f",
        "trash_category": "cat-d",
        "source_rules": [
            {"source": "WEB", "detail": "", "channel": "non_advertising"},
            {"source": "WEB", "detail": "PAID", "channel": "advertising"},
        ],
        "campaigns": [
            {"project": "demo", "account": "demo-cab", "campaign_id": "101", "ad_ids": ["201", "202"]},
            {"project": "demo", "account": "demo-cab", "campaign_id": "102", "ad_ids": ["203"]},
        ],
    })


def settings(config=None):
    return crm_sheets.Settings(config or fixture_config(), "fake-app", "fake-secret", "fake-refresh")


def lead(lead_id, stage="OPEN", source="WEB", detail="PAID", *, project="DEMO", client="", roistat="", utm=()):
    return [lead_id, "2026-12-04T15:00:00+03:00", project, stage, source, detail, roistat, client, *utm]


def link(lead_id, method, campaign, ad="", *, client="", roistat="", utm=()):
    return [lead_id, method, "demo-cab", campaign, ad, "fixture-proof", roistat, client, *utm]


class Fixture:
    def __init__(self):
        utm = ("yandex", "cpc", "fixture-campaign", "fixture-ad", "fixture-term")
        first = lead("lead-a", "QUAL-1", utm=utm)
        self.rows = [
            first, first.copy(), lead("lead-b", "QUAL-2", client=CLIENT), lead("lead-c", "TRASH", roistat="click-1"),
            lead("lead-d", "DUP"), lead("lead-e", "TEST"), lead("lead-f", "ARCHIVED", detail=""),
            lead("lead-g", "UNLISTED", source=PRIVATE_MARKER, detail=""),
            lead("lead-h", source="WEB", detail=""), lead("lead-i", project="OTHER"),
        ]
        self.links = [
            link("lead-a", "utm", "101", "201", utm=utm),
            link("lead-b", "client_id", "101", "202", client=CLIENT),
            link("lead-c", "roistat", "102", roistat="click-1"),
        ]
        self.calls = []
        self.manifest_calls = 0
        self.change = False
        self.token_scope = crm_sheets._READONLY_SCOPE
        self.wrong_file = False
        self.extra_row = False

    def manifest(self):
        return [
            ["snapshot_id", "fixture-snapshot"], ["schema_version", "1"], ["state", "published"],
            ["exported_at", "2026-12-11T01:00:00+03:00"], ["timezone", "Europe/Moscow"],
            ["date_from", ARGS["date_from"]], ["date_to", ARGS["date_to"]], ["dictionary_version", "fixture-v1"],
            ["lead_rows", str(len(self.rows))], ["link_rows", str(len(self.links))],
        ]

    def respond(self, request):
        self.calls.append((request.method, request.url.host, request.url.path))
        if str(request.url) == crm_sheets._OAUTH_URL:
            assert request.method == "POST"
            assert parse_qs(request.content.decode()) == {
                "client_id": ["fake-app"], "client_secret": ["fake-secret"],
                "refresh_token": ["fake-refresh"], "grant_type": ["refresh_token"],
            }
            return httpx.Response(200, json={
                "token_type": "Bearer", "access_token": "fixture-access", "scope": self.token_scope,
            })
        assert request.method == "GET"
        assert request.url.host == "sheets.googleapis.com"
        assert request.url.path == "/v4/spreadsheets/synthetic-sheet/values:batchGet"
        assert request.headers["authorization"] == "Bearer fixture-access"
        assert request.url.params["valueRenderOption"] == "FORMULA"
        ranges = request.url.params.get_list("ranges")
        batches = []
        for cursor in ranges:
            sheet, start, end = re.fullmatch(r"(manifest|leads|links)!A(\d+):[BM](\d+)", cursor).groups()
            rows = {
                "manifest": self.manifest(),
                "leads": [list(LEADS), *self.rows],
                "links": [list(LINKS), *self.links],
            }[sheet]
            if sheet == "manifest":
                self.manifest_calls += 1
                if self.change and self.manifest_calls == 2:
                    rows[0][1] = "next-snapshot"
            if sheet == "leads" and self.extra_row:
                rows.append(lead("extra"))
            batches.append({"range": cursor, "majorDimension": "ROWS", "values": rows[int(start) - 1:int(end)]})
        return httpx.Response(200, json={
            "spreadsheetId": "foreign-sheet" if self.wrong_file else "synthetic-sheet",
            "valueRanges": batches,
        })


class CRMTest(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def connect(self, fixture, config=None):
        server = crm_sheets.create_server(settings(config), transport=httpx.MockTransport(fixture.respond))
        async with create_connected_server_and_client_session(server) as session:
            yield session

    async def test_stdio_aggregates_all_channels_and_three_attribution_methods(self):
        params = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).resolve()), "--fixture-server"])
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            self.assertEqual(len(tools), 1)
            self.assertEqual(tools[0].name, "crm_lead_quality_report")
            self.assertTrue(tools[0].annotations.readOnlyHint)
            result = await session.call_tool(tools[0].name, ARGS)
        self.assertFalse(result.isError, result.content)
        text = result.content[0].text
        report = json.loads(text)
        self.assertEqual(report["quality"], {
            "gross_leads": 7, "qualified_leads": 2, "trash_leads": 1,
            "qualified_share": 2 / 7, "trash_share": 1 / 7, "gross_cpl": None, "qualified_cpl": None,
        })
        self.assertEqual({key: value["gross_leads"] for key, value in report["channels"].items()}, {
            "advertising": 4, "non_advertising": 2, "unknown": 1,
        })
        self.assertEqual(len(report["distribution"]["categories"]), 8)
        self.assertEqual(report["distribution"]["categories"]["cat-f"], 1)
        self.assertEqual(report["distribution"]["archived_stage"], 1)
        self.assertEqual(report["distribution"]["unknown_stage"], 1)
        attribution = report["attribution"]
        self.assertEqual(attribution["statuses"], {"matched": 3, "ambiguous": 0, "unmatched": 0, "no_evidence": 4})
        self.assertEqual(attribution["advertising_without_campaign"], 1)
        self.assertEqual(attribution["confirmed_methods"], {"utm": 1, "client_id": 1, "roistat": 1})
        first, second = attribution["campaigns"]
        self.assertEqual(first["qualified_leads"], 2)
        self.assertEqual([ad["ad_id"] for ad in first["ads"]], ["201", "202"])
        self.assertEqual(second["without_ad"], 1)
        for secret in (CLIENT, PRIVATE_MARKER, "lead-a", "fixture-proof", "synthetic-sheet", "fixture-campaign"):
            self.assertNotIn(secret, text)

    async def test_missing_evidence_and_conflicts_do_not_fabricate_attribution(self):
        fixture = Fixture()
        fixture.rows.append(lead("lead-z", utm=("yandex", "cpc", "fixture-campaign", "fixture-ad")))
        fixture.links.append(link("lead-b", "client_id", "102", client=CLIENT))
        fixture.rows.append(lead("lead-h", "QUAL-1", detail=""))
        async with self.connect(fixture) as session:
            result = await session.call_tool("crm_lead_quality_report", ARGS)
        self.assertFalse(result.isError, result.content)
        report = json.loads(result.content[0].text)
        self.assertIsNone(report["quality"]["qualified_leads"])
        self.assertEqual(report["quality"]["gross_leads"], 8)
        self.assertEqual(report["coverage"]["conflicting_leads"], 1)
        self.assertEqual(report["attribution"]["statuses"]["unmatched"], 1)
        self.assertEqual(report["attribution"]["statuses"]["ambiguous"], 1)
        self.assertEqual(report["attribution"]["advertising_without_campaign"], 3)

    async def test_campaign_costs_need_approved_matching_spend_and_complete_attribution(self):
        fixture = Fixture()
        config = fixture_config()
        config["spend"] = [{
            **ARGS, "account": "demo-cab", "campaign_id": "101", "amount": "100.00", "currency": "RUB",
            "vat": "included",
        }]
        async with self.connect(fixture, validate_config(config)) as session:
            result = await session.call_tool("crm_lead_quality_report", ARGS)
            parsed = json.loads(result.content[0].text)
            self.assertEqual(parsed["attribution"]["campaigns"][0]["cost_status"], "incomplete_attribution")
            self.assertIsNone(parsed["attribution"]["campaigns"][0]["gross_cpl"])
            fixture.rows = [row for row in fixture.rows if row[0] not in {"lead-d", "lead-g"}]
            result = await session.call_tool("crm_lead_quality_report", ARGS)
            campaign = json.loads(result.content[0].text)["attribution"]["campaigns"][0]
            self.assertEqual(campaign["gross_cpl"], "50.00")
            self.assertEqual(campaign["qualified_cpl"], "50.00")

    async def test_wrong_range_scope_and_untrusted_inputs_fail_safely(self):
        fixture = Fixture()
        async with self.connect(fixture) as session:
            for tool, params in [
                ("crm_update", ARGS),
                ("crm_lead_quality_report", {**ARGS, "project": "foreign"}),
                ("crm_lead_quality_report", {**ARGS, "range": "Private!A:Z"}),
                ("crm_lead_quality_report", {**ARGS, "date_from": "2026-02-31"}),
            ]:
                result = await session.call_tool(tool, params)
                self.assertTrue(result.isError)
            self.assertEqual(fixture.calls, [])
            result = await session.call_tool("crm_lead_quality_report", {**ARGS, "date_from": "2026-11-30"})
            self.assertTrue(result.isError)
            self.assertEqual(len(fixture.calls), 2)

        for modify in (
            lambda item: setattr(item, "change", True),
            lambda item: setattr(item, "wrong_file", True),
            lambda item: setattr(item, "token_scope", "https://www.googleapis.com/auth/spreadsheets"),
            lambda item: setattr(item, "extra_row", True),
            lambda item: item.rows[2].__setitem__(7, 98765432109876540000),
            lambda item: item.rows[1].__setitem__(4, "=FORMULA()"),
            lambda item: item.links[0].__setitem__(3, "999"),
            lambda item: item.links[1].__setitem__(7, "1234"),
        ):
            fixture = Fixture()
            modify(fixture)
            async with self.connect(fixture) as session:
                result = await session.call_tool("crm_lead_quality_report", ARGS)
                self.assertTrue(result.isError)
                self.assertNotIn(PRIVATE_MARKER, result.content[0].text)
                self.assertNotIn("fake-secret", result.content[0].text)

    def test_private_config_and_two_exact_qualified_stages(self):
        config = fixture_config()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            env = {
                "YD_CRM_CONFIG_FILE": str(path), "YD_CRM_GOOGLE_CLIENT_ID": "fake-app",
                "YD_CRM_GOOGLE_CLIENT_SECRET": "fake-secret", "YD_CRM_GOOGLE_REFRESH_TOKEN": "fake-refresh",
            }
            self.assertEqual(crm_sheets.Settings.from_env(env).config, config)
            path.chmod(0o644)
            with self.assertRaises(CRMError):
                crm_sheets.Settings.from_env(env)
        for stages in (["QUAL-1"], ["QUAL-1", "TEST"], ["QUAL-1", "NOT-DEFINED"]):
            with self.assertRaises(CRMError):
                validate_config({**config, "qualified_stages": stages})


if __name__ == "__main__":
    if sys.argv[1:] == ["--fixture-server"]:
        logging.disable(logging.CRITICAL)
        asyncio.run(crm_sheets.run(settings(), transport=httpx.MockTransport(Fixture().respond)))
    else:
        unittest.main()
