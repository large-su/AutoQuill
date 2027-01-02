"""为本地文件的读改写操作提供进程间互斥。锁文件独立于被原子替换的数据。"""

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import time

if os.name == "nt":
    import msvcrt

    def _lock(stream, acquire):
        stream.seek(0)
        mode = msvcrt.LK_NBLCK if acquire else msvcrt.LK_UNLCK
        msvcrt.locking(stream.fileno(), mode, 1)
else:
    import fcntl

    def _lock(stream, acquire):
        mode = fcntl.LOCK_EX | fcntl.LOCK_NB if acquire else fcntl.LOCK_UN
        fcntl.flock(stream.fileno(), mode)


@contextmanager
def exclusive_file_lock(path, timeout_s=5.0):
    """取得锁后才能操作数据。超时或权限错误由调用方按业务处理。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as stream:
        if os.name == "nt" and stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                _lock(stream, True)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{path.stem} 跨进程锁超时") from exc
                time.sleep(0.02)
        try:
            yield
        finally:
            with suppress(OSError):
                _lock(stream, False)
