"""知乎创作中心的账号级统计。只持久化白名单指标，按北京时间合并日历史。"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from core import account_metrics, release_windows
from core.release_windows import ZH_TZ
from web_drivers.browser_pool import ProfileBusy, WorkflowCancelled, _check_cancel
from webui import published

log = logging.getLogger(__name__)
_LOCK = threading.Lock()
_HEADERS = {
    "Referer": "https://www.zhihu.com/creator/analytics/work/all",
    "Accept": "application/json, text/plain, */*",
}
_MEMBER = "creators/analysis/realtime/member/"
_COUNTS = ("show", "pv", "upvote", "comment", "like", "collect", "share", "publish_cnt")
_RATES = ("click_rate", "read_finished_rate")
_FIELDS = {
    "level": ("level", "score", "score_upper", "ratio", "yesterday_updated_score"),
    "homepage_stats": (
        "total_follower_count", "yesterday_follower_count", "today_read_count",
        "today_upvoted_count", "today_new_follower_count", "yesterday_read_count",
        "yesterday_upvoted_count", "yesterday_new_follower_count",
    ),
    "my_content": ("answer_num", "article_num", "pin_num", "video_num"),
}


def _root(data_dir):
    return Path(published._DATA_DIR if data_dir is None else data_dir)


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _count(value):
    value = published._number_or_none(value)
    return value if isinstance(value, int) and value >= 0 else None


def _daily_row(row, *, raw=False):
    result = {k: _count(row.get(k)) for k in _COUNTS}
    for k in _RATES:
        n = published._number_or_none(row.get(k))
        valid = n is not None and 0 <= n <= (1 if raw else 100)
        result[k] = round(n * (100.0 if raw else 1.0), 2) if valid else None
    return result if any(n is not None for n in result.values()) else None


def _daily(items, *, raw=False, end=None):
    rows = {}
    for day, item in items:
        if not isinstance(day, str) or len(day) != 10 or not isinstance(item, dict):
            continue
        try:
            parsed = date.fromisoformat(day)
        except ValueError:
            continue
        if parsed.isoformat() != day or (end and parsed > end):
            continue
        row = _daily_row(item, raw=raw)
        if row:
            rows[day] = row
    result = {}
    for day, row in sorted(rows.items()):
        if raw and not result and not any(row[k] for k in ("show", "pv", "publish_cnt")):
            continue
        result[day] = row
    return result


def _portrait(value):
    result = {}
    for group in ("source", "gender", "age"):
        items = _mapping(value).get(group)
        if not isinstance(items, list):
            continue
        for item in items:
            item = _mapping(item)
            label = item.get("label", item.get("name"))
            ratio = published._number_or_none(item.get("value"))
            count = _count(item.get("real_value"))
            if not isinstance(label, str) or not label or (ratio is None and count is None):
                continue
            result.setdefault(group, []).append(
                {"label": label, "value": ratio, "real_value": count})
    return result


def _sections(payload):
    sections = {}
    for key, fields in _FIELDS.items():
        raw = _mapping(payload.get(key))
        values = {k: n for k in fields if (n := published._number_or_none(raw.get(k))) is not None}
        if values:
            sections[key] = values
    portrait = _portrait(payload.get("portrait"))
    if portrait:
        sections["portrait"] = portrait
    return sections


def _read(path):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(payload, dict) or not payload:
        return {}
    stamp = release_windows.timestamp(payload.get("synced_at"))
    return {
        "synced_at": stamp.isoformat(timespec="seconds") if stamp else None,
        "daily": _daily(_mapping(payload.get("daily")).items()),
        **_sections(payload),
    }


def load(data_dir=None) -> dict:
    """读历史时也过滤旧文件里的未知字段，不创建文件或目录。"""
    try:
        return _read(_root(data_dir) / "state" / "zhihu_analytics.json")
    except (OSError, ValueError, OverflowError):
        return {}


def merge_and_save(payload, data_dir=None) -> dict:
    """日数据已按百分数归一化。缺失的子接口沿用上次成功的结果。"""
    path = _root(data_dir) / "state" / "zhihu_analytics.json"
    stamp = release_windows.timestamp(payload.get("synced_at")) or datetime.now(ZH_TZ)
    fresh = _daily(_mapping(payload.get("daily")).items(), end=stamp.date())
    with _LOCK:
        # 读取失败时禁止把已有的完整历史当作空库覆盖。
        merged = _read(path)
        daily = merged.get("daily", {})
        daily.update(fresh)
        merged.update(_sections(payload))
        merged.update(synced_at=stamp.isoformat(timespec="seconds"), daily=dict(sorted(daily.items())))
        _atomic_write(path, json.dumps(merged, ensure_ascii=False, allow_nan=False))
        return merged


def record_funnel_daily(funnel_map, observed_at, data_dir=None) -> bool:
    """汇总本次实际覆盖的作品，不把旧漏斗缓存中的作品重复计入。"""
    stamp = release_windows.timestamp(observed_at)
    rows = [r for r in _mapping(funnel_map).values() if isinstance(r, dict)]
    if not stamp or not rows:
        return False
    day = stamp.date().isoformat()
    totals = {k: sum(_count(r.get(k)) or 0 for r in rows)
              for k in ("impressions", "pv", "upvotes", "new_follows")}
    shows = totals["impressions"]
    record = dict(day=day, observed_at=stamp.isoformat(), covered=len(rows), **totals,
                  ctr=round(totals["pv"] * 100 / shows, 2) if shows else None)
    path = _root(data_dir) / "state" / "funnel_daily.jsonl"
    with _LOCK:
        history = {}
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        for line in lines:
            try:
                old = json.loads(line)
            except ValueError:
                continue
            if isinstance(old, dict) and isinstance(old.get("day"), str):
                history[old["day"]] = old
        previous = release_windows.timestamp(history.get(day, {}).get("observed_at"))
        if previous and previous > stamp:
            return False
        history[day] = record
        _atomic_write(path, "".join(json.dumps(history[d]) + "\n" for d in sorted(history)))
    return True


def _request(browser, endpoint):
    from applications.zhihu_story.browser_adapter import LOGIN_EXPIRED_MSG, ZhihuLoginRequired

    try:
        _check_cancel()
        response = browser.context.request.get(
            "https://www.zhihu.com/api/v4/" + endpoint, headers=_HEADERS, timeout=3000)
        status = getattr(response, "status", None)
        headers = _mapping(getattr(response, "headers", None))
        location = headers.get("location", headers.get("Location", ""))
        if status in (401, 403) or any(
                "/signin" in url or "/login" in url
                for url in (getattr(response, "url", ""), location) if isinstance(url, str)):
            raise ZhihuLoginRequired(LOGIN_EXPIRED_MSG)
        if status not in (None, 200) or getattr(response, "ok", True) is False:
            return None
        return response.json()
    except (WorkflowCancelled, ZhihuLoginRequired):
        raise
    except Exception as exc:
        log.debug("创作中心请求未完成 %s (%s)", endpoint.split("?")[0], type(exc).__name__)
        return None


def fetch_with_browser(browser, days=180, today=None) -> dict:
    """直接复用登录上下文，无需打开创作中心页面或等待 DOM。"""
    now = datetime.now(ZH_TZ)
    end = today or now.date()
    if today is not None:
        now = datetime.combine(end, now.timetz())
    start = end - timedelta(days=days)
    raw = _request(browser, f"{_MEMBER}daily?tab=answer&start={start}&end={end}")
    home = _mapping(_request(browser, "creators/homepage"))
    outer = _mapping(_request(browser, _MEMBER + "visitor_portrait?type=all"))
    portrait = _mapping(outer.get("content"))
    sections = _sections({
        "level": home.get("level"), "homepage_stats": home.get("statistics"),
        "my_content": home.get("my_content"),
        "portrait": portrait.get("content") if portrait.get("status") == "normal" else None,
    })
    items = ((_mapping(row).get("p_date"), row) for row in raw) if isinstance(raw, list) else ()
    return {"synced_at": now.isoformat(timespec="seconds"),
            "daily": _daily(items, raw=True, end=end), **sections}


def _save_observation(payload, data_dir):
    if not payload.get("daily") and not any(payload.get(k) for k in (*_FIELDS, "portrait")):
        return None
    return merge_and_save(payload, data_dir)


def sync_with_browser(browser, data_dir=None) -> dict | None:
    try:
        return _save_observation(fetch_with_browser(browser), data_dir)
    except WorkflowCancelled:
        raise
    except Exception as exc:
        log.debug("已跳过官方统计同步 (%s)", type(exc).__name__)
        return None


def today_stats(official, *, today=None):
    """仅当最近同步日等于当前北京时间自然日时返回今日盘中数据，跨日后自动过期。"""
    day = (official.get("synced_at") or "")[:10]
    if not day:
        return None
    current_day = (today or datetime.now(ZH_TZ).date()).isoformat()
    if day != current_day:
        return None
    row = official.get("daily", {}).get(day)
    return dict(row, day=day) if row else None


def _observe_followers(browser, payload, data_dir):
    from applications.zhihu_story.browser_adapter import ZhihuLoginRequired

    count = _count(payload.get("homepage_stats", {}).get("total_follower_count"))
    if count is None:
        return
    root = _root(data_dir)
    # account_metrics 以应用根目录为参数，固定写入其 data 子目录。
    if root.name.lower() != "data":
        return
    try:
        ident = _mapping(_request(browser, "me")).get("id")
        if not ident:
            lines = (root / "state" / "account_metrics.jsonl").read_text(encoding="utf-8").splitlines()
            for line in reversed(lines):
                try:
                    obs = _mapping(json.loads(line))
                except ValueError:
                    continue
                if obs.get("source") == "zhihu_me" and obs.get("id"):
                    ident = obs["id"]
                    break
        if ident:
            account_metrics.record_observation(ident, count, payload["synced_at"], data_root=root.parent)
    except (WorkflowCancelled, ZhihuLoginRequired):
        raise
    except Exception as exc:
        log.debug("未追加账号关注观测 (%s)", type(exc).__name__)


def sync_official_analytics(data_dir=None) -> dict:
    from applications.zhihu_story.browser_adapter import (
        LOGIN_EXPIRED_MSG, ZhihuBrowser, ZhihuLoginRequired, page_needs_login,
    )
    from webui.browser_tasks import mark_zhihu_login_stale

    browser = ZhihuBrowser(headless=True)
    try:
        browser.lease_timeout = 0
        browser.start()
        if page_needs_login(getattr(browser, "page", None)):
            raise ZhihuLoginRequired(LOGIN_EXPIRED_MSG)
        payload = fetch_with_browser(browser)
        saved = _save_observation(payload, data_dir)
        if not saved:
            return {"ok": False, "message": "知乎创作中心未返回有效统计，请稍后同步"}
        _observe_followers(browser, payload, data_dir)
        return {"ok": True, "synced_at": saved["synced_at"], "official_days": len(saved["daily"]),
                "today": today_stats(saved)}
    except ZhihuLoginRequired:
        mark_zhihu_login_stale(LOGIN_EXPIRED_MSG)
        return {"ok": False, "need_login": True, "message": LOGIN_EXPIRED_MSG}
    except ProfileBusy:
        return {"ok": False, "status": "busy", "message": "浏览器正在使用中，请稍后同步"}
    except WorkflowCancelled:
        raise
    except Exception as exc:
        log.warning("官方统计同步失败 (%s)", type(exc).__name__)
        return {"ok": False, "message": "官方统计同步失败，请稍后重试"}
    finally:
        browser.close()
