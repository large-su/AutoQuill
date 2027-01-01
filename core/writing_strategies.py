"""Writing strategies use the current studio's common transport and quality checks.

The brief, built-in calibration passages below are from the original v7.0.1
and v7.1.0 story_studio.py. Only the planning styles need these examples.
"""
import re

from config import story as settings
from core.originality import mandated_opening_text
from core.story_length import resolve_studio_length_policy

PLANNED = ("v701", "v710")

_SAMPLES = {
    "ancient_sober": (
        "见到假千金的第一眼，我便知道自己争不过她。\n\n"
        "于是我没要侯府千金的头衔，只要了一处院落和薄银。\n\n"
        "让侯府容我在此温书，备考女官。\n\n"
        "侯府答应了。\n\n"
        "很长一段时间，我与侯府都相安无事。\n\n"
        "直到假千金的未婚夫为救她重伤昏迷。"
    ),
    "guagua_volt": (
        "侯府找来时。\n\n"
        "我正为了讹诈我哥哥，躺在地上口吐鸡血。\n\n"
        "我哥吓得拼命摇晃我：「别死啊！钱藏在桃树下的罐子里，都给你！」\n\n"
        "我噌地蹿出去刨坑找钱。\n\n"
        "来接人的嬷嬷目瞪口呆：「也许是找错了。」"
    ),
    "taihou_volt": (
        "我和死对头在宫里斗得你死我活。\n\n"
        "她咽气前，却把孩子托孤给了我。\n\n"
        "我大为震撼，不禁发出反派笑声。\n\n"
        "「本宫最喜欢的，就是母债子偿。」\n\n"
        "宫门口阴着脸的小豆丁僵在原地。"
    ),
    "modern_snark": (
        "为了报复我姐。\n\n"
        "我强取豪夺了她的白月光。\n\n"
        "但那人长得俊、嘴极毒，总把我弄哭。\n\n"
        "「这是猪圈吗？没钱能不能别搞囚禁。」\n\n"
        "「真不行拿我的卡去买个大平层吧，住这儿我得心理抑郁。」"
    ),
    "minimal_bite": (
        "我从小就阴。\n\n"
        "小学时，爸妈要单独带弟弟去旅游。\n\n"
        "临出门，我把妈妈的手机混进脏衣服，丢进了洗衣机。\n\n"
        "手机泡汤了，旅行也是。"
    ),
    "jiangjun_sweet": (
        "京城所有男人的守宫砂，我都能瞧见。\n\n"
        "若是碰上一碰，还能瞧见他们初次圆房的情形。\n\n"
        "及笄后，阿娘替我相看了一圈青年才俊，个个都没了守宫砂。\n\n"
        "剩下那个，是与我自幼不对付的少年将军。\n\n"
        "我趁他不备摸了摸他的手腕。\n\n"
        "眼前浮现出那位不可一世的少年将军抱着我的腰红眼哀求：「夫人，你亲亲我。」\n\n"
        "我吓得缩回手，他却一脸嫌弃：「有病？摸我做什么？」"
    ),
    "fuyun_flip": (
        "穿到古代后，我想方设法弄了个书生做未婚夫。\n\n"
        "我给自己规划了稳妥路线：辅佐夫君，经商攒钱，防他变心。\n\n"
        "未婚夫争气考中秀才，我也成了全村最让人羡慕的姑娘。\n\n"
        "我原想最好的结局不过是做诰命夫人。\n\n"
        "直到我在河边洗衣时，天上飞过一个仙人。\n\n"
        "原来我穿的是修仙世界。\n\n"
        "那我还装什么贤良？"
    ),
    "shechu_yandere": (
        "刚上大学那会儿，我追到了万人迷校草。\n\n"
        "因为太喜欢他，偏执病娇人格疯狂顶号，天天连环查岗，连送他的项链里都藏着定位器。\n\n"
        "他被盯得受不了，隔三差五提分手，每次都被我缠得红眼认错。\n\n"
        "直到毕业后，我成了一名普通社畜。\n\n"
        "他故意提公司女下属表白想气我，我刚要起身查手机，腰猛地闪了一下。\n\n"
        "我忽然清醒了：「哦，那我们需要分手吗？」\n\n"
        "正准备控诉我占有欲太强的男人瞬间哑了声，脸色煞白。"
    ),
    "zhuolu_agency": (
        "我从小就爱骗人。\n\n"
        "小弟头回吃鸡子时，我骗他说鸡子黄难吃，从此他的鸡子黄就归了我。\n\n"
        "后来我在后山碰上个瞎眼乞丐。\n\n"
        "一瓢水，一颗鸡子黄。\n\n"
        "我与他做了笔交易，让他假扮算命先生，骗我爹娘说我命贵。\n\n"
        "这天，我替自己骗来了个读书机会。"
    ),
    "mingyue_hook": (
        "父亲出事、侯府抄家。\n\n"
        "祖母请觉空大师为全家指一条活路。\n\n"
        "大师将手指向了我：「她命格特殊，想办法送进宫里。」\n\n"
        "母亲大喜：「明月可是凤命加身？」\n\n"
        "觉空大师沉默良久，缓缓开口：\n\n"
        "「她将是帝王一生最为爱重之人。」"
    ),
}


def _opening_examples(strategy, title):
    """7.0 contrasts subject matter; 7.1 also matches the intended emotion."""
    comedy = re.search(r"沙雕|搞笑|爆笑|大病|发疯|钝感", title)
    sweet = re.search(r"甜|不虐|联姻|青梅竹马|双男主|耽美", title)
    ancient = re.search(r"古言|古代|宫斗|宅斗|权谋|侯府|王爷|将军|皇上|娘娘|贵妃|换嫁", title)
    if strategy == "v701":
        if comedy:
            return "guagua_volt", "taihou_volt"
        if sweet:
            return "guagua_volt", "minimal_bite"
        if ancient or re.search(r"女配|千金", title):
            return "modern_snark", "minimal_bite"
        return "ancient_sober", "modern_snark"
    if ancient:
        return "shechu_yandere", "fuyun_flip"
    if re.search(r"病娇|强制爱|偏执", title):
        return "jiangjun_sweet", "mingyue_hook"
    if sweet:
        return "jiangjun_sweet", "guagua_volt"
    if comedy:
        return "guagua_volt", "fuyun_flip"
    if re.search(r"爽文|大女主|炮灰|女配|真假千金|打脸|清醒", title):
        return "zhuolu_agency", "fuyun_flip"
    return "mingyue_hook", "zhuolu_agency"


def references_for(strategy, title, topic_tags, ref_answer):
    """Keep the complete selected source for the originality check, even for M3."""
    from core.reference_corpus import select_story_references

    if strategy in PLANNED and settings.STORY_API_EXEMPLAR_MODE == "corpus_first":
        return [{"source": "builtin_opening", "full_content": _SAMPLES[key]}
                for key in _opening_examples(strategy, str(title or ""))]
    refs = select_story_references(title, topic_tags=topic_tags, ref_answer=ref_answer)
    return refs[:1] if strategy == "v720" else refs


def planning_prompt(strategy, title, texts, pov, reminders):
    """Ask for an actual opening, with a different decision process in each version."""
    lines = [f"为知乎问题「{title}」构思新故事。", pov]
    if texts:
        lines.append("下列短例仅供感受开场的反差、人物声口和短行节奏。换掉人物、关系、道具和事件。")
        for i, text in enumerate(texts, 1):
            lines.append(f"【笔触示例 {i}】\n{text[:220]}\n【示例结束】")
    required = mandated_opening_text(title)
    if required:
        lines.append(f"所有开篇的首句必须原样以「{required}」起笔。")
    size = ("按题目篇幅缩放开场" if resolve_studio_length_policy(title)["explicit"]
            else "每个成稿开篇写 140–180 字，分成 5–7 个短段")
    lines.extend(filter(None, reminders))
    if strategy == "v701":
        lines.append(
            f"直接写出三个可用于正文的开篇 A、B、C，{size}。三个舞台和人物关系要截然不同。"
            "用具体动作让读者当场看见两个人的矛盾，别先解释背景。"
            "最后用【主编终选】只选最让人想看下一句的一个，用两句话说明第一场戏怎么加码，"
            "中段又发生什么意料之外却合情合理的变化。"
        )
    else:
        lines.append(
            "【两案速比】先明确读者期待的情绪与题目不能缺少的设定。"
            "用两句话分别呈现两种有动作的开场，挑出最能兑现题意的一种。"
            f"只展开选中方案，写出以下五项。①成稿导语，{size}。"
            "②一件有私密记忆的物件或一句话，前后含义怎样翻转。"
            "③两位主要人物的执念、反差软肋，以及一个对照人物。"
            "④三场关键戏，分别写出早期的吸引、中途的翻面、主角亲自破局时的动作和对白。"
            "⑤最后一个生活画面怎样收回开头的物件或那句话，留下余味。"
        )
    return "\n".join(lines)


def m3_sample(text):
    """Retain the v7.2 opening, middle, ending proportions (58%, 24%, 18%)."""
    if len(text) <= 9700:
        return text

    def passage(start, end):
        # Avoid a cut through dialogue when the source has ordinary sentence breaks.
        if start:
            boundary = re.search(r"[。！？\n]」?", text[start:start + 150])
            if boundary:
                start += boundary.end()
        if end < len(text):
            boundary = list(re.finditer(r"[。！？\n]」?", text[end - 150:end]))
            if boundary:
                end = end - 150 + boundary[-1].end()
        return text[start:end].strip()

    middle = max(4856, len(text) // 2 - 984)
    return (passage(0, 4756) + "\n\n【……中段过渡略……】\n\n"
            + passage(middle, middle + 1968) + "\n\n【……后段过渡略……】\n\n"
            + passage(len(text) - 1476, len(text)))
