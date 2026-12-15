"""Inspect a saved monthly audit and its published CRM checkpoint without networking."""

import argparse
import asyncio
import json
import re
from collections import Counter
from pathlib import Path

from crm_audit_periods import month_period
from crm_control_resume import Checkpoint, private_dir
from crm_leads import CRMError, stage_key, validate_config
from crm_metrika_discover import _save_json, _state_json
from crm_month_report import numeric
from crm_sheets import Settings, read_crm_snapshot


def stage_review(leads, config, period):
    """Count each exact unknown value or conflicting combination once per valid CRM ID."""
    stages = config["stages"]
    archived = set(config["archived_stages"])
    unknown, conflicts = Counter(), Counter()
    for lead_id, variants in leads.items():
        if lead_id.startswith("\x00") or not any(period.start <= day <= period.end for _, day, _, _ in variants):
            continue
        observed = {row[3] for _, _, _, row in variants}
        if len(observed) > 1:
            conflicts[tuple(sorted(observed))] += 1
        else:
            stage = next(iter(observed))
            key = stage_key(config, stage)
            if key not in stages and key not in archived:
                unknown[stage] += 1
    return {
        "unknown": [{"stage": stage, "lead_count": count} for stage, count in sorted(unknown.items())],
        "conflicts": [{"stages": list(values), "lead_count": count} for values, count in sorted(conflicts.items())],
    }


def read_month_file(path, period, *, nested=False):
    data = _state_json(path)
    dates = data["period"] if nested else data
    if any(dates[key] != value for key, value in period.as_dict().items()):
        raise CRMError("Сохранённые файлы относятся к разным периодам.")
    return data


def inventory(directory, period, profile_config):
    report = {"period": period.as_dict(), "missing_files": []}

    def optional(name, reader):
        try:
            return reader(directory / name)
        except FileNotFoundError:
            report["missing_files"].append(name)
            return {}

    summary = optional("summary.json", lambda path: read_month_file(path, period, nested=True))
    delivery = optional("delivery.json", lambda path: read_month_file(path, period, nested=True))
    visits = optional("metrika-visits.json", lambda path: read_month_file(path, period))
    cfg = optional("crm-config.json", _state_json) or profile_config
    currencies = {(item["project"], item["account"], str(item["campaign_id"])): item.get("currency")
                  for item in cfg["campaigns"]}
    rows = delivery.get("campaigns")
    findings = visits.get("findings")
    report["failed_batches"] = summary.get("failed_batches")
    report["delivery_gaps"] = [] if rows is not None else None
    for row in rows or ():
        key = (row["product"], row["account"], str(row["campaign_id"]))
        missing = [field for field in ("cost", "impressions", "clicks") if numeric(row.get(field)) is None]
        if not currencies.get(key):
            missing.append("currency")
        if missing:
            report["delivery_gaps"].append({"product": key[0], "account": key[1], "campaign_id": key[2],
                                            "fields": missing})
    report["metrika_coverage"] = summary.get("metrika_coverage")
    report["metrika_visit_statuses"] = (
        dict(Counter(check["visit_reason"] for row in findings for check in row["evidence"]))
        if findings is not None else None
    )
    report["products"] = products = {}
    for product in sorted(set(profile_config["projects"].values())):
        case_status = summary.get("cases", {}).get(product, {}).get("status")
        path = directory / f"audit-{product}.json"
        audit = {} if case_status == "no_confirmed_impressions" else optional(
            path.name, lambda path: read_month_file(path, period),
        )
        if audit and audit["project"] != product:
            raise CRMError("Файл отчёта CRM относится к другому продукту.")
        selected = [row for row in rows if row["product"] == product] if rows is not None else None
        goals = audit.get("metrika_goals")
        products[product] = {
            "saved_delivery_campaigns": len(selected) if selected is not None else None,
            "delivery_missing_fields": {
                field: sum(numeric(row.get(field)) is None for row in selected)
                for field in ("cost", "impressions", "clicks")
            } if selected is not None else None,
            "delivery_without_currency": sum(
                not currencies.get((product, row["account"], str(row["campaign_id"]))) for row in selected
            ) if selected is not None else None,
            "saved_crm_quality": bool(audit.get("quality")),
            "saved_attribution_sources": (audit.get("coverage") or {}).get("ad_sources"),
            "goal_statuses": (dict(Counter(row["status"] for row in goals.get("goals", [])))
                              if goals is not None else None),
            "case_status": case_status,
        }
    return report


async def run(directory, period, source_directory, source_version=None):
    # The original profile configuration is part of the CRM checkpoint key.
    # The month's compiled routes are a different configuration and key.
    private_dir(directory)
    private_dir(directory.parent)
    original = validate_config(_state_json(directory.parent / "crm-config.json"))
    # Match the saved control launch, which excludes Roistat from this run.
    settings = Settings({**original, "roistat_projects": {}}, "", "", "", "",
                        source_dictionary_dir=source_directory)
    config, revision, _ = settings.source_configuration(source_version)
    result = inventory(directory, period, original)
    checkpoint = Checkpoint(directory, ["crm", config, revision])
    try:
        manifest, leads = await read_crm_snapshot(
            settings, config, period.start, period.end, checkpoint=checkpoint, cache_only=True,
        )
    except CRMError as exc:
        result["crm_checkpoint"] = {"status": "unavailable", "reason": str(exc)}
    else:
        review = stage_review(leads, config, period)
        _save_json(directory / "crm-stage-review.json", {
            "period": period.as_dict(), "snapshot_id": manifest[0]["snapshot_id"], **review,
        })
        result["crm_checkpoint"] = {
            "status": "available",
            "unknown_stage_values": len(review["unknown"]),
            "conflicting_stage_combinations": len(review["conflicts"]),
        }
    _save_json(directory / "report-inventory.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--month", required=True, metavar="YYYY-MM")
    parser.add_argument("--source-directory", type=Path)
    parser.add_argument("--source-version")
    args = parser.parse_args()
    try:
        if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", args.month):
            raise CRMError("Укажите календарный месяц в формате ГГГГ-ММ.")
        period = month_period(*map(int, args.month.split("-")))
        result = asyncio.run(run(args.directory, period, args.source_directory, args.source_version))
    except CRMError as exc:
        parser.exit(1, f"Инвентаризация: {exc}\n")
    except (OSError, KeyError, TypeError, ValueError, RecursionError) as exc:
        parser.exit(1, f"Инвентаризация: ошибка входного файла ({type(exc).__name__}).\n")
    print(json.dumps({key: value for key, value in result.items() if key != "delivery_gaps"},
                     ensure_ascii=False, indent=2))
    if result["crm_checkpoint"]["status"] != "available" or result["missing_files"]:
        parser.exit(1)


if __name__ == "__main__":
    main()
