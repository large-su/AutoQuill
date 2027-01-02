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

from automation.model import day_state, initial_plan, normalize_plan
from core.atomic_file import atomic_write_text
from core.jsonl import append_row, rows_from

log = logging.getLogger(__name__)

_CACHE_LOCK = threading.RLock()


def _file_fingerprint(path: Path):
    try:
        st = path.stat()
        return os.fspath(path.resolve()), (st.st_mtime_ns, st.st_size, st.st_ino)
    except FileNotFoundError:
        return os.fspath(path.resolve()), None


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
        return atomic_write_text(path, text, attempts=attempts)
    except OSError as exc:
        log.warning("写入失败（%s）：%s", path.name, exc)
        return False


def load_plan() -> dict:
    """读计划（归一化后返回）。读取异常只告警回退，绝不写入缓存。"""
    with _CACHE_LOCK:
        try:
            path, revision = _file_fingerprint(plan_file())
            if revision is None:
                return initial_plan()
            plan = _read_plan(path, revision)
        except Exception as exc:      # noqa: BLE001
            log.warning("自动化计划读取失败，已回退默认：%s", exc)
            return normalize_plan({})
    return copy.deepcopy(plan)


@lru_cache(maxsize=1)
def _read_plan(path, revision):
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


def set_enabled(enabled):
    """启停仅切换总开关，读改写期间不能覆盖用户刚保存的排班参数。"""
    with _CACHE_LOCK:
        plan = load_plan()
        plan["enabled"] = enabled
        return save_plan(plan)


def load_day(day: str) -> dict:
    """读当日排班（不存在返回空骨架）。"""
    path = day_file(day)
    if not path.exists():
        return day_state(day)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:          # noqa: BLE001
        log.warning("当日排班读取失败，按空骨架处理：%s", exc)
        return day_state(day, notes=["读取失败：" + str(exc)])
    if (not isinstance(data, dict)
            or not isinstance(data.get("schedule", []), list)
            or not all(isinstance(job, dict) for job in data.get("schedule", []))
            or not isinstance(data.get("counters", {}), dict)
            or not isinstance(data.get("notes", []), list)):
        log.warning("当日排班字段类型无效，按空骨架处理：%s", path.name)
        return day_state(day, notes=["读取失败：排班字段类型无效"])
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
        if row.get("key") and row.get("status") == "done" and not row.get("dry_run"):
            successes[row["key"]] = row
    for job in data["schedule"]:
        row = successes.get(job.get("key"))
        if row and row.get("type", job.get("type")) == job.get("type") and not job.get("dry_run"):
            job["status"] = "done"
            for field in ("started_at", "finished_at", "produced_qid"):
                if row.get(field):
                    job[field] = row[field]
            job["note"] = row.get("message") or job.get("note", "")
    return data


def save_day(day: str, data: dict):
    return _atomic_write(day_file(day), json.dumps(data, ensure_ascii=False, indent=2))


def append_ledger(entry: dict):
    """台账追加一行（作业生命周期：计划/开始/结束/跳过/需要人工）。"""
    try:
        with _CACHE_LOCK:
            append_row(ledger_file(), entry, sync=bool(entry.get("publication_pending")))
            _read_ledger.cache_clear()
    except Exception as exc:          # noqa: BLE001
        if entry.get("publication_pending"):
            raise OSError("无法保存发布记录，请在知乎核实结果并检查本地存储") from exc
        log.warning("自动化台账写入失败（不影响执行）：%s", exc)



# 评论回复的运行统计不放这里：那份数据属于「评论回复」这个业务，
# 由 core.checkin 自己管（automation 只编排，不反向提供业务存储）。


def load_ledger(day: str = "", limit: int = 0) -> list:
    """读台账；给了 day 只返回该日期的记录。limit>0 时只取最后 N 条。

    读取异常（如临时文件锁）绝不缓存，避免后续读永久返回空台账。
    """
    rows, by_day, _ = _ledger_data()
    if day:
        rows = by_day.get(day, [])
    return copy.deepcopy(rows[-limit:] if limit and limit > 0 else rows)


def _ledger_data(*, strict=False):
    with _CACHE_LOCK:
        try:
            path, revision = _file_fingerprint(ledger_file())
            if revision is not None:
                return _read_ledger(path, revision)
        except (OSError, UnicodeError) as exc:
            if strict:
                raise RuntimeError("暂时无法读取自动化台账核对上次发布，未点击发布") from exc
            log.warning("自动化台账读取失败：%s", exc)
    return [], {}, {}


@lru_cache(maxsize=1)
def _read_ledger(path, revision):
    """一个文件版本只扫描一次，同时索引日期和未核销的提交。旧台账没有标记，不受影响。"""
    rows, by_day, pending = [], {}, {}
    with open(path, "rb") as stream:
        for row in rows_from(stream):
            rows.append(row)
            by_day.setdefault(str(row.get("day", "")), []).append(row)
            if row.get("type") != "publish_drafts" or row.get("dry_run"):
                continue
            # 同一排班键可能在改计划后复用，只有本次提交的终态能解除对应保护。
            attempt = (str(row.get("key")), str(row.get("started_at")))
            mark = row.get("publication_pending")
            if isinstance(mark, dict) and mark.get("qid") and mark.get("fingerprint"):
                pending[attempt] = mark
            elif row.get("status") == "done" or row.get("publication_rejected"):
                pending.pop(attempt, None)
    return rows, by_day, pending


def pending_publications(account):
    """只跳过当前账号仍待确认的同题同文，不阻塞其它库存或用户在站内自行处理。"""
    pending = {}
    for mark in _ledger_data(strict=True)[2].values():
        if account and mark.get("account") and mark["account"] != account:
            continue
        pending.setdefault(str(mark["qid"]), set()).add(str(mark["fingerprint"]))
    return pending


def draft_inventory(day, day_data):
    """返回可自动发布篇数和占用的总库位。草稿箱总数不能直接当作可发稿数。"""
    from core import evolution, progress

    missing = day_data.get("missing_drafts") or {}
    drafts = [(qid, digest, saved) for qid, digest, saved in evolution.pending_writing_inventory()
              if missing.get(qid) != digest]
    try:
        pending = pending_publications("") if drafts else {}
    except RuntimeError:
        # 台账暂时不可读时先保留名额。实际发布还会按站点当前账号再次核对。
        return 0, len(drafts)
    eligible = sum(digest not in pending.get(qid, ()) for qid, digest, _ in drafts)
    snap = progress.load(day)
    at, total = "", len(drafts)
    if snap and snap.extra.get("draft_count_known", snap.drafts_pending > 0):
        at, total = snap.at, snap.drafts_pending
    full = day_data.get("stock_full") or {}
    if full.get("at", "") > at:
        at, total = full["at"], full["count"]
    if at:
        # 校核是在发布前完成的，只更新此后新增和实际发出的篇数。新稿可能由用户手动启动创作。
        completed = [j for j in day_data.get("schedule", ()) if j.get("status") == "done"
                     and not j.get("dry_run") and (j.get("finished_at") or "") > at]
        added = {qid for qid, _, saved in drafts if saved[:19] > at}
        added.update(j["produced_qid"] for j in completed if j.get("produced_qid"))
        total += len(added) - sum(j.get("type") == "publish_drafts" for j in completed)
        total = max(0, total)
    return min(eligible, total), total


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
        try:
            n = max(1, int(row.get("units") or 1))
        except (TypeError, ValueError, OverflowError):
            n = 1  # 旧台账缺少有效单位时仍算一笔已完成回执。
        counts[t] = counts.get(t, 0) + n
    # 线上校核：只对「线上有等价物」的任务类型生效；读不到时原样返回台账数字
    try:
        from core import progress as _progress
        snap = _progress.load(day)
        if snap is not None:
            for t in counts.keys() | set(_progress.SITE_COUNTED_TYPES):
                merged = _progress.merge_counts(t, counts.get(t, 0), snap, day=day)
                if merged:
                    counts[t] = merged
    except Exception as exc:              # noqa: BLE001 校核失败绝不能影响排班
        log.warning("进度校核参与计数失败（沿用台账数字）：%s", exc)
    return counts


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
