"""7.3.1 独立时段、数量与实际派发。全部使用隔离台账，不接触浏览器。"""

from datetime import datetime, timedelta
import tempfile
import unittest
from unittest.mock import patch

from automation import independent, model, planner, store
from automation.scheduler import AutomationScheduler
from core import evolution, paths, progress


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
    def test_three_from_empty_stock_every_publication_has_a_draft(self):
        plan = plan_for(write={"time_mode": "random"},
                        publish={"time_mode": "random", "daily_cap": 3})
        for n in range(30):
            now = TODAY + timedelta(days=n)
            data = planner.materialize_day(now, plan, {})
            jobs = sorted(data["schedule"], key=lambda j: j["planned_at"])
            self.assertEqual(len(jobs), 6)
            balance = 0
            for job in jobs:
                self.assertTrue(job["planned_at"])
                balance += 1 if job["type"] == WRITE else -1
                self.assertGreaterEqual(balance, 0, (now, jobs))
            self.assertEqual(balance, 0)

    def test_reserve_the_last_publication_and_make_room_at_stock_limit(self):
        cfg = {"daily_cap": 3, "min_gap_minutes": 60,
               "windows": [{"start": "14:00", "end": "16:15"}]}
        plan = plan_for(write=cfg, publish=cfg, stock_limit=1)
        for stock, pair in [(0, [WRITE, PUBLISH]), (1, [PUBLISH, WRITE])]:
            data = planner.materialize_day(TODAY, plan, {}, stock=stock)
            jobs = sorted(data["schedule"], key=lambda j: j["planned_at"])
            self.assertEqual([j["type"] for j in jobs], pair * 3)
            self.assertEqual([j["planned_at"][11:16] for j in jobs],
                             ["14:00", "14:15", "15:00", "15:15", "16:00", "16:15"])
            before = [j["planned_at"] for j in jobs]
            planner.materialize_day(TODAY.replace(hour=12), plan, data, stock=stock)
            self.assertEqual([j["planned_at"] for j in jobs], before)

    def test_only_existing_stock_can_be_published_before_writing_opens(self):
        plan = plan_for(write={"windows": [{"start": "18:00", "end": "22:00"}]},
                        publish={"windows": [{"start": "12:00", "end": "14:00"}]})
        data = planner.materialize_day(TODAY, plan, {}, stock=1)
        self.assertEqual(sum(bool(j["planned_at"]) for j in slots(data, PUBLISH)), 1)
        self.assertEqual(len(slots(data, WRITE)), 3)
        summary = planner.summarize(TODAY, plan, data)["per_type"][PUBLISH]
        self.assertEqual((summary["available"], summary["scheduled"], summary["waiting"]), (1, 1, 1))
        planner.materialize_day(TODAY.replace(hour=11), plan, data, stock=2)
        self.assertTrue(all(j["planned_at"] for j in slots(data, PUBLISH)))
        self.assertEqual(len(slots(data, PUBLISH)), 2)

    def test_existing_day_loses_stock_without_losing_a_slot_or_changing_quota(self):
        plan = plan_for(write={"daily_cap": 1, "windows": [{"start": "14:00", "end": "17:00"}]},
                        publish={"daily_cap": 1})
        data = planner.materialize_day(TODAY, plan, {}, stock=1)
        pub, = slots(data, PUBLISH)
        pub["planned_at"] = DAY + "T12:00:00"
        keys = [j["key"] for j in data["schedule"]]
        planner.materialize_day(TODAY.replace(hour=12), plan, data, stock=0)
        self.assertGreaterEqual(pub["planned_at"][11:13], "18")
        self.assertEqual([j["key"] for j in data["schedule"]], keys)
        self.assertFalse(planner.due_jobs(TODAY.replace(hour=12), data, plan))

    def test_upgrade_recovers_only_confirmed_empty_attempts_from_today(self):
        plan = plan_for(write={"daily_cap": 1, "time_mode": "random"},
                        publish={"daily_cap": 2, "time_mode": "random"})
        data = planner.materialize_day(TODAY, plan, {})
        data.pop("draft_stock", None)
        empty, review = slots(data, PUBLISH)
        empty.update(status="skipped", note="草稿箱里没有可发布的草稿", planned_at=DAY + "T00:01:00")
        review.update(status="skipped", note="上次发布待核对", planned_at=DAY + "T00:05:00")
        now = TODAY.replace(minute=10)
        for _ in range(2):
            planner.materialize_day(now, plan, data, stock=0)
        recovered, = slots(data, PUBLISH)
        self.assertNotIn(recovered["key"], (empty["key"], review["key"]))
        self.assertEqual(empty["status"], "skipped")
        self.assertGreater(recovered["planned_at"], slots(data, WRITE)[0]["planned_at"])

    def test_ledger_partial_completion_and_no_double_deduction_of_current_stock(self):
        plan = plan_for(write={"enabled": False}, publish={"daily_cap": 3})
        data = planner.materialize_day(TODAY, plan, {}, stock=3)
        planner.materialize_day(TODAY, plan, data, {PUBLISH: 1}, stock=2)
        self.assertEqual(len(slots(data, PUBLISH)), 2)
        self.assertTrue(all(j["planned_at"] for j in slots(data, PUBLISH)))

    def test_no_catchup_does_not_resurrect_a_missed_writing(self):
        plan = plan_for(write={"daily_cap": 1, "windows": [{"start": "08:00", "end": "08:30"}]},
                        publish={"daily_cap": 1}, catch_up="none")
        data = planner.materialize_day(TODAY, plan, {}, stock=0)
        now = TODAY.replace(hour=10)
        planner.materialize_day(now, plan, data, stock=0)
        planner.apply_catch_up(now, plan, data)
        self.assertFalse(slots(data, WRITE))
        self.assertTrue(slots(data, PUBLISH)[0]["stock_wait"])
        self.assertFalse(planner.next_job(now, data))

    def test_actual_completion_repositions_the_next_write_and_publication_together(self):
        cfg = {"time_mode": "random", "daily_cap": 2, "min_gap_minutes": 60}
        plan = plan_for(write=cfg, publish=cfg)
        data = planner.materialize_day(TODAY, plan, {}, stock=0)
        first, second = slots(data, WRITE)
        sent, pending = slots(data, PUBLISH)
        first.update(status="done", finished_at=DAY + "T10:40:00")
        sent.update(status="done", finished_at=DAY + "T10:45:00")
        second["planned_at"] = DAY + "T11:00:00"
        pending["planned_at"] = DAY + "T11:15:00"
        planner.materialize_day(TODAY.replace(hour=10, minute=46), plan, data, stock=0)
        self.assertGreaterEqual(second["planned_at"], DAY + "T11:40:00")
        self.assertGreaterEqual(pending["planned_at"], DAY + "T11:55:00")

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
        self.scheduler = AutomationScheduler(executor=self.execute, now_fn=lambda: self.now)

    def save_draft(self, qid):
        name = f"test-{qid}.md"
        text = f"第{qid}号稿件。"
        with patch.object(evolution, "_code_id", return_value="fixture"), \
                patch.object(evolution, "_now", return_value=self.now.isoformat()):
            evolution.record_generation(name, text, settings={}, studio_meta={"strategy": "v730"})
            evolution.record_draft(f"https://www.zhihu.com/question/{qid}", name,
                                   story_text=text, rendered_html=f"<p>{text}</p>")

    def execute(self, job, **kwargs):
        self.calls.append(job.copy())
        if job["type"] == WRITE:
            qid = str(1000 + len(self.calls))
            self.save_draft(qid)
        else:
            qid, digest = next(iter(evolution.pending_writing_drafts().items()))
            evolution.record_publication({"ok": True, "qid": qid, "draft_content_fingerprint": digest})
        return model.job_result("done", "完成", units=1, qid=qid)

    def advance(self):
        self.scheduler._tick()
        job = planner.next_job(self.now, store.load_day(DAY))
        if job:
            self.now = max(self.now, datetime.fromisoformat(job["planned_at"]))
        return job

    def test_real_ticks_three_writes_three_publications_through_restart(self):
        store.save_plan(plan_for(write={"time_mode": "random"},
                                 publish={"time_mode": "random", "daily_cap": 3}))
        for _ in range(3):
            self.assertTrue(self.advance())
        self.scheduler = AutomationScheduler(executor=self.execute, now_fn=lambda: self.now)
        for _ in range(4):
            self.advance()
        self.assertEqual(store.done_counts(DAY), {WRITE: 3, PUBLISH: 3})
        self.assertEqual(len(self.calls), 6)
        self.assertFalse(evolution.pending_writing_drafts())

    def test_online_empty_then_new_draft_preserves_slot_without_repeated_attempts(self):
        self.save_draft("101")
        store.save_plan(plan_for(write={"daily_cap": 1, "windows": [{"start": "15:00", "end": "17:00"}]},
                                 publish={"daily_cap": 1}))
        self.scheduler._tick()
        data = store.load_day(DAY)
        pub, = slots(data, PUBLISH)
        pub["planned_at"] = DAY + "T12:00:00"
        store.save_day(DAY, data)
        self.now = TODAY.replace(hour=12)
        empty = model.job_result("skipped", "已被移除", empty_drafts=evolution.pending_writing_drafts())
        with patch.object(self.scheduler, "_execute", return_value=empty) as execute:
            for _ in range(3):
                self.scheduler._tick()
            execute.assert_called_once()
        self.assertFalse(store.done_counts(DAY))
        self.assertEqual(self.advance()["type"], WRITE)
        self.assertEqual(self.advance()["key"], pub["key"])
        self.assertGreaterEqual(self.now.hour, 18)
        self.assertIsNone(self.advance())
        self.assertEqual(store.done_counts(DAY), {WRITE: 1, PUBLISH: 1})

    def test_manual_stock_and_pending_submissions_do_not_fill_publication_slots(self):
        self.save_draft("101")
        self.save_draft("102")
        digest = evolution.pending_writing_drafts()["101"]
        store.append_ledger({"day": DAY, "type": PUBLISH, "key": "prior", "status": "running",
                             "publication_pending": {"qid": "101", "fingerprint": digest}})
        progress.save(progress.build_snapshot(day=DAY, at=DAY + "T00:01:00", draft_payload={"count": 4}))
        self.assertEqual(store.draft_inventory(DAY, {}), (1, 4))
        progress.save(progress.build_snapshot(day=DAY, at=DAY + "T00:02:00", draft_payload={"count": 0}))
        self.assertEqual(store.draft_inventory(DAY, {}), (0, 0))
        self.now = TODAY.replace(hour=1)
        self.save_draft("103")
        self.assertEqual(store.draft_inventory(DAY, {}), (1, 1))

    def test_publish_only_empty_does_not_poll_website_and_releases_when_saved(self):
        store.save_plan(plan_for(write={"enabled": False}, publish={"daily_cap": 1}))
        self.now = TODAY.replace(hour=12)
        self.assertIsNone(self.advance())
        self.assertEqual(self.scheduler.status()["summary"]["per_type"][PUBLISH]["waiting"], 1)
        self.save_draft("100")
        self.assertTrue(self.advance() or self.calls)
        self.advance()
        self.assertEqual(store.done_counts(DAY), {PUBLISH: 1})

    def test_draft_edited_between_selection_and_claim_keeps_the_publication(self):
        self.save_draft("101")
        store.save_plan(plan_for(write={"enabled": False}, publish={"daily_cap": 1}))
        self.advance()
        selected = self.scheduler._prepare_tick()
        self.assertIsNotNone(selected)
        evolution.mark_changed_draft("101", evolution.pending_writing_drafts()["101"])
        self.scheduler._run_job(*selected)
        self.assertFalse(self.calls)
        remaining, = slots(store.load_day(DAY), PUBLISH)
        self.assertTrue(remaining["stock_wait"])
        self.assertFalse(remaining["planned_at"])

    def test_stock_full_at_execution_gives_the_publication_priority_then_writes(self):
        self.save_draft("101")
        store.save_plan(plan_for(write={"daily_cap": 1, "time_mode": "random"},
                                 publish={"daily_cap": 1, "time_mode": "random"}, stock_limit=2))
        self.scheduler._tick()
        data = store.load_day(DAY)
        slots(data, WRITE)[0]["planned_at"] = DAY + "T10:00:00"
        slots(data, PUBLISH)[0]["planned_at"] = DAY + "T12:00:00"
        store.save_day(DAY, data)
        self.now = TODAY.replace(hour=10)
        full = model.job_result("skipped", "库存满", stock_full=True)
        with patch.object(self.scheduler, "_execute", return_value=full):
            self.scheduler._tick()
        self.assertEqual(self.advance()["type"], PUBLISH)
        self.assertEqual(self.advance()["type"], WRITE)
        self.assertIsNone(self.advance())
        self.assertEqual(store.done_counts(DAY), {WRITE: 1, PUBLISH: 1})

    def test_late_writing_and_retry_do_not_use_up_the_publication(self):
        store.save_plan(plan_for(write={"daily_cap": 1, "time_mode": "random"},
                                 publish={"daily_cap": 1, "time_mode": "random"}, catch_up="same_day"))
        self.scheduler._tick()
        data = store.load_day(DAY)
        slots(data, WRITE)[0]["planned_at"] = DAY + "T10:00:00"
        slots(data, PUBLISH)[0]["planned_at"] = DAY + "T10:15:00"
        store.save_day(DAY, data)
        self.now = TODAY.replace(hour=10)
        with patch.object(self.scheduler, "_execute", return_value=model.job_result("failed", "写作超时")):
            self.scheduler._tick()
        self.assertEqual(self.advance()["type"], WRITE)
        self.assertGreaterEqual(self.now, TODAY.replace(hour=10, minute=20))
        self.scheduler._tick()
        self.now += timedelta(minutes=45)
        self.assertFalse(store.done_counts(DAY).get(PUBLISH))
        self.assertEqual(self.advance()["type"], PUBLISH)
        self.assertIsNone(self.advance())
        self.assertEqual(store.done_counts(DAY), {WRITE: 1, PUBLISH: 1})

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
