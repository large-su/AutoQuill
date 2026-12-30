# -*- coding: utf-8 -*-
"""v6.5 回归测试：开篇前百字强钩子、文学去量化检测与拦截、纯网页五步闭环与骨架防泄漏。"""

from contextlib import ExitStack
import json
import unittest
from unittest.mock import patch

import config
from config import story as settings
from core import story_studio as studio
from core.detectors import check_numeric_overload
from core.story_text import story_content_issues
import story_prompt as sp


CLEAN_LINE = "满屋子人齐刷刷盯过来，我把袖口里的绣帕按紧，茶还没凉透便笑着开了口。"
CLEAN_STORY = (
    "半夜醒来，我摸黑去抓老公的手机，却在床脚摸到一张写着陌生名字的旧船票。\n\n"
    "他背对着我翻了个身，沙哑地问：「怎么还不睡？」\n\n"
    "我把旧船票塞回被窝，强忍着笑意说：「没事，找拖鞋呢。」\n\n"
    + "\n\n".join(f"{i}\n\n" + "\n\n".join([CLEAN_LINE] * 26) for i in range(1, 6))
)
NUMERIC_OPENING_STORY = (
    "作为第七号陪审员，我看着眼前十一张写着有罪的纸条，会议室里十一双眼睛齐刷刷盯着我。"
    "凑够八票之前，我翻开第三十七页笔录，指着上午十点二十和下午两点四十相差四个小时的破绽。\n\n"
    + "\n\n".join(f"{i}\n\n" + "\n\n".join([CLEAN_LINE] * 26) for i in range(1, 6))
)
SPINE_V65 = (
    "=== 选定故事骨架 ===\n"
    "【读者核心情绪】头皮发麻又痛快反杀\n"
    "【题材底色与趣味点】真灵异怪谈 + 高SAN淡定吐槽\n"
    "【活人人设与声口】嘴毒心稳、绝不内耗\n"
    "【前100字引子钩子】半夜摸床脚摸出人皮，老公还问怎么不睡\n"
    "【分节局势翻转与早爽点】1节假装无事试探；2节发现怪规；3节反利用规则；4节当场反杀；5节留余震\n"
    "【核心悬念与高潮兑现】借人皮反锁怪谈规则\n"
    "【痛快收束与点赞余震】留一句让人鸡皮疙瘩起来的反问\n"
)


def _review(ctr=9, craft=9, logic=8, ending=9, need_polish=False):
    return json.dumps({
        "scores": {
            "feed_ctr": ctr,
            "emotional_craft": craft,
            "continuity_logic": logic,
            "ending_interact": ending,
        },
        "verified_bugs": [],
        "repetition_or_bloat": [],
        "top_fixes": [],
        "need_polish": need_polish,
    }, ensure_ascii=False)


class AntiQuantificationDetectorTest(unittest.TestCase):
    def test_catches_real_opening_and_audit_numbers(self):
        cases = [
            (
                "作为第七号陪审员，我看着十一张纸条和十一双眼睛，凑够八票前，我翻开第三十七页，"
                "指着上午十点二十和下午两点四十相差四个小时的漏洞，三分钟前才有人改过。",
                {"第七号", "十一双", "八票", "第三十七页", "上午十点二十"},
            ),
            (
                "老宅里摆着第九块砖，院里挤了二十几号人，大伯按着1958年的旧契喊着四十七万，第八块砖还缺着角。",
                {"第九块", "二十几号人", "1958年", "四十七万", "第八块"},
            ),
            (
                "我桌上压着四十七份单子和十一份报告，七十二小时没合眼，三十四岁头一回觉得荒唐。",
                {"四十七份", "十一份", "七十二小时", "三十四岁"},
            ),
        ]
        for text, expected_some in cases:
            res = check_numeric_overload(text)
            self.assertTrue(res["flagged"], text)
            self.assertTrue(res["opening_flagged"], res)
            self.assertGreaterEqual(res["opening_hits"], 2, res)
            matched = set(res["opening_examples"]) | set(res["examples"])
            self.assertTrue(expected_some & matched, (expected_some, matched))

    def test_allows_clean_literary_prose_idioms_chapters_and_title_numbers(self):
        clean_with_idioms = (
            "半夜醒来，我一瞬间彻底清醒，心里一清二楚，二话不说拨了110。"
            "两个人三言两语就掰扯明白，我第一眼就知道这事千万别心软，亿元级大案也不能吓住我。\n\n"
            "## **1**\n\n"
            + CLEAN_LINE * 30
        )
        res = check_numeric_overload(clean_with_idioms)
        self.assertFalse(res["flagged"], res)
        self.assertEqual(res["opening_hits"], 0, res)

        # 题目显式要求的数字应豁免
        titled = (
            "1958年那天，村口那棵老槐树被雷劈开，院里安静得听不见一点风声，我捏紧手里褪色的红绳往后退了一步。"
            "谁也没想到那晚之后，全村再没人敢在天黑后靠近后山的老祠堂。"
        )
        res_titled = check_numeric_overload(titled, title="写一个发生在1958年的民间诡事")
        self.assertFalse(res_titled["flagged"], res_titled)

    def test_deterministic_studio_check_flags_numeric_overload_as_soft_issue(self):
        bad = studio.deterministic_studio_check(NUMERIC_OPENING_STORY, "有没有高反转的悬疑故事？")
        self.assertFalse(bad["hard_issues"])
        self.assertTrue(any("文学去量化整改" in s for s in bad["soft_issues"]), bad["soft_issues"])
        self.assertGreaterEqual(bad["stats"]["opening_numeric_hits"], 5)

        good = studio.deterministic_studio_check(CLEAN_STORY, "有没有高反转的现实心理悬疑故事？")
        self.assertFalse(good["hard_issues"])
        self.assertFalse(good["soft_issues"], good["soft_issues"])
        self.assertEqual(good["stats"]["opening_numeric_hits"], 0)


class PureWebFiveSendLoopAndHygieneTest(unittest.TestCase):
    def test_default_web_send_budget_supports_light_two_send_loop(self):
        # v6.10.0 Soul+Form 两步法默认预算：单篇网页发送硬上限 3（Step 1 逼神 + Step 2 保形 + 最多 1 次同会话兜底修订）
        self.assertEqual(settings.STORY_STUDIO_MAX_WEB_SENDS, 3)
        self.assertEqual(settings.WEB_STORY_MAX_SENDS, 3)
        self.assertTrue(settings.WEB_STORY_SOUL_TWO_STEP_ENABLE)
        self.assertFalse(settings.STORY_STUDIO_HYBRID_API_AUX)
        self.assertFalse(settings.WEB_FAILOVER_TO_API)

    def test_pure_web_two_sends_polishes_numeric_draft_in_same_session_zero_api(self):
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(
                config,
                LLM_MODE="web",
                LLM_API_KEY="sk-live-unused",
                LLM_API_BASE_URL="https://api.deepseek.com",
                LLM_API_MODEL="deepseek-v4-pro",
            ))
            enter(patch.multiple(
                settings,
                STORY_STUDIO_HYBRID_API_AUX=False,
                WEB_FAILOVER_TO_API=False,
                STORY_DIVERSITY_LEDGER_ENABLE=False,
                RECENT_NAMES_AVOID_ENABLE=False,
                STORY_QUALITY_GATE_ENABLE=True,
                STORY_STUDIO_MAX_POLISH_ROUNDS=1,
                STORY_STUDIO_MAX_WEB_SENDS=3,
                WEB_STORY_MAX_SENDS=3,
                WEB_STORY_SOUL_TWO_STEP_ENABLE=True,
            ))
            api_mock = enter(patch("llm_client.call_llm_non_streaming",
                                   side_effect=AssertionError("纯网页模式绝不能调用 API")))
            web_mock = enter(patch("web_drivers.get_driver"))
            writer = web_mock.return_value
            writer.provider_name = "Yuanbao"
            writer.observed_model_selection = {"model": "DeepSeek"}
            writer.generate.side_effect = ["【主编终选】方案B，高烈度切入。", NUMERIC_OPENING_STORY, CLEAN_STORY]
            iso = enter(patch("web_drivers.generate_isolated",
                              side_effect=AssertionError("轻量化单会话模式不开第二审稿页")))

            result = studio.run_story_studio("有没有高反转又拍案叫绝的悬疑故事？")

        self.assertTrue(result["ok"])
        self.assertEqual(result["story"], CLEAN_STORY)
        self.assertTrue(result["studio_meta"]["polished"])
        self.assertTrue(result["studio_meta"]["local_verified"])
        self.assertEqual(result["studio_meta"]["web_sends"], 3)
        self.assertEqual(result["studio_meta"]["execution_mode"], "web_soul_form_two_step")
        self.assertEqual(result["studio_meta"]["rubric_version"], "v7.1.0-soul-engine-2")
        self.assertEqual([c.kwargs["reuse_session"] for c in writer.generate.call_args_list],
                         [False, True, True])
        iso.assert_not_called()
        api_mock.assert_not_called()
        # 确认第 3 次同会话精修提示收到了文学去量化整改反馈
        polish_prompt = writer.generate.call_args_list[2].args[0]
        self.assertIn("文学去量化整改", polish_prompt)
        self.assertIn("第七号", polish_prompt)

    def test_spine_leak_detector_blocks_v64_and_v65_headers(self):
        for header in (
            "【前100字引子钩子】半夜摸出人皮",
            "【题材底色与趣味点】真灵异怪谈",
            "【开篇强钩（前150字）】当场掀桌",
            "【分节局势翻转（3到4次反转）】五节反转",
        ):
            issues = story_content_issues(header + "\n\n" + CLEAN_STORY)
            self.assertTrue(any(i["code"] == "meta_heading" for i in issues), header)

    def test_voice_sanitizer_strips_legacy_weiyu_mechanical_and_pov_clauses(self):
        profile = {
            "author": "卫雨",
            "signature": {
                "style": "短句+白描奠基，对话与心理高速切换，靠信息落差制造爽感。",
                "dialogue_style": "台词短促口语化。常用重复短句（‘为什么不喝！’）制造焦虑。",
                "narrative_techniques": [
                    "视角紧贴主角但偶现‘对方视角’插叙，制造信息不对称。",
                    "用动作和对话直接替代心理描写，外化到身体反应（发抖/出冷汗）。",
                ],
                "tone": "锋利反击",
            },
        }
        voice = studio.render_studio_voice(profile)
        self.assertIn("信息落差制造爽感", voice)
        self.assertIn("台词短促口语化", voice)
        for bad in ("短句+白描", "常用重复短句", "对方视角", "外化到身体反应", "替代心理描写"):
            self.assertNotIn(bad, voice)

    def test_v65_prompts_ban_audit_cliches_and_numeric_openings(self):
        arch = studio.build_architect_prompt("有哪些诡异邪性的民间灵异故事？")
        self.assertIn("前100字引子钩子", arch)
        self.assertIn("文学去量化", arch)
        self.assertIn("伪造签字", arch)
        self.assertIn("拍在桌上", arch)

        draft = studio.build_draft_prompt("有哪些诡异邪性的民间灵异故事？", SPINE_V65)
        self.assertIn("文学去量化红线", draft)
        self.assertIn("十一双眼睛", draft)
        self.assertIn("题材底色与趣味点", draft)
        self.assertIn("前100字引子钩子", draft)

        rev = studio.build_review_prompt("题", CLEAN_STORY)
        self.assertIn("伪造签名", rev)
        self.assertIn("绝不为了挑刺去逼稿件补钟表时刻", rev)

        # classic OPENING_STYLES 不再鼓动「时间/数字断语起手」
        labels = [label for label, _ in sp.OPENING_STYLES]
        self.assertNotIn("时间/数字断语起手", labels)
        self.assertIn("异常反差切入", labels)


if __name__ == "__main__":
    unittest.main()
