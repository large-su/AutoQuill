# ============================================================
# core/route_metrics.py — 轻量化路由、网页发信与登录统计（v6.6.8）
#
# 设计约束：
#   1. 零网络、零浏览器、零额外 LLM 调用，仅内存原子计数 + 紧凑 JSON 落盘；
#   2. 严格脱敏：绝不写入任何提示词、故事正文、Cookie、Token 或账号标识；
#   3. 宽容容错：落盘失败静默降级，绝不阻断创作或自动化调度；
#   4. 自动随 core.paths.data() 解析数据根（源码态 / 安装版 %APPDATA% / 测试隔离）。
# ============================================================

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from functools import lru_cache
import json
import logging
from pathlib import Path
import threading

from core.atomic_file import atomic_write_text

log = logging.getLogger(__name__)

_LOCK = threading.RLock()
_MAX_DAYS = 14
_MAX_RECENT_PER_DAY = 30

# 事件键 → (中文名称, 分组)
EVENT_META = {
    "auto:full_chain": ("全链路撰写", "automation"),
    "auto:publish_drafts": ("发布草稿", "automation"),
    "auto:reply_comment": ("回复评论", "automation"),
    "auto:checkin": ("打卡互动", "automation"),
    "auto:feedback_refresh": ("反馈刷新", "automation"),
    "manual:single": ("手动撰写（经典）", "manual"),
    "manual:clean": ("手动撰写（纯净）", "manual"),
    "manual:generate": ("手动生成", "manual"),
    "manual:batch": ("手动批量", "manual"),
    "manual:profile": ("文风提炼", "manual"),
    "manual:general_profile": ("通用文风", "manual"),
    "setup:check": ("账号状态检查", "setup"),
    "setup:login": ("账号登录引导", "setup"),
    "setup:test_api": ("API 连通测试", "setup"),
    "other": ("其他调用", "other"),
}

_COUNTER_KEYS = (
    "routes_total",
    "web_routes",
    "api_routes",
    "web_sends",
    "web_new_chats",
    "web_reused_chats",
    "api_calls",
    "login_checks",
    "login_triggers",
    "login_required",
    "rate_limited",
    "zhihu_login_triggers",
)


def _metrics_path() -> Path:
    from core import paths
    return Path(paths.data("data", "state", "route_metrics.json"))


def _empty_counters() -> dict:
    return {k: 0 for k in _COUNTER_KEYS}


def _empty_day() -> dict:
    return {
        "totals": _empty_counters(),
        "by_event": {},
        "by_provider": {},
        "recent": [],
    }


def _normalize_event(event) -> str:
    s = str(event or "").strip()
    return s if s else "other"


def event_label(event: str) -> str:
    key = _normalize_event(event)
    if key in EVENT_META:
        return EVENT_META[key][0]
    if key.startswith("auto:"):
        return f"自动化·{key[5:]}"
    if key.startswith("manual:"):
        return f"手动·{key[7:]}"
    if key.startswith("setup:"):
        return f"设置·{key[6:]}"
    return key


def event_group(event: str) -> str:
    key = _normalize_event(event)
    if key in EVENT_META:
        return EVENT_META[key][1]
    if key.startswith("auto:"):
        return "automation"
    if key.startswith("manual:"):
        return "manual"
    if key.startswith("setup:"):
        return "setup"
    return "other"


def _now_dt(now=None) -> datetime:
    if isinstance(now, datetime):
        return now
    return datetime.now()


def _load_locked(*, strict: bool = False) -> dict:
    path = _metrics_path()
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {"version": 1, "days": {}}
    except OSError as exc:
        if strict:
            raise
        log.debug("读取路由统计失败，暂返回空统计：%s", exc)
        return {"version": 1, "days": {}}
    try:
        return deepcopy(_read_store(path.resolve(), stat.st_mtime_ns, stat.st_size))
    except OSError as exc:
        if strict:
            raise
        log.debug("读取路由统计失败，暂返回空统计：%s", exc)
        return {"version": 1, "days": {}}
    except Exception as exc:  # noqa: BLE001
        log.debug("读取路由统计失败，已重建：%s", exc)
        return {"version": 1, "days": {}}


@lru_cache(maxsize=1)
def _read_store(path, mtime_ns, size):
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("days"), dict):
        return data
    raise ValueError("路由统计结构无效")


def _prune_days_locked(store: dict, ref_day: str) -> None:
    days = store.get("days")
    if not isinstance(days, dict) or len(days) <= _MAX_DAYS:
        return
    try:
        cutoff = (datetime.strptime(ref_day, "%Y-%m-%d") - timedelta(days=_MAX_DAYS - 1)).strftime("%Y-%m-%d")
        for k in list(days.keys()):
            if str(k) < cutoff:
                days.pop(k, None)
    except Exception:  # noqa: BLE001
        # 兜底：保留最新 _MAX_DAYS 天
        for k in sorted(days.keys())[:-_MAX_DAYS]:
            days.pop(k, None)


def _save_locked(store: dict, ref_day: str) -> None:
    _prune_days_locked(store, ref_day)
    path = _metrics_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            path,
            json.dumps(store, ensure_ascii=False, separators=(",", ":")),
            attempts=2,
        )
        # Explicit invalidation covers Windows replacements that retain a
        # timestamp at the filesystem resolution boundary.
        _read_store.cache_clear()
    except Exception as exc:  # noqa: BLE001
        log.debug("写入路由统计跳过（不影响主流程）：%s", exc)


def _ensure_day_bucket(store: dict, day: str) -> dict:
    days = store.setdefault("days", {})
    bucket = days.get(day)
    if not isinstance(bucket, dict):
        bucket = _empty_day()
        days[day] = bucket
    bucket.setdefault("totals", _empty_counters())
    bucket.setdefault("by_event", {})
    bucket.setdefault("by_provider", {})
    bucket.setdefault("recent", [])
    return bucket


def _bump(mapping: dict, increments: dict) -> None:
    for k, delta in increments.items():
        if not delta:
            continue
        mapping[k] = int(mapping.get(k) or 0) + int(delta)


def _append_recent(bucket: dict, *, at: str, kind: str, event: str,
                   route: str = "", provider: str = "", detail: str = "") -> None:
    recent = bucket.setdefault("recent", [])
    recent.append({
        "at": at,
        "kind": kind,
        "event": event,
        "label": event_label(event),
        "route": route,
        "provider": str(provider or "")[:32],
        "detail": str(detail or "")[:40],
    })
    if len(recent) > _MAX_RECENT_PER_DAY:
        del recent[:-_MAX_RECENT_PER_DAY]


def _resolve_event(event=None, default="other") -> str:
    if event:
        return _normalize_event(event)
    try:
        from core.llm_route import current_event
        return _normalize_event(current_event(default=default))
    except Exception:  # noqa: BLE001
        return _normalize_event(default)


def _record(increments: dict, *, event=None, default_event="other",
            provider: str = "", kind: str = "", route: str = "",
            detail: str = "", now=None) -> None:
    dt = _now_dt(now)
    day = dt.strftime("%Y-%m-%d")
    at = dt.strftime("%Y-%m-%dT%H:%M:%S")
    ev = _resolve_event(event, default=default_event)
    prov = str(provider or "").strip()
    with _LOCK:
        try:
            store = _load_locked(strict=True)
        except OSError as exc:
            # 现有统计文件暂时不可读（例如 Windows 文件锁）：跳过本次落盘，
            # 避免用空骨架覆盖已有历史统计。
            log.debug("路由统计文件暂时不可读，跳过本次记录：%s", exc)
            return
        bucket = _ensure_day_bucket(store, day)
        _bump(bucket["totals"], increments)
        ev_map = bucket["by_event"].setdefault(ev, _empty_counters())
        _bump(ev_map, increments)
        if prov:
            prov_map = bucket["by_provider"].setdefault(prov, {})
            _bump(prov_map, increments)
        if kind:
            _append_recent(
                bucket, at=at, kind=kind, event=ev,
                route=route, provider=prov, detail=detail,
            )
        _save_locked(store, day)


def record_route(route: str, *, event=None, provider: str = "", now=None) -> None:
    """记录一次路由分发（网页版大模型 vs API）。"""
    r = str(route or "").strip().lower()
    if r == "web":
        inc = {"routes_total": 1, "web_routes": 1}
        detail = "路由至网页版"
    elif r == "api":
        inc = {"routes_total": 1, "api_routes": 1}
        detail = "路由至 API"
    else:
        return
    if not provider and r == "web":
        try:
            import config
            provider = str(getattr(config, "WEB_DRIVER_NAME", "") or "")
        except Exception:  # noqa: BLE001
            provider = ""
    _record(inc, event=event, provider=provider, kind="route",
            route=r, detail=detail, now=now)


def record_web_send(*, reused_session: bool = False, provider: str = "",
                    event=None, now=None) -> None:
    """记录一次网页版大模型真实发送消息。"""
    inc = {
        "web_sends": 1,
        "web_reused_chats": 1 if reused_session else 0,
        "web_new_chats": 0 if reused_session else 1,
    }
    _record(
        inc, event=event, provider=provider, kind="web_send",
        route="web", detail="复用会话" if reused_session else "新开对话",
        now=now,
    )


def record_api_call(*, provider: str = "", event=None, label: str = "",
                    now=None) -> None:
    """记录一次真实 HTTP API 模型请求。"""
    _record(
        {"api_calls": 1}, event=event, provider=provider, kind="api_call",
        route="api", detail=label or "API 请求", now=now,
    )


def record_login_check(*, provider: str = "", status: str = "unknown",
                       event=None, now=None) -> None:
    """记录一次真实浏览器登录状态检测（busy 跳过不计入）。"""
    st = str(status or "unknown").strip().lower()
    if st == "busy":
        return
    status_cn = {
        "ready": "已登录",
        "logged_out": "未登录",
        "restricted": "账号受限",
        "rate_limited": "频率限制",
        "challenge": "需人机验证",
        "unknown": "暂无法确认",
    }.get(st, st)
    _record(
        {"login_checks": 1}, event=event, default_event="setup:check",
        provider=provider, kind="login_check", detail=f"检测：{status_cn}",
        now=now,
    )


def record_login_trigger(*, provider: str = "", ok=None, event=None,
                         now=None) -> None:
    """记录一次主动拉起登录窗口（网页版大模型或知乎登录引导）。"""
    is_zhihu = str(provider or "").strip().lower() == "zhihu"
    inc = {"login_triggers": 1}
    if is_zhihu:
        inc["zhihu_login_triggers"] = 1
    detail = "登录成功" if ok is True else ("登录未完成" if ok is False else "已拉起登录")
    _record(
        inc, event=event, default_event="setup:login",
        provider=provider, kind="login_trigger", detail=detail, now=now,
    )


def record_login_required(*, provider: str = "", event=None, now=None) -> None:
    """记录一次运行中触发的登录失效（401 / 跳转登录页 / 知乎失效）。"""
    _record(
        {"login_required": 1}, event=event, provider=provider,
        kind="login_required", detail="登录失效拦截", now=now,
    )


def record_rate_limited(*, provider: str = "", event=None, now=None) -> None:
    """记录一次平台限流保护拦截（HTTP 429 / 频率限制）。"""
    _record(
        {"rate_limited": 1}, event=event, provider=provider,
        kind="rate_limited", detail="触发限流保护", now=now,
    )


def _aggregate_bucket(day_buckets: list[dict]) -> dict:
    totals = _empty_counters()
    by_event: dict[str, dict] = {}
    by_provider: dict[str, dict] = {}
    recent: list[dict] = []
    for b in day_buckets:
        if not isinstance(b, dict):
            continue
        _bump(totals, b.get("totals") or {})
        for ev, vals in (b.get("by_event") or {}).items():
            target = by_event.setdefault(ev, _empty_counters())
            _bump(target, vals or {})
        for prov, vals in (b.get("by_provider") or {}).items():
            target = by_provider.setdefault(prov, {})
            _bump(target, vals or {})
        recent.extend(b.get("recent") or [])

    events_list = []
    for ev, vals in by_event.items():
        row = {k: int(vals.get(k) or 0) for k in _COUNTER_KEYS}
        row["event"] = ev
        row["label"] = event_label(ev)
        row["group"] = event_group(ev)
        # 跳过全 0 的空行
        if any(row[k] > 0 for k in _COUNTER_KEYS):
            events_list.append(row)
    # 自动化事件优先，再按路由+发信活跃度倒序
    group_rank = {"automation": 0, "manual": 1, "setup": 2, "other": 3}
    events_list.sort(
        key=lambda r: (
            group_rank.get(r["group"], 9),
            -(r["routes_total"] * 10 + r["web_sends"] * 5 + r["api_calls"] * 5
              + r["login_triggers"] * 3 + r["login_checks"]),
            r["event"],
        )
    )

    providers_list = []
    for prov, vals in by_provider.items():
        row = {
            "provider": prov,
            "web_routes": int(vals.get("web_routes") or 0),
            "web_sends": int(vals.get("web_sends") or 0),
            "api_calls": int(vals.get("api_calls") or 0),
            "login_checks": int(vals.get("login_checks") or 0),
            "login_triggers": int(vals.get("login_triggers") or 0),
            "login_required": int(vals.get("login_required") or 0),
            "rate_limited": int(vals.get("rate_limited") or 0),
        }
        if any(row[k] > 0 for k in ("web_routes", "web_sends", "api_calls",
                                    "login_checks", "login_triggers",
                                    "login_required", "rate_limited")):
            providers_list.append(row)
    providers_list.sort(key=lambda r: -(r["web_sends"] * 5 + r["web_routes"] * 3
                                        + r["login_triggers"] * 2 + r["login_checks"]))

    recent.sort(key=lambda item: str(item.get("at") or ""), reverse=True)
    return {
        "totals": totals,
        "events": events_list,
        "providers": providers_list,
        "recent": recent[:15],
    }


def get_summary(*, days: int = 7, day: str | None = None, now=None) -> dict:
    """返回今日 + 近 N 天路由、发信、登录统计快照（供自动化面板展示）。"""
    dt = _now_dt(now)
    today = day or dt.strftime("%Y-%m-%d")
    days = max(1, min(int(days or 7), _MAX_DAYS))
    try:
        base_dt = datetime.strptime(today, "%Y-%m-%d")
    except ValueError:
        base_dt = dt
        today = dt.strftime("%Y-%m-%d")
    window_keys = [(base_dt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]

    with _LOCK:
        store = _load_locked()
        all_days = store.get("days") or {}
        today_bucket = all_days.get(today)
        window_buckets = [all_days[k] for k in window_keys if k in all_days]

    active_route = "web"
    active_driver = ""
    try:
        import config
        active_route = str(getattr(config, "LLM_MODE", "web") or "web").lower()
        active_driver = str(getattr(config, "WEB_DRIVER_NAME", "") or "")
    except Exception:  # noqa: BLE001
        pass

    return {
        "active_route": active_route,
        "active_driver": active_driver,
        "day": today,
        "today": _aggregate_bucket([today_bucket] if today_bucket else []),
        "window": {
            "days": days,
            **_aggregate_bucket(window_buckets),
        },
    }
