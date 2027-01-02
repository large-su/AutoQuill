"""草稿箱素材管理 API 路由。"""
import logging

from fastapi import APIRouter
from pydantic import BaseModel

from workflows.creator import snapshot_jobs
from workflows.browser_tasks import _DRAFTS_DEL, _DRAFTS_REFRESH

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/drafts")


class _DraftQidSpec(BaseModel):
    qids: list[str]


@router.get("")
def api_drafts(q: str = "", start: str = "", end: str = "",
               min_chars: int = 0, max_chars: int = 0,
               sort: str = "updated", direction: str = "desc"):
    """草稿箱：读最新快照 + 筛选/搜索/排序 + 汇总。"""
    from workflows.creator import drafts
    d = drafts.load()
    rows = drafts.filter_rows(d["rows"], q=q, start=start, end=end,
                              min_chars=min_chars, max_chars=max_chars,
                              sort=sort, direction=direction)
    log.info("草稿箱查询 q=%r start=%s end=%s 字数=%d-%d → %d/%d 个",
             q, start, end, min_chars, max_chars, len(rows), d["total"])
    return {
        "rows": rows,
        "total": len(rows),
        "all_total": d["total"],
        "stats": drafts.summarize(rows),
        "generated_at": d["generated_at"],
        "source_file": d["source_file"],
        "refresh": _DRAFTS_REFRESH,
    }


@router.post("/refresh")
def api_drafts_refresh():
    """后台抓取草稿箱，落盘后前端轮询状态。"""
    return snapshot_jobs.refresh_drafts()


@router.get("/refresh/status")
def api_drafts_refresh_status():
    return dict(_DRAFTS_REFRESH)


@router.post("/delete")
def api_drafts_delete(spec: _DraftQidSpec):
    """后台从知乎草稿箱删除指定草稿（不可逆，界面显式确认后调用）。"""
    from workflows.creator import drafts
    return snapshot_jobs.delete(_DRAFTS_DEL, spec.qids, drafts.delete_drafts, drafts.prune_qids)


@router.get("/delete/status")
def api_drafts_delete_status():
    return dict(_DRAFTS_DEL)


def register_drafts(app):
    """保留单独挂载路由的旧入口。"""
    app.include_router(router)
