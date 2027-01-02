# ============================================================
# tests/test_zhihu_workflow.py — 知乎工作流 DOM 化回归测试
#
# 核心约束：workflows/zhihu.py 必须完全走 browser_adapter 的
# DOM 语义接口，不得出现 pyautogui / 坐标 / OCR 主通道调用。
# （浏览器内的真实行为由浏览器测试覆盖，这里防 Python 侧退化。）
#
# 运行：python -m unittest discover -s tests -v
# ============================================================

import inspect
import unittest
from unittest import mock


class TestZhihuWorkflowDomOnly(unittest.TestCase):
    """workflow 必须与物理鼠标/坐标/OCR 解绑。"""

    def test_no_pyautogui_in_workflow(self):
        with open("workflows/zhihu.py", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("pyautogui", src)
        self.assertNotIn("import pyautogui", src)

    def test_no_coordinate_clicks(self):
        with open("workflows/zhihu.py", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("click_x", src)
        self.assertNotIn("click_y", src)

    def test_imports_browser_adapter_only(self):
        with open("workflows/zhihu.py", encoding="utf-8") as f:
            src = f.read()
        # 允许 get_browser；workflow 不允许出现任何桌面/OCR 通道代码
        self.assertIn("get_browser", src)
        self.assertNotIn("desktop_utils", src)
        self.assertNotIn("ocr_utils", src)

    def test_no_uia_ocr_fallback(self):
        # ★ V4.0.2：UIA/OCR 屏幕降级通道已移除，workflow 纯 DOM
        with open("workflows/zhihu.py", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("_extract_answer_with_fallback", src)
        self.assertNotIn("UiaAnswerExtractor", src)
        self.assertNotIn("OcrAnswerExtractor", src)
        self.assertNotIn("FallbackAnswerExtractor", src)
        self.assertNotIn("load_coords", src)


def _page(*answers):
    browser = mock.Mock()
    browser.page.url = "https://www.zhihu.com/question/10001"
    browser.check_answerable.return_value = (True, "")
    browser.get_primary_answer.side_effect = answers
    return browser


def _answer(likes=500, text="故事" * 1500):
    return {"title": "故事标题", "answer": text, "footer": {"likes": likes}}


class TestMaterialLikesGate(unittest.TestCase):
    """点赞门槛共享判定（batch 与 single 同源）。"""

    @classmethod
    def setUpClass(cls):
        from workflows.zhihu import ZhihuWorkflow
        cls.wf = ZhihuWorkflow()

    def test_gate_disabled_passes_all(self):
        from config import story
        orig = story.ENABLE_MATERIAL_LIKES_GATE
        try:
            story.ENABLE_MATERIAL_LIKES_GATE = False
            ok, _ = self.wf._material_likes_pass(0, 200)
            self.assertTrue(ok)
            ok, _ = self.wf._material_likes_pass(None, 200)
            self.assertTrue(ok)
        finally:
            story.ENABLE_MATERIAL_LIKES_GATE = orig

    def test_below_minimum_rejected(self):
        from config import story
        orig = story.ENABLE_MATERIAL_LIKES_GATE
        try:
            story.ENABLE_MATERIAL_LIKES_GATE = True
            ok, reason = self.wf._material_likes_pass(100, 200)
            self.assertFalse(ok)
            self.assertIn("100 < 200", reason)
        finally:
            story.ENABLE_MATERIAL_LIKES_GATE = orig

    def test_at_or_above_minimum_passes(self):
        from config import story
        orig = story.ENABLE_MATERIAL_LIKES_GATE
        try:
            story.ENABLE_MATERIAL_LIKES_GATE = True
            ok, _ = self.wf._material_likes_pass(200, 200)
            self.assertTrue(ok)
            ok, _ = self.wf._material_likes_pass(1089, 200)
            self.assertTrue(ok)
        finally:
            story.ENABLE_MATERIAL_LIKES_GATE = orig

    def test_unknown_likes_follows_policy(self):
        from config import story
        orig_gate = story.ENABLE_MATERIAL_LIKES_GATE
        orig_policy = story.MATERIAL_UNKNOWN_LIKES_POLICY
        try:
            story.ENABLE_MATERIAL_LIKES_GATE = True
            story.MATERIAL_UNKNOWN_LIKES_POLICY = "drop"
            ok, reason = self.wf._material_likes_pass(None, 200)
            self.assertFalse(ok)
            self.assertIn("drop", reason)
            story.MATERIAL_UNKNOWN_LIKES_POLICY = "keep"
            ok, reason = self.wf._material_likes_pass(None, 200)
            self.assertTrue(ok)
            self.assertIn("keep", reason)
        finally:
            story.ENABLE_MATERIAL_LIKES_GATE = orig_gate
            story.MATERIAL_UNKNOWN_LIKES_POLICY = orig_policy

    def test_extract_content_applies_gate(self):
        from config import story
        browser = _page(_answer(5), _answer(600))
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch.object(self.wf, "select_topic") as retry, \
                mock.patch.object(story, "ENABLE_MATERIAL_LIKES_GATE", True), \
                mock.patch.object(story, "MATERIAL_MIN_LIKES", 200), \
                mock.patch("core.reference_corpus.record_zhihu_reference") as save:
            actual = self.wf.extract_content(fast_mode=True)
        self.assertEqual(actual[2]["likes"], 600)
        retry.assert_called_once()
        save.assert_called_once()
        self.assertEqual(save.call_args.kwargs["footer"]["likes"], 600)

    def test_batch_collection_applies_gate(self):
        from config import story
        browser = _page()
        q = {"href": browser.page.url, "title": "你见过最离奇的事是什么"}
        browser.get_recommend_questions.return_value = [q]
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch.object(story, "MAX_TOTAL_ATTEMPTS", 1), \
                mock.patch("core.topic_ledger.is_published", return_value=False), \
                mock.patch.object(self.wf, "_extract_batch_parallel", return_value=[{
                    "q": q, "can_answer": True, **_answer(1)}]), \
                mock.patch("core.topic_selector.verify_question_answers",
                           return_value={"verified": False, "reject_reason": "likes"}) as verify:
            self.assertEqual(self.wf.collect_materials_batch(1), [])
        self.assertEqual(verify.call_args.kwargs["min_likes"], story.MATERIAL_MIN_LIKES)
        self.assertEqual(verify.call_args.kwargs["min_answer_length"], story.MIN_ANSWER_LENGTH)

    def test_degradation_log_counts_gate_rejects(self):
        from config import story
        browser = _page(_answer(1), _answer(1))
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch.object(self.wf, "select_topic"), \
                mock.patch.multiple(story, MAX_TOPIC_RETRY=1, ENABLE_MATERIAL_LIKES_GATE=True, MATERIAL_MIN_LIKES=200), \
                self.assertLogs("workflows.zhihu", level="WARNING") as logs, \
                self.assertRaisesRegex(RuntimeError, "2 个候选被点赞门槛拒绝"):
            self.wf.extract_content(fast_mode=True)
        self.assertIn("2 次被点赞门槛拒绝", "\n".join(logs.output))


class TestParallelExtract(unittest.TestCase):
    """V4.2.1 并行选题+提取：一批候选并行打开提取，取最优合格者。"""

    @classmethod
    def setUpClass(cls):
        from workflows.zhihu import ZhihuWorkflow
        cls.wf = ZhihuWorkflow()

    def test_config_constant_exists(self):
        from config.story import PARALLEL_EXTRACT_LIMIT
        self.assertGreaterEqual(PARALLEL_EXTRACT_LIMIT, 2)
        # __all__ 导出（config 包 re-export 依赖）
        from config.story import __all__
        self.assertIn("PARALLEL_EXTRACT_LIMIT", __all__)

    def test_select_batch_opens_no_pages(self):
        from core import topic_selector
        browser = mock.Mock()
        initial = [{"qid": "1"}, {"qid": "2"}]
        recalled = {"live": initial}
        with mock.patch.object(topic_selector, "recall_candidates", return_value=recalled) as recall, \
                mock.patch.object(topic_selector, "allocate_verify_batch", return_value=initial) as allocate:
            self.assertEqual(self.wf._select_batch(browser, count=1), initial[:1])
        recall.assert_called_once()
        allocate.assert_called_once_with(recalled, count=1)
        self.assertFalse(browser.mock_calls, "分配阶段不能打开问题页或创建额外标签")

    def test_select_batch_filters_and_ranks(self):
        from config import story
        from core import topic_selector, topic_ledger
        browser = mock.Mock()
        browser.get_recommend_questions.return_value = [
            {"qid": "11", "title": "已答", "have_answer": True},
            {"qid": "12", "title": "普通", "followers": 10000},
            {"qid": "13", "title": "低分热门", "is_hot": True, "followers": 2},
            {"qid": "14", "title": "高分热门", "is_hot": True, "followers": 900},
            {"qid": "14", "title": "重复的题", "is_hot": True, "followers": 2},
        ]
        with mock.patch.object(topic_selector, "recall_candidates", return_value={"live": [{"qid": "11"}]}), \
                mock.patch.object(topic_ledger, "is_published", return_value=False), \
                mock.patch.object(story, "MAX_SELECT_SCREENS", 1):
            batch = self.wf._select_batch(browser, count=3)
        self.assertEqual([q["qid"] for q in batch], ["14", "13", "12"])
        self.assertEqual(batch[0]["title"], "高分热门")
        browser.scroll_feed.assert_called_once_with()
        browser.open_question.assert_not_called()

    def test_extract_batch_parallel_uses_shared_context(self):
        browser = _page(_answer())
        browser.get_visible_answers = None
        page = browser.context.new_page.return_value
        q = dict(title="问题", href=browser.page.url)
        result = self.wf._extract_batch_parallel(browser, [q])
        page.goto.assert_called_once_with(q["href"], wait_until="domcontentloaded", timeout=mock.ANY)
        self.assertEqual(browser.switch_page.call_args_list, [mock.call(page), mock.call(browser.page)])
        browser.get_primary_answer.assert_called_once_with(min_length=1)
        self.assertEqual(result[0]["answer"], _answer()["answer"])
        page.close.assert_called_once()

    def test_extract_batch_parallel_isolates_failures(self):
        browser = _page(_answer())
        first, second, third = mock.Mock(), mock.Mock(), mock.Mock()
        first.goto.side_effect = TimeoutError("打开失败")
        browser.context.new_page.side_effect = [first, second, third]
        browser.check_answerable.side_effect = [ValueError("加载失败"), (True, "")]
        browser.get_visible_answers = None
        questions = [dict(title="故事", href=str(i)) for i in range(3)]
        result = self.wf._extract_batch_parallel(browser, questions)
        self.assertEqual([r["can_answer"] for r in result], [False, True])
        self.assertTrue(result[0]["extract_failed"])
        for page in (first, second, third):
            page.close.assert_called_once()
        browser.switch_page.assert_called_with(browser.page)

    def test_extract_auto_parallel_uses_verify_and_single_select(self):
        from config import story
        browser = _page()
        q = {"title": "标题", "href": browser.page.url}
        attempted = set()
        def select(items, **kwargs):
            return items[0], {"decision_mode": "explore"}
        with mock.patch.object(self.wf, "_select_batch", return_value=[q, q]), \
                mock.patch.object(self.wf, "_extract_batch_parallel", return_value=[{
                    "q": q, "can_answer": True, **_answer()}]) as extract, \
                mock.patch.object(story, "TOPIC_MIN_VERIFIED_POOL", 1), \
                mock.patch("core.topic_selector.verify_question_answers",
                           return_value={"verified": True, "verification": {}, **_answer()}) as verify, \
                mock.patch("core.topic_selector.select_best_verified", side_effect=select) as choose, \
                mock.patch("core.topic_selector.load_recent_decision_modes", return_value=[]), \
                mock.patch("core.topic_selector.load_recent_fingerprints", return_value=[]), \
                mock.patch("core.topic_selector.record_topic_decision") as record:
            result = self.wf._extract_auto_parallel(browser, attempted)
        self.assertEqual(result[3], q["href"])
        self.assertEqual(attempted, {q["href"]})
        extract.assert_called_once_with(browser, [q])
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(choose.call_count, 1)
        self.assertTrue(record.call_args.kwargs["candidate_logs"][0]["selected"])

    def test_extract_content_parallel_branch_keeps_serial_path(self):
        browser = _page(_answer())
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch.object(self.wf, "_parallel_selection_enabled", return_value=True), \
                mock.patch.object(self.wf, "_extract_auto_parallel", return_value=("选题", "答", {}, "url", 0)) as run, \
                mock.patch("core.topic_ledger.load_seen_urls", return_value={"已写"}), \
                mock.patch("core.reference_corpus.record_zhihu_reference"):
            self.assertEqual(self.wf.extract_content()[0], "选题")
            self.assertEqual(self.wf.extract_content(fast_mode=True)[0], "故事标题")
        run.assert_called_once_with(browser, {"已写"}, attempt=0)
        browser.check_answerable.assert_called_once()
        browser.get_primary_answer.assert_called_once()

    def test_batch_collection_uses_parallel_extract(self):
        from config import story
        browser = _page()
        qs = [dict(href=f"https://www.zhihu.com/question/{k}", title=f"你经历过什么故事{k}") for k in (100, 200)]
        browser.get_recommend_questions.return_value = [qs[0], *qs]
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch.multiple(story, MAX_TOTAL_ATTEMPTS=2, BATCH_QUESTIONS_PER_PAGE=8), \
                mock.patch("core.topic_ledger.is_published", return_value=False), \
                mock.patch.object(self.wf, "_extract_batch_parallel", return_value=[
                    {"q": q, "can_answer": True, "answer": q["title"]} for q in qs]) as extract, \
                mock.patch("core.topic_selector.verify_question_answers", return_value={
                    "verified": True, "verification": {"topics": ["小说"]}, **_answer()}):
            result = self.wf.collect_materials_batch(5)
        extract.assert_called_once_with(browser, qs)
        self.assertEqual([m["index"] for m in result], [1, 2])
        self.assertEqual([m["url"] for m in result], [q["href"] for q in qs])
        self.assertEqual(result[1]["topic_meta"]["q_topics"], ["小说"])


class TestZhihuWorkflowSemantics(unittest.TestCase):
    """workflow 各步骤的 DOM 语义接线。"""

    @classmethod
    def setUpClass(cls):
        from workflows.zhihu import ZhihuWorkflow
        cls.wf = ZhihuWorkflow()

    def _src(self, method_name):
        return inspect.getsource(getattr(self.wf, method_name))

    def test_init_reads_author_profile_config(self):
        from config import story
        # self.author 必须来自 config.story.AUTHOR_PROFILE（作者技能注入开关）
        self.assertEqual(self.wf.author, story.AUTHOR_PROFILE or None)

    def test_select_topic_requires_login_and_scans(self):
        src = self._src("select_topic")
        self.assertIn("_require_login", src)
        self.assertIn("_select_auto", src)
        self.assertIn("_select_manual", src)
        login_src = self._src("_require_login")
        self.assertIn("is_logged_in", login_src)

    def test_scan_recommend_surfaces_login_expiry(self):
        """候选页被 302 到登录页 → 立刻抛「登录态失效」，不再空转两轮重试。

        2026-09-23 用户实测：日志只说「候选页 DOM 解析为空（登录态/网络/
        页面结构，可重试）」，真正原因却是会话已登出——模糊话让人白撞两轮。
        """
        import types
        wf = self.wf

        class _B:
            def __init__(self):
                self.page = types.SimpleNamespace(
                    url="https://www.zhihu.com/signin?next=%2F")
                self.opened = 0

            def open_recommend_page(self, url=None):
                self.opened += 1

            def get_recommend_questions(self, max_cards=40):
                return []

        b = _B()
        with self.assertRaises(RuntimeError) as cm:
            wf._scan_recommend(b)
        self.assertIn("登录态失效", str(cm.exception))
        self.assertIn("重新登录知乎", str(cm.exception))
        self.assertEqual(b.opened, 1)        # 一轮就定性，不再重试

    def test_auto_select_uses_dom_score_and_open_question(self):
        src = self._src("_select_auto")
        self.assertIn("open_question", src)
        scan_src = self._src("_scan_recommend")
        self.assertIn("_dom_score", scan_src)
        self.assertIn("get_recommend_questions", scan_src)

    def test_publish_forces_fresh_navigation(self):
        # 发布前必须强制 goto（生成耗时长，页面可能漂移）；幂等跳过
        # 只属于提取环节的重进
        src = self._src("publish")
        self.assertIn('open_question(url, force=True)', src)

    def test_pick_best_never_falls_back_to_unfiltered(self):
        # ★ 线上翻车回归：筛选为空时曾回退未筛选列表按分数选，
        #   导致选到「美伊战争」这类非故事话题。现在必须返回 None。
        src = self._src("_pick_best")
        self.assertIn("return None", src)
        self.assertNotIn("candidates = all_questions", src)
        self.assertNotIn("best = all_questions[0]", src)
        self.assertNotIn("best = hot_questions[0]", src)

    def test_auto_select_scrolls_when_filter_empty_then_raises(self):
        # 筛选为空 → 滚动扩池重扫（MAX_SELECT_SCREENS 屏）→ 仍空报错
        src = self._src("_select_auto")
        self.assertIn("MAX_SELECT_SCREENS", src)
        self.assertIn("scroll_feed", src)
        self.assertIn("RuntimeError", src)
        self.assertIn("manual", src)   # 报错信息指引手动模式

    def test_dom_score_formula(self):
        from workflows.zhihu import ZhihuWorkflow
        # likes×(comments+1)，热度 ×2
        self.assertEqual(ZhihuWorkflow._dom_score({"likes": 100, "comments": 4}),
                         500)
        self.assertEqual(
            ZhihuWorkflow._dom_score({"likes": 100, "comments": 4, "is_hot": True}),
            1000)

    def test_dom_score_supports_creator_page_signals(self):
        # 创作中心推荐页无赞/评，用 关注×（回答+1） 自适应评分
        from workflows.zhihu import ZhihuWorkflow
        self.assertEqual(
            ZhihuWorkflow._dom_score({"followers": 11000, "answers": 3988}),
            11000 * 3989)
        self.assertEqual(ZhihuWorkflow._dom_score({}), 0)

    def test_select_topic_branches_three_sources(self):
        # 选题来源三分支：custom → _select_custom；否则 auto/manual
        src = self._src("select_topic")
        self.assertIn('QUESTION_SOURCE == "custom"', src)
        self.assertIn("_select_custom", src)
        self.assertIn("_select_auto", src)
        self.assertIn("_select_manual", src)

    def test_select_custom_validates_url(self):
        # 自选问题：跳过选题，URL 无效则明确报错（绝不静默回退选题）
        src = self._src("_select_custom")
        self.assertIn("normalize_question_url", src)
        self.assertIn("RuntimeError", src)
        self.assertIn("open_question", src)
        self.assertNotIn("_scan_recommend", src)

    def test_source_url_follows_question_source(self):
        # 候选池 URL 跟随设置：invited → 邀请回答页，否则推荐页
        src = self._src("_source_url")
        self.assertIn("ZHIHU_INVITED_URL", src)
        self.assertIn("ZHIHU_RECOMMEND_URL", src)
        self.assertIn('QUESTION_SOURCE == "invited"', src)

    def test_scan_recommend_accepts_source_url(self):
        # 候选页扫描必须支持传入来源 URL（邀请回答页复用同一解析 JS）
        src = self._src("_scan_recommend")
        self.assertIn("url=None", src)
        self.assertIn("open_recommend_page(url)", src)

    def test_auto_manual_select_use_source_url(self):
        # 自动/手动选题都从设置里的候选池扫描（默认推荐话题）
        for method in ("_select_auto", "_select_manual"):
            src = self._src(method)
            self.assertIn("_source_url()", src)

    def test_batch_follows_question_source(self):
        # 批量采集跟随选题来源；custom（自选问题）仅单篇，回退推荐页
        src = self._src("collect_materials_batch")
        self.assertIn("QUESTION_SOURCE", src)
        self.assertIn('QUESTION_SOURCE == "custom"', src)
        self.assertIn("_source_url()", src)
        self.assertIn("ZHIHU_RECOMMEND_URL", src)

    def test_extract_uses_check_answerable_and_dom_extract(self):
        browser = _page(_answer())
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch("core.reference_corpus.record_zhihu_reference"):
            result = self.wf.extract_content(fast_mode=True)
        self.assertEqual(result[-1], browser.page.url)
        browser.check_answerable.assert_called_once()
        browser.get_primary_answer.assert_called_once_with(min_length=1)

    def test_extract_no_fallback_after_retry_exhausted(self):
        from config import story
        browser = _page()
        browser.check_answerable.return_value = (False, "无法回答")
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch.object(story, "MAX_TOPIC_RETRY", 2), \
                mock.patch.object(self.wf, "select_topic") as select, \
                mock.patch.object(self.wf, "_record_unanswerable_if_permanent"), \
                self.assertRaisesRegex(RuntimeError, "重试 3 次"):
            self.wf.extract_content(fast_mode=True)
        self.assertEqual(select.call_count, 2)
        browser.get_primary_answer.assert_not_called()

    def test_extract_retopics_on_short_answer(self):
        from config import story
        browser = _page(_answer(text="短回答"), _answer(text="长一些的参考"))
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch.multiple(story, MAX_TOPIC_RETRY=1, MIN_ANSWER_LENGTH=5, EXTRACT_ADAPTIVE_RELAX=False), \
                mock.patch.object(self.wf, "select_topic") as select, \
                mock.patch("core.reference_corpus.record_zhihu_reference"):
            self.assertEqual(self.wf.extract_content(fast_mode=True)[1], "长一些的参考")
        select.assert_called_once()

    def test_extract_retopic_excludes_attempted(self):
        browser = _page(_answer(text=""), _answer())
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch.object(self.wf, "select_topic") as select, \
                mock.patch("core.reference_corpus.record_zhihu_reference"):
            self.wf.extract_content(fast_mode=True, extra_avoid={"之前的问题"})
        select.assert_called_once_with(avoid={browser.page.url, "之前的问题"})

    def test_select_topic_passes_avoid_down(self):
        # select_topic 的 avoid 必须传递到 auto/manual 两条分支
        src = self._src("select_topic")
        self.assertIn("_select_auto(browser, avoid=avoid)", src)
        self.assertIn("_select_manual(browser, avoid=avoid)", src)

    def test_auto_select_excludes_avoided_in_expansion(self):
        # 扩池滚动时的新卡片也要排除已尝试（防滚动后重选同一题）
        src = self._src("_select_auto")
        self.assertIn("q.get(\"href\") not in avoid", src)
        self.assertIn("_pick_best(all_qs, hot_qs, normal_qs, avoid)", src)

    def test_pick_best_excludes_avoided(self):
        # _pick_best 必须过滤 avoid（行为级验证）
        from config import story
        orig = story.ENABLE_STORY_FILTER
        try:
            story.ENABLE_STORY_FILTER = False
            qs = [
                {"title": "A", "href": "/a", "score": 100,
                 "is_hot": True, "is_story": True},
                {"title": "B", "href": "/b", "score": 50,
                 "is_hot": True, "is_story": True},
            ]
            best = self.wf._pick_best(qs, qs, [], avoid={"/a"})
            self.assertEqual(best["href"], "/b")
            # 全部尝试过 → None（由调用方明确报错，不再死循环）
            self.assertIsNone(
                self.wf._pick_best(qs, qs, [], avoid={"/a", "/b"}))
        finally:
            story.ENABLE_STORY_FILTER = orig

    def test_topic_retry_default_is_five(self):
        # 用户需求：选题重试 3 → 5（总尝试 6 次）
        from config import story
        self.assertEqual(story.MAX_TOPIC_RETRY, 5)

    def test_extract_returns_final_url_for_publish(self):
        browser = _page(_answer())
        browser.check_answerable.side_effect = [(False, "已回答"), (True, "")]
        final_url = "https://www.zhihu.com/question/20002"
        def select(avoid):
            self.assertIn(browser.page.url, avoid)
            browser.page.url = final_url + "/answer/333"
        with mock.patch.object(self.wf, "_browser", return_value=browser), \
                mock.patch.object(self.wf, "select_topic", side_effect=select), \
                mock.patch.object(self.wf, "_record_unanswerable_if_permanent"), \
                mock.patch("core.reference_corpus.record_zhihu_reference") as record:
            self.assertEqual(self.wf.extract_content(fast_mode=True)[-1], final_url)
        self.assertEqual(record.call_args.kwargs["url"], final_url)

    def test_run_single_uses_extracted_url_not_initial(self):
        from workflows.base import WorkflowBase
        workflow = WorkflowBase()
        with mock.patch.multiple(
            workflow, select_topic=mock.Mock(return_value="initial"),
            extract_content=mock.Mock(return_value=("题", "素材", {}, "final")),
            maybe_checkin_interact=mock.Mock(), generate_story_with_retry=mock.Mock(return_value=("稿件", True)),
            save_story_file=mock.Mock(return_value="draft.md"), publish=mock.Mock(),
        ), mock.patch("core.feedback_loop.record_story_published"):
            self.assertTrue(workflow.run_single())
            workflow.select_topic.assert_called_once()
            workflow.publish.assert_called_once_with("稿件", "题", "final", "draft.md")

    def test_run_single_saves_draft_before_pass_decision(self):
        from workflows.base import WorkflowBase

        wf = WorkflowBase()
        events = []
        def save(story):
            events.append(("save", story))
            return "draft.md"

        with mock.patch.multiple(
            wf, _classic_material=mock.Mock(return_value=("题", "素材", {}, "最终网址")),
            maybe_checkin_interact=mock.Mock(), generate_story_with_retry=mock.Mock(return_value=("废稿", False)),
            save_story_file=save, publish=mock.Mock(),
        ):
            self.assertFalse(wf.run_single(on_story=lambda *args: events.append(args)))
            wf.generate_story_with_retry.assert_called_once_with("题", "素材")
            wf.publish.assert_not_called()
        self.assertEqual(events, [("save", "废稿"), ("废稿", "draft.md")])

    def test_run_single_publish_reuses_saved_md_path(self):
        from workflows.base import WorkflowBase

        wf = WorkflowBase()
        with mock.patch.multiple(
            wf, _classic_material=mock.Mock(return_value=("题", "素材", {}, "最终网址")),
            maybe_checkin_interact=mock.Mock(), generate_story_with_retry=mock.Mock(return_value=("成稿", True)),
            save_story_file=mock.Mock(return_value="draft.md"), publish=mock.Mock(),
            _record_diversity=mock.Mock(), _record_feedback=mock.Mock(),
        ):
            self.assertTrue(wf.run_single())
            wf.save_story_file.assert_called_once_with("成稿")
            wf.publish.assert_called_once_with("成稿", "题", "最终网址", "draft.md")

    def test_publish_uses_editor_write_channel(self):
        src = self._src("publish")
        # 主通道：编辑器直接写入故事全文（可验证的可靠通道）
        self.assertIn("publish_story", src)
        # 不做导入上传：上传 API 全 200 但服务端草稿不更新，不可靠
        self.assertNotIn("import_document", src)
        self.assertNotIn("set_input_files", src)
        # 保存确认走服务端草稿 API（前端 toast 在程序化写入后不可靠）
        self.assertNotIn("wait_draft_save", src)
        self.assertIn("save_story_file", src)

    def test_publish_has_no_trailing_reload(self):
        # 发布成功后不再 reload 收尾：多余页面加载对用户观感就是
        # 「又跳了一下」，且破坏验收时的编辑器态
        src = self._src("publish")
        self.assertNotIn("page.reload", src)

    def test_collect_uses_tabs_not_middle_click(self):
        # 批量采集并行化后：新开 tab 的职责在 _extract_batch_parallel
        # （共享 context 多 page），collect 只调度并行提取 + JS 滚动
        par = self._src("_extract_batch_parallel")
        self.assertIn("context.new_page", par)  # 新开 tab（共享 context）
        self.assertIn("switch_page", par)
        src = self._src("collect_materials_batch")
        self.assertIn("_extract_batch_parallel", src)
        self.assertIn("scroll_feed", src)      # JS 滚动
        self.assertNotIn("pagedown", src.lower())
        self.assertNotIn("hotkey", src.lower())
        self.assertNotIn("pyautogui", src)


class TestAuthorInjectionInBase(unittest.TestCase):
    """作者技能注入必须贯穿基类全部生成路径。"""

    def _src(self, method_name):
        from workflows.base import WorkflowBase
        return inspect.getsource(getattr(WorkflowBase, method_name))

    def test_generate_api_passes_author(self):
        src = self._src("_generate_api")
        self.assertIn('author = getattr(self, "author", None)', src)
        self.assertIn("author=author", src)

    def test_web_short_form_injects_author_profile(self):
        src = self._src("_generate_web_short_form")
        self.assertIn("author_profile", src)
        self.assertIn("_load_author_profile_or_none", src)

    def _api_input(self, retry):
        from workflows.base import WorkflowBase

        workflow = WorkflowBase()
        workflow.author = "测试作者"
        recipe = {"genre": "测试题材"}
        mat = {"index": 1, "title": "题", "answer": "素材", "recipe": recipe}
        noop = lambda *_: None
        with mock.patch("story_generation.generate_story_parallel", return_value=None) as generate, \
                mock.patch("rich_progress.create_rich_progress", return_value=(None, None, None)):
            if retry:
                workflow._batch_retry_api([mat], [], noop, noop)
            else:
                workflow._batch_generate_api([mat], noop, noop)
        generate.assert_called_once_with("题", "素材", 1, mock.ANY, recipe=recipe, author="测试作者")

    def test_batch_generate_api_passes_author(self):
        self._api_input(False)

    def test_batch_retry_api_passes_author(self):
        self._api_input(True)

    def test_batch_web_serial_injects_author_profile(self):
        # DOM 化后批量生成统一走串行（旧并行已随 OCR 栈移除）；
        # 作者注入经由 _generate_web → _generate_web_short_form 链路
        src = self._src("_batch_generate_web_serial")
        self.assertIn("_generate_web", src)


if __name__ == "__main__":
    unittest.main()
