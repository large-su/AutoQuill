# -*- coding: utf-8 -*-
# ============================================================
# applications/zhihu_story/reply_task.py
# 评论回复作业：挑最友善的读者评论 → 读回当时的题目与回答 → 网页版大模型写回复
#
# 链路（用户 2026-09-27 口径）：
#   1. 采集评论管理页首屏 20 条；
#   2. 规则预筛：踢掉引流、戾气、纯表情、已回复、没有回答链接的；
#   3. 网页版大模型挑「最友善、最适合友善回应」的一条（只喂编号+正文，不喂用户名）；
#   4. 打开该评论对应的回答页，读回当时的题目 + 我们的回答（节选）；
#   5. 同一会话第二轮写回复 → 本地硬校验 → 不达标带原因重写（≤2 次）；
#   6. 发送（演练模式只生成不发送）→ 落台账 → 删除本次网页会话。
#
# 分层：DOM 在 browser_interact、提示词在 reply_prompts、台账在 core.checkin；
# 本模块只做编排，不直接写 JS、不直接拼提示词。
# ============================================================

import logging
from functools import partial
from collections import Counter
from contextlib import closing
import re
import time

from applications.zhihu_story import reply_prompts as rp
from core import checkin
from core.task_context import check_cancel
from .browser_utils import INTERACTION_ABORTS, report_progress, require_answer_target

log = logging.getLogger(__name__)

# 引流/广告：直接踢掉（用户口径：只挑最友善的，广告不算）
SPAM_PATTERNS = (
    '看我主页', '关注我', '点我', '加微信', '微信', '私信我', '公众号',
    'http', 'www.', 'vx', '威信', '扣扣', 'qq群', '优惠', '代写', '兼职',
    '扩列', '互关', '回关', '引流', '广告',
)

# 戾气/攻击：直接踢掉（用户口径：特别不友好的直接忽略）
HOSTILE_PATTERNS = (
    '垃圾', '弱智', '智障', '脑残', '傻', '滚', '恶心', '狗屎', '屎', '呕',
    '去死', '贱', '下头', '什么玩意', '胡说', '瞎写', '骗', '丢人', '有病',
    '闭嘴', '滚蛋', '烂', '踩', '举报', '取关', '拉黑', '服了', '无语',
    '浪费时间', '辣眼睛', '看着就烦', '什么垃圾', '写得像', '狗屁',
)

# 友善先验（只用于候选排序，最终挑选仍交给大模型）
POSITIVE_HINTS = (
    '好看', '喜欢', '谢谢', '感谢', '写得', '写得好', '支持', '加油', '赞',
    '精彩', '看哭', '收藏', '蹲', '求更', '期待', '厉害', '棒', '爱了', '上头',
    '有感觉', '代入', '细腻', '好看', '太好', '不错', '牛', '催更',
)
QUESTION_HINTS = ('?', '？', '吗', '呢', '怎么', '为什么', '求', '能不能', '有没有')

MAX_CANDIDATES = 10          # 交给大模型挑选的候选上限（太多会稀释判断）


_say = partial(report_progress, log, "评论回复")


def _is_emoji_only(text):
    '''纯表情/纯标点/纯符号：没有可回应的信息。

    知乎评论里的表情是方括号形式（如 [蹲][哇]），先整体剥掉再判断；
    只剩标点/空白同样算没内容。
    '''
    t = re.sub(r'\[[^\]]{1,8}\]', '', text or '')
    t = re.sub(r'[\[\]\s，。！？、,.!?~～…\-—·:：;；"\'「」“”()（）]', '', t)
    return len(t) == 0


def friendliness_score(text):
    '''友善先验分（只影响候选排序，不决定最终选谁）。'''
    t = rp.clean_comment_text(text)
    if not t:
        return 0
    score = 0
    for h in POSITIVE_HINTS:
        if h in t:
            score += 2
            break
    for h in QUESTION_HINTS:
        if h in t:
            score += 1
            break
    if 6 <= len(t) <= 60:
        score += 1
    if len(t) > 120:
        score -= 1                  # 长篇大论多半是争论
    return score


def prefilter(cards, replied_keys=(), max_candidates=MAX_CANDIDATES):
    '''规则预筛：返回 {candidates, dropped}。纯函数，可单测。

    candidates 按友善先验排序后截断到 max_candidates；dropped 带原因，
    用于通知里解释「今天为什么没回」或者「过滤掉了什么」。
    '''
    replied = set(replied_keys or ())
    candidates, dropped = [], []
    for card in cards or []:
        card = card or {}
        text = rp.clean_comment_text(card.get("text"))
        key = card.get("key")
        if not text or len(text) < 2 or _is_emoji_only(text):
            reason = "no-content"
        elif key and key in replied:
            reason = "replied"
        elif not card.get("answer_url"):
            reason = "no-answer-url"
        else:
            low = text.lower()
            spam = next((p for p in SPAM_PATTERNS if p in low), "")
            hostile = next((p for p in HOSTILE_PATTERNS if p in text), "")
            if not spam and not hostile:
                candidates.append(dict(card, score=friendliness_score(text)))
                continue
            reason = "spam:" + spam if spam else "hostile:" + hostile
        dropped.append({"reason": reason, "author": card.get("author") or "", "text": text[:40]})
    candidates.sort(key=lambda x: (-int(x.get('score') or 0),
                                   int(x.get('index') or 0)))
    return {'candidates': candidates[:max_candidates], 'dropped': dropped}


def parse_pick(raw, count):
    '''解析大模型回的编号；0/越界/没有数字 → 0（表示没挑出来）。'''
    m = re.search(r'\d+', str(raw or ''))
    if not m:
        return 0
    n = int(m.group())
    return n if 1 <= n <= int(count or 0) else 0


def pick_from_candidates(candidates, raw):
    """按提示词中的编号取回原卡片，不能用相同正文反查读者或回答。"""
    cards = [card for card, _ in rp.comment_choices(candidates)]
    choice = parse_pick(raw, len(cards))
    return cards[choice - 1] if choice else None


def ask_llm(prompt, driver=None, reuse_session=True):
    '''按当前冻结路由提问：Web 网页版 或 API 通道（统一返回 str）。'''
    from core.llm_route import current_route
    if current_route() == 'api':
        from llm_client import call_llm_non_streaming
        result = call_llm_non_streaming(prompt, max_tokens=800)
        # call_llm_non_streaming 返回 (content, elapsed, error) 三元组；兼容单测直接返回 str
        if isinstance(result, tuple):
            content, _elapsed, error = (result + (None, None, None))[:3]
            if error or not isinstance(content, str):
                log.warning('评论 API 请求未返回有效文本：%s', error or '空内容')
                return ''
            return content.strip()
        return str(result or '').strip()
    if driver is None:
        from web_drivers import get_driver
        driver = get_driver()
    return driver.generate(prompt, reuse_session=reuse_session)


def read_original(browser, answer_url, wait=6, timeout=45000):
    '''打开回答页，读回「当时的题目 + 我们的回答」。'''
    browser.page.goto(answer_url, wait_until='domcontentloaded', timeout=timeout)
    time.sleep(wait)
    require_answer_target(browser.page, answer_url)
    data = browser.get_primary_answer(min_length=1) or {}
    return {'title': data.get('title') or '', 'answer': data.get('answer') or ''}


def compose_reply(driver, comment, question, answer, author='', progress=None,
                  max_retry=2, empty_retry=1, reuse_session=False):
    '''写回复 + 本地硬校验 + 带原因重写。返回 {ok, reply, issues}。

    ★ 2026-09-28 真机补：网页版驱动偶发「读回空内容」（日志里
    「判定完成（15s，1 字符）」= 只读到思考态/占位符），此时回复必然是空，
    带原因重写也没用（模型没收到反馈、会话里还挂着那次空应答）——直接**另起
    一轮提问**重试，避免白白浪费掉这次回复机会。
    '''
    prompt = rp.build_reply_prompt(comment, question, answer)
    reply, issues = '', []
    first = not reuse_session
    # 总预算 = 重写次数 + 空内容重试次数（空内容也占一次预算，不会无限重试）
    budget = max(1, int(max_retry) + 1) + max(0, int(empty_retry))
    for attempt in range(budget):
        raw = ask_llm(prompt, driver=driver, reuse_session=not first)
        first = False
        reply = rp.strip_wrapping(raw)
        if not reply and attempt + 1 < budget:
            # 驱动没读到内容：不算「这版不达标」，换一轮新提问重来
            # （绝不复用那次空会话，否则会把空上下文一起带进去）
            _say(progress, '第 %d 次没读回内容（网页版驱动偶发），重新提问'
                 % (attempt + 1))
            first = True
            continue
        issues = rp.check_reply(reply, comment, author=author)
        if not issues:
            return {'ok': True, 'reply': reply, 'issues': []}
        _say(progress, '第 %d 版不达标（%s），带原因重写'
             % (attempt + 1, '；'.join(issues)))
        prompt = rp.rewrite_feedback(issues)
    return {'ok': False, 'reply': reply, 'issues': issues}


class ReplyWriter:
    """一次检查共用一页。需要网页时才创建，结束时关闭本任务的页面并保留历史。"""

    def __init__(self):
        self.driver = None

    def __call__(self, prompt, reuse_session=True):
        from core.llm_route import current_route
        if current_route() != "api" and self.driver is None:
            from web_drivers import create_driver
            self.driver = create_driver()
        return ask_llm(prompt, driver=self.driver, reuse_session=reuse_session)

    def close(self):
        if self.driver is not None:
            driver, self.driver = self.driver, None
            try:
                driver.close_session()
            except Exception:
                log.debug("回复作业清理会话失败", exc_info=True)


def _compose_record(browser, picked, driver, dry_run, progress):
    comment = rp.clean_comment_text(picked.get("text"))
    author = picked.get("author") or ""
    _say(progress, f"选中：{comment[:24]}（{author or '匿名'}）")
    try:
        qa = read_original(browser, picked["answer_url"])
    except INTERACTION_ABORTS:
        raise
    except Exception as exc:
        log.warning("读回答原文失败：%s", exc)
        qa = {}
    composed = compose_reply(driver, comment, qa.get("title") or "", qa.get("answer") or "",
                             author=author, progress=progress, reuse_session=True)
    record = {
        "key": picked.get("key") or "", "author": author, "comment": comment,
        "answer_url": picked.get("answer_url") or "", "question": (qa.get("title") or "")[:120],
        "reply": composed.get("reply") or "", "issues": composed.get("issues") or [],
        "dry_run": bool(dry_run), "sent": False,
    }
    return record, bool(composed.get("ok"))


def _send_reply(browser, record, progress):
    """只有管理页明确未发送时才进入回答页，切换后再核对是否已经回复过。"""
    comment, reply, answer = record["comment"], record["reply"], record["answer_url"]
    check_cancel()
    try:
        sent = browser.send_reply_from_manage(comment, reply, answer_url=answer)
        if sent.get("sent") or sent.get("uncertain") or "已点发送" in (sent.get("detail") or ""):
            return sent
        _say(progress, "管理页回复未成（%s），改用回答页路径" % (sent.get("detail") or ""))
        if answer and browser.page.url != answer:
            browser.page.goto(answer, wait_until="domcontentloaded", timeout=45000)
        require_answer_target(browser.page, answer)
        browser.read_answer_comments()
        texts = [r["reply"] for r in checkin.load_replies() if r.get("reply")]
        if browser.comment_replied(comment, our_texts=texts):
            return {"skipped": "already-replied", "detail": "这条评论下已有我们的回复，跳过"}
        check_cancel()
        require_answer_target(browser.page, answer)
        return browser.send_reply(comment, reply)
    except INTERACTION_ABORTS:
        raise
    except Exception as exc:
        # 远端动作异常不代表点击未发生，不能切换入口立刻再点一次。
        log.warning("发送回复异常，停止继续提交：%s", exc)
        return {"ok": False, "sent": False, "detail": str(exc)}


def _handle_reply(browser, record, valid, progress, now):
    """每条候选只落一条回执，演练、失败和已尝试的标记供后续去重。"""
    comment = record["comment"][:16]
    if not valid:
        checkin.append_reply(dict(record, failed=True), now=now)
        return "failed", "生成不合格（%s），今天不回这条" % "；".join(record["issues"] or ["未知"])
    if record["dry_run"]:
        checkin.append_reply(record, now=now)
        _say(progress, "演练完成（未发送）：%s" % record["reply"])
        return "done", f"演练：{comment} → {record['reply']}"

    check_cancel()
    record["attempted"] = True
    try:
        sent = _send_reply(browser, record, progress)
    except INTERACTION_ABORTS:
        checkin.append_reply(dict(record, send_detail="操作中止，发送结果待核对"), now=now)
        raise
    if sent.get("skipped"):
        checkin.append_reply(dict(record, skipped=sent["skipped"]), now=now)
        return "skipped", sent["detail"]
    record.update(sent=bool(sent.get("sent")), send_detail=sent.get("detail") or "")
    checkin.append_reply(record, now=now)
    if not record["sent"]:
        return "failed", "发送失败：" + record["send_detail"]
    if not sent.get("ok"):
        _say(progress, "已发送但未确认到落地，按完成处理（不重发）：" + comment)
        return "done", "已发送（未确认）：" + record["send_detail"]
    return "done", f"已回复：{comment} → {record['reply']}"


def _reply_batch(browser, candidates, count, state, *, dry_run, progress, now):
    """按剩余候选重新编号。已试过的评论不进入下一轮，即使没有发送。"""
    pool = candidates
    done, failed, details = [], [], []
    pick_failed = False
    outcome = "not_sent"
    with closing(ReplyWriter()) as writer:
        for _ in range(max(1, int(count or 1))):
            check_cancel()
            if not pool:
                details.append("候选已用完")
                break
            try:
                raw = writer(rp.build_pick_prompt(pool), reuse_session=False)
                picked = pick_from_candidates(pool, raw)
            except INTERACTION_ABORTS:
                raise
            except Exception as exc:
                details.append(f"挑选评论失败：{exc}")
                pick_failed = True
                break
            if picked is None:
                pick_failed = str(raw or "").strip() != "0"
                if not pick_failed:
                    outcome = "no_candidate"
                details.append("大模型选择结果无效，未完成自有评论检查（稍后可重试）" if pick_failed
                               else "大模型判定这批没有适合友善回应的评论")
                _say(progress, details[-1])
                break
            record, valid = _compose_record(browser, picked, writer.driver, dry_run, progress)
            status, message = _handle_reply(browser, record, valid, progress, now)
            details.append(message)
            pool = [card for card in pool if (card.get("key") or "") != record["key"]]
            if status != "skipped":
                (done if status == "done" else failed).append(record)

        if not dry_run and any(r.get("sent") for r in done):
            outcome = "sent"
            checkin.mark_done(state, 'comment', detail="回复读者评论 %d 条（%s）"
                              % (len(done), done[0].get("author") or "读者"), now=now)
        _refresh_checkin_after_reply(browser, state, progress, now=now)

    detail = details[-1] if details else "没有可回复的评论"
    if done:
        detail = ("演练" if dry_run else "回复") + f" {len(done)} 条：" + "；".join(details[-3:])
    result = {
        "ok": (not failed or bool(done)) and not pick_failed,
        "checked": not pick_failed, "units": len(done), "detail": detail,
        "replies": [r["reply"] for r in done], "records": done + failed,
    }
    return result, outcome, details


def run_reply_job(browser, count=1, dry_run=True, progress=None, now=None, manage_limit=20):
    """检查一次自有评论。成功检查按日期和演练模式复用，选择失败允许以后重试。"""
    state = checkin.load_state(now=now)
    cached = state.get("reader_comments") or {}
    if ((cached.get("checked_at") or "").startswith(checkin.today_key(now))
            and bool(cached.get("dry_run")) == bool(dry_run) and isinstance(cached.get("result"), dict)):
        result = dict(cached["result"])
        result.setdefault("checked", True)
        result["detail"] = "今日已检查自有故事评论：" + (result.get("detail") or "")
        return result

    try:
        got = browser.collect_manage_comments(limit=manage_limit)
        if not isinstance(got, dict):
            raise RuntimeError("评论管理页返回格式异常")
        cards = got.get("comments") or []
    except INTERACTION_ABORTS:
        raise
    except Exception as exc:
        log.warning("采集评论失败：%s", exc)
        cards, valid, detail = [], False, f"评论管理页读取失败：{exc}"
    else:
        _say(progress, f"评论管理页读到 {len(cards)} 条评论")
        valid = bool(cards) or got.get("ok") is True
        detail = "自有故事暂无评论" if valid else "评论管理页没读到评论（可能未登录/改版）"

    candidates, dropped = [], []
    reasons = Counter()
    if cards:
        replied = checkin.replied_keys()
        if dry_run:
            replied |= checkin.dryrun_keys()
        filtered = prefilter(cards, replied_keys=replied)
        candidates, dropped = filtered["candidates"], filtered["dropped"]
        reasons.update(d["reason"].partition(":")[0] for d in dropped)
        _say(progress, "预筛后剩 %d 条候选（过滤掉 %d 条：%s）"
             % (len(candidates), len(dropped), "、".join(sorted(reasons)) or "无"))
        detail = f"没有可回复的新评论（{len(cards)} 条里已回复/引流/戾气/无内容全被过滤）"

    if candidates:
        result, outcome, details = _reply_batch(
            browser, candidates, count, state, dry_run=dry_run, progress=progress, now=now)
    else:
        result = {"ok": valid, "checked": valid, "detail": detail, "units": 0, "replies": []}
        outcome, details = "no_candidate", [detail]
    result["dropped"] = dropped
    # 读取或选择失败只记一次运行，不能把临时故障缓存成“今天没有合适的评论”。
    if result["checked"]:
        state["reader_comments"] = {
            "checked_at": checkin.now_str(now), "outcome": outcome,
            "dry_run": bool(dry_run), "result": dict(result),
        }
        checkin.save_state(state)
    _record_run(len(cards), len(candidates), reasons, len(result.get("records", [])),
                result["units"], dry_run, details=details, now=now)
    return result


def _record_run(collected, candidates, drop_counts, picked, units, dry_run,
                details=(), now=None):
    """把本次运行的概览写进 reply_runs.jsonl（UI 展示「今天抓了什么」）。"""
    try:
        checkin.append_reply_run({
            'collected': int(collected),
            'candidates': int(candidates),
            'dropped': dict(drop_counts or {}),
            'picked': int(picked),
            'units': int(units),
            'dry_run': bool(dry_run),
            'detail': '；'.join(list(details or [])[-3:])[:300],
            'at': checkin.now_str(now),
        })
    except Exception as exc:                     # noqa: BLE001
        log.debug('回复运行统计写入失败（不影响回复）：%s', exc)


def _refresh_checkin_after_reply(browser, state, progress=None, now=None):
    '''回复完顺手读一次打卡页：把「发布 1 条评论」的达成情况记进当日快照。

    返回最新摘要（读不到返回 None）。★ 页面读到什么**不会覆盖本地已记账的达成**
    （core.checkin.update_tasks 只升不降）——打卡页有自己的统计延迟。
    '''
    try:
        # 和晚间巡检共用换期恢复：旧页空任务时只确认一次创作中心的新一期，
        # 新页可解析后才更新缓存 URL，避免回复路径留下过期活动链接。
        from .checkin_task import merge_task_state, read_current_checkin_tasks, save_checkin_result
        info, failure = read_current_checkin_tasks(browser, state, progress=progress)
        if info.get('tasks'):
            merge_task_state(state, info, now)
            summary = checkin.summary(state)
            save_checkin_result(state, summary, now)
            _say(progress, summary['line'])
            return summary
        if failure:
            log.debug('刷新打卡状态未完成：%s', failure)
    except INTERACTION_ABORTS:
        raise
    except Exception as exc:
        log.debug('刷新打卡状态失败（不影响回复）：%s', exc)
    return None
