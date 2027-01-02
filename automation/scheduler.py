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
from automation.model import (
    STATUS_DONE, STATUS_FAILED, STATUS_NEEDS_HUMAN, STATUS_PLANNED,
    STATUS_RUNNING, STATUS_SKIPPED, job_result,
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
        store.set_enabled(True)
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
        store.set_enabled(False)
        with self._lock:
            self._restart_requested = False
            self._stop_event.set()
        if cancel_running and self._running_job:
            try:
                from workflows.runner import runner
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

    def _tick(self):
        # Only planning touches the shared day transaction. Browser execution
        # stays outside this lock so run_now/resume/stop remain responsive.
        with self._day_mutation_lock:
            selected = self._prepare_tick()
        if selected:
            self._run_job(*selected)

    @staticmethod
    def _plan_day(now, plan, day_data):
        day = now.date().isoformat()
        if not independent.active(plan):
            return planner.materialize_day(now, plan, day_data, store.done_counts(day))
        stock, total = store.draft_inventory(day, day_data)
        return planner.materialize_day(now, plan, day_data, store.done_counts(day),
                                       stock=stock, total=total)

    def _prepare_tick(self):
        """关闭自动化时仍执行排好的手动作业，不补排、不恢复、不做时段收尾。"""
        with self._lock:
            if self._paused or self._running_job:
                return None
        now = self._now()
        day = now.date().isoformat()
        plan = store.load_plan()
        day_data = store.load_day(day)
        self._expire_circuit_breakers(day, day_data, now, plan)
        enabled = plan.get("enabled")
        in_window = False
        if enabled:
            # 先恢复同一条中断的快照任务，再按当日台账补排，避免生成第二条。
            self._recover_interrupted_feedback_refresh(now, plan, day, day_data)
            day_data = self._plan_day(now, plan, day_data)
            for job in day_data["schedule"]:
                if job.get("status") == STATUS_PLANNED:
                    self._pair_guard(now, job, day_data["schedule"])
            day_data = planner.apply_catch_up(now, plan, day_data)
            self._ledger_skips(now, day, day_data)
            self._save_day_if_changed(day, day_data)
            in_window = planner.window_open(now, plan)
            if not in_window and now > planner.window_bounds(day, plan)[1]:
                self._close_out_day(now, plan, day, day_data)

        for job in planner.due_jobs(now, day_data, plan):
            task = job.get("type")
            fixed = model.TASK_TYPES.get(task, {}).get("job_mode") == "fixed_daily"
            if not (job.get("manual") or in_window or (enabled and fixed)):
                continue
            if not job.get("dry_run") and self._circuit_open(task, day_data, now):
                continue
            if plan.get("pause_when_user_busy"):
                from workflows.browser_tasks import browser_busy
                if browser_busy():
                    return None
            return job, day, day_data, plan
        return None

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
            self._ledgered_keys = {r["key"] for r in store.load_ledger(day)
                                   if r.get("key") and r.get("status") not in (STATUS_PLANNED, STATUS_RUNNING)}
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
        schedule = [j for j in day_data.get("schedule", []) if not j.get("manual")]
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
        if key != self._last_day_hash or not store.day_file(day).exists():
            if store.save_day(day, day_data) is False:
                return False
            self._last_day_hash = key
        return True

    def _current_day_job(self, day, day_data, job, *, finished=False):
        """在日计划锁内合并结果。领取前已被移除的旧任务不能重新入队。"""
        current = (store.load_day(day) if store.day_file(day).exists()
                   else copy.deepcopy(day_data))
        schedule = current.setdefault("schedule", [])
        current_job = next((item for item in schedule
                            if item.get("key") == job.get("key")), None)
        if current_job is None:
            if not finished:
                return current, None
            current_job = dict(job)
            schedule.append(current_job)
        elif finished:
            for key in ("status", "started_at", "finished_at", "note",
                        "planned_at", "produced_qid", "paired_write_key", "not_before"):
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

    @classmethod
    def _circuit_open(cls, task_type, day_data, now):
        detail = cls._breaker_records(day_data).get(task_type)
        try:
            return isinstance(detail, dict) and datetime.fromisoformat(detail.get("until")) > now
        except (TypeError, ValueError):
            return False  # 旧文件中的无效冷却时间不能永久锁住任务。

    def _expire_circuit_breakers(self, day, day_data, now, plan=None):
        expired = [task for task in self._breaker_records(day_data)
                   if not self._circuit_open(task, day_data, now)]
        return self._release_breakers(day, day_data, now, plan, expired)

    def _clear_circuit_breakers(self, day, task_type=""):
        """用户显式开始、继续或提前执行时，可解除指定任务的熔断。"""
        with self._day_mutation_lock:
            day_data = store.load_day(day)
            tasks = [task for task in self._breaker_records(day_data)
                     if not task_type or task == task_type]
            if not self._release_breakers(day, day_data, self._now(), store.load_plan(), tasks):
                return False
            if task_type:
                self._fails[task_type] = 0
            else:
                self._fails.clear()
            label = task_type or "全部任务"
            self._push_notice("info", f"{label} 的技术熔断已按用户请求解除，允许重试")
            return True

    def _release_breakers(self, day, day_data, now, plan, tasks):
        if not tasks:
            return False
        breakers = self._breaker_records(day_data)
        for task in tasks:
            detail = breakers.pop(task)
            if plan is not None:
                self._schedule_circuit_probe(now, plan, day_data, detail)
        if not breakers:
            day_data.pop("circuit_breakers", None)
        self._save_day_if_changed(day, day_data)
        return True

    @staticmethod
    def _schedule_circuit_probe(now, plan, day_data, detail):
        """冷却后只探测一次，沿用普通补位的配额、演练和窗口限制。"""
        failed = detail.get("last_failed_job") if isinstance(detail, dict) else None
        if not model.retry_allowed(failed):
            return False
        task = failed.get("type")
        if not isinstance(task, str) or not (plan.get("tasks", {}).get(task) or {}).get("enabled"):
            return False
        return planner.plan_retry(now, plan, day_data, failed, RETRY_DELAY_MINUTES, probe=True)

    def _on_progress(self, st):
        with self._lock:
            self._run_progress = dict(st.get("progress") or {}) or {
                "text": st.get("message") or "", "pct": None}

    # ---------------- 先写后发配对保护 ----------------

    @staticmethod
    def _pair_guard(now, job, schedule):
        """排班和执行前共用同一配对判断。撰写失败不能改发库存里的旧稿。"""
        write = planner.paired_write(job, schedule)
        if write is None:
            return None
        if write.get("status") == STATUS_DONE:
            qid = write.get("produced_qid")
            if qid:
                job["params"] = {**(job.get("params") or {}), "qid": str(qid)}
            return None
        if write.get("status") in (STATUS_PLANNED, STATUS_RUNNING):
            return job_result(STATUS_PLANNED, "配对的撰写尚未完成，暂不发布")
        job.update(status=STATUS_SKIPPED, units=0, note=planner.PAIR_FAILED_SKIP_NOTE,
                   finished_at=now.replace(microsecond=0).isoformat())
        return job_result(STATUS_SKIPPED, job["note"])

    def _publication_guard(self, now, job, day, day_data, plan):
        """派发前以最新回执核对配额和间隔。手动执行不受窗口约束，仍遵守实际配额。"""
        task = job.get("type")
        separate = independent.active(plan, task)
        if job.get("dry_run") or (task != "publish_drafts" and not separate):
            return None
        cfg = plan["tasks"][task]
        label = "发布" if task == "publish_drafts" else "创作"
        done = max(int(store.done_counts(day).get(task) or 0),
                   int((day_data.get("counters") or {}).get(task) or 0))
        cap = independent.daily_cap(day, plan, task)
        status = STATUS_SKIPPED
        if not cfg.get("enabled") and not job.get("manual"):
            note = f"{label}任务已停用，执行前拦截"
        elif done >= cap:
            note = f"今日{label}配额已满（已完成 {done}/{cap}），执行前拦截"
        else:
            receipts = store.load_ledger(day) + day_data.get("schedule", [])
            times = (model.job_time(r) for r in receipts if r.get("type") == task
                     and r.get("status") == STATUS_DONE and not r.get("dry_run"))
            latest = max(filter(None, times), default=None)
            gap = float(cfg.get("min_gap_minutes") or plan.get("min_gap_minutes") or 60)
            earliest = latest + timedelta(minutes=gap) if latest else now
            candidate = max(now, earliest)
            if separate and not job.get("manual"):
                candidate = independent.next_allowed(day, cfg, candidate)
            if candidate == now:
                return None
            if candidate is None or candidate > planner.window_bounds(day, plan, cfg)[1]:
                note = f"超出今日时段，{label}已跳过"
            else:
                status = STATUS_PLANNED
                job["planned_at"] = candidate.replace(microsecond=0).isoformat()
                if separate:
                    job["not_before"] = job["planned_at"]
                reason = (f"距上次实际{label}不足 {gap:g} 分钟" if earliest > now
                          else f"当前不在{label}时段")
                note = f"{reason}，顺延至 {candidate:%H:%M:%S}"
        job.update(status=status, note=note)
        if status == STATUS_SKIPPED:
            job["finished_at"] = now.replace(microsecond=0).isoformat()
        return job_result(status, note)

    def _run_job(self, job, day, day_data, plan):
        """领取及收尾分别合并最新日计划，浏览器运行期间允许用户排入新任务。"""
        owns_job = False
        try:
            with self._day_mutation_lock:
                with self._lock:
                    if self._paused or self._stop_event.is_set() or self._running_job:
                        return job_result(STATUS_PLANNED, "调度已暂停、停止或正忙，保留待执行作业")
                started = self._now()
                day_data, job = self._current_day_job(day, day_data, job)
                if job is None:
                    return job_result(STATUS_SKIPPED, "任务已被移出今日计划，未执行")
                blocked = self._dispatch_guard(started, day, day_data, job)
                if blocked is not None:
                    return blocked
                owns_job = True
                if not self._claim_job(started, day, day_data, job):
                    self.pause("任务执行状态未能保存，已暂停以避免重复操作")
                    return job_result(STATUS_NEEDS_HUMAN, "任务领取未持久化，未执行")

            result = self._execute_claimed(job, day, plan)
            with self._day_mutation_lock:
                day_data, job = self._current_day_job(day, day_data, job, finished=True)
                self._finish_job(day, day_data, job, plan, result)
                return result
        except Exception as exc:       # noqa: BLE001
            log.exception("自动化作业生命周期异常：%s", job.get("key"))
            job.update(status=STATUS_FAILED, finished_at=self._now().replace(microsecond=0).isoformat())
            try:
                with self._day_mutation_lock:
                    current, _ = self._current_day_job(day, day_data, job, finished=True)
                    self._save_day_if_changed(day, current)
            except Exception:          # noqa: BLE001
                log.exception("自动化故障状态写入失败：%s", job.get("key"))
            return job_result(STATUS_FAILED, "调度生命周期异常：%s" % exc)
        finally:
            if owns_job:
                with self._lock:
                    self._running_job = self._run_progress = None

    def _dispatch_guard(self, now, day, day_data, job):
        """被选中后可能已经被领取、改期、重排或停用，以落盘的最新状态为准。"""
        if job.get("status") != STATUS_PLANNED:
            return job_result(job.get("status"), "任务已结束或已被领取，未重复执行", ok=False)
        if job.get("stock_wait") and not job.get("manual"):
            return job_result(STATUS_PLANNED, "库存已变化，等待重新安排")
        if (not job.get("manual") and job.get("planned_at")
                and datetime.fromisoformat(job["planned_at"]) > now):
            return job_result(STATUS_PLANNED, "任务已重新排班，尚未到执行时间")
        current_plan = store.load_plan()
        if independent.active(current_plan, job["type"]):
            job.pop("paired_write_key", None)
            params = dict(current_plan["tasks"][job["type"]]["params"])
            if (job.get("params") or {}).get("is_last_of_day"):
                params["is_last_of_day"] = True
            job["params"] = params
        blocked = (self._pair_guard(now, job, day_data["schedule"])
                   or self._publication_guard(now, job, day, day_data, current_plan))
        if (not blocked and job["type"] == "publish_drafts" and independent.active(current_plan)
                and not job.get("manual") and not job.get("dry_run")):
            # 选中到领取之间，稿件可能刚被修改、发布或转入待核实。
            available, _ = store.draft_inventory(day, day_data)
            if not available:
                job.update(stock_wait=True, planned_at="", note="等待合格稿，保留当日发布名额")
                day_data["draft_stock"] = None
                blocked = job_result(STATUS_PLANNED, job["note"])
        if blocked:
            self._ledger_skips(now, day, day_data)
            self._save_day_if_changed(day, day_data)
        return blocked

    def _claim_job(self, now, day, day_data, job):
        """不可逆操作前须读回本次领取记录，写盘失败不可继续。"""
        job.update(status=STATUS_RUNNING, started_at=now.replace(microsecond=0).isoformat())
        with self._lock:
            self._running_job = dict(job)
            self._run_progress = {"text": "启动…", "pct": None}
        if not self._save_day_if_changed(day, day_data):
            return False
        if not any(item.get("key") == job["key"] and item.get("status") == STATUS_RUNNING
                   for item in store.load_day(day).get("schedule", [])):
            return False
        store.append_ledger({"day": day, "key": job["key"], "type": job["type"],
                             "status": STATUS_RUNNING, "dry_run": bool(job.get("dry_run")),
                             "planned_at": job.get("planned_at"), "started_at": job["started_at"]})
        return True

    def _execute_claimed(self, job, day, plan):
        log.info("自动化执行：%s（计划 %s）", job["type"], (job.get("planned_at") or "")[11:16])
        try:
            return self._execute(job, should_stop=self._should_stop, progress=self._on_progress)
        except BrowserBusy as exc:
            nxt = self._now() + timedelta(minutes=BUSY_RETRY_MINUTES)
            if independent.active(plan, job["type"]) and not job.get("manual"):
                nxt = independent.next_allowed(day, plan["tasks"][job["type"]], nxt)
            if nxt is None:
                return job_result(STATUS_SKIPPED, "浏览器被占用，今日任务时段已过")
            if nxt.date().isoformat() != day and model.TASK_TYPES[job["type"]].get("job_mode") == "fixed_daily":
                return job_result(STATUS_SKIPPED, "浏览器被占用，当日未采集")
            job["planned_at"] = nxt.replace(microsecond=0).isoformat()
            if independent.active(plan, job["type"]):
                job["not_before"] = job["planned_at"]
            job["note"] = (job.get("note") or "") + "（浏览器被占用，顺延）"
            return job_result(STATUS_PLANNED, str(exc))
        except NeedHuman as exc:
            if plan.get("notify_on_needs_human", True):
                self.pause(reason=str(exc))
            return job_result(STATUS_NEEDS_HUMAN, str(exc))
        except Exception as exc:       # noqa: BLE001
            log.exception("自动化作业异常：%s", job["key"])
            return job_result(STATUS_FAILED, str(exc))

    def _finish_job(self, day, day_data, job, plan, result):
        if not isinstance(result, dict):
            raise TypeError("执行器未返回结果字典")
        now = self._now()
        task = job["type"]
        status = result.get("status") or (STATUS_DONE if result.get("ok") else STATUS_FAILED)
        message = result.get("message") or ""
        if (status == STATUS_SKIPPED and independent.active(plan, task)
                and not (job.get("manual") or job.get("dry_run") or result.get("no_retry"))):
            # 站点确认没有可发稿或库位。原班次退回等待，不生成失败重试，不重复探测同一批空稿。
            if task == "publish_drafts" and "empty_drafts" in result:
                day_data.setdefault("missing_drafts", {}).update(result["empty_drafts"])
                status = STATUS_PLANNED
            elif task == "full_chain" and result.get("stock_full"):
                day_data["stock_full"] = {"at": now.isoformat(timespec="seconds"), "count": plan["stock_limit"]}
                status = STATUS_PLANNED
            if status == STATUS_PLANNED:
                job.update(stock_wait=True, planned_at="", note="")
                day_data["draft_stock"] = None
        previous = job.get("note") or ""
        note = previous + " " + message if status == STATUS_PLANNED else message or previous
        job.update(status=status, finished_at=now.replace(microsecond=0).isoformat(), note=note[:200])
        produced = str(result.get("qid") or "").strip()
        if task == "full_chain" and status == STATUS_DONE and produced:
            job["produced_qid"] = produced
            for pub in day_data["schedule"]:
                if (pub.get("type") == "publish_drafts" and pub.get("status") == STATUS_PLANNED
                        and pub.get("paired_write_key") == job["key"]):
                    pub["params"] = {**(pub.get("params") or {}), "qid": produced}
        receipt = {k: job[k] for k in ("key", "type", "status", "planned_at", "started_at",
                                       "finished_at", "produced_qid") if k in job}
        for field in ("no_retry", "publication_rejected"):
            if result.get(field):
                receipt[field] = True
        store.append_ledger({
            **receipt, "day": day, "dry_run": bool(job.get("dry_run")), "message": message,
            "units": 0 if job.get("dry_run") else int(result.get("units") or 0),
            "artifacts": result.get("artifacts") or [],
        })
        if status != STATUS_PLANNED:
            self._ledgered_keys.add(job["key"])
        if not job.get("dry_run"):
            self._retry_if_needed(now, day, day_data, job, plan, result)
        self._save_day_if_changed(day, day_data)
        if status == STATUS_DONE:
            self._push_notice("info", f"{task} 完成：{message[:80]}")
        elif status == STATUS_FAILED:
            self._push_notice("warn", f"{task} 失败：{message[:80]}")

    def _retry_if_needed(self, now, day, day_data, job, plan, result):
        task = job["type"]
        no_retry = bool(result.get("no_retry"))
        if result.get("retry_without_failure"):
            self._fails[task] = 0
        else:
            self._update_failures(task, job["status"], plan, day_data, day, job, no_retry=no_retry)
        if (job["status"] == STATUS_FAILED and not no_retry
                and not self._circuit_open(task, day_data, now)
                and planner.plan_retry(now, plan, day_data, job, RETRY_DELAY_MINUTES)):
            self._push_notice("info", f"{task} 失败，已安排 {RETRY_DELAY_MINUTES} 分钟后补位一次")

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
        """演练使用独立的零配额作业，不能挪用正式发布槽或解除正式任务的熔断。"""
        if dry_run:
            task_type = task_type or "publish_drafts"
            if task_type != "publish_drafts":
                return {"ok": False, "message": "该任务类型暂不支持演练"}
        now = self._now()
        day = now.date().isoformat()
        if task_type and not dry_run:
            self._clear_circuit_breakers(day, task_type)
        plan = store.load_plan()
        day_data = store.load_day(day)
        # 已有今天的有效排班时，演练只追加自己的任务，不借机刷新或挪动正式班次。
        if not dry_run or not day_data["schedule"] or day_data.get("plan_hash") != planner.plan_fingerprint(plan):
            day_data = self._plan_day(now, plan, day_data)
        schedule = day_data["schedule"]
        when = now + timedelta(seconds=3)
        if dry_run:
            key = next(model.slot_keys(day, task_type, schedule, 0, kind="rehearsal"))
            target = model.scheduled_job(task_type, key, when, plan["tasks"][task_type]["params"],
                                         note="（演练：不会真的发布）", units=0)
            target["dry_run"] = True
            schedule.append(target)
        else:
            candidates = (job for job in schedule if job.get("status") == STATUS_PLANNED
                          and (job.get("planned_at") or (task_type and job.get("stock_wait")))
                          and not job.get("dry_run")
                          and (not task_type or job.get("type") == task_type))
            target = min(candidates, key=lambda job: job["planned_at"] or "9999", default=None)
            if target is None:
                return {"ok": False, "message": "没有可提前执行的作业（配额已用完或该任务未启用）"}
            target["planned_at"] = when.replace(microsecond=0).isoformat()
            target.pop("stock_wait", None)
            target["note"] = (target.get("note") or "") + "（手动立即执行）"
        target["manual"] = True
        if not self._save_day_if_changed(day, day_data):
            return {"ok": False, "message": "立即执行请求未能保存，未安排执行"}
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
        day_data = self._plan_day(now, plan, day_data)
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
            if self._circuit_open(task_type, day_data, now):
                try:
                    count = int(detail.get("failed_count") or 0)
                except (TypeError, ValueError, OverflowError):
                    count = 0
                breakers[task_type] = {"until": detail.get("until"), "opened_at": detail.get("opened_at"),
                                       "failed_count": count}
        try:
            from workflows.browser_tasks import browser_busy
            busy = browser_busy()
        except Exception:              # noqa: BLE001
            busy = []
        # 进度事实（线上校核快照）：界面直接渲染，不再自己拼业务口径。
        # 读不到就返回 ok=False，界面隐藏该行——**不显示可能过期的本地数字**。
        try:
            from workflows.creator import site_progress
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
            "ledger": store.load_ledger(day, limit=40),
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
