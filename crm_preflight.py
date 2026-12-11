"""Local read-only commissioning checks for the CRM MCP."""

import argparse
import asyncio
import json
import logging
import os
import ssl
import sys
from collections import Counter

import certifi
import httpx

from crm_leads import CRMError, LEADS, parse_manifest, parsed_leads
from crm_sheets import Settings, _access_token, _read_table
from phase1_readonly import _direct_headers, _require_direct_cabinet
from phase1_reports import MAX_RETRY_SECONDS
from phase1_routing import Registry


async def check_direct(registry, expected, *, transport=None):
    accounts = {}
    for scope in registry.scopes.values():
        accounts.setdefault(scope.client_id, scope)
    verified = 0
    for scope in accounts.values():
        try:
            await asyncio.wait_for(_require_direct_cabinet(
                scope, _direct_headers(scope), transport, max_wait=MAX_RETRY_SECONDS,
            ), timeout=20)
        except Exception:
            continue
        verified += 1
    return {"expected": expected, "configured": len(accounts), "verified": verified,
            "passed": verified == len(accounts) == expected}


async def check_sheets(settings, args, *, transport=None):
    row_manifest = [
        ["snapshot_id", args.snapshot_id], ["schema_version", "1"], ["state", "published"],
        ["exported_at", args.exported_at], ["timezone", args.timezone],
        ["date_from", args.date_from], ["date_to", args.date_to],
        ["dictionary_version", settings.config["dictionary_version"]], ["lead_rows", str(args.rows)],
    ]
    _, period, zone, _, count = parse_manifest(row_manifest, settings.config["dictionary_version"])
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=certifi.where())
    async with httpx.AsyncClient(
        transport=transport, timeout=15, trust_env=False, follow_redirects=False,
        verify=tls, headers={"Accept-Encoding": "identity"},
    ) as client:
        token = await _access_token(client, settings)
        headers = {"Authorization": f"Bearer {token}"}
        rows = await _read_table(client, settings.config["spreadsheet_id"], headers, "leads", LEADS, count)
    groups = parsed_leads(settings.config, rows, zone, period)
    diagnostic = Counter()
    for key, variants in groups.items():
        diagnostic["invalid_lead_id_rows"] += key.startswith("\x00")
        diagnostic["conflicting_leads"] += len(variants) > 1
        for project, _, _, row in variants:
            diagnostic["invalid_client_id_variants"] += row[7] is None
            diagnostic["unmapped_project_variants"] += project is None
            diagnostic["no_project_variants"] += project == ""
            diagnostic["unmapped_stage_variants"] += row[3] not in settings.config["stages"] and row[3] not in settings.config["archived_stages"]
            diagnostic["partial_core_utm_variants"] += any(row[8:]) and not all(row[8:11])
    diagnostic["exact_duplicate_rows"] = len(rows) - sum(map(len, groups.values()))
    return {"rows": len(rows), "diagnostic": dict(diagnostic), "manifest": row_manifest}


def main():
    parser = argparse.ArgumentParser(description="Проверки источников CRM только на чтение.")
    commands = parser.add_subparsers(dest="command", required=True)
    direct = commands.add_parser("direct")
    direct.add_argument("--expected", type=int, default=7)
    sheets = commands.add_parser("sheets")
    sheets.add_argument("--rows", type=int, required=True)
    for name in ("snapshot-id", "exported-at", "timezone", "date-from", "date-to"):
        sheets.add_argument("--" + name, required=True)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        if args.command == "direct":
            result = asyncio.run(check_direct(Registry.from_env(os.environ), args.expected))
        else:
            result = asyncio.run(check_sheets(Settings.from_env(os.environ), args))
    except CRMError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception:
        print("Проверка источника CRM не завершена. Проверьте конфигурацию и доступ.", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("passed") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
