"""Initialize an auditor from a private commissioning specification and saved credentials."""

import argparse
import asyncio
import json
import logging
import os
import re
import secrets
import shlex
import ssl
import sys
import tempfile
from datetime import date
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import certifi
import httpx

from crm_leads import CRMError, LEADS, validate_config, validate_source_dictionary
from crm_preflight import check_sheets, install_dictionary
from crm_sheets import Settings, _access_token, _json_request, _read_private_config, _read_table, _unique_pairs
from phase1_routing import Registry


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def private_json(path):
    return json.loads(_read_private_config(path, 2 * 1024 * 1024), object_pairs_hook=_unique_pairs)


def exported_token(path, name):
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name):
        raise CRMError("Имя переменной токена не соответствует формату.")
    raw = _read_private_config(path, 65536).decode("utf-8")
    prefix = f"export {name}="
    lines = [line[len(prefix):] for line in raw.splitlines() if line.startswith(prefix)]
    if len(lines) == 1:
        parts = shlex.split(lines[0])
        if len(parts) == 1 and re.fullmatch(r"[!-~]{1,4096}", parts[0]):
            return parts[0]
    raise CRMError("В закрытом файле не найдена ожидаемая переменная токена.")


def newest(root, pattern):
    candidates = list(root.glob(pattern))
    if not candidates:
        raise FileNotFoundError
    return max(candidates, key=lambda path: path.stat().st_mtime_ns)


def direct_setup(root, path, products, snapshot, env):
    registry = private_json(path)
    catalog = private_json(path.with_name("campaign-catalog.json"))
    if set(registry["accounts"]) != set(products) or set(catalog) != set(products):
        raise CRMError("Наборы кабинетов в закрытом реестре и каталоге расходятся.")
    routes, campaigns = [], []
    for alias, product in products.items():
        account = registry["accounts"][alias]
        ref = account["token_env"]
        if account.get("login"):
            raise CRMError("Для этого профиля ожидаются прямые токены без Client-Login.")
        if alias == "mysnab":
            token_file, original_ref = root / "auditor-direct.env", "YD_PHASE1_SECRET_DIRECT"
        else:
            folder = root / "auditor-direct-accounts" / alias
            record = private_json(folder / "account.json")
            if (record["alias"] != alias or record["product"] != product
                    or record["account"]["client_id"] != account["client_id"]):
                raise CRMError(f"{alias}: локальная запись расходится с реестром.")
            token_file, original_ref = folder / "token.env", record["account"]["token_env"]
        env[ref] = exported_token(token_file, original_ref)
        routes.append((token_file, original_ref, ref))
        item = catalog[alias]
        name = f"{alias}-direct"
        scope = registry["scopes"][name]
        ids = sorted(row["Id"] for row in item["campaigns"])
        if (item["product"] != product or scope["account"] != alias or not ids
                or ids != sorted(scope["campaign_ids"])):
            raise CRMError(f"{alias}: список кампаний расходится с реестром.")
        currency = item.get("currency")
        for campaign in ids:
            row = {"project": product, "account": alias, "campaign_id": str(campaign),
                   "ad_ids": [], "direct_scope": name}
            if isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency):
                row["currency"] = currency
            campaigns.append(row)
    env.update(YD_PHASE1_REGISTRY_FILE=str(path), YD_PHASE1_PROFILE="auditor-direct")
    loaded = Registry.from_env(env)
    dates = [date.fromisoformat(snapshot[key]) for key in ("date_from", "date_to")]
    expected = {f"{alias}-direct" for alias in products}
    if set(loaded.scopes) != expected or any(
        not scope.valid_from <= dates[0] <= dates[1] <= scope.valid_to for scope in loaded.scopes.values()
    ):
        raise CRMError("Профиль auditor-direct не покрывает согласованные кабинеты и период.")
    return loaded, routes, campaigns


async def read_crm(sheet_id, count, creds, transport):
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=certifi.where())
    async with httpx.AsyncClient(timeout=20, verify=tls, trust_env=False, follow_redirects=False,
                                 transport=transport) as client:
        settings = Settings({}, *creds, "")
        token = await _access_token(client, settings)
        headers = {"Authorization": f"Bearer {token}"}
        statuses = await _json_request(
            client, "GET", f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/"
            + quote("'Статусы'", safe=""), headers=headers, params={"valueRenderOption": "UNFORMATTED_VALUE"},
        )
        leads = await _read_table(client, sheet_id, headers, "leads", LEADS, count)
    return statuses["values"], leads


def stage_mapping(statuses, leads, hashes):
    approved = {fingerprint: category for category, values in hashes.items()
                for fingerprint in values.split()}
    entries = [cell for row in statuses for cell in row if isinstance(cell, str)]
    observed = {label.strip() for cell in entries for label in (cell, *cell.splitlines())}
    observed.update(row[3].strip() for row in leads if len(row) > 3 and isinstance(row[3], str))
    matched = {label: approved[key] for label in observed
               if (key := sha256(label.encode("utf-8")).hexdigest()[:20]) in approved}
    if len(matched) != len(approved):
        raise CRMError(f"В CRM найдены {len(matched)} из {len(approved)} утверждённых стадий.")
    return matched


def launcher_text(root, config_file, dictionary_dir, registry_path, key, routes):
    exports = {
        "YD_CRM_CONFIG_FILE": str(config_file), "YD_CRM_REVIEW_KEY": key,
        "YD_CRM_SOURCE_DICTIONARY_DIR": str(dictionary_dir),
        "YD_PHASE1_REGISTRY_FILE": str(registry_path), "YD_PHASE1_PROFILE": "auditor-direct",
    }
    shell = [f"source {shlex.quote(str(root / 'google.env'))} || return 1"]
    shell.extend(f"export {name}={shlex.quote(value)}" for name, value in exports.items())
    for source, original_ref, target_ref in routes:
        shell.append(f"source {shlex.quote(str(source))} || return 1")
        shell.append(f'export {target_ref}="${{{original_ref}}}"')
    return "\n".join(shell) + "\n"


async def initialize(root, sheet_id, spec, env, *, transport=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sheet_id):
        raise CRMError("Ожидалась ссылка на Google Sheets или ID таблицы.")
    config_file, launcher = root / "crm-config.json", root / "crm-auditor.env"
    if any(path.exists() or path.is_symlink() for path in (config_file, launcher)):
        raise CRMError("Конфигурация уже существует. Перезапись отменена.")
    os.umask(0o077)
    snapshot = spec["snapshot"]

    print("[1/4] Локальная сборка CRM по уже проверенному реестру.", flush=True)
    override = env.get("AIPM_AUDITOR_REGISTRY_FILE")
    registry_path = Path(override) if override else newest(root, "auditor-prepare.*/build-*/registry.json")
    registry, routes, campaigns = direct_setup(root, registry_path, spec["accounts"], snapshot, dict(env))
    review = private_json(newest(root, "source-review.*/sources.json"))
    dictionary = validate_source_dictionary({
        **spec["dictionary"], "known_sources": sorted({row["source"] for row in review["sources"] if row["source"]}),
    })

    print("[2/4] Чтение «Статусы» и рабочего среза через сохранённый Google OAuth.", flush=True)
    creds = [env[f"YD_CRM_GOOGLE_{field}"] for field in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")]
    statuses, leads = await read_crm(sheet_id, snapshot["rows"], creds, transport)
    stages = stage_mapping(statuses, leads, spec["stage_hashes"])
    config = validate_config({
        "spreadsheet_id": sheet_id, "dictionary_version": spec["stage_dictionary_version"],
        "projects": spec["projects"], "categories": list(spec["stage_hashes"]), "stages": stages,
        "archived_stages": [], "qualified_stages": spec["qualified_stages"],
        "test_category": "test", "trash_category": "trash", "source_rules": [], "campaigns": campaigns,
    })
    key = env.get("YD_CRM_REVIEW_KEY") or secrets.token_hex(32)
    if not re.fullmatch(r"[a-fA-F0-9]{64}", key):
        raise CRMError("Некорректный локальный ключ сверки CRM.")

    print("[3/4] Проверка строк и черновика manifest.", flush=True)
    staged = Path(tempfile.mkdtemp(prefix="crm-commissioning.", dir=root))
    source = staged / "sources-v1.json"
    write_json(source, dictionary)
    install_dictionary(source, staged / "dictionary")
    manifest = staged / "manifest.tsv"
    result = await check_sheets(
        Settings(config, *creds, key, registry, source_dictionary_dir=staged / "dictionary"),
        SimpleNamespace(**snapshot, manifest_file=manifest, review_file=staged / "crm-review.json"),
        rows=leads,
    )
    tests = result["diagnostic"].get("unique_test_leads", 0)
    if tests != spec["expected_tests"]:
        raise CRMError(f"Найдено {tests} тестовых лидов вместо согласованных {spec['expected_tests']}.")

    print("[4/4] Сохранение отдельной конфигурации и активация справочника.", flush=True)
    source_directory = root / "crm-source-dictionaries"
    prepared_config, prepared_launcher = staged / "crm-config.json", staged / "crm-auditor.env"
    write_json(prepared_config, config)
    prepared_launcher.write_text(
        launcher_text(root, config_file, source_directory, registry_path, key, routes), encoding="utf-8",
    )
    install_dictionary(source, source_directory)
    os.link(prepared_config, config_file)
    try:
        os.link(prepared_launcher, launcher)
    except OSError:
        config_file.unlink()
        raise
    print(json.dumps({
        "rows": result["rows"], "test_leads": tests, "campaigns": len(campaigns),
        "source_dictionary": result["source_dictionary"]["version"], "manifest": str(manifest),
        "configuration": str(config_file), "environment": str(launcher),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sheet-id", required=True)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(initialize(Path.home() / ".config/ai-performance-manager", args.sheet_id,
                               json.load(sys.stdin), os.environ))
    except CRMError as exc:
        sys.exit(str(exc))
    except NameError as exc:
        name = exc.name if exc.name and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", exc.name) else "unknown"
        sys.exit(f"NameError: необъявленное имя {name}. Файлы рабочего MCP не изменены.")
    except (AttributeError, OSError, TypeError, ValueError, LookupError, httpx.RequestError) as exc:
        sys.exit(f"Инициализация остановлена ({type(exc).__name__}). Последний этап указан выше.")
