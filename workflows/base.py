"""平台工作流。采集和平台写入由子类实现，创作、验稿和反馈由所有入口共享。"""

from datetime import datetime
import logging
from itertools import count
from pathlib import Path
import time

from .workflow_batch import BatchGenerationMixin
from core.compat import call_compatible
from .workflow_generation import GenerationMixin, write_candidate
from core.task_context import WebInteractionError, WorkflowCancelled, check_cancel

log = logging.getLogger(__name__)


def ai_flavor(story):
    """只用于展示，不参与评分和入选判断。"""
    try:
        from tools.ai_flavor_check import check_text
        result = check_text(story)
        return result[1] if result else None
    except Exception:
        return None


def _notify(callback, *args):
    if callback:
        try:
            callback(*args)
        except Exception:
            log.warning("工作台回调失败", exc_info=True)


class WorkflowBase(GenerationMixin, BatchGenerationMixin):
    """
    工作流基类。

    子类需实现：
        select_topic()         → 返回 URL
        extract_content()      → 返回 (title, content, footer, url)
                                 footer: 读者互动数据 + 发表时间的 dict，
                                 采集失败时为 None（不影响 title/content）
        publish(story, title, url, md_path)
        collect_materials_batch(target)  → 返回 [{title, answer, url, index, footer}, ...]

    基类提供：
        generate_story()       → API/Web 模式分发（采样模式：片段直接注入）
        run_single()           → 单次生成即发布
        run_batch(target)      → 批量：收集→生成→评分→发布
    """

    name = "base"

    # ============================================================
    # 子类必须实现
    # ============================================================

    def select_topic(self):
        """步骤1：选题，返回问题页 URL"""
        raise NotImplementedError

    def extract_content(self, fast_mode=False):
        """步骤2：提取内容，返回 (title, content, footer, url)

        footer 为读者互动数据 + 发表时间的 dict（参与元学习入池）；
        采集失败时为 None，主流程照常运行。url 为最终实际提取的问题
        页 URL（内部重选题时必须返回新 URL）。
        """
        raise NotImplementedError

    def publish(self, story, title, url, md_path=None):
        """步骤4：发布到平台。返回故事 md 文件绝对路径。"""
        raise NotImplementedError

    def collect_materials_batch(self, target):
        """批量收集素材，返回 [{title, answer, url, index}, ...]"""
        raise NotImplementedError

    def maybe_checkin_interact(self, question_url, story=None):
        """写草稿顺带完成打卡互动（关注 / 赞同 / 评论兜底）。

        上下文随自动化 full_chain 作业传入本次执行线程：
        没有上下文时**零开销、零行为变化**——手动跑完整链路不碰账号互动。
        失败只告警，绝不影响故事撰写与发布。

        story: 参考故事 {'title','text','url'}。先做当日自有评论检查，
               若「发布评论」还没达成，就在读到的参考故事下尝试补做。
        """
        try:
            from core import checkin as checkin_core
            ctx = checkin_core.get_context()
            if not ctx:
                return None
            if story:
                ctx = dict(ctx)
                ctx['story'] = dict(story)
            wants = any(ctx.get(k) in ("do", "toggle")
                        for k in ("follow", "vote"))
            wants_comment = bool(
                (ctx.get("story") or {}).get("text")
                and (ctx.get("story") or {}).get("url"))
            if not (wants or wants_comment):
                return None
            from applications.zhihu_story.checkin_task import run_interaction
            result = run_interaction(self._browser(), question_url, ctx=ctx)
            log.info("打卡互动：%s", (result or {}).get("detail") or "完成")
            return result
        except Exception as exc:
            if isinstance(exc, (WebInteractionError, WorkflowCancelled)):
                raise
            log.warning("打卡互动失败（不影响撰写）：%s", exc)
            return None

    def _ai_screen_questions(self, materials, target):
        """大模型问题池筛选：排除不适合写故事/小说的候选，取最适合的。

        在硬性规则收集之后、生成之前调用（API 模式走服务商 API，
        Web 模式走网页版大模型）。LLM 失败/禁用时原样返回不阻断流程；
        LLM 判定全部不适合写故事时返回空列表（由调用方中止本批）。
        """
        from config.story import QUESTION_AI_SCREEN
        if not QUESTION_AI_SCREEN or len(materials) <= 1:
            return materials
        try:
            from story_scoring import screen_question_pool
        except Exception:
            return materials
        log.info(f"\n{'─'*50}\n大模型问题池筛选（排除不适合写故事/小说的候选）\n{'─'*50}")
        screened = screen_question_pool(materials)
        if not screened:
            # 空列表 = 大模型成功判定全部 keep=false（都不适合写故事）。
            # 失败时 screen_question_pool 原样返回非空 materials，不会走到这。
            log.warning("大模型筛选判定全部候选均不适合写故事，排除全部")
            return []
        if len(screened) > target:
            screened = screened[:target]
        for i, m in enumerate(screened):
            m["index"] = i + 1
        for m in screened:
            log.info(f"  保留 #{m['index']}: {m['title'][:50]}...")
        return screened

    # ============================================================
    # 步骤3：生成故事（通用，API/Web 分发）
    # ============================================================

    def save_story_file(self, story, index=None, workflow_mode='classic', model_chain=None,
                        studio_meta=None):
        """保存故事为 .md 文件，返回绝对路径"""
        from core import paths
        output_dir = Path(paths.data("output"))
        output_dir.mkdir(parents=True, exist_ok=True)
        prefix = f"story_{index}" if index else "story"
        stem = f"{prefix}_{datetime.now():%Y%m%d_%H%M%S}"
        # 同秒写入或已有手改稿时，只能创建新文件，不能覆盖原件。
        for n in count(1):
            md_path = str(output_dir / (f"{stem}.md" if n == 1 else f"{stem}_{n}.md"))
            try:
                with open(md_path, "x", encoding="utf-8") as file:
                    file.write(story)
                break
            except FileExistsError:
                continue
        try:
            from core import evolution
            chain = dict(model_chain if model_chain is not None else
                         getattr(self, '_last_story_model_chain', None) or {'channel': 'unknown'})
            chain['workflow'] = workflow_mode
            if studio_meta is None:
                studio_meta = getattr(self, 'last_studio_meta', None)
            if evolution.record_generation(md_path, story, workflow_mode=workflow_mode,
                                           model_chain=chain,
                                           studio_meta=studio_meta) is None:
                log.warning("演进记录：稿件已保存，但生成归属未写入，请检查演进数据状态")
        except Exception:
            log.warning("演进记录：未能记录稿件保存时的方案（不影响稿件保存）", exc_info=True)
        return str(Path(md_path).absolute())

    # ============================================================
    # 单次运行（传统模式：生成即发布）
    # ============================================================

    def _classic_material(self):
        self.select_topic()
        return self.extract_content()

    @staticmethod
    def _record_diversity(title, story, meta):
        try:
            from core.story_studio import DiversityLedger, TropeLedger
            from config.story import STORY_DIVERSITY_LEDGER_ENABLE
            if STORY_DIVERSITY_LEDGER_ENABLE:
                DiversityLedger().record_published(title, story, meta)
                TropeLedger().record_published(title, story)
        except Exception:
            log.warning("故事多样性记录失败，不影响已保存的稿件", exc_info=True)

    def run_single(self, on_extracted=None, on_story=None):
        """标准单篇。on_story(text, path) 也会收到未通过审核的本地稿。"""
        return self._run_manuscript("classic", on_extracted, on_story)

    def run_clean(self, on_extracted=None, on_story=None):
        """纯净模式保留独立的选材、生成及原创审核，on_story 多接收一份审核结果。"""
        return self._run_manuscript("clean", on_extracted, on_story)

    def _run_manuscript(self, mode, on_extracted, on_story):
        self.last_failure_reason = ""
        self.last_studio_meta = None
        clean = mode == "clean"
        if clean:
            material = call_compatible(self.extract_content_clean, initial_url=self.select_topic_clean())
        else:
            material = self._classic_material()
        title, answer, footer, url = material
        _notify(on_extracted, title, answer, footer, url)
        self.maybe_checkin_interact(url, story={
            "title": title or "", "text": answer or "",
            "url": (footer or {}).get("answer_url") or url or ""})

        return self.write_prepared(title, answer, url, on_story, clean=clean)

    def write_prepared(self, title, answer, url, on_story, *, clean=False, attempts_used=0):
        """用已选题目创作和存稿，不重复选题、打开页面或打卡。"""
        candidate = write_candidate(self, title, answer, clean=clean, attempts_used=attempts_used)
        story, md_path = candidate.text, candidate.path
        if not story:
            self.last_failure_reason = candidate.failure_reason or "故事生成失败（模型无输出）"
            log.error("%s，本轮未完成", self.last_failure_reason)
            return False

        if clean:
            _notify(on_story, story, md_path, candidate.audit)
        else:
            _notify(on_story, story, md_path)
        if not candidate.accepted:
            self.last_failure_reason = candidate.failure_reason
            log.warning("%s，候选稿已存盘，本轮未发布", candidate.failure_reason or "正文或编辑检查未通过")
            return False

        check_cancel()
        if self.publish(story, title, url, md_path) is False:
            self.last_failure_reason = "平台未确认稿件保存"
            return False
        if not clean:
            self._record_diversity(title, story, candidate.studio_meta)
        self._record_feedback(url, title, story, md_path, "clean" if clean else "classic")
        log.info("本轮完成！")
        return True

    def _record_feedback(self, url, title, story, md_path, mode, topic_meta=None):
        try:
            from core import feedback_loop, topic_ledger
            if mode != "batch":
                topic_meta = getattr(self, "last_topic_meta", None)
            meta = {"story_file": md_path, **topic_ledger.story_meta(story, mode)}
            if isinstance(topic_meta, dict):
                meta.update(topic_meta)
            feedback_loop.record_story_published(url, title, meta)
        except Exception:
            log.debug("反馈闭环落账失败(不影响结果)", exc_info=True)

    @staticmethod
    def _clean_failure_reason(audit):
        """把纯净模式已有审核结论压缩成台账可展示的失败说明。"""
        if not isinstance(audit, dict):
            return "纯净模式审核未返回结果"
        verdict = str(audit.get("verdict") or "审核未通过").strip()
        reasons = [str(reason).strip() for reason in (audit.get("reasons") or [])
                   if str(reason).strip()]
        return verdict + ("：" + "。".join(reasons[:3]) if reasons else "")

    def _collect_materials_single_style(self, target):
        """单轮式素材精选：循环执行单轮链路的选题+提取，收集 target 份。

        每轮走 extract_content()（与 run_single 完全同源）：
          - 热度选题 → 并行开 5 个候选 → 点赞门槛 + 过短/不可回答过滤
            → 取点赞最优 → LLM 问题池筛选挑最适合的 1 个
          - 失败自动重选题（MAX_TOPIC_RETRY 级）
        提取环节保留浏览器内 5 页并行的效率点；素材质量与单轮一致。
        连续 BATCH_COLLECT_MAX_EMPTY_ROUNDS 轮无新素材即停止。
        """
        from config.story import BATCH_COLLECT_MAX_EMPTY_ROUNDS
        materials = []
        seen_urls = set()
        seen_titles = set()
        batch_texts = []
        empty_rounds = 0
        rounds = 0
        while (len(materials) < target
               and empty_rounds < BATCH_COLLECT_MAX_EMPTY_ROUNDS):
            rounds += 1
            try:
                title, answer, footer, url = call_compatible(
                    self.extract_content, extra_avoid=seen_urls, batch_texts=list(batch_texts))
            except Exception as exc:
                if isinstance(exc, (WebInteractionError, WorkflowCancelled)):
                    raise
                empty_rounds += 1
                log.warning(f"  第 {rounds} 轮精选未获素材：{exc}")
                continue
            if not (title and answer and url):
                empty_rounds += 1
                continue
            if url in seen_urls or title in seen_titles:
                log.warning("  第 %d 轮命中已收集题目，跳过：%s...",
                            rounds, title[:30])
                empty_rounds += 1
                continue
            seen_urls.add(url)
            seen_titles.add(title)
            batch_texts.append(f"{title} {str(answer or '')[:200]}")
            materials.append({
                "title": title,
                "answer": answer,
                "footer": footer or {},
                "url": url,
                "topic_meta": dict(getattr(self, "last_topic_meta", None) or {}),
            })
            empty_rounds = 0
            log.info("  已精选 %d/%d 份：%s...",
                     len(materials), target, title[:40])
        if len(materials) < target:
            log.warning("  单轮式精选结束：%d/%d（连续 %d 轮无新素材）",
                        len(materials), target, empty_rounds)
        return materials

    # ============================================================
    # 批量运行（流水线模式）
    # ============================================================

    def run_batch(self, target, publish_count=None):
        """按入口配置收集、生成、验稿，再按质量排序。未获平台确认才启用候补。"""
        from config.story import (BATCH_QUALITY_FIRST, DEFAULT_BATCH_PUBLISH_COUNT,
                                  STORY_EDITOR_ENABLE)
        from core.llm_route import current_route
        from desktop_utils import print_progress, reset_progress

        start = time.monotonic()
        if publish_count is None:
            publish_count = DEFAULT_BATCH_PUBLISH_COUNT
        route = current_route()
        mixed_scope = getattr(self, "_mixed_story_scope", None)
        quality = BATCH_QUALITY_FIRST or STORY_EDITOR_ENABLE or bool(mixed_scope)

        check_cancel()
        log.info("阶段1：批量素材收集（目标 %s 份）", target)
        if BATCH_QUALITY_FIRST:
            # 精选时每篇已选题，不能再次调用模型筛选整池。
            materials = self._collect_materials_single_style(target)
        else:
            materials = self.collect_materials_batch(target)
            for i, mat in enumerate(materials or (), 1):
                mat["index"] = i
            if materials:
                materials = self._ai_screen_questions(materials, target)
        if not materials:
            log.warning("本批没有可用素材")
            return 0
        if len(materials) < target:
            log.warning("素材收集未达目标：%d/%d", len(materials), target)
        for i, mat in enumerate(materials, 1):
            mat["index"] = i
            mat.setdefault("recipe", None)
            log.info("  %s. %.50s", i, mat["title"])

        collected = time.monotonic()
        label = "逐篇随机" if mixed_scope else route
        log.info("阶段2：批量生成 %d 篇故事（%s）", len(materials), label)
        if mixed_scope:
            for mat in materials:
                with mixed_scope():
                    self._run_one_story_quality(mat)
        elif route == "api":
            generate = self._batch_generate_api_quality if quality else self._batch_generate_api
            generate(materials, print_progress, reset_progress)
        elif quality:
            self._batch_generate_web_quality(materials)
        else:
            self._batch_generate_web(materials)

        written = time.monotonic()
        generated = [m for m in materials if m.get("story") and
                     not (quality and m.get("ok") is False)]
        if not generated:
            log.error("没有成功生成任何故事！")
            return 0
        check_cancel()
        ready = self._check_batch(generated, quality, route)
        if not ready:
            log.error("所有故事均不合规，无法继续！")
            return 0

        checked = time.monotonic()
        published = self._publish_ranked(ready, publish_count)
        end = time.monotonic()
        log.info("流水线批量模式完成！素材 %d 份（%.1fs），生成 %d 篇（%.1fs），"
                 "合规 %d 篇（%.1fs），评分发布 %d 篇（%.1fs），总耗时 %.1fs",
                 len(materials), collected - start, len(generated), written - collected,
                 len(ready), checked - written, published, end - checked, end - start)
        return published

    def _check_batch(self, generated, quality, route):
        """仅快速模式在此补做一次格式重试。质量模式的预算在每篇生成时已用完。"""
        from config import story as cfg
        from core.story_text import validate_story_format
        from desktop_utils import print_progress, reset_progress

        if cfg.ENABLE_PARAGRAPH_ANALYSIS:
            try:
                from tools.story_plots import plot_paragraph_distribution
                plot_paragraph_distribution(generated)
            except Exception as exc:
                log.warning("段落分布分析出错，跳过：%s", exc)

        ready, rejected = [], []
        for mat in generated:
            mat["format_score"], valid, _ = validate_story_format(mat["story"])
            if valid and mat.get("ok", True):
                ready.append(mat)
            else:
                rejected.append(mat)

        recovered = 0
        if rejected and not quality and cfg.ENABLE_FORMAT_RETRY and cfg.STORY_GENERATE_MAX_ATTEMPTS > 1:
            if route == "api":
                recovered = self._batch_retry_api(rejected, ready, print_progress, reset_progress)
            else:
                recovered = self._batch_retry_web(rejected, ready)
        log.info("阶段2.5 格式检测：%d/%d 篇合规，重试挽回 %d 篇", len(ready), len(generated), recovered)
        return [m for m in ready if m.get("ok") is not False]

    def _publish_ranked(self, ready, publish_count):
        """按排名依次尝试，成功达到目标即停，绝不二次发布同一条。"""
        from config import WAIT_BETWEEN_CYCLES, random_delay
        from desktop_utils import take_screenshot
        from story_scoring import score_stories

        target = min(len(ready), max(0, publish_count))
        if not target:
            return 0
        check_cancel()
        if target < len(ready):
            ranked = [m for m in score_stories(ready) or () if m.get("ok") is not False]
            if ranked and not any("score" in item for item in ranked):
                log.warning("评分未生效，按生成顺序择优；请检查生成通道")
        else:
            ranked = ready
        log.info("阶段3：择优保存 %d 篇，另有 %d 篇候补", target, max(0, len(ranked) - target))
        for i, item in enumerate(ranked, 1):
            details = dict(item.get("score_detail") or {})
            if i <= target:
                flavor = ai_flavor(item.get("story") or "")
                if flavor is not None:
                    details["AI味"] = flavor
            log.info("  %s %d [%s分] %.35s %s", "入选" if i <= target else "候补",
                     i, item.get("score", "?"), item["title"],
                     " | ".join(f"{k}={v}" for k, v in details.items()))

        published = 0
        for i, item in enumerate(ranked, 1):
            try:
                check_cancel()
                story, title, url = item["story"], item["title"], item["url"]
                path = item.get("md_path")
                if self.publish(story, title, url, md_path=path) is False:
                    raise RuntimeError("平台未确认稿件保存")
            except KeyboardInterrupt:
                log.info("用户中断发布")
                break
            except (WebInteractionError, WorkflowCancelled):
                raise
            except Exception as exc:
                log.error("发布失败：%s", exc)
                take_screenshot("error")
            else:
                published += 1
                self._record_diversity(title, story, item.get("studio_meta"))
                self._record_feedback(url, title, story, path, "batch", item.get("topic_meta"))
                if published == target:
                    break
            if i < len(ranked):
                random_delay(WAIT_BETWEEN_CYCLES)
        if published < target:
            log.warning("本轮未发布满：%d/%d，候补已用尽或连续失败", published, target)
        return published
