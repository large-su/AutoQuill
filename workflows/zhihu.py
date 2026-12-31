# ============================================================
# workflows/zhihu.py — 知乎工作流（DOM 驱动）
#
# 实现知乎平台专属的 4 个步骤。所有浏览器操作与检测均经
# browser_adapter 的 DOM 语义接口完成，与物理鼠标/屏幕坐标/OCR
# 完全解绑（运行期间用户可干其他事，换分辨率/换电脑不受影响）：
#   步骤1：选题  —— 推荐页 DOM 卡片解析（含热度标签）+ 规则筛选 + 评分
#   步骤2：提取  —— 问题页首答 DOM 提取 + 「撤销删除」DOM 检测
#   步骤3：（继承基类）生成故事（可注入作者技能，见 AUTHOR_PROFILE）
#   步骤4：发布  —— 写回答 → 编辑器直接写入故事全文；成功判定走
#                    服务端草稿 API 轮询（前端 toast 在程序化写入后
#                    不可靠，以草稿内容为准——可验证）
#
# 通道约束（V4.0.2 起纯 DOM，无屏幕降级）：
#   - 提取：无降级 —— UIA/OCR 旧屏幕通道已移除；重试耗尽直接报错
#     （错误信息含点赞门槛拒绝次数统计）
#   - 发布：无 —— 导入文档上传（set_input_files）不可靠（上传 API 全
#     200 但服务端草稿不更新），编辑器直接写入是唯一可验证通道
#
# 批量素材收集：滚动推荐页 → 解析卡片 → 新开 tab 提取，
# 结构与原 OCR 版一致（外层刷新循环 / 内层逐屏滚动）。
# ============================================================

import os
import time
import logging
from collections import Counter

from workflows.base import WorkflowBase

log = logging.getLogger(__name__)


class _NoCandidatesRuntimeError(RuntimeError):
    """所有召回来源均已耗尽，前几波的合格候选仍可参加终选。"""


def _verification_input(result):
    """多答与旧首答接口在此合流，以问题页实际标题和标签为准。"""
    q = dict(result.get("q") or {})
    q["title"] = result.get("title") or q.get("title") or ""
    q["topics"] = result.get("topics", q.get("topics")) or []
    answers = result.get("answers")
    if not isinstance(answers, list) or not answers:
        answers = [result] if (result.get("answer") or "").strip() else []
    return q, answers


class ZhihuWorkflow(WorkflowBase):
    """知乎平台工作流：浏览器操作全部走 DOM 通道。"""

    name = "zhihu"

    def __init__(self, *, auto_recommend=False):
        from config.story import AUTHOR_PROFILE
        self.auto_recommend = auto_recommend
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
        try:
            from core import topic_ledger
            seen_urls = topic_ledger.load_seen_urls()
            if seen_urls:
                avoid = set(avoid or set()) | seen_urls
                log.info("  跨轮去重：%d 题历史发布记录加入排除集",
                         len(seen_urls))
        except Exception:
            log.debug("topic_ledger 不可用，跳过跨轮去重", exc_info=True)

        log.info("=" * 50)
        log.info(f"步骤 1：选题（{QUESTION_SELECT_MODE}，DOM 通道）")
        log.info("=" * 50)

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

    @staticmethod
    def _dom_score(q):
        """DOM 卡片源内预排分：主信号×(次信号+1)，热度标签 ×2。

        v6.7.0 职责收敛：仅用于推荐页/邀请页内部挑出哪些卡片优先开页实证，
        不再叠加标题关键词降权、静态题型折扣或题材先验乘数。
        """
        main = q.get("likes") or q.get("followers") or 0
        sec = q.get("comments") or q.get("answers") or 0
        score = main * (sec + 1)
        if q.get("is_hot"):
            score *= 2
        return score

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

        log.info(">>> 请输入要进入的问题编号（回车默认第 1 个）")
        choice = input(">> ").strip()
        idx = int(choice) - 1 if choice.isdigit() else 0
        if not 0 <= idx < len(candidates):
            raise RuntimeError(f"编号超出范围（1-{len(candidates)}）")
        best = candidates[idx]
        browser.open_question(best["href"])
        return best["href"]

    def _select_batch(self, browser, avoid=None, count=5):
        """阶段 1（多源召回 recall）：收集候选并分配本轮开页实证预算（默认 3 实时 + 2 探索）。

        - 推荐话题自动模式：热题雷达 + 创作中心推荐页 DOM + 故事作者反向召回 三源并行召回；
        - 邀请回答模式：仅扫描邀请页，不调用雷达或作者池；
        - 滚动补题同样遵守冷却，所有来源都耗尽后才放回软冷却题。
        """
        from config import story as story_config
        from config.story import MAX_SELECT_SCREENS
        from core import topic_selector

        avoid = set(avoid or ())
        select_mode = getattr(story_config, "QUESTION_SELECT_MODE", "auto")
        question_source = getattr(story_config, "QUESTION_SOURCE", "recommend")
        micro_skip = bool(getattr(story_config, "MICRO_STORY_AUTO_SKIP", True))

        is_recommend_auto = self.auto_recommend or (
            select_mode == "auto" and question_source not in ("custom", "invited")
        )
        radar_enabled = bool(
            is_recommend_auto and getattr(story_config, "TOPIC_RADAR_HOT_ENABLE", True)
        )
        author_enabled = bool(
            is_recommend_auto and getattr(story_config, "TOPIC_AUTHOR_RECALL_ENABLE", True)
        )

        recalled = topic_selector.recall_candidates(
            browser,
            avoid=avoid,
            radar_enabled=radar_enabled,
            include_recommend_dom=True,
            include_author_pool=author_enabled,
            source_url=self._source_url(),
            scan_recommend_fn=self._scan_recommend,
            micro_skip=micro_skip,
        )
        self._last_recall_counts = dict(recalled.get("counts") or {})
        picked = topic_selector.allocate_verify_batch(recalled, count=count)
        soft_cooled = recalled.get("soft_cooled_qids") or set()
        fallback = {q["qid"]: q for q in picked if q["qid"] in soft_cooled}
        if fallback:
            picked = []

        # 首屏候选全被排除时滚动推荐页扩池（复用全局 excluded_qids 与同一准入排除函数）
        if len(picked) < count and browser is not None:
            excluded_qids = set(recalled.get("excluded_qids") or ())
            excluded_hrefs = set(avoid)
            for q in picked:
                if q.get("href"):
                    excluded_hrefs.add(q["href"])
                qid = topic_selector._canonical_qid(q.get("qid") or q.get("href"))
                if qid:
                    excluded_qids.add(qid)
            screen = 0
            while len(picked) < count and screen < MAX_SELECT_SCREENS:
                screen += 1
                try:
                    browser.scroll_feed()
                    fresh_raw = list(browser.get_recommend_questions(max_cards=60) or [])
                except Exception as exc:
                    try:
                        from web_drivers.browser_pool import (
                            WebInteractionError, WorkflowCancelled)
                        if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                            raise
                    except ImportError:
                        pass
                    break
                fresh = []
                for q in fresh_raw:
                    if not isinstance(q, dict) or q.get("have_answer") is True:
                        continue
                    href = q.get("href") or ""
                    title = q.get("title") or ""
                    qid = topic_selector._canonical_qid(q.get("qid") or href)
                    if topic_selector.is_candidate_excluded(
                        qid, href, title,
                        excluded_qids=excluded_qids,
                        excluded_hrefs=excluded_hrefs,
                        micro_skip=micro_skip,
                    ):
                        continue
                    item = dict(q)
                    item["qid"] = qid
                    item["href"] = f"https://www.zhihu.com/question/{qid}"
                    item["score"] = self._dom_score(item)
                    item["source"] = "recommend_dom"
                    item["recall_sources"] = ["recommend_dom"]
                    fresh.append(item)
                if not fresh:
                    continue
                fresh.sort(
                    key=lambda q: (bool(q.get("is_hot")), float(q.get("score") or 0.0)),
                    reverse=True,
                )
                for q in fresh:
                    if len(picked) >= count:
                        break
                    if q["qid"] in soft_cooled:
                        fallback.setdefault(q["qid"], q)
                        continue
                    if q["qid"] not in excluded_qids:
                        excluded_qids.add(q["qid"])
                        excluded_hrefs.add(q["href"])
                        picked.append(q)

        if not picked and fallback:
            picked = list(fallback.values())[:count]
        if not picked:
            tried = f"（已排除 {len(avoid)} 题）" if avoid else ""
            raise _NoCandidatesRuntimeError(
                f"多源召回未发现可用新候选{tried}。可稍后重试，或切换为手动选题。"
            )

        src_mix = " / ".join(str(q.get("source") or "unknown") for q in picked)
        log.info(
            "  多源召回：雷达=%d / 推荐页=%d / 作者池=%d → 本轮开页实证 %d 题（%s）",
            self._last_recall_counts.get("radar", 0),
            self._last_recall_counts.get("recommend_dom", 0),
            self._last_recall_counts.get("author_pool", 0),
            len(picked),
            src_mix,
        )
        return picked[:count]

    def _select_custom(self, browser):
        """自选问题模式：跳过选题环节，直接进入给定问题的提取。

        校验设置里的问题链接（normalize_question_url 可识别
        /question/{id}）；无效则明确报错提醒，绝不静默回退选题。"""
        from config.story import CUSTOM_QUESTION_URL
        from applications.zhihu_story.browser_adapter import (
            normalize_question_url)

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
        """并行打开并提取多个问题的首答（共享 context 多 page）。

        所有 goto 先发出再等待——页面加载在浏览器进程并行，Playwright
        sync API 单线程即可完成（规避线程亲和问题，与 web_drivers/
        parallel.py 同原则）。每页独立检测与提取，失败原因单独记录、
        不阻塞其他页。结束后把操作页切回主 page，不改变调用方状态。

        返回 [{q, can_answer, reason, title, answer, footer}]。
        """
        from applications.zhihu_story.browser_adapter import _NAV_TIMEOUT
        main_page = browser.page
        pages = []
        closed_pages = set()
        total = len(questions)
        log.info(f"  并行打开 {total} 个候选问题页（浏览器内并发加载）…")
        try:
            for i, q in enumerate(questions, 1):
                p = None
                try:
                    p = browser.context.new_page()
                    p.goto(q["href"], wait_until="domcontentloaded",
                           timeout=_NAV_TIMEOUT)
                    pages.append((q, p))
                    log.info(f"    ✓ 已加载 {i}/{total}："
                             f"{q['title'][:28]}...")
                except Exception as exc:
                    if p is not None:
                        try:
                            p.close()
                        except Exception:
                            pass
                    try:
                        from web_drivers.browser_pool import (
                            WebInteractionError, WorkflowCancelled)
                        if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                            raise
                    except ImportError:
                        pass
                    log.warning(f"    ✗ 打开失败 {i}/{total}："
                                f"{q['title'][:28]}...（{exc}）")

            if not pages:
                log.warning("  本批候选页面全部打开失败，整批跳过")
                return []
            log.info(f"  ⚡ {len(pages)} 页已就绪，开始并行提取首答…")

            results = []
            for q, p in pages:
                try:
                    browser.switch_page(p)
                    can_answer, reason = browser.check_answerable()
                    if not can_answer:
                        log.info(f"  ⏭ {q['title'][:30]}...：{reason}")
                        self._record_unanswerable_if_permanent(
                            q.get("href"), q.get("title") or "", reason)
                        results.append({"q": q, "can_answer": False,
                                        "reason": reason})
                        continue
                    from config import story as story_config
                    max_ans = int(getattr(story_config, "TOPIC_VERIFY_MAX_ANSWERS", 3) or 3)
                    extracted = None
                    visible_fn = getattr(browser, "get_visible_answers", None)
                    if callable(visible_fn):
                        raw_vis = visible_fn(max_answers=max_ans, min_length=1)
                        if isinstance(raw_vis, dict) and isinstance(raw_vis.get("answers"), list):
                            extracted = raw_vis
                    if extracted is None:
                        data = browser.get_primary_answer(min_length=1)
                        if isinstance(data, dict) and (data.get("answer") or "").strip():
                            extracted = {
                                "title": (data.get("title") or "").strip(),
                                "topics": data.get("topics") or [],
                                "answers": [data],
                            }
                    answers_list = [
                        a for a in ((extracted or {}).get("answers") or [])
                        if isinstance(a, dict) and (a.get("answer") or "").strip()
                    ]
                    if not answers_list:
                        log.warning(f"  ✗ {q['title'][:30]}...：提取失败")
                        results.append({"q": q, "can_answer": True,
                                        "reason": "提取失败（容器/超时）"})
                        continue
                    first_ans = answers_list[0]
                    log.info(f"  ✓ {q['title'][:30]}...：{len(answers_list)} 条可见回答"
                             f"（首答 {len(first_ans['answer'])} 字）")
                    results.append({
                        "q": q,
                        "can_answer": True,
                        "reason": "",
                        "title": ((extracted or {}).get("title") or q.get("title") or "").strip(),
                        "topics": extracted.get("topics", q.get("topics")) or [],
                        "answers": answers_list,
                        "answer": first_ans["answer"],
                        "footer": first_ans.get("footer") or {},
                    })
                except Exception as exc:
                    try:
                        from web_drivers.browser_pool import (
                            WebInteractionError, WorkflowCancelled)
                        if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                            raise
                    except ImportError:
                        pass
                    log.warning(f"  ✗ {q['title'][:30]}...：{exc}")
                    results.append({"q": q, "can_answer": False, "extract_failed": True,
                                    "reason": f"提取异常：{exc}"})
                finally:
                    try:
                        p.close()
                        closed_pages.add(id(p))
                    except Exception:
                        pass
            return results
        finally:
            # 异常提前中断时关闭所有尚未关闭的候选页，防止共享 context 页面泄漏
            for _q, p in pages:
                if id(p) not in closed_pages:
                    try:
                        p.close()
                    except Exception:
                        pass
            browser.switch_page(main_page)

    def _extract_auto_parallel(self, browser, attempted, attempt=0, batch_texts=None):
        """全自动选题三阶段闭环（recall → verify → select，0 额外 Web 发送，0 模型 API 调用）。

        1. recall()：多源召回（热题雷达 + 推荐页 DOM + 作者池），默认分配 3 实时 + 2 探索开页；
        2. verify()：逐题检查可答性与前几条可见回答，用「年龄感知赞门槛 + 叙事故事实证」
           先检查官方标签，再淘汰书单、教程和干货讨论；
        3. select()：唯一终选函数，按 S = daily_pv / sqrt(1 + daily_new_answers)、探索配额
           与单一本地字符 n-gram 去重选出最优 1 题，并把本轮所有候选与淘汰原因写入遥测日志。
        """
        from config import story as story_config
        from config.story import (
            ENABLE_MATERIAL_LIKES_GATE,
            ENABLE_STORY_FILTER,
            MATERIAL_MIN_LIKES,
            MATERIAL_UNKNOWN_LIKES_POLICY,
            MIN_ANSWER_LENGTH,
            PARALLEL_EXTRACT_LIMIT,
        )
        from applications.zhihu_story.browser_adapter import normalize_question_url
        from core import topic_selector

        min_ref_chars = int(getattr(story_config, "TOPIC_RADAR_MIN_REF_CHARS", 1200) or 1200)

        min_verified_pool = max(1, int(getattr(story_config, "TOPIC_MIN_VERIFIED_POOL", 3) or 3))
        max_waves = max(1, int(getattr(story_config, "TOPIC_VERIFY_MAX_WAVES", 3) or 3))
        require_story_tag = bool(getattr(story_config, "TOPIC_REQUIRE_STORY_TAG", True))
        allow_verified_broad = bool(getattr(story_config, "TOPIC_BROAD_STORY_EVIDENCE_ENABLE", True))

        gate_reject_count = 0
        verified = []
        candidate_logs = []
        seen_qids = {topic_selector._canonical_qid(value) for value in attempted}
        recall_counts = Counter()
        waves_run = 0
        for wave in range(max_waves):
            try:
                self._reuse_recommend_page = wave > 0
                candidates = self._select_batch(
                    browser, avoid=attempted, count=PARALLEL_EXTRACT_LIMIT,
                )
            except _NoCandidatesRuntimeError:
                break
            finally:
                self._reuse_recommend_page = False

            wave_candidates = []
            wave_hrefs = set()
            for q in candidates:
                href = q.get("href")
                qid = topic_selector._canonical_qid(q.get("qid") or href)
                if not href or href in attempted or href in wave_hrefs or (qid and qid in seen_qids):
                    continue
                seen_qids.add(qid)
                wave_hrefs.add(href)
                wave_candidates.append(q)
            if not wave_candidates:
                break
            attempted.update(wave_hrefs)
            waves_run = wave + 1
            recall_counts.update(getattr(self, "_last_recall_counts", {}) or {})
            results = self._extract_batch_parallel(browser, wave_candidates)
            for r in results:
                q, raw_answers = _verification_input(r)
                q_title = q["title"]
                q_qid = q.get("qid") or topic_selector._canonical_qid(q.get("href"))
                base_log = {
                    "qid": q_qid,
                    "wave": waves_run,
                    "title": q_title[:80],
                    "source": q.get("source") or q.get("radar_source") or "",
                    "topics": q["topics"],
                    "topic_tier": None,
                    "expand_state": "unknown",
                    "is_paid_yanxuan": False,
                    "daily_pv": q.get("daily_pv"),
                    "daily_new_answers": topic_selector._extract_daily_new_answers(q),
                    "opportunity_s": q.get("opportunity_s"),
                    "verified": False,
                    "reject_reason": "",
                    "selected": False,
                }
                if not r.get("can_answer"):
                    reason = "extract_failed" if r.get("extract_failed") else "unanswerable"
                    base_log["reject_reason"] = f"{reason}:{r.get('reason') or ''}"
                    candidate_logs.append(base_log)
                    continue

                ver = topic_selector.verify_question_answers(
                    q,
                    raw_answers,
                    min_answer_length=MIN_ANSWER_LENGTH,
                    min_ref_chars=min_ref_chars,
                    min_likes=MATERIAL_MIN_LIKES,
                    likes_gate_enabled=ENABLE_MATERIAL_LIKES_GATE,
                    unknown_likes_policy=MATERIAL_UNKNOWN_LIKES_POLICY,
                    story_filter_enabled=ENABLE_STORY_FILTER,
                    require_story_tag=require_story_tag,
                    allow_verified_broad=allow_verified_broad,
                )
                # 通过时记录实际入选回答；被拒时保留首条预览的诊断信息。
                evidence = ver.get("verification") or next((a for a in raw_answers if isinstance(a, dict)), {})
                base_log.update(
                    topics=ver.get("topics", q["topics"]),
                    topic_tier=ver.get("topic_tier", "broad"),
                    topics_missing=ver.get("topics_missing", not q["topics"]),
                    expand_state=evidence.get("expand_state") or "unknown",
                    is_paid_yanxuan=evidence.get("is_paid_yanxuan") is True,
                    has_fiction_disclaimer=evidence.get("has_fiction_disclaimer") is True,
                )
                if not ver["verified"]:
                    if ver.get("likes_rejected") or ver.get("narrative_rejected"):
                        gate_reject_count += 1
                    base_log["reject_reason"] = ver.get("reject_reason") or "verify_failed"
                    base_log["inspected_count"] = ver.get("inspected_count", 0)
                    candidate_logs.append(base_log)
                    log.warning("  ✗ 回答实证未通过：%s（%s）",
                                q_title[:30], base_log["reject_reason"])
                    continue

                vmeta = ver["verification"]
                # 仅当开启叙事体实证过滤时，才自动采集高赞故事作者进入反向召回种子池
                if ENABLE_STORY_FILTER:
                    for qa in ver.get("qualified_answers") or ():
                        qfooter = qa.get("footer") or {}
                        if qfooter.get("author_url"):
                            topic_selector.record_verified_story_author(
                                qfooter.get("author_url"),
                                author_name=qfooter.get("author_name") or "",
                                likes=qa.get("likes"),
                            )

                verified_item = {
                    "q": q,
                    "title": q_title,
                    "answer": ver["answer"],
                    "footer": ver["footer"],
                    "verification": vmeta,
                    "_log_ref": base_log,
                }
                base_log.update({
                    "verified": True,
                    "likes": vmeta.get("best_answer_likes"),
                    "age_days": vmeta.get("best_answer_age_days"),
                    "newest_answer_age_days": vmeta.get("newest_answer_age_days"),
                    "recent_30d_story_count": vmeta.get("recent_30d_story_count"),
                    "verified_story_count": vmeta.get("verified_story_count"),
                    "inspected_count": vmeta.get("inspected_count"),
                })
                candidate_logs.append(base_log)
                verified.append(verified_item)

            if len(verified) >= min_verified_pool:
                break

        if not verified:
            topic_selector.record_topic_decision(
                recall_counts=recall_counts,
                candidate_logs=candidate_logs,
                winner=None,
                summary={"decision_mode": "all_rejected", "verified_count": 0, "waves": waves_run},
            )
            log.warning("  本批候选均未通过回答实证（不可答/非故事/低赞/过短），整批重新召回")
            return None, gate_reject_count

        recent_fps = topic_selector.load_recent_fingerprints(12)
        recent_modes = topic_selector.load_recent_decision_modes(12)
        best, summary = topic_selector.select_best_verified(
            verified,
            recent_texts=recent_fps,
            batch_texts=list(batch_texts or ()),
            decision_history=recent_modes,
        )
        summary.update(verified_count=len(verified), waves=waves_run)
        for item in verified:
            sel = item.get("_selection") or {}
            log_ref = item.get("_log_ref")
            if isinstance(log_ref, dict):
                log_ref["opportunity_s"] = sel.get("opportunity_s")
                log_ref["freshness_multiplier"] = sel.get("freshness_multiplier")
                log_ref["explore_score"] = sel.get("explore_score")
                log_ref["similarity"] = sel.get("similarity")
                log_ref["selected"] = item is best

        topic_selector.record_topic_decision(
            recall_counts=recall_counts,
            candidate_logs=candidate_logs,
            winner=best,
            summary=summary,
        )

        # 台账沿用原始流量机会分，决策日志另存新鲜度调整后的终选分。
        best["q"]["opportunity_s"] = (best.get("_selection") or {}).get("base_opportunity_s")
        self._remember_topic(
            best["q"],
            verification=best.get("verification"),
            decision_mode=summary.get("decision_mode") or "",
        )
        footer = best.get("footer") or {}
        final_url = normalize_question_url(best["q"]["href"]) or best["q"]["href"]
        log.info(
            "选题实证完成（mode=%s，%d/%d 通过实证）！标题：%s... | 参考=%d字 | 赞=%s | S=%s | sim=%.2f",
            summary.get("decision_mode"),
            len(verified),
            len(candidate_logs),
            best["title"][:45],
            len(best["answer"]),
            footer.get("likes"),
            summary.get("selected_opportunity_s"),
            float(summary.get("selected_similarity") or 0.0),
        )
        return (best["title"], best["answer"], footer, final_url, gate_reject_count)

    def extract_content(self, extra_avoid=None, fast_mode=False, batch_texts=None):
        """DOM 提取知乎问题标题和参考故事回答。

        默认全自动路径走 v6.7.0「多源召回 → 多回答实证 → 统一机会排序」三阶段闭环；
        manual / custom / fast_mode 走下方单页串行路径。
        """
        from config.story import (
            MIN_ANSWER_LENGTH,
            ENABLE_DOM_ANSWER_EXTRACTION,
            MAX_TOPIC_RETRY,
        )
        from applications.zhihu_story.browser_adapter import (
            normalize_question_url)

        # 旧位置调用 extract_content(True) 仍按 fast_mode 处理
        if isinstance(extra_avoid, bool) and fast_mode is False:
            extra_avoid, fast_mode = None, extra_avoid

        log.info("=" * 50)
        log.info("步骤 2：自动提取标题和回答（DOM 通道）")
        log.info("=" * 50)

        browser = self._browser()
        gate_reject_count = 0
        attempted = set()
        if extra_avoid:
            attempted.update(extra_avoid)

        parallel_enabled = not fast_mode and self._parallel_selection_enabled()
        if parallel_enabled:
            from core import topic_ledger
            self._require_login(browser)
            self.last_topic_meta = {}
            attempted.update(topic_ledger.load_seen_urls())
            if attempted:
                log.info("  跨轮去重：%d 题历史草稿或已答记录加入排除集", len(attempted))

        for attempt in range(MAX_TOPIC_RETRY + 1):
            if parallel_enabled:
                if attempt > 0:
                    log.warning(f"  本批候选均未通过实证，重新多源召回"
                                f"（第 {attempt}/{MAX_TOPIC_RETRY} 批）")
                if batch_texts:
                    result = self._extract_auto_parallel(
                        browser, attempted, attempt=attempt, batch_texts=batch_texts)
                else:
                    result = self._extract_auto_parallel(
                        browser, attempted, attempt=attempt)
                if result is not None:
                    if result[0] is None:
                        gate_reject_count += result[1]
                        continue
                    title, answer, footer, final_url, rejects = result
                    gate_reject_count += rejects
                    try:
                        from core import reference_corpus
                        reference_corpus.record_zhihu_reference(
                            title, answer, url=final_url, footer=footer)
                    except Exception:
                        pass
                    return title, answer, footer, final_url
                continue

            if attempt > 0:
                log.warning(f"  首答过短或不可回答，重新选题"
                            f"（第 {attempt}/{MAX_TOPIC_RETRY} 次）")
                self.select_topic(avoid=attempted)
            # 确保当前停在问题页（幂等重进，防止页面被外部跳转）
            url = normalize_question_url(browser.page.url)
            if url:
                attempted.add(url)
                browser.open_question(url)

            # ★ 先快速检测本问题是否可回答（DOM 替代 OCR「撤销删除」）
            try:
                can_answer, reason = browser.check_answerable()
            except Exception as exc:
                try:
                    from web_drivers.browser_pool import (
                        WebInteractionError, WorkflowCancelled)
                    if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                        raise
                except ImportError:
                    pass
                # 页面异常（风控/空壳/超时）视为不可判定，重新选题
                log.warning(f"  可回答性检测异常：{exc}")
                continue
            if not can_answer:
                log.warning(f"  问题不可回答：{reason}")
                self._record_unanswerable_if_permanent(url, "", reason)
                continue

            if ENABLE_DOM_ANSWER_EXTRACTION:
                try:
                    data = browser.get_primary_answer(min_length=1)
                except Exception as exc:
                    try:
                        from web_drivers.browser_pool import (
                            WebInteractionError, WorkflowCancelled)
                        if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                            raise
                    except ImportError:
                        pass
                    log.warning(f"  DOM 提取异常：{exc}，重新选题")
                    continue
                answer = (data or {}).get("answer") or ""
                length_limit = self._adaptive_min_length(attempt)
                likes_limit = self._adaptive_min_likes(attempt)
                self._log_gate_relax(attempt, length_limit, likes_limit,
                                     self._adaptive_min_length(0),
                                     self._adaptive_min_likes(0))
                if len(answer) >= length_limit:
                    title = (data or {}).get("title") or ""
                    footer = (data or {}).get("footer") or {}
                    # ★ 点赞门槛（与 batch 收集同一判定）：未达最低
                    # 赞同数的题目重新选题，避免 low-quality 素材入库
                    pass_likes, like_reason = self._material_likes_pass(
                        (footer or {}).get("likes"), likes_limit)
                    if not pass_likes:
                        gate_reject_count += 1
                        log.warning(f"  点赞门槛未过：{like_reason}"
                                    f"，重新选题")
                        continue
                    # ★ 返回最终实际提取的问题 URL：不可回答重选题后
                    # 不能沿用首次选题的 URL（否则发布导航到被跳过的题）
                    final_url = normalize_question_url(browser.page.url) or url
                    log.info(f"提取成功！标题：{title[:50]}... | "
                             f"回答：{len(answer)}字符")
                    if footer:
                        log.info(f"  footer: 赞={footer.get('likes')} "
                                 f"评={footer.get('comments')} "
                                 f"藏={footer.get('collects')} "
                                 f"喜={footer.get('hearts')} "
                                 f"发表={footer.get('publish_time')}")
                    else:
                        log.info("  footer 未采集（不影响单条流程）")
                    try:
                        from core import reference_corpus
                        reference_corpus.record_zhihu_reference(
                            title, answer, url=final_url, footer=footer)
                    except Exception:
                        pass
                    return title, answer, footer, final_url
                log.warning(f"  首答过短（{len(answer)} 字 < "
                            f"{length_limit}），尝试下一题")
            else:
                # DOM 提取被显式关闭：纯 DOM 通道无降级，直接失败
                raise RuntimeError(
                    "ENABLE_DOM_ANSWER_EXTRACTION 已关闭，但 UIA/OCR "
                    "屏幕降级通道已移除——请重新开启 DOM 提取后重试")

        # 全部重试耗尽：报错并给出门槛/质量失败统计（纯 DOM，无降级）
        reasons = []
        if gate_reject_count:
            reasons.append(f"{gate_reject_count} 次被点赞门槛拒绝")
        log.error("  DOM 通道尝试 %d 次未获合格首答%s",
                  MAX_TOPIC_RETRY + 1,
                  f"（其中 {', '.join(reasons)}）" if reasons else "")
        raise RuntimeError(
            f"提取失败：重试 {MAX_TOPIC_RETRY + 1} 次仍无合格首答"
            f"（检查长度、可回答性、点赞及故事适配筛选）"
            + (f"，其中 {gate_reject_count} 个候选被点赞门槛拒绝" if gate_reject_count
               else "")
            + "。具体排除原因见本次日志，可稍后重新选题")

    # ============================================================
    # 纯净模式：选题（只按流量/关注，无体裁规则）+ 提取（仅赞门槛）
    # ============================================================

    @staticmethod
    def _attention_signal(q):
        """纯净模式流量信号：创作中心关注量为主，首页流点赞兜底。"""
        return q.get("followers") or q.get("likes") or 0

    def select_topic_clean(self, avoid=None):
        """纯净模式选题：有飙升选飙升，无飙升按问题关注量选。

        刻意不做故事关键词白名单/大模型体裁筛选——这是对模型能力
        限制最狠的一层，纯净模式只保留「流量/关注」这一个信号。
        avoid：已尝试问题 href 集合（重试时避开）。
        """
        from config.story import QUESTION_SOURCE

        browser = self._browser()
        self._require_login(browser)
        self.last_topic_meta = {}

        if QUESTION_SOURCE == "custom":
            return self._select_custom(browser)

        try:
            from core import topic_ledger
            seen_urls = topic_ledger.load_seen_urls()
            if seen_urls:
                avoid = set(avoid or set()) | seen_urls
                log.info("  跨轮去重：%d 题历史发布记录加入排除集",
                         len(seen_urls))
        except Exception:
            log.debug("topic_ledger 不可用，跳过跨轮去重", exc_info=True)

        log.info("=" * 50)
        log.info("步骤 1：纯净模式选题（有飙升选飙升 · 无则按关注量）")
        log.info("=" * 50)

        all_qs, hot_qs, normal_qs = self._scan_recommend(
            browser, self._source_url())
        if not all_qs:
            raise RuntimeError(
                "候选页 DOM 解析为空（登录态/网络/页面结构，可重试）")

        avoid = avoid or set()

        # 滚动扩池：首屏无飙升题或候选不足时，多滚几屏找流量更好的题
        # （推荐池常见「唯一飙升题已答过、其余首答低赞」，扩池能显著提高命中率）
        from config.story import CLEAN_SELECT_SCREENS
        seen = {q["href"] for q in all_qs}
        screen = 0
        while screen + 1 < CLEAN_SELECT_SCREENS:
            live = [q for q in all_qs if q["href"] not in avoid]
            has_hot = any(q.get("is_hot") for q in live)
            if has_hot and len(live) >= 10:
                break
            screen += 1
            log.warning(f"  候选池不足或无飙升，滚动第 {screen}/"
                        f"{CLEAN_SELECT_SCREENS - 1} 屏扩池…")
            browser.scroll_feed()
            fresh = [q for q in browser.get_recommend_questions(max_cards=60)
                     if q.get("href") not in seen]
            if not fresh:
                break
            seen.update(q["href"] for q in fresh)
            all_qs = all_qs + fresh
            hot_qs = hot_qs + [q for q in fresh if q.get("is_hot")]
            normal_qs = normal_qs + [q for q in fresh if not q.get("is_hot")]

        pool = [q for q in all_qs if q["href"] not in avoid]
        if not pool:
            raise RuntimeError(
                f"候选 {len(all_qs)} 个均已尝试过/已发布（avoid="
                f"{len(avoid)}），请更换选题来源或稍后重试")

        log.info(f"  DOM 解析到 {len(all_qs)} 个问题"
                 f"（飙升 {len(hot_qs)} / 普通 {len(normal_qs)}）")

        hot_pool = [q for q in hot_qs if q["href"] not in avoid]
        if hot_pool:
            # 有飙升：飙升优先，其间按关注量排序（同一信号口径）
            hot_pool.sort(key=self._attention_signal, reverse=True)
            best = hot_pool[0]
            log.info(f"  ✓ 有飙升题 {len(hot_pool)} 个，优先选择："
                     f"{best['title'][:40]}..."
                     f"（关注={self._attention_signal(best)}）")
        else:
            # 无飙升：整池按问题关注量降序选
            pool.sort(key=self._attention_signal, reverse=True)
            best = pool[0]
            log.info(f"  ✓ 无飙升题，按问题关注量降序选择："
                     f"{best['title'][:40]}..."
                     f"（关注={self._attention_signal(best)}）")

        log.info("")
        log.info(f"✓ 纯净模式最终选择：{best['title'][:50]}...")
        meta = {
            "q_title": best.get("title") or "",
            "q_score": round(float(best.get("score") or 0), 1),
            "q_followers": best.get("followers"),
            "q_answers": best.get("answers"),
            "q_likes": best.get("likes"),
            "q_hot": bool(best.get("is_hot")),
            "q_is_hot": bool(best.get("is_hot")),
        }
        self.last_topic_meta = meta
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
        """纯净模式提取：长度底线 + 点赞门槛（逐轮放宽），不限体裁领域。

        保留 check_answerable（可回答性检测）——这是「这道题还能不能
        写回答」的技术性前置，不是内容限制。两道内容门槛：
          - 最短回答长度 ≥ MIN_ANSWER_LENGTH（设置里「最短回答」可调，
            防止太离谱的题目/一句话回答被当参考素材）；
          - 点赞门槛按轮次自适应放宽（CLEAN_LIKES_RELAX_FACTORS → CLEAN_
            MIN_LIKES_FLOOR），重试耗尽仍无合格时回退取整轮所见最高赞
            （且长度已达标的）首答，尽量不空转报错。

        initial_url：run_clean 已通过 select_topic_clean 选好的首轮 URL；
        非空且未尝试过时直接打开提取，失败后再走原有纯净选题重试循环。
        默认 None，完全兼容旧无参调用。
        """
        from config import story as story_config
        from config.story import (CLEAN_MIN_LIKES_FLOOR,
                                  MATERIAL_MIN_LIKES, MAX_TOPIC_RETRY,
                                  MIN_ANSWER_LENGTH, QUESTION_SOURCE)
        from applications.zhihu_story.browser_adapter import (
            normalize_question_url)
        from core import topic_selector

        base_likes = int(MATERIAL_MIN_LIKES)
        floor_likes = min(int(CLEAN_MIN_LIKES_FLOOR), base_likes)
        min_len = int(MIN_ANSWER_LENGTH)
        require_story_tag = bool(
            (self.auto_recommend or QUESTION_SOURCE != "custom")
            and getattr(story_config, "TOPIC_REQUIRE_STORY_TAG", True)
        )
        log.info("=" * 50)
        log.info(f"步骤 2：纯净模式提取（长度 ≥ {min_len}；初始点赞 ≥ "
                 f"{base_likes}，逐轮放宽至 ≥ {floor_likes}）")
        log.info("=" * 50)

        browser = self._browser()
        attempted = set()
        tag_reject_count = 0
        length_reject_count = 0
        likes_reject_count = 0
        best_candidate = None   # 兜底：整轮所见「长度达标」的最高赞首答

        for attempt in range(MAX_TOPIC_RETRY + 1):
            likes_limit = self._clean_adaptive_min_likes(attempt)
            if attempt > 0:
                log.warning("  纯净模式：长度/点赞门槛未过或不可回答，"
                            f"重新纯净选题（第 {attempt}/{MAX_TOPIC_RETRY}"
                            f" 次，当前点赞门槛 {likes_limit}）")
            if (attempt == 0 and initial_url
                    and initial_url not in attempted):
                url = initial_url
            else:
                url = self.select_topic_clean(avoid=attempted)
            attempted.add(url)
            browser.open_question(url)

            try:
                can_answer, reason = browser.check_answerable()
            except Exception as exc:
                try:
                    from web_drivers.browser_pool import (
                        WebInteractionError, WorkflowCancelled)
                    if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                        raise
                except ImportError:
                    pass
                log.warning(f"  可回答性检测异常：{exc}")
                continue
            if not can_answer:
                log.warning(f"  问题不可回答：{reason}")
                self._record_unanswerable_if_permanent(url, "", reason)
                continue

            try:
                data = browser.get_primary_answer(min_length=1)
            except Exception as exc:
                try:
                    from web_drivers.browser_pool import (
                        WebInteractionError, WorkflowCancelled)
                    if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                        raise
                except ImportError:
                    pass
                log.warning(f"  DOM 提取异常：{exc}，重新选题")
                continue
            answer = (data or {}).get("answer") or ""
            if not answer.strip():
                log.warning("  首答提取为空，重新选题")
                continue

            title = (data or {}).get("title") or ""
            footer = (data or {}).get("footer") or {}
            final_url = normalize_question_url(browser.page.url) or url
            likes = footer.get("likes")

            # ⓪ 严格 A 档官方故事标签门禁（在记录兜底候选之前拦截，杜绝非故事题混入兜底）
            if require_story_tag:
                tag_info = topic_selector.classify_question_topics(
                    (data or {}).get("topics"), title=title)
                if tag_info["tier"] != "story":
                    tag_reject_count += 1
                    why = tag_info["reason"] or (
                        "missing_story_tag" if tag_info["topics_missing"]
                        else f"broad_tag:{tag_info['topics'][0]}")
                    log.warning(f"  纯净模式：非 A 档故事标签（{why}），重新选题")
                    continue

            # ① 最短回答长度底线（先判长度，再判点赞）
            if len(answer) < min_len:
                length_reject_count += 1
                log.warning(f"  首答过短（{len(answer)} 字 < {min_len}），"
                            f"重新选题")
                continue

            # ② 记录「长度达标」的最高赞（兜底用；likes 未识别不参与排序）
            if likes is not None:
                if (best_candidate is None
                        or likes > best_candidate["_likes"]):
                    best_candidate = {
                        "title": title, "answer": answer,
                        "footer": footer, "url": final_url, "_likes": likes,
                    }

            # ③ 点赞门槛（逐轮放宽）
            pass_likes, like_reason = self._material_likes_pass(
                likes, likes_limit)
            if not pass_likes:
                likes_reject_count += 1
                log.warning(f"  点赞门槛未过：{like_reason}"
                            f"（当前门槛 {likes_limit}），重新选题")
                continue

            log.info(f"纯净模式提取成功！标题：{title[:50]}... | "
                     f"回答：{len(answer)}字符 | 赞={likes}")
            return title, answer, footer, final_url

        if best_candidate:
            log.warning(
                "  纯净模式：重试耗尽仍无 ≥%d 赞的首答，回退取池内"
                "「长度达标且最高赞」素材「%s」（赞=%d；长度被拒 %d 次、"
                "点赞被拒 %d 次）",
                CLEAN_MIN_LIKES_FLOOR, best_candidate["title"][:40],
                best_candidate["_likes"], length_reject_count,
                likes_reject_count)
            return (best_candidate["title"], best_candidate["answer"],
                    best_candidate["footer"], best_candidate["url"])

        raise RuntimeError(
            f"纯净模式提取失败：重试 {MAX_TOPIC_RETRY + 1} 次未取得合格首答"
            f"（标签被拒 {tag_reject_count} 次、长度被拒 {length_reject_count} 次、"
            f"点赞被拒 {likes_reject_count} 次，最短回答要求 {min_len} 字）")

    # ============================================================
    # 步骤4：发布到知乎（DOM）
    # ============================================================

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

    def collect_materials_batch(self, target):
        """
        批量素材收集：滚动推荐页 + 新开 tab 提取（DOM 通道）。

        流程（与原 OCR 版结构一致，仅替换操作方式）：
        1. 打开推荐页
        2. DOM 解析 → 规则筛选 → 取前 N 个新开 tab 提取
        3. 滚动下一屏，重复步骤 2
        4. 滚满 SCROLLS_PER_REFRESH 轮后重新打开推荐页刷新内容
        5. 循环直到采够 target 篇
        """
        from config.story import (
            MIN_ANSWER_LENGTH,
            BATCH_QUESTIONS_PER_PAGE,
            SCROLLS_PER_REFRESH,
            MATERIAL_MIN_LIKES,
            MAX_TOTAL_ATTEMPTS,
            ENABLE_DOM_ANSWER_EXTRACTION,
        )

        browser = self._browser()
        self._require_login(browser)

        materials = []
        visited_titles = set()
        refresh_count = 0
        total_scrolls = 0
        total_attempts = 0
        empty_rounds = 0

        def _advance_to_next_screen(page_idx, reason):
            """当前屏无可采内容时滚动下翻，避免重复解析同一屏。"""
            if len(materials) >= target:
                return
            if page_idx < SCROLLS_PER_REFRESH - 1:
                log.info(f"  {reason}，翻到下一屏")
                browser.scroll_feed()
            else:
                log.info(f"  {reason}，本轮推荐页扫描结束")

        # ── 外层：刷新循环 ──
        while (len(materials) < target and total_attempts < MAX_TOTAL_ATTEMPTS
               and empty_rounds < 8):
            refresh_count += 1
            log.info(f"\n{'='*40}")
            log.info(f"  🔄 候选页第 {refresh_count} 次加载"
                     f"（已采集 {len(materials)}/{target}）")
            log.info(f"{'='*40}")

            # 批量采集跟随选题来源（邀请回答/推荐话题）；
            # 自选问题模式仅支持单篇，批量时回退推荐页
            from config.story import QUESTION_SOURCE, ZHIHU_RECOMMEND_URL
            source_url = (ZHIHU_RECOMMEND_URL
                          if QUESTION_SOURCE == "custom"
                          else self._source_url())
            if QUESTION_SOURCE == "custom":
                log.warning("  自选问题模式仅用于单篇，批量采集回退「推荐话题」")
            browser.open_recommend_page(source_url)

            # ── 内层：逐屏滚动 ──
            for page_idx in range(SCROLLS_PER_REFRESH):
                if len(materials) >= target:
                    break
                if total_attempts >= MAX_TOTAL_ATTEMPTS:
                    break
                if empty_rounds >= 8:
                    log.warning("  连续 8 屏未采到合格素材，停止批量采集")
                    break
                before_screen_count = len(materials)

                total_scrolls += 1
                log.info(f"\n  ── 第 {total_scrolls} 屏"
                         f"（已采集 {len(materials)}/{target}）──")

                # DOM 解析当前屏
                all_questions = browser.get_recommend_questions(max_cards=60)
                if not all_questions:
                    empty_rounds += 1
                    log.warning("  未识别到问题")
                    _advance_to_next_screen(page_idx, "未识别到问题")
                    continue

                # 去重（同时跳过台账已答/不可答题）
                from core import topic_ledger
                new_qs = []
                for q in all_questions:
                    if q["title"] in visited_titles:
                        continue
                    try:
                        if topic_ledger.is_published(q.get("href") or ""):
                            visited_titles.add(q["title"])
                            continue
                    except Exception:
                        pass
                    new_qs.append(q)
                if not new_qs:
                    empty_rounds += 1
                    msg = f"当前屏 {len(all_questions)} 个问题全部已访问"
                    log.info(f"  {msg}")
                    _advance_to_next_screen(page_idx, msg)
                    continue

                log.info(f"  可见 {len(all_questions)} 个，"
                         f"新问题 {len(new_qs)} 个")

                # 仅排除显式微题 + 评分排序（故事适配由下方回答实证判断）
                candidates = self._exclude_micro_titles(new_qs)
                if not candidates:
                    # 标记本屏微题已访问并累加空轮计数，防全微题屏导致外层无限刷新
                    for q in new_qs:
                        visited_titles.add(q["title"])
                    empty_rounds += 1
                    log.info("  筛选后无可用问题")
                    _advance_to_next_screen(page_idx, "筛选后无可用问题")
                    continue
                for q in candidates:
                    q["score"] = self._dom_score(q)
                candidates.sort(
                    key=lambda q: (q.get("is_hot", False), q["score"]),
                    reverse=True,
                )

                # 取前 N 个进入提取
                pick = min(BATCH_QUESTIONS_PER_PAGE, len(candidates))
                to_enter = candidates[:pick]

                log.info(f"  本轮进入 {pick} 个问题：")
                for i, q in enumerate(to_enter):
                    hot = " [飙升]" if q.get("is_hot") else ""
                    log.info(f"    {i+1}. {q['title'][:40]}...{hot}")

                for q in to_enter:
                    visited_titles.add(q["title"])
                total_attempts += len(to_enter)

                if ENABLE_DOM_ANSWER_EXTRACTION:
                    # 并行提取本屏候选：所有页面加载在浏览器进程并行，
                    # 逐个等待不再串行累加（失败原因不阻塞其他候选）
                    results = self._extract_batch_parallel(browser, to_enter)
                else:
                    results = []
                from config import story as story_config
                from config.story import (
                    ENABLE_MATERIAL_LIKES_GATE,
                    ENABLE_STORY_FILTER,
                    MATERIAL_UNKNOWN_LIKES_POLICY,
                )
                from core import topic_selector
                min_ref_chars = int(getattr(story_config, "TOPIC_RADAR_MIN_REF_CHARS", 1200) or 1200)
                for r in results:
                    if len(materials) >= target:
                        break
                    if total_attempts >= MAX_TOTAL_ATTEMPTS:
                        log.warning("  已达到最大采集尝试数 "
                                    f"{MAX_TOTAL_ATTEMPTS}，停止采集")
                        break

                    q, raw_answers = _verification_input(r)
                    title = q["title"]
                    if not (r["can_answer"] and title):
                        log.warning("    ✗ 不可回答或提取失败，跳过")
                        continue
                    require_story_tag = bool(
                        getattr(story_config, "TOPIC_REQUIRE_STORY_TAG", True)
                    )
                    ver = topic_selector.verify_question_answers(
                        q,
                        raw_answers,
                        min_answer_length=MIN_ANSWER_LENGTH,
                        min_ref_chars=min_ref_chars,
                        min_likes=MATERIAL_MIN_LIKES,
                        likes_gate_enabled=ENABLE_MATERIAL_LIKES_GATE,
                        unknown_likes_policy=MATERIAL_UNKNOWN_LIKES_POLICY,
                        story_filter_enabled=ENABLE_STORY_FILTER,
                        require_story_tag=require_story_tag,
                        allow_verified_broad=bool(getattr(story_config, "TOPIC_BROAD_STORY_EVIDENCE_ENABLE", True)),
                    )
                    if not ver["verified"]:
                        log.info(f"    ✗ 回答实证未过：{ver.get('reject_reason')}，跳过素材")
                        continue

                    answer = ver["answer"]
                    footer = ver["footer"]
                    self._remember_topic(q, verification=ver.get("verification"), decision_mode="batch_dom")
                    materials.append({
                        "title": title,
                        "answer": answer,
                        "url": q["href"],
                        "index": len(materials) + 1,
                        "footer": footer or {},
                        "verification": ver.get("verification") or {},
                        "topic_meta": dict(self.last_topic_meta or {}),
                    })
                if len(materials) == before_screen_count:
                    empty_rounds += 1
                else:
                    empty_rounds = 0
                    footer_tag = ""
                    if footer:
                        footer_tag = (
                            f"｜赞{footer.get('likes', 0)} "
                            f"评{footer.get('comments', 0)} "
                            f"藏{footer.get('collects', 0)} "
                            f"喜{footer.get('hearts', 0)}"
                        )
                    log.info(f"    ✓ 素材 {len(materials)}/{target}"
                             f"（{len(answer)}字{footer_tag}）")

                # 本屏提取完毕，翻到下一屏
                if len(materials) < target and total_attempts < MAX_TOTAL_ATTEMPTS:
                    browser.scroll_feed()

        log.info(f"\n  素材收集完成：{len(materials)}/{target}"
                 f"（共 {total_scrolls} 屏，"
                 f"刷新推荐页 {refresh_count} 次，"
                 f"访问 {len(visited_titles)} 个问题，"
                 f"尝试提取 {total_attempts} 次）")
        return materials
