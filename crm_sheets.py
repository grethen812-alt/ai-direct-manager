"""Separate read-only MCP for one prepared private Google Sheets export."""

import asyncio
import json
import logging
import os
import re
import ssl
import stat
import sys
from dataclasses import dataclass, field
from datetime import datetime, time
from hashlib import sha256
from pathlib import Path

import certifi
import httpx
from jsonschema import Draft202012Validator
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

from crm_ad_sources import collect_ad_sources
from crm_audit_periods import Period, snapshot_coverage
from crm_leads import (
    CRMError, LEADS, MANIFEST, _day, check_header, lead_report, parse_manifest,
    parsed_leads, validate_config, validate_source_dictionary,
)
from crm_network import RETRY_DELAYS, temporary_network_error
from phase1_routing import PROFILE_ENV, REGISTRY_ENV, Registry

_CONFIG_ENV = "YD_CRM_CONFIG_FILE"
_SOURCE_DIRECTORY_ENV = "YD_CRM_SOURCE_DICTIONARY_DIR"
_STAGE_DIRECTORY_ENV = "YD_CRM_STAGE_DICTIONARY_DIR"
_GOAL_DICTIONARY_ENV = "YD_CRM_METRIKA_GOAL_DICTIONARY_FILE"
_SOURCE_VERSION_PATTERN = r"[a-z][a-z0-9_-]{0,63}"
_OAUTH_URL = "https://oauth2.googleapis.com/token"
_SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets"
_ROISTAT_URL = "https://cloud.roistat.com/api/v1/project/analytics/data"
_READONLY_SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
_MAX_HTTP_BYTES = 2 * 1024 * 1024
_MAX_OUTPUT_BYTES = 128 * 1024
_PAGE_ROWS = 1000
_DEADLINE = 90
_TOOL = Tool(
    name="crm_lead_quality_report",
    description=("Read project lead quality and campaign metrics. Defaults to currently active campaigns. "
                 "Use campaign_mode=all for all statuses, or campaign_ids for specific campaigns."),
    inputSchema={
        "type": "object", "required": ["project", "date_from", "date_to"], "additionalProperties": False,
        "properties": {
            "project": {"type": "string", "maxLength": 64},
            "date_from": {"type": "string", "maxLength": 10},
            "date_to": {"type": "string", "maxLength": 10},
            "review_offset": {"type": "integer", "minimum": 0, "maximum": 50_000},
            "source_dictionary_version": {"type": "string", "pattern": "^" + _SOURCE_VERSION_PATTERN + "$"},
            "stage_dictionary_version": {"type": "string", "pattern": "^" + _SOURCE_VERSION_PATTERN + "$"},
            "campaign_mode": {
                "type": "string", "enum": ["active", "all"],
                "description": "Use current ON campaigns (default), or all permitted project campaigns.",
            },
            "campaign_ids": {
                "type": "array", "minItems": 1, "uniqueItems": True,
                "items": {"type": "integer", "minimum": 1, "maximum": 2**63 - 1},
                "description": "Audit these permitted campaign IDs regardless of status. Omit campaign_mode.",
            },
        },
        "not": {"required": ["campaign_mode", "campaign_ids"]},
    },
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False),
)
_ARGS = Draft202012Validator(_TOOL.inputSchema)


def _unique_pairs(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError
    return values


def _read_private_config(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError
        contents = file.read(limit + 1)
        if len(contents) > limit:
            raise ValueError
        return contents


@dataclass(frozen=True)
class Settings:
    config: dict = field(repr=False)
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)
    review_key: str = field(repr=False)
    registry: Registry | None = field(default=None, repr=False)
    roistat_tokens: dict = field(default_factory=dict, repr=False)
    source_dictionary_dir: Path | None = field(default=None, repr=False)
    metrika_goal_dictionary: Path | None = field(default=None, repr=False)
    stage_dictionary_dir: Path | None = field(default=None, repr=False)

    def stage_configuration(self, config, version=None):
        if self.stage_dictionary_dir is None and version is None:
            return config, None
        if self.stage_dictionary_dir is None or not self.stage_dictionary_dir.is_absolute():
            raise CRMError("Версионный справочник стадий CRM не настроен.")
        from crm_control_resume import private_dir
        from crm_stage_rules import apply_rules, read_rules

        private_dir(self.stage_dictionary_dir)
        rules, revision = read_rules(self.stage_dictionary_dir, version, use_active=True)
        return apply_rules(config, rules), revision

    def source_configuration(self, version=None):
        if self.source_dictionary_dir is None:
            if version is not None:
                raise CRMError("Версионный справочник источников не настроен.")
            return self.config, None, set()
        try:
            directory = self.source_dictionary_dir
            info = directory.lstat()
            if (not directory.is_absolute() or not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise ValueError
            if version is None:
                version = _read_private_config(directory / "active", 80).decode("ascii").strip()
            if not re.fullmatch(_SOURCE_VERSION_PATTERN, version):
                raise ValueError
            raw = _read_private_config(directory / (version + ".json"), _MAX_HTTP_BYTES)
            data = validate_source_dictionary(json.loads(raw, object_pairs_hook=_unique_pairs))
            if version != data["version"]:
                raise ValueError
        except (OSError, ValueError, RecursionError):
            raise CRMError("Не удалось загрузить указанную версию справочника источников.") from None
        config = {**self.config, "source_rules": data["source_rules"],
                  "source_prefix_rules": data.get("source_prefix_rules", ()),
                  "source_marker_policy": data.get("source_marker_policy")}
        known = set(data["known_sources"]) | {rule["source"] for rule in data["source_rules"]}
        return config, {"version": version, "sha256": sha256(raw).hexdigest()}, known

    @classmethod
    def from_env(cls, env):
        try:
            path = Path(env[_CONFIG_ENV])
            if not path.is_absolute():
                raise ValueError
            config = validate_config(json.loads(
                _read_private_config(path, _MAX_HTTP_BYTES), object_pairs_hook=_unique_pairs,
            ))
            credentials = [env[f"YD_CRM_GOOGLE_{field}"] for field in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")]
            if any(not re.fullmatch(r"[!-~]{1,2048}", value) for value in credentials):
                raise ValueError
            review_key = env["YD_CRM_REVIEW_KEY"]
            if not re.fullmatch(r"[a-fA-F0-9]{64}", review_key):
                raise ValueError
            registry = Registry.from_env(env) if PROFILE_ENV in env or REGISTRY_ENV in env else None
            tokens = {
                project: env[route["token_env"]] for project, route in config.get("roistat_projects", {}).items()
            }
            if any(not re.fullmatch(r"[!-~]{1,2048}", token) for token in tokens.values()):
                raise ValueError
            source_directory = Path(env[_SOURCE_DIRECTORY_ENV]) if _SOURCE_DIRECTORY_ENV in env else None
            goal_path = Path(env[_GOAL_DICTIONARY_ENV]) if _GOAL_DICTIONARY_ENV in env else None
            stage_directory = Path(env[_STAGE_DIRECTORY_ENV]) if _STAGE_DIRECTORY_ENV in env else None
            return cls(config, *credentials, review_key, registry, tokens, source_directory, goal_path, stage_directory)
        except (AttributeError, OSError, KeyError, ValueError, RecursionError):
            raise CRMError("Проверьте закрытую конфигурацию CRM и переменные Google OAuth.") from None


async def _read_json_response(client, method, url, **kwargs):
    async with client.stream(method, url, **kwargs) as response:
        if response.status_code != 200:
            raise CRMError("Google API не предоставил данные CRM.")
        payload = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=65536):
            if len(payload) + len(chunk) > _MAX_HTTP_BYTES:
                raise CRMError("Страница CRM превышает допустимый объём.")
            payload.extend(chunk)
    try:
        data = json.loads(payload, object_pairs_hook=_unique_pairs)
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise CRMError("Google API вернул неожиданный формат CRM.") from None
    return data


async def _json_request(client, method, url, **kwargs):
    attempt_timeout = 15
    connect_timeout = 8
    if method == "POST" and url == _OAUTH_URL:
        service = "Google OAuth"
    elif method == "GET" and url.startswith(_SHEETS_URL + "/"):
        service = "Google Sheets"
    elif method == "POST" and url == _ROISTAT_URL:
        service = "Roistat"
        attempt_timeout = 4
        connect_timeout = 3
    else:
        return await _read_json_response(client, method, url, **kwargs)
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return await asyncio.wait_for(_read_json_response(
                client, method, url, timeout=httpx.Timeout(attempt_timeout, connect=connect_timeout), **kwargs,
            ), timeout=attempt_timeout)
        except (asyncio.TimeoutError, httpx.RequestError) as exc:
            if attempt == len(RETRY_DELAYS) or not temporary_network_error(exc):
                raise CRMError(
                    f"{service}: сбой сети ({type(exc).__name__}), попыток: {attempt + 1}."
                ) from None
            await asyncio.sleep(RETRY_DELAYS[attempt])


async def _roistat_visits(settings, project, start, end, zone, transport):
    route = settings.config.get("roistat_projects", {}).get(project)
    if route is None:
        return {"status": "not_configured"}
    period = {
        "from": datetime.combine(start, time.min, zone).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "to": datetime.combine(end, time(23, 59, 59), zone).strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=certifi.where())
    try:
        async with httpx.AsyncClient(
            transport=transport, timeout=10, trust_env=False, follow_redirects=False, verify=tls,
        ) as client:
            data = await asyncio.wait_for(_json_request(
                client, "POST", _ROISTAT_URL, params={"project": route["project_id"]},
                headers={"Api-key": settings.roistat_tokens[project]},
                json={"dimensions": ["marker_level_1"], "metrics": ["visits"], "period": period},
            ), timeout=25)
        if data.get("status") != "success" or len(data["data"]) != 1:
            raise ValueError
        report = data["data"][0]
        for field, boundary in (("dateFrom", "from"), ("dateTo", "to")):
            returned = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", report[field])
            requested = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", period[boundary])
            if datetime.fromisoformat(returned) != datetime.fromisoformat(requested):
                raise ValueError
        metrics = report["mean"]["metrics"]
        if len(metrics) != 1 or metrics[0]["metric_name"] != "visits":
            raise ValueError
        value = metrics[0]["value"]
        if type(value) is int and 0 <= value <= 2**63 - 1:
            visits = value
        elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
            visits = int(value)
            if visits > 2**63 - 1:
                raise ValueError
        else:
            raise ValueError
    except (asyncio.TimeoutError, httpx.RequestError, KeyError, TypeError, AttributeError, ValueError):
        return {"status": "unavailable"}
    return {"status": "available", "scope": "roistat_project", "visits": visits}


async def _access_token(client, settings):
    result = await _json_request(client, "POST", _OAUTH_URL, data={
        "client_id": settings.client_id, "client_secret": settings.client_secret,
        "refresh_token": settings.refresh_token, "grant_type": "refresh_token",
    })
    token = result.get("access_token")
    if (
        not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,2048}", token)
        or result.get("token_type", "").lower() != "bearer"
        or ("scope" in result and result["scope"] != _READONLY_SCOPE)
    ):
        raise CRMError("Google OAuth не предоставил токен чтения Sheets.")
    return token


async def _values(client, spreadsheet_id, headers, *ranges):
    url = f"{_SHEETS_URL}/{spreadsheet_id}/values:batchGet"
    payload = await _json_request(
        client, "GET", url, headers=headers,
        params=[("ranges", item) for item in ranges] + [("majorDimension", "ROWS"), ("valueRenderOption", "FORMULA")],
    )
    batches = payload.get("valueRanges")
    if (
        payload.get("spreadsheetId") != spreadsheet_id or not isinstance(batches, list) or len(batches) != len(ranges)
    ):
        raise CRMError("Google API вернул неожиданные диапазоны CRM.")
    result = []
    for expected, batch in zip(ranges, batches):
        if (
            not isinstance(batch, dict) or type(batch.get("range")) is not str
            or batch["range"].replace("'", "") != expected or batch.get("majorDimension", "ROWS") != "ROWS"
            or not isinstance(batch.get("values", []), list)
        ):
            raise CRMError("Google API вернул неожиданные диапазоны CRM.")
        result.append(batch.get("values", []))
    return result


async def _read_table(client, spreadsheet_id, headers, sheet, columns, count, *, read_values=None):
    async def live_values(*ranges):
        return await _values(client, spreadsheet_id, headers, *ranges)

    values = read_values or live_values
    last_column = chr(ord("A") + len(columns) - 1)
    [header] = await values(f"{sheet}!A1:{last_column}1")
    if len(header) != 1:
        raise CRMError("Не найден заголовок подготовленной таблицы CRM.")
    check_header(header[0], columns)
    rows = []
    windows = [(start, min(start + _PAGE_ROWS - 1, count + 1)) for start in range(2, count + 2, _PAGE_ROWS)]
    for offset in range(0, len(windows), 4):
        batch = windows[offset:offset + 4]
        pages = await values(*(
            f"{sheet}!A{start}:{last_column}{end}" for start, end in batch
        ))
        for (start, end), page in zip(batch, pages):
            if len(page) != end - start + 1:
                raise CRMError("Число строк CRM не совпадает с опубликованным срезом.")
            rows.extend(page)
    sentinel = count + 2
    [extra] = await values(f"{sheet}!A{sentinel}:{last_column}{sentinel}")
    if extra:
        raise CRMError("Число строк CRM не совпадает с опубликованным срезом.")
    return rows


async def read_crm_snapshot(settings, cfg, start, end, transport=None, *, checkpoint=None, progress=None,
                            cache_only=False, refresh_manifest=False):
    """Read manifest and each page once per immutable control snapshot."""
    def check_manifest(rows):
        manifest = parse_manifest(rows, cfg["dictionary_version"])
        period = manifest[1]
        if not period[0] <= start <= end <= period[1]:
            raise CRMError("Запрос выходит за пределы разрешённого проекта или периода.")
        return manifest

    spreadsheet_id = cfg["spreadsheet_id"]
    a1 = f"manifest!A1:B{len(MANIFEST) + 1}"

    async def read_pages(before, manifest, client=None, headers=None):
        manifest_key = sha256(json.dumps(before, ensure_ascii=False).encode()).hexdigest()

        async def values(*ranges):
            key = ("crm-page", manifest_key, ranges)
            cached = None if checkpoint is None else checkpoint.read(key)
            if cached is not None:
                if progress:
                    progress("CRM", ranges[0], "reused")
                return cached
            if client is None:
                raise CRMError("Контрольный срез CRM сохранён не полностью.")
            if progress:
                progress("CRM", ranges[0], "start")
            result = await _values(client, spreadsheet_id, headers, *ranges)
            if checkpoint is not None:
                for name, rows in zip(ranges, result):
                    first, last = map(int, re.findall(r"\d+", name))
                    expected = 0 if first == manifest[4] + 2 else last - first + 1
                    if len(rows) != expected:
                        raise CRMError("Число строк CRM не совпадает с опубликованным срезом.")
                checkpoint.write(key, result)
            return result
        return await _read_table(client, spreadsheet_id, headers, "leads", LEADS, manifest[4], read_values=values)

    saved = None if checkpoint is None else checkpoint.read(("crm-published",))
    if saved is not None and (cache_only or not refresh_manifest):
        manifest = check_manifest(saved)
        rows = await read_pages(saved, manifest)
    elif cache_only:
        raise CRMError("Опубликованный срез CRM отсутствует в контрольных точках.")
    else:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(cafile=certifi.where())
        async with httpx.AsyncClient(
            transport=transport, timeout=15, trust_env=False, follow_redirects=False,
            verify=tls, headers={"Accept-Encoding": "identity"},
        ) as client:
            token = await _access_token(client, settings)
            headers = {"Authorization": f"Bearer {token}"}
            if progress:
                progress("CRM", "manifest", "start")
            [before] = await _values(client, spreadsheet_id, headers, a1)
            manifest = check_manifest(before)
            rows = await read_pages(before, manifest, client, headers)
            [after] = await _values(client, spreadsheet_id, headers, a1)
            if before != after:
                raise CRMError("Срез CRM изменился во время чтения. Повторите после публикации.")
        if checkpoint is not None:
            checkpoint.write(("crm-published",), before)
    return manifest, parsed_leads(cfg, rows, manifest[2], manifest[1])


async def _report(settings, args, transport, *, snapshot=None, checkpoint=None, progress=None, budget=85,
                  include_roistat=True, delivery=None, delivery_partial=False):
    cfg, source_dictionary, _ = settings.source_configuration(args.get("source_dictionary_version"))
    cfg, stage_dictionary = settings.stage_configuration(cfg, args.get("stage_dictionary_version"))
    start, end = _day(args["date_from"]), _day(args["date_to"])
    ids = args.get("campaign_ids")
    mode = "explicit" if ids is not None else args.get("campaign_mode", "active")
    if args["project"] not in cfg["projects"].values() or start > end or type(args.get("review_offset", 0)) is not int:
        raise CRMError("Запрос выходит за пределы разрешённого проекта или периода.")
    clock = asyncio.get_running_loop().time
    deadline = clock() + budget
    manifest, leads = snapshot or await read_crm_snapshot(settings, cfg, start, end, transport)
    zone = manifest[2]
    sources = await collect_ad_sources(
        cfg, settings.registry, leads, project=args["project"], start=start, end=end,
        zone=zone, campaign_mode=mode, campaign_ids=ids, transport=transport,
        budget=min(180 if checkpoint is not None else 48, deadline - clock() - 3),
        checkpoint=checkpoint, progress=progress, delivery=delivery, delivery_partial=delivery_partial,
    )
    report = lead_report(cfg, manifest, leads, sources, settings.review_key, project=args["project"],
                         date_from=args["date_from"], date_to=args["date_to"],
                         review_offset=args.get("review_offset", 0))
    crm_period, exported = manifest[1], manifest[3]
    local_export = exported.astimezone(zone) if isinstance(exported, datetime) else exported
    report["coverage"]["crm_period"] = snapshot_coverage(
        Period(start, end), *crm_period, local_export, datetime.now(zone).date(),
    )
    if source_dictionary is not None:
        report["source_dictionary"] = source_dictionary
    if stage_dictionary is not None:
        report["stage_dictionary"] = stage_dictionary
    # The commissioning CLI uses Settings from this module; import its reusable read path lazily.
    from crm_metrika_discover import audit_candidates

    from crm_metrika_goal_reports import collect_goal_report

    async def acquire_supplement(job):
        try:
            return await asyncio.wait_for(job, timeout=max(0, deadline - clock() - 1))
        except asyncio.TimeoutError:
            return {"status": "timeout"}

    async def roistat():
        return (await _roistat_visits(settings, args["project"], start, end, zone, transport)
                if include_roistat else {"status": "deferred"})

    report["roistat"], report["metrika_candidates"], goal_report = await asyncio.gather(
        acquire_supplement(roistat()),
        acquire_supplement(audit_candidates(cfg, settings.registry, args["project"], start, end,
                                            sources.selected, transport, active_only=mode == "active")),
        acquire_supplement(collect_goal_report(settings.metrika_goal_dictionary, cfg, settings.registry,
                                                args["project"], start, end, sources.selected, transport, checkpoint=checkpoint)),
    )
    if sources.failures:
        report["coverage"]["source_failures"] = sources.failures
    if report["roistat"]["status"] != "available":
        report["coverage"]["limitations"].append({"source": "roistat", "status": report["roistat"]["status"]})
    if settings.metrika_goal_dictionary is not None:
        report["metrika_goals"] = goal_report
    result = json.dumps(report, ensure_ascii=False, allow_nan=False)
    if len(result.encode("utf-8")) > _MAX_OUTPUT_BYTES and "metrika_goals" in report:
        report["metrika_goals"] = {"status": "output_limited"}
        result = json.dumps(report, ensure_ascii=False, allow_nan=False)
    if len(result.encode("utf-8")) > _MAX_OUTPUT_BYTES:
        raise CRMError("Отчёт CRM превышает допустимый объём. Сузьте период.")
    return result


def create_server(settings, *, transport=None):
    server = Server("ai-performance-crm-sheets")

    @server.list_tools()
    async def list_tools():
        return [_TOOL]

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            if name != _TOOL.name or not _ARGS.is_valid(arguments):
                raise CRMError("Недопустимый инструмент или параметры CRM.")
            report = await asyncio.wait_for(_report(settings, arguments, transport), timeout=_DEADLINE)
            return [TextContent(type="text", text=report)]
        except CRMError as exc:
            message = str(exc)
        except asyncio.TimeoutError:
            message = "Истекло время чтения CRM."
        except Exception:
            message = "Не удалось получить подготовленный срез CRM."
        return CallToolResult(isError=True, content=[TextContent(type="text", text=message)])

    return server


async def run(settings, *, transport=None):
    server = create_server(settings, transport=transport)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main_sync():
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run(Settings.from_env(os.environ)))
    except CRMError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception:
        print("Не удалось запустить профиль чтения CRM.", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main_sync()
