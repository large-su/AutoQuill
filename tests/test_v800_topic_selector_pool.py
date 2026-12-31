# -*- coding: utf-8 -*-
"""v8.0 selector admission, cooldown, freshness and multi-wave pool tests."""

from concurrent.futures import ThreadPoolExecutor
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from config import story as settings
from core import paths, topic_ledger, topic_radar, topic_selector
from workflows.zhihu import ZhihuWorkflow


def _story(seed="她攥紧门把手", paragraphs=14):
    para = (
        f"{seed}，转身盯着门口站着的人。我抬手扣住门锁，低声问他：「你刚才说的文件，"
        "到底放在哪儿了？」他皱眉沉默片刻，忽然笑了一声，把袖口拉下去，转身朝楼道深处走去。"
        "我快步追出去一把拽住他的衣领，雨水顺着伞骨滴在地板上。"
    )
    return "\n\n".join(f"{para}第{i}幕的冲突紧跟着压下来。" for i in range(1, paragraphs + 1))


def _question(qid, pv=None):
    return {"qid": str(qid), "href": f"https://www.zhihu.com/question/{qid}",
            "title": f"故事{qid}", "topics": ["小说"], "daily_pv": pv, "daily_new_answers": 0}


def _answers(q):
    return {"q": q, "can_answer": True, "topics": q["topics"],
            "answers": [{"answer": _story(q["title"]), "footer": {"likes": 500}}]}


class IsolatedStateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = mock.patch.object(paths, "DATA_ROOT", tmp.name)
        root.start()
        self.addCleanup(root.stop)


class BroadStoryArenaAdmissionTest(unittest.TestCase):
    def test_observed_unambiguous_tags_are_story_tier(self):
        for tag in ("女配文", "大女主爽文", "爽文小说", "言情文", "古言文", "现言文",
                    "甜宠", "病娇", "追妻火葬场"):
            self.assertEqual(topic_selector.classify_question_topics([tag])["tier"], "story", tag)
        # 裸「火葬场」不直接归故事档，避免把真实火葬场/丧葬话题误判为言情故事
        self.assertNotEqual(
            topic_selector.classify_question_topics(["火葬场"], "你见过最离谱的工作是什么？")["tier"],
            "story",
        )

    def test_broad_arena_dedups_same_text_with_and_without_answer_url(self):
        import itertools
        same = _story("完全相同的故事")
        expanded = same + "\n\n她又推开窗户，低声补了一句：「你先回去。」"
        records = [
            {"answer": same, "footer": {"likes": 1200}},
            {"answer": same, "footer": {"likes": 1200, "answer_url": "https://www.zhihu.com/question/1/answer/123"}},
            {"answer": expanded, "footer": {"likes": 1200, "answer_url": "https://www.zhihu.com/question/1/answer/123"}},
        ]
        # 穷举全部 6 种排列顺序，均应合并为 1 条独立回答而拒绝
        for perm in itertools.permutations(records):
            res = topic_selector.verify_question_answers(
                {"title": "有哪些大快人心的现世报？", "topics": ["情感经历"]},
                list(perm),
                min_answer_length=100, min_ref_chars=300, min_likes=0,
                require_story_tag=True, allow_verified_broad=True,
                story_filter_enabled=True,
            )
            self.assertFalse(res["verified"], perm)
            self.assertTrue(res["reject_reason"].startswith("broad_no_story_arena:"))

    def test_broad_requires_empirical_arena_and_keeps_ordinary_qna_out(self):
        ordinary_answer = "早起后可以列出任务清单，先做最重要的事情，再安排运动和早餐。" * 30
        ordinary = topic_selector.verify_question_answers(
            {"title": "如何高效利用早起后时间？", "topics": ["时间管理", "早起"]},
            [{"answer": ordinary_answer, "footer": {"likes": 9999}}],
            min_answer_length=100, min_ref_chars=300, min_likes=0,
            require_story_tag=True, allow_verified_broad=True,
            story_filter_enabled=True,
        )
        self.assertFalse(ordinary["verified"])
        self.assertTrue(ordinary["reject_reason"].startswith("broad_no_story_arena:"))

        broad = topic_selector.verify_question_answers(
            {"title": "有哪些大快人心的现世报？", "topics": ["情感经历"]},
            [{"answer": _story("第一段故事"), "footer": {"likes": 1000}},
             {"answer": _story("第二段故事"), "footer": {"likes": 900}}],
            min_answer_length=100, min_ref_chars=300, min_likes=0,
            require_story_tag=True, allow_verified_broad=True,
            story_filter_enabled=True,
        )
        self.assertTrue(broad["verified"], broad)
        self.assertEqual(broad["topic_tier"], "broad")
        self.assertEqual(broad["verification"]["verified_story_count"], 2)

    def test_broad_admission_is_disabled_when_story_filter_is_off(self):
        result = topic_selector.verify_question_answers(
            {"title": "病娇故事合集", "topics": ["情感经历"]},
            [{"answer": _story(), "footer": {"likes": 1000}},
             {"answer": _story("另一个故事"), "footer": {"likes": 900}}],
            min_answer_length=100, min_ref_chars=300, min_likes=0,
            require_story_tag=True, allow_verified_broad=True,
            story_filter_enabled=False,
        )
        self.assertFalse(result["verified"])
        self.assertTrue(result["reject_reason"].startswith("broad_no_story_arena:"))
        self.assertFalse(topic_selector.verify_question_answers(
            {"topics": []}, [{"answer": _story(), "footer": {"likes": 800}}],
            require_story_tag=False, allow_verified_broad=True, story_filter_enabled=False,
        )["verified"])

    def test_only_independent_qualified_answers_count_as_evidence(self):
        q = {"title": "如何高效利用早起后时间？", "topics": ["时间管理", "早起"]}
        one = {"answer": _story(), "footer": {"likes": 950, "answer_url": "/answer/123"}}
        low = {"answer": _story("低赞"), "footer": {"likes": 1}, "has_fiction_disclaimer": True}
        for answers in ([one], [one, one], [one, dict(one, answer=_story("展开后"))], [one, low]):
            result = topic_selector.verify_question_answers(
                q, answers, require_story_tag=True, allow_verified_broad=True)
            self.assertFalse(result["verified"])
            self.assertEqual(result["reject_reason"], "broad_no_story_arena:时间管理")

    def test_single_qualified_paid_or_disclaimed_answer_proves_arena(self):
        q = {"title": "被控制欲极强的病娇喜欢上是一种什么体验？", "topics": ["感情"]}
        for topics in (["感情"], []):
            for evidence in ({"has_fiction_disclaimer": True},
                             {"is_paid_yanxuan": True, "expand_state": "paid_preview"}):
                answer = dict(evidence, answer=_story()[:920], footer={"likes": 900})
                result = topic_selector.verify_question_answers(
                    q, [answer], topics=topics, require_story_tag=True, allow_verified_broad=True)
                self.assertTrue(result["verified"], result)
                legacy = topic_selector.verify_question_answers(
                    q, [answer], topics=topics, require_story_tag=True, allow_verified_broad=False)
                self.assertEqual(legacy["reject_reason"], "broad_tag:感情" if topics else "missing_story_tag")
        ordinary = {"answer": _story()[:920], "footer": {"likes": 900}}
        result = topic_selector.verify_question_answers(q, [ordinary])
        self.assertIn("not_story:too_short", result["reject_reason"])

    def test_hard_exclusions_precede_admission_and_answer_checks_stay_on(self):
        for tags, title in ((["故事", "鬼故事"], "小说"), (["明星"], "访谈"),
                            ([], "有哪些适合摘抄的句子？"), (["甜宠"], "我把骨灰盒做成了烟花")):
            result = topic_selector.verify_question_answers(
                {"topics": tags, "title": title}, mock.Mock(), require_story_tag=True,
                allow_verified_broad=True)
            self.assertEqual(result["topic_tier"], "excluded", result)
            self.assertEqual(result["inspected_count"], 0)
        for enabled in (True, False):
            answer = {"answer": _story("我是殡仪馆的入殓师"), "footer": {"likes": 500},
                      "has_fiction_disclaimer": True}
            result = topic_selector.verify_question_answers(
                {"topics": ["小说"]}, [answer], story_filter_enabled=enabled,
                require_story_tag=True, allow_verified_broad=True)
            self.assertFalse(result["verified"])
            self.assertTrue(result["reject_reason"].startswith("avoided_theme"))

    def test_story_reference_floor_relaxes_to_800_but_paid_preview_stays_300(self):
        answer = _story()[:920]
        story_result = topic_selector.verify_question_answers(
            {"title": "一段小说", "topics": ["小说"]}, [{"answer": answer, "footer": {"likes": 500}}],
            min_answer_length=100, min_ref_chars=1200, min_likes=0,
            require_story_tag=True, story_filter_enabled=True,
        )
        self.assertTrue(story_result["verified"], story_result)

        paid = topic_selector.verify_question_answers(
            {"title": "盐选预览", "topics": ["小说"]},
            [{"answer": _story()[:340], "is_paid_yanxuan": True,
              "expand_state": "paid_preview", "footer": {"likes": 500}}],
            min_answer_length=500, min_ref_chars=1200, min_likes=0,
            require_story_tag=True, story_filter_enabled=True,
        )
        self.assertTrue(paid["verified"], paid)


class FreshnessAndCooldownTest(IsolatedStateTest):
    def test_verification_exposes_recent_story_age_metrics(self):
        result = topic_selector.verify_question_answers(
            {"title": "小说题", "topics": ["小说"]},
            [{"answer": _story(), "footer": {"likes": 500, "publish_time": "5 天前"}},
             {"answer": _story("旧故事"), "footer": {"likes": 50000, "publish_time": "200 天前"}},
             {"answer": _story("低赞"), "footer": {"likes": 1, "publish_time": "刚刚"}}],
        )
        self.assertTrue(result["verified"])
        ver = result["verification"]
        self.assertEqual(ver["best_answer_age_days"], 200)
        self.assertEqual(ver["newest_answer_age_days"], 5.0)
        self.assertEqual(ver["recent_30d_story_count"], 1)
        self.assertTrue(ver["has_recent_30d_story"])

    def test_freshness_multiplier_rewards_fresh_and_penalizes_graveyard(self):
        for age, total, pv, expected in (
            (None, 5000, None, 1), (30, 20, 1000, 1.25), (90, None, 0, 1.08),
            (180, 2000, None, 1), (181, 500, 0, .55), (181, 500, 1, 1),
            (181, 1000, 1, .55), (365, 2000, 1, .55), (366, 2000, 1, .4),
            (366, None, 0, .7), (366, 499, None, .7), (366, 499, 1, 1),
        ):
            with self.subTest(age=age, total=total, pv=pv):
                self.assertEqual(topic_selector.freshness_opportunity_multiplier(
                    {"answers": total, "daily_pv": pv}, {"newest_answer_age_days": age}), expected)

    def test_scores_use_newest_story_for_both_pools_without_compounding(self):
        for pv in (None, 1000):
            old = {"q": dict(_question(1, pv and 2000), answers=2000),
                   "verification": {"newest_answer_age_days": 400, "best_answer_likes": 2000}}
            fresh = {"q": _question(2, pv),
                     "verification": {"newest_answer_age_days": 7, "best_answer_likes": 1000}}
            for _ in range(2):
                winner, _ = topic_selector.select_best_verified([old, fresh])
                self.assertIs(winner, fresh)
                self.assertEqual(fresh["_selection"]["freshness_multiplier"], 1.25)
                self.assertEqual(fresh["_selection"]["explore_score"], 625)
                self.assertEqual(fresh["_selection"]["opportunity_s"], 1250 if pv else None)

    def test_cooldown_expiry_escalation_and_verification_reset(self):
        path = topic_selector._reject_cooldown_path()
        self.assertEqual(path, pathlib.Path(paths.DATA_ROOT, "data", "state", "topic_reject_cooldown.json"))
        logs = [{"qid": "1", "verified": False, "reject_reason": "excluded_tag:明星"},
                {"qid": "2", "verified": False, "reject_reason": "too_short:<1200"}]
        load = topic_selector.load_rejected_cooldown_qids
        record = topic_selector.record_rejected_candidates
        record(logs, now=0)
        self.assertEqual(load(43199), ({"1"}, {"2"}))
        self.assertEqual(load(43200), ({"1"}, set()))
        record(logs[1:], now=43200)
        self.assertEqual(load(43200 + 36 * 3600 - 1), ({"1"}, {"2"}))
        self.assertEqual(load(43200 + 36 * 3600), ({"1"}, set()))
        self.assertEqual(load(604800), (set(), set()))
        record([{"qid": "2", "verified": True}], now=604800)
        record(logs[1:], now=604801)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"2"})
        self.assertEqual(data["2"]["count"], 1)

    def test_cooldown_is_bounded_atomic_and_optional(self):
        path = topic_selector._reject_cooldown_path()
        logs = [{"qid": str(i), "reject_reason": "not_story:too_short"} for i in range(1, 503)]
        topic_selector.record_rejected_candidates(logs, now=1)
        self.assertEqual(len(topic_selector.load_rejected_cooldown_qids(1)[1]), 500)

        def record(_):
            topic_selector.record_rejected_candidates([logs[-1]], now=2)

        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(record, range(10)))
        saved = path.read_bytes()
        self.assertEqual(json.loads(saved)["502"]["count"], 11)
        with mock.patch.object(settings, "TOPIC_REJECT_COOLDOWN_ENABLE", False, create=True):
            self.assertEqual(topic_selector.load_rejected_cooldown_qids(3), (set(), set()))
            topic_selector.record_rejected_candidates(logs, now=3)
        self.assertEqual(path.read_bytes(), saved)

    def test_recall_and_scrolling_prefer_normal_then_soft_never_hard(self):
        topic_selector.record_rejected_candidates([
            {"qid": "1", "reject_reason": "unanswerable:已答"},
            {"qid": "2", "reject_reason": "broad_no_story_arena:情感"},
        ])
        radar = [_question(1, 50000), _question(2, 40000)]
        wf = ZhihuWorkflow(auto_recommend=True)
        browser = mock.Mock()
        with mock.patch.object(topic_radar, "fetch_radar_candidates", return_value=radar), \
                mock.patch.object(topic_ledger, "is_published", return_value=False), \
                mock.patch.object(settings, "TOPIC_AUTHOR_RECALL_ENABLE", False), \
                mock.patch.object(settings, "MAX_SELECT_SCREENS", 1), \
                mock.patch.object(wf, "_scan_recommend", return_value=([], [], [])):
            recalled = topic_selector.recall_candidates(
                None, include_author_pool=False,
                scan_recommend_fn=lambda *_: ([_question(3)], [], []))
            self.assertEqual(recalled["live"], [])
            self.assertEqual([q["qid"] for q in recalled["explore"]], ["3"])
            browser.get_recommend_questions.return_value = radar + [_question(4)]
            self.assertEqual([q["qid"] for q in wf._select_batch(browser)], ["4"])
            browser.get_recommend_questions.return_value = radar
            self.assertEqual([q["qid"] for q in wf._select_batch(browser)], ["2"])
            with self.assertRaises(RuntimeError):
                wf._select_batch(browser, avoid={"2"})

    def test_radar_preserves_total_answers_separately_from_daily_competition(self):
        for field in ("answer_num", "total_answers", "total_answer_num"):
            raw = {"pool": "hot", "period": "day", "question_id": 11, "title": "故事",
                   "reaction": {field: 2500, "new_answer_num": 2, "new_pv": 50000}}
            record, = topic_radar.merge_radar_observations([raw])
            self.assertEqual(record["answers"], 2500)
            self.assertEqual(topic_radar._daily_new_answers(record), 2)


class VerifiedPoolAndWorkflowTest(IsolatedStateTest):
    def test_story_does_not_hide_live_pv_broad_arena(self):
        story = {"q": _question(1, 0), "verification": {"topic_tier": "story", "best_answer_likes": 1000}}
        broad = {"q": _question(2, 55000), "verification": {"topic_tier": "broad"}}
        winner, summary = topic_selector.select_best_verified([story, broad])
        self.assertIs(winner, broad)
        self.assertEqual(story["_selection"]["explore_score"], 560)
        self.assertEqual(summary["verified_count"], 2)

    def _decisions(self):
        return [json.loads(line) for line in topic_selector._decisions_path().read_text("utf-8").splitlines()]

    def test_multi_wave_one_final_comparison_and_telemetry(self):
        wf = ZhihuWorkflow()
        first, second, third = _question(1, 500), _question(2, 1000), _question(3, 20000)
        alias = dict(first, href=first["href"] + "/answer/99")
        attempted = {_question(4)["href"]}
        with mock.patch.object(wf, "_select_batch", side_effect=[
                [first, first, _question(4)], [alias, second, third]]) as recall, \
                mock.patch.object(wf, "_extract_batch_parallel",
                                  side_effect=lambda _, qs: list(map(_answers, qs))) as extract, \
                mock.patch.object(topic_selector, "select_best_verified",
                                  wraps=topic_selector.select_best_verified) as select:
            result = wf._extract_auto_parallel(mock.Mock(), attempted)
        self.assertEqual(result[3], third["href"])
        self.assertEqual(recall.call_count, 2)
        self.assertEqual([c.args[1] for c in extract.call_args_list], [[first], [second, third]])
        select.assert_called_once()
        self.assertEqual(len(select.call_args.args[0]), 3)
        decision, = self._decisions()
        self.assertEqual((decision["waves"], decision["verified_count"]), (2, 3))
        self.assertEqual([row["wave"] for row in decision["candidates"]], [1, 2, 2])

    def test_duplicate_only_empty_and_exhausted_waves_keep_previous_survivor(self):
        from workflows.zhihu import _NoCandidatesRuntimeError

        first = _question(1, 1000)
        for empty in ([first], [], _NoCandidatesRuntimeError()):
            wf = ZhihuWorkflow()
            with mock.patch.object(wf, "_select_batch", side_effect=[[first], empty]), \
                    mock.patch.object(wf, "_extract_batch_parallel", return_value=[_answers(first)]) as extract:
                result = wf._extract_auto_parallel(mock.Mock(), set())
            self.assertEqual(result[3], first["href"])
            extract.assert_called_once()
            self.assertEqual(self._decisions()[-1]["waves"], 1)

    def test_real_recall_reuses_feed_scrolls_and_resets_on_next_decision(self):
        wf = ZhihuWorkflow()
        browser = mock.Mock()
        cards = [_question(i) for i in (1, 2, 3)]
        browser.get_recommend_questions.side_effect = [cards[:2], cards[:2], cards, cards]
        with mock.patch.multiple(settings, PARALLEL_EXTRACT_LIMIT=2, TOPIC_RADAR_HOT_ENABLE=False,
                                 TOPIC_AUTHOR_RECALL_ENABLE=False, MAX_SELECT_SCREENS=1), \
                mock.patch.object(topic_ledger, "is_published", return_value=False), \
                mock.patch.object(wf, "_extract_batch_parallel",
                                  side_effect=lambda _, qs: list(map(_answers, qs))):
            wf._extract_auto_parallel(browser, set())
            browser.open_recommend_page.assert_called_once()
            browser.scroll_feed.assert_called_once()
            self.assertEqual(self._decisions()[0]["verified_count"], 3)
            wf._select_batch(browser, count=1)
            self.assertEqual(browser.open_recommend_page.call_count, 2)

    def test_wave_limit_all_rejected_and_cooldown_integration(self):
        wf = ZhihuWorkflow()
        broad = dict(_question(2, 55000), topics=["情感经历"])
        with mock.patch.object(settings, "TOPIC_VERIFY_MAX_WAVES", 2, create=True), \
                mock.patch.object(wf, "_select_batch", side_effect=[[_question(1)], [broad]]) as recall, \
                mock.patch.object(wf, "_extract_batch_parallel", side_effect=[
                    [{"q": _question(1), "can_answer": False}], [_answers(broad)]]), \
                mock.patch.object(topic_selector, "select_best_verified") as select:
            result = wf._extract_auto_parallel(mock.Mock(), set())
        self.assertIsNone(result[0])
        select.assert_not_called()
        self.assertEqual(recall.call_count, 2)
        decision, = self._decisions()
        self.assertEqual(decision["decision_mode"], "all_rejected")
        self.assertEqual((decision["waves"], decision["verified_count"]), (2, 0))
        self.assertEqual(topic_selector.load_rejected_cooldown_qids(), ({"1"}, {"2"}))

    def test_auto_and_batch_admit_qualified_broad_story_with_switch_on(self):
        wf = ZhihuWorkflow()
        q = dict(_question(1, 55000), topics=["感情"])
        result = _answers(q)
        result["answers"][0]["has_fiction_disclaimer"] = True
        browser = mock.Mock()
        browser.get_recommend_questions.return_value = [q]
        with mock.patch.object(wf, "_browser", return_value=browser), \
                mock.patch.object(wf, "_require_login"), \
                mock.patch.object(wf, "_select_batch", return_value=[q]), \
                mock.patch.object(wf, "_extract_batch_parallel", return_value=[result]), \
                mock.patch.object(topic_ledger, "is_published", return_value=False):
            self.assertEqual(wf._extract_auto_parallel(browser, set())[3], q["href"])
            material, = wf.collect_materials_batch(1)
            self.assertEqual(material["verification"]["topic_tier"], "broad")
            with mock.patch.object(settings, "TOPIC_BROAD_STORY_EVIDENCE_ENABLE", False, create=True):
                self.assertIsNone(wf._extract_auto_parallel(browser, set())[0])
                self.assertEqual(wf.collect_materials_batch(1), [])


if __name__ == "__main__":
    unittest.main()
