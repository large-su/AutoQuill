"""兼容旧工作台的导入路径。浏览器作业只在 workflows.browser_tasks 中登记。"""

from workflows.browser_tasks import (
    _ADMISSION_LOCK, _LOGIN, _ACCOUNT_CHECK, _DASH_REFRESH, _DASH_OFFICIAL, _DASH_DEL, _DRAFTS_REFRESH,
    _DRAFTS_DEL, _RELAY_PREPARE, _RELAY_SAVE, _ZHIHU_LOGIN_STALE, _TASK_LABELS, browser_busy,
    busy_message, try_acquire_browser_task, release_browser_task, runner_active, mark_zhihu_login_stale,
    clear_zhihu_login_stale, zhihu_login_stale,
)

__all__ = [
    "_ADMISSION_LOCK", "_LOGIN", "_ACCOUNT_CHECK", "_DASH_REFRESH", "_DASH_OFFICIAL", "_DASH_DEL",
    "_DRAFTS_REFRESH", "_DRAFTS_DEL", "_RELAY_PREPARE", "_RELAY_SAVE", "_ZHIHU_LOGIN_STALE",
    "_TASK_LABELS", "browser_busy", "busy_message", "try_acquire_browser_task", "release_browser_task",
    "runner_active", "mark_zhihu_login_stale", "clear_zhihu_login_stale", "zhihu_login_stale",
]
