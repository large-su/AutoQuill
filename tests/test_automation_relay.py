"""v6.8 人工接力自动备料的计划和执行器回归。"""

import datetime
import unittest
from unittest import mock

from automation import executor, planner
from automation.model import TASK_TYPES, normalize_plan


class RelayPlanTest(unittest.TestCase):
    def test_registry_is_disabled_by_default_and_clamps_cap(self):
        meta = TASK_TYPES["prepare_relay"]
        self.assertEqual(meta["job_mode"], "single")
        self.assertEqual(meta["axis"], "single")
        self.assertNotIn("single_stage", meta)
        plan = normalize_plan({"tasks": {"prepare_relay": {"enabled": True,
                                                            "daily_cap": 99}}})
        cfg = plan["tasks"]["prepare_relay"]
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["daily_cap"], 3)
        self.assertFalse(normalize_plan({})["tasks"]["prepare_relay"]["enabled"])

    def test_disabled_relay_does_not_change_legacy_fingerprint(self):
        legacy = {
            "enabled": True,
            "tasks": {"full_chain": {"enabled": True, "daily_cap": 2}},
        }
        old_like = normalize_plan(legacy)
        old_like["tasks"].pop("prepare_relay")
        explicit_off = normalize_plan({**legacy, "tasks": {
            **legacy["tasks"], "prepare_relay": {"enabled": False, "daily_cap": 3},
        }})
        self.assertEqual(planner.plan_fingerprint(old_like),
                         planner.plan_fingerprint(explicit_off))
        explicit_off["tasks"]["prepare_relay"]["enabled"] = True
        self.assertNotEqual(planner.plan_fingerprint(old_like),
                            planner.plan_fingerprint(explicit_off))

    def test_single_job_respects_max_cap_and_is_independent_stage(self):
        plan = normalize_plan({"enabled": True, "pause_when_user_busy": False,
                               "tasks": {"prepare_relay": {"enabled": True,
                                                           "daily_cap": 9}}})
        day = planner.materialize_day(datetime.datetime(2026, 12, 26, 7, 0), plan, {}, {})
        jobs = [x for x in day["schedule"] if x["type"] == "prepare_relay"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["units"], 3)
        self.assertEqual(jobs[0]["params"]["count"], 3)
        self.assertIsNone(planner.single_stage_of("prepare_relay"))


class RelayExecutorTest(unittest.TestCase):
    def setUp(self):
        from workflows.browser_tasks import _RELAY_PREPARE
        restore = mock.patch.dict(_RELAY_PREPARE)
        restore.start()
        self.addCleanup(restore.stop)
        self.job = {"type": "prepare_relay", "units": 3,
                    "params": {"count": 3}, "key": "relay-test"}

    def test_dry_run_never_creates_cards(self):
        with mock.patch("workflows.prompt_relay.prepare_relay_tasks") as prep:
            result = executor.execute({**self.job, "dry_run": True})
        self.assertEqual(result["status"], planner.STATUS_SKIPPED)
        prep.assert_not_called()

    def test_pending_cards_reduce_requested_count_and_result_keeps_ids(self):
        cards = [
            {"id": "old", "status": "prepared",
             "created_at": datetime.date.today().isoformat() + "T08:00:00"},
            {"id": "saved", "status": "saved",
             "created_at": datetime.date.today().isoformat() + "T08:10:00"},
        ]
        result_data = {"ok": True, "count": 2,
                       "created": [{"id": "a"}, {"id": "b"}]}
        from workflows import browser_tasks
        with mock.patch("workflows.prompt_relay.list_relay_tasks", return_value=cards), \
                mock.patch("workflows.prompt_relay.prepare_relay_tasks", return_value=result_data) as prep, \
                mock.patch.object(browser_tasks, "try_acquire_browser_task", return_value=(True, "")), \
                mock.patch.object(browser_tasks, "release_browser_task"):
            result = executor.execute(self.job)
        self.assertTrue(result["ok"])
        self.assertEqual(result["units"], 2)
        self.assertEqual(result["artifacts"], ["a", "b"])
        self.assertEqual(prep.call_args.kwargs["count"], 2)
        self.assertEqual(prep.call_args.kwargs["prepared_by"], "automation")

    def test_busy_admission_becomes_browser_busy(self):
        from workflows import browser_tasks
        with mock.patch("workflows.prompt_relay.list_relay_tasks", return_value=[]), \
                mock.patch.object(browser_tasks, "try_acquire_browser_task", return_value=(False, "busy")):
            with self.assertRaises(executor.BrowserBusy):
                executor._prepare_relay(self.job)

    def test_explicit_zero_count_never_creates_cards(self):
        with mock.patch("workflows.prompt_relay.list_relay_tasks", return_value=[]), \
                mock.patch("workflows.prompt_relay.prepare_relay_tasks") as prep:
            result = executor._prepare_relay({**self.job, "params": {"count": 0}})
        self.assertEqual(result["status"], planner.STATUS_SKIPPED)
        prep.assert_not_called()

    def test_direct_cancellation_is_a_skipped_job(self):
        from web_drivers.browser_pool import WorkflowCancelled
        from workflows import browser_tasks
        with mock.patch("workflows.prompt_relay.list_relay_tasks", return_value=[]), \
                mock.patch("workflows.prompt_relay.prepare_relay_tasks",
                           side_effect=WorkflowCancelled("stop")), \
                mock.patch.object(browser_tasks, "try_acquire_browser_task",
                                  return_value=(True, "")), \
                mock.patch.object(browser_tasks, "release_browser_task"):
            result = executor._prepare_relay(self.job)
        self.assertEqual(result["status"], planner.STATUS_SKIPPED)

    def test_profile_login_and_partial_success_release_slot(self):
        from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
        from web_drivers.browser_pool import ProfileBusy
        from workflows.browser_tasks import _RELAY_PREPARE
        partial = {"ok": True, "count": 1, "created": [{"id": "first"}], "error": "后续选题失败"}
        with mock.patch("workflows.prompt_relay.list_relay_tasks", return_value=[]), \
                mock.patch("workflows.prompt_relay.prepare_relay_tasks", side_effect=[
                    ProfileBusy("busy"), ZhihuLoginRequired("login"), partial]):
            with self.assertRaises(executor.BrowserBusy):
                executor.execute(self.job)
            with self.assertRaises(executor.NeedHuman):
                executor.execute(self.job)
            self.assertTrue(_RELAY_PREPARE["need_login"])
            result = executor.execute(self.job)
        self.assertEqual(_RELAY_PREPARE["status"], "done")
        self.assertEqual((result["ok"], result["units"], result["artifacts"]), (True, 1, ["first"]))

    def test_existing_pending_cards_can_satisfy_entire_quota(self):
        today = datetime.date.today().isoformat()
        cards = [dict(status=s, created_at=today) for s in ("checked", "needs_review", "prepared")]
        with mock.patch("workflows.prompt_relay.list_relay_tasks", return_value=cards), \
                mock.patch("workflows.prompt_relay.prepare_relay_tasks") as prepare:
            result = executor.execute(self.job)
        prepare.assert_not_called()
        self.assertEqual((result["status"], result["units"]), (planner.STATUS_DONE, 0))
