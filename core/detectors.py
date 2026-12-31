# ============================================================
# core/detectors.py — 检测器统一层
#
# 提示词守则(DEAI_STYLE_RULE 各小节)与本地质检信号的单一对应点：
#   PROMPT_RULE_MAP[提示词小节名] = [detector_id, ...]
# 新增写作质量规则时：在此注册检测器并在 map 里挂上提示词小节，
# 保证「生成前有约束 <-> 生成后有体检」永不脱节。
#
# 现役检测器：
#   quant_density    量化堆砌(跨单位换算堆叠 / 同句>=4处数量罗列)
#   numeric_overload 文学去量化检测(开篇/全文具象数字、钟表时刻、编号份数过载)
#   ai_flavor        AI味指数(连接词/修饰语/排比/句式/长句率/句首重复)
# 待建 naming_burst(人名轰炸)：中文分词方案未定，暂列 map 备忘
# ============================================================

import logging
import re
import statistics

log = logging.getLogger(__name__)


# ============================================================
# ★ 检测器一：量化密度（防"数字堆砌"AI 味）
# ============================================================
# 人类作者基准（实测采集库：中文数字+量词约 8/千字、堆砌句少）：
#   - 中文量化密度阈值：> 20/千字 才提示（人类 8-11，留足余量）
#   - 病态堆砌专测：跨单位换算堆叠（一年，三百六十五天）或同句 ≥4 处数量罗列
#   - 阿拉伯数量表达：> 12/千字 单独提示
# 只做软性减分提示（进 details → 重试反馈），不否决格式合规。
QUANT_CN_RE = re.compile(
    r"[一二两三四五六七八九十百千万]+\s*(?:个|只|条|张|把|位|名|岁|次|回|遍|趟|人|桌|碗|杯|盘|瓶|盒|包|"
    r"件|双|副|束|朵|棵|根|颗|粒|层|楼|间|户|页|份|笔|单|圈|步|米|公里|斤|克|毫升|元|角|分|天|日|夜|周|月|"
    r"年|小时|分钟|秒|通|封|本|辆|架|台|部|套|组|批|对|种|家|店)")
QUANT_ARAB_RE = re.compile(r"\d+\s*(?:个|只|条|张|把|位|名|岁|次|回|人|桌|碗|杯|件|双|元|块|天|年|小时|分钟|秒|层|斤)")
QUANT_DENSITY_CN = 20.0      # 中文量化表达 每千字 阈值（人类约 8-11，20 才提示）
QUANT_DENSITY_ARAB = 12.0    # 阿拉伯数量表达 每千字 阈值
QUANT_STACK_RATIO = 0.02     # 堆砌句比例阈值（validate_story_format 减分用）
# 病态堆砌专测（AI 特征，区别于正常单数使用）：
#   1) 跨单位换算/并列堆叠：一年，三百六十五天 / 三千二百块，四十七斤
#   2) 同句 ≥4 处量化（含量词）：数量罗列成清单
# 序数先行剥离（第一名/第二次/第七层 不是数量堆砌）
_QUANT_ORDINAL_RE = re.compile(r"第\s*[一二两三四五六七八九十百千万\d]+")
# 同量词重复列举：X岁，X岁 / X次，X次 / X年，X年（紧凑相邻）
QUANT_DUP_RE = re.compile(
    r"(?:[一二两三四五六七八九十百千万]+|\d+)\s*(岁|年|天|次|回|个|只|块|元)\s*[，、,\s]+"
    r"(?:[一二两三四五六七八九十百千万]+|\d+)\s*\1")
# 跨单位换算/并列堆叠：一年，三百六十五天 / 三千二百块，四十七斤
QUANT_CONVERT_RE = re.compile(
    r"(?:[一二两三四五六七八九十百千万]+|\d+)\s*(?:年|天|小时|分钟|块|元)\s*[，、,]+"
    r"(?:[一二两三四五六七八九十百千万]+|\d+)\s*(?:天|小时|分钟|秒|块|元)")
# 同句 ≥4 处普通量化（数量罗列成清单）
QUANT_TRIPLE_RE = re.compile(
    r"(?:[一二两三四五六七八九十百千万]+|\d+)\s*(?:个|只|条|张|位|次|回|人|桌|碗|杯|件|双|元|块|天|年|"
    r"小时|分钟|秒|层|斤|岁)")



# ============================================================
# ★ 人物命名密度检测（防"人名轰炸"——开头一堆名字的 AI 味）
# ============================================================
# 启发式：常用姓氏 + 1~2 字名 粗识别（噪声较大，仅用于"开头人名过载"
# 与"一次性全名"两个保守信号，阈值取高避免误伤）。
# 阈值（吸取人工抽查经验：人类开头 600 字通常 0~2 个真名）：
#   - 开头 1500 字真名 > 5 个 → 提示（一眼压力大）
#   - 全文出现 ≤2 次的全名占比 > 70% → 提示（一堆一次性名字）
def check_quant_density(text):
    """检查故事文本的"量化表达密度"（数字堆砌 AI 味信号）。

    返回 dict：
        quant_cn:        中文数字+量词 次数
        quant_arab:      阿拉伯数字+量词 次数
        density_cn:      中文量化 / 千字
        density_arab:    阿拉伯量化 / 千字
        stack_ratio:     含 ≥2 处量化表达的句子占比
        flagged:         是否命中任一阈值（True 则需要提示重写）
        reason:          人类可读的提示语（供 details/重试反馈）
        examples:        最多 3 个堆砌句示例
    """
    if not text or not text.strip():
        return {"flagged": False, "reason": "", "examples": []}
    # 去章节标题行，避免 "## **1**" 的编号被计入
    body_lines = [ln for ln in text.split("\n")
                  if ln.strip() and not re.match(r"^#{1,3}\s", ln.strip())]
    body = "\n".join(body_lines)
    total = len(re.sub(r"\s+", "", body))
    if total < 100:
        return {"flagged": False, "reason": "", "examples": []}

    # 逐句统计 + 病态堆砌专测
    sents = [s for s in re.split(r"[。！？…\n]+", body) if s.strip()]
    density_cn = len(QUANT_CN_RE.findall(body)) * 1000.0 / total
    density_arab = len(QUANT_ARAB_RE.findall(body)) * 1000.0 / total

    n_pair = 0
    n_triple = 0
    examples = []
    for s in sents:
        stripped = _QUANT_ORDINAL_RE.sub("", s)   # 先剥序数
        if not stripped.strip():
            continue
        conv = QUANT_CONVERT_RE.search(stripped)   # 跨单位换算堆叠（AI 典型病）
        triple = QUANT_TRIPLE_RE.findall(stripped) # 同句罗列（≥3 处）
        if conv:
            n_pair += 1
            if len(examples) < 3:
                examples.append(s[:50])
        elif len(triple) >= 4:
            n_triple += 1
            if len(examples) < 3:
                examples.append(s[:50])
    stack_ratio = (n_pair + n_triple) / max(len(sents), 1)

    reasons = []
    if density_cn > QUANT_DENSITY_CN:
        reasons.append(f"量化表达偏密（{density_cn:.1f}/千字）")
    if density_arab > QUANT_DENSITY_ARAB:
        reasons.append(f"阿拉伯数量表达偏多（{density_arab:.1f}/千字）")
    if n_pair > 0 or n_triple > 0:
        reasons.append(f"数字堆砌句 {n_pair + n_triple} 处"
                       f"（重复列举/换算/罗列式量化）")

    return {
        "quant_cn": len(QUANT_CN_RE.findall(body)),
        "quant_arab": len(QUANT_ARAB_RE.findall(body)),
        "density_cn": round(density_cn, 1),
        "density_arab": round(density_arab, 1),
        "stack_ratio": round(stack_ratio, 2),
        "flagged": bool(reasons),
        "reason": "；".join(reasons),
        "examples": examples,
    }


# ============================================================
# ★ 检测器一点五：numeric_overload（文学去量化检测 — v6.5）
#
# 背景（2026-12-23 用户实测复盘）：AI 写故事最顽固的「论文/笔录习惯」是
# 滥用具象化、量化数字——尤其在开篇前 100 字就塞满「第七号、十一张、十一双、
# 八票、第三十七页、上午十点二十、下午两点四十、四个小时、四十七份、1958年、
# 三百位、一亿两千万」。人读文学靠画面和情绪冲击，不靠数字统计。
#
# 设计原则：
#   1. 跳过独立章节编号行（1、2、## **1**、第一章）及题目点名要求的数字；
#   2. 跳过自然中文成语与常用口语（一瞬间、一会儿、三言两语、千万别、110 等）；
#   3. 重点拦截两类强 AI 味数字：
#      - 审计/笔录型数字（audit）：钟表几点几分、公元年份/精确月日、第X号/页/份/票/块、
#        精确小时/分钟/百分比、具体万亿/份/票/双/位人数；
#      - 具象数量词（general）：其余阿拉伯数字，以及 3 以上或复合中文数词+具象量词
#        （如「十一张」「三十四岁」「十二年」「二十多天」「七个人」）。
#      刻意放过「一个人/两个人/一声/两步/一眼/一天/两天/一半」等自然日常中文。
#   4. 两条触发线：
#      - 开篇窗口（正文前 220 字）：具象数字 >= 2 处即触发整改；
#      - 全文窗口（>=400 字）：具象数字密度 > 6.0/千字，或审计/笔录型数字 >= 4 处。
# ============================================================
_NUM_IDIOM_RE = re.compile(
    r"一举两得|一石二鸟|一分为二|一刀两断|一言九鼎|一目十行|一清二楚|一干二净|"
    r"一五一十|一模一样|一心一意|一举一动|一言一行|一朝一夕|一穷二白|一无所有|"
    r"一落千丈|一泻千里|一丝不苟|一知半解|一塌糊涂|一成不变|一帆风顺|一见钟情|"
    r"一拍即合|一蹴而就|一针见血|一诺千金|一掷千金|一视同仁|一败涂地|一网打尽|"
    r"一气呵成|一如既往|二话不说|三心二意|三言两语|三番两次|三令五申|三长两短|"
    r"三教九流|三更半夜|三生有幸|三思而后行|三头六臂|三五成群|四面八方|四分五裂|"
    r"四通八达|四脚朝天|五花八门|五颜六色|五湖四海|五体投地|五雷轰顶|五脏六腑|"
    r"六神无主|七嘴八舌|七手八脚|七零八落|七上八下|七窍生烟|七情六欲|八九不离十|"
    r"八面玲珑|半斤八两|九牛一毛|九死一生|九霄云外|十拿九稳|十有八九|十全十美|"
    r"十万火急|十指连心|百口莫辩|百发百中|百感交集|百依百顺|百折不挠|千方百计|"
    r"千叮万嘱|千军万马|千钧一发|千篇一律|千奇百怪|千山万水|千丝万缕|千真万确|"
    r"千差万别|万箭穿心|万无一失|万众一心|万分|千万别|千万不要|千万不能|千万小心|"
    r"千万记住|千万记得|千万不可|千万莫|万一|十分|十足|十成|百般|百倍|千百|"
    r"成千上万|千千万万|一万个|一瞬间|一会儿|一下子|一整天|一整夜|一辈子|一生一世|"
    r"第一时间|第一眼|第一句|第一声|第一次|第一天|第一回|第二天|第二次|"
    r"百分之百|十万八千里|一二三|"
    r"几千人|几百人|几十人|上千人|上百人|几万人|三回合|两回合|几回合"
)
_CHAPTER_LINE_SKIP_RE = re.compile(
    r"^(?:#{1,6}\s*\*{0,2}(?:\d+|[一二三四五六七八九十百千万零两]+)\*{0,2}"
    r"|#{1,6}\s*第\s*[0-9一二三四五六七八九十百千万零两]+\s*[章节回]"
    r"|第\s*[0-9一二三四五六七八九十百千万零两]+\s*[章节回]"
    r"|\d{1,2})\s*$"
)
_EMERGENCY_PHONE_RE = re.compile(r"(?<!\d)(?:110|119|120)(?!\d)")

_AUDIT_NUMERIC_PARTS = (
    # 1) 阿拉伯钟表时刻（10:20 / 14:40）
    r"(?:[01]?\d|2[0-3])\s*[:：]\s*[0-5]\d",
    # 2) 中文钟表时刻（上午十点二十 / 下午两点四十 / 凌晨三点半）
    r"(?:上午|下午|凌晨|晚上|中午|傍晚|早上|夜里|清晨)?[零一二两三四五六七八九十]+点"
    r"(?:[零一二三四五六七八九十]+分?|半|差[一二三四五六七八九十]+分?)",
    # 3) 公元年份与精确月日（1958年 / 2023年5月12日 / 3月15日）
    r"(?:19|20)\d{2}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?",
    r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]",
    # 4) 编号/笔录序数（第七号 / 第三十七页 / 第九块 / 第3条）
    r"第\s*(?:\d+|[三四五六七八九十百千万]+|[一二两三四五六七八九十百千万]{2,})\s*"
    r"(?:号|页|条|款|项|份|票|块|层|楼|排|座|批|案|卷|栏|行|张|个|名|双|间|户|位|次|天|年)",
    r"第\s*[一二两]\s*(?:号|页|条|款|项|份|票|块|排|座|批|案|卷|栏|行)",
    # 5) 精确时长/百分比（三分钟 / 四个小时 / 七十二小时 / 前十分钟 / 10分钟 / 80%）
    r"(?:前|后)?(?:\d+|[三四五六七八九十百千]+|[一二两三四五六七八九十百千]{2,})\s*"
    r"(?:多|余|来|几)?(?:个?小时|分钟|秒钟?|%)",
    # 6) 具象大额金额（四十七万 / 一亿两千万 / 两亿元 / 二十万；不误伤无前置数词的「亿元级」）
    r"(?:\d+(?:\.\d+)?\s*(?:万元|亿元|万|亿)|"
    r"[一二两三四五六七八九十百千零]+\s*(?:万|亿)(?:[零一二两三四五六七八九十百千万]+)?\s*(?:元|块|两|贯)?)",
    # 7) 公文份票人数（四十七份 / 十一份 / 十一双 / 八票 / 二十几号人 / 三百位）
    r"(?:\d+(?:\.\d+)?|[一二两三四五六七八九十百千零]{2,}|[三四五六七八九十百千]+)\s*"
    r"(?:多|余|来|几)?(?:页|份|票|笔|单|双|号人|位|名)",
)
_GENERAL_NUMERIC_PARTS = (
    # 8) 其余阿拉伯数字及带量词阿拉伯数字
    r"\d+(?:\.\d+)?(?:\s*(?:个|只|条|张|把|岁|次|回|遍|趟|人|桌|碗|杯|盘|瓶|盒|包|"
    r"件|副|层|楼|间|户|块|元|角|天|日|夜|周|个月|年|米|公里|斤|克|毫升|套|组|批|刀|枪|针|滴|千|百|折|成))?",
    # 9) 3以上或复合中文数词 + 具象量词（十一张 / 三十四岁 / 十二年 / 二十多天 / 七个人 / 五百块）
    r"(?:[一二两三四五六七八九十百千零]{2,}|[三四五六七八九十百千]+)"
    r"(?:多|余|来|几)?(?:个|只|条|张|把|岁|次|回|遍|趟|人|桌|碗|杯|盘|瓶|盒|包|"
    r"件|副|层|楼|间|户|块|元|天|日|夜|周|个月|年|步|米|公里|斤|克|毫升|套|组|批|封|本|通|辆|排|座|刀|枪|针|滴|周年)",
)
_AUDIT_NUMERIC_RE = re.compile("|".join(_AUDIT_NUMERIC_PARTS))
_CONCRETE_NUMERIC_RE = re.compile(
    "|".join(_AUDIT_NUMERIC_PARTS + _GENERAL_NUMERIC_PARTS)
)
NUMERIC_OPENING_WINDOW = 220
NUMERIC_OPENING_MAX = 1       # 开篇 220 字最多允许 1 处具象数字，>=2 即整改
NUMERIC_BODY_DENSITY_MAX = 6.0
NUMERIC_AUDIT_BODY_MAX = 3


def _title_exempt_numbers(title):
    """提取题目明确提到的数字表达，创作时按题目保留不误判。"""
    t = str(title or "")
    if not t:
        return set()
    tokens = set(re.findall(r"\d+(?:\.\d+)?", t))
    tokens.update(re.findall(r"[一二两三四五六七八九十百千万亿]{1,8}", t))
    return {tok for tok in tokens if tok}


def _scan_concrete_numbers(segment, exempt_tokens):
    cleaned = _NUM_IDIOM_RE.sub(lambda m: "　" * len(m.group(0)), segment)
    cleaned = _EMERGENCY_PHONE_RE.sub(lambda m: "　" * len(m.group(0)), cleaned)
    all_hits = []
    audit_hits = []
    for m in _CONCRETE_NUMERIC_RE.finditer(cleaned):
        tok = m.group(0).strip()
        if not tok:
            continue
        if exempt_tokens and (
            tok in exempt_tokens
            or any(ex in tok and len(ex) >= 2 for ex in exempt_tokens)
            or (tok.isdigit() and tok in exempt_tokens)
        ):
            continue
        all_hits.append(tok)
        if _AUDIT_NUMERIC_RE.fullmatch(tok):
            audit_hits.append(tok)
    return all_hits, audit_hits


def check_numeric_overload(text, title=""):
    """检查开篇与全文是否滥用具象化、量化数字（v6.5 文学去量化检测）。"""
    if not text or not str(text).strip():
        return {
            "flagged": False, "opening_flagged": False, "body_flagged": False,
            "opening_hits": 0, "total_hits": 0, "audit_hits": 0,
            "density_per_1000": 0.0, "opening_examples": [], "examples": [], "reason": "",
        }
    body_lines = [
        ln.strip() for ln in str(text).splitlines()
        if ln.strip() and not _CHAPTER_LINE_SKIP_RE.fullmatch(ln.strip())
    ]
    body = "\n".join(body_lines)
    flat = re.sub(r"\s+", "", body)
    if len(flat) < 30:
        return {
            "flagged": False, "opening_flagged": False, "body_flagged": False,
            "opening_hits": 0, "total_hits": 0, "audit_hits": 0,
            "density_per_1000": 0.0, "opening_examples": [], "examples": [], "reason": "",
        }
    exempt = _title_exempt_numbers(title)
    opening_seg = flat[:NUMERIC_OPENING_WINDOW]
    open_all, open_audit = _scan_concrete_numbers(opening_seg, exempt)
    body_all, body_audit = _scan_concrete_numbers(body, exempt)

    density = len(body_all) * 1000.0 / max(len(flat), 1)
    opening_flagged = len(open_all) > NUMERIC_OPENING_MAX
    body_flagged = len(flat) >= 400 and (
        density > NUMERIC_BODY_DENSITY_MAX or len(body_audit) > NUMERIC_AUDIT_BODY_MAX
    )

    reasons = []
    if opening_flagged:
        sample = "、".join(dict.fromkeys(open_all[:6]))
        reasons.append(f"开篇前{NUMERIC_OPENING_WINDOW}字具象数字过多（{len(open_all)}处：{sample}）")
    if body_flagged:
        sample = "、".join(dict.fromkeys((body_audit + body_all)[:8]))
        reasons.append(
            f"全文具象/笔录式数字过密（共{len(body_all)}处、{density:.1f}/千字，"
            f"笔录型{len(body_audit)}处：{sample}）"
        )
    return {
        "flagged": bool(reasons),
        "opening_flagged": opening_flagged,
        "body_flagged": body_flagged,
        "opening_hits": len(open_all),
        "total_hits": len(body_all),
        "audit_hits": len(body_audit),
        "density_per_1000": round(density, 1),
        "opening_examples": list(dict.fromkeys(open_all))[:6],
        "examples": list(dict.fromkeys(body_audit + body_all))[:8],
        "reason": "；".join(reasons),
    }


# ============================================================
# 段落长度分布分析 + 绘图
# ============================================================

# ============================================================
# AI 味指数（自 tools/ai_flavor_check.py 收敛；CLI 只是外壳）
# ============================================================

CONNECTORS = [
    "然而", "因此", "与此同时", "总而言之", "不可否认", "综上所述",
    "由此可见", "在这个", "让我们", "不禁让人", "意味深长",
    "值得一提的是", "不难发现", "这不仅仅是",
]
# 中文 AI 高频句式（正则）
PATTERN_SCORES = [
    (re.compile(r"一旦[^。，！？]{0,14}就"), 5),         # 一旦…就
    (re.compile(r"只有[^。，！？]{0,12}才"), 5),         # 只有…才
    (re.compile(r"遮羞布|面具|画皮|烟幕弹|锦囊|伪装成"), 5),  # 揭露式比喻
    (re.compile(r"最[^。，！？]{0,12}的地方在于|真正[^。，！？]{0,8}的是"), 5),  # 极值判断
]
FILLERS = [
    "仿佛", "似乎", "瞬间", "终于", "深深地", "默默地", "缓缓地",
    "淡淡地", "轻轻", "愣住了", "颤抖着", "微微",
    "喃喃", "猛然", "倏地", "低声", "心口", "眼底",
]
LONG_SENT_CHARS = 45
MAX_WINDOW_CHARS = 6000  # 检查前 6000 字（开头 AI 味最密集）


def _clean(text):
    text = re.sub(r"^#{1,6}\s*.*$", "", text, flags=re.M)  # 去除标题/章节头
    text = re.sub(r"^[\s]*[-*_]{3,}[\s]*$", "", text, flags=re.M)  # 分隔线
    return text


def _sentences(text):
    return [s.strip() for s in re.split(r"[。！？!?；;\n]", text) if s.strip()]


def check_ai_flavor(text):
    text = _clean(text or "")[:MAX_WINDOW_CHARS]
    sents = _sentences(text)
    if not sents:
        return None
    conn = sum(text.count(c) for c in CONNECTORS)
    fill = sum(text.count(f) for f in FILLERS)
    par = len(re.findall(r"(?:不仅仅|不只是|不是)[^。！？]{0,24}而是", text))
    pat = sum(1 for p, _ in PATTERN_SCORES if p.findall(text))
    long_n = sum(1 for s in sents if len(s) > LONG_SENT_CHARS)
    long_ratio = long_n / len(sents)
    starts = [s[:4] for s in sents if s]
    dup = sum(1 for i in range(1, len(starts)) if starts[i] == starts[i - 1])
    start_dup_ratio = dup / max(1, len(starts) - 1)
    avg_len = statistics.mean(len(s) for s in sents)

    score = 0
    score += min(24, conn * 6)
    score += min(30, fill * 3)   # 修饰语是最强判别信号（AI 每 6k 字 7-18 个，真人 0-2）
    score += min(24, par * 12)
    score += min(20, pat * 10)   # 关联句式/揭露比喻/极值判断
    if long_ratio > 0.25:
        score += 8
    if start_dup_ratio > 0.18:
        score += 10
    if avg_len > 38:
        score += 6
    total = min(100, score)

    metrics = {
        "连接词": conn, "修饰语": fill, "排比": par, "句式": pat,
        "长句比例": f"{long_ratio:.2f}",
        "句首重复": f"{start_dup_ratio:.2f}",
        "平均句长": round(avg_len, 1),
    }
    return metrics, total


def flavor_verdict(score):
    if score < 25:
        return "低（像人手写）"
    if score < 45:
        return "中（有一定AI味）"
    return "高（AI味明显）"


# ============================================================
# ★ 检测器三：scene_dump（惰性环境空镜 / 死描写）
#
# 只抓"规则可判定的硬形态"，审美留给 prompt 守则：
#   1) 空镜开场：正文前 ~200 字内 ≥2 个环境词且 0 个人物动作/对话
#   2) 纯景清场段：某段 ≥3 个环境词且 0 动作/对话/人称代词
# 环境词表与动作/人物排除表为规则近似，阈值取高防误伤。
# ============================================================
_ENV_WORDS = [
    "阳光", "月光", "星光", "灯光", "烛光", "路灯", "晨光", "夕照", "余晖",
    "窗外", "窗台", "窗帘", "窗纱", "落地窗", "玻璃", "门前", "门口", "走廊",
    "墙角", "墙脚", "天花板", "墙壁", "白墙", "地板", "地毯", "客厅", "房间",
    "屋子", "院子", "庭院", "街道", "马路", "路边", "街头", "巷子", "远处",
    "天边", "天空", "夜色", "夜幕", "细雨", "雨丝", "雨声", "雨滴", "雷声",
    "风声", "微风", "寒风", "树叶", "树影", "花坛", "尘埃", "光线", "光影",
    "雾气", "薄雾", "云层", "云影", "暮色", "昏暗", "幽暗", "寂静", "安静地",
    "空旷", "空荡荡", "冷清", "昏暗的", "明亮的", "金黄", "昏黄",
]
_ENV_ACT_SIGNS = [
    "他说", "她说", "我说", "他道", "她道", "我道", "心里", "突然",
    "猛地", "转身", "回头", "抬头", "低头", "推门", "进门", "下楼", "上楼",
    "喊了一声", "叫住", "哭了出来", "笑了笑", "站起来", "坐下", "躺着",
    "走进", "走出", "跑进", "跑出", "看了一眼", "望着", "盯着", "抓住",
    "握住", "抱着", "拿起", "放下", "问道", "答道", "说着",
    # 人物在场排除：空镜的本质是"没有人在场"，任何叙事主语都应阻断
    "我" , "你", "他", "她" , "我们", "你们", "他们", "自己",
]


def check_scene_dump(text):
    """检查"惰性环境空镜"（死描写）：空镜开场 / 纯景清场段。

    返回 dict：
        open_flagged:  空镜开场（前200字 ≥2 环境词 & 无人物动作/对话）
        para_flagged:  存在纯景清场段（≥3 环境词 & 无动作/人称）
        pure_para_n:   纯景段数量
        flagged:       是否命中任一阈值
        reason:        人类可读提示（details/重试反馈用）
    """
    import re
    if not text or not text.strip():
        return {"flagged": False, "open_flagged": False,
                "para_flagged": False, "pure_para_n": 0, "reason": ""}
    body_lines = [ln for ln in text.split(chr(10))
                  if ln.strip() and not re.match(r"^#{1,3}\s", ln.strip())]
    body = chr(10).join(body_lines)

    def env_count(s):
        return sum(1 for w in _ENV_WORDS if w in s)

    def act_count(s):
        return sum(1 for a in _ENV_ACT_SIGNS if a in s)

    # 空镜开场：前 200 字内 ≥2 环境词 & 无动作/对话
    head = body[:200]

    punct = '\'.…。！？!?\'"“”「」'
    head_text = re.sub(r"[\s%s]+" % punct, "", head)
    open_flagged = (env_count(head_text) >= 2
                    and act_count(head_text) == 0
                    and '"' not in head and "「" not in head)
    head_example = head[:40] if open_flagged else ""

    # 纯景清场段：按行（段）统计，≥3 环境词 & 0 动作 & 无对话引号
    pure_para_n = 0
    examples = []
    for p in body_lines:
        p = p.strip()
        if len(p) < 15:
            continue
        p_no_ws = re.sub(r"\s+", "", p)
        if (env_count(p_no_ws) >= 3 and act_count(p_no_ws) == 0
                and '"' not in p and "「" not in p):
            pure_para_n += 1
            if len(examples) < 3:
                examples.append(p[:50])
    para_flagged = pure_para_n >= 1

    reasons = []
    if open_flagged:
        reasons.append("空镜开场：前200字纯景物铺垫（无人物/动作/对话）")
    if para_flagged:
        reasons.append(f"纯景清场段 {pure_para_n} 个（{pure_para_n}处连续景物无人物动作）")
    return {
        "open_flagged": open_flagged,
        "para_flagged": para_flagged,
        "pure_para_n": pure_para_n,
        "flagged": bool(reasons),
        "reason": "；".join(reasons),
        "head_example": head_example,
        "examples": examples,
    }


# ============================================================
# ★ 检测器四：summary_opening（总结体开头 / 简介式引言）
#
# 背景（2026-09-19 用户口径）：经典模式最近几批的引言，常常写成一整段
# "全书简介"——"所有人都说…没人知道…只有我清楚…这场…可惜晚了"——把人物
# 关系、身世、牺牲、结局用评价句一次讲完，既没有场景也没有对话。用户原话：
# "每个字我都认识，但是完全抓不住重点，也完全入不了戏。"
#
# 实测（2026-09-19 批次 19 篇 vs 采集参考 35 篇，都只看引言前 10 句）：
#   引言含对话比例      16%   vs 100%
#   抽象评价句占比      0.30  vs 0.00
#   具体名词密度(/百字) 0.72  vs 2.40
# 参考素材的开篇是"微型场景"（谁 + 做了什么 + 一句原话），我们的是"简介"。
#
# 只抓三种规则可判定的硬形态（审美交给 prompt 守则，与 scene_dump 同思路）：
#   A 总结体模板 >=2 处（所有人都…/没人知道…/只有我…/到头来…/这场…）
#   B 性格自述开场（我不会…/我从不…/我这人…）
#   C 评价句占比 >= 50%（整段在下结论、讲道理，没有一件事在发生）
# 三种都要求"引言一句对话都没有"——对话是场景存在的最低证据。
# 阈值取自实测：采集参考 35 篇误报 0 篇；全库命中率约 2%（历史批次多为 4-11%，
# 2026-09 批次 21%）。
# ============================================================
_SUMMARY_TPL = [
    "所有人都", "所有人都在", "没人知道", "没人看", "没人问", "只有我",
    "到头来", "这场", "更讽刺的是", "全世界都", "在所有人眼里",
    "这一世", "前世", "重活", "这座", "从来不是", "活不过",
]
_SUMMARY_EVAL = [
    "从来", "终究", "到头来", "其实", "原来", "注定", "遗憾", "心疼",
    "卑微", "偏爱", "深情", "冷漠", "绝望", "讽刺", "世人", "体面",
    "尊严", "执念", "薄情", "绝情", "懂事", "满场", "人人", "全城",
    "全网", "全世界", "所有人", "没人", "只有我", "以为", "清楚",
    "明白", "想通", "认定", "自以为", "一生", "半生", "余生",
]
_SUMMARY_SELF = [
    "我不会", "我从不", "我是一个", "我这人", "我这个人", "我讨厌", "我最",
]


def _summary_intro(text):
    """取引言（第一个章节标题之前的部分）；找不到标题时退回首 24 段。"""
    lines = [ln for ln in (text or "").split(chr(10))]
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s:
            continue
        if s.startswith("#") or (s.isdigit() and len(s) <= 2) \
                or (s.startswith("第") and s.endswith(("章", "节", "回"))):
            return chr(10).join(lines[:i])
    return chr(10).join(lines[:24])


def check_summary_opening(text):
    """检查"总结体开头"：引言是故事简介/情绪自述，而不是一个正在发生的场景。

    返回 dict：
        flagged:        是否命中
        reason:         人类可读提示（details / 重试反馈用）
        quote_paras:    引言里带对话引号的段落数
        template_hits:  总结体模板命中数
        eval_ratio:     评价句占比
        head_example:   引言前三句（日志核对用）
    """
    import re
    if not text or not text.strip():
        return {"flagged": False, "reason": "", "quote_paras": 0,
                "template_hits": 0, "eval_ratio": 0.0, "head_example": ""}

    intro = _summary_intro(text)
    paras = [p.strip() for p in intro.split(chr(10)) if p.strip()]
    flat = re.sub("[ " + chr(10) + chr(9) + chr(12288) + "]+", "", intro)
    if len(flat) < 40:            # 太短谈不上"简介体"，不判
        return {"flagged": False, "reason": "", "quote_paras": 0,
                "template_hits": 0, "eval_ratio": 0.0, "head_example": flat[:60]}

    quote_paras = sum(1 for p in paras
                      if ("「" in p or "“" in p or '"' in p))
    template_hits = sum(sum(1 for w in _SUMMARY_TPL if w in p) for p in paras)

    sents = [s for s in re.split("[。！？!?…；;]+", flat) if s.strip()]
    eval_n = sum(1 for s in sents if any(w in s for w in _SUMMARY_EVAL))
    eval_ratio = eval_n / max(1, len(sents))
    head2 = "".join(sents[:2])
    self_trait = any(w in head2 for w in _SUMMARY_SELF)

    reasons = []
    if quote_paras == 0:
        if template_hits >= 2:
            reasons.append("总结体开场（所有人都…/没人知道… 类评价句 %d 处，"
                           "引言无一句对话）" % template_hits)
        if self_trait:
            reasons.append("性格自述开场（引言无场景、无对话，只在介绍自己是什么人）")
        if eval_ratio >= 0.5 and not reasons:
            reasons.append("引言 %.0f%% 的句子在下结论/讲道理（无场景、无对话）"
                           % (eval_ratio * 100))
    return {
        "flagged": bool(reasons),
        "reason": "；".join(reasons),
        "quote_paras": quote_paras,
        "template_hits": template_hits,
        "eval_ratio": round(eval_ratio, 2),
        "head_example": " / ".join(sents[:3])[:60],
    }


# ============================================================
# 注册表：id -> 检测函数。返回约定：quant_* / scene_dump 为
# dict(flagged/reason…)；ai_flavor 为 (metrics, score)/None。
# ============================================================
DETECTORS = {
    "quant_density": check_quant_density,
    "numeric_overload": check_numeric_overload,
    "ai_flavor": check_ai_flavor,
    "scene_dump": check_scene_dump,
    "summary_opening": check_summary_opening,
}

# 提示词小节 <-> 检测器 对应表（生成侧约束与本地质检同源）
PROMPT_RULE_MAP = {
    "行文去AI味守则": ["ai_flavor"],
    "量化克制守则": ["quant_density"],
    "文学去量化守则": ["numeric_overload"],
    "人物命名与出场守则": [],  # naming_burst 待中文分词方案落地
    "环境与场景描写守则": ["scene_dump"],
    "开篇事件化守则": ["summary_opening"],
}


# ============================================================
# 题材分类（看板/反馈闭环共用，单一事实源）
# 规则顺序即优先级：标题+正文开头命中即归入，未命中为「其他」。
# 原定义位于 webui/published.py，2026-08 下沉以被 core/feedback_loop
# 与 workflows 选题打分复用（前端 /api/dashboard 语义保持不变）。
# ============================================================

GENRE_RULES = [
    ("双男主/耽美", re.compile(r"双男主|耽美|同性|bl|攻受", re.I)),
    ("甜文", re.compile(r"甜|齁甜|高甜|甜宠", re.I)),
    ("虐文/火葬场", re.compile(r"虐|追妻|火葬场|渣|破镜重圆|悔", re.I)),
    ("古言", re.compile(r"古言|古代|古风|宫斗|宅斗|穿越|嫡|王爷|太子", re.I)),
    ("悬疑/灵异", re.compile(r"悬疑|灵异|恐怖|鬼|惊悚|凶杀|连环杀|细思恐极", re.I)),
    ("重生", re.compile(r"重生|重来一世|再来一世|重新活", re.I)),
    ("仙侠/玄幻", re.compile(r"仙侠|玄幻|修仙|修真|御剑|师父|掌门", re.I)),
    ("现言/霸总", re.compile(r"现言|霸总|总裁|豪门|恋爱|男友|老公|青梅", re.I)),
    ("科幻/脑洞", re.compile(r"科幻|末日|未来|机器|外星|ai|丧尸|平行", re.I)),
    ("微小说", re.compile(r"微小说|百字|100字|十个字|七个字|一个词|一句话", re.I)),
]


def classify_genre(text):
    """按标题+正文开头识别题材，返回规则名或「其他」。

    text 传标题与正文拼成的字符串；检测对文本长度不敏感（内部截断
    前 120 字符，与看板历史规则一致）。
    """
    text = (text or "").strip()[:120]
    for name, pattern in GENRE_RULES:
        if pattern.search(text):
            return name
    return "其他"


# ============================================================
# 题型分类（问题形态，区别于上面的「题材」）
#
# 2026-09-23 效果复盘：真正拉开差距的不是题材也不是文笔，而是**问题形态**——
# 46 篇有反馈稿件的阅读/天中位：命题作文/微小说 2.0、求推荐 13.4、观点/讨论 28.5。
# 「以…为开头写一篇微小说」这类题的读者池天生就小，写进去等于把一天的配额
# 丢进没人走的巷子。这里只做分类，乘数由 config.story.TOPIC_TYPE_* 决定。
# ============================================================

TOPIC_TYPE_RULES = [
    ("命题作文", re.compile(
        r"为开头|以「|以“|写一个|写一篇|写一段|微小说|十个字|七个字|"
        r"一句话|100字|一百字|用\d+字|编一个|续写")),
    ("观点讨论", re.compile(
        r"为什么|为何|如何|怎么|什么叫做|什么是|评价|看法|体验|"
        r"是不是|算不算|真的|该不该")),
    ("求推荐", re.compile(r"推荐|有哪些|有没有|哪些|好看|求|安利|书单")),
]


def classify_topic_type(title):
    """问题形态分类：命题作文 / 观点讨论 / 求推荐 / 其他。

    只吃标题（推荐页卡片给的就是标题），命中顺序即优先级。
    """
    text = (title or "").strip()[:120]
    for name, pattern in TOPIC_TYPE_RULES:
        if pattern.search(text):
            return name
    return "其他"


def order_prefer_large_audience(items, title_key="title"):
    """把「受众面更大」的题型排到前面（稳定排序，其余顺序不动）。

    为什么要单独一个排序函数（2026-09-24 日志实证）：题型折扣只作用在候选卡片
    打分上，而最终选题还要过一道「大模型筛选」——那天它就把一篇命题作文
    （「怎样以「一觉醒来我变成了一只猫」为题写一篇小说」）挑成了最佳，
    折扣等于白打。这里在**保留候选**里把非命题作文提到前面：
    全都是/全都不是命题作文时，顺序原样不变（大模型的判断仍然算数）。
    """
    try:
        items = list(items or [])
        if len(items) < 2:
            return items
        big = [it for it in items
               if classify_topic_type((it or {}).get(title_key)) != "命题作文"]
        small = [it for it in items
                 if classify_topic_type((it or {}).get(title_key)) == "命题作文"]
        return big + small if big and small else items
    except Exception:             # noqa: BLE001 排序永远不该阻断选题
        return list(items or [])


def topic_type_multiplier(title, penalty=None):
    """题型先验乘数（保留供离线分析；v6.7.0 起退出自动选题决策）。"""
    try:
        from config import story as story_config
        enabled = bool(getattr(story_config, "TOPIC_TYPE_PRIOR_ENABLE", False))
        cfg_penalty = getattr(story_config, "TOPIC_TYPE_PENALTY", 0.4)
    except Exception:
        return 1.0
    if not enabled:
        return 1.0
    if classify_topic_type(title) != "命题作文":
        return 1.0
    p = cfg_penalty if penalty is None else penalty
    try:
        p = float(p)
    except (TypeError, ValueError):
        return 1.0
    return p if 0 < p <= 1 else 1.0


# ============================================================
# v6.9.1 题材红线确定性检测（禁丧葬白事、轻浮消费生死与灵异鬼怪）
# ============================================================
# 严格保护正常非鬼怪悬疑/刑侦/古言/情感（如「我娘生前」「外婆去世」「凶手/命案」
# 以及常见言情词「阴湿男鬼」），只精准拦截：
#   1. 丧葬/白事职业与仪式核心设定（入殓师、哭丧、殡仪馆、捞尸、公墓值夜、冲喜等）；
#   2. 拿骨灰/遗体当反差包袱或轻浮段子；
#   3. 灵异鬼怪、阴间地府、凶宅怪谈核心设定。

_FUNERAL_CAREER_RE = re.compile(
    r"入殓师?|遗体化妆|殡仪馆|火葬场|火化间|火化工|哭丧|哭灵|职业哭|"
    r"丧葬|白事一条龙|干白事|做白事|主持.{0,4}(?:葬礼|白事)|骨灰寄存|给人送终|替人送终|送终专业|抬棺|"
    r"扎纸人|扎纸匠|纸扎铺|捞尸人?|缝尸|背尸|赶尸|"
    r"停尸间|太平间|公墓值夜|守墓人?|冥婚|配阴婚|阴亲|冲喜"
)
_FUNERAL_PROP_RE = re.compile(
    r"骨灰盒?|寿衣|灵堂|出殡|纸人|棺材|棺盖|棺木|头七|烧纸钱?|"
    r"守灵|坟地|坟头|墓碑|火化证明|遗体"
)
_BONE_ASH_JOKE_RE = re.compile(
    r"骨灰盒?[\s\S]{0,18}(?:做成|撒进|倒进|拌进|拿去|扬了|冲进|当成|"
    r"寄给|快递|到付|塞进|放进|装进|外卖|拍卖|烟花|单车|车筐|面粉)"
)
_PORTRAIT_GAG_RE = re.compile(
    r"(?:抱着|举着|拎着|扛着|拿着)[\s\S]{0,12}遗像[\s\S]{0,24}(?:闯|冲进|拍卖|竞拍|押|保证金|抵押|相亲|婚礼|公司|谈判)|"
    r"遗像[\s\S]{0,16}(?:押在这儿|当保证金|抵押|拍卖|抵债|凑数)"
)
_SUPERNATURAL_HORROR_RE = re.compile(
    r"鬼魂|女鬼|男鬼|厉鬼|冤魂|孤魂野鬼|恶鬼|撞鬼|闹鬼|鬼屋|凶宅|招魂|驱魔|鬼故事|恐怖故事|"
    r"阴间|地府|黑白无常|阴差|鬼市|冥币|阴气森森|厉鬼索命|诈尸|僵尸|降头|邪祟|"
    r"人皮|鬼嘴|恶煞|鬼打墙|借尸还魂|还魂妆|托梦"
)
_UNMISTAKABLE_HORROR_HEAD_RE = re.compile(
    r"人皮|鬼嘴|恶煞|厉鬼|还魂妆|诈尸|女鬼|鬼魂|闹鬼|凶宅|阴间|地府|鬼故事|恐怖故事"
)


def check_avoided_theme(text, title=""):
    """零 LLM 确定性检测丧葬白事、轻浮消费生死与灵异鬼怪越界设定。"""
    raw = str(text or "").strip()
    if not raw:
        return {"flagged": False, "reason": "", "categories": [], "examples": []}
    # 豁免常见言情人设/题材词「阴湿男鬼」「追妻火葬场」，避免误伤正常甜虐言情
    cleaned = raw.replace("阴湿男鬼", "").replace("追妻火葬场", "")
    head = cleaned[:380]

    head_careers = sorted(set(_FUNERAL_CAREER_RE.findall(head)))
    all_careers = sorted(set(_FUNERAL_CAREER_RE.findall(cleaned)))
    career_hits = _FUNERAL_CAREER_RE.findall(cleaned)

    head_props = sorted(set(_FUNERAL_PROP_RE.findall(head)))
    all_props = sorted(set(_FUNERAL_PROP_RE.findall(cleaned)))
    prop_hits = _FUNERAL_PROP_RE.findall(cleaned)

    bone_ash_joke = _BONE_ASH_JOKE_RE.findall(cleaned)
    portrait_gag = _PORTRAIT_GAG_RE.findall(cleaned)
    head_bone_ash_n = head.count("骨灰")

    head_ghosts = sorted(set(_SUPERNATURAL_HORROR_RE.findall(head)))
    all_ghosts = sorted(set(_SUPERNATURAL_HORROR_RE.findall(cleaned)))
    ghost_hits = _SUPERNATURAL_HORROR_RE.findall(cleaned)
    all_unmistakable_horror = sorted(set(_UNMISTAKABLE_HORROR_HEAD_RE.findall(cleaned)))

    categories = []
    reasons = []
    examples = []

    if all_careers:
        ex = (head_careers or all_careers)[:4]
        categories.append("funeral_career")
        reasons.append(f"丧葬白事职业/设定（{'、'.join(ex)}）")
        examples.extend(ex)
    elif bone_ash_joke or portrait_gag or head_bone_ash_n >= 2:
        categories.append("bone_ash_gag")
        reasons.append("拿骨灰/遗像/亲人身后事作噱头或段子")
        examples.append("遗像" if portrait_gag and not bone_ash_joke else "骨灰")
    elif (
        len(head_props) >= 2
        or (head_props and len(prop_hits) >= 4)
        or len(all_props) >= 4
    ):
        ex = (head_props or all_props)[:4]
        categories.append("funeral_props")
        reasons.append(f"丧葬/遗体/骨灰意象过密（{'、'.join(ex)}）")
        examples.extend(ex)

    if (
        all_unmistakable_horror
        or len(head_ghosts) >= 2
        or (head_ghosts and len(ghost_hits) >= 3)
        or len(all_ghosts) >= 3
        or len(ghost_hits) >= 5
    ):
        ex = (all_unmistakable_horror or head_ghosts or all_ghosts)[:4]
        categories.append("supernatural_horror")
        reasons.append(f"灵异鬼怪/阴间设定（{'、'.join(ex)}）")
        examples.extend(ex)

    return {
        "flagged": bool(reasons),
        "reason": "；".join(reasons),
        "categories": categories,
        "examples": list(dict.fromkeys(examples))[:6],
    }


