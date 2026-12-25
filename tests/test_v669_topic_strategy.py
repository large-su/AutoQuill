# -*- coding: utf-8 -*-
"""v6.6.9 选题底层逻辑与高转化赛道重构专项回归测试。

覆盖：
  1. 九大精细赛道分类（现实心理悬疑 vs 恐怖灵异彻底分桶；清醒大女主/职场爽文/都市轻奇幻独立识别）；
  2. 升级版选题准入（放行四大现实向/微奇幻自然问句，严拦书单/测评/教程/时政问答）；
  3. 赛道战略权重 + 近期台账防连发冷却 + 恐怖灵异限频 + 冷门核心赛道探索；
  4. 批次赛道多样性配额（diversify_batch）与全恐怖池 DOM 回退；
  5. 不可回答题（「撤销删除」「编辑回答」「查看我的回答」）在并行/串行路径持久化入台账且不污染赛道冷却；
  6. Story Studio 四大黄金赛道专属写作锚点对齐与 Web 模式本地筛选一致性。
"""

import json
import pathlib
import tempfile
import unittest
from unittest import mock

import config
from core import story_studio as studio, topic_ledger, topic_strategy
import story_scoring
from workflows.zhihu import ZhihuWorkflow


class TrackClassificationAndAdmissionTest(unittest.TestCase):
    def test_splits_realistic_psychological_suspense_from_pure_horror(self):
        # 现实婚姻/家庭心理悬疑 → 主攻赛道
        self.assertEqual(
            topic_strategy.classify_track("你发现枕边人藏过最细思恐极的秘密是什么？"),
            "现实心理悬疑",
        )
        self.assertEqual(
            topic_strategy.classify_track("有哪些细思恐极的家庭心理悬疑故事？"),
            "现实心理悬疑",
        )
        self.assertEqual(
            topic_strategy.classify_track("有哪些情节多次反转的悬疑故事？"),
            "现实心理悬疑",
        )
        # 纯鬼故事/恐怖灵异 → 独立降权赛道
        self.assertEqual(
            topic_strategy.classify_track("有哪些好看的灵异故事？"),
            "恐怖灵异",
        )
        self.assertEqual(
            topic_strategy.classify_track("可以分享一个让你毛骨悚然的恐怖故事吗？"),
            "恐怖灵异",
        )
        self.assertEqual(
            topic_strategy.classify_track("有没有什么让人回味无穷的鬼故事？"),
            "恐怖灵异",
        )
        # 言情人设口癖「阴湿男鬼味」不得误判为恐怖灵异
        self.assertEqual(
            topic_strategy.classify_track("有没有男主是阴湿男鬼味的文！？"),
            "情感虐甜",
        )

    def test_classifies_four_golden_and_two_secondary_tracks(self):
        self.assertEqual(
            topic_strategy.classify_track("老公出轨后你做过最清醒的反击是什么？"),
            "清醒大女主",
        )
        self.assertEqual(
            topic_strategy.classify_track("有没有那种女主人间清醒，且敢作敢当绝不委屈自己的文？"),
            "清醒大女主",
        )
        self.assertEqual(
            topic_strategy.classify_track("职场上被同事抢功、被领导穿小鞋，你是怎么反杀的？"),
            "职场爽文",
        )
        self.assertEqual(
            topic_strategy.classify_track("如果有家能典当记忆的当铺，你会典当什么？"),
            "都市轻奇幻",
        )
        self.assertEqual(
            topic_strategy.classify_track("古代的聪明女子如何将烂牌打好？"),
            "古言权谋",
        )
        self.assertEqual(
            topic_strategy.classify_track("有没有好看的双男主小说，不需要太长？"),
            "双男主",
        )

    def test_matches_story_topic_unlocks_realistic_tracks_and_blocks_non_stories(self):
        should_pass = [
            "你发现枕边人藏过最细思恐极的秘密是什么？",
            "老公出轨后你做过最清醒的反击是什么？",
            "职场上被同事抢功、被领导穿小鞋，你是怎么反杀的？",
            "如果有家能典当记忆的当铺，你会典当什么？",
            "原生家庭重男轻女，你是怎么彻底翻盘断舍离的？",
            "有没有好看的古言小说？",
        ]
        for title in should_pass:
            with self.subTest(pass_title=title):
                self.assertTrue(topic_strategy.matches_story_topic(title))

        should_block = [
            "如何评价某款手机",
            "如何学Python编程？",
            "书荒了，求书单推荐",
            "美伊战争未来走向如何？",
            "怎么看待原生家庭对人格的影响？",
            "推荐一款性价比高的降噪耳机",
        ]
        for title in should_block:
            with self.subTest(block_title=title):
                self.assertFalse(topic_strategy.matches_story_topic(title))


class CooldownAndBatchDiversificationTest(unittest.TestCase):
    def test_horror_demoted_and_strictly_throttled_after_one_recent(self):
        self.assertLess(topic_strategy.track_weight("恐怖灵异"), 0.6)
        self.assertGreater(topic_strategy.track_weight("清醒大女主"), 1.15)
        self.assertGreater(topic_strategy.track_weight("现实心理悬疑"), 1.15)

        cw_clean = topic_strategy.track_cooldown_multiplier(
            "恐怖灵异", recent_tracks=["清醒大女主", "职场爽文", "古言权谋"]
        )
        cw_hit = topic_strategy.track_cooldown_multiplier(
            "恐怖灵异", recent_tracks=["清醒大女主", "恐怖灵异", "古言权谋"]
        )
        self.assertEqual(cw_clean, 1.0)
        self.assertLessEqual(cw_hit, 0.4)

    def test_consecutive_streak_share_cap_and_cold_core_bonus(self):
        recent = [
            "现实心理悬疑", "现实心理悬疑", "古言权谋", "清醒大女主",
            "现实心理悬疑", "现实心理悬疑",
        ]
        # 现实心理悬疑连发且占比 4/6 (>33%) → 双重降温
        c_hot = topic_strategy.track_cooldown_multiplier("现实心理悬疑", recent_tracks=recent)
        # 职场爽文近 8 篇未出现 → 核心赛道冷门探索加权
        c_cold = topic_strategy.track_cooldown_multiplier("职场爽文", recent_tracks=recent)
        self.assertLess(c_hot, 0.5)
        self.assertGreater(c_cold, 1.05)

    def test_diversify_batch_caps_single_track_and_horror(self):
        cands = [
            {"qid": "1", "title": "鬼故事1", "track": "恐怖灵异"},
            {"qid": "2", "title": "鬼故事2", "track": "恐怖灵异"},
            {"qid": "3", "title": "悬疑1", "track": "现实心理悬疑"},
            {"qid": "4", "title": "悬疑2", "track": "现实心理悬疑"},
            {"qid": "5", "title": "悬疑3", "track": "现实心理悬疑"},
            {"qid": "6", "title": "大女主1", "track": "清醒大女主"},
            {"qid": "7", "title": "职场1", "track": "职场爽文"},
        ]
        batch = topic_strategy.diversify_batch(cands, 5, max_per_track=2, max_horror=1)
        qids = [c["qid"] for c in batch]
        self.assertEqual(qids, ["1", "3", "4", "6", "7"])

    def test_unanswerable_records_do_not_pollute_recent_track_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_file = pathlib.Path(tmp) / "published_topics.jsonl"
            with mock.patch.object(topic_ledger, "_ledger_path", lambda: ledger_file):
                topic_ledger.record(
                    "https://www.zhihu.com/question/1",
                    "老公出轨后你做过最清醒的反击是什么？",
                    {"q_track": "清醒大女主"},
                )
                topic_ledger.record_answered_elsewhere(
                    "https://www.zhihu.com/question/2",
                    "有哪些好看的灵异故事？",
                    source="unanswerable",
                )
                self.assertTrue(topic_ledger.is_published("2"))
                recent = topic_strategy.load_recent_published_tracks(12)
                self.assertEqual(recent, ["清醒大女主"])


class WorkflowAndStudioIntegrationTest(unittest.TestCase):
    def test_parallel_extract_persists_undo_delete_questions_to_ledger(self):
        wf = ZhihuWorkflow()
        with tempfile.TemporaryDirectory() as tmp:
            ledger_file = pathlib.Path(tmp) / "published_topics.jsonl"
            fake_page = mock.Mock()
            browser = mock.Mock()
            browser.page = mock.Mock()
            browser.context.new_page.return_value = fake_page
            browser.check_answerable.return_value = (
                False, "检测到「撤销删除」——此问题下曾删除过回答，跳过"
            )
            q = {"title": "旧删过题", "href": "https://www.zhihu.com/question/999001"}
            with mock.patch.object(topic_ledger, "_ledger_path", lambda: ledger_file):
                res = wf._extract_batch_parallel(browser, [q])
                self.assertEqual(len(res), 1)
                self.assertFalse(res[0]["can_answer"])
                self.assertTrue(topic_ledger.is_published("999001"))
                # 确保记录了 source=unanswerable，不计入赛道冷却
                rows = [json.loads(ln) for ln in ledger_file.read_text("utf-8").splitlines() if ln.strip()]
                self.assertEqual(rows[0].get("source"), "unanswerable")
                self.assertEqual(topic_strategy.load_recent_published_tracks(12), [])

    def test_select_batch_falls_back_to_dom_when_radar_only_has_horror(self):
        wf = ZhihuWorkflow()
        only_horror = [
            {"title": "有哪些好看的灵异故事？", "href": "https://www.zhihu.com/question/1",
             "qid": "1", "opportunity_score": 90, "radar_source": "hot"},
        ]
        dom_fresh = [
            {"title": "老公出轨后你做过最清醒的反击是什么？",
             "href": "https://www.zhihu.com/question/2",
             "is_hot": True, "score": 800, "followers": 200, "answers": 10},
        ]
        browser = mock.Mock()
        browser.get_recommend_questions.return_value = []
        with mock.patch("core.topic_radar.fetch_radar_candidates", return_value=only_horror), \
                mock.patch("core.topic_ledger.is_published", return_value=False), \
                mock.patch("core.topic_strategy.load_recent_published_tracks", return_value=[]), \
                mock.patch("config.story.QUESTION_SOURCE", "recommend"), \
                mock.patch("config.story.ENABLE_STORY_FILTER", True), \
                mock.patch.object(wf, "_scan_recommend", return_value=(dom_fresh, dom_fresh, [])) as scan:
            picked = wf._select_batch(browser, count=2)
        scan.assert_called_once()
        self.assertEqual(picked[0]["href"], "https://www.zhihu.com/question/2")

    def test_web_local_screen_prefers_golden_track_over_high_opp_ghost_story(self):
        cands = [
            {"index": 1, "title": "有哪些好看的灵异故事？", "answer": "故事" * 700,
             "opportunity_score": 92},
            {"index": 2, "title": "老公出轨后你做过最清醒的反击是什么？", "answer": "故事" * 700,
             "opportunity_score": 78},
        ]
        with mock.patch.object(config, "LLM_MODE", "web"), \
                mock.patch("config.story.WEB_TOPIC_SCREEN_MODE", "local"), \
                mock.patch("core.topic_strategy.load_recent_published_tracks",
                           return_value=["恐怖灵异", "古言权谋"]):
            out = story_scoring.screen_question_pool(cands, keep_best_only=True)
        self.assertEqual(len(out), 1)
        self.assertIn("老公出轨", out[0]["title"])

    def test_studio_craft_cues_cover_all_four_golden_tracks(self):
        self.assertIn("现实心理悬疑", studio._genre_craft_cue("你发现枕边人藏过最细思恐极的秘密是什么？"))
        self.assertIn("清醒大女主", studio._genre_craft_cue("老公出轨后你做过最清醒的反击是什么？"))
        self.assertIn("职场/行业写实爽文", studio._genre_craft_cue("职场上被同事抢功后怎么反杀？"))
        self.assertIn("都市轻奇幻", studio._genre_craft_cue("如果有家能典当记忆的当铺，你会典当什么？"))


if __name__ == "__main__":
    unittest.main()
