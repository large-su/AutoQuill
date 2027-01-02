"""单篇创作入口。一次生成返回候选稿和审核结果，是否存入平台由调用方决定。"""

import logging
import threading
from dataclasses import dataclass

from core.compat import call_compatible
from core.task_context import WebInteractionError, WorkflowCancelled, check_cancel

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Candidate:
    text: str | None
    accepted: bool
    path: str | None
    studio_meta: dict | None
    failure_reason: str
    audit: dict | None = None


def write_candidate(workflow, title, answer, *, index=None, topic_tags=None, clean=False,
                    attempts_used=0):
    """单篇、仅生成和质量批次共享。即使未通过审核也保存候选稿，绝不在这里发布。"""
    check_cancel()
    workflow.last_studio_meta = None
    workflow.last_failure_reason = ""
    if isinstance(workflow, GenerationMixin):
        workflow._last_story_model_chain = None

    audit = None
    use_studio = getattr(workflow, "_should_use_story_studio", None)
    if clean:
        story, audit = workflow.generate_clean_with_retry(title, answer)
        ok = isinstance(audit, dict) and audit.get("passed")
        if story and not ok:
            workflow.last_failure_reason = workflow._clean_failure_reason(audit)
    elif use_studio and use_studio():
        generate = workflow.generate_story_studio
        if attempts_used:
            story, ok = generate(title, answer, topic_tags=topic_tags, attempts_used=attempts_used)
        elif topic_tags is None:
            story, ok = generate(title, answer)
        else:
            story, ok = call_compatible(generate, title, answer, topic_tags=topic_tags)
    else:
        story, ok = workflow.generate_story_with_retry(title, answer)

    path = None
    if story:
        if clean:
            path = workflow.save_story_file(story, workflow_mode="clean")
        elif index is None:
            path = workflow.save_story_file(story)
        else:
            getter = getattr(workflow, "_get_last_story_model_chain", None)
            chain = (getter() if callable(getter) else getter) or getattr(
                workflow, "_last_story_model_chain", None)
            path = call_compatible(workflow.save_story_file, story, index,
                                   model_chain=chain or {"channel": "unknown"})
    return Candidate(story or None, bool(story and ok), path,
                     workflow.last_studio_meta, workflow.last_failure_reason, audit)


def _revision(feedback, previous_story):
    """初稿沿用原始调用签名，只有修订需要传入整篇前稿。"""
    options = {"feedback": feedback}
    if previous_story is not None:
        options["previous_story"] = previous_story
    return options


def _question_issue(title, story):
    """题目强制的开头优先于篇幅。两项只有在通过正文、原创检查后才能进入修订。"""
    from core.originality import mandated_opening_issue
    from core.story_length import explicit_range_issue
    opening = mandated_opening_issue(title, story)
    return ("开头", opening) if opening else ("篇幅", explicit_range_issue(title, story))


def _initial_problem(title, story, answer, minimum):
    """不安全的初稿只能重新构思。对外失败摘要不含参考正文。"""
    from core.originality import opening_copy_signals
    if len(story) < minimum:
        reason = f"字数过短（仅 {len(story)} 字，要求至少 {minimum} 字）"
        return reason, reason
    risk = opening_copy_signals(story, answer, question_title=title)
    if risk["risky"]:
        return ("开篇与参考回答存在连续文本重合",
                f"开篇与参考回答有 {risk['run']} 字连续重合"
                f"（「{risk['snippet']}」）——只允许学参考的起手手法，"
                f"句子、人物、道具、情节必须全部换新")


def _clean_audit(verdict, reasons=(), *, passed=False):
    return dict(passed=passed, verdict=verdict, reasons=list(reasons),
                signals={}, llm_detail=None, originality=None)


def _review_clean(title, story, answer, *, originality, editor):
    from core.story_text import story_content_issues
    issues = story_content_issues(story)
    if issues:
        return _clean_audit("非故事内容", [issue["message"] for issue in issues[:3]])
    if originality:
        from core.originality import audit_originality
        audit = audit_originality(title, story, answer)
        if not audit.get("passed"):
            return audit
    else:
        audit = _clean_audit("原创（审核已关闭）", passed=True)

    kind, issue = _question_issue(title, story)
    if issue:
        return _clean_audit(kind + "不符", [issue["reason"], issue["feedback"]])
    if editor:
        from core.story_editor import review_story
        review = review_story(title, story)
        audit["editor_review"] = review
        if not review["passed"]:
            audit.update(
                passed=False,
                verdict="编辑复核未完成" if review["status"] == "unavailable" else "编辑复核未通过",
                reasons=[i["problem"] for i in review["issues"]] or [review["reason"]])
    return audit


def _clean_feedback(audit, wash_count):
    if not audit:
        return None
    if audit.get("editor_review"):
        from core.story_editor import revision_feedback
        return revision_feedback(audit["editor_review"])
    verdict = audit.get("verdict")
    reasons = audit.get("reasons") or []
    if verdict == "非故事内容":
        return ("上一稿混入非故事内容：" + "；".join(reasons)
                + "。请重新输出完整故事正文，不附思考过程、写作说明或续写选项。")
    if verdict in ("篇幅不符", "开头不符"):
        return "；".join(str(reason) for reason in reasons if reason)
    from core.originality import audit_feedback_text
    feedback = audit_feedback_text(audit)
    if wash_count >= 2 and "洗稿" in str(verdict or ""):
        return ("【注意：连续两版都与参考回答结构重合】这次必须把设定放到"
                "与参考完全不同的背景（如换成现代/校园/职场/科幻/都市等），"
                "人物关系、关键事件、推进顺序全部从头构思，不要借鉴参考的"
                "任何情节骨架，只保留风格上的借鉴。\n\n" + feedback)
    return feedback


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

    def generate_story_studio(self, title, answer, *, topic_tags=None, attempts_used=0):
        from core.story_studio import run_story_studio
        if topic_tags is None:
            meta = getattr(self, 'last_topic_meta', None)
            topic_tags = meta.get("q_topics") if isinstance(meta, dict) else ()
        topic_tags = tuple(t for t in topic_tags or () if t)
        kw = {'author': getattr(self, 'author', None)}
        if attempts_used:
            kw['attempts_used'] = attempts_used
        if topic_tags:
            kw['topic_tags'] = topic_tags
        result = run_story_studio(title, answer, **kw)
        self._set_last_story_model_chain(result['model_chain'])
        self.last_failure_reason = result['failure_reason']
        self.last_studio_meta = result['studio_meta']
        return result['story'], result['ok']

    def _get_last_story_model_chain(self):
        return getattr(self._generation_state, 'model_chain', None)

    def _set_last_story_model_chain(self, chain):
        self._generation_state.model_chain = chain

    # 旧调用方可继续读写属性。未生成的线程绝不能借用另一篇稿件的模型归属。
    _last_story_model_chain = property(_get_last_story_model_chain, _set_last_story_model_chain)

    def generate_story(self, question_title, top_answer, recipe=None,
                       feedback=None, previous_story=None):
        """根据 LLM_MODE 分发到 API 或 Web 模式生成故事。

        feedback：重试修正反馈（str 或 str 列表，可选），透传给 prompt
        构建，供模型在新一轮生成中针对性修正上一版的问题。
        """
        from core.llm_route import current_route
        route = current_route()

        log.info("=" * 50)
        log.info(f"步骤 3：生成故事（模式：{route}）")
        if recipe:
            log.info(f"  配方模式：[{recipe.get('genre', '?')}] "
                     f"{recipe.get('hook', '?')[:25]}")
        # 如果已加载了元知识，提示一下
        log.info("=" * 50)

        generate = self._generate_api if route == "api" else self._generate_web_with_failover
        return generate(question_title, top_answer, recipe, **_revision(feedback, previous_story))

    def _generate_api(self, question_title, top_answer, recipe=None,
                      feedback=None, previous_story=None):
        """API 模式：纯流式 HTTP 请求（v6.6 严禁跨路由切网页模式）"""
        from story_generation import generate_story
        from core.story_model_index import api_chain

        author = getattr(self, "author", None)
        model_chain = api_chain()
        story = generate_story(question_title, top_answer, recipe=recipe, author=author,
                               **_revision(feedback, previous_story))
        if not story:
            log.error("API 生成失败（严格双路由隔离，不切换网页模式）")
            return None
        self._set_last_story_model_chain(model_chain)
        return story

    def _generate_web(self, question_title, top_answer, recipe=None,
                      feedback=None, previous_story=None):
        """Web 模式：通过 Web Driver 操控 LLM 网站（单轮生成）"""
        return self._generate_web_short_form(
            question_title, top_answer, recipe, **_revision(feedback, previous_story))

    _WEB_BREAK_HINTS = (
        "找不到", "输入框", "前端可能改版", "站点打开失败",
        "发送失败", "页面状态", "可能需要人工介入",
    )

    def _generate_web_with_failover(self, question_title, top_answer,
                                    recipe=None, feedback=None,
                                    previous_story=None):
        """纯网页生成（v6.6 严格双路由隔离：任何网页故障均不跨路由调用 API）。"""
        try:
            story = self._generate_web(
                question_title, top_answer, recipe, **_revision(feedback, previous_story))
            self._web_fail_consecutive = 0
            return story
        except (WebInteractionError, WorkflowCancelled):
            raise
        except RuntimeError as exc:
            msg = str(exc)
            if any(h in msg for h in self._WEB_BREAK_HINTS):
                self._web_fail_consecutive = getattr(self, "_web_fail_consecutive", 0) + 1
                log.warning("Web 通道故障（%s…），严格隔离模式不回退 API", msg[:70])
            raise

    def _generate_web_short_form(self, question_title, top_answer, recipe=None,
                                 feedback=None, previous_story=None):
        """Web 短文模式：单轮 prompt 直接出正文"""
        from web_drivers import get_driver
        from story_prompt import build_story_prompt
        from story_generation import _load_author_profile_or_none

        author = getattr(self, "author", None)
        full_prompt, mode_str = build_story_prompt(
            question_title, top_answer, recipe, author_profile=_load_author_profile_or_none(author),
            **_revision(feedback, previous_story))
        log.info(f"  Prompt 模式：{mode_str}")

        driver = get_driver()
        story = driver.generate(full_prompt)
        from core.story_model_index import web_chain
        self._set_last_story_model_chain(web_chain(driver))
        return story

    @staticmethod
    def _format_format_failure(details):
        """把 validate_story_format 的 details 字典渲染成简短原因串。"""
        return "；".join(f"{key}：{value}" for key, value in (details or {}).items())

    def generate_story_with_retry(self, title, answer, max_attempts=None, min_length=500):
        """仅安全完整稿允许带整篇修订。未过审的备用稿和对应模型只供本地核对。"""
        from config.story import STORY_EDITOR_ENABLE, STORY_GENERATE_MAX_ATTEMPTS
        from core.llm_route import is_web_route
        from core.story_length import is_explicit_short_form
        from core.story_text import clean_story_output, fix_story_format, story_content_issues, validate_story_format

        limit = max_attempts or STORY_GENERATE_MAX_ATTEMPTS
        minimum = 0 if is_explicit_short_form(title) else min_length
        best = best_chain = feedback = previous = None
        best_score = -1
        self.last_failure_reason = ""
        self._web_fail_consecutive = 0
        for attempt in range(1, limit + 1):
            check_cancel()
            story = self.generate_story(title, answer, **_revision(feedback, previous))
            previous = None
            if story and is_web_route():
                story = fix_story_format(clean_story_output(story))
            if not story:
                self.last_failure_reason = feedback = "生成失败（模型无输出）"
                log.warning("%s，第 %d/%d 次", feedback, attempt, limit)
                continue

            problem = _initial_problem(title, story, answer, minimum)
            if problem:
                self.last_failure_reason, feedback = problem
                if best is None or len(story) > len(best):
                    best, best_chain = story, self._get_last_story_model_chain()
                log.warning("%s，第 %d/%d 次", self.last_failure_reason, attempt, limit)
                continue
            issues = story_content_issues(story)
            if issues:
                feedback = "正文内容检查未通过：" + "；".join(i["message"] for i in issues[:3])
                self.last_failure_reason = feedback
                log.warning("正文未通过内容检查，第 %d/%d 次", attempt, limit)
                continue

            kind, issue = _question_issue(title, story)
            if issue:
                if best is None or len(story) > len(best):
                    best, best_chain = story, self._get_last_story_model_chain()
                feedback = issue["reason"] + "；" + issue["feedback"]
                self.last_failure_reason = f"故事{kind}不符合题目要求：" + issue["reason"]
                previous = story
                log.warning("故事%s不符合题目要求，第 %d/%d 次修订", kind, attempt, limit)
                continue

            score, valid, details = validate_story_format(story)
            if not valid:
                if score > best_score:
                    best_score, best, best_chain = score, story, self._get_last_story_model_chain()
                feedback = self._format_format_failure(details) or f"格式不合规（{score}/10）"
                self.last_failure_reason = "故事格式不合规：" + feedback
                log.warning("故事格式不合规（%d/10），第 %d/%d 次", score, attempt, limit)
                continue

            if STORY_EDITOR_ENABLE:
                from core.story_editor import review_story, revision_feedback
                review = review_story(title, story)
                if not review["passed"]:
                    best_score, best, best_chain = score, story, self._get_last_story_model_chain()
                    if review["status"] == "unavailable":
                        self.last_failure_reason = "全文编辑复核未完成：" + (review["reason"] or "未返回可用结果")
                        log.warning("%s，停止本篇发布", self.last_failure_reason)
                        break
                    feedback, previous = revision_feedback(review), story
                    problems = (i.get("problem") for i in review.get("issues") or [])
                    self.last_failure_reason = "全文编辑复核未通过：" + "；".join(p for p in problems if p)
                    log.info("全文编辑复核需修正，第 %d/%d 次", attempt, limit)
                    continue
            self.last_failure_reason = ""
            return story, True
        self._set_last_story_model_chain(best_chain)
        return best, False

    def generate_clean_story(self, question_title, reference_answer,
                             feedback=None, previous_story=None):
        """纯净模式：极简 prompt（风格学习 + 原创禁令），API/Web 分发。

        与 generate_story 的区别：不做格式/字数硬约束，也不注入
        去AI味/命名/章节守则。原创底线由 prompt 禁令 + 生成后的
        generate_clean_with_retry 审核环节共同把关。
        """
        from core.llm_route import current_route
        route = current_route()
        from story_prompt import build_clean_prompt

        log.info("=" * 50)
        log.info(f"步骤 3：纯净模式生成（{route}）")
        log.info("=" * 50)

        if route == "api":
            from story_generation import generate_story_clean
            from core.story_model_index import api_chain
            model_chain = api_chain()
            kwargs = _revision(feedback, previous_story)
            story = generate_story_clean(question_title, reference_answer,
                                         **kwargs)
            self._set_last_story_model_chain(model_chain)
            return story

        # Web 模式：网页版大模型（无 API Key 依赖）
        try:
            from web_drivers import get_driver
            kwargs = _revision(feedback, previous_story)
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
        """保留最近一份非空稿及对应审核和模型。原创未过时只传意见，不回灌原稿。"""
        from config.story import CLEAN_AUDIT_ENABLE, CLEAN_MAX_GEN_ATTEMPTS, STORY_EDITOR_ENABLE
        limit = max_attempts or CLEAN_MAX_GEN_ATTEMPTS
        audit = best = best_chain = previous = None
        wash_count = 0
        for attempt in range(1, limit + 1):
            check_cancel()
            if audit and "洗稿" in str(audit.get("verdict") or ""):
                wash_count += 1
            options = _revision(_clean_feedback(audit, wash_count), previous)
            story = self.generate_clean_story(title, answer, **options)
            previous = None
            if not story or not str(story).strip():
                if audit is None:
                    audit = _clean_audit("无输出", ["生成失败（模型无输出）"])
                log.warning("纯净模式生成失败（无输出），第 %d/%d 次", attempt, limit)
                continue

            best, best_chain = story, self._get_last_story_model_chain()
            audit = _review_clean(title, story, answer,
                                  originality=CLEAN_AUDIT_ENABLE, editor=STORY_EDITOR_ENABLE)
            if audit.get("passed"):
                log.info("原创审核通过：%s", audit.get("verdict"))
                return story, audit
            log.warning("原创审核未通过：%s（第 %d/%d 次）", audit.get("verdict"), attempt, limit)
            for reason in (audit.get("reasons") or [])[:5]:
                log.warning("    - %s", reason)
            review = audit.get("editor_review")
            if review and review["status"] == "unavailable":
                break
            if review or audit.get("verdict") in ("开头不符", "篇幅不符"):
                previous = story
        self._set_last_story_model_chain(best_chain)
        return best, audit
