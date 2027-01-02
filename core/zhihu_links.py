"""问题、回答和作者链接的纯解析。抽取编号不代表允许访问链接。"""

import re

_PEOPLE_URL_RE = re.compile(
    r"^(https?://(?:www\.)?zhihu\.com/people/[^/?#]+)",
    re.I,
)


def extract_question_id(href):
    match = re.search(r"/question/(\d+)", href or "")
    return match.group(1) if match else None


def extract_answer_id(href):
    """采集作者的独立回答必须保留回答编号，不能跳转到问题首答。"""
    match = re.search(r"/answer/(\d+)", href or "")
    return match.group(1) if match else None


def normalize_question_url(href):
    qid = extract_question_id(href)
    return f"https://www.zhihu.com/question/{qid}" if qid else None


def question_key(value, *, prefer_long=False):
    """历史台账取首个数字串。雷达的混合标签优先取长编号。两者均优先识别问题链接。"""
    text = str(value or "").strip()
    qid = extract_question_id(text)
    if qid:
        return qid
    if prefer_long:
        if text.isdigit():
            return text
        if match := re.search(r"\d{5,}", text):
            return match.group()
    match = re.search(r"\d+", text)
    return match.group() if match else ""


def normalize_answer_url(href):
    '''回答链接 → 绝对 URL（评论卡片里的 href 可能是 // 或 / 开头）。'''
    h = str(href or '').strip()
    if h.startswith('//'):
        return 'https:' + h
    if h.startswith('/'):
        return 'https://www.zhihu.com' + h
    return h


def normalize_author_url(url):
    """作者页 URL 归一到「回答」列表：/posts（文章）→ /answers（回答）。

    采集管线按回答提取（get_author_answer / extract_answer_id），文章页
    /p/ 链接不在支持范围；用户常粘贴 /posts 链接，自动归一到 /answers
    以免读空、误判为"无文章"。无法识别时原样返回。"""
    if not url:
        return url
    m = re.match(r"^(https?://[^/]+/people/[^/?#]+)/posts(?:[/?#]|$)", url.strip())
    if m:
        return m.group(1) + "/answers"
    return url.strip()


def people_answers_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/people/"):
        raw = "https://www.zhihu.com" + raw
    m = _PEOPLE_URL_RE.match(raw)
    if not m:
        return ""
    return m.group(1).rstrip("/") + "/answers"
