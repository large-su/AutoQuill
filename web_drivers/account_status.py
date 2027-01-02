"""Provider-bound account checks. Never return credentials or treat busy as login."""
import threading
import time
from urllib.parse import urlsplit

from web_drivers import browser_pool as pool
from web_drivers.base import page_polls

_states = {}
_lock = threading.Lock()
_SITES = {
    "DeepSeek": ("chat.deepseek.com",),
    "Doubao": ("www.doubao.com",),
    "Kimi": ("www.kimi.com", "kimi.com", "kimi.moonshot.cn"),
    "Qianwen": ("www.qianwen.com", "qianwen.com"),
    "Yuanbao": ("yuanbao.tencent.com",),
    "ChatGLM": ("chatglm.cn",),
    "Aizex": ("aizex.net",),
}
_MESSAGES = {
    "ready": "已登录，未测试回复",
    "logged_out": "尚未登录，请打开网页登录",
    "restricted": "平台提示账号受限，请到官网查看说明或申诉，或手动选择其他模型",
    "rate_limited": "平台提示访问过于频繁，已自动暂停发送以保护账号，请稍后再试",
    "challenge": "网页需要人工验证，请打开网页完成验证后再次检查",
    "unknown": "暂无法确认账号状态，请稍后重试；这不表示已退出登录",
    "busy": "浏览器正在使用中，请在当前任务或登录结束后检查",
}

# Read only booleans: no cookies, tokens, account identifiers or chat text leave JS.
_STATE_JS = r"""(name) => {
    const visible = e => !!(e && (e.offsetWidth || e.offsetHeight) &&
        getComputedStyle(e).visibility !== 'hidden');
    const any = s => [...document.querySelectorAll(s)].some(visible);
    const inputs = {
        DeepSeek: 'textarea,[contenteditable="true"]',
        Doubao: '.tiptap[contenteditable="true"],textarea',
        Kimi: '.chat-input-editor[contenteditable="true"]',
        Qianwen: '[data-slate-editor="true"][contenteditable="true"]',
        Yuanbao: '.ql-editor[contenteditable="true"]',
        ChatGLM: 'textarea.scroll-display-none,textarea',
        Aizex: '#prompt-textarea'
    };
    const composer = [...document.querySelectorAll(inputs[name] || 'textarea')]
        .some(e => visible(e) && !e.disabled && !e.readOnly);
    const controls = [...document.querySelectorAll(
        'button,a,[role="button"],[data-testid="to_login_button"],[class*="login"],[class*="Login"],.sidebar-user-name')];
    const login = controls.some(e => visible(e) &&
        /^(登录|立即登录|登录\/注册|登录或注册|登录以同步历史会话|未登录|去登录|登录账号|登录送积分好礼)$/.test((e.innerText || '').trim()));
    let account = [...document.querySelectorAll('button,a,[role="menuitem"]')]
        .some(e => visible(e) && /^(退出登录|退出账号|登出|Log out|Sign out)$/.test((e.innerText || '').trim()));
    // Restriction evidence must be site UI, not a user prompt or generated story.
    const notices = [...document.querySelectorAll(
        '[role="alert"],[role="dialog"],[class*="toast"],[class*="Toast"],.ds-toast,.ds-toast__content,.ds-toast-container,.ant-message-notice-content,.t-message,.ban-container')]
        .filter(visible).map(e => (e.innerText || '').slice(0, 1200)).join('\n');
    const restricted = (name === 'ChatGLM' && any('.ban-container')) ||
        /(?:账号|账户|帐号).{0,24}(?:已被?停用|封禁|封停|封号|禁用|限制使用|禁止使用|暂停服务)|(?:account).{0,30}(?:banned|suspended|disabled)/i.test(notices);
    const rateLimited = /请求频率过高|并发请求过多|发送消息的频率过快|(?:操作|请求|发送|提问|访问).{0,10}(?:过于频繁|太频繁|太快|上限)|too many requests|rate limit/i.test(notices);
    const challenge = any('iframe[src*="captcha"],iframe[src*="challenge"],#challenge-running,.tcaptcha-popup,.secsdk-captcha-drag-wrapper') ||
        /^(Just a moment|安全验证|人机验证|滑动验证|滑块验证|访问验证)/i.test(document.title) ||
        /人机验证失败|请完成安全验证|请完成人机验证|(?:需要|触发)人机验证|人机验证(?!成功|通过|已完成)/i.test(notices);
    let credential = false;
    if (name === 'DeepSeek') {
        try { const t = JSON.parse(localStorage.getItem('userToken') || 'null');
              credential = !!(t && typeof t.value === 'string' && t.value.trim()); } catch (_) {}
    }
    if (name === 'Kimi') {
        // Official auth store; anonymous_access_token is deliberately excluded.
        credential = ['access_token', 'msh_user_id'].every(k => {
            const v = localStorage.getItem(k); return v && v.trim() && !['null','undefined'].includes(v);
        });
    }
    if (name === 'Qianwen') {
        const user = window._USER_;
        account = account || !!(user && (user.userId || user.aliyunUid));
    }
    if (name === 'Yuanbao') {
        const nick = document.querySelector('.nick-info-name');
        account = account || !!(visible(nick) && (nick.innerText || '').trim() &&
            !/未登录|登录/.test(nick.innerText));
    }
    if (name === 'Aizex') {
        account = account || any('[data-testid="accounts-profile-button"]');
    }
    return {composer, login, account, restricted, rateLimited, challenge, credential};
}"""


def remember_status(name, status, message=None):
    result = {"provider": name, "status": status,
              "message": message or _MESSAGES[status], "checked_at": time.time()}
    with _lock:
        # Navigation can temporarily show a guest page. An account check is
        # never a new generation result, even when the check succeeds.
        previous = _states.get(name, {})
        if "last_reply" in previous:
            result.update(last_reply=previous["last_reply"], last_reply_at=previous["last_reply_at"])
        _states[name] = result
    return dict(result)


def remember_reply(name, outcome):
    """Only retain the last public outcome of this run, never the prompt or reply."""
    if name not in _SITES:
        return
    label = {"ok": "已收到回复", "empty": "思考后无正文", "interrupted": "回复中断",
             "timeout": "等待超时", "no_first_response": "未收到响应"}[outcome]
    with _lock:
        status = _states.get(name) or {"provider": name, "status": "unknown",
                                       "message": "尚未检查", "checked_at": None}
        _states[name] = dict(status, last_reply=label, last_reply_at=time.time())


def get_account_status(name):
    with _lock:
        return dict(_states.get(name) or {
            "provider": name, "status": "unknown", "message": "尚未检查", "checked_at": None})


def _validate(name):
    from config import WEB_DRIVERS
    if name not in _SITES or name not in WEB_DRIVERS:
        raise ValueError("未知的网页版模型")
    return WEB_DRIVERS[name]["url"]


# 匿名跟踪 cookie 与 passport_csrf_token 在未登录时也会出现，不算登录凭据。
_AUTH_COOKIES = {
    "Doubao": ({"sessionid", "sessionid_ss", "sid_guard", "sid_token", "passport_auth"},
               {"doubao.com", "www.doubao.com"}),
    "ChatGLM": ({"chatglm_token"}, {"chatglm.cn"}),
}


def _auth_cookie(context, name):
    if name not in _AUTH_COOKIES:
        return False
    names, domains = _AUTH_COOKIES[name]
    return any(c.get("name") in names and c.get("value")
               and ((c.get("expires") or -1) <= 0 or c["expires"] > time.time())
               and c.get("domain", "").lstrip(".") in domains
               for c in context.cookies())


def observe_account(name, page, login=False):
    if name == "DeepSeek":
        from web_drivers.deepseek_auth import DeepSeekAuthObserver
        # The login window intentionally starts signed out. Do not latch its
        # initial 401 forever after a successful sign-in; ban/mute still stop it.
        observer = DeepSeekAuthObserver(page, ignore_auth_errors=login)
        page._aq_account_observer = observer
        return observer
    return None


_ACCOUNT_ERRORS = {
    "restricted": pool.WebAccountRestricted,
    "rate_limited": pool.WebRateLimited,
    "challenge": pool.WebVerificationRequired,
    "logged_out": pool.WebLoginRequired,
}


def rejection_status(exc):
    return next((code for code, error in _ACCOUNT_ERRORS.items() if isinstance(exc, error)), None)


def _remember_rejection(name, exc):
    # 先匹配子类。账号受限继承登录失效，不能引导用户反复登录。
    status = rejection_status(exc)
    return remember_status(name, status, str(exc) if status != "logged_out" else None)


def inspect_account(name, context, page, *, require_token=False):
    """Inspect an already-open page without navigation or changing selection."""
    _validate(name)
    url = urlsplit(page.url if isinstance(page.url, str) else "")
    allowed = url.scheme == "https" and url.netloc in _SITES[name]
    if name == "Aizex":
        from web_drivers.aizex import is_chat_url
        allowed = is_chat_url(page.url)
    if not allowed:
        return remember_status(name, "unknown")
    observer = getattr(page, "_aq_account_observer", None)
    if observer:
        try:
            observer.raise_if_rejected()
        except tuple(_ACCOUNT_ERRORS.values()) as exc:
            return _remember_rejection(name, exc)
    if name == "DeepSeek" and url.path.rstrip("/") == "/banned":
        return remember_status(name, "restricted")
    if any(p in ("login", "signin", "sign_in", "sign-in") for p in url.path.lower().split("/")):
        return remember_status(name, "logged_out")
    if require_token and name == "DeepSeek":
        # 任务预检需同时确认输入框和有效 userToken，不能只凭设置页的账号图标。
        from web_drivers.deepseek import _deepseek_login_state
        ready = _deepseek_login_state(page)
        status = "unknown" if ready is None else "ready" if ready else "logged_out"
        return remember_status(name, status)
    facts = pool.safe_evaluate(page, _STATE_JS, name)
    if not isinstance(facts, dict):
        return remember_status(name, "unknown")
    for key, status in (("restricted", "restricted"), ("rateLimited", "rate_limited"),
                        ("challenge", "challenge"), ("login", "logged_out")):
        if facts.get(key):
            return remember_status(name, status)
    if facts.get("composer") and (facts.get("credential") or facts.get("account")
                                  or _auth_cookie(context, name)):
        return remember_status(name, "ready")
    return remember_status(name, "unknown")


def _record_visit(name, login, status):
    """检查与引导各记一次，DeepSeek 的限流统计由响应观察器负责。"""
    try:
        from core import route_metrics
        if login:
            route_metrics.record_login_trigger(provider=name, ok=status == "ready", event="setup:login")
        else:
            route_metrics.record_login_check(provider=name, status=status)
        if status == "rate_limited" and name != "DeepSeek":
            route_metrics.record_rate_limited(provider=name)
    except Exception:
        pass


def wait_for_account(name, context, page, *, timeout=8, login=False, strict=False):
    """元宝加载时可能先显示访客界面，再恢复账号。只在导航阶段等待，发送前仍须确认。"""
    result = None
    for _ in page_polls(page, seconds=timeout, interval_ms=250 if strict else 500):
        result = inspect_account(name, context, page, require_token=strict)
        status = result["status"]
        if status in ("ready", "restricted", "rate_limited"):
            break
        if not login and (status == "challenge" or (status == "logged_out" and name != "Yuanbao")):
            break
    return result or remember_status(name, "unknown")


def _inspect_in_context(name, context, timeout=8, *, login_browser=None, discover=False):
    """独立登录窗口和任务浏览器使用相同的站点识别、状态轮询与临时页收尾。"""
    from playwright.sync_api import TimeoutError as NavigationTimeout
    url = _validate(name)
    login = login_browser is not None
    page = context.new_page()
    result = None
    try:
        observe_account(name, page, login=login)
        if name == "Aizex":
            from web_drivers.aizex import enter_chat
            chat = enter_chat(context, page, login=login, timeout=timeout if login else 10)
            if chat is not page:
                page.close()
                page = chat
        else:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
            except NavigationTimeout:
                pass  # 导航超时后仍可能有完整可用的聊天页面。

        strict = name == "DeepSeek" and not (login or discover)
        result = wait_for_account(name, context, page, timeout=timeout, login=login, strict=strict)
        if result["status"] == "ready":
            if login:
                login_browser.save_storage_state()
            if discover:
                from web_drivers.capabilities import refresh_capabilities
                result["capabilities"] = refresh_capabilities(name, page)
                with _lock:
                    _states[name] = dict(result)
    except pool.WorkflowCancelled:
        raise
    except tuple(_ACCOUNT_ERRORS.values()) as exc:
        result = _remember_rejection(name, exc)
    except Exception:
        # 不向界面转发可能包含页面内容或网址的原始浏览器异常。
        result = remember_status(name, "unknown")
    finally:
        try:
            page.close()
        except Exception:
            pass
        if result is not None:
            _record_visit(name, login, result["status"])
    return result


def _visit(name, login, timeout, discover=False):
    _validate(name)
    if pool.profile_in_use() or pool.live_browsers() or not pool._browser_lock.acquire(blocking=False):
        return remember_status(name, "busy")
    try:
        if pool.profile_in_use() or pool.live_browsers():
            return remember_status(name, "busy")
        with pool.create_browser(headless=not login) as browser:
            return _inspect_in_context(name, browser.context, timeout,
                                       login_browser=browser if login else None, discover=discover)
    except pool.WorkflowCancelled:
        raise
    except pool.ProfileBusy:
        return remember_status(name, "busy")
    except Exception:
        return remember_status(name, "unknown")
    finally:
        pool._browser_lock.release()


def check_account_in_shared(name, timeout=8):
    """在任务线程的共享浏览器中检查登录态，避免任务前额外冷启关闭一次 Edge。"""
    browser = pool.get_browser()
    return _inspect_in_context(name, browser.context, timeout=timeout)


def check_account(name, refresh=True):
    return _visit(name, login=False, timeout=8, discover=refresh)


def login_account(name, timeout=300):
    # A new sign-in can change the account.
    with _lock:
        _states.pop(name, None)
    result = _visit(name, login=True, timeout=timeout, discover=True)
    return result["status"] == "ready", result["message"]


def require_ready(name, state, *, allow_loading=False, logout_message=None):
    """同一状态在设置检查与生成阶段产生相同的异常类型。加载时才允许继续等。"""
    status = state.get("status", "unknown")
    if status == "ready" or (status == "unknown" and allow_loading):
        return state
    error = _ACCOUNT_ERRORS.get(status, pool.WebLoginCheckError)
    if status == "logged_out":
        raise error(logout_message or f"{name} 网页需要重新登录")
    message = state.get("message") or _MESSAGES.get(status, _MESSAGES["unknown"])
    raise error(f"{name}：{message}" if name else message)


def _result_to_logged_in(result):
    if result["status"] == "logged_out":
        return False
    require_ready(None, result)
    return True


def logged_in(name):
    return _result_to_logged_in(check_account(name, refresh=False))


def logged_in_shared(name):
    return _result_to_logged_in(check_account_in_shared(name))


def account_entrypoints(name):
    """将模块的两个公开登录入口绑定到该站点，避免依赖用户当前选中的全局驱动。"""
    def web_llm_logged_in(use_shared_browser=False):
        return logged_in_shared(name) if use_shared_browser else logged_in(name)

    def login_web_flow(timeout=300):
        return login_account(name, timeout=timeout)

    return web_llm_logged_in, login_web_flow
