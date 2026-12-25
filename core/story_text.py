# ============================================================
# core/story_text.py — 故事文本管线
#
# 从 llm_api.py 剥离的纯文本处理层：清洗、断句、格式修复、
# 格式校验、章节拆分、评分 JSON 解析。零网络依赖，
# 全部函数可脱离 LLM 单独测试。
#
# 架构位置：Layer 2 (Core Capabilities) — 创作核心
# ============================================================

import json
import logging
import re

# 兼容 re-export：历史调用方仍从 story_text 导入量化检测
from core.detectors import check_quant_density  # noqa: F401

log = logging.getLogger(__name__)

# ============================================================
# ★ 段落长度阈值（手动调节此值）
# ============================================================
# 超过此字数的段落被视为"长段落"
# 建议根据 tools/story_plots.py 的分布图来调整
# 知乎故事风格参考：短句成段通常 15-40 字，对话+描写约 40-70 字
# 阈值设为 80 给对话+描写留足余量，避免正常叙事被误判为"文字墙"
PARA_LENGTH_THRESHOLD = 80


# 检测器已收敛至 core/detectors.py；此处保留兼容 re-export。
from core.detectors import (  # noqa: F401
    check_numeric_overload,
    check_quant_density,
    check_scene_dump,
    check_summary_opening,
    QUANT_DENSITY_ARAB,
    QUANT_DENSITY_CN,
    QUANT_STACK_RATIO,
)

# ============================================================
# LLM 输出清洗
# ============================================================

# 「写作计划」式开场（2026-09-08 豆包网页版实测）：
# 豆包在正文前先说一句元说明，例如「我将贴合知乎甜宠短篇风格，借鉴爆款开头
# 钩子手法，以先抑后扬、层层反转的架构创作全文，严格遵守章节、字数、断句、
# 人设等所有要求，打造全程姨母笑的甜暖故事。」——这句不是故事正文，留在文首
# 会被当成引言，污染发布内容。
# 判据从严，避免误删正常故事首句（如「我将永远记得那天。」）：
#   以计划动词开头 + 同一行出现 >=2 个「写作元词」。
# 计划开头词：出现即视为"在交代写作思路"
_META_PLAN_HEADS = ("我将", "我会", "我现在将", "接下来我将", "下面我将",
                    "接下来我会", "接下来我", "我严格", "我按照", "我遵循")
# 「我」+ 计划动作 起手（收得更紧：另见函数里的元词阈值）
_META_PLAN_ACTIONS = ("严格遵循", "遵循", "按照", "贴合", "紧扣", "采用", "满足",
                      "确保", "遵守", "打造", "创作", "撰写", "完成", "搭建",
                      "构建")
_META_WORDS = ("风格", "文风", "口吻", "要求", "规范", "格式", "章节", "字数",
               "篇幅", "题目", "设定", "剧情", "架构", "创作", "写作", "输出",
               "人称", "钩子", "反转", "节奏")


class StoryContentError(ValueError):
    """故事正文包含明确的模型元内容，不能进入发布流程。"""

    def __init__(self, message, issues=None):
        super().__init__(message)
        self.issues = list(issues or [])


# 只拦截独立的、明确带有元语义的标签；普通正文提到 AI/写作不在此列。
_META_HEADING_RE = re.compile(
    r"^(?:[#>*`_\s]*)(?:推理(?:过程|标签)?|思考(?:过程|链)?|写作计划|创作说明|"
    r"格式自检|输出要求|写作要求|模型(?:回复|输出)?)"
    r"(?:\*\*|__)?(?:\s*[：:]\s*|\s*$)", re.IGNORECASE)
_MODEL_CONTROL_TAG_RE = re.compile(
    r"</?(?:think|analysis|reasoning)\b[^>]*>|<\|(?:im_start|im_end|assistant|system|user|analysis)\|>",
    re.IGNORECASE)
_EXPLICIT_PLAN_RE = re.compile(
    r"(?:用户要求我(?:写|创作|撰写)(?:一(?:个|篇))?故事|"
    r"让我(?:先)?分析(?:字数|篇幅|格式|要求)|"
    r"(?:根据用户|按(?:照)?(?:用户|你的))(?:要求|提示)(?=.{0,60}(?:写|创作|撰写|输出|分析|安排))"
    r"(?=.{0,60}(?:故事|小说|字数|篇幅|格式|章节))|"
    r"按(?:照)?(?:用户|你的)要求(?:写|创作|输出)(?:一(?:个|篇))?(?:故事|小说))")
_TRAILING_SPEECH_RE = re.compile(
    r"^(?:我|她|他|它|你|您|母亲|父亲|妈妈|爸爸|老板|医生|老师|女人|男人)"
    r"(?:回|说|道|问|答|喊|叫|低声说|轻声说|喃喃道)\s*[：:]\s*$")


def _quoted_mask(text):
    """返回引号内字符的 mask，供元内容检测避免误伤对白。"""
    mask = [False] * len(text)
    pairs = {"「": "」", "“": "”", "『": "』", '"': '"', "'": "'"}
    stack = []
    escaped = False
    for i, ch in enumerate(text):
        if ch == "\\" and not escaped:
            escaped = True
            continue
        if escaped:
            escaped = False
            continue
        if stack:
            if ch == stack[-1][0]:
                _, start = stack.pop()
                for j in range(start, i + 1):
                    mask[j] = True
            elif ch in pairs and ch != pairs[ch] and pairs[ch] == stack[-1][0]:
                stack.append((pairs[ch], i))
            continue
        if (ch == "'" and i > 0 and i + 1 < len(text)
                and text[i - 1].isascii() and text[i - 1].isalnum()
                and text[i + 1].isascii() and text[i + 1].isalnum()):
            continue  # don't / I'm 等缩写中的撇号不表示引文开始。
        if ch in pairs:
            stack.append((pairs[ch], i))
    return mask


# 合法品牌/产品名白名单（大小写敏感比对）：避免正常现代都市文被误判。
_MIXED_LATIN_ALLOWED = frozenset({
    "iPhone", "iPad", "MacBook", "WeChat", "ChatGPT", "DeepSeek", "AutoQuill",
    "TikTok", "YouTube", "WiFi", "Alipay", "PayPal", "Excel", "Word",
    "PowerPoint", "Python", "Java", "Linux", "Windows", "Dior", "Gucci",
    "Chanel", "Prada", "Hermes", "Tesla", "Nike", "Adidas", "Apple", "Google",
    "Amazon", "Uber", "Didi", "Android", "iOS", "macOS", "GitHub", "GitLab",
    "OpenAI", "iPhone", "iPad", "Bilibili", "Taobao", "JD", "QQ", "BMW",
    "Mercedes", "Audi", "Volvo", "Honda", "Toyota", "Nissan", "Ford", "Sony",
    "Samsung", "Huawei", "Xiaomi", "Lenovo", "Dell", "HP", "Intel", "AMD",
    "Nvidia", "Meta", "Microsoft", "Netflix", "Spotify", "Instagram",
    "Facebook", "Twitter", "LinkedIn", "Starbucks", "McDonald", "Coca",
})
# 规则1：非引号内汉字紧夹首字母大写+小写的英文词
_MIXED_LATIN_GLITCH_RE = re.compile(
    r'(?<=[\u4e00-\u9fff])([A-Z][a-z]{2,})(?=[\u4e00-\u9fff])')
# 规则2：非引号内汉字紧夹英文词，且其后 8 字内出现明显「…不对，是」自纠错
_MIXED_LATIN_CORRECTION_RE = re.compile(
    r'[\u4e00-\u9fff][A-Za-z]{2,}[\u4e00-\u9fff].{0,8}(?:…|\.{2,3}|——)\s*不对[，,]?\s*是')


def story_content_issues(text):
    """扫描明确的模型元内容，返回 ``[{code, message, offset}, ...]``。

    这是发布前的保守门禁，不试图理解全部语义；引号内对白和正常叙事用词会放行。
    """
    if text is None or not str(text).strip():
        return [{"code": "empty_body",
                 "message": "故事正文为空，不能进入发布流程",
                 "offset": 0}]
    text = str(text)
    issues = []
    if text.lstrip().startswith(('{', '[')):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, (dict, list)):
            issues.append({'code': 'structured_payload',
                           'message': '返回的是模型结构化数据，请只输出故事正文', 'offset': 0})
    lines = text.splitlines(keepends=True)
    quoted_mask = _quoted_mask(text)
    # 引号内的中英混排属于人物台词/设定，不按泄漏拦截；仅扫描非引号正文。
    unquoted = "".join(
        " " if inside else ch for ch, inside in zip(text, quoted_mask)
    )
    glitch_offsets = [
        match.start() for match in _MIXED_LATIN_GLITCH_RE.finditer(unquoted)
        if match.group(1) not in _MIXED_LATIN_ALLOWED
    ]
    glitch_offsets.extend(
        match.start() for match in _MIXED_LATIN_CORRECTION_RE.finditer(unquoted)
    )
    if glitch_offsets:
        issues.append({
            "code": "mixed_latin_glitch",
            "message": "正文疑似混入异常英文词元或中断纠错片段",
            "offset": min(glitch_offsets),
        })
    # Editorial replies have a distinct schema. They must not survive when
    # embedded between narrative paragraphs; ordinary in-world JSON and quoted
    # dialogue remain valid. Only recognize the actual editor response schema.
    if not issues:
        decoder = json.JSONDecoder()
        for candidate in re.finditer(r'\{', text):
            start = candidate.start()
            if quoted_mask[start]:
                continue
            try:
                payload, _ = decoder.raw_decode(text, start)
            except ValueError:
                continue
            if (isinstance(payload, dict)
                    and isinstance(payload.get('verdict'), str)
                    and payload['verdict'].strip().lower() in ('pass', 'revise')
                    and isinstance(payload.get('issues'), list)):
                issues.append({'code': 'editor_payload',
                               'message': '正文混入终稿审核JSON，请只保留故事正文',
                               'offset': start})
            elif (isinstance(payload, dict)
                    and isinstance(payload.get('scores'), dict)
                    and {'feed_ctr', 'emotional_craft', 'continuity_logic',
                         'ending_interact'} <= set(payload['scores'].keys())):
                issues.append({'code': 'studio_review_payload',
                               'message': '正文混入 Studio 审稿 JSON，请只保留故事正文',
                               'offset': start})
    _STUDIO_SPINE_RE = re.compile(
        r"^(?:===\s*(?:选定故事骨架|方案[123])\s*===|"
        r"【(?:读者核心情绪|核心设定与人物关系|人物与声口|前135字开场画面|"
        r"中段升温与关键转折|高潮与生活烟火余味|"
        r"开篇强钩(?:（前150字）)?|分节局势翻转(?:（3到4次反转）)?|"
        r"伏笔道具与高潮兑现|痛快收束与余味|"
        r"题材底色与趣味点|前100字引子钩子|活人人设与声口|"
        r"分节局势翻转与早爽点|核心悬念与高潮兑现|痛快收束与点赞余震)】)"
    )
    offset = 0
    for raw in lines:
        line = raw.rstrip("\r\n")
        stripped = line.strip()
        unquoted = "".join(
            " " if inside else ch
            for ch, inside in zip(line, quoted_mask[offset:offset + len(line)])
        )
        unquoted_stripped = unquoted.strip()
        unquoted_leading = len(unquoted) - len(unquoted.lstrip())
        if stripped:
            heading = _META_HEADING_RE.match(unquoted_stripped)
            control_tag = _MODEL_CONTROL_TAG_RE.search(unquoted_stripped)
            spine_tag = _STUDIO_SPINE_RE.match(unquoted_stripped)
            if (heading or control_tag or spine_tag):
                issues.append({"code": "meta_heading",
                               "message": "检测到模型元标题/角色分隔符：请仅保留故事正文",
                               "offset": offset + unquoted_leading})
            elif (_is_meta_plan_line(unquoted_stripped)
                  or _EXPLICIT_PLAN_RE.search(unquoted_stripped)):
                issues.append({"code": "meta_plan",
                               "message": "检测到未置于人物对白中的写作计划或用户要求复述",
                               "offset": offset + unquoted_leading})
        offset += len(raw)

    # 只有全文最后一个非空行仍是说话提示才算未完成；中间的提示可由下一行对白补全。
    last_nonempty = next((i for i in range(len(lines) - 1, -1, -1)
                          if lines[i].strip()), None)
    if last_nonempty is not None:
        last_offset = sum(len(raw) for raw in lines[:last_nonempty])
        last_line = lines[last_nonempty].rstrip("\r\n")
        last_unquoted = "".join(
            " " if inside else ch
            for ch, inside in zip(
                last_line, quoted_mask[last_offset:last_offset + len(last_line)]
            )
        )
        last_stripped = last_unquoted.strip()
        last_mask = quoted_mask[last_offset:last_offset + len(last_line)]
        if (_TRAILING_SPEECH_RE.fullmatch(last_stripped)
                and not any(last_mask)):
            issues.append({"code": "unfinished_dialogue",
                           "message": "故事疑似停在人物说话提示后，缺少对白内容",
                           "offset": last_offset + len(last_unquoted) - len(last_unquoted.lstrip())})

    # 交付尾部必须对原始文本检查；清洗器只负责兼容既有已确认包装。
    tail_index = _assistant_tail_start([line.rstrip("\r\n") for line in lines])
    if tail_index < len(lines):
        tail_offset = sum(len(line) for line in lines[:tail_index])
        issues.append({"code": "assistant_tail",
                       "message": "检测到故事后的交付提问或续写菜单，请删除后重试",
                       "offset": tail_offset})
    return issues


def ensure_story_content(text):
    """无问题原样返回；存在明确元内容时抛出可重试的门禁错误。"""
    issues = story_content_issues(text)
    if issues:
        summary = "；".join(issue["message"] for issue in issues[:3])
        if len(issues) > 3:
            summary += f"（另有 {len(issues) - 3} 处）"
        raise StoryContentError("故事正文未通过内容门禁：" + summary, issues=issues)
    return text


def _is_meta_plan_line(line):
    """该行是否是「写作计划/自我汇报」式元说明（不是故事正文）。

    2026-09-20 真机补充：模型开始**复述我们的 prompt 要求**当开场——
    「我严格遵循所有格式、剧情、文风要求，采用反差断语开篇打造合规引言，
    搭建 6 + 章节…满 4000 字，贴合知乎爆款短篇语感。」——旧判据只认
    「我将/我会」起手，这句就这么留在文首、被当成引言发布了出去。

    判据（从严，避免误删正常故事首句）：
      · 写作元词 >= 2 个；且
      · 以计划开头词起手；或个人认为「我」+ 计划动作起手（此时要求元词 >= 3，
        免得"我按照他说的把格式改了一遍"这类正常句子被误删）。
    """
    s = (line or "").strip()
    if not s:
        return False
    meta_hits = sum(1 for w in _META_WORDS if w in s)
    if meta_hits < 2:
        return False
    if s.startswith(_META_PLAN_HEADS):
        return True
    head = s[:16]
    if head.startswith("我") and any(a in head for a in _META_PLAN_ACTIONS):
        return meta_hits >= 3
    return False


def _assistant_tail_start(lines):
    """定位故事之后的交付提问/快捷选项；不处理正文内的同类对白。"""
    tail = [(i, line.strip()) for i, line in enumerate(lines) if line.strip()][-8:]
    for pos, (index, line) in enumerate(tail):
        following = [value for _, value in tail[pos + 1:]]
        offer = (re.fullmatch(r'(?:还)?(?:需要|是否需要|要不要)我(?:再)?(?:帮|为)[你您].{0,160}[？?]', line)
                 and any(word in line for word in
                         ('故事', '爽点', '推荐语', '简介', '大纲', '章节', '番外', '文案')))
        reply = all(re.fullmatch(r'(?:好的[，,]?\s*)?帮我(?:写|提炼|整理)(?:一下)?[。！!]?', value)
                    for value in following)
        continuation = (re.fullmatch(
            r'(?:(?:这[个篇])?故事[^。\n]{0,40}[，。]\s*)?'
            r'(?:接下来|[你您]想).{0,160}[？?：:]', line)
            and any(word in line for word in ('篇', '视角', '后续', '打磨', '完善')))
        choices = (2 <= len(following) <= 5
                   and all(len(value) <= 30 and not re.search(r'[。！？?：「」“”]', value)
                           for value in following))
        if not ((offer and reply) or (continuation and choices)):
            continue
        # 元宝文档卡片有时连同标题/创建时间一起进入回复，只有交付尾部确证后才去掉。
        if (pos >= 2 and tail[pos - 2][1] == '无标题'
                and re.fullmatch(r'创建于\s+\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}', tail[pos - 1][1])):
            index = tail[pos - 2][0]
        return index
    return len(lines)


# 平台完结标签（仅文首剥离，非破坏性）
_COMPLETION_LABEL_PREFIX_RE = re.compile(
    r'^(?:【已完结】|【完结】|（已完结）|（完结）|\(已完结\)|\(完结\)|'
    r'全文免费完结[。！!]?|全文完结[。！!]?)\s*'
)
_MARKDOWN_TITLE_RE = re.compile(r'^#{1,6}\s+')
_BOOK_TITLE_RE = re.compile(r'^《[^》\n]{1,30}》$')

# 结构标签清洗（v6.6.8）：模型偶发把提示词里的「导语」「引子」「正文」照抄进正文。
# 判据严格避免误伤正常正文（如「导语写得太烂…」「引子点着了…」「正文。」）：
#   1. 独立标签行：整行仅为结构标签（可带 # / ** / 【】 / [] / 尾部冒号，不含句号/问号/叹号）；
#   2. 行首内联前缀：必须带明确分隔符——要么有【】/[]/**包裹，要么紧跟中英文冒号「：/:」。
_STRUCTURAL_STANDALONE_RE = re.compile(
    r'^(?:#{1,6}\s*)?(?:\*{1,2}|_{1,2}|【|\[)?'
    r'(?:开篇|故事)?(?:导语|引子|楔子|前言|正文(?:部分|开始|如下)?)'
    r'(?:】|\]|\*{1,2}|_{1,2})?\s*[：:]?$'
)
_STRUCTURAL_INLINE_PREFIX_RE = re.compile(
    r'^(?:'
    r'(?:【|\[|\*{1,2}|_{1,2})(?:开篇|故事)?(?:导语|引子|楔子|前言|正文)(?:】|\]|\*{1,2}|_{1,2})\s*[：:]?\s*'
    r'|(?:开篇|故事)?(?:导语|引子|楔子|前言|正文)\s*[：:]\s*'
    r')'
)
_STRUCTURAL_BODY_ONLY_STANDALONE_RE = re.compile(
    r'^(?:#{1,6}\s*)?(?:\*{1,2}|_{1,2}|【|\[)?'
    r'正文(?:部分|开始|如下)?'
    r'(?:】|\]|\*{1,2}|_{1,2})?\s*[：:]?$'
)
_STRUCTURAL_BODY_INLINE_PREFIX_RE = re.compile(
    r'^(?:(?:【|\[|\*{1,2}|_{1,2})正文(?:】|\]|\*{1,2}|_{1,2})\s*[：:]?\s*|正文\s*[：:]\s*)'
)
_TRAILING_END_MARKER_RE = re.compile(
    r'^(?:[（(【\[]\s*(?:全文)?完结?\s*[）)】\]]|[—\-·\s]{1,4}完[—\-·\s]{1,4}|全文完[。！!]?)$'
)


def has_leading_structural_label(text):
    """检测文首是否仍残留「导语：」「【导语】」「引子：」「正文：」等结构标签。"""
    if not text or not str(text).strip():
        return False
    for raw_line in str(text).replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        stripped = raw_line.strip(' \t\u3000\u200b\ufeff')
        if not stripped:
            continue
        return bool(
            _STRUCTURAL_STANDALONE_RE.fullmatch(stripped)
            or _STRUCTURAL_INLINE_PREFIX_RE.match(stripped)
        )
    return False


def strip_structural_labels(text):
    """确定性剥离模型误输出的结构标签（「导语：」「【导语】」「引子：」「正文：」及文末「（完）」）。

    纯本地零 LLM 调用、严格幂等，且只剥离显式结构标记，绝不误伤正常正文
    （如「导语写得太烂…」「引子点着了…」「正文。」「「导语：别信他。」」）。
    """
    if not text or not str(text).strip():
        return text
    raw = str(text).replace('\r\n', '\n').replace('\r', '\n')
    lines = raw.split('\n')

    # 1) 文首：剥离独立标签行或显式带冒号/括号/加粗前缀的「导语：」「引子：」「正文：」
    idx = 0
    n = len(lines)
    while idx < n:
        stripped = lines[idx].strip(' \t\u3000\u200b\ufeff')
        if not stripped:
            idx += 1
            continue
        remaining_nonempty = sum(1 for ln in lines[idx + 1:] if ln.strip())
        if _STRUCTURAL_STANDALONE_RE.fullmatch(stripped) and remaining_nonempty >= 1:
            lines[idx] = ''
            idx += 1
            continue
        m = _STRUCTURAL_INLINE_PREFIX_RE.match(stripped)
        if m:
            rest = stripped[m.end():].lstrip()
            if rest:
                lines[idx] = rest
                continue
            if remaining_nonempty >= 1:
                lines[idx] = ''
                idx += 1
                continue
        break

    # 2) 第 1 节标题前后：清理插在导语与第 1 节之间的独立「正文 / 正文：/【正文】」行，
    #    以及紧跟第 1 节首行前的「正文：」前缀。
    nonempty_idx = [i for i, ln in enumerate(lines) if ln.strip()]
    for pos, line_i in enumerate(nonempty_idx):
        s = lines[line_i].strip(' \t\u3000\u200b\ufeff')
        if is_chapter_heading_line(s):
            # 第 1 节之前紧邻的一行若是独立「正文」标签，删除
            if pos > 0:
                prev_i = nonempty_idx[pos - 1]
                prev_s = lines[prev_i].strip(' \t\u3000\u200b\ufeff')
                if _STRUCTURAL_BODY_ONLY_STANDALONE_RE.fullmatch(prev_s):
                    lines[prev_i] = ''
            # 第 1 节之后第一行若有「正文：」前缀，剥离前缀
            if pos + 1 < len(nonempty_idx):
                next_i = nonempty_idx[pos + 1]
                next_s = lines[next_i].strip(' \t\u3000\u200b\ufeff')
                bm = _STRUCTURAL_BODY_INLINE_PREFIX_RE.match(next_s)
                if bm and next_s[bm.end():].lstrip():
                    lines[next_i] = next_s[bm.end():].lstrip()
            break

    # 3) 文末独立「（完）」「【全文完】」「全文完」标签（仅在正文至少 3 个非空行时）
    nonempty_idx = [i for i, ln in enumerate(lines) if ln.strip()]
    if len(nonempty_idx) >= 3:
        last_i = nonempty_idx[-1]
        last_s = lines[last_i].strip(' \t\u3000\u200b\ufeff')
        if _TRAILING_END_MARKER_RE.fullmatch(last_s):
            lines[last_i] = ''

    cleaned = '\n'.join(lines).strip()
    return cleaned if cleaned else text.strip()


def clean_story_output(text):
    """
    清洗 LLM 生成的故事文本：
    1. 去除开头的废话（"收到""好的""以下是为您创作的故事"等）
    1.5 去除开头的「写作计划」式元说明（"我将贴合…风格，遵守…要求"）
    1.6 去除文首独立的平台完结标签、非章节 Markdown 标题、书名号标题
    2. 去除结尾的废话、交付提问与快捷选项
    3. 去除 DeepSeek R1 的 <think> 标签
    """
    if not text:
        return text

    # 去除 <think>...</think> 标签
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)

    lines = text.split('\n')

    # --- 去除开头废话 ---
    start_noise = [
        re.compile(r'^(收到|好的|明白|了解|没问题|OK|ok)[\s！!。.，,]*$', re.IGNORECASE),
        re.compile(r'^(以下是|下面是|接下来|我来|让我|现在开始|那么)'),
        re.compile(r'(为您|给您|为你|给你)(创作|撰写|编写|写作)'),
        re.compile(r'^(根据您|根据你|按照您|按照你)'),
        re.compile(r'^[-=*]{3,}$'),  # 分隔线
    ]

    start_idx = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        is_noise = (any(p.search(stripped) for p in start_noise)
                    or _is_meta_plan_line(stripped))
        if is_noise:
            start_idx = i + 1
        else:
            break

    # --- 去除结尾废话 ---
    end_noise = [
        re.compile(r'(希望您|希望你|如果您|如果你).*(喜欢|满意|需要|修改)'),
        re.compile(r'(如有|如需|需要).*(修改|调整|意见|建议)'),
        re.compile(r'^[-=*]{3,}$'),
        re.compile(r'(以上就是|以上是|故事到此)'),
        re.compile(r'(期待您|欢迎).*(反馈|评论|点赞)'),
    ]

    end_idx = _assistant_tail_start(lines)
    for i in range(end_idx - 1, start_idx - 1, -1):
        stripped = lines[i].strip()
        if not stripped:
            continue
        is_noise = any(p.search(stripped) for p in end_noise)
        if is_noise:
            end_idx = i
        else:
            break

    # --- 文首平台完结标签 / 孤立标题清洗（保守：仅文首，且仅确认有正文） ---
    while start_idx < end_idx:
        # 跳过文首空行，定位第一条正文
        first = start_idx
        while first < end_idx and not lines[first].strip():
            first += 1
        if first >= end_idx:
            start_idx = first
            break
        start_idx = first
        stripped = lines[first].strip()

        # 1) 平台完结标签：整行或行首前缀，去掉前缀后保留后续正文
        label_match = _COMPLETION_LABEL_PREFIX_RE.match(stripped)
        if label_match:
            rest = stripped
            while True:
                match = _COMPLETION_LABEL_PREFIX_RE.match(rest)
                if not match:
                    break
                rest = rest[match.end():].lstrip()
            if not rest:
                start_idx = first + 1
                continue
            lines[first] = rest
            start_idx = first
            continue

        body_lines_after = sum(
            1 for line in lines[first + 1:end_idx] if line.strip()
        )

        # 2) 非章节 Markdown 标题（须后方还有 >=2 个非空正文行）
        if (_MARKDOWN_TITLE_RE.match(stripped)
                and not is_chapter_heading_line(stripped)
                and body_lines_after >= 2):
            start_idx = first + 1
            continue

        # 3) 书名号标题行（整行匹配，且后方还有 >=2 个非空正文行）
        if _BOOK_TITLE_RE.fullmatch(stripped) and body_lines_after >= 2:
            start_idx = first + 1
            continue

        # 4) 结构标签（「导语：」「【导语】」「引子：」「正文：」等，保守仅文首）
        if _STRUCTURAL_STANDALONE_RE.fullmatch(stripped) and body_lines_after >= 1:
            start_idx = first + 1
            continue
        sm = _STRUCTURAL_INLINE_PREFIX_RE.match(stripped)
        if sm:
            rest = stripped[sm.end():].lstrip()
            if rest:
                lines[first] = rest
                start_idx = first
                continue
            if body_lines_after >= 1:
                start_idx = first + 1
                continue
        break

    cleaned = '\n'.join(lines[start_idx:end_idx]).strip()
    if len(cleaned) < len(text) * 0.5 and len(text) > 200:
        log.warning("清洗后内容大幅缩短，使用原文")
        return text.strip()

    return cleaned


# ============================================================
# 格式后处理（生成后、检测前自动修复）
# ============================================================

def enforce_short_sentences(text):
    """
    状态机驱动的智能断句：仅在非嵌套区域内对句末标点插入换行。

    避免朴素正则"见到。！？就切"的问题——引号「」、括号（）、
    方括号【】、书名号《》『』内的标点不会被误切。

    算法：用一个栈追踪嵌套的成对标点。
    遇到开符号 → 压入对应的闭符号。
    遇到闭符号 → 若匹配栈顶则弹出。
    遇到句末标点（。！？）且栈为空 → 在此断句（插入 \\n\\n）。
    """
    if not text:
        return text

    PAIRS = {
        '「': '」',   # 「 → 」
        '（': '）',   # （ → ）
        '【': '】',   # 【 → 】
        '《': '》',   # 《 → 》
        '『': '』',   # 『 → 』
    }
    SENTENCE_ENDS = {'。', '！', '？'}  # 。！？

    result = []
    stack = []       # 期望的闭合符号栈
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]

        # 开符号 → 进入嵌套
        if ch in PAIRS:
            stack.append(PAIRS[ch])
            result.append(ch)
            i += 1
            continue

        # 闭符号 → 若匹配栈顶则退出嵌套
        if stack and ch == stack[-1]:
            stack.pop()
            result.append(ch)
            i += 1
            continue

        # 句末标点且不在嵌套内 → 断句
        if ch in SENTENCE_ENDS and not stack:
            result.append(ch)
            # 检查后续是否已有换行
            j = i + 1
            if j < n:
                if text[j] == '\n':
                    # 已有换行，确保至少两个
                    newline_count = 0
                    while j < n and text[j] == '\n':
                        newline_count += 1
                        j += 1
                    if newline_count == 1:
                        result.append('\n')  # 补一个 → 双换行
                    # >=2 个换行时不追加
                else:
                    # 没有换行 → 插入双换行
                    result.append('\n\n')
            # 文本末尾的标点不需要追加任何东西
            i += 1
            continue

        result.append(ch)
        i += 1

    return ''.join(result)


def replace_em_dashes(text):
    """
    将非对话区域内的破折号 —— 替换为逗号。

    AI 生成的中文故事常常过度使用 —— 作为插入语连接符，
    这是最容易被识别的 AI 写作痕迹。对话「」内的 ——
    （如「等等——」表示打断）予以保留，其余全部替换为 ，。
    """
    if not text or '——' not in text:
        return text

    PAIRS = {
        '「': '」',
        '（': '）',
        '【': '】',
        '《': '》',
        '『': '』',
    }

    result = []
    stack = []
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]

        if ch in PAIRS:
            stack.append(PAIRS[ch])
            result.append(ch)
            i += 1
            continue

        if stack and ch == stack[-1]:
            stack.pop()
            result.append(ch)
            i += 1
            continue

        # 破折号 ——（U+2014 U+2014，两个连续的 em dash）
        if ch == '—' and i + 1 < n and text[i + 1] == '—' and not stack:
            result.append('，')
            i += 2  # 跳过两个字符
            continue

        # 单个 —— 也处理（有些 AI 输出只用一个）
        if ch == '—' and i + 1 < n and text[i + 1] == '—' and stack:
            # 在对话内，保留
            result.append('——')
            i += 2
            continue

        result.append(ch)
        i += 1

    return ''.join(result)


# ============================================================
# 章节标题识别（规范形态 + 丢语法通道的容错形态）
# ============================================================
# 规范形态是 prompt 要求的 ## **N**。但网页端把 markdown 渲染成 DOM 后，
# 只读 innerText 的通道会只剩裸章节号（DeepSeek 2026-09-19 事故：12 篇稿子
# 无一含 ## **，格式校验「章节 0 个」必扣 4 分，通道满分只剩 6/10），
# 老一代模型也可能写「第一章」。三种形态都认，避免合规稿被误判。
_CHAPTER_MD_RE = re.compile(r'##\s*\*\*\d+\*\*')
_CHAPTER_CN_MD_LINE_RE = re.compile(r'##\s*\*\*[一二三四五六七八九十百千万零两]+\*\*')
_CHAPTER_PLAIN_LINE_RE = re.compile(
    r'^(?:#{1,6}\s*)?(?:'
    r'第\s*[0-9一二三四五六七八九十百千万零两]+\s*[章节回]'
    r'|\d{1,2}'
    r')\s*$'
)
# 引言判定的「章节标题行」：规范形态 / 「第一章」 / 裸章节号（独占一行）
_CHAPTER_HEAD_LINE_RE = re.compile(
    r'^(?:'
    r'#{1,6}\s*\*{0,2}(?:\d+|[一二三四五六七八九十百千万零两]+)\*{0,2}'
    r'|#{1,6}\s*第\s*[0-9一二三四五六七八九十百千万零两]+\s*[章节回]'
    r'|第\s*[0-9一二三四五六七八九十百千万零两]+\s*[章节回]'
    r'|\d{1,2}'
    r')\s*$'
)


def is_chapter_heading_line(line):
    """Recognize a whole heading line; prose after a number remains prose."""
    return bool(_CHAPTER_HEAD_LINE_RE.fullmatch(line.strip()))


def count_chapter_headings(text):
    """统计章节标题数：规范 ## **N** + 容错形态（裸章节号 / 第N章）。

    行级统计，避免把正文行里的数字（如「3 个男人站在门口」）算成章节；
    同一行只算一次（规范形态不会与容错形态重复匹配）。
    """
    n = 0
    for line in (text or "").split(chr(10)):
        s = line.strip()
        if not s:
            continue
        if (_CHAPTER_MD_RE.search(s) or _CHAPTER_CN_MD_LINE_RE.fullmatch(s)
                or _CHAPTER_PLAIN_LINE_RE.match(s)):
            n += 1
    return n


def restore_bare_chapter_headings(text):
    """把丢 markdown 语法的裸章节号补回 ## **N**（innerText 通道的补救）。

    判据从严，避免误伤正文里的普通数字行：
      - 只认「独占一行、纯 1-2 位数字」的行；
      - 从第一个这样的行起必须 1,2,3… 逐行 +1（章节骨架形态）；
      - 连续段至少 3 行。
    不满足则原样返回——宁可不补，也不把正文里的数字变成章节标题。
    （「第一章」形态不在此转换：校验侧已认它，保持原样不破坏作者写法。）
    """
    if not text or not text.strip():
        return text
    lines = text.split(chr(10))
    idx = [i for i, l in enumerate(lines)
           if re.fullmatch(r"\d{1,2}", l.strip())]
    if not idx or int(lines[idx[0]].strip()) != 1:
        return text
    run = [idx[0]]
    for i in idx[1:]:
        if int(lines[i].strip()) == int(lines[run[-1]].strip()) + 1:
            run.append(i)
        else:
            break
    if len(run) < 3:
        return text
    for i in run:
        lines[i] = "## **%d**" % int(lines[i].strip())
    return chr(10).join(lines)


def fix_story_format(text):
    if not text or not str(text).strip():
        return text
    normalized = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return normalized.strip()


# ============================================================
# 格式合规检测
# ============================================================

# The default validator is a usability/content gate, not a literary grader.
# Chapter count, opening shape, paragraph length, punctuation, quotes, numeric
# density and target length remain available to independent tools, but cannot
# trigger an automatic rewrite or publication rejection here.
def validate_story_format(text):
    if not text or not str(text).strip():
        return 0, False, {"原因": "空文本"}
    issues = story_content_issues(text)
    if issues:
        details = {"内容": "；".join(issue["message"] for issue in issues[:3])}
        if len(issues) > 3:
            details["内容"] += f"（另有 {len(issues) - 3} 处）"
        log.info("  故事正文可用性：0/10 ✗含明确非故事/元内容")
        return 0, False, details
    log.info("  故事正文可用性：10/10 ✓可用（文学质量由独立评分/编辑负责）")
    return 10, True, {}


# ============================================================
# 段落长度统计（纯净模式 prompt 注入 + 审核对比共用）
# ============================================================

def paragraph_length_stats(text):
    """统计正文段落长度（跳过章节标题/分隔线），返回 dict 或 None。

    段落按空行分隔；不含正文段落（纯标题/分隔线/空文本）时返回 None，
    调用方据此跳过段落维度的判定。
    """
    if not text or not str(text).strip():
        return None
    paras = []
    for block in re.split(r"\n\s*\n", str(text)):
        p = block.strip()
        if not p or len(p) < 2:
            continue
        if re.match(r"^#{1,6}\s", p):
            continue
        if re.match(r"^[-*_~=]{3,}$", p):
            continue
        paras.append(len(p))
    if not paras:
        return None
    paras.sort()
    total = len(paras)
    return {
        "count": total,
        "avg": sum(paras) / total,
        "median": paras[total // 2],
        "min": paras[0],
        "max": paras[-1],
        "short_ratio": sum(1 for p in paras if p < 50) / total,
        "mid_ratio": sum(1 for p in paras if 50 <= p <= 150) / total,
        "long_ratio": sum(1 for p in paras if p > 150) / total,
    }


# ============================================================
# 参考文章片段采样（采样模式素材）
# ============================================================

def sample_reference_sections(answer, max_chars=3000):
    """截取参考回答前 max_chars 字作为注入素材（零 LLM 调用）。

    最常见套路：直接注入开头 max_chars 字，超过就在段落/句末
    边界截断，避免半句话注入破坏语感；不足则全量保留。

    返回截取后的文本（原样保留段落），answer 为空返回空串。
    """
    if not answer or not str(answer).strip():
        return ""
    text = str(answer).strip()
    if len(text) <= max_chars:
        return text
    head = text[:max_chars]
    # 在最后一个段落/句末边界回退截断（只在余量足够时，避免回退过狠）
    for delim in ("\n\n", "。", "！", "？"):
        cut = head.rfind(delim)
        if cut >= max_chars * 0.6:
            return head[: cut + 1]
    return head

# ============================================================
# LLM 输出 JSON 容错解析（公共提取 + 各域 schema 解析）
# ============================================================

def strip_json_fences(text):
    """剥掉 LLM 回复包裹 JSON 的 ``` / ```json 围栏；无围栏原样返回。"""
    if not text:
        return ""
    clean = text.strip()
    if clean.startswith("```"):
        clean = clean.split("\n", 1)[1] if "\n" in clean else clean[3:]
    if clean.endswith("```"):
        clean = clean[:-3]
    return clean.strip()


def _find_balanced_json_blocks(text):
    """字符串感知地扫描文本，返回所有平衡的 JSON 块（最外层优先）。

    遇到 `{`/`[` 起一块，用栈计数定位匹配的 `}`/`]`；在字符串内（`"…"`
    且未被 `\\"` 转义）遇到的括号不计入深度，避免字符串值里的 `}` 提前
    截断。返回按出现顺序排列的块列表，调用方按长度倒序尝试即可拿到
    最外层整块，也能忽略 JSON 之后的尾随内容（如多余的 `}`）。"""
    blocks = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in "{[":
            depth, j, in_str, esc = 0, i, False, False
            while j < n:
                c = text[j]
                if in_str:
                    if esc:
                        esc = False
                    elif c == "\\":
                        esc = True
                    elif c == '"':
                        in_str = False
                else:
                    if c == '"':
                        in_str = True
                    elif c in "[{":
                        depth += 1
                    elif c in "]}":
                        depth -= 1
                        if depth == 0:
                            blocks.append(text[i:j + 1])
                            break
                j += 1
            i = j
        else:
            i += 1
    return blocks


def extract_json_block(text):
    """从 LLM 回复提取 JSON：剥围栏后整体解析（单次尝试）。

    成功返回解析结果（list/dict/标量），失败返回 None。
    调用方按各自 schema 做二次校验或降级容错（正则/修复等）。
    """
    try:
        return json.loads(strip_json_fences(text))
    except (json.JSONDecodeError, TypeError):
        pass
    # 整体解析失败：用字符串感知的平衡块提取（忽略尾随内容/字符串内括号），
    # strict=False 允许字符串值里的控制字符（LLM 常把原文换行直接塞进
    # 字符串而未转义）。按块长从大到小尝试，先拿最外层整块。
    blocks = sorted(_find_balanced_json_blocks(text), key=len, reverse=True)
    for block in blocks:
        try:
            return json.loads(block, strict=False)
        except (json.JSONDecodeError, TypeError):
            continue
    return None


_SCORE_OBJ_RE = re.compile(
    r'\{\s*"index"\s*:\s*(\d+)\s*,\s*"hook"\s*:\s*(\d+)\s*,\s*"plot"\s*:\s*(\d+)\s*,'
    r'\s*"emotion"\s*:\s*(\d+)\s*,\s*"authenticity"\s*:\s*(\d+)\s*,\s*"ending"\s*:\s*(\d+)\s*,'
    r'\s*"format"\s*:\s*(\d+)\s*,\s*"total"\s*:\s*(\d+)\s*,\s*"comment"\s*:\s*"([^"]*)'
)


def parse_score_json(reply_text, expected_count):
    """
    解析评分 JSON，优先直解，失败后用正则逐个提取对象。
    返回解析出的评分列表 [{index, hook, plot, ...}, ...]
    """
    scores = extract_json_block(reply_text)
    if isinstance(scores, list) and scores:
        return scores

    # 正则回退：逐个提取 {"index": N, ...} 对象
    scores = []
    for m in _SCORE_OBJ_RE.finditer(reply_text):
        scores.append({
            'index': int(m.group(1)),
            'hook': int(m.group(2)),
            'plot': int(m.group(3)),
            'emotion': int(m.group(4)),
            'authenticity': int(m.group(5)),
            'ending': int(m.group(6)),
            'format': int(m.group(7)),
            'total': int(m.group(8)),
            'comment': m.group(9),
        })

    if scores:
        log.info(f"  正则回退解析成功：{len(scores)}/{expected_count} 篇")
        return scores

    # 都失败，抛异常让外层兜底
    raise json.JSONDecodeError("无法解析评分 JSON", reply_text, 0)
