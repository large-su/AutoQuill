# -*- coding: utf-8 -*-
"""把计划展开成「今天的时间轴」。

用户口径对应到实现：
  - 配额可自由设置 → 每天按 daily_cap 生成作业；当天改配置会重排未执行部分；
  - **时间在时段内「铺开」**（2026-09-19 按用户口径重做）：把时段等分成 N 份，每份里
    随机取一点，再统一修复到「两两间隔 ≥ min_gap」；不是「间隔 1 小时随机一下、再累加
    随机一下」的随机游走——那样作业会挤在一天前段、后半天全空；
  - **数量上限是算出来的**：N 个作业之间只有 N-1 个间隔，所以时段 W 分钟内最多
    `floor(W / min_gap) + 1` 个（如 08:00–23:30 = 930 分钟、间隔 60 分钟 → 上限 16）；
    设多了不会硬排，而是按上限排 + 在时间轴上留一条「排不下」的说明；
  - 「当日完成即可」→ 不固定时间点，只在运行时段内铺开；
  - 随时可停、再开始时先看今天已做多少 → 排班按「已完成数量」扣减后生成（幂等键去重）；
  - 错过怎么办 → catch_up：none / same_day（默认，顺延到当天剩余时间）/ next_window。

★ 排班必须可复现：随机数种子 = (日期, 计划指纹, 任务类型)，所以重启后同一份配置
  得到同一条时间轴（用户看到的时间轴不会每次刷新都变），同时也让单测可断言。
"""

import hashlib
import heapq
import json
import random
from collections import Counter
from datetime import datetime, timedelta

from automation import independent
from automation.model import (
    DECOLLISION_MINUTES, INDEPENDENT_TASKS, OFFPEAK_PEAK_SLOTS, TASK_PRIORITY, TASK_TYPES,
    STATUS_DONE, STATUS_FAILED, STATUS_NEEDS_HUMAN, STATUS_PLANNED, STATUS_RUNNING, STATUS_SKIPPED,
    CONSUMED as _CONSUMED, consumed_jobs, day_state, job_key, job_time as _parse_job_time,
    parse_hhmm, retry_allowed, scheduled_job, slot_keys,
)

# 「错过」的宽限期（分钟）：刚过点的作业属于正常到期，直接执行；
# 只有超过这个时长还没执行（说明当时程序没在跑）才按 catch_up 策略处理。
CATCH_UP_GRACE_MINUTES = 10

# 先写后发：配对发布相对撰写的随机延迟区间（分钟）。
# 下限保证撰写有足够执行缓冲且严格先写后发；上限结合下一次撰写和时段终点
# 动态裁剪，并用分层打乱采样让同一天内每组写→发间隔有明显随机起伏。
PAIR_PUBLISH_DELAY_MINUTES = 25
PAIR_PUBLISH_MAX_DELAY_MINUTES = 150
PAIR_WAIT_NOTE = "先写后发：等待配对撰写完成"
PAIR_FAILED_SKIP_NOTE = "配对的撰写未产出新草稿，本次跳过（不动既有存稿）"


def plan_fingerprint(plan) -> str:
    """影响排班的字段指纹（变了就重排未执行部分）。"""
    tasks = dict(plan.get("tasks") or {})
    # v6.8 新增但默认关闭的接力备料不能改变旧计划的哈希，避免升级当天
    # 重排仍待执行的写作和发布作业。
    if not (tasks.get("prepare_relay") or {}).get("enabled"):
        tasks.pop("prepare_relay", None)
    key = {
        # 排班算法版本：算法改了要 +1，否则「今天已经排过」的旧时间轴不会被重排
        # （v2 = 2026-09-19 改成「时段内铺开」+ 上限公式；
        #   v3 = 2026-09-19 修「中途改计划从早上重铺 / 未来作业被凭空顺延」，
        #        并让新排班只落在「现在之后」；
        #   v4 = 重排不复用已消耗的槽位编号；按实际完成时间续排；
        #   v5 = 先写后发配对间隔按可用窗口大跨度随机化，消除每组等距感）
        "sched": 5,
        "window": plan.get("window"),
        "min_gap": plan.get("min_gap_minutes"),
        "gap_jitter": plan.get("gap_jitter_ratio"),
        "jitter": plan.get("jitter_minutes"),
        "catch_up": plan.get("catch_up"),
        "pair_write_publish": bool(plan.get("pair_write_publish", True)),
        "tasks": {t: {k: v for k, v in (cfg or {}).items() if k != "params"}
                  for t, cfg in tasks.items()},
        "params": {t: (cfg or {}).get("params") for t, cfg in tasks.items()},
    }
    # 默认模式沿用旧指纹，升级时保留当天已生成的随机时间轴。
    mode = plan.get("schedule_mode", "random")
    if mode != "random":
        key["schedule_mode"] = mode
    return hashlib.sha1(
        json.dumps(key, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]


def _window_bounds(day, plan, cfg):
    """返回 (窗口起点 datetime, 窗口终点 datetime)。"""
    if independent.active(plan) and cfg.get("windows"):
        spans = list(independent.spans(day, cfg))
        return spans[0][0], spans[-1][1]
    win = cfg.get("window") if isinstance(cfg.get("window"), dict) else None
    win = win or plan.get("window") or {}
    start_t = parse_hhmm(win.get("start"), parse_hhmm("08:00"))
    end_t = parse_hhmm(win.get("end"), parse_hhmm("23:30"))
    base = datetime.strptime(day, "%Y-%m-%d")
    return (base.replace(hour=start_t.hour, minute=start_t.minute),
            base.replace(hour=end_t.hour, minute=end_t.minute))


def feasible_count(window_minutes, min_gap_minutes):
    """时段内最多能排几个作业（用户问的「数学关系」）。

    N 个作业之间有 N-1 个间隔，每个 ≥ G，且总跨度不能超过时段 W：
        (N - 1) * G ≤ W   →   N ≤ floor(W / G) + 1
    例：08:00–23:30 = 930 分钟，G = 60 → floor(930/60) + 1 = 16 个。
    G ≤ 0（不限制间隔）时退化为「按分钟铺」——上限取时段分钟数。

    ★ 但**第一个作业也必须放得下**：W < G 时一个都排不下（上限 0）。
      旧实现返回 floor(W/G)+1 = 1，等于承诺一个放不进去的作业——
      于是排班先排出它、再在「避让同刻任务」阶段把它降级成跳过，
      界面上同一件事报两遍（「配额排不下」+「避让后越出时段」），
      而且真的会把作业排到时段之外。真机在 22:40 启动时看到过这个组合。
    """
    try:
        w = float(window_minutes)
        g = float(min_gap_minutes)
    except (TypeError, ValueError):
        return 1
    if w <= 0:
        return 1
    if g <= 0:
        return max(1, int(w))
    if w < g:
        return 0                      # 连一个最小间隔都放不下
    return max(1, int(w // g) + 1)


def spread_times(win_start, win_end, count, min_gap_minutes, rng,
                 jitter_minutes=0.0, spread=0.6):
    """把 count 个时间点**铺满** [win_start, win_end]，并保证两两间隔 ≥ G。

    做法（分层随机 + 修复）：
      1) 时段等分成 count 份，第 i 个点在它那一份里随机取（spread 控制随机幅度：
         0 = 完全均匀、1 = 份内随便放）→ 天然「相对随机地分布在整段时间里」；
      2) 再叠加 jitter_minutes 的抖动（± 一半）；
      3) 修复：正向推一遍保证间隔 ≥ G，若越过终点则回推一遍；可行时结果一定落在时段内。

    可行条件：(count - 1) * G ≤ W（调用方用 feasible_count 保证）。
    返回按时间升序的 datetime 列表；不可行时尽量铺开（不抛异常，排班不能崩）。
    """
    count = int(count)
    if count <= 0:
        return []
    span = (win_end - win_start).total_seconds() / 60.0
    if span <= 0:
        return [win_start] * count
    gap = max(0.0, float(min_gap_minutes or 0))
    jitter = max(0.0, float(jitter_minutes or 0))
    spread = min(max(float(spread or 0.0), 0.0), 1.0)

    slot = span / count
    offsets = []
    for i in range(count):
        center = slot * (i + 0.5)
        raw = center + rng.uniform(-0.5, 0.5) * spread * slot
        lo, hi = slot * i, slot * (i + 1)
        offsets.append(min(max(raw, lo), hi))
    if jitter > 0:
        offsets = [min(max(o + rng.uniform(-jitter / 2.0, jitter / 2.0), 0.0),
                        span) for o in offsets]
    offsets.sort()

    # 修复 1：正向推，保证相邻间隔 ≥ G
    for i in range(1, count):
        if offsets[i] - offsets[i - 1] < gap:
            offsets[i] = offsets[i - 1] + gap
    # 修复 2：越过终点 → 从末尾回推（保证最后一个不超时段）
    if offsets[-1] > span:
        offsets[-1] = span
        for i in range(count - 2, -1, -1):
            offsets[i] = min(offsets[i], offsets[i + 1] - gap)
    # 修复 3：回推可能把第一个推到时段之前 → 再正向收一次
    if offsets[0] < 0:
        offsets[0] = 0.0
        for i in range(1, count):
            offsets[i] = max(offsets[i], offsets[i - 1] + gap)
    return [win_start + timedelta(minutes=round(o, 3)) for o in offsets]


def window_bounds(day, plan, cfg=None):
    """当天运行时段的 (起点, 终点)——公开版本：调度器要判断「时段是不是已经过了」。"""
    if independent.active(plan) and not cfg:
        bounds = [_window_bounds(day, plan, task)
                  for name, task in plan["tasks"].items() if task.get("enabled")
                  and TASK_TYPES[name].get("job_mode") != "fixed_daily"]
        if bounds:
            return min(t[0] for t in bounds), max(t[1] for t in bounds)
    return _window_bounds(day, plan, cfg or {})


def _enabled_cap(plan, task):
    meta = TASK_TYPES[task]
    cfg = (plan.get("tasks") or {}).get(task) or {}
    if not (cfg.get("enabled") and meta["implemented"]):
        return 0
    cap = int(cfg.get("daily_cap") or 0)
    return min(cap, int(meta.get("max_cap", cap)))


def _pair_write_enabled(plan):
    return bool(plan.get("pair_write_publish", True)
                and all(_enabled_cap(plan, task) > 0 for task in INDEPENDENT_TASKS))


def _gap_minutes(plan, cfg):
    return float(cfg.get("min_gap_minutes") or plan.get("min_gap_minutes") or 60)


class _Lane:
    """同一任务当天的排班依据。普通、配对和错峰只在选择时刻时有差异。"""

    def __init__(self, day, plan, task, schedule, counters, not_before):
        self.day, self.task = day, task
        cfg = plan["tasks"][task]
        self.params = cfg.get("params") or {}
        self.cap = _enabled_cap(plan, task)
        done = consumed_jobs(schedule, task)
        taken = max(len(done), int(counters.get(task) or 0))
        self.left = max(0, self.cap - taken)
        self.keys = slot_keys(day, task, schedule, taken)
        self.rng = random.Random(f"{day}|{plan_fingerprint(plan)}|{task}")
        self.spread = float(plan.get("gap_jitter_ratio") or 0)
        self.jitter = float(plan.get("jitter_minutes") or 0)
        # 未启用或已排满的车道不用读取旧配置里可能已失效的间隔。
        self.minutes = _gap_minutes(plan, cfg) if self.left else 0
        self.window_start, self.end = _window_bounds(day, plan, cfg)
        self.start = max(self.window_start, not_before) if not_before else self.window_start
        last_done = max(filter(None, map(_parse_job_time, done)), default=None)
        if last_done:
            self.start = max(self.start, last_done + timedelta(minutes=self.minutes))

    def times(self, count):
        return spread_times(self.start, self.end, count, self.minutes, self.rng,
                            jitter_minutes=self.jitter, spread=self.spread)

    def slot(self, when, write=None, suffix=""):
        """新作业独占 params。配对仅在已知撰写实际产出的题号时绑定目标。"""
        job = scheduled_job(self.task, next(self.keys), when, self.params,
                            note=(PAIR_WAIT_NOTE if write else "") + suffix,
                            paired_key=write.get("key") if write else None)
        if write and write.get("status") == STATUS_DONE and write.get("produced_qid"):
            job["params"]["qid"] = str(write["produced_qid"])
        return job

    def overflow(self, note):
        return scheduled_job(self.task, job_key(self.task, self.day, "overflow"),
                             None, self.params, note=note)

    def capacity(self, jobs):
        """只保留一条排不下的说明，不为每个空缺安排虚假的作业。"""
        span = (self.end - self.start).total_seconds() / 60
        limit = feasible_count(span, self.minutes)
        if self.left > limit:
            unit = TASK_TYPES[self.task]["unit"]
            jobs.append(self.overflow(
                f"配额 {self.cap} {unit} 排不下：时段剩 {span:.0f} 分钟、最小间隔 {self.minutes:.0f} 分钟 → "
                f"最多 {limit} {unit}（已按上限排班；想多排就拉长时段或调小间隔）"))
        return min(self.left, limit)

    def repeating_jobs(self):
        jobs = []
        count = self.capacity(jobs)
        jobs.extend(self.slot(when) for when in self.times(count))
        return jobs


def _unconsumed_writes(schedule):
    """已完成或执行中、还没有对应发布记录的撰写，按实际时间优先交接。"""
    pubs = consumed_jobs(schedule, "publish_drafts")
    consumed = {j.get("paired_write_key") for j in pubs if j.get("paired_write_key")}
    active = [j for j in consumed_jobs(schedule, "full_chain") if j.get("key") not in consumed]
    active.sort(key=lambda j: str(j.get("finished_at") or j.get("started_at")
                                  or j.get("planned_at") or ""))
    # 无配对键的旧发布已经用掉最早的成稿，不能抵扣仍在执行的撰写。
    unlinked = sum(not j.get("paired_write_key") for j in pubs)
    if unlinked:
        done = [j for j in active if j.get("status") == STATUS_DONE]
        running = [j for j in active if j.get("status") == STATUS_RUNNING]
        return done[unlinked:] + running
    return active


def _paired_times(lane, writes):
    """只决定写稿到发布时间的延迟，预留后续发布名额和下一篇创作的时间。"""
    times = []
    for job in writes:
        if job.get("status") == STATUS_DONE:
            when = _parse_job_time(job)
        else:
            # 创作可能已开始但还没结束，保持旧排班以原定时刻推算的规则。
            try:
                when = datetime.fromisoformat(job.get("planned_at"))
            except (TypeError, ValueError):
                when = None
        times.append(when or lane.start)

    # 多组配对从不同区间各抽一次再打乱，同一天既有短延迟也有长延迟。
    count = len(writes)
    if count > 1:
        ratios = [(i + lane.rng.uniform(0.08, 0.92)) / count for i in range(count)]
        lane.rng.shuffle(ratios)
    else:
        ratios = [lane.rng.random()] if count else []

    delay = timedelta(minutes=PAIR_PUBLISH_DELAY_MINUTES)
    latest = timedelta(minutes=PAIR_PUBLISH_MAX_DELAY_MINUTES)
    gap = timedelta(minutes=lane.minutes)
    floor = lane.start
    for i, (job, written, ratio) in enumerate(zip(writes, times, ratios)):
        lo = max(floor, written + delay)
        if lo > lane.end:
            yield None, job, "；配对的发布时间超出今日发布窗口，本次跳过"
            continue
        # 已写完的旧稿可从当前时刻起重排，未完成的稿保留写→发最长间隔。
        hi = min(lane.end - gap * (count - i - 1), lo + (latest - delay))
        if job.get("status") != STATUS_DONE:
            hi = min(hi, written + latest)
        if i + 1 < count and times[i + 1] > written:
            hi = min(hi, times[i + 1] - timedelta(minutes=DECOLLISION_MINUTES))
        seconds = max(0, int((hi - lo).total_seconds()))
        when = lo + timedelta(seconds=round(seconds * ratio))
        yield when, job, ""
        floor = when + gap


def _build_paired_jobs(day, plan, schedule, counters, not_before):
    """先写后发。配对与额外库存发布合流后按时间顺序分配唯一作业编号。"""
    writes = _Lane(day, plan, "full_chain", schedule, counters, not_before)
    pubs = _Lane(day, plan, "publish_drafts", schedule, counters, not_before)
    write_cutoff = pubs.end - timedelta(minutes=PAIR_PUBLISH_DELAY_MINUTES)
    if pubs.end <= writes.end and write_cutoff > writes.window_start:
        writes.end = write_cutoff
    writing = writes.repeating_jobs()
    publishing = []
    limit = pubs.capacity(publishing)
    if limit <= 0:
        return publishing, writing

    candidates = _unconsumed_writes(schedule)
    candidates.extend(job for job in writing if job["status"] == STATUS_PLANNED)
    paired = candidates[:limit]
    specs = list(_paired_times(pubs, paired))
    specs.extend((when, None, "") for when in pubs.times(limit - len(paired)))

    # 额外库存可能插到配对之间。空缺的说明留在有效排班后，顺序与旧台账一致。
    floor = pubs.start
    for i, (when, write, _) in sorted(enumerate(specs), key=lambda item: item[1][0] or datetime.max):
        if when is None:
            break
        when = max(when, floor)
        if when > pubs.end:
            specs[i] = (None, write, "；排班超出今日发布窗口，本次跳过")
        else:
            publishing.append(pubs.slot(when, write))
            floor = when + timedelta(minutes=pubs.minutes)
    publishing.extend(pubs.slot(None, write, note) for when, write, note in specs if when is None)
    return publishing, writing


def _minutes_between(start, end):
    """闭区间内可用的整分钟，秒数向上取整，避免早于实际完成时间加间隔。"""
    first = start.replace(second=0, microsecond=0)
    minute = timedelta(minutes=1)
    if first < start:
        first += minute
    return [first + minute * i for i in range((end - first) // minute + 1)]


class _PeakLane(_Lane):
    """一类任务当日剩余的可选分钟。每次落位同时扣掉同类间隔和跨类避让时间。"""

    def __init__(self, day, plan, task, schedule, counters, not_before):
        super().__init__(day, plan, task, schedule, counters, not_before)
        global_start, global_end = _window_bounds(day, plan, {})
        self.start = max(self.start, global_start)
        self.end = min(self.end, global_end)
        self.jobs = []
        self.gap = timedelta(minutes=max(self.minutes, DECOLLISION_MINUTES))
        self.free = _minutes_between(self.start, self.end) if self.left else []

    def choose(self, lo, hi):
        options = [t for t in self.free if lo <= t <= hi]
        return self.rng.choice(options) if options else None

    def place(self, when, other, write=None):
        job = self.slot(when, write)
        self.jobs.append(job)
        self.left -= 1
        self.avoid(when, same_task=True)
        other.avoid(when)
        return job

    def avoid(self, when, *, same_task=False):
        if not self.free:
            return
        separation = self.gap if same_task else timedelta(minutes=DECOLLISION_MINUTES)
        self.free = [t for t in self.free if abs(t - when) >= separation]

    def result(self):
        if self.left:
            self.jobs.append(self.overflow(
                f"剩余 {self.left} 篇排不下，已超出今日可用时段或无法满足间隔"))
        return sorted(self.jobs, key=lambda j: j["planned_at"])


def _peak_order(lane):
    names = list(OFFPEAK_PEAK_SLOTS)
    if lane.left == 1:
        names[:2] = ["evening", "lunch"]
    if lane.cap < 4:
        names.remove("morning")
    return names


def _spread_extra_writes(writes, pubs, paired):
    """四档之外按空闲时间铺开。每加一篇就为它选定发布分钟，避免抢占预设档。"""
    delay = timedelta(minutes=PAIR_PUBLISH_DELAY_MINUTES)
    count = min(writes.left, len(writes.free))
    for target in spread_times(writes.start, writes.end, count, 0, writes.rng):
        if not writes.free:
            break
        options = writes.free
        if paired and pubs.left and pubs.free:
            latest = pubs.free[-1] - delay
            options = [t for t in options if t <= latest] or options
        cheap = [t for t in options if t.hour < 9 or 12 <= t.hour < 14 or t.hour >= 18]
        when = min(cheap or options, key=lambda t: abs(t - target))
        write = writes.place(when, pubs)
        if paired and pubs.left:
            ready = when + delay
            # 优先取近处的空隙，给后续稿件留下足够的发布间隔。
            pub = pubs.choose(ready, ready + timedelta(minutes=30))
            if pub is None:
                pub = next((t for t in pubs.free if t >= ready), None)
            if pub:
                pubs.place(pub, writes, write)


def _build_peak_jobs(day, plan, schedule, counters, not_before):
    """先选可用档位，按配额安排撰写，再优先交接旧稿、配对新稿，最后补存稿。"""
    writes = _PeakLane(day, plan, "full_chain", schedule, counters, not_before)
    pubs = _PeakLane(day, plan, "publish_drafts", schedule, counters, not_before)
    # 补排避开保留的单次任务和重试，不能靠事后去碰撞推迟原任务。
    for job in schedule:
        task = job.get("type")
        if job.get("status") != STATUS_PLANNED:
            continue
        if task not in (writes.task, pubs.task) and TASK_TYPES.get(task, {}).get("job_mode") != "single":
            continue
        when = _parse_job_time(job)
        if when:
            writes.avoid(when, same_task=task == writes.task)
            pubs.avoid(when, same_task=task == pubs.task)
    paired = _pair_write_enabled(plan)
    delay = timedelta(minutes=PAIR_PUBLISH_DELAY_MINUTES)

    def bounds(window):
        return tuple(datetime.fromisoformat(day + "T" + t) for t in window)

    slots = {name: (bounds(write), bounds(pub))
             for name, (write, pub) in OFFPEAK_PEAK_SLOTS.items()}
    active = _unconsumed_writes(schedule) if paired else []
    # 已有发布记录（包括真实跳过和保留的重试）不能再为同一稿件补发。
    reserved = {j.get("paired_write_key") for j in schedule if j.get("type") == pubs.task}
    active = [j for j in active if j.get("key") not in reserved]
    # 只有超出撰写配额的发布才可用存稿，配对窗口不足时不能改发旧稿。
    stock = max(0, pubs.left - len(active) - writes.left) if paired else pubs.left

    def can_pair(name):
        (lo, hi), (pub_lo, pub_hi) = slots[name]
        start = max(writes.start, lo)
        return (start <= min(writes.end, hi)
                and max(pub_lo, pubs.start, start + delay) <= min(pub_hi, pubs.end))

    write_order = _peak_order(writes)
    if paired and pubs.left > len(active):
        # 例如每天一篇但发布只开午间时，优先选择能完整写发的午间档。
        write_order.sort(key=lambda name: not can_pair(name))
    pending = []
    for name in write_order:
        if not writes.left:
            break
        (lo, hi), (pub_lo, pub_hi) = slots[name]
        if paired and pubs.left > len(active) and max(pub_lo, pubs.start) <= min(pub_hi, pubs.end):
            hi = min(hi, pubs.end - delay)
        when = writes.choose(lo, hi)
        if when:
            pending.append((writes.place(when, pubs), name))

    used = set()
    pub_order = _peak_order(pubs)
    if paired:
        # 已完成的稿件按实际交接时间找最近可用高峰。新稿优先对应本档。
        chronological = sorted(slots, key=lambda name: slots[name][1])
        if pubs.left == 1 and can_pair("evening") and not active:
            pending.sort(key=lambda item: item[1] != "evening")
        selected = pending[:max(0, pubs.left - len(active))]
        selected.sort(key=lambda item: item[0]["planned_at"])
        candidates = [(j, None) for j in active[:pubs.left]] + selected
        floor = pubs.start
        for write, name in candidates:
            ready = (_parse_job_time(write) or pubs.start) + delay
            order = [name] if name else []
            order += [s for s in chronological if s != name and s in pub_order]
            for slot in order:
                lo, hi = slots[slot][1]
                # 实际成稿略晚时，允许仅由写后等待造成的短暂越界。
                if floor <= hi < ready <= hi + timedelta(minutes=15):
                    hi = ready + timedelta(minutes=15)
                when = pubs.choose(max(floor, lo, ready), hi)
                if when:
                    pubs.place(when, writes, write)
                    floor = when + pubs.gap
                    used.add(slot)
                    break

    if writes.left and writes.cap > len(slots):
        _spread_extra_writes(writes, pubs, paired)

    # 存稿先补空缺的午晚高峰，仍有间隔足够的高峰分钟时优先于深夜。
    if paired:
        pub_order.sort(key=lambda s: (s not in ("lunch", "evening"), s in used))
    for name in pub_order:
        if not stock:
            break
        when = pubs.choose(*slots[name][1])
        if when:
            pubs.place(when, writes)
            stock -= 1
    if stock and pubs.cap > len(slots):
        for target in spread_times(pubs.start, pubs.end, min(stock, len(pubs.free)), 0, pubs.rng):
            if not pubs.free:
                break
            pubs.place(min(pubs.free, key=lambda t: abs(t - target)), writes)
    return {"full_chain": writes.result(), "publish_drafts": pubs.result()}


def _avoid_peak_jobs(when, start, end, jobs):
    """单次任务就近避开已选档位，避免统一后推把写作或发布挤出窗口。"""
    occupied = [datetime.fromisoformat(j["planned_at"]) for j in jobs
                if j["status"] == STATUS_PLANNED and j["planned_at"]
                and TASK_TYPES[j["type"]].get("job_mode") != "fixed_daily"]
    gap = timedelta(minutes=DECOLLISION_MINUTES)

    def available(t):
        return all(abs(t - other) >= gap for other in occupied)

    if available(when.replace(microsecond=0)):
        return when
    return min(filter(available, _minutes_between(start, end)),
               key=lambda t: abs(t - when), default=None)


def _build_schedule(day, plan, schedule=None, counters=None, not_before=None, *, stock=None, total=None):
    """生成当天作业列表（含去碰撞）。

    「今天已经做了多少」有两个来源，取较大者（避免重复计）：
      a) schedule 里 status=done/running 的作业（本进程排班内）；
      b) counters（当天台账统计，跨重启/排班丢失后的依据——用户明确要求）。

    not_before：不要把作业排在这个时间之前（中途改计划/晚上才启动时传「现在」）。
    否则晚上 22:40 改一次配额，当天时间轴会从早上 05:00 重新铺一遍，
    生成十几条「已经过去的点」，界面上一片「已跳过」——用户看到的全是噪音
    （线上踩过：6 发布 + 8 撰写全部在生成那一刻就过期）。
    """
    schedule = schedule or []
    counters = counters or {}
    jobs = []
    pair_jobs = {}
    if independent.active(plan):
        pair_jobs = independent.build_jobs(day, plan, schedule, counters, not_before,
                                           plan_fingerprint(plan), stock, total)
    elif plan.get("schedule_mode") == "offpeak_peak":
        pair_jobs = _build_peak_jobs(day, plan, schedule, counters, not_before)
    elif _pair_write_enabled(plan):
        pd_jobs, fc_jobs = _build_paired_jobs(
            day, plan, schedule, counters, not_before)
        pair_jobs["publish_drafts"] = pd_jobs
        pair_jobs["full_chain"] = fc_jobs
    for task in sorted(TASK_TYPES, key=lambda t: TASK_PRIORITY.get(t, 99)):
        if task in pair_jobs:
            # 跨类型排班已经完成，即使本任务没有空位，也不能再单独排一次。
            jobs.extend(pair_jobs[task])
            continue
        if _enabled_cap(plan, task) <= 0:
            continue
        meta = TASK_TYPES[task]
        cfg = plan["tasks"][task]
        mode = meta.get("job_mode")
        if mode in ("fixed_daily", "single") and any(j.get("type") == task for j in schedule):
            continue
        if mode == "fixed_daily":
            # 保留当天唯一的反馈刷新责任，重试沿用原来的 key 和任务。
            if int(counters.get(task) or 0) < 1:
                at = parse_hhmm(cfg.get("at"), parse_hhmm(meta.get("default_at", "23:00")))
                when = datetime.combine(datetime.fromisoformat(day).date(), at)
                jobs.append(scheduled_job(task, job_key(task, day, "fixed"), when, cfg.get("params"),
                                          note="每日固定反馈刷新（%s）" % cfg.get("at", "23:00")))
            continue

        lane = _Lane(day, plan, task, schedule, counters, not_before)
        if not lane.left:
            continue
        if mode != "single":
            jobs.extend(lane.repeating_jobs())
            continue
        # 单次任务一班做完全部配额，不按次数拆成多个作业。
        when, = lane.times(1)
        if plan.get("schedule_mode") in ("offpeak_peak", "independent"):
            when = _avoid_peak_jobs(when, lane.start, lane.end, jobs)
        note = (f"一次跑完（最多 {lane.left} {meta['unit']}）" if when else
                "避让写作与发布后，单次任务时段内无可用时间")
        jobs.append(scheduled_job(task, job_key(task, day, "single"), when,
                                  dict(lane.params, count=lane.left), units=lane.left, note=note))

    # 打卡翻转仅授权给当天最后一班创作。
    checkin_on = bool(((plan.get("tasks") or {}).get("checkin") or {}).get("enabled"))
    last_chain = [j for j in jobs
                  if checkin_on
                  and j.get("type") == "full_chain"
                  and j.get("status") == STATUS_PLANNED
                  and j.get("planned_at")]
    if last_chain:
        last_chain.sort(key=lambda j: j["planned_at"])
        params = dict(last_chain[-1].get("params") or {})
        params["is_last_of_day"] = True
        last_chain[-1]["params"] = params
        last_chain[-1]["note"] = (last_chain[-1].get("note") or "") + "（当天最后一班：打卡可翻转）"
    _, plan_win_end = window_bounds(day, plan)
    return _deconflict(jobs, win_end=plan_win_end, plan=plan)


def _deconflict(jobs, win_end=None, *, plan=None):
    """去碰撞：任意两个待执行作业至少隔开 DECOLLISION_MINUTES 分钟。

    只会往后推，所以同类型的最小间隔不会被破坏；但密集排班（比如把时段排满）
    时可能把尾巴推出运行时段——那样排了也不会执行，索性标记跳过并说明原因。
    """
    pending = [j for j in jobs
               if j.get("status") == STATUS_PLANNED and j.get("planned_at") and not j.get("dry_run")]
    if independent.active(plan):
        return _fit_independent(jobs, pending, plan)
    pending.sort(key=lambda j: j["planned_at"])
    prev = None
    for job in pending:
        if TASK_TYPES.get(job.get("type"), {}).get("job_mode") == "fixed_daily":
            # 固定采集时刻不可为给写作让路而漂移。
            continue
        t = datetime.fromisoformat(job["planned_at"])
        if prev is not None:
            floor = prev + timedelta(minutes=DECOLLISION_MINUTES)
            if t < floor:
                t = floor
                if win_end is not None and t > win_end:
                    job["planned_at"] = ""
                    job["status"] = STATUS_SKIPPED
                    job["units"] = 0
                    job["note"] = (job.get("note") or "") + \
                        "（避让同刻任务后越出运行时段，本次不排）"
                    continue
                job["planned_at"] = t.replace(microsecond=0).isoformat()
                job["note"] = (job.get("note") or "") + "（避让同刻任务）"
        prev = t
    return jobs


def _fit_independent(jobs, pending, plan):
    """补做、浏览器忙和重试都会改变原排班，调整后仍须落在本任务窗口内。"""
    last = {}
    previous = None
    queue = [(datetime.fromisoformat(job["planned_at"]), i, job) for i, job in enumerate(pending)
             if not job.get("manual")
             and TASK_TYPES.get(job["type"], {}).get("job_mode") != "fixed_daily"]
    heapq.heapify(queue)
    while queue:
        original, seq, job = heapq.heappop(queue)
        task = job["type"]
        cfg = plan["tasks"].get(task, {})
        day = original.date().isoformat()
        when = original
        if previous is not None:
            when = max(when, previous + timedelta(minutes=DECOLLISION_MINUTES))
        if task in INDEPENDENT_TASKS:
            if task in last:
                gap = cfg.get("min_gap_minutes") or plan["min_gap_minutes"]
                when = max(when, last[task] + timedelta(minutes=gap))
            when = independent.next_allowed(day, cfg, when)
        else:
            start, end = _window_bounds(day, plan, cfg)
            when = max(start, when) if when <= end else None
        if when is None:
            job.update(status=STATUS_SKIPPED, units=0, planned_at="", note="本任务剩余时段内排不下")
            continue
        # 午间发布错过后可能跳到晚间，不能把原定下午的创作一起挤到晚上。
        if queue and when > queue[0][0]:
            heapq.heappush(queue, (when, seq, job))
            continue
        job["planned_at"] = when.replace(microsecond=0).isoformat()
        previous = last[task] = when
    return jobs


def materialize_day(now, plan, day_data, done_counts=None, *, stock=None, total=None):
    """确保当日排班存在且与当前计划一致；返回更新后的 day_data。

    三种情况：
      a) 首次进入某一天 → 按配额生成整条时间轴；
      b) 计划被改（配额/时段/间隔/参数）→ 保留已完成的作业，重排未执行部分；
      c) 什么都没变 → 原样返回（时间轴稳定，不因每次 tick 而抖动）。
    """
    day = now.strftime("%Y-%m-%d")
    fingerprint = plan_fingerprint(plan)
    if (not day_data) or day_data.get("date") != day:
        day_data = day_state(day, plan_hash=fingerprint, counters=done_counts)
    changed = day_data.get("plan_hash") != fingerprint
    inventory_changed = (stock, total) != (day_data.get("draft_stock"), day_data.get("draft_total"))
    if independent.active(plan):
        day_data["today_caps"] = {t: independent.daily_cap(day, plan, t)
                                  for t in INDEPENDENT_TASKS}
        if (not changed and day_data.get("schedule") and "draft_stock" not in day_data
                and plan["tasks"]["publish_drafts"]["enabled"]):
            independent.recover_empty_slots(day, plan, day_data)
        day_data.update(draft_stock=stock, draft_total=total)
    else:
        day_data.pop("today_caps", None)
        day_data.pop("draft_stock", None)
        day_data.pop("draft_total", None)
    # 台账/线上计数随执行推进，不只在首次建日状态时读取。
    counters = day_data.setdefault("counters", {})
    for task_type, count in (done_counts or {}).items():
        counters[task_type] = max(int(counters.get(task_type) or 0), int(count))
    rebuild = changed or not day_data.get("schedule")
    if rebuild:
        keep = [j for j in day_data.get("schedule", [])
                if j.get("status") in _CONSUMED or j.get("type") not in TASK_TYPES
                # 固定任务失败需要保留责任；待执行项会按新的 at 重排。
                or (TASK_TYPES.get(j.get("type"), {}).get("job_mode") == "fixed_daily"
                    and j.get("status") != STATUS_PLANNED)]
        day_data["schedule"] = keep + _build_schedule(day, plan, keep,
                                                       day_data.get("counters") or {},
                                                       not_before=now, stock=stock, total=total)
        day_data["plan_hash"] = fingerprint
        day_data.setdefault("notes", []).append(
            "%s 按最新计划重排（保留已完成 %d 项）" % (now.strftime("%H:%M"), len(keep)))
    # 配额被「线上事实」填满时，之前排下的待执行作业要退场：
    # 否则界面还挂着 3 个永远不会执行的「待执行」（2026-09-28 用户反馈的
    # 「后面还规划着 3 篇，甚至排到时间轴之外」）。不影响已完成/执行中/手动作业。
    day_data["schedule"] = _trim_over_quota(now, plan, day_data, done_counts)
    if not rebuild and independent.active(plan):
        # 先让补做策略处理过期班次，尤其不能把「不补做」的任务重新排回今天。
        cutoff = (now - timedelta(minutes=CATCH_UP_GRACE_MINUTES)).isoformat()
        if not any(j.get("status") == STATUS_PLANNED and j.get("type") in INDEPENDENT_TASKS
                   and j.get("planned_at") and j["planned_at"] <= cutoff
                   and not j.get("manual") and not j.get("dry_run") for j in day_data["schedule"]):
            independent.coordinate(now, plan, day_data["schedule"], stock, total,
                                   refresh=inventory_changed)
    day_data["schedule"] = _deconflict(day_data["schedule"], plan=plan)
    return day_data


def _trim_over_quota(now, plan, day_data, done_counts):
    """仅清理超过配额的自动待执行项。

    独立排班每班一篇，站点校核到新增发布时便可扣除多余班次，优先保留有时间的班次。
    其它模式沿用达到上限后才清理的规则。
    """
    if not done_counts:
        return day_data.get("schedule", [])
    schedule = day_data.get("schedule", [])
    counters = dict(done_counts)
    label = "%s 今日配额已满（已完成 %d/%d，含线上校核修正），本次不再执行"
    for task_type, cfg in (plan.get("tasks") or {}).items():
        cap = independent.daily_cap(now.date().isoformat(), plan, task_type)
        if cap <= 0:
            continue
        done = int(counters.get(task_type, 0))
        if done < cap and not independent.active(plan, task_type):
            continue                    # 配额没满：这些待执行作业是合法排班
        rows = sorted(
            [j for j in schedule
             if j.get("type") == task_type and j.get("status") == STATUS_PLANNED
             and not j.get("manual") and not j.get("dry_run")],
            key=lambda j: str(j.get("planned_at") or "9999"))
        available = max(0, cap - done)
        for job in rows[available:]:
            job["status"] = STATUS_SKIPPED
            job.pop("stock_wait", None)
            job["finished_at"] = now.strftime("%Y-%m-%dT%H:%M:%S")
            job["note"] = (label % (task_type, done, cap) if not available
                           else f"今天已完成 {done}/{cap}，剩余 {available} 篇已安排")
            day_data.setdefault("notes", []).append(
                "%s %s：%s" % (now.strftime("%H:%M"), task_type, job["note"]))
    return schedule


def _catch_up_peak_slots(now, plan, day_data, cutoff):
    """休眠错过常规档位时，整组重选写发窗口，避免分别顺延到同一分钟。"""
    schedule = day_data.get("schedule", [])
    keep = []
    pending = {"full_chain": 0, "publish_drafts": 0}
    # 重试保留原时间。绑定失败、待人工或重试撰写的发布不能拆成无依赖的存稿发布。
    protected = {j["key"] for j in schedule if j.get("type") in pending and j.get("key")
                 and (":retry:" in j["key"] or j.get("status") in
                      (STATUS_FAILED, STATUS_NEEDS_HUMAN, STATUS_SKIPPED))}
    protected |= {j["key"] for j in schedule if j.get("key") and j.get("paired_write_key") in protected}
    missed = 0
    mixed = False
    for job in schedule:
        if job.get("type") not in pending or job.get("status") in _CONSUMED or job.get("dry_run"):
            keep.append(job)
            continue
        # 排不下的配额说明随新排班重新生成，既不阻止补排，也不沿用旧占位。
        if (job.get("status") == STATUS_SKIPPED and ":overflow:" in (job.get("key") or "")
                and not job.get("planned_at") and job.get("units") == 0):
            continue
        # 保留真实历史和特殊作业，只把普通待执行槽位交给排班器。
        if (job.get("status") != STATUS_PLANNED or job.get("manual")
                or job.get("key") in protected or not job.get("planned_at")
                or ":slot:" not in (job.get("key") or "")):
            keep.append(job)
            mixed = True
            continue
        pending[job["type"]] += 1
        if datetime.fromisoformat(job["planned_at"]) <= cutoff:
            missed += 1
    if not missed:
        return protected
    counters = dict(day_data.get("counters") or {})
    if mixed:
        # 仅限制这次重建的数量，不把失败或跳过写进实际完成计数。
        for task, count in pending.items():
            reserved = plan["tasks"][task]["daily_cap"] - count
            counters[task] = max(int(counters.get(task) or 0), reserved)
    rebuilt = _build_schedule(day_data["date"], plan, keep, counters, now)
    day_data["schedule"] = keep + rebuilt
    day_data["rescheduled"] = int(day_data.get("rescheduled") or 0) + missed
    return protected


def apply_catch_up(now, plan, day_data):
    """处理错过的作业（电脑关机 / 程序没开 / 暂停导致）。

    判定：计划时间已过 **且超过宽限期**（CATCH_UP_GRACE_MINUTES）才算「错过」——
    刚过点的作业是正常到期，直接执行即可（否则每次 tick 都会把它顺延，永远不执行）。

    same_day 策略下顺延要**保住同类最小间隔**：
      1) 错过的作业按原计划顺序顺延（从 now 起排，且与「同类上一次完成/上一次顺延」保持间隔）；
      2) 后续未执行的作业跟着往后推（保持顺序与间隔）；
      3) 最后统一去碰撞，仍排不下的标记跳过并说明原因。
    """
    policy = plan.get("catch_up", "same_day")
    grace = timedelta(minutes=CATCH_UP_GRACE_MINUTES)
    protected = set()
    if policy == "same_day" and plan.get("schedule_mode") == "offpeak_peak":
        protected = _catch_up_peak_slots(now, plan, day_data, now - grace)
    pending = []
    anchor = {}
    for job in day_data.get("schedule", []):
        if job.get("dry_run") or not job.get("planned_at"):
            continue
        task = job.get("type")
        if job.get("status") in _CONSUMED:
            when = _parse_job_time(job)
            if when:
                anchor[task] = max(anchor.get(task, when), when)
            continue
        if job.get("status") != STATUS_PLANNED or job.get("key") in protected:
            continue
        when = datetime.fromisoformat(job["planned_at"])
        missed = (when <= now - grace or
                  (when <= now and not job.get("manual") and independent.active(plan, task)
                   and not independent.in_window(now, plan["tasks"][task])))
        if missed or (when > now and policy == "same_day"):
            pending.append((when, job, missed))
    if not any(missed for _, _, missed in pending):
        return day_data

    day = day_data["date"]
    pending.sort(key=lambda item: item[0])
    if policy == "same_day":
        placed = _reschedule_same_day(now, day, plan, pending, anchor)
        day_data["rescheduled"] = int(day_data.get("rescheduled") or 0) + placed
    else:
        for original, job, _ in pending:
            if policy == "next_window" and independent.active(plan, job["type"]):
                cfg = plan["tasks"][job["type"]]
                # 只取后面的时段，不把错过的任务塞回原窗口。
                later = next((max(start, now) for start, end in independent.spans(day, cfg)
                              if start > original and end >= now), None)
                if later is not None:
                    job.update(planned_at=later.replace(microsecond=0).isoformat(),
                               caught_up=True, note="错过原时间点，已顺延到下一时段")
                    job["not_before"] = job["planned_at"]
                    continue
            job["status"] = STATUS_SKIPPED
            job["note"] = ("错过时间点（策略：不补做）" if policy == "none"
                           else "错过时间点，今天已无后续时段")
    if independent.active(plan):
        independent.coordinate(now, plan, day_data["schedule"], day_data.get("draft_stock"),
                               day_data.get("draft_total"))
    day_data["schedule"] = _deconflict(day_data["schedule"], plan=plan)
    return day_data


def _reschedule_same_day(now, day, plan, pending, anchor):
    """顺序处理已错过及尚未到点的作业。只有同类前一项占位时才需要顺延。"""
    placed = 0
    for original, job, missed in pending:
        task = job["type"]
        cfg = (plan.get("tasks") or {}).get(task) or {}
        fixed = missed and TASK_TYPES.get(task, {}).get("job_mode") == "fixed_daily"
        # 已补排的作业因休眠再次错过，直接设为现在，避免每次唤醒都继续推迟。
        again = missed and job.get("caught_up")
        when = original
        if missed:
            when = now if again else now + timedelta(minutes=2)
        if fixed:
            end = datetime.strptime(day, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            skipped, suffix = "错过固定反馈刷新且当天已结束（未补做）", "（错过固定时刻，当日内补做）"
        else:
            end = _window_bounds(day, plan, cfg)[1]
            if task in anchor and not again:
                when = max(when, anchor[task] + timedelta(minutes=_gap_minutes(plan, cfg)))
            skipped = "错过时间点且当天时段已过（未补做）" if missed else "顺延后已超出当天时段（未执行）"
            suffix = "（错过原时间点，当日内顺延）" if missed else "（因补做顺延）"
        if when > end:
            job.update(status=STATUS_SKIPPED, note=skipped)
            continue
        if not fixed:
            anchor[task] = when
        if missed:
            placed += 1
            job["caught_up"] = True
        if missed or when != original:
            job["planned_at"] = when.replace(microsecond=0).isoformat()
            job["note"] = (job.get("note") or "") + suffix
    return placed


def plan_retry(now, plan, day_data, failed_job, delay_minutes=20, *, probe=False):
    """失败补位：当天配额还没做完时，晚些再补一次（用户要求「当日完成即可」）。

    约束：补位作业也占配额、也走同一个窗口与去碰撞；窗口内排不下就不补。
    返回 True 表示已补位（调用方负责落盘）。
    """
    if not retry_allowed(failed_job):
        return False
    task_type = failed_job.get("type")
    cfg = (plan.get("tasks") or {}).get(task_type) or {}
    when = now + timedelta(minutes=max(5, int(delay_minutes)))
    if TASK_TYPES.get(task_type, {}).get("job_mode") == "fixed_daily":
        # 快照当天只认同一个 key。冷却记录是副本，须找回仍处于失败状态的原作业。
        if probe:
            failed_job = next((j for j in day_data.get("schedule", [])
                               if j.get("key") == failed_job.get("key")
                               and j.get("status") == STATUS_FAILED), None)
            when = now + timedelta(minutes=5)
        if not failed_job or when.date().isoformat() != day_data["date"]:
            return False
        suffix = "（熔断冷却结束，安排一次探测重试）" if probe else "（反馈刷新失败，今天稍后重试）"
        failed_job.update(status=STATUS_PLANNED, planned_at=when.replace(microsecond=0).isoformat(),
                          note=(failed_job.get("note") or "") + suffix)
        return True
    cap = independent.daily_cap(day_data["date"], plan, task_type)
    if cap <= 0:
        return False
    sched = day_data.get("schedule") or []
    same = [j for j in sched if j.get("type") == task_type and not j.get("dry_run")]
    done = max(len(consumed_jobs(same, task_type)),
               int((day_data.get("counters") or {}).get(task_type) or 0))
    pending = len([j for j in same if j.get("status") == STATUS_PLANNED])
    if done + pending >= cap:
        return False
    win_end = _window_bounds(day_data["date"], plan, cfg)[1]
    if independent.active(plan, task_type):
        when = independent.next_allowed(day_data["date"], cfg, when)
    if when is None or when > win_end:
        return False
    key = next(slot_keys(day_data["date"], task_type, sched, len(same), kind="retry"))
    job = scheduled_job(task_type, key, when, failed_job.get("params"),
                        note="失败补位（当日配额未完成）")
    if independent.active(plan, task_type):
        job["not_before"] = job["planned_at"]
    sched.append(job)
    if task_type == "full_chain":
        # 先写后发：撰写失败补位后，原本等待它产出的发布槽位改指向补位作业，
        # 否则配对发布会被已失败的旧作业永久卡住或误发既有存稿。
        pub_cfg = (plan.get("tasks") or {}).get("publish_drafts") or {}
        try:
            _pub_start, pub_win_end = _window_bounds(
                day_data["date"], plan, pub_cfg)
        except Exception:             # noqa: BLE001
            pub_win_end = None
        retry_floor = when + timedelta(minutes=PAIR_PUBLISH_DELAY_MINUTES)
        failed_key = failed_job.get("key")
        retry_rng = random.Random("%s|%s|%s" % (
            day_data.get("date") or "", job["key"], failed_key or ""))
        for other in sched:
            if (other.get("type") != "publish_drafts"
                    or other.get("status") != STATUS_PLANNED
                    or not failed_key
                    or other.get("paired_write_key") != failed_key):
                continue
            other["paired_write_key"] = job["key"]
            try:
                original_time = datetime.fromisoformat(other.get("planned_at") or "")
            except (TypeError, ValueError):
                original_time = None
            base_time = (retry_floor if original_time is None
                         else max(original_time, retry_floor))
            if pub_win_end is not None and base_time > pub_win_end:
                other["status"] = STATUS_SKIPPED
                other["units"] = 0
                other["planned_at"] = ""
                other["note"] = ((other.get("note") or "")
                                 + "（配对撰写补位后超出发布时段，本次跳过）")
            else:
                # 补位顺延同样带随机抖动（不把本可落入窗口的槽位推超时段）
                max_extra = 25 * 60
                if pub_win_end is not None:
                    max_extra = min(max_extra, int(max(0.0, (pub_win_end - base_time).total_seconds())))
                extra_sec = retry_rng.randint(0, max_extra) if max_extra > 0 else 0
                new_time = base_time + timedelta(seconds=extra_sec)
                other["planned_at"] = new_time.replace(microsecond=0).isoformat()
                other["note"] = ((other.get("note") or "")
                                 + "（已跟随配对撰写补位顺延）")
    day_data["schedule"] = _deconflict(sched, plan=plan)
    return job["status"] == STATUS_PLANNED


def single_stage_of(task_type):
    """单次任务在「单次任务轴」上的阶段序号（非单次任务返回 None）。

    阶段小的先跑：回复评论（1）→ 打卡检查（2）。用户 2026-09-27 口径：
    「回复肯定要提前完成，打卡最终在晚上检查是否完成，只有提前回复好了，
    检查时才能确保全部完成」。
    """
    return TASK_TYPES.get(task_type, {}).get("single_stage")


def _waiting_for(job, schedule, plan, now):
    """前序作业未结束时等待。过了当日时段的未开工作业不能卡死后续任务。"""
    if job.get("status") == STATUS_RUNNING:
        return True
    if job.get("status") != STATUS_PLANNED:
        return False
    if plan is None or now is None:
        return True
    cfg = (plan.get("tasks") or {}).get(job.get("type")) or {}
    try:
        _, end = _window_bounds(day_data_date(schedule), plan, cfg)
        return now <= end
    except (TypeError, ValueError):
        return True


def _stage_blocked(job, schedule, plan=None, now=None):
    """回复先于打卡。回复失败或跳过也应放行，让打卡巡检发现欠项。"""
    stage = single_stage_of(job.get("type"))
    if stage is None:
        return False
    for other in schedule or ():
        earlier = single_stage_of(other.get("type"))
        if earlier is not None and earlier < stage and _waiting_for(other, schedule, plan, now):
            return True
    return False


def paired_write(job, schedule):
    """只有自动、非演练的配对发布需要核对前序撰写。"""
    if job.get("type") != "publish_drafts" or job.get("manual") or job.get("dry_run"):
        return None
    key = job.get("paired_write_key")
    if key:
        return next((w for w in schedule if w.get("type") == "full_chain" and w.get("key") == key), None)
    return None


def _pair_blocked(job, schedule, plan=None, now=None):
    """等配对稿件结束。失败时交由调度器标记跳过，避免误发已有库存。"""
    write = paired_write(job, schedule or ())
    return write is not None and _waiting_for(write, schedule, plan, now)


def day_data_date(schedule, fallback=""):
    """从排班里取日期（阶段闸门算窗口用）；取不到回落今天。"""
    for j in schedule or []:
        ts = j.get("planned_at") or ""
        if len(ts) >= 10:
            return ts[:10]
    return fallback or datetime.now().strftime("%Y-%m-%d")


def _in_task_window(now, plan, task, cfg):
    if task in INDEPENDENT_TASKS:
        return cfg.get("enabled") and independent.in_window(now, cfg)
    start, end = _window_bounds(now.date().isoformat(), plan, cfg)
    return start <= now <= end


def due_jobs(now, day_data, plan=None):
    """该执行的作业：已到点、未执行、且通过阶段闸门（按优先级与计划时间排序）。

    plan 传入时才做「前序作业时段已过」的安全阀判断；不传则只看作业状态，
    行为对既有调用方（与单测）保持兼容。
    """
    schedule = day_data.get("schedule", [])
    out = []
    for job in schedule:
        if job.get("status") != STATUS_PLANNED or not job.get("planned_at"):
            continue
        if datetime.fromisoformat(job["planned_at"]) > now:
            continue
        if not job.get("manual") and independent.active(plan):
            task = job["type"]
            if (TASK_TYPES.get(task, {}).get("job_mode") != "fixed_daily"
                    and not _in_task_window(now, plan, task, plan["tasks"].get(task, {}))):
                continue
        if _stage_blocked(job, schedule, plan=plan, now=now):
            continue
        if _pair_blocked(job, schedule, plan=plan, now=now):
            continue
        out.append(job)
    out.sort(key=lambda j: (TASK_PRIORITY.get(j["type"], 99), j["planned_at"]))
    return out



def next_job(now, day_data, *, main_only=False):
    """下一个待执行作业。主时间轴倒计时排除单次任务，后者有自己的时间轴。"""
    pending = (j for j in day_data.get("schedule", ())
               if j.get("status") == STATUS_PLANNED and j.get("planned_at")
               and not (main_only and TASK_TYPES.get(j.get("type"), {}).get("axis") == "single"))
    return min(pending, key=lambda j: j["planned_at"], default=None)


def window_open(now, plan):
    """当前是否在运行时段内。"""
    if independent.active(plan):
        return any(_in_task_window(now, plan, task, cfg)
                   for task, cfg in plan["tasks"].items()
                   if cfg.get("enabled") and TASK_TYPES[task].get("job_mode") != "fixed_daily")
    win = plan.get("window") or {}
    start_t = parse_hhmm(win.get("start"), parse_hhmm("08:00"))
    end_t = parse_hhmm(win.get("end"), parse_hhmm("23:30"))
    return start_t <= now.time() <= end_t


def summarize(now, plan, day_data):
    """给 UI 的进度摘要：每类任务的配额/已完成/待执行 + 下一个时间点。"""
    schedule = day_data.get("schedule", []) or []
    per_type = {}
    counts = Counter((job.get("type"), job.get("status"))
                     for job in schedule if not job.get("dry_run"))
    for task_type, meta in TASK_TYPES.items():
        cfg = (plan.get("tasks") or {}).get(task_type) or {}
        done = max(sum(counts[task_type, status] for status in _CONSUMED),
                   int((day_data.get("counters") or {}).get(task_type) or 0))
        failed = counts[task_type, STATUS_FAILED]
        pending = counts[task_type, STATUS_PLANNED]
        skipped = counts[task_type, STATUS_SKIPPED]
        win = cfg.get("window") or plan.get("window") or {}
        # 间隔取值：显式写在任务配置里的（含 0）优先——打卡/回复评论是单次任务，
        # 间隔按 0（不设间隔）。原来用 `or` 会把 0 当成「没配」而退回全局 60，
        # 界面上就会出现一个对单次任务毫无意义的「最小间隔 60 分钟」。
        if cfg.get("min_gap_minutes") is not None:
            min_gap = int(cfg.get("min_gap_minutes") or 0)
        else:
            min_gap = int(plan.get("min_gap_minutes") or 60)
        start_t = parse_hhmm(win.get("start"), parse_hhmm("08:00"))
        end_t = parse_hhmm(win.get("end"), parse_hhmm("23:30"))
        win_minutes = ((end_t.hour * 60 + end_t.minute)
                       - (start_t.hour * 60 + start_t.minute))
        per_type[task_type] = {
            "label": meta["label"],
            "unit": meta["unit"],
            "lane": meta["lane"],
            "implemented": meta["implemented"],
            "enabled": bool(cfg.get("enabled")),
            # 每天只有一次的项（打卡）：次数恒为 1，不参与「时段÷间隔」的推算
            "cap": 1 if meta.get("cap_fixed") else independent.daily_cap(now.date().isoformat(), plan, task_type),
            "window": win,
            "min_gap_minutes": min_gap,
            # ★ 上限 = floor(时段分钟 / 最小间隔) + 1：设置页据此提示「最多能排几个」
            "window_minutes": win_minutes,
            "max_per_day": 1 if meta.get("cap_fixed") or meta.get("job_mode") == "single"
                           else feasible_count(win_minutes, min_gap),
            "done": done, "pending": pending, "failed": failed, "skipped": skipped,
            "desc": meta["desc"],
            # 单次任务（axis=single）不画在主时间轴上，改画「单次任务轴」
            "axis": meta.get("axis") or "",
            "single_stage": meta.get("single_stage") or 0,
            "job_mode": meta.get("job_mode") or "",
            "at": cfg.get("at") or meta.get("default_at") or "",
            # 设置页据此决定显示哪些输入框（用户口径 2026-10-01）：
            #   打卡：只有一次 → 不显示次数、不显示间隔
            #   回复评论：只显示条数，不显示间隔（一天一班一次回完）
            "cap_fixed": bool(meta.get("cap_fixed")),
            "show_interval": meta.get("job_mode") not in ("single", "fixed_daily"),
            "once_a_day": meta.get("job_mode") in ("single", "fixed_daily"),
        }
        if independent.active(plan, task_type):
            minutes, limit = independent.capacity(now.date().isoformat(), cfg, min_gap)
            waiting = sum(1 for j in schedule if j.get("type") == task_type
                          and j.get("status") == STATUS_PLANNED and j.get("stock_wait"))
            per_type[task_type].update(windows=cfg["windows"], window_minutes=minutes,
                                       max_per_day=limit, scheduled=pending - waiting, waiting=waiting)
            if task_type == "publish_drafts":
                per_type[task_type]["available"] = day_data.get("draft_stock")
    # 倒计时/进度只算主时间轴上的任务（单次任务有自己的轴，混在一起会误导）
    nxt = next_job(now, day_data, main_only=True)
    active_types = [v for v in per_type.values()
                    if v["enabled"] and v["implemented"] and v.get("axis") != "single"]
    return {
        "day": day_data.get("date"),
        "in_window": window_open(now, plan),
        "next_job": nxt,
        "rescheduled": int(day_data.get("rescheduled") or 0),
        "per_type": per_type,
        "done_total": sum(v["done"] for v in per_type.values()
                          if v.get("axis") != "single"),
        "plan_total": sum(v["cap"] for v in active_types),
        "window_label": "按任务独立排班" if independent.active(plan) else "%s-%s" % ((plan.get("window") or {}).get("start", ""),
                                   (plan.get("window") or {}).get("end", "")),
        "notes": (day_data.get("notes") or [])[-5:],
    }
