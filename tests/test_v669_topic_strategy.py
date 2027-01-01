# -*- coding: utf-8 -*-
"""v6.6.9 留存能力回归测试（v6.7.0 职责收敛后）：

保留验证：
  1. 九大精细赛道分类（classify_track 仅作写作技法锚点与复盘统计标签，不再干预选题排序）；
  2. 不可回答题（「撤销删除」「编辑回答」「查看我的回答」）持久化入台账且不污染去重指纹；
  3. Story Studio 四大黄金赛道专属写作锚点对齐。
"""

import json
import pathlib
import tempfile
import unittest
from unittest import mock

from core import story_studio as studio, topic_ledger, topic_selector, topic_strategy
from workflows.zhihu import ZhihuWorkflow


class TrackTaggingAndPersistenceTest(unittest.TestCase):
    def test_splits_realistic_psychological_suspense_from_pure_horror(self):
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

    def test_topic_strategy_no_longer_exports_selection_weights_or_keyword_gates(self):
        for retired in ("matches_story_topic", "track_weight",
                        "track_cooldown_multiplier", "diversify_batch"):
            self.assertFalse(hasattr(topic_strategy, retired))

    def test_parallel_extract_persists_undo_delete_questions_to_ledger(self):
        wf = ZhihuWorkflow()
        with tempfile.TemporaryDirectory() as tmp:
            ledger_file = pathlib.Path(tmp) / "published_topics.jsonl"
            decisions_file = pathlib.Path(tmp) / "topic_decisions.jsonl"
            fake_page = mock.Mock()
            browser = mock.Mock()
            browser.page = mock.Mock()
            browser.context.new_page.return_value = fake_page
            browser.check_answerable.return_value = (
                False, "检测到「撤销删除」——此问题下曾删除过回答，跳过"
            )
            q = {"title": "旧删过题", "href": "https://www.zhihu.com/question/999001"}
            with mock.patch.object(topic_ledger, "_ledger_path", lambda: ledger_file), \
                    mock.patch.object(topic_selector, "_decisions_path", lambda: decisions_file):
                res = wf._extract_batch_parallel(browser, [q])
                self.assertEqual(len(res), 1)
                self.assertFalse(res[0]["can_answer"])
                self.assertTrue(topic_ledger.is_published("999001"))
                rows = [json.loads(ln) for ln in ledger_file.read_text("utf-8").splitlines() if ln.strip()]
                self.assertEqual(rows[0].get("source"), "unanswerable")
                # unanswerable 跳过记录绝不污染近期相似度指纹
                self.assertEqual(topic_selector.load_recent_fingerprints(12), [])

    def test_title_drives_the_task_without_prescribing_genre_specific_plots(self):
        for title in ("你发现枕边人藏过最细思恐极的秘密是什么？", "老公出轨后你做过最清醒的反击是什么？",
                      "职场上被同事抢功后怎么反杀？", "如果有家能典当记忆的当铺，你会典当什么？"):
            prompt = studio.build_story_messages(title)[-1]["content"]
            self.assertIn(title, prompt)
            self.assertNotIn("题材真味锚点", prompt)
            self.assertIn("选择的后果", prompt)


if __name__ == "__main__":
    unittest.main()
