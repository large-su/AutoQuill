"""程序资源只读，用户数据单独存放。源码、安装版和便携目录共用这一个入口。"""

import os
import re
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def _is_frozen():
    return bool(getattr(sys, "frozen", False))


def _program_root():
    """程序根：冻结态 = 打包程序文件目录（PyInstaller 6.x onedir 把
    代码与 datas 都放进 _internal/，sys._MEIPASS 指向它；兜底 exe 所在
    目录）；源码态 = 项目根。"""
    if _is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return meipass
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _legacy_root():
    """旧版解压目录（升级迁移数据源）：冻结态 = exe 所在目录——V3 解压包
    的 data/config 与启动器同级，V4 安装目录本身是全新的；源码态 = 项目根。"""
    if _is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return PROGRAM_ROOT


def _data_root():
    """数据根：AQ_DATA_DIR 环境变量 > 冻结态 %APPDATA%/AutoQuill >
    源码态项目根（开发零感知）。"""
    env = os.environ.get("AQ_DATA_DIR", "").strip()
    if env:
        return os.path.abspath(env)
    if _is_frozen():
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "AutoQuill")
    return _program_root()


PROGRAM_ROOT = _program_root()
DATA_ROOT = _data_root()


def program(*parts):
    """只读程序文件路径（打包进安装目录）。"""
    return os.path.join(PROGRAM_ROOT, *parts)


def data(*parts):
    """可写用户数据路径（源码态 = 项目根，冻结态 = %APPDATA%）。"""
    return os.path.join(DATA_ROOT, *parts)


def sanitize_filename(name):
    """用户文本（作者名等）→ 合法文件名：Windows 保留字符统一为 _。"""
    return re.sub(r'[\\/:*?"<>|]', "_", str(name))


def _copy_missing(src, dst):
    """在目标目录同一卷内准备副本。复制中断不会留下让下次启动误判为已完成的目录。"""
    if dst.exists() or not src.exists():
        return False
    if src.is_dir() and dst.resolve().is_relative_to(src.resolve()):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".migrate-", dir=dst.parent) as tmp:
        prepared = Path(tmp) / dst.name
        if src.is_dir():
            shutil.copytree(src, prepared)
        else:
            shutil.copy2(src, prepared)
        if dst.exists():
            return False
        try:
            prepared.rename(dst)
        except FileExistsError:  # 另一个启动进程已完成迁移
            return False
    return True


def ensure_provider_file():
    """仅新安装和便携模式使用示例初始化。旧版真实配置始终优先。"""
    if not _is_frozen() and "AQ_DATA_DIR" not in os.environ:
        return None
    dst = Path(data("config", "llm_providers.json"))
    if not dst.exists():
        legacy = Path(_legacy_root(), "config", dst.name)
        example = Path(program("config", "llm_providers.example.json"))
        _copy_missing(legacy if _is_frozen() and legacy.is_file() else example, dst)
    return str(dst) if dst.is_file() else None


def migrate_legacy_data():
    """从旧解压目录逐项迁移，从不覆盖当前数据。失败可重试。"""
    if DATA_ROOT == PROGRAM_ROOT:
        return {"migrated": False, "error": None}
    legacy = Path(_legacy_root())
    moved = False
    for rel in ("config/llm_providers.json", "config/browser_state.json", "config/webui_model.json",
                "data", "output", "logs"):
        try:
            moved |= _copy_missing(legacy / rel, Path(data(rel)))
            if rel == "config/llm_providers.json":
                ensure_provider_file()
        except OSError as exc:
            return {"migrated": moved, "error": f"{rel}: {exc}"}
    return {"migrated": moved, "error": None}
