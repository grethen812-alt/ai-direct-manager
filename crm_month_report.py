"""Render a private monthly audit from saved artifacts, without API calls."""

import argparse
import os
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path

from crm_control_resume import private_dir
from crm_contractor_history import parse_history
from crm_leads import CRMError
from crm_metrika_discover import _state_json

_NO_DATA = "Нет данных"
_PERIOD_KEYS = ("date_from", "date_to")

_PRODUCTS = {"cynteka": "Синтека", "facekit": "Фейскит", "mysnab": "Майснаб", "zakupay": "Закупай"}
_LABELS = {
    "ready": "маршруты подтверждены", "partial": "частичное покрытие",
    "unavailable": "данные недоступны", "available": "доступно",
    "observed_visits": "положительные визиты подтверждены",
    "no_visits": "положительные визиты не обнаружены",
    "insufficient_observation_period": "короткое окно наблюдения",
    "incomplete_data": "нет полного ответа",
    "missing_candidates": "нет подтверждённых кандидатов",
    "unresolved_landing": "страница не определена",
    "possible_mapping_mismatch": "возможное несоответствие счётчика",
    "counter_settings_unavailable": "недоступны настройки счётчика",
    "campaign_not_observed": "кампания вне проверенной выборки",
    "route_request_failed": "ошибка запроса маршрута",
    "period_not_fully_covered": "маршрут покрывает часть периода",
    "goal_list_unavailable": "список целей недоступен",
    "no_goal_data": "нет данных по целям",
    "historical_ads_unverified": "историческая атрибуция UTM не подтверждена",
    "incomplete": "данные неполные", "incomplete_attribution": "атрибуция неполная",
    "currency_unknown": "валюта не подтверждена", "mixed_currency": "разные валюты",
    "missing_data": "нет данных", "zero_denominator": "нулевой знаменатель",
    "computed": "рассчитано", "deferred": "отложено", "output_limited": "достигнут лимит вывода",
    "not_configured": "не настроено", "no_campaigns": "нет кампаний",
    "produced": "отчёт сформирован", "no_confirmed_impressions": "нет подтверждённых показов",
    "delivery_unavailable": "не получена открутка", "timeout": "истекло время запроса",
    "dictionary_or_route_unavailable": "недоступен справочник или маршрут",
}


def table(headers, rows):
    def line(columns):
        return "| " + " | ".join(str(item).replace("|", r"\|").replace("\n", " ") for item in columns) + " |"

    return "\n".join([line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)])


def mapping(value):
    return value if isinstance(value, dict) else {}


def records(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def numeric(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def number(value):
    return _NO_DATA if value in (None, "") else str(value)


def decimal(value):
    amount = numeric(value)
    return _NO_DATA if amount is None else f"{amount:.2f}".replace(".", ",")


def divide(a, b):
    numerator, denominator = numeric(a), numeric(b)
    return None if numerator is None or not denominator else numerator / denominator


def sum_known(rows, key):
    values = [numeric(row.get(key)) for row in rows]
    return sum(values) if values and all(value is not None for value in values) else None


def pct(value):
    share = numeric(value)
    return _NO_DATA if share is None else decimal(share * 100) + "%"


def money(value, currency=None):
    if numeric(value) is None:
        return _NO_DATA
    return decimal(value) + (" " + currency if currency else " (валюта не указана)")


def crm_cells(item):
    observed = mapping(item.get("confirmed_leads_observed"))

    def lead(name):
        value = item.get(name)
        return ("≥" + str(observed[name])) if value is None and observed.get(name) is not None else number(value)

    confirmed_price = item.get("cost_status") == "computed"
    return [
        lead("gross_leads"), lead("qualified_leads"), pct(item.get("qualified_share")),
        decimal(item.get("gross_cpl")) if confirmed_price else _NO_DATA,
        decimal(item.get("qualified_cpl")) if confirmed_price else _NO_DATA,
    ]


def campaign_key(row):
    account, campaign = row.get("account"), row.get("campaign_id")
    if account and campaign is not None:
        return str(account), str(campaign)
    return None


def label(value):
    return _LABELS.get(value, value or _NO_DATA)


def reasons(coverage):
    if not coverage:
        return _NO_DATA
    reason_text = [f"{label(key)} ({count})" for key, count in sorted(mapping(coverage.get("reasons")).items())]
    return "; ".join([label(coverage.get("status")), *reason_text])


def goal_display(goals, group):
    details = [
        f'{number(row.get("counter_id"))}/{number(row.get("goal_id"))} · {row.get("scope") or _NO_DATA}: '
        + (number(row.get("reaches")) if row.get("status") == "available" else _NO_DATA)
        + (" (часть периода)" if row.get("period_partial") else "")
        for row in goals if row.get("group") == group
    ]
    return "; ".join(details) if details else _NO_DATA


def saved_period(source):
    nested = mapping(source.get("period"))
    return {key: nested.get(key) or source.get(key) for key in _PERIOD_KEYS}


def render(summary, delivery, config, audits, *, missing_files=(), history=None, visits=()):
    summary_period, delivery_period = saved_period(summary), saved_period(delivery)
    if any(summary_period[key] and delivery_period[key] and summary_period[key] != delivery_period[key]
           for key in _PERIOD_KEYS):
        raise CRMError("Периоды сводки и отчёта Директа расходятся.")
    period = {key: summary_period[key] or delivery_period[key] for key in _PERIOD_KEYS}
    dates = tuple(date.fromisoformat(period[key]) for key in _PERIOD_KEYS) if history is not None and all(period.values()) else None
    cases = mapping(summary.get("cases"))
    groups = defaultdict(list)
    campaign_config = {}
    for item in records(config.get("campaigns")):
        key = campaign_key(item)
        if item.get("project") and key:
            campaign_config[(item["project"], *key)] = item
    invalid_delivery = 0
    delivered_count = None
    if isinstance(delivery.get("campaigns"), list):
        delivered_count = len(delivery["campaigns"])
    for row in records(delivery.get("campaigns")):
        if row.get("product") and campaign_key(row):
            groups[row["product"]].append(row)
        else:
            invalid_delivery += 1

    lines = ["# Контрольный отчёт по рекламе", "",
             f'**Период** {number(period["date_from"])} — {number(period["date_to"])} включительно, '
             f'{summary.get("timezone") or _NO_DATA}.', "",
             f'**Кампаний с показами** {number(delivered_count)}.', "",
             "«Нет данных» означает, что показатель не подтверждён. ≥ показывает нижнюю границу по связанным лидам.",
             "Достижения целей Метрики даны раздельно по счётчику, цели и области. "
             "CRM определяет число и квалификацию лидов.", ""]
    if missing_files or invalid_delivery:
        lines.extend(["Ограничения исходных файлов — " + ", ".join(
            [f"отсутствует {name}" for name in missing_files]
            + ([f"строк Директа без идентификатора кампании: {invalid_delivery}"] if invalid_delivery else [])
        ) + ".", ""])
    overall = mapping(summary.get("metrika_coverage"))
    if overall:
        lines.extend(["Покрытие Метрики по кампаниям — "
                      + ", ".join(f"{label(key)}: {value}" for key, value in overall.items()) + ".", ""])
    failed = {key: count for key, count in mapping(summary.get("failed_batches")).items() if count}
    if failed:
        lines.extend(["Незавершённые пачки — " + ", ".join(f"{key}: {value}" for key, value in failed.items()) + ".", ""])

    for project in sorted(groups.keys() | cases.keys() | audits.keys()):
        data = sorted(groups[project], key=campaign_key)
        case = mapping(cases.get(project))
        audit = mapping(audits.get(project)) if case.get("status") in {None, "produced", "partial"} else {}
        ignored_audit = audit and (audit.get("project") not in {None, project}
                                   or any(audit.get(k) and v and audit[k] != v for k, v in period.items()))
        if ignored_audit:
            audit = {}
        attribution = mapping(audit.get("attribution"))
        campaigns = {campaign_key(row): row for row in records(attribution.get("campaigns")) if campaign_key(row)}
        selection = mapping(attribution.get("campaign_selection"))
        goal_report = mapping(audit.get("metrika_goals"))
        goal_rows = defaultdict(list)
        for goal in records(goal_report.get("goals")):
            key = campaign_key(goal)
            if key:
                goal_rows[key].append(goal)

        lines.extend([f"## {_PRODUCTS.get(project, project)}", "",
                      f'Кампаний с показами в сохранённой выборке — {number(len(data) if delivered_count is not None else None)}. '
                      f'Состояние аудита — {label(case.get("status"))}.', ""])

        def currency_for(row):
            key = campaign_key(row)
            cfg = campaign_config.get((project, *key), {})
            return mapping(campaigns.get(key, {}).get("spend")).get("currency") or cfg.get("currency")

        account_headers = ["Кабинет"] if history is None else ["Кабинет", "Подрядчик"]

        def intervals(account):
            assignment = (history or {}).get((project, account))
            return assignment.intervals(*dates) if assignment and dates else []

        def account_cells(account):
            if history is None:
                return [account]
            assignment = history.get((project, account))
            segments = intervals(account)
            if len(segments) > 1:
                contractor = "; ".join(f"{name or '—'} ({start} — {end})" for start, end, name in segments)
            else:
                contractor = segments[0][2] if segments else None
            return [assignment.login if assignment else "—", contractor or "—"]

        currencies = {}
        for row in data:
            currencies.setdefault(currency_for(row), []).append(row)
        total_rows = []
        for currency, subset in sorted(currencies.items(), key=lambda entry: entry[0] or ""):
            cost = sum_known(subset, "cost") if currency else None
            impressions, clicks = (sum_known(subset, key) for key in ("impressions", "clicks"))
            total_rows.append([currency or "Валюта не указана", money(cost, currency), number(impressions), number(clicks),
                               pct(divide(clicks, impressions)), money(divide(cost, clicks), currency)])
        if len(total_rows) > 1:
            impressions, clicks = (sum_known(data, key) for key in ("impressions", "clicks"))
            total_rows.insert(0, ["Итого по трафику", _NO_DATA, number(impressions), number(clicks),
                                  pct(divide(clicks, impressions)), _NO_DATA])
        if total_rows:
            lines.extend(["Показатели Директа по сохранённой выборке кампаний.", "",
                          table(["Валюта", "Расходы", "Показы", "Клики", "CTR", "CPC"], total_rows), ""])

        crm_headers = ["Область CRM", "Валовые", "Квалифицированные", "Доля квалиф.", "CPL", "Стоимость квалиф."]
        lines.extend([table(crm_headers, [
            ["Все лиды продукта в CRM", *crm_cells(mapping(audit.get("quality")))],
            ["Выбранные рекламные кампании", *crm_cells(mapping(selection.get("quality")))],
        ]), ""])

        rows, detailed = [], []
        delivery_by_campaign = {campaign_key(row): row for row in data}
        report_keys = delivery_by_campaign.keys() | campaigns.keys() | goal_rows.keys()
        if history is not None:
            by_account = defaultdict(list)
            for key in sorted(report_keys):
                by_account[key[0]].append(key)
            account_rows = []
            aggregates = defaultdict(list)
            for account, keys in by_account.items():
                login, _ = account_cells(account)
                segments = intervals(account)
                for start, end, contractor in segments or [(period["date_from"], period["date_to"], None)]:
                    saved_rows = [delivery_by_campaign[key] for key in keys if key in delivery_by_campaign]
                    currencies = {currency_for(row) for row in saved_rows}
                    currency = next(iter(currencies)) if len(currencies) == 1 else None
                    full = len(segments) <= 1
                    cost = sum_known(saved_rows, "cost") if full and currency and len(saved_rows) == len(keys) else None
                    crm_rows = [campaigns.get(key, {}) for key in keys]
                    gross, qualified, trash = (sum_known(crm_rows, field) if full else None
                                                for field in ("gross_leads", "qualified_leads", "trash_leads"))
                    account_rows.append([login, contractor or "—", f"{start} — {end}", money(cost, currency),
                                         number(gross), number(qualified), number(trash)])
                    if contractor:
                        aggregates[contractor].append({"currency": currency, "cost": cost, "gross": gross,
                                                      "qualified": qualified, "trash": trash})
            if account_rows:
                lines.extend(["### Подрядчики", "", table([
                    *account_headers, "Период назначения в отчёте", "Расходы", "Валовые CRM", "Квалиф. CRM", "Мусорные CRM",
                ], account_rows), "", "Показатели относятся к сохранённой выборке кампаний. При смене подрядчика суммы "
                "требуют разбивки расходов по датам открутки и лидов по датам привлечения.", ""])
            totals = []
            for contractor, values in sorted(aggregates.items()):
                currencies = {value["currency"] for value in values}
                currency = next(iter(currencies)) if len(currencies) == 1 else None
                totals.append([contractor, money(sum_known(values, "cost") if currency else None, currency),
                               *(number(sum_known(values, name)) for name in ("gross", "qualified", "trash"))])
            if totals:
                lines.extend([table(["Итог по подрядчику", "Расходы", "Валовые CRM", "Квалиф. CRM", "Мусорные CRM"],
                                    totals), ""])
        for key in sorted(report_keys):
            row = delivery_by_campaign.get(key, {})
            cfg = campaign_config.get((project, *key), {})
            crm = campaigns.get(key, {})
            currency = currency_for(row) if row else None
            cov = mapping(crm.get("metrika_coverage")) or mapping(cfg.get("metrika_coverage"))
            goals = goal_rows[key]
            cost, impressions, clicks = (row.get(field) for field in ("cost", "impressions", "clicks"))
            rows.append([*account_cells(key[0]), key[1], money(cost, currency), number(impressions), number(clicks),
                         pct(divide(clicks, impressions)), money(divide(cost, clicks), currency),
                         "см. ниже" if any(goal.get("group") == "direct_conversions" for goal in goals) else _NO_DATA,
                         "см. ниже" if any(goal.get("group") == "deals" for goal in goals) else _NO_DATA,
                         *crm_cells(crm), label(crm.get("cost_status")), reasons(cov)])
            values = [goal_display(goals, group) for group in ("direct_conversions", "deals")]
            if values != [_NO_DATA, _NO_DATA]:
                detailed.append([*account_cells(key[0]), key[1], *values])
        if rows:
            lines.extend(["### Кампании", "", table([
                *account_headers, "Кампания", "Расходы", "Показы", "Клики", "CTR", "CPC",
                "Прямые цели", "Сделки", "Валовые CRM", "Квалиф. CRM", "Доля квалиф.",
                "CPL", "Стоимость квалиф.", "Статус CPL", "Покрытие Метрики",
            ], rows), ""])
        lines.extend(["### Прямые цели и переходы в сделки", ""])
        if detailed:
            lines.extend(["Формат значения — счётчик/цель · область: достижения.", "",
                          table([*account_headers, "Кампания", "Прямые конверсии", "Переходы в сделки"], detailed), ""])
        else:
            lines.extend([_NO_DATA, ""])

        landing_rows = []
        for finding in sorted(visits, key=lambda row: (row["domain"], row["path"], row["account"], row["campaign_id"])):
            if finding["product"] != project:
                continue
            for check in finding["evidence"]:
                landing_rows.append([finding["domain"] + finding["path"], *account_cells(finding["account"]),
                                     finding["campaign_id"], check["counter_id"], number(check.get("visit_count"))])
        if landing_rows:
            lines.extend(["### Посадочные страницы по данным контрольного прогона", "",
                          "Визиты показаны по счётчикам и кампаниям. Общий итог по странице требует проверки пересечений.", "",
                          table(["Посадочная страница", *account_headers, "Кампания", "Счётчик", "Визиты"], landing_rows), ""])

        coverage = mapping(audit.get("coverage"))
        statuses = mapping(coverage.get("ad_sources")) or mapping(case.get("sources"))
        lines.extend(["### Ограничения", "", "- " + (
            ", ".join(f"{name}: {label(status)}" for name, status in statuses.items())
            if statuses else "Отчёт по источникам отсутствует."
        ), f'- Цели Метрики — {label(goal_report.get("status") or case.get("goals"))}. '
           f'Атрибуция кампаний — {label(selection.get("attribution_status"))}.'])
        if ignored_audit:
            lines.append("- Отчёт CRM пропущен из-за несовпадения продукта или периода.")
        elif audit and any(not audit.get(key) for key in _PERIOD_KEYS):
            lines.append("- В отчёте CRM границы периода указаны не полностью.")
        if attribution.get("advertising_without_campaign") is not None:
            lines.append(f'- Рекламных лидов без подтверждённой кампании — {attribution["advertising_without_campaign"]}.')
        if audit.get("exported_at"):
            lines.append(f'- Дата опубликованного среза CRM — {audit["exported_at"]}.')
        failures = Counter(row.get("error", "причина не указана") for row in records(coverage.get("source_failures")))
        if failures:
            lines.append("- Ошибки чтения — " + ", ".join(f"{name}: {count}" for name, count in failures.items()) + ".")
        lines.append("")
    return "\n".join(lines)


def as_html(markup):
    """Render the restricted report blocks and escape every dynamic value."""
    blocks = []
    for block in markup.strip().split("\n\n"):
        lines = block.splitlines()
        if block.startswith("|"):
            def cells(row):
                return [escape(cell.strip().replace(r"\|", "|"))
                        for cell in row.strip("|").replace(r"\|", "\x00").split("|")]

            def html_row(row, tag):
                return "<tr>" + "".join(f"<{tag}>{value.replace(chr(0), '|')}</{tag}>" for value in cells(row)) + "</tr>"

            header = html_row(lines[0], "th")
            body = "".join(html_row(row, "td") for row in lines[2:])
            blocks.append(f'<div class="scroll"><table><thead>{header}</thead><tbody>{body}</tbody></table></div>')
        elif block.startswith("#"):
            level = len(block) - len(block.lstrip("#"))
            blocks.append(f"<h{level}>{escape(block[level:].strip())}</h{level}>")
        elif block.startswith("- "):
            blocks.append("<ul>" + "".join(f"<li>{escape(line[2:])}</li>" for line in lines) + "</ul>")
        else:
            blocks.append("<p>" + escape(block.replace("**", "").replace("\n", " ")) + "</p>")
    html = "\n".join(blocks)
    return f"""<!doctype html>
<html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Контрольный отчёт по рекламе</title>
<style>
body {{margin: 2rem auto; padding: 0 1.25rem 3rem; max-width: 100rem; font: 16px/1.5 system-ui; color: #172533}}
h2 {{margin-top: 2.5rem; border-top: 1px solid #d5dfe6; padding-top: 1rem}}
h3 {{margin-top: 1.75rem}}
.scroll {{overflow-x: auto}}
table {{border-collapse: collapse; width: 100%; font-size: .88rem; font-variant-numeric: tabular-nums}}
th, td {{padding: .5rem; text-align: left; vertical-align: top; border: 1px solid #d5dfe6}}
th {{background: #e9f1f6}}
tr:nth-child(even) td {{background: #f7fafb}}
td {{overflow-wrap: anywhere}}
@media print {{body {{margin: 0}} tr {{break-inside: avoid}}}}
</style>
<body>{html}</body></html>"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--contractors", type=Path, help="Закрытый JSON-файл назначений подрядчиков")
    args = parser.parse_args()
    directory = args.directory
    try:
        private_dir(directory)
        files = ("summary.json", "delivery.json", "crm-config.json")
        absent, inputs = [], {}
        for name in files:
            try:
                inputs[name] = mapping(_state_json(directory / name))
            except FileNotFoundError:
                inputs[name] = {}
                absent.append(name)
        audits = {path.stem.removeprefix("audit-"): mapping(_state_json(path))
                  for path in sorted(directory.glob("audit-*.json"))}
        history = parse_history(_state_json(args.contractors)) if args.contractors else None
        visits = ()
        if history is not None:
            try:
                saved_visits = _state_json(directory / "metrika-visits.json")
            except FileNotFoundError:
                absent.append("metrika-visits.json")
            else:
                expected_period = saved_period(inputs["summary.json"] or inputs["delivery.json"])
                if saved_period(saved_visits) != expected_period:
                    raise CRMError("Период сохранённых визитов Метрики отличается от периода отчёта.")
                visits = records(saved_visits.get("findings"))
        report = as_html(render(*(inputs[name] for name in files), audits, missing_files=absent,
                                history=history, visits=visits))
        output = directory / "report-ru.html"
        fd, draft = tempfile.mkstemp(prefix=".report-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(report + "\n")
            os.replace(draft, output)
        finally:
            Path(draft).unlink(missing_ok=True)
        print(f"Закрытый отчёт: {output}")
    except CRMError as exc:
        sys.exit(str(exc))
    except KeyError as exc:
        sys.exit(f"Отчёт не сформирован. Не удалось прочитать поле {exc}.")
    except (OSError, ValueError, TypeError) as exc:
        sys.exit(f"Отчёт не сформирован ({type(exc).__name__}). Проверьте сохранённые файлы.")


if __name__ == "__main__":
    main()
