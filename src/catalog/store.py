"""从统一目录读取、检索并核对语义元数据。"""
from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from copy import deepcopy
from itertools import combinations
from pathlib import Path
from threading import RLock
from unicodedata import normalize

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

if __package__ == "src.catalog":
    from ..db_connector import SQLiteConnector
    from ..project_paths import CATALOG_DIR, DEFAULT_AS_OF
    from ..security_policy import effective_sensitive_columns, is_sensitive_column
else:
    from db_connector import SQLiteConnector
    from project_paths import CATALOG_DIR, DEFAULT_AS_OF
    from security_policy import effective_sensitive_columns, is_sensitive_column


_JSON_FILES = {
    "entities": "entities.json", "relations": "relations.json", "metrics": "metrics.json",
    "values": "enums_and_cleaning.json", "policies": "policies_and_rules.json",
}
_CHUNKS = re.compile(r"^##\s+\[(DOC-[^\]\n]+)\]\s*(.+)$", re.MULTILINE)
_HAN = re.compile(r"[\u3400-\u9fff]+")
_LEXICAL = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")
_FORMULA_REF = re.compile(r"\{([a-zA-Z0-9_]+)\}")
_COVERAGE_STOPWORDS = frozenset({
    "未知", "其他", "其它", "默认", "全部", "所有", "任意", "不限",
    "unknown", "other", "others", "default", "all", "any", "none", "null", "yes", "no", "n/a",
})


def _fill_table_defaults(name, table):
    """为物理表及其字段补齐目录读取契约。"""
    table["table"] = name
    table.setdefault("default_time_field", None)
    for key in ("primary_key", "source_aliases", "search_aliases"):
        if table.get(key) is None:
            table[key] = []
    for column, field in table["fields"].items():
        for key, default in (
            ("column", column), ("table", name), ("status", "active"), ("exposed", True),
            ("sensitive", False), ("business_name", column), ("description", ""),
            ("short_aliases", []), ("time_aliases", []),
        ):
            if field.get(key) is None:
                field[key] = default


def _text(value):
    return re.sub(r"\s+", "", normalize("NFKC", str(value)).casefold())


def _has_term(term, target):
    if not term:
        return False
    if re.fullmatch(r"[a-z0-9_]+", term):
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])", target))
    return term in target


def _grams(value):
    return {span[index:index + n] for span in _HAN.findall(value) for n in (2, 3)
            for index in range(len(span) - n + 1)}


def _score(query, terms, names, body=""):
    query_grams = _grams(query)
    query_words = set(_LEXICAL.findall(query))
    best = 0.0
    for name in names:
        target = _text(name)
        if not target:
            continue
        if query == target:
            return 16.0
        if _has_term(query, target) or (len(target) > 1 and _has_term(target, query)):
            best = max(best, 8.0 + min(len(query), len(target)) / max(len(query), len(target)))
        grams = _grams(target)
        if query_grams and grams:
            best = max(best, 6 * len(grams & query_grams) / max(len(grams), len(query_grams)))
        if query_words.intersection(_LEXICAL.findall(target)):
            best = max(best, 4.0)
        if target in terms:
            best = max(best, 7.8)
        elif any(_has_term(term, target) for term in terms):
            best = max(best, 7.0)
    target = _text(body)
    if _has_term(query, target):
        best = max(best, 5.0)
    if any(_has_term(term, target) for term in terms):
        best = max(best, 3.5)
    if query_grams:
        best += 2 * len(query_grams & _grams(target)) / len(query_grams)
    return best


def _rank(rows, query, terms, top_k, governed_tables=None):
    ranked = []
    for entry, names, body in rows:
        score = _score(query, terms, names, body)
        if score > 0:
            ranked.append((score, entry))
    if governed_tables is None:
        ranked.sort(key=lambda item: item[0], reverse=True)
    else:
        ranked.sort(key=lambda item: (round(item[0], 4), item[1]["table"] in governed_tables), reverse=True)
    return [dict(deepcopy(entry), score=round(score, 4)) for score, entry in ranked[:max(0, top_k)]]


def _validate_catalog(data, physical):
    entities = data["entities"]
    tables = entities["tables"]
    if any(name not in tables for scope in entities["scopes"].values() for name in scope):
        raise ValueError("entities.json 的 scopes 引用了未登记的表")

    def check_field(table, column, location):
        if table not in tables or column not in tables[table]["fields"]:
            raise ValueError(f"{location} 引用了未登记的列 {table}.{column}")

    for table, entry in tables.items():
        fields = entry["fields"]
        if physical is not None:
            columns = {col["name"] for col in physical.get(table, [])}
            if columns != fields.keys() or table not in physical:
                raise ValueError(f"entities.json 的表 {table} 与物理库列清单不一致")
            for column in physical[table]:
                name = column["name"]
                field = fields[name]
                expected = (column["type"], not bool(column["notnull"]), column["pk"], column["dflt_value"])
                if tuple(field[key] for key in ("type", "nullable", "primary_key", "default")) != expected:
                    raise ValueError(f"entities.json 的列 {table}.{name} 与物理库属性不一致")
        for column in (*entry.get("primary_key", []), entry.get("default_time_field")):
            if column:
                check_field(table, column, "entities.json")
        for field in fields.values():
            for key in ("replaced_by", "rollup_parent"):
                if field.get(key):
                    check_field(table, field[key], "entities.json")
    if physical is not None and physical.keys() != tables.keys():
        raise ValueError("entities.json 的表清单与物理库不一致")
    for item in data["relations"]["relations"]:
        source, target = item["from_table"], item["to_table"]
        location = f"relations.json 的关联 {item['relation_id']}"
        if source not in tables or target not in tables:
            raise ValueError(f"{location} 引用了未登记的表")
        for pair in item["join_columns"]:
            check_field(source, pair["from_column"], location)
            check_field(target, pair["to_column"], location)
        if item.get("time_field"):
            check_field(source, item["time_field"], location)
        if item.get("valid_interval"):
            for key in ("valid_from", "valid_to"):
                check_field(target, item["valid_interval"][key], location)
    for qualified in data["values"]["enums"]:
        check_field(*qualified.split(".", 1), "enums_and_cleaning.json")
    for rule in data["values"]["cleaning_rules"]:
        check_field(rule["table"], rule["field"], "enums_and_cleaning.json")
    seen = set()
    for metric in data["metrics"]["metrics"]:
        metric_id = metric["metric_id"]
        location = f"metrics.json 的指标 {metric_id}"
        if metric_id in seen or not _metric_tables(metric) <= tables.keys():
            raise ValueError(f"{location} 重复或引用了未登记的表")
        seen.add(metric_id)
        if metric.get("default_time_field"):
            check_field(*metric["default_time_field"].split(".", 1), location)


def _metric_tables(metric, *, include_source=False):
    tables = set(metric.get("primary_tables") or ()) | set(metric.get("sql_tables") or ())
    if include_source and (source := metric.get("source_table")):
        tables.add(source)
    return tables


def _reverse_relation(item):
    reverse = dict(item, from_table=item["to_table"], to_table=item["from_table"],
                   from_column=item["to_column"], to_column=item["from_column"],
                   join_columns=[{"from_column": pair["to_column"], "to_column": pair["from_column"]}
                                 for pair in item["join_columns"]])
    cardinality = item["cardinality"]
    if ":" in cardinality:
        reverse["cardinality"] = ":".join(reversed(cardinality.split(":")))
        if reverse["cardinality"].endswith(":N"):
            reverse["fanout_risk"] = True
    return reverse


def _predicates(node):
    """遍历合取条件，避免把析取或取反的条件误认作固定口径。"""
    if isinstance(node, (exp.Paren, exp.Where)):
        yield from _predicates(node.this)
    elif isinstance(node, exp.And):
        yield from _predicates(node.left)
        yield from _predicates(node.right)
    elif isinstance(node, exp.EQ):
        for column, value in ((node.left, node.right), (node.right, node.left)):
            if isinstance(column, exp.Column) and isinstance(value, exp.Literal):
                yield column, value, node
    elif isinstance(node, exp.In) and len(node.expressions) == 1:
        if isinstance(node.this, exp.Column) and isinstance(node.expressions[0], exp.Literal):
            yield node.this, node.expressions[0], node


def _metric_predicates(metric, sections=("base_where", "formula", "custom_sql")):
    default_table = metric.get("source_table")
    for section in sections:
        expressions = metric.get(section) or []
        if isinstance(expressions, str):
            expressions = [expressions]
        for expression in expressions:
            try:
                tree = sqlglot.parse_one(expression, read="sqlite")
            except SqlglotError:
                continue
            if section != "custom_sql":
                for column, value, predicate in _predicates(tree):
                    yield section, column, value, predicate, column.table or default_table
                continue
            for select in tree.find_all(exp.Select):
                from_clause = select.args.get("from_") or select.args.get("from")
                joins = select.args.get("joins") or []
                sources = [root.this for root in (from_clause, *joins) if root is not None]
                aliases = {source.alias_or_name: source.name for source in sources if isinstance(source, exp.Table)}
                sole_table = next(iter(aliases.values())) if len(sources) == len(aliases) == 1 else None
                conditions = [select.args.get("where")]
                conditions.extend(join.args.get("on") for join in joins)
                for condition in conditions:
                    for column, value, predicate in _predicates(condition):
                        yield section, column, value, predicate, aliases.get(column.table) if column.table else sole_table


class CatalogStore:
    """按作用域提供目录视图，目录更新后自动重载。"""

    def __init__(self, catalog_dir=CATALOG_DIR, db_connector=None, scope="all", distractor_tables=None):
        self.catalog_dir = Path(catalog_dir)
        self.db_connector = db_connector if db_connector is not None else SQLiteConnector()
        self.scope = scope
        self._check_physical = db_connector is not None or self.catalog_dir.resolve() == CATALOG_DIR.resolve()
        self._distractors = deepcopy(distractor_tables or {})
        self._lock = RLock()
        self._signature = None
        self._dates = {}
        self.reload_if_changed()
        self.get_scope_tables()

    def reload_if_changed(self):
        """文件变化时加载并校验整套目录，失败时报告出错位置。"""
        with self._lock:
            files = [*_JSON_FILES.values(), "handbook.md"]
            try:
                signature = tuple((stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
                                  for stat in ((self.catalog_dir / name).stat() for name in files))
            except OSError as error:
                raise ValueError(f"无法读取统一语义目录（{error}）") from error
            if signature == self._signature:
                return False
            data = {}
            for key, name in _JSON_FILES.items():
                try:
                    data[key] = json.loads((self.catalog_dir / name).read_text(encoding="utf-8"))
                except (ValueError, OSError) as error:
                    raise ValueError(f"无法读取目录文件 {name}（{error}）") from error
            try:
                handbook = (self.catalog_dir / "handbook.md").read_text(encoding="utf-8")
                physical = self.db_connector.get_physical_schema() if self._check_physical else None
                _validate_catalog(data, physical)
                sensitive = effective_sensitive_columns(data["entities"])
                entries = data["entities"]["tables"] | {
                    name: {"table": name, "fields": {}, **entry}
                    for name, entry in self._distractors.items() if name not in data["entities"]["tables"]
                }
                for name, entry in entries.items():
                    entries[name] = self._visible_table(name, entry, sensitive)
            except (KeyError, TypeError, AttributeError) as error:
                raise ValueError(f"统一语义目录结构无效（{error}）") from error
            matches = list(_CHUNKS.finditer(handbook))
            data["chunks"] = [
                {"doc_id": match[1], "title": match[2].strip(),
                 "content": handbook[match.end():matches[index + 1].start() if index + 1 < len(matches) else None].strip()}
                for index, match in enumerate(matches)
            ]
            data["tables"] = entries
            data["metric_index"] = {metric["metric_id"]: metric for metric in data["metrics"]["metrics"]}
            self._data = data
            self._signature = signature
            self._dates.clear()
            return True

    @staticmethod
    def _visible_table(name, entry, sensitive):
        result = deepcopy(entry)
        _fill_table_defaults(name, result)
        fields = result["fields"]
        hidden = {column for column, field in fields.items()
                  if field.get("sensitive") or field.get("status") == "sensitive"
                  or is_sensitive_column(name, column, sensitive=sensitive)}
        result["fields"] = {column: field for column, field in fields.items() if column not in hidden}
        result["deprecated_fields"] = [
            {"column": column, "replaced_by": field.get("replaced_by")}
            for column, field in result["fields"].items() if field.get("status") == "deprecated"
        ]
        for field in result["fields"].values():
            for key in ("replaced_by", "rollup_parent"):
                if field.get(key) in hidden:
                    field[key] = None
        for field in result["deprecated_fields"]:
            if field["replaced_by"] in hidden:
                field["replaced_by"] = None
        if result.get("default_time_field") in hidden:
            result["default_time_field"] = None
        result["primary_key"] = [key for key in result["primary_key"] if key not in hidden]
        if "field_relationships" in result:
            result["field_relationships"] = [rule for rule in result["field_relationships"]
                                             if not hidden.intersection(rule.get("fields", []))]
        return result

    def get_scope_tables(self, scope=None):
        self.reload_if_changed()
        name = self.scope if scope is None else scope
        tables = self._data["entities"]["scopes"].get(name)
        if tables is None:
            raise ValueError(f"目录中不存在作用域 {name}")
        return list(dict.fromkeys([*tables, *(name for name in self._distractors
                                             if name not in self._data["entities"]["tables"])]))

    def get_table(self, table_name):
        return deepcopy(self._data["tables"].get(table_name)) if table_name in self.get_scope_tables() else None

    def list_tables(self, scope=None):
        return [deepcopy(self._data["tables"][name]) for name in self.get_scope_tables(scope)]

    def get_field(self, table_name, column_name):
        table = self.get_table(table_name)
        field = table["fields"].get(column_name) if table else None
        official = self._data["entities"]["tables"].get(table_name)
        if field is not None and official is not None and "table" not in official["fields"].get(column_name, {}):
            # 正式字段的单项读取沿用原记录形态，表视图和干扰字段提供完整定位信息。
            field.pop("table", None)
        return field

    def get_metric(self, metric_id):
        allowed = set(self.get_scope_tables())
        metric = self._data["metric_index"].get(metric_id)
        return deepcopy(metric) if metric is not None and _metric_tables(metric) <= allowed else None

    def list_metrics(self, scope=None):
        allowed = set(self.get_scope_tables(scope))
        return [deepcopy(metric) for metric in self._data["metric_index"].values() if _metric_tables(metric) <= allowed]

    def get_table_max_dates(self, as_of=DEFAULT_AS_OF):
        with self._lock:
            tables = self.get_scope_tables()
            if as_of not in self._dates:
                time_columns = {}
                roles = self._data["policies"].get("latest_date_roles")
                for name in tables:
                    entry = self._data["entities"]["tables"].get(name)
                    if entry is None:
                        continue
                    if not entry.get("default_time_field") and any(
                        field.get("time_role") == "effective" for field in entry["fields"].values()
                    ):
                        continue
                    table = self._data["tables"][name]
                    fields = table["fields"]
                    explicit = table.get("default_time_field")
                    if explicit and fields[explicit].get("status") == "active":
                        time_columns[name] = explicit
                        continue
                    candidates = [
                        (column, field["time_role"]) for column, field in fields.items()
                        if field.get("status") == "active" and field.get("time_role") not in (None, "technical", "expiry")
                    ]
                    if roles is not None:
                        candidates = sorted((pair for pair in candidates if pair[1] in roles),
                                            key=lambda pair: roles.index(pair[1]))
                    else:
                        candidates.sort(key=lambda pair: pair[1] != "snapshot")
                    if candidates:
                        time_columns[name] = candidates[0][0]
                self._dates[as_of] = self.db_connector.get_table_max_dates(time_columns, as_of)
            return {name: self._dates[as_of].get(name) for name in tables}

    def collect_coverage_vocabulary(self, scope: str | None = None) -> dict:
        """从指定作用域的可见目录字段提取覆盖检查词表。"""
        enum_terms, dimension_terms = [], []
        table_and_time_terms = set()
        with self._lock:
            for table in self.list_tables(scope):
                name = table["table"]
                table_and_time_terms.update(term for term in (
                    table.get("name"), *table.get("source_aliases", [])
                ) if term)
                for column, field in table["fields"].items():
                    if not field.get("exposed", True):
                        continue
                    location = {"table": name, "column": column}
                    role = field.get("semantic_role")
                    business_name = field.get("business_name")
                    if (role == "dimension" and field.get("status") == "active"
                            and field.get("review_status") != "inactive"):
                        terms = dict.fromkeys((business_name, *field.get("short_aliases", [])))
                        dimension_terms.extend({"term": term, **location, "semantic_role": role}
                                               for term in terms if term)
                    if role == "time" or field.get("time_role"):
                        table_and_time_terms.update(term for term in (
                            column, business_name, *field.get("time_aliases", [])
                        ) if term)
                    values = self._data["values"]["enums"].get(f"{name}.{column}", {})
                    for code, value in values.items():
                        terms = dict.fromkeys(term.strip() for term in (
                            value["label"], *value.get("aliases", [])
                        ) if term)
                        for term in terms:
                            normalized = _text(term)
                            if len(normalized) > 1 and normalized not in _COVERAGE_STOPWORDS:
                                enum_terms.append({"term": term, **location, "code": code})
            synonym_groups = deepcopy(self._data["policies"].get("synonym_groups", []))
        return {"enum_terms": enum_terms, "dimension_terms": dimension_terms,
                "table_and_time_terms": table_and_time_terms, "synonym_groups": synonym_groups}

    def _synonyms(self, query):
        return tuple(dict.fromkeys(
            term for group in self._data["policies"].get("synonym_groups", [])
            if any(_has_term(_text(alias), query) for alias in group)
            for term in map(_text, group) if term
        ))

    def search(self, query, types=("table", "field", "metric", "enum"), top_k=8, scope=None):
        """融合名称、别名、同义词与中文二元组、三元组检索目录。"""
        allowed = self.get_scope_tables(scope)
        tables = self._data["tables"]
        query = _text(query)
        results = {kind: [] for kind in ("tables", "fields", "metrics", "enums")}
        if not query:
            return results
        terms = self._synonyms(query)
        rows = defaultdict(list)
        metrics = self.list_metrics(scope) if any(kind in types for kind in ("table", "field", "metric")) else []
        governed_tables = {table for metric in metrics for table in _metric_tables(metric, include_source=True)}
        governed_tables.update(edge[key] for edge in self._data["relations"]["relations"]
                               for key in ("from_table", "to_table"))
        for name in allowed:
            table = tables[name]
            table_names = [name, table.get("name", ""), *table.get("source_aliases", []), *table.get("search_aliases", [])]
            rows["table"].append(({key: value for key, value in table.items() if key != "fields"},
                                  table_names, table.get("description", "")))
            for column, field in table["fields"].items():
                if field.get("status") == "deprecated" or not field.get("exposed", True):
                    continue
                names = [column, f"{name}.{column}", field.get("business_name", ""),
                         *field.get("short_aliases", []), *field.get("time_aliases", [])]
                rows["field"].append((dict(field, table=name), names, field.get("description", "")))
                for code, entry in self._data["values"]["enums"].get(f"{name}.{column}", {}).items():
                    rows["enum"].append((dict(entry, table=name, column=column, code=code),
                                         [code, entry["label"], *entry["aliases"]], " ".join(names)))
        if "metric" in types:
            rows["metric"] = [(metric, [metric["metric_id"], metric["name"], *metric.get("aliases", [])],
                               metric.get("business_definition", "")) for metric in metrics]
        for kind in types:
            if kind + "s" in results:
                governance = governed_tables if kind in ("table", "field") else None
                results[kind + "s"] = _rank(rows[kind], query, terms, top_k, governance)
        return results

    def find_join_paths(self, tables, max_hops=3, scope=None):
        """对每对输入表返回最短的已登记连接路径。"""
        allowed = set(self.get_scope_tables(scope))
        relations = self._data["relations"]["relations"]
        visible = self._data["tables"]
        graph = defaultdict(dict)
        for item in relations:
            source, target = item["from_table"], item["to_table"]
            if source not in allowed or target not in allowed or not item["join_columns"]:
                continue
            pairs = item["join_columns"]
            left, right = visible[source]["fields"], visible[target]["fields"]
            interval = item.get("valid_interval")
            if (any(pair["from_column"] not in left or pair["to_column"] not in right for pair in pairs)
                or (item.get("time_field") and item["time_field"] not in left)
                or (interval and any(interval[key] not in right for key in ("valid_from", "valid_to")))):
                continue
            edge = item
            if interval:
                edge = dict(item, time_table=source, valid_interval_table=target)
            graph[source].setdefault(target, []).append(edge)
        for source, neighbors in list(graph.items()):
            for target, items in list(neighbors.items()):
                if source not in graph[target]:
                    graph[target][source] = [_reverse_relation(item) for item in items]
        paths = []
        for source, target in combinations(dict.fromkeys(tables), 2):
            if source not in allowed or target not in allowed:
                continue
            queue = deque([(source, [])])
            visited = {source}
            while queue:
                current, steps = queue.popleft()
                if current == target:
                    paths.append({
                        "from_table": source, "to_table": target, "steps": steps,
                        "fanout_warnings": [step["fanout_note"] for step in steps if step.get("fanout_risk")],
                        "scd2_rules": [
                            {"relation_id": step["relation_id"], "time_field": step["time_field"],
                             "time_table": step["time_table"], "valid_interval_table": step["valid_interval_table"],
                             "valid_interval": step["valid_interval"]}
                            for step in steps if step.get("valid_interval")
                        ],
                    })
                    break
                if len(steps) >= max_hops:
                    continue
                for neighbor, edges in graph[current].items():
                    if neighbor in visited:
                        continue
                    visited.add(neighbor)
                    # 有时点约束时优先使用显式时点关系。
                    edge = max(edges, key=lambda item: bool(item.get("valid_interval")))
                    queue.append((neighbor, [*steps, edge]))
        return deepcopy(paths)

    def get_enum_and_cleaning(self, table_name, column_name):
        if self.get_field(table_name, column_name) is None:
            return {"enums": {}, "cleaning_rules": []}
        data = self._data["values"]
        return deepcopy({
            "enums": data["enums"].get(f"{table_name}.{column_name}", {}),
            "cleaning_rules": [rule for rule in data["cleaning_rules"]
                               if rule["table"] == table_name and rule["field"] == column_name],
        })

    def _resolved_metric_predicates(self, metric, *, base_only=False):
        predicates = _metric_predicates(metric, ("base_where",)) if base_only else _metric_predicates(metric)
        for section, column, literal, predicate, table in predicates:
            possible_tables = {table} if table else _metric_tables(metric)
            possible_tables = {name for name in possible_tables
                               if column.name in self._data["tables"].get(name, {}).get("fields", {})}
            if len(possible_tables) == 1:
                yield section, column, literal, predicate, next(iter(possible_tables))

    def _composite_predicates(self, metric):
        yield from self._resolved_metric_predicates(metric, base_only=True)
        if metric.get("compose_mode") == "ratio":
            references = [metric.get("numerator_id"), metric.get("denominator_id")]
        else:
            references = _FORMULA_REF.findall(metric.get("formula") or "")
        components = [self._data["metric_index"].get(ref) for ref in dict.fromkeys(references)]
        if not components or any(component is None for component in components):
            return
        common = None
        for component in components:
            predicates = {
                (table, column.name, literal): ("各分项共有的 base_where", column, literal, predicate, table)
                for _, column, literal, predicate, table in self._resolved_metric_predicates(component, base_only=True)
            }
            common = predicates if common is None else {
                key: evidence for key, evidence in common.items() if key in predicates
            }
            if not common:
                return
        yield from common.values()

    def check_term_in_metric_definition(self, metric_id, raw_text, field=None, value=None):
        """依据字段、取值和指标卡固定口径返回可追溯的证据。"""
        metric = self.get_metric(metric_id)
        missing = {"covered": False, "evidence": "指标卡没有可核实的固定口径证据"}
        if metric is None or not (_text(raw_text or "") or value is not None):
            return missing
        raw = _text(raw_text or "")
        field_table, _, field_name = (field or "").rpartition(".")
        field_name = field_name.casefold()
        pending = deque([metric])
        seen = set()
        while pending:
            item = pending.popleft()
            item_id = item["metric_id"]
            if item_id in seen:
                continue
            seen.add(item_id)
            composite = item.get("compose_mode") in {"ratio", "formula"}
            predicates = self._composite_predicates(item) if composite else self._resolved_metric_predicates(item)
            for section, column, literal, predicate, table in predicates:
                name = column.name.casefold()
                if (field_name and field_name != name) or (field_table and field_table.casefold() != table.casefold()):
                    continue
                enum = self._data["values"]["enums"].get(f"{table}.{column.name}", {}).get(str(literal.this), {})
                terms = {_text(term) for term in (literal.this, enum.get("label", ""), *enum.get("aliases", []))}
                terms.discard("")
                if value is not None:
                    matched = _text(value) in terms
                else:
                    matched = raw in terms
                if matched:
                    sql = predicate.sql(dialect="sqlite")
                    return {"covered": True, "evidence": f"指标 {item_id} 的 {section} 固定条件：{sql}"}
            if composite:
                continue
            if not field and value is None and raw:
                for key in ("name", "aliases", "business_definition"):
                    entries = item.get(key) or []
                    if isinstance(entries, str):
                        entries = [entries]
                    for entry in entries:
                        text = _text(entry)
                        if raw == text or (key == "business_definition" and len(raw) >= 2 and _has_term(raw, text)):
                            return {"covered": True, "evidence": f"指标 {item_id} 的{_METRIC_TEXT_LABELS[key]}：{entry}"}
            dependencies = [*item.get("depends_on", []), item.get("numerator_id"), item.get("denominator_id")]
            pending.extend(self._data["metric_index"][ref] for ref in dependencies
                           if ref in self._data["metric_index"] and ref not in seen)
        return missing

    def search_policy_docs(self, query, top_k=4):
        self.reload_if_changed()
        query = _text(query)
        if not query:
            return []
        return _rank(((item, [item["doc_id"], item["title"]], item["content"]) for item in self._data["chunks"]),
                     query, self._synonyms(query), top_k)


_METRIC_TEXT_LABELS = {"name": "名称", "aliases": "别名", "business_definition": "业务定义"}
