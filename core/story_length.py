"""Explicit question length contracts shared by writing and editorial review."""
import re


def explicit_range(question):
    """Return an explicit requested word-count range, including micro-fiction."""
    match = re.search(r'(\d{2,5})\s*(?:字)?\s*(?:到|至|[-—–~～])\s*(\d{2,5})\s*字', str(question or ''))
    if not match:
        return None
    low, high = map(int, match.groups())
    return (low, high) if 0 < low <= high else None


_UPPER_BOUND_PATTERNS = (
    r'(?:不超过|最多|至多|控制在|<=|≤)\s*(\d{2,5})\s*字',
    r'(\d{2,5})\s*字(?:以内|以下)',
)
_LOWER_BOUND_PATTERNS = (
    r'(?:不少于|至少要|至少|不低于|>=|≥)\s*(\d{2,5})\s*字',
    r'(\d{2,5})\s*字(?:以上|起步)',
)


def explicit_bounds(question):
    """Return explicit word-count bounds, including one-sided constraints.

    Two-sided ranges keep the exact behavior of :func:`explicit_range`.
    One-sided Arabic-number constraints return ``(None, high)`` for an upper
    bound or ``(low, None)`` for a lower bound. A single target allows ±20%.
    """
    rng = explicit_range(question)
    if rng:
        return rng
    text = str(question or '')
    low = high = None
    for pattern in _LOWER_BOUND_PATTERNS:
        match = re.search(pattern, text)
        if match:
            low = int(match.group(1))
            break
    for pattern in _UPPER_BOUND_PATTERNS:
        match = re.search(pattern, text)
        if match:
            high = int(match.group(1))
            break
    if low is not None and high is not None:
        return (low, high) if 0 < low <= high else None
    if high is not None and high > 0:
        return (None, high)
    if low is not None and low > 0:
        return (low, None)
    # Ignore local excerpt sizes and the second endpoint of an invalid range.
    counts = []
    for match in re.finditer(r'(?<!\d)(\d{2,5})\s*字(?!符串)', text):
        if not re.search(r'(?:前|开头|结尾|每[段章节]|摘录|节选|\d\s*[到至—–~～-])\s*$',
                         text[:match.start()]):
            counts.append(int(match.group(1)))
    if len(counts) == 1 and counts[0]:
        count = counts[0]
        return ((count * 4 + 4) // 5, count * 6 // 5)
    return None


def resolve_studio_length_policy(title, *, manifold_mode=False):
    """Keep question contracts separate from the default editorial targets."""
    bounds = explicit_bounds(title)
    if bounds:
        low, high = bounds
        return dict(explicit=True, short_form=high is not None and high <= 1200,
                    target=bounds, floor=low, hard_floor=low, ceiling=high,
                    min_chapters=0, target_chapters=None)
    if manifold_mode:
        from config import story as settings
        floor = int(getattr(settings, "STORY_API_MANIFOLD_MIN_CHARS", 6000) or 6000)
        ceiling = int(getattr(settings, "STORY_API_MANIFOLD_MAX_CHARS", 11500) or 11500)
        return dict(explicit=False, short_form=False, target=(7000, 9200),
                    floor=floor, hard_floor=3500, ceiling=ceiling,
                    min_chapters=5, target_chapters=8)
    return dict(explicit=False, short_form=False, target=(4000, 5200),
                floor=3000, hard_floor=2600, ceiling=15000,
                min_chapters=4, target_chapters=5)


def is_explicit_short_form(question):
    """Whether the prompt explicitly asks for a short-form work.

    This deliberately requires a short-form label or a one-to-three digit
    character count, so the ``10000字`` part of a long-form request cannot
    accidentally opt out of the normal production floor.  A one-sided upper
    bound of at most 800 characters (e.g. ``500字以内``) is also short form.
    """
    text = str(question or '')
    if explicit_range(text):
        return True
    bounds = explicit_bounds(text)
    if (bounds and bounds[0] is None and bounds[1] is not None
            and bounds[1] <= 800):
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
    bounds = explicit_bounds(question)
    if not bounds:
        return None
    low, high = bounds
    count = body_chars(story or '')
    if (low is None or count >= low) and (high is None or count <= high):
        return None
    if low is not None and high is not None:
        return {
            "low": low, "high": high, "count": count,
            "reason": f"题目要求{low}～{high}字，当前去空白正文{count}字符（含标点、不含Markdown章节标题）",
            "feedback": (f"将正文写到{low}～{high}字符；"
                         + ("压缩重复动作和问答，保留人物选择、关键因果与完整结局"
                            if count > high else "补足人物的主动选择、回应和后果，不用环境空镜凑字")
                         + "，不输出字数报告"),
        }
    if high is not None:
        return {
            "low": None, "high": high, "count": count,
            "reason": f"题目要求不超过{high}字，当前去空白正文{count}字符（含标点、不含Markdown章节标题）",
            "feedback": (f"将正文压缩到{high}字符以内；"
                         "压缩重复动作和问答，保留人物选择、关键因果与完整结局，不输出字数报告"),
        }
    return {
        "low": low, "high": None, "count": count,
        "reason": f"题目要求不少于{low}字，当前去空白正文{count}字符（含标点、不含Markdown章节标题）",
        "feedback": (f"将正文补足到至少{low}字符；"
                     "补足人物的主动选择、回应和后果，不用环境空镜凑字，不输出字数报告"),
    }


def fit_template(template, question):
    """Resolve defaults before interpolating reference text or author material."""
    if not explicit_bounds(question):
        return template
    template = re.sub(r'每节\s*(?:不少于\s*\d+|\d+\s*[-～]\s*\d+)\s*字',
                      '各节篇幅按本题总预算分配', template)
    return re.sub(r'(?:全书|总字数)\s*\*{0,2}不少于\s*\d+\s*字\*{0,2}',
                  '全篇服从本题字数区间', template)


def budget_instruction(question):
    bounds = explicit_bounds(question)
    if not bounds:
        return ''
    low, high = bounds
    if low is not None and high is not None:
        target = (low + high) // 2
        return (f'\n\n## 本题总篇幅\n正文必须在{low}～{high}字符内，按去空白正文字符计算，'
                f'包含标点，不含Markdown章节标题。先以约{target}字符分配全篇，'
                '引言和结尾都计入；每节不另设最低字数。把篇幅留给关键选择与后果，'
                '不先写一篇无编号全文再按章节重复一遍，不输出篇幅规划或计数报告。')
    if high is not None:
        return (f'\n\n## 本题总篇幅\n正文不超过{high}字符，按去空白正文字符计算，'
                '包含标点，不含Markdown章节标题。把篇幅留给关键选择与后果，'
                '不先写一篇无编号全文再按章节重复一遍，不输出篇幅规划或计数报告。')
    return (f'\n\n## 本题总篇幅\n正文不少于{low}字符，按去空白正文字符计算，'
            '包含标点，不含Markdown章节标题。把篇幅留给关键选择与后果，'
            '不先写一篇无编号全文再按章节重复一遍，不输出篇幅规划或计数报告。')
