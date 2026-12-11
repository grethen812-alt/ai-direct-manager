"""Сроки, объём и проверка ответов аналитики первой фазы."""

import asyncio
import csv
import io
import json
import re
from datetime import date, datetime, timedelta, timezone

from server import _report_body
from phase1_metrika import FIELD, public_dimension, report_query

DEADLINE_SECONDS = 90
MAX_RETRY_SECONDS = 5
MAX_DAYS = 31
MAX_ROWS = 1_000
MAX_BYTES = 128 * 1_024
DIRECT_PAGE = {"Limit": MAX_ROWS + 1}


class ReportError(ValueError):
    """Fixed, user-facing error without upstream data."""


_FORMAT_ERROR = "API Яндекса вернул отчёт в неожиданном формате."
_SIZE_ERROR = f"Отчёт превышает {MAX_BYTES // 1024} КиБ. Сузьте период или сократите набор полей."


def _parse_date(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ReportError("Укажите даты в формате ГГГГ-ММ-ДД.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ReportError("Укажите корректные календарные даты.") from None


def report_arguments(args, *, direct):
    if direct:
        start, end = (_parse_date(args[key]) for key in ("date_from", "date_to"))
        fields = args["field_names"]
        if not fields or any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", field) for field in fields):
            raise ReportError("Укажите непустой список имён полей Директа.")
    else:
        end = _parse_date(args["date2"]) if "date2" in args else datetime.now(timezone(timedelta(hours=3))).date()
        try:
            start = _parse_date(args["date1"]) if "date1" in args else end - timedelta(days=29)
        except OverflowError:
            raise ReportError("Укажите корректные календарные даты.") from None
        limit = args.get("limit", 100)
        if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
            raise ReportError(f"Лимит строк Метрики должен быть от 1 до {MAX_ROWS}.")
        metrics = args["metrics"]
        dimensions = args.get("dimensions", [])
        fields = metrics + dimensions
        if not metrics or any(not FIELD.fullmatch(field) for field in fields):
            raise ReportError("Передайте каждую метрику и группировку Метрики отдельным именем поля.")
        sort = args.get("sort", [])
        if any(field.removeprefix("-") not in fields for field in sort):
            raise ReportError("Для сортировки укажите поле из метрик или группировок отчёта.")
        # Keep the order across pages, including when metrics have equal values.
        sort = sort + [field for field in dimensions if field not in {item.removeprefix("-") for item in sort}]
        offset = args.get("offset", 1)
        if type(offset) is not int or offset < 1:
            raise ReportError("Укажите положительный целочисленный offset.")
        args = {
            **args, "date1": start.isoformat(), "date2": end.isoformat(),
            "limit": limit, "offset": offset, "sort": sort,
        }
    if start > end:
        raise ReportError("Дата начала не может быть позже даты окончания.")
    if direct and (end - start).days >= MAX_DAYS:
        raise ReportError(f"Укажите период до {MAX_DAYS} календарного дня включительно.")
    return args


def _rows_error(limit):
    return ReportError(f"Отчёт превышает лимит {limit} строк. Сузьте период или добавьте фильтр.")


def _retry_delay(value):
    if not value.isascii() or not value.isdecimal():
        return MAX_RETRY_SECONDS
    # Compare as text after stripping zeros so an arbitrarily long value cannot overflow int().
    seconds = value.lstrip("0")
    if not seconds:
        return 1
    return min(MAX_RETRY_SECONDS, int(seconds)) if len(seconds) == 1 else MAX_RETRY_SECONDS


async def _body(response, media_types):
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ReportError(_FORMAT_ERROR)
    if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() not in media_types:
        raise ReportError(_FORMAT_ERROR)
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > MAX_BYTES:
            raise ReportError(_SIZE_ERROR)
        data.extend(chunk)
    try:
        return data.decode("utf-8-sig")
    except UnicodeError:
        raise ReportError(_FORMAT_ERROR) from None


def _tsv(text, fields, *, campaign_ids=None):
    campaign_column = fields.index("CampaignId") if campaign_ids is not None else None
    permitted = {str(campaign) for campaign in campaign_ids} if campaign_ids is not None else set()
    try:
        rows = csv.reader(io.StringIO(text, newline=""), delimiter="\t", strict=True)
        if next(rows, None) != fields:
            raise ReportError(_FORMAT_ERROR)
        for number, row in enumerate(rows, 1):
            if number > MAX_ROWS:
                raise _rows_error(MAX_ROWS)
            if len(row) != len(fields):
                raise ReportError(_FORMAT_ERROR)
            if campaign_column is not None and row[campaign_column] not in permitted:
                raise ReportError("Отчёт Директа выходит за пределы разрешённых кампаний.")
    except csv.Error:
        raise ReportError(_FORMAT_ERROR) from None
    return text


def _unique_json_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ReportError(_FORMAT_ERROR)
    return obj


def _invalid_json_constant(_):
    raise ReportError(_FORMAT_ERROR)


def _metrika_json(text, args):
    try:
        data = json.loads(text, object_pairs_hook=_unique_json_keys, parse_constant=_invalid_json_constant)
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ReportError(_FORMAT_ERROR)
        for flag in ("contains_sensitive_data", "total_rows_rounded"):
            if flag in data and type(data[flag]) is not bool:
                raise ReportError(_FORMAT_ERROR)

        total = data.get("total_rows")
        rows = data["data"]
        limit, offset = args["limit"], args["offset"]
        if type(total) is not int or total < 0 or type(data.get("sampled")) is not bool or len(rows) > limit:
            raise ReportError(_FORMAT_ERROR)
        rounded = data.get("total_rows_rounded", False)
        if not rounded and len(rows) != min(max(total - offset + 1, 0), limit):
            raise ReportError("API Метрики вернул неполную страницу или число строк изменилось. Повторите выборку.")

        dimensions = args.get("dimensions", [])
        projected = []
        for row in rows:
            if not isinstance(row, dict):
                raise ReportError(_FORMAT_ERROR)
            values, labels = row.get("metrics"), row.get("dimensions", [])
            if (
                not isinstance(values, list) or len(values) != len(args["metrics"])
                or any(type(value) not in (int, float) for value in values)
                or not isinstance(labels, list) or len(labels) != len(dimensions)
                or any(not isinstance(label, dict) for label in labels)
            ):
                raise ReportError(_FORMAT_ERROR)
            clean = {"metrics": values}
            if dimensions:
                clean["dimensions"] = [public_dimension(field, label) for field, label in zip(dimensions, labels)]
            projected.append(clean)

        result = {key: data[key] for key in ("sampled", "total_rows", "contains_sensitive_data", "total_rows_rounded") if key in data}
        for key in ("sample_share", "sample_size", "sample_space", "data_lag"):
            if type(data.get(key)) in (int, float):
                result[key] = data[key]
        for key in ("totals", "min", "max"):
            if isinstance(data.get(key), list) and all(type(value) in (int, float) or value is None for value in data[key]):
                result[key] = data[key]
        result["data"] = projected
        has_more = len(rows) == limit if rounded else offset + len(rows) - 1 < total
        result["pagination"] = {"offset": offset, "limit": limit, "next_offset": offset + len(rows) if has_more else None}
        serialized = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(", ", ": "))
        if len(serialized.encode("utf-8")) > MAX_BYTES:
            raise ReportError(_SIZE_ERROR)
        return serialized
    except ReportError:
        raise
    except (ValueError, RecursionError):
        raise ReportError(_FORMAT_ERROR) from None


async def read_direct_report(client, url, headers, args, *, campaign_ids=None):
    body = _report_body(args)
    body["params"]["Page"] = DIRECT_PAGE
    headers = {
        **headers,
        "processingMode": "auto",
        "returnMoneyInMicros": "false",
        "skipReportHeader": "true",
        "skipReportSummary": "true",
        "Accept-Encoding": "identity",
    }
    for attempt in range(30):
        async with client.stream("POST", url, headers=headers, json=body, timeout=30) as response:
            if response.status_code == 200:
                text = await _body(response, {"text/tab-separated-values", "text/plain"})
                return _tsv(text, args["field_names"], campaign_ids=campaign_ids)
            # The phase-one HTTP client only admits 200, 201 or 202 for this endpoint.
            delay = _retry_delay(response.headers.get("retryIn", "5"))
        if attempt < 29:
            await asyncio.sleep(delay)
    raise ReportError("Отчёт Директа ещё не готов после 30 запросов. Сузьте период или повторите запрос позже.")


async def read_metrika_report(client, url, headers, args):
    params = report_query(args)
    async with client.stream(
        "GET", url, headers={**headers, "Accept-Encoding": "identity"}, params=params, timeout=30,
    ) as response:
        if response.status_code != 200:
            raise ReportError(_FORMAT_ERROR)
        text = await _body(response, {"application/json"})
    return _metrika_json(text, args)
