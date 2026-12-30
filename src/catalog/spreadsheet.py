"""目录工作簿的往返转换与逐行差异校验。"""
from __future__ import annotations

import base64
import json
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .editor import (_FIELD_EDITABLE, _field, _nonempty, _object, _patch_keys, _strings,
                     _terms, _text, _validate_synonyms, core_sensitive_columns)

_FIELDS = "字段目录"
_ENUMS = "枚举字典"
_SYNONYMS = "同义词组"
_HEADERS = {
    _FIELDS: ("表名", "字段名", "业务名", "常用别名", "状态", "说明", "其他可编辑属性"),
    _ENUMS: ("字典编号", "字典名称", "标准码", "显示名", "别名"),
    _SYNONYMS: ("组号", "同义词"),
}


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def export_workbook(editor, scope):
    snapshot = editor.get_governance_snapshot(scope)
    book = Workbook()
    book.remove(book.active)
    for name, header in _HEADERS.items():
        sheet = book.create_sheet(name)
        sheet.append(header)
        sheet.freeze_panes = "C2" if name != _SYNONYMS else "A2"

    def append(sheet, values):
        sheet.append(values)
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"

    for table, entry in snapshot["entities"]["tables"].items():
        for column, field in entry["fields"].items():
            other = {key: field[key] for key in _FIELD_EDITABLE & field.keys()
                     if key not in {"business_name", "aliases", "status", "description", "primary_key"}}
            if entry["primary_key_editable"]:
                other["primary_key"] = field["primary_key"]
            append(book[_FIELDS], [table, column, field.get("business_name"), _json(field.get("aliases", [])),
                                   field.get("status"), field.get("description"), _json(other)])
    for identifier, dictionary in snapshot["values"]["enum_dicts"].items():
        for code, entry in dictionary["values"].items():
            append(book[_ENUMS], [identifier, dictionary["name"], code, entry["label"], _json(entry.get("aliases", []))])
    for index, group in enumerate(snapshot["synonyms"], 1):
        append(book[_SYNONYMS], [index, _json(group)])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def _workbook_bytes(filename, content_base64):
    if not isinstance(filename, str) or not filename.lower().endswith(".xlsx"):
        raise ValueError("请选择 .xlsx 工作簿")
    try:
        return base64.b64decode(content_base64, validate=True)
    except (ValueError, TypeError) as error:
        raise ValueError("无法读取工作簿，请使用导出的 .xlsx 模板") from error


def _load_workbook(raw):
    try:
        with ZipFile(BytesIO(raw)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 32 * 1024 * 1024:
                raise ValueError("工作簿解压后过大")
        return load_workbook(BytesIO(raw), read_only=True, keep_links=False)
    except (ValueError, TypeError, OSError, BadZipFile, InvalidFileException, KeyError, ParseError) as error:
        raise ValueError("无法读取工作簿，请使用导出的 .xlsx 模板") from error


def _list_cell(value):
    if value is None or value == "":
        return []
    if not isinstance(value, str):
        raise ValueError("词语列表须为 JSON 数组或以顿号分隔的文本")
    return _strings(json.loads(value) if value.lstrip().startswith("[") else value.split("、"), "词语列表")


def _field_row(data, row, editor, physical):
    table, column, label, aliases, status, description, other = row
    field = _field(data, table, column)
    before = dict(field)
    patch = _object(json.loads(other), "其他可编辑属性") if other else {}
    _patch_keys(patch, _FIELD_EDITABLE, "字段属性")
    patch.update({key: value for key, value in (
        ("business_name", label), ("aliases", _list_cell(aliases)), ("status", status),
        ("description", description),
    ) if value is not None})
    patch = {key: value for key, value in patch.items() if before.get(key) != value}
    if patch:
        if column.casefold() in core_sensitive_columns():
            raise ValueError("禁止通过工作簿修改核心敏感列")
        editor._apply_field_patch(data, table, column, field, patch, False, physical=physical.get(table, ()))
    return f"{table}.{column}", before, dict(field)


def _enum_row(data, row, names):
    identifier, name, code, label, aliases = row
    identifier = _nonempty(identifier, "枚举字典编号")
    if "/" in identifier or "\\" in identifier:
        raise ValueError("枚举字典编号不可包含斜杠")
    name = _nonempty(name, "枚举字典名称")
    if names.setdefault(identifier, name) != name:
        raise ValueError("同一枚举字典的名称须一致")
    code = _nonempty(code, "标准码")
    dictionaries = data["values"].setdefault("enum_dicts", {})
    dictionary = dictionaries.setdefault(identifier, {"dict_id": identifier, "name": name, "values": {}})
    previous_name = dictionary["name"]
    before = dictionary["values"].get(code)
    after = {"label": _nonempty(label, "取值显示名"), "aliases": _list_cell(aliases)}
    dictionary["name"] = name
    dictionary["values"][code] = after
    return f"{identifier}/{code}", ({**before, "name": previous_name} if before else None), {**after, "name": name}


def _synonym_row(data, row):
    index, raw = row
    if type(index) is not int or index < 1:
        raise ValueError("同义词组号须为正整数")
    groups = data["policies"]["synonym_groups"]
    before = groups[index - 1] if index <= len(groups) else None
    after = _validate_synonyms([_list_cell(raw)])[0][0]
    if index > len(groups) + 1:
        raise ValueError("新增同义词组须使用连续组号")
    if before is None:
        groups.append(after)
    else:
        groups[index - 1] = after
    return str(index), before, after


def _conflicts(data, change):
    sheet, target, before, after = (change[key] for key in ("sheet", "target", "before", "after"))
    if sheet == _FIELDS:
        table, column = target.split(".", 1)
        introduced = _terms(after, "business_name", "aliases") - _terms(before, "business_name", "aliases")
        for other, entry in data["entities"]["tables"][table]["fields"].items():
            overlap = introduced & _terms(entry, "business_name", "aliases")
            if column != other and overlap:
                return f"与字段 {table}.{other} 的业务名或短别名重复：{'、'.join(sorted(overlap))}"
    elif sheet == _ENUMS:
        ref, code = target.split("/", 1)
        introduced = _terms(after, "label", "aliases") - _terms(before or {}, "label", "aliases")
        if before is None:
            introduced.add(_text(code))
        for other, entry in data["values"]["enum_dicts"][ref]["values"].items():
            if other != code and introduced & (_terms(entry, "label", "aliases") | {_text(other)}):
                return f"取值文本与同字典标准码 {other} 冲突"
    else:
        key = frozenset(map(_text, after))
        if sum(frozenset(map(_text, group)) == key for group in data["policies"]["synonym_groups"]) > 1:
            return "同义词组重复"
    return None


def inspect_workbook(editor, data, raw):
    book = _load_workbook(raw)
    changes, errors, seen, names = [], [], set(), {}
    physical = editor.connector.get_physical_schema()
    counts = Counter(added=0, modified=0, skipped=0, errors=0)

    def error(sheet, row, reason):
        errors.append({"sheet": sheet, "row": row, "reason": reason})
        counts["errors"] += 1

    try:
        # 先处理字典，允许同一工作簿新增字典和字段引用。
        for name in sorted(book.sheetnames, key=lambda name: name != _ENUMS):
            if name not in _HEADERS:
                error(name, 1, "工作表未登记，请使用导出的模板")
                continue
            sheet = book[name]
            header = _HEADERS[name]
            if sheet.max_row and sheet.max_row > 10001 or sheet.max_column and sheet.max_column > len(header):
                error(name, 1, "工作表超过支持的行数或列数")
                continue
            rows = sheet.iter_rows(max_col=len(header))
            if tuple(cell.value for cell in next(rows, ())) != header:
                error(name, 1, "工作表表头不匹配，请使用导出的模板")
                continue
            for number, cells in enumerate(rows, 2):
                row = [cell.value for cell in cells]
                if all(value is None for value in row):
                    continue
                try:
                    if any(cell.data_type == "f" for cell in cells):
                        raise ValueError("工作簿目录项须使用文本或数值，不能包含公式")
                    key = (name, row[0], row[2]) if name == _ENUMS else (
                        name, *row[:{_FIELDS: 2, _SYNONYMS: 1}[name]])
                    if key in seen:
                        raise ValueError("同一目录项在工作表中重复出现")
                    seen.add(key)
                    if name == _FIELDS:
                        target, before, after = _field_row(data, row, editor, physical)
                    elif name == _ENUMS:
                        target, before, after = _enum_row(data, row, names)
                    else:
                        target, before, after = _synonym_row(data, row)
                    action = "skipped" if before == after else "added" if before is None else "modified"
                    counts[action] += 1
                    changes.append(dict(sheet=name, row=number, target=target, action=action, before=before, after=after))
                except (ValueError, TypeError, KeyError) as failure:
                    reason = str(failure)
                    error(name, number, reason if any("\u3400" <= char <= "\u9fff" for char in reason)
                          else "单元格内容格式无效")
        for change in changes:
            if change["action"] != "skipped" and (reason := _conflicts(data, change)):
                counts[change["action"]] -= 1
                change["action"] = "error"
                error(change["sheet"], change["row"], reason)
    finally:
        book.close()
    return {"ok": True, "can_apply": not errors, "counts": dict(counts), "changes": changes, "errors": errors}


def import_workbook(editor, filename, content_base64, *, apply=False, expected_revision=None, workbook_sha256=None):
    raw = _workbook_bytes(filename, content_base64)
    with editor._transaction(read_only=not apply):
        _, history = editor._history()
        revision = max(history, key=lambda row: row["revision"])["revision_id"]
        digest = sha256(raw).hexdigest()
        if apply:
            if not isinstance(expected_revision, str) or not expected_revision.strip():
                raise ValueError("缺少预览目录版本号，请先上传预览后再确认入库")
            if expected_revision != revision:
                raise ValueError("目录在预览后已发生变更，请重新上传预览后再确认入库")
        if apply and workbook_sha256 != digest:
            raise ValueError("工作簿与预览内容不一致，请重新上传预览后再确认入库")
        files, data = editor._load()
        original = deepcopy(data)
        preview = {**inspect_workbook(editor, data, raw), "expected_revision": revision, "workbook_sha256": digest}
        if not apply:
            return preview
        if not preview["can_apply"]:
            return {**preview, "ok": False}
        sections = [key for key in ("entities", "policies", "values") if original[key] != data[key]]
        if not sections:
            return preview
        changes = [item for item in preview["changes"] if item["action"] != "skipped"]
        return {**preview, **editor._save(files, data, sections, "excel_import", filename,
                                        f"批量导入 {len(changes)} 项目录修改",
                                        [item["before"] for item in changes], [item["after"] for item in changes])}
