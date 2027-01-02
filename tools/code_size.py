"""比较两个本地 Git 版本的主体规模，不检出文件，也不读取运行目录。"""

import argparse
import ast
from collections import Counter
from io import BytesIO
from pathlib import Path, PurePosixPath
import subprocess
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
EXTENSIONS = {".py", ".js", ".css", ".html"}
DECISIONS = (ast.If, ast.IfExp, ast.For, ast.While, ast.BoolOp, ast.ExceptHandler)
RUNTIME_TOOLS = {
    "tools/launcher.py", "tools/ai_flavor_check.py", "tools/story_plots.py",
    "tools/apply_update.py", "core/update_host.ps1",
}


def measure(ref):
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", ref + "^{tree}"], cwd=ROOT).strip().decode()
    archive = subprocess.check_output(["git", "archive", "--format=zip", commit], cwd=ROOT)
    stats = Counter()
    with ZipFile(BytesIO(archive)) as files:
        for name in files.namelist():
            path = PurePosixPath(name)
            if name in RUNTIME_TOOLS:
                stats["运行入口与辅助工具行数"] += len(files.read(name).decode("utf-8-sig").splitlines())
                continue
            if path.suffix not in EXTENSIONS or path.parts[0] in {"tests", "tools", "docs"}:
                continue
            text = files.read(name).decode("utf-8-sig")
            lines = text.splitlines()
            stats["主体文件"] += 1
            stats["主体行数"] += len(lines)
            stats["非空行"] += sum(bool(line.strip()) for line in lines)
            if path.suffix == ".py":
                for node in ast.walk(ast.parse(text, filename=name)):
                    stats["Python 语句"] += isinstance(node, ast.stmt)
                    stats["分支与控制结构"] += isinstance(node, DECISIONS)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        stats["超过 100 行的 Python 函数"] += node.end_lineno - node.lineno >= 100
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", nargs="?", default="v7.3.1")
    parser.add_argument("after", nargs="?", default="HEAD")
    args = parser.parse_args()
    before, after = measure(args.before), measure(args.after)
    print(f"| 口径 | {args.before} | {args.after} | 增减 |")
    print("|---|---:|---:|---:|")
    for metric in before:
        a, b = before[metric], after[metric]
        print(f"| {metric} | {a:,} | {b:,} | {b-a:+,} |")


if __name__ == "__main__":
    main()
