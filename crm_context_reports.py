"""Offline calculation and presentation of the three contextual-ad reports."""

import argparse
import asyncio
import json
import os
import re
import stat
import sys
import tempfile
from collections import Counter, defaultdict
from html import escape
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from crm_ad_sources import collect_ad_sources
from crm_audit_periods import month_period
from crm_contractor_history import parse_history
from crm_context_enrichment import enrich_product
from crm_context_roistat import apply_reviewed_links
from crm_control_resume import Checkpoint, ReportCheckpoint, _digest, private_dir
from crm_leads import CRMError, lead_report, validate_config
from crm_metrika_discover import _save_json, _state_json
from crm_metrika_goal_reports import collect_goal_report
from crm_month_inventory import read_month_file
from crm_month_report import _PRODUCTS, divide, numeric, sum_known
from crm_sheets import Settings, _unique_pairs, read_crm_snapshot
from crm_stage_rules import VERSION
from phase1_routing import Registry, _load_scopes


CRM_COUNTS = ("gross_leads", "in_work", "qualified_stage", "converted_stage", "unanswered_valid_number",
              "trash_leads", "quality_leads", "qualified_leads")
CRM_COLUMNS = (
    ("gross_leads", "Валовые"), ("in_work", "В работе"), ("qualified_stage", "Пройдена квалификация"),
    ("converted_stage", "Сконвертированы"), ("unanswered_valid_number", "Недозвон с верным номером"),
    ("trash_leads", "Мусорные"), ("trash_share", "Доля мусорных"), ("quality_leads", "Качественные"),
    ("qualified_leads", "Квалифицированные"), ("qualified_share", "Доля квалифицированных"),
    ("gross_cpl", "Стоимость валового лида"), ("quality_cpl", "Стоимость качественного лида"),
    ("qualified_cpl", "Стоимость квалифицированного лида"),
)
MEETINGS = (("meetings_set", "Назначено встреч"), ("meetings_held", "Состоялось встреч"),
            ("meeting_conversion", "Конверсия во встречу"), ("meeting_set_cost", "Стоимость назначения"),
            ("meeting_held_cost", "Стоимость состоявшейся встречи"))
CAMPAIGN_SETTINGS = (
    ("campaign_name", "Название"), ("state", "Статус"), ("campaign_type", "Тип кампании"),
    ("placement", "Место показа"), ("strategy", "Стратегия"), ("optimization", "Цели оптимизации"),
    ("payment", "Модель оплаты"), ("budget", "Бюджет"), ("target_cost", "Заданная цена конверсии"),
)
TRAFFIC = (("cost", "Расходы"), ("impressions", "Показы"), ("clicks", "Клики"), ("ctr", "CTR"), ("cpc", "CPC"))
AD_GOALS = (("direct_goals", "Прямые цели Метрики"), ("direct_goal_cost", "Стоимость прямой конверсии"),
            ("deal_goals", "Цели перехода в сделку"))
IDENTITY = (("contractor", "Подрядчик"), ("login", "Кабинет"))
COLUMNS = {
    "contractors": (*IDENTITY, ("assignment_period", "Период назначения"), ("cost", "Расходы"), *CRM_COLUMNS, *MEETINGS),
    "campaigns": (*IDENTITY, ("campaign", "ID"), *CAMPAIGN_SETTINGS, *TRAFFIC, *AD_GOALS, *CRM_COLUMNS, *MEETINGS),
    "landings": (("landing", "Посадочная"), ("offer", "Оффер"), ("cta", "Основной CTA"), ("cost", "Расходы"),
                 ("clicks", "Клики"), ("visits", "Визиты"), ("bounce", "Доля отказов"),
                 ("duration", "Среднее время"), ("direct_goals", "Прямые цели Метрики"),
                 ("conversion", "Конверсия страницы"), *CRM_COLUMNS, *MEETINGS),
}
TITLES = {"contractors": "Рекламные подрядчики", "campaigns": "Рекламные кампании", "landings": "Посадочные страницы"}


def crm_roles(config):
    by_name = defaultdict(set)
    for stage, category in config["stages"].items():
        label = stage.split("/", 1)[0].strip().rstrip("!").casefold()
        by_name[label].add(category)
    work = by_name["в работе"]
    roles = {"in_work": {stage for stage, group in config["stages"].items() if group in work} if len(work) == 1 else set()}
    for key, label in (("qualified_stage", "пройдена квалификация"), ("converted_stage", "сконвертирован"),
                       ("unanswered_valid_number", "недозвон, номер верный")):
        roles[key] = {stage for stage in config["stages"] if stage.split("/", 1)[0].strip().rstrip("!").casefold() == label}
    return roles


def crm_values(exact, observed, roles):
    result = {key: exact.get(key) for key in CRM_COUNTS}
    stage_counts = observed.get("stage_counts", {})
    lower = {key: observed.get(key) for key in CRM_COUNTS}
    for key, names in roles.items():
        if names and observed:
            tally = sum(stage_counts.get(name, 0) for name in names)
            if exact.get("gross_leads") is not None:
                result[key] = tally
            else:
                lower[key] = tally
    result.update(lower_bounds={key: value for key, value in lower.items() if value and result[key] is None},
                  cost_status=exact.get("cost_status"),
                  quality_leads_provisional=bool(observed.get("quality_leads_provisional")))
    return result


def metric_row(base, crm):
    row = {**base, **crm}
    clicks, views, cost = (row.get(key) for key in ("clicks", "impressions", "cost"))
    row["ctr"] = divide(clicks, views)
    row["cpc"] = divide(cost, clicks) if row.get("currency") else None
    row["trash_share"] = divide(row.get("trash_leads"), row.get("gross_leads"))
    row["qualified_share"] = divide(row.get("qualified_leads"), row.get("gross_leads"))
    for key, denominator in (("gross_cpl", "gross_leads"), ("quality_cpl", "quality_leads"),
                             ("qualified_cpl", "qualified_leads")):
        row[key] = (divide(cost, row.get(denominator))
                    if row.get("currency") and row.get("cost_status") == "computed" else None)
    return row


def aggregate(rows):
    currencies = {row.get("currency") for row in rows}
    currency = next(iter(currencies)) if len(currencies) == 1 else None
    values = {key: sum_known(rows, key) for key in ("impressions", "clicks", *CRM_COUNTS)}
    lower = {}
    for key in CRM_COUNTS:
        known = sum(numeric(row.get(key)) or numeric(row.get("lower_bounds", {}).get(key)) or 0 for row in rows)
        if values[key] is None and known > 0:
            lower[key] = known
    values.update(cost=sum_known(rows, "cost") if currency else None, currency=currency, lower_bounds=lower,
                  cost_status="computed" if rows and all(row.get("cost_status") == "computed" for row in rows) else None,
                  quality_leads_provisional=any(row.get("quality_leads_provisional") for row in rows))
    return metric_row({}, values)


def verify_crm_totals(result):
    failures = []
    for kind in ("campaigns", "contractors", "landings"):
        for index, row in enumerate(result[kind], start=1):
            gross, trash, quality, qualified = (numeric(row.get(field)) for field in
                                                 ("gross_leads", "trash_leads", "quality_leads", "qualified_leads"))
            if gross is None:
                continue
            if (any(value is not None and not 0 <= value <= gross for value in (trash, quality, qualified))
                    or (trash is not None and quality is not None and quality != gross - trash)
                    or (quality is not None and qualified is not None and qualified > quality)):
                for field, _ in CRM_COLUMNS:
                    row[field] = None
                row["lower_bounds"] = {}
                failures.append({"source": "calculation_check", "scope": [kind, index], "reason": "crm_totals_inconsistent"})
    if failures:
        for subtotal in [result["campaign_total"], *(row for row in result["contractors"] if not row.get("login"))]:
            if subtotal is not None:
                subtotal.update({field: None for field, _ in CRM_COLUMNS}, lower_bounds={})
    return failures


def rows_for_product(project, period, delivered, audited, findings, registry, history, config, replay, extra=None):
    extra = extra or {}
    roles = crm_roles(config)
    exact = {(row["account"], str(row["campaign_id"])): row for row in replay["attribution"]["campaigns"]}
    observed = replay["confirmed_campaigns"]
    campaign_data = {(row["account"], row["campaign_id"]): row for row in config["campaigns"] if row["project"] == project}
    goals = defaultdict(list)
    for goal in (audited.get("metrika_goals") or {}).get("goals", []):
        goals[goal["account"], str(goal["campaign_id"])].append(goal)

    def identity(account):
        assignment = history.get((project, account))
        intervals = assignment.intervals(period.start, period.end) if assignment else []
        contractor = intervals[0][2] if len(intervals) == 1 else None
        return {"login": assignment.login if assignment else None, "contractor": contractor,
                "assignments": [[str(start), str(end), name] for start, end, name in intervals]}

    campaigns, by_account, by_page = [], defaultdict(list), defaultdict(list)
    gaps = []
    scoped_goals = defaultdict(list)
    for saved in delivered:
        key = saved["account"], str(saved["campaign_id"])
        metadata = campaign_data.get(key, {})
        observed_settings = extra.get("settings", {}).get(key[1], {})
        row = metric_row({
            **identity(key[0]), "campaign": key[1], "currency": metadata.get("currency") or extra.get("currency", {}).get(key[0]),
            "cost": numeric(saved.get("cost")), "impressions": numeric(saved.get("impressions")),
            "clicks": numeric(saved.get("clicks")), "goal_details": goals[key], "ad_details": exact.get(key, {}).get("ads"),
        }, crm_values(exact.get(key, {}), observed.get(key, {}), roles))
        row["optimization"] = sorted({str(goal["goal_id"]) for goal in goals[key]
                                      if goal.get("used_for_optimization") is True and not goal.get("period_partial")}) or None
        row["current_settings"] = observed_settings
        row["placement"] = extra.get("placement", {}).get(key[1])
        if observed_settings.get("observed_at"):
            for field, _ in CAMPAIGN_SETTINGS:
                value = observed_settings.get(field)
                if row.get(field) is None and value is not None:
                    value = ", ".join(map(str, value)) if isinstance(value, list) else value
                    row[field] = f'{value} (на {observed_settings["observed_at"]})'
        for field, group in (("direct_goals", "direct_conversions"), ("deal_goals", "deals")):
            if any(goal["group"] == group and goal.get("status") == "available" for goal in goals[key]):
                row[field] = "См. детализацию"
        campaigns.append(row)
        by_account[key[0]].append(row)
        missing = [field for field, _ in CAMPAIGN_SETTINGS if row.get(field) is None]
        missing.extend(f"historical_{field}" for field, _ in CAMPAIGN_SETTINGS if observed_settings.get(field) is not None
                       and isinstance(row.get(field), str) and row[field].endswith(f'(на {observed_settings["observed_at"]})'))
        missing.extend(field for field in ("cost", "currency", "impressions", "clicks") if row.get(field) is None)
        missing.extend(name for name in ("ad_details", "search_queries", "network_placements") if not row.get(name))
        missing_goals = [{field: goal.get(field) for field in ("counter_id", "goal_id", "scope", "date_from", "date_to",
                                                            "status", "error", "http_status")}
                         for goal in goals[key] if goal["status"] != "available" or goal.get("period_partial")]
        if not goals[key]:
            missing.append("metrika_goal_coverage")
        if row.get("gross_leads") is None:
            missing.append("complete_campaign_attribution")
        if missing:
            gaps.append({"account": key[0], "campaign": key[1], "fields": missing, "metrika_goals": missing_goals,
                         "metrika_coverage": metadata.get("metrika_coverage")})
        for goal in goals[key]:
            scope = registry.get("scopes", {}).get(goal["scope"], {})
            pages = registry.get("landings", {}).get(scope.get("landing"), {}).get("entry_pages", [])
            if len(pages) == 1:
                page = pages[0]
                scoped_goals[key[0], key[1], page["domain"], page["path"]].append(goal)

    campaign_keys = {(row["account"], str(row["campaign_id"])) for row in delivered}
    for finding in findings:
        key = finding["account"], str(finding["campaign_id"])
        if key not in campaign_keys:
            continue
        domain, path = finding["domain"], finding["path"]
        landing = (domain, path)
        page_key = (*key, *landing)
        check_rows = finding["evidence"]
        value = check_rows[0].get("visit_count") if len(check_rows) == 1 and check_rows[0].get("visit_reason") == "available" else None
        detail = {**identity(key[0]), "campaign": key[1], "visit_evidence": check_rows, "visits": value,
                  "goal_details": scoped_goals[page_key],
                  **crm_values({}, replay["confirmed_landings"].get(page_key, {}), roles)}
        campaign_row = next(row for row in campaigns if row["campaign"] == key[1])
        detail.update({field: campaign_row.get(field) for field, _ in CAMPAIGN_SETTINGS})
        by_page[landing].append(detail)

    contractors = []
    for account, items in sorted(by_account.items()):
        value = aggregate(items)
        confirmed = replay.get("confirmed_accounts", {}).get(account, {})
        if confirmed.get("gross_leads", 0) > (value.get("gross_leads") or value["lower_bounds"].get("gross_leads", 0)):
            value.update(crm_values({}, confirmed, roles))
            value = metric_row({}, value)
        contractors.append({**value, **identity(account)})
    totals = [
        {"contractor": f"Итого · {contractor}", **aggregate([row for row in contractors if row["contractor"] == contractor])}
        for contractor in sorted({row["contractor"] for row in contractors if row["contractor"]})
    ]
    landings = []
    for (domain, path), details in sorted(by_page.items()):
        measures = extra.get("pages", {}).get((domain, path), {})
        current = extra.get("content", {}).get((domain, path), {})
        landings.append({"landing": domain + path, "landing_url": safe_landing(domain, path),
                         "visits": details[0]["visits"] if len(details) == 1 else None,
                         **measures, "current_content": current,
                         "direct_goals": "См. детализацию" if any(
                             goal["group"] == "direct_conversions" and goal.get("status") == "available"
                             for detail in details for goal in detail["goal_details"]
                         ) else None,
                         **{key: value for key, value in aggregate(details).items() if key in ("lower_bounds", "quality_leads_provisional")},
                         "campaign_details": details})
    account_rows = []
    for row in contractors:
        intervals = row["assignments"]
        if len(intervals) == 1:
            row["assignment_period"] = f"{intervals[0][0]} — {intervals[0][1]}"
        elif len(intervals) > 1:
            row["assignment_period"] = "Итог кабинета"
        account_rows.append(row)
        if len(intervals) > 1:
            account_rows.extend({"login": row["login"], "contractor": who, "assignment_period": f"{start} — {end}"}
                                for start, end, who in intervals)
    return {"contractors": account_rows + totals, "campaigns": campaigns, "landings": landings,
            "campaign_total": aggregate(campaigns) if campaigns else None,
            "crm_project": replay["quality"], "crm_coverage": replay["coverage"],
            "unattributed": replay["attribution"]["without_confirmed_campaign"], "gaps": gaps,
            "landing_gaps": [{"landing": row["landing"], "fields": [
                field for field in ("offer", "cta", "cost", "clicks", "visits", "bounce", "duration", "conversion")
                if row.get(field) is None]} for row in landings]}


def safe_landing(domain, path):
    if re.fullmatch(r"[a-zA-Z0-9.-]+", domain) and path.startswith("/") and not path.startswith("//"):
        return f"https://{domain}{quote(path, safe='/%:@-._~')}"
    return None


def offline_registry(raw, profile):
    # Registry validation normally checks token bindings. Replay uses inert distinct placeholders.
    refs = sorted({row["token_env"] for key in ("accounts", "counters") for row in raw[key].values()})
    return Registry(_load_scopes(raw, profile, {ref: f"offline-{index}" for index, ref in enumerate(refs)}))


def check_inputs(directory, source_directory, stage_directory, contractors, source_version, stage_version):
    if not all(re.fullmatch(VERSION, version) for version in (source_version, stage_version)):
        raise CRMError("Проверьте имена версий источников и стадий CRM.")
    source_root = directory.parent
    required = [
        contractors,
        *(source_root / name for name in ("crm-config.json", "registry.json")),
        *(source_root.parent / name for name in ("metrika-policy.json", "routes-evidence.json")),
        *(directory / name for name in ("registry.json", "crm-config.json", "summary.json", "delivery.json",
                                        "metrika-visits.json")),
        source_directory / f"{source_version}.json", stage_directory / f"{stage_version}.json",
    ]
    problems = []
    for path in required:
        try:
            info = path.lstat()
        except FileNotFoundError:
            problems.append(f"Отсутствует {path.name} — {path.absolute()}")
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                problems.append(f"Проверьте тип файла, владельца и закрытые права — {path.absolute()}")
    if problems:
        raise CRMError("Проверка входных файлов:\n" + "\n".join(problems))


def initialize_contractors(path, seed):
    """Install validated local data atomically only if the history is absent."""
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    else:
        return False
    parse_history(seed)
    fd, temporary = tempfile.mkstemp(prefix=".contractors-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(seed, file, ensure_ascii=False, indent=2)
            file.write("\n")
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        return True
    finally:
        Path(temporary).unlink(missing_ok=True)


class RequiredCRMCheckpoint(Checkpoint):
    def read(self, key):
        # A published CRM manifest and its pages are required for an offline rebuild.
        return _state_json(self._file(key))


async def build(directory, period, source_directory, stage_directory, contractors, *, source_version, stage_version,
                original_profile, repair=False, roistat_evidence=None, recent=None, snapshot=None,
                allow_partial_crm=False, transport=None, environment=None):
    check_inputs(directory, source_directory, stage_directory, contractors, source_version, stage_version)
    private_dir(directory)
    private_dir(directory.parent)
    source_root = directory.parent
    prior_root = source_root.parent
    original = validate_config(_state_json(source_root / "crm-config.json"))
    settings = Settings({**original, "roistat_projects": {}}, "", "", "", "",
                        source_dictionary_dir=source_directory, stage_dictionary_dir=stage_directory)
    config, revision, _ = settings.source_configuration(source_version)
    if snapshot is None and not allow_partial_crm:
        snapshot = await read_crm_snapshot(
            settings, config, period.start, period.end,
            checkpoint=RequiredCRMCheckpoint(directory, ["crm", config, revision]), cache_only=True,
        )
    manifest, leads = snapshot if snapshot is not None else (None, {})
    leads = {key: values for key, values in leads.items() if any(period.start <= row[1] <= period.end for row in values)}
    original_registry = _state_json(source_root / "registry.json")
    policy = _state_json(prior_root / "metrika-policy.json")
    prior_access = _state_json(prior_root / "routes-evidence.json")["access"]
    goal_path = source_root / "metrika-goal-dictionary.json"
    previous_goals = _state_json(goal_path) if goal_path.exists() else {}
    namespace = [_digest([2, original_registry, original_profile, period.as_dict(), config,
                          revision, policy, prior_access, previous_goals]), "month"]
    cache = (Checkpoint(directory, namespace) if recent is None else ReportCheckpoint(directory, namespace, recent=recent))
    compiled = _state_json(directory / "registry.json")
    if repair:
        try:
            registry = Registry(_load_scopes(compiled, "auditor-routes", os.environ if environment is None else environment))
        except KeyError as exc:
            missing = str(exc.args[0])
            if re.fullmatch(r"YD_[A-Z0-9_]+", missing):
                raise CRMError(f"Не загружена переменная действующего профиля: {missing}.") from None
            raise
    else:
        registry = offline_registry(compiled, "auditor-routes")
    compiled_config = _state_json(directory / "crm-config.json")
    effective, stage_revision = settings.stage_configuration(compiled_config, stage_version)
    summary = read_month_file(directory / "summary.json", period, nested=True)
    deliveries = read_month_file(directory / "delivery.json", period, nested=True)["campaigns"]
    findings = read_month_file(directory / "metrika-visits.json", period)["findings"]
    history = parse_history(_state_json(contractors))
    reviewed = _state_json(roistat_evidence) if roistat_evidence else None
    result = {"period": period.as_dict(), "stage_dictionary": stage_revision, "source_dictionary": revision,
              "failed_batches": summary.get("failed_batches", {}), "unavailable_scopes": summary.get("unavailable_scopes", []),
              "preparation_failures": summary.get("preparation_failures", []),
              "products": {}}
    for project in sorted(set(config["projects"].values())):
        delivered = [row for row in deliveries if row["product"] == project]
        campaign_data = {(row["account"], str(row["campaign_id"])): row for row in delivered}
        if len(campaign_data) != len(delivered):
            raise CRMError("В сохранённой открутке есть дубли кампаний.")
        audit_path = directory / f"audit-{project}.json"
        audit = read_month_file(audit_path, period) if audit_path.exists() else {}
        if audit and audit["project"] != project:
            raise CRMError("Сохранённый отчёт относится к другому продукту.")
        sources = await collect_ad_sources(
            compiled_config, registry, leads, project=project, start=period.start, end=period.end,
            zone=manifest[2] if manifest is not None else ZoneInfo(summary["timezone"]), transport=transport,
            campaign_mode="delivered", campaign_ids=sorted({key[1] for key in campaign_data}),
            budget=180, checkpoint=cache, delivery=campaign_data, cache_only=not repair, track_landings=repair,
            delivery_partial=bool(result["failed_batches"].get("direct")),
        )
        product_findings = [row for row in findings if row["product"] == project]
        extra = None
        saved_audit = bool(audit)
        if repair and campaign_data:
            print(f"[Дополнение] {project} · Метрика и настройки", flush=True)
            previous = {} if recent else audit.get("metrika_goals", {})
            goal_report = await collect_goal_report(directory / "metrika-goal-dictionary.json", compiled_config,
                                                    registry, project, period.start, period.end, sources.selected,
                                                    transport, deadline=120, checkpoint=cache, previous=previous)
            if goal_report.get("goals"):
                audit = {**audit, "metrika_goals": goal_report}
            extra = await enrich_product(compiled_config, registry, project, period, campaign_data, product_findings,
                                         audit.get("metrika_goals", {}).get("goals", []), cache, transport)
            for (account, _), spend in sources.spend.items():
                if not spend["currency"] and account in extra["currency"]:
                    spend["currency"] = extra["currency"][account]
        if reviewed is not None and manifest is not None:
            apply_reviewed_links(reviewed, project, period, compiled_config, registry, leads, sources, manifest[2])
        replay = (lead_report(effective, manifest, leads, sources, "0" * 64, project=project, **period.as_dict(),
                              confirmed_breakdowns=True) if manifest is not None else
                  {"quality": {}, "coverage": {}, "attribution": {"campaigns": [], "without_confirmed_campaign": {}},
                   "confirmed_campaigns": {}, "confirmed_landings": {}})
        product = rows_for_product(project, period, delivered, audit, product_findings, compiled, history, effective, replay, extra)
        product["attribution_gaps"] = sources.failures
        product["source_coverage"] = {
            "crm_snapshot": manifest is not None, "delivery_rows": len(delivered), "landing_rows": len(product_findings),
            "metrika_routes": sum(bool(item.get("metrika_routes") or item.get("metrika_scope"))
                                  for item in compiled_config["campaigns"] if item["project"] == project
                                  and (item["account"], item["campaign_id"]) in campaign_data),
            "statuses": sources.status, "selected": len(sources.selected),
            "matched_methods": replay["attribution"].get("confirmed_methods", {}),
            "lead_link_statuses": replay["attribution"].get("statuses", {}),
            "unattributed_advertising_leads": replay["attribution"].get("advertising_without_campaign"),
            "overlapping_counters": sum(len({check["counter_id"] for check in row["evidence"]
                                             if (check.get("visit_count") or 0) > 0}) > 1 for row in product_findings),
        }
        product["enrichment_gaps"] = extra["failures"] if extra else []
        product["enrichment_gaps"].extend(verify_crm_totals(product))
        if reviewed is None and repair:
            product["enrichment_gaps"].append({"source": "roistat", "reason": "reviewed_primary_visit_links_unavailable"})
        product["saved_audit"] = saved_audit
        result["products"][project] = product
    return result


def display(row, key):
    value = row.get(key)
    if value is None:
        lower = row.get("lower_bounds", {}).get(key)
        return f"≥ {lower:g}" if lower else "—"
    if key in {"ctr", "trash_share", "qualified_share", "bounce", "conversion", "meeting_conversion"}:
        return f"{value * 100:.2f}%"
    if key in {"cost", "cpc", "gross_cpl", "quality_cpl", "qualified_cpl"}:
        return f'{value:.2f} {row.get("currency") or "(валюта не подтверждена)"}'
    if isinstance(value, list):
        return ", ".join(map(str, value))
    if key == "quality_leads" and row.get("quality_leads_provisional"):
        return f"{value} (предварительно)"
    return str(value)


def table(columns, rows):
    cells = []
    header = "".join(f"<th scope='col'>{escape(label)}</th>" for _, label in columns)
    for row in rows:
        values = []
        for key, _ in columns:
            body = escape(display(row, key))
            if key == "landing" and row.get("landing_url"):
                body = f'<a href="{escape(row["landing_url"], quote=True)}">{body}</a>'
            values.append(f"<td>{body}</td>")
        cells.append(f"<tr>{''.join(values)}</tr>")
    return f"<div class='scroll'><table><thead><tr>{header}</tr></thead><tbody>{''.join(cells)}</tbody></table></div>"


def render(kind, result):
    parts = [f"<h1>{TITLES[kind]}</h1>",
             f'<p>{result["period"]["date_from"]} — {result["period"]["date_to"]} · Стадии CRM '
             f'{escape(result["stage_dictionary"]["version"])}</p>',
             "<p>Прочерк обозначает отсутствующий показатель. ≥ показывает число подтверждённых лидов "
             "при неполной атрибуции. Достижения целей Метрики указаны в детализации по счётчику и области.</p>",
             "<nav>" + " · ".join(f'<a href="context-{key}.html">{title}</a>' for key, title in TITLES.items()) + "</nav>",
             "<p>Продукты · " + " · ".join(f'<a href="#product-{escape(project, quote=True)}">'
                                          f'{escape(_PRODUCTS.get(project, project))}</a>'
                                          for project in result["products"]) + "</p>"]
    for issue in result.get("limitations", ()):
        parts.append(f'<p><strong>{escape(issue["reason"])}</strong> {escape(issue["impact"])} '
                     f'{escape(issue["action"])}</p>')
    for product, data in result["products"].items():
        parts.append(f'<h2 id="product-{escape(product, quote=True)}">{escape(_PRODUCTS.get(product, product))}</h2>')
        rows = data[kind]
        if rows:
            parts.append(table(COLUMNS[kind], rows))
        else:
            parts.append("<p>Нет подтверждённых строк за период.</p>")
        if kind == "contractors":
            for row in rows:
                if len(row.get("assignments", ())) > 1:
                    text = "; ".join(f"{start} — {end} · {who or '—'}" for start, end, who in row["assignments"])
                    parts.append(f"<p>{escape(row['login'] or '—')} · {escape(text)}. "
                                 "Для распределения итогов по подрядчикам нужны даты лидов и открутки.</p>")
        if kind == "campaigns":
            if data["campaign_total"]:
                parts.append("<h3>Итого по сохранённой выборке кампаний</h3>" +
                             table((*TRAFFIC, *CRM_COLUMNS), [data["campaign_total"]]))
            for row in rows:
                if row["goal_details"]:
                    parts.append(f"<details><summary>{escape(row['campaign'])} · Цели Метрики</summary>")
                    parts.append(goal_table(row["goal_details"]) + "</details>")
                if row.get("ad_details"):
                    parts.append(f"<details><summary>{escape(row['campaign'])} · Объявления</summary>")
                    parts.append(table((("ad_id", "Объявление"), *CRM_COLUMNS), row["ad_details"]) + "</details>")
        if kind == "landings":
            for row in rows:
                parts.append(f"<details><summary>{escape(row['landing'])} · Кампании и счётчики</summary>")
                parts.append(table((*IDENTITY, ("campaign", "Кампания"), *CAMPAIGN_SETTINGS, ("cost", "Расходы"),
                                    ("visits", "Визиты"), *CRM_COLUMNS), row["campaign_details"]))
                for detail in row["campaign_details"]:
                    if detail["visit_evidence"]:
                        parts.append(table((("counter_id", "Счётчик"), ("visit_count", "Визиты"),
                                            ("visit_reason", "Статус измерения")), detail["visit_evidence"]))
                    if detail["goal_details"]:
                        parts.append(goal_table(detail["goal_details"]))
                content = row.get("current_content") or {}
                if content.get("current_h1") or content.get("current_cta"):
                    parts.append(f'<p>Текущее содержание на {escape(content["observed_at"])}.</p>')
                    parts.append(table((("current_h1", "Заголовок страницы"), ("current_cta", "Текст кнопки")), [content]))
                parts.append("</details>")
        summary = table(CRM_COLUMNS, [data["crm_project"]])
        if data["attribution_gaps"] or not data["saved_audit"]:
            parts.append("<p>Часть доказательств атрибуции или исходный отчёт недоступны. "
                         "Запросы для уточнения перечислены в файле пробелов.</p>")
        parts.append("<details><summary>CRM по продукту · все источники</summary>" + summary + "</details>")
        parts.append("<details><summary>CRM без подтверждённой кампании</summary>" +
                     table((("channel", "Канал"), *CRM_COLUMNS),
                           [{"channel": channel, **metrics} for channel, metrics in data["unattributed"].items()])
                     + "</details>")
    return """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{font:16px system-ui;margin:2rem;color:#152637}p{max-width:80ch}h2{margin-top:2.5rem}
.scroll{overflow:auto}table{border-collapse:collapse;width:100%;font-size:.85rem}
td,th{padding:.5rem;border:1px solid #d7dee5;text-align:left}th{background:#edf2f8}
details{margin:1rem 0}summary{cursor:pointer}
</style><body>""" + "\n".join(parts) + "</body></html>"


def goal_table(goals):
    return table((("counter_id", "Счётчик"), ("goal_id", "Цель"), ("group", "Группа"), ("scope", "Область"),
                  ("date_from", "Начало"), ("date_to", "Конец"), ("reaches", "Достижения"),
                  ("classification", "Классификация"), ("reason", "Основание"), ("status", "Доступность")), goals)


def write_reports(directory, data):
    gaps = {"period": data["period"], "failed_batches": data["failed_batches"], "limitations": data.get("limitations", []),
            "preparation_failures": data.get("preparation_failures", []), "crm_freshness": data.get("crm_freshness"),
            "products": {project: {key: row[key] for key in ("gaps", "landing_gaps", "attribution_gaps", "enrichment_gaps", "saved_audit")}
                         for project, row in data["products"].items()}}
    _save_json(directory / "context-data-gaps.json", gaps)
    _save_json(directory / "context-report-data.json", json.loads(json.dumps(data, default=str)))
    for kind in TITLES:
        write_context_html(directory / f"context-{kind}.html", render(kind, data))


def write_context_html(path, html):
    fd, draft = tempfile.mkstemp(prefix=".context-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(html + "\n")
        os.replace(draft, path)
    finally:
        Path(draft).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--month", required=True, metavar="YYYY-MM")
    parser.add_argument("--source-directory", required=True, type=Path)
    parser.add_argument("--source-version", default="sources-v1")
    parser.add_argument("--stage-directory", required=True, type=Path)
    parser.add_argument("--stage-version", default="stages-v2")
    parser.add_argument("--original-profile", default="auditor-routes")
    parser.add_argument("--contractors", required=True, type=Path)
    parser.add_argument("--initialize-contractors", action="store_true", help="Read initial contractor history from stdin")
    parser.add_argument("--repair-missing", action="store_true", help="Use current read-only authorization for cache misses")
    parser.add_argument("--roistat-evidence", type=Path, help="Private reviewed primary Roistat visits")
    args = parser.parse_args()
    try:
        if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", args.month):
            raise ValueError
        if args.initialize_contractors:
            seed = json.load(sys.stdin, object_pairs_hook=_unique_pairs)
            created = initialize_contractors(args.contractors, seed)
            status = "Создан справочник подрядчиков" if created else "Используется существующий справочник подрядчиков"
            print(f"{status} — {args.contractors.absolute()}", flush=True)
        data = asyncio.run(build(
            args.directory, month_period(*map(int, args.month.split("-"))), args.source_directory,
            args.stage_directory, args.contractors, source_version=args.source_version,
            stage_version=args.stage_version, original_profile=args.original_profile, repair=args.repair_missing,
            roistat_evidence=args.roistat_evidence,
        ))
        write_reports(args.directory, data)
        for project, row in data["products"].items():
            print(f'{project}: {len(row["campaigns"])} кампаний; '
                  f'{len(row["landings"])} посадочных; {len(row["attribution_gaps"])} пробелов чтения атрибуции.')
            if args.repair_missing:
                reasons = Counter(f'{item["source"]}/{item["reason"]}' for item in row["enrichment_gaps"])
                print(f'  Валюта подтверждена у {sum(bool(entry.get("currency")) for entry in row["campaigns"])} кампаний; '
                      f'визиты доступны у {sum(entry.get("visits") is not None for entry in row["landings"])} посадочных.')
                if reasons:
                    print("  Оставшиеся причины: " + ", ".join(f"{name}={count}" for name, count in sorted(reasons.items())))
        print("Готовы три HTML-отчёта и context-data-gaps.json.")
    except CRMError as exc:
        parser.exit(1, f"{exc}\n")
    except FileNotFoundError as exc:
        path = Path(exc.filename).absolute() if exc.filename else None
        message = f"Отсутствует {path.name} — {path}" if path else str(exc)
        parser.exit(1, f"{message}\n")
    except (OSError, KeyError, ValueError, TypeError, RecursionError) as exc:
        parser.exit(1, f"Отчёт остановлен ({type(exc).__name__}). Проверьте сохранённые входные файлы.\n")


if __name__ == "__main__":
    main()
