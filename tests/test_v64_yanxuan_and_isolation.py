# -*- coding: utf-8 -*-
"""v6.4 回归测试：网页模式严格零 API 消耗、先写后发随机间隔、盐选爆款写作引擎重构。"""

from contextlib import ExitStack
from datetime import datetime, timedelta
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
from config import story as settings
from automation import planner
from automation.model import TASK_TYPES, normalize_plan
from core import story_studio as studio
from workflows.workflow_generation import GenerationMixin


LINE = "我把账本甩在他脸上，顺手把门反锁，他脸上的假笑当场裂开。"
STORY = "结婚三周年当晚，我往丈夫手机发了张陌生男人的腹肌照。\n\n" + "\n\n".join(
    f"{i}\n\n" + "\n\n".join([LINE] * 32) for i in range(1, 6)
)
SPINE = (
    "=== 选定故事骨架 ===\n"
    "【读者核心情绪】狠爽反杀\n"
    "【人物与声口】清醒毒舌女主 vs 装乖吃绝户渣男\n"
    "【开篇强钩（前150字）】纪念日当晚故意试探\n"
    "【分节局势翻转（3到4次反转）】1节反将一军；2节抓到假账；3节当众揭穿；4节反锁破局；5节彻底清算\n"
    "【伏笔道具与高潮兑现】旧U盘与录音笔\n"
    "【痛快收束与余味】签字净身出户\n"
)


def _review(ctr=8, craft=8, logic=8, ending=8):
    return json.dumps({
        "scores": {
            "feed_ctr": ctr,
            "emotional_craft": craft,
            "continuity_logic": logic,
            "ending_interact": ending,
        },
        "verified_bugs": [],
        "repetition_or_bloat": [],
        "top_fixes": [],
        "need_polish": False,
    }, ensure_ascii=False)


class WebModeZeroApiIsolationTest(unittest.TestCase):
    def test_defaults_enforce_pure_web_zero_api(self):
        self.assertFalse(settings.STORY_STUDIO_HYBRID_API_AUX)
        self.assertFalse(settings.WEB_FAILOVER_TO_API)

    def test_web_studio_never_calls_api_even_when_valid_keys_configured(self):
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(
                config,
                LLM_MODE="web",
                LLM_API_KEY="sk-live-secret-key",
                LLM_API_BASE_URL="https://api.deepseek.com",
                LLM_API_MODEL="deepseek-v4-pro",
                KB_LLM_API_KEY="sk-kb-secret-key",
                KB_LLM_BASE_URL="https://api.deepseek.com",
                KB_LLM_MODEL="deepseek-v4-pro",
            ))
            enter(patch.multiple(
                settings,
                STORY_STUDIO_HYBRID_API_AUX=False,
                WEB_FAILOVER_TO_API=False,
                STORY_DIVERSITY_LEDGER_ENABLE=False,
                RECENT_NAMES_AVOID_ENABLE=False,
                STORY_QUALITY_GATE_ENABLE=True,
                STORY_STUDIO_MAX_POLISH_ROUNDS=1,
                STORY_STUDIO_MAX_WEB_SENDS=4,
            ))
            api_non_stream = enter(patch("llm_client.call_llm_non_streaming",
                                         side_effect=AssertionError("网页模式绝不能调用非流式 API")))
            api_stream = enter(patch("llm_client._call_llm_streaming",
                                     side_effect=AssertionError("网页模式绝不能调用流式 API")))
            resolve_kb = enter(patch("llm_client.resolve_kb_llm_config",
                                     side_effect=AssertionError("纯网页模式无需解析 KB API")))
            web_mock = enter(patch("web_drivers.get_driver"))
            writer = web_mock.return_value
            writer.provider_name = "Yuanbao"
            writer.observed_model_selection = {"model": "DeepSeek"}
            writer.generate.return_value = STORY
            iso = enter(patch("web_drivers.generate_isolated",
                              side_effect=AssertionError("v6.6 网页轻量化单会话模式绝不开第二审稿页")))

            result = studio.run_story_studio("有没有让人拍案叫绝的反转故事？")

        self.assertTrue(result["ok"])
        self.assertEqual(result["model_chain"]["channel"], "web")
        self.assertEqual(result["studio_meta"]["web_sends"], 1)
        self.assertEqual(result["studio_meta"]["rubric_version"], "v6.9.1-yanxuan-soul")
        self.assertEqual(result["studio_meta"]["execution_mode"], "web_light_single_session")
        self.assertTrue(result["studio_meta"]["local_verified"])
        iso.assert_not_called()
        api_non_stream.assert_not_called()
        api_stream.assert_not_called()
        resolve_kb.assert_not_called()

    def test_web_ui_error_does_not_silently_spend_api_by_default(self):
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(
                config,
                LLM_MODE="web",
                LLM_API_KEY="sk-live-secret-key",
                LLM_API_BASE_URL="https://api.deepseek.com",
                LLM_API_MODEL="deepseek-v4-pro",
            ))
            enter(patch.multiple(
                settings,
                STORY_STUDIO_HYBRID_API_AUX=False,
                WEB_FAILOVER_TO_API=False,
                STORY_DIVERSITY_LEDGER_ENABLE=False,
                RECENT_NAMES_AVOID_ENABLE=False,
                STORY_QUALITY_GATE_ENABLE=False,
                STORY_STUDIO_MAX_POLISH_ROUNDS=0,
            ))
            api_mock = enter(patch("llm_client.call_llm_non_streaming",
                                   side_effect=AssertionError("默认网页模式异常绝不偷走 API")))
            web_mock = enter(patch("web_drivers.get_driver"))
            web_mock.return_value.generate.side_effect = [SPINE, RuntimeError("找不到输入框，前端可能改版")]
            result = studio.run_story_studio("测试题目")
        self.assertFalse(result["ok"])
        api_mock.assert_not_called()

    def test_generation_mixin_web_breaker_respects_failover_switch(self):
        class Fake(GenerationMixin):
            def __init__(self):
                self._web_fail_consecutive = 99

            def _generate_web(self, *a, **k):
                return "pure-web-story"

            def _generate_api(self, *a, **k):
                raise AssertionError("关闭 WEB_FAILOVER_TO_API 后不应走 API 断路器")

        with patch("config.LLM_MODE", "web"), \
                patch("config.story.WEB_FAILOVER_TO_API", False):
            self.assertEqual(Fake().generate_story("题", "答"), "pure-web-story")

    def test_studio_api_hard_guard_blocks_pure_web(self):
        with patch.multiple(config, LLM_MODE="web", LLM_API_KEY="sk-live"), \
                patch.multiple(settings, STORY_STUDIO_HYBRID_API_AUX=False,
                               WEB_FAILOVER_TO_API=False), \
                patch("llm_client.call_llm_non_streaming",
                      side_effect=AssertionError("不应触发 API")):
            calls = studio._StudioCalls()
            self.assertIsNone(calls._api("review", "prompt"))
            self.assertIsNone(calls._api("draft", "prompt", force_primary=True))


class RandomizedPairIntervalTest(unittest.TestCase):
    def _six_pair_plan(self):
        tasks = {t: {"enabled": False, "daily_cap": 0} for t in TASK_TYPES}
        tasks["full_chain"] = {"enabled": True, "daily_cap": 6, "min_gap_minutes": 66}
        tasks["publish_drafts"] = {
            "enabled": True, "daily_cap": 6, "min_gap_minutes": 66,
            "params": {"order": "newest_first", "source": "all"},
        }
        return normalize_plan({
            "enabled": True,
            "window": {"start": "07:00", "end": "23:30"},
            "min_gap_minutes": 60,
            "gap_jitter_ratio": 0.6,
            "jitter_minutes": 8,
            "pair_write_publish": True,
            "tasks": tasks,
        })

    def test_paired_intervals_are_strictly_ordered_and_genuinely_randomized(self):
        plan = self._six_pair_plan()
        day_series = []
        for day_num in (23, 24, 25):
            now = datetime(2026, 12, day_num, 7, 0, 0)
            day = planner.materialize_day(now, plan, {}, {})
            sched = day["schedule"]
            by_key = {j["key"]: j for j in sched}
            writes = sorted(
                [j for j in sched if j["type"] == "full_chain" and j["status"] == planner.STATUS_PLANNED],
                key=lambda j: j["planned_at"],
            )
            pubs = sorted(
                [j for j in sched if j["type"] == "publish_drafts" and j["status"] == planner.STATUS_PLANNED],
                key=lambda j: j["planned_at"],
            )
            self.assertEqual(len(writes), 6)
            self.assertEqual(len(pubs), 6)
            deltas = []
            for idx, pub in enumerate(pubs):
                w = by_key[pub["paired_write_key"]]
                wt = datetime.fromisoformat(w["planned_at"])
                pt = datetime.fromisoformat(pub["planned_at"])
                delta_min = (pt - wt).total_seconds() / 60.0
                self.assertGreaterEqual(delta_min, planner.PAIR_PUBLISH_DELAY_MINUTES)
                self.assertLessEqual(delta_min, planner.PAIR_PUBLISH_MAX_DELAY_MINUTES)
                if idx + 1 < len(writes):
                    next_wt = datetime.fromisoformat(writes[idx + 1]["planned_at"])
                    self.assertLess(pt, next_wt)
                deltas.append(round(delta_min, 1))
            for a, b in zip(pubs, pubs[1:]):
                gap = (datetime.fromisoformat(b["planned_at"])
                       - datetime.fromisoformat(a["planned_at"])).total_seconds() / 60.0
                self.assertGreaterEqual(gap, 66.0 - 1e-6)
            # 每组间隔跨度显著拉开，不再全部挤在 25-35 分钟窄带内
            self.assertGreaterEqual(max(deltas) - min(deltas), 30.0, deltas)
            day_series.append(tuple(deltas))
        # 不同日期的随机间隔分布彼此不同，且同一天重复计算完全可复现
        self.assertGreaterEqual(len(set(day_series)), 2)
        again = planner.materialize_day(datetime(2026, 12, 23, 7, 0, 0), plan, {}, {})
        self.assertEqual(
            [j["planned_at"] for j in again["schedule"] if j["type"] == "publish_drafts"],
            [j["planned_at"] for j in planner.materialize_day(
                datetime(2026, 12, 23, 7, 0, 0), plan, {}, {})["schedule"]
             if j["type"] == "publish_drafts"],
        )


class YanxuanCraftAndVoiceSanitizerTest(unittest.TestCase):
    def test_studio_prompts_embody_yanxuan_drama_and_kill_ai_bloat(self):
        arch = studio.build_architect_prompt("有没有让人解气的打脸爽文？")
        self.assertIn("连环局势翻转", arch)
        self.assertIn("快进日常", arch)
        self.assertIn("不强行改成生活流", arch)
        self.assertNotIn("高潮与生活烟火余味", arch)

        draft = studio.build_draft_prompt("有没有让人解气的打脸爽文？", SPINE)
        self.assertIn("严杀 AI 味与无效细节注水", draft)
        self.assertIn("手在抖", draft)
        self.assertIn("机械碎句水文", draft)
        self.assertIn("痛快收束与余味", draft)
        self.assertIn("第一人称", draft)

        draft_third = studio.build_draft_prompt("请用第三人称写一个宫斗反转故事", SPINE)
        self.assertIn("按题目采用第三人称", draft_third)

        rev = studio.build_review_prompt("题目", STORY)
        self.assertIn("机械换行", rev)
        self.assertIn("生活烟火", rev)

        pol = studio.build_polish_prompt("题目", STORY, [])
        self.assertNotIn("生活温度", pol)
        self.assertIn("局部修订", pol)
        self.assertIn("编号小节", pol)

    def test_legacy_mechanical_author_profile_is_sanitized_without_losing_craft(self):
        legacy_profile = {
            "author": "旧签名",
            "signature": {
                "voice_signature": "嘴毒清醒、算盘打得响",
                "info_control": "每隔一两千字掀开一层新底牌",
                "satisfaction_mechanics": ["公开场合反杀打脸"],
                "style": "短句+白描奠基，感官写实驱动，情绪不直接陈述而通过身体反应和动作呈现。零修辞洁癖，比喻极低（0.9‰），靠具体细节与信息落差制造爽感。",
                "sentence_rhythm": "句长P10=8/P50=20/P90=40，短句占0.5，长句仅0.09。平均23.9字，节奏为快碎句常态；短句多用于动作推进，长句用于心理沉浸。",
                "dialogue_style": "台词短促口语化，用于对抗。对话间常嵌入动作细节，以视觉/触觉切断语言流畅性。",
                "tone": "锋利反击",
                "narrative_techniques": ["跳过过渡直接切入高潮"],
                "avoid": [
                    "极少使用长句堆叠或复杂从句（长句仅占0.09）",
                    "几乎不写抽象心理描写或情感形容词",
                    "很少使用感叹号（1.6‰）与反问句（5‰），情绪压入短句动词而非标点",
                ],
                "opening_patterns": ["不可泄漏的旧开头"],
                "signature_phrases": ["不可泄漏的口头禅"],
            },
        }
        rendered = studio.render_studio_voice(legacy_profile)
        for keep in ("嘴毒清醒", "掀开一层新底牌", "公开场合反杀打脸", "信息落差制造爽感",
                     "台词短促口语化", "跳过过渡直接切入高潮", "锋利反击"):
            self.assertIn(keep, rendered)
        for dropped in ("P10=8", "短句占0.5", "0.9‰", "快碎句常态",
                        "通过身体反应", "切断语言流畅性", "不写抽象心理",
                        "很少使用感叹号", "不可泄漏"):
            self.assertNotIn(dropped, rendered)

    def test_diversity_ledger_prompt_no_longer_forces_daily_life_setting(self):
        with tempfile.TemporaryDirectory() as root:
            ledger = studio.DiversityLedger(Path(root, "div.json"))
            ledger.record_published("悬疑题", "我推开门进了病房。", {})
            prompt = ledger.recent_avoid_prompt()
            self.assertNotIn("生活场景", prompt)
            self.assertIn("主舞台与人物身份", prompt)

    def test_parse_spine_accepts_both_v64_and_legacy_fields(self):
        parsed = studio.parse_spine_markdown(SPINE)
        self.assertEqual(parsed["读者核心情绪"], "狠爽反杀")
        self.assertIn("3节当众揭穿", parsed["分节局势翻转（3到4次反转）"])
        self.assertEqual(parsed["痛快收束与余味"], "签字净身出户")


if __name__ == "__main__":
    unittest.main()
