# ============================================================
# workflows/GenerationMixin — 单篇生成编排：API/Web 分发、带失败原因反馈的重试循环
# P0 拆分自 WorkflowBase；方法体逐字搬运未改动。
# 行为守护：tests/test_zhihu_workflow 的源码锚点断言 + 全量回归。
# ============================================================

import os
import logging
import threading
import time
import weakref
from datetime import datetime

log = logging.getLogger(__name__)

# 每线程独立的 model_chain 存储：批量 API 并发下多篇共享同一实例，
# 不能再只靠实例属性（会串线）。WeakKeyDictionary 以实例为键，按线程隔离。
_STORY_CHAIN_LOCAL = threading.local()


def _story_chain_map():
    mapping = getattr(_STORY_CHAIN_LOCAL, 'chains', None)
    if mapping is None:
        mapping = weakref.WeakKeyDictionary()
        _STORY_CHAIN_LOCAL.chains = mapping
    return mapping


class GenerationMixin:
    @property
    def _generation_state(self):
        # One workflow instance can serve several concurrent API slots.
        return self.__dict__.setdefault('_slot_state', threading.local())

    @property
    def last_studio_meta(self):
        return getattr(self._generation_state, 'studio_meta', None)

    @last_studio_meta.setter
    def last_studio_meta(self, meta):
        self._generation_state.studio_meta = meta

    @property
    def last_failure_reason(self):
        return getattr(self._generation_state, 'failure_reason', '')

    @last_failure_reason.setter
    def last_failure_reason(self, reason):
        self._generation_state.failure_reason = reason

    def _should_use_story_studio(self):
        from config.story import STORY_STUDIO_ENABLE
        # Respect custom workflow implementations of either classic entry point.
        return (STORY_STUDIO_ENABLE and not getattr(self, '_disable_story_studio', False)
                and getattr(self.generate_story_with_retry, '__func__', None)
                is GenerationMixin.generate_story_with_retry
                and getattr(self.generate_story, '__func__', None) is GenerationMixin.generate_story)

    def generate_story_studio(self, title, answer):
        from core.story_studio import run_story_studio
        result = run_story_studio(title, answer, author=getattr(self, 'author', None))
        self._set_last_story_model_chain(result['model_chain'])
        self.last_failure_reason = result['failure_reason']
        self.last_studio_meta = result['studio_meta']
        return result['story'], result['ok']

    @property
    def _last_story_model_chain(self):
        """当前线程的 model_chain；兼容旧单线程代码直接读写该属性。"""
        try:
            mapping = _story_chain_map()
            if self in mapping:
                return mapping[self]
        except TypeError:
            pass
        return self.__dict__.get('_last_story_model_chain')

    @_last_story_model_chain.setter
    def _last_story_model_chain(self, chain):
        self._set_last_story_model_chain(chain)

    def _set_last_story_model_chain(self, chain):
        """写入当前线程的 model_chain，并同步写实例属性兼容旧调用方。"""
        self.__dict__['_last_story_model_chain'] = chain
        try:
            _story_chain_map()[self] = chain
        except TypeError:
            pass

    def _get_last_story_model_chain(self):
        """读取当前线程的 model_chain，缺失时回退旧实例属性。"""
        try:
            mapping = _story_chain_map()
            if self in mapping:
                return mapping[self]
        except TypeError:
            pass
        return self.__dict__.get('_last_story_model_chain')

    def generate_story(self, question_title, top_answer, recipe=None,
                       feedback=None, previous_story=None):
        """根据 LLM_MODE 分发到 API 或 Web 模式生成故事。

        feedback：重试修正反馈（str 或 str 列表，可选），透传给 prompt
        构建，供模型在新一轮生成中针对性修正上一版的问题。
        """
        from config import LLM_MODE

        log.info("=" * 50)
        log.info(f"步骤 3：生成故事（模式：{LLM_MODE}）")
        if recipe:
            log.info(f"  配方模式：[{recipe.get('genre', '?')}] "
                     f"{recipe.get('hook', '?')[:25]}")
        # 如果已加载了元知识，提示一下
        log.info("=" * 50)

        if LLM_MODE == "api":
            if previous_story is None:
                return self._generate_api(question_title, top_answer, recipe,
                                          feedback=feedback)
            return self._generate_api(question_title, top_answer, recipe,
                                      feedback=feedback,
                                      previous_story=previous_story)
        else:
            # Web 通道带断路器与 API 自动降级（P1：8/29 DeepSeek 前端
            # 改版 3 连败教训；同任务内连续失败 N 次后跳过 Web 直走 API）
            if previous_story is None:
                return self._generate_web_with_failover(
                    question_title, top_answer, recipe, feedback=feedback)
            return self._generate_web_with_failover(
                question_title, top_answer, recipe, feedback=feedback,
                previous_story=previous_story)

    def _generate_api(self, question_title, top_answer, recipe=None,
                      feedback=None, previous_story=None):
        """API 模式：流式 HTTP 请求"""
        from story_generation import generate_story
        from core.story_model_index import api_chain

        author = getattr(self, "author", None)
        model_chain = api_chain()
        kwargs = dict(recipe=recipe, author=author, feedback=feedback)
        if previous_story is not None:
            kwargs['previous_story'] = previous_story
        story = generate_story(question_title, top_answer, **kwargs)
        if not story:
            log.error("API 生成失败")
            from desktop_utils import focus_edge
            fallback = input("切换到网页模式重试？(y/n) >> ").strip().lower()
            if fallback == 'y':
                focus_edge()
                if previous_story is None:
                    return self._generate_web(
                        question_title, top_answer, recipe, feedback=feedback)
                return self._generate_web(
                    question_title, top_answer, recipe, feedback=feedback,
                    previous_story=previous_story
                )
            return None
        self._set_last_story_model_chain(model_chain)
        return story

    def _generate_web(self, question_title, top_answer, recipe=None,
                      feedback=None, previous_story=None):
        """Web 模式：通过 Web Driver 操控 LLM 网站（单轮生成）"""
        if previous_story is None:
            return self._generate_web_short_form(
                question_title, top_answer, recipe, feedback=feedback)
        return self._generate_web_short_form(
            question_title, top_answer, recipe, feedback=feedback,
            previous_story=previous_story
        )

    _WEB_BREAK_HINTS = (
        "找不到", "输入框", "前端可能改版", "站点打开失败",
        "发送失败", "页面状态", "可能需要人工介入",
    )

    def _generate_web_with_failover(self, question_title, top_answer,
                                    recipe=None, feedback=None,
                                    previous_story=None):
        """Web 生成，带「前端改版/输入框丢失」类故障的自动降级。

        - 单次失败：告警并立即用 API 通道补跑本轮（需已配置 API Key）
        - 连续失败 >= WEB_FAILOVER_MAX_CONSECUTIVE：本轮剩余尝试跳过
          Web 直走 API（断路器），避免每次尝试都白等页面重试
        - 非故障类异常（风控/超时等）照旧抛出，不吞错误
        """
        from config.story import (WEB_FAILOVER_TO_API,
                                  WEB_FAILOVER_MAX_CONSECUTIVE)
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
        fails = getattr(self, "_web_fail_consecutive", 0)
        if WEB_FAILOVER_TO_API and fails >= WEB_FAILOVER_MAX_CONSECUTIVE:
            log.warning("Web 通道已连续失败 %d 次，本轮剩余尝试"
                        "自动降级到 API 通道", fails)
            if previous_story is None:
                return self._generate_api(question_title, top_answer, recipe,
                                          feedback=feedback)
            return self._generate_api(question_title, top_answer, recipe,
                                      feedback=feedback,
                                      previous_story=previous_story)
        try:
            if previous_story is None:
                story = self._generate_web(question_title, top_answer, recipe,
                                           feedback=feedback)
            else:
                story = self._generate_web(question_title, top_answer, recipe,
                                           feedback=feedback,
                                           previous_story=previous_story)
            self._web_fail_consecutive = 0
            return story
        except (WebInteractionError, WorkflowCancelled):
            # A confirmed sign-out needs the login guide; never disguise it as
            # a transient DOM fault and spend the user's API fallback.
            raise
        except RuntimeError as exc:
            msg = str(exc)
            is_break = any(h in msg for h in self._WEB_BREAK_HINTS)
            if WEB_FAILOVER_TO_API and is_break:
                self._web_fail_consecutive = fails + 1
                log.warning(
                    "Web 通道故障（%s…），自动降级到 API 通道"
                    "（连续第 %d 次）", msg[:70], self._web_fail_consecutive)
                if previous_story is None:
                    return self._generate_api(question_title, top_answer,
                                              recipe, feedback=feedback)
                return self._generate_api(question_title, top_answer,
                                          recipe, feedback=feedback,
                                          previous_story=previous_story)
            raise

    def _generate_web_short_form(self, question_title, top_answer, recipe=None,
                                 feedback=None, previous_story=None):
        """Web 短文模式：单轮 prompt 直接出正文"""
        from web_drivers import get_driver
        from story_prompt import build_story_prompt
        from story_generation import _load_author_profile_or_none

        author = getattr(self, "author", None)
        prompt_kwargs = dict(author_profile=_load_author_profile_or_none(author),
                             feedback=feedback)
        if previous_story is not None:
            prompt_kwargs['previous_story'] = previous_story
        full_prompt, mode_str = build_story_prompt(
            question_title, top_answer, recipe, **prompt_kwargs)
        log.info(f"  Prompt 模式：{mode_str}")

        driver = get_driver()
        story = driver.generate(full_prompt)
        from core.story_model_index import web_chain
        self._set_last_story_model_chain(web_chain(driver))
        return story

    @staticmethod
    def _format_format_failure(details):
        """把 validate_story_format 的 details 字典渲染成简短原因串。"""
        if not details:
            return ""
        parts = []
        for k, v in details.items():
            if k == "原因":
                parts.append(f"原因：{v}")
            else:
                parts.append(f"{k}：{v}")
        return "；".join(parts)

    def generate_story_with_retry(self, title, answer, max_attempts=None,
                                  min_length=500):
        """生成故事；仅必要边界失败时带反馈重试。

        带反馈的重试会把上一版的问题传给下一轮；经安全门槛的完整稿在
        全文编辑开启时可以定向修订，其余失败仍从头创作。

        达到 STORY_GENERATE_MAX_ATTEMPTS（默认 2）次仍未产出合格文本时，
        返回最高分版本（可能非空，调用方存盘供人工核对）且 ok=False。

        Web 通道同样做 clean_story_output + fix_story_format。
        题目明确的字数范围独立于可选全文精审；普通风格诊断不触发重写。
        返回 (story, ok)：ok=True 表示通过必要边界；ok=False 表示多次
        尝试仍未通过（story 为最高分版本）。
        """
        from config import LLM_MODE
        from config.story import STORY_EDITOR_ENABLE, STORY_GENERATE_MAX_ATTEMPTS
        from core.story_length import explicit_range_issue, is_explicit_short_form
        from core.story_text import (
            clean_story_output, fix_story_format, validate_story_format,
        )
        from core.originality import mandated_opening_issue, opening_copy_signals

        max_attempts = max_attempts or STORY_GENERATE_MAX_ATTEMPTS
        best = None            # 兜底：多次失败时返回更高分版本
        best_chain = None
        best_score = -1
        last_reason = None     # 上一轮失败原因（重试反馈）
        revision_source = None
        # 给调用方的最终失败原因与重试提示分开保存。重试提示可能含有
        # 原文引用，不适合直接放进自动化台账或界面。
        self.last_failure_reason = ""
        self._web_fail_consecutive = 0  # 每轮任务重置 Web 断路器计数
        requested_short_form = is_explicit_short_form(title)

        for attempt in range(max_attempts):
            generate_kwargs = {'feedback': last_reason}
            if revision_source is not None:
                generate_kwargs['previous_story'] = revision_source
            story = self.generate_story(title, answer, **generate_kwargs)
            revision_source = None
            if story and LLM_MODE == "web":
                story = fix_story_format(clean_story_output(story))

            if not story:
                last_reason = "生成失败（模型无输出）"
                self.last_failure_reason = last_reason
                log.warning("故事生成失败（无输出），第 %d/%d 次重试…",
                            attempt + 1, max_attempts)
                continue

            # A question's explicit short-form contract takes precedence over
            # the generic production-length floor.
            if not requested_short_form and len(story) < min_length:
                if best is None or len(story) > len(best):
                    best = story
                    best_chain = self._get_last_story_model_chain()
                last_reason = f"字数过短（仅 {len(story)} 字，要求至少 " \
                              f"{min_length} 字）"
                self.last_failure_reason = last_reason
                log.warning("故事过短（%d字），第 %d/%d 次重试…",
                            len(story), attempt + 1, max_attempts)
                continue

            # 开篇抄袭红线（2026-09-19）：本篇的起手方式是模仿参考文章的，
            # 模仿手法可以、抄开头不行——引言与参考开头连续重合达阈值即判抄，
            # 带反馈重写（重试仍命中则整轮弃稿，宁可不发也不冒险）。
            risk = opening_copy_signals(story, answer, question_title=title)
            if risk["risky"]:
                if best is None or len(story) > len(best):
                    best = story
                    best_chain = self._get_last_story_model_chain()
                last_reason = (
                    f"开篇与参考回答有 {risk['run']} 字连续重合"
                    f"（「{risk['snippet']}」）——只允许学参考的起手手法，"
                    f"句子、人物、道具、情节必须全部换新")
                self.last_failure_reason = "开篇与参考回答存在连续文本重合"
                log.warning("开篇疑似抄参考（连续 %d 字重合），第 %d/%d 次重试…",
                            risk["run"], attempt + 1, max_attempts)
                continue

            from core.story_text import story_content_issues
            content_issues = story_content_issues(story)
            if content_issues:
                last_reason = "正文内容检查未通过：" + "；".join(
                    i["message"] for i in content_issues[:3])
                self.last_failure_reason = last_reason
                log.warning("故事正文未通过内容检查，第 %d/%d 次重试…",
                            attempt + 1, max_attempts)
                continue

            opening_issue = mandated_opening_issue(title, story)
            if opening_issue:
                if best is None or len(story) > len(best):
                    best = story
                    best_chain = self._get_last_story_model_chain()
                last_reason = opening_issue['reason'] + '；' + opening_issue['feedback']
                self.last_failure_reason = "故事开头不符合题目要求：" + opening_issue['reason']
                revision_source = story
                log.warning("故事开头不符合题目要求，第 %d/%d 次修订…", attempt + 1, max_attempts)
                continue

            length_issue = explicit_range_issue(title, story)
            if length_issue:
                if best is None or len(story) > len(best):
                    best = story
                    best_chain = self._get_last_story_model_chain()
                last_reason = length_issue['reason'] + '；' + length_issue['feedback']
                self.last_failure_reason = "故事篇幅不符合题目要求：" + length_issue['reason']
                # This is a safe, deterministic revision of a complete draft.
                revision_source = story
                log.warning("故事篇幅不符合题目要求，第 %d/%d 次修订…", attempt + 1, max_attempts)
                continue

            fmt_score, is_valid, details = validate_story_format(story)
            if is_valid:
                if not STORY_EDITOR_ENABLE:
                    self.last_failure_reason = ""
                    return story, True
                from core.story_editor import review_story, revision_feedback
                review = review_story(title, story)
                if review['passed']:
                    self.last_failure_reason = ""
                    return story, True
                best, best_chain = story, self._get_last_story_model_chain()
                best_score = fmt_score
                if review['status'] == 'unavailable':
                    self.last_failure_reason = (
                        "全文编辑复核未完成：" + (review['reason'] or "未返回可用结果"))
                    log.warning("全文编辑复核未完成，留存本地稿并停止本篇发布：%s", review['reason'])
                    break
                last_reason = revision_feedback(review)
                problems = [issue.get('problem', '') for issue in review.get('issues') or []]
                self.last_failure_reason = (
                    "全文编辑复核未通过：" + "；".join(p for p in problems if p))
                revision_source = story
                log.info("全文编辑复核需修正（%d项），沿用生成重试预算", len(review['issues']))
                continue
            if fmt_score > best_score:
                best_score, best = fmt_score, story
                best_chain = self._get_last_story_model_chain()
            last_reason = (self._format_format_failure(details)
                           or f"格式不合规（{fmt_score}/10）")
            self.last_failure_reason = "故事格式不合规：" + last_reason
            log.warning("故事格式不合规（%d/10），第 %d/%d 次重试…",
                        fmt_score, attempt + 1, max_attempts)

        self._set_last_story_model_chain(best_chain)
        return best, False

    # ============================================================
    # 纯净模式生成（工作台 · 完整链路）
    # ============================================================

    def generate_clean_story(self, question_title, reference_answer,
                             feedback=None, previous_story=None):
        """纯净模式：极简 prompt（风格学习 + 原创禁令），API/Web 分发。

        与 generate_story 的区别：不做格式/字数硬约束，也不注入
        去AI味/命名/章节守则。原创底线由 prompt 禁令 + 生成后的
        generate_clean_with_retry 审核环节共同把关。
        """
        from config import LLM_MODE
        from web_drivers.browser_pool import WebInteractionError, WorkflowCancelled
        from story_prompt import build_clean_prompt

        log.info("=" * 50)
        log.info(f"步骤 3：纯净模式生成（{LLM_MODE}）")
        log.info("=" * 50)

        if LLM_MODE == "api":
            from story_generation import generate_story_clean
            from core.story_model_index import api_chain
            model_chain = api_chain()
            kwargs = {'feedback': feedback}
            if previous_story is not None:
                kwargs['previous_story'] = previous_story
            story = generate_story_clean(question_title, reference_answer,
                                         **kwargs)
            self._set_last_story_model_chain(model_chain)
            return story

        # Web 模式：网页版大模型（无 API Key 依赖）
        try:
            from web_drivers import get_driver
            kwargs = {'feedback': feedback}
            if previous_story is not None:
                kwargs['previous_story'] = previous_story
            full_prompt, mode_str = build_clean_prompt(
                question_title, reference_answer, **kwargs)
            log.info(f"  Prompt 模式：{mode_str}")
            driver = get_driver()
            story = driver.generate(full_prompt)
            from core.story_model_index import web_chain
            self._set_last_story_model_chain(web_chain(driver))
            if story and story.strip():
                from core.story_text import clean_story_output
                story = clean_story_output(story)
            return story or None
        except (WebInteractionError, WorkflowCancelled):
            raise
        except Exception as exc:
            log.warning("纯净模式 Web 生成失败：%s", exc)
            return None

    def generate_clean_with_retry(self, title, answer, max_attempts=None):
        """纯净模式生成 + 洗稿/抄袭审核重试。

        每轮生成后调用 core.originality.audit_originality，把新回答与
        参考高赞回答对比；不通过时把审核意见注入重试 prompt 重新创作，
        最多 CLEAN_MAX_GEN_ATTEMPTS 次。

        返回 (story, audit)：audit 为最后一次审核的 dict（含 passed）；
        story 为最后一次生成文本（可能 None）。
        """
        from config.story import (CLEAN_AUDIT_ENABLE, CLEAN_MAX_GEN_ATTEMPTS,
                                  STORY_EDITOR_ENABLE)
        from core.story_length import explicit_range_issue
        from core.originality import mandated_opening_issue
        max_attempts = max_attempts or CLEAN_MAX_GEN_ATTEMPTS
        last_audit = None
        best = None
        best_chain = None
        revision_source = None

        wash_streak = 0
        for attempt in range(max_attempts):
            feedback = None
            if attempt > 0 and last_audit and not last_audit.get("passed"):
                if last_audit.get('editor_review'):
                    from core.story_editor import revision_feedback
                    feedback = revision_feedback(last_audit['editor_review'])
                elif last_audit.get('verdict') == '非故事内容':
                    feedback = ('上一稿混入非故事内容：' + '；'.join(last_audit.get('reasons') or [])
                                + '。请重新输出完整故事正文，不附思考过程、写作说明或续写选项。')
                elif last_audit.get('verdict') in ('篇幅不符', '开头不符'):
                    feedback = '；'.join(
                        str(reason) for reason in (last_audit.get('reasons') or [])
                        if reason)
                else:
                    from core.originality import audit_feedback_text
                    feedback = audit_feedback_text(last_audit)
                if "洗稿" in str(last_audit.get("verdict") or ""):
                    wash_streak += 1
                    if wash_streak >= 2:
                        feedback = (
                            "【注意：连续两版都与参考回答结构重合】这次必须把设定放到"
                            "与参考完全不同的背景（如换成现代/校园/职场/科幻/都市等），"
                            "人物关系、关键事件、推进顺序全部从头构思，不要借鉴参考的"
                            "任何情节骨架，只保留风格上的借鉴。\n\n" + feedback)
            generate_kwargs = {'feedback': feedback}
            if revision_source is not None:
                generate_kwargs['previous_story'] = revision_source
            story = self.generate_clean_story(title, answer, **generate_kwargs)
            revision_source = None
            if not story or not str(story).strip():
                last_reason = "生成失败（模型无输出）"
                log.warning("纯净模式生成失败（无输出），第 %d/%d 次重试…",
                            attempt + 1, max_attempts)
                if last_audit is None:
                    last_audit = {"passed": False, "verdict": "无输出",
                                  "reasons": [last_reason], "signals": {},
                                  "llm_detail": None, "originality": None}
                continue
            best = story
            best_chain = self._get_last_story_model_chain()

            from core.story_text import story_content_issues
            content_issues = story_content_issues(story)
            if content_issues:
                last_audit = {
                    'passed': False, 'verdict': '非故事内容',
                    'reasons': [issue['message'] for issue in content_issues[:3]],
                    'signals': {}, 'llm_detail': None, 'originality': None,
                }
                log.warning("纯净模式正文未通过内容检查：%s", '；'.join(last_audit['reasons']))
                continue

            if not CLEAN_AUDIT_ENABLE:
                last_audit = {"passed": True, "verdict": "原创（审核已关闭）",
                              "reasons": [], "signals": {},
                              "llm_detail": None, "originality": None}
            else:
                from core.originality import audit_originality
                last_audit = audit_originality(title, story, answer)
            # Never use a possibly copied draft as the source of a targeted
            # revision.  Originality must pass first.
            if last_audit.get('passed'):
                opening_issue = mandated_opening_issue(title, story)
                if opening_issue:
                    last_audit = {
                        'passed': False, 'verdict': '开头不符',
                        'reasons': [opening_issue['reason'], opening_issue['feedback']],
                        'signals': {}, 'llm_detail': None, 'originality': None,
                    }
                    revision_source = story
                    log.warning("纯净模式开头不符合题目要求，第 %d/%d 次修订…",
                                attempt + 1, max_attempts)
                    continue
                length_issue = explicit_range_issue(title, story)
                if length_issue:
                    last_audit = {
                        'passed': False, 'verdict': '篇幅不符',
                        'reasons': [length_issue['reason'], length_issue['feedback']],
                        'signals': {}, 'llm_detail': None, 'originality': None,
                    }
                    revision_source = story
                    log.warning("纯净模式篇幅不符合题目要求，第 %d/%d 次修订…",
                                attempt + 1, max_attempts)
                    continue
            if last_audit.get('passed') and STORY_EDITOR_ENABLE:
                from core.story_editor import review_story
                review = review_story(title, story)
                last_audit['editor_review'] = review
                if not review['passed']:
                    unavailable = review['status'] == 'unavailable'
                    last_audit.update(
                        passed=False,
                        verdict=('编辑复核未完成' if unavailable else '编辑复核未通过'),
                        reasons=[i['problem'] for i in review['issues']] or [review['reason']])
                    if unavailable:
                        log.warning("全文编辑复核未完成，停止本篇发布：%s", review['reason'])
                        break
                    revision_source = story
            reasons = last_audit.get("reasons") or []
            if last_audit.get("passed"):
                log.info(f"  原创审核通过：{last_audit.get('verdict')}")
                if reasons:
                    for r in reasons:
                        log.info(f"    · {r}")
                return story, last_audit
            log.warning("  原创审核未通过：%s（第 %d/%d 次）",
                        last_audit.get("verdict"), attempt + 1, max_attempts)
            for r in reasons[:5]:
                log.warning(f"    - {r}")

        if best is None:
            log.error("纯净模式：%d 次尝试均无输出，本轮未完成", max_attempts)
        else:
            log.warning("纯净模式：%d 次尝试后仍未通过原创审核，最高分版已存盘供人工核对",
                        max_attempts)
        self._set_last_story_model_chain(best_chain)
        return best, last_audit
    # ============================================================
    # 保存故事文件（通用）
    # ============================================================
