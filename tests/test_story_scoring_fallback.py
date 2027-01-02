# -*- coding: utf-8 -*-
"""评分 key 回退单测：知识库 key 401 时自动改用故事生成 key 重试一次。"""
import unittest

import story_scoring
import config


class ScoringFallbackTest(unittest.TestCase):
    def setUp(self):
        for name in ("resolve_kb_llm_config", "call_llm_non_streaming"):
            self.addCleanup(setattr, story_scoring, name, getattr(story_scoring, name))
        for key in ('LLM_MODE', 'KB_LLM_API_KEY', 'KB_LLM_BASE_URL', 'KB_LLM_MODEL', 'KB_LLM_EXTRA_BODY', 'LLM_API_KEY', 'LLM_API_BASE_URL', 'LLM_API_MODEL', 'LLM_API_EXTRA_BODY'):
            self.addCleanup(setattr, config, key, getattr(config, key))

    def _patch(self, kb_key="sk-kb-xxxxf344", root_key="sk-root-valid",
               first_error="HTTP 401: Authentication Fails, api key invalid"):
        # 本组用例测 API 通道的 key 回退（Web 通道见 story_scoring 的 Web 分支）
        config.LLM_MODE = "api"
        calls = []

        def fake_call(user_message, max_tokens, temperature=None, timeout=120,
                      api_key=None, base_url=None, model=None,
                      extra_body=None, report_usage=True):
            calls.append((api_key, base_url, model))
            if first_error and len(calls) == 1:
                return None, 1.0, first_error
            scores = '[{"index":1,"hook":8,"plot":7,"emotion":9,"authenticity":8,' \
                     '"natural":5,"ending":7,"format":8,"total":47,"comment":"ok"}]'
            return scores, 1.0, None

        story_scoring.resolve_kb_llm_config = lambda: (
            kb_key, "https://kb.example.com", "kb-model", {})
        story_scoring.call_llm_non_streaming = fake_call
        config.KB_LLM_API_KEY = kb_key
        config.KB_LLM_BASE_URL = "https://kb.example.com"
        config.KB_LLM_MODEL = "kb-model"
        config.KB_LLM_EXTRA_BODY = {}
        config.LLM_API_KEY = root_key
        config.LLM_API_BASE_URL = "https://root.example.com"
        config.LLM_API_MODEL = "root-model"
        config.LLM_API_EXTRA_BODY = {}
        return calls

    def test_kb_key_401_falls_back_to_root_key(self):
        calls = self._patch()
        out = story_scoring.score_stories(
            [{"index": 1, "title": "t", "story": "正文" * 200}])
        self.assertEqual(len(calls), 2, "应重试一次")
        self.assertEqual(calls[0][0], "sk-kb-xxxxf344")
        self.assertEqual(calls[1][0], "sk-root-valid", "第二次应用主 key")
        self.assertTrue(out and "score" in out[0], "评分应合并进结果")

    def test_non_auth_error_no_retry(self):
        calls = self._patch(first_error="HTTP 500: server error")
        story_scoring.score_stories(
            [{"index": 1, "title": "t", "story": "正文" * 200}])
        self.assertEqual(len(calls), 1, "非鉴权错误不应重试")

    def test_web_mode_scores_via_web_llm(self):
        # Web 模式显式开启 llm 评分时走网页版大模型（_web_llm_generate），不依赖 API Key
        from unittest import mock
        config.LLM_MODE = "web"
        orig = story_scoring._web_llm_generate
        seen = {}

        def fake_web(prompt, what="请求"):
            seen["what"] = what
            return '[{"index":1,"hook":8,"plot":7,"emotion":9,' \
                   '"authenticity":8,"natural":5,"ending":7,"format":8,' \
                   '"total":47,"comment":"ok"}]'

        story_scoring._web_llm_generate = fake_web
        try:
            with mock.patch("config.story.WEB_BATCH_SCORE_MODE", "llm"):
                out = story_scoring.score_stories(
                    [{"index": 1, "title": "t", "story": "正文" * 200}])
        finally:
            story_scoring._web_llm_generate = orig
        self.assertEqual(seen.get("what"), "评分", "Web 模式显式 llm 评分应走网页版大模型")
        self.assertTrue(out and "score" in out[0], "评分应合并进结果")

    def test_web_mode_fallback_when_web_down(self):
        # Web 显式 llm 评分不可用时回退原顺序（不抛错、不阻断）
        from unittest import mock
        config.LLM_MODE = "web"
        orig = story_scoring._web_llm_generate
        story_scoring._web_llm_generate = lambda prompt, what="": None
        try:
            with mock.patch("config.story.WEB_BATCH_SCORE_MODE", "llm"):
                out = story_scoring.score_stories(
                    [{"index": 1, "title": "t", "story": "正文" * 200}])
        finally:
            story_scoring._web_llm_generate = orig
        self.assertTrue(out and "score" not in out[0], "失败应原样返回")

    def test_same_key_no_retry(self):
        calls = self._patch(kb_key="sk-same", root_key="sk-same")
        story_scoring.score_stories(
            [{"index": 1, "title": "t", "story": "正文" * 200}])
        self.assertEqual(len(calls), 1, "KB 与主 key 相同不应重复重试")


if __name__ == "__main__":
    unittest.main()
