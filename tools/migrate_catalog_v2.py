"""将统一目录迁为新版格式，支持对现有目录进行只读核验。"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "entities": "entities.json",
    "values": "enums_and_cleaning.json",
    "relations": "relations.json",
    "policies": "policies_and_rules.json",
}
ACTIVE_TERMS = ["有效", "生效中", "现行", "在用"]
REMOVED_FIELDS = {
    "default", "sensitive", "exposed", "unit_or_enum", "short_aliases", "time_aliases",
    "time_role", "clarify_candidate", "clarify_note", "replaced_by", "rollup_parent",
    "replaced_by_ref", "rollup_parent_ref", "name_source", "review_priority",
}
REMOVED_RELATIONS = {
    "valid_interval", "fanout_risk", "nullable", "join_grain", "from_column", "to_column", "label", "fanout_note",
}


def _merged(*groups):
    return list(dict.fromkeys(item for group in groups if group for item in group))


def _append_description(field, addition):
    previous = field.get("description") or ""
    if addition and addition not in previous:
        field["description"] = "。".join(filter(None, (previous.rstrip("。"), addition)))


def _enum_dictionaries(tables, legacy_enums, dirty_by_field):
    dictionaries, signatures = {}, {}
    for reference, entries in legacy_enums.items():
        table, column = reference.split(".", 1)
        field = tables[table]["fields"][column]
        signature = tuple(sorted((code, entry["label"]) for code, entry in entries.items()))
        identifier = signatures.setdefault(signature, reference)
        if identifier not in dictionaries:
            dictionaries[identifier] = {
                "dict_id": identifier, "name": field.get("business_name") or column,
                "values": {code: {"label": entry["label"], "aliases": []} for code, entry in entries.items()},
            }
        for code, entry in entries.items():
            target = dictionaries[identifier]["values"][code]
            aliases = []
            for alias in entry.get("aliases", ()):
                if alias != code and alias.strip().lower() == code.strip().lower():
                    dirty_by_field.setdefault(reference, {})[alias] = code
                elif alias not in dirty_by_field.get(reference, {}) and alias not in (code, entry["label"]):
                    aliases.append(alias)
            target["aliases"] = _merged(target["aliases"], aliases)
        field["enum_dict_id"] = identifier
    return dictionaries


def _migrate_values(tables, values):
    if "enums" not in values:
        return
    legacy = values.pop("enums")
    dirty_by_field, rules = {}, {}
    for rule in values["cleaning_rules"]:
        table, column = rule["table"], rule["field"]
        reference = f"{table}.{column}"
        detail = "。".join(filter(None, (rule.get("rule", "").rstrip("。"), rule.get("note"))))
        if rule["mode"] == "guidance":
            tables[table].setdefault("notes", []).append({"text": detail, "fields": [column]})
            continue
        entries = legacy.get(reference, {})
        aliases = {term.strip().lower(): code for code, entry in entries.items()
                   for term in (code, entry["label"], *entry.get("aliases", ()))}
        examples = rule.get("dirty_examples", ())
        mapping = {dirty: aliases.get(dirty.strip().lower(), rule.get("fallback")) for dirty in examples}
        if any(code is None for code in mapping.values()):
            raise ValueError(f"清洗规则 {rule['rule_id']} 含无法确定标准码的样例")
        if entries and (mapping or rule["mode"] == "enum_case_map"):
            dirty_by_field.setdefault(reference, {}).update(mapping)
        rules[reference] = {
            "rule_id": rule["rule_id"], "targets": [{"table": table, "field": column}],
            "mode": rule["mode"], "note": rule.get("note"),
            **({"fallback": rule["fallback"]} if rule.get("fallback") is not None else {}),
        }
        if rule["mode"] in {"expression", "lower_trim"}:
            rules[reference].update(mode="expression", expression=rule["rule"])
        elif rule["mode"] != "enum_case_map":
            raise ValueError(f"清洗规则 {rule['rule_id']} 使用未知模式")
    values["enum_dicts"] = _enum_dictionaries(tables, legacy, dirty_by_field)
    for reference, mapping in dirty_by_field.items():
        if not mapping:
            continue
        table, column = reference.split(".", 1)
        rule = rules.setdefault(reference, {
            "rule_id": reference, "targets": [{"table": table, "field": column}],
        })
        rule.pop("expression", None)
        rule.update(mode="enum_case_map", value_map=mapping)
    values["cleaning_rules"] = list(rules.values())


def migrate(data):
    """转换四类目录资产，可用于转换旧版历史快照。"""
    src = str(ROOT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from catalog.store import normalize_relation_directions

    data = deepcopy(data)
    tables = data["entities"]["tables"]
    policies = data["policies"]
    classes = {entry.get("class_id"): table for table, entry in tables.items() if entry.get("class_id")}
    for item in policies.get("table_selection_policies", ()):
        if "preferred_classes" in item:
            item["preferred_tables"] = [classes[name] for name in item.pop("preferred_classes")]
        if "override_class" in item:
            item["override_table"] = classes[item.pop("override_class")]
    for key in ("intent_examples", "attribution_guidance", "latest_date_roles"):
        policies.pop(key, None)
    for domain in policies.get("domains", ()):
        domain.pop("color", None)
    policies.setdefault("validity_active_terms", ACTIVE_TERMS)

    for entry in tables.values():
        entry.pop("class_id", None)
        entry["aliases"] = _merged(entry.get("aliases"), entry.pop("source_aliases", []), entry.pop("search_aliases", []))
        notes = entry.get("notes") or []
        if isinstance(notes, str):
            notes = [notes]
        entry["notes"] = [{"text": note} if isinstance(note, str) else note for note in notes]
        entry["notes"].extend(
            {"text": "：".join(filter(None, (note.get("title"), note.get("rule")))), "fields": note.get("fields", [])}
            for note in entry.pop("field_relationships", [])
        )
        if entry.get("validity_interval"):
            entry["validity_interval"].pop("active_terms", None)
        for field in entry["fields"].values():
            field["aliases"] = _merged(field.get("aliases"), field.get("short_aliases"), field.get("time_aliases"))
            if field.get("sensitive"):
                field["status"] = "sensitive"
            elif field.get("exposed") is False:
                field["status"] = "hidden"
            field.setdefault("status", "active")
            if field.get("semantic_role") == "measure" and field.get("unit_or_enum"):
                field.setdefault("unit", field["unit_or_enum"])
            field.setdefault("is_technical_time", field.get("time_role") == "technical")
            field.setdefault("clarify_on_ambiguity", bool(field.get("clarify_candidate")))
            _append_description(field, field.get("clarify_note"))
            if replacement := field.get("replaced_by_ref") or field.get("replaced_by"):
                _append_description(field, f"请改用现行替代字段「{replacement}」")
            if parent := field.get("rollup_parent_ref") or field.get("rollup_parent"):
                _append_description(field, f"上卷字段「{parent}」的粒度更粗")
            for key in REMOVED_FIELDS:
                field.pop(key, None)
        entry["primary_key"] = sorted(
            (column for column, field in entry["fields"].items() if field.get("primary_key")),
            key=lambda column: entry["fields"][column]["primary_key"],
        )

    _migrate_values(tables, data["values"])
    relations = []
    for row in data["relations"]["relations"]:
        if row["relation_kind"] == "temporal_scd2" and (interval := row.get("valid_interval")):
            target = tables[row["to_table"]]
            if not target.get("validity_interval"):
                target["validity_interval"] = {
                    **interval, "open_end_null": target["fields"][interval["valid_to"]]["nullable"],
                }
        note = "。".join(filter(None, _merged([row.get("label"), row.get("fanout_note")])))
        if note:
            row.setdefault("note", note)
        for key in REMOVED_RELATIONS:
            row.pop(key, None)
        relations.append(row)
    data["relations"]["relations"] = normalize_relation_directions(relations)
    return data


def main():
    if str(ROOT / "src") not in sys.path:
        sys.path.insert(0, str(ROOT / "src"))
    from catalog.editor import CatalogEditor, _atomic_write, _json_bytes
    from catalog.store import _validate_catalog

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog-dir", type=Path, default=ROOT / "data/platform/catalog")
    parser.add_argument("--check", action="store_true", help="仅核验目录结构和迁移幂等性")
    args = parser.parse_args()
    editor = CatalogEditor(args.catalog_dir)
    try:
        with editor._transaction(read_only=args.check):
            original = {key: (args.catalog_dir / filename).read_bytes() for key, filename in FILES.items()}
            old = {key: json.loads(content) for key, content in original.items()}
            new = migrate(old)
            full = {**new, "metrics": json.loads((args.catalog_dir / "metrics.json").read_bytes())}
            _validate_catalog(full, None)
            if migrate(new) != new:
                raise ValueError("目录迁移不满足幂等性")
            if args.check and old != new:
                raise ValueError("目录尚未迁移，请先执行迁移")
            written = []
            try:
                for key, filename in FILES.items():
                    if old[key] != new[key]:
                        _atomic_write(args.catalog_dir / filename, _json_bytes(new[key]))
                        written.append(key)
            except OSError:
                for key in reversed(written):
                    _atomic_write(args.catalog_dir / FILES[key], original[key])
                raise
        counts = Counter(row["relation_kind"] for row in new["relations"]["relations"])
        print(f"目录核验通过，共 {sum(counts.values())} 条关联、{len(new['values']['enum_dicts'])} 个枚举字典，迁移可重复执行。")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"目录迁移失败：{error}\n")


if __name__ == "__main__":
    main()
