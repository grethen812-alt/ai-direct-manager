"""Offline goal dictionary rules and compatibility with route staging."""

import unittest
from copy import deepcopy

from crm_leads import CRMError
from crm_metrika_goals import build_dictionary, stage_approvals


def goal(goal_id, name, kind="action"):
    return {"id": goal_id, "name": name, "type": kind}


def report(*goals):
    return {"access": {"101": {"status": "available", "goals": list(goals)}}}


class MetrikaGoalDictionaryTest(unittest.TestCase):
    def test_api_type_confirms_intermediate_but_generic_event_remains_a_hint(self):
        source = report(goal(10, "Клик: скачивание файла", "file"), goal(11, "MQL"),
                        goal(12, "Оплата", "payment_system"), goal(13, "MQL", "phone"),
                        goal(14, "Получение заявки", "step"))
        catalog = build_dictionary(source, {101}, {})
        entries = catalog["counters"]["101"]["goals"]
        self.assertEqual(entries["10"]["proposal"]["event"], "file_download")
        self.assertEqual(entries["10"]["status"], "automatic")
        self.assertEqual(entries["11"]["proposal"]["event"], "mql")
        self.assertEqual(entries["11"]["status"], "needs_review")
        self.assertEqual(entries["12"]["status"], "needs_review")
        self.assertEqual(entries["13"]["reason"], "goal_type_and_name_disagree")
        self.assertEqual(entries["14"]["structure"], "compound")
        self.assertEqual(catalog["aggregation"], "per_counter_and_goal_only")
        self.assertEqual(catalog["lead_quality_source"], "crm")

    def test_quality_events_trash_and_solvai_thresholds_stay_separate(self):
        source = report(goal(10, "MQL"), goal(11, "Переход в работу"), goal(12, "Переход в сделку"),
                        goal(13, "Tresh"), goal(14, "Solvai score >= 70"), goal(15, "Solvai score > 90"))
        entries = build_dictionary(source, {101}, {})["counters"]["101"]["goals"]
        self.assertEqual([entries[key]["proposal"]["event"] for key in ("10", "11", "12", "13")],
                         ["mql", "moved_to_work", "moved_to_deal", "trash"])
        self.assertEqual(entries["14"]["proposal"]["threshold"], "70")
        self.assertEqual(entries["15"]["proposal"]["operator"], ">")
        self.assertEqual(entries["15"]["proposal"]["threshold"], "90")

    def test_edit_is_preserved_and_changes_to_observed_goal_require_review(self):
        source = report(goal(10, "Заявка отправлена"))
        dictionary = build_dictionary(source, {101}, {})
        dictionary["counters"]["101"]["goals"]["10"]["decision"] = {
            "category": "lead_submission", "event": "submission",
        }
        approvals, saved = stage_approvals(dictionary, source, {101})
        self.assertEqual(approvals, {"101": {"10": "diagnostic"}})
        self.assertEqual(saved["counters"]["101"]["goals"]["10"]["status"], "owner_confirmed")
        self.assertNotEqual(dictionary["revision"], saved["revision"])
        changed = report(goal(10, "Переход в работу"))
        with self.assertRaises(CRMError):
            stage_approvals(saved, changed, {101})
        refreshed = build_dictionary(changed, {101}, saved)
        entry = refreshed["counters"]["101"]["goals"]["10"]
        self.assertEqual(entry["status"], "needs_review")
        self.assertEqual(entry["reason"], "goal_metadata_changed")
        self.assertIsNone(entry["decision"])
        self.assertEqual(entry["previous_decision"]["event"], "submission")
        self.assertEqual(build_dictionary(changed, {101}, refreshed), refreshed)

    def test_evidence_without_goal_list_does_not_count_as_confirmed(self):
        source = report(goal(10, "Скачать", "file"), goal(11, "Solvai score > 80"))
        source["access"]["102"] = {"status": "available", "goals_status": "unavailable"}
        source["access"]["103"] = {"status": "available", "goals": [goal(10, "Другая цель")]}
        catalog = build_dictionary(source, {101, 102, 103}, {})
        approvals, _ = stage_approvals(catalog, source, {101, 102, 103})
        self.assertEqual(approvals, {"101": {"10": "diagnostic"}, "103": {}})
        self.assertEqual(catalog["counters"]["102"]["status"], "goal_list_unavailable")
        changed = deepcopy(catalog)
        changed["counters"]["101"]["goals"]["11"]["decision"] = {
            "category": "predicted_quality", "event": "solvai_score",
        }
        with self.assertRaises(CRMError):
            stage_approvals(changed, source, {101, 102, 103})
