"""Resume a closed control audit without repeating successful preflight checks."""

import argparse
import asyncio
import fcntl
import json
import logging
import os
import stat
import sys
import time
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from crm_audit_periods import Period, snapshot_coverage
from crm_leads import CRMError, _day
from crm_metrika_discover import _save_json, _state_json
from crm_preflight import check_direct, check_services
from crm_sheets import Settings, _report, read_crm_snapshot
from phase1_routing import REGISTRY_ENV


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class Checkpoint:
    def __init__(self, path, namespace):
        self.path = path
        self.namespace = namespace

    def _file(self, key):
        return self.path / (_digest([self.namespace, key]) + ".json")

    def read(self, key):
        try:
            return _state_json(self._file(key))
        except FileNotFoundError:
            return None

    def write(self, key, value):
        _save_json(self._file(key), value)

    def is_fresh(self, key, max_age):
        try:
            modified = self._file(key).lstat().st_mtime
        except FileNotFoundError:
            return False
        age = time.time() - modified
        return 0 <= age < max_age


class ReportCheckpoint(Checkpoint):
    """Apply freshness only to the API objects that can change between requests."""

    def __init__(self, path, namespace, *, recent):
        super().__init__(path, namespace)
        self.recent = recent

    def read(self, key):
        mutable_metadata = key[0] in {"direct_settings_current", "direct_settings_current_core", "landing_content_current",
                                     "direct_currency"}
        if mutable_metadata and not self.is_fresh(key, 24 * 3600):
            return None
        if self.recent and not mutable_metadata and not self.is_fresh(key, 3600):
            return None
        return super().read(key)


def progress(source, scope, status):
    print(f"[{source}] {scope}: {status}", flush=True)


def error_types(error):
    nested = getattr(error, "exceptions", ())
    if nested:
        return sorted({name for item in nested for name in error_types(item)})
    return [type(error).__name__]


def control_samples(coverage):
    rows = coverage["campaigns"]
    ready = next((row for row in rows if row["status"] == "ready"), None)
    partial = next((row for row in rows if ready and row["product"] == ready["product"]
                    and row["status"] == "partial"), None)
    if partial is None:
        partial = next((row for row in rows if row["status"] == "partial"), None)
    samples = {}
    for row in (ready, partial):
        if row:
            samples.setdefault(row["product"], []).append(row["campaign_id"])
    if not samples:
        raise CRMError("В исходном контроле нет контрольных кампаний.")
    return samples


async def run_control(settings, raw, original, coverage, directory, *, transport=None):
    period = Period(_day(original["date_from"]), _day(original["date_to"]))
    if period.as_dict() != {key: coverage[key] for key in ("date_from", "date_to")}:
        raise CRMError("Период журнала расходится с периодом подготовленного профиля.")
    print(f"[Контроль] Период {period.start.isoformat()} — {period.end.isoformat()}", flush=True)
    namespace = _digest([1, period.as_dict(), raw, settings.config, settings.source_configuration()[1]])
    crm_cache = Checkpoint(directory, [namespace, "crm"])
    state = crm_cache.read(("control-state",))
    if state is None:
        state = {"period": period.as_dict(), "direct": original.get("direct"),
                 "metrika": original.get("metrika") or {}, "cases": {}, "errors": {}}

    def save():
        crm_cache.write(("control-state",), state)
        _save_json(directory / "summary.json", state)

    async def limited(label, fn, seconds):
        progress(label, "контроль", "start")
        try:
            value = await asyncio.wait_for(fn(), timeout=seconds)
        except Exception as exc:
            state["errors"][label] = error_types(exc)
            progress(label, "контроль", "+".join(state["errors"][label]))
            save()
            return None
        state["errors"].pop(label, None)
        progress(label, "контроль", "done")
        return value

    if (state["direct"] or {}).get("passed"):
        progress("Директ", "проверка доступа", "reused")
    else:
        state["direct"] = await limited("Директ", lambda: check_direct(settings.registry, 8, transport=transport), 180)
        save()
    for project in sorted(set(settings.config["projects"].values())):
        previous = state["metrika"].get(project) or {}
        if previous.get("crm") == "configured" and previous.get("metrika_verified") == previous.get("metrika_scopes"):
            progress("Метрика", project, "reused")
            continue
        result = await limited(f"Метрика/{project}", lambda: check_services(
            settings, [project], period.end, transport=transport, include_roistat=False,
        ), 180)
        if result is not None:
            state["metrika"][project] = result[project]
        save()

    pending = {key: value for key, value in control_samples(coverage).items()
               if not state["cases"].get(key, {}).get("complete")}
    if pending:
        cfg, _, _ = settings.source_configuration()
        snapshot = await limited("CRM-срез", lambda: read_crm_snapshot(
            settings, cfg, period.start, period.end, transport, checkpoint=crm_cache, progress=progress,
        ), 240)
        state["crm_snapshot_available"] = snapshot is not None
        if snapshot is not None:
            manifest, _ = snapshot
            crm_period, zone, exported = manifest[1:4]
            today = datetime.now(zone).date()
            local_export = exported.astimezone(zone) if isinstance(exported, datetime) else exported
            state["crm_coverage"] = snapshot_coverage(period, *crm_period, local_export, today)
        save()
        if snapshot is not None:
            for project, ids in pending.items():
                cache = Checkpoint(directory, [namespace, "case", project, ids])
                result = await limited(f"Аудит/{project}", lambda: _report(
                    settings, {"project": project, **period.as_dict(), "campaign_ids": ids},
                    transport, snapshot=snapshot, checkpoint=cache, progress=progress, budget=210,
                    include_roistat=False,
                ), 225)
                if result is not None:
                    report = json.loads(result)
                    _save_json(directory / f"audit-{project}.json", report)
                    selection = report["attribution"]["campaign_selection"]
                    status = report["coverage"]
                    goal_report = report.get("metrika_goals", {})
                    goal_status = goal_report.get("status")
                    goals_pending = sum(row["status"] == "pending" for row in goal_report.get("goals", ()))
                    state["cases"][project] = {
                        "selection": selection["status"], "sources": status["ad_sources"],
                        "spend_available": status["campaign_spend_available"],
                        "source_failures": status.get("source_failures", []),
                        "goals": goal_status, "goal_rows_pending": goals_pending,
                        "complete": selection["status"] == "verified"
                                    and not status.get("source_failures")
                                    and goal_status != "timeout" and not goals_pending,
                    }
                save()
    counts = [result for result in state["metrika"].values() if result]
    verified, scopes = (sum(row.get(field, 0) for row in counts)
                        for field in ("metrika_verified", "metrika_scopes"))
    cases = state["cases"]
    state["passed"] = (
        bool((state["direct"] or {}).get("passed")) and state.get("crm_snapshot_available") is True
        and verified == scopes > 0 and not state["errors"]
        and all(cases.get(project, {}).get("complete") for project in control_samples(coverage))
        and any(case["spend_available"] for case in cases.values())
    )
    save()
    for project, case in cases.items():
        print(f"[Итог] {project}: {case['selection']}, {case['sources']}, расходы={case['spend_available']}, "
              f"незавершённых запросов={len(case['source_failures'])}")
    print(f"[Итог] Контроль: {'пройден' if state['passed'] else 'есть незавершённые проверки'}")
    print("[Итог] Закрытая сводка:", directory / "summary.json")
    return state


def private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise CRMError("Проверьте владельца и права 0700 закрытого каталога.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control", required=True, type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    try:
        private_dir(args.control)
        raw_path = Path(os.environ[REGISTRY_ENV])
        if raw_path.parent != args.control.parent:
            raise CRMError("Загрузите launch.env подготовленного профиля из каталога исходного контроля.")
        directory = args.control / "resume"
        directory.mkdir(mode=0o700, exist_ok=True)
        private_dir(directory)
        lock = os.open(directory / ".lock", os.O_CREAT | os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise CRMError("Файл блокировки не соответствует закрытому каталогу.")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CRMError("Контроль этого среза уже выполняется.") from None
            settings = Settings.from_env(os.environ)
            settings = replace(settings, config={**settings.config, "roistat_projects": {}}, roistat_tokens={})
            result = asyncio.run(run_control(
                settings, _state_json(raw_path), _state_json(args.control / "summary.json"),
                _state_json(args.control.parent / "coverage.json"), directory,
            ))
        finally:
            os.close(lock)
    except CRMError as exc:
        sys.exit(str(exc))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Проверка остановлена ({type(exc).__name__}).")
    sys.exit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
