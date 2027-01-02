"""V8 数据与反馈的离线契约。只使用临时台账、假浏览器与合成 DOM。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from core import evolution, feedback_archive, feedback_loop, feedback_snapshot, jsonl
from webui import browser_tasks as tasks, dashboard_analytics
from workflows.creator import creator_cards, drafts, published, snapshot_jobs


class FeedbackDataTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_damaged_line_cannot_hide_later_evidence(self):
        path = self.root / "raw.jsonl"
        self.assertEqual(list(jsonl.iter_rows(path)), [])
        path.write_bytes(b'{"id":1}\n\n\xff\n[1]\n{broken\n{"id":2}\n')
        self.assertEqual(list(jsonl.iter_rows(path)), [{"id": 1}, {"id": 2}])
        self.assertEqual(list(jsonl.iter_rows(path, include_invalid=True)).count(None), 4)
        with patch.object(Path, "open", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                list(jsonl.iter_rows(path))

    def test_units_year_boundary_and_unknown_zero_across_views(self):
        row = {"url": "u", "aid": "42", "publish": "12-31 18:00",
               "metrics": {"阅读": "2.3 万", "赞同": "1.2k", "收藏": 0, "喜欢": "--"}}
        stamp = "2026-01-02T12:00:00+08:00"
        history = dashboard_analytics._work_rows([row], date(2026, 1, 2))["42"]
        record, = feedback_loop._snapshot_records([row], stamp)
        for key in (*feedback_snapshot.METRICS, "publish_date"):
            self.assertEqual(record[key], history[key])
        self.assertEqual((record["publish_date"], record["reads"], record["likes"]),
                         ("2025-12-31", 23000, 1200))
        articles = {}
        evolution._observe(articles, [row], stamp, source="legacy-import", precision="day")
        observation, = articles["42"]["observations"]
        self.assertEqual(observation["collects"], 0)
        self.assertIsNone(observation["favors"])
        self.assertIsNone(feedback_snapshot.metrics({"collects": 0}, legacy=True)["collects"])

    def test_concurrent_append_and_immutable_archive_are_idempotent(self):
        rows = [{"aid": "1", "url": "item", "metrics": {"阅读": 0}}]
        stamp = "2026-05-01T08:00:00+08:00"
        path = self.root / "performance.jsonl"

        def add(_):
            saved = feedback_archive.save(rows, stamp, archive_dir=self.root)
            count = feedback_loop.attach_snapshot_rows(rows, observed=stamp)
            return saved["idempotent"], count

        with patch.object(feedback_loop, "_perf_path", return_value=path), ThreadPoolExecutor(4) as pool:
            results = list(pool.map(add, range(8)))
        self.assertEqual(sum(not duplicate for duplicate, _ in results), 1)
        self.assertEqual(sum(count for _, count in results), 1)
        self.assertEqual(len(list(jsonl.iter_rows(path))), 1)
        self.assertEqual(len(list(self.root.rglob("snapshot-*.json"))), 1)
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    def test_only_newly_observed_draft_is_marked_public(self):
        data = evolution._blank()
        for aid in ("1", "2"):
            data["articles"][aid] = dict(aid=aid, generation_id=aid, observations=[], public_seen=True)
            data["drafts"].append(dict(generation_id=aid))
        with patch.object(evolution, "_load", return_value=(data, [])), patch.object(evolution, "_save"):
            self.assertEqual(evolution.ingest_snapshot([{"aid": "1"}]), 1)
        self.assertTrue(data["drafts"][0]["public"])
        self.assertNotIn("public", data["drafts"][1])

    def test_window_prefers_earliest_age_then_fresh_then_latest_per_metric(self):
        def record(age, hour, source, likes, reads):
            return dict(age_days=age, observed_at=f"2026-02-{age:02d}T{hour:02d}:00:00+08:00",
                        source=source, likes=likes, reads=reads)
        legacy = record(7, 19, "legacy", 30, 80)
        earlier = record(7, 10, "fresh", 22, None)
        latest = record(7, 15, "fresh", 0, None)
        later = record(8, 10, "fresh", 43, 99)
        window = evolution._window([legacy, earlier, latest, later], 7)
        self.assertIs(window["likes"], latest)
        self.assertIs(window["reads"], legacy)
        self.assertIsNone(window["comments"])

    def test_cancel_during_full_text_keeps_previous_draft_bytes(self):
        cancelled = threading.Event()
        browser = Mock()
        browser.get_draft_content.side_effect = lambda qid: cancelled.set()
        path = self.root / "drafts_2026-01-01.json"
        path.write_bytes(b'[{"qid":"previous"}]')
        with patch("workflows.creator._snapshot.data_dir", return_value=self.root), \
                patch.object(creator_cards, "session", return_value=nullcontext(browser)), \
                patch.object(creator_cards, "collect", return_value=([{"qid": "1"}], True)), \
                patch("applications.zhihu_story.browser_adapter._check_cancel"):
            self.assertEqual(drafts.scrape(stop_flag=cancelled.is_set), [])
        self.assertEqual(list(self.root.iterdir()), [path])
        self.assertEqual(path.read_bytes(), b'[{"qid":"previous"}]')


class CreatorApiContractTest(unittest.TestCase):
    def test_router_and_legacy_registration_keep_named_endpoints(self):
        from fastapi import FastAPI
        from webui import dashboard_api, drafts_api
        legacy, direct = FastAPI(), FastAPI()
        dashboard_api.register_dashboard(legacy)
        drafts_api.register_drafts(legacy)
        direct.include_router(dashboard_api.router)
        direct.include_router(drafts_api.router)
        self.assertEqual(direct.openapi(), legacy.openapi())
        paths = direct.openapi()["paths"]
        self.assertEqual(len(paths), 15)
        for path in paths:
            name = path.strip("/").replace("/", "_").replace("-", "_")
            self.assertEqual(str(direct.url_path_for(name)), path)
        response = paths["/api/dashboard"]["get"]["responses"]["200"]
        self.assertEqual(response["content"]["application/json"]["schema"]["type"], "object")

    def test_supplemental_analytics_respect_cancel_and_skip_other_calls(self):
        from core.task_context import WorkflowCancelled
        browser = Mock()
        browser.context.request.get.side_effect = WorkflowCancelled("取消")
        with patch("workflows.creator.zhihu_analytics.sync_with_browser") as sync:
            with self.assertRaises(WorkflowCancelled):
                published._sync_analytics(browser, None)
        sync.assert_not_called()


class BrowserAdmissionTest(unittest.TestCase):
    def setUp(self):
        for state, _ in tasks._TASK_LABELS:
            self.enterContext(patch.dict(state, status="idle"))
        self.enterContext(patch.dict(tasks._ZHIHU_LOGIN_STALE))
        self.enterContext(patch("webui.run_manager.runner.status", return_value={"worker_alive": False}))
        self.enterContext(patch("web_drivers.browser_pool.profile_in_use", return_value=False))

    def test_two_requests_start_only_one_worker_and_release_on_failure(self):
        gate = threading.Barrier(2)
        def request(state):
            gate.wait(timeout=5)
            return snapshot_jobs._start(state, lambda: {"status": "done"})
        with patch.object(snapshot_jobs, "threading") as fake, ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(request, [tasks._DASH_DEL, tasks._DRAFTS_REFRESH]))
            self.assertCountEqual([a["status"] for a in answers], ["busy", "started"])
            fake.Thread.return_value.start.assert_called_once()
            fake.Thread.call_args.kwargs["target"]()
            self.assertEqual(tasks.browser_busy(), [])
            fake.Thread.return_value.start.side_effect = RuntimeError("cannot start")
            result = snapshot_jobs.refresh_drafts()
            self.assertFalse(result["ok"])
            self.assertEqual(tasks.browser_busy(), [])
            self.assertNotIn("conflict", tasks._DRAFTS_REFRESH)

    def test_official_sync_excludes_refresh_and_only_verified_ids_are_pruned(self):
        acquired, _ = tasks.try_acquire_browser_task(tasks._DASH_OFFICIAL)
        self.assertTrue(acquired)
        self.assertEqual(snapshot_jobs.refresh_dashboard()["status"], "busy")
        tasks.release_browser_task(tasks._DASH_OFFICIAL, status="idle")
        remove, prune = Mock(return_value=["12"]), Mock(return_value=1)
        with patch.object(snapshot_jobs, "threading") as fake:
            response = snapshot_jobs.delete(tasks._DRAFTS_DEL, ["12", "123", "12"], remove, prune)
            self.assertEqual(response["count"], 2)
            fake.Thread.call_args.kwargs["target"]()
        prune.assert_called_once_with(["12"])
        self.assertEqual(tasks._DRAFTS_DEL["deleted"], 1)
        self.assertEqual(tasks._DRAFTS_DEL["removed"], 1)
        self.assertEqual(tasks.browser_busy(), [])


class TargetedDeleteTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required for offline DOM checks")
    def test_exact_id_match_and_no_page_wide_confirmation(self):
        js = "\n".join((f"const draft = {drafts._DRAFT_CARD};",
                        f"const answer = {published._ANSWER_ACTION};",
                        f"const confirm = {creator_cards.CONFIRM_DELETE};"))
        js += r"""
const clicked = [];
const button = id => ({innerText:'删除', offsetParent:true, click:() => clicked.push(id)});
const cards = ['123', '12'].map(id => ({
  querySelector: () => ({pathname:'/question/' + id}),
  querySelectorAll: () => [button(id)]
}));
const location = {pathname:'/creator/manage/creation/draft'};
const document = {
  readyState:'complete',
  querySelectorAll: s => s.includes('CreationCard') ? cards : s === 'button' ? [button('global')] : [],
  querySelector: () => null, body:{innerText:'回答已删除'}
};
const results = [draft(['12','delete']), draft(['12','gone']), confirm()];
cards.pop();
results.push(draft(['12','gone']), draft(['123','gone']), draft(['12','delete']));
location.pathname = '/question/99/answer/123';
results.push(answer(['12','删除']),answer(['12','gone']),answer(['123','gone']));
process.stdout.write(JSON.stringify([clicked, results]));
"""
        proc = subprocess.run([shutil.which("node"), "-"], input=js, encoding="utf-8",
                              capture_output=True, check=True, timeout=10)
        clicked, results = json.loads(proc.stdout)
        self.assertEqual(clicked, ["12"])
        self.assertEqual(results, [True, False, False, True, False, False, False, False, True])

    def test_click_is_not_a_receipt_and_direct_removal_is_supported(self):
        for remove in (drafts.delete_drafts, published.delete_zhihu):
            for confirmed in (True, False):
                browser = Mock()
                def evaluate(script, args=None):
                    if script == creator_cards.CONFIRM_DELETE:
                        return confirmed
                    if args and args[1] == "gone":
                        return False if not clicked[0] else not confirmed
                    if args and args[1] in ("delete", "删除"):
                        clicked[0] = True
                    return True
                clicked = [False]
                browser._safe_evaluate.side_effect = evaluate
                with patch.object(creator_cards, "session", return_value=nullcontext(browser)), \
                        patch.object(creator_cards, "check_login"), patch("time.sleep"):
                    self.assertEqual(remove(["12"]), [] if confirmed else ["12"])
                self.assertTrue(clicked[0])


if __name__ == "__main__":
    unittest.main()
