from web_drivers.account_status import account_entrypoints
from web_drivers.text_chat import ConfiguredTextChatDriver


class ChatGLMDriver(ConfiguredTextChatDriver):
    provider_name = "ChatGLM"
    input_selectors = ("textarea.scroll-display-none",)
    # Public page's sidebar and composer, checked 2026-11-04.
    new_chat_selectors = (".aside-subjects .new-session",)
    send_selectors = ("#search-input-box .enter:not(.searching) .enter-icon-container:not(.empty):not(.disable)",)
    # Official live chat chunk 8461 supplies these conversation nodes.
    reply_selectors = (".answer-content .markdown-body",)
    stop_selectors = ("#search-input-box .enter.searching .enter-icon-container",)
    thinking_selectors = (".advance-thinking",)
    done_selectors = (".interact .shim.copy.canuse",)
    copy_selectors = (".interact .shim.copy.canuse",)
    copy_owner_selector = ".answer"


web_llm_logged_in, login_web_flow = account_entrypoints(ChatGLMDriver.provider_name)
