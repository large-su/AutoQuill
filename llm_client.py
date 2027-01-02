"""模型 HTTP 适配。每次调用单独预占和结算，流式与普通请求共用服务商快照。"""

from contextlib import suppress
import json
import logging
import threading
import time

import requests

from core.task_context import WorkflowCancelled, check_cancel

log = logging.getLogger(__name__)


class ApiBudgetExceededError(RuntimeError):
    """今日 API 调用次数或估算费用触及日预算硬熔断线。"""


def _reserve_api_call_or_raise(provider="", label="", *, max_tokens=None, prompt_chars=0):
    """在发起真实业务 HTTP API 请求前原子校验并预占日预算额度。

    显式连通性探测（_EXPLICIT_API_PROBE）豁免且不消耗业务调用配额。
    返回 reservation (dict | None)。
    """
    try:
        from core.llm_route import _EXPLICIT_API_PROBE
        if _EXPLICIT_API_PROBE.get():
            return None
    except Exception:  # noqa: BLE001
        pass
    from core import route_metrics
    allowed, info = route_metrics.reserve_api_call(
        provider=provider, label=label,
        max_tokens=max_tokens, prompt_chars=prompt_chars,
    )
    if not allowed:
        log.warning("API 日预算熔断拦截：%s", info)
        raise ApiBudgetExceededError(info)
    return info


def _book_api_usage(model, usage, *, reservation=None, report_usage=True):
    """在校验正文前独立登记有效 usage 与人民币估算费用，并结算对应预占额度。

    若服务端已返回 HTTP 200 但未附带 usage，保留原保守预占不释放，防止缺失 usage 绕过 RMB 熔断。
    """
    if not report_usage or not isinstance(usage, dict):
        return
    with suppress(Exception):
        from llm_token_tracker import Usage, tracker
        res_at = reservation.get("reserved_at") if isinstance(reservation, dict) else None
        measured = tracker.report(model, usage, now=res_at)
        if isinstance(measured, Usage):
            usage = measured
    with suppress(Exception):
        from core import route_metrics
        route_metrics.record_api_usage(provider=model, model=model, usage=usage, reservation=reservation)


def _parse_non_streaming_response(resp, model, *, reservation=None, report_usage=True):
    """安全解析非流式响应：先记账有效 usage，再严格校验 choices/message/content。

    对于已收到 HTTP 200 的畸形响应（非 JSON / 非对象），保守保留在途预占不释放，
    防止服务端已实际计费却反复释放额度绕过日预算上限。
    返回 (content: str | None, finish_reason: str | None, error: str | None)。
    """
    try:
        data = resp.json()
    except ValueError:
        return None, None, "响应 JSON 解析失败"
    if not isinstance(data, dict):
        return None, None, "响应格式异常：顶层非 JSON 对象"
    _book_api_usage(model, data.get("usage"), reservation=reservation, report_usage=report_usage)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, None, "响应格式异常：缺少有效 choices"
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        return None, None, "响应格式异常：缺少有效 message"
    finish_reason = choice.get("finish_reason")
    raw_content = message.get("content")
    if raw_content is None:
        content = ""
    elif isinstance(raw_content, str):
        content = raw_content.strip()
    else:
        return None, finish_reason, "响应格式异常：content 非字符串"
    return content, finish_reason, None


def _messages(text, messages):
    if messages is not None and not isinstance(messages, (list, tuple)):
        raise ValueError("messages 参数格式非法")
    if not messages:
        return [{"role": "user", "content": text}]
    result = []
    for item in messages:
        if (not isinstance(item, dict) or item.get("role") not in ("system", "user", "assistant")
                or not isinstance(item.get("content"), str) or not item["content"].strip()):
            raise ValueError("messages 包含非法角色或空内容")
        result.append({"role": item["role"], "content": item["content"]})
    return result


def _chat_request(text, max_tokens, temperature, api_key, base_url, model, extra_body,
                  *, stream=False, messages=None):
    import config
    key, url, name, extra = config.api_settings()
    if api_key is not None:
        key = api_key
    elif base_url is not None and base_url.rstrip("/") != (url or "").rstrip("/"):
        raise ValueError("更换 API 服务地址需要同时提供对应的 Key")
    if not _valid_api_key(key):
        raise ValueError("API Key 未配置")
    if base_url is not None:
        url = base_url
    if not url:
        raise ValueError("API 地址未配置")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    payload = dict(model=name if model is None else model, messages=_messages(text, messages),
                   max_tokens=max_tokens, stream=stream)
    temp = config.LLM_API_TEMPERATURE if temperature is None else temperature
    if temp is not None:
        payload["temperature"] = temp
    if stream:
        payload.update(frequency_penalty=config.LLM_API_FREQUENCY_PENALTY,
                       presence_penalty=config.LLM_API_PRESENCE_PENALTY,
                       stream_options={"include_usage": True})
    if extra_body is not None:
        extra = extra_body
    if isinstance(extra, dict):
        payload.update({k: v for k, v in extra.items() if k not in ("model", "messages", "stream")})
    return f"{url.rstrip('/')}/chat/completions", headers, payload


def _post_chat(url, headers, payload, timeout, label):
    """每次真实发送前预占。仅在确认未成功请求时撤销，200 缺失用量仍保留预占。"""
    from core import route_metrics
    check_cancel()
    reservation = _reserve_api_call_or_raise(
        payload["model"], label, max_tokens=payload["max_tokens"],
        prompt_chars=sum(len(str(m["content"] or "")) for m in payload["messages"]))
    options = {"stream": True} if payload["stream"] else {}
    try:
        check_cancel()
        response = requests.post(url, headers=headers, json=payload, timeout=timeout, **options)
    except (WorkflowCancelled, requests.exceptions.ConnectTimeout, requests.exceptions.ProxyError):
        if reservation:
            with suppress(Exception):
                route_metrics.release_api_reservation(reservation)
        raise
    response.encoding = "utf-8"
    if response.status_code != 200:
        if reservation:
            with suppress(Exception):
                route_metrics.release_api_reservation(reservation)
        try:
            raise requests.HTTPError(f"HTTP {response.status_code}")
        finally:
            with suppress(Exception):
                response.close()
    return response, reservation


class _StreamActivity:
    """共享一个进度时钟。思考和正文都能续期，空心跳不能掩盖卡死。"""

    def __init__(self, response, label):
        self.response, self.label = response, label
        self.start = time.monotonic()
        self.last = None
        self.timeout = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._watch, name=f"llm-stream-watchdog-{label}", daemon=True)

    def _watch(self):
        import config
        while not self.stop.wait(0.5):
            last = self.last
            now = time.monotonic()
            if last is None:
                limit = config.LLM_API_STREAM_FIRST_TOKEN_TIMEOUT
                if now - self.start < limit:
                    continue
                self.timeout = f"等待首个内容 token 超过 {limit}s （连接后无内容）"
            else:
                limit = config.LLM_API_STREAM_IDLE_TIMEOUT
                if now - last < limit:
                    continue
                self.timeout = f"内容停滞超过 {limit}s（无新 token）"
            with suppress(Exception):
                self.response.close()
            return

    def tick(self):
        first = self.last is None
        self.last = time.monotonic()
        if first:
            log.info("  %s：收到首个 token（等待 %.1fs），开始输出", self.label, self.last - self.start)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=1)
        with suppress(Exception):
            self.response.close()


def _read_stream(activity, parts, on_chunk, model, reservation):
    reasoning = last_log = 0
    usage = finish = None
    done = False
    try:
        for line in activity.response.iter_lines(decode_unicode=True):
            check_cancel()
            if activity.timeout:
                break
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                done = True
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("error"):
                return "服务商返回流式错误"
            usage = chunk.get("usage") or usage
            choices = chunk.get("choices")
            if not choices:
                continue
            if not isinstance(choices, list) or not isinstance(choices[0], dict):
                return "流式响应格式异常：choices 无效"
            choice = choices[0]
            finish = choice.get("finish_reason") or finish
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                return "流式响应格式异常：delta 无效"
            thought, content = delta.get("reasoning_content"), delta.get("content")
            if any(value is not None and not isinstance(value, str) for value in (thought, content)):
                return "流式响应格式异常：正文或思考内容不是文本"
            if thought or content:
                activity.tick()
            if thought:
                reasoning += len(thought)
                if reasoning - last_log >= 400:
                    log.info("  %s：模型思考中… 已思考 %d 字符", activity.label, reasoning)
                    last_log = reasoning
            if content:
                parts.append(content)
                if on_chunk:
                    with suppress(Exception):
                        on_chunk(content)
    finally:
        if usage:
            _book_api_usage(model, usage, reservation=reservation)
    if activity.timeout:
        return activity.timeout
    if finish in ("length", "content_filter"):
        return f"流式响应未完成（finish_reason={finish}）"
    if not done and finish != "stop":
        return "流式连接提前结束，未收到完成标志"
    return None


def _call_llm_streaming(user_message, max_tokens, temperature=None,
                         on_chunk=None, label="LLM",
                         api_key=None, base_url=None, model=None, extra_body=None):
    """返回正文、耗时、错误。失败时正文只用于诊断，不可作为完成稿。"""
    import config
    from core.llm_route import require_api_route
    require_api_route(f"流式 API 调用（{label}）")
    try:
        url, headers, payload = _chat_request(
            user_message, max_tokens, temperature, api_key, base_url, model, extra_body, stream=True)
    except ValueError as exc:
        return "", 0.0, str(exc)
    start = time.time()
    timeout = (config.LLM_API_CONNECT_TIMEOUT, config.LLM_API_STREAM_READ_TIMEOUT)
    parts = []
    activity = None
    try:
        response, reservation = _post_chat(url, headers, payload, timeout, label)
        with _StreamActivity(response, label) as activity:
            error = _read_stream(activity, parts, on_chunk, payload["model"], reservation)
    except (ApiBudgetExceededError, WorkflowCancelled):
        raise
    except requests.exceptions.Timeout:
        error = f"超时：连接/读取超过 {timeout[1]}s"
    except requests.exceptions.ConnectionError:
        error = "ConnectionError: 无法连接 API 服务"
    except requests.HTTPError as exc:
        error = str(exc)
    except Exception as exc:
        error = f"Exception: {type(exc).__name__}"
    check_cancel()
    if activity and activity.timeout:
        error = activity.timeout
    return "".join(parts), time.time() - start, error


def api_configured():
    """当前服务商/模型的 API Key 是否就绪（非空、非占位符、非掩码）。"""
    import config
    from core.llm_route import is_api_route, is_route_frozen
    if is_route_frozen() and is_api_route():
        return _valid_api_key(config.api_profile().key)
    try:
        key = config._load_provider_config(config.LLM_PROVIDER, config.LLM_MODEL_ID).get("apiKey")
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return False
    return _valid_api_key(key)


def _valid_api_key(val):
    key = str(val or "").strip()
    return bool(key and key != "密" and not key.startswith("sk-your-"))


def resolve_kb_llm_config():
    """知识库任务 LLM 配置：原子化解析，绝不跨服务商混拼 Key/URL/extra_body。

    返回 (api_key, base_url, model, extra_body)。
    规则：
      1. KB 同时配置了独立有效 api_key 且有非空 base_url：返回完整 KB 束；
      2. KB 未配置独立有效 api_key，且（KB 未设 base_url 或与主服务商同源）：
         复用主服务商 api_key/base_url，允许同源指定 KB model/extra_body；
      3. 任何半配置或跨服务商混拼（如 KB 有 key 缺 url、主 url 为空但 KB 有独立 url、
         或 KB 指向不同服务商但缺独立 key）：原子回退完整主服务商配置。
    """
    from config import api_settings
    LLM_API_KEY, LLM_API_BASE_URL, LLM_API_MODEL, LLM_API_EXTRA_BODY = api_settings()
    _kb_key, _kb_url, _kb_model, _kb_extra_body = api_settings(knowledge=True)
    kb_key = str(_kb_key or "").strip()
    kb_url = str(_kb_url or "").strip()
    kb_model = str(_kb_model or "").strip()
    p_url = str(LLM_API_BASE_URL or "").strip()
    kb_has_key = _valid_api_key(kb_key)
    if kb_has_key and kb_url:
        return (
            kb_key,
            kb_url,
            kb_model or LLM_API_MODEL,
            dict(_kb_extra_body or {}),
        )
    if (not kb_has_key) and ((not kb_url) or (p_url and kb_url.rstrip("/") == p_url.rstrip("/"))):
        extra = (dict(_kb_extra_body) if _kb_extra_body
                 else dict(LLM_API_EXTRA_BODY or {}))
        return (
            LLM_API_KEY,
            p_url or LLM_API_BASE_URL,
            kb_model or LLM_API_MODEL,
            extra,
        )
    log.warning("KB 辅助配置不完整或指向不同服务商（缺独立 Key 或独立 Base URL），原子回退主服务商配置")
    return (
        LLM_API_KEY,
        LLM_API_BASE_URL,
        LLM_API_MODEL,
        dict(LLM_API_EXTRA_BODY or {}),
    )


def call_llm_non_streaming(user_message, max_tokens, temperature=None,
                           timeout=120,
                           api_key=None, base_url=None, model=None,
                           extra_body=None, report_usage=True,
                           messages=None, reject_truncated=False):
    """多轮或单轮调用。思考占完额度时，DeepSeek 可在原时限内关闭思考重试一次。"""
    from core.llm_route import require_api_route
    require_api_route("非流式 API 调用")
    try:
        url, headers, payload = _chat_request(
            user_message, max_tokens, temperature, api_key, base_url, model, extra_body, messages=messages)
    except ValueError as exc:
        return None, 0.0, str(exc)

    start = time.time()
    model = payload["model"]
    try:
        for attempt in range(2):
            remaining = timeout if not attempt else float(timeout) - (time.time() - start)
            if attempt:
                if remaining <= 1.0:
                    return None, time.time() - start, f"超时：思考链截断且剩余时限不足（{remaining:.1f}s）"
                log.warning("API 思考触及 max_tokens，关闭思考重试一次（剩余 %.1fs）", remaining)
                payload = {**payload, "thinking": {"type": "disabled"}}
                payload.pop("reasoning_effort", None)
            label = "non_streaming_fallback" if attempt else "non_streaming"
            response, reservation = _post_chat(url, headers, payload, remaining, label)
            elapsed = time.time() - start
            try:
                content, finish, error = _parse_non_streaming_response(
                    response, model, reservation=reservation, report_usage=report_usage)
            finally:
                with suppress(Exception):
                    response.close()
            check_cancel()
            if error:
                return None, elapsed, error
            if not (finish == "length" and "deepseek" in str(model).lower()
                    and payload.get("thinking") != {"type": "disabled"}
                    and (not content or reject_truncated)):
                break
        if reject_truncated and finish == "length":
            return None, elapsed, "响应因触及 max_tokens 被截断（finish_reason=length）"
        if not content:
            return None, elapsed, "响应内容为空"
        return content, elapsed, None
    except (ApiBudgetExceededError, WorkflowCancelled):
        raise
    except requests.HTTPError as exc:
        return None, time.time() - start, str(exc)
    except requests.exceptions.Timeout:
        return None, time.time() - start, f"超时：{timeout}s 无响应"
    except requests.exceptions.RequestException as exc:
        return None, time.time() - start, f"请求失败：{type(exc).__name__}"
    except Exception as exc:
        return None, time.time() - start, f"异常：{type(exc).__name__}"


def test_api_connection():
    """命令行连通性检查。与控制台同样只发送显式探测，不打印任何密钥片段。"""
    from config import api_settings
    from core.llm_route import allow_explicit_api_probe, require_api_route
    require_api_route("API 连通性测试")
    key, url, model, extra = api_settings()
    if ("deepseek-v4" in str(model).lower() and "thinking" not in extra
            and "reasoning_effort" not in extra):
        extra["thinking"] = {"type": "disabled"}
    print(f"  测试 API 连接... 模型：{model}")
    with allow_explicit_api_probe():
        text, elapsed, error = call_llm_non_streaming(
            "请回复：连接成功", max_tokens=1000, timeout=30, report_usage=False,
            api_key=key, base_url=url, model=model, extra_body=extra)
    print(f"  ❌ {error}" if error else f"  ✓ 连接成功！（{elapsed:.1f}s）回复：{text}")
    return not error
