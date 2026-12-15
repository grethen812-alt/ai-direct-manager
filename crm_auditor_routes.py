"""Сбор доказательств и подготовка закрытой копии маршрутов аудитора."""

import argparse
import asyncio
import fcntl
import logging
import os
import shlex
import stat
import sys
import tempfile
from collections import Counter
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from crm_ad_sources import _scope_campaigns
from crm_auditor_stage import candidate_plan, counter_policy, local_record, staging_registry
from crm_initialize import exported_token
from crm_leads import CRMError, _day, validate_config
from crm_metrika_discover import _save_json, _state_json, discover
from crm_metrika_goals import DEFAULT_FILE, build_dictionary, stage_approvals
from crm_metrika_review import review, review_signature
from crm_metrika_route_evidence import assess_pairs, campaign_start_dates, finding_index
from crm_metrika_verify import allowed_campaigns, candidate_rows, credentials
from crm_network import RETRY_DELAYS
from crm_sheets import Settings, _CONFIG_ENV, _GOAL_DICTIONARY_ENV
from phase1_routing import PROFILE_ENV, REGISTRY_ENV, Registry, _MAX_FILTER_CONDITIONS


_PROFILE = "auditor-routes"
_TOKEN_REF = "YD_PHASE1_SECRET_METRIKA_AUDITOR"
_TIMEZONE = ZoneInfo("Europe/Moscow")
_GOAL_ROLES = {"business_conversion", "optimization", "diagnostic", "exclude"}


def expanded_settings(root, output, policy, environment):
    source = Settings.from_env(environment)
    path = output / "registry.json"
    base = _state_json(Path(environment[REGISTRY_ENV]))
    registry, profile = staging_registry(base, environment[PROFILE_ENV], path)
    if profile != "auditor-direct-next":
        raise CRMError("Не найден подготовленный расширенный реестр аудитора.")
    bindings = registry["scopes"]
    old_accounts = {row["account"] for row in source.config["campaigns"]}
    known_ids = {row["campaign_id"] for row in source.config["campaigns"]}
    campaigns = list(source.config["campaigns"])
    exports = []
    for scope in registry["profiles"][profile]:
        alias = bindings[scope]["account"]
        if alias in old_accounts:
            continue
        record = local_record(root, alias)
        account = registry["accounts"][alias]
        project = policy["direct_targets"][alias]["product"]
        if (record is None or record["alias"] != alias or record["product"] != project
                or record["account"]["client_id"] != account["client_id"]
                or bindings[scope]["counters"] or "landing" in bindings[scope]):
            raise CRMError("Кабинет в расширенной конфигурации не подтверждён.")
        folder = root / "auditor-direct-accounts" / alias / "token.env"
        original, target = record["account"]["token_env"], account["token_env"]
        environment[target] = exported_token(folder, original)
        exports.extend((f". {shlex.quote(str(folder))} || return 1", f'export {target}="${{{original}}}"'))
        for campaign in bindings[scope]["campaign_ids"]:
            if str(campaign) in known_ids:
                raise CRMError("Кампания нового кабинета уже есть в CRM-конфигурации.")
            known_ids.add(str(campaign))
            row = {"project": project, "account": alias, "campaign_id": str(campaign),
                   "direct_scope": scope, "ad_ids": []}
            if "currency" in record["account"]:
                row["currency"] = record["account"]["currency"]
            campaigns.append(row)
        old_accounts.add(alias)
    environment.update({REGISTRY_ENV: str(path), PROFILE_ENV: profile})
    config = validate_config({**source.config, "campaigns": campaigns})
    return replace(source, config=config, registry=Registry.from_env(environment)), registry, exports


def select_rows(policy, snapshot, allowed, inventory):
    planned = {(row["product"], row["account"], row["campaign_id"]): row["counter_ids"]
               for row in candidate_plan(policy, snapshot, inventory)}
    rows = candidate_rows(snapshot, allowed)
    return [(key, planned.get(key, []), pages, unresolved) for key, _, pages, unresolved in rows]


def goal_approval(report, approvals):
    approved = {}
    for counter, decisions in approvals.items():
        remote = report["access"].get(str(counter), {})
        known = {str(goal["id"]) for goal in remote.get("goals", ()) if type(goal.get("id")) is int}
        if ("goals" not in remote or not isinstance(decisions, dict)
                or not decisions.keys() <= known
                or not all(role in _GOAL_ROLES for role in decisions.values())):
            raise CRMError("Проверьте ID и назначение согласованных целей.")
        approved[int(counter)] = sorted(int(goal) for goal, role in decisions.items() if role != "exclude")
    return approved


def compile_routes(raw, config, rows, evidence, start, end, approvals, *, campaign_starts=None):
    approved = goal_approval(evidence, approvals)
    findings = finding_index(evidence)
    campaign_starts = campaign_starts or {}
    scopes = {name: raw["scopes"][name] for name in raw["profiles"]["auditor-direct-next"]}
    if any(scope["counters"] or "landing" in scope for scope in scopes.values()):
        raise CRMError("Исходный профиль расширения должен содержать прямые маршруты кабинетов.")
    registry = {"version": raw["version"], "accounts": raw["accounts"], "scopes": scopes,
                "profiles": {_PROFILE: list(scopes)}, "landings": {}, "counters": {}}
    outcomes = {}
    projects_by_campaign = Counter(item["campaign_id"] for item in config["campaigns"])
    for key, counters, pages, unresolved in rows:
        product, account, campaign = key
        verified, reasons, pairs, observed_days = assess_pairs(
            key, counters, pages, unresolved, evidence, findings, start, end, campaign_starts.get((account, campaign)),
        )
        outcome = {"status": "unavailable", "reasons": reasons, "pairs": pairs, "observable_days": observed_days,
                   "routes": []}
        outcomes[key] = outcome
        if projects_by_campaign[str(campaign)] > 1:
            outcome["reasons"]["shared_campaign"] = 1
            continue
        if not verified:
            continue
        # A filter must also have room for a ClientID condition during CRM attribution.
        batch_size = (_MAX_FILTER_CONDITIONS - 2) // 2
        for (counter, zone), locations in sorted(verified.items()):
            ref = f"counter-{counter}"
            registry["counters"][ref] = {"id": counter, "token_env": _TOKEN_REF}
            for offset in range(0, len(locations), batch_size):
                route = f"verified-{campaign}-{counter}-{offset // batch_size + 1}"
                registry["landings"][route] = {
                    "product": product, "entry_pages": [{"domain": domain, "path": path}
                                                       for domain, path in locations[offset:offset + batch_size]],
                }
                scopes[route] = {"account": account, "campaign_ids": [campaign], "landing": route,
                                 "valid_from": start.isoformat(), "valid_to": end.isoformat(),
                                 "counters": {ref: approved.get(counter, [])}}
                registry["profiles"][_PROFILE].append(route)
                outcome["routes"].append({"scope": route, "timezone": zone})
        complete_goals = all(str(counter) in approvals and
                             {str(g["id"]) for g in evidence["access"][str(counter)]["goals"]} == approvals[str(counter)].keys()
                             for counter, _ in verified)
        if unresolved or any(pair["authorization_basis"] is None for pair in pairs):
            outcome["status"] = "partial"
        elif not complete_goals:
            outcome["status"] = "goal_list_unavailable"
        else:
            outcome["status"] = "ready"
    campaigns = []
    for item in config["campaigns"]:
        item = {key: value for key, value in item.items()
                if key not in {"metrika_scope", "metrika_timezone", "metrika_routes", "metrika_coverage"}}
        outcome = outcomes.get((item["project"], item["account"], int(item["campaign_id"])))
        item["metrika_coverage"] = (
            {key: outcome[key] for key in ("status", "reasons")} if outcome is not None
            else {"status": "unavailable", "reasons": {"campaign_not_observed": 1}}
        )
        if outcome and outcome["routes"]:
            item["metrika_routes"] = outcome["routes"]
        campaigns.append(item)
    # The registry schema needs nonempty catalogs even in a Direct-only copy.
    if not registry["counters"]:
        registry["counters"] = raw.get("counters", {})
        registry["landings"] = raw.get("landings", {})
    return registry, validate_config({**config, "campaigns": campaigns}), outcomes


def publish_build(output, root, raw, config, exports, environment, outcomes, approvals, start, end,
                  *, goal_dictionary=None):
    with tempfile.TemporaryDirectory(prefix=".routes-", dir=output) as temp:
        draft = Path(temp)
        _save_json(draft / "registry.json", raw)
        _save_json(draft / "crm-config.json", config)
        _save_json(draft / "goal-approvals.json", approvals)
        if goal_dictionary is not None:
            _save_json(draft / "metrika-goal-dictionary.json", goal_dictionary)
        registry = Registry.from_env({**environment, REGISTRY_ENV: str(draft / "registry.json"), PROFILE_ENV: _PROFILE})
        for product in set(config["projects"].values()):
            _scope_campaigns(config, registry, product, start, end)
        _save_json(draft / "coverage.json", {
            "date_from": start.isoformat(), "date_to": end.isoformat(),
            "campaigns": [{"product": p, "account": a, "campaign_id": c, **result}
                          for (p, a, c), result in outcomes.items()],
            "accounts_without_currency": sorted({row["account"] for row in config["campaigns"] if not row.get("currency")}),
            "aggregation": "separate_per_counter",
        })
        result = output / draft.name[1:]
        values = {REGISTRY_ENV: result / "registry.json", PROFILE_ENV: _PROFILE,
                  _CONFIG_ENV: result / "crm-config.json"}
        if goal_dictionary is not None:
            values[_GOAL_DICTIONARY_ENV] = result / "metrika-goal-dictionary.json"
        launcher = [f". {shlex.quote(str(root / 'crm-auditor.env'))} || return 1", *exports,
                    f". {shlex.quote(str(root / 'auditor-metrika.env'))} || return 1",
                    f'export {_TOKEN_REF}="$YD_METRIKA_TOKEN"']
        launcher.extend(f"export {name}={shlex.quote(str(value))}" for name, value in values.items())
        (draft / "launch.env").write_text("\n".join(launcher) + "\n", encoding="utf-8")
        draft.rename(result)
    return result


async def collect(settings, previous, day, output, allowed):
    candidate_rows(previous, allowed)
    prior = [row for rows in previous["candidates"].values() for row in rows]
    checkpoint = output / f"routes-direct-{day.isoformat()}.json"
    snapshot = await discover(settings, day, mode="active", prior_rows=prior, checkpoint=checkpoint,
                              include_strategy=True,
                              deadline=480, delays=RETRY_DELAYS, progress=lambda message: print(message, flush=True))
    _save_json(output / "routes-active-candidates.json", snapshot)
    return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("collect", "stage"))
    parser.add_argument("--date-from", type=_day, required=True)
    parser.add_argument("--date-to", type=_day, required=True)
    parser.add_argument("--day", type=_day, default=datetime.now(_TIMEZONE).date())
    goal_input = parser.add_mutually_exclusive_group()
    goal_input.add_argument("--goal-approvals", type=Path)
    goal_input.add_argument("--goal-dictionary", type=Path)
    args = parser.parse_args()
    start, end = args.date_from, args.date_to
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    root = Path.home() / ".config/ai-performance-manager"
    output = root / "auditor-next"
    lock = None
    try:
        if start > end or (end - start).days > 30 or end > args.day:
            raise CRMError("Проверьте период сверки. Допустимо до 31 дня.")
        if (output.is_symlink() or not output.is_dir() or output.stat().st_mode & 0o077
                or output.stat().st_uid != os.geteuid()):
            raise CRMError("Проверьте закрытый каталог auditor-next.")
        lock = os.open(output / ".routes.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise CRMError("Проверьте файл блокировки auditor-next/.routes.lock.")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CRMError("Другой процесс уже проверяет маршруты аудитора.") from None
        policy = _state_json(output / "metrika-policy.json")
        current = counter_policy(policy)
        environment = dict(os.environ)
        settings, raw, exports = expanded_settings(root, output, policy, environment)
        allowed = allowed_campaigns(settings, start, end)
        prior = _state_json(root / "metrika-first-run/active-candidates.json")
        for_path = output / "routes-active-candidates.json"
        if args.action == "collect":
            snapshot = asyncio.run(collect(settings, prior, args.day, output, allowed))
        else:
            snapshot = _state_json(for_path)
        inventory = _state_json(output / "direct-inventory.json") if (output / "direct-inventory.json").exists() else None
        rows = select_rows(policy, snapshot, allowed, inventory)
        tokens = credentials({}, [root / "auditor-metrika.env"])
        if len(tokens) != 1 or tokens[0][0] != "YD_METRIKA_TOKEN":
            raise CRMError("Ожидается ранее сохранённая переменная YD_METRIKA_TOKEN.")
        environment[_TOKEN_REF] = tokens[0][1]
        review_path = output / "routes-evidence.json"
        if args.action == "collect":
            evidence = asyncio.run(review(allowed, rows, set(), tokens[0][1], start, end, review_path,
                                          full_review=True, additional_counters=current, metadata_day=args.day.isoformat()))
            dictionary_path = output / DEFAULT_FILE
            previous = _state_json(dictionary_path) if dictionary_path.exists() or dictionary_path.is_symlink() else {}
            _save_json(dictionary_path, build_dictionary(evidence, current, previous, snapshot))
            counts = Counter(item["status"] for item in evidence["access"].values())
            print(f"Доступы: {dict(counts)}. Страниц проверено: {len(evidence['findings'])}. "
                  f"Дедлайн не исчерпан: {evidence['complete']}.")
            print("Закрытая детализация:", review_path)
        else:
            evidence = _state_json(review_path)
            expected = review_signature(allowed, rows, set(), current, start, end, True)
            if not evidence["complete"] or evidence.get("signature") != expected:
                raise CRMError("Для этого периода сначала завершите сбор доказательств.")
            goal_dictionary = None
            if args.goal_approvals:
                approvals = _state_json(args.goal_approvals)
            else:
                path = args.goal_dictionary or output / DEFAULT_FILE
                previous = _state_json(path) if args.goal_dictionary or path.exists() or path.is_symlink() else {}
                approvals, goal_dictionary = stage_approvals(previous, evidence, current, snapshot)
                if args.goal_dictionary is None:
                    _save_json(path, goal_dictionary)
            catalog_path = Path(os.environ[REGISTRY_ENV]).with_name("campaign-catalog.json")
            catalog = _state_json(catalog_path) if catalog_path.exists() else {}
            registry, config, outcomes = compile_routes(
                raw, settings.config, rows, evidence, start, end, approvals,
                campaign_starts=campaign_start_dates(snapshot, catalog),
            )
            build = publish_build(output, root, registry, config, exports, environment, outcomes, approvals, start, end,
                                  goal_dictionary=goal_dictionary)
            print("Покрытие:", dict(Counter(item["status"] for item in outcomes.values())))
            reasons = Counter()
            for item in outcomes.values():
                reasons.update(item["reasons"])
            print("Причины покрытия:", dict(reasons))
            print("Кампаний без сохранённой даты старта:",
                  sum(item["observable_days"] is None for item in outcomes.values()))
            print("Проверенная копия профиля и CRM:", build)
    except CRMError as exc:
        sys.exit(str(exc))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Проверка остановлена ({type(exc).__name__}). Проверьте локальные файлы и окружение.")
    finally:
        if lock is not None:
            os.close(lock)


if __name__ == "__main__":
    main()
