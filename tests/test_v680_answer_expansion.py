"""离线合成 DOM。使用独立无头上下文，不读账号、不访问网络。"""

import sys
import unittest
from unittest.mock import Mock

from applications.zhihu_story.browser_dom import DomReadMixin
from applications.zhihu_story.browser_utils import (
    _EXPAND_FIRST_COLLAPSED_JS, _PRIMARY_ANSWER_JS, _VISIBLE_ANSWERS_JS,
)


def _card(aid, control="", badge="", text="预览正文"):
    return f"""
      <div class="QuestionAnswer-content"><article class="AnswerItem" data-answer-id="{aid}">
        <div class="ContentItem-time">发布于 2026-01-{aid:02d}</div>
        <div class="AuthorInfo"><a href="/people/p{aid}">作者{aid}</a></div>
        {badge}
        <div class="RichContent"><div class="RichContent-inner">{text}</div>{control}</div>
        <div class="ContentItem-actions"><button class="VoteButton">赞同 1.2 万</button></div>
      </article></div>"""


class OfflineAnswerDomTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(
            headless=True, channel="msedge" if sys.platform == "win32" else None)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(offline=True)
        self.addCleanup(self.page.close)

    def test_relay_paste_capture_blocks_changed_text_before_editor(self):
        from applications.zhihu_story.browser_write import WriteActionsMixin
        self.page.set_content('<div contenteditable="true"></div>')
        self.page.evaluate("""() => {
          window.delivered = 0;
          document.querySelector('div').addEventListener('paste', () => window.delivered++);
        }""")
        browser = WriteActionsMixin()
        browser.page = Mock(url="about:blank")
        editor = self.page.locator("div")

        def evaluate(script, *args):
            if "navigator.clipboard.write" in script:
                return True  # 不接触系统剪贴板
            return self.page.evaluate(script, *args)

        def paste(key):
            self.assertEqual(key, "Control+V")
            self.page.evaluate("""text => {
              const data = new DataTransfer();
              data.setData('text/plain', text);
              const event = new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true});
              window.allowed = document.querySelector('div').dispatchEvent(event);
            }""", payload)

        browser._safe_evaluate = evaluate
        browser.page.keyboard.press.side_effect = paste
        payload = "外部覆盖"
        with self.assertRaisesRegex(RuntimeError, "剪贴板已被外部修改"):
            browser._paste_rich(editor, "", "甲\n乙", require_empty=True)
        self.assertEqual(self.page.evaluate("[allowed, delivered, __aqPasteGuard.reason]"),
                         [False, 0, "clipboard_changed"])
        payload = "甲\r\n乙"
        browser._paste_rich(editor, "", "甲\n乙", require_empty=True)
        self.assertEqual(self.page.evaluate("[allowed, delivered, __aqPasteGuard.ok]"), [True, 1, True])
        payload = "用户再次粘贴"
        paste("Control+V")
        self.assertEqual(self.page.evaluate("delivered"), 2)

    def load(self, html):
        self.page.set_content("""
          <base href="https://www.zhihu.com/question/123">
          <h1 class="QuestionHeader-title">问题</h1>
          <script>
            window.clicks = [];
            document.addEventListener("click", e => {
              e.preventDefault();
              window.clicks.push(e.target.id);
              if (!e.target.classList.contains("safe")) return;
              const old = e.target.closest(".AnswerItem");
              const copy = old.cloneNode(true);
              copy.querySelector(".ContentItem-time").remove();
              copy.querySelector(".AuthorInfo").remove();
              copy.querySelector(".RichContent").innerHTML =
                '<div class="RichContent-inner">已经展开的完整回答' + old.dataset.answerId + '</div>';
              old.replaceWith(copy);
            });
          </script>""" + html)

    def test_header_only_deduplicates_tags_and_caps_at_twelve(self):
        pills = "".join(f'<a href="/topic/{n}">标签{n}</a>' for n in range(16))
        self.load('<div class="QuestionHeader-tags"><span class="Tag">悬疑</span></div>'
                  '<div class="QuestionHeader-topics"><span class="TopicLink"> 小\u200b 说 </span>'
                  '<a href="/topic/1">小说</a>' + pills + '</div>' +
                  _card(1, '<a href="/topic/7">明星</a>'))
        for script in (_PRIMARY_ANSWER_JS, _VISIBLE_ANSWERS_JS):
            result = self.page.evaluate(script)
            self.assertEqual(result["topics"], ["悬疑", "小说"] + [f"标签{i}" for i in range(10)])

    def test_normal_and_vip_reflow_preserves_answer_identity_and_flags(self):
        self.load(_card(1, '<button id="vip" class="safe">继\u200b续 阅读</button>',
                        '<div class="PaidAnswer">盐选专栏</div><div class="Badge">虚构创作</div>') +
                  _card(2, '<button class="ContentItem-more safe" id="more">阅读全文</button>') +
                  _card(3, '<span role="button" id="role" class="safe">展开全文</span>') +
                  _card(4, '<button class="ContentItem-rightButton safe" id="right">展开阅读全文</button>') +
                  _card(5, '<span class="RichContent-collapsedText safe" id="span">阅读全文</span>'))
        rows = self.page.evaluate(_VISIBLE_ANSWERS_JS, 5)["answers"]
        self.assertEqual(self.page.evaluate("clicks"), ["vip", "more", "role", "right", "span"])
        self.assertEqual(len(rows), 5)
        for i, row in enumerate(rows, 1):
            self.assertEqual(row["answer"], f"已经展开的完整回答{i}")
            self.assertEqual(row["expand_state"], "expanded")
            self.assertEqual(row["is_paid_yanxuan"], i == 1)
            self.assertEqual(row["has_fiction_disclaimer"], i == 1)
            self.assertEqual(row["footer"]["publish_time"], f"2026-01-0{i}")
            self.assertEqual(row["footer"]["author_name"], f"作者{i}")
            self.assertEqual(row["footer"]["likes"], 12000)

    def test_first_only_and_no_double_click_after_repeated_settle(self):
        control = '<button class="ContentItem-more" id="first">继续阅读</button>'
        self.load(_card(1, control, '<span class="PaidAnswer">付费专栏</span>') +
                  _card(2, '<button id="second">阅读全文</button>'))
        for _ in range(3):
            self.page.evaluate(_EXPAND_FIRST_COLLAPSED_JS)
        row = self.page.evaluate(_PRIMARY_ANSWER_JS)
        self.assertEqual(self.page.evaluate("clicks"), ["first"])
        self.assertEqual(row["expand_state"], "paid_preview")

    def test_settle_keeps_time_and_author_when_nodes_disappear(self):
        self.load(_card(1, '<button class="safe ContentItem-more">阅读全文</button>',
                        '<div class="Notice">虚构创作</div>'))
        self.page.evaluate(_EXPAND_FIRST_COLLAPSED_JS)
        row = self.page.evaluate(_PRIMARY_ANSWER_JS)
        self.assertEqual(row["footer"]["author_name"], "作者1")
        self.assertEqual(row["footer"]["publish_time"], "2026-01-01")
        self.assertTrue(row["has_fiction_disclaimer"])
        self.assertEqual(row["expand_state"], "expanded")

    def test_text_growth_that_ends_at_a_paywall_is_still_a_preview(self):
        self.load(_card(1, '<button id="more">展开全文</button>'))
        self.page.evaluate("""() => {
          document.getElementById("more").onclick = function () {
            this.parentElement.querySelector(".RichContent-inner").innerText += "新增可读的预览段落";
            this.outerHTML = '<button id="buy">开通盐选会员继续阅读</button>';
          };
        }""")
        row = self.page.evaluate(_PRIMARY_ANSWER_JS)
        self.assertTrue(row["is_paid_yanxuan"])
        self.assertEqual(row["expand_state"], "paid_preview")
        self.assertEqual(self.page.evaluate("clicks"), ["more"])

    def test_paid_preview_purchase_control_is_never_clicked(self):
        self.load(_card(1, '''
          <div class="PaidPreview"><button class="safe" id="purchase"
            data-action="purchase" aria-label="vip purchase">继续阅读</button></div>'''))
        self.page.evaluate(_EXPAND_FIRST_COLLAPSED_JS)
        row = self.page.evaluate(_PRIMARY_ANSWER_JS)
        self.assertTrue(row["is_paid_yanxuan"])
        self.assertEqual(row["expand_state"], "paid_preview")
        self.assertEqual(self.page.evaluate("clicks"), [])

    def test_payment_container_and_action_guards_work_independently(self):
        wrappers = ["PaidAnswer", "PaidPreview", "PaidCard", "Paywall", "VipBox", "MemberOnly"]
        controls = "".join(f'<div class="{name}"><button>继续阅读</button></div>' for name in wrappers)
        controls += "".join(f'<button {attr}="{action}">阅读全文</button>'
                            for attr in ("data-action", "class", "aria-label")
                            for action in ("Purchase", "BUY", "pay", "Vip", "unlock", "Member"))
        controls += '<div data-action="purchase"><button>继续阅读</button></div>'
        self.load(_card(1, controls))
        self.assertFalse(self.page.evaluate(_EXPAND_FIRST_COLLAPSED_JS))
        self.assertEqual(self.page.evaluate(_PRIMARY_ANSWER_JS)["expand_state"], "paid_preview")
        row = self.page.evaluate(_VISIBLE_ANSWERS_JS, 1)["answers"][0]
        self.assertEqual(row["expand_state"], "paid_preview")
        self.assertEqual(self.page.evaluate("clicks"), [])

    def test_all_visible_paid_and_fiction_signal_nodes_are_inspected(self):
        self.load(_card(1, '', '''
          <span class="PaidPreview" hidden>盐选专栏</span>
          <span class="PaidAnswer">盐选专栏</span>
          <span class="Badge" hidden>虚构创作</span>
          <span class="Notice">虚构创作</span>'''))
        # The first matching badge is hidden.  A later visible sibling must
        # still contribute its answer-scoped metadata.
        for script in (_EXPAND_FIRST_COLLAPSED_JS, _PRIMARY_ANSWER_JS, _VISIBLE_ANSWERS_JS):
            if script == _EXPAND_FIRST_COLLAPSED_JS:
                self.assertFalse(self.page.evaluate(script))
                continue
            data = self.page.evaluate(script, 1) if script == _VISIBLE_ANSWERS_JS else self.page.evaluate(script)
            row = data["answers"][0] if "answers" in data else data
            self.assertTrue(row["is_paid_yanxuan"])
            self.assertTrue(row["has_fiction_disclaimer"])
            self.assertEqual(row["expand_state"], "paid_preview")

    def test_never_click_upsell_navigation_comment_or_hidden_control(self):
        wrappers = ["Comments", "ReplyList", "ContentItem-actions", "Modal", "AdCard",
                    "Recommendations", "Purchase", "VipUpsell", "PaidAnswer-cta"]
        controls = "".join(f'<div class="{name}"><button>继续阅读</button></div>' for name in wrappers)
        controls += "".join(f'<button class="ContentItem-more">{word}继续阅读</button>'
                            for word in ("购买", "开通", "付费", "解锁", "会员", "登录", "下载", "App", "收起"))
        controls += """
          <a href="/market/paid_column/1"><span class="RichContent-collapsedText">阅读全文</span></a>
          <a role="button" href="https://example.org/">继续阅读</a>
          <button aria-label="购买">继续阅读</button><button disabled>阅读全文</button>
          <div role="dialog"><button>阅读全文</button></div>
          <button style="opacity:0">阅读全文</button><button hidden>展开全文</button>
          <button aria-disabled="true">展开全文</button><button data-url="/buy">继续阅读</button>
          <button>开通会员<span class="RichContent-collapsedText">阅读全文</span></button>
          <span class="RichContent-collapsedText">继续阅读</span>"""
        self.load(_card(1, controls) + _card(2, '<div class="Comment"><span class="PaidAnswer">'
                  '盐选专栏</span><span class="Badge">虚构创作</span></div>'))
        self.page.evaluate(_EXPAND_FIRST_COLLAPSED_JS)
        self.assertEqual(self.page.evaluate(_PRIMARY_ANSWER_JS)["expand_state"], "paid_preview")
        first, second = self.page.evaluate(_VISIBLE_ANSWERS_JS, 2)["answers"]
        self.assertTrue(first["is_paid_yanxuan"])
        self.assertFalse(second["is_paid_yanxuan"])
        self.assertFalse(second["has_fiction_disclaimer"])
        self.assertEqual(second["expand_state"], "expanded")
        self.assertEqual(self.page.evaluate("clicks"), [])

    def test_missing_answer_does_not_expand_document(self):
        self.load('<div class="RichContent"><button class="ContentItem-more">阅读全文</button></div>')
        self.page.evaluate(_EXPAND_FIRST_COLLAPSED_JS)
        self.assertFalse(self.page.evaluate(_PRIMARY_ANSWER_JS)["answer"])
        self.assertEqual(self.page.evaluate(_VISIBLE_ANSWERS_JS, 3)["answers"], [])
        self.assertEqual(self.page.evaluate("clicks"), [])

    def test_external_continue_link_does_not_prove_full_text(self):
        self.load(_card(1, '<a href="https://example.org/">继续阅读</a>'))
        self.assertEqual(self.page.evaluate(_PRIMARY_ANSWER_JS)["expand_state"], "unknown")
        self.assertEqual(self.page.evaluate("clicks"), [])

    def test_ambiguous_control_and_duplicate_id(self):
        self.load(_card(1, '<button class="ContentItem-more">查看详情</button>') +
                  _card(1, '<button id="duplicate">阅读全文</button>') + _card(2, text="完整\u200b正文"))
        a, b = self.page.evaluate(_VISIBLE_ANSWERS_JS, 2)["answers"]
        self.assertEqual(a["expand_state"], "unknown")
        self.assertEqual(b["answer"], "完整正文")
        self.assertEqual(self.page.evaluate("clicks"), [])


class AdapterFieldsTest(unittest.TestCase):
    def test_both_adapters_keep_paid_metadata(self):
        adapter = DomReadMixin()
        adapter._wait_answer_container = Mock(return_value=True)
        adapter._settle_answer_page = Mock()
        item = dict(answer="正文", footer={}, is_paid_yanxuan=True,
                    has_fiction_disclaimer=True, expand_state="paid_preview")
        header = dict(title="标题", topics=["小说"])
        adapter._safe_evaluate = Mock(side_effect=[dict(header, **item), dict(header, answers=[item])])
        self.assertEqual(adapter.get_primary_answer(min_length=1), dict(header, **item))
        self.assertEqual(adapter.get_visible_answers(), dict(header, answers=[item]))
