# ============================================================
# webui/api_setup.py — 安装引导域：状态/APIKey/连通测试/知乎与网页版登录
# P0 拆分自 server.py；处理函数逐字搬运，仅装饰器前缀 app->router。
# 行为守护：tests/test_webui_server 全量端点断言。
# ============================================================

import json
import logging
import os
import re
import threading

import requests
import time

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import StreamingResponse
from pathlib import Path
from pydantic import BaseModel

from .common import (_llm_configured, _require_llm_ready)
from .run_manager import runner

log = logging.getLogger(__name__)

router = APIRouter()

_login_thread = None
_login_error = ""
_login_kind = ""  # 当前登录引导的站点："zhihu" / "deepseek" / ""
_login_driver = ""

# web_llm_logged_in 检查要启动独立浏览器，约数秒；缓存避免首启轮询
# 反复拉起 Edge（_WEB_LLM_CACHE_TTL 秒内复用结果）。
# ★ 按驱动名分别缓存（2026-09 修复）：DeepSeek 已登录 ≠ Doubao 已登录，
# 切换网页版大模型后若沿用旧缓存会误放行（用户实测：切豆包不弹登录）。
_WEB_LLM_CACHE_TTL = 600.0
_web_llm_cache = {}           # {驱动名: {"ts": float, "ok": bool}}
# 检查浏览器起不来/导航失败不等于退出登录。短时记住诊断，避免状态轮询反复
# 拉起 Edge；与上面的登录事实缓存分开，不能覆盖最后一次明确判断结果。
_WEB_LLM_CHECK_ERROR_TTL = 3.0
_web_llm_check_errors = {}    # {驱动名: {"ts": float}}
_web_llm_cache_lock = threading.Lock()


def _web_llm_cache_key():
    from config import WEB_DRIVER_NAME
    return WEB_DRIVER_NAME


def _setup_version():
    from core.version import VERSION
    return VERSION


def _browser_lock_free():
    """独占 profile 的浏览器锁当前是否空闲（非阻塞探测）。

    为什么必须探这一下（2026-09-23 修）：登录引导会把 _browser_lock 持满整个
    等待窗口（最长 5 分钟）。setup/status 若照旧去发起真实检测，就会一直阻塞
    在锁上——前端每 2.5~3 秒轮询一次，很快把 FastAPI 线程池占满，整个控制台
    （包括「登录完成没有」的那个轮询）一起卡死。锁被占时不做真实检测：沿用
    上次结果（没有就按未登录，此时界面本来就在引导登录），并且**不写缓存**，
    等对方放手后下一轮再实测。
    """
    try:
        from web_drivers.browser_pool import (
            _browser_lock, live_browsers, profile_in_use,
        )
    except Exception:             # noqa: BLE001 理论上不会发生
        return True
    # ★ 2026-09-26：有浏览器活着（共享任务浏览器 / 登录引导 / 抓取）也算忙——
    # 这时再起一个实例必然 exitCode=21 失败，旧代码还会触发「清理残留进程」
    # 把正在干活的浏览器杀掉。忙就只回报缓存值、不发起检测。
    if profile_in_use() or live_browsers() > 0:
        return False
    if not _browser_lock.acquire(blocking=False):
        return False
    _browser_lock.release()
    return True


def _web_llm_logged_in_cached(driver=None):
    """带缓存的登录态检测（按 driver 区分缓存；默认当前驱动）。

    driver: 指定目标驱动名（切换网页版大模型时预检用，避免用旧驱动的
    缓存结果）。加锁去重：真实检测（独立浏览器，约 5s）进行中时，
    前端 setup/status 每 2.5s 的并发轮询不再各自排队启动浏览器。
    浏览器被登录引导独占时不做检测、也不写缓存（见 _browser_lock_free）。
    """
    from config import WEB_DRIVER_NAME
    key = driver or WEB_DRIVER_NAME
    with _web_llm_cache_lock:
        entry = _web_llm_cache.get(key)
        now = time.time()
        if entry and now - entry["ts"] < _WEB_LLM_CACHE_TTL:
            return entry["ok"]
        check_error = _web_llm_check_errors.get(key)
        if (check_error
                and now - check_error["ts"] < _WEB_LLM_CHECK_ERROR_TTL):
            return entry["ok"] if entry else False
        if not _browser_lock_free():
            # 登录引导/任务正独占 profile：直接返回（绝不排队等锁）
            return entry["ok"] if entry else False
        try:
            ok = _web_llm_logged_in_for(key)
        except Exception as exc:
            from web_drivers.browser_pool import (
                WebAccountRestricted,
                WebLoginCheckError,
                WebRateLimited,
                WebVerificationRequired,
            )
            if isinstance(exc, WebAccountRestricted):
                from web_drivers import account_status
                account_status.remember_status(key, "restricted", str(exc))
                _web_llm_cache[key] = {"ts": time.time(), "ok": False}
                _web_llm_check_errors.pop(key, None)
                return False
            if isinstance(exc, WebRateLimited):
                from web_drivers import account_status
                account_status.remember_status(key, "rate_limited", str(exc))
                _web_llm_cache[key] = {"ts": time.time(), "ok": False}
                _web_llm_check_errors.pop(key, None)
                return False
            if isinstance(exc, WebVerificationRequired):
                from web_drivers import account_status
                account_status.remember_status(key, "challenge", str(exc))
                _web_llm_cache[key] = {"ts": time.time(), "ok": False}
                _web_llm_check_errors.pop(key, None)
                return False
            if not isinstance(exc, WebLoginCheckError):
                raise
            _web_llm_check_errors[key] = {"ts": time.time()}
            return entry["ok"] if entry else False
        _web_llm_cache[key] = {"ts": time.time(), "ok": ok}
        from web_drivers import account_status
        account_status.remember_status(
            key, "ready" if ok else "logged_out",
            "" if ok else "网页登录态无效")
        _web_llm_check_errors.pop(key, None)
        return ok


def _web_llm_logged_in_for(driver):
    """对指定驱动做真实登录态检测（无论当前 WEB_DRIVER_NAME 是谁）。"""
    try:
        import importlib
        from core.llm_route import event_scope
        from web_drivers import _DRIVER_REGISTRY
        module_path, _cls = _DRIVER_REGISTRY[driver]
        mod = importlib.import_module(module_path)
        with event_scope("setup:check"):
            return bool(mod.web_llm_logged_in())
    except Exception as exc:
        from web_drivers.browser_pool import (
            WebInteractionError, WorkflowCancelled, WebLoginCheckError,
        )
        if isinstance(exc, (WebInteractionError, WorkflowCancelled)):
            raise
        raise WebLoginCheckError("网页登录状态暂时无法检测，请稍后重试。") from exc


def _web_llm_check_error(driver=None):
    """返回仍有效的检查诊断；过期诊断不再影响页面或后续检查。"""
    key = driver or _web_llm_cache_key()
    with _web_llm_cache_lock:
        entry = _web_llm_check_errors.get(key)
        if not entry:
            return None
        if time.time() - entry["ts"] >= _WEB_LLM_CHECK_ERROR_TTL:
            _web_llm_check_errors.pop(key, None)
            return None
        return "网页登录状态暂时无法检测，请稍后重试。"


def _web_account_status_for(driver):
    """Return the provider's cheap cached account status, if available."""
    try:
        from web_drivers import account_status
        result = account_status.get_account_status(driver)
        if isinstance(result, dict):
            return result
    except Exception:
        pass
    return {"provider": driver, "status": "unknown", "message": "",
            "checked_at": None}


def _parse_checked_ts(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (ValueError, TypeError):
        pass
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def _last_web_login(driver, status):
    # 探测线程在整个浏览器会话期间持锁。缓存项总是整体替换，
    # 单次 get 取得上一次结果即可，快速轮询不能等待探测锁。
    now = time.time()
    cached = _web_llm_cache.get(driver)
    fresh_cached = (
        cached is not None and (now - float(cached.get("ts") or 0.0)) < _WEB_LLM_CACHE_TTL
    )
    status_val = status.get("status") if isinstance(status, dict) else None
    status_known = status_val not in (None, "", "unknown")
    if fresh_cached:
        if status_known:
            status_ts = _parse_checked_ts(status.get("checked_at"))
            cache_ts = float(cached.get("ts") or 0.0)
            if status_ts is not None and status_ts >= cache_ts:
                return status_val == "ready"
        return bool(cached.get("ok"))
    if status_known:
        return status_val == "ready"
    from core import paths
    try:
        records = json.loads(Path(paths.data("data", "state", "account_status.json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(records, dict):
        return False
    entry = records if records.get("provider") == driver else records.get(driver)
    return isinstance(entry, dict) and entry.get("status") == "ready"


@router.get("/api/setup/status")
def api_setup_status(fast: bool = False):
    """引导状态：Edge / API Key / 知乎登录 / Web 登录 就绪检查。

    setup_needed 语义（Web 为默认通道，但已配置任一通道即放行）：
    Edge 可用 且 知乎已登录 且（API Key 已配置 或 DeepSeek 网页版已登录）。
    """
    from applications.zhihu_story.browser_adapter import (
        EDGE_PATH, STORAGE_STATE_PATH)
    from config import LLM_MODE, WEB_DRIVER_NAME
    llm_configured = _llm_configured()
    edge_ok = bool(EDGE_PATH)
    zhihu_logged_in = os.path.exists(STORAGE_STATE_PATH)
    # v6.6 双路由隔离：API 模式下不触发网页版大模型浏览器探活，仅读取已有内存缓存
    if fast or LLM_MODE == "api":
        account_status = _web_account_status_for(WEB_DRIVER_NAME)
        web_ok = (_last_web_login(WEB_DRIVER_NAME, account_status) if fast else
                  bool((_web_llm_cache.get(WEB_DRIVER_NAME) or {}).get("ok")))
        web_check_error = None
    else:
        web_ok = _web_llm_logged_in_cached() if edge_ok else False
        web_check_error = _web_llm_check_error() if edge_ok else None
        account_status = _web_account_status_for(WEB_DRIVER_NAME)
    from config import WEB_DRIVERS
    web_accounts = [account_status if name == WEB_DRIVER_NAME else _web_account_status_for(name)
                    for name in sorted(WEB_DRIVERS)]
    login_running = (_login_thread is not None and _login_thread.is_alive())
    # 登录态失效标记（2026-09-19）：cookie 还在但服务端已不认时，抓取/删除链路
    # 会把页面跳登录页的事实记下来，这里带给前端提示「重新登录知乎」。
    from webui.browser_tasks import zhihu_login_stale
    stale = zhihu_login_stale()
    return {
        "version": _setup_version(),
        "edge_ok": edge_ok,
        "llm_configured": llm_configured,
        "web_llm_logged_in": web_ok,
        "web_llm_check_error": web_check_error,
        "web_account_status": account_status,
        "web_accounts": web_accounts,
        "web_driver": WEB_DRIVER_NAME,
        "zhihu_logged_in": zhihu_logged_in,
        "zhihu_login_stale": bool(stale.get("stale")),
        "zhihu_login_stale_reason": stale.get("reason", ""),
        "login_running": login_running,
        # 登录线程结束后也保留来源，前端才知道 login_error 属于哪个按钮。
        "login_kind": _login_kind,
        "login_driver": _login_driver,
        "login_error": _login_error,
        "setup_needed": not (edge_ok and zhihu_logged_in
                             and (llm_configured or web_ok)),
    }


class _ApiKeySpec(BaseModel):
    provider: str = "DeepSeek"
    api_key: str = ""


@router.post("/api/setup/apikey")
def api_setup_apikey(spec: _ApiKeySpec):
    """写入服务商 API Key（llm_providers.json，DATA_ROOT）并立即生效。

    首启引导专用；写入后按该服务商切换故事生成模型（持久化）。
    """
    key = (spec.api_key or "").strip()
    if not key:
        raise HTTPException(400, "API Key 不能为空")
    from config import _PROVIDERS_FILE, set_runtime_model
    try:
        with open(_PROVIDERS_FILE, "r", encoding="utf-8") as f:
            providers = json.load(f)
    except OSError:
        raise HTTPException(500, "llm_providers.json 读取失败")
    p = next((p for p in providers if p["name"] == spec.provider), None)
    if p is None:
        raise HTTPException(
            400, f"llm_providers.json 中未找到服务商「{spec.provider}」")
    p["apiKey"] = key
    with open(_PROVIDERS_FILE, "w", encoding="utf-8") as f:
        json.dump(providers, f, ensure_ascii=False, indent=2)
    eff = set_runtime_model(spec.provider, None, persist=True)
    runner.guide_needed = None  # Key 已配置：引导标记解除
    log.info("首启引导：已写入服务商「%s」的 API Key", spec.provider)
    return {"ok": True, "effective": eff}


@router.post("/api/setup/test-api")
def api_setup_test_api():
    """实测当前配置的 API 连接（首启引导「测试连接」按钮）。"""
    _require_llm_ready("API Key 未配置或仍是占位符")
    from config import LLM_API_BASE_URL
    if not LLM_API_BASE_URL:
        raise HTTPException(400, "缺少 baseUrl（服务商配置不完整）")
    from core.llm_route import allow_explicit_api_probe, event_scope
    from llm_client import call_llm_non_streaming
    with allow_explicit_api_probe(), event_scope("setup:test_api"):
        content, _elapsed, error = call_llm_non_streaming(
            "请回复：连接成功", max_tokens=100, timeout=30,
            report_usage=False)
    if error:
        return {"ok": False, "detail": error}
    return {"ok": True, "detail": f"连接成功：{content[:60]}"}


def _start_login_thread(kind, flow_call, log_name, web_driver=None):
    """通用登录引导：后台线程拉起可见 Edge；前端轮询 setup/status 收尾。"""
    global _login_error, _login_thread, _login_kind, _login_driver
    if _login_thread is not None and _login_thread.is_alive():
        raise HTTPException(409, "登录引导已在运行，请在弹出的 Edge 窗口完成登录")
    from applications.zhihu_story.browser_adapter import EDGE_PATH
    if not EDGE_PATH:
        raise HTTPException(400, "未找到 Microsoft Edge，请先安装 Edge 后重试")

    _login_error = ""
    _login_kind = kind
    _login_driver = web_driver or ""

    def _run():
        global _login_error
        try:
            ok, msg = flow_call()
            log.info("首启引导：%s%s", log_name, "成功" if ok else f"失败：{msg}")
            if ok and kind == "deepseek":
                # 登录刚完成时立即写入该驱动的成功事实，并清除该驱动的短时
                # 检查异常；其它驱动的登录状态和诊断不能被连带清掉。
                key = web_driver or _web_llm_cache_key()
                with _web_llm_cache_lock:
                    _web_llm_cache[key] = {"ts": time.time(), "ok": True}
                    from web_drivers import account_status
                    account_status.remember_status(key, "ready", "")
                    _web_llm_check_errors.pop(key, None)
                runner.guide_needed = None  # 登录完成：引导标记解除
            if ok and kind == "zhihu":
                # 登录成功即清「登录态已失效」标记：不清的话设置页/首启引导
                # 仍挂着红色警示，用户会以为白登了（这一步只去掉陈旧提示，
                # 前端随后照旧用 zhihu-check 实测确认）
                from webui.browser_tasks import clear_zhihu_login_stale
                clear_zhihu_login_stale()
            if kind == "zhihu":
                try:
                    from core import route_metrics
                    route_metrics.record_login_trigger(
                        provider="Zhihu", ok=bool(ok), event="setup:login",
                    )
                except Exception:  # noqa: BLE001
                    pass
            if not ok:
                _login_error = msg
        except Exception as exc:
            # profile 被占（有任务在跑/另一个实例在开）时说人话，别把
            # Playwright 的英文栈丢给用户（2026-09-26：这是「重新登录打不开
            # 窗口」最常见的原因）
            from web_drivers.browser_pool import ProfileBusy
            if isinstance(exc, ProfileBusy):
                _login_error = str(exc)
                log.warning("首启引导：%s未开始（%s）", log_name, exc)
            else:
                _login_error = str(exc)
                log.error("首启引导：%s异常：%s", log_name, exc, exc_info=True)

    _login_thread = threading.Thread(target=_run, daemon=True)
    _login_thread.start()


@router.post("/api/setup/zhihu-check")
def api_setup_zhihu_check():
    """真实检查知乎登录态（打开知乎首页看是否跳登录页），并同步失效标记。

    「有登录态文件」不等于「服务端还认」——cookie 还在但会话被登出时，必须靠
    这一步才能发现（2026-09-19 看板/草稿箱刷新失败的真因）。前端「设置 →
    知乎账号 → 检查登录状态」调用。"""
    from webui.browser_tasks import (
        browser_busy, clear_zhihu_login_stale, mark_zhihu_login_stale,
    )
    busy = browser_busy()
    if busy:
        return {"ok": False, "status": "busy",
                "message": "「" + busy[0] + "」任务进行中，请完成后再检查登录状态"}
    from applications.zhihu_story.browser_adapter import verify_zhihu_login
    logged_in, detail = verify_zhihu_login(headless=True)
    if logged_in is None:
        # 有任务在跑 → 这次没判定（浏览器被独占，硬查会起第二个实例互相残杀）。
        # 只回报「暂缓」，**绝不**据此把登录态标成失效（2026-09-26 修）。
        log.info("知乎登录态检查：暂缓（%s）", detail)
        return {"ok": False, "status": "busy", "message": detail}
    if logged_in:
        clear_zhihu_login_stale()
    else:
        mark_zhihu_login_stale(detail)
    try:
        from core import route_metrics
        route_metrics.record_login_check(
            provider="Zhihu",
            status="ready" if logged_in else "logged_out",
            event="setup:check",
        )
    except Exception:  # noqa: BLE001
        pass
    log.info("知乎登录态检查：%s（%s）", "有效" if logged_in else "失效", detail)
    return {"ok": True, "logged_in": logged_in, "detail": detail}


@router.post("/api/setup/zhihu-login")
def api_setup_zhihu_login():
    """后台线程拉起可见 Edge 引导登录知乎；前端轮询 setup/status 收尾。"""
    from applications.zhihu_story.browser_adapter import login_zhihu_flow
    _start_login_thread("zhihu", login_zhihu_flow, "知乎登录")
    return {"ok": True,
            "message": "请在弹出的 Edge 窗口中完成登录（扫码/短信），"
                       "检测到登录后自动保存并关闭"}


class _WebLoginSpec(BaseModel):
    name: str = ""


@router.post("/api/setup/web-login")
def api_setup_web_login(spec: _WebLoginSpec = None):
    """按指定驱动拉起登录；无 body 时兼容旧客户端并使用当前驱动。"""
    from config import WEB_DRIVER_NAME, WEB_DRIVERS
    target = (getattr(spec, "name", None) or WEB_DRIVER_NAME).strip()
    if target not in WEB_DRIVERS:
        raise HTTPException(400, f"未知网页版大模型：{target}")
    from applications.zhihu_story.browser_adapter import EDGE_PATH
    if not EDGE_PATH:
        raise HTTPException(400, "未找到 Microsoft Edge，请先安装 Edge 后重试")
    status = runner.status()
    if status.get("worker_alive") or status.get("state") in ("running", "stopping"):
        raise HTTPException(409, "任务正在运行，请完成后再登录网页版大模型")
    from webui.browser_tasks import browser_busy
    busy = browser_busy()
    if busy:
        raise HTTPException(409, "「%s」正在占用浏览器，请完成后再登录" % busy[0])
    try:
        from web_drivers.browser_pool import live_browsers, profile_in_use
        if profile_in_use() or live_browsers() > 0:
            raise HTTPException(409, "浏览器正被占用，请完成后再登录")
    except ImportError:
        pass
    from web_drivers import account_status
    flow = lambda: account_status.login_account(target, timeout=300)
    _start_login_thread("deepseek", flow, f"{target} 网页版登录", web_driver=target)
    return {"ok": True, "driver": target,
            "message": f"请在弹出的 Edge 窗口中登录 {target} 网页版，"
                       "检测到登录后自动保存并关闭"}


class _WebAccountSpec(BaseModel):
    name: str


@router.post("/api/setup/web-account-check")
def api_setup_web_account_check(spec: _WebAccountSpec):
    """检查指定网页版账号，不切换当前模型或写入选择。"""
    from config import WEB_DRIVERS
    if spec.name not in WEB_DRIVERS:
        raise HTTPException(400, f"未知网页版大模型：{spec.name}")
    status = runner.status()
    checked_at = time.time()
    if _login_thread is not None and _login_thread.is_alive():
        return {"provider": spec.name, "status": "busy",
                "message": "登录引导正在运行，请完成后再检查", "checked_at": checked_at}
    if status.get("worker_alive") or status.get("state") in ("running", "stopping"):
        return {"provider": spec.name, "status": "busy",
                "message": "任务正在运行，请完成后再检查", "checked_at": checked_at}
    from webui.browser_tasks import browser_busy
    busy = browser_busy()
    if busy:
        return {"provider": spec.name, "status": "busy",
                "message": "「%s」正在占用浏览器，请完成后再检查" % busy[0],
                "checked_at": checked_at}
    from web_drivers import account_status
    result = account_status.check_account(spec.name)
    observed = result.get("status") if isinstance(result, dict) else "unknown"
    if observed in ("ready", "logged_out", "restricted"):
        with _web_llm_cache_lock:
            _web_llm_cache[spec.name] = {
                "ts": time.time(), "ok": observed == "ready"}
            _web_llm_check_errors.pop(spec.name, None)
    elif observed in ("challenge", "rate_limited"):
        with _web_llm_cache_lock:
            _web_llm_cache.pop(spec.name, None)
            _web_llm_check_errors[spec.name] = {
                "ts": time.time(),
                "error": str((result or {}).get("message") or ""),
            }
    response = dict(result or {})
    response.setdefault("provider", spec.name)
    response.setdefault("status", "unknown")
    response.setdefault("message", "")
    response.setdefault("checked_at", checked_at)
    # Account status and capability discovery are separate facts. The driver
    # may attach a safe catalog/validation snapshot; preserve it for the UI.
    return response


# ============================================================
# 检查更新（查询 GitHub Releases）
#
# 2026-09-27 用户反馈「有时能检查到、有时弹无法连接」——原因是原来的实现
# 只有一条通道：匿名打 api.github.com（每小时 60 次，共用出口 IP / 代理时很
# 容易被 403 限流），且拿不到就立刻放弃、把异常类名（HTTPError）直接当消息。
# 现在改成：
#   1) 三条通道依次兜底：API（信息最全）→ releases/latest 网页跳转 → releases.atom
#      订阅源（后两条是普通网页请求，不吃 API 限流）；
#   2) 瞬时错误（429/5xx）自动重试一次；
#   3) 报错翻译成人话，并给出「直接打开发布页」的出路；
#   4) 成功结果缓存 60 秒、失败只缓存 10 秒（用户再点一次能真的重试）。
# ============================================================

_UPDATE_REPO = "large-su/AutoQuill"
_UPDATE_TTL = 60.0            # 成功结果缓存（避免连点把限流额度烧掉）
_UPDATE_ERR_TTL = 10.0        # 失败结果缓存（短：再点一次要能真重试）
_UPDATE_TIMEOUT = 6
_update_cache = {"ts": 0.0, "data": None, "ok": False, "last_ok": None}
_UA = {"User-Agent": "AutoQuill", "Accept": "application/vnd.github+json"}
_TRANSIENT_STATUS = (429, 500, 502, 503, 504)


def _version_tuple(v):
    """'4.9.6' → (4, 9, 6)；解析不了返回 None（宁可说『没更新』也不误报）。"""
    try:
        return tuple(int(x) for x in str(v).lstrip("vV").split("."))
    except (AttributeError, ValueError):
        return None


def _clean_tag(tag):
    """'v4.9.6' → '4.9.6'；空/异常返回 None。"""
    text = str(tag or "").strip().lstrip("vV").strip()
    return text or None


def _latest_via_api(timeout):
    """通道 1：GitHub API（带 html_url，信息最全）——会被匿名限流。"""
    r = requests.get(
        "https://api.github.com/repos/%s/releases/latest" % _UPDATE_REPO,
        timeout=timeout, headers=_UA)
    r.raise_for_status()
    info = r.json() or {}
    return _clean_tag(info.get("tag_name")), (info.get("html_url") or "")


def _latest_via_redirect(timeout):
    """通道 2：releases/latest 的跳转地址（普通网页请求，不吃 API 限流）。"""
    url = "https://github.com/%s/releases/latest" % _UPDATE_REPO
    r = requests.get(url, timeout=timeout, allow_redirects=True, stream=True,
                     headers={"User-Agent": "AutoQuill"})
    try:
        r.raise_for_status()
        final = r.url or ""
    finally:
        try:
            r.close()
        except Exception:              # noqa: BLE001
            pass
    m = re.search(r"/releases/tag/([^/?#]+)", final)
    if not m:
        raise RuntimeError("跳转地址里没有版本号（%s）" % (final or "?"))
    return _clean_tag(m.group(1)), final


def _latest_via_atom(timeout):
    """通道 3：releases.atom 订阅源（最省流量，几乎不会被限流）。"""
    r = requests.get("https://github.com/%s/releases.atom" % _UPDATE_REPO,
                     timeout=timeout, headers={"User-Agent": "AutoQuill"})
    r.raise_for_status()
    m = re.search(r"/releases/tag/([^\"'<>\s]+)", r.text or "")
    if not m:
        raise RuntimeError("订阅源里没有版本条目")
    tag = m.group(1)
    return _clean_tag(tag), "https://github.com/%s/releases/tag/%s" % (_UPDATE_REPO, tag)


def _fetch_latest(timeout=_UPDATE_TIMEOUT):
    """按 API → 跳转 → 订阅源 依次尝试，返回 (版本号, 链接, 通道名)。"""
    errors = []
    for name, fetch in (("api", _latest_via_api),
                        ("redirect", _latest_via_redirect),
                        ("atom", _latest_via_atom)):
        for attempt in (1, 2):          # 瞬时错误重试一次
            try:
                version, url = fetch(timeout)
                if version:
                    return version, url, name
                errors.append("%s：没取到版本号" % name)
                break
            except requests.exceptions.HTTPError as exc:
                status = getattr(getattr(exc, "response", None), "status_code", 0)
                errors.append("%s：HTTP %s" % (name, status))
                if status in _TRANSIENT_STATUS and attempt == 1:
                    time.sleep(0.8)
                    continue
                break
            except Exception as exc:    # noqa: BLE001
                errors.append("%s：%s" % (name, exc.__class__.__name__))
                break
    raise RuntimeError("；".join(errors) or "未知错误")


def _friendly_update_error(raw):
    """底层报错 → 用户看得懂、且能据此行动的一句话。"""
    text = str(raw or "")
    if "HTTP 403" in text or "HTTP 429" in text:
        return ("更新服务器限流（GitHub 匿名接口每小时 60 次，共用出口 IP 或走代理时"
                "更容易触发）。已自动试过备用通道，请稍后再试，或直接打开下载页手动查看")
    if "HTTP 404" in text:
        return "发布仓库不存在或已改名；请直接打开下载页手动查看"
    if any(("HTTP %d" % s) in text for s in _TRANSIENT_STATUS[1:]):
        return "GitHub 服务器暂时不可用（已自动重试）；请稍后再试"
    if "Timeout" in text or "ConnectionError" in text or "SSLError" in text:
        return "连接 GitHub 超时或失败（可能是网络/代理问题）；请检查网络后重试"
    return "连接更新服务器失败（%s）；请稍后重试" % (text[:120] or "未知原因")


@router.get("/api/update/check")
def api_update_check():
    """检查 GitHub Releases 是否有新版本。

    永远返回 200：失败时给 error（人话）+ 下载页链接，绝不把异常抛给前端。
    成功缓存 60s、失败缓存 10s；失败但此前成功过时，附带上次结果供界面显示。
    """
    from core.version import VERSION
    now = time.time()
    cached = _update_cache.get("data")
    if cached is not None:
        ttl = _UPDATE_TTL if _update_cache.get("ok") else _UPDATE_ERR_TTL
        if now - float(_update_cache.get("ts") or 0) < ttl:
            return cached
    data = {
        "current": VERSION,
        "latest": None,
        "has_update": False,
        "url": f"https://github.com/{_UPDATE_REPO}/releases",
        "error": None,
        "channel": "",
    }
    try:
        latest, url, channel = _fetch_latest()
        data["latest"] = latest
        data["channel"] = channel
        cur, new = _version_tuple(VERSION), _version_tuple(latest)
        data["has_update"] = bool(cur and new and new > cur)
        if url:
            data["url"] = url
        _update_cache.update(ts=now, data=data, ok=True, last_ok=dict(data))
    except Exception as exc:            # noqa: BLE001
        data["error"] = _friendly_update_error(exc)
        last = _update_cache.get("last_ok") or {}
        if last.get("latest"):
            # 别让用户两眼一抹黑：上次成功检查到的结果还是有价值的
            data["last_latest"] = last.get("latest")
            data["last_has_update"] = bool(last.get("has_update"))
        _update_cache.update(ts=now, data=data, ok=False)
    return data

