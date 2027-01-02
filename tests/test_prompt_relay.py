"""接力工作台使用真实本地台账和临时数据目录，不接入浏览器或模型。"""

import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from applications.zhihu_story.browser_write import DraftConflict, WriteActionsMixin
from applications.zhihu_story.browser_utils import story_markdown_to_html
from config import story as settings
from core import evolution, paths, story_studio, topic_ledger
from workflows import prompt_relay as relay
from workflows.zhihu import ZhihuWorkflow


URL = "https://www.zhihu.com/question/123"
STORY = "我推开那扇门，门外站着失踪十年的父亲。"
PARAGRAPH = "我提着探杆往前走了半条巷子，脚边那口老井又冒出一缕冷风，秦怀安笑着递过一根烟，眼神却直勾勾钉在我袖口。"


class PromptRelayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.replace(paths, "DATA_ROOT", tmp.name)
        self.replace(settings, "AUTHOR_PROFILE", "")
        self.replace(settings, "STORY_DIVERSITY_LEDGER_ENABLE", True)
        self.replace(settings, "RECENT_NAMES_AVOID_ENABLE", True)
        self.close = self.replace(relay, "close_shared_browser", Mock())
        self.browser = Mock()
        self.browser.is_logged_in.return_value = True
        self.browser.check_answerable.return_value = True, ""
        self.browser.publish_story.return_value = True
        self.open = self.replace(ZhihuWorkflow, "_browser", Mock(return_value=self.browser))
        self.calls = self.replace(story_studio, "_StudioCalls", Mock(side_effect=AssertionError))
        self.addCleanup(self.calls.assert_not_called)

    def replace(self, obj, name, value):
        p = patch.object(obj, name, value)
        self.addCleanup(p.stop)
        return p.start()

    def prepare(self, title="你遇到过什么奇怪的事？"):
        with patch.object(ZhihuWorkflow, "extract_content",
                          return_value=(title, "山里住着一个猎人。", {"likes": 200}, URL)):
            result = relay.prepare_relay_tasks()
        self.assertTrue(result["ok"], result["error"])
        return result["created"][0]["id"]

    def test_auto_selection_avoid_prompt_and_partial_persistence(self):
        self.replace(settings, "QUESTION_SELECT_MODE", "manual")
        self.replace(settings, "QUESTION_SOURCE", "custom")
        old = self.prepare()
        topic_ledger.record(URL + "4")
        calls = []

        def extract(wf, extra_avoid, batch_texts):
            calls.append((wf.auto_recommend, extra_avoid, batch_texts))
            if len(calls) == 2:
                self.assertEqual(len(relay.list_relay_tasks()), 2)
                raise RuntimeError("没有更多候选")
            wf.last_topic_meta = dict(q_topics=["小说"], q_topic_tier="story", q_daily_pv=110000,
                                      q_new_answers=3, q_ref_likes=500, q_source_pool="radar")
            return "老井里有什么？", "井底是一条河。", {}, URL + "5/answer/9"

        with patch.object(ZhihuWorkflow, "extract_content", extract), \
                patch.object(story_studio, "recent_character_names", return_value=["陆遥"]), \
                patch.object(story_studio.DiversityLedger, "recent_avoid_prompt", return_value="少写校园"):
            result = relay.prepare_relay_tasks(3, prepared_by="automation")
        self.assertEqual((result["ok"], result["count"], result["requested"]), (True, 1, 3))
        self.assertIn("候选", result["error"])
        card, previous = relay.list_relay_tasks()
        self.assertEqual(previous["id"], old)
        self.assertEqual(card["topic_tier"], "story")
        self.assertEqual(card["topics"], ["小说"])
        self.assertEqual(card["ref_likes"], 500)
        self.assertEqual(card["prepared_by"], "automation")
        self.assertEqual(card["ref_chars"], len(card["reference_answer"]))
        for text in ("老井里有什么", "陆遥", "少写校园"):
            self.assertIn(text, card["prompt"])
        self.assertTrue(calls[0][0])
        self.assertTrue({"123", "1234", URL, URL + "4"} <= calls[0][1])
        self.assertTrue({"1235", URL + "5"} <= calls[1][1])
        self.assertEqual([len(c[2]) for c in calls], [0, 1])
        self.assertEqual((settings.QUESTION_SELECT_MODE, settings.QUESTION_SOURCE), ("manual", "custom"))
        self.close.assert_called_with(only_if_owner=True)

    def test_count_cancellation_and_login(self):
        from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
        for n in (0, 4, True, 1.0, "2"):
            with self.assertRaises(ValueError):
                relay.prepare_relay_tasks(n)
        with self.assertRaises(relay.WorkflowCancelled):
            relay.prepare_relay_tasks(should_stop=lambda: True)
        with patch.object(ZhihuWorkflow, "extract_content", side_effect=ZhihuLoginRequired("登录")):
            with self.assertRaises(ZhihuLoginRequired):
                relay.prepare_relay_tasks()
        self.assertEqual(self.close.call_count, 2)
        self.assertEqual(relay.list_relay_tasks(), [])

    def test_retention_recovery_and_atomic_failure(self):
        task_id = self.prepare()
        card = relay.get_relay_task(task_id)
        rows = [dict(card, qid=str(i), id=str(i)) for i in range(50)]
        rows[3]["status"] = rows[27]["status"] = "discarded"
        rows[48]["status"] = "saved"
        relay._write(rows)
        relay._insert(card)
        self.assertEqual(len(relay.list_relay_tasks()), 50)
        with self.assertRaises(KeyError):
            relay.get_relay_task("27")
        for i in (51, 52):
            relay._insert(dict(card, id=str(i), qid=str(i)))
        self.assertFalse({"3", "48"} & {c["id"] for c in relay.list_relay_tasks()})
        self.assertEqual(relay.get_relay_task("49")["status"], "prepared")
        relay._save_update(task_id, status="saving")
        self.assertEqual(relay.get_relay_task(task_id)["status"], "needs_review")
        with patch("core.atomic_file.os.replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                relay.discard_relay_task(task_id)
        self.assertFalse(relay._path().with_suffix(".json.tmp").exists())
        self.assertEqual(relay.discard_relay_task(task_id)["status"], "discarded")
        with self.assertRaises(relay.RelayConflict):
            relay.check_relay_story(task_id, STORY)
        relay.delete_relay_task(task_id)
        with self.assertRaises(KeyError):
            relay.get_relay_task(task_id)

    def test_full_queue_never_evicts_active_work(self):
        card = relay.get_relay_task(self.prepare())
        states = ("prepared", "checked", "needs_review", "saving")
        rows = [dict(card, id=str(i), qid=str(i), status=states[i % 4]) for i in range(50)]
        relay._write(rows)
        with patch.object(relay, "_SAVING", {c["id"] for c in rows if c["status"] == "saving"}):
            with self.assertRaisesRegex(relay.RelayConflict, "已达上限（50 张）"):
                relay._insert(card)
            self.assertEqual(relay.list_relay_tasks(), rows)

    def test_stale_check_rejected_before_evaluating_or_replacing_text(self):
        task_id = self.prepare()
        current = relay.check_relay_story(task_id, STORY, expected_revision=1)
        with patch.object(relay, "_evaluate") as evaluate:
            with self.assertRaises(relay.RelayConflict):
                relay.check_relay_story(task_id, "旧稿", expected_revision=1)
            evaluate.assert_not_called()
        self.assertEqual(relay.get_relay_task(task_id), current)

    def test_check_is_local_and_quality_hold_can_be_forced(self):
        task_id = self.prepare()
        for raw in ("  ", "无" * 200001):
            with self.assertRaises(ValueError):
                relay.check_relay_story(task_id, raw)
        with self.assertRaises(relay.RelayQualityError) as error:
            relay.save_relay_to_draft(task_id, raw_story=STORY, expected_revision=1)
        self.assertTrue(error.exception.can_force_save)
        card = relay.get_relay_task(task_id)
        self.assertEqual((card["status"], card["revision"]), ("checked", 2))
        self.assertTrue(card["revision_prompt"])
        result = card["check_result"]
        self.assertFalse(result["ok"])
        self.assertTrue(result["can_force_save"])
        self.assertTrue(result["structural_issues"])
        with self.assertRaises(relay.RelayConflict):
            relay.save_relay_to_draft(task_id, raw_story="修改稿", expected_revision=1, force=True)
        self.assertEqual(relay.get_relay_task(task_id)["raw_story"], STORY)
        self.open.assert_not_called()

    def test_content_contamination_never_forceable(self):
        task_id = self.prepare()
        raw = "<think>内部推理过程</think>\n" + STORY
        with self.assertRaisesRegex(ValueError, "非故事"):
            relay.save_relay_to_draft(task_id, raw_story=raw, force=True)
        result = relay.get_relay_task(task_id)["check_result"]
        self.assertTrue(result["content_issues"])
        self.assertFalse(result["can_force_save"])
        self.open.assert_not_called()

    def test_section_rescue_requires_original_floor_and_regular_title(self):
        task_id = self.prepare()
        short = "\n".join([PARAGRAPH] * 120)[:2999]
        result = relay.check_relay_story(task_id, short)["check_result"]
        self.assertFalse(result["rescued_sections"])
        self.assertTrue(any("篇幅不足3000字" in issue for issue in result["hard_issues"]))
        long = "\n\n".join([PARAGRAPH] * 135)
        result = relay.check_relay_story(task_id, long)["check_result"]
        self.assertTrue(result["rescued_sections"])
        self.assertGreaterEqual(result["chapters"], 5)
        relay._save_update(task_id, title="如何用100字写一个故事？")
        result = relay.check_relay_story(task_id, long)["check_result"]
        self.assertFalse(result["rescued_sections"])

    def test_conflict_does_not_touch_editor_or_generate_md(self):
        task_id = self.prepare()
        self.browser.get_draft_content.return_value = "<p>人工草稿</p>"
        result = relay.save_relay_to_draft(task_id, raw_story=STORY, force=True)
        self.assertTrue(result["conflict"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["task"]["status"], "needs_review")
        self.assertIn("避免覆盖", result["task"]["save_note"])
        self.browser.get_draft_content.assert_called_once_with("123", raise_on_error=True)
        self.browser.publish_story.assert_not_called()
        self.assertFalse(Path(paths.data("output")).exists())

    def test_fetch_failure_unanswerable_and_cancellation_release_claim(self):
        task_id = self.prepare()
        relay.check_relay_story(task_id, STORY)
        self.browser.check_answerable.return_value = False, "问题已关闭"
        with self.assertRaisesRegex(RuntimeError, "关闭"):
            relay.save_relay_to_draft(task_id, force=True)
        self.browser.get_draft_content.assert_not_called()
        self.browser.check_answerable.return_value = True, ""
        self.browser.get_draft_content.side_effect = RuntimeError("读取失败")
        with self.assertRaisesRegex(RuntimeError, "读取失败"):
            relay.save_relay_to_draft(task_id, force=True)
        with self.assertRaises(relay.WorkflowCancelled):
            relay.save_relay_to_draft(task_id, force=True, should_stop=lambda: True)
        self.browser.publish_story.assert_not_called()
        self.assertEqual(relay.get_relay_task(task_id)["status"], "needs_review")
        self.assertEqual(self.close.call_count, 4)

    def assert_attribution(self, task):
        self.assertEqual(task["status"], "saved")
        self.assertEqual(Path(task["md_path"]).read_text(encoding="utf-8"), task["formatted_story"])
        data = json.loads(evolution._path().read_text(encoding="utf-8"))
        generation, = data["generations"]
        draft, = data["drafts"]
        self.assertEqual(generation["model_chain"]["channel"], "manual_relay")
        self.assertEqual(draft["generation_id"], generation["id"])
        rendered = story_markdown_to_html(task["formatted_story"])
        self.assertEqual(draft["content_fingerprint"], evolution.content_fingerprint(rendered))
        row, = topic_ledger._iter_recent_records()
        self.assertEqual((row["source"], row["session_id"]), ("manual_relay", task["id"]))
        self.assertEqual(len(story_studio.DiversityLedger()._read()), 1)

    def test_full_write_is_idempotent_and_lock_is_free_during_io(self):
        task_id = self.prepare()
        def open_question(*args, **kwargs):
            observed = []
            t = threading.Thread(target=lambda: observed.append(relay.get_relay_task(task_id)["status"]))
            t.start()
            t.join(timeout=3)
            self.assertEqual(observed, ["saving"])
            for fn in (relay.delete_relay_task, relay.discard_relay_task, relay.save_relay_to_draft):
                with self.assertRaises(relay.RelayConflict):
                    fn(task_id)

        self.browser.open_question.side_effect = open_question
        self.browser.get_draft_content.side_effect = ["", f"<p>{STORY}</p>"]
        result = relay.save_relay_to_draft(task_id, raw_story=STORY, force=True, expected_revision=1)
        self.assertTrue(result["ok"])
        self.assert_attribution(result["task"])
        self.browser.publish_story.assert_called_once_with(STORY, question_url=URL, require_empty=True)
        self.open.reset_mock()
        for raw in (None, STORY, STORY + "\n"):
            self.assertTrue(relay.save_relay_to_draft(task_id, raw_story=raw)["already_saved"])
        with self.assertRaises(relay.RelayConflict):
            relay.save_relay_to_draft(task_id, raw_story="其他稿件")
        rechecked = relay.check_relay_story(task_id, STORY)
        self.assertEqual((rechecked["status"], rechecked["revision"]), ("saved", 3))
        with self.assertRaises(relay.RelayConflict):
            relay.check_relay_story(task_id, "其他稿件")
        self.open.assert_not_called()

    def test_existing_same_text_relinks_without_editor(self):
        task_id = self.prepare()
        self.browser.get_draft_content.return_value = f"<p>{STORY}</p>"
        result = relay.save_relay_to_draft(task_id, raw_story=STORY, force=True)
        self.browser.publish_story.assert_not_called()
        self.assert_attribution(result["task"])

    def test_markdown_matches_rendered_server_before_and_after_write(self):
        task_id = self.prepare()
        raw = "## **1**\n\n我看见**父亲**站在门外。"
        html = "<p><b>1</b></p><p>我看见<strong>父亲</strong>站在门外。</p>"
        self.browser.get_draft_content.side_effect = ["", html, html]
        first = relay.save_relay_to_draft(task_id, raw_story=raw, force=True)["task"]
        self.assert_attribution(first)
        relay._save_update(task_id, status="needs_review")
        saved = relay.save_relay_to_draft(task_id, force=True)["task"]
        self.assert_attribution(saved)
        self.browser.publish_story.assert_called_once()

    def test_generation_crash_before_card_update_reuses_deterministic_file(self):
        task_id = self.prepare()
        self.browser.get_draft_content.side_effect = ["", "", STORY]
        original = relay._save_update

        def interrupt(task_id, **updates):
            if "md_path" in updates:
                raise OSError("卡片写入中断")
            return original(task_id, **updates)

        with patch.object(relay, "_save_update", interrupt), self.assertRaises(OSError):
            relay.save_relay_to_draft(task_id, raw_story=STORY, force=True)
        self.assertFalse(relay.get_relay_task(task_id)["md_path"])
        saved = relay.save_relay_to_draft(task_id, raw_story=STORY, force=True)["task"]
        output = Path(paths.data("output"))
        self.assertEqual(list(output.glob("*.md")), [output / f"story_relay_{task_id}_r2.md"])
        self.assert_attribution(saved)

    def test_ledger_crash_after_append_does_not_append_again(self):
        task_id = self.prepare()
        self.browser.get_draft_content.return_value = STORY
        record = relay.feedback_loop.record_story_published

        def interrupt(*args):
            record(*args)
            raise OSError("落账后中断")

        with patch.object(relay.feedback_loop, "record_story_published", interrupt), self.assertRaises(OSError):
            relay.save_relay_to_draft(task_id, raw_story=STORY, force=True)
        self.assertFalse(relay.get_relay_task(task_id).get("topic_recorded"))
        self.assert_attribution(relay.save_relay_to_draft(task_id, force=True)["task"])
        self.browser.publish_story.assert_not_called()

    def test_ledger_key_includes_source_session_and_canonical_question(self):
        meta = {"source": "manual_relay", "session_id": "one"}
        topic_ledger.record(URL, meta=meta)
        topic_ledger.record(URL + "/answer/42", meta=meta)
        topic_ledger.record(URL + "4", meta=meta)
        topic_ledger.record(URL, meta=dict(meta, session_id="two"))
        topic_ledger.record(URL, meta=dict(meta, source="manual"))
        self.assertEqual(len(list(topic_ledger._iter_recent_records())), 4)
        with patch.object(Path, "open", side_effect=PermissionError("读取失败")), self.assertRaises(OSError):
            topic_ledger.record(URL, meta=meta)
        with patch.object(topic_ledger, "append_row", side_effect=OSError("磁盘已满")), self.assertRaises(OSError):
            topic_ledger.record(URL, meta=dict(meta, session_id="disk-full"))

    def test_clean_story_saves_without_force_and_repairs_interrupted_generation(self):
        task_id = self.prepare()
        card = relay.check_relay_story(task_id, "\n\n".join([PARAGRAPH] * 135))
        self.assertTrue(card["check_result"]["ok"])
        self.assertEqual(card["revision_prompt"], "")
        story = card["formatted_story"]
        self.browser.get_draft_content.side_effect = ["", story, story]
        with patch.object(evolution, "record_generation", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "演进记录"):
                relay.save_relay_to_draft(task_id)
        self.assertEqual(relay.get_relay_task(task_id)["status"], "needs_review")
        self.assert_attribution(relay.save_relay_to_draft(task_id)["task"])
        self.browser.publish_story.assert_called_once()

    def test_save_rejects_competing_edit_during_local_check(self):
        task_id = self.prepare()
        evaluate = relay._evaluate

        def concurrent_edit(card, raw):
            with patch.object(relay, "_evaluate", evaluate):
                relay.check_relay_story(task_id, "另一个标签页的正文")
            return evaluate(card, raw)

        with patch.object(relay, "_evaluate", concurrent_edit):
            with self.assertRaises(relay.RelayConflict):
                relay.save_relay_to_draft(task_id, raw_story=STORY, expected_revision=1, force=True)
        self.assertEqual(relay.get_relay_task(task_id)["raw_story"], "另一个标签页的正文")
        self.open.assert_not_called()

    def test_prefix_match_does_not_count_as_saved_then_reuses_md(self):
        task_id = self.prepare()
        raw = STORY * 5
        relay.check_relay_story(task_id, raw)
        self.browser.get_draft_content.side_effect = ["", raw[:65] + "结尾被截断", raw]
        with self.assertRaisesRegex(RuntimeError, "全文"):
            relay.save_relay_to_draft(task_id, force=True)
        failed = relay.get_relay_task(task_id)
        self.assertEqual(failed["status"], "needs_review")
        self.assertEqual(json.loads(evolution._path().read_text(encoding="utf-8"))["drafts"], [])
        self.assertFalse(topic_ledger.load_seen_urls())
        saved = relay.save_relay_to_draft(task_id, force=True)["task"]
        self.assertEqual(saved["md_path"], failed["md_path"])
        self.assert_attribution(saved)
        self.browser.publish_story.assert_called_once()


class DraftGuardTests(unittest.TestCase):
    def test_guard_install_failure_and_keyboard_exception_cleanup(self):
        browser = WriteActionsMixin()
        browser.page = Mock(url="about:blank")
        editor = Mock()
        editor.inner_html.return_value = ""
        browser._safe_evaluate = Mock(side_effect=[True, None, False])
        with self.assertRaisesRegex(RuntimeError, "安装剪贴板校验"):
            browser._paste_rich(editor, "<p>正文</p>", "正文", require_empty=True)
        browser.page.keyboard.press.assert_not_called()
        browser._safe_evaluate = Mock(side_effect=[True, True, False])
        browser.page.keyboard.press.side_effect = RuntimeError("按键失败")
        with self.assertRaisesRegex(RuntimeError, "按键失败"):
            browser._paste_rich(editor, "<p>正文</p>", "正文", require_empty=True)
        self.assertIn("removeEventListener", browser._safe_evaluate.call_args.args[0])
        browser.page.keyboard.press.side_effect = None
        browser._safe_evaluate = Mock(return_value=True)
        browser._paste_rich(editor, "<p>正文</p>", "正文")
        browser._safe_evaluate.assert_called_once()

    def test_strict_fetch_distinguishes_failure_from_empty(self):
        browser = WriteActionsMixin()
        browser._safe_evaluate = Mock(side_effect=[None, None, ""])
        self.assertEqual(browser.get_draft_content("123"), "")
        with self.assertRaises(RuntimeError):
            browser.get_draft_content("123", raise_on_error=True)
        self.assertEqual(browser.get_draft_content("123", raise_on_error=True), "")

    def test_changed_draft_rechecked_before_select_all(self):
        browser = WriteActionsMixin()
        browser.page = Mock()
        browser._find_write_button = Mock(return_value=True)
        browser._extract_question_id = Mock(return_value="123")
        browser.get_draft_content = Mock(return_value="<p>另一端刚刚保存的内容</p>")
        browser._safe_evaluate = Mock()
        with self.assertRaises(DraftConflict):
            browser.publish_story(STORY, question_url=URL, require_empty=True)
        browser._safe_evaluate.assert_not_called()
        browser.page.keyboard.press.assert_not_called()

    def test_guard_protects_images_and_unsynced_editor_without_select_all(self):
        browser = WriteActionsMixin()
        browser.page = Mock()
        browser._find_write_button = Mock(return_value=True)
        browser._extract_question_id = Mock(return_value="123")
        browser.get_draft_content = Mock(side_effect=['<p><img src="x"></p>', "", ""])
        editor = browser.page.locator.return_value.first
        editor.inner_html.side_effect = ["<p>未同步</p>", "<p><br></p>"]
        browser._paste_rich = Mock()
        browser.wait_draft_content = Mock(return_value=True)
        for _ in range(2):
            with self.assertRaises(DraftConflict):
                browser.publish_story(STORY, question_url=URL, require_empty=True)
        browser._paste_rich.assert_not_called()
        self.assertTrue(browser.publish_story(STORY, question_url=URL, require_empty=True))
        browser._paste_rich.assert_called_once()
        browser.page.keyboard.press.assert_not_called()

    def test_v681_wait_draft_decodes_entities_and_checks_full_fingerprint(self):
        from applications.zhihu_story.browser_utils import build_draft_marker, clean_story_markdown
        from core.evolution import content_fingerprint
        browser = WriteActionsMixin()
        browser.page = Mock()
        # 包含尖括号标记（位于前 60 字之外）+ 零宽字符 + #话题文本，验证无二次 HTML 解析吞字与 marker 一致性
        story = "前" * 60 + "<END>尾"
        html = story_markdown_to_html(story)
        self.assertIn("&lt;END&gt;", html)
        fp = content_fingerprint(html)
        # 丢掉 <END> 的残缺草稿绝不能通过指纹校验
        damaged_html = "<p>" + "前" * 60 + "尾</p>"
        self.assertNotEqual(content_fingerprint(damaged_html), fp)
        browser.get_draft_content = Mock(side_effect=[damaged_html, html])
        self.assertTrue(browser.wait_draft_content(build_draft_marker(story), timeout=10, expected_fingerprint=fp))
        self.assertEqual(browser.get_draft_content.call_count, 2)
        # #我和他、零宽字符与独立 ### 行在 HTML 渲染和 marker 归一化上严格一致
        for sample in ("#我和他走在老巷口。", "甲\u200b乙丙丁", "我走进屋。\n\n###\n\n他没说话。"):
            rendered = story_markdown_to_html(sample)
            marker = build_draft_marker(clean_story_markdown(sample))
            browser.get_draft_content = Mock(return_value=rendered)
            self.assertTrue(browser.wait_draft_content(marker, timeout=5, expected_fingerprint=content_fingerprint(rendered)))

    def test_v681_non_guarded_clipboard_failure_falls_back_without_ctrl_v(self):
        browser = WriteActionsMixin()
        browser.page = Mock(url="https://www.zhihu.com/question/123")
        editor = Mock()
        # _safe_evaluate 捕获 JS 异常返回 None 时，非接力通道也必须降级 fill 绝不按 Ctrl+V 粘贴旧剪贴板
        browser._safe_evaluate = Mock(return_value=None)
        browser._paste_rich(editor, "<p>正文</p>", "正文", require_empty=False)
        editor.fill.assert_called_once_with("正文")
        browser.page.keyboard.press.assert_not_called()

    def test_v681_publish_already_done_never_treats_draft_read_error_as_published(self):
        browser = WriteActionsMixin()
        browser.page = Mock(url="https://www.zhihu.com/question/123")
        browser._extract_question_id = Mock(return_value="123")
        for bad_res in (None, {"ok": False, "status": 500, "content": None},
                        {"ok": False, "status": 429, "content": None}):
            browser._safe_evaluate = Mock(return_value=bad_res)
            done, _, _ = browser._publish_already_done(trust_draft=True, qid="123")
            self.assertFalse(done)
        # 仅当服务端明确返回空草稿时才确认已发布
        browser._safe_evaluate = Mock(return_value={"ok": True, "status": 200, "content": ""})
        done, _, _ = browser._publish_already_done(trust_draft=True, qid="123")
        self.assertTrue(done)
        # 草稿箱列表求值失败或导航返回 503/跳转错误页时，_draft_still_pending 必须返回 None（未知），绝不误判已发布
        browser._list_draft_cards_raw = Mock(return_value=None)
        self.assertIsNone(browser._draft_still_pending("123"))
        browser._list_draft_cards_raw = Mock(return_value=[])
        self.assertFalse(browser._draft_still_pending("123"))
        # 直接走真实 _list_draft_cards_raw：HTTP 503 错误页即使 DOM 返回空数组也必须返回 None
        browser2 = WriteActionsMixin()
        browser2.page = Mock(url="https://www.zhihu.com/creator/manage/creation/draft")
        browser2.page.goto.return_value = Mock(status=503)
        browser2._safe_evaluate = Mock(return_value=[])
        self.assertIsNone(browser2._draft_still_pending("123"))
        # 跳转到非草稿页（含带 ?next=/creator/manage/creation/draft 查询参数的风控页）也必须返回 None
        browser2.page.goto.return_value = Mock(status=200)
        for bad_url in (
            "https://www.zhihu.com/account/unhuman",
            "https://www.zhihu.com/account/unhuman?next=/creator/manage/creation/draft",
            "https://evil.example/creator/manage/creation/draft",
        ):
            browser2.page.url = bad_url
            with patch("applications.zhihu_story.browser_write.time.sleep"):
                self.assertIsNone(browser2._draft_still_pending("123"))
        # 停在正确草稿页但页面壳未就绪（返回 False）→ 仍返回 None；页面壳就绪且为空 → 返回 False
        browser2.page.url = "https://www.zhihu.com/creator/manage/creation/draft?type=answer"
        with patch("applications.zhihu_story.browser_write.time.sleep"):
            browser2._safe_evaluate = Mock(side_effect=[True] * 6 + [[], False])
            self.assertIsNone(browser2._draft_still_pending("123"))
            browser2._safe_evaluate = Mock(side_effect=[True] * 6 + [[], True])
            self.assertFalse(browser2._draft_still_pending("123"))
            # 滚动后跳到无关页且返回无关卡片 → 也必须返回 None
            calls = []
            def _redirect_during_scroll(js, *args):
                calls.append(js)
                if len(calls) == 6:
                    browser2.page.url = "https://www.zhihu.com/creator/manage/creation/all"
                return [{"qid": "999"}] if "CreationCard" in js else True
            browser2.page.url = "https://www.zhihu.com/creator/manage/creation/draft?type=answer"
            browser2._safe_evaluate = _redirect_during_scroll
            self.assertIsNone(browser2._draft_still_pending("123"))

    def test_v681_guarded_editor_selector_excludes_bare_draft_editor(self):
        browser = WriteActionsMixin()
        browser.page = Mock()
        browser._find_write_button = Mock(return_value=True)
        browser._extract_question_id = Mock(return_value="123")
        browser.get_draft_content = Mock(return_value="")
        editor = browser.page.locator.return_value.first
        editor.inner_html.return_value = "<p><br></p>"
        browser._paste_rich = Mock()
        browser.wait_draft_content = Mock(return_value=True)
        self.assertTrue(browser.publish_story(STORY, question_url=URL, require_empty=True))
        sel = browser.page.locator.call_args.args[0]
        parts = [p.strip() for p in sel.split(",")]
        self.assertNotIn('.public-DraftEditor-content[contenteditable="true"]', parts)
        self.assertTrue(all("AnswerForm" in p or "QuestionAnswers-answerAdd" in p for p in parts))

    def test_v681_edit_answer_button_recovers_matching_draft_and_detects_conflict_or_published(self):
        with patch.object(ZhihuWorkflow, "_browser", return_value=Mock()) as open_mock:
            browser = open_mock.return_value
            browser.is_logged_in.return_value = True
            browser.page = Mock(url=URL)
            browser.publish_story.return_value = True
            with tempfile.TemporaryDirectory() as tmp_dir, \
                 patch.object(paths, "DATA_ROOT", tmp_dir), \
                 patch.object(relay, "close_shared_browser"), \
                 patch.object(ZhihuWorkflow, "extract_content",
                              return_value=("测试题", "山里住着猎人。", {"likes": 200}, URL)):
                task_id = relay.prepare_relay_tasks()["created"][0]["id"]
                relay.check_relay_story(task_id, STORY)
                # 1) 页面跳到 /signin 时即使 cookie 仍在也要报 ZhihuLoginRequired
                from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
                browser.page.url = "https://www.zhihu.com/signin?next=..."
                with self.assertRaises(ZhihuLoginRequired):
                    relay.save_relay_to_draft(task_id, force=True)
                browser.page.url = URL
                # 2) 「编辑回答」但草稿为空 → 确实已发布过回答
                browser.check_answerable.return_value = (False, "检测到「编辑回答」——此问题下已答过回答，不能重复发布，跳过")
                browser.get_draft_content.return_value = ""
                with self.assertRaisesRegex(RuntimeError, "编辑回答"):
                    relay.save_relay_to_draft(task_id, force=True)
                # 3) 「编辑回答」且服务端存在不同草稿 → 明确报 DraftConflict
                browser.get_draft_content.return_value = "<p>别的人工草稿</p>"
                conflict_res = relay.save_relay_to_draft(task_id, force=True)
                self.assertTrue(conflict_res["conflict"])
                # 4) 「编辑回答」且服务端正是同一篇草稿 → 幂等恢复成功，不重复写编辑器
                browser.get_draft_content.return_value = f"<p>{STORY}</p>"
                ok_res = relay.save_relay_to_draft(task_id, force=True)
                self.assertTrue(ok_res["ok"])
                self.assertEqual(ok_res["task"]["status"], "saved")
                browser.publish_story.assert_not_called()
