"""同目录写完并同步后再替换旧文件。锁和读改写事务由持有状态的模块负责。"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import time


def _replace(source, target):
    """Windows 的短暂占用只重试替换。写入内容、回调和 fsync 都不会重复。"""
    for wait in (0.01, 0.03, 0.06, 0.12, None):
        try:
            os.replace(source, target)
            return
        except OSError as exc:
            if wait is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(wait)


@contextmanager
def _atomic_writer(path, binary):
    """一次原子替换。写入者失败或被取消时，保留原件并清理本次独有的临时文件。"""
    path = Path(path)
    stream = tempfile.NamedTemporaryFile(
        mode="wb" if binary else "w", encoding=None if binary else "utf-8", dir=path.parent,
        prefix=path.name + ".", suffix=".tmp", delete=False)
    try:
        with stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        _replace(stream.name, path)
    finally:
        try:
            Path(stream.name).unlink(missing_ok=True)
        except OSError:
            pass


def atomic_text_writer(path):
    return _atomic_writer(path, binary=False)


def atomic_binary_writer(path):
    return _atomic_writer(path, binary=True)


def atomic_write_text(path, text, *, attempts=3):
    """只对可重放的字符串重试，避免再次执行调用方提供的写操作。"""
    attempts = max(1, int(attempts))
    for attempt in range(attempts):
        try:
            with atomic_text_writer(path) as stream:
                stream.write(text)
            return True
        except OSError:
            if attempt + 1 == attempts:
                raise
            time.sleep(0.2 * (2 ** attempt))


def atomic_write_json(path, value, *, indent=2, **options):
    """常用的 UTF-8 JSON 文件。保留调用方的缩进和序列化约定。"""
    with atomic_text_writer(path) as stream:
        json.dump(value, stream, ensure_ascii=False, indent=indent, **options)


def read_json_dict(path, *, strict=False):
    """文件缺失按首次运行处理。读改写用 strict，不能把损坏或无权限的原件当成空白。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("应为 JSON 对象")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}
