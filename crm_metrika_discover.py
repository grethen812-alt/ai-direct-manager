"""Find Metrika routing candidates from authorized Direct campaigns locally."""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from crm_ad_sources import _AD_PARAMS, _scope_campaigns
from crm_leads import CRMError, _day
from crm_sheets import Settings
from phase1_readonly import (
    _DIRECT, _check_direct_result, _direct_headers, _direct_json, _http_client, _require_direct_cabinet,
)
from phase1_reports import MAX_RETRY_SECONDS
from phase1_routing import _DOMAIN, _PATH

_COUNTER_FIELDS = {
    "TextCampaign": "TextCampaignFieldNames",
    "UnifiedCampaign": "UnifiedCampaignFieldNames",
    "CpmBannerCampaign": "CpmBannerCampaignFieldNames",
}


def landing_page(href):
    if not isinstance(href, str) or any(c.isspace() for c in href):
        return None
    try:
        parts = urlsplit(href)
        domain, path = parts.hostname or "", parts.path or "/"
        if (parts.scheme not in {"https", "http"} or parts.port is not None
                or parts.username is not None or not re.fullmatch(_DOMAIN["pattern"], domain)
                or not re.fullmatch(_PATH["pattern"], path) or "//" in path
                or {".", ".."}.intersection(path.split("/"))):
            return None
    except ValueError:
        return None
    return domain, path


async def discovery_for_scope(scope, items, transport):
    headers = _direct_headers(scope)
    await _require_direct_cabinet(scope, headers, transport, max_wait=MAX_RETRY_SECONDS)
    campaigns = {int(item["campaign_id"]): item for item in items}
    entries = {campaign: {"campaign_id": campaign, "account": item["account"],
                          "counter_ids": set(), "entry_pages": set(),
                          "unresolved_destinations": 0}
               for campaign, item in campaigns.items()}
    ordered = sorted(campaigns)
    for offset in range(0, len(ordered), 100):
        batch = ordered[offset:offset + 100]
        url = f"{_DIRECT}/v501/campaigns"
        async with _http_client(url, headers, operation="get", transport=transport, direct_campaigns=batch) as client:
            response = await _direct_json(url, headers, {
                "FieldNames": ["Id", "Type", "State"], "SelectionCriteria": {"Ids": batch},
                **{field: ["CounterIds"] for field in _COUNTER_FIELDS.values()},
            }, client, max_wait=MAX_RETRY_SECONDS)
        _check_direct_result(response, "campaigns", batch)
        rows = response["result"]["Campaigns"]
        if "LimitedBy" in response["result"] or sorted(row["Id"] for row in rows) != batch:
            raise ValueError
        for row in rows:
            entry = entries[row["Id"]]
            entry.update(state=row["State"], type=row["Type"])
            for name in _COUNTER_FIELDS:
                for counter_id in ((row.get(name) or {}).get("CounterIds") or {}).get("Items", []):
                    if type(counter_id) is not int or counter_id <= 0:
                        raise ValueError
                    entry["counter_ids"].add(counter_id)

        url = f"{_DIRECT}/v501/ads"
        page_offset = 0
        async with _http_client(url, headers, operation="get", transport=transport, direct_campaigns=batch) as client:
            while True:
                response = await _direct_json(url, headers, {
                    **_AD_PARAMS, "SelectionCriteria": {"CampaignIds": batch},
                    "Page": {"Offset": page_offset, "Limit": 500},
                }, client, max_wait=MAX_RETRY_SECONDS)
                _check_direct_result(response, "ads", batch)
                rows = response["result"]["Ads"]
                for ad in rows:
                    item = campaigns[ad["CampaignId"]]
                    if item["ad_ids"] and str(ad["Id"]) not in item["ad_ids"]:
                        continue
                    entry = entries[ad["CampaignId"]]
                    pages = {landing_page((ad.get(name) or {}).get("Href"))
                             for name in ("TextAd", "ResponsiveAd")} - {None}
                    if pages:
                        entry["entry_pages"].update(pages)
                    else:
                        entry["unresolved_destinations"] += 1
                more = response["result"].get("LimitedBy")
                if more is None:
                    break
                if type(more) is not int or more <= page_offset or not rows:
                    raise ValueError
                page_offset = more

    result = []
    for entry in entries.values():
        entry["counter_ids"] = sorted(entry["counter_ids"])
        entry["entry_pages"] = [{"domain": domain, "path": path} for domain, path in sorted(entry["entry_pages"])]
        result.append(entry)
    return result


async def discover(settings, day, *, transport=None):
    if settings.registry is None:
        raise CRMError("Загрузите отдельное окружение аудитора.")
    proposals, totals = defaultdict(list), {}
    projects = sorted({item["project"] for item in settings.config["campaigns"]})
    for project in projects:
        try:
            groups = _scope_campaigns(settings.config, settings.registry, project, day, day)
        except ValueError:
            totals[project] = {"unavailable_scope": True}
            continue
        count = Counter(campaigns=sum(map(len, groups.values())))
        for name, items in groups.items():
            try:
                proposals[project].extend(await asyncio.wait_for(discovery_for_scope(
                    settings.registry.scopes[name], items, transport,
                ), timeout=90))
            except Exception:
                count["failed_campaigns"] += len(items)
        for row in proposals[project]:
            counters, pages = row["counter_ids"], row["entry_pages"]
            count["with_counter_and_landing"] += bool(counters and pages)
            count["with_multiple_candidates"] += len(counters) > 1 or len(pages) > 1
            count["without_counter"] += not counters
            count["without_landing"] += not pages
            count["with_unresolved_destinations"] += bool(row["unresolved_destinations"])
        totals[project] = dict(count)
    return {"state": "review_required", "summary": totals, "candidates": dict(proposals)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=_day, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        if not args.output.is_absolute():
            raise CRMError("Укажите абсолютный путь к новому закрытому файлу.")
        result = asyncio.run(discover(Settings.from_env(os.environ), args.day))
        with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                       "w", encoding="utf-8") as file:
            json.dump(result, file, ensure_ascii=False, indent=2)
            file.write("\n")
    except CRMError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError):
        sys.exit("Проверьте закрытую конфигурацию и путь вывода.")
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
