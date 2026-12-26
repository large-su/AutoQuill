# ============================================================
# web_drivers/browser_pool.py — 浏览器基础设施（共享单例 + 取消钩子 + 有界交互）
#
# 架构位置：Layer 3 (web_drivers) — 只依赖 config / 标准库，
# 禁止 import applications。浏览器创建工厂由应用层注册：
#   applications/zhihu_story/browser_adapter 模块级调用
#   register_browser_factory()（工厂内引用 ZhihuBrowser 模块全局，
#   mock.patch.object(mod, "ZhihuBrowser") 拦截链不断）。
#
# 职责：
#   - 全局共享浏览器单例（profile 锁下懒启动，线程安全）
#   - 用户取消钩子（Web 控制台「停止」按钮）
#   - safe_evaluate：Promise.race 自限时哨兵的有界页面交互（唯一实现，
#     原 web_drivers/base.py 与 browser_adapter 两处合并于此）
# ============================================================

import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar

log = logging.getLogger(__name__)

# 页面交互超时（毫秒）：所有 evaluate 必须有界。
# 历史事故：风控页/加载中页面会让 evaluate 无限阻塞（进程挂死数
# 分钟无日志），任何交互都不允许无界等待。
EVAL_TIMEOUT = 15000


class WorkflowCancelled(Exception):
    """用户取消操作（Web 控制台「停止」按钮）。"""


class WebInteractionError(RuntimeError):
    """An explicit website state that callers must not replace with a fallback."""


class WebLoginRequired(WebInteractionError):
    """网站明确要求重新登录；不得当作生成失败重试或切换 API。"""


class WebAccountRestricted(WebLoginRequired):
    """平台明确限制账号使用；停止任务，但重新登录不能解除该限制。"""


_cancel_hook = None
_cleanup_active = ContextVar("web_session_cleanup", default=False)
_cancel_scope_unset = object()
_cancel_scope_hook = ContextVar("web_cancel_scope", default=_cancel_scope_unset)
_generation_activity = ContextVar("web_generation_activity", default=None)


@contextmanager
def cancellation_scope(fn):
    """Temporarily select this context's cancellation checker.

    ``None`` deliberately disables cancellation in the current context. When
    no scope is installed, callers retain the legacy ``set_cancel_hook`` path.
    """
    token = _cancel_scope_hook.set(fn)
    try:
        yield
    finally:
        _cancel_scope_hook.reset(token)


@contextmanager
def generation_activity_scope(callback):
    """Publish plain generation snapshots to the owning task context.

    ``callback`` must not call Playwright.  It normally copies the snapshot
    into a task-control dictionary so a watchdog thread can read it safely.
    """
    token = _generation_activity.set(callback)
    try:
        yield
    finally:
        _generation_activity.reset(token)


def publish_generation_activity(driver_id, snapshot):
    """Send one already-sampled state to the current task observer."""
    callback = _generation_activity.get()
    if callback is not None:
        callback(driver_id, dict(snapshot))


@contextmanager
def session_cleanup():
    """允许已停止的任务做有界清理；不改变其他线程或后续操作的取消状态。"""
    token = _cleanup_active.set(True)
    try:
        yield
    finally:
        _cleanup_active.reset(token)


def set_cancel_hook(fn):
    """设置遗留的进程级取消检查钩子。

    未进入 ``cancellation_scope`` 的旧 CLI/测试调用仍使用它；任务线程
    应改用上下文作用域，避免取消状态泄漏到无关操作。
    检查只允许在 Python 层（浏览器阻塞调用自带超时），绝不能跨线程
    注入异常——那会破坏 Playwright 协议层导致 close 挂起。"""
    global _cancel_hook
    _cancel_hook = fn


def _check_cancel():
    if _cleanup_active.get():
        return
    hook = _cancel_scope_hook.get()
    if hook is _cancel_scope_unset:
        hook = _cancel_hook
    if hook is not None:
        reason = hook()
        if reason:
            # Scoped owners may return a precise reason (for example a
            # watchdog timeout); legacy bool hooks retain the user-stop text.
            raise WorkflowCancelled(reason if isinstance(reason, str)
                                    else "已由用户停止")


def safe_evaluate(page, js, *args, timeout=EVAL_TIMEOUT):
    """执行页面 JS，失败返回 None；JS 内部带自限时哨兵。

    所有页面交互都必须走这里。Playwright 1.62 的 evaluate 不支持
    timeout 参数（协议层无超时），且 sync API 有线程亲和性（不能
    从其他线程调用）。对策：把调用 JS 包进 Promise.race 自限时
    哨兵——页面主线程存活时，任何挂起的 evaluate（fetch 不返回、
    慢导航等）都会在 timeout 后被哨兵截断返回 None，不阻塞流程。
    渲染进程彻底卡死（极端风控）时此层无效，由调用方（E2E runner）
    的进程级看门狗兜底。"""
    wrapped = (
        "async function(_args) {"
        "  const _fn = " + js + ";"
        "  const _timeout = new Promise(_r => setTimeout("
        f"() => _r({{__aq_timeout__: true}}), {int(timeout)}));"
        "  const _result = await Promise.race("
        "    [Promise.resolve(_fn.apply(null, _args)), _timeout]);"
        "  if (_result && _result.__aq_timeout__) return null;"
        "  return _result;"
        "}"
    )
    _check_cancel()
    try:
        return page.evaluate(wrapped, list(args))
    except WorkflowCancelled:
        raise
    except Exception as exc:
        log.warning("browser_pool: evaluate 失败：%s", exc)
        return None


# ---------------- 共享浏览器单例（工厂由应用层注册） ----------------

_shared_browser = None
_browser_lock = threading.Lock()  # 懒启动串行化：并发 get_browser 不再互抢 profile


# ── profile 生命周期租约（2026-09-26 修「登录态隔天失效 / 登录窗口打不开」）──
# 事故链（安装版真机日志实证）：自动化常驻后，同一个 user-data-dir 会被多个
# Chromium 实例同时使用（共享任务浏览器 + 网页版登录检查 + 知乎登录态检查 +
# 登录引导 + 看板/草稿箱）——第二个实例必然以 exitCode=21「profile in use」
# 失败；而失败路径的「清理残留进程」会 taskkill 掉**正在干活**的浏览器，于是
# 互相残杀：任务中断、cookie 来不及落盘（会话 cookie 丢失 → 知乎判定登出）、
# 线程里泄漏的 Playwright 驱动还会让之后所有检查都报「inside the asyncio loop」。
# 现在：谁 start() 谁持有租约，直到 close() 才释放——其它实例要么排队等，
# 要么立刻返回「忙」，绝不并发、绝不互杀。
_profile_lease = threading.Lock()
_live_instances = 0                 # 进程内活着的浏览器实例数（清理残留时据此自保）
_live_lock = threading.Lock()


class ProfileBusy(RuntimeError):
    """浏览器 profile 正被其它实例独占（拿不到生命周期租约）。"""


class WebLoginCheckError(WebInteractionError):
    """The browser could not determine login state; this is not a logout."""


class WebVerificationRequired(WebLoginCheckError):
    """The website explicitly requests interactive verification."""


class WebModelUnavailable(WebInteractionError):
    """The selected web model explicitly refused a request or has no capacity."""


class WebRateLimited(WebInteractionError):
    """The website explicitly rate-limited requests; stop instead of retrying into a ban."""


class WebResponseInterrupted(WebInteractionError):
    """The website ended this response early; partial text is not a result."""


class WebPromptNotConfirmed(WebInteractionError):
    """The driver could not verify that the website accepted the prompt."""


class WebGenerationTimeout(WebInteractionError):
    """The website produced no timely response or exceeded the generation deadline."""


def acquire_profile(timeout=0.0, purpose=""):
    """申请 profile 独占租约；timeout 秒内拿不到返回 False（不阻塞调用方）。"""
    try:
        got = _profile_lease.acquire(timeout=max(0.0, float(timeout or 0.0)))
    except Exception:              # noqa: BLE001 参数异常不该炸流程
        return False
    if got and purpose:
        log.debug("profile 租约已获取：%s", purpose)
    return bool(got)


def release_profile():
    """释放租约（幂等：没持有也安全）。"""
    try:
        _profile_lease.release()
    except RuntimeError:
        pass


def profile_in_use():
    """profile 是否被某个浏览器实例占着（只读检查，用于"忙就跳过"）。"""
    try:
        return _profile_lease.locked()
    except Exception:              # noqa: BLE001
        return False


def note_browser_opened():
    global _live_instances
    with _live_lock:
        _live_instances += 1


def note_browser_closed():
    global _live_instances
    with _live_lock:
        _live_instances = max(0, _live_instances - 1)


def live_browsers():
    """进程内还活着的浏览器实例数（>0 = 绝不能去杀 profile 相关进程）。"""
    with _live_lock:
        return _live_instances
_shared_browser = None
_shared_owner_thread = None
_factory = None


def register_browser_factory(fn):
    """注册浏览器创建工厂 fn(headless) -> 未启动的浏览器实例。

    工厂返回未启动实例：get_browser 在锁内 start() 成功后才落盘
    （失败实例绝不复用）；登录引导等独立实例用 with create_browser()
    经 __enter__ 启动。未注册时调用显式报错，防止层间隐式依赖。"""
    global _factory
    _factory = fn


def create_browser(headless):
    """经注册工厂创建浏览器实例（登录引导等独立实例用）。"""
    if _factory is None:
        raise RuntimeError(
            "浏览器工厂未注册：请先 import "
            "applications.zhihu_story.browser_adapter"
            "（browser_pool 不依赖 applications，工厂由应用层注册）")
    return _factory(headless)


def get_shared_browser():
    """只读返回共享浏览器单例；**没有就返回 None，绝不创建**。

    ★ 2026-09-29 事故的护栏：Playwright 的 sync API 有线程粘性。如果某个
      后台线程为了「顺便做点只读的事」调用 get_browser()，就会把共享实例
      创建在那个线程里；随后别处再使用时直接抛
      「It looks like you are using Playwright Sync API inside the asyncio loop」，
      把整个作业打挂。需要「有就用、没有就算了」的场景一律用本函数。
    """
    return _shared_browser


def is_shared_browser_owner():
    """当前线程是否持有活跃共享浏览器实例。"""
    with _browser_lock:
        return (
            _shared_browser is not None
            and _shared_browser.context is not None
            and _shared_owner_thread == threading.get_ident()
        )


def get_browser():
    """获取全局共享浏览器（懒启动，线程安全且绑定所有者线程）。

    headless 每次动态读取 config.BROWSER_HEADLESS——Web 控制台切换
    「调试/工作模式」后下一次任务启动即生效。
    锁内先 start() 成功才落盘 _shared_browser：并发调用时后到的线程
    不会拿半初始化实例（线上：并发启动互抢同一 profile，坏实例
    context=None 永久复用于登录引导 → 'NoneType' new_page）。
    若另一线程已持有活跃共享浏览器，直接抛出 ProfileBusy，避免跨线程
    调用 Playwright sync API 引发 asyncio loop 崩溃。"""
    global _shared_browser, _shared_owner_thread
    tid = threading.get_ident()
    with _browser_lock:
        if _shared_browser is not None and _shared_browser.context is not None:
            if _shared_owner_thread not in (None, tid):
                raise ProfileBusy("共享浏览器正被另一任务线程占用，请稍后重试")
            if _shared_owner_thread is None:
                _shared_owner_thread = tid
            return _shared_browser
        from config import BROWSER_HEADLESS
        candidate = create_browser(BROWSER_HEADLESS)
        candidate.start()  # 失败抛异常，_shared_browser 保持 None 可重试
        _shared_browser = candidate
        _shared_owner_thread = tid
        log.info("browser_pool: 浏览器模式：%s",
                 "无头（工作模式）" if BROWSER_HEADLESS
                 else "前台（调试模式）")
        return _shared_browser


def close_shared_browser(only_if_owner=False):
    """关闭共享浏览器。

    only_if_owner=True 时仅关闭由当前线程创建的共享实例，避免预检失败或
    并发任务误关另一线程正在使用的浏览器。

    ★ 关闭动作放在 launch 锁**外面**（2026-09-26）：close() 会释放 profile
    生命周期租约，而 get_browser() 是「先拿 launch 锁、再拿租约」——如果这里
    在锁内关闭，就形成「锁→租约 / 租约→锁」的反向顺序，两边互等。
    """
    global _shared_browser, _shared_owner_thread
    tid = threading.get_ident()
    with _browser_lock:
        if only_if_owner and _shared_owner_thread not in (None, tid):
            return
        browser, _shared_browser = _shared_browser, None
        _shared_owner_thread = None
    if browser is not None:
        browser.close()
