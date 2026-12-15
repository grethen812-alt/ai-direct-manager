"""Recount CRM classifications from a published monthly checkpoint, offline."""

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from pathlib import Path

from crm_ad_sources import AdSources
from crm_audit_periods import month_period
from crm_control_resume import Checkpoint, private_dir
from crm_leads import CRMError, lead_report, trash_categories, validate_config
from crm_metrika_discover import _save_json, _state_json
from crm_month_inventory import stage_review
from crm_sheets import Settings, read_crm_snapshot
from crm_stage_rules import activate, apply_rules, publish_version, read_rules, rules_from_config


def approved_update(config, observed, approvals, expected):
    rules = rules_from_config(config, "stages-v1")
    updated = {**rules, "version": "stages-v2", "parent": rules["version"], "stages": dict(rules["stages"]),
               "categories": dict(rules["categories"])}
    remaining = {row["stage"]: row["lead_count"] for row in observed["unknown"]}
    counts = {"total": sum(remaining.values()), "trash": 0, "non_trash": 0,
              "unclassified": None, "conflicts": sum(row["lead_count"] for row in observed["conflicts"])}
    for item in approvals:
        label, category = item["stage"], item["category"]
        matches = [stage for stage in remaining if stage.strip() == label or (
            stage.strip().startswith(label) and stage.strip()[len(label):].lstrip().startswith("/")
        )]
        if len(matches) != 1:
            raise CRMError("Однозначное совпадение с точной строкой из проверки стадий отсутствует.")
        stage = matches[0]
        if category is None:
            category = config["trash_category"]
            if category not in trash_categories(config):
                raise CRMError("Исходная мусорная категория не подтверждена.")
        else:
            if category in updated["categories"]:
                raise CRMError("Идентификатор новой категории уже существует.")
            updated["categories"][category] = {"label": label, "trash": False}
        updated["stages"][stage] = category
        count = remaining.pop(stage)
        counts["trash" if item["category"] is None else "non_trash"] += count
    counts["unclassified"] = sum(remaining.values())
    if counts != expected or remaining:
        raise CRMError("Результат классификации расходится с согласованной контрольной выборкой.")
    return rules, updated, counts


async def recount(directory, source_directory, source_version, rules_directory, period, *, approved=None, version=None):
    private_dir(directory)
    private_dir(directory.parent)
    original = validate_config(_state_json(directory.parent / "crm-config.json"))
    settings = Settings({**original, "roistat_projects": {}}, "", "", "", "",
                        source_dictionary_dir=source_directory)
    config, revision, _ = settings.source_configuration(source_version)
    checkpoint = Checkpoint(directory, ["crm", config, revision])
    manifest, leads = await read_crm_snapshot(
        settings, config, period.start, period.end, checkpoint=checkpoint, cache_only=True,
    )
    before = stage_review(leads, config, period)
    if approved is not None:
        saved = _state_json(directory / "crm-stage-review.json")
        if saved["snapshot_id"] != manifest[0]["snapshot_id"] or saved["period"] != period.as_dict():
            raise CRMError("Контрольный список стадий относится к другому срезу или периоду.")
        def old_review_counts(rows):
            counts = Counter()
            for row in rows:
                counts[row["stage"].strip()] += row["lead_count"]
            return counts

        if (old_review_counts(saved["unknown"]) != old_review_counts(before["unknown"])
                or saved["conflicts"] != before["conflicts"]):
            raise CRMError("Список стадий изменился. Обновите офлайн-инвентаризацию и проверьте точные значения.")
        base, rules, control = approved_update(config, before, approved["approvals"], approved["expected"])
    else:
        private_dir(rules_directory)
        rules, _ = read_rules(rules_directory, version, use_active=True)
        control = None
    effective = apply_rules(config, rules)
    after = stage_review(leads, effective, period)
    if approved is not None and (after["unknown"] or after["conflicts"]):
        raise CRMError("После пересчёта остались неклассифицированные или конфликтующие стадии.")

    results = {}
    for project in sorted(set(config["projects"].values())):
        report = lead_report(effective, manifest, leads, AdSources(), "0" * 64, project=project, **period.as_dict())
        results[project] = {key: report[key] for key in ("quality", "distribution")}
    if approved is not None:
        publish_version(rules_directory, config, base)
        publish_version(rules_directory, config, rules)
    _, revision = read_rules(rules_directory, rules["version"])
    output = {"period": period.as_dict(), "stage_dictionary": revision, "control": control,
              "unknown_leads": sum(row["lead_count"] for row in after["unknown"]),
              "conflicting_leads": sum(row["lead_count"] for row in after["conflicts"]),
              "products": results}
    _save_json(directory / f'crm-stage-recount-{rules["version"]}.json', output)
    _save_json(directory / f'crm-stage-review-{rules["version"]}.json', {
        "period": period.as_dict(), "snapshot_id": manifest[0]["snapshot_id"], **after,
    })
    if approved is not None:
        activate(rules_directory, rules["version"])
    return {key: value for key, value in output.items() if key != "products"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--source-directory", required=True, type=Path)
    parser.add_argument("--source-version")
    parser.add_argument("--rules-directory", required=True, type=Path)
    parser.add_argument("--month", required=True)
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--version")
    choice.add_argument("--verify-approvals", action="store_true", help="Read the approved mappings from stdin")
    args = parser.parse_args()
    try:
        if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", args.month):
            raise ValueError
        period = month_period(*map(int, args.month.split("-")))
        result = asyncio.run(recount(args.directory, args.source_directory, args.source_version,
                                     args.rules_directory, period,
                                     approved=json.load(sys.stdin) if args.verify_approvals else None,
                                     version=args.version))
    except CRMError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, KeyError, TypeError, ValueError, RecursionError) as exc:
        parser.exit(1, f"Пересчёт остановлен ({type(exc).__name__}).\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
