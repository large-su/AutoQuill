"""按题号和日期去重，保留早期 URL、qid、question_id 三种台账格式。"""

from functools import lru_cache
import datetime
import logging
import pathlib
import re
import threading

from core.zhihu_links import question_key
from core import paths
from core.jsonl import append_row, iter_rows

log = logging.getLogger(__name__)

_MAX_AGE_DAYS = 90
_RECORD_LOCK = threading.Lock()


def _ledger_path():
    return pathlib.Path(paths.data("data", "state",
                                   "published_topics.jsonl"))


def canonical_qid(qid_or_url):
    return question_key(qid_or_url)


def _cutoff(days):
    return (datetime.date.today() - datetime.timedelta(days=days)).isoformat()


def _iter_recent_records(max_age_days=_MAX_AGE_DAYS, path=None):
    cutoff = _cutoff(max_age_days)
    try:
        for row in iter_rows(path if path is not None else _ledger_path()):
            if str(row.get("date") or "") >= cutoff:
                yield row
    except OSError:
        log.debug("台账读取失败，按空集处理", exc_info=True)


def load_seen_urls(max_age_days=_MAX_AGE_DAYS):
    return {r["url"] for r in _iter_recent_records(max_age_days) if r.get("url")}


@lru_cache(maxsize=4)
def _published_ids(path, cutoff, revision):
    """同一页的多次查询共享索引。日期或原文件改变即重建，不缓存读取异常。"""
    return frozenset(
        qid for row in iter_rows(path) if str(row.get("date") or "") >= cutoff
        for key in ("url", "qid", "question_id") if row.get(key) and (qid := canonical_qid(row[key])))


def clear_cache():
    _published_ids.cache_clear()


def is_published(qid_or_url, max_age_days=_MAX_AGE_DAYS, path=None):
    target = canonical_qid(qid_or_url)
    if not target:
        return False
    fp = pathlib.Path(path) if path is not None else _ledger_path()
    try:
        stat = fp.stat()
        revision = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        return target in _published_ids(fp, _cutoff(max_age_days), revision)
    except OSError:
        return False


def record(url, title="", meta=None):
    """人工接力必须确认落账，其他来源写入失败只告警。兼容旧台账的字符串字段。"""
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
        with _RECORD_LOCK:
            if relay:
                # 重试可能晚于常规选题去重窗口。查重与追加共用同一临界区。
                qid = canonical_qid(url)
                for row in iter_rows(fp):
                    if (row.get("source") == "manual_relay"
                            and str(row.get("session_id")) == rec["session_id"]
                            and qid and qid == canonical_qid(row.get("url") or row.get("qid"))):
                        return
            append_row(fp, rec)
        clear_cache()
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
