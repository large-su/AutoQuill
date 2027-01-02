"""知乎作品快照的共同口径。证据保留缺测值，看板和旧表现台账按零展示。"""

from datetime import date
import math
import re

METRICS = {
    "reads": "阅读", "likes": "赞同", "comments": "评论",
    "collects": "收藏", "favors": "喜欢",
}
_UNITS = {"万": 10000, "w": 10000, "千": 1000, "k": 1000}


def optional_number(value):
    """官方统计中的数值和比率。无效值表示缺测，允许原始负值供调用方校验。"""
    """官方漏斗也有带符号、百分比和千分位的值，保留空值与真实零的区别。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.replace(",", "").replace(" ", "")
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def measurement(value):
    """只接受可核实的非负数。空白和无效值不能当成一次零互动观测。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return value if math.isfinite(value) and value >= 0 else None
    text = str(value or "").replace(" ", "").replace(",", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(万|千|[wWkK])?", text)
    if not match:
        return None
    number = float(match[1]) * _UNITS.get((match[2] or "").lower(), 1)
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def metrics(row, *, legacy=False):
    """读取嵌套原始行或旧扁平行。旧归一化文件中已无法区分补零和真实零。"""
    nested = isinstance(row.get("metrics"), dict)
    source = row["metrics"] if nested else row
    result = {}
    for key, label in METRICS.items():
        value = measurement(source.get(key, source.get(label)))
        result[key] = None if legacy and not nested and value == 0 else value
    return result


def counts(row):
    return {k: int(v or 0) for k, v in metrics(row).items()}


def publication_day(value, observed):
    """没有年份的卡片日期以观测当天为准，避免重建旧快照时套用当前年份。"""
    text = str(value or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    match = re.match(r"^(\d{2})-(\d{2})", text)
    if not match or not observed:
        return ""
    try:
        day = date(observed.year, int(match[1]), int(match[2]))
        return (day.replace(year=day.year - 1) if day > observed else day).isoformat()
    except ValueError:
        return ""


def genre_of(row):
    from core.detectors import classify_genre
    return classify_genre((row.get("title") or "") + " " + (row.get("content") or ""))
