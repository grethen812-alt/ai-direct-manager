"""Resolve private reporting assignments for an account on a given date."""

import re
from dataclasses import dataclass
from datetime import date, timedelta

from crm_leads import CRMError

_BAD_HISTORY = "Проверьте закрытый справочник подрядчиков и даты назначений."


@dataclass(frozen=True)
class AccountAssignment:
    login: str
    starts: tuple[tuple[date, str], ...]

    def at(self, day):
        return next((name for start, name in reversed(self.starts) if start <= day), None)

    def intervals(self, first, last):
        boundaries = [first, *(start for start, _ in self.starts if first < start <= last)]
        return [(start, boundaries[index + 1] - timedelta(days=1) if index + 1 < len(boundaries) else last,
                 self.at(start))
                for index, start in enumerate(boundaries)]


def parse_history(value):
    if (not isinstance(value, dict) or set(value) != {"version", "accounts"}
            or value["version"] != 1 or not isinstance(value["accounts"], list)):
        raise CRMError(_BAD_HISTORY)
    result, logins = {}, set()
    for entry in value["accounts"]:
        if not isinstance(entry, dict) or set(entry) != {"product", "account", "login", "assignments"}:
            raise CRMError(_BAD_HISTORY)
        product, account, login, assignments = (entry[key] for key in ("product", "account", "login", "assignments"))
        if (any(not isinstance(item, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,59}", item)
                for item in (product, account)) or not isinstance(login, str) or not re.fullmatch(r"e-[0-9]+", login)
                or (product, account) in result or login in logins or not isinstance(assignments, list) or not assignments):
            raise CRMError(_BAD_HISTORY)
        starts = {}
        for assignment in assignments:
            if not isinstance(assignment, dict) or set(assignment) != {"since", "contractor"}:
                raise CRMError(_BAD_HISTORY)
            since, contractor = assignment["since"], assignment["contractor"]
            if (not isinstance(since, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", since)
                    or not isinstance(contractor, str) or not 1 <= len(contractor) <= 120
                    or contractor != contractor.strip() or not contractor.isprintable()):
                raise CRMError(_BAD_HISTORY)
            try:
                day = date.fromisoformat(since)
            except ValueError:
                raise CRMError(_BAD_HISTORY) from None
            if day in starts:
                raise CRMError(_BAD_HISTORY)
            starts[day] = contractor
        result[product, account] = AccountAssignment(login, tuple(sorted(starts.items())))
        logins.add(login)
    return result
