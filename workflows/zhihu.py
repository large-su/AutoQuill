"""知乎工作流。浏览器负责采集和服务端确认，选题规则与生成过程独立。"""

from contextlib import suppress
import os
import time
import logging
from collections import Counter

from core import topic_selector
from core.zhihu_links import normalize_question_url
from workflows.base import WorkflowBase
from workflows.topic_material import candidate_log, remember_authors, verify_material
from core.task_context import WebInteractionError, WorkflowCancelled, check_cancel

log = logging.getLogger(__name__)


class _NoCandidatesRuntimeError(RuntimeError):
    """所有召回来源均已耗尽，前几波的合格候选仍可参加终选。"""


def _with_history(avoid):
    from core import topic_ledger
    attempted = set(avoid or ())
    try:
        attempted.update(topic_ledger.load_seen_urls())
    except Exception:
        log.warning("选题历史暂时不可读，保留本轮排除集", exc_info=True)
    return attempted


def _remember_reference(title, answer, footer, url):
    from core import reference_corpus
    try:
        reference_corpus.record_zhihu_reference(title, answer, url=url, footer=footer)
    except Exception:
        log.warning("参考素材未能存入本地库", exc_info=True)
    return title, answer, footer, url


class ZhihuWorkflow(WorkflowBase):
    """知乎平台工作流：浏览器操作全部走 DOM 通道。"""

    name = "zhihu"

    def __init__(self, *, auto_recommend=False, interactive=True):
        from config.story import AUTHOR_PROFILE
        self.auto_recommend = auto_recommend
        self.interactive = interactive
        self._reuse_recommend_page = False
        # 作者技能注入：生成时把该作者的蒸馏技能 profile 注入 prompt
        self.author = AUTHOR_PROFILE or None

    # ============================================================
    # 浏览器通道（全局共享单例）
    # ============================================================

    def _browser(self):
        from web_drivers.browser_pool import get_browser
        return get_browser()

    def _require_login(self, browser):
        if not browser.is_logged_in():
            from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
            raise ZhihuLoginRequired(
                "知乎登录态失效或尚未登录。\n"
                "请点击控制台右上角「设置」→「登录知乎」完成登录后再运行。")

    # ============================================================
    # 步骤1：选题（DOM）
    # ============================================================

    def select_topic(self, avoid=None):
        """选题；avoid 为已尝试过的问题 href 集合（重选时避开，
        否则候选池不变时会反复选到同一题直到重试耗尽）。"""
        from config.story import QUESTION_SELECT_MODE, QUESTION_SOURCE

        browser = self._browser()
        self._require_login(browser)
        self.last_topic_meta = {}

        # 自选问题：跳过选题环节，直接进入给定问题的提取
        if QUESTION_SOURCE == "custom":
            return self._select_custom(browser)

        # 跨轮去重：历史已发布问题并入 avoid（单次运行的 avoid 只覆盖
        # 本轮重试；隔天再跑推荐页会再推同一题，生成完才发现已答过）
        avoid = _with_history(avoid)
        if QUESTION_SELECT_MODE == "auto":
            return self._select_auto(browser, avoid=avoid)
        return self._select_manual(browser, avoid=avoid)

    def _source_url(self):
        """选题候选池 URL：跟随设置里的选题来源（默认推荐话题）。"""
        from config.story import (QUESTION_SOURCE, ZHIHU_INVITED_URL,
                                  ZHIHU_RECOMMEND_URL)
        if not self.auto_recommend and QUESTION_SOURCE == "invited":
            return ZHIHU_INVITED_URL
        return ZHIHU_RECOMMEND_URL

    def _parallel_selection_enabled(self):
        from config.story import QUESTION_SELECT_MODE, QUESTION_SOURCE
        return self.auto_recommend or (QUESTION_SELECT_MODE == "auto" and QUESTION_SOURCE != "custom")

    def _classic_material(self):
        if self._parallel_selection_enabled():
            return self.extract_content()
        return super()._classic_material()

    def _scan_recommend(self, browser, url=None, retries=2):
        """DOM 扫描候选页：卡片解析（含热度标签）→ 评分。

        url 为选题候选池（推荐话题/邀请回答页，None 走默认推荐页）；
        返回 (all_qs, hot_qs, normal_qs)；重试仍失败返回 (None, None, None)。
        候选页偶尔风控/加载抖动导致卡片为空，重试可自愈。
        """
        for attempt in range(retries + 1):
            # 并行提取结束时已切回原推荐页，后续波保留滚动位置。空页重试仍重新导航。
            if attempt or not self._reuse_recommend_page:
                browser.open_recommend_page(url)
            all_qs = browser.get_recommend_questions(max_cards=40)
            if all_qs:
                for q in all_qs:
                    q["score"] = self._dom_score(q)
                hot_qs = [q for q in all_qs if q.get("is_hot")]
                normal_qs = [q for q in all_qs if not q.get("is_hot")]
                return all_qs, hot_qs, normal_qs
            if self._page_needs_login(browser):
                # 登录态失效（候选页被 302 到 /signin）：再重试多少次都是空，
                # 直接给可执行的结论——别用「页面结构可能变了」这种模糊话
                # 让用户连撞两轮（2026-09-23 用户实测：日志只说解析为空，
                # 真正原因是会话已登出）
                from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
                raise ZhihuLoginRequired(
                    "知乎登录态失效（候选页被重定向到登录页）。\n"
                    "请点击控制台右上角「设置」→「知乎账号」→「重新登录知乎」"
                    "完成登录后再运行。")
            log.warning(f"  推荐页解析为空（第 {attempt + 1}/"
                        f"{retries + 1} 次），等待后重试")
            time.sleep(3)
        return None, None, None

    @staticmethod
    def _page_needs_login(browser):
        """候选页是否停在知乎登录页（登录态失效的直接证据）。"""
        from applications.zhihu_story.browser_adapter import page_needs_login
        try:
            return bool(page_needs_login(browser.page))
        except Exception:          # noqa: BLE001 页面不可用：按未失效处理
            return False

    # ============================================================
    # 提取门槛自适应（P1）：首轮按原门槛，之后逐轮放宽并打日志，
    # 消灭「重试 N 次仍无合格首答」的整轮空转
    # ============================================================

    @staticmethod
    def _adaptive_min_length(attempt):
        """按尝试轮次放宽首答长度门槛；返回放宽后的值。"""
        from config.story import (EXTRACT_ADAPTIVE_RELAX,
                                  EXTRACT_LENGTH_FACTORS,
                                  EXTRACT_MIN_LENGTH_FLOOR,
                                  MIN_ANSWER_LENGTH)
        if not EXTRACT_ADAPTIVE_RELAX:
            return MIN_ANSWER_LENGTH
        idx = min(max(attempt, 0), len(EXTRACT_LENGTH_FACTORS) - 1)
        return max(EXTRACT_MIN_LENGTH_FLOOR,
                   int(MIN_ANSWER_LENGTH * EXTRACT_LENGTH_FACTORS[idx]))

    @staticmethod
    def _adaptive_min_likes(attempt):
        """按尝试轮次放宽点赞门槛；返回放宽后的值。"""
        from config.story import (EXTRACT_ADAPTIVE_RELAX,
                                  EXTRACT_LIKES_FACTORS,
                                  EXTRACT_MIN_LIKES_FLOOR,
                                  MATERIAL_MIN_LIKES)
        if not EXTRACT_ADAPTIVE_RELAX:
            return MATERIAL_MIN_LIKES
        idx = min(max(attempt, 0), len(EXTRACT_LIKES_FACTORS) - 1)
        return max(EXTRACT_MIN_LIKES_FLOOR,
                   int(MATERIAL_MIN_LIKES * EXTRACT_LIKES_FACTORS[idx]))

    def _log_gate_relax(self, attempt, length_used, likes_used,
                        base_length, base_likes):
        """放宽发生（attempt>0 且与原值不同）时记一条醒目日志。

        措辞用「本批」而不是「首轮」（2026-09-24 修）：这条日志在第 2~N 批重选时
        都会打，写成「首轮未获合格素材」会让人误以为只在第一轮出现，
        排查时数不清到底重选了几批。
        """
        if attempt > 0 and (length_used != base_length
                            or likes_used != base_likes):
            log.warning("⚠ 本批未获合格素材，第 %d 轮放宽提取门槛："
                        "长度 %d → %d，点赞 %d → %d",
                        attempt + 1, base_length, length_used,
                        base_likes, likes_used)

    _dom_score = staticmethod(topic_selector.dom_pre_rank_score)

    @staticmethod
    def _exclude_micro_titles(questions):
        """仅排除显式短篇幅微题（如「一句话」「十个字」「微小说」），不做标题猜题材。"""
        if not questions:
            return []
        from config import story as story_config
        if not bool(getattr(story_config, "MICRO_STORY_AUTO_SKIP", True)):
            return list(questions)
        try:
            from core.topic_radar import is_micro_story_title
            return [q for q in questions if not is_micro_story_title(q.get("title") or "")]
        except Exception:
            return list(questions)

    def _select_auto(self, browser, avoid=None):
        """单页串行自动选题（仅用于非并行路径）：DOM 扫描 → 排除微题 → 选最高卡分。"""
        from config.story import MAX_SELECT_SCREENS
        avoid = avoid or set()

        all_qs, hot_qs, normal_qs = self._scan_recommend(
            browser, self._source_url())
        if not all_qs:
            raise RuntimeError(
                "候选页 DOM 解析为空（登录态/网络/页面结构，可重试）")

        log.info(f"  DOM 解析到 {len(all_qs)} 个问题"
                 f"（飙升 {len(hot_qs)} / 普通 {len(normal_qs)}）")
        for i, q in enumerate(all_qs[:15]):
            hot_flag = " [飙升]" if q.get("is_hot") else ""
            sig = (f"赞={q.get('likes')} 评={q.get('comments')}"
                   if q.get("likes") is not None else
                   f"关注={q.get('followers')} 答={q.get('answers')}")
            log.info(f"    {i+1}. {q['title'][:35]}{hot_flag} "
                     f"score={q['score']:.0f} {sig}")

        best = self._pick_best(all_qs, hot_qs, normal_qs, avoid)

        seen = {q["href"] for q in all_qs}
        screen = 0
        while best is None and screen < MAX_SELECT_SCREENS:
            screen += 1
            log.warning(f"  当前屏无未试候选，滚动第 {screen}/"
                        f"{MAX_SELECT_SCREENS} 屏扩池")
            browser.scroll_feed()
            fresh = [q for q in browser.get_recommend_questions(max_cards=60)
                     if q.get("href") not in seen
                     and q.get("href") not in avoid]
            if not fresh:
                continue
            seen.update(q["href"] for q in fresh)
            for q in fresh:
                q["score"] = self._dom_score(q)
            all_qs = all_qs + fresh
            hot_qs = hot_qs + [q for q in fresh if q.get("is_hot")]
            normal_qs = normal_qs + [q for q in fresh
                                     if not q.get("is_hot")]
            best = self._pick_best(all_qs, hot_qs, normal_qs, avoid)

        if best is None:
            tried = (f"，{len(avoid)} 题在历史或本轮排除集"
                     if avoid else "")
            raise RuntimeError(
                f"推荐页扫描多屏均无可用新问题（{tried.lstrip('，') or '候选池为空'}）。"
                "可重试或把 QUESTION_SELECT_MODE 改为 manual 手动选题。")

        log.info("")
        log.info(f"✓ 最终选择：{best['title'][:50]}...")
        self._remember_topic(best)
        browser.open_question(best["href"])
        return best["href"]

    def _remember_topic(self, question, *, verification=None, decision_mode=""):
        track = question.get("track") or ""
        if not track and question.get("title"):
            try:
                from core.topic_strategy import classify_track
                track = classify_track(question.get("title"))
            except Exception:
                track = ""
        ver = verification if isinstance(verification, dict) else {}
        if "daily_new_answers" in question:
            new_answers = question.get("daily_new_answers")
        elif question.get("new_answer_num") is not None:
            new_answers = question.get("new_answer_num")
        else:
            new_answers = question.get("new_answers")
        self.last_topic_meta = {
            "q_score": round(float(question.get("score") or 0), 1),
            "q_followers": question.get("followers"),
            "q_answers": question.get("answers"),
            "q_likes": question.get("likes"),
            "q_hot": bool(question.get("is_hot")),
            "q_new_pv": question.get("new_pv"),
            "q_daily_pv": question.get("daily_pv"),
            "q_opportunity_score": question.get("opportunity_score"),
            "q_opportunity_s": question.get("opportunity_s"),
            "q_decision_mode": decision_mode or "",
            "q_ref_likes": ver.get("best_answer_likes"),
            "q_ref_age_days": ver.get("best_answer_age_days"),
            "q_source_pool": question.get("source") or question.get("radar_source"),
            "q_topics": ver.get("topics", question.get("topics")) or [],
            "q_topic_tier": ver.get("topic_tier") or question.get("topic_tier") or "broad",
            "q_expand_state": ver.get("expand_state") or "unknown",
            "q_paid_yanxuan": ver.get("is_paid_yanxuan") is True,
            "q_new_answers": new_answers,
            "q_track": track,
        }

    @staticmethod
    def _record_unanswerable_if_permanent(url, title="", reason=""):
        """把「撤销删除 / 已发布过回答 / 已答过回答」持久化写入台账，后续选题直接跳过。"""
        if not url or not reason:
            return False
        if not any(k in str(reason) for k in ("撤销删除", "已发布过回答", "已答过回答")):
            return False
        source = "manual" if "已发布过回答" in str(reason) else "unanswerable"
        try:
            from core import topic_ledger
            if source == "manual":
                topic_ledger.record_answered_elsewhere(url)
            else:
                topic_ledger.record_answered_elsewhere(url, title, source=source)
            log.info("  已把不可回答题记入台账（%s），后续选题不再重复打开", source)
            return True
        except Exception:
            log.debug("记录不可回答题失败（不影响流程）", exc_info=True)
            return False

    def _select_manual(self, browser, avoid=None):
        """手动选题：DOM 解析供参考，输入编号进入（无需鼠标）。
        avoid：已尝试问题 href 集合（重试时排除，避免再次进入）。"""
        avoid = avoid or set()
        all_qs, hot_qs, normal_qs = self._scan_recommend(
            browser, self._source_url())
        if not all_qs:
            raise RuntimeError(
                "候选页 DOM 解析为空（登录态/网络/页面结构，可重试）")

        candidates = hot_qs + normal_qs
        if avoid:
            candidates = [q for q in candidates if q["href"] not in avoid]
            if not candidates:
                raise RuntimeError(
                    f"候选 {len(avoid)} 个均已尝试过且不满足要求，"
                    "请更换选题来源或稍后重试")
        candidates.sort(key=lambda q: (bool(q.get("is_hot")), q["score"]),
                        reverse=True)

        log.info("  候选问题（按热度/评分排序）：")
        for i, q in enumerate(candidates[:15]):
            hot = " [飙升]" if q.get("is_hot") else ""
            log.info(f"    {i+1}. {q['title'][:40]}{hot} "
                     f"| 赞={q.get('likes')} 评={q.get('comments')}")

        idx = 0
        if self.interactive:
            log.info(">>> 请输入要进入的问题编号（回车默认第 1 个）")
            choice = input(">> ").strip()
            if choice.isdigit():
                idx = int(choice) - 1
        if not 0 <= idx < len(candidates):
            raise RuntimeError(f"编号超出范围（1-{len(candidates)}）")
        best = candidates[idx]
        browser.open_question(best["href"])
        return best["href"]

    def _select_batch(self, browser, avoid=None, count=5):
        """仅分配待验证的题，不打开问题页。邀请和自选来源不混入雷达或作者池。"""
        from config import story
        avoid = set(avoid or ())
        recommend = self.auto_recommend or (
            story.QUESTION_SELECT_MODE == "auto" and story.QUESTION_SOURCE not in ("custom", "invited"))
        recalled = topic_selector.recall_candidates(
            browser, avoid=avoid, radar_enabled=recommend and story.TOPIC_RADAR_HOT_ENABLE,
            include_recommend_dom=True, include_author_pool=recommend and story.TOPIC_AUTHOR_RECALL_ENABLE,
            source_url=self._source_url(), scan_recommend_fn=self._scan_recommend,
            micro_skip=story.MICRO_STORY_AUTO_SKIP)
        counts = self._last_recall_counts = dict(recalled.get("counts") or {})
        picked = topic_selector.allocate_verify_batch(recalled, count=count)
        soft = recalled.get("soft_cooled_qids") or set()
        fallback = {q["qid"]: q for q in picked if q["qid"] in soft}
        picked = [q for q in picked if q["qid"] not in soft]
        if len(picked) < count and browser is not None:
            excluded = set(recalled.get("excluded_qids") or ())
            picked = self._fill_from_feed(browser, count, picked, fallback, excluded, avoid, soft)
        if not picked:
            picked = list(fallback.values())[:count]
        if not picked:
            tried = f"（已排除 {len(avoid)} 题）" if avoid else ""
            raise _NoCandidatesRuntimeError(
                f"多源召回未发现可用新候选{tried}。可稍后重试，或切换为手动选题。")
        log.info("  多源召回：雷达=%d / 推荐页=%d / 作者池=%d → 本轮开页实证 %d 题（%s）",
                 counts.get("radar", 0), counts.get("recommend_dom", 0), counts.get("author_pool", 0),
                 len(picked), " / ".join(str(q.get("source") or "unknown") for q in picked))
        return picked[:count]

    def _fill_from_feed(self, browser, count, picked, fallback, excluded, avoid, soft):
        """优先补正常题。后续页面发现已回答时，同时撤掉之前选中或暂留的同题。"""
        from config.story import MAX_SELECT_SCREENS, MICRO_STORY_AUTO_SKIP
        selected = {q["qid"]: q for q in picked}
        for _ in range(MAX_SELECT_SCREENS):
            check_cancel()
            try:
                browser.scroll_feed()
                rows = list(browser.get_recommend_questions(max_cards=60) or ())
            except (WebInteractionError, WorkflowCancelled):
                raise
            except Exception:
                break
            fresh = []
            for row in rows:
                item = topic_selector.recalled_question(row, "recommend_dom", excluded, avoid, MICRO_STORY_AUTO_SKIP)
                if item and item["qid"] not in selected:
                    item["score"] = self._dom_score(item)
                    fresh.append(item)
            for qid in excluded.intersection(selected.keys() | fallback.keys()):
                selected.pop(qid, None)
                fallback.pop(qid, None)
            fresh.sort(key=lambda q: (bool(q.get("is_hot")), q["score"]), reverse=True)
            for item in fresh:
                qid = item["qid"]
                if qid in excluded:
                    continue
                pool = fallback if qid in soft else selected
                pool.setdefault(qid, item)
                if len(selected) >= count:
                    return list(selected.values())
        return list(selected.values())

    def _select_custom(self, browser):
        """自选问题模式：跳过选题环节，直接进入给定问题的提取。

        校验设置里的问题链接（normalize_question_url 可识别
        /question/{id}）；无效则明确报错提醒，绝不静默回退选题。"""
        from config.story import CUSTOM_QUESTION_URL

        log.info("=" * 50)
        log.info("步骤 1：选题（自选问题，跳过选题）")
        log.info("=" * 50)

        url = normalize_question_url(CUSTOM_QUESTION_URL)
        if not url:
            raise RuntimeError(
                "自选问题网址无效：请在设置「选题来源」→「自选问题」"
                "中填入正确的知乎问题链接"
                "（https://www.zhihu.com/question/…）")
        log.info(f"  自选问题：{url}")
        browser.open_question(url)
        return url

    def _material_likes_pass(self, likes, min_likes):
        """点赞门槛判定（单篇串行 / 纯净模式共用）。返回 (通过?, 原因)。"""
        from config.story import (
            ENABLE_MATERIAL_LIKES_GATE,
            MATERIAL_UNKNOWN_LIKES_POLICY,
        )
        if not ENABLE_MATERIAL_LIKES_GATE:
            return True, ""
        if likes is None:
            if str(MATERIAL_UNKNOWN_LIKES_POLICY).lower() == "keep":
                return True, "likes 未识别（keep 策略保留）"
            return False, "likes 未识别（drop 策略跳过）"
        if likes < min_likes:
            return False, f"likes {likes} < {min_likes}"
        return True, ""

    def _pick_best(self, all_questions, hot_questions, normal_questions,
                   avoid=None):
        """非并行兜底路径选优：排除 avoid 与显式微题，按飙升与卡分降序取最优。"""
        avoid = avoid or set()
        all_questions = [q for q in all_questions if q["href"] not in avoid]
        hot_questions = [q for q in hot_questions if q["href"] not in avoid]
        normal_questions = [q for q in normal_questions if q["href"] not in avoid]

        if hot_questions:
            kept = self._exclude_micro_titles(hot_questions)
            if kept:
                kept.sort(key=lambda q: float(q.get("score") or 0.0), reverse=True)
                return kept[0]
        kept = self._exclude_micro_titles(normal_questions or all_questions)
        if not kept:
            return None
        kept.sort(key=lambda q: float(q.get("score") or 0.0), reverse=True)
        return kept[0]

    # ============================================================
    # 步骤2：提取回答（DOM 通道，无屏幕降级）
    # ============================================================

    def _extract_batch_parallel(self, browser, questions):
        """同一个浏览器中预先打开问题页。单页失败不能影响其他候选，退出时恢复原页。"""
        from applications.zhihu_story.browser_adapter import _NAV_TIMEOUT
        main_page = browser.page
        pages, results = [], []
        try:
            for q in questions:
                p = None
                try:
                    p = browser.context.new_page()
                    p.goto(q["href"], wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)
                    pages.append((q, p))
                except BaseException as exc:
                    if p is not None:
                        with suppress(Exception):
                            p.close()
                    if isinstance(exc, (WorkflowCancelled, WebInteractionError)) or not isinstance(exc, Exception):
                        raise
                    log.warning("候选页打开失败 %.28s：%s", q.get("title"), exc)

            for q, p in pages:
                try:
                    browser.switch_page(p)
                    can_answer, reason = browser.check_answerable()
                    if not can_answer:
                        self._record_unanswerable_if_permanent(q.get("href"), q.get("title") or "", reason)
                        results.append(dict(q=q, can_answer=False, reason=reason))
                    else:
                        results.append(self._visible_material(browser, q))
                except (WebInteractionError, WorkflowCancelled):
                    raise
                except Exception as exc:
                    log.warning("候选提取失败 %.30s：%s", q.get("title"), exc)
                    results.append(dict(q=q, can_answer=False, extract_failed=True, reason=f"提取异常：{exc}"))
            return results
        finally:
            for _, p in pages:
                with suppress(Exception):
                    p.close()
            browser.switch_page(main_page)

    @staticmethod
    def _visible_material(browser, q):
        from config.story import TOPIC_VERIFY_MAX_ANSWERS
        visible = getattr(browser, "get_visible_answers", None)
        data = visible(max_answers=int(TOPIC_VERIFY_MAX_ANSWERS or 3), min_length=1) if callable(visible) else None
        if not isinstance(data, dict) or not isinstance(data.get("answers"), list):
            first = browser.get_primary_answer(min_length=1) or {}
            data = {"title": first.get("title"), "topics": first.get("topics") or [], "answers": [first]}
        answers = [a for a in data["answers"] if isinstance(a, dict) and (a.get("answer") or "").strip()]
        if not answers:
            return dict(q=q, can_answer=True, reason="提取失败（容器/超时）")
        return dict(q=q, can_answer=True, reason="", title=(data.get("title") or q.get("title") or "").strip(),
                    topics=data.get("topics", q.get("topics")) or [], answers=answers,
                    answer=answers[0]["answer"], footer=answers[0].get("footer") or {})

    def _extract_auto_parallel(self, browser, attempted, attempt=0, batch_texts=None):
        """多源召回、实证、终选。记录所有落选原因，同一问题在每一轮只访问一次。"""
        from config.story import PARALLEL_EXTRACT_LIMIT, TOPIC_MIN_VERIFIED_POOL, TOPIC_VERIFY_MAX_WAVES

        verified, logs = [], []
        seen = topic_selector.question_ids(attempted)
        counts = Counter()
        waves = rejects = 0
        for wave in range(max(1, int(TOPIC_VERIFY_MAX_WAVES or 3))):
            try:
                self._reuse_recommend_page = wave > 0
                candidates = self._select_batch(browser, avoid=attempted, count=PARALLEL_EXTRACT_LIMIT)
            except _NoCandidatesRuntimeError:
                break
            finally:
                self._reuse_recommend_page = False
            current = []
            for q in candidates:
                href = q.get("href")
                qid = topic_selector.canonical_qid(q.get("qid") or href)
                if not href or href in attempted or (qid and qid in seen):
                    continue
                seen.add(qid)
                attempted.add(href)
                current.append(q)
            if not current:
                break
            waves += 1
            counts.update(getattr(self, "_last_recall_counts", {}) or {})
            for result in self._extract_batch_parallel(browser, current):
                question, check = verify_material(result)
                entry = candidate_log(question, result, check, waves)
                logs.append(entry)
                if not check["verified"]:
                    if check.get("likes_rejected") or check.get("narrative_rejected"):
                        rejects += 1
                    log.info("实证未通过 %.30s（%s）", question["title"], entry["reject_reason"])
                    continue
                remember_authors(check)
                verified.append(dict(q=question, title=question["title"], answer=check["answer"],
                                     footer=check["footer"], verification=check["verification"], _log_ref=entry))
            if len(verified) >= max(1, int(TOPIC_MIN_VERIFIED_POOL or 3)):
                break

        best, summary = None, {"decision_mode": "all_rejected"}
        if verified:
            best, summary = topic_selector.select_best_verified(
                verified, recent_texts=topic_selector.load_recent_fingerprints(12),
                batch_texts=list(batch_texts or ()), decision_history=topic_selector.load_recent_decision_modes(12))
            for item in verified:
                scores = item.get("_selection") or {}
                entry = item["_log_ref"]
                for field in ("opportunity_s", "freshness_multiplier", "explore_score", "similarity"):
                    entry[field] = scores.get(field)
                entry["selected"] = item is best
        summary.update(verified_count=len(verified), waves=waves)
        topic_selector.record_topic_decision(
            recall_counts=counts, candidate_logs=logs, winner=best, summary=summary)
        if best is None:
            return None, rejects
        question = best["q"]
        question["opportunity_s"] = (best.get("_selection") or {}).get("base_opportunity_s")
        self._remember_topic(question, verification=best.get("verification"),
                             decision_mode=summary.get("decision_mode") or "")
        url = normalize_question_url(question["href"]) or question["href"]
        log.info("选题实证完成（%s，%d/%d 通过）%.45s，参考 %d 字",
                 summary.get("decision_mode"), len(verified), len(logs), best["title"], len(best["answer"]))
        return best["title"], best["answer"], best.get("footer") or {}, url, rejects

    def _read_primary(self, browser, url):
        """单页路径只负责检查和读取，共用取消、失效和不可回答的处理。"""
        try:
            can_answer, reason = browser.check_answerable()
            if not can_answer:
                self._record_unanswerable_if_permanent(url, "", reason)
                log.warning("问题不可回答：%s", reason)
                return None
            data = browser.get_primary_answer(min_length=1) or {}
            return (data.get("title") or "", data.get("answer") or "", data.get("footer") or {},
                    normalize_question_url(browser.page.url) or url, data.get("topics"))
        except (WorkflowCancelled, WebInteractionError):
            raise
        except Exception as exc:
            log.warning("问题页提取异常，重新选题：%s", exc)
            return None

    def extract_content(self, extra_avoid=None, fast_mode=False, batch_texts=None):
        """自动模式择优多回答。手动、自选和快速模式读取当前页，复用素材入库和错误出口。"""
        from config.story import ENABLE_DOM_ANSWER_EXTRACTION, MAX_TOPIC_RETRY
        from core import topic_ledger

        if isinstance(extra_avoid, bool) and fast_mode is False:
            extra_avoid, fast_mode = None, extra_avoid
        browser = self._browser()
        attempted = set(extra_avoid or ())
        parallel = not fast_mode and self._parallel_selection_enabled()
        if parallel:
            self._require_login(browser)
            self.last_topic_meta = {}
            attempted.update(topic_ledger.load_seen_urls())
        elif not ENABLE_DOM_ANSWER_EXTRACTION:
            raise RuntimeError("ENABLE_DOM_ANSWER_EXTRACTION 已关闭，请重新开启 DOM 提取后重试")

        rejects = 0
        for attempt in range(MAX_TOPIC_RETRY + 1):
            if parallel:
                options = {"batch_texts": batch_texts} if batch_texts else {}
                result = self._extract_auto_parallel(browser, attempted, attempt=attempt, **options)
                if result and result[0] is not None:
                    return _remember_reference(*result[:4])
                if result:
                    rejects += result[1]
                continue
            if attempt:
                self.select_topic(avoid=attempted)
            url = normalize_question_url(browser.page.url)
            if url:
                attempted.add(url)
                browser.open_question(url)
            material = self._read_primary(browser, url)
            if material is None:
                continue
            title, answer, footer, final_url, _topics = material
            length_limit = self._adaptive_min_length(attempt)
            likes_limit = self._adaptive_min_likes(attempt)
            self._log_gate_relax(attempt, length_limit, likes_limit,
                                 self._adaptive_min_length(0), self._adaptive_min_likes(0))
            if len(answer) < length_limit:
                log.warning("首答过短（%d 字 < %d），尝试下一题", len(answer), length_limit)
                continue
            passed, reason = self._material_likes_pass(footer.get("likes"), likes_limit)
            if not passed:
                rejects += 1
                log.warning("点赞门槛未过：%s，重新选题", reason)
                continue
            return _remember_reference(title, answer, footer, final_url)
        detail = f"，其中 {rejects} 个候选被点赞门槛拒绝" if rejects else ""
        log.error("DOM 通道尝试 %d 次未获合格首答，%d 次被点赞门槛拒绝", MAX_TOPIC_RETRY + 1, rejects)
        raise RuntimeError(f"提取失败：重试 {MAX_TOPIC_RETRY + 1} 次仍无合格首答"
                           f"（检查长度、可回答性、点赞及故事适配筛选）{detail}。具体排除原因见本次日志，可稍后重新选题")

    @staticmethod
    def _attention_signal(q):
        """纯净模式流量信号：创作中心关注量为主，首页流点赞兜底。"""
        return q.get("followers") or q.get("likes") or 0

    def select_topic_clean(self, avoid=None):
        """纯净模式优先飙升题，其次按关注量选。自选题不参加候选排序。"""
        from config.story import CLEAN_SELECT_SCREENS, QUESTION_SOURCE
        browser = self._browser()
        self._require_login(browser)
        self.last_topic_meta = {}
        if QUESTION_SOURCE == "custom":
            return self._select_custom(browser)
        avoid = _with_history(avoid)
        questions, _, _ = self._scan_recommend(browser, self._source_url())
        if not questions:
            raise RuntimeError("候选页 DOM 解析为空（登录态/网络/页面结构，可重试）")
        seen = {q["href"] for q in questions}
        pool = [q for q in questions if q["href"] not in avoid]
        for _ in range(1, CLEAN_SELECT_SCREENS):
            if len(pool) >= 10 and any(q.get("is_hot") for q in pool):
                break
            browser.scroll_feed()
            fresh = [q for q in browser.get_recommend_questions(max_cards=60) if q.get("href") not in seen]
            if not fresh:
                break
            seen.update(q["href"] for q in fresh)
            pool.extend(q for q in fresh if q["href"] not in avoid)
        if not pool:
            raise RuntimeError(f"候选 {len(seen)} 个均已尝试过/已发布（avoid={len(avoid)}），请更换选题来源或稍后重试")
        best = max(pool, key=lambda q: (bool(q.get("is_hot")), self._attention_signal(q)))
        self.last_topic_meta = {
            "q_title": best.get("title") or "", "q_score": round(float(best.get("score") or 0), 1),
            "q_followers": best.get("followers"), "q_answers": best.get("answers"), "q_likes": best.get("likes"),
            "q_hot": bool(best.get("is_hot")), "q_is_hot": bool(best.get("is_hot")),
        }
        log.info("纯净模式选题 %.50s，关注 %s", best.get("title"), self._attention_signal(best))
        browser.open_question(best["href"])
        return best["href"]

    @staticmethod
    def _clean_adaptive_min_likes(attempt):
        """纯净模式点赞门槛逐轮放宽（防推荐池无高赞题整轮空转）。

        基准 = 设置里的「最低点赞」MATERIAL_MIN_LIKES（Web 控制台可调），
        地板 = min(CLEAN_MIN_LIKES_FLOOR, 基准)——用户把门槛调低时地板
        跟随，绝不出现"设置 20 却按 200 卡"的错位。
        """
        from config.story import (CLEAN_LIKES_RELAX_FACTORS,
                                  CLEAN_MIN_LIKES_FLOOR,
                                  MATERIAL_MIN_LIKES)
        base = int(MATERIAL_MIN_LIKES)
        floor = min(int(CLEAN_MIN_LIKES_FLOOR), base)
        idx = min(max(attempt, 0), len(CLEAN_LIKES_RELAX_FACTORS) - 1)
        return max(floor, int(base * CLEAN_LIKES_RELAX_FACTORS[idx]))

    def extract_content_clean(self, initial_url=None):
        """纯净模式保留长度底线和标签要求。仅点赞不足时允许取本轮最高赞。"""
        from config.story import MAX_TOPIC_RETRY, MIN_ANSWER_LENGTH, QUESTION_SOURCE, TOPIC_REQUIRE_STORY_TAG
        require_story_tag = (self.auto_recommend or QUESTION_SOURCE != "custom") and TOPIC_REQUIRE_STORY_TAG
        browser = self._browser()
        min_len = int(MIN_ANSWER_LENGTH)
        attempted, rejected = set(), Counter()
        best = None
        for attempt in range(MAX_TOPIC_RETRY + 1):
            url = initial_url if attempt == 0 and initial_url else self.select_topic_clean(avoid=attempted)
            attempted.add(url)
            browser.open_question(url)
            material = self._read_primary(browser, url)
            if not material or not material[1].strip():
                continue
            title, answer, footer, final_url, topics = material
            if require_story_tag and topic_selector.classify_question_topics(topics, title=title)["tier"] != "story":
                rejected["tag"] += 1
                log.info("纯净模式：缺少故事标签，重新选题")
                continue
            if len(answer) < min_len:
                rejected["length"] += 1
                log.info("首答过短（%d 字 < %d），重新选题", len(answer), min_len)
                continue
            likes = footer.get("likes")
            passed, reason = self._material_likes_pass(likes, self._clean_adaptive_min_likes(attempt))
            if passed:
                return title, answer, footer, final_url
            if likes is not None and (best is None or likes > best[2]["likes"]):
                best = (title, answer, footer, final_url)
            rejected["likes"] += 1
            log.warning("点赞门槛未过：%s，重新选题", reason)
        if best:
            log.warning("纯净模式重试耗尽，回退取池内长度达标的最高赞素材 %.40s", best[0])
            return best
        raise RuntimeError(f"纯净模式提取失败：重试 {MAX_TOPIC_RETRY + 1} 次未取得合格首答"
                           f"（标签被拒 {rejected['tag']} 次、长度被拒 {rejected['length']} 次、"
                           f"点赞被拒 {rejected['likes']} 次，最短回答要求 {min_len} 字）")

    def publish(self, story, title, url, md_path=None, *, guarded=False):
        """DOM 发布：写回答 → 编辑器直接写入故事全文。

        ★ 不采用导入文档上传：上传 API 全 200 但服务端草稿不更新
        （知乎程序化导入落盘不可靠，仅空草稿时偶发成功）。编辑器
        直接写入会触发自动保存，成功判定轮询服务端草稿 API（可验证）。
        """
        log.info("=" * 50)
        log.info("步骤 4：发布故事到知乎（DOM 通道）")
        log.info("=" * 50)

        # 保存 .md 留档（供人工核对/重发）
        if md_path and os.path.exists(md_path):
            md_abs_path = os.path.abspath(md_path)
            log.info(f"使用已有文件：{md_abs_path}")
        else:
            md_abs_path = self.save_story_file(story)
            log.info(f"故事已保存：{md_abs_path}")

        browser = self._browser()
        self._require_login(browser)
        # 发布前强制导航一次：生成耗时数分钟，页面可能已滞留/漂移；
        # 一次性定位到目标 URL（幂等跳过只用于提取环节的重进）
        browser.open_question(url, force=True)

        saved = browser.publish_story(story, question_url=url, **({"require_empty": True} if guarded else {}))
        if not saved:
            raise RuntimeError(
                "编辑器写入后服务端草稿未在等待窗口内确认"
                "（请打开浏览器人工确认草稿后手动发布）")
        log.info("  服务端草稿已确认（编辑器写入通道）")
        if guarded:
            # 接力调用方先复读服务端全文，再与已存在同稿的恢复路径统一关联演进记录。
            return md_abs_path
        try:
            from core import evolution
            from applications.zhihu_story.browser_utils import story_markdown_to_html
            if evolution.record_draft(url, md_abs_path, title, story_text=story,
                                      rendered_html=story_markdown_to_html(story)) is None:
                log.warning("演进记录：草稿已保存，但未找到与正文一致的生成记录，版本归属待核实")
        except Exception:
            log.warning("演进记录：草稿关联保存失败（不影响草稿结果）", exc_info=True)

        # 不再收尾 reload：草稿已落盘，刷新只会制造一次多余的页面
        # 加载（对用户观感就是「又跳了一下」），且破坏验收时的编辑器态
        log.info(f"草稿已保存，完成：「{title[:30]}...」")
        return md_abs_path

    # ============================================================
    # 批量素材收集（DOM 通道）
    # ============================================================

    def _screen_candidates(self, browser, visited, limit):
        """批次内同题只访问一次。按热点和同源分数预排，不混入多源终选评分。"""
        from core import topic_ledger

        cards = {}
        for q in browser.get_recommend_questions(max_cards=60) or ():
            title = q.get("title")
            if not title or title in visited or title in cards:
                continue
            try:
                if topic_ledger.is_published(q.get("href") or ""):
                    visited.add(title)
                    continue
            except Exception:
                log.debug("选题历史暂时不可读", exc_info=True)
            cards[title] = q
        candidates = self._exclude_micro_titles(list(cards.values()))
        if not candidates:
            visited.update(cards)
            return []
        for q in candidates:
            q["score"] = self._dom_score(q)
        candidates.sort(key=lambda q: (bool(q.get("is_hot")), q["score"]), reverse=True)
        selected = candidates[:limit]
        visited.update(q["title"] for q in selected)
        return selected

    def collect_materials_batch(self, target):
        """逐屏采集。只给新访问分配次数，最后一批已取回的结果仍需处理。"""
        from config.story import (
            BATCH_QUESTIONS_PER_PAGE, SCROLLS_PER_REFRESH, MAX_TOTAL_ATTEMPTS,
            QUESTION_SOURCE, ZHIHU_RECOMMEND_URL, ENABLE_DOM_ANSWER_EXTRACTION,
        )
        browser = self._browser()
        self._require_login(browser)
        if QUESTION_SOURCE == "custom":
            log.warning("自选问题模式仅用于单篇，批量采集回退「推荐话题」")
            source = ZHIHU_RECOMMEND_URL
        else:
            source = self._source_url()
        materials, visited = [], set()
        screens = attempts = empty_rounds = 0
        while len(materials) < target and attempts < MAX_TOTAL_ATTEMPTS and empty_rounds < 8:
            if screens % max(1, SCROLLS_PER_REFRESH) == 0:
                browser.open_recommend_page(source)
            else:
                browser.scroll_feed()
            screens += 1
            before = len(materials)
            limit = min(BATCH_QUESTIONS_PER_PAGE, MAX_TOTAL_ATTEMPTS - attempts)
            to_enter = self._screen_candidates(browser, visited, limit)
            attempts += len(to_enter)
            if to_enter and ENABLE_DOM_ANSWER_EXTRACTION:
                for result in self._extract_batch_parallel(browser, to_enter):
                    if len(materials) >= target:
                        break
                    q, check = verify_material(result)
                    if not q["title"] or not check["verified"]:
                        log.info("回答实证未过：%s，跳过素材", check.get("reject_reason") or "标题缺失")
                        continue
                    evidence = check.get("verification") or {}
                    self._remember_topic(q, verification=evidence, decision_mode="batch_dom")
                    materials.append({
                        "title": q["title"], "answer": check["answer"], "url": q["href"],
                        "index": len(materials) + 1, "footer": check["footer"] or {},
                        "verification": evidence, "topic_meta": dict(self.last_topic_meta or {}),
                    })
            empty_rounds = empty_rounds + 1 if before == len(materials) else 0
            log.info("第 %d 屏，已采集 %d/%d，已尝试 %d 次", screens, len(materials), target, attempts)
        if empty_rounds >= 8:
            log.warning("连续 8 屏未采到合格素材，停止批量采集")
        return materials
