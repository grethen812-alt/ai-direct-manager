"""Профиль первой фазы для чтения Директа и Метрики через MCP."""

import asyncio
import json
import logging
import os
import re
import ssl
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import certifi
import httpx
from jsonschema import Draft202012Validator
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

from phase1_metrika import ATTRIBUTIONS, report_query
from phase1_reports import (
    DEADLINE_SECONDS,
    DIRECT_PAGE,
    MAX_RETRY_SECONDS,
    MAX_ROWS,
    ReportError,
    read_direct_report,
    read_metrika_report,
    report_arguments,
)
from phase1_routing import (
    PROFILE_ENV,
    REGISTRY_ENV,
    InvalidConfiguration,
    Registry,
    RequestDenied,
    _unique_keys,
)
from server import (
    TOOLS,
    _handle_adgroups_get,
    _handle_ads_get,
    _handle_campaigns_get,
    _handle_keywords_get,
)
from tools_direct_extra import request_with_retry
from tools_metrika import METRIKA_TOOLS, register_metrika_handlers

_DIRECT = "https://api.direct.yandex.com/json"
_METRIKA = "https://api-metrika.yandex.net"
_DIRECT_GET = {
    "yd_campaigns_get": ("v501/campaigns", _handle_campaigns_get),
    "yd_adgroups_get": ("v5/adgroups", _handle_adgroups_get),
    "yd_ads_get": ("v501/ads", _handle_ads_get),
    "yd_keywords_get": ("v5/keywords", _handle_keywords_get),
}
_METRIKA_GET = {
    "yd_metrika_counter_get": "/management/v1/counter/{counter_id}",
    "yd_metrika_goals_get": "/management/v1/counter/{counter_id}/goals",
    "yd_metrika_report": "/stat/v1/data",
}
_ALLOWED_TOOLS = {*_DIRECT_GET, "yd_report", *_METRIKA_GET}
_METRIKA_REPORT_PARAMS = {"id", "metrics", "dimensions", "date1", "date2", "filters", "sort", "limit", "offset", "attribution", "accuracy", "include_undefined"}
_REPORT_PARAMS = {
    "SelectionCriteria", "FieldNames", "ReportName", "ReportType",
    "DateRangeType", "Format", "IncludeVAT", "IncludeDiscount", "Page",
}
_METHOD_OVERRIDE_HEADERS = {"x-http-method", "x-http-method-override", "x-method-override"}


class UpstreamError(Exception):
    def __init__(self, *, status=None, code=None):
        self.status = status
        self.code = code
        super().__init__()


@dataclass(frozen=True)
class Settings:
    direct_token: str = field(repr=False)
    metrika_token: str = field(repr=False)
    client_id: int
    counter_id: int
    login: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, env):
        ids = ("YD_PHASE1_DIRECT_CLIENT_ID", "YD_PHASE1_METRIKA_COUNTER_ID")
        tokens = ("YD_OAUTH_TOKEN", "YD_METRIKA_TOKEN")
        for name in ids:
            if not re.fullmatch(r"[1-9][0-9]{0,18}", env.get(name, "")):
                raise InvalidConfiguration(f"Укажите положительный ID в {name}.")
        for name in tokens:
            if not re.fullmatch(r"[!-~]+", env.get(name, "")):
                raise InvalidConfiguration(f"Укажите значение {name} без пробелов.")
        if env[tokens[0]] == env[tokens[1]]:
            raise InvalidConfiguration("Для Директа и Метрики нужны отдельные учётные данные.")
        login = env.get("YD_LOGIN", "")
        if login and not re.fullmatch(r"[A-Za-z0-9._@-]+", login):
            raise InvalidConfiguration("Укажите корректный логин в YD_LOGIN.")
        return cls(env[tokens[0]], env[tokens[1]], int(env[ids[0]]), int(env[ids[1]]), login)

    def direct_headers(self):
        return _direct_headers(self)


def _direct_headers(account):
    headers = {"Authorization": f"Bearer {account.direct_token}", "Accept-Language": "ru"}
    if account.login:
        headers["Client-Login"] = account.login
    return headers


def _is_report_request(params):
    criteria = params.get("SelectionCriteria")
    if (
        not params.keys() <= _REPORT_PARAMS
        or params.get("Page") != DIRECT_PAGE
        or params.get("Format") != "TSV"
        or params.get("DateRangeType") != "CUSTOM_DATE"
        or not isinstance(criteria, dict)
        or not criteria.keys() <= {"DateFrom", "DateTo", "Filter"}
    ):
        return False
    filters = criteria.get("Filter", [])
    return isinstance(filters, list) and all(
        isinstance(item, dict)
        and item.keys() == {"Field", "Operator", "Values"}
        and item["Field"] == "CampaignId"
        and item["Operator"] == "IN"
        for item in filters
    )


def _guard_http(
    url, headers, *, operation, counter_id=None, metrika_query=None, direct_campaigns=None, client_currency=False,
):
    """Check the actual request immediately before HTTPX sends it."""
    expected_url = httpx.URL(url)
    report_query = counter_id is not None

    async def check(request):
        target = request.url.copy_with(query=None) if report_query else request.url
        method = "GET" if operation == "metrika" else "POST"
        if target != expected_url or request.method != method:
            raise RequestDenied
        if (
            request.headers.get_list("host") != [expected_url.host]
            or _METHOD_OVERRIDE_HEADERS.intersection(request.headers)
        ):
            raise RequestDenied
        for name in ("Authorization", "Client-Login"):
            expected = [headers[name]] if name in headers else []
            if request.headers.get_list(name) != expected:
                raise RequestDenied
        if operation == "metrika":
            if request.content:
                raise RequestDenied
            if report_query:
                params = request.url.params
                if metrika_query is not None and (
                    len(params.multi_items()) != len(params) or params != metrika_query
                ):
                    raise RequestDenied
                limit = params.get_list("limit")
                if (
                    params.get_list("id") != [str(counter_id)]
                    or not params.keys() <= _METRIKA_REPORT_PARAMS
                    or len(limit) != 1
                    or not re.fullmatch(r"[1-9][0-9]{0,3}", limit[0])
                    or not 1 <= int(limit[0]) <= MAX_ROWS
                ):
                    raise RequestDenied
            return

        if request.headers.get_list("content-type") != ["application/json"]:
            raise RequestDenied
        body = json.loads(request.content, object_pairs_hook=_unique_keys)
        if not isinstance(body, dict) or not isinstance(body.get("params"), dict):
            raise RequestDenied
        params = body["params"]
        if operation == "report":
            if body.keys() != {"params"} or not _is_report_request(params):
                raise RequestDenied
            if direct_campaigns is not None and params["SelectionCriteria"].get("Filter") != [
                {"Field": "CampaignId", "Operator": "IN", "Values": [str(value) for value in direct_campaigns]},
            ]:
                raise RequestDenied
        elif body.keys() != {"method", "params"} or body["method"] != "get":
            raise RequestDenied
        elif expected_url.path.endswith("/clients") and params != {
            "FieldNames": ["ClientId", "Currency"] if client_currency else ["ClientId"],
        }:
            raise RequestDenied
        elif direct_campaigns is not None:
            key = "Ids" if expected_url.path.endswith("/campaigns") else "CampaignIds"
            criteria = params.get("SelectionCriteria")
            allowed = {key, "Types", "States"} if key == "Ids" else {key}
            if not isinstance(criteria, dict) or not criteria.keys() <= allowed:
                raise RequestDenied
            ids = criteria.get(key)
            if ids != direct_campaigns or any(type(value) is not int for value in ids):
                raise RequestDenied

    return check


def _tls_context():
    # A manually created context does not honor SSLKEYLOGFILE.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=certifi.where())
    return context


def _http_client(
    url, headers, *, operation, transport, counter_id=None, metrika_query=None, direct_campaigns=None,
    client_currency=False,
):
    guard = _guard_http(
        url, headers, operation=operation, counter_id=counter_id,
        metrika_query=metrika_query, direct_campaigns=direct_campaigns, client_currency=client_currency,
    )

    async def check_response(response):
        # Reject upstream errors before reading their bodies.
        allowed = (200, 201, 202) if operation == "report" else (200, 204)
        if response.status_code not in allowed:
            raise UpstreamError(status=response.status_code)

    response_hooks = [] if operation == "get" else [check_response]
    return httpx.AsyncClient(
        transport=transport,
        verify=_tls_context() if transport is None else True,
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [guard], "response": response_hooks},
    )


async def _direct_json(url, headers, params, client, *, max_wait=None):
    response = await request_with_retry(
        client, url, headers=headers, json_body={"method": "get", "params": params}, timeout=120, max_wait=max_wait,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or "error" in data or not isinstance(data.get("result"), dict):
        error = data.get("error") if isinstance(data, dict) else None
        code = error.get("error_code") if isinstance(error, dict) else None
        raise UpstreamError(status=response.status_code, code=code if type(code) is int else None)
    return data


async def _require_direct_cabinet(settings, headers, transport, *, max_wait=None):
    url = f"{_DIRECT}/v5/clients"
    async with _http_client(url, headers, operation="get", transport=transport) as client:
        data = await _direct_json(url, headers, {"FieldNames": ["ClientId"]}, client, max_wait=max_wait)
    clients = data["result"].get("Clients")
    if not isinstance(clients, list) or len(clients) != 1 or not isinstance(clients[0], dict):
        raise RequestDenied
    client_id = clients[0].get("ClientId")
    if type(client_id) is not int or client_id != settings.client_id:
        raise RequestDenied


def _today():
    # Keep the same default reporting day as the legacy profile.
    return datetime.now(timezone(timedelta(hours=3))).date()


def _error(message):
    return CallToolResult(isError=True, content=[TextContent(type="text", text=message)])


async def _direct_report(account, headers, transport, args, campaign_ids):
    await _require_direct_cabinet(account, headers, transport, max_wait=MAX_RETRY_SECONDS)
    url = f"{_DIRECT}/v5/reports"
    async with _http_client(
        url, headers, operation="report", transport=transport, direct_campaigns=campaign_ids,
    ) as client:
        return await read_direct_report(client, url, headers, args, campaign_ids=campaign_ids)


async def _metrika_report(counter_id, headers, transport, args):
    url = _METRIKA + _METRIKA_GET["yd_metrika_report"]
    query = httpx.QueryParams(report_query(args))
    async with _http_client(
        url, headers, operation="metrika", transport=transport, counter_id=counter_id, metrika_query=query,
    ) as client:
        return await read_metrika_report(client, url, headers, args)


async def _counter_metadata(client, url, headers, name, counter):
    response = await client.get(url, headers=headers)
    data = response.json()
    if name == "yd_metrika_counter_get":
        if type(data["counter"]["id"]) is not int or data["counter"]["id"] != counter.id:
            raise RequestDenied
        projected = {"counter": {"id": counter.id}}
    else:
        goals = data["goals"]
        if not isinstance(goals, list) or any(
            not isinstance(goal, dict) or type(goal.get("id")) is not int for goal in goals
        ):
            raise UpstreamError
        projected = {"goals": [{"id": goal["id"]} for goal in goals if counter.goals is None or goal["id"] in counter.goals]}
    return [TextContent(type="text", text=json.dumps(projected))]


def _check_direct_result(data, service, campaign_ids):
    collection = {"campaigns": "Campaigns", "adgroups": "AdGroups", "ads": "Ads", "keywords": "Keywords"}[service]
    objects = data["result"].get(collection)
    key = "Id" if service == "campaigns" else "CampaignId"
    if not isinstance(objects, list) or any(
        not isinstance(item, dict) or type(item.get(key)) is not int or item[key] not in campaign_ids
        for item in objects
    ):
        raise RequestDenied


def create_server(settings, *, transport=None):
    registry = settings if isinstance(settings, Registry) else None
    mcp = Server("yandex-ads-phase1")
    tools = {}
    for tool in (*TOOLS, *METRIKA_TOOLS):
        if tool.name not in _ALLOWED_TOOLS:
            continue
        schema = {**tool.inputSchema, "additionalProperties": False}
        if tool.name == "yd_metrika_report":
            schema["properties"] = {
                **schema["properties"],
                "offset": {"type": "integer", "minimum": 1, "description": "First row (one-based)."},
                "attribution": {"type": "string", "enum": list(ATTRIBUTIONS), "description": "Model for <attribution> fields."},
                "accuracy": {"type": "string", "description": "Native Metrika sampling accuracy."},
                "include_undefined": {"type": "boolean", "description": "Include rows with undefined dimensions."},
            }
        if registry is not None:
            properties = {
                **schema["properties"],
                "scope": {"type": "string", "description": "Configured access scope alias."},
                "product": {"type": "string", "description": "Optional product alias in this scope."},
                "landing": {"type": "string", "description": "Optional landing alias in this scope."},
            }
            if tool.name == "yd_metrika_report":
                properties.pop("filters")
                properties["campaign_ids"] = {"type": "array", "items": {"type": "integer"}, "minItems": 1}
                properties["segments"] = {
                    "type": "array", "description": "Additional Metrika dimension equality filters (AND).",
                    "items": {
                        "type": "object", "required": ["field", "value"], "additionalProperties": False,
                        "properties": {
                            "field": {"type": "string"},
                            "value": {"type": ["integer", "string"], "maxLength": 512},
                        },
                    },
                }
            if tool.name in _DIRECT_GET:
                for parameter in ("group_ids", "ad_group_ids", "ad_ids", "keyword_ids"):
                    properties.pop(parameter, None)
            schema.update(properties=properties, required=[*schema.get("required", []), "scope"])
        tools[tool.name] = Tool(
            name=tool.name, description=tool.description, inputSchema=schema,
            annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False),
        )
    validators = {name: Draft202012Validator(tool.inputSchema) for name, tool in tools.items()}
    metrika_handlers = {}
    if registry is None:
        register_metrika_handlers(metrika_handlers, settings.metrika_token)

    @mcp.list_tools()
    async def list_tools():
        return list(tools.values())

    @mcp.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        # SDK validation echoes supplied values. Return fixed errors from this profile instead.
        validator = validators.get(name)
        if validator is None:
            return _error("Инструмент недоступен в режиме только чтения.")
        if not validator.is_valid(arguments):
            return _error("Недопустимые параметры инструмента.")

        try:
            scope = None
            args = arguments
            if registry is not None:
                scope = registry.scopes.get(arguments["scope"])
                if scope is None:
                    raise RequestDenied
                args = scope.resolve(arguments)

            is_report = name in ("yd_report", "yd_metrika_report")
            if is_report:
                args = report_arguments(args, direct=name == "yd_report")

            if name in _METRIKA_GET:
                counter_id = args["counter_id"]
                if type(counter_id) is not int:
                    raise RequestDenied
                counter = scope.counters.get(counter_id) if scope is not None else None
                if scope is not None:
                    if counter is None:
                        raise RequestDenied
                    if is_report:
                        scope.check_period(date.fromisoformat(args["date1"]), date.fromisoformat(args["date2"]))
                        args = scope.scope_metrika(args, counter)
                    else:
                        today = _today()
                        scope.check_period(today, today)
                elif counter_id != settings.counter_id:
                    raise RequestDenied

                token = counter.token if counter is not None else settings.metrika_token
                headers = {"Authorization": f"OAuth {token}"}
                if is_report:
                    report = _metrika_report(counter_id, headers, transport, args)
                    result = await asyncio.wait_for(report, timeout=DEADLINE_SECONDS)
                    return [TextContent(type="text", text=result)]

                url = _METRIKA + _METRIKA_GET[name].format(counter_id=counter_id)
                async with _http_client(url, headers, operation="metrika", transport=transport) as client:
                    if counter is not None:
                        return await _counter_metadata(client, url, headers, name, counter)
                    return await metrika_handlers[name](client, args)

            account = scope if scope is not None else settings
            headers = _direct_headers(account)
            campaign_ids = None
            if scope is not None:
                args = scope.scope_direct(name, args)
                campaign_ids = args["ids" if name == "yd_campaigns_get" else "campaign_ids"]
                if is_report:
                    scope.check_period(date.fromisoformat(args["date_from"]), date.fromisoformat(args["date_to"]))
                    if "CampaignId" not in args["field_names"]:
                        raise RequestDenied
                else:
                    today = _today()
                    scope.check_period(today, today)

            if is_report:
                report = _direct_report(account, headers, transport, args, campaign_ids)
                result = await asyncio.wait_for(report, timeout=DEADLINE_SECONDS)
                return [TextContent(type="text", text=result)]

            await _require_direct_cabinet(account, headers, transport)
            path, handler = _DIRECT_GET[name]
            url = f"{_DIRECT}/{path}"

            async def direct_get(client, service, method, params):
                if service != path.split("/")[-1] or method != "get":
                    raise RequestDenied
                data = await _direct_json(url, headers, params, client)
                if campaign_ids is not None:
                    _check_direct_result(data, service, campaign_ids)
                return data

            async with _http_client(
                url, headers, operation="get", transport=transport, direct_campaigns=campaign_ids,
            ) as client:
                return await handler(client, args, api=direct_get)
        except asyncio.TimeoutError:
            return _error(f"Отчёт не готов за {DEADLINE_SECONDS} секунд. Сузьте период или повторите запрос позже.")
        except ReportError as exc:
            return _error(str(exc))
        except RequestDenied:
            return _error("Запрос выходит за пределы разрешённого доступа.")
        except Exception:
            return _error("Не удалось получить данные из API Яндекса.")

    return mcp

async def run(settings, *, transport=None):
    mcp = create_server(settings, transport=transport)
    async with stdio_server() as (read_stream, write_stream):
        await mcp.run(read_stream, write_stream, mcp.create_initialization_options())


def main_sync():
    # The stdio SDK can log tool names or invalid request payloads. This process logs no payloads.
    logging.disable(logging.CRITICAL)
    try:
        env = os.environ
        settings = Registry.from_env(env) if REGISTRY_ENV in env or PROFILE_ENV in env else Settings.from_env(env)
        asyncio.run(run(settings))
    except InvalidConfiguration as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception:
        print("Не удалось запустить MCP-профиль первой фазы.", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main_sync()
