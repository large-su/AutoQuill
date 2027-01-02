"""向本机各个控制台广播运行日志。进度只归属发出日志的任务。"""

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import queue
import threading
import time

MAX_PENDING_LINES = 2000
_QUEUE = queue.Queue(maxsize=MAX_PENDING_LINES)
_SUBSCRIBERS = set()
_SUBSCRIBERS_LOCK = threading.Lock()
_ACTIVE_RUN = ContextVar("log_capture_run", default=None)


def _put_latest(q, line):
    """Keep recent UI logs without blocking a workflow or growing indefinitely."""
    while True:
        try:
            q.put_nowait(line)
            return
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass


def subscribe():
    """Each open console owns its live queue; history is read from the log file."""
    q = queue.Queue(maxsize=MAX_PENDING_LINES)
    with _SUBSCRIBERS_LOCK:
        _SUBSCRIBERS.add(q)
    return q


def unsubscribe(q):
    with _SUBSCRIBERS_LOCK:
        _SUBSCRIBERS.discard(q)

_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"


class CaptureHandler(logging.Handler):
    """把日志 record 格式化为文本行放进 _QUEUE。"""

    def __init__(self, q=None):
        super().__init__(level=logging.INFO)
        self._queue = q if q is not None else _QUEUE
        self._broadcast = q is None

    def emit(self, record):
        try:
            control = _ACTIVE_RUN.get()
            if control is not None:
                control["last_log_ts"] = time.time()
            line = self.format(record)
            _put_latest(self._queue, line)
            if self._broadcast:
                with _SUBSCRIBERS_LOCK:
                    for q in _SUBSCRIBERS:
                        _put_latest(q, line)
        except Exception:
            pass


def install(q=None):
    """挂 CaptureHandler 到 root logger，返回 handler（uninstall 用）。

    顺带把 root level 放宽到 INFO（webui 需捕获 INFO 级日志；
    独立运行 webui 时 main.py 的 basicConfig 可能未生效）。
    """
    handler = CaptureHandler(q)
    handler.setFormatter(logging.Formatter(_FORMAT))
    root = logging.getLogger()
    if root.level > logging.INFO:
        root.setLevel(logging.INFO)
    root.addHandler(handler)
    return handler


def uninstall(handler):
    if handler is not None:
        logging.getLogger().removeHandler(handler)


@contextmanager
def capture(control=None):
    """控制台和直接执行的任务共用一个广播器，退出时解除本次绑定。"""
    root = logging.getLogger()
    previous_level = root.level
    installed = any(isinstance(h, CaptureHandler) and h._broadcast for h in root.handlers)
    handler = None if installed else install()
    token = _ACTIVE_RUN.set(control)
    try:
        if control is not None:
            control["last_log_ts"] = time.time()
        yield
    finally:
        _ACTIVE_RUN.reset(token)
        if handler is not None:
            uninstall(handler)
            if previous_level > logging.INFO and root.level == logging.INFO:
                root.setLevel(previous_level)


def drain(q=None):
    """取走队列里所有行（SSE 轮询用），返回 list[str]。"""
    q = q or _QUEUE
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out
