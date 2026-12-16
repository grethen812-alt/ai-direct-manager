"""Private monthly control keyed by actual Direct impressions in the period."""

import argparse
import asyncio
import csv
import fcntl
import io
import json
import logging
import os
import re
import stat
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from crm_ad_sources import _scope_campaigns
from crm_audit_periods import month_period
from crm_auditor_routes import _PROFILE, _TOKEN_REF, compile_routes
from crm_auditor_stage import candidate_plan, counter_policy
from crm_control_resume import Checkpoint, ReportCheckpoint, _digest, error_types, private_dir, progress
from crm_leads import CRMError
from crm_metrika_discover import _save_json, _state_json, discovery_for_scope, landing_page
from crm_metrika_goals import DEFAULT_FILE, stage_approvals
from crm_network import retry_read
from crm_sheets import Settings, _report, read_crm_snapshot
from phase1_readonly import _direct_headers, _direct_report, _metrika_report
from phase1_reports import report_arguments
from phase1_routing import PROFILE_ENV, REGISTRY_ENV, Counter as MetrikaCounter, Registry


def batches(values, size):
    return [values[index:index + size] for index in range(0, len(values), size)]


async def run_jobs(label, jobs, cache, *, deadline=360, request_limit=95):
    result, errors = {}, {}
    pool = asyncio.Semaphore(3)

    async def consume(key, fn):
        try:
            cache_key = ("job", label, key)
            value = cache.read(cache_key)
            if value is None:
                async with pool:
                    progress(label, str(key[0]), "start")
                    value = await asyncio.wait_for(fn(), timeout=request_limit)
                    cache.write(cache_key, value)
            else:
                progress(label, str(key[0]), "reused")
            result[key] = value
        except Exception as exc:
            errors[key] = error_types(exc)
            progress(label, str(key[0]), "+".join(errors[key]))

    tasks = [asyncio.create_task(consume(key, fn)) for key, fn in jobs.items()]
    if tasks:
        try:
            await asyncio.wait(tasks, timeout=deadline)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    for key in jobs.keys() - result.keys() - errors.keys():
        errors[key] = ["TimeoutError"]
    return result, errors


async def delivery_rows(scope, ids, period, transport):
    args = {**period.as_dict(), "campaign_ids": ids, "report_type": "CAMPAIGN_PERFORMANCE_REPORT",
            "field_names": ["CampaignId", "Impressions", "Clicks", "Cost"]}
    report = await retry_read(_direct_report, scope, _direct_headers(scope), transport, args, ids)
    result = {}
    seen = set()
    for row in csv.DictReader(io.StringIO(report), delimiter="\t"):
        campaign = int(row["CampaignId"])
        impressions, clicks = int(row["Impressions"]), int(row["Clicks"])
        cost = Decimal(row["Cost"])
        if (campaign not in ids or campaign in seen or min(impressions, clicks) < 0
                or not cost.is_finite() or cost < 0):
            raise CRMError("Некорректная строка отчёта Директа.")
        seen.add(campaign)
        if impressions > 0:
            result[str(campaign)] = {"impressions": impressions, "clicks": clicks, "cost": str(cost)}
    return result


async def historical_visits(scope, campaign, counter_id, token, page, period, transport):
    counter = MetrikaCounter(counter_id, token, frozenset())
    scope = replace(scope, campaign_ids=(campaign,), entry_urls=(), entry_pages=(page,))
    args = report_arguments({
        "date1": period.start.isoformat(), "date2": period.end.isoformat(),
        "metrics": ["ym:s:visits"], "campaign_ids": [campaign], "counter_id": counter_id,
        "accuracy": "full", "limit": 1,
    }, direct=False)
    raw = await retry_read(_metrika_report, counter_id, {"Authorization": f"OAuth {token}"}, transport,
                           scope.scope_metrika(args, counter), attempt_timeout=12)
    report = json.loads(raw)
    if (report["sampled"] or report.get("total_rows_rounded")
            or report["pagination"]["next_offset"] is not None):
        return {"visits": None, "status": "incomplete_response"}
    if not report["data"]:
        return {"visits": None, "status": "no_rows"}
    if len(report["data"]) != 1:
        raise CRMError("Нет полного исторического отчёта о визитах по паре.")
    total = report["data"][0]["metrics"][0]
    if type(total) not in (int, float) or total < 0 or int(total) != total:
        raise CRMError("Некорректный счётчик визитов.")
    return {"visits": int(total), "status": "available"}


def historical_candidates(delivered, discovered, allowed, policy, zone, prior_access):
    # Campaign settings may have changed: keep only policy-authorized candidates
    # and require period-specific visit evidence; current tag presence is irrelevant.
    projects = sorted({key[0] for key in allowed})
    proposals = {project: [] for project in projects}
    for (project, _name, _), entries in discovered.items():
        # Current bid strategy is not evidence of the strategy used that month.
        proposals[project].extend({key: value for key, value in row.items()
                                   if key not in {"optimization_goal_ids", "priority_goal_ids"}}
                                  for row in entries)
    snapshot = {"candidates": proposals}
    rows = {}
    for value in candidate_plan(policy, snapshot):
        key = value["product"], value["account"], value["campaign_id"]
        pages = sorted({(page["domain"], page["path"]) for page in value["entry_pages"]})
        if key not in allowed or key not in delivered or key in rows or any(
            landing_page(f"https://{domain}{path}") != (domain, path) for domain, path in pages
        ):
            raise CRMError("Кандидат Метрики выходит за пределы выбранного периода или списка кампаний.")
        rows[key] = value["counter_ids"], pages, value["unresolved_destinations"]
    access = {key: {field: value for field, value in info.items() if field not in {"site", "site2", "mirrors2"}}
              for key, info in prior_access.items() if info.get("time_zone_name") == zone}
    planned = []
    for key in sorted(delivered):
        ids, pages, unresolved = rows.get(key, ([], [], 0))
        permitted = [counter for counter in ids if str(counter) in access]
        planned.append((key, permitted, pages, unresolved + (len(ids) - len(permitted))))
    return planned, access, snapshot


async def run_month(settings, raw, direct_profile, period, root, directory, environment, *, transport=None,
                    prepare_only=False, recent=None, source_version=None, report_zone="Europe/Moscow"):
    cfg, revision, _ = settings.source_configuration(source_version)
    policy = _state_json(root / "auditor-next/metrika-policy.json")
    counter_policy(policy)
    prior_access = _state_json(root / "auditor-next/routes-evidence.json")["access"]
    source_path = settings.metrika_goal_dictionary
    previous_goals = _state_json(source_path) if source_path and source_path.exists() else {}
    snapshot_cache = Checkpoint(directory, ["crm", cfg, revision])
    namespace = _digest([2, raw, direct_profile, period.as_dict(), cfg, revision, policy, prior_access, previous_goals])
    cache = (Checkpoint(directory, [namespace, "month"]) if recent is None else
             ReportCheckpoint(directory, [namespace, "month"], recent=recent))
    print(f"[Контроль] {period.start.isoformat()} — {period.end.isoformat()}", flush=True)

    unavailable_scopes = set()
    scoped_config = cfg
    if prepare_only:
        eligible = []
        for campaign in cfg["campaigns"]:
            name = campaign.get("direct_scope", campaign["account"])
            scope = settings.registry.scopes.get(name)
            if scope is None or not scope.valid_from <= period.start <= period.end <= scope.valid_to:
                unavailable_scopes.add(name)
            else:
                eligible.append(campaign)
        if not eligible:
            raise CRMError("В профиле нет кабинетов с разрешённым доступом за этот интервал.")
        scoped_config = {**cfg, "campaigns": eligible}
    groups = {project: _scope_campaigns(scoped_config, settings.registry, project, period.start, period.end)
              for project in sorted(set(cfg["projects"].values()))}
    allowed, jobs = {}, {}
    for project, scopes in groups.items():
        for name, items in scopes.items():
            scope = settings.registry.scopes[name]
            allowed.update({(project, item["account"], int(item["campaign_id"])): scope for item in items})
            for batch in batches(items, 100):
                ids = sorted(int(item["campaign_id"]) for item in batch)
                key = (project, name, tuple(ids))
                jobs[key] = lambda scope=scope, ids=ids: delivery_rows(scope, ids, period, transport)
    direct_data, direct_errors = await run_jobs("Директ: показы", jobs, cache)
    delivered = {}
    for (project, name, _), records in sorted(direct_data.items()):
        account = raw["scopes"][name]["account"]
        for campaign, metrics in records.items():
            delivered[project, account, int(campaign)] = metrics
    _save_json(directory / "delivery.json", {"period": period.as_dict(),
               "campaigns": [{"product": p, "account": a, "campaign_id": c, **metrics}
                             for (p, a, c), metrics in sorted(delivered.items())],
               "failed_batches": len(direct_errors)})

    if prepare_only:
        zone = report_zone
    else:
        manifest, leads = await asyncio.wait_for(read_crm_snapshot(
            settings, cfg, period.start, period.end, transport, checkpoint=snapshot_cache, progress=progress,
        ), timeout=240)
        zone = manifest[2].key
        snapshot = manifest, {lead: variants for lead, variants in leads.items()
                              if any(period.start <= row[1] <= period.end for row in variants)}

    jobs = {}
    for project, scopes in groups.items():
        for name, items in scopes.items():
            scope = settings.registry.scopes[name]
            selected = [item for item in items if (project, item["account"], int(item["campaign_id"])) in delivered]
            for batch in batches(selected, 10):
                key = (project, name, tuple(int(item["campaign_id"]) for item in batch))
                jobs[key] = lambda scope=scope, batch=batch: discovery_for_scope(scope, batch, transport)
    discovered, discovery_errors = await run_jobs("Связки: кандидаты", jobs, cache)
    rows, access, goal_snapshot = historical_candidates(delivered, discovered, allowed, policy, zone, prior_access)

    token = environment[_TOKEN_REF]
    jobs = {}
    for key, counters, pages, _ in rows:
        for counter in counters:
            for page in pages:
                jobs[key, counter, page] = lambda key=key, counter=counter, page=page: historical_visits(
                    allowed[key], key[2], counter, token, page, period, transport,
                )
    visits, visit_errors = await run_jobs("Метрика: визиты", jobs, cache, request_limit=45)
    findings = []
    for key, ids, pages, _ in rows:
        for page in pages:
            checks = []
            for counter in ids:
                item = visits.get((key, counter, page), {"visits": None, "status": "request_unavailable"})
                count = item["visits"]
                checks.append({"counter_id": counter, "visits": None if count is None else count > 0,
                               "visit_count": count, "visit_reason": item["status"]})
            findings.append({"product": key[0], "account": key[1], "campaign_id": key[2],
                             "domain": page[0], "path": page[1], "evidence": checks})
    evidence = {"access": access, "findings": findings}
    _save_json(directory / "metrika-visits.json", {**period.as_dict(), "findings": findings})
    approvals, goals = stage_approvals(previous_goals, evidence, counter_policy(policy), goal_snapshot)
    direct_scopes = sorted({name for scopes in groups.values() for name in scopes})
    base = {**raw, "profiles": {"auditor-direct-next": direct_scopes}}
    registry_data, config, outcomes = compile_routes(
        base, {**settings.config, "campaigns": scoped_config["campaigns"]} if prepare_only else settings.config,
        rows, evidence, period.start, period.end, approvals,
    )
    registry_path, goals_path = directory / "registry.json", directory / "metrika-goal-dictionary.json"
    _save_json(registry_path, registry_data)
    _save_json(goals_path, goals)
    _save_json(directory / "crm-config.json", config)
    summary = {"period": period.as_dict(), "timezone": zone, "delivered_campaigns": len(delivered),
               "failed_batches": {"direct": len(direct_errors), "discovery": len(discovery_errors),
                                  "metrika_visits": len(visit_errors)},
               "metrika_coverage": dict(Counter(item["status"] for item in outcomes.values())), "cases": {}}
    _save_json(directory / "summary.json", summary)
    if prepare_only:
        summary["unavailable_scopes"] = sorted(unavailable_scopes)
        summary["preparation_failures"] = [
            {"source": source, "scope": key, "errors": errors}
            for source, failures in (("direct", direct_errors), ("discovery", discovery_errors), ("metrika_visits", visit_errors))
            for key, errors in failures.items()
        ]
        _save_json(directory / "summary.json", summary)
        return summary
    registry = Registry.from_env({**environment, REGISTRY_ENV: str(registry_path), PROFILE_ENV: _PROFILE})
    configured = replace(settings, registry=registry, config=config, metrika_goal_dictionary=goals_path)
    _, stage_revision = configured.stage_configuration(config)
    for project in groups:
        data = {(a, str(c)): metrics for (p, a, c), metrics in delivered.items() if p == project}
        partial = any(key[0] == project for key in direct_errors)
        if not data:
            summary["cases"][project] = {"status": "delivery_unavailable" if partial else "no_confirmed_impressions"}
            continue
        report_inputs = [registry_data, goals, sorted(data.items()), partial]
        if stage_revision is not None:
            report_inputs.append(stage_revision)
        key = ("finished-report", project, _digest(report_inputs))
        report = cache.read(key)
        if report is None:
            try:
                result = await asyncio.wait_for(_report(
                    configured, {"project": project, **period.as_dict(), "campaign_ids": sorted(int(c) for _, c in data),
                                 **({"stage_dictionary_version": stage_revision["version"]} if stage_revision else {})},
                    transport, snapshot=snapshot, checkpoint=cache, progress=progress, budget=210,
                    include_roistat=False, delivery=data, delivery_partial=partial,
                ), timeout=225)
                report = json.loads(result)
            except Exception as exc:
                summary["cases"][project] = {"status": "unavailable", "errors": error_types(exc)}
                _save_json(directory / "summary.json", summary)
                continue
            goal_report = report.get("metrika_goals", {})
            if (not report["coverage"].get("source_failures") and goal_report.get("status") != "timeout"
                    and not any(g["status"] == "pending" for g in goal_report.get("goals", ()))):
                cache.write(key, report)
        _save_json(directory / f"audit-{project}.json", report)
        goal_report = report.get("metrika_goals", {})
        pending = goal_report.get("status") == "timeout" or any(
            goal["status"] == "pending" for goal in goal_report.get("goals", ())
        )
        summary["cases"][project] = {"status": "partial" if partial or pending or report["coverage"].get("source_failures")
                                     else "produced", "campaigns": len(data),
                                     "sources": report["coverage"]["ad_sources"], "goals": goal_report.get("status")}
        _save_json(directory / "summary.json", summary)
    _save_json(directory / "summary.json", summary)
    print("[Итог]", json.dumps(summary, ensure_ascii=False))
    print("[Итог] Закрытая сводка:", directory / "summary.json")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", required=True, metavar="YYYY-MM")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    lock = None
    try:
        if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", args.month):
            raise CRMError("Укажите календарный месяц в формате ГГГГ-ММ.")
        period = month_period(*map(int, args.month.split("-")))
        profile = Path(os.environ[REGISTRY_ENV])
        private_dir(profile.parent)
        directory = profile.parent / f"control-month-{args.month}"
        directory.mkdir(mode=0o700, exist_ok=True)
        private_dir(directory)
        lock = os.open(directory / ".lock", os.O_CREAT | os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise CRMError("Файл блокировки не соответствует закрытому каталогу.")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CRMError("Контроль этого месяца уже выполняется.") from None
        settings = Settings.from_env(os.environ)
        settings = replace(settings, config={**settings.config, "roistat_projects": {}}, roistat_tokens={})
        summary = asyncio.run(run_month(
            settings, _state_json(profile), os.environ[PROFILE_ENV], period,
            Path.home() / ".config/ai-performance-manager", directory, dict(os.environ),
        ))
        incomplete = any(summary["failed_batches"].values()) or any(
            row["status"] in {"partial", "unavailable", "delivery_unavailable"} for row in summary["cases"].values()
        )
        sys.exit(1 if incomplete else 0)
    except CRMError as exc:
        sys.exit(str(exc))
    except (OSError, KeyError, TypeError, ValueError, TimeoutError) as exc:
        sys.exit(f"Проверка остановлена ({type(exc).__name__}). Повторите тот же запуск для продолжения.")
    finally:
        if lock is not None:
            os.close(lock)


if __name__ == "__main__":
    main()
