"""API 故事生成。普通、纯净、并行三个入口共用一条流式交付路径。"""
import logging
import sys
import time

from core.story_text import clean_story_output, fix_story_format
from story_prompt import build_story_prompt

log = logging.getLogger(__name__)


def _load_author_profile_or_none(author):
    if not author:
        return None
    try:
        from applications.zhihu_story.author_profiler import load_author_profile, load_general_profile
        profile = load_general_profile() if author == "通用" else load_author_profile(author)
        if profile:
            log.info("  [作者风格] 已加载「%s」", author)
        else:
            log.warning("  [作者风格] 未找到「%s」技能签名", author)
        return profile
    except Exception as exc:
        log.warning("  [作者风格] 加载失败：%s", exc)
        return None


def _console_heartbeat():
    total = last = 0

    def emit(chunk):
        nonlocal total, last
        sys.stdout.write(chunk)
        sys.stdout.flush()
        total += len(chunk)
        if total - last >= 400:
            log.info("    生成中… 累计输出 %d 字符", total)
            last = total
    return emit


def _progress_callback(task_id, row):
    from core.story_model_index import api_chain
    start = time.time()
    row.update(status="生成中", started_at=start, model_chain=api_chain())
    log.info("  任务 %s 开始 API 生成", task_id)

    def emit(chunk):
        if not row["chars"]:
            log.info("  任务 %s 收到首个正文 token", task_id)
        row.update(chars=row["chars"] + len(chunk), elapsed=time.time() - start)
    return emit


def _stream_draft(title, answer, *, clean=False, recipe=None, meta_knowledge=None,
                  author=None, feedback=None, previous_story=None, progress=None, task_id=None):
    from core.llm_route import require_api_route
    require_api_route("API 故事生成")
    from config import api_profile
    profile = api_profile()
    from llm_client import _call_llm_streaming, _valid_api_key

    row = None
    if progress is not None:
        short = title[:20] + "..." if len(title) > 20 else title
        row = progress[task_id] = dict(status="等待中", chars=0, elapsed=0, started_at=None, title=short)
    if not _valid_api_key(profile.key):
        if row is not None:
            row["status"] = "❌ 无Key"
        log.error("API Key 未配置，请在设置中配置模型")
        return None

    options = {"feedback": feedback}
    if previous_story is not None:
        options["previous_story"] = previous_story
    if clean:
        from story_prompt import build_clean_prompt
        prompt, mode = build_clean_prompt(title, answer, **options)
    else:
        prompt, mode = build_story_prompt(
            title, answer, recipe, meta_knowledge=meta_knowledge,
            author_profile=_load_author_profile_or_none(author), **options)

    if row is None:
        label = "纯净模式" if clean else "短文"
        log.info("API 流式调用开始 | 模型：%s | 模式：%s | 问题：%.40s", profile.model, mode, title)
        print("\n  ── 生成内容开始 ──")
        stream = dict(on_chunk=_console_heartbeat(), label=f"{label} [{mode}]")
    else:
        stream = dict(on_chunk=_progress_callback(task_id, row))
    body, elapsed, error = _call_llm_streaming(
        prompt, max_tokens=profile.max_tokens, api_key=profile.key, model=profile.model,
        base_url=profile.base_url, extra_body=profile.extra, **stream)
    if row is None:
        print("\n  ── 生成内容结束 ──\n")
    if not error and not (body or "").strip():
        error = "响应内容为空"
    if error:
        if row is not None:
            row.update(status=f"❌ {error[:30]}", elapsed=elapsed)
        log.error("API 生成未完成：%s（已接收 %d 字符，不作为成稿）", error, len(body or ""))
        return None

    text = clean_story_output(body)
    if not clean:
        text = fix_story_format(text)
    if row is not None:
        row.update(status="✓ 完成", chars=len(text), elapsed=elapsed)
    log.info("  ✓ 流式生成完成！耗时 %.1fs | %d 字符", elapsed, len(text))
    return text


def generate_story(question_title, reference_answer=None, recipe=None,
                   meta_knowledge=None, author=None, feedback=None, previous_story=None):
    return _stream_draft(question_title, reference_answer, recipe=recipe, meta_knowledge=meta_knowledge,
                         author=author, feedback=feedback, previous_story=previous_story)


def generate_story_parallel(question_title, reference_answer, task_id, progress,
                            recipe=None, meta_knowledge=None, author=None, feedback=None):
    """并行时仅更新各自的进度，不交叉打印正文。"""
    return _stream_draft(question_title, reference_answer, recipe=recipe, meta_knowledge=meta_knowledge,
                         author=author, feedback=feedback, task_id=task_id, progress=progress)


def generate_story_clean(question_title, reference_answer=None, feedback=None, previous_story=None):
    """纯净模式只清洗模型前言，不修正原文的篇幅或章节格式。"""
    return _stream_draft(question_title, reference_answer, clean=True, feedback=feedback,
                         previous_story=previous_story)
