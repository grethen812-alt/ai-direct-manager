"""Offline checks for staging an eighth Direct cabinet and a Metrika policy."""
import io
import json
import unittest
from contextlib import redirect_stdout

import httpx

from crm_auditor_stage import account_status, campaigns_for_new_account, candidate_plan, counter_policy, extend_direct
from crm_leads import CRMError


class AuditorStageTest(unittest.IsolatedAsyncioTestCase):
    def test_policy_filters_by_product_and_account_without_summing(self):
        def row(account, campaign, counters):
            return {"account": account, "campaign_id": campaign, "counter_ids": counters,
                    "entry_pages": [{"domain": "example.test", "path": "/landing"}], "unresolved_destinations": 0}

        policy = {"current": {"a": [101, 102, 103], "b": [101], "c": [104, 105]},
                  "account_counters": {"a-2": {"product": "a", "counters": [101]}},
                  "historical": [{"counter": 199, "account": "a-2"}], "excluded": [198]}
        snapshot = {"candidates": {"a": [row("old-a", 7, [101, 102, 198, 199])],
                                  "b": [row("b-1", 8, [101, 102])],
                                  "c": [row("c-1", 9, [104, 105])]}}
        self.assertEqual(counter_policy(policy), {101, 102, 103, 104, 105})
        result = candidate_plan(policy, snapshot, {"a-2": {"status": "connected", "alias_in_registry": "old-a"}})
        self.assertEqual([(item["campaign_id"], item["counter_ids"]) for item in result],
                         [(7, [101]), (8, [101]), (9, [104, 105])])

    def test_inventory_matches_confirmed_client_id_under_another_alias(self):
        registry = {
            "accounts": {"old": {"client_id": 10}, "other": {"client_id": 12, "login": "e-100"}},
            "profiles": {"auditor-direct": ["old-direct"]},
            "scopes": {"old-direct": {"account": "old"}},
        }
        profile = "auditor-direct"
        self.assertEqual(account_status(registry, profile, "new", {"client_id": 10}), ("connected", "old"))
        self.assertEqual(account_status(registry, profile, "new", {"login": "e-100"}),
                         ("in_registry_other_profile", "other"))
        self.assertEqual(account_status(registry, profile, "new", {"login": "e-200"}),
                         ("confirm_client_id", "new"))
        self.assertEqual(account_status(registry, profile, "new", {"client_id": 11}),
                         ("needs_onboarding", "new"))
        with self.assertRaises(CRMError):
            account_status(registry, profile, "old", {"client_id": 12})
        record = {"alias": "new", "product": "demo", "account": {"client_id": 10}}
        self.assertEqual(account_status(registry, profile, "new", {"product": "demo"}, record),
                         ("connected", "old"))

    def test_second_extension_preserves_first_and_original_profile(self):
        base = {"accounts": {"old": {"client_id": 10}}, "profiles": {"auditor-direct": ["old-direct"]},
                "scopes": {"old-direct": {"account": "old", "valid_from": "2026-01-02"}}}
        first, profile = extend_direct(base, "a", {"client_id": 20}, [41], "auditor-direct")
        second, _ = extend_direct(first, "b", {"client_id": 30}, [42], profile)
        self.assertEqual(second["profiles"][profile], ["old-direct", "a-direct", "b-direct"])
        self.assertEqual(second["profiles"]["auditor-direct"], ["old-direct"])
        with self.assertRaises(CRMError):
            extend_direct(second, "c", {"client_id": 30}, [43], profile)

    async def test_only_new_account_is_queried_and_base_profile_is_retained(self):
        calls = []

        def upstream(request):
            self.assertEqual(request.headers["authorization"], "Bearer demo-token")
            self.assertNotIn("Client-Login", request.headers)
            body = json.loads(request.content)
            self.assertEqual(body["method"], "get")
            calls.append(request.url.path)
            if request.url.path.endswith("/clients"):
                result = {"Clients": [{"ClientId": 20}]}
            elif body["params"]["Page"]["Offset"] == 0:
                result = {"Campaigns": [{"Id": 41}], "LimitedBy": 1}
            else:
                result = {"Campaigns": [{"Id": 42}]}
            return httpx.Response(200, json={"result": result})

        with redirect_stdout(io.StringIO()):
            ids = await campaigns_for_new_account({"client_id": 20}, "demo-token",
                                                  transport=httpx.MockTransport(upstream))
        self.assertEqual(ids, [41, 42])
        self.assertEqual(calls, ["/json/v5/clients", "/json/v501/campaigns", "/json/v501/campaigns"])
        old = {"accounts": {"old": {"client_id": 10}}, "profiles": {"auditor-direct": ["old-direct"]},
               "scopes": {"old-direct": {"valid_from": "2026-01-02"}}}
        staged, profile = extend_direct(old, "new", {"client_id": 20, "token_env": "YD_PHASE1_SECRET_DIRECT_NEW"},
                                        ids, "auditor-direct")
        self.assertEqual(old["profiles"], {"auditor-direct": ["old-direct"]})
        self.assertEqual(staged["profiles"][profile], ["old-direct", "new-direct"])
        self.assertEqual(staged["scopes"]["new-direct"]["campaign_ids"], [41, 42])
