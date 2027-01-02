"""单线程轮询独立网页标签。驱动负责本轮回复状态，调度器只管理任务和窗口。"""
from collections import deque
from dataclasses import dataclass
import logging
import time

from web_drivers.base import WebLLMDriver, dispatch_prompt
from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled, _check_cancel

log = logging.getLogger(__name__)

_MIN_SLOTS = 1
_MAX_SLOTS = 8


@dataclass
class SlotState:
    """单个 page（driver 实例）的运行时状态"""

    # 状态枚举
    IDLE = "IDLE"           # 空闲，等待派发任务
    GENERATING = "GENERATING"  # 生成中，主循环每轮轮询
    RESETTING = "RESETTING"  # 会话重建中（超时/连续失败后）
    DEAD = "DEAD"           # 多次重建失败，不再使用

    slot_id: int
    driver: WebLLMDriver
    status: str = IDLE
    task_idx: int | None = None
    task_title: str = ""
    last_session: str | None = None
    consecutive_fails: int = 0
    reset_fails: int = 0

    def ready(self):
        self.status = self.IDLE
        self.task_idx = None
        self.task_title = ""
        self.reset_fails = 0

    def restarted(self):
        self.ready()
        self.last_session = None
        self.consecutive_fails = 0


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

    # ============================================================
    # setup / teardown
    # ============================================================

    def setup(self):
        """初始化：每 slot 一个独立 driver 实例并打开全新对话。"""
        from web_drivers import create_driver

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
        return self

    def teardown(self):
        """关闭各 slot 独立页面（不关共享浏览器，默认保留平台历史、零自动删会话）。"""
        for slot in self.slots:
            try:
                slot.driver.close_session()
            except Exception:
                pass
        self.slots = []

    # ============================================================
    # 主循环
    # ============================================================

    def run(self, tasks):
        """执行任务列表，返回与 tasks 顺序一致的 results（str 或 None）。"""
        if not tasks:
            return []

        queue = deque(enumerate(tasks))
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
                    task_idx, (prompt, meta) = queue.popleft()
                    slot.task_idx = task_idx
                    slot.task_title = str(meta.get("title", ""))[:40] if hasattr(meta, "get") else ""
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
                            slot.ready()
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
        try:
            if continue_session:
                log.info("[Slot %d] 同会话继续提问（窗口复用）", slot.slot_id)
            dispatch_prompt(slot.driver, prompt, reuse_session=continue_session)
        except (WebInteractionError, WorkflowCancelled):
            raise
        except Exception as exc:
            log.error("[Slot %d] 派发异常：%s", slot.slot_id, exc)
            return False
        slot.status = SlotState.GENERATING
        slot.driver.reset_generation_poll()
        log.info("[Slot %d] → 派发任务 %d（%s）", slot.slot_id,
                 slot.task_idx, slot.task_title or "")
        return True

    def _poll(self, slot):
        """只消费驱动快照，串行和并行共用完成判定。"""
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

    def _on_failure(self, slot):
        """任务失败：累计连续失败，达阈值 → 重置会话，否则继续复用。"""
        slot.consecutive_fails += 1
        slot.reset_fails = 0
        if slot.consecutive_fails >= self.threshold:
            log.warning("[Slot %d] 连续失败 %d 次，重置会话",
                        slot.slot_id, slot.consecutive_fails)
            slot.status = SlotState.RESETTING
        else:
            slot.ready()

    @staticmethod
    def _should_auto_delete(drv):
        from config.story import WEB_AUTO_DELETE_SESSION
        if not WEB_AUTO_DELETE_SESSION:
            return False
        fn = getattr(drv, "_auto_delete_enabled", None)
        return bool(fn()) if callable(fn) else True

    def _close_for_reset(self, driver):
        if self._should_auto_delete(driver):
            try:
                driver.delete_current_session()
            except Exception:
                pass
        try:
            driver.close_session()
        except Exception:
            pass

    def _replace_slot(self, slot):
        """损坏的 slot 用新窗口（新标签页）补位，继续服务队列任务。"""
        from web_drivers import create_driver
        log.warning("[Slot %d] 页面损坏，开新窗口补位（当前 %d/上限 %d）",
                    slot.slot_id, len(self.slots), _MAX_SLOTS)
        drv = None
        try:
            drv = create_driver()
            drv.new_chat()
            drv.setup()
        except Exception as exc:
            if drv is not None:
                try:
                    drv.close_session()
                except Exception:
                    pass
            if isinstance(exc, (WebInteractionError, WorkflowCancelled)):
                raise
            log.error("[Slot %d] 补位窗口初始化失败：%s", slot.slot_id, exc)
            return
        self._close_for_reset(slot.driver)
        if hasattr(drv, "_adopt_pending_sessions"):
            drv._adopt_pending_sessions(slot.driver)
        slot.driver = drv
        slot.restarted()
        log.info("[Slot %d] 新窗口就绪，继续接收任务", slot.slot_id)

    def _do_reset(self, slot):
        """重建 slot 会话（对应旧版「关 tab 重建」）。"""
        drv = slot.driver
        self._close_for_reset(drv)
        try:
            drv.new_chat()
            drv.setup()
            slot.restarted()
        except (WebInteractionError, WorkflowCancelled):
            raise
        except Exception as exc:
            slot.reset_fails += 1
            log.error("[Slot %d] 重置失败 %d 次：%s",
                      slot.slot_id, slot.reset_fails, exc)
            if slot.reset_fails >= 3:
                slot.status = SlotState.DEAD
