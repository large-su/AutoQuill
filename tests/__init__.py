"""离线测试的本地环境隔离。"""
from contextlib import contextmanager
import os


@contextmanager
def isolated_data_dir(directory):
    # Windows 下整体 clear / update os.environ 会令子进程丢失原值为空的变量。
    old = os.environ.get("AQ_DATA_DIR")
    os.environ["AQ_DATA_DIR"] = os.fspath(directory)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("AQ_DATA_DIR", None)
        else:
            os.environ["AQ_DATA_DIR"] = old
