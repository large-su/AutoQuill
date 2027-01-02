"""Public driver behavior shared by the seven offline adapters."""
import unittest
from unittest.mock import Mock, patch

from web_drivers import account_status as accounts, browser_pool as pool
from web_drivers.doubao import DoubaoDriver
from web_drivers.kimi import KimiDriver
from web_drivers.parallel import ParallelWebRunner, SlotState
from web_drivers.session_ui import detect_session_id
from web_drivers.site_options import ModelMenu


class DriverBoundaries(unittest.TestCase):
    def test_typed_error_stops_navigation_before_retry(self):
        for error in (pool.WebRateLimited, pool.WebVerificationRequired, pool.WorkflowCancelled):
            driver = KimiDriver({"url": "https://www.kimi.com/"})
            page = Mock()
            with self.subTest(error=error.__name__), \
                    patch.object(driver, "_page_instance", return_value=page), \
                    patch.object(driver, "_raise_if_logged_out", side_effect=error("stop")):
                with self.assertRaises(error):
                    driver.open_session()
                page.goto.assert_called_once_with(driver.config["url"], wait_until="domcontentloaded", timeout=20000)

    def test_preflight_in_task_context_requires_deepseek_token_and_closes_the_temp_tab(self):
        browser = Mock()
        page = browser.context.new_page.return_value
        page.url = "https://chat.deepseek.com/"
        page.evaluate.return_value = {"ready": True}
        with patch.dict(accounts._states), patch.object(pool, "get_browser", return_value=browser), \
                patch.object(pool, "create_browser") as launch, patch.object(accounts, "_record_visit") as record:
            self.assertTrue(accounts.logged_in_shared("DeepSeek"))
            self.assertIn("userToken", page.evaluate.call_args.args[0])
            record.assert_called_once_with("DeepSeek", False, "ready")
            page.close.assert_called_once()
            launch.assert_not_called()
            browser.save_storage_state.assert_not_called()

    def test_login_waits_for_user_then_saves_and_discovers_once(self):
        browser = Mock()
        page = browser.context.new_page.return_value
        with patch.dict(accounts._states), patch.object(accounts, "_record_visit") as record, \
                patch("web_drivers.capabilities.refresh_capabilities", return_value={"models": []}) as discover, \
                patch.object(accounts, "inspect_account", side_effect=[
                    {"status": "logged_out"}, {"status": "challenge"}, {"status": "ready"}]):
            result = accounts._inspect_in_context("Doubao", browser.context, login_browser=browser, discover=True)
            self.assertEqual(result["status"], "ready")
            self.assertEqual(page.wait_for_timeout.call_count, 2)
            browser.save_storage_state.assert_called_once()
            discover.assert_called_once_with("Doubao", page)
            page.close.assert_called_once()
            record.assert_called_once_with("Doubao", True, "ready")

    def test_one_doubao_poll_reads_one_consistent_sample(self):
        driver = DoubaoDriver({})
        state = {"text": "正文", "card": True, "generating": True}
        with patch.object(driver, "_msg_state", return_value=state) as sample:
            self.assertEqual(driver._generation_probe(), {
                "text": "正文", "card": True, "done": True, "generating": True, "thinking_chars": 0})
            sample.assert_called_once()

    def test_only_owned_site_urls_resolve_to_permanent_ids(self):
        ds, db = "https://chat.deepseek.com", "https://www.doubao.com"
        sid = "0123456789abcdef"
        cases = [
            ("DeepSeek", ds + "/a/chat/s/" + sid + "?id=ignored", sid),
            ("DeepSeek", ds + "/?id=legacy", "legacy"),
            ("DeepSeek", ds + ".example/a/chat/s/" + sid, None),
            ("DeepSeek", ds + "/?next=/a/chat/s/" + sid, None),
            ("Doubao", db + "/chat/local_" + sid + "?id=legacy", None),
            ("Doubao", db + "/?session_id=legacy", "legacy"),
            ("Doubao", db + "/chat/" + sid, sid),
        ]
        for name, url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(detect_session_id(name, url), expected)

    def test_failed_replacement_closes_only_the_unsuccessful_new_tab(self):
        previous, replacement = Mock(), Mock()
        replacement.new_chat.side_effect = RuntimeError("离线")
        slot = SlotState(0, previous, status=SlotState.DEAD)
        with patch("web_drivers.create_driver", return_value=replacement):
            ParallelWebRunner(num_slots=1)._replace_slot(slot)
        self.assertIs(slot.driver, previous)
        self.assertEqual(slot.status, SlotState.DEAD)
        previous.close_session.assert_not_called()
        replacement.close_session.assert_called_once()

    def test_menu_restores_original_on_cancellation_and_rejects_unconfirmed_change(self):
        menu = ModelMenu(Mock())
        menu.close = Mock()
        menu.models = Mock(return_value=[{"id": "original", "selected": True}, {"id": "other"}])
        menu.choose = Mock(side_effect=[pool.WorkflowCancelled("stop"), None])
        with self.assertRaises(pool.WorkflowCancelled):
            menu.discover()
        self.assertEqual(menu.choose.call_args.args[0]["id"], "original")
        menu.close.assert_called_once()
        menu.choose = Mock()
        menu.close.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "未确认"):
            menu.apply({"model": "other", "options": {}})
        menu.close.assert_called_once()
