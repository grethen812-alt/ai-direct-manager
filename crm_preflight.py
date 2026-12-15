"""Local read-only commissioning checks for the CRM MCP."""

import argparse
import asyncio
import json
import logging
import os
import re
import ssl
import stat
import sys
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import certifi
import httpx

from crm_ad_sources import metrika_route_specs, _scope_campaigns
from crm_leads import (
    CRMError, DECIMAL, LEADS, MANIFEST, _day, automatic_source_channel, evidence_only_source,
    parse_manifest, parsed_leads, review_ref, rule_for_source, source_marker_channel, source_rule_index,
    validate_source_dictionary,
)
from crm_sheets import (
    Settings, _access_token, _read_private_config, _read_table, _roistat_visits, _unique_pairs, _values,
)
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


def install_dictionary(source, directory):
    if not directory.is_absolute():
        raise CRMError("Укажите абсолютный путь к закрытому каталогу справочника.")
    raw = _read_private_config(source, 2 * 1024 * 1024)
    data = validate_source_dictionary(json.loads(raw, object_pairs_hook=_unique_pairs))
    version = data["version"]
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise CRMError("Каталог справочника должен принадлежать владельцу и иметь права 0700.")
    destination = directory / (version + ".json")
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=directory) as folder:
        staged = Path(folder) / "dictionary.json"
        with os.fdopen(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
            file.write(raw)
        try:
            os.link(staged, destination)
        except FileExistsError:
            if _read_private_config(destination, 2 * 1024 * 1024) != raw:
                raise CRMError("Эта версия уже существует. Укажите новый номер версии.")
        active = Path(folder) / "active"
        with os.fdopen(os.open(active, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="ascii") as file:
            file.write(version + "\n")
        active.replace(directory / "active")
    return {"source_dictionary_version": version}


async def check_sheets(settings, args, *, transport=None, rows=None):
    config, source_dictionary, known_sources = settings.source_configuration(
        getattr(args, "source_dictionary_version", None)
    )
    row_manifest = [
        ["snapshot_id", args.snapshot_id], ["schema_version", "1"], ["state", "preparing"],
        ["exported_at", args.exported_at], ["timezone", args.timezone],
        ["date_from", args.date_from], ["date_to", args.date_to],
        ["dictionary_version", config["dictionary_version"]], ["lead_rows", str(args.rows)],
    ]
    # Validate the values as the reader will see them when the owner publishes the snapshot.
    reader_manifest = [[key, "published" if key == "state" else value] for key, value in row_manifest]
    _, period, zone, _, count = parse_manifest(reader_manifest, config["dictionary_version"])
    if rows is None:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(cafile=certifi.where())
        async with httpx.AsyncClient(
            transport=transport, timeout=15, trust_env=False, follow_redirects=False,
            verify=tls, headers={"Accept-Encoding": "identity"},
        ) as client:
            token = await _access_token(client, settings)
            headers = {"Authorization": f"Bearer {token}"}
            rows = await _read_table(client, config["spreadsheet_id"], headers, "leads", LEADS, count)
    elif len(rows) != count:
        raise CRMError("Число прочитанных строк не совпало с размером среза.")
    groups = parsed_leads(config, rows, zone, period)
    diagnostic = Counter()
    projects, stages, sources = Counter(), Counter(), Counter()
    source_kinds = Counter()
    rules = source_rule_index(config)
    observed_sources = Counter()
    for key, variants in groups.items():
        diagnostic["invalid_lead_id_rows"] += key.startswith("\x00")
        diagnostic["conflicting_leads"] += len(variants) > 1
        if not key.startswith("\x00"):
            tests = {config["stages"].get(row[3]) == config["test_category"]
                     for _, _, _, row in variants}
            diagnostic["unique_test_leads"] += tests == {True}
            diagnostic["unique_nontest_leads"] += tests == {False}
            diagnostic["conflicting_test_stage_leads"] += len(tests) > 1
            if tests == {False}:
                kinds = {rule_for_source(rules, row[4], row[5]).get("source_kind") for _, _, _, row in variants}
                if len(kinds) == 1 and None not in kinds:
                    source_kinds[next(iter(kinds))] += 1
                observed_sources.update({row[4] for _, _, _, row in variants if row[4]})
        for project, _, channel, row in variants:
            diagnostic["invalid_client_id_variants"] += row[7] is None
            diagnostic["unmapped_project_variants"] += project is None
            diagnostic["no_project_variants"] += project == ""
            diagnostic["unmapped_stage_variants"] += row[3] not in config["stages"] and row[3] not in config["archived_stages"]
            diagnostic["unknown_source_variants"] += channel == "unknown"
            diagnostic["partial_core_utm_variants"] += any(row[8:]) and not all(row[8:11])
            if project is None:
                projects[row[2]] += 1
            if row[3] not in config["stages"] and row[3] not in config["archived_stages"]:
                stages[row[3]] += 1
            if channel == "unknown":
                sources[row[4], row[5]] += 1
    diagnostic["exact_duplicate_rows"] = len(rows) - sum(map(len, groups.values()))
    new_sources = Counter({value: count for value, count in observed_sources.items() if value not in known_sources})
    if source_dictionary is not None:
        diagnostic["new_sources"] = len(new_sources)
    review_file = getattr(args, "review_file", None)
    if review_file:
        if not review_file.is_absolute():
            raise CRMError("Укажите абсолютный путь к локальному файлу сверки.")
        data = {
            "projects": [{"value": value, "variants": count} for value, count in projects.most_common()],
            "stages": [{"value": value, "variants": count} for value, count in stages.most_common()],
            "sources": [{"source": pair[0], "detail": pair[1], "variants": count}
                        for pair, count in sources.most_common()],
            "observed_sources": [{"value": value, "leads": count} for value, count in observed_sources.most_common()],
        }
        if source_dictionary is not None:
            data["new_sources"] = [{"value": value, "leads": count} for value, count in new_sources.most_common()]
        with os.fdopen(os.open(review_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                       "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
    manifest_file = getattr(args, "manifest_file", None)
    if manifest_file:
        if not manifest_file.is_absolute():
            raise CRMError("Укажите абсолютный путь к локальному manifest.")
        with os.fdopen(os.open(manifest_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                       "w", encoding="utf-8") as file:
            for key, value in row_manifest:
                file.write(f"{key}\t{value}\n")
    return {"rows": len(rows), "diagnostic": dict(diagnostic),
            "crm_source_kinds": dict(source_kinds), "manifest": row_manifest,
            "source_dictionary": source_dictionary}


async def check_published(settings, *, transport=None, roistat_review=None, progress=None):
    config = settings.config
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=certifi.where())
    sheet = config["spreadsheet_id"]
    a1 = f"manifest!A1:B{len(MANIFEST) + 1}"
    last_label, attempt = "", 0

    async def report_request(request):
        nonlocal last_label, attempt
        ranges = request.url.params.get_list("ranges")
        if request.url.host == "oauth2.googleapis.com":
            label = "Доступ по сохранённому Google OAuth"
        elif a1 in ranges:
            label = "Чтение manifest"
        else:
            spans = [f"{match[1]}–{match[2]}" for name in ranges
                     if (match := re.fullmatch(r"leads!A(\d+):M(\d+)", name))]
            label = "Чтение leads " + ", ".join(spans)
        attempt = attempt + 1 if label == last_label else 1
        last_label = label
        progress(f"[CRM] {label}: попытка {attempt}")

    async with httpx.AsyncClient(
        transport=transport, timeout=15, trust_env=False, follow_redirects=False,
        verify=tls, headers={"Accept-Encoding": "identity"},
        event_hooks={"request": [report_request]} if progress is not None else None,
    ) as client:
        token = await _access_token(client, settings)
        headers = {"Authorization": f"Bearer {token}"}
        [before] = await _values(client, sheet, headers, a1)
        data, period, zone, _, count = parse_manifest(before, config["dictionary_version"])
        rows = await _read_table(client, sheet, headers, "leads", LEADS, count)
        [after] = await _values(client, sheet, headers, a1)
        if before != after:
            raise CRMError("Опубликованный срез изменился во время проверки.")
    args = SimpleNamespace(rows=count, **{key: data[key] for key in
                           ("snapshot_id", "exported_at", "timezone", "date_from", "date_to")})
    result = await check_sheets(settings, args, rows=rows)
    output = {"state": data["state"], "rows": count, "diagnostic": result["diagnostic"],
              "source_dictionary": result["source_dictionary"]}
    if roistat_review is not None:
        if not roistat_review.is_absolute():
            raise CRMError("Укажите абсолютный путь к закрытому файлу проб Roistat.")
        cases = {}
        leads = parsed_leads(config, rows, zone, period)
        for lead_id, variants in leads.items():
            if lead_id.startswith("\x00") or len(variants) != 1:
                continue
            project, day, _, row = next(iter(variants))
            if (not project or config["stages"].get(row[3]) == config["test_category"]
                    or not DECIMAL.fullmatch(row[6]) or not 0 < int(row[6]) < 2**63):
                continue
            case = {"visit_candidate": row[6], "created_day": day.isoformat(),
                    "lead_ref": review_ref(settings.review_key, lead_id), "has_core_utm": all(row[8:11])}
            candidates = cases.setdefault(project, {})
            previous = candidates.get(row[6])
            if previous is None or (case["has_core_utm"], case["created_day"]) > (
                previous["has_core_utm"], previous["created_day"],
            ):
                candidates[row[6]] = case
        samples = {
            key: sorted(items.values(), key=lambda case: (case["has_core_utm"], case["created_day"]),
                        reverse=True)[:3] for key, items in cases.items()
        }
        with os.fdopen(os.open(roistat_review, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                       "w", encoding="utf-8") as file:
            json.dump(samples, file, ensure_ascii=False, indent=2)
            file.write("\n")
        output["roistat_candidates"] = {key: len(rows) for key, rows in samples.items()}
    return output


def source_review(leads, test_stages):
    sources, details, diagnostics = Counter(), Counter(), Counter()
    confirmation, pending = Counter(), Counter()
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
        name = next(iter(names))
        sources[name] += 1
        if len(attribution) == 1:
            details[next(iter(attribution))] += 1
        else:
            diagnostics["leads_with_conflicting_source_detail"] += 1

        rows = [row for _, _, _, row in variants]
        decisions = {automatic_source_channel(row) for row in rows}
        conflict = len(decisions) != 1 or any(hard_conflict for _, hard_conflict in decisions)
        if conflict or (decisions == {("unknown", False)} and not evidence_only_source(name)):
            if any(DECIMAL.fullmatch(row[6]) or (row[7] and row[6]) or all(row[8:11]) for row in rows):
                pending[name] += 1
            else:
                confirmation[name] += 1

    return {
        "sources": [{"source": name, "leads": count, "proposed_channel": source_marker_channel(name)}
                    for name, count in sources.most_common()],
        "source_details": [{"source": pair[0], "detail": pair[1], "leads": count}
                           for pair, count in details.most_common()],
        "needs_confirmation": [{"source": name, "leads": count} for name, count in confirmation.most_common()],
        "pending_evidence": [{"source": name, "leads": count} for name, count in pending.most_common()],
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
    return {"rows": len(rows), "sources": len(data["sources"]),
            "sources_needing_confirmation": len(data["needs_confirmation"]),
            "diagnostic": data["diagnostic"]}


async def check_services(settings, projects, day, *, transport=None, include_roistat=True):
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
                    for route in metrika_route_specs(item):
                        scope = settings.registry.scopes[route["scope"]]
                        if scope.valid_from <= day <= scope.valid_to:
                            routes.setdefault(route["scope"], set()).add(int(item["campaign_id"]))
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
        roistat = (await _roistat_visits(settings, project, day, day, ZoneInfo("Europe/Moscow"), transport)
                   if include_roistat else {"status": "deferred"})
        results[project] = {
            "crm": "configured", "direct_campaigns": expected,
            "metrika_campaigns": len(set().union(*routes.values())),
            "metrika_scopes": len(routes), "metrika_verified": verified, "roistat": roistat["status"],
        }
    return results


def main():
    parser = argparse.ArgumentParser(description="Проверки источников CRM только на чтение.")
    commands = parser.add_subparsers(dest="command", required=True)
    direct = commands.add_parser("direct")
    direct.add_argument("--expected", type=int, default=7)
    published = commands.add_parser("published")
    published.add_argument("--roistat-review", type=Path)
    published.add_argument("--progress", action="store_true")
    published.add_argument("--deadline", type=int, default=180)
    sheets = commands.add_parser("sheets")
    sheets.add_argument("--rows", type=int, required=True)
    sheets.add_argument("--review-file", type=Path)
    sheets.add_argument("--manifest-file", type=Path)
    sheets.add_argument("--source-dictionary-version")
    for name in ("snapshot-id", "exported-at", "timezone", "date-from", "date-to"):
        sheets.add_argument("--" + name, required=True)
    services = commands.add_parser("services")
    services.add_argument("--project", action="append", required=True)
    services.add_argument("--day", type=_day, default=date.today())
    services.add_argument("--without-roistat", action="store_true")
    review = commands.add_parser("review-sources")
    review.add_argument("--sheet-id", required=True)
    review.add_argument("--rows", type=int, required=True)
    review.add_argument("--date-from", type=_day, required=True)
    review.add_argument("--date-to", type=_day, required=True)
    review.add_argument("--timezone", default="Europe/Moscow")
    review.add_argument("--test-stage", action="append", required=True)
    review.add_argument("--output", type=Path, required=True)
    dictionary = commands.add_parser("activate-source-dictionary")
    dictionary.add_argument("--file", type=Path, required=True)
    dictionary.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        if args.command == "direct":
            result = asyncio.run(check_direct(Registry.from_env(os.environ), args.expected))
        elif args.command == "sheets":
            result = asyncio.run(check_sheets(Settings.from_env(os.environ), args))
        elif args.command == "published":
            if not 1 <= args.deadline <= 600:
                raise CRMError("Укажите общий лимит проверки от 1 до 600 секунд.")
            if args.progress:
                print("[CRM] Начало проверки опубликованного среза.", flush=True)
            progress = (lambda message: print(message, flush=True)) if args.progress else None
            result = asyncio.run(asyncio.wait_for(
                check_published(Settings.from_env(os.environ), roistat_review=args.roistat_review, progress=progress),
                timeout=args.deadline,
            ))
            if args.progress:
                print("[CRM] Проверка завершена.", flush=True)
        elif args.command == "services":
            result = asyncio.run(check_services(Settings.from_env(os.environ), args.project, args.day,
                                                include_roistat=not args.without_roistat))
        elif args.command == "review-sources":
            result = asyncio.run(review_sources(args, os.environ))
        else:
            result = install_dictionary(args.file, args.directory)
    except CRMError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except asyncio.TimeoutError:
        print("Превышен общий лимит проверки. Последний запрос указан в прогрессе.", file=sys.stderr)
        raise SystemExit(1) from None
    except Exception:
        print("Проверка источника CRM не завершена. Проверьте конфигурацию и доступ.", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("passed") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
