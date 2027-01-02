"""从原文按约 40/30/30 截取首、中、尾。片段之间始终标明省略，标记也计入字数。"""

_BOUNDARIES = ("\n\n", "\n", "。", "！", "？", "；")
_TEMPLATE = (
    "【开头片段】\n\n{}\n\n【中间省略】\n\n"
    "【中部片段】\n\n{}\n\n【中间省略】\n\n"
    "【原文末段】\n\n{}"
)
_OVERHEAD = len(_TEMPLATE.format("", "", ""))


def _boundary(text, start, end, *, forward):
    """只向片段内部寻找最近的断句点，最多移动 80 字，至少留一个字。"""
    if forward:
        find, lo, hi = text.find, start, min(end - 1, start + 80)
    else:
        find, lo, hi = text.rfind, max(start + 1, end - 80), end
    candidates = []
    for marker in _BOUNDARIES:
        pos = find(marker, lo, hi)
        if pos >= 0 and pos + len(marker) < end:
            candidates.append(pos + len(marker))
    return min(candidates, default=start) if forward else max(candidates, default=end)


def sample_reference_narrative(answer, max_chars=3000):
    """短文原样保留。预算不足以安全标记三个片段时，只截取开头。"""
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
        raise ValueError("max_chars must be a positive integer")
    text = str(answer or "").strip()
    n = len(text)
    if n <= max_chars:
        return text
    budget = max_chars - _OVERHEAD
    if budget <= 3:
        return text[:max_chars]

    # 中、尾各取三成，取整余数全部归开头。中段在首尾原始边界内居中。
    size = int(budget * 0.3)
    head = budget - 2 * size
    middle = min(max(head, n // 2 - size // 2), n - 2 * size)
    end = middle + size
    start = _boundary(text, middle, end, forward=True)
    return _TEMPLATE.format(
        text[:_boundary(text, 0, head, forward=False)],
        text[start:_boundary(text, start, end, forward=False)],
        text[_boundary(text, n - size, n, forward=True):],
    )
