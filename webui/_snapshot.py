"""快照数据层公共工具（已发布内容看板 / 草稿箱素材共用）。

统一：快照文件发现、读取、坏文件回退、元信息组装。
各业务模块保留：行归一化（coerce_row）、质量判定（quality_of）、筛选与统计。
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import tempfile
import threading
from collections import OrderedDict
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable

log = logging.getLogger(__name__)

_CACHE_LOCK = threading.Lock()
_FILE_CACHE = OrderedDict()


def invalidate(path):
    resolved = str(Path(path).resolve())
    with _CACHE_LOCK:
        for key in list(_FILE_CACHE):
            if key[0] == resolved:
                del _FILE_CACHE[key]
        _select.cache_clear()


def _scan(root, pattern):
    files = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if (entry.is_symlink() or not fnmatch.fnmatch(entry.name, pattern)
                        or not entry.is_file(follow_symlinks=False)):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                # Keep the original float for generated_at. Converting ns back
                # to float can round the displayed timestamp by a microsecond.
                files.append((entry.path, st.st_mtime_ns, st.st_size, st.st_mtime))
    except FileNotFoundError:
        pass
    return tuple(sorted(files, key=lambda item: item[1], reverse=True))


def latest_file(data_dir: Path, pattern: str) -> Path | None:
    """返回匹配 pattern 的最新文件（按修改时间），无则 None。"""
    files = _scan(data_dir.resolve(), pattern)
    return Path(files[0][0]) if files else None


def prune_rows(data_dir: Path, pattern: str, key: str, values) -> int:
    """从最新快照里剔除主键命中 values 的行（本地即时同步用，2026-09-19）。

    场景：在知乎上删掉已发布回答/草稿后，本地快照必须同步剔除，用户不必
    再整页重抓一次。返回剔除行数；快照缺失/读取或写回失败返回 0（只记日志，
    由调用方决定是否兜底重抓）。"""
    path = latest_file(data_dir, pattern)
    if not path:
        return 0
    root_resolved = data_dir.resolve()
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(root_resolved):
            log.warning("快照路径越界或为符号链接，已拒绝写回：%s", path)
            return 0
    except OSError as exc:
        log.warning("快照路径校验失败，无法本地剔除：%s", exc)
        return 0
    want = {str(v) for v in values if v not in (None, "")}
    if not want:
        return 0
    try:
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
    except Exception as exc:      # noqa: BLE001
        log.warning("快照读取失败，无法本地剔除：%s", exc)
        return 0
    if not isinstance(rows, list):
        return 0
    keep = [r for r in rows
            if not (isinstance(r, dict) and str(r.get(key)) in want)]
    removed = len(rows) - len(keep)
    if removed <= 0:
        return 0
    tmp = None
    try:
        # 写入失败时保留原快照；直接截断原文件会使下一次读取丢失所有行。
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                         dir=path.parent, suffix=".tmp",
                                         delete=False) as f:
            tmp = Path(f.name)
            json.dump(keep, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        invalidate(path)
    except Exception as exc:      # noqa: BLE001
        log.warning("快照写回失败（本地剔除未生效）：%s", exc)
        return 0
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    log.info("快照本地剔除 %d 行（%s，主键 %s）", removed, path.name, key)
    return removed


def load_snapshot(data_dir: Path, pattern: str,
                  coerce_row: Callable[[dict], dict | None],
                  id_keys: Iterable[str],
                  quality_of: Callable[[list], int] | None = None,
                  minimal_ratio: float = 0.05, *, cache_day=None, with_fingerprint=False):
    """读取看板/草稿箱快照，带「坏数据回退」：

    - 按修改时间从新到旧遍历；
    - 行通过 coerce_row 归一，主键缺失的行丢弃（id_keys 任中其一存在即可）；
    - 优先返回最新且质量达标（>= 全部快照最大质量 * minimal_ratio）的文件；
      全部异常（读取失败/为空/质量为 0）时回退到最近一份有内容的文件。

    coerce_row: 单行 → 归一化 dict；quality_of: rows → 质量分（默认行数）。
    返回 {rows, total, generated_at, source_file}。
    """
    root = str(data_dir.resolve())
    with _CACHE_LOCK:
        files = _scan(root, pattern)
        selected, rows = _select(root, pattern, files, coerce_row, tuple(id_keys),
                                 quality_of or len, minimal_ratio, cache_day)
    result = {
        "rows": [dict(r) for r in rows],
        "total": len(rows),
        "generated_at": datetime.fromtimestamp(selected[3]).isoformat() if selected else None,
        "source_file": selected[0] if selected else None,
    }
    # Pass on the exact stat used for selection. A second stat could label
    # old rows with the fingerprint of a concurrently replaced file.
    return (result, selected and selected[:3]) if with_fingerprint else result


@lru_cache(maxsize=16)
def _select(root, pattern, files, coerce_row, id_keys, quality_of, minimal_ratio, cache_day):
    loaded = []
    for fingerprint in files:
        if not fingerprint[2]:
            continue
        file_key = (*fingerprint[:3], coerce_row, id_keys, quality_of, cache_day)
        if file_key in _FILE_CACHE:
            _FILE_CACHE.move_to_end(file_key)
            rows, score = _FILE_CACHE[file_key]
            loaded.append((fingerprint, rows, score))
            continue
        path = Path(fingerprint[0])
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as exc:
            log.warning("快照读取失败 %s：%s", path.name, exc)
            continue
        if not isinstance(raw, list):
            log.warning("快照格式无效 %s：根节点必须是数组", path.name)
            continue
        rows = []
        for r in raw:
            if not isinstance(r, dict) or not any(r.get(k) for k in id_keys):
                continue
            try:
                row = coerce_row(r)
            except Exception:
                continue
            if row:
                rows.append(row)
        try:
            score = quality_of(rows)
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("快照字段无效 %s：%s", path.name, exc)
            continue
        rows = tuple(rows)
        _FILE_CACHE[file_key] = (rows, score)
        if len(_FILE_CACHE) > 256:
            _FILE_CACHE.popitem(last=False)
        loaded.append((fingerprint, rows, score))
    if not loaded:
        return None, ()
    threshold = max(score for _, _, score in loaded) * minimal_ratio
    return next(((fp, rows) for fp, rows, score in loaded if score >= threshold),
                loaded[0][:2])
