"""供旧脚本导入的兼容入口。新代码按调用、提示词、生成和评分分开导入。"""

import warnings

warnings.warn(
    "llm_api 门面已拆分废弃：请直接 import llm_client / story_prompt / "
    "story_generation / story_scoring",
    DeprecationWarning,
    stacklevel=2,
)

from llm_client import _call_llm_streaming, test_api_connection
from story_prompt import _resolve_meta_content, build_story_prompt
from story_scoring import score_stories, screen_question_pool
from story_generation import (
    generate_story,
    generate_story_parallel,
    _load_author_profile_or_none,
)


__all__ = [
    "test_api_connection", "build_story_prompt", "score_stories", "screen_question_pool",
    "generate_story", "generate_story_parallel",
]
