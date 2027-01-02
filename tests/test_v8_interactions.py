"""纯离线验证评论卡片定位、互动幂等与取消边界。"""
import json
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

from applications.zhihu_story import browser_interact as bi
from applications.zhihu_story.browser_utils import ZhihuLoginRequired
from core.task_context import WorkflowCancelled, WebInteractionError, cancellation_scope


class InteractionProbe(bi.InteractMixin, bi.ReplyActionsMixin):
    def __init__(self):
        self.page = Mock(url=bi.COMMENT_MANAGE_URL)
        self._safe_evaluate = Mock(return_value={})


class InteractionBoundaryTests(unittest.TestCase):
    def test_no_navigation_when_rechecking_pending_reply(self):
        browser = InteractionProbe()
        browser.collect_manage_comments(go=False, scrolls=0)
        browser.page.goto.assert_not_called()
        browser.page.reload.assert_not_called()
        browser._safe_evaluate.assert_called_once_with(bi._MANAGE_COMMENTS_JS, 20)
        browser._safe_evaluate.reset_mock()
        browser.page.url = "https://example.invalid/signin"
        with self.assertRaises(ZhihuLoginRequired):
            browser.collect_manage_comments(go=False, scrolls=0)
        browser._safe_evaluate.assert_not_called()

    def test_cancel_stops_before_navigation(self):
        browser = InteractionProbe()
        with cancellation_scope(lambda: True), self.assertRaises(WorkflowCancelled):
            browser.collect_manage_comments()
        browser.page.goto.assert_not_called()

    def test_platform_abort_does_not_trigger_fallback_keystrokes(self):
        for abort in (WorkflowCancelled, WebInteractionError, ZhihuLoginRequired):
            with self.subTest(abort=abort):
                browser = InteractionProbe()
                browser.page.locator.return_value.last.type.side_effect = abort("终止")
                with self.assertRaises(abort):
                    browser._type_into_comment_box("示例文字")
                browser.page.keyboard.type.assert_not_called()
                browser._safe_evaluate.assert_not_called()

    def test_normal_locator_timeout_still_uses_keyboard(self):
        browser = InteractionProbe()
        browser.page.locator.return_value.last.type.side_effect = TimeoutError()
        browser._safe_evaluate.return_value = True
        self.assertEqual(browser._type_into_comment_box("示例文字"), (True, "keyboard.type", ""))
        browser.page.keyboard.type.assert_called_once_with("示例文字")

    def test_follow_and_vote_recheck_the_selected_index_only(self):
        for kind, before, after in (("follow", "关注", "已关注"), ("vote", "赞同", "已赞同")):
            with self.subTest(kind=kind), patch.object(bi.time, "sleep"):
                browser = InteractionProbe()
                initial = {"items": [{"index": 0, kind + "_text": after}, {"index": 2, kind + "_text": before}]}
                changed = {"items": [{"index": 2, kind + "_text": after}]}
                browser.list_interact_targets = Mock(side_effect=[initial, changed, changed])
                browser.click_interact = Mock(return_value={"ok": True})
                setter = getattr(browser, "set_" + kind)
                self.assertEqual(setter(index=2), {
                    "ok": True, "changed": True, "before": before, "after": after, "detail": "已生效"})
                self.assertFalse(setter(index=2)["changed"])
                browser.click_interact.assert_called_once_with(kind, 2)

    @unittest.skipUnless(shutil.which("node"), "需要 Node 执行纯内存页面脚本")
    def test_manage_card_selection_and_collection_share_target(self):
        script = r"""
        const [collect, open] = JSON.parse(require('fs').readFileSync(0, 'utf8'))
          .map(src => eval('(' + src + ')'));
        const clicks = [];
        const link = id => ({href: 'https://example.invalid/question/1/answer/' + id + '?test=1',
                            getAttribute() { return this.href; }});
        function card(id, text, linked) {
          const links = [link(id), link(linked)];
          return {
            innerText: '写得真好\n' + text,
            querySelector(s) { return s.startsWith('a[') ? links[0] : {innerText: text}; },
            querySelectorAll(s) {
              if (s.startsWith('a.')) return [];
              if (s.startsWith('a[')) return links;
              return [{innerText: '回复', click() { clicks.push(id); }}];
            }
          };
        }
        let cards = [card(12, '写得真好', 123), card(123, '写得真好', 12)];
        global.document = {querySelectorAll: () => cards};
        const picked = collect(2).cards[1];
        const select = () => open({answer: '123', text: picked.text}).ok;
        const success = select();
        cards.push(card(123, '写得真好', 12));
        const ambiguous = select();
        cards = [card(12, '写得真好', 123), card(123, '另一条评论', 12)];
        const incidental = select();
        console.log(JSON.stringify({picked, success, ambiguous, incidental, clicks}));
        """
        run = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True,
            input=json.dumps([bi._MANAGE_COMMENTS_JS, bi._MANAGE_CARD_REPLY_JS]), timeout=10,
        )
        result = json.loads(run.stdout)
        self.assertIn("/answer/123?", result["picked"]["answer_href"])
        self.assertTrue(result["success"])
        self.assertFalse(result["ambiguous"])
        self.assertFalse(result["incidental"])
        self.assertEqual(result["clicks"], [123])
