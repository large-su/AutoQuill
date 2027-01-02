# -*- coding: utf-8 -*-
"""Web single-draft transport, session reuse and local checks."""

from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import config
from config import story as settings
from core import detectors, reference_corpus as corpus, story_studio as studio
from tests.test_v69_shortbeat_and_nonregression import _make_v69_clean_story

class WebDirectStudioTest(unittest.TestCase):
    def run_web(self, responses, *, budget=2, reusable=True):
        refs = [
            {"source": "local_yanxuan", "source_key": str(i), "full_content": t}
            for i, t in enumerate(("第一篇开头。" + "雨落在青石板上。" * 1500 + "尾声甲。",
                                    "第二篇开头。" + "凑巧，猫也在等船。" * 1600 + "尾声乙。"))
        ]
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.object(config, "LLM_MODE", "web"))
            enter(patch.multiple(settings, WEB_STORY_MAX_SENDS=budget,
                                 STORY_STUDIO_MAX_WEB_SENDS=budget,
                                 STORY_STUDIO_MAX_POLISH_ROUNDS=1, STORY_QUALITY_GATE_ENABLE=True,
                                 RECENT_NAMES_AVOID_ENABLE=False, STORY_DIVERSITY_LEDGER_ENABLE=False))
            enter(patch.object(corpus, "select_story_references", return_value=refs))
            used = enter(patch.object(corpus, "record_exemplar_used"))
            api = enter(patch("llm_client.call_llm_non_streaming"))
            web = enter(patch("web_drivers.get_driver")).return_value
            web.provider_name = "Yuanbao"
            web.observed_model_selection = {"model": "元宝"}
            web.generate.side_effect = responses
            web._can_reuse_session.return_value = reusable
            result = studio.run_story_studio("有好看的古言吗？")
            api.assert_not_called()
            self.assertEqual(used.call_count, 2 if result["ok"] else 0)
        return result, web.generate.call_args_list, refs

    def test_complete_web_prompt_matches_api_messages_and_starts_fresh(self):
        res, calls, refs = self.run_web([_make_v69_clean_story()])
        self.assertTrue(res["ok"], res["failure_reason"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0].kwargs["reuse_session"])
        self.assertEqual(res["studio_meta"]["reference_count"], 2)
        api = studio.build_story_messages("有好看的古言吗？", [r["full_content"] for r in refs])
        self.assertEqual(calls[0].args[0], "\n\n".join(m["content"] for m in api))
        for ref in refs:
            self.assertIn(ref["full_content"], calls[0].args[0])
            self.assertNotIn(ref["full_content"], str(res["studio_meta"]))

    def test_broken_session_gets_complete_manuscript_for_revision(self):
        for reuse in (False, True):
            dirty = "我叫季小满。\n\n" + _make_v69_clean_story()
            res, calls, _ = self.run_web([dirty, _make_v69_clean_story()], reusable=reuse)
            self.assertTrue(res["ok"], res["failure_reason"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1].kwargs["reuse_session"], reuse)
            self.assertEqual("【待修原稿】" in calls[1].args[0], not reuse)
            self.assertTrue(res["studio_meta"]["polished"])

    def test_budget_and_empty_response_do_not_start_another_plan(self):
        res, calls, _ = self.run_web(["太短了。"], budget=1)
        self.assertFalse(res["ok"])
        self.assertEqual(len(calls), 1)
        res, calls, _ = self.run_web([""])
        self.assertEqual(res["disposition"], "GENERATION_FAILED")
        self.assertEqual(len(calls), 1)

    def test_interruption_while_revising_keeps_the_previous_candidate(self):
        from core.task_context import WebReplyStalled, WebResponseInterrupted
        for exc in (WebReplyStalled("无正文"), WebResponseInterrupted("未输出完")):
            with self.subTest(error=type(exc).__name__):
                res, calls, _ = self.run_web(["我在桥上等他。", exc])
                self.assertFalse(res["ok"])
                self.assertEqual(res["story"], "我在桥上等他。")
                self.assertNotIn("empty_stall", res["studio_meta"])
                self.assertEqual(len(calls), 2)


class TropeLedgerAndDetectorRefinementsV610Test(unittest.TestCase):
    def test_trope_ledger_is_private_bounded_and_isolated_from_diversity_ledger(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(settings, "STORY_DIVERSITY_LEDGER_ENABLE", True):
            trope_path = Path(tmp) / "story_tropes.json"
            div_path = Path(tmp) / "story_diversity.json"
            tl = studio.TropeLedger(trope_path)
            dl = studio.DiversityLedger(div_path)

            # 不命中词汇表不写脏数据
            tl.record_published("普通题目", "没有任何套路词的普通日常故事。")
            self.assertFalse(trope_path.exists())

            # 写入超过 30 条自动截断至 30 条，且仅包含 {date, trope} 零 PII
            for i in range(35):
                story = (
                    "我能听见总裁心声，他每次撒谎就会耳尖发红。"
                    if i % 2 == 0 else
                    "订婚宴退婚那天，我当众把退婚书拍在桌角。"
                )
                tl.record_published(f"绝密标题_{i}", story)
            rows = json.loads(trope_path.read_text(encoding="utf-8"))
            self.assertEqual(len(rows), 30)
            for row in rows:
                self.assertEqual(set(row.keys()), {"date", "trope"})
            self.assertNotIn("绝密标题", trope_path.read_text(encoding="utf-8"))

            hint = tl.recent_avoid_prompt()
            self.assertIn("读心测谎", hint)
            self.assertIn("订婚宴退婚", hint)

            # DiversityLedger 严格保持独立文件与原有 schema
            dl.record_published("悬疑题", _make_v69_clean_story(), {})
            div_rows = json.loads(div_path.read_text(encoding="utf-8"))
            self.assertEqual(set(div_rows[0].keys()),
                             {"date", "genre", "opening_mode", "setting_tag", "ending_tag"})

    def test_workflow_record_diversity_wires_trope_ledger_safely(self):
        from workflows.base import WorkflowBase
        with patch.object(settings, "STORY_DIVERSITY_LEDGER_ENABLE", True), \
                patch("core.story_studio.DiversityLedger.record_published") as d_rec, \
                patch("core.story_studio.TropeLedger.record_published") as t_rec:
            WorkflowBase._record_diversity("题", "我能听见他心声", {})
        d_rec.assert_called_once()
        t_rec.assert_called_once_with("题", "我能听见他心声")

    def test_detector_blocks_bone_ash_mail_variants_and_exempts_colloquial_round_counts(self):
        for bad in (
            "我把我爸的骨灰盒寄给了快递公司，还选了到付。",
            "前任把骨灰盒装进礼盒里，点了外卖同城急送给我。",
            "他居然在网上把祖宗骨灰盒拿去拍卖换彩礼。",
        ):
            res = detectors.check_avoided_theme(bad)
            self.assertTrue(res["flagged"], (bad, res))

        # 口语非量化词（三回合 / 台下几千人 / 几百人 / 上千人）不得被误判为数字笔录味
        colloquial = (
            "我在拳台上硬生生撑过三回合，台下几千人齐声叫好。\n\n"
            "后来又连打两回合，场外挤了上千人围观，谁也没提钱的事。"
        )
        num_res = detectors.check_numeric_overload(colloquial)
        self.assertEqual(num_res["opening_hits"], 0, num_res)
        self.assertEqual(num_res["total_hits"], 0, num_res)


if __name__ == "__main__":
    unittest.main()
