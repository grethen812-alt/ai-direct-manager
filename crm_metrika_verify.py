"""Verify active-campaign Metrika candidates without changing the auditor registry."""

import argparse
import asyncio
import fcntl
import json
import logging
import os
import re
import shlex
import stat
import sys
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import httpx

from crm_ad_sources import _scope_campaigns
from crm_leads import CRMError, _day
from crm_metrika_discover import _save_json, _state_json, landing_page
from crm_network import RETRY_DELAYS, retry_read
from crm_sheets import Settings, _read_private_config
from phase1_readonly import UpstreamError, _METRIKA, _metrika_report, _tls_context
from phase1_reports import report_arguments
from phase1_routing import Counter as AccessCounter


_BLOCKED = {"access_denied", "counter_access_unavailable", "statistics_unavailable", "credentials_unavailable"}
_TOKEN_VALUE = re.compile(r"[!-~]{1,2048}")
_TOKEN_NAME = re.compile(r"(?:YD_PHASE1_SECRET_METRIKA|YD_METRIKA_TOKEN)(?:_[A-Z0-9_]+)?")


def credentials(env, files):
    values = {name: value for name, value in env.items() if _TOKEN_NAME.fullmatch(name)}
    for path in files:
        for line in _read_private_config(path, 65536).decode().splitlines():
            match = re.fullmatch(r"export ([A-Z0-9_]+)=(.*)", line)
            if match and _TOKEN_NAME.fullmatch(match[1]):
                parts = shlex.split(match[2])
                if len(parts) != 1 or not _TOKEN_VALUE.fullmatch(parts[0]):
                    raise CRMError("Проверьте формат сохранённого токена Метрики.")
                values.setdefault(match[1], parts[0])
    unique = {}
    for name, value in sorted(values.items()):
        if not _TOKEN_VALUE.fullmatch(value):
            raise CRMError("Проверьте формат переменной токена Метрики.")
        unique.setdefault(value, name)
    return [(name, value) for value, name in unique.items()]


def allowed_campaigns(settings, start, end):
    if settings.registry is None:
        raise CRMError("Загрузите закрытое окружение аудитора.")
    return {
        (project, item["account"], int(item["campaign_id"])): settings.registry.scopes[scope_name]
        for project in sorted({item["project"] for item in settings.config["campaigns"]})
        for scope_name, items in _scope_campaigns(settings.config, settings.registry, project, start, end).items()
        for item in items
    }


def candidate_rows(source, allowed):
    if (source.get("state") != "review_required" or source.get("mode") != "active"
            or source.get("failures") or source.get("deadline_reached")):
        raise CRMError("Нужен завершённый файл кандидатов активных кампаний.")
    if set(source["summary"]) != {key[0] for key in allowed} or not set(source["candidates"]) <= set(source["summary"]):
        raise CRMError("Файл кандидатов не покрывает все продукты аудитора.")
    rows = []
    seen = set()
    for product, entries in sorted(source["candidates"].items()):
        for row in entries:
            campaign_id, account = row["campaign_id"], row["account"]
            key = product, account, campaign_id
            if type(campaign_id) is not int or key not in allowed or key in seen or row.get("state") != "ON":
                raise CRMError("Кандидат не входит в разрешённую активную выборку.")
            seen.add(key)
            counters = sorted(set(row["counter_ids"]))
            if not all(type(counter_id) is int and counter_id > 0 for counter_id in counters):
                raise CRMError("Некорректный счётчик в файле кандидатов.")
            pages = sorted({(page["domain"], page["path"]) for page in row["entry_pages"]})
            if any(landing_page(f"https://{domain}{path}") != (domain, path) for domain, path in pages):
                raise CRMError("В файле кандидатов есть некорректный домен или путь.")
            unresolved = row["unresolved_destinations"]
            if type(unresolved) is not int or unresolved < 0:
                raise CRMError("Некорректный признак неопределённых посадочных.")
            rows.append((key, counters, pages, unresolved))
    for product, item in source["summary"].items():
        if sum(key[0] == product for key in seen) != item.get("selected_campaigns", 0):
            raise CRMError("Число активных кампаний расходится со сводкой кандидатов.")
    return rows


async def request(operation, label, progress):
    attempt = 0

    async def read():
        nonlocal attempt
        attempt += 1
        progress(f"{label}: попытка {attempt}/{len(RETRY_DELAYS) + 1}")
        return await operation()

    return await retry_read(read, attempt_timeout=12)


async def token_for_counter(client, counter_id, tokens, progress):
    if not tokens:
        return None, "credentials_unavailable"
    errors = set()
    for name, token in tokens:
        async def read():
            response = await client.get(
                f"{_METRIKA}/management/v1/counter/{counter_id}", headers={"Authorization": f"OAuth {token}"},
            )
            response.raise_for_status()
            identity = response.json()["counter"]["id"]
            if type(identity) is not int or identity != counter_id:
                raise ValueError
            return name, token

        try:
            return await request(read, "Доступ к счётчику", progress), "available"
        except httpx.HTTPStatusError as exc:
            errors.add("access_denied" if exc.response.status_code in {401, 403, 404} else "counter_access_unavailable")
        except (httpx.RequestError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
            errors.add("counter_access_unavailable")
    return None, "counter_access_unavailable" if "counter_access_unavailable" in errors else "access_denied"


async def observed_visits(scope, campaign, counter_id, token, landing, start, end, transport, *, empty_is_unknown=False):
    counter = AccessCounter(counter_id, token, frozenset())
    scoped = replace(scope, campaign_ids=(campaign,), entry_urls=(), entry_pages=(landing,))
    args = report_arguments({
        "date1": start.isoformat(), "date2": end.isoformat(), "metrics": ["ym:s:visits"],
        "limit": 1, "campaign_ids": [campaign], "counter_id": counter_id, "accuracy": "full",
    }, direct=False)
    data = json.loads(await _metrika_report(
        counter_id, {"Authorization": f"OAuth {token}"}, transport, scoped.scope_metrika(args, counter),
    ))
    if data["sampled"] or data.get("total_rows_rounded") or data["pagination"]["next_offset"] is not None:
        raise ValueError
    if empty_is_unknown and not data["data"]:
        return None
    return any(row["metrics"][0] > 0 for row in data["data"])


async def verify(settings, source, start, end, tokens, output, *, transport=None, progress=lambda _: None, deadline=300):
    allowed = allowed_campaigns(settings, start, end)
    rows = candidate_rows(source, allowed)
    signature = sha256(json.dumps([
        start.isoformat(), end.isoformat(), rows,
        [(key, allowed[key].client_id) for key, *_ in rows],
    ], ensure_ascii=False).encode()).hexdigest()
    results = {}
    if output.exists() or output.is_symlink():
        previous = _state_json(output)
        if previous["signature"] != signature:
            raise CRMError("Файл проверки относится к другой выборке или периоду.")
        results = {
            (row["product"], row["account"], row["campaign_id"]): row for row in previous["results"]
            if row["status"] not in _BLOCKED | {"pending", "no_complete_visit_evidence"}
        }
    unknown_keys = set(results) - {key for key, *_ in rows}
    if unknown_keys:
        raise CRMError("Файл проверки содержит кампании за пределами выборки.")

    deadline_reached = False

    def summary():
        products = {name: Counter(active=item.get("selected_campaigns", 0))
                    for name, item in source["summary"].items()}
        all_results = []
        for key, counters, pages, unresolved in rows:
            row = results.get(key) or {
                "product": key[0], "account": key[1], "campaign_id": key[2], "status": "pending",
            }
            products[key[0]][row["status"]] += 1
            all_results.append(row)
        return {"signature": signature, "date_from": start.isoformat(), "date_to": end.isoformat(),
                "deadline_reached": deadline_reached, "summary": products, "results": all_results,
                "needs_confirmation": [row for row in all_results if row["status"] == "ambiguous"]}

    async def run():
        available = {}
        async with httpx.AsyncClient(
            timeout=10, verify=_tls_context(), trust_env=False, follow_redirects=False, transport=transport,
        ) as client:
            for index, (key, counters, pages, unresolved) in enumerate(rows, 1):
                product, account, campaign = key
                if key in results:
                    continue
                progress(f"[Метрика] {product} / {account}: {index}/{len(rows)}")
                entry = {"product": product, "account": account, "campaign_id": campaign,
                         "counter_ids": counters,
                         "entry_pages": [{"domain": domain, "path": path} for domain, path in pages]}
                if not counters or not pages:
                    status = "missing_candidates"
                elif len(counters) > 1 or unresolved:
                    status = "ambiguous"
                    entry["reason"] = "multiple_counters" if len(counters) > 1 else "unresolved_destinations"
                else:
                    counter_id = counters[0]
                    if counter_id not in available:
                        available[counter_id] = await token_for_counter(client, counter_id, tokens, progress)
                    selected, status = available[counter_id]
                    if selected is not None:
                        name, token = selected
                        try:
                            positive = []
                            for index, page in enumerate(pages, 1):
                                if await request(
                                    lambda: observed_visits(allowed[key], campaign, counter_id, token,
                                                            page, start, end, transport),
                                    f"Посадочная {index}/{len(pages)}", progress,
                                ):
                                    positive.append(page)
                        except (httpx.HTTPError, asyncio.TimeoutError, UpstreamError, ValueError, KeyError, TypeError):
                            status = "statistics_unavailable"
                        else:
                            status = "verified" if len(positive) == len(pages) else "no_complete_visit_evidence"
                            if status == "verified":
                                entry["token_env"] = name
                entry["status"] = status
                results[key] = entry
                _save_json(output, summary())
                progress(f"[Метрика] {product} / {account}: {status}")

    try:
        await asyncio.wait_for(run(), timeout=deadline)
    except asyncio.TimeoutError:
        deadline_reached = True
        progress("[Метрика] Общий лимит достигнут. Оставшиеся кампании отмечены pending.")
    result = summary()
    _save_json(output, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--date-from", type=_day, required=True)
    parser.add_argument("--date-to", type=_day, required=True)
    parser.add_argument("--token-file", type=Path, action="append", default=[])
    parser.add_argument("--deadline", type=int, default=300)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        if (not args.input.is_absolute() or not args.output.is_absolute()
                or args.input.resolve() == args.output.resolve()):
            raise CRMError("Укажите отдельные абсолютные пути к файлу кандидатов и результату.")
        if args.date_from > args.date_to or (args.date_to - args.date_from).days > 30 or not 1 <= args.deadline <= 900:
            raise CRMError("Проверьте период сверки (до 31 дня) и общий лимит (1–900 секунд).")
        lock = args.output.with_suffix(args.output.suffix + ".lock")
        with os.fdopen(os.open(lock, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "w") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise CRMError("Проверьте права файла блокировки.")
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CRMError("Проверка с этим выходным файлом уже запущена.") from None
            result = asyncio.run(verify(
                Settings.from_env(os.environ), _state_json(args.input), args.date_from, args.date_to,
                credentials(os.environ, args.token_file), args.output,
                progress=lambda text: print(text, flush=True), deadline=args.deadline,
            ))
    except CRMError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, TypeError, KeyError):
        sys.exit("Проверьте закрытые файлы, доступы и согласованный период.")
    print(json.dumps({"products": result["summary"], "ambiguous": len(result["needs_confirmation"]),
                      "deadline_reached": result["deadline_reached"]},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
