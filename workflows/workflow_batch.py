"""批量生成。并发调度、单篇创作、候选稿入选分别由各自的规则负责。"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import copy_context
import logging
import time

from core.compat import call_compatible
from .workflow_generation import write_candidate
from core.task_context import WebInteractionError, WorkflowCancelled, check_cancel

log = logging.getLogger(__name__)


class BatchGenerationMixin:
    @staticmethod
    def _fast_story_eligibility(story, mat):
        """No-LLM boundary shared by the optional concurrent batch paths."""
        from core.originality import opening_copy_signals
        from core.story_length import explicit_range_issue, is_explicit_short_form
        from core.story_text import story_content_issues, validate_story_format

        title = str(mat.get('title') or '')
        if not story or not str(story).strip():
            return False, "生成无正文", 0
        if not is_explicit_short_form(title) and len(story) < 500:
            return False, "正文少于常规 500 字", 0
        issues = story_content_issues(story)
        if issues:
            return False, "正文内容检查未通过：" + "；".join(
                issue['message'] for issue in issues[:3]), 0
        risk = opening_copy_signals(story, mat.get('answer') or '',
                                    question_title=title)
        if risk.get('risky'):
            return False, "开篇与参考回答存在连续文本重合", 0
        length_issue = explicit_range_issue(title, story)
        if length_issue:
            return False, length_issue['reason'], 0
        score, valid, details = validate_story_format(story)
        if not valid:
            return False, "正文可用性检查未通过：" + str(details), score
        return True, "", score

    @classmethod
    def _record_fast_story(cls, mat, story):
        """Keep a rejected body for local inspection, but never mark it publishable."""
        ok, reason, score = cls._fast_story_eligibility(story, mat)
        mat['story'] = story or None
        mat['ok'] = ok
        mat['format_score'] = score
        if reason:
            mat['failure_reason'] = reason
        else:
            mat.pop('failure_reason', None)
        return ok

    def _run_one_story_quality(self, mat):
        """批量创作显式传本题标签，防止复用上次选题的元数据。"""
        from core.story_text import validate_story_format
        tags = (mat.get("topic_meta") or {}).get("q_topics") or mat.get("topics") or ()
        candidate = write_candidate(self, mat["title"], mat["answer"],
                                    index=mat["index"], topic_tags=tuple(tags))
        mat.update(story=candidate.text, ok=candidate.accepted, studio_meta=candidate.studio_meta)
        mat["failure_reason"] = "" if candidate.accepted else (
            candidate.failure_reason or "故事生成或检查未通过")
        if candidate.text:
            mat["md_path"] = candidate.path
            mat["format_score"] = validate_story_format(candidate.text)[0]
        return candidate.accepted

    def _batch_generate_api_quality(self, materials, print_progress_fn, reset_progress_fn):
        _api_batch(self, materials, print_progress_fn, reset_progress_fn, quality=True)

    def _batch_generate_web_quality(self, materials):
        """同一稿复用会话，换稿只重置上下文，不删除用户的对话。"""
        from web_drivers import reset_driver
        try:
            for i, mat in enumerate(materials):
                if i:
                    try:
                        reset_driver(delete_session=False)
                    except (WorkflowCancelled, WebInteractionError):
                        raise
                    except Exception:
                        log.warning("切换上一篇写作上下文失败", exc_info=True)
                log.info("质量优先·Web 单页串行生成 #%s：%.40s", mat["index"], mat["title"])
                self._run_one_story_quality(mat)
        finally:
            try:
                reset_driver(delete_session=False)
            except Exception:
                log.warning("释放写作上下文失败", exc_info=True)

    def _save_fast(self, mat, story, *, compliant=None, chain=None, web=False):
        """快速批次的首稿和重试共用同一套准入、归属及保存规则。"""
        retry = compliant is not None
        if web and story:
            from core.story_text import clean_story_output, fix_story_format
            # 首稿保留清洗前检查，避免通过删除提示词回显等内容掩盖问题。
            if not retry and not self._record_fast_story(mat, story):
                return False
            story = fix_story_format(clean_story_output(story))
        if not self._record_fast_story(mat, story) or (retry and mat["format_score"] <= 0):
            log.warning("任务 %s 未通过：%s", mat["index"], mat.get("failure_reason", "格式分为零"))
            return False

        index = f"{mat['index']}_retry" if retry else mat["index"]
        if chain is None:  # 串行网页调用刚刚在本线程记录了模型
            mat["md_path"] = self.save_story_file(story, index)
        else:
            mat["md_path"] = call_compatible(self.save_story_file, story, index, model_chain=chain)
        if retry:
            compliant.append(mat)
        return True

    def _batch_generate_api(self, materials, print_progress_fn, reset_progress_fn):
        _api_batch(self, materials, print_progress_fn, reset_progress_fn)

    def _batch_retry_api(self, non_compliant, compliant, print_progress_fn, reset_progress_fn):
        return _api_batch(self, non_compliant, print_progress_fn, reset_progress_fn, compliant=compliant)

    def _batch_generate_web(self, materials):
        from config import WEB_DRIVER_NAME, WEB_DRIVERS
        cfg = WEB_DRIVERS[WEB_DRIVER_NAME]
        if _web_slots(materials, cfg) > 1:
            self._batch_generate_web_parallel(materials, cfg)
        else:
            self._batch_generate_web_serial(materials)

    def _batch_retry_web(self, non_compliant, compliant):
        from config import WEB_DRIVER_NAME, WEB_DRIVERS
        cfg = WEB_DRIVERS[WEB_DRIVER_NAME]
        if _web_slots(non_compliant, cfg) > 1:
            return self._batch_retry_web_parallel(non_compliant, compliant, cfg)
        return self._batch_retry_web_serial(non_compliant, compliant)

    def _batch_retry_web_serial(self, non_compliant, compliant):
        return self._batch_generate_web_serial(non_compliant, compliant=compliant)

    def _batch_generate_web_serial(self, materials, *, compliant=None):
        from web_drivers import reset_driver
        accepted = 0
        for mat in materials:
            try:
                check_cancel()
                story = self._generate_web(mat["title"], mat["answer"], recipe=mat.get("recipe"))
                accepted += self._save_fast(mat, story, compliant=compliant, web=True)
            except (WorkflowCancelled, WebInteractionError):
                raise
            except Exception:
                mat.update(story=None, ok=False)
                log.exception("Web 生成失败 #%s", mat["index"])
            finally:
                reset_driver(delete_session=False)
        return accepted

    def _batch_retry_web_parallel(self, non_compliant, compliant, drv_cfg):
        return self._batch_generate_web_parallel(non_compliant, drv_cfg, compliant=compliant)

    def _batch_generate_web_parallel(self, materials, drv_cfg, *, compliant=None):
        """DOM 操作保持在同一线程。每页的正文与实际驱动快照按输入序号关联。"""
        from story_prompt import build_story_prompt
        from story_generation import _load_author_profile_or_none
        from web_drivers import reset_driver
        from web_drivers.parallel import ParallelWebRunner

        tasks = []
        author = getattr(self, "author", None)
        for mat in materials:
            prompt, _ = build_story_prompt(
                mat["title"], mat["answer"], recipe=mat.get("recipe"),
                author_profile=_load_author_profile_or_none(author))
            tasks.append((prompt, mat))

        runner = ParallelWebRunner(num_slots=_web_slots(materials, drv_cfg),
                                   threshold=drv_cfg.get("consecutive_fail_threshold", 2),
                                   scan_interval=drv_cfg.get("scan_interval", 2))
        results = []
        try:
            check_cancel()
            runner.setup()
            results = runner.run(tasks)
        except (WebInteractionError, WorkflowCancelled):
            raise
        except Exception:
            log.exception("并行生成异常")
        finally:
            try:
                runner.teardown()
            except Exception:
                log.warning("关闭并行页面失败", exc_info=True)
            reset_driver(delete_session=False)

        chains = getattr(runner, "model_chains", [])
        accepted = 0
        for i, mat in enumerate(materials):
            text = results[i] if i < len(results) else None
            chain = chains[i] if i < len(chains) else None
            accepted += self._save_fast(mat, text, compliant=compliant, web=True,
                                        chain=chain or {"channel": "unknown"})
        return accepted


def _web_slots(materials, cfg):
    from config.story import WEB_MAX_ACTIVE_PAGES
    return min(len(materials), int(cfg.get("parallel_tabs", 1) or 1),
               max(1, int(WEB_MAX_ACTIVE_PAGES or 1)))


@contextmanager
def _progress_panel(total, render, reset, *, rich):
    """界面回调和终端 Rich 二选一，异常和取消也会关闭进度面板。"""
    reset()
    if rich:
        try:
            from rich_progress import create_rich_progress
            draw, close, panel = create_rich_progress(total)
            if panel is not None:
                render, reset = draw, close
        except Exception:
            log.debug("使用简易进度显示", exc_info=True)
    try:
        yield render
    finally:
        reset()


def _api_batch(workflow, materials, render, reset, *, quality=False, compliant=None):
    """API 首稿和重试共用一个队列。每项显式继承任务路由与取消上下文。"""
    from config import story as cfg
    from story_generation import generate_story_parallel

    total = len(materials)
    if not total:
        reset()
        return 0

    retry = compliant is not None
    limit = min(total, 5 if retry else max(1, cfg.STORY_GENERATE_CONCURRENCY))
    low = high = limit
    if not retry and cfg.STORY_GENERATE_CONCURRENCY_AUTO:
        high = min(total, max(1, cfg.STORY_GENERATE_CONCURRENCY_MAX))
        low = min(high, max(1, cfg.STORY_GENERATE_CONCURRENCY_MIN))
        limit = min(high, max(low, limit))

    progress = {}
    pending = {}
    success = failures = accepted = submitted = 0

    def generate(mat):
        check_cancel()
        if quality:
            return workflow._run_one_story_quality(mat)
        return generate_story_parallel(
            mat["title"], mat["answer"], mat["index"], progress, recipe=mat.get("recipe"),
            author=getattr(workflow, "author", None))

    with _progress_panel(total, render, reset, rich=not quality) as draw, \
            ThreadPoolExecutor(max_workers=high) as pool:
        while submitted < total or pending:
            while submitted < total and len(pending) < limit:
                check_cancel()
                mat = materials[submitted]
                submitted += 1
                index = mat.get("index")
                if quality and index is not None:
                    title = mat.get("title") or ""
                    progress[index] = {"status": "生成中", "chars": 0, "elapsed": 0,
                                       "title": title[:20] + ("..." if len(title) > 20 else "")}
                pending[pool.submit(copy_context().run, generate, mat)] = (mat, time.monotonic())

            done, _ = wait(pending, timeout=2, return_when=FIRST_COMPLETED)
            check_cancel()
            draw(progress, total)
            for future in done:
                mat, started = pending.pop(future)
                index = mat.get("index")
                try:
                    result = future.result()
                    if quality:
                        ok = bool(result)
                    else:
                        chain = (progress.get(index) or {}).get("model_chain")
                        ok = workflow._save_fast(mat, result, compliant=compliant,
                                                 chain=chain or {"channel": "unknown"})
                except (WorkflowCancelled, WebInteractionError):
                    for task in pending:
                        task.cancel()
                    raise
                except Exception:
                    ok = False
                    mat.update(story=None, ok=False)
                    log.exception("生成异常 #%s", index)

                if quality and index is not None:
                    progress[index].update(status="✓ 完成" if ok else "❌ 失败",
                                           chars=len(mat.get("story") or ""),
                                           elapsed=time.monotonic() - started)
                accepted += ok
                success = success + 1 if ok else 0
                failures = 0 if ok else failures + 1
                if failures >= 2 and limit > low:
                    limit -= 1
                    failures = 0
                    log.warning("API 并发自动降至 %s", limit)
                elif success >= max(4, limit * 2) and limit < high:
                    limit += 1
                    success = 0
                    log.info("API 并发自动升至 %s", limit)
        draw(progress, total)
    return accepted
