"""手动和排班作业共享的浏览器占用状态。进程外互斥由浏览器数据目录租约负责。"""

import threading

# 已发布内容看板：后台刷新 / 从知乎删除任务状态（前端轮询）
# need_login：本任务发现知乎登录态失效（页面跳登录页）→ 前端提示重新登录；
# removed：删除成功后本地快照同步剔除的条数（2026-09-19 起删除即同步本地）。
_DASH_REFRESH = {"status": "idle", "progress": "", "count": 0, "pct": None,
                "error": "", "need_login": False}
_DASH_OFFICIAL = {"status": "idle"}
_DASH_DEL = {"status": "idle", "progress": "", "count": 0, "deleted": 0,
             "removed": 0, "error": "", "need_login": False}

# 草稿箱：后台刷新 / 批量删除任务状态
_DRAFTS_REFRESH = {"status": "idle", "progress": "", "count": 0, "pct": None,
                  "error": "", "need_login": False}
_DRAFTS_DEL = {"status": "idle", "progress": "", "count": 0, "deleted": 0,
               "removed": 0, "error": "", "need_login": False}

# 人工接力的浏览器作业。纯本地检查不会触碰这些状态。
_RELAY_PREPARE = {"status": "idle", "progress": "", "count": 0, "target": 0,
                  "error": "", "task_id": "", "conflict": False, "need_login": False}
_RELAY_SAVE = {"status": "idle", "progress": "", "count": 0, "target": 1,
               "error": "", "task_id": "", "conflict": False, "need_login": False}

# 查询、占用和状态迁移必须在一把锁内完成，避免两个 HTTP 线程都看见 idle。
_ADMISSION_LOCK = threading.RLock()
_LOGIN = {"status": "idle"}
_ACCOUNT_CHECK = {"status": "idle"}
# 仅获取 Cookie 和关键词搜索期间占位，HTTP 扫盘不占用浏览器。
_YANXUAN_SCAN = {"status": "idle"}

# 知乎登录态失效标记：抓取/删除链路发现页面跳登录页时置位，任一操作成功后清除。
# api_setup 的 /api/setup/status 会把它带给前端（首启引导据此提示重新登录）。
_ZHIHU_LOGIN_STALE = {"stale": False, "reason": ""}


def mark_zhihu_login_stale(reason=""):
    """标记知乎登录态失效（供前端提示重新登录）。"""
    _ZHIHU_LOGIN_STALE["stale"] = True
    _ZHIHU_LOGIN_STALE["reason"] = reason or ""


def clear_zhihu_login_stale():
    """清除失效标记（任一知乎操作成功后调用）。"""
    _ZHIHU_LOGIN_STALE["stale"] = False
    _ZHIHU_LOGIN_STALE["reason"] = ""


def zhihu_login_stale():
    """当前是否已知知乎登录态失效（含原因）。"""
    return dict(_ZHIHU_LOGIN_STALE)

_TASK_LABELS = (
    (_LOGIN, "登录引导"),
    (_ACCOUNT_CHECK, "账号检查"),
    (_YANXUAN_SCAN, "盐选扫盘"),
    (_DASH_REFRESH, "看板刷新"),
    (_DASH_OFFICIAL, "官方数据同步"),
    (_DASH_DEL, "看板删除"),
    (_DRAFTS_REFRESH, "草稿刷新"),
    (_DRAFTS_DEL, "草稿删除"),
    (_RELAY_PREPARE, "人工接力备料"),
    (_RELAY_SAVE, "人工接力写草稿"),
)


def browser_busy():
    """返回正在占用浏览器的任务名列表（全部任务共用 profile，必须互斥）。"""
    with _ADMISSION_LOCK:
        return [label for state, label in _TASK_LABELS if state["status"] == "running"]


def busy_message():
    """互斥拒绝时的提示；无占用返回 None。"""
    busy = browser_busy()
    return "「" + busy[0] + "」任务进行中，请完成后再试" if busy else None


def runner_active(runner):
    status = runner.status()
    return status.get("worker_alive") or status.get("state") in ("running", "stopping")


def try_acquire_browser_task(state_dict, *, initial_updates=None, runner=None):
    """原子取得浏览器任务席位。

    Profile lease 才是浏览器进程的最终保护，此处负责让 WebUI 在启动线程前
    给出一致的忙碌反馈。runner 以 duck typing 注入，避免 browser_tasks 与
    run_manager 的导入环。
    """
    with _ADMISSION_LOCK:
        busy = busy_message()
        if busy:
            return False, busy
        if state_dict.get("status") == "running":
            return False, "任务进行中，请稍后再试"
        active_runner = runner
        if active_runner is None:
            from workflows.runner import runner as active_runner
        if runner_active(active_runner):
            return False, "工作台任务进行中，请完成后再试"
        from web_drivers.browser_pool import profile_in_use
        if profile_in_use():
            return False, "浏览器正被登录引导或其它实例占用，请稍后再试"
        updates = dict(error="", need_login=False)
        if "conflict" in state_dict:
            updates["conflict"] = False
        updates.update(initial_updates or {})
        updates["status"] = "running"
        state_dict.update(updates)
        return True, ""


def release_browser_task(state_dict, *, status="done", updates=None):
    """结束接力作业，并在同一临界区发布终态。"""
    with _ADMISSION_LOCK:
        payload = dict(updates or {})
        status = payload.pop("status", status)
        state_dict.update(status=status, **payload)
        return dict(state_dict)
