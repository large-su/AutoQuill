"""7.3.1 独立时段、数量与实际派发。全部使用隔离台账，不接触浏览器。"""

from datetime import datetime, timedelta
import tempfile
import unittest
from unittest.mock import patch

from automation import independent, model, planner, store
from automation.scheduler import AutomationScheduler
from core import paths


WRITE = "full_chain"
PUBLISH = "publish_drafts"
TODAY = datetime(2027, 1, 5)
DAY = TODAY.date().isoformat()


def plan_for(write=None, publish=None, **kwargs):
    raw = {"schedule_mode": "independent", "enabled": True, "pause_when_user_busy": False,
           "tasks": {t: {"enabled": False} for t in model.TASK_TYPES}, **kwargs}
    raw["tasks"][WRITE].update({"enabled": True, "daily_cap": 3, **(write or {})})
    raw["tasks"][PUBLISH].update({"enabled": True, "daily_cap": 2, **(publish or {})})
    return model.normalize_plan(raw)


def slots(data, task):
    return [j for j in data["schedule"] if j["type"] == task and j["status"] == "planned"]


class IndependentPlanningTest(unittest.TestCase):
    def test_next_window_reschedules_a_missed_lunch_without_publishing_in_the_gap(self):
        plan = plan_for(write={"enabled": False}, publish={"time_mode": "peak", "daily_cap": 1},
                        catch_up="next_window")
        data = planner.materialize_day(TODAY, plan, {})
        job, = slots(data, PUBLISH)
        job["planned_at"] = TODAY.replace(hour=12).isoformat()
        now = TODAY.replace(hour=15)
        planner.apply_catch_up(now, plan, data)
        self.assertFalse(planner.due_jobs(now, data, plan))
        self.assertEqual(job["planned_at"], TODAY.replace(hour=18).isoformat())
        self.assertEqual(job["status"], "planned")

    def test_disconnected_windows_preserve_actual_quota_and_order(self):
        plan = plan_for(write={"time_mode": "custom", "params": {"rounds": 8, "mode": "clean"},
                               "windows": [{"start": "00:00", "end": "08:00"}]},
                        publish={"time_mode": "peak", "params": {"order": "newest_first"}},
                        pair_write_publish=True, stock_limit=6)
        self.assertFalse(plan["pair_write_publish"])
        self.assertEqual(plan, model.normalize_plan(plan))
        data = planner.materialize_day(TODAY, plan, {})
        writes, pubs = slots(data, WRITE), slots(data, PUBLISH)
        self.assertEqual((len(writes), len(pubs)), (3, 2))
        for job in writes:
            self.assertLessEqual(job["planned_at"][11:16], "08:00")
            self.assertEqual(job["params"], {"independent": True, "mode": "single",
                                              "rounds": 1, "stock_limit": 6})
        for job in pubs:
            self.assertNotIn("paired_write_key", job)
            self.assertEqual(job["params"]["order"], "oldest_first")
            self.assertTrue(job["params"]["independent"])
            hm = job["planned_at"][11:16]
            self.assertTrue("12:00" <= hm <= "14:00" or "18:00" <= hm <= "23:00")
        self.assertTrue(planner.window_open(TODAY.replace(hour=2), plan))
        self.assertFalse(planner.window_open(TODAY.replace(hour=16), plan))

    def test_only_one_lane_can_be_enabled_and_no_backdating(self):
        plan = plan_for(write={"enabled": False}, publish={"daily_cap": 1})
        now = TODAY.replace(hour=15)
        data = planner.materialize_day(now, plan, {})
        self.assertFalse(slots(data, WRITE))
        pub = slots(data, PUBLISH)[0]
        self.assertGreaterEqual(pub["planned_at"][11:16], "18:00")
        write_only = plan_for(publish={"enabled": False})
        fresh = planner.materialize_day(now, write_only, data)
        self.assertFalse(slots(fresh, PUBLISH))
        self.assertTrue(slots(fresh, WRITE))

    def test_custom_split_midnight_merge_overlap_and_no_widening_invalid_input(self):
        plan = plan_for(write={"time_mode": "custom", "windows": [
            {"start": "21:00", "end": "02:00"}, {"start": "01:30", "end": "04:00"}]},
            publish={"time_mode": "custom", "windows": [{"start": "bad", "end": "25:00"}]})
        self.assertEqual(plan["tasks"][WRITE]["windows"], [
            {"start": "00:00", "end": "04:00"}, {"start": "21:00", "end": "23:59"}])
        self.assertFalse(plan["tasks"][PUBLISH]["enabled"])
        self.assertEqual(plan, model.normalize_plan(plan))

    def test_daily_draw_survives_restart_and_unrelated_changes(self):
        plan = plan_for(write={"daily_min": 1, "daily_cap": 4}, publish={"daily_min": 0, "daily_cap": 3})
        observed = set()
        for n in range(12):
            now = TODAY + timedelta(days=n)
            data = planner.materialize_day(now, plan, {})
            cap = data["today_caps"]
            observed.add(cap[WRITE])
            self.assertTrue(1 <= cap[WRITE] <= 4 and 0 <= cap[PUBLISH] <= 3)
            self.assertEqual(len(slots(data, WRITE)), cap[WRITE])
            self.assertEqual(len(slots(data, PUBLISH)), cap[PUBLISH])
            self.assertEqual(planner.summarize(now, plan, data)["plan_total"], sum(cap.values()))
            plan["stock_limit"] += 1
            plan = model.normalize_plan(plan)
            self.assertEqual(planner.materialize_day(now, plan, {})["today_caps"], cap)
            self.assertEqual(planner.materialize_day(now, plan, data)["today_caps"], cap)
        self.assertGreater(len(observed), 1)

    def test_multiple_short_windows_do_not_count_gaps_as_available_time(self):
        plan = plan_for(write={"enabled": False}, publish={"daily_cap": 5, "time_mode": "custom",
            "windows": [{"start": "12:00", "end": "12:10"}, {"start": "19:00", "end": "19:10"}]})
        data = planner.materialize_day(TODAY, plan, {})
        self.assertEqual(len(slots(data, PUBLISH)), 2)
        self.assertEqual(planner.summarize(TODAY, plan, data)["per_type"][PUBLISH]["max_per_day"], 2)
        self.assertTrue(any("排不下" in j["note"] for j in data["schedule"]))

    def test_missed_slot_and_retry_must_wait_for_next_window(self):
        now = TODAY.replace(hour=14, minute=3)
        plan = plan_for(write={"enabled": False}, publish={"daily_cap": 2})
        data = planner.materialize_day(TODAY, plan, {})
        first, second = slots(data, PUBLISH)
        first["planned_at"] = DAY + "T14:00:00"
        second["status"] = "failed"
        self.assertFalse(planner.due_jobs(now, data, plan))
        planner.apply_catch_up(now, plan, data)
        self.assertEqual(first["planned_at"], DAY + "T18:00:00")
        self.assertTrue(planner.plan_retry(now, plan, data, second))
        self.assertEqual(slots(data, PUBLISH)[1]["planned_at"], DAY + "T19:00:00")
        self.assertFalse(planner.due_jobs(now, data, plan))
        self.assertEqual(planner.due_jobs(TODAY.replace(hour=18), data, plan), [first])

    def test_missed_publication_cannot_displace_separate_afternoon_writing(self):
        plan = plan_for(write={"daily_cap": 1, "windows": [{"start": "15:00", "end": "16:00"}]},
                        publish={"daily_cap": 1})
        data = planner.materialize_day(TODAY, plan, {})
        pub, write = slots(data, PUBLISH)[0], slots(data, WRITE)[0]
        original = write["planned_at"]
        pub["planned_at"] = DAY + "T13:55:00"
        planner.apply_catch_up(TODAY.replace(hour=14, minute=9), plan, data)
        self.assertEqual(pub["planned_at"], DAY + "T18:00:00")
        self.assertEqual(write["status"], "planned")
        self.assertEqual(write["planned_at"], original)


class IndependentDispatchTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        override = patch.object(paths, "DATA_ROOT", root.name)
        override.start()
        self.addCleanup(override.stop)
        self.now = TODAY
        self.calls = []
        def execute(job, **kwargs):
            self.calls.append(job.copy())
            return {"ok": True, "status": "done", "units": 1, "qid": "1000"}
        self.scheduler = AutomationScheduler(executor=execute, now_fn=lambda: self.now)

    def test_new_install_starts_disabled_legacy_plan_preserves_existing_schedule(self):
        fresh = store.load_plan()
        self.assertEqual(fresh["schedule_mode"], "independent")
        self.assertFalse(fresh["enabled"])
        store.save_plan({"schedule_mode": "offpeak_peak", "pair_write_publish": True})
        self.assertEqual(store.load_plan()["schedule_mode"], "offpeak_peak")
        self.assertTrue(store.load_plan()["pair_write_publish"])

    def test_actual_tick_outside_old_global_window_and_independent_publish(self):
        plan = plan_for(write={"daily_cap": 1, "windows": [{"start": "01:00", "end": "02:00"}]},
                        publish={"daily_cap": 1, "windows": [{"start": "12:00", "end": "13:00"}]})
        store.save_plan(plan)
        self.scheduler._tick()
        day = store.load_day(DAY)
        for task in (WRITE, PUBLISH):
            self.now = datetime.fromisoformat(slots(day, task)[0]["planned_at"])
            self.scheduler._tick()
        self.assertEqual([call["type"] for call in self.calls], [WRITE, PUBLISH])
        self.assertNotIn("qid", self.calls[-1]["params"])
        self.assertEqual(store.done_counts(DAY), {WRITE: 1, PUBLISH: 1})
        self.assertEqual(self.scheduler.status()["today_caps"], day["today_caps"])

    def test_daily_guard_uses_draw_not_range_max_and_respects_window_gap(self):
        plan = plan_for(publish={"daily_min": 1, "daily_cap": 10})
        cap = independent.daily_cap(DAY, plan, PUBLISH)
        self.assertLess(cap, 10)
        day = {"date": DAY, "schedule": [], "counters": {PUBLISH: cap}}
        job = {"key": "one", "status": "planned", "type": PUBLISH}
        result = self.scheduler._publication_guard(TODAY.replace(hour=13), job, DAY, day, plan)
        self.assertEqual(result["status"], "skipped")
        day["counters"] = {}
        day["schedule"] = [{"type": PUBLISH, "status": "done", "finished_at": DAY + "T13:55:00"}]
        job.update(status="planned")
        self.scheduler._publication_guard(TODAY.replace(hour=14), job, DAY, day, plan)
        self.assertEqual(job["planned_at"], DAY + "T18:00:00")
