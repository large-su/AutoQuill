"""知乎草稿读写、编辑器操作和发布回执核对。"""

from functools import partial
import json
import logging
import re
import os
import time
from urllib.parse import urlparse

log = logging.getLogger(__name__)

from core.paths import data as _data_path
from core.evolution import content_fingerprint
from core.story_text import StoryContentError, ensure_story_content
from core.task_context import WorkflowCancelled, check_cancel, session_cleanup

from .browser_utils import (
    _NAV_TIMEOUT, LOGIN_EXPIRED_MSG, ZhihuLoginRequired, report_progress,
    build_draft_marker,
    clean_story_markdown,
    page_needs_login,
    story_markdown_to_html,
    story_html_to_text,
)


def _publish_verdict(*, clicked_ok, click_reason, url="", draft_pending=None,
                     receipt_ok=None, receipt_detail="", errors=()):
    """把「发布到底成没成」的判定收成一个**纯函数**（可单测，不碰页面）。

    ★ 2026-09-28 线上事故（界面报失败、账号里却真有新回答）就是判定散落在
    各处、且「点击失败」被当成了「发布失败」造成的。现在所有事实都摆在这里，
    结论只有三种，且**成功优先于失败**：

      ok=True  → 发布确实出去了（哪怕点击那一步报错）
      ok=False + certain=True  → 确实没发出去（可以安全重试/补发）
      ok=False + certain=False → 没确认到，但**也没证据说它没发出去**（不许重发）

    事实来源与可信度（高→低）：
      1. URL 已是 /answer/<aid>：铁证，成功；
      2. 服务端草稿已不在草稿箱（draft_pending is False）：铁证，成功；
      3. 发布接口回执 code=0：服务端已受理，成功；
      4. 回执 code!=0：服务端明确拒绝，失败且确定；
      5. 点击失败 + 草稿仍在：失败但**不确定**（可能请求在路上）；
      6. 什么都没有：不确定。
    """
    if re.search(r"/answer/(\d+)", url or ""):
        return {"ok": True, "certain": True, "detail": "页面已跳到回答页"}
    if draft_pending is False:
        return {"ok": True, "certain": True,
                "detail": "草稿已不在草稿箱（核对后确认：本次发布其实已成功）"}
    if receipt_ok is True:
        return {"ok": True, "certain": True,
                "detail": "发布请求已被服务端受理（code=0，草稿尚未刷新）"}
    if receipt_ok is False:
        why = receipt_detail or "服务端拒绝了发布"
        return {"ok": False, "certain": True, "detail": "服务端拒绝发布：%s" % why}
    if clicked_ok:
        # 点击成功但迟迟没有结果：不确定（可能在审核/接口滞后）
        return {"ok": False, "certain": False,
                "detail": "已点发布，但没确认到结果"}
    # 点击失败：只有「草稿确实还在」才能说「确定没发出去」
    if draft_pending is True:
        return {"ok": False, "certain": True,
                "detail": "点击「发布回答」失败：%s（草稿仍在草稿箱）"
                          % (click_reason or "未知原因")}
    return {"ok": False, "certain": False,
            "detail": "点击「发布回答」没能确认：%s" % (click_reason or "未知原因")}


class DraftConflict(RuntimeError):
    """检查后服务器草稿发生改变，停止编辑。"""


def guarded_draft_text(html):
    """空段落可以写入。只有插图、视频等非文本内容的人工稿也必须保护。"""
    if not isinstance(html, str):
        raise RuntimeError("无法确认知乎服务端草稿内容，已停止写入")
    text = story_html_to_text(html)
    if not text and re.search(r"<(?:img|video|audio|iframe|figure|object|embed|table|svg|hr)\b", html, re.I):
        raise DraftConflict("草稿包含非文本内容，已停止写入")
    return text


class UnconfirmedPublication(RuntimeError):
    """可能已发出发布请求，但确认过程被中断。禁止按普通故障自动补发。"""


def _on_zhihu(url, path):
    parsed = urlparse(url or "")
    host = parsed.hostname or ""
    return (parsed.scheme in ("https", "http") and
            (host == "zhihu.com" or host.endswith(".zhihu.com"))
            and re.fullmatch(path, parsed.path.rstrip("/")) is not None)


def _draft_targets(cards, qid, order, eligible):
    """配对只认指定问题。独立排班按合格库存的保存顺序，旧排班按草稿箱顺序。"""
    by_id = {str(c["qid"]): c for c in cards if isinstance(c, dict) and c.get("qid")}
    if qid:
        keys = [str(qid)] if eligible is None or str(qid) in eligible else []
    elif eligible is not None:
        keys = eligible
    else:
        keys = by_id if order == "newest_first" else reversed(by_id)
    return (by_id[key] for key in keys if key in by_id)


class _DraftPublication:
    """一次发布只对应一个目标和一份正文证据。除送礼物被明确拒绝外，不重复点击。"""

    def __init__(self, browser, target, progress, submitted):
        self.browser = browser
        self.page = browser.page
        self.qid = str(target["qid"])
        self.title = target.get("title", "")
        self.link = target.get("href", "")
        self.say = partial(report_progress, log, "发布草稿", progress)
        self.submitted = submitted
        self.digest = None
        self.watch = None

    def result(self, ok, detail, *, url=None, **extra):
        out = {"ok": ok, "qid": self.qid, "title": self.title, "detail": detail,
               "url": (self.page.url or "") if url is None else url, **extra}
        if ok and self.digest:
            out["draft_content_fingerprint"] = self.digest
        if not ok and extra.get("certain") is False:
            out["no_retry"] = True
        return out

    def _on_target(self, url):
        return self.qid.isdecimal() and _on_zhihu(url, rf"/question/{self.qid}")

    def run(self, eligible, dry_run, label, count, verify_timeout):
        if not self._on_target(self.link):
            return self.result(False, "草稿链接与目标题号不符，未发布", reason="target_mismatch", certain=True)
        self.say(f"准备发布{label}的一篇：《{self.title or self.qid}》")
        self.page.goto(self.link, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)
        time.sleep(6)
        if page_needs_login(self.page):
            return self.result(False, LOGIN_EXPIRED_MSG, reason="need_login", certain=True)
        # 首帧草稿接口空读不代表发布成功。演练从始至终不读正文、不点击、不作发布核销。
        if not dry_run:
            done, url, detail = self.browser._publish_already_done(trust_draft=False)
            if done and self._answer_url(url):
                return self.result(True, detail, url=url)
        for _ in range(10):
            check_cancel()
            if self.browser._safe_evaluate("() => !!document.querySelector('.public-DraftEditor-content')"):
                break
            time.sleep(1.5)
        else:
            return self.result(False, "编辑器未就绪，未点击发布", certain=True,
                               reason="dry_run" if dry_run else "content_unavailable")
        if dry_run:
            button = self.browser._safe_evaluate(self.browser._PUBLISH_BTN_JS, False)
            detail = (f"演练通过：草稿箱 {count} 篇，将发{label}的一篇《{self.title or self.qid}》，未点击发布"
                      if button else "演练未通过：编辑器里没找到「发布回答」按钮")
            self.say(detail)
            return self.result(False, detail, reason="dry_run", rehearsed=bool(button))

        blocked = self._check_content(eligible)
        if blocked:
            return blocked
        self.watch = self.browser._arm_publish_watch()
        try:
            return self._submit_and_verify(verify_timeout)
        finally:
            self.browser._disarm_publish_watch(self.watch)

    def _check_content(self, eligible):
        try:
            html = self.browser._read_draft_strict(self.qid)
            plain = story_html_to_text(html)
            if not plain:
                return self.result(False, "未能读取完整草稿正文，已停止发布；请检查草稿后重试",
                                   reason="content_unavailable", certain=True)
            digest = content_fingerprint(html)
            if eligible is not None and (not digest or eligible.get(self.qid) != digest):
                return self.result(False, "草稿正文与创作时不同，已留给你处理，本次不公开",
                                   reason="edited", certain=True)
            ensure_story_content(plain)
            self.digest = digest
            check_cancel()
        except StoryContentError as exc:
            return self.result(False, str(exc), reason="content_rejected", certain=True)
        except WorkflowCancelled:
            raise
        except ZhihuLoginRequired:
            return self.result(False, LOGIN_EXPIRED_MSG, reason="need_login", certain=True)
        except Exception as exc:
            log.warning("发布前全文检查不可用：%s", exc)
            return self.result(False, "发布前无法核验完整草稿正文，已停止发布；请检查后重试",
                               reason="content_unavailable", certain=True)
        return None

    def _answer_url(self, url):
        return _on_zhihu(url, rf"(?:/question/{self.qid})?/answer/\d+")

    def _record_intent(self):
        """只在确认目标且即将操作时登记。写入失败时不能发出站外请求。"""
        check_cancel()
        if not self._on_target(self.page.url):
            raise UnconfirmedPublication("编辑页已变化，未点击发布")
        if not self.submitted:
            return
        try:
            self.submitted(self.qid, self.digest)
        except OSError as exc:
            raise UnconfirmedPublication("无法保存本地发布记录，未点击发布，请检查可用磁盘空间") from exc
        self.submitted = None

    def _click(self):
        from core.compat import declares_option
        click = self.browser._click_publish_native
        if declares_option(click, "before_click"):
            return click(before_click=self._record_intent)
        self._record_intent()
        return click()

    def _submit_and_verify(self, timeout):
        if not self._on_target(self.page.url):
            return self.result(False, "编辑页与待发布问题不一致，已停止发布",
                               reason="target_mismatch", certain=True)
        check_cancel()
        try:
            clicked = self._click()
            if not clicked.get("ok"):
                return self._verify_click_error(clicked)
            self._confirm_dialog()
            return self._verify(timeout)
        except (WorkflowCancelled, UnconfirmedPublication):
            raise
        except Exception as exc:
            raise UnconfirmedPublication(f"发布结果待核对，已停止补发：{exc}") from exc

    def _verify_click_error(self, clicked):
        # 点击可能已生效，按钮随即变灰导致 Playwright 报超时。先看回执和草稿再做结论。
        b = self.browser
        done, url, detail = b._recheck_after_click_gap(self.watch, qid=self.qid)
        if done:
            return self.result(True, detail, url=url)
        return self._verdict(bool(clicked.get("uncertain")), clicked.get("reason"))

    def _confirm_dialog(self):
        self.say("已点「发布回答」，等待确认…")
        time.sleep(2)
        for _ in range(5):
            check_cancel()
            if self._answer_url(self.page.url) or self.browser._publish_receipt(self.watch)["ok"] is not None:
                break  # 已有回执，不能误点后来出现的无关弹窗。
            hit = self.browser._safe_evaluate(self.browser._PUBLISH_CONFIRM_JS)
            if hit:
                self.say(f"已确认发布弹窗（{hit}）")
                break
            time.sleep(1.5)
        state = self.browser._safe_evaluate(self.browser._DRAFT_STATE_JS)
        log.info("点发布后状态 url=%s bar=%s err=%s", self.page.url,
                 state.get("draft_bar") if isinstance(state, dict) else None,
                 self.browser._safe_evaluate(self.browser._PUBLISH_ERROR_JS) or [])

    def _retry_without_gift(self, detail):
        b = self.browser
        self.say(f"服务端拒绝（{detail}），关掉「送礼物设置」后重试一次…")
        if b._open_publish_settings() or b._gift_settings_reachable():
            b._turn_gift_off()
        time.sleep(1.5)
        # 从第一次提交到重试之间，用户可以在别的设备修改草稿。仍须认同一份正文。
        blocked = self._check_content({self.qid: self.digest})
        if blocked:
            return blocked
        if not self._on_target(self.page.url):
            return self.result(False, "设置页偏离目标题号，取消重试", certain=True)
        b._reset_publish_watch(self.watch)
        check_cancel()
        clicked = self._click()
        if not clicked.get("ok"):
            return self._verify_click_error(clicked)
        time.sleep(2)
        return None

    def _verify(self, timeout):
        b = self.browser
        start = time.monotonic()
        duration = max(30, int(timeout))
        empty_hits = 0
        gift_retried = False
        last_log = -15
        # 每两秒读取一次，独立限制尝试次数与耗时，避免失效的时钟或等待造成忙循环。
        for _ in range((duration + 1) // 2):
            elapsed = time.monotonic() - start
            if elapsed >= duration:
                break
            check_cancel()
            if self._answer_url(self.page.url):
                self.say(f"发布成功：{self.page.url}")
                return self.result(True, "页面已跳到回答页")
            receipt = b._publish_receipt(self.watch)
            if receipt["ok"] is False:
                detail = receipt.get("detail") or "服务端拒绝了发布"
                if receipt.get("certain") is False:
                    return self._verdict(True, "")
                if not gift_retried and "送礼物" in detail:
                    gift_retried = True
                    blocked = self._retry_without_gift(detail)
                    if blocked:
                        return blocked
                    empty_hits = 0
                    continue
                b._dump_page_state("publish-rejected")
                return self.result(False, "服务端拒绝发布：" + detail, certain=True)
            try:
                remaining = b._read_draft_strict(self.qid)
            except WorkflowCancelled:
                raise
            except Exception as exc:
                log.debug("发布确认轮询读取草稿失败（按未知处理）：%s", exc)
                remaining = None
            empty_hits = empty_hits + 1 if remaining == "" else 0
            if empty_hits >= 2:
                self.say("发布成功（服务端草稿已清空）")
                return self.result(True, "服务端草稿已清空（已发布）")
            if receipt["ok"] is True and remaining != "":
                self.say("服务端已受理发布（code=0），但页面/草稿未及时刷新")
                return self.result(True, "发布请求已被服务端受理（草稿尚未刷新，可在创作中心核对）")
            if elapsed - last_log >= 15:
                last_log = elapsed
                self.say(f"等待发布确认… 已等 {elapsed:.0f}s/{timeout}s")
            time.sleep(2)
        return self._verdict(True, "", timeout=timeout)

    def _verdict(self, clicked, reason, *, timeout=None):
        b = self.browser
        url = self.page.url or ""
        receipt = b._publish_receipt(self.watch)
        hints = []
        if timeout is not None:
            errors = b._safe_evaluate(b._PUBLISH_ERROR_JS)
            errors = list(map(str, errors)) if isinstance(errors, (list, tuple)) else []
            if receipt["ok"] is None and not errors:
                hints.append(f"{timeout}s 内没有收到发布接口回执")
            if errors:
                hints.append("页面提示：" + " / ".join(errors[:2]))
            shot = b._dump_page_state("publish-timeout")
            if shot:
                hints.append("现场截图：" + shot)
        # 网关 5xx 无法证明上游没有接收发布。无论原生点击返回或抛错，都不能当作明确拒绝。
        uncertain = receipt.get("certain") is False
        if uncertain:
            hints.append(receipt.get("detail") or "服务端回执异常")
        pending = b._draft_still_pending(self.qid)
        verdict = _publish_verdict(clicked_ok=clicked or uncertain, click_reason=reason,
                                   url=url if self._answer_url(url) else "", draft_pending=pending,
                                   receipt_ok=None if uncertain else receipt["ok"],
                                   receipt_detail=receipt.get("detail"))
        if not verdict["ok"] and not verdict["certain"]:
            if pending is None:
                recovered, detail = b._reconcile_failure({"qid": self.qid})
                if recovered:
                    return self.result(True, detail, url=url)
            hints.append("请在创作中心核对，本次不自动重发")
        detail = "；".join([verdict["detail"], *hints])
        self.say(detail)
        return self.result(verdict["ok"], detail, url=url, certain=verdict["certain"])


class WriteActionsMixin:

    def get_draft_content(self, question_id=None, *, raise_on_error=False):
        """拉取服务端草稿正文（content 字段在响应顶层）。

        前端「草稿已保存」toast 在程序化上传后可能不出现、导入面板
        ModalLoading 也可能卡住（知乎前端缺陷），服务端草稿是否落盘
        以本 API 为准——发布成功判定都走这里。

        仅显式白名单接受「确认为空草稿」的响应：HTTP 204、HTTP 404 的
        知乎 JSON 错误包、HTTP 200 的精确空对象 `{}`、或带合法 `content: null`
        的响应；其它未知结构（如 `{"code":403}` / `{"success":false}` / HTML
        404 页 / 206 部分响应）在 `raise_on_error=True` 时一律中止写入。"""
        qid = question_id or self._extract_question_id()
        result = self._safe_evaluate(
            r"""(qid) => fetch('/api/v4/questions/' + qid + '/draft',
                            {credentials: 'include', cache: 'no-store'})
                .then(async r => {
                  if (r.status === 204) return {ok: true, status: 204, content: ''};
                  if (r.status === 401) return {ok: false, status: 401, content: null};
                  if (r.status === 404) {
                    const raw404 = await r.text();
                    let d404;
                    try { d404 = JSON.parse(raw404); } catch (_) {
                      return {ok: false, status: 404, error: 'HTTP 404 非 JSON 响应', content: null};
                    }
                    if (d404 && typeof d404 === 'object' && !Array.isArray(d404)) {
                      if (Object.keys(d404).length === 0) return {ok: true, status: 404, content: ''};
                      const err = d404.error;
                      if (err && typeof err === 'object' && !Array.isArray(err)) {
                        const code = Number(err.code);
                        const name = String(err.name || '');
                        const msg = String(err.message || '');
                        const isDraftMissing = code === 4041 ||
                          /DraftNotFound/i.test(name) ||
                          /草稿.*不存在|不存在.*草稿|draft.*not\s*found/i.test(msg);
                        const isBlocked = code === 401 || code === 403 ||
                          /route|endpoint|forbidden|denied|question|user/i.test(msg) ||
                          /Question|User/i.test(name);
                        if (isDraftMissing && !isBlocked) return {ok: true, status: 404, content: ''};
                      }
                    }
                    return {ok: false, status: 404, error: 'HTTP 404 响应非草稿不存在', content: null};
                  }
                  if (r.status !== 200) return {ok: false, status: r.status, content: null};
                  const raw = await r.text();
                  if (!raw || !raw.trim()) return {ok: false, status: 200, content: null};
                  let d;
                  try { d = JSON.parse(raw); } catch (_) { return {ok: false, status: 200, content: null}; }
                  if (!d || typeof d !== 'object' || Array.isArray(d)) {
                    return {ok: false, status: 200, content: null};
                  }
                  if (d.error) {
                    const msg = typeof d.error === 'object' ? (d.error.message || d.error.code || '') : String(d.error);
                    return {ok: false, status: 200, error: String(msg || 'error'), content: null};
                  }
                  const failedEnvelope = d.success === false || ('code' in d && d.code !== 0 && d.code !== null);
                  if (failedEnvelope) {
                    return {ok: false, status: 200, error: String(d.message || d.code || 'failed_envelope'), content: null};
                  }
                  if (typeof d.content === 'string') return {ok: true, status: 200, content: d.content};
                  if (Object.keys(d).length === 0) return {ok: true, status: 200, content: ''};
                  if (Object.prototype.hasOwnProperty.call(d, 'content') && d.content === null) {
                    return {ok: true, status: 200, content: ''};
                  }
                  return {ok: false, status: 200, error: '服务端返回未知草稿结构', content: null};
                })
                .catch(() => ({ok: false, status: 0, content: null}))""",
            qid) if qid else None
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            if result.get("ok") is True and isinstance(result.get("content"), str):
                return result["content"]
            if raise_on_error:
                status = result.get("status")
                if status == 401:
                    raise ZhihuLoginRequired(
                        "知乎登录态已失效（草稿接口返回 401），请重新登录知乎后再试")
                detail = result.get("error") or (f"HTTP {status}" if status else "网络或响应异常")
                raise RuntimeError(f"无法确认知乎服务端草稿内容（{detail}），已停止写入，请稍后重试")
            return ""
        if raise_on_error:
            raise RuntimeError("无法确认知乎服务端草稿内容，已停止写入，请稍后重试")
        return ""

    def _read_draft_strict(self, question_id=None):
        """严格读取草稿内容；兼容测试桩中未声明 raise_on_error 参数的覆写。"""
        if (type(self).get_draft_content is WriteActionsMixin.get_draft_content
                and "get_draft_content" not in self.__dict__):
            return self.get_draft_content(question_id, raise_on_error=True)
        return self.get_draft_content(question_id)

    def wait_draft_content(self, marker, timeout=30, *, expected_fingerprint=None):
        """轮询草稿 API 直到服务端草稿包含 marker 片段（或全指纹一致）。

        marker 由 build_draft_marker 生成（剥空白与零宽字符）。服务端草稿是 HTML
        （段落 \n\n 渲染为 <br><br>），先解码实体并剥标签+空白，否则
        跨段或含 `&quot;/&nbsp;` 的 marker 无法匹配。提供 expected_fingerprint
        时直接对原始 HTML 做单次解析指纹校验，杜绝二次 HTML 解析吞字。"""
        deadline = time.time() + timeout
        start = time.time()
        last_log = 0.0
        while time.time() < deadline:
            check_cancel()
            html = self.get_draft_content()
            plain = story_html_to_text(html) if html else ""
            if not plain and html:
                plain = re.sub(r"<[^>]+>", "", html)
            if marker in re.sub(r"[\s\u200b-\u200d\ufeff]+", "", plain):
                if not expected_fingerprint or content_fingerprint(html) == expected_fingerprint:
                    return True
            # 进度日志：草稿确认最长等 60s，全程无日志会让用户干等
            now = time.time()
            if now - last_log >= 10:
                last_log = now
                log.info("browser_adapter: 等待服务端草稿确认… 已等 %.0fs/%ds"
                         "（草稿 API 轮询）", now - start, timeout)
            self.page.wait_for_timeout(2000)
        return False

    def _find_write_button(self, timeout=12):
        """查找并点击「写回答/编辑回答」按钮（DOM 直点）。带轮询重试：
        长耗时阶段（如生成故事）后页面 reload 可能较慢，单次
        evaluate 容易落在未就绪状态。

        ★ 关键：该问题下已有草稿时，知乎显示「编辑回答」而非
        「写回答」——两者都是打开编辑器的入口，必须都接受。"""
        deadline = time.time() + timeout
        start = time.time()
        last_log = 0.0
        while time.time() < deadline:
            check_cancel()
            clicked = self._safe_evaluate("""(texts) => {
              const clean = s => s.replace(/[\\u200b-\\u200d\\ufeff]/g, '').trim();
              const btn = Array.from(document.querySelectorAll('button'))
                .find(e => texts.includes(clean(e.textContent || '')));
              if (!btn) return false;
              btn.click();
              return true;
            }""", list(self._WRITE_BUTTON_TEXTS))
            if clicked:
                return True
            # 进度日志：生成长耗时后页面可能渲染慢，等待窗口可达 20s
            now = time.time()
            if now - last_log >= 5:
                last_log = now
                log.info("browser_adapter: 定位「写回答/编辑回答」按钮…"
                         " 已等 %.0fs/%ds", now - start, timeout)
            self.page.wait_for_timeout(1000)
        return False

    def _arm_publish_watch(self):
        """挂一个只认「发布接口回执」的监听器。

        ★ 为什么必须听回执：/api/v4/content/publish 用 **HTTP 200 + body.code**
        表达业务失败（例如 code=403「当前问题不支持开启送礼物」），只看状态码
        会把「被服务端拒绝」当成「已提交」而干等超时（2026-09-28 真机）。
        """
        events = []
        state = {"_events": events}

        def _on_resp(resp):
            try:
                if (not _on_zhihu(resp.url, r"/api/v4/content/publish") or
                        getattr(getattr(resp, "request", None), "method", "POST") != "POST"):
                    return
                ev = {"status": resp.status, "body": ""}
                try:
                    ev["body"] = resp.text() or ""
                except Exception:               # noqa: BLE001 响应体读不到不算致命
                    pass
                events.append(ev)
            except Exception:                   # noqa: BLE001 监听器绝不能抛
                pass

        try:
            self.page.on("response", _on_resp)
            state["page"] = self.page
            state["_on_resp"] = _on_resp
        except Exception as exc:                # noqa: BLE001
            log.debug("browser_adapter: 发布回执监听挂载失败：%s", exc)
        return state

    def _disarm_publish_watch(self, watch):
        """摘掉回执监听（不摘会在长驻进程里越积越多）。"""
        try:
            if watch and watch.get("page") is not None:
                watch["page"].remove_listener("response", watch.get("_on_resp"))
        except Exception:                       # noqa: BLE001
            pass

    def _publish_receipt(self, watch):
        """只看本次点击后的回执。HTTP 200 本身、空体和无法解析的结构都不能确认成功。"""
        events = (watch or {}).get("_events") or []
        if len(events) <= int((watch or {}).get("since") or 0):
            return {"ok": None, "detail": ""}
        event = events[-1]
        status = event.get("status")
        try:
            data = json.loads(event.get("body") or "{}")
        except (TypeError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        message = str(data.get("toast_message") or data.get("message") or "").strip()
        if isinstance(status, int) and status >= 400:
            return {"ok": False, "detail": message or f"服务端 HTTP {status}", "certain": status < 500}
        code = data.get("code")
        if data.get("error") or data.get("success") is False or code not in (0, "0", None):
            return {"ok": False, "detail": message or f"服务端返回 code={code}"}
        if (not isinstance(code, bool) and code in (0, "0")) or data.get("success") is True:
            return {"ok": True, "detail": message}
        return {"ok": None, "detail": message}

    def _publish_already_done(self, trust_draft=True, qid=None):
        """发布是不是其实已经完成了。

        ★ 2026-09-28 线上事故（界面报失败、账号里却真有新回答）：
          真实鼠标点击发起了发布，但按钮在点中之后立刻**重新渲染/变灰**，
          Playwright 的 actionability 检查于是超时抛错，代码把它当成「没点中」
          报了 no-button——而服务端那边已经发布成功了。
          所以**任何「点失败」的结论都必须先过这一关**。

        trust_draft：是否把「服务端草稿已清空」当作发布完成的证据。
          · 点过发布之后 → True：草稿清空就是发出去了的铁证（历史成功路径都靠它）；
          · 还没点过之前 → False：草稿接口首帧未加载/抖动也会读回空，
            那时把它当成功会**把没发的当成发了**——这个方向更危险。
        返回 (bool, url, detail)。
        """
        try:
            url = self.page.url or ""
        except Exception:                       # noqa: BLE001
            url = ""
        question = str(qid) if qid is not None else r"\d+"
        if _on_zhihu(url, rf"(?:/question/{question})?/answer/\d+"):
            return True, url, "页面已跳到回答页"
        if trust_draft:
            try:
                if not self._read_draft_strict(qid):
                    return True, url, "服务端草稿已清空（已发布）"
            except WorkflowCancelled:
                raise
            except Exception as exc:
                log.debug("browser_adapter: 发布后状态确认失败：%s", exc)
        return False, url, ""

    def _recheck_after_click_gap(self, watch, gap=16, qid=None):
        """等一小会儿再看：点击引发的发布是不是已经在路上/已完成。

        用途：真实点击「报错」时先别急着判失败——请求可能已经发出去了。
        命中以下任一即算成功：页面跳到 /answer/、服务端草稿已清空、
        发布接口回了 code=0。
        """
        def _done_check():
            if (qid is not None
                    and type(self)._publish_already_done is WriteActionsMixin._publish_already_done
                    and "_publish_already_done" not in self.__dict__):
                return self._publish_already_done(qid=qid)
            return self._publish_already_done()

        duration = max(3, int(gap))
        deadline = time.monotonic() + duration
        for _ in range((duration + 1) // 2):
            if time.monotonic() >= deadline:
                break
            check_cancel()
            done, url, why = _done_check()
            if done:
                return True, url, why
            rc = self._publish_receipt(watch)
            if rc.get("ok") is True:
                return True, url, "服务端已受理发布（code=0）"
            if rc.get("ok") is False:
                return False, url, rc.get("detail") or "服务端拒绝了发布"
            time.sleep(2)
        done, url, why = _done_check()
        return done, url, why

    def _reset_publish_watch(self, watch):
        """把回执窗口推到「现在」：之后只看新回执（重试点击前调一次）。"""
        try:
            if watch is not None:
                watch["since"] = len(watch.get("_events") or [])
        except Exception:                       # noqa: BLE001
            pass

    def _click_publish_native(self, timeout=20, *, before_click=None):
        """优先使用原生点击。提交之前完成持久化，提交后超时绝不再点。"""
        deadline = time.time() + max(3, int(timeout))
        last = "no-button"
        while time.time() < deadline:
            attempted = False
            try:
                check_cancel()
                loc = self.page.get_by_role("button", name=re.compile(r"^\s*发布回答\s*$"))
                count = loc.count()
                if count > 1:
                    return {"ok": False, "reason": "页面存在多个发布按钮，未点击"}
                if count:
                    if not loc.first.is_enabled():
                        # 按钮还没就绪（draft 仍在加载/上一次提交还在飞）。点它会
                        # 一直等到超时——旧代码就是这样把「已发出的发布」误报成
                        # 「no-button」的（2026-09-28 线上事故）。
                        last = "按钮暂不可用（disabled），等待就绪"
                        time.sleep(1.5)
                        continue
                    check_cancel()
                    if before_click:
                        before_click()
                    attempted = True
                    loc.first.click(timeout=6000)
                    return {"ok": True, "how": "native"}
            except (WorkflowCancelled, UnconfirmedPublication):
                raise
            except Exception as exc:
                if not attempted:
                    return {"ok": False, "how": "native", "reason": str(exc)[:120]}
                # ★ 点击抛错**不等于没点中**：按钮可能已经收到点击并重新渲染
                #   （Playwright 的 actionability 检查因此超时）。这里绝不立刻
                #   返回失败——交给上层 _recheck_after_click_gap 用「页面是否已
                #   跳到回答页 / 草稿是否已清空 / 回执是否 code=0」来定性。
                return {"ok": False, "how": "native-uncertain",
                        "uncertain": True, "reason": str(exc)[:120]}
            check_cancel()
            if before_click:
                probe = self._safe_evaluate(self._PUBLISH_BTN_JS, False)
                if not isinstance(probe, dict) or probe.get("disabled") or probe.get("missing"):
                    time.sleep(1.5)
                    continue
                before_click()
            hit = self._safe_evaluate(self._PUBLISH_BTN_JS, True)
            if not isinstance(hit, dict):
                return {"ok": False, "uncertain": True, "reason": "发布按钮操作未获回执"}
            if not hit.get("disabled") and not hit.get("missing"):
                return {"ok": True, "how": "js"}
            last = "发布按钮状态发生变化，未点击"
            time.sleep(1.5)
        return {"ok": False, "how": "", "reason": last}

    def _draft_still_pending(self, qid):
        """草稿箱里还有这篇草稿吗（True=还没发出去 / False=已经不在了）。

        ★ 这是「这次到底发出去没有」的**权威判据**：草稿箱只列未发布的内容，
        一篇草稿从草稿箱消失只有两种可能——已发布，或被人工删除。
        返回 None = 读不到（网络/登录/页面求值异常），调用方不得据此下结论。
        """
        if (type(self).list_draft_cards is WriteActionsMixin.list_draft_cards
                and "list_draft_cards" not in self.__dict__):
            cards = self._list_draft_cards_raw()
        else:
            cards = self.list_draft_cards()
        if page_needs_login(self.page):
            return None
        if not isinstance(cards, list):
            return None
        qids = {str(c.get("qid") or "") for c in cards}
        return str(qid) in qids

    def _reconcile_failure(self, target):
        """失败前的最后一道一致性检查：这篇草稿是不是其实已经发出去了。

        ★ 2026-09-28 线上事故（用户看到「界面报失败、账号里却真有新回答」）：
          发布请求成功、但代码因为拿不到确认信号而报失败，界面上就出现
          「失败 + 账号里有新回答」的自相矛盾。宁可多花一次只读的草稿箱检查，
          也不要给用户一个和事实相反的结论。
        返回 (published: bool, detail: str)。
        """
        qid = str((target or {}).get("qid") or "")
        if not qid:
            return False, ""
        try:
            pending = self._draft_still_pending(qid)
        except WorkflowCancelled:
            raise
        except Exception as exc:
            log.debug("browser_adapter: 失败核对（读草稿箱）异常：%s", exc)
            return False, ""
        if pending is False:
            return True, "草稿已不在草稿箱（核对后确认：本次发布其实已成功）"
        return False, ""

    def _turn_gift_off(self):
        """发布设置里把「送礼物」切成「关闭送礼物」（问题不支持送礼物时的必需动作）。

        PublishPanel-RewardSetting-1 = 关闭送礼物（0 = 开启送礼物）。
        返回 True 表示已切到「关闭」。
        """
        try:
            r = self._safe_evaluate(self._GIFT_OFF_JS) or {}
            if r.get("ok"):
                log.info("browser_adapter: 已关闭「送礼物」（%s）",
                         "本来就关着" if r.get("already") else "本次切换")
                return True
            log.info("browser_adapter: 未找到「关闭送礼物」选项：%s",
                     r.get("reason"))
        except Exception as exc:                # noqa: BLE001
            log.warning("browser_adapter: 关闭送礼物失败：%s", exc)
        return False

    def _gift_settings_reachable(self):
        """「发布设置」面板此刻可见吗（可见才点得到里面的单选框）。"""
        try:
            return bool(self.page.query_selector(
                '#PublishPanel-RewardSetting-1, label[for="PublishPanel-RewardSetting-1"]'))
        except Exception:                       # noqa: BLE001
            return False

    def _open_publish_settings(self):
        """点开「发布设置」面板（草稿态默认收起；送礼物选项在里面）。"""
        try:
            loc = self.page.get_by_text("发布设置", exact=True)
            if loc.count():
                loc.first.click(timeout=5000)
                time.sleep(1.2)
                return True
            hit = self._safe_evaluate("""() => {
              const ZW = String.fromCharCode(8203, 8204, 8205, 65279);
              const clean = s => (s || '').split('').filter(c => ZW.indexOf(c) < 0)
                  .join('').replace(/\\s+/g, '').trim();
              const el = Array.from(document.querySelectorAll('button,div,span,a'))
                  .find(e => e.offsetParent !== null
                             && clean(e.innerText) === '发布设置');
              if (!el) return false;
              el.click();
              return true;
            }""")
            time.sleep(1.2)
            return bool(hit)
        except Exception as exc:                # noqa: BLE001
            log.debug("browser_adapter: 打开发布设置失败：%s", exc)
            return False

    def _dump_page_state(self, tag):
        """失败诊断：把当前页面状态写进日志（URL/标题/按钮/正文开头）+ 截图。

        发布偶发「找不到写回答按钮」/「点了发布没反应」——原因可能是 SPA
        漂移、会话弹窗、风控空壳页或「回答已存在」。没有现场信息只能盲猜，
        dump 让下一次失败可诊断（返回截图路径，供通知里直接给用户看）。"""
        shot = ""
        try:
            outdir = _data_path("data", "cleanup")
            os.makedirs(outdir, exist_ok=True)
            shot = os.path.join(
                outdir, "page_%s_%s.png"
                % (tag, time.strftime("%Y%m%d_%H%M%S")))
            self.page.screenshot(path=shot, full_page=False)
        except Exception as exc:            # noqa: BLE001 截图失败不该影响主流程
            log.debug("browser_adapter: 现场截图失败[%s]: %s", tag, exc)
            shot = ""
        try:
            state = self._safe_evaluate(
                """() => {
                  const clean = s => (s||'').replace(
                    /[\\u200b-\\u200d\\ufeff]/g,'').trim();
                  return {
                    url: location.href,
                    title: (document.title || '').slice(0, 80),
                    buttons: Array.from(document.querySelectorAll('button'))
                      .map(e => clean(e.textContent)).filter(Boolean).slice(0, 15),
                    bodyHead: (document.body ? document.body.innerText : '')
                      .replace(/\\n+/g, ' | ').slice(0, 160)
                  };
                }""")
            state = state if isinstance(state, dict) else {}
            log.warning("browser_adapter: 页面状态[%s] url=%s title=%s",
                        tag, state.get("url"), state.get("title"))
            log.warning("browser_adapter: 页面状态[%s] buttons=%s",
                        tag, state.get("buttons"))
            log.warning("browser_adapter: 页面状态[%s] body=%s",
                        tag, state.get("bodyHead"))
        except Exception as e:
            log.warning("browser_adapter: 页面状态 dump 失败[%s]: %s", tag, e)

    # ---------------- 发布草稿（自动化 M2；2026-09-19 真机探针确认的 DOM） ----------------
    # 真实链路：草稿箱列表（DOM 顺序 = 「编辑于」倒序，**最旧的在最后一张**）
    #   → 打开该草稿的编辑页（/question/<qid>#write，编辑器内已带草稿正文）
    #   → 点编辑器主按钮「发布回答」（Button--primary Button--blue）
    #   → 若弹出发布设置/确认弹窗，点其中的「发布/确认发布/确定」
    #   → 校验：URL 变成 /question/<qid>/answer/<aid>，或服务端草稿 API 已无内容
    # 探针结论（tools/archive/probes/probe_draft_publish.py）：列表卡片 12 张、
    # 编辑页 has_editor=True、按钮文案「发布回答」、旁边有「发布设置」。
    _DRAFT_URL = "https://www.zhihu.com/creator/manage/creation/draft?type=answer"

    _DRAFT_CARDS_JS = r"""() => Array.from(
        document.querySelectorAll('.CreationManage-CreationCard')).map((c, i) => {
      const a = c.querySelector('a[href*="/question/"][href*="#write"]');
      const t = c.querySelector('.CreationCardTitle-wrapper');
      const m = a ? a.href.match(/question\/(\d+)/) : null;
      return {index: i, qid: m ? m[1] : '', href: a ? a.href : '',
              title: t ? (t.innerText || '').trim() : ''};
    })"""

    # click=False 用于演练：只确认按钮在，不点（发布不可逆，演练绝不点）
    # 匹配放宽（2026-09-28）：按钮文案带零宽字符/换行/内部 span 时，
    # 「innerText === '发布回答'」会失配 → 演练误报「找不到发布按钮」。
    # 现在剥掉全部空白与零宽字符后比较，并返回命中的 class 供日志核对。
    _PUBLISH_BTN_JS = """(click) => {
      const ZW = String.fromCharCode(8203, 8204, 8205, 65279);
      const clean = s => (s || '').split('').filter(c => ZW.indexOf(c) < 0)
          .join('').replace(/\\s+/g, '').trim();
      const hits = Array.from(document.querySelectorAll('button'))
          .filter(b => clean(b.innerText) === '发布回答' && b.offsetParent !== null);
      if (hits.length !== 1) return click ? {missing: true} : null;
      const hit = hits[0];
      const disabled = !!hit.disabled;
      if (click && !disabled) hit.click();
      return {text: clean(hit.innerText).slice(0, 12),
              cls: String(hit.className || '').slice(0, 70),
              disabled};
    }"""

    _PUBLISH_CONFIRM_JS = r"""() => {
      const clean = s => (s || '').replace(/[\u200b-\u200d\ufeff]/g, '')
          .replace(/\s+/g, '').trim();
      const modals = Array.from(document.querySelectorAll(
          '[class*=Modal],[role=dialog]')).filter(m => m.offsetParent !== null);
      const candidates = new Set();
      for (const m of modals) {
        for (const button of m.querySelectorAll('button')) {
          if (button.disabled || button.offsetParent === null) continue;
          const label = clean(button.innerText);
          if (/^(确认发布|确定发布|发布)$/.test(label) ||
              (/^(确认|确定)$/.test(label) && /发布/.test(clean(m.innerText)))) {
            candidates.add(button);
          }
        }
      }
      if (candidates.size !== 1) return '';
      const hit = [...candidates][0];
      const label = clean(hit.innerText);
      hit.click();
      return label;
    }"""

    _PUBLISH_ERROR_JS = r"""() => {
      // 页面上的报错/风控文案（发布被服务端拒绝时唯一可读的证据）
      const clean = s => (s || '').replace(/[\u200b-\u200d\ufeff]/g, '')
          .replace(/\s+/g, ' ').trim();
      const vis = e => e.offsetParent !== null;
      const nodes = Array.from(document.querySelectorAll('div,span,p,li'));
      const hits = [];
      for (const e of nodes) {
        if (!vis(e)) continue;
        const t = clean(e.innerText);
        if (!t || t.length > 120) continue;
        if (/发布失败|发布出错|操作失败|操作频繁|系统繁忙|请稍后再试|内容违规|涉嫌违规|无法发布|不能发布|已被|重复发布|审核/.test(t)) {
          hits.push(t);
          if (hits.length >= 3) break;
        }
      }
      return hits;
    }"""

    _DRAFT_STATE_JS = r"""() => {
      // 编辑页底部的草稿状态条：「N 小时前 · 草稿」「草稿已保存」「已发布」…
      const ZW = String.fromCharCode(8203, 8204, 8205, 65279);
      const clean = s => (s || '').split('').filter(c => ZW.indexOf(c) < 0)
          .join('').replace(/\s+/g, ' ').trim();
      const vis = e => e.offsetParent !== null;
      const bar = Array.from(document.querySelectorAll('div,span'))
          .filter(e => vis(e) && /草稿|已发布|字数/.test(clean(e.innerText))
                       && clean(e.innerText).length < 40)
          .map(e => clean(e.innerText));
      const btns = Array.from(document.querySelectorAll('button')).filter(vis)
          .map(b => clean(b.innerText)).filter(Boolean);
      return { draft_bar: bar.slice(0, 4), buttons: btns.slice(0, 25),
               already_published: btns.some(t => t === '编辑回答'
                                                 || t === '修改回答') };
    }"""

    # ★ 2026-09-28 真机定位的发布被拒真因：
    #   编辑页「发布设置」里的「送礼物设置」默认是「开启送礼物」，而有些问题
    #   根本不支持送礼物 → 服务端直接 403 拒绝整次发布：
    #     POST /api/v4/content/publish -> {"code":403,
    #        "message":"当前问题不支持开启送礼物"}
    #   旧实现用 JS 的 hit.click() 触发，这次提交**根本没发出去**（无任何请求），
    #   于是只能干等 90s 报「未确认到结果」。现在：真实鼠标点击 + 读服务端回执 +
    #   自动关掉送礼物后重试一次。
    _GIFT_OFF_JS = r"""() => {
      const ZW = String.fromCharCode(8203, 8204, 8205, 65279);
      const clean = s => (s || '').split('').filter(c => ZW.indexOf(c) < 0)
          .join('').replace(/\s+/g, '').trim();
      const vis = e => e.offsetParent !== null;
      const label = document.querySelector('label[for="PublishPanel-RewardSetting-1"]')
          || Array.from(document.querySelectorAll('label'))
              .filter(vis).find(e => clean(e.innerText) === '关闭送礼物');
      if (!label) return {ok: false, reason: 'no-gift-off-option'};
      const input = document.getElementById('PublishPanel-RewardSetting-1');
      if (input && input.checked) return {ok: true, already: true};
      label.click();
      return {ok: true, already: false};
    }"""

    _DRAFT_PAGE_READY_JS = r"""() => {
      const text = (document.body?.innerText || '').trim();
      const hasLoading = !!document.querySelector(
        '[aria-busy="true"], [class*="Loading" i], [class*="Spinner" i], [class*="Skeleton" i]') ||
        /加载中|正在加载|Loading/i.test(text);
      const isErrorShell = /系统繁忙|页面不存在|安全验证|网络异常|502|503|504|404\s*Not\s*Found/i.test(text);
      if (hasLoading || isErrorShell) return false;
      return !!document.querySelector('[class*="EmptyState"], [class*="Empty-"]') ||
        /暂无(?:草稿|内容|回答|数据)|还没有(?:草稿|内容|回答)|草稿箱为空|共\s*0\s*篇/.test(text);
    }"""

    @staticmethod
    def _is_draft_list_url(url):
        return isinstance(url, str) and _on_zhihu(url, r"(?:/creator/manage/creation)?/draft")

    def _list_draft_cards_raw(self):
        """打开草稿箱并返回原始求值结果（list 或 None，供严格核对区分失败与真为空）。"""
        resp = self.page.goto(self._DRAFT_URL, wait_until="domcontentloaded",
                              timeout=_NAV_TIMEOUT)
        status = getattr(resp, "status", None)
        if isinstance(status, int) and status >= 400:
            log.warning("browser_adapter: 草稿箱页面返回 HTTP %s，放弃按空列表判定", status)
            return None
        if page_needs_login(self.page):
            return None
        cur_url = getattr(self.page, "url", "")
        if isinstance(cur_url, str) and cur_url and not self._is_draft_list_url(cur_url):
            log.warning("browser_adapter: 草稿箱跳转至异常地址 %s，放弃按空列表判定",
                        cur_url[:120])
            return None
        time.sleep(5)
        for _ in range(6):          # 滚动加载（列表分页/懒加载）
            self._safe_evaluate(
                "() => { window.scrollTo(0, document.body.scrollHeight); return true; }")
            time.sleep(1.2)
        if page_needs_login(self.page):
            return None
        after_url = getattr(self.page, "url", "")
        if isinstance(after_url, str) and after_url and not self._is_draft_list_url(after_url):
            log.warning("browser_adapter: 草稿箱滚动后偏离目标地址 %s，放弃判定",
                        after_url[:120])
            return None
        cards = self._safe_evaluate(self._DRAFT_CARDS_JS)
        if not isinstance(cards, list):
            return None
        if not cards and self._safe_evaluate(self._DRAFT_PAGE_READY_JS) is not True:
            return None
        return cards

    def list_draft_cards(self):
        """打开草稿箱并返回卡片列表（DOM 顺序 = 「编辑于」倒序，最后一张最旧）。"""
        cards = self._list_draft_cards_raw()
        return cards if isinstance(cards, list) else []

    def publish_draft(self, qid="", verify_timeout=90, progress=None, dry_run=False,
                      *, order="oldest_first", eligible=None, pending=None, submitted=None):
        """发布一个目标。独立排班只选合格库存，演练不点提交，待核对的原稿不自动重发。"""
        if order is None:
            order = "oldest_first"
        if isinstance(order, str):
            order = order.strip() or "oldest_first"
        if order not in ("oldest_first", "newest_first"):
            raise ValueError("invalid publish order: %r" % (order,))
        say = partial(report_progress, log, "发布草稿", progress)
        say("打开草稿箱…")
        cards = self.list_draft_cards()
        if page_needs_login(self.page):
            return {"ok": False, "reason": "need_login", "qid": "", "title": "",
                    "url": self.page.url or "", "detail": LOGIN_EXPIRED_MSG}
        say(f"草稿箱可见 {len(cards)} 篇草稿")
        held = []
        for target in _draft_targets(cards, qid, order, eligible):
            key = str(target["qid"])
            if not dry_run and pending and key in pending:
                # 只拦截原稿。相同问题下的新创作仍走正常的正文、手改稿和归属校验。
                try:
                    body = self._read_draft_strict(key)
                except (WorkflowCancelled, ZhihuLoginRequired):
                    raise
                except Exception:
                    body = None
                if not body or content_fingerprint(body) in pending[key]:
                    held.append(key)
                    say(f"问题 {key} 的上次发布待核对，先跳过同一稿件")
                    continue
            label = "最新" if order == "newest_first" else "最旧"
            attempt = _DraftPublication(self, target, progress, submitted)
            result = attempt.run(eligible, dry_run, label, len(cards), verify_timeout)
            if held:
                result["pending_review_qids"] = held
            return result
        if held:
            return {"ok": False, "reason": "pending_review", "qid": held[0], "title": "", "url": "",
                    "detail": f"问题 {held[0]} 的发布未确认，请在知乎创作中心核对，仍为草稿可手动处理"}
        suffix = f"（找不到 qid={qid}）" if qid else ""
        return {"ok": False, "reason": "empty", "qid": "", "title": "", "url": "",
                "detail": "草稿箱里没有可发布的草稿" + suffix}

    def publish_story(self, story, question_url=None, max_wait=60, *, require_empty=False):
        """发布（编辑器写回答通道）：打开编辑器 → 清空旧草稿 → 富文本粘贴。

        写入通道：md → HTML 转换 + 剪贴板富文本 + 真实 Ctrl+V。知乎
        编辑器是 Draft.js，粘贴富文本时按块解析，`<b>`/`<p>` 能真实
        落盘（实测确认）；fill 纯文本会把 `## **1**` 符号原样写进草稿。

        成功判定：轮询服务端草稿 API（前端保存提示 toast 在程序化
        写入后可能不出现，以服务端草稿内容为准——可验证）。

        ★ 不采用「导入文档 → 文件上传」路径：上传 API 全 200 但服务端
        草稿不更新（知乎程序化导入落盘不可靠，仅空草稿时偶发成功），
        且导入同样不转换 md 符号。

        返回 True 表示服务端草稿已确认包含故事全文，False 表示超时。
        """
        from core.zhihu_format import format_zhihu_story
        ensure_story_content(story)
        formatted = format_zhihu_story(story)
        plain = clean_story_markdown(formatted)
        rendered_html = story_markdown_to_html(formatted)
        marker = build_draft_marker(plain or "")
        if not marker:
            raise RuntimeError("故事内容为空，拒绝发布")

        # 全部转换完成才可操作已有草稿，避免无效正文或渲染异常清空编辑器。
        check_cancel()
        editor, qid = self._story_editor(question_url, require_empty)
        if require_empty:
            self._paste_rich(editor, rendered_html, plain, require_empty=True,
                             expected_qid=qid, editor_selector=self._ANSWER_EDITOR)
            return self.wait_draft_content(marker, timeout=max_wait,
                                           expected_fingerprint=content_fingerprint(rendered_html))
        self._paste_rich(editor, rendered_html, plain)
        return self.wait_draft_content(marker, timeout=max_wait)

    _ANSWER_EDITOR = (
        '.AnswerForm-editor [contenteditable="true"], '
        '.AnswerForm-editor[contenteditable="true"], '
        '.AnswerForm .public-DraftEditor-content[contenteditable="true"], '
        '.QuestionAnswers-answerAdd .public-DraftEditor-content[contenteditable="true"]'
    )

    def _story_editor(self, question_url, require_empty):
        """打开目标回答，接力写入只允许使用空的回答编辑器。"""
        if not self._find_write_button(timeout=20):
            # 生成长耗时后重新导航，页面可能渲染慢/空壳：
            # 先 dump 现场再兜底。★ reload 只重载「当前 URL」——若
            # SPA 已漂移到别处等于重载错误页面；有目标 URL 时优先
            # goto 强制回到问题页，仍失败才报错
            self._dump_page_state("button-not-found")
            log.warning("browser_adapter: 首次未定位「写回答」按钮，"
                        "重新导航重试")
            if question_url:
                self.page.goto(question_url, wait_until="domcontentloaded",
                               timeout=_NAV_TIMEOUT)
            else:
                self.page.reload(wait_until="domcontentloaded",
                                 timeout=_NAV_TIMEOUT)
            self.page.wait_for_timeout(2000)
            if not self._find_write_button(timeout=15):
                self._dump_page_state("button-not-found-retry")
                raise RuntimeError(
                    "未定位「写回答」按钮（页面可能已发布过回答，"
                    "或无写回答入口）")
        selector = self._ANSWER_EDITOR
        try:
            self.page.wait_for_selector(
                selector if require_empty else '[contenteditable="true"], .AnswerForm-editor',
                timeout=10000)
        except (WorkflowCancelled, ZhihuLoginRequired):
            raise
        except Exception as exc:
            raise RuntimeError("编辑器未出现") from exc
        check_cancel()
        qid = None
        if require_empty or question_url:
            qid = self._extract_question_id(question_url)
            if not qid or qid != self._extract_question_id():
                raise RuntimeError("当前问题与目标问题不一致，已停止写入")
        if require_empty:
            if guarded_draft_text(self.get_draft_content(qid, raise_on_error=True)):
                raise DraftConflict("知乎服务端该问题已存在其他草稿，为避免覆盖人工草稿已自动停止写入")
            editor = self.page.locator(selector).first
            if guarded_draft_text(editor.inner_html(timeout=5000)):
                raise DraftConflict("回答编辑器已有内容，已停止写入")
        else:
            # 普通写稿兼容旧版无 AnswerForm 包裹的页面，不能误选评论框。
            editors = self.page.locator(selector)
            if not editors.count():
                editors = self.page.locator('[contenteditable="true"]')
                if editors.count() != 1:
                    raise RuntimeError("无法确定回答编辑器，已停止写入")
            editor = editors.first
            editor.focus()
            check_cancel()
            selected = self._safe_evaluate("""() => {
                const el = document.activeElement;
                if (!el?.isContentEditable ||
                    el.closest('.Comments-container, .CommentList, .CommentItem, [class*="CommentEditor" i]'))
                    return false;
                return document.execCommand('selectAll');
            }""")
            if selected is not True:
                raise RuntimeError("未能选中回答编辑器，已停止写入")
            check_cancel()
            self.page.keyboard.press("Delete")
            self.page.wait_for_timeout(400)
        return editor, qid

    def _paste_rich(self, editor, html, plain, *, require_empty=False,
                    expected_qid=None, editor_selector=None):
        """剪贴板富文本 + 真实 Ctrl+V 写入编辑器。

        Draft.js 编辑器只把「粘贴事件」当富文本处理（fill 纯文本写入
        不会解析格式）。先聚焦编辑器再经 navigator.clipboard 写入 text/html +
        text/plain，再派发真实粘贴键事件；权限按当前站点授予。"""
        check_cancel()
        origin = re.match(r"^(https?://[^/]+)", self.page.url)
        try:
            editor.focus()
            if origin:
                self.page.context.grant_permissions(
                    ["clipboard-read", "clipboard-write"], origin=origin.group(1))
            copied = self._safe_evaluate(
                """([h, p]) => navigator.clipboard.write([
                    new ClipboardItem({
                      'text/html': new Blob([h], {type: 'text/html'}),
                      'text/plain': new Blob([p], {type: 'text/plain'})
                    })
                  ]).then(() => true)""", [html, plain])
            if copied is not True:
                raise RuntimeError("剪贴板写入未确认")
            self.page.wait_for_timeout(800)
        except (WorkflowCancelled, ZhihuLoginRequired):
            raise
        except Exception:
            if require_empty:
                # 接力禁止降级到会整体覆盖编辑器内容的 fill。
                raise
            # 剪贴板不可用（权限/环境）时降级纯文本，绝不向编辑器发送可能粘贴外部剪贴板的 Ctrl+V
            log.warning("browser_adapter: 剪贴板富文本写入失败，"
                        "降级纯文本写入")
            check_cancel()
            editor.fill(plain)
            return
        editor.focus()
        if require_empty and guarded_draft_text(editor.inner_html(timeout=5000)):
            raise DraftConflict("回答编辑器已有内容，已停止写入")
        if not require_empty:
            check_cancel()
            self.page.keyboard.press("Control+V")
            return

        # 只在接力写稿时拦截粘贴事件：绑定实际回答编辑器并校验目标、容器归属、问题 ID、空状态与剪贴板。
        self._guarded_paste(plain, expected_qid, editor_selector)

    def _guarded_paste(self, plain, expected_qid, editor_selector):
        installed = self._safe_evaluate(
            self._INSTALL_PASTE_GUARD_JS, [plain, expected_qid or "", editor_selector or ""])
        try:
            if installed is not True:
                raise RuntimeError("未能安装剪贴板校验，已停止粘贴，请重试")
            check_cancel()
            self.page.keyboard.press("Control+V")
        finally:
            with session_cleanup():
                guard_state = self._safe_evaluate(self._REMOVE_PASTE_GUARD_JS)
        guard_ok = (guard_state is True
                    or (isinstance(guard_state, dict) and guard_state.get("ok") is True))
        if not guard_ok:
            reason = guard_state.get("reason") if isinstance(guard_state, dict) else ""
            if reason == "target_mismatch":
                raise RuntimeError("粘贴焦点已偏离回答编辑器，已阻止误写，请重试")
            if reason == "editor_not_empty":
                raise DraftConflict("粘贴瞬间回答编辑器已有内容，已阻止覆盖")
            if reason == "question_changed":
                raise RuntimeError("粘贴期间页面已离开目标问题，已阻止写入，请重试")
            raise RuntimeError(
                "写入期间系统剪贴板已被外部修改，已阻止错误内容粘贴，请重试")

    _INSTALL_PASTE_GUARD_JS = """([expected, expectedQid, editorSel]) => {
      const normalize = value => String(value || '').replace(/\\r\\n/g, '\\n');
      const answerHostSel = '.AnswerForm-editor, .AnswerForm, .QuestionAnswers-answerAdd';
      const isForbiddenHost = el => !!el.closest(
        '.Comments-container, .CommentList, .CommentItem, [class*="CommentEditor" i], ' +
        'dialog, [role="dialog"], [class*="Modal" i]');
      const isEmptyEditor = el => {
        const txt = (el.innerText || '').replace(/[\\s\\u200b-\\u200d\\ufeff]/g, '');
        if (txt) return false;
        return !el.querySelector('img, video, audio, iframe, figure, object, embed, table, svg, hr');
      };
      const qidMatches = () => {
        if (!expectedQid) return true;
        const m = String(location.href || '').match(/\\/question\\/(\\d+)/);
        return !!m && m[1] === String(expectedQid);
      };
      const activeEditable = document.activeElement?.closest('[contenteditable="true"]') || null;
      let targetEditor = activeEditable;
      if (editorSel) {
        const expectedEditor = document.querySelector(editorSel);
        if (!expectedEditor || expectedEditor !== activeEditable ||
            !expectedEditor.closest(answerHostSel)) {
          return false;
        }
        targetEditor = expectedEditor;
      }
      if (!targetEditor || !targetEditor.isConnected || isForbiddenHost(targetEditor) ||
          !isEmptyEditor(targetEditor) || !qidMatches()) {
        return false;
      }
      const old = window.__aqPasteGuardListener;
      if (old) document.removeEventListener('paste', old, true);
      const listener = event => {
        let actual;
        try { actual = normalize(event.clipboardData.getData('text/plain')); }
        catch (_) { actual = null; }
        let reason = '';
        if (!qidMatches()) {
          reason = 'question_changed';
        } else if (!targetEditor.isConnected || !targetEditor.contains(event.target) ||
            (editorSel && (!targetEditor.matches(editorSel) || !targetEditor.closest(answerHostSel)))) {
          reason = 'target_mismatch';
        } else if (!isEmptyEditor(targetEditor)) {
          reason = 'editor_not_empty';
        } else if (actual !== normalize(expected)) {
          reason = 'clipboard_changed';
        }
        if (reason) {
          event.preventDefault();
          event.stopImmediatePropagation();
          window.__aqPasteGuard = {ok: false, reason};
        } else {
          window.__aqPasteGuard = {ok: true};
        }
        window.__aqPasteGuardListener = null;
      };
      window.__aqPasteGuard = {ok: false, reason: 'paste_not_observed'};
      window.__aqPasteGuardListener = listener;
      document.addEventListener('paste', listener, {capture: true, once: true});
      return true;
    }"""

    _REMOVE_PASTE_GUARD_JS = """() => {
      const listener = window.__aqPasteGuardListener;
      if (listener) document.removeEventListener('paste', listener, true);
      window.__aqPasteGuardListener = null;
      return window.__aqPasteGuard || {ok: false, reason: 'paste_not_observed'};
    }"""
