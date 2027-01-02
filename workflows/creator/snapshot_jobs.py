"""看板与草稿箱共用浏览器准入、进度轮询和后台作业收尾。"""

import logging
import threading

from workflows import browser_tasks as tasks
from workflows.creator import creator_cards

log = logging.getLogger(__name__)


def _start(state, worker, **initial):
    """先占席再启动线程。任务返回终态字段，反馈采集另有事务，自己提交终态。"""
    acquired, reason = tasks.try_acquire_browser_task(state, initial_updates=initial)
    if not acquired:
        return {"ok": False, "status": "busy", "message": reason}

    def run():
        try:
            result = worker()
        except Exception as exc:
            from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
            need_login = isinstance(exc, ZhihuLoginRequired)
            if need_login:
                tasks.mark_zhihu_login_stale(str(exc))
            else:
                log.exception("创作中心后台任务失败")
            result = dict(status="error", error=str(exc), progress="", need_login=need_login)
        if result is not None:
            if result.get("status") == "done":
                tasks.clear_zhihu_login_stale()
            tasks.release_browser_task(state, updates=result)

    try:
        threading.Thread(target=run, daemon=True).start()
    except Exception as exc:
        tasks.release_browser_task(state, status="error", updates={"error": str(exc)})
        return {"ok": False, "status": "error", "message": str(exc)}
    return {"ok": True, "status": "started"}


def refresh_dashboard():
    def run():
        from workflows.creator import published
        # 自动任务和手动刷新共用一把采集锁，只有实际采集者可以结束轮询。
        published.refresh_feedback(source="manual", refresh_key="dashboard")

    return _start(tasks._DASH_REFRESH, run, progress="启动抓取…", count=0, pct=None)


def refresh_drafts():
    state = tasks._DRAFTS_REFRESH

    def run():
        from workflows.creator import drafts
        rows = drafts.scrape(progress=lambda text, pct: creator_cards.report_loading(state, text, pct))
        if not rows:
            return dict(status="error", error="未抓取到草稿（可能页面改版），已保留上次快照")
        return dict(status="done", count=len(rows), pct=100, progress=f"完成，共 {len(rows)} 个")

    return _start(state, run, progress="启动抓取…", count=0, pct=None)


def delete(state, ids, remove, prune):
    try:
        ids = creator_cards.identifiers(ids)
    except ValueError as exc:
        return {"ok": False, "status": "error", "message": str(exc)}

    def run():
        deleted = remove(ids, progress=lambda text, pct: state.update(progress=text))
        removed = prune(deleted) if deleted else 0
        log.info("已确认删除 %d/%d，本地同步剔除 %d", len(deleted), len(ids), removed)
        return dict(status="done", deleted=len(deleted), removed=removed)

    response = _start(state, run, progress="开始…", count=len(ids), deleted=0, removed=0)
    if response["ok"]:
        response["count"] = len(ids)
    return response
