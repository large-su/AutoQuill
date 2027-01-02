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

from core import detectors as _detectors

log = logging.getLogger(__name__)

# ============================================================
# ★ 段落长度阈值（手动调节此值）
# ============================================================
# 超过此字数的段落被视为"长段落"
# 建议根据 tools/story_plots.py 的分布图来调整
# 知乎故事风格参考：短句成段通常 15-40 字，对话+描写约 40-70 字
# 阈值设为 80 给对话+描写留足余量，避免正常叙事被误判为"文字墙"
PARA_LENGTH_THRESHOLD = 80


# 旧版工具从 story_text 读这些检测器和阈值。保留同一份函数和常量。
check_numeric_overload = _detectors.check_numeric_overload
check_quant_density = _detectors.check_quant_density
check_scene_dump = _detectors.check_scene_dump
check_summary_opening = _detectors.check_summary_opening
is_chapter_heading_line = _detectors.is_chapter_heading_line
QUANT_DENSITY_ARAB = _detectors.QUANT_DENSITY_ARAB
QUANT_DENSITY_CN = _detectors.QUANT_DENSITY_CN
QUANT_STACK_RATIO = _detectors.QUANT_STACK_RATIO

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
    "OpenAI", "Bilibili", "Taobao", "JD", "QQ", "BMW",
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


_STUDIO_SPINE_RE = re.compile(
    r"^(?:===\s*(?:选定故事骨架|方案[123])\s*===|"
    r"【(?:读者核心情绪|核心设定与人物关系|人物与声口|前135字开场画面|"
    r"中段升温与关键转折|高潮与生活烟火余味|"
    r"开篇强钩(?:（前150字）)?|分节局势翻转(?:（3到4次反转）)?|"
    r"伏笔道具与高潮兑现|痛快收束与余味|"
    r"题材底色与趣味点|前100字引子钩子|活人人设与声口|"
    r"分节局势翻转与早爽点|核心悬念与高潮兑现|痛快收束与点赞余震)】)"
)


def _embedded_review_issues(text, unquoted):
    """只认审核回执的实际结构，人物对白和故事中的普通 JSON 都放行。"""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", unquoted):
        start = match.start()
        try:
            payload, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        verdict = payload.get("verdict")
        scores = payload.get("scores")
        if (isinstance(verdict, str) and verdict.strip().lower() in ("pass", "revise")
                and isinstance(payload.get("issues"), list)):
            yield {"code": "editor_payload", "message": "正文混入终稿审核JSON，请只保留故事正文",
                   "offset": start}
        elif (isinstance(scores, dict) and
              {"feed_ctr", "emotional_craft", "continuity_logic", "ending_interact"} <= scores.keys()):
            yield {"code": "studio_review_payload", "message": "正文混入 Studio 审稿 JSON，请只保留故事正文",
                   "offset": start}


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

    # 保持原字符索引。多行对白可能连换行都被遮住，只能按原文切行。
    quoted = _quoted_mask(text)
    unquoted = "".join(" " if inside else ch for ch, inside in zip(text, quoted))
    first_glitch = next((m.start() for m in _MIXED_LATIN_GLITCH_RE.finditer(unquoted)
                         if m.group(1) not in _MIXED_LATIN_ALLOWED), len(text))
    correction = _MIXED_LATIN_CORRECTION_RE.search(unquoted)
    if correction:
        first_glitch = min(first_glitch, correction.start())
    if first_glitch < len(text):
        issues.append({"code": "mixed_latin_glitch",
                       "message": "正文疑似混入异常英文词元或中断纠错片段",
                       "offset": first_glitch})
    if not issues and "{" in unquoted:
        issues.extend(_embedded_review_issues(text, unquoted))

    lines = text.splitlines(keepends=True)
    last = next((i for i in reversed(range(len(lines))) if lines[i].strip()), None)
    tail = _assistant_tail_start(lines)
    tail_offset = None
    offset = 0
    for i, raw in enumerate(lines):
        if i == tail:
            tail_offset = offset
        start, offset = offset, offset + len(raw)
        end = start + len(raw.rstrip("\r\n"))
        line = unquoted[start:end]
        visible = line.strip()
        if not visible:
            continue
        position = start + len(line) - len(line.lstrip())
        if (_META_HEADING_RE.match(visible) or _MODEL_CONTROL_TAG_RE.search(visible)
                or _STUDIO_SPINE_RE.match(visible)):
            issues.append({"code": "meta_heading",
                           "message": "检测到模型元标题/角色分隔符：请仅保留故事正文",
                           "offset": position})
        elif _is_meta_plan_line(visible) or _EXPLICIT_PLAN_RE.search(visible):
            issues.append({"code": "meta_plan",
                           "message": "检测到未置于人物对白中的写作计划或用户要求复述",
                           "offset": position})
        # 只检查原文最后一个非空行，中间的说话提示可由下一行对白补全。
        if i == last and _TRAILING_SPEECH_RE.fullmatch(visible) and not any(quoted[start:end]):
            issues.append({"code": "unfinished_dialogue",
                           "message": "故事疑似停在人物说话提示后，缺少对白内容",
                           "offset": position})
    if tail_offset is not None:
        issues.append({"code": "assistant_tail",
                       "message": "检测到故事后的交付提问或续写菜单，请删除后重试",
                       "offset": tail_offset})
    return issues


def _issue_summary(issues):
    summary = "；".join(issue["message"] for issue in issues[:3])
    if len(issues) > 3:
        summary += f"（另有 {len(issues) - 3} 处）"
    return summary


def ensure_story_content(text):
    """无问题原样返回；存在明确元内容时抛出可重试的门禁错误。"""
    issues = story_content_issues(text)
    if issues:
        raise StoryContentError("故事正文未通过内容门禁：" + _issue_summary(issues), issues=issues)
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
    tail = []
    for i in reversed(range(len(lines))):
        line = lines[i].strip()
        if line:
            tail.append((i, line))
            if len(tail) == 8:
                break
    tail.reverse()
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


_LABEL_PADDING = " \t\u3000\u200b\ufeff"


def _strip_opening_labels(lines, *, model_output=False):
    """原地剥离连续的文首标签。只有模型输出清洗允许同时移除平台标签和标题。"""
    padding = None if model_output else _LABEL_PADDING
    following = sum(1 for raw in lines if raw.strip())
    for idx, raw in enumerate(lines):
        if raw.strip():
            following -= 1
        line = raw.strip(padding)
        while line:
            if model_output:
                completed = _COMPLETION_LABEL_PREFIX_RE.match(line)
                if completed:
                    line = line[completed.end():].lstrip()
                    lines[idx] = line
                    continue
                # 标题后至少还要有两行正文，章节编号不属于书名。
                if following >= 2 and (_BOOK_TITLE_RE.fullmatch(line)
                        or (_MARKDOWN_TITLE_RE.match(line) and not is_chapter_heading_line(line))):
                    lines[idx] = ""
                    break
            if following and _STRUCTURAL_STANDALONE_RE.fullmatch(line):
                lines[idx] = ""
                break
            prefix = _STRUCTURAL_INLINE_PREFIX_RE.match(line)
            if not prefix:
                return
            rest = line[prefix.end():].lstrip()
            if not rest and not following:  # 不能把仅剩的一行剥空。
                return
            lines[idx] = rest
            line = rest.strip(padding)


def has_leading_structural_label(text):
    """检测文首是否仍残留「导语：」「【导语】」「引子：」「正文：」等结构标签。"""
    if not text or not str(text).strip():
        return False
    for raw_line in str(text).replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        stripped = raw_line.strip(_LABEL_PADDING)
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

    _strip_opening_labels(lines)

    # 第 1 节之前仅删独占一行的「正文」，之后仅去掉带后文的「正文：」前缀。
    nonempty = [i for i, line in enumerate(lines) if line.strip()]
    pos = next((pos for pos, idx in enumerate(nonempty)
                if is_chapter_heading_line(lines[idx].strip(_LABEL_PADDING))), None)
    if pos is not None:
        if pos + 1 < len(nonempty):
            after = nonempty[pos + 1]
            line = lines[after].strip(_LABEL_PADDING)
            prefix = _STRUCTURAL_BODY_INLINE_PREFIX_RE.match(line)
            if prefix:
                rest = line[prefix.end():].lstrip()
                if rest:
                    lines[after] = rest
        if pos:
            before = nonempty[pos - 1]
            if _STRUCTURAL_BODY_ONLY_STANDALONE_RE.fullmatch(lines[before].strip(_LABEL_PADDING)):
                lines[before] = ""
                nonempty.pop(pos - 1)

    # 清理后至少保留两行，短文本中的「（完）」可能就是正文。
    if len(nonempty) >= 3:
        last = nonempty[-1]
        if _TRAILING_END_MARKER_RE.fullmatch(lines[last].strip(_LABEL_PADDING)):
            lines[last] = ""

    cleaned = '\n'.join(lines).strip()
    return cleaned if cleaned else text.strip()


_OPENING_NOISE_RE = re.compile(
    r"^(?:收到|好的|明白|了解|没问题|(?i:ok))[\s！!。.，,]*$"
    r"|^(?:以下是|下面是|接下来|我来|让我|现在开始|那么|根据您|根据你|按照您|按照你)"
    r"|(?:为您|给您|为你|给你)(?:创作|撰写|编写|写作)"
    r"|^[-=*]{3,}$"
)
_END_NOISE_RE = re.compile(
    r"(?:希望您|希望你|如果您|如果你).*(?:喜欢|满意|需要|修改)"
    r"|(?:如有|如需|需要).*(?:修改|调整|意见|建议)"
    r"|(?:以上就是|以上是|故事到此)"
    r"|(?:期待您|欢迎).*(?:反馈|评论|点赞)"
    r"|^[-=*]{3,}$"
)


def clean_story_output(text):
    """按原顺序移除思考标签、首尾交付话术、完结标签及非章节标题。"""
    if not text:
        return text
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    lines = text.split("\n")
    start, end = 0, _assistant_tail_start(lines)
    while start < end:
        first = lines[start].strip()
        if first and not (_OPENING_NOISE_RE.search(first) or _is_meta_plan_line(first)):
            break
        start += 1
    while end > start:
        last = lines[end - 1].strip()
        if last and not _END_NOISE_RE.search(last):
            break
        end -= 1

    body = lines[start:end]
    _strip_opening_labels(body, model_output=True)
    cleaned = "\n".join(body).strip()
    if len(cleaned) < len(text) * 0.5 and len(text) > 200:
        log.warning("清洗后内容大幅缩短，使用原文")
        return text.strip()

    return cleaned


# ============================================================
# 格式后处理（生成后、检测前自动修复）
# ============================================================

_PAIRS = {"「": "」", "（": "）", "【": "】", "《": "》", "『": "』"}
_PAIR_ENDS = frozenset(_PAIRS.values())


def _outside_pairs(text, *, quote_ends=False):
    """遍历引号和括号外的位置，排版分段还可取最外层的闭合引号。未闭合时保护到文末。"""
    stack = []
    for index, char in enumerate(text):
        if char in _PAIRS:
            stack.append(_PAIRS[char])
        elif stack and char == stack[-1]:
            stack.pop()
            if quote_ends and not stack and char in "」』":
                yield index
        elif not stack and (not quote_ends or char not in _PAIR_ENDS):
            yield index


def enforce_short_sentences(text):
    """旧版可选排版工具。只对引号和括号外的句尾补足空行。"""
    if not text:
        return text
    parts, start = [], 0
    for index in _outside_pairs(text):
        if text[index] not in "。！？" or index + 1 == len(text):
            continue
        end = index + 1
        if not text.startswith("\n\n", end):
            parts.append(text[start:end])
            parts.append("\n" if text[end] == "\n" else "\n\n")
            start = end
    parts.append(text[start:])
    return "".join(parts)


def trim_excess_em_dashes(text, max_outside=3):
    """正文只保留前 max_outside 个破折号，对话或括号里的打断不计入额度。"""
    if not text or "——" not in text:
        return text
    positions = []
    for index in _outside_pairs(text):
        if text.startswith("——", index) and (not positions or index >= positions[-1] + 2):
            positions.append(index)
    if len(positions) <= max_outside:
        return text
    parts, start = [], 0
    for index in positions[max_outside:]:
        parts.extend((text[start:index], "，"))
        start = index + 2
    parts.append(text[start:])
    return "".join(parts)


def replace_em_dashes(text):
    """旧版可选排版工具，替换全部外层破折号。"""
    return trim_excess_em_dashes(text, max_outside=0)


_CHAPTER_MD_RE = re.compile(r'##\s*\*\*\d+\*\*')
_CHAPTER_CN_MD_LINE_RE = re.compile(r'##\s*\*\*[一二三四五六七八九十百千万零两]+\*\*')
_CHAPTER_PLAIN_LINE_RE = re.compile(
    r'^(?:#{1,6}\s*)?(?:'
    r'第\s*[0-9一二三四五六七八九十百千万零两]+\s*[章节回]'
    r'|\d{1,2}'
    r')\s*$'
)


def count_chapter_headings(text):
    """统计章节标题数：规范 ## **N** + 容错形态（裸章节号 / 第N章）。

    行级统计，避免把正文行里的数字（如「3 个男人站在门口」）算成章节；
    同一行只算一次（规范形态不会与容错形态重复匹配）。
    """
    n = 0
    for line in (text or "").split("\n"):
        s = line.strip()
        if not s:
            continue
        if (_CHAPTER_MD_RE.search(s) or _CHAPTER_CN_MD_LINE_RE.fullmatch(s)
                or _CHAPTER_PLAIN_LINE_RE.match(s)):
            n += 1
    return n


def _chapter_changes(lines, parse, *, seek_first):
    """只有从 1 连续到至少 3 才返回修改位置，已规范的标号参与计数但不重写。"""
    changes = []
    count = 0
    for idx, line in enumerate(lines):
        candidate = parse(line)
        if candidate is None:
            continue
        number, needs_change = candidate
        if number != count + 1:
            if seek_first and not count:
                continue
            break
        count += 1
        if needs_change:
            changes.append((idx, number))
    return changes if count >= 3 else []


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

    def bare_number(line):
        stripped = line.strip()
        if re.fullmatch(r"\d{1,2}", stripped):
            return int(stripped), True

    lines = text.split("\n")
    changes = _chapter_changes(lines, bare_number, seek_first=False)
    for idx, number in changes:
        lines[idx] = f"## **{number}**"
    return "\n".join(lines) if changes else text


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
        details = {"内容": _issue_summary(issues)}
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
