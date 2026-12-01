# -*- coding: utf-8 -*-
"""批量质量优先（BATCH_QUALITY_FIRST）测试：
- run_batch 的四个质量分支走单轮语义（源码锚点守护）
- 单轮式素材精选：循环 extract_content、去重、异常继续、空轮上限
- 质量优先生成：每篇走带反馈重试（generate_story_with_retry）；API 并行、Web 串行
- 批量择优排序叠加账号题材先验（TOPIC_PRIOR_IN_SCORE）
"""
import unittest
from unittest import mock

from workflows.base import WorkflowBase
from workflows.workflow_batch import BatchGenerationMixin


class RunBatchQualityAnchorsTest(unittest.TestCase):
    """源码锚点守护：run_batch 的质量优先分支必须存在（防回归）。"""

    def test_run_batch_single_style_collect_branch(self):
        import inspect
        src = inspect.getsource(WorkflowBase.run_batch)
        self.assertIn("_collect_materials_single_style(target)", src)
        self.assertIn("BATCH_QUALITY_FIRST", src)
        self.assertIn("collect_materials_batch(target)", src)  # 旧模式仍可切回

    def test_run_batch_quality_generation_branches(self):
        import inspect
        src = inspect.getsource(WorkflowBase.run_batch)
        self.assertIn("_batch_generate_api_quality", src)
        self.assertIn("_batch_generate_web_quality", src)
        self.assertIn("_apply_prior_to_scores(scored)", src)


class _FakeCollector:
    """仅实现 extract_content 的桩：依次吐素材/重复/异常，最后耗尽。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def extract_content(self):
        self.calls += 1
        r = self.responses.pop(0) if self.responses else None
        if isinstance(r, Exception):
            raise r
        if r is None:
            raise RuntimeError("候选池枯竭（模拟）")
        return r  # (title, answer, footer, url)


class CollectSingleStyleTest(unittest.TestCase):

    def test_collects_target_and_dedupes(self):
        fake = _FakeCollector([
            ("题A", "答A", {}, "u1"),
            ("题B", "答B", {}, "u2"),
            ("题A", "答A", {}, "u1"),   # 重复 → 跳过
            ("题C", "答C", {}, "u3"),
        ])
        mats = WorkflowBase._collect_materials_single_style(fake, 3)
        self.assertEqual([m["title"] for m in mats], ["题A", "题B", "题C"])
        self.assertGreaterEqual(fake.calls, 4)

    def test_exception_continues_next_round(self):
        fake = _FakeCollector([
            RuntimeError("选题失败（模拟）"),
            ("题A", "答A", {}, "u1"),
            ("题B", "答B", {}, "u2"),
        ])
        mats = WorkflowBase._collect_materials_single_style(fake, 2)
        self.assertEqual([m["title"] for m in mats], ["题A", "题B"])

    def test_empty_rounds_limit_stops(self):
        # 连续空轮超限即停，不无限循环
        fake = _FakeCollector([
            RuntimeError("失败1"), RuntimeError("失败2"),
            RuntimeError("失败3"), RuntimeError("失败4"),
            RuntimeError("失败5"), RuntimeError("失败6"),
            RuntimeError("失败7"), RuntimeError("失败8"),
            RuntimeError("失败9"),
        ])
        with mock.patch("config.story.BATCH_COLLECT_MAX_EMPTY_ROUNDS", 5):
            mats = WorkflowBase._collect_materials_single_style(fake, 2)
        self.assertEqual(mats, [])


class _FakeGenerator:
    """提供质量生成所需两接口的桩。"""

    def __init__(self, story="合格故事文本" * 200, ok=True):
        self.story = story or None
        self.ok = ok
        self.retry_calls = 0
        self.saved = []

    def generate_story_with_retry(self, title, answer, max_attempts=None,
                                  min_length=500):
        self.retry_calls += 1
        return self.story, self.ok

    def save_story_file(self, story, index=None):
        self.saved.append((story, index))
        return "output/story_%s.md" % index


class RunOneStoryQualityTest(unittest.TestCase):

    def test_success_sets_mat_fields(self):
        fake = _FakeGenerator()
        mat = {"index": 3, "title": "题", "answer": "答"}
        ok = BatchGenerationMixin._run_one_story_quality(fake, mat)
        self.assertTrue(ok)
        self.assertEqual(mat["story"], fake.story)
        self.assertTrue(mat["ok"])
        self.assertEqual(mat["md_path"], "output/story_3.md")
        self.assertIn("format_score", mat)

    def test_failure_keeps_best_and_marks_not_ok(self):
        fake = _FakeGenerator(story=None, ok=False)
        mat = {"index": 1, "title": "题", "answer": "答"}
        ok = BatchGenerationMixin._run_one_story_quality(fake, mat)
        self.assertFalse(ok)
        self.assertFalse(mat["ok"])


class FastBatchEligibilityTest(unittest.TestCase):
    def test_microfiction_range_and_normal_story_are_accepted(self):
        micro = {"title": "写80～120字微故事", "answer": "参考回答"}
        normal = {"title": "普通故事", "answer": "参考回答"}
        self.assertTrue(BatchGenerationMixin._fast_story_eligibility("甲" * 100, micro)[0])
        self.assertTrue(BatchGenerationMixin._fast_story_eligibility("乙" * 500, normal)[0])

    def test_fast_path_rejects_wrong_range_copy_and_meta(self):
        micro = {"title": "写80～120字微故事", "answer": "参考回答"}
        self.assertFalse(BatchGenerationMixin._fast_story_eligibility("甲" * 70, micro)[0])
        copied = "这是完全相同的参考开头文本。" + "甲" * 600
        copy_mat = {"title": "普通故事", "answer": copied + "其余参考"}
        self.assertFalse(BatchGenerationMixin._fast_story_eligibility(copied, copy_mat)[0])
        meta = {"title": "普通故事", "answer": "参考"}
        self.assertFalse(BatchGenerationMixin._fast_story_eligibility(
            "写作计划：先安排人物冲突。" + "甲" * 600, meta)[0])

    def test_rejected_fast_body_is_retained_but_not_publishable(self):
        mat = {"title": "写80～120字微故事", "answer": "参考"}
        self.assertFalse(BatchGenerationMixin._record_fast_story(mat, "甲" * 70))
        self.assertEqual(mat["story"], "甲" * 70)
        self.assertFalse(mat["ok"])
        self.assertIn("题目要求80～120字", mat["failure_reason"])


class FastBatchPathIntegrationTest(unittest.TestCase):
    class _Fast(BatchGenerationMixin):
        def __init__(self):
            self.saved = []

        def save_story_file(self, story, index=None, model_chain=None):
            self.saved.append((story, index, model_chain))
            return f"output/{index}.md"

    def test_api_fast_path_accepts_microfiction_and_preserves_chain(self):
        fake = self._Fast()
        mat = {"index": 1, "title": "写80～120字微故事", "answer": "参考"}
        def generate(_title, _answer, task_id, progress, **_kwargs):
            progress[task_id] = {"model_chain": {"channel": "api"}}
            return "甲" * 100
        with mock.patch("story_generation.generate_story_parallel", side_effect=generate), \
             mock.patch("config.story.STORY_GENERATE_CONCURRENCY_AUTO", False), \
             mock.patch("config.story.STORY_GENERATE_CONCURRENCY", 1):
            fake._batch_generate_api([mat], lambda *_: None, lambda: None)
        self.assertTrue(mat["ok"])
        self.assertEqual(mat["story"], "甲" * 100)
        self.assertEqual(fake.saved[0][2], {"channel": "api"})

    def test_web_serial_fast_path_accepts_microfiction(self):
        fake = self._Fast()
        fake._generate_web = mock.Mock(return_value="乙" * 100)
        mat = {"index": 1, "title": "写80～120字微故事", "answer": "参考"}
        with mock.patch("web_drivers.reset_driver"):
            fake._batch_generate_web_serial([mat])
        self.assertTrue(mat["ok"])
        self.assertEqual(fake.saved[0][0], "乙" * 100)

    def test_fast_run_batch_budget_one_does_not_retry_or_publish_bad_body(self):
        from workflows.base import WorkflowBase
        import config
        workflow = WorkflowBase()
        material = {"title": "写80～120字微故事", "answer": "参考", "url": "u"}
        calls = []
        def generate(*args, **_kwargs):
            calls.append(args[0])
            return "甲" * 70
        with mock.patch.object(config, "LLM_MODE", "api"), \
             mock.patch("config.story.BATCH_QUALITY_FIRST", False), \
             mock.patch("config.story.STORY_EDITOR_ENABLE", False), \
             mock.patch("config.story.STORY_GENERATE_MAX_ATTEMPTS", 1), \
             mock.patch.object(workflow, "collect_materials_batch", return_value=[material]), \
             mock.patch.object(workflow, "_ai_screen_questions", side_effect=lambda rows, _n: rows), \
             mock.patch.object(workflow, "save_story_file", return_value="output/bad.md"), \
             mock.patch.object(workflow, "publish") as publish, \
             mock.patch("story_generation.generate_story_parallel", side_effect=generate), \
             mock.patch("config.story.STORY_GENERATE_CONCURRENCY_AUTO", False), \
             mock.patch("config.story.STORY_GENERATE_CONCURRENCY", 1):
            self.assertEqual(workflow.run_batch(1, 1), 0)
        self.assertEqual(len(calls), 1)
        publish.assert_not_called()

    def test_fast_run_batch_retries_once_and_publishes_repaired_microfiction(self):
        from workflows.base import WorkflowBase
        import config
        workflow = WorkflowBase()
        material = {"title": "写80～120字微故事", "answer": "参考", "url": "u"}
        drafts = ["甲" * 70, "乙" * 100]
        def generate(*_args, **_kwargs):
            return drafts.pop(0)
        with mock.patch.object(config, "LLM_MODE", "api"), \
             mock.patch("config.story.BATCH_QUALITY_FIRST", False), \
             mock.patch("config.story.STORY_EDITOR_ENABLE", False), \
             mock.patch("config.story.STORY_GENERATE_MAX_ATTEMPTS", 2), \
             mock.patch.object(workflow, "collect_materials_batch", return_value=[material]), \
             mock.patch.object(workflow, "_ai_screen_questions", side_effect=lambda rows, _n: rows), \
             mock.patch.object(workflow, "save_story_file", return_value="output/story.md"), \
             mock.patch.object(workflow, "publish", return_value=True) as publish, \
             mock.patch("story_generation.generate_story_parallel", side_effect=generate), \
             mock.patch("workflows.workflow_batch.time.sleep", return_value=None), \
             mock.patch("config.story.STORY_GENERATE_CONCURRENCY_AUTO", False), \
             mock.patch("config.story.STORY_GENERATE_CONCURRENCY", 1):
            self.assertEqual(workflow.run_batch(1, 1), 1)
        self.assertEqual(drafts, [])
        publish.assert_called_once()


class BatchQualityGenerationTest(unittest.TestCase):

    def test_api_quality_parallel_processes_all(self):
        class Fake(BatchGenerationMixin):
            def __init__(self, mats):
                self.mats = mats

            def _run_one_story_quality(self, mat):
                mat["story"] = "s-" + str(mat["index"])
                mat["ok"] = True
                return True

        mats = [{"index": i, "title": "t%d" % i, "answer": "a"}
                for i in (1, 2)]
        fake = Fake(mats)
        BatchGenerationMixin._batch_generate_api_quality(
            fake, mats, lambda p, n: None, lambda: None)
        self.assertEqual({m["story"] for m in mats},
                         {"s-1", "s-2"})

    def test_web_quality_serial_order(self):
        class Fake(BatchGenerationMixin):
            def __init__(self):
                self.seen = []

            def _run_one_story_quality(self, mat):
                self.seen.append(mat["index"])

        fake = Fake()
        mats = [{"index": i, "title": "t%d" % i, "answer": "a"} for i in (1, 2, 3)]
        BatchGenerationMixin._batch_generate_web_quality(fake, mats)
        self.assertEqual(fake.seen, [1, 2, 3])


class ApplyPriorToScoresTest(unittest.TestCase):

    def test_sort_by_score_times_genre_prior(self):
        scored = [
            {"title": "量子计算书籍推荐", "score": 20},
            {"title": "有没有甜甜的小说推荐？", "score": 10},
        ]

        def _mult(title):
            return 3.0 if "甜" in title else 1.0

        with mock.patch("core.feedback_loop.topic_genre_multiplier",
                        side_effect=_mult):
            out = BatchGenerationMixin._apply_prior_to_scores(scored)
        self.assertEqual(out[0]["title"], "有没有甜甜的小说推荐？")
        self.assertEqual(out[0]["prior_boost"], 3.0)
        self.assertEqual(out[0]["score_weighted"], 30.0)

    def test_disabled_keeps_original_order(self):
        scored = [
            {"title": "量子计算书籍推荐", "score": 20},
            {"title": "有没有甜甜的小说推荐？", "score": 10},
        ]
        with mock.patch("config.story.TOPIC_PRIOR_IN_SCORE", False):
            out = BatchGenerationMixin._apply_prior_to_scores(scored)
        self.assertEqual(out[0]["title"], "量子计算书籍推荐")

    def test_multiplier_failure_does_not_block(self):
        scored = [{"title": "题", "score": 5}]
        with mock.patch("core.feedback_loop.topic_genre_multiplier",
                        side_effect=RuntimeError("no data")):
            out = BatchGenerationMixin._apply_prior_to_scores(scored)
        self.assertEqual(out[0]["prior_boost"], 1.0)
        self.assertEqual(out[0]["score_weighted"], 5.0)


if __name__ == "__main__":
    unittest.main()
