"""路由和登录统计与 API 日预算共用 V7 账本。普通统计允许跳过，受保护的预占必须落盘。"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from functools import lru_cache
import json
import logging
import math
from pathlib import Path
import threading

from core.atomic_file import atomic_write_text
from core.file_lock import exclusive_file_lock
from llm_token_tracker import (
    Usage, beijing_now as _beijing_dt, estimate_call_cost_rmb,
    is_deepseek_offpeak, measure_usage,
)

log = logging.getLogger(__name__)

_LOCK = threading.RLock()
_MAX_DAYS = 14
_MAX_RECENT_PER_DAY = 30


@contextmanager
def _ledger_lock(timeout_s: float = 5.0):
    with _LOCK, exclusive_file_lock(_metrics_path().with_suffix(".lock"), timeout_s):
        # 其他进程可能刚替换过同大小、同时间戳的文件。
        _read_store.cache_clear()
        yield


def _validate_store_bucket(store: dict, day: str) -> str | None:
    if not isinstance(store, dict) or not isinstance(store.get("days"), dict):
        return "路由统计结构无效"
    bucket = store["days"].get(day, {})
    if not isinstance(bucket, dict):
        return f"当日条目非对象（{day}）"
    totals = bucket.get("totals", {})
    if not isinstance(totals, dict):
        return f"totals 非对象（{day}）"
    calls = totals.get("api_calls", 0)
    for value in (calls, bucket.get("api_cost_rmb", 0), bucket.get("api_reserved_rmb", 0)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"预算字段类型非法（{type(value).__name__}）"
        if not math.isfinite(value) or value < 0:
            return "预算字段包含非有限或负值"
    if int(calls) != calls:
        return "api_calls 非整数"
    return None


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
        "api_cost_rmb": 0.0,
        "api_reserved_rmb": 0.0,
        "by_event": {},
        "by_provider": {},
        "recent": [],
    }


def _normalize_event(event) -> str:
    return str(event or "").strip() or "other"


def _event_meta(event) -> tuple[str, str]:
    key = _normalize_event(event)
    if key in EVENT_META:
        return EVENT_META[key]
    prefix, separator, name = key.partition(":")
    for source, label, group in (
        ("auto", "自动化", "automation"), ("manual", "手动", "manual"), ("setup", "设置", "setup"),
    ):
        if separator and prefix == source:
            return f"{label}·{name}", group
    return key, "other"


def event_label(event: str) -> str:
    return _event_meta(event)[0]


def event_group(event: str) -> str:
    return _event_meta(event)[1]


def _now_dt(now=None) -> datetime:
    if isinstance(now, datetime):
        return now
    return datetime.now()


def _load_locked(*, strict: bool = False) -> dict:
    path = _metrics_path()
    try:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return {"version": 1, "days": {}}
        return deepcopy(_read_store(path.resolve(), stat.st_mtime_ns, stat.st_size, stat.st_ino))
    except Exception as exc:
        if strict:
            raise
        log.debug("读取路由统计失败，暂返回空统计：%s", exc)
        return {"version": 1, "days": {}}


@lru_cache(maxsize=1)
def _read_store(path, mtime_ns, size, file_id):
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


def _save_locked(store: dict, ref_day: str, *, strict: bool = False) -> bool:
    _prune_days_locked(store, ref_day)
    path = _metrics_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            path,
            json.dumps(store, ensure_ascii=False, separators=(",", ":")),
            attempts=2,
        )
        # 本进程每次提交都立即使读缓存失效。
        _read_store.cache_clear()
        return True
    except Exception as exc:  # noqa: BLE001
        log.debug("写入路由统计跳过（不影响主流程）：%s", exc)
        if strict:
            raise
        return False


def _checked_store(day: str) -> dict:
    store = _load_locked(strict=True)
    error = _validate_store_bucket(store, day)
    if error:
        raise ValueError(error)
    return store


def _update_day(day, change, *, create=True) -> str:
    """串行修改当天台账，返回拒绝原因或空串。读取失败绝不覆盖历史。"""
    stage = "加锁失败"
    try:
        with _ledger_lock():
            stage = "损坏或不可读"
            store = _checked_store(day)
            days = store["days"]
            if not create and day not in days:
                return "预占日期已过期"
            bucket = days.setdefault(day, {})
            for key, default in _empty_day().items():
                bucket.setdefault(key, default)
            reason = change(bucket)
            if reason:
                return reason
            stage = "落盘失败"
            _save_locked(store, day, strict=True)
            return ""
    except Exception as exc:
        log.debug("API 日预算账本%s，跳过本次更新：%s", stage, exc)
        return f"API 日预算账本{stage}（{exc}），安全熔断以防止超额计费"


def _bump(mapping: dict, increments: dict) -> None:
    for k, delta in increments.items():
        if not delta:
            continue
        mapping[k] = int(mapping.get(k) or 0) + int(delta)


def _add_event(bucket, increments, *, dt, kind, event, provider, route, detail):
    _bump(bucket["totals"], increments)
    _bump(bucket["by_event"].setdefault(event, _empty_counters()), increments)
    if provider:
        _bump(bucket["by_provider"].setdefault(provider, {}), increments)
    recent = bucket["recent"]
    recent.append({
        "at": dt.strftime("%Y-%m-%dT%H:%M:%S"),
        "kind": kind,
        "event": event,
        "label": event_label(event),
        "route": route,
        "provider": provider[:32],
        "detail": str(detail or "")[:40],
    })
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
            provider: str = "", kind: str, route: str = "",
            detail: str = "", now=None) -> None:
    dt = _now_dt(now)
    ev = _resolve_event(event, default=default_event)
    prov = str(provider or "").strip()

    def record(bucket):
        _add_event(bucket, increments, dt=dt, kind=kind, event=ev,
                   provider=prov, route=route, detail=detail)

    _update_day(dt.strftime("%Y-%m-%d"), record)


def _active_route():
    try:
        import config
        mode = str(getattr(config, "LLM_MODE", "web") or "web").lower()
        return mode, str(getattr(config, "WEB_DRIVER_NAME", "") or "")
    except Exception:
        return "web", ""


def record_route(route: str, *, event=None, provider: str = "", now=None) -> None:
    """记录一次路由分发。"""
    route = str(route or "").strip().lower()
    if route not in ("web", "api"):
        return
    if route == "web" and not provider:
        provider = _active_route()[1]
    _record({"routes_total": 1, f"{route}_routes": 1}, event=event, provider=provider,
            kind="route", route=route, detail="路由至网页版" if route == "web" else "路由至 API", now=now)


def record_web_send(*, reused_session: bool = False, provider: str = "",
                    event=None, now=None) -> None:
    """记录一次网页版大模型真实发送消息。"""
    counter = "web_reused_chats" if reused_session else "web_new_chats"
    _record({"web_sends": 1, counter: 1}, event=event, provider=provider, kind="web_send",
            route="web", detail="复用会话" if reused_session else "新开对话", now=now)


def record_api_call(*, provider: str = "", event=None, label: str = "",
                    now=None) -> None:
    """记录一次真实 HTTP API 模型请求。"""
    _record(
        {"api_calls": 1}, event=event, provider=provider, kind="api_call",
        route="api", detail=label or "API 请求", now=now,
    )


def _budget_limits() -> tuple[bool, int, float]:
    try:
        from config import story as story_cfg
        enabled = bool(getattr(story_cfg, "API_DAILY_BUDGET_GUARD_ENABLE", True))
        max_calls = int(getattr(story_cfg, "API_DAILY_MAX_CALLS", 24) or 0)
        max_rmb = float(getattr(story_cfg, "API_DAILY_MAX_RMB", 3.0) or 0.0)
        return enabled, max_calls, max_rmb
    except Exception:  # noqa: BLE001
        return True, 24, 3.0


def _default_reserve_rmb(provider: str, dt: datetime, *,
                         max_tokens: int | None = None,
                         prompt_chars: int = 0) -> float:
    """估算单次在途请求的保守人民币预占额，覆盖请求实际输入规模与 max_tokens 上限。"""
    p = str(provider or "").lower()
    base = 0.25 if "pro" in p else 0.08
    if "deepseek" in p and is_deepseek_offpeak(dt):
        base *= 0.5
    try:
        output = int(max_tokens or 0)
        if output > 0:
            prompt = max(256, 2 * int(prompt_chars or 0))
            usage = {"prompt_tokens": prompt, "completion_tokens": output}
            base = max(base, estimate_call_cost_rmb(provider, usage, now=dt))
    except (TypeError, ValueError, OverflowError):
        pass
    return round(base, 4)


def _budget_reason(bucket, limits, reserve_rmb=0.0):
    enabled, max_calls, max_rmb = limits
    if not enabled:
        return ""
    calls = int(bucket.get("totals", {}).get("api_calls", 0))
    # 账本按百万分之一元结算，展示时才舍入至四位。
    cost = round(bucket.get("api_cost_rmb", 0.0) + bucket.get("api_reserved_rmb", 0.0), 6)
    if max_calls > 0 and calls >= max_calls:
        return (
            f"今日 API 调用已达安全上限（{calls}/{max_calls} 次，"
            f"今日预估 ¥{cost:.2f}），自动熔断以防止超额计费"
        )
    if max_rmb > 0 and (cost >= max_rmb or round(cost + reserve_rmb, 6) > max_rmb):
        return (
            f"今日 API 花费已达安全上限（¥{cost:.2f}/¥{max_rmb:.2f}，"
            f"共 {calls} 次调用），自动熔断以防止超额计费"
        )
    return ""


def reserve_api_call(*, provider: str = "", event=None, label: str = "",
                     reserve_rmb: float | None = None,
                     max_tokens: int | None = None,
                     prompt_chars: int = 0, now=None) -> tuple[bool, dict | str]:
    """一次锁内校验、计次和预占。关闭防护后仍须尊重锁和原有台账。"""
    dt = _beijing_dt(now)
    day = dt.strftime("%Y-%m-%d")
    ev = _resolve_event(event)
    prov = str(provider or "").strip()
    limits = _budget_limits()
    amount = (
        _default_reserve_rmb(prov, dt, max_tokens=max_tokens, prompt_chars=prompt_chars)
        if reserve_rmb is None else max(0.0, float(reserve_rmb))
    )

    def reserve(bucket):
        reason = _budget_reason(bucket, limits, amount)
        if reason:
            return reason
        _add_event(bucket, {"api_calls": 1}, dt=dt, kind="api_call", event=ev,
                   provider=prov, route="api", detail=label or "API 请求")
        bucket["api_reserved_rmb"] = round(bucket["api_reserved_rmb"] + amount, 6)

    error = _update_day(day, reserve)
    if error and limits[0]:
        return False, error
    return True, {
        "day": day,
        "reserved_at": dt,
        "reserved_rmb": 0.0 if error else amount,
        "provider": prov,
    }


def _settle(day, reservation, *, cost=0.0, complete=True, provider=""):
    """同一请求只抵扣自身预占。部分用量可由完整回执补足，落盘后才标记。"""
    with _LOCK:
        if reservation.get("_closed"):
            return
        paid = reservation.get("_accounted_rmb", 0.0)
        delta = max(0.0, cost - paid)
        pending = max(0.0, float(reservation.get("reserved_rmb") or 0) - paid)
        release = pending if complete else min(pending, delta)
        if not delta and not release:
            return

        def settle(bucket):
            remaining = bucket["api_reserved_rmb"] - release
            bucket["api_reserved_rmb"] = round(max(0.0, remaining), 6)
            if delta:
                bucket["api_cost_rmb"] = round(bucket["api_cost_rmb"] + delta, 6)
                if provider:
                    row = bucket["by_provider"].setdefault(provider, {})
                    row["api_cost_rmb"] = round(float(row.get("api_cost_rmb") or 0) + delta, 6)

        if not _update_day(day, settle, create=cost > 0) and reservation:
            reservation["_accounted_rmb"] = paid + delta
            reservation["_closed"] = complete


def release_api_reservation(reservation: dict | None) -> None:
    """仅在明确未产生服务端计费时释放在途费用，已登记的调用次数不回滚。"""
    if isinstance(reservation, dict):
        day = str(reservation.get("day") or "").strip()
        if day:
            _settle(day, reservation)


def record_api_usage(*, provider: str = "", model: str = "", usage: dict | Usage | None = None,
                     cost_rmb: float | None = None, event=None, day: str | None = None,
                     reservation: dict | None = None, now=None) -> float:
    """按实际用量结算至预占日。未计价保留预占，缺输入或输出只冲抵已确认金额。"""
    res = reservation if isinstance(reservation, dict) else {}
    dt = _beijing_dt(now or res.get("reserved_at"))
    biz_day = str(res.get("day") or day or dt.strftime("%Y-%m-%d")).strip()
    complete = True
    try:
        if cost_rmb is None:
            if not isinstance(usage, Usage):
                usage = measure_usage(model or provider, usage, now=dt)
            complete = usage.prompt_tokens > 0 and usage.completion_tokens > 0
            cost_rmb = usage.accrued_cost
        cost = float(cost_rmb)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(cost) or cost <= 0:
        return 0.0
    prov = str(provider or model or "").strip()
    _settle(biz_day, res, cost=cost, complete=complete, provider=prov)
    return cost


def get_today_api_usage(*, now=None) -> dict:
    """返回北京时间当日累计调用次数、已结算金额和在途金额。"""
    day = _beijing_dt(now).strftime("%Y-%m-%d")
    with _LOCK:
        store = _load_locked()
        bucket = {} if _validate_store_bucket(store, day) else store["days"].get(day, {})
    return {
        "day": day,
        "api_calls": int(bucket.get("totals", {}).get("api_calls", 0)),
        "api_cost_rmb": round(float(bucket.get("api_cost_rmb", 0.0)), 4),
        "api_reserved_rmb": round(float(bucket.get("api_reserved_rmb", 0.0)), 4),
    }


def check_api_daily_budget(*, now=None) -> tuple[bool, str]:
    """预检与实际预占共用判断，包含所有在途请求。"""
    limits = _budget_limits()
    if not limits[0]:
        return True, ""
    day = _beijing_dt(now).strftime("%Y-%m-%d")
    try:
        with _ledger_lock():
            bucket = _checked_store(day)["days"].get(day, {})
            reason = _budget_reason(bucket, limits)
    except Exception as exc:
        return False, f"API 日预算账本不可用（{exc}），安全熔断以防止超额计费"
    return not reason, reason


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
        for key, rows in (("by_event", by_event), ("by_provider", by_provider)):
            for name, counts in (b.get(key) or {}).items():
                _bump(rows.setdefault(name, {}), counts or {})
        recent.extend(b.get("recent") or [])

    events_list = []
    for ev, vals in by_event.items():
        row = {k: int(vals.get(k) or 0) for k in _COUNTER_KEYS}
        row["event"] = ev
        row["label"], row["group"] = _event_meta(ev)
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

    provider_keys = (
        "web_routes", "web_sends", "api_calls", "login_checks", "login_triggers",
        "login_required", "rate_limited",
    )
    providers_list = []
    for prov, vals in by_provider.items():
        row = {key: int(vals.get(key) or 0) for key in provider_keys}
        if any(value > 0 for value in row.values()):
            providers_list.append({"provider": prov, **row})
    providers_list.sort(key=lambda r: -(r["web_sends"] * 5 + r["web_routes"] * 3
                                        + r["login_triggers"] * 2 + r["login_checks"]))

    recent.sort(key=lambda item: str(item.get("at") or ""), reverse=True)
    total_cost = round(sum(float(b.get("api_cost_rmb") or 0.0) for b in day_buckets if isinstance(b, dict)), 4)
    return {
        "totals": totals,
        "api_cost_rmb": total_cost,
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

    active_route, active_driver = _active_route()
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
