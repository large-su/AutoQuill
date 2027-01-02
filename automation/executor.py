# -*- coding: utf-8 -*-
"""作业执行：把作业交给现有能力，并把结果归一成台账字段。

刻意的分层：本模块**不直接操作 DOM**，只调用既有能力：
  - full_chain → workflows.runner.TaskRunner（经典/纯净完整链路，rounds=1 = 一篇）；
  - publish_drafts（M2）→ applications/zhihu_story 的草稿发布能力；
  - checkin / reply_comment → 已有打卡巡检、评论回复能力；
  - feedback_refresh → 已发布内容看板刷新和逐作品反馈观测。
  - prepare_relay → 人工接力选题和提示词封装。
  登记表里没有的类型返回「未知任务类型」，不假装成功。

异常语义（调度器据此决策，不混为一谈）：
  BrowserBusy   浏览器被手动任务占用 → 排队稍后再来，**不算失败**；
  NeedHuman     登录失效 / 通道未配置 / 验证码 → 暂停全部自动化并通知用户。
"""

import datetime
from contextlib import contextmanager
import logging
import time

from automation.model import STATUS_DONE, STATUS_FAILED, STATUS_SKIPPED, job_result

log = logging.getLogger(__name__)


class NeedHuman(RuntimeError):
    """需要人工介入（登录失效 / 未配置通道 / 验证码）。"""


class BrowserBusy(RuntimeError):
    """浏览器被其它任务占用（手动操作优先）。"""


def _browser_busy():
    from workflows.browser_tasks import browser_busy
    return browser_busy()


def _require_browser():
    """所有非接力作业先检查界面占用及跨进程租约，忙碌只顺延，不累计故障。"""
    from web_drivers.browser_pool import profile_in_use
    busy = _browser_busy()
    if busy:
        raise BrowserBusy("浏览器被占用：" + "、".join(busy))
    if profile_in_use():
        raise BrowserBusy("浏览器正被登录引导或其它实例占用，稍后顺延")


def _login_required(task, detail):
    try:
        from core import route_metrics
        route_metrics.record_login_required(provider="Zhihu", event=f"auto:{task}")
    except Exception:
        log.debug("登录提示统计未保存", exc_info=True)
    raise NeedHuman(detail)


def _report(progress, payload):
    if progress:
        try:
            progress(payload)
        except Exception:
            log.debug("自动化进度回调失败", exc_info=True)


def _messages(progress):
    return lambda text: _report(progress, {"message": text})


@contextmanager
def _interaction(task, note):
    """打卡和回复同用本线程的知乎与模型会话。路由退出后先清理网页驱动，再关浏览器。"""
    from applications.zhihu_story.browser_adapter import LOGIN_EXPIRED_MSG, ZhihuLoginRequired
    from core.llm_route import route_scope
    from web_drivers import release_owned_browser
    from web_drivers.browser_pool import ProfileBusy, WebInteractionError, get_browser

    _require_browser()
    browser = active_route = None
    try:
        with route_scope(event=f"auto:{task}") as active_route:
            browser = get_browser()
            if not browser.is_logged_in():
                _login_required(task, LOGIN_EXPIRED_MSG)
            _sync_progress(browser, note=note)
            yield browser
    except ZhihuLoginRequired as exc:
        _login_required(task, str(exc))
    except ProfileBusy as exc:
        raise BrowserBusy(str(exc)) from exc
    except WebInteractionError as exc:
        raise NeedHuman(str(exc)) from exc
    finally:
        release_owned_browser(web=active_route == "web", browser=browser is not None)


def _sync_progress(browser=None, *, note="", force=False, shared=False):
    """搭车校核线上进度（计数器必须来自线上，不能只信本地台账）。

    ★ 只在**浏览器已经开着**的时候调——校核本身不额外拉起浏览器，
      因此对任务时长的影响只有两次只读请求（实测 <2 秒）。
    页面读取和落盘由 workflows.creator.site_progress 统一编排，解析规则在 core.progress。
    ★ 读不到、解析失败、落盘失败一律只记日志：校核绝不能拖垮任务本身。

    shared=True：取共享浏览器单例（**不创建**）。
      Playwright 的 sync API 有线程粘性：在调度线程里 get_browser() 创建出来的
      单例，被另一个线程使用时会抛「Sync API inside the asyncio loop」，
      整个作业直接崩（2026-09-29 事故）。所以这里宁可「这次不校核」，
      也绝不在错误的线程里把浏览器唤醒。
    """
    try:
        if browser is None:
            if not shared:
                return None
            from web_drivers.browser_pool import get_shared_browser
            browser = get_shared_browser()
            if browser is None:
                log.debug("进度校核跳过：共享浏览器尚未启动（不在本线程创建）")
                return None
        from automation import store as _store
        from workflows.creator import site_progress
        day = _store.now_str()[:10]
        ledger_units = _store.done_counts(day).get("publish_drafts", 0)
        return site_progress.refresh(browser, ledger_units=ledger_units,
                                     note=note, force=force)
    except Exception as exc:                # noqa: BLE001
        log.warning("进度校核跳过（不影响任务）：%s", exc)
        return None


def _full_chain(job, should_stop=None, progress=None):
    """全链路撰写一篇：复用 TaskRunner 的经典/纯净完整链路（rounds=1）。"""
    from workflows.runner import _RunSpec, runner
    _require_browser()
    params = job.get("params") or {}
    mode = params.get("mode") if params.get("mode") in ("single", "clean") else "single"
    rounds = max(1, int(params.get("rounds") or 1))
    stock_limit = int(params.get("stock_limit") or 0) if params.get("independent") else 0
    # ★ 这里**刻意不做**进度校核（2026-09-29 事故复盘）：
    #   full_chain 的浏览器是 TaskRunner 在**另一个线程**里创建的，而本函数跑在
    #   调度线程；在这里调 get_browser() 会在调度线程把共享浏览器单例唤醒，
    #   之后 Playwright 的 sync API 跨线程使用就直接抛
    #   「It looks like you are using Playwright Sync API inside the asyncio loop」，
    #   把 publish_drafts 连同 full_chain 一起打挂。
    #   进度校核只在「本线程自己创建浏览器」的作业里搭车（发布/打卡/回复），
    #   这些点已经足够覆盖（发布前 + 发布失败后各一次）。
    # 打卡互动上下文：写草稿时顺带关注/赞同（打卡任务没启用 → 空上下文，
    # 工作流那侧零行为变化）。翻转兜底只在当天最后一班（is_last_of_day）。
    checkin_ctx = _checkin_context(job)
    try:
        run = runner.start(
            _RunSpec(mode=mode, rounds=rounds, stock_limit=stock_limit),
            checkin_context=checkin_ctx,
            event="auto:full_chain",
        )
    except Exception as exc:  # HTTP 409 表示有任务先占用了运行器
        raise BrowserBusy("启动失败（可能已有任务在运行）：%s" % exc) from exc
    while True:
        st = runner.status(run=run)
        state = st.get("state")
        _report(progress, st)
        if (state in ("done", "error", "stopped", "timeout", "idle")
                and not st.get("worker_alive")):
            break
        if should_stop and should_stop():
            runner.stop(run=run)
            log.info("自动化：收到停止请求，已请求中断当前撰写任务")
        time.sleep(2)
    if st.get("guide_needed"):
        raise NeedHuman(st.get("message") or "请处理工作台提示后重试")
    ok = state == "done"
    story = st.get("story") or {}
    message = st.get("message") or ("完成" if ok else "失败")
    if checkin_ctx:
        # 把「顺带完成的打卡互动」写进作业说明，时间轴/通知里一眼能看到
        try:
            from core import checkin as _ck
            line = (_ck.summary(_ck.load_state()) or {}).get("line") or ""
            if line:
                message = "%s；%s" % (message, line)
        except Exception:          # noqa: BLE001
            pass
    context = st.get("context") if isinstance(st.get("context"), dict) else {}
    if context.get("skipped"):
        return job_result(STATUS_SKIPPED, context["skipped"], stock_full=bool(context.get("stock_full")))
    qid = ""
    url = context.get("url") or ""
    if url:
        try:
            from core.topic_ledger import canonical_qid
            qid = canonical_qid(url) or ""
        except Exception:          # noqa: BLE001
            qid = ""
    status = STATUS_DONE if ok else STATUS_SKIPPED if state == "stopped" else STATUS_FAILED
    result = job_result(status, message, units=int(ok),
                        artifacts=[story["md_path"]] if story.get("md_path") else [])
    if st.get("no_retry"):
        result["no_retry"] = True
    if qid:
        result["qid"] = qid
    return result


def _publication_tracking(browser, job):
    """记录可能发出的请求。只写题号与正文指纹，不保存账号凭证或正文。"""
    if job.get("dry_run") or not job.get("key") or not job.get("started_at"):
        return {}
    from automation import store
    from workflows.creator.zhihu_analytics import _request
    identity = _request(browser, "me")
    account = str(identity.get("id") or "") if isinstance(identity, dict) else ""

    def submitted(qid, fingerprint):
        store.append_ledger({
            "day": job["started_at"][:10], "key": job["key"], "type": "publish_drafts",
            "status": "running", "started_at": job["started_at"], "planned_at": job.get("planned_at"),
            "message": f"问题 {qid} 准备提交发布，请以最终回执为准",
            "publication_pending": {"account": account, "qid": qid, "fingerprint": fingerprint},
        })
    return {"pending": store.pending_publications(account), "submitted": submitted}


def _publish_drafts(job, should_stop=None, progress=None):
    """发布草稿箱里最旧的一篇（不可逆：草稿变公开回答）。

    复用 applications/zhihu_story/browser_write.publish_draft（真机探针确认的 DOM：
    草稿列表 → 编辑页 → 「发布回答」→ 确认弹窗 → 校验）。
    失败不自动重试（不可逆动作），交给调度器的熔断与人工介入；
    登录失效统一转成 NeedHuman，避免把「未登录」误判成发布失败而反复重试。

    ★ 2026-09-23 两处修（自动化发布「一直跑不通」的直接原因）：
      · 登录预检原本写在这句 page_needs_login(b.page)——此刻 page 还是
        about:blank（b.start() 只拉起上下文，没有任何导航），判断恒为假。
        于是登录失效时照样去开草稿箱页、拿到 0 张卡，被归成「草稿箱里
        没有可发布的草稿 = 跳过」：不失败、不熔断、不通知，无人值守时
        静默空转。识别下沉到 publish_draft（草稿箱页真被 302 到 /signin
        才判），这里只按 reason 归一成 NeedHuman；
      · 独占 profile 必须持 _browser_lock（与共享浏览器、登录引导、网页版
        登录检查串行）——原先裸起实例，撞上网页版登录检查就是一次莫名的
        启动失败（Chromium 单例锁禁止同目录并发）。
    """
    from applications.zhihu_story.browser_adapter import (
        LOGIN_EXPIRED_MSG, ZhihuBrowser, ZhihuLoginRequired,
    )
    from applications.zhihu_story.browser_write import UnconfirmedPublication
    from web_drivers.browser_pool import ProfileBusy, _browser_lock
    _require_browser()
    with _browser_lock:
        b = ZhihuBrowser(headless=True)
        try:
            b.start()
            _sync_progress(b, note="发布前校核")
            params = job.get("params") or {}
            qid = str(params.get("qid") or "")
            from config import story as story_config
            order = (params.get("order")
                     or getattr(story_config, "PUBLISH_DRAFT_ORDER",
                                "newest_first")
                     or "newest_first").strip()

            options = _publication_tracking(b, job)
            if params.get("independent"):
                from core import evolution
                options["eligible"] = evolution.pending_writing_drafts()
                qid, order = "", "oldest_first"
            r = b.publish_draft(qid=qid, progress=_messages(progress),
                                dry_run=bool(job.get("dry_run")), order=order, **options)
            if r.get("reason") == "edited" and not job.get("dry_run"):
                edited = str(r.get("qid") or "")
                if edited in options.get("eligible", {}):
                    evolution.mark_changed_draft(edited, options["eligible"][edited])
            if not r.get("ok") and r.get("reason") != "empty":
                # 发布没成功：**当场再校核一次**。这篇草稿如果已经不在草稿箱里，
                # 说明其实发出去了（今天的真实事故）——下一次排班就会用线上数字，
                # 不会再把已发布的算成没发、重复排班。
                _sync_progress(b, note="发布失败后核对", force=True)
        except UnconfirmedPublication as exc:
            return job_result(STATUS_FAILED, str(exc), no_retry=True)
        except ProfileBusy as exc:
            # 租约被抢（登录引导/并发实例）：不算失败，顺延重排
            raise BrowserBusy(str(exc))
        except ZhihuLoginRequired as exc:
            _login_required("publish_drafts", str(exc))
        finally:
            try:
                b.close()
            except Exception:          # noqa: BLE001
                pass
        if r.get("reason") == "need_login":
            _login_required("publish_drafts", r.get("detail") or LOGIN_EXPIRED_MSG)
        ok = bool(r.get("ok"))
        if ok and not job.get("dry_run"):
            try:
                from core import evolution
                evolution.record_publication(r)
            except Exception:
                log.warning("演进记录：公开发布回执保存失败（不影响发布结果）", exc_info=True)
        # 演练到达按钮才算完成演练，仍不消耗发布配额。空库存与手改稿不触发失败重试。
        if not ok and r.get("reason") == "dry_run":
            status = STATUS_SKIPPED if r.get("rehearsed") else STATUS_FAILED
            return job_result(status, r.get("detail") or "演练完成（未发布）")
        if not ok and r.get("reason") in ("empty", "edited", "pending_review"):
            details = {}
            if r.get("reason") == "empty" and params.get("independent") and not job.get("dry_run"):
                details["empty_drafts"] = options["eligible"]
            return job_result(STATUS_SKIPPED, r.get("detail") or "草稿箱里没有待发布的草稿", **details)
        message = "已发布《%s》" % r.get("title") if ok else r.get("detail") or "发布未确认"
        if r.get("pending_review_qids"):
            message += "；另有未确认的发布，请在知乎核对问题 " + "、".join(r["pending_review_qids"])
        details = {}
        if not ok:
            if r.get("no_retry") or r.get("certain") is not True:
                details["no_retry"] = True
            else:
                details["publication_rejected"] = True
        return job_result(STATUS_DONE if ok else STATUS_FAILED, message, units=int(ok),
                          artifacts=[r["url"]] if r.get("url") else [], **details)


def _checkin_context(job):
    """当天这一班写草稿要不要顺带做打卡互动与自有评论检查。

    打卡任务没启用时返回 {} → 工作流那侧完全不走互动逻辑。
    返回 {follow: do|toggle|done|skip, vote: 同, comment: 同, is_last: bool}。
    评论先检查自有故事；仍未达成时，读到参考故事就尝试补做。
    """
    try:
        from automation.store import load_plan
        from automation.model import TASK_TYPES
        tasks = load_plan().get("tasks") or {}
        cfg = tasks.get("checkin") or {}
        if not (cfg.get("enabled") and TASK_TYPES["checkin"]["implemented"]):
            return {}
        from core import checkin as _ck
        state = _ck.load_state()
        is_last = bool((job.get("params") or {}).get("is_last_of_day"))
        reply_cfg = tasks.get("reply_comment") or {}
        reader_check = bool(reply_cfg.get("enabled")
                            and int(reply_cfg.get("daily_cap") or 0) > 0)
        return {
            "is_last": is_last,
            "follow": _ck.decide(state, "follow", is_last=is_last),
            "vote": _ck.decide(state, "vote", is_last=is_last),
            "comment": _ck.decide(state, "comment", is_last=is_last),
            "reader_check": reader_check,
            "reader_count": max(1, int(reply_cfg.get("daily_cap") or 1)),
            "comment_dry_run": bool(reader_check and
                                    (reply_cfg.get("params") or {}).get("dry_run", True)),
        }
    except Exception as exc:       # noqa: BLE001
        log.debug("打卡上下文构建失败（不影响撰写）：%s", exc)
        return {}


def _checkin(job, should_stop=None, progress=None):
    """打卡巡检（晚间兜底）：读当期打卡页，没达成时自己找目标补做。

    「写草稿顺带互动」是主路径，这一班是保险：当天草稿全失败 / 最后一班
    被跳过时，还有一次机会把关注、赞同补上（含取关再关注的翻转兜底）。
    另外它每次都会刷新当日打卡快照，界面据此显示今天打卡成没成。
    """
    from applications.zhihu_story import checkin_task
    with _interaction("checkin", "打卡顺带校核") as browser:
        result = checkin_task.run_checkin_job(
            browser, progress=_messages(progress), comment_ctx=_checkin_context(job))
    # 欠项要补做，但有效巡检不累计技术失败。无需补做是成功的零产出作业。
    ok = bool(result.get("ok"))
    return job_result(STATUS_DONE if ok else STATUS_FAILED,
                      result.get("detail") or ("完成" if ok else "未完成"),
                      units=max(0, int(result.get("units") or 0)),
                      retry_without_failure=bool(result.get("incomplete")))


def _reply_comment(job, should_stop=None, progress=None):
    """每天集中检查自有故事评论，默认演练时只生成、不发送。"""
    from applications.zhihu_story import reply_task
    params = job.get("params") or {}
    count = max(1, int(params.get("count") or 1))
    dry_run = bool(params.get("dry_run", True))
    with _interaction("reply_comment", "回复评论前校核") as browser:
        result = reply_task.run_reply_job(
            browser, count=count, dry_run=dry_run, progress=_messages(progress)) or {}
    ok = bool(result.get("ok"))
    checked = bool(result.get("checked"))
    message = result.get("detail") or ("完成" if ok else "未完成")
    if checked and not dry_run and not result.get("units"):
        message = "自有故事评论检查完成，未发送评论：%s；后续读取故事时补做" % message
    return job_result(STATUS_DONE if ok or checked else STATUS_FAILED, message,
                      units=max(0, int(result.get("units") or 0)))


def _feedback_refresh(job, should_stop=None, progress=None):
    """刷新已发布内容的反馈快照（只读、可重复，供晚间自动化调用）。

    刷新实现负责复用看板抓取器并写入逐作品观测；这里仅负责自动化层的
    资源仲裁、停止语义和结果归一化。这样调度器不会把「没有新数据」误记
    成成功，也不会因为取消而启动一次新的浏览器任务。
    """
    _require_browser()

    def _stopped():
        try:
            return bool(should_stop and should_stop())
        except Exception:  # noqa: BLE001
            return False

    if _stopped():
        return job_result(STATUS_SKIPPED, "反馈刷新已取消")

    def _say(text="", pct=None):
        if not progress:
            return
        if isinstance(text, dict):
            pct = text.get("pct", pct)
            text = text.get("text") or text.get("message") or ""
        _report(progress, {"progress": {"text": str(text), "pct": pct}})

    from workflows.creator.published import refresh_feedback
    params = job.get("params") or {}
    result = refresh_feedback(
        progress=_say,
        stop_flag=_stopped,
        source="automation",
        refresh_key=job.get("key") or params.get("refresh_key") or "job-key",
    ) or {}
    if result.get("status") == "stopped" or (_stopped() and result.get("status") != "done"):
        return job_result(STATUS_SKIPPED, result.get("message") or "反馈刷新已取消")
    if result.get("status") == "busy":
        raise BrowserBusy(result.get("message") or "浏览器正忙")
    if result.get("need_login"):
        _login_required("feedback_refresh", result.get("message") or "反馈看板需要重新登录")

    count = int(result.get("count") or 0)
    if result.get("status") != "done" or not result.get("ok") or count <= 0:
        return job_result(STATUS_FAILED, result.get("message") or "反馈刷新失败")

    observed_at = result.get("observed_at") or "未知时间"
    source_file = result.get("source_file")
    node_id = result.get("node_id")
    artifacts = []
    if source_file:
        artifacts.append("snapshot:" + str(source_file))
    if observed_at:
        artifacts.append("observed_at:" + str(observed_at))
    if node_id:
        artifacts.append("node_id:" + str(node_id))
    message = result.get("message") or (
        "反馈刷新完成：%d 条，观测时间 %s" % (count, observed_at))
    return job_result(STATUS_DONE, message, units=1, artifacts=artifacts)


def _prepare_relay(job, should_stop=None, progress=None):
    """定时准备人工接力卡。只做选题和提示词封装，不发送模型请求。"""

    params = job.get("params") or {}
    # ``count=0`` is an intentional no-op, not a missing value that should
    # fall back to the materialized job units.
    requested_raw = params["count"] if "count" in params else job.get("units", 0)
    requested = min(3, max(0, int(requested_raw or 0)))
    if requested <= 0:
        return job_result(STATUS_SKIPPED, "人工接力备料配额为 0")

    from workflows import prompt_relay
    from web_drivers.browser_pool import ProfileBusy, WorkflowCancelled
    from workflows.browser_tasks import (
        _RELAY_PREPARE, release_browser_task, try_acquire_browser_task,
    )

    def report(payload):
        _RELAY_PREPARE.update(progress=payload["message"], count=payload["count"])
        if progress:
            progress(payload)

    acquired, note = try_acquire_browser_task(
        _RELAY_PREPARE, initial_updates={"progress": "定时准备人工接力素材…",
                                        "count": 0, "target": requested, "task_id": ""})
    if not acquired:
        raise BrowserBusy(note or "浏览器正被其它任务占用")

    status, message, count, need_login = "error", "", 0, False
    try:
        # 先获得席位再读取，避免漏算刚刚在手动任务中创建的卡片。
        today = datetime.date.today().isoformat()
        pending = sum(row.get("status") in prompt_relay.PENDING_STATES
                      and str(row.get("created_at") or "").startswith(today)
                      for row in prompt_relay.list_relay_tasks())
        needed = requested - pending
        if needed <= 0:
            status = "done"
            message = "今日已有 %d 张待写人工接力卡，未重复准备" % pending
            return job_result(STATUS_DONE, message)

        _RELAY_PREPARE.update(target=needed)
        result = prompt_relay.prepare_relay_tasks(
            count=needed, prepared_by="automation", should_stop=should_stop, progress=report)
        ids = [row["id"] for row in result["created"]]
        count = len(ids)
        status = "done" if count else "error"
        message = "已准备 %d 张人工接力卡" % count
        if result.get("error"):
            message += "，" + result["error"]
        return job_result(STATUS_DONE if count else STATUS_FAILED, message, units=count, artifacts=ids)
    except WorkflowCancelled:
        status, message = "done", "自动化已停止，当前作业已取消"
        return job_result(STATUS_SKIPPED, message)
    except ProfileBusy as exc:
        message = str(exc)
        raise BrowserBusy(message) from exc
    except Exception as exc:
        message = str(exc)
        if prompt_relay.is_zhihu_login_error(exc):
            need_login = True
            raise NeedHuman(message) from exc
        raise
    finally:
        release_browser_task(_RELAY_PREPARE, status=status, updates={
            "progress": message, "count": count, "need_login": need_login,
            "error": message if status == "error" else ""})


_HANDLERS = {
    "full_chain": _full_chain,
    "publish_drafts": _publish_drafts,
    "checkin": _checkin,
    "reply_comment": _reply_comment,
    "feedback_refresh": _feedback_refresh,
    "prepare_relay": _prepare_relay,
}


def execute(job, should_stop=None, progress=None):
    """执行一个作业。异常按语义抛出，由调度器统一记账。"""
    from web_drivers.browser_pool import (
        WorkflowCancelled, _check_cancel, cancellation_scope,
    )

    # 顶层 dry_run 仅用于发布演练。评论的预览开关由任务参数控制。
    # 老作业若误带演练标记，绝不交给缺少预览能力的执行器。
    if job.get("dry_run") and job.get("type") != "publish_drafts":
        return job_result(STATUS_SKIPPED, "该任务类型不支持演练，未执行")
    handler = _HANDLERS.get(job.get("type"))
    if handler is None:
        return job_result(STATUS_SKIPPED, "未知任务类型：%s" % job.get("type"))
    # 停止只属于当前作业。显式 None 也隔离旧的全局钩子，不能让上次
    # TaskRunner 的超时/停止污染后续发布、打卡、回复或反馈采集。
    with cancellation_scope(should_stop):
        try:
            _check_cancel()
            return handler(job, should_stop=should_stop, progress=progress)
        except WorkflowCancelled:
            if not (should_stop and should_stop()):
                raise
            return job_result(STATUS_SKIPPED, "自动化已停止，当前作业已取消")
