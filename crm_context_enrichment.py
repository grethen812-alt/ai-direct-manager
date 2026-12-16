"""Read-only backfill for missing contextual report evidence."""

import asyncio
import csv
import io
import json
import re
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import quote

import httpx

from crm_ad_sources import _STRATEGY_FIELDS, _strategy_goals, metrika_route_specs
from crm_network import retry_read
from phase1_readonly import (
    _DIRECT, _check_direct_result, _direct_headers, _direct_json, _direct_report, _http_client,
    _metrika_report, _require_direct_cabinet, _tls_context,
)
from phase1_reports import MAX_RETRY_SECONDS, report_arguments


async def cabinet_currency(scope, transport):
    url = f"{_DIRECT}/v5/clients"
    headers = _direct_headers(scope)
    async with _http_client(url, headers, operation="get", transport=transport, client_currency=True) as client:
        data = await retry_read(_direct_json, url, headers, {"FieldNames": ["ClientId", "Currency"]}, client,
                                max_wait=MAX_RETRY_SECONDS, attempt_timeout=15)
    rows = data["result"]["Clients"]
    if len(rows) != 1 or rows[0].get("ClientId") != scope.client_id:
        raise ValueError
    currency = rows[0].get("Currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError
    return currency


def settings_values(row):
    strategies = [details["BiddingStrategy"] for key in ("TextCampaign", "UnifiedCampaign", "CpmBannerCampaign")
                  if isinstance((details := row.get(key)), dict) and isinstance(details.get("BiddingStrategy"), dict)]
    strategy = strategies[0] if len(strategies) == 1 else {}
    names, targets, payments = set(), set(), set()
    for channel in ("Search", "Network"):
        settings = strategy.get(channel)
        if not isinstance(settings, dict):
            continue
        name = settings.get("BiddingStrategyType")
        if isinstance(name, str):
            names.add(name)
        for option in [settings, *(value for value in settings.values() if isinstance(value, dict))]:
            if isinstance(option.get("PaymentModel"), str):
                payments.add(option["PaymentModel"])
            for field in ("Cpa", "AverageCpa", "TargetCostPerAction"):
                if type(option.get(field)) is int and option[field] > 0:
                    targets.add(option[field])
    daily = row.get("DailyBudget")
    budget = f'{Decimal(daily["Amount"]) / 1000000:g} / день' if isinstance(daily, dict) and type(daily.get("Amount")) is int else None
    return {"campaign_name": row.get("Name"), "state": row.get("State"), "campaign_type": row.get("Type"),
            "strategy": sorted(names) or None, "optimization": sorted(_strategy_goals(strategy)) or None,
            "payment": next(iter(payments)) if len(payments) == 1 else None,
            "target_cost": str(Decimal(next(iter(targets))) / 1000000) if len(targets) == 1 else None,
            "budget": budget, "observed_at": datetime.now(timezone.utc).date().isoformat()}


async def direct_settings(scope, ids, transport, *, details=False):
    headers = _direct_headers(scope)
    await retry_read(_require_direct_cabinet, scope, headers, transport, max_wait=MAX_RETRY_SECONDS, attempt_timeout=15)
    url = f"{_DIRECT}/v501/campaigns"
    async with _http_client(url, headers, operation="get", transport=transport, direct_campaigns=ids) as client:
        fields = ["Id", "Name", "State", "Type"]
        if details:
            fields.append("DailyBudget")
        data = await retry_read(_direct_json, url, headers, {
            "FieldNames": fields, "SelectionCriteria": {"Ids": ids}, **(_STRATEGY_FIELDS if details else {}),
        }, client, max_wait=MAX_RETRY_SECONDS, attempt_timeout=18)
    _check_direct_result(data, "campaigns", ids)
    result = data["result"]
    if "LimitedBy" in result or sorted(row["Id"] for row in result["Campaigns"]) != ids:
        raise ValueError
    return {str(row["Id"]): settings_values(row) for row in result["Campaigns"]}


async def placements(scope, ids, period, transport):
    args = {**period.as_dict(), "report_type": "CAMPAIGN_PERFORMANCE_REPORT", "campaign_ids": ids,
            "field_names": ["CampaignId", "AdNetworkType", "Impressions"]}
    text = await retry_read(_direct_report, scope, _direct_headers(scope), transport, args, ids, attempt_timeout=85)
    rows = csv.DictReader(io.StringIO(text), delimiter="\t")
    result = {}
    for row in rows:
        identity, name = int(row["CampaignId"]), row["AdNetworkType"]
        if identity not in ids or not re.fullmatch(r"[A-Z_]{1,48}", name):
            raise ValueError
        if int(row["Impressions"]) > 0:
            result.setdefault(str(identity), set()).add(name)
    return {key: sorted(values) for key, values in result.items()}


async def landing_metrics(scope, counter, ids, period, goal, transport):
    metrics = (["ym:s:visits", "ym:s:bounceRate", "ym:s:avgVisitDurationSeconds"] if goal is None
               else ["ym:s:visits", f"ym:s:goal{goal}visits"])
    args = report_arguments({
        "date1": period.start.isoformat(), "date2": period.end.isoformat(), "metrics": metrics,
        "accuracy": "full", "limit": 1, "campaign_ids": ids, "counter_id": counter.id,
    }, direct=False)
    text = await retry_read(_metrika_report, counter.id, {"Authorization": f"OAuth {counter.token}"}, transport,
                           scope.scope_metrika(args, counter), attempt_timeout=15)
    response = json.loads(text)
    if response["sampled"] or response.get("total_rows_rounded") or response["pagination"]["next_offset"] is not None:
        raise ValueError
    if len(response["data"]) != 1:
        raise ValueError
    values = response["data"][0]["metrics"]
    if (len(values) != len(metrics) or any(type(v) not in (int, float) or not 0 <= v < float("inf") for v in values)
            or values[0] != int(values[0]) or (goal is None and values[1] > 100) or
            (goal is not None and (values[1] != int(values[1]) or values[1] > values[0]))):
        raise ValueError
    visits = int(values[0])
    if goal is None:
        return {"visits": visits, "bounce": values[1] / 100 if visits else None, "duration": values[2] if visits else None}
    return {"conversion_visits": visits, "conversion": values[1] / visits if visits else None, "direct_goal_id": goal}


def failure_details(exc):
    result = {"reason": type(exc).__name__}
    status = getattr(exc, "status", None)
    if status is None and isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
    code = getattr(exc, "code", None)
    if type(status) is int:
        result["http_status"] = status
    if type(code) is int:
        result["api_code"] = code
    return result


class PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.h1 = []
        self.buttons = []
        self.active = None

    def handle_starttag(self, tag, attrs):
        if tag in {"h1", "button"} and self.active is None:
            self.active = (tag, [])

    def handle_endtag(self, tag):
        if self.active is not None and self.active[0] == tag:
            text = " ".join(" ".join(self.active[1]).split())[:240]
            if text:
                (self.h1 if tag == "h1" else self.buttons).append(text)
            self.active = None

    def handle_data(self, data):
        if self.active is not None:
            self.active[1].append(data)


async def page_text(domain, path, transport):
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", domain) or not path.startswith("/") or path.startswith("//"):
        raise ValueError
    url = f"https://{domain}{quote(path, safe='/%:@-._~')}"
    async with httpx.AsyncClient(transport=transport, verify=_tls_context(), trust_env=False, follow_redirects=False,
                                 timeout=10) as client:
        async with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
            if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
                raise ValueError
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 1024 * 1024:
                    raise ValueError
                body.extend(chunk)
            page = PageText()
            page.feed(body.decode(response.encoding or "utf-8", errors="replace"))
    headings, buttons = list(dict.fromkeys(page.h1)), list(dict.fromkeys(page.buttons))
    return {"current_h1": headings[0] if len(headings) == 1 else None,
            "current_cta": buttons[0] if len(buttons) == 1 else None,
            "observed_at": datetime.now(timezone.utc).date().isoformat()}


async def enrich_product(config, registry, project, period, delivery, findings, goals, checkpoint, transport=None):
    rows = [item for item in config["campaigns"] if item["project"] == project and
            (item["account"], item["campaign_id"]) in delivery]
    by_account = {}
    by_page = {}
    failures = []
    limiter = asyncio.Semaphore(3)
    dates = (period.start.isoformat(), period.end.isoformat())
    currency, settings, placement, pages, content = {}, {}, {}, defaultdict(dict), {}

    async def read(key, operation, apply):
        try:
            async with limiter:
                result = checkpoint.read(key)
                if result is None:
                    print(f"[Дополнение] {key[0]} · начало", flush=True)
                    result = await asyncio.wait_for(operation(), timeout=95)
                    checkpoint.write(key, result)
                apply(result)
        except Exception as exc:
            failures.append({"source": key[0], "scope": list(key[1:]), **failure_details(exc)})

    def merge_settings(result):
        for campaign, fields in result.items():
            settings.setdefault(campaign, {}).update({key: value for key, value in fields.items() if value is not None})

    for item in rows:
        account = item["account"]
        campaign = item["campaign_id"]
        name = item.get("direct_scope", account)
        scope = registry.scopes[name]
        if (int(campaign) not in scope.direct_campaign_ids or scope.product not in (None, project)
                or not scope.valid_from <= period.start <= period.end <= scope.valid_to):
            raise ValueError
        by_account.setdefault((account, name), []).append(item)
        for route in metrika_route_specs(item):
            scope = registry.scopes[route["scope"]]
            if scope.product != project or int(campaign) not in scope.campaign_ids or not scope.valid_from <= period.start <= period.end <= scope.valid_to:
                continue
            for page in scope.entry_pages:
                for counter in scope.counters.values():
                    by_page.setdefault(page, {}).setdefault(counter.id, {})[int(campaign)] = (scope, counter, route["scope"])
    jobs = []
    for (account, name), items in by_account.items():
        scope = registry.scopes[name]
        if any(not item.get("currency") for item in items):
            jobs.append(read(("direct_currency", account, scope.client_id), lambda scope=scope: cabinet_currency(scope, transport),
                             lambda value, account=account: currency.update({account: value})))
        all_ids = sorted(int(item["campaign_id"]) for item in items)
        for offset in range(0, len(all_ids), 50):
            ids = all_ids[offset:offset + 50]
            jobs.append(read(("direct_settings_current_core", account, scope.client_id, *ids),
                             lambda scope=scope, ids=ids: direct_settings(scope, ids, transport), merge_settings))
            jobs.append(read(("direct_settings_current", account, scope.client_id, *ids),
                             lambda scope=scope, ids=ids: direct_settings(scope, ids, transport, details=True), merge_settings))
            jobs.append(read(("direct_placements", account, *dates, *ids),
                             lambda scope=scope, ids=ids: placements(scope, ids, period, transport), placement.update))

    observed = {}
    for row in findings:
        pair = row["domain"], row["path"]
        observed.setdefault(pair, set()).update((str(row["campaign_id"]), check["counter_id"]) for check in row["evidence"]
                                               if check.get("visit_reason") == "available" and (check.get("visit_count") or 0) > 0)
    for page, counters in by_page.items():
        jobs.append(read(("landing_content_current", *page),
                         lambda page=page: retry_read(page_text, *page, transport, attempt_timeout=15),
                         lambda value, page=page: content.update({page: value})))
        if len(counters) != 1:
            failures.append({"source": "landing_metrics", "scope": list(page), "reason": "overlapping_counters_unresolved"})
            continue
        _, campaigns = next(iter(counters.items()))
        ids = sorted(campaigns)
        scope, counter, _ = campaigns[ids[0]]
        for campaign, observed_counter in observed.get(page, ()):
            if campaign not in {str(value) for value in ids} or observed_counter != counter.id:
                break
        else:
            goal_rows = [[row for row in goals if row["group"] == "direct_conversions"
                          and int(row["campaign_id"]) == campaign and row["counter_id"] == counter.id and row["scope"] == route]
                         for campaign, (_, _, route) in campaigns.items()]
            eligible = [rows[0]["goal_id"] if len(rows) == 1 and rows[0]["status"] == "available"
                        and not rows[0].get("period_partial") else None for rows in goal_rows]
            goal = eligible[0] if all(value == eligible[0] for value in eligible) else None
            union = replace(scope, campaign_ids=tuple(ids), entry_urls=(), entry_pages=(page,))
            jobs.append(read(("landing_metrics_base", *page, counter.id, *dates, *ids),
                             lambda union=union, counter=counter, ids=ids: landing_metrics(union, counter, ids, period, None, transport),
                             lambda value, page=page: pages[page].update(value)))
            if goal is not None:
                jobs.append(read(("landing_metrics_conversion", *page, counter.id, *dates, goal, *ids),
                                 lambda union=union, counter=counter, ids=ids, goal=goal: landing_metrics(union, counter, ids, period, goal, transport),
                                 lambda value, page=page: pages[page].update(value)))
            else:
                failures.append({"source": "landing_metrics_conversion", "scope": list(page),
                                 "reason": "no_single_confirmed_goal_for_full_coverage"})
            continue
        failures.append({"source": "landing_metrics", "scope": list(page), "reason": "unverified_campaign_or_counter"})
    await asyncio.gather(*jobs)
    for page, measures in pages.items():
        if "conversion_visits" in measures and measures["conversion_visits"] != measures.get("visits"):
            measures.pop("conversion", None)
            failures.append({"source": "landing_metrics_conversion", "scope": list(page), "reason": "denominators_differ"})
    return {"currency": currency, "settings": settings, "placement": placement, "pages": pages, "content": content,
            "failures": failures}
