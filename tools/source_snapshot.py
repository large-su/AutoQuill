"""复制测试所需的工作区文件，避免把运行记录、登录态和密钥带进临时目录。"""

from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
_CONFIG = {"llm_providers.example.json", "model_pricing.json", "builtin_general_profile.json"}
_RUNTIME_DIRS = {"data", "output", "logs", "release", "build", "dist", "screenshots", ".venv"}


def tracked_snapshot(destination, *, working=False):
    """使用工作区内容。安装演练只取 Git 跟踪文件，全量回归还包含未忽略的新源码。"""
    args = ["git", "ls-files", "--cached", "-z"]
    if working:
        args += ["--others", "--exclude-standard"]
    names = subprocess.check_output(args, cwd=ROOT).decode("utf-8").split("\0")
    for name in sorted(set(names) | {"core/update_host.ps1"}):
        if not name or name.startswith("."):
            continue
        rel = Path(name)
        if rel.parts[0] in _RUNTIME_DIRS:
            continue
        if rel.parts[0] == "config" and rel.suffix != ".py" and rel.name not in _CONFIG:
            continue
        source = ROOT / rel
        if not source.is_file():
            continue
        if source.is_symlink() or not source.resolve().is_relative_to(ROOT):
            raise ValueError(f"测试快照禁止跟随外部文件或符号链接 {rel}")
        target = Path(destination) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
