"""WebUI 资源契约及跨页面操作回归，浏览器仅访问拦截后的模拟地址。"""

import os
import re
import unittest
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from core.version import VERSION
from webui.server import app


class FrontendContractTest(unittest.TestCase):
    def test_index_and_compatibility_assets(self):
        client = TestClient(app)
        html = client.get("/").text
        self.assertIn(f'V{VERSION.split(".")[0]}</span>', html)
        paths = re.findall(r'<(?:link|script)\b[^>]*(?:href|src)="([^"]+)"', html)
        self.assertIn("v7/ui.js", paths)
        self.assertIn("v7/lists.js", paths)
        for path in [*paths, "style.css", "evolution.css"]:
            with self.subTest(path=path):
                response = client.get("/" + path.lstrip("/"))
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.content)
                if path.endswith((".css", ".js")) and path != "echarts.min.js":
                    self.assertEqual(response.headers["cache-control"], "no-store")
                if path.endswith(".css"):
                    for imported in re.findall(r'@import url\("([^"]+)"\)', response.text):
                        self.assertEqual(client.get("/" + imported).status_code, 200)

    @unittest.skipUnless(os.environ.get("AQ_UI_TESTS") == "1", "opt-in Edge UI test")
    def test_unsaved_relay_edits_and_draft_filters_survive_navigation(self):
        from playwright.sync_api import sync_playwright

        client = TestClient(app)
        errors, writes, drafts = [], [], []
        tasks = [
            dict(id=key, title=title, raw_story=title, revision=1, status="prepared")
            for key, title in [("a", "甲"), ("b", "乙")]
        ]

        def respond(route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path
            if url.hostname != "autoquill.invalid" or request.method != "GET":
                writes.append((request.method, path))
                return route.abort()
            if path == "/api/relay/tasks":
                return route.fulfill(json={"tasks": tasks})
            if path == "/api/drafts":
                drafts.append(parse_qs(url.query, keep_blank_values=True))
                return route.fulfill(json={"rows": [], "stats": {}})
            if path.startswith("/api/"):
                return route.fulfill(json={"state": "idle", "setup_needed": False})
            response = client.get(path)
            route.fulfill(status=response.status_code, content_type=response.headers["content-type"],
                          body=response.content)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                page.route("**/*", respond)
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto("http://autoquill.invalid/")
                page.click('.v7-nav-item[data-nav="studio"]')
                page.click('.relay-qitem[data-id="a"]')
                editor = page.locator("#relayStoryInput")
                editor.fill("手动修改")
                page.click('.relay-qitem[data-id="b"]')
                self.assertEqual(editor.input_value(), "乙")
                page.click('.relay-qitem[data-id="a"]')
                self.assertEqual(editor.input_value(), "手动修改")
                self.assertTrue(page.locator("#btnRelaySaveDraft").is_disabled())
                page.click('.v7-subtab[data-sub="drafts"]')
                page.fill("#draftQ", "<旧灯>")
                page.select_option("#draftSort", "chars")
                page.click("#btnDraftsApply")
                page.wait_for_selector("#draftFilterbar [data-key=q]")
                self.assertEqual(drafts[-1]["q"], ["<旧灯>"])
                self.assertEqual(drafts[-1]["sort"], ["chars"])
                self.assertIn("<旧灯>", page.inner_text("#draftFilterbar"))
                page.click("#draftClearAll")
                page.wait_for_selector("#draftFilterbar", state="hidden")
                self.assertEqual(drafts[-1]["q"], [""])
                self.assertEqual(drafts[-1]["sort"], ["updated"])
                page.click('.v7-subtab[data-sub="relay"]')
                self.assertEqual(editor.input_value(), "手动修改")
                page.click("#btnRelayClearStory")
                self.assertEqual(editor.input_value(), "")
                self.assertTrue(page.locator("#btnRelaySaveDraft").is_disabled())
                self.assertEqual(errors, [])
                self.assertEqual(writes, [])
            finally:
                browser.close()


@unittest.skipUnless(os.environ.get("AQ_UI_TESTS") == "1", "opt-in Edge UI test")
class FrontendSafetyTest(unittest.TestCase):
    """真实点击，仅拦截本地前端请求。所有写入都由测试提供响应。"""

    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(channel="msedge", headless=True)
        cls.addClassCleanup(cls.browser.close)
        cls.client = TestClient(app)
        cls.addClassCleanup(cls.client.close)

    def setUp(self):
        self.errors, self.writes = [], []
        self.replies = {
            "/api/status": {"state": "idle"},
            "/api/setup/status": {"setup_needed": False, "edge_ok": True, "zhihu_logged_in": True},
            "/api/automation": {"summary": {}, "schedule": [], "plan": {"schedule_mode": "independent"}},
            "/api/stories": {"stories": []},
            "/api/profile-sources": {"authors": []},
        }
        self.page = self.browser.new_page(viewport={"width": 1440, "height": 900})
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(5000)
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route("**/*", self.respond)

    def respond(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = url.path
        if url.hostname != "autoquill.invalid":
            self.errors.append("external " + request.url)
            return route.abort()
        if request.method != "GET":
            self.writes.append((path, request.post_data_json))
            if path not in self.replies:
                self.errors.append("unexpected " + path)
                return route.abort()
        if path.startswith("/api/"):
            reply = self.replies.get(path, {})
            if callable(reply):
                return reply(route)
            return route.fulfill(json=reply)
        response = self.client.get(path)
        route.fulfill(status=response.status_code, content_type=response.headers["content-type"],
                      body=response.content)

    def open(self):
        self.page.goto("http://autoquill.invalid/")

    def wait_text(self, selector, text):
        self.page.wait_for_function("([s,t]) => document.querySelector(s)?.textContent.includes(t)",
                                    arg=[selector, text])

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def test_account_check_keeps_reply_result_and_reopening_refreshes_without_sending(self):
        self.replies["/api/web-drivers"] = {
            "current": "Yuanbao", "drivers": [{"name": "Yuanbao", "label": "元宝"}]}
        self.replies["/api/mode"] = {"mode": "random", "strategy": "random"}
        self.replies["/api/config"] = {"STORY_GENERATE_MAX_ATTEMPTS": 3}
        account = {"provider": "Yuanbao", "status": "ready", "checked_at": 1800000000}
        self.replies["/api/setup/status"]["web_accounts"] = [account]
        api = "/api/setup/web-account-check"
        self.replies[api] = account
        self.open()
        page = self.page
        page.click("#btnSetup")
        card = '#webDriverAccounts [data-driver="Yuanbao"]'
        self.wait_text(card, "已登录，未测试回复")
        self.assertEqual(page.input_value("#tun_STORY_GENERATE_MAX_ATTEMPTS"), "3")
        self.assertEqual(self.writes, [])
        account.update(last_reply="思考后无正文", last_reply_at=1800000001)
        page.click(card + " [data-check]")
        self.wait_text(card, "思考后无正文")
        page.click("#settingsClose")
        account.update(last_reply="已收到回复", last_reply_at=1800000100)
        page.click("#btnSetup")
        self.wait_text(card, "已收到回复")
        self.assertEqual(self.writes, [(api, {"name": "Yuanbao"})])

    def test_changing_ids_reset_both_confirmations_and_failed_requests(self):
        page = self.page
        api = "/api/dashboard/delete-zhihu"
        self.replies["/api/dashboard/poor"] = {
            "rows": [{"aid": "a"}, {"aid": "b"}, {"aid": "b"}], "count": 3, "all_total": 3,
        }
        self.replies[api] = lambda route: route.fulfill(status=409, json={"detail": "请先登录"})
        self.replies["/api/dashboard/prune"] = lambda route: route.fulfill(status=500, body="Internal Error")
        self.open()
        page.click('.v7-nav-item[data-nav="datacenter"]')
        page.click("#btnDashClean")
        page.click("#clFilterBtn")
        items = page.locator("#clList .cl-check")
        items.nth(0).check()
        page.click("#clDeleteZhihuBtn")
        items.nth(0).uncheck()
        items.nth(1).check()
        page.click("#clDeleteZhihuBtn")
        self.wait_text("#clDeleteZhihuBtn", "再点一次确认删除 1 篇")
        self.assertEqual(self.writes, [])
        page.click("#clFilterBtn")
        items.nth(1).check()
        items.nth(2).check()
        page.click("#clDeleteZhihuBtn")
        self.assertEqual(self.writes, [])
        page.click("#clDeleteZhihuBtn")
        self.wait_text("#clStatus", "请先登录")
        self.assertEqual(self.writes, [(api, {"aids": ["b"]})])
        page.click("#clDeleteZhihuBtn")
        page.click("#clPruneBtn")
        self.assertEqual(len(self.writes), 1)
        page.click("#clPruneBtn")
        self.wait_text("#clStatus", "HTTP 500")
        self.assertTrue(page.is_visible("#dashClearMask"))
        self.assertTrue(page.is_enabled("#clPruneBtn"))
        self.assertEqual(self.writes[-1], ("/api/dashboard/prune", {"aids": ["b"]}))

    def test_hidden_drafts_are_counted_and_cancelling_never_posts(self):
        page = self.page
        api = "/api/drafts/delete"
        self.replies["/api/drafts"] = lambda route: route.fulfill(json={
            "rows": [{"qid": "b" if parse_qs(urlsplit(route.request.url).query).get("q") else "a"}],
        })
        self.replies[api] = lambda route: route.fulfill(status=409, json={"detail": "已有任务"})
        notices = []

        def confirm(dialog):
            notices.append(dialog.message)
            if len(notices) == 1:
                dialog.dismiss()
            else:
                dialog.accept()

        page.on("dialog", confirm)
        self.open()
        page.click('.v7-nav-item[data-nav="studio"]')
        page.click('.v7-subtab[data-sub="drafts"]')
        page.check('#draftList .cb[data-qid="a"]')
        page.fill("#draftQ", "新筛选")
        page.click("#btnDraftsApply")
        page.check('#draftList .cb[data-qid="b"]')
        page.click("#btnDraftsDelete")
        self.assertIn("2 个草稿", notices[0])
        self.assertIn("1 个不在当前筛选结果中", notices[0])
        self.assertEqual(self.writes, [])
        page.click("#btnDraftsDelete")
        self.wait_text("#draftStatus", "已有任务")
        self.assertTrue(page.is_enabled("#btnDraftsDelete"))
        self.assertEqual(self.writes, [(api, {"qids": ["a", "b"]})])

    def test_stop_and_login_failures_restore_controls_and_keep_messages(self):
        page = self.page
        page.add_init_script("""
            window.EventSource = class extends EventTarget {
              constructor() { super(); window.stream = this; }
              close() {}
            };
        """)
        self.replies["/api/status"] = {"state": "running"}
        self.replies["/api/stop"] = lambda route: route.fulfill(status=409, json={"detail": "停止被拒绝"})
        self.replies["/api/setup/zhihu-login"] = lambda route: route.fulfill(
            status=409, json={"detail": "浏览器忙"})
        self.open()
        page.click('.v7-nav-item[data-nav="studio"]')
        page.click('.v7-subtab[data-sub="workspace"]')
        page.click("#btnStop")
        self.wait_text("#logBox", "停止被拒绝")
        page.locator("#v7ToastHost .err").filter(has_text="停止被拒绝").wait_for()
        self.assertTrue(page.is_enabled("#btnStop"))
        self.replies["/api/stop"] = {"ok": True, "message": "已发出停止请求"}
        page.click("#btnStop")
        self.wait_text("#logBox", "已发出停止请求")
        self.replies["/api/status"] = {"state": "stopped"}
        page.evaluate("""() => {
          stream.dispatchEvent(new Event('error'));
          stream.dispatchEvent(new MessageEvent('state', {data:'{"state":"stopped"}'}));
          stream.dispatchEvent(new MessageEvent('progress', {data:'{"chars":10}'}));
        }""")
        self.assertFalse(page.is_visible("#progressWrap"))
        self.assertFalse(page.is_enabled("#btnStop"))
        self.assertTrue(page.is_enabled("#btnRun"))
        self.replies["/api/run"] = lambda route: route.fulfill(status=409, json={"detail": "有任务正在执行"})
        page.click("#btnRun")
        page.locator("#v7ToastHost .err").filter(has_text="有任务正在执行").wait_for()
        self.wait_text("#logBox", "有任务正在执行")
        self.assertTrue(page.is_enabled("#btnRun"))
        page.click("#btnSetup")
        page.click('button[data-stab="zhihu"]')
        page.click("#btnZhihuRelogin")
        self.wait_text("#zhihuLoginState", "浏览器忙")
        self.assertTrue(page.is_enabled("#btnZhihuRelogin"))
        self.assertEqual([path for path, _ in self.writes],
                         ["/api/stop", "/api/stop", "/api/run", "/api/setup/zhihu-login"])

    def test_failed_setup_probe_does_not_break_task_error_guide(self):
        self.replies["/api/status"] = {"state": "error", "guide_needed": "api_key"}
        self.replies["/api/setup/status"] = lambda route: route.fulfill(status=503)
        self.open()
        self.page.wait_for_selector("#setupMask.show")
        self.wait_text("#stStatus", "API 模式需要先配置 API Key")
        self.assertEqual(self.writes, [])

    def test_random_lanes_new_edits_survive_slow_save(self):
        page = self.page
        held = []
        status = self.replies["/api/automation"]
        status["plan"]["tasks"] = {
            "full_chain": {"enabled": True, "daily_cap": 4, "time_mode": "offpeak"},
            "publish_drafts": {"enabled": True, "daily_min": 1, "daily_cap": 3, "time_mode": "peak"},
        }

        def save(route):
            if len(self.writes) == 1:
                held.append(route)
                return
            status["plan"] = route.request.post_data_json["plan"]
            route.fulfill(json={"ok": True, "status": status})

        self.replies["/api/automation/plan"] = save
        self.open()
        page.click("#btnAutoConfig")
        lane = page.locator('.writeLane[data-type="full_chain"]')
        lane.locator('[data-role="numberMode"]').select_option("range")
        self.wait_text("#autoSaveState", "保存中")
        page.wait_for_timeout(80)
        self.assertEqual(len(held), 1)
        lane.locator('[data-role="low"]').fill("2")
        lane.locator('[data-role="timeMode"]').select_option("random")
        publish = page.locator('.writeLane[data-type="publish_drafts"]')
        publish.locator('[data-role="timeMode"]').select_option("custom")
        publish.locator('[data-role="start"]').fill("12:00")
        publish.locator('[data-role="end"]').fill("14:00")
        page.fill("#autoStockLimit", "11")
        page.wait_for_timeout(600)
        self.assertEqual(len(self.writes), 1)
        held[0].fulfill(json={"ok": True, "status": status})
        self.wait_text("#autoSaveState", "已保存")
        self.assertEqual(len(self.writes), 2)
        data = self.writes[-1][1]["plan"]
        self.assertEqual((data["schedule_mode"], data["pair_write_publish"], data["stock_limit"]),
                         ("independent", False, 11))
        create, publish = (data["tasks"][key] for key in ("full_chain", "publish_drafts"))
        self.assertEqual((create["daily_min"], create["daily_cap"], create["time_mode"]), (2, 4, "random"))
        self.assertEqual((publish["daily_min"], publish["daily_cap"], publish["time_mode"]), (1, 3, "custom"))
        self.assertEqual(publish["windows"], [{"start": "12:00", "end": "14:00"}])
