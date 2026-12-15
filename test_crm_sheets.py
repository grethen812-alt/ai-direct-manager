"""Offline checks for the CRM MCP and its private Google Sheets boundary."""

import asyncio
import json
import logging
import re
import ssl
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

import crm_sheets
import crm_preflight
import crm_metrika_discover
import crm_metrika_verify
from crm_ad_sources import _utm_targets
from crm_leads import CRMError, LEADS, parse_manifest, review_ref, validate_config
from phase1_routing import Counter, Registry, Scope
from datetime import date

ARGS = {"project": "demo", "date_from": "2026-12-01", "date_to": "2026-12-10"}
CLIENT = "12345678901234567890"
PRIVATE_MARKER = "fixture-contact@example.test"
REVIEW_KEY = "a" * 64
UTM_FIRST = ("yandex", "cpc", "fixture-campaign", "fixture-ad", "fixture-term")
UTM_SECOND = ("yandex", "cpc", "other-campaign", "other-ad", "")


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
            {"project": "demo", "account": "demo-cab", "campaign_id": "101", "ad_ids": ["201", "202"], "currency": "RUB",
             "metrika_scope": "demo-cab", "metrika_timezone": "Europe/Moscow"},
            {"project": "demo", "account": "demo-cab", "campaign_id": "102", "ad_ids": ["203"], "currency": "RUB",
             "metrika_scope": "demo-cab", "metrika_timezone": "Europe/Moscow"},
        ],
    })


def settings(config=None):
    account = Scope(
        501, "fixture-login", "fixture-direct", "demo", "landing", (), (("example.test", "/landing"),),
        (101, 102), (101, 102), date(2026, 11, 1), date(2026, 12, 31),
        {202: Counter(202, "fixture-metrika", frozenset())},
    )
    registry = Registry({"demo-cab": account})
    return crm_sheets.Settings(config or fixture_config(), "fake-app", "fake-secret", "fake-refresh", REVIEW_KEY, registry)


def lead(lead_id, stage="OPEN", source="WEB", detail="PAID", *, project="DEMO", client="", roistat="", utm=()):
    return [lead_id, "2026-12-04T15:00:00+03:00", project, stage, source, detail, roistat, client, *utm]


class Fixture:
    def __init__(self):
        first = lead("lead-a", "QUAL-1", utm=UTM_FIRST)
        self.rows = [
            first, first.copy(), lead("lead-b", "QUAL-2", client=CLIENT, utm=UTM_SECOND),
            lead("lead-c", "TRASH", roistat="12345"),
            lead("lead-d", "DUP"), lead("lead-e", "TEST"), lead("lead-f", "ARCHIVED", detail=""),
            lead("lead-g", "UNLISTED", source=PRIVATE_MARKER, detail=""),
            lead("lead-h", source="WEB", detail=""), lead("lead-i", project="OTHER"),
            lead("lead-j", project=""), lead("lead-j", project=""),
        ]
        self.calls = []
        self.manifest_calls = 0
        self.change = False
        self.token_scope = crm_sheets._READONLY_SCOPE
        self.wrong_file = False
        self.extra_row = False
        self.conflicting_visits = False
        self.no_direct_costs = False
        self.visit_after_lead = False
        self.campaign_states = {101: "ON", 102: "ON"}
        self.state_requests = []
        self.cost_requests = []

    def yandex(self, request):
        path = request.url.path
        if request.url.host == "api.direct.yandex.com":
            assert request.headers["authorization"] == "Bearer fixture-direct"
            assert request.headers["Client-Login"] == "fixture-login"
            assert request.method == "POST"
            body = json.loads(request.content)
            if path == "/json/v5/clients":
                assert body == {"method": "get", "params": {"FieldNames": ["ClientId"]}}
                return httpx.Response(200, json={"result": {"Clients": [{"ClientId": 501}]}})
            if path == "/json/v501/campaigns":
                assert body["method"] == "get"
                assert body["params"]["FieldNames"] == ["Id", "State"]
                ids = body["params"]["SelectionCriteria"]["Ids"]
                self.state_requests.append(ids)
                return httpx.Response(200, json={"result": {"Campaigns": [
                    {"Id": campaign, "State": self.campaign_states[campaign]}
                    for campaign in ids if campaign in self.campaign_states
                ]}})
            if path == "/json/v5/reports":
                assert body["params"]["FieldNames"] == ["Date", "CampaignId", "Cost"]
                criteria = body["params"]["SelectionCriteria"]
                ids = criteria["Filter"][0]["Values"]
                assert set(ids) <= {"101", "102"}
                self.cost_requests.append((ids, criteria["DateFrom"], criteria["DateTo"]))
                if self.no_direct_costs:
                    return httpx.Response(403, text="fake-secret")
                costs = {"101": "100.00", "102": "10.00"}
                return httpx.Response(200, text="Date\tCampaignId\tCost\n" + "".join(
                    f"2026-12-04\t{campaign}\t{costs[campaign]}\n" for campaign in ids
                ),
                                      headers={"Content-Type": "text/tab-separated-values"})
            assert path == "/json/v501/ads" and body["method"] == "get"
            assert body["params"]["SelectionCriteria"]["CampaignIds"] == [101, 102]
            return httpx.Response(200, json={"result": {"Ads": [
                {"Id": 201, "CampaignId": 101, "TextAd": {"Href": "https://example.test/landing?utm_source=yandex"
                     "&utm_medium=cpc&utm_campaign=fixture-campaign&utm_content=fixture-ad&utm_term={keyword}"}},
                {"Id": 202, "CampaignId": 101, "TextAd": {"Href": "https://example.test/landing"}},
                {"Id": 203, "CampaignId": 102},
            ]}})
        assert request.url.host == "api-metrika.yandex.net" and request.method == "GET"
        assert request.headers["authorization"] == "OAuth fixture-metrika"
        query = request.url.params
        assert query["id"] == "202"
        filters = query["filters"]
        assert "ym:s:startURLDomain=='example.test' AND ym:s:startURLPath=='/landing'" in filters
        order = re.search(r"lastDirectClickOrder==(\d+)", filters)[1]
        rows = []
        if "clientID==" in filters and (order == "101" or self.conflicting_visits):
            assert f"clientID=={CLIENT}" in filters
            rows.append({"dimensions": [
                {"id": CLIENT}, {"name": "2026-12-05 12:00:00" if self.visit_after_lead else "2026-12-03 12:00:00"}, {"id": order},
                {"id": "202" if order == "101" else "203"},
                {"name": "https://example.test/landing?utm_source=yandex&utm_medium=cpc"
                         "&utm_campaign=other-campaign&utm_content=other-ad"},
            ]})
        if "roistat_visit=12345" in filters and order == "102":
            rows.append({"dimensions": [
                {"id": "123456789012345678"}, {"name": "2026-12-03 13:00:00"}, {"id": order}, {},
                {"name": "https://example.test/landing?roistat_visit=12345"},
            ]})
        return httpx.Response(200, json={"data": rows, "sampled": False, "total_rows": len(rows), "contains_sensitive_data": True})

    def manifest(self):
        return [
            ["snapshot_id", "fixture-snapshot"], ["schema_version", "1"], ["state", "published"],
            ["exported_at", "2026-12-11T01:00:00+03:00"], ["timezone", "Europe/Moscow"],
            ["date_from", ARGS["date_from"]], ["date_to", ARGS["date_to"]], ["dictionary_version", "fixture-v1"],
            ["lead_rows", str(len(self.rows))], ["link_rows", "0"],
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
        if request.url.host != "sheets.googleapis.com":
            return self.yandex(request)
        assert request.method == "GET"
        assert request.url.host == "sheets.googleapis.com"
        assert request.url.path == "/v4/spreadsheets/synthetic-sheet/values:batchGet"
        assert request.headers["authorization"] == "Bearer fixture-access"
        assert request.url.params["valueRenderOption"] == "FORMULA"
        ranges = request.url.params.get_list("ranges")
        batches = []
        for cursor in ranges:
            sheet, start, end = re.fullmatch(r"(manifest|leads)!A(\d+):[BM](\d+)", cursor).groups()
            rows = {
                "manifest": self.manifest(),
                "leads": [list(LEADS), *self.rows],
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


class MetrikaVerificationTest(unittest.IsolatedAsyncioTestCase):
    async def test_exact_filters_resume_and_manual_review(self):
        day = date(2026, 12, 4)
        candidate = {"account": "demo-cab", "state": "ON", "unresolved_destinations": 0,
                     "entry_pages": [{"domain": "example.test", "path": "/landing"}]}
        source = {"state": "review_required", "mode": "active", "summary": {"demo": {"selected_campaigns": 2}},
                  "candidates": {"demo": [{**candidate, "campaign_id": 101, "counter_ids": [202]},
                                          {**candidate, "campaign_id": 102, "counter_ids": [202, 303]}]}}
        calls = []

        def upstream(request):
            calls.append(request.url.path)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.headers["authorization"], "OAuth fake-token")
            if request.url.path == "/management/v1/counter/202":
                return httpx.Response(200, json={"counter": {"id": 202, "name": "private name"}})
            self.assertEqual(request.url.path, "/stat/v1/data")
            self.assertEqual(request.url.params["id"], "202")
            self.assertEqual(request.url.params["filters"],
                             "(ym:s:lastDirectClickOrder==101) AND "
                             "((ym:s:startURLDomain=='example.test' AND ym:s:startURLPath=='/landing'))")
            return httpx.Response(200, json={"data": [{"metrics": [9]}], "sampled": False, "total_rows": 1,
                                             "contains_sensitive_data": True})

        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "review.json"
            kwargs = {"transport": httpx.MockTransport(upstream)}
            tokens = [("YD_METRIKA_TOKEN", "fake-token")]
            first = await crm_metrika_verify.verify(settings(), source, day, day, tokens, output, **kwargs)
            self.assertEqual(first["summary"]["demo"], {"active": 2, "verified": 1, "ambiguous": 1})
            self.assertEqual([row["campaign_id"] for row in first["needs_confirmation"]], [102])
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("fake-token", output.read_text())
            self.assertNotIn("private name", output.read_text())
            second = await crm_metrika_verify.verify(settings(), source, day, day, tokens, output, **kwargs)
            self.assertEqual(first, second)
            self.assertEqual(calls, ["/management/v1/counter/202", "/stat/v1/data"])
            source["candidates"]["demo"][0]["entry_pages"][0]["path"] = "/landing?yclid=123"
            with self.assertRaises(CRMError):
                await crm_metrika_verify.verify(settings(), source, day, day, tokens, output, **kwargs)

    async def test_network_attempts_and_missing_evidence(self):
        day = date(2026, 12, 4)
        source = {"state": "review_required", "mode": "active", "summary": {"demo": {"selected_campaigns": 1}},
                  "candidates": {"demo": [{"account": "demo-cab", "campaign_id": 101, "state": "ON",
                                           "counter_ids": [202], "unresolved_destinations": 0,
                                           "entry_pages": [{"domain": "example.test", "path": "/landing"}]}]}}
        attempts = 0

        def upstream(request):
            nonlocal attempts
            if request.url.path == "/management/v1/counter/202":
                attempts += 1
                if attempts < 4:
                    raise httpx.ConnectTimeout("Synthetic timeout")
                return httpx.Response(200, json={"counter": {"id": 202}})
            return httpx.Response(200, json={"data": [{"metrics": [0]}], "sampled": False, "total_rows": 1})

        with tempfile.TemporaryDirectory() as root, patch("crm_network.asyncio.sleep", new_callable=AsyncMock) as sleep:
            output = Path(root) / "review.json"
            kwargs = {"transport": httpx.MockTransport(upstream)}
            empty = await crm_metrika_verify.verify(settings(), source, day, day, [], output, **kwargs)
            self.assertEqual(empty["results"][0]["status"], "credentials_unavailable")
            result = await crm_metrika_verify.verify(
                settings(), source, day, day, [("YD_METRIKA_TOKEN", "fake-token")], output, **kwargs,
            )
            self.assertEqual(result["results"][0]["status"], "no_complete_visit_evidence")
            self.assertEqual(result["needs_confirmation"], [])
            self.assertEqual(attempts, 4)
            self.assertEqual(sleep.await_count, 3)


class CRMTest(unittest.IsolatedAsyncioTestCase):
    async def test_published_retries_google_oauth_and_sheets_connect_timeouts(self):
        fixture = Fixture()
        failures = {"oauth2.googleapis.com", "sheets.googleapis.com"}

        def responder(request):
            if request.url.host in failures:
                failures.remove(request.url.host)
                raise httpx.ConnectTimeout("private-network-message", request=request)
            return fixture.respond(request)

        messages = []
        with patch("crm_sheets.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await crm_preflight.check_published(
                settings(), transport=httpx.MockTransport(responder), progress=messages.append,
            )
        self.assertEqual(result["state"], "published")
        self.assertEqual([call.args for call in sleep.await_args_list], [(1,), (1,)])
        self.assertIn("[CRM] Доступ по сохранённому Google OAuth: попытка 2", messages)
        self.assertIn("[CRM] Чтение manifest: попытка 2", messages)
        self.assertNotIn("private-network-message", " ".join(messages))

    async def test_google_retry_caps_attempts_and_skips_http_and_certificate_errors(self):
        for failure, expected, message in (
            ("timeout", 4, "ConnectTimeout"),
            ("tls-wait-read", 4, "ConnectTimeout"),
            ("tls-wait-write", 4, "ConnectTimeout"),
            ("certificate", 1, "ConnectError"),
            ("denied", 1, "Google API"),
        ):
            with self.subTest(failure=failure):
                attempts = []

                def responder(request):
                    attempts.append(request)
                    if failure == "denied":
                        return httpx.Response(403, text="hidden-content")
                    if failure == "certificate":
                        raise httpx.ConnectError("hidden-content") from ssl.SSLCertVerificationError("fixture")
                    if failure == "tls-wait-read":
                        raise httpx.ConnectTimeout("hidden-content") from ssl.SSLWantReadError("fixture")
                    if failure == "tls-wait-write":
                        raise httpx.ConnectTimeout("hidden-content") from ssl.SSLWantWriteError("fixture")
                    raise httpx.ConnectTimeout("hidden-content")

                async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as client:
                    with patch("crm_sheets.asyncio.sleep", new_callable=AsyncMock):
                        with self.assertRaisesRegex(CRMError, message) as error:
                            await crm_sheets._access_token(client, settings())
                self.assertEqual(len(attempts), expected)
                self.assertNotIn("hidden-content", str(error.exception))

    async def test_published_preflight_checks_stability_and_keeps_roistat_samples_private(self):
        fixture = Fixture()
        transport = httpx.MockTransport(fixture.respond)
        with tempfile.TemporaryDirectory() as directory:
            samples = Path(directory) / "roistat.json"
            result = await crm_preflight.check_published(settings(), transport=transport, roistat_review=samples)
            self.assertEqual(result["state"], "published")
            self.assertEqual(result["rows"], len(fixture.rows))
            self.assertEqual(result["roistat_candidates"], {"demo": 1})
            selected = json.loads(samples.read_text())["demo"][0]
            self.assertEqual(selected["visit_candidate"], "12345")
            self.assertNotIn("lead-c", samples.read_text())
            self.assertEqual(samples.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("12345", json.dumps(result))
        unstable = Fixture()
        unstable.change = True
        with self.assertRaises(CRMError):
            await crm_preflight.check_published(settings(), transport=httpx.MockTransport(unstable.respond))

    async def test_metrika_discovery_uses_allowed_campaigns_and_drops_url_parameters(self):
        paths = []
        progress = []

        def responder(request):
            self.assertEqual(request.method, "POST")
            body = json.loads(request.content)
            self.assertEqual(body["method"], "get")
            path = request.url.path
            paths.append(path)
            if path.endswith("/clients"):
                return httpx.Response(200, json={"result": {"Clients": [{"ClientId": 501}]}})
            if path.endswith("/campaigns"):
                self.assertEqual(body["params"]["SelectionCriteria"], {"Ids": [101, 102]})
                self.assertEqual(body["params"]["UnifiedCampaignFieldNames"],
                                 ["CounterIds", "BiddingStrategy", "PriorityGoals"])
                if paths.count(path) == 1:
                    raise httpx.ConnectTimeout("private-network-message") from ssl.SSLWantReadError("fixture")
                return httpx.Response(200, json={"result": {"Campaigns": [
                    {"Id": 101, "State": "ON", "Type": "UNIFIED_CAMPAIGN",
                     "UnifiedCampaign": {"CounterIds": {"Items": [202]}}},
                    {"Id": 102, "State": "ARCHIVED", "Type": "TEXT_CAMPAIGN"},
                ]}})
            self.assertEqual(body["params"]["SelectionCriteria"], {"CampaignIds": [101, 102]})
            return httpx.Response(200, json={"result": {"Ads": [
                {"Id": 201, "CampaignId": 101, "TextAd": {"Href": "https://example.test/landing?token=redact"}},
                {"Id": 203, "CampaignId": 102, "TextAd": {"Href": "https://example.test/{dynamic}"}},
            ]}})

        with patch("crm_metrika_discover.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await crm_metrika_discover.discover(
                settings(), date(2026, 12, 4), transport=httpx.MockTransport(responder), progress=progress.append,
            )
        self.assertEqual(result["state"], "review_required")
        self.assertEqual(result["summary"]["demo"]["with_counter_and_landing"], 1)
        self.assertEqual(result["summary"]["demo"]["without_landing"], 1)
        self.assertEqual(result["candidates"]["demo"][0]["entry_pages"],
                         [{"domain": "example.test", "path": "/landing"}])
        self.assertNotIn("redact", json.dumps(result))
        self.assertEqual(paths, [
            "/json/v5/clients", "/json/v501/campaigns", "/json/v501/campaigns", "/json/v501/ads",
        ])
        sleep.assert_awaited_once_with(1)
        self.assertTrue(any("попытка 2/4" in line for line in progress))
        self.assertNotIn("private-network-message", " ".join(progress))

    async def test_active_discovery_refreshes_states_and_reads_only_new_active_campaigns(self):
        state = {101: "ON", 102: "ARCHIVED"}
        fields_requested = []

        def responder(request):
            params = json.loads(request.content)["params"]
            if request.url.path.endswith("/clients"):
                return httpx.Response(200, json={"result": {"Clients": [{"ClientId": 501}]}})
            ids = params["SelectionCriteria"].get("Ids", params["SelectionCriteria"].get("CampaignIds"))
            if request.url.path.endswith("/campaigns"):
                metadata = "UnifiedCampaignFieldNames" in params
                fields_requested.append(("metadata" if metadata else "state", ids))
                return httpx.Response(200, json={"result": {"Campaigns": [
                    {"Id": campaign, "State": state[campaign], "Type": "UNIFIED_CAMPAIGN",
                     "UnifiedCampaign": {"CounterIds": {"Items": [202]}}} for campaign in ids
                ]}})
            fields_requested.append(("ads", ids))
            return httpx.Response(200, json={"result": {"Ads": []}})

        transport = httpx.MockTransport(responder)
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "active.json"
            first = await crm_metrika_discover.discover(
                settings(), date(2026, 12, 4), checkpoint=checkpoint, mode="active", transport=transport,
            )
            self.assertEqual(first["summary"]["demo"]["selected_campaigns"], 1)
            self.assertEqual(fields_requested, [("state", [101, 102]), ("metadata", [101]), ("ads", [101])])
            fields_requested.clear()
            state[102] = "ON"
            resumed = await crm_metrika_discover.discover(
                settings(), date(2026, 12, 4), checkpoint=checkpoint, mode="active", transport=transport,
            )
            self.assertEqual(resumed["summary"]["demo"]["selected_campaigns"], 2)
            self.assertEqual(fields_requested, [("state", [101, 102]), ("metadata", [102]), ("ads", [102])])
        fields_requested.clear()
        state[102] = "ARCHIVED"
        requested = await crm_metrika_discover.discover(
            settings(), date(2026, 12, 4), campaign_ids=[102], transport=transport,
        )
        self.assertEqual(requested["candidates"]["demo"][0]["state"], "ARCHIVED")
        self.assertEqual(fields_requested, [("metadata", [102]), ("ads", [102])])

    async def test_audit_collects_metadata_for_selected_campaigns_without_a_metrika_scope(self):
        cfg = settings()
        selected = {("demo-cab", "101"): "ON"}
        item = cfg.config["campaigns"][0]
        item.pop("metrika_scope")
        with patch("crm_metrika_discover.discovery_for_scope", new_callable=AsyncMock) as discovery:
            discovery.return_value = [{
                "account": "demo-cab", "campaign_id": 101, "counter_ids": [202],
                "entry_pages": [{"domain": "example.test", "path": "/landing"}],
            }]
            report = await crm_metrika_discover.audit_candidates(
                cfg.config, cfg.registry, "demo", date(2026, 12, 1), date(2026, 12, 10), selected, None,
            )
        self.assertEqual(discovery.await_args.args[1], [item])
        self.assertEqual(report, {"status": "review_required", "campaigns": [
            {"account": "demo-cab", "campaign_id": 101, "counter_candidates": 1, "landing_candidates": 1},
        ], "expected": 1})
        self.assertNotIn("example.test", json.dumps(report))

    async def test_metrika_discovery_reports_incomplete_without_retrying_denied_account(self):
        requests = []

        def responder(request):
            requests.append(request)
            return httpx.Response(403, text="hidden-content")

        result = await crm_metrika_discover.discover(
            settings(), date(2026, 12, 4), transport=httpx.MockTransport(responder),
        )
        self.assertEqual(len(requests), 1)
        self.assertEqual(result["state"], "incomplete")
        self.assertEqual(result["summary"]["demo"]["failed_campaigns"], 2)
        self.assertIn("HTTP 403", result["failures"]["demo/demo-cab"])
        self.assertNotIn("hidden-content", json.dumps(result))

    async def test_metrika_ads_batches_stop_at_ten_and_paginate_each_batch(self):
        cfg = settings()
        campaigns = list(range(101, 112))
        scope = replace(cfg.registry.scopes["demo-cab"], campaign_ids=tuple(campaigns),
                        direct_campaign_ids=tuple(campaigns))
        checks = []

        def responder(request):
            params = json.loads(request.content)["params"]
            if request.url.path.endswith("/clients"):
                return httpx.Response(200, json={"result": {"Clients": [{"ClientId": 501}]}})
            if request.url.path.endswith("/campaigns"):
                self.assertEqual(params["SelectionCriteria"]["Ids"], campaigns)
                return httpx.Response(200, json={"result": {"Campaigns": [
                    {"Id": campaign, "Type": "UNIFIED_CAMPAIGN", "State": "ON"} for campaign in campaigns
                ]}})
            ids = params["SelectionCriteria"]["CampaignIds"]
            offset = params["Page"]["Offset"]
            checks.append((ids, offset))
            self.assertLessEqual(len(ids), 10)
            self.assertEqual(params["CpmVideoAdBuilderAdFieldNames"], ["Href"])
            result = {"Ads": [{"CampaignId": ids[0], "Id": 1000 + offset,
                               "CpmVideoAdBuilderAd": {"Href": "https://example.test/video"}}]}
            if ids == campaigns[:10] and offset == 0:
                result["LimitedBy"] = 1
            return httpx.Response(200, json={"result": result})

        entries = await crm_metrika_discover.discovery_for_scope(
            scope, [{"account": "demo-cab", "campaign_id": str(campaign), "ad_ids": []} for campaign in campaigns],
            httpx.MockTransport(responder),
        )
        self.assertEqual(checks, [(campaigns[:10], 0), (campaigns[:10], 1), (campaigns[10:], 0)])
        self.assertEqual(entries[0]["entry_pages"], [{"domain": "example.test", "path": "/video"}])
        self.assertEqual(entries[-1]["entry_pages"], [{"domain": "example.test", "path": "/video"}])

    async def test_metrika_discovery_keeps_ads_api_code_without_error_body(self):
        fixture = Fixture()

        def responder(request):
            if request.url.path.endswith("/campaigns"):
                return httpx.Response(200, json={"result": {"Campaigns": [
                    {"Id": i, "Type": "UNIFIED_CAMPAIGN", "State": "ON"} for i in (101, 102)
                ]}})
            if request.url.path.endswith("/ads"):
                return httpx.Response(200, json={"error": {
                    "error_code": 8000, "error_detail": PRIVATE_MARKER,
                }})
            return fixture.respond(request)

        result = await crm_metrika_discover.discover(
            settings(), date(2026, 12, 4), transport=httpx.MockTransport(responder),
        )
        self.assertIn("Ads.get: ошибка API 8000", result["failures"]["demo/demo-cab"])
        self.assertNotIn(PRIVATE_MARKER, json.dumps(result))

    async def test_metrika_discovery_resumes_completed_scopes_and_retries_only_pending_scopes(self):
        cfg = fixture_config()
        original = settings(cfg)
        other_scope = replace(original.registry.scopes["demo-cab"], client_id=509, product="other",
                              campaign_ids=(309,), direct_campaign_ids=(309,), counters={})
        cfg["campaigns"].append({"project": "other", "account": "other-cab", "campaign_id": "309", "ad_ids": []})
        cfg = replace(original, registry=Registry({**original.registry.scopes, "other-cab": other_scope}))
        visits = []
        interrupted, failures = True, 1

        async def collect(scope, items, transport=None, progress=None):
            nonlocal failures
            visits.append(scope.client_id)
            if scope.client_id == 509:
                if interrupted:
                    await asyncio.Future()
                if failures:
                    failures -= 1
                    raise crm_metrika_discover.RetryableScope("Временный сбой")
            return [{"account": item["account"], "campaign_id": int(item["campaign_id"]),
                     "counter_ids": [202], "entry_pages": [{"domain": "example.test", "path": "/landing"}],
                     "unresolved_destinations": 0} for item in items]

        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "results.json"
            with patch("crm_metrika_discover.discovery_for_scope", side_effect=collect):
                initial = await crm_metrika_discover.discover(
                    cfg, date(2026, 12, 4), checkpoint=checkpoint, deadline=0.25,
                )
                self.assertEqual(initial["state"], "incomplete")
                self.assertTrue(initial["deadline_reached"])
                self.assertEqual(initial["summary"]["other"]["failed_campaigns"], 1)
                saved = json.loads(checkpoint.read_text())
                self.assertEqual(set(saved["completed"]), {"demo/demo-cab"})
                self.assertEqual(checkpoint.stat().st_mode & 0o777, 0o600)
                interrupted = False
                resumed = await crm_metrika_discover.discover(
                    cfg, date(2026, 12, 4), checkpoint=checkpoint, delays=(0,),
                )
                self.assertEqual(resumed["state"], "review_required")
                self.assertEqual(resumed["resumed_scopes"], 1)
                self.assertEqual(visits, [501, 509, 509, 509])
                with self.assertRaises(CRMError):
                    await crm_metrika_discover.discover(cfg, date(2026, 12, 5), checkpoint=checkpoint)

    async def test_incomplete_ad_evidence_keeps_crm_counts_and_suppresses_campaign_conclusions(self):
        fixture = Fixture()

        def responder(request):
            if request.url.path.endswith("/ads"):
                return httpx.Response(403)
            return fixture.respond(request)

        report = json.loads(await crm_sheets._report(settings(), ARGS, httpx.MockTransport(responder)))
        self.assertEqual(report["quality"]["gross_leads"], 7)
        selection = report["attribution"]["campaign_selection"]
        self.assertEqual(selection["attribution_status"], "incomplete")
        for key in ("gross_leads", "qualified_leads", "gross_cpl", "qualified_cpl"):
            self.assertIsNone(selection["quality"][key])
        self.assertIn({"source": "utm", "status": "incomplete"}, report["coverage"]["limitations"])

    async def test_audit_retries_direct_and_metrika_reads_after_network_failure(self):
        fixture = Fixture()
        failures = {"api.direct.yandex.com", "api-metrika.yandex.net"}

        def responder(request):
            if request.url.host in failures:
                failures.remove(request.url.host)
                raise httpx.ReadTimeout("private-network-message")
            return fixture.respond(request)

        with patch("crm_network.asyncio.sleep", new_callable=AsyncMock) as sleep:
            report = json.loads(await crm_sheets._report(settings(), ARGS, httpx.MockTransport(responder)))
        self.assertEqual([call.args for call in sleep.await_args_list], [(1,), (1,)])
        self.assertEqual(report["coverage"]["ad_sources"]["metrika"], "available")
        self.assertEqual(report["attribution"]["campaign_selection"]["attribution_status"], "available")

    def test_source_review_counts_unique_nontest_leads_and_flags_conflicts(self):
        blank = ("demo", date(2026, 12, 4), "unknown")

        def variant(source, stage="OPEN", detail="", roistat=""):
            return (*blank, ("", "", "", stage, source, detail, roistat, "", "", "", "", "", ""))

        leads = {
            "first": {variant("organic")},
            "second": {variant("direct8_search_123_fixture")},
            "third": {variant("Веб-сайт", detail="one"), variant("Веб-сайт", detail="two")},
            "fourth": {variant("organic"), variant("Веб-сайт")},
            "fifth": {variant("unclassified-marker")},
            "sixth": {variant("other-marker", roistat="10001")},
            "test": {variant("organic", stage="TEST")},
            "\x002": {variant("organic")},
        }
        data = crm_preflight.source_review(leads, {"TEST"})
        self.assertEqual({row["source"]: (row["leads"], row["proposed_channel"]) for row in data["sources"]}, {
            "organic": (1, "non_advertising"),
            "direct8_search_123_fixture": (1, "advertising"),
            "Веб-сайт": (1, "unknown"),
            "unclassified-marker": (1, "unknown"),
            "other-marker": (1, "unknown"),
        })
        self.assertEqual(data["needs_confirmation"], [{"source": "unclassified-marker", "leads": 1}])
        self.assertEqual(data["pending_evidence"], [{"source": "other-marker", "leads": 1}])
        self.assertEqual(data["diagnostic"], {
            "invalid_id_rows": 1, "test_leads": 1, "leads_with_conflicting_source_detail": 1,
            "leads_with_conflicting_source_or_test_stage": 1,
        })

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
            "quality_leads": 6, "quality_leads_provisional": True, "quality_cpl": None,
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
        self.assertEqual(attribution["confirmed_methods"], {"utm": 2, "client_id": 1, "roistat": 1})
        first, second = attribution["campaigns"]
        self.assertEqual(first["qualified_leads"], 2)
        self.assertEqual([ad["ad_id"] for ad in first["ads"]], ["201", "202"])
        self.assertEqual(second["without_ad"], 1)
        self.assertEqual(report["coverage"]["leads_without_project"], 1)
        self.assertEqual(report["review_total"], 2)
        self.assertCountEqual(report["review"], [
            {"lead_ref": review_ref(REVIEW_KEY, "lead-d"), "reason": "no_evidence"},
            {"lead_ref": review_ref(REVIEW_KEY, "lead-g"), "reason": "no_evidence"},
        ])
        for secret in (CLIENT, PRIVATE_MARKER, "lead-a", "fixture-proof", "synthetic-sheet", "fixture-campaign"):
            self.assertNotIn(secret, text)

    async def test_source_policy_keeps_unknown_leads_and_separates_paid_channel_from_attribution(self):
        fixture = Fixture()
        fixture.rows = [
            lead("paid-tracked", "QUAL-1", source="Входящий звонок", detail="", utm=UTM_FIRST),
            lead("paid-no-campaign", "OPEN", source=":utm:example_cpc_spring", detail=""),
            lead("organic", "OPEN", source="SEO_Yandex_Search", detail=""),
            lead("contact", "QUAL-2", source="Свой контакт", detail=""),
            lead("composite", "OPEN", source="organic", detail="", utm=("yandex", "cpc")),
        ]
        config = validate_config({**fixture_config(), "source_marker_policy": "confirmed-markers-v1"})
        async with self.connect(fixture, config) as session:
            result = await session.call_tool("crm_lead_quality_report", ARGS)
        self.assertFalse(result.isError, result.content)
        report = json.loads(result.content[0].text)
        self.assertEqual(report["quality"]["gross_leads"], 5)
        self.assertEqual(report["quality"]["qualified_leads"], 2)
        self.assertEqual({key: value["gross_leads"] for key, value in report["channels"].items()}, {
            "advertising": 2, "non_advertising": 1, "unknown": 2,
        })
        self.assertEqual(report["attribution"]["without_confirmed_campaign"]["advertising"]["gross_leads"], 1)
        self.assertEqual(report["attribution"]["campaign_selection"]["quality"]["gross_leads"], 1)

    async def test_source_dictionary_reloads_and_historical_version_remains_available(self):
        fixture = Fixture()
        fixture.rows = [
            lead("linked", "QUAL-1", source="Local event", detail="", utm=UTM_FIRST),
            lead("unlinked", source="Local event", detail="", utm=("yandex", "cpc")),
            lead("new", source="New source", detail=""),
        ]
        transport = httpx.MockTransport(fixture.respond)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            store = root / "versions"

            def activate(version, kind):
                source.write_text(json.dumps({
                    "version": version,
                    "known_sources": ["Local event"],
                    "source_marker_policy": "confirmed-markers-v1",
                    "source_rules": [{"source": "Local event", "detail": "", "channel": "unknown", "source_kind": kind}],
                    "source_prefix_rules": [{"prefix": "local", "channel": "advertising"}],
                }))
                source.chmod(0o600)
                crm_preflight.install_dictionary(source, store)

            activate("sources-v1", "event")
            cfg = replace(settings(), source_dictionary_dir=store)
            first = json.loads(await crm_sheets._report(cfg, ARGS, transport))
            activate("sources-v2", "mailing")
            second = json.loads(await crm_sheets._report(cfg, ARGS, transport))
            historical = json.loads(await crm_sheets._report(
                cfg, {**ARGS, "source_dictionary_version": "sources-v1"}, transport,
            ))
            with self.assertRaises(CRMError):
                activate("sources-v1", "different")
            with self.assertRaises(CRMError):
                cfg.source_configuration("../sources-v1")
            from argparse import Namespace
            review_file = root / "review.json"
            preflight = await crm_preflight.check_sheets(cfg, Namespace(
                snapshot_id="fixture-snapshot", exported_at="2026-12-11",
                timezone="Europe/Moscow", rows=len(fixture.rows), review_file=review_file,
                date_from=ARGS["date_from"], date_to=ARGS["date_to"],
            ), transport=transport)
            self.assertEqual(json.loads(review_file.read_text())["new_sources"], [
                {"value": "New source", "leads": 1},
            ])
        self.assertEqual(first["source_dictionary"]["version"], "sources-v1")
        self.assertEqual(first["source_dictionary"], historical["source_dictionary"])
        self.assertEqual(first["crm_source_kinds"], historical["crm_source_kinds"])
        self.assertEqual(second["crm_source_kinds"]["mailing"]["gross_leads"], 2)
        self.assertEqual(second["crm_source_kinds"]["mailing"]["confirmed_advertising_leads"], 1)
        self.assertEqual(second["channels"]["advertising"]["gross_leads"], 1)
        self.assertEqual(second["channels"]["unknown"]["gross_leads"], 2)
        self.assertEqual(preflight["diagnostic"]["new_sources"], 1)
        self.assertEqual(preflight["diagnostic"]["unique_nontest_leads"], 3)

    async def test_missing_evidence_and_conflicts_do_not_fabricate_attribution(self):
        fixture = Fixture()
        fixture.rows.append(lead("lead-z", utm=("yandex", "cpc", "unmatched-campaign", "fixture-ad")))
        fixture.conflicting_visits = True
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

    async def test_campaign_costs_are_loaded_and_unavailable_source_stays_unknown(self):
        fixture = Fixture()
        async with self.connect(fixture) as session:
            result = await session.call_tool("crm_lead_quality_report", ARGS)
            parsed = json.loads(result.content[0].text)
            self.assertEqual(parsed["attribution"]["campaigns"][0]["cost_status"], "incomplete_attribution")
            self.assertEqual(parsed["attribution"]["campaigns"][0]["spend"]["amount"], "100.00")
            self.assertIsNone(parsed["attribution"]["campaigns"][0]["gross_cpl"])
            fixture.rows = [row for row in fixture.rows if row[0] not in {"lead-d", "lead-g"}]
            result = await session.call_tool("crm_lead_quality_report", ARGS)
            campaign = json.loads(result.content[0].text)["attribution"]["campaigns"][0]
            self.assertEqual(campaign["gross_cpl"], "50.00")
            self.assertEqual(campaign["qualified_cpl"], "50.00")
            fixture.no_direct_costs = True
            result = await session.call_tool("crm_lead_quality_report", ARGS)
            parsed = json.loads(result.content[0].text)
            self.assertEqual(parsed["coverage"]["ad_sources"]["direct_spend"], "incomplete")
            self.assertIsNone(parsed["attribution"]["campaigns"][0]["spend"])

    async def test_invalid_lead_ids_stay_in_coverage_and_invalid_client_ids_keep_crm_counts(self):
        fixture = Fixture()
        fixture.rows[2][7] = "9.876543E+19"
        fixture.rows.append(lead("", "QUAL-2", detail=""))
        fixture.rows.append(lead(99, "OPEN", detail="", client="18446744073709551616"))
        async with self.connect(fixture) as session:
            result = await session.call_tool("crm_lead_quality_report", ARGS)
        self.assertFalse(result.isError, result.content)
        report = json.loads(result.content[0].text)
        self.assertEqual(report["quality"]["gross_leads"], 7)
        self.assertEqual(report["quality"]["qualified_leads"], 2)
        self.assertEqual(report["coverage"]["invalid_client_id_rows"], 2)
        self.assertEqual(report["coverage"]["invalid_lead_id_rows"], 2)
        self.assertEqual(report["coverage"]["invalid_lead_id_non_test_rows"], 2)
        self.assertTrue(report["coverage"]["deduplication_uncertain"])
        self.assertEqual(report["attribution"]["confirmed_methods"]["client_id"], 0)
        self.assertNotIn("9.876543E+19", result.content[0].text)

    async def test_campaign_selection_uses_fresh_states_and_same_period_and_ids_for_cpl(self):
        fixture = Fixture()
        fixture.rows = [row for row in fixture.rows if row[0] not in {"lead-d", "lead-g"}]
        fixture.campaign_states[102] = "ARCHIVED"
        async with self.connect(fixture) as session:
            active = await session.call_tool("crm_lead_quality_report", ARGS)
            archived = await session.call_tool("crm_lead_quality_report", {**ARGS, "campaign_ids": [102]})
            all_states = await session.call_tool("crm_lead_quality_report", {**ARGS, "campaign_mode": "all"})
            fixture.campaign_states = {101: "OFF", 102: "ARCHIVED"}
            stopped = await session.call_tool("crm_lead_quality_report", ARGS)
        expected = (
            (active, ["101"], "100.00", 2, "50.00", "50.00", 1),
            (archived, ["102"], "10.00", 1, "10.00", None, 2),
            (all_states, ["101", "102"], "110.00", 3, "36.67", "55.00", 0),
        )
        for result, ids, amount, gross, cpl, qualified_cpl, outside in expected:
            self.assertFalse(result.isError, result.content)
            attribution = json.loads(result.content[0].text)["attribution"]
            selection = attribution["campaign_selection"]
            self.assertEqual([row["campaign_id"] for row in attribution["campaigns"]], ids)
            self.assertEqual(selection["confirmed_outside_selection"]["gross_leads"], outside)
            self.assertEqual(selection["quality"]["spend"]["amount"], amount)
            self.assertEqual(selection["quality"]["gross_leads"], gross)
            self.assertEqual(selection["quality"]["gross_cpl"], cpl)
            self.assertEqual(selection["quality"]["qualified_cpl"], qualified_cpl)
        self.assertEqual(json.loads(archived.content[0].text)["attribution"]["campaigns"][0]["state"], "ARCHIVED")
        selection = json.loads(stopped.content[0].text)["attribution"]["campaign_selection"]
        self.assertEqual(selection["quality"]["cost_status"], "no_campaigns")
        self.assertEqual(fixture.state_requests, [[101, 102], [102], [101, 102], [101, 102]])
        self.assertEqual(fixture.cost_requests, [
            (ids, ARGS["date_from"], ARGS["date_to"]) for _, ids, *_ in expected
        ])

    async def test_unconfirmed_leads_and_cross_campaign_conflicts_stay_out_of_selection(self):
        fixture = Fixture()
        fixture.campaign_states[102] = "ARCHIVED"
        fixture.conflicting_visits = True
        async with self.connect(fixture) as session:
            result = await session.call_tool("crm_lead_quality_report", ARGS)
        self.assertFalse(result.isError, result.content)
        result = json.loads(result.content[0].text)
        attribution = result["attribution"]
        self.assertEqual(attribution["without_confirmed_campaign"]["advertising"]["gross_leads"], 2)
        self.assertEqual(attribution["campaign_selection"]["quality"]["gross_leads"], 1)
        self.assertEqual(attribution["campaign_selection"]["quality"]["cost_status"], "incomplete_attribution")
        self.assertIsNone(attribution["campaign_selection"]["quality"]["qualified_cpl"])

    async def test_unavailable_state_and_foreign_campaign_fail_closed(self):
        fixture = Fixture()
        async with self.connect(fixture) as session:
            for arguments in (
                {**ARGS, "campaign_ids": [999]},
                {**ARGS, "campaign_ids": [101], "campaign_mode": "all"},
                {**ARGS, "campaign_ids": [101, 101]},
            ):
                denied = await session.call_tool("crm_lead_quality_report", arguments)
                self.assertTrue(denied.isError)
            self.assertEqual(fixture.state_requests, [])
            del fixture.campaign_states[102]
            result = await session.call_tool("crm_lead_quality_report", ARGS)
        self.assertFalse(result.isError, result.content)
        attribution = json.loads(result.content[0].text)["attribution"]
        self.assertEqual(attribution["campaign_selection"]["status"], "incomplete")
        self.assertIsNone(attribution["campaign_selection"]["quality"])
        self.assertEqual(attribution["campaigns"], [])
        self.assertEqual(fixture.cost_requests, [])

    async def test_roistat_project_totals_stay_separate_and_private(self):
        fixture = Fixture()
        config = fixture_config()
        config["roistat_projects"] = {
            "demo": {"project_id": "907", "token_env": "YD_CRM_ROISTAT_SECRET_DEMO"},
        }
        cfg = replace(settings(validate_config(config)), roistat_tokens={"demo": "fixture-roistat"})
        calls = []

        def responder(request):
            if request.url.host != "cloud.roistat.com":
                return fixture.respond(request)
            calls.append(request)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.params.get_list("project"), ["907"])
            self.assertEqual(request.url.path, "/api/v1/project/analytics/data")
            self.assertEqual(request.headers["Api-key"], "fixture-roistat")
            self.assertEqual(json.loads(request.content), {
                "dimensions": ["marker_level_1"], "metrics": ["visits"],
                "period": {"from": "2026-12-01T00:00:00+0300", "to": "2026-12-10T23:59:59+0300"},
            })
            return httpx.Response(200, json={"status": "success", "data": [{
                "dateFrom": "2026-11-30T21:00:00+0000",
                "dateTo": "2026-12-10T20:59:59+0000",
                "mean": {"metrics": [{"metric_name": "visits", "value": "42"}]},
                "items": [{"unrequested": PRIVATE_MARKER}],
            }]})

        transport = httpx.MockTransport(responder)
        raw = await crm_sheets._report(cfg, ARGS, transport)
        results = json.loads(raw)
        self.assertEqual(results["roistat"], {"status": "available", "scope": "roistat_project", "visits": 42})
        self.assertEqual(results["quality"]["gross_leads"], 7)
        self.assertEqual(len(calls), 1)
        for value in (PRIVATE_MARKER, "fixture-roistat", '"907"'):
            self.assertNotIn(value, raw)
        result = json.loads(await crm_sheets._report(cfg, {**ARGS, "project": "other"}, transport))
        self.assertEqual(result["roistat"], {"status": "not_configured"})
        self.assertEqual(len(calls), 1)

    async def test_metrika_preflight_uses_campaign_and_landing_restrictions(self):
        def responder(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "api-metrika.yandex.net")
            self.assertEqual(request.url.params["id"], "202")
            self.assertEqual(request.url.params["metrics"], "ym:s:visits")
            filters = request.url.params["filters"]
            for value in ("lastDirectClickOrder==101", "lastDirectClickOrder==102",
                          "startURLDomain=='example.test'", "startURLPath=='/landing'"):
                self.assertIn(value, filters)
            return httpx.Response(200, json={
                "data": [{"metrics": [9]}], "total_rows": 1, "sampled": False, "contains_sensitive_data": False,
            })

        service_checks = await crm_preflight.check_services(
            settings(), ["demo", "missing"], date(2026, 12, 4), transport=httpx.MockTransport(responder),
        )
        self.assertEqual(service_checks["demo"], {
            "crm": "configured", "direct_campaigns": 2, "metrika_campaigns": 2,
            "metrika_scopes": 1, "metrika_verified": 1, "roistat": "not_configured",
        })
        self.assertEqual(service_checks["missing"], {"crm": "not_configured"})

    async def test_date_only_export_is_preserved_in_report(self):
        fixture = Fixture()
        original_manifest = fixture.manifest

        def date_only_manifest():
            return [[key, "2026-12-11" if key == "exported_at" else value]
                    for key, value in original_manifest()]

        fixture.manifest = date_only_manifest
        async with self.connect(fixture) as session:
            result = await session.call_tool("crm_lead_quality_report", ARGS)
        self.assertFalse(result.isError, result.content)
        report = json.loads(result.content[0].text)
        self.assertEqual(report["exported_at"], "2026-12-11")
        self.assertEqual(report["exported_at_precision"], "date")

    def test_manifest_export_precision_and_period(self):
        manifest = dict(Fixture().manifest())
        version = manifest["dictionary_version"]
        for export, expected in (
            ("2026-12-10", "2026-12-10"),
            ("2026-12-09T22:00:00Z", "2026-12-09T22:00:00+00:00"),
            ("2026-12-09", None),
            ("2026-02-30", None),
            ("2026-12-11T09:00:00", None),
        ):
            with self.subTest(export=export):
                table = [[key, value] for key, value in {**manifest, "exported_at": export}.items()]
                if expected is None:
                    with self.assertRaises(CRMError):
                        parse_manifest(table, version)
                else:
                    self.assertEqual(parse_manifest(table, version)[3].isoformat(), expected)

    async def test_read_only_preflight_builds_manifest_and_counts_distinct_cabinets(self):
        fixture = Fixture()
        transport = httpx.MockTransport(fixture.respond)
        cfg = settings()
        self.assertEqual(await crm_preflight.check_direct(
            Registry({"one": cfg.registry.scopes["demo-cab"], "alias": cfg.registry.scopes["demo-cab"]}), 7,
            transport=transport,
        ), {"expected": 7, "configured": 1, "verified": 1, "passed": False})
        from argparse import Namespace
        with tempfile.TemporaryDirectory() as directory:
            manifest_file = Path(directory) / "manifest.tsv"
            result = await crm_preflight.check_sheets(cfg, Namespace(
                snapshot_id="fixture-snapshot", exported_at="2026-12-11",
                timezone="Europe/Moscow", rows=len(fixture.rows), manifest_file=manifest_file,
                date_from=ARGS["date_from"], date_to=ARGS["date_to"],
            ), transport=transport)
            self.assertEqual(manifest_file.stat().st_mode & 0o777, 0o600)
            self.assertIn("state\tpreparing\n", manifest_file.read_text())
        self.assertEqual(result["rows"], len(fixture.rows))
        self.assertEqual(result["diagnostic"]["exact_duplicate_rows"], 2)
        self.assertEqual(result["diagnostic"]["no_project_variants"], 1)
        self.assertEqual(dict(result["manifest"])["state"], "preparing")
        self.assertEqual(dict(result["manifest"])["exported_at"], "2026-12-11")

    def test_literal_unexpanded_macro_is_not_attribution_evidence(self):
        row = lead("lead-1", utm=("yandex", "cpc", "{campaign_name}", "fixture-ad", ""))
        catalog = [(("demo-cab", "101", "201"), {
            "utm_source": "yandex", "utm_medium": "cpc",
            "utm_campaign": "{campaign_name}", "utm_content": "fixture-ad",
        })]
        self.assertEqual(list(_utm_targets(row, catalog)), [])

    async def test_visit_after_creation_is_not_attributed(self):
        fixture = Fixture()
        fixture.visit_after_lead = True
        async with self.connect(fixture) as session:
            result = await session.call_tool("crm_lead_quality_report", ARGS)
        self.assertFalse(result.isError, result.content)
        report = json.loads(result.content[0].text)
        self.assertIn({"lead_ref": review_ref(REVIEW_KEY, "lead-b"), "reason": "unmatched"}, report["review"])
        self.assertEqual(report["attribution"]["confirmed_methods"]["client_id"], 0)

    async def test_out_of_scope_ad_campaign_stays_unavailable(self):
        fixture = Fixture()
        config = fixture_config()
        config["campaigns"][0]["campaign_id"] = "999"
        async with self.connect(fixture, validate_config(config)) as session:
            result = await session.call_tool("crm_lead_quality_report", ARGS)
        self.assertFalse(result.isError, result.content)
        report = json.loads(result.content[0].text)
        self.assertEqual(report["quality"]["gross_leads"], 7)
        self.assertEqual(report["coverage"]["ad_sources"]["direct_spend"], "scope_unavailable")
        self.assertEqual(report["attribution"]["campaigns"], [])
        self.assertFalse(any(host.endswith("yandex.com") or host.endswith("yandex.net") for _, host, _ in fixture.calls))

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
            lambda item: item.rows[1].__setitem__(4, "=FORMULA()"),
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
                "YD_CRM_REVIEW_KEY": REVIEW_KEY,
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
