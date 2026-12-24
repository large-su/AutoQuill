# ============================================================
# workflows/BatchGenerationMixin — 批量生成与批量重试调度（并行/串行双通道）
# P0 拆分自 WorkflowBase；方法体逐字搬运未改动。
# 行为守护：tests/test_zhihu_workflow 的源码锚点断言 + 全量回归。
# ============================================================

import os
import inspect
import logging
import time
from datetime import datetime

log = logging.getLogger(__name__)


def _save_accepts_model_chain(save_fn):
    """检查 save_story_file 是否接受 model_chain（兼容旧签名 mock）。"""
    try:
        sig = inspect.signature(save_fn)
    except (TypeError, ValueError):
        return True
    param = sig.parameters.get("model_chain")
    if param is not None and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY):
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD
               for p in sig.parameters.values())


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

    # ============================================================
    # 质量优先批量生成（v4.7.2 回顾：旧批量曾为效率牺牲质量；
    # 本组方法与单轮链路同质：每篇走带失败原因反馈的重试循环）
    # ============================================================

    def _run_one_story_quality(self, mat):
        """与单轮共用生成入口。保留未通过的候选稿及其原因。"""
        from core.story_text import validate_story_format
        use_studio = getattr(self, '_should_use_story_studio', None)
        if use_studio and use_studio():
            story, ok = self.generate_story_studio(mat['title'], mat['answer'])
            mat['studio_meta'] = self.last_studio_meta
        else:
            self.last_studio_meta = None
            story, ok = self.generate_story_with_retry(mat['title'], mat['answer'])
        mat['failure_reason'] = '' if ok else (
            getattr(self, 'last_failure_reason', '') or '故事生成或检查未通过')
        if not story:
            mat['story'] = None
            mat['ok'] = False
            return False
        mat['story'] = story
        mat['ok'] = ok
        # 并发下显式读取本线程刚生成的归属，避免 save_story_file 稍后
        # 读取被其他线程覆盖的共享 self._last_story_model_chain
        getter = getattr(self, '_get_last_story_model_chain', None)
        if callable(getter):
            try:
                model_chain = getter()
            except Exception:
                model_chain = None
            if model_chain is None:
                model_chain = getattr(self, '_last_story_model_chain', None)
        elif getter is not None:
            model_chain = getter
        else:
            model_chain = getattr(self, '_last_story_model_chain', None)
        if model_chain is None:
            model_chain = {'channel': 'unknown'}
        if _save_accepts_model_chain(self.save_story_file):
            try:
                mat['md_path'] = self.save_story_file(
                    story, mat['index'], model_chain=model_chain)
            except TypeError:
                # mock 的签名常为 (*args, **kwargs)，但 side_effect 可能是旧签名
                mat['md_path'] = self.save_story_file(story, mat['index'])
        else:
            mat['md_path'] = self.save_story_file(story, mat['index'])
        fmt_score, is_valid, _ = validate_story_format(story)
        mat['format_score'] = fmt_score
        return ok

    def _batch_generate_api_quality(self, materials, print_progress_fn,
                                    reset_progress_fn):
        """API 并行生成（质量优先版）：并发外壳 + 每篇单轮口径的反馈重试。

        并发提交 generate_story_with_retry，保留不伤质量的效率点
        （API 多线程并行；每篇重试 2-3 次的成本互不阻塞）。
        """
        from concurrent.futures import (ThreadPoolExecutor, wait,
                                 FIRST_COMPLETED)
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
        from config.story import (
            STORY_GENERATE_CONCURRENCY, STORY_GENERATE_CONCURRENCY_AUTO,
            STORY_GENERATE_CONCURRENCY_MAX, STORY_GENERATE_CONCURRENCY_MIN,
        )

        if not materials:
            reset_progress_fn()
            return

        base_workers = min(len(materials), max(1, STORY_GENERATE_CONCURRENCY))
        if STORY_GENERATE_CONCURRENCY_AUTO:
            max_workers = min(len(materials),
                              max(1, STORY_GENERATE_CONCURRENCY_MAX))
            min_workers = min(max_workers,
                              max(1, STORY_GENERATE_CONCURRENCY_MIN))
            current_limit = min(max_workers, max(min_workers, base_workers))
            log.info(f"  质量优先·API 并行生成：自适应并发 {current_limit}"
                     f"（范围 {min_workers}-{max_workers}，每篇带反馈重试）")
        else:
            max_workers = base_workers
            min_workers = base_workers
            current_limit = base_workers
            log.info(f"  质量优先·API 并行生成：并发 {current_limit}"
                     f"（每篇带反馈重试）")

        progress = {}
        reset_progress_fn()
        task_started = {}
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_to_mat = {}
            next_index = 0
            success_streak = 0
            fail_streak = 0

            def _progress_title(mat):
                title = str(mat.get('title') or '')
                return title[:20] + '...' if len(title) > 20 else title

            def _submit_until_capacity():
                nonlocal next_index
                while (next_index < len(materials)
                       and len(future_to_mat) < current_limit):
                    mat = materials[next_index]
                    next_index += 1
                    idx = mat.get('index')
                    if idx is not None:
                        progress[idx] = {
                            'status': '生成中',
                            'chars': 0,
                            'elapsed': 0,
                            'title': _progress_title(mat),
                        }
                        task_started[idx] = time.time()
                    from contextvars import copy_context
                    future_to_mat[pool.submit(
                        copy_context().run,
                        self._run_one_story_quality, mat)] = mat

            _submit_until_capacity()
            while future_to_mat:
                done, _ = wait(future_to_mat, timeout=2,
                               return_when=FIRST_COMPLETED)
                print_progress_fn(progress, len(materials))
                if not done:
                    continue
                for future in done:
                    mat = future_to_mat.pop(future)
                    idx = mat.get('index')
                    try:
                        ok = future.result()
                    except (WorkflowCancelled, WebInteractionError):
                        for pending in future_to_mat:
                            pending.cancel()
                        raise
                    except Exception as e:
                        ok = False
                        mat['story'] = None
                        mat['ok'] = False
                        log.error(f"  #{idx} 生成异常：{e}")
                    if idx is not None:
                        entry = progress.get(idx) or {
                            'status': '',
                            'chars': 0,
                            'elapsed': 0,
                            'title': _progress_title(mat),
                        }
                        entry.update({
                            'status': '✓ 完成' if ok else '❌ 失败',
                            'chars': len(mat.get('story') or '') if mat.get('story') else 0,
                            'elapsed': max(
                                0.0,
                                time.time() - task_started.get(idx, time.time())),
                        })
                        progress[idx] = entry
                    if ok:
                        log.info(f"  ✓ #{idx} 完成："
                                 f"{mat['title'][:24]}...")
                    else:
                        log.warning(f"  ✗ #{idx} 多次重试仍不合格"
                                    f"（{mat['title'][:24]}...）")

                    if ok:
                        success_streak += 1
                        fail_streak = 0
                    else:
                        fail_streak += 1
                        success_streak = 0
                    if STORY_GENERATE_CONCURRENCY_AUTO:
                        if fail_streak >= 2 and current_limit > min_workers:
                            current_limit -= 1
                            fail_streak = 0
                            log.warning(
                                f"  质量优先·API 并发自动降至 {current_limit}")
                        elif (success_streak >= max(4, current_limit * 2)
                              and current_limit < max_workers):
                            current_limit += 1
                            success_streak = 0
                            log.info(
                                f"  质量优先·API 并发自动升至 {current_limit}")
                _submit_until_capacity()
        print_progress_fn(progress, len(materials))
        reset_progress_fn()
        print()

    def _batch_generate_web_quality(self, materials):
        """同篇修订复用单会话，下一篇开始前仅切新上下文（零自动删会话）。"""
        from web_drivers import reset_driver
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
        try:
            for index, mat in enumerate(materials):
                if index:
                    try:
                        reset_driver(delete_session=False)
                    except (WorkflowCancelled, WebInteractionError):
                        raise
                    except Exception:
                        log.warning("切换上一篇写作上下文失败", exc_info=True)
                log.info(f"  质量优先·Web 单页串行生成 #{mat['index']}："
                         f"{mat['title'][:40]}...")
                self._run_one_story_quality(mat)
        finally:
            # 无论正常完成还是中断/限流，均释放单页句柄（零自动删会话）
            try:
                reset_driver(delete_session=False)
            except Exception:
                pass

    @staticmethod
    def _apply_prior_to_scores(scored):
        """批量择优排序叠加账号题材先验（发布 top N 向口碑题材倾斜）。

        乘数来自 feedback_loop.topic_genre_multiplier（题材先验/全局中位），
        无数据/未知题材恒为 1.0；失败不阻断评分流程。
        返回新排序后的列表。
        """
        from config.story import TOPIC_PRIOR_IN_SCORE
        if not scored or not TOPIC_PRIOR_IN_SCORE:
            return scored
        try:
            from core.feedback_loop import topic_genre_multiplier
        except Exception:
            return scored
        for it in scored:
            try:
                boost = topic_genre_multiplier(it.get('title') or '')
            except Exception:
                boost = 1.0
            it['prior_boost'] = round(boost, 3)
            it['score_weighted'] = round(
                (it.get('score') or 0) * boost, 2)
        scored.sort(key=lambda it: it.get('score_weighted',
                                       it.get('score') or 0),
                    reverse=True)
        return scored

    @staticmethod
    def _get_gen_concurrency():
        """读取故事并行生成的并发数配置。"""
        from config.story import STORY_GENERATE_CONCURRENCY
        return STORY_GENERATE_CONCURRENCY

    def _batch_generate_api(self, materials, print_progress_fn,
                            reset_progress_fn):
        """API 并行生成"""
        from concurrent.futures import (
            ThreadPoolExecutor, wait, FIRST_COMPLETED
        )
        from story_generation import generate_story_parallel

        base_workers = min(len(materials), self._get_gen_concurrency())
        from config.story import (
            STORY_GENERATE_CONCURRENCY_AUTO,
            STORY_GENERATE_CONCURRENCY_MIN,
            STORY_GENERATE_CONCURRENCY_MAX,
        )

        if STORY_GENERATE_CONCURRENCY_AUTO:
            max_workers = min(
                len(materials),
                max(1, STORY_GENERATE_CONCURRENCY_MAX)
            )
            min_workers = min(
                max_workers,
                max(1, STORY_GENERATE_CONCURRENCY_MIN)
            )
            current_limit = min(max_workers, max(min_workers, base_workers))
            log.info(f"  并发数：自适应 {current_limit}"
                     f"（范围 {min_workers}-{max_workers}）")
        else:
            current_limit = base_workers
            max_workers = base_workers
            min_workers = base_workers
            log.info(f"  并发数：{max_workers}")

        progress = {}
        reset_progress_fn()

        # ★ 尝试启用 Rich 美化进度面板
        try:
            from rich_progress import create_rich_progress
            _rich_render, _rich_teardown, _rich_panel = create_rich_progress(
                len(materials)
            )
            if _rich_panel is not None:
                print_progress_fn = _rich_render
                reset_progress_fn = lambda: None  # rich 不需要 reset
            else:
                _rich_teardown = lambda: None
        except Exception:
            _rich_panel = None
            _rich_teardown = lambda: None

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_to_mat = {}

            next_index = 0
            success_streak = 0
            fail_streak = 0

            def _submit_until_capacity():
                nonlocal next_index
                from contextvars import copy_context
                while (next_index < len(materials)
                       and len(future_to_mat) < current_limit):
                    mat = materials[next_index]
                    next_index += 1
                    future = pool.submit(
                        copy_context().run,
                        generate_story_parallel,
                        mat['title'], mat['answer'], mat['index'],
                        progress, recipe=mat.get('recipe'),
                        author=getattr(self, "author", None),
                    )
                    future_to_mat[future] = mat

            _submit_until_capacity()

            while future_to_mat:
                done, _ = wait(
                    future_to_mat,
                    timeout=2,
                    return_when=FIRST_COMPLETED,
                )
                print_progress_fn(progress, len(materials))
                if not done:
                    continue

                for future in done:
                    mat = future_to_mat.pop(future)
                    ok = False
                    try:
                        story = future.result()
                        if self._record_fast_story(mat, story):
                            mat['md_path'] = self.save_story_file(
                                story, mat['index'],
                                model_chain=(progress.get(mat['index']) or {}).get('model_chain') or
                                            {'channel': 'unknown'},
                            )
                            ok = True
                        else:
                            log.warning("  任务 %s 生成结果不合格：%s",
                                        mat['index'], mat.get('failure_reason', '无正文'))
                    except Exception as e:
                        mat['story'] = None
                        log.error(f"  任务 {mat['index']} 异常：{e}")

                    if ok:
                        success_streak += 1
                        fail_streak = 0
                    else:
                        fail_streak += 1
                        success_streak = 0

                    if STORY_GENERATE_CONCURRENCY_AUTO:
                        if fail_streak >= 2 and current_limit > min_workers:
                            current_limit -= 1
                            fail_streak = 0
                            log.warning(f"  API 并发自动降至 {current_limit}")
                        elif (success_streak >= max(4, current_limit * 2)
                              and current_limit < max_workers):
                            current_limit += 1
                            success_streak = 0
                            log.info(f"  API 并发自动升至 {current_limit}")

                _submit_until_capacity()

        print_progress_fn(progress, len(materials))
        reset_progress_fn()
        _rich_teardown()  # ★ 关闭 Rich 面板
        print()

    def _batch_generate_web(self, materials):
        """Web 生成入口：v6.6 默认受 WEB_MAX_ACTIVE_PAGES=1 约束，强制单页串行防多开风控。"""
        from config import WEB_DRIVER_NAME, WEB_DRIVERS
        from config.story import WEB_MAX_ACTIVE_PAGES
        drv_cfg = WEB_DRIVERS[WEB_DRIVER_NAME]
        max_tabs = min(int(drv_cfg.get("parallel_tabs", 1) or 1),
                       max(1, int(WEB_MAX_ACTIVE_PAGES or 1)))
        if max_tabs > 1 and len(materials) > 1:
            self._batch_generate_web_parallel(materials, drv_cfg)
        else:
            self._batch_generate_web_serial(materials)

    def _batch_generate_web_parallel(self, materials, drv_cfg):
        """Web 并行生成（DOM 版：共享 context 的 N 个独立页面）。

        每 slot 一个独立 driver 实例（create_driver），单线程主循环
        轮询派发/收集（web_drivers/parallel.py），与 API 并行
        ThreadPoolExecutor 不同：页面操作必须单线程。
        """
        from story_prompt import build_story_prompt
        from story_generation import _load_author_profile_or_none
        from core.story_text import clean_story_output, fix_story_format
        from web_drivers.parallel import ParallelWebRunner
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled

        from config.story import WEB_MAX_ACTIVE_PAGES
        max_tabs = min(int(drv_cfg.get("parallel_tabs", 2) or 1),
                       max(1, int(WEB_MAX_ACTIVE_PAGES or 1)))
        num_slots = min(max_tabs, len(materials))
        threshold = drv_cfg.get("consecutive_fail_threshold", 2)
        scan_interval = drv_cfg.get("scan_interval", 2)

        log.info(f"  启用并行模式：{num_slots} 个页面 "
                 f"（总任务 {len(materials)} 个）")

        # 构造 prompt 任务列表（与串行 _generate_web_short_form
        # 一致地注入作者文风——旧版并行漏传，此处对齐）
        author = getattr(self, "author", None)
        tasks = []
        for mat in materials:
            full_prompt, _mode = build_story_prompt(
                mat['title'], mat['answer'], recipe=mat.get('recipe'),
                author_profile=_load_author_profile_or_none(author),
            )
            tasks.append((full_prompt, mat))

        runner = ParallelWebRunner(
            num_slots=num_slots,
            threshold=threshold,
            scan_interval=scan_interval,
        )
        results = []
        try:
            runner.setup()
            results = runner.run(tasks)
        except (WebInteractionError, WorkflowCancelled):
            raise
        except Exception as e:
            log.error(f"并行运行器异常：{e}")
        finally:
            try:
                runner.teardown()
            except Exception as e:
                log.warning(f"teardown 异常：{e}")

        # 映射结果回 materials（与串行同款清洗与保存）
        for i, mat in enumerate(materials):
            story = results[i] if i < len(results) else None
            if self._record_fast_story(mat, story):
                story = fix_story_format(clean_story_output(story))
                # DOM replies are normalized after their initial eligibility;
                # recheck the final body before it becomes a candidate.
                if not self._record_fast_story(mat, story):
                    log.warning("  ✗ 任务 %s 清洗后不合格：%s", mat['index'], mat['failure_reason'])
                    continue
                mat['story'] = story
                chains = getattr(runner, 'model_chains', [])
                mat['md_path'] = self.save_story_file(
                    story, mat['index'],
                    model_chain=(chains[i] if i < len(chains) else None) or {'channel': 'unknown'})
                log.info(f"  ✓ 任务 {mat['index']} 并行生成成功"
                         f"（{len(story)} 字符）")
            else:
                log.warning("  ✗ 任务 %s 生成失败：%s", mat['index'],
                            mat.get('failure_reason', '无正文'))

        from web_drivers import reset_driver
        reset_driver()  # 兜底关单例页（并行本身不用单例）

    def _batch_generate_web_serial(self, materials):
        """Web 串行生成：每篇独立会话，篇内追问复用，篇末清理。"""
        from core.story_text import clean_story_output, fix_story_format
        from web_drivers.browser_pool import WorkflowCancelled, WebInteractionError

        for i, mat in enumerate(materials):
            log.info(f"\n  Web 串行生成 {i+1}/{len(materials)}："
                     f"{mat['title'][:40]}...")
            try:
                story = self._generate_web(
                    mat['title'], mat['answer'],
                    recipe=mat.get('recipe')
                )
                if self._record_fast_story(mat, story):
                    story = fix_story_format(clean_story_output(story))
                    if not self._record_fast_story(mat, story):
                        log.warning("    ✗ 清洗后不合格：%s", mat['failure_reason'])
                        continue
                    mat['story'] = story
                    mat['md_path'] = self.save_story_file(
                        story, mat['index']
                    )
                    log.info(f"    ✓ 生成成功（{len(story)} 字符）")
                else:
                    log.warning("    ✗ 生成失败：%s", mat.get('failure_reason', '无正文'))
            except (WorkflowCancelled, WebInteractionError):
                raise
            except Exception as e:
                mat['story'] = None
                log.error(f"    ✗ 异常：{e}")
            finally:
                # 每篇文章独立上下文边界：关页释放，零自动远端删会话
                from web_drivers import reset_driver
                reset_driver(delete_session=False)

    def _batch_retry_api(self, non_compliant, compliant,
                         print_progress_fn, reset_progress_fn):
        """API 并行重试不合规文章"""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from story_generation import generate_story_parallel
        from core.story_text import validate_story_format

        retried_ok = 0
        retry_progress = {}
        reset_progress_fn()

        # ★ 尝试启用 Rich 美化进度面板
        try:
            from rich_progress import create_rich_progress
            _rich_render, _rich_teardown, _rich_panel = create_rich_progress(
                len(non_compliant)
            )
            if _rich_panel is not None:
                print_progress_fn = _rich_render
                reset_progress_fn = lambda: None
            else:
                _rich_teardown = lambda: None
        except Exception:
            _rich_panel = None
            _rich_teardown = lambda: None

        with ThreadPoolExecutor(
            max_workers=min(len(non_compliant), 5)
        ) as pool:
            from contextvars import copy_context
            future_to_mat = {}
            for mat in non_compliant:
                future = pool.submit(
                    copy_context().run,
                    generate_story_parallel,
                    mat['title'], mat['answer'], mat['index'],
                    retry_progress, recipe=mat.get('recipe'),
                    author=getattr(self, "author", None),
                )
                future_to_mat[future] = mat

            all_done = False
            while not all_done:
                time.sleep(2)
                print_progress_fn(retry_progress, len(non_compliant))
                all_done = all(
                    future.done()
                    or '完成' in retry_progress.get(
                        mat['index'], {}
                    ).get('status', '')
                    or '❌' in retry_progress.get(
                        mat['index'], {}
                    ).get('status', '')
                    or '超时' in retry_progress.get(
                        mat['index'], {}
                    ).get('status', '')
                    for future, mat in future_to_mat.items()
                )

            for future in as_completed(future_to_mat):
                mat = future_to_mat[future]
                try:
                    retry_story = future.result()
                    if self._record_fast_story(mat, retry_story):
                        retry_fmt = mat['format_score']
                        if retry_fmt > 0:
                            mat['story'] = retry_story
                            mat['format_score'] = retry_fmt
                            mat['md_path'] = self.save_story_file(
                                retry_story, f"{mat['index']}_retry",
                                model_chain=(retry_progress.get(mat['index']) or {}).get('model_chain') or
                                            {'channel': 'unknown'},
                            )
                            compliant.append(mat)
                            retried_ok += 1
                            log.info(f"  ✓ 任务 {mat['index']} "
                                     f"重试合规（{retry_fmt}/10）")
                        else:
                            log.info(f"  ✗ 任务 {mat['index']} "
                                     f"重试仍不合规，标记废稿")
                except Exception as e:
                    log.error(f"  任务 {mat['index']} 重试异常：{e}")

        reset_progress_fn()
        _rich_teardown()  # ★ 关闭 Rich 面板
        print()
        return retried_ok

    def _batch_retry_web(self, non_compliant, compliant):
        """Web 重试入口：受 WEB_MAX_ACTIVE_PAGES 约束，默认单页串行防多开风控。

        逻辑与 _batch_generate_web 类似，但多一步 format_score 比较：
        只有重试版本的 fmt_score 严格大于原版本才采用。
        """
        from config import WEB_DRIVER_NAME, WEB_DRIVERS
        from config.story import WEB_MAX_ACTIVE_PAGES
        drv_cfg = WEB_DRIVERS[WEB_DRIVER_NAME]
        max_tabs = min(int(drv_cfg.get("parallel_tabs", 1) or 1),
                       max(1, int(WEB_MAX_ACTIVE_PAGES or 1)))
        if max_tabs > 1 and len(non_compliant) > 1:
            return self._batch_retry_web_parallel(
                non_compliant, compliant, drv_cfg)
        return self._batch_retry_web_serial(non_compliant, compliant)

    def _batch_retry_web_parallel(self, non_compliant, compliant, drv_cfg):
        """Web 并行重试不合规文章（复用并行调度器，保留 fmt_score 严格大于语义）。"""
        from story_prompt import build_story_prompt
        from story_generation import _load_author_profile_or_none
        from core.story_text import clean_story_output, fix_story_format
        from web_drivers.parallel import ParallelWebRunner
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
        from config.story import WEB_MAX_ACTIVE_PAGES

        max_tabs = min(int(drv_cfg.get("parallel_tabs", 2) or 1),
                       max(1, int(WEB_MAX_ACTIVE_PAGES or 1)))
        num_slots = min(max_tabs, len(non_compliant))
        threshold = drv_cfg.get("consecutive_fail_threshold", 2)
        scan_interval = drv_cfg.get("scan_interval", 2)

        log.info(f"  并行重试：{num_slots} 个页面 "
                 f"（共 {len(non_compliant)} 篇不合规）")

        author = getattr(self, "author", None)
        tasks = []
        for mat in non_compliant:
            full_prompt, _mode = build_story_prompt(
                mat['title'], mat['answer'], recipe=mat.get('recipe'),
                author_profile=_load_author_profile_or_none(author),
            )
            tasks.append((full_prompt, mat))

        runner = ParallelWebRunner(
            num_slots=num_slots,
            threshold=threshold,
            scan_interval=scan_interval,
        )
        results = []
        try:
            runner.setup()
            results = runner.run(tasks)
        except (WebInteractionError, WorkflowCancelled):
            raise
        except Exception as e:
            log.error(f"并行重试运行器异常：{e}")
        finally:
            try:
                runner.teardown()
            except Exception as e:
                log.warning(f"teardown 异常：{e}")

        retried_ok = 0
        for i, mat in enumerate(non_compliant):
            retry_story = results[i] if i < len(results) else None
            if retry_story:
                retry_story = fix_story_format(
                    clean_story_output(retry_story)
                )
                if self._record_fast_story(mat, retry_story):
                    retry_fmt = mat['format_score']
                    if retry_fmt > 0:
                        mat['story'] = retry_story
                        mat['format_score'] = retry_fmt
                        chains = getattr(runner, 'model_chains', [])
                        mat['md_path'] = self.save_story_file(
                            retry_story, f"{mat['index']}_retry",
                            model_chain=(chains[i] if i < len(chains) else None) or {'channel': 'unknown'}
                        )
                        compliant.append(mat)
                        retried_ok += 1
                        log.info(f"  ✓ 任务 {mat['index']} 重试合规（{retry_fmt}/10）")
                else:
                    log.info(f"  ✗ 任务 {mat['index']} 重试仍不合规，标记废稿")
            else:
                log.error(f"  任务 {mat['index']} 重试失败")

        from web_drivers import reset_driver
        reset_driver()  # 兜底关单例页
        return retried_ok

    def _batch_retry_web_serial(self, non_compliant, compliant):
        """Web 串行重试不合规文章（原有逻辑）"""
        from core.story_text import clean_story_output, fix_story_format
        from web_drivers.browser_pool import WorkflowCancelled, WebInteractionError

        retried_ok = 0
        for mat in non_compliant:
            log.info(f"  Web 重试 {mat['index']}："
                     f"{mat['title'][:40]}...")
            try:
                retry_story = self._generate_web(
                    mat['title'], mat['answer'],
                    recipe=mat.get('recipe')
                )
                if retry_story:
                    retry_story = fix_story_format(
                        clean_story_output(retry_story)
                    )
                    if self._record_fast_story(mat, retry_story):
                        retry_fmt = mat['format_score']
                        if retry_fmt > 0:
                            mat['story'] = retry_story
                            mat['format_score'] = retry_fmt
                            mat['md_path'] = self.save_story_file(
                                retry_story, f"{mat['index']}_retry"
                            )
                            compliant.append(mat)
                            retried_ok += 1
                            log.info(f"  ✓ 重试合规（{retry_fmt}/10）")
                    else:
                        log.info("  ✗ 重试仍不合规，标记废稿")
            except (WorkflowCancelled, WebInteractionError):
                raise
            except Exception as e:
                log.error(f"  重试异常：{e}")
            finally:
                from web_drivers import reset_driver
                reset_driver(delete_session=False)
        return retried_ok
