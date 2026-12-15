"""Immutable local versions of the CRM stage dictionary."""

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from jsonschema import Draft202012Validator

from crm_leads import CRMError, _ALIAS, _array, _mapping, _object, trash_categories, validate_config, validate_stage_categories

VERSION = r"[a-z][a-z0-9_-]{0,63}"
_FIELDS = ("stages", "archived_stages", "qualified_stages", "test_category")
_BAD = "Проверьте закрытый справочник стадий CRM."
_STAGE = {"type": "string", "minLength": 1, "maxLength": 512}
_RULES = Draft202012Validator(_object(
    version=_ALIAS, parent={"anyOf": [_ALIAS, {"type": "null"}]},
    categories=_mapping(_object(label={"type": "string", "minLength": 1, "maxLength": 128},
                               trash={"type": "boolean"})),
    stages=_mapping(_ALIAS), archived_stages=_array(_STAGE),
    qualified_stages=_array(_STAGE), test_category=_ALIAS, legacy_trim=_array(_STAGE),
))


def rules_from_config(config, version):
    trash = set(trash_categories(config))
    return {"version": version, "parent": None,
            "categories": {name: {"label": name, "trash": name in trash} for name in config["categories"]},
            "legacy_trim": sorted(set(config["stages"]) | set(config["archived_stages"])),
            **{key: config[key] for key in _FIELDS}}


def apply_rules(config, rules):
    if not _RULES.is_valid(rules) or rules["parent"] == rules["version"]:
        raise CRMError(_BAD)
    if set(rules["qualified_stages"]) != set(config["qualified_stages"]):
        raise CRMError("Версия меняет согласованный перечень квалифицированных стадий.")
    categories = rules["categories"]
    if any(not re.fullmatch(VERSION, key) for key in categories):
        raise CRMError(_BAD)
    trash = [key for key, item in categories.items() if item["trash"]]
    result = {**config, **{key: rules[key] for key in _FIELDS}, "categories": list(categories),
              "trash_categories": trash, "legacy_trim": rules["legacy_trim"]}
    # The legacy field remains in the configuration for older callers.
    validate_stage_categories(result)
    return result


def read_rules(directory, version, *, use_active=False):
    from crm_sheets import _read_private_config, _unique_pairs

    try:
        if use_active and version is None:
            version = _read_private_config(directory / "active", 80).decode("ascii").strip()
        if not isinstance(version, str) or not re.fullmatch(VERSION, version):
            raise ValueError
        data = _read_private_config(directory / f"{version}.json", 2 * 1024 * 1024)
        value = json.loads(data, object_pairs_hook=_unique_pairs)
        if not _RULES.is_valid(value) or version != value["version"]:
            raise ValueError
    except (OSError, ValueError, RecursionError):
        raise CRMError(_BAD) from None
    return value, {"version": version, "sha256": hashlib.sha256(data).hexdigest()}


def publish_version(directory, config, rules):
    from crm_control_resume import private_dir

    apply_rules(config, rules)
    directory.mkdir(mode=0o700, exist_ok=True)
    private_dir(directory)
    if rules["parent"] is not None:
        read_rules(directory, rules["parent"])
    path = directory / f'{rules["version"]}.json'
    try:
        previous, _ = read_rules(directory, rules["version"])
    except CRMError:
        fd, temporary = tempfile.mkstemp(prefix=".rules-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(json.dumps(rules, ensure_ascii=False, indent=2) + "\n")
            os.link(temporary, path)
        except FileExistsError:
            raise CRMError("Эта версия уже существует. Используйте новое имя версии.") from None
        finally:
            Path(temporary).unlink(missing_ok=True)
    else:
        if previous != rules:
            raise CRMError("Эта версия уже существует. Используйте новое имя версии.")


def activate(directory, version):
    from crm_control_resume import private_dir

    private_dir(directory)
    read_rules(directory, version)
    fd, path = tempfile.mkstemp(prefix=".active-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as file:
            file.write(version + "\n")
        os.replace(path, directory / "active")
    finally:
        Path(path).unlink(missing_ok=True)


def main():
    from crm_control_resume import private_dir
    from crm_metrika_discover import _state_json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("publish")
    install.add_argument("--config", required=True, type=Path)
    install.add_argument("--file", required=True, type=Path)
    switch = commands.add_parser("activate")
    switch.add_argument("version")
    commands.add_parser("history")
    args = parser.parse_args()
    try:
        if args.command == "publish":
            publish_version(args.directory, validate_config(_state_json(args.config)), _state_json(args.file))
        elif args.command == "activate":
            activate(args.directory, args.version)
        else:
            private_dir(args.directory)
            active, _ = read_rules(args.directory, None, use_active=True)
            for path in sorted(args.directory.glob("*.json")):
                rules, _ = read_rules(args.directory, path.stem)
                name = rules["version"]
                mark = " (активна)" if name == active["version"] else ""
                print(f'{name}{mark} ← {rules["parent"] or "—"}')
    except (CRMError, OSError, ValueError):
        parser.exit(1, _BAD + "\n")


if __name__ == "__main__":
    main()
