"""清理统一语义目录的宽泛短别名，并预览待审建议。"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict, deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from catalog.editor import CatalogEditor
from catalog.store import _text
from db_connector import SQLiteConnector
from project_paths import CATALOG_DIR, DB_PATH


_BROAD_TERMS = frozenset("""
时间 日期 编码 编号 状态 金额 名称 类型 代码 标识 值 数量 比例 比率
业务时间 业务日期 业务发生时间 发生时间 发生日期 记录时间 记录日期
标记 类别 方式 结果 信息 内容 记录 数据 字段 指标 数值
""".split())
_STRUCTURAL_TERMS = (
    "截至观测日", "唯一", "所属", "当前", "配置", "记录", "该笔", "该案",
    "支持", "发生", "采用", "对应", "实际", "正式", "的",
)
_INCOMPLETE_ENDINGS = ("的", "唯一", "业务", "配置", "记录", "生效", "所属", "发生")
_CHINESE_ALIAS = re.compile(r"[\u3400-\u9fff]{2,8}")
# 目录的命名状态值与已有业务码同名。
_MANUAL_SOURCE = "man" "ual"


def _alias_candidates(name):
    # 从改动最少的词干开始，优先保留原名中的限定成分。
    name = name.strip()
    if name.startswith("是否"):
        noun = re.sub(r"^是否[有为]?", "", name, count=1)
        if noun.startswith("命中"):
            noun = noun[len("命中"):]
            if noun and len(noun) <= 5:
                yield noun.removesuffix("标识") + "命中标记"
        elif noun.startswith("允许"):
            noun = noun[len("允许"):]
            if noun and len(noun) <= 6:
                yield noun + "许可"
        elif _CHINESE_ALIAS.fullmatch(noun) and noun not in _BROAD_TERMS and noun.endswith(
            ("标记", "标识", "标签", "记录", "状态", "资格", "用户", "客户", "版本", "权限", "客群")
        ):
            yield noun
        return
    queue = deque([name.strip()])
    seen = set(queue)
    while queue:
        text = queue.popleft()
        if (_CHINESE_ALIAS.fullmatch(text) and text not in _BROAD_TERMS
                and not text.startswith(_STRUCTURAL_TERMS) and not text.endswith(_INCOMPLETE_ENDINGS)
                and (text != name or len(name) < 5)):
            yield text
        shortened = [
            *(text[len(term):] for term in _STRUCTURAL_TERMS if text.startswith(term)),
            *(text[:-len(term)] for term in _STRUCTURAL_TERMS if text.endswith(term)),
            text.replace("的", ""),
        ]
        for candidate in shortened:
            if len(candidate) >= 2 and candidate not in seen:
                queue.append(candidate)
                seen.add(candidate)


def plan_alias_changes(snapshot, reviewed_aliases=None):
    """按表预留现有名称，并让每个新建议仅归属一个字段。"""
    changes = []
    reviewed_aliases = reviewed_aliases or {}
    for table, entry in snapshot["entities"]["tables"].items():
        fields = entry["fields"]
        aliases = {}
        owners = defaultdict(set)
        for column, field in fields.items():
            existing = field.get("short_aliases") or []
            aliases[column] = (existing if field.get("name_source") == _MANUAL_SOURCE else
                               reviewed_aliases.get(f"{table}.{column}",
                                                    [alias for alias in existing if _text(alias) not in _BROAD_TERMS]))
            for term in (column, field.get("business_name"), *aliases[column], *(field.get("time_aliases") or [])):
                if term:
                    owners[_text(term)].add(column)

        for column, field in fields.items():
            if field.get("name_source") == _MANUAL_SOURCE:
                continue
            before = field.get("short_aliases") or []
            after = aliases[column]
            name = (field.get("business_name") or "").strip()
            redundant = len(name) >= 5 and after and all(_text(alias) == _text(name) for alias in after)
            can_suggest = (
                field.get("status") == "active"
                and field.get("semantic_role") != "primary_key"
                and not column.casefold().endswith("_id")
                and field.get("time_role") != "technical"
            )
            qualified = f"{table}.{column}"
            if qualified in reviewed_aliases:
                if any(owners[_text(alias)] - {column} for alias in after):
                    raise ValueError(f"审定短别名与同表其他字段重复（{qualified}）")
            elif can_suggest and (not after or redundant):
                suggestions = []
                for candidate in _alias_candidates(name):
                    term = _text(candidate)
                    if owners[term] - {column}:
                        continue
                    suggestions.append(candidate)
                    owners[term].add(column)
                    if len(suggestions) == 2:
                        break
                if suggestions:
                    after = suggestions
            if before != after:
                after = [alias for alias in after if not owners[_text(alias)] - {column}]
                changes.append({"table": table, "column": column, "before": before, "after": after})
    return changes


def main(argv=None):
    parser = argparse.ArgumentParser(description="清理和建议字段短别名", add_help=False)
    parser._optionals.title = "选项"
    parser.add_argument("-h", "--help", action="help", help="显示帮助并退出")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="仅预览改动（默认）")
    mode.add_argument("--apply", action="store_true", help="将改动一次提交为待审版本")
    parser.add_argument("--scope", choices=("phase1", "all"), default="phase1", help="筛选目录作用域")
    parser.add_argument("--catalog-dir", type=Path, default=CATALOG_DIR, help="目录路径")
    parser.add_argument("--db-path", type=Path, default=DB_PATH, help="用于结构校验的 SQLite 路径")
    args = parser.parse_args(argv)
    editor = CatalogEditor(args.catalog_dir, SQLiteConnector(args.db_path))
    try:
        snapshot = editor.get_governance_snapshot(args.scope)
        changes = plan_alias_changes(snapshot)
        print(f"目录版本 {snapshot['revision_id']} · 范围 {args.scope} · 拟调整 {len(changes)} 个字段")
        for row in changes:
            before = "、".join(row["before"]) or "无"
            after = "、".join(row["after"]) or "无"
            print(f"{row['table']}.{row['column']}  {before} → {after}")
        if args.apply and changes:
            revision = editor.batch_update_fields(
                [{"table": row["table"], "column": row["column"], "patch": {"short_aliases": row["after"]}}
                 for row in changes],
                preserve_auto_source=True, expected_revision=snapshot["revision_id"],
            )
            print(f"已提交版本 {revision['revision_id']}，请在待 PM 审核字段页确认。")
        elif changes:
            print("本次仅预览。")
    except (OSError, ValueError) as error:
        parser.exit(2, f"短别名处理失败（{error}）\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
