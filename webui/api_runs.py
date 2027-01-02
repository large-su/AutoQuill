"""任务入口与日志订阅。"""

import asyncio
from collections import deque
import json

from fastapi import APIRouter, Request
from starlette.responses import StreamingResponse

from . import log_capture
from .common import _current_log_file, _require_zhihu_url
from workflows.runner import _RunSpec, runner

router = APIRouter()


def _sse(event, payload):
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/api/run")
def api_run(spec: _RunSpec):
    if spec.mode == "collect":
        _require_zhihu_url(spec.url)
    runner.start(spec)
    return {"ok": True}


@router.post("/api/stop")
def api_stop():
    return runner.stop()


@router.get("/api/status")
def api_status():
    return runner.status()


@router.get("/api/logs/latest")
def api_logs_latest(lines: int = 100):
    """当前进程日志文件路径 + 尾部最近 N 行（前端刷新后回放用）。

    SSE 只推实时日志；刷新页面后历史不可见，用户曾误以为
    "运行日志里没有记录"。此端点补上历史回放入口。
    """
    log_file = _current_log_file()
    if log_file is None or not log_file.exists():
        return {"path": None, "lines": []}
    n = max(1, min(int(lines), 500))
    try:
        with open(log_file, "r", encoding="utf-8",
                  errors="replace") as fh:
            tail = deque(fh, maxlen=n)
        return {"path": str(log_file), "lines": [l.rstrip("\r\n")
                                                 for l in tail]}
    except OSError:
        return {"path": str(log_file), "lines": []}


@router.get("/api/events")
def api_events(request: Request = None):
    """SSE 流：日志行 + 状态事件。断开自动清理。"""

    async def event_stream():
        q = log_capture.subscribe()
        last_state = None
        try:
            while True:
                if request is not None and await request.is_disconnected():
                    break
                if runner.state != last_state:
                    yield _sse("state", {"state": runner.state,
                                         "message": runner.message,
                                         "guide_needed": runner.guide_needed})
                    last_state = runner.state
                for line in log_capture.drain(q):
                    parsed = log_capture.parse_line(line)
                    if parsed:
                        ev, payload = parsed
                        payload["raw"] = line
                        yield _sse(ev, payload)
                await asyncio.sleep(0.3)
        finally:
            log_capture.unsubscribe(q)

    return StreamingResponse(event_stream(),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})
