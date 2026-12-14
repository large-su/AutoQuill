# ============================================================
# tests/test_v61_writing_upgrades.py — AutoQuill v6.1.0 Batch A 回归
#
# 覆盖：
#   - 跨篇人名防撞（纯本地提取/近期排序/prompt 提示/配置指纹）
#   - 写作工艺规则、参考开篇 cliche_tail、输出规则、指定开头提示
#   - 信息流开篇清洗与中英词元泄漏/自纠错检测
#   - 题目指定开头、单边篇幅契约与定向修订
#   - 纯净模式编辑复核未完成判定、线程隔离 model_chain
#   - 作者签名渲染卫生与提炼提示清理
# ============================================================

import inspect
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import config
from config import story as story_config
from core import evolution
from core.originality import (
    mandated_opening_issue,
    mandated_opening_text,
)
from core.recent_names import extract_character_names, recent_character_names
from core.story_length import (
    budget_instruction,
    explicit_bounds,
    explicit_range,
    explicit_range_issue,
    is_explicit_short_form,
)
from core.story_text import (
    clean_story_output,
    story_content_issues,
    validate_story_format,
)
from story_prompt import (
    CRAFT_LEARNING_RULE,
    INLINE_OUTPUT_RULE,
    analyze_reference_opening,
    build_clean_prompt,
    build_story_prompt,
    render_reference_opening_instruction,
)


class TestRecentNames(unittest.TestCase):
    def test_extract_character_names_keeps_people_and_drops_common_words(self):
        story = (
            "周衍把钥匙放在桌上。周衍说：「林晚，你回来了。」"
            "林晚看着他。林晚点头：「嗯。」"
            "明天再说。周围很安静。姑娘说：「大家回去吧。」"
            "说道这儿，他自己也沉默了一会儿。"
        )
        names = extract_character_names(story)
        self.assertIn("周衍", names)
        self.assertIn("林晚", names)
        for word in ("明天", "周围", "姑娘", "大家", "自己", "说道", "沉默"):
            self.assertNotIn(word, names)

    def test_extract_character_names_ignores_cross_punctuation(self):
        self.assertEqual(extract_character_names("赵，钱。赵，钱。"), [])
        self.assertEqual(extract_character_names(""), [])
        self.assertEqual(extract_character_names(None), [])

    def test_extract_character_names_filters_traps_titles_orgs_and_prefix_fragments(self):
        story = (
            "那天风很大，那天她才想起那个男人。那个声音又响了。\n"
            "「你干嘛？」她问。「没干嘛。」\n"
            "谢执事走进门，谢执事低声说：「云创科技的人到了。」\n"
            "他回头看了一眼云创科技的招牌。\n"
            "陆明舟把文件放在桌上。陆明舟说：「先签字。」\n"
            "陆明舟起身离开。陆明舟回头看了一眼。"
        )
        names = extract_character_names(story)
        self.assertEqual(names, ["陆明舟"])
        for bad in ("那天", "那个", "干嘛", "谢执事", "云创", "陆明"):
            self.assertNotIn(bad, names)

    def test_recent_character_names_orders_by_files_then_frequency_and_recency(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            data = [
                ("story_old.md", "周衍说：「走。」\n周衍点头。\n"),
                ("story_mid.md", "周衍说：「走。」\n周衍点头。\n林晚说：「好。」\n林晚笑了。\n"),
                ("story_new.md", "陆沉推门。\n陆沉说：「来了。」\n"),
            ]
            for index, (name, text) in enumerate(data):
                path = Path(tmp) / name
                path.write_text(text, encoding="utf-8")
                stamp = 1_700_000_000 + index * 100
                os.utime(path, (stamp, stamp))
                files.append(path)
            # 非 story_*.md 文件不应读取
            (Path(tmp) / "notes.txt").write_text("周衍周衍周衍", encoding="utf-8")
            ranked = recent_character_names(output_dir=tmp, limit=2)
        self.assertEqual(ranked[0], "周衍")
        self.assertEqual(len(ranked), 2)
        self.assertIn("陆沉", ranked)

    def test_recent_character_names_missing_dir_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "not-there")
            self.assertEqual(recent_character_names(output_dir=missing), [])

    def test_recent_names_are_optional_in_writing_fingerprint(self):
        from core import writing_sources
        self.assertIn("core/recent_names.py", writing_sources.WRITING_FILES)
        self.assertIn("core/recent_names.py", writing_sources.OPTIONAL_WRITING_FILES)

    def test_config_exports_and_evolution_tracks_recent_names_switch(self):
        from config.story import __all__
        for key in (
            "RECENT_NAMES_AVOID_ENABLE",
            "READER_CONTRACT_ENABLE",
            "OPENING_MIRROR_REFERENCE",
            "OPENING_COPY_MIN_RUN",
            "OPENING_VARIETY",
            "QUESTION_AI_SCREEN",
        ):
            self.assertIn(key, __all__)
        self.assertIn("RECENT_NAMES_AVOID_ENABLE", evolution._KEYS)

    def test_prompt_hint_only_when_enabled_and_recent_names_exist(self):
        with patch.object(story_config, "RECENT_NAMES_AVOID_ENABLE", True), \
             patch("core.recent_names.recent_character_names",
                   return_value=["周衍", "林晚"]):
            prompt, _ = build_story_prompt("测试题目", "参考文本", opening_auto=False)
        self.assertIn("近期本账号已用过的名字（如：周衍、林晚）", prompt)
        self.assertIn("本篇尽量换新，避免主页连篇撞名", prompt)

        with patch.object(story_config, "RECENT_NAMES_AVOID_ENABLE", False), \
             patch("core.recent_names.recent_character_names",
                   return_value=["周衍"]):
            prompt, _ = build_story_prompt("测试题目", "参考文本", opening_auto=False)
        self.assertNotIn("近期本账号已用过的名字", prompt)

        with patch("core.paths.data", lambda *parts: os.path.join(tempfile.gettempdir(),
                                                                  "aq_missing_output_v61")):
            self.assertEqual(recent_character_names(), [])


class TestWritingCraftAndPrompts(unittest.TestCase):
    def test_craft_learning_rule_length_and_new_insights(self):
        text = CRAFT_LEARNING_RULE.strip()
        self.assertGreaterEqual(len(text), 130)
        self.assertLessEqual(len(text), 175)
        for keyword in ("鲜明口吻", "配角", "处境", "尾声", "回味", "技法展示"):
            self.assertIn(keyword, text)

    def test_reference_opening_cliche_tail_adds_style_hint(self):
        info = analyze_reference_opening("我撬开丈夫的抽屉，看到一张照片。")
        self.assertTrue(info["cliche_tail"])
        text = render_reference_opening_instruction(info)
        self.assertIn("可换句式或切入角度", text)
        self.assertIn("避免与其他篇目开头同构", text)

        other = analyze_reference_opening("她把离婚协议推过来的时候，手指在抖。")
        self.assertFalse(other["cliche_tail"])
        self.assertNotIn("可换句式或切入角度", render_reference_opening_instruction(other))

    def test_inline_output_rule_requires_direct_story_opening(self):
        self.assertIn("直接从故事正文第一句开始", INLINE_OUTPUT_RULE)
        self.assertIn("不加书名标题", INLINE_OUTPUT_RULE)
        self.assertIn("已完结/全文免费完结", INLINE_OUTPUT_RULE)

    def test_mandated_opening_hint_appears_in_classic_and_clean_prompts(self):
        raw = "她把最后一张船票撕了，递给岸上的父亲。"
        title = f"以「{raw}」为开头写一篇微故事"
        classic, _ = build_story_prompt(title, "参考", opening_auto=False)
        clean, _ = build_clean_prompt(title, "参考")
        for prompt in (classic, clean):
            self.assertIn("题目明确要求以指定句子开头，正文首句请直接以该句起手。",
                          prompt)
        plain, _ = build_clean_prompt("写一篇温柔的日常故事", "参考")
        self.assertNotIn("题目明确要求以指定句子开头", plain)


class TestStoryTextCleaningAndGlitch(unittest.TestCase):
    def test_strips_platform_completion_labels_at_start(self):
        body = "正文第一句。\n\n第二段。"
        for label in ("【已完结】", "【完结】", "（已完结）", "（完结）",
                      "(已完结)", "(完结)", "全文免费完结", "全文免费完结！",
                      "全文完结。", "全文完结!"):
            with self.subTest(label=label):
                self.assertEqual(clean_story_output(label + "\n\n" + body), body)
                self.assertEqual(clean_story_output(label + body), body)

    def test_strips_non_chapter_markdown_and_book_title_only_with_body(self):
        body = "周衍推开门。\n\n林晚站在窗边。"
        for title in ("# 标题", "## **你看着办**", "## **重生后我做的第一件事…**",
                      "《旧事》"):
            with self.subTest(title=title):
                self.assertEqual(clean_story_output(title + "\n\n" + body), body)
        # 章节标题不得剥离
        chapter = "## **1**\n\n" + body
        self.assertEqual(clean_story_output(chapter), chapter)
        # 后方只有一段正文时保守保留标题
        short = "# 标题\n\n只有一段正文。"
        self.assertEqual(clean_story_output(short), short)
        short_book = "《书名》\n\n只有一段正文。"
        self.assertEqual(clean_story_output(short_book), short_book)

    def test_cleanup_keeps_half_shrink_fuse(self):
        text = ("【已完结】\n" * 60) + "正文保留。\n\n第二段。"
        self.assertEqual(clean_story_output(text), text.strip())

    def test_mixed_latin_glitch_detected_outside_quotes_only(self):
        for text in (
            "他走进冷Lake宫…不对，是宁和宫。",
            "冷lake宫…不对，是宁和宫。",
            "她抬头看见冷Lake宫，愣住了。",
        ):
            with self.subTest(text=text):
                issues = story_content_issues(text)
                glitch = [i for i in issues if i["code"] == "mixed_latin_glitch"]
                self.assertEqual(len(glitch), 1)
                self.assertIn("疑似混入异常英文词元或中断纠错片段",
                              glitch[0]["message"])

        quoted = "「我住在冷Lake宫…不对，是宁和宫。」她说。"
        self.assertEqual(story_content_issues(quoted), [])
        self.assertFalse(validate_story_format("他走进冷Lake宫…不对，是宁和宫。")[1])

    def test_mixed_latin_glitch_allows_normal_modern_prose(self):
        for text in (
            "她把PPT备好，交给CEO和NPC看。",
            "她拿到了offer，考了A大，遇见英文名 John Smith。",
            "她穿着Dior外套，用Excel表，拿iPhone拍照，打开DeepSeek和AutoQuill。",
        ):
            with self.subTest(text=text):
                self.assertEqual(story_content_issues(text), [])


class TestMandatedOpeningAndLength(unittest.TestCase):
    RAW = "她把最后一张船票撕了，递给岸上的父亲。"

    def test_mandated_opening_text_and_issue(self):
        title = f"以「{self.RAW}」为开头写一篇微故事"
        self.assertEqual(mandated_opening_text(title), self.RAW)
        self.assertEqual(mandated_opening_text("写一个故事"), "")
        ok_story = "# 标题\n\n" + self.RAW + "我站在岸边。"
        self.assertIsNone(mandated_opening_issue(title, ok_story))
        bad = mandated_opening_issue(title, "我站在岸边。" + "正文。" * 100)
        self.assertIsNotNone(bad)
        self.assertEqual(bad["required"], self.RAW)
        self.assertIn(self.RAW, bad["reason"])
        self.assertIn(self.RAW, bad["feedback"])
        self.assertIsNone(mandated_opening_issue("以「好」为开头写故事", "随便写。"))

    def test_explicit_bounds_one_sided(self):
        self.assertEqual(explicit_range("写4000到5000字的故事"), (4000, 5000))
        cases = {
            "写一篇不超过800字的故事": (None, 800),
            "最多500字": (None, 500),
            "至多600字": (None, 600),
            "控制在1200字": (None, 1200),
            "500字以内": (None, 500),
            "800字以下": (None, 800),
            "不少于3000字": (3000, None),
            "至少2000字": (2000, None),
            "至少要1500字": (1500, None),
            "不低于1000字": (1000, None),
            "3000字以上": (3000, None),
            "1000字起步": (1000, None),
            "不少于1000字且不超过2000字": (1000, 2000),
        }
        for question, expected in cases.items():
            with self.subTest(question=question):
                self.assertEqual(explicit_bounds(question), expected)
        self.assertIsNone(explicit_bounds("写一个温柔的故事"))

    def test_explicit_range_issue_and_budget_support_one_sided(self):
        upper = explicit_range_issue("写500字以内的故事", "甲" * 600)
        self.assertEqual((upper["low"], upper["high"]), (None, 500))
        self.assertIn("不超过500", upper["reason"])
        self.assertIsNone(explicit_range_issue("写500字以内的故事", "甲" * 400))

        lower = explicit_range_issue("不少于800字", "甲" * 100)
        self.assertEqual((lower["low"], lower["high"]), (800, None))
        self.assertIn("不少于800", lower["reason"])
        self.assertIsNone(explicit_range_issue("不少于800字", "甲" * 900))

        upper_budget = budget_instruction("不超过800字")
        self.assertIn("本题总篇幅", upper_budget)
        self.assertIn("不超过800", upper_budget)
        lower_budget = budget_instruction("不少于3000字")
        self.assertIn("不少于3000", lower_budget)
        # 双边区间保持原提示
        both_budget = budget_instruction("写4000～5000字完整故事")
        self.assertIn("正文必须在4000～5000字符内", both_budget)
        self.assertIn("每节不另设最低字数", both_budget)

    def test_explicit_short_form_recognizes_one_sided_upper(self):
        self.assertTrue(is_explicit_short_form("写一篇500字以内的故事"))
        self.assertTrue(is_explicit_short_form("不超过800字"))
        self.assertFalse(is_explicit_short_form("不超过1000字"))
        self.assertFalse(is_explicit_short_form("不少于3000字"))
        self.assertFalse(is_explicit_short_form("请写10000字长篇故事"))


class TestWorkflowV61(unittest.TestCase):
    RAW = "她把最后一张船票撕了，递给岸上的父亲。"
    TITLE = "以「" + RAW + "」为开头写一篇微故事"

    def setUp(self):
        self.workflow = __import__("workflows.base", fromlist=["WorkflowBase"]).WorkflowBase()
        self.mode_patch = patch.object(config, "LLM_MODE", "api")
        self.mode_patch.start()
        self.addCleanup(self.mode_patch.stop)
        self.editor_patch = patch.object(story_config, "STORY_EDITOR_ENABLE", False)
        self.editor_patch.start()
        self.addCleanup(self.editor_patch.stop)

    def test_classic_revises_safe_draft_for_mandated_opening_within_budget(self):
        draft = "我先看见岸边的雾。" + "正文。" * 200
        revised = self.RAW + "我站在岸边。" + "正文。" * 200
        calls = []

        def generate(*args, **kwargs):
            calls.append(kwargs)
            return draft if len(calls) == 1 else revised

        with patch.object(self.workflow, "generate_story", side_effect=generate), \
             patch("core.originality.opening_copy_signals", return_value={"risky": False}):
            story, ok = self.workflow.generate_story_with_retry(
                self.TITLE, "参考", max_attempts=2)
        self.assertTrue(ok)
        self.assertEqual(story, revised)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["previous_story"], draft)
        self.assertIn(self.RAW, calls[1]["feedback"])

    def test_clean_revises_safe_draft_for_mandated_opening(self):
        draft = "我先看见岸边的雾。" + "正文。" * 200
        revised = self.RAW + "我站在岸边。" + "正文。" * 200
        with patch.object(story_config, "CLEAN_AUDIT_ENABLE", False), \
             patch.object(self.workflow, "generate_clean_story",
                          side_effect=[draft, revised]) as generate:
            story, audit = self.workflow.generate_clean_with_retry(
                self.TITLE, "参考", max_attempts=2)
        self.assertEqual(story, revised)
        self.assertTrue(audit["passed"])
        self.assertEqual(generate.call_args_list[1].kwargs["previous_story"], draft)
        self.assertIn(self.RAW, generate.call_args_list[1].kwargs["feedback"])

    def test_clean_unavailable_editor_verdict_is_incomplete(self):
        story = "她把信放回桌上，决定明天再来。" * 50
        with patch.object(story_config, "CLEAN_AUDIT_ENABLE", False), \
             patch.object(story_config, "STORY_EDITOR_ENABLE", True), \
             patch.object(self.workflow, "generate_clean_story",
                          return_value=story) as generate, \
             patch("core.story_editor.review_story",
                   return_value={"status": "unavailable", "passed": False,
                                 "issues": [], "reason": "无结果"}):
            got, audit = self.workflow.generate_clean_with_retry(
                "题目", "参考", max_attempts=3)
        self.assertEqual(got, story)
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["verdict"], "编辑复核未完成")
        generate.assert_called_once()

    def test_model_chain_is_thread_local_with_sync_compat(self):
        barrier = threading.Barrier(2)
        results = {}

        def worker(name, chain):
            self.workflow._set_last_story_model_chain(chain)
            barrier.wait()
            results[name] = (
                self.workflow._get_last_story_model_chain(),
                self.workflow._last_story_model_chain,
            )

        t1 = threading.Thread(target=worker, args=("a", {"model": "A"}))
        t2 = threading.Thread(target=worker, args=("b", {"model": "B"}))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(results["a"], ({"model": "A"}, {"model": "A"}))
        self.assertEqual(results["b"], ({"model": "B"}, {"model": "B"}))

        # 旧单线程调用方直接写属性仍然有效
        workflow2 = __import__("workflows.base", fromlist=["WorkflowBase"]).WorkflowBase()
        workflow2._last_story_model_chain = {"model": "legacy"}
        self.assertEqual(workflow2._get_last_story_model_chain(), {"model": "legacy"})
        self.assertEqual(workflow2._last_story_model_chain, {"model": "legacy"})


class TestAuthorRenderV61(unittest.TestCase):
    def test_signature_phrases_filter_meta_phrases_without_mutating_profile(self):
        phrases = [
            "我：……", "完结啦，记得点赞", "左下角点赞助力完结",
            "双击屏幕", "小三角点一下", "求个赞", "求关注", "普通台词。",
        ]
        profile = {"author": "测试作者", "signature": {
            "style": "短句白描",
            "signature_phrases": list(phrases),
        }}
        from applications.zhihu_story.author_profiler import render_style_section
        section = render_style_section(profile)
        self.assertIn("- 我：……", section)
        self.assertIn("- 普通台词。", section)
        for phrase in phrases[1:-1]:
            self.assertNotIn(phrase, section)
        # 渲染不改写内存/磁盘上的签名数据
        self.assertEqual(profile["signature"]["signature_phrases"], phrases)

    def test_missing_or_placeholder_optional_sections_are_omitted(self):
        profile = {"author": "旧作者", "signature": {
            "style": "短句白描",
            "voice_signature": "（未提炼）",
            "info_control": "",
            "satisfaction_mechanics": [],
            "chapter_hooks": [],
            "reader_promises": "（未提炼）",
            "signature_phrases": [],
            "taboo_list": [],
            "tension_conflicts": [],
        }}
        from applications.zhihu_story.author_profiler import render_style_section
        section = render_style_section(profile)
        self.assertIn("### 文风", section)
        self.assertIn("短句白描", section)
        self.assertNotIn("（未提炼）", section)
        for heading in ("### 叙述声口", "### 信息控制", "### 情绪与满足机制",
                        "### 段落与章节衔接", "### 读者承诺", "### 惯用句式",
                        "### 禁忌清单", "### 风格张力", "### 代表性片段"):
            self.assertNotIn(heading, section)

    def test_profile_prompts_remove_old_template_examples_but_keep_fields(self):
        from applications.zhihu_story.prompts import (
            AUTHOR_PROFILE_PROMPT,
            GENERAL_PROFILE_PROMPT,
        )
        for prompt in (AUTHOR_PROFILE_PROMPT, GENERAL_PROFILE_PROMPT):
            for old in ("打脸复仇爽点", "必在结尾留更", "每节章末钩子",
                        "章末钩子方式", "当众打脸", "每节章末"):
                self.assertNotIn(old, prompt)
        for field in ("voice_signature", "info_control", "satisfaction_mechanics",
                      "chapter_hooks", "reader_promises", "engagement_mechanics"):
            if field == "engagement_mechanics":
                self.assertIn(field, GENERAL_PROFILE_PROMPT)
            else:
                self.assertIn(field, AUTHOR_PROFILE_PROMPT)


if __name__ == "__main__":
    unittest.main()
