"""从统一目录读取、检索并核对语义元数据。"""
from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from contextlib import nullcontext
from copy import deepcopy
from datetime import date, datetime
from heapq import nlargest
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
    from ..security_policy import SQLExecutionError, effective_sensitive_columns, is_sensitive_column, sql_identifier
else:
    from db_connector import SQLiteConnector
    from project_paths import CATALOG_DIR, DEFAULT_AS_OF
    from security_policy import SQLExecutionError, effective_sensitive_columns, is_sensitive_column, sql_identifier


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


def _handbook_sections(handbook):
    matches = list(_CHUNKS.finditer(handbook))
    return [
        {"doc_id": match[1], "title": match[2].strip(),
         "content": handbook[match.end():matches[index + 1].start() if index + 1 < len(matches) else None].strip()}
        for index, match in enumerate(matches)
    ]


FIELD_STATUSES = frozenset({"active", "sensitive", "deprecated", "hidden"})
TIME_GRAINS = frozenset({"date", "timestamp", "month"})


def explicit_table_aliases(table):
    """区分指向数据源的名称与仅供业务检索的关键词。"""
    aliases = table.get("aliases") or ()
    name = table["table"]
    if table.get("usage_scope") == "explicit_only":
        return tuple(dict.fromkeys((name, *aliases)))
    return tuple(dict.fromkeys((name, *(alias for alias in aliases
                                      if re.search(r"(?:表|台账|日报|周报|月报|年报)$", alias)))))


def is_time_field(field):
    return bool(field and (field.get("semantic_role") == "time" or field.get("time_grain")))


def is_business_time(field):
    return is_time_field(field) and not field.get("is_technical_time")


def is_validity_column(table, column):
    interval = (table or {}).get("validity_interval") or {}
    return column in (interval.get("valid_from"), interval.get("valid_to"))


def field_primary_key(fields):
    return sorted((name for name, field in fields.items() if field.get("primary_key")),
                  key=lambda name: fields[name]["primary_key"])


def _derive_field_access(field):
    status = field.get("status", "active")
    field["sensitive"] = status == "sensitive"
    field["exposed"] = status not in {"sensitive", "hidden"}


def _fill_table_defaults(name, table):
    """为物理表及其字段补齐目录读取契约。"""
    table["table"] = name
    table.setdefault("default_time_field", None)
    if table.get("aliases") is None:
        table["aliases"] = []
    if table.get("primary_key") is None:
        table["primary_key"] = field_primary_key(table["fields"])
    notes = table.get("notes") or []
    table["notes"] = [{"text": note} if isinstance(note, str) else note
                      for note in ([notes] if isinstance(notes, str) else notes)]
    for column, field in table["fields"].items():
        for key, default in (
            ("column", column), ("table", name), ("status", "active"),
            ("business_name", column), ("description", ""), ("aliases", []), ("primary_key", 0),
            ("is_technical_time", False), ("clarify_on_ambiguity", False),
        ):
            if field.get(key) is None:
                field[key] = default
        _derive_field_access(field)


def infer_time_grain(connector, table, column):
    """用固定数量的非空值识别 ISO 时间粒度，符合格式的样本不足时返回空值。"""
    name = sql_identifier(column)
    limit = 30
    sql = f"SELECT {name} FROM {sql_identifier(table)} WHERE {name} IS NOT NULL LIMIT {limit}"
    rows = connector.execute_readonly(sql, max_rows=limit, timeout_seconds=5)["rows"]
    grains = defaultdict(int)
    for (raw,) in rows:
        value = str(raw).strip()
        try:
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
                date.fromisoformat(value + "-01")
                grains["month"] += 1
            elif re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                date.fromisoformat(value)
                grains["date"] += 1
            elif re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}", value):
                value = re.sub(r"(\.[0-9]+)", lambda match: "." + match[0][1:7].ljust(6, "0"), value)
                value = re.sub(r"([+-][0-9]{2})([0-9]{2})$", r"\1:\2", value)
                datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
                grains["timestamp"] += 1
        except ValueError:
            continue
    best = max(grains, key=grains.get, default=None)
    return best if best and sum(grains.values()) * 5 >= len(rows) * 4 else None


def cleaning_targets(rule):
    return rule.get("targets", [])


def cleaning_value_map(value_map):
    if isinstance(value_map, dict):
        rows = value_map.items()
    elif isinstance(value_map, list):
        if any(not isinstance(row, dict) or set(row) != {"dirty", "code"} for row in value_map):
            raise ValueError("清洗映射行须提供脏值和标准码")
        rows = ((row["dirty"], row["code"]) for row in value_map)
    else:
        raise ValueError("清洗映射须为对象或映射行列表")
    result, normalized = {}, {}
    for dirty, code in rows:
        if not isinstance(dirty, str) or not isinstance(code, str) or not code.strip():
            raise ValueError("清洗脏值须为文本，标准码须为非空文本")
        # 与 SQLite 的 lower(trim(...)) 对齐。
        key = dirty.strip(" \t\n\r\v\f").translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"))
        if normalized.setdefault(key, code) != code:
            raise ValueError(f"清洗脏值「{dirty}」规范化后对应多个标准码")
        result[dirty] = code
    if not result:
        raise ValueError("标准码清洗须至少提供一条映射")
    return result


def cleaning_expression(rule, replacement):
    """将表达式中的首个目标字段或通用占位列 col 替换为当前字段。"""
    tree = sqlglot.parse_one(rule["expression"], read="sqlite")
    source = rule["targets"][0]["field"].casefold()
    return tree.transform(lambda node: replacement.copy() if isinstance(node, exp.Column)
                          and not node.table and node.name.casefold() in {source, "col"} else node)


def enum_dict_references(tables):
    references = defaultdict(list)
    for table, entry in tables.items():
        for column, field in entry["fields"].items():
            if identifier := field.get("enum_dict_id"):
                references[identifier].append({"table": table, "field": column})
    return references


def _resolve_enum_values(values, tables):
    result = dict(values.get("enums", {}))
    for identifier, references in enum_dict_references(tables).items():
        entries = values["enum_dicts"][identifier]["values"]
        for ref in references:
            result[f'{ref["table"]}.{ref["field"]}'] = entries
    return result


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


_COUNT_UNITS = "笔人次条个件张项户单期"
_MEASURE_CUES = {
    "people": r"(?:多少|几)[人户](?!次)|[人户]数(?!额|据)",
    "records": r"(?:多少|几)(?:人次|[笔次条件张单期])|[笔次条件张单期]数(?!额|据)",
    "count": r"(?:多少|几)[个项](?!月)|[个项]数(?!额|据)",
    "amount": r"(?:多少|几)[百千万亿]*[钱元]|金额",
}


def measure_kind(raw, question=""):
    """识别原文要求统计人数、笔数还是金额。清单只摘录对象名时，补看问句中紧邻的量词。"""
    raw, question = _text(raw or ""), _text(question)
    _, found, after = question.partition(raw) if raw else ("", "", "")
    if found and (asked := re.match(r"(?:的)?(?:一共|总共|合计)?(?:有|是)?((?:多少|几).{1,3})", after)):
        raw += asked[1]
    kinds = [kind for kind, cue in _MEASURE_CUES.items() if re.search(cue, raw)]
    return kinds[0] if len(kinds) == 1 else None


def unit_kind(unit):
    unit = re.sub(r"^[百千万亿]+", "", unit or "")
    if unit.startswith("元"):
        return "amount"
    return ("people" if unit in "人户" else "records" if unit in "笔次条件张单期" else None) if len(unit) == 1 else None


def measure_conflict(asked, actual):
    """金额与数量、人数与笔数不能互相替代。「个」「项」没有指明对象，只与金额冲突。"""
    return bool(asked and actual and asked != actual and ("count" not in (asked, actual) or "amount" in (asked, actual)))


def _search_text(value):
    normalized = _text(value)
    return normalized, frozenset(_LEXICAL.findall(normalized)), frozenset(_grams(normalized))


def _search_row(entry, names, body, tables):
    return entry, tuple(_search_text(name) for name in names if name), _search_text(body), tables


def _contains(term, words, text):
    # 先排除没有子串交集的候选，英文单词仍按完整词匹配。
    return term in text and (not term.isascii() or not _LEXICAL.fullmatch(term) or term in words)


class _SearchScoring:
    def __init__(self, query, terms):
        self.text, self.words, self.grams = query
        self.terms = terms
        self.term_set = frozenset(terms)
        self.names = {}
        self.bodies = {}

    def score(self, names, body):
        best = 0.0
        for name in names:
            target = name[0]
            if target == self.text:
                return 16.0
            score = self.names.get(target)
            if score is None:
                score = self.names[target] = self.name_score(*name)
            best = max(best, score)
        target = body[0]
        scores = self.bodies.get(target)
        if scores is None:
            scores = self.bodies[target] = self.body_scores(*body)
        base, overlap = scores
        return max(best, base) + overlap

    def name_score(self, target, words, grams):
        if (_contains(self.text, words, target)
                or len(target) > 1 and _contains(target, self.words, self.text)):
            return 8.0 + min(len(self.text), len(target)) / max(len(self.text), len(target))
        if target in self.term_set:
            return 7.8
        if any(_contains(term, words, target) for term in self.terms):
            return 7.0
        overlap = 6 * len(grams & self.grams) / max(len(grams), len(self.grams)) if grams and self.grams else 0.0
        return max(overlap, 4.0) if not self.words.isdisjoint(words) else overlap

    def body_scores(self, target, words, grams):
        base = 0.0
        if _contains(self.text, words, target):
            base = 5.0
        elif any(_contains(term, words, target) for term in self.terms):
            base = 3.5
        overlap = 2 * len(self.grams & grams) / len(self.grams) if self.grams else 0.0
        return base, overlap


def _index_features(text, words):
    return {*(("word", word) for word in words), *zip(text, text[1:])}


def _search_postings(rows):
    postings = defaultdict(list)
    for index, (_, names, body, _) in enumerate(rows):
        features = set()
        for text, words, _ in (*names, body):
            features.update(_index_features(text, words))
            features.update(text)
        for key in features:
            postings[key].append(index)
    return dict(postings)


def _catalog_search_rows(data):
    rows = defaultdict(list)
    for name, table in data["tables"].items():
        tables = frozenset({name})
        names = [name, table.get("name") or name, *(table.get("aliases") or ())]
        rows["table"].append(_search_row({key: value for key, value in table.items() if key != "fields"},
                                         names, table.get("description") or "", tables))
        for column, field in table["fields"].items():
            if field.get("status") == "deprecated" or not field.get("exposed", True):
                continue
            names = [column, f"{name}.{column}", field.get("business_name") or column,
                     *(field.get("aliases") or ())]
            rows["field"].append(_search_row(field, names, field.get("description") or "", tables))
            for code, entry in data["values"]["enums"].get(f"{name}.{column}", {}).items():
                rows["enum"].append(_search_row(dict(entry, table=name, column=column, code=code),
                                                [code, entry.get("label") or code, *(entry.get("aliases") or ())],
                                                " ".join(names), tables))
    for metric in data["metrics"]["metrics"]:
        identifier = metric["metric_id"]
        names = [identifier, metric.get("name") or identifier, *(metric.get("aliases") or ())]
        rows["metric"].append(_search_row(metric, names, metric.get("business_definition") or "",
                                         _metric_tables(metric, include_source=True)))
    return dict(rows)


def _validate_validity_interval(interval, table, fields):
    """核对表级有效期登记。有效期列、两端是否含当天和空值含义都由目录说明。"""
    if interval is None:
        return
    location = f"表 {table} 的有效期"
    flags = ("from_inclusive", "to_inclusive", "open_end_null")
    if not isinstance(interval, dict) or interval.keys() != {"valid_from", "valid_to", *flags}:
        raise ValueError(f"{location}须登记生效列、失效列、两端是否含当天和失效列为空的含义")
    start, end = interval["valid_from"], interval["valid_to"]
    if start == end or any(not isinstance(column, str) or column not in fields for column in (start, end)):
        raise ValueError(f"{location}的生效列和失效列须为本表两个不同的字段")
    if any(type(interval[key]) is not bool for key in flags):
        raise ValueError(f"{location}的边界和空值标记须为布尔值")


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
            has_physical_pk = any(column["pk"] for column in physical[table])
            for column in physical[table]:
                name = column["name"]
                field = fields[name]
                expected = (column["type"], not bool(column["notnull"]))
                if ((field["type"], field["nullable"]) != expected
                        or has_physical_pk and field.get("primary_key", 0) != column["pk"]):
                    raise ValueError(f"entities.json 的列 {table}.{name} 与物理库属性不一致")
        if "primary_key" in entry and entry["primary_key"] != field_primary_key(fields):
            raise ValueError(f"表 {table} 的主键与字段标记不一致")
        if column := entry.get("default_time_field"):
            check_field(table, column, "entities.json")
        for column, field in fields.items():
            if field.get("status", "active") not in FIELD_STATUSES:
                raise ValueError(f"字段 {table}.{column} 的状态无效")
        for note in entry.get("notes") or []:
            if isinstance(note, dict):
                for column in note.get("fields", []):
                    check_field(table, column, "entities.json 的表说明")
        _validate_validity_interval(entry.get("validity_interval"), table, fields)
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
        if item.get("relation_kind") == "temporal_scd2" and (
                not item.get("time_field") or not tables[target].get("validity_interval")):
            raise ValueError(f"{location}须指定源表时间字段，且目标表须登记有效期")
    values = data["values"]
    for qualified in values.get("enums", {}):
        check_field(*qualified.split(".", 1), "enums_and_cleaning.json")
    dictionaries = values.get("enum_dicts", {})
    for identifier, dictionary in dictionaries.items():
        if dictionary["dict_id"] != identifier or not isinstance(dictionary["values"], dict):
            raise ValueError(f"枚举字典 {identifier} 的编号或取值无效")
    for identifier in enum_dict_references(tables):
        if identifier not in dictionaries:
            raise ValueError(f"字段引用了未登记的枚举字典 {identifier}")
    for rule in values["cleaning_rules"]:
        location = f"清洗规则 {rule['rule_id']}"
        targets = cleaning_targets(rule)
        if not targets:
            raise ValueError(f"{location}须登记目标字段")
        mode = rule.get("mode")
        if mode == "enum_case_map":
            mapping = cleaning_value_map(rule.get("value_map"))
            fallback = rule.get("fallback")
            if fallback is not None and (not isinstance(fallback, str) or not fallback.strip()):
                raise ValueError(f"{location}的标准码兜底值须为非空文本")
            codes = set(mapping.values())
            if fallback is not None:
                codes.add(fallback)
        elif mode != "expression" or not isinstance(rule.get("expression"), str) or not rule["expression"].strip():
            raise ValueError(f"{location}的模式或 SQL 表达式无效")
        for target in targets:
            table, column = target["table"], target["field"]
            check_field(table, column, location)
            field = tables[table]["fields"][column]
            if mode == "enum_case_map" and (dict_id := field.get("enum_dict_id")):
                allowed_codes = dictionaries[dict_id]["values"]
                if codes - allowed_codes.keys():
                    raise ValueError(f"{location}使用了目标字段 {table}.{column} 字典中未登记的标准码")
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


def _relation_signature(row):
    return (row["from_table"], row["to_table"],
            tuple((pair["from_column"], pair["to_column"]) for pair in row["join_columns"]),
            row["cardinality"], row.get("relation_kind"))


def canonical_foreign_key(row):
    """将 N:1 外键翻转为目录的 1:N 存储方向。"""
    if row.get("relation_kind") == "foreign_key_1n" and row["cardinality"] == "N:1":
        return _swap_join_direction(row, "1:N")
    return row


def normalize_relation_directions(rows):
    """归一化外键方向，合并同来源、同连接路径的双向登记。"""
    def signature(row):
        source, target, pairs, cardinality, kind = _relation_signature(row)
        return source, target, frozenset(pairs), cardinality, kind, row.get("source")

    result = list(rows)
    forward = {}
    for index, row in enumerate(result):
        if row.get("relation_kind") == "foreign_key_1n" and row["cardinality"] == "1:N":
            forward.setdefault(signature(row), index)
    duplicates = set()
    for index, row in enumerate(result):
        canonical = canonical_foreign_key(row)
        if canonical is row:
            continue
        match = forward.get(signature(canonical))
        if match is None:
            result[index] = canonical
            continue
        duplicates.add(index)
        note = (row.get("note") or "").strip()
        existing = result[match].get("note") or ""
        if note and note not in existing:
            separator = "。" if existing and not existing.endswith(("。", "！", "？", "\n")) else ""
            result[match] = dict(result[match], note=existing + separator + note)
    return [row for index, row in enumerate(result) if index not in duplicates]


def derive_relations(relations, tables):
    """展开运行时关联，并为单向的一对多外键补齐反向路径。"""
    result = []
    signatures = {_relation_signature(row) for row in relations}
    identifiers = {row["relation_id"] for row in relations}
    for relation in relations:
        pairs = relation["join_columns"]
        source, target = relation["from_table"], relation["to_table"]
        kind, cardinality = relation.get("relation_kind"), relation["cardinality"]
        interval = tables[target].get("validity_interval") if kind == "temporal_scd2" else None
        risk = cardinality in {"1:N", "N:N", "DWS"} or kind in {"temporal_scd2", "dws_aggregation"}
        label = f'{tables[source].get("name") or source}关联{tables[target].get("name") or target}'
        foreign_key_on_target = kind == "foreign_key_1n" and cardinality == "1:N"
        nullable_source = target if foreign_key_on_target else source
        nullable_key = "to_column" if foreign_key_on_target else "from_column"
        row = {
            **relation, "from_column": pairs[0]["from_column"] if pairs else None,
            "to_column": pairs[0]["to_column"] if pairs else None,
            "nullable": (any(tables[nullable_source]["fields"][pair[nullable_key]].get("nullable", True)
                             for pair in pairs) if pairs else None),
            "valid_interval": interval, "fanout_risk": risk,
            "label": relation.get("note") or label,
            "fanout_note": relation.get("note") or ("一条记录可能匹配多条记录，请检查聚合粒度。" if risk else ""),
        }
        result.append(row)
        if kind == "foreign_key_1n" and cardinality in {"1:N", "N:1"}:
            reverse = _reverse_relation(row)
            signature = _relation_signature(reverse)
            if signature not in signatures:
                identifier = f'{row["relation_id"]}__reverse'
                while identifier in identifiers:
                    identifier += "_"
                identifiers.add(identifier)
                reverse["relation_id"] = identifier
                reverse["label"] = f'{tables[target].get("name") or target}关联{tables[source].get("name") or source}'
                reverse["fanout_note"] = ("一条记录可能匹配多条记录，请检查聚合粒度。" if reverse["fanout_risk"] else "")
                result.append(reverse)
                signatures.add(signature)
    return result


def _join_graph(relations, visible, allowed):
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
    return graph


def _safe_paths(graph, current, target, remaining, visited):
    if current == target:
        yield []
    elif remaining:
        for neighbor, edges in graph.get(current, {}).items():
            if neighbor in visited:
                continue
            for edge in edges:
                if (edge.get("fanout_risk") or edge.get("valid_interval")
                        or edge.get("relation_kind") == "temporal_scd2"
                        or edge["cardinality"] not in {"N:1", "1:1"}):
                    continue
                for tail in _safe_paths(graph, neighbor, target, remaining - 1, visited | {neighbor}):
                    yield [edge, *tail]


def _swap_join_direction(item, cardinality):
    return dict(item, from_table=item["to_table"], to_table=item["from_table"], cardinality=cardinality,
                join_columns=[{"from_column": pair["to_column"], "to_column": pair["from_column"]}
                              for pair in item["join_columns"]])


def _reverse_relation(item):
    cardinality = item["cardinality"]
    reverse = _swap_join_direction(item, ":".join(reversed(cardinality.split(":"))))
    reverse.update(from_column=item["to_column"], to_column=item["from_column"])
    if ":" in cardinality:
        if reverse["cardinality"].endswith(":N"):
            reverse["fanout_risk"] = True
        elif cardinality == "1:N" and not item.get("valid_interval"):
            reverse["fanout_risk"] = False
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


def _business_date_columns(tables, names, sensitive=None, *, official=None):
    columns = {}
    for name in names:
        if official is not None and name not in official:
            continue
        table = tables[name]
        fields = table["fields"]
        candidates = [column for column, field in fields.items()
                      if is_business_time(field) and field.get("status", "active") == "active"
                      and (sensitive is None or not is_sensitive_column(name, column, sensitive=sensitive))]
        explicit = table.get("default_time_field")
        if explicit in candidates:
            columns[name] = explicit
        elif candidates and not table.get("validity_interval"):
            columns[name] = candidates[0]
    return columns


def _observed_period(connector, columns, fallback):
    def iso_day(value):
        if not value:
            return None
        text = str(value)
        try:
            return date.fromisoformat(text + "-01" if len(text) == 7 else text[:10]).isoformat()
        except ValueError:
            return None

    starts, ends = [], []
    for table, column in columns.items():
        name = sql_identifier(column)
        try:
            result = connector.execute_readonly(
                f"SELECT MIN({name}), MAX({name}) FROM {sql_identifier(table)}",
                max_rows=1, timeout_seconds=1,
            )
            for bucket, value in zip((starts, ends), result["rows"][0]):
                if day := iso_day(value):
                    bucket.append(day)
        except SQLExecutionError:
            continue
    end = max(ends, default=fallback)
    return {"start_date": min(starts, default=end), "end_date": end}


class CatalogStore:
    """按作用域提供目录视图，目录更新后自动重载。"""

    def __init__(self, catalog_dir=CATALOG_DIR, db_connector=None, scope="all", distractor_tables=None,
                 distractor_relations=None, distractor_metrics=None):
        self.catalog_dir = Path(catalog_dir)
        self.db_connector = db_connector if db_connector is not None else SQLiteConnector()
        self.scope = scope
        self._check_physical = db_connector is not None or self.catalog_dir.resolve() == CATALOG_DIR.resolve()
        self._distractors = deepcopy(distractor_tables or {})
        self._distractor_relations = deepcopy(distractor_relations if distractor_relations is not None else [])
        self._distractor_metrics = deepcopy(distractor_metrics if distractor_metrics is not None else [])
        self._lock = RLock()
        self._signature = None
        self._dates = {}
        self._effective_period = None
        self._unique_keys = None
        self.reload_if_changed()
        self.get_scope_tables()

    def _file_signature(self):
        files = (*_JSON_FILES.values(), "handbook.md")
        try:
            return tuple((stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
                         for stat in ((self.catalog_dir / name).stat() for name in files))
        except OSError as error:
            raise ValueError(f"无法读取统一语义目录（{error}）") from error

    def reload_if_changed(self):
        """文件变化时加载并校验整套目录，失败时报告出错位置。"""
        from .editor import catalog_file_lock

        with self._lock:
            if self._file_signature() == self._signature:
                return False
            lock_path = self.catalog_dir / ".catalog_write.lock"
            lock_exists = lock_path.exists()
            lock = catalog_file_lock(self.catalog_dir, read_only=True) if lock_exists else nullcontext()
            with lock:
                signature = self._file_signature()
                data = {}
                for key, name in _JSON_FILES.items():
                    try:
                        data[key] = json.loads((self.catalog_dir / name).read_text(encoding="utf-8"))
                    except (ValueError, OSError) as error:
                        raise ValueError(f"无法读取目录文件 {name}（{error}）") from error
                handbook = (self.catalog_dir / "handbook.md").read_text(encoding="utf-8")
            if not lock_exists and lock_path.exists():
                # 首次写入可能在读取期间创建锁。持共享锁重读，避免加载半套版本。
                return self.reload_if_changed()
            try:
                physical = self.db_connector.get_physical_schema() if self._check_physical else None
                _validate_catalog(data, physical)
                sensitive = effective_sensitive_columns(data["entities"])
                self._merge_distractors(data)
                tables = data["entities"]["tables"]
                for table in tables.values():
                    for field in table["fields"].values():
                        _derive_field_access(field)
                data["relations"]["relations"] = derive_relations(data["relations"]["relations"], tables)
                data["values"]["enums"] = _resolve_enum_values(data["values"], tables)
                cleaning_index = defaultdict(list)
                for rule in data["values"]["cleaning_rules"]:
                    if rule["mode"] == "enum_case_map":
                        rule["value_map"] = cleaning_value_map(rule["value_map"])
                    for target in cleaning_targets(rule):
                        cleaning_index[target["table"], target["field"]].append(rule)
                data["cleaning_index"] = cleaning_index
                entries = {name: self._visible_table(name, entry, sensitive)
                           for name, entry in data["entities"]["tables"].items()}
            except (KeyError, TypeError, AttributeError) as error:
                raise ValueError(f"统一语义目录结构无效（{error}）") from error
            data["chunks"] = _handbook_sections(handbook)
            data["policy_search_rows"] = [
                _search_row(item, [item["doc_id"], item["title"]], item["content"], frozenset()) for item in data["chunks"]
            ]
            data["tables"] = entries
            data["search_rows"] = _catalog_search_rows(data)
            data["search_postings"] = {kind: _search_postings(rows) for kind, rows in data["search_rows"].items()}
            groups = data["policies"].get("synonym_groups", [])
            data["search_synonyms"] = groups, [tuple(filter(None, map(_text, group))) for group in groups]
            data["governed_relations"] = {
                edge[key] for edge in data["relations"]["relations"] for key in ("from_table", "to_table")
            }
            data["explicit_sources"] = {
                name: tuple(filter(None, map(_text, entry["aliases"])))
                for name, entry in entries.items() if entry.get("usage_scope") == "explicit_only"
            }
            data["metric_index"] = {metric["metric_id"]: metric for metric in data["metrics"]["metrics"]}
            self._data = data
            self._signature = signature
            self._dates.clear()
            self._effective_period = None
            return True

    def _merge_distractors(self, data):
        if not (self._distractors or self._distractor_relations or self._distractor_metrics):
            return
        from .editor import _compile_metric, _metric_extra_queries, _sql_references

        if len(self._distractors) > 300:
            raise ValueError("干扰目录最多允许 300 张表")
        if not isinstance(self._distractor_relations, list) or not isinstance(self._distractor_metrics, list):
            raise ValueError("干扰目录的 relations 与 metrics 必须为列表")
        official = data["entities"]["tables"]
        if {name.casefold() for name in official}.intersection(name.casefold() for name in self._distractors):
            raise ValueError("干扰表名与正式目录中的表名冲突")
        for name, entry in self._distractors.items():
            if len(entry["fields"]) > 200:
                raise ValueError(f"单张干扰表最多允许 200 个字段（{name}）")
        data["official_tables"] = official
        distractors = {name: deepcopy(entry) for name, entry in self._distractors.items()}
        for name, entry in distractors.items():
            for index, column in enumerate(entry.get("primary_key") or (), 1):
                if column in entry["fields"]:
                    entry["fields"][column].setdefault("primary_key", index)
            _fill_table_defaults(name, entry)
        data["entities"]["tables"] = official | distractors
        relations = data["relations"]["relations"]
        ids = {edge["relation_id"] for edge in relations}
        for edge in deepcopy(self._distractor_relations):
            identifier = edge["relation_id"]
            if identifier in ids:
                raise ValueError(f"干扰关联编号重复（{identifier}）")
            ids.add(identifier)
            edge.setdefault("cardinality", "N:N")
            edge.setdefault("fanout_note", "")
            edge.setdefault("fanout_risk", True)
            edge.setdefault("from_column", None)
            edge.setdefault("to_column", None)
            for key, table in (("from_column", edge["from_table"]), ("to_column", edge["to_table"])):
                if edge[key] and edge[key] not in data["entities"]["tables"][table]["fields"]:
                    raise ValueError(f"干扰关联 {identifier} 引用了未登记的字段 {table}.{edge[key]}")
            relations.append(edge)
        metrics = data["metrics"]["metrics"]
        candidates = deepcopy(self._distractor_metrics)
        index = {metric["metric_id"]: metric for metric in [*metrics, *candidates]}
        if len(index) != len(metrics) + len(candidates):
            raise ValueError("干扰指标编号与目录中已有的编号重复")
        for metric in candidates:
            location = f'干扰指标 {metric["metric_id"]}'
            if not isinstance(metric.get("name"), str) or not metric["name"].strip():
                raise ValueError(f"{location}须提供指标名称")
            declared = _metric_tables(metric, include_source=True)
            if not declared <= data["entities"]["tables"].keys():
                raise ValueError(f"{location}引用了未登记的表")
            sql = _compile_metric(metric, data, index, ())
            tables, _ = _sql_references(sql, data, location)
            if metric.get("compiled_sql") and metric["compiled_sql"] != sql:
                extra_tables, _ = _sql_references(metric["compiled_sql"], data, location)
                tables.update(extra_tables)
            for query in _metric_extra_queries(metric, data):
                extra_tables, _ = _sql_references(query, data, location)
                tables.update(extra_tables)
            metric.update(compiled_sql=sql, sql_tables=sorted(tables))
            metric.setdefault("primary_tables", sorted(tables))
            metrics.append(metric)
        _validate_catalog(data, None)

    @staticmethod
    def _visible_table(name, entry, sensitive):
        result = deepcopy(entry)
        _fill_table_defaults(name, result)
        fields = result["fields"]
        hidden = {column for column, field in fields.items()
                  if not field["exposed"] or is_sensitive_column(name, column, sensitive=sensitive)}
        result["fields"] = {column: field for column, field in fields.items() if column not in hidden}
        result["deprecated_fields"] = [
            {"column": column, "description": field.get("description")}
            for column, field in result["fields"].items() if field.get("status") == "deprecated"
        ]
        if result.get("default_time_field") in hidden:
            result["default_time_field"] = None
        result["primary_key"] = [key for key in result["primary_key"] if key not in hidden]
        interval = result.get("validity_interval") or {}
        if hidden.intersection((interval.get("valid_from"), interval.get("valid_to"))):
            result["validity_interval"] = None
        result["notes"] = [note for note in result.get("notes") or []
                           if not isinstance(note, dict) or not hidden.intersection(note.get("fields", []))]
        return result

    def get_unique_keys(self, table_name):
        self.reload_if_changed()
        with self._lock:
            if self._unique_keys is None:
                reader = getattr(self.db_connector, "get_unique_keys", dict)
                self._unique_keys = reader()
            name = table_name.casefold()
            keys = list(self._unique_keys.get(name, ()))
            table = self._data["entities"]["tables"].get(name, {})
            primary = frozenset(column.casefold() for column in table.get("primary_key") or ())
            if primary and not table.get("validity_interval") and primary not in keys:
                keys.append(primary)
            return keys

    def get_scope_tables(self, scope=None):
        self.reload_if_changed()
        name = self.scope if scope is None else scope
        tables = self._data["entities"]["scopes"].get(name)
        if tables is None:
            raise ValueError(f"目录中不存在作用域 {name}")
        return list(dict.fromkeys([*tables, *self._distractors]))

    def get_table(self, table_name):
        return deepcopy(self._data["tables"].get(table_name)) if table_name in self.get_scope_tables() else None

    def list_tables(self, scope=None):
        return [deepcopy(self._data["tables"][name]) for name in self.get_scope_tables(scope)]

    def physical_identifiers(self):
        """供输出后检使用，包含所有作用域及未展示的目录字段。"""
        self.reload_if_changed()
        tables = self._data["entities"]["tables"]
        return {name.casefold() for name in tables} | {
            column.casefold() for table in tables.values() for column in table["fields"]
        }

    def identifier_name_lookup(self, table_name, column_name):
        """返回编号对应的名称字段，仅使用目录登记的主键和单值外键。"""
        allowed = set(self.get_scope_tables())
        data = self._data
        visible = data["tables"]
        entities = data["entities"]["tables"]
        ref = table_name, column_name
        if table_name not in allowed or column_name not in visible[table_name]["fields"]:
            return None

        def lookup(target, key):
            if target not in allowed or tuple(entities[target].get("primary_key") or ()) != (key,):
                return None
            fields = visible[target]["fields"]
            if key not in fields:
                return None
            stem = re.sub(r"_(?:id|code|key|no|number)$", "", key)
            preferred = f"{stem}_name"
            if fields.get(preferred, {}).get("semantic_role") in {"dimension", "history_attr"}:
                return target, key, preferred
            names = [name for name, field in fields.items()
                     if name.endswith("_name") and field.get("semantic_role") == "dimension"]
            if len(names) == 1:
                return target, key, names[0]
            return None

        if direct := lookup(*ref):
            return direct
        matches = set()
        for relation in data["relations"]["relations"]:
            pairs = relation["join_columns"]
            cardinality = relation["cardinality"]
            if (relation.get("relation_kind") != "foreign_key_1n" or cardinality not in {"N:1", "1:1"}
                    or len(pairs) != 1 or relation.get("fanout_risk") or relation.get("valid_interval")):
                continue
            source = relation["from_table"], pairs[0]["from_column"]
            target = relation["to_table"], pairs[0]["to_column"]
            if source == ref and (match := lookup(*target)):
                matches.add(match)
            elif cardinality == "1:1" and target == ref and (match := lookup(*source)):
                matches.add(match)
        return next(iter(matches)) if len(matches) == 1 else None

    def get_field(self, table_name, column_name):
        if table_name not in self.get_scope_tables():
            return None
        field = deepcopy(self._data["tables"][table_name]["fields"].get(column_name))
        official = self._data.get("official_tables", self._data["entities"]["tables"]).get(table_name)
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
                columns = _business_date_columns(self._data["tables"], tables, official=self._data.get("official_tables"))
                self._dates[as_of] = self.db_connector.get_table_max_dates(columns, as_of)
            return {name: self._dates[as_of].get(name) for name in tables}

    def effective_period(self):
        self.reload_if_changed()
        with self._lock:
            if period := self._data["policies"].get("business_period"):
                return deepcopy(period)
            if self._effective_period is None:
                columns = _business_date_columns(self._data["tables"], self._data["tables"], official=self._data.get("official_tables"))
                fallback = self._data["policies"].get("default_as_of") or DEFAULT_AS_OF
                self._effective_period = _observed_period(self.db_connector, columns, fallback)
            return dict(self._effective_period)

    def effective_as_of(self):
        self.reload_if_changed()
        configured = self._data["policies"].get("default_as_of")
        if configured or self._data["policies"].get("business_period"):
            return configured or DEFAULT_AS_OF
        return self.effective_period()["end_date"]

    def collect_coverage_vocabulary(self, scope: str | None = None) -> dict:
        """从指定作用域的可见目录字段提取覆盖检查词表。"""
        enum_terms, dimension_terms = [], []
        table_and_time_terms = set()
        with self._lock:
            for table in self.list_tables(scope):
                name = table["table"]
                table_and_time_terms.update(term for term in (
                    table.get("name"), *table.get("aliases", [])
                ) if term)
                for column, field in table["fields"].items():
                    if not field.get("exposed", True):
                        continue
                    location = {"table": name, "column": column}
                    role = field.get("semantic_role")
                    business_name = field.get("business_name")
                    if (role == "dimension" and field.get("status") == "active"
                            and field.get("review_status") != "inactive"):
                        terms = dict.fromkeys((business_name, *field.get("aliases", [])))
                        dimension_terms.extend({"term": term, **location, "semantic_role": role}
                                               for term in terms if term)
                    if is_business_time(field):
                        table_and_time_terms.update(term for term in (
                            column, business_name, *field.get("aliases", [])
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
        source, normalized = self._data["search_synonyms"]
        groups = self._data["policies"].get("synonym_groups", [])
        if groups is not source:
            normalized = [tuple(filter(None, map(_text, group))) for group in groups]
        return tuple(dict.fromkeys(term for group in normalized
                                   if any(_has_term(alias, query) for alias in group) for term in group))

    def implicit_source_penalties(self, query):
        normalized = _text(query)
        return {name for name, aliases in self._data["explicit_sources"].items()
                if not any(_has_term(alias, normalized) for alias in aliases)}

    def search(self, query, types=("table", "field", "metric", "enum"), top_k=8, scope=None, *,
               prefer_metric_tables=False):
        """融合名称、别名、同义词与中文二元组、三元组检索目录。"""
        with self._lock:
            allowed = set(self.get_scope_tables(scope))
            data = self._data
            penalized = self.implicit_source_penalties(query)
            query = _search_text(query)
            terms = self._synonyms(query[0])
        results = {kind: [] for kind in ("tables", "fields", "metrics", "enums")}
        if not query[0]:
            return results
        scoring = _SearchScoring(query, terms)
        governed = data["governed_relations"] | {
            table for _, _, _, tables in data["search_rows"].get("metric", ()) if tables <= allowed for table in tables
        }
        features = _index_features(*query[:2])
        metric_tables = set()
        if len(query[0]) == 1:
            features.add(query[0])
        for term in terms:
            if len(term) == 1:
                features.add(term)
            else:
                features.update(_index_features(term, _LEXICAL.findall(term)))

        def rankable(kind):
            rows = data["search_rows"].get(kind, ())
            postings = data["search_postings"].get(kind, {})
            candidates = set().union(*(postings[key] for key in features if key in postings))
            for index in candidates:
                entry, names, body, tables = rows[index]
                if not tables <= allowed:
                    continue
                score = scoring.score(names, body)
                if score > 0:
                    table = entry.get("table") if kind in {"table", "field"} else None
                    yield tables.isdisjoint(penalized), round(score, 4), table in metric_tables, table in governed, -index, entry

        if prefer_metric_tables and "metric" in types:
            types = ("metric", *(kind for kind in types if kind != "metric"))
        for kind in types:
            if kind + "s" in results:
                ranked = nlargest(max(0, top_k), rankable(kind), key=lambda item: item[:-1])
                results[kind + "s"] = [dict(deepcopy(entry), score=score) for _, score, _, _, _, entry in ranked]
                if prefer_metric_tables and kind == "metric":
                    metric_tables.update(table for metric in results["metrics"][:3]
                                         for table in _metric_tables(metric, include_source=True))
        return results

    def find_join_paths(self, tables, max_hops=3, scope=None, *, safe_only=False):
        """对每对输入表返回最短的已登记连接路径。"""
        allowed = set(self.get_scope_tables(scope))
        relations = self._data["relations"]["relations"]
        visible = self._data["tables"]
        graph = _join_graph(relations, visible, allowed)
        if safe_only:
            return deepcopy([
                {"from_table": source, "to_table": target, "steps": steps}
                for source, target in combinations(dict.fromkeys(tables), 2)
                for steps in _safe_paths(graph, source, target, max_hops, {source})
            ])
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
            "cleaning_rules": self._data["cleaning_index"].get((table_name, column_name), []),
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
        query = _search_text(query)
        if not query[0]:
            return []
        scoring = _SearchScoring(query, self._synonyms(query[0]))
        ranked = [(scoring.score(names, body), item)
                  for item, names, body, _ in self._data["policy_search_rows"]]
        ranked.sort(key=lambda hit: hit[0], reverse=True)
        return [dict(item, score=round(score, 4)) for score, item in ranked[:max(0, top_k)] if score > 0]



    def metric_conflict_groups(self, scope=None) -> dict:
        """按指标共享别名自动推导口径冲突分组（同时兼容旧目录显式分组）。"""
        self.reload_if_changed()
        metrics = self.list_metrics(scope=scope)
        return shared_alias_conflict_groups(metrics, legacy_groups=self._data["metrics"].get("conflict_groups"))

    def metric_conflict_group(self, metric_id: str, scope=None) -> str | None:
        groups = self.metric_conflict_groups(scope=scope)
        for group_id, info in groups.items():
            if metric_id in info["metric_ids"]:
                return group_id
        return None


def shared_alias_conflict_groups(metrics, *, legacy_groups=None) -> dict:
    """根据共享别名自动识别口径冲突组。同一批指标共享多个别名时合并为同一组。"""
    active = [item for item in metrics if item.get("status", "active") not in {"deprecated", "hidden"}]
    by_id = {item["metric_id"]: item for item in active if item.get("metric_id")}
    alias_members = defaultdict(list)
    alias_display = {}
    for item in active:
        mid = item.get("metric_id")
        if not mid:
            continue
        for raw in (item.get("name"), *(item.get("aliases") or ())):
            norm = _text(raw or "")
            if not norm:
                continue
            alias_display.setdefault(norm, str(raw).strip())
            if mid not in alias_members[norm]:
                alias_members[norm].append(mid)

    by_member_set = defaultdict(list)
    for norm, members in alias_members.items():
        if len(members) >= 2:
            by_member_set[tuple(sorted(members))].append(alias_display[norm])

    groups = {}
    for member_tuple, shared_terms in sorted(by_member_set.items()):
        group_id = "alias:" + "|".join(member_tuple)
        ordered_terms = list(dict.fromkeys(shared_terms))
        groups[group_id] = {
            "id": group_id,
            "metric_ids": list(member_tuple),
            "shared_aliases": ordered_terms,
            "triggers": ordered_terms,
            "description": f"共享别名「{' / '.join(ordered_terms)}」的不同统计口径",
        }

    # 兼容仅含显式 conflict_group 的临时测试目录。
    if legacy_groups:
        legacy_members = defaultdict(list)
        for item in active:
            gid = item.get("conflict_group")
            if gid and gid in legacy_groups:
                legacy_members[gid].append(item["metric_id"])
        for gid, members in legacy_members.items():
            if len(members) < 2:
                continue
            member_tuple = tuple(sorted(members))
            if any(set(info["metric_ids"]) == set(member_tuple) for info in groups.values()):
                continue
            raw_entry = legacy_groups.get(gid)
            triggers = list(raw_entry.get("triggers", ())) if isinstance(raw_entry, dict) else []
            if isinstance(raw_entry, dict) and raw_entry.get("ambiguous_triggers"):
                triggers.extend(raw_entry["ambiguous_triggers"])
            desc = (raw_entry.get("description") if isinstance(raw_entry, dict) else str(raw_entry or gid)) or gid
            groups[gid] = {
                "id": gid,
                "metric_ids": list(member_tuple),
                "shared_aliases": triggers,
                "triggers": triggers,
                "description": desc,
            }
    return groups


_METRIC_TEXT_LABELS = {"name": "名称", "aliases": "别名", "business_definition": "业务定义"}
