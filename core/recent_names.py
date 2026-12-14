# ============================================================
# core/recent_names.py — 跨篇人名防撞（纯本地，零网络、零模型调用）
#
# 从本账号近期已生成的稿件里提取高置信虚构人名，供下一次生成 prompt
# 追加「近期已用过的名字，本篇尽量换新」提示，避免主页连篇撞名。
# 只做保守的本地启发式：宁少提，不把普通词/称谓提成名字。
# ============================================================

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from core import paths


# 常见中文单字姓氏（剔除高频虚词/代词/动词陷阱字，如 那/干/都/和/于/向/后/全/经/解/通/步/云/水/山/车 等）
_SURNAMES = (
    "赵钱孙李周吴郑王冯陈卫蒋沈韩杨朱秦许何吕施张孔曹严华金魏陶姜"
    "戚谢邹喻柏窦章苏潘葛范彭鲁韦马方俞任袁柳史唐费"
    "廉薛雷贺倪汤殷罗毕郝安傅齐康伍余顾孟黄"
    "穆萧尹姚邵湛汪祁狄戴宋庞熊纪舒屈项祝董梁杜阮"
    "蓝闵季贾路娄江郭梅盛林钟徐邱骆高夏蔡田樊胡凌霍虞"
    "柯卢莫裘干邓郁洪左石崔吉龚程邢裴陆"
    "翁荀惠甄曲芮储靳段巫焦巴侯秋伊"
    "宁仇厉刘詹叶黎薄宿白怀索卓屠蒙池乔"
    "胥苍闻翟谭贡姬申冉雍桑桂牛扈燕冀浦尚温"
    "庄晏柴阎慕连艾向楚霍厉祁季薄"
)
# 移除仍可能造成误伤的高频单字动词/介词（干/向/连/尚/闻/路/江/白/高/金/黄等保留真实大姓，仅去除 干/向/连/尚/闻/路/马/牛/水/山 等超高歧义词头）
_SURNAMES = "".join(
    ch for ch in dict.fromkeys(_SURNAMES)
    if ch not in frozenset("干向连尚闻路牛巴曲段焦湛屈祝项蓝季麻莫洪左石翁荀惠甄芮储巫秋伊仇宿怀索卓屠蒙池胥苍翟贡姬冉雍桑桂扈冀艾柴阎")
)
_SURNAME_SET = frozenset(_SURNAMES)
_SURNAME_RE = re.compile("[" + "".join(sorted(_SURNAME_SET)) + "]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 人名中几乎不会出现的虚词/助词/量词/时间陷阱字（首字为姓氏，只检查后续字）
_BAD_NAME_CHARS = frozenset(
    "的了着过是在把被让给向对从到就都也很又再才只还便却并而且但如若此因所么呢吗吧啊呀哦嗯嘛"
    "这那哪谁为以于之其们个些天年月日次里外上下前后中内边头面处位种样件条张只双群排堆点半"
    "全整每各某另别他她它我你您不没无非未莫勿休可能要敢肯愿应该须需太最更越挺蛮颇甚极"
)

# 3 字候选中常见的尾随动作/对话词，避免「周衍说」被当成 3 字人名
_TRAILING_NOISE_CHARS = frozenset(
    "说道问答笑哭笑看听想望盯瞧瞥走跑跳来去回站坐躺起转点摇叹愣沉默喊叫骂念读低轻忙把被"
    "眼手脸心身嘴头脚肩背")

# 明确不是人名的普通词、称谓、时间/地点/官职词（含需求清单里的全部示例）
_NON_NAME_WORDS = frozenset({
    # —— 需求明确列出的排除词 ——
    "我们", "你们", "他们", "她们", "它们", "咱们", "自己", "什么", "时候",
    "姑娘", "小姐", "夫人", "公子", "先生", "医生", "老师", "老板", "父母",
    "父亲", "母亲", "哥哥", "姐姐", "弟弟", "妹妹", "婆婆", "老公", "老婆",
    "男主", "女主", "大家", "别人", "今天", "明天", "昨天", "如今", "现在",
    "然后", "可是", "但是", "因为", "所以", "如果", "虽然", "或者", "怎么",
    "为什么", "知道", "觉得", "看见", "听到", "说道", "问道", "笑道", "看着",
    "起身", "转身", "点头", "摇头", "沉默",
    # —— 姓氏开头的高频普通词 ——
    "明白", "明显", "明亮", "明明", "明月", "明日", "周岁", "周围", "周末",
    "周年", "周期", "周边", "周身", "周旋", "张开", "张望", "张罗", "马上",
    "马车", "马路", "白天", "白色", "白白", "白发", "石头", "石桥", "石灰",
    "叶子", "叶片", "文字", "文章", "文明", "文书", "文人", "关于", "关系",
    "关注", "关心", "关键", "关上", "关门", "向来", "向前", "向后", "向往",
    "后来", "后面", "后悔", "后代", "古人", "古代", "古老", "容易", "容器",
    "安静", "安全", "安排", "安慰", "安心", "康复", "健康", "快乐", "乐于",
    "乐园", "和平", "和气", "和好", "平静", "平常", "平时", "平凡", "平分",
    "黄色", "黄昏", "黄金", "高兴", "高声", "高大", "高级", "高处", "高山",
    "林中", "林子", "林间", "林场", "江边", "江水", "江南", "江面", "河边",
    "河南", "河北", "河东", "山脚", "山顶", "山谷", "山间", "水边", "水声",
    "水汽", "水杯", "车门", "车灯", "车窗", "房租", "房间", "房门", "房东",
    "严肃", "严厉", "严重", "严密", "白雾", "白光", "白云", "蓝天", "蓝色",
    "雷声", "雷雨", "雪白", "雪花", "头发", "头上", "头皮", "肩膀", "身边",
    "身上", "身后", "身前", "眼中", "眼睛", "眼里", "眼泪", "嘴角", "嘴上",
    "脸上", "脸色", "心里", "心中", "心情", "心底", "名声", "名字", "名片",
    "命运", "命中", "许多", "许可", "许诺", "何必", "何况", "何时", "何处",
    "何事", "李子", "西瓜", "东西", "东风", "东方", "东南", "东北", "王府",
    "王宫", "王子", "王牌", "王位", "王国", "王朝", "王国", "谢意", "谢谢",
    "毛病", "毛毯", "白色", "白纸", "白饭", "白酒", "白水", "黄金", "黄了",
    "金光", "金色", "金钱", "金额", "石头", "石桌", "石子", "余下", "余地",
    "余光", "余光", "方可", "方案", "方法", "方向", "方式", "方便", "方面",
    "高处", "高手", "高兴", "高烧", "高温", "高速", "高跟", "夏装", "夏天",
    "秋季", "秋天", "春风", "春天", "春秋", "阳光", "阳台", "阴天", "阴间",
    "钟声", "钟表", "铃声", "雷同", "雾气", "雾水", "林外", "齐国", "楚国",
    "燕国", "秦国", "韩国", "赵国", "魏国", "吴国", "越国", "宋国", "唐朝",
    "汉代", "苏醒", "苏州", "苏打", "茅台", "茅台", "常常", "常年", "常事",
    "常常", "黄泉", "黑板", "黑暗", "黑色", "黑夜", "阶段", "段落", "措施",
    "故事", "故意", "故乡", "顾及", "顾客", "顾不", "白领", "白金", "白银",
    "明说", "胡说", "胡闹", "胡来", "胡扯", "陈述", "陈旧", "陈列", "陈设",
    "王法", "王道", "白色", "银白", "金黄", "黄土", "高原", "高手", "高个",
})

# 人名前一个字若是汉字，通常出现在动词/介词/助词之后（避免「行李」里
# 的「李」被当成人名起点）。前字是标点/空白/引号时不受此限制。
_NAME_BEFORE_CHARS = frozenset(
    "了着过的是在有和与跟同对向把被让给叫喊问看听望见找等带拉推抱拍爱恨想"
    "陪伴随帮替为从到就都也又才还却便正刚已曾说道问答笑哭笑骂念读写认知遇"
    "撞瞥盯瞧扶拦挡接递拿放握搂牵站坐躺起转走跑跳来去回住拥亲"
)

# 以姓氏字开头、但显然是称谓/身份/处所/机构/复合普通词的后缀
_NON_NAME_SUFFIXES = (
    "家", "氏", "府", "宫", "国", "朝", "位", "爷", "叔", "姨", "哥", "姐",
    "弟", "妹", "总", "经理", "老板", "医生", "老师", "师傅", "先生", "小姐",
    "夫人", "姑娘", "太太", "大人", "公子", "将军", "大夫", "执事", "掌柜",
    "管事", "嬷嬷", "太医", "娘娘", "公主", "王爷", "世子", "尚书", "太监",
    "丫鬟", "侍卫", "警官", "律师", "院长", "主任", "教授", "学长", "学姐",
    "学妹", "师兄", "师姐", "师父", "班长", "队长", "总管", "总裁", "秘书",
    "助理", "他们", "她们", "它们", "我们", "你们", "自己", "什么的", "时候",
    "以后", "以前", "之间",
)

# 机构/地名尾随词：若候选后紧接这些字，视为公司/机构名而非人名
_ORG_FOLLOW_WORDS = (
    "科技", "集团", "资本", "公司", "银行", "医院", "学校", "大学", "中学",
    "小学", "学院", "酒楼", "茶馆", "药铺", "客栈", "书院", "钱庄",
)

# 紧跟在人名之后、很可能仍是正文/动作/对话的字符
_NAME_FOLLOWERS = frozenset(
    "说道问答笑哭笑看听想望盯瞧瞥走跑跳来去回站坐躺起转点摇叹愣沉喊叫骂念读"
    "低轻忙把被的了他她我你它也和跟对给向从眼手脸心身嘴头脚肩背推拉拿放握递"
    "抱拍抬垂靠退进醒睡死嫁娶应悄微连正又在已就却便还"
    "关开走跑跳飞来去回拿放推拉握递抱拍抬垂靠退进醒睡死嫁娶应掏翻拆撕接端"
    "捧倒喝吃咬擦洗穿脱戴披系解挂摆挡拦扶拽扯摔砸扔丢捡拾摸敲撞踢踩抓捏按"
    "压托扛背拖提举挥招指向冲扑逃追赶陪等候寻找带做作拿用玩念读唱跳哭笑"
)


def _is_cjk(ch):
    return bool(ch) and "\u4e00" <= ch <= "\u9fff"


def _candidate_ok(token):
    """筛掉普通词、称谓词和明显不是人名的候选。"""
    if len(token) not in (2, 3) or token[0] not in _SURNAME_SET:
        return False
    if not all(_is_cjk(ch) for ch in token):
        return False
    if any(ch in _BAD_NAME_CHARS for ch in token[1:]):
        return False
    if len(token) == 3 and token[-1] in _TRAILING_NOISE_CHARS:
        return False
    if token in _NON_NAME_WORDS or token[:2] in _NON_NAME_WORDS:
        return False
    if token.endswith(_NON_NAME_SUFFIXES):
        return False
    return True


def _in_name_context(text, start, end):
    """候选出现的位置是否像人名：对话前、动作主语/宾语或称谓位置。"""
    after = text[end] if end < len(text) else ""
    if not after or not _is_cjk(after):
        return True
    return after in _NAME_FOLLOWERS


def _extract_name_counts(text):
    """返回 {人名: 出现次数}，只保留高置信人名。"""
    if not isinstance(text, str) or not text.strip():
        return {}
    candidates = set()
    for match in _SURNAME_RE.finditer(text):
        start = match.start()
        if (start > 0 and _is_cjk(text[start - 1])
                and text[start - 1] not in _NAME_BEFORE_CHARS):
            continue
        for length in (2, 3):
            token = text[start:start + length]
            if len(token) == length and _candidate_ok(token):
                candidates.add(token)
    counts = {}
    for token in candidates:
        occurrences = list(re.finditer(re.escape(token), text))
        if len(occurrences) < 2:
            continue
        # 若多数出现位置紧接机构/地名后缀（如「云创科技」），不视为人名
        org_hits = sum(
            1 for item in occurrences
            if any(text[item.end():item.end() + len(w)] == w
                   for w in _ORG_FOLLOW_WORDS)
        )
        if org_hits * 2 >= len(occurrences):
            continue
        strong = sum(
            1 for item in occurrences
            if _in_name_context(text, item.start(), item.end())
        )
        if strong < 2:
            continue
        counts[token] = len(occurrences)
    # 若 2 字候选是同篇某个 3 字人名的前缀且大多数出现都落在该 3 字人名内，
    # 剔除截断的 2 字残片（例如同时存在「陆明舟」和「陆明」时只保留「陆明舟」）。
    three_char_names = [n for n in counts if len(n) == 3]
    for short_name in list(counts):
        if len(short_name) != 2:
            continue
        super_sum = sum(counts[long_name] for long_name in three_char_names
                        if long_name.startswith(short_name))
        if super_sum and super_sum >= counts[short_name] * 0.7:
            counts.pop(short_name, None)
    return counts


def extract_character_names(text):
    """从单篇中文故事提取高置信虚构人名（出现 >=2 次且位于人名语境）。

    返回按频次降序（同频按首次出现位置）排列的字符串列表；无则返回 []。
    """
    counts = _extract_name_counts(text)
    if not counts:
        return []
    return sorted(counts, key=lambda name: (-counts[name], text.find(name), name))


def recent_character_names(output_dir=None, max_files=12, limit=8):
    """读取最近稿件的核心人名，按出现篇数、总频次、时间新近度排序。

    output_dir 为 None 时读取 ``core.paths.data("output")`` 下最近的
    ``story_*.md``；目录不存在或读取异常静默返回 ``[]``。纯本地零调用。
    """
    try:
        max_files = int(max_files)
        limit = int(limit)
    except (TypeError, ValueError):
        return []
    if max_files <= 0 or limit <= 0:
        return []
    try:
        if output_dir is None:
            output_dir = paths.data("output")
        base = Path(output_dir)
        files = [p for p in base.glob("story_*.md") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        files = files[:max_files]
    except Exception:
        return []

    file_counts = Counter()
    total_freq = Counter()
    first_seen = {}
    for index, path in enumerate(files):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        counts = _extract_name_counts(text)
        for name, count in counts.items():
            file_counts[name] += 1
            total_freq[name] += count
            first_seen.setdefault(name, index)
    ranked = sorted(
        file_counts,
        key=lambda name: (-file_counts[name], -total_freq[name],
                          first_seen[name], name),
    )
    return ranked[:limit]
