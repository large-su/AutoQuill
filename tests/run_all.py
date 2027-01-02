"""本地和 CI 共用离线回归。浏览器实测由用例自身的显式开关控制。"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))


def isolated_suite():
    """在不含用户配置的副本中重新启动测试进程，导入模块之前即完成隔离。"""
    from tools.source_snapshot import tracked_snapshot
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AQ_", "AUTOQUILL_"))}
    env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    if os.environ.get("AQ_UI_TESTS") == "1":
        env["AQ_UI_TESTS"] = "1"
    with tempfile.TemporaryDirectory(prefix="autoquill-check-") as folder:
        root = Path(folder)
        tracked_snapshot(root, working=True)
        for key in ("APPDATA", "LOCALAPPDATA"):
            profile = root / "logs" / key
            profile.mkdir(parents=True)
            env[key] = str(profile)
        shutil.copyfile(root / "config/llm_providers.example.json", root / "config/llm_providers.json")
        return subprocess.call([sys.executable, "tests/run_all.py"], cwd=root, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--isolated", action="store_true", help="用临时副本和示例配置执行")
    parser.add_argument("--ui", action="store_true", help="包含本地 Edge 交互测试")
    args = parser.parse_args()
    if args.ui:
        os.environ["AQ_UI_TESTS"] = "1"
    if args.isolated:
        return isolated_suite()
    suite = unittest.defaultTestLoader.discover(start_dir=HERE, pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    summary = "共执行 %d 个用例，失败 %d，错误 %d" % (
        result.testsRun, len(result.failures), len(result.errors))
    sys.stderr.write(os.linesep + summary + os.linesep)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
