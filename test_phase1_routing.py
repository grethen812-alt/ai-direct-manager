"""Offline stdio and HTTP boundary tests for multi-account routing."""

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import phase1_readonly as server
from phase1_routing import PROFILE_ENV, REGISTRY_ENV, InvalidConfiguration, Registry
from test_phase1_readonly import REPORT, TOOLS

START = "2026-11-01"
END = "2026-11-02"
COUNTER = {"counter_id": 202}
VISITS = {**COUNTER, "metrics": ["ym:s:visits"], "date1": START, "date2": END}
PAGE_PREDICATES = (
    "(ym:s:startURLDomain=='example.test' AND ym:s:startURLPath=='/page-1') OR "
    "(ym:s:startURLDomain=='alias.test' AND ym:s:startURLPath=='/landing')"
)


def add_account(data, env, number):
    account = f"cab-{number}"
    landing = f"page-{number}"
    token_env = f"YD_PHASE1_SECRET_DIRECT_{number}"
    env[token_env] = f"fixture-direct-{number}"
    data["accounts"][account] = {"client_id": 100 + number, "login": account, "token_env": token_env}
    data["landings"][landing] = {"product": f"product-{number}", "entry_urls": [f"https://example.test/{landing}"]}
    data["scopes"][account] = {
        "account": account, "landing": landing, "campaign_ids": [1000 + number],
        "valid_from": "2020-01-01", "counters": {"shared": [300 + number]},
    }
    data["profiles"]["all"].append(account)


def fixture_data():
    data = {
        "version": 1,
        "accounts": {},
        "counters": {
            "shared": {"id": 202, "token_env": "YD_PHASE1_SECRET_METRIKA"},
            "second": {"id": 203, "token_env": "YD_PHASE1_SECRET_METRIKA_2"},
        },
        "landings": {},
        "scopes": {},
        "profiles": {"all": [], "restricted": ["cab-1"]},
    }
    env = {"YD_PHASE1_SECRET_METRIKA": "fixture-metrika", "YD_PHASE1_SECRET_METRIKA_2": "fixture-metrika-2"}
    for number in range(1, 8):
        add_account(data, env, number)
    data["scopes"]["cab-1"]["counters"]["second"] = [399]
    return data, env


class FixtureAPI(httpx.MockTransport):
    def __init__(self):
        super().__init__(self.respond)
        self.record = Path(os.environ["FIXTURE_RECORD"])
        self.failure = os.environ.get("FIXTURE_FAILURE")

    def respond(self, request):
        path = request.url.path
        if path.startswith("/json/"):
            number = int(request.headers["client-login"].removeprefix("cab-"))
            assert request.headers["authorization"] == f"Bearer fixture-direct-{number}"
            body = json.loads(request.content)
            params = body["params"]
            with self.record.open("a", encoding="utf-8") as output:
                print(json.dumps({"path": path, "cabinet": number, "params": params}), file=output)
            if path.endswith("/clients"):
                assert body["method"] == "get"
                client_id = 999 if self.failure == "foreign-client" else 100 + number
                return httpx.Response(200, json={"result": {"Clients": [{"ClientId": client_id}]}})
            if path.endswith("/reports"):
                ids = params["SelectionCriteria"]["Filter"][0]["Values"]
                assert ids == [str(1000 + number)]
                row = "9999" if self.failure == "foreign-row" else ids[0]
                return httpx.Response(
                    200, text=f"CampaignId\tClicks\tCost\n{row}\t{number}\t3\n",
                    headers={"Content-Type": "text/tab-separated-values"},
                )
            assert body["method"] == "get"
            service = path.rsplit("/", 1)[-1]
            key = "Ids" if service == "campaigns" else "CampaignIds"
            assert params["SelectionCriteria"][key] == [1000 + number]
            campaign = 9999 if self.failure == "foreign-object" else 1000 + number
            collection = {"campaigns": "Campaigns", "adgroups": "AdGroups", "ads": "Ads", "keywords": "Keywords"}[service]
            if service == "campaigns":
                assert path == "/json/v501/campaigns"
                if self.failure == "unavailable-campaigns-v501":
                    return httpx.Response(404, text="fixture-private-upstream-error")
                campaign_type = {1: "UNIFIED_CAMPAIGN", 2: "UNKNOWN"}.get(number, "TEXT_CAMPAIGN")
                entity = {"Id": campaign, "Type": campaign_type}
            else:
                entity = {"Id": number, "CampaignId": campaign}
            return httpx.Response(200, json={"result": {collection: [entity]}})

        assert request.method == "GET" and "client-login" not in request.headers
        stats = path == "/stat/v1/data"
        counter_id = int(request.url.params["id"] if stats else path.split("/")[4])
        suffix = "-2" if counter_id == 203 else ""
        assert request.headers["authorization"] == "OAuth fixture-metrika" + suffix
        with self.record.open("a", encoding="utf-8") as output:
            print(json.dumps({"path": path, "query": dict(request.url.params)}), file=output)
        if path.endswith("/goals"):
            return httpx.Response(200, json={"goals": [{"id": i, "name": "private-goal"} for i in (301, 302, 399)]})
        if not stats:
            return httpx.Response(200, json={"counter": {"id": counter_id, "site": "private-site"}})

        # Simulate visits on both landings for each campaign, including a foreign landing for every account.
        filters = request.url.params["filters"]
        orders = set(re.findall(r"ym:s:lastDirectClickOrder==(\d+)", filters))
        urls = set(re.findall(r"ym:s:startURL=='([^']+)'", filters))
        pages = set(re.findall(r"\(ym:s:startURLDomain=='([^']+)' AND ym:s:startURLPath=='([^']+)'\)", filters))
        assert orders and (urls or pages) and ") AND (" in filters
        events = [
            (str(1000 + n), f"https://example.test/page-{landing}", n + 8 if n == landing else 100)
            for n in range(1, 9) for landing in range(1, 9)
        ]
        events.extend([
            ("1001", "https://example.test/page-1?utm_source=direct&utm_campaign=fixture", 2),
            ("1001", "https://example.test/page-1?yclid=123456", 3),
            ("1001", "https://example.test/page-1?gclid=fixture&ref=%2Flanding#anchor", 4),
            ("1001", "https://alias.test/landing?param=&param=two", 5),
            ("1002", "https://example.test/page-1?utm_source=direct", 100),  # Foreign campaign.
            ("1001", "https://example.test.evil.test/page-1?utm_source=direct", 100),
            ("1001", "https://sub.example.test/page-1?utm_source=direct", 100),
            ("1001", "https://foreign.test/?next=https://example.test/page-1", 100),
            ("1001", "https://example.test/page-1-extra?yclid=123456", 100),
            ("1001", "https://example.test/page-1/?yclid=123456", 100),
            ("1001", "https://example.test/landing?utm_source=direct", 100),  # Only on alias.test.
            ("1001", "https://alias.test/page-1?utm_source=direct", 100),  # Only on example.test.
        ])
        groups = {}
        dimensions = request.url.params.get("dimensions", "").split(",") if "dimensions" in request.url.params else []
        for order, url, count in events:
            parsed = urlsplit(url)
            if order not in orders or (url not in urls and (parsed.hostname, parsed.path) not in pages):
                continue
            values = {
                "ym:s:startURLDomain": parsed.hostname, "ym:s:startURLPath": parsed.path,
                "ym:s:startURL": url, "ym:s:lastDirectClickOrder": order, "ym:s:date": START,
                "ym:s:regionCity": "Казань", "ym:s:gender": "female", "ym:s:clientID": "12345678901234567890",
                "ym:s:<attribution>TrafficSource": "ad",
            }
            key = tuple(values[dimension] for dimension in dimensions)
            groups[key] = groups.get(key, 0) + count
        rows = [
            {"metrics": [visits], "dimensions": [{"name": value} for value in group]}
            for group, visits in groups.items()
        ]
        return httpx.Response(200, json={
            "data": rows, "sampled": False, "total_rows": len(rows),
            "contains_sensitive_data": self.failure == "sensitive-metrika",
        })


class RegistryFixture:
    def setup_fixture(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "registry.json"
        self.record = Path(directory.name) / "outbound.jsonl"
        self.data, self.env = fixture_data()
        self.env.update({REGISTRY_ENV: str(self.file), PROFILE_ENV: "all", "FIXTURE_RECORD": str(self.record)})

    def save_registry(self):
        self.file.touch(mode=0o600, exist_ok=True)
        self.file.write_text(json.dumps(self.data), encoding="utf-8")


class RouteStdioTest(RegistryFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_fixture()

    @asynccontextmanager
    async def connect(self, **extra):
        self.save_registry()
        config = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).resolve()), "--fixture-server"],
            env={**self.env, **extra},
        )
        async with stdio_client(config) as streams, ClientSession(*streams) as session:
            await session.initialize()
            yield session

    async def check_read(self, session, name, args):
        result = await session.call_tool(name, args)
        self.assertFalse(result.isError, result.content)
        return result.content[0].text

    def requests(self):
        return [json.loads(line) for line in self.record.read_text().splitlines()] if self.record.exists() else []

    async def test_seven_accounts_and_eighth_via_config(self):
        async with self.connect() as session:
            tools = (await session.list_tools()).tools
            self.assertEqual({tool.name for tool in tools}, TOOLS)
            for tool in tools:
                self.assertIn("scope", tool.inputSchema["required"])
                self.assertTrue(tool.annotations.readOnlyHint)
                self.assertFalse(tool.annotations.destructiveHint)
                self.assertFalse(tool.inputSchema["additionalProperties"])

            for number in range(1, 8):
                scope = {"scope": f"cab-{number}"}
                with self.subTest(cabinet=number):
                    campaigns = await self.check_read(session, "yd_campaigns_get", scope)
                    campaign_type = {1: "UNIFIED_CAMPAIGN", 2: "UNKNOWN"}.get(number, "TEXT_CAMPAIGN")
                    self.assertEqual(json.loads(campaigns), {"Campaigns": [{"Id": 1000 + number, "Type": campaign_type}]})
                    report = await self.check_read(session, "yd_report", {**scope, **REPORT})
                    self.assertIn(f"\n{1000 + number}\t{number}\t3", report)
                    visits = await self.check_read(session, "yd_metrika_report", {**scope, **VISITS})
                    self.assertEqual(json.loads(visits)["data"][0]["metrics"], [number + 8])
            self.assertEqual({request["cabinet"] for request in self.requests() if "cabinet" in request}, set(range(1, 8)))
            args = {"scope": "cab-1", "product": "product-1", "landing": "page-1"}
            for tool in ("yd_adgroups_get", "yd_ads_get", "yd_keywords_get"):
                self.assertIn("CampaignId", await self.check_read(session, tool, args))
            second = await self.check_read(session, "yd_metrika_report", {**args, **VISITS, "counter_id": 203})
            self.assertEqual(json.loads(second)["data"][0]["metrics"], [9])
            info = await self.check_read(session, "yd_metrika_counter_get", {**args, **COUNTER})
            self.assertEqual(json.loads(info), {"counter": {"id": 202}})
            goals = await self.check_read(session, "yd_metrika_goals_get", {**args, **COUNTER})
            self.assertEqual(json.loads(goals), {"goals": [{"id": 301}]})

        add_account(self.data, self.env, 8)
        async with self.connect() as session:
            eighth = {"scope": "cab-8"}
            campaigns, stats, first = await asyncio.gather(
                self.check_read(session, "yd_campaigns_get", eighth),
                self.check_read(session, "yd_metrika_report", {**eighth, **VISITS}),
                self.check_read(session, "yd_campaigns_get", {"scope": "cab-1"}),
            )
            self.assertIn("1008", campaigns)
            self.assertEqual(json.loads(stats)["data"][0]["metrics"], [16])
            self.assertIs(json.loads(stats)["contains_sensitive_data"], False)
            self.assertEqual(json.loads(first), {"Campaigns": [{"Id": 1001, "Type": "UNIFIED_CAMPAIGN"}]})

    async def test_scope_and_filter_bypasses_never_call_api(self):
        own = {"scope": "cab-1"}
        # The restricted connection does not receive secrets of its neighboring cabinets.
        self.env = {key: value for key, value in self.env.items() if not re.fullmatch(r"YD_PHASE1_SECRET_DIRECT_[2-7]", key)}
        async with self.connect(**{PROFILE_ENV: "restricted"}) as session:
            for tool, args in [
                ("yd_campaigns_get", {}),
                ("yd_campaigns_get", {"scope": "cab-2"}),
                ("yd_campaigns_get", {**own, "client_login": "cab-2"}),
                ("yd_campaigns_get", {**own, "ids": [1002]}),
                ("yd_campaigns_get", {**own, "ids": []}),
                ("yd_campaigns_get", {**own, "ids": [1001.0]}),
                ("yd_ads_get", {**own, "ad_ids": ["42"]}),
                ("yd_campaigns_update", own),
                ("read_file", {**own, "path": str(self.file)}),
                ("yd_campaigns_get", {**own, "product": "product-2"}),
                ("yd_ads_get", {**own, "landing": "page-2"}),
                ("yd_report", {**own, **REPORT, "campaign_ids": [1002]}),
                ("yd_report", {**own, **REPORT, "field_names": ["Clicks"]}),
                ("yd_report", {**own, **REPORT, "date_from": "2019-12-31", "date_to": "2020-01-01"}),
                ("yd_metrika_counter_get", {**own, "counter_id": 204}),
                ("yd_metrika_goals_get", {"scope": "cab-2", **COUNTER}),
                ("yd_metrika_report", {**own, **VISITS, "filters": "OR 1==1"}),
                ("yd_metrika_report", {**own, **VISITS, "filters": ""}),
                ("yd_metrika_report", {**own, **VISITS, "campaign_ids": [1002]}),
                ("yd_metrika_report", {**own, **VISITS, "campaign_ids": []}),
                ("yd_metrika_report", {**own, **VISITS, "date1": "2019-12-31", "date2": "2020-01-01"}),
                ("yd_metrika_report", {**own, **VISITS, "metrics": ["ym:s:goal302reaches"]}),
                ("yd_metrika_report", {**own, **VISITS, "metrics": ["ym:s:favoriteGoalsReaches"]}),
                ("yd_metrika_report", {**own, **VISITS, "dimensions": ["ym:pv:URL"]}),
                ("yd_metrika_report", {**own, **VISITS, "dimensions": ["ym:s:crossDeviceFirstDirectClickOrder"]}),
                ("yd_metrika_report", {**own, **VISITS, "dimensions": ["ym:s:goal302IsReached"]}),
                ("yd_metrika_report", {**own, **VISITS, "segments": [{"field": "ym:s:paramsLevel1", "value": "fixture"}]}),
                ("yd_metrika_report", {**own, **VISITS, "segments": [{"field": "ym:s:regionCity", "value": "person@example.test"}]}),
                ("yd_metrika_report", {**own, **VISITS, "segments": [{"field": "ym:s:gender OR 1", "value": "fixture"}]}),
                ("yd_metrika_report", {**own, **VISITS, "sort": ["ym:s:goal302reaches"]}),
                ("yd_metrika_report", {**own, **VISITS, "limit": 1001}),
            ]:
                with self.subTest(tool=tool, args=args):
                    result = await session.call_tool(tool, args)
                    self.assertTrue(result.isError, result.content)
                    self.assertNotIn("OR 1==1", result.content[0].text)
            self.assertEqual(self.requests(), [])

            result = await self.check_read(session, "yd_metrika_report", {
                **own, **VISITS, "campaign_ids": [1001], "metrics": ["ym:s:goal301reaches"],
            })
            self.assertEqual(json.loads(result)["data"][0]["metrics"], [9])
            query = self.requests()[0]["query"]
            self.assertEqual(query["filters"], "(ym:s:lastDirectClickOrder==1001) AND (ym:s:startURL=='https://example.test/page-1')")

    async def test_foreign_upstream_data_is_not_returned(self):
        for failure, tool, args, paths in [
            ("foreign-client", "yd_campaigns_get", {}, ["/json/v5/clients"]),
            ("foreign-object", "yd_ads_get", {}, ["/json/v5/clients", "/json/v501/ads"]),
            ("foreign-row", "yd_report", REPORT, ["/json/v5/clients", "/json/v5/reports"]),
        ]:
            self.record.unlink(missing_ok=True)
            async with self.connect(FIXTURE_FAILURE=failure) as session:
                result = await session.call_tool(tool, {**args, "scope": "cab-1"})
                self.assertTrue(result.isError, result.content)
                self.assertNotIn("999", result.content[0].text)
                self.assertEqual([request["path"] for request in self.requests()], paths)

    async def test_multi_landing_direct_requires_explicit_cabinet_scope(self):
        original = self.data["scopes"]["cab-1"]
        self.data["scopes"]["alternate"] = {**original, "landing": "page-2"}
        self.data["scopes"]["cabinet-only"] = {
            "account": "cab-1", "campaign_ids": [1001], "valid_from": "2020-01-01", "counters": {},
        }
        self.data["profiles"]["all"] += ["alternate", "cabinet-only"]
        async with self.connect() as session:
            for name in ("cab-1", "alternate"):
                result = await session.call_tool("yd_campaigns_get", {"scope": name})
                self.assertTrue(result.isError)
            self.assertEqual(self.requests(), [])
            result = await self.check_read(session, "yd_campaigns_get", {"scope": "cabinet-only"})
            self.assertIn("1001", result)
            result = await self.check_read(session, "yd_metrika_report", {**VISITS, "scope": "alternate"})
            self.assertEqual(json.loads(result)["data"][0]["metrics"], [100])

    async def test_domain_and_path_ignore_ad_parameters_and_isolate_visits(self):
        self.data["landings"]["page-1"] = {
            "product": "product-1",
            "entry_pages": [{"domain": "example.test", "path": "/page-1"}, {"domain": "alias.test", "path": "/landing"}],
        }
        self.data["scopes"]["cab-1"]["campaign_ids"].append(1101)
        args = {
            **VISITS, "scope": "cab-1", "campaign_ids": [1001],
            "dimensions": ["ym:s:startURLDomain", "ym:s:startURLPath"],
        }
        async with self.connect(**{PROFILE_ENV: "restricted"}) as session:
            for changed in (
                {"filters": "ym:s:startURLDomain=='foreign.test'"},
                {"campaign_ids": [1002]},
                {"landing": "page-2"},
                {"product": "product-2"},
                {"domain": "foreign.test"},
                {"path": "/page-2"},
                {"dimensions": ["ym:pv:URL"]},
            ):
                with self.subTest(changed=changed):
                    result = await session.call_tool("yd_metrika_report", {**args, **changed})
                    self.assertTrue(result.isError, result.content)
            self.assertEqual(self.requests(), [])

            result = await self.check_read(session, "yd_metrika_report", args)
            rows = json.loads(result)["data"]
            visits = {tuple(value["name"] for value in row["dimensions"]): row["metrics"][0] for row in rows}
            self.assertEqual(visits, {("example.test", "/page-1"): 18, ("alias.test", "/landing"): 5})
            request = self.requests()[0]
            self.assertEqual(request["path"], "/stat/v1/data")
            self.assertEqual(request["query"]["filters"], f"(ym:s:lastDirectClickOrder==1001) AND ({PAGE_PREDICATES})")

            args.pop("campaign_ids")
            await self.check_read(session, "yd_metrika_report", args)
            self.assertEqual(
                self.requests()[1]["query"]["filters"],
                f"(ym:s:lastDirectClickOrder==1001 OR ym:s:lastDirectClickOrder==1101) AND ({PAGE_PREDICATES})",
            )

    async def test_campaign_version_error_never_falls_back_to_v5(self):
        async with self.connect(FIXTURE_FAILURE="unavailable-campaigns-v501") as session:
            result = await session.call_tool("yd_campaigns_get", {"scope": "cab-1", "types": ["UNIFIED_CAMPAIGN"]})
            self.assertTrue(result.isError)
            self.assertNotIn("fixture-private-upstream-error", result.content[0].text)
            probe, get = self.requests()
            self.assertEqual(probe["path"], "/json/v5/clients")
            self.assertEqual(get["path"], "/json/v501/campaigns")
            self.assertEqual(get["params"]["SelectionCriteria"], {"Ids": [1001], "Types": ["UNIFIED_CAMPAIGN"]})

    async def test_flagged_metrika_and_additional_fields_preserve_scope(self):
        self.data["landings"]["page-1"] = {
            "product": "product-1", "entry_pages": [{"domain": "example.test", "path": "/page-1"}],
        }
        async with self.connect(FIXTURE_FAILURE="sensitive-metrika") as session:
            result = await self.check_read(session, "yd_metrika_report", {
                **VISITS, "scope": "cab-1", "attribution": "cross_device_last_significant",
                "dimensions": ["ym:s:regionCity", "ym:s:gender", "ym:s:clientID", "ym:s:<attribution>TrafficSource"],
                "segments": [{"field": "ym:s:regionCity", "value": "Казань"}],
            })
            report = json.loads(result)
            self.assertIs(report["contains_sensitive_data"], True)
            self.assertEqual(report["data"], [{
                "metrics": [18],
                "dimensions": [{"name": "Казань"}, {"name": "female"}, {"name": "12345678901234567890"}, {"name": "ad"}],
            }])
            [request] = self.requests()
            self.assertEqual(request["path"], "/stat/v1/data")
            self.assertEqual(request["query"]["attribution"], "cross_device_last_significant")
            self.assertEqual(
                request["query"]["filters"],
                "(ym:s:lastDirectClickOrder==1001) AND "
                "((ym:s:startURLDomain=='example.test' AND ym:s:startURLPath=='/page-1')) AND "
                "(ym:s:<attribution>DirectClickOrder==1001) AND (ym:s:regionCity=='Казань')",
            )

    async def test_owner_can_grant_all_counter_goals(self):
        self.data["scopes"]["cab-1"]["counters"]["shared"] = "all"
        async with self.connect(**{PROFILE_ENV: "restricted"}) as session:
            goals = await self.check_read(session, "yd_metrika_goals_get", {**COUNTER, "scope": "cab-1"})
            self.assertEqual(json.loads(goals), {"goals": [{"id": 301}, {"id": 302}, {"id": 399}]})
            await self.check_read(session, "yd_metrika_report", {
                **VISITS, "scope": "cab-1", "metrics": ["ym:s:goal302reaches"],
            })

    async def test_invalid_scoped_payloads_never_reach_mock_transport(self):
        def fail(_):
            self.fail("Scoped predicate was bypassed")

        mock = httpx.MockTransport(fail)
        url = "https://api-metrika.yandex.net/stat/v1/data"
        headers = {"Authorization": "OAuth fixture-metrika"}
        filters = f"(ym:s:lastDirectClickOrder==1001) AND ({PAGE_PREDICATES})"
        query = {"id": "202", "limit": "2", "metrics": "ym:s:visits", "filters": filters}
        async with server._http_client(
            url, headers, operation="metrika", transport=mock, counter_id=202,
            metrika_query=httpx.QueryParams(query),
        ) as client:
            for changed in [
                {key: value for key, value in query.items() if key != "filters"},
                {**query, "filters": [filters, "other-filter"]},
                {**query, "filters": filters.replace("==1001", "==1002")},
                {**query, "filters": filters.replace("example.test", "other.test")},
                {**query, "filters": filters.replace("/page-1", "/page-2")},
                {**query, "metrics": "ym:s:goal302reaches"},
            ]:
                with self.assertRaises(server.RequestDenied):
                    await client.get(url, params=changed, headers=headers)

        url = "https://api.direct.yandex.com/json/v501/campaigns"
        headers = {"Authorization": "Bearer fixture-direct-1"}
        async with server._http_client(
            url, headers, operation="get", transport=mock, direct_campaigns=[1001],
        ) as client:
            for criteria in (
                {}, {"Ids": [1002]}, {"Ids": [1001, 1002]}, {"Ids": [1001.0]}, {"Ids": [1001], "CampaignIds": [1002]},
            ):
                with self.assertRaises(server.RequestDenied):
                    await client.post(url, headers=headers, json={
                        "method": "get", "params": {"SelectionCriteria": criteria},
                    })

        url = "https://api.direct.yandex.com/json/v5/reports"
        async with server._http_client(
            url, headers, operation="report", transport=mock, direct_campaigns=[1001],
        ) as client:
            for criteria in ({}, {"Filter": [{"Field": "CampaignId", "Operator": "IN", "Values": ["1002"]}]}):
                with self.assertRaises(server.RequestDenied):
                    await client.post(url, headers=headers, json={"params": {
                        "SelectionCriteria": criteria, "Format": "TSV",
                        "Page": server.DIRECT_PAGE, "DateRangeType": "CUSTOM_DATE",
                    }})


class RegistryValidationTest(RegistryFixture, unittest.TestCase):
    def setUp(self):
        self.setup_fixture()

    def test_private_file_and_no_legacy_fallback(self):
        self.save_registry()
        self.assertEqual(len(Registry.from_env(self.env).scopes), 7)
        self.file.chmod(0o644)
        with self.assertRaises(InvalidConfiguration):
            Registry.from_env(self.env)
        self.file.chmod(0o600)
        alias = self.file.with_suffix(".link")
        alias.symlink_to(self.file)
        with self.assertRaises(InvalidConfiguration):
            Registry.from_env({**self.env, REGISTRY_ENV: str(alias)})
        fifo = self.file.with_suffix(".fifo")
        os.mkfifo(fifo, mode=0o600)
        with self.assertRaises(InvalidConfiguration):
            Registry.from_env({**self.env, REGISTRY_ENV: str(fifo)})
        for missing in (PROFILE_ENV, REGISTRY_ENV):
            env = {key: value for key, value in self.env.items() if key != missing}
            result = subprocess.run(
                [sys.executable, "-m", "phase1_readonly"], env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("Некорректная конфигурация", result.stderr)
            self.assertNotIn(str(self.file), result.stderr)

    def test_domain_and_path_config_rejects_invalid_values_and_excess_conditions(self):
        for entries in (
            {"entry_pages": []},
            {"entry_pages": [{"domain": "*.example.test", "path": "/page-1"}]},
            {"entry_pages": [{"domain": "example.test:80", "path": "/page-1"}]},
            {"entry_pages": [{"domain": "example.test@evil.test", "path": "/page-1"}]},
            {"entry_pages": [{"domain": "example.test", "path": "/page-1?utm_source=direct"}]},
            {"entry_pages": [{"domain": "example.test", "path": "/page-1#fragment"}]},
            {"entry_pages": [{"domain": "example.test", "path": "/page-1' OR 'b"}]},
            {"entry_pages": [{"domain": "example.test", "path": "/page-1/../page-2"}]},
            {"entry_pages": [{"domain": "example.test", "path": "/page-1%2Fpage-2"}]},
            {"entry_pages": [{"domain": "example.test", "path": f"/page-{i}"} for i in range(10)]},
            {
                "entry_urls": ["https://example.test/page-1"],
                "entry_pages": [{"domain": "example.test", "path": "/page-1"}],
            },
        ):
            with self.subTest(entries=entries):
                self.data["landings"]["page-1"] = {"product": "product-1", **entries}
                self.save_registry()
                with self.assertRaises(InvalidConfiguration):
                    Registry.from_env(self.env)

    def test_domain_and_path_config_detects_overlap_with_exact_or_normalized_entries(self):
        entry = {"domain": "example.test", "path": "/page-1"}
        self.data["landings"]["page-1"] = {"product": "product-1", "entry_pages": [entry]}
        self.data["scopes"]["alternate"] = {**self.data["scopes"]["cab-1"], "landing": "other-page"}
        for entries in (
            {"entry_urls": ["https://example.test/page-1?yclid=123456"]},
            {"entry_pages": [entry]},
        ):
            with self.subTest(entries=entries):
                self.data["landings"]["other-page"] = {"product": "other-product", **entries}
                self.save_registry()
                with self.assertRaises(InvalidConfiguration):
                    Registry.from_env(self.env)

        self.data["landings"]["other-page"] = {"product": "other-product", "entry_urls": ["https://example.test/page-10"]}
        self.save_registry()
        self.assertIn("cab-1", Registry.from_env(self.env).scopes)

    def test_config_rejects_ambiguity_bad_references_and_inline_secrets(self):
        for modify in (
            lambda data: data["profiles"]["all"].append("unknown"),
            lambda data: data["scopes"]["cab-1"]["counters"].update(unknown=[]),
            lambda data: data["scopes"]["cab-1"].update(landing="unknown"),
            lambda data: data["scopes"]["cab-1"].update(valid_from="2026-02-31"),
            lambda data: data["scopes"]["cab-1"].update(valid_to="2019-01-01"),
            lambda data: data["accounts"]["cab-2"].update(client_id=101),
            lambda data: data["accounts"]["cab-1"].update(token="inline-private"),
            lambda data: data["accounts"]["cab-1"].update(client_id=101.0),
            lambda data: data["landings"]["page-1"]["entry_urls"].append("https://example.test/a' OR 'b"),
            lambda data: data["landings"]["page-1"]["entry_urls"].append("https://example.test/a\n"),
            lambda data: data["landings"]["page-1"].update(entry_urls=[f"https://example.test/{i}" for i in range(20)]),
            lambda data: data["scopes"].update(other=data["scopes"]["cab-1"]),
            lambda data: data["scopes"]["cab-2"].update(campaign_ids=[1001]),
        ):
            self.data, _ = fixture_data()
            modify(self.data)
            self.save_registry()
            with self.assertRaises(InvalidConfiguration):
                Registry.from_env(self.env)
        self.data, _ = fixture_data()
        self.save_registry()
        with self.assertRaises(InvalidConfiguration):
            Registry.from_env({**self.env, "YD_PHASE1_SECRET_DIRECT_1": self.env["YD_PHASE1_SECRET_METRIKA"]})
        self.file.write_text('{"version":1,' + json.dumps(self.data)[1:], encoding="utf-8")
        with self.assertRaises(InvalidConfiguration):
            Registry.from_env(self.env)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    if sys.argv[1:] == ["--fixture-server"]:
        asyncio.run(server.run(Registry.from_env(os.environ), transport=FixtureAPI()))
    else:
        unittest.main()
