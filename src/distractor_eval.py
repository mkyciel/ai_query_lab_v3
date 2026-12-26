"""在独立目录视图中比较添加干扰表前后的检索召回率。"""

from __future__ import annotations

import json
from pathlib import Path
from statistics import mean

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

if __package__:
    from .catalog import CatalogStore
    from .project_paths import CATALOG_DIR
else:
    from catalog import CatalogStore
    from project_paths import CATALOG_DIR


def _validate_tables(tables):
    if not isinstance(tables, dict):
        raise ValueError("干扰目录的 tables 必须是按表名组织的对象")
    validated = {}
    names = set()
    for name, entry in tables.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(entry, dict):
            raise ValueError("干扰表须使用非空表名和对象结构")
        if name.casefold() in names or entry.get("table", name) != name:
            raise ValueError(f"干扰表名重复或与表标识不一致（{name}）")
        names.add(name.casefold())
        if any(not isinstance(entry.get(key), str) for key in ("name", "description")):
            raise ValueError(f"干扰表的名称和描述必须为文本（{name}）")
        fields = entry.get("fields")
        if not isinstance(fields, dict):
            raise ValueError(f"干扰表的 fields 必须为对象（{name}）")
        for column, field in fields.items():
            if not isinstance(column, str) or not column.strip() or not isinstance(field, dict):
                raise ValueError(f"干扰字段须使用非空字段名和对象结构（{name}）")
        for metadata, keys in [
            (entry, ("source_aliases", "search_aliases")),
            *((field, ("short_aliases", "time_aliases")) for field in fields.values()),
        ]:
            for key in keys:
                if key == "search_aliases" or key in metadata:
                    values = metadata.get(key)
                    if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
                        raise ValueError(f"干扰目录的 {key} 必须为文本列表（{name}）")
        # 只接收检索使用的元数据，避免外部目录携带其他目录配置。
        validated[name] = {
            **{key: entry[key] for key in ("name", "description", "search_aliases", "source_aliases") if key in entry},
            "fields": {
                column: {key: field[key] for key in (
                    "business_name", "description", "short_aliases", "time_aliases", "status",
                    "exposed", "sensitive",
                ) if key in field}
                for column, field in fields.items()
            },
        }
    return validated


def _unique_members(pairs):
    members = {}
    for key, value in pairs:
        if key in members:
            raise ValueError(f"干扰目录包含重复键（{key}）")
        members[key] = value
    return members


def load_distractor_catalog(path: Path) -> dict:
    """加载外部 JSON，返回可直接传入 CatalogStore 的表映射。"""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_members)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("无法读取干扰目录，请提供有效的 UTF-8 JSON 文件") from None
    return _validate_tables(payload.get("tables") if isinstance(payload, dict) else None)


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


def _candidates(catalog, question, top_k):
    hits = catalog.search(question, types=("table", "field", "metric"), top_k=top_k)
    return {
        name.casefold()
        for name in (
            *(row["table"] for row in hits["tables"]),
            *(row["table"] for row in hits["fields"]),
            *(name for row in hits["metrics"] for name in row.get("primary_tables", [])),
        )
    }


def evaluate_table_retrieval_robustness(
    questions: list[dict], *, scope: str = "phase1", distractor_tables: dict,
    top_k: int = 5, catalog_dir=CATALOG_DIR,
) -> dict:
    if type(top_k) is not int or top_k < 1:
        raise ValueError("检索条数必须为正整数")
    distractors = _validate_tables(distractor_tables)
    baseline = CatalogStore(catalog_dir, scope=scope)
    official_names = {name.casefold() for name in baseline.get_scope_tables("all")}
    if official_names.intersection(name.casefold() for name in distractors):
        raise ValueError("干扰表名与正式目录中的表名冲突")
    merged = CatalogStore(catalog_dir, scope=scope, distractor_tables=distractors)
    summaries = []
    for question in questions:
        if not question.get("ground_truth_sql"):
            continue
        required = physical_tables(question["ground_truth_sql"])
        if not required:
            continue
        clean = _candidates(baseline, question["question"], top_k)
        noisy = _candidates(merged, question["question"], top_k)
        summaries.append({
            "question_id": question.get("id", question.get("question_id")),
            "required_tables": sorted(required),
            "baseline_candidates": sorted(clean),
            "distractor_candidates": sorted(noisy),
            "baseline_table_recall": len(required & clean) / len(required),
            "distractor_table_recall": len(required & noisy) / len(required),
        })
    if not summaries:
        raise ValueError("没有包含真实物理表的参考查询，无法计算选表召回率")
    clean_recall = mean(row["baseline_table_recall"] for row in summaries)
    noisy_recall = mean(row["distractor_table_recall"] for row in summaries)
    drop = round((clean_recall - noisy_recall) * 100, 10)
    return {
        "baseline_table_recall": clean_recall,
        "distractor_table_recall": noisy_recall,
        "drop_pp": drop,
        "passed": drop <= 5.0,
        "distractor_count": len(distractors),
        "per_question_summary": summaries,
    }
