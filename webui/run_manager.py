# ============================================================
# webui/run_manager.py — 任务编排域（TaskRunner 及其日志/规格）
# P0 拆分自 server.py；无路由，供 api_runs 与应用装配层使用。
# ============================================================

from fastapi import HTTPException
from pathlib import Path
from contextlib import contextmanager, nullcontext
import builtins
import json
import logging
import os
import threading
import time

from webui import log_capture

from pydantic import BaseModel
# run 线程最后一条日志时间戳（log_capture.emit 更新 / watchdog 消费）
_last_log_ts = [0.0]

# 卡死判定（从 server.py 迁入）：日志超过 STALL 秒无进展或总时长
# 超过 OVERALL 秒 → 判定卡死。240s 而非 180s：慢速页面/首 token
# 等待窗口可能较长，留足余量。
STALL_LIMIT = 240.0
OVERALL_LIMIT = 900.0
# 批量模式（Web 通道）单篇需 3-5 分钟，10 篇两两并行约 20-25 分钟；
# 若沿用 900s 一刀切总时长会被误杀（正常推进也会超时中断）。
OVERALL_LIMIT_BATCH = 3600.0

log = logging.getLogger(__name__)

def _llm_configured():
    """当前服务商/模型的 API Key 是否就绪（非空、非占位符、非掩码）。"""
    from config import LLM_MODEL_ID, LLM_PROVIDER, _load_provider_config
    try:
        key = (_load_provider_config(LLM_PROVIDER, LLM_MODEL_ID)
               .get("apiKey") or "").strip()
    except Exception:
        return False
    return bool(key) and key != "密" and not key.startswith("sk-your-")


def _require_llm_ready(detail="API Key 未配置或仍是占位符"):
    """API 通道硬校验：未就绪抛 400（切换通道 / 测试连接用）。"""
    if not _llm_configured():
        raise HTTPException(400, detail)
    return True


def _require_zhihu_url(url):
    """采集 URL 域名白名单：仅接受 https 的 zhihu.com 及其子域。"""
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "zhihu.com"
                                        or host.endswith(".zhihu.com")):
        raise HTTPException(400, "采集地址仅支持知乎域名"
                                "（https://*.zhihu.com/...）")



class _TimedHandler(logging.Handler):
    """记录日志时间戳的 capture handler（watchdog 卡死判定用）。"""

    def __init__(self):
        super().__init__(level=logging.INFO)
        self._inner = log_capture.CaptureHandler()
        self._inner.setFormatter(logging.Formatter(log_capture._FORMAT))

    def emit(self, record):
        _last_log_ts[0] = time.time()
        self._inner.emit(record)



class _RunSpec(BaseModel):
    mode: str  # select | extract | generate | single | clean | batch | profile | general_profile | collect
    gen_count: int = 5
    # batch=发布数量；clean/single=完整链路轮数（前端显式下发，UI 默认 1）
    publish_count: int = 3
    rounds: int = 1
    stock_limit: int = 0  # Only automatic writing has a draft inventory ceiling.
    author: str = ""   # profile 模式：要提炼文风的作者名（collect 模式作者名自动识别）
    url: str = ""      # collect 模式：作者回答列表页 URL
    count: int = 5     # collect 模式：本次最多新增篇数


class _RunTerminal(Exception):
    """Expected preflight failure whose terminal state is applied after cleanup."""

    def __init__(self, state, message, guide=None):
        super().__init__(message)
        self.state = state
        self.message = message
        self.guide = guide


class TaskRunner:
    """单任务后台运行器（同一时刻只允许一个任务）。

    state: idle → running → done/error/stopped/timeout
    """

    def __init__(self):
        # RLock：start() 持锁时内部 _set_state() 还会再拿同一把锁
        self._lock = threading.RLock()
        self._thread = None
        self._stop_flag = threading.Event()
        self.state = "idle"
        self.message = ""
        self.last_context = {}   # {title, answer, footer, url}
        self.last_story = {}     # {text, md_path, chars}
        self.progress = None     # {text, pct}：阶段进度（SSE 断连时前端轮询）
        self.guide_needed = None # 运行前检测失败："deepseek_login" / "api_key"（前端据此弹引导）
        self.no_retry = False    # True = 网页超时/限额/服务繁忙等，禁止自动化 20 分钟补位
        self._handler = None
        self._run_seq = 0
        self._active_control = None
        self._article_scope = None

    # ---------------- 状态 ----------------

    def status(self, *, run=None):
        with self._lock:
            if run is not None and run is not self._active_control:
                # A new task can start only after the previous worker exited.
                return dict(run["terminal"], worker_alive=False)
            return {
                "state": self.state,
                "message": self.message,
                "context": self.last_context,
                "story": self.last_story,
                "progress": self.progress,
                "guide_needed": self.guide_needed,
                "no_retry": self.no_retry,
                "worker_alive": bool(self._thread and self._thread.is_alive()),
            }

    def _set_state(self, state, message=""):
        with self._lock:
            self.state = state
            self.message = message

    # ---------------- 启动 ----------------

    def start(self, spec: _RunSpec, *, checkin_context=None, event=None):
        """Accept one run and return its handle for internal callers."""
        from core.llm_route import current_route
        from webui.browser_tasks import _ADMISSION_LOCK, busy_message
        from web_drivers.browser_pool import profile_in_use
        # 接力准入也会调用 status()。统一先取准入锁，再取运行器锁，直到线程启动。
        with _ADMISSION_LOCK, self._lock:
            if self._thread and self._thread.is_alive():
                raise HTTPException(409, "已有任务在运行")
            busy = busy_message()
            if busy:
                raise HTTPException(409, busy)
            if profile_in_use():
                raise HTTPException(409, "浏览器正被其它任务占用，请稍后再试")
            self._run_seq += 1
            import config
            frozen_route = current_route()
            control = {
                "id": self._run_seq,
                "route": frozen_route,
                "random_channel": config.RANDOM_WRITING_CHANNEL,
                "strategy": config.WRITING_STRATEGY,
                "event": (event or f"manual:{spec.mode}"),
                "stop": threading.Event(),
                "finished": threading.Event(),
                "watchdog_stop": threading.Event(),
                "timeout": None,
                "checkin_context": dict(checkin_context or {}),
            }
            self._active_control = control
            # Keep the attribute for existing integrations/tests, but every
            # run receives a fresh event so an old watchdog cannot poison it.
            self._stop_flag = control["stop"]
            self._thread = threading.Thread(
                target=self._run_task, args=(spec, control), daemon=True)
            self.guide_needed = None  # 每次运行重新检测，清除上次引导标记
            self.no_retry = False
            self.last_context = {}
            self.last_story = {}
            self.progress = None
            self._set_state("running", f"任务启动：{spec.mode}")
            self._thread.start()
            return control

    # ---------------- 中断 ----------------

    def stop(self, *, run=None):
        """请求中断：置标志，browser_adapter 的取消钩子在检查点抛异常。

        不直接关浏览器（Playwright sync API 线程亲和，跨线程 close
        会挂起）；浏览器操作自带超时（goto 20s / evaluate 哨兵），
        超时后到检查点即抛 WorkflowCancelled，任务线程干净退出，
        finally 里同线程 close 浏览器。
        """
        with self._lock:
            control = self._active_control
            if (run is not None and run is not control) or (control and "terminal" in control):
                return {"ok": True, "message": "本次任务已结束"}
            if not self._thread or not self._thread.is_alive():
                return {"ok": True, "message": "当前没有运行中的任务"}
            (control or {"stop": self._stop_flag})["stop"].set()
            self._set_state("stopping", "正在停止…")
        return {"ok": True, "message": "停止请求已发出（浏览器操作完成后中断）"}

    # ---------------- 任务体 ----------------

    @staticmethod
    def _preflight(active_route):
        from web_drivers.browser_pool import _check_cancel, WebVerificationRequired
        from config import WEB_DRIVER_NAME
        if active_route == "web":
            from web_drivers.capabilities import get_provider_settings
            selected = get_provider_settings(WEB_DRIVER_NAME)["selection"]
            log.info("本次网页模型：%s / %s / %s", WEB_DRIVER_NAME,
                     selected.get("model") or "网页当前模型",
                     selected.get("options") or {})
            from web_drivers import reset_driver, web_llm_logged_in
            from web_drivers.browser_pool import (
                WebLoginCheckError, WebRateLimited,
            )
            try:
                reset_driver(delete_session=False, only_if_owner=True)
            except TypeError:
                reset_driver(delete_session=False)
            _check_cancel()
            try:
                try:
                    logged_in = web_llm_logged_in(use_shared_browser=True)
                except TypeError:
                    logged_in = web_llm_logged_in()
            except WebVerificationRequired as exc:
                raise _RunTerminal("error", str(exc), guide="web_verification") from exc
            except WebRateLimited:
                raise
            except WebLoginCheckError as exc:
                _check_cancel()
                raise _RunTerminal(
                    "error", f"{WEB_DRIVER_NAME} 运行前检查暂不可用：{exc}。"
                    "可稍后重试检测，无需据此重新登录") from exc
            if not logged_in:
                raise _RunTerminal(
                    "error",
                    f"Web 通道预检未通过（无法确认已登录{WEB_DRIVER_NAME} 网页版）。"
                    "请点右上角「设置」→ 登录当前网页版模型后重新运行",
                    guide="deepseek_login")
        elif not _llm_configured():
            raise _RunTerminal(
                "error", "API 模式需要先配置 API Key：请点右上角「设置」→ 引导窗口填写 API Key，完成后重新运行",
                guide="api_key")


    @contextmanager
    def _random_article(self, control, event):
        """One independent root route per manuscript, including all revisions."""
        from core.llm_route import route_scope
        from core.writing_choice import draw, strategy_scope
        strategy, channel = draw(control["strategy"], "random")
        with route_scope(channel, event=event), strategy_scope(strategy):
            if channel == "web":
                control["used_web"] = True
            self._preflight(channel)
            log.info("本篇创作 %s / %s", strategy, channel)
            yield

    @staticmethod
    def _inventory_skip(limit):
        from applications.zhihu_story.browser_progress import read_raw
        from core.progress import parse_draft_count
        from workflows.zhihu import ZhihuWorkflow
        workflow = ZhihuWorkflow()
        browser = workflow._browser()
        workflow._require_login(browser)
        raw = read_raw(browser)
        count = parse_draft_count((raw or {}).get("drafts"))
        if count is None:
            return "未能核实草稿数量，本次暂缓创作"
        if count >= limit:
            return f"草稿箱已有 {count} 篇，达到库存上限 {limit} 篇，本次暂停创作"
        return ""

    def _run_task(self, spec: _RunSpec, control=None):
        """Run one task and expose its terminal state only after cleanup."""
        from core import checkin

        if control is None:  # direct unit-test / legacy caller compatibility
            control = {"id": None, "stop": self._stop_flag,
                       "finished": threading.Event(),
                       "watchdog_stop": threading.Event(), "timeout": None}
        from web_drivers.browser_pool import (WorkflowCancelled, WebLoginRequired,
                                              WebAccountRestricted,
                                              cancellation_scope, _check_cancel,
                                              generation_activity_scope, WebVerificationRequired)
        terminal = None
        _orig_input = builtins.input
        watchdog = None
        try:
            checkin.set_context(control.get("checkin_context"))
            # The scoped checker covers preflight as well as dispatch.  It is
            # thread-local, so scheduler/CLI browser work is never cancelled
            # by a completed web-console task.
            def _run_cancel_reason():
                return (f"任务超时：{control['timeout']}"
                        if control["timeout"] else control["stop"].is_set())

            def _observe_generation(driver_id, snapshot):
                # The browser thread publishes plain facts; the watchdog never
                # calls Playwright or creates a driver in its own thread.
                with self._lock:
                    generations = control.setdefault("generations", {})
                    if snapshot["state"] in ("completed", "failed"):
                        generations.pop(driver_id, None)
                    else:
                        generations[driver_id] = {
                            k: snapshot.get(k) for k in ("state", "at", "deadline", "progressed")}
                    control["last_generation_check"] = snapshot["at"]

            from core.llm_route import route_scope
            is_llm_mode = spec.mode in ("generate", "single", "clean", "batch",
                                        "profile", "general_profile")
            run_event = control.get("event") or f"manual:{spec.mode}"
            mixed = control.get("random_channel") and spec.mode in ("single", "batch", "generate")
            if mixed:
                self._article_scope = lambda: self._random_article(control, run_event)
            # Mixed runs freeze only inside each article. Never unfreeze a live route.
            scope = nullcontext() if mixed else route_scope(control.get("route"), event=run_event, record=is_llm_mode)
            with scope as active_route, cancellation_scope(_run_cancel_reason), generation_activity_scope(_observe_generation):
                control["route"] = active_route
                _check_cancel()
                # 防卡死：workflow 内部有阻塞 input()（zhihu.py:204 手动选题编号），
                # Web 运行一律给默认值
                builtins.input = lambda *a, **k: "1"
                if self._handler is not None:
                    log_capture.uninstall(self._handler)
                _last_log_ts[0] = time.time()
                self._handler = _TimedHandler()
                logging.getLogger().addHandler(self._handler)
                watchdog = threading.Thread(
                    target=self._watchdog, args=(spec, control), daemon=True)
                watchdog.start()

                if spec.mode == "single" and spec.stock_limit > 0:
                    reason = self._inventory_skip(spec.stock_limit)
                    if reason:
                        self.last_context = {"skipped": reason}
                        terminal = ("done", reason, None)
                        return
                # 闭环兜底：LLM 任务运行前检测当前冻结路由可用性。预检异常也
                # 必须经过 finally，以免状态显示结束但浏览器仍在清理。
                if spec.mode in ("generate", "single", "clean", "batch",
                                 "profile", "general_profile"):
                    if not mixed:
                        self._preflight(active_route)
                _check_cancel()
                with self._article_scope() if mixed and spec.mode == "generate" else nullcontext():
                    result = self._dispatch(spec)
                if not result:
                    _check_cancel()
                    raise RuntimeError(f"任务执行未成功：{spec.mode}")
                terminal = ("done", f"任务完成：{spec.mode}（成功）", None)
        except _RunTerminal as exc:
            terminal = (exc.state, exc.message, exc.guide)
        except WorkflowCancelled as exc:
            if control["timeout"]:
                with self._lock:
                    self.no_retry = True
                terminal = ("timeout", control["timeout"], None)
            elif self.state == "timeout":  # legacy direct callers/tests
                with self._lock:
                    self.no_retry = True
                terminal = ("timeout", self.message, None)
            else:
                terminal = ("stopped", f"已中断：{exc}", None)
        except WebAccountRestricted as exc:
            terminal = ("error", f"{exc}。任务已停止，未继续生成或发布",
                        "web_account_restricted")
        except WebVerificationRequired as exc:
            terminal = ("error", f"{exc}。请完成网页验证后重新运行", "web_verification")
        except WebLoginRequired as exc:
            terminal = (
                "error",
                f"{exc}。任务已停止，未继续生成或发布；请点右上角「设置」重新登录后再运行",
                "deepseek_login",
            )
        except BaseException as exc:
            from web_drivers.browser_pool import (
                WebGenerationTimeout,
                WebModelUnavailable,
                WebPromptNotConfirmed,
                WebRateLimited,
            )
            if isinstance(exc, WebRateLimited):
                terminal = ("error", f"{exc}。任务已自动暂停，未继续发送或重试", "web_rate_limited")
            elif isinstance(exc, WebPromptNotConfirmed):
                terminal = ("error", f"{exc}。任务已自动暂停，未重复发送", "web_prompt_unconfirmed")
            elif isinstance(exc, (WebModelUnavailable, WebGenerationTimeout)):
                with self._lock:
                    self.no_retry = True
                terminal = ("error", f"{exc}（已跳过自动补位）", None)
            elif control["timeout"]:
                with self._lock:
                    self.no_retry = True
                terminal = ("timeout", control["timeout"], None)
            elif control["stop"].is_set():
                terminal = ("stopped", f"已中断：{exc}", None)
            else:
                log.error("Web 任务异常：%s", exc, exc_info=True)
                terminal = ("error", str(exc), None)
        finally:
            checkin.clear_context()
            control["watchdog_stop"].set()
            builtins.input = _orig_input
            # 任务拥有的浏览器只能由任务线程清理；API 路由不触碰网页模型驱动，
            # Web 路由关页默认保留平台历史（零自动删会话），且只清理当前线程自有实例。
            self._article_scope = None
            if control.get("route") == "web" or control.get("used_web"):
                try:
                    from web_drivers import reset_driver
                    try:
                        reset_driver(delete_session=False, only_if_owner=True)
                    except TypeError:
                        reset_driver(delete_session=False)
                except Exception:
                    log.exception("任务会话清理失败")
            try:
                from web_drivers.browser_pool import close_shared_browser
                try:
                    close_shared_browser(only_if_owner=True)
                except TypeError:
                    close_shared_browser()
            except Exception:
                log.exception("任务浏览器清理失败")
            if terminal is None:
                terminal = ("error", "任务未产生终态", None)
            self._finish(*terminal, control=control)

    def _dispatch(self, spec: _RunSpec):
        from workflows.zhihu import ZhihuWorkflow
        from web_drivers.browser_pool import (
            WebInteractionError, WorkflowCancelled, _check_cancel,
        )

        wf = ZhihuWorkflow()
        mode = spec.mode

        if mode == "select":
            url = wf.select_topic()
            self.last_context = {"url": url or "", "title": "", "answer": "",
                                 "footer": {}}
            return bool(url)

        if mode == "extract":
            url = wf.select_topic()
            title, answer, footer, final_url = wf.extract_content()
            self.last_context = {
                "title": title, "answer": answer,
                "footer": footer or {}, "url": final_url or url or "",
            }
            # 采样注入预览（与 llm_api 采样分支同一函数）
            from core.story_text import sample_reference_sections
            self.last_context["sample_preview"] = \
                sample_reference_sections(answer) if answer else ""
            return bool(answer)

        if mode == "generate":
            url = wf.select_topic()
            title, answer, footer, final_url = wf.extract_content()
            self.last_context = {
                "title": title, "answer": answer,
                "footer": footer or {}, "url": final_url or url or "",
            }
            if wf._should_use_story_studio():
                story, _gen_ok = wf.generate_story_studio(title, answer)
            else:
                story, _gen_ok = wf.generate_story_with_retry(title, answer)
            if not story:
                raise RuntimeError("生成失败（模型无输出）")
            md_path = wf.save_story_file(story)
            self.last_story = {
                "text": story, "md_path": str(md_path),
                "chars": len(story),
            }
            return True

        if mode in ("single", "clean"):
            clean = mode == "clean"
            label = "纯净模式" if clean else "经典模式"
            run_round = wf.run_clean if clean else wf.run_single

            def on_extracted(title, answer, footer, url):
                from core.story_text import sample_reference_sections
                self.last_context = {
                    "title": title, "answer": answer,
                    "footer": footer or {}, "url": url or "",
                    "sample_preview": sample_reference_sections(answer) if answer else "",
                }

            def on_story(story, md_path, audit=None):
                self.last_story = {
                    "text": story, "md_path": str(md_path), "chars": len(story),
                }
                if clean:
                    self.last_story["audit"] = audit or {}
                    for line in _audit_log_lines(audit):
                        log.info("  " + line)
                else:
                    try:
                        from tools.ai_flavor_check import check_text
                        score = check_text(story)
                        self.last_story["ai_flavor"] = score[1] if score else None
                    except Exception:
                        self.last_story["ai_flavor"] = None

            rounds = max(1, int(spec.rounds or 1))
            success = 0
            last_error = None
            for rnd in range(1, rounds + 1):
                _check_cancel()
                if rounds > 1:
                    log.info("\n%s\n%s · 第 %d/%d 轮\n%s",
                             "=" * 50, label, rnd, rounds, "=" * 50)
                try:
                    with self._article_scope() if self._article_scope else nullcontext():
                        succeeded = run_round(on_extracted=on_extracted, on_story=on_story)
                    if succeeded:
                        success += 1
                    elif wf.last_failure_reason:
                        if (getattr(wf, "last_studio_meta", None) or {}).get("no_retry"):
                            with self._lock:
                                self.no_retry = True
                        last_error = RuntimeError(wf.last_failure_reason)
                except (WorkflowCancelled, WebInteractionError, _RunTerminal):
                    raise
                except Exception as exc:
                    last_error = exc
                    log.warning("%s第 %d/%d 轮失败：%s", label, rnd, rounds, exc)
                if rnd < rounds:
                    from core.llm_route import current_route
                    if not self._article_scope and current_route() == "web":
                        try:
                            from web_drivers import reset_driver
                            try:
                                reset_driver(delete_session=False, only_if_owner=True)
                            except TypeError:
                                reset_driver(delete_session=False)
                        except Exception:
                            pass
                    time.sleep(2)
            log.info("%s %d 轮完成：成功 %d/%d", label, rounds, success, rounds)
            if not success and last_error is not None:
                raise RuntimeError(f"{label}未完成：{last_error}") from last_error
            return success > 0

        if mode == "batch":
            if self._article_scope:
                wf._mixed_story_scope = self._article_scope
            published = wf.run_batch(
                spec.gen_count, publish_count=spec.publish_count)
            return bool(published)

        if mode == "profile":
            # 作者文风提炼：读采集库 → 统计 → LLM 剖析 → 存 data/authors/
            from applications.zhihu_story.author_profiler import (
                AUTHORS_DIR, profile_author)
            if not spec.author:
                raise HTTPException(400, "缺少作者名（须与采集库 author 字段一致）")
            profile = profile_author(
                spec.author, progress=_task_progress_log)
            if not profile:
                raise RuntimeError(
                    f"提炼失败：作者「{spec.author}」在采集库中可用故事不足 2 篇"
                    f"或 LLM 剖析未返回有效签名")
            # 提炼即选择：立刻切换为当前文风，下次生成立即生效
            from config import set_runtime_author_profile
            eff = set_runtime_author_profile(spec.author)
            path = os.path.join(AUTHORS_DIR, f"{spec.author}.json")
            self.last_context = {
                "profile": {"title": f"文风签名：{spec.author}",
                            "path": path,
                            "summary": _profile_summary(profile)},
            }
            log.info("文风「%s」已保存 → %s（当前注入文风：%s）",
                     spec.author, path, eff["author_profile"])
            for line in _profile_summary(profile).splitlines():
                log.info("  %s", line)
            return True

        if mode == "collect":
            # 作者故事采集：URL → 自动识别作者 → 滚动列表去重采集
            if not spec.url:
                raise HTTPException(400, "缺少作者回答列表页 URL"
                                        "（zhihu.com/people/{token}/answers）")
            if spec.count < 1 or spec.count > 500:
                raise HTTPException(400, "采集数量须在 1-500 之间")
            from applications.zhihu_story.collector import collect_author_stories
            from web_drivers.browser_pool import get_browser
            result = collect_author_stories(
                spec.url, count=spec.count, browser=get_browser())
            collected = result["collected"]
            author = result["author"]
            total = result.get("existing", 0) + len(collected)
            self.last_context = {
                "collect": {
                    "title": f"故事采集：{author}",
                    "summary": f"新增 {len(collected)} 篇"
                               f"（该作者库中共 {total} 篇；"
                               "重复/过短自动跳过）",
                },
            }
            log.info("采集结果：作者「%s」新增 %d 篇，该作者库中共 %d 篇",
                     author, len(collected), total)
            return bool(collected)

        if mode == "general_profile":
            # 通用写作风格提炼（跨作者顶层，存 _general.json）
            from applications.zhihu_story.author_profiler import (
                AUTHORS_DIR, GENERAL_PROFILE_FILE, profile_general)
            profile = profile_general(progress=_task_progress_log)
            if not profile:
                raise RuntimeError(
                    "通用风格提炼失败：采集库可用故事不足 3 篇"
                    "或 LLM 剖析未返回有效签名")
            from config import set_runtime_author_profile
            eff = set_runtime_author_profile("通用")
            path = os.path.join(AUTHORS_DIR, GENERAL_PROFILE_FILE)
            self.last_context = {
                "profile": {"title": "文风签名：通用（跨作者）",
                            "path": path,
                            "summary": _profile_summary(profile)},
            }
            log.info("通用文风已保存 → %s（当前注入文风：%s）",
                     path, eff["author_profile"])
            for line in _profile_summary(profile).splitlines():
                log.info("  %s", line)
            return True

        raise HTTPException(400, f"未知模式：{mode}")

    def _finish(self, state, message, guide=None, *, control):
        # 先清进度再改状态：SSE/轮询看到 state 时 progress 必已为空，
        # 前端不会用过期进度覆盖完成态
        with self._lock:
            self.progress = None  # 任务结束，进度清空
            if guide is not None:
                self.guide_needed = guide  # 运行前检测失败：前端弹引导
            self._set_state(state, message)
            control["terminal"] = self.status()
            control["finished"].set()
        log.info("任务结束：%s", message)

    # ---------------- watchdog ----------------

    def _watchdog(self, spec: _RunSpec, control=None):
        """Watch only the control object that created this watchdog thread."""
        if control is None:  # direct compatibility for targeted unit tests
            control = {"id": None, "stop": self._stop_flag,
                       "finished": threading.Event(),
                       "watchdog_stop": threading.Event(), "timeout": None}
        # 批量模式放宽总时长上限（避免正常推进被一刀切误杀）
        # 批量/多轮纯净模式：总时长上限放宽（每轮约 2-4 分钟，防误杀）
        multi_round = (spec.mode in ("clean", "single")
                        and int(spec.rounds or 1) > 1)
        overall = OVERALL_LIMIT_BATCH if (spec.mode == "batch" or multi_round) \
            else OVERALL_LIMIT
        deadline = time.time() + overall
        last_tick = time.time()
        # 文风提炼是一次性 LLM 剖析（非流式），调用期间无日志，
        # 单独放宽卡死阈值（剖析请求最长可达 10 分钟）
        stall = STALL_LIMIT * 3 if spec.mode in ("profile", "general_profile") \
            else STALL_LIMIT
        while True:
            if control["finished"].wait(15) or control["watchdog_stop"].is_set():
                return
            if control["stop"].is_set():
                return
            with self._lock:
                if (control.get("id") is not None
                        and self._active_control is not control):
                    return
            now = time.time()
            with self._lock:
                generations = list(control.get("generations", {}).values())
                checked_at = control.get("last_generation_check", 0)
            if any(now > sample["deadline"] for sample in generations):
                control["timeout"] = "网页模型超过本轮生成等待期限"
                control["stop"].set()
                return
            if any(now - sample["at"] > stall for sample in generations):
                control["timeout"] = "网页生成状态长时间未更新，浏览器可能已失去响应"
                control["stop"].set()
                return
            # Every generation has its own bounded deadline. Healthy browser
            # observations suspend the generic task wall-clock budget, allowing
            # valid thinking/retry turns without an unrelated 900s cutoff.
            if generations:
                deadline += max(0, now - last_tick)
            last_tick = now
            age = now - max(_last_log_ts[0], checked_at)
            if age > stall:
                log.warning("watchdog：日志 %.0fs 无进展，判定卡死并中断（非用户操作）",
                            age)
                control["timeout"] = f"日志 {age:.0f}s 无进展，已判定卡死"
                control["stop"].set()  # scoped cancel checker observes it
                return
            if now > deadline:
                log.warning("watchdog：总时长超 %.0fs（非用户操作），强制中断", overall)
                control["timeout"] = f"总时长超 {overall:.0f}s"
                control["stop"].set()
                return


def _task_progress_log(text, pct=None):
    """progress 回调 → 「任务进度」日志行（log_capture 解析成 progress
    事件推给前端；pct=None 表示不确定进度，前端显示动画+计时）。

    同时写入 runner.progress：SSE 断连（如任务由命令行/其他浏览器
    触发）时前端轮询 /api/status 也能拿到当前阶段进度。
    """
    line = f"任务进度：{text}" + (f" | {pct}%" if pct is not None else "")
    log.info(line)
    with runner._lock:
        runner.progress = {"text": text, "pct": pct}


def _profile_summary(profile):
    """把提炼出的技能签名渲染成可读摘要（前端展示用）。"""
    sig = profile.get("signature") or {}
    lines = [f"文风：{sig.get('style', '（未提炼）')}",
             f"基调：{sig.get('tone', '（未提炼）')}",
             f"句法节奏：{sig.get('sentence_rhythm', '（未提炼）')}"]
    for k, label in (("opening_patterns", "开头技法"),
                     ("narrative_techniques", "叙事技法"),
                     ("signature_phrases", "惯用句式"),
                     ("avoid", "回避清单")):
        items = sig.get(k) or []
        if items:
            lines.append(f"{label}（{len(items)} 条）：")
            lines += [f"  - {i}" for i in items[:6]]
    src = profile.get("source_stories") or []
    lines.append(f"样本：{len(src)} 篇"
                 f"（{profile.get('profiled_at', '')}）")
    return "\n".join(lines)


def _audit_log_lines(audit):
    """把纯净模式原创审核结果渲染成日志行（供 clean 模式回填展示）。"""
    audit = audit or {}
    lines = [f"原创审核：{audit.get('verdict', '未知')}",
             f"是否通过：{'是' if audit.get('passed') else '否'}"]
    if audit.get("originality") is not None:
        lines.append(f"LLM 原创度：{audit['originality']}/100")
    para = audit.get("paragraph") or {}
    if para.get("bucket_diff") is not None:
        lines.append(
            f"段落分布：长短差异度 {para['bucket_diff']:.0%} | "
            f"平均段长比 {para['avg_ratio']:.0%}")
    # 具体判定依据由 generate_clean_with_retry 统一打日志，这里不重复
    return lines

runner = TaskRunner()
