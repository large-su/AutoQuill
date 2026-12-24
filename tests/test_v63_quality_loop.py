"""v6.3 editorial quality loop, radar prior parity and shadow-score persistence."""
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from unittest.mock import patch

import config
from config import story as settings
from core import evolution, feedback_loop as fb
from core import story_studio as studio
from tools import growth_report


LINE = "我把煎饼翻了个面，妹妹抢过锅铲，藏进了围裙里。"
SPINE = "=== 选定故事骨架 ===\n【读者核心情绪】心软\n【人物与声口】她说：「别动。」"
AUX = ("aux-key", "https://review.invalid", "deepseek-v4-pro", {})


def make_story(lines=34, sections=(1, 2, 3, 4, 5)):
    chunks = ["我伸手去摸锅。妹妹拍开了我的手。"]
    for number in sections:
        chunks.append(f"{number}\n\n" + "\n\n".join([LINE] * lines))
    return "\n\n".join(chunks)


def review(score=9, ctr=9):
    return json.dumps({
        "scores": {"feed_ctr": ctr, "emotional_craft": score,
                   "continuity_logic": score, "ending_interact": score},
        "verified_bugs": [], "need_polish": False,
    }, ensure_ascii=False)


class StudioStructureGateTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        enter = self.stack.enter_context
        enter(patch.multiple(config, LLM_MODE="api", LLM_API_MODEL="deepseek-v4-flash",
                             LLM_API_KEY="main", LLM_API_EXTRA_BODY={}))
        enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                             RECENT_NAMES_AVOID_ENABLE=False, STORY_QUALITY_GATE_ENABLE=True,
                             STORY_QUALITY_GATE_MODE="polish_and_shadow",
                             STORY_STUDIO_MAX_POLISH_ROUNDS=0,
                             STORY_STUDIO_HYBRID_API_AUX=True))
        enter(patch("llm_client.resolve_kb_llm_config", return_value=AUX))
        self.api = enter(patch("llm_client.call_llm_non_streaming"))

    def run_api(self, *replies):
        self.api.side_effect = [(text, 0.1, None) for text in replies]
        return studio.run_story_studio("题目")

    def test_missing_sections_and_under_floor_hold_in_shadow_mode(self):
        short = make_story(lines=24)
        self.assertTrue(2600 <= len(short) < 3400, len(short))
        result = self.run_api(SPINE, short, review())
        self.assertFalse(result["ok"])
        self.assertEqual(result["disposition"], "HOLD_QUALITY")
        self.assertIn("篇幅", result["failure_reason"])
        self.assertTrue(result["studio_meta"]["would_hold_strict"])
        result = self.run_api(SPINE, make_story(lines=80, sections=(1, 2)), review())
        self.assertFalse(result["ok"])
        self.assertIn("章节不足", result["failure_reason"])
        self.assertTrue(any("章节不足" in x for x in result["studio_meta"]["structural_issues"]))

    def test_one_polish_round_can_fix_structure_and_is_persisted(self):
        settings.STORY_STUDIO_MAX_POLISH_ROUNDS = 1
        result = self.run_api(SPINE, make_story(lines=80, sections=(1, 2)), review(), make_story(), review())
        self.assertTrue(result["ok"])
        self.assertTrue(result["studio_meta"]["polished"])
        self.assertEqual(result["studio_meta"]["total"], 36)
        self.assertEqual(result["studio_meta"]["structural_issues"], [])

    def test_structure_gate_can_be_disabled_with_gate(self):
        settings.STORY_QUALITY_GATE_ENABLE = False
        result = self.run_api(SPINE, make_story(lines=80, sections=(1, 2)))
        self.assertTrue(result["ok"])

    def test_prompts_are_genre_adaptive_and_keep_voice_techniques(self):
        profile = {"signature": {"tone": "锋利", "narrative_techniques": ["用动作代替解释", "反转前留证据"]}}
        voice = studio.render_studio_voice(profile)
        self.assertIn("叙事技法", voice)
        self.assertIn("用动作代替解释", voice)
        draft = studio.build_draft_prompt("题目", SPINE, profile)
        architect = studio.build_architect_prompt("题目")
        self.assertIn("不把强情节题", draft)
        self.assertIn("不强行改成生活流", architect)
        self.assertIn("全篇不少于 3400 字", draft)
        self.assertIn("不超过 7800 字", draft)
        self.assertIn("编号小节", studio.build_polish_prompt("题目", make_story(), []))


class StudioMetaPersistenceTest(unittest.TestCase):
    def test_compact_meta_is_whitelisted(self):
        meta = {
            "rubric_version": "v6.2-iter4", "gate_mode": "polish_and_shadow",
            "polished": True, "review_available": True, "would_hold_strict": True,
            "total": 30, "scores": {"feed_ctr": 7, "emotional_craft": 8,
                                    "continuity_logic": 8, "ending_interact": 7},
            "hard_issues": ["hard"], "soft_issues": ["soft"],
            "verified_bugs": [{"quotes": ["very long private quote"], "problem": "x"}],
            "web_sends": 2, "elapsed": 12.3456, "prompt": "private prompt",
        }
        compact = evolution._compact_studio_meta(meta)
        self.assertEqual(compact["total"], 30)
        self.assertEqual(compact["verified_bug_count"], 1)
        self.assertEqual(compact["elapsed"], 12.346)
        self.assertNotIn("prompt", compact)
        self.assertNotIn("verified_bugs", compact)
        self.assertNotIn("very long private quote", json.dumps(compact, ensure_ascii=False))
        self.assertIsNone(evolution._compact_studio_meta({"total": True}))

    def test_record_generation_round_trip(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("core.evolution.paths.data", lambda *x: str(Path(root, *x))), \
                    patch("core.evolution.paths.program", lambda *x: str(Path(root, *x))):
                out = evolution.record_generation(
                    "story.md", "正文", studio_meta={
                        "gate_mode": "polish_and_shadow", "polished": False,
                        "review_available": True, "would_hold_strict": True,
                        "total": 30, "scores": {"feed_ctr": 7, "emotional_craft": 8,
                                                "continuity_logic": 8, "ending_interact": 7},
                        "hard_issues": [], "soft_issues": ["篇幅"], "web_sends": 2,
                    })
                self.assertIsNotNone(out)
                state = json.loads(Path(root, "data", "state", "evolution.json").read_text(encoding="utf-8"))
                stored = state["generations"][0]["studio_meta"]
                self.assertEqual(stored["total"], 30)
                self.assertEqual(stored["would_hold_strict"], True)
                self.assertEqual(evolution.contract()["articles"], [])


class GrowthStudioGateReportTest(unittest.TestCase):
    def test_report_groups_shadow_band_without_leaking_identifiers(self):
        digest = "text-v1:" + "a" * 64
        with tempfile.TemporaryDirectory() as root:
            state_dir = Path(root, "data", "state")
            state_dir.mkdir(parents=True)
            state = {
                "schema_version": 1,
                "generations": [{
                    "id": "g1", "episode": "ep1", "version": "6.3.0", "settings": {},
                    "studio_meta": {
                        "gate_mode": "polish_and_shadow", "review_available": True,
                        "would_hold_strict": False, "polished": True, "total": 35,
                        "scores": {"feed_ctr": 9, "emotional_craft": 9,
                                   "continuity_logic": 8, "ending_interact": 9},
                        "hard_issues": [], "soft_issues": [],
                    },
                }],
                "drafts": [{"id": "d1", "generation_id": "g1", "content_fingerprint": digest}],
                "publication_receipts": [{"id": "r1", "aid": "aid1", "draft_content_fingerprint": digest}],
                "articles": {"aid1": {
                    "aid": "aid1", "title": "私密标题", "publish_date": "2026-01-01",
                    "generation_id": "g1",
                    "publication_evidence": {"draft_id": "d1", "receipt_id": "r1",
                                             "generation_id": "g1", "content_fingerprint": digest},
                    "observations": [{"observed_at": "2026-01-08T00:00:00+08:00", "source": "fresh",
                                      "reads": 100, "likes": 10, "comments": 2, "collects": 1, "favors": 0}],
                }},
            }
            (state_dir / "evolution.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            report = growth_report.build_report(root, horizon=7)
            gate = report["studio_gate"]["fixed_horizon"]
            self.assertEqual(gate["n_with_studio_meta"], 1)
            self.assertEqual(gate["n_reviewed"], 1)
            self.assertEqual(gate["bands"]["meets_target"]["n"], 1)
            self.assertEqual(gate["would_hold_strict"]["would_pass_strict"]["n"], 1)
            encoded = json.dumps(report, ensure_ascii=False)
            self.assertNotIn("私密标题", encoded)
            self.assertNotIn("aid1", encoded)


class RadarPriorParityTest(unittest.TestCase):
    def test_topic_prior_prefers_new_same_age_prior_and_keeps_penalties(self):
        from workflows.zhihu import ZhihuWorkflow
        with patch("core.feedback_loop.topic_like_multiplier", return_value=0.5), \
                patch("core.feedback_loop.topic_genre_multiplier", side_effect=AssertionError("旧先验不应优先")), \
                patch("core.detectors.topic_type_multiplier", return_value=0.4), \
                patch("config.story.STORY_DOWNWEIGHT_KEYWORDS", ["小说推荐"]), \
                patch("config.story.STORY_DOWNWEIGHT_FACTOR", 0.6):
            self.assertAlmostEqual(
                ZhihuWorkflow._topic_prior_multiplier("一个普通的故事题"), 0.5 * 0.4)
            self.assertAlmostEqual(
                ZhihuWorkflow._topic_prior_multiplier("小说推荐的故事题"), 0.5 * 0.4 * 0.6)

    def test_radar_batch_uses_shared_prior_helper(self):
        from workflows.zhihu import ZhihuWorkflow
        wf = ZhihuWorkflow()
        cands = [
            {"title": "普通故事题", "href": "u1", "qid": "1", "opportunity_score": 80,
             "radar_source": "hot"},
            {"title": "小说推荐：求推文", "href": "u2", "qid": "2", "opportunity_score": 70,
             "radar_source": "hot"},
        ]
        with patch("core.topic_radar.fetch_radar_candidates", return_value=cands), \
                patch("core.topic_ledger.is_published", return_value=False), \
                patch("config.story.QUESTION_SOURCE", "recommend"), \
                patch("config.story.ENABLE_STORY_FILTER", False), \
                patch("config.story.TOPIC_RADAR_HOT_ENABLE", True), \
                patch.object(wf, "_topic_prior_multiplier",
                             side_effect=lambda title: 1.0 if title == "普通故事题" else 0.6):
            result = wf._select_batch(mock.Mock(), count=2)
        self.assertEqual([q["qid"] for q in result], ["1", "2"])
        self.assertEqual(result[0]["score"], 80.0)
        self.assertEqual(result[1]["score"], 42.0)


class SampleSizePriorTest(unittest.TestCase):
    def test_two_article_genre_outlier_cannot_take_over_selection(self):
        with tempfile.TemporaryDirectory() as root:
            perf = Path(root, "story_performance.jsonl")
            rows = []
            for i in range(2):
                rows.append({"url": f"outlier{i}", "title": "仙侠", "genre": "仙侠/玄幻",
                             "publish_date": "2026-01-01", "observed": "2026-01-15",
                             "reads": 10000, "likes": 1000, "comments": 0, "collects": 0, "favors": 0})
            for i in range(12):
                rows.append({"url": f"usual{i}", "title": "甜文", "genre": "甜文",
                             "publish_date": "2026-01-01", "observed": "2026-01-15",
                             "reads": 100, "likes": 5, "comments": 0, "collects": 0, "favors": 0})
            for i in range(14):
                rows.append({"url": f"low{i}", "title": "虐文", "genre": "虐文/火葬场",
                             "publish_date": "2026-01-01", "observed": "2026-01-15",
                             "reads": 100, "likes": 0, "comments": 0, "collects": 0, "favors": 0})
            perf.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            with patch.object(fb, "_perf_path", lambda: perf):
                fb._cache.update(mtime_ns=None, at=0.0, data=None)
                try:
                    summary = fb.summarize(auto_seed=False)
                    self.assertEqual(summary["genres"]["仙侠/玄幻"]["n"], 2)
                    self.assertEqual(summary["genres"]["仙侠/玄幻"]["effective_score"],
                                     summary["overall"]["score"])
                    self.assertEqual(fb.topic_genre_multiplier("仙侠故事"), 1.0)
                    self.assertGreater(fb.topic_genre_multiplier("甜文故事"), 1.0)
                finally:
                    fb._cache.update(mtime_ns=None, at=0.0, data=None)


if __name__ == "__main__":
    unittest.main()
