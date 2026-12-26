# -*- coding: utf-8 -*-
"""单轮自动选题端到端验证（v6.7.0：统一三阶段本地实证决策，零额外大模型筛选发送）。"""
import pathlib
import tempfile
import unittest
from unittest import mock

from core import topic_ledger, topic_selector
from workflows.zhihu import ZhihuWorkflow


def _story_ref(seed):
    para = (
        f"{seed}，我转身抓住门把手低声问他：「你刚才藏起来的信到底在哪？」"
        "他皱眉沉默片刻，抬手把信封推回桌面，抬头看着我笑了一声。"
    )
    return "\n\n".join(f"{para}第{i}段情节继续推进。" for i in range(1, 16))


class ZhihuAutoSelectSingleTest(unittest.TestCase):
    def setUp(self):
        self.wf = ZhihuWorkflow()

    def test_auto_pipeline_no_longer_has_competing_ai_pick_layer(self):
        self.assertFalse(hasattr(self.wf, "_ai_pick_best"))

    def test_classic_auto_selects_by_verified_evidence_with_zero_llm_screen_and_skips_seen(self):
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

        def extract(_browser, selected):
            self.assertEqual([card["href"] for card in selected], [cards[0]["href"], cards[1]["href"]])
            return [
                dict(q=selected[0], title=selected[0]["title"], topics=["悬疑故事"],
                     answers=[{"answer": _story_ref("悬疑旧案"), "footer": {"likes": 220, "publish_time": "2024-01-01"}}],
                     can_answer=True),
                dict(q=selected[1], title=selected[1]["title"], topics=["古言"],
                     answers=[{"answer": _story_ref("古代翻盘"), "footer": {"likes": 860, "publish_time": "2026-12-20"}}],
                     can_answer=True),
            ]

        with tempfile.TemporaryDirectory() as tmp:
            decisions_fp = pathlib.Path(tmp) / "topic_decisions.jsonl"
            authors_fp = pathlib.Path(tmp) / "story_authors.json"
            ledger_fp = pathlib.Path(tmp) / "published_topics.jsonl"
            with mock.patch.multiple("config.story", QUESTION_SELECT_MODE="auto", QUESTION_SOURCE="recommend",
                                     ENABLE_STORY_FILTER=True, PARALLEL_EXTRACT_LIMIT=2,
                                     MATERIAL_MIN_LIKES=20, TOPIC_RADAR_HOT_ENABLE=False,
                                     TOPIC_AUTHOR_RECALL_ENABLE=False, TOPIC_RADAR_MIN_REF_CHARS=800), \
                    mock.patch("config.LLM_MODE", "web"), \
                    mock.patch.object(topic_selector, "_decisions_path", lambda: decisions_fp), \
                    mock.patch.object(topic_selector, "_authors_path", lambda: authors_fp), \
                    mock.patch.object(topic_ledger, "_ledger_path", lambda: ledger_fp), \
                    mock.patch("core.topic_ledger.load_seen_urls", return_value={cards[2]["href"]}), \
                    mock.patch("core.topic_ledger.is_published", side_effect=lambda qid: str(qid) == "14"), \
                    mock.patch("story_scoring._web_llm_generate", side_effect=AssertionError("不应消耗 Web LLM")), \
                    mock.patch("core.feedback_loop.record_story_published") as record, \
                    mock.patch.multiple(self.wf, _browser=mock.Mock(return_value=browser),
                                        _extract_batch_parallel=mock.Mock(side_effect=extract),
                                        maybe_checkin_interact=mock.Mock(), publish=mock.Mock(),
                                        generate_story_with_retry=mock.Mock(return_value=("稿件", True)),
                                        save_story_file=mock.Mock(return_value="draft.md")):
                self.assertTrue(self.wf.run_single())
                # 第 2 题为近期 860 赞故事，探索分显著高于 2 年前 220 赞旧答 → 直接胜出
                self.wf.publish.assert_called_once_with("稿件", cards[1]["title"], cards[1]["href"], "draft.md")
            browser.open_recommend_page.assert_called_once()
            browser.open_question.assert_not_called()
            url, title, meta = record.call_args.args
            self.assertEqual((url, title), (cards[1]["href"], cards[1]["title"]))
            self.assertEqual(meta["q_followers"], 300)
            self.assertEqual(meta["q_answers"], 20)
            self.assertEqual(meta["q_ref_likes"], 860)


if __name__ == "__main__":
    unittest.main()
