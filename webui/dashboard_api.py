"""已发布内容看板 API 路由。"""
import logging
import threading
from collections import Counter

from fastapi import APIRouter
from pydantic import BaseModel

from workflows.creator import snapshot_jobs
from workflows.browser_tasks import (
    _DASH_DEL, _DASH_OFFICIAL, _DASH_REFRESH, browser_busy, clear_zhihu_login_stale,
    mark_zhihu_login_stale, release_browser_task, try_acquire_browser_task,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/dashboard")

# 官方知乎数据同步是短任务，但仍需防止同一进程内并发触发两个浏览器。
_OFFICIAL_SYNC_LOCK = threading.Lock()


class _AidListSpec(BaseModel):
    aids: list[str]


def _summary_rows(rows):
    """正文只保存在本地，普通看板与待清理候选都只返回预览和统计。"""
    return [{k: v for k, v in row.items() if k != "content"} for row in rows]


@router.get("", response_model=dict)
def api_dashboard(q: str = "", start: str = "", end: str = "",
                  min_likes: int = 0, min_reads: int = 0,
                  min_comments: int = 0, min_collects: int = 0,
                  min_favors: int = 0, sort: str = "newest",
                  direction: str = "desc", genre: str = ""):
    """已发布内容看板：读最新快照 + 筛选/搜索/排序 + 汇总。"""
    from webui import dashboard_analytics
    from workflows.creator import published
    from core import evolution
    d = published.load()
    recent, span = dashboard_analytics.get_recent_work_deltas(days=7)
    genres = Counter()
    for row in d["rows"]:
        genres[row["genre"]] += 1
        delta = recent.get(str(row["aid"]))
        row["recent_reads_7d"] = delta["reads"] if delta is not None else None
        row["recent_likes_7d"] = delta["likes"] if delta is not None else None
        row["recent_span_days"] = span if delta is not None else None
    rows = published.filter_rows(
        d["rows"], q=q, start=start, end=end, genre=genre,
        min_likes=min_likes, min_reads=min_reads,
        min_comments=min_comments, min_collects=min_collects,
        min_favors=min_favors, sort=sort, direction=direction)
    rows = _summary_rows(rows)
    log.info("看板查询 q=%r start=%s end=%s min_likes=%d sort=%s → %d/%d 条",
             q, start, end, min_likes, sort, len(rows), d["total"])
    return {
        "rows": rows,
        "total": len(rows),
        "all_total": d["total"],
        "stats": published.summarize(rows),
        "genres": [{"name": name, "count": n} for name, n in genres.most_common()],
        "funnel_summary": published.summarize_funnel(rows),
        "recent_span_days": span or None,
        "generated_at": d["generated_at"],
        "source_file": d["source_file"],
        "refresh": _DASH_REFRESH,
        "feedback_refresh": evolution.refresh_status(),
    }


@router.get("/history")
def api_dashboard_history(window: str = "30d"):
    """按北京时间汇总本地历史观测，不触发抓取。"""
    from webui import dashboard_analytics
    return dashboard_analytics.get_history_report(window=window, include_empty_cards=True)


@router.post("/sync-official")
def api_dashboard_sync_official():
    """同步知乎官方创作中心日度分析数据。同步期间不占用既有刷新状态。"""
    from applications.zhihu_story.browser_adapter import LOGIN_EXPIRED_MSG, ZhihuLoginRequired
    from workflows.creator import zhihu_analytics

    busy = browser_busy()
    if busy:
        return {"ok": False, "status": "busy",
                "message": "「" + busy[0] + "」任务进行中，请稍后同步"}
    if not _OFFICIAL_SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "status": "busy", "message": "官方数据同步进行中，请稍后再试"}
    acquired = False
    try:
        acquired, reason = try_acquire_browser_task(_DASH_OFFICIAL)
        if not acquired:
            return {"ok": False, "status": "busy", "message": reason}
        try:
            result = zhihu_analytics.sync_official_analytics()
        except ZhihuLoginRequired:
            result = {"ok": False, "need_login": True, "message": LOGIN_EXPIRED_MSG}
        except Exception as exc:
            log.warning("官方统计同步未完成 (%s)", type(exc).__name__)
            return {"ok": False, "message": "官方数据同步失败，请稍后重试"}
        if result.get("need_login"):
            mark_zhihu_login_stale(result.get("message") or "请重新登录知乎")
        elif result.get("ok"):
            clear_zhihu_login_stale()
        return result
    finally:
        if acquired:
            release_browser_task(_DASH_OFFICIAL, status="idle")
        _OFFICIAL_SYNC_LOCK.release()


@router.post("/refresh")
def api_dashboard_refresh():
    """后台抓取创作中心最新已发布内容，落盘后前端可轮询状态。"""
    return snapshot_jobs.refresh_dashboard()


@router.get("/refresh/status")
def api_dashboard_refresh_status():
    """轮询刷新任务状态。"""
    return dict(_DASH_REFRESH)


@router.get("/feedback/status")
def api_dashboard_feedback_status():
    from core import evolution
    return evolution.refresh_status()


@router.get("/poor")
def api_dashboard_poor(before: str = "", max_likes: int = 5,
                       max_reads: int = 100, max_comments: int = 1,
                       max_collects: int = 0, max_favors: int = 0):
    """筛选「时间久远 + 数据不佳」的候选（只读，不删除）。"""
    from workflows.creator import published
    d = published.load()
    rows = published.poor_and_old(
        d["rows"], before=before, max_likes=max_likes, max_reads=max_reads,
        max_comments=max_comments, max_collects=max_collects,
        max_favors=max_favors)
    rows = _summary_rows(rows)
    log.info("看板筛选待清理候选 %d 条（全部 %d）", len(rows), d["total"])
    return {"rows": rows, "count": len(rows), "all_total": d["total"]}


@router.post("/prune")
def api_dashboard_prune(spec: _AidListSpec):
    """仅从看板本地快照移除指定 aid（可逆，可重抓恢复）。"""
    from workflows.creator import published
    removed = published.prune_aids(spec.aids)
    log.info("看板本地移除 %d 条", removed)
    return {"ok": True, "removed": removed}


@router.post("/delete-zhihu")
def api_dashboard_delete_zhihu(spec: _AidListSpec):
    """后台从知乎删除指定答案（★ 不可逆，前端必须显式确认后调用）。"""
    from workflows.creator import published
    return snapshot_jobs.delete(_DASH_DEL, spec.aids, published.delete_zhihu, published.prune_aids)


@router.get("/delete-zhihu/status")
def api_dashboard_delete_zhihu_status():
    return dict(_DASH_DEL)


def register_dashboard(app):
    """保留单独挂载路由的旧入口。"""
    app.include_router(router)
