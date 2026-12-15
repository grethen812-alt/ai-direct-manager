"""Render a private monthly audit from saved artifacts, without API calls."""

import argparse
import os
import sys
import tempfile
from collections import Counter, defaultdict
from decimal import Decimal
from html import escape
from pathlib import Path

from crm_control_resume import private_dir
from crm_leads import CRMError
from crm_metrika_discover import _state_json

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


def number(value):
    return "—" if value is None else str(value)


def decimal(value):
    return f"{Decimal(str(value)):.2f}".replace(".", ",")


def divide(a, b):
    return None if a is None or not b else Decimal(str(a)) / Decimal(str(b))


def pct(value):
    return "—" if value is None else decimal(Decimal(str(value)) * 100) + "%"


def money(value, currency=None):
    if value is None:
        return "—"
    return decimal(value) + (" " + currency if currency else " (валюта не указана)")


def crm_cells(item):
    observed = item.get("confirmed_leads_observed") or {}

    def lead(name):
        value = item.get(name)
        return ("≥" + str(observed[name])) if value is None and observed.get(name) is not None else number(value)

    confirmed_price = item.get("cost_status") == "computed"
    return [
        lead("gross_leads"), lead("qualified_leads"), pct(item.get("qualified_share")),
        decimal(item["gross_cpl"]) if confirmed_price and item.get("gross_cpl") is not None else "—",
        decimal(item["qualified_cpl"]) if confirmed_price and item.get("qualified_cpl") is not None else "—",
    ]


def campaign_key(row):
    return row["account"], str(row["campaign_id"])


def label(value):
    return _LABELS.get(value, value or "—")


def reasons(coverage):
    if not coverage:
        return "нет сведений о покрытии"
    reason_text = [f"{label(key)} ({count})" for key, count in sorted(coverage.get("reasons", {}).items())]
    return "; ".join([label(coverage.get("status")), *reason_text])


def goal_display(goals, group):
    if not any(row["group"] == group for row in goals):
        return "—"
    return "; ".join(
        f'{row["counter_id"]}/{row["goal_id"]} · {row.get("scope", "—")}: '
        + (number(row.get("reaches")) if row.get("status") == "available" else "—")
        + (" (часть периода)" if row.get("period_partial") else "")
        for row in goals if row["group"] == group
    )


def render(summary, delivery, config, audits):
    period = summary["period"]
    if {key: delivery[key] for key in ("date_from", "date_to")} != period:
        raise CRMError("Периоды сводки и отчёта Директа расходятся.")
    groups, campaign_config = defaultdict(list), {}
    for item in config["campaigns"]:
        campaign_config[item["project"], *campaign_key(item)] = item
    for row in delivery["campaigns"]:
        groups[row["product"]].append(row)

    lines = ["# Контрольный отчёт по рекламе", "",
             f'**Период** {period["date_from"]} — {period["date_to"]} включительно, {summary["timezone"]}.', "",
             f'**Кампаний с показами** {len(delivery["campaigns"])}.', "",
             "— означает, что показатель не подтверждён. ≥ показывает нижнюю границу по связанным лидам.",
             "Достижения целей Метрики даны раздельно по счётчику, цели и области. "
             "CRM определяет число и квалификацию лидов.", ""]
    overall = summary.get("metrika_coverage", {})
    if overall:
        lines.extend(["Покрытие Метрики по кампаниям — "
                      + ", ".join(f"{label(key)}: {value}" for key, value in overall.items()) + ".", ""])
    failed = {key: count for key, count in summary.get("failed_batches", {}).items() if count}
    if failed:
        lines.extend(["Незавершённые пачки — " + ", ".join(f"{key}: {value}" for key, value in failed.items()) + ".", ""])

    for project in sorted(set(groups) | summary["cases"].keys()):
        data = sorted(groups[project], key=campaign_key)
        case = summary["cases"].get(project, {})
        audit = audits.get(project, {}) if case.get("status") in {"produced", "partial"} else {}
        if audit and (audit.get("project") != project or any(audit.get(k) != v for k, v in period.items())):
            raise CRMError("Один из отчётов CRM относится к другому продукту или периоду.")
        attribution = audit.get("attribution", {})
        campaigns = {campaign_key(row): row for row in attribution.get("campaigns", [])}
        selection = attribution.get("campaign_selection", {})
        goal_report = audit.get("metrika_goals", {})
        goal_rows = defaultdict(list)
        for goal in goal_report.get("goals", []):
            goal_rows[campaign_key(goal)].append(goal)

        lines.extend([f"## {_PRODUCTS.get(project, project)}", "",
                      f'Кампаний с показами в сохранённой выборке — {len(data)}. '
                      f'Состояние аудита — {label(case.get("status"))}.', ""])
        currencies = {}
        for row in data:
            key = campaign_key(row)
            cfg = campaign_config.get((project, *key), {})
            currency = (campaigns.get(key, {}).get("spend") or {}).get("currency") or cfg.get("currency")
            currencies.setdefault(currency, []).append(row)
        total_rows = []
        for currency, subset in sorted(currencies.items(), key=lambda entry: entry[0] or ""):
            cost = sum(Decimal(row["cost"]) for row in subset) if currency else None
            impressions = sum(row["impressions"] for row in subset)
            clicks = sum(row["clicks"] for row in subset)
            total_rows.append([currency or "Валюта не указана", money(cost, currency), impressions, clicks,
                               pct(divide(clicks, impressions)), money(divide(cost, clicks), currency)])
        if len(total_rows) > 1:
            impressions = sum(row["impressions"] for row in data)
            clicks = sum(row["clicks"] for row in data)
            total_rows.insert(0, ["Итого по трафику", "—", impressions, clicks, pct(divide(clicks, impressions)), "—"])
        if total_rows:
            lines.extend(["Показатели Директа по сохранённой выборке кампаний.", "", table(["Валюта", "Расходы", "Показы", "Клики", "CTR", "CPC"], total_rows), ""])

        crm_headers = ["Область CRM", "Валовые", "Квалифицированные", "Доля квалиф.", "CPL", "Стоимость квалиф."]
        lines.extend([table(crm_headers, [
            ["Все лиды продукта в CRM", *crm_cells(audit.get("quality") or {})],
            ["Выбранные рекламные кампании", *crm_cells(selection.get("quality") or {})],
        ]), ""])

        rows = []
        for row in data:
            key = campaign_key(row)
            cfg = campaign_config.get((project, *key), {})
            crm = campaigns.get(key, {})
            currency = (crm.get("spend") or {}).get("currency") or cfg.get("currency")
            cov = crm.get("metrika_coverage") or cfg.get("metrika_coverage")
            goals = goal_rows[key]
            rows.append([*key, money(row["cost"], currency), row["impressions"], row["clicks"],
                         pct(divide(row["clicks"], row["impressions"])),
                         money(divide(row["cost"], row["clicks"]), currency),
                         "см. ниже" if any(goal["group"] == "direct_conversions" for goal in goals) else "—",
                         "см. ниже" if any(goal["group"] == "deals" for goal in goals) else "—",
                         *crm_cells(crm), label(crm.get("cost_status")), reasons(cov)])
        if rows:
            lines.extend(["### Кампании", "", table([
                "Кабинет", "Кампания", "Расходы", "Показы", "Клики", "CTR", "CPC",
                "Прямые цели", "Сделки", "Валовые CRM", "Квалиф. CRM", "Доля квалиф.",
                "CPL", "Стоимость квалиф.", "Статус CPL", "Покрытие Метрики",
            ], rows), ""])
        detailed = []
        for row in data:
            key = campaign_key(row)
            goals = goal_rows[key]
            values = [goal_display(goals, group) for group in ("direct_conversions", "deals")]
            if values != ["—", "—"]:
                detailed.append([*key, *values])
        lines.extend(["### Прямые цели и переходы в сделки", ""])
        if detailed:
            lines.extend(["Формат значения — счётчик/цель · область: достижения.", "",
                          table(["Кабинет", "Кампания", "Прямые конверсии", "Переходы в сделки"], detailed), ""])
        else:
            lines.extend(["В сохранённых результатах нет раздельных показателей этих групп.", ""])

        coverage = audit.get("coverage", {})
        statuses = coverage.get("ad_sources") or case.get("sources") or {}
        lines.extend(["### Ограничения", "", "- " + (
            ", ".join(f"{name}: {label(status)}" for name, status in statuses.items())
            if statuses else "Отчёт по источникам отсутствует."
        ), f'- Цели Метрики — {label(goal_report.get("status") or case.get("goals"))}. '
           f'Атрибуция кампаний — {label(selection.get("attribution_status"))}.'])
        if attribution.get("advertising_without_campaign") is not None:
            lines.append(f'- Рекламных лидов без подтверждённой кампании — {attribution["advertising_without_campaign"]}.')
        if audit.get("exported_at"):
            lines.append(f'- Дата опубликованного среза CRM — {audit["exported_at"]}.')
        if coverage.get("source_failures"):
            failures = Counter(row["error"] for row in coverage["source_failures"])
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
    args = parser.parse_args()
    directory = args.directory
    try:
        private_dir(directory)
        summary, delivery, config = (_state_json(directory / name) for name in
                                     ("summary.json", "delivery.json", "crm-config.json"))
        audits = {}
        for project in sorted(summary["cases"]):
            if not project.replace("-", "").replace("_", "").isalnum():
                raise CRMError("В сводке найден некорректный код продукта.")
            path = directory / f"audit-{project}.json"
            if path.exists() or path.is_symlink():
                audits[project] = _state_json(path)
        report = as_html(render(summary, delivery, config, audits))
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
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Отчёт не сформирован ({type(exc).__name__}). Проверьте сохранённые файлы.")


if __name__ == "__main__":
    main()
