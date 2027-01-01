"""闲时高峰排班，使用真实计划归一化和当日重排入口。"""

import unittest
from copy import deepcopy
from datetime import datetime, timedelta

from automation import planner
from automation.model import DEFAULT_PLAN, SCHEDULE_MODES, normalize_plan


NOW = datetime(2026, 12, 31, 8)
WRITE, PUB = "full_chain", "publish_drafts"
LUNCH = ("12:02", "12:30", "12:35", "13:35")
EVENING = ("18:08", "19:15", "19:30", "21:30")
NIGHT = ("21:40", "22:25", "22:30", "23:20")
MORNING = ("08:05", "08:45", "09:00", "10:30")


def plan_for(cap=2, *, publish=None, pair=True, **options):
    return normalize_plan({
        "schedule_mode": "offpeak_peak", "pair_write_publish": pair,
        "tasks": {WRITE: {"daily_cap": cap},
                  PUB: {"daily_cap": cap if publish is None else publish}},
        **options,
    })


def at(job):
    return datetime.fromisoformat(job["planned_at"])


def jobs(data, task):
    return sorted((j for j in data["schedule"]
                   if j["type"] == task and j["status"] == planner.STATUS_PLANNED), key=at)


class OffpeakSchedulerTest(unittest.TestCase):
    def assert_window(self, job, lo, hi):
        self.assertLessEqual(datetime.fromisoformat("2026-12-31T" + lo), at(job))
        self.assertLessEqual(at(job), datetime.fromisoformat("2026-12-31T" + hi))

    def assert_slots(self, data, slots, paired=True):
        writes, pubs = jobs(data, WRITE), jobs(data, PUB)
        self.assertEqual(len(writes), len(slots))
        self.assertEqual(len(pubs), len(slots))
        for write, pub, (w_lo, w_hi, p_lo, p_hi) in zip(writes, pubs, slots):
            self.assert_window(write, w_lo, w_hi)
            self.assert_window(pub, p_lo, p_hi)
            if paired:
                self.assertEqual(pub["paired_write_key"], write["key"])
                self.assertEqual(pub["note"], planner.PAIR_WAIT_NOTE)
                self.assertGreaterEqual(at(pub) - at(write), timedelta(minutes=25))
            else:
                self.assertNotIn("paired_write_key", pub)

    def test_normalization(self):
        self.assertEqual(SCHEDULE_MODES, ("random", "offpeak_peak", "independent"))
        self.assertEqual(DEFAULT_PLAN["schedule_mode"], "random")
        for value in (None, 42, "", "other", " RANDOM "):
            self.assertEqual(normalize_plan({"schedule_mode": value})["schedule_mode"], "random")
        self.assertEqual(normalize_plan({"schedule_mode": " OFFPEAK_PEAK "})["schedule_mode"],
                         "offpeak_peak")

    def test_task_gap_must_be_finite_and_in_range(self):
        for value in ("broken", "NaN", float("inf"), float("-inf"), 0, 4.99, 721, []):
            with self.subTest(value=value):
                plan = plan_for(tasks={WRITE: {"enabled": False, "min_gap_minutes": value},
                                       PUB: {"min_gap_minutes": value}})
                for task in (WRITE, PUB):
                    self.assertIsNone(plan["tasks"][task]["min_gap_minutes"])
                data = planner.materialize_day(NOW, plan, {})
                self.assertFalse(jobs(data, WRITE))
                self.assertEqual(len(jobs(data, PUB)), 3)
        for value in (5, 12.5, 720):
            plan = plan_for(tasks={WRITE: {"min_gap_minutes": value}})
            self.assertEqual(plan["tasks"][WRITE]["min_gap_minutes"], value)

    def test_inactive_lane_ignores_stale_gap_even_after_normalization(self):
        for task, other in ((WRITE, PUB), (PUB, WRITE)):
            for disabled in (True, False):
                with self.subTest(task=task, disabled=disabled):
                    plan = plan_for(5)
                    plan["tasks"][task].update(enabled=not disabled, min_gap_minutes="broken")
                    counts = {} if disabled else {task: 5}
                    data = planner.materialize_day(NOW, plan, {}, counts)
                    self.assertFalse(jobs(data, task))
                    self.assertEqual(len(jobs(data, other)), 5)

    def test_legacy_fingerprint_and_pending_schedule_survive_upgrade(self):
        plan = normalize_plan({})
        legacy = plan.copy()
        del legacy["schedule_mode"]
        self.assertEqual(planner.plan_fingerprint(plan), "d8a629194eff")
        self.assertEqual(planner.plan_fingerprint(plan), planner.plan_fingerprint(legacy))
        data = planner.materialize_day(NOW, legacy, {})
        original = list(data["schedule"])
        planner.materialize_day(NOW.replace(hour=14), plan, data)
        self.assertEqual(data["schedule"], original)
        self.assertNotEqual(data["plan_hash"], planner.plan_fingerprint(plan_for(3)))

    def test_daily_quota_selects_preferred_slots(self):
        for cap, slots in enumerate(([EVENING], [LUNCH, EVENING], [LUNCH, EVENING, NIGHT],
                                     [MORNING, LUNCH, EVENING, NIGHT]), 1):
            for paired in (True, False):
                with self.subTest(cap=cap, paired=paired):
                    data = planner.materialize_day(NOW, plan_for(cap, pair=paired), {})
                    self.assert_slots(data, slots, paired)

    def test_reproducible_minutes_change_across_days(self):
        def minutes(now):
            data = planner.materialize_day(now, plan_for(), {})
            return [at(j).time() for t in (WRITE, PUB) for j in jobs(data, t)]

        self.assertEqual(minutes(NOW), minutes(NOW))
        self.assertNotEqual(minutes(NOW), minutes(NOW + timedelta(days=1)))

    def test_late_start_uses_later_slots_without_skipped_ghosts(self):
        for now, cap, slots in ((NOW.replace(hour=14), 2, [EVENING, NIGHT]),
                                (NOW.replace(hour=19, minute=15), 1, [EVENING]),
                                (NOW.replace(hour=19, minute=15, second=1), 1, [NIGHT])):
            with self.subTest(now=now):
                data = planner.materialize_day(now, plan_for(cap), {})
                self.assert_slots(data, slots)
                self.assertTrue(all(at(j) >= now for j in jobs(data, WRITE)))
                self.assertFalse(any(j["status"] == "skipped" for j in data["schedule"]))

    def test_global_and_task_windows_can_leave_one_feasible_minute(self):
        plan = plan_for(1, window={"start": "18:50", "end": "19:35"})
        plan["tasks"][WRITE]["window"] = {"start": "18:00", "end": "19:15"}
        plan["tasks"][PUB]["window"] = {"start": "19:35", "end": "22:00"}
        data = planner.materialize_day(NOW.replace(hour=19, minute=10), plan, {})
        self.assert_slots(data, [("19:10", "19:10", "19:35", "19:35")])

    def test_resume_after_sleep_replans_missed_pair_and_preserves_single_jobs(self):
        plan = plan_for()
        data = planner.materialize_day(NOW, plan, {})
        singles = [jobs(data, task)[0].copy() for task in ("checkin", "feedback_refresh")]
        planner.apply_catch_up(NOW.replace(hour=14), plan, data)
        self.assert_slots(data, [EVENING, NIGHT])
        self.assertEqual(data["rescheduled"], 2)
        for job in singles:
            self.assertIn(job, data["schedule"])

    def test_overflow_does_not_push_sleeping_pair_past_close(self):
        plan = plan_for(4, catch_up="same_day")
        data = planner.materialize_day(NOW.replace(hour=14), plan, {})
        self.assert_slots(data, [EVENING, NIGHT])
        self.assertEqual(sum(":overflow:" in j["key"] for j in data["schedule"]), 2)
        now = NOW.replace(hour=20)
        planner.apply_catch_up(now, plan, data)
        self.assert_slots(data, [NIGHT])
        keys = [j["key"] for j in data["schedule"]]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(sum(":overflow:" in key for key in keys), 2)
        self.assert_pair_dispatched_until_close(plan, data, now)

    def assert_pair_dispatched_until_close(self, plan, data, now):
        dispatched = []
        expected = [(task, at(jobs(data, task)[0])) for task in (WRITE, PUB)]
        while now <= NOW.replace(hour=23, minute=30):
            planner.materialize_day(now, plan, data)
            planner.apply_catch_up(now, plan, data)
            for job in planner.due_jobs(now, data, plan):
                if job["type"] in (WRITE, PUB):
                    dispatched.append((job["type"], now))
                job.update(status="done", finished_at=now.isoformat())
            now += timedelta(minutes=1)
        self.assertEqual(dispatched, expected)
        self.assertGreaterEqual(dispatched[1][1] - dispatched[0][1],
                                timedelta(minutes=planner.PAIR_PUBLISH_DELAY_MINUTES))

    def test_failed_lunch_pair_does_not_block_remaining_pair_after_sleep(self):
        plan = plan_for(3, catch_up="same_day")
        data = planner.materialize_day(NOW, plan, {})
        self.assert_slots(data, [LUNCH, EVENING, NIGHT])
        write, pub = (jobs(data, task)[0] for task in (WRITE, PUB))
        write.update(status="failed", finished_at="2026-12-31T12:22", note="写作失败")
        pub.update(status="skipped", note=planner.PAIR_FAILED_SKIP_NOTE)
        history = deepcopy([write, pub])
        now = NOW.replace(hour=20, minute=45)
        planner.apply_catch_up(now, plan, data)
        self.assertEqual(data["counters"], {})
        self.assert_slots(data, [NIGHT])
        self.assert_pair_dispatched_until_close(plan, data, now)
        for original in history:
            self.assertIn(original, data["schedule"])
        keys = [j["key"] for j in data["schedule"]]
        self.assertEqual(len(keys), len(set(keys)))

    def test_retry_pair_keeps_its_keys_and_times_during_normal_catch_up(self):
        plan = plan_for(3)
        data = planner.materialize_day(NOW, plan, {})
        write, pub = (jobs(data, task)[0] for task in (WRITE, PUB))
        write.update(key=write["key"].replace(":slot:", ":retry:"),
                     planned_at="2026-12-31T20:15:00")
        pub.update(paired_write_key=write["key"], planned_at="2026-12-31T20:50:00")
        original = deepcopy([write, pub])
        planner.apply_catch_up(NOW.replace(hour=20, minute=45), plan, data)
        for job in original:
            self.assertIn(job, data["schedule"])
        self.assert_slots({"schedule": [j for j in data["schedule"] if j not in original]}, [NIGHT])

    def test_overflow_cleanup_does_not_replace_real_jobs(self):
        plan = plan_for(4)
        for status in (planner.STATUS_FAILED, planner.STATUS_NEEDS_HUMAN, planner.STATUS_PLANNED):
            with self.subTest(status=status):
                data = planner.materialize_day(NOW.replace(hour=14), plan, {})
                write = jobs(data, WRITE)[-1]
                write["status"] = status
                if status == planner.STATUS_PLANNED:
                    write["key"] = write["key"].replace(":slot:", ":retry:")
                    jobs(data, PUB)[-1]["paired_write_key"] = write["key"]
                original = deepcopy([write, jobs(data, PUB)[-1]])
                planner.apply_catch_up(NOW.replace(hour=20), plan, data)
                for job in original:
                    self.assertIn(job, data["schedule"])

    def test_no_catch_up_still_skips_missed_pair(self):
        plan = plan_for(catch_up="none")
        data = planner.materialize_day(NOW, plan, {})
        planner.apply_catch_up(NOW.replace(hour=14), plan, data)
        self.assert_slots(data, [EVENING])
        self.assertEqual(sum(j["status"] == "skipped" for j in data["schedule"]), 2)

    def test_impossible_pair_does_not_publish_stock(self):
        plan = plan_for(1)
        plan["tasks"][PUB]["window"] = {"start": "08:00", "end": "10:30"}
        data = planner.materialize_day(NOW, plan, {})
        self.assertFalse(jobs(data, PUB))
        self.assertTrue(any(j["type"] == PUB and j["status"] == "skipped"
                            and not j["planned_at"] for j in data["schedule"]))

    def test_lunch_only_publish_window_takes_precedence_over_evening_preference(self):
        plan = plan_for(1)
        plan["tasks"][PUB]["window"] = {"start": "12:35", "end": "13:35"}
        self.assert_slots(planner.materialize_day(NOW, plan, {}), [LUNCH])

    def test_missed_lunch_release_keeps_done_write_ahead_of_next_pair(self):
        data = planner.materialize_day(NOW, plan_for(), {})
        write = jobs(data, WRITE)[0]
        write.update(status="done", finished_at="2026-12-31T12:15", produced_qid="first")
        planner.materialize_day(NOW.replace(hour=14), plan_for(min_gap_minutes=61), data)
        first, second = jobs(data, PUB)
        self.assertEqual(first["params"]["qid"], "first")
        self.assert_window(first, *EVENING[2:])
        self.assertGreaterEqual(at(second) - at(first), timedelta(minutes=61))

    def test_switch_keeps_done_write_and_hands_off_its_qid(self):
        plan = plan_for()
        data = planner.materialize_day(NOW, dict(plan, schedule_mode="random"), {})
        old = jobs(data, WRITE)[-1]
        old.update(status="done", finished_at="2026-12-31T12:15:37", produced_qid="qid-1")
        planner.materialize_day(NOW.replace(hour=12, minute=20), plan, data, {WRITE: 1})
        self.assertIn(old, data["schedule"])
        self.assertEqual(len(jobs(data, WRITE)), 1)
        self.assert_window(jobs(data, WRITE)[0], *EVENING[:2])
        first, second = jobs(data, PUB)
        self.assertEqual(first["paired_write_key"], old["key"])
        self.assertEqual(first["params"]["qid"], "qid-1")
        self.assert_window(first, "12:41", "13:35")
        self.assertEqual(second["paired_write_key"], jobs(data, WRITE)[0]["key"])
        self.assertNotIn("qid", second["params"])
        keys = [j["key"] for j in data["schedule"]]
        self.assertEqual(len(set(keys)), len(keys))

    def test_consumed_write_is_not_reused_with_or_without_legacy_link(self):
        for linked in (True, False):
            data = planner.materialize_day(NOW, plan_for(), {})
            write, pub = jobs(data, WRITE)[0], jobs(data, PUB)[0]
            write.update(status="done", produced_qid="used")
            pub.update(status="done")
            if not linked:
                del pub["paired_write_key"]
            planner.materialize_day(NOW.replace(hour=14), plan_for(min_gap_minutes=65), data)
            self.assert_slots(data, [EVENING])
            self.assertNotIn("qid", jobs(data, PUB)[0]["params"])

    def test_late_finish_only_extends_matching_peak_for_short_delay(self):
        for finished, lo, hi in (("13:15", "13:40", "13:55"), ("14:00", "19:30", "21:30")):
            data = planner.materialize_day(NOW, plan_for(), {})
            write = jobs(data, WRITE)[0]
            write.update(status="done", finished_at="2026-12-31T" + finished, produced_qid="late")
            now = datetime.fromisoformat(write["finished_at"])
            planner.materialize_day(now, plan_for(1), data)
            pub, = jobs(data, PUB)
            self.assert_window(pub, lo, hi)
            self.assertEqual(pub["params"]["qid"], "late")

    def test_counter_max_and_actual_completion_anchor(self):
        data = planner.materialize_day(NOW, plan_for(), {})
        pub = jobs(data, PUB)[0]
        pub.update(status="done", finished_at="2026-12-31T20:24:15")
        plan = plan_for(0, publish=3)
        plan["tasks"][PUB]["min_gap_minutes"] = 120
        planner.materialize_day(NOW.replace(hour=20, minute=25), plan, data, {PUB: 2})
        self.assertEqual(len(jobs(data, PUB)), 1)
        self.assert_window(jobs(data, PUB)[0], "22:30", "23:20")

    def test_stock_uses_spare_peak_minutes(self):
        data = planner.materialize_day(NOW, plan_for(1, publish=3), {})
        pubs = jobs(data, PUB)
        self.assertEqual(len(pubs), 3)
        self.assertEqual([j["paired_write_key"] for j in pubs if j.get("paired_write_key")],
                         [jobs(data, WRITE)[0]["key"]])
        self.assert_window(pubs[0], *LUNCH[2:])
        for pub in pubs[1:]:
            self.assert_window(pub, *EVENING[2:])
        self.assertGreaterEqual(at(pubs[2]) - at(pubs[1]), timedelta(minutes=60))

    def test_single_enabled_lane_has_no_dependency(self):
        for task, other in ((WRITE, PUB), (PUB, WRITE)):
            plan = plan_for()
            plan["tasks"][other]["enabled"] = False
            data = planner.materialize_day(NOW, plan, {})
            self.assertFalse(jobs(data, other))
            self.assertEqual(len(jobs(data, task)), 2)
            for job, slot in zip(jobs(data, task), (LUNCH, EVENING)):
                self.assert_window(job, *(slot[:2] if task == WRITE else slot[2:]))
                self.assertNotIn("paired_write_key", job)

    def test_overflow_pairs_and_single_jobs_keep_their_spacing(self):
        plan = plan_for(6)
        for task in ("reply_comment", "prepare_relay"):
            plan["tasks"][task]["enabled"] = True
        for offset in range(14):
            now = NOW + timedelta(days=offset)
            data = planner.materialize_day(now, plan, {})
            for task in ("checkin", "reply_comment", "prepare_relay", "feedback_refresh"):
                self.assertEqual(len(jobs(data, task)), 1)
            self.assertEqual(at(jobs(data, "feedback_refresh")[0]), now.replace(hour=23))
            for task in (WRITE, PUB):
                lane = jobs(data, task)
                self.assertEqual(len(lane), 6)
                self.assertTrue(all(at(b) - at(a) >= timedelta(hours=1)
                                    for a, b in zip(lane, lane[1:])))
            writes = {j["key"]: at(j) for j in jobs(data, WRITE)}
            for pub in jobs(data, PUB):
                self.assertGreaterEqual(at(pub) - writes.pop(pub["paired_write_key"]),
                                        timedelta(minutes=25))
            times = sorted(at(j) for j in data["schedule"] if j["type"] != "feedback_refresh")
            self.assertTrue(all(b - a >= timedelta(minutes=planner.DECOLLISION_MINUTES)
                                for a, b in zip(times, times[1:])))


if __name__ == "__main__":
    unittest.main()
