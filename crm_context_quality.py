"""Audit coverage and safe, local diagnostics for reporting inputs."""

import asyncio
from collections import Counter
from dataclasses import replace

import httpx

from crm_ad_sources import metrika_route_specs
from crm_context_enrichment import cabinet_currency, direct_settings, failure_details, landing_metrics
from crm_context_reports import AD_GOALS, CAMPAIGN_SETTINGS, COLUMNS, MEETINGS
from crm_metrika_discover import _state_json
from crm_sheets import _roistat_visits
from phase1_readonly import _tls_context
from phase1_routing import Registry, _load_scopes

_CORE = {
    "contractors": ("contractor", "login", "cost", "gross_leads", "trash_leads", "quality_leads", "gross_cpl", "quality_cpl"),
    "campaigns": ("campaign_name", "state", "campaign_type", "cost", "impressions", "clicks", "direct_goals",
                  "gross_leads", "trash_leads", "quality_leads", "gross_cpl", "quality_cpl"),
    "landings": ("landing", "visits", "bounce", "duration", "conversion", "gross_leads", "quality_leads"),
}
_MEETINGS = {field for field, _ in MEETINGS}
_CRM = {"gross_leads", "in_work", "qualified_stage", "converted_stage", "unanswered_valid_number", "trash_leads",
        "quality_leads", "qualified_leads", "trash_share", "qualified_share", "gross_cpl", "quality_cpl", "qualified_cpl"}
_SETTINGS = {field for field, _ in CAMPAIGN_SETTINGS}
_GOALS = {field for field, _ in AD_GOALS}


def cause(kind, field, row, coverage, source_gaps):
    if field in _MEETINGS:
        return "deferred_meetings"
    if field in _CRM:
        if not coverage.get("crm_snapshot"):
            return "crm_snapshot_unavailable"
        if kind == "landings":
            return "no_complete_page_lead_attribution"
        if field in {"gross_cpl", "quality_cpl", "qualified_cpl"}:
            leads = row.get({"gross_cpl": "gross_leads", "quality_cpl": "quality_leads",
                             "qualified_cpl": "qualified_leads"}[field])
            if leads == 0:
                return "zero_denominator"
            if row.get("cost") is None or not row.get("currency"):
                return "unconfirmed_spend_or_currency"
        if coverage.get("statuses", {}).get("utm") == "historical_ads_unverified":
            return "historical_utm_unverified"
        return "no_complete_campaign_attribution"
    if field in _SETTINGS:
        if field in row.get("current_settings", {}):
            return "historical_settings_unavailable"
        source = "direct_placements" if field == "placement" else "direct_settings_current"
        if any(name.startswith(source) for name in source_gaps):
            return "direct_query_failed"
        return "no_value_exposed_by_direct"
    if field in _GOALS:
        if field == "direct_goal_cost":
            return "no_verified_cost_for_goal_scope"
        if row.get("goal_details"):
            return "goal_not_confirmed_or_not_available"
        if not coverage.get("metrika_routes"):
            return "no_verified_metrika_route"
        return "goal_report_missing_or_not_classified"
    if field in {"visits", "bounce", "duration", "conversion"}:
        if coverage.get("overlapping_counters"):
            return "possible_counter_overlap"
        if field == "conversion":
            return "no_confirmed_goal_and_visit_denominator"
        return "metrika_page_measurement_unavailable"
    if field in {"cost", "clicks"} and kind == "landings":
        return "no_verified_landing_spend_or_click_split"
    if field in {"offer", "cta"}:
        return "historical_landing_content_unavailable"
    if field in {"ctr", "cpc"}:
        return "absent_or_zero_denominator"
    if field in {"contractor", "login", "assignment_period"}:
        return "no_single_confirmed_assignment"
    return "source_value_missing"


def audit_quality(data):
    products = {}
    blocked = False
    partial = False
    for project, product in data["products"].items():
        coverage = product.get("source_coverage", {})
        gaps = product.get("enrichment_gaps", [])
        sources = {row["source"] for row in gaps}
        fields, core_missing = {}, {}
        failures = Counter((row["source"], row["reason"], row.get("http_status"), row.get("api_code"))
                           for row in [*gaps, *product.get("attribution_gaps", [])])
        for kind, columns in COLUMNS.items():
            rows = product[kind]
            if kind == "contractors":
                rows = [row for row in rows if not str(row.get("contractor")).startswith("Итого · ")]
            fields[kind] = results = {}
            for field, _ in columns:
                measured = sum(row.get(field) is not None for row in rows)
                lower = sum(row.get(field) is None and field in row.get("lower_bounds", {}) for row in rows)
                reasons = Counter(cause(kind, field, row, coverage, sources) for row in rows if row.get(field) is None)
                results[field] = {"filled": measured, "confirmed_lower_bound": lower, "missing": dict(reasons)}
                required = len(rows) - reasons["zero_denominator"]
                if field in _CORE[kind] and measured < required:
                    core_missing.setdefault(kind, []).append(field)
                    blocked |= measured == 0
                    partial = True
            if not rows:
                core_missing[kind] = list(_CORE[kind])
                blocked = True
        products[project] = {"field_coverage": fields, "core_missing": core_missing, "source_coverage": coverage,
                             "failed_checks": [{"source": key[0], "reason": key[1], "http_status": key[2],
                                                "api_code": key[3], "count": count} for key, count in failures.items()]}
    status = "blocked" if blocked or not products else "partial" if partial or data.get("limitations") else "complete"
    return {"status": status, "products": products}


class DiagnosticTransport(httpx.AsyncBaseTransport):
    """Count statuses by fixed service names, with no request URLs or payload retained."""

    def __init__(self):
        self.inner = httpx.AsyncHTTPTransport(verify=_tls_context(), trust_env=False)
        self.counts = Counter()

    async def handle_async_request(self, request):
        host = request.url.host
        services = {
            "api.direct.yandex.com": "direct", "api.direct.yandex.ru": "direct",
            "api-metrika.yandex.net": "metrika", "oauth2.googleapis.com": "google_oauth",
            "sheets.googleapis.com": "google_sheets", "cloud.roistat.com": "roistat",
        }
        service = services.get(host, "landing_http")
        endpoint = request.url.path.rsplit("/", 1)[-1] if service == "direct" else "api"
        if endpoint not in {"api", "campaigns", "clients", "reports", "ads"}:
            endpoint = "other"
        try:
            response = await self.inner.handle_async_request(request)
        except httpx.RequestError as exc:
            self.counts[service, endpoint, type(exc).__name__] += 1
            raise
        self.counts[service, endpoint, str(response.status_code)] += 1
        return response

    def summary(self):
        return [{"source": source, "operation": endpoint, "outcome": outcome, "count": count}
                for (source, endpoint, outcome), count in sorted(self.counts.items())]


async def probe_sources(directory, settings, project_names, period, environment, zone, transport):
    compiled = _state_json(directory / "registry.json")
    registry = Registry(_load_scopes(compiled, "auditor-routes", environment))
    config = _state_json(directory / "crm-config.json")
    delivery = _state_json(directory / "delivery.json")["campaigns"]
    active = {(row["product"], row["account"], str(row["campaign_id"])) for row in delivery}
    results = {}
    for project in project_names:
        print(f"[Диагностика] {project} · Директ, Метрика, Roistat", flush=True)
        report = {"direct": [], "metrika": []}
        items = [row for row in config["campaigns"] if row["project"] == project and
                 (project, row["account"], row["campaign_id"]) in active]
        seen = set()
        for row in items:
            account = row["account"]
            if account not in seen:
                seen.add(account)
                scope = registry.scopes.get(row.get("direct_scope", account))
                if scope is None or int(row["campaign_id"]) not in scope.direct_campaign_ids:
                    report["direct"].append({"status": "unavailable", "reason": "campaign_outside_direct_scope"})
                    continue
                try:
                    result = await asyncio.wait_for(direct_settings(scope, [int(row["campaign_id"])], transport), timeout=30)
                    fields = sorted(key for key, value in result[row["campaign_id"]].items() if value is not None)
                    read = {"status": "available", "fields": fields}
                except Exception as exc:
                    read = {"status": "unavailable", **failure_details(exc)}
                if not row.get("currency"):
                    try:
                        read["currency"] = await asyncio.wait_for(cabinet_currency(scope, transport), timeout=20)
                    except Exception as exc:
                        read["currency_failure"] = failure_details(exc)
                report["direct"].append(read)
            if not report["metrika"]:
                for route in metrika_route_specs(row):
                    metrika = registry.scopes[route["scope"]]
                    if not metrika.entry_pages or not metrika.valid_from <= period.start <= period.end <= metrika.valid_to:
                        continue
                    narrowed = replace(metrika, entry_urls=(), entry_pages=metrika.entry_pages[:1])
                    try:
                        values = await asyncio.wait_for(landing_metrics(narrowed, next(iter(narrowed.counters.values())),
                                                                        [int(row["campaign_id"])], period, None, transport),
                                                        timeout=25)
                        report["metrika"].append({"status": "available", "fields": sorted(key for key, value
                                                                                in values.items() if value is not None)})
                    except Exception as exc:
                        report["metrika"].append({"status": "unavailable", **failure_details(exc)})
                    break
        if not report["metrika"]:
            report["metrika"].append({"status": "unavailable", "reason": "no_verified_route"})
        if not report["direct"]:
            report["direct"].append({"status": "unavailable", "reason": "no_delivered_campaign"})
        roistat = await _roistat_visits(settings, project, period.start, period.end, zone, transport)
        report["roistat"] = {"status": roistat["status"], "primary_join": "not_tested_by_aggregate"}
        results[project] = report
    return results
