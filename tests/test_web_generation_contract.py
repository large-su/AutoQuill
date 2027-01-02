"""Offline contract tests for the provider-neutral generation observer."""
import unittest
from unittest import mock

from web_drivers.base import WebLLMDriver
from web_drivers.parallel import ParallelWebRunner, SlotState
from web_drivers.browser_pool import WebLoginRequired, WorkflowCancelled, generation_activity_scope
from web_drivers.yuanbao import YuanbaoDriver


class _Driver(WebLLMDriver):
    def __init__(self, samples, config=None):
        super().__init__(config or {"stable_count": 2, "max_wait": 30})
        self.samples = iter(samples)

    def _generation_probe(self):
        return next(self.samples)

    # Abstract lifecycle is irrelevant to this non-blocking contract.
    def setup(self): pass
    def input(self, prompt): pass
    def send(self): pass
    def wait_complete(self, max_wait=None): pass
    def read_result(self): pass


class GenerationContractTests(unittest.TestCase):
    def test_yuanbao_finished_thinking_but_no_reply_is_not_continued_thinking(self):
        driver = YuanbaoDriver({"max_wait": 480, "poll_interval": 2})
        sample = {"thinking_chars": 15820, "generating": True}
        driver._generation_probe = lambda: dict(sample)
        with mock.patch("web_drivers.base.time.time", return_value=1000) as clock:
            self.assertEqual(driver.poll_generation()["state"], "thinking")
            sample.update(generating=False, done=True)
            clock.return_value += 30
            self.assertEqual(driver.poll_generation()["state"], "waiting")
            clock.return_value += 11
            self.assertEqual(driver.poll_generation()["state"], "waiting")
            clock.return_value += 1
            result = driver.poll_generation()
            self.assertEqual(result["timeout_kind"], "stalled")
            self.assertIn("15820", result["error"])
            self.assertIn("已停止", result["error"])

    def test_yuanbao_waits_for_late_body_and_never_treats_idle_send_as_a_reply(self):
        driver = YuanbaoDriver({"max_wait": 480, "poll_interval": 2})
        sample = {"done": True}
        driver._generation_probe = lambda: dict(sample)
        with mock.patch("web_drivers.base.time.time", return_value=1000) as clock:
            driver.poll_generation()
            clock.return_value += 76
            self.assertEqual(driver.poll_generation()["timeout_kind"], "no_first_response")
            driver.reset_generation_poll()
            sample.update(thinking_chars=800)
            driver.poll_generation()
            clock.return_value += 10
            sample.update(thinking_chars=1450)
            driver.poll_generation()
            clock.return_value += 8
            self.assertNotEqual(driver.poll_generation()["state"], "failed")
            sample.update(text="后来，她真的来了。")
            for _ in range(3):
                clock.return_value += 2
                last = driver.poll_generation()
            self.assertEqual(last["state"], "completed")

    def test_yuanbao_stalled_thinking_leaves_time_for_recovery(self):
        from core.task_context import WebReplyStalled
        driver = YuanbaoDriver({"poll_interval": 2, "max_wait": 600})
        driver._page = mock.Mock()
        driver._page.is_closed.return_value = False
        sample = {"thinking_chars": 15820, "text": "", "generating": True}
        driver._generation_probe = lambda: dict(sample)
        with mock.patch("web_drivers.base.time.time", return_value=1000) as clock, \
                mock.patch("web_drivers.base.dispatch_prompt"):
            # A transient re-render to zero and back is not progress.
            def advance(_):
                clock.return_value += 30
                sample["thinking_chars"] = 0 if clock.return_value == 1030 else 15820
            driver._page.wait_for_timeout.side_effect = advance
            with self.assertRaisesRegex(WebReplyStalled, "无正文"):
                driver.generate("写作")
        status = driver.active_generation_status()
        self.assertEqual(status["timeout_kind"], "stalled")
        self.assertEqual(status["elapsed"], 90)
        self.assertTrue(driver._session_broken)

    def test_yuanbao_redisplay_after_body_does_not_count_as_empty_stall(self):
        driver = YuanbaoDriver({"max_wait": 480})
        sample = {"thinking_chars": 1500, "text": "我握住了", "generating": True}
        driver._generation_probe = lambda: dict(sample)
        with mock.patch("web_drivers.base.time.time", return_value=1000) as clock:
            self.assertEqual(driver.poll_generation()["state"], "generating")
            sample["text"] = ""
            clock.return_value += 120
            self.assertNotEqual(driver.poll_generation()["state"], "failed")

    def test_yuanbao_progressing_thoughts_survive_long_generation(self):
        driver = YuanbaoDriver({"poll_interval": 2, "max_wait": 600})
        sample = {"text": "", "generating": True}
        driver._generation_probe = lambda: dict(sample)
        with mock.patch("web_drivers.base.time.time", return_value=1000) as clock:
            for i in range(4):
                clock.return_value += 80
                sample["thinking_chars"] = 1000 * (i + 1)
                self.assertEqual(driver.poll_generation()["state"], "thinking")
            sample.update(text="正文。", generating=False, done=True)
            clock.return_value += 80
            for _ in range(3):
                status = driver.poll_generation()
            self.assertEqual(status["state"], "completed")

    def test_yuanbao_abrupt_dialogue_end_can_resume_or_raise_interruption(self):
        from web_drivers.browser_pool import WebResponseInterrupted
        driver = YuanbaoDriver({"stable_count": 2, "max_wait": 600})
        sample = {"text": "他看了半天，脸色变了。\n\n「这", "done": True}
        driver._generation_probe = lambda: dict(sample)
        with mock.patch("time.monotonic", return_value=10) as clock:
            for _ in range(3):
                self.assertEqual(driver.poll_generation()["state"], "generating")
            clock.return_value += 3
            sample["text"] += "是我的。」"
            for _ in range(3):
                status = driver.poll_generation()
            self.assertEqual(status["state"], "completed")
            driver.reset_generation_poll()
            sample["text"] = "他看了半天，脸色变了。\n\n「这"
            for _ in range(3):
                self.assertEqual(driver.poll_generation()["state"], "generating")
            clock.return_value += 15
            with self.assertRaises(WebResponseInterrupted):
                driver.poll_generation()
            self.assertFalse(driver._completed)

    def test_deepseek_growth_restarts_stability_before_parallel_completion(self):
        from web_drivers.deepseek import DeepSeekDriver
        driver = DeepSeekDriver({'url': 'https://chat.deepseek.com/', 'stable_count': 2, 'max_wait': 60})
        driver._raise_if_logged_out = lambda *a: None
        driver._stop_button_present = lambda: False
        sizes = iter([100, 100, 100, 120, 120, 120, 120])
        driver._read_probe = lambda: {'main': '字' * next(sizes), 'think_len': 0}
        slot = SlotState(0, driver)
        runner = ParallelWebRunner(num_slots=1)
        states = [runner._poll(slot) for _ in range(7)]
        self.assertEqual(states[:6], ['CONTINUING'] * 6)
        self.assertEqual(states[-1], 'DONE')

    def test_shared_wait_checks_cancellation_before_sampling(self):
        driver = _Driver([])
        driver._page_instance = mock.Mock(side_effect=AssertionError('must not access page'))
        with mock.patch('web_drivers.browser_pool._check_cancel', side_effect=WorkflowCancelled('stop')):
            with self.assertRaises(WorkflowCancelled):
                WebLLMDriver.wait_complete(driver)

    def test_doubao_card_and_chapter_tail_keep_distinct_completion_semantics(self):
        from web_drivers.doubao import DoubaoDriver
        driver = DoubaoDriver({'url': 'https://www.doubao.com/chat/', 'stable_count': 2, 'max_wait': 60})
        tracker = {'stable': 2, 'stop_seen': True}
        self.assertTrue(driver._generation_completed({'text': '', 'card': True, 'generating': False}, tracker))
        self.assertFalse(driver._generation_completed({'text': '', 'card': True, 'generating': True}, tracker))
        self.assertFalse(driver._generation_completed({'text': '正文\n\n## **2**', 'card': False, 'generating': False}, tracker))

    def test_observer_logs_actual_growth_as_frontend_progress(self):
        driver = _Driver([{'text': '正文', 'generating': True}, {'text': '', 'thinking_chars': 30, 'generating': True}])
        with self.assertLogs('web_drivers.base', level='INFO') as logs:
            driver.poll_generation()
            driver.poll_generation()
        self.assertTrue(any('故事生成中… 已生成 2 字' in line for line in logs.output))
        self.assertTrue(any('模型思考中… 已思考 30 字符' in line for line in logs.output))

    def test_typed_login_and_cancel_errors_are_not_converted_to_failed(self):
        for error in (WebLoginRequired("login"), WorkflowCancelled("stop")):
            driver = _Driver([])
            driver._generation_probe = mock.Mock(side_effect=error)
            with self.assertRaises(type(error)):
                driver.poll_generation()

    def test_activity_callback_contains_deadline_and_is_readable(self):
        seen = []
        driver = _Driver([{"text": "", "generating": True}])
        with generation_activity_scope(lambda driver_id, sample: seen.append(sample)):
            snapshot = driver.poll_generation(max_wait=30)
        self.assertEqual(driver.active_generation_status(), snapshot)
        self.assertEqual(seen[-1]["state"], "thinking")
        self.assertGreater(seen[-1]["deadline"], seen[-1]["at"])

    def test_completion_requires_site_evidence_or_stable_reply(self):
        driver = _Driver([
            {"text": "answer", "generating": True},
            {"text": "answer", "generating": False},
            {"text": "answer", "generating": False},
        ])
        self.assertEqual(driver.poll_generation()["state"], "generating")
        # A site-specific stop control was observed, then disappeared: that is
        # stronger completion evidence than waiting for a third stable sample.
        self.assertEqual(driver.poll_generation()["state"], "completed")

    def test_waiting_has_observable_state_but_does_not_fake_progress(self):
        driver = _Driver([{"text": "", "generating": False}],
                         {"stable_count": 2, "max_wait": 30})
        result = driver.poll_generation()
        self.assertEqual(result["state"], "waiting")
        self.assertFalse(result["progressed"])
        self.assertEqual(result["text"], "")

    def test_parallel_uses_public_generation_contract(self):
        driver = _Driver([{"text": "x" * 600, "generating": False,
                           "done": True}])
        driver.config = {"stable_count": 2, "max_wait": 30}
        slot = SlotState(0, driver)
        slot.status = SlotState.GENERATING
        slot.start_time = 1
        runner = ParallelWebRunner(num_slots=1, scan_interval=0)
        with mock.patch("web_drivers.parallel.time.time", return_value=2):
            self.assertEqual(runner._poll(slot), "DONE")


if __name__ == "__main__":
    unittest.main()
