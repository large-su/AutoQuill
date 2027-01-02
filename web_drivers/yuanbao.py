import re
import time

from web_drivers.account_status import account_entrypoints, require_ready, wait_for_account
from web_drivers.browser_pool import WebResponseInterrupted
from web_drivers.text_chat import ConfiguredTextChatDriver


class YuanbaoDriver(ConfiguredTextChatDriver):
    provider_name = "Yuanbao"
    empty_reply_timeout = 90
    idle_reply_grace = 12
    input_selectors = ("div.ql-editor[contenteditable='true']",)
    new_chat_selectors = (".yb-new-chat-entry__item[aria-label='新建对话']", "[aria-label='新建对话']")
    send_selectors = ("#yuanbao-send-btn[aria-label='发送']",)
    # Loaded official chunks query AI speech by data-conv-id and this exact
    # class; /chat/naQivTmsDa remains an agent ID, not a conversation ID.
    reply_selectors = ("div[data-conv-id] .agent-chat__conv--ai__speech_show",)
    thinking_selectors = (".hyc-component-deepsearch-cot__think",)
    # Official chat bundle creates this div with aria-label "停止回答" while
    # streaming (and "发送" at rest); it is not a generic text guess.
    stop_selectors = ("#yuanbao-send-btn[aria-label='停止回答']",)

    def _after_navigation(self, page):
        state = wait_for_account(self.provider_name, self._get_browser().context, page)
        require_ready(self.provider_name, state)

    def _done_visible(self):
        # The same official control changes its label back to 发送 at rest.
        # This also covers short replies which finish between polling ticks;
        # the shared waiter still requires a stable, newly anchored reply.
        return self._visible(self.send_selectors)

    def _generation_completed(self, facts, tracker):
        if not super()._generation_completed(facts, tracker):
            tracker.pop("cutoff_since", None)
            return False
        # The send button can return before the last paragraph is flushed.
        # Only treat a multi-line reply cut mid-dialogue as interrupted.
        text = facts["text"].rstrip()
        if ("\n" not in text or text.endswith(("。", "！", "？", "…", "!", "?"))
                or not re.search(r"(?:「[^」\n]*|“[^”\n]*)$", text)):
            return True
        now = time.monotonic()
        if now - tracker.setdefault("cutoff_since", now) < 12:
            return False
        raise WebResponseInterrupted("元宝已停止输出，正文在对话中途截断，未采用残稿")


web_llm_logged_in, login_web_flow = account_entrypoints(YuanbaoDriver.provider_name)
