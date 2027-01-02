# -*- coding: utf-8 -*-
# ============================================================
# applications/zhihu_story/checkin_task.py
# 打卡互动落地：把 core/checkin 的决策变成页面上真实的关注 / 赞同
#
# 两条入口：
#   run_interaction(browser, question_url, ctx)  写草稿顺带做（主路径）
#   run_checkin_job(browser, progress)           晚间兜底巡检（独立任务）
#
# 实测行为（2026-09-27 真机，见 docs/CHECKIN-REPLY-PLAN.md 11.1）：
#   - 关注 / 取关 / 赞同 / 取消赞同 都是一次点击直接生效，没有确认弹窗；
#   - 所以「翻转」就是两次点击：先取消，再重新做一次；
#   - 关注按钮文案：关注 / 已关注 / 互相关注；赞同按钮：赞同 N / 已赞同 N。
#
# 本模块只做「DOM + 决策落地」，不排班、不管配额（那是 automation/）。
# ============================================================

import logging
from contextlib import closing, nullcontext
from functools import partial
import time
from urllib.parse import urlsplit

from core import checkin
from core.task_context import check_cancel
from .browser_utils import INTERACTION_ABORTS, extract_answer_id, report_progress, require_answer_target

from applications.zhihu_story import comment_fallback

log = logging.getLogger(__name__)

KIND_LABEL = {'follow': '关注', 'vote': '赞同'}


_say = partial(report_progress, log, "打卡互动")


def pick_target(items, prefer_index=0):
    '''从回答条目里挑可操作的目标：优先参考回答（第一条），否则第一条带按钮的。

    items 来自 browser.list_interact_targets() 的 items 字段。
    '''
    usable = [it for it in items or [] if it.get('has_follow') or it.get('has_vote')]
    return next((it for it in usable if it.get('index') == prefer_index), usable[0] if usable else None)


def apply_action(browser, kind, index, action, pause=2.0):
    '''在指定回答条目上执行 do / toggle，返回 {ok, detail}。

    toggle = 先取消再重做（取关→关注 / 取消赞同→赞同）——只在当天最后
    一个写草稿、且打卡仍未达成时才会走到这里。
    '''
    if action not in ("do", "toggle") or kind not in KIND_LABEL:
        return {"ok": False, "detail": "未知动作：%s" % action}
    apply = browser.set_follow if kind == "follow" else browser.set_vote
    check_cancel()
    if action == "toggle":
        back = apply(False, index)
        if not back.get("ok"):
            return {"ok": False, "detail": "取消失败：" + (back.get("detail") or ""), "result": back}
        time.sleep(pause)
    result = apply(True, index)
    prefix = "翻转：" if action == "toggle" else ""
    return {"ok": bool(result.get("ok")), "detail": prefix + (result.get("detail") or ""), "result": result}


def _check_readers(browser, ctx, progress, now):
    """读者回复和兜底评论共享当天状态，先看前者是否已经达成任务。"""
    from . import reply_task
    try:
        result = reply_task.run_reply_job(browser, count=ctx.get("reader_count") or 1,
                                          dry_run=bool(ctx.get("comment_dry_run")), now=now,
                                          progress=progress)
    except INTERACTION_ABORTS:
        raise
    except Exception as exc:
        _say(progress, f"自有故事评论检查失败（稍后可重试）：{exc}")
        return checkin.load_state(now=now)
    state = checkin.load_state(now=now)
    detail = "评论仍未达成，尝试已读到的参考故事" if checkin.needs(state, "comment") else "当天已评论"
    _say(progress, "自有故事评论检查：%s；%s" % (result.get("detail") or "检查结束", detail))
    return state


def _update_interactions(browser, target, kinds, is_last, state, now, progress):
    """关注与赞同共用同一目标。成功才记完成，无需操作或失败只记尝试。"""
    index = target.get("index") or 0
    author = target.get("author")
    _say(progress, f"目标：{author or '未知作者'}（第 {index} 条回答）")
    handled, skipped, details = [], [], []
    for kind in kinds:
        label = KIND_LABEL[kind]
        action = checkin.target_action(kind, target, is_last=is_last)
        if action == "skip":
            reason = "状态不可操作" if is_last else "已是目标状态"
            message = f"{label}：跳过（{reason}）"
        else:
            result = apply_action(browser, kind, index, action)
            if result.get("ok"):
                reason = ""
                message = f"{label}：" + ("完成" if action == "do" else "翻转完成")
            else:
                reason = result.get("detail") or "失败"
                message = f"{label}：失败（{result.get('detail') or ''}）"
        if reason:
            checkin.mark_tried(state, kind, author=author, reason=reason)
            skipped.append(kind)
        else:
            checkin.mark_done(state, kind, detail=f"{label} {author or ''}", now=now)
            handled.append(kind)
        details.append(message)
        if action != "skip":
            _say(progress, message)
    # 先落成功动作，后续生成评论时即使被取消，下一次也不会重复操作。
    checkin.save_state(state)
    return handled, skipped, details


def run_interaction(browser, question_url, ctx=None, state=None, now=None,
                    progress=None, ask=None):
    '''写草稿提取成功后调用：按上下文完成打卡互动（关注 / 赞同 / 评论兜底）。

    ctx: {'follow': 'do'|'toggle'|'done'|'skip', 'vote': 同上,
          'comment': 同上, 'is_last': bool,
          'story': {'title','text','url'} 可选 —— 参考故事，供评论兜底用}
    返回 {ok, handled, skipped, detail}。

    自有故事评论成功检查一次后复用当日结果；评论仍未达成就尝试当前
    参考故事。关注/赞同的翻转仍只允许末班。
    '''
    ctx = dict(ctx or {})
    kinds = [k for k in KIND_LABEL if ctx.get(k) in ('do', 'toggle')]
    is_last = bool(ctx.get('is_last'))
    state = state if state is not None else checkin.load_state(now=now)
    story = dict(ctx.get('story') or {})
    if story.get('text') and story.get('url'):
        state['reference_story'] = {
            'title': str(story.get('title') or '')[:120],
            'text': str(story['text'])[:1200], 'url': story['url'],
        }
        checkin.save_state(state)
    if ctx.get("reader_check"):
        state = _check_readers(browser, ctx, progress, now)
    if ctx.get("reader_check") or (kinds and question_url):
        try:
            _open_reference_story(browser, story.get("url") or question_url)
        except INTERACTION_ABORTS:
            raise
        except Exception as exc:
            # 不能把关注、赞同或评论误用在之前停留的回答页。
            _say(progress, f"回到参考故事失败：{exc}")
            return {"ok": False, "handled": [], "skipped": kinds + ["comment"],
                    "detail": "回到参考故事失败，后续读取时再补互动"}
    handled, skipped, details = [], [], []
    target = None
    if kinds:
        labels = "、".join(KIND_LABEL[k] for k in kinds)
        _say(progress, f"本次要完成：{labels}" + ("（当天最后一班，允许翻转）" if is_last else ""))
        target = pick_target((browser.list_interact_targets() or {}).get("items"))
        if target is None:
            details.append("页面上没有可操作的回答条目（没有关注/赞同按钮）")
            _say(progress, details[-1])
        else:
            handled, skipped, details = _update_interactions(
                browser, target, kinds, is_last, state, now, progress)

    # 评论单独判定：关注/赞同已经达标或没有可操作按钮也应检查，最多一次。
    fb = maybe_comment_fallback(browser, ctx=ctx, state=state, now=now, progress=progress, ask=ask)
    if target is None:
        detail = fb.get("detail") or ""
        return {"ok": not kinds and bool(fb.get("ok") or fb.get("skipped")),
                "handled": ["comment"] if fb.get("sent") else [], "skipped": kinds,
                "detail": "；".join(details + [detail]) if kinds else detail or "无需互动"}
    if fb.get('sent'):
        handled.append('comment')
        details.append(fb.get('detail') or '评论兜底已发送')
    elif not fb.get('skipped'):
        skipped.append('comment')
        details.append(fb.get('detail') or '评论兜底未完成')
    return {'ok': bool(handled) or not skipped, 'handled': handled,
            'skipped': skipped, 'detail': '；'.join(details) or '完成'}


# ------------------------------------------------------------
# 打卡评论兜底（每次读取参考故事都可补做）
# ------------------------------------------------------------

def maybe_comment_fallback(browser, ctx=None, state=None, now=None,
                           progress=None, ask=None, dry_run=False):
    """当天尚未打卡时在已读参考故事下评论。只有自行创建的模型会话需要关闭。"""
    compose = _default_ask(browser) if ask is None else ask
    owned = ask is None and callable(getattr(compose, "close", None))
    with closing(compose) if owned else nullcontext():
        return _maybe_comment_fallback_impl(browser, ctx, state, now, progress, compose, dry_run)


def _maybe_comment_fallback_impl(browser, ctx, state, now, progress, ask, dry_run):
    # 只读已保存的当日进度。由评论回复和独立巡检刷新打卡页，避免多次导航。
    ctx = dict(ctx or {})
    if not (ctx.get('is_last') or ctx.get('reader_check')
            or ctx.get('comment') in ('do', 'toggle')):
        return {'ok': True, 'sent': False, 'skipped': True,
                'detail': '本次没有补评论的自动化上下文'}
    state = state if state is not None else checkin.load_state(now=now)
    if checkin.heal_from_ledger(state, now=now):
        checkin.save_state(state)
    if not checkin.needs(state, 'comment'):
        return {'ok': True, 'sent': False, 'skipped': True,
                'detail': '今天的评论打卡已达成'}
    story = dict(ctx.get('story') or {})
    text_src = story.get('text') or ''
    url = story.get('url') or ''
    if not (text_src and url):
        return {'ok': True, 'sent': False, 'skipped': True,
                'detail': '没拿到参考故事正文，跳过评论兜底'}
    def failed(reason, detail):
        checkin.mark_tried(state, "comment", reason=reason, now=now)
        checkin.save_state(state)
        return {"ok": False, "sent": False, "skipped": False, "detail": detail}

    try:
        _open_reference_story(browser, url)
    except INTERACTION_ABORTS:
        raise
    except Exception as exc:                          # noqa: BLE001
        log.warning('评论兜底：回到参考回答页失败：%s', exc)
        detail = '评论兜底：打开参考故事失败，后续读取时重试'
        return failed(detail, detail)
    already = _reply_texts_today(now=now)             # 今天已发过的评论（去重用）
    got = comment_fallback.compose(
        ask, story.get('title') or '', text_src,
        avoid_texts=already, progress=lambda t: _say(progress, t))
    if not got.get('ok'):
        detail = '评论兜底：生成不达标（%s），未发送' % '；'.join(got.get('issues') or [])
        _say(progress, detail)
        return failed(detail, detail)
    comment = got['comment']
    page = getattr(browser, 'page', None)
    log.info('评论兜底：目标 %s；当前页 %s', url, getattr(page, 'url', '未知'))
    _say(progress, '评论兜底：将在参考故事下评论：%s' % comment[:40])
    dry_run = bool(dry_run or ctx.get('comment_dry_run'))
    try:
        check_cancel()
        require_answer_target(browser.page, url)
        r = browser.send_answer_comment(comment, dry_run=dry_run)
    except INTERACTION_ABORTS:
        raise
    except Exception as exc:                          # noqa: BLE001
        log.warning('评论兜底：发送异常：%s', exc)
        r = {'ok': False, 'sent': False, 'detail': str(exc)}
    if r.get('sent') and not dry_run:
        checkin.mark_done(state, 'comment',
                          detail='评论兜底：%s' % comment[:30], now=now)
        checkin.append_reply({
            'key': '', 'author': '', 'comment': '',
            'answer_url': url, 'reply': comment, 'issues': [],
            'dry_run': bool(dry_run), 'sent': True,
            'attempted': True, 'source': 'checkin-fallback',
            'send_detail': r.get('detail') or '',
            'at': checkin.now_str(now),
        })
        checkin.save_state(state)
        return {'ok': True, 'sent': True, 'skipped': False,
                'detail': '评论兜底已发送：%s' % comment[:40]}
    if dry_run and r.get('ok'):
        return {'ok': True, 'sent': False, 'skipped': True,
                'detail': '评论兜底演练完成（未发送，评论打卡仍未达成）'}
    return failed(r.get("detail") or "发送失败",
                  "评论兜底未发出：%s；后续读取故事时继续补做" % (r.get("detail") or "未知原因"))


def _open_reference_story(browser, url):
    '''回答链接原样导航，避免 open_question 把回答 ID 丢掉。'''
    if extract_answer_id(str(url or '')):
        if browser.page.url != url:
            browser.page.goto(url, wait_until='domcontentloaded', timeout=45000)
        browser._settle_answer_page(timeout=15)
    else:
        browser.open_question(url)
    require_answer_target(browser.page, url)


def _default_ask(browser):
    """与评论挑选共用惰性会话。没有发起提问时不创建任何驱动。"""
    from .reply_task import ReplyWriter
    return ReplyWriter()


def _reply_texts_today(now=None):
    '''今天**真的发出去过**的评论文本（供兜底去重，避免又发一条差不多的）。'''
    out = []
    try:
        for r in checkin.replies_today(now=now):
            if r.get('sent') and r.get('reply'):
                out.append(str(r['reply']))
    except Exception as exc:                  # noqa: BLE001 台账读不到不该阻断
        log.debug('读今日评论台账失败（不影响兜底）：%s', exc)
    return out


def _first_recommend_question(browser, max_cards=6):
    '''兜底巡检用：从推荐问题页取一个可写的问题 URL（取不到返回空串）。'''
    try:
        browser.open_recommend_page()
        qs = browser.get_recommend_questions(max_cards=max_cards) or []
        for q in qs:
            if q.get('href'):
                return q['href']
    except INTERACTION_ABORTS:
        raise
    except Exception as exc:
        log.warning('打卡巡检：取推荐问题失败：%s', exc)
    return ''


def read_current_checkin_tasks(browser, state, url='', progress=None):
    '''优先读已知活动，换期时从创作中心核验候选，成功后才更新缓存。'''
    campaign = url or state.get('campaign_url') or ''
    first_detail = ''
    if campaign:
        try:
            info = browser.read_checkin_tasks(campaign) or {}
        except INTERACTION_ABORTS:
            raise
        except Exception as exc:                     # noqa: BLE001
            return {}, '读取打卡页失败：%s' % exc
        if info.get('tasks') and (url or _is_checkin_campaign(info)):
            if not state.get('campaign_url'):
                checkin.set_campaign(state, campaign, info.get('title') or '')
            return info, ''
        first_detail = _checkin_page_detail(info)

    prefix = first_detail + '。' if first_detail else ''
    try:
        found = browser.discover_campaign_url() or {}
    except INTERACTION_ABORTS:
        raise
    except Exception as exc:                         # noqa: BLE001
        step = '刷新当期入口' if campaign else '创作中心当期入口读取'
        return {}, f'{prefix}{step}失败：{exc}'
    if not found.get('ok') or not found.get('url'):
        return {}, prefix + (found.get('detail') or '创作中心没有找到当期打卡入口')

    candidates = [found['url']]
    for item in found.get('candidates') or []:
        href = item.get('href') if isinstance(item, dict) else None
        if isinstance(href, str) and href:
            candidates.append(href)
    seen = {urlsplit(campaign).path.rstrip('/')}
    detail = ''
    for candidate in candidates:
        key = urlsplit(candidate).path.rstrip('/')
        if key in seen:
            continue
        seen.add(key)
        try:
            info = browser.read_checkin_tasks(candidate) or {}
        except INTERACTION_ABORTS:
            raise
        except Exception as exc:                     # noqa: BLE001
            detail = f'读取候选活动失败：{exc}'
            continue
        title = info.get('title') or ''
        if info.get('tasks') and _is_checkin_campaign(info):
            label = title or '创作打卡挑战'
            checkin.set_campaign(state, candidate, label)
            _say(progress, f'已确认当期打卡活动：{label}')
            return info, ''
        detail = _checkin_page_detail(info)
    if not detail:
        return {}, first_detail or '创作中心没有找到当期打卡入口'
    return {}, f'{prefix}新一期仍未解析到任务（已核验 {len(seen) - 1} 个候选入口）：{detail}'


def _is_checkin_campaign(info):
    if '创作打卡挑战' in (info.get('title') or ''):
        return True
    # 活动页也可能使用通用浏览器标题。核对页面标识及三项互动任务。
    heading = (info.get('body_head') or '').splitlines()
    return (any(line.strip() in ('打卡挑战', '创作打卡挑战') for line in heading)
            and {'follow', 'vote', 'comment'} <= (info.get('tasks') or {}).keys())


def _checkin_page_detail(info):
    title = info.get('title') or ''
    if info.get('tasks') and not _is_checkin_campaign(info):
        return f'候选活动「{title[:40] or "未命名"}」未识别为创作打卡挑战'
    return _checkin_empty_detail(info)


def _checkin_empty_detail(info):
    '''把空任务页的可见信号变成可行动的失败说明。'''
    text = ' '.join(str((info or {}).get(k) or '')
                    for k in ('title', 'body_head')).replace('\n', ' ')
    if any(word in text for word in ('登录', '登录后')):
        return '打卡页未登录或登录态已失效'
    if any(word in text for word in ('验证', '安全校验', '访问受限')):
        return '打卡页要求验证或暂时限制访问'
    if '活动未开始' in text or '活动已结束' in text:
        return '缓存的打卡活动已失效（%s）' % text[:40]
    return '打卡页没解析到今日任务'


def merge_task_state(state, info, now):
    """页面读数只升级当天状态，已记账的完成记录不被页面统计延迟覆盖。"""
    checkin.update_tasks(state, info["tasks"], now=now)
    checkin.heal_from_ledger(state, now=now)
    if info.get("title"):
        state["campaign_title"] = info["title"]


def save_checkin_result(state, summary, now, *, failure=""):
    """巡检和回复都按合并后的任务摘要更新当天结果。"""
    checkin.set_result(state, False if failure else summary["ok"], failure or summary["line"], now=now)
    checkin.save_state(state)


def run_checkin_job(browser, url='', progress=None, now=None, is_last=True,
                    question_url='', comment_ctx=None, ask=None):
    '''晚间兜底巡检：刷新打卡状态；仍未达成时自己找个目标补做。

    is_last=True：巡检发生在当天最后一班之后，允许翻转。
    返回 {ok, units, detail, summary}。
    '''
    state = checkin.load_state(now=now)
    campaign = url or state.get('campaign_url') or ''
    _say(progress, '读取打卡页：%s' % (campaign or '创作中心当期入口'))
    info, failure = read_current_checkin_tasks(browser, state, url=url,
                                              progress=progress)
    tasks = info.get('tasks') or {}
    if not tasks:
        return {'ok': False, 'units': 0,
                'detail': failure or '打卡页没解析到今日任务',
                'summary': checkin.summary(state)}
    merge_task_state(state, info, now)
    need = checkin.pending_kinds(state)
    summary = checkin.summary(state)
    _say(progress, summary['line'])
    if not need:
        save_checkin_result(state, summary, now)
        return {'ok': True, 'units': 0, 'detail': summary['line'],
                'summary': summary}
    ctx = dict(comment_ctx or {})
    ctx.update({k: checkin.decide(state, k, is_last=is_last)
                for k in checkin.TRACKED})
    ctx['is_last'] = is_last
    ctx['story'] = state.get('reference_story') or {}
    q = question_url or ctx['story'].get('url')
    if not q and any(k in need for k in KIND_LABEL):
        q = _first_recommend_question(browser)
    if not q:
        detail = '评论仍未达成，尚无已读取的参考故事；后续读取时补做'
        save_checkin_result(state, summary, now, failure=detail)
        return {'ok': False, 'units': 0,
                'incomplete': True,
                'detail': detail,
                'summary': summary}
    r = run_interaction(browser, q, ctx=ctx, state=state, now=now,
                        progress=progress, ask=ask)
    state = checkin.load_state(now=now)
    summary = checkin.summary(state)
    save_checkin_result(state, summary, now)
    return {'ok': summary['ok'], 'units': len(r.get('handled') or []),
            'incomplete': not summary['ok'],
            'detail': (r.get('detail') or '') + '；' + summary['line'],
            'summary': summary}
