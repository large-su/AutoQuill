"""后台子进程、故障截图与命令行进度显示。"""

import os
import sys
import subprocess
import logging
from datetime import datetime

log = logging.getLogger(__name__)


def run_process_silent(args, timeout=15, **kwargs):
    """无控制台弹窗运行外部命令（PowerShell/taskkill 等）。

    不带 CREATE_NO_WINDOW 时，subprocess 会为每个控制台程序弹出
    一闪而过的黑色终端框——运行链路里多次调用 = 多次闪框
    （打开软件/跑链路时最常见的「黑框一闪」来源）。
    返回 subprocess.CompletedProcess（同 subprocess.run）。
    """
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    startupinfo = None
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0  # SW_HIDE
    return subprocess.run(args, capture_output=True, timeout=timeout,
                          creationflags=flags, startupinfo=startupinfo,
                          **kwargs)


def take_screenshot(name="debug"):
    """保存全屏截图到 screenshots/ 目录（PowerShell，无第三方依赖）。"""
    from core.paths import data, sanitize_filename
    try:
        os.makedirs(data("screenshots"), exist_ok=True)
    except OSError as exc:
        log.warning("无法创建截图目录：%s", exc)
        return
    fn = data("screenshots", f"{sanitize_filename(name)}_{datetime.now():%H%M%S}.png").replace("'", "''")
    ps = (
        "Add-Type -A System.Windows.Forms,System.Drawing;"
        "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds;"
        f"$img=New-Object System.Drawing.Bitmap($b.Width,$b.Height);"
        "$g=[System.Drawing.Graphics]::FromImage($img);"
        "$g.CopyFromScreen(0,0,0,0,$b.Size);"
        f"$img.Save('{fn}');"
    )
    try:
        run_process_silent(['powershell', '-EP', 'Bypass', '-C', ps])
    except Exception as e:
        log.warning("截图失败：%s", e)


_progress_lines_count = [0]
TITLE_DISPLAY_LEN = 10


def _enable_ansi_windows():
    """Windows 终端启用 ANSI 转义码支持"""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        kernel32.GetConsoleMode(handle, ctypes.byref(mode))
        kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def progress_stage(status):
    """终端表格和简易显示共用一次状态识别。"""
    if "✓" in status or "完成" in status:
        return "完成"
    if "❌" in status or "失败" in status or "超时" in status:
        return "失败"
    return next((name for name in ("大纲", "正文", "等待", "生成中") if name in status), "")


_PLAIN_ICONS = {"完成": "✓", "生成中": ">", "等待": "-", "失败": "x", "正文": ">", "大纲": ">"}


def print_progress(progress, total):
    """原地刷新命令行进度，首次绘制时才探测 Windows 控制台。"""
    if not _progress_lines_count[0] and os.name == "nt":
        _enable_ansi_windows()
    lines = [
        "  ┌───────────────────────────────────────────────┐",
        f"  │  并行生成进度 ({len(progress)}/{total})                          │",
        "  ├───────────────────────────────────────────────┤",
    ]
    for tid, p in sorted(progress.items()):
        chars, elapsed = p['chars'], p['elapsed']
        title = p['title']
        title_display = (title[:TITLE_DISPLAY_LEN] + ".." if len(title) > TITLE_DISPLAY_LEN
                         else title.ljust(TITLE_DISPLAY_LEN + 2))
        status_display = progress_stage(p['status']) or "失败"
        icon = _PLAIN_ICONS[status_display]
        elapsed_str = f"{elapsed:.0f}s" if elapsed > 0 else " --"
        chars_str = f"{chars}字" if chars > 0 else "  --"

        line = (f"  │ {icon} {tid}: {title_display} "
                f"{status_display:<4s} {chars_str:>7s} {elapsed_str:>5s} │")
        lines.append(line)

    lines.append("  └───────────────────────────────────────────────┘")

    prev_count = _progress_lines_count[0]
    if prev_count > 0:
        sys.stdout.write(f"\033[{prev_count}A\033[G")

    output_clean = '\n'.join(line + '\033[K' for line in lines)
    sys.stdout.write(output_clean + '\n')
    sys.stdout.flush()

    _progress_lines_count[0] = len(lines)


def reset_progress():
    """重置进度面板行数计数器"""
    _progress_lines_count[0] = 0
