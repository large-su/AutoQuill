"""Observe DeepSeek's explicit auth, rate-limit, challenge, and generation failures without retaining secrets."""
import logging
import re
from urllib.parse import urlsplit

from web_drivers.browser_pool import (
    WebAccountRestricted,
    WebLoginRequired,
    WebModelUnavailable,
    WebRateLimited,
    WebVerificationRequired,
)

log = logging.getLogger(__name__)
_AUTH_CODES = {40002, 40003}  # Official web client: MISSING_TOKEN, INVALID_TOKEN.
_BANNED_CODES = {40012}       # Official web client: USER_IS_BANNED.
_MUTED_CODES = {50006}        # Official web client: MUTED.
_RESTRICTED_CODES = _BANNED_CODES | _MUTED_CODES
_RATE_LIMIT_CODES = {40029, 42900}  # IP_ACCESS_RESTRICTED (official) + legacy 42900.
_CHALLENGE_CODES = {40303, 40304}   # CHALLENGE_REQUIRED, CHALLENGE_FAILED.
_POW_ERROR_CODES = {40300, 40301}   # POW_HEADER_ERROR, INVALID_POW_RESPONSE.

_COMPLETION_PATH = "/api/v0/chat/completion"
_POW_PATH = "/api/v0/chat/create_pow_challenge"
_COMPLETION_BIZ_MESSAGES = {
    3: "DeepSeek 当前会话消息数已达上限（biz_code=3），请开启新对话",
    11: "DeepSeek 上一条回复仍在生成中（biz_code=11），已停止重复提交",
    15: "DeepSeek 深度思考额度已用尽（biz_code=15），请稍后再试或切换模型",
}


def _as_int_code(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _normalized_headers(response):
    raw = getattr(response, "headers", None)
    if not isinstance(raw, dict):
        return {}
    return {str(k).lower(): str(v).lower() for k, v in raw.items()}


def _safe_endpoint(path):
    return path if re.fullmatch(r"/api/v0/[a-z_/]+", path or "") else "/api/v0/[other]"


class DeepSeekAuthObserver:
    """Page-scoped passive evidence, read only after a response finishes downloading.

    SSE streams are never read. Generic 403/5xx alone do not establish logout.
    Explicit auth, ban/mute, rate-limit, gateway/human challenge, PoW failure,
    and completion business rejections are classified separately with zero secrets.
    """

    def __init__(self, page, ignore_auth_errors=False):
        self.page = page
        self._rejection = None
        self._generation_failure = None
        self._ignore_auth_errors = ignore_auth_errors
        self._telemetry_logged = False
        self._turn_seq = 0
        self._request_turns = {}
        self._turn = self._blank_turn()
        # Keep requestfinished as the final page.on registration for test compatibility.
        page.on("request", self._request_started)
        page.on("requestfailed", self._request_failed)
        page.on("requestfinished", self._request_finished)

    @staticmethod
    def _blank_turn():
        return {
            "pow_requested": False,
            "completion_requested": False,
            "pow_seen": False,
            "completion_seen": False,
            "completion_http": None,
            "response_kind": "",
            "code": None,
            "biz_code": None,
            "request_failed_path": None,
            "outcome": "",
        }

    def reset_turn(self):
        """Reset per-prompt generation diagnostics before submitting a new prompt."""
        self._turn_seq += 1
        self._generation_failure = None
        self._turn = self._blank_turn()

    def has_submitted_request(self):
        """Return True if a PoW or completion request was already dispatched in this turn."""
        return bool(
            self._turn.get("pow_requested")
            or self._turn.get("completion_requested")
            or self._turn.get("pow_seen")
            or self._turn.get("completion_seen")
        )

    def turn_diagnostics(self):
        """Return a redacted snapshot of the latest prompt's network observations."""
        return dict(self._turn)

    def _request_started(self, request):
        try:
            url = urlsplit(getattr(request, "url", "") or "")
            if (url.scheme != "https" or url.netloc != "chat.deepseek.com"
                    or not url.path.startswith("/api/v0/")):
                return
            endpoint = _safe_endpoint(url.path)
            if endpoint in (_COMPLETION_PATH, _POW_PATH):
                if len(self._request_turns) >= 64:
                    self._request_turns.clear()
                self._request_turns[id(request)] = self._turn_seq
                if endpoint == _POW_PATH:
                    self._turn["pow_requested"] = True
                elif endpoint == _COMPLETION_PATH:
                    self._turn["completion_requested"] = True
        except Exception:
            return

    def _request_failed(self, request):
        try:
            req_turn = self._request_turns.pop(id(request), None)
            if req_turn is not None and req_turn != self._turn_seq:
                return
            url = urlsplit(getattr(request, "url", "") or "")
            if (url.scheme != "https" or url.netloc != "chat.deepseek.com"
                    or not url.path.startswith("/api/v0/")):
                return
            endpoint = _safe_endpoint(url.path)
            if endpoint in (_COMPLETION_PATH, _POW_PATH):
                self._turn["request_failed_path"] = endpoint
                self._turn["outcome"] = "network_failed"
                if self._generation_failure is None:
                    self._generation_failure = (
                        "network_failed",
                        None,
                        None,
                        None,
                        f"DeepSeek 请求网络中断（{endpoint}），已停止等待",
                    )
                    log.warning("DeepSeek 生成请求网络失败：endpoint=%s", endpoint)
        except Exception:
            return

    def _request_finished(self, request):
        try:
            req_turn = self._request_turns.pop(id(request), None)
            is_stale_turn = (req_turn is not None and req_turn != self._turn_seq)
            response = request.response()
            if response is None:
                return
            url = urlsplit(response.url)
            if (url.scheme != "https" or url.netloc != "chat.deepseek.com"
                    or not url.path.startswith("/api/v0/")):
                return
            endpoint = _safe_endpoint(url.path)
            status = response.status
            headers = _normalized_headers(response)
            content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()

            if not is_stale_turn:
                if endpoint == _POW_PATH:
                    self._turn["pow_seen"] = True
                elif endpoint == _COMPLETION_PATH:
                    self._turn["completion_seen"] = True
                    self._turn["completion_http"] = status
                    if content_type == "text/event-stream":
                        self._turn["response_kind"] = "sse"
                    elif content_type == "application/json" or content_type.endswith("+json"):
                        self._turn["response_kind"] = "json"
                    elif content_type:
                        self._turn["response_kind"] = "other"

            if self._rejection is not None:
                return

            # 1. Explicit gateway challenge headers (AWS WAF / Cloudflare)
            waf_action = headers.get("x-amzn-waf-action", "")
            cf_mitigated = headers.get("cf-mitigated", "")
            if ((status == 405 and waf_action == "captcha")
                    or (status == 202 and waf_action == "challenge")
                    or (status in (403, 429) and cf_mitigated == "challenge")):
                # Interactive login window lets the user solve CAPTCHA in place;
                # automated checks/generation latch challenge immediately.
                if not self._ignore_auth_errors:
                    self._rejection = (status, None, None, "challenge")
                if not is_stale_turn:
                    self._turn["outcome"] = "verification_required"
                log.warning("DeepSeek 触发网关安全验证：endpoint=%s http=%s", endpoint, status)
                return

            # 2. Explicit HTTP 429 rate limiting
            if status == 429:
                self._rejection = (status, 429, None, "rate_limited")
                if not is_stale_turn:
                    self._turn["outcome"] = "rate_limited"
                log.warning("DeepSeek 触发频率限制：endpoint=%s http=429", endpoint)
                return

            # 3. Explicit HTTP 401 unauthorized (ignored only in interactive login window)
            if status == 401:
                if self._ignore_auth_errors:
                    return
                self._rejection = (status, None, None, "logged_out")
                if not is_stale_turn:
                    self._turn["outcome"] = "logged_out"
                log.warning("DeepSeek 账号不可用：endpoint=%s http=401 code=None biz_code=None", endpoint)
                return

            # 4. Explicit HTTP 5xx on generation endpoints (check BEFORE SSE/JSON parsing!)
            if (not is_stale_turn
                    and endpoint in (_COMPLETION_PATH, _POW_PATH)
                    and isinstance(status, int) and status >= 500):
                self._turn["outcome"] = f"http_{status}"
                if self._generation_failure is None:
                    self._generation_failure = (
                        "server_unavailable",
                        status,
                        None,
                        None,
                        f"DeepSeek 服务端暂时繁忙或不可用（HTTP {status}），已停止等待",
                    )
                    log.warning("DeepSeek 服务端异常：endpoint=%s http=%s", endpoint, status)
                return

            # 5. Never read SSE streams
            if content_type == "text/event-stream":
                return

            # 6. Parse JSON payload when present (strictly keeping integer codes only)
            code = biz_code = None
            if content_type == "application/json" or content_type.endswith("+json"):
                try:
                    payload = response.json()
                except Exception:
                    payload = None
                if isinstance(payload, dict):
                    code = _as_int_code(payload.get("code"))
                    data = payload.get("data")
                    biz_code = _as_int_code(data.get("biz_code")) if isinstance(data, dict) else None
                    if not is_stale_turn and endpoint in (_COMPLETION_PATH, _POW_PATH):
                        self._turn["code"] = code
                        self._turn["biz_code"] = biz_code

            codes = {c for c in (code, biz_code) if c is not None}

            if codes & _CHALLENGE_CODES:
                if not self._ignore_auth_errors:
                    self._rejection = (status, code, biz_code, "challenge")
                if not is_stale_turn:
                    self._turn["outcome"] = "verification_required"
                log.warning(
                    "DeepSeek 需要人机验证：endpoint=%s http=%s code=%s biz_code=%s",
                    endpoint, status, code, biz_code)
                return

            if codes & _RATE_LIMIT_CODES:
                self._rejection = (status, code, biz_code, "rate_limited")
                if not is_stale_turn:
                    self._turn["outcome"] = "rate_limited"
                log.warning(
                    "DeepSeek 触发访问频率限制：endpoint=%s http=%s code=%s biz_code=%s",
                    endpoint, status, code, biz_code)
                return

            if codes & _RESTRICTED_CODES:
                self._rejection = (status, code, biz_code, "restricted")
                if not is_stale_turn:
                    self._turn["outcome"] = "restricted"
                log.warning(
                    "DeepSeek 账号不可用：endpoint=%s http=%s code=%s biz_code=%s",
                    endpoint, status, code, biz_code)
                return

            if endpoint == _COMPLETION_PATH and biz_code == 5:
                self._rejection = (status, code, 50006, "restricted")
                if not is_stale_turn:
                    self._turn["outcome"] = "muted"
                log.warning(
                    "DeepSeek 账号处于禁言限制：endpoint=%s http=%s biz_code=5",
                    endpoint, status)
                return

            if (codes & _AUTH_CODES) and not self._ignore_auth_errors:
                self._rejection = (status, code, biz_code, "logged_out")
                if not is_stale_turn:
                    self._turn["outcome"] = "logged_out"
                log.warning(
                    "DeepSeek 账号不可用：endpoint=%s http=%s code=%s biz_code=%s",
                    endpoint, status, code, biz_code)
                return

            if is_stale_turn:
                return

            # 7. Generation-scoped non-logout failures (fast-fail during active generation)
            if codes & _POW_ERROR_CODES:
                self._turn["outcome"] = "pow_failed"
                if self._generation_failure is None:
                    self._generation_failure = (
                        "pow_failed",
                        status,
                        code,
                        biz_code,
                        f"DeepSeek 请求安全校验（PoW）未通过（状态码 {code or biz_code}），已停止等待",
                    )
                    log.warning(
                        "DeepSeek PoW 校验失败：endpoint=%s http=%s code=%s biz_code=%s",
                        endpoint, status, code, biz_code)
                return

            if endpoint == _COMPLETION_PATH and biz_code not in (None, 0, 22):
                self._turn["outcome"] = f"completion_biz_{biz_code}"
                if self._generation_failure is None:
                    msg = _COMPLETION_BIZ_MESSAGES.get(
                        biz_code,
                        f"DeepSeek 生成请求被平台拒绝（biz_code={biz_code}），已停止等待",
                    )
                    self._generation_failure = ("completion_rejected", status, code, biz_code, msg)
                    log.warning(
                        "DeepSeek 生成请求被拒绝：endpoint=%s http=%s code=%s biz_code=%s",
                        endpoint, status, code, biz_code)
                return

            if endpoint == _POW_PATH and biz_code not in (None, 0):
                self._turn["outcome"] = f"pow_biz_{biz_code}"
                if self._generation_failure is None:
                    self._generation_failure = (
                        "pow_failed",
                        status,
                        code,
                        biz_code,
                        f"DeepSeek 生成前校验未通过（biz_code={biz_code}），已停止等待",
                    )
                    log.warning(
                        "DeepSeek PoW 接口返回异常：endpoint=%s http=%s biz_code=%s",
                        endpoint, status, biz_code)
                return
        except Exception:
            # A response disappearing during navigation is not evidence of logout.
            return

    def raise_if_rejected(self):
        if self._rejection is None:
            return
        status, code, biz_code, kind = self._rejection
        if kind == "challenge":
            from web_drivers.account_status import remember_status
            detail = code or biz_code or status
            message = (
                f"DeepSeek 网页端要求完成人机/安全验证（状态码 {detail}），"
                "已自动停止发送以保护账号，请手动打开官网完成验证后再试"
            )
            remember_status("DeepSeek", "challenge", message)
            raise WebVerificationRequired(message)
        if kind == "rate_limited":
            from web_drivers.account_status import remember_status
            detail = "HTTP 429" if status == 429 else f"状态码 {code or biz_code}"
            message = (
                f"DeepSeek 网页端触发频率限制（{detail}），"
                "已自动停止发送以保护账号，请稍后再试"
            )
            remember_status("DeepSeek", "rate_limited", message)
            if not self._telemetry_logged:
                self._telemetry_logged = True
                try:
                    from core import route_metrics
                    route_metrics.record_rate_limited(provider="DeepSeek")
                except Exception:  # noqa: BLE001
                    pass
            raise WebRateLimited(message)
        if kind == "restricted":
            from web_drivers.account_status import remember_status
            restricted_code = next((c for c in (code, biz_code)
                                    if c in _RESTRICTED_CODES), None)
            if restricted_code in _MUTED_CODES:
                message = (
                    f"DeepSeek 账号当前处于平台禁言限制状态（状态码 {restricted_code}），"
                    "请到官网查看解禁时间，或先在设置中手动切换其他模型"
                )
            else:
                message = (
                    f"DeepSeek 账号已被平台停用或限制使用（状态码 {restricted_code}），"
                    "请到官网查看限制说明或申诉，也可以在设置中手动选择其他模型"
                )
            remember_status("DeepSeek", "restricted", message)
            raise WebAccountRestricted(message)
        auth_code = code if code in _AUTH_CODES else biz_code
        detail = f"HTTP {status}"
        if auth_code is not None:
            detail += f"，认证码 {auth_code}"
        if not self._telemetry_logged:
            self._telemetry_logged = True
            try:
                from core import route_metrics
                route_metrics.record_login_required(provider="DeepSeek")
            except Exception:  # noqa: BLE001
                pass
        raise WebLoginRequired(
            "DeepSeek 网页登录已失效"
            f"（{detail}），"
            "请在设置中重新登录后继续")

    def raise_if_generation_failed(self):
        """Raise immediately during active generation on terminal or non-logout failures."""
        self.raise_if_rejected()
        if self._generation_failure is not None:
            _kind, _status, _code, _biz_code, message = self._generation_failure
            raise WebModelUnavailable(message)
