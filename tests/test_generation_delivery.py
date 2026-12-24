"""API 交付错误不能把已收到的半篇正文冒充成功稿。"""
import contextlib
import io
import unittest
from unittest.mock import patch


class GenerationDeliveryTest(unittest.TestCase):
    def test_stream_failure_with_partial_body_is_not_a_finished_story(self):
        from story_generation import generate_story, generate_story_clean
        for generate in (generate_story, generate_story_clean):
            with self.subTest(route=generate.__name__), \
                 patch('config.LLM_MODE', 'api'), \
                 patch('config.LLM_API_KEY', 'test-only-key'), \
                 patch('llm_client._call_llm_streaming',
                       return_value=('故事写到一半，门外忽然有人说：', 1.2, '连接中断')), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertIsNone(generate('题目', '学习风格的参考'))

    def test_successful_stream_keeps_natural_paragraphs_and_punctuation(self):
        from story_generation import generate_story, generate_story_clean
        body = '“这次听我的。”她说。我把钥匙递给她——那是最后一把。\n\n门开了。'
        for generate in (generate_story, generate_story_clean):
            with self.subTest(route=generate.__name__), \
                 patch('config.LLM_MODE', 'api'), \
                 patch('config.LLM_API_KEY', 'test-only-key'), \
                 patch('llm_client._call_llm_streaming', return_value=(body, 1.2, None)), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(generate('题目', None), body)


if __name__ == '__main__':
    unittest.main()
