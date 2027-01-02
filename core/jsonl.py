"""逐行读取本地台账。跳过单条损坏，不把权限等文件错误误报成空台账。"""

from itertools import chain
import json
import os
import threading
from pathlib import Path

from core.atomic_file import atomic_binary_writer

_WRITE_LOCK = threading.RLock()


def rows_from(lines, *, include_invalid=False):
    """默认只产出字典。审计时可用 None 统计无效行（含空行）。"""
    for line in lines:
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            item = None
        if isinstance(item, dict):
            yield item
        elif include_invalid:
            yield None


def iter_rows(path, *, include_invalid=False):
    """文件不存在按空处理。二进制逐行解码避免一条非法 UTF-8 损失整份历史。"""
    try:
        stream = Path(path).open("rb")
    except FileNotFoundError:
        return
    with stream:
        yield from rows_from(stream, include_invalid=include_invalid)


def append_rows(path, rows, *, compact=False, sync=False):
    """追加记录。即使历史末行缺换行或已损坏，也不会把新记录粘到上面。"""
    rows = iter(rows)
    first = next(rows, None)
    if first is None:
        return 0
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    options = {"separators": (",", ":")} if compact else {}
    with _WRITE_LOCK, path.open("a+b") as stream:
        prefix = b""
        if stream.tell():
            stream.seek(-1, 2)
            if stream.read(1) != b"\n":
                prefix = b"\n"
        for count, row in enumerate(chain((first,), rows), start=1):
            data = json.dumps(row, ensure_ascii=False, **options).encode("utf-8")
            stream.write(prefix + data + b"\n")
            prefix = b""
        if sync:
            stream.flush()
            os.fsync(stream.fileno())
    return count


def append_row(path, row, **options):
    return append_rows(path, (row,), **options)


def remove_rows(path, matches):
    """只移除明确命中的记录，其他内容按字节原样保留。内存只随命中行数增长。"""
    path = Path(path)
    with _WRITE_LOCK:
        removed = {i for i, row in enumerate(iter_rows(path, include_invalid=True))
                   if row is not None and matches(row)}
        if removed:
            with atomic_binary_writer(path) as out, path.open("rb") as source:
                for i, raw in enumerate(source):
                    if i not in removed:
                        out.write(raw)
    return len(removed)
