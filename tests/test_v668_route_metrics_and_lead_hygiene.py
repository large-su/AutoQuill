# -*- coding: utf-8 -*-
"""v6.6.8 回归测试：导语/结构标签根治 + 轻量化路由/发信/登录统计 + 自动化接口暴露。"""

from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import config
from config import story as settings
from core import llm_route, paths, route_metrics, story_studio as studio
from core.story_text import (
    clean_story_output,
    has_leading_structural_label,
    strip_structural_labels,
)
from core.zhihu_format import format_zhihu_story, zhihu_format_audit
from web_drivers.base import WebLLMDriver


class StructuralLabelHygieneTest(unittest.TestCase):
    def test_strips_inline_lead_labels_on_real_leak_pattern(self):
        # 复现 2026-12-25 07:47 线上成稿真实泄漏形态
        leaked = (
            "导语：我嫁进侯府头一夜，新婚夫君盯着我腕上那只旧镯子，忽然冷笑一声。\n\n"
            "满屋喜烛噼啪作响，我低头看了看自己手腕上那只羊脂玉镯。\n\n"
            "1\n\n"
            "新婚夜，红烛烧得正旺，我那一脸冷相的夫君把秤杆重重搁在桌上。\n\n"
            "2\n\n"
            "第二天一早，婆母果然差人送来一盏茶。\n\n"
            "3\n\n"
            "我接过茶盏，笑了一声。\n\n"
            "（完）"
        )
        self.assertTrue(has_leading_structural_label(leaked))
        formatted = format_zhihu_story(leaked)
        self.assertTrue(formatted.startswith("我嫁进侯府头一夜"))
        self.assertNotIn("导语：", formatted)
        self.assertNotIn("（完）", formatted)
        self.assertFalse(has_leading_structural_label(formatted))
        self.assertFalse(zhihu_format_audit(formatted)["has_structural_label"])
        # 幂等
        self.assertEqual(format_zhihu_story(formatted), formatted)

    def test_strips_variants_bracket_bold_standalone_and_body_heading(self):
        cases = [
            "【导语】我刚推开门，就看见灵堂里坐着我自己。\n\n1\n\n正文开始。",
            "**导语**：我刚推开门，就看见灵堂里坐着我自己。\n\n1\n\n正文开始。",
            "开篇导语：我刚推开门，就看见灵堂里坐着我自己。\n\n1\n\n正文开始。",
            "引子: 我刚推开门，就看见灵堂里坐着我自己。\n\n1\n\n正文开始。",
            "## 导语\n\n我刚推开门，就看见灵堂里坐着我自己。\n\n正文：\n\n1\n\n正文：新婚夜。",
        ]
        for raw in cases:
            with self.subTest(raw=raw[:24]):
                out = strip_structural_labels(raw)
                self.assertTrue(out.startswith("我刚推开门"), out)
                self.assertNotIn("导语", out)
                self.assertNotIn("引子", out)
                self.assertNotIn("正文：", out)

    def test_preserves_legitimate_prose_containing_same_nouns(self):
        safe_cases = [
            "导语写得太烂，主编当场把稿子摔在了桌上。\n\n我低头捡起来。",
            "引子已经点着了，他却站在原地一动不动。\n\n空气里全是火药味。",
            "「导语：别信他。」纸条上就这六个字。\n\n我把纸条攥进手心。",
            "正文里藏着她留给我的暗号。\n\n我逐行翻了三遍。",
            "正文。",
        ]
        for raw in safe_cases:
            with self.subTest(raw=raw[:20]):
                self.assertEqual(strip_structural_labels(raw), raw)
                self.assertFalse(has_leading_structural_label(raw))

    def test_clean_story_output_also_strips_lead_prefix(self):
        raw = "导语：我妈逼我去相亲，对面坐着「我」。\n\n1\n\n旧货市场后巷的茶摊漏风。"
        cleaned = clean_story_output(raw)
        self.assertTrue(cleaned.startswith("我妈逼我去相亲"), cleaned)

    def test_prompts_explicitly_forbid_literal_lead_label(self):
        p = studio.build_web_single_pass_prompt("有没有让人欲罢不能的古言故事？")
        self.assertIn("严禁写出「导语：」「引子：」「正文：」", p)

    def test_web_studio_cleans_lead_prefix_without_wasting_second_send(self):
        raw_with_label = (
            "导语：半夜醒来，我在床脚摸到一张写着陌生名字的旧船票。\n\n"
            "他背对着我翻了个身：「怎么还不睡？」\n\n"
            + "\n\n".join(
                f"{i}\n\n" + "\n\n".join(
                    ["满屋子人齐刷刷盯过来，我把袖口里的绣帕按紧，茶还没凉透便笑着开口：「各位别急，好戏刚开场。」"] * 18
                )
                for i in range(1, 7)
            )
        )
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(config, LLM_MODE="web", LLM_API_KEY="sk-unused"))
            enter(patch.multiple(
                settings,
                STORY_DIVERSITY_LEDGER_ENABLE=False,
                RECENT_NAMES_AVOID_ENABLE=False,
                STORY_QUALITY_GATE_ENABLE=True,
                WEB_STORY_MAX_SENDS=3,
                STORY_STUDIO_MAX_WEB_SENDS=3,
                WEB_STORY_SOUL_TWO_STEP_ENABLE=True,
                STORY_STUDIO_MAX_POLISH_ROUNDS=1,
            ))
            web_mock = enter(patch("web_drivers.get_driver"))
            writer = web_mock.return_value
            writer.provider_name = "DeepSeek"
            writer.observed_model_selection = {"model": "DeepSeek"}
            writer.generate.side_effect = ["【主编终选】方案A", raw_with_label]
            res = studio.run_story_studio("有没有高反转的悬疑故事？")

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["studio_meta"]["web_sends"], 2)
        self.assertTrue(res["story"].startswith("半夜醒来"))
        self.assertNotIn("导语：", res["story"])


class _StubWebDriver(WebLLMDriver):
    provider_name = "DeepSeek"

    def new_chat(self):
        self._prepare_new_session()
        self._page = MagicMock()
        self._page.is_closed.return_value = False
        return self

    def setup(self):
        return self

    def input(self, prompt):
        return self

    def send(self):
        return self

    def wait_complete(self, max_wait=None):
        return True

    def read_result(self):
        return "生成正文"


class RouteMetricsTelemetryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_data_root = paths.DATA_ROOT
        paths.DATA_ROOT = self._tmp.name

    def tearDown(self):
        paths.DATA_ROOT = self._orig_data_root
        self._tmp.cleanup()

    def test_records_routes_sends_logins_and_aggregates_today_vs_window(self):
        today = datetime(2026, 12, 25, 10, 30, 0)
        yesterday = today - timedelta(days=1)

        route_metrics.record_route("web", event="auto:full_chain", provider="DeepSeek", now=today)
        route_metrics.record_route("web", event="auto:full_chain", provider="DeepSeek", now=today)
        route_metrics.record_web_send(reused_session=False, provider="DeepSeek", event="auto:full_chain", now=today)
        route_metrics.record_web_send(reused_session=True, provider="DeepSeek", event="auto:full_chain", now=today)
        route_metrics.record_login_check(provider="DeepSeek", status="ready", event="auto:full_chain", now=today)
        route_metrics.record_login_check(provider="DeepSeek", status="busy", event="setup:check", now=today)  # busy 不计
        route_metrics.record_login_trigger(provider="DeepSeek", ok=True, event="setup:login", now=today)
        route_metrics.record_rate_limited(provider="DeepSeek", event="auto:reply_comment", now=today)

        # 昨天记录一条 API 路由，验证 7 天窗口汇总与今日隔离
        route_metrics.record_route("api", event="manual:clean", now=yesterday)
        route_metrics.record_api_call(provider="deepseek-v4", event="manual:clean", label="draft", now=yesterday)

        summary = route_metrics.get_summary(days=7, day="2026-12-25", now=today)
        t = summary["today"]["totals"]
        self.assertEqual(t["routes_total"], 2)
        self.assertEqual(t["web_routes"], 2)
        self.assertEqual(t["api_routes"], 0)
        self.assertEqual(t["web_sends"], 2)
        self.assertEqual(t["web_new_chats"], 1)
        self.assertEqual(t["web_reused_chats"], 1)
        self.assertEqual(t["api_calls"], 0)
        self.assertEqual(t["login_checks"], 1)  # busy 未计入
        self.assertEqual(t["login_triggers"], 1)
        self.assertEqual(t["rate_limited"], 1)

        ev_map = {e["event"]: e for e in summary["today"]["events"]}
        self.assertEqual(ev_map["auto:full_chain"]["label"], "全链路撰写")
        self.assertEqual(ev_map["auto:full_chain"]["web_routes"], 2)
        self.assertEqual(ev_map["auto:full_chain"]["web_sends"], 2)
        self.assertEqual(ev_map["setup:login"]["login_triggers"], 1)

        w = summary["window"]["totals"]
        self.assertEqual(w["routes_total"], 3)
        self.assertEqual(w["web_routes"], 2)
        self.assertEqual(w["api_routes"], 1)
        self.assertEqual(w["api_calls"], 1)

    def test_route_scope_and_web_driver_auto_record_without_nested_double_count(self):
        with patch.object(config, "LLM_MODE", "web"), \
             patch.object(config, "WEB_DRIVER_NAME", "DeepSeek"):
            drv = _StubWebDriver({"url": "https://chat.deepseek.com/"})
            with llm_route.route_scope("web", event="auto:full_chain"):
                # 嵌套 route_scope 不应重复计路由次数
                with llm_route.route_scope("web"):
                    self.assertEqual(llm_route.current_event(), "auto:full_chain")
                    drv.generate("第一轮提示词", reuse_session=False)
                    drv.generate("第二轮追问", reuse_session=True)

        summary = route_metrics.get_summary(days=7)
        t = summary["today"]["totals"]
        self.assertEqual(t["web_routes"], 1)
        self.assertEqual(t["api_routes"], 0)
        self.assertEqual(t["web_sends"], 2)
        self.assertEqual(t["web_new_chats"], 1)
        self.assertEqual(t["web_reused_chats"], 1)
        ev_map = {e["event"]: e for e in summary["today"]["events"]}
        self.assertEqual(ev_map["auto:full_chain"]["web_routes"], 1)
        self.assertEqual(ev_map["auto:full_chain"]["web_sends"], 2)

    def test_scheduler_status_and_api_endpoint_expose_route_stats(self):
        from automation.scheduler import AutomationScheduler
        from webui.automation_api import api_automation_route_stats

        route_metrics.record_route("web", event="auto:checkin", provider="DeepSeek")
        sched = AutomationScheduler()
        st = sched.status()
        self.assertIn("route_stats", st)
        self.assertEqual(st["route_stats"]["today"]["totals"]["web_routes"], 1)

        direct = api_automation_route_stats(days=7)
        self.assertEqual(direct["today"]["totals"]["web_routes"], 1)
        self.assertEqual(direct["window"]["days"], 7)


if __name__ == "__main__":
    unittest.main()
