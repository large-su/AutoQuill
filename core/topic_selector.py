# ============================================================
# core/topic_selector.py — 选题决策引擎（v6.8.0）
#
# 将原 8 层标题黑白名单 / 赛道权重 / 多重冷却 / 双重终选收束为
# 三个正交原语（纯本地计算，0 额外 Web LLM 发送，0 模型 API 调用）：
#
#   1. recall()  多源召回（热题雷达 + 创作中心推荐页 + 故事作者反向召回）
#                排除已答/草稿/不可答、显式微题与冷却中的问题
#   2. verify()  回答实证（检查同一问题页前几条可见回答是否为真实高互动故事，
#                泛标签可由盐选、虚构声明或多条合格叙事回答佐证）
#   3. select()  全局近重复过滤 → 实时流量与合格回答新鲜度排序 → 探索配额
#                + 决策遥测（topic_decisions.jsonl）
# ============================================================

from __future__ import annotations

import datetime
import json
import logging
import math
import pathlib
import re
import statistics
import threading
import time

from core import paths

log = logging.getLogger(__name__)

_DEFAULT_FALLBACK_NEW_ANSWERS = 4.0
_MIN_FALLBACK_NEW_ANSWERS = 2.0
_MAX_STORY_AUTHORS = 25
_AUTHOR_MIN_DISCOVER_LIKES = 500
_MAX_DECISION_LOG_LINES = 500
_REJECT_LOCK = threading.Lock()
_REJECT_RETENTION = 7 * 86400
_HARD_REASONS = ("excluded_tag", "excluded_title", "avoided_theme", "unanswerable")
_SOFT_REASONS = ("too_short", "not_story", "broad_tag", "broad_no_story_arena",
                 "missing_story_tag", "low_likes", "no_visible_answers")

_PEOPLE_URL_RE = re.compile(
    r"^(https?://(?:www\.)?zhihu\.com/people/[^/?#]+)",
    re.I,
)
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

_DEFAULT_TOPIC_STORY_TAGS = (
    "故事", "短篇故事", "原创故事", "知乎故事", "盐选故事", "知乎盐选", "睡前故事",
    "情感故事", "职场故事", "悬疑故事",
    "脑洞故事", "治愈故事", "科幻故事", "小说", "短篇小说", "网络小说", "小说创作", "言情",
    "言情小说", "古言", "现言", "幻言", "古代言情", "现代言情", "奇幻小说", "推理小说", "悬疑小说", "同人",
    "爽文", "甜文", "甜宠文", "虐文", "沙雕文", "沙雕小说", "脑洞文", "现言脑洞", "古言脑洞",
    "大女主", "大女主文", "追妻火葬场", "先婚后爱", "破镜重圆", "双男主", "双男主文",
    "替身", "白月光", "宫斗", "宫斗文", "宅斗", "宅斗文", "重生", "重生文", "穿越", "系统文", "修仙",
    "脑洞", "逆袭", "打脸", "复仇", "大快人心", "逆风翻盘", "权谋", "古风",
)
_DEFAULT_TOPIC_HARD_EXCLUDED_TAGS = (
    "恐怖故事", "鬼故事", "灵异故事", "民俗故事", "规则怪谈", "都市传说", "志怪",
    "恐怖", "灵异", "鬼怪", "惊悚", "丧葬", "殡仪", "冥婚",
)
_DEFAULT_TOPIC_EXCLUDED_TAGS = (
    "娱乐圈", "明星", "演员", "歌手", "网红", "综艺", "电影", "电视剧", "动漫", "八卦",
    "绯闻", "娱乐", "影视", "影视演员", "社会新闻", "时政", "国际政治", "财经", "股票", "基金",
    "房地产", "数码", "手机", "电脑", "编程", "程序员", "人工智能", "游戏", "游戏攻略", "体育",
    "足球", "篮球", "医学", "法律", "教育", "高考", "考研", "句子", "文案", "摘抄", "语录",
    "壁纸", "头像", "表情包", "购物", "测评", "美食", "旅游", "历史人物",
)


def clear_caches():
    """清空进程级召回缓存（兼容接口）。"""
    return None


def _story_cfg(name, default):
    try:
        from config import story as story_config
        return getattr(story_config, name, default)
    except Exception:
        return default


def _normalized_topic_list(topics) -> list[str]:
    """清除标签中的空白和零宽字符，按页面顺序去重。"""
    values = [topics] if isinstance(topics, str) else (topics or ())
    tags = (re.sub(r"[\s\u200b-\u200d\ufeff]+", "", str(raw or "")) for raw in values)
    return list(dict.fromkeys(tag for tag in tags if tag))


def classify_question_topics(topics, title="") -> dict:
    """官方标签按整词判定。硬排除用户忌讳题材（鬼怪/灵异/丧葬）优先于故事标签。"""
    from core.detectors import check_avoided_theme

    normalized = _normalized_topic_list(topics)
    story_tags = set(_normalized_topic_list(_story_cfg("TOPIC_STORY_TAGS", _DEFAULT_TOPIC_STORY_TAGS)))
    excluded_tags = set(_normalized_topic_list(_story_cfg("TOPIC_EXCLUDED_TAGS", _DEFAULT_TOPIC_EXCLUDED_TAGS)))
    hard_excluded_tags = set(_normalized_topic_list(
        _story_cfg("TOPIC_HARD_EXCLUDED_TAGS", _DEFAULT_TOPIC_HARD_EXCLUDED_TAGS)
    ))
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


def _state_file(filename: str) -> pathlib.Path:
    return pathlib.Path(paths.data("data", "state", filename))


def _decisions_path() -> pathlib.Path:
    return _state_file("topic_decisions.jsonl")


def _reject_cooldown_path() -> pathlib.Path:
    # 与决策日志共享同一个可重定向的状态目录。
    return _decisions_path().with_name("topic_reject_cooldown.json")


def _authors_path() -> pathlib.Path:
    return _state_file("story_authors.json")


def _author_cache_path() -> pathlib.Path:
    return _state_file("author_topic_cache.json")


def _canonical_qid(value) -> str:
    from core.topic_radar import canonical_qid
    return canonical_qid(value)


def _normalize_people_answers_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/people/"):
        raw = "https://www.zhihu.com" + raw
    m = _PEOPLE_URL_RE.match(raw)
    if not m:
        return ""
    return m.group(1).rstrip("/") + "/answers"


# ============================================================
# 纯函数指标：发布年龄 / 年龄感知赞门槛 / 机会分 / 探索分 / 相似度
# ============================================================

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


def _valid_nonneg_float(val) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return num


def _valid_pos_float(val) -> float | None:
    num = _valid_nonneg_float(val)
    return num if (num is not None and num > 0) else None


def _extract_daily_new_answers(q) -> float | None:
    """读取与主流量窗口成对匹配的日新增回答数。

    关键契约：一旦字典显式包含 `daily_new_answers` 键，其值为 None 即代表
    该窗口缺失竞争数据，绝不回退读取未经归一化的跨窗口 `new_answer_num`。
    """
    if not isinstance(q, dict):
        return None
    if "daily_new_answers" in q:
        return _valid_nonneg_float(q.get("daily_new_answers"))
    return _valid_nonneg_float(q.get("new_answer_num"))


def pool_median_new_answers(candidates, default: float = _DEFAULT_FALLBACK_NEW_ANSWERS,
                            min_floor: float = _MIN_FALLBACK_NEW_ANSWERS) -> float:
    """统计候选池已知日增回答数的中位数，并施加正数下限（绝不把未知竞争填成 0）。"""
    vals = []
    for item in candidates or ():
        q = item.get("q") if isinstance(item, dict) and isinstance(item.get("q"), dict) else item
        num = _extract_daily_new_answers(q)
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
    pv = _valid_pos_float(daily_pv)
    if pv is None:
        return None
    na = _valid_nonneg_float(daily_new_answers)
    eff = na if na is not None else max(0.0, float(fallback_new_answers))
    return round(pv / math.sqrt(1.0 + eff), 2)


def compute_explore_score(likes, age_days: float | None,
                          verified_story_count: int = 1) -> float:
    """无实时 PV 的探索候选内部排序分（仅在探索候选之间比较，不与 S 混比）。"""
    base = _valid_nonneg_float(likes)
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
    newest_age = _valid_nonneg_float(verification.get("newest_answer_age_days"))
    if newest_age is None:
        return 1.0
    total_answers = _valid_nonneg_float(q.get("answers"))
    daily_pv = _valid_pos_float(q.get("daily_pv"))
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


def char_ngram_similarity(text_a: str, text_b: str, n: int = 3) -> float:
    """本地字符 n-gram Jaccard 相似度（0.0–1.0），无外部依赖。"""
    sa = _ngrams(text_a, n=n)
    sb = _ngrams(text_b, n=n)
    if not sa or not sb:
        return 0.0
    return round(len(sa & sb) / len(sa | sb), 4)


def candidate_fingerprint(title: str, answer: str = "") -> str:
    head = re.sub(r"\s+", " ", str(answer or "").strip())[:200]
    return f"{str(title or '').strip()} {head}".strip()


def max_similarity_against_corpus(text: str, corpus) -> float:
    if not text or not corpus:
        return 0.0
    best = 0.0
    for other in corpus:
        if not other:
            continue
        sim = char_ngram_similarity(text, str(other))
        if sim > best:
            best = sim
    return best


# ============================================================
# 故事作者反向召回池（自举采集 + 低频 6 小时磁盘缓存）
# ============================================================

def _load_json_dict(path: pathlib.Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json_dict(path: pathlib.Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        log.debug("写入状态文件失败 %s（忽略）", path, exc_info=True)


def _cooldown_time(now) -> float:
    if isinstance(now, datetime.datetime):
        return now.timestamp()
    return time.time() if now is None else float(now)


def _recent_rejections(path, now):
    # 软冷却到期后仍保留计数，直至验证成功或连续七天没有被拒。
    recent = {}
    for qid, entry in _load_json_dict(path).items():
        if not isinstance(entry, dict):
            continue
        ts = _valid_nonneg_float(entry.get("ts"))
        if ts is None or not 0 <= now - ts < _REJECT_RETENTION:
            continue
        recent[qid] = {
            "qid": qid, "ts": ts, "reason": str(entry.get("reason") or ""),
            "count": int(_valid_pos_float(entry.get("count")) or 1),
        }
    return recent


def record_rejected_candidates(candidate_logs, now=None) -> None:
    """按 QID 原子更新连续拒绝次数，验证成功即解除冷却。"""
    if not _story_cfg("TOPIC_REJECT_COOLDOWN_ENABLE", True):
        return
    with _REJECT_LOCK:
        ts = _cooldown_time(now)
        path = _reject_cooldown_path()
        recent = _recent_rejections(path, ts)
        for candidate in candidate_logs or ():
            qid = _canonical_qid(candidate.get("qid") or candidate.get("href"))
            if not qid:
                continue
            if candidate.get("verified"):
                recent.pop(qid, None)
                continue
            reason = str(candidate.get("reject_reason") or candidate.get("reason") or "")
            if not reason.startswith(_HARD_REASONS + _SOFT_REASONS):
                continue
            count = recent.get(qid, {}).get("count", 0) + 1
            recent[qid] = {"qid": qid, "ts": ts, "reason": reason, "count": count}
        if recent or path.exists():
            newest = sorted(recent, key=lambda key: recent[key]["ts"])[-500:]
            _save_json_dict(path, {key: recent[key] for key in newest})


def load_rejected_cooldown_qids(now=None) -> tuple[set[str], set[str]]:
    """硬拒绝冷却七天，软拒绝首次冷却十二小时，连续拒绝冷却三十六小时。"""
    hard, soft = set(), set()
    if not _story_cfg("TOPIC_REJECT_COOLDOWN_ENABLE", True):
        return hard, soft
    with _REJECT_LOCK:
        ts = _cooldown_time(now)
        recent = _recent_rejections(_reject_cooldown_path(), ts)
    for qid, entry in recent.items():
        if entry["reason"].startswith(_HARD_REASONS):
            hard.add(qid)
        elif entry["reason"].startswith(_SOFT_REASONS):
            ttl = (36 if entry["count"] >= 2 else 12) * 3600
            if ts - entry["ts"] < ttl:
                soft.add(qid)
    return hard, soft


def record_verified_story_author(author_url: str, author_name: str = "", likes: int | None = None) -> bool:
    """在 verify() 遇到高互动故事回答时，自动记录公开作者页作为低频反向召回种子。"""
    if not _story_cfg("TOPIC_AUTHOR_RECALL_ENABLE", True):
        return False
    norm_url = _normalize_people_answers_url(author_url)
    if not norm_url:
        return False
    min_likes = int(_story_cfg("TOPIC_AUTHOR_DISCOVER_MIN_LIKES", _AUTHOR_MIN_DISCOVER_LIKES) or _AUTHOR_MIN_DISCOVER_LIKES)
    likes_num = _valid_nonneg_float(likes)
    if likes_num is None or likes_num < min_likes:
        return False

    fp = _authors_path()
    data = _load_json_dict(fp)
    authors = data.get("authors")
    if not isinstance(authors, list):
        authors = []

    now_ts = int(time.time())
    found = None
    for row in authors:
        if isinstance(row, dict) and _normalize_people_answers_url(row.get("url") or "") == norm_url:
            found = row
            break
    if found is not None:
        found["best_likes"] = max(int(found.get("best_likes") or 0), int(likes_num))
        if author_name:
            found["name"] = str(author_name)[:40]
        found["seen_count"] = int(found.get("seen_count") or 1) + 1
        found["updated_at"] = now_ts
    else:
        authors.append({
            "url": norm_url,
            "name": str(author_name or "")[:40],
            "best_likes": int(likes_num),
            "seen_count": 1,
            "discovered_at": now_ts,
            "updated_at": now_ts,
            "last_scanned_at": 0,
        })

    authors.sort(
        key=lambda r: (int(r.get("best_likes") or 0), int(r.get("updated_at") or 0)),
        reverse=True,
    )
    data["authors"] = authors[:_MAX_STORY_AUTHORS]
    _save_json_dict(fp, data)
    return True


def load_author_seeds() -> list[dict]:
    """合并用户配置种子 + 自动发现的高赞故事作者，按最久未扫优先排列。"""
    seen: dict[str, dict] = {}
    for raw in _story_cfg("TOPIC_AUTHOR_SEEDS", ()) or ():
        norm = _normalize_people_answers_url(raw)
        if norm and norm not in seen:
            seen[norm] = {"url": norm, "name": "", "best_likes": 0, "last_scanned_at": 0}

    saved = _load_json_dict(_authors_path()).get("authors") or []
    if isinstance(saved, list):
        for row in saved:
            if not isinstance(row, dict):
                continue
            norm = _normalize_people_answers_url(row.get("url") or "")
            if not norm:
                continue
            if norm in seen:
                seen[norm]["last_scanned_at"] = max(
                    int(seen[norm].get("last_scanned_at") or 0),
                    int(row.get("last_scanned_at") or 0),
                )
                seen[norm]["best_likes"] = max(
                    int(seen[norm].get("best_likes") or 0),
                    int(row.get("best_likes") or 0),
                )
            else:
                seen[norm] = {
                    "url": norm,
                    "name": str(row.get("name") or ""),
                    "best_likes": int(row.get("best_likes") or 0),
                    "last_scanned_at": int(row.get("last_scanned_at") or 0),
                }

    seeds = list(seen.values())
    seeds.sort(key=lambda r: (int(r.get("last_scanned_at") or 0), -int(r.get("best_likes") or 0)))
    return seeds


def _mark_author_scanned(author_url: str, now_ts: int) -> None:
    norm = _normalize_people_answers_url(author_url)
    if not norm:
        return
    fp = _authors_path()
    data = _load_json_dict(fp)
    authors = data.get("authors")
    if not isinstance(authors, list):
        authors = []
    updated = False
    for row in authors:
        if isinstance(row, dict) and _normalize_people_answers_url(row.get("url") or "") == norm:
            row["last_scanned_at"] = now_ts
            updated = True
            break
    if not updated:
        authors.append({
            "url": norm,
            "name": "",
            "best_likes": 0,
            "seen_count": 1,
            "discovered_at": now_ts,
            "updated_at": now_ts,
            "last_scanned_at": now_ts,
        })
    data["authors"] = authors[:_MAX_STORY_AUTHORS]
    _save_json_dict(fp, data)


def fetch_author_pool_candidates(browser, avoid=None, *, force_refresh: bool = False) -> list[dict]:
    """从优质故事作者的回答页低频反向召回候选问题（默认 6 小时缓存）。"""
    if not _story_cfg("TOPIC_AUTHOR_RECALL_ENABLE", True):
        return []
    seeds = load_author_seeds()
    if not seeds:
        return []

    ttl = float(_story_cfg("TOPIC_AUTHOR_CACHE_TTL_SECONDS", 21600) or 21600)
    scan_limit = max(1, int(_story_cfg("TOPIC_AUTHOR_SCAN_PER_REFRESH", 2) or 2))
    now_ts = int(time.time())
    cache_fp = _author_cache_path()
    cache = _load_json_dict(cache_fp)
    cached_items = cache.get("items") if isinstance(cache.get("items"), list) else []
    updated_at = float(cache.get("updated_at") or 0.0)

    cache_is_fresh = updated_at > 0 and (now_ts - updated_at) < ttl
    if force_refresh or not cache_is_fresh:
        from applications.zhihu_story.browser_utils import normalize_question_url
        fresh_by_qid: dict[str, dict] = {}
        # 保留 7 天内未过期的旧缓存条目，按新扫描增量更新
        for old in cached_items:
            if not isinstance(old, dict):
                continue
            if now_ts - int(old.get("cached_at") or 0) > 7 * 86400:
                continue
            q_href_old = normalize_question_url(old.get("href") or "")
            if not q_href_old:
                continue
            qid = _canonical_qid(q_href_old)
            if qid:
                fresh_by_qid[qid] = old

        can_scan = (
            browser is not None
            and callable(getattr(browser, "get_author_answer_links", None))
            and hasattr(browser, "context")
            and callable(getattr(browser, "switch_page", None))
        )
        if can_scan:
            main_page = getattr(browser, "page", None)
            scanned_any = False
            for seed in seeds[:scan_limit]:
                author_url = seed["url"]
                tmp_page = None
                try:
                    tmp_page = browser.context.new_page()
                    browser.switch_page(tmp_page)
                    links = browser.get_author_answer_links(author_url)
                    if not isinstance(links, list):
                        links = []
                    for item in links:
                        if not isinstance(item, dict):
                            continue
                        # 严格要求链接显式包含 /question/<qid>，绝不把裸 /answer/<aid> 错认成问题 ID
                        q_href = (
                            normalize_question_url(item.get("question_href") or "")
                            or normalize_question_url(item.get("href") or "")
                        )
                        if not q_href:
                            continue
                        qid = _canonical_qid(q_href)
                        title = str(item.get("title") or "").strip()
                        if not qid or not title:
                            continue
                        likes = _valid_nonneg_float(item.get("likes"))
                        prev = fresh_by_qid.get(qid)
                        prev_likes = _valid_nonneg_float((prev or {}).get("author_likes")) or 0.0
                        if prev is None or (likes or 0.0) >= prev_likes:
                            fresh_by_qid[qid] = {
                                "qid": qid,
                                "title": title,
                                "href": q_href,
                                "source": "author_pool",
                                "author_likes": int(likes) if likes is not None else None,
                                "author_url": author_url,
                                "cached_at": now_ts,
                            }
                    _mark_author_scanned(author_url, now_ts)
                    scanned_any = True
                except Exception as exc:
                    try:
                        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
                        if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                            raise
                    except ImportError:
                        pass
                    log.debug("作者反向召回扫描失败 %s（跳过）：%s", author_url, exc)
                finally:
                    if tmp_page is not None:
                        try:
                            tmp_page.close()
                        except Exception:
                            pass
                    if main_page is not None:
                        try:
                            browser.switch_page(main_page)
                        except Exception:
                            pass
            if scanned_any or fresh_by_qid:
                cached_items = list(fresh_by_qid.values())
                cached_items.sort(
                    key=lambda r: (int(r.get("author_likes") or 0), int(r.get("cached_at") or 0)),
                    reverse=True,
                )
                # 即使本次扫描得到空列表，也更新时间戳遵守缓存 TTL，防止反复重扫作者页
                _save_json_dict(cache_fp, {"updated_at": now_ts, "items": cached_items[:200]})

    avoid_set = set(avoid or ())
    avoid_qids = {_canonical_qid(u) for u in avoid_set}
    avoid_qids.discard("")
    out = []
    for item in cached_items:
        if not isinstance(item, dict):
            continue
        qid = _canonical_qid(item.get("qid") or item.get("href"))
        href = item.get("href") or (f"https://www.zhihu.com/question/{qid}" if qid else "")
        if not qid or not href or href in avoid_set or qid in avoid_qids:
            continue
        out.append({
            "qid": qid,
            "title": str(item.get("title") or "").strip(),
            "href": href,
            "source": "author_pool",
            "author_likes": item.get("author_likes"),
            "author_url": item.get("author_url") or "",
            "is_hot": False,
        })
    out.sort(key=lambda r: float(r.get("author_likes") or 0.0), reverse=True)
    return out


# ============================================================
# 阶段 1：多源召回 recall() + 验证批分配 allocate_verify_batch()
# ============================================================

def _dom_pre_rank_score(q: dict) -> float:
    """创作中心推荐页内部预排分（仅用于同源内挑哪些卡先开页，不与实时 PV 混算）。"""
    main = _valid_nonneg_float(q.get("likes"))
    if main is None:
        main = _valid_nonneg_float(q.get("followers")) or 0.0
    sec = _valid_nonneg_float(q.get("comments"))
    if sec is None:
        sec = _valid_nonneg_float(q.get("answers")) or 0.0
    score = main * (sec + 1.0)
    if q.get("is_hot"):
        score *= 2.0
    return score


def _fetch_recommend_dom(browser, *, source_url=None, scan_recommend_fn=None) -> list[dict]:
    if callable(scan_recommend_fn):
        all_qs, _hot, _normal = scan_recommend_fn(browser, source_url)
        return list(all_qs or [])
    if browser is not None:
        browser.open_recommend_page(source_url)
        return list(browser.get_recommend_questions(max_cards=40) or [])
    return []


def is_candidate_excluded(qid: str, href: str, title: str, *,
                          excluded_qids: set[str],
                          excluded_hrefs: set[str],
                          micro_skip: bool = True) -> bool:
    """所有召回来源及滚动补池共用的唯一准入排除函数（3 条硬排除）。"""
    from core import topic_ledger, topic_radar

    norm_qid = _canonical_qid(qid or href)
    norm_href = f"https://www.zhihu.com/question/{norm_qid}" if norm_qid else str(href or "").strip()
    if not norm_qid or not str(title or "").strip():
        return True
    if norm_qid in excluded_qids or norm_href in excluded_hrefs or str(href or "").strip() in excluded_hrefs:
        return True
    if micro_skip and topic_radar.is_micro_story_title(title):
        return True
    try:
        if topic_ledger.is_published(norm_qid):
            return True
    except Exception:
        pass
    return False


def recall_candidates(browser, *, avoid=None, radar_enabled: bool = True,
                      include_recommend_dom: bool = True,
                      include_author_pool: bool = True,
                      source_url=None, scan_recommend_fn=None,
                      micro_skip: bool = True) -> dict:
    """多源召回并按 qid 去重合并。仅当没有其他候选时放回软冷却题。

    硬排除：
      1. avoid + 硬冷却 + 台账历史发布/草稿/不可答/撤销删除
      2. have_answer is True
      3. micro_skip=True 且命中显式短篇幅微题（如「用一句话写故事」「微小说」）
    """
    from core import topic_radar

    avoid_set = set(avoid or ())
    avoid_qids = {_canonical_qid(x) for x in avoid_set}
    avoid_qids.discard("")
    hard_cooled, soft_cooled = load_rejected_cooldown_qids()
    avoid_qids.update(hard_cooled)
    radar_answered_qids: set[str] = set()

    radar_raw = []
    dom_raw = []
    author_raw = []

    if radar_enabled:
        try:
            radar_raw = list(
                topic_radar.fetch_radar_candidates(
                    browser, avoid=avoid_set,
                    answered_qids_out=radar_answered_qids,
                ) or []
            )
            # 同步雷达标为 have_answer=True 的 QID 到全局排除集，防其他来源重进
            avoid_qids.update(radar_answered_qids)
        except Exception as exc:
            try:
                from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
                if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                    raise
            except ImportError:
                pass
            log.warning("  多源召回：热题雷达不可用（%s），继续其他来源", exc)

    if include_recommend_dom:
        try:
            dom_raw = _fetch_recommend_dom(
                browser, source_url=source_url,
                scan_recommend_fn=scan_recommend_fn,
            )
        except Exception as exc:
            try:
                from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
                if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                    raise
            except ImportError:
                pass
            if "登录态失效" in str(exc):
                raise
            log.warning("  多源召回：推荐页 DOM 不可用（%s），继续其他来源", exc)

    if include_author_pool:
        try:
            author_raw = fetch_author_pool_candidates(browser, avoid=avoid_set | avoid_qids)
        except Exception as exc:
            try:
                from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
                if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                    raise
            except ImportError:
                pass
            log.debug("  多源召回：作者反向召回不可用（%s），跳过", exc)

    merged: dict[str, dict] = {}
    source_counts = {"radar": 0, "recommend_dom": 0, "author_pool": 0}

    def _accept(item: dict, source_name: str):
        if not isinstance(item, dict):
            return
        href = str(item.get("href") or "").strip()
        qid = _canonical_qid(item.get("qid") or href)
        if item.get("have_answer") is True:
            if qid:
                avoid_qids.add(qid)
            return
        title = str(item.get("title") or "").strip()
        if is_candidate_excluded(
            qid, href, title,
            excluded_qids=avoid_qids,
            excluded_hrefs=avoid_set,
            micro_skip=micro_skip,
        ):
            return
        norm_href = f"https://www.zhihu.com/question/{qid}"

        source_counts[source_name] = source_counts.get(source_name, 0) + 1
        existing = merged.get(qid)
        if existing is None:
            entry = dict(item)
            entry["qid"] = qid
            entry["href"] = norm_href
            entry["title"] = title
            entry["source"] = source_name
            entry["recall_sources"] = [source_name]
            # 仅当外部字典根本没有 daily_new_answers 键时才兼容 new_answer_num；
            # 若已显式给出 daily_new_answers=None，绝不回填跨窗口旧字段。
            if "daily_new_answers" not in entry and "new_answer_num" in entry:
                entry["daily_new_answers"] = _valid_nonneg_float(entry.get("new_answer_num"))
            merged[qid] = entry
        else:
            if source_name not in existing["recall_sources"]:
                existing["recall_sources"].append(source_name)
            # 合并缺失字段，绝不丢掉实时 PV，也绝不跨窗口拼竞争值
            if existing.get("daily_pv") is None and item.get("daily_pv") is not None:
                for key in ("daily_pv", "new_pv", "radar_source", "opportunity_score", "radar_meta"):
                    if item.get(key) is not None:
                        existing[key] = item[key]
                if "daily_new_answers" in item:
                    existing["daily_new_answers"] = _valid_nonneg_float(item.get("daily_new_answers"))
                elif "new_answer_num" in item:
                    existing["daily_new_answers"] = _valid_nonneg_float(item.get("new_answer_num"))
                existing["source"] = source_name
            for key in ("followers", "answers", "likes", "comments", "author_likes", "author_url"):
                if existing.get(key) is None and item.get(key) is not None:
                    existing[key] = item[key]
            if item.get("is_hot"):
                existing["is_hot"] = True

    for q in radar_raw:
        _accept(q, "radar")
    for q in dom_raw:
        _accept(q, "recommend_dom")
    for q in author_raw:
        _accept(q, "author_pool")

    eligible = [q for qid, q in merged.items() if qid not in avoid_qids]
    all_items = [q for q in eligible if q["qid"] not in soft_cooled] or eligible
    med_new_answers = pool_median_new_answers(all_items)

    live = []
    explore = []
    for item in all_items:
        # 召回阶段一次定型机会分 S，传递到终选阶段不再因其他候选淘汰而漂移
        opp_s = compute_opportunity_s(
            item.get("daily_pv"),
            _extract_daily_new_answers(item),
            fallback_new_answers=med_new_answers,
        )
        if opp_s is not None:
            item["opportunity_s"] = opp_s
            item["_fallback_new_answers"] = med_new_answers
            item["score"] = opp_s
            live.append(item)
        else:
            item["opportunity_s"] = None
            if item.get("source") == "author_pool":
                pre = float(_valid_nonneg_float(item.get("author_likes")) or 0.0)
            else:
                pre = _dom_pre_rank_score(item)
            item["_source_rank"] = pre
            item["score"] = round(pre, 2)
            explore.append(item)

    live.sort(
        key=lambda q: (
            float(q.get("opportunity_s") or 0.0),
            float(q.get("daily_pv") or 0.0),
        ),
        reverse=True,
    )
    explore.sort(
        key=lambda q: (
            bool(q.get("is_hot")),
            float(q.get("_source_rank") or 0.0),
        ),
        reverse=True,
    )
    return {
        "live": live,
        "explore": explore,
        "counts": source_counts,
        "excluded_qids": set(avoid_qids),
        "soft_cooled_qids": soft_cooled,
        "pool_median_new_answers": med_new_answers,
    }


def allocate_verify_batch(recalled: dict, count: int = 5, *,
                          radar_slots: int | None = None,
                          explore_slots: int | None = None) -> list[dict]:
    """按预算（默认 3 实时流量 + 2 探索来源，不足互补）挑出本轮待开页验证的候选。"""
    count = max(0, int(count or 0))
    if count <= 0:
        return []
    live = list((recalled or {}).get("live") or [])
    explore = list((recalled or {}).get("explore") or [])
    if not live and not explore:
        return []

    if radar_slots is None:
        radar_slots = int(_story_cfg("TOPIC_VERIFY_RADAR_SLOTS", 3) or 3)
    if explore_slots is None:
        explore_slots = int(_story_cfg("TOPIC_VERIFY_EXPLORE_SLOTS", 2) or 2)

    # 探索池内按来源交错（author_pool 与 recommend_dom 交替），防止单一来源独占探索席位
    author_items = [q for q in explore if q.get("source") == "author_pool"]
    dom_items = [q for q in explore if q.get("source") != "author_pool"]
    interleaved_explore = []
    idx = 0
    while idx < len(author_items) or idx < len(dom_items):
        if idx < len(author_items):
            interleaved_explore.append(author_items[idx])
        if idx < len(dom_items):
            interleaved_explore.append(dom_items[idx])
        idx += 1

    take_live = min(len(live), max(0, min(count, radar_slots)))
    picked = list(live[:take_live])
    used_qids = {q.get("qid") for q in picked}

    rem_explore = [q for q in interleaved_explore if q.get("qid") not in used_qids]
    take_explore = min(len(rem_explore), max(0, min(count - len(picked), explore_slots)))
    picked.extend(rem_explore[:take_explore])
    used_qids.update(q.get("qid") for q in rem_explore[:take_explore])

    # 任一侧候选不足时，用另一侧剩余候选顺延补足预算
    if len(picked) < count:
        for q in live[take_live:]:
            if len(picked) >= count:
                break
            if q.get("qid") not in used_qids:
                picked.append(q)
                used_qids.add(q.get("qid"))
    if len(picked) < count:
        for q in rem_explore[take_explore:]:
            if len(picked) >= count:
                break
            if q.get("qid") not in used_qids:
                picked.append(q)
                used_qids.add(q.get("qid"))

    return picked[:count]


# ============================================================
# 阶段 2：回答实证 verify_question_answers()
# ============================================================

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
    """用问题页前几条可见回答实证「来这里的人是不是真看故事」。

    - 从通过长度、年龄感知赞门槛和叙事判定的回答里选取最佳参考素材。
    - 严格标签模式默认只放行故事题。显式开启泛标签实证时，要求合格回答中
      存在盐选、虚构声明或至少两条独立的叙事回答。
    """
    from core.detectors import check_avoided_theme
    from core.topic_radar import is_narrative_story_reference

    question = question if isinstance(question, dict) else {}
    tag_info = classify_question_topics(
        question.get("topics") if topics is None else topics,
        title=question.get("title") or "",
    )
    topic_meta = {
        "topic_tier": tag_info["tier"], "tier": tag_info["tier"],
        "topics": tag_info["topics"], "topics_missing": tag_info["topics_missing"],
    }
    needs_arena = tag_info["tier"] == "broad" and (require_story_tag or not story_filter_enabled)
    tag_reject_reason = ""
    if tag_info["tier"] == "excluded":
        tag_reject_reason = tag_info["reason"] or "excluded_tag"
    elif needs_arena and require_story_tag and allow_verified_broad is not True:
        if tag_info["topics_missing"]:
            tag_reject_reason = "missing_story_tag"
        else:
            tag_reject_reason = "broad_tag:" + tag_info["topics"][0]
    if tag_reject_reason:
        answers_list = []
    else:
        answers_list = [a for a in (raw_answers or []) if isinstance(a, dict)]
    if not answers_list:
        return {
            **topic_meta, "verified": False,
            "reject_reason": tag_reject_reason or "no_visible_answers",
            "likes_rejected": 0, "narrative_rejected": 0,
            "short_rejected": 0, "inspected_count": 0,
        }

    min_length = max(1, int(min_answer_length))
    min_ref = max(1, int(min_ref_chars))
    qualified = []
    avoided_reason = ""
    short_rejected = 0
    likes_rejected = 0
    narrative_rejected = 0
    last_narrative_reason = ""
    last_like_reason = ""
    last_short_limit = min_length

    for ans_item in answers_list:
        text = str(ans_item.get("answer") or "").strip()
        footer = ans_item.get("footer") if isinstance(ans_item.get("footer"), dict) else {}
        paid = ans_item.get("is_paid_yanxuan") is True
        paid_preview = paid and ans_item.get("expand_state") == "paid_preview"
        effective_min_length = min(min_length, 300) if paid_preview else min_length
        effective_min_ref = min(min_ref, 300) if paid_preview else min_ref
        if not paid and (tag_info["tier"] == "story" or ans_item.get("has_fiction_disclaimer") is True):
            effective_min_ref = min(min_ref, 800)
        avoided = check_avoided_theme(text)
        if avoided["flagged"]:
            avoided_reason = "avoided_theme_answer:" + ",".join(avoided["categories"])
            narrative_rejected += 1
            continue
        if len(text) < effective_min_length:
            short_rejected += 1
            last_short_limit = effective_min_length
            continue

        likes = footer.get("likes")
        age_days = parse_publish_age_days(footer.get("publish_time"), now=now)
        req_likes = age_aware_min_likes(min_likes, age_days)

        # 付费预览使用较短的参考文本，必须有已知点赞和叙事证据。
        keep_unknown = not paid_preview and str(unknown_likes_policy or "drop").lower() == "keep"
        if (paid_preview or likes_gate_enabled) and not (likes is None and keep_unknown):
            likes_val = _valid_nonneg_float(likes)
            if likes_val is None:
                likes_rejected += 1
                last_like_reason = "likes_unknown" if likes is None else "likes_invalid"
                continue
            if likes_val < req_likes:
                likes_rejected += 1
                last_like_reason = f"likes:{int(likes_val)}<{req_likes}"
                continue

        if paid_preview or story_filter_enabled:
            ok_story, reason = is_narrative_story_reference(text, min_chars=effective_min_ref)
            if not ok_story:
                narrative_rejected += 1
                last_narrative_reason = reason
                continue

        answer_id = re.search(r"/answer/(\d+)", str(footer.get("answer_url") or ""))
        ans_id = answer_id.group(1) if answer_id else ""
        text_fp = re.sub(r"\s+", "", text)
        ans_rank = compute_explore_score(likes, age_days, verified_story_count=1)
        qualified.append({
            **topic_meta,
            "answer": text,
            "footer": footer,
            "likes": likes,
            "age_days": age_days,
            "required_likes": req_likes,
            "answer_rank": ans_rank,
            "is_paid_yanxuan": paid,
            "has_fiction_disclaimer": ans_item.get("has_fiction_disclaimer") is True,
            "expand_state": str(ans_item.get("expand_state") or "unknown"),
            "_ans_id": ans_id,
            "_text_fp": text_fp,
        })

    # 与输入顺序无关的并查集去重：任意两条共享 answer_id 或正文指纹的合格回答归入同一独立回答组
    if len(qualified) > 1:
        parent = list(range(len(qualified)))

        def _find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def _union(a, b):
            ra, rb = _find(a), _find(b)
            if ra != rb:
                parent[rb] = ra

        by_id = {}
        by_fp = {}
        for idx, item in enumerate(qualified):
            aid = item.get("_ans_id") or ""
            tfp = item.get("_text_fp") or ""
            if aid:
                if aid in by_id:
                    _union(by_id[aid], idx)
                else:
                    by_id[aid] = idx
            if tfp:
                if tfp in by_fp:
                    _union(by_fp[tfp], idx)
                else:
                    by_fp[tfp] = idx

        groups = {}
        for idx, item in enumerate(qualified):
            root = _find(idx)
            prev = groups.get(root)
            if prev is None or (
                float(item["answer_rank"]),
                float(_valid_nonneg_float(item.get("likes")) or 0.0),
                len(item["answer"]),
            ) > (
                float(prev["answer_rank"]),
                float(_valid_nonneg_float(prev.get("likes")) or 0.0),
                len(prev["answer"]),
            ):
                groups[root] = item
        qualified = list(groups.values())
    for item in qualified:
        item.pop("_ans_id", None)
        item.pop("_text_fp", None)

    arena_missing = needs_arena and (
        not story_filter_enabled or (
            len(qualified) < 2 and not any(
                a["is_paid_yanxuan"] or a["has_fiction_disclaimer"] for a in qualified
            )
        )
    )
    if not qualified or arena_missing:
        if avoided_reason:
            reason = avoided_reason
        elif arena_missing:
            reason = "broad_no_story_arena:" + (tag_info["topics"] or ["missing"])[0]
        elif narrative_rejected > 0:
            reason = f"not_story:{last_narrative_reason or 'rejected'}"
        elif likes_rejected > 0:
            reason = f"low_likes:{last_like_reason or 'below_gate'}"
        else:
            reason = f"too_short:<{last_short_limit}"
        return {
            "verified": False,
            "reject_reason": reason,
            "likes_rejected": likes_rejected,
            "narrative_rejected": narrative_rejected,
            "short_rejected": short_rejected,
            "inspected_count": len(answers_list),
            **topic_meta,
        }

    # 选互动与新鲜度综合最佳的合格故事回答作为参考素材（无赞数据时按字数兜底）
    qualified.sort(
        key=lambda a: (
            float(a["answer_rank"]),
            float(_valid_nonneg_float(a.get("likes")) or 0.0),
            len(a["answer"]),
        ),
        reverse=True,
    )
    best_ans = qualified[0]
    ages = [a["age_days"] for a in qualified if a["age_days"] is not None]
    newest_age = min(ages, default=None)
    recent_30d = sum(age <= 30 for age in ages)
    return {
        "verified": True,
        "reject_reason": "",
        "answer": best_ans["answer"],
        "footer": best_ans["footer"],
        "likes_rejected": likes_rejected,
        "narrative_rejected": narrative_rejected,
        "short_rejected": short_rejected,
        "qualified_answers": qualified,
        **topic_meta,
        "verification": {
            "verified_story_count": len(qualified),
            "inspected_count": len(answers_list),
            "has_recent_story": newest_age is not None and newest_age <= 60,
            "newest_answer_age_days": newest_age,
            "recent_30d_story_count": recent_30d,
            "has_recent_30d_story": recent_30d > 0,
            "best_answer_likes": best_ans.get("likes"),
            "best_answer_age_days": best_ans.get("age_days"),
            "required_likes": best_ans.get("required_likes"),
            "author_url": (best_ans.get("footer") or {}).get("author_url") or "",
            "author_name": (best_ans.get("footer") or {}).get("author_name") or "",
            **topic_meta,
            "is_paid_yanxuan": best_ans.get("is_paid_yanxuan", False),
            "has_fiction_disclaimer": best_ans.get("has_fiction_disclaimer", False),
            "expand_state": best_ans.get("expand_state", "unknown"),
        },
    }


# ============================================================
# 阶段 3：统一机会排序 + 单一本地去重 + 透明探索配额 select()
# ============================================================

def select_best_verified(verified_items: list[dict], *,
                         recent_texts: list[str] | None = None,
                         batch_texts: list[str] | None = None,
                         decision_history: list[str] | None = None,
                         explore_every_n: int | None = None,
                         near_dup_threshold: float | None = None,
                         tie_band: float | None = None) -> tuple[dict | None, dict]:
    """唯一终选函数：按真实机会排序 + 单一 n-gram 去重 + 透明探索配额选出最佳 1 题。"""
    if not verified_items:
        return None, {"decision_mode": "empty", "verified_count": 0}

    if explore_every_n is None:
        explore_every_n = int(_story_cfg("TOPIC_EXPLORE_EVERY_N", 3) or 3)
    if near_dup_threshold is None:
        near_dup_threshold = float(_story_cfg("TOPIC_SIMILARITY_NEAR_DUP", 0.45) or 0.45)
    if tie_band is None:
        tie_band = float(_story_cfg("TOPIC_SIMILARITY_TIE_BAND", 0.20) or 0.20)

    corpus = [t for t in list(recent_texts or []) + list(batch_texts or []) if str(t or "").strip()]
    med_new = pool_median_new_answers(verified_items)

    radar_count = 0
    for idx, item in enumerate(verified_items):
        q = item.get("q") or {}
        ver = item.get("verification") or {}
        title = item.get("title") or q.get("title") or ""
        answer = item.get("answer") or ""
        footer = item.get("footer") or {}

        fp = candidate_fingerprint(title, answer)
        sim = max_similarity_against_corpus(fp, corpus)
        near_dup = sim >= near_dup_threshold

        # 优先复用召回阶段定型的 opportunity_s，防止因其他候选被淘汰引起排名反转
        precomputed_s = _valid_pos_float(q.get("opportunity_s"))
        if precomputed_s is not None:
            opp_s = precomputed_s
        else:
            fallback_na = _valid_nonneg_float(q.get("_fallback_new_answers"))
            opp_s = compute_opportunity_s(
                q.get("daily_pv"),
                _extract_daily_new_answers(q),
                fallback_new_answers=fallback_na if fallback_na is not None else med_new,
            )
        exp_s = compute_explore_score(
            ver.get("best_answer_likes") if ver.get("best_answer_likes") is not None else footer.get("likes"),
            ver.get("best_answer_age_days"),
            verified_story_count=int(ver.get("verified_story_count") or 1),
        )

        fresh_mult = freshness_opportunity_multiplier(q, ver)
        item["_selection"] = {
            "index": idx,
            "base_opportunity_s": opp_s,
            "freshness_multiplier": fresh_mult,
            "opportunity_s": round(opp_s * fresh_mult, 2) if opp_s is not None else None,
            "explore_score": round(exp_s * fresh_mult, 2),
            "similarity": sim,
            "near_duplicate": near_dup,
            "fingerprint": fp,
            "topic_tier": (ver.get("topic_tier") or ver.get("tier") or item.get("topic_tier")
                           or item.get("tier") or q.get("topic_tier") or q.get("tier") or "broad"),
        }
        if opp_s is not None:
            radar_count += 1

    # 两池统一去重。无实时流量的故事题不能挤掉唯一的实时需求来源。
    fresh_items = [it for it in verified_items if not it["_selection"]["near_duplicate"]]
    active_items = fresh_items or verified_items
    story_items = [it for it in active_items
                   if it["_selection"]["topic_tier"] == "story"]
    if story_items and (
        any(it["_selection"]["opportunity_s"] is not None for it in story_items)
        or not any(it["_selection"]["opportunity_s"] is not None for it in active_items)
    ):
        active_items = story_items
    elif story_items:
        # 两档共存时，故事题都在探索池，保留小幅同池优先。
        for item in story_items:
            sel = item["_selection"]
            sel["explore_score"] = round(sel["explore_score"] * 1.12, 2)
    radar_pool = [it for it in active_items
                  if it["_selection"]["opportunity_s"] is not None]
    explore_pool = [it for it in active_items
                    if it["_selection"]["opportunity_s"] is None]

    def _pick_from_pool(active: list[dict], score_key: str) -> dict:
        top_score = max(float(it["_selection"][score_key] or 0.0) for it in active)
        floor = top_score * max(0.0, 1.0 - max(0.0, min(0.5, tie_band)))
        contenders = [
            it for it in active
            if float(it["_selection"][score_key] or 0.0) >= floor
        ]
        # 机会分相近（top 20% 内）时优先选与近期/本批重复度更低的一题；
        # 若探索池全部无真实点赞（纯合成无 likes 样本），仅以旧 opportunity_score 作为零赞平局打破键
        contenders.sort(
            key=lambda it: (
                float(it["_selection"]["similarity"]),
                -float(it["_selection"][score_key] or 0.0),
                -float(_valid_nonneg_float((it.get("q") or {}).get("opportunity_score")) or 0.0)
                if score_key == "explore_score" and float(it["_selection"][score_key] or 0.0) == 0.0 else 0.0,
                int(it["_selection"]["index"]),
            )
        )
        return contenders[0]

    # 决定走实时需求利用（exploit_radar）还是多源探索（explore_source）
    if radar_pool and not explore_pool:
        winner = _pick_from_pool(radar_pool, "opportunity_s")
        mode = "exploit_radar"
    elif explore_pool and not radar_pool:
        winner = _pick_from_pool(explore_pool, "explore_score")
        mode = "explore_source" if radar_count else "fallback_explore"
    else:
        history = list(decision_history or [])
        consecutive_radar = 0
        for prev_mode in reversed(history):
            if prev_mode == "exploit_radar":
                consecutive_radar += 1
            else:
                break
        if explore_every_n > 0 and consecutive_radar >= (explore_every_n - 1):
            winner = _pick_from_pool(explore_pool, "explore_score")
            mode = "explore_source"
        else:
            winner = _pick_from_pool(radar_pool, "opportunity_s")
            mode = "exploit_radar"

    sel = winner["_selection"]
    summary = {
        "decision_mode": mode,
        "verified_count": len(verified_items),
        "radar_verified_count": radar_count,
        "explore_verified_count": len(verified_items) - radar_count,
        "selected_opportunity_s": sel["opportunity_s"],
        "selected_explore_score": sel["explore_score"],
        "selected_similarity": sel["similarity"],
        "selected_near_duplicate": sel["near_duplicate"],
        "selected_topic_tier": sel["topic_tier"],
    }
    return winner, summary


def rank_candidates_unified(candidates: list[dict], *,
                            recent_texts: list[str] | None = None,
                            decision_history: list[str] | None = None) -> list[dict]:
    """统一终选排序接口（供 story_scoring / 离线批量复用，彻底消灭第二套评分器）。

    内部反复调用 select_best_verified() 确定全序，并把已入列候选加入 batch_texts 去重。
    """
    from core.topic_radar import is_narrative_story_reference

    items = [c for c in (candidates or []) if isinstance(c, dict)]
    if not items:
        return []

    wrapped = []
    for pos, cand in enumerate(items):
        ans = str(cand.get("answer") or "").strip()
        footer = cand.get("footer") if isinstance(cand.get("footer"), dict) else {}
        if footer.get("likes") is None and cand.get("likes") is not None:
            footer = dict(footer, likes=cand.get("likes"))
        age_days = parse_publish_age_days(footer.get("publish_time"))
        q = dict(cand)
        if "daily_new_answers" not in q and "new_answers" in q:
            q["daily_new_answers"] = _valid_nonneg_float(q.get("new_answers"))
        # 绝不把旧启发式 opportunity_score 冒充为新版实时 PV 机会分 opportunity_s：
        # 无真实 daily_pv 的候选统一归入探索池按真实点赞与新鲜度排序。
        existing_ver = cand.get("verification") if isinstance(cand.get("verification"), dict) else {}
        tag_info = classify_question_topics(
            q.get("topics") or existing_ver.get("topics"), q.get("title") or "",
        )
        if tag_info["tier"] == "excluded":
            continue
        tier = (existing_ver.get("topic_tier") or existing_ver.get("tier")
                or cand.get("topic_tier") or cand.get("tier") or tag_info["tier"])
        ver_meta = dict(existing_ver)
        ver_meta.update({
            "verified_story_count": int(existing_ver.get("verified_story_count") or 1),
            "best_answer_likes": (
                existing_ver.get("best_answer_likes")
                if existing_ver.get("best_answer_likes") is not None
                else footer.get("likes")
            ),
            "best_answer_age_days": (
                existing_ver.get("best_answer_age_days")
                if existing_ver.get("best_answer_age_days") is not None
                else age_days
            ),
            "topic_tier": tier, "tier": tier,
            "topics": existing_ver.get("topics", tag_info["topics"]),
            "topics_missing": existing_ver.get("topics_missing", tag_info["topics_missing"]),
        })
        wrapped.append({
            "q": q,
            "title": str(cand.get("title") or "").strip(),
            "answer": ans,
            "footer": footer,
            "verification": ver_meta,
            "_orig_cand": cand,
            "_orig_pos": pos,
        })

    if len(wrapped) <= 1:
        return [w["_orig_cand"] for w in wrapped]

    # 已验证候选直接排序；未验证的裸列表优先保留通过完整叙事体实证或长正文候选
    def _verified(w):
        return isinstance(w["_orig_cand"].get("verification"), dict)

    remaining = wrapped
    if not all(map(_verified, wrapped)):
        min_ref = int(_story_cfg("TOPIC_RADAR_MIN_REF_CHARS", 1200) or 1200)
        narrative_only = [
            w for w in wrapped
            if _verified(w) or (w["answer"] and is_narrative_story_reference(
                w["answer"], min_chars=min(min_ref, 300))[0])
        ]
        remaining = narrative_only or [w for w in wrapped if len(w["answer"]) >= 300] or wrapped

    base_recent = list(recent_texts) if recent_texts is not None else load_recent_fingerprints(12)
    hist = list(decision_history) if decision_history is not None else load_recent_decision_modes(12)
    ordered = []
    batch_fps = []
    while remaining:
        winner, summary = select_best_verified(
            remaining,
            recent_texts=base_recent,
            batch_texts=batch_fps,
            decision_history=hist,
        )
        if winner is None:
            break
        ordered.append(winner["_orig_cand"])
        batch_fps.append(candidate_fingerprint(winner["title"], winner["answer"]))
        mode = summary.get("decision_mode") or ""
        if mode in ("exploit_radar", "explore_source", "fallback_explore"):
            hist.append(mode)
        remaining = [w for w in remaining if w is not winner]
    return ordered


# ============================================================
# 决策遥测日志（data/state/topic_decisions.jsonl）
# ============================================================

def load_recent_decision_modes(limit: int = 12) -> list[str]:
    """读取最近 N 轮有效选题决策模式序列（旧→新，跳过 all_rejected/empty）。"""
    fp = _decisions_path()
    if not fp.exists():
        return []
    valid_modes = {"exploit_radar", "explore_source", "fallback_explore"}
    modes = []
    try:
        with open(fp, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                mode = str(rec.get("decision_mode") or "").strip()
                if mode in valid_modes:
                    modes.append(mode)
    except OSError:
        return []
    return modes[-max(1, int(limit)):]


def load_recent_fingerprints(limit: int = 12) -> list[str]:
    """读取最近 N 篇已选题文本指纹（优先决策日志，不足时从 topic_ledger 补齐）。"""
    limit = max(1, int(limit))
    items: list[str] = []
    seen_qids: set[str] = set()

    fp = _decisions_path()
    if fp.exists():
        rows = []
        try:
            with open(fp, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and rec.get("selected_title"):
                        rows.append(rec)
        except OSError:
            rows = []
        for rec in reversed(rows):
            qid = str(rec.get("selected_qid") or "")
            if qid and qid in seen_qids:
                continue
            if qid:
                seen_qids.add(qid)
            text = str(rec.get("selected_fingerprint") or rec.get("selected_title") or "").strip()
            if text:
                items.append(text)
            if len(items) >= limit:
                return items

    # 冷启动兼容：用 topic_ledger 里已有的真实发布标题补齐（跳过 manual/unanswerable）
    try:
        from core import topic_ledger
        rows = list(topic_ledger._iter_recent_records(max_age_days=30))
        for rec in reversed(rows):
            src = str(rec.get("source") or "").strip().lower()
            if src in ("manual", "unanswerable", "deleted", "skipped"):
                continue
            qid = _canonical_qid(rec.get("url") or rec.get("qid"))
            if qid and qid in seen_qids:
                continue
            if qid:
                seen_qids.add(qid)
            title = str(rec.get("title") or "").strip()
            if title:
                items.append(title)
            if len(items) >= limit:
                break
    except Exception:
        pass
    return items


def record_topic_decision(*, recall_counts: dict | None,
                          candidate_logs: list[dict],
                          winner: dict | None,
                          summary: dict) -> None:
    """持久化每轮选题完整决策轨迹（含被淘汰候选与原因），支撑 7 日对照复盘。"""
    record_rejected_candidates(candidate_logs)
    try:
        from core.version import VERSION
    except Exception:
        VERSION = ""
    try:
        from core.topic_strategy import classify_track
    except Exception:
        classify_track = None

    winner_q = (winner or {}).get("q") or {}
    winner_title = (winner or {}).get("title") or winner_q.get("title") or ""
    winner_sel = (winner or {}).get("_selection") or {}
    winner_ver = (winner or {}).get("verification") or {}
    winner_qid = _canonical_qid(winner_q.get("qid") or winner_q.get("href"))
    track = classify_track(winner_title) if (classify_track and winner_title) else ""

    record = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "version": VERSION,
        "decision_mode": summary.get("decision_mode") or "",
        "verified_count": summary.get("verified_count", 0),
        "waves": summary.get("waves", 0),
        "recall_counts": dict(recall_counts or {}),
        "selected_qid": winner_qid,
        "selected_title": winner_title[:120],
        "selected_source": winner_q.get("source") or winner_q.get("radar_source") or "",
        "selected_track": track,
        "selected_opportunity_s": summary.get("selected_opportunity_s"),
        "selected_explore_score": summary.get("selected_explore_score"),
        "selected_similarity": summary.get("selected_similarity"),
        "selected_topics": winner_ver.get("topics") or winner_q.get("topics") or [],
        "selected_topic_tier": (winner_ver.get("topic_tier")
                                or winner_sel.get("topic_tier") or winner_q.get("topic_tier")
                                or ("broad" if winner else None)),
        "selected_expand_state": winner_ver.get("expand_state") or "unknown",
        "selected_paid_yanxuan": bool(winner_ver.get("is_paid_yanxuan")),
        "selected_fingerprint": str(winner_sel.get("fingerprint") or winner_title)[:180],
        "candidates": candidate_logs,
    }
    fp = _decisions_path()
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        existing_lines = []
        if fp.exists():
            with open(fp, "r", encoding="utf-8") as f:
                existing_lines = [ln for ln in f if ln.strip()]
        existing_lines.append(json.dumps(record, ensure_ascii=False) + "\n")
        if len(existing_lines) > _MAX_DECISION_LOG_LINES:
            existing_lines = existing_lines[-_MAX_DECISION_LOG_LINES:]
            tmp = fp.with_suffix(fp.suffix + ".tmp")
            tmp.write_text("".join(existing_lines), encoding="utf-8")
            tmp.replace(fp)
        else:
            with open(fp, "a", encoding="utf-8") as f:
                f.write(existing_lines[-1])
    except OSError:
        log.debug("写入 topic_decisions.jsonl 失败（不影响流程）", exc_info=True)
