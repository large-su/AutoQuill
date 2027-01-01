# -*- coding: utf-8 -*-
"""Complete original references, direct drafting, billing and originality gates."""

from contextlib import ExitStack
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import requests

import config
from config import story as settings
from core import evolution, paths, reference_corpus as rc, route_metrics, story_studio as studio
from core.story_length import resolve_studio_length_policy
from core.zhihu_format import format_zhihu_story
import llm_client

AUX = ("aux-key", "https://review.invalid", "deepseek-v4-flash", {})

MOD_EXEMPLAR = (
    "分开那晚，公寓楼下风很冷。我把工牌与钥匙搁在玄关，他站在窗边没回头。\n\n"
    + "\n\n".join(
        f"{i}\n\n" + ("地铁穿过高架桥时，车厢玻璃映出他克制的侧脸，手里的咖啡早已凉透。" * 20)
        for i in range(1, 9)
    )
)
ANC_EXEMPLAR = (
    "宫门落锁那日，贵妃赏了我一盏温茶，我垂首接过，听见廊下雪落无声。\n\n"
    + "\n\n".join(
        f"{i}\n\n" + ("侯府后院的青石板渗着寒意，嬷嬷提着灯笼穿过回廊，催着各房核对嫁妆礼单。" * 20)
        for i in range(1, 9)
    )
)
AVOIDED_EXEMPLAR = (
    "我在殡仪馆值夜班，专门给死人化妆并寄存骨灰盒。\n\n"
    + "\n\n".join(
        f"{i}\n\n" + ("灵堂外的纸钱飘了一地，鬼魂站在棺材旁边冲我笑。" * 25)
        for i in range(1, 9)
    )
)

DIRECT_LINE = "我推开工作室木门，把刚修好的调音扳手放回桌面，窗外刚好飘起细雪。"
GOOD_DIRECT_STORY = (
    "答应帮闺蜜搅黄一场相亲时，我压根没想过对面坐着的是老熟人。\n\n"
    "他低头试着柠檬水的温度，抬眼喊出我名字那一刻，空气彻底静了。\n\n"
    "当年那句没说完的告别，绕了这么久，还是落回了同一张桌上。\n\n"
    + "\n\n".join(
        f"{i}\n\n" + "\n\n".join([DIRECT_LINE] * 26)
        for i in range(1, 9)
    )
)
SHORT_DIRECT_STORY = (
    "答应帮闺蜜搅黄一场相亲时，我压根没想过对面坐着的是老熟人。\n\n"
    + "\n\n".join(
        f"{i}\n\n" + "\n\n".join([DIRECT_LINE] * 20)
        for i in range(1, 7)
    )
)


def v8_gate(ctr=9, tp=9, lr=8, sol=8, fv=8, *, hard_defects=None, directives=None):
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
        "card_verdict": "开篇钩子极强",
        "revision_directives": list(directives or []),
    }, ensure_ascii=False)


class ThreeTierExemplarSelectorTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "data" / "reference_corpus" / "reference_corpus.sqlite3"
        self.state_path = self.root / "data" / "state" / "exemplar_recent.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _seed_corpus(self):
        rc.record_reference_story(
            "yanxuan_member", "现代甜宠真迹", MOD_EXEMPLAR,
            source_key="yanxuan:title:现代敏感标题", likes=95000, db_path=self.db_path,
        )
        rc.record_reference_story(
            "yanxuan_member", "古代权谋真迹", ANC_EXEMPLAR,
            source_key="yanxuan:anc:1", likes=88000, db_path=self.db_path,
        )
        rc.record_reference_story(
            "yanxuan_member", "白事鬼怪禁材", AVOIDED_EXEMPLAR,
            source_key="yanxuan:bad:1", likes=120000, db_path=self.db_path,
        )

    def test_tier1_era_alignment_and_avoided_theme_exclusion(self):
        self._seed_corpus()
        mod_pick = rc.select_story_references(
            "现代职场大女主怎么清醒反杀公公偏心？",
            topic_tags=("现代", "职场", "大女主"),
            mode="corpus_first",
            db_path=self.db_path,
            state_path=self.state_path,
        )
        self.assertTrue(mod_pick)
        self.assertEqual(mod_pick[0]["source"], "local_yanxuan")
        self.assertEqual(mod_pick[0]["source_key"], "yanxuan:title:现代敏感标题")
        self.assertEqual(mod_pick[0]["era"], "modern")

        anc_pick = rc.select_story_references(
            "古代女子在侯府里清醒的契机是什么？",
            topic_tags=("古言", "宅斗"),
            mode="corpus_first",
            db_path=self.db_path,
            state_path=self.state_path,
        )
        self.assertTrue(anc_pick)
        self.assertEqual(anc_pick[0]["source_key"], "yanxuan:anc:1")
        self.assertEqual(anc_pick[0]["era"], "ancient")

        # Late avoided theme hidden in middle/tail is also excluded after assembly
        late_bad = MOD_EXEMPLAR[:6000] + "\n\n后来我在火葬场专门给死人化妆寄存骨灰。\n\n" + MOD_EXEMPLAR[-2000:]
        rc.record_reference_story(
            "yanxuan_member", "藏尾白事", late_bad,
            source_key="yanxuan:latebad:1", likes=200000, db_path=self.db_path,
        )
        for item in rc.select_story_references("好看的故事", db_path=self.db_path, state_path=self.state_path):
            self.assertNotIn(item["source_key"], ("yanxuan:bad:1", "yanxuan:latebad:1"))

    def test_tier1_cooldown_uses_opaque_hashes_and_preserves_single_line_exemplar(self):
        self._seed_corpus()
        rc.record_reference_story(
            "yanxuan_member", "现代都市另一篇", MOD_EXEMPLAR.replace("咖啡", "热茶"),
            source_key="yanxuan:mod:2", likes=70000, db_path=self.db_path,
        )
        # Write a dirty historical row with unexpected fields + raw title key; record_exemplar_used must sanitize
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps([
            {"date": "2026-12-30", "source_key": "yanxuan:title:不该留下的标题", "secret": "leak"},
        ], ensure_ascii=False), encoding="utf-8")
        rc.record_exemplar_used("yanxuan:title:现代敏感标题", state_path=self.state_path)
        raw_state = self.state_path.read_text(encoding="utf-8")
        self.assertNotIn("现代敏感标题", raw_state)
        self.assertNotIn("不该留下的标题", raw_state)
        self.assertNotIn("secret", raw_state)
        rows = json.loads(raw_state)
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0].keys()), {"date", "key_hash"})
        self.assertTrue(rows[0]["key_hash"].startswith("ex:"))

        picked = rc.select_story_references(
            "现代职场大女主怎么反击？",
            mode="corpus_first", cooldown=15,
            db_path=self.db_path, state_path=self.state_path,
        )
        self.assertEqual(picked[0]["source_key"], "yanxuan:mod:2")

        huge_single_line = "她推开办公室的门看着满城细雪。" * 2000
        full = rc.select_story_references("现代故事", mode="ref_only", ref_answer=huge_single_line)
        self.assertEqual(full[0]["full_content"], huge_single_line)

    def test_tier2_ref_answer_fallback_and_tier3_none(self):
        ref_pick = rc.select_story_references(
            "好看的现代故事",
            ref_answer=MOD_EXEMPLAR,
            mode="corpus_first",
            db_path=self.db_path,
            state_path=self.state_path,
        )
        self.assertFalse(self.db_path.exists())
        self.assertTrue(ref_pick)
        self.assertEqual(ref_pick[0]["source"], "zhihu_ref_answer")
        self.assertEqual(ref_pick[0]["source_key"], "ref_answer")

        self.assertFalse(rc.select_story_references(
            "好看的故事", ref_answer=MOD_EXEMPLAR, mode="off",
            db_path=self.db_path, state_path=self.state_path,
        ))
        self.assertFalse(rc.select_story_references(
            "好看的故事", ref_answer="太短", mode="corpus_first",
            db_path=self.db_path, state_path=self.state_path,
        ))


class TrailingMarkersAndMultiTurnClientTest(unittest.TestCase):
    def setUp(self):
        # P1-12: Strictly isolate DATA_ROOT so mocked HTTP calls never touch real developer ledger
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_data = paths.DATA_ROOT
        paths.DATA_ROOT = self._tmp.name

    def tearDown(self):
        paths.DATA_ROOT = self._orig_data
        self._tmp.cleanup()

    def test_format_zhihu_story_strips_trailing_end_markers_idempotently(self):
        body = "她推开门笑了。\n\n1\n\n故事走到这里刚刚好。"
        for marker in ("end.", "THE END.", "收尾。", "（全文完）", "【完】", "备案号:YXXB12345678"):
            cleaned = format_zhihu_story(f"{body}\n\n{marker}")
            self.assertEqual(cleaned, body)
            self.assertEqual(format_zhihu_story(cleaned), cleaned)
        # Narrative line mentioning 备案号：短字 must not be stripped
        narrative = body + "\n\n备案号：她冷笑一声撕掉了文件。"
        self.assertIn("她冷笑一声", format_zhihu_story(narrative))

    def test_call_llm_non_streaming_multiturn_validation_and_truncation_reject(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "choices": [{"message": {"content": "新原创正文"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 100},
        }
        msgs = [
            {"role": "user", "content": "旧问题"},
            {"role": "assistant", "content": "真实范文"},
            {"role": "user", "content": "新问题"},
        ]
        with patch.multiple(config, LLM_MODE="api", LLM_API_KEY="sk-live",
                            LLM_API_BASE_URL="https://api.deepseek.com/v1",
                            LLM_API_MODEL="deepseek-v4-flash", LLM_API_EXTRA_BODY={}), \
                patch.object(settings, "API_DAILY_BUDGET_GUARD_ENABLE", False), \
                patch("llm_client.requests.post", return_value=resp) as post_mock:
            text, _el, err = llm_client.call_llm_non_streaming(
                "fallback", max_tokens=32768, messages=msgs,
                extra_body={"messages": [{"role": "user", "content": "hijack"}], "reasoning_effort": "low"},
            )
            self.assertIsNone(err)
            self.assertEqual(text, "新原创正文")
            sent_payload = post_mock.call_args.kwargs["json"]
            self.assertEqual(sent_payload["messages"], msgs)

            # Malformed messages list rejected cleanly
            bad_t, _, bad_err = llm_client.call_llm_non_streaming(
                "fallback", max_tokens=100, messages=[{"role": "user", "content": "ok"}, {"role": "bad", "content": ""}],
            )
            self.assertIsNone(bad_t)
            self.assertIn("非法", bad_err)

        # P1-11: Nonempty finish_reason='length' rejected when reject_truncated=True (even after fallback)
        r_trunc = MagicMock(status_code=200)
        r_trunc.json.return_value = {
            "choices": [{"message": {"content": "写到一半突然断"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 16000},
        }
        with patch.multiple(config, LLM_MODE="api", LLM_API_KEY="sk-live",
                            LLM_API_BASE_URL="https://api.deepseek.com/v1",
                            LLM_API_MODEL="deepseek-v4-flash", LLM_API_EXTRA_BODY={}), \
                patch.object(settings, "API_DAILY_BUDGET_GUARD_ENABLE", False), \
                patch("llm_client.requests.post", return_value=r_trunc):
            t_out, _, t_err = llm_client.call_llm_non_streaming(
                "prompt", max_tokens=16000, reject_truncated=True,
            )
        self.assertIsNone(t_out)
        self.assertIn("截断", t_err)

    def test_p1_06_07_08_budget_dynamic_reservation_ambiguous_retain_and_corrupt_protection(self):
        now = datetime(2026, 12, 31, 10, 30)  # weekday peak
        with patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                            API_DAILY_MAX_CALLS=100, API_DAILY_MAX_RMB=3.0):
            # P1-06: 2.90 spent + 32,768 max_tokens Flash peak call (conservative upper bound ~¥0.28) MUST be rejected!
            route_metrics.record_api_usage(provider="deepseek-v4-flash", cost_rmb=2.90, now=now)
            ok, reason = route_metrics.reserve_api_call(
                provider="deepseek-v4-flash", max_tokens=32768, prompt_chars=8000, now=now,
            )
            self.assertFalse(ok)
            self.assertIn("安全上限", reason)

            # P1-C: Incomplete usage (missing completion_tokens) must NOT release entire output reservation!
        with tempfile.TemporaryDirectory() as tmp_c, \
                patch.object(paths, "DATA_ROOT", tmp_c), \
                patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                               API_DAILY_MAX_CALLS=100, API_DAILY_MAX_RMB=3.0):
            ok_r, res_obj = route_metrics.reserve_api_call(
                provider="deepseek-v4-flash", max_tokens=16000, prompt_chars=2000, now=now,
            )
            self.assertTrue(ok_r)
            reserved_init = res_obj["reserved_rmb"]
            self.assertGreater(reserved_init, 0.10)
            route_metrics.record_api_usage(
                provider="deepseek-v4-flash",
                usage={"prompt_tokens": 8000},  # missing completion_tokens!
                reservation=res_obj,
                now=now,
            )
            self.assertGreater(route_metrics.get_today_api_usage(now=now)["api_reserved_rmb"], 0.05)

            ok_r2, res_obj2 = route_metrics.reserve_api_call(
                provider="deepseek-v4-flash", max_tokens=16000, prompt_chars=2000, now=now,
            )
            self.assertTrue(ok_r2)
            prev_res2 = route_metrics.get_today_api_usage(now=now)["api_reserved_rmb"]
            route_metrics.record_api_usage(
                provider="deepseek-v4-flash",
                usage={"completion_tokens": 500, "total_tokens": 10500},  # missing prompt_tokens!
                reservation=res_obj2,
                now=now,
            )
            self.assertGreater(
                route_metrics.get_today_api_usage(now=now)["api_reserved_rmb"],
                prev_res2 - res_obj2["reserved_rmb"] + 0.05,
            )

        # P1-07 & P1-D: ReadTimeout, ConnectionError, & HTTP 200 non-object retain conservative reservation!
        with tempfile.TemporaryDirectory() as tmp2, \
                patch.object(paths, "DATA_ROOT", tmp2), \
                patch.multiple(config, LLM_MODE="api", LLM_API_KEY="sk-live",
                               LLM_API_BASE_URL="https://api.deepseek.com/v1",
                               LLM_API_MODEL="deepseek-v4-flash", LLM_API_EXTRA_BODY={}), \
                patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                               API_DAILY_MAX_CALLS=10, API_DAILY_MAX_RMB=3.0):
            with patch("llm_client.requests.post", side_effect=requests.exceptions.ReadTimeout("slow")):
                res_c, _, _ = llm_client.call_llm_non_streaming("hi", max_tokens=4096)
            self.assertIsNone(res_c)
            r1 = route_metrics.get_today_api_usage()["api_reserved_rmb"]
            self.assertGreater(r1, 0.0)

            with patch("llm_client.requests.post", side_effect=requests.exceptions.ConnectionError("body timeout")):
                res_ce, _, _ = llm_client.call_llm_non_streaming("hi", max_tokens=4096)
            self.assertIsNone(res_ce)
            r2 = route_metrics.get_today_api_usage()["api_reserved_rmb"]
            self.assertGreater(r2, r1)

            bad_obj = MagicMock(status_code=200)
            bad_obj.json.return_value = ["not", "dict"]
            with patch("llm_client.requests.post", return_value=bad_obj):
                res_c2, _, _ = llm_client.call_llm_non_streaming("hi", max_tokens=4096)
            self.assertIsNone(res_c2)
            self.assertGreater(route_metrics.get_today_api_usage()["api_reserved_rmb"], r2)

        # P1-E: Lock acquisition OSError fails closed when budget guard is enabled!
        with tempfile.TemporaryDirectory() as tmp4, \
                patch.object(paths, "DATA_ROOT", tmp4), \
                patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                               API_DAILY_MAX_CALLS=10, API_DAILY_MAX_RMB=3.0), \
                patch("builtins.open", side_effect=PermissionError("locked")):
            ok_lock, msg_lock = route_metrics.reserve_api_call(provider="deepseek-v4-flash", now=now)
            self.assertFalse(ok_lock)
            self.assertIn("加锁失败", msg_lock)

        # P1-08: Ordinary record_route MUST NOT reset a corrupted daily bucket!
        with tempfile.TemporaryDirectory() as tmp3, \
                patch.object(paths, "DATA_ROOT", tmp3), \
                patch.multiple(settings, API_DAILY_BUDGET_GUARD_ENABLE=True,
                               API_DAILY_MAX_CALLS=10, API_DAILY_MAX_RMB=3.0):
            day = now.strftime("%Y-%m-%d")
            mpath = Path(tmp3) / "data" / "state" / "route_metrics.json"
            mpath.parent.mkdir(parents=True, exist_ok=True)
            mpath.write_text(json.dumps({"version": 1, "days": {day: "corrupted"}}), encoding="utf-8")
            ok_before, _ = route_metrics.reserve_api_call(provider="deepseek-v4-flash", now=now)
            self.assertFalse(ok_before)
            route_metrics.record_route("api", provider="deepseek-v4-flash", now=now)
            ok_after, _ = route_metrics.reserve_api_call(provider="deepseek-v4-flash", now=now)
            self.assertFalse(ok_after)


class DirectStudioFlowTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "data" / "reference_corpus" / "reference_corpus.sqlite3"
        rc.record_reference_story(
            "yanxuan_member", "现代高赞A", MOD_EXEMPLAR,
            source_key="yanxuan:mod:A", likes=95000, db_path=self.db_path,
        )
        rc.record_reference_story(
            "yanxuan_member", "现代高赞B", MOD_EXEMPLAR.replace("咖啡", "热豆浆").replace("高架桥", "江桥"),
            source_key="yanxuan:mod:B", likes=82000, db_path=self.db_path,
        )
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        enter(patch.object(paths, "DATA_ROOT", str(self.root)))
        enter(patch.multiple(config, LLM_MODE="api", LLM_API_MODEL="deepseek-v4-flash",
                             LLM_API_KEY="sk-main", LLM_API_BASE_URL="https://api.deepseek.com/v1",
                             LLM_API_EXTRA_BODY={}))
        enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                             RECENT_NAMES_AVOID_ENABLE=False, STORY_QUALITY_GATE_ENABLE=True,
                             STORY_QUALITY_GATE_MODE="polish_and_shadow",
                             STORY_STUDIO_MAX_POLISH_ROUNDS=1,
                             STORY_API_EXEMPLAR_MODE="corpus_first",
                             STORY_QUALITY_V8_ENABLE=True, API_DAILY_BUDGET_GUARD_ENABLE=False))
        enter(patch("llm_client.resolve_kb_llm_config", return_value=AUX))
        self.api = enter(patch("llm_client.call_llm_non_streaming"))
        self.web = enter(patch("web_drivers.get_driver"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_direct_single_pass_draft_plus_review_passes_in_2_api_calls(self):
        self.assertGreaterEqual(len(GOOD_DIRECT_STORY), 6000)
        self.api.side_effect = [
            (GOOD_DIRECT_STORY, 0.3, None),
            (v8_gate(9, 9, 8, 8, 8), 0.1, None),
        ]
        res = studio.run_story_studio(
            "有没有能把你甜哭的现代短篇小说?",
            topic_tags=("现代", "甜文"),
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["disposition"], "PASS")
        self.assertEqual(res["studio_meta"]["rubric_version"], "v7.3.0-direct")
        self.assertEqual(res["studio_meta"]["execution_mode"], "api_direct")
        self.assertEqual(res["studio_meta"]["exemplar_source"], "local_yanxuan")
        self.assertEqual(res["studio_meta"]["api_action"], "pass_first_try")
        self.assertEqual(self.api.call_count, 2)
        draft_call = self.api.call_args_list[0]
        self.assertEqual(draft_call.kwargs["max_tokens"], 32768)
        self.assertTrue(draft_call.kwargs["reject_truncated"])
        msgs = draft_call.kwargs["messages"]
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "user", "user"])
        self.assertIn("第一人称「我」", msgs[-1]["content"])
        self.assertIn("热豆浆", msgs[2]["content"])
        self.assertIn("咖啡", msgs[1]["content"])
        self.assertNotIn("【阅读材料", self.api.call_args_list[1].args[0])
        self.assertEqual(draft_call.kwargs["extra_body"]["reasoning_effort"], "high")
        self.assertEqual(draft_call.kwargs["extra_body"]["thinking"]["type"], "enabled")
        self.assertEqual(res["studio_meta"]["reference_count"], 2)
        self.web.assert_not_called()
        state_file = self.root / "data" / "state" / "exemplar_recent.json"
        self.assertTrue(state_file.is_file())
        compact = evolution._compact_studio_meta(res["studio_meta"])
        self.assertEqual(compact["total"], 42)
        self.assertEqual(compact["reference_count"], 2)
        self.assertNotIn("热豆浆", str(compact))
        self.assertEqual(compact["exemplar_source"], "local_yanxuan")
        self.assertEqual(compact["scores"]["feed_card_ctr"], 9)

    def test_copy_of_either_reference_is_held_before_review(self):
        for copy in (MOD_EXEMPLAR, MOD_EXEMPLAR.replace("咖啡", "热豆浆").replace("高架桥", "江桥")):
            with self.subTest(ending=copy[-30:]):
                self.api.reset_mock()
                self.api.return_value = (copy, 0.2, None)
                res = studio.run_story_studio("现代甜宠短篇", topic_tags=("现代", "甜宠"))
                self.assertFalse(res["ok"])
                self.assertIn("重合", res["failure_reason"])
                self.assertEqual(self.api.call_count, 1)
                self.assertFalse((self.root / "data/state/exemplar_recent.json").exists())

    def test_copy_from_second_reference_during_revision_cannot_pass(self):
        self.api.side_effect = [
            (SHORT_DIRECT_STORY, 0.2, None),
            (v8_gate(), 0.1, None),
            (MOD_EXEMPLAR.replace("咖啡", "热豆浆").replace("高架桥", "江桥"), 0.2, None),
        ]
        res = studio.run_story_studio("现代甜宠短篇")
        self.assertFalse(res["ok"])
        self.assertFalse(res["studio_meta"]["polished"])
        self.assertEqual(self.api.call_count, 3)

    def test_direct_short_story_below_floor_triggers_expansion_revision(self):
        self.assertLess(len(SHORT_DIRECT_STORY), 6000)
        self.assertGreaterEqual(len(SHORT_DIRECT_STORY), 3500)
        self.api.side_effect = [
            (SHORT_DIRECT_STORY, 0.2, None),
            (v8_gate(9, 9, 8, 8, 8), 0.1, None),
            (GOOD_DIRECT_STORY, 0.2, None),
            (v8_gate(9, 9, 8, 8, 8), 0.1, None),
        ]
        res = studio.run_story_studio(
            "现代甜宠短篇",
            topic_tags=("现代", "甜宠"),
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["studio_meta"]["api_action"], "polish")
        rev_prompt = self.api.call_args_list[2].args[0]
        self.assertIn("7000–9200", rev_prompt)
        self.assertGreaterEqual(len(res["story"]), 6000)

    def test_p1_a_unreviewed_api_v8_manuscript_never_passes_under_shadow_mode(self):
        # Even with global STORY_QUALITY_GATE_MODE='polish_and_shadow' (preserving Web compatibility),
        # API V8 mode MUST hold unreviewed drafts as REVIEW_UNAVAILABLE and NOT record cooldown!
        self.api.side_effect = [
            (GOOD_DIRECT_STORY, 0.2, None),
            ("not json", 0.1, None),
            ("still not json", 0.1, None),
        ]
        res = studio.run_story_studio("现代甜宠短篇", topic_tags=("现代", "甜宠"))
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["disposition"], "REVIEW_UNAVAILABLE")
        self.assertFalse((self.root / "data" / "state" / "exemplar_recent.json").exists())

    def test_p1_01_02_03_10_formatted_originality_final_length_explicit_prompts_and_v8_schema(self):
        # P1-01: Curly quotes normalized to corner quotes expose a >=35c exact match against exemplar
        ex_quote_line = "他说：「这盏灯留给你，冬天修东西的时候别再把手冻伤了，以后记得按时吃饭。」"
        raw_sneaky = GOOD_DIRECT_STORY[:3000] + "\n\n他说：“这盏灯留给你，冬天修东西的时候别再把手冻伤了，以后记得按时吃饭。”\n\n" + GOOD_DIRECT_STORY[3000:]
        chk = studio.deterministic_studio_check(raw_sneaky, "现代故事", reference_texts=("另一篇", ex_quote_line * 3))
        self.assertTrue(any("重合度过高" in h for h in chk["hard_issues"]), chk)

        # P1-02: Trailing marker stripped leaves final story below floor -> MUST flag!
        borderline = "甲" * 2396 + "\n\nend."
        chk_exp = studio.deterministic_studio_check(borderline, "写一篇3000字的故事")
        self.assertTrue(any("2400～3600" in h for h in chk_exp["hard_issues"]), chk_exp)

        # P1-03: Explicit-length question must NOT get 7-9 sections / 7000-9200 instructions in Turn 2 or polish
        t2_short = studio.build_story_messages("不超过800字")[-1]["content"]
        self.assertNotIn("7–9 节", t2_short)
        self.assertNotIn("140–230 字", t2_short)
        pol_short = studio.build_polish_prompt("不超过800字", "短稿", [])
        self.assertNotIn("7–9 节", pol_short)
        self.assertNotIn("7000–9200", pol_short)

        # P1-10: Misplaced hard_defects inside scores OR missing top-level hard_defects MUST be rejected
        misplaced = json.dumps({
            "scores": {
                "feed_card_ctr": 9, "title_promise": 9, "logic_realism": 9,
                "soul_collect": 9, "freshness_voice": 9,
                "hard_defects": ["人物逻辑硬伤"],
            }
        }, ensure_ascii=False)
        self.assertIsNone(studio._parse_review(misplaced, GOOD_DIRECT_STORY, require_v8=True))
        missing_hd = json.dumps({
            "scores": {
                "feed_card_ctr": 9, "title_promise": 9, "logic_realism": 9,
                "soul_collect": 9, "freshness_voice": 9,
            }
        }, ensure_ascii=False)
        self.assertIsNone(studio._parse_review(missing_hd, GOOD_DIRECT_STORY, require_v8=True))

        # P1-04 & length policy separation (6,000-char Yanxuan floor restored per P1-B)
        self.assertEqual(resolve_studio_length_policy("现代故事")["floor"], 6000)
        third_person = GOOD_DIRECT_STORY.replace("我", "她")
        chk_3p = studio.deterministic_studio_check(
            third_person, "有没有能把你甜哭的故事?",
        )
        self.assertTrue(any("第一人称" in s for s in chk_3p["soft_issues"]))


if __name__ == "__main__":
    unittest.main()
