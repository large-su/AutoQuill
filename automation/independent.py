"""独立创作与发布。每天只抽一次数量，各自的时段由可用分钟组成。"""

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
import random

from automation.model import DECOLLISION_MINUTES, INDEPENDENT_TASKS, job_key, parse_hhmm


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


def _minutes(day, cfg):
    for start, end in spans(day, cfg):
        for offset in range(int((end - start).total_seconds() // 60) + 1):
            yield start + timedelta(minutes=offset)


def _latest_slots(minutes, gap):
    """从后向前贪心保留可行下界，保证随机落点不会挤掉后面的名额。"""
    latest = []
    for minute in reversed(minutes):
        if not latest or minute + gap <= latest[-1]:
            latest.append(minute)
    return latest


def capacity(day, cfg, min_gap):
    minutes = list(_minutes(day, cfg))
    gap = timedelta(minutes=max(min_gap, DECOLLISION_MINUTES))
    return len(minutes), len(_latest_slots(minutes, gap))


def _spread(minutes, gap, count, rng):
    latest = _latest_slots(minutes, gap)
    n = min(count, len(latest))
    lower = 0
    for i in range(n):
        # 将有效分钟等分，空档不参与抽签。每次都保留之后若干篇的空间。
        reserve = bisect_right(minutes, latest[n - i - 1]) - 1
        left = min(reserve, max(lower, len(minutes) * i // n))
        right = min(reserve, max(left, len(minutes) * (i + 1) // n - 1))
        when = minutes[rng.randint(left, right)]
        yield when
        lower = bisect_left(minutes, when + gap)


def build_jobs(day, plan, schedule, counters, not_before, fingerprint):
    """先放发布时间，再在创作自己的时段内避让。两者无需配对。"""
    lanes = {task: [] for task in INDEPENDENT_TASKS}
    occupied = []
    used = {j.get("key") for j in schedule}
    for task, out in lanes.items():
        cfg = plan["tasks"][task]
        cap = daily_cap(day, plan, task)
        done = [j for j in schedule if j.get("type") == task
                and j.get("status") in ("done", "running") and not j.get("dry_run")]
        taken = max(len(done), int(counters.get(task) or 0))
        remaining = cap - taken
        if not cfg["enabled"] or remaining <= 0:
            continue
        gap = timedelta(minutes=max(DECOLLISION_MINUTES,
                                    cfg.get("min_gap_minutes") or plan["min_gap_minutes"]))
        earliest = not_before or datetime.fromisoformat(day)
        for job in done:
            stamp = job.get("finished_at") or job.get("started_at") or job.get("planned_at")
            try:
                earliest = max(earliest, datetime.fromisoformat(stamp) + gap)
            except (TypeError, ValueError):
                continue
        minutes = [m for m in _minutes(day, cfg) if m >= earliest]
        if occupied:
            minutes = [m for m in minutes if all(abs(m - t) >= timedelta(minutes=DECOLLISION_MINUTES)
                                               for t in occupied)]
        rng = random.Random(f"slots|{day}|{task}|{fingerprint}")
        seq = taken
        for when in _spread(minutes, gap, remaining, rng):
            while job_key(task, day, "slot", seq) in used:
                seq += 1
            occupied.append(when)
            out.append({"key": job_key(task, day, "slot", seq), "type": task,
                        "planned_at": when.isoformat(), "status": "planned", "units": 1,
                        "params": dict(cfg["params"]), "note": ""})
            seq += 1
        if len(out) < remaining:
            out.append({"key": job_key(task, day, "overflow"), "type": task,
                        "planned_at": "", "status": "skipped", "units": 0,
                        "params": dict(cfg["params"]),
                        "note": f"今日剩余时段与间隔只能再排 {len(out)} 篇，另有 {remaining - len(out)} 篇排不下"})
    return lanes
