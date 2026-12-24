# ============================================================
# web_drivers/parallel.py — Web LLM 并行调度器（DOM 版）
#
# 调度模式沿袭旧 OCR 版 ParallelWebRunner（V2.x）：
#   外部 SlotState 管理轮询状态 + 单主循环派发/轮询/收集。
# 底层换成 DOM 技术栈（web_drivers/base.py）：
#   - 每 slot = 一个独立 driver 实例（共享 context 的独立 page），
#     由 create_driver() 构造，不触碰 get_driver() 单例
#   - 单线程主循环轮询所有 slot——天然规避 Playwright sync API
#     线程亲和问题（profile 锁也不允许第二浏览器实例）
#   - 完成判定逐轮复刻 deepseek.py:wait_complete 的语义：
#     停止按钮曾出现→消失即完成；否则文本稳定 + 超时兜底
#
# 用法：
#   runner = ParallelWebRunner(num_slots=2, threshold=2, scan_interval=2)
#   try:
#       runner.setup()
#       results = runner.run(tasks)   # tasks: [(prompt, meta), ...]
#       # results[i] 对应 tasks[i] 的生成结果（str 或 None）
#   finally:
#       runner.teardown()
# ============================================================

import logging
import time

log = logging.getLogger(__name__)

_MIN_SLOTS = 1
_MAX_SLOTS = 8


class SlotState:
    """单个 page（driver 实例）的运行时状态"""

    # 状态枚举
    IDLE = "IDLE"           # 空闲，等待派发任务
    GENERATING = "GENERATING"  # 生成中，主循环每轮轮询
    RESETTING = "RESETTING"  # 会话重建中（超时/连续失败后）
    DEAD = "DEAD"           # 多次重建失败，不再使用

    def __init__(self, slot_id, driver):
        self.slot_id = slot_id
        self.driver = driver
        self.status = SlotState.IDLE
        self.task_idx = None      # 当前任务的全局索引
        self.task_title = ""      # 日志显示用
        self.last_session = None  # 上一任务的 session_id（同会话连续提问用）

        # 轮询状态（每次派发后重置，外部管理，不依赖 driver 实例变量）
        self.last_len = 0
        self.last_think = 0
        self.stable = 0
        self.body_started = False  # 正文已出现 → 之后只打生成心跳
        self.stop_seen = False    # 停止按钮曾出现（生成中）→ 消失才算完成
        self.pending_readback = None  # (长度, 重读轮数)：稳定判定后验证
        self.start_time = 0.0

        # 失败计数
        self.consecutive_fails = 0  # 任务失败计数，成功清零
        self.reset_fails = 0        # 连续重建失败计数，≥3 置 DEAD


class ParallelWebRunner:
    """Web LLM 并行调度器（DOM 版）。

    num_slots:  并行页面数（DeepSeek 网页版同账号并发上限实测为 2）
    threshold:  连续失败 N 次后重置该 slot 的会话
    scan_interval: 主循环每轮扫描间隔（秒）
    """

    def __init__(self, num_slots=2, threshold=2, scan_interval=2):
        if not (_MIN_SLOTS <= num_slots <= _MAX_SLOTS):
            raise ValueError(
                f"num_slots 必须在 {_MIN_SLOTS}-{_MAX_SLOTS} 之间：{num_slots}"
            )
        self.num_slots = num_slots
        self.threshold = threshold
        self.scan_interval = scan_interval
        self.slots = []
        self._setup_done = False

    # ============================================================
    # setup / teardown
    # ============================================================

    def setup(self):
        """初始化：每 slot 一个独立 driver 实例并打开全新对话。"""
        from web_drivers import create_driver
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled

        log.info("=" * 60)
        log.info("Web 并行模式启动：%d 个页面，失败阈值 %d，扫描间隔 %ds",
                 self.num_slots, self.threshold, self.scan_interval)
        log.info("=" * 60)

        for i in range(self.num_slots):
            drv = create_driver()
            slot = SlotState(i, drv)
            # Register before navigation so caller teardown can close a page
            # that discovers an expired login during setup.
            self.slots.append(slot)
            try:
                drv.new_chat()
                drv.setup()
            except (WebInteractionError, WorkflowCancelled):
                raise
            except Exception as exc:
                # 初始化失败不中断：派发时走失败路径自愈
                log.warning("  Slot %d 初始化异常：%s（派发时会重试）",
                            i, exc)
        self._setup_done = True
        return self

    def teardown(self):
        """关闭各 slot 独立页面（不关共享浏览器，默认保留平台历史、零自动删会话）。"""
        for slot in self.slots:
            try:
                slot.driver.close_session()
            except Exception:
                pass
        self.slots = []
        self._setup_done = False

    # ============================================================
    # 主循环
    # ============================================================

    def run(self, tasks):
        """执行任务列表，返回与 tasks 顺序一致的 results（str 或 None）。"""
        if not tasks:
            return []

        queue = list(enumerate(tasks))
        results = [None] * len(tasks)
        self.model_chains = [None] * len(tasks)

        while queue or any(s.status not in (SlotState.IDLE, SlotState.DEAD)
                           for s in self.slots):
            for slot in self.slots:
                if slot.status == SlotState.DEAD:
                    # 页面损坏：还有排队任务且未达窗口上限时，开新窗口补位
                    if queue and len(self.slots) < _MAX_SLOTS:
                        self._replace_slot(slot)
                    continue
                if slot.status == SlotState.IDLE and queue:
                    task_idx, (prompt, meta) = queue.pop(0)
                    slot.task_idx = task_idx
                    slot.task_title = str(getattr(meta, "get", lambda k, d=None: d)(
                        "title", ""))[:40] if meta else ""
                    session_id = meta.get("session_id") if isinstance(meta, dict) else None
                    # 同一 session_id 的连续请求复用同窗口同会话，问题连贯
                    cont = bool(session_id) and slot.last_session == session_id
                    if not self._dispatch(slot, prompt, meta, continue_session=cont):
                        self._on_failure(slot)  # 派发失败计失败，结果留 None
                    else:
                        slot.last_session = session_id
                elif slot.status == SlotState.GENERATING:
                    st = self._poll(slot)
                    if st == "DONE":
                        story = self._collect(slot)
                        if story and len(story) >= 500:
                            results[slot.task_idx] = story
                            from core.story_model_index import web_chain
                            self.model_chains[slot.task_idx] = web_chain(slot.driver)
                            slot.consecutive_fails = 0
                            self._release(slot)
                        else:
                            self._on_failure(slot)
                    elif st == "TIMEOUT":
                        # 后台可能仍在生成，页面不可复用 → 重建会话
                        slot.status = SlotState.RESETTING
                elif slot.status == SlotState.RESETTING:
                    self._do_reset(slot)

            if queue and all(s.status == SlotState.DEAD for s in self.slots):
                # 立即尝试补位一个窗口（下轮循环再派发）；仍全损坏才放弃
                if len(self.slots) < _MAX_SLOTS:
                    for slot in self.slots:
                        if slot.status == SlotState.DEAD:
                            self._replace_slot(slot)
                            break
                if all(s.status == SlotState.DEAD for s in self.slots):
                    log.error("所有 slot 均不可用，剩余 %d 个任务标记失败",
                              len(queue))
                    break

            time.sleep(self.scan_interval)

        return results

    # ============================================================
    # 派发 / 轮询 / 收集
    # ============================================================

    def _dispatch(self, slot, prompt, meta, continue_session=False):
        """派发任务：默认 new_chat → setup → input → send；
        同 session 连续请求走 continue_chat（同一窗口同一会话，问题连贯）。

        同步但快速（约 1-3s，期间其他 slot 在浏览器后台继续生成）；
        绝不调用阻塞的 wait_complete。
        """
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
        drv = slot.driver
        try:
            if continue_session:
                drv.setup()
            if continue_session:
                # 复用当前会话继续提问：不重置历史、不新开窗口
                log.info("[Slot %d] 同会话继续提问（窗口复用）", slot.slot_id)
                if hasattr(drv, "_mark_session_used"):
                    drv._mark_session_used(prompt)
                drv.continue_chat(prompt)
            else:
                drv.new_chat()   # 全新对话：丢弃历史上下文（新任务/新会话）
                drv.setup()
                drv.input(prompt)
                if hasattr(drv, "_mark_session_used"):
                    drv._mark_session_used(prompt)
                drv.send()
        except (WebInteractionError, WorkflowCancelled):
            raise
        except Exception as exc:
            log.error("[Slot %d] 派发异常：%s", slot.slot_id, exc)
            return False
        finally:
            if hasattr(drv, "_refresh_session_id"):
                from web_drivers.browser_pool import session_cleanup
                with session_cleanup():
                    drv._refresh_session_id()
        slot.status = SlotState.GENERATING
        slot.last_len = 0
        slot.last_think = 0
        slot.stable = 0
        slot.stop_seen = False
        slot.pending_readback = None
        slot.body_started = False
        slot.start_time = time.time()
        drv.reset_generation_poll()
        log.info("[Slot %d] → 派发任务 %d（%s）", slot.slot_id,
                 slot.task_idx, slot.task_title or "")
        return True

    def _poll(self, slot):
        """非阻塞轮询一个生成中的 slot，返回 DONE / TIMEOUT / CONTINUING。

        判定语义与 deepseek.py:wait_complete 逐行同构：
        停止按钮曾出现→消失即完成；否则文本稳定 stable_count 轮且
        非空即完成；超时失败。每轮 _check_cancel()——Web 控制台
        「停止」按钮直接生效（WorkflowCancelled 冒泡）。
        """
        from web_drivers.browser_pool import _check_cancel
        drv = slot.driver
        cfg = drv.config
        _check_cancel()
        check_login = getattr(drv, "_raise_if_logged_out", None)
        if callable(check_login):
            check_login()
        snapshot = drv.poll_generation(max_wait=cfg.get("max_wait"))
        if not isinstance(snapshot, dict):
            raise RuntimeError("poll_generation() must return a snapshot")
        state = snapshot.get("state")
        if state == "completed":
            return "DONE"
        if state == "failed":
            return "TIMEOUT"
        if state in {"waiting", "thinking", "generating"}:
            return "CONTINUING"
        raise RuntimeError("未知生成状态：%s" % state)

    def _collect(self, slot):
        """读取该 slot 的最终回复（read_result 是一次快速 evaluate）。"""
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
        try:
            return slot.driver.read_result()
        except (WebInteractionError, WorkflowCancelled):
            raise
        except Exception as exc:
            log.error("[Slot %d] 读取结果失败：%s", slot.slot_id, exc)
            return None

    # ============================================================
    # 释放 / 失败 / 重置
    # ============================================================

    def _release(self, slot):
        """成功完成后释放 slot 接下一个任务。"""
        slot.status = SlotState.IDLE
        slot.task_idx = None
        slot.task_title = ""
        # 保留 last_session：同 session 的下一个任务在同一窗口继续（上下文连贯）
        slot.last_len = 0
        slot.stable = 0
        slot.stop_seen = False
        slot.pending_readback = None
        slot.reset_fails = 0

    def _on_failure(self, slot):
        """任务失败：累计连续失败，达阈值 → 重置会话，否则继续复用。"""
        slot.consecutive_fails += 1
        slot.reset_fails = 0
        if slot.consecutive_fails >= self.threshold:
            log.warning("[Slot %d] 连续失败 %d 次，重置会话",
                        slot.slot_id, slot.consecutive_fails)
            slot.status = SlotState.RESETTING
        else:
            self._release(slot)

    @staticmethod
    def _should_auto_delete(drv):
        from config.story import WEB_AUTO_DELETE_SESSION
        if not WEB_AUTO_DELETE_SESSION:
            return False
        fn = getattr(drv, "_auto_delete_enabled", None)
        return bool(fn()) if callable(fn) else True

    def _replace_slot(self, slot):
        """损坏的 slot 用新窗口（新标签页）补位，继续服务队列任务。"""
        from web_drivers import create_driver
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
        log.warning("[Slot %d] 页面损坏，开新窗口补位（当前 %d/上限 %d）",
                    slot.slot_id, len(self.slots), _MAX_SLOTS)
        try:
            drv = create_driver()
            drv.new_chat()
            drv.setup()
        except (WebInteractionError, WorkflowCancelled):
            try:
                drv.close_session()
            except Exception:
                pass
            raise
        except Exception as exc:
            log.error("[Slot %d] 补位窗口初始化失败：%s", slot.slot_id, exc)
            return
        if self._should_auto_delete(slot.driver):
            try:
                slot.driver.delete_current_session()
            except Exception:
                pass
        try:
            slot.driver.close_session()
        except Exception:
            pass
        if hasattr(drv, "_adopt_pending_sessions"):
            drv._adopt_pending_sessions(slot.driver)
        slot.driver = drv
        slot.last_session = None
        slot.status = SlotState.IDLE
        slot.consecutive_fails = 0
        slot.reset_fails = 0
        log.info("[Slot %d] 新窗口就绪，继续接收任务", slot.slot_id)

    def _do_reset(self, slot):
        """重建 slot 会话（对应旧版「关 tab 重建」）。"""
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
        drv = slot.driver
        if self._should_auto_delete(drv):
            try:
                drv.delete_current_session()
            except Exception:
                pass
        try:
            drv.close_session()   # 关页（不关共享浏览器）
        except Exception:
            pass
        try:
            drv.new_chat()
            drv.setup()
            slot.status = SlotState.IDLE
            slot.last_session = None
            slot.consecutive_fails = 0
            slot.reset_fails = 0
        except (WebInteractionError, WorkflowCancelled):
            raise
        except Exception as exc:
            slot.reset_fails += 1
            log.error("[Slot %d] 重置失败 %d 次：%s",
                      slot.slot_id, slot.reset_fails, exc)
            if slot.reset_fails >= 3:
                slot.status = SlotState.DEAD
