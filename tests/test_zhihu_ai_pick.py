# -*- coding: utf-8 -*-
"""单轮链路大模型选题筛选：_ai_pick_best 行为单测。"""
import unittest
from unittest import mock

from workflows.zhihu import ZhihuWorkflow


def _good():
    return [
        {"q": {"title": "如何学Python", "href": "u1"}, "answer": "教程" * 300,
         "footer": {"likes": 500}},
        {"q": {"title": "有没有瞬间泪目的经历", "href": "u2"}, "answer": "故事" * 300,
         "footer": {"likes": 400}},
        {"q": {"title": "求推荐一款手机", "href": "u3"}, "answer": "选购" * 300,
         "footer": {"likes": 300}},
    ]


class ZhihuAiPickTest(unittest.TestCase):
    def setUp(self):
        self.wf = ZhihuWorkflow()

    @mock.patch("config.story.QUESTION_AI_SCREEN", True)
    def test_ai_pick_best_replaces(self):
        # LLM 挑中第三条（u3），即使它点赞最低也应返回
        with mock.patch("story_scoring.screen_question_pool") as scr:
            scr.return_value = [{"index": 3, "_raw": _good()[2]}]
            best = self.wf._ai_pick_best(_good())
        self.assertIsNotNone(best)
        self.assertEqual(best["q"]["href"], "u3")

    @mock.patch("config.story.QUESTION_AI_SCREEN", False)
    def test_switch_off_returns_none(self):
        with mock.patch("story_scoring.screen_question_pool") as scr:
            best = self.wf._ai_pick_best(_good())
        scr.assert_not_called()
        self.assertIsNone(best)

    def test_llm_failure_falls_back(self):
        with mock.patch("config.story.QUESTION_AI_SCREEN", True),              mock.patch("story_scoring.screen_question_pool",
                        side_effect=RuntimeError("boom")):
            self.assertIsNone(self.wf._ai_pick_best(_good()))

    @mock.patch("config.story.QUESTION_AI_SCREEN", True)
    def test_single_candidate_is_screened(self):
        # 单个候选也必须过 LLM：适合则返回该候选，而非跳过筛选
        with mock.patch("story_scoring.screen_question_pool") as scr:
            scr.return_value = [{"index": 1, "_raw": _good()[0]}]
            best = self.wf._ai_pick_best(_good()[:1])
        scr.assert_called_once()
        self.assertEqual(best["q"]["href"], "u1")

    @mock.patch("config.story.QUESTION_AI_SCREEN", True)
    def test_all_rejected_returns_sentinel(self):
        # LLM 判定全部不适合写故事 → 返回哨兵（触发整批重选），而非 None
        from workflows.zhihu import _AI_SCREEN_REJECT_ALL
        with mock.patch("story_scoring.screen_question_pool") as scr:
            scr.return_value = []
            self.assertIs(self.wf._ai_pick_best(_good()),
                          _AI_SCREEN_REJECT_ALL)

    def test_classic_auto_records_final_feedback_choice_and_skips_seen_topics(self):
        cards = [
            dict(title="分享一个悬疑故事", href="https://www.zhihu.com/question/12",
                 followers=900, answers=120, is_hot=False),
            dict(title="分享一个古代故事", href="https://www.zhihu.com/question/13",
                 followers=300, answers=20, is_hot=False),
            dict(title="分享一个甜文故事", href="https://www.zhihu.com/question/14",
                 followers=1000, answers=300, is_hot=True),
        ]
        browser = mock.Mock()
        browser.get_recommend_questions.return_value = cards
        browser.is_logged_in.return_value = True
        footer = {"likes": 36}

        def extract(_browser, selected):
            self.assertEqual([card["href"] for card in selected], [cards[0]["href"], cards[1]["href"]])
            return [dict(q=card, title=card["title"], answer="参考回答。" * 200,
                         can_answer=True, footer=footer) for card in selected]

        response = ('{"items":[{"index":1,"keep":true,"score":9},'
                    '{"index":2,"keep":true,"score":8}],"best_index":1}')
        with mock.patch.multiple("config.story", QUESTION_SELECT_MODE="auto", QUESTION_SOURCE="recommend",
                                 ENABLE_STORY_FILTER=True, QUESTION_AI_SCREEN=True, PARALLEL_EXTRACT_LIMIT=2,
                                 MATERIAL_MIN_LIKES=20, WEB_TOPIC_SCREEN_MODE="llm"), \
                mock.patch("config.LLM_MODE", "web"), \
                mock.patch("core.topic_ledger.load_seen_urls", return_value={cards[2]["href"]}), \
                mock.patch("core.feedback_loop.topic_like_multiplier", side_effect=lambda title: 1.3 if "古代" in title else 0.9), \
                mock.patch("story_scoring._web_llm_generate", return_value=response) as screen, \
                mock.patch("core.feedback_loop.record_story_published") as record, \
                mock.patch.multiple(self.wf, _browser=mock.Mock(return_value=browser),
                                    _extract_batch_parallel=mock.Mock(side_effect=extract),
                                    maybe_checkin_interact=mock.Mock(), publish=mock.Mock(),
                                    generate_story_with_retry=mock.Mock(return_value=("稿件", True)),
                                    save_story_file=mock.Mock(return_value="draft.md")):
            self.assertTrue(self.wf.run_single())
            self.wf.publish.assert_called_once_with("稿件", cards[1]["title"], cards[1]["href"], "draft.md")
        browser.open_recommend_page.assert_called_once()
        browser.open_question.assert_not_called()
        screen.assert_called_once()
        url, title, meta = record.call_args.args
        self.assertEqual((url, title), (cards[1]["href"], cards[1]["title"]))
        self.assertEqual(meta["q_followers"], 300)
        self.assertEqual(meta["q_answers"], 20)


if __name__ == "__main__":
    unittest.main()
