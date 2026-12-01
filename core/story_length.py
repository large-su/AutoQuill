"""Explicit question length contracts shared by writing and editorial review."""
import re


def explicit_range(question):
    """Return an explicit requested word-count range, including micro-fiction."""
    match = re.search(r'(\d{2,5})\s*(?:字)?\s*(?:到|至|[-—–~～])\s*(\d{2,5})\s*字', str(question or ''))
    if not match:
        return None
    low, high = map(int, match.groups())
    return (low, high) if 0 < low <= high else None


def is_explicit_short_form(question):
    """Whether the prompt explicitly asks for a short-form work.

    This deliberately requires a short-form label or a one-to-three digit
    character count, so the ``10000字`` part of a long-form request cannot
    accidentally opt out of the normal production floor.
    """
    text = str(question or '')
    if explicit_range(text):
        return True
    if re.search(r'微故事|微小说|超短篇|短篇故事', text):
        return True
    if re.search(r'几十字|百字(?:左右|以内|短文|故事|微故事|微小说)?', text):
        return True
    return bool(re.search(r'(?<!\d)\d{1,3}\s*字(?!\d)', text))


def body_chars(story):
    from core.story_text import is_chapter_heading_line
    body = '\n'.join(line for line in story.splitlines()
                     if not (line.lstrip().startswith('#')
                             and is_chapter_heading_line(line)))
    return len(re.sub(r'\s+', '', body))


def explicit_range_issue(question, story):
    """A deterministic user-contract check, independent of editorial review."""
    bounds = explicit_range(question)
    if not bounds:
        return None
    low, high = bounds
    count = body_chars(story or '')
    if low <= count <= high:
        return None
    return {
        "low": low, "high": high, "count": count,
        "reason": f"题目要求{low}～{high}字，当前去空白正文{count}字符（含标点、不含Markdown章节标题）",
        "feedback": (f"将正文写到{low}～{high}字符；"
                     + ("压缩重复动作和问答，保留人物选择、关键因果与完整结局"
                        if count > high else "补足人物的主动选择、回应和后果，不用环境空镜凑字")
                     + "，不输出字数报告"),
    }


def fit_template(template, question):
    """Resolve defaults before interpolating reference text or author material."""
    if not explicit_range(question):
        return template
    template = re.sub(r'每节\s*(?:不少于\s*\d+|\d+\s*[-～]\s*\d+)\s*字',
                      '各节篇幅按本题总预算分配', template)
    return re.sub(r'(?:全书|总字数)\s*\*{0,2}不少于\s*\d+\s*字\*{0,2}',
                  '全篇服从本题字数区间', template)


def budget_instruction(question):
    bounds = explicit_range(question)
    if not bounds:
        return ''
    low, high = bounds
    target = (low + high) // 2
    return (f'\n\n## 本题总篇幅\n正文必须在{low}～{high}字符内，按去空白正文字符计算，'
            f'包含标点，不含Markdown章节标题。先以约{target}字符分配全篇，'
            '引言和结尾都计入；每节不另设最低字数。把篇幅留给关键选择与后果，'
            '不先写一篇无编号全文再按章节重复一遍，不输出篇幅规划或计数报告。')
