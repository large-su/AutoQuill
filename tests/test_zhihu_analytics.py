"""创作中心同步及看板融合。浏览器、数据目录和静态资源全部使用离线样本。"""
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from applications.zhihu_story import browser_adapter
from web_drivers.browser_pool import WorkflowCancelled
from webui import browser_tasks, dashboard_analytics, dashboard_api, server
from workflows.creator import published
from workflows.creator import zhihu_analytics as analytics


def response(data=None, status=200, url=""):
    return SimpleNamespace(status=status, ok=status == 200, url=url, json=lambda: data)


def browser(*responses):
    b = mock.Mock()
    b.page.url = "about:blank"
    b.context.request.get.side_effect = responses
    return b


def daily(pv=20, show=100, **extra):
    return dict(pv=pv, show=show, share=2, like=3, upvote=4, comment=5,
                collect=6, publish_cnt=1, click_rate=20, read_finished_rate=50) | extra


class OfficialAnalyticsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "data"
        self.root.mkdir()
        self.path = self.root / "state" / "zhihu_analytics.json"
        self.enterContext(mock.patch("workflows.creator._snapshot.data_dir", return_value=self.root))
        self.enterContext(mock.patch.dict(browser_tasks._ZHIHU_LOGIN_STALE, stale=False, reason=""))

    def save(self, rows, at="2026-12-29T10:00:00+08:00", **sections):
        return analytics.merge_and_save(dict(daily=rows, synced_at=at, **sections))

    def mirror(self, day, reads):
        rows = [dict(aid="1", reads=reads, likes=10, publish_date="2025-12-31")]
        (self.root / f"published_answers_{day}.json").write_text(json.dumps(rows), encoding="utf8")

    def test_fetch_whitelist_rate_units_and_leading_zeros(self):
        private = dict(id="private", name="private", avatar_url="private", phone="private")
        home = dict(**private, level=dict(level=9, score=261443, ratio=58, **private),
                    statistics=dict(total_follower_count=732, today_read_count=689, **private),
                    my_content=dict(answer_num=561, **private))
        portrait = {"content": {"status": "normal", "content": {
            "source": [dict(name="App-推荐", value=0.6895, real_value=724069, id="private")],
            "gender": [dict(name="男", value=0.1795, real_value=3874)],
            "age": [dict(name="25岁以下", value=0.5136, real_value=11084)], **private,
        }}}
        raw = [
            dict(p_date="2026-12-29", pv=0), dict(p_date="2026-12-30", pv=99),
            dict(p_date="2026-12-28", show=120, pv=20, click_rate=0.1667,
                 read_finished_rate=0.1539, upvote=0, **private),
            dict(p_date="2026-12-27", show=0, pv=0), dict(p_date="2026-11-31", pv=1),
            dict(p_date="2026-12-29", show=None, pv=False), None,
        ]
        b = browser(response(raw), response(home), response(portrait))
        payload = analytics.fetch_with_browser(b, today=date(2026, 12, 29))
        requests = b.context.request.get.call_args_list
        self.assertEqual(len(requests), 3)
        self.assertIn("daily?tab=answer&start=2026-07-02&end=2026-12-29", requests[0].args[0])
        self.assertTrue(requests[1].args[0].endswith("/creators/homepage"))
        self.assertTrue(requests[2].args[0].endswith("visitor_portrait?type=all"))
        for call in requests:
            self.assertEqual(call.kwargs["headers"], {
                "Referer": "https://www.zhihu.com/creator/analytics/work/all",
                "Accept": "application/json, text/plain, */*"})
        self.assertEqual(list(payload["daily"]), ["2026-12-28", "2026-12-29"])
        row = payload["daily"]["2026-12-28"]
        self.assertEqual((row["click_rate"], row["read_finished_rate"]), (16.67, 15.39))
        self.assertIsNone(row["like"])
        self.assertEqual(row["upvote"], 0)
        self.assertEqual(payload["portrait"]["source"][0],
                         dict(label="App-推荐", value=0.6895, real_value=724069))
        self.assertEqual(set(payload["portrait"]), {"source", "gender", "age"})
        self.assertEqual(payload["homepage_stats"]["today_read_count"], 689)
        self.assertEqual(payload["my_content"], {"answer_num": 561})
        self.assertEqual(payload["level"]["score"], 261443)
        self.assertNotIn("private", json.dumps(payload))
        payload["level"].update(private)
        payload.update(private, synced_at="2026-12-29T10:00:00+08:00")
        analytics.merge_and_save(payload)
        text = self.path.read_text(encoding="utf8")
        for word in (*private, "private"):
            self.assertNotIn(f'"{word}"', text)
        self.assertEqual(analytics.load()["daily"]["2026-12-28"], row)

    def test_rolling_window_atomic_merge_and_cache(self):
        start = date(2026, 1, 1)
        rows = {(start + timedelta(days=i)).isoformat(): daily() for i in range(181)}
        self.save(rows, level={"score": 100})
        report = dashboard_analytics.get_history_report("all")
        self.assertEqual(len(report["points"]), 181)
        self.assertEqual(report["meta"]["missing_days"], 0)
        report["official"]["level"]["score"] = 0
        self.assertEqual(dashboard_analytics.get_history_report()["official"]["level"]["score"], 100)
        self.save({"2026-06-30": daily(31), "2026-07-01": daily(12)})
        updated = dashboard_analytics.get_history_report("all")
        self.assertEqual(updated["meta"]["snapshot_days"], 182)
        self.assertEqual(updated["cards"]["reads"]["period_total"], 180 * 20 + 43)
        self.assertEqual(updated["official"]["level"]["score"], 100)
        before = analytics.load()
        with mock.patch.object(analytics.os, "replace", side_effect=OSError):
            with self.assertRaises(OSError):
                self.save({"2026-01-01": daily(99)})
        self.assertEqual(analytics.load(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_partial_today_and_cutoff(self):
        rows = {"2026-12-28": daily(), "2026-12-29": daily(0, 0)}
        with mock.patch.object(dashboard_analytics, "_beijing_today", return_value=date(2026, 12, 29)):
            self.save(rows)
            report = dashboard_analytics.get_history_report("7d")
            self.assertEqual(report["official"]["today"]["pv"], 0)
            self.assertEqual(report["official"]["official_days"], 2)
            self.assertEqual(report["meta"]["last_date"], "2026-12-28")
            self.assertEqual(report["meta"]["official_days"], 1)
            self.assertEqual([p["day"] for p in report["points"]], ["2026-12-28"])
            self.assertEqual(report["cards"]["reads"]["latest_delta"], 20)
            self.save(rows, "2026-12-29T22:30:00+08:00")
            self.assertEqual(len(dashboard_analytics.get_history_report()["points"]), 2)
            self.save(rows)
            self.mirror("2026-12-29", 130)
            last = dashboard_analytics.get_history_report()["points"][-1]
            self.assertEqual((last["day"], last["cum"]["reads"]), ("2026-12-29", 130))

    def test_stale_sync_expires_today_and_empty_daily_preserves_sections(self):
        rows = {"2026-12-28": daily(), "2026-12-29": daily(15, 80)}
        self.save(rows, "2026-12-29T10:00:00+08:00")
        # 跨日（次日 12-30）未再同步时：12-29 不再误标为今日盘中，且完整保留在曲线中
        with mock.patch.object(dashboard_analytics, "_beijing_today", return_value=date(2026, 12, 30)):
            report = dashboard_analytics.get_history_report("7d")
            self.assertIsNone(report["official"]["today"])
            self.assertEqual([p["day"] for p in report["points"]], ["2026-12-28", "2026-12-29"])
        # 官方日度失败为空时，已成功拉取的等级与画像仍保留透传
        self.path.unlink()
        self.save({}, "2026-12-29T10:00:00+08:00", level={"level": 9, "score": 261443},
                  portrait={"gender": [{"label": "女", "value": 0.82, "real_value": 100}]})
        with mock.patch.object(dashboard_analytics, "_beijing_today", return_value=date(2026, 12, 29)):
            partial = dashboard_analytics.get_history_report("7d")
            self.assertFalse(partial["official"]["available"])
            self.assertEqual(partial["official"]["level"]["level"], 9)
            self.assertEqual(partial["official"]["portrait"]["gender"][0]["label"], "女")

    def test_weighted_cards_and_period_comparisons(self):
        rows = {"2026-12-15": daily(10, 100, share=1, read_finished_rate=25)}
        rows["2026-12-22"] = daily(10, 50, share=1, read_finished_rate=10)
        rows["2026-12-28"] = daily(60, 150, share=3, click_rate=40, read_finished_rate=80)
        self.save(rows)
        report = dashboard_analytics.get_history_report("7d")
        cards = report["cards"]
        self.assertEqual(cards["impressions"], dict(
            available=True, period_total=200, latest_delta=150, latest_day="2026-12-28",
            latest_gap_days=1, daily_avg=100, prev_total=100, change_pct=100))
        self.assertEqual(cards["shares"]["period_total"], 4)
        self.assertEqual(cards["shares"]["change_pct"], 300)
        self.assertEqual(cards["ctr"], dict(available=True, period_rate=35, latest_rate=40,
                         latest_day="2026-12-28", prev_rate=10, change_pp=25))
        self.assertEqual(cards["read_finished_rate"], dict(
            available=True, period_rate=70, latest_rate=80, latest_day="2026-12-28",
            prev_rate=25, change_pp=45))
        last = report["points"][-1]
        self.assertEqual(last["delta"], last["daily_rate"])
        self.assertEqual(last["delta"], dict(
            impressions=150, reads=60, likes=4, comments=5, collects=6, favors=3, shares=3,
            published=1, ctr=40, read_finished_rate=80, like_rate=6.67, followers=None))

    def test_mixed_snapshot_priority_and_missing_values(self):
        self.mirror("2026-01-01", 100)
        self.mirror("2026-01-02", 90)
        self.mirror("2026-02-05", 200)
        self.save({"2026-02-04": daily(40), "2026-02-05": daily(37),
                   "2026-02-06": {"show": 0, "pv": 0}})
        result = dashboard_analytics.get_history_report("all")
        meta = result["meta"]
        self.assertTrue(meta["exceeds_zhihu_30d"])
        self.assertEqual((meta["first_date"], meta["last_date"]), ("2026-01-01", "2026-02-06"))
        self.assertEqual((meta["span_days"], meta["snapshot_days"], meta["official_days"]), (36, 5, 3))
        baseline, local, first, second, last = result["points"]
        self.assertEqual(baseline["day"], "2026-01-01")
        self.assertIsNone(baseline["delta"]["reads"])
        self.assertEqual((local["source"], local["delta"]["reads"]), ("local_snapshot", 0))
        for key in ("impressions", "ctr", "shares", "read_finished_rate"):
            self.assertIsNone(local["daily_rate"][key])
        self.assertEqual(first["cum"]["reads"], 130)
        self.assertEqual(second["cum"]["reads"], 200)
        self.assertEqual(second["delta"]["reads"], 37)
        self.assertEqual((second["source"], second["is_gap"], second["gap_days"]), ("official", False, 1))
        self.assertIsNone(last["delta"]["like_rate"])
        self.assertIsNone(last["delta"]["likes"])
        self.assertEqual(result["cards"]["reads"]["period_total"], 77)
        self.assertEqual(len(dashboard_analytics.load_daily_snapshots()), 3)

    def test_local_gap_and_official_fill_count_each_day_once(self):
        self.mirror("2026-12-20", 100)
        self.mirror("2026-12-23", 150)
        self.save({"2026-12-21": daily(20), "2026-12-22": daily(12)})
        result = dashboard_analytics.get_history_report("7d")
        self.assertEqual(result["points"][-1]["delta"]["reads"], 50)
        self.assertEqual(result["cards"]["reads"]["period_total"], 50)
        self.assertEqual(result["cards"]["reads"]["daily_avg"], 16.7)
        self.assertEqual(result["cards"]["reads"]["latest_delta"], 18)
        self.assertEqual(result["cards"]["likes"]["latest_delta"], 0)
        self.assertEqual(result["cards"]["ctr"]["period_rate"], 16)

    def test_fallback_read_only_and_empty_http_shape(self):
        self.assertEqual(analytics.load(), {})
        result = TestClient(server.app).get("/api/dashboard/history").json()
        self.assertEqual(len(result["cards"]), 12)
        self.assertFalse(self.path.parent.exists())
        self.mirror("2026-01-01", 100)
        self.mirror("2026-01-03", 140)
        original = dashboard_analytics.get_history_report()
        self.assertEqual(original["cards"]["reads"]["period_total"], 40)
        self.assertNotIn("source", original["points"][0])
        self.assertNotIn("official_days", original["meta"])
        self.assertFalse(original["official"]["available"])
        for key in ("impressions", "ctr", "shares", "read_finished_rate"):
            self.assertFalse(original["cards"][key]["available"])
        self.path.parent.mkdir()
        for content in ("{invalid", "[]", '{"daily":{"2026-13-10":{"show":2}}}'):
            self.path.write_text(content, encoding="utf8")
            self.assertEqual(dashboard_analytics.get_history_report(), original)

    def test_funnel_daily_replace_and_append(self):
        rows = {"one": dict(impressions=90, pv=10, new_follows=2, upvotes=3),
                "two": dict(impressions=100, pv=30, new_follows=4, upvotes=6)}
        for at in ("10:00", "23:00", "23:00"):
            self.assertTrue(analytics.record_funnel_daily(rows, f"2026-12-28T{at}:00+08:00"))
        self.assertFalse(analytics.record_funnel_daily(rows, "2026-12-28T08:00:00+08:00"))
        self.assertTrue(analytics.record_funnel_daily({"three": {"impressions": 0}},
                                                     "2026-12-28T16:00:00Z"))
        path = self.root / "state" / "funnel_daily.jsonl"
        first, second = map(json.loads, path.read_text(encoding="utf8").splitlines())
        self.assertEqual(first, dict(day="2026-12-28", observed_at="2026-12-28T23:00:00+08:00",
                         covered=2, impressions=190, pv=40, upvotes=9, new_follows=6, ctr=21.05))
        self.assertEqual(second["day"], "2026-12-29")
        self.assertIsNone(second["ctr"])

    def test_independent_failures_login_redirect_and_cancel(self):
        b = browser(response([dict(p_date="2026-01-01", pv=2)]), TimeoutError(), response(status=503))
        self.assertEqual(analytics.sync_with_browser(b)["daily"]["2026-01-01"]["pv"], 2)
        old = self.path.read_bytes()
        for failure in (response(status=401), response(status=403), response(url="https://www.zhihu.com/signin")):
            with self.assertRaises(browser_adapter.ZhihuLoginRequired):
                analytics.fetch_with_browser(browser(failure))
            self.assertIsNone(analytics.sync_with_browser(browser(failure)))
        with self.assertRaises(WorkflowCancelled):
            analytics.sync_with_browser(browser(WorkflowCancelled()))
        self.assertIsNone(analytics.sync_with_browser(browser(TimeoutError(), response({}), response({}))))
        self.assertEqual(self.path.read_bytes(), old)

    def test_scrape_sidecars_independent_of_raw_snapshot(self):
        raw = [dict(aid="1", title="标题", metrics={"阅读": "10", "赞同": "1"})]
        funnel = {"1": {"impressions": 50, "pv": 10, "upvotes": 1, "new_follows": 0}}
        b = browser(response({"id": "fixture", "follower_count": 5}))
        b._safe_evaluate.side_effect = lambda js: raw if js == published._EXTRACT_JS else 1
        with (mock.patch.object(browser_adapter, "ZhihuBrowser", return_value=b),
              mock.patch.object(published.time, "sleep"),
              mock.patch.object(published, "_fetch_realtime_funnel", return_value=funnel),
              mock.patch.object(analytics, "sync_with_browser", side_effect=OSError) as sync,
              mock.patch("core.evolution.ingest_snapshot", return_value=1),
              mock.patch("core.feedback_loop.attach_snapshot_rows")):
            self.assertEqual(len(published.scrape()), 1)
        sync.assert_called_once_with(b, data_dir=self.root)
        self.assertEqual(b.context.request.get.call_count, 1)
        mirror = next(self.root.glob("published_answers_*.json"))
        self.assertEqual(json.loads(mirror.read_text(encoding="utf8")), raw)
        record = json.loads((self.path.parent / "funnel_daily.jsonl").read_text(encoding="utf8"))
        self.assertEqual((record["covered"], record["ctr"]), (1, 20))

    def test_standalone_browser_close_and_account_observation(self):
        b = browser(response([dict(p_date="2026-01-01", pv=10)]),
                    response({"statistics": {"total_follower_count": 0}}),
                    response({}), response({"id": "fixture-account"}))
        with mock.patch.object(browser_adapter, "ZhihuBrowser", return_value=b) as create:
            result = analytics.sync_official_analytics()
        create.assert_called_once_with(headless=True)
        b.close.assert_called_once()
        self.assertTrue(result["ok"])
        self.assertEqual(result["official_days"], 1)
        self.assertNotIn("fixture-account", self.path.read_text(encoding="utf8"))
        record = json.loads((self.path.parent / "account_metrics.jsonl").read_text(encoding="utf8"))
        self.assertEqual((record["id"], record["count"]), ("fixture-account", 0))
        expired = browser()
        expired.page.url = "https://www.zhihu.com/signin"
        with mock.patch.object(browser_adapter, "ZhihuBrowser", return_value=expired):
            self.assertTrue(analytics.sync_official_analytics()["need_login"])
        expired.close.assert_called_once()
        self.assertTrue(browser_tasks.zhihu_login_stale()["stale"])

    def test_sync_post_busy_reentry_and_stale(self):
        client = TestClient(server.app)
        endpoint = "/api/dashboard/sync-official"
        success = dict(ok=True, synced_at="2026-12-29T10:00:00+08:00", official_days=181, today=None)
        with mock.patch.object(analytics, "sync_official_analytics") as sync:
            with mock.patch.object(dashboard_api, "browser_busy", return_value=["看板刷新"]):
                self.assertEqual(client.post(endpoint).json()["status"], "busy")
            with dashboard_api._OFFICIAL_SYNC_LOCK:
                self.assertEqual(client.post(endpoint).json()["status"], "busy")
            sync.assert_not_called()
            sync.return_value = dict(ok=False, need_login=True, message="登录过期")
            self.assertTrue(client.post(endpoint).json()["need_login"])
            self.assertTrue(browser_tasks.zhihu_login_stale()["stale"])
            sync.side_effect = RuntimeError("private")
            self.assertFalse(client.post(endpoint).json()["ok"])
            sync.side_effect = None
            sync.return_value = success
            self.assertEqual(client.post(endpoint).json(), success)
            self.assertFalse(browser_tasks.zhihu_login_stale()["stale"])

    def test_http_sync_then_history_uses_new_observations(self):
        client = TestClient(server.app)
        history = "/api/dashboard/history?window=7d"
        self.assertFalse(client.get(history).json()["available"])
        b = browser(response([dict(p_date="2026-01-02", pv=30, show=120, click_rate=0.25)]),
                    response({"level": {"level": 9}, "statistics": {"today_read_count": 31}}),
                    response(status=502))
        with mock.patch.object(browser_adapter, "ZhihuBrowser", return_value=b):
            synced = client.post("/api/dashboard/sync-official").json()
        self.assertTrue(synced["ok"])
        report = client.get(history).json()
        self.assertEqual(report["official"]["synced_at"], synced["synced_at"])
        self.assertEqual(report["official"]["homepage_stats"], {"today_read_count": 31})
        self.assertEqual(report["official"]["level"], {"level": 9})
        self.assertIsNone(report["official"]["portrait"])
        self.assertEqual(report["cards"]["ctr"]["period_rate"], 25)
        self.assertEqual(report["points"][0]["source"], "official")
        self.assertEqual(b.context.request.get.call_count, 3)

    def test_v7_static_nested_no_cache_and_traversal(self):
        static = self.root / "static"
        sub = static / "v7" / "lib"
        sub.mkdir(parents=True)
        (static / "outside.js").write_text("secret", encoding="utf8")
        client = TestClient(server.app)
        # 与服务启动时相同，先展开 Windows 临时目录的 8.3 短路径。
        with mock.patch.object(server, "_STATIC_DIR", static.resolve()):
            for ext, media in (("js", "application/javascript"), ("css", "text/css"),
                               ("svg", "image/svg+xml"), ("png", "image/png")):
                (sub / f"test.{ext}").write_bytes(b"fixture")
                result = client.get(f"/v7/lib/test.{ext}")
                self.assertEqual(result.content, b"fixture")
                self.assertEqual(result.headers["cache-control"], "no-store")
                self.assertTrue(result.headers["content-type"].startswith(media))
            for path in ("%2e%2e/outside.js", "..%5coutside.js", "%2Foutside.js",
                         "lib", "missing.js", "lib/test.js%00", "C%3A/outside.js"):
                self.assertEqual(client.get("/v7/" + path).status_code, 404, path)
