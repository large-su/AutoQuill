"""Relay API contract tests. Browser work is mocked at the API boundary."""

import threading
import subprocess
import sys
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from webui import relay_api, server
from webui.browser_tasks import _RELAY_PREPARE, _RELAY_SAVE


def _card(task_id="rel_1", status="prepared", revision=1):
    return {"id": task_id, "status": status, "title": "题目", "revision": revision,
            "reference_answer": "reference", "saved_at": ""}


class RelayApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(server.app)

    def setUp(self):
        for state in (_RELAY_PREPARE, _RELAY_SAVE):
            restore = mock.patch.dict(state)
            restore.start()
            self.addCleanup(restore.stop)
            state.update(status="idle", progress="", count=0, target=0, error="",
                         task_id="", conflict=False, need_login=False)

    def test_list_shape_and_reference_is_not_polled(self):
        with mock.patch.object(relay_api.relay, "list_relay_tasks", return_value=[_card()]):
            r = self.client.get("/api/relay/tasks")
        self.assertEqual(r.status_code, 200)
        payload = r.json()
        self.assertEqual(payload["summary"], {"total": 1, "pending": 1, "saved": 0, "discarded": 0})
        self.assertEqual(payload["tasks"][0]["reference_answer"], "")
        self.assertIn("prepare_job", payload)
        self.assertIn("drafts_snapshot_stale", payload)

    def test_prepare_validates_and_starts_worker(self):
        with mock.patch.object(relay_api, "try_acquire_browser_task", return_value=(True, "")), \
                mock.patch.object(relay_api.threading, "Thread") as thread:
            r = self.client.post("/api/relay/prepare", json={"count": 2})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["started"])
        self.assertEqual(r.json()["target"], 2)
        thread.return_value.start.assert_called_once()
        for invalid in (4, True, "2", 1.25, None):
            self.assertEqual(self.client.post("/api/relay/prepare", json={"count": invalid}).status_code, 400)

    def test_save_does_not_coerce_strings_or_booleans_to_force_or_revision(self):
        for payload in ({"force": "true"}, {"revision": True}, {"revision": 0}):
            r = self.client.post("/api/relay/tasks/rel_1/save-draft", json=payload)
            self.assertEqual(r.status_code, 400)

    def test_prepare_busy_is_conflict(self):
        with mock.patch.object(relay_api, "try_acquire_browser_task", return_value=(False, "忙")):
            r = self.client.post("/api/relay/prepare", json={"count": 1})
        self.assertEqual(r.status_code, 409)

    def test_check_maps_errors_and_returns_card(self):
        with mock.patch.object(relay_api.relay, "check_relay_story", return_value=_card(status="checked", revision=2)):
            r = self.client.post("/api/relay/tasks/rel_1/check", json={"story": "正文"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["task"]["revision"], 2)
        with mock.patch.object(relay_api.relay, "check_relay_story", side_effect=KeyError("x")):
            self.assertEqual(self.client.post("/api/relay/tasks/x/check", json={"story": "x"}).status_code, 404)
        with mock.patch.object(relay_api.relay, "check_relay_story", side_effect=ValueError("正文为空")):
            self.assertEqual(self.client.post("/api/relay/tasks/x/check", json={"story": ""}).status_code, 400)

    def test_relay_import_does_not_load_browser_or_workflow(self):
        program = """
import sys
import webui.relay_api
import automation.executor
from web_drivers import browser_pool
assert browser_pool._factory is None
for module in ('applications.zhihu_story.browser_adapter',
               'applications.zhihu_story.browser_write', 'workflows.zhihu'):
    assert module not in sys.modules, module
"""
        subprocess.run([sys.executable, "-c", program], check=True, timeout=30)

    def test_check_validates_and_passes_expected_revision(self):
        url = "/api/relay/tasks/rel_1/check"
        with mock.patch.object(relay_api.relay, "check_relay_story",
                               side_effect=relay_api.relay.RelayConflict("版本已变化")) as check:
            for invalid in (0, -1, True, "2", 1.5):
                self.assertEqual(self.client.post(url, json={"story": "旧稿", "revision": invalid}).status_code, 400)
            check.assert_not_called()
            self.assertEqual(self.client.post(url, json={"story": "旧稿", "revision": 2}).status_code, 409)
            check.assert_called_once_with("rel_1", "旧稿", expected_revision=2)

    def test_save_preflight_handles_idempotent_and_background(self):
        saved = _card(status="saved")
        with mock.patch.object(relay_api.relay, "validate_relay_save", return_value=saved):
            r = self.client.post("/api/relay/tasks/rel_1/save-draft", json={})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["already_saved"])
        checked = _card(status="checked", revision=4)
        with mock.patch.object(relay_api.relay, "validate_relay_save", return_value=checked) as validate, \
                mock.patch.object(relay_api, "try_acquire_browser_task", return_value=(True, "")), \
                mock.patch.object(relay_api.threading, "Thread") as thread:
            r = self.client.post("/api/relay/tasks/rel_1/save-draft", json={"story": "新正文", "revision": 3})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["started"])
        validate.assert_called_once_with(
            "rel_1", raw_story="新正文", force=False, expected_revision=3)
        thread.return_value.start.assert_called_once()

    def test_save_conflict_and_discard_delete(self):
        conflict = relay_api.relay.RelayConflict("版本已变化")
        with mock.patch.object(relay_api.relay, "validate_relay_save", side_effect=conflict):
            self.assertEqual(self.client.post("/api/relay/tasks/x/save-draft", json={}).status_code, 409)
        with mock.patch.object(relay_api.relay, "discard_relay_task", return_value=_card(status="discarded")):
            self.assertEqual(self.client.post("/api/relay/tasks/x/discard").status_code, 200)
        with mock.patch.object(relay_api.relay, "delete_relay_task") as delete:
            self.assertEqual(self.client.delete("/api/relay/tasks/x").status_code, 200)
        delete.assert_called_once_with("x")

    def test_save_quality_hold_returns_latest_card_and_force_hint(self):
        quality = relay_api.relay.RelayQualityError("需要补足结构")
        current = _card(status="checked", revision=5)
        with mock.patch.object(relay_api.relay, "validate_relay_save", side_effect=quality), \
                mock.patch.object(relay_api.relay, "get_relay_task", return_value=current):
            r = self.client.post("/api/relay/tasks/rel_1/save-draft", json={"story": "正文"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"], "需要补足结构")
        self.assertTrue(r.json()["can_force_save"])
        self.assertEqual(r.json()["task"]["revision"], 5)

    def test_admission_serializes_competing_relay_operations(self):
        from webui.browser_tasks import release_browser_task, try_acquire_browser_task
        gate = threading.Barrier(2)
        result = []

        def acquire(state):
            gate.wait()
            result.append(try_acquire_browser_task(state, runner=None)[0])

        a = threading.Thread(target=acquire, args=(_RELAY_PREPARE,))
        b = threading.Thread(target=acquire, args=(_RELAY_SAVE,))
        a.start(); b.start(); a.join(); b.join()
        self.assertEqual(sorted(result), [False, True])
        release_browser_task(_RELAY_PREPARE)
        release_browser_task(_RELAY_SAVE)

    def test_relay_js_is_no_store(self):
        r = self.client.get("/relay.js")
        # Frontend is supplied in parallel and may be absent before its merge.
        self.assertIn(r.status_code, (200, 404))
        if r.status_code == 200:
            self.assertEqual(r.headers.get("cache-control"), "no-store")

    def test_task_runner_refuses_relay_browser_lease(self):
        from fastapi import HTTPException
        from webui.run_manager import TaskRunner, _RunSpec
        _RELAY_PREPARE["status"] = "running"
        runner = TaskRunner()
        with self.assertRaises(HTTPException) as ctx:
            runner.start(_RunSpec(mode="extract"))
        self.assertEqual(ctx.exception.status_code, 409)


    def test_worker_alive_or_profile_lease_blocks_admission(self):
        from webui.browser_tasks import try_acquire_browser_task
        runner = mock.Mock()
        for alive, leased in [(True, False), (False, True)]:
            runner.status.return_value = {"worker_alive": alive, "state": "done"}
            with mock.patch("web_drivers.browser_pool.profile_in_use", return_value=leased):
                ok, reason = try_acquire_browser_task(_RELAY_PREPARE, runner=runner)
            self.assertFalse(ok)
            self.assertTrue(reason)
            self.assertEqual(_RELAY_PREPARE["status"], "idle")

    def test_simultaneous_runner_and_relay_admit_exactly_one(self):
        from fastapi import HTTPException
        from webui.browser_tasks import try_acquire_browser_task
        from webui.run_manager import TaskRunner, _RunSpec
        runner = TaskRunner()
        start = threading.Barrier(2)
        release = threading.Event()
        results = []
        runner._run_task = lambda *args: release.wait(5)

        def start_runner():
            start.wait()
            try:
                runner.start(_RunSpec(mode="select"))
                results.append(True)
            except HTTPException as exc:
                results.append(exc.status_code != 409)

        def start_relay():
            start.wait()
            results.append(try_acquire_browser_task(_RELAY_SAVE, runner=runner)[0])

        threads = [threading.Thread(target=fn, daemon=True) for fn in (start_runner, start_relay)]
        with mock.patch("web_drivers.browser_pool.profile_in_use", return_value=False):
            try:
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(2)
                self.assertEqual(sorted(results), [False, True])
            finally:
                release.set()
                if runner._thread:
                    runner._thread.join(2)

    def test_worker_failure_releases_slot_and_shows_login_hint(self):
        from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
        with mock.patch.object(relay_api.threading, "Thread") as thread, \
                mock.patch.object(relay_api.relay, "prepare_relay_tasks",
                                  side_effect=ZhihuLoginRequired("需要登录")):
            thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
            response = self.client.post("/api/relay/prepare", json={"count": 1})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(_RELAY_PREPARE["need_login"])
        self.assertEqual(_RELAY_PREPARE["status"], "error")
        with mock.patch.object(relay_api.threading, "Thread") as thread:
            thread.return_value.start.side_effect = RuntimeError("thread")
            response = self.client.post("/api/relay/prepare", json={"count": 1})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(_RELAY_PREPARE["status"], "error")
        self.assertFalse(_RELAY_PREPARE["need_login"])

    def test_only_newer_relay_saves_mark_draft_snapshot_stale(self):
        tasks = [{"saved_at": "2026-12-26T10:01:00"}]
        for minute, stale in ((0, True), (2, False)):
            snapshot = {"generated_at": f"2026-12-26 10:0{minute}:00"}
            with mock.patch("webui.drafts.load", return_value=snapshot):
                self.assertEqual(relay_api._snapshot_is_stale(tasks), stale)
