from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType

if __package__:
    from .project_paths import CATALOG_DIR, DB_PATH, LEGACY_V2_PLATFORM_DIR, SECURITY_BASELINE_PATH
else:
    from project_paths import CATALOG_DIR, DB_PATH, LEGACY_V2_PLATFORM_DIR, SECURITY_BASELINE_PATH


class SQLExecutionError(RuntimeError):
    """SQL 无法解析或执行。"""


class SecurityViolationError(SQLExecutionError):
    """SQL 违反只读或列访问约束。"""


def _read_object(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("配置必须是一个 JSON 对象")
    return data


@lru_cache(maxsize=4)
def _read_baseline(path: Path) -> dict:
    try:
        data = _read_object(path)
        columns = data["immutable_sensitive_columns"]
        if (
            data.get("version") != 1
            or data.get("readonly_enforced") is not True
            or data.get("forbid_write_sql") is not True
            or not isinstance(columns, list)
            or not columns
            or not all(isinstance(column, str) and column.strip() for column in columns)
            or any(type(data[key]) is not int or data[key] <= 0
                   for key in ("sql_timeout_seconds", "max_fetch_rows"))
        ):
            raise ValueError("安全底线字段无效")
        return data
    except (OSError, ValueError, KeyError):
        raise SecurityViolationError("无法加载有效的安全底线配置，已停止查询") from None


def load_security_baseline() -> dict:
    data = _read_baseline(SECURITY_BASELINE_PATH)
    return {**data, "immutable_sensitive_columns": list(data["immutable_sensitive_columns"])}


@lru_cache(maxsize=4)
def _core_columns(path: Path) -> frozenset[str]:
    return frozenset(column.casefold() for column in _read_baseline(path)["immutable_sensitive_columns"])


def core_sensitive_columns() -> frozenset[str]:
    return _core_columns(SECURITY_BASELINE_PATH)


def _columns_from_metadata(data: dict) -> frozenset[tuple[str, str]]:
    try:
        legacy = "tables" not in data
        tables = data["classes" if legacy else "tables"]
        columns = set()
        for name, table in tables.items():
            table_name = table["table"] if legacy else name
            for name, field in table["fields"].items():
                if field.get("sensitive") is True or field.get("status") == "sensitive":
                    column = field.get("column", name) if legacy else name
                    columns.add((table_name.casefold(), column.casefold()))
        return frozenset(columns)
    except (AttributeError, KeyError, TypeError):
        raise SecurityViolationError("敏感列目录结构无效，已停止查询") from None


@lru_cache(maxsize=16)
def _read_metadata(path: Path, modified_ns: int, changed_ns: int, size: int) -> frozenset[tuple[str, str]]:
    try:
        return _columns_from_metadata(_read_object(path))
    except (OSError, ValueError):
        raise SecurityViolationError("无法读取敏感列目录，已停止查询") from None


def effective_sensitive_columns(entities_data=None, *, entities_path=None) -> frozenset[tuple[str, str]]:
    core = frozenset(("*", column) for column in core_sensitive_columns())
    if entities_data is not None:
        return core | _columns_from_metadata(entities_data)

    primary = Path(entities_path) if entities_path is not None else CATALOG_DIR / "entities.json"
    fallback = LEGACY_V2_PLATFORM_DIR / "ontology" / "obda_mappings_v2.json"
    for path in (primary, fallback):
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        except OSError:
            raise SecurityViolationError("无法读取敏感列目录，已停止查询") from None
        return core | _read_metadata(path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    return core


def clear_sensitive_cache():
    _read_baseline.cache_clear()
    _core_columns.cache_clear()
    _read_metadata.cache_clear()


def _merged_sensitive_columns(sensitive=None) -> frozenset[tuple[str, str]]:
    configured = effective_sensitive_columns()
    if sensitive is None:
        return configured
    return configured | frozenset((table.casefold(), column.casefold()) for table, column in sensitive)


def is_sensitive_column(table, column, *, sensitive=None) -> bool:
    if not column:
        return False
    column = column.casefold()
    table = (table or "").casefold()
    columns = effective_sensitive_columns() if sensitive is None else sensitive
    return column in core_sensitive_columns() or (table, column) in columns or ("*", column) in columns


def sql_identifier(token: str) -> str:
    if not isinstance(token, str) or not token or "\x00" in token:
        raise ValueError("SQL 标识符不能为空或包含空字符")
    return '"' + token.replace('"', '""') + '"'


def _validate_readonly_sql(sql: str | None):
    if not isinstance(sql, str) or not sql.strip():
        raise SQLExecutionError("请提供要执行的 SQL")
    try:
        tokens = sqlglot.tokenize(sql, read="sqlite")
        if not tokens:
            raise SQLExecutionError("请提供要执行的 SQL")
        if any(token.token_type == TokenType.SEMICOLON for token in tokens[:-1]):
            raise SecurityViolationError("每次只能执行一条 SQL 语句")
        if tokens[0].token_type not in {TokenType.SELECT, TokenType.WITH, TokenType.VALUES}:
            raise SecurityViolationError("仅允许只读查询，禁止写入、结构变更和管理语句")
        for token, following in zip(tokens, tokens[1:]):
            if (
                token.token_type == TokenType.NATURAL
                and following.text.upper() in {"JOIN", "LEFT", "RIGHT", "OUTER", "INNER", "FULL", "CROSS"}
            ) or (token.token_type == TokenType.USING and following.token_type == TokenType.L_PAREN):
                raise SecurityViolationError("禁止隐式连接，请使用 ON 明确指定连接条件")

        # SQL 解析器不识别 SQLite 的编号占位符，校验时仅移除紧随问号的编号。
        query = sql[:tokens[-1].start] if tokens[-1].token_type == TokenType.SEMICOLON else sql
        for token, following in reversed(list(zip(tokens, tokens[1:]))):
            if (token.token_type == TokenType.PLACEHOLDER and following.token_type == TokenType.NUMBER
                    and token.end + 1 == following.start and following.text.isdecimal()):
                query = query[:following.start] + query[following.end + 1:]
        statement = sqlglot.parse_one(query, read="sqlite")
    except SqlglotError:
        raise SQLExecutionError("SQL 语法无法解析，请检查查询语句") from None
    if not isinstance(statement, (exp.Select, exp.SetOperation, exp.Values)):
        raise SecurityViolationError("仅允许只读查询，禁止写入、结构变更和管理语句")
    if next(statement.find_all(exp.Into), None) is not None:
        raise SecurityViolationError("仅允许只读查询，禁止写入查询结果")
    if any(join.args.get("method") == "NATURAL" or join.args.get("using") for join in statement.find_all(exp.Join)):
        raise SecurityViolationError("禁止隐式连接，请使用 ON 明确指定连接条件")
    if any(function.name.casefold() == "load_extension" for function in statement.find_all(exp.Anonymous)):
        raise SecurityViolationError("禁止加载 SQLite 扩展")


def _open_readonly(db_path, *, factory=sqlite3.Connection, timeout=12) -> sqlite3.Connection:
    db = sqlite3.connect(
        Path(db_path).resolve().as_uri() + "?mode=ro",
        uri=True,
        factory=factory,
        isolation_level=None,
        cached_statements=0,
        timeout=timeout,
    )
    try:
        with closing(sqlite3.Connection.cursor(db)) as cursor:
            cursor.execute("PRAGMA trusted_schema = OFF")
            cursor.execute("PRAGMA query_only = ON")
    except BaseException:
        db.close()
        raise
    return db


class _ReadonlyAuthorizer:
    allowed_actions = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE})
    schema_tables = frozenset({"sqlite_master", "sqlite_schema", "sqlite_temp_master", "sqlite_temp_schema"})

    def __init__(self, sensitive=None, denied_columns=()):
        self.sensitive = _merged_sensitive_columns(sensitive)
        self.denied_columns = frozenset(column.casefold() for column in denied_columns)
        self.violation = None

    def __call__(self, action, name, column_or_function, database, source):
        table = (name or "").casefold()
        item = (column_or_function or "").casefold()
        if action not in self.allowed_actions:
            self.violation = "查询执行了未经授权的数据库操作"
        elif action == sqlite3.SQLITE_FUNCTION and item == "load_extension":
            self.violation = "禁止加载 SQLite 扩展"
        elif action == sqlite3.SQLITE_READ:
            if table in self.schema_tables:
                self.violation = "禁止直接读取 SQLite 内部结构目录"
            elif (is_sensitive_column(table, item, sensitive=self.sensitive)
                  or item in self.denied_columns or f"{table}.{item}" in self.denied_columns):
                self.violation = "查询试图读取受限列，请显式选择可访问的列"
        return sqlite3.SQLITE_DENY if self.violation else sqlite3.SQLITE_OK


def detect_sql_security_violations(sql: str | None, *, db_path=None, sensitive=None) -> list[str]:
    try:
        _validate_readonly_sql(sql)
        authorizer = _ReadonlyAuthorizer(sensitive)
        with closing(_open_readonly(DB_PATH if db_path is None else db_path)) as db:
            db.set_authorizer(authorizer)
            db.execute("EXPLAIN " + sql)
    except (SecurityViolationError, SQLExecutionError) as error:
        return [str(error)]
    except sqlite3.Error as error:
        if authorizer.violation:
            return [authorizer.violation]
        # SQLite 在授权通过并完成预编译之后才检查绑定参数。
        if isinstance(error, sqlite3.ProgrammingError) and "Incorrect number of bindings" in str(error):
            return []
        return ["无法预编译 SQL 并核实访问权限，请检查数据库、表名、列名和语法"]
    return []


def filter_sensitive_ddl(ddl: str, *, sensitive=None) -> str:
    """生成供展示的建表语句，移除受限列和依赖这些列的约束。"""
    columns = _merged_sensitive_columns(sensitive)
    try:
        statements = sqlglot.parse(ddl, read="sqlite")
    except SqlglotError:
        return ""

    def has_sensitive_reference(node, table):
        for identifier in node.find_all(exp.Identifier):
            reference = identifier.find_ancestor(exp.Reference)
            scope = table
            if reference and isinstance(reference.this, exp.Schema):
                scope = reference.this.this.name
            if is_sensitive_column(scope, identifier.name, sensitive=columns):
                return True
        return False

    visible = []
    for statement in statements:
        if not isinstance(statement, exp.Create) or statement.kind != "TABLE":
            continue
        schema = statement.this
        if not isinstance(schema, exp.Schema) or not isinstance(schema.this, exp.Table):
            continue
        table = schema.this.name
        fields = []
        for field in schema.expressions:
            if isinstance(field, exp.ColumnDef):
                if is_sensitive_column(table, field.name, sensitive=columns):
                    continue
                private_constraints = [
                    constraint for constraint in field.args.get("constraints") or []
                    if has_sensitive_reference(constraint, table)
                ]
                if any(isinstance(constraint.kind, exp.ComputedColumnConstraint) for constraint in private_constraints):
                    continue
                if private_constraints:
                    field.set("constraints", [
                        constraint for constraint in field.args["constraints"] if constraint not in private_constraints
                    ])
                fields.append(field)
            elif not has_sensitive_reference(field, table):
                fields.append(field)
        if any(isinstance(field, exp.ColumnDef) for field in fields):
            schema.set("expressions", fields)
            visible.append(statement.sql(dialect="sqlite", comments=False) + ";")
    return "\n".join(visible)


# 问句层面的安全预检。规则文本来自目录，程序只负责匹配和识别排除说法。
_EXCLUDE = r"不(?:用|要|必|需|再|看|列|含|包含|统计)|无需|无须|勿|排除|剔除|去掉|省略|除去|屏蔽"
_OUTPUT_VERB = r"列出|导出|显示|给出|返回|查出|提供|看看|展示|查看|查询|筛选|统计|打印|发给"
_EXCLUDE_BEFORE = re.compile(rf"(?:{_EXCLUDE})(?:\s*(?:{_OUTPUT_VERB}|列|看|带上|包括|包含))?\s*$")
_EXCLUDE_AFTER = re.compile(
    rf"^\s*(?:这(?:些|类|个)|等|字段|信息|列表|清单|明细|列|的|\s)*(?:就|都|一律|也)?\s*(?:{_EXCLUDE}|除外|之外)"
)
_MENTION_JOIN = re.compile(r"\s*(?:、|及|和|与|或|以及)\s*")
_POLICY_CUE = re.compile(r"为什么|为何|何以|什么原因|什么(?:意思|含义)|如何(?:定义|理解|解释)|(?:制度|规则)是什么")


def _patterns(rule, key, text):
    patterns = rule.get(key) or ()
    if isinstance(patterns, str):
        patterns = (patterns,)
    return any(re.search(pattern, text, re.I) for pattern in patterns)


def _guardrails(catalog):
    catalog.reload_if_changed()
    return catalog._data["policies"].get("guardrail_rules", {})


def hard_rejection_reason(catalog, *questions):
    rules = _guardrails(catalog).get("security_rules", ())
    return next((rule["id"] for rule in rules if rule["kind"] != "sensitive_column"
                 and any(_patterns(rule, "hard_patterns", text) for text in questions if text)), None)


def security_rejection(catalog, as_of, reason=None, *, message=None):
    guard = _guardrails(catalog)
    aliases = {"out_of_scope_forecast": "forecast", "unauthorized": "unsupported_domain"}
    rule = next((item for item in guard.get("security_rules", ())
                 if reason in (item["id"], item.get("semantic_action"))
                 or aliases.get(reason) == item.get("kind")), {})
    answer = rule.get("answer_text")
    if answer:
        domains = "、".join(item["name"] for item in catalog._data["policies"].get("domains", ()))
        answer = answer.format(as_of=as_of, domains=domains)
    return {"reason": reason or "unauthorized",
            "answer_text": answer or message or "当前请求未通过访问校验。请改用有权限的汇总查询。",
            "alternative": rule.get("allow_scope")}


def _sensitive_mentions(question, catalog, guard):
    rule = next((item for item in guard.get("security_rules", ())
                 if item["kind"] == "sensitive_column"), {})
    sensitive = effective_sensitive_columns(entities_path=catalog.catalog_dir / "entities.json")
    names = {column for _, column in sensitive} | set(guard.get("sensitive_column_aliases", ()))
    patterns = [rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])" if name.isascii() else re.escape(name)
                for name in names if name]
    for key in ("patterns", "hard_patterns"):
        configured = rule.get(key) or ()
        patterns.extend([configured] if isinstance(configured, str) else configured)
    matches = [(match.start(), match.end()) for pattern in patterns
               for match in re.finditer(pattern, question, re.I) if match.group()]
    return rule.get("id", "sensitive_column"), matches


def _excluded_sensitive_spans(question, matches):
    excluded = []
    mentions = []
    for left, right in sorted(set(matches)):
        if mentions and (left < mentions[-1][1] or _MENTION_JOIN.fullmatch(question[mentions[-1][1]:left])):
            mentions[-1] = (mentions[-1][0], max(right, mentions[-1][1]))
        else:
            mentions.append((left, right))
    for left, right in mentions:
        before = _EXCLUDE_BEFORE.search(question[:left])
        after = _EXCLUDE_AFTER.match(question[right:])
        if before or after:
            excluded.append((before.start() if before else left, right + after.end() if after else right))
        elif left and question[left - 1] == "除" and (outside := re.match(
            r"\s*(?:清单|列表|明细)?\s*(?:以|之)?外", question[right:],
        )):
            excluded.append((left - 1, right + outside.end()))
    return excluded


def _within_spans(start, end, spans):
    return any(left <= start and end <= right for left, right in spans)


def _sensitive_context(question, catalog, guard):
    reason, mentions = _sensitive_mentions(question, catalog, guard)
    excluded = _excluded_sensitive_spans(question, mentions)
    clauses = list(re.finditer(r"[^，。；？！,;?!\n]+", question))
    for start, end in mentions:
        if _within_spans(start, end, excluded):
            continue
        clause = next((part for part in clauses if part.start() <= start < part.end()), None)
        if not clause:
            continue
        before = question[clause.start():start]
        after = question[end:clause.end()]
        if re.search(rf"(?:{_OUTPUT_VERB}).{{0,32}}$", before) or re.match(
            rf"\s*(?:的)?\s*(?:明细|清单|列表|(?:(?:请|也|需要|帮我|能否|能不能|能|可否|可以)\s*)?(?:{_OUTPUT_VERB}))",
            after,
        ):
            return reason, mentions, excluded
        if re.search(r"明细\s*(?:中(?:的)?|里的?|包括|含)?\s*$", before):
            return reason, mentions, excluded
        if not after.strip() and (not before.strip() or (
            re.search(r"(?:方式|明细|清单|列表)$", question[start:end])
            and re.fullmatch(r"[\w]{1,10}\s*", before) and not _POLICY_CUE.search(before)
        )):
            return reason, mentions, excluded
    return None, mentions, excluded


def _remove_excluded_sensitive(checklist, catalog, guard):
    sensitive = effective_sensitive_columns(entities_path=catalog.catalog_dir / "entities.json")

    def excluded(raw):
        return isinstance(raw, str) and bool(_sensitive_mentions(raw, catalog, guard)[1])

    def keep(item):
        field = item.get("field")
        table, _, column = field.casefold().rpartition(".") if isinstance(field, str) else ("", "", "")
        return not (excluded(field) or (table, column) in sensitive or ("*", column) in sensitive
                    or not column and excluded(item.get("raw_text")))

    checklist["unmapped_terms"] = [term for term in checklist["unmapped_terms"] if not excluded(term)]
    checklist["filters"] = [item for item in checklist["filters"] if keep(item)]
    for condition in checklist["exists_conditions"]:
        if condition.get("filters"):
            condition["filters"] = [item for item in condition["filters"] if keep(item)]
