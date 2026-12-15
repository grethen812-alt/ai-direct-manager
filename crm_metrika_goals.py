"""Локальная предварительная классификация целей по сохранённой сверке."""

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from collections import Counter
from decimal import Decimal
from pathlib import Path

from crm_auditor_stage import counter_policy
from crm_leads import CRMError
from crm_metrika_discover import _save_json, _state_json


SCHEMA_VERSION = 1
RULES_VERSION = "metrika-goals-v2"
DEFAULT_FILE = "metrika-goal-dictionary.json"
_CATEGORIES = {
    "lead_submission": {"submission"},
    "lead_quality": {"mql", "moved_to_work", "moved_to_deal"},
    "non_target_lead": {"trash", "invalid_lead", "outside_target_audience", "small_company"},
    "intermediate": {"form_open", "quiz_start", "quiz_complete", "click", "file_download",
                     "site_search", "page_views", "visit_duration", "other_intermediate"},
    "predicted_quality": {"solvai_score"},
    "exclude": {"excluded"},
}
# These API types describe the observed action itself. Generic event and URL
# types do not prove that the configured event means what its caption claims.
_OBSERVED_INTERMEDIATE = {
    "chat": "click", "email": "click", "messenger": "click", "phone": "click", "social": "click",
    "file": "file_download", "search": "site_search", "number": "page_views", "visit_duration": "visit_duration",
}
# Restricted vocabulary of explicitly successful configured event IDs.
_TRIGGERS = {
    "lead_submitted": ("lead_submission", "submission"),
    "form_submit_success": ("lead_submission", "submission"),
    "demo_request_submitted": ("lead_submission", "submission"),
    "callback_request_submitted": ("lead_submission", "submission"),
    "lead_moved_to_deal": ("lead_quality", "moved_to_deal"),
    "deal_created_from_lead": ("lead_quality", "moved_to_deal"),
}
_HINTS = (
    ("lead_quality", "mql", r"\bmql\b"),
    ("lead_quality", "moved_to_work", r"переход в работу|передан[а-я]* в работу|взят[а-я]* в работу"),
    ("lead_quality", "moved_to_deal", r"переход в сделку|перешли в сделки|перев[её]д[её]н[а-я]* в сделку|создани[ея] сделки"),
    ("non_target_lead", "trash", r"\b(?:tresh|trash|мусор[а-я]*)\b"),
    ("non_target_lead", "invalid_lead", r"лев(?:ая|ые) заявк[аи]"),
    ("non_target_lead", "outside_target_audience", r"не наш[аи] ца|вне целевой аудитории"),
    ("non_target_lead", "small_company", r"маленьк[а-я]* компани[а-я]*|малые компании"),
    ("intermediate", "form_open", r"открыти[ея] формы|открыл[а-я]* форм[уы]"),
    ("intermediate", "quiz_start", r"начал[оа] квиза|старт квиза|\bquiz start\b"),
    ("intermediate", "quiz_complete", r"прохождени[ея] квиза|завершени[ея] квиза|\bquiz complete\b"),
    ("intermediate", "click", r"\bклик[аи]?\b|\bclick\b"),
    ("intermediate", "file_download", r"скачивани[ея] файла|\bdownload\b"),
    ("lead_submission", "submission",
     r"получени[ея] заявки|отправк[аи] заявки|заявка отправлена|заявка на демо|заказ звонка|успешная отправка формы|\blead submitted\b"),
)
_SCORE = re.compile(r"\bscore\s*(>=|<=|>|<|=|≥|≤)\s*(\d{1,8}(?:[.,]\d{1,8})?)(?![\d.,%])")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def decision(category, event, **details):
    return {"category": category, "event": event, **details}


def goal_settings(goal):
    """Project only a recognized exact event, never arbitrary conditions or URLs."""
    if goal.get("type") != "action":
        return {}
    conditions = goal.get("conditions")
    if (isinstance(conditions, list) and len(conditions) == 1 and isinstance(conditions[0], dict)
            and conditions[0].get("type") == "exact" and isinstance(conditions[0].get("url"), str)
            and conditions[0]["url"] in _TRIGGERS):
        return {"exact_event": conditions[0]["url"]}
    return {}


def report_group(value, status, structure):
    if value and value["category"] == "exclude":
        return "excluded"
    if status in {"automatic", "owner_confirmed"} and structure != "compound" and value:
        if value["category"] == "lead_submission":
            return "direct_conversions"
        if value["event"] == "moved_to_deal":
            return "deals"
    return "supplemental"


def suggest(goal):
    normalized = unicodedata.normalize("NFKC", goal["name"]).casefold().replace("_", " ")
    hints = [decision(category, event) for category, event, pattern in _HINTS if re.search(pattern, normalized)]
    if re.search(r"\bsolvai\b", normalized):
        thresholds = list(_SCORE.finditer(normalized))
        details = {}
        if len(thresholds) == 1:
            operator, threshold = thresholds[0].groups()
            details = {"operator": {"≥": ">=", "≤": "<="}.get(operator, operator),
                       "threshold": threshold.replace(",", ".")}
        hints.append(decision("predicted_quality", "solvai_score", **details))
    trigger = _TRIGGERS.get(goal.get("exact_event")) if goal["type"] == "action" else None
    if trigger:
        confirmed = decision(*trigger)
        if all(hint == confirmed for hint in hints):
            return "automatic", "configured_success_event", confirmed
        return "ambiguous", "configured_event_and_name_disagree", confirmed
    native_event = _OBSERVED_INTERMEDIATE.get(goal["type"])
    if native_event and all(hint["category"] == "intermediate" and hint["event"] in {native_event, "click"}
                            for hint in hints):
        return "automatic", "documented_goal_type", decision("intermediate", native_event)
    if len(hints) > 1:
        return "ambiguous", "multiple_name_hints", None
    hint = hints[0] if hints else None
    if goal["type"] == "step":
        return "ambiguous", "compound_steps_unverified", hint
    if native_event:
        return "ambiguous", "goal_type_and_name_disagree", hint
    if (hint and goal["type"] in {"action", "url"}
            and report_group(hint, "automatic", "unknown") == "supplemental"
            and (hint["category"] != "predicted_quality" or "threshold" in hint)):
        return "automatic", "supplemental_name_and_type", hint
    return "ambiguous", "missing_trigger_evidence" if hint else "insufficient_evidence", hint


def validate_decision(value):
    if not isinstance(value, dict) or value.get("event") not in _CATEGORIES.get(value.get("category"), ()):
        raise CRMError("Проверьте категорию и событие в решении владельца.")
    permitted = {"category", "event", "note"}
    if "note" in value and not isinstance(value["note"], str):
        raise CRMError("Комментарий к решению должен быть текстом.")
    if value["category"] == "predicted_quality":
        permitted |= {"operator", "threshold"}
        threshold = value.get("threshold")
        if (value.get("operator") not in {">=", "<=", ">", "<", "="} or not isinstance(threshold, str)
                or not re.fullmatch(r"-?\d{1,8}(?:\.\d{1,8})?", threshold)
                or not Decimal(threshold).is_finite()):
            raise CRMError("Для Solvai укажите проверенные оператор и порог score.")
    if value.keys() - permitted:
        raise CRMError("Неизвестное поле в решении владельца.")
    return value


def observations(report, counters):
    goals = {}
    unavailable = set()
    for counter in sorted(counters):
        key = str(counter)
        info = report["access"].get(key, {})
        if info.get("status") != "available" or not isinstance(info.get("goals"), list):
            unavailable.add(key)
            continue
        goals[key] = {}
        for goal in info["goals"]:
            goal_id = goal["id"]
            if (type(goal_id) is not int or goal_id < 1 or str(goal_id) in goals[key]
                    or not isinstance(goal.get("name"), str) or not isinstance(goal.get("type"), str)):
                raise CRMError("В сохранённой сверке найден некорректный или дублированный ID цели.")
            observed = {"name": goal["name"], "type": goal["type"]}
            if goal.get("exact_event") in _TRIGGERS:
                observed["exact_event"] = goal["exact_event"]
            observed.update(goal_settings(goal))
            goals[key][str(goal_id)] = observed
    return goals, unavailable


def build_dictionary(report, counters, previous, campaigns=None):
    observed, unavailable = observations(report, counters)
    if previous and previous.get("schema_version") != SCHEMA_VERSION:
        raise CRMError("Версия схемы справочника целей не поддерживается.")
    previous_counters = previous.get("counters", {})
    catalog = {}
    for key in sorted({str(counter) for counter in counters} | previous_counters.keys(), key=int):
        prior_goals = previous_counters.get(key, {}).get("goals", {})
        entries = {}
        seen = observed.get(key, {})
        for goal_id in sorted(seen.keys() | prior_goals.keys(), key=int):
            old = prior_goals.get(goal_id, {})
            if goal_id not in seen:
                entries[goal_id] = {**old, "status": "not_observed"}
                continue
            goal = seen[goal_id]
            status, reason, proposal = suggest(goal)
            entry = {"observed": goal, "status": status, "reason": reason, "proposal": proposal,
                     "decision": None, "structure": "compound" if goal["type"] == "step" else "unknown"}
            manual = old.get("decision")
            if manual is not None and old.get("observed") == goal:
                entry.update(status="owner_confirmed", reason="owner_decision", decision=validate_decision(manual))
            elif manual is not None:
                entry["previous_decision"] = validate_decision(manual)
            elif "previous_decision" in old:
                entry["previous_decision"] = old["previous_decision"]
            entry["report_group"] = report_group(entry["decision"] or proposal, entry["status"], entry["structure"])
            entries[goal_id] = entry
        catalog[key] = {
            "status": "observed" if key in observed else "goal_list_unavailable" if key in unavailable else "outside_policy",
            "goals": entries,
        }
    optimization = optimization_index(campaigns or {}, observed)
    result = {"schema_version": SCHEMA_VERSION, "rules_version": RULES_VERSION, "counters": catalog,
              "observation_hash": digest(observed), "aggregation": "per_counter_and_goal_only",
              "lead_quality_source": "crm", "optimization": optimization}
    return {**result, "revision": digest(result)}


def optimization_index(snapshot, observed):
    result = {}
    for rows in snapshot.get("candidates", {}).values():
        for row in rows:
            scoped = {str(counter) for counter in row["counter_ids"]} & observed.keys()
            campaign = result.setdefault(row["account"], {}).setdefault(str(row["campaign_id"]), {})
            for field in ("optimization_goal_ids", "priority_goal_ids"):
                if field not in row:
                    continue
                matches, unresolved = {}, []
                for goal_id in {str(value) for value in row[field]}:
                    counters = sorted(counter for counter in scoped if goal_id in observed[counter])
                    if len(counters) == 1:
                        matches.setdefault(counters[0], []).append(goal_id)
                    else:
                        unresolved.append(goal_id)
                campaign[field] = {"by_counter": {key: sorted(ids, key=int) for key, ids in matches.items()},
                                   "unresolved": sorted(unresolved, key=int)}
    return result


def stage_approvals(dictionary, report, counters, campaigns=None):
    checked = build_dictionary(report, counters, dictionary, campaigns)
    choices = {}
    for key, counter in checked["counters"].items():
        if counter["status"] != "observed":
            continue
        choices[key] = {}
        for goal_id, goal in counter["goals"].items():
            if goal["status"] == "not_observed":
                continue
            choices[key][goal_id] = "exclude" if goal["report_group"] == "excluded" else "diagnostic"
    return choices, checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    output = Path.home() / ".config/ai-performance-manager/auditor-next"
    path = output / DEFAULT_FILE
    try:
        if (output.is_symlink() or not output.is_dir() or output.stat().st_mode & 0o077
                or output.stat().st_uid != os.geteuid()):
            raise CRMError("Проверьте закрытый каталог auditor-next.")
        counters = counter_policy(_state_json(output / "metrika-policy.json"))
        report = _state_json(output / "routes-evidence.json")
        previous = _state_json(path) if path.exists() or path.is_symlink() else {}
        # A local edit is preserved by (counter ID, goal ID) and checked against the capture.
        snapshot = output / "routes-active-candidates.json"
        dictionary = build_dictionary(report, counters, previous, _state_json(snapshot) if snapshot.exists() else None)
        _save_json(path, dictionary)
        totals, groups = Counter(), Counter()
        for key, counter in dictionary["counters"].items():
            if counter["status"] == "goal_list_unavailable":
                print(f"Счётчик {key}: список целей отсутствует в сохранённой сверке.")
            for goal_id, goal in counter["goals"].items():
                totals[goal["status"]] += 1
                if goal["status"] != "not_observed":
                    groups[goal["report_group"]] += 1
                if goal["status"] == "ambiguous":
                    print(json.dumps({"счётчик": key, "цель": goal_id, **goal["observed"],
                                      "причина": goal["reason"], "предложение": goal["proposal"]},
                                     ensure_ascii=False))
        print("Сводка по целям:", dict(groups), "| неоднозначные:", totals["ambiguous"])
        print("Закрытый справочник:", path)
    except CRMError as exc:
        sys.exit(str(exc))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Проверка остановлена ({type(exc).__name__}). Проверьте локальные файлы.")


if __name__ == "__main__":
    main()
