# ============================================================
# core/topic_radar.py — 知乎热题雷达（v6.2.0）
#
# 纯函数 + 只读 API 抓取：
#   - 通过已登录浏览器的 context.request 拉取创作中心热榜 / 潜力榜 /
#     相关问题推荐（只读，不打开页面、不改动账号状态）；
#   - 不同周期（hour/day/week）的 PV 量纲完全不同，按 qid 合并时保留
#     各自观测，统一归一成「日增阅读」后再打分，绝不直接跨周期比较；
#   - 缺失指标保留 None（不把未知当 0）；
#   - 推荐位（无实时 PV）有独立上限 62 分，绝不能压过真实升温的实时题；
#   - 微小说/命题作文与书单/语录类参考回答在选题与提取两端共享过滤。
# ============================================================
import logging
import math
import re
import time

log = logging.getLogger(__name__)

_RADAR_HEADERS = {
    "Referer": "https://www.zhihu.com/creator",
    "Accept": "application/json, text/plain, */*",
}

_RADAR_CACHE_TTL = 900.0          # 15 分钟进程级缓存
_RADAR_CACHE = {}                 # domain -> {"ts": monotonic, "records": [...]}

_DEFAULT_DOMAIN = "1000031"
_MICRO_TITLE_RE = re.compile(
    r"微小说|写个段子|接龙|续写|指定开头|"
    r"(?:用|以)[^，。？！?\n]{0,4}(?:一段话|一句话|两句话|三句话|十个字|百字)|"
    r"(?:一段话|一句话|两句话|三句话|十个字|百字)[^，。？！?\n]{0,4}(?:写|讲|概括|故事|小说)"
)

_BOOK_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\d{1,3}\s*[\.、)）:：]|[①②③④⑤⑥⑦⑧⑨⑩])\s*[《〈<]")
_FENCED_CODE_RE = re.compile(r"```[\s\S]{40,}?```")
_MD_TABLE_LINE_RE = re.compile(r"^\s*\|.+\|\s*$")
_MD_HEADING_LINE_RE = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_LIST_ITEM_LINE_RE = re.compile(
    r"^\s*(?:[-*+•]\s+|\d{1,3}\s*[\.、)）]\s+|第[一二三四五六七八九十\d]+[步点条项][：:、\s])"
)
_EXPOSITORY_TERM_RE = re.compile(
    r"(?:步骤|配置|命令|参数|安装|运行|接口|模块|目录|代码|架构|脚本|环境|依赖|"
    r"仓库|提交|分支|发布|版本号|测试|校验|文档|教程|指南|实测|评测|测评|性价比|"
    r"优点|缺点|配置清单|选购|攻略|综上|总结来说|核心原理|使用方法|注意事项|兼容性)"
)
_CHARACTER_ACTOR_RE = re.compile(
    r"(?:我|他|她|爸|妈|父亲|母亲|老公|老婆|丈夫|妻子|婆婆|公公|儿子|女儿|"
    r"哥哥|姐姐|弟弟|妹妹|爷爷|奶奶|外婆|外公|师父|师傅|小姐|夫人|少爷|王爷|皇帝|"
    r"老板|经理|主管|同事|领导|室友|邻居|警察|医生|护士|老师|学长|闺蜜|男友|女友|前任)"
)
_SPEECH_ATTR_RE = re.compile(
    r"(?:我|他|她|爸|妈|老婆|老公|老板|领导|同事|师父|夫人|小姐|医生|警察|闺蜜|室友)"
    r"[^，。！？\n]{0,8}(?:说|问|答|道|喊|笑|骂|吼|冷声|低声|轻声|开口|回道|哽咽|冷笑|叹道)"
)
_STRONG_SCENE_ACTION_RE = re.compile(
    r"(?:转身|回头|抬头|低头|皱眉|冷笑|盯着|攥紧|推开|一把|愣住|怔住|颤声|哽咽|"
    r"轻笑|沉默|叹了口气|红了眼|咬牙|拍桌|拉住|拽住|甩开|冲进|躲在|敲门|推门|关上|"
    r"起身|坐下|端起|放下|目光|脸色|语气|嗓音|眼神|脚步声|呼吸|心跳|伸手|抬手|"
    r"点头|摇头|眼眶|微笑|哭了|笑了|走过去|走过来|站起身|靠在|坐在|站在|躺在)"
)
_DIALOGUE_RE = re.compile(r"[“\"「][^”\"」\n]{4,160}[”\"」]")


def clear_cache():
    """清空进程级雷达缓存（测试/强制刷新用）。"""
    _RADAR_CACHE.clear()


# ============================================================
# 基础解析 / 归一化（纯函数）
# ============================================================

def canonical_qid(value):
    """从 qid / URL / 混合文本提取规范数字 qid；URL 优先匹配 /question/<id>。"""
    text = str(value or "").strip()
    if not text:
        return ""
    m = re.search(r"/question/(\d+)", text)
    if m:
        return m.group(1)
    if text.isdigit():
        return text
    m = re.search(r"(\d{5,})", text)
    if m:
        return m.group(1)
    m = re.search(r"(\d+)", text)
    return m.group(1) if m else ""


def parse_rate_ratio(val):
    """把涨速解析成小数比例：'120.5%' -> 1.205，0.5 -> 0.5。

    缺失 / 非法 / 非有限值一律返回 None（保留「未知」语义）。
    """
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        try:
            num = float(val)
        except (TypeError, ValueError, OverflowError):
            return None
        return num if math.isfinite(num) else None
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        percent = text.endswith("%")
        if percent:
            text = text[:-1].strip()
        text = text.replace(",", "").replace(" ", "")
        try:
            num = float(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(num):
            return None
        return num / 100.0 if percent else num
    return None


def _to_int_or_none(val):
    """转整数（保留 0）；None / 非法值返回 None。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return int(round(val))
    if isinstance(val, str):
        text = val.strip().replace(",", "").replace(" ", "")
        if not text:
            return None
        mult = 1
        for suffix, factor in (("万", 10000), ("w", 10000), ("W", 10000),
                               ("千", 1000), ("k", 1000), ("K", 1000)):
            if text.endswith(suffix):
                text = text[:-1]
                mult = factor
                break
        try:
            num = float(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(num):
            return None
        return int(round(num * mult))
    return None


def _field(entry, *names):
    """从条目（或嵌套 question/target/meta）按别名顺序取值。"""
    if not isinstance(entry, dict):
        return None
    for name in names:
        if name in entry and entry[name] is not None:
            return entry[name]
    for container_key in ("reaction", "question", "target", "meta"):
        sub = entry.get(container_key)
        if not isinstance(sub, dict):
            continue
        for name in names:
            if name in sub and sub[name] is not None:
                return sub[name]
    return None


def _have_answer_strict(entry):
    """只有严格布尔 True 才算「本账号已回答」；1/'true' 都不算。"""
    if not isinstance(entry, dict):
        return False
    if entry.get("have_answer") is True:
        return True
    question = entry.get("question")
    return isinstance(question, dict) and question.get("have_answer") is True


def _pool_of(entry):
    raw = _field(entry, "pool", "source_pool", "radar_source", "source")
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    text = str(raw or "").strip().lower()
    for pool in ("potential", "recommend", "hot"):
        if pool in text:
            return pool
    # 未显式标池：带实时流量/涨速字段的按热榜，否则按推荐位
    if _field(entry, "new_pv", "pv_incr", "pv", "pv_incr_rate",
              "hot_label_type", "period", "window") is not None:
        return "hot"
    return "recommend"


def _period_of(entry):
    raw = _field(entry, "period", "window", "time_range")
    text = str(raw or "").strip().lower()
    if "hour" in text or "1h" in text:
        return "hour"
    if "week" in text or "7d" in text:
        return "week"
    if "day" in text or "24h" in text:
        return "day"
    return "day"


def _clean_title(value):
    text = str(value or "")
    text = re.sub(r"[\u200b-\u200d\ufeff]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _normalize_observation(entry, pool, period):
    return {
        "pool": pool,
        "period": period if pool == "hot" else (period or None),
        "title": _clean_title(_field(entry, "title", "question_title", "name")),
        "new_pv": _to_int_or_none(_field(
            entry, "new_pv", "pv_incr", "new_read_num", "daily_new_pv")),
        "pv": _to_int_or_none(_field(
            entry, "pv", "total_pv", "read_num", "view_num")),
        "pv_incr_rate": parse_rate_ratio(_field(
            entry, "pv_incr_rate", "increase_rate", "rise_rate")),
        "new_upvote_num": _to_int_or_none(_field(
            entry, "new_upvote_num", "new_upvotes", "daily_new_upvotes")),
        "upvote_num": _to_int_or_none(_field(
            entry, "upvote_num", "upvotes", "vote_num", "likes")),
        "new_answer_num": _to_int_or_none(_field(
            entry, "new_answer_num", "new_answers", "daily_new_answers",
            "new_answer_count")),
        "answer_num": _to_int_or_none(_field(
            entry, "answer_num", "answers", "answer_count", "total_answers", "total_answer_num")),
        "followers": _to_int_or_none(_field(
            entry, "followers", "follower_count", "follower_num", "follow_num", "concern_num")),
        "hot_label_type": _to_int_or_none(_field(
            entry, "hot_label_type", "hot_label", "hot_type")),
        "have_answer": _have_answer_strict(entry),
    }


def _slot_for(pool, period):
    if pool == "recommend":
        return "obs_recommend"
    if pool == "potential":
        return "obs_potential"
    if period == "hour":
        return "obs_hour"
    if period == "week":
        return "obs_week"
    return "obs_day"


def _merge_slot(old, new):
    if old is None:
        return new
    if new is None:
        return old

    def _pv(obs):
        val = obs.get("new_pv")
        return val if isinstance(val, (int, float)) and not isinstance(val, bool) else -1

    primary, secondary = (new, old) if _pv(new) > _pv(old) else (old, new)
    out = dict(primary)
    for key, val in secondary.items():
        if out.get(key) is None and val is not None:
            out[key] = val
    out["have_answer"] = bool(old.get("have_answer") or new.get("have_answer"))
    return out


def _obs(record, key):
    value = record.get(key) if isinstance(record, dict) else None
    return value if isinstance(value, dict) else None


def _pick_from_observations(record, field, order=("obs_day", "obs_hour", "obs_week",
                                                   "obs_potential", "obs_recommend")):
    for key in order:
        obs = _obs(record, key)
        if obs is not None and obs.get(field) is not None:
            return obs.get(field)
    return None


def _extract_qid(entry):
    qid_raw = _field(entry, "qid", "question_id", "questionId")
    if qid_raw is None:
        question = entry.get("question") if isinstance(entry, dict) else None
        if isinstance(question, dict):
            qid_raw = question.get("id") or question.get("question_id")
    if qid_raw is None:
        qid_raw = _field(entry, "url", "href")
    return canonical_qid(qid_raw)


def merge_radar_observations(raw_entries):
    """按规范 qid 聚合原始雷达观测，保留分周期观测。

    每个 qid 输出一条记录，包含 `obs_hour` / `obs_day` / `obs_week` /
    `obs_potential` / `obs_recommend`（缺失为 None），以及合并后的
    `followers` / `answers` / `is_hot` / `have_answer` 等字段。
    """
    grouped = {}
    order = []
    for entry in raw_entries or []:
        if not isinstance(entry, dict):
            continue
        qid = _extract_qid(entry)
        if not qid:
            continue
        pool = _pool_of(entry)
        period = _period_of(entry)
        obs = _normalize_observation(entry, pool, period)
        slot = _slot_for(pool, period)
        rec = grouped.get(qid)
        if rec is None:
            rec = {
                "qid": qid,
                "title": "",
                "href": "",
                "obs_hour": None,
                "obs_day": None,
                "obs_week": None,
                "obs_potential": None,
                "obs_recommend": None,
                "followers": None,
                "answers": None,
                "is_hot": False,
                "have_answer": False,
                "radar_pools": [],
                "radar_periods": [],
                "radar_source": "",
            }
            grouped[qid] = rec
            order.append(qid)
        rec[slot] = _merge_slot(rec.get(slot), obs)
        if obs.get("title") and not rec.get("title"):
            rec["title"] = obs["title"]

    records = []
    for qid in order:
        rec = grouped[qid]
        title = rec.get("title") or ""
        href = f"https://www.zhihu.com/question/{qid}"
        pools, periods = [], []
        is_hot = False
        have_answer = False
        for slot, pool_name, period_name in (
                ("obs_hour", "hot", "hour"),
                ("obs_day", "hot", "day"),
                ("obs_week", "hot", "week"),
                ("obs_potential", "potential", "day"),
                ("obs_recommend", "recommend", "day")):
            obs = _obs(rec, slot)
            if obs is None:
                continue
            pools.append(pool_name)
            periods.append(period_name)
            if pool_name in ("hot", "potential"):
                is_hot = True
            try:
                if int(obs.get("hot_label_type") or 0) > 0:
                    is_hot = True
            except (TypeError, ValueError):
                pass
            if obs.get("have_answer") is True:
                have_answer = True
        followers = _pick_from_observations(
            rec, "followers",
            order=("obs_recommend", "obs_potential", "obs_day",
                   "obs_hour", "obs_week"))
        answers = _pick_from_observations(
            rec, "answer_num",
            order=("obs_day", "obs_potential", "obs_recommend",
                   "obs_hour", "obs_week"))
        if answers is None:
            answers = _pick_from_observations(
                rec, "answers",
                order=("obs_day", "obs_potential", "obs_recommend",
                       "obs_hour", "obs_week"))
        if any(p == "hot" for p in pools):
            source = "hot"
        elif any(p == "potential" for p in pools):
            source = "potential"
        elif any(p == "recommend" for p in pools):
            source = "recommend"
        else:
            source = ""
        rec.update({
            "title": title,
            "href": href,
            "followers": followers,
            "answers": answers,
            "is_hot": bool(is_hot),
            "have_answer": bool(have_answer),
            "radar_pools": sorted(set(pools)),
            "radar_periods": sorted(set(periods)),
            "radar_source": source,
        })
        records.append(rec)
    return records


# ============================================================
# 机会评分（纯函数）
# ============================================================

def _positive_float(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    return num


def _num_or_zero(val):
    if val is None or isinstance(val, bool):
        return 0.0
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return num if math.isfinite(num) and num > 0 else 0.0


def _nonneg_float(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return num


def _paired_daily_metrics(record):
    """成对选择同一观测窗口的 (daily_pv, daily_new_answers, confidence, source)。

    关键约束（v6.7.0 审计修复）：
      - 严格区分显式 0 与缺失 None：当日 obs_day.new_pv == 0 时，不回退到历史周流量；
      - daily_pv 与 daily_new_answers 必须来自同一个时间窗口并按同一倍率折算，
        若该窗口未提供 new_answer_num 则返回 None，绝不跨窗口拼接。
    """
    windows = (
        ("obs_day", 1.0, 1.0, "day", None),
        ("obs_potential", 1.0, 0.90, "potential", None),
        ("obs_week", 1.0 / 7.0, 0.85, "week", None),
        ("obs_hour", 14.0, 0.90, "hour", 80000.0),
    )
    for slot, scale, conf, src, pv_cap in windows:
        obs = _obs(record, slot)
        if obs is None:
            continue
        raw_pv = _nonneg_float(obs.get("new_pv"))
        if raw_pv is None:
            continue
        daily_pv = raw_pv * scale
        if pv_cap is not None:
            daily_pv = min(daily_pv, pv_cap)
        raw_na = _nonneg_float(obs.get("new_answer_num"))
        daily_na = (raw_na * scale) if raw_na is not None else None
        return daily_pv, daily_na, conf, src
    return None, None, 0.0, None


def _normalized_daily_pv(record):
    """返回 (daily_pv, confidence, source)；无实时 PV 或显式 0 时仅返回正向实时 PV 语义。"""
    daily_pv, _daily_na, conf, src = _paired_daily_metrics(record)
    if daily_pv is None or daily_pv <= 0:
        return None, 0.0, None
    return daily_pv, conf, src


def _record_is_hot(record):
    if record.get("is_hot"):
        return True
    for key in ("obs_hour", "obs_day", "obs_week", "obs_potential"):
        if _obs(record, key) is not None:
            return True
    rec = _obs(record, "obs_recommend")
    if rec:
        try:
            if int(rec.get("hot_label_type") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _daily_upvotes(record):
    """仅返回真实增量日赞同（缺失返回 None，绝不用累计赞同冒充日增赞同）。"""
    for key in ("obs_day", "obs_potential", "obs_recommend"):
        obs = _obs(record, key)
        if obs and obs.get("new_upvote_num") is not None:
            return float(obs["new_upvote_num"])
    week = _obs(record, "obs_week")
    if week and week.get("new_upvote_num") is not None:
        return float(week["new_upvote_num"]) / 7.0
    hour = _obs(record, "obs_hour")
    if hour and hour.get("new_upvote_num") is not None:
        return float(hour["new_upvote_num"]) * 14.0
    return None


def _answer_num(record):
    value = _pick_from_observations(
        record, "answer_num",
        order=("obs_day", "obs_potential", "obs_recommend", "obs_hour", "obs_week"))
    if value is None:
        value = record.get("answers")
    return _to_int_or_none(value)


def _daily_new_answers(record):
    """返回与主流量窗口成对匹配的日新增回答数（缺失保留 None，绝不跨窗口拼接）。"""
    _pv, daily_na, _conf, src = _paired_daily_metrics(record)
    if src is not None:
        return daily_na
    # 仅在完全无实时 PV 窗口时，按单一推荐观测读取
    rec = _obs(record, "obs_recommend")
    if rec and rec.get("new_answer_num") is not None:
        return _nonneg_float(rec.get("new_answer_num"))
    return None


def _recommend_fallback_score(record):
    followers = _pick_from_observations(
        record, "followers",
        order=("obs_recommend", "obs_potential", "obs_day", "obs_hour", "obs_week"))
    if followers is None:
        followers = record.get("followers")
    answers = _answer_num(record)
    try:
        f = max(0.0, float(followers or 0.0))
    except (TypeError, ValueError):
        f = 0.0
    try:
        a = max(0.0, float(answers or 0.0))
    except (TypeError, ValueError):
        a = 0.0
    ratio = (f + 10.0) / math.sqrt(a + 30.0)
    x = math.log1p(max(0.0, ratio))
    score = 5.0 + 53.0 * (x / (x + 3.0)) if x > 0 else 5.0
    if _record_is_hot(record):
        score += 6.0
    return round(max(5.0, min(62.0, score)), 2)


def compute_opportunity_score(record, pool_daily_pvs=None):
    """实时流量题按归一化日增阅读打分；推荐位独立上限 62。"""
    if not isinstance(record, dict):
        return 5.0
    daily_pv, _confidence, _source = _normalized_daily_pv(record)
    if daily_pv is None:
        return _recommend_fallback_score(record)

    # 需求分：优先池内百分位，无池数据时用 log 缩放（上限 40）
    demand = 0.0
    values = []
    if pool_daily_pvs:
        for raw in pool_daily_pvs:
            val = _positive_float(raw)
            if val is not None:
                values.append(val)
    if values:
        if len(values) == 1:
            pct = 1.0 if daily_pv >= values[0] else 0.0
        else:
            pct = sum(1 for v in values if v <= daily_pv) / len(values)
        demand = 40.0 * pct
    else:
        demand = 40.0 * min(1.0, math.log1p(daily_pv) / math.log1p(100000.0))
    raw_upvotes = _daily_upvotes(record)
    upvotes = max(0.0, raw_upvotes) if raw_upvotes is not None else 0.0
    demand += min(15.0, 15.0 * math.log1p(upvotes) / math.log1p(1000.0))

    # 加速分：小时与天同时存在才比较（小时 PV × 24 对日 PV）
    acceleration = 0.0
    hour = _obs(record, "obs_hour")
    day = _obs(record, "obs_day")
    if hour is not None and day is not None:
        hour_pv = _num_or_zero(hour.get("new_pv"))
        day_pv = _num_or_zero(day.get("new_pv"))
        ratio = hour_pv * 24.0 / max(day_pv, 1.0)
        acceleration += min(10.0, max(0.0, ratio) * 5.0)
        rate = day.get("pv_incr_rate")
        if rate is None:
            rate = hour.get("pv_incr_rate")
        if rate is None:
            for key in ("obs_week", "obs_potential", "obs_recommend"):
                obs = _obs(record, key)
                if obs and obs.get("pv_incr_rate") is not None:
                    rate = obs.get("pv_incr_rate")
                    break
        if isinstance(rate, (int, float)) and not isinstance(rate, bool):
            if math.isfinite(rate) and rate > 0:
                acceleration += min(8.0, float(rate) * 4.0)
        acceleration = min(18.0, acceleration)
    if _obs(record, "obs_potential") is not None:
        acceleration += 10.0

    # 竞争惩罚 / 低竞争奖励
    answer_num = _answer_num(record)
    new_answers = _daily_new_answers(record)
    penalty = 0.0
    if answer_num is not None:
        penalty += math.log1p(max(0, answer_num)) * 4.2
    if new_answers is not None:
        penalty += math.log1p(max(0.0, new_answers)) * 5.0
    bonus = 0.0
    if answer_num is not None:
        if answer_num < 300 and daily_pv >= 2000:
            bonus += 10.0
        if answer_num > 3000 and daily_pv < 15000:
            penalty += 15.0

    score = 30.0 + demand + acceleration + bonus - penalty
    return round(max(5.0, min(100.0, score)), 2)


# ============================================================
# 共享过滤：微小说 / 非故事参考回答
# ============================================================

def is_micro_story_title(title):
    """标题是否属于微小说 / 一句话 / 接龙续写等小流量池命题。"""
    text = str(title or "")
    try:
        from core.story_length import explicit_bounds
        bounds = explicit_bounds(text)
    except Exception:
        bounds = None
    if bounds:
        _low, high = bounds
        if high is not None:
            if high > 1200:
                return False
            if high <= 1200:
                return True
    return bool(_MICRO_TITLE_RE.search(text))


def _strip_markdown(text):
    value = str(text or "")
    value = re.sub(r"[\u200b-\u200d\ufeff]", "", value)
    value = re.sub(r"```.*?```", " ", value, flags=re.S)
    value = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", value)
    value = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"`([^`]*)`", r"\1", value)
    value = re.sub(r"^\s{0,3}#{1,6}\s*", "", value, flags=re.M)
    value = re.sub(r"\*\*(.+?)\*\*", r"\1", value)
    value = re.sub(r"__(.+?)__", r"\1", value)
    value = re.sub(r"^\s*>\s?", "", value, flags=re.M)
    value = re.sub(r"^\s*[-*+]\s+", "", value, flags=re.M)
    return value.strip()


def _looks_like_short_aphorism(line):
    plain = re.sub(r"^[\-\*\d\.、)）:：\s]+", "", line).strip()
    if not plain or len(plain) > 36:
        return False
    if plain.startswith(("“", "\"", "「")) or ("《" in plain and "》" in plain):
        return True
    return len(plain) <= 28 and plain.endswith(("。", "！", "!", "？", "?"))


def is_narrative_story_reference(answer_text, min_chars=1200):
    """参考回答是否是合格的多段叙事故事（而非书单/教程/文档/测评/语录堆叠）。

    返回 (ok, reason)。fail-closed：拿不准时宁可拒绝。
    """
    raw = str(answer_text or "")
    if not raw.strip():
        return False, "empty"

    # 1. 剥离 Markdown 前先拦截明显的技术文档 / 代码块 / 表格 / 多级标题
    raw_lines = [ln for ln in raw.splitlines() if ln.strip()]
    if _FENCED_CODE_RE.search(raw):
        return False, "code_block_doc"
    table_lines = sum(1 for ln in raw_lines if _MD_TABLE_LINE_RE.match(ln))
    if table_lines >= 3:
        return False, "markdown_table_doc"
    heading_lines = sum(1 for ln in raw_lines if _MD_HEADING_LINE_RE.match(ln))
    if heading_lines >= 5:
        return False, "structured_doc_headings"

    cleaned = _strip_markdown(raw)
    normalized = re.sub(r"\s+", "", cleaned)
    try:
        min_chars = int(min_chars)
    except (TypeError, ValueError):
        min_chars = 1200
    if len(normalized) < max(1, min_chars):
        return False, f"too_short:{len(normalized)}<{min_chars}"

    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        return False, "empty"

    # 2. 书单/推荐列表：至少 3 条编号书名行，且书单/短语录占比 > 40%
    book_lines = [ln for ln in lines if _BOOK_LINE_RE.match(ln)]
    if len(book_lines) >= 3:
        bookish = sum(
            1 for ln in lines
            if _BOOK_LINE_RE.match(ln) or _looks_like_short_aphorism(ln))
        if bookish / len(lines) > 0.4:
            return False, "book_recommendation_list"

    # 3. 教程/清单结构与中文正文比例拦截
    list_lines = sum(1 for ln in raw_lines if _LIST_ITEM_LINE_RE.match(ln))
    if list_lines >= 5 and (list_lines / max(1, len(raw_lines))) > 0.35:
        return False, "tutorial_or_list_structure"
    zh_chars = len(re.findall(r"[\u4e00-\u9fff]", normalized))
    if (zh_chars / max(1, len(normalized))) < 0.55:
        return False, "non_chinese_or_code"

    paras = [p.strip() for p in re.split(r"\n+", cleaned) if p.strip()]
    short_lines = [ln for ln in lines if len(ln) <= 35]
    dialogue = _DIALOGUE_RE.findall(cleaned)
    speech_attrs = _SPEECH_ATTR_RE.findall(cleaned)
    scene_actions = _STRONG_SCENE_ACTION_RE.findall(cleaned)
    characters = _CHARACTER_ACTOR_RE.findall(cleaned)
    expository_hits = len(_EXPOSITORY_TERM_RE.findall(cleaned))

    strong_narrative = len(dialogue) + len(speech_attrs) + len(scene_actions)

    # 4. 语录/金句堆叠：行普遍很短且缺乏叙事展开（对话密集或强场景推进的移动端短段故事允许通过）
    actor_paras = sum(1 for p in paras if _CHARACTER_ACTOR_RE.search(p))
    if short_lines and (len(short_lines) / len(lines) > 0.55):
        avg_line = len(normalized) / max(1, len(lines))
        has_rich_dialogue = len(dialogue) >= 6 and strong_narrative >= 12
        has_rich_monologue = (
            actor_paras >= 4 and strong_narrative >= max(10, len(paras))
            and expository_hits <= strong_narrative * 0.35
        )
        if not has_rich_dialogue and not has_rich_monologue and (avg_line < 80 or strong_narrative < max(6, len(paras))):
            return False, "aphorism_dump"

    # 5. 说明文 / 教程 / 产品评测 / 观点科普拦截
    if expository_hits >= 6 and expository_hits >= strong_narrative:
        return False, "expository_or_tutorial"

    # 6. 必须具备跨段落的人物主体与叙事推进证据
    narrative_paras = sum(
        1 for p in paras
        if (_DIALOGUE_RE.search(p) or _SPEECH_ATTR_RE.search(p)
            or _STRONG_SCENE_ACTION_RE.search(p))
    )
    if len(characters) < 6 or actor_paras < min(3, len(paras)):
        return False, "not_narrative"

    # 6a. 对话驱动型故事（绝大多数知乎故事）
    if len(dialogue) >= 3 and narrative_paras >= 3 and strong_narrative >= 6:
        if expository_hits > strong_narrative * 0.6:
            return False, "expository_or_tutorial"
        return True, "ok"

    # 6b. 叙述/独白驱动型故事（少量或无直接对话，但须有密集场景动作与多段推进且非说明文）
    min_monologue_hits = max(8, len(normalized) // 220)
    if (len(paras) >= 3 and narrative_paras >= 3
            and strong_narrative >= min_monologue_hits
            and expository_hits <= strong_narrative * 0.35):
        return True, "ok"

    return False, "not_narrative"


# ============================================================
# 只读 API 抓取 + 15 分钟进程级缓存
# ============================================================

def _check_cancel_if_available():
    try:
        from web_drivers.browser_pool import WorkflowCancelled, _check_cancel
    except Exception:
        return
    try:
        _check_cancel()
    except WorkflowCancelled:
        raise
    except Exception:
        log.debug("热题雷达取消检查失败（忽略）", exc_info=True)


def _safe_get_data(browser, url):
    """只读 GET 并校验 JSON 结构；任何异常都返回空列表（非致命）。"""
    try:
        request = browser.context.request
        resp = request.get(url, headers=dict(_RADAR_HEADERS), timeout=8000)
    except Exception as exc:
        log.debug("热题雷达请求失败 %s：%s", url, exc)
        return []
    try:
        if not getattr(resp, "ok", False):
            return []
        payload = resp.json()
    except Exception as exc:
        log.debug("热题雷达响应解析失败 %s：%s", url, exc)
        return []
    if not isinstance(payload, dict):
        return []
    items = payload.get("data")
    if not isinstance(items, list):
        return []
    return items


def _radar_requests(domain):
    base = "https://www.zhihu.com/api/v4/creators"
    domain = str(domain)
    urls = []
    for offset in (0, 20, 40):
        urls.append((f"{base}/rank/hot?domain={domain}&period=day&limit=20&offset={offset}",
                     "hot", "day"))
    for offset in (0, 20):
        urls.append((f"{base}/rank/hot?domain={domain}&period=hour&limit=20&offset={offset}",
                     "hot", "hour"))
    for offset in (0, 20):
        urls.append((f"{base}/rank/hot?domain={domain}&period=week&limit=20&offset={offset}",
                     "hot", "week"))
    urls.append((f"{base}/rank/potential?domain={domain}&period=day&limit=20&offset=0",
                 "potential", "day"))
    for offset in (0, 20):
        urls.append((f"{base}/question_route/author_related/recommend?limit=20&offset={offset}",
                     "recommend", "day"))
    return urls


def _fetch_raw_entries(browser, domain):
    raw = []
    for url, pool, period in _radar_requests(domain):
        _check_cancel_if_available()
        items = _safe_get_data(browser, url)
        for item in items:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            entry["pool"] = pool
            entry["period"] = period
            raw.append(entry)
    return raw


def _first_obs_value(record, field):
    for key in ("obs_day", "obs_potential", "obs_hour", "obs_week", "obs_recommend"):
        obs = _obs(record, key)
        if obs is not None and obs.get(field) is not None:
            return obs[field]
    return None


def fetch_radar_candidates(browser, avoid=None, *, domain=None, force_refresh=False,
                           answered_qids_out=None):
    """拉取并返回热题雷达候选（兼容 _select_batch 的候选字典结构）。

    answered_qids_out: 可选 set，收集雷达明确标为 have_answer=True 的 qid，
    供多源召回层做全局排除（防止已答题从 DOM 推荐页或作者池重进）。
    """
    try:
        from config import story as story_config
    except Exception:
        story_config = None
    if domain is None:
        domain = getattr(story_config, "TOPIC_RADAR_STORY_DOMAIN", _DEFAULT_DOMAIN)
    domain = str(domain or _DEFAULT_DOMAIN)

    now = time.time()
    cached = _RADAR_CACHE.get(domain)
    records = None
    if (not force_refresh and isinstance(cached, dict)
            and now - float(cached.get("ts") or 0.0) < _RADAR_CACHE_TTL):
        records = cached.get("records")
    if records is None:
        try:
            raw_entries = _fetch_raw_entries(browser, domain)
        except Exception as exc:      # noqa: BLE001 雷达失败绝不拖垮主流程
            try:
                from web_drivers.browser_pool import (
                    WebInteractionError, WorkflowCancelled)
                if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                    raise
            except ImportError:
                pass
            log.warning("热题雷达抓取失败（回退 DOM 推荐页）：%s", exc)
            raw_entries = []
        records = merge_radar_observations(raw_entries)
        if records:
            _RADAR_CACHE[domain] = {"ts": now, "records": records}

    avoid_set = set(avoid or ())
    avoid_qids = {canonical_qid(item) for item in avoid_set}
    avoid_qids.discard("")

    daily_pvs = []
    for record in records:
        pv, _conf, _source = _normalized_daily_pv(record)
        if pv is not None:
            daily_pvs.append(pv)

    candidates = []
    for record in records:
        qid = str(record.get("qid") or "")
        if record.get("have_answer") is True:
            if isinstance(answered_qids_out, set) and qid:
                answered_qids_out.add(qid)
            continue
        title = (record.get("title") or "").strip()
        if not qid or not title:
            continue
        href = record.get("href") or f"https://www.zhihu.com/question/{qid}"
        if href in avoid_set or qid in avoid_qids:
            continue
        daily_pv, confidence, pv_source = _normalized_daily_pv(record)
        daily_new_answers = _daily_new_answers(record)
        score = compute_opportunity_score(record, pool_daily_pvs=daily_pvs)
        day_obs = _obs(record, "obs_day") or {}
        new_pv = day_obs.get("new_pv")
        if new_pv is None:
            new_pv = _first_obs_value(record, "new_pv")
        candidate = {
            "title": title,
            "href": href,
            "qid": qid,
            "followers": record.get("followers"),
            "answers": record.get("answers"),
            "is_hot": bool(record.get("is_hot")),
            "radar_source": record.get("radar_source") or "",
            "daily_pv": daily_pv,
            "daily_new_answers": daily_new_answers,
            "new_pv": new_pv,
            "new_upvote_num": _first_obs_value(record, "new_upvote_num"),
            "new_answer_num": _first_obs_value(record, "new_answer_num"),
            "opportunity_score": score,
            "radar_meta": {
                "qid": qid,
                "daily_pv": daily_pv,
                "pv_source": pv_source,
                "confidence": confidence,
                "pools": list(record.get("radar_pools") or []),
                "periods": list(record.get("radar_periods") or []),
                "new_pv": new_pv,
                "is_hot": bool(record.get("is_hot")),
                "have_answer": bool(record.get("have_answer")),
                "obs_hour": record.get("obs_hour"),
                "obs_day": record.get("obs_day"),
                "obs_week": record.get("obs_week"),
                "obs_potential": record.get("obs_potential"),
                "obs_recommend": record.get("obs_recommend"),
            },
        }
        candidates.append(candidate)
    candidates.sort(
        key=lambda c: (
            -float(c.get("opportunity_score") or 0.0),
            -float(c.get("daily_pv") or 0.0),
        )
    )
    return candidates
