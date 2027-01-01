# -*- coding: utf-8 -*-
"""v6.7.1 网页路由可观测性、浏览器单次生命周期、Cookie 净化与篇幅/排版专项回归。"""

import json
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from unittest import mock
from unittest.mock import patch

import config
from config import story as settings
from core import story_studio as studio
from core.story_length import resolve_studio_length_policy
from core.zhihu_format import (
    auto_insert_section_numbers,
    format_zhihu_story,
    zhihu_format_audit,
)
from web_drivers.browser_pool import (
    WebAccountRestricted,
    WebGenerationTimeout,
    WebLoginRequired,
    WebModelUnavailable,
    WebPromptNotConfirmed,
    WebRateLimited,
    WebVerificationRequired,
)
from web_drivers.deepseek_auth import DeepSeekAuthObserver


class DeepSeekObserverV671Test(unittest.TestCase):
    def setUp(self):
        self.page = mock.Mock()
        self.callbacks = {}

        def _register(event, fn):
            self.callbacks[event] = fn

        self.page.on.side_effect = _register
        self.observer = DeepSeekAuthObserver(self.page)

    def _emit_finished(
        self,
        payload=None,
        *,
        status=200,
        content_type="application/json",
        url="https://chat.deepseek.com/api/v0/chat/completion",
        extra_headers=None,
    ):
        headers = {"content-type": content_type}
        if extra_headers:
            headers.update(extra_headers)
        resp = mock.Mock(status=status, url=url, headers=headers)
        resp.json.return_value = payload
        req = mock.Mock()
        req.response.return_value = resp
        self.callbacks["requestfinished"](req)
        return resp

    def test_40029_raises_rate_limited_and_distinguishes_ban_vs_mute(self):
        self._emit_finished({"code": 40029})
        with self.assertRaises(WebRateLimited):
            self.observer.raise_if_rejected()

        obs_ban = DeepSeekAuthObserver(self.page)
        self._emit_finished({"code": 40012})
        with self.assertRaises(WebAccountRestricted) as ban_exc:
            obs_ban.raise_if_rejected()
        self.assertIn("停用", str(ban_exc.exception))

        obs_mute = DeepSeekAuthObserver(self.page)
        self._emit_finished({"code": 50006})
        with self.assertRaises(WebAccountRestricted) as mute_exc:
            obs_mute.raise_if_rejected()
        self.assertIn("禁言", str(mute_exc.exception))

    def test_challenge_codes_and_gateway_headers_raise_verification_required(self):
        for code in (40303, 40304):
            with self.subTest(code=code):
                obs = DeepSeekAuthObserver(self.page)
                self._emit_finished({"code": code})
                with self.assertRaises(WebVerificationRequired):
                    obs.raise_if_rejected()

        for status, hdrs in (
            (405, {"x-amzn-waf-action": "captcha"}),
            (202, {"x-amzn-waf-action": "challenge"}),
            (403, {"cf-mitigated": "challenge"}),
            (429, {"cf-mitigated": "challenge"}),
        ):
            with self.subTest(status=status, hdrs=hdrs):
                obs = DeepSeekAuthObserver(self.page)
                self._emit_finished(None, status=status, content_type="text/html", extra_headers=hdrs)
                with self.assertRaises(WebVerificationRequired):
                    obs.raise_if_rejected()

    def test_pow_and_completion_business_codes_fast_fail_without_logout(self):
        # PoW 40300 / 40301 -> WebModelUnavailable on generation check, NOT logout
        for code in (40300, 40301):
            with self.subTest(code=code):
                obs = DeepSeekAuthObserver(self.page)
                self._emit_finished(
                    {"code": code},
                    url="https://chat.deepseek.com/api/v0/chat/create_pow_challenge",
                )
                obs.raise_if_rejected()  # not a logout
                with self.assertRaises(WebModelUnavailable):
                    obs.raise_if_generation_failed()

        # completion biz_code=15 (thinking quota) and 11 (WIP)
        for biz, needle in ((15, "深度思考额度"), (11, "仍在生成")):
            with self.subTest(biz=biz):
                obs = DeepSeekAuthObserver(self.page)
                self._emit_finished({"code": 0, "data": {"biz_code": biz}})
                obs.raise_if_rejected()
                with self.assertRaises(WebModelUnavailable) as caught:
                    obs.raise_if_generation_failed()
                self.assertIn(needle, str(caught.exception))

        # completion biz_code=22 (RESUME_MESSAGE_GOT_FULL_MESSAGE_CODE) is NOT failure
        obs_ok = DeepSeekAuthObserver(self.page)
        self._emit_finished({"code": 0, "data": {"biz_code": 22}})
        obs_ok.raise_if_generation_failed()

        # completion biz_code=5 (MUTED) IS restricted; history_messages biz_code=5 is NOT!
        obs_hist = DeepSeekAuthObserver(self.page)
        self._emit_finished(
            {"code": 0, "data": {"biz_code": 5}},
            url="https://chat.deepseek.com/api/v0/chat/history_messages",
        )
        obs_hist.raise_if_generation_failed()

        obs_muted = DeepSeekAuthObserver(self.page)
        self._emit_finished({"code": 0, "data": {"biz_code": 5}})
        with self.assertRaises(WebAccountRestricted):
            obs_muted.raise_if_rejected()

    def test_http_503_and_requestfailed_fast_fail_generation_without_logout(self):
        obs_503 = DeepSeekAuthObserver(self.page)
        self._emit_finished(None, status=503, content_type="text/html")
        obs_503.raise_if_rejected()
        with self.assertRaises(WebModelUnavailable) as exc:
            obs_503.raise_if_generation_failed()
        self.assertIn("503", str(exc.exception))

        obs_net = DeepSeekAuthObserver(self.page)
        self.callbacks["requestfailed"](
            mock.Mock(url="https://chat.deepseek.com/api/v0/chat/completion?secret=123")
        )
        with self.assertRaises(WebModelUnavailable):
            obs_net.raise_if_generation_failed()
        diag = obs_net.turn_diagnostics()
        self.assertEqual(diag["request_failed_path"], "/api/v0/chat/completion")
        self.assertNotIn("secret", json.dumps(diag))


class WebPreflightAndTimeoutGuardrailTest(unittest.TestCase):
    def test_preflight_wrapper_preserves_rate_limited_and_verification_required(self):
        import web_drivers

        for exc_cls in (WebRateLimited, WebVerificationRequired, WebAccountRestricted):
            with self.subTest(exc_cls=exc_cls.__name__):
                fake_mod = mock.Mock(web_llm_logged_in=mock.Mock(side_effect=exc_cls("blocked")))
                with patch.object(web_drivers, "_current_driver_module", return_value=fake_mod):
                    with self.assertRaises(exc_cls):
                        web_drivers.web_llm_logged_in()

    def test_first_response_timeout_fails_early_and_raises_web_generation_timeout(self):
        from web_drivers.base import WebLLMDriver

        class _SilentDriver(WebLLMDriver):
            provider_name = "DeepSeek"
            def new_chat(self): return self
            def setup(self): return self
            def input(self, prompt): return self
            def send(self): return self
            def read_result(self): return ""
            def _generation_probe(self):
                return {"text": "", "thinking_chars": 0, "generating": False, "done": False}

        drv = _SilentDriver({"url": "https://chat.deepseek.com/", "poll_interval": 2, "max_wait": 600, "first_response_timeout": 75})
        drv.reset_generation_poll()
        drv._generation_poll["started_at"] = time.time() - 80.0
        snap = drv.poll_generation(max_wait=600)
        self.assertEqual(snap["state"], "failed")
        self.assertEqual(snap["timeout_kind"], "no_first_response")
        self.assertIn("无响应", snap["error"])

        with patch.object(drv, "wait_complete", return_value=False):
            with self.assertRaises(WebGenerationTimeout):
                drv._generate_once("prompt", reuse_session=False)

    def test_deepseek_send_unconfirmed_raises_prompt_not_confirmed(self):
        from web_drivers.deepseek import DeepSeekDriver

        drv = DeepSeekDriver({"url": "https://chat.deepseek.com/", "poll_interval": 2})
        page = mock.Mock()
        page.url = "https://chat.deepseek.com/"
        page.keyboard.press = mock.Mock()
        page.wait_for_timeout = mock.Mock()
        drv._page = page

        ticks = iter([0.0, 0.1, 3.5, 11.0, 11.1])
        with patch.object(drv, "_raise_if_logged_out", return_value=page), \
                patch.object(drv, "_mark_reply_anchor", return_value=0), \
                patch.object(drv, "_read_composer_text", return_value="未清空草稿"), \
                patch.object(drv, "_check_page_error_notice"), \
                patch.object(drv, "_stop_button_present", return_value=False), \
                patch.object(drv, "_read_probe", return_value={"main": "", "think_len": 0}), \
                patch.object(drv, "_probe_selectors", return_value=(None, None)), \
                patch("web_drivers.deepseek.time.monotonic", side_effect=lambda: next(ticks, 12.0)):
            with self.assertRaises(WebPromptNotConfirmed):
                drv.send()

    def test_studio_timeout_does_not_masquerade_as_empty_story_quality_failure(self):
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(config, LLM_MODE="web", LLM_API_KEY="sk-unused"))
            enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                                 RECENT_NAMES_AVOID_ENABLE=False,
                                 STORY_QUALITY_GATE_ENABLE=True))
            writer = enter(patch("web_drivers.get_driver")).return_value
            writer.generate.side_effect = TimeoutError("Studio 已到时限")
            res = studio.run_story_studio("有没有让人后背发凉的故事？")
        self.assertFalse(res["ok"])
        self.assertEqual(res["disposition"], "GENERATION_FAILED")
        self.assertIn("总时限", res["failure_reason"])
        self.assertNotIn("故事正文为空", res["failure_reason"])
        self.assertNotIn("不足2600字", res["failure_reason"])

    def test_runner_and_scheduler_do_not_auto_retry_on_web_generation_timeout(self):
        from datetime import datetime
        from automation import executor, scheduler as sched_mod, store
        from automation.scheduler import STATUS_FAILED, STATUS_PLANNED
        from webui.run_manager import TaskRunner, _RunSpec

        runner = TaskRunner()
        with patch.object(config, "LLM_MODE", "web"), \
                patch("web_drivers.reset_driver"), \
                patch("web_drivers.web_llm_logged_in", return_value=True), \
                patch("web_drivers.browser_pool.close_shared_browser"), \
                patch.object(runner, "_dispatch", side_effect=WebGenerationTimeout("发送后 75s 无响应")):
            runner._run_task(_RunSpec(mode="single"))
        st = runner.status()
        self.assertEqual(st["state"], "error")
        self.assertTrue(st["no_retry"])
        self.assertIsNone(st["guide_needed"])
        self.assertIn("75s 无响应", st["message"])

        # executor._full_chain 透传 no_retry=True
        fake_status = dict(st, worker_alive=False)
        with patch("automation.executor._browser_busy", return_value=[]), \
                patch("web_drivers.browser_pool.profile_in_use", return_value=False), \
                patch("automation.executor._checkin_context", return_value={}), \
                patch("webui.run_manager.runner.start", return_value=object()), \
                patch("webui.run_manager.runner.status", return_value=fake_status):
            exec_res = executor._full_chain({"type": "full_chain", "params": {"mode": "single"}})
        self.assertTrue(exec_res.get("no_retry"))
        self.assertEqual(exec_res["status"], STATUS_FAILED)

        # AutomationScheduler._run_job 收到 no_retry=True 时不得调用 planner.plan_retry
        now = datetime(2026, 12, 26, 10, 0, 0)
        day = "2026-12-26"
        job = {"key": f"auto:{day}:full_chain:1", "type": "full_chain",
               "status": STATUS_PLANNED, "planned_at": "2026-12-26T09:59:00"}
        day_data = {"day": day, "schedule": [dict(job)], "circuit_breakers": {}}
        plan = {"enabled": True, "tasks": {"full_chain": {"enabled": True, "count": 1}}}
        saved_day = [day_data]

        def _load_day(_d):
            return saved_day[0]

        def _save_day(_d, data):
            saved_day[0] = data

        sched = sched_mod.AutomationScheduler(
            executor=lambda *a, **kw: dict(exec_res),
            now_fn=lambda: now,
        )
        with patch.object(store, "load_plan", return_value=plan), \
                patch.object(store, "load_day", side_effect=_load_day), \
                patch.object(store, "save_day", side_effect=_save_day), \
                patch.object(store, "append_ledger"), \
                patch("automation.scheduler.planner.plan_retry") as mock_retry:
            sched._run_job(job, day, day_data, plan)
        mock_retry.assert_not_called()

    def test_rate_limited_and_verification_required_trigger_need_human_in_executor(self):
        from automation import executor
        from automation.executor import NeedHuman
        from webui.run_manager import TaskRunner, _RunSpec

        for exc_cls, expected_guide in (
            (WebRateLimited, "web_rate_limited"),
            (WebVerificationRequired, "web_verification"),
        ):
            with self.subTest(exc=exc_cls.__name__):
                runner = TaskRunner()
                with patch.object(config, "LLM_MODE", "web"), \
                        patch("web_drivers.reset_driver"), \
                        patch("web_drivers.web_llm_logged_in", side_effect=exc_cls("触发平台风控")), \
                        patch("web_drivers.browser_pool.close_shared_browser"):
                    runner._run_task(_RunSpec(mode="single"))
                st = dict(runner.status(), worker_alive=False)
                self.assertEqual(st["guide_needed"], expected_guide)
                with patch("automation.executor._browser_busy", return_value=[]), \
                        patch("web_drivers.browser_pool.profile_in_use", return_value=False), \
                        patch("automation.executor._checkin_context", return_value={}), \
                        patch("webui.run_manager.runner.start", return_value=object()), \
                        patch("webui.run_manager.runner.status", return_value=st):
                    with self.assertRaises(NeedHuman):
                        executor._full_chain({"type": "full_chain", "params": {"mode": "single"}})

    def test_preflight_shared_browser_reuses_get_browser_without_cold_create(self):
        import web_drivers
        from web_drivers import account_status

        fake_page = mock.Mock()
        fake_page.url = "https://yuanbao.tencent.com/chat/naQivTmsDa"
        fake_ctx = mock.Mock()
        fake_ctx.new_page.return_value = fake_page
        fake_browser = mock.Mock(context=fake_ctx)

        with patch.object(config, "WEB_DRIVER_NAME", "Yuanbao"), \
                patch("web_drivers.browser_pool.get_browser", return_value=fake_browser) as gb, \
                patch("web_drivers.browser_pool.create_browser") as cb, \
                patch.object(account_status, "inspect_account", return_value={"status": "ready", "message": "ok"}):
            ok = web_drivers.web_llm_logged_in(use_shared_browser=True)
        self.assertTrue(ok)
        gb.assert_called_once()
        cb.assert_not_called()
        fake_page.close.assert_called_once()


class BrowserHygieneAndEdgeUATest(unittest.TestCase):
    def test_load_storage_state_skips_web_llm_session_and_expired_cookies(self):
        from applications.zhihu_story.browser_session import SessionMixin

        now = time.time()
        state = {
            "cookies": [
                {"name": "z_c0", "domain": ".zhihu.com", "path": "/", "value": "zh-ok", "expires": now + 3600},
                {"name": "z_expired", "domain": ".zhihu.com", "path": "/", "value": "old", "expires": now - 10},
                {"name": "HWWAFSESID", "domain": "chat.deepseek.com", "path": "/", "value": "waf", "expires": -1},
                {"name": "ds_session_id", "domain": "chat.deepseek.com", "path": "/", "value": "sid", "expires": -1},
                {"name": "561553b295037d16", "domain": "yuanbao.tencent.com", "path": "/", "value": "yb", "expires": -1},
            ],
            "origins": [],
        }
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "browser_state.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(state, f)
            b = SessionMixin.__new__(SessionMixin)
            b.storage_state = path
            added = []
            b.context = mock.MagicMock()
            b.context.cookies.return_value = []
            b.context.add_cookies.side_effect = lambda cks: added.extend(cks)
            self.assertTrue(b.load_storage_state())
            self.assertEqual([c["name"] for c in added], ["z_c0"])

    def test_edge_major_version_detection_matches_directory(self):
        from applications.zhihu_story.browser_utils import _detect_edge_major_version

        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "159.0.4402.78"))
            os.makedirs(os.path.join(root, "151.0.1000.10"))
            fake_exe = os.path.join(root, "msedge.exe")
            self.assertEqual(_detect_edge_major_version(fake_exe), 159)


class LengthSectionsAndCommaFormatV671Test(unittest.TestCase):
    def test_long_9960_regular_story_passes_length_policy(self):
        policy = resolve_studio_length_policy("有没有反转超爽的悬疑故事？")
        self.assertEqual((policy["floor"], policy["hard_floor"], policy["ceiling"]), (6000, 3500, 11500))

        # 9960-char 8-section story passes!
        long_story = (
            "半夜手机一震，陌生人发来我家里客厅此刻的监控画面。\n\n"
            + "\n\n".join(
                f"{i}\n\n" + "\n\n".join(
                    ["我盯着屏幕角落那只茶杯，突然笑出声来，反手给门锁加了道保险，等着楼道里那阵脚步停在门口。"] * 28
                )
                for i in range(1, 9)
            )
        )
        self.assertGreater(len(long_story), 9000)
        res = studio.deterministic_studio_check(long_story, "有没有反转超爽的悬疑故事？")
        self.assertFalse(res["hard_issues"], res["hard_issues"])
        self.assertFalse([s for s in res["soft_issues"] if "篇幅" in s], res["soft_issues"])

    def test_comma_after_closing_quote_and_single_newline_never_split_orphan_comma(self):
        raw_inline = (
            "我半夜刷到一条诡异的群公告，里面把整栋楼住户的生辰写得清清楚楚，"
            "我随手回了个「？？？」，下一秒系统提示弹满整块屏幕，连楼道感应灯都跟着啪嗒全灭了。"
        )
        out_inline = format_zhihu_story(raw_inline)
        for para in out_inline.split("\n\n"):
            self.assertFalse(para.startswith(("，", ",", "、", "；")), out_inline)

        raw_broken_nl = "我刚推开院门，\n檐下那盏白灯笼自己转了半圈。\n\n我随手回了个「？？？」\n，下一秒系统提示响了。"
        out_nl = format_zhihu_story(raw_broken_nl)
        self.assertIn("我刚推开院门，檐下那盏白灯笼自己转了半圈。", out_nl)
        self.assertIn("我随手回了个「？？？」，下一秒系统提示响了。", out_nl)
        self.assertEqual(format_zhihu_story(out_nl), out_nl)

    def test_unnumbered_complete_4500_char_story_is_rescued_cleanly(self):
        paras = [
            "夜巡老规矩：井口听见有人喊你全名，千万别应。我不信邪，应了一声。",
            "那晚起，我搭档换了人，他说跟我搭班好些年了。",
            "交接本上全是他的签名，系统里连紧急联系人都写着我。",
        ] + [
            "我提着探杆往前走了半条巷子，脚边那口老井又冒出一缕冷风，秦怀安笑着递过一根烟，眼神却直勾勾钉在我袖口。"
        ] * 85
        unnumbered = "\n\n".join(paras)
        self.assertGreater(len(unnumbered), 4200)
        rescued = auto_insert_section_numbers(unnumbered, min_chars=3000)
        audit = zhihu_format_audit(rescued)
        self.assertGreaterEqual(audit["chapters"], 5)
        self.assertLessEqual(audit["lead_chars"], 220)
        # Strictly idempotent
        self.assertEqual(auto_insert_section_numbers(rescued, min_chars=3000), rescued)

        # Partial 2-section broken story is NOT silently altered
        partial = "导语。\n\n1\n\n" + "\n\n".join(paras[3:40]) + "\n\n2\n\n" + "\n\n".join(paras[40:])
        self.assertEqual(auto_insert_section_numbers(partial, min_chars=3000), partial)


class CodexAuditP1RegressionsV671Test(unittest.TestCase):
    """覆盖 Codex 只读审计发现的全部 P1 与关键 P2 边界反例。"""

    def test_p1_01_shared_browser_owner_thread_prevents_cross_thread_use_and_close(self):
        import threading
        from web_drivers import browser_pool

        fake_browser = mock.Mock()
        fake_browser.context = mock.Mock()
        orig_browser = browser_pool._shared_browser
        orig_owner = browser_pool._shared_owner_thread
        try:
            browser_pool._shared_browser = fake_browser
            browser_pool._shared_owner_thread = threading.get_ident()
            other_err = []

            def _other_thread():
                try:
                    browser_pool.get_browser()
                except browser_pool.ProfileBusy as exc:
                    other_err.append(exc)
                # only_if_owner=True 绝不能关掉所有者线程的浏览器
                browser_pool.close_shared_browser(only_if_owner=True)

            t = threading.Thread(target=_other_thread)
            t.start()
            t.join(timeout=5)
            self.assertEqual(len(other_err), 1)
            fake_browser.close.assert_not_called()
            self.assertIs(browser_pool._shared_browser, fake_browser)
        finally:
            browser_pool._shared_browser = orig_browser
            browser_pool._shared_owner_thread = orig_owner

        # reset_driver() defaults to only_if_owner=True so another thread cannot close owner's driver
        import web_drivers
        fake_drv = mock.Mock(_page=mock.Mock())
        orig_drv = web_drivers._driver_instance
        orig_drv_owner = web_drivers._driver_owner_thread
        try:
            web_drivers._driver_instance = fake_drv
            web_drivers._driver_owner_thread = threading.get_ident()
            t2 = threading.Thread(target=lambda: web_drivers.reset_driver(delete_session=False))
            t2.start()
            t2.join(timeout=5)
            fake_drv.close_session.assert_not_called()
            self.assertIs(web_drivers._driver_instance, fake_drv)
        finally:
            web_drivers._driver_instance = orig_drv
            web_drivers._driver_owner_thread = orig_drv_owner

    def test_p1_02_confirm_sent_respects_no_auto_resend_and_inflight_request(self):
        from web_drivers.deepseek import DeepSeekDriver

        # Case A: WEB_ALLOW_AUTOMATIC_RESEND=False -> NEVER clicks send button fallback
        drv = DeepSeekDriver({"url": "https://chat.deepseek.com/", "poll_interval": 2})
        page = mock.Mock()
        page.url = "https://chat.deepseek.com/"
        page.keyboard.press = mock.Mock()
        page.wait_for_timeout = mock.Mock()
        drv._page = page

        ticks = iter([0.0, 0.1, 3.5, 11.0, 11.1])
        with patch.object(drv, "_auto_resend_enabled", return_value=False), \
                patch.object(drv, "_raise_if_logged_out", return_value=page), \
                patch.object(drv, "_mark_reply_anchor", return_value=0), \
                patch.object(drv, "_read_composer_text", return_value="未清空草稿"), \
                patch.object(drv, "_check_page_error_notice"), \
                patch.object(drv, "_stop_button_present", return_value=False), \
                patch.object(drv, "_read_probe", return_value={"main": "", "think_len": 0}), \
                patch.object(drv, "_probe_selectors", return_value=(".send-btn", "BUTTON")) as probe_sel, \
                patch("web_drivers.deepseek.time.monotonic", side_effect=lambda: next(ticks, 12.0)):
            with self.assertRaises(WebPromptNotConfirmed):
                drv.send()
        page.locator.assert_not_called()
        probe_sel.assert_not_called()

        # Case B: In-flight request observed -> immediately confirmed, zero resend
        page2 = mock.Mock()
        callbacks = {}
        page2.on.side_effect = lambda ev, fn: callbacks.__setitem__(ev, fn)
        obs = DeepSeekAuthObserver(page2)
        obs.reset_turn()
        req = mock.Mock(url="https://chat.deepseek.com/api/v0/chat/completion")
        callbacks["request"](req)
        self.assertTrue(obs.has_submitted_request())
        # Stale previous-turn requestfailed does NOT poison new turn
        obs.reset_turn()
        callbacks["requestfailed"](req)
        obs.raise_if_generation_failed()

    def test_p1_03_studio_timeout_sets_no_retry_and_breaker_skips_probe(self):
        from datetime import datetime
        from automation import scheduler as sched_mod

        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(config, LLM_MODE="web", LLM_API_KEY="sk-unused"))
            enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                                 RECENT_NAMES_AVOID_ENABLE=False,
                                 STORY_QUALITY_GATE_ENABLE=True))
            writer = enter(patch("web_drivers.get_driver")).return_value
            writer.generate.side_effect = TimeoutError("Studio 已到时限")
            res = studio.run_story_studio("有没有反转悬疑故事？")
        self.assertTrue(res["no_retry"])
        self.assertTrue(res["studio_meta"]["no_retry"])

        # A draft below the normal floor gets one revision attempt, then a timeout holds it.
        short_draft = (
            "半夜手机一震，陌生人发来我家里客厅此刻的监控画面。\n\n"
            + "\n\n".join(
                f"{i}\n\n" + "\n\n".join(
                    ["我盯着屏幕角落那只茶杯，反手把门锁扣死，等着楼道里那阵脚步停在门口。"] * 27
                )
                for i in range(1, 6)
            )
        )
        self.assertGreater(len(short_draft), 3500)
        self.assertLess(len(short_draft), 6000)
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(config, LLM_MODE="web", LLM_API_KEY="sk-unused"))
            enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                                 RECENT_NAMES_AVOID_ENABLE=False,
                                 STORY_QUALITY_GATE_ENABLE=True))
            writer = enter(patch("web_drivers.get_driver")).return_value
            writer.generate.side_effect = [short_draft, TimeoutError("Studio 修订超时")]
            res_hold = studio.run_story_studio("有没有反转悬疑故事？")
            self.assertEqual(writer.generate.call_count, 2)
        self.assertFalse(res_hold["ok"])
        self.assertEqual(res_hold["disposition"], "HOLD_QUALITY")
        self.assertTrue(res_hold["no_retry"])
        self.assertTrue(res_hold["studio_meta"]["no_retry"])

        # Circuit breaker with no_retry=True skips automatic probe
        sched = sched_mod.AutomationScheduler(now_fn=lambda: datetime(2026, 12, 26, 12, 0, 0))
        plan = {"enabled": True, "tasks": {"full_chain": {"enabled": True, "daily_cap": 2}}}
        day_data = {"date": "2026-12-26", "schedule": []}
        detail = {"last_failed_job": {"key": "k1", "type": "full_chain", "no_retry": True}}
        with patch("automation.scheduler.planner.plan_retry") as mock_retry:
            self.assertFalse(sched._schedule_circuit_probe(datetime(2026, 12, 26, 12, 0, 0), plan, day_data, detail))
        mock_retry.assert_not_called()

    def test_p1_04_studio_redacts_upstream_api_error_body(self):
        secret = "SUPER_SECRET_USER_PROMPT_TOKEN_XYZ"
        msg = studio._StudioCalls._sanitize_api_error("draft", f"HTTP 400: {secret}")
        self.assertIn("HTTP 400", msg)
        self.assertNotIn(secret, msg)
        exc_msg = studio._StudioCalls._sanitize_exception_error("draft", False, RuntimeError(f"HTTP 502 {secret}"))
        self.assertIn("HTTP 502", exc_msg)
        self.assertNotIn(secret, exc_msg)

    def test_p1_05_account_status_maps_challenge_and_ignores_verified_success_toast(self):
        from web_drivers import account_status
        from web_drivers.deepseek import DeepSeekDriver

        # inspect_account maps WebVerificationRequired -> status="challenge" (not "unknown")
        page = mock.Mock()
        page.url = "https://chat.deepseek.com/"
        obs = mock.Mock()
        obs.raise_if_rejected.side_effect = WebVerificationRequired("CF 403 challenge")
        page._aq_account_observer = obs
        st = account_status.inspect_account("DeepSeek", mock.Mock(), page)
        self.assertEqual(st["status"], "challenge")

        # "人机验证成功" must NOT false-positive as challenge
        drv = DeepSeekDriver({"url": "https://chat.deepseek.com/"})
        drv._page = mock.Mock()
        with patch("web_drivers.browser_pool.safe_evaluate", return_value="人机验证成功"):
            drv._check_page_error_notice(drv._page)  # no exception!

    def test_p1_06_http_5xx_fast_fails_for_invalid_json_and_sse(self):
        for ct, bad_json in (("application/json", True), ("text/event-stream", False)):
            with self.subTest(content_type=ct):
                page = mock.Mock()
                cbs = {}
                page.on.side_effect = lambda ev, fn: cbs.__setitem__(ev, fn)
                obs = DeepSeekAuthObserver(page)
                resp = mock.Mock(
                    status=503,
                    url="https://chat.deepseek.com/api/v0/chat/completion",
                    headers={"content-type": ct},
                )
                if bad_json:
                    resp.json.side_effect = ValueError("not json")
                req = mock.Mock()
                req.response.return_value = resp
                cbs["requestfinished"](req)
                with self.assertRaises(WebModelUnavailable):
                    obs.raise_if_generation_failed()

    def test_p1_07_section_rescue_never_bypasses_length_floor_or_drops_api_bugs(self):
        # Repro A: 59 single-newline paragraphs of 49 chars = 2949 raw chars (< 3000 floor)
        raw_short = "\n".join(["我盯着门口那双湿漉漉的红布鞋，反手把门栓扣死，听见廊下那声轻笑沿着砖墙绕到窗边。" + "呀" * 9] * 59)
        self.assertLess(len(raw_short), 3000)
        calls = studio._StudioCalls()
        cand = studio._Candidate(calls, "有没有反转悬疑故事？", "", raw_short, run_remote_review=False)
        rescued = studio._try_rescue_unnumbered_sections(
            calls, "有没有反转悬疑故事？", "", cand, run_remote_review=False,
        )
        self.assertIs(rescued, cand)
        self.assertTrue(any("篇幅" in s for s in rescued.structural))

        # Repro B: API verified bugs preserved even when quote crosses inserted section boundary
        paras = [
            "夜巡老规矩：井口听见有人喊你全名，千万别应。我不信邪，应了一声。",
            "那晚起，我搭档换了人，他说跟我搭班好些年了。",
            "交接本上全是他的签名，系统里连紧急联系人都写着我。",
        ] + [
            "我提着探杆往前走了半条巷子，脚边那口老井又冒出一缕冷风，秦怀安笑着递过一根烟，眼神却直勾勾钉在我袖口。"
        ] * 135
        raw_long = "\n\n".join(paras)
        cand_api = studio._Candidate(calls, "有没有反转悬疑故事？", "", raw_long, run_remote_review=False)
        cand_api.local_only = False
        cand_api.review = {"scores": {"feed_ctr": 8, "emotional_craft": 8, "continuity_logic": 8, "ending_interact": 8}, "total": 32}
        cand_api.scores = dict(cand_api.review["scores"])
        cand_api.total = 32
        cross_bug = {"quotes": [paras[2] + "\n\n" + paras[3]], "problem": "时间线矛盾", "fix": "统一时间线"}
        cand_api.bugs = [cross_bug]
        rescued_api = studio._try_rescue_unnumbered_sections(
            calls, "有没有反转悬疑故事？", "", cand_api, run_remote_review=False,
        )
        self.assertGreaterEqual(rescued_api.stats["chapters"], 5)
        self.assertEqual(rescued_api.bugs, [cross_bug])

    def test_p1_08_merge_newlines_preserves_markdown_lists_dialogue_and_is_idempotent(self):
        cases = [
            ("我走了，\n## 后记", "我走了，\n\n## 后记"),
            ("- 茶，\n- 酒，\n- 饭。", "- 茶，\n\n- 酒，\n\n- 饭。"),
            ("我低声说，\n「别回头。」", "我低声说，\n\n「别回头。」"),
            ("“我说，\n你别走。”", "「我说，你别走。」"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                once = format_zhihu_story(raw)
                self.assertEqual(once, expected)
                self.assertEqual(format_zhihu_story(once), once)

    def test_p2_response_seen_prevents_false_no_first_response_and_cookie_expires_normalized(self):
        from web_drivers.base import WebLLMDriver
        from applications.zhihu_story.browser_session import SessionMixin

        samples = iter([
            {"text": "已开始输出", "thinking_chars": 0, "generating": False, "done": False},
            {"text": "", "thinking_chars": 0, "generating": False, "done": False},
        ])

        class _FlakyDomDriver(WebLLMDriver):
            provider_name = "DeepSeek"
            def new_chat(self): return self
            def setup(self): return self
            def input(self, prompt): return self
            def send(self): return self
            def read_result(self): return ""
            def _generation_probe(self): return next(samples)

        drv = _FlakyDomDriver({"url": "https://chat.deepseek.com/", "poll_interval": 2, "max_wait": 600, "first_response_timeout": 75})
        drv.reset_generation_poll()
        drv.poll_generation(max_wait=600)
        drv._generation_poll["started_at"] = time.time() - 80.0
        snap = drv.poll_generation(max_wait=600)
        self.assertNotEqual(snap["timeout_kind"], "no_first_response")

        # Cookie expires=None and expires=0 normalization
        state = {
            "cookies": [
                {"name": "z_none", "domain": "www.zhihu.com", "path": "/", "value": "v1", "expires": None},
                {"name": "z_zero", "domain": ".zhihu.com", "path": "/", "value": "v2", "expires": 0},
            ],
            "origins": [],
        }
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "state.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(state, f)
            b = SessionMixin.__new__(SessionMixin)
            b.storage_state = path
            added = []
            b.context = mock.MagicMock()
            b.context.cookies.return_value = []
            b.context.add_cookies.side_effect = lambda cks: added.extend(cks)
            self.assertTrue(b.load_storage_state())
            by_name = {c["name"]: c for c in added}
            self.assertNotIn("expires", by_name["z_none"])
            self.assertEqual(by_name["z_zero"]["expires"], -1)


if __name__ == "__main__":
    unittest.main()
