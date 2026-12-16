"""Validation and aggregate calculations for a prepared CRM export."""

import re
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from hmac import digest
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jsonschema import Draft202012Validator

LEADS = (
    "ID лида", "дата создания", "проект", "стадия", "источник",
    "дополнительно об источнике", "roistat", "metrika_client_id",
    "UTM Source", "UTM Medium", "UTM Campaign", "UTM Content", "UTM Term",
)
MANIFEST = (
    "snapshot_id", "schema_version", "state", "exported_at", "timezone",
    "date_from", "date_to", "dictionary_version", "lead_rows",
)
CHANNELS = ("advertising", "non_advertising", "unknown")
ATTRIBUTION = ("matched", "ambiguous", "unmatched", "no_evidence")
AUTOMATIC_SOURCE_POLICY = "confirmed-markers-v1"
_PAID_MEDIUM = {"cpc", "ppc", "cpm", "cpv", "cpa", "paid_search", "paid_social", "paidsearch"}
_EVIDENCE_ONLY = {
    "", "unknown", "свой контакт", "входящий звонок", "входящая электронная почта",
    "веб-сайт", "crm-форма",
}
PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
DIRECT_ID = re.compile(r"[1-9][0-9]{0,18}")
DECIMAL = re.compile(r"[0-9]{1,20}")
_MAX_CLIENT_ID = 2**64 - 1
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
    categories=_array(_ALIAS, minimum=1),
    stages={**_mapping(_ALIAS), "minProperties": 2},
    archived_stages=_array(_TEXT),
    qualified_stages={**_array(_TEXT, minimum=2), "maxItems": 2},
    test_category=_ALIAS,
    trash_category=_ALIAS,
    source_rules=_array(_object(
        source=_TEXT, detail={"type": "string", "maxLength": 128},
        channel={"enum": list(CHANNELS)},
    )),
    campaigns=_array(_object(project=_ALIAS, account=_ALIAS, campaign_id=_ID, ad_ids=_array(_ID))),
)
_CONFIG_SCHEMA["properties"]["source_rules"]["items"]["properties"]["source_kind"] = {
    **_ALIAS,
}
_CAMPAIGN = _CONFIG_SCHEMA["properties"]["campaigns"]["items"]
_CAMPAIGN["properties"].update(
    direct_scope=_ALIAS, metrika_scope=_ALIAS,
    metrika_timezone=_TEXT, currency={"type": "string", "pattern": r"^[A-Z]{3}\Z"},
    metrika_routes=_array(_object(scope=_ALIAS, timezone=_TEXT), minimum=1),
    metrika_coverage=_object(status={"enum": ["ready", "partial", "unavailable", "goal_list_unavailable"]},
                             reasons=_mapping({"type": "integer", "minimum": 1})),
)
_CAMPAIGN["dependentRequired"] = {"metrika_scope": ["metrika_timezone"]}
_CAMPAIGN["not"] = {"required": ["metrika_scope", "metrika_routes"]}
_CONFIG_SCHEMA["properties"]["visit_lookback_days"] = {"type": "integer", "minimum": 1, "maximum": 30}
_CONFIG_SCHEMA["properties"]["source_marker_policy"] = {"const": AUTOMATIC_SOURCE_POLICY}
_CONFIG_SCHEMA["properties"]["roistat_projects"] = _mapping(_object(
    project_id=_ID,
    token_env={"type": "string", "pattern": r"^YD_CRM_ROISTAT_SECRET_[A-Z0-9_]{1,60}\Z"},
))
_CONFIG = Draft202012Validator(_CONFIG_SCHEMA)
_CONFIG_SCHEMA["properties"]["trash_categories"] = _array(_ALIAS)
_SOURCE_DICTIONARY_SCHEMA = _object(
    version=_ALIAS,
    known_sources=_array({"type": "string", "minLength": 1, "maxLength": 512}),
    source_rules=_CONFIG_SCHEMA["properties"]["source_rules"],
)
_SOURCE_DICTIONARY_SCHEMA["properties"]["source_marker_policy"] = _CONFIG_SCHEMA["properties"]["source_marker_policy"]
_SOURCE_DICTIONARY_SCHEMA["properties"]["source_prefix_rules"] = _array(_object(
    prefix=_TEXT, channel={"enum": list(CHANNELS)},
))
_SOURCE_DICTIONARY_SCHEMA["properties"]["source_prefix_rules"]["items"]["properties"]["source_kind"] = _ALIAS
_SOURCE_DICTIONARY = Draft202012Validator(_SOURCE_DICTIONARY_SCHEMA)


def validate_source_dictionary(data):
    if not _SOURCE_DICTIONARY.is_valid(data) or not valid_source_rules(data["source_rules"]):
        raise CRMError("Проверьте схему справочника источников и уникальность правил.")
    prefixes = data.get("source_prefix_rules", ())
    names = {rule["prefix"].casefold().strip() for rule in prefixes}
    if ("" in names or len(names) != len(prefixes)
            or any("source_kind" in rule and rule["channel"] != "unknown" for rule in prefixes)):
        raise CRMError("Проверьте префиксы и каналы в справочнике источников.")
    return data


def valid_source_rules(rules):
    keys = {(rule["source"], rule["detail"]) for rule in rules}
    return len(keys) == len(rules) and all(
        "source_kind" not in rule or rule["channel"] == "unknown" for rule in rules
    )


def validate_stage_categories(config):
    categories = set(config["categories"])
    stages = config["stages"]
    trash = trash_categories(config)
    disqualifying = {config["test_category"], *trash}
    if (
        config["test_category"] in trash or config["trash_category"] == config["test_category"]
        or not (disqualifying | set(stages.values())) <= categories
        or stages.keys() & set(config["archived_stages"])
        or any(stage not in stages or stages[stage] in disqualifying for stage in config["qualified_stages"])
    ):
        raise CRMError(_FORMAT)


def validate_config(config):
    if not _CONFIG.is_valid(config):
        raise CRMError(_FORMAT)
    validate_stage_categories(config)
    campaigns = {(item["project"], item["account"], item["campaign_id"]) for item in config["campaigns"]}
    roistat_projects = config.get("roistat_projects", {})
    roistat_ids = {item["project_id"] for item in roistat_projects.values()}
    if (
        not valid_source_rules(config["source_rules"]) or len(campaigns) != len(config["campaigns"])
        or any(project not in config["projects"].values() for project, _, _ in campaigns)
        or not roistat_projects.keys() <= set(config["projects"].values())
        or len(roistat_ids) != len(roistat_projects)
    ):
        raise CRMError(_FORMAT)
    for item in config["campaigns"]:
        routes = item.get("metrika_routes", ())
        if len({route["scope"] for route in routes}) != len(routes):
            raise CRMError(_FORMAT)
        zones = [route["timezone"] for route in routes]
        if "metrika_timezone" in item:
            zones.append(item["metrika_timezone"])
        try:
            for zone in zones:
                ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise CRMError(_FORMAT) from None
    return config


def trash_categories(config):
    return config.get("trash_categories", (config["trash_category"],))


def stage_key(config, stage):
    if stage in config["stages"] or stage in config["archived_stages"]:
        return stage
    # Preserve compatibility with rules authored when the Sheets reader trimmed stage cells.
    if "trash_categories" not in config or stage.strip() in config.get("legacy_trim", ()):
        return stage.strip()
    return stage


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
    if len(table) not in (len(MANIFEST), len(MANIFEST) + 1) or any(
        not isinstance(row, list) or len(row) != 2 or any(type(cell) is not str for cell in row) for row in table
    ):
        raise CRMError(_FORMAT)
    manifest = dict(table)
    if set(manifest) - {"link_rows"} != set(MANIFEST) or len(manifest) != len(table) or not PART.fullmatch(manifest["snapshot_id"]):
        raise CRMError(_FORMAT)
    if manifest["state"] != "published":
        raise CRMError(_INCOMPLETE)
    if manifest["schema_version"] != "1" or manifest["dictionary_version"] != dictionary_version:
        raise CRMError(_FORMAT)
    try:
        zone = ZoneInfo(manifest["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise CRMError(_FORMAT) from None
    export_value = manifest["exported_at"]
    if len(export_value) == 10:
        exported_at = export_day = _day(export_value)
    else:
        exported_at = _datetime(export_value)
        if exported_at.tzinfo is None:
            raise CRMError(_FORMAT)
        export_day = exported_at.astimezone(zone).date()
    period = (_day(manifest["date_from"]), _day(manifest["date_to"]))
    if not period[0] <= period[1] <= export_day:
        raise CRMError(_FORMAT)
    if "link_rows" in manifest:
        # Old manifests remain readable. The former links sheet is never accessed.
        del manifest["link_rows"]
    count = manifest["lead_rows"]
    if not re.fullmatch(r"[0-9]{1,5}", count) or int(count) > MAX_ROWS:
        raise CRMError(_FORMAT)
    return manifest, period, zone, exported_at, int(count)


def _row(raw, columns, *, tolerate_ids=False):
    if not isinstance(raw, list) or len(raw) > len(columns):
        raise CRMError(_FORMAT)
    padded = [*raw, *[""] * (len(columns) - len(raw))]
    result = []
    for index, value in enumerate(padded):
        if type(value) is str and len(value) <= 512 and not value.lstrip().startswith("="):
            result.append(value if columns is LEADS and index == 3 else value.strip())
        elif tolerate_ids and index in (0, 7):
            # A number or formula might already have lost precision in Sheets.
            # Do not stringify it or retain the original value.
            result.append(None)
        else:
            raise CRMError(_FORMAT)
    return tuple(result)


def check_header(header, columns):
    if tuple(value.casefold() for value in _row(header, columns)) != tuple(value.casefold() for value in columns):
        raise CRMError(_FORMAT)


def source_marker_channel(value):
    value = value.strip().casefold()
    if (
        re.match(r"^direct[0-9]+_(?:context|search|rs[a-z]*)_[0-9]+(?:_|$)", value)
        or re.match(r"^:utm:[a-z0-9.-]+_cpc(?:_|$)", value)
    ):
        return "advertising"
    if value in {"organic", "seo"} or re.fullmatch(r"seo_[a-z0-9_.-]+", value):
        return "non_advertising"
    return "unknown"


def automatic_source_channel(row):
    possible = {source_marker_channel(row[index]) for index in (4, 5)} - {"unknown"}
    medium = row[9].casefold()
    if re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", row[8].casefold()):
        if medium in _PAID_MEDIUM:
            possible.add("advertising")
        elif medium in {"organic", "seo"}:
            possible.add("non_advertising")
    return next(iter(possible)) if len(possible) == 1 else "unknown", len(possible) > 1


def evidence_only_source(value):
    value = value.strip().casefold()
    return value in _EVIDENCE_ONLY or value.startswith(("chat2desk", "wazzup", "site_"))


def source_rule_index(config):
    exact = {(rule["source"], rule["detail"]): rule for rule in config["source_rules"]}
    prefixes = [(rule["prefix"].strip().casefold(), rule) for rule in config.get("source_prefix_rules", ())]
    return exact, sorted(prefixes, key=lambda pair: -len(pair[0]))


def rule_for_source(rules, source, detail):
    exact, prefixes = rules
    rule = exact.get((source, detail), exact.get((source, "")))
    if rule is not None:
        return rule
    source = source.casefold()
    return next((rule for prefix, rule in prefixes if source.startswith(prefix)), {})


def parsed_leads(config, raw_leads, zone, period):
    projects = config["projects"]
    source_rules = source_rule_index(config)
    grouped = defaultdict(set)
    for sheet_row, raw in enumerate(raw_leads, 2):
        row = _row(raw, LEADS, tolerate_ids=True)
        lead_id, created, project, _, source, detail, _, client_id, *_ = row
        if not lead_id or not PART.fullmatch(lead_id) or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[eE][+-]?[0-9]+", lead_id):
            lead_id = f"\x00{sheet_row}"
        if client_id is None or (client_id and not (DECIMAL.fullmatch(client_id) and 0 < int(client_id) <= _MAX_CLIENT_ID)):
            # An empty string is missing. None distinguishes unusable supplied identifiers.
            row = (*row[:7], None, *row[8:])
        if "T" not in created and " " not in created:
            day = _day(created)
        else:
            timestamp = _datetime(created)
            day = timestamp.astimezone(zone).date() if timestamp.tzinfo is not None else timestamp.date()
        if not period[0] <= day <= period[1]:
            raise CRMError(_SCOPE)
        alias = projects.get(project) if project else ""
        channel = rule_for_source(source_rules, source, detail).get("channel")
        if channel is None:
            channel = automatic_source_channel(row)[0] if config.get("source_marker_policy") else "unknown"
        grouped[lead_id].add((alias, day, channel, row))
    return grouped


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
        "quality_leads": gross - trash if gross is not None and trash is not None else None,
        "quality_leads_provisional": bool(counts["unclassified_leads"]),
        "qualified_share": qualified / gross if gross and qualified is not None else None,
        "trash_share": trash / gross if gross and trash is not None else None,
        "gross_cpl": None, "qualified_cpl": None, "quality_cpl": None,
    }


def _increment(counts, category, stage, config):
    if category == config["test_category"]:
        return
    counts["gross_leads"] += 1
    counts["qualified_leads"] += stage in config["qualified_stages"]
    counts["trash_leads"] += category in trash_categories(config)
    counts["unclassified_leads"] += category is None and stage not in config["archived_stages"]


def _cost_status(metrics, spend, complete_attribution):
    if spend is None:
        return "missing_data"
    if not spend["currency"]:
        return "currency_unknown"
    if not complete_attribution:
        return "incomplete_attribution"
    for metric, denominator in (("gross_cpl", "gross_leads"), ("qualified_cpl", "qualified_leads"),
                                ("quality_cpl", "quality_leads")):
        if metrics[denominator]:
            metrics[metric] = str((Decimal(spend["amount"]) / metrics[denominator]).quantize(Decimal("0.01")))
    return "computed" if metrics["gross_leads"] else "zero_denominator"


def lead_report(config, manifest_data, leads, sources, review_key, *, project, date_from, date_to, review_offset=0,
                confirmed_breakdowns=False):
    manifest, period, zone, exported_at, _ = manifest_data
    start, end = _day(date_from), _day(date_to)
    if project not in config["projects"].values() or not period[0] <= start <= end <= period[1]:
        raise CRMError(_SCOPE)
    totals = Counter()
    channel_counts = {channel: Counter() for channel in CHANNELS}
    source_rules = source_rule_index(config)
    source_kinds = defaultdict(Counter)
    campaign_counts = defaultdict(Counter)
    ad_counts = defaultdict(Counter)
    campaign_stages, landing_counts = defaultdict(Counter), defaultdict(Counter)
    landing_stages = defaultdict(Counter)
    account_counts, account_stages = defaultdict(Counter), defaultdict(Counter)
    selected_totals = Counter()
    outside_selection = Counter()
    without_campaign = {channel: Counter() for channel in CHANNELS}
    match_counts = Counter()
    matched_methods = Counter()
    distribution = Counter({category: 0 for category in config["categories"]})
    unclassified = Counter()
    stage_conflicts = 0
    gross_uncertain = False
    campaign_residual = 0
    nonpaid_link_conflicts = 0
    without_project = 0
    invalid_lead_ids = invalid_client_ids = invalid_non_test_rows = 0
    review = []
    for lead_id, variants in leads.items():
        if all(alias == "" for alias, _, _, _ in variants):
            without_project += any(start <= day <= end for _, day, _, _ in variants)
        relevant = [(alias, day, channel, row) for alias, day, channel, row in variants if alias == project and start <= day <= end]
        if not relevant:
            continue
        if len(variants) != 1:
            stage_conflicts += 1
            review.append({"lead_ref": review_ref(review_key, lead_id), "reason": "conflicting_crm_rows"})
            same_membership = len(relevant) == len(variants)
            tests = {config["stages"].get(stage_key(config, row[3])) == config["test_category"] for _, _, _, row in variants}
            if same_membership and tests == {False}:
                totals["gross_leads"] += 1
            elif not same_membership or len(tests) > 1:
                gross_uncertain = True
            continue
        _, _, source_channel, row = relevant[0]
        invalid_lead = lead_id.startswith("\x00")
        invalid_lead_ids += invalid_lead
        invalid_client_ids += row[7] is None
        stage = stage_key(config, row[3])
        category = config["stages"].get(stage)
        if category is not None:
            distribution[category] += 1
        else:
            unclassified["archived" if stage in config["archived_stages"] else "unknown"] += 1
        if category == config["test_category"]:
            continue
        if invalid_lead:
            invalid_non_test_rows += 1
            review.append({"lead_ref": review_ref(review_key, lead_id), "reason": "invalid_lead_id"})
            continue
        evidence = sources.evidence.get(lead_id, {})
        channel, match, target = _match(source_channel, row, evidence)
        if confirmed_breakdowns:
            accounts = sources.account_evidence.get(lead_id, set()) | {key[0] for key in evidence}
            if len(accounts) > 1:
                target, match = None, "ambiguous"
            if len(accounts) == 1 and source_channel != "non_advertising":
                account = next(iter(accounts))
                _increment(account_counts[account], category, stage, config)
                account_stages[account][stage] += 1
        if row[7] is None:
            review.append({"lead_ref": review_ref(review_key, lead_id), "reason": "invalid_client_id"})
        elif match != "matched" and not (channel == "non_advertising" and not evidence):
            review.append({"lead_ref": review_ref(review_key, lead_id), "reason": match})
        if source_channel == "non_advertising" and match == "ambiguous":
            nonpaid_link_conflicts += 1
        _increment(totals, category, stage, config)
        _increment(channel_counts[channel], category, stage, config)
        kind = rule_for_source(source_rules, row[4], row[5]).get("source_kind")
        if kind is not None:
            _increment(source_kinds[kind], category, stage, config)
            source_kinds[kind]["confirmed_advertising_leads"] += target is not None
        match_counts[match] += 1
        if channel == "advertising" and target is None:
            campaign_residual += 1
        if target is None:
            _increment(without_campaign[channel], category, stage, config)
        else:
            matched_methods.update({method for methods in evidence.values() for method in methods})
            account, campaign, ad = target
            if (account, campaign) not in sources.selected:
                _increment(outside_selection, category, stage, config)
                continue
            _increment(selected_totals, category, stage, config)
            _increment(campaign_counts[account, campaign], category, stage, config)
            if confirmed_breakdowns:
                campaign_stages[account, campaign][stage] += 1
                locations = sources.landing_evidence.get((lead_id, account, campaign), ())
                if len(locations) == 1:
                    page = next(iter(locations))
                    if page is not None:
                        landing_key = (account, campaign, *page)
                        _increment(landing_counts[landing_key], category, stage, config)
                        landing_stages[landing_key][stage] += 1
            if ad is not None:
                _increment(ad_counts[account, campaign, ad], category, stage, config)
    spend_by_campaign = sources.spend
    no_unresolved_paid_leads = not (stage_conflicts or invalid_lead_ids or campaign_residual or nonpaid_link_conflicts
                                    or channel_counts["unknown"]["gross_leads"])
    historical_evidence_complete = (
        sources.selection_mode == "delivered" and sources.selection_status == "verified"
        and sources.status["utm"] == "historical_ads_unverified" and sources.status["metrika"] == "available"
        and bool(sources.selected) and no_unresolved_paid_leads
        and sources.selected.keys() <= sources.metrika_coverage.keys()
    )
    campaign_evidence_available = historical_evidence_complete or sources.status["utm"] == "available" and sources.status["metrika"] in {
        "available", "not_configured",
    }
    complete_attribution = no_unresolved_paid_leads and campaign_evidence_available
    evidence_uncertain = not campaign_evidence_available
    aggregated = []
    for account, campaign in sorted(sources.selected):
        counts = campaign_counts[account, campaign]
        route_coverage = sources.metrika_coverage.get((account, campaign))
        uncertain = evidence_uncertain
        if route_coverage is not None:
            uncertain = ((sources.status["utm"] != "available" and not historical_evidence_complete)
                         or route_coverage["status"] in {"partial", "unavailable"})
        metrics = _metrics(counts, partial=uncertain, gross_uncertain=uncertain)
        spend = spend_by_campaign.get((account, campaign))
        cost_status = _cost_status(metrics, spend, complete_attribution)
        ads = [
            {"ad_id": ad, **_metrics(ad_values, partial=uncertain, gross_uncertain=uncertain)}
            for (ad_account, ad_campaign, ad), ad_values in sorted(ad_counts.items())
            if (ad_account, ad_campaign) == (account, campaign)
        ]
        aggregated.append({
            "account": account, "campaign_id": campaign, "state": sources.selected[account, campaign],
            **metrics, "ads": ads,
            **({"metrika_coverage": route_coverage,
                "confirmed_leads_observed": {key: counts[key] or None
                                             for key in ("gross_leads", "qualified_leads", "trash_leads")}}
               if route_coverage is not None else {}),
            "spend": {key: spend[key] for key in ("amount", "currency", "vat")} if spend is not None else None,
            "cost_status": cost_status,
            "without_ad": (counts["gross_leads"] - sum(ad["gross_leads"] for ad in ads)
                           if not uncertain else None),
        })
    selection_metrics = None
    if sources.selection_status == "verified":
        selection_metrics = _metrics(selected_totals, partial=evidence_uncertain, gross_uncertain=evidence_uncertain)
        if sources.metrika_coverage:
            selection_metrics["confirmed_leads_observed"] = {
                key: selected_totals[key] or None for key in ("gross_leads", "qualified_leads", "trash_leads")
            }
        spend = None
        cost_status = "no_campaigns"
        if sources.selected:
            cost_status = "missing_data"
            if sources.selected.keys() == spend_by_campaign.keys():
                currencies = {item["currency"] for item in spend_by_campaign.values()}
                if None in currencies:
                    cost_status = "currency_unknown"
                elif len(currencies) != 1:
                    cost_status = "mixed_currency"
                else:
                    spend = {"amount": str(sum(Decimal(item["amount"]) for item in spend_by_campaign.values())),
                             "currency": next(iter(currencies)), "vat": "included"}
                    cost_status = _cost_status(selection_metrics, spend, complete_attribution)
        selection_metrics.update(spend=spend, cost_status=cost_status)
    review.sort(key=lambda item: item["lead_ref"])
    review_end = review_offset + 300
    result = {
        "project": project, "date_from": date_from, "date_to": date_to,
        "exported_at": exported_at.isoformat(),
        "exported_at_precision": "datetime" if isinstance(exported_at, datetime) else "date",
        "dictionary_version": manifest["dictionary_version"],
        "quality": _metrics(totals, partial=bool(stage_conflicts), gross_uncertain=gross_uncertain),
        "distribution": {
            "categories": {category: distribution[category] for category in config["categories"]},
            "unknown_stage": unclassified["unknown"], "archived_stage": unclassified["archived"],
        },
        "channels": {channel: _metrics(counts) for channel, counts in channel_counts.items()},
        "crm_source_kinds": {
            kind: {**_metrics(counts), "confirmed_advertising_leads": counts["confirmed_advertising_leads"]}
            for kind, counts in source_kinds.items() if counts
        },
        "attribution": {
            "statuses": {status: match_counts[status] for status in ATTRIBUTION},
            "confirmed_methods": {method: matched_methods[method] for method in ("utm", "client_id", "roistat")},
            "advertising_without_campaign": campaign_residual,
            "non_advertising_source_conflicts": nonpaid_link_conflicts,
            "campaigns": aggregated,
            "without_confirmed_campaign": {channel: _metrics(counts) for channel, counts in without_campaign.items()},
            "campaign_selection": {
                "mode": sources.selection_mode, "status": sources.selection_status,
                "attribution_status": "available" if campaign_evidence_available else "incomplete",
                "quality": selection_metrics,
                "confirmed_outside_selection": (
                    _metrics(outside_selection)
                    if sources.selection_status == "verified" and campaign_evidence_available else None
                ),
            },
        },
        "review": review[review_offset:review_end],
        "review_total": len(review),
        "review_next_offset": review_end if review_end < len(review) else None,
        "coverage": {"conflicting_leads": stage_conflicts, "leads_without_project": without_project,
                     "invalid_lead_id_rows": invalid_lead_ids, "invalid_client_id_rows": invalid_client_ids,
                     "invalid_lead_id_non_test_rows": invalid_non_test_rows,
                     "deduplication_uncertain": bool(invalid_lead_ids),
                     "breakdowns_partial": bool(stage_conflicts or invalid_lead_ids), "ad_sources": sources.status,
                     "limitations": [{"source": name, "status": status} for name, status in sources.status.items()
                                     if status not in {"available", "no_campaigns"}],
                     "campaign_spend_available": bool(spend_by_campaign)},
    }
    if confirmed_breakdowns:
        result["confirmed_accounts"] = {
            key: {**_metrics(counts), "stage_counts": dict(account_stages[key])}
            for key, counts in account_counts.items()
        }
        result["confirmed_campaigns"] = {
            key: {**_metrics(counts), "stage_counts": dict(campaign_stages[key])}
            for key, counts in campaign_counts.items()
        }
        result["confirmed_landings"] = {
            key: {**_metrics(counts), "stage_counts": dict(landing_stages[key])}
            for key, counts in landing_counts.items()
        }
    return result

def review_ref(key, lead_id):
    return digest(key.encode(), lead_id.encode(), "sha256").hex()[:32]
