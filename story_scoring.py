"""筛选问题、给成稿排序。一次请求只使用当前任务的生成通道。"""

import logging
import math
import re

from core.story_text import parse_score_json, strip_json_fences, extract_json_block
from llm_client import call_llm_non_streaming, resolve_kb_llm_config

log = logging.getLogger(__name__)


def _prepare_api_extra_body(model, extra_body, *, mode):
    """仅补充缺省思考参数。保留用户设置，不修改传入配置。"""
    if not _deepseek_v4_default_budget(model, extra_body):
        return extra_body
    if extra_body is not None and not isinstance(extra_body, dict):
        return extra_body
    body = dict(extra_body or {})
    if mode == "screen":
        body["thinking"] = {"type": "disabled"}
    elif mode == "score":
        body["reasoning_effort"] = "low"
    return body


def _deepseek_v4_default_budget(model, extra_body):
    """是否应用 DeepSeek V4 的默认思考预算策略（无显式覆盖）。"""
    if "deepseek-v4" not in str(model or "").lower():
        return False
    body = extra_body if isinstance(extra_body, dict) else {}
    return "thinking" not in body and "reasoning_effort" not in body


def build_score_preview(story):
    """按评分预算提取原文片段，保持位置顺序且不重复正文。

    评分通常只需看到开头、若干中段和结尾。片段正文的字符数不超过
    ``SCORE_STORY_HEAD_CHARS + SCORE_STORY_MIDDLE_CHARS +
    SCORE_STORY_TAIL_CHARS``；省略说明属于标记，不计入该预算。
    """
    story = story or ""
    try:
        from config import story as story_config
        head_budget = int(getattr(story_config, "SCORE_STORY_HEAD_CHARS", 600))
        middle_budget = int(getattr(story_config, "SCORE_STORY_MIDDLE_CHARS", 400))
        tail_budget = int(getattr(story_config, "SCORE_STORY_TAIL_CHARS", 500))
    except (ImportError, TypeError, ValueError):
        head_budget, middle_budget, tail_budget = 600, 400, 500

    head_budget = max(0, head_budget)
    middle_budget = max(0, middle_budget)
    tail_budget = max(0, tail_budget)
    total_budget = head_budget + middle_budget + tail_budget
    if not story:
        return story
    if total_budget <= 0:
        return "【评分片段：预算为 0，未展示正文片段】"
    if len(story) <= total_budget:
        return story

    # 先锁定头尾，再在两者之间分出两个相互独立的中段窗口。
    head_end = min(head_budget, len(story))
    tail_start = max(head_end, len(story) - tail_budget)
    interior_start, interior_end = head_end, tail_start
    interior_len = max(0, interior_end - interior_start)
    middle_len = min(middle_budget, interior_len)
    ranges = []
    if head_end:
        ranges.append((0, head_end, "开头片段"))

    if middle_len:
        # 让两个窗口分布在中段，且不把同一段正文拼接两次。
        window_count = 2 if middle_len >= 2 else 1
        widths = [middle_len // window_count] * window_count
        widths[-1] += middle_len - sum(widths)
        free = interior_len - middle_len
        gap = free // (window_count + 1)
        gaps = [gap] * window_count
        gaps.append(free - gap * window_count)
        starts = []
        cursor = interior_start + gaps[0]
        for i, width in enumerate(widths):
            starts.append(cursor)
            cursor += width + gaps[i + 1]
        for start, width in zip(starts, widths):
            ranges.append((start, start + width, "中段片段"))

    if tail_budget:
        ranges.append((max(0, len(story) - tail_budget), len(story), "结尾片段"))
    ranges.sort(key=lambda item: item[0])

    output = []
    previous_end = 0
    for start, end, label in ranges:
        omitted = start - previous_end
        if omitted:
            output.append(
                f"【评分片段：省略 {omitted} 字；以下为原文片段】"
            )
        output.append(f"【{label}】\n{story[start:end]}")
        previous_end = end
    if previous_end < len(story):
        output.append(
            f"【评分片段：省略 {len(story) - previous_end} 字；以上为原文片段】"
        )
    return "\n\n".join(output)


def _local_screen_candidates(candidates, keep_best_only=False, *,
                             topic_preference=None):
    """网页模式纯本地候选筛选排序（0 次网页模型调用，完全委托给 core.topic_selector）。"""
    from core import topic_selector
    kept = topic_selector.rank_candidates_unified(candidates)
    top_title = str((kept[0] or {}).get("title") or "")[:30] if kept else ""
    log.info("问题池筛选（Web 模式纯本地排序，0 次模型调用）：保留 %d/%d 题，首选「%s」",
             len(kept), len(candidates or ()), top_title)
    return [kept[0]] if (keep_best_only and kept) else kept


def _local_score_stories(stories_data):
    """网页模式纯本地批量质量排序（0 次网页模型调用）。"""
    from core.story_studio import deterministic_studio_check
    for item in stories_data:
        title = str(item.get("title") or "")
        story = str(item.get("story") or "")
        ref = str(item.get("answer") or "")
        checks = deterministic_studio_check(story, title, ref)
        hard = len(checks.get("hard_issues") or [])
        soft = len(checks.get("soft_issues") or [])
        stats = checks.get("stats") or {}
        chars = int(stats.get("chars") or len(story))
        # 基准 50 分（满 60 体系），硬伤重扣、软伤轻扣、篇幅落 3400~6000 区间加分
        score = 52 - hard * 15 - soft * 5
        if 3400 <= chars <= 6000:
            score += 4
        if int(stats.get("opening_numeric_hits") or 0) == 0:
            score += 2
        score = max(1, min(60, score))
        item["score"] = score
        item["score_detail"] = {
            "本地硬伤数": hard,
            "本地软提示数": soft,
            "开篇数字数": int(stats.get("opening_numeric_hits") or 0),
            "正文字数": chars,
        }
        item["score_comment"] = (
            "本地质量体检通过" if (hard == 0 and soft == 0)
            else "；".join((checks["hard_issues"] + checks["soft_issues"])[:2])
        )
    stories_data.sort(key=lambda x: x.get("score", 0), reverse=True)
    log.info("批量评分（Web 模式纯本地排序，0 次模型调用）：共 %d 篇，最高 %d 分",
             len(stories_data), stories_data[0].get("score", 0) if stories_data else 0)
    return stories_data


def _web_llm_generate(prompt, what="请求", *, reuse_session=True):
    """Web 模式：用共享浏览器里的网页版大模型生成一次回答。

    与故事生成的 Web 通道共用 web_drivers.get_driver()，不依赖任何
    API Key。明确登录失效向上传递，暂停任务并引导登录；其他页面异常
    返回 None，调用方按「回退原顺序 / 原候选」处理。

    非复用请求由驱动新建会话并遵守自有会话的清理契约。
    """
    from core.task_context import WebInteractionError, WorkflowCancelled
    try:
        from web_drivers import get_driver
        driver = get_driver()
        if not reuse_session:
            return driver.generate(prompt, reuse_session=False)
        return driver.generate(prompt)
    except (WebInteractionError, WorkflowCancelled):
        # A clear sign-out is actionable and must stop the write workflow.
        raise
    except Exception as exc:
        log.warning("Web 模式%s失败：%s（自动回退）", what, exc)
        return None


def review_api(prompt, purpose, *, max_tokens, timeout):
    """原创审核与全文编辑共用辅助配置，各自决定复核不可用时如何处理。"""
    from core.task_context import WorkflowCancelled, check_cancel
    import llm_client

    check_cancel()
    try:
        key, base, model, extra = llm_client.resolve_kb_llm_config()
        if not key:
            return None, purpose + "未配置 API Key"
        reply, _, error = llm_client.call_llm_non_streaming(
            prompt, max_tokens=max_tokens, temperature=0.1, timeout=timeout,
            api_key=key, base_url=base, model=model, extra_body=extra)
        check_cancel()
    except WorkflowCancelled:
        raise
    except Exception as exc:
        log.warning("%s请求失败（%s）", purpose, type(exc).__name__)
        return None, purpose + "请求失败"
    if error:
        return None, purpose + "请求失败"
    if not reply:
        return None, purpose + "没有返回结果"
    return reply, ""


def originality_review(question_title, new_text, ref_text):
    """当前通道给出原创判断。普通请求失败时仍保留调用方的本地信号。"""
    from applications.zhihu_story.prompts import ORIGINALITY_AUDIT_PROMPT
    from core.llm_route import current_route
    route = current_route()

    prompt = (ORIGINALITY_AUDIT_PROMPT
              + f"\n\n### 知乎问题\n{(question_title or '')[:200]}\n"
              + f"\n### 新回答（生成内容）\n{(new_text or '')[:3000]}\n"
              + f"\n### 参考高赞回答\n{(ref_text or '')[:3000]}\n")

    if route == "api":
        reply, error = review_api(prompt, "原创审核", max_tokens=800, timeout=120)
        if error:
            log.warning("%s（仅用本地信号）", error)
            return None
    else:
        reply = _web_llm_generate(prompt, "原创审核")
        if not reply:
            log.warning("原创审核 Web 无结果（仅用本地信号）")
            return None
    if not isinstance(reply, str):
        return None
    try:
        data = extract_json_block(reply)
    except (TypeError, ValueError, RecursionError):
        return None
    if isinstance(data, dict) and str(data.get("verdict") or "").strip().lower() in (
            "original", "laundered", "copied"):
        reasons = data.get("reasons")
        if reasons and not isinstance(reasons, list):
            data["reasons"] = [reasons] if isinstance(reasons, str) else []
        return data
    return None


def _traffic_hint(candidate):
    if candidate.get("daily_pv") is None and candidate.get("opportunity_score") is None:
        return ""
    bits = []
    for key, label in (("daily_pv", "日增阅读"), ("answers", "回答数"), ("opportunity_score", "机会分")):
        value = _to_finite_number(candidate.get(key))
        if value is not None:
            text = f"{value:.1f}" if key == "opportunity_score" else str(round(value))
            bits.append(f"{label} {text}")
    return " [热度信号：" + " | ".join(bits) + "]" if bits else ""


def _judge_api(prompt, count, mode, provider):
    key, url, model, extra = provider
    if mode == "screen":
        tokens, temperature = max(2000, count * 120 + 200), 0.1
    else:
        floor = 6000 if _deepseek_v4_default_budget(model, extra) else 4000
        tokens, temperature = max(floor, count * 350 + 500), 0.3
    return call_llm_non_streaming(
        prompt, max_tokens=tokens, temperature=temperature, timeout=120,
        api_key=key, base_url=url, model=model,
        extra_body=_prepare_api_extra_body(model, extra, mode=mode))


def _judge(prompt, count, route, mode):
    """筛选或评分失败时由调用方保留原顺序。仅独立知识库鉴权失败可整组换回主配置。"""
    label = "问题池筛选" if mode == "screen" else "评分"
    if route == "web":
        return _web_llm_generate(prompt, label)
    import config
    from core.task_context import WorkflowCancelled
    try:
        provider = resolve_kb_llm_config()
        if not provider[0]:
            log.warning("%s跳过（无 API Key）", label)
            return None
        primary = config.api_settings()
        reply, _, error = _judge_api(prompt, count, mode, provider)
        if (mode == "score" and error and config.api_profile(knowledge=True).key and provider[0] != primary[0]
                and re.search(r"\b(?:401|403)\b|authentication|api[ _]?key", error, re.I)):
            log.warning("知识库评分鉴权失败，改用故事生成服务商重试一次")
            reply, _, error = _judge_api(prompt, count, mode, primary)
        if error:
            log.warning("%s请求失败，保留原顺序", label)
            return None
        return reply
    except WorkflowCancelled:
        raise
    except Exception as exc:
        log.warning("%s异常（%s），保留原顺序", label, type(exc).__name__)
        return None


def _question_prompt(candidates):
    from applications.zhihu_story.prompts import QUESTION_SCREEN_PROMPT
    preview = []
    for position, c in enumerate(candidates, 1):
        if c.get("index") is None:
            c["index"] = position
        title = (c.get("title") or "")[:120]
        answer = (c.get("answer") or "")[:400]
        hint = _traffic_hint(c)
        preview.append(
            f"[{c.get('index')}] 问题：{title}\n回答摘要：{answer}{hint}")
    return QUESTION_SCREEN_PROMPT + "\n\n--- 候选列表 ---\n" + "\n---\n".join(preview)


def screen_question_pool(candidates, keep_best_only=False, *, topic_preference=None):
    """保留适合写故事的候选。评分相近时可使用历史反馈，筛选失败时原样返回。"""
    from config.story import WEB_TOPIC_SCREEN_MODE
    from core.llm_route import current_route
    if not candidates:
        return []
    route = current_route()
    if route == "web" and str(WEB_TOPIC_SCREEN_MODE).strip().lower() != "llm":
        return _local_screen_candidates(candidates, keep_best_only, topic_preference=topic_preference)
    reply = _judge(_question_prompt(candidates), len(candidates), route, "screen")
    if not reply:
        return candidates
    try:
        data = extract_json_block(reply)
        if not isinstance(data, dict):
            raise ValueError("返回无法解析")
        raw_items = data.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("缺少候选结论")
        by_index = {int(candidate["index"]): candidate for candidate in candidates}
        if len(by_index) != len(candidates):
            raise ValueError("输入候选索引重复")
        items = {}
        for item in raw_items:
            raw_index = item.get("index") if isinstance(item, dict) else None
            if type(raw_index) is not int and not (isinstance(raw_index, str) and raw_index.isdecimal()):
                raise ValueError("返回索引无效")
            index = int(raw_index)
            if index not in by_index or index in items or not isinstance(item.get("keep"), bool):
                raise ValueError("返回索引或保留结论无效")
            items[index] = item

        kept = [dict(items[index], candidate=candidate) for index, candidate in by_index.items()
                if index in items and items[index]["keep"]]
        # 兼容只返回保留项的旧协议。整批否决需要每个候选都有明确结论。
        if not kept and len(items) != len(by_index):
            raise ValueError("整批否决缺少候选结论")
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        log.warning("问题池筛选解析失败：%s（沿用原候选）", exc)
        return candidates

    def _score(item):
        return _to_finite_number(item.get("score")) or 0

    kept.sort(key=_score, reverse=True)
    best_index = data.get("best_index")
    if best_index is not None and kept:
        try:
            keep_idx = int(best_index)
        except (TypeError, ValueError):
            keep_idx = None
        pos = next((i for i, it in enumerate(kept)
                    if int(it["candidate"]["index"]) == keep_idx), None)
        if pos and pos > 0:
            kept.insert(0, kept.pop(pos))

    if topic_preference is not None and len(kept) > 1:
        winner_score = _score(kept[0])
        chosen, highest = kept[0], None
        for item in kept:
            if abs(_score(item) - winner_score) > 1:
                continue
            value = topic_preference(item["candidate"].get("title") or "")
            if isinstance(value, (int, float)) and math.isfinite(value) and (highest is None or value > highest):
                chosen, highest = item, value
        if chosen is not kept[0]:
            log.info("同龄赞同反馈改选 #%s（模型首选 #%s）",
                     chosen["candidate"]["index"], kept[0]["candidate"]["index"])
            kept.insert(0, kept.pop(kept.index(chosen)))

    result = [it["candidate"] for it in kept]
    dropped = len(candidates) - len(result)
    log.info("问题池筛选：%d → 保留 %d（排除 %d）%s",
             len(candidates), len(result), dropped,
             f"，首选 #{result[0]['index']}" if result else "")
    if keep_best_only and result:
        return [result[0]]
    return result


_SCORE_DIMENSIONS = (
    ("hook", ()),
    ("plot", ("pacing",)),
    ("emotion", ("character",)),
    ("authenticity", ("language",)),
    ("ending", ()),
    ("format", ("texture",)),
)


def _to_finite_number(value):
    """把模型返回的数值（数字/数字字符串）转成有限数值；忽略 bool。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    if number.is_integer():
        return int(number)
    return number


def _to_dimension_score(value):
    """单维评分：转数值后 clamp 到 [1, 10]，整数优先。"""
    number = _to_finite_number(value)
    if number is None:
        return None
    number = max(1, min(10, number))
    if isinstance(number, float) and number.is_integer():
        return int(number)
    return number


def _to_index(value, upper_bound):
    """校验评分项 index：可转整数且在 1..len(stories) 内。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        index = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        index = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r"[+-]?\d+", text):
            return None
        index = int(text)
    else:
        return None
    if 1 <= index <= upper_bound:
        return index
    return None


def _normalize_score_items(scores, expected_count):
    """规范化 parse_score_json 返回项：索引合法去重、维度 clamp、重算 total。"""
    normalized = []
    seen = set()
    for raw in scores or []:
        if not isinstance(raw, dict):
            continue
        index = _to_index(raw.get("index"), expected_count)
        if index is None or index in seen:
            continue
        seen.add(index)
        item = dict(raw)
        item["index"] = index
        dims = {}
        for dim, aliases in _SCORE_DIMENSIONS:
            value = _to_dimension_score(raw.get(dim))
            if value is None:
                for alias in aliases:
                    value = _to_dimension_score(raw.get(alias))
                    if value is not None:
                        break
            if value is not None:
                dims[dim] = value
                item[dim] = value
            else:
                item[dim] = 0
        if len(dims) == len(_SCORE_DIMENSIONS):
            total = sum(dims.values())
        else:
            total = _to_finite_number(raw.get("total"))
            if total is None:
                total = 0
        item["total"] = total
        normalized.append(item)
    return normalized


def _score_prompt(stories):
    from applications.zhihu_story.prompts import SCORE_PROMPT
    parts = [SCORE_PROMPT]
    for index, item in enumerate(stories, 1):
        title = str(item["title"])
        question = title[:300] + ("（问题过长，后文未展示）" if len(title) > 300 else "")
        parts.append(f"\n--- 故事 {index}（问题：{question}）---\n{build_score_preview(item['story'])}\n")
    return "".join(parts)


def score_stories(stories_data):
    """按质量降序排列。网页模式默认只做本地评分，显式选择模型时才发送请求。"""
    from config.story import WEB_BATCH_SCORE_MODE
    from core.llm_route import current_route
    if not stories_data:
        return stories_data
    route = current_route()
    if route == "web" and str(WEB_BATCH_SCORE_MODE).strip().lower() != "llm":
        return _local_score_stories(stories_data)
    reply = _judge(_score_prompt(stories_data), len(stories_data), route, "score")
    if not reply:
        return stories_data
    try:
        scores = parse_score_json(strip_json_fences(reply), len(stories_data))
    except Exception as exc:
        log.error("评分结果解析失败（%s），保留原顺序", type(exc).__name__)
        return stories_data
    normalized_scores = _normalize_score_items(scores, len(stories_data))
    score_map = {s['index']: s for s in normalized_scores}

    for i, item in enumerate(stories_data):
        idx = i + 1
        if idx in score_map:
            s = score_map[idx]
            item['score'] = s.get('total', 0)
            item['score_detail'] = {
                '开头冲击力': s.get('hook', 0),
                '情节节奏': s.get('plot', s.get('pacing', 0)),
                '情感共鸣': s.get('emotion', s.get('character', 0)),
                '真实感': s.get('authenticity', s.get('language', 0)),
                '自然度(去AI味)': s.get('natural', 0),
                '结尾余味': s.get('ending', 0),
                '格式体验': s.get('format', s.get('texture', 0)),
            }
            item['score_comment'] = s.get('comment', '')

            detail = ' | '.join(f"{k}={v}" for k, v in item['score_detail'].items())
            log.info(f"  故事 {idx}「{item['title'][:30]}...」")
            log.info(f"    总分={item['score']} | {detail}")
            log.info(f"    点评：{item['score_comment']}")
        else:
            item['score'] = 0
            item['score_detail'] = {}
            item['score_comment'] = '评分缺失'

    # 按总分降序排列
    stories_data.sort(key=lambda x: x.get('score', 0), reverse=True)

    log.info("\n  排名：")
    for rank, item in enumerate(stories_data):
        log.info(f"  第{rank+1}名: [{item['score']}分] {item['title'][:40]}...")

    return stories_data
