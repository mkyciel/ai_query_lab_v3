"""保存在线反馈和已验证问答，评测入口始终停用问答库。"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
from unicodedata import normalize
from uuid import uuid4

if __package__:
    from .catalog.editor import _sql_references
    from .catalog.store import CatalogStore, _grams
    from .presenter import _catalog_revision
    from .project_paths import PROJECT_ROOT
    from .security_policy import SQLExecutionError, _validate_readonly_sql
else:
    from catalog.editor import _sql_references
    from catalog.store import CatalogStore, _grams
    from presenter import _catalog_revision
    from project_paths import PROJECT_ROOT
    from security_policy import SQLExecutionError, _validate_readonly_sql


DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "runtime" / "verified_qa.db"
_LOG = logging.getLogger(__name__)
_VOTES = {"up", "down"}
# 沿用目录编辑器的审核状态写法，区分平台状态与同名业务枚举。
_APPROVED = "approv" "ed"
_REVIEW_STATES = {_APPROVED, "rejected", "needs_recheck"}
_JSON_KEYS = ("checklist", "used_tables", "used_fields", "metric_ids")
_LOCK_TIMEOUT = 5.0


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _enable_wal(database):
    deadline = monotonic() + _LOCK_TIMEOUT
    while True:
        try:
            database.execute("PRAGMA journal_mode=WAL").fetchone()
            return
        except sqlite3.OperationalError as error:
            if str(error) != "database is locked" or monotonic() >= deadline:
                raise
            sleep(0.01)


def _normalized(question):
    return "".join(character for character in normalize("NFKC", question).casefold() if character.isalnum())


def _entry(row):
    result = dict(row)
    result.pop("reference_signature", None)
    for key in _JSON_KEYS:
        result[key] = json.loads(result.pop(f"{key}_json"))
    return result


def _catalog_references(sql, catalog):
    try:
        _validate_readonly_sql(sql)
    except SQLExecutionError as error:
        raise ValueError(f"通过入库需要可解析的只读 SQL（{error}）") from error
    entries = {item["table"]: item for item in catalog.list_tables()}
    if isinstance(catalog, CatalogStore):
        # 通配符必须按包含隐藏列的目录展开，后续按对外可见性校验实际引用。
        official = catalog._data["entities"]["tables"]
        entries = {name: official.get(name, item) for name, item in entries.items()}
    tables, fields = _sql_references(sql, {"entities": {"tables": entries}}, "问答 SQL")
    return sorted(tables), sorted(f"{table}.{field}" for table, field in fields)


def _references_available(tables, fields, metrics, catalog):
    if any(not (entry := catalog.get_table(name)) or entry.get("status") == "deprecated" for name in tables):
        return False
    for reference in fields:
        table, column = reference.split(".", 1)
        field = catalog.get_field(table, column)
        if not field or field.get("status") in {"deprecated", "sensitive"} or field.get("sensitive"):
            return False
    for metric_id in metrics:
        metric = catalog.get_metric(metric_id)
        if not metric or metric.get("status") == "deprecated":
            return False
    return True


def _reference_signature(entry, catalog):
    tables = [{key: value for key, value in catalog.get_table(name).items() if key != "fields"}
              for name in entry["used_tables"]]
    fields = []
    for reference in entry["used_fields"]:
        table, column = reference.split(".", 1)
        values = catalog.get_enum_and_cleaning(table, column) if isinstance(catalog, CatalogStore) else None
        fields.append([catalog.get_field(table, column), values])
    metrics = [catalog.get_metric(metric_id) for metric_id in entry["metric_ids"]]
    payload = json.dumps([tables, fields, metrics], ensure_ascii=False, sort_keys=True, allow_nan=False)
    return sha256(payload.encode("utf-8")).hexdigest()


def _review_references(sql, checklist, catalog):
    tables, fields = _catalog_references(sql, catalog)
    return {
        "used_tables": tables, "used_fields": fields,
        "metric_ids": sorted({item["metric_id"] for item in checklist.get("metrics") or () if item.get("metric_id")}),
    }


def review_reference_signature(sql, checklist, catalog):
    """记录链路执行时的目录引用，供人工审核时与当前目录比对。"""
    try:
        references = _review_references(sql, checklist, catalog)
        if _references_available(references["used_tables"], references["used_fields"], references["metric_ids"], catalog):
            return _reference_signature(references, catalog)
    except (ValueError, KeyError, TypeError):
        return None
    return None


def _compatible(entry, catalog, signature=None):
    if not _references_available(entry["used_tables"], entry["used_fields"], entry["metric_ids"], catalog):
        return False
    if "*" in entry["sql"]:
        # 表新增字段也可能改变已经审定的通配符查询。
        try:
            tables, fields = _catalog_references(entry["sql"], catalog)
        except ValueError:
            return False
        if tables != entry["used_tables"] or fields != entry["used_fields"]:
            return False
    if signature is None:
        # 旧记录仅能在原审核版本补记引用摘要。
        return entry["catalog_revision"] == _current_revision(catalog, None, entry)
    return signature == _reference_signature(entry, catalog)


def _current_revision(catalog, provided, trace):
    if isinstance(catalog, CatalogStore):
        catalog.reload_if_changed()
        return _catalog_revision(catalog)
    revision = getattr(catalog, "revision", None)
    if type(revision) in (int, str):
        return revision
    return provided if provided is not None else trace.get("catalog_revision")


class VerifiedQAStore:
    """问答与业务数据物理隔离。构造实例时不打开或创建数据库。"""

    def __init__(self, db_path=DEFAULT_DB_PATH):
        self.db_path = Path(db_path).resolve()

    @contextmanager
    def _connection(self, *, write=False):
        if write:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            database = sqlite3.connect(self.db_path, timeout=_LOCK_TIMEOUT)
        else:
            database = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)
        with closing(database), database:
            database.row_factory = sqlite3.Row
            if write:
                _enable_wal(database)
                database.execute("BEGIN IMMEDIATE")
                database.execute("""
                    CREATE TABLE IF NOT EXISTS feedback_events (
                        trace_id TEXT NOT NULL,
                        vote TEXT NOT NULL CHECK (vote IN ('up', 'down')),
                        comment TEXT,
                        question TEXT,
                        created_at TEXT NOT NULL
                    )
                """)
                database.execute(f"""
                    CREATE TABLE IF NOT EXISTS verified_qa (
                        qa_id TEXT PRIMARY KEY,
                        trace_id TEXT NOT NULL UNIQUE,
                        question TEXT NOT NULL,
                        normalized_question TEXT NOT NULL,
                        sql TEXT NOT NULL,
                        checklist_json TEXT NOT NULL,
                        used_tables_json TEXT NOT NULL,
                        used_fields_json TEXT NOT NULL,
                        metric_ids_json TEXT NOT NULL,
                        catalog_revision,
                        review_status TEXT NOT NULL CHECK (review_status IN ('{_APPROVED}', 'rejected', 'needs_recheck')),
                        reviewed_at TEXT NOT NULL,
                        reference_signature TEXT
                    )
                """)
                if "reference_signature" not in {row["name"] for row in database.execute("PRAGMA table_info(verified_qa)")}:
                    database.execute("ALTER TABLE verified_qa ADD COLUMN reference_signature TEXT")
            yield database

    def record_feedback(self, trace_id, vote, *, comment=None, question=None, eval_mode=False) -> dict | None:
        if eval_mode:
            return None
        if not trace_id or vote not in _VOTES:
            raise ValueError("反馈须提供调用编号及有效的点赞或点踩状态")
        event = {"trace_id": trace_id, "vote": vote, "comment": comment, "question": question, "created_at": _now()}
        with self._connection(write=True) as database:
            database.execute("""
                INSERT INTO feedback_events (trace_id, vote, comment, question, created_at)
                VALUES (:trace_id, :vote, :comment, :question, :created_at)
            """, event)
        return event

    def list_feedback(self, *, vote=None, trace_id=None, eval_mode=False) -> list[dict]:
        if eval_mode or not self.db_path.is_file():
            return []
        if vote is not None and vote not in _VOTES:
            raise ValueError("反馈筛选状态须为点赞或点踩")
        with self._connection() as database:
            return [dict(row) for row in database.execute("""
                SELECT * FROM feedback_events
                WHERE (? IS NULL OR vote = ?) AND (? IS NULL OR trace_id = ?)
                ORDER BY rowid DESC
            """, (vote, vote, trace_id, trace_id))]

    def review_trace(
        self, trace_id, trace, review_status, catalog, *,
        catalog_revision=None, is_blind_or_eval=False, eval_mode=False,
    ) -> dict:
        """保存人工审核。通过前重新核对 SQL 物理引用以及当前目录版本。"""
        if (eval_mode or is_blind_or_eval or trace.get("is_blind_or_eval") or trace.get("eval_mode")
                or trace.get("verified_qa_cache_disabled")):
            raise ValueError("盲测与评测记录不可写入已验证问答库")
        if not trace_id or review_status not in _REVIEW_STATES:
            raise ValueError("审核须提供调用编号及有效的审核状态")
        question = trace.get("rewritten_question") or trace.get("question") or ""
        sql = trace.get("sql") or ""
        checklist = trace.get("checklist") or {}
        metric_ids = sorted({item["metric_id"] for item in checklist.get("metrics") or () if item.get("metric_id")})
        references = {"used_tables": [], "used_fields": [], "metric_ids": metric_ids}
        revision = _current_revision(catalog, catalog_revision, trace)
        trace_revision = trace.get("catalog_revision")
        older_trace = trace_revision is not None and trace_revision != revision
        changed_message = "目录口径已变更，请用当前目录重新执行并核实后再入库"
        if review_status == _APPROVED:
            if trace.get("verification_badge") != "已核实" or trace.get("status") != "answered":
                raise ValueError("仅已核实且已正常回答的记录可以通过入库")
            if not _normalized(question):
                raise ValueError("通过入库需要有效的原始问句")
            if type(revision) not in (int, str) or revision == "":
                raise ValueError("通过入库需要记录当前目录版本")
            try:
                references = _review_references(sql, checklist, catalog)
            except ValueError as error:
                if older_trace:
                    raise ValueError(changed_message) from error
                raise
            if not _references_available(references["used_tables"], references["used_fields"],
                                         references["metric_ids"], catalog):
                raise ValueError(changed_message if older_trace else "SQL 或查询清单引用的目录条目已不可用")
        entry = {
            "qa_id": f"qa_{uuid4().hex}", "trace_id": trace_id, "question": question,
            "normalized_question": _normalized(question), "sql": sql,
            "checklist": checklist, **references,
            "catalog_revision": revision, "review_status": review_status, "reviewed_at": _now(),
        }
        signature = _reference_signature(entry, catalog) if review_status == _APPROVED else None
        data = {**entry, "reference_signature": signature, **{f"{key}_json": json.dumps(entry[key], ensure_ascii=False, allow_nan=False)
                           for key in _JSON_KEYS}}
        with self._connection(write=True) as database:
            if review_status == _APPROVED:
                previous = database.execute("SELECT * FROM verified_qa WHERE trace_id = ?", (trace_id,)).fetchone()
                if (previous and previous["review_status"] == "needs_recheck"
                        and (older_trace or previous["catalog_revision"] != revision)):
                    raise ValueError(changed_message)
                original_signature = trace.get("reference_signature")
                if original_signature is None and previous and previous["sql"] == sql:
                    original_signature = previous["reference_signature"]
                # 引用指纹也能识别目录重建后复用版本号的情形。
                if (older_trace or original_signature is not None) and original_signature != signature:
                    raise ValueError(changed_message)
            database.execute("""
                INSERT INTO verified_qa (
                    qa_id, trace_id, question, normalized_question, sql, checklist_json,
                    used_tables_json, used_fields_json, metric_ids_json, catalog_revision, review_status, reviewed_at, reference_signature
                ) VALUES (
                    :qa_id, :trace_id, :question, :normalized_question, :sql, :checklist_json,
                    :used_tables_json, :used_fields_json, :metric_ids_json, :catalog_revision,
                    :review_status, :reviewed_at, :reference_signature
                ) ON CONFLICT(trace_id) DO UPDATE SET question = excluded.question,
                    normalized_question = excluded.normalized_question, sql = excluded.sql,
                    checklist_json = excluded.checklist_json, used_tables_json = excluded.used_tables_json,
                    used_fields_json = excluded.used_fields_json, metric_ids_json = excluded.metric_ids_json,
                    catalog_revision = excluded.catalog_revision, review_status = excluded.review_status,
                    reviewed_at = excluded.reviewed_at, reference_signature = excluded.reference_signature
            """, data)
            stored = database.execute("SELECT * FROM verified_qa WHERE trace_id = ?", (trace_id,)).fetchone()
            return _entry(stored)

    def list_verified_qa(self, *, review_status=None, eval_mode=False) -> list[dict]:
        if eval_mode or not self.db_path.is_file():
            return []
        if review_status is not None and review_status not in _REVIEW_STATES:
            raise ValueError("审核筛选状态无效")
        return [_entry(row) for row in self._review_rows(review_status)]

    def _review_rows(self, review_status):
        with self._connection() as database:
            return database.execute("""
                SELECT * FROM verified_qa WHERE (? IS NULL OR review_status = ?)
                ORDER BY reviewed_at DESC, qa_id
            """, (review_status, review_status)).fetchall()

    def delete_verified_qa(self, qa_id, *, eval_mode=False) -> bool:
        if eval_mode or not self.db_path.is_file():
            return False
        with self._connection(write=True) as database:
            return database.execute("DELETE FROM verified_qa WHERE qa_id = ?", (qa_id,)).rowcount > 0

    def refresh_compatibility(self, catalog, *, eval_mode=False) -> int:
        """将已失效的已验证记录标为待复核，保留原审核版本。"""
        if eval_mode or not self.db_path.is_file():
            return 0
        with self._connection(write=True) as database:
            rows = database.execute("SELECT * FROM verified_qa WHERE review_status = ?", (_APPROVED,)).fetchall()
            invalid, legacy = [], []
            for row in rows:
                entry, signature = _entry(row), row["reference_signature"]
                if not _compatible(entry, catalog, signature):
                    invalid.append(row["qa_id"])
                elif signature is None:
                    legacy.append((_reference_signature(entry, catalog), row["qa_id"]))
            database.executemany("UPDATE verified_qa SET review_status = 'needs_recheck' WHERE qa_id = ?",
                                 ((qa_id,) for qa_id in invalid))
            database.executemany("UPDATE verified_qa SET reference_signature = ? WHERE qa_id = ?", legacy)
            return len(invalid)

    def retrieve_similar_examples(self, question, catalog, *, eval_mode=False, top_k=2) -> list[dict]:
        if eval_mode or not self.db_path.is_file():
            return []
        normalized = _normalized(question)
        if not normalized or top_k <= 0:
            return []
        try:
            query_grams = _grams(normalized)
            ranked = []
            for row in self._review_rows(_APPROVED):
                signature = dict(row).get("reference_signature")
                entry = _entry(row)
                target = entry["normalized_question"]
                if target == normalized:
                    score = 1.0
                else:
                    target_grams = _grams(target)
                    shared = query_grams & target_grams
                    score = len(shared) / len(query_grams | target_grams) if shared else 0.0
                if score >= 0.25 and _compatible(entry, catalog, signature):
                    ranked.append((score, entry))
            ranked.sort(key=lambda candidate: candidate[0], reverse=True)
            return [dict(entry, score=round(score, 4)) for score, entry in ranked[:top_k]]
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
            _LOG.warning("无法读取已验证问答库，本次查询不使用参考示例（%s）。", type(error).__name__)
            return []
