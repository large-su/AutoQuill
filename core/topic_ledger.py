# ============================================================
# core/topic_ledger.py — 已发布问题台账（跨轮选题去重）
#
# 背景：select_topic 的 avoid 集合只在单次运行内生效；换一天再跑，
# 推荐页又会推出同一个热题——生成一整篇后才发现「此问题下已答过」，
# 白白浪费一轮生成（发布端 check_answerable 只能兜底跳过）。
#
# 本模块把每次成功发布的问题 (url, title, date) 追加到
# data/state/published_topics.jsonl；选题时读入并入 avoid 基线。
# 读取按天修剪（默认保留 90 天），损坏行跳过，绝不因台账故障
# 阻断主流程。
# ============================================================
import datetime
import json
import logging
import pathlib
import re
import threading

from core import paths

log = logging.getLogger(__name__)

_MAX_AGE_DAYS = 90
_RECORD_LOCK = threading.Lock()


def _ledger_path():
    return pathlib.Path(paths.data("data", "state",
                                   "published_topics.jsonl"))


def canonical_qid(qid_or_url):
    """从 qid / 问题链接 / 混合文本提取规范数字 qid；无法识别返回空串。"""
    text = str(qid_or_url or "")
    m = re.search(r"/question/(\d+)", text)
    if not m:
        m = re.search(r"(\d+)", text)
    return m.group(1) if m else ""


def _records(stream):
    for line in stream:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            yield rec


def _iter_recent_records(max_age_days=_MAX_AGE_DAYS, path=None):
    """产出近期台账记录（损坏行跳过）；读取失败按空处理。"""
    fp = pathlib.Path(path) if path is not None else _ledger_path()
    if not fp.exists():
        return
    cutoff = (datetime.date.today()
              - datetime.timedelta(days=max_age_days)).isoformat()
    try:
        with open(fp, "r", encoding="utf-8") as f:
            for rec in _records(f):
                if str(rec.get("date") or "") >= cutoff:
                    yield rec
    except OSError:
        log.debug("台账读取失败，按空集处理", exc_info=True)


def load_seen_urls(max_age_days=_MAX_AGE_DAYS):
    """返回近期已发布问题的 url 集合；文件不存在/损坏时返回空集。"""
    seen = set()
    for rec in _iter_recent_records(max_age_days):
        url = rec.get("url")
        if url:
            seen.add(url)
    return seen


def is_published(qid_or_url, max_age_days=_MAX_AGE_DAYS, path=None):
    """该问题（按规范 qid）近期是否已在台账中发布过。"""
    target = canonical_qid(qid_or_url)
    if not target:
        return False
    for rec in _iter_recent_records(max_age_days, path=path):
        for key in ("url", "qid", "question_id"):
            if canonical_qid(rec.get(key)) == target:
                return True
    return False


def record(url, title="", meta=None):
    """追加发布记录。带会话号的人工接力需要确认落账，其他来源写失败仅告警。

    meta 可选字段（有值才落账）：aid / genre / story_file / session_id / source，
    稿件特征 chars / chapters / mode，题目侧信号 q_score / q_followers /
    q_answers / q_likes / q_hot；版本号自动注入（core.version.VERSION）。

    为什么要把「稿件特征 + 题目信号」也记进来（2026-09-23 复盘补）：
    复盘要回答的是「内容不行」还是「题目本来就没人看」，而题目侧的流量信号
    （关注数/回答数/卡片评分/飙升标记）只在选题那一刻拿得到——发布时不落账，
    事后就只能靠题型粗分（本期实测题型之间差 13 倍，但同题型内仍分不清）。
    """
    if not url:
        return
    rec = {"url": url, "title": title,
           "date": datetime.date.today().isoformat()}
    if meta:
        for key in ("aid", "genre", "story_file", "session_id", "source",
                    "chars", "chapters", "mode",
                    "q_score", "q_followers", "q_answers", "q_likes", "q_hot",
                    "q_new_pv", "q_daily_pv", "q_opportunity_score",
                    "q_opportunity_s", "q_decision_mode", "q_ref_likes",
                    "q_ref_age_days", "q_source_pool", "q_new_answers",
                    "q_track", "q_topics", "q_topic_tier", "q_expand_state",
                    "q_paid_yanxuan"):
            val = meta.get(key)
            if val is not None and val != "":
                rec[key] = val if key == "q_topics" and isinstance(val, list) else str(val)
    try:
        from core.version import VERSION
        rec["version"] = VERSION
    except Exception:
        pass
    fp = _ledger_path()
    relay = rec.get("source") == "manual_relay" and rec.get("session_id")
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        with _RECORD_LOCK, open(fp, "a+" if relay else "a", encoding="utf-8") as f:
            if relay:
                # 重试可能晚于常规选题去重窗口。查重与追加共用同一临界区。
                qid = canonical_qid(url)
                f.seek(0)
                for row in _records(f):
                    if (row.get("source") == "manual_relay"
                            and str(row.get("session_id")) == rec["session_id"]
                            and qid and qid == canonical_qid(row.get("url") or row.get("qid"))):
                        return
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        if relay:
            raise
        log.warning("已发布台账写入失败（不影响本次发布）", exc_info=True)


_CHAPTER_RE = re.compile(r"^\s*(?:#{1,4}\s*)?\*{0,2}\s*\d{1,2}\s*\*{0,2}\s*$",
                         re.M)


def story_meta(story_text, mode=""):
    """稿件特征（复盘用）：字数 / 章节数 / 模式。

    2026-09-23 复盘发现「篇幅中位」随版本从 5606 字掉到 2960 字，而这条曲线
    当时只能事后重读 output/*.md 反推（还得先猜稿件归属）。发布时顺手记一笔，
    下次复盘直接出数——章节数两种写法都认（`## **1**` 与裸数字行）。
    """
    text = story_text or ""
    meta = {"chars": len(re.sub(r"\s+", "", text)),
            "chapters": len(_CHAPTER_RE.findall(text))}
    if mode:
        meta["mode"] = mode
    return meta


def record_answered_elsewhere(url, title="", *, source="manual"):
    """记录「此问题本账号已发布/删除过回答，不可再答」（非 AutoQuill 正常发布）。

    选题落地或并行预检时发现的已答/撤销删除问题，写入台账后跨轮/跨天选题即可跳过，
    不再反复打开同一批废题。source 默认 "manual"（跳过原因可传 "unanswerable"），
    且两类来源均不计入赛道冷却统计。写失败仅告警不抛出。
    """
    record(url, title, meta={"source": source or "manual"})
