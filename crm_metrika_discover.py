"""Find Metrika routing candidates from authorized Direct campaigns locally."""

import argparse
import asyncio
import fcntl
import json
import logging
import os
import re
import stat
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from crm_ad_sources import ADS_CAMPAIGN_LIMIT, _scope_campaigns
from crm_leads import CRMError, _day
from crm_network import RETRY_DELAYS, temporary_network_error
from crm_sheets import Settings, _read_private_config, _unique_pairs
from phase1_readonly import (
    _DIRECT, _check_direct_result, _direct_headers, _direct_json, _http_client, _require_direct_cabinet,
)
from phase1_reports import MAX_RETRY_SECONDS
from phase1_routing import _DOMAIN, _PATH
from tools_direct_extra import request_with_retry

_COUNTER_FIELDS = {
    "TextCampaign": "TextCampaignFieldNames",
    "UnifiedCampaign": "UnifiedCampaignFieldNames",
    "CpmBannerCampaign": "CpmBannerCampaignFieldNames",
}
_LANDING_AD_FIELDS = (
    "TextAd", "ResponsiveAd", "TextImageAd", "TextAdBuilderAd",
    "CpcVideoAdBuilderAd", "CpmBannerAdBuilderAd", "CpmVideoAdBuilderAd",
)
_REQUEST_TIMEOUT = 15
_SCOPE_DEADLINE = 180
_ROUND_DELAYS = (10, 30)
_STATE_LIMIT = 16 * 1024 * 1024


class RetryableScope(CRMError):
    pass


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


async def _read_direct(request, label, progress):
    for attempt in range(len(RETRY_DELAYS) + 1):
        if progress is not None:
            progress(f"{label}: попытка {attempt + 1}/{len(RETRY_DELAYS) + 1}")
        try:
            return await asyncio.wait_for(request(), timeout=_REQUEST_TIMEOUT)
        except (asyncio.TimeoutError, httpx.RequestError) as exc:
            if not temporary_network_error(exc):
                raise CRMError(f"{label}: сетевой сбой ({type(exc).__name__})") from None
            if attempt == len(RETRY_DELAYS):
                raise RetryableScope(f"{label}: сетевой сбой ({type(exc).__name__})") from None
            if progress is not None:
                progress(f"{label}: {type(exc).__name__}, повтор через {RETRY_DELAYS[attempt]} с.")
            await asyncio.sleep(RETRY_DELAYS[attempt])
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            error = RetryableScope if code in {429, 500, 502, 503, 504} else CRMError
            raise error(f"{label}: HTTP {code}") from None
        except CRMError as exc:
            raise CRMError(f"{label}: {exc}") from None
        except Exception as exc:
            raise CRMError(f"{label}: ответ отклонён ({type(exc).__name__})") from None


async def _landing_ads_page(client, url, headers, params):
    response = await request_with_retry(
        client, url, headers=headers, json_body={"method": "get", "params": params},
        timeout=_REQUEST_TIMEOUT, max_wait=MAX_RETRY_SECONDS,
    )
    if response.status_code in {429, 500, 502, 503, 504}:
        response.raise_for_status()
    try:
        payload = response.json()
    except ValueError:
        response.raise_for_status()
        raise CRMError("Ads.get: неожиданный формат ответа") from None
    if isinstance(payload, dict) and "error" in payload:
        error = payload["error"]
        code = error.get("error_code") if isinstance(error, dict) else None
        if type(code) is int:
            raise CRMError(f"Ads.get: ошибка API {code}")
        raise CRMError("Ads.get: ошибка API без числового кода")
    response.raise_for_status()
    if not isinstance(payload, dict) or not isinstance(payload.get("result"), dict):
        raise CRMError("Ads.get: неожиданный формат ответа")
    return payload


async def discovery_for_scope(scope, items, transport, progress=None):
    headers = _direct_headers(scope)
    await _read_direct(
        lambda: _require_direct_cabinet(scope, headers, transport, max_wait=MAX_RETRY_SECONDS),
        "Проверка кабинета", progress,
    )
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
            params = {
                "FieldNames": ["Id", "Type", "State"], "SelectionCriteria": {"Ids": batch},
                **{field: ["CounterIds"] for field in _COUNTER_FIELDS.values()},
            }
            response = await _read_direct(
                lambda: _direct_json(url, headers, params, client, max_wait=MAX_RETRY_SECONDS),
                f"Счётчики кампаний, пачка {offset // 100 + 1}", progress,
            )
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
    for offset in range(0, len(ordered), ADS_CAMPAIGN_LIMIT):
        batch = ordered[offset:offset + ADS_CAMPAIGN_LIMIT]
        page_offset = 0
        async with _http_client(url, headers, operation="get", transport=transport, direct_campaigns=batch) as client:
            while True:
                params = {
                    "FieldNames": ["Id", "CampaignId"],
                    **{name + "FieldNames": ["Href"] for name in _LANDING_AD_FIELDS},
                    "SelectionCriteria": {"CampaignIds": batch},
                    "Page": {"Offset": page_offset, "Limit": 500},
                }
                response = await _read_direct(
                    lambda: _landing_ads_page(client, url, headers, params),
                    f"Посадочные страницы, пачка {offset // ADS_CAMPAIGN_LIMIT + 1}, смещение {page_offset}", progress,
                )
                _check_direct_result(response, "ads", batch)
                rows = response["result"]["Ads"]
                for ad in rows:
                    item = campaigns[ad["CampaignId"]]
                    if item["ad_ids"] and str(ad["Id"]) not in item["ad_ids"]:
                        continue
                    entry = entries[ad["CampaignId"]]
                    pages = {landing_page((ad.get(name) or {}).get("Href"))
                             for name in _LANDING_AD_FIELDS} - {None}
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


def _state_json(path):
    return json.loads(_read_private_config(path, _STATE_LIMIT), object_pairs_hook=_unique_pairs)


def _save_json(path, value):
    body = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(body) > _STATE_LIMIT:
        raise CRMError("Промежуточный файл превышает лимит размера.")
    descriptor, temporary = tempfile.mkstemp(prefix=".metrika-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(body)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _scope_signature(tasks, day):
    inputs = []
    for key, (scope, items) in sorted(tasks.items()):
        inputs.append([key, scope.client_id, scope.login, scope.valid_from.isoformat(),
                       scope.valid_to.isoformat(), items])
    return sha256(json.dumps([1, day.isoformat(), inputs], sort_keys=True).encode()).hexdigest()


def _load_checkpoint(path, signature, tasks):
    if path is None:
        return {}
    try:
        state = _state_json(path)
    except FileNotFoundError:
        return {}
    if state["signature"] != signature:
        raise CRMError("Закрытая конфигурация или дата изменились. Укажите новый файл состояния.")
    completed = state["completed"]
    for key, record in completed.items():
        if key not in tasks or not isinstance(record["captured_at"], str):
            raise CRMError("Промежуточный файл не соответствует областям доступа.")
        expected = sorted((item["account"], int(item["campaign_id"])) for item in tasks[key][1])
        actual = sorted((row["account"], row["campaign_id"]) for row in record["entries"])
        if actual != expected:
            raise CRMError("Промежуточный файл содержит неожиданный набор кампаний.")
    return completed


async def _run_scopes(tasks, completed, failures, checkpoint, signature, progress, delays, transport):
    available = {key: value for key, value in tasks.items() if key not in completed}
    for round_index in range(len(delays) + 1):
        next_round = {}
        for key, (scope, items) in available.items():
            def emit(message):
                if progress is not None:
                    progress(f"[Метрика] {key}: {message}")

            emit(f"начало, кампаний {len(items)}")
            try:
                rows = await asyncio.wait_for(
                    discovery_for_scope(scope, items, transport=transport, progress=emit if progress else None),
                    timeout=_SCOPE_DEADLINE,
                )
            except (asyncio.TimeoutError, RetryableScope) as exc:
                reason = "Истёк лимит проверки кабинета" if isinstance(exc, asyncio.TimeoutError) else str(exc)
                failures[key] = reason
                next_round[key] = (scope, items)
                emit(reason)
            except Exception as exc:
                reason = str(exc) if isinstance(exc, CRMError) else f"Результат отклонён ({type(exc).__name__})"
                failures[key] = reason
                emit(reason)
            else:
                completed[key] = {"captured_at": datetime.now(timezone.utc).isoformat(), "entries": rows}
                if checkpoint is not None:
                    _save_json(checkpoint, {"signature": signature, "completed": completed})
                failures.pop(key, None)
                emit("завершено")
        if not next_round or round_index == len(delays):
            break
        if progress is not None:
            progress(f"[Метрика] Незавершённых областей: {len(next_round)}. Повтор через {delays[round_index]} с.")
        await asyncio.sleep(delays[round_index])
        available = next_round


async def discover(settings, day, *, transport=None, progress=None, checkpoint=None, deadline=None, delays=()):
    if settings.registry is None:
        raise CRMError("Загрузите отдельное окружение аудитора.")
    proposals, totals, failures, tasks = defaultdict(list), {}, {}, {}
    projects = sorted({item["project"] for item in settings.config["campaigns"]})
    for project in projects:
        try:
            groups = _scope_campaigns(settings.config, settings.registry, project, day, day)
        except ValueError:
            totals[project] = {"unavailable_scope": True}
            failures[project] = "Маршруты кампаний не покрывают заданную дату"
            if progress is not None:
                progress(f"[Метрика] {project}: {failures[project]}")
            continue
        totals[project] = Counter(campaigns=sum(map(len, groups.values())))
        for name, items in groups.items():
            tasks[f"{project}/{name}"] = (settings.registry.scopes[name], items)
    signature = _scope_signature(tasks, day)
    completed = _load_checkpoint(checkpoint, signature, tasks)
    resumed = len(completed)
    if resumed and progress is not None:
        progress(f"[Метрика] Восстановлены завершённые области: {resumed}.")
    try:
        await asyncio.wait_for(
            _run_scopes(tasks, completed, failures, checkpoint, signature, progress, delays, transport),
            timeout=deadline,
        )
        deadline_reached = False
    except asyncio.TimeoutError:
        deadline_reached = True
    for key, (_scope, items) in tasks.items():
        project = key.split("/", 1)[0]
        if key not in completed:
            failures.setdefault(key, "Сбор не завершён в пределах общего лимита")
            totals[project]["failed_campaigns"] += len(items)
            continue
        stamp = completed[key]["captured_at"]
        proposals[project].extend({**row, "observed_at": stamp} for row in completed[key]["entries"])
    for project, rows in proposals.items():
        for row in rows:
            counters, pages = row["counter_ids"], row["entry_pages"]
            totals[project]["with_counter_and_landing"] += bool(counters and pages)
            totals[project]["with_multiple_candidates"] += len(counters) > 1 or len(pages) > 1
            totals[project]["without_counter"] += not counters
            totals[project]["without_landing"] += not pages
            totals[project]["with_unresolved_destinations"] += bool(row["unresolved_destinations"])
    return {"state": "incomplete" if failures else "review_required", "summary": totals,
            "signature": signature, "resumed_scopes": resumed, "deadline_reached": deadline_reached,
            "candidates": dict(proposals), "failures": failures}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=_day, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--progress", action="store_true")
    parser.add_argument("--deadline", type=int, default=420)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        if not args.output.is_absolute():
            raise CRMError("Укажите абсолютный путь к новому закрытому файлу.")
        checkpoint = args.checkpoint or args.output.with_suffix(".checkpoint.json")
        if not checkpoint.is_absolute() or checkpoint == args.output:
            raise CRMError("Укажите отдельный абсолютный путь к файлу состояния.")
        if not 1 <= args.deadline <= 900:
            raise CRMError("Укажите общий лимит сбора от 1 до 900 секунд.")
        if args.progress:
            print("[Метрика] Начало сбора кандидатов из Директа.", flush=True)
        progress = (lambda message: print(message, flush=True)) if args.progress else None
        lock_path = checkpoint.with_suffix(checkpoint.suffix + ".lock")
        with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "w") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise CRMError("Проверьте права файла блокировки.")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CRMError("Сбор с этим файлом состояния уже запущен.") from None
            result = asyncio.run(discover(
                Settings.from_env(os.environ), args.day, progress=progress,
                checkpoint=checkpoint, deadline=args.deadline, delays=_ROUND_DELAYS,
            ))
            try:
                old_output = _state_json(args.output)
            except FileNotFoundError:
                pass
            else:
                if old_output.get("signature") != result["signature"]:
                    raise CRMError("Файл результатов относится к другой задаче. Укажите новый путь.")
            _save_json(args.output, result)
    except CRMError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        sys.exit("Проверьте закрытую конфигурацию и путь вывода.")
    print(json.dumps({"state": result["state"], "products": result["summary"],
                      "resumed_scopes": result["resumed_scopes"], "deadline_reached": result["deadline_reached"],
                      "failures": result["failures"]}, ensure_ascii=False, indent=2))
    if result["failures"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
