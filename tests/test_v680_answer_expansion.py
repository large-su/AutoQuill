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

        # 焦点被切走（粘贴事件目标偏离原编辑器）也必须被捕获监听器阻止
        self.page.set_content('<div id="ed" contenteditable="true"></div><div id="other" contenteditable="true"></div>')
        self.page.evaluate("""() => {
          window.delivered = 0;
          document.getElementById('other').addEventListener('paste', () => window.delivered++);
        }""")
        editor2 = self.page.locator("#ed")
        def paste_to_other(key):
            self.page.evaluate("""text => {
              const data = new DataTransfer();
              data.setData('text/plain', text);
              const event = new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true});
              window.allowed = document.getElementById('other').dispatchEvent(event);
            }""", "甲\n乙")
        browser.page.keyboard.press.side_effect = paste_to_other
        with self.assertRaisesRegex(RuntimeError, "偏离回答编辑器"):
            browser._paste_rich(editor2, "", "甲\n乙", require_empty=True)
        self.assertEqual(self.page.evaluate("[allowed, delivered, __aqPasteGuard.reason]"),
                         [False, 0, "target_mismatch"])
        # 安装守卫前焦点已跳到无关编辑框时，editor_selector 绑定必须直接拒绝安装且不按 Ctrl+V
        self.page.set_content(
            '<div id="stray" contenteditable="true"></div>'
            '<div class="AnswerForm-editor"><div id="ans" contenteditable="true"></div></div>')
        editor3 = Mock()
        editor3.inner_html.return_value = ""
        editor3.focus.side_effect = lambda: self.page.evaluate("() => document.getElementById('stray').focus()")
        browser.page.keyboard.press.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "安装剪贴板校验"):
            browser._paste_rich(editor3, "", "甲\n乙", require_empty=True,
                                editor_selector='.AnswerForm-editor [contenteditable="true"]')
        browser.page.keyboard.press.assert_not_called()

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

    def test_v681_hot_comment_modifier_does_not_drop_answer(self):
        # 登录态真机 557968566：带热评的回答 .RichContent 上挂有 RichContent--hasHotComment；
        # 同时硬排除节点（data-ad / CommentItem / role="dialog"）仍须被排除，正文内嵌评论文本不泄漏。
        self.page.set_content("""
          <base href="https://www.zhihu.com/question/557968566">
          <h1 class="css-16ekafs">白月光的杀伤力有多大？</h1>
          <div class="List-item">
            <div class="ContentItem AnswerItem" data-answer-id="901">
              <div class="ContentItem-time">发布于 2026-12-01</div>
              <div class="AuthorInfo"><a href="/people/hot1">热评作者</a></div>
              <div class="RichContent KiurgCTCIJz2O3kQkipx RichContent--unescapable RichContent--hasHotComment">
                <div class="RichContent-inner">
                  <p>这是带热评的完整故事正文，不能被 comment 子串选择器误杀。</p>
                  <div class="Comments-container">绝对不能泄漏到正文的评论区文案</div>
                  <p>第二段仍然保留段落边界。</p>
                </div>
                <div class="Comments-container"><button id="comment-more">继续阅读</button><span class="PaidAnswer">盐选专栏</span></div>
              </div>
              <div class="ContentItem-actions"><button class="VoteButton">赞同 3456</button></div>
            </div>
            <div class="ContentItem AnswerItem" data-answer-id="902" data-ad="1">
              <div class="RichContent"><div class="RichContent-inner">广告回答必须排除</div></div>
            </div>
            <div class="ContentItem AnswerItem" data-answer-id="903">
              <div class="RichContent" role="dialog"><div class="RichContent-inner">弹窗内容必须排除</div></div>
            </div>
            <div class="ContentItem AnswerItem" data-answer-id="904">
              <div class="RichContent"><div class="RichText CommentItem">评论伪装节点必须排除</div></div>
            </div>
          </div>""")
        vis = self.page.evaluate(_VISIBLE_ANSWERS_JS, 5)
        self.assertEqual(len(vis["answers"]), 3)
        row = vis["answers"][0]
        self.assertIn("带热评的完整故事正文", row["answer"])
        self.assertIn("第二段仍然保留段落边界", row["answer"])
        self.assertIn("\n\n", row["answer"])
        self.assertNotIn("绝对不能泄漏到正文的评论区文案", row["answer"])
        self.assertFalse(row["is_paid_yanxuan"])
        self.assertEqual(row["expand_state"], "expanded")
        self.assertEqual(row["footer"]["likes"], 3456)
        # data-ad 的 902 被跳过；903(role=dialog) 和 904(CommentItem) 正文被清零
        self.assertEqual(vis["answers"][1]["answer"], "")
        self.assertEqual(vis["answers"][2]["answer"], "")
        prim = self.page.evaluate(_PRIMARY_ANSWER_JS)
        self.assertIn("带热评的完整故事正文", prim["answer"])
        self.assertNotIn("绝对不能泄漏到正文的评论区文案", prim["answer"])

    def test_v681_logged_in_header_topic_pills_and_ad_exclusion(self):
        # 登录态新版页头：顶部吸顶条 HEADER.LeanAppHeaderBar[role=banner] 藏着 h1[0] 且排在话题胶囊之前，
        # 脚本必须跳过吸顶条 h1[0] 并锚定 .QuestionPage 内的主标题 h1[1]；同时空旧占位回落新版并排除无关区域。
        self.page.set_content("""
          <base href="https://www.zhihu.com/question/479596676">
          <header class="LeanAppHeaderBar css-mv40fo" role="banner">
            <div class="PageHeader"><h1 class="css-1bojrlv">有没有平平淡淡细水长流的古言小说？</h1></div>
            <div class="Tag"><a class="TopicLink" href="//www.zhihu.com/topic/101">脑洞文</a></div>
          </header>
          <nav><div class="Tag"><a class="TopicLink" href="//www.zhihu.com/topic/102">爽文</a></div></nav>
          <main class="App-main">
            <div class="QuestionPage">
              <div class="QuestionHeader-topics"><a class="TopicLink" href="//www.zhihu.com/topic/0">   </a></div>
              <div class="TopPromoOutsideHeader"><div class="Tag"><a class="TopicLink" href="//www.zhihu.com/topic/103">鬼故事</a></div></div>
              <div class="css-1esd2rv">
                <div class="css-tohka4">
                  <div class="Tag css-pynx3m"><span class="Tag-content"><a class="TopicLink" href="//www.zhihu.com/topic/19554143"><div class="css-1gomreu">故事</div></a></span></div>
                  <div class="Tag css-pynx3m"><span class="Tag-content"><a class="TopicLink" href="//www.zhihu.com/topic/19562533"><div class="css-1gomreu">言情</div></a></span></div>
                  <div class="Tag css-pynx3m"><span class="Tag-content"><a class="TopicLink" href="//www.zhihu.com/topic/21241454"><div class="css-1gomreu">古言</div></a></span></div>
                </div>
                <h1 class="css-16ekafs">有没有平平淡淡细水长流的古言小说？</h1>
              </div>
              <div class="QuestionAnswers-answers">
                <div class="ContentItem AnswerItem" data-answer-id="801">
                  <div class="RichContent"><div class="RichContent-inner"><h1>回答内标题</h1>正文内容<div class="Tag"><a class="TopicLink" href="//www.zhihu.com/topic/999">明星</a></div></div></div>
                </div>
              </div>
              <div class="RelatedQuestions"><div class="Tag"><a class="TopicLink" href="//www.zhihu.com/topic/666">悬疑</a></div></div>
              <div class="Question-sideColumn"><div class="Tag"><a class="TopicLink" href="//www.zhihu.com/topic/888">财经</a></div></div>
              <div class="Banner-link"><div class="Banner-adTag-new"><div class="Tag"><a class="TopicLink" href="//www.zhihu.com/topic/777">广告</a></div></div></div>
            </div>
          </main>
          <footer><div class="Tag"><a class="TopicLink" href="//www.zhihu.com/topic/555">甜文</a></div></footer>""")
        for script in (_PRIMARY_ANSWER_JS, _VISIBLE_ANSWERS_JS):
            res = self.page.evaluate(script, 3) if script == _VISIBLE_ANSWERS_JS else self.page.evaluate(script)
            self.assertEqual(res["title"], "有没有平平淡淡细水长流的古言小说？")
            self.assertEqual(res["topics"], ["故事", "言情", "古言"])

    def test_v682_actions_hot_comment_modifier_keeps_votes_and_overlay_expand(self):
        # 登录态真机 638495499：操作栏同时挂 ContentItem-actions--hasHotComment，
        # 不得把里面的 VoteButton（赞同 1.8 万）、评论数与「展开」按钮当成评论区排掉；
        # 同时带 aria-label="发布于..." 的编辑时间优先读原始发布时间。
        self.page.set_content("""
          <base href="https://www.zhihu.com/question/638495499">
          <script>
            window.clicks = [];
            document.addEventListener("click", e => {
              const btn = e.target.closest("button");
              if (!btn) return;
              window.clicks.push(btn.id || btn.innerText.trim());
              if (btn.id === "overlay-hot") {
                btn.closest(".RichContent").classList.remove("is-collapsed");
                btn.remove();
              }
            });
          </script>
          <main class="App-main"><div class="QuestionPage">
            <div class="css-1esd2rv">
              <div class="Tag"><span class="Tag-content"><a class="TopicLink" href="//www.zhihu.com/topic/1">双男主文</a></span></div>
              <h1 class="css-16ekafs">求双男主文推荐。?</h1>
            </div>
            <div class="ContentItem AnswerItem" data-answer-id="63801">
              <div class="ContentItem-time" aria-label="编辑于2026-12-25 23:03"><a aria-label="发布于2026-12-20 13:04" href="/question/638495499/answer/63801">编辑于2026-12-25 23:03</a></div>
              <div class="RichContent KiurgCTCIJz2O3kQkipx is-collapsed RichContent--unescapable RichContent--hasHotComment">
                <div class="RichContent-inner">这是带热评的万字热门故事正文。</div>
                <div class="ContentItem-actions ContentItem-actions--hasHotComment gFmfpxXxmCOR0sWGQKB4">
                  <button class="Button VoteButton" id="vote-hot" type="button">赞同 1.8 万</button>
                  <button class="Button ContentItem-action" type="button">269 条评论</button>
                  <button class="css-mwt3lq" id="overlay-hot" type="button" aria-label="展开" data-content-toggle-placement="overlay">展开</button>
                </div>
              </div>
            </div>
            <div class="ContentItem AnswerItem" data-answer-id="63802">
              <div class="ContentItem-time" aria-label="发布于北京">发布于 2026-12-21</div>
              <div class="RichContent"><div class="RichContent-inner">第二篇带非时间发布地点的回答正文。</div></div>
            </div>
          </div></main>""")
        vis = self.page.evaluate(_VISIBLE_ANSWERS_JS, 3)
        self.assertEqual(vis["topics"], ["双男主文"])
        self.assertEqual(self.page.evaluate("clicks"), ["overlay-hot"])
        self.assertEqual(len(vis["answers"]), 2)
        row = vis["answers"][0]
        self.assertEqual(row["expand_state"], "expanded")
        self.assertEqual(row["footer"]["likes"], 18000)
        self.assertEqual(row["footer"]["comments"], 269)
        self.assertEqual(row["footer"]["publish_time"], "2026-12-20 13:04")
        # 非时间戳 aria-label（如「发布于北京」）必须忽略并回退读取可见日期
        self.assertEqual(vis["answers"][1]["footer"]["publish_time"], "2026-12-21")

    def test_v681_logged_in_overlay_expand_and_inline_linkcard_and_icon_retract(self):
        # 1) 登录态 2026 DOM：.RichContent.is-collapsed 内，.ContentItem-actions 里挂载 data-content-toggle-placement="overlay" 的「展开」按钮
        # 2) 正文内联盐选专栏 LinkCard 标记 is_paid_yanxuan 但不误判为 paywall（未折叠时也直接判定 expanded）
        # 3) 正文外的独立 paid_column .LinkCard 仍判为 paywall / paid_preview
        # 4) 空文本收起图标按钮（data-zop-retract-question="true"）不误判为折叠
        self.page.set_content("""
          <base href="https://www.zhihu.com/question/1966198089846096915">
          <h1 class="css-16ekafs">求推荐好看的沙雕脑洞文?</h1>
          <script>
            window.clicks = [];
            document.addEventListener("click", e => {
              const btn = e.target.closest("button");
              if (!btn) return;
              window.clicks.push(btn.id || btn.innerText.trim());
              if (btn.id === "overlay1") {
                btn.closest(".RichContent").classList.remove("is-collapsed");
                btn.remove();
              } else if (btn.id === "overlay-paywall") {
                const rc = btn.closest(".RichContent");
                rc.classList.remove("is-collapsed");
                btn.remove();
                // 模拟延迟 900ms 后注入的付费墙，验证展开等待窗不会 700ms 提前误判 expanded
                setTimeout(() => {
                  const gate = document.createElement("div");
                  gate.className = "PaidPreview";
                  gate.textContent = "开通盐选会员继续阅读";
                  rc.appendChild(gate);
                }, 900);
              }
            });
          </script>
          <div class="ContentItem AnswerItem" data-answer-id="1001">
            <div class="RichContent is-collapsed RichContent--unescapable">
              <div class="RichContent-inner">
                <div class="RichText">【全文完】完整故事正文足够长。
                  <div class="RichText-LinkCardContainer">
                    <a class="LinkCard new" href="https://www.zhihu.com/market/paid_column/2098/section/2099">专栏卡片</a>
                  </div>
                </div>
              </div>
              <div class="ContentItem-actions">
                <button class="VoteButton" id="vote1">赞同 888</button>
                <button class="css-mwt3lq" id="overlay1" type="button" aria-label="展开" data-content-toggle-placement="overlay">展开</button>
                <button id="actions-bad" type="button">继续阅读</button>
              </div>
            </div>
          </div>
          <div class="ContentItem AnswerItem" data-answer-id="1002">
            <div class="RichContent">
              <div class="RichContent-inner">已经完全展开的回答正文。
                <div class="RichText-LinkCardContainer">
                  <a class="LinkCard new" href="https://www.zhihu.com/market/paid_column/3001/section/3002">内联归属卡</a>
                </div>
              </div>
              <button class="Button ContentItem-rightButton" id="icon-retract" data-zop-retract-question="true"></button>
            </div>
            <div class="ContentItem-actions"><button class="VoteButton">赞同 520</button></div>
          </div>
          <div class="ContentItem AnswerItem" data-answer-id="1003">
            <div class="RichContent">
              <div class="RichContent-inner">试读预览正文。</div>
              <a class="LinkCard" href="https://www.zhihu.com/market/paid_column/4001">正文外专栏付费卡</a>
            </div>
          </div>
          <div class="ContentItem AnswerItem" data-answer-id="1004">
            <div class="RichContent is-collapsed">
              <div class="RichContent-inner">点击展开后弹出付费墙的回答。</div>
              <div class="ContentItem-actions">
                <button id="overlay-paywall" type="button" data-content-toggle-placement="overlay">展开</button>
              </div>
            </div>
          </div>
          <div class="ContentItem AnswerItem" data-answer-id="1005">
            <div class="RichContent is-collapsed">
              <div class="RichContent-inner">非法覆盖属性按钮绝不能被点击。</div>
              <div class="ContentItem-actions">
                <button id="bad-sub" type="button" data-content-toggle-placement="overlay" data-action="subscribe">展开</button>
                <button id="bad-vote" type="button" data-content-toggle-placement="overlay" data-action="vote">展开</button>
                <button id="bad-form" type="button" data-content-toggle-placement="overlay" form="f1">展开</button>
              </div>
            </div>
          </div>""")
        rows = self.page.evaluate(_VISIBLE_ANSWERS_JS, 5)["answers"]
        self.assertEqual(self.page.evaluate("clicks"), ["overlay1", "overlay-paywall"])
        self.assertEqual(len(rows), 5)
        self.assertTrue(rows[0]["is_paid_yanxuan"])
        self.assertEqual(rows[0]["expand_state"], "expanded")
        self.assertEqual(rows[0]["footer"]["likes"], 888)
        # 1002: 已展开 + 内联归属卡 + 空文本收起图标 → expanded 且 is_paid_yanxuan=True
        self.assertTrue(rows[1]["is_paid_yanxuan"])
        self.assertEqual(rows[1]["expand_state"], "expanded")
        # 1003: 正文外 LinkCard 仍判 paid_preview
        self.assertTrue(rows[2]["is_paid_yanxuan"])
        self.assertEqual(rows[2]["expand_state"], "paid_preview")
        # 1004: 展开后触发付费墙 → paid_preview
        self.assertTrue(rows[3]["is_paid_yanxuan"])
        self.assertEqual(rows[3]["expand_state"], "paid_preview")
        # 1005: 危险 overlay 按钮未被点且仍为折叠 → unknown
        self.assertEqual(rows[4]["expand_state"], "unknown")

    def test_v681_get_draft_content_fetch_real_js_responses(self):
        # 在真实无头 Edge 中执行 WriteActionsMixin.get_draft_content 的真实 fetch JS，
        # 覆盖白名单（200 {} / content:null / 204 / 404 JSON）与各类拒绝信封。
        from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
        from applications.zhihu_story.browser_write import WriteActionsMixin

        self.page.set_content("<html><body></body></html>")
        browser = WriteActionsMixin()
        browser._safe_evaluate = lambda js, *args: self.page.evaluate(js, *args)

        def _mock_fetch(status, body, *, reject=False):
            if reject:
                self.page.evaluate("() => { window.fetch = () => Promise.reject(new Error('net')); }")
            else:
                self.page.evaluate(
                    """([st, text]) => {
                      window.fetch = () => Promise.resolve({
                        status: st,
                        ok: st >= 200 && st < 300,
                        text: () => Promise.resolve(text),
                      });
                    }""", [status, body])

        # 1) 登录态实测：无草稿返回 HTTP 200 + {} → 合法空草稿 ""
        _mock_fetch(200, "{}")
        self.assertEqual(browser.get_draft_content("479596676", raise_on_error=True), "")
        # 2) HTTP 200 + {"content": null} → 合法空草稿 ""
        _mock_fetch(200, '{"content": null}')
        self.assertEqual(browser.get_draft_content("479596676", raise_on_error=True), "")
        # 3) HTTP 404 JSON / 204 → 合法空草稿 ""
        _mock_fetch(404, '{"error": {"code": 4041, "message": "not found"}}')
        self.assertEqual(browser.get_draft_content("479596676", raise_on_error=True), "")
        _mock_fetch(204, "")
        self.assertEqual(browser.get_draft_content("479596676", raise_on_error=True), "")
        # 4) HTTP 200 + 真实草稿 HTML → 原样返回
        _mock_fetch(200, '{"content": "<p>已有草稿正文</p>"}')
        self.assertEqual(browser.get_draft_content("479596676", raise_on_error=True), "<p>已有草稿正文</p>")
        # 5) HTTP 401 → 明确抛 ZhihuLoginRequired
        _mock_fetch(401, '{"error": {"message": "Unauthorized"}}')
        with self.assertRaises(ZhihuLoginRequired):
            browser.get_draft_content("479596676", raise_on_error=True)
        # 6) 各类异常/未知信封 → 一律中止写入（绝不误当空草稿覆盖人工稿）
        for st, body, rej in (
            (200, "", False),
            (200, "   ", False),
            (200, "<html>login</html>", False),
            (200, '{"code": 403, "message": "denied"}', False),
            (200, '{"code": 403, "content": ""}', False),
            (200, '{"success": false}', False),
            (200, '{"success": false, "content": ""}', False),
            (200, '{"data": {"content": "existing draft"}}', False),
            (200, '{"error": {"message": "rate limit"}}', False),
            (206, "{}", False),
            (404, "<html>404 Not Found</html>", False),
            (404, '{"error": {"code": 403}}', False),
            (404, '{"error": "unknown route"}', False),
            (404, '{"error": {"code": 404, "message": "Question not found"}}', False),
            (404, '{"error": {"name": "UserNotFound"}}', False),
            (500, "Internal Server Error", False),
            (200, "not-json", False),
            (0, "", True),
        ):
            _mock_fetch(st, body, reject=rej)
            self.assertEqual(browser.get_draft_content("479596676"), "")
            with self.assertRaisesRegex(RuntimeError, "无法确认知乎服务端草稿内容"):
                browser.get_draft_content("479596676", raise_on_error=True)

    def test_v681_draft_page_ready_js_rejects_loading_shell_and_accepts_empty_state(self):
        from applications.zhihu_story.browser_write import WriteActionsMixin
        js = WriteActionsMixin._DRAFT_PAGE_READY_JS
        # 1) 通用壳体正在加载中 → False
        self.page.set_content('<div class="Creator-main"><div class="Loading">加载中…</div></div>')
        self.assertFalse(self.page.evaluate(js))
        # 2) 空壳无明确空态文案 → False
        self.page.set_content('<div class="Creator-main"></div>')
        self.assertFalse(self.page.evaluate(js))
        # 3) 明确已加载空态 → True
        self.page.set_content('<div class="Creator-main"><div class="EmptyState">暂无草稿</div></div>')
        self.assertTrue(self.page.evaluate(js))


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
