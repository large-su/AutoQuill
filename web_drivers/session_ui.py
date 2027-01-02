"""网页新会话与清理。只按属于本任务的确切会话 ID 操作。"""
import logging
import re
from urllib.parse import parse_qs, urlsplit

from web_drivers.base import WebLLMDriver, page_polls
from web_drivers.browser_pool import WorkflowCancelled, _check_cancel

log = logging.getLogger(__name__)


def detect_session_id(name, url):
    parsed = urlsplit(url or "")
    from web_drivers.account_status import _SITES
    if parsed.scheme != "https" or parsed.hostname not in _SITES.get(name, ()):
        return None
    if name in ("DeepSeek", "Doubao"):
        # 首发后才有正式 ID。保留旧站点的查询参数与路径形式，排除重定向和临时 ID。
        if name == "Doubao":
            if parsed.path.startswith("/chat/local_"):
                return None
            direct = r"/chat/(\d{6,})/?$"
            fallback = r"/chat/?([0-9a-zA-Z_-]{16,})/?$"
            fields = ("id", "session_id", "conversation_id")
        else:
            direct = r"/a/chat/s/([0-9a-zA-Z_-]{16,})/?$"
            fallback = r"/(?:chat|s)/[^/?#]{0,64}?([0-9a-zA-Z_-]{16,})/?$"
            fields = ("id",)
        match = re.search(direct, parsed.path)
        if match:
            return match.group(1)
        for key, values in parse_qs(parsed.query).items():
            if key in fields and re.fullmatch(r"[0-9a-zA-Z_-]{6,}", values[0]):
                return None if _provisional(name, values[0]) else values[0]
        match = re.search(fallback, parsed.path)
        return match.group(1) if match else None
    if name == "ChatGLM":
        cid = (parse_qs(parsed.query).get("cid") or [""])[0]
        return cid if re.fullmatch(r"[a-fA-F0-9]{24}", cid) else None
    pattern = (r"/chat/[^/]+/([a-zA-Z0-9_-]{6,})/?$" if name == "Yuanbao"
               else r"/chat/([a-zA-Z0-9_-]{6,})/?$")
    match = re.search(pattern, parsed.path)
    sid = match.group(1) if match else None
    if name == "Kimi" and sid and re.fullmatch(r"p[0-9a-f]{7}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", sid):
        return None  # client-side provisional ID, not the persisted history ID
    return sid


def _provisional(name, sid):
    return name == "Doubao" and str(sid).startswith("local_")


class SidebarChatDriver(WebLLMDriver):
    """DeepSeek 和豆包都需要显式开启新对话，并在首发前排除历史会话。"""

    new_chat_ancestor = None

    def _open_blank_chat(self, settle_ms, attempts, check_login=None):
        super().new_chat()
        if check_login:
            check_login()
        if self._click_new_chat_button():
            self._page_instance().wait_for_timeout(settle_ms)
        for _ in range(attempts):
            _check_cancel()
            if check_login:
                check_login()
            if self._probe_selectors(self.input_selectors, attr="tagName")[0]:
                if self._detect_session_id():
                    raise RuntimeError(f"{self.display_name} 未进入空白新对话，停止发送以保护已有历史")
                return self
            self._page_instance().wait_for_timeout(500)
        log.warning("%s 未等到输入框渲染，将在输入前重新检查", self.display_name)
        return self

    def _click_new_chat_button(self):
        return bool(self._safe_evaluate("""(selectors, candidates, ancestor) => {
            for (const selector of selectors) {
                const el = document.querySelector(selector);
                if (el && el.offsetParent !== null) { el.click(); return true; }
            }
            const matches = el => /新对话|新建聊天|New Chat/.test(el.textContent || '');
            const leaf = [...document.querySelectorAll(candidates)].find(el =>
                el.offsetParent !== null && matches(el) && ![...el.children].some(matches));
            if (!leaf) return false;
            const button = ancestor && leaf.closest(ancestor);
            (button || leaf).click();
            return true;
        }""", list(self._NEW_CHAT_SELECTORS), self.new_chat_candidates, self.new_chat_ancestor))

    def _fill_prompt(self, page, prompt, missing, failed, recheck=None):
        # 长篇素材逐行写入可超过 30s。只走一次 DOM fill，不碰剪贴板或重试半份输入。
        selector, _ = self._probe_selectors(self.input_selectors, attr="tagName")
        if not selector:
            if recheck:
                recheck(page)
            self._dump_page_state(missing)
        try:
            page.locator(selector).fill(prompt, timeout=120000)
        except WorkflowCancelled:
            raise
        except Exception:
            if recheck:
                recheck(page)
            self._dump_page_state(failed)
        log.info("%s prompt 已写入（%d 字符）", self.display_name, len(prompt))
        return self

    def _detect_session_id(self):
        try:
            return detect_session_id(self.provider_name, self._page_instance().url)
        except WorkflowCancelled:
            raise
        except Exception:
            return None

    def _delete_current_session_impl(self):
        # 旧的待清理任务不能认领当前标签页中的会话。
        sid = self._session_id
        if not sid or _provisional(self.provider_name, sid):
            if self._deleting_pending:
                return False
            sid = self._session_id = self._detect_session_id()
            if not sid or _provisional(self.provider_name, sid):
                return False
        from config import story
        if getattr(story, "WEB_PRIVATE_API_ENABLED", False) and self._delete_session_via_api(sid):
            return True
        return self._delete_session_via_dom()


def _visible(page, selector):
    return page.locator(selector).filter(visible=True)


def _owned_row(page, name, sid):
    if name == "ChatGLM" and detect_session_id(name, page.url) == sid:
        selected = _visible(page, '.history-item.selected')
        header = _visible(page, '.conversation-name')
        if selected.count() == 1 and header.count() and (
                selected.locator('.title').inner_text().strip() == header.first.inner_text().strip()):
            selected.evaluate('(e,sid)=>e.setAttribute("data-aq-owned-session",sid)', sid)
        return page.locator('[data-aq-owned-session="' + sid + '"]')
    if name == "Yuanbao":
        return page.locator('.yb-recent-conv-list__item').filter(
            has=page.locator(f'[data-item-id="{sid}"]'))
    if name == "Kimi":
        # ID 可能互为前缀，仅允许完整路径，兼容查询参数和片段。
        link = page.locator(f'a[href="/chat/{sid}"], a[href="/chat/{sid}/"], '
                            f'a[href^="/chat/{sid}?"], a[href^="/chat/{sid}#"]')
        return page.locator('.next-sidebar-history-item').filter(has=link)
    if name == "Qianwen":
        return page.locator(f'div[data-session-id="{sid}"][data-session-switch-target="normal"]')
    # Other adapters register a DOM marker only after finding an exact ID in
    # their own sidebar. A title match never authorizes conversation deletion.
    return page.locator('[data-aq-owned-session="' + sid + '"]')


def delete_owned_session(driver):
    name, sid = driver.provider_name, driver._session_id
    if not sid or not re.fullmatch(r"[a-zA-Z0-9_-]{6,}", sid):
        return False
    page = driver._page_instance()
    if name == "ChatGLM":
        # 通过站点自身侧栏导航，标题相同不能证明归属，必须核对真实 URL。
        if detect_session_id(name, page.url) != sid:
            rows = page.locator('.history-item')
            for index in range(rows.count()):
                rows.nth(index).locator('.title').click(timeout=4000)
                page.wait_for_timeout(350)
                if detect_session_id(name, page.url) == sid:
                    break
            else:
                return False
        for _ in page_polls(page, seconds=5):
            if _owned_row(page, name, sid).count():
                break
    if name == "Kimi":
        expand = _visible(page, '[role="button"][aria-label="展开导航"]')
        if expand.count() == 1:
            expand.click(timeout=4000)
            page.wait_for_timeout(300)
    row = _owned_row(page, name, sid)
    if row.count() != 1:
        return False
    row.scroll_into_view_if_needed(timeout=4000)
    row.hover(timeout=4000)
    more = row.locator('[aria-label="更多"],.yb-recent-conv-list__dropdown-trigger,.next-sidebar-history-item__more,.option,[data-session-switch-target="session-tools"]')
    if more.count() != 1:
        return False
    more.click(timeout=4000)
    if name == "ChatGLM":
        page.wait_for_timeout(300)
        clicked = driver._safe_evaluate("""sid=>{
          const row=document.querySelector('[data-aq-owned-session="'+sid+'"]');
          const item=row&&[...row.querySelectorAll('.operate-item')].find(e=>
            e.innerText.trim()==='删除对话'&&(e.offsetWidth||e.offsetHeight));
          if(!item)return false;item.click();return true;
        }""", sid)
        if not clicked:
            return False
    else:
        delete = _visible(page, '[role="menuitem"], [role="menu"] button,.operate-item,.yb-dropdown__item-text').filter(
            has_text=re.compile(r"^\s*删除(?:此对话|对话)?\s*$"))
        if delete.count() != 1:
            return False
        delete.click(timeout=4000)
    page.wait_for_timeout(300)
    dialog = _visible(page, '[role="dialog"]')
    if dialog.count() == 1:
        confirm = dialog.get_by_role("button", name=re.compile(r"^(删除|确认删除|确定)$"))
        if not confirm.count() and name == "ChatGLM":
            confirm = dialog.locator('.btn.sure')
        if confirm.count() != 1:
            return False
        confirm.click(timeout=4000)
    elif name == "ChatGLM":
        confirm = _visible(page, '.dialog-container .btn.sure,.el-dialog .btn.sure,.common_dialog .btn.sure')
        if confirm.count() != 1:
            return False
        confirm.click(timeout=4000)
    elif name == "Yuanbao":
        confirm = _visible(page, 'button').filter(has_text=re.compile(r"^\s*确认删除\s*$"))
        if confirm.count() != 1:
            return False
        confirm.click(timeout=4000)
    elif name == "Kimi":
        confirm = _visible(page, '[data-testid="confirm-dialog-confirm"]')
        if confirm.count() != 1:
            return False
        confirm.click(timeout=4000)
    # Deleting a menu item is not proof of server deletion. Confirm that the
    # exact owned conversation row disappears from the site's refreshed list.
    try:
        row.wait_for(state="detached", timeout=8000)
    except Exception:
        return False
    return True
