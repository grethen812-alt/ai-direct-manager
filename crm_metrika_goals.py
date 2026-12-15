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
RULES_VERSION = "metrika-goals-v1"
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
_HINTS = (
    ("lead_quality", "mql", r"\bmql\b"),
    ("lead_quality", "moved_to_work", r"переход в работу|передан[а-я]* в работу|взят[а-я]* в работу"),
    ("lead_quality", "moved_to_deal", r"переход в сделку|перев[её]д[её]н[а-я]* в сделку|создани[ея] сделки"),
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
     r"получени[ея] заявки|отправк[аи] заявки|заявка отправлена|успешная отправка формы|\blead submitted\b"),
)
_SCORE = re.compile(r"\bscore\s*(>=|<=|>|<|=|≥|≤)\s*(\d{1,8}(?:[.,]\d{1,8})?)(?![\d.,%])")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def decision(category, event, **details):
    return {"category": category, "event": event, **details}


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
    native_event = _OBSERVED_INTERMEDIATE.get(goal["type"])
    if native_event and all(hint["category"] == "intermediate" and hint["event"] in {native_event, "click"}
                            for hint in hints):
        return "automatic", "documented_goal_type", decision("intermediate", native_event)
    if len(hints) > 1:
        return "needs_review", "multiple_name_hints", None
    if goal["type"] == "step":
        return "needs_review", "compound_steps_unverified", hints[0] if hints else None
    if native_event:
        return "needs_review", "goal_type_and_name_disagree", hints[0]
    return "needs_review", "name_hint_only" if hints else "insufficient_evidence", hints[0] if hints else None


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
            goals[key][str(goal_id)] = {"name": goal["name"], "type": goal["type"]}
    return goals, unavailable


def build_dictionary(report, counters, previous):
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
            elif old and old.get("observed") != goal:
                entry.update(status="needs_review", reason="goal_metadata_changed")
                if manual is not None:
                    entry["previous_decision"] = validate_decision(manual)
            elif old.get("reason") == "goal_metadata_changed":
                entry.update(status="needs_review", reason="goal_metadata_changed")
                if "previous_decision" in old:
                    entry["previous_decision"] = old["previous_decision"]
            entries[goal_id] = entry
        catalog[key] = {
            "status": "observed" if key in observed else "goal_list_unavailable" if key in unavailable else "outside_policy",
            "goals": entries,
        }
    result = {"schema_version": SCHEMA_VERSION, "rules_version": RULES_VERSION, "counters": catalog,
              "observation_hash": digest(observed), "aggregation": "per_counter_and_goal_only",
              "lead_quality_source": "crm"}
    return {**result, "revision": digest(result)}


def stage_approvals(dictionary, report, counters):
    checked = build_dictionary(report, counters, dictionary)
    if dictionary.get("observation_hash") != checked["observation_hash"]:
        raise CRMError("Обновите справочник по сохранённой сверке перед сборкой профиля.")
    choices = {}
    for key, counter in checked["counters"].items():
        if counter["status"] != "observed":
            continue
        choices[key] = {}
        for goal_id, goal in counter["goals"].items():
            if goal["status"] == "owner_confirmed":
                value = goal["decision"]
            elif goal["status"] == "automatic":
                value = goal["proposal"]
            else:
                continue
            choices[key][goal_id] = "exclude" if value["category"] == "exclude" else "diagnostic"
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
        dictionary = build_dictionary(report, counters, previous)
        _save_json(path, dictionary)
        totals = Counter()
        for key, counter in dictionary["counters"].items():
            if counter["status"] == "goal_list_unavailable":
                print(f"Счётчик {key}: список целей отсутствует в сохранённой сверке.")
            for goal_id, goal in counter["goals"].items():
                totals[goal["status"]] += 1
                if goal["status"] == "needs_review":
                    print(json.dumps({"счётчик": key, "цель": goal_id, **goal["observed"],
                                      "причина": goal["reason"], "предложение": goal["proposal"]},
                                     ensure_ascii=False))
        print("Сводка по целям:", dict(totals))
        print("Закрытый справочник:", path)
    except CRMError as exc:
        sys.exit(str(exc))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Проверка остановлена ({type(exc).__name__}). Проверьте локальные файлы.")


if __name__ == "__main__":
    main()
