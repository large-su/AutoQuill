# ============================================================
# webui/server.py — AutoQuill Web 控制台后端
#
# 本地单机控制台：启动/停止 workflow、实时日志（SSE）、
# 环节测试（选题/提取/生成）、历史故事查看、配置速览。
# 只监听 127.0.0.1（workflow 依赖本机桌面浏览器与登录态）。
#
# 入口：python main.py --web（main.py CLI 分发调用 run()）
#
# 结构：
#   TaskRunner 单例 —— 后台线程跑 workflow，stop/watchdog 中断
#   log_capture   —— root logger 捕获 + 里程碑解析
#   SSE /api/events —— 日志行 + 任务状态推给浏览器
# ============================================================

import builtins
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from webui import log_capture

log = logging.getLogger(__name__)

from core import paths

OUTPUT_DIR = Path(paths.data("output"))
INDEX_HTML = Path(__file__).resolve().parent / "static" / "index.html"
_STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()

HOST = "127.0.0.1"
from core.ports import WEB_PORT
PORT = WEB_PORT

# watchdog：日志超过 STALL 秒无进展或总时长超过 OVERALL 秒 → 判定卡死
# 240s 而非 180s：慢速页面/模型首 token 前等待窗口可能较长，留足余量
STALL_LIMIT = 240.0
OVERALL_LIMIT = 900.0
# 批量模式（Web 通道）单篇需 3-5 分钟，10 篇两两并行约 20-25 分钟；
# 若沿用 900s 一刀切总时长会被误杀（正常推进也会超时中断）。
OVERALL_LIMIT_BATCH = 3600.0

# run 线程最后一条日志的时间戳（CaptureHandler.emit 更新）
_last_log_ts = [0.0]

# 看板/草稿箱后台任务状态与浏览器互斥已迁移至 webui/browser_tasks.py


# ---------- LLM 通道可用性（任务前预检 / 切换 / 引导状态 / 测试连接共用） ----------

from .common import _llm_configured
from .api_library import router as library_router
from .api_runs import router as runs_router
from .api_settings import router as settings_router
from .api_setup import router as setup_router
from .api_feedback import router as feedback_router
from .evolution_api import router as evolution_router
from .automation_api import router as automation_router
from .launcher_api import router as launcher_router
from .relay_api import router as relay_router
from .run_manager import runner  # noqa: F401  (供存量扩展引用)


app = FastAPI(title="AutoQuill Web 控制台")

# 本地单机守卫：Host 白名单 + 同源 Origin 校验。
# 拦 DNS rebinding（攻击者域名解析到 127.0.0.1 后，浏览器带着攻击者
# Host 头直连本机端口）与跨站盲打；testserver 放行测试客户端。
_ALLOWED_HOSTS = {f"{HOST}:{PORT}", f"localhost:{PORT}", "testserver"}
_ALLOWED_ORIGINS = {f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"}


@app.middleware("http")
async def _guard_localhost_only(request, call_next):
    host = (request.headers.get("host") or "").lower()
    if host not in _ALLOWED_HOSTS:
        return JSONResponse({"detail": "非法 Host：仅允许本机访问"},
                            status_code=403)
    origin = request.headers.get("origin")
    if origin and origin not in _ALLOWED_ORIGINS:
        return JSONResponse({"detail": "非法 Origin：跨站请求被拒绝"},
                            status_code=403)
    return await call_next(request)


# ============================================================
# 页面与 API
# ============================================================

@app.get("/")
def index():
    if not INDEX_HTML.exists():
        raise HTTPException(404, "index.html 未找到")
    # 本地控制台：禁用静态缓存，避免浏览器加载旧版 HTML
    # （曾出现改了前端但 304 缓存旧版，日志历史不生效）
    return FileResponse(str(INDEX_HTML),
                        headers={"Cache-Control": "no-store"})


@app.get("/echarts.min.js")
def _echarts_js():
    """看板图表库（本地打包，离线可用）。"""
    p = Path(__file__).resolve().parent / "static" / "echarts.min.js"
    if not p.is_file():
        raise HTTPException(404, "echarts.min.js 未找到")
    return FileResponse(str(p), media_type="application/javascript")


@app.get("/favicon.ico")
def _favicon():
    p = Path(__file__).resolve().parent / "static" / "favicon.ico"
    if not p.is_file():
        raise HTTPException(404)
    return FileResponse(str(p), media_type="image/x-icon")


def _static_css():
    p = Path(__file__).resolve().parent / "static" / "style.css"
    if not p.is_file():
        raise HTTPException(404, "style.css 未找到")
    return FileResponse(str(p), media_type="text/css; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


def _static_app_js():
    p = Path(__file__).resolve().parent / "static" / "app.js"
    if not p.is_file():
        raise HTTPException(404, "app.js 未找到")
    return FileResponse(str(p), media_type="application/javascript",
                        headers={"Cache-Control": "no-store"})


# 为保持与历史路径一致（index.html 引用），注册 http 路径
app.get("/style.css")(_static_css)
app.get("/app.js")(_static_app_js)


@app.get("/evolution.js")
def _evolution_js():
    return FileResponse(str(Path(__file__).resolve().parent / "static" / "evolution.js"),
                        media_type="application/javascript",
                        headers={"Cache-Control": "no-store"})


@app.get("/evolution.css")
def _evolution_css():
    return FileResponse(str(Path(__file__).resolve().parent / "static" / "evolution.css"),
                        media_type="text/css; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


@app.get("/automation.js")
def _static_automation_js():
    """自动化模块前端（独立文件：时间轴渲染与调度交互，不挤进 app.js）。"""
    p = Path(__file__).resolve().parent / "static" / "automation.js"
    if not p.exists():
        raise HTTPException(404, "automation.js 未找到")
    return FileResponse(str(p), media_type="application/javascript")


@app.get("/relay.js")
def _static_relay_js():
    """人工接力前端单独加载，避免缓存旧接口契约。"""
    p = Path(__file__).resolve().parent / "static" / "relay.js"
    if not p.is_file():
        raise HTTPException(404, "relay.js 未找到")
    return FileResponse(str(p), media_type="application/javascript",
                        headers={"Cache-Control": "no-store"})


@app.get("/dashboard.css")
def _static_dashboard_css():
    """已发布内容看板样式（独立文件，禁用缓存）。"""
    p = Path(__file__).resolve().parent / "static" / "dashboard.css"
    if not p.is_file():
        raise HTTPException(404, "dashboard.css 未找到")
    return FileResponse(str(p), media_type="text/css; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


@app.get("/dashboard.js")
def _static_dashboard_js():
    """已发布内容看板与本地长期数据中心前端。"""
    p = Path(__file__).resolve().parent / "static" / "dashboard.js"
    if not p.is_file():
        raise HTTPException(404, "dashboard.js 未找到")
    return FileResponse(str(p), media_type="application/javascript",
                        headers={"Cache-Control": "no-store"})


@app.get("/v7/{asset_path:path}")
def _static_v7(asset_path: str):
    """V7 模块化静态资源，限定在 static/v7 目录内并禁用缓存。"""
    if (asset_path.startswith("/") or "\\" in asset_path or ":" in asset_path
            or ".." in asset_path.split("/")):
        raise HTTPException(404, "资源未找到")
    try:
        v7_root = _STATIC_DIR / "v7"
        target = (v7_root / asset_path).resolve()
        if not target.is_relative_to(v7_root) or not target.is_file():
            raise HTTPException(404, "资源未找到")
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(404, "资源未找到") from None
    media = {
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
    }.get(target.suffix.lower())
    return FileResponse(str(target), media_type=media,
                        headers={"Cache-Control": "no-store"})


# —— P0 拆分：业务路由按域装配（实现见各 api_*.py / run_manager.py）
from webui.dashboard_api import register_dashboard
from webui.drafts_api import register_drafts
from webui.update_api import router as update_router
app.include_router(settings_router)
app.include_router(setup_router)
app.include_router(library_router)
app.include_router(runs_router)
app.include_router(feedback_router)
app.include_router(evolution_router)
app.include_router(automation_router)
app.include_router(launcher_router)
app.include_router(relay_router)
app.include_router(update_router)

# —— 兼容门面：历史调用方(tests/外部脚本)习惯 webui.server.X 直接取用
from .api_library import *   # noqa: F401,F403
from .api_runs import *      # noqa: F401,F403
from .api_settings import *  # noqa: F401,F403
from .api_setup import *     # noqa: F401,F403
from .api_setup import _setup_version  # noqa: F401
from .run_manager import (   # noqa: F401
    _RunSpec, _TimedHandler, _profile_summary, _task_progress_log, TaskRunner,
)

def _register_snapshot_api():
    """挂载已发布内容看板与草稿箱素材的路由（保持 server 入口单一）。"""
    register_dashboard(app)
    register_drafts(app)


_register_snapshot_api()

def _start_cache_warmup():
    """后台静默预热重型读缓存，让首次点进数据中心/版本演进同样毫秒响应。

    延迟 0.8s 启动，避免与首屏 `/`、`/api/automation` 抢占磁盘与 CPU；
    仅在 `run()` 实际监听端口时调用，不影响 `TestClient` 单元测试。
    """
    def _worker():
        time.sleep(0.8)
        try:
            from webui import published, dashboard_analytics
            from core import feedback_archive, evolution
            published.load()
            dashboard_analytics.get_history_report("30d")
            feedback_archive.load()
            evolution.contract(
                horizon=30, metric="likes", attribution_basis="publication",
            )
        except Exception:          # noqa: BLE001 预热失败绝不影响主服务
            log.debug("后台缓存预热跳过", exc_info=True)

    threading.Thread(target=_worker, name="aq-cache-warmup", daemon=True).start()


def run(host=HOST, port=PORT):
    import uvicorn
    # 本地单机守卫按实际运行端口放行（否则改端口启动会全部 403）
    _ALLOWED_HOSTS.update({f"{host}:{port}", f"localhost:{port}"})
    _ALLOWED_ORIGINS.update({f"http://{host}:{port}", f"http://localhost:{port}"})
    # 重启 ≠ 停工：计划仍是「开启」时把自动化调度线程补回来（线程是
    # 进程内的，重启后不恢复的话界面显示「运行中」却什么都不执行）。
    # 放这里而不是 FastAPI startup 事件：测试用 TestClient 直接拿 app，
    # 不该被拉起后台调度线程。
    try:
        # 浏览器工厂由应用层注册；调度恢复可能立即执行到期任务，
        # 因此必须先完成注册，再让调度线程开始工作。
        import applications.zhihu_story.browser_adapter  # noqa: F401
        from automation.scheduler import get_scheduler
        get_scheduler().ensure_running()
    except Exception:          # noqa: BLE001 自动化起不来不能拖垮控制台
        log.exception("自动化调度恢复失败（不影响控制台启动）")
    if port and os.environ.get("AQ_DISABLE_WARMUP") != "1":
        _start_cache_warmup()
    print(f"\n  [AutoQuill] Web console: http://{host}:{port}")
    print(f"  Stop: Ctrl+C (interrupts running workflow first)\n")
    uvicorn.run(app, host=host, port=port, log_level="warning")
