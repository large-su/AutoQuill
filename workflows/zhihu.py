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

from workflows.base import WorkflowBase

log = logging.getLogger(__name__)

# 模块级哨兵：_ai_pick_best 返回它表示「大模型判定候选全部不适合写故事」，
# 与 None（大模型不可用，沿用点赞最高）区分开，调用方据此整批重新选题。
_AI_SCREEN_REJECT_ALL = object()


class ZhihuWorkflow(WorkflowBase):
    """知乎平台工作流：浏览器操作全部走 DOM 通道。"""

    name = "zhihu"

    def __init__(self):
        from config.story import AUTHOR_PROFILE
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
            raise RuntimeError(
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
        if QUESTION_SOURCE == "invited":
            return ZHIHU_INVITED_URL
        return ZHIHU_RECOMMEND_URL

    @staticmethod
    def _parallel_selection_enabled():
        from config.story import QUESTION_SELECT_MODE, QUESTION_SOURCE
        return QUESTION_SELECT_MODE == "auto" and QUESTION_SOURCE != "custom"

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
                raise RuntimeError(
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
    def _topic_prior_multiplier(title):
        """Same topic priors and static downweights for DOM and radar ranking.

        The radar top-5 pick must not bypass the same-age like prior, the
        question-type prior and the recommendation downweight that the DOM
        scoring applies. Otherwise a high-volume but low-conversion listicle
        question can win the batch before the AI screen ever sees it.
        """
        if not title:
            return 1.0
        multiplier = 1.0
        try:
            from core.feedback_loop import topic_like_multiplier, topic_genre_multiplier
            prior = topic_like_multiplier(title)
            if prior is None:
                prior = topic_genre_multiplier(title)
            multiplier *= float(prior if prior is not None else 1.0)
        except Exception:
            pass
        try:
            from core.detectors import topic_type_multiplier
            multiplier *= float(topic_type_multiplier(title) or 1.0)
        except Exception:
            pass
        try:
            from config.story import STORY_DOWNWEIGHT_FACTOR, STORY_DOWNWEIGHT_KEYWORDS
            if any(keyword in title for keyword in STORY_DOWNWEIGHT_KEYWORDS):
                multiplier *= STORY_DOWNWEIGHT_FACTOR
        except Exception:
            pass
        return multiplier if multiplier > 0 else 1.0

    @staticmethod
    def _dom_score(q):
        """DOM 卡片评分：主信号×(次信号+1)，热度标签 ×2，题材口碑加权。

        两种候选页信号不同，自适应：
          - 创作中心推荐页：关注/回答（followers/answers）
          - 首页推荐流：赞/评论（likes/comments）
        互动越强越优先。随后叠加三个乘数，只调整顺序：
          1. 同龄赞同的题型、题材先验，样本不足时沿用历史题材口碑；
          2. 题型先验 detectors.topic_type_multiplier（2026-09-23 复盘：命题作文/
             微小说类流量池小得多——实测阅读/天中位 2.0 vs 求推荐 13.4、
             观点/讨论 28.5，写进去等于把当天配额丢进没人走的巷子）；
          3. 「求推荐」类降权 STORY_DOWNWEIGHT_FACTOR（这类题流量大但命中率
             参差，从硬排除改成降权——回放里有本期第一就出在这类题下）。
        """
        main = q.get("likes") or q.get("followers") or 0
        sec = q.get("comments") or q.get("answers") or 0
        score = main * (sec + 1)
        if q.get("is_hot"):
            score *= 2
        if q.get("title"):
            score *= ZhihuWorkflow._topic_prior_multiplier(q["title"])
        return score

    def _select_auto(self, browser, avoid=None):
        """全自动选题：DOM 解析 → 热度检测 → 规则筛选 → 评分选最优。

        筛选为空（整页无故事类问题）时滚动推荐页扩池重扫，最多
        MAX_SELECT_SCREENS 屏；仍无命中则明确报错——绝不静默选非
        故事热门话题（线上曾因此选到「美伊战争」）。
        avoid：已尝试问题 href 集合，选优与扩池时一并排除。"""
        from config.story import (
            ENABLE_STORY_FILTER, MAX_SELECT_SCREENS)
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

        # 筛选为空 → 滚动扩池重扫（瀑布流要滚动才渲染更多卡片）
        seen = {q["href"] for q in all_qs}
        screen = 0
        while (best is None and ENABLE_STORY_FILTER
               and screen < MAX_SELECT_SCREENS):
            screen += 1
            log.warning(f"  规则筛选无命中，滚动第 {screen}/"
                        f"{MAX_SELECT_SCREENS} 屏找故事类问题")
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
                "推荐页扫描多屏均未发现故事类问题（关键词白名单无"
                f"命中{tried}）。可重试（推荐页内容会刷新），或把 "
                "QUESTION_SELECT_MODE 改为 manual 手动选题。")

        log.info("")
        log.info("最终候选（前5）：")
        final_pool = hot_qs if hot_qs else all_qs
        final_pool.sort(key=lambda q: q["score"], reverse=True)
        for i, q in enumerate(final_pool[:5]):
            hot = " [飙升]" if q.get("is_hot") else ""
            story = " [故事]" if q.get("is_story") else ""
            marker = " ← 选择" if q is best else ""
            sig = (f"赞={q.get('likes')} 评={q.get('comments')}"
                   if q.get("likes") is not None else
                   f"关注={q.get('followers')} 答={q.get('answers')}")
            log.info(f"  {i+1}. {q['title'][:40]}{hot}{story}{marker}")
            log.info(f"     {sig} score={q['score']:.0f}")

        log.info("")
        log.info(f"✓ 最终选择：{best['title'][:50]}...")
        self._remember_topic(best)
        browser.open_question(best["href"])
        return best["href"]

    def _remember_topic(self, question):
        track = question.get("track") or ""
        if not track and question.get("title"):
            try:
                from core.topic_strategy import classify_track
                track = classify_track(question.get("title"))
            except Exception:
                track = ""
        self.last_topic_meta = {
            "q_score": round(float(question.get("score") or 0), 1),
            "q_followers": question.get("followers"),
            "q_answers": question.get("answers"),
            "q_likes": question.get("likes"),
            "q_hot": bool(question.get("is_hot")),
            "q_new_pv": question.get("new_pv"),
            "q_daily_pv": question.get("daily_pv"),
            "q_opportunity_score": question.get("opportunity_score"),
            "q_source_pool": question.get("radar_source"),
            "q_new_answers": (question.get("new_answer_num")
                              if question.get("new_answer_num") is not None
                              else question.get("new_answers")),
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

    @staticmethod
    def _apply_track_strategy(candidates, recent_tracks=None):
        """为候选池附加赛道标签、战略权重与防连发冷却分（不破坏原 score 契约）。"""
        if not candidates:
            return candidates
        try:
            from core import topic_strategy
            if not topic_strategy.strategy_enabled():
                return candidates
            history = (recent_tracks if recent_tracks is not None
                       else topic_strategy.load_recent_published_tracks(12))
            for q in candidates:
                title = q.get("title") or ""
                track, tw, cw, combined = topic_strategy.candidate_strategy_multiplier(
                    title, recent_tracks=history)
                q["track"] = track
                q["_track_weight"] = tw
                q["_cooldown_multiplier"] = cw
                q["_strategy_multiplier"] = combined
                q["_strategy_score"] = round(float(q.get("score") or 0.0) * combined, 4)
        except Exception:
            log.debug("赛道战略打分跳过（回退原 score）", exc_info=True)
        return candidates

    def _select_manual(self, browser, avoid=None):
        """手动选题：DOM 解析供参考，输入编号进入（无需鼠标）。
        avoid：已尝试问题 href 集合（重试时排除，避免再次进入）。"""
        avoid = avoid or set()
        all_qs, hot_qs, normal_qs = self._scan_recommend(
            browser, self._source_url())
        if not all_qs:
            raise RuntimeError(
                "候选页 DOM 解析为空（登录态/网络/页面结构，可重试）")

        # 规则筛选（替代 LLM 筛选）
        normal_filtered = self._apply_story_filter(normal_qs) or normal_qs
        candidates = hot_qs + normal_filtered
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
            story = " [故事]" if q.get("is_story") else ""
            log.info(f"    {i+1}. {q['title'][:40]}{hot}{story} "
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
        """批量选题：扫描候选池 → 规则筛选 → 评分排序 → 取前 count 个。

        与 _select_auto 同源（DOM 扫描 + 规则筛选 + 评分），但不打开
        任何页面——供并行提取一次取多个候选。候选不足时滚动扩池重扫
        （MAX_SELECT_SCREENS 屏上限）；仍无命中明确报错——绝不静默
        选非故事话题。avoid：已尝试问题 href 集合，选优与扩池排除。

        v6.2 起：推荐话题模式优先走热题雷达（按机会分排序）；雷达为空
        或不可用时干净回退到原 DOM 推荐页扫描。自选/邀请模式绝不走雷达。
        """
        from config import story as story_config
        from config.story import ENABLE_STORY_FILTER, MAX_SELECT_SCREENS
        avoid = avoid or set()

        radar_enabled = bool(getattr(story_config, "TOPIC_RADAR_HOT_ENABLE", True))
        select_mode = getattr(story_config, "QUESTION_SELECT_MODE", "auto")
        question_source = getattr(story_config, "QUESTION_SOURCE", "recommend")
        radar_fallback = []
        if (radar_enabled and select_mode == "auto"
                and question_source not in ("custom", "invited")):
            try:
                from core import topic_ledger, topic_radar
                radar_qs = topic_radar.fetch_radar_candidates(
                    browser, avoid=avoid)
                if radar_qs:
                    kept = (self._apply_story_filter(radar_qs)
                            if ENABLE_STORY_FILTER else list(radar_qs))
                    micro_skip = bool(getattr(
                        story_config, "MICRO_STORY_AUTO_SKIP", True))
                    radar_candidates = []
                    for q in kept:
                        href = q.get("href") or ""
                        if href in avoid:
                            continue
                        if micro_skip and topic_radar.is_micro_story_title(
                                q.get("title") or ""):
                            log.info("    ⏭ 微故事命题跳过：%s",
                                     (q.get("title") or "")[:30])
                            continue
                        try:
                            if topic_ledger.is_published(href):
                                log.info("    ⏭ 台账已发布跳过：%s",
                                         (q.get("title") or "")[:30])
                                continue
                        except Exception:
                            log.debug("台账查询失败（不阻断雷达选题）",
                                      exc_info=True)
                        mult = self._topic_prior_multiplier(q.get("title") or "")
                        q["_genre_multiplier"] = mult
                        q["score"] = (float(q.get("opportunity_score") or 0.0)
                                      * mult)
                        radar_candidates.append(q)
                    if radar_candidates:
                        self._apply_track_strategy(radar_candidates)
                        radar_candidates.sort(
                            key=lambda q: float(
                                q.get("_strategy_score")
                                if q.get("_strategy_score") is not None
                                else (q.get("score") or 0.0)
                            ),
                            reverse=True,
                        )
                        try:
                            from core import topic_strategy
                            max_per = int(getattr(story_config, "TOPIC_BATCH_MAX_PER_TRACK", 2))
                            max_hor = int(getattr(story_config, "TOPIC_BATCH_MAX_HORROR", 1))
                            all_horror = all(
                                (q.get("track") or topic_strategy.classify_track(q.get("title") or ""))
                                in topic_strategy.DEMOTED_TRACKS
                                for q in radar_candidates
                            )
                        except Exception:
                            topic_strategy = None
                            max_per, max_hor, all_horror = 2, 1, False

                        if all_horror:
                            radar_fallback = list(radar_candidates)
                            log.info("  热题雷达剩余候选全部为恐怖灵异赛道，补充扫描 DOM 推荐池寻优")
                        else:
                            picked_radar = (
                                topic_strategy.diversify_batch(
                                    radar_candidates, count,
                                    max_per_track=max_per, max_horror=max_hor)
                                if topic_strategy else radar_candidates[:count]
                            )
                            track_mix = " / ".join(
                                str(q.get("track") or "其他故事") for q in picked_radar
                            )
                            log.info(
                                f"  批量选题（热题雷达）：{len(radar_candidates)}"
                                f" 个候选，取前 {len(picked_radar)} 个并行提取"
                                f"（赛道分布：{track_mix}）")
                            return picked_radar
                    else:
                        log.info("  热题雷达候选均被筛选排除，回退 DOM 推荐页")
            except Exception as exc:      # noqa: BLE001 雷达不可用绝不阻断
                try:
                    from web_drivers.browser_pool import (
                        WebInteractionError, WorkflowCancelled)
                    if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                        raise
                except ImportError:
                    pass
                log.warning("  热题雷达不可用（%s），回退 DOM 推荐页", exc)

        all_qs, hot_qs, normal_qs = self._scan_recommend(
            browser, self._source_url())
        if not all_qs:
            if radar_fallback:
                log.warning("  DOM 推荐池为空，回退使用雷达剩余候选")
                return radar_fallback[:count]
            raise RuntimeError(
                "候选页 DOM 解析为空（登录态/网络/页面结构，可重试）")

        micro_skip_dom = bool(getattr(story_config, "MICRO_STORY_AUTO_SKIP", True))

        def _rank(qs):
            kept = self._apply_story_filter(qs) if ENABLE_STORY_FILTER else qs
            if micro_skip_dom:
                try:
                    from core.topic_radar import is_micro_story_title
                    kept = [q for q in kept
                            if not is_micro_story_title(q.get("title") or "")]
                except Exception:
                    pass
            self._apply_track_strategy(kept)
            kept.sort(
                key=lambda q: float(
                    q.get("_strategy_score")
                    if q.get("_strategy_score") is not None
                    else (q.get("score") or 0.0)
                ),
                reverse=True,
            )
            return kept

        # 飙升组在前（与 _pick_best 的「飙升优先」语义一致）
        candidates = [q for q in _rank(hot_qs) + _rank(normal_qs)
                      if q["href"] not in avoid]
        seen = {q["href"] for q in all_qs}

        screen = 0
        while (len(candidates) < count and ENABLE_STORY_FILTER
               and screen < MAX_SELECT_SCREENS):
            screen += 1
            log.warning(f"  候选不足 {count} 个，滚动第 {screen}/"
                        f"{MAX_SELECT_SCREENS} 屏找故事类问题")
            browser.scroll_feed()
            fresh = [q for q in browser.get_recommend_questions(max_cards=60)
                     if q.get("href") not in seen
                     and q.get("href") not in avoid]
            if not fresh:
                continue
            seen.update(q["href"] for q in fresh)
            for q in fresh:
                q["score"] = self._dom_score(q)
            fresh_hot = [q for q in fresh if q.get("is_hot")]
            fresh_normal = [q for q in fresh if not q.get("is_hot")]
            have = {q["href"] for q in candidates}
            for q in _rank(fresh_hot) + _rank(fresh_normal):
                if q["href"] not in have:
                    candidates.append(q)

        if not candidates:
            if radar_fallback:
                log.warning("  DOM 推荐池无新增匹配，回退使用雷达剩余候选")
                return radar_fallback[:count]
            tried = (f"，{len(avoid)} 题在历史或本轮排除集"
                     if avoid else "")
            raise RuntimeError(
                "推荐页扫描多屏均未发现故事类问题（关键词白名单无"
                f"命中{tried}）。可重试（推荐页内容会刷新），或把 "
                "QUESTION_SELECT_MODE 改为 manual 手动选题。")

        try:
            from core import topic_strategy
            max_per = int(getattr(story_config, "TOPIC_BATCH_MAX_PER_TRACK", 2))
            max_hor = int(getattr(story_config, "TOPIC_BATCH_MAX_HORROR", 1))
            candidates = topic_strategy.diversify_batch(
                candidates, max(count, len(candidates)),
                max_per_track=max_per, max_horror=max_hor)
        except Exception:
            pass
        log.info(f"  批量选题：{len(candidates)} 个候选，"
                 f"取前 {min(count, len(candidates))} 个并行提取")
        return candidates[:count]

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
        """点赞门槛判定（batch 与 single 共用）。返回 (通过?, 原因)。

        - gate 关闭 → 恒通过
        - likes 未识别 → 按 MATERIAL_UNKNOWN_LIKES_POLICY
          （keep=保留 / drop=跳过，drop 也记「未识别」原因便于排查）
        - likes < min_likes → 不通过，附数字原因
        """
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

    def _apply_story_filter(self, questions):
        """规则筛选：关键词白名单 + 反例黑名单（替代 LLM 筛选）。

        白名单命中且未命中黑名单才保留。黑名单用于拦下「求推荐/书单/
        写作教学/变现」这类通过了白名单却写不出故事的问题（答案是书单
        或方法论，不是故事体）。
        """
        if not questions:
            return questions
        from config.story import (
            ENABLE_STORY_FILTER, STORY_INCLUDE_KEYWORDS,
            STORY_EXCLUDE_KEYWORDS)
        if not ENABLE_STORY_FILTER:
            return questions

        from core.topic_strategy import matches_story_topic
        filtered = []
        for q in questions:
            title = q.get("title", "")
            if matches_story_topic(
                title,
                include_keywords=STORY_INCLUDE_KEYWORDS,
                exclude_keywords=STORY_EXCLUDE_KEYWORDS,
            ):
                q["is_story"] = True
                filtered.append(q)

        if filtered:
            log.info(f"  规则筛选：{len(questions)}→{len(filtered)}"
                     f"（保留 {len(filtered)} 个）")
        else:
            log.info("  规则筛选后无可用问题")

        return filtered

    def _pick_best(self, all_questions, hot_questions, normal_questions,
                   avoid=None):
        """从候选中选出最优问题；无合格候选返回 None（绝不回退）。

        ★ 规则筛选强制生效：筛选为空时不能回退到未筛选列表——否则
        会选到「美伊战争」这类与故事写作无关的热门话题（线上翻车
        正是这个回退：日志「规则筛选后无可用问题」后按分数选了
        美伊战争）。返回 None 由调用方滚动扩池或明确报错。
        avoid：已尝试问题 href 集合，排除后再选优。"""
        from config.story import ENABLE_STORY_FILTER

        if avoid:
            all_questions = [q for q in all_questions
                             if q["href"] not in avoid]
            hot_questions = [q for q in hot_questions
                             if q["href"] not in avoid]
            normal_questions = [q for q in normal_questions
                                if q["href"] not in avoid]
            if not all_questions:
                log.info(f"  候选已全部尝试过（{len(avoid)} 个），"
                         "排除后无可用候选")

        def keep(qs):
            return self._apply_story_filter(qs) if ENABLE_STORY_FILTER else qs

        if hot_questions:
            log.info("走飙升优先分支")
            if len(hot_questions) == 1:
                log.info(f"  唯一飙升问题：{hot_questions[0]['title'][:40]}...")
            kept = keep(hot_questions)
            if kept:
                self._apply_track_strategy(kept)
                kept.sort(
                    key=lambda q: float(
                        q.get("_strategy_score")
                        if q.get("_strategy_score") is not None
                        else (q.get("score") or 0.0)
                    ),
                    reverse=True,
                )
                return kept[0]
            log.warning("  飙升问题均被规则排除，回退到普通问题")
            kept_normal = keep(normal_questions) if normal_questions else []
            if kept_normal:
                self._apply_track_strategy(kept_normal)
                kept_normal.sort(
                    key=lambda q: float(
                        q.get("_strategy_score")
                        if q.get("_strategy_score") is not None
                        else (q.get("score") or 0.0)
                    ),
                    reverse=True,
                )
                return kept_normal[0]
            return None

        log.info("无飙升，走综合评分分支")
        kept = keep(all_questions)
        if not kept:
            log.info("  规则筛选后无可用问题")
            return None
        self._apply_track_strategy(kept)
        kept.sort(
            key=lambda q: float(
                q.get("_strategy_score")
                if q.get("_strategy_score") is not None
                else (q.get("score") or 0.0)
            ),
            reverse=True,
        )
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
                    # goto 失败时新开的 page 未进入 pages 列表，必须在
                    # 这里关闭，否则失败页面会在共享 context 中泄漏
                    if p is not None:
                        try:
                            p.close()
                        except Exception:
                            pass
                    log.warning(f"    ✗ 打开失败 {i}/{total}："
                                f"{q['title'][:28]}...（{exc}）")

            if not pages:
                log.warning("  本批候选页面全部打开失败，整批跳过")
                return []
            log.info(f"  ⚡ {len(pages)} 页已就绪，开始并行提取首答…")

            results = []
            for q, p in pages:
                browser.switch_page(p)
                try:
                    can_answer, reason = browser.check_answerable()
                    if not can_answer:
                        log.info(f"  ⏭ {q['title'][:30]}...：{reason}")
                        self._record_unanswerable_if_permanent(
                            q.get("href"), q.get("title") or "", reason)
                        results.append({"q": q, "can_answer": False,
                                        "reason": reason})
                        continue
                    data = browser.get_primary_answer(min_length=1)
                    answer = (data or {}).get("answer") or ""
                    if not answer.strip():
                        log.warning(f"  ✗ {q['title'][:30]}...：提取失败")
                        results.append({"q": q, "can_answer": True,
                                        "reason": "提取失败（容器/超时）"})
                        continue
                    log.info(f"  ✓ {q['title'][:30]}...：{len(answer)}字")
                    results.append({"q": q, "can_answer": True, "reason": "",
                                    "title": (data.get("title") or "").strip(),
                                    "answer": answer,
                                    "footer": data.get("footer") or {}})
                except Exception as exc:
                    log.warning(f"  ✗ {q['title'][:30]}...：{exc}")
                    results.append({"q": q, "can_answer": False,
                                    "reason": f"提取异常：{exc}"})
                finally:
                    try:
                        p.close()
                    except Exception:
                        pass
            return results
        finally:
            browser.switch_page(main_page)

    def _ai_pick_best(self, good):
        """大模型从合格候选中挑最适合写知乎故事/小说的 1 个。

        good: [{q:{title,href}, answer, footer, ...}]
        返回：
          - 候选 dict：选中最适合写故事的 1 个（供调用方取 best）
          - None：开关关闭 / LLM 不可用（调用方沿用点赞最高）
          - _AI_SCREEN_REJECT_ALL：LLM 判定「全部都不适合写故事」
            （调用方应整批重新选题，而非退而求其次选点赞最高）
        通道与主链路一致：API 模式走服务商 API，Web 模式走网页版大模型。
        """
        from config.story import QUESTION_AI_SCREEN
        from web_drivers.browser_pool import WebLoginRequired
        if not QUESTION_AI_SCREEN:
            return None
        try:
            from core.feedback_loop import topic_like_multiplier
            from story_scoring import screen_question_pool
            cands = []
            for i, r in enumerate(good):
                q = r.get("q") or {}
                card = {"index": i + 1,
                        "title": q.get("title") or "",
                        "answer": r.get("answer") or "",
                        "_raw": r}
                for key, aliases in (
                        ("daily_pv", ("daily_pv",)),
                        ("answers", ("answers",)),
                        ("new_answers", ("new_answers", "new_answer_num")),
                        ("is_hot", ("is_hot",)),
                        ("radar_source", ("radar_source",)),
                        ("opportunity_score", ("opportunity_score",)),
                        ("track", ("track",)),
                        ("_strategy_score", ("_strategy_score",)),
                        ("_strategy_multiplier", ("_strategy_multiplier",))):
                    for alias in aliases:
                        if q.get(alias) is not None:
                            card[key] = q.get(alias)
                            break
                cands.append(card)
            picked = screen_question_pool(cands, topic_preference=topic_like_multiplier)
            if not picked:
                # 空列表 = LLM 成功判定全部 keep=false（不适合写故事）。
                # 失败时 screen_question_pool 原样返回非空的 cands，不会到这里。
                return _AI_SCREEN_REJECT_ALL
            # 题型先验在最终选优处的落地（2026-09-24 日志实证：只打折扣不够，
            # 大模型仍可能把命题作文挑成最佳——受众只有求推荐类的 1/7）
            from core.detectors import order_prefer_large_audience
            ordered = order_prefer_large_audience(picked)
            if ordered[0] is not picked[0]:
                log.info("  题型先验：跳过命题作文《%s》，改选《%s》",
                         (picked[0].get("title") or "")[:30],
                         (ordered[0].get("title") or "")[:30])
            best_raw = ordered[0].get("_raw")
            if not best_raw:
                return None
            log.info("大模型筛选：从 %d 个合格候选中挑出最适合写故事的 1 个：%s",
                     len(good), best_raw["q"]["title"][:40])
            return best_raw
        except WebLoginRequired:
            raise
        except Exception as exc:
            try:
                from web_drivers.browser_pool import (
                    WebInteractionError, WorkflowCancelled)
                if isinstance(exc, (WorkflowCancelled, WebInteractionError)):
                    raise
            except ImportError:
                pass
            log.warning("大模型筛选不可用（沿用点赞最高）：%s", exc)
            return None

    def _extract_auto_parallel(self, browser, attempted, attempt=0):
        """全自动选题并行提取一批候选，取点赞最高的合格者。

        一批 PARALLEL_EXTRACT_LIMIT 个候选并行提取；过短/不可回答/
        低赞各自记录，不阻塞其他候选。返回 (title, answer, footer,
        final_url, gate_reject_count)；整批全败返回 (None,
        gate_reject_count)（调用方累加拒绝统计后整批重选，attempted
        已累计排除）。
        """
        from config.story import PARALLEL_EXTRACT_LIMIT
        from applications.zhihu_story.browser_adapter import (
            normalize_question_url)

        length_limit = self._adaptive_min_length(attempt)
        likes_limit = self._adaptive_min_likes(attempt)

        candidates = self._select_batch(browser, avoid=attempted,
                                        count=PARALLEL_EXTRACT_LIMIT)
        attempted.update(q["href"] for q in candidates)
        results = self._extract_batch_parallel(browser, candidates)

        gate_reject_count = 0
        good = []
        for r in results:
            answer = r.get("answer") or ""
            if not (r["can_answer"] and len(answer) >= length_limit):
                continue
            footer = r.get("footer") or {}
            pass_likes, like_reason = self._material_likes_pass(
                footer.get("likes"), likes_limit)
            if not pass_likes:
                gate_reject_count += 1
                log.warning(f"  ✗ {r['q']['title'][:30]}...："
                            f"点赞门槛未过（{like_reason}）")
                continue
            good.append(r)
        if not good:
            log.warning("  本批候选均不合格（过短/不可回答/低赞），"
                        "整批重新选题")
            return None, gate_reject_count

        radar_run = any(r.get("q", {}).get("radar_source") for r in good)
        if radar_run:
            # 热题雷达题：fail-closed 叙事参考门槛，书单/金句堆叠直接拒，
            # 绝不退而求其次拿一段语录去参考写作。
            try:
                from config import story as story_config
                from core.topic_radar import is_narrative_story_reference
                min_ref_chars = int(getattr(
                    story_config, "TOPIC_RADAR_MIN_REF_CHARS", 1200))
            except Exception:
                from core.topic_radar import is_narrative_story_reference
                min_ref_chars = 1200
            qualified = []
            for r in good:
                ok_ref, ref_reason = is_narrative_story_reference(
                    r.get("answer") or "", min_chars=min_ref_chars)
                if not ok_ref:
                    gate_reject_count += 1
                    log.warning(
                        "  ✗ 雷达候选参考回答未通过叙事门槛：%s（%s）",
                        (r.get("q", {}).get("title") or "")[:30],
                        ref_reason)
                    continue
                qualified.append(r)
            if not qualified:
                log.warning("  本批雷达候选均未通过叙事参考门槛，整批重新选题")
                return None, gate_reject_count
            good = qualified

            def _radar_rank(record):
                q = record.get("q") or {}
                strat = q.get("_strategy_score")
                if strat is not None:
                    try:
                        return float(strat)
                    except (TypeError, ValueError):
                        pass
                base_score = float(q.get("opportunity_score") or 0.0)
                mult = q.get("_genre_multiplier")
                if mult is None:
                    mult = 1.0
                try:
                    return base_score * float(mult or 1.0)
                except (TypeError, ValueError):
                    return base_score

            good.sort(key=_radar_rank, reverse=True)
        else:
            good.sort(key=lambda r: (r.get("footer") or {}).get("likes") or 0,
                      reverse=True)
        # 模型筛掉不适合写故事的候选，再用真实反馈区分相近题目。
        best = self._ai_pick_best(good)
        if best is _AI_SCREEN_REJECT_ALL:
            # 大模型判定这批候选全部不适合写故事 → 整批重新选题，绝不
            # 退而求其次用点赞最高的非故事题（正是「选题非故事」的痛点）
            log.warning("  大模型判定本批候选均不适合写故事，整批重新选题")
            return None, gate_reject_count
        best = best or good[0]
        self._remember_topic(best["q"])
        footer = best.get("footer") or {}
        final_url = (normalize_question_url(best["q"]["href"])
                     or best["q"]["href"])
        log.info(f"提取成功（并行批 {len(good)} 个合格取最优）！"
                 f"标题：{best['title'][:50]}... | "
                 f"回答：{len(best['answer'])}字符 | "
                 f"赞={footer.get('likes')}")
        return (best["title"], best["answer"], footer, final_url,
                gate_reject_count)

    def extract_content(self, extra_avoid=None, fast_mode=False):
        """DOM 提取知乎问题标题和首答。

        主通道：check_answerable（DOM 检测「撤销删除」）+
        get_primary_answer（DOM 提取正文与互动数据）。

        首答过短或问题不可回答时重新选题再试（MAX_TOPIC_RETRY 次）；
        全部失败报错并给出失败原因统计（UIA/OCR 屏幕降级已移除——
        纯 DOM 通道，可无头运行）。

        extra_avoid：额外排除的已抓取问题 href 集合（批量精选跨轮去重）；
        默认 None，完全兼容旧无参调用。
        fast_mode 保留为第二参数兼容旧位置调用 extract_content(True)。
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
        gate_reject_count = 0   # 点赞门槛拒绝计数（重试耗尽时提示）
        attempted = set()       # 已尝试问题 href（重选时避开，
                                # 防候选池不变时反复选同一题）
        if extra_avoid:
            attempted.update(extra_avoid)

        # 全自动选题：一批并行提取候选，取点赞最高的合格者——串行试错
        # 改为整批并行，失败原因不阻塞其他候选（manual/custom/fast_mode
        # 走下方原串行路径，行为不变）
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
                    log.warning(f"  本批候选均不合格，重新批量选题"
                                f"（第 {attempt}/{MAX_TOPIC_RETRY} 批）")
                self._log_gate_relax(attempt,
                                     self._adaptive_min_length(attempt),
                                     self._adaptive_min_likes(attempt),
                                     self._adaptive_min_length(0),
                                     self._adaptive_min_likes(0))
                result = self._extract_auto_parallel(browser, attempted,
                                                     attempt=attempt)
                if result is not None:
                    if result[0] is None:
                        # 整批全败：_extract_auto_parallel 返回
                        # (None, 点赞门槛拒绝数) → 累加统计后整批重选
                        gate_reject_count += result[1]
                        continue
                    title, answer, footer, final_url, rejects = result
                    gate_reject_count += rejects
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
        from config.story import (CLEAN_MIN_LIKES_FLOOR,
                                  MATERIAL_MIN_LIKES, MAX_TOPIC_RETRY,
                                  MIN_ANSWER_LENGTH)
        from applications.zhihu_story.browser_adapter import (
            normalize_question_url)

        base_likes = int(MATERIAL_MIN_LIKES)
        floor_likes = min(int(CLEAN_MIN_LIKES_FLOOR), base_likes)
        min_len = int(MIN_ANSWER_LENGTH)
        log.info("=" * 50)
        log.info(f"步骤 2：纯净模式提取（长度 ≥ {min_len}；初始点赞 ≥ "
                 f"{base_likes}，逐轮放宽至 ≥ {floor_likes}）")
        log.info("=" * 50)

        browser = self._browser()
        attempted = set()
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
                log.warning(f"  可回答性检测异常：{exc}")
                continue
            if not can_answer:
                log.warning(f"  问题不可回答：{reason}")
                self._record_unanswerable_if_permanent(url, "", reason)
                continue

            try:
                data = browser.get_primary_answer(min_length=1)
            except Exception as exc:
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
            f"（长度被拒 {length_reject_count} 次、点赞被拒 "
            f"{likes_reject_count} 次，最短回答要求 {min_len} 字）")

    # ============================================================
    # 步骤4：发布到知乎（DOM）
    # ============================================================

    def publish(self, story, title, url, md_path=None):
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

        saved = browser.publish_story(story, question_url=url)
        if not saved:
            raise RuntimeError(
                "编辑器写入后服务端草稿未在等待窗口内确认"
                "（请打开浏览器人工确认草稿后手动发布）")
        log.info("  服务端草稿已确认（编辑器写入通道）")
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

                # 去重
                new_qs = [q for q in all_questions
                          if q["title"] not in visited_titles]
                if not new_qs:
                    empty_rounds += 1
                    msg = f"当前屏 {len(all_questions)} 个问题全部已访问"
                    log.info(f"  {msg}")
                    _advance_to_next_screen(page_idx, msg)
                    continue

                log.info(f"  可见 {len(all_questions)} 个，"
                         f"新问题 {len(new_qs)} 个")

                # 规则筛选 + 评分排序
                candidates = self._apply_story_filter(new_qs)
                if not candidates:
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
                for r in results:
                    if len(materials) >= target:
                        break
                    if total_attempts >= MAX_TOTAL_ATTEMPTS:
                        log.warning("  已达到最大采集尝试数 "
                                    f"{MAX_TOTAL_ATTEMPTS}，停止采集")
                        break

                    q = r["q"]
                    answer = r.get("answer") or ""
                    title = r.get("title") or ""
                    if not (r["can_answer"] and title
                            and len(answer) >= MIN_ANSWER_LENGTH):
                        log.warning(f"    ✗ DOM 提取失败或过短"
                                    f"（{len(answer)}字）")
                        continue

                    footer = r.get("footer") or {}
                    likes = footer.get("likes")
                    pass_likes, like_reason = self._material_likes_pass(
                        likes, MATERIAL_MIN_LIKES)
                    if not pass_likes:
                        log.info(f"    ✗ 点赞门槛未过：{like_reason}"
                                 f"，跳过素材")
                        continue

                    materials.append({
                        "title": title,
                        "answer": answer,
                        "url": q["href"],
                        "index": len(materials) + 1,
                        "footer": footer or {},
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
