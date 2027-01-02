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


_GENERATING = {_COMPLETION_PATH: "completion", _POW_PATH: "pow"}


def _endpoint(url):
    parsed = urlsplit(url or "")
    if (parsed.scheme != "https" or parsed.netloc != "chat.deepseek.com"
            or not parsed.path.startswith("/api/v0/")):
        return None
    path = parsed.path
    return path if re.fullmatch(r"/api/v0/[a-z_/]+", path) else "/api/v0/[other]"


def _response_kind(headers):
    mime = headers.get("content-type", "").split(";", 1)[0].strip()
    if mime == "text/event-stream":
        return "sse"
    if mime == "application/json" or mime.endswith("+json"):
        return "json"
    return "other" if mime else ""


def _gateway_challenge(status, headers):
    action = headers.get("x-amzn-waf-action", "")
    return ((status == 405 and action == "captcha")
            or (status == 202 and action == "challenge")
            or (status in (403, 429) and headers.get("cf-mitigated") == "challenge"))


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
            stage = _GENERATING.get(_endpoint(request.url))
            if stage:
                if len(self._request_turns) >= 64:
                    self._request_turns.clear()
                self._request_turns[id(request)] = self._turn_seq
                self._turn[f"{stage}_requested"] = True
        except Exception:
            return

    def _current_request(self, request):
        return self._request_turns.pop(id(request), self._turn_seq) == self._turn_seq

    def _fail_generation(self, endpoint, outcome, message):
        self._turn["outcome"] = outcome
        if self._generation_failure is None:
            self._generation_failure = message
            log.warning("DeepSeek 生成请求失败：endpoint=%s outcome=%s", endpoint, outcome)

    def _request_failed(self, request):
        try:
            if not self._current_request(request):
                return
            endpoint = _endpoint(request.url)
            if endpoint in _GENERATING:
                self._turn["request_failed_path"] = endpoint
                self._fail_generation(endpoint, "network_failed",
                                      f"DeepSeek 请求网络中断（{endpoint}），已停止等待")
        except Exception:
            return

    def _request_finished(self, request):
        # 导航时请求可能失效。只处理目标站点已结束的请求，不读取 SSE 或记录响应正文。
        try:
            current = self._current_request(request)
            response = request.response()
            if response is not None and (endpoint := _endpoint(response.url)):
                self._observe_response(response, endpoint, current)
        except Exception:
            return

    def _observe_response(self, response, endpoint, current):
        status = response.status
        headers = _normalized_headers(response)
        kind = _response_kind(headers)
        in_generation = current and endpoint in _GENERATING
        if in_generation:
            self._turn[f"{_GENERATING[endpoint]}_seen"] = True
            if endpoint == _COMPLETION_PATH:
                self._turn["completion_http"] = status
                if kind:
                    self._turn["response_kind"] = kind
        if self._rejection is not None:
            return

        def reject(reason, code=None, biz_code=None, outcome=None):
            # 风控信号对整个页面有效，但迟到的请求不能更改当前轮次的诊断。
            if reason != "challenge" or not self._ignore_auth_errors:
                self._rejection = (status, code, biz_code, reason)
            if current:
                self._turn["outcome"] = outcome or reason
            log.warning("DeepSeek 账号状态 %s：endpoint=%s http=%s code=%s biz_code=%s",
                        reason, endpoint, status, code, biz_code)

        # 网关有时也通过 429 发出验证挑战。HTTP 层的明确证据优先于正文。
        if _gateway_challenge(status, headers):
            return reject("challenge", outcome="verification_required")
        if status == 429:
            return reject("rate_limited", 429)
        if status == 401:
            if not self._ignore_auth_errors:
                reject("logged_out")
            return
        if in_generation and isinstance(status, int) and status >= 500:
            return self._fail_generation(endpoint, f"http_{status}",
                                         f"DeepSeek 服务端暂时繁忙或不可用（HTTP {status}），已停止等待")
        if kind != "json":
            return

        payload = response.json()
        if not isinstance(payload, dict):
            return
        code = _as_int_code(payload.get("code"))
        data = payload.get("data")
        biz_code = _as_int_code(data.get("biz_code")) if isinstance(data, dict) else None
        if in_generation:
            self._turn.update(code=code, biz_code=biz_code)
        codes = {code, biz_code}
        if codes & _CHALLENGE_CODES:
            return reject("challenge", code, biz_code, "verification_required")
        if codes & _RATE_LIMIT_CODES:
            return reject("rate_limited", code, biz_code)
        if codes & _RESTRICTED_CODES:
            return reject("restricted", code, biz_code)
        if endpoint == _COMPLETION_PATH and biz_code == 5:
            return reject("restricted", code, 50006, "muted")
        if codes & _AUTH_CODES and not self._ignore_auth_errors:
            return reject("logged_out", code, biz_code)
        if not current:
            return

        if codes & _POW_ERROR_CODES:
            self._fail_generation(endpoint, "pow_failed",
                                  f"DeepSeek 请求安全校验（PoW）未通过（状态码 {code or biz_code}），已停止等待")
        elif endpoint == _COMPLETION_PATH and biz_code not in (None, 0, 22):
            message = _COMPLETION_BIZ_MESSAGES.get(
                biz_code, f"DeepSeek 生成请求被平台拒绝（biz_code={biz_code}），已停止等待")
            self._fail_generation(endpoint, f"completion_biz_{biz_code}", message)
        elif endpoint == _POW_PATH and biz_code not in (None, 0):
            self._fail_generation(endpoint, f"pow_biz_{biz_code}",
                                  f"DeepSeek 生成前校验未通过（biz_code={biz_code}），已停止等待")

    def _record_rejection_once(self, kind):
        if self._telemetry_logged:
            return
        self._telemetry_logged = True
        try:
            from core import route_metrics
            record = (route_metrics.record_rate_limited if kind == "rate_limited"
                      else route_metrics.record_login_required)
            record(provider="DeepSeek")
        except Exception:
            pass

    def raise_if_rejected(self):
        if self._rejection is None:
            return
        from web_drivers.account_status import remember_status
        status, code, biz_code, kind = self._rejection
        if kind == "challenge":
            detail = code or biz_code or status
            message = (
                f"DeepSeek 网页端要求完成人机/安全验证（状态码 {detail}），"
                "已自动停止发送以保护账号，请手动打开官网完成验证后再试"
            )
            remember_status("DeepSeek", "challenge", message)
            raise WebVerificationRequired(message)
        if kind == "rate_limited":
            detail = "HTTP 429" if status == 429 else f"状态码 {code or biz_code}"
            message = (
                f"DeepSeek 网页端触发频率限制（{detail}），"
                "已自动停止发送以保护账号，请稍后再试"
            )
            remember_status("DeepSeek", "rate_limited", message)
            self._record_rejection_once(kind)
            raise WebRateLimited(message)
        if kind == "restricted":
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
        self._record_rejection_once(kind)
        raise WebLoginRequired(
            "DeepSeek 网页登录已失效"
            f"（{detail}），"
            "请在设置中重新登录后继续")

    def raise_if_generation_failed(self):
        """Raise immediately during active generation on terminal or non-logout failures."""
        self.raise_if_rejected()
        if self._generation_failure is not None:
            raise WebModelUnavailable(self._generation_failure)
