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
_COUNT = r"[0-9]{1,7}|[零〇一二两三四五六七八九十百千]{1,8}"
_YEAR = r"(?<![0-9])(?:[0-9]{4}年|今年|去年)"
_EXPRESSIONS = re.compile(
    rf"(?P<half>(?P<half_year>{_YEAR})?\s*(?P<half_value>[上下])半年)"
    rf"|(?P<quarter>(?P<quarter_year>{_YEAR})?\s*(?:Q(?P<quarter_q>[1-4])(?![0-9])"
    r"|第?\s*(?P<quarter_cn>[一二三四1-4])\s*季(?:度)?))"
    rf"|(?P<month>(?P<month_year>{_YEAR})\s*(?P<month_number>[0-9]{{1,2}})\s*月"
    r"|(?<![0-9])(?P<iso_year>[0-9]{4})-(?P<iso_month>[0-9]{2})(?![0-9-]))"
    r"|(?P<to_date>(?P<to_date_period>今年|本月|这个月|本季度|这季度|本周|这周)"
    r"\s*(?:以来|截至(?:目前|观测日|现在)))"
    r"|(?P<year>(?<![0-9])(?P<year_number>[0-9]{4})年\s*(?:全年)?)"
    rf"|(?P<rolling>(?P<rolling_direction>最近|近|接下来|未来)\s*(?P<count>{_COUNT})\s*(?P<unit>天|个?月))"
    r"|(?P<remainder>(?:接下来\s*[/／]\s*剩余|接下来的?|剩余)(?:的)?月份)"
    r"|(?P<snapshot>截至目前|截至观测日|截至现在|现在)"
    r"|(?P<relative>上个季度|上季度|本季度|这季度|这个季度|上个月|上月|这个月|本月|上周|本周|这周|去年|今年)",
    re.IGNORECASE,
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


def _year(reference: str | None, as_of: date) -> int:
    if reference in (None, "今年"):
        return as_of.year
    if reference == "去年":
        return as_of.year - 1
    return int(reference[:-1])


def _relative_period(phrase: str, as_of: date) -> tuple[date, date]:
    prior = phrase.startswith(("上", "去"))
    if phrase.endswith("年"):
        start = date(as_of.year - int(prior), 1, 1)
        return start, _shift_month(start, 12)
    if phrase.endswith("季度"):
        start = date(as_of.year, (as_of.month - 1) // 3 * 3 + 1, 1)
        if prior:
            start = _shift_month(start, -3)
        return start, _shift_month(start, 3)
    if phrase.endswith("月"):
        start = _shift_month(as_of.replace(day=1), -int(prior))
        return start, _shift_month(start, 1)
    start = as_of - timedelta(days=as_of.weekday() + 7 * int(prior))
    return start, start + timedelta(days=7)


def _resolve(match, as_of: date, tomorrow: date) -> tuple[str, date, date]:
    if match["half"]:
        start = date(_year(match["half_year"], as_of), 1 if match["half_value"] == "上" else 7, 1)
        return "range", start, _shift_month(start, 6)
    if match["quarter"]:
        quarter = int(match["quarter_q"]) if match["quarter_q"] else _parse_count(match["quarter_cn"])
        start = date(_year(match["quarter_year"], as_of), 3 * quarter - 2, 1)
        return "range", start, _shift_month(start, 3)
    if match["month"]:
        year = int(match["iso_year"]) if match["iso_year"] else _year(match["month_year"], as_of)
        start = date(year, int(match["iso_month"] or match["month_number"]), 1)
        return "range", start, _shift_month(start, 1)
    if match["to_date"]:
        start, _ = _relative_period(match["to_date_period"], as_of)
        return "up_to_as_of", start, tomorrow
    if match["year"]:
        start = date(int(match["year_number"]), 1, 1)
        return "range", start, _shift_month(start, 12)
    if match["rolling"]:
        count = _parse_count(match["count"])
        if count <= 0:
            raise ValueError("相对时间的数量必须大于零")
        future = match["rolling_direction"] in {"接下来", "未来"}
        if match["unit"] == "天":
            boundary = tomorrow + timedelta(days=count if future else -count)
        else:
            boundary = _shift_month(tomorrow, count if future else -count)
        return ("range", tomorrow, boundary) if future else ("range", boundary, tomorrow)
    if match["remainder"]:
        return "range", tomorrow, date(as_of.year + 1, 1, 1)
    if match["snapshot"]:
        return "as_of_snapshot", as_of, tomorrow
    start, end = _relative_period(match["relative"], as_of)
    return "range", start, end


def resolve_time_expression(text: str, as_of: str = DEFAULT_AS_OF) -> list[dict]:
    """提取文本中的时间表达，并以观测日换算为公历半开区间。"""
    try:
        observed = date.fromisoformat(as_of)
        tomorrow = observed + _DAY
    except (ValueError, TypeError, OverflowError):
        raise ValueError("观测日必须是有效且可计算次日的 YYYY-MM-DD 日期") from None

    resolved = []
    for match in _EXPRESSIONS.finditer(text):
        raw = match[0].strip()
        try:
            mode, start, end = _resolve(match, observed, tomorrow)
        except (ValueError, OverflowError):
            continue
        observed_iso = observed.isoformat()
        start_iso, end_iso = start.isoformat(), end.isoformat()
        if mode == "as_of_snapshot":
            description = f"观测日 {observed_iso} 的快照"
        else:
            description = f"自 {start_iso}（含）至 {end_iso}（不含）"
        resolved.append({
            "raw_text": raw,
            "time_mode": mode,
            "start": start_iso,
            "end_exclusive": end_iso,
            "as_of": observed_iso,
            "is_future": start > observed,
            "crosses_as_of": start <= observed and end > tomorrow,
            "description": description,
        })
    return resolved


def normalize_period_bounds(expression: str, as_of: str = DEFAULT_AS_OF) -> dict | None:
    """将单个时间表达归一化为半开区间。"""
    resolved = resolve_time_expression(expression, as_of=as_of)
    return resolved[0] if len(resolved) == 1 else None
