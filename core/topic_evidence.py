"""选题实证和评分。输入已采集的题目与回答，输出证据、分数和入选理由。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import datetime
import math
import re
import statistics

from core.zhihu_links import extract_answer_id
from core.topic_radar import nonnegative_float, positive_float

_DEFAULT_FALLBACK_NEW_ANSWERS = 4.0
_MIN_FALLBACK_NEW_ANSWERS = 2.0


_DATE_YMD_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日)?(?:\s+(\d{1,2}):(\d{2}))?"
)
_DATE_MD_RE = re.compile(
    r"(?<!\d)(\d{1,2})[-/月](\d{1,2})(?:日)?(?:\s+(\d{1,2}):(\d{2}))?"
)
_REL_MIN_RE = re.compile(r"(\d+)\s*分钟前")
_REL_HOUR_RE = re.compile(r"(\d+)\s*小时前")
_REL_DAY_RE = re.compile(r"(\d+)\s*天前")
_REL_WEEK_RE = re.compile(r"(\d+)\s*周前")
_REL_MONTH_RE = re.compile(r"(\d+)\s*个?月前")
_REL_YEAR_RE = re.compile(r"(\d+)\s*年前")
_TITLE_GOSSIP_RE = re.compile(r"真的出轨了吗|怎么看待.{0,12}(?:出轨|离婚|塌房|回应)")
_TITLE_QUOTE_RE = re.compile(r"有哪些.{0,16}(?:句子|文案|语录|摘抄)")
_TITLE_SHORT_EVAL_RE = re.compile(r"^(?:如何|怎么|怎样)(?:理性|客观|正确|看待并)?评价[\u4e00-\u9fff]{2,6}[？?]?$")
_TITLE_AVOIDED_THEME_RE = re.compile(
    r"鬼故事|灵异|毛骨悚然|恐怖故事|闹鬼|撞鬼|规则怪谈|凶宅|鬼屋|冥婚|入殓师?|哭丧|哭灵|殡仪馆|捞尸|赶尸|扎纸"
)


def _normalized_topic_list(topics) -> list[str]:
    """清除标签中的空白和零宽字符，按页面顺序去重。"""
    values = [topics] if isinstance(topics, str) else (topics or ())
    tags = (re.sub(r"[\s\u200b-\u200d\ufeff]+", "", str(raw or "")) for raw in values)
    return list(dict.fromkeys(tag for tag in tags if tag))


def classify_question_topics(topics, title="") -> dict:
    """官方标签按整词判定。硬排除用户忌讳题材（鬼怪/灵异/丧葬）优先于故事标签。"""
    from core.detectors import check_avoided_theme

    from config import story
    normalized = _normalized_topic_list(topics)
    story_tags = set(_normalized_topic_list(story.TOPIC_STORY_TAGS))
    excluded_tags = set(_normalized_topic_list(story.TOPIC_EXCLUDED_TAGS))
    hard_excluded_tags = set(_normalized_topic_list(story.TOPIC_HARD_EXCLUDED_TAGS))
    matched_story = [tag for tag in normalized if tag in story_tags]
    matched_excluded = [tag for tag in normalized if tag in excluded_tags]
    matched_hard_excluded = [tag for tag in normalized if tag in hard_excluded_tags]
    clean_title = re.sub(r"[\s\u200b-\u200d\ufeff]+", "", str(title or ""))
    title_for_avoided = clean_title.replace("阴湿男鬼", "").replace("追妻火葬场", "")
    tier, reason = "broad", ""
    if matched_hard_excluded:
        tier, reason = "excluded", "avoided_theme_tag:" + matched_hard_excluded[0]
    elif clean_title and (_TITLE_AVOIDED_THEME_RE.search(title_for_avoided)
                          or check_avoided_theme(clean_title)["flagged"]):
        tier, reason = "excluded", "avoided_theme_title"
    elif matched_story:
        tier = "story"
    elif matched_excluded:
        tier, reason = "excluded", "excluded_tag:" + matched_excluded[0]
    elif not normalized:
        if _TITLE_GOSSIP_RE.search(clean_title):
            tier, reason = "excluded", "excluded_title:gossip"
        elif _TITLE_QUOTE_RE.search(clean_title):
            tier, reason = "excluded", "excluded_title:quote"
        elif _TITLE_SHORT_EVAL_RE.match(clean_title) and not re.search(r"故事|小说|爽文", clean_title):
            tier, reason = "excluded", "excluded_title:short_evaluation"
    return {
        "tier": tier, "reason": reason, "topics": normalized, "topics_missing": not normalized,
        "matched_story": matched_story,
        "matched_excluded": matched_hard_excluded + matched_excluded,
    }


def parse_publish_age_days(publish_time, *, now: datetime.datetime | None = None) -> float | None:
    """解析知乎回答发布时间文本，返回距今天数（float）；未知或编辑时间返回 None。

    - 若文本为「编辑于 …」，无法证明回答首次发布时间，保守返回 None（按成熟门槛校验）；
    - 若解析出明显晚于当前时间的未来日期（> 2 天），返回 None 而非 0；
    - 兼容带时区的 now（转为本地 naive 后做差，避免 TypeError）。
    """
    text = str(publish_time or "").strip()
    if not text or text.startswith("编辑于"):
        return None
    ref = now or datetime.datetime.now()
    if ref.tzinfo is not None:
        ref = ref.replace(tzinfo=None)
    if "刚刚" in text:
        return 0.0
    m = _REL_MIN_RE.search(text)
    if m:
        return round(int(m.group(1)) / 1440.0, 4)
    m = _REL_HOUR_RE.search(text)
    if m:
        return round(int(m.group(1)) / 24.0, 4)
    if "昨天" in text:
        return 1.0
    if "前天" in text:
        return 2.0
    m = _REL_DAY_RE.search(text)
    if m:
        return float(int(m.group(1)))
    m = _REL_WEEK_RE.search(text)
    if m:
        return float(int(m.group(1)) * 7)
    m = _REL_MONTH_RE.search(text)
    if m:
        return float(int(m.group(1)) * 30)
    m = _REL_YEAR_RE.search(text)
    if m:
        return float(int(m.group(1)) * 365)

    m = _DATE_YMD_RE.search(text)
    if m:
        try:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            hour = int(m.group(4)) if m.group(4) else 0
            minute = int(m.group(5)) if m.group(5) else 0
            dt = datetime.datetime(year, month, day, hour, minute)
            delta = (ref - dt).total_seconds() / 86400.0
            if delta < -2.0:
                return None
            return round(max(0.0, delta), 2)
        except ValueError:
            return None

    m = _DATE_MD_RE.search(text)
    if m:
        try:
            month, day = int(m.group(1)), int(m.group(2))
            hour = int(m.group(3)) if m.group(3) else 0
            minute = int(m.group(4)) if m.group(4) else 0
            dt = datetime.datetime(ref.year, month, day, hour, minute)
            if (dt - ref).total_seconds() > 2 * 86400:
                dt = datetime.datetime(ref.year - 1, month, day, hour, minute)
            delta = (ref - dt).total_seconds() / 86400.0
            if delta < -2.0:
                return None
            return round(max(0.0, delta), 2)
        except ValueError:
            return None

    return None


def age_aware_min_likes(base_min_likes: int, age_days: float | None) -> int:
    """按回答年龄计算统一互动门槛（取代随重试次数自动降标）。

    - 成熟回答（>30 天或未知年龄）：采用 base_min_likes（如 200）；
    - 近 7 天新回答：20% 门槛（下限 20，且绝不高于 base_min_likes）；
    - 近 30 天回答：50% 门槛（下限 50，且绝不高于 base_min_likes）。
    """
    try:
        base = max(0, int(base_min_likes))
    except (TypeError, ValueError):
        base = 0
    if base <= 0:
        return 0
    if age_days is None or age_days > 30.0:
        return base
    if age_days <= 7.0:
        return min(base, max(20, int(round(base * 0.20))))
    return min(base, max(50, int(round(base * 0.50))))


def daily_new_answers(q) -> float | None:
    """读取与主流量窗口成对匹配的日新增回答数。

    关键契约：一旦字典显式包含 `daily_new_answers` 键，其值为 None 即代表
    该窗口缺失竞争数据，绝不回退读取未经归一化的跨窗口 `new_answer_num`。
    """
    if not isinstance(q, dict):
        return None
    if "daily_new_answers" in q:
        return nonnegative_float(q.get("daily_new_answers"))
    return nonnegative_float(q.get("new_answer_num"))


def pool_median_new_answers(candidates, default: float = _DEFAULT_FALLBACK_NEW_ANSWERS,
                            min_floor: float = _MIN_FALLBACK_NEW_ANSWERS) -> float:
    """统计候选池已知日增回答数的中位数，并施加正数下限（绝不把未知竞争填成 0）。"""
    vals = []
    for item in candidates or ():
        q = item.get("q") if isinstance(item, dict) and isinstance(item.get("q"), dict) else item
        num = daily_new_answers(q)
        if num is not None:
            vals.append(num)
    if not vals:
        return max(float(min_floor), float(default))
    return max(float(min_floor), float(statistics.median(vals)))


def compute_opportunity_s(daily_pv, daily_new_answers, *,
                          fallback_new_answers: float = _DEFAULT_FALLBACK_NEW_ANSWERS) -> float | None:
    """第一性原理机会排序基准公式：S = daily_pv / sqrt(1 + effective_new_answers)。

    - 无真实日新增浏览量时返回 None（绝不用累计关注量伪造日增浏览）；
    - daily_new_answers 缺失时使用保守默认值（池中位数或 4.0），绝不把未知竞争当 0。
    """
    pv = positive_float(daily_pv)
    if pv is None:
        return None
    na = nonnegative_float(daily_new_answers)
    eff = na if na is not None else max(0.0, float(fallback_new_answers))
    return round(pv / math.sqrt(1.0 + eff), 2)


def compute_explore_score(likes, age_days: float | None,
                          verified_story_count: int = 1) -> float:
    """无实时 PV 的探索候选内部排序分（仅在探索候选之间比较，不与 S 混比）。"""
    base = nonnegative_float(likes)
    if base is None:
        base = 0.0
    if age_days is not None and math.isfinite(age_days) and age_days >= 0:
        score = base / math.sqrt(1.0 + age_days / 30.0)
    else:
        score = base * 0.5
    if int(verified_story_count or 1) >= 2:
        score *= 1.15
    return round(score, 2)


def freshness_opportunity_multiplier(q: dict, verification: dict) -> float:
    """按最新合格回答衡量近期机会，未知发布时间保持中性。"""
    newest_age = nonnegative_float(verification.get("newest_answer_age_days"))
    if newest_age is None:
        return 1.0
    total_answers = nonnegative_float(q.get("answers"))
    daily_pv = positive_float(q.get("daily_pv"))
    mult = 1.0
    if newest_age <= 30:
        mult *= 1.25
    elif newest_age <= 90:
        mult *= 1.08
    elif newest_age > 365 and total_answers is not None and total_answers >= 2000:
        mult *= 0.40
    elif (newest_age > 180 and total_answers is not None
          and (total_answers >= 1000 or (daily_pv is None and total_answers >= 500))):
        mult *= 0.55
    elif newest_age > 365 and daily_pv is None:
        mult *= 0.70
    return round(max(0.35, min(1.35, mult)), 3)


def _norm_for_ngram(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", str(text or "").lower())


def _ngrams(text: str, n: int = 3) -> set[str]:
    norm = _norm_for_ngram(text)
    if not norm:
        return set()
    k = min(max(1, int(n)), len(norm))
    return {norm[i:i + k] for i in range(len(norm) - k + 1)}


def _jaccard(left, right):
    if not left or not right:
        return 0.0
    common = len(left & right)
    return round(common / (len(left) + len(right) - common), 4)


def char_ngram_similarity(text_a: str, text_b: str, n: int = 3) -> float:
    """本地字符 n-gram Jaccard 相似度（0.0–1.0）。"""
    return _jaccard(_ngrams(text_a, n=n), _ngrams(text_b, n=n))


def candidate_fingerprint(title: str, answer: str = "") -> str:
    head = re.sub(r"\s+", " ", str(answer or "").strip())[:200]
    return f"{str(title or '').strip()} {head}".strip()


def corpus_similarity(corpus):
    """同一次选题只转换一次历史指纹。"""
    references = [_ngrams(text) for text in (corpus or ()) if text]

    def score(text):
        tokens = _ngrams(text)
        return max((_jaccard(tokens, other) for other in references), default=0.0)
    return score


def max_similarity_against_corpus(text: str, corpus) -> float:
    return corpus_similarity(corpus)(text)


def dom_pre_rank_score(q: dict) -> float:
    """创作中心推荐页内部预排分（仅用于同源内挑哪些卡先开页，不与实时 PV 混算）。"""
    main = nonnegative_float(q.get("likes"))
    if main is None:
        main = nonnegative_float(q.get("followers")) or 0.0
    sec = nonnegative_float(q.get("comments"))
    if sec is None:
        sec = nonnegative_float(q.get("answers")) or 0.0
    score = main * (sec + 1.0)
    if q.get("is_hot"):
        score *= 2.0
    return score


@dataclass(frozen=True)
class _AnswerPolicy:
    min_length: int
    min_ref: int
    min_likes: int
    check_likes: bool
    keep_unknown: bool
    check_story: bool
    now: datetime.datetime | None

    def inspect(self, answer, tags):
        """依次检查禁忌、有效长度、年龄对应赞数与叙事性。返回合格记录或拒绝原因。"""
        from core.detectors import check_avoided_theme
        from core.topic_radar import is_narrative_story_reference
        text = str(answer.get("answer") or "").strip()
        footer = answer.get("footer") if isinstance(answer.get("footer"), dict) else {}
        paid = answer.get("is_paid_yanxuan") is True
        preview = paid and answer.get("expand_state") == "paid_preview"
        disclaimer = answer.get("has_fiction_disclaimer") is True
        limit = min(self.min_length, 300) if preview else self.min_length
        avoided = check_avoided_theme(text)
        if avoided["flagged"]:
            return None, "avoided", "avoided_theme_answer:" + ",".join(avoided["categories"])
        if len(text) < limit:
            return None, "short", f"too_short:<{limit}"

        likes = footer.get("likes")
        age = parse_publish_age_days(footer.get("publish_time"), now=self.now)
        required = age_aware_min_likes(self.min_likes, age)
        if preview or (self.check_likes and not (likes is None and self.keep_unknown)):
            value = nonnegative_float(likes)
            if value is None:
                return None, "likes", "low_likes:" + ("likes_unknown" if likes is None else "likes_invalid")
            if value < required:
                return None, "likes", f"low_likes:likes:{int(value)}<{required}"

        if preview or self.check_story:
            ref_limit = self.min_ref
            if preview:
                ref_limit = min(ref_limit, 300)
            elif not paid and (tags["tier"] == "story" or disclaimer):
                ref_limit = min(ref_limit, 800)
            accepted, reason = is_narrative_story_reference(text, min_chars=ref_limit)
            if not accepted:
                return None, "narrative", f"not_story:{reason or 'rejected'}"
        return {
            **tags, "answer": text, "footer": footer, "likes": likes, "age_days": age,
            "required_likes": required, "answer_rank": compute_explore_score(likes, age, verified_story_count=1),
            "is_paid_yanxuan": paid, "has_fiction_disclaimer": disclaimer,
            "expand_state": str(answer.get("expand_state") or "unknown"),
        }, None, None


def _rank_answer(answer):
    return answer["answer_rank"], nonnegative_float(answer["likes"]) or 0.0, len(answer["answer"])


def _distinct_answers(answers):
    """相同回答 ID 或正文归入同组。桥接两组的第三条记录也不能被当成独立证据。"""
    parent = list(range(len(answers)))
    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen = {}
    for index, item in enumerate(answers):
        aid = extract_answer_id(str(item["footer"].get("answer_url") or ""))
        keys = [("text", re.sub(r"\s+", "", item["answer"]))]
        if aid:
            keys.append(("id", aid))
        for key in keys:
            parent[root(index)] = root(seen.setdefault(key, index))
    groups = {}
    for index, item in enumerate(answers):
        group = root(index)
        if group not in groups or _rank_answer(item) > _rank_answer(groups[group]):
            groups[group] = item
    return sorted(groups.values(), key=_rank_answer, reverse=True)


def _answer_evidence(qualified, tags, inspected):
    best = qualified[0]
    ages = [item["age_days"] for item in qualified if item["age_days"] is not None]
    newest = min(ages, default=None)
    recent = sum(age <= 30 for age in ages)
    return {
        **tags, "verified_story_count": len(qualified), "inspected_count": inspected,
        "has_recent_story": newest is not None and newest <= 60, "newest_answer_age_days": newest,
        "recent_30d_story_count": recent, "has_recent_30d_story": recent > 0,
        "best_answer_likes": best["likes"], "best_answer_age_days": best["age_days"],
        "author_url": best["footer"].get("author_url") or "", "author_name": best["footer"].get("author_name") or "",
        **{key: best[key] for key in ("required_likes", "is_paid_yanxuan", "has_fiction_disclaimer", "expand_state")},
    }


def verify_question_answers(question: dict, raw_answers: list[dict], *,
                            min_answer_length: int = 100,
                            min_ref_chars: int = 1200,
                            min_likes: int = 200,
                            likes_gate_enabled: bool = True,
                            unknown_likes_policy: str = "drop",
                            story_filter_enabled: bool = True,
                            require_story_tag: bool = False,
                            allow_verified_broad: bool | None = None,
                            topics=None,
                            now: datetime.datetime | None = None) -> dict:
    """标签决定准入，独立回答提供故事证据。计数包括同一回答的不同展示版本。"""
    question = question if isinstance(question, dict) else {}
    info = classify_question_topics(question.get("topics") if topics is None else topics,
                                    title=question.get("title") or "")
    tier = info["tier"]
    tags = dict(topic_tier=tier, tier=tier, topics=info["topics"], topics_missing=info["topics_missing"])
    needs_arena = tier == "broad" and (require_story_tag or not story_filter_enabled)
    reason = ""
    if tier == "excluded":
        reason = info["reason"] or "excluded_tag"
    elif needs_arena and require_story_tag and allow_verified_broad is not True:
        reason = "missing_story_tag" if info["topics_missing"] else "broad_tag:" + info["topics"][0]

    answers = [] if reason else [a for a in raw_answers or () if isinstance(a, dict)]
    if not answers:
        return dict(**tags, verified=False, reject_reason=reason or "no_visible_answers",
                    likes_rejected=0, narrative_rejected=0, short_rejected=0, inspected_count=0)
    policy = _AnswerPolicy(max(1, int(min_answer_length)), max(1, int(min_ref_chars)),
                           min_likes, likes_gate_enabled, str(unknown_likes_policy).lower() == "keep",
                           story_filter_enabled, now)
    passed, rejected, reasons = [], Counter(), {}
    for answer in answers:
        item, code, detail = policy.inspect(answer, tags)
        if item:
            passed.append(item)
        else:
            rejected[code] += 1
            reasons[code] = detail
    counts = dict(likes_rejected=rejected["likes"], narrative_rejected=rejected["narrative"] + rejected["avoided"],
                  short_rejected=rejected["short"])
    qualified = _distinct_answers(passed)
    has_proof = len(qualified) >= 2 or any(
        a["is_paid_yanxuan"] or a["has_fiction_disclaimer"] for a in qualified)
    missing = needs_arena and (not story_filter_enabled or not has_proof)
    if missing or not qualified:
        if missing:
            reasons["arena"] = "broad_no_story_arena:" + (info["topics"] or ["missing"])[0]
        reason = next(reasons[k] for k in ("avoided", "arena", "narrative", "likes", "short") if k in reasons)
        return dict(**tags, **counts, verified=False, reject_reason=reason, inspected_count=len(answers))
    return dict(**tags, **counts, verified=True, reject_reason="", qualified_answers=qualified,
                answer=qualified[0]["answer"], footer=qualified[0]["footer"],
                verification=_answer_evidence(qualified, tags, len(answers)))
