"""创作工坊的盐选元数据蓄水接口。"""

from typing import Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from workflows.creator.yanxuan_scanner import PoolScanner, schedule_guard


def _schedule_guard():
    from automation.model import TASK_TYPES
    from automation.scheduler import get_scheduler

    return schedule_guard(get_scheduler().status(), TASK_TYPES)


router = APIRouter(prefix="/api/yanxuan-pool")
scanner = PoolScanner(guard=_schedule_guard)


class _ScanSpec(BaseModel):
    mode: Literal["light", "deep"] = "light"
    keywords: list[str] = Field(default_factory=list)
    ignore_schedule_warn: bool = False


@router.get("/summary")
def summary():
    return scanner.summary()


@router.get("/cards")
def cards(status: Literal["qualifying", "latest_new", "archived", "candidate_all",
                          "low_likes", "blocked", "all"] = "qualifying",
          year: Literal["all", "2027", "2026", "2025", "2024", "2023", "2022", "older", "unknown"] = "all",
          min_likes: int = 0, q: str = "",
          sort: Literal["composite", "likes", "newest", "recent_seen"] = "composite",
          page: int = Query(1, ge=1), page_size: int = Query(30, ge=10, le=100)):
    return scanner.list_cards(status=status, year=year, min_likes=min_likes, q=q,
                              sort=sort, page=page, page_size=page_size)


@router.post("/scan/start")
def start(spec: _ScanSpec):
    return scanner.start(spec.mode, spec.keywords, spec.ignore_schedule_warn)


@router.post("/scan/stop")
def stop():
    return scanner.stop()


@router.get("/scan/status")
def scan_status():
    return scanner.status()
