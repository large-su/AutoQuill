"""旧版脚本兼容入口。业务代码在 workflows.creator.zhihu_analytics。"""

from workflows.creator.zhihu_analytics import (
    load, merge_and_save, record_funnel_daily, fetch_with_browser, sync_with_browser,
    today_stats, sync_official_analytics,
)

__all__ = [
    "load", "merge_and_save", "record_funnel_daily", "fetch_with_browser", "sync_with_browser",
    "today_stats", "sync_official_analytics",
]
