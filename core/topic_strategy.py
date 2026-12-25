# ============================================================
# core/topic_strategy.py — 知乎高转化赛道分类、选题准入与轮动冷却引擎（v6.6.9）
#
# 职责（纯本地零 LLM 调用、确定性、与历史 classify_genre 严格解耦兼容）：
#   1. 九大精细赛道分类（classify_track）：
#      - 主攻四大高转化赛道：现实心理悬疑、清醒大女主、职场爽文、都市轻奇幻
#      - 保留历史爆款辅赛道：古言权谋、双男主
#      - 明确剥离并降权：恐怖灵异（不再与现实心理悬疑混为一桶）
#      - 中性保留：情感虐甜、其他故事
#   2. 升级选题准入规则（matches_story_topic）：
#      - 兼容既有 STORY_INCLUDE_KEYWORDS 白名单；
#      - 新增「现实场景词 × 冲突/反转/反击词」复合匹配，放行知乎高赞的
#        现实向婚姻心理悬疑、清醒大女主反杀、职场逆袭与都市轻奇幻自然问句；
#      - 严守黑名单与非故事问答防火墙（科普/测评/教程/书单/时政）。
#   3. 赛道战略权重 + 近期台账防连发冷却 + 批次内赛道多样性配额：
#      - 读取 topic_ledger 近 N 篇真实发布/草稿记录（跳过 unanswerable/manual 脏记录）；
#      - 同赛道连发衰减、近 12 篇占比上限抑制、恐怖灵异严格限频、冷门核心赛道轻微探索加权；
#      - 批次选优（diversify_batch）保证每批 5 题覆盖多赛道、单批恐怖灵异最多 1 席。
# ============================================================

from __future__ import annotations

import logging
import re

log = logging.getLogger(__name__)

# 四大主攻核心赛道 + 两大已验证爆款辅赛道
CORE_TRACKS = ("现实心理悬疑", "清醒大女主", "职场爽文", "都市轻奇幻")
SECONDARY_HIT_TRACKS = ("古言权谋", "双男主")
DEMOTED_TRACKS = ("恐怖灵异",)

DEFAULT_TRACK_WEIGHTS = {
    "清醒大女主": 1.25,
    "现实心理悬疑": 1.22,
    "职场爽文": 1.18,
    "都市轻奇幻": 1.15,
    "古言权谋": 1.08,
    "双男主": 1.06,
    "情感虐甜": 1.00,
    "其他故事": 1.00,
    "恐怖灵异": 0.45,
}

# ------------------------------------------------------------
# 1. 赛道分类规则（细粒度，顺序即优先级）
# ------------------------------------------------------------

# 纯鬼怪/恐怖/灵异信号（独立拆出，避免冒充现实心理悬疑吃正加权）
_PURE_HORROR_RE = re.compile(
    r"鬼故事|灵异|恐怖|撞鬼|闹鬼|厉鬼|女鬼|男鬼|阴间|冥婚|赶尸|降头|邪祟|"
    r"邪门|邪性|毛骨悚然|民俗恐怖|招魂|驱魔|僵尸|诡异民间|民间怪谈|午夜惊魂",
    re.I,
)
# 现实家庭/婚姻/心理悬疑场景信号（出现时优先判定为「现实心理悬疑」而非纯鬼故事）
_REALISTIC_SUSPENSE_SCENE_RE = re.compile(
    r"枕边人|老公|丈夫|妻子|老婆|婆婆|婆家|岳母|公婆|原生家庭|婚姻|婚房|"
    r"老宅|小区|邻居|合租|出租屋|楼道|校园|行车记录仪|监控|聊天记录|"
    r"亲子鉴定|遗嘱|日记|家庭秘密|心理悬疑|人性|规则怪谈|室友",
    re.I,
)
_SUSPENSE_TWIST_RE = re.compile(
    r"悬疑|细思恐极|反转|神转折|神反转|惊人逆转|推理|烧脑|破案|凶手|命案|"
    r"秘密|真相|诡异|惊魂|不对劲|反常|异常|规则怪谈|伏笔|结局.*转折",
    re.I,
)

# 双男主（注意“阴湿男鬼味”属于人设双男主/言情，不属于恐怖灵异）
_BL_RE = re.compile(r"双男主|耽美|同性|纯爱|\bbl\b|攻受", re.I)

# 职场/行业写实爽文
_WORKPLACE_RE = re.compile(
    r"职场|同事|领导|上司|老板|大厂|抢功|抢方案|背锅|pua|裁员|试用期|"
    r"审计|投行|律所|体制内|实习生|辞职|升职|工位|公司内幕|行业内幕|"
    r"医生.*(?:内幕|反杀|爽文|故事)|教师.*(?:内幕|反杀|爽文|故事)|职场.*(?:爽文|故事|反击|反杀|逆袭)",
    re.I,
)

# 都市轻奇幻 / 微脑洞（微奇幻道具/规则承载现实情绪）
_URBAN_FANTASY_RE = re.compile(
    r"轻奇幻|微奇幻|微脑洞|脑洞|当铺|典当|记忆交换|旧物.*(?:说话|开口)|"
    r"物品.*(?:说话|开口)|有限重生|重来一次|人生重来|倒计时|读心|弹幕|"
    r"系统文|系统|奇幻|穿书|重生|重来一世|再来一世|重新活|异能|交换心愿|"
    r"神秘规则|末世|科幻|仙侠|玄幻|修仙|修真|平行世界",
    re.I,
)

# 古言权谋（历史爆款辅赛道）
_ANCIENT_RE = re.compile(
    r"古言|古代|古风|宫斗|宅斗|侯府|王府|嫡女|庶女|贵女|太子|王爷|皇帝|"
    r"后宫|朝堂|贵妃|和亲|替嫁|穿越.*(?:古|宫|侯|王|嫡|庶)",
    re.I,
)

# 清醒大女主 / 反套路现实情感（账号历史第一爆款基因）
_CLEARMIND_FEMALE_RE = re.compile(
    r"人间清醒|不恋爱脑|清醒.*(?:女主|大女主|女子|反击|文|故事)|"
    r"(?:女主|大女主).*(?:清醒|爽|狠|反击|反杀|翻盘|敢作敢当|绝不委屈|不回头|醒悟)|"
    r"大女主|扮猪吃虎|恶女|婚内反击|离婚反杀|手撕(?:渣男|白月光|绿茶|小三)|"
    r"独自带娃|未婚先孕|不回头|原生家庭.*(?:断舍离|翻盘|反击|摆脱|救赎)|"
    r"(?:出轨|背叛|小三|白月光|重男轻女).*(?:清醒|反击|反杀|翻盘|打脸|止损|爽)|"
    r"(?:大快人心|上头|停不下来|解气).*爽文|爽文|复仇文|救赎文|逆袭",
    re.I,
)

# 情感虐甜（纯甜宠 / 传统虐文 / 追妻火葬场 / 现言）
_ROMANCE_RE = re.compile(
    r"甜文|甜宠|小甜饼|高甜|齁甜|虐文|追妻|火葬场|破镜重圆|暗恋|"
    r"现言|霸总|总裁|豪门|恋爱|男友|青梅|先婚后爱|病娇|阴湿男鬼",
    re.I,
)


def classify_track(title, answer=""):
    """按标题（必要时辅以前 80 字摘要）归入 9 大精细赛道。

    关键设计：
      - 「现实心理悬疑」与「恐怖灵异」彻底分桶；
      - 「清醒大女主」「职场爽文」「都市轻奇幻」从旧「其他」大杂烩中独立出来；
      - 「古言权谋」「双男主」保留为已验证爆款辅赛道。
    """
    t = str(title or "").strip()[:140]
    if not t:
        return "其他故事"
    # 1. 双男主（高辨识专用赛道）
    if _BL_RE.search(t):
        return "双男主"
    # 2. 职场/行业写实爽文
    if _WORKPLACE_RE.search(t):
        return "职场爽文"
    # 3. 现实心理悬疑 vs 恐怖灵异（严防鬼故事混入现实悬疑！）
    has_horror = bool(_PURE_HORROR_RE.search(t))
    has_real_scene = bool(_REALISTIC_SUSPENSE_SCENE_RE.search(t))
    has_twist = bool(_SUSPENSE_TWIST_RE.search(t))
    # 特殊口癖：「阴湿男鬼味」配「男主/文」属于言情/双男主人设，不判恐怖灵异
    if "阴湿男鬼" in t and re.search(r"男主|文|恋爱|甜|虐", t):
        has_horror = False
    if has_horror and not has_real_scene:
        return "恐怖灵异"
    if has_real_scene and has_twist:
        return "现实心理悬疑"
    # 4. 都市轻奇幻 / 微脑洞
    if _URBAN_FANTASY_RE.search(t) and not _ANCIENT_RE.search(t):
        return "都市轻奇幻"
    # 5. 古言权谋（古代背景清醒女主也归古言权谋，避免冲淡现言大女主）
    if _ANCIENT_RE.search(t):
        return "古言权谋"
    # 6. 清醒大女主 / 反套路现实情感
    if _CLEARMIND_FEMALE_RE.search(t):
        return "清醒大女主"
    # 7. 纯悬疑/反转/推理（不含鬼怪词）归入「现实心理悬疑」
    if has_twist and not has_horror:
        return "现实心理悬疑"
    if has_horror:
        return "恐怖灵异"
    # 8. 情感虐甜
    if _ROMANCE_RE.search(t):
        return "情感虐甜"
    # 9. 兜底参考摘要（仅当标题极其泛化如「有哪些停不下来的故事？」时轻度辅助）
    if answer:
        head = str(answer).strip()[:120]
        if _WORKPLACE_RE.search(head):
            return "职场爽文"
        if _ANCIENT_RE.search(head):
            return "古言权谋"
    return "其他故事"


# ------------------------------------------------------------
# 2. 升级版选题准入（显式故事词 + 现实向强冲突复合匹配）
# ------------------------------------------------------------

# 明确非故事问答防火墙（仅拦截走复合匹配的自然问句，不影响显式带「小说/故事」的合法题）
_NON_STORY_QA_RE = re.compile(
    r"如何评价|怎么评价|怎么看待|选购|测评|推荐一款|推荐个|教程|学python|编程|代码|"
    r"手机|电脑|显卡|汽车|房价|股票|基金|考研|高考|公务员|体检|吃什么药|治什么病|"
    r"战争|国际局势|选举|gdp|财报",
    re.I,
)

# 四大现实/脑洞高转化自然问句复合模式（解决旧白名单漏掉真爆款问题）
_NATURAL_STORY_PATTERNS = (
    # 现实婚姻/家庭/邻里/老宅心理悬疑
    (
        re.compile(
            r"枕边人|老公|丈夫|妻子|老婆|婆婆|婆家|原生家庭|老宅|小区|邻居|合租|出租屋|"
            r"行车记录仪|监控|聊天记录|亲子鉴定|遗嘱|日记|婚房|室友",
            re.I,
        ),
        re.compile(
            r"秘密|细思恐极|反常|异常|反转|真相|惊魂|不对劲|怪事|怪谈|经历|往事|毛骨悚然",
            re.I,
        ),
    ),
    # 反套路现实情感 / 清醒大女主反击
    (
        re.compile(
            r"出轨|小三|白月光|离婚|婚内|原生家庭|重男轻女|渣男|前任|未婚夫|婆家|相亲|"
            r"怀孕|独自带娃|恋爱脑|大女主",
            re.I,
        ),
        re.compile(
            r"清醒|反击|反杀|不回头|翻盘|手撕|打脸|醒悟|断舍离|止损|逆袭|狠招|结局|报复|爽",
            re.I,
        ),
    ),
    # 职场/行业写实反杀爽文
    (
        re.compile(
            r"职场|同事|领导|上司|老板|大厂|抢功|抢方案|背锅|pua|裁员|试用期|"
            r"审计|医生|教师|律所|体制内|实习生",
            re.I,
        ),
        re.compile(
            r"反击|反杀|逆袭|翻盘|打脸|内幕|秘事|爽|掀桌|绝地|陷阱|穿小鞋|整顿|辞职",
            re.I,
        ),
    ),
    # 都市轻奇幻 / 微脑洞设定
    (
        re.compile(
            r"当铺|典当|旧物|古董|怀表|电梯|便利店|人生重来|重来一次|读心|弹幕|神秘规则|许愿",
            re.I,
        ),
        re.compile(
            r"记忆|开口|说话|代价|心愿|遗憾|重来|复仇|秘密|规则|能力|寿命|交易|典当",
            re.I,
        ),
    ),
)

_DIRECT_STORY_PHRASE_RE = re.compile(
    r"规则怪谈|细思恐极|神反转|神转折|人间清醒|不恋爱脑|婚内反击|职场逆袭|微奇幻|轻奇幻",
    re.I,
)


def matches_story_topic(title, *, include_keywords=None, exclude_keywords=None):
    """判定标题是否属于可创作知乎故事的合格题目。

    - 命中黑名单（书单/教程/变现等）直接 False；
    - 命中显式故事关键词（STORY_INCLUDE_KEYWORDS）直接 True；
    - 开启现实向拓展（TOPIC_REALISTIC_FILTER_ENABLE）后，命中「场景×冲突/反转」
      复合模式且未命中非故事问答防火墙，同样放行（提取端仍有 ≥1200 字叙事参考门禁兜底）。
    """
    t = str(title or "").strip()
    if not t:
        return False
    if include_keywords is None or exclude_keywords is None:
        from config.story import STORY_EXCLUDE_KEYWORDS, STORY_INCLUDE_KEYWORDS
        if include_keywords is None:
            include_keywords = STORY_INCLUDE_KEYWORDS
        if exclude_keywords is None:
            exclude_keywords = STORY_EXCLUDE_KEYWORDS

    if any(kw in t for kw in exclude_keywords):
        return False
    if any(kw in t for kw in include_keywords):
        return True

    try:
        from config import story as story_config
        realistic_on = bool(getattr(story_config, "TOPIC_REALISTIC_FILTER_ENABLE", True))
    except Exception:
        realistic_on = True
    if not realistic_on:
        return False
    if _NON_STORY_QA_RE.search(t):
        return False
    if _DIRECT_STORY_PHRASE_RE.search(t):
        return True
    return any(p1.search(t) and p2.search(t) for p1, p2 in _NATURAL_STORY_PATTERNS)


# ------------------------------------------------------------
# 3. 赛道战略权重 + 近期台账防连发冷却 + 批次多样性
# ------------------------------------------------------------

def strategy_enabled() -> bool:
    try:
        from config import story as story_config
        return bool(getattr(story_config, "TOPIC_TRACK_STRATEGY_ENABLE", True))
    except Exception:
        return True


def track_weight(track: str) -> float:
    """返回赛道战略乘数（可在 config/story.py::TOPIC_TRACK_WEIGHTS 调整）。"""
    if not strategy_enabled():
        return 1.0
    try:
        from config import story as story_config
        weights = getattr(story_config, "TOPIC_TRACK_WEIGHTS", None)
    except Exception:
        weights = None
    table = weights if isinstance(weights, dict) else DEFAULT_TRACK_WEIGHTS
    try:
        val = float(table.get(track, DEFAULT_TRACK_WEIGHTS.get(track, 1.0)))
    except (TypeError, ValueError):
        val = 1.0
    return max(0.1, min(2.0, val))


def load_recent_published_tracks(limit: int = 12) -> list[str]:
    """从 topic_ledger 读取最近 N 篇真实创作/发布记录的赛道序列（旧→新）。

    跳过仅用于跳题去重的 unanswerable / manual 记录，防止被跳过的旧题污染冷却计数。
    """
    try:
        from core import topic_ledger
        rows = list(topic_ledger._iter_recent_records(max_age_days=30))
    except Exception:
        return []
    tracks = []
    for rec in rows:
        source = str(rec.get("source") or "").strip().lower()
        if source in ("manual", "unanswerable", "deleted", "skipped"):
            continue
        t = str(rec.get("q_track") or "").strip()
        if not t:
            t = classify_track(rec.get("title") or "")
        tracks.append(t)
    return tracks[-max(1, int(limit)):]


def track_cooldown_multiplier(track: str, recent_tracks: list[str] | None = None) -> float:
    """基于近期真实发布记录计算防同质化冷却乘数。

    规则：
      1. 恐怖灵异严格限频：近 10 篇已出现 ≥1 次 → 0.35×（与 0.45 权重叠加≈0.16×，
         把纯鬼故事严格控制在约 ≤10% 偶发占比）；
      2. 其他赛道连发冷却：
         - 连续 2 篇同赛道 → 0.50×；
         - 上 1 篇同赛道 → 0.72×；
      3. 近 12 篇占比上限（样本 ≥6 篇生效，不针对「其他故事」）：
         - 占比 ≥33%（≥4/12）→ 0.55×；
         - 占比 ≥25%（≥3/12）→ 0.78×；
      4. 四大主攻核心赛道冷启动探索奖励：
         - 近 8 篇（样本 ≥4 篇）内 0 次出现 → 1.12×，促使四大黄金赛道自然轮动。
    """
    if not strategy_enabled():
        return 1.0
    try:
        from config import story as story_config
        if not getattr(story_config, "TOPIC_GENRE_COOLDOWN_ENABLE", True):
            return 1.0
    except Exception:
        pass

    history = list(recent_tracks) if recent_tracks is not None else load_recent_published_tracks(12)
    if not history:
        return 1.0

    mult = 1.0
    if track in DEMOTED_TRACKS:
        last10 = history[-10:]
        if sum(1 for x in last10 if x == track) >= 1:
            return 0.35
        return 1.0

    if track != "其他故事":
        if len(history) >= 2 and history[-1] == track and history[-2] == track:
            mult *= 0.50
        elif history[-1] == track:
            mult *= 0.72

        if len(history) >= 6:
            share = sum(1 for x in history if x == track) / len(history)
            if share >= 0.33:
                mult *= 0.55
            elif share >= 0.25:
                mult *= 0.78

    if track in CORE_TRACKS and len(history) >= 4:
        last8 = history[-8:]
        if track not in last8:
            mult *= 1.12

    return round(max(0.20, min(1.25, mult)), 4)


def candidate_strategy_multiplier(title: str, *, recent_tracks: list[str] | None = None,
                                  answer: str = "") -> tuple[str, float, float, float]:
    """返回 (track, track_w, cooldown_w, combined_w)。"""
    track = classify_track(title, answer=answer)
    tw = track_weight(track)
    cw = track_cooldown_multiplier(track, recent_tracks=recent_tracks)
    return track, tw, cw, round(tw * cw, 4)


def diversify_batch(candidates: list[dict], count: int, *,
                    max_per_track: int = 2, max_horror: int = 1) -> list[dict]:
    """在已按策略分排好序的候选池里挑选前 count 个，避免单批被同一赛道霸屏。

    - 第一轮按分依次挑入：普通赛道每批最多 max_per_track 个，恐怖灵异最多 max_horror 个；
    - 若凑不足 count 个，第二轮按剩余顺序回填，绝不丢弃可用候选。
    """
    if not candidates or count <= 0:
        return []
    if not strategy_enabled() or len(candidates) <= 1:
        return list(candidates[:count])

    picked = []
    deferred = []
    counts: dict[str, int] = {}
    for item in candidates:
        track = item.get("track") or classify_track(item.get("title") or "")
        cap = max_horror if track in DEMOTED_TRACKS else max_per_track
        if counts.get(track, 0) < cap:
            picked.append(item)
            counts[track] = counts.get(track, 0) + 1
            if len(picked) >= count:
                return picked
        else:
            deferred.append(item)

    need = count - len(picked)
    if need > 0 and deferred:
        picked.extend(deferred[:need])
    return picked
