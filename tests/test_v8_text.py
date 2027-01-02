"""正文清洗、内容门禁与知乎排版共用规则的交界条件。"""
import unittest

from core import detectors, story_text, zhihu_format


class StoryReviewTests(unittest.TestCase):
    def test_multiline_dialogue_preserves_offsets_in_raw_text(self):
        text = "「前半句\r\n写作要求：不要超过二百字。」\r\n  写作要求：段落\r\n她问：\r\n"
        issues = story_text.story_content_issues(text)
        self.assertEqual([(item["code"], item["offset"]) for item in issues], [
            ("meta_heading", text.index("写作要求：段落")),
            ("unfinished_dialogue", text.index("她问：")),
        ])
        # 排版不能先改写不合格原文，掩盖诊断位置。
        self.assertEqual(zhihu_format.format_zhihu_story(text), story_text.fix_story_format(text))

    def test_same_line_dialogue_then_plan_and_delivery_menu(self):
        text = "第一行\n「格式自检：只是对白。」  用户要求我写故事。\n需要我帮你写番外吗？\n好的，帮我写！"
        issues = story_text.story_content_issues(text)
        self.assertEqual([(item["code"], item["offset"]) for item in issues], [
            ("meta_plan", text.index("用户要求")),
            ("assistant_tail", text.index("需要我")),
        ])
        self.assertEqual(story_text.clean_story_output(text), text.split("\n需要我")[0])

    def test_editor_payloads_keep_order_and_share_the_same_summary(self):
        report = '{"verdict":"pass","issues":[]}'
        text = f"「{report}」\n{report}\n写作计划：删掉这段。\n思考过程：先列提纲。\n他问："
        issues = story_text.story_content_issues(text)
        self.assertEqual([i["code"] for i in issues],
                         ["editor_payload", "meta_heading", "meta_heading", "unfinished_dialogue"])
        self.assertEqual(issues[0]["offset"], text.rindex(report))
        with self.assertRaises(story_text.StoryContentError) as error:
            story_text.ensure_story_content(text)
        score, ok, details = story_text.validate_story_format(text)
        self.assertEqual((score, ok), (0, False))
        self.assertEqual(error.exception.issues, issues)
        self.assertIn(details["内容"], str(error.exception))
        self.assertTrue(details["内容"].endswith("（另有 1 处）"))

    def test_theme_exemptions_and_example_priority(self):
        self.assertFalse(detectors.check_avoided_theme("阴湿男鬼和追妻火葬场。")["flagged"])
        self.assertFalse(detectors.check_avoided_theme("墓碑在他面前。")["flagged"])
        warning = detectors.check_avoided_theme("鬼魂、女鬼、鬼魂、太平间。")
        self.assertEqual(warning["categories"], ["funeral_career", "supernatural_horror"])
        self.assertEqual(warning["examples"], ["太平间", "女鬼", "鬼魂"])
        self.assertEqual(detectors.check_avoided_theme("鬼市里闹鬼。")["examples"], ["闹鬼"])


class StoryFormattingTests(unittest.TestCase):
    def test_only_model_output_cleanup_strips_titles(self):
        text = "（完结）【完结】《潮汐》\n【导语】引子：天还没亮。\n## **一**\n她推门。"
        self.assertEqual(story_text.clean_story_output(text), "天还没亮。\n## **一**\n她推门。")
        self.assertEqual(story_text.strip_structural_labels(text), text)
        short = "《潮汐》\n只剩一盏灯。"
        self.assertEqual(story_text.clean_story_output(short), short)

    def test_first_section_body_labels_and_short_fragments(self):
        raw = "【导语】天黑了。\n正文\n1\n正文：导语写得不好。\n（完）"
        self.assertEqual(story_text.strip_structural_labels(raw), "天黑了。\n\n1\n导语写得不好。")
        self.assertEqual(story_text.strip_structural_labels("正文：\n正文："), "正文：")
        self.assertEqual(story_text.strip_structural_labels("「正文：听好了。」\n（完）"),
                         "「正文：听好了。」\n（完）")

    def test_number_recovery_preserves_different_entry_conditions(self):
        bare = "9\n1\n2\n3"
        self.assertEqual(story_text.restore_bare_chapter_headings(bare), bare)
        self.assertEqual(story_text.restore_bare_chapter_headings("1\n她停下了。\n2\n3\n6"),
                         "## **1**\n她停下了。\n## **2**\n## **3**\n6")
        self.assertEqual(zhihu_format.normalize_chapter_headings("9\n01\n第2章\n3."), "9\n1\n2\n3")
        broken = "第一回\n第二回\n第四回\n第三回"
        self.assertEqual(zhihu_format.normalize_chapter_headings(broken), broken)

    def test_mixed_quotes_and_partial_lines(self):
        raw = "“对‘甲’说‘乙’。”\n“未完‘独立’\n「‘单’」\n”“错序‘好’"
        self.assertEqual(zhihu_format.convert_to_corner_quotes(raw),
                         "「对『甲』说『乙』。」\n“未完「独立」\n「『单』」\n”“错序「好」")

    def test_dash_quota_and_unclosed_dialogue(self):
        raw = "我——你——他——她——「——」———"
        self.assertEqual(zhihu_format.trim_excess_em_dashes(raw), "我——你——他——她，「——」，—")
        self.assertEqual(story_text.replace_em_dashes(raw), "我，你，他，她，「——」，—")
        text = "前——「她——『别——』\n他说——"
        self.assertEqual(story_text.replace_em_dashes(text), "前，「她——『别——』\n他说——")

    def test_newline_repair_respects_headings_lists_and_dialogue(self):
        raw = "说话的人，\n停住了。\n第一章\n，仍然如此。\n下雨了，\n「走吧。」\n- 一页纸，\n下一行。"
        expected = "说话的人，停住了。\n\n第一章\n\n，仍然如此。\n\n下雨了，\n\n「走吧。」\n\n- 一页纸，\n\n下一行。"
        self.assertEqual(zhihu_format.split_zhihu_paragraphs(raw), expected)
