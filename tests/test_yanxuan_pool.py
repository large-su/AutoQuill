# -*- coding: utf-8 -*-
"""盐选元数据蓄水池的离线契约测试。

所有样本都在临时目录中构造。这里不启动浏览器，也不向知乎发出请求。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import requests

from core import yanxuan_pool as yp
from webui import yanxuan_pool_api as api
from workflows.creator import yanxuan_scanner as ys

TODAY = date(2027, 1, 2)
SAFE = dict(safe=True, busy=False, warning="", minutes_until_next=None)


def _item(title="追妻火葬场", section="100", likes=1200, **extra):
    row = {
        "title": title,
        "url": f"https://www.zhihu.com/market/paid_column/10/section/{section}?km_channel=feed",
        "labels": ["言情"],
        "likes": likes,
        "comments": 11,
        "desc": "一段元数据简介",
        "space_type": "ShortSpace",
        "est_pub_date": "2026-12-20",
        "channel": "home",
    }
    row.update(extra)
    return row


class YanxuanPoolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pool = self.root / "yanxuan_pool.json"
        self.staging = self.root / "staging"
        self.staging.mkdir()
        self.db = self.root / "corpus.sqlite3"

    def tearDown(self):
        self.tmp.cleanup()

    def _db(self, rows=(), published=True):
        con = sqlite3.connect(self.db)
        columns = """
            id integer primary key, kind text not null, source_key text not null,
            content_sha256 text not null, title text not null, author text default '',
            url text default '', qid text default '', likes integer, comments integer,
            chars integer default 0, genre_hint text default '', content text default '',
            source_path text default '', collected_at text default '', updated_at text default ''
        """
        if published:
            columns += ", published_at text"
        con.execute(f"create table reference_stories ({columns})")
        for i, row in enumerate(rows, 1):
            values = {
                "kind": "yanxuan_member", "source_key": row.get("source_key", f"yanxuan:10:{i}"),
                "content_sha256": str(i), "title": row["title"], "author": row.get("author", "作者"),
                "url": row.get("url", f"https://www.zhihu.com/market/paid_column/10/section/{i}"),
                "likes": row.get("likes"), "comments": row.get("comments"), "chars": row.get("chars", 5000),
                "genre_hint": row.get("genre_hint", "言情"), "content": "",
                "published_at": row.get("published_at", "2026-12-20") if published else None,
            }
            names = ["kind", "source_key", "content_sha256", "title", "author", "url",
                     "likes", "comments", "chars", "genre_hint", "content", "published_at"]
            if not published:
                names.remove("published_at")
            vals = [values[n] for n in names]
            marks = ",".join("?" for _ in vals)
            con.execute(
                f"insert into reference_stories ({','.join(names)}) values ({marks})", vals
            )
        con.commit()
        con.close()

    def _seed(self, *items):
        (self.staging / "latest_catalog.json").write_text(
            json.dumps({"all_items": items}), encoding="utf-8")
        return yp.load_pool(self.pool, self.staging)

    def _scanner(self, fetcher=None, **options):
        opts = dict(cookie_provider=lambda: {}, wait=lambda _: None, guard=lambda: SAFE)
        opts.update(options)
        scanner = ys.PoolScanner(self.pool, self.db, self.staging,
                                 fetcher=fetcher or (lambda *_: {}), **opts)
        self.addCleanup(scanner.join)
        self.addCleanup(scanner.stop)
        return scanner

    def _cards(self, **kw):
        return yp.list_cards(self.pool, self.db, today=TODAY, **kw)

    def test_seed_priority_isolation_and_metadata_only(self):
        path = self.staging / "2027-01-02_master_catalog_v3.json"
        path.write_text(json.dumps({"all_items": [
            _item(content="不得保存正文"), _item(section="2", space_type="LongSpace"),
            _item(url="https://www.zhihu.com/question/1"),
            _item(url="https://example.com/market/paid_column/2/section/3")]}), encoding="utf-8")
        with patch.object(yp.paths, "data", side_effect=AssertionError("意外访问真实目录")):
            self.assertEqual(yp.load_pool(self.pool)["cards"], {})
            self.assertFalse(self.pool.exists())
        (self.staging / "latest_catalog.json").write_text(
            json.dumps({"all_items": [_item("低优先级", "3")]}), encoding="utf-8")
        with patch.object(yp, "pool_path", return_value=self.pool):
            data = yp.load_pool()
        self.assertEqual(len(data["cards"]), 1)
        card = next(iter(data["cards"].values()))
        self.assertEqual(card["url"], _item()["url"].split("?")[0])
        self.assertEqual(card["source_key"], "yanxuan:10:100")
        self.assertEqual(card["norm_title"], "追妻火葬场")
        self.assertNotIn("content", card)
        self.assertEqual(data["runs"][0]["note"], "继承历史扫盘底池")
        self.assertEqual(data["runs"][0]["run_id"], "seed_initial")
        path.unlink()
        self.assertEqual(yp.load_pool(self.pool, self.staging), data)
        self.assertIsNone(self._scanner().summary()["kpis"]["latest_run"])
        self.assertEqual(self._cards(status="latest_new")["total"], 0)
        self.assertFalse(self.db.exists())

    def test_corrupt_pool_preserved(self):
        self.pool.write_text("{bad", encoding="utf-8")
        with self.assertRaises(ValueError):
            self._seed(_item())
        self.assertEqual(self.pool.read_text(encoding="utf-8"), "{bad")

    def test_precise_block_rules(self):
        for label in ("追妻火葬场", "亲情火葬场", "火葬场"):
            self.assertFalse(yp.block_reason(_item(title=label, labels=[label])))
        for title in ("鬼屋", "守灵", "冥婚", "灵异", "科普：雨", "第 12 章", "为什么相爱"):
            self.assertTrue(yp.block_reason(_item(title)))
        self.assertTrue(yp.block_reason(_item(labels=["恐怖"])))
        self.assertTrue(yp.block_reason(_item(desc="突遇一只恶鬼")))

    def test_real_time_archive_union_by_title_and_key(self):
        self._seed(_item("改名前", "5"), _item("同 名！", "7", 1800),
                   _item("同名", "8", 8000), _item("重 逢。", "9"))
        self._db([dict(title="改名后", source_key="yanxuan:10:5", published_at="2026-12-20"),
                  dict(title="仅入库早期作品", published_at="2025-02-01"),
                  dict(title="重逢", published_at="2024-01-02")])
        kpis = self._scanner().summary(TODAY)["kpis"]
        self.assertEqual((kpis["pool_total"], kpis["archived_total"], kpis["pool_archived_matched"]),
                         (4, 3, 2))
        self.assertEqual(self._cards()["total"], 1)
        self.assertEqual(self._cards()["items"][0]["likes"], 8000)
        archived = self._cards(status="archived")
        self.assertEqual(archived["total"], 3)
        saved = {c["title"]: c for c in archived["items"]}
        self.assertEqual(saved["改名后"]["likes"], 1200)
        self.assertEqual(saved["仅入库早期作品"]["chars"], 5000)
        self.assertEqual(saved["仅入库早期作品"]["author"], "作者")
        self.assertEqual(self._cards(status="archived", year="2025")["total"], 1)
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE reference_stories SET kind='other' WHERE title='重逢'")
        con.close()
        self.assertEqual(self._cards(status="archived")["total"], 2)
        self.assertEqual(self._cards()["total"], 2)

    def test_old_database_and_snowflake_year(self):
        url = _item(section="2121195127708375038")["url"]
        self._db([dict(title="旧表", url=url), dict(title="未知年代", url="")], published=False)
        out = self._scanner().summary(TODAY)
        self.assertEqual({r["year"]: r["archived"] for r in out["by_year"]},
                         {"2026": 1, "未知": 1})
        self.assertEqual(self._cards(status="archived", year="2026")["items"][0]["est_pub_date"],
                         "2026-12-29")
        known = yp.normalize_card(_item(url=url, published_at=1735689600000), "run")
        self.assertEqual(known["est_pub_date"], "2025-01-01")

    def test_summary_tiers_thresholds_history_and_scores(self):
        data = self._seed(*[_item(f"作品{i}", str(i), likes, est_pub_date="2026-12-01")
                            for i, likes in enumerate([50000, 10000, 5000, 1000, 999, 499, None])],
                          _item("达标", "10", 500, est_pub_date="2026-12-15"),
                          _item("惊悚", "11", 60000), _item("旧书", "12", 5000, est_pub_date="2025-03-01"))
        data["runs"] += [dict(mode="light", run_id=f"r{i}") for i in range(33)]
        self.pool.write_text(json.dumps(data), encoding="utf-8")
        out = self._scanner().summary(TODAY)
        self.assertEqual(len(out["runs"]), 30)
        self.assertEqual(out["runs"][0]["run_id"], "r32")
        k = out["kpis"]
        self.assertEqual((k["qualifying_unarchived"], k["qualifying_10k_plus"],
                          k["qualifying_2026"], k["qualifying_2025"], k["qualifying_2024"]),
                         (6, 2, 5, 1, 0))
        self.assertEqual((k["low_lt500"], k["unknown_likes"], k["blocked_total"]), (1, 1, 1))
        self.assertEqual(k["mid_500_999"], 1)
        self.assertEqual(self._cards(status="low_likes")["total"], 2)
        yr = out["by_year"][0]
        self.assertEqual([yr[key] for key in ("year", "total_pool", "uncol_50k", "uncol_10k_50k",
                                               "uncol_10k", "uncol_5k_10k", "uncol_1k_5k",
                                               "uncol_qualifying", "uncol_500_999", "blocked")],
                         ["2026", 9, 1, 1, 2, 1, 1, 5, 2, 1])
        items = self._cards(status="candidate_all", sort="likes")["items"]
        self.assertEqual(items[0]["comp_score"], round(50000 / 32**0.55, 1))
        self.assertEqual(items[0]["velocity"], 1562.5)
        self.assertEqual(items[-1]["comp_score"], -1.0)
        self.assertEqual(items[-1]["status"], "unknown_likes")
        self.assertEqual(self._cards(status="blocked")["total"], 1)
        self.assertEqual(self._cards(q="达标")["total"], 1)

    def test_filters_pagination_and_sort(self):
        self._seed(*[_item(f"作品{i}", str(i), 1000 + i, est_pub_date=f"2025-04-{25-i:02d}")
                     for i in range(23)], _item("早年", "99", 800, est_pub_date="2021-06-06"))
        out = self._cards(sort="likes", page=2, page_size=10, q="言情", year="2025", min_likes=1002)
        self.assertEqual((out["total"], out["total_pages"], len(out["items"])), (21, 3, 10))
        self.assertEqual(out["items"][0]["title"], "作品12")
        self.assertEqual(self._cards(sort="newest")["items"][0]["title"], "作品0")
        self.assertEqual(self._cards(status="low_likes", year="older")["items"][0]["status"], "mid_likes")
        self.assertEqual(self._cards(status="all", q="元数据")["total"], 24)
        self.assertEqual(self._cards(status="candidate_all", sort="recent_seen")["total"], 24)
        self.assertEqual(self._cards(page=5, page_size=10)["items"], [])

    def test_realistic_modules_filters_offsets_merge_and_increment(self):
        self._seed(_item("旧卡", "1", 1700))
        first = next(iter(yp.load_pool(self.pool)["cards"].values()))
        queries, delays = [], []
        def fetch(url, cookies):
            query = parse_qs(urlsplit(url).query)
            queries.append(query)
            if len(queries) == 1:
                boards = [{"head": {"type": kind, "filters": [
                    {"key": key, "name": name} for key, name in
                    [("1", "言情"), ("4", "其他"), ("20", "其他"), ("9", "鬼故事")]]},
                    "content_list": [_item(kind, str(i + 10), 10000)]}
                    for i, kind in enumerate(["a", "b", "c", "d", "well"])]
                return {"data": [
                    {"module_type": "billboard", "module_data": {"data": {"data": boards}}},
                    {"module_type": "today_read", "module_data": {"data": {"content_list": [
                        _item("旧卡", "1", 3000, comments=15, labels=["言情", "婚恋"], desc="更长的元数据简介")]}}},
                    {"module_type": "feed_card", "module_data": {"data": {"content_list": [
                        _item("灵异", "30", 9000), _item("新书", "31", 2000)]}}}]}
            if len(queries) == 2:
                return {"content_list": [_item("旧卡", "1", 100, comments=None)]}
            return {"data": []}

        scanner = self._scanner(fetch, wait=delays.append)
        self.assertTrue(scanner.start()["ok"])
        scanner.join()
        state = scanner.status()
        self.assertEqual(state["status"], "done", state)
        self.assertEqual([q["billboard_type"][0] for q in queries[1:5]], list("abcd"))
        self.assertTrue(all(q["billboard_filter"] == ["1"] for q in queries[1:5]))
        self.assertEqual([int(q["offset"][0]) for q in queries[5:]],
                         [base + i*10 for base in (0, 0, 1000) for i in range(30)])
        self.assertEqual(len([d for d in delays if 8 <= d <= 12]), 2)
        self.assertEqual((state["new_cards"], state["new_qualifying"], state["new_10k_plus"]), (6, 5, 4))
        self.assertEqual(state["new_2026_qualifying"], 5)
        self.assertEqual(self._cards(status="latest_new")["total"], 6)
        old = yp.load_pool(self.pool)["cards"][first["url"]]
        self.assertEqual(old["first_seen_at"], first["first_seen_at"])
        self.assertEqual(old["first_run_id"], "seed_initial")
        self.assertEqual((old["likes"], old["comments"], old["seen_count"]), (3000, 15, 3))
        self.assertEqual(old["labels"], ["言情", "婚恋"])
        self.assertEqual(old["desc"], "更长的元数据简介")
        self.assertEqual(self._cards(q="旧卡")["items"][0]["is_latest_new"], False)
        self.assertEqual(yp.load_pool(self.pool)["runs"][-1], state["last_run"])

    def test_deep_scan_search_and_browser_lease(self):
        offsets, visits = [], []
        def fetch(url, cookies):
            if "offset=" in url:
                offsets.append(int(parse_qs(urlsplit(url).query)["offset"][0]))
            return {}

        page = MagicMock(url="https://www.zhihu.com/search")
        def goto(url, **kw):
            visits.append(parse_qs(urlsplit(url).query)["q"][0])
            response = MagicMock(url="https://www.zhihu.com/api/v4/search_v3", status=200)
            response.json.return_value = {"data": [{"object": _item("搜索书", "88")},
                                                   {"object": _item("长篇", "89", is_mid_long=True)}]}
            page.on.call_args.args[1](response)
            return None

        page.goto.side_effect = goto
        scanner = self._scanner(fetch)
        with patch.object(ys.browser_tasks, "try_acquire_browser_task", return_value=(True, "")) as admit, \
                patch.object(ys.browser_tasks, "release_browser_task") as release, \
                patch("applications.zhihu_story.browser_adapter.ZhihuBrowser") as browser:
            browser.return_value.__enter__.return_value.page = page
            scanner.start("deep", ["  ", "甲", "甲 ", "乙", "丙", "丁", "戊", "己"])
            scanner.join()
        self.assertEqual(scanner.status()["status"], "done", scanner.status())
        self.assertEqual(offsets, [base + 10*i for base in (0, 0, 1000, 0, 2500, 4500) for i in range(35)])
        self.assertEqual(visits, list("甲乙丙丁戊"))
        self.assertEqual(page.mouse.wheel.call_count, 15)
        admit.assert_called_once()
        release.assert_called_once()
        self.assertEqual(self._cards(status="all")["total"], 1)

    def test_raw_card_fields_and_body_error_stop(self):
        row = {"title": "<em>春</em>日", "url": _item()["url"], "subtitle": "2.3 万赞",
               "description": "简介", "labels": [{"name": "言情"}], "commentCount": 32,
               "spaceType": "ShortSpace"}
        replies = iter([{"data": [{"moduleType": "feed_card", "moduleData": {
            "data": {"contentList": [row]}}}]}, {"error": {"code": 403}}])
        scanner = self._scanner(lambda *_: next(replies))
        scanner.start()
        scanner.join()
        self.assertEqual(scanner.status()["status"], "rate_limited")
        self.assertEqual(scanner.status()["requests"], 2)
        card = self._cards()["items"][0]
        self.assertEqual((card["title"], card["desc"], card["labels"], card["likes"], card["comments"]),
                         ("春日", "简介", ["言情"], 23000, 32))

    def test_cookie_lease_released_before_http_and_signin(self):
        with patch.object(ys.browser_tasks, "try_acquire_browser_task", return_value=(True, "")), \
                patch.object(ys.browser_tasks, "release_browser_task") as release, \
                patch.object(ys.browser_tasks, "mark_zhihu_login_stale") as stale, \
                patch("applications.zhihu_story.browser_adapter.ZhihuBrowser") as browser:
            active = browser.return_value.__enter__.return_value
            active.page.url = "https://www.zhihu.com/signin"
            scanner = self._scanner(cookie_provider=ys._cookies)
            scanner.start()
            scanner.join()
            self.assertTrue(scanner.status()["need_login"])
            self.assertEqual(scanner.status()["status"], "error")
            stale.assert_called_once()
            release.assert_called_once()
            active.page.url = ys._HOME
            active.page.goto.return_value = None
            active.context.cookies.return_value = [{"name": "z_c0", "value": "secret"}]
            seen = []
            def fetch(url, cookies):
                seen.append((release.call_count, cookies["z_c0"]))
                return {}
            scanner = self._scanner(fetch, cookie_provider=ys._cookies)
            scanner.start()
            scanner.join()
            self.assertEqual(seen[0], (2, "secret"))
            self.assertNotIn("secret", self.pool.read_text(encoding="utf-8"))

    def test_rate_limit_preserves_partial_results_without_retry(self):
        for code in (401, 403, 429, 451):
            with self.subTest(code=code):
                response = requests.Response()
                response.status_code = code
                replies = iter([{"feed_card": [_item(f"作品{code}", str(code))]}, response])
                scanner = self._scanner(lambda *_: next(replies))
                scanner.start()
                scanner.join()
                state = scanner.status()
                self.assertEqual(state["status"], "rate_limited")
                self.assertEqual(state["requests"], 2)
                self.assertEqual(state["last_run"]["new_cards"], 1)
                self.assertEqual(self._cards(status="latest_new")["items"][0]["title"], f"作品{code}")
                self.assertEqual(yp.load_pool(self.pool)["runs"][-1]["status"], "rate_limited")

    def test_three_consecutive_errors_and_reset(self):
        replies = [requests.Timeout(), requests.Timeout(), {"data": [_item()]}] + [requests.Timeout()] * 3
        scanner = self._scanner(MagicMock(side_effect=replies))
        scanner.start()
        scanner.join()
        self.assertEqual(scanner.status()["status"], "error")
        self.assertEqual(scanner.status()["requests"], 6)
        self.assertEqual(self._cards()["total"], 1)

    def test_locked_database_at_finish_does_not_lose_results(self):
        self._seed(_item("同 名", "101", 20000))
        replies = iter([{"data": [_item("同名", "102", 1100), _item("新书", "103", 1300)]},
                        {"status_code": 429}])
        live = []
        scanner = self._scanner(lambda *_: next(replies), wait=lambda _: live.append(scanner.status()))
        with patch.object(yp, "read_archive", side_effect=[[], sqlite3.OperationalError("locked")]):
            scanner.start()
            scanner.join()
        self.assertEqual(live[0]["new_qualifying"], 1)
        self.assertEqual(scanner.status()["status"], "rate_limited")
        data = yp.load_pool(self.pool)
        self.assertEqual(len(data["cards"]), 3)
        self.assertEqual(data["runs"][-1]["new_qualifying"], 1)
        self.assertIn("参考库不可读", data["runs"][-1]["note"])

    def test_busy_schedule_warning_and_automatic_stop(self):
        guard = dict(SAFE, safe=False, busy=True, warning="调度中")
        scanner = self._scanner(lambda *_: {"data": [_item()]}, guard=lambda: guard)
        self.assertEqual(scanner.start(ignore_schedule_warn=True)["status"], "busy")
        guard.update(busy=False, warning="距离任务 8 分钟", minutes_until_next=8)
        self.assertEqual(scanner.start()["status"], "schedule_warn")
        with patch.object(ys.browser_tasks, "browser_busy", return_value=["登录引导"]):
            rejected = scanner.start(ignore_schedule_warn=True)
            self.assertFalse(rejected["ok"])
            self.assertIn("登录引导", rejected["message"])
        def near(*_):
            guard["minutes_until_next"] = 3
            return {"data": [_item()]}
        scanner.fetcher = near
        self.assertTrue(scanner.start(ignore_schedule_warn=True)["ok"])
        scanner.join()
        self.assertEqual(scanner.status()["status"], "stopped")
        self.assertEqual(scanner.status()["requests"], 1)
        self.assertEqual(self._cards()["total"], 1)

    def test_scheduler_guard_uses_earliest_planned_job(self):
        state = dict(now="2027-01-02T10:00:00", enabled=True, running=None, schedule=[
            dict(type="publish_drafts", status="planned", planned_at="2027-01-02T10:12:00"),
            dict(type="checkin", status="planned", planned_at="2027-01-02T10:09:00")])
        with patch("automation.scheduler.get_scheduler") as get:
            get.return_value.status.return_value = state
            guard = api._schedule_guard()
            self.assertFalse(guard["safe"])
            self.assertEqual(guard["minutes_until_next"], 9)
            self.assertEqual(guard["next_job_type"], "checkin")
            state["schedule"].pop()
            self.assertTrue(api._schedule_guard()["safe"])
            state["running"] = {"type": "publish_drafts"}
            self.assertTrue(api._schedule_guard()["busy"])

    def test_fastapi_routes_stop_during_wait_and_reject_double_start(self):
        waiting = threading.Event()
        scanner = self._scanner(lambda *_: {"data": [_item()]}, wait=None)
        def delay(*_):
            waiting.set()
            return 10
        app = FastAPI()
        app.include_router(api.router)
        prefix = "/api/yanxuan-pool"
        with patch.object(api, "scanner", scanner), patch.object(ys.random, "uniform", delay), \
                TestClient(app) as client:
            out = client.get(prefix + "/summary").json()
            self.assertEqual(out["kpis"]["pool_total"], 0)
            self.assertEqual(out["scan_status"]["status"], "idle")
            self.assertEqual(client.get(prefix + "/cards?page_size=9").status_code, 422)
            self.assertEqual(client.post(prefix + "/scan/start", json={"mode": "other"}).status_code, 422)
            started = client.post(prefix + "/scan/start", json={"mode": "light"}).json()
            self.assertEqual(started, dict(ok=True, status="started", mode="light"))
            self.assertTrue(waiting.wait(3))
            state = client.get(prefix + "/scan/status").json()
            self.assertEqual((state["status"], state["new_cards"]), ("running", 1))
            busy = client.post(prefix + "/scan/start", json={"mode": "deep"}).json()
            self.assertEqual(busy, dict(ok=False, status="busy", message="盐选扫盘正在进行中"))
            self.assertEqual(client.post(prefix + "/scan/stop").json(), dict(ok=True, status="stopping"))
            scanner.join(2)
            final = client.get(prefix + "/scan/status").json()
            self.assertEqual(final["status"], "stopped")
            self.assertEqual(final["stop_reason"], "手动停止")
            self.assertEqual(final["last_run"]["stop_reason"], "手动停止")
            self.assertEqual(final["last_run"]["new_qualifying"], 1)
            self.assertEqual(client.post(prefix + "/scan/stop").json()["status"], "idle")
            cards = client.get(prefix + "/cards?status=latest_new&page_size=10").json()
            self.assertEqual(cards["total"], 1)
            self.assertTrue(cards["items"][0]["is_latest_new"])
            self.assertNotIn("chars", cards["items"][0])
            self.assertEqual(client.get(prefix + "/summary").json()["runs"][0]["status"], "stopped")

    def test_deep_search_200_with_429_stops_before_scroll_and_next_keyword(self):
        page = MagicMock(url="https://www.zhihu.com/search")
        response = MagicMock(url="https://www.zhihu.com/api/v4/search_v3", status=200)
        response.json.return_value = {"error": {"code": 429}, "data": [_item("忽略此响应", "4")]}

        def goto(*args, **kwargs):
            page.on.call_args.args[1](response)
            return None

        page.goto.side_effect = goto
        scanner = self._scanner(lambda url, _: {"data": [_item()]} if "today_read" in url else {})
        with patch.object(ys, "_browser") as browser:
            browser.return_value.__enter__.return_value.page = page
            scanner.start("deep", ["甲", "乙"])
            scanner.join()
        state = scanner.status()
        self.assertEqual(state["status"], "rate_limited", state)
        self.assertIn("429", state["stop_reason"])
        self.assertEqual(state["stop_reason"], yp.load_pool(self.pool)["runs"][-1]["stop_reason"])
        self.assertEqual(self._cards()["total"], 1)
        page.goto.assert_called_once()
        page.mouse.wheel.assert_not_called()
        page.remove_listener.assert_called_once()
        browser.return_value.__exit__.assert_called_once()

    def test_shared_response_checks_status_business_code_and_risk_message(self):
        for code in (401, 403, 429, 451):
            with self.subTest(code=code):
                response = MagicMock()
                with self.assertRaisesRegex(ys._RateLimited, str(code)):
                    ys._read_response(response, code)
                response.json.assert_not_called()
                with self.assertRaisesRegex(ys._RateLimited, str(code)):
                    ys._read_response({"error": {"code": str(code)}}, 200)
        for data in ({"message": "安全验证"}, {"error": {"message": "频率限制"}},
                     {"msg": "Too many requests"}):
            with self.assertRaises(ys._RateLimited):
                ys._read_response(data, 200)
        ordinary = {"data": [_item("安全验证")]}
        self.assertEqual(ys._read_response(ordinary, 200), ordinary)

    def test_schedule_cache_expires_during_feed_round(self):
        clock = [0]
        state = [SAFE]
        guard = MagicMock(side_effect=lambda: state[0])
        requests_seen = []

        def fetch(url, cookies):
            requests_seen.append(url)
            if len(requests_seen) == 3:
                state[0] = dict(SAFE, busy=True, safe=False)
                clock[0] = 3.1
                return {"data": [_item()]}
            return {}

        scanner = self._scanner(fetch, guard=guard)
        with patch.object(ys, "time") as timer:
            timer.monotonic.side_effect = lambda: clock[0]
            scanner.start()
            scanner.join()
        final = scanner.status()
        self.assertEqual(final["status"], "stopped", final)
        self.assertEqual(final["round"], 1)
        self.assertEqual(len(requests_seen), 3)
        self.assertEqual(guard.call_count, 3)  # 准入、首个快照、缓存到期
        self.assertEqual(final["stop_reason"], "自动化任务启动，已自动让路收尾")
        self.assertEqual(final["stop_reason"], yp.load_pool(self.pool)["runs"][-1]["stop_reason"])
        self.assertEqual(final["new_cards"], 1)

    def test_schedule_interrupts_billboard_before_next_category(self):
        state = [SAFE]
        calls = []

        def fetch(url, cookies):
            calls.append(url)
            if len(calls) == 1:
                return {"head": {"type": "hot", "filters": [{"key": "1"}, {"key": "2"}]}}
            state[0] = dict(SAFE, minutes_until_next=3)
            return {"data": [_item()]}

        scanner = self._scanner(fetch, schedule_checker=lambda: state[0])
        scanner.start()
        scanner.join()
        self.assertEqual(len(calls), 2)
        self.assertIn("billboard_filter=1", calls[-1])
        self.assertEqual(scanner.status()["stop_reason"], "临近自动化排班窗口，已提前安全收尾")
        self.assertEqual(scanner.status()["status"], "stopped")
        self.assertEqual(self._cards()["total"], 1)

    def test_schedule_checks_before_each_search_scroll_and_keyword(self):
        for target in (1, 3):
            with self.subTest(after_scroll=target):
                page = MagicMock(url="https://www.zhihu.com/search")
                page.goto.return_value = None
                def check():
                    return dict(SAFE, busy=page.mouse.wheel.call_count >= target)
                scanner = self._scanner(schedule_checker=check)
                with patch.object(ys, "_browser") as browser:
                    browser.return_value.__enter__.return_value.page = page
                    scanner.start("deep", ["甲", "乙"])
                    scanner.join()
                self.assertEqual(scanner.status()["status"], "stopped", scanner.status())
                self.assertIn("自动化任务启动", scanner.status()["stop_reason"])
                self.assertEqual(page.mouse.wheel.call_count, target)
                page.goto.assert_called_once()

    def test_browser_admission_loss_keeps_specific_stop_reason(self):
        scanner = self._scanner(cookie_provider=ys._cookies)
        with patch.object(ys.browser_tasks, "try_acquire_browser_task", return_value=(False, "登录引导")):
            scanner.start()
            scanner.join()
        final = scanner.status()
        self.assertEqual(final["status"], "stopped")
        self.assertIn("浏览器正忙", final["stop_reason"])
        self.assertEqual(yp.load_pool(self.pool)["runs"][0]["stop_reason"], final["stop_reason"])

    def test_round_checkpoints_have_no_terminal_run_or_replayed_observations(self):
        snapshots = []
        calls = []
        def fetch(url, cookies):
            calls.append(url)
            if len(calls) in (2, 32, 62):
                snapshots.append(yp.load_pool(self.pool))
            return {"data": [_item()]}

        scanner = self._scanner(fetch)
        scanner.start()
        scanner.join()
        self.assertEqual(scanner.status()["status"], "done", scanner.status())
        self.assertEqual([snap["runs"] for snap in snapshots], [[], [], []])
        self.assertEqual([next(iter(snap["cards"].values()))["seen_count"] for snap in snapshots],
                         [1, 31, 61])
        saved = yp.load_pool(self.pool)
        self.assertEqual(len(saved["runs"]), 1)
        self.assertEqual(saved["runs"][0]["new_cards"], 1)
        self.assertEqual(saved["runs"][0]["new_qualifying"], 1)
        self.assertEqual(saved["runs"][0]["stop_reason"], "")
        self.assertEqual(next(iter(saved["cards"].values()))["seen_count"], 91)

    def test_failed_final_write_retains_last_checkpoint_and_live_stats(self):
        write = yp.atomic_write_json
        def fail_final(path, data):
            if data["runs"]:
                raise OSError("磁盘空间不足")
            write(path, data)

        scanner = self._scanner(lambda *_: {"data": [_item()]})
        with patch.object(yp, "atomic_write_json", side_effect=fail_final):
            scanner.start()
            scanner.join()
        state = scanner.status()
        self.assertEqual(state["status"], "error")
        self.assertIn("磁盘空间不足", state["error"])
        self.assertEqual((state["new_cards"], state["new_qualifying"], state["requests"]), (1, 1, 91))
        self.assertEqual(state["last_run"]["new_cards"], 1)
        saved = yp.load_pool(self.pool)
        self.assertEqual(saved["runs"], [])
        self.assertEqual(next(iter(saved["cards"].values()))["seen_count"], 91)

    def test_stop_after_final_write_does_not_override_terminal_state(self):
        scanner = self._scanner()
        persist = yp.persist_scan
        observed = []
        def save(*args, **kwargs):
            persist(*args, **kwargs)
            if kwargs.get("run"):
                observed.append(scanner.stop()["status"])

        with patch.object(yp, "persist_scan", side_effect=save):
            scanner.start()
            scanner.join()
        self.assertEqual(observed, ["idle"])
        self.assertEqual(scanner.status()["status"], "done")
        self.assertEqual(scanner.status()["stop_reason"], "")

    def test_display_kpis_and_year_filters_agree_with_api(self):
        self._seed(_item("同 名", "1", 3000, est_pub_date="2021-06-01"),
                   _item("较新", "2", 3000, est_pub_date="2022-01-01"))
        new = [_item("同名", "3", 2000), _item("新卡", "4", 3000, est_pub_date=""),
               _item("新 卡", "5", 1000)]
        scanner = self._scanner(lambda url, _: {"data": new} if "today_read" in url else {})
        scanner.start()
        scanner.join()
        app = FastAPI()
        app.include_router(api.router)
        with patch.object(api, "scanner", scanner), TestClient(app) as client:
            prefix = "/api/yanxuan-pool"
            kpis = client.get(prefix + "/summary").json()["kpis"]
            self.assertEqual(kpis["pool_total"], 5)
            self.assertEqual(kpis["latest_run"]["new_cards"], 3)
            for status, key, count in (("all", "all_display_total", 3), ("latest_new", "latest_new_count", 1)):
                result = client.get(prefix + "/cards", params={"status": status}).json()
                self.assertEqual(kpis[key], result["total"])
                self.assertEqual(kpis[key], count)
            for year, name in (("unknown", "新卡"), ("older", "同 名"), ("2022", "较新")):
                result = client.get(prefix + "/cards", params={"year": year}).json()
                self.assertEqual([c["title"] for c in result["items"]], [name])

    def test_failed_final_write_preserves_unflushed_delta_for_next_run(self):
        write = yp.atomic_write_json
        calls = [0]

        def fetch(url, cookies):
            calls[0] += 1
            if calls[0] == 1:
                return {"data": [_item("第一篇", "11")]}
            if calls[0] == 2:
                return {"data": [_item("第二篇", "22")]}
            if calls[0] == 3:
                return {"error": {"code": 429}}
            return {}

        def fail_final(path, data):
            if data["runs"]:
                raise OSError("磁盘临时只读")
            write(path, data)

        scanner = self._scanner(fetch)
        with patch.object(yp, "atomic_write_json", side_effect=fail_final):
            scanner.start()
            scanner.join()
        self.assertEqual(scanner.status()["status"], "error")
        self.assertEqual(len(yp.load_pool(self.pool)["cards"]), 1)
        self.assertEqual(len(scanner._unflushed_delta), 1)

        # 下一次扫描落盘时，先前未提交的增量自动合并保存，不丢失卡片
        scanner.start()
        scanner.join()
        self.assertEqual(scanner.status()["status"], "done")
        self.assertEqual(len(scanner._unflushed_delta), 0)
        titles = {c["title"] for c in yp.load_pool(self.pool)["cards"].values()}
        self.assertEqual(titles, {"第一篇", "第二篇"})

    def test_webui_studio_yanxuan_assets_and_dom(self):
        from webui import server
        with TestClient(server.app) as client:
            html = client.get("/").text
            for needle in (
                "v7/yanxuan_pool.css",
                "v7/yanxuan_pool.js",
                'id="studio-pane-yanxuan"',
                'id="btnYxScanStart"',
                'id="btnYxScanStop"',
                'id="btnYxCopyPrompt"',
                'id="yxChartYear"',
                'id="yxChartRuns"',
                'id="yxCardsTbody"',
                '<option value="yanxuan">',
                'data-yr="2027"',
                'data-yr="unknown"',
                'data-yr="older"',
                '高赞/新锐',
            ):
                self.assertIn(needle, html, needle)
            self.assertEqual(client.get("/v7/yanxuan_pool.css").status_code, 200)
            self.assertEqual(client.get("/v7/yanxuan_pool.js").status_code, 200)
            shell_js = client.get("/v7/shell.js").text
            self.assertIn('id: "yanxuan",   label: "盐选蓄水"', shell_js)

    def test_frontend_js_polling_lifecycle_and_error_guards(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("需要 node 才能运行前端状态机回归")
        js_path = Path(__file__).resolve().parents[1] / "webui" / "static" / "v7" / "yanxuan_pool.js"
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeEl(id, dataset = {}) {
  const listeners = {};
  const classes = new Set();
  return {
    id, dataset, hidden: false, disabled: false, textContent: "", innerHTML: "", value: "",
    style: {},
    className: "",
    classList: {
      toggle(c, f) { if (f === undefined) { classes.has(c) ? classes.delete(c) : classes.add(c); } else if (f) classes.add(c); else classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    click() { (listeners.click || []).forEach((fn) => fn({ target: this })); },
    querySelector() { return null; },
  };
}

const ids = [
  "yxGuardPill","yxKpiTotal","yxKpiTotalSub","yxKpiArchived","yxKpiArchivedSub","yxKpiArchivedTag",
  "yxKpiPending","yxKpiPendingSub","yxKpiHot","yxKpiHotSub","yxKpiDelta","yxKpiDeltaTag","yxKpiDeltaSub",
  "yxYearStrip","yxChartYear","yxRunsTableWrap","yxRunsTbody","yxChartRuns","yxScanBanner","yxScanMsg",
  "yxScanMetrics","yxScanFill","btnYxScanStart","btnYxScanStop","btnYxCopyPrompt","btnYxRefresh",
  "yxDeepRow","yxKeywords","yxMinLikes","yxSort","yxSearch","yxCardsTbody","yxPagerInfo","btnYxPrev","btnYxNext",
];
const elements = Object.fromEntries(ids.map((id) => [id, makeEl(id)]));
const yearPills = ["all","2027","2026","2025","2024","2023","2022","older","unknown"].map((yr) => makeEl("yr_" + yr, { yr }));
const toasts = [];
let timers = [];
let nextTimerId = 1;
const fetched = [];
let fetchHandler = null;

function flush() { return new Promise((r) => setImmediate(r)); }
function deferred() { let res, rej; const p = new Promise((a, b) => { res = a; rej = b; }); return { p, res, rej }; }
function mkResp(body, ok = true, status = 200) {
  const txt = typeof body === "string" ? body : JSON.stringify(body);
  return { ok, status, text: async () => txt };
}

const sandbox = {
  console, URLSearchParams, Set, Map, Object, Array, Number, String, Math, Promise, Error, JSON,
  setTimeout(fn, ms) { const t = { id: nextTimerId++, fn, ms }; timers.push(t); return t.id; },
  clearTimeout(id) { timers = timers.filter((t) => t.id !== id); },
  fetch(url, opts) { fetched.push(url); return fetchHandler(url, opts); },
  document: {
    getElementById(id) { return elements[id] || null; },
    querySelectorAll(sel) { return sel === "#yxYearPills .yx-pill" ? yearPills : []; },
  },
  window: {
    addEventListener() {},
    confirm() { return true; },
    prompt() {},
    AutoQuillShell: { showToast(msg, cls) { toasts.push({ msg, cls }); } },
  },
  navigator: { clipboard: { writeText: async () => {} } },
};
sandbox.globalThis = sandbox;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
const mod = sandbox.window.AutoQuillYanxuanPool;

const goodSummary = (status) => ({
  kpis: { pool_total: 100, archived_total: 20, qualifying_unarchived: 30, qualifying_10k_plus: 5, latest_new_count: 2, all_display_total: 98 },
  by_year: [{ year: "2026", archived: 10, uncol_qualifying: 20, uncol_500_999: 0, uncol_10k: 3, uncol_50k: 1 }],
  runs: [],
  scan_status: { status, mode: "light", progress: status === "running" ? "扫盘中" : "完成", pct: status === "running" ? 40 : 100, new_cards: 2, new_qualifying: 1, new_10k_plus: 0 },
  schedule_guard: { safe: true, busy: false },
});
const goodCards = { items: [], total: 0, page: 1, total_pages: 1 };

(async () => {
  // 1. 初始进入处于 running，进入轮询
  let summaryDef = null;
  fetchHandler = async (url) => {
    if (url.startsWith("/api/yanxuan-pool/summary")) return summaryDef ? summaryDef.p : mkResp(goodSummary("running"));
    if (url.startsWith("/api/yanxuan-pool/cards")) return mkResp(goodCards);
    if (url === "/api/yanxuan-pool/scan/status") return mkResp({ status: "done", new_cards: 2, new_qualifying: 1 });
    if (url === "/api/yanxuan-pool/scan/start") return mkResp({ ok: true, status: "started", mode: "light" });
    throw new Error("unexpected " + url);
  };
  const pollTimers = () => timers.filter((t) => t.fn && t.fn.name === "pollOnce");
  mod.enter();
  await flush(); await flush();
  assert.strictEqual(elements.btnYxScanStart.hidden, true);
  assert.strictEqual(elements.btnYxScanStop.hidden, false);
  assert.strictEqual(pollTimers().length, 1);

  // 2. 场景 A：旧扫描返回 done，终态 refreshAll 的 summary 尚未返回时用户立刻启动下一轮扫描
  summaryDef = deferred();
  const poll1 = pollTimers()[0];
  timers = timers.filter((t) => t.id !== poll1.id);
  const poll1Promise = poll1.fn();
  await flush(); await flush();
  assert.strictEqual(elements.btnYxScanStart.hidden, false, "done 后恢复开始按钮");

  // 立刻启动新一轮扫描
  elements.btnYxScanStart.click();
  await flush(); await flush();
  assert.strictEqual(elements.btnYxScanStart.hidden, true, "新扫描开始按钮应隐藏");
  assert.strictEqual(elements.btnYxScanStop.hidden, false, "新扫描停止按钮应显示");

  // 旧 summary 此时以 done 延迟返回：绝不能覆盖新扫描运行态，且轮询必须继续存活
  summaryDef.res(mkResp(goodSummary("done")));
  await poll1Promise;
  await flush(); await flush();
  assert.strictEqual(elements.btnYxScanStart.hidden, true, "旧 done summary 不得覆盖新扫描开始按钮");
  assert.strictEqual(elements.btnYxScanStop.hidden, false, "旧 done summary 不得隐藏新扫描停止按钮");
  assert.ok(pollTimers().length >= 1, "连续启动后活动轮询必须存在，实际=" + pollTimers().length);

  // 3. 场景 B：损坏 JSON 不得误报刷新成功，也不得清空原有 KPI
  summaryDef = null;
  mod.leave();
  assert.strictEqual(timers.length, 0, "离开后所有定时器应清空");
  fetchHandler = async (url) => {
    if (url.startsWith("/api/yanxuan-pool/summary")) return mkResp(goodSummary("idle"));
    if (url.startsWith("/api/yanxuan-pool/cards")) return mkResp(goodCards);
    throw new Error("unexpected " + url);
  };
  mod.enter();
  await flush(); await flush();
  assert.strictEqual(elements.yxKpiTotal.textContent, "100");
  toasts.length = 0;
  fetchHandler = async () => mkResp("{corrupt json", true, 200);
  const ok = await mod.refresh();
  assert.strictEqual(ok, false, "损坏 JSON 时 refresh 必须返回 false");
  assert.strictEqual(elements.yxKpiTotal.textContent, "100", "损坏 JSON 不得覆盖原有有效 KPI");
  assert.ok(toasts.every((t) => t.cls !== "ok"), "损坏 JSON 不得弹成功 toast");

  // 4. 年份契约：点击 2027 与 unknown 发出准确查询参数
  fetched.length = 0;
  fetchHandler = async () => mkResp(goodCards);
  yearPills.find((b) => b.dataset.yr === "unknown").click();
  await flush();
  assert.ok(fetched.some((u) => u.includes("year=unknown")), "应请求 year=unknown");
  fetched.length = 0;
  yearPills.find((b) => b.dataset.yr === "2027").click();
  await flush();
  assert.ok(fetched.some((u) => u.includes("year=2027")), "应请求 year=2027");
  mod.leave();
  console.log("FRONTEND_STATE_MACHINE_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", harness, str(js_path)],
                              capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        self.assertIn("FRONTEND_STATE_MACHINE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
