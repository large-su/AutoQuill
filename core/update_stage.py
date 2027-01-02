# ============================================================
# core/update_stage.py — 一键更新的**状态落盘**（谁都能读，谁都别猜）
#
# 为什么单独一层：更新是「跨进程」的事——主程序下载、子进程换装、主程序下次
# 启动还要能知道上次成没成。三者之间**唯一的共享物就是这个文件**，
# 所以它必须是稳定的、可读的、坏不掉的（坏了就退回 idle，绝不让程序起不来）。
#
# 状态机：
#   idle → downloading → staged → applying → done
#                          ↑          ↓
#                        failed ←─────┘        （任何一步失败都落在 failed，附原因）
#
# 依赖方向：只依赖 core.paths 与 core.updater（都是 core 内部），不认识 webui。
# ============================================================

import json
import logging
from datetime import datetime
from pathlib import Path

from core import updater as _updater

log = logging.getLogger(__name__)

STAGE_IDLE = "idle"
STAGE_DOWNLOADING = "downloading"
STAGE_STAGED = "staged"          # 已下载并校验通过，即将自动安装或等待手动安装
STAGE_APPLYING = "applying"
STAGE_DONE = "done"
STAGE_FAILED = "failed"
SECURITY_BLOCKED = "security_blocked"
SECURITY_NOTICE = "Windows 安全防护曾拦截此安装包或主程序。请查看 Windows 安全中心的保护历史记录，保留隔离状态，暂勿重试此安装包。"

# 界面文案：状态 → 人话（UI 只渲染，不自己编）
STAGE_TEXT = {
    STAGE_IDLE: "未开始",
    STAGE_DOWNLOADING: "正在下载…",
    STAGE_STAGED: "已下载并校验通过，等待安装",
    STAGE_APPLYING: "正在安装并重启…",
    STAGE_DONE: "更新完成",
    STAGE_FAILED: "更新失败",
}

def stage_file() -> Path:
    return _updater.update_dir() / "stage.json"


def log_file() -> Path:
    return _updater.update_dir() / "apply.log"


def _now():
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def blank():
    return {"stage": STAGE_IDLE, "version": "", "current": "", "installer": "",
            "sha256": "", "sha_sources": [], "size": 0, "bytes": 0,
            "at": "", "updated_at": "", "error": "", "install_dir": "",
            "log": str(log_file()), "notes": "", "page_url": "", "attempts": 0,
            "host_pid": 0, "phase": "", "attempt_id": "",
            "installed_version": "", "restarted_pid": 0, "operation": "update",
            "auto_install": False}


def load() -> dict:
    """读状态；缺失/损坏一律回退 blank（坏文件绝不能让程序起不来）。"""
    from core.atomic_file import read_json_dict
    out = blank()
    try:
        raw = read_json_dict(stage_file(), strict=True)
    except (ValueError, OSError) as exc:
        log.warning("更新状态读取失败（按未开始处理）：%s", exc)
        return out
    # 仅接受约定的字段。PowerShell 写出的旧记录中，空值和数字字符串也可能出现。
    for key, default in out.items():
        value = raw.get(key)
        if type(default) is int and isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20:
            value = int(value)
        if isinstance(value, str) and "\x00" in value and key in ("installer", "install_dir", "log"):
            continue
        if type(value) is type(default):
            out[key] = value
        elif key == "operation" and key in raw:
            return blank()
    if out["stage"] not in STAGE_TEXT:
        out["stage"] = STAGE_IDLE
    # 旧版宿主只保存了本地化错误文本。
    if out["stage"] == STAGE_FAILED and out["phase"] in ("", "failed"):
        reason = out["error"].lower()
        if "病毒或潜在的垃圾软件" in reason or "virus or potentially unwanted software" in reason:
            out["phase"] = SECURITY_BLOCKED
    return out


def _confirmed_install(state, version):
    target = state["version"]
    if state["operation"] == "rollback":
        return target == version
    return state["operation"] == "update" and (target == version or _updater.is_newer(version, target))


def _starting_too_long(state):
    try:
        started = datetime.fromisoformat(state["updated_at"])
        return (datetime.now(started.tzinfo) - started).total_seconds() > 30
    except ValueError:
        return True


def reconcile(state, version, install_dir, host_alive):
    """只核对本机上次中断的更新。调用方先排除下载中、安装启动中和仍活跃的宿主。"""
    current = state["stage"]
    if host_alive or current not in (STAGE_DOWNLOADING, STAGE_STAGED, STAGE_APPLYING, STAGE_FAILED):
        return state
    if current == STAGE_FAILED and state["phase"] == SECURITY_BLOCKED:
        return state
    try:
        same = bool(install_dir and state["install_dir"]) and (
            Path(install_dir).resolve() == Path(state["install_dir"]).resolve())
    except (OSError, RuntimeError, ValueError):
        return state
    changes = {}
    if same and _confirmed_install(state, version):
        changes.update(stage=STAGE_DONE, phase="verified_existing", installed_version=version, error="")
    elif same and state["operation"] == "rollback" and current in (STAGE_DOWNLOADING, STAGE_STAGED):
        changes.update(stage=STAGE_FAILED, error="上次回退中断，请重新选择历史版本并确认回退")
    elif same and current == STAGE_DOWNLOADING:
        changes.update(stage=STAGE_FAILED, error="上次下载已中断，请重新下载更新")
    elif current == STAGE_APPLYING and (state["host_pid"] or _starting_too_long(state)):
        changes.update(stage=STAGE_FAILED, error="上次自动更新没有完成（换装进程可能被中断）。安装包已保留，可手动安装。")
    if not changes:
        return state
    # 宿主进程可能在检查存活期间刚写回结果，不能覆盖较新的安装记录。
    latest = load()
    if latest != state:
        return latest
    latest.update(changes)
    return latest if save(latest) else state


def save(state: dict, attempts=3) -> bool:
    """原子写状态。任何失败只记日志——更新状态写不进去不该影响主流程。

    ★ 真机踩到（2026-09-29）：临时文件用**固定名** .json.tmp 时，两个进程
      （主程序 + 换装子进程）同时写就会撞锁 → PermissionError → 状态写不进去。
      现在用进程唯一的临时名，并在被占用时退避重试。
    """
    payload = blank()
    payload.update(state or {})
    payload["updated_at"] = _now()
    if not payload.get("at"):
        payload["at"] = payload["updated_at"]
    from core.atomic_file import atomic_write_text
    try:
        return atomic_write_text(stage_file(), json.dumps(payload, ensure_ascii=False, indent=2),
                                 attempts=attempts)
    except Exception as exc:
        log.warning("更新状态写入失败：%s", exc)
        return False


def update(**changes) -> dict:
    """读-改-写（调用方不必自己 load）。"""
    state = load()
    state.update(changes)
    save(state)
    return state


def mark_failed(error, **changes) -> dict:
    return update(stage=STAGE_FAILED, error=str(error or "未知原因")[:400], **changes)


def staged_installer(version=""):
    """已暂存的安装包路径（校验通过才算）；不属于 staged 态返回 None。"""
    state = load()
    if state.get("stage") != STAGE_STAGED:
        return None
    path = Path(state.get("installer") or "")
    if not path.is_file():
        return None
    if version and str(state.get("version")) != str(version):
        return None
    return path


def clear_download_artifacts(keep_installer=True):
    """清掉 .part 等中间产物；keep_installer=False 时连安装包一起删。"""
    directory = _updater.update_dir()
    patterns = ["*.part"]
    if not keep_installer:
        patterns.append(f"{_updater.SETUP_PREFIX}*{_updater.SETUP_SUFFIX}")
    removed = []
    for pattern in patterns:
        try:
            for path in directory.glob(pattern):
                try:
                    path.unlink()
                    removed.append(path.name)
                except OSError:
                    pass
        except OSError:
            log.debug("清理更新临时文件失败：%s", pattern, exc_info=True)
    return removed


def tail_log(lines=20):
    """子进程 apply 日志的尾部（失败时给用户看原因）。"""
    from collections import deque
    path = Path(load().get("log") or log_file())
    if not path.exists():
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "".join(deque(f, maxlen=max(1, int(lines))))
    except OSError:
        return ""
