"""Verify the four writing paths on each isolated route without real model calls."""
from contextlib import ExitStack
import unittest
from unittest.mock import patch

import config
from config import story as settings
from core import story_studio as studio
from core.llm_route import route_scope
from core.writing_choice import strategy_scope
from core.writing_strategies import m3_sample, references_for
from tests.test_v69_shortbeat_and_nonregression import _make_v69_clean_story
from tests.test_v720_manifold_m3 import v8_gate


TITLE = "有没有能把你甜哭的故事？"
PLAN = "入场时我错拿了小提琴，直到散场才发现写在琴盒里的地址。"
STORY = _make_v69_clean_story()
REFS = [
    {"source": "local_yanxuan", "source_key": "abc", "full_content": "旧作甲开场。" * 35},
    {"source": "local_yanxuan", "source_key": "xyz", "full_content": "旧作乙开场。" * 34},
]


class WritingStrategyTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        enter(patch.multiple(config, LLM_API_MODEL="deepseek-v4-flash",
                             LLM_API_BASE_URL="https://test.invalid", LLM_API_KEY="writer-key",
                             LLM_API_EXTRA_BODY={}))
        enter(patch.multiple(settings, STORY_API_EXEMPLAR_MODE="corpus_first",
                             STORY_STUDIO_MAX_WEB_SENDS=3, WEB_STORY_MAX_SENDS=3,
                             STORY_STUDIO_MAX_POLISH_ROUNDS=1, STORY_QUALITY_GATE_ENABLE=True,
                             STORY_QUALITY_V8_ENABLE=True))
        enter(patch.object(studio, "local_prompt_context", return_value={}))
        self.select = enter(patch("core.reference_corpus.select_story_references", return_value=REFS))
        self.record = enter(patch("core.reference_corpus.record_exemplar_used"))
        self.api = enter(patch("llm_client.call_llm_non_streaming"))
        self.aux = enter(patch("llm_client.resolve_kb_llm_config",
                               return_value=("review-key", "https://test.invalid", "reviewer", {})))
        self.web = enter(patch("web_drivers.get_driver"))
        self.writer = self.web.return_value
        self.writer.observed_model_selection = {"model": "元宝"}
        self.writer.provider_name = "Yuanbao"
        self.writer._can_reuse_session.return_value = True

    def run_case(self, strategy, route, replies, title=TITLE):
        self.api.reset_mock()
        self.writer.generate.reset_mock()
        self.select.reset_mock()
        self.record.reset_mock()
        self.api.side_effect = [(r, 0.1, None) for r in replies]
        self.writer.generate.side_effect = replies
        with strategy_scope(strategy), route_scope(route, record=False):
            result = studio.run_story_studio(title)
        meta = result["studio_meta"]
        self.assertEqual((meta["strategy"], meta["channel"]), (strategy, route))
        self.assertNotIn(PLAN, str(meta))
        return result

    def test_all_web_strategies_one_session_and_only_planners_need_an_extra_turn(self):
        for strategy, marker in (("v701", "【主编终选】"), ("v710", "【两案速比】"),
                                 ("v720", "【上轮作者回答】"), ("v730", "【阅读材料 2】")):
            with self.subTest(strategy=strategy):
                planned = strategy in ("v701", "v710")
                result = self.run_case(strategy, "web", [PLAN, STORY] if planned else [STORY])
                self.assertTrue(result["ok"], result["failure_reason"])
                calls = self.writer.generate.call_args_list
                self.assertEqual([c.kwargs["reuse_session"] for c in calls],
                                 [False, True] if planned else [False])
                self.assertIn(marker, calls[0].args[0])
                self.assertIn("只交付完整故事正文", calls[-1].args[0])
                self.assertEqual(result["studio_meta"]["reference_count"], 1 if strategy == "v720" else 2)
                self.assertEqual(self.record.call_count, 0 if planned else (1 if strategy == "v720" else 2))
                if planned:
                    self.select.assert_not_called()
                if strategy == "v720":
                    self.assertNotIn(REFS[1]["full_content"], calls[0].args[0])
        self.api.assert_not_called()
        self.aux.assert_not_called()

    def test_api_preserves_actual_plan_or_example_and_keeps_review_blind(self):
        for strategy in ("v701", "v710", "v720", "v730"):
            with self.subTest(strategy=strategy):
                planned = strategy in ("v701", "v710")
                replies = ([PLAN] if planned else []) + [STORY, v8_gate()]
                result = self.run_case(strategy, "api", replies)
                self.assertTrue(result["ok"], result["failure_reason"])
                self.assertEqual(self.api.call_count, len(replies))
                draft, review = self.api.call_args_list[-2:]
                messages = draft.kwargs["messages"]
                self.assertEqual(draft.kwargs["model"], "deepseek-v4-flash")
                self.assertEqual(review.kwargs["model"], "reviewer")
                self.assertNotIn("messages", review.kwargs)
                self.assertNotIn(PLAN, review.args[0])
                self.assertNotIn(REFS[0]["full_content"], review.args[0])
                self.assertIn(TITLE, messages[-1]["content"])
                if strategy == "v730":
                    self.assertEqual([m["role"] for m in messages], ["system", "user", "user", "user"])
                    self.assertIn(REFS[1]["full_content"], messages[2]["content"])
                else:
                    self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "user"])
                    self.assertEqual(messages[2]["content"], PLAN if planned else REFS[0]["full_content"])
        self.web.assert_not_called()

    def test_planner_respects_send_limits_and_broken_session(self):
        self.writer._can_reuse_session.return_value = False
        result = self.run_case("v701", "web", [PLAN, STORY])
        self.assertTrue(result["ok"])
        second = self.writer.generate.call_args_list[1]
        self.assertFalse(second.kwargs["reuse_session"])
        self.assertIn(PLAN, second.args[0])
        settings.STORY_STUDIO_MAX_WEB_SENDS = 1
        result = self.run_case("v710", "web", [STORY])
        self.assertTrue(result["ok"])
        self.assertEqual(result["studio_meta"]["execution_mode"], "web_plan_inline")
        self.assertIn("【两案速比】", self.writer.generate.call_args.args[0])
        self.writer.generate.assert_called_once()

    def test_empty_plan_does_not_publish_an_outline_or_silently_change_strategy(self):
        result = self.run_case("v710", "api", [""])
        self.assertFalse(result["ok"])
        self.assertIsNone(result["story"])
        self.assertEqual(result["disposition"], "GENERATION_FAILED")
        self.api.assert_called_once()
        self.record.assert_not_called()

    def test_m3_long_sample_omits_prose_but_checks_the_entire_source(self):
        source = "开头。" * 1630 + STORY[:130] + "桥段。" * 650 + "中心。" * 1600 + "结局。" * 700
        sample = m3_sample(source)
        self.assertIn("【……中段过渡略……】", sample)
        self.assertNotIn(STORY[:130], sample)
        self.assertTrue(sample.startswith("开头。"))
        self.assertTrue(sample.endswith("结局。"))
        self.assertLess(len(sample), 9700)
        self.select.return_value = [dict(REFS[0], full_content=source)]
        result = self.run_case("v720", "api", [STORY])
        self.assertFalse(result["ok"])
        self.assertIn("重合", result["failure_reason"])
        self.api.assert_called_once()
        self.record.assert_not_called()

    def test_reference_settings_also_apply_to_the_historical_options(self):
        self.select.return_value = []
        with patch.object(settings, "STORY_API_EXEMPLAR_MODE", "off"):
            for strategy in ("v701", "v710", "v720", "v730"):
                self.assertFalse(references_for(strategy, TITLE, (), ""))
        with patch.object(settings, "STORY_API_EXEMPLAR_MODE", "ref_only"):
            self.select.return_value = [dict(REFS[0], source="zhihu_ref_answer")]
            result = self.run_case("v710", "web", [PLAN, STORY])
            self.assertEqual(result["studio_meta"]["reference_count"], 1)
            self.assertIn(REFS[0]["full_content"], self.writer.generate.call_args_list[0].args[0])
            self.record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
