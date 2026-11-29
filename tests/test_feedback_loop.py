# -*- coding: utf-8 -*-
"""core/feedback_loop + topic_ledger 元数据 + 题材分类 + 选题加权 单测。

全部使用临时目录隔离（不触碰真实 data/state），并重置反馈闭环缓存。
"""
import json
import pathlib
import tempfile
import unittest
from datetime import date
from unittest import mock

import core.feedback_loop as fb
import core.topic_ledger as tl
import core.version as ver
from core.detectors import classify_genre


def _reset_cache():
    fb._cache.update(mtime_ns=None, at=0.0, data=None)


class FeedbackLoopTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.perf = pathlib.Path(self.tmp.name) / "story_performance.jsonl"
        self.ledger = pathlib.Path(self.tmp.name) / "published_topics.jsonl"
        self.state = pathlib.Path(self.tmp.name) / "data" / "state" / "evolution.json"
        data_root = mock.patch.object(fb.paths, "DATA_ROOT", self.tmp.name)
        data_root.start()
        self.addCleanup(data_root.stop)
        self._p1 = mock.patch.object(fb, "_perf_path",
                                     lambda: self.perf)
        self._p2 = mock.patch.object(tl, "_ledger_path",
                                     lambda: self.ledger)
        # 自动回填的默认目录指向临时目录（保留真实实现，仅隔离数据源，
        # 防止 summarize 自动回填扫到仓库真实 data/ 快照）
        _real_seed = fb.seed_from_snapshots

        def _fake_seed(data_dir=None, verbose=False):
            return _real_seed(
                data_dir or str(pathlib.Path(self.tmp.name) / "data"),
                verbose=verbose)

        self._p3 = mock.patch.object(fb, "seed_from_snapshots", _fake_seed)
        self._p1.start()
        self._p2.start()
        self._p3.start()
        _reset_cache()

    def tearDown(self):
        self._p1.stop()
        self._p2.stop()
        self._p3.stop()
        self.tmp.cleanup()

    def _write_perf(self, recs):
        with open(self.perf, "w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def _write_evolution(self, articles):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"articles": {
            aid: dict(aid=aid, title=title, publish_date=published, observations=observations)
            for aid, title, published, observations in articles
        }}), encoding="utf-8")

    def test_topic_samples_use_same_age_real_votes_known_at_cutoff(self):
        from core.evolution import topic_like_samples

        self._write_evolution([
            ("1", "甜文故事", "2026-11-01", [
                {"source": "fresh", "observed_at": "2026-11-07", "likes": 2},
                {"source": "fresh", "observed_at": "2026-11-08T10:00:00+08:00", "likes": 0},
                {"source": "fresh", "observed_at": "2026-11-09", "likes": 500},
            ]),
            ("2", "悬疑故事", "2026-11-01", [
                {"source": "legacy", "observed_at": "2026-11-08", "likes": 99},
                {"source": "fresh", "observed_at": "2026-11-08T16:00:00Z", "likes": 10},
                {"source": "fresh", "observed_at": "2026-11-08", "likes": None},
            ]),
            ("3", "重生故事", "2026-09-01", [
                {"source": "fresh", "observed_at": "2026-09-08", "likes": 200},
            ]),
        ])
        args = {"since": date(2026, 10, 1), "horizon": 7}
        self.assertEqual(topic_like_samples(self.state, as_of=date(2026, 11, 8), **args),
                         [("甜文故事", 0)])
        self.assertEqual(topic_like_samples(self.state, as_of=date(2026, 11, 9), **args),
                         [("甜文故事", 0), ("悬疑故事", 10)])

    def test_recent_like_prior_uses_question_type_and_respects_switch(self):
        titles_and_votes = [("有没有好看的悬疑故事", 8)] * 15 + [("以窗外为开头写一篇悬疑小说", 1)] * 15
        self._write_evolution([
            (str(i), title, "2026-11-10", [{"source": "fresh", "observed_at": "2026-11-17", "likes": votes}])
            for i, (title, votes) in enumerate(titles_and_votes)
        ])
        cutoff = date(2026, 11, 28)
        liked, other = [fb.topic_like_multiplier(title, as_of=cutoff)
                        for title, _ in (titles_and_votes[0], titles_and_votes[-1])]
        self.assertGreater(liked, 1)
        self.assertLess(other, 1)
        self.assertIsNone(fb.topic_like_multiplier(titles_and_votes[0][0], as_of=date(2026, 11, 16)))
        with mock.patch("config.story.FEEDBACK_LOOP_ENABLE", False):
            self.assertIsNone(fb.topic_like_multiplier(titles_and_votes[0][0], as_of=cutoff))
            with mock.patch.object(fb, "_cached_summary") as old_feedback:
                self.assertEqual(fb.topic_genre_multiplier("悬疑故事"), 1)
                old_feedback.assert_not_called()

    # ---------------- 发布落账 ----------------

    def test_record_story_published_adds_version_and_meta(self):
        fb.record_story_published(
            "https://www.zhihu.com/question/1",
            "有没有甜甜的小说推荐？",
            {"story_file": "output/story_x.md", "genre": "甜文",
             "session_id": "s1"})
        lines = self.ledger.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(rec["url"], "https://www.zhihu.com/question/1")
        self.assertEqual(rec["story_file"], "output/story_x.md")
        self.assertEqual(rec["genre"], "甜文")
        self.assertEqual(rec["session_id"], "s1")
        self.assertEqual(rec["version"], ver.VERSION)
        self.assertIn("date", rec)

    def test_record_story_published_backward_compatible(self):
        # 老调用（2 参）仍可写
        tl.record("https://www.zhihu.com/question/2", "标题")
        rec = json.loads(self.ledger.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(rec["title"], "标题")
        self.assertEqual(rec["version"], ver.VERSION)

    def test_record_carries_story_and_topic_signals(self):
        """复盘用的字段要真的落账（2026-09-23 补的可观测性）。

        复盘要能区分「内容不行」还是「题目本来没人看」：题目侧信号只在选题
        那一刻拿得到，所以必须随台账落盘。
        """
        meta = {"story_file": "output/story_x.md"}
        meta.update(tl.story_meta("第一段。" * 30 + chr(10) + "## **1**" + chr(10) + "正文" * 50,
                                  "classic"))
        meta.update({"q_score": 1234.5, "q_followers": 800, "q_answers": 42,
                     "q_hot": True})
        tl.record("https://www.zhihu.com/question/3", "有没有好看的虐文？", meta)
        rec = json.loads(self.ledger.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(rec["mode"], "classic")
        # 台账字段统一按字符串落盘（沿用既有契约），消费方自行转数
        self.assertEqual(rec["chapters"], "1")
        self.assertGreater(int(rec["chars"]), 100)
        self.assertEqual(rec["q_score"], "1234.5")
        self.assertEqual(rec["q_followers"], "800")
        self.assertEqual(rec["q_hot"], "True")

    def test_story_meta_counts_both_chapter_styles(self):
        """章节数两种写法都认：现在的 `## **N**` 与早期的裸数字行。"""
        modern = "引言" + chr(10) + "## **1**" + chr(10) + "正文" + chr(10) + "## **2**" + chr(10) + "正文"
        legacy = "引言" + chr(10) + "1" + chr(10) + "正文" + chr(10) + "2" + chr(10) + "正文"
        self.assertEqual(tl.story_meta(modern)["chapters"], 2)
        self.assertEqual(tl.story_meta(legacy)["chapters"], 2)
        self.assertEqual(tl.story_meta("")["chapters"], 0)

    def test_record_without_url_is_noop(self):
        self.assertIsNone(tl.record(""))

    # ---------------- 表现观测 ----------------

    def test_attach_performance_appends_and_is_idempotent(self):
        ok = fb.attach_performance(
            "https://www.zhihu.com/answer/9", likes=3, reads=120,
            comments=1, collects=2, favors=0, aid="9",
            title="有没有甜文", publish_date="2026-08-27")
        self.assertTrue(ok)
        self.assertFalse(fb.attach_performance(""))
        fb.attach_performance("https://www.zhihu.com/answer/9",
                              likes=3, reads=120, comments=1, collects=2,
                              favors=0, aid="9", publish_date="2026-08-27")
        # 同指标同日不重复；不同观测日允许追加（时间序列）
        fb.attach_performance("https://www.zhihu.com/answer/9",
                              likes=5, reads=200, comments=2, collects=2,
                              favors=0, aid="9", publish_date="2026-08-27",
                              observed="2026-08-30")
        lines = self.perf.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)

    # ---------------- 快照回填 ----------------

    def test_seed_from_snapshots_both_schemas(self):
        d = pathlib.Path(self.tmp.name) / "snap"
        d.mkdir()
        # 老格式（metrics 字典）
        (d / "published_answers_2026-08-22.json").write_text(
            json.dumps([{
                "aid": "1", "url": "https://www.zhihu.com/answer/1",
                "title": "有什么好看的双男主文？", "publish": "08-20 10:00",
                "metrics": {"阅读": "88", "赞同": "2", "评论": "0",
                            "收藏": "1", "喜欢": "0"},
            }], ensure_ascii=False), encoding="utf-8")
        # 新格式（扁平字段）
        (d / "published_answers_2026-08-30.json").write_text(
            json.dumps([{
                "aid": "2", "url": "https://www.zhihu.com/answer/2",
                "title": "有没有甜甜的小说推荐？",
                "publish_date": "2026-08-29", "publish": "08-29 12:00",
                "reads": 63, "likes": 3, "comments": 0, "collects": 1,
                "favors": 0, "genre": "甜文",
            }], ensure_ascii=False), encoding="utf-8")

        n = fb.seed_from_snapshots(data_dir=str(d), verbose=False)
        self.assertEqual(n, 2)
        lines = [json.loads(x) for x in
                 self.perf.read_text(encoding="utf-8").splitlines()]
        by_url = {r["url"]: r for r in lines}
        self.assertEqual(by_url["https://www.zhihu.com/answer/1"]["observed"],
                         "2026-08-22")
        self.assertEqual(by_url["https://www.zhihu.com/answer/1"]["likes"], 2)
        self.assertEqual(by_url["https://www.zhihu.com/answer/2"]["observed"],
                         "2026-08-30")
        self.assertEqual(by_url["https://www.zhihu.com/answer/2"]["genre"],
                         "甜文")
        # 幂等：重复回填不产生重复观测
        self.assertEqual(fb.seed_from_snapshots(data_dir=str(d)), 0)

    # ---------------- 题材先验 ----------------

    def test_summarize_priors_and_boost(self):
        self._write_perf([
            {"url": "a1", "title": "甜文1", "genre": "甜文",
             "publish_date": "2026-08-29", "observed": "2026-08-30",
             "reads": 100, "likes": 20, "comments": 0, "collects": 0,
             "favors": 0},
            {"url": "a2", "title": "甜文2", "genre": "甜文",
             "publish_date": "2026-08-29", "observed": "2026-08-30",
             "reads": 50, "likes": 10, "comments": 0, "collects": 0,
             "favors": 0},
            {"url": "a3", "title": "虐文1", "genre": "虐文/火葬场",
             "publish_date": "2026-08-29", "observed": "2026-08-30",
             "reads": 60, "likes": 0, "comments": 0, "collects": 0,
             "favors": 0},
            {"url": "a4", "title": "虐文2", "genre": "虐文/火葬场",
             "publish_date": "2026-08-29", "observed": "2026-08-30",
             "reads": 60, "likes": 0, "comments": 0, "collects": 0,
             "favors": 0},
        ])
        s = fb.summarize(auto_seed=False)
        self.assertEqual(s["n_articles"], 4)
        self.assertIn("甜文", s["genres"])
        self.assertIn("虐文/火葬场", s["genres"])
        self.assertGreater(
            s["genres"]["甜文"]["score"],
            s["genres"]["虐文/火葬场"]["score"])

        # 高互动题材乘数 > 1；低互动 < 1；未知题材 = 1
        high = fb.topic_genre_multiplier("有没有甜甜的小说推荐？")
        low = fb.topic_genre_multiplier("有没有追妻火葬场的文？")
        unknown = fb.topic_genre_multiplier("量子计算是什么？")
        self.assertGreater(high, 1.0)
        self.assertLess(low, 1.0)
        self.assertGreaterEqual(low, 0.5)
        self.assertLessEqual(low, 2.0)
        self.assertEqual(unknown, 1.0)

    def test_summarize_empty_returns_ok(self):
        s = fb.summarize(auto_seed=False)
        self.assertEqual(s["n_articles"], 0)
        self.assertEqual(s["genres"], {})
        self.assertEqual(fb.topic_genre_multiplier("随便什么题"), 1.0)

    def test_rare_genre_falls_back_to_overall(self):
        # 单篇题材 n=1 < 2 → 有效分回落全局；但返回明细仍给原始分
        self._write_perf([
            {"url": "a1", "title": "独苗", "genre": "古言",
             "publish_date": "2026-08-29", "observed": "2026-08-30",
             "reads": 10, "likes": 5, "comments": 0, "collects": 0,
             "favors": 0},
        ])
        s = fb.summarize(auto_seed=False)
        g = s["genres"]["古言"]
        self.assertEqual(g["n"], 1)
        self.assertEqual(g["effective_score"], s["overall"]["score"])

    # ---------------- 题材分类 ----------------

    def test_one_observation_cannot_penalize_or_boost_a_genre(self):
        for score in (0, 1000):
            self._write_perf([
                {'url': 'rare', 'title': '古言故事', 'genre': '古言', 'publish_date': '2026-01-01',
                 'observed': '2026-01-15', 'likes': score},
                {'url': 'usual-1', 'title': '甜文', 'genre': '甜文', 'publish_date': '2026-01-01',
                 'observed': '2026-01-15', 'likes': 10},
                {'url': 'usual-2', 'title': '甜文', 'genre': '甜文', 'publish_date': '2026-01-01',
                 'observed': '2026-01-15', 'likes': 10},
            ])
            _reset_cache()
            self.assertEqual(fb.topic_genre_multiplier('好看的古言故事'), 1.0)

    def test_dom_score_unchanged_without_prior_data(self):
        # 无任何表现观测时，**题材先验**恒 1.0（不动原打分）。
        # 注意：2026-09-23 起「求推荐」类另有静态降权（P3，×0.6），
        # 所以这里用中性标题验证「题材先验不干预」。
        from workflows.zhihu import ZhihuWorkflow
        q = {"likes": 100, "comments": 4,
             "title": "量子计算相关的书籍推荐？"}
        self.assertEqual(ZhihuWorkflow._dom_score(q), 500)
        q2 = {"likes": 100, "comments": 4, "is_hot": True,
              "title": "有没有甜甜的恋爱故事？"}
        self.assertEqual(ZhihuWorkflow._dom_score(q2), 1000)

    def test_dom_score_downweights_recommend_topics(self):
        """求推荐类降权 ×0.6（P3）：仍可被选中，只是排在其它题后面。"""
        from workflows.zhihu import ZhihuWorkflow
        q = {"likes": 100, "comments": 4, "is_hot": True,
             "title": "有没有甜甜的小说推荐？"}
        self.assertEqual(ZhihuWorkflow._dom_score(q), 600)

    def test_classify_genre_basic(self):
        self.assertEqual(classify_genre("有没有好看的病娇双男主文？"),
                         "双男主/耽美")
        self.assertEqual(classify_genre("讲一个悬疑灵异的故事"),
                         "悬疑/灵异")
        self.assertEqual(classify_genre("随便聊聊今天天气"), "其他")


if __name__ == "__main__":
    unittest.main()
