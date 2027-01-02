"""从本地近期稿件提取高置信人名，为写作提示提供避重复名单。"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from stat import S_ISREG

from core import paths


# 只匹配单字姓，已排除大量兼作动词、介词或常用名词的字。
_SURNAMES = (
    "赵钱孙李周吴郑王冯陈卫蒋沈韩杨朱秦许何吕施张孔曹严华金魏陶姜"
    "戚谢邹喻柏窦章苏潘葛范彭鲁韦马方俞任袁柳史唐费廉薛雷贺倪汤殷"
    "罗毕郝安傅齐康伍余顾孟黄穆萧尹姚邵汪祁狄戴宋庞熊纪舒董梁杜阮"
    "闵贾娄江郭梅盛林钟徐邱骆高夏蔡田樊胡凌霍虞柯卢裘邓郁崔吉龚程"
    "邢裴陆靳侯宁厉刘詹叶黎薄白乔谭申燕浦温庄晏慕楚"
)
_SURNAME_RE = re.compile("[" + _SURNAMES + "]")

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

# 以匹配范围内的姓氏开头的普通词。三字候选也要核对前两个字。
_NON_NAME_WORDS = frozenset({
    "周岁", "周围", "周末", "周年", "周期", "周边", "周身", "周旋", "张开",
    "张望", "张罗", "马上", "马车", "马路", "白天", "白色", "白白", "白发",
    "叶子", "叶片", "安静", "安全", "安排", "安慰", "安心", "康复", "黄色",
    "黄昏", "黄金", "高兴", "高声", "高大", "高级", "高处", "高山", "林中",
    "林子", "林间", "林场", "江边", "江水", "江南", "江面", "严肃", "严厉",
    "严重", "严密", "白雾", "白光", "白云", "雷声", "雷雨", "许多", "许可",
    "许诺", "何必", "何况", "何时", "何处", "何事", "李子", "王府", "王宫",
    "王子", "王牌", "王位", "王国", "王朝", "谢意", "谢谢", "白纸", "白饭",
    "白酒", "白水", "黄了", "金光", "金色", "金钱", "金额", "余下", "余地",
    "余光", "方可", "方案", "方法", "方向", "方式", "方便", "方面", "高手",
    "高烧", "高温", "高速", "高跟", "夏装", "夏天", "钟声", "钟表", "雷同",
    "林外", "齐国", "楚国", "燕国", "秦国", "韩国", "赵国", "魏国", "吴国",
    "宋国", "唐朝", "苏醒", "苏州", "苏打", "黄泉", "顾及", "顾客", "顾不",
    "白领", "白金", "白银", "胡说", "胡闹", "胡来", "胡扯", "陈述", "陈旧",
    "陈列", "陈设", "王法", "王道", "金黄", "黄土", "高原", "高个",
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


def _candidates(text):
    """至少一次有合适的前置语境才纳入统计。"""
    for match in _SURNAME_RE.finditer(text):
        start = match.start()
        if start and _is_cjk(text[start - 1]) and text[start - 1] not in _NAME_BEFORE_CHARS:
            continue
        for width in (2, 3):
            token = text[start:start + width]
            if len(token) < width or any(not _is_cjk(c) or c in _BAD_NAME_CHARS for c in token[1:]):
                break
            if token in _NON_NAME_WORDS or (width == 3 and token[-1] in _TRAILING_NOISE_CHARS):
                break
            if not token.endswith(_NON_NAME_SUFFIXES):
                yield token


def _extract_name_counts(text):
    """两遍扫描。候选入选后统计全文的不重叠命中，包括第一次符合语境之前的。"""
    if not isinstance(text, str) or not text:
        return {}
    candidates = set(_candidates(text))
    if not candidates:
        return {}
    counts, strong, organizations = Counter(), Counter(), Counter()
    last_end = {}
    for match in _SURNAME_RE.finditer(text):
        start = match.start()
        for end in (start + 2, start + 3):
            if end > len(text):
                break
            token = text[start:end]
            if token not in candidates or start < last_end.get(token, 0):
                continue
            last_end[token] = end
            counts[token] += 1
            if text.startswith(_ORG_FOLLOW_WORDS, end):
                organizations[token] += 1
            if end == len(text) or not _is_cjk(text[end]) or text[end] in _NAME_FOLLOWERS:
                strong[token] += 1

    people = {name: n for name, n in counts.items()
              if strong[name] >= 2 and organizations[name] * 2 < n}
    # 例如「陆明」的七成以上出现都在「陆明舟」等三字名中，则剔除截断的前缀。
    prefixes = Counter()
    for name, n in people.items():
        if len(name) == 3:
            prefixes[name[:2]] += n
    return {name: n for name, n in people.items() if prefixes[name] < n * 0.7}


def extract_character_names(text):
    """按频次降序。同频沿用首次出现顺序，位置相同时短名在先。"""
    counts = _extract_name_counts(text)
    return sorted(counts, key=counts.get, reverse=True)


def recent_character_names(output_dir=None, max_files=12, limit=8):
    """取最近稿件的核心人名，依次按出现篇数、总频次、时间新近度排序。"""
    try:
        max_files, limit = int(max_files), int(limit)
        if max_files <= 0 or limit <= 0:
            return []
        base = Path(paths.data("output") if output_dir is None else output_dir)
        files = []
        for path in base.glob("story_*.md"):
            try:
                info = path.stat()
            except OSError:  # 枚举后另一任务移走了这一个文件
                continue
            if S_ISREG(info.st_mode):
                files.append((info.st_mtime, path))
        files.sort(key=lambda pair: pair[0], reverse=True)
    except (TypeError, ValueError, OverflowError, OSError):
        return []

    file_counts, total_freq, first_seen = Counter(), Counter(), {}
    for index, (_, path) in enumerate(files[:max_files]):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for name, count in _extract_name_counts(text).items():
            file_counts[name] += 1
            total_freq[name] += count
            first_seen.setdefault(name, index)
    return sorted(file_counts, key=lambda name: (
        -file_counts[name], -total_freq[name], first_seen[name], name,
    ))[:limit]
