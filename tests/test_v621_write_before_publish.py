# -*- coding: utf-8 -*-
"""v6.2.1 回归：先写后发配对排班 + DeepSeek V4 思考预算加固。"""

import contextlib
import io
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

# 提前导入浏览器层，避免 DATA_ROOT 重定向后首次导入 config 失败
import applications.zhihu_story.browser_adapter  # noqa: F401
import web_drivers.browser_pool  # noqa: F401

import config
import llm_client
import story_scoring
from automation import executor, planner, store
from automation.model import (
    DEFAULT_PLAN, TASK_PRIORITY, TASK_TYPES, normalize_plan,
)
from automation.scheduler import AutomationScheduler
from core import paths


def _pair_plan(*, pair=True, fc_cap=3, pd_cap=3, min_gap=60,
               fc_window=None, pd_window=None, pd_order="newest_first"):
    tasks = {t: {"enabled": False, "daily_cap": 0} for t in TASK_TYPES}
    tasks["full_chain"] = {"enabled": fc_cap > 0, "daily_cap": fc_cap}
    if fc_window:
        tasks["full_chain"]["window"] = fc_window
    tasks["publish_drafts"] = {
        "enabled": pd_cap > 0, "daily_cap": pd_cap,
        "params": {"order": pd_order},
    }
    if pd_window:
        tasks["publish_drafts"]["window"] = pd_window
    raw = {
        "enabled": True,
        "pair_write_publish": pair,
        "pause_when_user_busy": False,
        "min_gap_minutes": min_gap,
        "tasks": tasks,
    }
    return normalize_plan(raw)


class ModelPairingConfigTest(unittest.TestCase):
    def test_default_plan_and_pair_flag_normalization(self):
        self.assertTrue(DEFAULT_PLAN["pair_write_publish"])
        self.assertTrue(normalize_plan({})["pair_write_publish"])
        self.assertFalse(normalize_plan({"pair_write_publish": False})[
            "pair_write_publish"])
        # TASK_PRIORITY 常量值保持既有断言口径
        self.assertEqual(TASK_PRIORITY["publish_drafts"], 0)
        self.assertEqual(TASK_PRIORITY["full_chain"], 1)

    def test_publish_order_validation(self):
        for bad in ("", "   ", "random", None, 123):
            plan = normalize_plan({"tasks": {"publish_drafts": {
                "params": {"order": bad}}}})
            self.assertEqual(
                plan["tasks"]["publish_drafts"]["params"]["order"],
                "newest_first", bad)
        for good in ("newest_first", "oldest_first"):
            plan = normalize_plan({"tasks": {"publish_drafts": {
                "params": {"order": good}}}})
            self.assertEqual(
                plan["tasks"]["publish_drafts"]["params"]["order"], good)

    def test_fingerprint_changes_when_pair_switch_toggles(self):
        on_plan = _pair_plan(pair=True)
        off_plan = _pair_plan(pair=False)
        self.assertNotEqual(planner.plan_fingerprint(on_plan),
                            planner.plan_fingerprint(off_plan))


class PlannerPairingTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 10, 8, 0, 0)

    def test_pairs_publish_slots_after_write_slots(self):
        plan = _pair_plan()
        day = planner.materialize_day(self.now, plan, {}, {})
        writes = [j for j in day["schedule"]
                  if j["type"] == "full_chain"
                  and j["status"] == planner.STATUS_PLANNED]
        pubs = [j for j in day["schedule"]
                if j["type"] == "publish_drafts"
                and j["status"] == planner.STATUS_PLANNED]
        self.assertEqual(len(writes), 3)
        self.assertEqual(len(pubs), 3)
        by_key = {j["key"]: j for j in writes}
        for pub in pubs:
            self.assertIn(pub.get("paired_write_key"), by_key)
            write = by_key[pub["paired_write_key"]]
            write_at = datetime.fromisoformat(write["planned_at"])
            pub_at = datetime.fromisoformat(pub["planned_at"])
            self.assertGreaterEqual(
                pub_at, write_at + timedelta(minutes=planner.PAIR_PUBLISH_DELAY_MINUTES))
            self.assertLessEqual(
                pub_at, write_at + timedelta(
                    minutes=planner.PAIR_PUBLISH_MAX_DELAY_MINUTES))
            self.assertIn("先写后发：等待配对撰写完成", pub["note"])
        # 发布窗口与撰写窗口相同：撰写终点收紧到 23:30-25=23:05
        self.assertLessEqual(
            max(datetime.fromisoformat(w["planned_at"]) for w in writes),
            datetime(2026, 11, 10, 23, 5))

    def test_extra_publish_slots_stay_unpaired_and_can_use_stock(self):
        plan = _pair_plan(fc_cap=1, pd_cap=3)
        day = planner.materialize_day(self.now, plan, {}, {})
        pubs = [j for j in day["schedule"]
                if j["type"] == "publish_drafts"
                and j["status"] == planner.STATUS_PLANNED]
        self.assertEqual(len(pubs), 3)
        paired = [j for j in pubs if j.get("paired_write_key")]
        unpaired = [j for j in pubs if not j.get("paired_write_key")]
        self.assertEqual(len(paired), 1)
        self.assertEqual(len(unpaired), 2)
        for job in unpaired:
            self.assertNotIn("先写后发", job.get("note") or "")
        times = sorted(datetime.fromisoformat(j["planned_at"]) for j in pubs)
        for a, b in zip(times, times[1:]):
            self.assertGreaterEqual((b - a).total_seconds() / 60, 60)

    def test_done_write_is_paired_immediately_with_produced_qid(self):
        daystr = "2026-11-10"
        write_key = "auto:%s:full_chain:slot:0" % daystr
        schedule = [{
            "key": write_key, "type": "full_chain",
            "status": planner.STATUS_DONE,
            "planned_at": "2026-11-10T09:00:00",
            "finished_at": "2026-11-10T09:20:00",
            "produced_qid": "555123", "units": 1, "params": {}, "note": "",
        }]
        data = {"date": daystr, "schedule": schedule,
                "counters": {"full_chain": 1}, "notes": []}
        plan = _pair_plan(fc_cap=1, pd_cap=2)
        now = datetime(2026, 11, 10, 12, 0, 0)
        day = planner.materialize_day(now, plan, data, {"full_chain": 1})
        pubs = [j for j in day["schedule"]
                if j["type"] == "publish_drafts"
                and j["status"] == planner.STATUS_PLANNED]
        paired = [j for j in pubs if j.get("paired_write_key")]
        self.assertEqual(len(paired), 1)
        self.assertEqual(paired[0]["paired_write_key"], write_key)
        self.assertEqual(paired[0]["params"].get("qid"), "555123")
        self.assertGreaterEqual(
            datetime.fromisoformat(paired[0]["planned_at"]), now)
        self.assertEqual(len([j for j in pubs if not j.get("paired_write_key")]),
                         1)

    def test_done_write_consumed_by_done_publish_is_not_paired_again(self):
        daystr = "2026-11-10"
        write_key = "auto:%s:full_chain:slot:0" % daystr
        schedule = [
            {"key": write_key, "type": "full_chain",
             "status": planner.STATUS_DONE,
             "planned_at": "2026-11-10T09:00:00",
             "finished_at": "2026-11-10T09:20:00",
             "produced_qid": "111", "units": 1, "params": {}, "note": ""},
            {"key": "auto:%s:publish_drafts:slot:0" % daystr,
             "type": "publish_drafts", "status": planner.STATUS_DONE,
             "planned_at": "2026-11-10T09:50:00",
             "finished_at": "2026-11-10T09:55:00",
             "units": 1, "params": {}, "note": "",
             "paired_write_key": write_key},
        ]
        data = {"date": daystr, "schedule": schedule,
                "counters": {"full_chain": 1, "publish_drafts": 1}, "notes": []}
        plan = _pair_plan(fc_cap=1, pd_cap=2)
        day = planner.materialize_day(
            datetime(2026, 11, 10, 12, 0, 0), plan, data,
            {"full_chain": 1, "publish_drafts": 1})
        new_pubs = [j for j in day["schedule"]
                    if j["type"] == "publish_drafts"
                    and j["status"] == planner.STATUS_PLANNED]
        self.assertEqual(len(new_pubs), 1)
        self.assertIsNone(new_pubs[0].get("paired_write_key"))

    def test_pair_switch_off_or_single_task_keeps_old_schedule_shape(self):
        for plan in (_pair_plan(pair=False), _pair_plan(fc_cap=0),
                     _pair_plan(pd_cap=0)):
            day = planner.materialize_day(self.now, plan, {}, {})
            for job in day["schedule"]:
                self.assertNotIn("paired_write_key", job)
                self.assertNotIn("先写后发", job.get("note") or "")

    def test_pair_outside_publish_window_is_skipped_with_reason(self):
        plan = _pair_plan(
            fc_cap=1, pd_cap=1, min_gap=5,
            pd_window={"start": "08:00", "end": "10:00"})
        now = datetime(2026, 11, 10, 9, 50, 0)
        day = planner.materialize_day(now, plan, {}, {})
        pubs = [j for j in day["schedule"] if j["type"] == "publish_drafts"]
        self.assertEqual(len(pubs), 1)
        self.assertEqual(pubs[0]["status"], planner.STATUS_SKIPPED)
        self.assertEqual(pubs[0]["units"], 0)
        self.assertTrue(pubs[0].get("paired_write_key"))
        self.assertIn("超出", pubs[0]["note"])


class PairBlockedGateTest(unittest.TestCase):
    def setUp(self):
        self.plan = normalize_plan({
            "enabled": True,
            "window": {"start": "08:00", "end": "20:00"},
            "tasks": {
                "full_chain": {"enabled": True, "daily_cap": 1},
                "publish_drafts": {"enabled": True, "daily_cap": 1},
                "checkin": {"enabled": False},
                "feedback_refresh": {"enabled": False},
                "reply_comment": {"enabled": False},
            },
        })
        self.write = {
            "key": "w1", "type": "full_chain",
            "planned_at": "2026-11-10T10:00:00",
            "status": planner.STATUS_PLANNED, "units": 1, "params": {},
        }
        self.publish = {
            "key": "p1", "type": "publish_drafts",
            "planned_at": "2026-11-10T11:00:00",
            "status": planner.STATUS_PLANNED, "units": 1, "params": {},
            "paired_write_key": "w1", "note": "先写后发：等待配对撰写完成",
        }
        self.now = datetime(2026, 11, 10, 12, 0, 0)

    def test_planned_or_running_write_blocks_publish(self):
        for status in (planner.STATUS_PLANNED, planner.STATUS_RUNNING):
            self.write["status"] = status
            schedule = [self.write, self.publish]
            self.assertTrue(planner._pair_blocked(
                self.publish, schedule, self.plan, self.now))
            due = planner.due_jobs(self.now, {"date": "2026-11-10",
                                              "schedule": schedule}, self.plan)
            self.assertNotIn("publish_drafts", [j["type"] for j in due])

    def test_done_or_terminal_write_opens_gate(self):
        for status in (planner.STATUS_DONE, planner.STATUS_FAILED,
                       planner.STATUS_SKIPPED, planner.STATUS_NEEDS_HUMAN):
            self.write["status"] = status
            schedule = [self.write, self.publish]
            self.assertFalse(planner._pair_blocked(
                self.publish, schedule, self.plan, self.now), status)
            due = planner.due_jobs(self.now, {"date": "2026-11-10",
                                              "schedule": schedule}, self.plan)
            self.assertIn("publish_drafts", [j["type"] for j in due])

    def test_manual_and_dry_run_are_never_blocked(self):
        self.write["status"] = planner.STATUS_PLANNED
        for flag in ("manual", "dry_run"):
            job = dict(self.publish, **{flag: True})
            self.assertFalse(planner._pair_blocked(
                job, [self.write, job], self.plan, self.now))

    def test_safety_valve_releases_when_write_window_passed(self):
        self.write["status"] = planner.STATUS_PLANNED
        late = datetime(2026, 11, 10, 21, 0, 0)
        self.assertFalse(planner._pair_blocked(
            self.publish, [self.write, self.publish], self.plan, late))


class PlanRetryPairTest(unittest.TestCase):
    def _data(self):
        failed_key = "auto:2026-11-10:full_chain:slot:0"
        failed = {"key": failed_key, "type": "full_chain",
                  "status": planner.STATUS_FAILED,
                  "planned_at": "2026-11-10T09:00:00",
                  "units": 1, "params": {}, "note": "失败"}
        pub = {"key": "auto:2026-11-10:publish_drafts:slot:0",
               "type": "publish_drafts", "status": planner.STATUS_PLANNED,
               "planned_at": "2026-11-10T09:30:00", "units": 1,
               "params": {}, "note": planner.PAIR_WAIT_NOTE,
               "paired_write_key": failed_key}
        return failed, pub, {
            "date": "2026-11-10", "schedule": [failed, pub],
            "counters": {}, "notes": [],
        }

    def test_retry_retargets_paired_publish_and_delays_it(self):
        plan = _pair_plan(fc_cap=2, pd_cap=2)
        failed, pub, data = self._data()
        now = datetime(2026, 11, 10, 9, 0, 0)
        self.assertTrue(planner.plan_retry(
            now, plan, data, failed, delay_minutes=20))
        retry = next(j for j in data["schedule"]
                     if j["type"] == "full_chain"
                     and j["status"] == planner.STATUS_PLANNED)
        self.assertEqual(pub["paired_write_key"], retry["key"])
        expected = datetime(2026, 11, 10, 9, 45, 0)
        self.assertGreaterEqual(
            datetime.fromisoformat(pub["planned_at"]), expected)

    def test_retry_marks_publish_skipped_when_past_publish_window(self):
        plan = _pair_plan(
            fc_cap=2, pd_cap=2, min_gap=5,
            pd_window={"start": "08:00", "end": "10:00"})
        failed, pub, data = self._data()
        now = datetime(2026, 11, 10, 9, 50, 0)
        self.assertTrue(planner.plan_retry(
            now, plan, data, failed, delay_minutes=20))
        self.assertEqual(pub["status"], planner.STATUS_SKIPPED)
        self.assertEqual(pub["units"], 0)
        self.assertEqual(pub["planned_at"], "")
        self.assertIn("超出发布时段", pub["note"])


class ExecutorQidTest(unittest.TestCase):
    def _run(self, st):
        fake_runner = mock.Mock()
        fake_runner.status.side_effect = [st, st]
        with mock.patch("webui.run_manager.runner", fake_runner), \
                mock.patch.object(executor, "_browser_busy", return_value=[]), \
                mock.patch("web_drivers.browser_pool.profile_in_use",
                           return_value=False), \
                mock.patch.object(executor, "_checkin_context", return_value={}), \
                mock.patch.object(executor.time, "sleep"):
            return executor._full_chain({"type": "full_chain", "params": {}})

    def test_full_chain_returns_canonical_qid_from_context_url(self):
        result = self._run({
            "state": "done", "message": "完成", "worker_alive": False,
            "story": {"md_path": "a.md"},
            "context": {"url": "https://www.zhihu.com/question/123456/answer/9"},
        })
        self.assertEqual(result["qid"], "123456")
        self.assertEqual(result["status"], planner.STATUS_DONE)

    def test_full_chain_without_url_omits_qid(self):
        result = self._run({"state": "done", "message": "完成",
                            "worker_alive": False})
        self.assertNotIn("qid", result)


class SchedulerPairingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aq_pair_sched_"))
        self._p = mock.patch.object(paths, "DATA_ROOT", str(self.tmp))
        self._p.start()
        self.now = datetime(2026, 11, 10, 9, 0, 0)

    def tearDown(self):
        self._p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _save_day(self, plan, day, schedule):
        store.save_plan(plan)
        data = {"date": day, "plan_hash": planner.plan_fingerprint(plan),
                "schedule": schedule, "counters": {}, "notes": []}
        store.save_day(day, data)
        return data

    def _scheduler(self, executor_fn):
        return AutomationScheduler(executor=executor_fn,
                                   now_fn=lambda: self.now,
                                   tick_seconds=3600)

    def test_write_done_binds_produced_qid_to_paired_publish(self):
        day = "2026-11-10"
        plan = _pair_plan(fc_cap=1, pd_cap=1)
        fc_key = "auto:%s:full_chain:slot:0" % day
        pd_key = "auto:%s:publish_drafts:slot:0" % day
        schedule = [
            {"key": fc_key, "type": "full_chain",
             "status": planner.STATUS_PLANNED,
             "planned_at": "2026-11-10T09:00:00", "units": 1,
             "params": {}, "note": ""},
            {"key": pd_key, "type": "publish_drafts",
             "status": planner.STATUS_PLANNED,
             "planned_at": "2026-11-10T09:30:00", "units": 1,
             "params": {"order": "newest_first"},
             "paired_write_key": fc_key, "note": planner.PAIR_WAIT_NOTE},
        ]
        self._save_day(plan, day, schedule)
        calls = []

        def fake(job, **kwargs):
            calls.append(dict(job))
            if job["type"] == "full_chain":
                return {"ok": True, "units": 1,
                        "status": planner.STATUS_DONE, "message": "写好",
                        "artifacts": [], "qid": "987654"}
            return {"ok": True, "units": 1,
                    "status": planner.STATUS_DONE, "message": "发布",
                    "artifacts": []}

        sched = self._scheduler(fake)
        sched._tick()
        self.assertEqual([j["type"] for j in calls], ["full_chain"])
        persisted = store.load_day(day)["schedule"]
        fc = next(j for j in persisted if j["key"] == fc_key)
        pd = next(j for j in persisted if j["key"] == pd_key)
        self.assertEqual(fc["produced_qid"], "987654")
        self.assertEqual(pd["params"]["qid"], "987654")
        self.assertEqual(pd["status"], planner.STATUS_PLANNED)

        self.now = datetime(2026, 11, 10, 9, 30, 0)
        sched._tick()
        self.assertEqual([j["type"] for j in calls],
                         ["full_chain", "publish_drafts"])
        self.assertEqual(calls[1]["params"]["qid"], "987654")

    def test_publish_waits_for_running_write_then_uses_qid(self):
        day = "2026-11-10"
        plan = _pair_plan(fc_cap=1, pd_cap=1)
        fc_key = "auto:%s:full_chain:slot:0" % day
        pd_key = "auto:%s:publish_drafts:slot:0" % day
        schedule = [
            {"key": fc_key, "type": "full_chain",
             "status": planner.STATUS_RUNNING,
             "planned_at": "2026-11-10T09:00:00", "units": 1,
             "params": {}, "note": ""},
            {"key": pd_key, "type": "publish_drafts",
             "status": planner.STATUS_PLANNED,
             "planned_at": "2026-11-10T09:30:00", "units": 1,
             "params": {"order": "newest_first"},
             "paired_write_key": fc_key, "note": planner.PAIR_WAIT_NOTE},
        ]
        self._save_day(plan, day, schedule)
        calls = []
        sched = self._scheduler(
            lambda job, **kw: calls.append(dict(job)) or {
                "ok": True, "units": 1, "status": planner.STATUS_DONE,
                "message": "ok", "artifacts": []})
        self.now = datetime(2026, 11, 10, 9, 30, 0)
        sched._tick()
        self.assertEqual(calls, [])
        persisted = store.load_day(day)
        fc = next(j for j in persisted["schedule"] if j["key"] == fc_key)
        fc["status"] = planner.STATUS_DONE
        fc["produced_qid"] = "42"
        store.save_day(day, persisted)
        sched._tick()
        self.assertEqual([j["type"] for j in calls], ["publish_drafts"])
        self.assertEqual(calls[0]["params"]["qid"], "42")

    def test_failed_write_skips_paired_publish_with_ledger_and_no_breaker(self):
        day = "2026-11-10"
        plan = _pair_plan(fc_cap=1, pd_cap=1)
        fc_key = "auto:%s:full_chain:slot:0" % day
        pd_key = "auto:%s:publish_drafts:slot:0" % day
        schedule = [
            {"key": fc_key, "type": "full_chain",
             "status": planner.STATUS_FAILED,
             "planned_at": "2026-11-10T09:00:00", "units": 1,
             "params": {}, "note": "失败"},
            {"key": pd_key, "type": "publish_drafts",
             "status": planner.STATUS_PLANNED,
             "planned_at": "2026-11-10T09:30:00", "units": 1,
             "params": {"order": "newest_first"},
             "paired_write_key": fc_key, "note": planner.PAIR_WAIT_NOTE},
        ]
        self._save_day(plan, day, schedule)
        calls = []
        sched = self._scheduler(
            lambda job, **kw: calls.append(dict(job)) or {
                "ok": True, "units": 1, "status": planner.STATUS_DONE,
                "message": "ok", "artifacts": []})
        self.now = datetime(2026, 11, 10, 9, 30, 0)
        sched._tick()
        self.assertEqual(calls, [])
        persisted = store.load_day(day)["schedule"]
        pd = next(j for j in persisted if j["key"] == pd_key)
        self.assertEqual(pd["status"], planner.STATUS_SKIPPED)
        self.assertEqual(pd["units"], 0)
        self.assertEqual(pd["note"], planner.PAIR_FAILED_SKIP_NOTE)
        rows = [r for r in store.load_ledger(day) if r.get("key") == pd_key]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], planner.STATUS_SKIPPED)
        self.assertEqual(rows[0]["message"], planner.PAIR_FAILED_SKIP_NOTE)
        self.assertEqual(sched._fails.get("publish_drafts", 0), 0)
        self.assertFalse(store.load_day(day).get("circuit_breakers"))

    def test_done_write_without_produced_qid_publishes_by_order(self):
        day = "2026-11-10"
        plan = _pair_plan(fc_cap=1, pd_cap=1,
                          pd_order="oldest_first")
        fc_key = "auto:%s:full_chain:slot:0" % day
        pd_key = "auto:%s:publish_drafts:slot:0" % day
        schedule = [
            {"key": fc_key, "type": "full_chain",
             "status": planner.STATUS_DONE,
             "planned_at": "2026-11-10T09:00:00",
             "finished_at": "2026-11-10T09:10:00",
             "units": 1, "params": {}, "note": ""},
            {"key": pd_key, "type": "publish_drafts",
             "status": planner.STATUS_PLANNED,
             "planned_at": "2026-11-10T09:30:00", "units": 1,
             "params": {"order": "oldest_first"},
             "paired_write_key": fc_key, "note": planner.PAIR_WAIT_NOTE},
        ]
        self._save_day(plan, day, schedule)
        calls = []
        sched = self._scheduler(
            lambda job, **kw: calls.append(dict(job)) or {
                "ok": True, "units": 1, "status": planner.STATUS_DONE,
                "message": "ok", "artifacts": []})
        self.now = datetime(2026, 11, 10, 9, 30, 0)
        sched._tick()
        self.assertEqual([j["type"] for j in calls], ["publish_drafts"])
        self.assertEqual(calls[0]["params"].get("order"), "oldest_first")
        self.assertFalse(calls[0]["params"].get("qid"))

    def test_failed_write_retry_retargets_paired_publish_in_scheduler(self):
        day = "2026-11-10"
        plan = _pair_plan(fc_cap=2, pd_cap=2)
        fc_key = "auto:%s:full_chain:slot:0" % day
        pd_key = "auto:%s:publish_drafts:slot:0" % day
        schedule = [
            {"key": fc_key, "type": "full_chain",
             "status": planner.STATUS_PLANNED,
             "planned_at": "2026-11-10T09:00:00", "units": 1,
             "params": {}, "note": ""},
            {"key": pd_key, "type": "publish_drafts",
             "status": planner.STATUS_PLANNED,
             "planned_at": "2026-11-10T10:00:00", "units": 1,
             "params": {"order": "newest_first"},
             "paired_write_key": fc_key, "note": planner.PAIR_WAIT_NOTE},
        ]
        self._save_day(plan, day, schedule)

        def failing(job, **kwargs):
            if job["type"] == "full_chain":
                return {"ok": False, "units": 0,
                        "status": planner.STATUS_FAILED, "message": "失败",
                        "artifacts": []}
            return {"ok": True, "units": 1,
                    "status": planner.STATUS_DONE, "message": "ok",
                    "artifacts": []}

        sched = self._scheduler(failing)
        sched._tick()
        persisted = store.load_day(day)["schedule"]
        retry = next(j for j in persisted
                     if j["type"] == "full_chain"
                     and j["status"] == planner.STATUS_PLANNED)
        pd = next(j for j in persisted if j["key"] == pd_key)
        self.assertEqual(pd["paired_write_key"], retry["key"])
        self.assertGreaterEqual(
            datetime.fromisoformat(pd["planned_at"]),
            self.now + timedelta(minutes=20 + planner.PAIR_PUBLISH_DELAY_MINUTES))

    def test_current_day_job_finished_preserves_pair_fields(self):
        day = "2026-11-10"
        plan = _pair_plan(fc_cap=1, pd_cap=1)
        key = "auto:%s:publish_drafts:slot:0" % day
        self._save_day(plan, day, [{
            "key": key, "type": "publish_drafts",
            "status": planner.STATUS_RUNNING,
            "planned_at": "2026-11-10T09:00:00",
            "params": {}, "note": "",
        }])
        sched = self._scheduler(lambda *a, **k: None)
        job = {"key": key, "type": "publish_drafts",
               "status": planner.STATUS_DONE,
               "produced_qid": "888", "paired_write_key": "w0"}
        _, current_job = sched._current_day_job(day, {}, job, finished=True)
        self.assertEqual(current_job["produced_qid"], "888")
        self.assertEqual(current_job["paired_write_key"], "w0")


class DeepSeekV4BudgetTest(unittest.TestCase):
    def _score_patch(self, model, extra_body, *, mode="score"):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(config, "LLM_MODE", "api"))
            stack.enter_context(mock.patch.object(
                story_scoring, "resolve_kb_llm_config",
                return_value=("kb-key", "https://kb.example.com", model,
                              extra_body)))
            score_json = (
                '[{"index":1,"hook":8,"plot":7,"emotion":9,'
                '"authenticity":8,"natural":5,"ending":7,"format":8,'
                '"total":47,"comment":"ok"}]')
            calls = []

            def fake_call(user_message, max_tokens, temperature=None,
                          timeout=120, api_key=None, base_url=None,
                          model=None, extra_body=None, report_usage=True):
                calls.append({"max_tokens": max_tokens, "model": model,
                              "extra_body": extra_body})
                return score_json, 1.0, None

            stack.enter_context(mock.patch.object(
                story_scoring, "call_llm_non_streaming", fake_call))
            for name, value in (
                    ("KB_LLM_API_KEY", "kb-key"),
                    ("KB_LLM_BASE_URL", "https://kb.example.com"),
                    ("KB_LLM_MODEL", model),
                    ("KB_LLM_EXTRA_BODY", extra_body),
                    ("LLM_API_KEY", "root-key"),
                    ("LLM_API_BASE_URL", "https://root.example.com"),
                    ("LLM_API_MODEL", "root-model"),
                    ("LLM_API_EXTRA_BODY", {})):
                stack.enter_context(mock.patch.object(config, name, value))
            story_scoring.score_stories(
                [{"index": 1, "title": "题", "story": "正文" * 100}])
            return calls

    def test_prepare_helper_screen_and_score(self):
        original = {"foo": 1}
        out = story_scoring._prepare_api_extra_body(
            "DeepSeek-V4-Pro", original, mode="screen")
        self.assertEqual(out, {"foo": 1, "thinking": {"type": "disabled"}})
        self.assertEqual(original, {"foo": 1})
        out = story_scoring._prepare_api_extra_body(
            "deepseek-v4-flash", {}, mode="score")
        self.assertEqual(out, {"reasoning_effort": "low"})

    def test_prepare_helper_passthrough_on_override_or_other_model(self):
        for body in ({"thinking": {"type": "enabled"}},
                     {"reasoning_effort": "high"}):
            self.assertEqual(
                story_scoring._prepare_api_extra_body(
                    "deepseek-v4-pro", body, mode="screen"), body)
            self.assertEqual(
                story_scoring._prepare_api_extra_body(
                    "deepseek-v4-pro", body, mode="score"), body)
        body = {"temperature_extra": 1}
        self.assertEqual(
            story_scoring._prepare_api_extra_body("other-model", body,
                                                  mode="screen"), body)
        self.assertEqual(
            story_scoring._prepare_api_extra_body("other-model", body,
                                                  mode="score"), body)

    def test_score_stories_lifts_budget_for_deepseek_v4(self):
        calls = self._score_patch("DeepSeek-V4-Pro", {})
        self.assertEqual(len(calls), 1)
        self.assertGreaterEqual(calls[0]["max_tokens"], 6000)
        self.assertEqual(calls[0]["extra_body"].get("reasoning_effort"), "low")

    def test_score_stories_respects_explicit_override(self):
        calls = self._score_patch(
            "deepseek-v4-pro", {"reasoning_effort": "high"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["max_tokens"], 4000)
        self.assertEqual(calls[0]["extra_body"],
                         {"reasoning_effort": "high"})

    def test_screen_question_pool_disables_thinking_for_deepseek_v4(self):
        calls = []
        reply = ('{"items":[{"index":1,"keep":true,"score":8}],'
                 '"best_index":1}')

        def fake_call(user_message, max_tokens, temperature=None,
                      timeout=120, api_key=None, base_url=None,
                      model=None, extra_body=None, report_usage=True):
            calls.append({"model": model, "extra_body": extra_body,
                          "max_tokens": max_tokens})
            return reply, 1.0, None

        with mock.patch.object(config, "LLM_MODE", "api"), \
                mock.patch.object(
                    story_scoring, "resolve_kb_llm_config",
                    return_value=("kb", "https://kb.example.com",
                                  "deepseek-v4-pro", {})), \
                mock.patch.object(story_scoring, "call_llm_non_streaming",
                                  fake_call):
            out = story_scoring.screen_question_pool(
                [{"index": 1, "title": "题", "answer": "答"}],
                keep_best_only=True)
        self.assertEqual(len(out), 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["extra_body"].get("thinking"),
                         {"type": "disabled"})

    def test_test_api_connection_deepseek_v4_thinking_default_and_override(self):
        class _Resp:
            status_code = 200
            text = "ok"
            encoding = "utf-8"

            def json(self):
                return {"choices": [{"message": {"content": "连接成功"}}]}

        def run(model, extra_body):
            captured = {}

            def fake_post(url, headers=None, json=None, timeout=None):
                captured.update(json or {})
                return _Resp()

            with contextlib.ExitStack() as stack:
                for name, value in (
                        ("LLM_MODE", "api"),
                        ("LLM_API_KEY", "sk-test-key"),
                        ("LLM_API_BASE_URL", "https://api.example.com"),
                        ("LLM_API_MODEL", model),
                        ("LLM_API_EXTRA_BODY", extra_body)):
                    stack.enter_context(mock.patch.object(config, name, value))
                stack.enter_context(mock.patch.object(
                    llm_client.requests, "post", fake_post))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                ok = llm_client.test_api_connection()
            return ok, captured

        ok, payload = run("deepseek-v4-pro", {})
        self.assertTrue(ok)
        self.assertEqual(payload.get("thinking"), {"type": "disabled"})

        ok, payload = run("deepseek-v4-pro",
                          {"reasoning_effort": "high"})
        self.assertTrue(ok)
        self.assertNotIn("thinking", payload)
        self.assertEqual(payload.get("reasoning_effort"), "high")

        ok, payload = run("deepseek-v4-pro",
                          {"thinking": {"type": "enabled"}})
        self.assertTrue(ok)
        self.assertEqual(payload.get("thinking"), {"type": "enabled"})

        ok, payload = run("other-model", {})
        self.assertTrue(ok)
        self.assertNotIn("thinking", payload)


class PairedReplanEdgeCasesTest(unittest.TestCase):
    def test_running_write_preserved_for_pairing_on_midday_replan(self):
        day = "2026-11-10"
        plan = _pair_plan(fc_cap=2, pd_cap=2)
        fc_running = {
            "key": "auto:%s:full_chain:slot:0" % day,
            "type": "full_chain",
            "status": planner.STATUS_RUNNING,
            "planned_at": "2026-11-10T09:00:00",
            "started_at": "2026-11-10T09:00:05",
            "units": 1, "params": {}, "note": "",
        }
        day_data = {
            "date": day, "plan_hash": "old", "schedule": [fc_running],
            "counters": {"full_chain": 1, "publish_drafts": 0},
            "rescheduled": 0, "notes": [],
        }
        now = datetime(2026, 11, 10, 9, 5, 0)
        out = planner.materialize_day(now, plan, day_data,
                                      {"full_chain": 1, "publish_drafts": 0})
        pubs = [j for j in out["schedule"]
                if j["type"] == "publish_drafts"
                and j["status"] == planner.STATUS_PLANNED]
        self.assertEqual(len(pubs), 2)
        self.assertIn(fc_running["key"], [j.get("paired_write_key") for j in pubs])

    def test_unlinked_done_publish_consumes_early_done_write_on_upgrade(self):
        day = "2026-11-10"
        plan = _pair_plan(fc_cap=3, pd_cap=3)
        schedule = [
            {"key": "auto:%s:full_chain:slot:0" % day, "type": "full_chain",
             "status": planner.STATUS_DONE, "planned_at": "2026-11-10T09:00:00",
             "finished_at": "2026-11-10T09:05:00", "units": 1, "params": {},
             "produced_qid": "1001", "note": ""},
            {"key": "auto:%s:publish_drafts:slot:0" % day, "type": "publish_drafts",
             "status": planner.STATUS_DONE, "planned_at": "2026-11-10T09:30:00",
             "finished_at": "2026-11-10T09:31:00", "units": 1, "params": {}, "note": ""},
        ]
        day_data = {
            "date": day, "plan_hash": "legacy", "schedule": schedule,
            "counters": {"full_chain": 1, "publish_drafts": 1},
            "rescheduled": 0, "notes": [],
        }
        now = datetime(2026, 11, 10, 10, 0, 0)
        out = planner.materialize_day(now, plan, day_data,
                                      {"full_chain": 1, "publish_drafts": 1})
        pubs = [j for j in out["schedule"]
                if j["type"] == "publish_drafts"
                and j["status"] == planner.STATUS_PLANNED]
        self.assertEqual(len(pubs), 2)
        paired_keys = [j.get("paired_write_key") for j in pubs]
        self.assertNotIn("auto:%s:full_chain:slot:0" % day, paired_keys)


if __name__ == "__main__":
    unittest.main()
