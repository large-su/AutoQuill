# ============================================================
# core/topic_strategy.py — 知乎故事赛道分类标签（纯分析与写作提示）
#
# 架构定位（v6.7.0 职责收敛）：
#   - 本模块仅提供 classify_track()，用于：
#       1. core/story_studio.py::_genre_craft_cue() 注入对应题材写作锚点；
#       2. core/topic_ledger.py / core/feedback_loop.py 做分赛道复盘统计。
#   - 严禁参与选题准入、加权或排序：选题决策统一由
#     core/topic_selector.py 的「多源召回 → 回答实证 → 机会排序」负责。
# ============================================================

from __future__ import annotations

import re

# 纯鬼怪/恐怖/灵异信号（独立拆出，便于统计看板与写作锚点区分现实心理悬疑）
_PURE_HORROR_RE = re.compile(
    r"鬼故事|灵异|恐怖|撞鬼|闹鬼|厉鬼|女鬼|男鬼|阴间|冥婚|赶尸|降头|邪祟|"
    r"邪门|邪性|毛骨悚然|民俗恐怖|招魂|驱魔|僵尸|诡异民间|民间怪谈|午夜惊魂",
    re.I,
)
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
_BL_RE = re.compile(r"双男主|耽美|同性|纯爱|\bbl\b|攻受", re.I)
_WORKPLACE_RE = re.compile(
    r"职场|同事|领导|上司|老板|大厂|抢功|抢方案|背锅|pua|裁员|试用期|"
    r"审计|投行|律所|体制内|实习生|辞职|升职|工位|公司内幕|行业内幕|"
    r"医生.*(?:内幕|反杀|爽文|故事)|教师.*(?:内幕|反杀|爽文|故事)|职场.*(?:爽文|故事|反击|反杀|逆袭)",
    re.I,
)
_URBAN_FANTASY_RE = re.compile(
    r"轻奇幻|微奇幻|微脑洞|脑洞|当铺|典当|记忆交换|旧物.*(?:说话|开口)|"
    r"物品.*(?:说话|开口)|有限重生|重来一次|人生重来|倒计时|读心|弹幕|"
    r"系统文|系统|奇幻|穿书|重生|重来一世|再来一世|重新活|异能|交换心愿|"
    r"神秘规则|末世|科幻|仙侠|玄幻|修仙|修真|平行世界",
    re.I,
)
_ANCIENT_RE = re.compile(
    r"古言|古代|古风|宫斗|宅斗|侯府|王府|嫡女|庶女|贵女|太子|王爷|皇帝|"
    r"后宫|朝堂|贵妃|和亲|替嫁|穿越.*(?:古|宫|侯|王|嫡|庶)",
    re.I,
)
_CLEARMIND_FEMALE_RE = re.compile(
    r"人间清醒|不恋爱脑|清醒.*(?:女主|大女主|女子|反击|文|故事)|"
    r"(?:女主|大女主).*(?:清醒|爽|狠|反击|反杀|翻盘|敢作敢当|绝不委屈|不回头|醒悟)|"
    r"大女主|扮猪吃虎|恶女|婚内反击|离婚反杀|手撕(?:渣男|白月光|绿茶|小三)|"
    r"独自带娃|未婚先孕|不回头|原生家庭.*(?:断舍离|翻盘|反击|摆脱|救赎)|"
    r"(?:出轨|背叛|小三|白月光|重男轻女).*(?:清醒|反击|反杀|翻盘|打脸|止损|爽)|"
    r"(?:大快人心|上头|停不下来|解气).*爽文|爽文|复仇文|救赎文|逆袭",
    re.I,
)
_ROMANCE_RE = re.compile(
    r"甜文|甜宠|小甜饼|高甜|齁甜|虐文|追妻|火葬场|破镜重圆|暗恋|"
    r"现言|霸总|总裁|豪门|恋爱|男友|青梅|先婚后爱|病娇|阴湿男鬼",
    re.I,
)


def classify_track(title, answer=""):
    """按标题（必要时辅以前 120 字摘要）归入 9 大精细赛道（仅作标签与写作锚点）。"""
    t = str(title or "").strip()[:140]
    if not t:
        return "其他故事"
    if _BL_RE.search(t):
        return "双男主"
    if _WORKPLACE_RE.search(t):
        return "职场爽文"
    has_horror = bool(_PURE_HORROR_RE.search(t))
    has_real_scene = bool(_REALISTIC_SUSPENSE_SCENE_RE.search(t))
    has_twist = bool(_SUSPENSE_TWIST_RE.search(t))
    if "阴湿男鬼" in t and re.search(r"男主|文|恋爱|甜|虐", t):
        has_horror = False
    if has_horror and not has_real_scene:
        return "恐怖灵异"
    if has_real_scene and has_twist:
        return "现实心理悬疑"
    if _URBAN_FANTASY_RE.search(t) and not _ANCIENT_RE.search(t):
        return "都市轻奇幻"
    if _ANCIENT_RE.search(t):
        return "古言权谋"
    if _CLEARMIND_FEMALE_RE.search(t):
        return "清醒大女主"
    if has_twist and not has_horror:
        return "现实心理悬疑"
    if has_horror:
        return "恐怖灵异"
    if _ROMANCE_RE.search(t):
        return "情感虐甜"
    if answer:
        head = str(answer).strip()[:120]
        if _WORKPLACE_RE.search(head):
            return "职场爽文"
        if _ANCIENT_RE.search(head):
            return "古言权谋"
    return "其他故事"
