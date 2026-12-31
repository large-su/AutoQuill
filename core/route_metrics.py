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

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import threading
import time

from core.atomic_file import atomic_write_text

log = logging.getLogger(__name__)

_LOCK = threading.RLock()
_MAX_DAYS = 14
_MAX_RECENT_PER_DAY = 30


@contextmanager
def _ledger_lock(timeout_s: float = 5.0):
    """Process- and thread-safe lock serializing all route_metrics read-modify-write ops.

    Propagates OSError/TimeoutError so fail-closed budget guards never run unlocked.
    """
    with _LOCK:
        lock_path = _metrics_path().with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+b")
        locked = False
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                if fh.tell() == 0 and os.path.getsize(lock_path) == 0:
                    fh.write(b"0")
                    fh.flush()
                deadline = time.monotonic() + timeout_s
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("route_metrics 跨进程锁超时")
                        time.sleep(0.02)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked = True
            _read_store.cache_clear()
            yield
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass


def _validate_store_bucket(store: dict, day: str) -> str | None:
    """Return error description if store or day's budget fields are malformed; else None."""
    import math
    if not isinstance(store, dict):
        return "顶层结构非对象"
    days_map = store.get("days")
    if days_map is not None and not isinstance(days_map, dict):
        return "days 非对象"
    if isinstance(days_map, dict) and day in days_map:
        bucket = days_map[day]
        if not isinstance(bucket, dict):
            return f"当日条目非对象（{day}）"
        totals = bucket.get("totals")
        if totals is not None and not isinstance(totals, dict):
            return f"totals 非对象（{day}）"
        t_map = totals or {}
        raw_calls = t_map.get("api_calls", 0)
        raw_cost = bucket.get("api_cost_rmb", 0.0)
        raw_res = bucket.get("api_reserved_rmb", 0.0)
        for v in (raw_calls, raw_cost, raw_res):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return f"预算字段类型非法（{type(v).__name__}）"
            fv = float(v)
            if not math.isfinite(fv) or fv < 0:
                return "预算字段包含非有限或负值"
        if int(float(raw_calls)) != float(raw_calls):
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
        if strict:
            raise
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
        # Explicit invalidation covers Windows replacements that retain a
        # timestamp at the filesystem resolution boundary.
        _read_store.cache_clear()
        return True
    except Exception as exc:  # noqa: BLE001
        log.debug("写入路由统计跳过（不影响主流程）：%s", exc)
        if strict:
            raise
        return False


def _ensure_day_bucket(store: dict, day: str) -> dict:
    days = store.setdefault("days", {})
    bucket = days.get(day)
    if not isinstance(bucket, dict):
        bucket = _empty_day()
        days[day] = bucket
    bucket.setdefault("totals", _empty_counters())
    bucket.setdefault("api_cost_rmb", 0.0)
    bucket.setdefault("api_reserved_rmb", 0.0)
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
    try:
        with _ledger_lock():
            try:
                store = _load_locked(strict=True)
            except Exception as exc:  # noqa: BLE001
                # 现有统计文件暂时不可读或损坏：绝不用空骨架覆盖，防止破坏日预算 fail-closed 状态
                log.debug("路由统计文件不可读或损坏，跳过本次非预算记录：%s", exc)
                return
            bad = _validate_store_bucket(store, day)
            if bad:
                log.warning("路由统计当日账本异常（%s），拒绝覆盖以保护日预算熔断状态", bad)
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
    except (OSError, TimeoutError) as exc:
        log.debug("路由统计跨进程锁不可用，跳过本次非预算记录：%s", exc)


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


def _budget_limits() -> tuple[bool, int, float]:
    try:
        from config import story as story_cfg
        enabled = bool(getattr(story_cfg, "API_DAILY_BUDGET_GUARD_ENABLE", True))
        max_calls = int(getattr(story_cfg, "API_DAILY_MAX_CALLS", 24) or 0)
        max_rmb = float(getattr(story_cfg, "API_DAILY_MAX_RMB", 3.0) or 0.0)
        return enabled, max_calls, max_rmb
    except Exception:  # noqa: BLE001
        return True, 24, 3.0


def _beijing_dt(now=None) -> datetime:
    try:
        from llm_token_tracker import beijing_now
        return beijing_now(now)
    except Exception:  # noqa: BLE001
        return _now_dt(now)


def _default_reserve_rmb(provider: str, dt: datetime, *,
                         max_tokens: int | None = None,
                         prompt_chars: int = 0) -> float:
    """估算单次在途请求的保守人民币预占额，覆盖请求实际输入规模与 max_tokens 上限。"""
    p = str(provider or "").lower()
    base = 0.25 if "pro" in p else 0.08
    try:
        from llm_token_tracker import estimate_call_cost_rmb, is_deepseek_offpeak
        if "deepseek" in p and is_deepseek_offpeak(dt):
            base *= 0.5
        if max_tokens is not None and int(max_tokens) > 0:
            est_in = max(256, int(max(0, int(prompt_chars or 0)) * 2.0))
            est_out = int(max_tokens)
            upper = estimate_call_cost_rmb(
                provider,
                {"prompt_tokens": est_in, "completion_tokens": est_out},
                now=dt,
            )
            if upper > base:
                base = upper
    except Exception:  # noqa: BLE001
        pass
    return round(base, 4)


def reserve_api_call(*, provider: str = "", event=None, label: str = "",
                     reserve_rmb: float | None = None,
                     max_tokens: int | None = None,
                     prompt_chars: int = 0, now=None) -> tuple[bool, dict | str]:
    """原子校验日预算并同时预占一次真实 HTTP API 调用次数与在途估算费用。

    在跨进程文件锁 + 线程锁内完成：严格读取账本（损坏/不可读均 fail-closed）-> 校验次数与
    （已结算+在途预占+本次预占）费用上限 -> 记账一次 api_calls 与 api_reserved_rmb -> 原子落盘。
    返回 (True, reservation_dict) 或 (False, reason_str)。
    """
    dt = _beijing_dt(now)
    day = dt.strftime("%Y-%m-%d")
    at = dt.strftime("%Y-%m-%dT%H:%M:%S")
    ev = _resolve_event(event, default="other")
    prov = str(provider or "").strip()
    enabled, max_calls, max_rmb = _budget_limits()
    est_reserve = (
        _default_reserve_rmb(prov, dt, max_tokens=max_tokens, prompt_chars=prompt_chars)
        if reserve_rmb is None else max(0.0, float(reserve_rmb))
    )

    try:
        lock_ctx = _ledger_lock()
        lock_ctx.__enter__()
    except Exception as exc:  # noqa: BLE001
        if enabled:
            return False, f"API 日预算账本加锁失败（{exc}），安全熔断以防止超额计费"
        lock_ctx = None

    try:
        try:
            store = _load_locked(strict=True)
        except Exception as exc:  # noqa: BLE001
            if enabled:
                return False, f"API 日预算账本损坏或不可读（{exc}），安全熔断以防止超额计费"
            store = {"version": 1, "days": {}}

        bad = _validate_store_bucket(store, day)
        if bad:
            if enabled:
                return False, f"API 日预算账本损坏（{bad}），安全熔断以防止超额计费"
            # Guard disabled: do not overwrite corrupted disk state; skip ledger mutation safely
            return True, {
                "day": day,
                "reserved_at": dt,
                "reserved_rmb": 0.0,
                "provider": prov,
            }

        bucket = _ensure_day_bucket(store, day)
        totals = bucket.get("totals") or {}
        cur_calls = int(float(totals.get("api_calls", 0)))
        cur_cost = round(float(bucket.get("api_cost_rmb", 0.0)), 4)
        cur_reserved = round(float(bucket.get("api_reserved_rmb", 0.0)), 4)
        effective_cost = round(cur_cost + cur_reserved, 4)

        if enabled:
            if max_calls > 0 and cur_calls >= max_calls:
                return False, (
                    f"今日 API 调用已达安全上限（{cur_calls}/{max_calls} 次，"
                    f"今日预估 ¥{effective_cost:.2f}），自动熔断以防止超额计费"
                )
            if max_rmb > 0 and (effective_cost >= max_rmb or effective_cost + est_reserve > max_rmb):
                return False, (
                    f"今日 API 花费已达安全上限（¥{effective_cost:.2f}/¥{max_rmb:.2f}，"
                    f"共 {cur_calls} 次调用），自动熔断以防止超额计费"
                )

        inc = {"api_calls": 1}
        _bump(bucket["totals"], inc)
        bucket["api_reserved_rmb"] = round(cur_reserved + est_reserve, 6)
        ev_map = bucket["by_event"].setdefault(ev, _empty_counters())
        _bump(ev_map, inc)
        if prov:
            prov_map = bucket["by_provider"].setdefault(prov, {})
            _bump(prov_map, inc)
        _append_recent(
            bucket, at=at, kind="api_call", event=ev,
            route="api", provider=prov, detail=label or "API 请求",
        )
        try:
            _save_locked(store, day, strict=enabled)
        except Exception as exc:  # noqa: BLE001
            if enabled:
                return False, f"API 日预算账本落盘失败（{exc}），安全熔断以防止超额计费"
        return True, {
            "day": day,
            "reserved_at": dt,
            "reserved_rmb": est_reserve,
            "provider": prov,
        }
    finally:
        if lock_ctx is not None:
            lock_ctx.__exit__(None, None, None)


def release_api_reservation(reservation: dict | None) -> None:
    """仅在明确未产生服务端计费（如连接失败/非 200）时释放本次在途费用预占。"""
    if not isinstance(reservation, dict):
        return
    day = str(reservation.get("day") or "").strip()
    rem = max(0.0, float(reservation.get("reserved_rmb") or 0.0))
    if not day or rem <= 0.0:
        return
    try:
        with _ledger_lock():
            try:
                store = _load_locked(strict=True)
            except Exception:  # noqa: BLE001
                return
            if _validate_store_bucket(store, day):
                return
            bucket = (store.get("days") or {}).get(day)
            if not isinstance(bucket, dict):
                return
            cur_res = max(0.0, float(bucket.get("api_reserved_rmb") or 0.0))
            bucket["api_reserved_rmb"] = round(max(0.0, cur_res - rem), 6)
            _save_locked(store, day)
    except Exception:  # noqa: BLE001
        return


def record_api_usage(*, provider: str = "", model: str = "", usage: dict | None = None,
                     cost_rmb: float | None = None, event=None, day: str | None = None,
                     reservation: dict | None = None, now=None) -> float:
    """记录单次 API 请求的实际估算费用（人民币）并结算对应的在途预占额度。"""
    res_dt = reservation.get("reserved_at") if isinstance(reservation, dict) else None
    dt = _beijing_dt(now or res_dt)
    biz_day = (
        str(reservation.get("day") or "").strip()
        if isinstance(reservation, dict) and reservation.get("day")
        else (str(day).strip() if day else dt.strftime("%Y-%m-%d"))
    )
    reserved_rmb = (
        max(0.0, float(reservation.get("reserved_rmb") or 0.0))
        if isinstance(reservation, dict) else 0.0
    )
    usage_complete = True
    if cost_rmb is None:
        try:
            from llm_token_tracker import estimate_call_cost_rmb, extract_usage_tokens
            _p_tok, _c_tok, _h_tok = extract_usage_tokens(usage or {})
            usage_complete = bool(isinstance(usage, dict) and _p_tok > 0 and _c_tok > 0)
            cost_rmb = estimate_call_cost_rmb(model or provider, usage, now=dt)
        except Exception:  # noqa: BLE001
            usage_complete = False
            cost_rmb = 0.0
    try:
        import math
        val = float(cost_rmb or 0.0)
        delta = val if (math.isfinite(val) and val > 0.0) else 0.0
    except (TypeError, ValueError):
        delta = 0.0
    if delta <= 0.0:
        # 无法从 usage 得出有效正向费用（如 usage={} / 缺 token 细分 / 未知定价）：
        # 保留在途预占不释放，杜绝通过空 usage 绕过 RMB 日预算熔断。
        return 0.0
    # 若服务端返回的 usage 缺失 completion_tokens，仅按已确认的 delta 冲抵部分预占，
    # 保守保留剩余预占，防止仅上报输入费用就清空整笔高额输出预占
    release_amt = reserved_rmb if usage_complete else min(reserved_rmb, delta)
    prov = str(provider or model or "").strip()
    try:
        with _ledger_lock():
            try:
                store = _load_locked(strict=True)
            except Exception as exc:  # noqa: BLE001
                log.debug("路由统计文件暂时不可读，保留预占跳过结算：%s", exc)
                return delta
            if _validate_store_bucket(store, biz_day):
                log.warning("路由统计当日账本异常，保留原状跳过结算")
                return delta
            bucket = _ensure_day_bucket(store, biz_day)
            cur_res = max(0.0, float(bucket.get("api_reserved_rmb") or 0.0))
            bucket["api_reserved_rmb"] = round(max(0.0, cur_res - release_amt), 6)
            bucket["api_cost_rmb"] = round(float(bucket.get("api_cost_rmb") or 0.0) + delta, 6)
            if prov:
                prov_map = bucket["by_provider"].setdefault(prov, {})
                prov_map["api_cost_rmb"] = round(float(prov_map.get("api_cost_rmb") or 0.0) + delta, 6)
            _save_locked(store, biz_day)
    except Exception as exc:  # noqa: BLE001
        log.debug("路由统计结算加锁异常，保留预占：%s", exc)
    return delta


def get_today_api_usage(*, now=None) -> dict:
    """返回今日累计 API 调用次数、已结算费用及在途预占费用（人民币）。"""
    dt = _beijing_dt(now)
    day = dt.strftime("%Y-%m-%d")
    with _LOCK:
        store = _load_locked()
        bucket = (store.get("days") or {}).get(day) or {}
    totals = bucket.get("totals") or {}
    settled = round(float(bucket.get("api_cost_rmb") or 0.0), 4)
    reserved = round(max(0.0, float(bucket.get("api_reserved_rmb") or 0.0)), 4)
    return {
        "day": day,
        "api_calls": int(totals.get("api_calls") or 0),
        "api_cost_rmb": settled,
        "api_reserved_rmb": reserved,
    }


def check_api_daily_budget(*, now=None) -> tuple[bool, str]:
    """检查今日 API 调用次数与估算花费是否触及日预算熔断线。

    返回 (allowed: bool, reason: str)。
    """
    enabled, max_calls, max_rmb = _budget_limits()
    if not enabled:
        return True, ""
    usage = get_today_api_usage(now=now)
    if max_calls > 0 and usage["api_calls"] >= max_calls:
        return False, (
            f"今日 API 调用已达安全上限（{usage['api_calls']}/{max_calls} 次，"
            f"今日预估 ¥{usage['api_cost_rmb']:.2f}），自动熔断以防止超额计费"
        )
    if max_rmb > 0 and usage["api_cost_rmb"] >= max_rmb:
        return False, (
            f"今日 API 花费已达安全上限（¥{usage['api_cost_rmb']:.2f}/¥{max_rmb:.2f}，"
            f"共 {usage['api_calls']} 次调用），自动熔断以防止超额计费"
        )
    return True, ""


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
