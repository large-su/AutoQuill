# -*- coding: utf-8 -*-
"""大模型问题池筛选单测：keep 过滤 / 最佳置顶 / 失败回退 / Web 跳过。"""
import unittest

import story_scoring
import config


def _cands():
    return [
        {"index": 1, "title": "如何学会 Python？", "answer": "教程向，不适合故事"},
        {"index": 2, "title": "有没有让你瞬间泪目的亲身经历？", "answer": "适合写故事……"},
        {"index": 3, "title": "某款手机哪个型号值得买？", "answer": "选购建议"},
        {"index": 4, "title": "你身边有没有特别狗血的故事？", "answer": "非常适合……"},
    ]


class QuestionScreenTest(unittest.TestCase):
    def setUp(self):
        for name in ("resolve_kb_llm_config", "call_llm_non_streaming"):
            self.addCleanup(setattr, story_scoring, name, getattr(story_scoring, name))
        for key in ('LLM_MODE',):
            self.addCleanup(setattr, config, key, getattr(config, key))

    def _patch_llm(self, reply_json, error=None, mode="api"):
        config.LLM_MODE = mode

        def fake_call(user_message, max_tokens=None, temperature=None,
                      timeout=120, api_key=None, base_url=None, model=None,
                      extra_body=None, report_usage=True):
            if error:
                return None, 1.0, error
            return reply_json, 1.0, None

        story_scoring.resolve_kb_llm_config = lambda: (
            "sk-test", "https://x", "m", {})
        story_scoring.call_llm_non_streaming = fake_call

    def test_keep_filter_best_first(self):
        reply = '{"items": [{"index":1,"keep":false,"score":0,"reason":"教程"},' \
                '{"index":2,"keep":true,"score":8,"reason":"情感经历"},' \
                '{"index":3,"keep":false,"score":0,"reason":"选购"},' \
                '{"index":4,"keep":true,"score":9,"reason":"狗血"}], "best_index":4}'
        self._patch_llm(reply)
        out = story_scoring.screen_question_pool(_cands())
        self.assertEqual([c["index"] for c in out], [4, 2], "应排除1、3且最佳4置顶")

    def test_all_rejected_returns_original(self):
        reply = '{"items": [{"index":1,"keep":false,"score":0},' \
                '{"index":2,"keep":false,"score":0},' \
                '{"index":3,"keep":false,"score":0},' \
                '{"index":4,"keep":false,"score":0}], "best_index":-1}'
        self._patch_llm(reply)
        out = story_scoring.screen_question_pool(_cands())
        self.assertEqual(len(out), 0, "全部排除应返回空（调用方会回退原候选）")

    def test_llm_error_falls_back(self):
        self._patch_llm(None, error="HTTP 500: server error")
        out = story_scoring.screen_question_pool(_cands())
        self.assertEqual(len(out), 4, "失败应原样返回")

    def test_web_mode_falls_back_when_web_unavailable(self):
        # Web 模式改走网页版大模型；网页版不可用（_web_llm_generate 返回
        # None）时原样返回候选，不阻断链路。显式 mock 避免测试拉起真浏览器。
        self._patch_llm('{"items":[]}', mode="web")
        orig = story_scoring._web_llm_generate
        story_scoring._web_llm_generate = lambda prompt, what="": None
        try:
            out = story_scoring.screen_question_pool(_cands())
        finally:
            story_scoring._web_llm_generate = orig
        self.assertEqual(len(out), 4, "Web 模式不可用时原样返回")

    def test_keep_best_only(self):
        reply = '{"items": [{"index":2,"keep":true,"score":8},' \
                '{"index":4,"keep":true,"score":9}], "best_index":4}'
        self._patch_llm(reply)
        out = story_scoring.screen_question_pool(_cands(), keep_best_only=True)
        self.assertEqual([c["index"] for c in out], [4])

    def test_topic_preference_only_breaks_near_score_tie(self):
        reply = ('{"items": [{"index":2,"keep":true,"score":9},'
                 '{"index":4,"keep":true,"score":8}], "best_index":2}')
        self._patch_llm(reply)
        out = story_scoring.screen_question_pool(
            _cands(), topic_preference=lambda title: 10 if "狗血" in title else 1)
        self.assertEqual([c["index"] for c in out], [4, 2])

    def test_topic_preference_cannot_override_clear_model_winner(self):
        reply = ('{"items": [{"index":2,"keep":true,"score":10},'
                 '{"index":4,"keep":true,"score":8}], "best_index":2}')
        self._patch_llm(reply)
        out = story_scoring.screen_question_pool(
            _cands(), topic_preference=lambda title: 100 if "狗血" in title else 0)
        self.assertEqual([c["index"] for c in out], [2, 4])

    def test_missing_or_malformed_rejections_do_not_reject_all(self):
        for reply in (
            '{"items": [], "best_index":-1}',
            '{"items": [{"index":1,"keep":false}], "best_index":-1}',
            ('{"items": [{"index":1,"keep":false},{"index":1,"keep":false},'
             '{"index":2,"keep":false},{"index":3,"keep":false},{"index":4,"keep":false}]}'),
            ('{"items": [{"index":1,"keep":"false"},{"index":2,"keep":false},'
             '{"index":3,"keep":false},{"index":4,"keep":false}]}'),
            ('{"items": [{"index":1.5,"keep":false},{"index":2,"keep":false},'
             '{"index":3,"keep":false},{"index":4,"keep":false}]}'),
        ):
            with self.subTest(reply=reply):
                self._patch_llm(reply)
                self.assertEqual(story_scoring.screen_question_pool(_cands()), _cands())

    def test_partial_reply_still_keeps_explicitly_accepted_candidates(self):
        self._patch_llm('{"items": [{"index":4,"keep":true,"score":8}]}')
        out = story_scoring.screen_question_pool(_cands())
        self.assertEqual([c["index"] for c in out], [4])


if __name__ == "__main__":
    unittest.main()
