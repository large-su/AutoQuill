"""创作中心的浏览器会话、卡片列表和逐项操作。数据落盘由各业务模块负责。"""

from contextlib import contextmanager
import logging
import re
import time

log = logging.getLogger(__name__)
_SCROLL = "() => { window.scrollTo(0, document.body.scrollHeight); return true; }"
_COUNT = "() => document.querySelectorAll('.CreationManage-CreationCard').length"

# 没有确认框时可能已直接完成，交给调用方核对目标。不能在全页再点一次删除。
CONFIRM_DELETE = r"""() => {
  const modals = document.querySelectorAll(
      '[class*="Modal"], [class*="Dialog"], [class*="modal"], [role="dialog"]');
  const found = new Set();
  for (const dialog of modals) {
    for (const button of dialog.querySelectorAll('button')) {
      const label = (button.innerText || '').replace(/[\u200b-\u200d\ufeff]/g, '').trim();
      if (button.offsetParent && !button.disabled && /^(?:删除|确定|确认|是$)/.test(label)) {
        found.add(button);
      }
    }
  }
  if (found.size !== 1) return false;
  [...found][0].click();
  return true;
}"""


def report_loading(state, text, pct):
    match = re.search(r"已加载 (\d+) (?:条|个草稿)", text or "")
    state.update(progress=text or "", pct=pct)
    if match:
        state["count"] = int(match[1])


def check_login(browser):
    from applications.zhihu_story.browser_adapter import (
        LOGIN_EXPIRED_MSG, ZhihuLoginRequired, page_needs_login,
    )
    if page_needs_login(browser.page):
        raise ZhihuLoginRequired(LOGIN_EXPIRED_MSG)


@contextmanager
def session(url=None, progress=None, opening=""):
    from applications.zhihu_story.browser_adapter import ZhihuBrowser
    browser = ZhihuBrowser(headless=True)
    try:
        browser.start()
        if url:
            if progress:
                progress(opening, None)
            browser.page.goto(url, wait_until="domcontentloaded", timeout=30000)
            time.sleep(6)
            check_login(browser)
        yield browser
    finally:
        browser.close()


def scroll(browser, seconds):
    browser._safe_evaluate(_SCROLL)
    time.sleep(seconds)


def collect(browser, extract, key, progress, stop_flag, *, rounds, budget=None, previous=0):
    """三轮卡片数不变即到达列表尾。保留原始行，按作品 ID 取第一次出现的记录。"""
    from applications.zhihu_story.browser_adapter import _check_cancel
    drafts = key == "qid"
    label = "个草稿" if drafts else "条"
    count = browser._safe_evaluate(_COUNT) or 0
    stable = 0
    deadline = time.monotonic() + budget if budget is not None else None
    for i in range(1, rounds + 1):
        if stop_flag and stop_flag():
            return None, False
        if deadline is not None and time.monotonic() >= deadline:
            break
        _check_cancel()
        scroll(browser, 1.8)
        current = browser._safe_evaluate(_COUNT) or 0
        stable = stable + 1 if current == count else 0
        count = current
        if stable >= 3:
            break
        if progress and i % (6 if drafts else 8) == 0:
            pct = min(99, int(count * 100 / previous)) if previous else None
            progress(f"已加载 {count} {label}…", pct)
    if progress and count:
        progress(f"已加载 {count} {label}，正在提取…", None)
    raw = browser._safe_evaluate(extract) or []
    if stop_flag and stop_flag():
        return None, False
    unique = {}
    for row in raw:
        if isinstance(row, dict) and row.get(key):
            unique.setdefault(str(row[key]), row)
    return list(unique.values()), stable >= 3


def identifiers(values):
    ids = list(dict.fromkeys(str(value).strip() for value in values))
    if not ids or not all(re.fullmatch(r"[0-9]+", value) for value in ids):
        raise ValueError("请选择有效的作品编号")
    return ids


def delete_each(ids, try_one, *, unit, progress, stop_flag):
    """按请求顺序单独核对。只有已确认的编号才能从本地镜像剔除。"""
    from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
    from web_drivers.browser_pool import WorkflowCancelled

    deleted = []
    skipped = unknown = errors = 0
    for i, ident in enumerate(ids, 1):
        if stop_flag and stop_flag():
            break
        prefix = f"第 {i}/{len(ids)} {unit}（{ident}）"
        if progress:
            progress(f"{prefix}，正在删除…", None)
        try:
            status, detail = try_one(ident)
            if status == "retry_menu":  # 仅在尚未点击删除时，允许页面加载重试一次。
                if progress:
                    progress(f"{prefix}，{detail}，重试一次…", None)
                status, detail = try_one(ident)
        except (ZhihuLoginRequired, WorkflowCancelled):
            raise
        except Exception as exc:
            status, detail = "error", f"处理异常已跳过（{str(exc)[:50]}）"
        if status == "deleted":
            deleted.append(ident)
        elif status == "unconfirmed":
            unknown += 1
        elif status == "error":
            errors += 1
        else:
            skipped += 1
        log.log(logging.INFO if status == "deleted" else logging.WARNING, "%s %s", prefix, detail)
        if progress:
            progress(f"{prefix}，{detail}", None)
    summary = (f"完成：共 {len(ids)} {unit}，已删除 {len(deleted)}，跳过 {skipped}，"
               f"未确认 {unknown}，异常 {errors}")
    log.info("删除任务%s", summary)
    if progress:
        progress(summary, None)
    return deleted
