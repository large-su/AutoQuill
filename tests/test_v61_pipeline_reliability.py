# -*- coding: utf-8 -*-
"""AutoQuill v6.1.0 Batch B 回归测试：

- 首答互动 DOM 数字解析 / 推荐标题长度放宽
- 问题池筛选兼容缺 index + 评分结构化校验
- 并行提取页面泄漏 / 批量与纯净去重 / run_batch index 补齐
- 并发批量归属透传 + 自适应并发 + 进度更新
- 每日反馈刷新 attach_snapshot_rows 批量 O(N) 入账
"""

import json
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import config
import core.feedback_loop as fb
import story_scoring
from applications.zhihu_story import browser_utils
from workflows.base import WorkflowBase
from workflows.workflow_batch import BatchGenerationMixin
from workflows.zhihu import ZhihuWorkflow


class BrowserUtilsV61Test(unittest.TestCase):
    def test_primary_answer_js_uses_parse_num_and_keeps_fields(self):
        js = browser_utils._PRIMARY_ANSWER_JS
        self.assertIn("parseNum", js)
        self.assertIn("万", js)
        self.assertIn("Math.round", js)
        self.assertIn("1e4", js)
        for field in ("likes", "comments", "collects", "hearts",
                      "publish_time", "answer_url"):
            self.assertIn(field, js)
        self.assertIn("条评论", js)

    def test_recommend_title_slice_widened_to_120(self):
        js = browser_utils._RECOMMEND_QUESTIONS_JS
        self.assertIn("title.slice(0, 120)", js)
        self.assertNotIn("title.slice(0, 60)", js)

    def test_scripts_remain_balanced(self):
        for js in (browser_utils._PRIMARY_ANSWER_JS,
                   browser_utils._RECOMMEND_QUESTIONS_JS):
            self.assertEqual(js.count("{"), js.count("}"))
            self.assertEqual(js.count("("), js.count(")"))


class QuestionPoolScreenV61Test(unittest.TestCase):
    def _screen(self, candidates, reply):
        captured = {}

        def fake_call(prompt, **kwargs):
            captured["prompt"] = prompt
            return reply, 1.0, None

        with mock.patch.object(config, "LLM_MODE", "api"), \
                mock.patch.object(story_scoring, "resolve_kb_llm_config",
                                  return_value=("k", "u", "m", {})), \
                mock.patch.object(story_scoring, "call_llm_non_streaming",
                                  side_effect=fake_call):
            out = story_scoring.screen_question_pool(candidates)
        return out, captured

    def test_preview_title_truncated_to_120(self):
        title = "甲" * 120 + "乙" * 30
        reply = json.dumps({
            "items": [{"index": 1, "keep": True, "score": 8}],
            "best_index": 1,
        })
        out, captured = self._screen(
            [{"index": 1, "title": title, "answer": "a"}], reply)
        self.assertEqual(len(out), 1)
        self.assertIn("甲" * 120, captured["prompt"])
        self.assertNotIn("乙", captured["prompt"])

    def test_missing_index_falls_back_to_one_based_position(self):
        cands = [
            {"title": "问题A", "answer": "a"},
            {"title": "问题B", "answer": "b"},
        ]
        reply = json.dumps({
            "items": [
                {"index": 1, "keep": True, "score": 7},
                {"index": 2, "keep": True, "score": 9},
            ],
            "best_index": 2,
        })
        out, captured = self._screen(cands, reply)
        self.assertEqual([c["index"] for c in cands], [1, 2])
        self.assertEqual([c["index"] for c in out], [2, 1])
        self.assertIn("[1]", captured["prompt"])
        self.assertIn("[2]", captured["prompt"])


class ScoreStoriesV61Test(unittest.TestCase):
    def _score(self, stories, reply_json):
        def fake_call(*args, **kwargs):
            return reply_json, 0.1, None

        with mock.patch.object(config, "LLM_MODE", "api"), \
                mock.patch.object(story_scoring, "resolve_kb_llm_config",
                                  return_value=("k", "u", "m", {})), \
                mock.patch.object(story_scoring, "call_llm_non_streaming",
                                  side_effect=fake_call):
            return story_scoring.score_stories(stories)

    def test_normalizes_index_dimensions_and_recomputes_total(self):
        stories = [
            {"index": i, "title": f"题{i}", "story": "正文" * 200}
            for i in (1, 2, 3)
        ]
        raw = [
            {"index": "1", "hook": "8", "plot": 7.6, "emotion": 0,
             "authenticity": 20, "ending": 5, "format": "6",
             "total": "999", "comment": "首条有效"},
            {"index": 1, "hook": 10, "plot": 10, "emotion": 10,
             "authenticity": 10, "ending": 10, "format": 10,
             "total": 60, "comment": "重复索引忽略"},
            {"index": 99, "hook": 1, "plot": 1, "emotion": 1,
             "authenticity": 1, "ending": 1, "format": 1,
             "total": 6, "comment": "越界忽略"},
            {"index": 2, "hook": 8, "plot": 7, "emotion": 6,
             "authenticity": 5, "ending": 4, "format": "bad",
             "total": "abc", "comment": "缺维度非法总分"},
            {"index": 3, "hook": 8, "plot": 7, "emotion": 6,
             "authenticity": 5, "ending": 4,
             "total": "42", "comment": "缺维度合法总分"},
        ]
        out = self._score(stories, json.dumps(raw, ensure_ascii=False))
        by_idx = {item["index"]: item for item in out}
        self.assertAlmostEqual(by_idx[1]["score"], 37.6)
        self.assertEqual(by_idx[1]["score_detail"]["开头冲击力"], 8)
        self.assertEqual(by_idx[1]["score_detail"]["真实感"], 10)
        self.assertEqual(by_idx[1]["score_comment"], "首条有效")
        self.assertEqual(by_idx[2]["score"], 0)
        self.assertEqual(by_idx[3]["score"], 42)
        self.assertEqual([item["index"] for item in out], [3, 1, 2])


class _FakePage:
    def __init__(self, fail_goto=False):
        self.fail_goto = fail_goto
        self.closed = False
        self.url = "about:blank"

    def goto(self, url, **kwargs):
        if self.fail_goto:
            raise RuntimeError("navigation failed")
        self.url = url

    def close(self):
        self.closed = True


class _FakeParallelContext:
    def __init__(self, pages):
        self.pages = list(pages)
        self.created = []

    def new_page(self):
        page = self.pages.pop(0)
        self.created.append(page)
        return page


class _FakeParallelBrowser:
    def __init__(self, pages):
        self.page = _FakePage()
        self.context = _FakeParallelContext(pages)
        self.switched = []

    def switch_page(self, page):
        self.page = page
        self.switched.append(page)

    def check_answerable(self):
        return False, "不可回答"

    def get_primary_answer(self, min_length=1):
        return {"title": "题", "answer": "", "footer": {}}


class ZhihuWorkflowV61Test(unittest.TestCase):
    def test_extract_batch_parallel_closes_failed_page_on_goto_error(self):
        wf = ZhihuWorkflow()
        fail_page = _FakePage(fail_goto=True)
        ok_page = _FakePage()
        browser = _FakeParallelBrowser([fail_page, ok_page])
        questions = [
            {"title": "失败题", "href": "https://www.zhihu.com/question/1"},
            {"title": "成功题", "href": "https://www.zhihu.com/question/2"},
        ]
        results = wf._extract_batch_parallel(browser, questions)
        self.assertTrue(fail_page.closed)
        self.assertTrue(ok_page.closed)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["q"]["href"],
                         "https://www.zhihu.com/question/2")
        self.assertIs(browser.page, browser.switched[-1])

    def test_extract_content_merges_extra_avoid_into_attempted(self):
        wf = ZhihuWorkflow()
        captured = {}

        def fake_parallel(browser, attempted, attempt=0):
            captured["attempted"] = set(attempted)
            return ("题", "答", {}, "https://www.zhihu.com/question/9", 0)

        browser = mock.Mock()
        with mock.patch.object(wf, "_browser", return_value=browser), \
                mock.patch.object(wf, "_require_login"), \
                mock.patch.object(wf, "_parallel_selection_enabled",
                                  return_value=True), \
                mock.patch("core.topic_ledger.load_seen_urls",
                           return_value={"seen-url"}), \
                mock.patch.object(wf, "_extract_auto_parallel",
                                  side_effect=fake_parallel):
            result = wf.extract_content(extra_avoid={"extra-url"})
        self.assertEqual(result[0], "题")
        self.assertIn("extra-url", captured["attempted"])
        self.assertIn("seen-url", captured["attempted"])

    def test_extract_content_clean_uses_initial_url_without_scan(self):
        wf = ZhihuWorkflow()
        target = "https://www.zhihu.com/question/123"
        opened = []

        class _Browser:
            def __init__(self):
                self.page = SimpleNamespace(url="about:blank")

            def open_question(self, url):
                opened.append(url)
                self.page.url = url

            def check_answerable(self):
                return True, ""

            def get_primary_answer(self, min_length=1):
                return {"title": "题目", "topics": ["故事"], "answer": "长回答。" * 200,
                        "footer": {"likes": 300}}

        scan = mock.Mock(side_effect=AssertionError("不应扫描推荐页"))
        with mock.patch.object(wf, "_browser", return_value=_Browser()), \
                mock.patch.object(wf, "select_topic_clean", scan):
            title, answer, footer, url = wf.extract_content_clean(
                initial_url=target)
        self.assertEqual(title, "题目")
        self.assertEqual(footer["likes"], 300)
        self.assertEqual(url, target)
        self.assertEqual(opened, [target])
        scan.assert_not_called()

    def test_select_topic_clean_records_fresh_meta(self):
        wf = ZhihuWorkflow()
        wf.last_topic_meta = {"q_title": "上一轮残留", "q_old": True}
        opened = []

        class _Browser:
            def __init__(self):
                self.page = SimpleNamespace(url="")

            def is_logged_in(self):
                return True

            def open_question(self, url):
                opened.append(url)

            def scroll_feed(self):
                pass

            def get_recommend_questions(self, max_cards=60):
                return []

        card = {
            "title": "新问题标题", "href": "https://www.zhihu.com/question/7",
            "followers": 9000, "answers": 12, "likes": 88,
            "is_hot": True, "score": 123.45,
        }
        with mock.patch.object(wf, "_browser", return_value=_Browser()), \
                mock.patch.object(wf, "_scan_recommend",
                                  return_value=([card], [card], [])), \
                mock.patch("core.topic_ledger.load_seen_urls",
                           return_value=set()):
            url = wf.select_topic_clean(avoid=set())
        self.assertEqual(url, card["href"])
        self.assertEqual(opened, [card["href"]])
        meta = wf.last_topic_meta
        self.assertEqual(meta["q_title"], "新问题标题")
        self.assertEqual(meta["q_followers"], 9000)
        self.assertEqual(meta["q_answers"], 12)
        self.assertTrue(meta["q_hot"])
        self.assertTrue(meta["q_is_hot"])
        self.assertNotIn("q_old", meta)


class BaseWorkflowV61Test(unittest.TestCase):
    def test_run_clean_passes_selected_url_as_initial_url(self):
        wf = WorkflowBase()
        seen = []

        def fake_extract(initial_url=None):
            seen.append(initial_url)
            return "题", "参考", {}, "https://www.zhihu.com/question/1"

        url = "https://www.zhihu.com/question/1"
        with mock.patch.object(wf, "select_topic_clean", return_value=url,
                               create=True), \
                mock.patch.object(wf, "extract_content_clean",
                                  side_effect=fake_extract, create=True), \
                mock.patch.object(wf, "maybe_checkin_interact"), \
                mock.patch.object(wf, "generate_clean_with_retry",
                                  return_value=("正文", {"passed": False,
                                                         "verdict": "未过"})), \
                mock.patch.object(wf, "save_story_file", return_value="x.md"):
            self.assertFalse(wf.run_clean())
        self.assertEqual(seen, [url])

    def test_run_clean_falls_back_for_layout_without_initial_url(self):
        wf = WorkflowBase()
        calls = []

        def fake_extract():
            calls.append(1)
            return "题", "参考", {}, "u1"

        with mock.patch.object(wf, "select_topic_clean", return_value="u1",
                               create=True), \
                mock.patch.object(wf, "extract_content_clean",
                                  side_effect=fake_extract, create=True), \
                mock.patch.object(wf, "maybe_checkin_interact"), \
                mock.patch.object(wf, "generate_clean_with_retry",
                                  return_value=("正文", {"passed": False,
                                                         "verdict": "未过"})), \
                mock.patch.object(wf, "save_story_file", return_value="x.md"):
            self.assertFalse(wf.run_clean())
        self.assertEqual(calls, [1])

    def test_collect_single_style_passes_seen_urls_as_extra_avoid(self):
        class _Collector:
            def __init__(self):
                self.seen_avoid = []
                self.n = 0

            def extract_content(self, extra_avoid=None):
                self.seen_avoid.append(set(extra_avoid or ()))
                self.n += 1
                if self.n == 1:
                    return "题A", "答A", {}, "u1"
                return "题B", "答B", {}, "u2"

        collector = _Collector()
        mats = WorkflowBase._collect_materials_single_style(collector, 2)
        self.assertEqual([m["title"] for m in mats], ["题A", "题B"])
        self.assertEqual(collector.seen_avoid[0], set())
        self.assertEqual(collector.seen_avoid[1], {"u1"})

    def test_run_batch_assigns_index_before_and_after_ai_screen(self):
        wf = WorkflowBase()
        mats = [
            {"title": "B", "answer": "a", "url": "u2"},
            {"title": "A", "answer": "a", "url": "u1"},
        ]
        screen_inputs = []

        def fake_screen(rows, target):
            screen_inputs.append([m.get("index") for m in rows])
            return list(reversed(rows))

        with mock.patch.object(config, "LLM_MODE", "api"), \
                mock.patch("config.story.BATCH_QUALITY_FIRST", False), \
                mock.patch.object(wf, "collect_materials_batch",
                                  return_value=mats), \
                mock.patch.object(wf, "_ai_screen_questions",
                                  side_effect=fake_screen), \
                mock.patch.object(wf, "_batch_generate_api"):
            self.assertEqual(wf.run_batch(2, 1), 0)
        self.assertEqual(screen_inputs, [[1, 2]])
        self.assertEqual([m["index"] for m in mats], [2, 1])


class _QualityGenerator:
    def __init__(self, story="合格故事文本" * 200, ok=True):
        self.story = story
        self.ok = ok
        self.saved = []

    def generate_story_with_retry(self, title, answer, max_attempts=None,
                                  min_length=500):
        return self.story, self.ok

    def save_story_file(self, story, index=None, model_chain=None):
        self.saved.append((index, model_chain))
        return f"output/{index}.md"


class WorkflowBatchV61Test(unittest.TestCase):
    def test_run_one_story_quality_prefers_thread_getter_chain(self):
        class Fake(_QualityGenerator):
            def __init__(self):
                super().__init__()
                self._last_story_model_chain = {"model": "shared"}

            def _get_last_story_model_chain(self):
                return {"model": "thread-own"}

        fake = Fake()
        mat = {"index": 3, "title": "题", "answer": "答"}
        self.assertTrue(BatchGenerationMixin._run_one_story_quality(fake, mat))
        self.assertEqual(fake.saved[0][1], {"model": "thread-own"})

    def test_run_one_story_quality_falls_back_to_instance_chain(self):
        class Fake(_QualityGenerator):
            def __init__(self):
                super().__init__()
                self._last_story_model_chain = {"model": "fallback"}

        fake = Fake()
        mat = {"index": 2, "title": "题", "answer": "答"}
        self.assertTrue(BatchGenerationMixin._run_one_story_quality(fake, mat))
        self.assertEqual(fake.saved[0][1], {"model": "fallback"})

    def test_run_one_story_quality_accepts_legacy_save_signature(self):
        class Fake(_QualityGenerator):
            def save_story_file(self, story, index=None):
                self.saved.append((index, "legacy"))
                return f"output/{index}.md"

        fake = Fake()
        fake._last_story_model_chain = {"model": "x"}
        mat = {"index": 1, "title": "题", "answer": "答"}
        self.assertTrue(BatchGenerationMixin._run_one_story_quality(fake, mat))
        self.assertEqual(fake.saved, [(1, "legacy")])

    def test_api_quality_updates_progress_on_submit_and_complete(self):
        class Fake(BatchGenerationMixin):
            def _run_one_story_quality(self, mat):
                mat["story"] = "正文" * 10
                mat["ok"] = True
                return True

        mats = [{"index": i, "title": f"题{i}", "answer": "答"}
                for i in (1, 2)]
        calls = []

        def record(progress, total):
            calls.append((json.loads(json.dumps(progress)), total))

        with mock.patch("config.story.STORY_GENERATE_CONCURRENCY", 1), \
                mock.patch("config.story.STORY_GENERATE_CONCURRENCY_AUTO",
                           False):
            BatchGenerationMixin._batch_generate_api_quality(
                Fake(), mats, record, lambda: None)
        self.assertTrue(calls)
        self.assertTrue(any(p for p, _total in calls),
                        "print_progress_fn 不应收到空 progress")
        entries = [entry for p, _total in calls for entry in p.values()]
        self.assertTrue(entries)
        for entry in entries:
            for key in ("status", "chars", "elapsed", "title"):
                self.assertIn(key, entry)
        self.assertTrue(any("完成" in entry["status"] for entry in entries))

    def test_api_quality_auto_backoff_on_consecutive_failures(self):
        class FailFake(BatchGenerationMixin):
            def _run_one_story_quality(self, mat):
                mat["story"] = None
                mat["ok"] = False
                return False

        mats = [{"index": i, "title": f"题{i}", "answer": "答"}
                for i in range(1, 7)]
        with mock.patch.multiple(
                "config.story",
                STORY_GENERATE_CONCURRENCY=3,
                STORY_GENERATE_CONCURRENCY_AUTO=True,
                STORY_GENERATE_CONCURRENCY_MIN=1,
                STORY_GENERATE_CONCURRENCY_MAX=3):
            with self.assertLogs("workflows.workflow_batch",
                                 level="WARNING") as cm:
                BatchGenerationMixin._batch_generate_api_quality(
                    FailFake(), mats, lambda *_: None, lambda: None)
        output = "\n".join(cm.output)
        self.assertIn("并发自动降至", output)
        self.assertNotIn("并发自动降至 0", output)

    def test_api_quality_auto_recovers_on_consecutive_successes(self):
        class OkFake(BatchGenerationMixin):
            def _run_one_story_quality(self, mat):
                mat["story"] = "正文"
                mat["ok"] = True
                return True

        mats = [{"index": i, "title": f"题{i}", "answer": "答"}
                for i in range(1, 10)]
        with mock.patch.multiple(
                "config.story",
                STORY_GENERATE_CONCURRENCY=1,
                STORY_GENERATE_CONCURRENCY_AUTO=True,
                STORY_GENERATE_CONCURRENCY_MIN=1,
                STORY_GENERATE_CONCURRENCY_MAX=4):
            with self.assertLogs("workflows.workflow_batch",
                                 level="INFO") as cm:
                BatchGenerationMixin._batch_generate_api_quality(
                    OkFake(), mats, lambda *_: None, lambda: None)
        output = "\n".join(cm.output)
        self.assertIn("并发自动升至", output)


class FeedbackLoopBulkV61Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.perf = self.root / "story_performance.jsonl"
        self._patch = mock.patch.object(fb, "_perf_path", lambda: self.perf)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmp.cleanup()

    def test_attach_snapshot_rows_single_read_bulk_append_and_dedupe(self):
        existing = {
            "url": "u0", "aid": "0", "title": "旧题", "genre": "其他",
            "publish_date": "2026-01-01", "observed": "2026-01-01",
            "reads": 1, "likes": 2, "comments": 3, "collects": 4,
            "favors": 5,
        }
        self.perf.write_text(
            "{bad json\n" + json.dumps(existing, ensure_ascii=False) + "\n",
            encoding="utf-8")
        rows = [
            {"url": "u0", "title": "旧题", "publish_date": "2026-01-01",
             "reads": 1, "likes": 2, "comments": 3, "collects": 4,
             "favors": 5},
            {"url": "u1", "title": "题1", "publish_date": "2026-01-01",
             "reads": 10, "likes": 1, "comments": 0, "collects": 0,
             "favors": 0},
            {"url": "u1", "title": "题1重复", "publish_date": "2026-01-01",
             "reads": 10, "likes": 1, "comments": 0, "collects": 0,
             "favors": 0},
        ]
        rows += [
            {"url": f"u{i}", "title": f"题{i}",
             "publish_date": "2026-01-01", "reads": i, "likes": 1,
             "comments": 0, "collects": 0, "favors": 0}
            for i in range(2, 52)
        ]
        original = pathlib.Path.open
        operations = []

        def counting_open(path, mode="r", *args, **kwargs):
            if path == self.perf:
                operations.append(mode[0])
            return original(path, mode, *args, **kwargs)

        with mock.patch.object(pathlib.Path, "open", counting_open):
            n = fb.attach_snapshot_rows(rows, observed="2026-01-01")
        self.assertEqual(n, 51)
        self.assertEqual(operations, ["r", "a"], "应只读取和追加一次现有台账")
        valid_lines = []
        for line in self.perf.read_text(encoding="utf-8").splitlines():
            try:
                valid_lines.append(json.loads(line))
            except ValueError:
                continue
        self.assertEqual(len(valid_lines), 52)
        self.assertEqual(sum(1 for r in valid_lines if r["url"] == "u1"), 1)

        with mock.patch.object(pathlib.Path, "open", counting_open):
            again = fb.attach_snapshot_rows(rows, observed="2026-01-01")
        self.assertEqual(again, 0)
        self.assertEqual(operations, ["r", "a", "r"], "重复批次无需打开写入流")

    def test_attach_snapshot_rows_io_failure_warns_without_raise(self):
        rows = [{"url": "u1", "title": "题", "reads": 1, "likes": 1}]
        for step in ("iter_rows", "append_rows"):
            with self.subTest(step=step), mock.patch.object(fb, step, side_effect=OSError("disk failure")), \
                    self.assertLogs("core.feedback_loop", level="WARNING") as cm:
                n = fb.attach_snapshot_rows(rows, observed="2026-02-01")
                self.assertEqual(n, 0)
                self.assertTrue(any("失败" in msg for msg in cm.output))
                self.assertFalse(self.perf.exists())

    def test_attach_performance_still_works_independently(self):
        ok = fb.attach_performance(
            "https://www.zhihu.com/answer/1", likes=3, reads=100,
            comments=1, collects=2, favors=0, aid="1",
            title="题", publish_date="2026-01-01")
        self.assertTrue(ok)
        self.assertFalse(fb.attach_performance(
            "https://www.zhihu.com/answer/1", likes=3, reads=100,
            comments=1, collects=2, favors=0, aid="1",
            title="题", publish_date="2026-01-01"))


if __name__ == "__main__":
    unittest.main()
