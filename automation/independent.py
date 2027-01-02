"""独立创作与发布。每天只抽一次数量，各自的时段由可用分钟组成。"""

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from functools import lru_cache
import random

from automation.model import (
    DECOLLISION_MINUTES, INDEPENDENT_TASKS, consumed_jobs, job_key, job_time, parse_hhmm,
    scheduled_job, slot_keys,
)


def active(plan, task=None):
    return ((plan or {}).get("schedule_mode") == "independent"
            and (task is None or task in INDEPENDENT_TASKS))


def daily_cap(day, plan, task):
    cfg = plan.get("tasks", {}).get(task) or {}
    high = int(cfg.get("daily_cap") or 0)
    if not active(plan, task):
        return high
    low = cfg.get("daily_min", high)
    if high == low:
        return high
    # 不使用整个计划指纹。调整时段、另一任务或库存不会改变当天抽到的数量。
    return random.Random(f"quota|{day}|{task}|{low}|{high}").randint(low, high)


def spans(day, cfg):
    date = datetime.fromisoformat(day).date()
    for window in cfg.get("windows", ()):
        start = datetime.combine(date, parse_hhmm(window["start"]))
        end = datetime.combine(date, parse_hhmm(window["end"])).replace(second=59, microsecond=999999)
        yield start, end


def next_allowed(day, cfg, when):
    """不早于 when 的第一个合法时刻，不跨天补作业。"""
    for start, end in spans(day, cfg):
        if when <= end:
            return max(start, when)
    return None


def in_window(now, cfg):
    return next_allowed(now.date().isoformat(), cfg, now) == now


@lru_cache(maxsize=8)
def _minutes(windows):
    """同一天的窗口可供状态轮询与重新排班共用，返回不可变的有效分钟。"""
    minute = timedelta(minutes=1)
    return tuple(start + i * minute for start, end in windows for i in range((end - start) // minute + 1))


def _latest_slots(minutes, gap):
    """从后向前预留最晚可选的位置，不让随机落点挤掉之后的名额。"""
    latest = []
    i = len(minutes) - 1
    while i >= 0:
        latest.append(i)
        i = bisect_right(minutes, minutes[i] - gap, 0, i) - 1
    return latest


def capacity(day, cfg, min_gap):
    minutes = _minutes(tuple(spans(day, cfg)))
    gap = timedelta(minutes=max(min_gap, DECOLLISION_MINUTES))
    return len(minutes), len(_latest_slots(minutes, gap))


def _spread(minutes, gap, count, rng):
    latest = _latest_slots(minutes, gap)
    n = min(count, len(latest))
    lower = 0
    for i in range(n):
        # 将有效分钟等分，空档不参与抽签。每次都保留之后若干篇的空间。
        reserve = latest[n - i - 1]
        left = min(reserve, max(lower, len(minutes) * i // n))
        right = min(reserve, max(left, len(minutes) * (i + 1) // n - 1))
        when = minutes[rng.randint(left, right)]
        yield when
        lower = bisect_left(minutes, when + gap)


def build_jobs(day, plan, schedule, counters, not_before, fingerprint):
    """先放发布时间，再在创作自己的时段内避让。两者无需配对。"""
    lanes = {task: [] for task in INDEPENDENT_TASKS}
    occupied = []
    separation = timedelta(minutes=DECOLLISION_MINUTES)
    for task, out in lanes.items():
        cfg = plan["tasks"][task]
        cap = daily_cap(day, plan, task)
        done = consumed_jobs(schedule, task)
        taken = max(len(done), int(counters.get(task) or 0))
        remaining = cap - taken
        if not cfg["enabled"] or remaining <= 0:
            continue
        gap = timedelta(minutes=max(DECOLLISION_MINUTES,
                                    cfg.get("min_gap_minutes") or plan["min_gap_minutes"]))
        earliest = not_before or datetime.fromisoformat(day)
        for job in done:
            stamp = job_time(job)
            if stamp and stamp.tzinfo is None:
                earliest = max(earliest, stamp + gap)
        allowed = _minutes(tuple(spans(day, cfg)))
        minutes = list(allowed[bisect_left(allowed, earliest):])
        for other in occupied:
            # 严格小于避让间隔的分钟才移除，两端恰好足够的时刻仍可用。
            left = bisect_right(minutes, other - separation)
            right = bisect_left(minutes, other + separation)
            del minutes[left:right]
        rng = random.Random(f"slots|{day}|{task}|{fingerprint}")
        keys = slot_keys(day, task, schedule, taken)
        for when in _spread(minutes, gap, remaining, rng):
            occupied.append(when)
            out.append(scheduled_job(task, next(keys), when, cfg["params"]))
        if len(out) < remaining:
            note = f"今日剩余时段与间隔只能再排 {len(out)} 篇，另有 {remaining - len(out)} 篇排不下"
            out.append(scheduled_job(task, job_key(task, day, "overflow"), None, cfg["params"], note=note))
    return lanes
