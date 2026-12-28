"""统一语义目录的编辑、只读验证与版本管理。"""
from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import re
from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path
from string import Formatter
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import RLock

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from .store import _CHUNKS, _JSON_FILES, _handbook_sections, _join_graph, _metric_tables, _safe_paths, _text, _validate_catalog

if __package__ == "src.catalog":
    from ..db_connector import QueryContext, SQLiteConnector
    from ..project_paths import CATALOG_DIR, DEFAULT_AS_OF
    from ..security_policy import (
        SQLExecutionError, clear_sensitive_cache, core_sensitive_columns,
        effective_sensitive_columns, sql_identifier,
    )
else:
    from db_connector import QueryContext, SQLiteConnector
    from project_paths import CATALOG_DIR, DEFAULT_AS_OF
    from security_policy import (
        SQLExecutionError, clear_sensitive_cache, core_sensitive_columns,
        effective_sensitive_columns, sql_identifier,
    )


_FILES = (*_JSON_FILES.values(), "handbook.md")
_LOCKS = {}
_LOCKS_GUARD = RLock()
_INITIAL = "rev_0000_init"
_REVISION_ID = re.compile(r"rev_(\d{4,})_(?:init|\d{8}T\d{12}Z)")
_METRIC_ID = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_ROLES = {"measure", "dimension", "time", "history_attr", "primary_key"}
_REFERENCE_KEYS = ("replaced_by", "rollup_parent")
_FIELD_EDITABLE = {
    "business_name", "short_aliases", "semantic_role", "status", "sensitive", "exposed",
    "time_role", "time_grain", "time_aliases", "clarify_candidate", "clarify_note",
    "description", "unit_or_enum", *_REFERENCE_KEYS,
}
_TABLE_EDITABLE = {"name", "description", "default_time_field", "source_aliases", "search_aliases",
                   "usage_scope", "domain_id", "notes", "field_relationships", "validity_interval"}
_INTENT_KEYS = {"data_only", "policy_only", "hybrid_data_policy", "attribution_analysis"}
_QUALITY_SYSTEM = ("physical_schema_drift", "primary_key_uniqueness", "foreign_key_integrity")
_LOCKED_RULES = {"sensitive_column", "write_operation"}
_PHYSICAL_RELATION_EDITABLE = {"label", "fanout_risk", "fanout_note"}
_FORMULA_REF = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _json_bytes(data) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _atomic_write(path, content):
    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _object(value, location):
    if not isinstance(value, dict):
        raise ValueError(f"{location}必须是对象")
    return value


def _nonempty(value, location):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{location}必须是非空文本")
    return value


def _strings(value, location):
    if not isinstance(value, list):
        raise ValueError(f"{location}必须是文本列表")
    return [_nonempty(item, location) for item in value]


def _patch_keys(patch, allowed, location):
    invalid = _object(patch, location).keys() - allowed
    if invalid:
        raise ValueError(f"{location}包含只读或未知属性：{', '.join(sorted(map(str, invalid)))}")


def _find(rows, key, identifier):
    return next((row for row in rows if row[key] == identifier), None)


def _put(rows, before, after):
    if before is None:
        rows.append(after)
    else:
        rows[rows.index(before)] = after


def _table(data, table):
    _nonempty(table, "表名")
    entry = data["entities"]["tables"].get(table)
    if entry is None:
        raise ValueError(f"目录中没有登记表 {table}")
    return entry


def _field(data, table, column):
    _nonempty(column, f"表 {table} 的字段名")
    entry = _table(data, table)["fields"].get(column)
    if entry is None:
        raise ValueError(f"目录中没有登记字段 {table}.{column}")
    return entry


def _field_ref(data, reference, table=None):
    _nonempty(reference, "字段引用")
    parts = reference.split(".", 1)
    if len(parts) == 2:
        table, column = parts
    elif table:
        column = reference
    else:
        raise ValueError(f"字段引用 {reference} 必须采用「表.字段」格式")
    _field(data, table, column)
    return table, column


def _rows(value, location):
    if not isinstance(value, list):
        raise ValueError(f"{location}须为对象列表")
    return [_object(row, location) for row in value]


def _regex_list(value, location):
    patterns = _strings(value, location)
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as error:
            raise ValueError(f"{location}含无效的匹配表达式（{error}）") from None
    return patterns


def _validate_synonyms(value):
    if not isinstance(value, list):
        raise ValueError("同义词组须为列表")
    groups, used, seen, warnings = [], set(), set(), set()
    for raw in value:
        terms = {}
        for word in _strings(raw, "同义词组"):
            terms.setdefault(_text(word), word.strip())
        keys = frozenset(terms)
        if len(keys) < 2 or keys in seen:
            raise ValueError("每组须含至少两个不同词语，同义词组不得重复")
        warnings.update(used & keys)
        used.update(keys)
        seen.add(keys)
        groups.append(list(terms.values()))
    return groups, [f"词语「{word}」在多个同义词组出现" for word in sorted(warnings)]


def _domain_ids(domains):
    ids = set()
    for entry in domains:
        identifier = _nonempty(entry.get("domain_id") or entry.get("id"), "表业务域编号")
        if identifier in ids or any(entry.get(key, identifier) != identifier for key in ("id", "domain_id")):
            raise ValueError("表业务域编号须唯一且一致")
        _nonempty(entry.get("name"), "业务域名称")
        ids.add(identifier)
    return ids


def _domain_references(data, identifier):
    tables = [{"table": key, "name": row.get("name")} for key, row in data["entities"]["tables"].items()
              if row.get("domain_id") == identifier]
    metrics = [{"metric_id": row["metric_id"], "name": row.get("name")} for row in data["metrics"]["metrics"]
               if row.get("domain") == identifier]
    return tables, metrics


def _iso_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("日期须采用有效的 YYYY-MM-DD 格式")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError("日期须采用有效的 YYYY-MM-DD 格式") from None


def _field_view(field):
    result = dict(field)
    for key in _REFERENCE_KEYS:
        reference = result.pop(f"{key}_ref", None)
        if reference:
            result[key] = reference
    return result


def _terms(entry, name, aliases):
    return {_text(term) for term in [entry.get(name), *(entry.get(aliases) or [])] if term}


def _metric_dependencies(metric):
    return (set(metric.get("depends_on") or [])
            | {metric[key] for key in ("numerator_id", "denominator_id") if metric.get(key)}
            | set(_FORMULA_REF.findall(metric.get("formula") or "")))


def _decode(files):
    data = {}
    for key, name in _JSON_FILES.items():
        try:
            data[key] = _object(json.loads(files[name]), f"目录文件 {name}")
        except (ValueError, UnicodeError) as error:
            raise ValueError(f"目录文件 {name} 无法解析（{error}）") from error
    try:
        data["handbook"] = files["handbook.md"].decode("utf-8")
    except UnicodeError as error:
        raise ValueError("目录文件 handbook.md 编码无效") from error
    return data


@contextmanager
def catalog_file_lock(catalog_dir, *, read_only=False):
    path = catalog_dir / ".catalog_write.lock"
    try:
        lock = path.open("rb" if read_only and path.exists() else "a+b")
    except OSError as error:
        if not read_only or error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
        # _transaction 仍持有进程内同目录共享锁。
        yield
        return
    with lock:
        fcntl.flock(lock, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
        yield


class CatalogEditor:
    def __init__(self, catalog_dir: Path = CATALOG_DIR, connector: SQLiteConnector | None = None):
        self.catalog_dir = Path(catalog_dir).resolve()
        self.connector = connector if connector is not None else SQLiteConnector()
        self.revisions_dir = self.catalog_dir / "revisions"
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(self.catalog_dir, RLock())

    @contextmanager
    def _transaction(self, *, read_only=False):
        with self._lock, catalog_file_lock(self.catalog_dir, read_only=read_only):
            yield

    @staticmethod
    def _read_files(directory):
        files = {}
        for name in _FILES:
            try:
                files[name] = (directory / name).read_bytes()
            except OSError as error:
                raise ValueError(f"无法读取目录文件 {directory.name}/{name}（{error}）") from error
        return files

    def _history(self):
        log = self.revisions_dir / "changelog.jsonl"
        records = []
        try:
            original = log.read_bytes()
        except FileNotFoundError:
            original = None
        try:
            for line in (original or b"").splitlines():
                if line.strip():
                    record = json.loads(line)
                    records.append({
                        **record,
                        "revision_id": record.get("revision_id", record.get("snapshot")),
                        "timestamp": record.get("timestamp", record.get("at")),
                        "target_type": record.get("target_type", record.get("event")),
                        "target_id": record.get("target_id", record.get("snapshot")),
                        "summary": record.get("summary", record.get("description")),
                        "before": record.get("before"),
                        "after": record.get("after"),
                    })
            if any(type(row["revision"]) is not int for row in records):
                raise ValueError("版本号必须是整数")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ValueError(f"版本变更日志 changelog.jsonl 无法解析（{error}）") from error
        if not any(row["revision"] == 0 for row in records):
            records.insert(0, self._initial_record())
        return original, records

    @staticmethod
    def _initial_record():
        return {
            "revision": 0, "revision_id": _INITIAL, "snapshot": _INITIAL, "timestamp": None,
            "target_type": "initialize", "target_id": _INITIAL, "summary": "初始化统一语义目录",
            "before": None, "after": None,
        }

    def _commit(self, original, updated, target_type, target_id, summary, before, after):
        # 调用者持有目录锁，校验全部通过后才进入提交。
        previous_log, history = self._history()
        revision = max(row["revision"] for row in history) + 1
        now = datetime.now(timezone.utc)
        revision_id = f"rev_{revision:04d}_{now:%Y%m%dT%H%M%S%fZ}"
        record = {
            "revision": revision, "revision_id": revision_id, "snapshot": revision_id,
            "timestamp": now.isoformat(), "target_type": target_type, "target_id": target_id,
            "summary": summary, "before": before, "after": after,
        }
        log = self.revisions_dir / "changelog.jsonl"
        log_bytes = previous_log or b""
        if not any(json.loads(line)["revision"] == 0 for line in log_bytes.splitlines() if line.strip()):
            log_bytes = self._append_line(log_bytes, history[0])
        log_bytes = self._append_line(log_bytes, record)
        try:
            self.revisions_dir.mkdir(exist_ok=True)
            staging_dir = TemporaryDirectory(dir=self.revisions_dir)
        except OSError as error:
            raise ValueError(f"无法准备目录版本 {revision_id} 的暂存区（{error}）") from error
        changed = [name for name in _FILES if original[name] != updated[name]]
        published = []
        snapshot = self.revisions_dir / revision_id
        with staging_dir as staging:
            staging = Path(staging)
            try:
                self._stage_snapshot(staging / revision_id, updated)
                factory_path = self.revisions_dir / _INITIAL
                if not factory_path.exists():
                    self._stage_snapshot(staging / _INITIAL, original)
                    os.replace(staging / _INITIAL, factory_path)
                for name in changed:
                    _atomic_write(self.catalog_dir / name, updated[name])
                    published.append(name)
                os.replace(staging / revision_id, snapshot)
                _atomic_write(log, log_bytes)
            except OSError as error:
                try:
                    for name in reversed(published):
                        _atomic_write(self.catalog_dir / name, original[name])
                    if snapshot.exists():
                        for name in _FILES:
                            (snapshot / name).unlink()
                        snapshot.rmdir()
                except OSError as restore_error:
                    raise ValueError(f"保存版本 {revision_id} 失败且无法完整恢复目录（{restore_error}）") from error
                raise ValueError(f"保存版本 {revision_id} 失败，已恢复保存前的目录（{error}）") from error
            finally:
                clear_sensitive_cache()
        return {"ok": True, **record}

    @staticmethod
    def _append_line(content, record):
        if content and not content.endswith(b"\n"):
            content += b"\n"
        return content + (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")

    @staticmethod
    def _stage_snapshot(directory, files):
        directory.mkdir()
        for name, content in files.items():
            _atomic_write(directory / name, content)

    def _save(self, original, data, section, target_type, target_id, summary, before, after):
        self._validate_for_save(data)
        sections = (section,) if isinstance(section, str) else section
        updated = dict(original)
        for item in sections:
            if item == "handbook":
                updated["handbook.md"] = data[item].encode("utf-8")
            else:
                updated[_JSON_FILES[item]] = _json_bytes(data[item])
        return self._commit(original, updated, target_type, target_id, summary, before, after)

    def _validate_for_save(self, data):
        try:
            _validate_catalog(data, self.connector.get_physical_schema())
            for entry in data["entities"]["tables"].values():
                for field in entry["fields"].values():
                    for key in _REFERENCE_KEYS:
                        if field.get(f"{key}_ref"):
                            _field_ref(data, field[f"{key}_ref"])
        except (KeyError, TypeError, AttributeError, SQLExecutionError) as error:
            raise ValueError(f"目录结构或物理库校验失败（{error}）") from error

    def _load(self):
        files = self._read_files(self.catalog_dir)
        data = _decode(files)
        try:
            _validate_catalog(data, None)
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError(f"统一语义目录结构无效（{error}）") from error
        return files, data

    def get_governance_snapshot(self, scope: str | None = None) -> dict:
        with self._transaction(read_only=True):
            _, data = self._load()
            _, history = self._history()
            revision = max(history, key=lambda row: row["revision"])
        entities = data["entities"]
        scopes = entities["scopes"]
        if scope is not None and scope not in scopes:
            raise ValueError(f"目录中不存在作用域 {scope}")
        aliases_by_column = {}
        for table, entry in entities["tables"].items():
            for column, field in entry["fields"].items():
                role = field.get("semantic_role")
                if (role and field.get("status", "active") == "active"
                        and field.get("exposed", True) and not field.get("sensitive")):
                    aliases = sorted(set(field.get("short_aliases") or ()))
                    aliases_by_column.setdefault((column, role), []).append({
                        "table": table, "business_name": field.get("business_name"), "short_aliases": aliases,
                    })
        alias_inconsistencies = [
            {"column": column, "semantic_role": role, "fields": sorted(fields, key=lambda field: field["table"])}
            for (column, role), fields in sorted(aliases_by_column.items())
            if len({frozenset(map(_text, field["short_aliases"])) for field in fields}) > 1
        ]
        phase1 = set(scopes.get("phase1", []))
        allowed = set(entities["tables"] if scope is None else scopes[scope])
        entities["tables"] = tables = {name: entry for name, entry in entities["tables"].items() if name in allowed}
        pending = []
        phase1_count = 0
        core = core_sensitive_columns()
        for table, entry in tables.items():
            for column, stored in entry["fields"].items():
                field = _field_view(stored)
                entry["fields"][column] = field
                field["is_core_sensitive"] = column.casefold() in core
                if field.get("review_status") == "pending_review":
                    pending.append({**field, "table": table, "column": column, "phase1": table in phase1})
                    phase1_count += table in phase1
        pending.sort(key=lambda field: (-field.get("review_priority", 0),
                                        field["table"], field["column"]))
        relations = data["relations"]
        relations["relations"] = [row for row in relations["relations"]
                                  if {row["from_table"], row["to_table"]} <= allowed]
        metrics = data["metrics"]
        metrics["metrics"] = [row for row in metrics["metrics"] if _metric_tables(row) <= allowed]
        values = data["values"]
        values["enums"] = {field: value for field, value in values["enums"].items()
                           if field.split(".", 1)[0] in allowed}
        values["cleaning_rules"] = [row for row in values["cleaning_rules"] if row["table"] in allowed]
        return {
            **data, **self._strategy_snapshot(data), "scope": scope, "revision": revision["revision"], "revision_id": revision["revision_id"],
            "pending_review_fields": pending, "core_sensitive_columns": sorted(core),
            "cross_table_alias_inconsistencies": alias_inconsistencies,
            "catalog_stats": {
                "tables": len(tables), "fields": sum(len(entry["fields"]) for entry in tables.values()),
                "relations": len(relations["relations"]), "metrics": len(metrics["metrics"]),
                "enums": len(values["enums"]), "cleaning_rules": len(values["cleaning_rules"]),
                "pending_review_fields": len(pending), "phase1_pending_review_fields": phase1_count,
                "cross_table_alias_inconsistencies": len(alias_inconsistencies),
            },
        }

    @staticmethod
    def _strategy_snapshot(data):
        policies = data["policies"]
        guard = policies.get("guardrail_rules", {})
        return {
            "handbook_sections": _handbook_sections(data["handbook"]),
            "synonyms": policies.get("synonym_groups", []),
            "security_rules": {
                "architecture_summary": guard.get("architecture_summary", ""),
                "core_sensitive_columns": [{"column": key, "locked": True}
                                           for key in sorted(core_sensitive_columns())],
                "sensitive_column_aliases": guard.get("sensitive_column_aliases", []),
                "in_domain_patterns": guard.get("in_domain_patterns", []),
                "rules": [{**row, "locked": row["id"] in _LOCKED_RULES}
                          for row in guard.get("security_rules", [])],
            },
            "intent_examples": policies.get("intent_examples", {}),
            "attribution_guidance": policies.get("attribution_guidance", []),
            "domains_and_period": {key: policies.get(key, default) for key, default in (
                ("domains", []), ("metric_domains", []), ("business_period", {}), ("default_as_of", DEFAULT_AS_OF),
            )},
            "quality_rules": policies.get("data_quality_rules", {
                "system_rules": dict.fromkeys(_QUALITY_SYSTEM, True), "custom_rules": [],
            }),
        }

    def get_strategy(self, key):
        with self._transaction(read_only=True):
            _, data = self._load()
            return self._strategy_snapshot(data)[key]

    def update_strategy(self, key, payload):
        with self._transaction():
            files, data = self._load()
            before = self._strategy_snapshot(data)[key]
            policies = data["policies"]
            warnings = []
            section = "policies"
            if key == "handbook_sections":
                section = "handbook"
                sections = _rows(payload.get("sections"), "手册章节")
                ids, blocks = set(), []
                for item in sections:
                    identifier = _nonempty(item.get("doc_id"), "章节编号")
                    title = _nonempty(item.get("title"), "章节标题")
                    content = _nonempty(item.get("content"), "章节正文")
                    if (not re.fullmatch(r"DOC-[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*", identifier)
                            or identifier in ids or "\n" in title or "\r" in title or _CHUNKS.search(content)):
                        raise ValueError("章节编号须为唯一的 DOC- 编号，标题须单行，正文不能嵌入其他章节标题")
                    ids.add(identifier)
                    blocks.append(f"## [{identifier}] {title}\n\n{content}")
                header = _CHUNKS.split(data["handbook"], maxsplit=1)[0].strip()
                data["handbook"] = "\n\n".join(filter(None, [header, *blocks])) + "\n"
            elif key == "synonyms":
                policies["synonym_groups"], warnings = _validate_synonyms(payload.get("synonym_groups"))
            elif key == "security_rules":
                self._update_security(policies, payload)
            elif key == "intent_examples":
                existing = policies.get("intent_examples", {})
                examples = payload.get("examples", payload.get("intent_examples", payload))
                if isinstance(examples, dict) and "examples" in examples:
                    examples = examples["examples"]
                _patch_keys(examples, _INTENT_KEYS, "意图例句")
                policies["intent_examples"] = {
                    **existing, "examples": {tag: _strings(items, "意图例句") for tag, items in examples.items()},
                }
            elif key == "attribution_guidance":
                guidance = _strings(payload.get("attribution_guidance", payload.get("guidance")), "归因取数指导")
                if not guidance:
                    raise ValueError("归因取数指导至少需要一条")
                if any(re.search(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", line, re.I)
                       for line in guidance for column in core_sensitive_columns()):
                    raise ValueError("归因取数指导不能引用核心敏感列")
                policies[key] = guidance
            elif key == "domains_and_period":
                self._update_domains(data, before, payload)
            elif key == "quality_rules":
                policies["data_quality_rules"] = self._validate_quality(data, before, payload)
            else:
                raise ValueError("未知的策略编辑类型")
            after = self._strategy_snapshot(data)[key]
            saved = self._save(files, data, section, key, key, "更新目录治理配置", before, after)
            return {**saved, "warnings": warnings}

    @staticmethod
    def _update_security(policies, payload):
        security_rules = payload.get("security_rules", payload)
        if isinstance(security_rules, list):
            payload = {**payload, "rules": payload.get("rules", security_rules)}
        else:
            payload = _object(security_rules, "安全与拒答规则")
        guard = policies.setdefault("guardrail_rules", {})
        if "core_sensitive_columns" in payload:
            columns = payload["core_sensitive_columns"]
            if not isinstance(columns, list) or any(
                isinstance(row, dict) and (row.get("locked", True) is not True or row.get("enabled", True) is not True
                                           or row.get("active", True) is not True or row.get("exposed", False) is not False
                                           or row.get("sensitive", True) is not True
                                           or row.get("status", "sensitive") != "sensitive")
                for row in columns
            ) or {row.get("column") if isinstance(row, dict) else row for row in columns} != set(core_sensitive_columns()):
                raise ValueError("禁止删除或停用核心敏感列保护")
        original = {row["id"]: row for row in guard.get("security_rules", [])}
        if "rules" in payload:
            rules = _rows(payload["rules"], "安全规则")
            identifiers = [_nonempty(row.get("id"), "安全规则编号") for row in rules]
            if len(set(identifiers)) != len(identifiers) or not _LOCKED_RULES <= set(identifiers):
                raise ValueError("禁止删除敏感列或写库保护规则，规则编号须唯一")
            updated = []
            for row in rules:
                identifier = row["id"]
                old = original.get(identifier, {})
                if identifier in _LOCKED_RULES and (
                    row.get("kind", identifier) != identifier or row.get("enabled", True) is not True
                    or row.get("locked", True) is not True or row.get("active", True) is not True
                    or row.get("hard_patterns", old.get("hard_patterns")) != old.get("hard_patterns")
                ):
                    raise ValueError("禁止停用或修改敏感列及写库硬底线")
                editable = {"name", "answer_text", "description", "source_note", "hard_boundary_summary",
                            "block_scope", "allow_scope", "patterns", "external_domain_patterns"}
                if not old:
                    old = {"id": identifier, "kind": _nonempty(row.get("kind"), "规则类型")}
                merged = {**old, **{key: value for key, value in row.items() if key in editable}}
                if "answer_text" in row:
                    answer = _nonempty(row["answer_text"], "拒答话术")
                    try:
                        if any(field is not None and (field not in {"as_of", "domains"} or spec or conversion)
                               for _, field, spec, conversion in Formatter().parse(answer)):
                            raise ValueError("不支持的占位符")
                    except ValueError:
                        raise ValueError("拒答话术仅支持观测日和业务域占位符") from None
                for key in ("patterns", "external_domain_patterns"):
                    if key in merged:
                        merged[key] = _regex_list(merged[key], "规则匹配词")
                updated.append(merged)
            guard["security_rules"] = updated
        for key in ("sensitive_column_aliases", "in_domain_patterns"):
            if key in payload:
                guard[key] = (_regex_list(payload[key], "业务范围匹配词") if key == "in_domain_patterns"
                              else _strings(payload[key], "敏感列别名"))
        if "architecture_summary" in payload:
            guard["architecture_summary"] = _nonempty(payload["architecture_summary"], "安全架构说明")

    @staticmethod
    def _update_domains(data, before, payload):
        policies = data["policies"]
        domains = _rows(payload.get("domains", before["domains"]), "表业务域")
        domain_ids = _domain_ids(domains)
        metric_domains = _strings(payload.get("metric_domains", before["metric_domains"]), "指标业务域")
        if len(metric_domains) != len(set(metric_domains)):
            raise ValueError("指标业务域不能重复")
        for key in ("domains", "metric_domains"):
            old_ids = _domain_ids(before[key]) if key == "domains" else set(before[key])
            new_ids = domain_ids if key == "domains" else set(metric_domains)
            blocked = []
            for identifier in sorted(old_ids - new_ids):
                tables, metrics = _domain_references(data, identifier)
                refs = [row["table"] for row in tables] if key == "domains" else [row["metric_id"] for row in metrics]
                if refs:
                    blocked.append(f"{identifier}（{', '.join(refs)}）")
            if blocked:
                raise ValueError(f"以下业务域仍被引用，无法删除：{'、'.join(blocked)}")
        period = _object(payload.get("business_period", before["business_period"]), "业务周期")
        as_of = payload.get("default_as_of", before["default_as_of"])
        if _iso_day(period.get("start_date")) > _iso_day(period.get("end_date")):
            raise ValueError("业务周期开始日不能晚于结束日")
        _iso_day(as_of)
        if (period != before["business_period"] or as_of != before["default_as_of"]) and payload.get(
            "confirmed_period_change"
        ) is not True:
            raise ValueError("修改业务周期或默认观测日会影响相对时间换算及评测基准，请先确认")
        policies.update(domains=domains, metric_domains=metric_domains, business_period=period, default_as_of=as_of)

    def _validate_quality(self, data, before, payload):
        switches = payload.get("system_rules", before["system_rules"])
        _patch_keys(switches, set(_QUALITY_SYSTEM), "系统质量规则")
        if any(type(enabled) is not bool for enabled in switches.values()):
            raise ValueError("系统质量规则开关须为布尔值")
        custom = _rows(payload.get("custom_rules", before["custom_rules"]), "自定义质量规则")
        ids = set(_QUALITY_SYSTEM)
        for row in custom:
            key = _nonempty(row.get("rule_id"), "质量规则编号")
            if key in ids or type(row.get("enabled", True)) is not bool:
                raise ValueError("质量规则编号须唯一，启用状态须为布尔值")
            ids.add(key)
            for field in ("name", "sql", "severity", "description"):
                _nonempty(row.get(field), f"质量规则 {key} 的 {field}")
            self._execute(data, row["sql"], f"质量规则 {key}")
        return {"system_rules": {**before["system_rules"], **switches}, "custom_rules": custom}

    def run_quality_rules(self):
        with self._transaction(read_only=True):
            _, data = self._load()
        config = self._strategy_snapshot(data)["quality_rules"]
        results = []
        def audit(key, name, queries):
            count, samples, error = 0, [], None
            try:
                for sql in queries:
                    total = self._execute(data, f"SELECT COUNT(*) FROM ({sql.rstrip().rstrip(';')}) AS anomalies", name)
                    found = total["rows"][0][0]
                    count += found
                    if found and len(samples) < 5:
                        samples.extend(self._execute(data, sql, name, max_rows=5-len(samples))["rows"])
            except ValueError as failure:
                error = str(failure)
            results.append({"rule_id": key, "name": name, "passed": not error and count == 0,
                            "anomaly_count": None if error else count, "sample_rows": samples,
                            "message": error or (f"发现 {count} 条异常" if count else "通过，未发现异常")})

        switches = config["system_rules"]
        if switches.get("physical_schema_drift"):
            error = None
            try:
                _validate_catalog(data, self.connector.get_physical_schema())
            except (ValueError, SQLExecutionError) as failure:
                error = str(failure)
            results.append({"rule_id": "physical_schema_drift", "name": "物理结构一致性", "passed": not error,
                            "anomaly_count": int(bool(error)), "sample_rows": [], "message": error or "目录与物理结构一致"})
        if switches.get("primary_key_uniqueness"):
            queries = []
            for table, entry in data["entities"]["tables"].items():
                columns = ", ".join(map(sql_identifier, entry.get("primary_key") or ()))
                if columns:
                    queries.append(f"SELECT {columns}, COUNT(*) FROM {sql_identifier(table)} "
                                   f"GROUP BY {columns} HAVING COUNT(*) > 1")
            audit("primary_key_uniqueness", "主键唯一性", queries)
        if switches.get("foreign_key_integrity"):
            def foreign_key_queries():
                keys = defaultdict(list)
                for key in self.connector.get_foreign_keys():
                    keys[key["from_table"], key["to_table"], key["id"]].append(key)
                tables = data["entities"]["tables"]
                for (from_table, to_table, _), columns in keys.items():
                    source, target = map(sql_identifier, (from_table, to_table))
                    primary_key = tables.get(to_table, {}).get("primary_key") or ()
                    pairs = []
                    for key in sorted(columns, key=lambda row: row["seq"]):
                        seq = key["seq"]
                        from_column, to_column = key["from_column"], key.get("to_column")
                        if not to_column and 0 <= seq < len(primary_key):
                            to_column = primary_key[seq]
                        if not to_column:
                            raise ValueError(f"外键 {from_table}.{from_column} 引用表 {to_table}，无法解析目标列")
                        pairs.append((sql_identifier(from_column), sql_identifier(to_column)))
                    nonnull = " AND ".join(f"s.{left} IS NOT NULL" for left, _ in pairs)
                    matching = " AND ".join(f"s.{left} = t.{right}" for left, right in pairs)
                    yield (f"SELECT {', '.join('s.' + left for left, _ in pairs)} FROM {source} AS s "
                           f"WHERE {nonnull} AND NOT EXISTS (SELECT 1 FROM {target} AS t WHERE {matching})")

            audit("foreign_key_integrity", "外键完整性", foreign_key_queries())
        for row in config["custom_rules"]:
            if row.get("enabled", True):
                audit(row["rule_id"], row["name"], [row["sql"]])
        return {"ok": True, "passed": all(row["passed"] for row in results), "results": results}

    def update_field(self, table: str, column: str, patch: dict, *, mark_reviewed: bool = False) -> dict:
        return self._update_fields([{
            "table": table, "column": column, "patch": patch, "mark_reviewed": mark_reviewed,
        }], single=True)

    def batch_update_fields(self, updates: list[dict], *, preserve_auto_source=False, expected_revision=None) -> dict:
        return self._update_fields(updates, single=False, preserve_auto_source=preserve_auto_source,
                                   expected_revision=expected_revision)

    def _update_fields(self, updates, *, single, preserve_auto_source=False, expected_revision=None):
        if not isinstance(updates, list) or not updates:
            raise ValueError("字段批量保存至少需要一条修改")
        with self._transaction():
            files, data = self._load()
            if expected_revision is not None:
                _, history = self._history()
                if max(history, key=lambda row: row["revision"])["revision_id"] != expected_revision:
                    raise ValueError("目录版本已变化，请重新预览短别名修改")
            before, after, name_changes = {}, {}, set()
            for index, update in enumerate(updates, 1):
                _patch_keys(update, {"table", "column", "patch", "mark_reviewed"}, f"第 {index} 条字段修改")
                table, column = update.get("table"), update.get("column")
                field = _field(data, table, column)
                qualified = f"{table}.{column}"
                if qualified in before:
                    raise ValueError(f"批量修改重复指定字段 {qualified}")
                before[qualified] = _field_view(field)
                patch = _object(update.get("patch", {}), f"字段 {qualified} 的修改")
                changes_name = self._apply_field_patch(
                    data, table, column, field, patch, update.get("mark_reviewed", False),
                    preserve_auto_source=preserve_auto_source,
                )
                if changes_name:
                    name_changes.add((table, column))
                after[qualified] = _field_view(field)
            for table, column in sorted(name_changes):
                fields = _table(data, table)["fields"]
                terms = _terms(fields[column], "business_name", "short_aliases")
                if preserve_auto_source:
                    terms -= _terms(before[f"{table}.{column}"], "business_name", "short_aliases")
                for other, entry in fields.items():
                    shared = terms & _terms(entry, "business_name", "short_aliases")
                    if other != column and shared:
                        raise ValueError(f"字段 {table}.{column} 与 {table}.{other} 的业务名或短别名重复：{', '.join(sorted(shared))}")
            if single:
                key = next(iter(before))
                return self._save(files, data, "entities", "field", key, f"更新字段 {key}", before[key], after[key])
            summary = f"批量更新 {len(before)} 个字段"
            if preserve_auto_source:
                pending = sum(field.get("review_status") == "pending_review" for field in after.values())
                summary = f"清理 {len(before)} 个字段的短别名，{pending} 个待审"
            return self._save(files, data, "entities", "field_batch", list(before), summary, before, after)

    @staticmethod
    def _apply_field_patch(data, table, column, field, patch, mark_reviewed, *, preserve_auto_source: bool = False):
        location = f"字段 {table}.{column}"
        _patch_keys(patch, _FIELD_EDITABLE, location)
        if type(mark_reviewed) is not bool:
            raise ValueError(f"{location}的审核通过标记必须是布尔值")
        if preserve_auto_source and (field.get("name_source") == "man" "ual" or
                                     patch.keys() != {"short_aliases"}):
            raise ValueError(f"{location}不可通过自动短别名流程修改")
        updated = {**field, **deepcopy(patch)}
        if updated.get("status") not in ("active", "sensitive", "deprecated"):
            raise ValueError(f"{location}的状态须为 active、sensitive 或 deprecated")
        role = updated.get("semantic_role")
        if not isinstance(role, str) or role not in _ROLES:
            raise ValueError(f"{location}的语义角色无效，可选值为 {', '.join(sorted(_ROLES))}")
        for key in ("sensitive", "exposed"):
            if key in patch and type(patch[key]) is not bool:
                raise ValueError(f"{location}的 {key} 必须是布尔值")
        if column.casefold() in core_sensitive_columns() and (
            patch.get("status", "sensitive") != "sensitive" or patch.get("sensitive") is False
            or patch.get("exposed") is True
        ):
            raise ValueError(f"{location}属于核心敏感列，禁止取消敏感保护或对外开放")
        if patch.get("sensitive") is True:
            if "status" in patch and patch["status"] != "sensitive":
                raise ValueError(f"{location}的敏感标记与使用状态冲突")
            updated["status"] = "sensitive"
        if updated["status"] == "sensitive":
            if patch.get("sensitive") is False or patch.get("exposed") is True:
                raise ValueError(f"{location}的敏感状态与开放配置冲突")
            updated.update(sensitive=True, exposed=False)
        elif "status" in patch:
            updated["sensitive"] = False
            if field.get("status") == "sensitive" and "exposed" not in patch:
                updated["exposed"] = True
        if "business_name" in patch:
            _nonempty(patch["business_name"], f"{location}的业务名")
        for key in ("short_aliases", "time_aliases"):
            if key in patch:
                _strings(patch[key], f"{location}的 {key}")
        name_keys = {key for key in ("business_name", "short_aliases") if key in patch and patch[key] != field.get(key)}
        if name_keys:
            # 审核与命名状态属于目录协议，其拼写也可能出现在业务码值中。
            updated["name_source"] = "auto_extracted" if preserve_auto_source else "man" "ual"
            if preserve_auto_source:
                updated["review_status"] = "pending_review"
        if mark_reviewed:
            updated["review_status"] = "approv" "ed"
        for key in _REFERENCE_KEYS:
            if key not in patch:
                continue
            updated.pop(f"{key}_ref", None)
            if patch[key] is None:
                continue
            ref_table, ref_column = _field_ref(data, patch[key], table)
            # 现有读取器只接受本表的原始引用键。
            updated[key] = ref_column if ref_table == table else None
            if ref_table != table:
                updated[f"{key}_ref"] = f"{ref_table}.{ref_column}"
        field.update(updated)
        for key in _REFERENCE_KEYS:
            if f"{key}_ref" not in updated:
                field.pop(f"{key}_ref", None)
        return bool(name_keys)

    def upsert_enum_values(self, table: str, column: str, enum_map: dict) -> dict:
        with self._transaction():
            files, data = self._load()
            _field(data, table, column)
            key = f"{table}.{column}"
            occupied = {}
            normalized = {}
            for code, payload in _object(enum_map, f"字段 {key} 的取值映射").items():
                _nonempty(code, f"字段 {key} 的标准码")
                location = f"字段 {key} 取值 {code}"
                _patch_keys(payload, {"label", "aliases"}, location)
                label = _nonempty(payload.get("label"), f"{location}的显示名")
                aliases = _strings(payload.get("aliases", []), f"{location}的别名")
                for term in (code, label, *aliases):
                    previous = occupied.setdefault(_text(term), code)
                    if previous != code:
                        raise ValueError(f"{location}的取值文本「{term}」与标准码 {previous} 冲突")
                normalized[code] = {"label": label, "aliases": aliases}
            entries = data["values"]["enums"]
            before = entries.get(key)
            entries[key] = normalized
            return self._save(files, data, "values", "enum", key, f"更新字段 {key} 的取值与别名", before, normalized)

    def _execute(self, data, sql, location, params=None, *, max_rows=1):
        # 兼容副本目录中的敏感配置，同时继续使用连接器的只读授权器。
        sensitive = effective_sensitive_columns(data["entities"])
        denied = frozenset(f"{table}.{column}" for table, column in sensitive if table != "*")
        try:
            return self.connector.execute_readonly(sql, params, max_rows=max_rows,
                                                   context=QueryContext(denied_columns=denied))
        except SQLExecutionError as error:
            raise ValueError(f"{location}只读试算失败（{error}）") from error

    def upsert_cleaning_rule(self, rule: dict) -> dict:
        rule = _object(rule, "清洗规则")
        rule_id = _nonempty(rule.get("rule_id"), "清洗规则编号")
        with self._transaction():
            files, data = self._load()
            rows = data["values"]["cleaning_rules"]
            before = _find(rows, "rule_id", rule_id)
            after = {**(before or {}), **deepcopy(rule)}
            table, column = after.get("table"), after.get("field")
            _field(data, table, column)
            location = f"清洗规则 {rule_id}（{table}.{column}）"
            if "query_only_aliases" in after:
                after["query_only_aliases"] = _strings(after["query_only_aliases"], f"{location}的问句专用别名")
            expressions = _cleaning_expressions(after)
            if not expressions and after.get("mode") in ("expression", "sql", "sql_expression"):
                raise ValueError(f"{location}须提供 SQL 表达式")
            for expression in expressions:
                expression = _nonempty(expression, f"{location}的 SQL 表达式")
                _validate_expression(expression, f"{location}的 SQL 表达式")
                sql = f"SELECT ({expression}\n) FROM {sql_identifier(table)} LIMIT 1"
                references, _ = _sql_references(sql, data, location)
                if references - {table}:
                    raise ValueError(f"{location}的表达式只能引用目标表")
                self._execute(data, sql, location)
            pattern = after.get("pattern")
            if pattern is not None:
                pattern = _nonempty(pattern, f"{location}的匹配模式")
                operator = {"glob": "GLOB", "like": "LIKE"}.get(after.get("mode"))
                target = f"{sql_identifier(column)} FROM {sql_identifier(table)} LIMIT 1"
                if operator:
                    sql = f"SELECT {sql_identifier(column)} {operator} :pattern FROM {sql_identifier(table)} LIMIT 1"
                    self._execute(data, sql, location, {"pattern": pattern})
                else:
                    try:
                        re.compile(pattern)
                    except re.error as error:
                        raise ValueError(f"{location}的正则模式无效（{error}）") from error
                    self._execute(data, f"SELECT {target}", location)
            _put(rows, before, after)
            return self._save(files, data, "values", "cleaning_rule", rule_id,
                              f"保存清洗规则 {rule_id}", before, after)

    def delete_cleaning_rule(self, rule_id: str) -> dict:
        return self._delete("values", "cleaning_rules", "rule_id", rule_id, "cleaning_rule", "清洗规则")

    def _delete(self, section, list_key, id_key, identifier, target_type, label):
        _nonempty(identifier, f"{label}编号")
        with self._transaction():
            files, data = self._load()
            rows = data[section][list_key]
            target = _find(rows, id_key, identifier)
            if target is None:
                raise ValueError(f"目录中没有登记{label} {identifier}")
            if target_type == "relation" and target["source"] == "physical_fk":
                raise ValueError(f"关联 {identifier} 来自物理外键，禁止删除")
            if target_type == "metric":
                metrics = {row["metric_id"]: row for row in rows}
                dependents = _dependents(metrics, identifier)
                if dependents:
                    raise ValueError(f"指标 {identifier} 被复合指标 {', '.join(dependents)} 依赖，无法删除")
            rows.remove(target)
            return self._save(files, data, section, target_type, identifier, f"删除{label} {identifier}", target, None)

    def upsert_relation(self, relation_payload: dict) -> dict:
        payload = _object(relation_payload, "关联关系")
        relation_id = _nonempty(payload.get("relation_id"), "关联关系编号")
        with self._transaction():
            files, data = self._load()
            rows = data["relations"]["relations"]
            before = _find(rows, "relation_id", relation_id)
            if before and before["source"] == "physical_fk":
                touched = {key: value for key, value in payload.items()
                           if key not in before or value != before[key]}
                _patch_keys(touched, _PHYSICAL_RELATION_EDITABLE, f"物理外键 {relation_id}")
            after = {"source": "custom", "fanout_risk": False, "fanout_note": "", "label": relation_id,
                     "time_field": None, "valid_interval": None, **(before or {}), **deepcopy(payload)}
            if after["source"] != "custom" and not (before and before["source"] == "physical_fk"):
                raise ValueError(f"关联 {relation_id} 必须登记为自建关系，物理外键由数据库提供")
            source, target = after.get("from_table"), after.get("to_table")
            pairs = after.get("join_columns")
            endpoints = ("from_column", "to_column")
            if pairs is None or (before and "join_columns" not in payload and set(endpoints) & payload.keys()):
                pairs = [{key: after.get(key) for key in endpoints}, *(pairs or [])[1:]]
            if not isinstance(pairs, list) or not pairs:
                raise ValueError(f"关联 {relation_id} 至少需要一组关联列")
            for pair in pairs:
                _object(pair, f"关联 {relation_id} 的关联列")
                _field(data, source, pair.get("from_column"))
                _field(data, target, pair.get("to_column"))
            for key in endpoints:
                if key in payload and payload[key] != pairs[0][key]:
                    raise ValueError(f"关联 {relation_id} 的 {key} 与首组关联列不一致")
                after[key] = pairs[0][key]
            after["join_columns"] = pairs
            if after.get("cardinality") not in ("1:1", "1:N", "N:1", "N:N"):
                raise ValueError(f"关联 {relation_id} 的基数须为 1:1、1:N、N:1 或 N:N")
            if type(after["fanout_risk"]) is not bool:
                raise ValueError(f"关联 {relation_id} 的扇出风险标记必须是布尔值")
            for key in ("label", "fanout_note"):
                if not isinstance(after[key], str):
                    raise ValueError(f"关联 {relation_id} 的 {key} 必须是文本")
            interval = after["valid_interval"]
            if after.get("relation_kind") == "temporal_scd2" or interval is not None:
                _object(interval, f"拉链关联 {relation_id} 的生效区间")
                _field(data, target, interval.get("valid_from"))
                _field(data, target, interval.get("valid_to"))
                if interval["valid_from"] == interval["valid_to"]:
                    raise ValueError(f"拉链关联 {relation_id} 的生效列与失效列必须不同")
                _field(data, source, after.get("time_field"))
            elif after["time_field"] is not None:
                _field(data, source, after["time_field"])
            _put(rows, before, after)
            return self._save(files, data, "relations", "relation", relation_id,
                              f"保存关联关系 {relation_id}", before, after)

    def delete_relation(self, relation_id: str) -> dict:
        return self._delete("relations", "relations", "relation_id", relation_id, "relation", "关联关系")

    def update_table_meta(self, table: str, patch: dict) -> dict:
        _patch_keys(patch, _TABLE_EDITABLE, f"表 {table}")
        with self._transaction():
            files, data = self._load()
            entry = _table(data, table)
            before = {key: entry.get(key) for key in patch}
            after = deepcopy(patch)
            if "name" in after:
                _nonempty(after["name"], f"表 {table} 的名称")
            if "usage_scope" in after and after["usage_scope"] not in ("default", "explicit_only"):
                raise ValueError("表使用范围须为 default 或 explicit_only")
            if "domain_id" in after and after["domain_id"] not in _domain_ids(data["policies"].get("domains", [])):
                raise ValueError("请选择已登记的表业务域")
            if after.get("default_time_field") is not None:
                if _field(data, table, after["default_time_field"]).get("status") != "active":
                    raise ValueError("默认时间字段必须为本表现行字段")
            if "description" in after and not isinstance(after["description"], str):
                raise ValueError("表说明须为文本")
            if "notes" in after and not isinstance(after["notes"], str):
                _strings(after["notes"], "表使用说明")
            if "field_relationships" in after:
                for relationship in _rows(after["field_relationships"], "字段关系"):
                    for column in _strings(relationship.get("fields"), "字段关系列"):
                        _field(data, table, column)
            for key in ("source_aliases", "search_aliases"):
                if key in after:
                    _strings(after[key], f"表 {table} 的 {key}")
            if "source_aliases" in after:
                aliases = {_text(alias) for alias in after["source_aliases"]}
                for name, other in data["entities"]["tables"].items():
                    occupied = {_text(alias) for alias in [name, *(other.get("source_aliases") or [])]}
                    shared = aliases & occupied
                    if name != table and shared:
                        raise ValueError(f"表 {table} 与表 {name} 的数据源别名冲突：{', '.join(sorted(shared))}")
            entry.update(after)
            return self._save(files, data, "entities", "table", table, f"更新表 {table} 的基础说明", before, after)

    def preview_metric_sql(self, metric_payload: dict) -> dict:
        with self._transaction(read_only=True):
            _, data = self._load()
            _, candidate = self._metric_payload(data, metric_payload)
            return self._preview_metric(data, candidate)

    def upsert_metric(self, metric_payload: dict) -> dict:
        with self._transaction():
            files, data = self._load()
            before, candidate = self._metric_payload(data, metric_payload)
            metric_id = candidate["metric_id"]
            group = candidate.get("conflict_group")
            self._validate_metric_names(data, candidate, before)
            group_change = None
            groups = data["metrics"]["conflict_groups"]
            description = metric_payload.get("conflict_group_description")
            if group is not None:
                _nonempty(group, f"指标 {metric_id} 的冲突分组")
                if group not in groups:
                    groups[group] = _nonempty(description, f"指标 {metric_id} 新建冲突分组 {group} 的说明")
                    group_change = {"id": group, "description": groups[group]}
            if "is_default" in candidate and type(candidate["is_default"]) is not bool:
                raise ValueError(f"指标 {metric_id} 的默认口径标记必须是布尔值")
            if group and candidate.get("is_default"):
                defaults = [row["metric_id"] for row in data["metrics"]["metrics"]
                            if row["metric_id"] != metric_id and row.get("conflict_group") == group
                            and row.get("is_default")]
                if defaults:
                    raise ValueError(f"冲突分组 {group} 已有默认指标 {', '.join(defaults)}，请先取消原默认口径")
            preview = self._preview_metric(data, candidate)
            self._apply_metric_preview(candidate, preview)
            rows = data["metrics"]["metrics"]
            _put(rows, before, candidate)
            affected_before, affected_after = {}, {}
            if before and before.get("compiled_sql") != preview["sql"]:
                index = {row["metric_id"]: row for row in rows}
                for dependent in _dependents(index, metric_id):
                    item = index[dependent]
                    computed = self._preview_metric(data, item)
                    if computed["sql"] != item.get("compiled_sql") or computed["sql_tables"] != item.get("sql_tables"):
                        affected_before[dependent] = deepcopy(item)
                        self._apply_metric_preview(item, computed)
                        affected_after[dependent] = item
            before_audit, after_audit = before, candidate
            if affected_after or group_change:
                before_audit = {"metric": before, "dependent_metrics": affected_before, "conflict_group_created": None}
                after_audit = {"metric": candidate, "dependent_metrics": affected_after,
                               "conflict_group_created": group_change}
            return self._save(files, data, "metrics", "metric", metric_id, f"保存指标 {metric_id}",
                              before_audit, after_audit)

    @staticmethod
    def _apply_metric_preview(candidate, preview):
        candidate.update(compiled_sql=preview["sql"], sql_tables=preview["sql_tables"],
                         last_preview_value=preview["value"])
        if not candidate.get("primary_tables"):
            candidate["primary_tables"] = preview["sql_tables"]

    @staticmethod
    def _metric_payload(data, payload):
        payload = deepcopy(_object(payload, "指标定义"))
        metric_id = _nonempty(payload.get("metric_id"), "指标编号")
        if not _METRIC_ID.fullmatch(metric_id):
            raise ValueError(f"指标编号 {metric_id} 须以小写英文字母开头，可用小写字母、数字与单个下划线")
        before = _find(data["metrics"]["metrics"], "metric_id", metric_id)
        payload.pop("conflict_group_description", None)
        # 已有指标的已编译 SQL 由定义产生，客户端回传该属性时也重新编译。
        if before:
            payload.pop("compiled_sql", None)
        candidate = {**(before or {}), **payload}
        if set(payload) & {"source_table", "primary_tables", "custom_sql", "aggregation", "base_where", "measure_expr",
                           "compose_mode", "formula", "numerator_id", "denominator_id"} and "sql_tables" not in payload:
            candidate.pop("sql_tables", None)
        return before, candidate

    @staticmethod
    def _validate_metric_names(data, candidate, before):
        metric_id = candidate["metric_id"]
        _nonempty(candidate.get("name"), f"指标 {metric_id} 的名称")
        _strings(candidate.get("aliases", []), f"指标 {metric_id} 的别名")
        terms = _terms(candidate, "name", "aliases")
        # 旧目录已有重叠词，编辑其他属性时只拦截新增冲突。
        added = terms - _terms(before or {}, "name", "aliases")
        for row in data["metrics"]["metrics"]:
            shared = added & _terms(row, "name", "aliases")
            if row["metric_id"] != metric_id and shared:
                raise ValueError(f"指标 {metric_id} 与指标 {row['metric_id']} 的名称或别名重复：{', '.join(sorted(shared))}")

    def _preview_metric(self, data, candidate):
        metric_id = candidate["metric_id"]
        location = f"指标 {metric_id} 的 SQL"
        index = {item["metric_id"]: item for item in data["metrics"]["metrics"]}
        index[metric_id] = candidate
        sql = _compile_metric(candidate, data, index, ())
        for key in ("primary_tables", "sql_tables"):
            for table in _strings(candidate.get(key, []), f"指标 {metric_id} 的 {key}"):
                _table(data, table)
        if candidate.get("default_time_field") is not None:
            _field_ref(data, candidate["default_time_field"])
        tables, _ = _sql_references(sql, data, location)
        period = data["policies"].get("business_period") or data["metrics"].get("business_period", {})
        params = {"as_of": DEFAULT_AS_OF, "period_start": period.get("start_date"), "period_end": period.get("end_date")}
        for extra_sql in _metric_extra_queries(candidate, data):
            extra_tables, _ = _sql_references(extra_sql, data, location)
            self._execute(data, extra_sql, location, params)
            tables.update(extra_tables)
        result = self._execute(data, sql, location, params, max_rows=2)
        if len(result["columns"]) != 1 or result["row_count"] != 1 or result["truncated"]:
            raise ValueError(f"{location}须恰好返回一行一列")
        value = result["rows"][0][0]
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"{location}未返回有效的有限数值")
        return {"ok": True, "sql": sql, "value": value, "sql_tables": sorted(tables)}

    def delete_metric(self, metric_id: str) -> dict:
        return self._delete("metrics", "metrics", "metric_id", metric_id, "metric", "指标")

    def list_revisions(self, limit: int = 50) -> list[dict]:
        if type(limit) is not int or limit < 0:
            raise ValueError("版本列表上限必须是非负整数")
        with self._transaction(read_only=True):
            _, records = self._history()
            latest = sorted(records, key=lambda row: row["revision"], reverse=True)[:limit]
            return [
                {**row, "restorable": isinstance(row["revision_id"], str)
                 and (self.revisions_dir / row["revision_id"]).is_dir()}
                for row in latest
            ]

    def rollback_revision(self, revision_id: str) -> dict:
        _nonempty(revision_id, "恢复版本编号")
        with self._transaction():
            _, records = self._history()
            if not _REVISION_ID.fullmatch(revision_id) or not any(
                row["revision_id"] == revision_id for row in records
            ):
                raise ValueError(f"找不到可恢复的目录版本 {revision_id}")
            original, old_data = self._load()
            try:
                with TemporaryDirectory(dir=self.revisions_dir) as directory:
                    staged = Path(directory) / revision_id
                    self._stage_snapshot(staged, self._read_files(self.revisions_dir / revision_id))
                    updated = self._read_files(staged)
                    new_data = _decode(updated)
                    self._validate_for_save(new_data)
            except (OSError, ValueError) as error:
                raise ValueError(f"无法恢复版本 {revision_id}（{error}）") from error
            sections = [key for key, name in {**_JSON_FILES, "handbook": "handbook.md"}.items()
                        if original[name] != updated[name]]
            return self._commit(original, updated, "rollback", revision_id, f"恢复目录到版本 {revision_id}",
                                {key: old_data[key] for key in sections}, {key: new_data[key] for key in sections})

    rollback_to_revision = rollback_revision

    def preview_impact(self, target_type: str, target_id: str) -> dict:
        _nonempty(target_id, "影响分析对象编号")
        with self._transaction(read_only=True):
            _, data = self._load()
        metrics = {item["metric_id"]: item for item in data["metrics"]["metrics"]}
        relations = data["relations"]["relations"]
        rules = data["values"]["cleaning_rules"]
        referenced_fields, tables = set(), set()
        field_only = target_type in ("field", "enum", "cleaning_rule")
        if target_type == "table":
            tables.add(target_id)
            referenced_fields.update((target_id, column) for column in _table(data, target_id)["fields"])
        elif target_type == "domain":
            table_refs, metric_refs = _domain_references(data, target_id)
            return {"target_type": "domain", "target_id": target_id, "tables": table_refs, "metrics": metric_refs,
                    "relations": [], "cleaning_rules": [], "field_references": [],
                    "summary": f"涉及 {len(table_refs)} 张表和 {len(metric_refs)} 个指标"}
        elif target_type in ("field", "enum"):
            referenced_fields.add(_field_ref(data, target_id))
        elif target_type == "cleaning_rule":
            rule = _find(rules, "rule_id", target_id)
            if rule is None:
                raise ValueError(f"目录中没有登记清洗规则 {target_id}")
            referenced_fields.add((rule["table"], rule["field"]))
        elif target_type == "relation":
            relation = _find(relations, "relation_id", target_id)
            if relation is None:
                raise ValueError(f"目录中没有登记关联 {target_id}")
            referenced_fields = _relation_fields(relation)
        elif target_type == "metric":
            if target_id not in metrics:
                raise ValueError(f"目录中没有登记指标 {target_id}")
            tables, referenced_fields = _metric_references(metrics[target_id], data)
        else:
            raise ValueError(f"不支持分析对象类型 {target_type}")

        def matches(fields, reference_tables=()):
            if target_type == "relation":
                return bool(referenced_fields) and referenced_fields <= fields
            return bool(fields & referenced_fields or (not field_only and tables.intersection(reference_tables)))

        matching_metrics = set(_dependents(metrics, target_id)) if target_type == "metric" else set()
        for metric_id, metric in metrics.items():
            if target_type == "metric":
                continue
            metric_tables, metric_fields = _metric_references(metric, data)
            if matches(metric_fields, metric_tables) or (
                target_type == "relation" and target_id in (metric.get("relation_ids") or [])
            ):
                matching_metrics.add(metric_id)
                matching_metrics.update(_dependents(metrics, metric_id))

        relation_matches = [
            {"relation_id": row["relation_id"], "label": row.get("label"), "reason": "关联列或时点字段引用"}
            for row in relations if not (target_type == "relation" and row["relation_id"] == target_id)
            and (matches(_relation_fields(row), (row["from_table"], row["to_table"]))
                 or target_type == "relation" and bool(_relation_fields(row) & referenced_fields))
        ]
        rule_matches = []
        for row in rules:
            if target_type == "cleaning_rule" and row["rule_id"] == target_id:
                continue
            row_fields = {(row["table"], row["field"])}
            expressions = _cleaning_expressions(row)
            for expression in expressions:
                sql = f"SELECT {expression} FROM {sql_identifier(row['table'])} LIMIT 1"
                _, columns = _try_sql_references(sql, data)
                row_fields.update(columns)
            if row_fields & referenced_fields or row["table"] in tables:
                rule_matches.append({"rule_id": row["rule_id"], "field": f"{row['table']}.{row['field']}",
                                     "reason": "清洗规则引用字段"})
        field_refs = self._field_impact(data, referenced_fields)
        if target_type in ("metric", "relation", "cleaning_rule"):
            field_refs.extend({"reference": f"{table}.{column}", "reason": "对象定义直接引用"}
                              for table, column in sorted(referenced_fields))
        metric_matches = [
            {"metric_id": key, "name": metrics[key].get("name"),
             "reason": "复合指标依赖" if target_type == "metric" else "指标定义或复合分项引用"}
            for key in sorted(matching_metrics)
        ]
        return {
            "target_type": target_type, "target_id": target_id,
            "metrics": metric_matches, "relations": relation_matches, "cleaning_rules": rule_matches,
            "field_references": field_refs,
            "summary": (f"涉及 {len(metric_matches)} 个指标、{len(relation_matches)} 条关联、"
                        f"{len(rule_matches)} 条清洗规则及 {len(field_refs)} 处字段引用"),
        }

    @staticmethod
    def _field_impact(data, targets):
        result = []
        for table, entry in data["entities"]["tables"].items():
            for column, stored in entry["fields"].items():
                field = _field_view(stored)
                for key, reason in (("replaced_by", "替代字段"), ("rollup_parent", "上卷父字段")):
                    if field.get(key):
                        reference = _field_ref(data, field[key], table)
                        if reference in targets:
                            result.append({"field": f"{table}.{column}", "reference": ".".join(reference),
                                           "attribute": key, "reason": reason})
            for key in ("default_time_field", "primary_key"):
                columns = entry.get(key)
                if isinstance(columns, str):
                    columns = [columns]
                for column in columns or []:
                    if (table, column) in targets:
                        result.append({"table": table, "reference": f"{table}.{column}", "attribute": key,
                                       "reason": "表默认时间字段" if key == "default_time_field" else "表主键"})
            interval = entry.get("validity_interval") or {}
            for key in ("valid_from", "valid_to"):
                if (table, interval.get(key)) in targets:
                    result.append({"table": table, "reference": f"{table}.{interval[key]}",
                                   "attribute": "validity_interval", "reason": "表有效期边界"})
            for relationship in entry.get("field_relationships") or []:
                for column in relationship.get("fields") or []:
                    if (table, column) in targets:
                        result.append({"table": table, "reference": f"{table}.{column}",
                                       "attribute": "field_relationships", "reason": "表内字段关系"})
        for table, column in sorted(targets):
            qualified = f"{table}.{column}"
            if qualified in data["values"]["enums"]:
                result.append({"reference": qualified, "attribute": "enums", "reason": "字段取值与别名映射"})
        return result


def _cleaning_expressions(rule):
    expressions = [rule[key] for key in ("sql_expression", "expression") if key in rule]
    if not expressions and rule.get("mode") in ("expression", "sql", "sql_expression") and "rule" in rule:
        expressions.append(rule["rule"])
    return expressions


def _scope_table(source):
    return source.name if isinstance(source, exp.Table) else None


def _sql_references(sql, data, location):
    catalog = data["entities"]["tables"]
    names = {name.casefold(): name for name in catalog}
    schema = {name: {column: "UNKNOWN" for column in entry["fields"]} for name, entry in catalog.items()}
    try:
        statements = sqlglot.parse(sql, read="sqlite")
        if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
            raise ValueError(f"{location}须为单条只读查询")
        tree = statements[0]
        for scope in traverse_scope(tree):
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table) and (
                    not isinstance(source.this, exp.Identifier) or source.catalog or
                    (source.db and source.db.casefold() != "main") or source.name.casefold() not in names
                ):
                    raise ValueError(f"{location}引用了未登记的表或不支持的数据源 {source.sql(dialect='sqlite')}")
        qualified = qualify(tree, dialect="sqlite", schema=schema, identify=False)
        tables, fields = set(), set()
        for scope in traverse_scope(qualified):
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table):
                    tables.add(names[source.name.casefold()])
            for column in scope.columns:
                current = scope
                while current is not None and column.table not in current.sources:
                    current = current.parent
                if current is None:
                    continue
                source_name = _scope_table(current.sources[column.table])
                if source_name:
                    table = names[source_name.casefold()]
                    columns = {key.casefold(): key for key in catalog[table]["fields"]}
                    if column.name.casefold() not in columns:
                        raise ValueError(f"{location}引用了未登记的字段 {table}.{column.name}")
                    fields.add((table, columns[column.name.casefold()]))
        return tables, fields
    except SqlglotError as error:
        raise ValueError(f"{location}无法解析或包含无效字段引用（{error}）") from error


def _try_sql_references(sql, data):
    try:
        return _sql_references(sql, data, "目录定义")
    except ValueError:
        return set(), set()


def _relation_fields(row):
    source, target = row["from_table"], row["to_table"]
    fields = {(source, pair["from_column"]) for pair in row["join_columns"]}
    fields.update((target, pair["to_column"]) for pair in row["join_columns"])
    if row.get("time_field"):
        fields.add((source, row["time_field"]))
    if row.get("valid_interval"):
        fields.update((target, row["valid_interval"][key]) for key in ("valid_from", "valid_to"))
    return fields


def _metric_references(metric, data):
    tables, fields = _try_sql_references(metric.get("compiled_sql") or "", data)
    tables.update(_metric_tables(metric))
    if metric.get("default_time_field"):
        fields.add(_field_ref(data, metric["default_time_field"]))
    for sql in _metric_extra_queries(metric, data):
        extra_tables, extra_fields = _try_sql_references(sql, data)
        tables.update(extra_tables)
        fields.update(extra_fields)
    return tables, fields


def _dependents(metrics, metric_id):
    parents = defaultdict(list)
    for key, item in metrics.items():
        for dependency in _metric_dependencies(item):
            parents[dependency].append(key)
    result, seen = [], {metric_id}
    pending = [metric_id]
    for current in pending:
        for parent in parents[current]:
            if parent not in seen:
                seen.add(parent)
                result.append(parent)
                pending.append(parent)
    return result


def _compile_metric(metric, data, index, path):
    metric_id = metric["metric_id"]
    location = f"指标 {metric_id}"
    if metric_id in path:
        raise ValueError(f"指标依赖存在循环：{' → '.join((*path, metric_id))}")
    _strings(metric.get("depends_on", []), f"{location}的依赖编号")
    for key in ("numerator_id", "denominator_id", "formula"):
        if metric.get(key) is not None:
            _nonempty(metric[key], f"{location}的 {key}")
    dependencies = {}
    for key in sorted(_metric_dependencies(metric)):
        if key not in index:
            raise ValueError(f"{location}引用了未登记的指标 {key}")
        dependencies[key] = _compile_metric(index[key], data, index, (*path, metric_id))
    source = metric.get("source_table")
    if source is not None:
        _table(data, source)
    custom_sql = metric.get("custom_sql")
    mode = metric.get("compose_mode")
    if mode == "custom_sql" or (mode is None and custom_sql is not None):
        return _nonempty(custom_sql, f"{location}的自定义 SQL")
    if mode == "ratio" or (mode is None and (metric.get("numerator_id") or metric.get("denominator_id"))):
        numerator, denominator = metric.get("numerator_id"), metric.get("denominator_id")
        if not numerator or not denominator:
            raise ValueError(f"{location}须同时提供分子与分母指标")
        definitions = [
            f"part_{i}(val) AS (\n{dependencies[key].strip().removesuffix(';')}\n)"
            for i, key in enumerate((numerator, denominator))
        ]
        return f"WITH {', '.join(definitions)} SELECT 1.0 * part_0.val / NULLIF(part_1.val, 0) FROM part_0, part_1"
    if mode == "formula" or (mode is None and metric.get("formula")):
        formula = _nonempty(metric.get("formula"), f"{location}的复合公式")
        names = dict.fromkeys(_FORMULA_REF.findall(formula))
        definitions = []
        for i, name in enumerate(names):
            alias = f"part_{i}"
            names[name] = alias
            definitions.append(f"{alias}(val) AS (\n{dependencies[name].strip().removesuffix(';')}\n)")
        expression = _FORMULA_REF.sub(lambda match: f"{names[match[1]]}.val", formula)
        _validate_expression(expression, f"{location}的复合公式")
        if definitions:
            return f"WITH {', '.join(definitions)} SELECT {expression} AS val FROM {', '.join(names.values())}"
        return f"SELECT {expression} AS val"
    if mode is not None:
        raise ValueError(f"{location}的复合方式 {mode} 无效")
    aggregation = metric.get("aggregation")
    if aggregation is None:
        return _nonempty(metric.get("compiled_sql"), f"{location}的 SQL 定义")
    aggregation = _nonempty(aggregation, f"{location}的聚合方式").upper()
    if aggregation not in ("COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX"):
        raise ValueError(f"{location}的聚合方式 {aggregation} 无效")
    if source is None:
        primary = _strings(metric.get("primary_tables", []), f"{location}的主表列表")
        if len(primary) != 1:
            raise ValueError(f"{location}须指定一个用于聚合的源表")
        source = primary[0]
        _table(data, source)
    measure = metric.get("measure_expr")
    if measure is None and aggregation == "COUNT":
        measure = "*"
    _validate_expression(measure, f"{location}的度量表达式")
    operation = "COUNT" if aggregation == "COUNT_DISTINCT" else aggregation
    distinct = "DISTINCT " if aggregation == "COUNT_DISTINCT" else ""
    sql = f"SELECT {operation}({distinct}{measure}) AS val FROM {sql_identifier(source)}"
    predicates = _strings(metric.get("base_where", []), f"{location}的固定过滤条件")
    for predicate in predicates:
        _validate_expression(predicate, f"{location}的固定过滤条件")
    if predicates:
        sql += " WHERE " + " AND ".join(f"({predicate})" for predicate in predicates)
    return sql


def _validate_expression(expression, location):
    _nonempty(expression, location)
    try:
        statements = sqlglot.parse(f"SELECT {expression}", read="sqlite")
        tree = statements[0]
        if (len(statements) != 1 or not isinstance(tree, exp.Select) or len(tree.expressions) != 1
                or any(value for key, value in tree.args.items() if key != "expressions")
                or isinstance(tree.expressions[0], exp.Alias)):
            raise ValueError(f"{location}必须是单个 SQL 表达式")
    except SqlglotError as error:
        raise ValueError(f"{location}无法解析（{error}）") from error


def _metric_extra_queries(metric, data):
    """把可选的时点及关联维度表达式放回其 SQL 作用域。"""
    snapshot = metric.get("snapshot_config")
    if snapshot is not None:
        location = f"指标 {metric['metric_id']} 的快照配置"
        _object(snapshot, location)
        if snapshot.get("expected_custom_sql"):
            yield _nonempty(snapshot["expected_custom_sql"], location)
        from_sql = _nonempty(snapshot.get("from_sql"), f"{location}的 FROM 定义")
        predicates = _strings(snapshot.get("base_where", []), f"{location}的过滤条件")
        if snapshot.get("maturity_expr"):
            predicates.append(_nonempty(snapshot["maturity_expr"], f"{location}的成熟条件"))
        where = " WHERE " + " AND ".join(f"({term})" for term in predicates) if predicates else ""
        for key in ("measure_expr", "historical_due_expr"):
            if snapshot.get(key):
                expression = snapshot[key]
                _validate_expression(expression, f"{location}的 {key}")
                yield f"SELECT {expression} FROM {from_sql}{where} LIMIT 1"
        replacements = _object(snapshot.get("historical_replacements", {}), f"{location}的历史替换")
        for key, expression in replacements.items():
            _validate_expression(key, f"{location}的历史替换列")
            yield f"SELECT {key} FROM {from_sql} LIMIT 1"
            expression = _nonempty(expression, f"{location}的历史替换表达式").replace(
                "{due}", snapshot.get("historical_due_expr") or "NULL",
            )
            _validate_expression(expression, f"{location}的历史替换表达式")
            yield f"SELECT {expression} FROM {from_sql}{where} LIMIT 1"
    linked = metric.get("linked_dimensions")
    if linked is not None:
        location = f"指标 {metric['metric_id']} 的关联维度"
        _object(linked, location)
        if __package__ == "src.catalog":
            from ..engine.direct_compiler import _join_clause
        else:
            from engine.direct_compiler import _join_clause

        source = _nonempty(metric.get("source_table"), f"{location}的源表")
        target = _nonempty(linked.get("join_table"), f"{location}的关联表")
        tables = data["entities"]["tables"]
        graph = _join_graph(data["relations"]["relations"], tables, tables.keys())
        paths = list(_safe_paths(graph, source, target, 2, {source}))
        if len(paths) != 1:
            raise ValueError(f"{location}缺少唯一安全关联路径")
        from_sql = sql_identifier(source) + "".join(
            _join_clause(edge, edge["from_table"], edge["to_table"]) for edge in paths[0]
        )
        for dimension in _strings(linked.get("dimensions", []), f"{location}的维度列表"):
            table, column = _field_ref(data, dimension, target)
            yield f"SELECT {sql_identifier(table)}.{sql_identifier(column)} FROM {from_sql} LIMIT 1"
        historical = _object(linked.get("historical_snapshot", {}), f"{location}的历史配置")
        historical_alias = linked.get("join_alias")
        if historical_alias:
            from_sql = sql_identifier(source) + "".join(
                _join_clause(edge, edge["from_table"], historical_alias if edge["to_table"] == target else edge["to_table"])
                for edge in paths[0]
            )
        predicates = _strings(historical.get("extra_where", []), f"{location}的历史条件")
        where = " WHERE " + " AND ".join(f"({term})" for term in predicates) if predicates else ""
        for key in ("measure_expr", "expected_measure_expr"):
            if historical.get(key):
                expression = historical[key]
                _validate_expression(expression, f"{location}的 {key}")
                yield f"SELECT {expression} FROM {from_sql}{where} LIMIT 1"
        yield f"SELECT 1 FROM {from_sql}{where} LIMIT 1"
