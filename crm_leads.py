"""Validation and aggregate calculations for a prepared CRM export."""

import re
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jsonschema import Draft202012Validator

LEADS = (
    "ID лида", "дата создания", "проект", "стадия", "источник",
    "дополнительно об источнике", "roistat", "metrika_client_id",
    "UTM Source", "UTM Medium", "UTM Campaign", "UTM Content", "UTM Term",
)
LINKS = (
    "lead_id", "method", "account", "campaign_id", "ad_id", "proof_id",
    "roistat", "metrika_client_id", "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term",
)
MANIFEST = (
    "snapshot_id", "schema_version", "state", "exported_at", "timezone",
    "date_from", "date_to", "dictionary_version", "lead_rows", "link_rows",
)
CHANNELS = ("advertising", "non_advertising", "unknown")
ATTRIBUTION = ("matched", "ambiguous", "unmatched", "no_evidence")
PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
DIRECT_ID = re.compile(r"[1-9][0-9]{0,18}")
DECIMAL = re.compile(r"[0-9]{1,20}")
MAX_ROWS = 50_000


class CRMError(ValueError):
    """Fixed errors safe to return through MCP."""


_FORMAT = "CRM-выгрузка не соответствует согласованной схеме."
_INCOMPLETE = "CRM-срез неполный, изменился или не опубликован."
_SCOPE = "Запрос выходит за пределы разрешённого проекта или периода."


def _object(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _array(items, *, minimum=0):
    return {"type": "array", "items": items, "minItems": minimum, "uniqueItems": True}


def _mapping(values):
    return {"type": "object", "additionalProperties": values}


_TEXT = {"type": "string", "minLength": 1, "maxLength": 128}
_ALIAS = {**_TEXT, "pattern": r"^[a-z][a-z0-9_-]{0,63}\Z"}
_ID = {**_TEXT, "pattern": r"^[1-9][0-9]{0,18}\Z"}
_CONFIG_SCHEMA = _object(
    spreadsheet_id={**_TEXT, "pattern": r"^[A-Za-z0-9_-]+\Z"},
    dictionary_version=_ALIAS,
    projects={**_mapping(_ALIAS), "minProperties": 1},
    categories={**_array(_ALIAS, minimum=8), "maxItems": 8},
    stages={**_mapping(_ALIAS), "minProperties": 2},
    archived_stages=_array(_TEXT),
    qualified_stages={**_array(_TEXT, minimum=2), "maxItems": 2},
    test_category=_ALIAS,
    trash_category=_ALIAS,
    source_rules=_array(_object(
        source=_TEXT, detail={"type": "string", "maxLength": 128},
        channel={"enum": list(CHANNELS[:2])},
    )),
    campaigns=_array(_object(project=_ALIAS, account=_ALIAS, campaign_id=_ID, ad_ids=_array(_ID))),
)
_CONFIG_SCHEMA["properties"]["spend"] = _array(_object(
    project=_ALIAS, account=_ALIAS, campaign_id=_ID, date_from=_TEXT, date_to=_TEXT,
    amount={"type": "string", "pattern": r"^[0-9]{1,14}(?:\.[0-9]{1,2})?\Z"},
    currency={"type": "string", "pattern": r"^[A-Z]{3}\Z"},
    vat={"enum": ["included", "excluded"]},
))
_CONFIG = Draft202012Validator(_CONFIG_SCHEMA)


def validate_config(config):
    if not _CONFIG.is_valid(config):
        raise CRMError(_FORMAT)
    categories = set(config["categories"])
    stages = config["stages"]
    disqualifying = {config["test_category"], config["trash_category"]}
    if (
        len(disqualifying) != 2 or not (disqualifying | set(stages.values())) <= categories
        or stages.keys() & set(config["archived_stages"])
        or any(stage not in stages or stages[stage] in disqualifying for stage in config["qualified_stages"])
        or len(config["projects"]) != len(set(config["projects"].values()))
    ):
        raise CRMError(_FORMAT)
    rules = {(rule["source"], rule["detail"]) for rule in config["source_rules"]}
    campaigns = {(item["project"], item["account"], item["campaign_id"]) for item in config["campaigns"]}
    if (
        len(rules) != len(config["source_rules"]) or len(campaigns) != len(config["campaigns"])
        or any(project not in config["projects"].values() for project, _, _ in campaigns)
    ):
        raise CRMError(_FORMAT)
    spend_keys = set()
    for spend in config.get("spend", []):
        target = (spend["project"], spend["account"], spend["campaign_id"])
        start, end = _day(spend["date_from"]), _day(spend["date_to"])
        key = (*target, start, end)
        if target not in campaigns or start > end or key in spend_keys:
            raise CRMError(_FORMAT)
        spend_keys.add(key)
    return config


def _day(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise CRMError(_FORMAT)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise CRMError(_FORMAT) from None


def _datetime(value):
    try:
        return datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        raise CRMError(_FORMAT) from None


def parse_manifest(table, dictionary_version):
    if len(table) != len(MANIFEST) or any(
        not isinstance(row, list) or len(row) != 2 or any(type(cell) is not str for cell in row) for row in table
    ):
        raise CRMError(_FORMAT)
    manifest = dict(table)
    if set(manifest) != set(MANIFEST) or not PART.fullmatch(manifest["snapshot_id"]):
        raise CRMError(_FORMAT)
    if manifest["state"] != "published":
        raise CRMError(_INCOMPLETE)
    if manifest["schema_version"] != "1" or manifest["dictionary_version"] != dictionary_version:
        raise CRMError(_FORMAT)
    try:
        zone = ZoneInfo(manifest["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise CRMError(_FORMAT) from None
    exported_at = _datetime(manifest["exported_at"])
    period = (_day(manifest["date_from"]), _day(manifest["date_to"]))
    if exported_at.tzinfo is None or not period[0] <= period[1] <= exported_at.astimezone(zone).date():
        raise CRMError(_FORMAT)
    counts = []
    for field in ("lead_rows", "link_rows"):
        value = manifest[field]
        if not re.fullmatch(r"[0-9]{1,5}", value) or int(value) > MAX_ROWS:
            raise CRMError(_FORMAT)
        counts.append(int(value))
    return manifest, period, zone, exported_at, *counts


def _row(raw, columns):
    if not isinstance(raw, list) or len(raw) > len(columns):
        raise CRMError(_FORMAT)
    padded = [*raw, *[""] * (len(columns) - len(raw))]
    if any(type(value) is not str or len(value) > 512 or value.lstrip().startswith("=") for value in padded):
        raise CRMError(_FORMAT)
    return tuple(value.strip() for value in padded)


def check_header(header, columns):
    if tuple(value.casefold() for value in _row(header, columns)) != tuple(value.casefold() for value in columns):
        raise CRMError(_FORMAT)


def _parsed_leads(raw_leads, projects, source_rules, zone, period):
    grouped = defaultdict(set)
    for row in raw_leads:
        lead_id, created, project, _, source, detail, _, client_id, *_ = row
        if not PART.fullmatch(lead_id) or project not in projects or (client_id and not DECIMAL.fullmatch(client_id)):
            raise CRMError(_FORMAT)
        if "T" not in created and " " not in created:
            day = _day(created)
        else:
            timestamp = _datetime(created)
            day = timestamp.astimezone(zone).date() if timestamp.tzinfo is not None else timestamp.date()
        if not period[0] <= day <= period[1]:
            raise CRMError(_SCOPE)
        alias = projects[project]
        channel = source_rules.get((source, detail), source_rules.get((source, ""), "unknown"))
        grouped[lead_id].add((alias, day, channel, row))
    return grouped


def _confirmed_links(raw_links, leads, campaigns):
    by_lead = defaultdict(set)
    methods = defaultdict(set)
    for row in raw_links:
        lead_id, method, account, campaign, ad, proof, roistat, client, *utm = row
        candidates = leads.get(lead_id, ())
        if not candidates or not PART.fullmatch(proof) or method not in {"utm", "client_id", "roistat"}:
            raise CRMError(_FORMAT)
        if len(candidates) != 1:
            continue
        project, _, _, lead = next(iter(candidates))
        ads = campaigns.get((project, account, campaign))
        if ads is None or (ad and ad not in ads):
            raise CRMError(_SCOPE)
        expected = {
            "utm": all(utm[:3]) and (not ad or bool(utm[3])) and tuple(utm) == lead[8:],
            "client_id": client and client == lead[7],
            "roistat": roistat and roistat == lead[6],
        }
        if not expected[method]:
            raise CRMError(_FORMAT)
        by_lead[lead_id].add((account, campaign, ad))
        methods[lead_id].add(method)
    return by_lead, methods


def _match(channel, lead, evidence):
    if evidence and channel == "non_advertising":
        return channel, "ambiguous", None
    if evidence:
        channel = "advertising"
        campaigns = {(account, campaign) for account, campaign, _ in evidence}
        if len(campaigns) != 1:
            return channel, "ambiguous", None
        account, campaign = next(iter(campaigns))
        ads = {ad for _, _, ad in evidence if ad}
        if len(ads) > 1:
            return channel, "ambiguous", (account, campaign, None)
        return channel, "matched", (account, campaign, next(iter(ads), None))
    has_signal = any(lead[6:])
    return channel, "unmatched" if has_signal else "no_evidence", None


def _metrics(counts, *, partial=False, gross_uncertain=False):
    gross = None if gross_uncertain else counts["gross_leads"]
    qualified = None if partial else counts["qualified_leads"]
    trash = None if partial else counts["trash_leads"]
    return {
        "gross_leads": gross, "qualified_leads": qualified, "trash_leads": trash,
        "qualified_share": qualified / gross if gross and qualified is not None else None,
        "trash_share": trash / gross if gross and trash is not None else None,
        "gross_cpl": None, "qualified_cpl": None,
    }


def _increment(counts, category, stage, config):
    if category == config["test_category"]:
        return
    counts["gross_leads"] += 1
    counts["qualified_leads"] += stage in config["qualified_stages"]
    counts["trash_leads"] += category == config["trash_category"]


def lead_report(config, manifest_data, rows, links, *, project, date_from, date_to):
    manifest, period, zone, exported_at, _, _ = manifest_data
    start, end = _day(date_from), _day(date_to)
    if project not in config["projects"].values() or not period[0] <= start <= end <= period[1]:
        raise CRMError(_SCOPE)
    rules = {(rule["source"], rule["detail"]): rule["channel"] for rule in config["source_rules"]}
    campaigns = {(item["project"], item["account"], item["campaign_id"]): set(item["ad_ids"]) for item in config["campaigns"]}
    leads = _parsed_leads((_row(row, LEADS) for row in rows), config["projects"], rules, zone, period)
    evidence, methods = _confirmed_links((_row(row, LINKS) for row in links), leads, campaigns)

    totals = Counter()
    channel_counts = {channel: Counter() for channel in CHANNELS}
    campaign_counts = defaultdict(Counter)
    ad_counts = defaultdict(Counter)
    match_counts = Counter()
    matched_methods = Counter()
    distribution = Counter({category: 0 for category in config["categories"]})
    unclassified = Counter()
    stage_conflicts = 0
    gross_uncertain = False
    campaign_residual = 0
    nonpaid_link_conflicts = 0
    for lead_id, variants in leads.items():
        relevant = [(alias, day, channel, row) for alias, day, channel, row in variants if alias == project and start <= day <= end]
        if not relevant:
            continue
        if len(variants) != 1:
            stage_conflicts += 1
            same_membership = len(relevant) == len(variants)
            tests = {config["stages"].get(row[3]) == config["test_category"] for _, _, _, row in variants}
            if same_membership and tests == {False}:
                totals["gross_leads"] += 1
            elif not same_membership or len(tests) > 1:
                gross_uncertain = True
            continue
        _, _, source_channel, row = relevant[0]
        stage = row[3]
        category = config["stages"].get(stage)
        if category is not None:
            distribution[category] += 1
        else:
            unclassified["archived" if stage in config["archived_stages"] else "unknown"] += 1
        if category == config["test_category"]:
            continue
        channel, match, target = _match(source_channel, row, evidence.get(lead_id))
        if source_channel == "non_advertising" and match == "ambiguous":
            nonpaid_link_conflicts += 1
        _increment(totals, category, stage, config)
        _increment(channel_counts[channel], category, stage, config)
        match_counts[match] += 1
        if channel == "advertising" and target is None:
            campaign_residual += 1
        if target is not None:
            matched_methods.update(methods[lead_id])
            account, campaign, ad = target
            _increment(campaign_counts[account, campaign], category, stage, config)
            if ad is not None:
                _increment(ad_counts[account, campaign, ad], category, stage, config)
    spend_by_campaign = {
        (item["account"], item["campaign_id"]): item
        for item in config.get("spend", [])
        if (item["project"], item["date_from"], item["date_to"]) == (project, date_from, date_to)
    }
    complete_attribution = not (
        stage_conflicts or campaign_residual or nonpaid_link_conflicts or channel_counts["unknown"]["gross_leads"]
    )
    aggregated = []
    for account, campaign in sorted(campaign_counts.keys() | spend_by_campaign.keys()):
        counts = campaign_counts[account, campaign]
        metrics = _metrics(counts)
        spend = spend_by_campaign.get((account, campaign))
        cost_status = "missing_data"
        if spend is not None:
            cost_status = "incomplete_attribution"
            if complete_attribution:
                cost_status = "computed"
                for key, denominator in (
                    ("gross_cpl", counts["gross_leads"]), ("qualified_cpl", counts["qualified_leads"]),
                ):
                    if denominator:
                        metrics[key] = str((Decimal(spend["amount"]) / denominator).quantize(Decimal("0.01")))
                if not counts["gross_leads"]:
                    cost_status = "zero_denominator"
        ads = [
            {"ad_id": ad, **_metrics(ad_values)}
            for (ad_account, ad_campaign, ad), ad_values in sorted(ad_counts.items())
            if (ad_account, ad_campaign) == (account, campaign)
        ]
        aggregated.append({
            "account": account, "campaign_id": campaign, **metrics, "ads": ads,
            "spend": {key: spend[key] for key in ("amount", "currency", "vat")} if spend is not None else None,
            "cost_status": cost_status,
            "without_ad": counts["gross_leads"] - sum(ad["gross_leads"] for ad in ads),
        })
    return {
        "project": project, "date_from": date_from, "date_to": date_to,
        "exported_at": exported_at.isoformat(), "dictionary_version": manifest["dictionary_version"],
        "quality": _metrics(totals, partial=bool(stage_conflicts), gross_uncertain=gross_uncertain),
        "distribution": {
            "categories": {category: distribution[category] for category in config["categories"]},
            "unknown_stage": unclassified["unknown"], "archived_stage": unclassified["archived"],
        },
        "channels": {channel: _metrics(counts) for channel, counts in channel_counts.items()},
        "attribution": {
            "statuses": {status: match_counts[status] for status in ATTRIBUTION},
            "confirmed_methods": {method: matched_methods[method] for method in ("utm", "client_id", "roistat")},
            "advertising_without_campaign": campaign_residual,
            "non_advertising_source_conflicts": nonpaid_link_conflicts,
            "campaigns": aggregated,
        },
        "coverage": {"conflicting_leads": stage_conflicts, "breakdowns_partial": bool(stage_conflicts),
                     "campaign_spend_available": bool(spend_by_campaign)},
    }
