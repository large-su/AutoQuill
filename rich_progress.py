"""命令行并行写作的可选 Rich 面板。未安装 Rich 时沿用纯文本显示。"""

from datetime import datetime
import logging

from desktop_utils import print_progress, progress_stage, reset_progress

try:
    from rich import box
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    _RICH_AVAILABLE = True
except ImportError:
    _RICH_AVAILABLE = False

log = logging.getLogger(__name__)

# 状态对应的图标、颜色和默认进度。流式生成的进度再根据当前字数更新。
_STATUS = {
    "完成": ("✓", "green", 1.0),
    "失败": ("✗", "red", 0.0),
    "大纲": ("◐", "yellow", 0.3),
    "正文": ("▶", "cyan", 0.1),
    "等待": ("○", "dim", 0.0),
    "生成中": ("●", "yellow", 0.08),
    "": ("●", "yellow", 0.15),
}


class RichProgressPanel:
    def __init__(self):
        self._live = None
        self._total = 0
        self._start_time = None

    def setup(self, total):
        if not _RICH_AVAILABLE:
            log.warning("rich 库未安装，回退到简易进度显示")
            return False
        self._total = total
        self._start_time = datetime.now()
        self._live = Live(self._build_table({}), console=Console(), refresh_per_second=4,
                          transient=False, vertical_overflow="visible")
        self._live.start()
        return True

    def render(self, progress, total=None):
        if self._live:
            if total is not None:
                self._total = total
            self._live.update(self._build_table(progress))

    def teardown(self):
        if self._live:
            self._live.stop()
            self._live = None

    def _header(self, finished, failed, active):
        elapsed = (datetime.now() - self._start_time).total_seconds() if self._start_time else 0
        header = Text()
        header.append("📝 ", style="bold")
        header.append("并行生成进度  ", style="bold white")
        header.append(f"{finished}/{self._total} 完成  ", style="cyan")
        header.append(f"⏱ {elapsed:.0f}s", style="dim")
        if active > 0:
            header.append(f"  |  {active} 个进行中", style="yellow")
        if failed:
            header.append(f"  |  {failed} 个失败", style="red")
        return Panel(header, box=box.ROUNDED, border_style="blue", padding=(0, 2))

    @staticmethod
    def _progress(stage, chars):
        icon, color, ratio = _STATUS[stage]
        if stage == "正文" and chars > 0:
            ratio = min(chars / 12000, 0.95)
        if stage == "生成中" and chars > 0:
            ratio = min(chars / 8000, 0.90)
        style = "bold " + color if stage in ("完成", "失败") else color
        label = "[dim]--[/]"
        if stage != "等待" and (chars or stage not in ("生成中", "")):
            tint = color if stage in ("正文", "生成中") else "dim"
            label = f"[{tint}]{chars}字[/]"
        filled = int(ratio * 8)
        bar = "█" * filled + "░" * (8 - filled)
        return f"[{style}]{icon}[/]", f"[{color}]{bar}[/] {label}"

    def _build_table(self, progress):
        table = Table(box=box.SIMPLE, header_style="bold dim", expand=True)
        table.add_column("#", width=4, justify="right")
        table.add_column("状态", width=6)
        table.add_column("标题", width=18)
        table.add_column("进度", width=12, justify="right")
        table.add_column("用时", width=6, justify="right")
        finished = failed = 0
        for tid, entry in sorted(progress.items()):
            stage = progress_stage(entry.get("status", "等待"))
            finished += stage in ("完成", "失败")
            failed += stage == "失败"
            icon, meter = self._progress(stage, entry.get("chars", 0))
            elapsed = entry.get("elapsed", 0)
            time_text = f"[dim]{elapsed:.0f}s[/]" if elapsed > 0 else "[dim]--[/]"
            table.add_row(str(tid), icon, Text(entry.get("title", "")[:16]), meter, time_text)
        return Group(self._header(finished, failed, len(progress) - finished), table)


def create_rich_progress(total):
    """返回绘制回调、收尾回调和当前面板。"""
    panel = RichProgressPanel()
    if not panel.setup(total):
        return print_progress, reset_progress, None
    return panel.render, panel.teardown, panel
