"""Подготовить отдельную конфигурацию аудитора и проверить доступ к Метрике."""

import argparse
import asyncio
import copy
import logging
import os
import re
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import httpx

from crm_initialize import exported_token
from crm_leads import CRMError
from crm_metrika_discover import _save_json, _state_json
from crm_metrika_verify import credentials, request, token_for_counter
from phase1_readonly import (
    MAX_RETRY_SECONDS, UpstreamError, _DIRECT, _direct_headers, _direct_json, _http_client,
    _require_direct_cabinet, _tls_context,
)
from phase1_routing import PROFILE_ENV, REGISTRY_ENV, Registry


def counter_policy(policy):
    current = policy["current"]
    overrides = policy["account_counters"]
    historical = policy["historical"]
    excluded = set(policy["excluded"])
    ids = {counter for values in current.values() for counter in values}
    historical_ids = {row["counter"] for row in historical}
    if (not ids or any(type(counter) is not int or counter <= 0 for counter in ids | historical_ids | excluded)
            or ids & (historical_ids | excluded) or historical_ids & excluded
            or any(not values or len(values) != len(set(values)) for values in current.values())
            or any(not set(item["counters"]) <= set(current[item["product"]]) for item in overrides.values())):
        raise CRMError("Проверьте текущие, исторические и исключённые счётчики.")
    return ids


def candidate_plan(policy, snapshot):
    counter_policy(policy)
    plan = []
    for project, rows in snapshot["candidates"].items():
        permitted = set(policy["current"].get(project, ()))
        for row in rows:
            override = policy["account_counters"].get(row["account"])
            if override is not None:
                if override["product"] != project:
                    raise CRMError("Кабинет найден в другом продукте.")
                permitted_for_account = permitted & set(override["counters"])
            else:
                permitted_for_account = permitted
            counters = sorted(set(row["counter_ids"]) & permitted_for_account)
            if counters and row["entry_pages"]:
                plan.append({"product": project, "account": row["account"], "campaign_id": row["campaign_id"],
                             "counter_ids": counters, "entry_pages": row["entry_pages"],
                             "unresolved_destinations": row["unresolved_destinations"]})
    return plan


async def campaigns_for_new_account(record, token, *, transport=None):
    account = SimpleNamespace(client_id=record["client_id"], direct_token=token, login="")
    headers = _direct_headers(account)
    await request(lambda: _require_direct_cabinet(
        account, headers, transport, max_wait=MAX_RETRY_SECONDS), "[Директ] Проверка нового кабинета", print)
    url = f"{_DIRECT}/v501/campaigns"
    ids, offset = set(), 0
    async with _http_client(url, headers, operation="get", transport=transport) as client:
        for index in range(100):
            query = {"SelectionCriteria": {}, "FieldNames": ["Id"],
                     "Page": {"Offset": offset, "Limit": 1000}}
            result = (await request(lambda: _direct_json(
                url, headers, query, client, max_wait=MAX_RETRY_SECONDS),
                f"[Директ] Новый кабинет, страница {index + 1}", print))["result"]
            rows = result["Campaigns"]
            page = {row["Id"] for row in rows}
            if len(page) != len(rows) or ids & page or any(type(value) is not int or value < 1 for value in page):
                raise CRMError("API вернул неверный или повторный ID кампании.")
            ids.update(page)
            if "LimitedBy" not in result:
                if ids:
                    return sorted(ids)
                break
            next_offset = result["LimitedBy"]
            if type(next_offset) is not int or next_offset <= offset or not rows:
                break
            offset = next_offset
    raise CRMError("Получить полный непустой каталог нового кабинета не удалось.")


def extend_direct(registry, alias, account, ids, base_profile):
    staged = copy.deepcopy(registry)
    key, profile = f"{alias}-direct", "auditor-direct-next"
    if (alias in staged["accounts"] or key in staged["scopes"] or profile in staged["profiles"]
            or any(row["client_id"] == account["client_id"] for row in staged["accounts"].values())):
        raise CRMError("Новый кабинет или его ClientId уже присутствует в исходном реестре.")
    old_scopes = staged["profiles"][base_profile]
    staged["accounts"][alias] = account
    staged["scopes"][key] = {
        "account": alias, "campaign_ids": ids, "counters": {},
        "valid_from": max(staged["scopes"][name]["valid_from"] for name in old_scopes),
    }
    staged["profiles"][profile] = [*old_scopes, key]
    return staged, profile


async def check_counters(policy, token_file):
    tokens = credentials({}, [token_file])
    if len(tokens) != 1:
        raise CRMError("В auditor-metrika.env ожидается один токен Метрики.")
    statuses = {}
    async with httpx.AsyncClient(
        verify=_tls_context(), trust_env=False, follow_redirects=False, timeout=10,
    ) as client:
        for counter in sorted(counter_policy(policy)):
            print(f"[Метрика] Счётчик {counter}", flush=True)
            _, status = await token_for_counter(client, counter, tokens, print)
            statuses[str(counter)] = status
    return statuses


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "metrika", "direct"))
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--new-account")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    root = Path.home() / ".config/ai-performance-manager"
    output = root / "auditor-next"
    try:
        if output.is_symlink() or not output.is_dir() or output.stat().st_mode & 0o077:
            raise CRMError("Ожидается закрытый каталог auditor-next с правами 0700.")
        policy = _state_json(args.policy)
        current = counter_policy(policy)
        if args.action == "plan":
            snapshot = _state_json(root / "metrika-first-run/active-candidates.json")
            rows = candidate_plan(policy, snapshot)
            _save_json(output / "metrika-candidates.json", {
                "policy": policy, "candidates": rows, "aggregation": "separate_per_counter",
                "state": "pending_access_and_route_verification",
            })
            print(f"Текущих счётчиков: {len(current)}. Кандидаты по продуктам:",
                  dict(Counter(row["product"] for row in rows)))
        elif args.action == "metrika":
            statuses = asyncio.run(asyncio.wait_for(check_counters(policy, root / "auditor-metrika.env"), 480))
            _save_json(output / "metrika-access.json", statuses)
            print("Доступ к текущим счётчикам:", dict(Counter(statuses.values())))
        else:
            alias = args.new_account
            if not alias or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", alias) or alias not in policy["account_counters"]:
                raise CRMError("Укажите подтверждённый новый кабинет.")
            folder = root / "auditor-direct-accounts" / alias
            record = _state_json(folder / "account.json")
            if record["alias"] != alias or record["product"] != policy["account_counters"][alias]["product"]:
                raise CRMError("Запись нового кабинета не соответствует согласованному продукту.")
            old_account = record["account"]
            if old_account.get("login"):
                raise CRMError("Для нового кабинета нужен токен представителя без Client-Login.")
            ref = f"YD_PHASE1_SECRET_DIRECT_{alias.upper().replace('-', '_')}"
            token = exported_token(folder / "token.env", old_account["token_env"])
            source = Path(os.environ[REGISTRY_ENV])
            base = _state_json(source)
            if alias in base["accounts"] or any(
                row["client_id"] == old_account["client_id"] for row in base["accounts"].values()
            ):
                raise CRMError("Кабинет уже присутствует в исходном реестре.")
            ids = asyncio.run(asyncio.wait_for(campaigns_for_new_account(
                {"client_id": old_account["client_id"]}, token), 180))
            staged, profile = extend_direct(base, alias, {"client_id": old_account["client_id"], "token_env": ref},
                                            ids, os.environ[PROFILE_ENV])
            with tempfile.TemporaryDirectory(prefix=".direct-", dir=output) as directory:
                pending = Path(directory) / "registry.json"
                _save_json(pending, staged)
                Registry.from_env({**os.environ, REGISTRY_ENV: str(pending), PROFILE_ENV: profile, ref: token})
                pending.replace(output / "registry.json")
            print(f"Отдельный реестр проверен. Кабинетов: {len(staged['accounts'])}. "
                  f"Кампаний нового кабинета: {len(ids)}.")
    except FileNotFoundError:
        parser.exit(1, "Отсутствует локальный файл конфигурации или авторизации для этого шага.\n")
    except CRMError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, KeyError, TypeError, ValueError, UpstreamError, httpx.HTTPError, asyncio.TimeoutError) as exc:
        parser.exit(1, f"Проверка остановлена ({type(exc).__name__}).\n")


if __name__ == "__main__":
    main()
