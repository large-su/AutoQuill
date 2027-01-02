"""已发布内容数据看板数据层。

负责：读取知乎创作中心已发布内容快照（data/published_answers_*.json）、
从创作中心完整滚动抓取并落盘、数值/日期归一化、筛选搜索排序、汇总。
零 UI 依赖；由 webui/server.py 的 /api/dashboard 系列端点调用。
"""

from __future__ import annotations

import json
import logging
import os
import time
import threading
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from statistics import median

from core import detectors, release_windows
from core.atomic_file import atomic_write_json
from core.task_context import WorkflowCancelled
from core.feedback_snapshot import METRICS, counts, genre_of, measurement, metrics, optional_number, publication_day
from workflows.creator import _snapshot as _snap, creator_cards

log = logging.getLogger(__name__)

# 保留旧调用方使用的题材规则入口，规则本身只在 core.detectors 维护。
GENRE_RULES = detectors.GENRE_RULES
classify_genre = detectors.classify_genre

_URL = "https://www.zhihu.com/creator/manage/creation/answer"
_FEEDBACK_REFRESH_LOCK = threading.Lock()
_MAX_SCROLL_ROUNDS = 500
_SCROLL_BUDGET_SECONDS = 600
_LOAD_CACHE_LOCK = threading.Lock()
_LOAD_CACHE = {}


def _invalidate_load_cache():
    with _LOAD_CACHE_LOCK:
        _LOAD_CACHE.clear()


# 抽卡片 JS：每张 .CreationManage-CreationCard 提取 id/标题/发布/正文/互动
_EXTRACT_JS = r"""
() => {
  const out = [];
  document.querySelectorAll('.CreationManage-CreationCard').forEach(card => {
    const a = card.querySelector('a[href*="/answer/"]');
    const href = a ? a.href : '';
    const m = href.match(/answer\/(\d+)/);
    const titleEl = card.querySelector('.CreationCardTitle-wrapper span');
    const pubEl = card.querySelector('[data-tooltip]');
    const textEl = card.querySelector('.CreationCardContent-text span');
    const metrics = {};
    card.querySelectorAll('div').forEach(d => {
      const t = (d.innerText || '').replace(/\s+/g, '').trim();
      if (/^(阅读|赞同|评论|收藏|喜欢)$/.test(t) && !metrics[t]) {
        const parent = d.parentElement;
        let valEl = null;
        if (parent) {
          const kids = Array.from(parent.querySelectorAll(':scope > div, :scope > span'));
          const idx = kids.indexOf(d);
          valEl = kids[idx - 1] || kids[idx + 1] || parent.querySelector('div');
        }
        metrics[t] = valEl ? (valEl.innerText || '').replace(/[\u200b-\u200d\ufeff]/g, '').trim() : '';
      }
    });
    // 兜底：整卡文本按「值+标签 / 标签+值」抓取，兼容知乎页面结构小版本差异
    if (Object.keys(metrics).length < 5) {
      const text = (card.innerText || '').replace(/\s+/g, '').replace(/[\u200b-\u200d\ufeff]/g, '');
      const grab = (label) => {
        const hit = text.match(new RegExp('(\\d+(?:\\.\\d+)?(?:万|千|w|k|W|K)?)' + label))
                 || text.match(new RegExp(label + '(\\d+(?:\\.\\d+)?(?:万|千|w|k|W|K)?)'));
        return hit ? hit[1] : '';
      };
      ['阅读', '赞同', '评论', '收藏', '喜欢'].forEach((l) => { if (!metrics[l]) metrics[l] = grab(l); });
    }
    out.push({
      aid: m ? m[1] : '',
      url: href,
      title: titleEl ? (titleEl.innerText || '').trim() : '',
      publish: pubEl ? (pubEl.getAttribute('data-tooltip') || '').replace(/^发布于\s*/, '') : '',
      content: textEl ? (textEl.innerText || '').trim() : '',
      metrics: metrics,
    });
  });
  return out;
}
"""


def _to_number(value):
    return int(measurement(value) or 0)


def _norm_date(value):
    """近期 tooltip 无年份，以采集当天为准。"""
    return publication_day(value, datetime.now().date())


def _normalize_row(r):
    m = r.get("metrics") or {}
    row = {
        "aid": str(r.get("aid") or ""),
        "url": r.get("url") or "",
        "title": (r.get("title") or "").strip(),
        "publish": (r.get("publish") or "").strip(),
        "publish_date": _norm_date(r.get("publish")),
        "content": (r.get("content") or "").strip(),
        **counts(r),
        # 留存原始值，供演进页区分缺测和零。
        "metrics": dict(m),
    }
    row["genre"] = genre_of(row)
    return row


def _latest_file():
    """返回最新的 published_answers_*.json（按修改时间），无则 None。"""
    return _snap.latest_file(_snap.data_dir(), "published_answers_*.json")


def _coerce_row(r):
    """兼容两种快照行格式：
    - 原始行带 metrics 字典，按当前口径归一化。
    - 历史展平行保留 reads/likes/... 等字段，仅补齐缺少的 genre。
    """
    if isinstance(r.get("metrics"), dict):
        return _normalize_row(r)
    if r.get("genre") is None:
        r = dict(r)
        r["genre"] = genre_of(r)
    return r


def _engagement_rates(r):
    """补充赞读比、正文预览，并按发布天数归一互动。

    在原行上追加 likes_per_day / reads_per_day / engagement_per_day
    （互动分 = 赞 + 3×评 + 2.5×藏 + 2×喜欢，/天数）；无法解析日期返回 0。
    """
    out = dict(r)
    likes = _to_number(r.get("likes"))
    reads = _to_number(r.get("reads"))
    out["like_rate"] = round(likes * 100.0 / reads, 2) if reads > 0 else 0.0
    text = " ".join((r.get("content") or "").split())
    out["excerpt"] = text[:120] + ("…" if len(text) > 120 else "")
    pd = r.get("publish_date") or ""
    try:
        y, mo, d = (int(x) for x in pd.split("-"))
        age = max(1, (datetime.now() - datetime(y, mo, d)).days)
    except (ValueError, TypeError):
        age = None
    if age is None:
        out["likes_per_day"] = 0.0
        out["reads_per_day"] = 0.0
        out["engagement_per_day"] = 0.0
        return out
    comments = _to_number(r.get("comments"))
    collects = _to_number(r.get("collects"))
    favors = _to_number(r.get("favors"))
    out["likes_per_day"] = round(likes / age, 2)
    out["reads_per_day"] = round(reads / age, 2)
    out["engagement_per_day"] = round(
        (likes + 3.0 * comments + 2.5 * collects + 2.0 * favors) / age, 2)
    return out


def _engagement(rows):
    """快照互动合计，用于判断快照是否「有真实数据」（全 0 视为异常）。"""
    return sum(sum(r[key] for key in METRICS) for r in rows)


_FUNNEL_SIDECAR_FIELDS = (
    "impressions", "ctr", "new_follows", "positive_interact_rate",
    "upvote_rate",
)


def _funnel_path():
    return _snap.data_dir() / "state" / "funnel_metrics.json"


def _rate_or_none(value):
    """数值原样保留，百分数字符串转小数比例。"""
    if isinstance(value, str):
        value = value.strip()
    percent = isinstance(value, str) and value.endswith("%")
    number = optional_number(value[:-1] if percent else value)
    if number is None:
        return None
    return number / 100.0 if percent else float(number)


def _first_present(mapping, *keys):
    for key in keys:
        if key in mapping:
            return mapping.get(key)
    return None


def _funnel_row(item, observed_at):
    """接收不同代的知乎字段。真实零值不丢失，分母缺失或为零时比率留空。"""
    if not isinstance(item, dict):
        return None
    raw_aid = _first_present(item, "aid", "answer_id", "content_id")
    if raw_aid is None and isinstance(item.get("answer"), dict):
        raw_aid = _first_present(item["answer"], "id", "url_token", "aid")
    if raw_aid is None or not str(raw_aid).strip():
        return None

    def ratio(value, total):
        if value is None or total is None or total <= 0:
            return None
        return round(float(value) / float(total), 4)

    impressions = optional_number(_first_present(item, "show", "impressions"))
    pv = optional_number(_first_present(item, "pv", "read_num"))
    upvotes = optional_number(_first_present(item, "upvote", "upvotes"))
    return str(raw_aid).strip(), {
        "impressions": impressions, "pv": pv, "upvotes": upvotes,
        "new_follows": optional_number(_first_present(item, "new_follow_uv", "new_follows")),
        "positive_interact_rate": _rate_or_none(item.get("positive_interact_rate")),
        "ctr": ratio(pv, impressions), "upvote_rate": ratio(upvotes, pv),
        "observed_at": observed_at,
    }


def _fetch_realtime_funnel(browser, max_pages=15, stop_flag=None):
    """只读分页。失败、末页或整页重复时保留此前获取的数据。"""
    page_size = 20
    try:
        max_pages = max(1, int(max_pages))
    except (TypeError, ValueError, OverflowError):
        max_pages = 15
    observed_at = datetime.now(release_windows.ZH_TZ).isoformat(timespec="seconds")
    endpoint = "https://www.zhihu.com/api/v4/creators/analysis/realtime/content/list"
    headers = {
        "Referer": "https://www.zhihu.com/creator/analytics/content-analysis/answer?page=1&tab=single",
        "Accept": "application/json, text/plain, */*",
    }
    out = {}
    for offset in range(0, max_pages * page_size, page_size):
        if stop_flag and stop_flag():
            break
        url = f"{endpoint}?type=answer&offset={offset}&limit={page_size}"
        try:
            get = browser.context.request.get
            try:
                response = get(url, headers=headers, timeout=8000)
            except TypeError:
                response = get(url, timeout=8000)
            ok, status = getattr(response, "ok", None), getattr(response, "status", None)
            if ok is False or (ok is None and status is None) or (status is not None and int(status) != 200):
                break
            payload = response.json()
        except WorkflowCancelled:
            raise
        except Exception as exc:
            log.debug("实时漏斗读取失败（offset=%s）：%s", offset, exc)
            break
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list) or not items:
            break
        before = len(out)
        for item in items:
            row = _funnel_row(item, observed_at)
            if row:
                aid, values = row
                out[aid] = values
        if len(out) == before or len(items) < page_size:
            break
    return out


def _load_funnel_sidecar(path=None):
    """读取漏斗旁路文件，兼容平铺 {aid: {...}} 与 {metrics: {...}} 形状。"""
    fp = Path(path) if path is not None else _funnel_path()
    if not fp.exists():
        return {}
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    for wrapper in ("metrics", "items", "data"):
        nested = data.get(wrapper)
        if isinstance(nested, dict):
            data = nested
            break
    clean = {}
    for aid, info in data.items():
        if isinstance(aid, str) and isinstance(info, dict):
            clean[aid] = info
    return clean


def _merge_funnel_sidecar(funnel_map, path=None):
    """把本次漏斗指标原子合并进旁路文件（非致命）。"""
    if not isinstance(funnel_map, dict) or not funnel_map:
        return None
    fp = Path(path) if path is not None else _funnel_path()
    merged = _load_funnel_sidecar(path=fp)
    merged.update(funnel_map)
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(fp, merged)
        _invalidate_load_cache()
        return fp
    except OSError as exc:
        log.warning("实时漏斗旁路写入失败（不影响快照）：%s", exc)
        return None


def load() -> dict:
    """读取看板快照。若最新快照互动数据异常（如页面改版导致全 0），
    自动回退到最近一份有真实互动的快照，避免看板被清空。

    返回 {rows(已归一化), total, generated_at, source_file}。
    """
    day = date.today().isoformat()
    with _LOAD_CACHE_LOCK:
        d, source = _snap.load_snapshot(
            _snap.data_dir(), "published_answers_*.json", coerce_row=_coerce_row,
            id_keys=("aid",), quality_of=_engagement, cache_day=day, with_fingerprint=True)
        funnel = _funnel_path()
        try:
            stat = funnel.stat()
            sidecar = (str(funnel), stat.st_mtime_ns, stat.st_size)
        except OSError:
            sidecar = (str(funnel), None, None)
        key = (os.fspath(_snap.data_dir().resolve()), source, sidecar, day)
        if key not in _LOAD_CACHE:
            rows = [_engagement_rates(r) for r in d["rows"]]
            funnel_map = _load_funnel_sidecar()
            for row in rows:
                info = funnel_map.get(str(row.get("aid") or ""))
                if isinstance(info, dict):
                    row.update({k: info[k] for k in _FUNNEL_SIDECAR_FIELDS if k in info})
            _LOAD_CACHE.clear()
            _LOAD_CACHE[key] = rows
        d["rows"] = [dict(r) for r in _LOAD_CACHE[key]]
        for row in d["rows"]:
            if isinstance(row.get("metrics"), dict):
                row["metrics"] = dict(row["metrics"])
        return d


def filter_rows(rows: list[dict], q="", start="", end="", min_likes=0,
                min_reads=0, min_comments=0, min_collects=0, min_favors=0,
                sort="newest", direction="desc", genre: str = "") -> list[dict]:
    """筛选 + 搜索 + 排序。

    q 匹配标题/正文；start/end 为 YYYY-MM-DD（含）。
    各 min_* 门槛：>0 时生效，0 表示不限。
    题材精确匹配。指标类排序默认降序，缺测值在两个方向都排在末尾。
    次级排序：指标类取发布时间，时间类取赞同，让同值条目顺序稳定。
    """
    q = (q or "").strip().lower()
    out = []
    for r in rows:
        if genre and r.get("genre") != genre:
            continue
        if q and q not in r["title"].lower() and q not in r["content"].lower():
            continue
        if min_likes and r["likes"] < min_likes:
            continue
        if min_reads and r["reads"] < min_reads:
            continue
        if min_comments and r["comments"] < min_comments:
            continue
        if min_collects and r["collects"] < min_collects:
            continue
        if min_favors and r["favors"] < min_favors:
            continue
        d = r["publish_date"]
        if start and d and d < start:
            continue
        if end and d and d > end:
            continue
        out.append(r)
    sort = sort or "newest"
    if sort in {"likes", "reads", "comments", "collects", "favors", "like_rate",
                "likes_per_day", "recent_reads_7d", "recent_likes_7d", "impressions", "ctr"}:
        known = [r for r in out if r.get(sort) is not None]
        known.sort(key=lambda r: (r[sort], r["publish_date"] or "0000-00-00"),
                   reverse=(direction or "").lower() != "asc")
        known.extend(r for r in out if r.get(sort) is None)
        return known
    out.sort(key=lambda r: (r["publish_date"] or "0000-00-00", r["likes"], r["reads"]),
             reverse=sort != "oldest" and (direction or "").lower() != "asc")
    return out


def summarize(rows) -> dict:
    """汇总统计（供看板 KPI 卡使用）。"""
    n = len(rows)
    likes = sum(r["likes"] for r in rows)
    reads = sum(r["reads"] for r in rows)
    comments = sum(r["comments"] for r in rows)
    collects = sum(r["collects"] for r in rows)
    favors = sum(r["favors"] for r in rows)
    liked = sum(1 for r in rows if r["likes"] > 0)
    dates = [r["publish_date"] for r in rows if r["publish_date"]]
    return {
        "total": n,
        "liked": liked,
        "sum_likes": likes,
        "sum_reads": reads,
        "sum_comments": comments,
        "sum_collects": collects,
        "sum_favors": favors,
        "like_rate": round(likes * 100.0 / reads, 2) if reads > 0 else 0.0,
        "collect_rate": round(collects * 100.0 / reads, 2) if reads > 0 else 0.0,
        "avg_engage": round((likes + comments + collects + favors) / n, 1) if n else 0.0,
        "median_likes": int(median(r["likes"] for r in rows)) if n else 0,
        "median_reads": int(median(r["reads"] for r in rows)) if n else 0,
        "avg_likes": int(likes / n) if n else 0,
        "avg_reads": int(reads / n) if n else 0,
        "liked_ratio": int(liked * 100 / n) if n else 0,
        "date_min": min(dates) if dates else "",
        "date_max": max(dates) if dates else "",
    }


def summarize_funnel(rows) -> dict:
    """只在有曝光观测的作品上计算加权点击率（百分数）。"""
    covered = [r for r in rows if r.get("impressions") is not None]
    impressions = sum(r["impressions"] for r in covered)
    reads = sum(r["reads"] for r in covered)
    return {
        "covered": len(covered), "total": len(rows),
        "sum_impressions": impressions, "sum_reads_covered": reads,
        "avg_ctr": round(reads * 100.0 / impressions, 2) if impressions > 0 else None,
        "sum_new_follows": sum(r.get("new_follows") or 0 for r in covered),
    }


def poor_and_old(rows, before="", max_likes=5, max_reads=100,
                 max_comments=1, max_collects=0, max_favors=0):
    """筛选「时间久远 + 数据不佳」：before(YYYY-MM-DD) 之前发布，且各项均低于阈值。

    默认阈值即「数据不佳」的默认评判：赞同<=5、阅读<=100、评论<=1、收藏<=0、喜欢<=0。
    返回命中行（已归一化）。
    """
    out = []
    for r in rows:
        d = r["publish_date"]
        if before and (not d or d >= before):
            continue
        if r["likes"] > max_likes:
            continue
        if r["reads"] > max_reads:
            continue
        if r["comments"] > max_comments:
            continue
        if r["collects"] > max_collects:
            continue
        if r["favors"] > max_favors:
            continue
        out.append(r)
    # 按时间旧→新排序，便于批量清
    out.sort(key=lambda r: r["publish_date"])
    return out


def prune_aids(aids):
    """从最新快照移除指定 aid（本地看板数据，可重抓恢复）。返回移除数量。

    2026-09-19 起：知乎删除成功后由 dashboard_api 自动调用——网页端删掉了，
    本地看板同步剔除，用户不必再整页重抓一次。"""
    removed = _snap.prune_rows(_snap.data_dir(), "published_answers_*.json", "aid", aids)
    if removed:
        _invalidate_load_cache()
    return removed


# 同一条 URL 规则同时用于点菜单、点删除和复查结果。重定向到其他回答时停止。
_ANSWER_ACTION = r"""([aid, action]) => {
  const m = location.pathname.match(/^\/(?:question\/\d+\/)?answer\/(\d+)\/?$/);
  if (!m || m[1] !== aid) return false;
  if (action === 'gone') {
    const error = document.querySelector('.ErrorPage, .ErrorPage-content, .EmptyState');
    if (!error && document.querySelector('.AnswerItem, .RichContent-inner')) return false;
    return /被删除|已删除|内容不存在|回答不存在/.test((error || document.body).innerText || '');
  }
  const hits = Array.from(document.querySelectorAll('button')).filter(button => {
    const name = (button.innerText || '').replace(/[\u200b-\u200d\ufeff]/g, '').trim();
    return name === action && button.offsetParent && !button.disabled;
  });
  if (hits.length !== 1) return false;
  hits[0].click();
  return true;
}"""


def delete_zhihu(aids, progress=None, stop_flag=None):
    """只处理界面已确认的回答。打开回答页，操作设置菜单，再按原编号核对回执。"""
    ids = creator_cards.identifiers(aids)
    with creator_cards.session() as b:
        def visit(aid):
            target = f"https://www.zhihu.com/answer/{aid}"
            try:
                b.page.goto(target, wait_until="domcontentloaded", timeout=30000)
            except WorkflowCancelled:
                raise
            except Exception as exc:
                log.warning("回答 %s 页面导航异常（%s），重试一次", aid, exc)
                time.sleep(2.0)
                b.page.goto(target, wait_until="domcontentloaded", timeout=30000)
            time.sleep(2.5)
            creator_cards.check_login(b)

        def try_one(aid):
            visit(aid)
            if b._safe_evaluate(_ANSWER_ACTION, [aid, "gone"]):
                return "skip", "页面显示已删除/不存在，跳过"
            for pause in (1.2, 1.0):
                if not b._safe_evaluate(_ANSWER_ACTION, [aid, "设置"]):
                    return "retry_menu", "未定位到目标回答的设置菜单"
                time.sleep(pause)
                if b._safe_evaluate(_ANSWER_ACTION, [aid, "删除"]):
                    break
                time.sleep(0.6)
            else:
                return "retry_menu", "未找到「删除」"
            time.sleep(0.4)
            b._safe_evaluate(creator_cards.CONFIRM_DELETE)
            time.sleep(1.5)
            creator_cards.check_login(b)
            if not b._safe_evaluate(_ANSWER_ACTION, [aid, "gone"]):
                # 完成后可能跳转到问题页。只重新读取目标，不重复触发删除。
                visit(aid)
                if not b._safe_evaluate(_ANSWER_ACTION, [aid, "gone"]):
                    return "unconfirmed", "未确认删除结果，请人工核对"
            return "deleted", "已删除"

        return creator_cards.delete_each(ids, try_one, unit="条", progress=progress, stop_flag=stop_flag)


def _previous_snapshot():
    """从同一份旧快照读取进度基准和互动基准。损坏的历史文件不阻止新抓取。"""
    path = _latest_file()
    if not path:
        return 0, 0
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        return sum(bool(r.get("aid")) for r in rows), _engagement(_coerce_row(r) for r in rows)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return 0, 0


@contextmanager
def _optional_observation(label, level=logging.DEBUG):
    """补充数据独立保存。普通故障不丢整批作品，用户取消仍交回作业处理。"""
    try:
        yield
    except WorkflowCancelled:
        raise
    except Exception as exc:
        log.log(level, "%s未保存（保留作品快照）：%s", label, type(exc).__name__)


def _sync_analytics(browser, stop_flag):
    """漏斗历史、官方统计与作品快照使用同一次抓取，缺失的辅助数据不补零。"""
    from workflows.creator import zhihu_analytics

    funnel = {}
    with _optional_observation("实时漏斗", logging.WARNING):
        items = _fetch_realtime_funnel(browser, stop_flag=stop_flag)
        if items:
            _merge_funnel_sidecar(items)
            funnel = items
    if stop_flag and stop_flag():
        return None, {}
    stamp = datetime.now(release_windows.ZH_TZ).isoformat(timespec="microseconds")
    if funnel:
        with _optional_observation("当日漏斗汇总"):
            zhihu_analytics.record_funnel_daily(funnel, stamp, data_dir=_snap.data_dir())
    with _optional_observation("官方统计"):
        zhihu_analytics.sync_with_browser(browser, data_dir=_snap.data_dir())
    return stamp, funnel


def _archive_observation(rows, stamp, archive_dir, meta):
    """先保留原始观测，再写入演进台账。两步都完整才允许替换看板快照。"""
    from core import evolution, feedback_archive

    try:
        feedback_archive.import_legacy(archive_dir=archive_dir, data_dir=_snap.data_dir())
        archived = feedback_archive.save(rows, stamp, archive_dir=archive_dir)
    except (OSError, ValueError) as exc:
        meta.update(error=f"原始快照归档失败，未更新台账或替换看板：{exc}", count=0)
        return None
    try:
        if evolution.ingest_snapshot(rows, observed_at=stamp) == len(rows):
            return archived
        message = "演进观测未完整写入"
    except WorkflowCancelled:
        raise
    except Exception as exc:
        log.warning("演进记录：反馈观测保存失败（保留上次看板快照）", exc_info=True)
        message = f"演进观测保存失败：{exc}"
    meta.update(error=message + "，未替换上次快照", count=0)
    return None


def scrape(progress=None, stop_flag=None, result_meta=None):
    """从创作中心完整滚动抓取已发布回答，落盘到 data/published_answers_YYYY-MM-DD.json。

    返回归一化后的 rows（同 load）。progress(text, pct) 可选；stop_flag() 返回
    True 时中止。需要已登录的知乎会话（复用 browser_adapter 登录态）。
    """
    from core import feedback_archive

    meta = result_meta if isinstance(result_meta, dict) else {}
    archive_dir = _snap.data_dir() / "feedback_archive"

    prev_total, prev_eng = _previous_snapshot()
    feedback_archive.initialize(archive_dir=archive_dir)
    with creator_cards.session(_URL, progress, "打开创作中心内容管理页…") as b:
        raw_dedup, complete = creator_cards.collect(
            b, _EXTRACT_JS, "aid", progress, stop_flag, rounds=_MAX_SCROLL_ROUNDS,
            budget=_SCROLL_BUDGET_SECONDS, previous=prev_total)
        if raw_dedup is None:
            meta.update(error="stopped")
            return []
        if not complete:
            meta.update(error="滚动未达到稳定终点，未确认完整抓取")
            if progress:
                progress("滚动未达到稳定终点，已保留上次快照", None)
            return []
        # 保留原始指标供证据归档。显示时补的零不能作为抓取有效的证明。
        dedup = [_normalize_row(r) for r in raw_dedup]
        new_eng = _engagement(dedup)
        measured = any(v is not None for row in raw_dedup for v in metrics(row).values())
        broken = not measured or (prev_eng > 0 and new_eng < prev_eng * 0.2)
        if broken:
            log.warning(
                "抓取结果质量异常（新 %d 条 / 互动合计 %d，上次 %d），"
                "跳过落盘并保留上次快照",
                len(dedup), new_eng, prev_eng)
            if progress:
                progress("抓取到的互动数据异常（可能未登录/页面改版），已保留上次快照", None)
            meta.update(error="抓取结果质量异常，已保留上次快照")
            return []

        # 实时漏斗是附加观测：只写旁路文件，绝不修改 raw_dedup（原始快照
        # 归档/每日镜像/演进观测共用，任何提前改写都会污染原始证据）。
        stamp, funnel = _sync_analytics(b, stop_flag)
        if not stamp or (stop_flag and stop_flag()):
            meta.update(error="stopped")
            return []
        archived = _archive_observation(raw_dedup, stamp, archive_dir, meta)
        if archived is None:
            return []

        # 账号级关注单独记录，不用作品赞数反推，缺测也不置零。
        with _optional_observation("账号关注观测", logging.WARNING):
            from core.account_metrics import record_observation
            response = b.context.request.get(
                "https://www.zhihu.com/api/v4/me?include=follower_count", timeout=8000)
            if response.ok:
                profile = response.json()
                record_observation(profile.get("id"), profile.get("follower_count"),
                                   stamp, data_root=_snap.data_dir().parent)

    # 网络调用到此结束，写镜像和反馈时不再占用浏览器。
    path = _snap.data_dir() / f"published_answers_{stamp[:10]}.json"
    count = len(dedup)
    try:
        _snap.save_rows(path, raw_dedup)
        _invalidate_load_cache()
    except OSError as exc:
        meta.update(observed_at=stamp, count=count, error=f"演进观测已保存，但看板快照保存失败：{exc}")
        return []
    if progress:
        progress(f"已抓取 {count} 条，已保存", 100)
    log.info("已发布内容抓取完成：%d 条 → %s", count, path)
    with _optional_observation("反馈闭环"):
        from config.story import FEEDBACK_LOOP_ENABLE
        from core import feedback_loop
        if FEEDBACK_LOOP_ENABLE:
            enriched = []
            for row in raw_dedup:
                aid = str(row.get("aid") or "")
                enriched.append(dict(row, funnel=funnel[aid]) if aid in funnel else row)
            feedback_loop.attach_snapshot_rows(enriched, observed=stamp)
    meta.update(observed_at=stamp, source_file=str(path), count=count, error=None,
                archive_file=archived.get("path"), archive_sha256=archived.get("sha256"))
    return dedup


def refresh_feedback(progress=None, stop_flag=None, source="manual", refresh_key=""):
    """手动和自动刷新共用一个采集事务。只有完整快照可完成，不能重复结算同一节点。"""
    from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
    from core import evolution, release_windows
    from workflows import browser_tasks as tasks

    state = tasks._DASH_REFRESH
    node = None
    meta = {}
    terminal = {}

    def notify(text, pct=None):
        creator_cards.report_loading(state, text, pct)
        if progress:
            try:
                progress(text, pct)
            except Exception:
                log.debug("反馈刷新进度回调失败", exc_info=True)

    def result(status, message, *, count=0, receipt=None, need_login=False):
        receipt = receipt or {}
        return dict(ok=status == "done", status=status, count=count, message=message,
                    observed_at=receipt.get("observed_at"), source_file=receipt.get("source_file"),
                    node_id=(node or receipt).get("id"), need_login=need_login)

    def finish(status, message, *, count=0, receipt=None, need_login=False):
        response = result(status, message, count=count, receipt=receipt, need_login=need_login)
        try:
            saved = evolution.finish_refresh(
                node["id"], status=status, count=count, observed_at=response["observed_at"],
                source_file=response["source_file"],
                message="反馈刷新完成" if status == "done" else message)
            if saved is None:
                raise ValueError("刷新节点未保存")
        except Exception as exc:
            log.warning("反馈刷新节点收尾失败", exc_info=True)
            if status == "done":
                response.update(ok=False, status="error", message="刷新节点收尾失败")
                terminal.update(status="error", error=f"刷新节点保存失败：{exc}", need_login=False)
                return response
        if status == "done":
            tasks.clear_zhihu_login_stale()
            terminal.update(status=status, count=count, pct=100, progress=message, error="", need_login=False)
        else:
            terminal.update(status=status, error=message, need_login=need_login)
            if need_login:
                tasks.mark_zhihu_login_stale(message)
                terminal["progress"] = ""
        return response

    if not _FEEDBACK_REFRESH_LOCK.acquire(blocking=False):
        return result("busy", "反馈刷新正在进行")
    try:
        if stop_flag and stop_flag():
            return result("stopped", "反馈刷新已取消")
        if source == "automation" and refresh_key:
            existing = evolution.find_refresh(refresh_key, source="automation") or {}
            observed = release_windows.timestamp(existing.get("observed_at"))
            count = int(existing.get("count") or 0)
            if (observed and observed.date() == datetime.now(release_windows.ZH_TZ).date()
                    and count > 0 and existing.get("source_file")):
                terminal.update(status="done", count=count, pct=100, progress="今日反馈已采集，恢复完成记录",
                                error="", need_login=False)
                return result("done", "复用今日已完成的反馈刷新", count=count, receipt=existing)
        try:
            node = evolution.start_refresh(source, refresh_key)
        except Exception as exc:
            terminal.update(status="error", error=f"刷新节点启动失败：{exc}", need_login=False)
            return result("error", str(exc))

        state.update(status="running", progress="启动反馈刷新…", count=0, pct=None,
                     error="", need_login=False)
        try:
            rows = scrape(progress=notify, stop_flag=stop_flag, result_meta=meta)
        except WorkflowCancelled:
            return finish("stopped", "反馈刷新已取消")
        except ZhihuLoginRequired as exc:
            return finish("error", str(exc), need_login=True)
        except Exception as exc:
            return finish("error", str(exc))

        committed = rows and meta.get("observed_at") and meta.get("source_file") and not meta.get("error")
        if meta.get("error") == "stopped" or (not committed and stop_flag and stop_flag()):
            return finish("stopped", "反馈刷新已取消")
        if not committed:
            count = int(meta.get("count") or len(rows)) if meta.get("error") else len(rows)
            return finish("error", meta.get("error") or "刷新未产生完整快照", count=count, receipt=meta)
        return finish("done", f"反馈刷新完成，共 {len(rows)} 条", count=len(rows), receipt=meta)
    finally:
        # 若先把界面置为空闲，再释放采集锁，新的 HTTP 请求可能占席后只收到 busy。
        with tasks._ADMISSION_LOCK:
            _FEEDBACK_REFRESH_LOCK.release()
            if terminal:
                tasks.release_browser_task(state, updates=terminal)
