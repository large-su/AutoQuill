"""已发布内容看板的离线历史与路由回归测试。"""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import feedback_archive
from webui import dashboard_analytics as analytics
from webui import dashboard_api
from workflows.creator import published


def work(aid="a", reads=100, likes=10, day="2025-01-01", **extra):
    return dict(aid=aid, reads=reads, likes=likes, comments=0, collects=0, favors=0,
                publish_date=day, title=aid, content="") | extra


class DashboardAnalyticsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "data"
        self.data.mkdir()
        patch = mock.patch("workflows.creator._snapshot.data_dir", return_value=self.data)
        patch.start()
        self.addCleanup(patch.stop)

    def seed(self, day, rows, **kwargs):
        stamp = kwargs.pop("observed_at", day + "T12:00:00+08:00")
        return feedback_archive.save(rows, stamp, archive_dir=self.data / "feedback_archive",
                                     **kwargs)

    def mirror(self, day, rows):
        path = self.data / f"published_answers_{day}.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        return path

    def followers(self, entries):
        path = self.data / "state" / "account_metrics.jsonl"
        path.parent.mkdir(exist_ok=True)
        records = [dict(at=t, id=i, count=n, source="zhihu_me") for t, i, n in entries]
        path.write_text("\n".join(json.dumps(x) for x in records) + "\n{broken\n", encoding="utf-8")
        return path

    def test_45_days_windows_and_period_comparison(self):
        first = date(2026, 1, 1)
        for i in range(46):
            # 最后七天每天 +20 阅读、+3 赞，之前每天 +10 阅读、+1 赞。
            extra = max(0, i - 38)
            self.seed((first + timedelta(days=i)).isoformat(),
                      [work(reads=100 + 10 * (i + extra), likes=10 + i + 2 * extra)])
        for window, n in [("7d", 7), ("30d", 30), ("90d", 45), ("180d", 45), ("all", 45)]:
            report = analytics.get_history_report(window)
            meta = report["meta"]
            self.assertTrue(meta["exceeds_zhihu_30d"])
            self.assertEqual((meta["span_days"], meta["snapshot_days"], meta["missing_days"]),
                             (45, 46, 0))
            self.assertEqual(report["window"], window)
            self.assertEqual(meta["window_points"], n)
            self.assertEqual(len(report["points"]), n)
            self.assertEqual(report["points"][0]["day"], (first + timedelta(days=46 - n)).isoformat())
            self.assertEqual(meta["window_end"], "2026-02-15")
            self.assertEqual(report["cards"]["reads"]["period_total"], n * 10 + 70)
            if n == 45:
                self.assertIsNone(report["cards"]["reads"]["prev_total"])
        cards = analytics.get_history_report("7d")["cards"]
        self.assertEqual(cards["reads"]["change_pct"], 100.0)
        self.assertEqual(cards["reads"]["prev_total"], 70)
        self.assertEqual(cards["reads"]["daily_avg"], 20.0)
        self.assertEqual(cards["likes"]["change_pct"], 200.0)
        self.assertEqual(cards["comments"]["prev_total"], 0)
        self.assertIsNone(cards["comments"]["change_pct"])
        self.assertEqual(cards["like_rate"]["prev_rate"], 10.0)
        self.assertEqual(cards["like_rate"]["period_rate"], 15.0)
        self.assertEqual(cards["like_rate"]["change_pp"], 5.0)
        self.assertEqual(analytics.get_history_report()["cards"]["reads"]["prev_total"], 150)
        self.assertEqual(analytics.get_history_report("bad"), analytics.get_history_report("30d"))

    def test_gap_with_new_publication(self):
        self.seed("2026-01-01", [work()])
        self.seed("2026-01-04", [work(reads=140, likes=13),
                                 work("new", 21, 2, "2026-01-02", comments=2)])
        result = analytics.get_history_report()
        self.assertEqual(result["meta"]["missing_days"], 2)
        self.assertEqual(len(result["points"]), 1)
        point = result["points"][0]
        self.assertEqual((point["prev_day"], point["day"]), ("2026-01-01", "2026-01-04"))
        self.assertTrue(point["is_gap"])
        self.assertEqual(point["gap_days"], 3)
        self.assertEqual(point["delta"]["reads"], 61)
        self.assertEqual(point["delta"]["published"], 1)
        self.assertEqual(point["daily_rate"]["reads"], 20)
        self.assertEqual(point["daily_rate"]["comments"], 0.7)
        self.assertEqual(point["daily_rate"]["published"], 0.3)
        self.assertEqual(point["daily_rate"]["like_rate"], 8.2)
        self.assertEqual(result["cards"]["reads"]["daily_avg"], 20.3)
        self.assertEqual(result["cards"]["reads"]["latest_gap_days"], 3)

    def test_daily_read_rounding_and_report_isolation(self):
        self.seed("2026-01-01", [work()])
        self.seed("2026-01-03", [work(reads=105)])
        point = analytics.get_history_report()["points"][0]
        self.assertEqual(point["daily_rate"]["reads"], 3)
        point["delta"]["reads"] = 999
        self.assertEqual(analytics.get_history_report()["cards"]["reads"]["period_total"], 5)

    def test_high_water_survives_drop_and_window_boundary(self):
        for day, reads, likes in [("01", 1188, 8), ("02", 1, 2), ("09", 1205, 9)]:
            # 另一篇保持稳定，整份快照仍然有效。
            self.seed("2026-01-" + day, [work(reads=reads, likes=likes), work("b", 500)])
        report = analytics.get_history_report("all")
        fall, recovery = report["points"]
        self.assertEqual(fall["cum"]["reads"], 501)
        self.assertEqual(fall["delta"]["reads"], 0)
        self.assertIsNone(fall["delta"]["like_rate"])
        self.assertEqual(fall["anomaly_count"], 1)
        self.assertEqual(report["meta"]["anomaly_points"], 1)
        self.assertEqual(recovery["delta"]["reads"], 17)
        self.assertEqual(recovery["delta"]["likes"], 1)
        self.assertEqual(analytics.get_history_report("7d")["cards"]["reads"]["period_total"], 17)

    def test_old_work_first_seen_or_missing_then_returning(self):
        self.seed("2026-01-01", [work()])
        self.seed("2026-01-02", [work("old", 300), work("unknown", 8, day="")])
        self.seed("2026-01-03", [work(reads=105), work("old", 312)])
        first, second = analytics.get_history_report()["points"]
        self.assertEqual(first["delta"]["reads"], 8)
        self.assertEqual(first["delta"]["published"], 0)
        self.assertEqual(second["delta"]["reads"], 17)
        self.assertEqual(second["cum"]["reads"], 417)

    def test_followers_use_latest_account_and_own_observation_gaps(self):
        for i in range(1, 6):
            self.seed(f"2026-01-0{i}", [work()])
        self.followers([
            ("2026-01-03T13:00:00+08:00", "private", 25),
            ("2026-01-01T05:00:00Z", "private", 20),
            ("2026-01-03T01:00:00Z", "private", 22),
            ("2026-01-02T16:00:00Z", "other", 999),
            ("2026-01-03T17:00:00Z", "private", 24),
            ("2026-01-06T01:00:00Z", "other", True),
            ("2026-01-06T01:00:00Z", "other", -1),
            ("2026-01-07", "other", 500),
        ])
        report = analytics.get_history_report()
        self.assertNotIn("private", json.dumps(report))
        self.assertNotIn("other", json.dumps(report))
        self.assertEqual(report["meta"]["follower_first_date"], "2026-01-01")
        self.assertEqual(report["meta"]["follower_days"], 3)
        points = report["points"]
        self.assertEqual([p["cum"]["followers"] for p in points], [None, 25, 24, None])
        self.assertEqual([p["delta"]["followers"] for p in points], [None, 5, -1, None])
        self.assertEqual(points[1]["daily_rate"]["followers"], 2.5)
        card = report["cards"]["followers"]
        self.assertEqual((card["cum_latest"], card["period_delta"], card["latest_delta"]), (24, 4, -1))
        self.assertEqual(card["latest_day"], "2026-01-04")
        self.assertIsNone(card["prev_delta"])

    def test_follower_periods_include_observations_between_work_snapshots(self):
        for day in ("01", "08", "15"):
            self.seed("2026-01-" + day, [work()])
        self.followers([(f"2026-01-{day}T02:00:00Z", "account", count)
                        for day, count in [("01", 10), ("08", 12), ("11", 15), ("15", 18)]])
        report = analytics.get_history_report("7d")
        self.assertEqual(len(report["points"]), 1)
        self.assertEqual(report["points"][0]["delta"]["followers"], 3)
        card = report["cards"]["followers"]
        self.assertEqual((card["period_delta"], card["prev_delta"], card["change_pct"]),
                         (6, 2, 200.0))

    def test_follower_partial_prior_coverage_suppresses_misleading_pop(self):
        for day in ("2026-10-25", "2026-11-28", "2026-12-28"):
            self.seed(day, [work()])
        # 粉丝监测仅在上一 30 日窗口末尾才开始（11-26 起），不应与完整 30 日做失真环比
        self.followers([
            ("2026-11-26T10:00:00+08:00", "account", 703),
            ("2026-11-28T23:00:00+08:00", "account", 706),
            ("2026-12-28T23:00:00+08:00", "account", 732),
        ])
        card = analytics.get_history_report("30d")["cards"]["followers"]
        self.assertEqual((card["cum_latest"], card["period_delta"]), (732, 26))
        self.assertIsNone(card["prev_delta"])
        self.assertIsNone(card["change_pct"])

    def test_recent_nearest_baseline_and_no_baseline(self):
        self.seed("2026-01-01", [work(reads=10)])
        self.seed("2026-01-16", [work()])
        self.assertEqual(analytics.get_recent_work_deltas(), ({}, 0))
        self.seed("2026-01-19", [work(reads=130, collects=4)])
        self.seed("2026-01-25", [work(reads=145, likes=9, comments=5, collects=6, favors=1),
                                 work("new", 20, 4, "2026-01-20"), work("old", 350)])
        values, span = analytics.get_recent_work_deltas()
        self.assertEqual(span, 6)
        self.assertEqual(values["a"], dict(reads=15, likes=0, comments=5, collects=2, favors=1))
        self.assertEqual(values["new"]["reads"], 20)
        self.assertIsNone(values["old"])

    def test_same_day_sources_timezone_and_quality_fallback(self):
        for i in range(1, 4):
            day = f"2026-01-0{i}"
            stamp = day + "T23:00:00+08:00"
            self.seed(day, [{"aid": "a", "metrics": {"reads": 40},
                             "_observation": {"observed_at": stamp, "source": "fresh"}}],
                      source="state-import", observed_at=stamp)
            if i > 1:
                self.mirror(day, [work(reads=50)])
        self.seed("2026-01-03", [work(reads=60)], source="legacy-import",
                  legacy_file="published_answers_2026-01-03.json")
        self.mirror("2026-01-04", [work(reads=70)])
        self.seed("2026-01-04", [work(reads=75)], observed_at="2026-01-03T16:00:00Z")
        self.seed("2026-01-04", [work(reads=80)], observed_at="2026-01-04T03:00:00Z")
        self.seed("2026-01-04", [work(reads=0, likes=0)])
        self.seed("2026-01-05", [work(reads=1, likes=0)])
        self.seed("2026-01-06", [])
        self.seed("2026-01-07", [work(reads=0, likes=0)])
        self.mirror("2026-01-08", [{"aid": "b", "publish": "12-31 10:00",
                                    "metrics": {"阅读": "1.2万", "赞同": "0"}}])
        before = {p: p.read_bytes() for p in self.data.rglob("*.json")}
        report = analytics.get_history_report()
        self.assertEqual(report["meta"]["snapshot_days"], 5)
        self.assertEqual([p["cum"]["reads"] for p in report["points"]], [50, 60, 80, 12000])
        self.assertEqual(report["points"][0]["delta"]["reads"], 10)
        self.assertEqual(report["points"][-1]["gap_days"], 4)
        self.assertEqual(report["points"][-1]["delta"]["reads"], 0)
        self.assertEqual(before, {p: p.read_bytes() for p in self.data.rglob("*.json")})

    def test_cache_isolated_and_invalidated_by_each_source(self):
        day = "2026-01-01"
        path = self.mirror(day, [work()])
        with mock.patch.object(feedback_archive, "load", wraps=feedback_archive.load) as load:
            with ThreadPoolExecutor(max_workers=4) as pool:
                reports = list(pool.map(analytics.get_history_report, ["7d", "all", "90d", "30d"]))
            self.assertEqual(load.call_count, 1)
            self.assertTrue(all(r["cards"]["reads"]["cum_latest"] == 100 for r in reports))
            self.mirror(day, [work(reads=1234)])
            self.assertEqual(analytics.get_history_report()["cards"]["reads"]["cum_latest"], 1234)
            self.seed(day, [work(reads=567)])
            self.assertEqual(analytics.get_history_report()["cards"]["reads"]["cum_latest"], 567)
            self.followers([(day + "T01:00:00Z", "user", 0)])
            self.assertEqual(analytics.get_history_report()["cards"]["followers"]["cum_latest"], 0)
            self.assertEqual(load.call_count, 4)
        other = self.data.parent / "other"
        other.mkdir()
        (other / path.name).write_bytes(path.read_bytes())
        with mock.patch("workflows.creator._snapshot.data_dir", return_value=other):
            self.assertEqual(analytics.get_history_report()["cards"]["reads"]["cum_latest"], 1234)
            self.assertEqual(analytics.get_history_report(data_dir=self.data)["cards"]["reads"]["cum_latest"], 567)

    def test_same_day_archive_addition_and_corruption_invalidate_cache(self):
        day = "2026-01-01"
        self.seed(day, [work()])
        self.assertEqual(analytics.get_history_report()["cards"]["reads"]["cum_latest"], 100)
        later = self.seed(day, [work(reads=200)], observed_at=day + "T23:00:00+08:00")
        self.assertEqual(analytics.get_history_report()["cards"]["reads"]["cum_latest"], 200)
        Path(later["path"]).write_text("{}", encoding="utf-8")
        self.assertEqual(analytics.get_history_report()["cards"]["reads"]["cum_latest"], 100)

    def test_empty_and_single_snapshot(self):
        empty = analytics.get_history_report()
        self.assertFalse(empty["available"])
        self.assertFalse(empty["has_deltas"])
        self.assertEqual(empty["points"], [])
        self.assertIsNone(empty["meta"]["first_date"])
        self.assertEqual(set(empty["cards"]), {"published", "likes", "reads", "collects", "comments",
                                                "favors", "like_rate", "followers"})
        self.assertFalse(empty["cards"]["followers"]["available"])
        self.assertIsNone(empty["cards"]["followers"]["period_delta"])
        self.assertIsNone(published.summarize_funnel([])["avg_ctr"])
        self.assertEqual(published.summarize([])["median_reads"], 0)
        self.seed("2026-01-01", [work()])
        single = analytics.get_history_report()
        self.assertTrue(single["available"])
        self.assertFalse(single["has_deltas"])
        self.assertEqual(len(single["points"]), 1)
        baseline = single["points"][0]
        self.assertEqual(baseline["gap_days"], 0)
        self.assertIsNone(baseline["prev_day"])
        self.assertIsNone(baseline["delta"]["reads"])
        self.assertEqual(baseline["cum"]["reads"], 100)
        self.assertIsNone(single["cards"]["reads"]["latest_delta"])
        self.assertEqual(analytics.get_recent_work_deltas(), ({}, 0))

    def test_sort_missing_last_in_both_directions_and_zero_is_valid(self):
        for key in ("impressions", "ctr", "recent_reads_7d", "recent_likes_7d",
                    "likes_per_day", "like_rate"):
            rows = [work("missing"), work("zero", **{key: 0}), work("high", **{key: 2}),
                    work("null", **{key: None})]
            for direction, expected in [("asc", ["zero", "high"]), ("desc", ["high", "zero"])]:
                result = published.filter_rows(rows, sort=key, direction=direction)
                self.assertEqual([r["aid"] for r in result], expected + ["missing", "null"])
        self.assertEqual(published._engagement_rates(work(day="", reads=0))["like_rate"], 0.0)
        self.assertIsNone(published.summarize_funnel([work(impressions=0)])["avg_ctr"])

    def test_dashboard_and_history_endpoints(self):
        self.seed("2026-01-01", [work("a", 90, 4), work("b", 100, 20)])
        text = "开头 \n  正文" + "文" * 120 + "末尾关键字"
        self.mirror("2026-01-08", [
            work("a", 100, 10, content=text, genre="甜文", comments=4, collects=2),
            work("b", 200, 40, content="", genre="甜文", favors=4, collects=1),
            work("c", 110, 1, content="", genre="悬疑"),
        ])
        state = self.data / "state"
        state.mkdir()
        (state / "funnel_metrics.json").write_text(json.dumps({"metrics": {
            "a": {"impressions": 2000, "ctr": 0.05, "new_follows": 3, "upvote_rate": 0.1},
            "b": {"impressions": 1000, "ctr": 0.2, "new_follows": 2},
        }}), encoding="utf-8")
        app = FastAPI()
        dashboard_api.register_dashboard(app)
        with mock.patch("core.evolution.refresh_status", return_value={"ok": True}), TestClient(app) as client:
            def dashboard(**params):
                response = client.get("/api/dashboard", params=params)
                self.assertEqual(response.status_code, 200)
                return response.json()

            for key, order in [("like_rate", "bac"), ("impressions", "abc"),
                               ("recent_reads_7d", "bac"), ("ctr", "bac")]:
                payload = dashboard(sort=key)
                self.assertEqual("".join(r["aid"] for r in payload["rows"]), order)
            self.assertIsNone(payload["rows"][-1]["recent_reads_7d"])
            self.assertEqual(payload["funnel_summary"]["total"], 3)
            self.assertEqual(payload["funnel_summary"]["covered"], 2)
            payload = dashboard(genre="甜文", sort="impressions")
            self.assertEqual((payload["total"], payload["all_total"]), (2, 3))
            self.assertEqual(payload["genres"], [{"name": "甜文", "count": 2}, {"name": "悬疑", "count": 1}])
            self.assertEqual(payload["recent_span_days"], 7)
            self.assertEqual(payload["feedback_refresh"], {"ok": True})
            self.assertEqual(payload["funnel_summary"], dict(covered=2, total=2, sum_impressions=3000,
                             sum_reads_covered=300, avg_ctr=10.0, sum_new_follows=5))
            stats = payload["stats"]
            self.assertEqual((stats["median_reads"], stats["median_likes"]), (150, 25))
            self.assertEqual((stats["avg_engage"], stats["like_rate"], stats["collect_rate"]),
                             (30.5, 16.67, 1.0))
            row = payload["rows"][0]
            self.assertNotIn("content", row)
            self.assertEqual(row["excerpt"], " ".join(text.split())[:120] + "…")
            self.assertEqual((row["like_rate"], row["upvote_rate"]), (10.0, 0.1))
            self.assertEqual((row["recent_reads_7d"], row["recent_likes_7d"], row["recent_span_days"]),
                             (10, 6, 7))
            self.assertEqual(dashboard(q="末尾关键字")["total"], 1)
            history = client.get("/api/dashboard/history", params={"window": "7d"})
            self.assertEqual(history.status_code, 200)
            self.assertEqual(history.json()["window"], "7d")
            self.assertEqual(history.json()["points"][0]["delta"]["reads"], 110)
            self.assertEqual(client.get("/api/dashboard/history?window=bad").json()["window"], "30d")
            self.mirror("2026-01-30", [work("a", 400, genre="甜文")])
            no_base = dashboard()
            self.assertIsNone(no_base["recent_span_days"])
            self.assertIsNone(no_base["rows"][0]["recent_reads_7d"])


if __name__ == "__main__":
    unittest.main()
