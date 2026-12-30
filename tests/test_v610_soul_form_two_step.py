# -*- coding: utf-8 -*-
"""v6.10.0 回归测试：Soul+Form 两步法架构、跨题材 2026 盐选校准、TropeLedger 防复读与检测器精细化。"""

from contextlib import ExitStack
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import config
from config import story as settings
from core import detectors, reference_corpus as corpus, story_studio as studio
from tests.test_v69_shortbeat_and_nonregression import _make_v69_clean_story


CLEAN_STORY = _make_v69_clean_story()
STEP1_REPLY = (
    "【方案 A】\n"
    "我刚把离婚协议拍到陆停桌角。\n\n"
    "【主编终选】选方案 A，反差烈度最足。第 1 节顺势炸高一层，第 3 节反转底层真相。"
)


class SoulStep1AndCrossGenreCalibrationV610Test(unittest.TestCase):
    def test_cross_genre_slices_stay_unrelated_and_zero_pink_elephants(self):
        cases = (
            ("有没有甜到爆的睡前小短文？", "荷尔蒙拉满·双向偏爱高甜", "守宫砂", "口吐鸡血"),
            ("有没有好看的甜的双男主小说？", "高张力甜向双男主", "守宫砂", "口吐鸡血"),
            ("有没有什么主角沙雕还有点大病的搞笑文啊？", "真爆笑·清奇脑回路与连环乌龙喜剧", "口吐鸡血", "修仙世界"),
            ("有没有平平淡淡细水长流的古言小说？", "细水长流古言", "普通社畜", "修仙世界"),
            ("有没有女主是恶毒女配的小说？", "大格局清醒大女主爽文", "鸡子黄", "修仙世界"),
            ("有没有超级有意思的悬疑小说？", "现实心理悬疑", "觉空大师", "鸡子黄"),
        )
        pink_elephants = (
            "殡仪馆", "遗体化妆", "凶宅", "鬼屋", "红嫁衣棺材",
            "冲喜", "人皮", "头皮发麻", "生死钩子",
        )
        for title, expected_track, slice_hit_1, slice_hit_2 in cases:
            p = studio.build_web_soul_step1_prompt(
                title,
                recent_names=("周屿",),
                diversity_prompt="近期已写过都市职场，换新舞台。",
                trope_prompt="近期已写过「读心测谎」桥段，本篇务必换一个完全不同的新舞台与核心设定。",
            )
            self.assertIn(f"赛道：{expected_track}", p, title)
            self.assertIn(slice_hit_1, p, (title, slice_hit_1))
            self.assertIn(slice_hit_2, p, (title, slice_hit_2))
            self.assertIn("冒号说明书开场", p)
            self.assertIn("测谎/读心超能力", p)
            self.assertIn("*晚/*舟/*洲/*砚", p)
            self.assertIn("周屿", p)
            self.assertIn("读心测谎", p)
            for pink in pink_elephants:
                self.assertNotIn(pink, p, (title, pink))

    def test_step1_high_voltage_bans_and_mandated_opening_punctuation(self):
        sweet = studio.build_web_soul_step1_prompt("有没有甜到爆的睡前小短文？")
        self.assertIn("相亲带清单", sweet)
        self.assertIn("护工家庭剧", sweet)

        comedy = studio.build_web_soul_step1_prompt("有没有沙雕搞笑文？")
        self.assertIn("合租室友磨牙拌嘴", comedy)

        mandated = studio.build_web_soul_step1_prompt("以「我死了……」开头写一个悬疑故事")
        self.assertIn("一字不差（含省略号等全部标点）", mandated)
        self.assertIn("我死了……", mandated)


class FormStep2AndColdStartBenchmarkV610Test(unittest.TestCase):
    def test_step2_prompt_enforces_form_dialogue_cap_sec5_guard_and_standalone_plan(self):
        legacy_author = {
            "author": "卫雨",
            "profiled_at": "2026-08-15 17:24:22",
            "signature": {"tone": "焦虑、锋利、复仇与救赎并存"},
        }
        p_reuse = studio.build_web_form_step2_prompt(
            "有没有甜到爆的睡前小短文？",
            author_profile=legacy_author,
            ref_answer="",
            step1_plan="",
        )
        for needle in (
            "首句绝不加冒号",
            "导语区 0 具象数字",
            "单段不超过 36 字",
            "24%–38%",
            "严禁引入新配角或新支线",
            "4000–5200 字",
            "严禁丧葬白事、亲人遗像、骨灰与灵异鬼怪",
        ):
            self.assertIn(needle, p_reuse, needle)
        self.assertNotIn("可选声口微调", p_reuse)
        self.assertNotIn("【选定开篇与五件套蓝图", p_reuse)

        p_standalone = studio.build_web_form_step2_prompt(
            "有没有甜到爆的睡前小短文？",
            step1_plan=STEP1_REPLY,
        )
        self.assertIn("【选定开篇与五件套蓝图", p_standalone)
        self.assertIn("我刚把离婚协议拍到陆停桌角", p_standalone)

        p_explicit = studio.build_web_form_step2_prompt("写一个不超过800字的悬疑小故事")
        self.assertIn("篇幅与分节服从本题要求", p_explicit)
        self.assertNotIn("4000–5200 字", p_explicit)

    def test_cold_start_2026_rhythm_cue_reads_local_sqlite_benchmark(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reference_corpus.sqlite3"
            conn = sqlite3.connect(str(db))
            conn.execute(
                "CREATE TABLE reference_stories ("
                "kind TEXT, published_at TEXT, genre_hint TEXT, rhythm_json TEXT)"
            )
            rows = [
                ("yanxuan_member", "2026-03-10", "甜宠", json.dumps({"first_sent": 12, "avg_sent": 15.0, "avg_para": 20.0, "dial_pct": 24})),
                ("yanxuan_member", "2026-04-02", "古言", json.dumps({"first_sent": 14, "avg_sent": 14.0, "avg_para": 18.0, "dial_pct": 28})),
                ("yanxuan_member", "2026-05-15", "悬疑", json.dumps({"first_sent": 13, "avg_sent": 16.0, "avg_para": 22.0, "dial_pct": 26})),
                ("yanxuan_member", "2026-06-20", "脑洞", json.dumps({"first_sent": 11, "avg_sent": 15.0, "avg_para": 19.0, "dial_pct": 25})),
                ("yanxuan_member", "2026-07-08", "职场", json.dumps({"first_sent": 15, "avg_sent": 16.0, "avg_para": 21.0, "dial_pct": 27})),
                ("yanxuan_member", "2026-01-01", "历史留档", json.dumps({"first_sent": 40, "avg_sent": 40.0, "avg_para": 60.0, "dial_pct": 80})),
            ]
            conn.executemany(
                "INSERT INTO reference_stories VALUES (?, ?, ?, ?)", rows
            )
            conn.commit()
            conn.close()

            cue = studio._cold_start_2026_rhythm_cue(db_path=db)
            self.assertIn("2026", cue)
            self.assertIn("5 篇", cue)
            self.assertIn("首句约 13 字", cue)
            self.assertIn("句均约 15 字", cue)
            self.assertIn("段均约 20 字", cue)
            self.assertIn("直接对白约 26%", cue)

            # 无本地语料库时优雅返回空串，绝不抛异常
            self.assertEqual(studio._cold_start_2026_rhythm_cue(db_path=Path(tmp) / "missing.sqlite3"), "")


class WebTwoStepExecutionV610Test(unittest.TestCase):
    def _run_web(self, side_effects, *, budget=3, two_step=True, can_reuse=True,
                 polish_rounds=1, title="有没有甜到爆的睡前小短文？"):
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(config, LLM_MODE="web", LLM_API_KEY="sk-unused"))
            enter(patch.multiple(
                settings,
                STORY_DIVERSITY_LEDGER_ENABLE=False,
                RECENT_NAMES_AVOID_ENABLE=False,
                STORY_QUALITY_GATE_ENABLE=True,
                WEB_STORY_MAX_SENDS=budget,
                STORY_STUDIO_MAX_WEB_SENDS=budget,
                WEB_STORY_SOUL_TWO_STEP_ENABLE=two_step,
                STORY_STUDIO_MAX_POLISH_ROUNDS=polish_rounds,
            ))
            api_mock = enter(patch("llm_client.call_llm_non_streaming",
                                   side_effect=AssertionError("网页两步法零 API")))
            iso_mock = enter(patch("web_drivers.generate_isolated",
                                   side_effect=AssertionError("网页两步法零并发复核页")))
            web_mock = enter(patch("web_drivers.get_driver"))
            writer = web_mock.return_value
            writer.provider_name = "Yuanbao"
            writer.observed_model_selection = {"model": "DeepSeek"}
            writer._can_reuse_session.return_value = can_reuse
            writer.generate.side_effect = list(side_effects)
            res = studio.run_story_studio(title)
            api_mock.assert_not_called()
            iso_mock.assert_not_called()
            return res, writer

    def test_clean_two_step_finishes_in_two_sends_same_session(self):
        res, writer = self._run_web([STEP1_REPLY, CLEAN_STORY])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["studio_meta"]["web_sends"], 2)
        self.assertFalse(res["studio_meta"]["polished"])
        self.assertEqual(res["studio_meta"]["execution_mode"], "web_soul_form_two_step")
        self.assertEqual(res["studio_meta"]["rubric_version"], "v7.1.0-soul-engine-2")
        self.assertEqual([c.kwargs["reuse_session"] for c in writer.generate.call_args_list],
                         [False, True])
        # Step 1 发逼神五件套蓝图，Step 2 同会话无需重复贴蓝图
        self.assertIn("【终选五件套灵魂蓝图】", writer.generate.call_args_list[0].args[0])
        self.assertNotIn("【选定开篇与五件套蓝图", writer.generate.call_args_list[1].args[0])

    def test_broken_session_between_step1_and_step2_passes_plan_standalone(self):
        res, writer = self._run_web([STEP1_REPLY, CLEAN_STORY], can_reuse=False)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["studio_meta"]["web_sends"], 2)
        step2_prompt = writer.generate.call_args_list[1].args[0]
        self.assertIn("【选定开篇与五件套蓝图", step2_prompt)
        self.assertIn("我刚把离婚协议拍到陆停桌角", step2_prompt)

    def test_dirty_step2_triggers_send3_polish_and_budget_2_caps_at_two_sends(self):
        dirty = "我相亲相到了一个哭丧专业户，他说主业替人哭灵，副业做白事送终。\n\n" + CLEAN_STORY
        res3, writer3 = self._run_web([STEP1_REPLY, dirty, CLEAN_STORY], budget=3)
        self.assertTrue(res3["ok"], res3)
        self.assertTrue(res3["studio_meta"]["polished"])
        self.assertEqual(res3["studio_meta"]["web_sends"], 3)
        self.assertEqual([c.kwargs["reuse_session"] for c in writer3.generate.call_args_list],
                         [False, True, True])
        self.assertIn("题材越界", writer3.generate.call_args_list[2].args[0])

        # 预算压到 2 时，Step 1 + Step 2 用满预算，绝不超发第 3 次
        res2, writer2 = self._run_web([STEP1_REPLY, dirty, CLEAN_STORY], budget=2)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["studio_meta"]["web_sends"], 2)
        self.assertEqual(writer2.generate.call_count, 2)

    def test_step1_failure_gracefully_falls_back_to_single_pass(self):
        res, writer = self._run_web([RuntimeError("网络瞬断"), CLEAN_STORY], budget=3)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["studio_meta"]["execution_mode"], "web_light_single_session")
        self.assertEqual(res["studio_meta"]["web_sends"], 2)
        self.assertEqual([c.kwargs["reuse_session"] for c in writer.generate.call_args_list],
                         [False, False])

    def test_disabling_two_step_or_budget_1_uses_single_pass(self):
        res_off, _ = self._run_web([CLEAN_STORY], budget=3, two_step=False)
        self.assertTrue(res_off["ok"])
        self.assertEqual(res_off["studio_meta"]["execution_mode"], "web_light_single_session")
        self.assertEqual(res_off["studio_meta"]["web_sends"], 1)

        res_b1, _ = self._run_web([CLEAN_STORY], budget=1, two_step=True)
        self.assertTrue(res_b1["ok"])
        self.assertEqual(res_b1["studio_meta"]["execution_mode"], "web_light_single_session")
        self.assertEqual(res_b1["studio_meta"]["web_sends"], 1)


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
            dl.record_published("悬疑题", CLEAN_STORY, {})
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
