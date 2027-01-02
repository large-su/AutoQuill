"""跨入口行为。只使用临时目录和离线适配器，不读写本机账号。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

import config
from core import paths
from core.compat import call_compatible
from core.llm_route import route_scope
from workflows.base import WorkflowBase
from workflows.workflow_generation import write_candidate


class ManuscriptTest(unittest.TestCase):
    def test_old_save_signature_and_type_error_are_not_confused(self):
        def old_save(story, index):
            return story, index
        self.assertEqual(call_compatible(old_save, "正文", 3, model_chain={}), ("正文", 3))
        failed = Mock(side_effect=TypeError("内部转换报错"))
        with self.assertRaisesRegex(TypeError, "内部转换"):
            call_compatible(failed, "正文", 3, model_chain={})
        failed.assert_called_once()

    def test_thread_local_slot_is_empty_even_after_main_thread_generation(self):
        workflow = WorkflowBase()
        workflow.last_studio_meta = {"run": "prior"}
        workflow.last_failure_reason = "旧稿"
        workflow._last_story_model_chain = {"channel": "web"}
        together = Barrier(4)

        def worker(n):
            before = (workflow.last_studio_meta, workflow.last_failure_reason, workflow._last_story_model_chain)
            workflow._last_story_model_chain = {"model": n}
            workflow.last_studio_meta = {"id": n}
            workflow.last_failure_reason = str(n)
            together.wait(5)
            return before, workflow._last_story_model_chain, workflow.last_studio_meta, workflow.last_failure_reason

        with ThreadPoolExecutor(4) as executor:
            for n, actual in enumerate(executor.map(worker, range(4))):
                self.assertEqual(actual, ((None, "", None), {"model": n}, {"id": n}, str(n)))
        self.assertEqual(workflow.last_studio_meta, {"run": "prior"})

    def test_colliding_filenames_keep_the_edit_and_all_new_generations(self):
        workflow = WorkflowBase()
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, "DATA_ROOT", tmp), \
                patch("workflows.base.datetime") as clock, patch("core.evolution.record_generation") as record:
            clock.now.return_value = datetime(2026, 12, 8, 9, 1, 2)
            hand_edit = Path(tmp, "output", "story_4_20261208_090102.md")
            hand_edit.parent.mkdir()
            hand_edit.write_text("手动修改", encoding="utf-8")
            texts = [f"并行结果 {index}" for index in range(6)]
            with ThreadPoolExecutor(3) as executor:
                saved = list(executor.map(lambda text: workflow.save_story_file(text, 4), texts))
            self.assertEqual(len(set(saved)), len(texts))
            self.assertEqual([Path(file).read_text(encoding="utf-8") for file in saved], texts)
            self.assertEqual(hand_edit.read_text(encoding="utf-8"), "手动修改")
            self.assertEqual(record.call_count, len(texts))

    def test_studio_receives_tags_and_keeps_rejected_run_separate(self):
        workflow = WorkflowBase()
        workflow.last_topic_meta = {"q_topics": ["上一个问题"]}
        workflow.save_story_file = Mock(return_value="local.md")
        result = dict(story="未通过的稿件", ok=False, failure_reason="审核", studio_meta={"id": 99},
                      model_chain={"channel": "api"})
        with patch.object(workflow, "_should_use_story_studio", return_value=True), \
                patch("core.story_studio.run_story_studio", return_value=result) as studio:
            article = write_candidate(workflow, "题", "范文", index=1, topic_tags=("新问题",))
        self.assertFalse(article.accepted)
        self.assertEqual(article.failure_reason, "审核")
        self.assertEqual(article.studio_meta, {"id": 99})
        studio.assert_called_once_with("题", "范文", author=None, topic_tags=("新问题",))
        workflow.save_story_file.assert_called_once_with("未通过的稿件", 1, model_chain={"channel": "api"})

    def test_no_platform_confirmation_no_positive_feedback(self):
        workflow = WorkflowBase()
        workflow.select_topic_clean = lambda: "url"
        workflow.extract_content_clean = lambda: ("文章", "范文", {}, "url")
        workflow.generate_clean_with_retry = lambda *_: ("正文", {"passed": True})
        workflow.maybe_checkin_interact = Mock()
        workflow.save_story_file = Mock(return_value="saved.md")
        workflow._record_feedback = Mock()
        workflow.publish = Mock(return_value=False)
        self.assertFalse(workflow.run_clean())
        workflow._record_feedback.assert_not_called()
        workflow.save_story_file.assert_called_once_with("正文", workflow_mode="clean")

    def test_cancel_does_not_publish_reserve(self):
        from web_drivers.browser_pool import WorkflowCancelled
        workflow = WorkflowBase()
        ready = [dict(story=str(i), title="题目", url=str(i)) for i in range(2)]
        workflow.publish = Mock(side_effect=WorkflowCancelled("用户停止"))
        workflow._record_feedback = Mock()
        with patch("story_scoring.score_stories", return_value=ready), \
                self.assertRaises(WorkflowCancelled):
            workflow._publish_ranked(ready, 1)
        workflow.publish.assert_called_once()
        workflow._record_feedback.assert_not_called()


class ApiDeliveryTest(unittest.TestCase):
    def _stream(self, *events):
        from llm_client import _call_llm_streaming
        response = Mock(status_code=200)
        response.iter_lines.return_value = ["data: " + (x if isinstance(x, str) else json.dumps(x)) for x in events]
        with route_scope("api", record=False), patch("llm_client.requests.post", return_value=response), \
                patch("llm_client._reserve_api_call_or_raise", return_value={"call": 1}), \
                patch("llm_client._book_api_usage") as book:
            text, _, error = _call_llm_streaming("题", 6000, api_key="local", base_url="https://test.invalid")
        response.close.assert_called_once()
        return text, error, book

    def test_usage_in_same_frame_as_final_body(self):
        text, error, book = self._stream(
            {"choices": [{"delta": {"content": "结尾", "reasoning_content": "思考"}, "finish_reason": "stop"}],
             "usage": {"total_tokens": 90}}, "[DONE]")
        self.assertIsNone(error)
        self.assertEqual(text, "结尾")
        book.assert_called_once()
        self.assertEqual(book.call_args.args[1], {"total_tokens": 90})

    def test_eof_and_length_dont_pass_as_completed(self):
        for ending in [[], [{"choices": [{"finish_reason": "length"}]}, "[DONE]"],
                       [{"error": {"message": "超时"}}, "[DONE]"]]:
            text, error, _ = self._stream({"choices": [{"delta": {"content": "片段"}}]}, *ending)
            self.assertEqual(text, "片段")
            self.assertTrue(error)

    def test_partial_text_is_never_completed_by_a_nontext_frame_or_upstream_error(self):
        for tail in ({"choices": [{"delta": {"content": [{"text": "敏感正文"}]}}]},
                     {"error": {"message": "敏感正文"}}):
            text, error, _ = self._stream({"choices": [{"delta": {"content": "片段"}}]}, tail, "[DONE]")
            self.assertEqual(text, "片段")
            self.assertTrue(error)
            self.assertNotIn("敏感正文", error)

    def test_cancelled_requests_never_reserve_or_send(self):
        import llm_client
        from core.task_context import cancellation_scope, WorkflowCancelled
        with route_scope("api", record=False), cancellation_scope(lambda: True), \
                patch("llm_client.requests.post") as post, \
                patch("llm_client._reserve_api_call_or_raise") as reserve:
            for call in (llm_client._call_llm_streaming, llm_client.call_llm_non_streaming):
                with self.assertRaises(WorkflowCancelled):
                    call("题", 100, api_key="local", base_url="https://test.invalid")
        reserve.assert_not_called()
        post.assert_not_called()

    def test_explicit_host_does_not_borrow_default_key(self):
        import llm_client
        with patch.object(config, "LLM_API_KEY", "test-key"), route_scope("api", record=False), \
                patch("llm_client.requests.post") as send:
            for fn in (llm_client._call_llm_streaming, llm_client.call_llm_non_streaming):
                self.assertTrue(fn("测试", 40, base_url="https://unrelated.invalid")[2])
        send.assert_not_called()


    def test_switch_model_mid_draft_changes_only_the_next_task(self):
        from core import story_studio, story_model_index
        first = dict(LLM_PROVIDER="A", LLM_API_KEY="key-of-a", LLM_API_BASE_URL="https://a.invalid",
                     LLM_API_MODEL="first", LLM_API_MAX_TOKENS=7001, LLM_API_EXTRA_BODY={"top_p": 0.6})
        second = dict(LLM_PROVIDER="B", LLM_API_KEY="key-of-b", LLM_API_BASE_URL="https://b.invalid",
                      LLM_API_MODEL="second", LLM_API_MAX_TOKENS=9002, LLM_API_EXTRA_BODY={"top_p": 0.4})
        with patch.multiple(config, **first), patch("llm_client.call_llm_non_streaming",
                                                    return_value=("稿件", 0, None)) as send:
            with route_scope("api", record=False):
                calls = story_studio._StudioCalls()
                calls.send("draft", "初稿")
                for name, value in second.items():
                    setattr(config, name, value)
                with route_scope("api", record=False):
                    calls.send("polish", "修订")
                    self.assertEqual(story_model_index.api_chain(), calls.chain)
                self.assertNotIn("key-of-a", repr(config.api_profile()))
            self.assertEqual(calls.chain, {"channel": "api", "provider": "A", "model": "first"})
            self.assertEqual(len(send.call_args_list), 2)
            for call in send.call_args_list:
                params = call.kwargs
                self.assertEqual((params["api_key"], params["base_url"], params["model"]),
                                 ("key-of-a", "https://a.invalid", "first"))
                self.assertEqual(params["max_tokens"], 7001)
                self.assertEqual(params["extra_body"], {"top_p": 0.6})
            with route_scope("api", record=False):
                self.assertEqual(story_model_index.api_chain()["model"], "second")

    def test_web_route_never_reads_api_credentials(self):
        from core.story_studio import _StudioCalls
        with patch.object(config, "api_profile", side_effect=AssertionError), route_scope("web", record=False):
            self.assertIsNone(_StudioCalls().primary_api)


class OriginalityTest(unittest.TestCase):
    def test_longest_match_compared_with_exhaustive_substrings(self):
        from core.originality import local_signals
        from itertools import product
        words = ["".join(chars) for size in range(5) for chars in product("甲乙", repeat=size)]
        for a, b in product(words, repeat=2):
            expected = max((j - i for i in range(len(a)) for j in range(i + 1, len(a) + 1)
                            if a[i:j] in b), default=0)
            self.assertEqual(local_signals(a, b)["lcs_len"], expected, (a, b))

    def test_overlap_window_bounds_and_sentence_weight(self):
        from core.originality import local_signals
        sentence = "清晨手写留在门框边的那一张纸条"
        story = "甲" * 2997 + sentence + "乙" * 3990
        ref = "丙" * 5501 + "。" + sentence + "。" + sentence + "。"
        signals = local_signals(story, ref)
        self.assertEqual(signals["lcs_len"], len(sentence))
        self.assertEqual(signals["lcs_ratio"], round(len(sentence) / 3000, 4))
        self.assertEqual(signals["sent_dup_ratio"], 0.6667)


    def test_originality_api_cancellation_cannot_turn_into_local_approval(self):
        from core.originality import audit_originality
        from core.task_context import WorkflowCancelled
        with route_scope("api", record=False), \
                patch("llm_client.resolve_kb_llm_config", return_value=("fake", "url", "model", {})), \
                patch("llm_client.call_llm_non_streaming", side_effect=WorkflowCancelled) as complete, \
                self.assertRaises(WorkflowCancelled):
            audit_originality("题目", "南边的瓜棚塌了。", "车里只有司机。")
        complete.assert_called_once()

    def test_malformed_reason_cannot_hide_a_rejection(self):
        from core.originality import audit_originality
        with route_scope("api", record=False), \
                patch("llm_client.resolve_kb_llm_config", return_value=("fake", "url", "model", {})), \
                patch("llm_client.call_llm_non_streaming", return_value=(
                    '{"verdict":"copied","reasons":{"bad":"shape"}}', 0, "")) as call:
            report = audit_originality("题目", "南边的瓜棚塌了。", "车里只有司机。")
        self.assertFalse(report["passed"])
        self.assertEqual(report["verdict"], "抄袭")
        self.assertEqual(call.call_args.kwargs["max_tokens"], 800)
        self.assertEqual(call.call_args.kwargs["timeout"], 120)

    def test_web_local_audit_never_opens_a_model_session(self):
        from core.originality import audit_originality
        with route_scope("web", record=False), patch("config.story.WEB_ORIGINALITY_MODE", "local"), \
                patch("llm_client.call_llm_non_streaming") as api, patch("web_drivers.get_driver") as web:
            audit_originality("题目", "风停了。", "我在门口等你。")
        api.assert_not_called()
        web.assert_not_called()


class ZhihuLinkTest(unittest.TestCase):
    def test_legacy_ledger_and_radar_keep_their_respective_free_text_rules(self):
        from core import topic_ledger, topic_radar
        from core.zhihu_links import extract_answer_id, normalize_question_url

        href = "//www.zhihu.com/question/0123/answer/456?sort=3"
        self.assertEqual(normalize_question_url(href), "https://www.zhihu.com/question/0123")
        self.assertEqual(extract_answer_id(href), "456")
        self.assertIsNone(normalize_question_url("/answer/456"))
        for parse in (topic_ledger.canonical_qid, topic_radar.canonical_qid):
            self.assertEqual(parse(href), "0123")
            self.assertEqual(parse(None), "")
        self.assertEqual(topic_ledger.canonical_qid("第2组 123456"), "2")
        self.assertEqual(topic_radar.canonical_qid("第2组 123456"), "123456")


class RunnerIsolationTest(unittest.TestCase):
    def test_stopped_batch_never_starts_another_generation(self):
        from core.task_context import WorkflowCancelled, cancellation_scope
        from workflows.workflow_batch import _api_batch
        materials = [dict(index=i, title="问题", answer="范文") for i in range(4)]
        for initial in (False, True):
            stopped = [initial]

            def generate(*args, **kwargs):
                stopped[0] = True
                return "最后的候选"

            workflow = Mock()
            with cancellation_scope(lambda: stopped[0]), \
                    patch.multiple(config.story, STORY_GENERATE_CONCURRENCY=1, STORY_GENERATE_CONCURRENCY_AUTO=False), \
                    patch("story_generation.generate_story_parallel", side_effect=generate) as write, \
                    patch("rich_progress.create_rich_progress", return_value=(None, None, None)), \
                    self.assertRaises(WorkflowCancelled):
                _api_batch(workflow, materials, Mock(), Mock())
            self.assertEqual(write.call_count, 0 if initial else 1)
            workflow._save_fast.assert_not_called()

    def test_manual_selection_has_an_explicit_noninteractive_mode(self):
        from workflows.zhihu import ZhihuWorkflow
        workflow = ZhihuWorkflow(interactive=False)
        browser = Mock()
        rows = [{"title": str(i), "score": -i, "href": f"https://www.zhihu.com/question/{i}"} for i in (11, 12)]
        with patch("builtins.input", side_effect=AssertionError), \
                patch.object(workflow, "_scan_recommend", return_value=(rows, [], rows)):
            self.assertEqual(workflow._select_manual(browser), rows[0]["href"])
        with patch("builtins.input", return_value="2"), \
                patch.object(workflow, "_scan_recommend", return_value=(rows, [], rows)):
            workflow.interactive = True
            self.assertEqual(workflow._select_manual(browser), rows[1]["href"])

    def test_other_threads_cannot_keep_a_stuck_task_alive(self):
        import logging
        from webui import log_capture
        root = logging.getLogger()
        before = list(root.handlers)
        control = {}
        with log_capture.capture(), log_capture.capture(control), ThreadPoolExecutor(max_workers=1) as pool:
            control["last_log_ts"] = 0
            pool.submit(root.warning, "不相关的后台日志").result()
            self.assertEqual(control["last_log_ts"], 0)
            root.warning("本任务日志")
            self.assertGreater(control["last_log_ts"], 0)
        self.assertEqual(before, root.handlers)

    def test_changes_during_stock_check_do_not_change_the_current_task(self):
        import builtins
        from webui.run_manager import TaskRunner, _RunSpec
        from core.writing_choice import current_strategy
        original_input = builtins.input
        runner = TaskRunner()
        control = runner._control()
        control.update(strategy="v701", route="api")

        def stock(_):
            config.LLM_API_KEY = ""
            config.WRITING_STRATEGY = "v720"
            return ""

        def dispatch(_):
            self.assertIs(builtins.input, original_input)
            self.assertEqual(current_strategy(), "v701")
            return True

        with patch.multiple(config, LLM_API_KEY="test-key", WRITING_STRATEGY="v701"), \
                patch.object(runner, "_inventory_skip", side_effect=stock), \
                patch.object(runner, "_dispatch", side_effect=dispatch), \
                patch("web_drivers.release_owned_browser"), patch("core.route_metrics.record_route"):
            runner._run_task(_RunSpec(mode="single", stock_limit=5), control)
            self.assertEqual(runner.state, "done", runner.message)


class ExistingSettingsTest(unittest.TestCase):
    def test_edit_tunable_retains_other_fields_and_custom_url_is_one_write(self):
        from config import story
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(config, "_WEBUI_MODEL_FILE", str(Path(tmp, "settings.json"))), \
                patch.object(story, "CLEAN_MAX_GEN_ATTEMPTS", 4), \
                patch.object(story, "CUSTOM_QUESTION_URL", ""), \
                patch.object(story, "QUESTION_SOURCE", "recommend"):
            path = Path(config._WEBUI_MODEL_FILE)
            path.write_text('{"private":42,"story_tunables":{"OLD_SETTING":"保留"}}', encoding="utf-8")
            config.set_story_tunable("CLEAN_MAX_GEN_ATTEMPTS", 2)
            with patch.object(config, "_write_json", wraps=config._write_json) as write:
                config.set_runtime_question_source("custom", custom_url=" https://www.zhihu.com/question/12 ")
                write.assert_called_once()
            result = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(result["private"], 42)
            self.assertEqual(result["story_tunables"], {"OLD_SETTING": "保留", "CLEAN_MAX_GEN_ATTEMPTS": 2})
            self.assertEqual(result["custom_question_url"], "https://www.zhihu.com/question/12")
            self.assertEqual(result["question_source"], "custom")

    def test_failed_replace_keeps_old_bytes_and_removes_private_scratch_file(self):
        from core.atomic_file import atomic_write_json
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp, "plan.json")
            file.write_bytes(b"previous")
            with patch("core.atomic_file.os.replace", side_effect=PermissionError()), \
                    self.assertRaises(PermissionError):
                atomic_write_json(file, {"x": 1})
            self.assertEqual(file.read_bytes(), b"previous")
            self.assertEqual(list(Path(tmp).iterdir()), [file])
