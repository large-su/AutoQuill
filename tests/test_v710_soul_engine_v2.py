# -*- coding: utf-8 -*-
"""v7.1.0 Soul Engine 2.1 回归测试：题目硬承诺锁死、五件套蓝图、防撞微调、遗像戏谑拦截与重生防漏检。"""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from config import story as settings
from core import detectors, story_studio as studio
from tests.test_v69_shortbeat_and_nonregression import _make_v69_clean_story


class SoulEngineV21RoutingAndPromisesTest(unittest.TestCase):
    def test_real_dec29_problem_titles_route_accurately_and_lock_promises(self):
        # 1. 此前漏路由成护工家庭剧的「甜哭」题
        p_cry = studio.build_web_soul_step1_prompt("有没有能把你甜哭的短篇小说?")
        self.assertIn("赛道：荷尔蒙拉满·双向偏爱高甜", p_cry)
        self.assertIn("【硬承诺·能把人甜哭】", p_cry)
        self.assertIn("纯甜/甜宠", studio._genre_craft_cue("有没有能把你甜哭的短篇小说?"))
        # 严防甜宠重复撞「偷练台词」微桥段
        self.assertNotIn("偷练哄老婆话术", p_cry)

        # 2. 双豪门联姻全程无虐
        p_marry = studio.build_web_soul_step1_prompt("有没有全程无虐，双豪门联姻的甜宠小说推荐？")
        self.assertIn("【硬承诺·双豪门联姻甜宠】", p_marry)
        self.assertIn("【硬承诺·全程无虐】", p_marry)
        self.assertIn("严禁用「清单、条款、合同、账本、章程」当核心道具", p_marry)

        # 3. 病娇/强制爱走 2026 反套路高浓病娇赛道
        p_yan = studio.build_web_soul_step1_prompt("有没有病娇，强制爱这种类型的文？")
        self.assertIn("赛道：2026 反套路高浓病娇/强制爱", p_yan)
        self.assertIn("【硬承诺·真病娇/强制爱的高浓张力】", p_yan)
        self.assertIn("2026 反套路病娇/强制爱", studio._genre_craft_cue("有没有病娇，强制爱这种类型的文？"))

        # 4. 超甜重生文锁死重生 + 高甜
        p_rebirth = studio.build_web_soul_step1_prompt("超级超级甜的重生文有没有？")
        self.assertIn("赛道：荷尔蒙拉满·双向偏爱高甜", p_rebirth)
        self.assertIn("【硬承诺·重生】", p_rebirth)

        # 5. 爆笑沙雕禁谈判桌与破坏文物胡闹
        p_com = studio.build_web_soul_step1_prompt("有没有爆笑沙雕文推荐？")
        self.assertIn("赛道：真爆笑·清奇脑回路与连环乌龙喜剧", p_com)
        self.assertIn("给文物装轮子", p_com)
        self.assertIn("茶馆相亲掏小本子", p_com)

        # 6. 古言爽文防撞装病替嫁（零粉红大象）与续弦称谓常识
        p_anc = studio.build_web_soul_step1_prompt("有没有很吸引人的古言爽文？")
        self.assertIn("赛道：大格局清醒古言爽文", p_anc)
        self.assertIn("严禁装病替嫁旧桥段", p_anc)
        self.assertIn("续弦即原配已逝", p_anc)
        self.assertNotIn("冲喜", p_anc)

    def test_step1_and_step2_embed_five_piece_blueprint_and_ai_filler_blacklist(self):
        p1 = studio.build_web_soul_step1_prompt("有没有全程无虐，双豪门联姻的甜宠小说推荐？")
        for needle in (
            "【两案速比】",
            "【终选五件套灵魂蓝图】",
            "【有体温的核心道具/判词 180° 翻转】",
            "【零内耗主角 + 反差软肋 + 精准对照组】",
            "【三大必写高能名场面 + 截屏金句】",
            "【第 5 节道具闭环余震】",
        ):
            self.assertIn(needle, p1, needle)

        p2 = studio.build_web_form_step2_prompt("有没有全程无虐，双豪门联姻的甜宠小说推荐？")
        for needle in (
            "我心里咯噔一下",
            "我脑子里嗡了一下",
            "他沉默三秒",
            "单段不超过 36 字",
            "24%–38%",
            "180° 含义翻转闭环",
        ):
            self.assertIn(needle, p2, needle)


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
