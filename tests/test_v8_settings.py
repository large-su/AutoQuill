"""真实文件读写使用临时目录。所有服务商、线程失败和浏览器状态均为替身。"""

import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import config
from core import paths
from core.llm_route import route_scope
from webui import api_setup, browser_tasks as tasks, run_manager
from webui.server import app


class SavedSettingsTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, "DATA_ROOT", str(root)))
        self.providers = root / "providers.json"
        self.settings = root / "webui_model.json"
        fields = ("LLM_PROVIDER", "LLM_MODEL_ID", "LLM_PROVIDER_CONFIG", "LLM_API_KEY",
                  "LLM_API_MODEL", "LLM_API_BASE_URL", "LLM_API_MAX_TOKENS", "LLM_API_EXTRA_BODY",
                  "KB_LLM_API_KEY", "KB_LLM_MODEL", "KB_LLM_BASE_URL", "KB_LLM_EXTRA_BODY",
                  "KB_PROVIDER_CONFIG", "LLM_MODE", "RANDOM_WRITING_CHANNEL", "BROWSER_HEADLESS")
        self.enterContext(patch.multiple(config, **{key: getattr(config, key) for key in fields},
                                         _WEBUI_MODEL_FILE=str(self.settings), _PROVIDERS_FILE=str(self.providers),
                                         KB_PROVIDER="A", KB_MODEL_ID="review"))
        entries = [
            dict(name="A", apiKey="key-initial", models=[
                dict(id="draft", baseUrl="https://writer.invalid", maxOutputTokens=1234),
                dict(id="review", baseUrl="https://reviewer.invalid")], custom={"hand": 1}),
            dict(name="B", apiKey="test-key-other", models=[dict(id="second", baseUrl="https://b.invalid")]),
        ]
        self.providers.write_text(json.dumps(entries), encoding="utf-8-sig")
        config.set_runtime_model("A", "draft", persist=False)
        config._use_knowledge(config._load_provider_config("A", "review"))
        self.client = self.enterContext(TestClient(app))

    def test_rotating_key_changes_both_roles_only_for_next_request(self):
        import llm_client
        with route_scope("api", record=False):
            config.set_provider_key("A", "key-next")
            self.assertEqual(config.api_settings()[0], "key-initial")
            self.assertEqual(llm_client.resolve_kb_llm_config()[0], "key-initial")
        self.assertEqual(config.api_settings()[:3], ("key-next", "https://writer.invalid", "draft"))
        self.assertEqual(llm_client.resolve_kb_llm_config()[:3], ("key-next", "https://reviewer.invalid", "review"))
        self.assertEqual(config.api_profile().max_tokens, 1234)
        self.assertNotIn("key-next", self.client.get("/api/models").text)
        self.assertEqual(json.loads(self.providers.read_text(encoding="utf-8"))[0]["custom"], {"hand": 1})
        self.assertNotIn("key-next", self.settings.read_text(encoding="utf-8"))

    def test_provider_switch_uses_its_own_model_without_overwriting_other_keys(self):
        result = config.set_provider_key("B", "key-b")
        self.assertEqual(result["model_id"], "second")
        self.assertEqual(config.api_settings()[:3], ("key-b", "https://b.invalid", "second"))
        self.assertEqual(config.api_settings(knowledge=True)[0], "key-initial")
        config.set_runtime_model("A", "legacy-custom-id", persist=False)
        self.assertEqual(config.api_settings()[:3], ("key-initial", "https://writer.invalid", "legacy-custom-id"))

    def test_corrupt_settings_do_not_erase_hand_edits_or_change_the_live_mode(self):
        original = b'{"mode":"api", "custom":'
        self.settings.write_bytes(original)
        before = config.BROWSER_HEADLESS
        response = self.client.post("/api/browser", json={"headless": not before})
        self.assertEqual(response.status_code, 503)
        self.assertIn("未保存", response.json()["detail"])
        self.assertEqual(config.BROWSER_HEADLESS, before)
        self.assertEqual(self.settings.read_bytes(), original)

    def test_failed_second_write_keeps_selection_and_key_in_sync(self):
        original = json.loads(self.providers.read_text(encoding="utf-8-sig"))
        self.settings.write_bytes(b"[")
        with self.assertRaises(config.SettingsSaveError):
            config.set_provider_key("B", "key-b")
        self.assertEqual(json.loads(self.providers.read_text(encoding="utf-8")), original)
        self.assertEqual(config.api_settings()[0], "key-initial")
        self.assertEqual(config.api_settings(knowledge=True)[0], "key-initial")
        self.assertEqual(self.settings.read_bytes(), b"[")

    def test_broken_registry_is_never_replaced_or_exposed(self):
        for original in (b'{"apiKey":"test-private"', b'{"apiKey":"test-private"}', b'[23]'):
            self.providers.write_bytes(original)
            res = self.client.post("/api/setup/apikey", json={"provider": "A", "api_key": "test-second"})
            self.assertGreaterEqual(res.status_code, 400)
            self.assertNotIn("test-private", res.text)
            self.assertNotIn("test-second", res.text)
            self.assertEqual(self.providers.read_bytes(), original)
            self.assertEqual(self.client.get("/api/models").status_code, 500)


class BrowserAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("applications.zhihu_story.browser_adapter.EDGE_PATH", "fake-edge"))
        self.enterContext(patch("web_drivers.browser_pool.profile_in_use", return_value=False))
        self.enterContext(patch.multiple(api_setup, _login_thread=None, _login_error="",
                                         _login_kind="", _login_driver=""))
        self.runner = run_manager.TaskRunner()
        self.enterContext(patch.object(api_setup, "runner", self.runner))
        self.enterContext(patch.dict(tasks._LOGIN))
        self.enterContext(patch.dict(tasks._ACCOUNT_CHECK))

    def test_login_reserves_slot_before_opening_the_browser_and_releases_it_after_error(self):
        entered, finish = threading.Event(), threading.Event()

        def wait():
            entered.set()
            finish.wait(5)
            return False, "登录已取消"

        api_setup._start_login_thread("zhihu", wait, "测试登录")
        try:
            self.assertTrue(entered.wait(3))
            self.assertIn("登录引导", tasks.browser_busy())
            with self.assertRaises(run_manager.RunRejected) as caught:
                self.runner.start(run_manager._RunSpec(mode="single"))
            self.assertEqual(caught.exception.status_code, 409)
            result = api_setup.api_setup_web_account_check(api_setup._WebAccountSpec(name="Kimi"))
            self.assertEqual(result["status"], "busy")
        finally:
            finish.set()
            api_setup._login_thread.join(3)
        self.assertNotIn("登录引导", tasks.browser_busy())

    def test_browser_check_error_and_thread_start_failure_cannot_leave_a_busy_slot(self):
        with patch("applications.zhihu_story.browser_adapter.verify_zhihu_login", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                api_setup.api_setup_zhihu_check()
        with patch.object(threading.Thread, "start", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                api_setup._start_login_thread("zhihu", lambda: None, "测试登录")
            with self.assertRaises(run_manager.RunRejected) as failed:
                self.runner.start(run_manager._RunSpec(mode="single"))
            self.assertEqual(failed.exception.status_code, 503)
        self.assertFalse(tasks.runner_active(self.runner))
        self.assertFalse(tasks.browser_busy())
