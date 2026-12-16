"""Private acquisition of scoped Yandex evidence and campaign expenses for CRM."""

import asyncio
import csv
import io
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx

from crm_leads import CRMError, DECIMAL, DIRECT_ID, _datetime
from crm_network import retry_read
from phase1_metrika import report_query
from phase1_readonly import (
    _DIRECT, _METRIKA, _check_direct_result, _direct_headers, _direct_json, _direct_report,
    _http_client, _require_direct_cabinet,
)
from phase1_reports import MAX_DAYS, MAX_RETRY_SECONDS, MAX_ROWS, _body, _unique_json_keys
from phase1_routing import _MAX_FILTER_CONDITIONS, _MAX_FILTER_LENGTH, _visit_filter

_UTM = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
_VISIT_FIELDS = (
    "ym:s:clientID", "ym:s:dateTime", "ym:s:lastDirectClickOrder",
    "ym:s:lastDirectClickBanner", "ym:s:startURL",
)
_AD_PARAMS = {
    "FieldNames": ["Id", "CampaignId"],
    "TextAdFieldNames": ["Href"], "ResponsiveAdFieldNames": ["Href"],
}
ADS_CAMPAIGN_LIMIT = 10
_STATES = {"ON", "OFF", "SUSPENDED", "ENDED", "ARCHIVED", "CONVERTED", "UNKNOWN"}
_CAMPAIGN_SCOPE = "ID кампании не входит в разрешённую область проекта или периода."


@dataclass
class AdSources:
    evidence: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(set)))
    spend: dict = field(default_factory=dict)
    status: dict = field(default_factory=lambda: {"direct_spend": "not_configured", "utm": "not_configured", "metrika": "not_configured"})
    selection_mode: str = "active"
    selection_status: str = "not_configured"
    selected: dict = field(default_factory=dict)
    metrika_coverage: dict = field(default_factory=dict)
    failures: list = field(default_factory=list)
    landing_evidence: dict = field(default_factory=lambda: defaultdict(set))
    account_evidence: dict = field(default_factory=lambda: defaultdict(set))


def _values_from_url(url):
    query = parse_qs(urlsplit(url).query, keep_blank_values=True, max_num_fields=100)
    return {key: values[0] for key, values in query.items() if len(values) == 1}


def _landing_allowed(scope, url):
    parsed = urlsplit(url)
    return (
        parsed.scheme in {"http", "https"} and parsed.hostname is not None
        and (not scope.entry_urls or url in scope.entry_urls)
        and (not scope.entry_pages or (parsed.hostname, parsed.path) in scope.entry_pages)
    )


def metrika_route_specs(item):
    if "metrika_scope" in item:
        return ({"scope": item["metrika_scope"], "timezone": item["metrika_timezone"]},)
    return item.get("metrika_routes", ())


def _scope_campaigns(config, registry, project, start, end):
    grouped = defaultdict(list)
    seen = set()
    for item in config["campaigns"]:
        if item["project"] != project:
            continue
        name = item.get("direct_scope", item["account"])
        scope = registry.scopes.get(name)
        campaign = int(item["campaign_id"])
        if (
            scope is None or scope.product not in (None, project) or campaign not in scope.direct_campaign_ids
            or not scope.valid_from <= start <= end <= scope.valid_to
        ):
            raise ValueError
        if (scope.client_id, campaign) in seen:
            raise ValueError
        seen.add((scope.client_id, campaign))
        for route in metrika_route_specs(item):
            metrika_scope = registry.scopes.get(route["scope"])
            if (
                metrika_scope is None or metrika_scope.product != project or campaign not in metrika_scope.campaign_ids
                or metrika_scope.client_id != scope.client_id or not metrika_scope.counters
            ):
                raise ValueError
        grouped[name].append(item)
    return grouped


def _strategy_goals(value):
    goals = set()
    if isinstance(value, dict):
        for key, entry in value.items():
            if key == "GoalId" and type(entry) is int and entry > 0:
                goals.add(entry)
            elif isinstance(entry, (dict, list)):
                goals.update(_strategy_goals(entry))
    elif isinstance(value, list):
        for entry in value:
            goals.update(_strategy_goals(entry))
    return goals


_STRATEGY_FIELDS = {
    "TextCampaignFieldNames": ["BiddingStrategy", "PriorityGoals"],
    "UnifiedCampaignFieldNames": ["BiddingStrategy", "PriorityGoals"],
    "CpmBannerCampaignFieldNames": ["BiddingStrategy"],
}


def _campaign_goal_metadata(row):
    metadata = {}
    for kind in ("TextCampaign", "UnifiedCampaign", "CpmBannerCampaign"):
        details = row.get(kind) or {}
        for source, target in (("BiddingStrategy", "optimization_goal_ids"), ("PriorityGoals", "priority_goal_ids")):
            if isinstance(details.get(source), dict):
                metadata[target] = sorted(_strategy_goals(details[source]))
    return metadata


async def _campaign_states(scope, items, transport, *, strategy_metadata=None):
    headers = _direct_headers(scope)
    await retry_read(_require_direct_cabinet, scope, headers, transport,
                     max_wait=MAX_RETRY_SECONDS, attempt_timeout=15)
    url = f"{_DIRECT}/v501/campaigns"
    ids = {int(item["campaign_id"]): (item["account"], item["campaign_id"]) for item in items}
    states = {}
    ordered = sorted(ids)
    for offset in range(0, len(ordered), 100):
        batch = ordered[offset:offset + 100]
        async with _http_client(url, headers, operation="get", transport=transport, direct_campaigns=batch) as client:
            data = await retry_read(_direct_json, url, headers, {
                "FieldNames": ["Id", "State"], "SelectionCriteria": {"Ids": batch},
                **(_STRATEGY_FIELDS if strategy_metadata is not None else {}),
            }, client, max_wait=MAX_RETRY_SECONDS, attempt_timeout=15)
        _check_direct_result(data, "campaigns", batch)
        rows = data["result"]["Campaigns"]
        if "LimitedBy" in data["result"] or sorted(row["Id"] for row in rows) != batch:
            raise ValueError
        for row in rows:
            state = row["State"]
            if state not in _STATES:
                raise ValueError
            identity = ids[row["Id"]]
            states[identity] = state
            if strategy_metadata is not None:
                strategy_metadata[identity] = _campaign_goal_metadata(row)
    return states


async def _campaign_costs(scope, items, start, end, transport, *, checkpoint=None, scope_name=None):
    ids = sorted(int(item["campaign_id"]) for item in items)
    costs = defaultdict(Decimal)
    headers = _direct_headers(scope)
    for offset in range(0, len(ids), MAX_ROWS):
        batch = ids[offset:offset + MAX_ROWS]
        max_days = min(MAX_DAYS, MAX_ROWS // len(batch))
        first = start
        while first <= end:
            last = min(first + timedelta(days=max_days - 1), end)
            key = ("spend-slice", scope_name, batch, first.isoformat(), last.isoformat())
            values = None if checkpoint is None else checkpoint.read(key)
            if values is None:
                values = []
                raw = await retry_read(_direct_report, scope, headers, transport, {
                    "date_from": first.isoformat(), "date_to": last.isoformat(),
                    "campaign_ids": batch, "report_type": "CAMPAIGN_PERFORMANCE_REPORT",
                    "field_names": ["Date", "CampaignId", "Cost"],
                }, batch)
                seen = set()
                for row in csv.DictReader(io.StringIO(raw), delimiter="\t"):
                    day, campaign = row["Date"], row["CampaignId"]
                    amount = Decimal(row["Cost"])
                    if (
                        not first.isoformat() <= day <= last.isoformat() or (day, campaign) in seen
                        or not amount.is_finite() or amount < 0
                    ):
                        raise ValueError
                    seen.add((day, campaign))
                    values.append([campaign, str(amount)])
                if checkpoint is not None:
                    checkpoint.write(key, values)
            for campaign, amount in values:
                costs[campaign] += Decimal(amount)
            first = last + timedelta(days=1)
    return {
        (item["account"], item["campaign_id"]): {
            "amount": str(costs[item["campaign_id"]]), "currency": item.get("currency"), "vat": "included",
        }
        for item in items if item["campaign_id"] in costs
    }


async def _ads_catalog(scope, items, transport, *, checkpoint=None, scope_name=None):
    campaigns = {int(item["campaign_id"]): item for item in items}
    headers = _direct_headers(scope)
    catalog = []
    await retry_read(_require_direct_cabinet, scope, headers, transport,
                     max_wait=MAX_RETRY_SECONDS, attempt_timeout=15)
    url = f"{_DIRECT}/v501/ads"
    ids = sorted(campaigns)
    for index in range(0, len(ids), ADS_CAMPAIGN_LIMIT):
        batch = ids[index:index + ADS_CAMPAIGN_LIMIT]
        offset = 0
        async with _http_client(url, headers, operation="get", transport=transport, direct_campaigns=batch) as client:
            while True:
                page_key = ("ads-page", scope_name, batch, offset)
                saved = None if checkpoint is None else checkpoint.read(page_key)
                if saved is None:
                    records = []
                    data = await retry_read(_direct_json, url, headers, {
                        **_AD_PARAMS, "SelectionCriteria": {"CampaignIds": batch}, "Page": {"Offset": offset, "Limit": 500},
                    }, client, max_wait=MAX_RETRY_SECONDS, attempt_timeout=15)
                    _check_direct_result(data, "ads", batch)
                    for ad in data["result"]["Ads"]:
                        item = campaigns[ad["CampaignId"]]
                        ad_id = str(ad["Id"])
                        if not DIRECT_ID.fullmatch(ad_id) or (item["ad_ids"] and ad_id not in item["ad_ids"]):
                            continue
                        target = (item["account"], item["campaign_id"], ad_id)
                        for key in ("TextAd", "ResponsiveAd"):
                            href = (ad.get(key) or {}).get("Href")
                            if isinstance(href, str) and _landing_allowed(scope, href):
                                query = {key: value for key, value in _values_from_url(href).items() if key in _UTM}
                                for param, value in query.items():
                                    query[param] = value.replace("{campaign_id}", target[1]).replace("{ad_id}", target[2])
                                records.append((target, query))
                    more = data["result"].get("LimitedBy")
                else:
                    records, more = saved
                if more is not None and (type(more) is not int or more <= offset):
                    raise ValueError
                if saved is None and checkpoint is not None:
                    checkpoint.write(page_key, [records, more])
                catalog.extend(records)
                if more is None:
                    break
                offset = more
    return catalog


def _utm_match(row, query):
    supplied = row[8:]
    return (
        all(supplied[:3])
        and all("{" not in value and "}" not in value for value in supplied)
        and all(supplied[index] == query.get(key) for index, key in enumerate(_UTM[:3]))
    )


def _utm_targets(row, catalog):
    for (account, campaign, ad), query in catalog:
        if _utm_match(row, query):
            content = row[11]
            term = row[12]
            if term and query.get("utm_term") and "{" not in query["utm_term"] and term != query["utm_term"]:
                continue
            yield account, campaign, ad if content and content == query.get("utm_content") else ""


def _timestamp(value, zone):
    dt = _datetime(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=zone)


async def _metrika_page(client, url, headers, params):
    async with client.stream("GET", url, headers=headers, params=params, timeout=15) as response:
        return await _body(response, {"application/json"})


async def _visit_rows(scope, item, counter, keys, first, last, transport, *, by_roistat):
    campaign = item["campaign_id"]
    base = _visit_filter([int(campaign)], scope.entry_urls, scope.entry_pages)
    predicates = (
        [f"ym:s:startURL=@'roistat_visit={value}'" for value in keys] if by_roistat
        else [f"ym:s:clientID=={value}" for value in keys]
    )
    filters = base + " AND (" + " OR ".join(predicates) + ")"
    if (
        1 + len(scope.entry_urls) + 2 * len(scope.entry_pages) + len(keys) > _MAX_FILTER_CONDITIONS
        or len(filters) > _MAX_FILTER_LENGTH
    ):
        raise ValueError
    url = f"{_METRIKA}/stat/v1/data"
    headers = {"Authorization": f"OAuth {counter.token}", "Accept-Encoding": "identity"}
    offset, expected_total = 1, None
    while True:
        params = report_query({
            "counter_id": counter.id, "metrics": ["ym:s:visits"], "dimensions": list(_VISIT_FIELDS),
            "date1": first.isoformat(), "date2": last.isoformat(), "filters": filters,
            "limit": MAX_ROWS, "offset": offset, "sort": list(_VISIT_FIELDS),
        })
        async with _http_client(
            url, headers, operation="metrika", transport=transport,
            counter_id=counter.id, metrika_query=httpx.QueryParams(params),
        ) as client:
            raw = await retry_read(_metrika_page, client, url, headers, params, attempt_timeout=15)
        page = json.loads(raw, object_pairs_hook=_unique_json_keys)
        rows, total = page["data"], page["total_rows"]
        if (
            page.get("sampled") is not False or page.get("total_rows_rounded", False)
            or type(total) is not int or total < 0 or (expected_total is not None and total != expected_total)
            or not isinstance(rows, list) or len(rows) != min(MAX_ROWS, max(0, total - offset + 1))
        ):
            raise ValueError
        expected_total = total
        for row in rows:
            client, dt, order, ad, url_label = row["dimensions"]
            client_id = str(client.get("id") or client.get("name") or "")
            campaign_id = str(order.get("id") or "")
            ad_id = str(ad.get("id") or "")
            landing = url_label.get("name")
            if (not by_roistat and client_id not in keys) or (campaign_id and campaign_id != campaign):
                raise ValueError
            # A native privacy-suppressed URL cannot establish the corroborating link.
            if campaign_id and isinstance(landing, str) and landing.startswith(("https://", "http://")):
                if not _landing_allowed(scope, landing):
                    raise ValueError
                values = _values_from_url(landing)
                key = values.get("roistat_visit") if by_roistat else client_id
                if key in keys and dt.get("name"):
                    parsed = urlsplit(landing)
                    page = (parsed.hostname, parsed.path or "/")
                    yield key, dt["name"], ad_id if DIRECT_ID.fullmatch(ad_id) else "", values, page
        offset += len(rows)
        if offset > total:
            return


async def _visit_evidence(scope, item, candidates, earliest, latest, lookback, crm_zone, transport, *, by_roistat=False,
                          checkpoint=None, progress_matches=None, progress=None, missing_batches=None):
    if not candidates:
        return []
    zone = ZoneInfo(item["metrika_timezone"])
    first = max(scope.valid_from, earliest - timedelta(days=lookback + 1))
    last = min(scope.valid_to, latest + timedelta(days=1), datetime.now(zone).date())
    if first > last:
        return []
    matches = []
    client_ids = sorted(candidates)
    batch_size = min(10, _MAX_FILTER_CONDITIONS - 1 - len(scope.entry_urls) - 2 * len(scope.entry_pages))
    if batch_size < 1:
        raise ValueError
    for counter in scope.counters.values():
        for offset in range(0, len(client_ids), batch_size):
            ids = client_ids[offset:offset + batch_size]
            key = ("visits", item["account"], item["campaign_id"], counter.id, scope.entry_urls, scope.entry_pages,
                   first.isoformat(), last.isoformat(), lookback, by_roistat, ids)
            cached = None if checkpoint is None else checkpoint.read(key)
            if cached is None and missing_batches is not None:
                missing_batches.append(len(ids))
                continue
            if cached is None:
                batch = []
                async for client, when, ad, query, page in _visit_rows(
                    scope, item, counter, ids, first, last, transport, by_roistat=by_roistat,
                ):
                    visit_time = _timestamp(when, zone)
                    if item["ad_ids"] and ad not in item["ad_ids"]:
                        ad = ""
                    target = (item["account"], item["campaign_id"], ad)
                    for day, lead_id, row in candidates[client]:
                        created = _timestamp(row[1], crm_zone)
                        if visit_time.astimezone(crm_zone).date() < day - timedelta(days=lookback) or visit_time >= created:
                            continue
                        methods = set()
                        if not by_roistat and _utm_match(row, query) and all(
                            not row[i + 8] or row[i + 8] == query.get(key) for i, key in enumerate(_UTM)
                        ):
                            methods.update(("client_id", "utm"))
                        if row[6] and row[6] == query.get("roistat_visit"):
                            methods.add("roistat")
                            if not by_roistat:
                                methods.add("client_id")
                        if methods:
                            batch.append((lead_id, target, methods, page))
                if checkpoint is not None:
                    checkpoint.write(key, [[lead_id, target, sorted(methods), page] for lead_id, target, methods, page in batch])
            else:
                fallback = scope.entry_pages[0] if len(scope.entry_pages) == 1 and not scope.entry_urls else None
                batch = [(lead_id, tuple(target), set(methods), tuple(page[0]) if page and page[0] else fallback)
                         for lead_id, target, methods, *page in cached]
            if progress_matches is None:
                matches.extend(batch)
            else:
                progress_matches.extend(batch)
            if progress is not None and (offset // batch_size + 1) % 10 == 0:
                progress(f"пакетов проверено: {offset // batch_size + 1}")
    return matches


async def collect_ad_sources(config, registry, leads, *, project, start, end, zone,
                             campaign_mode="active", campaign_ids=None, transport=None, budget=48,
                             checkpoint=None, progress=None, delivery=None, delivery_partial=False, cache_only=False,
                             track_landings=False):
    if cache_only and (checkpoint is None or delivery is None):
        raise CRMError("Для офлайн-пересчёта нужны сохранённая открутка и контрольные точки.")
    sources = AdSources(selection_mode=campaign_mode)
    if registry is None:
        if campaign_ids is not None:
            raise CRMError(_CAMPAIGN_SCOPE)
        return sources
    try:
        scopes = _scope_campaigns(config, registry, project, start, end)
    except ValueError:
        if campaign_ids is not None:
            raise CRMError(_CAMPAIGN_SCOPE) from None
        sources.selection_status = "scope_unavailable"
        sources.status.update(direct_spend="scope_unavailable", utm="scope_unavailable", metrika="scope_unavailable")
        return sources
    requested = set(map(str, campaign_ids)) if campaign_ids is not None else None
    if delivery is not None and requested is None:
        raise CRMError(_CAMPAIGN_SCOPE)
    if requested is not None and not requested <= {
        item["campaign_id"] for items in scopes.values() for item in items
    }:
        raise CRMError(_CAMPAIGN_SCOPE)
    if not scopes:
        return sources

    if budget <= 0:
        sources.selection_status = "timeout"
        sources.status.update(direct_spend="timeout", utm="timeout", metrika="timeout")
        return sources
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    direct_limit = asyncio.Semaphore(3)
    metrika_limit = asyncio.Semaphore(3)

    def emit(source, scope, status):
        if progress is not None:
            progress(source, scope, status)

    async def perform(source, scope, action, gate, seconds):
        emit(source, scope, "start")
        try:
            async with gate:
                result = await asyncio.wait_for(action(), timeout=min(seconds, max(0, deadline - loop.time())))
        except asyncio.CancelledError:
            sources.failures.append({"source": source, "scope": scope, "error": "TimeoutError"})
            raise
        except Exception as exc:
            sources.failures.append({"source": source, "scope": scope, "error": type(exc).__name__})
            emit(source, scope, type(exc).__name__)
            return None
        emit(source, scope, "done")
        return result

    async def bounded(jobs, timeout):
        tasks = [asyncio.create_task(job) for job in jobs]
        if not tasks:
            return []
        try:
            await asyncio.wait(tasks, timeout=max(0, timeout))
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
        return [None if isinstance(result, BaseException) else result for result in results]

    async def cached(key, operation, encode=lambda value: value, decode=lambda value: value):
        if checkpoint is None:
            return await operation()
        data = checkpoint.read(key)
        if data is not None:
            emit(key[0], str(key[1]), "reused")
            return decode(data)
        value = await operation()
        checkpoint.write(key, encode(value))
        return value

    def pack_pairs(mapping):
        return [[*key, value] for key, value in mapping.items()]

    def unpack_pairs(rows):
        return {(account, campaign): value for account, campaign, value in rows}

    async def read_states(name, rows):
        return await perform("selection", name, lambda: cached(
            ("selection", name, [item["campaign_id"] for item in rows]),
            lambda: _campaign_states(registry.scopes[name], rows, transport), pack_pairs, unpack_pairs,
        ), direct_limit, min(30, budget / 3))

    if delivery is not None:
        delivered = {(item["account"], item["campaign_id"]) for items in scopes.values() for item in items
                     if item["campaign_id"] in requested}
        if delivered != delivery.keys() or set(requested) != {key[1] for key in delivered}:
            raise CRMError(_CAMPAIGN_SCOPE)
        sources.selection_mode = "delivered"
        sources.selection_status = "incomplete" if delivery_partial else "verified"
        sources.selected = dict.fromkeys(delivered, "DELIVERED")
    else:
        state_jobs = []
        for name, items in scopes.items():
            items_for_states = [item for item in items if requested is None or item["campaign_id"] in requested]
            if items_for_states:
                state_jobs.append(read_states(name, items_for_states))
        state_results = await bounded(state_jobs, min(30, budget / 3))
        states = {key: state for result in state_results if result for key, state in result.items()}
        failed_selection = any(result is None for result in state_results)
        unknown_states = campaign_mode == "active" and "UNKNOWN" in states.values()
        sources.selection_status = "incomplete" if failed_selection or unknown_states else "verified"
        sources.selected = {key: state for key, state in states.items() if campaign_mode != "active" or state == "ON"}

    campaign_projects = defaultdict(set)
    for item in config["campaigns"]:
        campaign_projects[item["campaign_id"]].add(item["project"])
    catalog, visits = [], []
    candidates, roistat_candidates = defaultdict(list), defaultdict(list)
    current = {}
    for lead_id, variants in leads.items():
        if len(variants) == 1 and not lead_id.startswith("\x00"):
            alias, day, _, row = next(iter(variants))
            if alias == project and start <= day <= end and config["stages"].get(row[3]) != config["test_category"]:
                current[lead_id] = row
                if row[7] and (row[6] or all(row[8:11])):
                    candidates[row[7]].append((day, lead_id, row))
                elif DECIMAL.fullmatch(row[6]):
                    roistat_candidates[row[6]].append((day, lead_id, row))

    async def read_spend(name, items):
        result = await perform("direct_spend", name, lambda: cached(
            ("direct_spend", name, start.isoformat(), end.isoformat(), [item["campaign_id"] for item in items]),
            lambda: _campaign_costs(registry.scopes[name], items, start, end, transport,
                                    checkpoint=checkpoint, scope_name=name), pack_pairs, unpack_pairs,
        ), direct_limit, 90)
        if result is not None:
            sources.spend.update(result)

    async def read_catalog(name, items):
        result = await perform("utm", name, lambda: cached(
            ("utm", name, [item["campaign_id"] for item in items]),
            lambda: _ads_catalog(registry.scopes[name], items, transport, checkpoint=checkpoint, scope_name=name),
        ), direct_limit, 120)
        if result is not None:
            catalog.extend(result)

    async def read_visits(item, route):
        name = route["scope"]
        scope = registry.scopes[name]
        key = item["account"], item["campaign_id"]
        coverage = sources.metrika_coverage.get(key)
        if not scope.valid_from <= start <= end <= scope.valid_to and coverage is not None:
            reasons = coverage["reasons"]
            reasons["period_not_fully_covered"] = reasons.get("period_not_fully_covered", 0) + 1
            if coverage["status"] != "unavailable":
                coverage["status"] = "partial"
        if max(start, scope.valid_from) > min(end, scope.valid_to):
            return
        async def route_visits():
            missing = [] if cache_only else None
            retain_pages = cache_only or track_landings
            route_matches = [] if retain_pages else visits
            try:
                for by_roistat, keys in ((False, candidates), (True, roistat_candidates)):
                    result = await _visit_evidence(
                        scope, {**item, "metrika_timezone": route["timezone"]}, keys, start, end,
                        config.get("visit_lookback_days", 7), zone, transport, by_roistat=by_roistat,
                        checkpoint=checkpoint, progress_matches=route_matches, missing_batches=missing,
                        progress=(lambda message: emit("metrika", name, message)) if progress else None,
                    )
                    route_matches.extend(result)
            finally:
                if retain_pages:
                    visits.extend(route_matches)
                    for lead_id, target, _, page in route_matches:
                        sources.landing_evidence[(lead_id, *target[:2])].add(page)
            if cache_only:
                if missing:
                    sources.failures.append({"source": "metrika", "scope": name, "error": "missing_cached_batches",
                                             "batches": len(missing)})
            return not missing

        done = False
        try:
            done = await perform("metrika", name, route_visits, metrika_limit, 180)
        finally:
            if not done and coverage is not None:
                reasons = coverage["reasons"]
                reasons["route_request_failed"] = reasons.get("route_request_failed", 0) + 1
                if coverage["status"] != "unavailable":
                    coverage["status"] = "partial"

    spend_jobs, catalog_jobs, selected_routes, other_routes = [], [], [], []
    for name, items in scopes.items():
        selected = [item for item in items if (item["account"], item["campaign_id"]) in sources.selected]
        single_product = [item for item in selected if len(campaign_projects[item["campaign_id"]]) == 1]
        if delivery is not None:
            for item in single_product:
                key = item["account"], item["campaign_id"]
                if delivery[key].get("cost") is not None:
                    sources.spend[key] = {"amount": delivery[key]["cost"], "currency": item.get("currency"),
                                          "vat": "included"}
        else:
            if single_product:
                spend_jobs.append(read_spend(name, single_product))
            if any(all(row[8:11]) for row in current.values()):
                catalog_jobs.append(read_catalog(name, items))
        for item in (selected if delivery is not None else items):
            key = item["account"], item["campaign_id"]
            coverage = item.get("metrika_coverage")
            routes = metrika_route_specs(item)
            if key in sources.selected and (coverage is not None or routes):
                sources.metrika_coverage[key] = ({"status": coverage["status"], "reasons": dict(coverage["reasons"])}
                                                 if coverage else {"status": "ready", "reasons": {}})
            jobs = selected_routes if key in sources.selected else other_routes
            jobs.extend(read_visits(item, route) for route in routes)

    await bounded(spend_jobs + catalog_jobs + selected_routes + other_routes, deadline - loop.time())
    failed = {item["source"] for item in sources.failures}
    spend_ok = sources.selection_status == "verified" and sources.spend.keys() == sources.selected.keys()
    sources.status["direct_spend"] = (
        "available" if sources.selected else "no_campaigns"
    ) if spend_ok else "incomplete"
    sources.status["utm"] = ("historical_ads_unverified" if delivery is not None
                             else "incomplete" if "utm" in failed else "available")
    if selected_routes or other_routes or sources.metrika_coverage:
        partial = any(coverage["status"] in {"partial", "unavailable"} for coverage in sources.metrika_coverage.values())
        sources.status["metrika"] = "incomplete" if "metrika" in failed or partial else "available"
    if "utm" not in failed:
        for lead_id, row in current.items():
            for target in _utm_targets(row, catalog):
                sources.evidence[lead_id][target].add("utm")
    for lead_id, target, methods, _ in visits:
        sources.evidence[lead_id][target].update(methods)
    return sources
