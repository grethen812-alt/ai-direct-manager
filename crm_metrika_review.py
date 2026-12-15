"""Проверка спорных привязок Метрики и доступа к ранее настроенным счётчикам."""

import argparse
import asyncio
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import httpx

from crm_leads import CRMError, _day
from crm_metrika_goals import goal_settings
from crm_metrika_discover import _save_json, _state_json
from crm_metrika_verify import allowed_campaigns, candidate_rows, credentials, observed_visits, request
from crm_sheets import Settings
from phase1_readonly import UpstreamError, _METRIKA, _tls_context
from phase1_routing import REGISTRY_ENV


_TAG = re.compile(
    r"""\bym\s*\(\s*['"]?(\d+)['"]?\s*,\s*['"]init['"]|"""
    r"""\bYa\s*\.\s*Metrika2?\s*\(\s*\{\s*['"]?id['"]?\s*:\s*(\d+)|"""
    r"""(?:https?:)?//(?:mc\.yandex\.(?:ru|com)|mc\.yandex\.net)/watch/(\d+)\b"""
)
_PAGE_LIMIT = 1024 * 1024


class PublicHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        if not addresses or any(
            not ipaddress.ip_address(info[4][0]).is_global or ipaddress.ip_address(info[4][0]).is_multicast
            for info in addresses
        ):
            raise ValueError
        raw = socket.create_connection(addresses[0][4][:2], self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def landing_tags(domain, path):
    with closing(PublicHTTPSConnection(domain, timeout=5, context=_tls_context())) as client:
        client.request("GET", path, headers={"Accept": "text/html", "Accept-Encoding": "identity"})
        response = client.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "text/html":
            return None
        body = response.read(_PAGE_LIMIT + 1)
        if len(body) > _PAGE_LIMIT:
            return None
    html = re.sub(r"<!--.*?-->", "", body.decode("utf-8", errors="replace"), flags=re.DOTALL)
    return {int(group) for match in _TAG.findall(html) for group in match if group}


def pilot_counters(registry):
    return {
        registry["counters"][ref]["id"]
        for scope in registry["scopes"].values()
        if registry["landings"].get(scope.get("landing"), {}).get("product") == "mysnab"
        for ref in scope["counters"]
    }


def plan(rows):
    required, disputed = set(), []
    for key, counters, pages, unresolved in rows:
        required.update(counters)
        if counters and pages and (len(counters) > 1 or unresolved):
            disputed.append((key, counters, pages, unresolved))
    return required, disputed


def coverage_status(evidence, unresolved):
    if unresolved or any(row["visits"] is None for row in evidence):
        return "needs_review"
    observed = [row for row in evidence if row["visits"]]
    if len(observed) > 1:
        return "overlap_possible"
    if len(observed) == 1 and observed[0]["tag"] == "found":
        return "one_observed_candidate"
    return "needs_review"


def review_signature(allowed, rows, pilot, additional_counters, start, end, full_review):
    return sha256(json.dumps(
        [rows, sorted(pilot), sorted(additional_counters), start.isoformat(), end.isoformat(), full_review,
         sorted((key, allowed[key].client_id) for key, *_ in rows)], ensure_ascii=False,
    ).encode()).hexdigest()


async def review(allowed, rows, pilot, token, start, end, output, *, transport=None, inspect_page=landing_tags,
                 full_review=False, additional_counters=(), metadata_day=None):
    required, disputed = plan(rows)
    if full_review:
        disputed = [row for row in rows if row[1] and row[2]]
    signature = review_signature(allowed, rows, pilot, additional_counters, start, end, full_review)
    access, findings = {}, []
    if output.exists():
        previous = _state_json(output)
        if previous.get("signature") == signature and (full_review or not previous["complete"]):
            if previous.get("metadata_day") == metadata_day:
                access.update({int(counter): info for counter, info in previous["access"].items()
                               if info["status"] == "available" and "goals_status" not in info})
            findings.extend(row for row in previous["findings"]
                            if all(item["visits"] is not None for item in row["evidence"]))
    done = {(row["product"], row["account"], row["campaign_id"], row["domain"], row["path"])
            for row in findings}
    headers = {"Authorization": f"OAuth {token}"}
    limit = asyncio.Semaphore(3)

    async def call(operation, label):
        async with limit:
            return await request(operation, label, lambda text: print(text, flush=True))

    def publish(complete=False):
        result = {"signature": signature, "complete": complete, "date_from": start.isoformat(), "date_to": end.isoformat(),
                  "mysnab_pilot_ids": sorted(pilot), "access": access, "findings": findings,
                  "aggregation": "do_not_sum_across_counters", "metadata_day": metadata_day}
        _save_json(output, result)
        return result

    async with httpx.AsyncClient(
        verify=_tls_context(), trust_env=False, follow_redirects=False, timeout=10, transport=transport,
    ) as client:
        async def read(counter, suffix=""):
            response = await client.get(f"{_METRIKA}/management/v1/counter/{counter}{suffix}", headers=headers)
            if response.status_code in {429, 500, 502, 503, 504}:
                raise httpx.NetworkError("Временная ошибка API")
            response.raise_for_status()
            return response.json()

        async def metadata(counter):
            try:
                data = (await call(lambda: read(counter), f"[Метрика] Счётчик {counter}"))["counter"]
                if type(data["id"]) is not int or data["id"] != counter:
                    raise ValueError
                info = {"status": "available", **{key: data[key] for key in ("name", "site", "site2", "mirrors2", "time_zone_name")
                                                  if key in data}}
            except httpx.HTTPStatusError as exc:
                return {"status": f"http_{exc.response.status_code}"}
            except (httpx.RequestError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
                return {"status": "unavailable"}
            if full_review or any(counter in ids for _, ids, _, _ in disputed) or counter in pilot:
                try:
                    data = await call(lambda: read(counter, "/goals"), f"[Метрика] Цели {counter}")
                    info["goals"] = [{**{key: goal[key] for key in ("id", "name", "type") if key in goal},
                                      **goal_settings(goal)} for goal in data["goals"]]
                except (httpx.HTTPError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
                    info["goals_status"] = "unavailable"
            return info

        async def evidence(key, counter, page, tags):
            visits = None
            visit_reason = "counter_unavailable"
            if access[counter]["status"] == "available":
                try:
                    visits = await call(lambda: observed_visits(
                        allowed[key], key[2], counter, token, page, start, end, transport, empty_is_unknown=True),
                        f"[Метрика] Визиты кампании {key[2]} / {counter}")
                except (httpx.HTTPError, asyncio.TimeoutError, UpstreamError, ValueError, KeyError, TypeError) as exc:
                    visit_reason = type(exc).__name__
                else:
                    visit_reason = "empty_response" if visits is None else "observed"
            tag = "unknown" if tags is None else "found" if counter in tags else "not_seen_in_html"
            return {"counter_id": counter, "visits": visits, "tag": tag, "visit_reason": visit_reason}

        async def run():
            for counter in sorted(required | pilot | set(additional_counters)):
                if counter not in access:
                    access[counter] = await metadata(counter)
                    publish()
            inspected = {}
            for key, ids, pages, unresolved in disputed:
                for page in pages:
                    if (*key, *page) in done:
                        continue
                    if page not in inspected:
                        print(f"[Лендинг] Проверка HTML для кампании {key[2]}", flush=True)
                        try:
                            inspected[page] = await call(
                                lambda: asyncio.to_thread(inspect_page, *page), "[Лендинг] Чтение HTML")
                        except (OSError, ValueError, http.client.HTTPException, asyncio.TimeoutError):
                            inspected[page] = None
                    checks = await asyncio.gather(*(evidence(key, counter, page, inspected[page]) for counter in ids))
                    findings.append({"product": key[0], "account": key[1], "campaign_id": key[2],
                                     "domain": page[0], "path": page[1], "evidence": checks,
                                     "status": coverage_status(checks, unresolved)})
                    publish()

        try:
            await asyncio.wait_for(run(), 300)
        except asyncio.TimeoutError:
            return publish()
    return publish(complete=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="Показать ID для выдачи доступа")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    root = Path.home() / ".config/ai-performance-manager"
    folder = root / "metrika-first-run"
    try:
        registry = _state_json(Path(os.environ[REGISTRY_ENV]))
        if args.list:
            previous = _state_json(folder / "active-verification.json")
            ids = {counter for row in previous["results"] for counter in row.get("counter_ids", ())}
            pilot = pilot_counters(registry)
            print("Активные кампании, включая спорные:", *sorted(ids))
            print("Майснаб, ранее настроенные:", *sorted(pilot))
            if not pilot:
                raise CRMError("В реестре аудитора не найдены прежние привязки Майснаба.")
            return
        previous = _state_json(folder / "active-verification.json")
        start, end = _day(previous["date_from"]), _day(previous["date_to"])
        allowed = allowed_campaigns(Settings.from_env(os.environ), start, end)
        rows = candidate_rows(_state_json(folder / "active-candidates.json"), allowed)
        tokens = credentials({}, [root / "auditor-metrika.env"])
        if len(tokens) != 1:
            raise CRMError("В закрытом auditor-metrika.env должен быть один токен Метрики.")
        pilot = pilot_counters(registry)
        if not pilot:
            raise CRMError("В реестре аудитора не найдены прежние привязки Майснаба.")
        output = folder / "counter-review.json"
        result = asyncio.run(review(allowed, rows, pilot, tokens[0][1], start, end, output))
    except CRMError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Проверка остановлена ({type(exc).__name__}). Проверьте закрытые файлы и окружение аудитора.")
    print(json.dumps({
        "counters_checked": len(result["access"]),
        "counters_available": sum(item["status"] == "available" for item in result["access"].values()),
        "mysnab_pilot_counters": len(result["mysnab_pilot_ids"]),
        "landing_pairs_checked": len(result["findings"]), "complete": result["complete"],
    }, ensure_ascii=False))
    print("Закрытая детализация:", output)


if __name__ == "__main__":
    main()
