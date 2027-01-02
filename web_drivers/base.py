# ============================================================
# web_drivers/base.py — 网页版大模型驱动基类（DOM 语义化）
#
# 与知乎 browser_adapter 同一技术栈：Playwright 持久化会话 +
# DOM 指令，与物理鼠标/坐标/OCR 完全解绑。
#   - 复用 get_browser() 共享持久化 context（同一 data/browser_profile，
#     登录 cookie 共存；profile 锁不允许第二实例）
#   - driver 用 context.new_page() 开独立页面，不碰知乎流程的
#     browser.page；close_session() 关页
#   - 所有页面交互走 _safe_evaluate（Promise.race 自限时哨兵 +
#     取消检查点），失败返回 None 不阻塞流程
#
# 生命周期（workflows/base.py 的 _generate_web_short_form 依赖此不变）：
#   generate(prompt) → open_session → setup → input → send
#                    → wait_complete → read_result
# 并行调度（web_drivers/parallel.py）每任务用 new_chat 重置会话：
#   new_chat → setup → input → send → 轮询（非阻塞原语）→ read_result
# ============================================================

import copy
import logging
import time

log = logging.getLogger(__name__)

# 页面交互超时（毫秒）：与 browser_adapter 约定一致，所有 evaluate 有界
_EVAL_TIMEOUT = 15000

# ============================================================
# 回复正文的 markdown 逐块重建（DeepSeek / 豆包共用同一实现）
# ============================================================
# 站点把 markdown 渲染成 DOM（章节标题 ## **N** 变成 h2 元素），只读容器
# innerText 会把标题语法整体丢掉——故事正文里只剩一个裸的章节号，于是
# validate_story_format 的「章节 0 个」必扣 4 分：通道满分只剩 6/10，
# 任何一项再扣分（哪怕只差几十字）就直接判废稿，合规稿也被误杀。
# （2026-09-19 真实事故：DeepSeek 通道 5 轮里 4 篇完整稿就是这么丢的）
# 逐块遍历块级子元素：h1-h6 还原成 ## **N**，其余块按段落拼接（空行分隔，
# 与知乎编辑器分段一致）。豆包 2026-09-09 实测同一篇 3/10 → 10/10；
# DeepSeek 2026-09-19 接入同一实现。
# 用法（JS 片段，需放在使用它的 evaluate 函数体开头）：
#   toMarkdown(el) → 重建后的全文；失败时调用方回落 el.innerText。
MARKDOWN_REBUILD_JS = (
    "const NL = String.fromCharCode(10);"
    "const toMarkdown = el => {"
    "  const parts = [];"
    "  const walk = n => {"
    "    const tag = n.tagName;"
    "    if (/^H[1-6]$/.test(tag)) {"
    "      const t = (n.innerText || '').trim();"
    "      if (t) parts.push('#'.repeat(Number(tag[1])) + ' **' + t + '**');"
    "      return;"
    "    }"
    "    const kids = Array.from(n.children).filter(c =>"
    "        /^(DIV|P|H[1-6]|LI|BLOCKQUOTE|PRE)$/.test(c.tagName));"
    "    if (kids.length) { kids.forEach(walk); return; }"
    "    const t = (n.innerText || '').trim();"
    "    if (t) parts.push(t);"
    "  };"
    "  Array.from(el.children).forEach(walk);"
    "  return parts.join(NL + NL);"
    "};"
)


def page_polls(page, seconds=8, interval_ms=250):
    """浏览器轮询按时间截止，每次检查前响应取消，命中后不再额外等待。"""
    from web_drivers.browser_pool import _check_cancel
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _check_cancel()
        yield
        page.wait_for_timeout(interval_ms)


def dispatch_prompt(driver, prompt, *, reuse_session=False):
    """串行与并行共用一次发问。先登记归属，发送是否成功都尝试记下站点分配的 ID。"""
    if not reuse_session:
        driver.new_chat()
    driver.setup()
    if not reuse_session:
        driver.input(prompt)
    if hasattr(driver, "_mark_session_used"):
        driver._mark_session_used(prompt)
        driver._last_send_at = time.monotonic()
    try:
        if reuse_session:
            driver.continue_chat(prompt)
        else:
            driver.send()
        try:
            from core import route_metrics
            route_metrics.record_web_send(
                reused_session=reuse_session,
                provider=getattr(driver, "provider_name", None) or type(driver).__name__,
            )
        except Exception:
            pass
    finally:
        if hasattr(driver, "_refresh_session_id"):
            from web_drivers.browser_pool import session_cleanup
            with session_cleanup():
                driver._refresh_session_id()


class WebLLMDriver:
    """网页版大模型驱动基类：浏览器会话 + 有界页面交互。

    子类只需实现：setup()、input(prompt)、send()、_generation_probe()、
    read_result()；基类提供会话管理与 DOM 探测工具。
    """

    # Sites with a measurable reasoning stream can bound a frozen, empty reply.
    empty_reply_timeout = 0
    idle_reply_grace = 0  # Some sites reuse the idle Send button as their done indicator.

    def __init__(self, config):
        self.config = config or {}
        self._page = None
        self._browser = None
        # ---- 会话生命周期状态（2026-09 新增：单链路一会话 + 完成后删除）----
        self._session_owned = False   # 本任务是否尝试发送过 prompt（发送异常也保留归属）
        self._session_broken = False  # 页面/会话损坏 → 下次开新会话
        self._session_id = None       # 站点侧会话 ID（探测得到时记录，删除用）
        self._session_title = ""      # 首条 prompt 摘要（区分尚未获得 ID 的清理责任）
        self._pending_sessions = []   # 仅在显式开启自动清理时跟踪未完成目标
        self._deleting_pending = False
        self._last_send_at = 0.0      # 单页同会话温和节拍计时（防连续毫秒级连发）

    @staticmethod
    def _auto_delete_enabled():
        try:
            from config.story import WEB_AUTO_DELETE_SESSION
            return bool(WEB_AUTO_DELETE_SESSION)
        except Exception:
            return False

    @staticmethod
    def _auto_resend_enabled():
        try:
            from config.story import WEB_ALLOW_AUTOMATIC_RESEND
            return bool(WEB_ALLOW_AUTOMATIC_RESEND)
        except Exception:
            return False

    def _pace_before_send(self):
        """单页连续发送间保持温和间隔，避免高频连击触发平台限流。"""
        if not self._last_send_at:
            return
        try:
            from config.story import WEB_MIN_SEND_INTERVAL_SECONDS
            min_gap = float(WEB_MIN_SEND_INTERVAL_SECONDS or 0.0)
        except Exception:
            min_gap = 0.0
        if min_gap <= 0:
            return
        # 仅在配置了正常站点轮询间隔且页面可用时通过页面时钟温和等待（单测零拖慢）
        if not self.config.get("poll_interval") or self._page is None or self._page.is_closed():
            return
        elapsed = time.monotonic() - self._last_send_at
        wait_sec = min_gap - elapsed
        if wait_sec > 0.05:
            from web_drivers.browser_pool import _check_cancel
            _check_cancel()
            log.info("web_drivers: 发送节拍缓冲 %.1fs（降低连续访问频率）", wait_sec)
            try:
                self._page.wait_for_timeout(int(wait_sec * 1000))
            except Exception:
                pass

    def begin_new_story(self):
        """规范化单元原语：标记下一篇故事切新上下文，保留原会话历史、零远端删除。"""
        self._reset_session_state()

    # ---------------- 会话管理 ----------------

    def _get_browser(self):
        """共享持久化浏览器（知乎流程同实例，避免 profile 锁冲突）。

        每次任务结束后 webui/server.py 会 close_shared_browser() 关闭
        共享浏览器（context 置 None、全局引用清空）。本 driver 单例跨
        任务存活时缓存的旧引用已失效（context 为 None），必须重新获取，
        否则 .context.new_page() 报 'NoneType' has no attribute。
        """
        if (self._browser is None
                or getattr(self._browser, "context", None) is None):
            from web_drivers.browser_pool import get_browser
            self._browser = get_browser()
            self._page = None  # 旧页来自已关闭的 context，一并丢弃
        return self._browser

    def _page_instance(self):
        """惰性开独立页面（不碰知乎流程的 browser.page）。"""
        if self._page is None or self._page.is_closed():
            self._page = self._get_browser().context.new_page()
        return self._page

    def open_session(self):
        """每个站点只使用自己的 URL。网络异常可重试，账号和取消信号直接交给调用方。"""
        from web_drivers.browser_pool import _check_cancel, WebInteractionError, WorkflowCancelled
        url = self.config["url"]
        page = self._page_instance()
        for timeout in (20000, 35000):
            _check_cancel()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout)
                self._after_navigation(page)
                log.info("web_drivers: 已打开 %s", url)
                return self
            except (WebInteractionError, WorkflowCancelled):
                raise
            except Exception as exc:
                last_exc = exc
                log.warning("web_drivers: 打开 %s 失败（%ds 超时）：%s",
                            url, timeout // 1000, exc)
        raise RuntimeError(f"网页版 LLM 站点打开失败：{url}") from last_exc

    def _after_navigation(self, page):
        """部分站点在 DOMContentLoaded 后仍需等待账号和输入框。"""

    def close_session(self):
        """关闭本 driver 的独立页面（不关共享浏览器）。

        v6.6 去风控纪律：默认关页只释放本地浏览器标签，保留平台聊天历史、
        不自动发远端删除请求；仅当显式开启 WEB_AUTO_DELETE_SESSION 时才清理。
        """
        if self._auto_delete_enabled() and (self._session_owned or self._pending_sessions):
            self.delete_current_session()
            self._remember_current_session()
        if self._page is not None:
            try:
                self._page.close()
            except Exception:
                pass
            self._page = None
        self._reset_session_state()

    def new_chat(self):
        """重置当前页为全新对话（重新导航到站点 URL，丢弃历史上下文）。

        并行调度每派发一个任务前调用，防止多轮对话历史污染。
        默认实现 = open_session()；子类可覆盖以等待 SPA 渲染。
        替换前清理旧会话；失败的自有会话保留到任务结束重试。
        """
        self._prepare_new_session()
        return self.open_session()

    def continue_chat(self, prompt):
        """在同一会话中继续提问（不重置对话历史，问题连贯）。

        默认实现：直接写入输入框并发送（会话延续）。
        用于同一链路的连续 LLM 请求 / 同一生成任务的修正追问，
        让上下文连贯且不再新开页面。
        """
        self.input(prompt)
        self.send()

    # ---------------- 会话生命周期（单链路一会话 + 完成后删除） ----------------

    def _can_reuse_session(self):
        """当前是否存在本驱动创建且健康、可继续提问的会话。"""
        return (self._page is not None
                and not self._page.is_closed()
                and self._session_owned
                and not self._session_broken)

    def _mark_session_used(self, prompt):
        """在发送前登记归属，发送生效后读回抛错也能清理。"""
        if not self._session_owned:
            self._session_owned = True
            self._session_title = (str(prompt) or "").strip()[:24]

    def _refresh_session_id(self):
        """发送可能已生效但抛错/取消时，也尽力记录服务器分配的 ID。"""
        if self._session_owned and not self._session_id:
            try:
                self._session_id = self._detect_session_id()
            except Exception:
                pass

    def _remember_current_session(self):
        if self._session_owned:
            session = (self._session_id, self._session_title)
            if session not in self._pending_sessions:
                self._pending_sessions.append(session)

    def _prepare_new_session(self):
        if self._auto_delete_enabled() and (self._session_owned or self._pending_sessions):
            self.delete_current_session()
            self._remember_current_session()
        self._reset_session_state()

    def _adopt_pending_sessions(self, previous):
        """同站点换驱动时，把已关闭旧页的清理责任交给仍有登录态的新页。"""
        if type(previous) is type(self):
            for session in previous._pending_sessions:
                if session not in self._pending_sessions:
                    self._pending_sessions.append(session)

    def _mark_session_broken(self):
        """标记当前会话损坏：下次 generate 自动新开会话（除非坏才开新）。"""
        if not self._session_broken:
            log.warning("web_drivers: 当前会话标记为损坏，"
                        "下次提问将新开会话")
        self._session_broken = True

    def _reset_session_state(self):
        self._session_owned = False
        self._session_broken = False
        self._session_id = None
        self._session_title = ""

    def _detect_session_id(self):
        """探测站点侧当前会话 ID（子类覆写；默认无）。"""
        return None

    def delete_current_session(self):
        """删除本驱动本次「创建/使用过」的网页版会话（完成后清理）。

        只删除 _session_owned 的会话——绝不触碰用户网页里已有的其他
        会话。删除失败只记日志不抛异常（不影响任务结果）。
        返回是否删除成功（尽力而为）。
        """
        from web_drivers.browser_pool import session_cleanup
        if not self._session_owned and not self._pending_sessions:
            log.info("web_drivers: 无可删除会话（本驱动本次未使用网页会话）")
            return False
        if self._page is None or self._page.is_closed():
            log.info("web_drivers: 页面已关闭，跳过会话删除")
            return False
        with session_cleanup():
            self._refresh_session_id()
            current = (self._session_owned, self._session_broken,
                       self._session_id, self._session_title)
            targets = list(self._pending_sessions)
            if current[0] and current[2:] not in targets:
                targets.append(current[2:])
            failed = []
            for sid, title in targets:
                self._session_id, self._session_title = sid, title
                self._deleting_pending = not current[0] or (sid, title) != current[2:]
                try:
                    deleted = bool(self._delete_current_session_impl())
                except Exception as exc:
                    deleted = False
                    log.warning("web_drivers: 删除会话异常（不阻断）：%s", exc)
                if deleted:
                    log.info("web_drivers: 已删除本任务网页会话（id=%s）", sid)
                else:
                    failed.append((sid, title))
                    log.warning("web_drivers: 本任务会话删除未确认（id=%s），"
                                "保留清理责任并在退出前重试", sid)
            self._deleting_pending = False
            self._session_owned, self._session_broken, self._session_id, self._session_title = current
            self._pending_sessions = [s for s in failed if not current[0] or s != current[2:]]
            if current[0] and current[2:] not in failed:
                self._reset_session_state()
            return not failed

    def _delete_current_session_impl(self):
        """站点内删除实现（子类覆写）；完成返回 True。"""
        return False

    def _after_wait_before_read(self):
        """wait_complete 之后、read_result 之前的站点钩子（默认无操作）。

        供站点驱动在读取前做补救：如豆包把故事放到卡片/文档交付界面时，
        在同一会话内补问一句让模型把全文直接输出到对话，再等它完成。
        """
        return None

    # ---------------- generation observation ----------------

    def reset_generation_poll(self):
        """Forget the previous response sample before a newly sent prompt.

        ``poll_generation`` is deliberately a small, site-neutral seam used by
        both the blocking driver path and the parallel scheduler.  Concrete
        drivers provide DOM facts; this method owns only the transition from
        those facts to a stable public state.
        """
        self._generation_poll = {
            "started_at": time.time(), "previous": "", "previous_thinking": 0, "stable": 0,
            "stop_seen": False, "response_seen": False,
        }
        self._last_generation_status = None
        self._completed = False

    def active_generation_status(self):
        """Return the latest sampled generation state for a watchdog.

        This is intentionally read-only and does not touch Playwright.  A
        watchdog can distinguish a live browser poll from real model progress
        by inspecting ``progressed`` and the text/thinking sizes.
        """
        status = getattr(self, "_last_generation_status", None)
        return dict(status) if status else None

    def _generation_probe(self):
        """统一返回当前轮次的正文、思考字符数、生成中和完成标记。"""
        raise NotImplementedError

    def _generation_completed(self, facts, tracker):
        """Site-independent minimum completion proof.

        A reply must be non-empty and the site must either expose an explicit
        completed marker or have shown its generation control and then become
        idle.  Text stability alone is deliberately not proof: a long reply
        can pause between streamed chunks.
        """
        return bool(facts["text"]) and not facts["generating"] and (
            facts["done"] or tracker["stop_seen"])

    def discover_capabilities(self):
        """Read the provider's model menu on this already-open page."""
        from web_drivers.site_options import discover_options
        return discover_options(self.provider_name, self._page_instance())

    def apply_preferences(self):
        """Apply and confirm this provider's explicitly saved model/options."""
        from web_drivers.capabilities import apply_selection
        actual = apply_selection(self)
        self.observed_model_selection = copy.deepcopy(actual)
        return actual

    def poll_generation(self, max_wait=None):
        """Sample the current reply without blocking.

        Returns a provider-independent snapshot with states ``waiting``,
        ``thinking``, ``generating``, ``completed`` or ``failed``.  A stable
        reply alone never completes a turn while a site still reports active
        generation.  This makes progress observable without treating a timer
        heartbeat as proof that the model is advancing.
        """
        if not hasattr(self, "_generation_poll"):
            self.reset_generation_poll()
        tracker = self._generation_poll
        now = time.time()
        limit = float(max_wait or self.config.get("max_wait", 600))
        facts = self._generation_probe() or {}
        text = facts.get("text") or ""
        thinking = int(facts.get("thinking_chars") or 0)
        active = bool(facts.get("generating"))
        done = bool(facts.get("done"))
        tracker["stop_seen"] = tracker["stop_seen"] or active
        tracker["response_seen"] = (
            tracker.get("response_seen", False)
            or bool(text or thinking or active or (done and not self.idle_reply_grace))
        )
        progressed = (text != tracker["previous"]
                      or thinking != tracker["previous_thinking"])
        if progressed:
            tracker["previous"] = text
            tracker["previous_thinking"] = thinking
            tracker["stable"] = 0
        else:
            tracker["stable"] += 1
        idle_after_thought = False
        if self.empty_reply_timeout:
            # A re-render may briefly hide the reasoning and then restore it.
            # Only a new high-water mark buys more time. Once any reply body
            # has appeared, a transient empty page is not a pre-draft stall.
            if thinking > tracker.get("peak_thinking", 0):
                tracker["peak_thinking"] = thinking
                tracker["last_thought_at"] = now
            if text:
                tracker["body_seen"] = True
            idle_after_thought = bool(self.idle_reply_grace and done and not active
                                      and "last_thought_at" in tracker and not tracker.get("body_seen"))
            if not idle_after_thought or progressed:
                tracker.pop("idle_since", None)
            if idle_after_thought:
                tracker.setdefault("idle_since", now)
        facts.update(text=text, thinking_chars=thinking, generating=active, done=done)
        completed = self._generation_completed(facts, tracker)
        elapsed = now - tracker["started_at"]
        first_limit_raw = self.config.get("first_response_timeout")
        if first_limit_raw is None:
            first_limit = 75.0 if (limit >= 120 and float(self.config.get("poll_interval") or 0) > 0) else 0.0
        else:
            first_limit = float(first_limit_raw or 0.0)
        no_first_response = not tracker["response_seen"] and 0 < first_limit <= elapsed
        timeout_kind = None
        if completed:
            state = "completed"
        elif no_first_response:
            state = "failed"
            timeout_kind = "no_first_response"
        elif elapsed >= limit:
            state = "failed"
            timeout_kind = "deadline"
        elif idle_after_thought and now - tracker["idle_since"] >= self.idle_reply_grace:
            state = "failed"
            timeout_kind = "stalled"
        elif (self.empty_reply_timeout and not tracker.get("body_seen") and "last_thought_at" in tracker
              and now - tracker["last_thought_at"] >= self.empty_reply_timeout):
            state = "failed"
            timeout_kind = "stalled"
        elif text:
            state = "generating"
        elif idle_after_thought:
            state = "waiting"
        elif thinking or active:
            state = "thinking"
        else:
            state = "waiting"
        err_msg = None
        if state == "failed":
            if timeout_kind == "no_first_response":
                err_msg = (
                    f"{getattr(self, 'provider_name', type(self).__name__)} "
                    f"发送后 {int(elapsed)}s 内无响应（正文 0 字、思考 0 字符），已提前停止等待"
                )
            elif timeout_kind == "stalled" and idle_after_thought:
                err_msg = (f"{self.provider_name} 已停止输出，思考 {tracker['peak_thinking']} 字符，"
                           "仍无正文，未采用空回复")
            elif timeout_kind == "stalled":
                err_msg = (f"{self.provider_name} 连续 {self.empty_reply_timeout} 秒"
                           f"无正文，思考停在 {tracker['peak_thinking']} 字符，已停止等待")
            else:
                err_msg = f"生成超时（{int(limit)}s）"
        snapshot = {
                "state": state, "text": text, "thinking_chars": thinking,
                "error": err_msg, "timeout_kind": timeout_kind,
                "progressed": progressed, "at": now,
                "elapsed": elapsed}
        from web_drivers.browser_pool import publish_generation_activity
        snapshot["driver_id"] = id(self)
        snapshot["deadline"] = tracker["started_at"] + limit
        self._completed = state == "completed"
        self._last_generation_status = dict(snapshot)
        last_beat = tracker.get("last_beat", 0)
        if progressed or state in ("completed", "failed") or now - last_beat >= 10:
            if text and progressed:
                log.info("故事生成中… 已生成 %d 字", len(text))
            elif thinking and progressed:
                log.info("模型思考中… 已思考 %d 字符", thinking)
            else:
                labels = {"waiting": "等待响应", "thinking": "思考中", "generating": "生成中",
                          "completed": "生成完成", "failed": "生成失败"}
                log.info("%s：%s，已用时 %.0fs，正文 %d 字，思考 %d 字符",
                         getattr(self, "provider_name", type(self).__name__),
                         labels[state], snapshot["elapsed"], len(text), thinking)
            tracker["last_beat"] = now
        publish_generation_activity(id(self), snapshot)
        return snapshot

    def wait_complete(self, max_wait=None):
        """Blocking facade over the same public generation observer.

        Drivers no longer maintain a second, subtly different completion loop.
        ``poll_generation`` remains non-blocking for parallel callers.
        """
        from web_drivers.browser_pool import _check_cancel
        self.reset_generation_poll()
        interval = float(self.config.get("poll_interval", 2))
        completed = False
        try:
            while True:
                _check_cancel()
                snapshot = self.poll_generation(max_wait=max_wait)
                state = snapshot["state"]
                if state == "completed":
                    completed = True
                    return True
                if state == "failed":
                    return False
                self._page_instance().wait_for_timeout(int(interval * 1000))
        finally:
            # Terminal/cancelled waits must never leave stale "healthy"
            # progress in a later task's watchdog view.
            from web_drivers.browser_pool import publish_generation_activity
            last = self.active_generation_status() or {}
            if not completed and last.get("state") not in {"failed"}:
                last = dict(last, state="failed", error="生成等待已中止", at=time.time(),
                            driver_id=id(self))
            publish_generation_activity(id(self), last)

    # ---------------- 有界页面交互 ----------------

    def _safe_evaluate(self, js, *args, timeout=_EVAL_TIMEOUT):
        """执行页面 JS，失败返回 None；JS 内部带自限时哨兵。

        有界页面交互（实现下沉 web_drivers/browser_pool.safe_evaluate）。"""
        from web_drivers.browser_pool import safe_evaluate
        return safe_evaluate(self._page_instance(), js, *args,
                             timeout=timeout)

    def _probe_selectors(self, candidates, attr="innerText"):
        """从候选 selector 列表返回首个命中元素（含其指定属性）。

        返回 (selector, value)；全部未命中返回 (None, None)。
        供子类定位输入框/发送按钮/回复容器——前端改版时扩展
        候选列表即可，避免硬编码单一 selector。"""
        if not candidates:
            return None, None
        js = (
            "async function() {"
            "  for (const s of arguments[0]) {"
            "    const el = document.querySelector(s);"
            "    if (el) return {sel: s, val: el.%s};"
            "  }"
            "  return {sel: null, val: null};"
            "}" % attr
        )
        try:
            r = self._safe_evaluate(js, list(candidates)) or {}
            return r.get("sel"), r.get("val")
        except Exception:
            return None, None

    # ---------------- 失败降级 ----------------

    def _dump_page_state(self, hint):
        """页面状态 dump（URL/标题/可见文本片段），供前端改版时人工介入。"""
        from web_drivers.browser_pool import WorkflowCancelled
        page = self._page_instance()
        state = {}
        try:
            state["url"] = page.url
        except Exception:
            pass
        try:
            state["title"] = page.title()
        except Exception:
            pass
        try:
            state["body_text"] = (self._safe_evaluate(
                "() => document.body.innerText.slice(0, 200)") or "")[:200]
        except WorkflowCancelled:
            raise
        except Exception:
            pass
        log.error("web_drivers: %s。页面状态：url=%s title=%s body=%s",
                  hint, state.get("url"), state.get("title"),
                  state.get("body_text", "")[:80])
        self._mark_session_broken()
        # 站点名/驱动模块按当前驱动动态给出（豆包/DeepSeek 共用本兜底，
        # 写死 DeepSeek 会把豆包故障指向错误文件）
        provider_name = getattr(self, "provider_name", None)
        if not provider_name:
            from config import WEB_DRIVER_NAME
            provider_name = WEB_DRIVER_NAME
        from web_drivers import _DRIVER_REGISTRY
        module_path = _DRIVER_REGISTRY.get(provider_name, ("", ""))[0]
        raise RuntimeError(
            f"{hint}。{provider_name} 前端可能改版，上方日志中的页面状态"
            f"可协助修复 {module_path or 'web_drivers/*'}.py 选择器")

    # ---------------- 生命周期（子类实现） ----------------

    def setup(self):
        raise NotImplementedError

    def input(self, prompt):
        raise NotImplementedError

    def send(self):
        raise NotImplementedError

    def read_result(self):
        raise NotImplementedError

    def generate(self, prompt, reuse_session=True):
        """Generate a complete answer.

        v6.6 去风控纪律：默认禁止响应中断后的隐式自动重发（WEB_ALLOW_AUTOMATIC_RESEND=False），
        由上层预算明确决定是否需要操作。
        """
        from core.task_context import WebGenerationTimeout, WebReplyStalled
        from web_drivers.account_status import remember_reply
        from web_drivers.browser_pool import WebResponseInterrupted
        name = getattr(self, "provider_name", "")
        max_attempts = 2 if self._auto_resend_enabled() else 1
        for attempt in range(max_attempts):
            try:
                reply = self._generate_once(prompt, reuse_session=reuse_session)
                if reply:
                    remember_reply(name, "ok")
                return reply
            except WebReplyStalled:
                remember_reply(name, "empty")
                raise
            except WebGenerationTimeout:
                timed_out = self.active_generation_status() or {}
                no_response = timed_out.get("timeout_kind") == "no_first_response"
                remember_reply(name, "no_first_response" if no_response else "timeout")
                raise
            except WebResponseInterrupted:
                self._mark_session_broken()
                if attempt + 1 >= max_attempts:
                    remember_reply(name, "interrupted")
                    raise
                log.warning("%s 本轮响应中断，保留诊断内容并在原模型重试一次",
                            getattr(self, 'provider_name', type(self).__name__))

    def _log_sanitized_timeout_diagnostics(self, last_snapshot=None):
        """Emit a redacted structured diagnostic summary on generation timeout."""
        snap = last_snapshot or {}
        log.warning(
            "web_drivers: 生成未完成诊断（脱敏）：provider=%s timeout_kind=%s elapsed=%.0fs text_len=%d thinking=%d",
            getattr(self, "provider_name", type(self).__name__),
            snap.get("timeout_kind") or "unknown",
            float(snap.get("elapsed") or 0.0),
            len(snap.get("text") or ""),
            int(snap.get("thinking_chars") or 0),
        )

    def _generate_once(self, prompt, reuse_session=True):
        """完整生成流程（生命周期固定，子类复用）。

        reuse_session=True（默认）：若已有本驱动创建的健康会话，在
        同一会话内继续提问（不重新导航、不新开会话、上下文连贯）——
        单次完整链路从始至终只开一个聊天会话；仅在会话损坏时新开。
        reuse_session=False：总是新开会话（仅在切新故事时使用，不删旧会话）。
        生成超时时标记会话损坏，下次自动新开。
        """
        self._pace_before_send()
        reused = bool(reuse_session and self._can_reuse_session())
        if reused:
            log.info("web_drivers: 复用当前会话继续提问（单链路一会话）")
        elif self._session_broken:
            log.info("web_drivers: 上一会话已损坏，新开会话")
        dispatch_prompt(self, prompt, reuse_session=reused)
        try:
            completed = self.wait_complete(max_wait=self.config.get("max_wait"))
            if not completed:
                from core.task_context import WebGenerationTimeout, WebReplyStalled
                last = self.active_generation_status() or {}
                self._log_sanitized_timeout_diagnostics(last)
                self._mark_session_broken()
                error = WebReplyStalled if last.get("timeout_kind") == "stalled" else WebGenerationTimeout
                raise error(
                    last.get("error") or "网页模型生成未在期限内完成，未采用部分回复"
                )
            self._refresh_session_id()
            self._after_wait_before_read()
            return self.read_result()
        finally:
            from web_drivers.browser_pool import session_cleanup
            with session_cleanup():
                self._refresh_session_id()
