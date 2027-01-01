# -*- coding: utf-8 -*-
"""Title promises, author choices and theme checks."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from config import story as settings
from core import detectors, story_studio as studio
from tests.test_v69_shortbeat_and_nonregression import _make_v69_clean_story


class TitleDrivenWritingTest(unittest.TestCase):
    def test_same_request_for_every_genre_and_reference_count(self):
        for title in ("有没有好看的联姻甜宠小说，无虐？", "古代女子在什么情况下会幡然醒悟？",
                      "能讲一个细思极恐的悬疑故事吗？", "有没有沙雕搞笑文？", "有没有追妻火葬场的重生文？"):
            for refs in ([], ["甲"], ["甲", "乙"]):
                messages = studio.build_story_messages(title, refs)
                self.assertEqual([m["role"] for m in messages], ["system"] + ["user"] * (1+len(refs)))
                task = messages[-1]["content"]
                self.assertIn(title, task)
                self.assertIn("自行决定初始处境", task)
                self.assertNotIn("五件套", task)
                self.assertNotIn("两案速比", task)
                self.assertEqual("原作者" in task, bool(refs))

    def test_required_first_line_and_pov_survive_draft_and_revision(self):
        title = "以「我死了……」开头，用第三人称写一个悬疑故事"
        for prompt in (studio.build_story_messages(title)[-1]["content"],
                       studio.build_polish_prompt(title, "原稿", ["改称谓"])):
            self.assertIn("首句必须原样以「我死了……」起笔", prompt)
            self.assertIn("按题目采用第三人称", prompt)


class DetectorAndTropeGuardrailsV710Test(unittest.TestCase):
    def test_portrait_gag_blocked_while_respectful_ancestor_mention_allowed(self):
        for bad in (
            "我抱着我爸的遗像，闯进了省城那场拍卖会。我把遗像往前一举：「他押在这儿，够不够。」",
            "他竟然拿着爷爷的遗像去当保证金，吓得保安不敢动。",
        ):
            res = detectors.check_avoided_theme(bad)
            self.assertTrue(res["flagged"], (bad, res))
            self.assertIn("bone_ash_gag", res["categories"])

        safe = (
            "年夜饭前，我站在供桌前看了眼外婆的遗像，把她生前最爱吃的糖炒栗子轻轻放上去，"
            "转身回厨房帮我妈端菜，屋里热气腾腾的。"
        )
        res_safe = detectors.check_avoided_theme(safe)
        self.assertFalse(res_safe["flagged"], res_safe)

    def test_trope_ledger_tracks_new_v710_anti_repetition_tags(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(settings, "STORY_DIVERSITY_LEDGER_ENABLE", True):
            tl = studio.TropeLedger(Path(tmp) / "story_tropes.json")
            tl.record_published("甜宠题", "半夜衣帽间亮着灯，他对着镜子一遍遍练「老婆别生气，我错了」。")
            tl.record_published("联姻题", "家里安排相亲那天，我带了张单子，上面列着我不肯让步的几件事。")
            tl.record_published("沙雕题", "我踩着红毯上台，给那尊西周青铜鼎拧上万向轮。")
            hint = tl.recent_avoid_prompt()
            self.assertIn("偷练台词", hint)
            self.assertIn("相亲谈判清单", hint)
            self.assertIn("荒诞行为艺术", hint)

    def test_rebirth_title_without_rebirth_cues_triggers_soft_warning(self):
        base = _make_v69_clean_story()
        chk_missing = studio.deterministic_studio_check(base, "超级超级甜的重生文有没有？")
        self.assertTrue(
            any("重生" in s for s in chk_missing["soft_issues"]),
            chk_missing["soft_issues"],
        )

        rebirth_story = "我重生了，睁眼回到还没出嫁的那年夏天。\n\n" + base
        chk_ok = studio.deterministic_studio_check(rebirth_story, "超级超级甜的重生文有没有？")
        self.assertFalse(
            any("重生" in s for s in chk_ok["soft_issues"]),
            chk_ok["soft_issues"],
        )


if __name__ == "__main__":
    unittest.main()
