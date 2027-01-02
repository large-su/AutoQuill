# -*- coding: utf-8 -*-
"""v8.0 Module A regression tests:
- DeepSeek-V4 Flash thinking ON (reasoning_effort='low') + empty length-truncation fallback
- 5-Veto Independent Editor Gate + flattened 110-char Zhihu feed card preview
- Single draft with optional targeted revision
- Stock AI given-name blocking (incl. *小满) + Stage/Occupation TropeLedger cooldown
- Daily API Call & RMB Budget Guard + Beijing-time off-peak 50% pricing
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import config
from config import story as settings
from core import detectors, paths, route_metrics, story_studio as studio
import llm_client
import llm_token_tracker

LINE = "我把旧铜钥匙拍在柜台上，掌柜抬眼看了看，慢慢把茶碗推了过来。"
GOOD_STORY = (
    "退婚那天，未婚夫当众把聘书摔进炭盆。\n\n"
    "他笑我出身商贾，连侯府门槛都摸不着。\n\n"
    "我没哭没闹，顺手从袖中摸出他侯府欠了我家半城的借据。\n\n"
    "满堂宾客瞬间哑了声。\n\n"
    + "\n\n".join(
        f"{i}\n\n" + "\n\n".join([LINE] * 35)
        for i in range(1, 8)
    )
)
REVISED_STORY = GOOD_STORY.replace("旧铜钥匙", "黄铜算盘")
AUX = ("aux-key", "https://review.invalid", "deepseek-v4-flash", {})


def v8_gate(ctr=9, tp=8, lr=8, sol=7, fv=8, *, hard_defects=None, directives=None, verdict="前90字高反差必点"):
    return json.dumps({
        "scores": {
            "feed_card_ctr": ctr,
            "title_promise": tp,
            "logic_realism": lr,
            "soul_collect": sol,
            "freshness_voice": fv,
        },
        "hard_defects": list(hard_defects or []),
        "minor_notes": [],
        "card_verdict": verdict,
        "revision_directives": list(directives or []),
    }, ensure_ascii=False)


class V8PricingAndDailyBudgetGuardTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_data = paths.DATA_ROOT
        paths.DATA_ROOT = self._tmp.name

    def tearDown(self):
        paths.DATA_ROOT = self._orig_data
        self._tmp.cleanup()

    def test_offpeak_detection_and_cost_estimation(self):
        # Weekday peak 10:30 vs lunch off-peak 12:15 vs evening off-peak 18:30 vs Saturday 10:30
        self.assertFalse(llm_token_tracker.is_deepseek_offpeak(datetime(2026, 12, 31, 10, 30)))
        self.assertTrue(llm_token_tracker.is_deepseek_offpeak(datetime(2026, 12, 31, 12, 15)))
        self.assertTrue(llm_token_tracker.is_deepseek_offpeak(datetime(2026, 12, 31, 18, 30)))
        self.assertTrue(llm_token_tracker.is_deepseek_offpeak(datetime(2027, 1, 2, 10, 30)))

        usage = {
            "prompt_tokens": 10000,
            "prompt_cache_hit_tokens": 2000,
            "completion_tokens": 10000,
        }
        peak_cost = llm_token_tracker.estimate_call_cost_rmb(
            "deepseek-v4-flash", usage, now=datetime(2026, 12, 31, 10, 30)
        )
        off_cost = llm_token_tracker.estimate_call_cost_rmb(
            "deepseek-v4-flash", usage, now=datetime(2026, 12, 31, 12, 15)
        )
        # Peak: 8000*2/1e6 + 2000*0.04/1e6 + 10000*8/1e6 = 0.016 + 0.00008 + 0.08 = 0.09608
        self.assertAlmostEqual(peak_cost, 0.09608, places=5)
        self.assertAlmostEqual(off_cost, peak_cost * 0.5, places=5)

    def test_daily_call_and_rmb_budget_blocks_api_egress(self):
        now = datetime(2026, 12, 31, 12, 10)
        with patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                            API_DAILY_MAX_CALLS=2, API_DAILY_MAX_RMB=3.0):
            route_metrics.record_api_call(provider="deepseek-v4-flash", now=now)
            route_metrics.record_api_call(provider="deepseek-v4-flash", now=now)
            ok, reason = route_metrics.check_api_daily_budget(now=now)
            self.assertFalse(ok)
            self.assertIn("2/2", reason)

        with patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                            API_DAILY_MAX_CALLS=100, API_DAILY_MAX_RMB=0.50):
            route_metrics.record_api_usage(provider="deepseek-v4-flash", cost_rmb=0.55, now=now)
            ok2, reason2 = route_metrics.check_api_daily_budget(now=now)
            self.assertFalse(ok2)
            self.assertIn("¥0.55/¥0.50", reason2)

            with patch.object(config, "LLM_MODE", "api"), \
                    patch.object(config, "LLM_API_KEY", "sk-live"), \
                    patch.object(route_metrics, "_beijing_dt", lambda n=None: llm_token_tracker.beijing_now(n or now)), \
                    patch("llm_client.requests.post") as post_mock:
                with self.assertRaises(llm_client.ApiBudgetExceededError):
                    llm_client.call_llm_non_streaming("hello", max_tokens=100)
                post_mock.assert_not_called()

    def test_non_streaming_auto_fallbacks_when_thinking_truncates_empty_content(self):
        r1 = MagicMock(status_code=200)
        r1.json.return_value = {
            "choices": [{"message": {"content": "", "reasoning_content": "思" * 1000}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 4096},
        }
        r2 = MagicMock(status_code=200)
        r2.json.return_value = {
            "choices": [{"message": {"content": "兜底输出成功"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }
        with patch.multiple(config, LLM_MODE="api", LLM_API_KEY="sk-live",
                            LLM_API_BASE_URL="https://api.deepseek.com/v1",
                            LLM_API_MODEL="deepseek-v4-flash", LLM_API_EXTRA_BODY={}), \
                patch.object(settings, "API_DAILY_BUDGET_GUARD_ENABLE", False), \
                patch("llm_client.requests.post", side_effect=[r1, r2]) as post_mock:
            text, _elapsed, err = llm_client.call_llm_non_streaming(
                "prompt", max_tokens=16384, extra_body={"reasoning_effort": "low"}
            )
        self.assertIsNone(err)
        self.assertEqual(text, "兜底输出成功")
        self.assertEqual(post_mock.call_count, 2)
        second_payload = post_mock.call_args_list[1].kwargs["json"]
        self.assertEqual(second_payload.get("thinking"), {"type": "disabled"})
        self.assertNotIn("reasoning_effort", second_payload)


class V8FiveVetoGateAndSmartRoutingTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        enter(patch.multiple(config, LLM_MODE="api", LLM_API_MODEL="deepseek-v4-flash",
                             LLM_API_KEY="sk-main", LLM_API_BASE_URL="https://api.deepseek.com/v1",
                             LLM_API_EXTRA_BODY={}))
        enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                             RECENT_NAMES_AVOID_ENABLE=False, STORY_QUALITY_GATE_ENABLE=True,
                             STORY_QUALITY_GATE_MODE="polish_and_shadow",
                             STORY_STUDIO_MAX_POLISH_ROUNDS=1,
                             STORY_API_EXEMPLAR_MODE="off",
                             STORY_QUALITY_V8_ENABLE=True, API_DAILY_BUDGET_GUARD_ENABLE=False))
        enter(patch("llm_client.resolve_kb_llm_config", return_value=AUX))
        self.api = enter(patch("llm_client.call_llm_non_streaming"))
        self.web = enter(patch("web_drivers.get_driver"))

    def _run(self, *replies, title="古代女子清醒的契机是什么？"):
        self.api.side_effect = [
            r if isinstance(r, BaseException) else (r, 0.2, None)
            for r in replies
        ]
        return studio.run_story_studio(title)

    def test_v8_pass_first_try_with_comedy_40pt_score_and_flattened_card_review(self):
        res = self._run(GOOD_STORY, v8_gate(9, 8, 8, 7, 8), title="有没有好看的搞笑沙雕文？")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["disposition"], "PASS")
        self.assertEqual(res["studio_meta"]["rubric_version"], "v7.3.0-direct")
        self.assertEqual(res["studio_meta"]["api_action"], "pass_first_try")
        self.assertEqual(res["studio_meta"]["total"], 40)
        self.assertEqual(self.api.call_count, 2)
        self.assertIn("自行决定初始处境", self.api.call_args_list[0].args[0])
        review_prompt = self.api.call_args_list[1].args[0]
        self.assertIn("模拟知乎信息流折叠卡片", review_prompt)
        self.assertIn("退婚那天，未婚夫当众把聘书摔进炭盆。", review_prompt)
        self.web.assert_not_called()

    def test_v8_localized_defect_triggers_surgical_revision_not_reroll(self):
        res = self._run(
            GOOD_STORY,
            v8_gate(9, 8, 5, 8, 8, hard_defects=["三婶称谓笔误"], directives=["统一三婶称谓"]),
            REVISED_STORY,
            v8_gate(9, 8, 8, 8, 8),
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["story"], REVISED_STORY)
        self.assertEqual(res["studio_meta"]["api_action"], "polish")
        self.assertTrue(res["studio_meta"]["polished"])
        self.assertEqual(self.api.call_count, 4)

    def test_v8_quality_defects_get_one_targeted_revision(self):
        res = self._run(
            GOOD_STORY,
            v8_gate(8, 5, 4, 6, 7, hard_defects=["小祖宗微信备注逻辑自相矛盾", "时间线穿帮"]),
            REVISED_STORY,
            v8_gate(9, 9, 8, 8, 8),
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["story"], REVISED_STORY)
        self.assertEqual(res["studio_meta"]["api_action"], "polish")
        self.assertEqual(self.api.call_count, 4)
        revision = self.api.call_args_list[2].args[0]
        self.assertIn("时间线穿帮", revision)
        self.assertIn(GOOD_STORY, revision)

    def test_v8_failed_gate_strictly_holds_and_never_publishes(self):
        res = self._run(
            GOOD_STORY,
            v8_gate(8, 5, 4, 6, 7, hard_defects=["硬逻辑穿帮A", "硬逻辑穿帮B"]),
            REVISED_STORY,
            v8_gate(7, 6, 5, 6, 7, hard_defects=["依然穿帮"]),
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["disposition"], "HOLD_QUALITY")
        self.assertIn("五票主编门禁退稿", res["failure_reason"])

    def test_budget_exceeded_stops_immediately_with_no_retry(self):
        res = self._run(llm_client.ApiBudgetExceededError("今日 API 花费已达安全上限"))
        self.assertFalse(res["ok"])
        self.assertTrue(res["no_retry"])
        self.assertEqual(res["disposition"], "GENERATION_FAILED")
        self.assertIn("安全上限", res["failure_reason"])
        self.assertEqual(self.api.call_count, 1)


class ConfiguredStudioAttemptsTest(unittest.TestCase):
    """Replay the real planned-writer sequence without documents, network or credentials."""

    def run_planned(self, attempts, *replies):
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.object(config, "LLM_MODE", "api"))
            enter(patch.multiple(settings, STORY_GENERATE_MAX_ATTEMPTS=attempts,
                                 STORY_QUALITY_GATE_ENABLE=True, STORY_QUALITY_V8_ENABLE=True))
            enter(patch("core.writing_choice.current_strategy", return_value="v701"))
            enter(patch.object(studio, "references_for", return_value=[]))
            enter(patch.object(studio, "local_prompt_context", return_value={}))
            enter(patch.object(studio, "_resolve_atomic_provider_pair", return_value=(None, None)))
            self.send = enter(patch.object(studio._StudioCalls, "_api",
                                           side_effect=["已选定开篇", *replies]))
            result = studio.run_story_studio("有没有男主是病娇并且非常粘人的文？")
        self.stages = [c.args[0] for c in self.send.call_args_list]
        return result

    def test_third_attempt_repairs_same_short_draft_and_gets_new_review(self):
        # 有分节但不足五节，不能用「完全漏编号」的本地修复代替修订。
        short = "1\n\n" + "我把行车单推回去，她却把车钥匙攥在了手里。\n\n" * 195
        r = self.run_planned(3, short[:3100], v8_gate(tp=6), short, v8_gate(8, 7, 8, 9, 9),
                             GOOD_STORY, v8_gate())
        self.assertTrue(r["ok"], r["failure_reason"])
        self.assertEqual(r["story"], GOOD_STORY)
        self.assertEqual(self.stages, ["plan", "draft", "review", "polish", "review", "polish", "review"])
        prompt = self.send.call_args_list[5].args[1]
        self.assertIn("题意兑现 7 分", prompt)
        self.assertIn("章节不足", prompt)
        self.assertIn(short.strip(), prompt)
        self.assertEqual(r["studio_meta"]["attempts"], 3)

    def test_one_attempt_means_no_rewrite_and_all_blockers_are_visible(self):
        # 超过上限且题意不足，两项都应可见。
        r = self.run_planned(1, "我看着他把车开出了停车场。\n\n" * 800, v8_gate(tp=7))
        self.assertEqual(self.stages, ["plan", "draft", "review"])
        self.assertFalse(r["ok"])
        self.assertIn("题意兑现", r["failure_reason"])
        self.assertIn("篇幅", r["failure_reason"])

    def test_compact_story_still_needs_title_promise_but_no_length_rewrite(self):
        story = "\n\n".join(f"{i}\n\n" + (LINE + "\n\n") * 21 for i in range(1, 6))
        self.assertTrue(3000 <= len(LINE) * 21 * 5 < 3500)
        passed = self.run_planned(3, story, v8_gate())
        self.assertTrue(passed["ok"], passed["failure_reason"])
        self.assertEqual(self.stages, ["plan", "draft", "review"])
        held = self.run_planned(1, story, v8_gate(tp=7))
        self.assertFalse(held["ok"])
        self.assertIn("题意兑现", held["failure_reason"])
        self.assertNotIn("篇幅", held["failure_reason"])

    def test_weaker_revision_does_not_consume_the_remaining_chance(self):
        first = GOOD_STORY[:5300]
        weaker = REVISED_STORY[:5320]
        r = self.run_planned(3, first, v8_gate(8, 7, 7, 8, 9),
                             weaker, v8_gate(7, 6, 7, 7, 8), GOOD_STORY, v8_gate())
        self.assertTrue(r["ok"], r["failure_reason"])
        self.assertEqual(self.stages.count("polish"), 2)
        self.assertIn("旧铜钥匙", self.send.call_args_list[5].args[1])
        self.assertNotIn("黄铜算盘", self.send.call_args_list[5].args[1])

    def test_extra_attempts_stop_on_acceptance_and_respect_budget_stop(self):
        r = self.run_planned(5, GOOD_STORY, v8_gate(tp=7), REVISED_STORY, v8_gate())
        self.assertTrue(r["ok"])
        self.assertEqual(self.stages.count("polish"), 1)
        r = self.run_planned(5, GOOD_STORY, v8_gate(tp=7),
                             llm_client.ApiBudgetExceededError("今日 API 预算上限"))
        self.assertFalse(r["ok"])
        self.assertTrue(r["no_retry"])
        self.assertEqual(self.stages.count("polish"), 1)


class StockAiNamesAndStageCooldownTest(unittest.TestCase):
    def test_stock_ai_given_names_caught_and_solar_term_exempted(self):
        story_xiaoman = "我叫季小满。\n\n" + GOOD_STORY.replace("掌柜", "季小满")
        hits = studio.find_stock_ai_names(story_xiaoman, "搞笑故事")
        self.assertIn("小满", hits)
        chk = studio.deterministic_studio_check(story_xiaoman, "搞笑故事")
        self.assertTrue(any("高频AI套路人名" in s for s in chk["soft_issues"]))

        story_solar = GOOD_STORY.replace("炭盆", "小满节气后的炭盆")
        self.assertEqual(studio.find_stock_ai_names(story_solar, "古代故事"), [])

    def test_trope_ledger_tracks_stage_and_occupation_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(settings, "STORY_DIVERSITY_LEDGER_ENABLE", True):
            tl = studio.TropeLedger(Path(tmp) / "story_tropes.json")
            tl.record_published("故事1", "我在老街裁缝铺给人锁边量尺寸，暴雨天门口捡了只流浪猫。")
            tl.record_published("故事2", "我抱着气球冲进豪门寿宴竞标会，死对头正翻方案。")
            hint = tl.recent_avoid_prompt()
            self.assertIn("老街裁缝手艺铺", hint)
            self.assertIn("豪门寿宴气球", hint)


class AuditP0P1HardeningTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_data = paths.DATA_ROOT
        paths.DATA_ROOT = self._tmp.name

    def tearDown(self):
        paths.DATA_ROOT = self._orig_data
        self._tmp.cleanup()

    def test_p0_1_atomic_budget_blocks_fallback_and_thread_race(self):
        # 1) fallback under max_calls=1 cannot fire 2nd HTTP request
        r1 = MagicMock(status_code=200)
        r1.json.return_value = {
            "choices": [{"message": {"content": "", "reasoning_content": "思"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 1000},
        }
        with patch.multiple(config, LLM_MODE="api", LLM_API_KEY="sk-live",
                            LLM_API_BASE_URL="https://api.deepseek.com/v1",
                            LLM_API_MODEL="deepseek-v4-flash", LLM_API_EXTRA_BODY={}), \
                patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                               API_DAILY_MAX_CALLS=1, API_DAILY_MAX_RMB=3.0), \
                patch("llm_client.requests.post", return_value=r1) as post_mock:
            with self.assertRaises(llm_client.ApiBudgetExceededError):
                llm_client.call_llm_non_streaming("hi", max_tokens=100)
            self.assertEqual(post_mock.call_count, 1)

        # 2) two concurrent threads under max_calls=1 reserve strictly once
        with tempfile.TemporaryDirectory() as tmp2:
            with patch.object(paths, "DATA_ROOT", tmp2), \
                    patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                                   API_DAILY_MAX_CALLS=1, API_DAILY_MAX_RMB=3.0):
                with ThreadPoolExecutor(max_workers=4) as ex:
                    res = list(ex.map(
                        lambda _: route_metrics.reserve_api_call(provider="deepseek-v4-flash"),
                        range(4),
                    ))
                self.assertEqual(sum(1 for ok, _ in res if ok), 1)

    def test_p0_2_pro_pricing_matches_official_and_triggers_rmb_cap(self):
        cost = llm_token_tracker.estimate_call_cost_rmb(
            "deepseek-v4-pro",
            {"prompt_tokens": 0, "completion_tokens": 120000},
            now=datetime(2026, 12, 31, 10, 30),
        )
        self.assertAlmostEqual(cost, 3.24, places=4)

    def test_p0_3_unreviewed_revision_never_overwrites_passed_candidate(self):
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(config, LLM_MODE="api", LLM_API_MODEL="deepseek-v4-flash",
                                 LLM_API_KEY="sk-main", LLM_API_BASE_URL="https://api.deepseek.com/v1",
                                 LLM_API_EXTRA_BODY={}))
            enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                                 RECENT_NAMES_AVOID_ENABLE=False, STORY_QUALITY_GATE_ENABLE=True,
                                 STORY_QUALITY_GATE_MODE="polish_and_shadow",
                                 STORY_STUDIO_MAX_POLISH_ROUNDS=1,
                                 STORY_API_EXEMPLAR_MODE="off",
                                 STORY_QUALITY_V8_ENABLE=True, API_DAILY_BUDGET_GUARD_ENABLE=False))
            enter(patch("llm_client.resolve_kb_llm_config", return_value=AUX))
            api_mock = enter(patch("llm_client.call_llm_non_streaming"))
            # A revision without a valid review must not displace an accepted first draft.
            soft_story = "我叫季小满。\n\n" + GOOD_STORY
            api_mock.side_effect = [
                (soft_story, 0.1, None),
                (v8_gate(9, 8, 8, 8, 8), 0.1, None),  # 41pt PASS!
                (REVISED_STORY, 0.1, None),
                ("not json", 0.1, None),
                ("still not json", 0.1, None),
            ]
            res = studio.run_story_studio("古代女子清醒的契机是什么？")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["studio_meta"]["total"], 41)
        self.assertEqual(res["story"], soft_story)

    def test_p1_1_mixed_schema_and_non_string_hard_defects_rejected(self):
        mixed = json.dumps({
            "scores": {
                "feed_ctr": 8, "emotional_craft": 8, "continuity_logic": 8, "ending_interact": 8,
                "feed_card_ctr": False,
            }
        })
        self.assertIsNone(studio._parse_review(mixed, GOOD_STORY))

        bad_hd = json.dumps({
            "scores": {
                "feed_card_ctr": 9, "title_promise": 9, "logic_realism": 9,
                "soul_collect": 9, "freshness_voice": 9,
            },
            "hard_defects": [{"issue": "逻辑穿帮"}],
        })
        self.assertIsNone(studio._parse_review(bad_hd, GOOD_STORY))

    def test_p1_2_malformed_response_returns_error_and_still_books_usage(self):
        bad_resp = MagicMock(status_code=200)
        bad_resp.json.return_value = {
            "choices": [],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 5000},
        }
        with patch.multiple(config, LLM_MODE="api", LLM_API_KEY="sk-live",
                            LLM_API_BASE_URL="https://api.deepseek.com/v1",
                            LLM_API_MODEL="deepseek-v4-flash", LLM_API_EXTRA_BODY={}), \
                patch.object(settings, "API_DAILY_BUDGET_GUARD_ENABLE", False), \
                patch("llm_client.requests.post", return_value=bad_resp):
            content, _el, err = llm_client.call_llm_non_streaming("hi", max_tokens=100)
        self.assertIsNone(content)
        self.assertIn("choices", err or "")
        self.assertGreater(route_metrics.get_today_api_usage()["api_cost_rmb"], 0.0)

    def test_p1_3_and_p1_4_nan_usage_and_utc_timezone_to_beijing(self):
        p, c, h = llm_token_tracker.extract_usage_tokens({
            "prompt_tokens": float("nan"),
            "prompt_cache_miss_tokens": 10000,
            "prompt_cache_hit_tokens": -5000,
            "completion_tokens": 10000,
        })
        self.assertEqual((p, c, h), (10000, 10000, 0))
        # 2026-12-31 02:30 UTC == Beijing 2026-12-31 10:30 (weekday PEAK!)
        utc_dt = datetime(2026, 12, 31, 2, 30, tzinfo=timezone.utc)
        self.assertFalse(llm_token_tracker.is_deepseek_offpeak(utc_dt))

    def test_p1_5_avoided_theme_catches_funeral_and_late_bone_ash_while_exempting_zhuiqi(self):
        self.assertFalse(detectors.check_avoided_theme("这是一篇追妻火葬场古言。")["flagged"])
        for bad in (
            "我在葬礼上主持丧葬白事。",
            "我开了一家骨灰寄存店。",
            "我专门讲恐怖鬼故事。",
            "正常开头。" * 200 + "最后他竟然把骨灰做成了烟花放上天。",
            "正常开头。" * 200 + "我在火葬场上班。",
            "正常开头。" * 200 + "我专门讲恐怖鬼故事。",
            "正常开头。" * 200 + "我把骨灰\n\n做成烟花。",
        ):
            self.assertTrue(detectors.check_avoided_theme(bad)["flagged"], bad)

    def test_p0_1_concurrent_rmb_pre_reservation_prevents_overspend(self):
        now = datetime(2026, 12, 31, 10, 30)
        with patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                            API_DAILY_MAX_CALLS=100, API_DAILY_MAX_RMB=3.0):
            route_metrics.record_api_usage(provider="deepseek-v4-flash", cost_rmb=2.90, now=now)
            with ThreadPoolExecutor(max_workers=2) as ex:
                res = list(ex.map(
                    lambda _: route_metrics.reserve_api_call(provider="deepseek-v4-flash", now=now),
                    range(2),
                ))
            # 2.90 + 0.08 = 2.98 <= 3.00 (1st allowed); 2.98 + 0.08 = 3.06 > 3.00 (2nd blocked!)
            self.assertEqual(sum(1 for ok, _ in res if ok), 1)

        # 1st call cannot exceed tiny max_rmb=0.01; corrupted day bucket fails closed; missing usage keeps reserve
        with tempfile.TemporaryDirectory() as tmp3, \
                patch.object(paths, "DATA_ROOT", tmp3), \
                patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                               API_DAILY_MAX_CALLS=100, API_DAILY_MAX_RMB=0.01):
            ok_tiny, _ = route_metrics.reserve_api_call(provider="deepseek-v4-flash", now=now)
            self.assertFalse(ok_tiny)

            p = route_metrics._metrics_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"version": 1, "days": {"2026-12-31": None}}), encoding="utf-8")
            route_metrics._read_store.cache_clear()
            ok_corrupt, _ = route_metrics.reserve_api_call(provider="deepseek-v4-flash", now=now)
            self.assertFalse(ok_corrupt)

        # HTTP 200 without usage or with empty/unpriceable usage retains conservative pre-reservation
        for bad_usage in (None, {}, {"total_tokens": 50}):
            with tempfile.TemporaryDirectory() as tmp4, \
                    patch.object(paths, "DATA_ROOT", tmp4), \
                    patch.multiple(config, LLM_MODE="api", LLM_API_KEY="sk-live",
                                   LLM_API_BASE_URL="https://api.deepseek.com/v1",
                                   LLM_API_MODEL="deepseek-v4-flash", LLM_API_EXTRA_BODY={}), \
                    patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                                   API_DAILY_MAX_CALLS=100, API_DAILY_MAX_RMB=0.10), \
                    patch.object(route_metrics, "_beijing_dt", lambda n=None: llm_token_tracker.beijing_now(n or now)):
                payload_resp = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
                if bad_usage is not None:
                    payload_resp["usage"] = bad_usage
                no_usage_resp = MagicMock(status_code=200)
                no_usage_resp.json.return_value = payload_resp
                with patch("llm_client.requests.post", return_value=no_usage_resp):
                    txt, _, err = llm_client.call_llm_non_streaming("hi", max_tokens=100)
                    self.assertEqual(txt, "ok")
                    self.assertIsNone(err)
                    # 0.08 reserved + 0.08 > 0.10 -> 2nd call MUST be blocked!
                    with self.assertRaises(llm_client.ApiBudgetExceededError):
                        llm_client.call_llm_non_streaming("hi2", max_tokens=100)

        # Corrupted negative/NaN/null/empty-string/container ledger values fail closed
        for corrupt_bucket in (
            {"totals": {"api_calls": -1}, "api_cost_rmb": 0.0, "api_reserved_rmb": 0.0},
            {"totals": {"api_calls": 0}, "api_cost_rmb": float("nan"), "api_reserved_rmb": 0.0},
            {"totals": {"api_calls": 0}, "api_cost_rmb": 0.0, "api_reserved_rmb": -0.5},
            {"totals": {"api_calls": None}, "api_cost_rmb": 0.0, "api_reserved_rmb": 0.0},
            {"totals": {"api_calls": 0}, "api_cost_rmb": "", "api_reserved_rmb": 0.0},
            {"totals": {"api_calls": 0}, "api_cost_rmb": 0.0, "api_reserved_rmb": []},
        ):
            with tempfile.TemporaryDirectory() as tmp5, \
                    patch.object(paths, "DATA_ROOT", tmp5), \
                    patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                                   API_DAILY_MAX_CALLS=100, API_DAILY_MAX_RMB=3.0):
                p = route_metrics._metrics_path()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps({"version": 1, "days": {"2026-12-31": corrupt_bucket}}, allow_nan=True), encoding="utf-8")
                route_metrics._read_store.cache_clear()
                ok_bad, _ = route_metrics.reserve_api_call(provider="deepseek-v4-flash", now=now)
                self.assertFalse(ok_bad, corrupt_bucket)

    def test_p0_3_v8_gate_rejects_legacy_4dim_downgrade_and_duplicate_keys(self):
        legacy_with_defects = json.dumps({
            "scores": {"feed_ctr": 10, "emotional_craft": 10, "continuity_logic": 10, "ending_interact": 10},
            "hard_defects": ["人物逻辑存在硬伤"],
        })
        self.assertIsNone(studio._parse_review(legacy_with_defects, GOOD_STORY, require_v8=True))
        dup_key = '{"scores":{"feed_card_ctr":9,"title_promise":9,"logic_realism":9,"soul_collect":9,"freshness_voice":9},"hard_defects":["穿帮"],"hard_defects":[]}'
        self.assertIsNone(studio._parse_review(dup_key, GOOD_STORY, require_v8=True))
        null_hd = '{"scores":{"feed_card_ctr":9,"title_promise":9,"logic_realism":9,"soul_collect":9,"freshness_voice":9},"hard_defects":null}'
        self.assertIsNone(studio._parse_review(null_hd, GOOD_STORY, require_v8=True))
        cross_layer = json.dumps({
            "scores": {"feed_card_ctr": 10, "title_promise": 10, "logic_realism": 10, "soul_collect": 10, "freshness_voice": 10},
            "feed_card_ctr": 1,
            "hard_defects": [],
        })
        self.assertIsNone(studio._parse_review(cross_layer, GOOD_STORY, require_v8=True))


if __name__ == "__main__":
    unittest.main()
