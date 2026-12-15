"""Diagnose and authorize individual campaign/counter/landing pairs."""

from collections import Counter, defaultdict
from datetime import date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from crm_metrika_discover import landing_page


MIN_OBSERVATION_DAYS = 7


def campaign_start_dates(snapshot, catalog):
    result = {}
    for account, record in catalog.items():
        for campaign in record["campaigns"]:
            if campaign.get("StartDate"):
                result[account, campaign["Id"]] = date.fromisoformat(campaign["StartDate"])
    for entries in snapshot["candidates"].values():
        for row in entries:
            if row.get("start_date"):
                result[row["account"], row["campaign_id"]] = date.fromisoformat(row["start_date"])
    return result


def finding_index(evidence):
    return {
        (row["product"], row["account"], row["campaign_id"], row["domain"], row["path"]):
        {item["counter_id"]: item for item in row["evidence"]}
        for row in evidence["findings"]
    }


def _configured_page(info, page):
    for value in (info.get("site2"), info.get("site")):
        if isinstance(value, str) and "/" in value:
            if not value.startswith(("http://", "https://")):
                value = "https://" + value
            if landing_page(value) == page and (page[1] != "/" or value.endswith("/")):
                return True
    return False


def assess_pairs(key, counters, pages, unresolved, evidence, findings, start, end, campaign_start):
    verified = defaultdict(list)
    reasons = Counter()
    details = []
    observed_days = None if campaign_start is None else max(0, (end - max(start, campaign_start)).days + 1)
    if unresolved:
        reasons["unresolved_landing"] += unresolved
    if not counters or not pages:
        reasons["missing_candidates"] += 1
    for page in pages:
        page_findings = findings.get((*key, *page), {})
        for counter in counters:
            check = page_findings.get(counter, {})
            info = evidence["access"].get(str(counter), {})
            visits, tag = check.get("visits"), check.get("tag")
            basis = None
            if visits is True:
                basis = "observed_visits"
            elif tag == "found" or (len(counters) == 1 and _configured_page(info, page)):
                basis = "corroborated_settings"
            if visits is True:
                status = "observed_visits"
            elif visits is None:
                status = "incomplete_data"
            elif observed_days is not None and observed_days < MIN_OBSERVATION_DAYS:
                status = "insufficient_observation_period"
            elif basis is None and tag == "not_seen_in_html" and any(
                other != counter and item.get("tag") == "found" for other, item in page_findings.items()
            ):
                status = "possible_mapping_mismatch"
            else:
                status = "no_visits"
            if basis:
                zone = info.get("time_zone_name")
                try:
                    if info.get("status", "available") != "available" or not zone:
                        raise ValueError
                    ZoneInfo(zone)
                except (TypeError, ValueError, ZoneInfoNotFoundError):
                    basis = None
                    reasons["counter_settings_unavailable"] += 1
                else:
                    verified[counter, zone].append(page)
            reasons[status] += 1
            details.append({"counter_id": counter, "domain": page[0], "path": page[1],
                            "status": status, "authorization_basis": basis,
                            "visit_reason": check.get("visit_reason"), "tag": tag})
    return verified, dict(reasons), details, observed_days
