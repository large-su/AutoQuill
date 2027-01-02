"""保护业务边界、工作台兼容入口和跨线程任务状态。"""

import ast
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from core import run_log
from webui import api_runs, log_capture, run_manager, server
from workflows import browser_tasks, runner


class RuntimeBoundaryTest(unittest.TestCase):
    def test_business_layers_are_independent_of_ui_and_scheduling(self):
        root = Path(__file__).resolve().parents[1]
        violations = []
        layers = ("core", "config", "applications", "web_drivers", "workflows", "automation")
        for layer in layers:
            forbidden = {"webui", "fastapi", "starlette"}
            if layer == "core":
                forbidden.add("applications")
            if layer != "automation":
                forbidden.add("automation")
                if layer != "workflows":
                    forbidden.add("workflows")
            for path in (root / layer).rglob("*.py"):
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                    if isinstance(node, ast.ImportFrom) and not node.level:
                        modules = [node.module]
                    elif isinstance(node, ast.Import):
                        modules = [a.name for a in node.names]
                    else:
                        continue
                    for module in modules:
                        if module.split(".")[0] in forbidden:
                            violations.append((str(path.relative_to(root)), node.lineno, module))
        self.assertEqual(violations, [])

    def test_legacy_imports_share_state_and_code(self):
        from webui import browser_tasks as old_tasks, drafts, published, site_progress, zhihu_analytics
        from workflows.creator import drafts as new_drafts, published as new_published
        from workflows.creator import site_progress as new_progress, zhihu_analytics as new_analytics

        self.assertIs(log_capture.subscribe, run_log.subscribe)
        for old, current in (
            (run_manager, runner), (old_tasks, browser_tasks),
            (drafts, new_drafts), (published, new_published),
            (site_progress, new_progress), (zhihu_analytics, new_analytics),
        ):
            for name in old.__all__:
                self.assertIs(getattr(old, name), getattr(current, name), name)
        self.assertIs(api_runs.runner, runner.runner)
        self.assertIs(server.runner, runner.runner)

    def test_progress_is_bound_to_the_reporting_run(self):
        first, second = runner.TaskRunner(), runner.TaskRunner()
        first.report_progress("选题", 10)
        second.report_progress("整稿检查", 80)
        self.assertEqual(first.status()["progress"], {"text": "选题", "pct": 10})
        self.assertEqual(second.status()["progress"], {"text": "整稿检查", "pct": 80})

    def test_admission_and_thread_failures_reach_the_http_caller(self):
        local = runner.TaskRunner()
        with TestClient(server.app) as client, patch.object(api_runs, "runner", local), \
                patch("web_drivers.browser_pool.profile_in_use", return_value=False):
            with patch.object(browser_tasks, "busy_message", return_value="正在同步草稿"):
                response = client.post("/api/run", json={"mode": "select"})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json(), {"detail": "正在同步草稿"})
                self.assertEqual(local.state, "idle")
            factory = Mock()
            factory.return_value.start.side_effect = RuntimeError("out of resources")
            threads = SimpleNamespace(Thread=factory, Event=threading.Event)
            with patch.object(browser_tasks, "busy_message", return_value=""), \
                    patch.object(runner, "threading", threads):
                response = client.post("/api/run", json={"mode": "select"})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"detail": "无法启动后台任务，请稍后重试"})
                status = client.get("/api/status").json()
                self.assertEqual(status["state"], "error")
                self.assertFalse(status["worker_alive"])
