"""7.3.1 库存及可发布范围。隔离本地台账，浏览器和站点请求均使用测试夹具。"""

from contextlib import ExitStack
from datetime import datetime
import tempfile
import unittest
from unittest.mock import Mock, patch

import config  # noqa: F401  在隔离数据目录前加载项目配置
from applications.zhihu_story import browser_progress
from automation import executor, planner
from core import evolution, paths
from tests.test_automation_publish import _FakeWriteBrowser, _card
from webui.run_manager import TaskRunner, _RunSpec


class InventoryCheckTest(unittest.TestCase):
    def test_raw_read_and_threshold_include_unknown_inventory(self):
        now = datetime(2027, 1, 2, 10)
        with patch("workflows.zhihu.ZhihuWorkflow") as workflow:
            wf = workflow.return_value
            browser = wf._browser.return_value
            browser.page.url = "https://www.zhihu.com/"
            for payload, expected in (
                ({"count": 0}, ""), ({"count": 2}, ""), ({"count": 3}, "达到库存上限"),
                ({"count": 4}, "达到库存上限"), ({"__status": 503}, "未能核实"),
                ({"count": "不可用"}, "未能核实"),
            ):
                with self.subTest(payload=payload):
                    browser._safe_evaluate.return_value = {"published": {}, "drafts": payload}
                    raw = browser_progress.read_raw(browser, now=now)
                    if "__status" in payload:
                        self.assertIsNone(raw)
                    else:
                        self.assertEqual(raw["drafts"], payload)
                        self.assertEqual(raw["day"], "2027-01-02")
                    actual = TaskRunner._inventory_skip(3)
                    if expected:
                        self.assertIn(expected, actual)
                    else:
                        self.assertEqual(actual, "")
            browser._safe_evaluate.side_effect = RuntimeError("网络不可用")
            self.assertIn("未能核实", TaskRunner._inventory_skip(3))
            wf._require_login.assert_called_with(browser)
            browser.page.goto.assert_not_called()

    def test_stock_skip_happens_before_dispatch_and_before_llm_preflight(self):
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.object(paths, "DATA_ROOT", root))
            runner = TaskRunner()
            enter(patch.object(runner, "_watchdog"))
            enter(patch("web_drivers.reset_driver"))
            enter(patch("web_drivers.browser_pool.close_shared_browser"))
            check = enter(patch.object(runner, "_inventory_skip", return_value="库存满"))
            dispatch = enter(patch.object(runner, "_dispatch"))
            configured = enter(patch("workflows.runner._llm_configured"))
            runner._run_task(_RunSpec(mode="single", stock_limit=4))
            check.assert_called_once_with(4)
            configured.assert_not_called()
            dispatch.assert_not_called()
            self.assertEqual(runner.status()["context"]["skipped"], "库存满")

    def test_skipped_write_spends_no_quota(self):
        with patch("workflows.runner.runner") as runner, \
                patch("automation.executor._browser_busy", return_value=[]), \
                patch("web_drivers.browser_pool.profile_in_use", return_value=False), \
                patch("automation.executor._checkin_context", return_value=None):
            runner.status.return_value = {"state": "done", "worker_alive": False,
                                          "context": {"skipped": "库存满"}}
            result = executor._full_chain({"type": "full_chain", "params": {
                "independent": True, "mode": "single", "stock_limit": 7}})
            self.assertEqual(runner.start.call_args.args[0].stock_limit, 7)
            self.assertEqual((result["status"], result["units"]), (planner.STATUS_SKIPPED, 0))
            self.assertEqual(result["message"], "库存满")


class IndependentPublishTest(unittest.TestCase):
    def setUp(self):
        scope = ExitStack()
        self.addCleanup(scope.close)
        enter = scope.enter_context
        root = enter(tempfile.TemporaryDirectory())
        enter(patch.object(paths, "DATA_ROOT", root))
        enter(patch("time.sleep"))
        enter(patch("automation.executor._sync_progress"))
        enter(patch("automation.executor._browser_busy", return_value=[]))
        enter(patch("web_drivers.browser_pool.profile_in_use", return_value=False))
        enter(patch.object(evolution, "_code_id", return_value="test-code"))
        self.factory = enter(patch("applications.zhihu_story.browser_adapter.ZhihuBrowser"))
        self.job = {"type": "publish_drafts", "params": {
            "independent": True, "order": "newest_first", "qid": "999"}}

    def _browser(self, qids, html):
        b = _FakeWriteBrowser([_card(i, qid) for i, qid in enumerate(qids)], draft_content=html)
        b.start = Mock()
        b.close = Mock()
        self.factory.return_value = b
        return b

    def _save(self, qid, text, strategy="v730"):
        name = f"sample-{qid}.md"
        meta = {"strategy": strategy, "channel": "api"} if strategy else {}
        event = evolution.record_generation(name, text, settings={}, studio_meta=meta)
        result = evolution.record_draft(f"https://www.zhihu.com/question/{qid}", name,
                                        story_text=text, rendered_html=f"<p>{text}</p>")
        self.assertEqual(result["generation_id"], event["id"])
        return event["id"]

    def test_publish_oldest_eligible_and_keep_manual_or_legacy_drafts_untouched(self):
        self._save("333", "没有策略的旧稿。", strategy=None)
        first = self._save("100", "创作的一号稿。")
        self._save("200", "创作的二号稿。", strategy="v710")
        self.assertEqual(list(evolution.pending_writing_drafts()), ["100", "200"])
        b = self._browser([999, 100, 200, 333, 888], "<p>创作的 一号稿。</p>")
        def publish_and_navigate():
            result = b.native_click()
            b.page.url = "https://www.zhihu.com/question/100/answer/999"
            return result

        b._click_publish_native = publish_and_navigate
        result = executor._publish_drafts(self.job)
        self.assertEqual((result["status"], result["units"]), (planner.STATUS_DONE, 1))
        self.assertEqual(b.native, 1)
        self.assertEqual(b.page.gotos[-1], _card(1, 100)["href"])
        self.assertEqual(list(evolution.pending_writing_drafts()), ["200"])
        data, _ = evolution._load()
        self.assertEqual(data["articles"]["999"]["generation_id"], first)
        b.close.assert_called_once()

    def test_no_answer_url_yet_still_retires_draft_after_confirmed_publication(self):
        self._save("100", "发布完成后页面暂未跳转。")
        b = self._browser([100, 888], "发布完成后页面暂未跳转。")
        result = executor._publish_drafts(self.job)
        self.assertEqual(result["status"], planner.STATUS_DONE)
        self.assertEqual(b.native, 1)
        self.assertFalse(evolution.pending_writing_drafts())
        data, _ = evolution._load()
        self.assertFalse(data["articles"])
        self.assertEqual(data["publication_receipts"][0]["qid"], "100")

    def test_no_eligible_online_draft_does_not_open_or_publish_untracked_cards(self):
        for offline in (False, True):
            with self.subTest(offline=offline):
                if offline:
                    self._save("100", "该草稿已在站点移除。")
                b = self._browser([999, 888], "用户手写稿。")
                result = executor._publish_drafts(self.job)
                self.assertEqual((result["status"], result["units"]), (planner.STATUS_SKIPPED, 0))
                self.assertEqual(result["empty_drafts"], evolution.pending_writing_drafts())
                self.assertEqual(b.native, 0)
                self.assertFalse(any("#write" in url for url in b.page.gotos))
                b.close.assert_called_once()

    def test_changed_body_is_not_published_or_retried_and_next_eligible_survives(self):
        self._save("100", "原始正文。")
        self._save("200", "下一篇合格草稿。")
        b = self._browser([999, 200, 100], "<p>用户重写了正文。</p>")
        result = executor._publish_drafts(self.job)
        self.assertEqual((result["status"], result["units"]), (planner.STATUS_SKIPPED, 0))
        self.assertIn("不同", result["message"])
        self.assertNotIn("empty_drafts", result)
        self.assertEqual((b.native, b.clicked), (0, 0))
        self.assertEqual(b.page.listeners, [])
        self.assertEqual(list(evolution.pending_writing_drafts()), ["200"])
        b = self._browser([999, 200, 100], "<p>下一篇合格草稿。</p>")
        dry = executor._publish_drafts(dict(self.job, dry_run=True))
        self.assertEqual(dry["units"], 0)
        self.assertEqual(b.page.gotos[-1], _card(1, 200)["href"])
        self.assertEqual(b.native, 0)
        self.assertEqual(list(evolution.pending_writing_drafts()), ["200"])

    def test_manual_note_does_not_trigger_failed_retries_ahead_of_valid_stock(self):
        self._save("100", "当晚我锁好了门。")
        self._save("200", "这是下一篇完整草稿。")
        b = self._browser([200, 100], "<p>我会按照你的要求写出以下原创小说。</p><p>手改笔记。</p>")
        result = executor._publish_drafts(self.job)
        self.assertEqual((result["status"], result["units"]), (planner.STATUS_SKIPPED, 0))
        self.assertEqual(b.native, 0)
        self.assertEqual(list(evolution.pending_writing_drafts()), ["200"])
