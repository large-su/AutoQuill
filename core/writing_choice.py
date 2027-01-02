"""每篇文章独立确定策略与通道，轮换结果跨任务和进程保留。"""
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from pathlib import Path
import random
import threading

from core import paths
from core.atomic_file import atomic_write_json, read_json_dict
from core.file_lock import exclusive_file_lock


STRATEGIES = {
    "v701": "三选一开篇",
    "v710": "五项提纲",
    "v720": "单篇片段",
    "v730": "完整原文",
}
_strategy = ContextVar("writing_strategy", default=None)
_lock = threading.Lock()


def draw(strategy, channel):
    """Shuffle without replacement. Persist the remaining combinations across restarts."""
    choices = list(STRATEGIES) if strategy == "random" else [strategy]
    routes = ["api", "web"] if channel == "random" else [channel]
    if any(s not in STRATEGIES for s in choices) or any(r not in ("api", "web") for r in routes):
        raise ValueError("未知的创作策略或通道")
    if len(choices) == len(routes) == 1:
        return strategy, channel
    pairs = [[s, r] for s in choices for r in routes]
    path = Path(paths.data("data", "state", "writing_draws.json"))
    with _lock, exclusive_file_lock(path.with_suffix(".lock")):
        key = f"{strategy}/{channel}"
        try:
            state = read_json_dict(path, strict=True)
        except ValueError:
            logging.getLogger(__name__).warning("创作轮换文件格式异常，已保留原文件，本次临时随机选择")
            return tuple(random.choice(pairs))
        pool = state.get(key)
        if (not isinstance(pool, list) or not pool or len(pool) > len(pairs)
                or any(p not in pairs for p in pool) or len(set(map(tuple, pool))) != len(pool)):
            pool = pairs
            random.shuffle(pool)
        chosen = pool.pop()
        state[key] = pool
        atomic_write_json(path, state, indent=None)
        return tuple(chosen)


@contextmanager
def strategy_scope(strategy):
    token = _strategy.set(strategy)
    try:
        yield
    finally:
        _strategy.reset(token)


@contextmanager
def article_choice(strategy, channel="random", *, event=None):
    """每篇只抽一次，初稿和所有修订共享实际通道与策略。"""
    from core.llm_route import route_scope
    selected, route = draw(strategy, channel)
    with route_scope(route, event=event), strategy_scope(selected):
        yield selected, route


def current_strategy():
    """Called once on entry to the studio, including fixed-channel batch workers."""
    import config
    from core.llm_route import current_route
    strategy = _strategy.get() or config.WRITING_STRATEGY
    return strategy if strategy in STRATEGIES else draw(strategy, current_route())[0]
