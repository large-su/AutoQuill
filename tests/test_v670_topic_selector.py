# -*- coding: utf-8 -*-
"""AutoQuill v6.7.0 第一性原理选题决策层（recall -> verify -> select）专项回归测试。

覆盖：
  1. 历史真实爆款（恐怖 577 赞 / 感情止损 188 赞 / 求推荐双男主 485 赞）不再被标题规则误杀或降权；
  2. recall() 仅执行 3 条硬排除（已答/台账/不可答、have_answer、显式短微题）并按 qid 合并多源；
  3. allocate_verify_batch() 默认 3 实时 + 2 探索（author_pool 与 recommend_dom 交替，不足互补）；
  4. 雷达时间窗口一致性（hour 新增回答按 ×14 归一化，缺失日增赞返回 None 不拿累计赞充数）；
  5. verify_question_answers() 多回答实证（首答书单但第 2 答高赞故事仍通过并取第 2 答；全书单淘汰；
     年龄感知赞门槛取代随重试降标）；
  6. select_best_verified() 统一公式 S = daily_pv / sqrt(1 + daily_new_answers)、未知竞争不按 0 算、
     本地字符 3-gram 相似度去重（含本批 batch_texts）、透明探索配额（TOPIC_EXPLORE_EVERY_N）；
  7. 作者反向召回池（自举采集 + 6h 磁盘缓存 + 临时页隔离关闭）；
  8. 决策遥测落盘（topic_decisions.jsonl 记录通过与淘汰候选及原因）与全自动 0 Web LLM / 0 API 调用。
"""

import datetime
import json
import math
import pathlib
import tempfile
import unittest
from unittest import mock

import config
from applications.zhihu_story import browser_utils
from core import topic_ledger, topic_radar, topic_selector
from workflows.zhihu import ZhihuWorkflow


def _story_text(seed="那晚她攥紧手里的钥匙"):
    para = (
        f"{seed}，转身盯着门口站着的人。我抬手扣住门锁，低声问他："
        "「你刚才说的文件，到底放在哪儿了？」他皱眉沉默片刻，忽然笑了一声，"
        "把袖口拉下去，转身朝楼道深处走去。我快步追出去一把拽住他的衣领。"
    )
    return "\n\n".join(f"{para}第{i}幕的冲突紧跟着压下来。" for i in range(1, 16))


def _booklist_text():
    lines = [f"{i}. 《推荐好书第{i}本》强推必看，熬夜看完！" for i in range(1, 35)]
    return "\n".join(lines) + "\n" + ("超好看书单整理汇总。" * 60)


class FirstPrinciplesMetricsTest(unittest.TestCase):
    def test_parse_publish_age_days_handles_zhihu_formats(self):
        ref = datetime.datetime(2026, 12, 25, 12, 0, 0)
        self.assertEqual(topic_selector.parse_publish_age_days("刚刚", now=ref), 0.0)
        self.assertEqual(topic_selector.parse_publish_age_days("昨天 10:00", now=ref), 1.0)
        self.assertEqual(topic_selector.parse_publish_age_days("前天", now=ref), 2.0)
        self.assertEqual(topic_selector.parse_publish_age_days("5 天前", now=ref), 5.0)
        self.assertAlmostEqual(
            topic_selector.parse_publish_age_days("发布于 2026-12-20 12:00", now=ref),
            5.0, places=1,
        )
        # 「编辑于」不能证明首次发布时间，必须保守返回 None（不给老文低赞豁免）
        self.assertIsNone(
            topic_selector.parse_publish_age_days("编辑于 2026-12-22 12:00", now=ref)
        )
        # 未来日期返回 None 而非 0；带时区 now 不抛 TypeError
        self.assertIsNone(
            topic_selector.parse_publish_age_days("发布于 2027-05-01", now=ref)
        )
        tz_now = datetime.datetime(2026, 12, 25, 12, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        self.assertAlmostEqual(
            topic_selector.parse_publish_age_days("发布于 2026-12-20 12:00", now=tz_now),
            5.0, places=1,
        )
        self.assertIsNone(topic_selector.parse_publish_age_days("", now=ref))
        self.assertIsNone(topic_selector.parse_publish_age_days("未知时间", now=ref))

    def test_age_aware_min_likes_replaces_retry_decay(self):
        self.assertEqual(topic_selector.age_aware_min_likes(200, 3.0), 40)
        self.assertEqual(topic_selector.age_aware_min_likes(200, 15.0), 100)
        self.assertEqual(topic_selector.age_aware_min_likes(200, 90.0), 200)
        self.assertEqual(topic_selector.age_aware_min_likes(200, None), 200)
        # 用户手动把门槛调低到 15 时，绝不反向抬高
        self.assertEqual(topic_selector.age_aware_min_likes(15, 3.0), 15)

    def test_opportunity_s_formula_and_missing_competition_not_zero(self):
        # 基准公式：S = daily_pv / sqrt(1 + daily_new_answers)
        self.assertEqual(topic_selector.compute_opportunity_s(18000, 3), 9000.0)
        self.assertEqual(topic_selector.compute_opportunity_s(30000, 24), 6000.0)
        self.assertEqual(topic_selector.compute_opportunity_s(12000, 3), 6000.0)
        self.assertIsNone(topic_selector.compute_opportunity_s(None, 0))
        self.assertIsNone(topic_selector.compute_opportunity_s(0, 0))
        # 缺失竞争值绝不当 0 竞争（默认保守填补 4.0）
        s_zero = topic_selector.compute_opportunity_s(10000, 0)
        s_missing = topic_selector.compute_opportunity_s(10000, None, fallback_new_answers=4.0)
        self.assertGreater(s_zero, s_missing)
        self.assertAlmostEqual(s_missing, 10000.0 / math.sqrt(5.0), places=2)

    def test_radar_window_consistency_hour_answers_and_upvotes(self):
        hour_rec = topic_radar.merge_radar_observations([{
            "qid": "101", "pool": "hot", "period": "hour", "title": "小时热题",
            "new_pv": 1000, "new_answer_num": 2, "upvote_num": 99999,
        }])[0]
        # 小时新增回答按与小时 PV 同口径 ×14 缩放，不把 1 小时回答当 24 小时
        self.assertEqual(topic_radar._daily_new_answers(hour_rec), 28.0)
        # 缺失新增赞时返回 None，绝不拿累计 99999 充当日增赞
        self.assertIsNone(topic_radar._daily_upvotes(hour_rec))


class MultiSourceRecallAndAllocationTest(unittest.TestCase):
    def test_proven_historical_hits_are_never_blocked_or_downweighted_by_title(self):
        # v6.6.9 曾误杀/降权的真实高赞历史爆款，在 v6.7.0 召回阶段全部公平放行
        radar_hits = [
            {"qid": "1", "href": "https://www.zhihu.com/question/1",
             "title": "你认为最可怕或最恐怖的事是什么？", "daily_pv": 18000, "daily_new_answers": 3},
            {"qid": "2", "href": "https://www.zhihu.com/question/2",
             "title": "在感情里，及时止损的女生有多绝？", "daily_pv": 15000, "daily_new_answers": 2},
            {"qid": "3", "href": "https://www.zhihu.com/question/3",
             "title": "求推荐双男主的文！?", "daily_pv": 20000, "daily_new_answers": 3},
            {"qid": "4", "href": "https://www.zhihu.com/question/4",
             "title": "用一句话写一个恐怖故事", "daily_pv": 99999, "daily_new_answers": 0},
        ]
        with mock.patch("core.topic_radar.fetch_radar_candidates", return_value=radar_hits), \
                mock.patch("core.topic_ledger.is_published", return_value=False):
            recalled = topic_selector.recall_candidates(
                browser=None, radar_enabled=True,
                include_recommend_dom=False, include_author_pool=False,
                micro_skip=True,
            )
        qids = [q["qid"] for q in recalled["live"]]
        self.assertEqual(qids, ["3", "1", "2"])  # 按真实 S 降序，无降权、无误杀
        self.assertNotIn("4", qids)              # 仅显式短微题被排除

    def test_merges_duplicate_qids_and_allocates_3_radar_plus_2_explore(self):
        radar_items = [
            {"qid": str(i), "href": f"https://www.zhihu.com/question/{i}",
             "title": f"热题{i}", "daily_pv": 20000 - i * 1000, "daily_new_answers": 3}
            for i in range(1, 6)
        ]
        dom_items = [
            # qid=1 与雷达重合，必须合并保留雷达实时 PV 而不重复
            {"href": "https://www.zhihu.com/question/1", "title": "热题1", "followers": 500, "answers": 10},
            {"href": "https://www.zhihu.com/question/20", "title": "推荐探索A", "followers": 800, "answers": 20, "is_hot": True},
            {"href": "https://www.zhihu.com/question/21", "title": "推荐探索B", "followers": 400, "answers": 10},
        ]
        author_items = [
            {"qid": "30", "href": "https://www.zhihu.com/question/30",
             "title": "作者池探索A", "source": "author_pool", "author_likes": 4200},
            {"qid": "31", "href": "https://www.zhihu.com/question/31",
             "title": "作者池探索B", "source": "author_pool", "author_likes": 1800},
        ]
        with mock.patch("core.topic_radar.fetch_radar_candidates", return_value=radar_items), \
                mock.patch("core.topic_selector.fetch_author_pool_candidates", return_value=author_items), \
                mock.patch("core.topic_ledger.is_published", return_value=False):
            recalled = topic_selector.recall_candidates(
                browser=None,
                radar_enabled=True,
                include_recommend_dom=True,
                include_author_pool=True,
                scan_recommend_fn=lambda _b, _u: (dom_items, dom_items[:1], dom_items[1:]),
            )
        self.assertEqual(len(recalled["live"]), 5)
        self.assertEqual(len(recalled["explore"]), 4)
        self.assertEqual(recalled["live"][0]["recall_sources"], ["radar", "recommend_dom"])

        batch = topic_selector.allocate_verify_batch(recalled, count=5, radar_slots=3, explore_slots=2)
        self.assertEqual(len(batch), 5)
        self.assertEqual([q["qid"] for q in batch[:3]], ["1", "2", "3"])
        # 探索位交替取 author_pool 与 recommend_dom
        self.assertEqual([q["source"] for q in batch[3:]], ["author_pool", "recommend_dom"])


class MultiAnswerVerifyAndSelectTest(unittest.TestCase):
    def test_verify_picks_second_visible_story_when_first_is_booklist(self):
        ref_now = datetime.datetime(2026, 12, 25, 12, 0, 0)
        raw_answers = [
            {"answer": _booklist_text(), "footer": {"likes": 5000, "publish_time": "2026-12-01"}},
            {"answer": _story_text("林栀把婚书折成方块"),
             "footer": {"likes": 1200, "publish_time": "2026-12-18",
                        "author_url": "https://www.zhihu.com/people/story-master/answers"}},
        ]
        ver = topic_selector.verify_question_answers(
            {"title": "求推荐双男主的文！?"},
            raw_answers,
            min_answer_length=500,
            min_ref_chars=800,
            min_likes=200,
            likes_gate_enabled=True,
            story_filter_enabled=True,
            now=ref_now,
        )
        self.assertTrue(ver["verified"])
        self.assertIn("林栀把婚书折成方块", ver["answer"])
        self.assertEqual(ver["verification"]["verified_story_count"], 1)
        self.assertTrue(ver["verification"]["has_recent_story"])
        self.assertEqual(ver["verification"]["author_url"],
                         "https://www.zhihu.com/people/story-master/answers")

    def test_verify_rejects_pure_booklist_and_applies_age_aware_likes(self):
        ref_now = datetime.datetime(2026, 12, 25, 12, 0, 0)
        # 全书单 → 实证淘汰
        res_book = topic_selector.verify_question_answers(
            {"title": "有没有好看的小说？"},
            [{"answer": _booklist_text(), "footer": {"likes": 8000, "publish_time": "2026-12-20"}}],
            min_answer_length=500, min_ref_chars=800, min_likes=200,
            story_filter_enabled=True, now=ref_now,
        )
        self.assertFalse(res_book["verified"])
        self.assertIn("not_story", res_book["reject_reason"])

        # 3 天前新故事 60 赞通过（近 7 天门槛 40），而 2 年前旧故事 60 赞不过（成熟门槛 200）
        fresh_ok = topic_selector.verify_question_answers(
            {"title": "新题"},
            [{"answer": _story_text(), "footer": {"likes": 60, "publish_time": "2026-12-22"}}],
            min_answer_length=500, min_ref_chars=800, min_likes=200,
            story_filter_enabled=True, now=ref_now,
        )
        old_fail = topic_selector.verify_question_answers(
            {"title": "老题"},
            [{"answer": _story_text(), "footer": {"likes": 60, "publish_time": "2024-06-01"}}],
            min_answer_length=500, min_ref_chars=800, min_likes=200,
            story_filter_enabled=True, now=ref_now,
        )
        self.assertTrue(fresh_ok["verified"])
        self.assertFalse(old_fail["verified"])
        self.assertIn("low_likes", old_fail["reject_reason"])

    def test_select_uses_opportunity_s_ngram_dedup_and_explore_quota(self):
        # 1) 纯按 S 排序：古代题 S=9000 > 恐怖题 S=6000，无题材硬加权
        items = [
            {"q": {"qid": "1", "title": "最恐怖的事是什么？", "daily_pv": 12000, "daily_new_answers": 3, "source": "radar"},
             "title": "最恐怖的事是什么？", "answer": _story_text("午夜楼梯间"),
             "footer": {"likes": 500}, "verification": {"best_answer_likes": 500, "best_answer_age_days": 10}},
            {"q": {"qid": "2", "title": "古代聪明女子如何把烂牌打好？", "daily_pv": 18000, "daily_new_answers": 3, "source": "radar"},
             "title": "古代聪明女子如何把烂牌打好？", "answer": _story_text("侯府账房灯火通明"),
             "footer": {"likes": 400}, "verification": {"best_answer_likes": 400, "best_answer_age_days": 10}},
        ]
        winner, summary = topic_selector.select_best_verified(items, recent_texts=[], decision_history=[])
        self.assertEqual(winner["q"]["qid"], "2")
        self.assertEqual(summary["decision_mode"], "exploit_radar")
        self.assertEqual(summary["selected_opportunity_s"], 9000.0)

        # 2) 机会相近（top 20% 内）时优先选与近期/本批重复度更低的一题
        close_items = [
            {"q": {"qid": "10", "title": "老公出轨后你做过最清醒的反击是什么？", "daily_pv": 10000, "daily_new_answers": 3, "source": "radar"},
             "title": "老公出轨后你做过最清醒的反击是什么？", "answer": _story_text("离婚协议压在桌上"),
             "footer": {"likes": 500}, "verification": {"best_answer_likes": 500, "best_answer_age_days": 5}},
            {"q": {"qid": "11", "title": "你遇到过最离奇的民间老宅规矩是什么？", "daily_pv": 9200, "daily_new_answers": 3, "source": "radar"},
             "title": "你遇到过最离奇的民间老宅规矩是什么？", "answer": _story_text("山村祠堂石阶"),
             "footer": {"likes": 500}, "verification": {"best_answer_likes": 500, "best_answer_age_days": 5}},
        ]
        winner2, _ = topic_selector.select_best_verified(
            close_items,
            batch_texts=["老公出轨后你做过最清醒的反击是什么？ " + _story_text("离婚协议压在桌上")[:200]],
        )
        self.assertEqual(winner2["q"]["qid"], "11")

        # 3) 连续 2 次 exploit_radar 后，第 3 次（explore_every_n=3）触发透明探索配额
        mixed = [
            items[1],
            {"q": {"qid": "99", "title": "在感情里及时止损的女生有多绝？", "daily_pv": None, "source": "author_pool"},
             "title": "在感情里及时止损的女生有多绝？", "answer": _story_text("机票订在次日清晨"),
             "footer": {"likes": 1500}, "verification": {"best_answer_likes": 1500, "best_answer_age_days": 7, "verified_story_count": 2}},
        ]
        winner3, summary3 = topic_selector.select_best_verified(
            mixed,
            decision_history=["exploit_radar", "exploit_radar"],
            explore_every_n=3,
        )
        self.assertEqual(winner3["q"]["qid"], "99")
        self.assertEqual(summary3["decision_mode"], "explore_source")


class AuthorPoolAndEndToEndWorkflowTest(unittest.TestCase):
    def test_author_reverse_recall_bootstraps_caches_and_closes_temp_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            authors_fp = pathlib.Path(tmp) / "story_authors.json"
            cache_fp = pathlib.Path(tmp) / "author_topic_cache.json"
            temp_page = mock.Mock()
            main_page = mock.Mock()
            browser = mock.Mock()
            browser.page = main_page
            browser.context.new_page.return_value = temp_page
            browser.get_author_answer_links.return_value = [
                {"title": "在感情里及时止损的女生有多绝？",
                 "href": "https://www.zhihu.com/question/888001/answer/12345",
                 "likes": 2600, "comments": 90},
            ]
            with mock.patch.object(topic_selector, "_authors_path", lambda: authors_fp), \
                    mock.patch.object(topic_selector, "_author_cache_path", lambda: cache_fp), \
                    mock.patch("config.story.TOPIC_AUTHOR_RECALL_ENABLE", True):
                ok = topic_selector.record_verified_story_author(
                    "https://www.zhihu.com/people/top-writer", "爆款作者", likes=1200)
                self.assertTrue(ok)
                cands = topic_selector.fetch_author_pool_candidates(browser)
                self.assertEqual(len(cands), 1)
                self.assertEqual(cands[0]["qid"], "888001")
                self.assertEqual(cands[0]["source"], "author_pool")
                temp_page.close.assert_called_once()
                browser.switch_page.assert_called_with(main_page)
                # 第二次命中 6 小时缓存，不再打开浏览器页面
                browser.context.new_page.reset_mock()
                cands_cached = topic_selector.fetch_author_pool_candidates(browser)
                self.assertEqual(len(cands_cached), 1)
                browser.context.new_page.assert_not_called()

    def test_end_to_end_auto_parallel_uses_zero_llm_sends_and_logs_telemetry(self):
        wf = ZhihuWorkflow()
        with tempfile.TemporaryDirectory() as tmp:
            decisions_fp = pathlib.Path(tmp) / "topic_decisions.jsonl"
            authors_fp = pathlib.Path(tmp) / "story_authors.json"
            ledger_fp = pathlib.Path(tmp) / "published_topics.jsonl"
            cands = [
                {"qid": "501", "href": "https://www.zhihu.com/question/501",
                 "title": "纯书单陷阱题", "daily_pv": 30000, "daily_new_answers": 1, "source": "radar"},
                {"qid": "502", "href": "https://www.zhihu.com/question/502",
                 "title": "你认为最可怕或最恐怖的事是什么？", "daily_pv": 18000, "daily_new_answers": 3, "source": "radar"},
            ]
            extracted = [
                {"q": cands[0], "can_answer": True, "title": cands[0]["title"],
                 "topics": ["小说"],
                 "answers": [{"answer": _booklist_text(), "footer": {"likes": 9000, "publish_time": "2026-12-20"}}]},
                {"q": cands[1], "can_answer": True, "title": cands[1]["title"],
                 "topics": ["恐怖故事"],
                 "answers": [{"answer": _story_text("窗外雨点敲在铁皮上"),
                              "footer": {"likes": 650, "publish_time": "2026-12-22",
                                         "author_url": "https://www.zhihu.com/people/horror-pro/answers"}}]},
            ]
            with mock.patch.object(config, "LLM_MODE", "web"), \
                    mock.patch.object(topic_selector, "_decisions_path", lambda: decisions_fp), \
                    mock.patch.object(topic_selector, "_authors_path", lambda: authors_fp), \
                    mock.patch.object(topic_ledger, "_ledger_path", lambda: ledger_fp), \
                    mock.patch.object(wf, "_select_batch", return_value=cands), \
                    mock.patch.object(wf, "_extract_batch_parallel", return_value=extracted), \
                    mock.patch("story_scoring._web_llm_generate", side_effect=AssertionError("零 Web LLM 发送")), \
                    mock.patch("llm_client.requests.post", side_effect=AssertionError("零 API 调用")):
                out = wf._extract_auto_parallel(mock.Mock(), set())
            title, answer, footer, url, rejects = out
            self.assertEqual(title, "你认为最可怕或最恐怖的事是什么？")
            self.assertEqual(url, "https://www.zhihu.com/question/502")
            self.assertGreaterEqual(rejects, 1)
            self.assertEqual(wf.last_topic_meta["q_decision_mode"], "exploit_radar")
            self.assertEqual(wf.last_topic_meta["q_opportunity_s"], 9000.0)
            # 遥测日志同时记录胜出者与被淘汰的书单题原因
            rows = [json.loads(ln) for ln in decisions_fp.read_text("utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["selected_qid"], "502")
            rejected_row = [c for c in rows[0]["candidates"] if c["qid"] == "501"][0]
            self.assertFalse(rejected_row["verified"])
            self.assertIn("not_story", rejected_row["reject_reason"])
            # 顺手自举采集了高赞故事作者
            saved_authors = json.loads(authors_fp.read_text("utf-8"))["authors"]
            self.assertEqual(saved_authors[0]["url"], "https://www.zhihu.com/people/horror-pro/answers")

    def test_visible_answers_js_syntax_and_selectors(self):
        js = browser_utils._VISIBLE_ANSWERS_JS
        self.assertEqual(js.count("{"), js.count("}"))
        self.assertEqual(js.count("("), js.count(")"))
        self.assertIn("QuestionAnswer-content", js)
        self.assertIn("RichContent-collapsedText", js)
        self.assertIn("ContentItem-time", js)
        self.assertIn("author_url", js)
        self.assertLess(js.find("preTimes"), js.find("RichContent-collapsedText"))


class CodexAuditRegressionTest(unittest.TestCase):
    """针对 Codex Pro 独立审计发现的 8 项 P1 缺陷及边界反例的专项回归测试。"""

    def test_p1_01_rejects_real_repo_docs_tutorials_and_reviews_as_non_story(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        for rel in ("CONTRIBUTING.md", "docs/DEVELOPER.md", "docs/RELEASE-GUIDE.md"):
            fp = root / rel
            if fp.is_file():
                sample = fp.read_text(encoding="utf-8")[:2600]
                ok, reason = topic_radar.is_narrative_story_reference(sample, min_chars=800)
                self.assertFalse(ok, f"{rel} 不应通过叙事故事实证（返回 {reason}）")

        tutorial = "\n\n".join([
            "步骤1：首先打开软件设置面板，检查本地配置参数与环境依赖，确认版本号正确后再运行命令。",
            "步骤2：其次修改配置文件中的接口路径与目录权限，执行测试脚本校验输出日志是否符合预期。",
            "步骤3：接下来打开浏览器进入管理后台，检查登录模块与缓存参数，如果看到报错请重新安装依赖。",
            "步骤4：最后运行发布校验工具核对提交分支和打包文件，总结来说这套配置流程兼顾了兼容性与稳定性。",
        ] * 8)
        ok_tut, reason_tut = topic_radar.is_narrative_story_reference(tutorial, min_chars=800)
        self.assertFalse(ok_tut, f"软件教程不应通过叙事故事实证（{reason_tut}）")

        review = "\n\n".join([
            "这款旗舰手机实测一周后，我认为它的性价比和续航表现都有明显优点，但屏幕调光存在一定缺点。",
            "首先从配置参数看，处理器跑分和散热模块表现稳定，日常打开多个应用也不会卡顿。",
            "其次从拍照评测看，夜景算法相比上一代有所进步，不过长焦细节和色彩还原仍有提升空间。",
            "综上，如果你看重系统兼容性与快充体验，建议结合自己的预算清单再做选购决定。",
        ] * 8)
        ok_rev, reason_rev = topic_radar.is_narrative_story_reference(review, min_chars=800)
        self.assertFalse(ok_rev, f"数码测评不应通过叙事故事实证（{reason_rev}）")

        # 真正的叙事故事（含对话驱动与独白叙事型）仍稳定通过
        ok_story, reason_story = topic_radar.is_narrative_story_reference(_story_text(), min_chars=800)
        self.assertTrue(ok_story, reason_story)

    def test_p1_02_opportunity_s_is_invariant_when_unrelated_candidate_rejected(self):
        # 召回阶段：A(10000, None), B(6000, 0), C(2000, 8) → 召回池中位数 4.0，B(6000) > A(4472.14)
        radar_items = [
            {"qid": "1", "href": "https://www.zhihu.com/question/1", "title": "题A",
             "daily_pv": 10000, "daily_new_answers": None},
            {"qid": "2", "href": "https://www.zhihu.com/question/2", "title": "题B",
             "daily_pv": 6000, "daily_new_answers": 0},
            {"qid": "3", "href": "https://www.zhihu.com/question/3", "title": "题C",
             "daily_pv": 2000, "daily_new_answers": 8},
        ]
        with mock.patch("core.topic_radar.fetch_radar_candidates", return_value=radar_items), \
                mock.patch("core.topic_ledger.is_published", return_value=False):
            recalled = topic_selector.recall_candidates(
                browser=None, radar_enabled=True,
                include_recommend_dom=False, include_author_pool=False,
            )
        by_qid = {q["qid"]: q for q in recalled["live"]}
        self.assertGreater(by_qid["2"]["opportunity_s"], by_qid["1"]["opportunity_s"])

        # 终选阶段 C 被淘汰，仅剩 A 和 B：A 绝不能因中位数重算成 0 而反超 B
        verified = [
            {"q": by_qid["1"], "title": "题A", "answer": _story_text("甲"),
             "footer": {"likes": 500}, "verification": {"best_answer_likes": 500}},
            {"q": by_qid["2"], "title": "题B", "answer": _story_text("乙"),
             "footer": {"likes": 500}, "verification": {"best_answer_likes": 500}},
        ]
        winner, _ = topic_selector.select_best_verified(verified, recent_texts=[])
        self.assertEqual(winner["q"]["qid"], "2")

    def test_p1_03_paired_window_never_masks_explicit_zero_day_pv_with_week_pv(self):
        rec = topic_radar.merge_radar_observations([
            {"qid": "301", "pool": "hot", "period": "day", "title": "今日零流量旧题",
             "new_pv": 0, "new_answer_num": 0},
            {"qid": "301", "pool": "hot", "period": "week", "title": "今日零流量旧题",
             "new_pv": 70000, "new_answer_num": 70},
        ])[0]
        pv, _conf, src = topic_radar._normalized_daily_pv(rec)
        self.assertIsNone(pv)
        self.assertIsNone(src)
        self.assertEqual(topic_radar._daily_new_answers(rec), 0.0)

    def test_p1_04_radar_have_answer_blocks_reentry_from_dom_and_author_pool(self):
        raw_radar = [{
            "qid": "401", "pool": "hot", "period": "day", "title": "已答题",
            "new_pv": 20000, "new_answer_num": 2, "have_answer": True,
        }]
        dom_items = [
            {"href": "https://www.zhihu.com/question/401", "title": "已答题", "followers": 9999, "answers": 10},
            {"href": "https://www.zhihu.com/question/402", "title": "全新探索题", "followers": 500, "answers": 10},
        ]
        topic_radar.clear_cache()
        with mock.patch("core.topic_radar._fetch_raw_entries", return_value=raw_radar), \
                mock.patch("core.topic_ledger.is_published", return_value=False):
            recalled = topic_selector.recall_candidates(
                browser=mock.Mock(), radar_enabled=True,
                include_recommend_dom=True, include_author_pool=False,
                scan_recommend_fn=lambda _b, _u: (dom_items, [], dom_items),
            )
        all_qids = [q["qid"] for q in recalled["live"] + recalled["explore"]]
        self.assertNotIn("401", all_qids)
        self.assertIn("402", all_qids)
        self.assertIn("401", recalled["excluded_qids"])

    def test_p1_05_parallel_extract_reraises_cancel_and_closes_all_open_pages(self):
        from web_drivers.browser_pool import WorkflowCancelled
        wf = ZhihuWorkflow()
        p1, p2, main_page = mock.Mock(), mock.Mock(), mock.Mock()
        browser = mock.Mock()
        browser.page = main_page
        browser.context.new_page.side_effect = [p1, p2]
        browser.check_answerable.side_effect = WorkflowCancelled("用户主动停止")
        qs = [
            {"title": "题1", "href": "https://www.zhihu.com/question/1"},
            {"title": "题2", "href": "https://www.zhihu.com/question/2"},
        ]
        with self.assertRaises(WorkflowCancelled):
            wf._extract_batch_parallel(browser, qs)
        p1.close.assert_called_once()
        p2.close.assert_called_once()
        browser.switch_page.assert_called_with(main_page)

    def test_p1_06_batch_collect_terminates_when_screen_only_has_micro_titles(self):
        wf = ZhihuWorkflow()
        browser = mock.Mock()
        browser.is_logged_in.return_value = True
        browser.get_recommend_questions.return_value = [
            {"title": "用一句话写一个恐怖故事", "href": "https://www.zhihu.com/question/901"},
        ]
        with mock.patch.object(wf, "_browser", return_value=browser), \
                mock.patch("core.topic_ledger.is_published", return_value=False), \
                mock.patch("config.story.SCROLLS_PER_REFRESH", 2), \
                mock.patch("config.story.MICRO_STORY_AUTO_SKIP", True):
            mats = wf.collect_materials_batch(target=1)
        self.assertEqual(mats, [])
        # empty_rounds 达到 8 立即退出，绝不无限刷新
        self.assertLessEqual(browser.open_recommend_page.call_count, 5)

    def test_p1_07_web_mode_fail_closed_zero_sends_even_on_config_typo(self):
        import story_scoring
        cands = [{"index": 1, "title": "故事题", "answer": _story_text(), "daily_pv": 8000, "daily_new_answers": 3}]
        stories = [{"index": 1, "title": "故事题", "story": _story_text(), "answer": _story_text()}]
        with mock.patch.object(config, "LLM_MODE", "web"), \
                mock.patch("config.story.WEB_TOPIC_SCREEN_MODE", "typo_value"), \
                mock.patch("config.story.WEB_BATCH_SCORE_MODE", "typo_value"), \
                mock.patch("story_scoring._web_llm_generate", side_effect=AssertionError("非法配置不得触发 Web 发送")):
            out = story_scoring.screen_question_pool(cands)
            ranked = story_scoring.score_stories(stories)
        self.assertEqual(len(out), 1)
        self.assertEqual(len(ranked), 1)

    def test_p1_08_author_pool_rejects_bare_answer_url_and_honors_empty_cache_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            authors_fp = pathlib.Path(tmp) / "story_authors.json"
            cache_fp = pathlib.Path(tmp) / "author_topic_cache.json"
            temp_page = mock.Mock()
            main_page = mock.Mock()
            browser = mock.Mock()
            browser.page = main_page
            browser.context.new_page.return_value = temp_page
            # 只有裸 /answer/456789（缺少 /question/<qid>），绝不能被错认成 /question/456789
            browser.get_author_answer_links.return_value = [
                {"title": "无问题ID链接", "href": "https://www.zhihu.com/answer/456789", "likes": 1200},
            ]
            with mock.patch.object(topic_selector, "_authors_path", lambda: authors_fp), \
                    mock.patch.object(topic_selector, "_author_cache_path", lambda: cache_fp), \
                    mock.patch("config.story.TOPIC_AUTHOR_RECALL_ENABLE", True):
                topic_selector.record_verified_story_author(
                    "https://www.zhihu.com/people/writer-a", "作者A", likes=1200)
                cands1 = topic_selector.fetch_author_pool_candidates(browser)
                self.assertEqual(cands1, [])
                # 空结果也遵守 TTL，第二次召回绝不反复重开作者页
                browser.context.new_page.reset_mock()
                cands2 = topic_selector.fetch_author_pool_candidates(browser)
                self.assertEqual(cands2, [])
                browser.context.new_page.assert_not_called()

    def test_minor_nan_likes_rejected_and_natural_sentence_question_not_micro(self):
        ver = topic_selector.verify_question_answers(
            {"title": "婚礼上哪一句话让你决定离开？"},
            [{"answer": _story_text(), "footer": {"likes": float("nan"), "publish_time": "2026-12-20"}}],
            min_answer_length=500, min_ref_chars=800, min_likes=200,
        )
        self.assertFalse(ver["verified"])
        self.assertIn("likes_invalid", ver["reject_reason"])
        self.assertFalse(topic_radar.is_micro_story_title("婚礼上哪一句话让你决定离开？"))
        self.assertTrue(topic_radar.is_micro_story_title("用一句话写一个恐怖故事"))

    def test_p1_03_end_to_end_radar_to_recall_never_backfills_cross_window_answers(self):
        # 复现 Codex 二次审计反例：A 日增浏览 10000 但当日新增回答未知、周新增回答 70；
        # B 日增浏览 6000 且当日新增回答 3。A 必须用中位数 3 填补（S=5000）排在 B（S=3000）前，
        # 绝不能被周新增回答 70 污染成 S=1186.78！
        raw = [
            {"qid": "601", "pool": "hot", "period": "day", "title": "问题A",
             "new_pv": 10000, "new_answer_num": None},
            {"qid": "601", "pool": "hot", "period": "week", "title": "问题A",
             "new_pv": 50000, "new_answer_num": 70},
            {"qid": "602", "pool": "hot", "period": "day", "title": "问题B",
             "new_pv": 6000, "new_answer_num": 3},
        ]
        topic_radar.clear_cache()
        with mock.patch("core.topic_radar._fetch_raw_entries", return_value=raw), \
                mock.patch("core.topic_ledger.is_published", return_value=False):
            recalled = topic_selector.recall_candidates(
                browser=mock.Mock(), radar_enabled=True,
                include_recommend_dom=False, include_author_pool=False,
            )
        self.assertEqual([q["qid"] for q in recalled["live"]], ["601", "602"])
        self.assertIsNone(recalled["live"][0]["daily_new_answers"])
        self.assertEqual(recalled["live"][0]["opportunity_s"], 5000.0)
        self.assertEqual(recalled["live"][1]["opportunity_s"], 3000.0)

    def test_p1_05_serial_and_clean_extract_propagate_workflow_cancelled(self):
        from web_drivers.browser_pool import WorkflowCancelled
        wf = ZhihuWorkflow()
        browser = mock.Mock()
        browser.page.url = "https://www.zhihu.com/question/701"
        browser.check_answerable.side_effect = WorkflowCancelled("手动停止")
        with mock.patch.object(wf, "_browser", return_value=browser), \
                mock.patch.object(wf, "_parallel_selection_enabled", return_value=False):
            with self.assertRaises(WorkflowCancelled):
                wf.extract_content(fast_mode=True)
            with self.assertRaises(WorkflowCancelled):
                wf.extract_content_clean(initial_url="https://www.zhihu.com/question/701")

    def test_p1_07_unified_rank_never_promotes_legacy_opp_score_over_real_likes(self):
        # 复现 Codex 二次审计反例：A 无实时 PV、旧 opportunity_score=50、赞=1；
        # B 无实时 PV、无旧机会分、赞=10000。必须选 B，绝不让旧机会分冒充实时 PV。
        cands = [
            {"title": "旧机会分低赞题", "answer": _story_text("甲"),
             "opportunity_score": 50, "footer": {"likes": 1, "publish_time": "2026-12-20"}},
            {"title": "真实高赞故事题", "answer": _story_text("乙"),
             "footer": {"likes": 10000, "publish_time": "2026-12-20"}},
        ]
        ordered = topic_selector.rank_candidates_unified(cands, recent_texts=[], decision_history=[])
        self.assertEqual(ordered[0]["title"], "真实高赞故事题")


if __name__ == "__main__":
    unittest.main()
