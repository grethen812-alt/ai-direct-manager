"""Metrika report fields and the data boundary for the read-only MCP profile."""

import re
from urllib.parse import unquote, urlsplit, urlunsplit

from tools_metrika import _report_params

ATTRIBUTIONS = ("last", "cross_device_first", "cross_device_last_significant", "automatic")
FIELD = re.compile(r"ym:(?:s|pv|ev|ad|dl|ep|sp):(?:<attribution>)?[A-Za-z][A-Za-z0-9_]*")
_ALTERNATE_SOURCE = re.compile(
    r"^(?:first|lastSign|lastSignificant|lastDirect|crossDeviceFirst|crossDeviceLastSignificant|"
    r"cross_device_first|cross_device_last_significant|automatic)"
    r"(?:TrafficSource|AdvEngine|DirectClick|DirectID|Direct[A-Z]|Source|Search|Referer|Social|UTM)",
    re.I,
)
_CUSTOM_PARAMETER = re.compile(r"(?:params|userparams|eventparams|hitparams|userclientuserid|useruserid|^userid$)", re.I)
_DIRECT_IDENTIFIER = re.compile(r"(?:email|e_mail|telephone|phone|full_?name|passport|address|token|password)", re.I)
_CONTACT = re.compile(r"[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}|(?<!\w)\+?\d[\d ()-]{8,}\d(?!\w)")
_SECRET = re.compile(r"(?i)(?:bearer\s+|(?:token|secret|password|api[_-]?key)\s*[:=]\s*)\S+")
_GOAL = re.compile(r"goal([0-9]+)", re.I)


def report_query(args):
    params = _report_params(args)
    params["offset"] = args["offset"]
    for key in ("attribution", "accuracy", "include_undefined"):
        if key in args:
            params[key] = args[key]
    return params


def scoped_fields_allowed(fields, goals):
    for field in fields:
        if not field.startswith("ym:s:"):
            return False
        name = field.split(":", 2)[2]
        if _ALTERNATE_SOURCE.match(name):
            # Alternate models must use the placeholder, so the scope can guard that model too.
            return False
        if goals is not None and (
            "goal" in _GOAL.sub("", name).lower()
            or any(int(goal) not in goals for goal in _GOAL.findall(name))
        ):
            return False
    return True


def segment_conditions(segments, goals):
    conditions = []
    for segment in segments:
        field, value = segment["field"], segment["value"]
        if not FIELD.fullmatch(field) or not scoped_fields_allowed([field], goals):
            raise ValueError
        name = field.split(":", 2)[2]
        if _CUSTOM_PARAMETER.search(name) or _DIRECT_IDENTIFIER.search(name):
            raise ValueError
        if isinstance(value, str):
            if not value.isprintable() or _CONTACT.search(unquote(value)) or _SECRET.search(unquote(value)):
                raise ValueError
            escaped = value.replace("\\", "\\\\").replace("'", "\\'")
            value = f"'{escaped}'"
        elif type(value) is not int:
            raise ValueError
        conditions.append(f"{field}=={value}")
    return conditions


def _url_label(value):
    parsed = urlsplit(value)
    if parsed.scheme in {"", "http", "https"} and parsed.hostname:
        return urlunsplit((parsed.scheme, parsed.hostname, parsed.path, "", ""))
    return value.split("?", 1)[0].split("#", 1)[0]


def public_dimension(field, dimension):
    """Suppress free-form custom parameters rather than guessing whether a name is a person."""
    name = field.split(":", 2)[2]
    if _CUSTOM_PARAMETER.search(name) or _DIRECT_IDENTIFIER.search(name):
        return {"redacted": True}

    projected = {}
    for key in ("id", "name"):
        value = dimension.get(key)
        if value is None:
            continue
        if name.lower() == "clientid":
            # Keep the exact decimal string. ClientID can exceed JavaScript's safe integer.
            if type(value) in (str, int) and re.fullmatch(r"[0-9]{1,20}", str(value)):
                projected[key] = str(value)
                continue
            return {"redacted": True}
        if type(value) is int:
            projected[key] = value
        elif isinstance(value, str):
            if "url" in name.lower() or value.startswith(("http://", "https://")):
                value = _url_label(value)
            inspected = unquote(value)
            if _CONTACT.search(inspected) or _SECRET.search(inspected):
                return {"redacted": True}
            projected[key] = value
    return projected
