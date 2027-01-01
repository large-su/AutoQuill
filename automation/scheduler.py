# -*- coding: utf-8 -*-
"""自动化调度器：tick 到点入队 → 串行执行 → 记台账 → 熔断/暂停/通知。

分工与约束：
  - **极轻**：tick 只做时间比较与读写小 JSON（<1KB），浏览器只在作业真正执行时拉起；
  - **串行**：同一时刻只跑一个作业（共享浏览器 profile 的硬约束），手动任务优先让路；
  - **幂等**：作业带唯一 key（日期+类型+序号），重启/重试都不重复；
  - **可解释**：每一次「做了/没做」都落台账，UI 能查到原因；
  - **可停**：随时 pause/stop；stop 会请求中断正在执行的作业；
  - **续做**：再次 start 时按台账统计「今天已发布/已写多少」，只补差额。
"""

import copy
import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta

from automation import independent, model, planner, store
from automation.executor import BrowserBusy, NeedHuman, execute
from automation.planner import (
    STATUS_DONE, STATUS_FAILED, STATUS_NEEDS_HUMAN, STATUS_PLANNED,
    STATUS_RUNNING, STATUS_SKIPPED,
)

log = logging.getLogger(__name__)

# 同类任务连续失败达到这个次数 → 当日临时熔断，避免无人值守时反复撞墙。
# 熔断绝不能改用户的 plan.json：技术故障不应把用户明确开启的任务永久关掉。
CIRCUIT_BREAK_AFTER = 3
# 技术熔断的冷却时间。状态保存在当天 day JSON，重启后仍会等待，但次日自然清空。
CIRCUIT_COOLDOWN_MINUTES = 60
# 浏览器被占用时的重排延迟（分钟）
BUSY_RETRY_MINUTES = 5
# 作业失败后的补位延迟（分钟）：当日配额没完成就再补一次（熔断前最多补 2 次）
RETRY_DELAY_MINUTES = 20


class AutomationScheduler:
    """自动化调度器（单例挂在 webui 侧；纯逻辑，可注入时钟与执行器做单测）。"""

    def __init__(self, notify=None, executor=None, now_fn=datetime.now,
                 sleep_fn=time.sleep, tick_seconds=5):
        self._notify = notify or (lambda *a, **k: None)
        self._execute = executor or execute
        self._now = now_fn
        self._sleep = sleep_fn
        self._tick_seconds = tick_seconds
        self._thread = None
        self._restart_requested = False
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        # Day snapshots are shared by the tick thread and web requests.  This
        # lock protects short read-modify-write transactions only; never hold it
        # while an executor/browser job is running.
        self._day_mutation_lock = threading.RLock()
        self._paused = False
        self._pause_reason = ""
        self._running_job = None
        self._run_progress = None
        self._fails = {}          # {task_type: 连续失败次数}
        self._notices = []        # 给 UI 的通知（环形，最多 50 条）
        self._last_day_hash = ""
        self._closed_day = ""     # 已经为哪一天做过「时段结束收尾」（每天只通知一次）
        self._ledgered_day = ""   # 台账补记：已记账的作业 key（按天重置，重启后从台账恢复）
        self._ledgered_keys = set()

    # ---------------- 通知 ----------------

    def _push_notice(self, level, text):
        item = {"at": self._now().strftime("%Y-%m-%dT%H:%M:%S"),
                "level": level, "text": text}
        with self._lock:
            self._notices.append(item)
            del self._notices[:-50]
        if level == "info":
            log.info("自动化通知：%s", text)
        else:
            log.warning("自动化通知[%s]：%s", level, text)
        try:
            self._notify(item)
        except Exception:          # noqa: BLE001
            pass

    # ---------------- 生命周期 ----------------

    def _ensure_thread(self):
        """确保 tick 线程在跑（幂等）；返回本次是否新起了一个。

        为什么单独抽出来：除了「开始」，还有两条路径需要 tick——
        重启后按计划恢复（ensure_running）、以及未开启时用户手动点
        「立即执行」（run_now）要真把这一次跑掉。
        """
        with self._lock:
            if self._thread and self._thread.is_alive():
                # stop() 后立刻 start() 时旧线程可能还在执行一个正被取消的作业。
                # 此时不能 clear stop_event，否则那个作业会失去取消信号；等旧循环退出后
                # 再由 _loop 的 finally 拉起新线程，避免两个 scheduler 同时派活。
                if self._stop_event.is_set():
                    self._restart_requested = True
                return False
            self._start_thread_locked()
            return True

    def _start_thread_locked(self):
        """在持有 _lock 时启动一个新循环。"""
        self._stop_event.clear()
        self._restart_requested = False
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="automation-scheduler")
        self._thread.start()

    def ensure_running(self):
        """进程启动时按计划恢复调度（重启 ≠ 停工）；返回是否恢复了调度。

        线上坑（2026-09-23 复盘）：plan.json 的 enabled=true 只代表「用户上次
        点过开始」，而 tick 线程是进程内的——控制台重启后线程没了，界面照旧
        显示「运行中」，实际什么都不会执行。无人值守时这种假象最致命，所以
        启动时按落盘的计划把线程补回来（用户点过「停止」的不会复活：stop 会
        把 enabled 置回 false）。
        """
        if not store.load_plan().get("enabled"):
            return False
        self._ensure_thread()
        log.info("自动化：按已保存的计划恢复调度线程（enabled=true）")
        return True

    def start(self):
        """用户点「开始」：置计划 enabled、按今日台账续做、拉起 tick 线程。"""
        plan = store.load_plan()
        plan["enabled"] = True
        store.save_plan(plan)
        with self._lock:
            self._paused = False
            self._pause_reason = ""
        self._clear_circuit_breakers(self._now().strftime("%Y-%m-%d"))
        self._ensure_thread()
        done = store.done_counts(self._now().strftime("%Y-%m-%d"))
        self._push_notice("info", "自动化已启动；今日已完成：%s"
                          % (", ".join("%s %d" % (k, v) for k, v in done.items())
                             or "暂无"))
        return self.status()

    def pause(self, reason=""):
        with self._lock:
            self._paused = True
            self._pause_reason = reason or "手动暂停"
        self._push_notice("warn", "自动化已暂停：%s" % self._pause_reason)
        return self.status()

    def resume(self):
        with self._lock:
            self._paused = False
            self._pause_reason = ""
        self._clear_circuit_breakers(self._now().strftime("%Y-%m-%d"))
        self._push_notice("info", "自动化已继续")
        return self.status()

    def stop(self, cancel_running=True):
        """用户点「停止」：关闭总开关，并请求中断正在执行的作业。"""
        plan = store.load_plan()
        plan["enabled"] = False
        store.save_plan(plan)
        with self._lock:
            self._restart_requested = False
            self._stop_event.set()
        if cancel_running and self._running_job:
            try:
                from webui.run_manager import runner
                runner.stop()
            except Exception:      # noqa: BLE001
                pass
        self._push_notice("info", "自动化已停止（今天已完成的记录保留，再次开始会续做）")
        return self.status()

    # ---------------- 主循环（极轻：只比时间 + 读写小 JSON） ----------------

    def _loop(self):
        log.info("自动化调度器已启动（tick=%ss）", self._tick_seconds)
        try:
            while not self._stop_event.is_set():
                try:
                    self._tick()
                except Exception:          # noqa: BLE001
                    log.exception("自动化 tick 异常（已忽略，下一轮继续）")
                self._sleep(self._tick_seconds)
        finally:
            restart = False
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
                # run_now() 也允许总开关关闭时执行一次；最后一次 stop()
                # 会清除此请求，不依赖 plan.enabled 判断是否恢复线程。
                restart = self._restart_requested
                self._restart_requested = False
                if restart:
                    self._start_thread_locked()
            log.info("自动化调度器已退出%s", "；已按新的开始请求恢复" if restart else "")

    def _prepare_manual_job(self, now, plan):
        """未开启时的 tick：只执行用户手动排进来的作业。

        不做自动排班/补做/时段收尾——那些语义属于「已开启」。线上坑
        （2026-09-19 实录）：未开启时点「立即执行（演练）」，接口只回一句
        「已安排立即执行」，作业却一直挂在「待执行」（老 _tick 在函数开头
        就 return 了），用户以为在跑，其实什么也没发生。
        """
        with self._lock:
            if self._paused or self._running_job:
                return
        day = now.strftime("%Y-%m-%d")
        day_data = store.load_day(day)
        self._expire_circuit_breakers(day, day_data, now, plan)
        due = [j for j in planner.due_jobs(now, day_data, plan)
               if j.get("manual") and not self._circuit_open(j.get("type"), day_data, now)]
        if not due:
            return
        if plan.get("pause_when_user_busy"):
            from webui.browser_tasks import browser_busy
            if browser_busy():
                return                     # 手动任务优先，等它跑完再派活
        return due[0], day, day_data, plan

    def _tick(self):
        # Only planning touches the shared day transaction. Browser execution
        # stays outside this lock so run_now/resume/stop remain responsive.
        with self._day_mutation_lock:
            selected = self._prepare_tick()
        if selected:
            self._run_job(*selected)

    def _prepare_tick(self):
        now = self._now()
        plan = store.load_plan()
        if not plan.get("enabled"):
            return self._prepare_manual_job(now, plan)
        with self._lock:
            if self._paused or self._running_job:
                return
        day = now.strftime("%Y-%m-%d")
        day_data = store.load_day(day)
        self._expire_circuit_breakers(day, day_data, now, plan)
        # 仅恢复每日反馈刷新的持久化 running 状态。它是只读采集，且执行器
        # 会以同一 refresh_key 确认已成功节点，因而可在“站点已采到、进程尚未
        # 写完台账”时安全确认；其他任务含写作/发布副作用，绝不在这里猜测重跑。
        self._recover_interrupted_feedback_refresh(now, plan, day, day_data)
        # 续做：按台账里「今天已完成的量」扣减配额后再生成排班（用户明确要求）
        day_data = planner.materialize_day(now, plan, day_data,
                                           store.done_counts(day))
        self._apply_paired_constraints(now, day, day_data)
        day_data = planner.apply_catch_up(now, plan, day_data)
        self._ledger_skips(now, day, day_data)
        self._save_day_if_changed(day, day_data)
        in_window = planner.window_open(now, plan)
        if not in_window:
            # 时段外不派活（这就是「运行时段」的全部含义），但：
            #  · 用户手动点「立即执行」的作业照做（手动优先于时段）；
            #  · 时段**已经过了**（不是还没到）时给今天收尾：剩下的标记跳过 + 通知一次，
            #    否则它们会一直挂在「待执行」，看起来像程序卡住了。
            _, win_end = planner.window_bounds(day, plan)
            if now > win_end:
                self._close_out_day(now, plan, day, day_data)
            due_outside = [j for j in planner.due_jobs(now, day_data, plan)
                           if j.get("manual") or
                           model.TASK_TYPES.get(j.get("type"), {}).get("job_mode") == "fixed_daily"]
            if not due_outside:
                return
            due = due_outside
        else:
            due = planner.due_jobs(now, day_data, plan)
            if not due:
                return
        if plan.get("pause_when_user_busy"):
            from webui.browser_tasks import browser_busy
            if browser_busy():
                return                     # 手动任务优先，等它跑完再派活
        due = [j for j in due
               if not self._circuit_open(j.get("type"), day_data, now)]
        if due:
            return due[0], day, day_data, plan

    def _recover_interrupted_feedback_refresh(self, now, plan, day, day_data):
        """把上次进程中断的当日反馈刷新恢复为同一条待确认作业。

        只有本进程没有活跃作业时才可能是遗留状态；恢复不生成新 key，也不跨过
        午夜。总开关、任务开关和暂停在调用此方法前已经挡住，确保用户明确停止
        后只看见责任、不发生后台采集。
        """
        if self._running_job is not None:
            return False
        cfg = (plan.get("tasks") or {}).get("feedback_refresh") or {}
        if not cfg.get("enabled"):
            return False
        recovered = False
        day_end = now.replace(hour=23, minute=59, second=59, microsecond=0)
        when = (now + timedelta(seconds=3)).replace(microsecond=0)
        for job in day_data.get("schedule", []):
            if (job.get("type") != "feedback_refresh"
                    or job.get("status") != STATUS_RUNNING):
                continue
            # 旧版本可能留有错误日期的 day 文件；不把它当成今天的观测恢复。
            if not str(job.get("key") or "").startswith("auto:%s:" % day):
                continue
            if when > day_end:
                job["status"] = STATUS_SKIPPED
                job["note"] = ((job.get("note") or "") +
                               "（进程中断，已过午夜，当日未采集）")
                recovered = True
                continue
            job["original_planned_at"] = (job.get("original_planned_at")
                                           or job.get("planned_at") or "")
            # started_at 保留为实际首次启动时刻，供后续演进/审计识别中断。
            job["status"] = STATUS_PLANNED
            job["planned_at"] = when.isoformat()
            job["recovered_interrupted"] = True
            job["note"] = ((job.get("note") or "") +
                           "（检测到上次进程中断，待确认）")
            recovered = True
        return recovered

    def _ledger_skips(self, now, day, day_data):
        """把「跳过 / 需要人工」的作业补进台账。

        为什么不只在执行时记账：作业可能是**没执行**就被跳过（错过时间点、时段结束、
        排不下），而用户看「今日执行记录」时最想知道的恰恰是这类「为什么没做」。
        线上就踩过：14 项全被跳过，台账却一条都没有，界面上一片空白。
        """
        if self._ledgered_day != day:
            self._ledgered_day = day
            self._ledgered_keys = {r.get("key") for r in store.load_ledger(day)
                                   if r.get("key")}
        for job in day_data.get("schedule", []):
            if job.get("status") not in (STATUS_SKIPPED, STATUS_NEEDS_HUMAN):
                continue
            key = job.get("key")
            if not key or key in self._ledgered_keys:
                continue
            self._ledgered_keys.add(key)
            store.append_ledger({
                "day": day, "key": key, "type": job.get("type"),
                "status": job.get("status"), "units": 0,
                "planned_at": job.get("planned_at"),
                "finished_at": now.strftime("%Y-%m-%dT%H:%M:%S"),
                "message": job.get("note") or "已跳过",
                "artifacts": [], "dry_run": bool(job.get("dry_run")),
            })

    def _close_out_day(self, now, plan, day, day_data):
        """时段已过：给今天剩下的「待执行」作业一个明确收尾（每天只通知一次）。

        为什么要做：apply_catch_up 会把「错过且当天排不下」的作业标成跳过，
        但如果程序一直在跑、只是时段结束了，作业会停在「待执行」——用户看到的是
        「说好做 3 篇，结果一直挂着」。这里统一收尾：标记跳过 + 明确原因 + 通知一次。
        """
        if self._closed_day == day:
            return
        schedule = day_data.get("schedule", []) or []
        leftover = [j for j in schedule if j.get("status") == STATUS_PLANNED
                    and model.TASK_TYPES.get(j.get("type"), {}).get("job_mode") != "fixed_daily"]
        # 「本该做但没做成」的口径：还挂着的 + 被跳过/失败的（排不下那种 units=0 的说明不算）
        unfinished = [j for j in schedule
                      if (j.get("status") in (STATUS_PLANNED, STATUS_FAILED)
                          and model.TASK_TYPES.get(j.get("type"), {}).get("job_mode") != "fixed_daily")
                      or (j.get("status") == STATUS_SKIPPED and j.get("units"))]
        self._closed_day = day
        if not unfinished:
            return
        for job in leftover:
            job["status"] = STATUS_SKIPPED
            job["note"] = (job.get("note") or "") + "（运行时段已结束，今天不再执行）"
        self._ledger_skips(now, day, day_data)      # 跳过也要进台账（见该方法说明）
        if leftover:
            self._save_day_if_changed(day, day_data)
        done = len([j for j in schedule if j.get("status") == STATUS_DONE])
        self._push_notice(
            "info",
            "运行时段已结束：今天完成 %d 项、未执行 %d 项（原因见时间轴）；明天 %s 继续"
            % (done, len(unfinished), (plan.get("window") or {}).get("start", "08:00")))

    def _save_day_if_changed(self, day, day_data):
        blob = json.dumps(day_data, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha1(blob.encode("utf-8")).hexdigest()
        key = day + ":" + digest
        if key != self._last_day_hash:
            store.save_day(day, day_data)
            self._last_day_hash = key

    def _current_day_job(self, day, day_data, job, *, finished=False):
        """Bind one job to the newest day under _day_mutation_lock.

        The executor owns its result fields; queued jobs and plan/breaker state
        belong to the latest persisted snapshot, never the execution snapshot.
        """
        current = (store.load_day(day) if store.day_file(day).exists()
                   else copy.deepcopy(day_data))
        schedule = current.setdefault("schedule", [])
        current_job = next((item for item in schedule
                            if item.get("key") == job.get("key")), None)
        if current_job is None:
            current_job = dict(job)
            schedule.append(current_job)
        elif finished:
            for key in ("status", "started_at", "finished_at", "note",
                        "planned_at", "produced_qid", "paired_write_key"):
                if key in job:
                    current_job[key] = job[key]
        return current, current_job

    def _should_stop(self):
        return self._stop_event.is_set()

    # ---------------- 当日技术熔断 ----------------

    @staticmethod
    def _breaker_records(day_data):
        value = day_data.get("circuit_breakers")
        return value if isinstance(value, dict) else {}

    def _expire_circuit_breakers(self, day, day_data, now, plan=None):
        """到期后解除熔断，并为第三次失败留下一个受配额/窗口约束的探测重试。"""
        breakers = self._breaker_records(day_data)
        expired = []
        for task_type, detail in breakers.items():
            if not isinstance(detail, dict):
                expired.append(task_type)
                continue
            try:
                if datetime.fromisoformat(detail.get("until") or "") <= now:
                    expired.append(task_type)
            except (TypeError, ValueError):
                # 旧/损坏状态不能把任务永久锁住。
                expired.append(task_type)
        for task_type in expired:
            detail = breakers.pop(task_type, {})
            if plan is not None and isinstance(detail, dict):
                self._schedule_circuit_probe(now, plan, day_data, detail)
        if breakers:
            day_data["circuit_breakers"] = breakers
        else:
            day_data.pop("circuit_breakers", None)
        if expired:
            self._save_day_if_changed(day, day_data)
        return bool(expired)

    def _schedule_circuit_probe(self, now, plan, day_data, detail):
        """冷却结束后只安排一次探测；仍由 planner 检查当天窗口、配额和跨午夜。"""
        if not isinstance(detail, dict):
            return False
        failed = detail.get("last_failed_job") or {}
        if not isinstance(failed, dict):
            return False
        task_type = failed.get("type")
        if not task_type:
            return False
        if failed.get("dry_run"):
            # 演练绝不能经后台恢复升级为真实发布。
            return False
        if failed.get("no_retry"):
            # 禁止自动重试类故障（如网页生成超时/模型限额）冷却后也不自动探测重发。
            return False
        cfg = (plan.get("tasks") or {}).get(task_type) or {}
        if not cfg.get("enabled"):
            return False
        meta = model.TASK_TYPES.get(task_type, {})
        if meta.get("job_mode") == "fixed_daily":
            # 固定反馈不能生成第二条责任；找回原条，只在当天结束前改为待执行。
            day_end = now.replace(hour=23, minute=59, second=59, microsecond=0)
            when = now + timedelta(minutes=5)
            if when > day_end:
                return False
            for job in day_data.get("schedule", []):
                if job.get("key") == failed.get("key") and job.get("status") == STATUS_FAILED:
                    job["status"] = STATUS_PLANNED
                    job["planned_at"] = when.replace(microsecond=0).isoformat()
                    job["note"] = ((job.get("note") or "") + "（熔断冷却结束，安排一次探测重试）")
                    return True
            return False
        # 非固定任务由 planner 造一个普通 retry 作业；daily_cap=1 时第三次失败
        # 不会留下 planned 作业，这一步是恢复自愈所必需的，且不会增加已完成单位。
        if int(cfg.get("daily_cap") or 0) <= 0:
            return False
        return planner.plan_retry(now, plan, day_data, failed, RETRY_DELAY_MINUTES)

    @staticmethod
    def _circuit_open(task_type, day_data, now):
        detail = AutomationScheduler._breaker_records(day_data).get(task_type) or {}
        if not isinstance(detail, dict):
            return False
        try:
            return datetime.fromisoformat(detail.get("until") or "") > now
        except (TypeError, ValueError):
            return False

    def _clear_circuit_breakers(self, day, task_type=""):
        """用户显式开始/继续/立即执行时允许当前类型提前重试。"""
        with self._day_mutation_lock:
            return self._clear_circuit_breakers_locked(day, task_type)

    def _clear_circuit_breakers_locked(self, day, task_type=""):
        day_data = store.load_day(day)
        breakers = self._breaker_records(day_data)
        selected = {}
        if task_type:
            detail = breakers.pop(task_type, None)
            changed = detail is not None
            if detail:
                selected[task_type] = detail
        else:
            changed = bool(breakers)
            selected = dict(breakers)
            breakers.clear()
        if not changed:
            return False
        plan = store.load_plan()
        for detail in selected.values():
            self._schedule_circuit_probe(self._now(), plan, day_data, detail)
        if breakers:
            day_data["circuit_breakers"] = breakers
        else:
            day_data.pop("circuit_breakers", None)
        if task_type:
            self._fails[task_type] = 0
        else:
            self._fails.clear()
        self._save_day_if_changed(day, day_data)
        label = task_type or "全部任务"
        self._push_notice("info", "%s 的技术熔断已按用户请求解除，允许重试" % label)
        return True

    def _on_progress(self, st):
        with self._lock:
            self._run_progress = dict(st.get("progress") or {}) or {
                "text": st.get("message") or "", "pct": None}

    # ---------------- 先写后发配对保护 ----------------

    def _skip_paired_job(self, now, day, job, note):
        """配对的撰写没有产出新稿：跳过发布且不动既有存稿（不触发熔断）。"""
        job["status"] = STATUS_SKIPPED
        job["units"] = 0
        job["finished_at"] = now.strftime("%Y-%m-%dT%H:%M:%S")
        job["note"] = note
        key = job.get("key")
        already = (self._ledgered_day == day and key in self._ledgered_keys)
        if not already:
            store.append_ledger({
                "day": day, "key": key, "type": job.get("type"),
                "status": STATUS_SKIPPED, "units": 0,
                "planned_at": job.get("planned_at"),
                "finished_at": job["finished_at"],
                "message": note, "artifacts": [],
                "dry_run": bool(job.get("dry_run")),
            })
            self._ledgered_keys.add(key or "")
        return {"ok": False, "status": STATUS_SKIPPED, "units": 0,
                "message": note}

    def _apply_paired_constraints(self, now, day, day_data):
        """tick 前处理配对发布：撰写失败则跳过；撰写完成则绑定 produced_qid。"""
        schedule = day_data.get("schedule") or []
        by_key = {j.get("key"): j for j in schedule if j.get("key")}
        changed = False
        for job in schedule:
            if job.get("type") != "publish_drafts":
                continue
            if job.get("status") != STATUS_PLANNED:
                continue
            if job.get("manual") or job.get("dry_run"):
                continue
            paired_key = job.get("paired_write_key")
            if not paired_key:
                continue
            write_job = by_key.get(paired_key)
            if not write_job or write_job.get("type") != "full_chain":
                continue
            write_status = write_job.get("status")
            if write_status == STATUS_DONE:
                qid = write_job.get("produced_qid")
                if qid:
                    params = dict(job.get("params") or {})
                    if str(params.get("qid") or "") != str(qid):
                        params["qid"] = str(qid)
                        job["params"] = params
                        changed = True
                continue
            if write_status in (STATUS_PLANNED, STATUS_RUNNING):
                continue
            self._skip_paired_job(now, day, job, planner.PAIR_FAILED_SKIP_NOTE)
            changed = True
        return changed

    def _bind_pair_qid(self, schedule, write_key, qid):
        """把已产出新稿的 qid 同步到仍在等待的配对发布作业。"""
        for job in schedule or []:
            if (job.get("type") == "publish_drafts"
                    and job.get("status") == STATUS_PLANNED
                    and job.get("paired_write_key") == write_key):
                params = dict(job.get("params") or {})
                params["qid"] = str(qid)
                job["params"] = params

    def _guard_paired_publish(self, now, day, job, day_data):
        """派发前的配对检查：终止失败 → 跳过；完成 → 绑 qid；未完成 → 等待。"""
        if job.get("type") != "publish_drafts":
            return None
        if job.get("manual") or job.get("dry_run"):
            return None
        paired_key = job.get("paired_write_key")
        if not paired_key:
            return None
        schedule = day_data.get("schedule") or []
        write_job = next(
            (w for w in schedule
             if w.get("key") == paired_key and w.get("type") == "full_chain"),
            None)
        if write_job is None:
            return None
        write_status = write_job.get("status")
        if write_status == STATUS_DONE:
            qid = write_job.get("produced_qid")
            if qid:
                params = dict(job.get("params") or {})
                if str(params.get("qid") or "") != str(qid):
                    params["qid"] = str(qid)
                    job["params"] = params
            return None
        if write_status in (STATUS_PLANNED, STATUS_RUNNING):
            return {"ok": False, "status": STATUS_PLANNED, "units": 0,
                    "message": "配对的撰写尚未完成，暂不发布"}
        self._skip_paired_job(now, day, job, planner.PAIR_FAILED_SKIP_NOTE)
        self._save_day_if_changed(day, day_data)
        return {"ok": False, "status": STATUS_SKIPPED, "units": 0,
                "message": planner.PAIR_FAILED_SKIP_NOTE}

    # ---------------- 执行单个作业 ----------------

    def _publication_guard(self, now, job, day, day_data, plan):
        """Check real receipts again at dispatch, including manual run-now.

        A schedule is a plan, not permission to bypass the day's quota or the
        interval since an actual publication. No browser calls occur here.
        """
        task = job.get("type")
        separate = independent.active(plan, task)
        if job.get("dry_run") or (task != "publish_drafts" and not separate):
            return None
        cfg = (plan.get("tasks") or {}).get(task) or {}
        label = "发布" if task == "publish_drafts" else "创作"
        counts = store.done_counts(day)
        done = max(int(counts.get(task) or 0),
                   int((day_data.get("counters") or {}).get(task) or 0))
        cap = independent.daily_cap(day, plan, task)
        note = ""
        if not cfg.get("enabled") and not job.get("manual"):
            job["status"] = STATUS_SKIPPED
            job["finished_at"] = now.replace(microsecond=0).isoformat()
            note = f"{label}任务已停用，执行前拦截"
        elif done >= cap:
            job["status"] = STATUS_SKIPPED
            job["finished_at"] = now.replace(microsecond=0).isoformat()
            note = f"今日{label}配额已满（已完成 {done}/{cap}），执行前拦截"
        else:
            latest = None
            for row in store.load_ledger(day) + day_data.get("schedule", []):
                if (row.get("type") != task or row.get("status") != STATUS_DONE
                        or row.get("dry_run")):
                    continue
                stamp = row.get("finished_at") or row.get("started_at") or row.get("planned_at")
                try:
                    at = datetime.fromisoformat(stamp or "")
                    latest = at if latest is None else max(latest, at)
                except (ValueError, TypeError):
                    continue
            gap = float(cfg.get("min_gap_minutes") or plan.get("min_gap_minutes") or 60)
            earliest = latest + timedelta(minutes=gap) if latest else None
            candidate = max(now, earliest or now)
            if separate and not job.get("manual"):
                candidate = independent.next_allowed(day, cfg, candidate)
            _, end = planner.window_bounds(day, plan, cfg)
            if candidate is None or (candidate > now and candidate > end):
                job["status"] = STATUS_SKIPPED
                job["finished_at"] = now.replace(microsecond=0).isoformat()
                note = f"超出今日时段，{label}已跳过"
            elif candidate > now:
                job["planned_at"] = candidate.replace(microsecond=0).isoformat()
                reason = (f"距上次实际{label}不足 {gap:g} 分钟" if earliest and earliest > now
                          else f"当前不在{label}时段")
                note = f"{reason}，顺延至 {candidate:%H:%M:%S}"
        if not note:
            return None
        job["note"] = note
        self._save_day_if_changed(day, day_data)
        return {"ok": False, "status": job["status"], "units": 0, "message": note}

    def _run_job(self, job, day, day_data, plan):
        """执行并保证任何阶段异常都不会遗留永久 busy 状态。"""
        try:
            return self._run_job_impl(job, day, day_data, plan)
        except Exception as exc:       # noqa: BLE001
            log.exception("自动化作业生命周期异常：%s", job.get("key"))
            job["status"] = STATUS_FAILED
            job["finished_at"] = self._now().strftime("%Y-%m-%dT%H:%M:%S")
            try:
                with self._day_mutation_lock:
                    current, _ = self._current_day_job(day, day_data, job, finished=True)
                    self._save_day_if_changed(day, current)
            except Exception:          # noqa: BLE001
                log.exception("自动化故障状态写入失败：%s", job.get("key"))
            return {"ok": False, "units": 0, "status": STATUS_FAILED,
                    "message": "调度生命周期异常：%s" % exc, "artifacts": []}
        finally:
            with self._lock:
                self._running_job = None
                self._run_progress = None

    def _run_job_impl(self, job, day, day_data, plan):
        started = self._now()
        with self._day_mutation_lock:
            with self._lock:
                if self._paused or self._stop_event.is_set():
                    return {"ok": False, "status": STATUS_PLANNED, "units": 0,
                            "message": "调度已暂停或停止，保留待执行作业"}
            day_data, job = self._current_day_job(day, day_data, job)
            # Rebinding may find a completed/claimed slot, including an old
            # duplicate key. Never turn that receipt back into running.
            if job.get("status") != STATUS_PLANNED:
                return {"ok": False, "status": job.get("status"), "units": 0,
                        "message": "任务已结束或已被领取，未重复执行"}
            if (not job.get("manual") and job.get("planned_at")
                    and datetime.fromisoformat(job["planned_at"]) > started):
                return {"ok": False, "status": STATUS_PLANNED, "units": 0,
                        "message": "任务已重新排班，尚未到执行时间"}
            current_plan = store.load_plan()
            if independent.active(current_plan, job["type"]):
                # 计划刚刚被修改时，以新计划配置派发，旧配对不能指定发布目标。
                job.pop("paired_write_key", None)
                params = dict(current_plan["tasks"][job["type"]]["params"])
                if (job.get("params") or {}).get("is_last_of_day"):
                    params["is_last_of_day"] = True
                job["params"] = params
            blocked_pair = self._guard_paired_publish(
                started, day, job, day_data)
            if blocked_pair is not None:
                return blocked_pair
            blocked = self._publication_guard(started, job, day, day_data, current_plan)
            if blocked is not None:
                return blocked
            job["status"] = STATUS_RUNNING
            job["started_at"] = started.strftime("%Y-%m-%dT%H:%M:%S")
            with self._lock:
                self._running_job = dict(job)
                self._run_progress = {"text": "启动…", "pct": None}
            self._save_day_if_changed(day, day_data)
            claimed = next((item for item in store.load_day(day).get("schedule", [])
                            if item.get("key") == job.get("key")), None)
            if not claimed or claimed.get("status") != STATUS_RUNNING:
                self.pause("任务执行状态未能保存，已暂停以避免重复操作")
                return {"ok": False, "status": STATUS_NEEDS_HUMAN, "units": 0,
                        "message": "任务领取未持久化，未执行"}
            store.append_ledger({"day": day, "key": job["key"], "type": job["type"],
                                 "status": STATUS_RUNNING,
                                 "planned_at": job.get("planned_at"),
                                 "started_at": job["started_at"]})
        log.info("自动化执行：%s（计划 %s）", job["type"],
                 (job.get("planned_at") or "")[11:16])
        result = None
        try:
            result = self._execute(job, should_stop=self._should_stop,
                                   progress=self._on_progress)
        except BrowserBusy as exc:
            # 排队重来：浏览器被手动任务占用，不算失败（用户优先）
            nxt = (self._now() + timedelta(minutes=BUSY_RETRY_MINUTES))
            fixed_daily = (model.TASK_TYPES.get(job.get("type"), {})
                           .get("job_mode") == "fixed_daily")
            if independent.active(plan, job["type"]) and not job.get("manual"):
                nxt = independent.next_allowed(day, plan["tasks"][job["type"]], nxt)
            if nxt is None:
                job["status"] = STATUS_SKIPPED
                result = {"ok": False, "units": 0, "status": STATUS_SKIPPED,
                          "message": "浏览器被占用，今日任务时段已过", "artifacts": []}
            elif fixed_daily and nxt.date().isoformat() != day:
                # 每日反馈观测不能跨日补写：过了午夜应如实留下当日未采集，
                # 次日会生成新一天的固定责任。
                job["status"] = STATUS_SKIPPED
                job["note"] = (job.get("note") or "") + "（浏览器被占用，当日未采集）"
                result = {"ok": False, "units": 0, "status": STATUS_SKIPPED,
                          "message": "浏览器被占用，当日未采集", "artifacts": []}
            else:
                job["status"] = STATUS_PLANNED
                job["planned_at"] = nxt.replace(microsecond=0).isoformat()
                job["note"] = (job.get("note") or "") + "（浏览器被占用，顺延）"
                result = {"ok": False, "units": 0, "status": STATUS_PLANNED,
                          "message": str(exc), "artifacts": []}
        except NeedHuman as exc:
            job["status"] = STATUS_NEEDS_HUMAN
            result = {"ok": False, "units": 0, "status": STATUS_NEEDS_HUMAN,
                      "message": str(exc), "artifacts": []}
            if plan.get("notify_on_needs_human", True):
                self.pause(reason=str(exc))
        except Exception as exc:       # noqa: BLE001
            log.exception("自动化作业异常：%s", job["key"])
            job["status"] = STATUS_FAILED
            result = {"ok": False, "units": 0, "status": STATUS_FAILED,
                      "message": str(exc), "artifacts": []}
        try:
            with self._day_mutation_lock:
                day_data, job = self._current_day_job(day, day_data, job, finished=True)
                if not isinstance(result, dict):
                    raise TypeError("执行器未返回结果字典")
                finished = self._now()
                job["finished_at"] = finished.strftime("%Y-%m-%dT%H:%M:%S")
                final_status = result.get("status") or (STATUS_DONE if result.get("ok")
                                                       else STATUS_FAILED)
                if job["status"] not in (STATUS_PLANNED, STATUS_NEEDS_HUMAN):
                    job["status"] = final_status
                if final_status == STATUS_PLANNED:      # 排队顺延：保留原因，等下一轮
                    job["note"] = ((job.get("note") or "") + " "
                                   + (result.get("message") or ""))[:200]
                else:
                    job["note"] = (result.get("message") or job.get("note") or "")[:200]
                if (job.get("type") == "full_chain"
                        and job.get("status") == STATUS_DONE
                        and result.get("qid")):
                    produced = str(result.get("qid") or "").strip()
                    if produced:
                        job["produced_qid"] = produced
                        self._bind_pair_qid(day_data.get("schedule") or [],
                                            job.get("key"), produced)
                store.append_ledger({
                    "day": day, "key": job["key"], "type": job["type"],
                    "status": job["status"], "planned_at": job.get("planned_at"),
                    "started_at": job["started_at"], "finished_at": job["finished_at"],
                    "units": int(result.get("units") or 0),
                    "message": result.get("message") or "",
                    "artifacts": result.get("artifacts") or [],
                    "dry_run": bool(job.get("dry_run")),
                })
                self._ledgered_keys.add(job.get("key") or "")
                before = self._fails.get(job["type"], 0)
                # 实际取消应是 skipped，既不累积失败，也绝不安排补位。
                if result.get("retry_without_failure"):
                    self._fails[job["type"]] = 0
                    before = 0
                else:
                    self._update_failures(
                        job["type"], job["status"], plan, day_data, day, job,
                        no_retry=bool(result.get("no_retry")),
                    )
                # 失败补位只能在熔断尚未开启且非禁止重试类故障（如网页超时/限额/服务繁忙）时创建。
                if (job["status"] == STATUS_FAILED and not result.get("no_retry")
                        and before + 1 < CIRCUIT_BREAK_AFTER
                        and not self._circuit_open(job["type"], day_data, self._now())
                        and planner.plan_retry(self._now(), plan, day_data, job,
                                               RETRY_DELAY_MINUTES)):
                    self._push_notice("info", "%s 失败，已安排 %d 分钟后补位一次"
                                      % (job["type"], RETRY_DELAY_MINUTES))
                self._save_day_if_changed(day, day_data)
                if job["status"] == STATUS_DONE:
                    self._push_notice("info", "%s 完成：%s" % (job["type"],
                                      (result.get("message") or "")[:80]))
                elif job["status"] == STATUS_FAILED:
                    self._push_notice("warn", "%s 失败：%s" % (job["type"],
                                      (result.get("message") or "")[:80]))
                return result
        except Exception as exc:       # noqa: BLE001
            # 收尾也必须释放 busy 状态；否则一次异常会永久阻塞后续调度。
            log.exception("自动化作业收尾异常：%s", job.get("key"))
            job["status"] = STATUS_FAILED
            job["finished_at"] = self._now().strftime("%Y-%m-%dT%H:%M:%S")
            safe_result = {"ok": False, "units": 0, "status": STATUS_FAILED,
                           "message": "调度收尾异常：%s" % exc, "artifacts": []}
            with self._day_mutation_lock:
                current, _ = self._current_day_job(day, day_data, job, finished=True)
                self._save_day_if_changed(day, current)
            return safe_result
        finally:
            with self._lock:
                self._running_job = None
                self._run_progress = None

    def _update_failures(self, task_type, status, plan, day_data=None, day="",
                         failed_job=None, no_retry=False):
        """成功清零；连续技术失败到阈值 → 当日熔断，绝不修改用户计划。"""
        if status == STATUS_DONE:
            self._fails[task_type] = 0
            return
        if status not in (STATUS_FAILED, STATUS_NEEDS_HUMAN):
            return
        n = self._fails.get(task_type, 0) + 1
        self._fails[task_type] = n
        if n >= CIRCUIT_BREAK_AFTER:
            from automation.model import task_label
            day = day or self._now().strftime("%Y-%m-%d")
            day_data = day_data if day_data is not None else store.load_day(day)
            until = self._now() + timedelta(minutes=CIRCUIT_COOLDOWN_MINUTES)
            breakers = self._breaker_records(day_data)
            day_data["circuit_breakers"] = breakers
            last_failed = dict(failed_job or {})
            # 只保存计划器恢复所需的字段，避免把运行中临时状态/大对象带进日文件。
            last_failed = {k: last_failed.get(k) for k in
                           ("key", "type", "params", "units", "dry_run", "manual")}
            if no_retry:
                last_failed["no_retry"] = True
            breakers[task_type] = {"failed_count": n,
                                   "opened_at": self._now().replace(microsecond=0).isoformat(),
                                   "until": until.replace(microsecond=0).isoformat(),
                                   "last_failed_job": last_failed}
            self._save_day_if_changed(day, day_data)
            self._fails[task_type] = 0
            self._push_notice("error", "%s 连续失败 %d 次，已临时熔断至 %s；计划保持开启，可手动重试"
                              % (task_label(task_type), CIRCUIT_BREAK_AFTER,
                                 until.strftime("%H:%M")))

    # ---------------- 手动干预 ----------------

    def run_now(self, task_type="", dry_run=False):
        """立即执行：把队首（或指定类型的下一个）作业提前到现在。

        dry_run=True → 只演练（当前仅发布草稿支持：不点发布按钮），
        用于用户首次验证链路，避免不可逆动作。
        """
        # A manual request reads, changes and saves one day snapshot.  Serialise
        # that short transaction without blocking stop/progress or browser work.
        with self._day_mutation_lock:
            return self._run_now_locked(task_type, dry_run)

    def _run_now_locked(self, task_type="", dry_run=False):
        """Implementation of run_now; caller holds _day_mutation_lock."""
        now = self._now()
        day = now.strftime("%Y-%m-%d")
        if task_type:
            self._clear_circuit_breakers(day, task_type)
        plan = store.load_plan()
        day_data = store.load_day(day)
        day_data = planner.materialize_day(now, plan, day_data,
                                           store.done_counts(day))
        target = None
        for job in day_data.get("schedule", []):
            if job.get("status") != STATUS_PLANNED or not job.get("planned_at"):
                continue
            if task_type and job.get("type") != task_type:
                continue
            if target is None or job["planned_at"] < target["planned_at"]:
                target = job
        if target is None and dry_run:
            # 演练要能「先验证再启用」：发布草稿没启用/配额用完时，
            # 也要能造一个一次性演练作业（units=0 → 不占配额，只是个探路者）。
            task_type = task_type or "publish_drafts"
            if task_type != "publish_drafts":
                return {"ok": False, "message": "该任务类型暂不支持演练"}
            seq = len([j for j in day_data.get("schedule", [])
                       if ":rehearsal:" in str(j.get("key") or "")])
            target = {"key": model.job_key(task_type, day, "rehearsal", seq),
                      "type": task_type, "planned_at": "",
                      "status": STATUS_PLANNED, "units": 0,
                      "params": {}, "note": ""}
            day_data.setdefault("schedule", []).append(target)
        if target is None:
            return {"ok": False, "message": "没有可提前执行的作业（配额已用完或该任务未启用）"}
        target["planned_at"] = (now + timedelta(seconds=3)).replace(microsecond=0).isoformat()
        target["manual"] = True          # 手动：时段外也照做（用户明确要求现在执行）
        if dry_run:
            target["dry_run"] = True
            target["note"] = (target.get("note") or "") + "（演练：不会真的发布）"
        else:
            target["note"] = (target.get("note") or "") + "（手动立即执行）"
        self._save_day_if_changed(day, day_data)
        not_enabled = not plan.get("enabled")
        if not_enabled:
            # 未开启时也要真把这一次跑掉：tick 线程只在 start()/启动恢复时
            # 存在，没有线程 = 作业永远停在「待执行」。这里只补线程，不启用
            # 自动排班（enabled 仍为 false，_tick 只认手动作业）。
            self._ensure_thread()
        outside = "" if planner.window_open(now, plan) else "（当前不在运行时段，手动执行照做）"
        self._push_notice("info", "已安排立即执行：%s%s%s%s"
                          % (target["type"], "（演练）" if dry_run else "",
                             outside,
                             "（自动化未开启：只做这一次，不启动自动排班）"
                             if not_enabled else ""))
        return {"ok": True, "job": target, "outside_window": bool(outside)}

    # ---------------- 状态（给 UI） ----------------

    def status(self):
        now = self._now()
        day = now.strftime("%Y-%m-%d")
        plan = store.load_plan()
        day_data = store.load_day(day)
        day_data = planner.materialize_day(now, plan, day_data,
                                           store.done_counts(day))
        summary = planner.summarize(now, plan, day_data)
        with self._lock:
            running = dict(self._running_job) if self._running_job else None
            progress = dict(self._run_progress) if self._run_progress else None
            paused = self._paused
            reason = self._pause_reason
            notices = list(self._notices)[-20:]
            fails = dict(self._fails)
        breakers = {}
        for task_type, detail in self._breaker_records(day_data).items():
            if not isinstance(detail, dict):
                continue
            try:
                if datetime.fromisoformat(detail.get("until") or "") > now:
                    breakers[task_type] = {
                        "until": detail.get("until"),
                        "opened_at": detail.get("opened_at"),
                        "failed_count": int(detail.get("failed_count") or 0),
                    }
            except (TypeError, ValueError):
                continue
        try:
            from webui.browser_tasks import browser_busy
            busy = browser_busy()
        except Exception:              # noqa: BLE001
            busy = []
        # 进度事实（线上校核快照）：界面直接渲染，不再自己拼业务口径。
        # 读不到就返回 ok=False，界面隐藏该行——**不显示可能过期的本地数字**。
        try:
            from webui import site_progress
            sp = site_progress.status_payload(day)
            snap = sp.get("snapshot") or {}
            age = None
            if sp.get("ok"):
                from datetime import datetime as _dt
                try:
                    age = (_dt.now()
                           - _dt.fromisoformat(snap.get("at") or "")).total_seconds() / 60.0
                except (TypeError, ValueError):
                    age = None
            sp["age_minutes"] = age
        except Exception as exc:       # noqa: BLE001 校核状态不该拖垮状态接口
            log.debug("站点进度状态组装失败：%s", exc)
            sp = {"ok": False, "snapshot": None, "reconcile": []}
        try:
            from core import route_metrics
            route_stats = route_metrics.get_summary(days=7, day=day, now=now)
        except Exception as exc:       # noqa: BLE001 统计状态不该拖垮自动化接口
            log.debug("路由统计组装失败：%s", exc)
            route_stats = {}
        return {
            "now": now.strftime("%Y-%m-%dT%H:%M:%S"),
            "plan": plan,
            "time_presets": model.TIME_PRESETS,
            "today_caps": day_data.get("today_caps", {}),
            "enabled": bool(plan.get("enabled")),
            "paused": paused,
            "pause_reason": reason,
            "running": running,
            "progress": progress,
            "summary": summary,
            "schedule": day_data.get("schedule", []),
            "counters": day_data.get("counters") or {},
            "ledger": store.load_ledger(day)[-40:],
            "notices": notices,
            "fails": fails,
            # {task_type: {until, opened_at, failed_count}}；均为本地 ISO 时间。
            # 用户计划开关不受技术熔断影响，UI 可显示「冷却至」并提供立即执行重试。
            "circuit_breakers": breakers,
            "browser_busy": busy,
            "notes": day_data.get("notes") or [],
            # 线上进度事实（校核快照）：UI 只渲染，不自己算
            "site_progress": sp,
            # 轻量化路由/发信/登录统计（UI 展示：网页路由、事件细分、发信、登录触发）
            "route_stats": route_stats,
            # 单次任务轴 + 两张详情卡的数据（UI 用；缺数据时返回空结构不报错）
            "single": _single_axis_payload(day, day_data, plan, now=now),
        }


def _single_axis_payload(day, day_data, plan=None, now=None):
    """「单次任务轴」+ 详情卡的数据（UI 只做渲染，不再自己拼业务）。

    组成：
      axis   —— 当天所有单次任务（axis=single）的作业：阶段号、计划时间、状态、说明；
      checkin—— 打卡卡：当期活动、最近一次读取时间、各项达成情况、补做记录；
      replies—— 回复卡：当天挑选/回复明细、过滤统计、是否演练。
    """
    from automation.model import TASK_TYPES
    plan = plan or store.load_plan()
    axis = []
    for job in day_data.get("schedule") or []:
        meta = TASK_TYPES.get(job.get("type")) or {}
        if meta.get("axis") != "single":
            continue
        cfg = (plan.get("tasks") or {}).get(job.get("type")) or {}
        axis.append({
            # 该任务的运行时段（单次任务轴要画和主时间轴一样的「时段底」）
            "window": cfg.get("window") or meta.get("default_window") or {},
            "type": job.get("type"),
            "label": meta.get("label") or job.get("type"),
            "unit": meta.get("unit") or "",
            "stage": meta.get("single_stage") or 0,
            "job_mode": meta.get("job_mode") or "",
            "at": cfg.get("at") or meta.get("default_at") or "",
            "planned_at": job.get("planned_at") or "",
            "status": job.get("status") or "",
            "units": int(job.get("units") or 0),
            "note": job.get("note") or "",
            "dry_run": bool(job.get("dry_run")),
            "manual": bool(job.get("manual")),
        })
    axis.sort(key=lambda x: (x["stage"], x["planned_at"] or "~"))
    return {"axis": axis,
            "checkin": _checkin_detail(now=now),
            "replies": _reply_detail(day)}


def _checkin_detail(now=None):
    """打卡详情（读 core.checkin 的当日快照；读不到就返回空壳）。

    ★ 读之前先做一次**台账追溯**：今天真的发出去了的评论，即使打卡页统计还没
    跟上，也要显示成达成（2026-10-01 用户反馈的显示 bug）。只补不删；
      状态接口只做内存投影，不回写打卡快照，避免与真实任务争写。
    """
    try:
        from core import checkin
        state = checkin.load_state(now=now)
        healed = checkin.heal_from_ledger(state, now=now)
        if healed:
            summary = checkin.summary(state)
            checkin.set_result(state, summary["ok"], summary["line"], now=now)
            log.info("打卡台账追溯补记：%s", healed)
        return {
            "date": state.get("date") or "",
            "campaign": state.get("campaign_title") or "",
            "campaign_url": state.get("campaign_url") or "",
            "checked_at": state.get("checked_at") or "",
            "tasks": state.get("tasks") or {},
            "done": state.get("done") or {},
            "notes": (state.get("notes") or [])[-10:],
            "tried": (state.get("tried") or [])[-10:],
            "result": state.get("result") or {},
            "line": (checkin.summary(state) or {}).get("line") or "",
            "pending": checkin.pending_kinds(state),
        }
    except Exception as exc:                # noqa: BLE001
        log.debug("打卡详情组装失败：%s", exc)
        return {"tasks": {}, "done": {}, "pending": [], "line": ""}


def _reply_detail(day):
    """回复详情（当天台账 + 最近一次运行的抓取/过滤统计）。"""
    try:
        from core import checkin
        rows = [r for r in checkin.load_replies()
                if str(r.get("at") or "").startswith(day)]
        runs = checkin.load_reply_runs(day)
        return {
            "today": [{
                "author": r.get("author") or "",
                "comment": r.get("comment") or "",
                "reply": r.get("reply") or "",
                "question": r.get("question") or "",
                "answer_url": r.get("answer_url") or "",
                "sent": bool(r.get("sent")),
                "dry_run": bool(r.get("dry_run")),
                "failed": bool(r.get("failed")),
                "issues": r.get("issues") or [],
                "at": r.get("at") or "",
            } for r in rows[-20:]],
            "last_run": runs[-1] if runs else {},
        }
    except Exception as exc:                # noqa: BLE001
        log.debug("回复详情组装失败：%s", exc)
        return {"today": [], "last_run": {}}


_scheduler = None
_scheduler_lock = threading.Lock()


def get_scheduler():
    """进程内单例（webui 侧共用；测试可自行 new 一个注入时钟）。"""
    global _scheduler
    with _scheduler_lock:
        if _scheduler is None:
            _scheduler = AutomationScheduler()
        return _scheduler
