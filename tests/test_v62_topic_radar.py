# -*- coding: utf-8 -*-
"""AutoQuill v6.2.0 Batch 1 回归测试：

- 热题雷达：周期归一化聚合、机会分、推荐位上限、微故事/叙事参考过滤、只读抓取缓存
- 台账：canonical qid / is_published / 新增题侧字段
- 工作流：雷达分支（自动/推荐限定）、叙事参考 fail-closed、AI 筛选透传信号
- 新鲜度优先发布：publish_draft order / executor / model
- 实时漏斗旁路：抓取、旁路文件、看板合并、性能台账、增长报告隐私安全汇总
"""
import inspect
import json
import pathlib
import tempfile
import unittest
from unittest import mock


# ------------------------------------------------------------
# 辅助文本
# ------------------------------------------------------------

def _narrative_answer(paragraphs=4, repeat=6):
    para = (
        "“你到底想清楚了没有？”林夏站在门口问他，雨水顺着伞骨滴在地板上。"
        "他低头看着手里的信，没有马上回答，只是转身把门关上，又回头望了她一眼。"
        "屋子里很安静，两个人都没有说话，只听见远处楼梯间传来的脚步声。")
    return "\n\n".join((para * repeat) for _ in range(paragraphs))


def _book_list_answer():
    lines = []
    for i in range(1, 15):
        lines.append(f"{i}.《书名{i}》一个短推荐。")
    return "\n".join(lines)


def _aphorism_dump_answer():
    line = "白月光的杀伤力，是多年以后你仍然会想起那天。"
    return "\n".join(line for _ in range(40))


class TopicRadarParsingTest(unittest.TestCase):
    def test_parse_rate_ratio(self):
        from core import topic_radar as tr
        self.assertEqual(tr.parse_rate_ratio("0.00%"), 0.0)
        self.assertAlmostEqual(tr.parse_rate_ratio("120.5%"), 1.205)
        self.assertEqual(tr.parse_rate_ratio(0.5), 0.5)
        self.assertEqual(tr.parse_rate_ratio("0.5"), 0.5)
        self.assertIsNone(tr.parse_rate_ratio(None))
        self.assertIsNone(tr.parse_rate_ratio(""))
        self.assertIsNone(tr.parse_rate_ratio("abc"))
        self.assertIsNone(tr.parse_rate_ratio(float("nan")))
        self.assertIsNone(tr.parse_rate_ratio(True))

    def test_merge_groups_by_canonical_qid_and_keeps_periods_separate(self):
        from core import topic_radar as tr
        entries = [
            {"question_id": 123, "pool": "hot", "period": "hour",
             "title": "悬疑故事题", "new_pv": 500, "new_upvote_num": 10,
             "answer_num": 80, "new_answer_num": 3},
            {"question_id": "https://www.zhihu.com/question/123",
             "pool": "hot", "period": "day", "title": "悬疑故事题",
             "new_pv": 4000, "new_upvote_num": 40, "pv_incr_rate": "120.5%",
             "answer_num": 80, "new_answer_num": 8,
             "have_answer": False},
            {"question_id": "123", "pool": "recommend",
             "title": "悬疑故事题", "followers": 12000, "answers": 80,
             "hot_label_type": 0},
        ]
        records = tr.merge_radar_observations(entries)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["qid"], "123")
        self.assertEqual(rec["href"], "https://www.zhihu.com/question/123")
        self.assertEqual(rec["obs_hour"]["new_pv"], 500)
        self.assertEqual(rec["obs_day"]["new_pv"], 4000)
        self.assertAlmostEqual(rec["obs_day"]["pv_incr_rate"], 1.205)
        self.assertIsNone(rec["obs_week"])
        self.assertIsNone(rec["obs_potential"])
        self.assertEqual(rec["obs_recommend"]["followers"], 12000)
        self.assertEqual(rec["followers"], 12000)
        self.assertEqual(rec["answers"], 80)
        self.assertTrue(rec["is_hot"])  # hot 池天然热
        self.assertFalse(rec["have_answer"])

    def test_missing_metrics_stay_none_and_have_answer_strict_true(self):
        from core import topic_radar as tr
        records = tr.merge_radar_observations([
            {"qid": "9", "pool": "hot", "period": "day",
             "title": "题", "have_answer": 1},
            {"qid": "9", "pool": "recommend", "title": "题",
             "have_answer": "true"},
            {"qid": "10", "pool": "recommend", "title": "题二",
             "followers": 100, "answers": 50, "have_answer": True},
            {"qid": "11", "pool": "recommend", "title": "题三",
             "fetch_error": True},
        ])
        by_qid = {r["qid"]: r for r in records}
        # 非严格布尔 True 不算已回答
        self.assertFalse(by_qid["9"]["have_answer"])
        self.assertTrue(by_qid["10"]["have_answer"])
        self.assertIsNone(by_qid["9"]["obs_day"]["new_pv"])
        self.assertIsNone(by_qid["9"]["obs_day"]["new_upvote_num"])
        self.assertIsNone(by_qid["9"]["obs_day"]["pv_incr_rate"])
        self.assertFalse(by_qid["11"]["is_hot"])
        self.assertIsNone(by_qid["11"]["obs_recommend"]["followers"])

    def test_is_hot_from_label_type_or_potential(self):
        from core import topic_radar as tr
        records = tr.merge_radar_observations([
            {"qid": "21", "pool": "recommend", "title": "a",
             "hot_label_type": 2},
            {"qid": "22", "pool": "potential", "period": "day",
             "title": "b", "new_pv": 100},
            {"qid": "23", "pool": "recommend", "title": "c",
             "hot_label_type": 0},
        ])
        by_qid = {r["qid"]: r for r in records}
        self.assertTrue(by_qid["21"]["is_hot"])
        self.assertTrue(by_qid["22"]["is_hot"])
        self.assertFalse(by_qid["23"]["is_hot"])

    def test_normalized_daily_pv_scales_and_confidence(self):
        from core import topic_radar as tr
        day = tr.merge_radar_observations([
            {"qid": "1", "pool": "hot", "period": "day", "title": "a",
             "new_pv": 7000}])[0]
        week = tr.merge_radar_observations([
            {"qid": "1", "pool": "hot", "period": "week", "title": "a",
             "new_pv": 7000}])[0]
        hour = tr.merge_radar_observations([
            {"qid": "1", "pool": "hot", "period": "hour", "title": "a",
             "new_pv": 10000}])[0]
        self.assertEqual(tr._normalized_daily_pv(day), (7000.0, 1.0, "day"))
        self.assertEqual(tr._normalized_daily_pv(week), (1000.0, 0.85, "week"))
        self.assertEqual(tr._normalized_daily_pv(hour)[0], 80000.0)  # 封顶
        self.assertEqual(tr._normalized_daily_pv(hour)[1], 0.90)
        none_rec = tr.merge_radar_observations([
            {"qid": "2", "pool": "recommend", "title": "b",
             "followers": 100, "answers": 10}])[0]
        self.assertEqual(tr._normalized_daily_pv(none_rec), (None, 0.0, None))

    def test_opportunity_score_bounds_and_recommend_cap(self):
        from core import topic_radar as tr
        rec = tr.merge_radar_observations([
            {"qid": "1", "pool": "hot", "period": "day", "title": "a",
             "new_pv": 50000, "new_upvote_num": 500, "answer_num": 50,
             "new_answer_num": 5, "pv_incr_rate": "120%"},
        ])[0]
        hour_rec = tr.merge_radar_observations([
            {"qid": "2", "pool": "hot", "period": "hour", "title": "b",
             "new_pv": 3000, "new_upvote_num": 200, "answer_num": 80,
             "new_answer_num": 5},
        ])[0]
        hot_live = tr.compute_opportunity_score(rec, pool_daily_pvs=[50000.0])
        self.assertGreaterEqual(hot_live, 5.0)
        self.assertLessEqual(hot_live, 100.0)
        self.assertGreater(hot_live, 62.0)  # 真正升温的实时题能压过推荐位上限
        self.assertGreater(tr.compute_opportunity_score(hour_rec), 5.0)

        for followers, answers in ((0, 100000), (10 ** 7, 0),
                                   (500000, 10), (3000, 30)):
            for is_hot in (False, True):
                rec_only = tr.merge_radar_observations([
                    {"qid": "9", "pool": "recommend", "title": "r",
                     "followers": followers, "answers": answers,
                     "hot_label_type": 1 if is_hot else 0}])[0]
                score = tr.compute_opportunity_score(rec_only)
                self.assertGreaterEqual(score, 5.0)
                self.assertLessEqual(score, 62.0)
                if not is_hot:
                    self.assertLessEqual(score, 58.0)
                self.assertLess(score, hot_live)

    def test_hour_day_never_compared_on_raw_scale(self):
        from core import topic_radar as tr
        day = tr.merge_radar_observations([
            {"qid": "1", "pool": "hot", "period": "day", "title": "a",
             "new_pv": 1000, "answer_num": 10}])[0]
        hour = tr.merge_radar_observations([
            {"qid": "2", "pool": "hot", "period": "hour", "title": "b",
             "new_pv": 1000, "answer_num": 10}])[0]
        s_day = tr.compute_opportunity_score(day)
        s_hour = tr.compute_opportunity_score(hour)
        self.assertGreater(s_hour, s_day)

    def test_competition_penalty_and_low_competition_bonus(self):
        from core import topic_radar as tr
        base = {"pool": "hot", "period": "day", "new_pv": 2500,
                "new_upvote_num": 20, "new_answer_num": 1}
        low = tr.merge_radar_observations([
            dict(base, qid="1", title="a", answer_num=50)])[0]
        high = tr.merge_radar_observations([
            dict(base, qid="2", title="b", answer_num=4000)])[0]
        self.assertGreater(tr.compute_opportunity_score(low),
                           tr.compute_opportunity_score(high))

    def test_micro_story_title_explicit_bounds_first(self):
        from core import topic_radar as tr
        self.assertFalse(tr.is_micro_story_title("写一篇不超过5000字的小说"))
        self.assertFalse(tr.is_micro_story_title("写一篇5000字以内的故事"))
        self.assertTrue(tr.is_micro_story_title("写一篇800字以内的故事"))
        self.assertTrue(tr.is_micro_story_title("以窗外为开头写个微小说"))
        self.assertTrue(tr.is_micro_story_title("用一句话写故事"))
        self.assertTrue(tr.is_micro_story_title("接龙续写一个故事"))
        self.assertFalse(tr.is_micro_story_title("有没有好看的悬疑故事？"))

    def test_narrative_reference_gate(self):
        from core import topic_radar as tr
        ok, reason = tr.is_narrative_story_reference("太短了", min_chars=1200)
        self.assertFalse(ok)
        self.assertTrue(reason)

        ok, reason = tr.is_narrative_story_reference(
            _book_list_answer(), min_chars=120)
        self.assertFalse(ok)
        self.assertIn("book", reason)

        ok, reason = tr.is_narrative_story_reference(
            _aphorism_dump_answer(), min_chars=120)
        self.assertFalse(ok)

        ok, reason = tr.is_narrative_story_reference(
            _narrative_answer(), min_chars=1200)
        self.assertTrue(ok, reason)


class _Resp:
    def __init__(self, payload=None, *, ok=True, status=200, raise_json=False):
        self._payload = payload
        self.ok = ok
        self.status = status
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("bad json")
        return self._payload


class _FakeRequest:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.handler(url)


class _FakeCtx:
    def __init__(self, handler):
        self.request = _FakeRequest(handler)


class _FakeBrowser:
    def __init__(self, handler):
        self.context = _FakeCtx(handler)


class TopicRadarFetchTest(unittest.TestCase):
    def setUp(self):
        from core import topic_radar as tr
        tr.clear_cache()
        self.addCleanup(tr.clear_cache)

    def _handler(self, url):
        if "rank/hot" in url and "period=day" in url and "offset=0" in url:
            return _Resp({"data": [
                {"question_id": 101, "title": "有没有让人泪目的悬疑故事",
                 "new_pv": 5000, "new_upvote_num": 80, "answer_num": 100,
                 "new_answer_num": 4},
                {"question_id": 102, "title": "已回答过的故事",
                 "new_pv": 9000, "have_answer": True},
            ]})
        if "rank/potential" in url:
            return _Resp({"data": [
                {"question_id": 103, "title": "潜力榜里的古代故事",
                 "new_pv": 3000, "answer_num": 20},
            ]})
        if "author_related/recommend" in url and "offset=0" in url:
            return _Resp({"data": [
                {"question_id": 104, "title": "推荐位里的甜文故事",
                 "followers": 12000, "answers": 300},
            ]})
        return _Resp({"data": []})

    def test_fetch_endpoints_headers_cache_avoid_and_have_answer(self):
        from core import topic_radar as tr
        browser = _FakeBrowser(self._handler)
        cands = tr.fetch_radar_candidates(
            browser, avoid={"https://www.zhihu.com/question/104"})
        by_qid = {c["qid"]: c for c in cands}
        self.assertIn("101", by_qid)
        self.assertIn("103", by_qid)
        self.assertNotIn("102", by_qid)   # have_answer 严格 True 跳过
        self.assertNotIn("104", by_qid)   # avoid 过滤
        self.assertEqual(by_qid["101"]["radar_source"], "hot")
        self.assertEqual(by_qid["103"]["radar_source"], "potential")
        # 10 个端点（day3 + hour2 + week2 + potential1 + recommend2）
        urls = [url for url, _kw in browser.context.request.calls]
        self.assertEqual(len(urls), 10)
        for _url, kw in browser.context.request.calls:
            self.assertEqual(kw.get("timeout"), 8000)
            self.assertEqual(kw["headers"]["Referer"],
                             "https://www.zhihu.com/creator")
            self.assertIn("application/json", kw["headers"]["Accept"])
        self.assertTrue(any("domain=1000031" in u for u in urls))
        self.assertTrue(any("offset=40" in u for u in urls))

        calls_after_first = len(browser.context.request.calls)
        # TTL 缓存：第二次不再请求
        tr.fetch_radar_candidates(browser)
        self.assertEqual(len(browser.context.request.calls), calls_after_first)
        # force_refresh 或 clear_cache 后重新请求
        tr.fetch_radar_candidates(browser, force_refresh=True)
        self.assertEqual(len(browser.context.request.calls),
                         calls_after_first * 2)
        tr.clear_cache()
        tr.fetch_radar_candidates(browser)
        self.assertEqual(len(browser.context.request.calls),
                         calls_after_first * 3)

    def test_fetch_is_non_fatal_on_bad_responses(self):
        from core import topic_radar as tr
        for handler in (
                lambda url: _Resp(None, ok=False),
                lambda url: _Resp({"data": "not-list"}),
                lambda url: _Resp(["not-dict"]),
                lambda url: _Resp(raise_json=True),
        ):
            tr.clear_cache()
            self.assertEqual(
                tr.fetch_radar_candidates(_FakeBrowser(handler)), [])
        # 缺 context/request 的浏览器也不崩
        self.assertEqual(tr.fetch_radar_candidates(object()), [])


class TopicLedgerV62Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self.tmp.name)
        self.ledger = self.tmp_path / "published_topics.jsonl"
        self._patch = mock.patch(
            "core.topic_ledger._ledger_path", lambda: self.ledger)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmp.cleanup()

    def test_canonical_qid_and_is_published(self):
        from core import topic_ledger as tl
        self.assertEqual(tl.canonical_qid("https://www.zhihu.com/question/123/answer/456"), "123")
        self.assertEqual(tl.canonical_qid(" 456 "), "456")
        self.assertEqual(tl.canonical_qid("nope"), "")
        tl.record("https://www.zhihu.com/question/777", "题",
                  {"q_new_pv": 500, "q_daily_pv": 12000.5,
                   "q_opportunity_score": 88.8, "q_source_pool": "hot",
                   "q_new_answers": 3})
        self.assertTrue(tl.is_published("777"))
        self.assertTrue(tl.is_published("https://www.zhihu.com/question/777/answer/9"))
        self.assertFalse(tl.is_published("888"))
        self.assertFalse(tl.is_published(""))
        rec = json.loads(self.ledger.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(rec["q_new_pv"], "500")
        self.assertEqual(rec["q_daily_pv"], "12000.5")
        self.assertEqual(rec["q_opportunity_score"], "88.8")
        self.assertEqual(rec["q_source_pool"], "hot")
        self.assertEqual(rec["q_new_answers"], "3")
        # 原接口保持兼容
        self.assertEqual(tl.load_seen_urls(),
                         {"https://www.zhihu.com/question/777"})


class BrowserUtilsV62Test(unittest.TestCase):
    def test_recommend_js_war_regex_and_icon_badges(self):
        from applications.zhihu_story import browser_utils as bu
        js = bu._RECOMMEND_QUESTIONS_JS
        self.assertIn('img[src*="hot"]', js)
        self.assertIn('img[alt*="热"]', js)
        self.assertIn('HotBadge', js)
        self.assertIn('hotTag', js)
        # 万前可带空白且被一并纳入捕获组
        self.assertIn(r"([\d.,]+\s*万?)\s*关注", js)
        self.assertEqual(js.count("{"), js.count("}"))
        self.assertEqual(js.count("("), js.count(")"))
        for anchor in ("match(/\\/question\\/(\\d+)/)", "TopstoryItem",
                       "ToolsQuestion", "followers", "answers", "回答",
                       "关注", "is_hot", "飙升", "火爆", "热门",
                       "title.slice(0, 120)"):
            self.assertIn(anchor, js)
        # 1.2 万关注 → 乘 1e4（万随捕获组进入 s）
        self.assertIn("s.includes('万')", js)

    def test_scroll_does_not_revive_answered_or_micro_topics(self):
        from config import story
        from core import topic_selector, topic_ledger
        from workflows.zhihu import ZhihuWorkflow
        browser = mock.Mock()
        browser.get_recommend_questions.return_value = [
            {"qid": "33", "title": "用一句话写一个恐怖故事"},
            {"qid": "22", "title": "候选"},
            {"qid": "22", "title": "已答", "have_answer": True},
            {"qid": "11", "title": "软冷却也已答", "have_answer": True},
        ]
        recalled = {"live": [{"qid": "11"}], "soft_cooled_qids": {"11"}}
        with mock.patch.object(topic_selector, "recall_candidates", return_value=recalled), \
                mock.patch.object(topic_ledger, "is_published", return_value=False), \
                mock.patch.multiple(story, MICRO_STORY_AUTO_SKIP=True, MAX_SELECT_SCREENS=2):
            with self.assertRaisesRegex(RuntimeError, "未发现可用新候选"):
                ZhihuWorkflow()._select_batch(browser)
        self.assertEqual(browser.scroll_feed.call_count, 2)
        browser.open_new_page.assert_not_called()

    def test_parallel_verification_uses_shared_selector(self):
        from workflows.zhihu import ZhihuWorkflow
        wf = ZhihuWorkflow()
        auto_src = inspect.getsource(wf._extract_auto_parallel)
        from workflows.topic_material import verify_material
        self.assertIn("verify_material", auto_src)
        self.assertIn("verify_question_answers", inspect.getsource(verify_material))
        self.assertIn("select_best_verified", auto_src)
        self.assertIn("record_topic_decision", auto_src)


class WorkflowRadarV62Test(unittest.TestCase):
    def setUp(self):
        from workflows.zhihu import ZhihuWorkflow
        self.wf = ZhihuWorkflow()

    def _radar_candidate(self, qid, title, score, **extra):
        q = {"title": title,
             "href": f"https://www.zhihu.com/question/{qid}",
             "qid": str(qid), "followers": 1000, "answers": 50,
             "is_hot": True, "radar_source": "hot",
             "daily_pv": 5000, "new_pv": 5000, "opportunity_score": score,
             "new_upvote_num": 20, "new_answer_num": 2}
        q.update(extra)
        return q

    def _call_select(self, radar_candidates, *, source="recommend",
                     micro_skip=True, avoid=None, count=2):
        browser = mock.Mock()
        browser.get_recommend_questions.return_value = []
        with mock.patch("core.topic_radar.fetch_radar_candidates",
                        return_value=radar_candidates) as fetch, \
                mock.patch("core.topic_selector.fetch_author_pool_candidates",
                           return_value=[]), \
                mock.patch("core.topic_ledger.is_published",
                           return_value=False), \
                mock.patch("config.story.QUESTION_SOURCE", source), \
                mock.patch("config.story.ENABLE_STORY_FILTER", True), \
                mock.patch("config.story.MICRO_STORY_AUTO_SKIP", micro_skip,
                           create=True), \
                mock.patch("config.story.TOPIC_RADAR_HOT_ENABLE", True,
                           create=True), \
                mock.patch.object(self.wf, "_scan_recommend",
                                  return_value=([], [], [])):
            result = self.wf._select_batch(browser, avoid=avoid, count=count)
        return result, fetch

    def test_select_batch_radar_sorted_filtered_and_sliced(self):
        cands = [
            self._radar_candidate(1, "有没有让人泪目的悬疑故事", 50, daily_pv=6000, daily_new_answers=3),
            self._radar_candidate(2, "写个微小说故事", 99, daily_pv=90000, daily_new_answers=0),
            self._radar_candidate(3, "被排除的故事", 98, daily_pv=80000, daily_new_answers=0),
            self._radar_candidate(4, "古代甜文故事", 90, daily_pv=20000, daily_new_answers=3),
        ]
        result, fetch = self._call_select(
            cands, avoid={"https://www.zhihu.com/question/3"}, count=2)
        fetch.assert_called_once()
        # 微故事被跳过；按机会分 S 降序；取前 2
        self.assertEqual([q["qid"] for q in result], ["4", "1"])
        self.assertGreater(result[0]["opportunity_s"], result[1]["opportunity_s"])

    def test_select_batch_does_not_distort_radar_with_genre_multiplier(self):
        cands = [
            self._radar_candidate(1, "有没有让人泪目的悬疑故事", 50, daily_pv=6000, daily_new_answers=3),
            self._radar_candidate(2, "古代甜文故事", 80, daily_pv=18000, daily_new_answers=3),
        ]
        result, _fetch = self._call_select(cands, count=2)
        self.assertEqual(result[0]["qid"], "2")
        self.assertEqual(result[0]["opportunity_s"], 9000.0)

    def test_ledger_published_filtered(self):
        cands = [self._radar_candidate(1, "有没有让人泪目的悬疑故事", 50)]
        browser = mock.Mock()
        browser.get_recommend_questions.return_value = []
        with mock.patch("core.topic_radar.fetch_radar_candidates",
                        return_value=cands), \
                mock.patch("core.topic_selector.fetch_author_pool_candidates",
                           return_value=[]), \
                mock.patch("core.topic_ledger.is_published",
                           return_value=True), \
                mock.patch("config.story.QUESTION_SOURCE", "recommend"), \
                mock.patch("config.story.ENABLE_STORY_FILTER", False), \
                mock.patch.object(self.wf, "_scan_recommend",
                                  return_value=([], [], [])):
            # 雷达与 DOM 候选均已发布 → 无可用候选抛出 RuntimeError
            with self.assertRaises(RuntimeError):
                self.wf._select_batch(browser, count=1)

    def test_custom_and_invited_never_use_radar(self):
        for source in ("custom", "invited"):
            cards = [{"title": "有没有让人泪目的悬疑故事",
                      "href": "https://www.zhihu.com/question/9",
                      "is_hot": False, "score": 100,
                      "followers": 10, "answers": 2}]
            with mock.patch("core.topic_radar.fetch_radar_candidates",
                            side_effect=AssertionError("不应调用雷达")) as fetch, \
                    mock.patch("core.topic_ledger.is_published",
                               return_value=False), \
                    mock.patch("config.story.QUESTION_SOURCE", source), \
                    mock.patch("config.story.ENABLE_STORY_FILTER", False), \
                    mock.patch.object(self.wf, "_scan_recommend",
                                      return_value=(cards, [], cards)), \
                    mock.patch.object(self.wf, "_dom_score",
                                      return_value=100):
                result = self.wf._select_batch(mock.Mock(), count=1)
            fetch.assert_not_called()
            self.assertEqual(result[0]["href"], cards[0]["href"])

    def test_radar_empty_falls_back_to_dom_scan(self):
        cards = [{"title": "有没有让人泪目的悬疑故事",
                  "href": "https://www.zhihu.com/question/9",
                  "is_hot": True, "score": 100, "followers": 10,
                  "answers": 2}]
        with mock.patch("core.topic_radar.fetch_radar_candidates",
                        return_value=[]), \
                mock.patch("core.topic_selector.fetch_author_pool_candidates",
                           return_value=[]), \
                mock.patch("core.topic_ledger.is_published",
                           return_value=False), \
                mock.patch("config.story.QUESTION_SOURCE", "recommend"), \
                mock.patch("config.story.ENABLE_STORY_FILTER", False), \
                mock.patch.object(self.wf, "_scan_recommend",
                                  return_value=(cards, cards, [])) as scan:
            result = self.wf._select_batch(mock.Mock(), count=1)
        scan.assert_called_once()
        self.assertEqual(result[0]["href"], cards[0]["href"])

    def _run_extract(self, candidates, results, *, story_filter=True,
                     min_length=100, min_likes=0):
        browser = mock.Mock()
        attempted = set()
        with tempfile.TemporaryDirectory() as tmp:
            decisions_fp = pathlib.Path(tmp) / "topic_decisions.jsonl"
            authors_fp = pathlib.Path(tmp) / "story_authors.json"
            ledger_fp = pathlib.Path(tmp) / "published_topics.jsonl"
            with mock.patch("core.topic_selector._decisions_path", lambda: decisions_fp), \
                    mock.patch("core.topic_selector._authors_path", lambda: authors_fp), \
                    mock.patch("core.topic_ledger._ledger_path", lambda: ledger_fp), \
                    mock.patch("config.story.MIN_ANSWER_LENGTH", min_length), \
                    mock.patch("config.story.MATERIAL_MIN_LIKES", min_likes), \
                    mock.patch("config.story.ENABLE_STORY_FILTER", story_filter), \
                    mock.patch("config.story.ENABLE_MATERIAL_LIKES_GATE", min_likes > 0), \
                    mock.patch.object(self.wf, "_select_batch",
                                      return_value=candidates), \
                    mock.patch.object(self.wf, "_extract_batch_parallel",
                                      return_value=results), \
                    mock.patch.object(self.wf, "_remember_topic"):
                out = self.wf._extract_auto_parallel(browser, attempted)
        return out, attempted

    def test_extract_auto_parallel_radar_fail_closed_narrative_gate(self):
        narrative_q = self._radar_candidate(1, "悬疑故事一", 70)
        aphorism_q = self._radar_candidate(2, "悬疑故事二", 95)
        results = [
            {"q": narrative_q, "title": narrative_q["title"],
             "topics": ["悬疑故事"],
             "can_answer": True,
             "answer": _narrative_answer(), "footer": {"likes": 10}},
            {"q": aphorism_q, "title": aphorism_q["title"],
             "topics": ["悬疑故事"],
             "can_answer": True,
             "answer": _aphorism_dump_answer(), "footer": {"likes": 9999}},
        ]
        out, attempted = self._run_extract(
            [narrative_q, aphorism_q], results)
        self.assertIsNotNone(out)
        title, answer, footer, url, rejects = out
        self.assertEqual(title, narrative_q["title"])
        self.assertEqual(url, narrative_q["href"])
        self.assertGreaterEqual(rejects, 1)  # 金句堆叠被拒
        self.assertIn(narrative_q["href"], attempted)
        self.assertIn(aphorism_q["href"], attempted)

    def test_extract_auto_parallel_radar_all_rejected_never_falls_back(self):
        q1 = self._radar_candidate(1, "悬疑故事一", 70)
        q2 = self._radar_candidate(2, "悬疑故事二", 95)
        results = [
            {"q": q1, "title": q1["title"], "topics": ["悬疑故事"], "can_answer": True,
             "answer": _book_list_answer(), "footer": {"likes": 10}},
            {"q": q2, "title": q2["title"], "topics": ["悬疑故事"], "can_answer": True,
             "answer": _aphorism_dump_answer(), "footer": {"likes": 9999}},
        ]
        out, _attempted = self._run_extract([q1, q2], results)
        self.assertIsNone(out[0])
        self.assertGreaterEqual(out[1], 2)

    def test_extract_auto_parallel_dom_legacy_keeps_likes_sort(self):
        q1 = {"title": "故事A", "href": "https://www.zhihu.com/question/1", "score": 1}
        q2 = {"title": "故事B", "href": "https://www.zhihu.com/question/2", "score": 2}
        results = [
            {"q": q1, "title": "故事A", "topics": ["故事"], "can_answer": True,
             "answer": "短参考" * 30, "footer": {"likes": 10}},
            {"q": q2, "title": "故事B", "topics": ["故事"], "can_answer": True,
             "answer": "短参考" * 30, "footer": {"likes": 80}},
        ]
        out, _attempted = self._run_extract(
            [q1, q2], results, story_filter=False, min_length=10)
        self.assertEqual(out[0], "故事B")

    def test_select_batch_has_empty_round_guard_anchor(self):
        src = inspect.getsource(self.wf.collect_materials_batch)
        self.assertIn("empty_rounds >= 8", src)
        self.assertIn("empty_rounds < 8", src)

    def test_remember_topic_records_radar_fields(self):
        q = self._radar_candidate(1, "悬疑故事", 88.8,
                                  new_pv=6000, daily_pv=6000,
                                  new_answer_num=3)
        self.wf._remember_topic(q)
        meta = self.wf.last_topic_meta
        self.assertEqual(meta["q_new_pv"], 6000)
        self.assertEqual(meta["q_daily_pv"], 6000)
        self.assertEqual(meta["q_opportunity_score"], 88.8)
        self.assertEqual(meta["q_source_pool"], "hot")
        self.assertEqual(meta["q_new_answers"], 3)


class StoryScoringHintV62Test(unittest.TestCase):
    def _screen(self, candidates, reply):
        import story_scoring
        captured = {}

        def fake_call(prompt, **kwargs):
            captured["prompt"] = prompt
            return reply, 1.0, None

        with mock.patch("config.LLM_MODE", "api"), \
                mock.patch("story_scoring.resolve_kb_llm_config",
                           return_value=("k", "u", "m", {})), \
                mock.patch("story_scoring.call_llm_non_streaming",
                           side_effect=fake_call):
            out = story_scoring.screen_question_pool(candidates)
        return out, captured

    def test_traffic_hint_appended_without_mutating_candidate_text(self):
        cand = {"index": 1, "title": "悬疑故事",
                "answer": "参考正文", "daily_pv": 12345,
                "answers": 77, "opportunity_score": 88.5}
        reply = '{"items":[{"index":1,"keep":true,"score":8}],"best_index":1}'
        out, captured = self._screen([cand], reply)
        self.assertEqual(len(out), 1)
        self.assertIn("[热度信号：日增阅读 12345 | 回答数 77 | 机会分 88.5]",
                      captured["prompt"])
        self.assertEqual(cand["title"], "悬疑故事")
        self.assertEqual(cand["answer"], "参考正文")
        self.assertNotIn("热度信号", cand["title"] + cand["answer"])

    def test_candidate_without_radar_fields_is_identical(self):
        cands = [{"index": 1, "title": "悬疑故事", "answer": "参考正文"}]
        reply = '{"items":[{"index":1,"keep":true,"score":8}],"best_index":1}'
        _out, captured = self._screen(cands, reply)
        self.assertIn("[1] 问题：悬疑故事\n回答摘要：参考正文", captured["prompt"])
        self.assertNotIn("热度信号", captured["prompt"])


class PublishOrderV62Test(unittest.TestCase):
    def setUp(self):
        self._sleep = mock.patch("time.sleep")
        self._sleep.start()

    def tearDown(self):
        self._sleep.stop()

    def _browser(self):
        from applications.zhihu_story.browser_write import WriteActionsMixin

        class _Page:
            url = "https://www.zhihu.com/creator/manage/creation/draft"

            def goto(self, *a, **k):
                pass

            def on(self, *a, **k):
                pass

            def remove_listener(self, *a, **k):
                pass

        class _B(WriteActionsMixin):
            def __init__(self):
                self.page = _Page()
                self.cards = [
                    {"index": 0, "qid": "111", "title": "最新篇",
                     "href": "https://www.zhihu.com/question/111#write"},
                    {"index": 1, "qid": "222", "title": "中间篇",
                     "href": "https://www.zhihu.com/question/222#write"},
                    {"index": 2, "qid": "333", "title": "最旧篇",
                     "href": "https://www.zhihu.com/question/333#write"},
                ]
                self.target_hrefs = []

            def list_draft_cards(self):
                return self.cards

            def _safe_evaluate(self, js, *args, **kwargs):
                if js is WriteActionsMixin._PUBLISH_BTN_JS:
                    return {"text": "发布回答", "cls": "primary",
                            "disabled": False}
                return True

            def _arm_publish_watch(self):
                return {}

            def _disarm_publish_watch(self, watch):
                pass

        b = _B()
        orig_goto = b.page.goto

        def goto(url, *a, **k):
            b.target_hrefs.append(url)
            return orig_goto(url, *a, **k)

        b.page.goto = goto
        return b

    def test_default_is_oldest_and_newest_first_selects_card_zero(self):
        b = self._browser()
        r = b.publish_draft(dry_run=True)
        self.assertEqual(r["qid"], "333")
        self.assertIn("将发最旧的一篇", r["detail"])
        self.assertIn("草稿箱 3 篇", r["detail"])

        b2 = self._browser()
        r2 = b2.publish_draft(dry_run=True, order="newest_first")
        self.assertEqual(r2["qid"], "111")
        self.assertIn("将发最新的一篇", r2["detail"])

    def test_empty_or_none_order_falls_back_and_invalid_raises(self):
        for value in ("", None, "  "):
            b = self._browser()
            r = b.publish_draft(dry_run=True, order=value)
            self.assertEqual(r["qid"], "333")
        with self.assertRaises(ValueError):
            self._browser().publish_draft(dry_run=True, order="random_order")
        with self.assertRaises(ValueError):
            self._browser().publish_draft(dry_run=True, order=123)

    def test_executor_forwards_order(self):
        from automation import executor

        class _ExecBrowser:
            instances = []

            def __init__(self, headless=False):
                self.headless = headless
                self.page = object()
                self.kw = {}
                self.closed = False
                _ExecBrowser.instances.append(self)

            def start(self):
                pass

            def close(self):
                self.closed = True

            def publish_draft(self, qid="", verify_timeout=90, progress=None,
                              dry_run=False, order="oldest_first", **kw):
                self.kw = {"qid": qid, "dry_run": dry_run, "order": order}
                return {"ok": True, "qid": "111", "title": "最新篇",
                        "url": "u", "detail": "ok"}

        with mock.patch("applications.zhihu_story.browser_adapter.ZhihuBrowser",
                        _ExecBrowser), \
                mock.patch("workflows.browser_tasks.browser_busy", lambda: []), \
                mock.patch("web_drivers.browser_pool.profile_in_use",
                           return_value=False), \
                mock.patch("core.evolution.record_publication"), \
                mock.patch("config.story.PUBLISH_DRAFT_ORDER",
                           "newest_first", create=True):
            executor.execute({"type": "publish_drafts", "params": {}})
            self.assertEqual(_ExecBrowser.instances[-1].kw["order"],
                             "newest_first")
            executor.execute({"type": "publish_drafts",
                              "params": {"order": "oldest_first"}})
            self.assertEqual(_ExecBrowser.instances[-1].kw["order"],
                             "oldest_first")

    def test_model_default_and_ui_label(self):
        from automation.model import TASK_TYPES, normalize_plan
        self.assertEqual(TASK_TYPES["publish_drafts"]["params"]["order"],
                         "newest_first")
        plan = normalize_plan({})
        self.assertEqual(plan["tasks"]["publish_drafts"]["params"]["order"],
                         "newest_first")
        js = pathlib.Path("webui/static/automation.js").read_text(
            encoding="utf-8")
        self.assertIn("最早保存的合格稿先公开", js)
        self.assertNotIn('params.order === "newest_first"', js)
        self.assertEqual(normalize_plan({"schedule_mode": "independent"})["tasks"]
                         ["publish_drafts"]["params"]["order"], "oldest_first")


class _FunnelResp:
    def __init__(self, payload=None, ok=True, status=200, bad_json=False):
        self._payload = payload
        self.ok = ok
        self.status = status
        self._bad_json = bad_json

    def json(self):
        if self._bad_json:
            raise ValueError("broken")
        return self._payload


class FunnelV62Test(unittest.TestCase):
    def test_fetch_realtime_funnel_extracts_fields_and_preserves_zero(self):
        from workflows.creator import published
        url_calls = []

        def get(url, timeout=None):
            url_calls.append((url, timeout))
            return _FunnelResp({"data": [
                {"aid": "a1", "show": 1000, "pv": 250, "upvote": 10,
                 "new_follow_uv": 0, "positive_interact_rate": "3.5%"},
                {"aid": "a2", "show": 0, "pv": 0, "upvote": 0,
                 "new_follow_uv": None, "positive_interact_rate": None},
            ]})

        browser = mock.Mock()
        browser.context.request.get = get
        out = published._fetch_realtime_funnel(browser)
        self.assertEqual(set(out), {"a1", "a2"})
        a1 = out["a1"]
        self.assertEqual(a1["impressions"], 1000)
        self.assertEqual(a1["pv"], 250)
        self.assertEqual(a1["upvotes"], 10)
        self.assertEqual(a1["new_follows"], 0)
        self.assertAlmostEqual(a1["positive_interact_rate"], 0.035)
        self.assertEqual(a1["ctr"], 0.25)
        self.assertEqual(a1["upvote_rate"], 0.04)
        self.assertTrue(a1["observed_at"])
        a2 = out["a2"]
        self.assertEqual(a2["impressions"], 0)
        self.assertEqual(a2["pv"], 0)
        self.assertEqual(a2["new_follows"], None)
        self.assertIsNone(a2["ctr"])
        self.assertIsNone(a2["upvote_rate"])
        self.assertIsNone(a2["positive_interact_rate"])
        self.assertEqual(url_calls[0][1], 8000)
        self.assertIn("type=answer&offset=0&limit=20", url_calls[0][0])

    def test_fetch_realtime_funnel_paginates_and_stops_on_repeat_or_bad(self):
        from workflows.creator import published
        calls = []

        def paged_get(url, timeout=None):
            calls.append(url)
            if "offset=0" in url:
                return _FunnelResp({"data": [
                    {"aid": f"p{i}", "show": 10, "pv": 5, "upvote": 1,
                     "new_follow_uv": 0}
                    for i in range(20)]})
            return _FunnelResp({"data": [
                {"aid": "last", "show": 10, "pv": 5, "upvote": 1,
                 "new_follow_uv": 0}]})

        browser = mock.Mock()
        browser.context.request.get = paged_get
        out = published._fetch_realtime_funnel(browser, max_pages=5)
        self.assertEqual(len(out), 21)
        self.assertEqual(len(calls), 2)

        # 重复页（API 忽略 offset）干净停止，不刷满 max_pages
        repeated_calls = []

        def repeated_get(url, timeout=None):
            repeated_calls.append(url)
            return _FunnelResp({"data": [
                {"aid": f"r{i}", "show": 10, "pv": 5, "upvote": 1,
                 "new_follow_uv": 0} for i in range(20)]})

        browser.context.request.get = repeated_get
        out2 = published._fetch_realtime_funnel(browser, max_pages=5)
        self.assertEqual(len(out2), 20)
        self.assertEqual(len(repeated_calls), 2)

    def test_fetch_realtime_funnel_safe_failures(self):
        from workflows.creator import published
        self.assertEqual(published._fetch_realtime_funnel(object()), {})
        browser = mock.Mock()
        for resp in (_FunnelResp({}, ok=False),
                     _FunnelResp(["bad"]),
                     _FunnelResp({"data": []}),
                     _FunnelResp(bad_json=True),
                     _FunnelResp({"data": "bad"})):
            browser.context.request.get = lambda url, timeout=None, r=resp: r
            self.assertEqual(published._fetch_realtime_funnel(browser), {})

    def test_sidecar_merge_and_load_enrichment(self):
        from workflows.creator import published
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "data"
            root.mkdir()
            (root / "published_answers_2026-11-01.json").write_text(
                json.dumps([{
                    "aid": "a1", "url": "u1", "title": "题",
                    "publish": "2026-11-01 10:00",
                    "metrics": {"阅读": "100", "赞同": "5"},
                }], ensure_ascii=False), encoding="utf-8")
            with mock.patch("workflows.creator._snapshot.data_dir", return_value=root):
                published._merge_funnel_sidecar({"a1": {
                    "impressions": 1000, "pv": 250, "upvotes": 10,
                    "new_follows": 2, "positive_interact_rate": 0.1,
                    "ctr": 0.25, "upvote_rate": 0.04,
                    "observed_at": "2026-11-02T00:00:00+08:00"}})
                published._merge_funnel_sidecar({"a2": {
                    "impressions": 5, "pv": 1, "upvotes": 0,
                    "new_follows": 0, "positive_interact_rate": 0.0,
                    "ctr": 0.2, "upvote_rate": 0.0,
                    "observed_at": "2026-11-02T00:00:00+08:00"}})
                sidecar = json.loads(
                    (root / "state" / "funnel_metrics.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(set(sidecar), {"a1", "a2"})
                d = published.load()
                row = d["rows"][0]
                self.assertEqual(row["impressions"], 1000)
                self.assertEqual(row["ctr"], 0.25)
                self.assertEqual(row["new_follows"], 2)
                self.assertEqual(row["positive_interact_rate"], 0.1)
                self.assertEqual(row["upvote_rate"], 0.04)
                # 原看板字段保持不动
                self.assertEqual(row["reads"], 100)
                self.assertEqual(row["likes"], 5)

    def test_feedback_loop_store_funnel_fields_additively(self):
        from core import feedback_loop as fb
        with tempfile.TemporaryDirectory() as tmp:
            perf = pathlib.Path(tmp) / "story_performance.jsonl"
            with mock.patch.object(fb, "_perf_path", lambda: perf):
                n = fb.attach_snapshot_rows([
                    {"url": "u1", "aid": "a1", "title": "题",
                     "publish_date": "2026-01-01", "reads": 10,
                     "likes": 1, "comments": 0, "collects": 0, "favors": 0,
                     "funnel": {"impressions": 1000, "ctr": 0.25,
                                "new_follows": 3,
                                "positive_interact_rate": 0.1}},
                    {"url": "u2", "aid": "a2", "title": "题2",
                     "publish_date": "2026-01-01", "reads": 9,
                     "likes": 0, "comments": 0, "collects": 0, "favors": 0},
                ], observed="2026-01-02")
                self.assertEqual(n, 2)
                rows = [json.loads(line) for line in
                        perf.read_text(encoding="utf-8").splitlines()]
                by_url = {r["url"]: r for r in rows}
                self.assertEqual(by_url["u1"]["impressions"], 1000)
                self.assertEqual(by_url["u1"]["ctr"], 0.25)
                self.assertEqual(by_url["u1"]["new_follows"], 3)
                self.assertEqual(by_url["u1"]["positive_interact_rate"], 0.1)
                for key in ("impressions", "ctr", "new_follows",
                            "positive_interact_rate"):
                    self.assertNotIn(key, by_url["u2"])
                self.assertTrue(fb.attach_performance(
                    "u3", likes=1, reads=10, aid="a3",
                    funnel={"impressions": 50, "ctr": 0.2,
                            "new_follows": 1,
                            "positive_interact_rate": 0.0}))
                last = json.loads(perf.read_text(encoding="utf-8")
                                  .splitlines()[-1])
                self.assertEqual(last["impressions"], 50)
                self.assertEqual(last["ctr"], 0.2)

    def test_scrape_keeps_raw_mirror_untouched_and_enriches_shallow_copy(self):
        from core import paths
        from workflows.creator import published
        import applications.zhihu_story.browser_adapter as browser_adapter
        from config import story as story_config

        class _Page:
            url = "https://www.zhihu.com/creator/manage/creation/answer"

            def goto(self, *a, **k):
                pass

        class _FakeBrowser:
            payload = [
                {"aid": "a1", "url": "u1", "title": "题一",
                 "publish": "11-01 10:00",
                 "metrics": {"阅读": "100", "赞同": "5"}},
                {"aid": "a2", "url": "u2", "title": "题二",
                 "publish": "11-02 10:00",
                 "metrics": {"阅读": "200", "赞同": "9"}},
            ]
            counts = [2, 2, 2, 2]

            def __init__(self, headless=True):
                self.page = _Page()
                self._i = 0
                self.context = mock.Mock()
                self.context.request.get = self._get

            def start(self):
                pass

            def close(self):
                pass

            def _get(self, url, **kwargs):
                if "realtime/content/list" in url:
                    return _FunnelResp({"data": [
                        {"aid": "a1", "show": 1000, "pv": 250,
                         "upvote": 10, "new_follow_uv": 2,
                         "positive_interact_rate": 0.12}]})
                return _FunnelResp({"id": "acc", "follower_count": 0})

            def _safe_evaluate(self, js, *args, **kwargs):
                if "scrollTo" in js:
                    return True
                if "CreationManage-CreationCard').length" in js:
                    value = self.counts[min(self._i, len(self.counts) - 1)]
                    self._i += 1
                    return value
                if "CreationCardTitle-wrapper" in js:
                    return [dict(r, metrics=dict(r["metrics"]))
                            for r in self.payload]
                return True

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            old_root = paths.DATA_ROOT
            paths.DATA_ROOT = str(root)
            patches = [
                mock.patch("workflows.creator._snapshot.data_dir", return_value=root / "data"),
                mock.patch("workflows.browser_tasks._DASH_REFRESH", {
                    "status": "idle", "progress": "", "count": 0,
                    "pct": None, "error": "", "need_login": False}),
                mock.patch("core.feedback_loop._perf_path",
                           lambda: root / "state" /
                           "story_performance.jsonl"),
                mock.patch.object(browser_adapter, "ZhihuBrowser",
                                  _FakeBrowser),
                mock.patch.object(browser_adapter, "page_needs_login",
                                  return_value=False),
                mock.patch.object(browser_adapter, "_check_cancel"),
                mock.patch.object(published.time, "sleep", lambda s: None),
                mock.patch.object(story_config, "FEEDBACK_LOOP_ENABLE", True),
            ]
            for patcher in patches:
                patcher.start()
            try:
                result = published.refresh_feedback(
                    source="automation", refresh_key="v62-funnel")
                self.assertTrue(result["ok"], result)
                rows = json.loads(
                    pathlib.Path(result["source_file"]).read_text(
                        encoding="utf-8"))
                self.assertEqual(len(rows), 2)
                for row in rows:
                    self.assertNotIn("funnel", row)
                sidecar = json.loads(
                    (root / "data" / "state" / "funnel_metrics.json")
                    .read_text(encoding="utf-8"))
                self.assertEqual(sidecar["a1"]["impressions"], 1000)
                self.assertIn("a1", sidecar)
                perf = [json.loads(line) for line in
                        (root / "state" / "story_performance.jsonl")
                        .read_text(encoding="utf-8").splitlines()]
                by_aid = {r["aid"]: r for r in perf}
                self.assertEqual(by_aid["a1"]["impressions"], 1000)
                self.assertEqual(by_aid["a1"]["ctr"], 0.25)
                self.assertEqual(by_aid["a1"]["new_follows"], 2)
                self.assertEqual(by_aid["a1"]["positive_interact_rate"], 0.12)
                self.assertNotIn("impressions", by_aid["a2"])
                # load 合并旁路字段
                d = published.load()
                row1 = next(r for r in d["rows"] if r["aid"] == "a1")
                self.assertEqual(row1["impressions"], 1000)
                self.assertEqual(row1["ctr"], 0.25)
            finally:
                for patcher in reversed(patches):
                    patcher.stop()
                paths.DATA_ROOT = old_root


class GrowthReportFunnelV62Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        data = self.root / "data"
        data.mkdir()
        self.data = data

    def tearDown(self):
        self.tmp.cleanup()

    def test_cold_start_funnel_is_privacy_safe_and_pooled(self):
        from tools.growth_report import build_report
        state_dir = self.data / "state"
        state_dir.mkdir()
        (state_dir / "funnel_metrics.json").write_text(json.dumps({
            "secretAid1": {"impressions": 1000, "pv": 200, "upvotes": 20,
                           "new_follows": 4, "ctr": 0.30},
            "secretAid2": {"impressions": 1000, "pv": 100, "upvotes": 10,
                           "new_follows": 1, "ctr": 0.10},
        }, ensure_ascii=False), encoding="utf-8")
        (state_dir / "evolution.json").write_text(json.dumps({
            "schema_version": 1,
            "articles": {
                "secretAid1": {
                    "aid": "secretAid1", "title": "private title",
                    "publish_date": "2026-01-01",
                    "observations": [{
                        "observed_at": "2026-01-04T00:00:00+08:00",
                        "source": "fresh", "reads": 1000, "likes": 30,
                        "comments": 0, "collects": 0, "favors": 0}],
                },
                "secretAid2": {
                    "aid": "secretAid2", "title": "private title 2",
                    "publish_date": "2026-01-01",
                    "observations": [{
                        "observed_at": "2026-01-04T00:00:00+08:00",
                        "source": "fresh", "reads": 500, "likes": 10,
                        "comments": 0, "collects": 0, "favors": 0}],
                },
                "secretAid3": {
                    "aid": "secretAid3", "title": "no d3",
                    "publish_date": "2026-01-01",
                    "observations": [{
                        "observed_at": "2026-01-05T00:00:00+08:00",
                        "source": "fresh", "reads": 100, "likes": 99,
                        "comments": 0, "collects": 0, "favors": 0}],
                },
            },
        }, ensure_ascii=False), encoding="utf-8")
        report = build_report(self.root)
        funnel = report["cold_start_funnel"]
        self.assertEqual(funnel["covered_articles"], 2)
        self.assertEqual(funnel["total_impressions"], 2000)
        self.assertEqual(funnel["total_pv"], 300)
        self.assertAlmostEqual(funnel["weighted_ctr"], 0.15)
        self.assertEqual(funnel["ctr_ge_25_count"], 1)
        self.assertAlmostEqual(funnel["ctr_ge_25_rate"], 0.5)
        self.assertAlmostEqual(funnel["upvotes_per_1k_pv"], 100.0)
        self.assertEqual(funnel["total_new_follows"], 5)
        self.assertEqual(funnel["d3_eligible_count"], 2)
        self.assertEqual(funnel["d3_ge_30_likes_count"], 1)
        self.assertAlmostEqual(funnel["d3_ge_30_likes_rate"], 0.5)
        encoded = json.dumps(report, ensure_ascii=False)
        for forbidden in ("secretAid", "private title", '"aid"', "url",
                          "body"):
            self.assertNotIn(forbidden, encoded)

    def test_cold_start_funnel_without_sidecar_has_shape(self):
        from tools.growth_report import build_report
        report = build_report(self.root)
        funnel = report["cold_start_funnel"]
        self.assertEqual(funnel["covered_articles"], 0)
        self.assertEqual(funnel["total_impressions"], 0)
        self.assertEqual(funnel["total_pv"], 0)
        self.assertIsNone(funnel["weighted_ctr"])
        self.assertEqual(funnel["ctr_ge_25_count"], 0)
        self.assertEqual(funnel["d3_eligible_count"], 0)
        self.assertEqual(funnel["d3_ge_30_likes_count"], 0)


class PostAuditRadarAndPublishV62Test(unittest.TestCase):
    def test_canonical_qid_prefers_question_segment_over_api_version(self):
        from core.topic_ledger import canonical_qid
        self.assertEqual(canonical_qid("https://www.zhihu.com/api/v4/question/123456"), "123456")
        self.assertEqual(canonical_qid("https://www.zhihu.com/question/987654/answer/111"), "987654")

    def test_nested_zhihu_live_schema_and_obs_potential_pv(self):
        from core import topic_radar
        items = [
            {
                "pool": "hot", "period": "day",
                "question": {"id": "777888", "title": "有没有反转拉满的古言爽文？", "have_answer": False},
                "reaction": {"pv": 42000, "answer_num": 30, "follow_num": 500, "new_pv": 14000, "new_answer_num": 3},
            },
            {
                "pool": "potential", "period": "day",
                "question": {"id": "777889", "title": "双男主破镜重圆推荐？", "have_answer": False},
                "reaction": {"new_pv": 8000, "answer_num": 15, "follow_num": 200},
            },
            {
                "pool": "hot", "period": "day",
                "question": {"id": "777890", "title": "已答问题", "have_answer": True},
                "reaction": {"new_pv": 9000, "answer_num": 10},
            },
        ]
        merged = {r["qid"]: r for r in topic_radar.merge_radar_observations(items)}
        pv1, _, src1 = topic_radar._normalized_daily_pv(merged["777888"])
        s1 = topic_radar.compute_opportunity_score(merged["777888"])
        self.assertEqual(pv1, 14000.0)
        self.assertEqual(src1, "day")
        self.assertEqual(merged["777888"]["answers"], 30)
        self.assertEqual(merged["777888"]["followers"], 500)
        self.assertFalse(merged["777888"]["have_answer"])
        self.assertGreater(s1, 50.0)

        # obs_potential exposes daily new_pv (not 7-day cumulative)
        pv2, _, src2 = topic_radar._normalized_daily_pv(merged["777889"])
        s2 = topic_radar.compute_opportunity_score(merged["777889"])
        self.assertEqual(pv2, 8000.0)
        self.assertEqual(src2, "potential")
        self.assertGreater(s2, 50.0)

        # Already answered via question.have_answer is flagged cleanly
        self.assertTrue(merged["777890"]["have_answer"])

    def test_narrative_gate_requires_story_evidence_and_allows_mobile_dialogue(self):
        from core.topic_radar import is_narrative_story_reference
        essay = ("探讨当代都市消费观念的演进过程需要结合宏观经济周期与居民收入预期，"
                 "从长期统计视角看储蓄倾向的波动往往反映了结构性调整特征。") * 25
        ok_essay, reason = is_narrative_story_reference(essay, min_chars=1200)
        self.assertFalse(ok_essay)
        self.assertEqual(reason, "not_narrative")

        dialogue_story = ("「别碰那把钥匙。」我刚推开门，他就冷笑着把茶杯重重扣在桌上。"
                          "我愣了一秒，低头看见地上那张被撕成两半的借条，忽然想起三年前那个雨夜。\n\n") * 25
        ok_story, _ = is_narrative_story_reference(dialogue_story, min_chars=1200)
        self.assertTrue(ok_story)

    def test_publish_draft_checks_cancel_immediately_before_publish_click(self):
        from applications.zhihu_story.browser_write import WriteActionsMixin
        from web_drivers.browser_pool import WorkflowCancelled, cancellation_scope

        clicked = []

        class _Page:
            url = "https://www.zhihu.com/creator/manage/creation/draft"

            def goto(self, *a, **k):
                pass

            def on(self, *a, **k):
                pass

            def remove_listener(self, *a, **k):
                pass

        class _CancelBrowser(WriteActionsMixin):
            def __init__(self):
                self.page = _Page()
                self.cancel_now = False

            def list_draft_cards(self):
                return [{"index": 0, "qid": "999", "title": "测试稿",
                         "href": "https://www.zhihu.com/question/999#write"}]

            def _publish_already_done(self, **kw):
                return False, "", ""

            def get_draft_content(self, qid):
                self.cancel_now = True  # User hits stop right before publish click!
                return "<p>我推开家门，桌上放着一碗还冒热气的面，厨房灯还亮着。</p>" * 20

            def _safe_evaluate(self, js, *a, **k):
                return True

            def _arm_publish_watch(self):
                return {}

            def _disarm_publish_watch(self, watch):
                pass

            def _click_publish_native(self):
                clicked.append(True)
                return True

        b = _CancelBrowser()
        with mock.patch("time.sleep"), \
                cancellation_scope(lambda: "发前紧急停止" if b.cancel_now else None):
            with self.assertRaisesRegex(WorkflowCancelled, "发前紧急停止"):
                b.publish_draft(dry_run=False, order="newest_first")
        self.assertEqual(clicked, [])

    def test_realtime_funnel_nested_answer_id_and_stop_flag(self):
        from workflows.creator import published
        from web_drivers.browser_pool import WorkflowCancelled
        calls = []

        def get(url, **kw):
            calls.append(kw.get("headers"))
            return _FunnelResp({"data": [
                {"answer": {"id": "nested99"}, "show": 2000, "pv": 500, "upvote": 25, "new_follow_uv": 3},
            ]})

        browser = mock.Mock()
        browser.context.request.get = get
        out = published._fetch_realtime_funnel(browser, max_pages=2)
        self.assertIn("nested99", out)
        self.assertEqual(out["nested99"]["impressions"], 2000)
        self.assertTrue(calls[0] and "Referer" in calls[0])

        calls.clear()
        stopped = published._fetch_realtime_funnel(browser, stop_flag=lambda: True)
        self.assertEqual(stopped, {})
        self.assertEqual(calls, [])

    def test_growth_report_weighted_ratios_use_matched_pairs_only(self):
        from tools.growth_report import build_report
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state = root / "data" / "state"
            state.mkdir(parents=True)
            # a1 has impressions+pv+upvotes; a2 has impressions only (pv=None); a3 has pv only (impressions=0)
            (state / "funnel_metrics.json").write_text(json.dumps({
                "a1": {"impressions": 1000, "pv": 200, "upvotes": 20, "new_follows": 2, "ctr": 0.2},
                "a2": {"impressions": 9000, "pv": None, "upvotes": 50, "new_follows": 0},
                "a3": {"impressions": 0, "pv": 800, "upvotes": None, "new_follows": 0},
            }), encoding="utf-8")
            funnel = build_report(root)["cold_start_funnel"]
            # Only a1 contributes to matched CTR pair (200/1000 = 0.2) and matched upvote pair (20/200*1000 = 100.0)
            self.assertAlmostEqual(funnel["weighted_ctr"], 0.2)
            self.assertAlmostEqual(funnel["upvotes_per_1k_pv"], 100.0)


if __name__ == "__main__":
    unittest.main()
