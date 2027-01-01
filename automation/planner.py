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
from datetime import datetime, timedelta

from automation import independent
from automation.model import (
    DECOLLISION_MINUTES, INDEPENDENT_TASKS, OFFPEAK_PEAK_SLOTS, TASK_PRIORITY, TASK_TYPES,
    job_key, parse_hhmm,
)

STATUS_PLANNED = "planned"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_NEEDS_HUMAN = "needs_human"

# 「错过」的宽限期（分钟）：刚过点的作业属于正常到期，直接执行；
# 只有超过这个时长还没执行（说明当时程序没在跑）才按 catch_up 策略处理。
CATCH_UP_GRACE_MINUTES = 10

# 视为「已消耗配额」的状态（失败不算消耗，会重试/顺延）
_CONSUMED = (STATUS_DONE, STATUS_RUNNING)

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


def _done_jobs(schedule, task_type):
    """已消耗配额的作业（done/running）——用于「先看今天已经做了多少」。"""
    return [j for j in schedule
            if j.get("type") == task_type and j.get("status") in _CONSUMED]


def _parse_job_time(job):
    """作业的代表时间（完成/开始优先，其次计划时间）；不可解析返回 None。"""
    stamp = (job.get("finished_at") or job.get("started_at")
             or job.get("planned_at") or "")
    try:
        return datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None


def _pair_write_enabled(plan):
    """配对排班是否生效：开关打开且撰写/发布均启用、已实现且有配额。"""
    if not bool(plan.get("pair_write_publish", True)):
        return False
    tasks = plan.get("tasks") or {}
    write_cfg = tasks.get("full_chain") or {}
    pub_cfg = tasks.get("publish_drafts") or {}
    return bool(
        write_cfg.get("enabled")
        and TASK_TYPES["full_chain"].get("implemented")
        and int(write_cfg.get("daily_cap") or 0) > 0
        and pub_cfg.get("enabled")
        and TASK_TYPES["publish_drafts"].get("implemented")
        and int(pub_cfg.get("daily_cap") or 0) > 0)


def _build_repeating_jobs(day, plan, task_type, schedule, counters,
                          not_before, *, end_override=None):
    """多班任务的标准排班（与旧 _build_schedule 逻辑一致，可覆盖窗口终点）。"""
    meta = TASK_TYPES[task_type]
    cfg = (plan.get("tasks") or {}).get(task_type) or {}
    cap = int(cfg.get("daily_cap") or 0)
    out = []
    ctx = {}
    if not (cfg.get("enabled") and meta["implemented"] and cap > 0):
        return out, ctx
    done = _done_jobs(schedule, task_type)
    done_n = max(len(done), int(counters.get(task_type) or 0))
    remaining = cap - done_n
    if remaining <= 0:
        return out, ctx
    cfg_gap = cfg.get("min_gap_minutes") or plan.get("min_gap_minutes") or 60
    min_gap = float(cfg_gap)
    spread = float(plan.get("gap_jitter_ratio") or 0.0)
    jitter = float(plan.get("jitter_minutes") or 0)
    seed = "%s|%s|%s" % (day, plan_fingerprint(plan), task_type)
    rng = random.Random(seed)
    win_start, win_end = _window_bounds(day, plan, cfg)
    if end_override is not None and end_override < win_end:
        win_end = end_override
    last_done = None
    for job in done:
        t = _parse_job_time(job)
        if t is not None and (last_done is None or t > last_done):
            last_done = t
    eff_start = win_start
    if last_done is not None:
        eff_start = max(win_start, last_done + timedelta(minutes=min_gap))
    if not_before is not None and not_before > eff_start:
        eff_start = not_before
    window_minutes = (win_end - eff_start).total_seconds() / 60.0
    limit = feasible_count(window_minutes, min_gap)
    ctx = {"eff_start": eff_start, "win_start": win_start, "win_end": win_end,
           "min_gap": min_gap, "limit": limit, "done_n": done_n,
           "remaining": remaining, "last_done": last_done, "rng": rng}
    if remaining > limit:
        out.append({
            "key": job_key(task_type, day, "overflow", 0),
            "type": task_type, "planned_at": "",
            "status": STATUS_SKIPPED, "units": 0,
            "params": cfg.get("params") or {},
            "note": ("配额 %d %s 排不下：时段剩 %.0f 分钟、最小间隔 %.0f 分钟 → "
                     "最多 %d %s（已按上限排班；想多排就拉长时段或调小间隔）"
                     % (cap, meta["unit"], window_minutes, min_gap, limit,
                        meta["unit"])),
        })
    if limit <= 0:
        return out, ctx
    times = spread_times(eff_start, win_end, min(remaining, limit), min_gap, rng,
                         jitter_minutes=jitter, spread=spread)
    used_keys = {j.get("key") for j in schedule}
    slot = done_n
    for when in times:
        while job_key(task_type, day, "slot", slot) in used_keys:
            slot += 1
        out.append({
            "key": job_key(task_type, day, "slot", slot),
            "type": task_type,
            "planned_at": when.replace(microsecond=0).isoformat(),
            "status": STATUS_PLANNED,
            "units": 1,
            "params": cfg.get("params") or {},
            "note": "",
        })
        slot += 1
    return out, ctx


def _unconsumed_writes(schedule):
    """已完成或执行中、还没有对应发布记录的撰写，按实际时间优先交接。"""
    pubs = _done_jobs(schedule, "publish_drafts")
    consumed = {j.get("paired_write_key") for j in pubs if j.get("paired_write_key")}
    active = [j for j in _done_jobs(schedule, "full_chain") if j.get("key") not in consumed]
    active.sort(key=lambda j: str(j.get("finished_at") or j.get("started_at")
                                  or j.get("planned_at") or ""))
    # 无配对键的旧发布已经用掉最早的成稿，不能抵扣仍在执行的撰写。
    unlinked = sum(not j.get("paired_write_key") for j in pubs)
    if unlinked:
        done = [j for j in active if j.get("status") == STATUS_DONE]
        running = [j for j in active if j.get("status") == STATUS_RUNNING]
        return done[unlinked:] + running
    return active


def _build_paired_jobs(day, plan, schedule, counters, not_before):
    """先写后发：先排撰写，再把发布槽位与撰写作业配对排班。"""
    tasks = plan.get("tasks") or {}
    write_cfg = tasks.get("full_chain") or {}
    pub_cfg = tasks.get("publish_drafts") or {}
    _, pub_win_end = _window_bounds(day, plan, pub_cfg)
    write_win_start, write_win_end = _window_bounds(day, plan, write_cfg)
    write_end = None
    if pub_win_end <= write_win_end:
        tightened = pub_win_end - timedelta(minutes=PAIR_PUBLISH_DELAY_MINUTES)
        if tightened > write_win_start:
            write_end = tightened
    fc_jobs, _fc_ctx = _build_repeating_jobs(
        day, plan, "full_chain", schedule, counters, not_before,
        end_override=write_end)

    pub_meta = TASK_TYPES["publish_drafts"]
    cap = int(pub_cfg.get("daily_cap") or 0)
    pd_out = []
    if not (pub_cfg.get("enabled") and pub_meta["implemented"] and cap > 0):
        return pd_out, fc_jobs
    done = _done_jobs(schedule, "publish_drafts")
    done_n = max(len(done), int(counters.get("publish_drafts") or 0))
    remaining = cap - done_n
    if remaining <= 0:
        return pd_out, fc_jobs
    cfg_gap = pub_cfg.get("min_gap_minutes") or plan.get("min_gap_minutes") or 60
    min_gap = float(cfg_gap)
    spread = float(plan.get("gap_jitter_ratio") or 0.0)
    jitter = float(plan.get("jitter_minutes") or 0)
    seed = "%s|%s|%s" % (day, plan_fingerprint(plan), "publish_drafts")
    rng = random.Random(seed)
    win_start, win_end = _window_bounds(day, plan, pub_cfg)
    last_done = None
    for job in done:
        t = _parse_job_time(job)
        if t is not None and (last_done is None or t > last_done):
            last_done = t
    eff_start = win_start
    if last_done is not None:
        eff_start = max(win_start, last_done + timedelta(minutes=min_gap))
    if not_before is not None and not_before > eff_start:
        eff_start = not_before
    window_minutes = (win_end - eff_start).total_seconds() / 60.0
    limit = feasible_count(window_minutes, min_gap)
    overflow = None
    if remaining > limit:
        overflow = {
            "key": job_key("publish_drafts", day, "overflow", 0),
            "type": "publish_drafts", "planned_at": "",
            "status": STATUS_SKIPPED, "units": 0,
            "params": pub_cfg.get("params") or {},
            "note": ("配额 %d %s 排不下：时段剩 %.0f 分钟、最小间隔 %.0f 分钟 → "
                     "最多 %d %s（已按上限排班；想多排就拉长时段或调小间隔）"
                     % (cap, pub_meta["unit"], window_minutes, min_gap, limit,
                        pub_meta["unit"])),
        }
    if limit <= 0:
        if overflow:
            pd_out.append(overflow)
        return pd_out, fc_jobs
    slot_limit = min(remaining, limit)

    active_fc = _unconsumed_writes(schedule)
    planned_fc = [j for j in fc_jobs
                  if j.get("type") == "full_chain"
                  and j.get("status") == STATUS_PLANNED]
    planned_fc.sort(key=lambda j: str(j.get("planned_at") or ""))
    candidates = active_fc + planned_fc

    paired_count = min(slot_limit, len(candidates))

    def _candidate_write_time(wjob):
        if wjob.get("status") == STATUS_DONE:
            return _parse_job_time(wjob) or eff_start
        try:
            return datetime.fromisoformat(wjob.get("planned_at") or "")
        except (TypeError, ValueError):
            return eff_start

    write_times = [_candidate_write_time(candidates[i]) for i in range(paired_count)]
    # 分层随机再打乱：同一天多组配对必然同时覆盖较短、中等与较长的写→发间隔，
    # 顺序完全随机，且对同一 (日期, 计划指纹) 保持可复现。
    if paired_count > 1:
        delay_ratios = [(i + rng.uniform(0.08, 0.92)) / paired_count
                        for i in range(paired_count)]
        rng.shuffle(delay_ratios)
    elif paired_count == 1:
        delay_ratios = [rng.uniform(0.0, 1.0)]
    else:
        delay_ratios = []

    specs = []
    prev_pub = last_done
    extra_delay_cap = max(0, PAIR_PUBLISH_MAX_DELAY_MINUTES - PAIR_PUBLISH_DELAY_MINUTES)
    for idx in range(paired_count):
        write_job = candidates[idx]
        write_key = write_job.get("key")
        write_time = write_times[idx]
        lo = max(eff_start,
                 write_time + timedelta(minutes=PAIR_PUBLISH_DELAY_MINUTES))
        if prev_pub is not None:
            lo = max(lo, prev_pub + timedelta(minutes=min_gap))
        params = dict(pub_cfg.get("params") or {})
        if write_job.get("status") == STATUS_DONE and write_job.get("produced_qid"):
            params["qid"] = str(write_job.get("produced_qid"))
        if lo > win_end:
            specs.append({
                "when": None, "status": STATUS_SKIPPED, "units": 0,
                "params": params, "paired_write_key": write_key,
                "note": PAIR_WAIT_NOTE + "；配对的发布时间超出今日发布窗口，本次跳过",
                "order": idx,
            })
            continue

        # 计算本组可用随机上界：不超过最大延迟、不超过发布窗口终点、
        # 为后续配对发布预留同类最小间隔，并尽量落在下一班撰写之前（避免碰撞）。
        hi = min(win_end, lo + timedelta(minutes=extra_delay_cap))
        if write_job.get("status") != STATUS_DONE:
            hi = min(hi, write_time + timedelta(minutes=PAIR_PUBLISH_MAX_DELAY_MINUTES))
        remaining_after = paired_count - 1 - idx
        if remaining_after > 0:
            reserve_cap = win_end - timedelta(minutes=min_gap * remaining_after)
            hi = min(hi, reserve_cap)
        if idx + 1 < paired_count:
            next_write = write_times[idx + 1]
            if next_write > write_time:
                before_next = next_write - timedelta(minutes=DECOLLISION_MINUTES)
                hi = min(hi, before_next)
        if hi < lo:
            hi = lo

        avail_sec = int(max(0.0, (hi - lo).total_seconds()))
        if avail_sec > 0:
            offset_sec = int(round(avail_sec * delay_ratios[idx]))
            pub_time = lo + timedelta(seconds=offset_sec)
        else:
            pub_time = lo
        specs.append({
            "when": pub_time, "status": STATUS_PLANNED, "units": 1,
            "params": params, "paired_write_key": write_key,
            "note": PAIR_WAIT_NOTE, "order": idx,
        })
        prev_pub = pub_time

    unpaired_count = slot_limit - paired_count
    if unpaired_count > 0:
        unpaired_times = spread_times(eff_start, win_end, unpaired_count,
                                      min_gap, rng, jitter_minutes=jitter,
                                      spread=spread)
        for i, when in enumerate(unpaired_times):
            specs.append({
                "when": when, "status": STATUS_PLANNED, "units": 1,
                "params": dict(pub_cfg.get("params") or {}),
                "paired_write_key": None, "note": "",
                "order": paired_count + i,
            })

    # 发布槽位之间保持同类最小间隔（只往后推，不提前到撰写完成之前）
    planned_specs = [s for s in specs if s["status"] == STATUS_PLANNED]
    planned_specs.sort(key=lambda s: s["when"])
    prev = last_done
    for spec in planned_specs:
        when = spec["when"]
        floor = eff_start
        if prev is not None:
            floor = max(floor, prev + timedelta(minutes=min_gap))
        if when < floor:
            when = floor
        if when > win_end:
            spec["status"] = STATUS_SKIPPED
            spec["units"] = 0
            spec["when"] = None
            spec["note"] = ((spec.get("note") or "")
                            + "；排班超出今日发布窗口，本次跳过")
            continue
        spec["when"] = when
        prev = when

    used_keys = {j.get("key") for j in schedule}
    slot = done_n
    for spec in sorted([s for s in specs if s["status"] == STATUS_PLANNED],
                       key=lambda s: s["when"]):
        while job_key("publish_drafts", day, "slot", slot) in used_keys:
            slot += 1
        key = job_key("publish_drafts", day, "slot", slot)
        used_keys.add(key)
        slot += 1
        job = {
            "key": key, "type": "publish_drafts",
            "planned_at": spec["when"].replace(microsecond=0).isoformat(),
            "status": STATUS_PLANNED, "units": 1,
            "params": spec["params"], "note": spec["note"],
        }
        if spec.get("paired_write_key"):
            job["paired_write_key"] = spec["paired_write_key"]
        pd_out.append(job)
    skipped_specs = [s for s in specs if s["status"] == STATUS_SKIPPED]
    skipped_specs.sort(key=lambda s: s["order"])
    for spec in skipped_specs:
        while job_key("publish_drafts", day, "slot", slot) in used_keys:
            slot += 1
        key = job_key("publish_drafts", day, "slot", slot)
        used_keys.add(key)
        slot += 1
        job = {
            "key": key, "type": "publish_drafts", "planned_at": "",
            "status": STATUS_SKIPPED, "units": 0,
            "params": spec["params"], "note": spec["note"],
        }
        if spec.get("paired_write_key"):
            job["paired_write_key"] = spec["paired_write_key"]
        pd_out.append(job)
    if overflow:
        pd_out.insert(0, overflow)
    return pd_out, fc_jobs


def _minutes_between(start, end):
    """闭区间内可用的整分钟，秒数向上取整，避免早于实际完成时间加间隔。"""
    first = start.replace(second=0, microsecond=0)
    minute = timedelta(minutes=1)
    if first < start:
        first += minute
    return [first + minute * i for i in range((end - first) // minute + 1)]


class _PeakLane:
    """一类任务当日剩余的可选分钟。每次落位同时扣掉同类间隔和跨类避让时间。"""

    def __init__(self, day, plan, task, schedule, counters, not_before):
        self.day, self.task = day, task
        cfg = plan["tasks"][task]
        self.params = cfg.get("params") or {}
        self.cap = int(cfg["daily_cap"]) if cfg["enabled"] else 0
        done = _done_jobs(schedule, task)
        self.seq = max(len(done), int(counters.get(task) or 0))
        self.left = max(0, self.cap - self.seq)
        self.jobs = []
        start, end = _window_bounds(day, plan, cfg)
        global_start, global_end = _window_bounds(day, plan, {})
        self.start = max(start, global_start, not_before or start)
        self.end = min(end, global_end)
        if not self.left:
            self.free = []
            return
        self.used = {j.get("key") for j in schedule}
        self.rng = random.Random("%s|%s|%s" % (day, plan_fingerprint(plan), task))
        gap = float(cfg.get("min_gap_minutes") or plan["min_gap_minutes"])
        self.gap = timedelta(minutes=max(gap, DECOLLISION_MINUTES))
        for job in done:
            stamp = _parse_job_time(job)
            if stamp:
                self.start = max(self.start, stamp + timedelta(minutes=gap))
        self.free = _minutes_between(self.start, self.end)

    def choose(self, lo, hi):
        options = [t for t in self.free if lo <= t <= hi]
        return self.rng.choice(options) if options else None

    def place(self, when, other, write=None):
        while job_key(self.task, self.day, "slot", self.seq) in self.used:
            self.seq += 1
        job = {
            "key": job_key(self.task, self.day, "slot", self.seq),
            "type": self.task, "planned_at": when.isoformat(),
            "status": STATUS_PLANNED, "units": 1, "params": dict(self.params), "note": "",
        }
        if write:
            job.update(paired_write_key=write["key"], note=PAIR_WAIT_NOTE)
            if write.get("status") == STATUS_DONE and write.get("produced_qid"):
                job["params"]["qid"] = str(write["produced_qid"])
        self.jobs.append(job)
        self.seq += 1
        self.left -= 1
        self.free = [t for t in self.free if abs(t - when) >= self.gap]
        other.avoid(when)
        return job

    def avoid(self, when, *, same_task=False):
        if not self.free:
            return
        separation = self.gap if same_task else timedelta(minutes=DECOLLISION_MINUTES)
        self.free = [t for t in self.free if abs(t - when) >= separation]

    def result(self):
        if self.left:
            self.jobs.append({
                "key": job_key(self.task, self.day, "overflow", 0),
                "type": self.task, "planned_at": "", "status": STATUS_SKIPPED,
                "units": 0, "params": self.params,
                "note": "剩余 %d 篇排不下，已超出今日可用时段或无法满足间隔" % self.left,
            })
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


def _build_schedule(day, plan, schedule=None, counters=None, not_before=None):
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
                                           plan_fingerprint(plan))
    elif plan.get("schedule_mode") == "offpeak_peak":
        pair_jobs = _build_peak_jobs(day, plan, schedule, counters, not_before)
    elif _pair_write_enabled(plan):
        pd_jobs, fc_jobs = _build_paired_jobs(
            day, plan, schedule, counters, not_before)
        pair_jobs["publish_drafts"] = pd_jobs
        pair_jobs["full_chain"] = fc_jobs
    types = sorted(TASK_TYPES, key=lambda t: TASK_PRIORITY.get(t, 99))
    for task_type in types:
        if task_type in pair_jobs:
            # 配对排班在循环外已算好；仍按 TASK_PRIORITY 的位置放进作业列表，
            # 保持时间轴顺序与旧版一致（同刻时发布优先的排序语义不变）。
            jobs.extend(pair_jobs.pop(task_type))
            continue
        meta = TASK_TYPES[task_type]
        cfg = (plan.get("tasks") or {}).get(task_type) or {}
        cap = int(cfg.get("daily_cap") or 0)
        cap = min(cap, int(meta.get("max_cap", cap)))
        if not (cfg.get("enabled") and meta["implemented"] and cap > 0):
            continue
        # 每日固定任务有自己的语义：每天一个确定的幂等键，在用户设定时刻
        # 采集；不受写作窗口、随机抖动、普通配额和去碰撞的影响。
        if meta.get("job_mode") == "fixed_daily":
            if any(j.get("type") == task_type for j in schedule):
                continue
            done_n = max(len(_done_jobs(schedule, task_type)),
                         int(counters.get(task_type) or 0))
            if done_n >= 1:
                continue
            at = parse_hhmm(cfg.get("at"), parse_hhmm(meta.get("default_at", "23:00")))
            when = datetime.strptime(day, "%Y-%m-%d").replace(
                hour=at.hour, minute=at.minute, second=0, microsecond=0)
            jobs.append({
                "key": job_key(task_type, day, "fixed", 0),
                "type": task_type,
                "planned_at": when.isoformat(),
                "status": STATUS_PLANNED,
                "units": 1,
                "params": dict(cfg.get("params") or {}),
                "note": "每日固定反馈刷新（%s）" % cfg.get("at", "23:00"),
            })
            continue
        done = _done_jobs(schedule, task_type)
        done_n = max(len(done), int(counters.get(task_type) or 0))
        remaining = cap - done_n
        if remaining <= 0:
            continue
        cfg_gap = cfg.get("min_gap_minutes") or plan.get("min_gap_minutes") or 60
        min_gap = float(cfg_gap)
        # 随机幅度：0 = 完全均匀铺开，1 = 每份里随便放（份内）
        spread = float(plan.get("gap_jitter_ratio") or 0.0)
        jitter = float(plan.get("jitter_minutes") or 0)
        seed = "%s|%s|%s" % (day, plan_fingerprint(plan), task_type)
        rng = random.Random(seed)
        win_start, win_end = _window_bounds(day, plan, cfg)
        last_done = None
        for job in done:
            try:
                t = datetime.fromisoformat(job.get("finished_at") or job.get("started_at")
                                           or job.get("planned_at", ""))
            except Exception:
                continue
            last_done = t if last_done is None else max(last_done, t)
        # 续做：已经做过的部分不重排，剩下的在「剩余时段」里铺开
        # （last_done 只有在本进程排班里才有；重启后只靠 counters 时用整段时段，
        #   确实错过的由 catch_up 顺延——两者互不打架）
        eff_start = win_start
        if last_done is not None:
            eff_start = max(win_start, last_done + timedelta(minutes=min_gap))
        if not_before is not None and not_before > eff_start:
            eff_start = not_before          # 只在「现在之后」铺（见函数 docstring）
        window_minutes = (win_end - eff_start).total_seconds() / 60.0
        # ---- 一天只排一次班的类型（job_mode=single）----
        # 用户口径（2026-09-27）：这类任务「时段内随机取一个时间点，一次把
        # 该做的都做完，不分散在多个时间点」。所以：
        #   · 当天已经排过（不论完成与否）就不再排第二次——部分完成也不追加，
        #     避免「回复 2 条 → 又排一班 → 又回复」把动作摊成好几波；
        #   · 一个作业扛全部配额：units = 剩余数量，params.count 带上数量。
        if meta.get("job_mode") == "single":
            if any(j.get("type") == task_type for j in schedule):
                continue
            times = spread_times(eff_start, win_end, 1, min_gap, rng,
                                 jitter_minutes=jitter, spread=spread)
            when = times[0] if times else eff_start
            if plan.get("schedule_mode") in ("offpeak_peak", "independent"):
                when = _avoid_peak_jobs(when, eff_start, win_end, jobs)
            jobs.append({
                "key": job_key(task_type, day, "single", 0),
                "type": task_type,
                "planned_at": when.replace(microsecond=0).isoformat() if when else "",
                "status": STATUS_PLANNED if when else STATUS_SKIPPED,
                "units": remaining if when else 0,
                "params": dict(cfg.get("params") or {}, count=remaining),
                "note": ("一次跑完（最多 %d %s）" % (remaining, meta["unit"])
                         if when else "避让写作与发布后，单次任务时段内无可用时间"),
            })
            continue
        # ★ 数量上限是算出来的：(N-1) * G ≤ W → N ≤ floor(W/G) + 1
        limit = feasible_count(window_minutes, min_gap)
        if remaining > limit:
            jobs.append({
                "key": job_key(task_type, day, "overflow", 0),
                "type": task_type, "planned_at": "",
                "status": STATUS_SKIPPED, "units": 0,
                "params": cfg.get("params") or {},
                "note": ("配额 %d %s 排不下：时段剩 %.0f 分钟、最小间隔 %.0f 分钟 → "
                         "最多 %d %s（已按上限排班；想多排就拉长时段或调小间隔）"
                         % (cap, meta["unit"], window_minutes, min_gap, limit,
                            meta["unit"])),
            })
        if limit <= 0:
            # 一个都排不下：上面的说明已经把原因讲清楚了。
            # 若继续往下走，时刻表为空 → 碰撞阶段会**再补一条**
            # 「避让同刻任务后越出运行时段」，同一件事报两遍（真机看到的就是这种刷屏）。
            continue
        times = spread_times(eff_start, win_end, min(remaining, limit), min_gap, rng,
                             jitter_minutes=jitter, spread=spread)
        used_keys = {j.get("key") for j in schedule}
        slot = done_n
        for when in times:
            while job_key(task_type, day, "slot", slot) in used_keys:
                slot += 1
            jobs.append({
                "key": job_key(task_type, day, "slot", slot),
                "type": task_type,
                "planned_at": when.replace(microsecond=0).isoformat(),
                "status": STATUS_PLANNED,
                "units": 1,
                "params": cfg.get("params") or {},
                "note": "",
            })
            slot += 1
    # 当天最后一个「写草稿」作业打标记：打卡互动的「翻转兜底」
    # （取关再关注 / 取消赞同再赞同）只在这一班做——用户口径 2026-09-27。
    # ★ 只在打卡任务确实启用时才打标：否则会给作业挂一条「打卡可翻转」的说明，
    #   而打卡根本没开——老用户（不开打卡）看到的就是纯噪音。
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
               if j.get("status") == STATUS_PLANNED and j.get("planned_at")]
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


def materialize_day(now, plan, day_data, done_counts=None):
    """确保当日排班存在且与当前计划一致；返回更新后的 day_data。

    三种情况：
      a) 首次进入某一天 → 按配额生成整条时间轴；
      b) 计划被改（配额/时段/间隔/参数）→ 保留已完成的作业，重排未执行部分；
      c) 什么都没变 → 原样返回（时间轴稳定，不因每次 tick 而抖动）。
    """
    day = now.strftime("%Y-%m-%d")
    fingerprint = plan_fingerprint(plan)
    if (not day_data) or day_data.get("date") != day:
        day_data = {"date": day, "plan_hash": fingerprint, "schedule": [],
                    "counters": dict(done_counts or {}), "rescheduled": 0,
                    "notes": []}
    changed = day_data.get("plan_hash") != fingerprint
    if independent.active(plan):
        day_data["today_caps"] = {t: independent.daily_cap(day, plan, t)
                                  for t in INDEPENDENT_TASKS}
    else:
        day_data.pop("today_caps", None)
    # 台账/线上计数随执行推进，不只在首次建日状态时读取。
    counters = day_data.setdefault("counters", {})
    for task_type, count in (done_counts or {}).items():
        counters[task_type] = max(int(counters.get(task_type) or 0), int(count))
    if changed or not day_data.get("schedule"):
        keep = [j for j in day_data.get("schedule", [])
                if j.get("status") in _CONSUMED or j.get("type") not in TASK_TYPES
                # 固定任务失败需要保留责任；待执行项会按新的 at 重排。
                or (TASK_TYPES.get(j.get("type"), {}).get("job_mode") == "fixed_daily"
                    and j.get("status") != STATUS_PLANNED)]
        day_data["schedule"] = keep + _build_schedule(day, plan, keep,
                                                       day_data.get("counters") or {},
                                                       not_before=now)
        day_data["plan_hash"] = fingerprint
        day_data.setdefault("notes", []).append(
            "%s 按最新计划重排（保留已完成 %d 项）" % (now.strftime("%H:%M"), len(keep)))
    # 配额被「线上事实」填满时，之前排下的待执行作业要退场：
    # 否则界面还挂着 3 个永远不会执行的「待执行」（2026-09-28 用户反馈的
    # 「后面还规划着 3 篇，甚至排到时间轴之外」）。不影响已完成/执行中/手动作业。
    day_data["schedule"] = _trim_over_quota(now, plan, day_data, done_counts)
    day_data["schedule"] = _deconflict(day_data["schedule"], plan=plan)
    return day_data


def _trim_over_quota(now, plan, day_data, done_counts):
    """配额已满时，把还没执行的「待执行」作业标成跳过（带原因）。

    ★ 判据是 `已完成 >= 配额`（不是 >）：配额的语义是「今天最多做 N 件」，
      做满之后剩下的待执行作业永远不会被执行，留在时间轴上只会误导用户
      （2026-09-28 用户反馈：「后面还规划着 3 篇」——那天线上已 10 篇 = 配额 10）。
    ★ 只动 status=planned 且非手动/非演练的作业；done / running / skipped /
      needs_human 一律不碰。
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
        if done < cap:
            continue                    # 配额没满：这些待执行作业是合法排班
        # 配额的语义是「今天最多做 N 件」：做满即止，剩下的待执行一律退场。
        # （计数可能已超发——线上校核把误报的失败补了回来——那更该止住。）
        rows = sorted(
            [j for j in schedule
             if j.get("type") == task_type and j.get("status") == STATUS_PLANNED
             and not j.get("manual") and not j.get("dry_run")],
            key=lambda j: str(j.get("planned_at") or ""))
        for job in rows:
            job["status"] = STATUS_SKIPPED
            job["finished_at"] = now.strftime("%Y-%m-%dT%H:%M:%S")
            job["note"] = label % (task_type, done, cap)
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
        if job.get("type") not in pending or job.get("status") in _CONSUMED:
            keep.append(job)
            continue
        # 排不下的配额说明随新排班重新生成，既不阻止补排，也不沿用旧占位。
        if (job.get("status") == STATUS_SKIPPED and ":overflow:" in (job.get("key") or "")
                and not job.get("planned_at") and job.get("units") == 0):
            continue
        # 保留真实历史和特殊作业，只把普通待执行槽位交给排班器。
        if (job.get("status") != STATUS_PLANNED or job.get("manual") or job.get("dry_run")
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
    missed, future, changed = [], [], False
    for job in day_data.get("schedule", []):
        if (job.get("status") != STATUS_PLANNED or not job.get("planned_at")
                or job.get("key") in protected):
            continue
        t = datetime.fromisoformat(job["planned_at"])
        expired_slot = (t <= now and not job.get("manual")
                        and independent.active(plan, job["type"])
                        and not independent.in_window(now, plan["tasks"][job["type"]]))
        if t <= now - grace or expired_slot:
            missed.append((t, job))
        elif t > now:
            future.append((t, job))
    if not missed:
        return day_data
    missed.sort(key=lambda x: x[0])
    future.sort(key=lambda x: x[0])
    if policy != "same_day":
        for original, job in missed:
            if policy == "next_window" and independent.active(plan, job["type"]):
                cfg = plan["tasks"][job["type"]]
                # A missed lunch may move into the evening, never outside either window.
                later = next((max(start, now) for start, end in independent.spans(day_data["date"], cfg)
                              if start > original and end >= now), None)
                if later is not None:
                    job.update(planned_at=later.replace(microsecond=0).isoformat(),
                               caught_up=True, note="错过原时间点，已顺延到下一时段")
                    continue
            job["status"] = STATUS_SKIPPED
            job["note"] = ("错过时间点（策略：不补做）" if policy == "none"
                           else "错过时间点，今天已无后续时段")
        changed = True
        if changed:
            day_data["schedule"] = _deconflict(day_data["schedule"], plan=plan)
        return day_data
    # ---- same_day：从 now 起按间隔把错过的作业排进当天剩余时段 ----
    anchor = {}                     # {type: 该类最后一次「占位」时间}
    for job in day_data.get("schedule", []):
        if job.get("status") in _CONSUMED and job.get("planned_at"):
            try:
                t = datetime.fromisoformat(job.get("finished_at") or job.get("started_at")
                                           or job["planned_at"])
            except Exception:
                continue
            anchor[job["type"]] = max(anchor.get(job["type"], t), t)
    placed_missed = 0
    for _, job in missed:
        task_type = job["type"]
        cfg = (plan.get("tasks") or {}).get(task_type) or {}
        meta = TASK_TYPES.get(task_type, {})
        if meta.get("job_mode") == "fixed_daily":
            # 固定反馈任务只允许在当天补做；不补历史、也不为碰撞改变时刻。
            day_end = datetime.strptime(day_data["date"], "%Y-%m-%d").replace(
                hour=23, minute=59, second=59)
            base = now if job.get("caught_up") else now + timedelta(minutes=2)
            if base > day_end:
                job["status"] = STATUS_SKIPPED
                job["note"] = "错过固定反馈刷新且当天已结束（未补做）"
                continue
            job["planned_at"] = base.replace(microsecond=0).isoformat()
            job["caught_up"] = True
            job["note"] = (job.get("note") or "") + "（错过固定时刻，当日内补做）"
            placed_missed += 1
            continue
        gap = float(cfg.get("min_gap_minutes") or plan.get("min_gap_minutes") or 60)
        win_end = _window_bounds(day_data["date"], plan, cfg)[1]
        # ★ anchor 里没有该类（今天还什么都没做）→ 第一项就从 now+2 开始，
        #   不能按「now + 一个完整间隔」推：那要求剩余时段 ≥ 一个间隔，
        #   否则晚上启动时第一项也会被误判成「当天排不下」而全部跳过
        prev = anchor.get(task_type)
        if job.get("caught_up"):
            # 已经顺延过一次还没轮到（tick 间隔被拖长/电脑休眠）→ 直接现在执行，
            # 否则「顺延到 now+2、下次又错过、再顺延到 now+2」会永远轮不到它
            base = now
        else:
            base = now + timedelta(minutes=2)
            if prev is not None:
                base = max(base, prev + timedelta(minutes=gap))
        if base > win_end:
            job["status"] = STATUS_SKIPPED
            job["note"] = "错过时间点且当天时段已过（未补做）"
            continue
        job["planned_at"] = base.replace(microsecond=0).isoformat()
        job["caught_up"] = True
        job["note"] = (job.get("note") or "") + "（错过原时间点，当日内顺延）"
        anchor[task_type] = base
        placed_missed += 1
    # 未执行的后续作业跟着往后推（保持同类间隔）
    for t, job in future:
        task_type = job["type"]
        cfg = (plan.get("tasks") or {}).get(task_type) or {}
        gap = float(cfg.get("min_gap_minutes") or plan.get("min_gap_minutes") or 60)
        win_end = _window_bounds(day_data["date"], plan, cfg)[1]
        # ★ 只有「前面真有作业被顺延」时才需要跟着推；没有 anchor 就保持原时间。
        #   旧写法 anchor.get(type, t) 会退化成 t + gap —— 一个还没到点的作业
        #   会被推到「自己 + 一个间隔」之后，凑巧越过时段末端就被判跳过（线上踩到过）
        prev = anchor.get(task_type)
        base = t if prev is None else max(t, prev + timedelta(minutes=gap))
        if base > win_end:
            job["status"] = STATUS_SKIPPED
            job["note"] = "顺延后已超出当天时段（未执行）"
            continue
        if base != t:
            job["planned_at"] = base.replace(microsecond=0).isoformat()
            job["note"] = (job.get("note") or "") + "（因补做顺延）"
        anchor[task_type] = base
    day_data["rescheduled"] = int(day_data.get("rescheduled") or 0) + placed_missed
    day_data["schedule"] = _deconflict(day_data["schedule"], plan=plan)
    return day_data


def plan_retry(now, plan, day_data, failed_job, delay_minutes=20):
    """失败补位：当天配额还没做完时，晚些再补一次（用户要求「当日完成即可」）。

    约束：补位作业也占配额、也走同一个窗口与去碰撞；窗口内排不下就不补。
    返回 True 表示已补位（调用方负责落盘）。
    """
    task_type = failed_job.get("type")
    cfg = (plan.get("tasks") or {}).get(task_type) or {}
    meta = TASK_TYPES.get(task_type, {})
    if meta.get("job_mode") == "fixed_daily":
        # 不造第二个固定作业：把同一条责任顺延到当天结束前重试。
        day_end = datetime.strptime(day_data["date"], "%Y-%m-%d").replace(
            hour=23, minute=59, second=59)
        when = now + timedelta(minutes=max(5, int(delay_minutes)))
        if when > day_end:
            return False
        failed_job["status"] = STATUS_PLANNED
        failed_job["planned_at"] = when.replace(microsecond=0).isoformat()
        failed_job["note"] = ((failed_job.get("note") or "") +
                              "（反馈刷新失败，今天稍后重试）")
        return True
    cap = independent.daily_cap(day_data["date"], plan, task_type)
    if cap <= 0:
        return False
    sched = day_data.get("schedule") or []
    same = [j for j in sched if j.get("type") == task_type]
    done = max(len([j for j in same if j.get("status") in _CONSUMED]),
               int((day_data.get("counters") or {}).get(task_type) or 0))
    pending = len([j for j in same if j.get("status") == STATUS_PLANNED])
    if done + pending >= cap:
        return False
    win_end = _window_bounds(day_data["date"], plan, cfg)[1]
    when = now + timedelta(minutes=max(5, int(delay_minutes)))
    if independent.active(plan, task_type):
        when = independent.next_allowed(day_data["date"], cfg, when)
    if when is None or when > win_end:
        return False
    seq = len(same)
    job = {
        "key": job_key(task_type, day_data["date"], "retry", seq),
        "type": task_type,
        "planned_at": when.replace(microsecond=0).isoformat(),
        "status": STATUS_PLANNED,
        "units": 1,
        "params": failed_job.get("params") or {},
        "note": "失败补位（当日配额未完成）",
    }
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


def _stage_blocked(job, schedule, plan=None, now=None):
    """阶段闸门：前面阶段的单次作业还没结束 → 本作业不许派发。

    判据刻意宽松（只要「已结束」，不要求「成功」）：回复失败/跳过也照样放行，
    否则回复一挂、检查也跟着废掉——那是最糟的组合（既没回复、也没人发现问题）。

    安全阀：前一阶段的作业还挂着 planned，但它的运行时段已经过去（今天不可能
    再跑了）→ 视为结束，不把后一阶段卡死一整天。
    """
    stage = single_stage_of(job.get("type"))
    if stage is None:
        return False
    for other in schedule or []:
        if other is job:
            continue
        other_stage = single_stage_of(other.get("type"))
        if other_stage is None or other_stage >= stage:
            continue
        status = other.get("status")
        if status not in (STATUS_PLANNED, STATUS_RUNNING):
            continue                      # 已完成/跳过/失败 → 放行
        if status == STATUS_PLANNED and plan is not None and now is not None:
            cfg = (plan.get("tasks") or {}).get(other.get("type")) or {}
            try:
                _start, win_end = _window_bounds(day_data_date(schedule), plan, cfg)
            except Exception:             # noqa: BLE001
                win_end = None
            if win_end is not None and now > win_end:
                continue                  # 前序作业的时段已过 → 不阻塞
        return True
    return False


def _pair_blocked(job, schedule, plan=None, now=None):
    """先写后发依赖闸门：配对发布必须等对应撰写作业结束/成功。

    仅对带 paired_write_key 且非手动、非演练的 publish_drafts 生效：
      - 撰写 planned/running → 等待（planned 且撰写窗口已过时放行，交给跳过清理）；
      - 撰写 done → 放行（新稿已进草稿箱）；
      - 撰写 failed/skipped/needs_human → 放行（调度器会跳过该配对发布，
        避免卡死，也不会误发草稿箱里的旧存稿）。
    """
    if job.get("type") != "publish_drafts":
        return False
    if job.get("manual") or job.get("dry_run"):
        return False
    paired_key = job.get("paired_write_key")
    if not paired_key:
        return False
    write_job = None
    for other in schedule or []:
        if other.get("key") == paired_key and other.get("type") == "full_chain":
            write_job = other
            break
    if write_job is None:
        return False
    status = write_job.get("status")
    if status == STATUS_DONE:
        return False
    if status in (STATUS_FAILED, STATUS_SKIPPED, STATUS_NEEDS_HUMAN):
        return False
    if status not in (STATUS_PLANNED, STATUS_RUNNING):
        return False
    if status == STATUS_PLANNED and plan is not None and now is not None:
        cfg = (plan.get("tasks") or {}).get("full_chain") or {}
        try:
            _start, write_win_end = _window_bounds(
                day_data_date(schedule), plan, cfg)
        except Exception:             # noqa: BLE001
            write_win_end = None
        if write_win_end is not None and now > write_win_end:
            return False
    return True


def day_data_date(schedule, fallback=""):
    """从排班里取日期（阶段闸门算窗口用）；取不到回落今天。"""
    for j in schedule or []:
        ts = j.get("planned_at") or ""
        if len(ts) >= 10:
            return ts[:10]
    return fallback or datetime.now().strftime("%Y-%m-%d")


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
            cfg = plan["tasks"].get(task, {})
            if task in INDEPENDENT_TASKS:
                if not cfg.get("enabled") or not independent.in_window(now, cfg):
                    continue
            elif TASK_TYPES.get(task, {}).get("job_mode") != "fixed_daily":
                start, end = _window_bounds(now.date().isoformat(), plan, cfg)
                if not start <= now <= end:
                    continue
        if _stage_blocked(job, schedule, plan=plan, now=now):
            continue
        if _pair_blocked(job, schedule, plan=plan, now=now):
            continue
        out.append(job)
    out.sort(key=lambda j: (TASK_PRIORITY.get(j["type"], 99), j["planned_at"]))
    return out



def next_job(now, day_data):
    """下一个待执行作业（UI 倒计时用）；没有返回 None。"""
    pending = [j for j in day_data.get("schedule", [])
               if j.get("status") == STATUS_PLANNED and j.get("planned_at")]
    if not pending:
        return None
    return min(pending, key=lambda j: j["planned_at"])


def window_open(now, plan):
    """当前是否在运行时段内。"""
    if independent.active(plan):
        for name, cfg in plan["tasks"].items():
            if not cfg.get("enabled") or TASK_TYPES[name].get("job_mode") == "fixed_daily":
                continue
            if name in INDEPENDENT_TASKS:
                if independent.in_window(now, cfg):
                    return True
            else:
                start, end = _window_bounds(now.date().isoformat(), plan, cfg)
                if start <= now <= end:
                    return True
        return False
    win = plan.get("window") or {}
    start_t = parse_hhmm(win.get("start"), parse_hhmm("08:00"))
    end_t = parse_hhmm(win.get("end"), parse_hhmm("23:30"))
    return start_t <= now.time() <= end_t


def summarize(now, plan, day_data):
    """给 UI 的进度摘要：每类任务的配额/已完成/待执行 + 下一个时间点。"""
    schedule = day_data.get("schedule", []) or []
    per_type = {}
    for task_type, meta in TASK_TYPES.items():
        cfg = (plan.get("tasks") or {}).get(task_type) or {}
        jobs = [j for j in schedule if j.get("type") == task_type]
        done = max(len([j for j in jobs if j.get("status") in _CONSUMED]),
                   int((day_data.get("counters") or {}).get(task_type) or 0))
        failed = len([j for j in jobs if j.get("status") == STATUS_FAILED])
        pending = len([j for j in jobs if j.get("status") == STATUS_PLANNED])
        skipped = len([j for j in jobs if j.get("status") == STATUS_SKIPPED])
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
            per_type[task_type].update(windows=cfg["windows"], window_minutes=minutes,
                                       max_per_day=limit)
    # 倒计时/进度只算主时间轴上的任务（单次任务有自己的轴，混在一起会误导）
    nxt = next_job(now, day_data)
    if nxt and (TASK_TYPES.get(nxt.get("type"), {}).get("axis") == "single"):
        main_pending = [j for j in schedule
                        if j.get("status") == STATUS_PLANNED and j.get("planned_at")
                        and TASK_TYPES.get(j.get("type"), {}).get("axis") != "single"]
        nxt = min(main_pending, key=lambda j: j["planned_at"]) if main_pending else None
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
