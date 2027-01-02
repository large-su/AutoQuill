"""启动、分轮和旧用户目录。所有外部操作为本地替身。"""

from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import config
from core import paths
from tests import isolated_data_dir
from core.llm_route import current_route, is_route_frozen
from core.task_context import WebInteractionError
from core.writing_choice import current_strategy
import main


class StartupTest(unittest.TestCase):
    def test_updater_does_not_boot_service_or_read_user_settings(self):
        with patch.object(main, "_prepare") as prepare, \
                patch("core.updater.run_apply_script", return_value=7) as update, \
                self.assertRaises(SystemExit) as stop:
            main.main(["--apply-update", "--service"])
        self.assertEqual(stop.exception.code, 7)
        update.assert_called_once_with(["--apply-update", "--service"])
        prepare.assert_not_called()

    def test_service_and_web_share_one_bootstrap(self):
        with patch.object(main, "_prepare") as prepare, patch("webui.server.run") as run, \
                patch.object(config, "set_runtime_browser_headless") as hidden:
            main.main(["--service"])
            main.main(["--web", "--headless"])
            self.assertEqual((prepare.call_count, run.call_count), (2, 2))
            hidden.assert_called_once_with(True, persist=False)

    def test_source_data_override_never_migrates_publisher_data(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, "DATA_ROOT", tmp), \
                isolated_data_dir(tmp), \
                patch.object(paths, "migrate_legacy_data", side_effect=AssertionError), \
                patch("logging.getLogger") as logger:
            logger.return_value.handlers = [object()]
            main._prepare()
            self.assertEqual(Path(tmp, "config", "llm_providers.json").read_bytes(),
                             Path(paths.program("config", "llm_providers.example.json")).read_bytes())
            self.assertFalse(Path(tmp, "data").exists())

    def test_unconfigured_random_channel_cannot_start_a_paid_run(self):
        with patch.object(main, "_prepare"), patch.object(main, "_create") as create, \
                patch.multiple(config, LLM_API_KEY="sk-your-key", RANDOM_WRITING_CHANNEL=True), \
                patch("builtins.print"):
            main.main(["-s"])
            create.assert_not_called()


class CliWorkflowTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        enter(patch("builtins.print"))
        enter(patch("builtins.input", return_value=""))
        enter(patch.object(config, "random_delay"))
        enter(patch.multiple(config, RANDOM_WRITING_CHANNEL=True, WRITING_STRATEGY="random",
                             LLM_MODE="web", LLM_API_KEY="test"))
        self.recorder = enter(patch("core.route_metrics.record_route"))
        self.draw = enter(patch("core.writing_choice.draw", side_effect=[("v720", "api"), ("v710", "web")]))
        self.workflow = enter(patch("workflows.zhihu.ZhihuWorkflow")).return_value
        self.release = enter(patch("web_drivers.release_owned_browser"))
        self.tracker = enter(patch("llm_token_tracker.tracker"))
        self.seen = []

    def observe(self):
        self.assertTrue(is_route_frozen())
        self.seen.append((current_strategy(), current_route()))
        return True

    def test_single_random_draw_once_per_story_and_reset_after_run(self):
        with patch.object(main, "_ask_int", return_value=2):
            self.workflow.run_single.side_effect = self.observe
            main._create(True, config)
        self.assertEqual(self.draw.call_args_list, [call("random", "random")] * 2)
        self.assertEqual(self.seen, [("v720", "api"), ("v710", "web")])
        self.assertFalse(is_route_frozen())
        self.release.assert_called_with(web=True)
        self.tracker.save.assert_called_once_with(run_type="single")

    def test_mixed_batch_shares_per_article_scope_with_console(self):
        def run(count, publish_count):
            for _ in range(count):
                with self.workflow._mixed_story_scope():
                    self.observe()
            return publish_count

        self.workflow.run_batch.side_effect = run
        with patch.object(main, "ask_batch_params", return_value=(2, 1, [
                {"round": 1, "pub_count": 1, "gen_count": 2}])):
            main._create(False, config)
        self.assertEqual(self.seen, [("v720", "api"), ("v710", "web")])
        self.assertFalse(is_route_frozen())
        self.tracker.save.assert_called_once_with(run_type="batch")

    def test_fixed_web_run_cannot_fall_back_to_api(self):
        with patch.multiple(config, RANDOM_WRITING_CHANNEL=False, WRITING_STRATEGY="v730"):
            self.workflow.run_single.side_effect = self.observe
            main._create(True, config)
        self.assertEqual(self.seen, [("v730", "web")])
        self.draw.assert_not_called()
        self.tracker.save.assert_not_called()

    def test_ordinary_failures_are_bounded_and_site_errors_stop_immediately(self):
        workflow = Mock()
        workflow.run_single.return_value = False
        with patch.object(config.story, "MAX_TOTAL_ATTEMPTS", 20):
            self.assertEqual(main._run_single(workflow, 5, ExitStack, config), 0)
            self.assertEqual(workflow.run_single.call_count, 5)
            workflow.run_single.side_effect = WebInteractionError("需要确认")
            self.assertEqual(main._run_single(workflow, 5, ExitStack, config), 0)
            self.assertEqual(workflow.run_single.call_count, 6)

    def test_round_boundaries_and_manual_generation_count(self):
        with patch.multiple(config.story, BATCH_MAX_PUBLISH_PER_ROUND=30, BATCH_ROUND_SPLIT_ENABLE=True,
                            BATCH_GENERATE_MIN_EXTRA=2, BATCH_GENERATE_REDUNDANCY_RATIO=0.2):
            for total in range(1, 150):
                rounds = main._batch_plan(total, config.story)
                sizes = [row["pub_count"] for row in rounds]
                self.assertEqual(sum(sizes), total)
                self.assertLessEqual(max(sizes), 30)
                self.assertLessEqual(max(sizes) - min(sizes), 1)
                self.assertTrue(all(row["gen_count"] >= row["pub_count"] + 2 for row in rounds))
        with patch.object(config.story, "BATCH_AUTO_GENERATE_COUNT", False), \
                patch("builtins.input", side_effect=["bad", "-1", "3", "5"]):
            self.assertEqual(main.ask_batch_params(), (3, 5, [{"round": 1, "gen_count": 3, "pub_count": 5}]))
