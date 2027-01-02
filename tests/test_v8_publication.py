"""知乎提交与回执之间的中断保护。浏览器、账号、时间和存储都由测试隔离。"""

from datetime import datetime, timedelta
import json
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from applications.zhihu_story import browser_adapter, browser_interact, reply_task
from applications.zhihu_story.browser_write import WriteActionsMixin
from automation import executor, model, planner, store
from automation.scheduler import AutomationScheduler
from core import paths
from core.evolution import content_fingerprint
from core.task_context import WorkflowCancelled
from tests.test_automation_publish import _FakeWriteBrowser, _card


class PublicationBoundaryTest(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="aq_v8_publish_"))
        self.enterContext(mock.patch.object(paths, "DATA_ROOT", temporary))
        self.enterContext(mock.patch("time.sleep"))
        self.enterContext(mock.patch.object(WriteActionsMixin, "_dump_page_state", return_value=""))
        self.enterContext(mock.patch.object(executor, "_require_browser"))
        self.enterContext(mock.patch.object(executor, "_sync_progress"))
        self.enterContext(mock.patch("workflows.creator.zhihu_analytics._request", return_value={"id": "account-a"}))
        self.record = self.enterContext(mock.patch("core.evolution.record_publication"))
        self.factory = self.enterContext(mock.patch.object(browser_adapter, "ZhihuBrowser"))
        self.now = datetime(2026, 12, 31, 12)
        self.day = self.now.date().isoformat()
        self.plan = store.save_plan({
            "enabled": True, "pair_write_publish": False,
            "tasks": {key: {"enabled": key == "publish_drafts", "daily_cap": 3}
                      for key in model.TASK_TYPES},
        })
        self.body = "窗外的光落在床头那碗还没有凉透的粥上。"

    def browser(self, *qids, publish=False, body=None):
        browser = _FakeWriteBrowser([_card(i, q) for i, q in enumerate(qids)],
                                    draft_content=body or self.body, published_after_click=publish)
        browser.start = mock.Mock()
        browser.close = mock.Mock()
        self.factory.return_value = browser
        return browser

    def job(self, seq=0):
        return model.scheduled_job(
            "publish_drafts", model.job_key("publish_drafts", self.day, "slot", seq),
            self.now, {"order": "oldest_first"})

    def dispatch(self, seq=0):
        data = store.load_day(self.day)
        data["plan_hash"] = planner.plan_fingerprint(self.plan)
        job = self.job(seq)
        data["schedule"].append(job)
        store.save_day(self.day, data)
        scheduler = AutomationScheduler(now_fn=lambda: self.now)
        return scheduler._run_job(job, self.day, data, self.plan)

    def test_uncertain_click_survives_restart_without_blocking_other_stock(self):
        first = self.browser(12)
        result = self.dispatch()
        self.assertEqual(first.native, 1)
        self.assertFalse(result["ok"])
        self.assertTrue(result["no_retry"])
        self.assertEqual(len(store.load_day(self.day)["schedule"]), 1)
        self.assertEqual(first.page.listeners, [])
        store._read_ledger.cache_clear()
        self.assertEqual(store.pending_publications("account-a"), {"12": {content_fingerprint(self.body)}})
        self.assertEqual(store.pending_publications("account-b"), {})
        self.assertNotIn(self.body, store.ledger_file().read_text(encoding="utf8"))

        self.now += timedelta(days=1)
        self.day = self.now.date().isoformat()
        second = self.browser(123, 12, publish=True)
        result = self.dispatch(1)
        self.assertTrue(result["ok"])
        self.assertEqual(second.native, 1)
        self.assertIn("/question/123#write", second.page.url)
        self.assertIn("核对问题 12", result["message"])
        self.assertEqual(set(store.pending_publications("account-a")), {"12"})
        self.record.assert_called_once()

    def test_success_before_scheduler_cleanup_stays_protected_until_matching_receipt(self):
        self.browser(12, publish=True)
        job = {**self.job(), "started_at": self.now.isoformat()}
        result = executor.execute(job)
        self.assertTrue(result["ok"])
        store._read_ledger.cache_clear()
        self.assertIn("12", store.pending_publications("account-a"))
        # 排班键在用户改计划后可能复用，另一笔同名任务的成功不能核销它。
        row = {**job, "day": self.day, "status": "done"}
        store.append_ledger({**row, "started_at": "2026-12-31T12:30:00"})
        self.assertIn("12", store.pending_publications("account-a"))
        store.append_ledger(row)
        self.assertFalse(store.pending_publications("account-a"))

    def test_same_body_is_held_but_new_body_can_proceed(self):
        pending = {"12": {content_fingerprint(self.body)}}
        same = self.browser(12)
        result = same.publish_draft(pending=pending)
        self.assertEqual(result["reason"], "pending_review")
        self.assertIn("手动处理", result["detail"])
        self.assertEqual(same.native, 0)
        changed = self.browser(12, body="我在楼下等了她一夜，第二天却只等到一封迟来的信。", publish=True)
        self.assertTrue(changed.publish_draft(pending=pending)["ok"])
        self.assertEqual(changed.native, 1)

    def test_server_error_after_a_click_never_releases_the_pending_receipt(self):
        for seq, uncertain in enumerate((False, True)):
            with self.subTest(uncertain=uncertain):
                qid = str(12 + seq)
                browser = self.browser(qid)

                def click():
                    browser.native_click()
                    browser.emits("gateway timeout", status=504)
                    return {"ok": not uncertain, "uncertain": uncertain}

                browser._click_publish_native = click
                result = self.dispatch(seq)
                self.assertTrue(result.get("no_retry"))
                self.assertIn("504", result["message"])
                self.assertEqual(browser.native, 1)
                self.assertIn(qid, store.pending_publications("account-a"))

    def test_unreadable_ledger_is_not_an_empty_publication_history(self):
        browser = self.browser(12, publish=True)
        job = {**self.job(), "started_at": self.now.isoformat()}
        store.append_ledger({"day": self.day, "status": "done"})
        with mock.patch.object(store, "_read_ledger", side_effect=PermissionError("临时锁")):
            self.assertEqual(store.load_ledger(), [])
            with self.assertRaisesRegex(RuntimeError, "未点击发布"):
                executor.execute(job)
        self.assertEqual(browser.native, 0)
        self.assertTrue(executor.execute(job)["ok"])
        self.assertEqual(browser.native, 1)

    def test_failed_pending_write_blocks_the_first_click(self):
        browser = self.browser(12, publish=True)
        job = {**self.job(), "started_at": self.now.isoformat()}
        with mock.patch.object(store.os, "fsync", side_effect=OSError("offline")):
            result = executor.execute(job)
        self.assertTrue(result["no_retry"])
        self.assertIn("未点击发布", result["message"])
        self.assertEqual(browser.native, 0)
        self.assertEqual(browser.page.listeners, [])

    def test_recovery_marker_is_durable_before_a_click_can_leave_the_process(self):
        browser = self.browser(12)

        def crash_during_click(*, before_click):
            before_click()
            store._read_ledger.cache_clear()
            self.assertIn("12", store.pending_publications("account-a"))
            raise SystemExit(73)

        browser._click_publish_native = crash_during_click
        with self.assertRaises(SystemExit):
            self.dispatch()
        next_browser = self.browser(12)
        self.assertEqual(self.dispatch(1)["status"], "skipped")
        self.assertEqual(next_browser.native, 0)

    def test_mismatched_card_or_editor_never_clicks(self):
        for bridge in ("card", "editor"):
            with self.subTest(bridge=bridge):
                browser = self.browser(12)
                wrong = _card(0, 123)["href"]
                if bridge == "card":
                    browser.cards[0]["href"] = wrong
                else:
                    browser.page.goto = lambda url, **kw: setattr(browser.page, "url", wrong)
                    browser.list_draft_cards = lambda: browser.cards
                result = browser.publish_draft()
                self.assertEqual(result["reason"], "target_mismatch")
                self.assertTrue(result["certain"])
                self.assertEqual((browser.native, browser.clicked), (0, 0))
                self.assertEqual(browser.page.listeners, [])

    def test_uncertain_exception_does_not_repeat_and_before_click_failure_can_retry(self):
        browser = self.browser(12)
        browser._click_publish_native = mock.Mock(side_effect=RuntimeError("页面中断"))
        result = self.dispatch()
        self.assertTrue(result["no_retry"])
        browser._click_publish_native.assert_called_once()
        self.assertEqual(browser.page.listeners, [])
        self.assertIn("12", store.pending_publications("account-a"))

        other = self.browser(123)
        other.has_button = False
        result = self.dispatch(1)
        self.assertFalse(result.get("no_retry"))
        self.assertTrue(any(":retry:" in j["key"] for j in store.load_day(self.day)["schedule"]))
        self.assertNotIn("123", store.pending_publications("account-a"))

    def test_late_login_or_cancellation_releases_listener(self):
        browser = self.browser(12)
        evaluate = browser._safe_evaluate

        def interrupted(script, *args):
            if script is WriteActionsMixin._PUBLISH_CONFIRM_JS:
                raise WorkflowCancelled("用户停止")
            return evaluate(script, *args)

        browser._safe_evaluate = interrupted
        with self.assertRaises(WorkflowCancelled):
            browser.publish_draft()
        self.assertEqual(browser.page.listeners, [])
        self.assertEqual(browser.native, 1)

    def test_only_real_business_receipts_count(self):
        b = self.browser(12)
        for status, body, expected in [
            (200, "", None), (200, "<html>", None), (200, "{}", None),
            (200, '{"success":false}', False), (500, "{}", False),
            (200, '{"code":"0"}', True), (200, '{"code":0}', True),
        ]:
            with self.subTest(status=status, body=body):
                receipt = b._publish_receipt({"_events": [{"status": status, "body": body}]})
                self.assertIs(receipt["ok"], expected)
        self.assertIsNone(b._publish_receipt({"_events": [{"body": '{"code":0}'}], "since": 1})["ok"])

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行离线 DOM 替身")
    def test_publish_confirmation_ignores_unrelated_disabled_or_ambiguous_buttons(self):
        script = """
        const confirm = """ + WriteActionsMixin._PUBLISH_CONFIRM_JS + """;
        const run = (title, labels) => {
          const fired = [];
          const buttons = labels.map(label => ({
            offsetParent: {}, innerText: label.replace('!', ''), disabled: label.includes('!'),
            click(){ fired.push(label) }
          }));
          global.document = {querySelectorAll: () => [
            {offsetParent: {}, innerText: title, querySelectorAll: () => buttons}
          ]};
          confirm();
          return fired;
        };
        console.log(JSON.stringify([run('移除草稿', ['确定']), run('确定发布', ['确认']),
          run('确认发布', ['!发布']), run('确认发布', ['确认', '确定']), run('提示', ['确认发布'])]));
        """
        output = subprocess.check_output(["node", "-e", script], encoding="utf-8", timeout=10)
        self.assertEqual(json.loads(output), [[], ["确认"], [], [], ["确认发布"]])


class InteractionBoundaryTest(unittest.TestCase):
    def test_clipboard_cancellation_never_falls_back_to_overwrite(self):
        for error in (WorkflowCancelled("停止"), browser_adapter.ZhihuLoginRequired("登录失效")):
            with self.subTest(error=error):
                browser = WriteActionsMixin()
                browser.page = mock.Mock(url="https://www.zhihu.com/question/12")
                browser._safe_evaluate = mock.Mock(side_effect=error)
                editor = mock.Mock()
                with self.assertRaises(type(error)):
                    browser._paste_rich(editor, "<p>正文</p>", "正文")
                editor.fill.assert_not_called()
                browser.page.keyboard.press.assert_not_called()

    def test_editor_rejects_question_change_and_multiple_unscoped_inputs(self):
        for url in ("https://www.zhihu.com/question/123", "https://www.zhihu.com/question/12"):
            with self.subTest(url=url):
                browser = browser_adapter.ZhihuBrowser.__new__(browser_adapter.ZhihuBrowser)
                browser.page = mock.Mock(url=url)
                browser._find_write_button = mock.Mock(return_value=True)
                browser.page.locator.return_value.count.side_effect = [0, 2]
                browser._safe_evaluate = mock.Mock()
                with self.assertRaisesRegex(RuntimeError, "停止写入"):
                    browser.publish_story("我在楼下等了她一夜，第二天却只等到一封迟来的信。",
                                          question_url="https://www.zhihu.com/question/12")
                browser.page.keyboard.press.assert_not_called()
                browser._safe_evaluate.assert_not_called()

    def test_native_and_fallback_mark_only_after_locating_a_unique_button(self):
        browser = WriteActionsMixin()
        browser.page = mock.Mock()
        locator = browser.page.get_by_role.return_value
        sequence = []
        locator.first.click.side_effect = lambda **_: sequence.append("native")
        before = lambda: sequence.append("mark")
        locator.count.return_value = 2
        self.assertFalse(browser._click_publish_native(before_click=before)["ok"])
        self.assertEqual(sequence, [])
        locator.count.return_value = 1
        self.assertTrue(browser._click_publish_native(before_click=before)["ok"])
        self.assertEqual(sequence, ["mark", "native"])
        sequence.clear()
        locator.count.return_value = 0

        def evaluate(js, click):
            self.assertEqual(js, browser._PUBLISH_BTN_JS)
            sequence.append("js" if click else "probe")
            return {"disabled": False}

        browser._safe_evaluate = evaluate
        self.assertTrue(browser._click_publish_native(before_click=before)["ok"])
        self.assertEqual(sequence, ["probe", "mark", "js"])

    def test_native_locator_failure_is_not_a_submission(self):
        browser = WriteActionsMixin()
        browser.page = mock.Mock()
        browser.page.get_by_role.side_effect = RuntimeError("无法定位")
        result = browser._click_publish_native()
        self.assertFalse(result["ok"])
        self.assertFalse(result.get("uncertain"))
        browser.page.get_by_role.side_effect = None
        locator = browser.page.get_by_role.return_value
        locator.count.return_value = 1
        locator.first.click.side_effect = RuntimeError("页面重载")
        result = browser._click_publish_native()
        self.assertTrue(result["uncertain"])
        locator.first.click.assert_called_once()

    def test_login_cli_opens_only_the_login_context(self):
        with mock.patch("sys.argv", ["browser_adapter", "--login"]), \
                mock.patch.object(browser_adapter, "ZhihuBrowser") as browser, \
                mock.patch.object(browser_adapter, "login_zhihu_flow", return_value=(True, "ok")) as login, \
                mock.patch.object(browser_adapter.logging, "basicConfig"), \
                mock.patch("builtins.print"):
            browser_adapter.main()
        login.assert_called_once_with()
        browser.assert_not_called()

    def test_snapshot_duplicates_or_broken_cookie_cannot_overwrite(self):
        browser = browser_adapter.ZhihuBrowser.__new__(browser_adapter.ZhihuBrowser)
        browser.context = mock.Mock()
        browser.context.cookies.return_value = []
        base = {"name": "z_c0", "value": "first", "domain": ".zhihu.com", "path": "/"}
        with tempfile.TemporaryDirectory() as tmp:
            from pathlib import Path
            path = Path(tmp) / "snapshot.json"
            path.write_text(json.dumps({"cookies": [
                dict(base, name=[]), dict(base, domain="zhihu.com.example.com"),
                dict(base, expires="1"), dict(base, expires="0"), dict(base, value="second"),
            ]}), encoding="utf8")
            self.assertTrue(browser.load_storage_state(path))
        browser.context.add_cookies.assert_called_once_with([dict(base, expires=-1)])

    def test_reply_redirect_from_answer_12_to_123_never_submits(self):
        browser = mock.Mock()
        browser.page.url = "https://www.zhihu.com/question/1/answer/123?next=/answer/12"
        browser.send_reply_from_manage.return_value = {"ok": False, "sent": False}
        record = {"comment": "读者提问", "reply": "回复", "answer_url": "https://www.zhihu.com/answer/12"}
        result = reply_task._send_reply(browser, record, None)
        self.assertFalse(result["sent"])
        self.assertIn("离开目标回答", result["detail"])
        browser.send_reply.assert_not_called()

    def test_reply_after_an_uncertain_send_never_uses_another_path(self):
        browser = mock.Mock()
        receipt = {"ok": False, "sent": False, "uncertain": True}
        browser.send_reply_from_manage.return_value = receipt
        record = {"comment": "读者提问", "reply": "回复", "answer_url": "https://www.zhihu.com/answer/12"}
        self.assertEqual(reply_task._send_reply(browser, record, None), receipt)
        browser.page.goto.assert_not_called()
        browser.send_reply.assert_not_called()

    def test_cancel_before_reply_does_not_consume_the_readers_turn(self):
        record = {"comment": "读者提问", "reply": "回复", "dry_run": False}
        with mock.patch.object(reply_task, "check_cancel", side_effect=WorkflowCancelled("停止")), \
                mock.patch.object(reply_task.checkin, "append_reply") as append:
            with self.assertRaises(WorkflowCancelled):
                reply_task._handle_reply(mock.Mock(), record, True, None, datetime(2026, 12, 31))
        self.assertNotIn("attempted", record)
        append.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行离线 DOM 替身")
    def test_comment_submission_applies_to_the_matching_editor_only(self):
        script = """
        const submit = """ + browser_interact._CLICK_PUBLISH_JS + """;
        const manage = """ + browser_interact._CLICK_MANAGE_PUBLISH_JS + """;
        const run = (dispatch, expected, local, disabled) => {
          const fired = [];
          const buttons = [0, 1].map(i => ({
            innerText: '发布', offsetParent: {}, disabled: i === 0 && disabled,
            getBoundingClientRect: () => ({width: 10, height: 10}),
            click: () => fired.push(i)
          }));
          const editor = {
            innerText: '写好的回复', offsetParent: {},
            parentElement: {contains: button => !local || button === buttons[0]}
          };
          global.getComputedStyle = () => ({});
          global.document = {
            activeElement: editor,
            querySelectorAll: selector => selector === 'button' ? buttons : [editor]
          };
          dispatch(expected);
          return fired;
        };
        console.log(JSON.stringify([submit, manage].map(f => [
            run(f, '写好的回复', true, false), run(f, '写好的回复', false, false),
            run(f, '另一条回复', true, false), run(f, '写好的回复', true, true)
        ])));
        """
        output = subprocess.check_output(["node", "-e", script], encoding="utf8", timeout=10)
        self.assertEqual(json.loads(output), [[[0], [], [], []]] * 2)


if __name__ == "__main__":
    unittest.main()
