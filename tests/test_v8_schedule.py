"""排班和执行的边界回归。只用临时数据根、固定时钟和替身执行器。"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

from automation import executor, model, planner, store
from automation.scheduler import AutomationScheduler
from core import paths


class SchedulerContractTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix="aq_v8_schedule_"))
        self.enterContext(mock.patch.object(paths, "DATA_ROOT", folder))
        self.now = datetime(2026, 12, 29, 10)
        self.execute = mock.Mock(return_value=model.job_result("failed", "离线演练失败"))
        self.scheduler = AutomationScheduler(now_fn=lambda: self.now, executor=self.execute)
        self.enterContext(mock.patch.object(self.scheduler, "_ensure_thread"))

    @property
    def day(self):
        return self.now.date().isoformat()

    def plan(self, mode="random", *, enabled=False):
        return store.save_plan({
            "enabled": enabled,
            "schedule_mode": mode,
            "pause_when_user_busy": False,
            "tasks": {t: {"enabled": t in model.INDEPENDENT_TASKS, "daily_cap": 2}
                      for t in model.TASK_TYPES},
        })

    def test_rehearsal_has_its_own_key_and_cannot_affect_real_slots_or_breaker(self):
        for mode in model.SCHEDULE_MODES:
            with self.subTest(mode=mode):
                self.now += timedelta(days=1)
                plan = self.plan(mode)
                data = planner.materialize_day(self.now, plan, {}, {})
                data["circuit_breakers"] = {"publish_drafts": {
                    "until": (self.now + timedelta(hours=1)).isoformat(), "failed_count": 3}}
                store.save_day(self.day, data)
                self.scheduler._fails["publish_drafts"] = 2
                self.execute.reset_mock()
                self.assertFalse(self.scheduler.run_now("full_chain", dry_run=True)["ok"])
                self.assertEqual(data, store.load_day(self.day))
                rehearsal = self.scheduler.run_now(dry_run=True)["job"]
                self.assertIn(":rehearsal:", rehearsal["key"])
                self.assertEqual(rehearsal["units"], 0)
                self.now += timedelta(seconds=4)
                self.scheduler._tick()
                self.execute.assert_called_once()
                sent = self.execute.call_args.args[0]
                self.assertEqual(sent["type"], "publish_drafts")
                self.assertTrue(sent["dry_run"])
                after = store.load_day(self.day)
                self.assertEqual([j for j in after["schedule"] if not j.get("dry_run")],
                                 data["schedule"])
                self.assertEqual(after["circuit_breakers"], data["circuit_breakers"])
                self.assertEqual(self.scheduler._fails["publish_drafts"], 2)
                self.assertFalse(store.done_counts(self.day))
                self.assertTrue(all(r["dry_run"] for r in store.load_ledger(self.day)))
                self.assertEqual(planner.summarize(self.now, plan, after)["per_type"],
                                 planner.summarize(self.now, plan, data)["per_type"])

    def test_rehearsal_never_converts_to_a_live_retry_even_after_restart(self):
        plan = self.plan()
        for marker in ("dry_run", "no_retry"):
            with self.subTest(marker=marker):
                failed = {"type": "publish_drafts", "key": "old", marker: True, "status": "failed"}
                data = model.day_state(self.day)
                data["schedule"].append(failed)
                self.assertFalse(planner.plan_retry(self.now, plan, data, failed))
                self.assertFalse(self.scheduler._schedule_circuit_probe(
                    self.now, plan, data, {"last_failed_job": failed}))
                self.assertEqual(data["schedule"], [failed])

    def test_preview_params_still_reach_comment_handler_without_sending(self):
        with mock.patch.dict(executor._HANDLERS, full_chain=mock.Mock()) as handlers:
            self.assertEqual(executor.execute({"type": "full_chain", "dry_run": True})["status"],
                             model.STATUS_SKIPPED)
            handlers["full_chain"].assert_not_called()
        with mock.patch.object(executor, "_interaction"), \
                mock.patch("applications.zhihu_story.reply_task.run_reply_job",
                           return_value={"checked": True}) as reply:
            result = executor.execute({"type": "reply_comment", "params": {"dry_run": True}})
            self.assertTrue(result["ok"])
            self.assertTrue(reply.call_args.kwargs["dry_run"])

    def test_busy_rehearsal_remains_a_rehearsal_and_uses_zero_units(self):
        self.plan()
        self.execute.side_effect = [executor.BrowserBusy("测试占用"),
                                    model.job_result("done", "演练结束", units=1)]
        self.scheduler.run_now(dry_run=True)
        self.now += timedelta(seconds=5)
        self.scheduler._tick()
        deferred = next(j for j in store.load_day(self.day)["schedule"] if j.get("dry_run"))
        self.assertEqual(deferred["status"], model.STATUS_PLANNED)
        self.now = datetime.fromisoformat(deferred["planned_at"])
        self.scheduler._tick()
        self.assertEqual(self.execute.call_count, 2)
        self.assertTrue(all(call.args[0]["dry_run"] for call in self.execute.call_args_list))
        self.assertEqual(store.load_ledger(self.day, limit=1)[0]["units"], 0)
        self.assertFalse(store.done_counts(self.day))

    def test_failed_write_does_not_mark_day_as_persisted(self):
        self.plan()
        data = model.day_state(self.day)
        store.save_day(self.day, data)
        data["notes"].append("待保存")
        with mock.patch.object(store, "save_day", return_value=False):
            self.assertFalse(self.scheduler._save_day_if_changed(self.day, data))
            self.assertFalse(self.scheduler.run_now(dry_run=True)["ok"])
        self.assertTrue(self.scheduler._save_day_if_changed(self.day, data))
        self.assertEqual(store.load_day(self.day), data)
        self.execute.assert_not_called()

    def test_removed_job_is_not_reinserted_at_dispatch(self):
        plan = self.plan(enabled=True)
        data = planner.materialize_day(self.now, plan, {}, {})
        job = data["schedule"][0]
        job["planned_at"] = self.now.isoformat()
        store.save_day(self.day, {**data, "schedule": data["schedule"][1:]})
        result = self.scheduler._run_job(job, self.day, data, plan)
        self.assertEqual(result["status"], model.STATUS_SKIPPED)
        self.assertNotIn(job, store.load_day(self.day)["schedule"])
        self.execute.assert_not_called()

    def test_success_receipt_restores_pair_target_after_snapshot_interruption(self):
        plan = self.plan(enabled=True)
        data = planner.materialize_day(self.now, plan, {}, {})
        pub = next(j for j in data["schedule"] if j.get("paired_write_key"))
        write = next(j for j in data["schedule"] if j["key"] == pub["paired_write_key"])
        write["planned_at"] = self.now.isoformat()
        store.save_day(self.day, data)
        self.execute.return_value = model.job_result("done", "写入新稿", units=1, qid="123")
        real_save = store.save_day

        def save_claim_only(day, snapshot):
            current = next(j for j in snapshot["schedule"] if j["key"] == write["key"])
            return real_save(day, snapshot) if current["status"] == model.STATUS_RUNNING else False

        with mock.patch.object(store, "save_day", side_effect=save_claim_only):
            self.scheduler._run_job(write, self.day, data, plan)
        fresh = AutomationScheduler(now_fn=lambda: self.now, executor=self.execute)
        fresh._prepare_tick()
        jobs = {j["key"]: j for j in store.load_day(self.day)["schedule"]}
        self.assertEqual(jobs[write["key"]]["status"], "done")
        self.assertEqual(jobs[pub["key"]]["params"]["qid"], "123")
        self.execute.assert_called_once()

    def test_ledger_keeps_valid_rows_after_bad_bytes_and_does_not_leak_cache(self):
        row = {"day": self.day, "status": "done", "type": "full_chain", "units": "broken",
               "artifacts": ["old"]}
        store.ledger_file().write_bytes(b"\xff\n[]\n{bad}\n" + json.dumps(row).encode() + b"\n")
        store.append_ledger({**row, "day": "2025-01-01", "units": 4})
        self.assertEqual(store.done_counts(self.day), {"full_chain": 1})
        store.load_ledger(self.day)[0]["artifacts"].clear()
        self.assertEqual(store.load_ledger(self.day, limit=1), [row])
        self.assertEqual(len(store.load_ledger()), 2)

    def test_random_plan_and_parameters_are_stable_on_reload(self):
        plan = self.plan("independent")
        data = planner.materialize_day(self.now, plan, {}, {})
        store.save_day(self.day, data)
        loaded = planner.materialize_day(self.now, store.load_plan(), store.load_day(self.day), {})
        self.assertEqual(loaded, data)
        jobs = [j for j in loaded["schedule"] if j["type"] == "publish_drafts"]
        self.assertEqual(len(jobs), 2)
        first, second = jobs
        first["params"]["qid"] = "12"
        self.assertNotIn("qid", second["params"])
        self.assertNotIn("qid", plan["tasks"]["publish_drafts"]["params"])

    def test_old_plan_defaults_and_malformed_windows_are_read_without_rewriting(self):
        self.assertEqual(store.load_plan()["schedule_mode"], "independent")
        old = {"min_gap_minutes": float("nan"), "stock_limit": float("inf"),
               "tasks": {"full_chain": {"window": [1, 2, 3]}}}
        store.plan_file().write_text(json.dumps(old), encoding="utf-8")
        before = store.plan_file().read_bytes()
        plan = store.load_plan()
        self.assertEqual(plan["schedule_mode"], "random")
        self.assertEqual(plan["min_gap_minutes"], model.DEFAULT_PLAN["min_gap_minutes"])
        self.assertEqual(plan["stock_limit"], model.DEFAULT_PLAN["stock_limit"])
        planner.materialize_day(self.now, plan, {}, {})
        self.assertEqual(before, store.plan_file().read_bytes())


if __name__ == "__main__":
    unittest.main()
