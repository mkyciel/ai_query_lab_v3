"""从仓库内的 v2 资产构建统一语义目录。"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from catalog.editor import catalog_file_lock
from db_connector import SQLiteConnector
from project_paths import CATALOG_DIR, LEGACY_V2_PLATFORM_DIR
from security_policy import effective_sensitive_columns, is_sensitive_column

PHASE1_TABLES = (
    "dwd_user_info", "dwd_user_risk_level_hist", "dwd_credit_application",
    "dwd_loan_application", "dwd_repay_schedule", "dwd_coll_case", "dim_loan_product",
)
REMARK = re.compile(r"[。；，、（(]")
REMARK_CLAUSE = re.compile(r"[。；;，,（(]")
NAME_PREFIX = re.compile(r"^(?:(?:本有效期内|该版本|本次|此次|当次|当前|本期|当期|实际|正式)\s*的?\s*)+")
PHYSICAL_KEYS = {"column", "type", "nullable", "primary_key", "default"}
ALIAS_STOP_WORDS = {"一个", "一种", "一定", "一些", "任何", "其他", "其中", "相应", "有关", "相关", "对应", "所有"}


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"无法读取目录资产 {path}（{error}）") from error


def _write_bytes(path, content):
    # 先写入同一文件系统上的临时文件，读者只会看到完整的文件。
    with TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        staged.write_bytes(content)
        staged.replace(path)


def write_json(path, data):
    _write_bytes(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _noun_aliases(*texts):
    for text in texts:
        _, separator, suffix = text.rpartition("的")
        if not separator:
            continue
        phrase = re.match(r"[\u3400-\u9fff]{2,}", suffix.lstrip())
        if phrase:
            noun = phrase.group()
            for alias in (noun, noun[-2:]):
                if alias not in ALIAS_STOP_WORDS:
                    yield alias


def _field_entry(table, physical, old, manual, sensitive_columns):
    column = physical["name"]
    description = old["description"]
    sensitive = is_sensitive_column(table, column, sensitive=sensitive_columns)
    status = "sensitive" if sensitive else old["status"]
    time_role = old.get("time_role")
    if time_role == "business":
        if re.search(r"(?:^|_)(?:effective|valid)_from$", column):
            time_role = "effective"
        elif re.search(r"(?:^|_)(?:effective|valid)_to$", column):
            time_role = "expiry"
        elif column.startswith("snapshot_"):
            time_role = "snapshot"
    direct = len(description) <= 10 and not REMARK.search(description)
    stem = REMARK_CLAUSE.split(description, maxsplit=1)[0].strip() or description
    core = NAME_PREFIX.sub("", stem).strip() or stem
    name = description if direct else core
    phrase = re.sub(r"(?:的)?(?:字段|标记|代码|编码|编号|时间戳|时间|日期)$", "", core)
    names = () if direct else (core, stem, phrase)
    aliases = [alias for alias in dict.fromkeys((*names, *_noun_aliases(name, description)))
               if len(alias) >= 2]
    if physical["pk"]:
        role = "primary_key"
    elif time_role:
        role = "time"
    elif old.get("enum") or re.search(r"(?:^|_)(?:id|no|code|flag|level|grade|type|status)$", column):
        role = "dimension"
    elif re.search(r"INT|REAL|NUM|DEC|FLOAT|DOUBLE", physical["type"], re.I):
        role = "measure"
    else:
        role = "dimension"
    if status != "active":
        review, priority = "inactive", 0.0
    elif direct:
        review, priority = "auto_ok", 0.0
    else:
        review = "pending_review"
        priority = float(min(100, 10 + max(0, len(description) - 10) * 2 + len(REMARK.findall(description)) * 8))
    field = {
        "column": column, "type": physical["type"],
        "nullable": not bool(physical["notnull"]), "primary_key": physical["pk"],
        "default": physical["dflt_value"], "business_name": name,
        "short_aliases": aliases or ([] if direct else [core]),
        "name_source": "auto_direct" if direct else "auto_extracted",
        "review_status": review, "review_priority": priority, "semantic_role": role,
        "status": status, "sensitive": sensitive, "exposed": old["exposed"] and not sensitive,
        "replaced_by": old.get("replaced_by"), "rollup_parent": None,
        "time_role": time_role, "time_grain": old.get("time_grain"),
        "time_aliases": old.get("time_aliases", []),
        "clarify_candidate": old.get("clarify_candidate", False),
        "clarify_note": old.get("clarify_note"), "description": description,
        "unit_or_enum": old.get("unit_or_enum"),
    }
    if manual.get("name_source") == "manual":
        field.update({key: value for key, value in manual.items() if key not in PHYSICAL_KEYS})
    if sensitive or field.get("sensitive") or field["status"] == "sensitive":
        field.update(status="sensitive", sensitive=True, exposed=False, review_status="inactive")
    return field


def _infer_rollups(fields):
    for column, field in fields.items():
        if field["name_source"] == "manual" or field["status"] != "active":
            continue
        stem = re.sub(r"_(?:id|name|code)$", "", column)
        for suffix in ("type", "level", "group", "category"):
            parent = f"{stem}_{suffix}"
            if parent in fields and fields[parent]["status"] == "active":
                field["rollup_parent"] = parent
                break


def _build_tables(obda, ontology, schema, previous):
    metadata = {item["table"]: item for item in obda["classes"].values()}
    if set(metadata) != set(schema):
        raise ValueError(f"物理表与旧目录不一致：{sorted(metadata.keys() ^ schema.keys())}")
    sensitive = effective_sensitive_columns(obda)
    tables = {}
    for table, columns in schema.items():
        old = metadata[table]
        old_fields = old["fields"]
        if set(old_fields) != {column["name"] for column in columns}:
            raise ValueError(f"表 {table} 的物理列与旧目录不一致")
        prior_fields = previous.get(table, {}).get("fields", {})
        fields = {
            column["name"]: _field_entry(table, column, old_fields[column["name"]],
                                         prior_fields.get(column["name"], {}), sensitive)
            for column in columns
        }
        extra = ontology["classes"][old["class_id"]]
        if any(field["time_role"] == "effective" for field in fields.values()) and any(
            field["time_role"] == "expiry" for field in fields.values()
        ) and not old["default_time_field"]:
            for field in fields.values():
                if field["name_source"] != "manual" and field["semantic_role"] == "dimension":
                    field["semantic_role"] = "history_attr"
        _infer_rollups(fields)
        relations = extra.get("field_relationships", [])
        # 仅在命名可匹配到现行字段时推断替代关系。
        for column, field in fields.items():
            if field["status"] != "deprecated" or field["name_source"] == "manual" or field["replaced_by"]:
                continue
            stem = re.sub(r"^legacy_|_(?:legacy|old|v\d+)$", "", column)
            for candidate in (stem, re.sub(r"_amt$", "_amount", stem)):
                if candidate in fields and fields[candidate]["status"] == "active":
                    field["replaced_by"] = candidate
                    break
        tables[table] = {
            key: old[key] for key in ("table", "class_id", "name", "domain_id", "description", "default_time_field")
        }
        tables[table].update(
            primary_key=[field["column"] for field in sorted(fields.values(), key=lambda field: field["primary_key"])
                         if field["primary_key"]],
            source_aliases=extra.get("source_aliases", []), search_aliases=extra.get("search_aliases", []),
            usage_scope=extra.get("usage_scope"), field_relationships=relations, fields=fields,
        )
        # 有效期只在新目录中登记，重建时沿用已有内容。
        if interval := previous.get(table, {}).get("validity_interval"):
            tables[table]["validity_interval"] = interval
    return tables


def _build_relations(obda, physical_fks, tables):
    actual_fks = {
        (fk["from_table"], fk["from_column"], fk["to_table"],
         fk["to_column"] or tables[fk["to_table"]]["primary_key"][fk["seq"]])
        for fk in physical_fks
    }
    result = []
    for item in obda["relations"]:
        source = obda["classes"][item["source"]]["table"]
        target = obda["classes"][item["target"]]["table"]
        fk = item.get("foreign_key")
        kind = item["relation_kind"]
        time_field = item.get("time_field")
        interval = None
        pairs = [(name, name) for name in item.get("join_columns", [])]
        if fk:
            key = tuple(fk[name] for name in ("from_table", "from_column", "to_table", "to_column"))
            if key not in actual_fks:
                raise ValueError(f"关联 {item['id']} 引用的物理外键不存在")
            pairs = [(key[1], key[3])] if key[0] == source else [(key[3], key[1])]
        if kind == "scd2_temporal":
            kind = "temporal_scd2"
            match = re.fullmatch(r"(\w+)\s*<=\s*\w+\s*<\s*(\w+)", item["valid_interval"])
            if not match or not set(match.groups()) <= tables[target]["fields"].keys():
                raise ValueError(f"关联 {item['id']} 的生效区间无效")
            interval = {"valid_from": match[1], "valid_to": match[2],
                        "from_inclusive": True, "to_inclusive": False}
        if any(left not in tables[source]["fields"] or right not in tables[target]["fields"]
               for left, right in pairs) or (time_field and time_field not in tables[source]["fields"]):
            raise ValueError(f"关联 {item['id']} 引用了不存在的列")
        relation = {
            "relation_id": item["id"], "from_table": source, "to_table": target,
            "from_column": pairs[0][0] if pairs else None, "to_column": pairs[0][1] if pairs else None,
            "join_columns": [{"from_column": left, "to_column": right} for left, right in pairs],
            "cardinality": item["cardinality"], "relation_kind": kind, "fanout_risk": item["fanout_risk"],
            "fanout_note": item.get("fanout_note"), "label": item["label"],
            "source": "physical_fk" if fk else "custom", "time_field": time_field,
            "valid_interval": interval, "nullable": item.get("nullable"),
        }
        if "join_grain" in item:
            relation["join_grain"] = item["join_grain"]
        result.append(relation)
    return result


def _enums_and_cleaning(obda, ontology):
    enums = {}
    for key, values in obda["enum_aliases"].items():
        enums[key] = {
            code: {"label": next((alias for alias in aliases if re.search(r"[\u3400-\u9fff]", alias)), code),
                   "aliases": list(dict.fromkeys(aliases))}
            for code, aliases in values.items()
        }
    rules = []
    for class_id, item in ontology["classes"].items():
        table = obda["classes"][class_id]["table"]
        for rule in item.get("normalization_rules", []):
            field = rule["field"]
            rules.append({"rule_id": f"{table}.{field}", "table": table, "field": field,
                          "mode": rule.get("mode", "expression" if re.match(r"\w+\(", rule["rule"]) else "guidance"),
                          "rule": rule["rule"], "fallback": rule.get("fallback"), "note": rule.get("note"),
                          "dirty_examples": rule.get("dirty_examples", [])})
    return {"enums": enums, "cleaning_rules": rules}


def build_catalog(catalog_dir=CATALOG_DIR, legacy_dir=LEGACY_V2_PLATFORM_DIR, db_connector=None, *, force=False):
    catalog_dir = Path(catalog_dir).resolve()
    catalog_dir.mkdir(parents=True, exist_ok=True)
    with catalog_file_lock(catalog_dir):
        changelog = catalog_dir / "revisions" / "changelog.jsonl"
        has_edits = changelog.exists() and sum(bool(line.strip()) for line in changelog.read_bytes().splitlines()) > 1
        if has_edits and not force:
            raise ValueError("统一语义目录已有治理编辑历史，已取消覆盖。确认需要重建时，请显式添加 --force。")
        return _build_catalog(catalog_dir, Path(legacy_dir), db_connector, refresh_initial=force and not has_edits)


def _build_catalog(catalog_dir, legacy_dir, db_connector, *, refresh_initial):
    connector = db_connector if db_connector is not None else SQLiteConnector()
    obda = read_json(legacy_dir / "ontology/obda_mappings_v2.json")
    ontology = read_json(legacy_dir / "ontology/ontology_mappings_v2.json")
    metrics = read_json(legacy_dir / "metrics/metric_catalog_v2.json")
    runtime = read_json(legacy_dir / "metrics/metric_runtime_rules_v2.json")
    guardrails = read_json(legacy_dir / "guardrails/guardrail_rules.json")
    synonyms = read_json(legacy_dir / "knowledge/rag_synonyms.json")
    intents = read_json(legacy_dir / "router/intent_examples.json")
    handbook = (legacy_dir / "knowledge/lending_policy_handbook_v2.md").read_bytes()

    metric_index = {item["metric_id"]: item for item in metrics["metrics"]}
    for source, target in (("snapshot_metrics", "snapshot_config"), ("linked_dimension_metrics", "linked_dimensions")):
        for metric_id, config in runtime[source].items():
            metric_index[metric_id][target] = config

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    stamp = {"version": 1, "revision": 1, "updated_at": now}
    previous_path = catalog_dir / "entities.json"
    previous = read_json(previous_path) if previous_path.exists() else {}
    for key in ("revision", "updated_at"):
        if key in previous:
            stamp[key] = previous[key]
    tables = _build_tables(obda, ontology, connector.get_physical_schema(), previous.get("tables", {}))
    assets = {
        "entities.json": {
            "scopes": {"phase1": list(PHASE1_TABLES), "all": list(tables)}, "tables": tables,
        },
        "relations.json": {"relations": _build_relations(obda, connector.get_foreign_keys(), tables)},
        "metrics.json": metrics,
        "enums_and_cleaning.json": _enums_and_cleaning(obda, ontology),
        "policies_and_rules.json": {
            "guardrail_rules": guardrails, "synonym_groups": synonyms["synonym_groups"], "intent_examples": intents,
            **{key: ontology[key] for key in ("table_selection_policies", "temporal_point_policy", "attribution_guidance")},
            "selection_notes": runtime["selection_notes"],
            "domains": obda["domains"], "metric_domains": metrics["domains"],
            "business_period": metrics["business_period"],
            "latest_date_roles": ["effective", "snapshot", "business", "business_event"],
            "data_quality_rules": {
                "system_rules": {"physical_schema_drift": True, "primary_key_uniqueness": True,
                                 "foreign_key_integrity": True},
                "custom_rules": [],
            },
        },
    }
    for name, asset in assets.items():
        path = catalog_dir / name
        payload = {**asset, **stamp}
        if not path.exists() or read_json(path) != payload:
            write_json(path, payload)
    handbook_path = catalog_dir / "handbook.md"
    if not handbook_path.exists() or handbook_path.read_bytes() != handbook:
        _write_bytes(handbook_path, handbook)

    revisions = catalog_dir / "revisions"
    revisions.mkdir(exist_ok=True)
    snapshot = revisions / "rev_0000_init"
    if not snapshot.exists():
        with TemporaryDirectory(dir=revisions) as directory:
            staged = Path(directory) / snapshot.name
            staged.mkdir()
            for name in (*assets, "handbook.md"):
                (staged / name).write_bytes((catalog_dir / name).read_bytes())
            staged.rename(snapshot)
    elif refresh_initial:
        for name in (*assets, "handbook.md"):
            content = (catalog_dir / name).read_bytes()
            target = snapshot / name
            if not target.is_file() or target.read_bytes() != content:
                _write_bytes(target, content)
    changelog = revisions / "changelog.jsonl"
    if not changelog.exists():
        with changelog.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps({"revision": 0, "snapshot": snapshot.name, "at": now,
                                     "event": "initialize", "description": "初始化统一语义目录"},
                                    ensure_ascii=False) + "\n")
    return assets["entities.json"]


def main():
    parser = argparse.ArgumentParser(description="构建统一语义目录及初始快照")
    parser.add_argument("--catalog-dir", type=Path, default=CATALOG_DIR, help="统一语义目录路径")
    parser.add_argument("--force", action="store_true", help="允许重建已有治理历史的目录")
    args = parser.parse_args()
    try:
        result = build_catalog(args.catalog_dir, force=args.force)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(1, f"构建统一语义目录失败（{error}）\n")
    print(f"统一语义目录构建完成，共 {len(result['tables'])} 张表")


if __name__ == "__main__":
    main()
