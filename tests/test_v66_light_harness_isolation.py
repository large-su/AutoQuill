# -*- coding: utf-8 -*-
"""v6.6 全链路回归：双路由绝对隔离、网页单页单会话轻量化、零自动删会话与零私有接口。"""

from contextlib import ExitStack
import unittest
from unittest.mock import Mock, patch

import config
from config import story as settings
from core import llm_route, originality, story_studio as studio
import llm_client
import story_generation
import story_scoring
import web_drivers
from web_drivers.base import WebLLMDriver
from web_drivers.browser_pool import (
    WebPromptNotConfirmed,
    WebRateLimited,
)
from web_drivers.deepseek import DeepSeekDriver
from web_drivers.doubao import DoubaoDriver
from workflows.workflow_batch import BatchGenerationMixin


def _build_diverse_clean_story():
    """构造无重复套话、无数字滥用、长度合规的多章节故事用于单测验证。"""
    opening = (
        "半夜醒来，我摸黑去抓老公的手机，却在床脚摸到一张写着陌生名字的旧船票。\n\n"
        "他背对着我翻了个身，沙哑地问：「怎么还不睡？」\n\n"
        "我把旧船票塞回被窝，强忍着笑意说：「没事，找拖鞋呢。」"
    )
    sections = []
    scenes = [
        ("院里的老槐树影正压在窗棂上", "我把灶台后的铜钥匙塞进棉袄夹层，听见隔壁厢房传来轻轻的算盘声。",
         "婆婆端着热茶推门进来，眼角余光直往我袖口瞟，我偏迎着她笑得坦荡。",
         "茶盖刚掀开，一股淡淡的艾草灰味漫了满屋，她却抢先问起我昨晚去了哪儿。",
         "我端起茶盏闻了闻，随口答说半夜风大去关偏门，顺手把茶泼进了门口的炭盆。"),
        ("天刚蒙蒙亮，街口的肉铺还没卸门板", "我拐进后巷找补鞋的老周，问他前些年老宅翻修时谁动过东墙。",
         "老周捏着锥子顿了顿，压低声音说那晚暴雨浇塌了半截砖垛，工头连夜搬走了樟木箱。",
         "我谢过他回头就撞见小叔子蹲在茶馆门口嗑瓜子，见了我脸色唰地变了。",
         "他支支吾吾说顺路买早点，可他手里拎着的却是城西旧货铺才包的油纸包。"),
        ("午后日头晒得青石板发烫", "族里几位长辈坐在正堂喝茶闲聊，句句都在试探老宅地契落在了谁手里。",
         "我没急着接话，只让人把院角那口旧酸菜缸抬了出来，当众掀开了压在最底下的油布。",
         "油布下面露出一截褪色的红缎帕子，堂屋里原本端着茶碗的几位瞬间静得鸦雀无声。",
         "婆婆慌忙伸手要抢，我轻巧退后半步，反问她这帕子上的并蒂莲怎么和祠堂牌位里的一模一样。"),
        ("暮色沉下来时，村口刮起了潮湿的穿堂风", "丈夫终于从镇上赶回来，一进门就急着打圆场说都是陈年误会。",
         "我把那块沾着松烟味的旧木牌放在灯下，请他当着满院街坊说说当年过继的真相。",
         "他额角渗出一层细汗，嘴里改口换了好几套说辞，连站在一旁的小叔子都听不下去了。",
         "小叔子突然跳出来反咬是他哥偷偷换了祖宅名册，兄弟俩当着众人互相撕开了老底。"),
        ("夜深人静，正堂的灯笼换成了素白纸罩", "我把清点好的嫁妆单子叠好放回木匣，亲手锁上了东厢房的门闩。",
         "婆婆缩在廊下不敢抬头，丈夫跪在青石台阶上求我念在往日情分留一线余地。",
         "我提着灯笼走出大门，回头只留了一句各走各的路，连头都没再回一下。",
         "巷口的早点摊飘来新蒸豆包的香气，我迎着微凉的晨风大步朝镇外走去，心里从未这样敞亮。"),
    ]
    for idx, (lead, p1, p2, p3, p4) in enumerate(scenes, start=1):
        # 每节拼出自然连贯、符合知乎盐选短拍呼吸的叙事段落
        body = "\n\n".join([
            f"{lead}。风沿着青瓦檐角溜进走廊。旧纸灯晃个不停。{p1}",
            f"檐下麻雀掠过院墙。我顺着动静看去。门缝外藏着一道压低的影子。{p2}",
            f"石桌上的冷茶映着天色。这出戏再唱下去。底牌就该拆穿了。{p3}",
            f"街坊原本以为只是拌嘴。听到这儿全停下了脚。一个个探头细听。{p4}",
            "我靠着廊柱看尽他们慌乱。心里反倒踏实下来。下一步该怎么落子早已有数。",
            "人群散了。老宅的湿寒也散了。剩下的只有他们算计落空后的漫长煎熬。",
        ])
        # 正文在 3000 到 6000 字之间，用于检查完整短稿不会被强制扩写。
        elaboration = (
            "老巷往里走，青苔爬满木门。街坊们三三两两挤在门槛边。都在议论刚才正堂里的变故。\n\n"
            "从前总以为忍让能换安生。可今晚亲眼看着他们为张旧契互咬。我才算明白退步只会喂大贪心。\n\n"
            "我把袖口叠得整整齐齐。当年刚进门时我也曾诚心照料一家冷暖。如今看透了反倒一身轻松。\n\n"
            "廊前风铃轻响。像替这桩拖了许久的旧账。敲下了干脆利落的句号。"
        )
        sections.append(f"{idx}\n\n{body}\n\n{elaboration}\n\n{p1}\n\n{p2}\n\n{p3}\n\n{p4}")
    return opening + "\n\n" + "\n\n".join(sections)


CLEAN_STORY = _build_diverse_clean_story()


class DualRouteAbsoluteIsolationTest(unittest.TestCase):
    def test_web_route_hard_blocks_all_llm_http_egress(self):
        with patch.object(config, "LLM_MODE", "web"), \
                patch("llm_client.requests.post", side_effect=AssertionError("网页路由绝不能发出 API HTTP 请求")):
            with self.assertRaises(llm_route.RouteIsolationError):
                llm_client.call_llm_non_streaming("hi", max_tokens=64, api_key="sk-live", base_url="https://api.example.com", model="m")
            with self.assertRaises(llm_route.RouteIsolationError):
                llm_client._call_llm_streaming("hi", max_tokens=64, api_key="sk-live", base_url="https://api.example.com", model="m")
            with self.assertRaises(llm_route.RouteIsolationError):
                llm_client.test_api_connection()

    def test_story_generation_blocks_web_route_before_reading_api_key(self):
        with patch.multiple(config, LLM_MODE="web", LLM_API_KEY=""):
            with self.assertRaises(llm_route.RouteIsolationError):
                story_generation.generate_story("题")
            with self.assertRaises(llm_route.RouteIsolationError):
                story_generation.generate_story_parallel("题", "答", 1, {})
            with self.assertRaises(llm_route.RouteIsolationError):
                story_generation.generate_story_clean("题", "答")

    def test_api_route_hard_blocks_all_web_driver_primitives(self):
        with patch.object(config, "LLM_MODE", "api"):
            with self.assertRaises(llm_route.RouteIsolationError):
                web_drivers.get_driver()
            with self.assertRaises(llm_route.RouteIsolationError):
                web_drivers.create_driver()
            with self.assertRaises(llm_route.RouteIsolationError):
                web_drivers.generate_isolated("prompt")

    def test_frozen_route_scope_ignores_global_mutation_and_rejects_opposite_nested_scope(self):
        with patch.object(config, "LLM_MODE", "web"):
            with llm_route.route_scope() as active:
                self.assertEqual(active, "web")
                config.LLM_MODE = "api"
                self.assertEqual(llm_route.current_route(), "web")
                with self.assertRaises(llm_route.RouteIsolationError):
                    llm_route.require_api_route("中途切模式仍须被冻结拦截")
                with self.assertRaises(llm_route.RouteIsolationError):
                    with llm_route.route_scope("api"):
                        pass
            self.assertEqual(llm_route.current_route(), "api")

    def test_api_mode_setup_status_never_probes_browser_and_reads_cached_flag(self):
        from webui import api_setup as setup_mod
        with patch.multiple(config, LLM_MODE="api", WEB_DRIVER_NAME="DeepSeek"), \
                patch("applications.zhihu_story.browser_adapter.EDGE_PATH", "C:/fake/msedge.exe"), \
                patch.object(setup_mod, "_web_llm_logged_in_cached",
                             side_effect=AssertionError("API 模式控制台初始化绝不探活网页模型")), \
                patch.object(setup_mod, "_llm_configured", return_value=True):
            with patch.dict(setup_mod._web_llm_cache, {}, clear=True):
                status = setup_mod.api_setup_status()
                self.assertFalse(status["web_llm_logged_in"])
                self.assertIsNone(status["web_llm_check_error"])
            with patch.dict(setup_mod._web_llm_cache, {"DeepSeek": {"ts": 1.0, "ok": True}}, clear=True):
                status_cached = setup_mod.api_setup_status()
                self.assertTrue(status_cached["web_llm_logged_in"])
                self.assertIsNone(status_cached["web_llm_check_error"])

    def test_api_mode_switch_rejected_while_task_running(self):
        from fastapi import HTTPException
        from webui import api_settings
        with patch.object(config, "LLM_MODE", "web"), \
                patch.object(api_settings.runner, "status",
                             return_value={"worker_alive": True, "state": "running"}):
            with self.assertRaises(HTTPException) as ctx:
                api_settings.api_set_mode(api_settings._ModeSpec(mode="api"))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_atomic_kb_config_blocks_all_partial_cross_provider_stitching(self):
        # Case 1: 主 Key + 异源 KB URL（缺 KB Key） -> 回退主配置
        with patch.multiple(
            config,
            LLM_API_KEY="sk-primary-secret",
            LLM_API_BASE_URL="https://api.openai.com/v1",
            LLM_API_MODEL="gpt-4o",
            LLM_API_EXTRA_BODY={"a": 1},
            KB_LLM_API_KEY="",
            KB_LLM_BASE_URL="https://api.deepseek.com",
            KB_LLM_MODEL="deepseek-chat",
            KB_LLM_EXTRA_BODY={},
        ):
            self.assertEqual(
                llm_client.resolve_kb_llm_config(),
                ("sk-primary-secret", "https://api.openai.com/v1", "gpt-4o", {"a": 1}),
            )

        # Case 2 (P0-01): KB 有独立 Key 但缺 KB URL -> 绝不把 KB Key 发给主服务商 URL
        with patch.multiple(
            config,
            LLM_API_KEY="sk-primary-secret",
            LLM_API_BASE_URL="https://api.openai.com/v1",
            LLM_API_MODEL="gpt-4o",
            LLM_API_EXTRA_BODY={"a": 1},
            KB_LLM_API_KEY="sk-kb-secret",
            KB_LLM_BASE_URL="",
            KB_LLM_MODEL="deepseek-chat",
            KB_LLM_EXTRA_BODY={"kb": True},
        ):
            self.assertEqual(
                llm_client.resolve_kb_llm_config(),
                ("sk-primary-secret", "https://api.openai.com/v1", "gpt-4o", {"a": 1}),
            )

        # Case 3 (P0-01): 主 URL 为空 + KB 设了独立 URL 但缺 Key -> 绝不把主 Key 拼到 KB URL
        with patch.multiple(
            config,
            LLM_API_KEY="sk-primary-secret",
            LLM_API_BASE_URL="",
            LLM_API_MODEL="gpt-4o",
            LLM_API_EXTRA_BODY={"a": 1},
            KB_LLM_API_KEY="",
            KB_LLM_BASE_URL="https://api.deepseek.com",
            KB_LLM_MODEL="deepseek-chat",
            KB_LLM_EXTRA_BODY={},
        ):
            self.assertEqual(
                llm_client.resolve_kb_llm_config(),
                ("sk-primary-secret", "", "gpt-4o", {"a": 1}),
            )

        # Case 4: 完整独立 KB 束 -> 原子使用 KB extra_body，不泄露主 extra_body
        from applications.zhihu_story import author_profiler
        with patch.multiple(
            config,
            LLM_MODE="api",
            LLM_API_KEY="sk-primary-secret",
            LLM_API_BASE_URL="https://api.openai.com/v1",
            LLM_API_MODEL="gpt-4o",
            LLM_API_EXTRA_BODY={"primary_only": True},
            KB_LLM_API_KEY="sk-kb-secret",
            KB_LLM_BASE_URL="https://api.deepseek.com/v1",
            KB_LLM_MODEL="deepseek-chat",
            KB_LLM_EXTRA_BODY={"kb_only": 1},
        ), patch("llm_client._call_llm_streaming", return_value=('{"style":"ok"}', 0.1, None)) as stream_call:
            author_profiler._call_profile_llm_api("prompt", 1024)
        self.assertEqual(stream_call.call_args.kwargs["api_key"], "sk-kb-secret")
        self.assertEqual(stream_call.call_args.kwargs["base_url"], "https://api.deepseek.com/v1")
        self.assertEqual(stream_call.call_args.kwargs["extra_body"], {"kb_only": 1})

    def test_reply_task_api_mode_unpacks_three_tuple_cleanly(self):
        from applications.zhihu_story import reply_task
        with patch.object(config, "LLM_MODE", "api"):
            with patch("llm_client.call_llm_non_streaming", return_value=("2", 1.23, None)):
                self.assertEqual(reply_task.ask_llm("pick"), "2")
            with patch("llm_client.call_llm_non_streaming", return_value=(None, 1.23, "HTTP 500")):
                out = reply_task.ask_llm("pick")
                self.assertEqual(out, "")
                self.assertEqual(reply_task.parse_pick(out, 5), 0)


class AntiBanWebPrimitivesTest(unittest.TestCase):
    def test_defaults_enforce_zero_auto_delete_zero_private_api_and_single_page(self):
        self.assertFalse(settings.WEB_AUTO_DELETE_SESSION)
        self.assertFalse(settings.WEB_PRIVATE_API_ENABLED)
        self.assertFalse(settings.WEB_ALLOW_AUTOMATIC_RESEND)
        self.assertEqual(settings.WEB_MAX_ACTIVE_PAGES, 1)
        self.assertEqual(settings.WEB_STORY_MAX_SENDS, 3)
        self.assertEqual(config.WEB_DRIVERS["DeepSeek"]["parallel_tabs"], 1)
        self.assertEqual(settings.WEB_TOPIC_SCREEN_MODE, "local")
        self.assertEqual(settings.WEB_BATCH_SCORE_MODE, "local")
        self.assertEqual(settings.WEB_ORIGINALITY_MODE, "local")

    def test_close_and_new_chat_never_auto_delete_sessions_by_default(self):
        class _DummyDriver(WebLLMDriver):
            def __init__(self):
                super().__init__({"url": "https://example.test"})
                self.delete_calls = 0
                self._fake_page = Mock()
                self._fake_page.is_closed.return_value = False

            def _page_instance(self):
                self._page = self._fake_page
                return self._page

            def open_session(self):
                self._page_instance()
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
                return "ok"

            def _delete_current_session_impl(self):
                self.delete_calls += 1
                return True

        drv = _DummyDriver()
        drv.generate("第一篇", reuse_session=False)
        drv.begin_new_story()
        drv.generate("第二篇", reuse_session=False)
        drv.close_session()
        self.assertEqual(drv.delete_calls, 0)

    def test_deepseek_and_doubao_never_call_private_delete_api_by_default(self):
        ds = DeepSeekDriver({"url": "https://chat.deepseek.com/"})
        ds._session_id = "sid-1234567890abcdef"
        with patch.object(ds, "_delete_session_via_api",
                          side_effect=AssertionError("默认禁止读取 token 调 DeepSeek 私有删除接口")), \
                patch.object(ds, "_delete_session_via_dom", return_value=True) as dom:
            self.assertTrue(ds._delete_current_session_impl())
        dom.assert_called_once()

        db = DoubaoDriver({"url": "https://www.doubao.com/chat/"})
        db._session_id = "1234567890"
        with patch.object(db, "_delete_session_via_api",
                          side_effect=AssertionError("默认禁止调豆包未公开删除接口")), \
                patch.object(db, "_delete_session_via_dom", return_value=True) as dom2:
            self.assertTrue(db._delete_current_session_impl())
        dom2.assert_called_once()

    def test_deepseek_and_doubao_send_never_double_submit_on_ambiguous_enter(self):
        # DeepSeek: Enter 异常且 WEB_ALLOW_AUTOMATIC_RESEND=False -> 抛 WebPromptNotConfirmed，不点发送按钮
        ds = DeepSeekDriver({"url": "https://chat.deepseek.com/"})
        page = Mock()
        page.keyboard.press.side_effect = RuntimeError("timeout after press")
        with patch.object(ds, "_raise_if_logged_out", return_value=page), \
                patch.object(ds, "_mark_reply_anchor"), \
                patch.object(ds, "_probe_selectors", side_effect=AssertionError("禁止二次点击发送按钮")):
            with self.assertRaises(WebPromptNotConfirmed):
                ds.send()

        # Doubao: Enter 后未确认且 WEB_ALLOW_AUTOMATIC_RESEND=False -> 抛 WebPromptNotConfirmed，不点发送按钮
        db = DoubaoDriver({"url": "https://www.doubao.com/chat/"})
        db_page = Mock()
        db_page.locator.side_effect = AssertionError("禁止二次点击豆包发送按钮")
        with patch.object(db, "_wait_send_ready"), \
                patch.object(db, "_msg_state", return_value={"user_count": 0, "input_len": 10}), \
                patch.object(db, "_page_instance", return_value=db_page), \
                patch.object(db, "_wait_sent", return_value=False):
            with self.assertRaises(WebPromptNotConfirmed):
                db.send()

    def test_rate_limit_and_unconfirmed_send_propagate_to_need_human_pause(self):
        from applications.zhihu_story import checkin_task, comment_fallback
        from automation import executor
        from web_drivers import account_status
        from webui.run_manager import TaskRunner, _RunSpec

        # 1. account_status.logged_in() 直接抛 WebRateLimited
        with patch.object(account_status, "check_account",
                          return_value={"status": "rate_limited", "message": "HTTP 429 限流"}):
            with self.assertRaises(WebRateLimited):
                account_status.logged_in("DeepSeek")

        # 2. comment_fallback.compose 与 checkin_task.run_interaction 透传 WebRateLimited
        def _rate_limited_ask(*_a, **_kw):
            raise WebRateLimited("请求过于频繁")

        with self.assertRaises(WebRateLimited):
            comment_fallback.compose(_rate_limited_ask, "题", "正文" * 20)

        with patch("applications.zhihu_story.reply_task.run_reply_job",
                   side_effect=WebRateLimited("限流")):
            with self.assertRaises(WebRateLimited):
                checkin_task.run_interaction(Mock(), "https://www.zhihu.com/question/1",
                                             ctx={"reader_check": True}, state={})

        # 3. TaskRunner 将 WebRateLimited / WebPromptNotConfirmed 映射为 guide（触发调度器 NeedHuman 暂停）
        for exc_cls, expected_guide in (
            (WebRateLimited, "web_rate_limited"),
            (WebPromptNotConfirmed, "web_prompt_unconfirmed"),
        ):
            runner = TaskRunner()
            with patch.object(config, "LLM_MODE", "web"), \
                    patch("web_drivers.reset_driver"), \
                    patch("web_drivers.web_llm_logged_in", return_value=True), \
                    patch("web_drivers.browser_pool.close_shared_browser"), \
                    patch.object(runner, "_dispatch", side_effect=exc_cls("触发保护")):
                runner._run_task(_RunSpec(mode="clean"))
            self.assertEqual(runner.state, "error")
            self.assertEqual(runner.guide_needed, expected_guide)

        # 4. automation/executor._reply_comment 与 _checkin 将 WebRateLimited 转为 NeedHuman
        fake_browser = Mock()
        fake_browser.is_logged_in.return_value = True
        with patch.object(config, "LLM_MODE", "web"), \
                patch.object(executor, "_browser_busy", return_value=[]), \
                patch("web_drivers.browser_pool.profile_in_use", return_value=False), \
                patch("web_drivers.browser_pool.get_browser", return_value=fake_browser), \
                patch("web_drivers.browser_pool.close_shared_browser"), \
                patch("web_drivers.reset_driver"), \
                patch.object(executor, "_sync_progress"), \
                patch("applications.zhihu_story.reply_task.run_reply_job",
                      side_effect=WebRateLimited("HTTP 429")):
            with self.assertRaises(executor.NeedHuman):
                executor._reply_comment({"type": "reply_comment", "params": {"count": 1}})

    def test_web_batch_forces_single_page_serial_execution(self):
        class _Batch(BatchGenerationMixin):
            def __init__(self):
                self.serial_called = 0
                self.retry_serial_called = 0

            def _batch_generate_web_serial(self, materials):
                self.serial_called += 1

            def _batch_generate_web_parallel(self, materials, drv_cfg):
                raise AssertionError("单页模式下绝不能启动多标签并行生成")

            def _batch_retry_web_serial(self, non_compliant, compliant):
                self.retry_serial_called += 1
                return 0

            def _batch_retry_web_parallel(self, non_compliant, compliant, drv_cfg):
                raise AssertionError("单页模式下绝不能启动多标签并行重试")

        b = _Batch()
        mats = [{"index": i, "title": f"题{i}", "answer": "答"} for i in range(1, 5)]
        with patch.object(config, "WEB_DRIVER_NAME", "DeepSeek"), \
                patch.dict(config.WEB_DRIVERS["DeepSeek"], {"parallel_tabs": 4}), \
                patch.object(settings, "WEB_MAX_ACTIVE_PAGES", 1):
            b._batch_generate_web(mats)
            b._batch_retry_web(mats, [])
        self.assertEqual(b.serial_called, 1)
        self.assertEqual(b.retry_serial_called, 1)


class LightweightWebWorkflowQualityTest(unittest.TestCase):
    def test_web_screening_scoring_and_originality_use_zero_web_llm_sends(self):
        candidates = [
            {"index": 1, "title": "求书单推荐几本小说", "answer": "书单" * 100, "opportunity_score": 90},
            {"index": 2, "title": "有没有让人后背发凉的民俗灵异故事？", "answer": "灵异故事" * 400, "opportunity_score": 78},
            {"index": 3, "title": "有没有反转拉满的悬疑故事？", "answer": "悬疑故事" * 400, "opportunity_score": 85},
        ]
        stories = [
            {"index": 1, "title": "题1", "story": CLEAN_STORY, "answer": "不同参考" * 100},
            {"index": 2, "title": "题2", "story": "作为第七号陪审员，十一张纸条和十一双眼睛盯着我。" + CLEAN_STORY, "answer": "不同参考" * 100},
        ]
        with patch.object(config, "LLM_MODE", "web"), \
                patch("story_scoring._web_llm_generate", side_effect=AssertionError("网页轻量化默认零额外网页调用")), \
                patch("llm_client.requests.post", side_effect=AssertionError("网页模式零 API")):
            picked = story_scoring.screen_question_pool(candidates, keep_best_only=True)
            self.assertEqual(len(picked), 1)
            self.assertEqual(picked[0]["index"], 3)

            ranked = story_scoring.score_stories(stories)
            self.assertEqual(ranked[0]["index"], 1)
            self.assertGreater(ranked[0]["score"], ranked[1]["score"])

            audit = originality.audit_originality("题", CLEAN_STORY, "完全无关的参考故事。" * 200, enable_llm=True)
            self.assertTrue(audit["passed"])
            self.assertIsNone(audit["llm_detail"])

    def test_sliding_window_local_originality_catches_copy_at_char_3200_in_11k_story(self):
        # 11,000+ 字长篇中，把 260 字照搬片段精确塞在 3200~3460 区间（既不在前 3000 字，也不在 5500 正中）
        copied_mid = (
            "那晚祠堂北侧的雕花窗突然自己支开了一道缝，青石香炉里早已熄灭的柏木灰无风扬起，"
            "我攥紧袖口里祖母留下的旧铜锁往门槛后退了半步，借着月光看见供桌下摆着一双沾满新泥的绣花鞋，"
            "鞋尖正不偏不倚朝向我脚下，屋梁上紧接着传出一声极轻却清晰无比的笑声，像有人贴在耳畔低语一般，"
            "连院墙外那条平日最爱吠叫的黄狗也死死缩回柴垛不敢发出一丝声响。"
        ) * 2
        self.assertGreaterEqual(len(copied_mid), 260)
        new_prefix = "".join(f"新稿前置段落甲{i:04d}青瓦巷口灯火微明。" for i in range(200))[:3200]
        ref_prefix = "".join(f"参考前半篇章乙{i:04d}山间薄雾缓缓散开。" for i in range(200))[:3200]
        new_tail = "".join(f"新稿后段推进丙{i:04d}茶铺炉烟袅袅升起。" for i in range(480))[:7600]
        ref_tail = "".join(f"参考尾声章节丁{i:04d}渡口乌篷船靠了岸。" for i in range(480))[:7600]
        new_story = new_prefix + copied_mid + new_tail
        ref_story = ref_prefix + copied_mid + ref_tail
        self.assertGreater(len(new_story), 11000)

        sig = originality.local_signals(new_story, ref_story)
        self.assertGreaterEqual(sig["lcs_len"], 250)

    def test_local_checks_catch_broad_cliche_doc_opener_and_ignore_snappy_dialogue(self):
        cliche_direct = (
            "我把声明书拍在桌上，他眼皮都没抬地说字是你亲手签的。\n\n"
            + CLEAN_STORY
        )
        res_cliche = studio.deterministic_studio_check(cliche_direct, "有没有好看的反转故事？")
        self.assertTrue(any("拍在桌上" in s for s in res_cliche["soft_issues"]), res_cliche["soft_issues"])

        # 纯机械碎句水文必须命中
        pure_choppy = "\n\n".join(f"{i}\n\n" + "\n\n".join(["我没说话。"] * 60) for i in range(1, 6))
        res_pure = studio.deterministic_studio_check(pure_choppy, "题")
        self.assertTrue(any("机械碎句" in s for s in res_pure["soft_issues"]), res_pure["soft_issues"])

        # 高密度短对话交锋不应被误杀为碎句水文
        snappy_dialogue = (
            CLEAN_STORY + "\n\n"
            + "\n\n".join(["「你敢？」", "「我早就干了。」"] * 45)
        )
        res_dialogue = studio.deterministic_studio_check(snappy_dialogue, "题")
        self.assertFalse(any("机械碎句" in s for s in res_dialogue["soft_issues"]), res_dialogue["soft_issues"])

    def test_web_studio_clean_draft_finishes_in_single_send(self):
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(config, LLM_MODE="web", LLM_API_KEY="sk-unused"))
            enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                                 RECENT_NAMES_AVOID_ENABLE=False, STORY_QUALITY_GATE_ENABLE=True,
                                 WEB_STORY_MAX_SENDS=2, STORY_STUDIO_MAX_WEB_SENDS=2,
                                 STORY_STUDIO_MAX_POLISH_ROUNDS=1))
            enter(patch("llm_client.requests.post", side_effect=AssertionError("零 API")))
            web_mock = enter(patch("web_drivers.get_driver"))
            writer = web_mock.return_value
            writer.provider_name = "DeepSeek"
            writer.observed_model_selection = {"model": "DeepSeek"}
            writer.generate.return_value = CLEAN_STORY
            iso = enter(patch("web_drivers.generate_isolated", side_effect=AssertionError("零并发复核页")))
            result = studio.run_story_studio("有没有高反转的现实心理悬疑故事？")

        from core.story_length import body_chars
        self.assertTrue(3000 <= body_chars(CLEAN_STORY, skip_all_headings=True) < 6000)
        self.assertTrue(result["ok"], result["failure_reason"])
        self.assertEqual(result["disposition"], "PASS")
        self.assertEqual(result["studio_meta"]["web_sends"], 1)
        self.assertFalse(result["studio_meta"]["polished"])
        self.assertEqual(result["studio_meta"]["execution_mode"], "web_direct")
        writer.generate.assert_called_once()
        self.assertNotIn("定向修订", writer.generate.call_args.args[0])
        iso.assert_not_called()

    def test_web_studio_turn2_falls_back_to_standalone_polish_when_session_broken(self):
        draft_with_issue = "作为第七号陪审员，十一张纸条和十一双眼睛盯着我。\n\n" + CLEAN_STORY
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.multiple(config, LLM_MODE="web", LLM_API_KEY="sk-unused"))
            enter(patch.multiple(settings, STORY_DIVERSITY_LEDGER_ENABLE=False,
                                 RECENT_NAMES_AVOID_ENABLE=False, STORY_QUALITY_GATE_ENABLE=True,
                                 WEB_STORY_MAX_SENDS=2, STORY_STUDIO_MAX_WEB_SENDS=2,
                                 STORY_STUDIO_MAX_POLISH_ROUNDS=1))
            web_mock = enter(patch("web_drivers.get_driver"))
            writer = web_mock.return_value
            writer.provider_name = "DeepSeek"
            writer.observed_model_selection = {"model": "DeepSeek"}
            writer._can_reuse_session.return_value = False
            writer.generate.side_effect = [draft_with_issue, CLEAN_STORY]
            result = studio.run_story_studio("有没有让人后背发凉的民俗灵异故事？")

        self.assertTrue(result["ok"], result["failure_reason"])
        self.assertTrue(result["studio_meta"]["polished"])
        self.assertEqual(writer.generate.call_count, 2)
        second_prompt = writer.generate.call_args_list[1].args[0]
        # 会话不可复用时，绝不能发送“刚才这篇”，必须携带完整原稿做独立局部修订
        self.assertIn("【待修原稿】", second_prompt)
        self.assertNotIn("刚才这篇回答", second_prompt)


if __name__ == "__main__":
    unittest.main()
