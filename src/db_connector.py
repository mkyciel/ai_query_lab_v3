from __future__ import annotations

import math
import sqlite3
from abc import ABC, abstractmethod
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
from time import monotonic
from unicodedata import normalize

if __package__:
    from .project_paths import DB_PATH, DEFAULT_AS_OF
    from .security_policy import (
        SQLExecutionError, SecurityViolationError, _ReadonlyAuthorizer,
        _open_readonly, _validate_readonly_sql, filter_sensitive_ddl,
        load_security_baseline, sql_identifier,
    )
else:
    from project_paths import DB_PATH, DEFAULT_AS_OF
    from security_policy import (
        SQLExecutionError, SecurityViolationError, _ReadonlyAuthorizer,
        _open_readonly, _validate_readonly_sql, filter_sensitive_ddl,
        load_security_baseline, sql_identifier,
    )


class QueryTimeoutError(SQLExecutionError):
    """SQL 超出执行时间上限。"""


@dataclass
class QueryContext:
    user_id: str = "local_pm"
    role: str = "analyst"
    row_filters: dict | None = None
    denied_columns: frozenset[str] = frozenset()
    as_of: str = DEFAULT_AS_OF


class DatabaseConnector(ABC):
    dialect_name: str

    @abstractmethod
    def execute_readonly(self, sql, params=None, *, max_rows=5000, timeout_seconds=12, context=None):
        """执行一条只读查询。"""

    @abstractmethod
    def get_physical_schema(self):
        """返回按表分组的物理列信息。"""

    @abstractmethod
    def get_foreign_keys(self):
        """返回物理外键关系。"""

    @abstractmethod
    def get_table_max_dates(self, time_columns_by_table, as_of=DEFAULT_AS_OF):
        """按表返回观测日及以前的最新日期。"""

    @abstractmethod
    def get_database_ddl(self, filter_sensitive=True):
        """返回数据库建表语句。"""


class _GuardedCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):
        _validate_readonly_sql(sql)
        authorizer = self.connection.readonly_authorizer
        authorizer.violation = None
        try:
            return super().execute(sql, parameters)
        except sqlite3.Error:
            if authorizer.violation:
                raise SecurityViolationError(authorizer.violation) from None
            raise

    def executemany(self, sql, seq_of_parameters):
        raise SecurityViolationError("只读连接每次只允许执行一条查询")

    def executescript(self, sql_script):
        raise SecurityViolationError("只读连接禁止执行 SQL 脚本")


class _GuardedConnection(sqlite3.Connection):
    def cursor(self):
        return super().cursor(_GuardedCursor)

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        return self.cursor().executemany(sql, seq_of_parameters)

    def executescript(self, sql_script):
        return self.cursor().executescript(sql_script)


def _translate_sqlite_error(error, *, violation=None, expired=False):
    if violation:
        return SecurityViolationError(violation)
    if expired:
        return QueryTimeoutError("查询执行超时，请缩小查询范围后重试")
    return SQLExecutionError(f"SQLite 查询执行失败（原始错误：{error}）")


def _lookup_text(value):
    text = normalize("NFKC", str(value)).casefold()
    return "".join(character if character.isalnum() else " " for character in text)


@contextmanager
def _guarded_db(db_path, *, sensitive, context, timeout_seconds):
    if context and context.row_filters:
        raise SecurityViolationError("当前连接尚未配置行级权限规则，已停止查询")
    authorizer = _ReadonlyAuthorizer(sensitive, (context.denied_columns or ()) if context else ())
    started = monotonic()
    deadline = started + timeout_seconds
    try:
        with closing(_open_readonly(db_path, factory=_GuardedConnection, timeout=timeout_seconds)) as db:
            db.create_function("lookup_text", 1, _lookup_text, deterministic=True)
            db.readonly_authorizer = authorizer
            db.set_authorizer(authorizer)
            db.set_progress_handler(lambda: monotonic() >= deadline, 1000)
            if monotonic() >= deadline:
                raise QueryTimeoutError("查询执行超时，请缩小查询范围后重试")
            yield db
            if monotonic() >= deadline:
                raise QueryTimeoutError("查询执行超时，请缩小查询范围后重试")
    except sqlite3.Error as error:
        raise _translate_sqlite_error(
            error, violation=authorizer.violation, expired=monotonic() >= deadline,
        ) from None


@contextmanager
def guarded_readonly_db(db_path=DB_PATH, *, sensitive=None, context=None):
    with _guarded_db(
        db_path,
        sensitive=sensitive,
        context=context,
        timeout_seconds=load_security_baseline()["sql_timeout_seconds"],
    ) as db:
        yield db


_SCHEMA_TABLES_SQL = """
    SELECT name, sql
    FROM sqlite_master
    WHERE type = 'table' AND name NOT GLOB 'sqlite_*'
    ORDER BY name
"""


class SQLiteConnector(DatabaseConnector):
    dialect_name = "sqlite"

    def __init__(self, db_path=DB_PATH, *, sensitive=None):
        self.db_path = db_path
        self.sensitive = None if sensitive is None else frozenset(sensitive)

    def execute_readonly(self, sql, params=None, *, max_rows=5000, timeout_seconds=12, context=None):
        if type(max_rows) is not int or max_rows < 0:
            raise SQLExecutionError("最大返回行数必须是非负整数")
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or timeout_seconds < 0 or (isinstance(timeout_seconds, float) and not math.isfinite(timeout_seconds))):
            raise SQLExecutionError("查询超时时间必须是有限的非负数")
        baseline = load_security_baseline()
        row_limit = min(max_rows, baseline["max_fetch_rows"])
        timeout = min(timeout_seconds, baseline["sql_timeout_seconds"])
        started = monotonic()
        with _guarded_db(self.db_path, sensitive=self.sensitive, context=context, timeout_seconds=timeout) as db:
            cursor = db.execute(sql, () if params is None else params)
            columns = [column[0] for column in cursor.description]
            rows = cursor.fetchmany(row_limit) if row_limit else []
            truncated = len(rows) == row_limit and cursor.fetchone() is not None

        return {
            "ok": True,
            "columns": columns,
            "rows": [list(row) for row in rows],
            "row_count": len(rows),
            "truncated": truncated,
            "elapsed_ms": int((monotonic() - started) * 1000),
        }

    @contextmanager
    def _schema_connection(self):
        try:
            with closing(_open_readonly(self.db_path)) as db:
                db.row_factory = sqlite3.Row
                yield db
        except sqlite3.Error as error:
            raise _translate_sqlite_error(error) from None

    def get_physical_schema(self):
        with self._schema_connection() as db:
            tables = db.execute(_SCHEMA_TABLES_SQL).fetchall()
            return {
                table["name"]: [
                    dict(row) for row in db.execute("SELECT * FROM pragma_table_xinfo(?)", (table["name"],))
                ]
                for table in tables
            }

    def get_unique_keys(self):
        """返回各表唯一约束所含的列，用于判断关联后是否会重复计数。"""
        with self._schema_connection() as db:
            rows = db.execute(f"""
                SELECT lower(t.name) AS table_name, i.name AS index_name, lower(c.name) AS column_name
                FROM ({_SCHEMA_TABLES_SQL}) t JOIN pragma_index_list(t.name) i ON i.origin IN ('u', 'pk')
                JOIN pragma_index_info(i.name) c ON c.name IS NOT NULL
            """).fetchall()
        keys = {}
        for row in rows:
            keys.setdefault(row["table_name"], {}).setdefault(row["index_name"], set()).add(row["column_name"])
        return {table: [frozenset(columns) for columns in indexes.values()] for table, indexes in keys.items()}

    def get_foreign_keys(self):
        with self._schema_connection() as db:
            tables = db.execute(f"SELECT name, lower(name) AS lookup_name FROM ({_SCHEMA_TABLES_SQL})").fetchall()
            primary_keys = {
                table["lookup_name"]: [
                    row["name"] for row in db.execute(
                        "SELECT name FROM pragma_table_xinfo(?) WHERE pk > 0 ORDER BY pk", (table["name"],),
                    )
                ]
                for table in tables
            }
            keys = []
            for table in tables:
                rows = db.execute(
                    'SELECT *, lower("table") AS lookup_table FROM pragma_foreign_key_list(?)', (table["name"],),
                )
                for row in rows:
                    target_column = row["to"]
                    if not target_column:
                        columns = primary_keys.get(row["lookup_table"], ())
                        if row["seq"] < len(columns):
                            target_column = columns[row["seq"]]
                    keys.append({
                        "from_table": table["name"],
                        "from_column": row["from"],
                        "to_table": row["table"],
                        "to_column": target_column,
                        "id": row["id"],
                        "seq": row["seq"],
                    })
            return keys

    def get_table_max_dates(
        self, time_columns_by_table: dict[str, str], as_of: str = DEFAULT_AS_OF,
    ) -> dict[str, str | None]:
        try:
            as_of = date.fromisoformat(as_of).isoformat()
        except (ValueError, TypeError):
            raise SQLExecutionError("观测日必须是有效的 YYYY-MM-DD 日期") from None

        latest = {}
        for table, column in time_columns_by_table.items():
            table_sql, column_sql = sql_identifier(table), sql_identifier(column)
            sql = (
                f"SELECT MAX(substr(source.{column_sql}, 1, 10)) FROM {table_sql} AS source "
                f"WHERE source.{column_sql} IS NOT NULL AND substr(source.{column_sql}, 1, 10) <= :as_of"
            )
            latest[table] = self.execute_readonly(sql, {"as_of": as_of}, max_rows=1)["rows"][0][0]
        return latest

    def get_database_ddl(self, filter_sensitive=True):
        with self._schema_connection() as db:
            statements = [row["sql"] for row in db.execute(_SCHEMA_TABLES_SQL) if row["sql"]]
        ddl = "\n".join(statement + ";" for statement in statements)
        return filter_sensitive_ddl(ddl, sensitive=self.sensitive) if filter_sensitive else ddl
