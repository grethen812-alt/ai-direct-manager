"""Scoped campaign goal reaches, with CRM as the source for lead totals."""

import asyncio
import json

import httpx

from crm_ad_sources import _scope_campaigns, metrika_route_specs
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
            context = dictionary.get("optimization", {}).get(key[0], {}).get(key[1], {})
            covered = False
            for route in metrika_route_specs(item):
                scope = registry.scopes[route["scope"]]
                first, last = max(start, scope.valid_from), min(end, scope.valid_to)
                if first > last:
                    continue
                covered = True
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
                               "scope": route["scope"], "date_from": first.isoformat(), "date_to": last.isoformat(),
                               "period_partial": first != start or last != end,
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
                        rows.setdefault((key, route["scope"], counter.id, goal_id), (scope, counter, row, first, last))
            if not covered or item.get("metrika_coverage", {}).get("status") in {"partial", "unavailable"}:
                uncovered += 1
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


async def collect_goal_report(path, config, registry, project, start, end, selected, transport, *, deadline=15,
                              checkpoint=None, previous=None):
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
              "aggregation": "per_campaign_counter_goal_only", "landing_partitions_are_separate": True, "lead_source": "crm",
              "campaigns_without_route": uncovered, "campaign_counter_pairs_without_goal_list": missing_lists,
              "goals": [{**goal, "status": "pending"} for _, _, goal, _, _ in goals.values()]}
    def identity(row):
        return tuple(str(row[key]) for key in ("account", "campaign_id", "scope", "counter_id", "goal_id",
                                                "date_from", "date_to"))

    prior = {identity(row): row["reaches"] for row in (previous or {}).get("goals", [])
             if row.get("status") == "available" and type(row.get("reaches")) is int and row["reaches"] >= 0}
    batches = {}
    for entry, (scope, counter, _, first, last) in zip(result["goals"], goals.values()):
        key = entry["account"], entry["campaign_id"], entry["scope"], counter.id, first, last
        batches.setdefault(key, []).append((scope, counter, entry))

    async def run():
        for (_, campaign, _, _, first, last), batch in batches.items():
            scope, counter, _ = batch[0]
            for offset in range(0, len(batch), _BATCH_SIZE):
                entries = [entry for _, _, entry in batch[offset:offset + _BATCH_SIZE]]
                try:
                    ids = [item["goal_id"] for item in entries]
                    key = ("goal-reaches", entries[0]["scope"], campaign, counter.id,
                           first.isoformat(), last.isoformat(), ids)
                    values = None if checkpoint is None else checkpoint.read(key)
                    if values is None:
                        positions = [index for index, entry in enumerate(entries) if identity(entry) not in prior]
                        values = [prior.get(identity(entry)) for entry in entries]
                        if positions:
                            fetched = await goal_reaches(scope, counter, campaign, [ids[i] for i in positions],
                                                         first, last, transport)
                            for index, count in zip(positions, fetched, strict=True):
                                values[index] = count
                        if checkpoint is not None:
                            checkpoint.write(key, values)
                except (httpx.HTTPError, UpstreamError, ValueError, OverflowError, TypeError, KeyError, asyncio.TimeoutError) as exc:
                    for entry in entries:
                        if identity(entry) in prior:
                            entry.update(status="available", reaches=prior[identity(entry)])
                        else:
                            entry.update(status="unavailable", error=type(exc).__name__)
                            if type(getattr(exc, "status", None)) is int:
                                entry["http_status"] = exc.status
                else:
                    for entry, value in zip(entries, values):
                        entry.update(status="available", reaches=value)

    try:
        await asyncio.wait_for(run(), timeout=deadline)
    except asyncio.TimeoutError:
        pass
    if uncovered or missing_lists or any(row["status"] != "available" or row["period_partial"] for row in result["goals"]):
        result["status"] = "partial"
    return result
