# ============================================================
# core/feedback_loop.py — 发布数据反馈闭环（实现版）
#
# 数据流：
#   发布时   record_story_published(url, title, meta)
#              → topic_ledger.record 合流（version/aid/genre/story_file/session_id）
#   看板抓取 attach_snapshot_rows(rows) / attach_performance(...)
#              → data/state/story_performance.jsonl（每条=一篇的一次观测）
#   回填     seed_from_snapshots()（一次性把历史 published_answers_*.json 入账）
#   消费     summarize() → 题材级互动先验；topic_genre_multiplier() → 选题加权
#
# 评分口径沿用 config.story.READER_SCORE_*：
#   篇目分 = 衰减 * (赞1.0/天 + 评论3.0/天 + 收藏2.5/天 + 喜欢2.0/天)
#   衰减 = (REF_AGE_DAYS / (REF_AGE_DAYS + 发布天数)) ^ DECAY_EXPONENT
# 任何读/写/解析失败都只告警，绝不阻断主流程（发布/抓取照常）。
# ============================================================

import datetime
import json
import logging
import pathlib
import re
import statistics
import time
import threading
from collections import defaultdict
from functools import lru_cache

from core import paths, topic_ledger, release_windows
from core.feedback_snapshot import METRICS, counts, genre_of as _genre_of_record, publication_day
from core.jsonl import append_rows, iter_rows

log = logging.getLogger(__name__)

_PERF_NAME = "story_performance.jsonl"
_PERF_LOCK = threading.Lock()
# 题材先验最少观测数。2026-12-19：旧值 2 让仅两篇作品（含极端爆款）
# 的冷门题材拿到 100 倍原始比值，雷达选题长期被单题材劫持；小样本必须
# 回落/收缩到全局中位，而不是把偶然爆款当成稳定信号。
_SEED_MIN_N = 8
_GENRE_SHRINK_N = 12     # 经验贝叶斯收缩强度（伪样本数）
_CACHE_TTL_SECONDS = 600.0
_LIKE_LOOKBACK_DAYS = 56
_LIKE_HORIZON_DAYS = 7
_LIKE_MIN_SAMPLE = 30
_LIKE_PRIOR_WEIGHT = 12

_cache = {"mtime_ns": None, "at": 0.0, "data": None}


def _perf_path():
    return pathlib.Path(paths.data("data", "state", _PERF_NAME))


# ============================================================
# 发布落账
# ============================================================

def record_story_published(url, title="", meta=None):
    """一篇故事成功发布（写入草稿）时调用。

    与 topic_ledger.record 合流，避免双写：落账字段含
    version/aid/genre/story_file/session_id（meta 有值才写）。
    """
    return topic_ledger.record(url, title, meta)


# ============================================================
# 表现观测（时间序列）
# ============================================================

def _num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError, OverflowError):
        return 0


def _build_performance_record(url, likes=None, reads=None, comments=None,
                              collects=None, favors=None, aid=None, title="",
                              publish_date="", observed=None, genre=None,
                              funnel=None):
    obs = observed or datetime.date.today().isoformat()
    rec = {"url": str(url), "aid": aid or None}
    if title:
        rec["title"] = str(title)
    if publish_date:
        rec["publish_date"] = str(publish_date)
    if genre:
        rec["genre"] = str(genre)
    rec.update({
        "observed": obs,
        "reads": _num(reads),
        "likes": _num(likes),
        "comments": _num(comments),
        "collects": _num(collects),
        "favors": _num(favors),
    })
    if isinstance(funnel, dict):
        for key in ("impressions", "ctr", "new_follows",
                    "positive_interact_rate"):
            if key in funnel:
                rec[key] = funnel[key]
    return rec


def _performance_key(rec):
    """同一作品、观测和五项指标重复落账时只保留首条。"""
    return (str(rec.get("url")), str(rec.get("observed")), *(_num(rec.get(k)) for k in METRICS))


def _append_performance(records):
    """单篇、整批与历史回填共用一次读和一次追加，避免并发刷新写入重复行。"""
    path = _perf_path()
    with _PERF_LOCK:
        try:
            seen = {_performance_key(row) for row in iter_rows(path)}

            def additions():
                for record in records:
                    key = _performance_key(record)
                    if key not in seen:
                        seen.add(key)
                        yield record

            return append_rows(path, additions())
        except OSError:
            log.warning("表现台账读写失败（不影响主流程）", exc_info=True)
            return 0


def attach_performance(url, likes=None, reads=None, comments=None,
                       collects=None, favors=None, aid=None, title="",
                       publish_date="", observed=None, genre=None,
                       funnel=None):
    """追加一次互动观测。缺少 URL、已存在或写入失败时返回 False。"""
    if not url:
        return False
    record = _build_performance_record(
        url, likes=likes, reads=reads, comments=comments, collects=collects,
        favors=favors, aid=aid, title=title, publish_date=publish_date,
        observed=observed, genre=genre, funnel=funnel)
    return bool(_append_performance([record]))


def _snapshot_records(rows, observed):
    stamp = release_windows.timestamp(observed)
    day = stamp.date() if stamp else datetime.date.today()
    for row in rows or ():
        if not isinstance(row, dict) or not row.get("url"):
            continue
        try:
            published = row.get("publish_date") or publication_day(row.get("publish"), day)
            yield _build_performance_record(
                row["url"], aid=str(row.get("aid") or "") or None, title=row.get("title"),
                publish_date=published, observed=observed, genre=row.get("genre") or _genre_of_record(row),
                funnel=row.get("funnel"), **counts(row))
        except (ValueError, TypeError, AttributeError, OverflowError):
            log.debug("快照单条入账失败，跳过", exc_info=True)


def attach_snapshot_rows(rows, observed=None):
    """兼容原始指标与旧版扁平字段，返回本次写入数。"""
    return _append_performance(_snapshot_records(rows, observed))


def seed_from_snapshots(data_dir=None, verbose=False):
    """从新到旧回填所有看板快照，观测日取文件名，重复导入不产生新记录。"""
    root = pathlib.Path(data_dir or paths.data("data"))

    def history():
        for fp in sorted(root.glob("published_answers_*.json"),
                         key=lambda p: p.stat().st_mtime, reverse=True):
            match = re.fullmatch(r"published_answers_(\d{4}-\d{2}-\d{2})\.json", fp.name)
            day = match[1] if match else datetime.date.fromtimestamp(fp.stat().st_mtime).isoformat()
            try:
                rows = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rows, list):
                if verbose:
                    log.info("读取 %s：%d 条", fp.name, len(rows))
                yield from _snapshot_records(rows, day)

    return _append_performance(history())


def _load_performance():
    try:
        return [row for row in iter_rows(_perf_path()) if row.get("url")]
    except OSError:
        log.debug("表现台账读取失败（按空处理）", exc_info=True)
        return []


def _prior_min_age_days():
    """题材先验的最小观测年龄（天）；读 config，取不到按 7 天。

    2026-09-23 复盘 P5：见 summarize() 里的说明——发布头几天的互动量级远未
    稳定，用它调选题会误杀好题材。
    """
    try:
        from config.story import TOPIC_GENRE_PRIOR_MIN_AGE_DAYS as days
        return max(0, int(days))
    except Exception:
        return 7


def _reader_score(rec, as_of):
    """单篇互动分（按发布天数归一 + 90 天衰减）。as_of: date。"""
    from config.story import (READER_SCORE_W_LIKES, READER_SCORE_W_COMMENTS,
                              READER_SCORE_W_COLLECTS, READER_SCORE_W_HEARTS,
                              READER_SCORE_REF_AGE_DAYS,
                              READER_SCORE_DECAY_EXPONENT)
    pub = _pubdate(rec)
    if not pub:
        return None
    age = max(1, (as_of - pub).days)
    ref = READER_SCORE_REF_AGE_DAYS
    decay = (ref / (ref + age)) ** READER_SCORE_DECAY_EXPONENT
    score = (READER_SCORE_W_LIKES * _num(rec.get("likes")) / age
             + READER_SCORE_W_COMMENTS * _num(rec.get("comments")) / age
             + READER_SCORE_W_COLLECTS * _num(rec.get("collects")) / age
             + READER_SCORE_W_HEARTS * _num(rec.get("favors")) / age)
    return decay * score


def summarize(genre=None, as_of=None, auto_seed=True):
    """题材级互动先验：对每篇取最新观测，按题材聚合 互动分中位数。

    返回 {as_of, n_articles, overall:{score,n}, genres:{题材:{n,score,
    likes_per_day,comments_per_day,collects_per_day,boost_1x}}}。
    genre 传 None 返回全部；传题材名只返回该题材信息。
    观测 < _SEED_MIN_N 的题材回落 overall。任何异常回落空结构。
    """
    if not _perf_path().exists() and auto_seed:
        seed_from_snapshots()
    as_of = as_of or datetime.date.today()
    if not isinstance(as_of, datetime.date):
        try:
            y, mo, d = (int(x) for x in str(as_of).split("-"))
            as_of = datetime.date(y, mo, d)
        except (ValueError, TypeError):
            as_of = datetime.date.today()

    by_url = {}
    for rec in _load_performance():
        previous = by_url.get(rec["url"])
        if not previous or (rec.get("observed") or "") > (previous.get("observed") or ""):
            by_url[rec["url"]] = rec
    min_age = _prior_min_age_days()
    skipped_young = 0
    grouped = defaultdict(list)
    scores = []
    for latest in by_url.values():
        # ★ 2026-09-23 复盘 P5：发布不足 N 天的篇目不计入题材先验。
        # 本期两篇爆款第 3 天只有 674 / 296 阅读（9 / 2 个赞），那时计入会得出
        # 「先婚后爱/追妻火葬场是劣质题材」——它们最终却贡献了本期 45% 的赞同。
        # 用头几天的数据调选题，错误会自我强化（越不选越拿不到翻身数据）。
        pub = _pubdate(latest)
        if min_age and pub and (as_of - pub).days < min_age:
            skipped_young += 1
            continue
        score = _reader_score(latest, as_of)
        if score is None:
            continue
        g = (latest.get("genre") or "").strip() or _genre_of_record(latest)
        scores.append(score)
        age = max(1, (as_of - pub).days)
        grouped[g].append({"score": score, **{
            key + "_per_day": _num(latest.get(key)) / age for key in ("likes", "comments", "collects")
        }})
    if skipped_young:
        log.info("题材先验：跳过 %d 篇发布不足 %d 天的稿件"
                 "（数据还没稳定，别用前三天的票房否定题材）",
                 skipped_young, min_age)
    overall = statistics.median(scores) if scores else 0.0
    genres = {}
    for name, rows in sorted(grouped.items()):
        medians = {k: statistics.median(row[k] for row in rows) for k in rows[0]}
        n = len(rows)
        use = overall  # 观测不足，回落全局
        if n >= _SEED_MIN_N:
            use = (medians["score"] * n + overall * _GENRE_SHRINK_N) / (n + _GENRE_SHRINK_N)
        genres[name] = dict(medians, n=n, boost_1x=(use / overall) if overall else 1.0,
                            effective_score=use)
    return {"as_of": as_of.isoformat(), "n_articles": len(scores),
            "overall": {"score": overall, "n": len(scores)}, "genres": genres}


def _pubdate(rec):
    pd = rec.get("publish_date") or ""
    try:
        y, mo, d = (int(x) for x in pd.split("-"))
        return datetime.date(y, mo, d)
    except (ValueError, TypeError):
        return None


def _cached_summary():
    fp = _perf_path()
    mtime = fp.stat().st_mtime_ns if fp.exists() else None
    now = time.time()
    if (_cache["data"] is not None and _cache["mtime_ns"] == mtime
            and now - _cache["at"] < _CACHE_TTL_SECONDS):
        return _cache["data"]
    data = summarize(auto_seed=True)
    _cache.update(mtime_ns=mtime, at=now, data=data)
    return data


def topic_genre_multiplier(title, weight=None, min_boost=None,
                           max_boost=None):
    """选题打分的题材先验乘数（P0-B）。

    boost = 1 + weight * (题材先验 / 全局中位 - 1)，clamp 到
    [min_boost, max_boost]；无数据 / 未知题材 / 关闭权重 → 1.0（不干预）。
    默认参数来自 config.story（TOPIC_GENRE_*）。
    """
    from config.story import (FEEDBACK_LOOP_ENABLE, TOPIC_GENRE_PRIOR_ENABLE,
                              TOPIC_GENRE_PRIOR_WEIGHT,
                              TOPIC_GENRE_BOOST_MIN, TOPIC_GENRE_BOOST_MAX)
    w = TOPIC_GENRE_PRIOR_WEIGHT if weight is None else weight
    lo = TOPIC_GENRE_BOOST_MIN if min_boost is None else min_boost
    hi = TOPIC_GENRE_BOOST_MAX if max_boost is None else max_boost
    if not FEEDBACK_LOOP_ENABLE or not TOPIC_GENRE_PRIOR_ENABLE or not w or w <= 0:
        return 1.0
    try:
        s = _cached_summary()
        if not s or not s.get("n_articles"):
            return 1.0
        g = (title or "").strip()
        from core.detectors import classify_genre
        info = s["genres"].get(classify_genre(g))
        overall = (s.get("overall") or {}).get("score") or 0.0
        if not info or not overall:
            return 1.0
        boost = 1.0 + w * (info["effective_score"] / overall - 1.0)
        return max(lo, min(hi, boost))
    except Exception:
        log.debug("题材先验加权不可用（回退 1.0）", exc_info=True)
        return 1.0


@lru_cache(maxsize=4)
def _recent_topic_likes(state_path, mtime_ns, as_of):
    """Cache one set of priors per data file, revision and business date."""
    from core.detectors import classify_topic_type
    from core.evolution import topic_like_samples
    from core.topic_strategy import classify_track

    samples = topic_like_samples(
        state_path, as_of=as_of, since=as_of - datetime.timedelta(days=_LIKE_LOOKBACK_DAYS),
        horizon=_LIKE_HORIZON_DAYS)
    if len(samples) < _LIKE_MIN_SAMPLE:
        return None
    # Keep a single viral story from setting the policy for a whole track.
    ceiling = statistics.quantiles([likes for _, likes in samples], n=10, method="inclusive")[8]
    overall = statistics.mean(min(likes, ceiling) for _, likes in samples)
    if not overall:
        return None
    by_type, by_track, by_pair = defaultdict(list), defaultdict(list), defaultdict(list)
    for title, likes in samples:
        topic_type, track = classify_topic_type(title), classify_track(title)
        capped = min(likes, ceiling)
        by_type[topic_type].append(capped)
        by_track[track].append(capped)
        by_pair[topic_type, track].append(capped)
    return overall, by_type, by_track, by_pair


def _smooth_likes(values, baseline):
    return (sum(values) + _LIKE_PRIOR_WEIGHT * baseline) / (len(values) + _LIKE_PRIOR_WEIGHT)


def topic_like_multiplier(title, *, as_of=None):
    """Recent, same-age like prior for a question. None means insufficient evidence."""
    from config.story import (FEEDBACK_LOOP_ENABLE, TOPIC_GENRE_PRIOR_ENABLE,
                              TOPIC_GENRE_PRIOR_WEIGHT, TOPIC_GENRE_BOOST_MIN,
                              TOPIC_GENRE_BOOST_MAX)
    from core.detectors import classify_topic_type
    from core.release_windows import ZH_TZ
    from core.topic_strategy import classify_track

    weight = TOPIC_GENRE_PRIOR_WEIGHT
    if not title or not FEEDBACK_LOOP_ENABLE or not TOPIC_GENRE_PRIOR_ENABLE or weight <= 0:
        return None
    state_path = pathlib.Path(paths.data("data", "state", "evolution.json"))
    try:
        revision = state_path.stat().st_mtime_ns
    except OSError:
        return None
    today = as_of or datetime.datetime.now(ZH_TZ).date()
    prior = _recent_topic_likes(state_path, revision, today)
    if prior is None:
        return None
    overall, by_type, by_track, by_pair = prior
    topic_type, track = classify_topic_type(title), classify_track(title)
    base = (_smooth_likes(by_type.get(topic_type, ()), overall) +
            _smooth_likes(by_track.get(track, ()), overall)) / 2
    score = _smooth_likes(by_pair.get((topic_type, track), ()), base)
    boost = 1 + weight * (score / overall - 1)
    return max(TOPIC_GENRE_BOOST_MIN, min(TOPIC_GENRE_BOOST_MAX, boost))
