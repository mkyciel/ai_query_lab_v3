from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

if __package__:
    from .project_paths import DEFAULT_AS_OF
else:
    from project_paths import DEFAULT_AS_OF


_DAY = timedelta(days=1)
_NUMERALS = dict(zip("零一二三四五六七八九", range(10)))
_NUMERALS.update({"〇": 0, "两": 2})
_UNITS = {"十": 10, "百": 100, "千": 1000}
_COUNT = r"(?:[0-9]{1,7}|[零〇一二两三四五六七八九十百千]{1,8})"
_YEAR_OFFSETS = {"今年": 0, "本年": 0, "去年": -1, "前年": -2, "大前年": -3}
_YEAR = r"(?:(?:[0-9]{4}|[0-9]{2})[^\S\r\n]*年|今年|本年|去年|大前年|前年)"
_QUARTER = r"(?:Q[0-9]+|(?:第\s*)?[一二三四五六七八九十0-9]+\s*季(?:度)?)"
# “到期”“到达”“至少”等词中的字不是区间连接符。
_JOIN = r"(?:到(?!期|达)|至(?!少|多|于|关)|[-~～–—])"
_WEEK = r"(?:周|星期|礼拜)"
_RELATIVE_PERIOD = rf"(?:上上?个?月|本月|这个月|上上?个?季度|本季度|这个?季度|上上?个?{_WEEK}|[本这]{_WEEK})"
_NUMBER_BOUNDARY = r"(?<![a-zA-Z0-9_])"
_REMAINDER = r"(?:接下来\s*[/／]\s*剩余|接下来|剩余|剩下|往后|余下)"
_EXPRESSIONS = re.compile(
    r"(?P<same_period>去年同期)"
    rf"|(?P<remaining_period>(?P<remaining_year>{_YEAR})|(?P<remaining_relative>{_RELATIVE_PERIOD}))"
    rf"\s*{_REMAINDER}(?!\s*{_COUNT})\s*(?:的?\s*(?:每个?月|月份|时间|日子))?"
    rf"|(?P<to_date>(?P<to_date_period>年初|今年|本年|{_RELATIVE_PERIOD})"
    r"\s*(?:以来|至今|截至(?:目前|观测日|现在)))"
    r"|(?P<snapshot>(?:截至|截止到)\s*(?:目前|观测日|现在)|到\s*现在|现在|目前)"
    r"|(?:截至|截止)到?[^\S\r\n]*(?P<snapshot_day>[0-9]{4}-[0-9]{2}-[0-9]{2})(?![0-9])"
    rf"|{_NUMBER_BOUNDARY}(?P<calendar_edge>(?:(?P<cutoff>截至|截止到)\s*)?"
    rf"(?:(?:(?P<edge_year>{_YEAR})\s*)?(?P<edge_month>[0-9]{{1,2}})\s*月[底末]"
    r"|(?P<boundary_year>[0-9]{4})\s*年(?P<year_part>[底末初])))"
    rf"|(?P<half>(?:(?P<half_year>{_YEAR})\s*)?(?P<half_value>[上下])半年)"
    rf"|(?P<year_quarter>(?P<quarter_year>{_YEAR}|[0-9]{{4}})\s*(?P<quarter_after>{_QUARTER}))"
    rf"|(?P<quarter>(?P<quarter_before>{_QUARTER})(?:\s*(?P<quarter_tail>{_YEAR}|[0-9]{{4}})(?![0-9]))?)"
    rf"|(?P<iso_week>(?P<week_year>{_YEAR})\s*第\s*(?P<week_number>{_COUNT})\s*周)"
    rf"|{_NUMBER_BOUNDARY}(?P<iso_date>(?P<iso_year>[0-9]{{4}})(?P<separator>[-/])[0-9]{{1,2}}(?![0-9])"
    r"(?:(?P=separator)[0-9]{1,2}(?![0-9]))?)"
    rf"|{_NUMBER_BOUNDARY}(?P<month>(?:(?P<month_year>{_YEAR})\s*)?(?P<month_number>[0-9]{{1,2}})\s*月(?:份)?"
    rf"(?:\s*(?:(?P<month_day>[0-9]{{1,2}})\s*(?:[日号]|(?={_JOIN}\s*[0-9]{{1,2}}\s*[日号]))"
    r"|(?P<month_ten>[上中下])旬))?)"
    rf"|{_NUMBER_BOUNDARY}(?P<short_month>(?:(?P<short_year>{_YEAR})\s*)?(?P<short_number>[0-9]{{1,2}})"
    rf"(?=\s*{_JOIN}\s*[0-9]{{1,2}}\s*月))"
    r"|(?P<rolling_year>(?:最近|近|过去)\s*(?P<year_window>半年|一年|1年))"
    rf"|(?P<rolling>(?P<direction>最近|近|前|过去|接下来|未来)\s*(?P<count>{_COUNT})\s*(?P<unit>天|个?月))"
    rf"|(?P<remainder>{_REMAINDER}(?:的)?月份)"
    r"|(?P<relative_day>今天|当日|昨天|昨日|前天)"
    rf"|(?P<relative>{_RELATIVE_PERIOD})"
    rf"|{_NUMBER_BOUNDARY}(?P<short_day>[0-9]{{1,2}})\s*[日号]"
    rf"|{_NUMBER_BOUNDARY}(?P<year>{_YEAR})(?:\s*全年)?",
    re.IGNORECASE,
)
_RANGE_JOIN = re.compile(rf"\s*{_JOIN}\s*")
_SENTENCE_END = re.compile(r"[。！？!?；;\n]|(?<!\d)\.|\.(?!\d)")
_SPACE = re.compile(r"\s*")
_EVENT_WINDOW = re.compile(rf"(?:之后|以后|后)\s*(?P<count>{_COUNT})\s*(?P<unit>天|个?月)(?:之?内|里)")
_BEFORE = re.compile(r"\s*(?:之前|以前)(?!\s*[0-9零〇一二两三四五六七八九十百千])")
_YEAR_GROUPS = ("half_year", "quarter_year", "quarter_tail", "week_year", "iso_year", "month_year",
                "short_year", "year")
_NON_CALENDAR_QUANTITY = re.compile(
    r"[^\S\r\n]+[0-9]+(?:\.[0-9]+)?[^\S\r\n]*"
    r"(?:[期笔条次人家户元万亿折档%％]|个(?!\s*(?:工作日|星期|[天周月年日号季])))"
)
_LEFT_RESIDUE = re.compile(
    rf"(?:{_NUMBER_BOUNDARY}[0-9]+(?:\s*{_JOIN})?|截止到|截至|接下来|未来|过去|最近|去年|明年|后年|同期"
    r"|[上前近第]|(?<![一看查问算计数列说])下)\s*$"
)
_RIGHT_RESIDUE = re.compile(
    rf"\s*(?:至今|{_JOIN}|[/／]|截至|截止到|同期|以来|之前|之后|以前|以后|"
    rf"[前后第](?:\s*{_COUNT})?(?:\s*个?(?:工作日|星期|[天周月年日号]))?"
    rf"|的\s*[前后第]?\s*{_COUNT}\s*个?(?:工作日|星期|[天周月年日号])"
    rf"|{_COUNT}\s*(?:个?(?:工作日|星期|[天周月年日号季]))|[0-9]+"
    r"|[上中下]+\s*旬|[明后]年|下个?(?:星期|周)(?:[一二三四五六日天])?"
    r"|半年|月份|星期|工作日|[日号旬周年月季])"
    r"|(?:(?<=周)|(?<=星期)|(?<=礼拜))\s*[一二三四五六日天]"
)


def _shift_month(day: date, count: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + count, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _parse_count(text: str) -> int:
    if text.isascii():
        return int(text)
    if not any(character in _UNITS for character in text):
        return int("".join(str(_NUMERALS[character]) for character in text))
    total = 0
    digit = None
    for character in text:
        if character in _UNITS:
            total += (1 if digit is None else digit) * _UNITS[character]
            digit = None
        else:
            digit = _NUMERALS[character]
    return total + (digit or 0)


def _year(reference: str, observed: date) -> int:
    if reference in _YEAR_OFFSETS:
        return observed.year + _YEAR_OFFSETS[reference]
    digits = reference.removesuffix("年").strip()
    return int(digits) + (2000 if len(digits) == 2 else 0)


def _relative_period(phrase: str, observed: date) -> tuple[date, date]:
    prior = len(phrase) - len(phrase.lstrip("上"))
    if phrase in _YEAR_OFFSETS or phrase == "年初":
        start = date(observed.year + _YEAR_OFFSETS.get(phrase, 0), 1, 1)
        return start, _shift_month(start, 12)
    if phrase.endswith("季度"):
        start = date(observed.year, (observed.month - 1) // 3 * 3 + 1, 1)
        start = _shift_month(start, -3 * prior)
        return start, _shift_month(start, 3)
    if phrase.endswith("月"):
        start = _shift_month(observed.replace(day=1), -prior)
        return start, _shift_month(start, 1)
    start = observed - timedelta(days=observed.weekday() + 7 * prior)
    return start, start + timedelta(days=7)


def _calendar_period(match, observed, context_year):
    """返回公历区间及片段中明确指定的年份。"""
    reference = next((match[key] for key in _YEAR_GROUPS if match[key]), None)
    explicit_year = _year(reference, observed) if reference else None
    year = explicit_year if explicit_year is not None else context_year
    if match["month"] or match["short_month"]:
        month = int(match["month_number"] or match["short_number"])
        if year is None:
            year = observed.year - int(month > observed.month)
        if match["month_day"]:
            start = date(year, month, int(match["month_day"]))
            return start, start + _DAY, explicit_year
        if match["month_ten"]:
            day = {"上": 1, "中": 11, "下": 21}[match["month_ten"]]
            start = date(year, month, day)
            end = start + timedelta(days=10) if day < 21 else _shift_month(start.replace(day=1), 1)
            return start, end, explicit_year
        start = date(year, month, 1)
        return start, _shift_month(start, 1), explicit_year
    year = observed.year if year is None else year
    if match["iso_date"]:
        parts = match["iso_date"].split(match["separator"])
        if len(parts) == 3:
            start = date(year, int(parts[1]), int(parts[2]))
            return start, start + _DAY, explicit_year
        start = date(year, int(parts[1]), 1)
        return start, _shift_month(start, 1), explicit_year
    if match["iso_week"]:
        start = date.fromisocalendar(year, _parse_count(match["week_number"]), 1)
        return start, start + timedelta(days=7), explicit_year
    if quarter := match["quarter_after"] or match["quarter_before"]:
        number = _parse_count(re.sub(r"[Qq第季度\s]", "", quarter))
        if not 1 <= number <= 4:
            raise ValueError("季度编号须在 1 至 4 之间")
        start = date(year, 3 * number - 2, 1)
        return start, _shift_month(start, 3), explicit_year
    if match["half"]:
        start = date(year, 1 if match["half_value"] == "上" else 7, 1)
        return start, _shift_month(start, 6), explicit_year
    start = date(year, 1, 1)
    return start, _shift_month(start, 12), explicit_year


def _resolve_atom(match, observed, tomorrow, context_year, previous_period):
    if match["remaining_period"] or match["remainder"]:
        year = _year(match["remaining_year"], observed) if match["remaining_year"] else None
        relative = match["remaining_relative"]
        end = _relative_period(relative, observed)[1] if relative else date((year or observed.year) + 1, 1, 1)
        if end < tomorrow:
            raise ValueError("所问周期已经结束")
        return "range", tomorrow, end, year
    if match["snapshot"]:
        return "as_of_snapshot", None, None, None
    if match["snapshot_day"]:
        snapshot = date.fromisoformat(match["snapshot_day"])
        return "as_of_snapshot", snapshot, None, snapshot.year
    if match["calendar_edge"]:
        reference = match["edge_year"] or match["boundary_year"]
        explicit_year = _year(reference, observed) if reference else None
        month = int(match["edge_month"]) if match["edge_month"] else 1 if match["year_part"] == "初" else 12
        year = explicit_year or context_year or observed.year - int(month > observed.month)
        day = 1 if match["year_part"] == "初" else calendar.monthrange(year, month)[1]
        boundary = date(year, month, day)
        if match["cutoff"]:
            return "up_to_as_of", None, boundary + _DAY, explicit_year
        return "range", boundary, boundary + _DAY, explicit_year
    if match["to_date"]:
        start, _ = _relative_period(match["to_date_period"], observed)
        return "up_to_as_of", start, tomorrow, None
    if match["same_period"]:
        if previous_period is None:
            start = _shift_month(observed.replace(day=1), -12)
            return "range", start, _shift_month(start, 1), None
        start, end = previous_period
        shifted_start = _shift_month(start, -12)
        if end - start == _DAY:
            return "range", shifted_start, shifted_start + _DAY, None
        shifted_end = _shift_month(end, -12) if end.day == 1 else _shift_month(end - _DAY, -12) + _DAY
        return "range", shifted_start, shifted_end, None
    if match["relative_day"]:
        offset = {"今天": 0, "当日": 0, "昨天": 1, "昨日": 1, "前天": 2}[match["relative_day"]]
        start = observed - timedelta(days=offset)
        return "range", start, start + _DAY, None
    if match["relative"]:
        start, end = _relative_period(match["relative"], observed)
        return "range", start, end, None
    if match["rolling_year"]:
        months = 6 if match["year_window"] == "半年" else 12
        return "range", _shift_month(observed, -months), tomorrow, None
    if match["rolling"]:
        count = _parse_count(match["count"])
        if count <= 0 or (match["direction"] == "前" and match["unit"] == "天"):
            raise ValueError("无法确定相对时间区间")
        future = match["direction"] in {"接下来", "未来"}
        offset = count if future else -count
        boundary = (tomorrow + timedelta(days=offset) if match["unit"] == "天"
                    else _shift_month(tomorrow, offset))
        return ("range", tomorrow, boundary, None) if future else ("range", boundary, tomorrow, None)
    if match["short_day"]:
        raise ValueError("单独的日号缺少月份")
    start, end, explicit_year = _calendar_period(match, observed, context_year)
    return "range", start, end, explicit_year


def _expression_group(text, head_match):
    """沿连接符读取端点，保留多段连接供残留检查。"""
    parts = [head_match]
    while join := _RANGE_JOIN.match(text, parts[-1].end()):
        if not (next_part := _EXPRESSIONS.match(text, join.end())):
            break
        parts.append(next_part)
    return parts


def _residue_span(text, cursor, start, end, *, ends_with_year):
    while prefix := _LEFT_RESIDUE.search(text, cursor, start):
        start = prefix.start()
    if ends_with_year and _NON_CALENDAR_QUANTITY.match(text, end):
        return start, end
    while suffix := _RIGHT_RESIDUE.match(text, end):
        # 避免从日期、相对周期等片段内部继续提取较短的时间表达。
        following = _EXPRESSIONS.match(text, _SPACE.match(text, end).end())
        end = suffix.end()
        if following:
            end = max(end, _expression_group(text, following)[-1].end())
    return start, end


def _resolve_group(parts, observed, tomorrow, context_year, previous_period):
    mode, start, end, year = _resolve_atom(parts[0], observed, tomorrow, context_year, previous_period)
    if len(parts) == 1:
        return mode, start, end, year
    if start is None or mode == "as_of_snapshot":
        raise ValueError("缺少区间起始日期")
    if day := parts[1]["short_day"]:
        right_start = start.replace(day=int(day))
        right_end, right_year = right_start + _DAY, None
    else:
        _, right_start, right_end, right_year = _resolve_atom(
            parts[1], observed, tomorrow, start.year, (start, end)
        )
    if right_start is None or right_end is None or right_start < start or right_end <= start:
        raise ValueError("区间结束日期须在起始日期之后")
    return "range", start, right_end, right_year if right_year is not None else year


def _resolved_item(raw, span, mode, start, end, observed, tomorrow):
    snapshot = mode == "as_of_snapshot"
    start_iso = start.isoformat() if start is not None and not snapshot else None
    end_iso = end.isoformat() if end is not None else None
    # 显式快照使用指定日期作为观测时点，累计区间的上界放在 end_exclusive。
    observed_iso = (start if snapshot and start is not None else observed).isoformat()
    description = (f"观测日 {observed_iso} 的快照" if mode == "as_of_snapshot"
                   else f"截至 {(end - _DAY).isoformat()}（含）" if start is None
                   else f"自 {start_iso}（含）至 {end_iso}（不含）")
    return {
        "raw_text": raw, "span": span, "time_mode": mode, "start": start_iso, "end_exclusive": end_iso,
        "as_of": observed_iso, "is_future": start is not None and start > observed,
        "crosses_as_of": end is not None and (start is None or start <= observed) and end > tomorrow,
        "description": description,
    }


def _quarter_num(text):
    cleaned = re.sub(r"^[Qq第\s]+|\s*季(?:度)?$", "", text or "")
    return _parse_count(cleaned)


def _period_slot(match):
    if match["half"]:
        return ("half", match["half_value"])
    if match["quarter"]:
        return ("quarter", _quarter_num(match["quarter_before"]))
    if match["year_quarter"]:
        return ("quarter", _quarter_num(match["quarter_after"]))
    if match["month"]:
        return ("month", int(match["month_number"]))
    if match["short_month"]:
        return ("month", int(match["short_number"]))
    if match["iso_date"]:
        parts = match["iso_date"].replace("/", "-").split("-")
        return ("month", int(parts[1])) if len(parts) >= 2 else None
    return None


def _following_year(text, head_match, observed):
    start = head_match.end()
    boundary = _SENTENCE_END.search(text, start)
    end_pos = boundary.start() if boundary else len(text)
    head_slot = _period_slot(head_match)
    for match in _EXPRESSIONS.finditer(text, start, end_pos):
        reference = next((match[key] for key in _YEAR_GROUPS if match[key]), None)
        if not reference:
            continue
        if not reference[0].isdigit():
            return None
        # 同比或相同年内周期跨年对比（如“3月与2025年3月同比”），不得反向继承后方年份。
        tail_probe = text[head_match.start():min(end_pos, match.end() + 6)]
        if "同比" in tail_probe or "去年同期" in tail_probe:
            return None
        if head_slot is not None and _period_slot(match) == head_slot:
            return None
        return _year(reference, observed)
    return None


def _event_window(text):
    match = _EVENT_WINDOW.search(text or "")
    if match:
        return match.group(), _parse_count(match["count"]), "days" if match["unit"] == "天" else "months"
    return None


def _rolling_period(text):
    for match in _EXPRESSIONS.finditer(text or ""):
        if match["rolling"] and match["direction"] in {"最近", "近", "过去", "前"}:
            yield _parse_count(match["count"]), match["unit"].removeprefix("个")
        elif match["rolling_year"]:
            yield (6 if match["year_window"] == "半年" else 12), "月"


def extract_time_coverage(text: str, as_of: str = DEFAULT_AS_OF) -> dict:
    """按原文位置返回已换算的时间及含有未识别修饰的片段。"""
    try:
        observed = date.fromisoformat(as_of)
        tomorrow = observed + _DAY
    except (ValueError, TypeError, OverflowError):
        raise ValueError("观测日必须是有效且可计算次日的 YYYY-MM-DD 日期") from None

    resolved, unrecognized = [], []
    cursor = 0
    context_year = previous_period = None
    while head_match := _EXPRESSIONS.search(text, cursor):
        parts = _expression_group(text, head_match)
        start = head_match.start()
        end = parts[-1].end()
        before = _BEFORE.match(text, end) if len(parts) == 1 else None
        if before:
            end = before.end()
        last = parts[-1]
        left, right = _residue_span(text, cursor, start, end,
                                    ends_with_year=not before and bool(last["year"]) and last["year"].endswith("年")
                                    and last.end("year") == end)
        if _SENTENCE_END.search(text, cursor, left):
            context_year = previous_period = None
        span = [left, right]
        raw = text[left:right]
        if left != start or right != end or len(parts) > 2:
            unrecognized.append({"raw_text": raw, "span": span, "reason": "时间片段含有未识别的修饰或连接成分"})
        else:
            try:
                year = context_year
                if year is None and any(head_match[key] for key in ("half", "quarter", "month", "short_month")):
                    year = _following_year(text, head_match, observed)
                mode, begin, finish, explicit_year = _resolve_group(
                    parts, observed, tomorrow, year, previous_period
                )
                if before and (mode != "range" or begin is None):
                    raise ValueError("截止边界缺少具体日期")
            except (ValueError, OverflowError):
                unrecognized.append({"raw_text": raw, "span": span, "reason": "日期、时间数量或区间顺序无效"})
            else:
                if before:
                    mode, begin, finish = "up_to_as_of", None, begin
                item = _resolved_item(raw, span, mode, begin, finish, observed, tomorrow)
                if head_match["remaining_period"] or head_match["remainder"]:
                    item["is_remainder"] = True
                resolved.append(item)
                if explicit_year is not None:
                    context_year = explicit_year
                if begin is not None and finish is not None and not head_match["same_period"]:
                    previous_period = begin, finish
        cursor = right
    return {"resolved": resolved, "unrecognized": unrecognized, "covered_spans": [item["span"] for item in resolved]}


def resolve_time_expression(text: str, as_of: str = DEFAULT_AS_OF) -> list[dict]:
    """提取文本中可完整识别的时间表达。"""
    return extract_time_coverage(text, as_of)["resolved"]


def normalize_period_bounds(expression: str, as_of: str = DEFAULT_AS_OF) -> dict | None:
    """将单个可完整识别的时间表达归一化。"""
    coverage = extract_time_coverage(expression, as_of)
    resolved = coverage["resolved"]
    return resolved[0] if len(resolved) == 1 and not coverage["unrecognized"] else None
