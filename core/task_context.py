"""任务取消、生成进度与不可降级的外部状态。底层业务无需导入浏览器实现。"""

from contextlib import contextmanager
from contextvars import ContextVar


class WorkflowCancelled(Exception):
    """用户取消操作（Web 控制台「停止」按钮）。"""


class WebInteractionError(RuntimeError):
    """An explicit website state that callers must not replace with a fallback."""


class WebLoginRequired(WebInteractionError):
    """网站明确要求重新登录；不得当作生成失败重试或切换 API。"""


class WebAccountRestricted(WebLoginRequired):
    """平台明确限制账号使用；停止任务，但重新登录不能解除该限制。"""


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


class WebReplyStalled(WebGenerationTimeout):
    """A confirmed web request stopped making progress before any body arrived."""


_legacy_hook = None
_unset = object()
_cancel = ContextVar("web_cancel_scope", default=_unset)
_observer = ContextVar("web_generation_activity", default=None)
_cleaning = ContextVar("web_session_cleanup", default=False)


@contextmanager
def _bound(var, value):
    token = var.set(value)
    try:
        yield
    finally:
        var.reset(token)


def cancellation_scope(fn):
    """None 显式关闭旧的全局钩子。退出本次作用域后恢复之前的检查。"""
    return _bound(_cancel, fn)


def generation_activity_scope(callback):
    return _bound(_observer, callback)


def publish_generation_activity(driver_id, snapshot):
    """只通知进度快照，观察线程不能调用浏览器。"""
    callback = _observer.get()
    if callback is not None:
        callback(driver_id, dict(snapshot))


def session_cleanup():
    """只在当前上下文允许停止后的有界清理。"""
    return _bound(_cleaning, True)


def set_cancel_hook(fn):
    global _legacy_hook
    _legacy_hook = fn


def check_cancel():
    if _cleaning.get():
        return
    hook = _cancel.get()
    if hook is _unset:
        hook = _legacy_hook
    reason = hook() if hook is not None else None
    if reason:
        raise WorkflowCancelled(reason if isinstance(reason, str) else "已由用户停止")
