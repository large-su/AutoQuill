# ============================================================
# core/zhihu_format.py — 知乎体标准化排版引擎与格式自查器（v6.6.6）
#
# 职责（纯本地零 LLM 调用、确定性、严格幂等）：
#   1. 对话引号标准化：成对弯引号 “...” → 直角引号 「...」，
#      引号内嵌套单引号 ‘...’ → 『...』，保留系统提示 【...】；
#   2. 分节编号标准化：将连续 01/02、1、/1.、【1】/〖1〗、第1节等
#      统一为纯数字独占一行 1 / 2 / 3…（不加前导零、顿号、点或小标题）；
#   3. 移动端短段与对话独立成段：剥离段首缩进（顶格写），消除单换行黏连与
#      装饰分隔线，在完整句末/收引号安全边界拆分超长砖墙段（默认目标 ≤72 字、
#      超过 85 字触发拆分），保护「对话 + 插叙提示语」不被误切；
#   4. 冗余破折号克制：保留对话「」内打断破折号，清理正文区泛滥的 ——；
#   5. 知乎体自查摘要（zhihu_format_audit）：统计导语长度、章节数、均段长、
#      长段砖墙数、残留弯引号等供 Studio 本地体检与回归测试消费。
# ============================================================

from __future__ import annotations

import re
from itertools import accumulate

from core.story_text import (
    _PAIR_ENDS,
    _chapter_changes,
    _outside_pairs,
    count_chapter_headings,
    fix_story_format,
    has_leading_structural_label,
    is_chapter_heading_line,
    story_content_issues,
    strip_structural_labels,
    trim_excess_em_dashes,
)

# 可归一化的非标准章节行（仅在构成 1,2,3... 连续序列且 ≥3 节时转换）
_CN_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    "十一": 11, "十二": 12, "十三": 13, "十四": 14, "十五": 15,
    "十六": 16, "十七": 17, "十八": 18, "十九": 19, "二十": 20,
}

# 保留已有标准 ## **N**（兼顾历史单测契约）与纯数字 N；
# 其余变体（01、1、/1.、【1】、〖1〗、第1节、第一章、### 01 等）归一为纯数字 N。
_CHAPTER_VARIANT_RE = re.compile(
    r"^(?:"
    r"#{1,6}\s*\*{0,2}(0\d|[1-9]\d?)\*{0,2}"
    r"|(0\d|[1-9]\d?)\s*[、.．:：]"
    r"|(0\d)"
    r"|[【〖\[](0?\d|[1-9]\d?)[】〗\]]"
    r"|(?:#{1,6}\s*)?第\s*(0?\d|[1-9]\d?|[一二三四五六七八九十]{1,3})\s*[章节回]"
    r")$"
)
_CHAPTER_PURE_OR_MD_RE = re.compile(r"^(?:##\s*\*\*([1-9]\d?)\*\*|([1-9]\d?))$")

# 独立装饰分隔线（非正文内容）
_DECORATIVE_DIVIDER_RE = re.compile(r"^[\-\*=_~—·•]{3,}\s*$")
# 末行常见独立收尾标记（仅剥离位于文末的独立标记行，绝不误伤正文句子）
_TRAILING_END_MARKER_RE = re.compile(
    r"^(?:end\.?|the\s+end\.?|收尾[。.]?|[（(\[【\-\s—]*(?:全文完|完结|完|正文完)[）)\]】\-\s—。.]*|备案号[:：][A-Za-z0-9_-]{8,})$",
    re.I,
)

# 配对 ASCII 双引号（仅限同行且包含中文，避免误伤英文/HTML/JSON）
_CJK_ASCII_QUOTE_RE = re.compile(r'"([^"\n]*[\u4e00-\u9fff][^"\n]*)"')

# 紧跟在收引号后的说话提示语（如「我冲着空碑喊，」「他说。」），不能在其前硬拆段
_SPEAKER_TAG_AFTER_QUOTE_RE = re.compile(
    r"^[^\n。！？「」『』：:]{0,14}(?:说|道|问|答|喊|叫|笑|哼|叹|回|接|补|骂|催|嚷|低声|轻声|冷声|沉声|嘀咕|嘟囔)"
    r"[^\n。！？「」『』：:]{0,8}[。！？]"
)
_MID_QUOTE_BEAT_RE = re.compile(r"^[^\n。！？「」『』：:]{1,20}[，,]\s*「")


def _parse_chapter_candidate(line):
    """返回 (num: int, needs_normalize: bool) 或 None。"""
    s = (line or "").strip()
    if not s:
        return None
    m_pure = _CHAPTER_PURE_OR_MD_RE.fullmatch(s)
    if m_pure:
        val = int(m_pure.group(1) or m_pure.group(2))
        return (val, False)
    m_var = _CHAPTER_VARIANT_RE.fullmatch(s)
    if not m_var:
        return None
    raw = next((g for g in m_var.groups() if g is not None), None)
    if raw is None:
        return None
    if raw in _CN_DIGITS:
        return (_CN_DIGITS[raw], True)
    try:
        val = int(raw)
    except ValueError:
        return None
    if 1 <= val <= 50:
        return (val, True)
    return None


def normalize_chapter_headings(text):
    """将连续 1,2,3… 的非标准章节标记（01/1、/1./【1】/〖1〗/第1节等）统一为纯数字行。

    严格约束：
      - 必须从 1 开始严格递增（1, 2, 3…）且至少 3 节；
      - 倒计时（3/2/1）、断档数字或正文内数字绝不改动；
      - 已规范的纯数字 `1` 与历史 Markdown `## **1**` 保持原样。
    """
    if not text or not str(text).strip():
        return text
    lines = str(text).split("\n")
    # 变体清理允许引言中先有其他数字，旧的裸章节恢复则要求首个数字就是 1。
    changes = _chapter_changes(lines, _parse_chapter_candidate, seek_first=True)
    for idx, number in changes:
        lines[idx] = str(number)
    return "\n".join(lines) if changes else text


def _convert_line_quotes(line):
    """单行弯引号安全转直角引号「」/『』（成对闭合时才转换，错乱引号保持原样）。"""
    if not line:
        return line
    # 先校验双弯引号 “...” 是否严格配对
    out = line
    # 先转双弯引号，再用已形成的外层「」判断单弯引号的层级。
    # 两种引号分别校验，一种不平衡时保留该种原文，不影响另一种。
    for opening, closing in (("“", "”"), ("‘", "’")):
        if opening not in out or closing not in out:
            continue
        depth = corners = 0
        chars = []
        for ch in out:
            if ch == closing:
                depth -= 1
                if depth < 0:
                    break
            if ch == opening or ch == closing:
                nested = depth > 0 if opening == "“" else corners > 0
                if ch == opening:
                    chars.append("『" if nested else "「")
                    depth += 1
                else:
                    chars.append("』" if nested else "」")
            else:
                if ch == "「":
                    corners += 1
                elif ch == "」":
                    corners = max(0, corners - 1)
                chars.append(ch)
        if depth == 0:
            out = "".join(chars)

    # 同行配对的 ASCII 直双引号（仅限包裹含汉字对白且不在 HTML/JSON 标签内）
    if '"' in out and out.count('"') % 2 == 0 and "<" not in out and "{" not in out:
        out = _CJK_ASCII_QUOTE_RE.sub(r"「\1」", out)

    return out


def convert_to_corner_quotes(text):
    """全文弯引号安全转换为知乎体直角引号「」/『』，保留系统框【】与书名号《》。"""
    if not text:
        return text
    return "\n".join(_convert_line_quotes(line) for line in str(text).split("\n"))


def _outer_split_points(para):
    """定位段落中安全的外层（嵌套深度 0）句末切分点。

    规则：
      - 绝不切在 「」/『』/（）/【】/《》 内部；
      - 遇到 [。！？…]+ 且紧接其后不是闭括号，视为安全句末；
      - 遇到 [。！？…]+[」』]（完整引号句子收尾），除非后文是紧跟的说话归属
        （如「我冲着空碑喊，『…』」或「他说。」），否则视为安全切分点（可让对话独立成段）。
    """
    points = []
    for i in _outside_pairs(para, quote_ends=True):
        end = i + 1
        if end == len(para):
            break
        if para[i] in "。！？…":
            # 连续句末标点只取最后一个，后接闭括号则留给上层引文处理。
            if para[end] not in "。！？…" and para[end] not in _PAIR_ENDS:
                points.append(end)
        elif para[i] in "」』" and i and para[i - 1] in "。！？…":
            rest = para[end:].lstrip()
            if (rest and rest[0] not in "，,、；;：:。！？…"
                    and not _MID_QUOTE_BEAT_RE.match(rest)
                    and not _SPEAKER_TAG_AFTER_QUOTE_RE.match(rest)):
                points.append(end)
    return points


def _split_one_paragraph(para, max_len=60, trigger_len=72):
    """将单段超长正文按安全句末边界拆分为移动端友好的知乎短段。"""
    if len(para) <= trigger_len or is_chapter_heading_line(para):
        return [para]
    points = _outer_split_points(para)
    if not points:
        return [para]
    chunks = []
    start = 0
    last = 0
    for pt in points:
        if pt - start > max_len and last > start:
            chunks.append(para[start:last].strip())
            start = last
        last = pt
        # 若当前已凑够一段且收尾是独立完整对话引号「...」，果断独立成段
        if (last - start >= 36
                and para[last - 1] in ("」", "』")
                and len(para) - last >= 12):
            chunks.append(para[start:last].strip())
            start = last
    tail = para[start:].strip()
    if tail:
        if len(tail) > max_len and start < last < len(para):
            head = para[start:last].strip()
            rem = para[last:].strip()
            if head:
                chunks.append(head)
            if rem:
                chunks.append(rem)
        else:
            chunks.append(tail)
    return [c for c in chunks if c]


_CONTINUATION_TAIL_CHARS = ("，", ",", "、", "；", ";")
_CONTINUATION_HEAD_CHARS = ("，", ",", "、", "；", ";", "：", ":", "。", "！", "？")
_NON_JOIN_MARKDOWN_RE = re.compile(r"^(?:#{1,6}\s+|[-*+]\s+|\d+[.)、]\s+|>\s*|```|~~~)")
_DIALOGUE_LINE_START_CHARS = ("「", "『", "“", "‘", '"', "【")


def _preserve_line_break(line):
    """章节、分隔线、列表和引用各自独立成行。"""
    return (is_chapter_heading_line(line) or bool(_DECORATIVE_DIVIDER_RE.fullmatch(line))
            or bool(_NON_JOIN_MARKDOWN_RE.match(line)))


def _merge_broken_single_newlines(raw_text):
    """保守修复明显属于同一句的逗号后/标点前单换行。

    严格保留：真实空行分段、章节编号、Markdown 标题/列表/引用/代码块与独立对话起始行。
    """
    blocks = re.split(r"\n[ \t\u3000]*\n+", raw_text)
    merged_blocks = []
    for block in blocks:
        out = []
        for raw_line in block.split("\n"):
            line = raw_line.strip(" \t\u3000\u200b\u200c\u200d\ufeff")
            if not line:
                continue
            if (out and (out[-1].endswith(_CONTINUATION_TAIL_CHARS)
                         or line.startswith(_CONTINUATION_HEAD_CHARS))
                    and not line.startswith(_DIALOGUE_LINE_START_CHARS)
                    and not _preserve_line_break(out[-1]) and not _preserve_line_break(line)):
                out[-1] += line
            else:
                out.append(line)
        if out:
            merged_blocks.append("\n".join(out))
    return "\n\n".join(merged_blocks)


def split_zhihu_paragraphs(text, max_len=60, trigger_len=72):
    """知乎移动端排版：顶格去缩进、去装饰分隔线、修复句中误换行、每段空行隔开、拆超长砖墙段。"""
    if not text or not str(text).strip():
        return text
    raw = str(text).replace("\r\n", "\n").replace("\r", "\n")
    raw = _merge_broken_single_newlines(raw)
    out_paras = []
    for line in raw.split("\n"):
        if not line or _DECORATIVE_DIVIDER_RE.fullmatch(line):
            continue
        out_paras.extend(_split_one_paragraph(line, max_len=max_len, trigger_len=trigger_len))
    return "\n\n".join(out_paras)


def auto_insert_section_numbers(text, *, min_chars=3000, min_sections=5, max_sections=8):
    """仅对「已完整成稿但通篇漏写分节编号（0 节）」的长故事做确定性兜底分节。

    安全边界（宁缺毋滥、严格幂等）：
      - 已有任意章节号（count > 0）或篇幅不足 min_chars 或段落不足 24 段时原样返回；
      - 第 1 节放在前 ~100–200 字精炼导语之后，后续各节尽量落在非对话起的自然场景段边界；
      - 绝不改写任何正文文字，仅插入纯数字独占一行 1、2、3…。
    """
    if not text or not str(text).strip():
        return text
    cleaned = str(text).strip()
    if count_chapter_headings(cleaned) > 0:
        return text
    if len(cleaned) < int(min_chars or 3000):
        return text
    paras = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
    if len(paras) < 24:
        return text

    def _is_dialogue_start(p):
        return bool(p) and p[0] in ("「", "『", "“", '"', "—")

    # 1. 定位导语结束位置（目标 100–180 字，至少 2 段、最多 6 段）
    lead_idx = None
    lead_chars = 0
    for idx in range(min(6, len(paras) - 18)):
        lead_chars += len(re.sub(r"\s+", "", paras[idx]))
        if idx >= 1 and lead_chars >= 95:
            lead_idx = idx + 1
            break
    if lead_idx is None:
        lead_idx = min(3, len(paras) - 18)

    body = paras[lead_idx:]
    body_lens = [len(re.sub(r"\s+", "", p)) for p in body]
    total_body = sum(body_lens)
    if total_body < 2400 or len(body) < 16:
        return text

    target_n = max(min_sections, min(max_sections, round(total_body / 750)))
    target_n = min(target_n, max(4, len(body) // 4))
    step = total_body / target_n

    # 2. 在每个目标字数边界附近挑选最自然的非对话起段位置
    cum = list(accumulate(body_lens))
    cut_indices = [0]
    for sec_i in range(1, target_n):
        want = step * sec_i
        prev_cut = cut_indices[-1]
        min_idx = prev_cut + 3
        max_idx = len(body) - 3 * (target_n - sec_i)
        if min_idx > max_idx:
            break
        # 找离目标字数最近的候选，优先不以对话开头的自然叙事段
        best_idx = min(range(min_idx, max_idx + 1), key=lambda k: abs(cum[k - 1] - want))
        window = range(max(min_idx, best_idx - 2), min(max_idx, best_idx + 2) + 1)
        non_dlg = [k for k in window if not _is_dialogue_start(body[k])]
        if non_dlg:
            best_idx = min(non_dlg, key=lambda k: abs(cum[k - 1] - want))
        cut_indices.append(best_idx)

    if len(cut_indices) < 4:
        return text

    out = list(paras[:lead_idx])
    for sec_no, start_i in enumerate(cut_indices, 1):
        end_i = cut_indices[sec_no] if sec_no < len(cut_indices) else len(body)
        out.append(str(sec_no))
        out.extend(body[start_i:end_i])
    return "\n\n".join(out)


def _strip_trailing_end_markers(text):
    """剥离文末残留的独立收尾标记行（end. / 收尾。 / （全文完） / 备案号 等），幂等且不碰正文。"""
    if not text:
        return text
    lines = str(text).split("\n")
    while lines:
        last = lines[-1].strip()
        if not last or _TRAILING_END_MARKER_RE.fullmatch(last):
            lines.pop()
        else:
            break
    return "\n".join(lines)


def format_zhihu_story(text, *, max_para_len=60, trigger_para_len=72):
    """知乎体终稿标准化主入口（确定性、严格幂等、不掩盖元内容故障）。"""
    if not text or not str(text).strip():
        return text
    raw = fix_story_format(text)
    # 含明确模型元内容/JSON 泄漏的原样交回上游门禁拦截，绝不静默修饰掩盖
    if story_content_issues(raw):
        return raw
    formatted = strip_structural_labels(raw)
    formatted = _strip_trailing_end_markers(formatted)
    formatted = normalize_chapter_headings(formatted)
    formatted = _merge_broken_single_newlines(formatted)
    formatted = convert_to_corner_quotes(formatted)
    formatted = trim_excess_em_dashes(formatted, max_outside=3)
    formatted = split_zhihu_paragraphs(
        formatted, max_len=max_para_len, trigger_len=trigger_para_len,
    )
    formatted = _strip_trailing_end_markers(formatted)
    return formatted


def zhihu_format_audit(text, title=""):
    """知乎体投稿/发布前本地确定性自查摘要（零 LLM 调用）。"""
    raw = (text or "").strip()
    if not raw:
        return {
            "lead_chars": 0, "chapters": 0, "paragraphs": 0,
            "avg_para_chars": 0.0, "long_paragraphs": 0,
            "curly_quotes": 0, "corner_quotes": 0, "has_indent": False,
            "has_structural_label": False,
        }
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    has_indent = any(ln[0] in (" ", "\t", "\u3000") for ln in lines)
    chapters = 0
    first_chapter_idx = None
    body_paras = []
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if is_chapter_heading_line(s):
            chapters += 1
            if first_chapter_idx is None:
                first_chapter_idx = idx
        else:
            body_paras.append(s)
    lead_lines = lines[:first_chapter_idx] if first_chapter_idx is not None else []
    lead_chars = sum(len(re.sub(r"\s+", "", ln)) for ln in lead_lines)
    avg_para = (sum(len(p) for p in body_paras) / len(body_paras)) if body_paras else 0.0
    long_paras = sum(1 for p in body_paras if len(p) > 130)
    return {
        "lead_chars": lead_chars,
        "chapters": chapters,
        "paragraphs": len(body_paras),
        "avg_para_chars": round(avg_para, 1),
        "long_paragraphs": long_paras,
        "curly_quotes": raw.count("“") + raw.count("”"),
        "corner_quotes": raw.count("「"),
        "has_indent": has_indent,
        "has_structural_label": has_leading_structural_label(raw),
    }
