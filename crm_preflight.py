"""Local read-only commissioning checks for the CRM MCP."""

import argparse
import asyncio
import json
import logging
import os
import re
import ssl
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import certifi
import httpx

from crm_ad_sources import _scope_campaigns
from crm_leads import CRMError, LEADS, _day, parse_manifest, parsed_leads
from crm_sheets import Settings, _access_token, _read_table, _roistat_visits
from phase1_readonly import _direct_headers, _metrika_report, _require_direct_cabinet
from phase1_reports import MAX_RETRY_SECONDS, report_arguments
from phase1_routing import Registry


async def check_direct(registry, expected, *, transport=None):
    accounts = {}
    for scope in registry.scopes.values():
        accounts.setdefault(scope.client_id, scope)
    verified = 0
    for scope in accounts.values():
        try:
            await asyncio.wait_for(_require_direct_cabinet(
                scope, _direct_headers(scope), transport, max_wait=MAX_RETRY_SECONDS,
            ), timeout=20)
        except Exception:
            continue
        verified += 1
    return {"expected": expected, "configured": len(accounts), "verified": verified,
            "passed": verified == len(accounts) == expected}


async def check_sheets(settings, args, *, transport=None):
    row_manifest = [
        ["snapshot_id", args.snapshot_id], ["schema_version", "1"], ["state", "published"],
        ["exported_at", args.exported_at], ["timezone", args.timezone],
        ["date_from", args.date_from], ["date_to", args.date_to],
        ["dictionary_version", settings.config["dictionary_version"]], ["lead_rows", str(args.rows)],
    ]
    _, period, zone, _, count = parse_manifest(row_manifest, settings.config["dictionary_version"])
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=certifi.where())
    async with httpx.AsyncClient(
        transport=transport, timeout=15, trust_env=False, follow_redirects=False,
        verify=tls, headers={"Accept-Encoding": "identity"},
    ) as client:
        token = await _access_token(client, settings)
        headers = {"Authorization": f"Bearer {token}"}
        rows = await _read_table(client, settings.config["spreadsheet_id"], headers, "leads", LEADS, count)
    groups = parsed_leads(settings.config, rows, zone, period)
    diagnostic = Counter()
    projects, stages, sources = Counter(), Counter(), Counter()
    for key, variants in groups.items():
        diagnostic["invalid_lead_id_rows"] += key.startswith("\x00")
        diagnostic["conflicting_leads"] += len(variants) > 1
        for project, _, channel, row in variants:
            diagnostic["invalid_client_id_variants"] += row[7] is None
            diagnostic["unmapped_project_variants"] += project is None
            diagnostic["no_project_variants"] += project == ""
            diagnostic["unmapped_stage_variants"] += row[3] not in settings.config["stages"] and row[3] not in settings.config["archived_stages"]
            diagnostic["unknown_source_variants"] += channel == "unknown"
            diagnostic["partial_core_utm_variants"] += any(row[8:]) and not all(row[8:11])
            if project is None:
                projects[row[2]] += 1
            if row[3] not in settings.config["stages"] and row[3] not in settings.config["archived_stages"]:
                stages[row[3]] += 1
            if channel == "unknown":
                sources[row[4], row[5]] += 1
    diagnostic["exact_duplicate_rows"] = len(rows) - sum(map(len, groups.values()))
    review_file = getattr(args, "review_file", None)
    if review_file:
        if not review_file.is_absolute():
            raise CRMError("Укажите абсолютный путь к локальному файлу сверки.")
        data = {
            "projects": [{"value": value, "variants": count} for value, count in projects.most_common()],
            "stages": [{"value": value, "variants": count} for value, count in stages.most_common()],
            "sources": [{"source": pair[0], "detail": pair[1], "variants": count}
                        for pair, count in sources.most_common()],
        }
        with os.fdopen(os.open(review_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                       "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
    return {"rows": len(rows), "diagnostic": dict(diagnostic), "manifest": row_manifest}


def source_review(leads, test_stages):
    sources, details, diagnostics = Counter(), Counter(), Counter()
    for lead_id, variants in leads.items():
        if lead_id.startswith("\x00"):
            diagnostics["invalid_id_rows"] += 1
            continue
        is_test = {row[3] in test_stages for _, _, _, row in variants}
        if is_test == {True}:
            diagnostics["test_leads"] += 1
            continue
        attribution = {(row[4], row[5]) for _, _, _, row in variants}
        names = {source for source, _ in attribution}
        if len(is_test) != 1 or len(names) != 1:
            diagnostics["leads_with_conflicting_source_or_test_stage"] += 1
            continue
        sources[next(iter(names))] += 1
        if len(attribution) == 1:
            details[next(iter(attribution))] += 1
        else:
            diagnostics["leads_with_conflicting_source_detail"] += 1

    def proposed(value):
        source = value.casefold()
        if re.match(r"^direct[0-9]+_(?:context|search|rs)", source) or re.match(r"^:utm:[^_ ]+_cpc(?:_|$)", source):
            return "advertising"
        if source == "organic" or source.startswith("seo_"):
            return "non_advertising"
        return "unknown"

    return {
        "sources": [{"source": name, "leads": count, "proposed_channel": proposed(name)}
                    for name, count in sources.most_common()],
        "source_details": [{"source": pair[0], "detail": pair[1], "leads": count}
                           for pair, count in details.most_common()],
        "diagnostic": dict(diagnostics),
    }


async def review_sources(args, env, *, transport=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.sheet_id) or not args.output.is_absolute():
        raise CRMError("Проверьте ID таблицы и абсолютный путь к локальному отчёту.")
    if not 1 <= args.rows <= 50_000 or args.date_from > args.date_to:
        raise CRMError("Проверьте число строк и даты CRM-среза.")
    config = {"spreadsheet_id": args.sheet_id, "projects": {}, "source_rules": []}
    credentials = [env[f"YD_CRM_GOOGLE_{field}"] for field in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")]
    settings = Settings(config, *credentials, "")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=certifi.where())
    async with httpx.AsyncClient(
        transport=transport, timeout=15, trust_env=False, follow_redirects=False,
        verify=tls, headers={"Accept-Encoding": "identity"},
    ) as client:
        token = await _access_token(client, settings)
        rows = await _read_table(client, args.sheet_id, {"Authorization": f"Bearer {token}"},
                                 "leads", LEADS, args.rows)
    groups = parsed_leads(config, rows, ZoneInfo(args.timezone), (args.date_from, args.date_to))
    data = source_review(groups, set(args.test_stage))
    with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                   "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.write("\n")
    return {"rows": len(rows), "sources": len(data["sources"]), "diagnostic": data["diagnostic"]}


async def check_services(settings, projects, day, *, transport=None):
    results = {}
    configured_projects = set(settings.config["projects"].values())
    for project in projects:
        if project not in configured_projects:
            results[project] = {"crm": "not_configured"}
            continue
        routes, expected = {}, 0
        if settings.registry is not None:
            try:
                groups = _scope_campaigns(settings.config, settings.registry, project, day, day)
            except ValueError:
                results[project] = {"crm": "scope_unavailable"}
                continue
            for items in groups.values():
                for item in items:
                    expected += 1
                    if "metrika_scope" in item:
                        routes.setdefault(item["metrika_scope"], set()).add(int(item["campaign_id"]))
        verified = 0
        for name, ids in routes.items():
            scope = settings.registry.scopes[name]
            args = report_arguments({
                "date1": day.isoformat(), "date2": day.isoformat(), "metrics": ["ym:s:visits"],
                "limit": 1, "campaign_ids": sorted(ids),
            }, direct=False)
            try:
                for counter_id, counter in scope.counters.items():
                    await asyncio.wait_for(_metrika_report(
                        counter_id, {"Authorization": f"OAuth {counter.token}"}, transport,
                        scope.scope_metrika({**args, "counter_id": counter_id}, counter),
                    ), timeout=20)
            except Exception:
                continue
            verified += 1
        roistat = await _roistat_visits(settings, project, day, day, ZoneInfo("Europe/Moscow"), transport)
        results[project] = {
            "crm": "configured", "direct_campaigns": expected,
            "metrika_campaigns": sum(map(len, routes.values())),
            "metrika_scopes": len(routes), "metrika_verified": verified, "roistat": roistat["status"],
        }
    return results


def main():
    parser = argparse.ArgumentParser(description="Проверки источников CRM только на чтение.")
    commands = parser.add_subparsers(dest="command", required=True)
    direct = commands.add_parser("direct")
    direct.add_argument("--expected", type=int, default=7)
    sheets = commands.add_parser("sheets")
    sheets.add_argument("--rows", type=int, required=True)
    sheets.add_argument("--review-file", type=Path)
    for name in ("snapshot-id", "exported-at", "timezone", "date-from", "date-to"):
        sheets.add_argument("--" + name, required=True)
    services = commands.add_parser("services")
    services.add_argument("--project", action="append", required=True)
    services.add_argument("--day", type=_day, default=date.today())
    review = commands.add_parser("review-sources")
    review.add_argument("--sheet-id", required=True)
    review.add_argument("--rows", type=int, required=True)
    review.add_argument("--date-from", type=_day, required=True)
    review.add_argument("--date-to", type=_day, required=True)
    review.add_argument("--timezone", default="Europe/Moscow")
    review.add_argument("--test-stage", action="append", required=True)
    review.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        if args.command == "direct":
            result = asyncio.run(check_direct(Registry.from_env(os.environ), args.expected))
        elif args.command == "sheets":
            result = asyncio.run(check_sheets(Settings.from_env(os.environ), args))
        elif args.command == "services":
            result = asyncio.run(check_services(Settings.from_env(os.environ), args.project, args.day))
        else:
            result = asyncio.run(review_sources(args, os.environ))
    except CRMError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception:
        print("Проверка источника CRM не завершена. Проверьте конфигурацию и доступ.", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("passed") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
