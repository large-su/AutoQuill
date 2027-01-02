# ============================================================
# web_drivers/__init__.py — 驱动工厂
#
# get_driver()   → 单例（串行流程用，复用同一会话）
# create_driver() → 新实例（并行调度每 slot 一个，各自独立页面）
# 新增 LLM 网站时在 _DRIVER_REGISTRY 注册即可。
#
# 注：旧 OCR/坐标驱动（Aizex 等）已于 V4.0.4 整体归档（见 archive/），
# 主链路仅剩 DOM 驱动。
# ============================================================

import logging
import threading

from core.compat import call_compatible

_driver_instance = None
_driver_owner_thread = None

# ---- 驱动注册表 ----
# 格式：{ 名称: (模块路径, 类名) }
# 新增网站时在此添加一行（并同步在 config.WEB_DRIVERS 加配置条目）
_DRIVER_REGISTRY = {
    "DeepSeek": ("web_drivers.deepseek", "DeepSeekDriver"),
    "Doubao": ("web_drivers.doubao", "DoubaoDriver"),
    "Kimi": ("web_drivers.kimi", "KimiDriver"),
    "Qianwen": ("web_drivers.qianwen", "QianwenDriver"),
    "Yuanbao": ("web_drivers.yuanbao", "YuanbaoDriver"),
    "ChatGLM": ("web_drivers.chatglm", "ChatGLMDriver"),
    "Aizex": ("web_drivers.aizex", "AizexDriver"),
}


def _impl_available(name):
    """该名称是否已有实现（config 层做切换前校验用，避免循环导入）。"""
    return name in _DRIVER_REGISTRY


def _current_driver_module():
    """当前 WEB_DRIVER_NAME 对应的驱动模块（惰性 import）。"""
    from config import WEB_DRIVER_NAME
    if WEB_DRIVER_NAME not in _DRIVER_REGISTRY:
        raise ValueError(f"未实现的 Web 驱动：{WEB_DRIVER_NAME}"
                         f"（可用 {list(_DRIVER_REGISTRY)}）")
    import importlib
    module_path, _cls = _DRIVER_REGISTRY[WEB_DRIVER_NAME]
    return importlib.import_module(module_path)


def web_llm_logged_in(use_shared_browser=False):
    """当前网页版大模型是否已登录（按当前驱动分发）。

    use_shared_browser=True 时，优先经当前驱动模块的 web_llm_logged_in
    在任务线程已持有（或将复用）的共享浏览器上下文内完成登录检查，
    既避免单任务重复冷启浏览器，又完整保留各驱动入口的测试可替换性。
    """
    try:
        mod = _current_driver_module()
        options = {"use_shared_browser": True} if use_shared_browser else {}
        return bool(call_compatible(mod.web_llm_logged_in, **options))
    except Exception as exc:
        # 无法启动浏览器、导航失败等只能说明本次未能判定，不能伪装成
        # "已登出"；所有显式网站状态（含 WebRateLimited / WebAccountRestricted /
        # WebVerificationRequired / WebLoginRequired / WebLoginCheckError）必须原样透传。
        from web_drivers import browser_pool
        if isinstance(exc, (browser_pool.WebInteractionError,
                            browser_pool.WorkflowCancelled)):
            raise
        if isinstance(exc, browser_pool.ProfileBusy):
            raise browser_pool.WebLoginCheckError(str(exc)) from exc
        raise browser_pool.WebLoginCheckError("网页登录检查暂不可用，请稍后重试") from exc


def login_web_flow(timeout=300):
    """拉起可见 Edge 引导登录当前网页版大模型（按当前驱动分发）。"""
    mod = _current_driver_module()
    return mod.login_web_flow(timeout=timeout)


def get_driver():
    """获取当前 Web 驱动实例（单例；受双路由隔离守卫与线程所有权保护）"""
    from core.llm_route import require_web_route
    require_web_route("获取网页模型驱动")
    global _driver_instance, _driver_owner_thread
    tid = threading.get_ident()
    if _driver_instance is not None and _driver_owner_thread not in (None, tid):
        if getattr(_driver_instance, "_page", None) is not None:
            from web_drivers.browser_pool import ProfileBusy
            raise ProfileBusy("网页模型会话正被另一任务线程使用，请稍后重试")
    if _driver_instance is None:
        _driver_instance = create_driver()
        _driver_owner_thread = tid

    return _driver_instance


def create_driver():
    """创建一个新的驱动实例（非单例；受双路由隔离守卫保护）。

    并行场景每 slot 一个实例（web_drivers/parallel.py）；
    不修改 _driver_instance 单例，与 get_driver() 互不影响。
    惰性：构造时不启动浏览器，首次页面交互才开。
    """
    from core.llm_route import require_web_route
    require_web_route("创建网页模型驱动")
    from config import WEB_DRIVER_NAME, WEB_DRIVERS
    import importlib

    if WEB_DRIVER_NAME not in WEB_DRIVERS:
        raise ValueError(f"未知的 Web 驱动：{WEB_DRIVER_NAME}，"
                         f"可用：{list(WEB_DRIVERS.keys())}")

    if WEB_DRIVER_NAME not in _DRIVER_REGISTRY:
        raise ValueError(f"未实现的 Web 驱动：{WEB_DRIVER_NAME}")

    module_path, class_name = _DRIVER_REGISTRY[WEB_DRIVER_NAME]
    module = importlib.import_module(module_path)
    driver_cls = getattr(module, class_name)
    return driver_cls(WEB_DRIVERS[WEB_DRIVER_NAME])


def generate_isolated(prompt):
    """在共享浏览器中新开一次性页面，不替换串行写作器的当前会话。

    v6.6：受双路由守卫保护；关页默认保留历史、零远端自动删除。
    """
    from core.llm_route import require_web_route
    require_web_route("独立网页模型请求")
    writer = get_driver()
    reviewer = create_driver()
    try:
        return reviewer.generate(prompt, reuse_session=False)
    finally:
        try:
            reviewer.close_session()
        finally:
            writer._adopt_pending_sessions(reviewer)


def reset_driver(delete_session=False, only_if_owner=True):
    """关闭当前驱动会话并重置单例。

    v6.6 去风控默认：delete_session=False（关页保留平台历史，零自动删会话）。
    v6.7.1 默认 only_if_owner=True，防止跨线程预检或清理误关另一线程持有的活跃驱动。
    """
    global _driver_instance, _driver_owner_thread
    if only_if_owner and _driver_instance is not None and _driver_owner_thread not in (None, threading.get_ident()):
        return
    try:
        if _driver_instance:
            if delete_session:
                try:
                    _driver_instance.delete_current_session()
                except Exception:
                    pass
            _driver_instance.close_session()
    finally:
        _driver_instance = None
        _driver_owner_thread = None


def release_owned_browser(*, web, browser=True):
    """仅释放本任务持有的资源。清会话失败仍尝试关浏览器，不删除远端历史。"""
    log = logging.getLogger(__name__)
    if web:
        try:
            reset_driver(delete_session=False)
        except Exception:
            log.exception("任务会话清理失败")
    if browser:
        try:
            from .browser_pool import close_shared_browser
            call_compatible(close_shared_browser, only_if_owner=True)
        except Exception:
            log.exception("任务浏览器清理失败")
