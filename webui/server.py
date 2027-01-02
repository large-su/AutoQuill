"""本机控制台的唯一入口。只在 run() 中启动调度和缓存预热。"""

import logging
import os
from pathlib import Path
import threading
import time

import requests  # 兼容使用 webui.server.requests 的扩展
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from config import SettingsSaveError
from core.ports import WEB_PORT
from .api_library import OUTPUT_DIR
from .common import _llm_configured
from .api_setup import _setup_version
from workflows.runner import (
    RunRejected, TaskRunner, runner, _RunSpec, _profile_summary, _task_progress_log,
    STALL_LIMIT, OVERALL_LIMIT, OVERALL_LIMIT_BATCH,
)

log = logging.getLogger(__name__)
INDEX_HTML = Path(__file__).resolve().parent / "static" / "index.html"
_STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()

HOST = "127.0.0.1"
PORT = WEB_PORT

app = FastAPI(title="AutoQuill Web 控制台")

# 本地单机守卫：Host 白名单 + 同源 Origin 校验。
# 拦 DNS rebinding（攻击者域名解析到 127.0.0.1 后，浏览器带着攻击者
# Host 头直连本机端口）与跨站盲打；testserver 放行测试客户端。
_ALLOWED_HOSTS = {f"{HOST}:{PORT}", f"localhost:{PORT}", "testserver"}
_ALLOWED_ORIGINS = {f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"}


@app.exception_handler(RunRejected)
async def _run_rejected(request, exc):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(SettingsSaveError)
async def _settings_error(request, exc):
    return JSONResponse(status_code=503, content={"detail": str(exc)})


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

_NO_STORE = {"Cache-Control": "no-store"}
_ASSET_MEDIA = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}


@app.get("/")
def index():
    from core.version import VERSION
    if not INDEX_HTML.is_file():
        raise HTTPException(404, "index.html 未找到")
    html = INDEX_HTML.read_text(encoding="utf-8")
    return HTMLResponse(html.replace("{{major_version}}", VERSION.split(".")[0]), headers=_NO_STORE)


@app.get("/favicon.ico")
@app.get("/echarts.min.js")
@app.get("/style.css")
@app.get("/app.js")
@app.get("/evolution.js")
@app.get("/evolution.css")
@app.get("/automation.js")
@app.get("/relay.js")
@app.get("/dashboard.css")
@app.get("/dashboard.js")
def _static_asset(request: Request):
    """只开放明确登记的文件，旧入口继续可用。"""
    path = _STATIC_DIR / request.scope["route"].path.lstrip("/")
    if not path.is_file():
        raise HTTPException(404, f"{path.name} 未找到")
    headers = None if path.name in {"favicon.ico", "echarts.min.js"} else _NO_STORE
    return FileResponse(path, media_type=_ASSET_MEDIA[path.suffix], headers=headers)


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
    media = _ASSET_MEDIA.get(target.suffix.lower())
    if media == "application/javascript":
        media += "; charset=utf-8"
    return FileResponse(target, media_type=media, headers=_NO_STORE)


def _register_apis(app):
    """每个领域声明自己的路由，主服务统一装配。保留旧 server.api_* 调用。"""
    from . import (api_feedback, api_library, api_runs, api_settings, api_setup,
                   automation_api, dashboard_api, drafts_api, evolution_api,
                   launcher_api, relay_api, update_api, yanxuan_pool_api)

    for module in (api_settings, api_setup, api_library, api_runs, api_feedback, evolution_api,
                   automation_api, launcher_api, relay_api, update_api, dashboard_api, drafts_api,
                   yanxuan_pool_api):
        app.include_router(module.router)
    for module in (api_library, api_runs, api_settings, api_setup):
        for name, handler in vars(module).items():
            if name.startswith("api_") and callable(handler):
                globals()[name] = handler


_register_apis(app)


def _start_cache_warmup():
    """后台静默预热重型读缓存，让首次点进数据中心/版本演进同样毫秒响应。

    延迟 0.8s 启动，避免与首屏 `/`、`/api/automation` 抢占磁盘与 CPU；
    仅在 `run()` 实际监听端口时调用，不影响 `TestClient` 单元测试。
    """
    def _worker():
        time.sleep(0.8)
        try:
            from webui import dashboard_analytics
            from workflows.creator import published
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
    from .log_capture import capture
    with capture():
        _serve(host, port)


def _serve(host, port):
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
    print("  Stop: Ctrl+C (interrupts running workflow first)\n")
    uvicorn.run(app, host=host, port=port, log_level="warning")
