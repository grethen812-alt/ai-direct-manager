"""Scoped campaign goal reaches, with CRM as the source for lead totals."""

import asyncio
import json

import httpx

from crm_ad_sources import _scope_campaigns
from crm_metrika_discover import _state_json
from crm_network import retry_read
from phase1_readonly import UpstreamError, _metrika_report
from phase1_reports import report_arguments


_BATCH_SIZE = 8


def campaign_goal_rows(dictionary, config, registry, project, start, end, selected):
    groups = _scope_campaigns(config, registry, project, start, end)
    rows = {}
    uncovered, missing_lists = 0, 0
    catalog = dictionary["counters"]
    for items in groups.values():
        for item in items:
            key = item["account"], item["campaign_id"]
            if key not in selected:
                continue
            if "metrika_scope" not in item:
                uncovered += 1
                continue
            scope = registry.scopes[item["metrika_scope"]]
            context = dictionary.get("optimization", {}).get(key[0], {}).get(key[1], {})
            for counter in scope.counters.values():
                metadata = catalog.get(str(counter.id), {})
                if metadata.get("status") != "observed":
                    missing_lists += 1
                    continue
                goals = metadata.get("goals", {})
                allowed_ids = counter.goals if counter.goals is not None else (int(key) for key in goals)
                for goal_id in sorted(allowed_ids):
                    goal = goals.get(str(goal_id))
                    if not goal or goal["status"] == "not_observed" or goal["report_group"] == "excluded":
                        continue
                    value = goal["decision"] or goal["proposal"] or {}
                    row = {"account": key[0], "campaign_id": int(key[1]), "counter_id": counter.id,
                           "goal_id": goal_id, "group": goal["report_group"], "category": value.get("category"),
                           "event": value.get("event"), "classification": goal["status"], "reason": goal["reason"]}
                    if goal["status"] != "ambiguous" and value.get("category") == "predicted_quality":
                        row.update(operator=value["operator"], threshold=value["threshold"])
                    for name, field in (("used_for_optimization", "optimization_goal_ids"),
                                        ("priority_goal", "priority_goal_ids")):
                        association = context.get(field)
                        row[name] = (
                            None if association is None or str(goal_id) in association["unresolved"]
                            else str(goal_id) in association["by_counter"].get(str(counter.id), ())
                        )
                    rows.setdefault((key, counter.id, goal_id), (scope, counter, row))
    return rows, uncovered, missing_lists


async def goal_reaches(scope, counter, campaign, ids, start, end, transport):
    args = report_arguments({
        "date1": start.isoformat(), "date2": end.isoformat(), "limit": 1, "accuracy": "full",
        "campaign_ids": [campaign], "counter_id": counter.id,
        "metrics": [f"ym:s:goal{goal_id}reaches" for goal_id in ids],
    }, direct=False)
    response = json.loads(await retry_read(
        _metrika_report, counter.id, {"Authorization": f"OAuth {counter.token}"}, transport,
        scope.scope_metrika(args, counter), attempt_timeout=8,
    ))
    if (response["sampled"] or response.get("total_rows_rounded")
            or response["pagination"]["next_offset"] is not None or len(response["data"]) != 1):
        raise ValueError
    metrics = response["data"][0]["metrics"]
    if len(metrics) != len(ids) or any(type(value) not in (int, float) or int(value) != value or value < 0
                                       for value in metrics):
        raise ValueError
    return list(map(int, metrics))


async def collect_goal_report(path, config, registry, project, start, end, selected, transport, *, deadline=15):
    if not path or registry is None:
        return {"status": "not_configured"}
    try:
        if not path.is_absolute():
            raise ValueError
        dictionary = _state_json(path)
        goals, uncovered, missing_lists = campaign_goal_rows(dictionary, config, registry, project, start, end, selected)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return {"status": "dictionary_or_route_unavailable"}
    result = {"status": "available" if goals else "no_goal_data",
              "dictionary_revision": dictionary.get("revision"), "unit": "goal_reaches",
              "aggregation": "per_campaign_counter_goal_only", "lead_source": "crm",
              "campaigns_without_route": uncovered, "campaign_counter_pairs_without_goal_list": missing_lists,
              "goals": [{**goal, "status": "pending"} for _, _, goal in goals.values()]}
    batches = {}
    for entry, (scope, counter, _) in zip(result["goals"], goals.values()):
        batches.setdefault((entry["account"], entry["campaign_id"], counter.id), []).append((scope, counter, entry))

    async def run():
        for (_, campaign, _), batch in batches.items():
            scope, counter, _ = batch[0]
            for offset in range(0, len(batch), _BATCH_SIZE):
                entries = [entry for _, _, entry in batch[offset:offset + _BATCH_SIZE]]
                try:
                    values = await goal_reaches(
                        scope, counter, campaign, [item["goal_id"] for item in entries], start, end, transport,
                    )
                except (httpx.HTTPError, UpstreamError, ValueError, OverflowError, TypeError, KeyError, asyncio.TimeoutError):
                    for entry in entries:
                        entry["status"] = "unavailable"
                else:
                    for entry, value in zip(entries, values):
                        entry.update(status="available", reaches=value)

    try:
        await asyncio.wait_for(run(), timeout=deadline)
    except asyncio.TimeoutError:
        pass
    if uncovered or missing_lists or any(row["status"] != "available" for row in result["goals"]):
        result["status"] = "partial"
    return result
