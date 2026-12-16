"""Use only reviewed, scoped CRM-to-Roistat visit links."""

from datetime import timedelta

from crm_ad_sources import _timestamp, metrika_route_specs
from crm_leads import CRMError, DECIMAL

_BAD_LINK = "Связь Roistat не подтверждает разрешённую область или визит CRM."


def apply_reviewed_links(data, project, period, config, registry, leads, sources, zone):
    if data["period"] != period.as_dict() or data.get("schema") != "reviewed-roistat-visits-v1":
        raise CRMError(_BAD_LINK)
    campaigns = {(item["account"], item["campaign_id"]): item for item in config["campaigns"] if item["project"] == project}
    for row in data["links"]:
        if row["project"] != project:
            continue
        lead_id, account, visit = row["lead_id"], row["account"], row["visit_id"]
        variants = leads.get(lead_id, ())
        if len(variants) != 1 or account not in {key[0] for key in campaigns} or not DECIMAL.fullmatch(visit):
            raise CRMError(_BAD_LINK)
        label, day, _, crm = next(iter(variants))
        when = _timestamp(row["visit_at"], zone)
        if (label != project or not period.start <= day <= period.end or crm[6] != visit
                or not when < _timestamp(crm[1], zone)
                or when.astimezone(zone).date() < day - timedelta(days=config.get("visit_lookback_days", 7))):
            raise CRMError(_BAD_LINK)
        sources.account_evidence[lead_id].add(account)
        campaign = row.get("campaign_id")
        if campaign is None:
            continue
        key = account, str(campaign)
        if key not in campaigns:
            raise CRMError(_BAD_LINK)
        page = row.get("page")
        if page is not None:
            page = tuple(page)
            if not any(page in registry.scopes[route["scope"]].entry_pages
                       for route in metrika_route_specs(campaigns[key])):
                raise CRMError(_BAD_LINK)
        sources.evidence[lead_id][(*key, "")].add("roistat")
        if page is not None:
            sources.landing_evidence[(lead_id, *key)].add(page)
