"""分别抽取创作和发布数量，在各自时段内按照库存共同排班。"""

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from functools import lru_cache
import random

from automation.model import (
    DECOLLISION_MINUTES, INDEPENDENT_TASKS, STATUS_PLANNED, STATUS_SKIPPED, TASK_TYPES,
    consumed_jobs, job_key, job_time, parse_hhmm,
    scheduled_job, slot_keys,
)

PUBLISH, WRITE = INDEPENDENT_TASKS
SEPARATION = timedelta(minutes=DECOLLISION_MINUTES)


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


def _gap(plan, task):
    return timedelta(minutes=max(DECOLLISION_MINUTES,
                                 plan["tasks"][task].get("min_gap_minutes") or plan["min_gap_minutes"]))


def _after_completed(plan, task, schedule):
    stamps = (job_time(job) for job in consumed_jobs(schedule, task))
    last = max((t for t in stamps if t and t.tzinfo is None), default=datetime.min)
    return last + _gap(plan, task)


def _available(day, plan, task, start):
    allowed = _minutes(tuple(spans(day, plan["tasks"][task])))
    return allowed[bisect_left(allowed, start):]


def build_jobs(day, plan, schedule, counters, not_before, fingerprint, stock=None, total=None):
    """先抽取各自偏好的时间，再联合校核。不能让随机抽中的发布先占满创作窗口。"""
    lanes = {task: [] for task in INDEPENDENT_TASKS}
    start = not_before or datetime.fromisoformat(day)
    for task, out in lanes.items():
        cfg = plan["tasks"][task]
        cap = daily_cap(day, plan, task)
        done = consumed_jobs(schedule, task)
        taken = max(len(done), int(counters.get(task) or 0))
        remaining = cap - taken
        if not cfg["enabled"] or remaining <= 0:
            continue
        minutes = _available(day, plan, task, max(start, _after_completed(plan, task, schedule)))
        rng = random.Random(f"slots|{day}|{task}|{fingerprint}")
        keys = slot_keys(day, task, schedule, taken)
        for when in _spread(minutes, _gap(plan, task), remaining, rng):
            out.append(scheduled_job(task, next(keys), when, cfg["params"]))
        if len(out) < remaining:
            note = f"今日剩余时段与间隔只能再排 {len(out)} 篇，另有 {remaining - len(out)} 篇排不下"
            out.append(scheduled_job(task, job_key(task, day, "overflow"), None, cfg["params"], note=note))
    coordinate(start, plan, schedule + lanes[WRITE] + lanes[PUBLISH], stock, total)
    return lanes


def recover_empty_slots(day, plan, data):
    """升级当天保留旧回执，只补老版本明确记录为空箱的自动发布。"""
    jobs = data["schedule"]
    cap = data["today_caps"][PUBLISH]
    done = max(len(consumed_jobs(jobs, PUBLISH)), int(data.get("counters", {}).get(PUBLISH) or 0))
    pending = sum(j.get("type") == PUBLISH and j.get("status") == STATUS_PLANNED
                  and not j.get("dry_run") for j in jobs)
    empty = sum(j.get("type") == PUBLISH and j.get("status") == STATUS_SKIPPED
                and not (j.get("manual") or j.get("dry_run") or j.get("no_retry"))
                and j.get("note") == "草稿箱里没有可发布的草稿" for j in jobs)
    keys = slot_keys(day, PUBLISH, jobs, done, kind="stock")
    for _ in range(min(empty, cap - done - pending)):
        jobs.append({"type": PUBLISH, "key": next(keys), "params": dict(plan["tasks"][PUBLISH]["params"]),
                     "status": STATUS_PLANNED, "units": 1, "planned_at": "", "stock_wait": True,
                     "note": "空箱未发布，保留当日名额"})


def _order(lanes, minutes, gaps, stock, room):
    """已写、已发数量相同时，若两类任务都有更早或相同的排法，放弃较晚的分支。

    先尽量发足，再尽量写足。搜索使用最早时间，只决定先后关系，实际时间仍随机分布。
    """
    goal_p = min(len(lanes[PUBLISH]), stock + len(lanes[WRITE]))
    goal_w = min(len(lanes[WRITE]), max(0, room + goal_p))
    frontier = {}
    best = (0, 0)
    order = []
    path = []

    def visit(p, w, last_p, last_w):
        nonlocal best, order
        if (p, w) > best:
            best, order = (p, w), path.copy()
        if best == (goal_p, goal_w):
            return True
        seen = frontier.setdefault((p, w), [])
        if any(a <= last_p and b <= last_w for a, b in seen):
            return False
        seen[:] = [(a, b) for a, b in seen if a < last_p or b < last_w]
        seen.append((last_p, last_w))
        choices = []
        if p < goal_p and p < stock + w:
            choices.append((PUBLISH, p, last_p, last_w))
        if w < goal_w and w < room + p:
            choices.append((WRITE, w, last_w, last_p))
        for task, i, same, other in sorted(choices, key=lambda x: lanes[x[0]][x[1]][0]):
            target, job = lanes[task][i]
            lower = max(same + gaps[task], other + SEPARATION)
            if job.get("not_before"):
                lower = max(lower, datetime.fromisoformat(job["not_before"]))
            k = bisect_left(minutes[task], lower)
            if k == len(minutes[task]):
                continue
            when = minutes[task][k]
            path.append((task, job, target, when))
            state = (p + 1, w, when, last_w) if task == PUBLISH else (p, w + 1, last_p, when)
            if visit(*state):
                return True
            path.pop()
        return False

    visit(0, 0, datetime.min, datetime.min)
    return order


def _place(order, minutes, gaps):
    """倒推每班最迟时间，给最后一次发布留出位置，再从前往后尽量贴近随机落点。"""
    latest = {}
    following = datetime.max
    reserved = []
    for task, _, _, _ in reversed(order):
        end = min(following - SEPARATION, latest.get(task, datetime.max) - gaps[task])
        following = latest[task] = minutes[task][bisect_right(minutes[task], end) - 1]
        reserved.append(following)
    previous = datetime.min
    last = {}
    # 同一时间范围内，调换先后时尽量沿用原本分散的时间，避免每次写完都恰好隔 15 分钟发。
    targets = [target if target != datetime.max else earliest for _, _, target, earliest in order]
    if minutes[WRITE] == minutes[PUBLISH]:
        targets.sort()
    for (task, job, _, earliest), target in zip(order, targets):
        floor = max(earliest, previous + SEPARATION, last.get(task, datetime.min) + gaps[task])
        wanted = min(reserved.pop(), max(floor, target))
        previous = last[task] = minutes[task][bisect_left(minutes[task], wanted)]
        job["planned_at"] = previous.isoformat()
        if job.pop("stock_wait", False):
            job["note"] = "库存变化，已重新安排"


def coordinate(now, plan, schedule, stock, total=None, *, refresh=True):
    """协调未执行的正式任务。库存为当前可发稿，不重复扣减今天已发的稿件。"""
    if not active(plan):
        return
    if stock is None:
        # 没有库存读数的纯排班预览，双开时从空箱开始，单开时保持原有时段。
        if not all(plan["tasks"][t]["enabled"] for t in INDEPENDENT_TASKS):
            return
        stock = 0
    day = now.date().isoformat()
    room = plan["stock_limit"] - max(stock, total or 0)
    lanes = {PUBLISH: [], WRITE: []}
    occupied = []
    for job in schedule:
        if job.get("status") != STATUS_PLANNED or job.get("manual") or job.get("dry_run"):
            continue
        task = job["type"]
        when = datetime.fromisoformat(job["planned_at"]) if job.get("planned_at") else None
        if task in lanes and (when or job.get("stock_wait")):
            lanes[task].append((when or datetime.max, job))
        elif when and TASK_TYPES.get(task, {}).get("job_mode") != "fixed_daily":
            occupied.append(when)
    for lane in lanes.values():
        lane.sort(key=lambda pair: pair[0])
    # 已符合库存约束的时间轴保持不动。轮询、重启不能让到点的作业不断后移。
    pending = sorted(lanes[PUBLISH] + lanes[WRITE], key=lambda pair: pair[0])
    if not pending:
        return
    gaps = {t: _gap(plan, t) for t in lanes}
    start = {t: _after_completed(plan, t, schedule) for t in lanes}
    earliest = start.copy()
    balance, previous = 0, datetime.min
    for when, job in pending:
        task = job["type"]
        if when == datetime.max:
            if refresh or not next_allowed(day, plan["tasks"][task], now):
                break
            continue
        writing = task == WRITE
        if (when < earliest[task] or when - previous < SEPARATION or
                (balance >= room if writing else stock + balance <= 0)):
            break
        balance += 1 if writing else -1
        earliest[task] = when + gaps[task]
        previous = when
    else:
        return
    minutes = {}
    for task in lanes:
        available = _available(day, plan, task, max(now, start[task]))
        minutes[task] = (tuple(t for t in available if all(abs(t - o) >= SEPARATION for o in occupied))
                         if occupied else available)
    order = _order(lanes, minutes, gaps, stock, room)
    _place(order, minutes, gaps)
    for task, lane in lanes.items():
        placed = sum(item[0] == task for item in order)
        for _, job in lane[placed:]:
            if not next_allowed(day, plan["tasks"][task], now):
                job.update(status=STATUS_SKIPPED, note="可用时段已结束，今天不再补排")
                job.pop("stock_wait", None)
                continue
            note = ("等待可发布的草稿，限今日发布时段" if task == PUBLISH
                    else "等待库存空位或可用创作时段")
            job.update(planned_at="", stock_wait=True, note=note)
