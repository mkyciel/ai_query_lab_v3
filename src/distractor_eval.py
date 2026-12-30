"""在独立目录视图与临时库中评估干扰表的影响。"""

from __future__ import annotations

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from uuid import uuid4

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

if __package__:
    from .blind_eval_runner import _load_query_runner, _validate_options
    from .catalog import CatalogStore
    from .catalog.store import _fill_table_defaults
    from .db_connector import SQLiteConnector
    from .eval_scoring import score_v3_item
    from .llm_audit import cancel_chat_requests_on, suppress_audit_disk_logging
    from .project_paths import CATALOG_DIR, DB_PATH, DEFAULT_AS_OF
else:
    from blind_eval_runner import _load_query_runner, _validate_options
    from catalog import CatalogStore
    from catalog.store import _fill_table_defaults
    from db_connector import SQLiteConnector
    from eval_scoring import score_v3_item
    from llm_audit import cancel_chat_requests_on, suppress_audit_disk_logging
    from project_paths import CATALOG_DIR, DB_PATH, DEFAULT_AS_OF


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TYPE_DECLARATION = re.compile(r"([A-Z]+(?: [A-Z]+)*)(?:\s*\(\s*\d+(?:\s*,\s*\d+)?\s*\))?")
_SQLITE_TYPES = {
    "INTEGER": {"INT", "INTEGER", "TINYINT", "SMALLINT", "MEDIUMINT", "BIGINT",
                "UNSIGNED BIG INT", "INT2", "INT8", "BOOL", "BOOLEAN"},
    "REAL": {"REAL", "FLOAT", "DOUBLE", "DOUBLE PRECISION"},
    "NUMERIC": {"NUMERIC", "DECIMAL"},
    "BLOB": {"BLOB", "BINARY", "VARBINARY"},
}
_STATUS_LABELS = {
    "idle": "暂无任务", "running": "测试中", "cancelling": "正在取消",
    "cancelled": "已取消", "finished": "已完成", "failed": "测试失败",
}
_ACTIVE = {"running", "cancelling"}
_VALIDATING_OFFICIAL_SCHEMA = ContextVar("validating_official_schema", default=False)


class _DistractorConnector(SQLiteConnector):
    def __init__(self, path, distractor_names):
        super().__init__(path)
        self._distractor_names = distractor_names

    def get_physical_schema(self):
        schema = super().get_physical_schema()
        if _VALIDATING_OFFICIAL_SCHEMA.get():
            # CatalogStore 校验磁盘目录与物理库严格相等，随后在内存合并干扰表。
            return {name: columns for name, columns in schema.items()
                    if name.casefold() not in self._distractor_names}
        return schema


class _DistractorCatalog(CatalogStore):
    def reload_if_changed(self):
        token = _VALIDATING_OFFICIAL_SCHEMA.set(True)
        try:
            return super().reload_if_changed()
        finally:
            _VALIDATING_OFFICIAL_SCHEMA.reset(token)


def _validate_tables(tables):
    if not isinstance(tables, dict):
        raise ValueError("干扰目录的 tables 必须是按表名组织的对象")
    if len(tables) > 300:
        raise ValueError("干扰目录最多允许 300 张表")
    validated = {}
    names = set()
    for name, entry in tables.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(entry, dict):
            raise ValueError("干扰表须使用非空表名和对象结构")
        if name.casefold() in names or entry.get("table") not in (None, name):
            raise ValueError(f"干扰表名重复或与表标识不一致（{name}）")
        names.add(name.casefold())
        if any(not isinstance(entry.get(key), str) for key in ("name", "description")):
            raise ValueError(f"干扰表的名称和描述必须为文本（{name}）")
        fields = entry.get("fields")
        if not isinstance(fields, dict):
            raise ValueError(f"干扰表的 fields 必须为对象（{name}）")
        if len(fields) > 200:
            raise ValueError(f"单张干扰表最多允许 200 个字段（{name}）")
        for column, field in fields.items():
            if not isinstance(column, str) or not column.strip() or not isinstance(field, dict):
                raise ValueError(f"干扰字段须使用非空字段名和对象结构（{name}）")
            if field.get("column") not in (None, column) or field.get("table") not in (None, name):
                raise ValueError(f"干扰字段的列名或所属表与目录标识不一致（{name}.{column}）")
            if "type" in field and not isinstance(field["type"], str):
                raise ValueError(f"干扰字段的物理类型必须为文本（{name}.{column}）")
            for key in ("business_name", "description", "status", "semantic_role", "time_grain"):
                if key in field and field[key] is not None and not isinstance(field[key], str):
                    raise ValueError(f"干扰字段的 {key} 必须为文本（{name}.{column}）")
            for key in ("exposed", "sensitive", "nullable", "is_technical_time", "clarify_on_ambiguity"):
                if field.get(key) is not None and type(field[key]) is not bool:
                    raise ValueError(f"干扰字段的 {key} 必须为布尔值（{name}.{column}）")
        primary = entry.get("primary_key")
        if primary is None:
            primary = []
        elif isinstance(primary, str):
            primary = [primary]
        elif not isinstance(primary, list) or any(not isinstance(key, str) for key in primary):
            raise ValueError(f"干扰表的主键必须为文本或文本列表（{name}）")
        default_time = entry.get("default_time_field")
        if default_time is not None and not isinstance(default_time, str):
            raise ValueError(f"干扰表的默认时间字段必须为文本（{name}）")
        def aliases(metadata, *legacy_keys):
            result = []
            for key in ("aliases", *legacy_keys):
                values = metadata.get(key)
                if values is not None and (
                    not isinstance(values, list) or any(not isinstance(item, str) for item in values)
                ):
                    raise ValueError(f"干扰目录的 {key} 必须为文本列表（{name}）")
                result.extend(values or [])
            return list(dict.fromkeys(result))

        # 只接收检索使用的元数据，避免外部目录携带其他目录配置。
        primary = [key for key in primary if key in fields]
        positions = {key: index for index, key in enumerate(primary, 1)}
        validated[name] = {
            **{key: entry[key] for key in ("name", "description", "usage_scope", "latest_data_date") if key in entry},
            "aliases": aliases(entry, "source_aliases", "search_aliases"),
            "primary_key": primary,
            "default_time_field": default_time if default_time and default_time in fields else None,
            "fields": {
                column: {
                    **{key: field[key] for key in (
                        "business_name", "description", "type", "semantic_role", "time_grain", "nullable",
                        "is_technical_time", "clarify_on_ambiguity",
                    ) if key in field and field[key] is not None},
                    "aliases": aliases(field, "short_aliases", "time_aliases"),
                    "status": ("sensitive" if field.get("sensitive") else
                               "hidden" if field.get("exposed") is False else field.get("status") or "active"),
                    "primary_key": positions.get(column, 0),
                }
                for column, field in fields.items()
            },
        }
        _fill_table_defaults(name, validated[name])
    return validated


def _unique_members(pairs):
    members = {}
    for key, value in pairs:
        if key in members:
            raise ValueError(f"干扰目录包含重复键（{key}）")
        members[key] = value
    return members


def load_distractor_catalog(path: Path, *, include_metadata=False, catalog_dir=CATALOG_DIR) -> dict:
    """读取表映射。有附加元数据或显式请求时，返回含表、关系和指标的载荷。"""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_members)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("无法读取干扰目录，请提供有效的 UTF-8 JSON 文件") from None
    tables = payload.get("tables") if isinstance(payload, dict) else None
    validated = _validate_tables(tables)
    relations = payload.get("relations", [])
    metrics = payload.get("metrics", [])
    if not isinstance(relations, list) or not isinstance(metrics, list):
        raise ValueError("干扰目录的 relations 与 metrics 必须为列表")
    if "relations" in payload or "metrics" in payload:
        CatalogStore(catalog_dir, distractor_tables=validated, distractor_relations=relations, distractor_metrics=metrics)
    # 维持表加载接口的稀疏表头。
    result = {name: {key: value for key, value in table.items() if key in tables[name]}
              for name, table in validated.items()}
    if include_metadata or "relations" in payload or "metrics" in payload:
        return {"tables": result, "relations": relations, "metrics": metrics}
    return result


def physical_tables(sql):
    """解析一条 SQLite 查询，排除 CTE 与派生表的别名。"""
    try:
        statements = parse(sql, read="sqlite")
        if len(statements) != 1 or not isinstance(statements[0], (exp.Query, exp.Values)):
            raise ValueError("参考 SQL 必须是一条查询语句")
        return {
            source.name.casefold()
            for scope in traverse_scope(statements[0])
            for _, source in scope.selected_sources.values()
            if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)
        }
    except (SqlglotError, TypeError):
        raise ValueError("参考 SQL 无法解析为 SQLite 查询") from None


def report_sql_question_ids(report):
    """读取 SQL 题号集合。两种来源同时存在时须一致。"""
    explicit = report.get("sql_question_ids")
    if explicit is not None and not isinstance(explicit, list):
        return None
    attempts = report.get("records", [])
    if not isinstance(attempts, list) or any(not isinstance(row, dict) for row in attempts):
        return None
    marked = [row for row in attempts if "is_sql" in row]
    if marked and any(type(row["is_sql"]) is not bool for row in marked):
        return None
    identifiers = [row.get("question_id", row.get("id")) for row in marked if row["is_sql"]]
    for values in (explicit or [], identifiers):
        if any(type(value) not in (str, int) or not str(value).strip() for value in values):
            return None
    derived = {str(value) for value in identifiers} if marked else None
    if explicit is None:
        return derived
    declared = {str(value) for value in explicit}
    return declared if derived is None or derived == declared else None


def _search_candidates(catalog, question, top_k):
    hits = catalog.search(question, types=("table", "field", "metric"), top_k=top_k)
    tables = [row["table"].casefold() for row in hits["tables"]]
    channels = {
        "table": set(tables),
        "field": {row["table"].casefold() for row in hits["fields"]},
        "metric": {name.casefold() for row in hits["metrics"] for name in row.get("primary_tables", [])},
    }
    return channels, tables[0] if tables else None


def _require_distinct_tables(catalog, distractors):
    official_names = {name.casefold() for name in catalog.get_scope_tables("all")}
    if official_names.intersection(name.casefold() for name in distractors):
        raise ValueError("干扰表名与正式目录中的表名冲突")


def evaluate_table_retrieval_robustness(
    questions: list[dict], *, scope: str = "phase1", distractor_tables: dict,
    top_k: int = 5, catalog_dir=CATALOG_DIR, distractor_relations=None, distractor_metrics=None,
) -> dict:
    if type(top_k) is not int or top_k < 1:
        raise ValueError("检索条数必须为正整数")
    distractors = _validate_tables(distractor_tables)
    baseline = CatalogStore(catalog_dir, scope=scope)
    _require_distinct_tables(baseline, distractors)
    merged = CatalogStore(catalog_dir, scope=scope, distractor_tables=distractors,
                          distractor_relations=distractor_relations, distractor_metrics=distractor_metrics)
    distractor_names = {name.casefold() for name in distractors}
    summaries = []
    for question in questions:
        if not question.get("ground_truth_sql"):
            continue
        required = physical_tables(question["ground_truth_sql"])
        if not required:
            continue
        clean_channels, _ = _search_candidates(baseline, question["question"], top_k)
        noisy_channels, top_table = _search_candidates(merged, question["question"], top_k)
        clean = set().union(*clean_channels.values())
        noisy = set().union(*noisy_channels.values())
        summaries.append({
            "question_id": question.get("id", question.get("question_id")),
            "required_tables": sorted(required),
            "baseline_candidates": sorted(clean),
            "distractor_candidates": sorted(noisy),
            "baseline_table_recall": len(required & clean) / len(required),
            "distractor_table_recall": len(required & noisy) / len(required),
            "table_only_top1_distractor": top_table in distractor_names,
            "by_search_channel": {
                channel: {
                    "baseline_table_recall": len(required & clean_channels[channel]) / len(required),
                    "distractor_table_recall": len(required & noisy_channels[channel]) / len(required),
                }
                for channel in clean_channels
            },
        })
    if not summaries:
        raise ValueError("没有包含真实物理表的参考查询，无法计算选表召回率")
    clean_recall = mean(row["baseline_table_recall"] for row in summaries)
    noisy_recall = mean(row["distractor_table_recall"] for row in summaries)
    drop = round((clean_recall - noisy_recall) * 100, 10)
    top1_count = sum(row["table_only_top1_distractor"] for row in summaries)
    return {
        "baseline_table_recall": clean_recall,
        "distractor_table_recall": noisy_recall,
        "drop_pp": drop,
        "passed": drop <= 5.0,
        "distractor_count": len(distractors),
        "table_only_top1_distractor_count": top1_count,
        "table_only_top1_distractor_rate": top1_count / len(summaries),
        "by_search_channel": {
            channel: {
                key: mean(row["by_search_channel"][channel][key] for row in summaries)
                for key in ("baseline_table_recall", "distractor_table_recall")
            }
            for channel in summaries[0]["by_search_channel"]
        },
        "per_question_summary": summaries,
    }


def _e2e_tables(tables):
    distractors = _validate_tables(tables)
    if not distractors:
        raise ValueError("端到端测试至少需要一张干扰表")
    for name, entry in distractors.items():
        if not _IDENTIFIER.fullmatch(name) or name.casefold().startswith("sqlite_"):
            raise ValueError(f"干扰表名不是可用的 SQLite 标识符（{name}）")
        fields = entry["fields"]
        if not fields:
            raise ValueError(f"干扰表至少需要一列（{name}）")
        if any(not _IDENTIFIER.fullmatch(column) for column in fields):
            raise ValueError(f"干扰表的列名不是安全标识符（{name}）")
        if len({column.casefold() for column in fields}) != len(fields):
            raise ValueError(f"干扰表内的列名重复（{name}）")
    return distractors


def _column_type(declaration):
    match = _TYPE_DECLARATION.fullmatch(" ".join(declaration.upper().split()))
    if match:
        for affinity, names in _SQLITE_TYPES.items():
            if match[1] in names:
                return affinity
    return "TEXT"


def _create_test_db(source_path, destination, distractors):
    try:
        uri = Path(source_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(destination)) as test_db:
            source.backup(test_db)
            with test_db:
                for name, entry in distractors.items():
                    columns = ", ".join(
                        f'"{column}" {_column_type(field.get("type", ""))}'
                        for column, field in entry["fields"].items()
                    )
                    test_db.execute(f'CREATE TABLE "{name}" ({columns})')
    except sqlite3.Error as error:
        raise ValueError(f"无法准备端到端测试副本库（{error}）") from error


def _sql_questions(questions):
    items = [item for item in questions if item.get("ground_truth_sql")]
    if not items:
        raise ValueError("当前范围没有可用于端到端测试的 SQL 题")
    return items


def _validate_e2e_options(scope, concurrency, baseline_accuracy, query_runner):
    _validate_options(1, scope, concurrency)
    if baseline_accuracy is not None and (
        type(baseline_accuracy) not in (int, float) or not 0 <= baseline_accuracy <= 1
    ):
        raise ValueError("基准正确率须介于 0 和 1 之间")
    if query_runner is not None and not callable(query_runner):
        raise ValueError("查询运行器必须可调用")


def _score_e2e_question(question, runner, catalog, as_of, cancel, distractor_names):
    if cancel.is_set():
        return None
    connector = catalog.db_connector
    error_message = None
    with suppress_audit_disk_logging(), cancel_chat_requests_on(cancel):
        try:
            result = dict(runner(question["question"], scope=catalog.scope, as_of=as_of, eval_mode=True,
                                 catalog=catalog, connector=connector))
            if cancel.is_set():
                return None
            numeric_passed = score_v3_item(question, result, connector=connector)["numeric_passed"]
        except Exception as err:
            result = {"status": "error"}
            numeric_passed = False
            error_message = f"查询执行异常（{type(err).__name__}）"
        if cancel.is_set():
            return None
    used = set()
    if distractor_names and result.get("sql"):
        try:
            used = physical_tables(result["sql"]) & distractor_names
        except ValueError:
            pass
    return {
        "question_id": question.get("id", question.get("question_id")),
        "numeric_passed": numeric_passed,
        "status": result.get("status"),
        "error_message": error_message,
        "verification_badge": result.get("verification_badge"),
        "verification_status": (result.get("verification") or {}).get("status"),
        "used_distractor_tables": sorted(used),
    }


def evaluate_distractor_end_to_end(
    questions, *, scope="phase1", distractor_tables, db_path=DB_PATH, catalog_dir=CATALOG_DIR,
    as_of=DEFAULT_AS_OF, concurrency=4, query_runner=None, baseline_accuracy=None,
    cancel_event=None, progress_callback=None, distractor_relations=None, distractor_metrics=None,
) -> dict:
    """仅在临时副本库建空表，返回公开题集的数值评分与用表诊断。"""
    _validate_e2e_options(scope, concurrency, baseline_accuracy, query_runner)
    distractors = _e2e_tables(distractor_tables)
    questions = _sql_questions(questions)
    baseline = CatalogStore(catalog_dir, db_connector=SQLiteConnector(db_path), scope=scope)
    _require_distinct_tables(baseline, distractors)
    if distractor_relations is not None or distractor_metrics is not None:
        CatalogStore(catalog_dir, db_connector=baseline.db_connector, scope=scope, distractor_tables=distractors,
                     distractor_relations=distractor_relations, distractor_metrics=distractor_metrics)
    runner = query_runner if query_runner is not None else _load_query_runner()
    cancel = cancel_event if cancel_event is not None else Event()
    total = len(questions) * (2 if baseline_accuracy is None else 1)
    done = 0

    def run_round(catalog, distractor_names=frozenset()):
        nonlocal done
        rows = [None] * len(questions)
        with ThreadPoolExecutor(max_workers=min(concurrency, len(questions))) as executor:
            futures = {
                executor.submit(_score_e2e_question, question, runner, catalog, as_of,
                                cancel, distractor_names): index
                for index, question in enumerate(questions)
            }
            for future in as_completed(futures):
                if cancel.is_set():
                    for pending in futures:
                        pending.cancel()
                    break
                row = future.result()
                if row is not None:
                    rows[futures[future]] = row
                    done += 1
                    if progress_callback:
                        progress_callback(done, total)
        return rows

    if progress_callback:
        progress_callback(done, total)
    if baseline_accuracy is None and not cancel.is_set():
        baseline_rows = run_round(baseline)
        if not cancel.is_set():
            baseline_accuracy = mean(row["numeric_passed"] for row in baseline_rows)
    if cancel.is_set():
        return {"cancelled": True}
    with TemporaryDirectory() as directory:
        test_db = Path(directory) / "temp.db"
        _create_test_db(db_path, test_db, distractors)
        names = {name.casefold() for name in distractors}
        merged = _DistractorCatalog(catalog_dir, db_connector=_DistractorConnector(test_db, names),
                                    scope=scope, distractor_tables=distractors,
                                    distractor_relations=distractor_relations, distractor_metrics=distractor_metrics)
        rows = run_round(merged, names)
    if cancel.is_set():
        return {"cancelled": True}
    accuracy = mean(row["numeric_passed"] for row in rows)
    error_count = sum(row["status"] == "error" for row in rows)
    drop = round((baseline_accuracy - accuracy) * 100, 10)
    used_rows = [row for row in rows if row["used_distractor_tables"]]
    verified = sum(
        row["status"] in {"answered", "no_data"}
        and (row["verification_status"] == "passed" or row["verification_badge"] == "已核实")
        for row in used_rows
    )
    for row in rows:
        row.pop("verification_status")
    return {
        "baseline_accuracy": baseline_accuracy, "distractor_accuracy": accuracy, "accuracy_drop_pp": drop,
        "error_count": error_count,
        "verified_distractor_used_count": verified, "any_distractor_used_count": len(used_rows),
        "passed": drop <= 5.0 and verified == 0 and error_count == 0, "per_question_summary": rows,
    }


class DistractorE2EManager:
    """跟踪一个端到端任务，任务状态与逐题诊断保留在进程中。"""

    def __init__(self):
        self._lock = Lock()
        self._job = self._cancel = None

    def start_job(self, questions, *, distractor_tables, scope="phase1", concurrency=4,
                  baseline_accuracy=None, query_runner=None, **options):
        _validate_e2e_options(scope, concurrency, baseline_accuracy, query_runner)
        distractors = _e2e_tables(distractor_tables)
        items = deepcopy(_sql_questions(questions))
        with self._lock:
            self._require_inactive()
            job_id = uuid4().hex
            self._job = {
                "job_id": job_id, "status": "running", "completed_attempts": 0, "scope": scope,
                "total_attempts": len(items) * (2 if baseline_accuracy is None else 1), "summary": None,
                "baseline_rerun": baseline_accuracy is None,
            }
            self._cancel = Event()
            worker = Thread(target=self._run, args=(items, self._cancel), kwargs={
                **options, "distractor_tables": distractors, "scope": scope, "concurrency": concurrency,
                "baseline_accuracy": baseline_accuracy, "query_runner": query_runner,
            }, daemon=True)
            try:
                worker.start()
            except RuntimeError:
                self._job.update(status="failed", error="无法启动端到端干扰测试")
                raise RuntimeError("无法启动端到端干扰测试") from None
            return job_id

    def _run(self, questions, cancel, **options):
        def progress(done, total):
            with self._lock:
                self._job.update(completed_attempts=done, total_attempts=total)

        try:
            summary = evaluate_distractor_end_to_end(
                questions, cancel_event=cancel, progress_callback=progress, **options,
            )
            with self._lock:
                if cancel.is_set():
                    self._job.update(status="cancelled")
                else:
                    self._job.update(status="finished", summary=summary)
        except Exception as error:
            with self._lock:
                if cancel.is_set():
                    self._job.update(status="cancelled")
                else:
                    message = str(error) if isinstance(error, ValueError) else "端到端干扰测试失败，请检查本地运行环境"
                    self._job.update(status="failed", error=message)

    def _require_inactive(self):
        if self._job and self._job["status"] in _ACTIVE:
            raise RuntimeError("当前端到端干扰测试尚未结束")

    def _status(self, job_id=None):
        if job_id is not None and (self._job is None or job_id != self._job["job_id"]):
            raise ValueError("未找到指定的端到端干扰测试")
        state = deepcopy(self._job) if self._job else {"job_id": None, "status": "idle"}
        return {**state, "status_label": _STATUS_LABELS[state["status"]]}

    def get_status(self, job_id=None):
        with self._lock:
            return self._status(job_id)

    def cancel_job(self, job_id=None):
        with self._lock:
            state = self._status(job_id)
            if state["status"] == "running":
                self._cancel.set()
                self._job.update(status="cancelling")
            return self._status(job_id)

    def clear_job(self):
        with self._lock:
            self._require_inactive()
            self._job = self._cancel = None
            return self._status()
