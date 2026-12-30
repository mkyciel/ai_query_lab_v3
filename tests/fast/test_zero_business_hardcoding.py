"""从本地数据库及目录采集业务标识，检查全部 Python 源码。"""

import ast
import json
import re
import sqlite3
import unittest
from contextlib import closing

from project_paths import CATALOG_DIR, DB_PATH, EVAL_DIR, LEGACY_V2_PLATFORM_DIR, SECURITY_BASELINE_PATH, SRC_DIR


_GENERIC_FIELDS = set("""
id name type status channel region gender city code value count rate amount score date time
label note source target mode level version created_at updated_at valid_from valid_to is_current
start_date end_date effective_from effective_to description unit domain user_id
""".split())
_GENERIC_ENUMS = set("""
active cancelled effective error expired failed new none normal open other passed pending rejected skipped
unknown app platform web
""".split())
_BUSINESS_TERMS = set("""
借贷 信贷 贷款 借款 经营日报 授信 放款 下款 到卡 催收 外呼 营销活动 逾期率 首逾 FPD PTP 在贷 展期
提前结清 获客成本 还款承诺 还款计划 客群分层 风险等级 城市等级 合同本金 分期账单 征信 贷后 回款
""".split())
_REGEX_METHOD_FLAGS = {
    "compile": 1, "search": 2, "match": 2, "fullmatch": 2, "findall": 2,
    "finditer": 2, "split": 3, "sub": 4, "subn": 4,
}
_HAN = re.compile(r"[\u3400-\u9fff]")
_REGEX_META = frozenset(r"\.^$*+?{}[]|()")
_SINGLE_QUESTION_REGEX_ALLOWLIST = {
    # 归因报告中识别中英文因果连接词。
    ("src/attribution_engine.py",
     r"由于|因为|系因|源于|原因|导致|造成|引起|归因|驱动|所致|带来|证实|主因|根因|影响|排除|推断|"
     r"due\s+to|caused\s+by|because", re.I, "D47"),
    # 归因时间窗口的通用同比提示词。
    ("src/engine/attribution_loop.py", r"同比|去年同期", 0, "D46"),
    # 排序方向和排名上限。
    ("src/intake_router.py", r"最多|最高|最大|排前|前[0-9一二两三四五六七八九十百]+[名个]?", 0, "D47"),
    # 中文数字和时间单位构成的时长范围。
    ("src/intake_router.py", r"[0-9一二两三四五六七八九十]+个?[年月周天](?:里|内|之内)", 0, "D26"),
    # 同比表达中的显式比较年份。
    ("src/intake_router.py",
     r"(?:和|与|同|对比|相比|同比|比)\s*(?P<year>\d{4}\s*年|去年|上年)\s*"
     r"(?=同期|同[月季日]|比较|相比|对比|比|[，。；？！,;?!]|$)|"
     r"(?<=同比)\s*(?P<relative>去年|上年)", 0, "D46"),
    # 时间解析器识别当前期间的剩余部分。
    ("src/time_resolver.py", r"(?:接下来\s*[/／]\s*剩余|接下来|剩余|剩下|往后|余下)", 0, "MT16/1"),
    # 历史关系核对时识别通用时点代词。
    ("src/verifier.py", r"当时|时点|当日|当期|该时点|该日", 0, "D18"),
}


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _public_questions():
    benchmark = EVAL_DIR / "dev_benchmark_v3.json"
    if not benchmark.is_file():
        # 当前单轮公开开发集沿用 v2 文件名。
        benchmark = EVAL_DIR / "dev_benchmark_v2.json"
    for item in _read_json(benchmark)["questions"]:
        yield item["id"], item["question"]
    for group in _read_json(EVAL_DIR / "multi_turn_dev_v3.json"):
        for turn in group["turns"]:
            yield f'{group["group_id"]}/{turn["turn_index"]}', turn["question"]


def _long_chinese_patterns(source):
    nodes = list(ast.walk(ast.parse(source)))
    modules = {"re"}
    imported = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "re")
        elif isinstance(node, ast.ImportFrom) and node.module == "re" and not node.level:
            imported.update((alias.asname or alias.name, alias.name) for alias in node.names)

    def re_name(node):
        if isinstance(node, ast.Name):
            return imported.get(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in modules:
            return node.attr
        return None

    def regex_flags(node):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return regex_flags(node.left) | regex_flags(node.right)
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return node.value
        value = getattr(re, re_name(node) or "", 0)
        return value if isinstance(value, re.RegexFlag) else 0

    direct = {}
    fragments = {value for node in nodes if isinstance(node, ast.JoinedStr) for value in node.values}
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        method = re_name(node.func)
        if method not in _REGEX_METHOD_FLAGS:
            continue
        keywords = {item.arg: item.value for item in node.keywords}
        pattern = node.args[0] if node.args else keywords.get("pattern")
        index = _REGEX_METHOD_FLAGS[method]
        flags = node.args[index] if len(node.args) > index else keywords.get("flags")
        direct[pattern] = regex_flags(flags)

    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in fragments:
            pattern = node.value
        elif isinstance(node, ast.JoinedStr) and all(isinstance(value, ast.Constant) for value in node.values):
            # 没有插值的 f 字符串也是完整的字面量。
            pattern = "".join(value.value for value in node.values)
        else:
            continue
        if len(_HAN.findall(pattern)) >= 6 and (node in direct or _REGEX_META.intersection(pattern)):
            yield node.lineno, pattern, direct.get(node, 0)


def _schema_terms():
    with closing(sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True)) as database:
        tables = {
            row[0] for row in database.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT GLOB 'sqlite_*'"
            )
        }
        columns = {
            row[0].casefold()
            for table in tables
            for row in database.execute("SELECT name FROM pragma_table_info(?)", (table,))
        }
    return tables, {name for name in columns - _GENERIC_FIELDS if len(name) > 2}


def _metric_terms():
    path = CATALOG_DIR / "metrics.json"
    if not path.is_file():
        path = LEGACY_V2_PLATFORM_DIR / "metrics" / "metric_catalog_v2.json"
    metrics = _read_json(path)["metrics"]
    entries = metrics.values() if isinstance(metrics, dict) else metrics
    ids = set(metrics) if isinstance(metrics, dict) else set()
    names = set()
    for metric in entries:
        if metric.get("metric_id") or metric.get("id"):
            ids.add(metric.get("metric_id") or metric["id"])
        name = metric.get("name") or metric.get("business_name")
        if name and re.search(r"[\u3400-\u9fff]", name):
            names.add(name)
    return ids, names


def _enum_terms():
    path = CATALOG_DIR / "enums_and_cleaning.json"
    if path.is_file():
        values = _read_json(path)
        enums = (entry["values"] for entry in values["enum_dicts"].values()) if "enum_dicts" in values else (
            values["enums"].values()
        )
    else:
        entities = _read_json(LEGACY_V2_PLATFORM_DIR / "ontology" / "obda_mappings_v2.json")
        enums = (field["enum"] for table in entities["classes"].values() for field in table["fields"].values())
    return {
        code for values in enums for code in values
        if len(code) > 2 and not code.isdecimal() and code.casefold() not in _GENERIC_ENUMS
    }


def _make_pattern(terms, embedded):
    def alternatives(values):
        return "|".join(map(re.escape, sorted(values, key=lambda value: (-len(value), value))))

    # 标识符做完整边界检查，中文口语也在自然段落中检查。
    return re.compile(
        rf"(?<![a-z0-9_])(?:{alternatives(terms)})(?![a-z0-9_])|(?:{alternatives(embedded)})",
        re.IGNORECASE,
    )


def _find_violations(source, pattern):
    return [
        (line_number, match.group())
        for line_number, line in enumerate(source.splitlines(), 1)
        for match in pattern.finditer(line)
    ]


class ZeroBusinessHardcodingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tables, cls.fields = _schema_terms()
        cls.metric_ids, names = _metric_terms()
        cls.sensitive = set(_read_json(SECURITY_BASELINE_PATH)["immutable_sensitive_columns"])
        cls.enums = _enum_terms()
        terms = cls.tables | cls.fields | cls.metric_ids | cls.sensitive | cls.enums
        embedded = {word for word in _BUSINESS_TERMS | names if not word.isascii()}
        cls.pattern = _make_pattern(terms | (_BUSINESS_TERMS - embedded), embedded)

    def test_all_python_sources_have_no_business_hardcoding(self):
        for name, terms in (
            ("物理表", self.tables), ("专属字段", self.fields), ("指标", self.metric_ids),
            ("敏感字段", self.sensitive), ("枚举", self.enums),
        ):
            self.assertTrue(terms, f"未采集到{name}，无法执行硬编码检查")
        paths = sorted(SRC_DIR.rglob("*.py"))
        self.assertTrue(paths, "未找到待检查的 Python 源码")
        findings = [
            f"{path.relative_to(SRC_DIR.parent)} 第 {line} 行：{word}"
            for path in paths
            for line, word in _find_violations(path.read_text(encoding="utf-8"), self.pattern)
        ]
        self.assertFalse(findings, "发现业务硬编码\n" + "\n".join(findings))

    def test_guard_detects_table_field_sensitive_column_enum_and_colloquial_text(self):
        table = min(self.tables)
        field = min(self.fields)
        sensitive = min(self.sensitive)
        enum = "cash_loan"
        lines = [
            f'query = "SELECT {field.upper()} FROM {table}"',
            '# 统计用户提前结清情况',
            f'value = "{sensitive}"',
            f'code = "{enum}"',
            f'generic = "status name prefix_{table}_suffix"',
        ]
        self.assertEqual(
            _find_violations("\n".join(lines), self.pattern),
            [(1, field.upper()), (1, table), (2, "提前结清"), (3, sensitive), (4, enum)],
        )

    def test_no_single_question_chinese_regex_overfitting(self):
        questions = list(_public_questions())
        self.assertTrue(questions, "公开题集为空，无法执行单题正则检查")
        findings = []
        for path in sorted(SRC_DIR.rglob("*.py")):
            relative = str(path.relative_to(SRC_DIR.parent))
            for line, pattern, flags in _long_chinese_patterns(path.read_text(encoding="utf-8")):
                try:
                    regex = re.compile(pattern, flags)
                except (re.error, ValueError, OverflowError):
                    # 含元字符的普通文本未必是有效的正则表达式。
                    continue
                hits = [(identifier, question) for identifier, question in questions if regex.search(question)]
                if len(hits) == 1:
                    identifier, question = hits[0]
                    if (relative, pattern, flags, identifier) not in _SINGLE_QUESTION_REGEX_ALLOWLIST:
                        findings.append(f"{relative} 第 {line} 行，正则 {pattern!r}，唯一命中 {identifier}「{question}」")
        self.assertFalse(findings, "发现仅命中一道公开题的长中文正则\n" + "\n".join(findings))
