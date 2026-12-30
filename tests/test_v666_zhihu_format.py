# -*- coding: utf-8 -*-
"""v6.6.6 知乎体格式规范与确定性排版引擎专项回归测试。"""

from contextlib import ExitStack
import unittest
from unittest.mock import patch

import config
from config import story as settings
from core import story_studio as studio
from core.story_length import resolve_studio_length_policy
from core.zhihu_format import (
    convert_to_corner_quotes,
    format_zhihu_story,
    normalize_chapter_headings,
    split_zhihu_paragraphs,
    trim_excess_em_dashes,
    zhihu_format_audit,
)
from applications.zhihu_story.browser_utils import (
    clean_story_markdown,
    story_markdown_to_html,
)


class ZhihuTypographyFormatterTest(unittest.TestCase):
    def test_converts_curly_and_nested_quotes_while_preserving_system_brackets(self):
        raw = (
            "老师傅交班时就撂下一句话：“化完妆要是尸体睁眼，别慌，跟它说‘还没到点’就行。”\n\n"
            "【每日打卡报数。漏报者，移出。】\n\n"
            "他说\"别回头\"，我顺手把门反锁。"
        )
        out = convert_to_corner_quotes(raw)
        self.assertIn("「化完妆要是尸体睁眼，别慌，跟它说『还没到点』就行。」", out)
        self.assertIn("【每日打卡报数。漏报者，移出。】", out)
        self.assertIn("「别回头」", out)
        self.assertNotIn("“", out)
        self.assertNotIn("”", out)

    def test_malformed_unclosed_quotes_are_not_corrupted(self):
        broken = "她说“你好”他说”再见“"
        self.assertEqual(convert_to_corner_quotes(broken), broken)

    def test_normalizes_chapter_variants_and_protects_countdowns(self):
        variants = (
            "导语一句话。\n\n01\n\n正文甲。\n\n02\n\n正文乙。\n\n03\n\n正文丙。\n\n04\n\n正文丁。"
        )
        out = normalize_chapter_headings(variants)
        self.assertIn("\n\n1\n\n", out)
        self.assertIn("\n\n4\n\n", out)
        self.assertNotIn("\n01\n", out)

        bracketed = "导语。\n\n【1】\n\n甲。\n\n【2】\n\n乙。\n\n【3】\n\n丙。"
        self.assertEqual(
            normalize_chapter_headings(bracketed),
            "导语。\n\n1\n\n甲。\n\n2\n\n乙。\n\n3\n\n丙。",
        )

        dotted = "导语。\n\n1、\n\n甲。\n\n2、\n\n乙。\n\n3、\n\n丙。"
        self.assertEqual(
            normalize_chapter_headings(dotted),
            "导语。\n\n1\n\n甲。\n\n2\n\n乙。\n\n3\n\n丙。",
        )

        # 倒计时或少于 3 节的数字不得误改
        countdown = "正文。\n\n3\n\n2\n\n1\n\n开始。"
        self.assertEqual(normalize_chapter_headings(countdown), countdown)

    def test_splits_mobile_wall_and_separates_new_speaker_without_breaking_mid_quote_beat(self):
        real_opening = (
            "　　老师傅交班时就撂下一句话：“化完妆要是尸体睁眼，别慌，跟它说‘还没到点’就行。”"
            "我当他老年痴呆。结果第二天给一具男尸描眉，描到左眉峰，他眼皮“啪”地弹开，"
            "浑浊的眼珠直勾勾钉住我，哑着嗓子问：“几点了？”"
            "我手没抖，手机怼到他眼前：“下午三点四十，您排号呢，前面还有两位。”"
            "他眨眨眼，真把眼闭上了。\n---\n"
            "“您的外卖超时要扣钱啊。”我冲着那排空碑喊，“再不出来确认收货，我可点了。”"
        )
        out = format_zhihu_story(real_opening)
        paras = out.split("\n\n")
        # 顶格、去装饰分隔线、弯引号清零
        self.assertTrue(all(not p.startswith((" ", "\u3000")) for p in paras))
        self.assertNotIn("---", out)
        self.assertEqual(out.count("“") + out.count("”"), 0)
        # 两个不同说话人的对话已被自然拆开成独立段落
        self.assertTrue(any("哑着嗓子问：「几点了？」" in p for p in paras), paras)
        self.assertTrue(any(p.startswith("我手没抖，手机怼到他眼前：「") for p in paras), paras)
        # 同一说话人的「前半句。」他喊，「后半句。」绝不被切裂
        self.assertTrue(
            any("「您的外卖超时要扣钱啊。」我冲着那排空碑喊，「再不出来确认收货，我可点了。」" == p for p in paras),
            paras,
        )
        # 严格幂等
        self.assertEqual(format_zhihu_story(out), out)

    def test_excess_non_dialogue_em_dashes_trimmed_while_dialogue_preserved(self):
        raw = (
            "「等等——」我喊住他。\n\n"
            "第一句——停顿。\n\n第二句——停顿。\n\n第三句——停顿。\n\n"
            "第四句——多余的破折号。\n\n第五句——还是多余的。"
        )
        out = trim_excess_em_dashes(raw, max_outside=3)
        self.assertIn("「等等——」", out)
        self.assertIn("第四句，多余的破折号。", out)
        self.assertIn("第五句，还是多余的。", out)

    def test_meta_or_json_leaks_are_not_masked_by_formatter(self):
        leaked = '{"scores":{"feed_ctr":8,"emotional_craft":8,"continuity_logic":8,"ending_interact":8}}'
        self.assertEqual(format_zhihu_story(leaked), leaked)

    def test_html_renderer_bolds_sequential_bare_chapter_numbers(self):
        story = "导语。\n\n1\n\n第一节正文。\n\n2\n\n第二节正文。\n\n3\n\n第三节正文。"
        html = story_markdown_to_html(story)
        self.assertIn("<p><b>1</b></p>", html)
        self.assertIn("<p><b>2</b></p>", html)
        self.assertIn("<p><b>3</b></p>", html)
        self.assertEqual(clean_story_markdown(story), story)

        # 非连续倒计时不加粗
        countdown_html = story_markdown_to_html("倒计时。\n\n3\n\n2\n\n1\n\n结束。")
        self.assertNotIn("<p><b>3</b></p>", countdown_html)


class StudioZhihuSpecIntegrationTest(unittest.TestCase):
    def test_studio_length_policy_and_prompts_embed_zhihu_spec(self):
        policy = resolve_studio_length_policy("有没有让人欲罢不能的悬疑故事？")
        self.assertEqual(policy["target"], (4000, 5200))
        self.assertEqual((policy["floor"], policy["hard_floor"], policy["ceiling"]), (3000, 2600, 15000))
        self.assertEqual((policy["min_chapters"], policy["target_chapters"]), (4, 5))

        prompt = studio.build_web_single_pass_prompt("有没有高反转的悬疑故事？")
        for needle in ("100–150 字", "直角引号「」", "分成 5 节", "对话单独成段", "形容词替读者解释情绪"):
            self.assertIn(needle, prompt)

    def test_deterministic_check_flags_bloated_lead_and_allows_crisp_zhihu_short_paras(self):
        # 导语塞进 340 字背景简历应触发软提示
        bloated_lead = "我叫闻晏，干老街二手书修复这行已经很久了，平时只烧水泡茶从不闲聊。" * 11
        body = "\n\n".join(
            f"{i}\n\n" + "\n\n".join(["院里风声一紧，我把铜钥匙按进掌心，回头盯着廊下那道影子笑出了声。"] * 22)
            for i in range(1, 7)
        )
        res = studio.deterministic_studio_check(bloated_lead + "\n\n" + body, "悬疑故事")
        self.assertTrue(any("导语偏长" in s for s in res["soft_issues"]), res["soft_issues"])

        # 知乎体标准 15–30 字短段不应被误判为「机械碎句」
        crisp_zhihu = (
            "半夜醒来，我在床脚摸到一张写着陌生名字的旧船票。\n\n"
            "他背对着我翻了个身：「怎么还不睡？」\n\n"
            + "\n\n".join(
                f"{i}\n\n" + "\n\n".join(["我把旧船票塞回被窝，笑着说找拖鞋。"] * 35)
                for i in range(1, 7)
            )
        )
        res_crisp = studio.deterministic_studio_check(crisp_zhihu, "悬疑故事")
        self.assertFalse(any("机械碎句" in s for s in res_crisp["soft_issues"]), res_crisp["soft_issues"])

    def test_web_studio_auto_formats_curly_quotes_and_walls_on_delivery(self):
        raw_from_llm = (
            "　　半夜醒来，我摸黑抓手机，却在床脚摸到一张写着陌生名字的旧船票。"
            "他背对着我翻了个身，沙哑地问：“怎么还不睡？”"
            "我把旧船票塞回被窝，强忍着笑意说：“没事，找拖鞋呢。”\n\n"
            + "\n\n".join(
                f"0{i}\n\n" + "\n\n".join(
                    ["满屋子人齐刷刷盯过来，我把袖口里的绣帕按紧，茶还没凉透便笑着开口：“各位别急，好戏刚开场。”"] * 18
                )
                for i in range(1, 7)
            )
        )
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(config, LLM_MODE="web", LLM_API_KEY="sk-unused"))
            enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                                 RECENT_NAMES_AVOID_ENABLE=False, STORY_QUALITY_GATE_ENABLE=True,
                                 WEB_STORY_MAX_SENDS=3, STORY_STUDIO_MAX_WEB_SENDS=3,
                                 WEB_STORY_SOUL_TWO_STEP_ENABLE=True,
                                 STORY_STUDIO_MAX_POLISH_ROUNDS=1))
            web_mock = enter(patch("web_drivers.get_driver"))
            writer = web_mock.return_value
            writer.provider_name = "DeepSeek"
            writer.observed_model_selection = {"model": "DeepSeek"}
            writer.generate.side_effect = ["【主编终选】方案A", raw_from_llm]
            result = studio.run_story_studio("有没有高反转的悬疑故事？")

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["studio_meta"]["web_sends"], 2)
        self.assertEqual(result["studio_meta"]["rubric_version"], "v7.1.0-soul-engine-2")
        story = result["story"]
        self.assertNotIn("“", story)
        self.assertNotIn("”", story)
        self.assertIn("「怎么还不睡？」", story)
        self.assertIn("\n\n1\n\n", story)
        self.assertNotIn("\n01\n", story)
        audit = zhihu_format_audit(story)
        self.assertEqual(audit["curly_quotes"], 0)
        self.assertFalse(audit["has_indent"])
        self.assertEqual(audit["chapters"], 6)


if __name__ == "__main__":
    unittest.main()
