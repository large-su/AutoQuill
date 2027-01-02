"""Writing settings, persistent rotation and isolated routes. No live credentials or sites."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import itertools
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
from config import story as settings
from core import llm_route, paths, writing_choice as choice
from webui import api_settings
from workflows import runner as run_manager
from workflows.zhihu import ZhihuWorkflow


class IsolatedWritingTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.enter = stack.enter_context
        self.root = Path(self.enter(tempfile.TemporaryDirectory()))
        self.state = self.root / "webui_model.json"
        self.enter(patch.object(paths, "DATA_ROOT", str(self.root)))
        self.enter(patch.multiple(config, _WEBUI_MODEL_FILE=str(self.state),
                                  LLM_MODE="web", WRITING_STRATEGY="v730",
                                  RANDOM_WRITING_CHANNEL=False))
        self.provider = self.enter(patch.object(config, "_load_provider_config",
                                                return_value={"apiKey": "test-key"}))


class WritingRotationTest(IsolatedWritingTest):
    def test_fixed_selection_never_uses_the_random_pool_or_persists(self):
        with patch.object(choice.random, "shuffle") as shuffle:
            for pair in itertools.product(choice.STRATEGIES, ("web", "api")):
                self.assertEqual(choice.draw(*pair), pair)
            shuffle.assert_not_called()
        self.assertFalse(list(self.root.rglob("*.json")))
        for invalid in (("v500", "api"), ("random", "other")):
            with self.assertRaises(ValueError):
                choice.draw(*invalid)

    def test_each_pair_is_used_once_per_cycle_and_partial_cycle_survives_restart(self):
        expected = set(itertools.product(choice.STRATEGIES, ("api", "web")))
        first = choice.draw("random", "random")
        data = Path(paths.data("data", "state", "writing_draws.json"))
        pool = json.loads(data.read_text(encoding="utf8"))["random/random"]
        self.assertEqual(set(map(tuple, pool)), expected - {first})
        with patch.object(choice.random, "shuffle", side_effect=AssertionError("提前重抽")):
            self.assertEqual([choice.draw("random", "random") for _ in pool],
                             list(map(tuple, reversed(pool))))
        self.assertEqual({choice.draw("random", "random") for _ in expected}, expected)

    def test_parallel_fixed_channel_and_independent_strategy_bags(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            actual = list(executor.map(lambda _: choice.draw("random", "api"), range(4)))
        self.assertCountEqual(actual, [(s, "api") for s in choice.STRATEGIES])
        self.assertCountEqual([choice.draw("v710", "random") for _ in range(2)],
                              [("v710", "api"), ("v710", "web")])
        data = Path(paths.data("data", "state", "writing_draws.json"))
        data.write_text('{"random/web":[["invalid", "api"]]}', encoding="utf8")
        self.assertEqual({choice.draw("random", "web") for _ in range(4)},
                         {(s, "web") for s in choice.STRATEGIES})

    def test_duplicate_choices_restart_just_one_cycle_and_invalid_json_is_preserved(self):
        data = Path(paths.data("data", "state", "writing_draws.json"))
        data.parent.mkdir(parents=True, exist_ok=True)
        data.write_text(json.dumps({"random/web": [["v701", "web"]] * 4, "custom": "kept"}), encoding="utf8")
        self.assertCountEqual([choice.draw("random", "web") for _ in range(4)],
                              [(name, "web") for name in choice.STRATEGIES])
        self.assertEqual(json.loads(data.read_text())["custom"], "kept")
        data.write_bytes(b'{"unfinished":')
        with self.assertLogs("core.writing_choice", level="WARNING"):
            picked, channel = choice.draw("random", "web")
        self.assertEqual(channel, "web")
        self.assertIn(picked, choice.STRATEGIES)
        self.assertEqual(data.read_bytes(), b'{"unfinished":')

    def test_scope_is_thread_local_and_released_after_exceptions(self):
        with self.assertRaises(RuntimeError), choice.strategy_scope("v720"):
            config.WRITING_STRATEGY = "v701"
            self.assertEqual(choice.current_strategy(), "v720")
            with ThreadPoolExecutor(max_workers=1) as executor:
                self.assertEqual(executor.submit(choice.current_strategy).result(), "v701")
            raise RuntimeError("interrupted")
        self.assertEqual(choice.current_strategy(), "v701")


class WritingSettingsTest(IsolatedWritingTest):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.include_router(api_settings.router)
        self.client = self.enter(TestClient(app))
        self.logged_in = self.enter(patch.object(api_settings, "_web_llm_logged_in_cached",
                                                 return_value=True))
        self.status = self.enter(patch.object(api_settings.runner, "status",
                                              return_value={"state": "idle", "worker_alive": False}))

    def test_routes_set_and_restore_selection_without_clobbering_other_fields(self):
        self.state.write_text('{"unrelated":17}', encoding="utf8")
        for strategy in (*choice.STRATEGIES, "random"):
            response = self.client.post("/api/writing-strategy", json={"strategy": strategy})
            self.assertEqual(response.json(), {"ok": True, "strategy": strategy})
        self.assertEqual(self.client.post("/api/mode", json={"mode": "api"}).status_code, 200)
        self.assertEqual(self.client.post("/api/mode", json={"mode": "random"}).status_code, 200)
        selected = self.client.get("/api/mode").json()
        self.assertEqual((selected["mode"], selected["strategy"]), ("random", "random"))
        self.assertCountEqual(selected["allowed"], ["web", "api", "random"])
        self.assertEqual(llm_route.current_route(), "api")
        saved = json.loads(self.state.read_text(encoding="utf8"))
        self.assertEqual((saved["unrelated"], saved["mode"]), (17, "api"))
        self.assertIs(saved["random_writing_channel"], True)
        self.assertEqual(saved["writing_strategy"], "random")
        config.set_runtime_mode("web", persist=False)
        config.set_writing_strategy("v730", persist=False)
        with patch.object(config, "set_runtime_model"):
            config._apply_webui_model_override()
        self.assertEqual(self.client.get("/api/mode").json(), selected)
        self.assertEqual(llm_route.current_route(), "api")
        self.assertTrue(self.client.post("/api/mode", json={"mode": "api"}).json()["ok"])
        self.assertFalse(config.RANDOM_WRITING_CHANNEL)
        self.assertFalse(json.loads(self.state.read_text(encoding="utf8"))["random_writing_channel"])

    def test_legacy_state_without_selection_and_invalid_values_keep_safe_defaults(self):
        self.state.write_text('{"mode":"api","writing_strategy":"obsolete"}', encoding="utf8")
        config._apply_webui_model_override()
        self.assertEqual((config.LLM_MODE, config.RANDOM_WRITING_CHANNEL, config.WRITING_STRATEGY),
                         ("api", False, "v730"))
        for endpoint, body in (("/api/mode", {"mode": "mixed"}),
                               ("/api/writing-strategy", {"strategy": "v500"})):
            self.assertEqual(self.client.post(endpoint, json=body).status_code, 400)
        self.status.return_value = {"state": "running", "worker_alive": True}
        for endpoint, body in (("/api/mode", {"mode": "random"}),
                               ("/api/writing-strategy", {"strategy": "v701"})):
            self.assertEqual(self.client.post(endpoint, json=body).status_code, 409)
        self.logged_in.assert_not_called()
        self.assertFalse(config.RANDOM_WRITING_CHANNEL)
        self.assertEqual(config.WRITING_STRATEGY, "v730")

    def test_random_channel_requires_both_routes_before_enabling(self):
        self.logged_in.return_value = False
        reply = self.client.post("/api/mode", json={"mode": "random"})
        self.assertEqual(reply.status_code, 400)
        self.assertEqual(reply.json()["detail"]["needs"], "deepseek_login")
        self.logged_in.return_value = True
        self.provider.return_value = {"apiKey": ""}
        reply = self.client.post("/api/mode", json={"mode": "random"})
        self.assertEqual(reply.status_code, 400)
        self.assertEqual(reply.json()["detail"]["needs"], "api_key")
        self.assertFalse(config.RANDOM_WRITING_CHANNEL)
        self.assertFalse(self.state.exists())


class ArticleRouteTest(IsolatedWritingTest):
    def setUp(self):
        super().setUp()
        config.WRITING_STRATEGY = "random"
        config.RANDOM_WRITING_CHANNEL = True
        self.runner = run_manager.TaskRunner()
        self.enter(patch.object(config, "LLM_API_KEY", "test-key"))
        self.enter(patch("workflows.browser_tasks.busy_message", return_value=""))
        self.enter(patch("web_drivers.browser_pool.profile_in_use", return_value=False))
        self.enter(patch("web_drivers.browser_pool.close_shared_browser"))
        self.reset = self.enter(patch("web_drivers.reset_driver"))
        self.login = self.enter(patch("web_drivers.web_llm_logged_in", return_value=True))
        self.enter(patch("web_drivers.get_driver", side_effect=AssertionError("unexpected web call")))
        self.enter(patch("llm_client.call_llm_non_streaming", side_effect=AssertionError("unexpected API call")))
        self.record = self.enter(patch("core.route_metrics.record_route"))
        self.enter(patch.object(run_manager, "time", wraps=time)).sleep.return_value = None
        self.enter(patch.object(self.runner, "_watchdog"))
        self.draw = self.enter(patch.object(choice, "draw"))
        self.draw.side_effect = [("v701", "web"), ("v730", "api"), ("v710", "web")]
        self.seen = []

    def run_task(self, mode, **kwargs):
        handle = self.runner.start(run_manager._RunSpec(mode=mode, **kwargs))
        self.runner._thread.join(8)
        self.assertFalse(self.runner._thread.is_alive())
        self.assertTrue(handle["finished"].is_set())
        self.assertIsNone(self.runner._article_scope)
        return self.runner.status(run=handle)

    def observe(self):
        route, strategy = llm_route.current_route(), choice.current_strategy()
        opposite = "api" if route == "web" else "web"
        with patch.object(config, "LLM_MODE", opposite), patch.object(config, "WRITING_STRATEGY", "v720"):
            self.assertTrue(llm_route.is_route_frozen())
            self.assertEqual((llm_route.current_route(), choice.current_strategy()), (route, strategy))
            with self.assertRaises(llm_route.RouteIsolationError), llm_route.route_scope(opposite):
                pass
        self.seen.append((strategy, route))
        return strategy, route

    def test_each_round_draws_once_and_keeps_that_choice_during_the_whole_article(self):
        with patch("workflows.zhihu.ZhihuWorkflow") as workflow:
            workflow.return_value.run_single.side_effect = lambda **_: bool(self.observe())
            result = self.run_task("single", rounds=3)
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(self.seen, [("v701", "web"), ("v730", "api"), ("v710", "web")])
        self.assertEqual(self.draw.call_count, 3)
        self.assertEqual(self.login.call_count, 2)
        self.assertEqual([c.args[0] for c in self.record.call_args_list], ["web", "api", "web"])
        self.assertFalse(llm_route.is_route_frozen())

    def test_generate_only_and_failed_preflight_never_switch_to_the_other_channel(self):
        self.draw.side_effect = [("v720", "api"), ("v710", "web")]
        with patch("workflows.zhihu.ZhihuWorkflow") as workflow:
            wf = workflow.return_value
            wf.extract_content.return_value = ("题目", "参考", {}, "url")
            wf.generate_story_studio.side_effect = lambda *_: (str(self.observe()), True)
            result = self.run_task("generate")
            self.assertEqual(result["state"], "done", result)
            self.login.assert_not_called()
            self.reset.assert_not_called()
            self.login.return_value = False
            result = self.run_task("generate")
            self.assertEqual((result["state"], result["guide_needed"]), ("error", "deepseek_login"))
            wf.generate_story_studio.assert_called_once()
            wf.generate_story_with_retry.assert_not_called()
        self.assertEqual(self.seen, [("v720", "api")])
        self.assertEqual(self.draw.call_count, 2)

    def test_stock_pause_does_not_take_a_pair_from_the_rotation(self):
        with patch.object(self.runner, "_inventory_skip", return_value="库存已满"), \
                patch.object(self.runner, "_dispatch") as dispatch:
            result = self.run_task("single", stock_limit=4)
        self.assertEqual(result["context"]["skipped"], "库存已满")
        self.draw.assert_not_called()
        self.login.assert_not_called()
        dispatch.assert_not_called()

    def test_random_empty_web_stall_reuses_material_once_under_a_fresh_api_route(self):
        from core import story_studio as studio
        from core.task_context import WebReplyStalled
        from tests.test_v800_api_studio_v8 import GOOD_STORY, v8_gate
        wf = ZhihuWorkflow(interactive=False)
        self.draw.side_effect = [("v730", "web")]
        self.enter(patch("workflows.zhihu.ZhihuWorkflow", return_value=wf))
        select = self.enter(patch.object(wf, "_classic_material", return_value=("题目", "答复", {}, "url")))
        checkin = self.enter(patch.object(wf, "maybe_checkin_interact"))
        self.enter(patch.object(wf, "_record_diversity"))
        self.enter(patch.object(wf, "_record_feedback"))
        saved = {}

        def save_story(_story):
            saved.update(wf.last_studio_meta)
            return "稿件.md"

        save = self.enter(patch.object(wf, "save_story_file", side_effect=save_story))
        publish = self.enter(patch.object(wf, "publish", return_value=True))
        self.enter(patch.object(settings, "STORY_GENERATE_MAX_ATTEMPTS", 2))
        self.enter(patch.object(studio, "references_for", return_value=[]))
        self.enter(patch.object(studio, "local_prompt_context", return_value={}))
        self.enter(patch.object(studio, "_resolve_atomic_provider_pair", return_value=(None, None)))

        def web(*args):
            self.observe()
            raise WebReplyStalled("思考停滞，正文为零")

        def api(stage, prompt, **kwargs):
            if stage == "review":
                return v8_gate()
            self.observe()
            return GOOD_STORY

        self.enter(patch.object(studio._StudioCalls, "_web", side_effect=web))
        self.enter(patch.object(studio._StudioCalls, "_api", side_effect=api))
        result = self.run_task("single")
        self.assertEqual(result["state"], "done", result["message"])
        self.assertEqual(self.seen, [("v730", "web"), ("v730", "api")])
        self.assertEqual(self.draw.call_count, 1)
        self.assertEqual(saved["channel"], "api")
        self.assertEqual(saved["attempts"], 2)
        self.assertEqual([c.args[0] for c in self.record.call_args_list], ["web", "api"])
        select.assert_called_once()
        checkin.assert_called_once()
        save.assert_called_once()
        publish.assert_called_once_with(GOOD_STORY, "题目", "url", "稿件.md")

    def test_fixed_web_or_no_spare_attempt_never_falls_back(self):
        from core import story_studio as studio
        from core.task_context import WebReplyStalled
        wf = ZhihuWorkflow(interactive=False)
        self.draw.side_effect = [("v730", "web")]
        self.enter(patch("workflows.zhihu.ZhihuWorkflow", return_value=wf))
        self.enter(patch.object(wf, "_classic_material", return_value=("题目", "答复", {}, "url")))
        self.enter(patch.object(wf, "maybe_checkin_interact"))
        publish = self.enter(patch.object(wf, "publish"))
        self.enter(patch.object(studio, "references_for", return_value=[]))
        self.enter(patch.object(studio, "local_prompt_context", return_value={}))
        self.enter(patch.object(studio._StudioCalls, "_web", side_effect=WebReplyStalled("网页停滞")))
        api = self.enter(patch.object(studio._StudioCalls, "_api"))
        for mixed, limit in [(False, 3), (True, 1)]:
            with self.subTest(mixed=mixed), patch.multiple(
                    config, RANDOM_WRITING_CHANNEL=mixed, LLM_MODE="web", WRITING_STRATEGY="v730"
            ), patch.object(settings, "STORY_GENERATE_MAX_ATTEMPTS", limit):
                result = self.run_task("single")
                self.assertIn("网页停滞", result["message"])
                self.assertEqual(result["state"], "error")
                self.assertTrue(result["no_retry"])
        api.assert_not_called()
        publish.assert_not_called()

    def test_real_batch_orchestration_records_each_concrete_pair(self):
        wf = ZhihuWorkflow()
        materials = [{"title": f"题{i}", "answer": "参考", "url": f"https://www.zhihu.com/question/{i}"}
                     for i in range(3)]
        self.enter(patch.multiple(settings, BATCH_QUALITY_FIRST=True, ENABLE_PARAGRAPH_ANALYSIS=False))
        self.enter(patch("workflows.zhihu.ZhihuWorkflow", return_value=wf))
        self.enter(patch.object(wf, "_collect_materials_single_style", return_value=materials))
        self.enter(patch.object(wf, "_browser", side_effect=AssertionError("unexpected browser")))
        self.enter(patch.object(wf, "_record_diversity"))
        self.enter(patch.object(wf, "save_story_file", return_value="稿件.md"))
        self.enter(patch("core.story_text.validate_story_format", return_value=(100, True, [])))
        self.enter(patch("core.feedback_loop.record_story_published"))
        self.enter(patch.object(config, "random_delay"))
        publish = self.enter(patch.object(wf, "publish", return_value=True))

        def generate(*_):
            strategy, route = self.observe()
            wf.last_studio_meta = {"strategy": strategy, "channel": route}
            return "测试正文", True

        wf.generate_story_studio = Mock(side_effect=generate)
        result = self.run_task("batch", gen_count=3, publish_count=3)
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(self.seen, [("v701", "web"), ("v730", "api"), ("v710", "web")])
        self.assertEqual([m["studio_meta"] for m in materials],
                         [{"strategy": s, "channel": r} for s, r in self.seen])
        self.assertEqual(self.draw.call_count, 3)
        self.assertEqual(publish.call_count, 3)


if __name__ == "__main__":
    unittest.main()
