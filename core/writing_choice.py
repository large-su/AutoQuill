"""Draw one writing strategy and transport per story, without changing the global route."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
import random
import threading

from core import paths
from core.atomic_file import atomic_write_text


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
    with _lock:
        key = f"{strategy}/{channel}"
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        pool = state.get(key)
        if not isinstance(pool, list) or not pool or any(p not in pairs for p in pool):
            pool = pairs
            random.shuffle(pool)
        chosen = pool.pop()
        state[key] = pool
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(state))
        return tuple(chosen)


@contextmanager
def strategy_scope(strategy):
    token = _strategy.set(strategy)
    try:
        yield
    finally:
        _strategy.reset(token)


def current_strategy():
    """Called once on entry to the studio, including fixed-channel batch workers."""
    import config
    from core.llm_route import current_route
    return _strategy.get() or draw(config.WRITING_STRATEGY, current_route())[0]
