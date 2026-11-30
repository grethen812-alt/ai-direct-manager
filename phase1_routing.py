"""Private registry and per-process access policy for the phase-one MCP profile."""

import json
import os
import re
import stat
from dataclasses import dataclass, field
from datetime import date
from itertools import combinations
from pathlib import Path

from jsonschema import Draft202012Validator

REGISTRY_ENV = "YD_PHASE1_REGISTRY_FILE"
PROFILE_ENV = "YD_PHASE1_PROFILE"


class InvalidConfiguration(ValueError):
    pass


class RequestDenied(ValueError):
    pass


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise RequestDenied
    return result


_ALIAS = {"type": "string", "pattern": r"^[a-z][a-z0-9_-]{0,63}\Z"}
_ID = {"type": "integer", "minimum": 1, "maximum": 2**63 - 1}
_DAY = {"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z"}
_TOKEN_REF = {"type": "string", "pattern": r"^YD_PHASE1_SECRET_[A-Z0-9_]{1,80}\Z"}
_URL = {
    "type": "string",
    "maxLength": 512,
    # Exact ASCII URLs, with encoded non-ASCII characters and no filter metacharacters.
    "pattern": r"^https?://[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/[a-zA-Z0-9._~%/:?&=+-]*\Z",
}


def _object(required, **optional):
    return {
        "type": "object", "required": list(required), "additionalProperties": False,
        "properties": {**required, **optional},
    }


def _list(items, minimum=1):
    return {"type": "array", "items": items, "minItems": minimum, "uniqueItems": True}


def _map(values, minimum=1):
    return {
        "type": "object", "minProperties": minimum, "propertyNames": _ALIAS,
        "additionalProperties": values,
    }


_SCHEMA = Draft202012Validator(_object({
    "version": {"type": "integer", "const": 1},
    "accounts": _map(_object(
        {"client_id": _ID, "token_env": _TOKEN_REF},
        login={"type": "string", "pattern": r"^[A-Za-z0-9._@-]{1,128}\Z"},
    )),
    "counters": _map(_object({"id": _ID, "token_env": _TOKEN_REF})),
    "landings": _map(_object({"product": _ALIAS, "entry_urls": _list(_URL)})),
    "scopes": _map(_object({
        "account": _ALIAS, "campaign_ids": _list(_ID), "valid_from": _DAY,
        "counters": _map(_list(_ID, 0), 0),
    }, landing=_ALIAS, valid_to=_DAY)),
    "profiles": _map(_list(_ALIAS)),
}))

# Restrict the shared counter to aggregate visit metrics and explicit scoped goals.
_METRICS = frozenset({"ym:s:visits", "ym:s:users", "ym:s:pageviews", "ym:s:bounceRate"})
_DIMENSIONS = frozenset({"ym:s:date", "ym:s:startURL", "ym:s:lastDirectClickOrder"})
_GOAL_METRIC = re.compile(r"ym:s:goal([1-9][0-9]{0,18})(?:reaches|visits|conversionRate)")


@dataclass(frozen=True)
class Counter:
    id: int
    token: str = field(repr=False)
    goals: frozenset


@dataclass(frozen=True)
class Scope:
    client_id: int
    login: str = field(repr=False)
    direct_token: str = field(repr=False)
    product: str | None
    landing: str | None
    entry_urls: tuple
    campaign_ids: tuple
    direct_campaign_ids: tuple
    valid_from: date
    valid_to: date
    counters: dict = field(repr=False)

    def resolve(self, arguments):
        args = {key: value for key, value in arguments.items() if key not in {"scope", "product", "landing"}}
        if (
            arguments.get("product", self.product) != self.product
            or arguments.get("landing", self.landing) != self.landing
        ):
            raise RequestDenied
        return args

    def check_period(self, start, end):
        if not self.valid_from <= start <= end <= self.valid_to:
            raise RequestDenied

    def scope_direct(self, name, args):
        key = "ids" if name == "yd_campaigns_get" else "campaign_ids"
        ids = args.get(key, self.direct_campaign_ids)
        if not ids or any(type(value) is not int or value not in self.direct_campaign_ids for value in ids):
            raise RequestDenied
        return {**args, key: list(dict.fromkeys(ids))}

    def scope_metrika(self, args, counter):
        ids = args.get("campaign_ids", self.campaign_ids)
        if (
            not ids or any(type(value) is not int or value not in self.campaign_ids for value in ids)
            or any(dimension not in _DIMENSIONS for dimension in args.get("dimensions", []))
        ):
            raise RequestDenied
        for metric in args["metrics"]:
            if metric in _METRICS:
                continue
            goal = _GOAL_METRIC.fullmatch(metric)
            if goal is None or int(goal[1]) not in counter.goals:
                raise RequestDenied
        fields = set(args["metrics"]) | set(args.get("dimensions", []))
        if any(field.removeprefix("-") not in fields for field in args.get("sort", [])):
            raise RequestDenied

        filters = _visit_filter(dict.fromkeys(ids), self.entry_urls)
        return {**args, "filters": filters}


def _visit_filter(campaigns, urls):
    # Scope predicates use the same visit namespace and intersect at the API.
    orders = [f"ym:s:lastDirectClickOrder=={campaign}" for campaign in campaigns]
    pages = [f"ym:s:startURL=='{url}'" for url in urls]
    return "(" + " OR ".join(orders) + ") AND (" + " OR ".join(pages) + ")"


@dataclass(frozen=True)
class Registry:
    scopes: dict = field(repr=False)

    @classmethod
    def from_env(cls, env):
        try:
            path = Path(env[REGISTRY_ENV])
            if not path.is_absolute():
                raise ValueError
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path, flags), encoding="utf-8") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise ValueError
                data = json.load(
                    source, object_pairs_hook=_unique_keys, parse_float=_reject_json_number,
                    parse_constant=_reject_json_number,
                )
            return cls(_load_scopes(data, env[PROFILE_ENV], env))
        except (AttributeError, KeyError, OSError, ValueError, RecursionError):
            raise InvalidConfiguration(
                "Некорректная конфигурация областей MCP. Проверьте реестр, профиль доступа и ссылки на секреты."
            ) from None


def _reject_json_number(_):
    raise ValueError


def _token(env, ref):
    token = env[ref]
    if not re.fullmatch(r"[!-~]+", token):
        raise ValueError
    return token


def _load_scopes(data, profile, env):
    if not _SCHEMA.is_valid(data):
        raise ValueError
    accounts, counters, landings = (data[key] for key in ("accounts", "counters", "landings"))
    if len({item["client_id"] for item in accounts.values()}) != len(accounts):
        raise ValueError
    if len({item["id"] for item in counters.values()}) != len(counters):
        raise ValueError
    logins = [item["login"].casefold() for item in accounts.values() if "login" in item]
    if len(set(logins)) != len(logins):
        raise ValueError
    if {item["token_env"] for item in accounts.values()} & {item["token_env"] for item in counters.values()}:
        raise ValueError

    bindings = data["scopes"]
    periods = {}
    campaign_locations = {}
    for name, binding in bindings.items():
        account = binding["account"]
        if account not in accounts or not binding["counters"].keys() <= counters.keys():
            raise ValueError
        landing = binding.get("landing")
        if landing is None and binding["counters"]:
            raise ValueError
        urls = landings[landing]["entry_urls"] if landing is not None else ()
        ids = binding["campaign_ids"]
        if binding["counters"] and (len(ids) + len(urls) > 20 or len(_visit_filter(ids, urls)) > 10000):
            raise ValueError
        start = date.fromisoformat(binding["valid_from"])
        end = date.fromisoformat(binding["valid_to"]) if "valid_to" in binding else date.max
        if start > end:
            raise ValueError
        periods[name] = (start, end)
        for campaign in ids:
            owner, locations = campaign_locations.setdefault(campaign, (account, set()))
            if account != owner:
                raise ValueError
            if landing is not None:
                locations.add(landing)

    for first, second in combinations(bindings, 2):
        a, b = bindings[first], bindings[second]
        if (
            a["counters"].keys() & b["counters"].keys()
            and set(a["campaign_ids"]).intersection(b["campaign_ids"])
            and set(landings[a["landing"]]["entry_urls"]).intersection(landings[b["landing"]]["entry_urls"])
            and max(periods[first][0], periods[second][0]) <= min(periods[first][1], periods[second][1])
        ):
            raise ValueError

    grants = data["profiles"]
    if any(not set(names) <= bindings.keys() for names in grants.values()):
        raise ValueError
    scopes = {}
    for name in grants[profile]:
        binding = bindings[name]
        account = accounts[binding["account"]]
        landing_key = binding.get("landing")
        landing = landings.get(landing_key, {})
        direct_token = _token(env, account["token_env"])
        scoped_counters = {
            counters[key]["id"]: Counter(counters[key]["id"], _token(env, counters[key]["token_env"]), frozenset(goals))
            for key, goals in binding["counters"].items()
        }
        ids = tuple(binding["campaign_ids"])
        scopes[name] = Scope(
            account["client_id"], account.get("login", ""), direct_token, landing.get("product"), landing_key,
            tuple(landing.get("entry_urls", ())), ids,
            tuple(campaign for campaign in ids if landing_key is None or len(campaign_locations[campaign][1]) == 1),
            *periods[name], scoped_counters,
        )

    if {scope.direct_token for scope in scopes.values()} & {
        counter.token for scope in scopes.values() for counter in scope.counters.values()
    }:
        raise ValueError
    return scopes
