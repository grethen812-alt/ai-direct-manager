"""Plan, resume and publish a contextual audit for an available date range."""

import argparse
import asyncio
import fcntl
import json
import os
import stat
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from crm_audit_periods import Period, month_period, rolling_period, snapshot_coverage
from crm_context_reports import TITLES, build, write_context_html, write_reports
from crm_context_quality import DiagnosticTransport, audit_quality, probe_sources
from crm_control_month import run_month
from crm_control_resume import Checkpoint, private_dir, progress
from crm_leads import CRMError, _day
from crm_metrika_discover import _save_json, _state_json
from crm_sheets import Settings, read_crm_snapshot
from crm_stage_rules import read_rules
from phase1_reports import MAX_DAYS
from phase1_routing import PROFILE_ENV, REGISTRY_ENV


def intervals(period, boundaries=()):
    cursor = period.start
    while cursor <= period.end:
        end = min(period.end, cursor + timedelta(days=MAX_DAYS - 1))
        cuts = [day for day in boundaries if cursor < day <= end]
        if cuts:
            end = min(cuts) - timedelta(days=1)
        yield Period(cursor, end)
        if end == period.end:
            return
        cursor = end + timedelta(days=1)


def report_folder(profile, period):
    if period == month_period(period.start.year, period.start.month):
        return profile / f"control-month-{period.start:%Y-%m}"
    return profile / f"audit-{period.start}-{period.end}"


@contextmanager
def report_lock(directory):
    directory.mkdir(mode=0o700, exist_ok=True)
    private_dir(directory)
    with os.fdopen(os.open(directory / ".lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600),
                   "wb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise CRMError("Проверьте права файла блокировки отчёта.")
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CRMError("Отчёт за этот интервал уже собирается.") from None
        yield


def prepared(directory, period):
    try:
        summary = _state_json(directory / "summary.json")
        return (summary.get("period") == period.as_dict() and not any(summary["failed_batches"].values())
                and all((directory / f"{name}.json").is_file()
                        for name in ("delivery", "metrika-visits", "crm-config", "registry", "metrika-goal-dictionary")))
    except FileNotFoundError:
        return False


def issue(reason, impact, action):
    return {"reason": reason, "impact": impact, "action": action}


async def crm_snapshot(settings, cfg, revision, period, directory, shared, transport):
    namespace = ["crm", cfg, revision]
    saved = Checkpoint(directory, namespace)
    published = ("crm-published",)
    store = saved if saved.read(published) is not None else Checkpoint(shared, namespace)
    try:
        snapshot = await asyncio.wait_for(read_crm_snapshot(
            settings, cfg, period.start, period.end, transport, checkpoint=store, progress=progress,
            refresh_manifest=not store.is_fresh(published, 3600),
        ), timeout=240)
        return snapshot, None
    except (TimeoutError, OSError, ValueError, httpx.HTTPError) as exc:
        # Keep the previously published data when Google is temporarily unavailable.
        try:
            snapshot = await read_crm_snapshot(settings, cfg, period.start, period.end, transport, checkpoint=store,
                                               cache_only=True)
        except (OSError, ValueError):
            snapshot = None
        if snapshot is None:
            impact = "Показатели CRM, CPL и детализация лидов недоступны."
        else:
            impact = "Использован предыдущий опубликованный срез. Поздние изменения статусов могут отсутствовать."
        return snapshot, issue(f"Не удалось подтвердить опубликованный срез CRM ({type(exc).__name__}).", impact,
                               "Если период выходит за охват выгрузки, опубликуйте срез за нужные даты. "
                               "После временной недоступности следующий запрос продолжит сбор.")


def report_limitations(data):
    limits = []
    if any(data["failed_batches"].values()):
        limits.append(issue("Часть пакетов Директа или Метрики не получена.",
                            "Итоги ограничены полученной выборкой. Пустая строка не означает нулевой результат.",
                            "При следующем запросе будут автоматически проверены пропущенные пакеты."))
    if data["unavailable_scopes"]:
        limits.append(issue("Часть кабинетов вне разрешённого окна профиля.",
                            "Расходы и показатели этих кабинетов отсутствуют.",
                            "Если они входят в аудит, проверьте границы разрешённого периода в закрытом реестре."))
    products = data["products"].values()
    if any(row["attribution_gaps"] for row in products):
        limits.append(issue("Пакеты атрибуции получены не полностью.",
                            "Подтверждённые лиды могут отражать нижнюю границу, CPL в таких строках недоступна.",
                            "Временные ошибки будут обработаны при следующем запросе."))
    if any(item["source"] == "roistat" for row in products for item in row["enrichment_gaps"]):
        limits.append(issue("Первичный идентификатор визита Roistat пока не подтверждён для импорта.",
                            "Связи учитываются по проверенным источникам, охват может быть неполным.",
                            "Предоставьте локальное подтверждённое соответствие CRM и визита для первого пилота Roistat."))
    if any(item["source"] == "calculation_check" for row in products for item in row["enrichment_gaps"]):
        limits.append(issue("Контроль CRM обнаружил несогласованные итоги.",
                            "Показатели CRM скрыты в затронутых строках. Остальные источники доступны.",
                            "Сверьте затронутые строки и версию справочника по context-data-gaps.json."))
    if any(row["gaps"] or row["landing_gaps"] or row["enrichment_gaps"] for row in products):
        limits.append(issue("Часть показателей отсутствует или не подтверждена за период.",
                            "Для строк с прочерками недостаточно оснований для сравнения эффективности.",
                            "В context-data-gaps.json указаны кампании, посадочные, поля и причины. "
                            "Исторические параметры требуют сохранённого источника с датировкой."))
    return limits


async def run_audit(period, environment, *, contractors, stage_directory, source_version=None, stage_version=None,
                    roistat_evidence=None, timezone="Europe/Moscow", transport=None, today=None, diagnose=False):
    """Run the same pipeline for CLI and a future platform job worker."""
    profile_path = Path(environment[REGISTRY_ENV])
    profile = profile_path.parent
    private_dir(profile)
    root = profile.parents[1]
    direct_profile = environment[PROFILE_ENV]
    raw = _state_json(profile_path)
    configured = Settings.from_env(environment)
    settings = replace(configured, config={**configured.config, "roistat_projects": {}}, roistat_tokens={},
                       stage_dictionary_dir=stage_directory)
    if settings.source_dictionary_dir is None:
        raise CRMError("В рабочем профиле не указан каталог справочника источников CRM.")
    cfg, revision, _ = settings.source_configuration(source_version)
    selected_stage, _ = read_rules(stage_directory, stage_version, use_active=True)
    stage_version = selected_stage["version"]
    today = today or datetime.now(ZoneInfo(timezone)).date()
    if period.end >= today:
        raise CRMError("Выберите период до окончания последнего завершённого дня.")
    shared = profile / ".crm-context-snapshots"
    shared.mkdir(mode=0o700, exist_ok=True)
    private_dir(shared)
    boundaries = set()
    for scope in settings.registry.scopes.values():
        boundaries.add(scope.valid_from)
        if scope.valid_to < period.end:
            boundaries.add(scope.valid_to + timedelta(days=1))

    results = []
    for window in intervals(period, boundaries):
        directory = report_folder(profile, window)
        try:
            with report_lock(directory):
                recent = (today - window.end).days <= 7
                snapshot, crm_issue = await crm_snapshot(settings, cfg, revision, window, directory, shared, transport)
                if recent or not prepared(directory, window):
                    await run_month(settings, raw, direct_profile, window, root, directory, environment, transport=transport,
                                    prepare_only=True, recent=recent, source_version=revision["version"],
                                    report_zone=snapshot[0][2].key if snapshot is not None else timezone)
                data = await build(directory, window, settings.source_dictionary_dir, stage_directory, contractors,
                                   source_version=revision["version"], stage_version=stage_version,
                                   original_profile=direct_profile, repair=True, snapshot=snapshot,
                                   allow_partial_crm=True, recent=recent, transport=transport, environment=environment,
                                   roistat_evidence=roistat_evidence if window == period else None)
                data["limitations"] = ([crm_issue] if crm_issue else []) + report_limitations(data)
                if snapshot is not None:
                    _, covered, zone, exported, _ = snapshot[0]
                    local_export = exported.astimezone(zone).date() if isinstance(exported, datetime) else exported
                    data["crm_freshness"] = snapshot_coverage(window, *covered, local_export, today)
                quality = audit_quality(data)
                if diagnose:
                    quality["probes"] = await probe_sources(directory, configured, data["products"], window, environment,
                                                            ZoneInfo(timezone), transport)
                    if isinstance(transport, DiagnosticTransport):
                        quality["http_attempts"] = transport.summary()
                quality.update(period=window.as_dict(), limitations=data["limitations"],
                               crm_freshness=data.get("crm_freshness"), failed_batches=data["failed_batches"])
                _save_json(directory / "context-acceptance.json", quality)
                if not diagnose and quality["status"] != "blocked":
                    write_reports(directory, data)
                results.append({"period": window.as_dict(), "directory": str(directory),
                                "status": quality["status"], "diagnostic": str(directory / "context-acceptance.json"),
                                "limitations": data["limitations"], "crm_freshness": data.get("crm_freshness")})
        except (CRMError, OSError, KeyError, ValueError, TimeoutError) as exc:
            detail = str(exc) if isinstance(exc, CRMError) else type(exc).__name__
            results.append({"period": window.as_dict(), "status": "unavailable", "directory": str(directory),
                            "limitations": [issue(detail, "Этот интервал не включён в отчёт.",
                                                  "Проверьте указанный входной источник или область доступа.")]})
    output = report_folder(profile, period)
    if len(results) > 1 and not diagnose:
        with report_lock(output):
            _save_json(output / "context-data-gaps.json", {"period": period.as_dict(), "intervals": results})
            for kind, title in TITLES.items():
                sections = []
                for item in results:
                    date_range = item["period"]
                    label = f'{date_range["date_from"]} — {date_range["date_to"]}'
                    if item["status"] in {"complete", "partial"}:
                        relative = Path(item["directory"]).name
                        sections.append(f'<li><a href="../{relative}/context-{kind}.html">{label}</a></li>')
                    else:
                        reason = next((limit["reason"] for limit in item["limitations"]), "Основные показатели отсутствуют.")
                        sections.append(f'<li>{label} · {escape(reason)}</li>')
                write_context_html(output / f"context-{kind}.html",
                    '<!doctype html><html lang="ru"><meta charset="utf-8"><h1>'
                    + title + '</h1><p>Данные по непересекающимся интервалам. Общий итог не рассчитан.</p><ul>'
                    + "".join(sections) + "</ul></html>",
                )
    return {"period": period.as_dict(), "directory": str(output), "intervals": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choose = parser.add_mutually_exclusive_group(required=True)
    choose.add_argument("--month", metavar="YYYY-MM")
    choose.add_argument("--last-days", type=int, choices=(7, 14, 30))
    choose.add_argument("--date-from")
    parser.add_argument("--date-to")
    parser.add_argument("--timezone", default="Europe/Moscow")
    parser.add_argument("--contractors", required=True, type=Path)
    parser.add_argument("--stage-directory", required=True, type=Path)
    parser.add_argument("--stage-version")
    parser.add_argument("--source-version")
    parser.add_argument("--roistat-evidence", type=Path)
    parser.add_argument("--diagnose", action="store_true", help="Check real read-only inputs and write diagnostics without HTML")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        now = datetime.now(ZoneInfo(args.timezone)).date()
        if bool(args.date_from) != bool(args.date_to):
            raise CRMError("Укажите обе границы произвольного периода.")
        if args.month:
            period = month_period(*map(int, args.month.split("-")))
        elif args.last_days:
            period = rolling_period(args.last_days, now)
        else:
            period = Period(_day(args.date_from), _day(args.date_to))
        async def execute():
            transport = DiagnosticTransport() if args.diagnose else None
            try:
                return await run_audit(period, dict(os.environ), contractors=args.contractors,
                                       stage_directory=args.stage_directory, source_version=args.source_version,
                                       stage_version=args.stage_version, roistat_evidence=args.roistat_evidence,
                                       timezone=args.timezone, today=now, diagnose=args.diagnose, transport=transport)
            finally:
                if transport is not None:
                    await transport.inner.aclose()

        result = asyncio.run(execute())
    except (CRMError, OSError, KeyError, ValueError) as exc:
        parser.exit(1, f"Отчёт остановлен: {exc if isinstance(exc, CRMError) else type(exc).__name__}.\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if any(item["status"] != "complete" for item in result["intervals"]):
        parser.exit(2)


if __name__ == "__main__":
    main()
