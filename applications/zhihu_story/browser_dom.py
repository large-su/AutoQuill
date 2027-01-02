"""知乎只读页面操作。导航、懒加载、回答提取和可答性核对。"""

import logging
import time

log = logging.getLogger(__name__)

from core.task_context import check_cancel as _check_cancel

from .browser_utils import (
    INTERACTION_ABORTS,
    _NAV_TIMEOUT,
    _RECOMMEND_QUESTIONS_JS,
    _AUTHOR_LINKS_JS,
    _EXPAND_FIRST_COLLAPSED_JS,
    _PRIMARY_ANSWER_JS,
    _VISIBLE_ANSWERS_JS,
    normalize_question_url,
    normalize_author_url,
    extract_answer_id,
)


def _answer_fields(item):
    """首答和多答共用同一组回答级字段，标签则只属于问题。"""
    return {
        "answer": (item.get("answer") or "").strip(),
        "footer": item.get("footer") or {},
        "is_paid_yanxuan": item.get("is_paid_yanxuan") is True,
        "has_fiction_disclaimer": item.get("has_fiction_disclaimer") is True,
        "expand_state": item.get("expand_state") or "unknown",
    }


class DomReadMixin:

    def open_recommend_page(self, url=None):
        """打开选题候选页：默认创作中心「推荐问题」（原 workflow 入口，
        候选池为「等你来答」的优质问题，对写作选题对口；首页推荐流
        为全品类大杂烩，已弃用为默认）。

        也可传创作中心「邀请回答」页 URL（选题来源 QUESTION_SOURCE
        切换为 invited 时传入），两页同构（.ToolsQuestion 行卡片）。"""
        if url is None:
            from applications.zhihu_story.config import ZHIHU_RECOMMEND_URL
            url = ZHIHU_RECOMMEND_URL
        _check_cancel()
        self.page.goto(url, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)
        time.sleep(1.5)
        # 瀑布流首屏常在滚动后补充渲染，滚动一次触发
        try:
            self._safe_evaluate("() => window.scrollBy(0, 800)")
            time.sleep(0.8)
        except INTERACTION_ABORTS:
            raise
        except Exception:
            pass
        return self

    def get_recommend_questions(self, max_cards=30):
        """返回推荐页候选：[{title, href, likes, comments}]，href 为纯问题 URL"""
        items = self._safe_evaluate(_RECOMMEND_QUESTIONS_JS) or []
        cleaned = []
        for it in items:
            url = normalize_question_url(it.get("href"))
            if url:
                it["href"] = url
                cleaned.append(it)
        return cleaned[:max_cards]

    # ----------------------------------------------------------
    # 语义接口：问题页提取
    # ----------------------------------------------------------

    def open_question(self, url, force=False):
        """进入问题页；已在同一问题页时默认跳过重载（真幂等）。

        goto 同一 URL 会整页重载（空白加载 + 触发风控的概率），提取
        流程会多次重进同一问题，幂等跳过避免重复导航。force=True
        强制重新导航——发布前页面已闲置数分钟（生成耗时），强制
        一次定位到目标 URL 更可靠，也符合「发布只跳一次」的预期。"""
        target = normalize_question_url(url) or url
        current = normalize_question_url(self.page.url)
        reload_page = force or not current or current != target
        if reload_page:
            # 慢首屏只重试一次，第二次允许双倍导航时间。
            for attempt, timeout in enumerate((_NAV_TIMEOUT, 2 * _NAV_TIMEOUT), 1):
                _check_cancel()
                try:
                    self.page.goto(target, wait_until="domcontentloaded", timeout=timeout)
                    break
                except INTERACTION_ABORTS:
                    raise
                except Exception as exc:
                    log.warning("browser_adapter: 打开问题页 %s 失败（第 %d 次，%ds）: %s",
                                target, attempt, timeout // 1000, exc)
                    if attempt == 2:
                        raise RuntimeError(f"打开问题页失败：{target}") from exc
        self._prime_answer_container(timeout=8)
        if reload_page:
            time.sleep(0.5)
        return self

    def _prime_answer_container(self, timeout):
        """导航后先触发懒加载。正式提取有自己的重试预算，不在这里判定无正文。"""
        try:
            if not self._wait_answer_container(timeout=timeout):
                log.warning("browser_adapter: 正文容器未在 %ds 内出现，继续", timeout)
        except INTERACTION_ABORTS:
            raise
        except Exception as exc:
            log.debug("浏览器导航后预读失败：%s", exc)

    def _wait_answer_container(self, timeout=15):
        """轮询等待首答容器出现；每次轮询前向下滚动触发懒加载。

        页面冷加载/慢网络时容器延迟渲染，单次 8s 等待经常落空，
        导致首答被误判为过短而降级 OCR；且知乎问题页不滚动就不
        渲染首答（实测：刚进入只有骨架，下滑后才加载）。

        循环：检测 → 无则下滑触发渲染 → 等渲染完成（轮询检测，
        最多 ~2s）→ 滑回原位 → 再检测。回位是关键：一直下滑会
        触发无限滚动不断加载更多回答（页面越拖越长、首答 scope
        漂移），回位后只保留首屏已渲染的内容。

        渲染窗口：曾固定下滑后 1s 即回位——知乎懒加载渲染需要
        更久，回位时内容还没渲染出来，检测永远落空、15s 超时。
        现在下滑后轮询等容器出现（快的页面几百 ms 即返回），
        渲染成功再回位（已渲染的 DOM 不因回位消失）。"""
        probe = "() => !!document.querySelector('.QuestionAnswer-content, .AnswerItem, .RichContent-inner')"
        deadline = time.time() + timeout
        start = time.time()
        last_log = 0.0
        while time.time() < deadline:
            _check_cancel()
            if self._safe_evaluate(probe):
                return True
            # 下滑触发懒加载：分段小步滚动 + 间隔（模拟人手滚轮）。
            # 一次性 scrollBy(0,600) 是瞬间大跳，知乎懒加载有时不
            # 触发（快速滚动被跳过/防抖）；连续小段滚动产生多次
            # scroll 事件，渲染更可靠。6×100px，每段间隔 60ms，
            # 总耗时 ~360ms 的连续下滑过程。
            self._safe_evaluate(
                "async () => {"
                "  const steps = 6, stepPx = 100, delayMs = 60;"
                "  for (let i = 0; i < steps; i++) {"
                "    window.scrollBy(0, stepPx);"
                "    await new Promise(r => setTimeout(r, delayMs));"
                "  }"
                "  return true;"
                "}"
            )
            # 渲染窗口：轮询等容器出现，最多 ~2s（间隔 500ms×4）
            rendered = False
            for _ in range(4):
                _check_cancel()
                if self._safe_evaluate(probe):
                    rendered = True
                    break
                self.page.wait_for_timeout(500)
            # 滑回原位：避免触发无限加载更多回答
            self._safe_evaluate("() => { window.scrollTo(0, 0); return true; }")
            self.page.wait_for_timeout(400)
            if rendered:
                return True
            # 进度日志：此循环可能长达 15s，无日志会让用户误以为卡住
            now = time.time()
            if now - last_log >= 5:
                last_log = now
                log.info("browser_adapter: 等待首答渲染… 已等 %.0fs/%ds"
                         "（下滑触发懒加载）", now - start, timeout)
        return False

    def _answer_text_len(self):
        """首答容器当前正文长度（就绪流程的稳定判据）。"""
        n = self._safe_evaluate(
            "() => { const el = document.querySelector("
            "'.QuestionAnswer-content .RichContent-inner, "
            ".AnswerItem .RichContent-inner, .RichContent-inner');"
            " return el ? el.innerText.length : 0; }")
        return n or 0

    def _settle_answer_page(self, timeout=15):
        """首答就绪流程：展开第一个回答的「阅读全文」→ 等正文稳定。

        首答已由 _wait_answer_container 确认渲染；长回答默认折叠，
        展开后还会渐进加载。循环：只点开第一个回答容器内的展开
        按钮，轮询正文长度连续两轮不变视为就绪。不做任何滚动。
        返回就绪时的正文长度（0 = 始终未见）。"""
        deadline = time.time() + timeout
        start = time.time()
        last_log = 0.0
        last_len, stable = 0, 0
        while time.time() < deadline:
            _check_cancel()
            if self._safe_evaluate(_EXPAND_FIRST_COLLAPSED_JS):
                stable = 0
            self.page.wait_for_timeout(700)
            cur = self._answer_text_len()
            if cur > 0 and cur == last_len:
                stable += 1
                if stable >= 2:
                    return cur
            else:
                stable = 0
            last_len = cur
            # 进度日志：展开后正文渐进加载可能拖满 15s，无日志易误判卡住
            now = time.time()
            if now - last_log >= 5:
                last_log = now
                log.info("browser_adapter: 首答就绪中… 已等 %.0fs/%ds"
                         "（展开阅读全文，正文稳定检测）", now - start, timeout)
        return last_len

    def get_primary_answer(self, url=None, min_length=100, retries=2):
        """提取问题页首答，容器缺失或正文过短时按预算重载。"""
        return self._question_answers(url, min_length, retries, limit=None)

    def get_visible_answers(self, url=None, max_answers=3, min_length=1, retries=1):
        """同页读前 1 到 5 条可见回答，供回答实证核对，不额外开页。"""
        limit = max(1, min(5, int(max_answers or 3)))
        return self._question_answers(url, max(1, int(min_length or 1)), retries, limit=limit)

    def _question_answers(self, url, min_length, retries, *, limit):
        if url:
            self.open_question(url)
        for attempt in range(retries + 1):
            _check_cancel()
            if attempt:
                self.page.reload(wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)
                self.page.wait_for_timeout(1500)
            if self._wait_answer_container(timeout=15):
                result = self._read_answers(min_length, limit)
                if result:
                    return result
        log.warning("browser_adapter: 重试 %d 次后仍无合格回答，放弃", retries)
        return None

    def _read_answers(self, min_length, limit=None):
        """问题首页和作者独立回答页共用字段与长度门槛。"""
        if limit is None:
            self._settle_answer_page(timeout=15)
            data = self._safe_evaluate(_PRIMARY_ANSWER_JS) or {}
            items = [data]
        else:
            # 多答脚本先读取各自发布时间再展开。预先展开首答会重排 DOM，丢失时间。
            data = self._safe_evaluate(_VISIBLE_ANSWERS_JS, limit) or {}
            items = data.get("answers") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        answers = [_answer_fields(item) for item in items if isinstance(item, dict)
                   and len((item.get("answer") or "").strip()) >= min_length]
        if not answers:
            return None
        return {
            "title": (data.get("title") or "").strip(),
            "topics": data.get("topics") or [],
            **(answers[0] if limit is None else {"answers": answers}),
        }

    def get_author_answer_links(self, author_page_url):
        """作者主页 → 全部答案链接：[{title, href, likes, comments}]

        列表轮询等待：渲染慢时（无头模式/慢网络）一次固定等待常
        读空——V4.2.2 用户反馈无头采集 0 篇（「答案列表未出现」×5
        后列表读尽，切前台同作者立即可采）。轮询直到链接非空。"""
        author_page_url = normalize_author_url(author_page_url)
        self.page.goto(author_page_url, wait_until="domcontentloaded",
                       timeout=_NAV_TIMEOUT)
        deadline = time.time() + 20
        while time.time() < deadline:
            _check_cancel()
            links = self._safe_evaluate(_AUTHOR_LINKS_JS) or []
            if links:
                return links
            time.sleep(1)
        log.warning("browser_adapter: 作者页答案列表 20s 内未出现，继续")
        return []

    def get_author_answer(self, answer_url, author, min_length=100):
        """打开该作者某篇答案的独立回答页，提取回答全文。

        链接形如 /question/{qid}/answer/{aid}；独立回答页 /answer/{aid}
        只渲染该作者的回答——不存在问题页「排名第一」问题，正文也
        立即在 DOM（不触发问题页懒加载）。无法识别 aid 时退回原链接。
        返回 {title, answer, footer}；不合格返回 None。"""
        aid = extract_answer_id(answer_url)
        target = f"https://www.zhihu.com/answer/{aid}" if aid else answer_url
        _check_cancel()
        self.page.goto(target, wait_until="domcontentloaded",
                       timeout=_NAV_TIMEOUT)
        self._prime_answer_container(timeout=15)
        return self._read_answers(min_length)

    def check_answerable(self):
        """DOM 检测当前问题是否可回答（替代 OCR 找「撤销删除」）。

        硬信号1：页面出现「撤销删除」→ 曾删过回答，绝不能回答。
        硬信号2：页面出现「查看我的回答」→ 本账号已发布过回答，
                无写回答入口，不能重复发布。
        软信号：「写回答」按钮存在 → 可回答。
        两者都无 → 默认可回答（与旧 OCR 语义一致，宁采后弃不前置挡）。
        返回 (can_answer, reason)。
        """
        has_undo = self._safe_evaluate(
            "() => document.body && document.body.innerText.includes('撤销删除')")
        if has_undo:
            return False, "检测到「撤销删除」——此问题下曾删除过回答，跳过"
        has_answered = self._safe_evaluate(
            "() => document.body && document.body.innerText.includes('查看我的回答')")
        if has_answered:
            return False, "检测到「查看我的回答」——此问题下已发布过回答，跳过"
        # ★ 关键修复：已有「编辑回答」（而非「写回答」）说明本账号已答过此题。
        #   继续当新题会导致"反复回答同一问题"死循环，必须跳过。
        has_edit = self._button_with_text("编辑回答")
        if has_edit:
            return False, "检测到「编辑回答」——此问题下已答过回答，不能重复发布，跳过"
        has_write = self._safe_evaluate("""(texts) =>
          Array.from(document.querySelectorAll('button'))
            .some(e => texts.includes(e.textContent
                        .replace(/[\\u200b-\\u200d\\ufeff]/g, '').trim()))""",
            list(self._WRITE_BUTTON_TEXTS))
        if has_write:
            return True, "检测到可写入口（写回答/编辑回答），可回答"
        return True, "未检测到禁止信号，默认可回答"
