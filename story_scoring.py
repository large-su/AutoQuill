# ============================================================
# story_scoring.py — 故事质量评分（由 llm_api.py 拆分，2026-08）
#
# 职责：用 LLM 对多篇故事做知乎读者视角评分（6 维），
#       附 KB 配置解析（评分用知识库模型）。
#
# 通道策略（与主链路「双头」一致）：
#   - API 模式（LLM_MODE=api）：走服务商 API（KB Key / 生成 Key，
#     401/403 自动回退重试一次）
#   - Web 模式（LLM_MODE=web）：走 DeepSeek 网页版（共享浏览器），
#     完全不依赖 API Key；网页版不可用（未登录/页面异常/前端改版）
#     时回退原结果，绝不阻断流程
#
# 架构位置：Layer 0 (Tools) — 被 workflows/base 调用。
# ============================================================

import json
import logging
import math
import re

from core.story_text import parse_score_json, strip_json_fences, extract_json_block
from llm_client import call_llm_non_streaming, resolve_kb_llm_config

log = logging.getLogger(__name__)


def _prepare_api_extra_body(model, extra_body, *, mode):
    """为 DeepSeek V4 的 API 调用补上防思考链饿死的默认预算参数（纯辅助）。

    - 仅当模型名含 deepseek-v4、且调用方未显式设置 thinking / reasoning_effort 时生效；
    - screen（问题池筛选）：thinking disabled，避免思考链吃光 max_tokens=2000 返回空串；
    - score（故事评分）：reasoning_effort="low"（max_tokens 下限由调用方同步抬升）；
    - 其它模型 / 用户显式覆盖：原样透传，零行为改变。
    """
    if "deepseek-v4" not in str(model or "").lower():
        return extra_body
    if extra_body is None:
        body = {}
    elif isinstance(extra_body, dict):
        body = dict(extra_body)
    else:
        return extra_body
    if "thinking" in body or "reasoning_effort" in body:
        return body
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
    """网页模式纯本地候选筛选排序（0 次网页模型调用）。

    结合热点雷达机会分、互动点赞、题型受众先验与同龄读者偏好排序，
    直接排除明显非故事清单/散文随笔题，替代高风险的多轮网页 LLM 筛选。
    """
    from core.detectors import order_prefer_large_audience, topic_type_multiplier
    _BAD_TITLE_RE = re.compile(
        r"求书单|书单推荐|写作教程|怎么写小说|如何写小说|写作变现|"
        r"家乡值得记录|平淡日常随笔|推荐几本|推书单"
    )

    def _safe_float(val, default=0.0):
        try:
            n = float(val)
            return n if math.isfinite(n) else default
        except (TypeError, ValueError):
            return default

    from core import topic_strategy
    recent_tracks = (topic_strategy.load_recent_published_tracks(12)
                     if topic_strategy.strategy_enabled() else [])
    scored = []
    for pos, cand in enumerate(candidates):
        title = str((cand or {}).get("title") or "").strip()
        if _BAD_TITLE_RE.search(title):
            continue
        ans = str((cand or {}).get("answer") or "").strip()
        opp = _safe_float(cand.get("opportunity_score"), 0.0)
        likes = _safe_float(cand.get("likes") or (cand.get("footer") or {}).get("likes"), 0.0)
        base = opp if opp > 0 else (math.log1p(max(0.0, likes)) * 12.0 + 30.0)
        if len(ans) >= 1200:
            base += 8.0
        elif len(ans) < 300:
            base -= 10.0
        mult = topic_type_multiplier(title)
        strat_m = _safe_float(cand.get("_strategy_multiplier"), 0.0)
        if strat_m > 0:
            mult *= strat_m
        elif topic_strategy.strategy_enabled():
            _tr, _tw, _cw, combined = topic_strategy.candidate_strategy_multiplier(
                title, recent_tracks=recent_tracks, answer=ans)
            mult *= combined
        if callable(topic_preference):
            try:
                pref = topic_preference(title)
                if pref is not None and math.isfinite(float(pref)):
                    mult *= float(pref)
            except Exception:
                pass
        scored.append((base * mult, -pos, cand))

    if not scored:
        # 全部命中保守排除时回退原顺序，避免空转重拉
        kept = order_prefer_large_audience(list(candidates), title_key="title")
    else:
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        kept = order_prefer_large_audience([item[2] for item in scored], title_key="title")

    top_title = str((kept[0] or {}).get("title") or "")[:30] if kept else ""
    top_track = (
        (kept[0] or {}).get("track") or topic_strategy.classify_track(top_title)
        if kept else ""
    )
    log.info("问题池筛选（Web 模式纯本地排序，0 次模型调用）：保留 %d/%d 题，首选「%s」[%s]",
             len(kept), len(candidates), top_title, top_track or "其他故事")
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
    from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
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


def screen_question_pool(candidates, keep_best_only=False, *, topic_preference=None):
    """大模型筛选「问题+回答」候选池（硬性规则过滤后调用）。

    candidates: [{index, title, answer}]
    用 QUESTION_SCREEN_PROMPT 一次判定：排除不适合写故事/小说的，
    并按故事潜力排序。返回过滤后的候选列表（保序：合适的在前，
    best 置顶）；LLM 不可用/失败时原样返回（不阻断流程）。

    topic_preference: 可选 callback(title) -> 数值或 None。仅在模型评分
        与当前第一名相差不超过 1 分时用于打破近似平局，不增加模型调用。

    通道：API 模式走服务商 API；Web 模式走网页版大模型（同一结果）。
    """
    from applications.zhihu_story.prompts import QUESTION_SCREEN_PROMPT
    from core.llm_route import current_route
    route = current_route()

    if not candidates:
        return []

    # v6.6 网页模式轻量化：默认走纯本地确定性精选（0 次网页大模型发送，
    # 避免写一篇故事前先消耗 1~6 次筛选请求并制造多余会话）。
    if route == "web":
        try:
            from config.story import WEB_TOPIC_SCREEN_MODE
        except Exception:
            WEB_TOPIC_SCREEN_MODE = "local"
        if str(WEB_TOPIC_SCREEN_MODE or "local").strip().lower() == "local":
            return _local_screen_candidates(
                candidates, keep_best_only=keep_best_only,
                topic_preference=topic_preference,
            )

    def _traffic_hint(candidate):
        """把雷达流量信号折成一行预览提示；不改动候选原字典。"""
        def _fmt_int(val):
            if isinstance(val, bool) or val is None:
                return None
            try:
                num = float(val)
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(num):
                return None
            return str(int(round(num)))

        def _fmt_score(val):
            if isinstance(val, bool) or val is None:
                return None
            try:
                num = float(val)
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(num):
                return None
            return f"{num:.1f}"

        bits = []
        has_radar = False
        for key in ("daily_pv", "opportunity_score"):
            if candidate.get(key) is not None:
                has_radar = True
                break
        if not has_radar:
            return ""
        daily_pv = _fmt_int(candidate.get("daily_pv"))
        if daily_pv is not None:
            bits.append(f"日增阅读 {daily_pv}")
        answers = _fmt_int(candidate.get("answers"))
        if answers is not None:
            bits.append(f"回答数 {answers}")
        score = _fmt_score(candidate.get("opportunity_score"))
        if score is not None:
            bits.append(f"机会分 {score}")
        if not bits:
            return ""
        return " [热度信号：" + " | ".join(bits) + "]"

    preview = []
    for position, c in enumerate(candidates, 1):
        if c.get("index") is None:
            c["index"] = position
        title = (c.get("title") or "")[:120]
        answer = (c.get("answer") or "")[:400]
        hint = _traffic_hint(c)
        preview.append(
            f"[{c.get('index')}] 问题：{title}\n回答摘要：{answer}{hint}")
    prompt = QUESTION_SCREEN_PROMPT + "\n\n--- 候选列表 ---\n" + "\n---\n".join(preview)

    if route == "api":
        api_key, base_url, model, extra_body = resolve_kb_llm_config()
        if not api_key:
            log.warning("问题池筛选跳过（无 API Key）")
            return candidates

        screen_extra = _prepare_api_extra_body(model, extra_body, mode="screen")
        try:
            reply, _elapsed, error = call_llm_non_streaming(
                prompt, max_tokens=max(2000, len(candidates) * 120 + 200),
                temperature=0.1, timeout=120,
                api_key=api_key, base_url=base_url, model=model,
                extra_body=screen_extra)
            if error:
                log.warning("问题池筛选请求失败：%s（沿用原候选）", error[:120])
                return candidates
        except Exception as exc:
            log.warning("问题池筛选异常：%s（沿用原候选）", exc)
            return candidates
    else:
        # Web 模式：用网页版大模型完成同一筛选（失败回退原候选）
        log.info("问题池筛选（Web 模式：网页版大模型）...")
        reply = _web_llm_generate(prompt, "问题池筛选")
        if not reply:
            log.warning("问题池筛选 Web 请求无结果（沿用原候选）")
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
        value = item.get("score", 0)
        try:
            score = float(value)
        except (TypeError, ValueError):
            return 0.0
        return score if math.isfinite(score) else 0.0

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


def score_stories(stories_data):
    """
    用 LLM 对多篇故事进行质量评分（知乎读者视角）。

    评分维度（6项，每项1-10分，满分60）：
    1. 开头冲击力（3秒生死线）
    2. 情节节奏（心跳图vs生产线）
    3. 情绪与人物（活人vs提线木偶）
    4. 语言人味（说人话vs播音腔）
    5. 结尾余味（留钩vs句号）
    6. 细节质感（毛坯房vs样板间）

    参数：
        stories_data: [{
            'index': 序号,
            'title': 问题标题,
            'story': 故事全文,
            'url': 问题链接,
            'md_path': .md 文件路径,
        }, ...]

    返回：
        按总分降序排列的列表，每个元素增加 'score' 和 'score_detail' 字段

    通道：API 模式走服务商 API（含 KB Key 401/403 回退生成 Key）；
    Web 模式走网页版大模型（不依赖 API Key），失败回退原顺序。
    """
    from core.llm_route import current_route

    if not stories_data:
        log.warning("评分跳过（无故事）")
        return stories_data

    is_web_mode = current_route() == "web"

    # v6.6 网页模式轻量化：默认用本地质量分排序（0 次额外网页发送）
    if is_web_mode:
        try:
            from config.story import WEB_BATCH_SCORE_MODE
        except Exception:
            WEB_BATCH_SCORE_MODE = "local"
        if str(WEB_BATCH_SCORE_MODE or "local").strip().lower() == "local":
            return _local_score_stories(stories_data)

    log.info(f"=" * 50)
    log.info(f"文章质量评分（共 {len(stories_data)} 篇）")
    log.info(f"=" * 50)

    # 构建评分 prompt
    from applications.zhihu_story.prompts import SCORE_PROMPT
    prompt = SCORE_PROMPT
    for i, item in enumerate(stories_data):
        story_preview = build_score_preview(item['story'])

        # 保留问题里的视角和结局要求；旧 50 字截断会漏掉靠后的约束。
        title = str(item['title'])
        question = title[:300] + ('（问题过长，后文未展示）' if len(title) > 300 else '')
        prompt += f"\n--- 故事 {i+1}（问题：{question}）---\n"
        prompt += story_preview
        prompt += "\n"

    reply = None
    error = None
    elapsed = 0.0

    if is_web_mode:
        # ---- Web 模式：网页版大模型，无 API Key 依赖 ----
        log.info("发送评分请求（Web 模式：网页版大模型）...")
        reply = _web_llm_generate(prompt, "评分")
        if not reply:
            log.warning("Web 评分无结果（可能 DeepSeek 网页版未登录/页面异常），"
                        "将按生成顺序择优发布")
            return stories_data
    else:
        # ---- API 模式：KB Key → 401/403 回退生成 Key ----
        api_key, base_url, _MODEL, extra_body = resolve_kb_llm_config()
        if not api_key:
            log.warning("评分跳过（无 API Key）")
            return stories_data

        from config import (KB_LLM_API_KEY as _kb_key,
                             LLM_API_KEY as _root_key,
                             LLM_API_BASE_URL as _root_url,
                             LLM_API_MODEL as _root_model,
                             LLM_API_EXTRA_BODY as _root_extra_body)

        def _auth_error(error):
            return bool(error and re.search(
                r"401|403|authentication|api ?key|invalid", error, re.I))

        try:
            log.info("发送评分请求...")
            score_extra = _prepare_api_extra_body(_MODEL, extra_body, mode="score")
            score_floor = (6000 if _deepseek_v4_default_budget(_MODEL, extra_body)
                           else 4000)
            score_max_tokens = max(score_floor, len(stories_data) * 350 + 500)
            reply, elapsed, error = call_llm_non_streaming(
                prompt, max_tokens=score_max_tokens,
                temperature=0.3, timeout=120,
                api_key=api_key, base_url=base_url, model=_MODEL,
                extra_body=score_extra)
            # 知识库评分 key 失效（无效/过期）时，自动回退故事生成 key 重试一次
            if _auth_error(error) and _kb_key and _kb_key != _root_key:
                log.warning("评分请求被拒（key 无效/过期）：%s", (error or "")[:120])
                log.warning("知识库服务商 key 无效，改用故事生成服务商 key 重试一次")
                root_extra = dict(_root_extra_body or {})
                root_extra_prepared = _prepare_api_extra_body(
                    _root_model, root_extra, mode="score")
                root_floor = (6000 if _deepseek_v4_default_budget(
                    _root_model, root_extra) else 4000)
                root_max_tokens = max(root_floor,
                                      len(stories_data) * 350 + 500)
                reply, elapsed, error = call_llm_non_streaming(
                    prompt, max_tokens=root_max_tokens,
                    temperature=0.3, timeout=120,
                    api_key=_root_key, base_url=_root_url, model=_root_model,
                    extra_body=root_extra_prepared)
            if error:
                log.error("评分 API 失败：%s", error)
                log.error("提示：评分走服务商 API，请在 设置→生成通道 检查 API Key，"
                          "或检查 config/llm_providers.json 中对应服务商的 apiKey")
                return stories_data
        except Exception as exc:
            log.error(f"评分出错：{exc}")
            return stories_data

    log.info(f"评分完成（{'Web 模式' if is_web_mode else f'{elapsed:.1f}s'}）")

    try:
        scores = parse_score_json(strip_json_fences(reply), len(stories_data))
    except Exception as exc:
        log.error(f"评分结果解析失败：{exc}")
        log.error(f"  原始回复（前 500 字）：{reply[:500]}")
        log.error(f"  原始回复（后 300 字）：{reply[-300:]}")
        return stories_data

    # 将评分合并到 stories_data（先做健壮化规范化，防坏索引/字符串总分）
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

    log.info(f"\n  排名：")
    for rank, item in enumerate(stories_data):
        log.info(f"  第{rank+1}名: [{item['score']}分] {item['title'][:40]}...")

    return stories_data
