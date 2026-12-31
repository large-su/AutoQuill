# ============================================================
# llm_client.py — LLM API 网络层（由 llm_api.py 拆分，2026-08）
#
# 职责：底层 HTTP 流式调用与连通性测试。不包含业务逻辑。
#
# 架构位置：Layer 0 (Tools) — 被 story_generation / story_scoring /
#           workflows / main 共享。
#
# 运行时切换模型原理：函数内 `from config import ...` 动态读取
# 当前模块属性，Web 控制台 set_runtime_model 重赋值后立即生效。
# ============================================================

import json
import logging
import threading
import time

import requests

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
    res_at = reservation.get("reserved_at") if isinstance(reservation, dict) else None
    if report_usage and isinstance(usage, dict):
        try:
            from llm_token_tracker import tracker
            tracker.report(model, usage, now=res_at)
        except Exception:
            pass
    if report_usage and isinstance(usage, dict):
        try:
            from core import route_metrics
            route_metrics.record_api_usage(
                provider=model, model=model, usage=usage, reservation=reservation,
            )
        except Exception:
            pass


def _parse_non_streaming_response(resp, model, *, reservation=None, report_usage=True):
    """安全解析非流式响应：先记账有效 usage，再严格校验 choices/message/content。

    对于已收到 HTTP 200 的畸形响应（非 JSON / 非对象），保守保留在途预占不释放，
    防止服务端已实际计费却反复释放额度绕过日预算上限。
    返回 (content: str | None, finish_reason: str | None, error: str | None)。
    """
    try:
        data = resp.json()
    except Exception as exc:
        return None, None, f"响应 JSON 解析失败：{exc}"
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


def _call_llm_streaming(user_message, max_tokens, temperature=None,
                         on_chunk=None, label="LLM",
                         api_key=None, base_url=None, model=None,
                         extra_body=None):
    """
    通用的流式 chat.completions 调用。

    参数：
        user_message: 完整的用户消息文本
        max_tokens:   max_tokens 参数
        temperature:  温度（None 则用 config.LLM_API_TEMPERATURE）
        on_chunk:     可选回调 fn(content_chunk: str)。
                      若为 None：不打印不回调（静默累积）；
                      若为 sys.stdout.write：实时打印到终端。
        label:        日志标签
        api_key/base_url/model/extra_body: 显式覆盖（None → config 根配置）。
                      供文风剖析等复用 KB 专属配置（kb_manager 语义）。

    返回：(full_content: str, elapsed: float, error: str or None)
    """
    from core.llm_route import require_api_route
    require_api_route(f"流式 API 调用（{label}）")
    from config import (
        LLM_API_KEY, LLM_API_BASE_URL, LLM_API_MODEL,
        LLM_API_TEMPERATURE, LLM_API_TIMEOUT,
        LLM_API_FREQUENCY_PENALTY, LLM_API_PRESENCE_PENALTY,
        LLM_API_EXTRA_BODY,
    )
    if api_key is not None:
        LLM_API_KEY = api_key
    if base_url is not None:
        LLM_API_BASE_URL = base_url
    if model is not None:
        LLM_API_MODEL = model
    if extra_body is None:
        extra_body = LLM_API_EXTRA_BODY
    from config import (
        LLM_API_CONNECT_TIMEOUT, LLM_API_STREAM_READ_TIMEOUT,
        LLM_API_STREAM_FIRST_TOKEN_TIMEOUT,
        LLM_API_STREAM_IDLE_TIMEOUT,
    )

    if not LLM_API_KEY:
        return "", 0.0, "API Key 未配置"

    url = f"{LLM_API_BASE_URL}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LLM_API_KEY}"
    }
    payload = {
        "model": LLM_API_MODEL,
        "messages": [{"role": "user", "content": user_message}],
        "max_tokens": max_tokens,
        "temperature": temperature if temperature is not None else LLM_API_TEMPERATURE,
        "frequency_penalty": LLM_API_FREQUENCY_PENALTY,
        "presence_penalty": LLM_API_PRESENCE_PENALTY,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if isinstance(extra_body, dict):
        for k, v in extra_body.items():
            if k not in ("model", "messages", "stream"):
                payload[k] = v

    eff_max_tokens = payload.get("max_tokens", max_tokens)
    eff_prompt_chars = sum(len(str(m.get("content") or "")) for m in payload["messages"])

    start = time.time()
    full_content = ""
    last_usage = None
    response = None
    stream_stop = None
    stream_watchdog = None
    stream_state = {
        'first_content_at': None,
        'last_content_at': None,
        'timeout_reason': None,
    }
    # 思维链心跳：推理模型（deepseek-v4 等）先流 reasoning_content 再流
    # content，思维链期间无 on_chunk 回调，前端进度条与 server watchdog
    # 都依赖此心跳（否则长思维链被误判卡死）
    _reasoning = {"n": 0, "total": 0}

    reservation = None
    safe_to_release = False
    try:
        reservation = _reserve_api_call_or_raise(
            LLM_API_MODEL, label, max_tokens=eff_max_tokens, prompt_chars=eff_prompt_chars,
        )
        try:
            response = requests.post(
                url, headers=headers, json=payload,
                timeout=(LLM_API_CONNECT_TIMEOUT, LLM_API_STREAM_READ_TIMEOUT),
                stream=True,
            )
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ProxyError):
            safe_to_release = True
            raise
        response.encoding = "utf-8"

        if response.status_code != 200:
            safe_to_release = True
            return full_content, time.time() - start, \
                f"HTTP {response.status_code}: {response.text[:300]}"

        # Socket read timeout 无法区分 SSE 心跳与真实文本，
        # 用独立计时器观察实际内容 token 的到达。
        stream_started = time.time()
        stream_stop = threading.Event()

        def _watch_stream_content():
            while not stream_stop.wait(0.5):
                now = time.time()
                first_content_at = stream_state['first_content_at']
                if first_content_at is None:
                    if now - stream_started < LLM_API_STREAM_FIRST_TOKEN_TIMEOUT:
                        continue
                    stream_state['timeout_reason'] = (
                        f"等待首个内容 token 超过 {LLM_API_STREAM_FIRST_TOKEN_TIMEOUT}s "
                        "（连接后无内容）"
                    )
                elif now - stream_state['last_content_at'] >= LLM_API_STREAM_IDLE_TIMEOUT:
                    stream_state['timeout_reason'] = (
                        f"内容停滞超过 {LLM_API_STREAM_IDLE_TIMEOUT}s（无新 token）"
                    )
                else:
                    continue

                try:
                    response.close()
                except Exception:
                    pass
                return

        stream_watchdog = threading.Thread(
            target=_watch_stream_content,
            name=f"llm-stream-watchdog-{label}",
            daemon=True,
        )
        stream_watchdog.start()

        for line in response.iter_lines(decode_unicode=True):
            if stream_state['timeout_reason']:
                break
            if not line or not line.startswith("data: "):
                continue
            data_str = line[6:]
            if data_str.strip() == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
                if "usage" in chunk and chunk.get("usage"):
                    last_usage = chunk["usage"]
                    continue
                delta = chunk.get("choices", [{}])[0].get("delta", {})
                # 推理模型（deepseek-v4 等）先流 reasoning_content 再流 content：
                # 思维链期间的增量同样视为"流有活动"，避免看门狗误杀
                if delta.get("reasoning_content"):
                    now = time.time()
                    if stream_state['first_content_at'] is None:
                        stream_state['first_content_at'] = now
                        log.info(f"  {label}：收到首个 token（等待 "
                                 f"{now - stream_started:.1f}s），开始输出")
                    stream_state['last_content_at'] = now
                    _reasoning["n"] += len(delta["reasoning_content"])
                    _reasoning["total"] += len(delta["reasoning_content"])
                    if _reasoning["n"] >= 400:
                        log.info(f"  {label}：模型思考中… "
                                 f"已思考 {_reasoning['total']} 字符")
                        _reasoning["n"] = 0
                    continue
                content = delta.get("content", "")
                if content:
                    now = time.time()
                    if stream_state['first_content_at'] is None:
                        stream_state['first_content_at'] = now
                        log.info(f"  {label}：收到首个 token（等待 "
                                 f"{now - stream_started:.1f}s），开始输出")
                    stream_state['last_content_at'] = now
                    full_content += content
                    if on_chunk:
                        try:
                            on_chunk(content)
                        except Exception:
                            pass
            except json.JSONDecodeError:
                continue

        if stream_state['timeout_reason']:
            return (
                full_content,
                time.time() - start,
                stream_state['timeout_reason'],
            )

        if last_usage:
            _book_api_usage(LLM_API_MODEL, last_usage, reservation=reservation, report_usage=True)
            reservation = None
        else:
            # HTTP 200 已发出流式请求但未收到 usage：保留保守预占不释放，防止漏计费
            reservation = None

        return full_content, time.time() - start, None

    except ApiBudgetExceededError:
        raise
    except requests.exceptions.Timeout:
        if stream_state['timeout_reason']:
            return full_content, time.time() - start, stream_state['timeout_reason']
        return (
            full_content,
            time.time() - start,
            f"超时：连接/读取超过 {LLM_API_STREAM_READ_TIMEOUT}s",
        )
    except requests.exceptions.ConnectionError as e:
        if stream_state['timeout_reason']:
            return full_content, time.time() - start, stream_state['timeout_reason']
        return full_content, time.time() - start, f"ConnectionError: {e}"
    except Exception as e:
        if stream_state['timeout_reason']:
            return full_content, time.time() - start, stream_state['timeout_reason']
        return full_content, time.time() - start, f"Exception: {e}"
    finally:
        if reservation and safe_to_release:
            try:
                from core import route_metrics
                route_metrics.release_api_reservation(reservation)
            except Exception:
                pass
        if stream_stop is not None:
            stream_stop.set()
        if stream_watchdog is not None:
            stream_watchdog.join(timeout=1)
        if response is not None:
            try:
                response.close()
            except Exception:
                pass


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
    from config import LLM_API_KEY, LLM_API_BASE_URL, LLM_API_MODEL, LLM_API_EXTRA_BODY
    from config import KB_LLM_API_KEY as _kb_key
    from config import KB_LLM_BASE_URL as _kb_url
    from config import KB_LLM_MODEL as _kb_model
    from config import KB_LLM_EXTRA_BODY as _kb_extra_body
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
    """
    通用非流式 chat.completions 调用（与 _call_llm_streaming 签名对称）。

    参数：
        user_message:     完整的用户消息文本（当 messages 未提供时使用）
        max_tokens:       max_tokens 参数
        temperature:      温度（None 则用 config.LLM_API_TEMPERATURE）
        timeout:          HTTP 超时秒数
        api_key/base_url/model/extra_body: 显式覆盖（None → 根配置；
                          extra_body None → 根配置 EXTRA_BODY）。知识库任务
                          传入 resolve_kb_llm_config() 的产物。
        report_usage:     成功后是否上报 Token 用量（连通性测试等场景关掉）
        messages:         可选完整多轮消息列表 [{"role": ..., "content": ...}, ...]；
                          提供且非空时做全量校验并作为 payload["messages"] 发送。
        reject_truncated: 若为 True，finish_reason == "length" 的截断正文也视为不完整失败。

    返回：(content: str or None, elapsed: float, error: str or None)
    content 为 None 时 error 为失败描述。
    """
    from core.llm_route import require_api_route
    require_api_route("非流式 API 调用")
    from config import (
        LLM_API_KEY, LLM_API_BASE_URL, LLM_API_MODEL,
        LLM_API_EXTRA_BODY, LLM_API_TEMPERATURE,
    )
    if api_key is not None:
        LLM_API_KEY = api_key
    if base_url is not None:
        LLM_API_BASE_URL = base_url
    if model is not None:
        LLM_API_MODEL = model
    if extra_body is None:
        extra_body = LLM_API_EXTRA_BODY

    if not LLM_API_KEY or LLM_API_KEY == "密":
        return None, 0.0, "API Key 未配置"

    url = f"{LLM_API_BASE_URL.rstrip('/')}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LLM_API_KEY}"
    }
    if messages is not None:
        if not isinstance(messages, (list, tuple)):
            return None, 0.0, "messages 参数格式非法"
        if len(messages) == 0:
            req_messages = [{"role": "user", "content": user_message}]
        else:
            req_messages = []
            for m in messages:
                if (not isinstance(m, dict)
                        or m.get("role") not in ("system", "user", "assistant")
                        or not isinstance(m.get("content"), str)
                        or not m["content"].strip()):
                    return None, 0.0, "messages 包含非法角色或空内容"
                req_messages.append({"role": m["role"], "content": m["content"]})
    else:
        req_messages = [{"role": "user", "content": user_message}]

    payload = {
        "model": LLM_API_MODEL,
        "messages": req_messages,
        "max_tokens": max_tokens,
        "stream": False,
    }
    temperature = (temperature if temperature is not None
                   else LLM_API_TEMPERATURE)
    if temperature is not None:
        payload["temperature"] = temperature
    if isinstance(extra_body, dict):
        for k, v in extra_body.items():
            if k not in ("model", "messages", "stream"):
                payload[k] = v

    prompt_chars = sum(len(m["content"]) for m in req_messages)
    start = time.time()
    try:
        def _send_once(req_payload, req_timeout, call_label):
            res = _reserve_api_call_or_raise(
                LLM_API_MODEL, call_label,
                max_tokens=req_payload.get("max_tokens", max_tokens),
                prompt_chars=prompt_chars,
            )
            try:
                r = requests.post(url, headers=headers, json=req_payload, timeout=req_timeout)
                r.encoding = "utf-8"  # 强制 UTF-8，避免响应头无 charset 时中文乱码
                return r, res
            except (requests.exceptions.ConnectTimeout, requests.exceptions.ProxyError):
                # 仅在明确送达服务端前的建连超时/代理失败时释放预占；
                # ReadTimeout 与可能包裹响应体读超时的 ConnectionError 均保守保留预占
                if res:
                    try:
                        from core import route_metrics
                        route_metrics.release_api_reservation(res)
                    except Exception:
                        pass
                raise

        resp, reservation = _send_once(payload, timeout, "non_streaming")
        elapsed = time.time() - start
        if resp.status_code != 200:
            if reservation:
                try:
                    from core import route_metrics
                    route_metrics.release_api_reservation(reservation)
                except Exception:
                    pass
            return None, elapsed, f"HTTP {resp.status_code}: {resp.text[:300]}"
        content, finish_reason, parse_err = _parse_non_streaming_response(
            resp, LLM_API_MODEL, reservation=reservation, report_usage=report_usage,
        )
        if parse_err:
            return None, elapsed, parse_err
        # 仅限 DeepSeek 思考模型：思考链耗光 max_tokens 导致正文为空或被截断时，在剩余时限与日预算内兜底重试一次
        is_deepseek_model = "deepseek" in str(LLM_API_MODEL or "").lower()
        need_ds_fallback = (
            finish_reason == "length"
            and is_deepseek_model
            and payload.get("thinking") != {"type": "disabled"}
            and ((not content) or reject_truncated)
        )
        if need_ds_fallback:
            remaining = float(timeout) - (time.time() - start)
            if remaining <= 1.0:
                return None, time.time() - start, f"超时：思考链截断且剩余时限不足（{remaining:.1f}s）"
            log.warning(
                "API 思考链触及 max_tokens 导致正文不完整（model=%s），自动关闭思考兜底重试一次（剩余时限 %.1fs）",
                LLM_API_MODEL, remaining,
            )
            fallback_payload = dict(payload)
            fallback_payload.pop("reasoning_effort", None)
            fallback_payload["thinking"] = {"type": "disabled"}
            resp2, reservation2 = _send_once(fallback_payload, remaining, "non_streaming_fallback")
            elapsed = time.time() - start
            if resp2.status_code != 200:
                if reservation2:
                    try:
                        from core import route_metrics
                        route_metrics.release_api_reservation(reservation2)
                    except Exception:
                        pass
                return None, elapsed, f"HTTP {resp2.status_code}: {resp2.text[:300]}"
            content, finish_reason, parse_err2 = _parse_non_streaming_response(
                resp2, LLM_API_MODEL, reservation=reservation2, report_usage=report_usage,
            )
            if parse_err2:
                return None, elapsed, parse_err2
        if reject_truncated and finish_reason == "length":
            return None, elapsed, "响应因触及 max_tokens 被截断（finish_reason=length）"
        if not content:
            return None, elapsed, "响应内容为空"
        return content, elapsed, None
    except ApiBudgetExceededError:
        raise
    except requests.exceptions.Timeout:
        return None, time.time() - start, f"超时：{timeout}s 无响应"
    except requests.exceptions.RequestException as exc:
        return None, time.time() - start, f"请求失败：{exc}"
    except Exception as exc:
        return None, time.time() - start, f"异常：{exc}"


def test_api_connection():
    """测试 API 连接"""
    from core.llm_route import require_api_route
    require_api_route("API 连通性测试")
    from config import (
        LLM_API_KEY,
        LLM_API_BASE_URL,
        LLM_API_MODEL,
        LLM_API_EXTRA_BODY,
    )

    if not LLM_API_KEY:
        print("  ❌ API Key 未配置！")
        return False

    print(f"  测试 API 连接...")
    print(f"  地址：{LLM_API_BASE_URL}")
    print(f"  模型：{LLM_API_MODEL}")
    print(f"  Key：{LLM_API_KEY[:8]}...{LLM_API_KEY[-4:]}")

    url = f"{LLM_API_BASE_URL}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LLM_API_KEY}"
    }
    payload = {
        "model": LLM_API_MODEL,
        "messages": [{"role": "user", "content": "请回复：连接成功"}],
        "max_tokens": 1000,
        "stream": False
    }
    if isinstance(LLM_API_EXTRA_BODY, dict):
        payload.update(LLM_API_EXTRA_BODY)
    if ("deepseek-v4" in str(LLM_API_MODEL or "").lower()
            and "thinking" not in payload
            and "reasoning_effort" not in payload):
        # 连通性测试 max_tokens=1000：关掉思考链，避免回复被思考内容吃光
        payload["thinking"] = {"type": "disabled"}

    try:
        start = time.time()
        response = requests.post(url, headers=headers, json=payload, timeout=30)
        response.encoding = "utf-8"  # 强制 UTF-8
        elapsed = time.time() - start

        if response.status_code == 200:
            reply = response.json()["choices"][0]["message"]["content"]
            print(f"  ✓ 连接成功！（{elapsed:.1f}s）回复：{reply}")
            return True
        else:
            print(f"  ❌ HTTP {response.status_code}: {response.text[:200]}")
            return False
    except Exception as e:
        print(f"  ❌ {e}")
        return False
