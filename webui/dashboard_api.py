"""已发布内容看板 API 路由（由 webui/server.py 的 register_dashboard 注册）。"""
import logging
import re
import threading
from collections import Counter

from pydantic import BaseModel

from webui.browser_tasks import (
    _DASH_DEL, _DASH_REFRESH, browser_busy, clear_zhihu_login_stale,
    mark_zhihu_login_stale,
)

log = logging.getLogger(__name__)

# 官方知乎数据同步是短任务，但仍需防止同一进程内并发触发两个浏览器。
_OFFICIAL_SYNC_LOCK = threading.Lock()


class _AidListSpec(BaseModel):
    aids: list[str]


def register_dashboard(app):
    @app.get("/api/dashboard")
    def api_dashboard(q: str = "", start: str = "", end: str = "",
                      min_likes: int = 0, min_reads: int = 0,
                      min_comments: int = 0, min_collects: int = 0,
                      min_favors: int = 0, sort: str = "newest",
                      direction: str = "desc", genre: str = ""):
        """已发布内容看板：读最新快照 + 筛选/搜索/排序 + 汇总。"""
        from webui import dashboard_analytics, published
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
        rows = [{k: v for k, v in r.items() if k != "content"} for r in rows]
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

    @app.get("/api/dashboard/history")
    def api_dashboard_history(window: str = "30d"):
        """按北京时间汇总本地历史观测，不触发抓取。"""
        from webui import dashboard_analytics
        return dashboard_analytics.get_history_report(window=window, include_empty_cards=True)

    @app.post("/api/dashboard/sync-official")
    def api_dashboard_sync_official():
        """同步知乎官方创作中心日度分析数据。同步期间不占用既有刷新状态。"""
        from applications.zhihu_story.browser_adapter import LOGIN_EXPIRED_MSG, ZhihuLoginRequired
        from webui import zhihu_analytics

        busy = browser_busy()
        if busy:
            return {"ok": False, "status": "busy",
                    "message": "「" + busy[0] + "」任务进行中，请稍后同步"}
        if not _OFFICIAL_SYNC_LOCK.acquire(blocking=False):
            return {"ok": False, "status": "busy", "message": "官方数据同步进行中，请稍后再试"}
        try:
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
            _OFFICIAL_SYNC_LOCK.release()

    @app.post("/api/dashboard/refresh")
    def api_dashboard_refresh():
        """后台抓取创作中心最新已发布内容，落盘后前端可轮询状态。"""
        busy = browser_busy()
        if busy:
            return {"ok": False, "status": "busy",
                    "message": "「" + busy[0] + "」任务进行中，请完成后再刷新看板"}
        _DASH_REFRESH.update(status="running", progress="启动抓取…",
                             count=0, pct=None, error="", need_login=False)
        log.info("看板刷新任务启动：从知乎创作中心抓取已发布内容")

        def _on_scrape_progress(text, pct):
            m = re.search(r"已加载 (\d+) 条", text or "")
            _DASH_REFRESH.update(
                progress=text or "",
                pct=pct,
                count=int(m.group(1)) if m else _DASH_REFRESH["count"])

        def _run():
            try:
                from webui import published
                result = published.refresh_feedback(
                    progress=_on_scrape_progress, source="manual",
                    refresh_key="dashboard")
                if result.get("status") == "busy":
                    # 另一个刷新已取得锁并拥有共享状态，不覆盖它的 running。
                    log.info("看板刷新已由另一个任务执行：%s", result.get("message"))
                elif result.get("need_login"):
                    _DASH_REFRESH.update(status="error", error=result.get("message") or "请重新登录",
                                         progress="", need_login=True)
                elif result.get("ok"):
                    log.info("看板刷新完成：%d 条", result.get("count") or 0)
                else:
                    _DASH_REFRESH.update(status="error", error=result.get("message") or "刷新未完成")
            except Exception as exc:  # noqa: BLE001
                log.exception("dashboard 刷新失败")
                _DASH_REFRESH.update(status="error", error=str(exc))

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "status": "started"}

    @app.get("/api/dashboard/refresh/status")
    def api_dashboard_refresh_status():
        """轮询刷新任务状态。"""
        return dict(_DASH_REFRESH)

    @app.get("/api/dashboard/feedback/status")
    def api_dashboard_feedback_status():
        from core import evolution
        return evolution.refresh_status()

    @app.get("/api/dashboard/poor")
    def api_dashboard_poor(before: str = "", max_likes: int = 5,
                           max_reads: int = 100, max_comments: int = 1,
                           max_collects: int = 0, max_favors: int = 0):
        """筛选「时间久远 + 数据不佳」的候选（只读，不删除）。"""
        from webui import published
        d = published.load()
        rows = published.poor_and_old(
            d["rows"], before=before, max_likes=max_likes, max_reads=max_reads,
            max_comments=max_comments, max_collects=max_collects,
            max_favors=max_favors)
        rows = [{k: v for k, v in r.items() if k != "content"} for r in rows]
        log.info("看板筛选待清理候选 %d 条（全部 %d）", len(rows), d["total"])
        return {"rows": rows, "count": len(rows), "all_total": d["total"]}

    @app.post("/api/dashboard/prune")
    def api_dashboard_prune(spec: _AidListSpec):
        """仅从看板本地快照移除指定 aid（可逆，可重抓恢复）。"""
        from webui import published
        removed = published.prune_aids(spec.aids)
        log.info("看板本地移除 %d 条", removed)
        return {"ok": True, "removed": removed}

    @app.post("/api/dashboard/delete-zhihu")
    def api_dashboard_delete_zhihu(spec: _AidListSpec):
        """后台从知乎删除指定答案（★ 不可逆，前端必须显式确认后调用）。"""
        busy = browser_busy()
        if busy:
            return {"ok": False, "status": "busy",
                    "message": "「" + busy[0] + "」任务进行中，请完成后再删除"}
        aids = list(spec.aids)
        log.info("看板删除任务启动：%d 条（%s）",
                 len(aids), ",".join(aids[:20]) + ("…" if len(aids) > 20 else ""))
        _DASH_DEL.update(status="running", progress="开始…", count=len(aids),
                         deleted=0, removed=0, error="", need_login=False)

        def _run():
            from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
            try:
                from webui import published
                deleted = published.delete_zhihu(
                    aids, progress=lambda t, p: _DASH_DEL.update(progress=t))
                # ★ 本地同步：知乎上删掉了，看板快照同步剔除（用户不必重抓整页）
                removed = published.prune_aids(deleted) if deleted else 0
                clear_zhihu_login_stale()
                _DASH_DEL.update(status="done", deleted=len(deleted),
                                 removed=removed)
                log.info("看板删除任务完成：%d/%d 条，本地同步剔除 %d 条",
                         len(deleted), len(aids), removed)
            except ZhihuLoginRequired as exc:
                mark_zhihu_login_stale(str(exc))
                _DASH_DEL.update(status="error", error=str(exc), need_login=True)
                log.warning("看板删除中止：知乎登录态已失效")
            except Exception as exc:  # noqa: BLE001
                log.exception("知乎删除任务失败")
                _DASH_DEL.update(status="error", error=str(exc))

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "status": "started", "count": len(aids)}

    @app.get("/api/dashboard/delete-zhihu/status")
    def api_dashboard_delete_zhihu_status():
        return dict(_DASH_DEL)
