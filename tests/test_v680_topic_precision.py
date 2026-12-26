# -*- coding: utf-8 -*-
"""v6.8.0 precision topic-gate and verified-candidate regression tests."""

import json
import pathlib
import tempfile
import unittest
from unittest import mock

from config import story as settings
from core import topic_ledger, topic_selector
from workflows.zhihu import ZhihuWorkflow


def _story_text(seed="她攥紧门把手"):
    para = (
        f"{seed}，转身盯着门口站着的人。我抬手扣住门锁，低声问他："
        "「你刚才说的文件，到底放在哪儿了？」他皱眉沉默片刻，忽然笑了一声，"
        "把袖口拉下去，转身朝楼道深处走去。我快步追出去一把拽住他的衣领。"
    )
    return "\n\n".join(f"{para}第{i}幕的冲突紧跟着压下来。" for i in range(1, 16))


class TopicTagClassificationTest(unittest.TestCase):
    def test_story_tag_overrides_explicit_excluded_tag(self):
        info = topic_selector.classify_question_topics(["娱乐圈", "小说"])
        self.assertEqual(info["tier"], "story")
        self.assertEqual(info["matched_story"], ["小说"])
        self.assertEqual(info["matched_excluded"], ["娱乐圈"])

    def test_exact_matching_does_not_treat_incidental_substrings_as_tags(self):
        info = topic_selector.classify_question_topics(["情感经历", "娱乐圈新闻"])
        self.assertEqual(info["tier"], "broad")
        self.assertEqual(info["matched_story"], [])
        self.assertEqual(info["matched_excluded"], [])

    def test_explicit_non_story_tag_is_excluded(self):
        info = topic_selector.classify_question_topics(["明星", "情感"])
        self.assertEqual(info["tier"], "excluded")
        self.assertEqual(info["reason"], "excluded_tag:明星")

    def test_missing_topics_are_broad_except_high_confidence_title_guard(self):
        broad = topic_selector.classify_question_topics([], title="这件事后来到底怎样了？")
        self.assertEqual(broad["tier"], "broad")
        self.assertTrue(broad["topics_missing"])

        for title in ("如何评价黄渤？", "如何理性评价许晴？", "怎么客观评价张三？"):
            excluded = topic_selector.classify_question_topics([], title=title)
            self.assertEqual(excluded["tier"], "excluded", title)
            self.assertTrue(excluded["reason"].startswith("excluded_title:"))

    def test_full_config_and_missing_tag_guards(self):
        for tag in settings.TOPIC_STORY_TAGS:
            self.assertEqual(topic_selector.classify_question_topics([tag])["tier"], "story", tag)
        for tag in settings.TOPIC_EXCLUDED_TAGS:
            self.assertEqual(topic_selector.classify_question_topics([tag])["tier"], "excluded", tag)
        for title in ("有哪些让人感动的句子？", "某某真的出轨了吗？", "怎么看待某某塌房？"):
            self.assertEqual(topic_selector.classify_question_topics(None, title)["tier"], "excluded")
            self.assertEqual(topic_selector.classify_question_topics(["婚姻"], title)["tier"], "broad")
        self.assertEqual(topic_selector.classify_question_topics([], "如何评价这个故事？")["tier"], "broad")

    def test_topic_normalization_preserves_order_and_deduplicates(self):
        info = topic_selector.classify_question_topics(
            [" 故事 ", "故事", "  悬疑  ", "悬疑"]
        )
        self.assertEqual(info["topics"], ["故事", "悬疑"])
        self.assertEqual(info["tier"], "story")


class TopicVerificationPrecisionTest(unittest.TestCase):
    def test_excluded_topic_is_rejected_before_answer_inspection(self):
        result = topic_selector.verify_question_answers(
            {"title": "某明星真的出轨了吗？", "topics": ["明星"]},
            [{"answer": _story_text(), "footer": {"likes": 99999}}],
            min_answer_length=1,
            min_ref_chars=1,
        )
        self.assertFalse(result["verified"])
        self.assertEqual(result["reject_reason"], "excluded_tag:明星")
        self.assertEqual(result["topic_tier"], "excluded")
        self.assertEqual(result["topics"], ["明星"])

    def test_paid_preview_relaxes_both_length_layers_to_300(self):
        preview = _story_text()[:340]
        paid = topic_selector.verify_question_answers(
            {"title": "一段盐选故事", "topics": ["小说"]},
            [{
                "answer": preview,
                "is_paid_yanxuan": True,
                "expand_state": "paid_preview",
                "has_fiction_disclaimer": True,
                "footer": {"likes": 250},
            }],
            min_answer_length=500,
            min_ref_chars=1200,
            min_likes=200,
            story_filter_enabled=True,
        )
        self.assertTrue(paid["verified"], paid)
        self.assertEqual(paid["verification"]["topic_tier"], "story")
        self.assertTrue(paid["verification"]["is_paid_yanxuan"])
        self.assertEqual(paid["verification"]["expand_state"], "paid_preview")

        ordinary = topic_selector.verify_question_answers(
            {"title": "一段盐选故事", "topics": ["小说"]},
            [{"answer": preview, "footer": {"likes": 250}}],
            min_answer_length=500,
            min_ref_chars=1200,
            min_likes=200,
            story_filter_enabled=True,
        )
        self.assertFalse(ordinary["verified"])
        self.assertIn("too_short", ordinary["reject_reason"])

    def test_paid_boundary_and_required_evidence_even_with_optional_gates_off(self):
        def verify(length, likes=300, state="paid_preview"):
            preview = _story_text()
            end = next(i for i in range(len(preview)) if len("".join(preview[:i].split())) == length)
            return topic_selector.verify_question_answers(
                {"title": "题目", "daily_pv": 110000},
                [{"answer": preview[:end], "is_paid_yanxuan": True, "expand_state": state,
                  "footer": {"likes": likes}}],
                min_answer_length=500, min_ref_chars=1200, min_likes=200,
                likes_gate_enabled=False, unknown_likes_policy="keep", story_filter_enabled=False,
                topics=["故事", "明星"],
            )

        self.assertFalse(verify(299)["verified"])
        for length in (300, 499, 500):
            result = verify(length)
            self.assertTrue(result["verified"], result)
            for record in (result["verification"], result["qualified_answers"][0]):
                self.assertEqual(record["tier"], "story")
                self.assertFalse(record["topics_missing"])
                self.assertEqual(record["topics"], ["故事", "明星"])
                self.assertTrue(record["is_paid_yanxuan"])
        for invalid in (None, float("nan"), 199):
            self.assertFalse(verify(300, likes=invalid)["verified"])
        for state in ("expanded", "unknown"):
            self.assertFalse(verify(300, state=state)["verified"])

    def test_paid_preview_still_requires_likes_and_narrative(self):
        preview = _story_text()[:340]
        low_likes = topic_selector.verify_question_answers(
            {"title": "小说题", "topics": ["小说"]},
            [{"answer": preview, "is_paid_yanxuan": True,
              "expand_state": "paid_preview", "footer": {"likes": 1}}],
            min_answer_length=500, min_ref_chars=1200, min_likes=200,
            story_filter_enabled=True,
        )
        self.assertFalse(low_likes["verified"])
        self.assertIn("low_likes", low_likes["reject_reason"])

        non_story = topic_selector.verify_question_answers(
            {"title": "小说题", "topics": ["小说"]},
            [{"answer": "这是一段很长的说明文字。" * 80,
              "is_paid_yanxuan": True, "expand_state": "paid_preview",
              "footer": {"likes": 5000}}],
            min_answer_length=500, min_ref_chars=1200, min_likes=200,
            story_filter_enabled=True,
        )
        self.assertFalse(non_story["verified"])
        self.assertIn("not_story", non_story["reject_reason"])

    def test_v682_require_story_tag_rejects_broad_and_missing_tags_for_auto_and_relay(self):
        # 1) B 档泛标签（如时间管理/早起）即便正文是高赞长叙事也被严格拒绝
        broad_res = topic_selector.verify_question_answers(
            {"title": "如何高效利用早起后时间？", "topics": ["时间管理", "早起"]},
            [{"answer": _story_text(), "footer": {"likes": 1190}}],
            min_answer_length=100, min_ref_chars=500, min_likes=200,
            require_story_tag=True,
        )
        self.assertFalse(broad_res["verified"])
        self.assertEqual(broad_res["topic_tier"], "broad")
        self.assertEqual(broad_res["reject_reason"], "broad_tag:时间管理")

        # 2) 未抓到官方标签（topics=[]）同样严格拒绝，杜绝无标签非故事题混入
        missing_res = topic_selector.verify_question_answers(
            {"title": "如何高效利用早起后时间？", "topics": []},
            [{"answer": _story_text(), "footer": {"likes": 1190}}],
            min_answer_length=100, min_ref_chars=500, min_likes=200,
            require_story_tag=True,
        )
        self.assertFalse(missing_res["verified"])
        self.assertEqual(missing_res["reject_reason"], "missing_story_tag")

        # 3) A 档明确故事标签（含新增实测标签 大女主文 / 重生文 / 双男主文）正常通过
        for tag in ("故事", "古言", "大女主文", "重生文", "双男主文"):
            ok_res = topic_selector.verify_question_answers(
                {"title": "有没有女主很清醒的文？", "topics": [tag]},
                [{"answer": _story_text(), "footer": {"likes": 1200}}],
                min_answer_length=100, min_ref_chars=500, min_likes=200,
                require_story_tag=True,
            )
            self.assertTrue(ok_res["verified"], (tag, ok_res))
            self.assertEqual(ok_res["topic_tier"], "story")

        # 4) 默认配置 TOPIC_REQUIRE_STORY_TAG=True 在人工接力（auto_recommend=True）与全自动链路均生效
        self.assertTrue(settings.TOPIC_REQUIRE_STORY_TAG)
        for auto_rec in (True, False):
            wf = ZhihuWorkflow(auto_recommend=auto_rec)
            cands = [
                {"qid": "91", "href": "https://www.zhihu.com/question/91",
                 "title": "如何高效利用早起后时间？", "source": "author_pool"},
                {"qid": "92", "href": "https://www.zhihu.com/question/92",
                 "title": "有没有平平淡淡细水长流的古言小说？", "source": "radar",
                 "daily_pv": 8500, "daily_new_answers": 1},
            ]
            extracted = [
                {"q": cands[0], "can_answer": True, "title": cands[0]["title"],
                 "topics": ["时间管理", "早起"],
                 "answers": [{"answer": _story_text("清晨闹钟响起"), "footer": {"likes": 9999, "author_url": "https://www.zhihu.com/people/not-story/answers"}}]},
                {"q": cands[1], "can_answer": True, "title": cands[1]["title"],
                 "topics": ["故事", "古言"],
                 "answers": [{"answer": _story_text("江南细雨"), "footer": {"likes": 1926, "author_url": "https://www.zhihu.com/people/story-ok/answers"}}]},
            ]
            with tempfile.TemporaryDirectory() as tmp:
                with mock.patch.object(topic_selector, "_decisions_path", lambda: pathlib.Path(tmp) / "d.jsonl"), \
                        mock.patch.object(topic_selector, "_authors_path", lambda: pathlib.Path(tmp) / "a.json"), \
                        mock.patch.object(topic_ledger, "_ledger_path", lambda: pathlib.Path(tmp) / "l.jsonl"), \
                        mock.patch.object(wf, "_select_batch", return_value=cands), \
                        mock.patch.object(wf, "_extract_batch_parallel", return_value=extracted), \
                        mock.patch.object(topic_selector, "record_verified_story_author") as rec_author:
                    title, _ans, _footer, url, _rej = wf._extract_auto_parallel(mock.Mock(), set())
            self.assertEqual(title, "有没有平平淡淡细水长流的古言小说？")
            self.assertEqual(url, "https://www.zhihu.com/question/92")
            self.assertEqual(wf.last_topic_meta["q_topic_tier"], "story")
            rec_author.assert_called_once()
            self.assertIn("story-ok", rec_author.call_args.args[0])

        # 5) 即使 ENABLE_STORY_FILTER=False，只要 TOPIC_REQUIRE_STORY_TAG=True 仍拒绝泛标签/无标签题
        wf_nofilter = ZhihuWorkflow(auto_recommend=False)
        cands_nf = [{"qid": "93", "href": "https://www.zhihu.com/question/93",
                     "title": "如何高效利用早起后时间？", "source": "author_pool"}]
        extracted_nf = [{"q": cands_nf[0], "can_answer": True, "title": cands_nf[0]["title"],
                         "topics": ["时间管理"],
                         "answers": [{"answer": _story_text("早起"), "footer": {"likes": 9999}}]}]
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(topic_selector, "_decisions_path", lambda: pathlib.Path(tmp) / "d.jsonl"), \
                    mock.patch.object(topic_ledger, "_ledger_path", lambda: pathlib.Path(tmp) / "l.jsonl"), \
                    mock.patch("config.story.ENABLE_STORY_FILTER", False), \
                    mock.patch.object(wf_nofilter, "_select_batch", return_value=cands_nf), \
                    mock.patch.object(wf_nofilter, "_extract_batch_parallel", return_value=extracted_nf):
                out_nf = wf_nofilter._extract_auto_parallel(mock.Mock(), set())
        self.assertIsNone(out_nf[0])

        # 6) 纯净模式 extract_content_clean 自动选题同样严格拦截非 A 档题，不进入最高赞兜底
        wf_clean = ZhihuWorkflow()
        b_clean = mock.Mock()
        b_clean.page.url = "https://www.zhihu.com/question/94"
        b_clean.check_answerable.return_value = (True, "")
        b_clean.get_primary_answer.return_value = {
            "title": "如何高效利用早起后时间？", "topics": ["时间管理", "早起"],
            "answer": _story_text("早起"), "footer": {"likes": 9999},
        }
        with mock.patch.object(wf_clean, "_browser", return_value=b_clean), \
                mock.patch.object(wf_clean, "select_topic_clean", return_value="https://www.zhihu.com/question/94"), \
                mock.patch("config.story.QUESTION_SELECT_MODE", "manual"), \
                mock.patch("config.story.QUESTION_SOURCE", "recommend"), \
                mock.patch("config.story.MAX_TOPIC_RETRY", 1):
            with self.assertRaisesRegex(RuntimeError, "标签被拒 2 次"):
                wf_clean.extract_content_clean()


class TierRankingTest(unittest.TestCase):
    def _item(self, qid, tier, *, source="radar", pv=None, likes=500, seed=None):
        q = {"qid": qid, "title": f"题目{qid}", "source": source,
             "topic_tier": tier}
        if pv is not None:
            q.update(daily_pv=pv, daily_new_answers=3)
        answer = _story_text(seed or qid)
        verification = {"topic_tier": tier, "best_answer_likes": likes,
                        "best_answer_age_days": 10, "verified_story_count": 1}
        return {"q": q, "title": q["title"], "answer": answer,
                "footer": {"likes": likes}, "verification": verification}

    def test_story_tier_wins_before_explore_quota_cross_pool(self):
        story = self._item("story", "story", pv=1000, likes=10)
        broad = self._item("broad", "broad", source="author_pool", likes=100000)
        winner, summary = topic_selector.select_best_verified(
            [story, broad], decision_history=["exploit_radar", "exploit_radar"],
            explore_every_n=3,
        )
        self.assertEqual(winner["q"]["qid"], "story")
        self.assertIn(summary["decision_mode"],
                      {"exploit_radar", "explore_source", "fallback_explore"})

    def test_near_duplicate_filter_runs_before_tier_restriction(self):
        duplicate_story = self._item("story", "story", pv=1000, seed="same")
        fresh_broad = self._item("broad", "broad", source="author_pool",
                                 likes=100000, seed="fresh")
        fresh_broad["answer"] = "那年秋天，村里来了个卖油郎。阿婆拿着仅剩的三个铜板走出了院子。" * 10
        winner, _ = topic_selector.select_best_verified(
            [duplicate_story, fresh_broad],
            recent_texts=[duplicate_story["title"] + " " + duplicate_story["answer"][:200]],
        )
        self.assertEqual(winner["q"]["qid"], "broad")

    def test_same_tier_explore_quota_remains_unchanged(self):
        radar = self._item("radar", "broad", pv=10000, likes=500)
        author = self._item("author", "broad", source="author_pool", likes=1500)
        winner, summary = topic_selector.select_best_verified(
            [radar, author], decision_history=["exploit_radar", "exploit_radar"],
            explore_every_n=3,
        )
        self.assertEqual(winner["q"]["qid"], "author")
        self.assertEqual(summary["decision_mode"], "explore_source")

    def test_unified_mixed_verified_and_raw_keeps_paid_reference(self):
        paid = {"title": "故事题", "answer": "已验证的预览摘要",
                "verification": {"topics": ["小说"], "is_paid_yanxuan": True,
                                 "expand_state": "paid_preview", "tier": "story"}}
        raw = {"title": "宽泛题", "answer": _story_text(), "likes": 100000}
        excluded = {"title": "明星题", "topics": ["明星"], "answer": _story_text()}
        for items, expected in (([excluded], []), ([raw, paid, excluded], [paid, raw])):
            self.assertEqual(topic_selector.rank_candidates_unified(
                items, recent_texts=[], decision_history=[]), expected)

    def test_unified_single_candidate_preserves_verification_metadata(self):
        item = self._item("one", "story", pv=None)
        item["verification"].update(is_paid_yanxuan=True,
                                     expand_state="paid_preview")
        ranked = topic_selector.rank_candidates_unified([item])
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["verification"]["topic_tier"], "story")
        self.assertTrue(ranked[0]["verification"]["is_paid_yanxuan"])


class TopicTelemetryTest(unittest.TestCase):
    def test_page_topics_reach_auto_and_batch_and_excluded_author_is_not_harvested(self):
        wf = ZhihuWorkflow()
        browser = mock.Mock()
        browser.check_answerable.return_value = (True, "")
        candidates = [
            {"qid": str(n), "href": f"https://www.zhihu.com/question/{n}", "title": source,
             "source": source, "daily_pv": pv}
            for n, source, pv in [(11, "author_pool", None), (22, "radar", 110000)]
        ]
        rejected = dict(title="八卦题", topics=["明星"], answers=[
            {"answer": _story_text(), "footer": {"likes": 100000, "author_url": "bad"}}])
        approved = dict(title="故事题", topics=["小说"], answer=_story_text()[:340],
                        footer={"likes": 900, "author_url": "good"},
                        is_paid_yanxuan=True, expand_state="paid_preview")
        browser.get_visible_answers.side_effect = [rejected, None, rejected, None]
        browser.get_primary_answer.return_value = approved
        browser.get_recommend_questions.return_value = candidates
        with mock.patch.object(wf, "_browser", return_value=browser), \
                mock.patch.object(wf, "_select_batch", return_value=candidates), \
                mock.patch.object(topic_ledger, "is_published", return_value=False), \
                mock.patch.object(topic_selector, "load_recent_fingerprints", return_value=[]), \
                mock.patch.object(topic_selector, "load_recent_decision_modes", return_value=[]), \
                mock.patch.object(topic_selector, "record_verified_story_author") as harvest, \
                mock.patch.object(topic_selector, "record_topic_decision") as record, \
                mock.patch.multiple(settings, ENABLE_STORY_FILTER=True, MATERIAL_MIN_LIKES=200,
                                    BATCH_QUESTIONS_PER_PAGE=2):
            result = wf._extract_auto_parallel(browser, set())
            self.assertEqual(result[3], candidates[1]["href"])
            self.assertEqual(wf.last_topic_meta["q_topics"], ["小说"])
            self.assertEqual(wf.last_topic_meta["q_topic_tier"], "story")
            self.assertEqual(wf.last_topic_meta["q_expand_state"], "paid_preview")
            self.assertTrue(wf.last_topic_meta["q_paid_yanxuan"])
            logs = record.call_args.kwargs["candidate_logs"]
            self.assertEqual(logs[0]["reject_reason"], "excluded_tag:明星")
            self.assertEqual(logs[1]["topic_tier"], "story")
            self.assertTrue(logs[1]["is_paid_yanxuan"])
            harvest.assert_called_once_with("good", author_name="", likes=900)
            materials = wf.collect_materials_batch(1)
            self.assertEqual(len(materials), 1)
            self.assertEqual(materials[0]["title"], "故事题")
            self.assertEqual(materials[0]["verification"]["topics"], ["小说"])

    def test_decision_log_and_ledger_keep_topic_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            decision_path = root / "topic_decisions.jsonl"
            ledger_path = root / "published_topics.jsonl"
            winner = {
                "q": {"qid": "123", "title": "小说题", "source": "radar",
                      "topics": ["小说"], "topic_tier": "story"},
                "title": "小说题",
                "_selection": {"fingerprint": "小说题"},
                "verification": {"expand_state": "paid_preview", "is_paid_yanxuan": True},
            }
            candidate = {"qid": "123", "topics": ["小说"],
                         "topic_tier": "story", "expand_state": "paid_preview",
                         "is_paid_yanxuan": True}
            with mock.patch.object(topic_selector, "_decisions_path",
                                   return_value=decision_path), \
                 mock.patch.object(topic_ledger, "_ledger_path",
                                   return_value=ledger_path):
                topic_selector.record_topic_decision(
                    recall_counts={"radar": 1}, candidate_logs=[candidate],
                    winner=winner, summary={"decision_mode": "exploit_radar"},
                )
                topic_ledger.record(
                    "https://www.zhihu.com/question/123", "小说题",
                    {"q_topics": ["小说"], "q_topic_tier": "story",
                     "q_expand_state": "paid_preview", "q_paid_yanxuan": True},
                )
            decision = json.loads(decision_path.read_text(encoding="utf-8"))
            self.assertEqual(decision["selected_topics"], ["小说"])
            self.assertEqual(decision["selected_topic_tier"], "story")
            self.assertEqual(decision["selected_expand_state"], "paid_preview")
            self.assertTrue(decision["selected_paid_yanxuan"])
            self.assertEqual(decision["candidates"][0]["topics"], ["小说"])
            row = json.loads(ledger_path.read_text(encoding="utf-8").strip())
            self.assertEqual(row["q_topics"], ["小说"])
            self.assertEqual(row["q_topic_tier"], "story")
            self.assertEqual(row["q_expand_state"], "paid_preview")
            self.assertEqual(row["q_paid_yanxuan"], "True")


if __name__ == "__main__":
    unittest.main()
