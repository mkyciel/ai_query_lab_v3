"""从本地数据库及目录采集业务标识，检查全部 Python 源码。"""

import json
import re
import sqlite3
import unittest
from contextlib import closing

from project_paths import CATALOG_DIR, DB_PATH, LEGACY_V2_PLATFORM_DIR, SECURITY_BASELINE_PATH, SRC_DIR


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


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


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
        enums = _read_json(path)["enums"].values()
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
