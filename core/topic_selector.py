"""选题召回、近期记录和终选。单题判断由 topic_evidence 提供，旧的导入路径保持可用。"""

from __future__ import annotations

from collections import deque
from contextlib import suppress
from itertools import chain, takewhile, zip_longest
import datetime
import json
from core.atomic_file import atomic_write_json, atomic_write_text, read_json_dict as _load_json_dict
from core.jsonl import append_row, iter_rows
import logging
import pathlib
import threading
import time

from core import paths
from core.zhihu_links import normalize_question_url, people_answers_url as _normalize_people_answers_url
from core.topic_evidence import (
    age_aware_min_likes, candidate_fingerprint, char_ngram_similarity, classify_question_topics,
    compute_explore_score, compute_opportunity_s, corpus_similarity, daily_new_answers, dom_pre_rank_score,
    freshness_opportunity_multiplier, max_similarity_against_corpus, parse_publish_age_days,
    pool_median_new_answers, verify_question_answers,
)
from core.topic_radar import canonical_qid, nonnegative_float, positive_float, question_ids

from core.task_context import WebInteractionError, WorkflowCancelled, check_cancel

# 选题实证已独立为纯规则模块。保留原来的导入接口供现有脚本和插件使用。
__all__ = [
    "age_aware_min_likes", "allocate_verify_batch", "candidate_fingerprint", "canonical_qid",
    "char_ngram_similarity", "classify_question_topics", "clear_caches", "compute_explore_score",
    "compute_opportunity_s", "corpus_similarity", "daily_new_answers", "dom_pre_rank_score",
    "fetch_author_pool_candidates", "freshness_opportunity_multiplier", "is_candidate_excluded",
    "load_author_seeds", "load_recent_decision_modes", "load_recent_fingerprints",
    "load_rejected_cooldown_qids", "max_similarity_against_corpus", "nonnegative_float",
    "parse_publish_age_days", "pool_median_new_answers", "positive_float", "question_ids",
    "rank_candidates_unified", "recall_candidates", "recalled_question", "record_rejected_candidates",
    "record_topic_decision", "record_verified_story_author", "select_best_verified", "verify_question_answers",
]

log = logging.getLogger(__name__)

_MAX_STORY_AUTHORS = 25
_AUTHOR_MIN_DISCOVER_LIKES = 500
_MAX_DECISION_LOG_LINES = 500
_REJECT_LOCK = threading.Lock()
_DECISION_LOCK = threading.Lock()
_REJECT_RETENTION = 7 * 86400
_HARD_REASONS = ("excluded_tag", "excluded_title", "avoided_theme", "unanswerable")
_SOFT_REASONS = ("too_short", "not_story", "broad_tag", "broad_no_story_arena",
                 "missing_story_tag", "low_likes", "no_visible_answers")

def clear_caches():
    """刷新热题雷达和历史索引。"""
    from core import topic_ledger, topic_radar
    topic_radar.clear_cache()
    topic_ledger.clear_cache()


def _story_cfg(name, default):
    try:
        from config import story as story_config
        return getattr(story_config, name, default)
    except Exception:
        return default


def _state_file(filename: str) -> pathlib.Path:
    return pathlib.Path(paths.data("data", "state", filename))


def _decisions_path() -> pathlib.Path:
    return _state_file("topic_decisions.jsonl")


def _reject_cooldown_path() -> pathlib.Path:
    # 与决策日志共享同一个可重定向的状态目录。
    return _decisions_path().with_name("topic_reject_cooldown.json")


def _authors_path() -> pathlib.Path:
    return _state_file("story_authors.json")


def _author_cache_path() -> pathlib.Path:
    return _state_file("author_topic_cache.json")


# ============================================================
# 纯函数指标：发布年龄 / 年龄感知赞门槛 / 机会分 / 探索分 / 相似度
# ============================================================

def _save_json_dict(path: pathlib.Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, data)
    except Exception:
        log.debug("写入状态文件失败 %s（忽略）", path, exc_info=True)


def _cooldown_time(now) -> float:
    if isinstance(now, datetime.datetime):
        return now.timestamp()
    return time.time() if now is None else float(now)


def _recent_rejections(path, now):
    # 软冷却到期后仍保留计数，直至验证成功或连续七天没有被拒。
    recent = {}
    for qid, entry in _load_json_dict(path).items():
        if not isinstance(entry, dict):
            continue
        ts = nonnegative_float(entry.get("ts"))
        if ts is None or not 0 <= now - ts < _REJECT_RETENTION:
            continue
        recent[qid] = {
            "qid": qid, "ts": ts, "reason": str(entry.get("reason") or ""),
            "count": int(positive_float(entry.get("count")) or 1),
        }
    return recent


def record_rejected_candidates(candidate_logs, now=None) -> None:
    """按 QID 原子更新连续拒绝次数，验证成功即解除冷却。"""
    if not _story_cfg("TOPIC_REJECT_COOLDOWN_ENABLE", True):
        return
    with _REJECT_LOCK:
        ts = _cooldown_time(now)
        path = _reject_cooldown_path()
        recent = _recent_rejections(path, ts)
        for candidate in candidate_logs or ():
            qid = canonical_qid(candidate.get("qid") or candidate.get("href"))
            if not qid:
                continue
            if candidate.get("verified"):
                recent.pop(qid, None)
                continue
            reason = str(candidate.get("reject_reason") or candidate.get("reason") or "")
            if not reason.startswith(_HARD_REASONS + _SOFT_REASONS):
                continue
            count = recent.get(qid, {}).get("count", 0) + 1
            recent[qid] = {"qid": qid, "ts": ts, "reason": reason, "count": count}
        if recent or path.exists():
            newest = sorted(recent, key=lambda key: recent[key]["ts"])[-500:]
            _save_json_dict(path, {key: recent[key] for key in newest})


def load_rejected_cooldown_qids(now=None) -> tuple[set[str], set[str]]:
    """硬拒绝冷却七天，软拒绝首次冷却十二小时，连续拒绝冷却三十六小时。"""
    hard, soft = set(), set()
    if not _story_cfg("TOPIC_REJECT_COOLDOWN_ENABLE", True):
        return hard, soft
    with _REJECT_LOCK:
        ts = _cooldown_time(now)
        recent = _recent_rejections(_reject_cooldown_path(), ts)
    for qid, entry in recent.items():
        if entry["reason"].startswith(_HARD_REASONS):
            hard.add(qid)
        elif entry["reason"].startswith(_SOFT_REASONS):
            ttl = (36 if entry["count"] >= 2 else 12) * 3600
            if ts - entry["ts"] < ttl:
                soft.add(qid)
    return hard, soft


def record_verified_story_author(author_url: str, author_name: str = "", likes: int | None = None) -> bool:
    """在 verify() 遇到高互动故事回答时，自动记录公开作者页作为低频反向召回种子。"""
    if not _story_cfg("TOPIC_AUTHOR_RECALL_ENABLE", True):
        return False
    norm_url = _normalize_people_answers_url(author_url)
    if not norm_url:
        return False
    min_likes = int(_story_cfg("TOPIC_AUTHOR_DISCOVER_MIN_LIKES", _AUTHOR_MIN_DISCOVER_LIKES) or _AUTHOR_MIN_DISCOVER_LIKES)
    likes_num = nonnegative_float(likes)
    if likes_num is None or likes_num < min_likes:
        return False

    fp = _authors_path()
    data = _load_json_dict(fp)
    authors = data.get("authors")
    if not isinstance(authors, list):
        authors = []

    now_ts = int(time.time())
    found = None
    for row in authors:
        if isinstance(row, dict) and _normalize_people_answers_url(row.get("url") or "") == norm_url:
            found = row
            break
    if found is not None:
        found["best_likes"] = max(int(found.get("best_likes") or 0), int(likes_num))
        if author_name:
            found["name"] = str(author_name)[:40]
        found["seen_count"] = int(found.get("seen_count") or 1) + 1
        found["updated_at"] = now_ts
    else:
        authors.append({
            "url": norm_url,
            "name": str(author_name or "")[:40],
            "best_likes": int(likes_num),
            "seen_count": 1,
            "discovered_at": now_ts,
            "updated_at": now_ts,
            "last_scanned_at": 0,
        })

    authors.sort(
        key=lambda r: (int(r.get("best_likes") or 0), int(r.get("updated_at") or 0)),
        reverse=True,
    )
    data["authors"] = authors[:_MAX_STORY_AUTHORS]
    _save_json_dict(fp, data)
    return True


def load_author_seeds() -> list[dict]:
    """合并用户配置种子 + 自动发现的高赞故事作者，按最久未扫优先排列。"""
    seen: dict[str, dict] = {}
    for raw in _story_cfg("TOPIC_AUTHOR_SEEDS", ()) or ():
        norm = _normalize_people_answers_url(raw)
        if norm and norm not in seen:
            seen[norm] = {"url": norm, "name": "", "best_likes": 0, "last_scanned_at": 0}

    saved = _load_json_dict(_authors_path()).get("authors") or []
    if isinstance(saved, list):
        for row in saved:
            if not isinstance(row, dict):
                continue
            norm = _normalize_people_answers_url(row.get("url") or "")
            if not norm:
                continue
            if norm in seen:
                seen[norm]["last_scanned_at"] = max(
                    int(seen[norm].get("last_scanned_at") or 0),
                    int(row.get("last_scanned_at") or 0),
                )
                seen[norm]["best_likes"] = max(
                    int(seen[norm].get("best_likes") or 0),
                    int(row.get("best_likes") or 0),
                )
            else:
                seen[norm] = {
                    "url": norm,
                    "name": str(row.get("name") or ""),
                    "best_likes": int(row.get("best_likes") or 0),
                    "last_scanned_at": int(row.get("last_scanned_at") or 0),
                }

    seeds = list(seen.values())
    seeds.sort(key=lambda r: (int(r.get("last_scanned_at") or 0), -int(r.get("best_likes") or 0)))
    return seeds


def _mark_author_scanned(author_url: str, now_ts: int) -> None:
    norm = _normalize_people_answers_url(author_url)
    if not norm:
        return
    fp = _authors_path()
    data = _load_json_dict(fp)
    authors = data.get("authors")
    if not isinstance(authors, list):
        authors = []
    updated = False
    for row in authors:
        if isinstance(row, dict) and _normalize_people_answers_url(row.get("url") or "") == norm:
            row["last_scanned_at"] = now_ts
            updated = True
            break
    if not updated:
        authors.append({
            "url": norm,
            "name": "",
            "best_likes": 0,
            "seen_count": 1,
            "discovered_at": now_ts,
            "updated_at": now_ts,
            "last_scanned_at": now_ts,
        })
    data["authors"] = authors[:_MAX_STORY_AUTHORS]
    _save_json_dict(fp, data)


def _read_author_links(browser, author_url):
    main = getattr(browser, "page", None)
    page = browser.context.new_page()
    try:
        browser.switch_page(page)
        return browser.get_author_answer_links(author_url)
    finally:
        with suppress(Exception):
            page.close()
        if main is not None:
            with suppress(Exception):
                browser.switch_page(main)


def _author_candidates(links, author_url, now):
    for item in links if isinstance(links, list) else ():
        if not isinstance(item, dict):
            continue
        href = (normalize_question_url(item.get("question_href") or "")
                or normalize_question_url(item.get("href") or ""))
        title = str(item.get("title") or "").strip()
        qid = canonical_qid(href)
        if title and href and qid:
            likes = nonnegative_float(item.get("likes"))
            yield dict(qid=qid, title=title, href=href, source="author_pool",
                       author_likes=int(likes) if likes is not None else None,
                       author_url=author_url, cached_at=now)


def _author_likes(item):
    return nonnegative_float(item.get("author_likes")) or 0


def _refresh_author_pool(browser, seeds, cached, now, path):
    if not (callable(getattr(browser, "get_author_answer_links", None)) and hasattr(browser, "context")
            and callable(getattr(browser, "switch_page", None))):
        return cached
    recent = {}
    for old in cached:
        if now - (nonnegative_float(old.get("cached_at")) or 0) <= 7 * 86400:
            qid = canonical_qid(normalize_question_url(old.get("href") or ""))
            if qid:
                recent[qid] = old
    scanned = False
    for seed in seeds:
        check_cancel()
        url = seed["url"]
        try:
            links = _read_author_links(browser, url)
            for item in _author_candidates(links, url, now):
                qid = item["qid"]
                if qid not in recent or _author_likes(item) >= _author_likes(recent[qid]):
                    recent[qid] = item
            _mark_author_scanned(url, now)
            scanned = True
        except (WorkflowCancelled, WebInteractionError):
            raise
        except Exception as exc:
            log.debug("作者反向召回扫描失败 %s（跳过）：%s", url, exc)
    if not scanned and not recent:
        return cached
    items = sorted(recent.values(), key=lambda r: (
        _author_likes(r), nonnegative_float(r.get("cached_at")) or 0), reverse=True)
    _save_json_dict(path, {"updated_at": now, "items": items[:200]})
    return items


def fetch_author_pool_candidates(browser, avoid=None, *, force_refresh: bool = False) -> list[dict]:
    """从优质故事作者的回答页低频召回，成功查到空列表也遵守缓存周期。"""
    if not _story_cfg("TOPIC_AUTHOR_RECALL_ENABLE", True):
        return []
    seeds = load_author_seeds()
    if not seeds:
        return []
    now = int(time.time())
    path = _author_cache_path()
    cache = _load_json_dict(path)
    raw = cache.get("items")
    items = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    updated = positive_float(cache.get("updated_at"))
    ttl = float(_story_cfg("TOPIC_AUTHOR_CACHE_TTL_SECONDS", 21600) or 21600)
    if force_refresh or updated is None or not 0 <= now - updated < ttl:
        limit = max(1, int(_story_cfg("TOPIC_AUTHOR_SCAN_PER_REFRESH", 2) or 2))
        items = _refresh_author_pool(browser, seeds[:limit], items, now, path)

    excluded = set(avoid or ())
    qids = question_ids(excluded)
    out = []
    for item in items:
        qid = canonical_qid(item.get("qid") or item.get("href"))
        href = item.get("href") or f"https://www.zhihu.com/question/{qid}"
        if qid and href not in excluded and qid not in qids:
            out.append(dict(qid=qid, href=href, title=str(item.get("title") or "").strip(),
                            source="author_pool", author_likes=item.get("author_likes"),
                            author_url=item.get("author_url") or "", is_hot=False))
    return sorted(out, key=_author_likes, reverse=True)


def _fetch_recommend_dom(browser, *, source_url=None, scan_recommend_fn=None) -> list[dict]:
    if callable(scan_recommend_fn):
        all_qs, _hot, _normal = scan_recommend_fn(browser, source_url)
        return list(all_qs or [])
    if browser is not None:
        browser.open_recommend_page(source_url)
        return list(browser.get_recommend_questions(max_cards=40) or [])
    return []


def is_candidate_excluded(qid: str, href: str, title: str, *,
                          excluded_qids: set[str],
                          excluded_hrefs: set[str],
                          micro_skip: bool = True) -> bool:
    """所有召回来源及滚动补池共用的唯一准入排除函数（3 条硬排除）。"""
    from core import topic_ledger, topic_radar

    norm_qid = canonical_qid(qid or href)
    norm_href = f"https://www.zhihu.com/question/{norm_qid}" if norm_qid else str(href or "").strip()
    if not norm_qid or not str(title or "").strip():
        return True
    if norm_qid in excluded_qids or norm_href in excluded_hrefs or str(href or "").strip() in excluded_hrefs:
        return True
    if micro_skip and topic_radar.is_micro_story_title(title):
        return True
    try:
        if topic_ledger.is_published(norm_qid):
            return True
    except Exception:
        pass
    return False


def recalled_question(item, source, excluded_qids, excluded_hrefs, micro_skip):
    """所有来源和翻页补题都执行同一套已答排除、短题过滤及地址规范化。"""
    if not isinstance(item, dict):
        return None
    href = str(item.get("href") or "").strip()
    qid = canonical_qid(item.get("qid") or href)
    if item.get("have_answer") is True:
        if qid:
            excluded_qids.add(qid)
        return None
    title = str(item.get("title") or "").strip()
    if is_candidate_excluded(qid, href, title, excluded_qids=excluded_qids,
                             excluded_hrefs=excluded_hrefs, micro_skip=micro_skip):
        return None
    return dict(item, qid=qid, href=f"https://www.zhihu.com/question/{qid}", title=title,
                source=source, recall_sources=[source])


def _merge_recall(merged, item):
    qid, source = item["qid"], item["source"]
    if "daily_new_answers" not in item and "new_answer_num" in item:
        item["daily_new_answers"] = nonnegative_float(item["new_answer_num"])
    old = merged.get(qid)
    if old is None:
        merged[qid] = item
        return
    if source not in old["recall_sources"]:
        old["recall_sources"].append(source)
    # 实时流量与对应时段的日增回答配对，不能跨来源回填缺失的竞争量。
    if old.get("daily_pv") is None and item.get("daily_pv") is not None:
        for key in ("daily_pv", "new_pv", "radar_source", "opportunity_score", "radar_meta"):
            if item.get(key) is not None:
                old[key] = item[key]
        if "daily_new_answers" in item:
            old["daily_new_answers"] = nonnegative_float(item["daily_new_answers"])
        old["source"] = source
    for key in ("followers", "answers", "likes", "comments", "author_likes", "author_url"):
        if old.get(key) is None and item.get(key) is not None:
            old[key] = item[key]
    if item.get("is_hot"):
        old["is_hot"] = True


def _recall_pools(items):
    median = pool_median_new_answers(items)
    live, explore = [], []
    for item in items:
        score = compute_opportunity_s(item.get("daily_pv"), daily_new_answers(item),
                                      fallback_new_answers=median)
        item["opportunity_s"] = score
        if score is not None:
            item.update(_fallback_new_answers=median, score=score)
            live.append(item)
        else:
            rank = float(_author_likes(item)) if item["source"] == "author_pool" else dom_pre_rank_score(item)
            item.update(_source_rank=rank, score=round(rank, 2))
            explore.append(item)
    live.sort(key=lambda q: (q["opportunity_s"], float(q.get("daily_pv") or 0)), reverse=True)
    explore.sort(key=lambda q: (bool(q.get("is_hot")), q["_source_rank"]), reverse=True)
    return dict(live=live, explore=explore, pool_median_new_answers=median)


def _read_source(name, fn, *args, **kwargs):
    """单个来源不可用时允许其他来源继续，账号异常或用户中止必须上抛。"""
    check_cancel()
    try:
        return list(fn(*args, **kwargs) or ())
    except (WorkflowCancelled, WebInteractionError):
        raise
    except Exception as exc:
        if name == "推荐页" and "登录态失效" in str(exc):
            raise
        log.warning("多源召回：%s不可用（%s），继续其他来源", name, exc)
        return []


def recall_candidates(browser, *, avoid=None, radar_enabled: bool = True,
                      include_recommend_dom: bool = True, include_author_pool: bool = True,
                      source_url=None, scan_recommend_fn=None, micro_skip: bool = True) -> dict:
    """多源召回后按题号去重。仅当没有其他候选时放回软冷却题。"""
    from core import topic_radar
    excluded = set(avoid or ())
    hard, soft = load_rejected_cooldown_qids()
    qids = question_ids(excluded) | hard
    sources = {"radar": [], "recommend_dom": [], "author_pool": []}
    if radar_enabled:
        sources["radar"] = _read_source("热题雷达", topic_radar.fetch_radar_candidates,
                                          browser, avoid=excluded, answered_qids_out=qids)
    if include_recommend_dom:
        sources["recommend_dom"] = _read_source("推荐页", _fetch_recommend_dom, browser,
                                                  source_url=source_url, scan_recommend_fn=scan_recommend_fn)
    if include_author_pool:
        sources["author_pool"] = _read_source("作者池", fetch_author_pool_candidates,
                                                browser, avoid=excluded | qids)

    merged = {}
    counts = dict.fromkeys(sources, 0)
    for name, rows in sources.items():
        for raw in rows:
            item = recalled_question(raw, name, qids, excluded, micro_skip)
            if item:
                counts[name] += 1
                _merge_recall(merged, item)
    eligible = [q for qid, q in merged.items() if qid not in qids]
    first = [q for q in eligible if q["qid"] not in soft]
    return dict(_recall_pools(first or eligible), counts=counts, excluded_qids=qids, soft_cooled_qids=soft)


def allocate_verify_batch(recalled: dict, count: int = 5, *,
                          radar_slots: int | None = None,
                          explore_slots: int | None = None) -> list[dict]:
    """按预算（默认 3 实时流量 + 2 探索来源，不足互补）挑出本轮待开页验证的候选。"""
    count = max(0, int(count or 0))
    if count <= 0:
        return []
    live = list((recalled or {}).get("live") or [])
    explore = list((recalled or {}).get("explore") or [])
    if not live and not explore:
        return []

    if radar_slots is None:
        radar_slots = int(_story_cfg("TOPIC_VERIFY_RADAR_SLOTS", 3) or 3)
    if explore_slots is None:
        explore_slots = int(_story_cfg("TOPIC_VERIFY_EXPLORE_SLOTS", 2) or 2)

    # 探索池按作者、推荐交错，任一侧名额不足时再按原顺序补满。
    authors = [q for q in explore if q.get("source") == "author_pool"]
    others = [q for q in explore if q.get("source") != "author_pool"]
    picked = live[:max(0, min(count, radar_slots))]
    used = {q.get("qid") for q in picked}
    alternates = [q for pair in zip_longest(authors, others) for q in pair
                  if q is not None and q.get("qid") not in used]
    take = max(0, min(count - len(picked), explore_slots))
    picked.extend(alternates[:take])
    used.update(q.get("qid") for q in alternates[:take])
    for q in chain(live, alternates[take:]):
        if len(picked) >= count:
            break
        if q.get("qid") not in used:
            picked.append(q)
            used.add(q.get("qid"))
    return picked


def _pick_from_pool(items, key, band):
    """分数进入同一档时先挑与近期文章更不同的题，完全同分保留召回次序。"""
    floor = max(it["_selection"][key] for it in items) * (1.0 - max(0.0, min(0.5, band)))

    def order(item):
        selection = item["_selection"]
        fallback = 0
        if key == "explore_score" and not selection[key]:
            fallback = nonnegative_float((item.get("q") or {}).get("opportunity_score")) or 0
        return selection["similarity"], -selection[key], -fallback, selection["index"]

    return min((item for item in items if item["_selection"][key] >= floor), key=order)


def _selection(item, index, similarity, threshold, median):
    q = item.get("q") or {}
    verification = item.get("verification") or {}
    title = item.get("title") or q.get("title") or ""
    fp = candidate_fingerprint(title, item.get("answer") or "")
    sim = similarity(fp)
    opportunity = positive_float(q.get("opportunity_s"))
    if opportunity is None:
        fallback = nonnegative_float(q.get("_fallback_new_answers"))
        opportunity = compute_opportunity_s(q.get("daily_pv"), daily_new_answers(q),
                                            fallback_new_answers=median if fallback is None else fallback)
    likes = verification.get("best_answer_likes")
    if likes is None:
        likes = (item.get("footer") or {}).get("likes")
    explore = compute_explore_score(likes, verification.get("best_answer_age_days"),
                                    verified_story_count=int(verification.get("verified_story_count") or 1))
    multiplier = freshness_opportunity_multiplier(q, verification)
    tier = next((level for source in (verification, item, q)
                 if (level := source.get("topic_tier") or source.get("tier"))), "broad")
    return {
        "index": index, "fingerprint": fp, "similarity": sim, "near_duplicate": sim >= threshold,
        "base_opportunity_s": opportunity, "freshness_multiplier": multiplier,
        "opportunity_s": round(opportunity * multiplier, 2) if opportunity is not None else None,
        "explore_score": round(explore * multiplier, 2), "topic_tier": tier,
    }


def select_best_verified(verified_items: list[dict], *,
                         recent_texts: list[str] | None = None,
                         batch_texts: list[str] | None = None,
                         decision_history: list[str] | None = None,
                         explore_every_n: int | None = None,
                         near_dup_threshold: float | None = None,
                         tie_band: float | None = None) -> tuple[dict | None, dict]:
    """唯一终选函数：按真实机会排序 + 单一 n-gram 去重 + 透明探索配额选出最佳 1 题。"""
    if not verified_items:
        return None, {"decision_mode": "empty", "verified_count": 0}

    if explore_every_n is None:
        explore_every_n = int(_story_cfg("TOPIC_EXPLORE_EVERY_N", 3) or 3)
    if near_dup_threshold is None:
        near_dup_threshold = float(_story_cfg("TOPIC_SIMILARITY_NEAR_DUP", 0.45) or 0.45)
    if tie_band is None:
        tie_band = float(_story_cfg("TOPIC_SIMILARITY_TIE_BAND", 0.20) or 0.20)

    corpus = [t for t in list(recent_texts or []) + list(batch_texts or []) if str(t or "").strip()]
    similarity = corpus_similarity(corpus)
    med_new = pool_median_new_answers(verified_items)

    for idx, item in enumerate(verified_items):
        item["_selection"] = _selection(item, idx, similarity, near_dup_threshold, med_new)
    radar_count = sum(it["_selection"]["opportunity_s"] is not None for it in verified_items)

    # 两池统一去重。无实时流量的故事题不能挤掉唯一的实时需求来源。
    fresh_items = [it for it in verified_items if not it["_selection"]["near_duplicate"]]
    active_items = fresh_items or verified_items
    story_items = [it for it in active_items
                   if it["_selection"]["topic_tier"] == "story"]
    if story_items and (
        any(it["_selection"]["opportunity_s"] is not None for it in story_items)
        or not any(it["_selection"]["opportunity_s"] is not None for it in active_items)
    ):
        active_items = story_items
    elif story_items:
        # 两档共存时，故事题都在探索池，保留小幅同池优先。
        for item in story_items:
            sel = item["_selection"]
            sel["explore_score"] = round(sel["explore_score"] * 1.12, 2)
    radar_pool = [it for it in active_items
                  if it["_selection"]["opportunity_s"] is not None]
    explore_pool = [it for it in active_items
                    if it["_selection"]["opportunity_s"] is None]

    recent = reversed(list(decision_history or ()))
    consecutive = sum(1 for _ in takewhile(lambda m: m == "exploit_radar", recent))
    due = explore_every_n > 0 and consecutive >= explore_every_n - 1
    if explore_pool and (not radar_pool or due):
        winner = _pick_from_pool(explore_pool, "explore_score", tie_band)
        mode = "explore_source" if radar_count else "fallback_explore"
    else:
        winner = _pick_from_pool(radar_pool, "opportunity_s", tie_band)
        mode = "exploit_radar"

    sel = winner["_selection"]
    summary = {
        "decision_mode": mode,
        "verified_count": len(verified_items),
        "radar_verified_count": radar_count,
        "explore_verified_count": len(verified_items) - radar_count,
        "selected_opportunity_s": sel["opportunity_s"],
        "selected_explore_score": sel["explore_score"],
        "selected_similarity": sel["similarity"],
        "selected_near_duplicate": sel["near_duplicate"],
        "selected_topic_tier": sel["topic_tier"],
    }
    return winner, summary


def rank_candidates_unified(candidates: list[dict], *,
                            recent_texts: list[str] | None = None,
                            decision_history: list[str] | None = None) -> list[dict]:
    """统一终选排序接口（供 story_scoring / 离线批量复用，彻底消灭第二套评分器）。

    内部反复调用 select_best_verified() 确定全序，并把已入列候选加入 batch_texts 去重。
    """
    from core.topic_radar import is_narrative_story_reference

    items = [c for c in (candidates or []) if isinstance(c, dict)]
    if not items:
        return []

    wrapped = []
    for pos, cand in enumerate(items):
        ans = str(cand.get("answer") or "").strip()
        footer = cand.get("footer") if isinstance(cand.get("footer"), dict) else {}
        if footer.get("likes") is None and cand.get("likes") is not None:
            footer = dict(footer, likes=cand.get("likes"))
        age_days = parse_publish_age_days(footer.get("publish_time"))
        q = dict(cand)
        if "daily_new_answers" not in q and "new_answers" in q:
            q["daily_new_answers"] = nonnegative_float(q.get("new_answers"))
        # 绝不把旧启发式 opportunity_score 冒充为新版实时 PV 机会分 opportunity_s：
        # 无真实 daily_pv 的候选统一归入探索池按真实点赞与新鲜度排序。
        existing_ver = cand.get("verification") if isinstance(cand.get("verification"), dict) else {}
        tag_info = classify_question_topics(
            q.get("topics") or existing_ver.get("topics"), q.get("title") or "",
        )
        if tag_info["tier"] == "excluded":
            continue
        tier = (existing_ver.get("topic_tier") or existing_ver.get("tier")
                or cand.get("topic_tier") or cand.get("tier") or tag_info["tier"])
        ver_meta = dict(existing_ver)
        ver_meta.update({
            "verified_story_count": int(existing_ver.get("verified_story_count") or 1),
            "best_answer_likes": (
                existing_ver.get("best_answer_likes")
                if existing_ver.get("best_answer_likes") is not None
                else footer.get("likes")
            ),
            "best_answer_age_days": (
                existing_ver.get("best_answer_age_days")
                if existing_ver.get("best_answer_age_days") is not None
                else age_days
            ),
            "topic_tier": tier, "tier": tier,
            "topics": existing_ver.get("topics", tag_info["topics"]),
            "topics_missing": existing_ver.get("topics_missing", tag_info["topics_missing"]),
        })
        wrapped.append({
            "q": q,
            "title": str(cand.get("title") or "").strip(),
            "answer": ans,
            "footer": footer,
            "verification": ver_meta,
            "_orig_cand": cand,
            "_orig_pos": pos,
        })

    if len(wrapped) <= 1:
        return [w["_orig_cand"] for w in wrapped]

    # 已验证候选直接排序；未验证的裸列表优先保留通过完整叙事体实证或长正文候选
    def _verified(w):
        return isinstance(w["_orig_cand"].get("verification"), dict)

    remaining = wrapped
    if not all(map(_verified, wrapped)):
        min_ref = int(_story_cfg("TOPIC_RADAR_MIN_REF_CHARS", 1200) or 1200)
        narrative_only = [
            w for w in wrapped
            if _verified(w) or (w["answer"] and is_narrative_story_reference(
                w["answer"], min_chars=min(min_ref, 300))[0])
        ]
        remaining = narrative_only or [w for w in wrapped if len(w["answer"]) >= 300] or wrapped

    base_recent = list(recent_texts) if recent_texts is not None else load_recent_fingerprints(12)
    hist = list(decision_history) if decision_history is not None else load_recent_decision_modes(12)
    ordered = []
    batch_fps = []
    while remaining:
        winner, summary = select_best_verified(
            remaining,
            recent_texts=base_recent,
            batch_texts=batch_fps,
            decision_history=hist,
        )
        if winner is None:
            break
        ordered.append(winner["_orig_cand"])
        batch_fps.append(candidate_fingerprint(winner["title"], winner["answer"]))
        mode = summary.get("decision_mode") or ""
        if mode in ("exploit_radar", "explore_source", "fallback_explore"):
            hist.append(mode)
        remaining = [w for w in remaining if w is not winner]
    return ordered


# ============================================================
# 决策遥测日志（data/state/topic_decisions.jsonl）
# ============================================================

def _decisions():
    try:
        return list(iter_rows(_decisions_path()))
    except OSError:
        return []


def load_recent_decision_modes(limit: int = 12) -> list[str]:
    """有效模式按时间从旧到新，排除没有生成题目的轮次。"""
    valid = {"exploit_radar", "explore_source", "fallback_explore"}
    modes = (str(row.get("decision_mode") or "").strip() for row in _decisions())
    return [mode for mode in modes if mode in valid][-max(1, int(limit)):]


def load_recent_fingerprints(limit: int = 12) -> list[str]:
    """优先用最近入选记录，按题号去重后再从台账补齐。"""
    from core import topic_ledger
    limit = max(1, int(limit))
    texts, seen = [], set()

    def append(qid, text):
        if qid:
            if qid in seen:
                return
            seen.add(qid)
        if value := str(text or "").strip():
            texts.append(value)

    for row in reversed(_decisions()):
        if row.get("selected_title"):
            append(str(row.get("selected_qid") or ""), row.get("selected_fingerprint") or row["selected_title"])
        if len(texts) >= limit:
            return texts
    for row in reversed(list(topic_ledger._iter_recent_records(max_age_days=30))):
        if str(row.get("source") or "").strip().lower() in ("manual", "unanswerable", "deleted", "skipped"):
            continue
        append(canonical_qid(row.get("url") or row.get("qid")), row.get("title"))
        if len(texts) >= limit:
            break
    return texts


def record_topic_decision(*, recall_counts: dict | None,
                          candidate_logs: list[dict],
                          winner: dict | None,
                          summary: dict) -> None:
    """持久化每轮选题完整决策轨迹（含被淘汰候选与原因），支撑 7 日对照复盘。"""
    record_rejected_candidates(candidate_logs)
    try:
        from core.version import VERSION
    except Exception:
        VERSION = ""
    try:
        from core.topic_strategy import classify_track
    except Exception:
        classify_track = None

    winner_q = (winner or {}).get("q") or {}
    winner_title = (winner or {}).get("title") or winner_q.get("title") or ""
    winner_sel = (winner or {}).get("_selection") or {}
    winner_ver = (winner or {}).get("verification") or {}
    winner_qid = canonical_qid(winner_q.get("qid") or winner_q.get("href"))
    track = classify_track(winner_title) if (classify_track and winner_title) else ""

    record = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "version": VERSION,
        "decision_mode": summary.get("decision_mode") or "",
        "verified_count": summary.get("verified_count", 0),
        "waves": summary.get("waves", 0),
        "recall_counts": dict(recall_counts or {}),
        "selected_qid": winner_qid,
        "selected_title": winner_title[:120],
        "selected_source": winner_q.get("source") or winner_q.get("radar_source") or "",
        "selected_track": track,
        "selected_opportunity_s": summary.get("selected_opportunity_s"),
        "selected_explore_score": summary.get("selected_explore_score"),
        "selected_similarity": summary.get("selected_similarity"),
        "selected_topics": winner_ver.get("topics") or winner_q.get("topics") or [],
        "selected_topic_tier": (winner_ver.get("topic_tier")
                                or winner_sel.get("topic_tier") or winner_q.get("topic_tier")
                                or ("broad" if winner else None)),
        "selected_expand_state": winner_ver.get("expand_state") or "unknown",
        "selected_paid_yanxuan": bool(winner_ver.get("is_paid_yanxuan")),
        "selected_fingerprint": str(winner_sel.get("fingerprint") or winner_title)[:180],
        "candidates": candidate_logs,
    }
    fp = _decisions_path()
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with _DECISION_LOCK:
            lines = deque(maxlen=_MAX_DECISION_LOG_LINES)
            if fp.exists():
                with fp.open("r", encoding="utf-8") as stream:
                    lines.extend(raw.rstrip("\n") + "\n" for raw in stream if raw.strip())
            if len(lines) == lines.maxlen:
                lines.append(line)
                atomic_write_text(fp, "".join(lines))
            else:
                append_row(fp, record)
    except (OSError, UnicodeError):
        log.debug("写入 topic_decisions.jsonl 失败（不影响流程）", exc_info=True)
