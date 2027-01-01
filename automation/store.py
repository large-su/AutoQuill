# -*- coding: utf-8 -*-
"""自动化模块的持久化：计划 / 当日排班 / 台账。

三条铁律：
  1. **宽容读**：文件缺失/损坏一律回退默认，绝不让用户改坏一个 JSON 就起不来；
  2. **原子写**：先写 .tmp 再 os.replace，避免断电/中途退出留下半截文件；
  3. **当日排班必须落盘**：重启后「今天的时间轴」要保持稳定（不能每次重排，
     否则用户看到的排班一直变，也无法解释「为什么现在跑」）。
"""

import copy
import json
import logging
import os
import threading
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from automation.model import normalize_plan
from core.atomic_file import atomic_write_text

log = logging.getLogger(__name__)

_CACHE_LOCK = threading.Lock()


def _file_fingerprint(path: Path):
    try:
        st = path.stat()
        return (str(path.resolve()), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path.resolve()), None, None)


def _state_dir() -> Path:
    """数据目录：源码态=项目根/data，安装版=%APPDATA%/AutoQuill/data。"""
    from core import paths
    d = Path(paths.data("data", "state", "automation"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def plan_file() -> Path:
    return _state_dir() / "plan.json"


def ledger_file() -> Path:
    return _state_dir() / "ledger.jsonl"


def day_file(day: str) -> Path:
    return _state_dir() / ("day_%s.json" % day)


def _atomic_write(path: Path, text: str, attempts: int = 3):
    """原子写：先写临时文件再替换；Windows 上偶发被句柄/杀软占用 → 退避重试。

    ★ 临时文件必须用每次写入唯一名（同进程的多个线程也可能并发）：
      固定名 `.tmp` 在「同一进程内两次写同一文件」或「两个进程同时写」时会撞锁，
      直接 `PermissionError` 把当日排班写丢。这是同一类问题的第三处
      （另两处在 core/progress.py 与 core/update_stage.py，已一并统一）。

    最终仍失败只告警不抛（当日排班/计划丢了可以重建，不该让自动化崩掉）。
    """
    try:
        atomic_write_text(path, text, attempts=attempts)
    except OSError as exc:
        log.warning("写入失败（%s）：%s", path.name, exc)


def load_plan() -> dict:
    """读计划（归一化后返回）。读取异常只告警回退，绝不写入缓存。"""
    with _CACHE_LOCK:
        path, mtime_ns, size = _file_fingerprint(plan_file())
        if mtime_ns is None:
            return normalize_plan({"schedule_mode": "independent"})
        try:
            plan = _read_plan(path, mtime_ns, size)
        except Exception as exc:      # noqa: BLE001
            log.warning("自动化计划读取失败，已回退默认：%s", exc)
            return normalize_plan({})
    return copy.deepcopy(plan)


@lru_cache(maxsize=1)
def _read_plan(path, mtime_ns, size):
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    return normalize_plan(raw)


def save_plan(plan: dict) -> dict:
    """写计划（先归一化再落盘，返回值即落盘内容）。"""
    plan = normalize_plan(plan)
    with _CACHE_LOCK:
        _atomic_write(plan_file(), json.dumps(plan, ensure_ascii=False, indent=2))
        _read_plan.cache_clear()
    return plan


def load_day(day: str) -> dict:
    """读当日排班（不存在返回空骨架）。"""
    path = day_file(day)
    if not path.exists():
        return {"date": day, "plan_hash": "", "schedule": [], "counters": {},
                "rescheduled": 0, "notes": []}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:          # noqa: BLE001
        log.warning("当日排班读取失败，按空骨架处理：%s", exc)
        return {"date": day, "plan_hash": "", "schedule": [], "counters": {},
                "rescheduled": 0, "notes": ["读取失败：" + str(exc)]}
    if (not isinstance(data, dict)
            or not isinstance(data.get("schedule", []), list)
            or not all(isinstance(job, dict) for job in data.get("schedule", []))
            or not isinstance(data.get("counters", {}), dict)
            or not isinstance(data.get("notes", []), list)):
        log.warning("当日排班字段类型无效，按空骨架处理：%s", path.name)
        return {"date": day, "plan_hash": "", "schedule": [], "counters": {},
                "rescheduled": 0, "notes": ["读取失败：排班字段类型无效"]}
    data.setdefault("schedule", [])
    data.setdefault("counters", {})
    data.setdefault("notes", [])
    return _recover_day_evidence(day, data)


def _recover_day_evidence(day, data):
    """Recover old duplicate slots without altering the append-only ledger.

    A completed publication may have been overwritten by later empty-draft
    attempts with the same key. Its success receipt remains authoritative.
    Duplicate rows are retained separately for inspection, never dispatched.
    """
    priority = {"done": 5, "running": 4, "needs_human": 3,
                "failed": 2, "skipped": 2, "planned": 1}
    unique, duplicates = {}, []
    for job in data["schedule"]:
        key = job.get("key")
        if not key or key not in unique:
            unique[key or id(job)] = job
            continue
        previous = unique[key]
        if priority.get(job.get("status"), 0) > priority.get(previous.get("status"), 0):
            duplicates.append(previous)
            unique[key] = job
        else:
            duplicates.append(job)
    data["schedule"] = list(unique.values())
    if duplicates:
        data.setdefault("recovered_duplicates", []).extend(duplicates)
    successes = {}
    for row in load_ledger(day):
        if row.get("status") == "done" and not row.get("dry_run"):
            successes[row.get("key")] = row
    for job in data["schedule"]:
        row = successes.get(job.get("key"))
        if row and not job.get("dry_run"):
            job["status"] = "done"
            for field in ("started_at", "finished_at"):
                if row.get(field):
                    job[field] = row[field]
            job["note"] = row.get("message") or job.get("note", "")
    return data


def save_day(day: str, data: dict):
    _atomic_write(day_file(day), json.dumps(data, ensure_ascii=False, indent=2))


def append_ledger(entry: dict):
    """台账追加一行（作业生命周期：计划/开始/结束/跳过/需要人工）。"""
    try:
        with _CACHE_LOCK:
            with open(ledger_file(), "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _read_ledger.cache_clear()
    except Exception as exc:          # noqa: BLE001
        log.warning("自动化台账写入失败（不影响执行）：%s", exc)



# 评论回复的运行统计不放这里：那份数据属于「评论回复」这个业务，
# 由 core.checkin 自己管（automation 只编排，不反向提供业务存储）。


def load_ledger(day: str = "", limit: int = 0) -> list:
    """读台账；给了 day 只返回该日期的记录。limit>0 时只取最后 N 条。

    读取异常（如临时文件锁）绝不缓存，避免后续读永久返回空台账。
    """
    with _CACHE_LOCK:
        path, mtime_ns, size = _file_fingerprint(ledger_file())
        if mtime_ns is None:
            return []
        try:
            rows = _read_ledger(path, mtime_ns, size)
        except (OSError, UnicodeError) as exc:
            log.warning("自动化台账读取失败：%s", exc)
            return []
    # Filter and slice the private rows before copying the caller's subset.
    if day:
        rows = [row for row in rows if str(row.get("day", "")) == day]
    return copy.deepcopy(rows[-limit:] if limit and limit > 0 else rows)


@lru_cache(maxsize=1)
def _read_ledger(path, mtime_ns, size):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def done_counts(day: str) -> dict:
    """当天各任务类型「已完成数量」——重启后续跑的依据（用户明确要求）。

    口径（2026-09-28 修订）：
      - **默认按台账累加**：台账是我们下达过什么指令、结果如何的审计记录；
      - **线上可核对的任务类型以线上为准**（publish_drafts）：
        台账里的「失败」并不意味着没发出去——误报会把它漏掉，于是规划器
        以为还差几篇、重复排班。计数合并只在 core.progress.merge_counts 一处，
        本函数不自己判断谁大谁小。

    ★ 这是「已完成数量」的**唯一出口**：planner / scheduler 只调它，
      不直接读台账、更不直接读页面（避免错误耦合）。
    """
    counts = {}
    for row in load_ledger(day):
        if row.get("status") != "done" or row.get("dry_run"):
            continue
        t = row.get("type")
        n = int(row.get("units") or 1)
        counts[t] = counts.get(t, 0) + n
    # 线上校核：只对「线上有等价物」的任务类型生效；读不到时原样返回台账数字
    try:
        from core import progress as _progress
        snap = _progress.load(day)
        if snap is not None:
            for t in list(counts) + list(_progress.SITE_COUNTED_TYPES):
                merged = _progress.merge_counts(t, counts.get(t, 0), snap, day=day)
                if merged:
                    counts[t] = merged
    except Exception as exc:              # noqa: BLE001 校核失败绝不能影响排班
        log.warning("进度校核参与计数失败（沿用台账数字）：%s", exc)
    return counts


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
