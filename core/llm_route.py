# ============================================================
# core/llm_route.py — LLM 双路由单源隔离与不可变任务路由上下文（v6.6）
#
# 设计不变量：
#   1. 网页模式（web）与 API 模式（api）是两条完全互斥的路由：
#      - 选择 web 路由时，全仓库业务出口禁止发起任何付费模型 API HTTP 请求；
#      - 选择 api 路由时，全仓库业务出口禁止实例化或导航任何网页模型驱动。
#   2. 任务启动时通过 route_scope() 冻结当前路由到 ContextVar，
#      运行中 UI 切换全局配置不会导致单次任务或批量任务中途串台。
#   3. 仅允许显式人工测试接口（如 /api/setup/test-api）通过
#      allow_explicit_api_probe() 发起单次连通性探测，绝不开放给故事生成、
#      选题、评分、原创审核、评论或自动化调度链路。
# ============================================================

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging

log = logging.getLogger(__name__)

ALLOWED_ROUTES = ("api", "web")

_ACTIVE_ROUTE: ContextVar[str | None] = ContextVar("autoquill_active_llm_route", default=None)
_ACTIVE_EVENT: ContextVar[str | None] = ContextVar("autoquill_active_llm_event", default=None)
_EXPLICIT_API_PROBE: ContextVar[bool] = ContextVar("autoquill_explicit_api_probe", default=False)


class RouteIsolationError(RuntimeError):
    """跨路由违规调用异常（例如网页模式下尝试调用模型 API，或 API 模式下触发网页模型）。"""


def normalize_route(mode) -> str:
    """校验并标准化路由名称，未知路由立即失败。"""
    value = str(mode or "").strip().lower()
    if value not in ALLOWED_ROUTES:
        raise ValueError(f"未知 LLM 路由模式：{mode!r}（仅允许 {ALLOWED_ROUTES}）")
    return value


def current_route() -> str:
    """返回当前生效的 LLM 路由（优先返回任务冻结快照，否则读取全局配置）。"""
    frozen = _ACTIVE_ROUTE.get()
    if frozen is not None:
        return frozen
    import config
    return normalize_route(getattr(config, "LLM_MODE", None))


def is_route_frozen() -> bool:
    """当前执行上下文是否已冻结任务路由。"""
    return _ACTIVE_ROUTE.get() is not None


def is_web_route() -> bool:
    return current_route() == "web"


def is_api_route() -> bool:
    return current_route() == "api"


def current_event(default: str = "other") -> str:
    """返回当前执行上下文关联的事件标识（自动化作业 / 手动任务 / 设置检查）。"""
    ev = _ACTIVE_EVENT.get()
    return ev if ev else default


@contextmanager
def event_scope(event: str | None):
    """为当前上下文绑定事件标签，便于路由、发信与登录统计准确归因。"""
    if not event:
        yield current_event()
        return
    token = _ACTIVE_EVENT.set(str(event).strip())
    try:
        yield str(event).strip()
    finally:
        _ACTIVE_EVENT.reset(token)


@contextmanager
def route_scope(mode=None, *, event: str | None = None, record: bool = True):
    """为整个任务或工作流冻结不可变路由快照。禁止在已冻结上下文内切换到相反路由。"""
    frozen = _ACTIVE_ROUTE.get()
    if mode is None:
        route = frozen if frozen is not None else current_route()
    else:
        route = normalize_route(mode)
        if frozen is not None and route != frozen:
            raise RouteIsolationError(
                f"当前任务路由已冻结为 {frozen}，禁止嵌套切换为 {route}"
            )
    token = _ACTIVE_ROUTE.set(route)
    ev_token = _ACTIVE_EVENT.set(str(event).strip()) if event else None
    if record and frozen is None:
        try:
            from core import route_metrics
            route_metrics.record_route(route, event=current_event())
        except Exception:  # noqa: BLE001
            pass
    try:
        if route == "api" and frozen is None:
            from config import api_session
            with api_session():
                yield route
        else:
            yield route
    finally:
        if ev_token is not None:
            _ACTIVE_EVENT.reset(ev_token)
        _ACTIVE_ROUTE.reset(token)


@contextmanager
def allow_explicit_api_probe():
    """仅限用户显式点击 API 连接测试使用，绝不用于任何创作/业务链路。"""
    token = _EXPLICIT_API_PROBE.set(True)
    try:
        yield
    finally:
        _EXPLICIT_API_PROBE.reset(token)


def strict_isolation_enabled() -> bool:
    try:
        from config.story import ROUTE_ISOLATION_STRICT
        return bool(ROUTE_ISOLATION_STRICT)
    except Exception:
        return True


def require_api_route(purpose: str = "API 模型请求") -> str:
    """HTTP API 出口硬守卫：当前为网页路由且非显式连通测试时拒绝发包。"""
    if _EXPLICIT_API_PROBE.get():
        return "api"
    route = current_route()
    if strict_isolation_enabled() and route != "api":
        raise RouteIsolationError(
            f"双路由隔离已拦截「{purpose}」：当前为网页路由（web），禁止消耗 API Token"
        )
    return route


def require_web_route(purpose: str = "网页模型操作") -> str:
    """网页模型执行出口硬守卫：当前为 API 路由时拒绝启动/操控网页模型。"""
    route = current_route()
    if strict_isolation_enabled() and route != "web":
        raise RouteIsolationError(
            f"双路由隔离已拦截「{purpose}」：当前为 API 路由（api），禁止访问网页版大模型"
        )
    return route
