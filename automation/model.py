# -*- coding: utf-8 -*-
"""自动化模块：任务类型契约 + 计划默认值与校验。

独立排班中创作和发布各有一组窗口与每日篇数，优先发布最早的合格稿。
已保存的旧计划在用户切换到独立排班前保留原有时段和配对行为。
历史设计（2026-09-19 讨论）：
  - 运行时段默认 08:00–23:30（可设置）；
  - 同类任务最小间隔 ≥60 分钟且**随机化**，当日完成即可（不固定时间点）；
  - 随时可停；再次开始时先看「今天已发布多少 / 已写多少」，在此基础上续做。

**当前五个任务类型**（2026-10-14 更新）：
  · 发布草稿 / 全链路撰写——「要做 N 次」的重复任务，画在 24 小时时间轴上；
  · 打卡互动 / 回复评论——「一天一次」的单次任务（job_mode=single），
    画在「单次任务轴」上，另有阶段闸门保证「先回复、后检查」。
  · 反馈刷新——每天固定时刻的独立单次任务，不参加写作随机排班，
    只读采集真实作品互动，留存逐作品观测供后续演进查询。
历史：2026-09-24 曾砍到只剩发布+撰写；2026-09-27 用户要求把打卡与评论回复做回来
（真机探针证明可行且成本低），于是重新登记这两个类型。
契约层不登记任何「预留/未实现」类型：清单里有的就是能跑的，
免得 UI 与排班里出现永远不执行的空泳道。
默认开关：DEFAULT_ENABLED 中的任务在计划没有该键时默认开启；
已有计划里的显式开关（含熔断自动停用）永不被覆盖。
"""

import copy
import math
import re
from datetime import datetime, time as _time

STATUS_PLANNED = "planned"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_NEEDS_HUMAN = "needs_human"
CONSUMED = (STATUS_DONE, STATUS_RUNNING)

# ------------------------------------------------------------
# 任务类型契约：新增任务只需在这里登记 + 在 executor 里实现
# ------------------------------------------------------------
# lane：时间轴泳道（越小越靠上）——同一类任务画在同一行，避免视觉打架
TASK_TYPES = {
    "checkin": {
        "label": "打卡互动",
        "unit": "项",
        "lane": 2,
        "implemented": True,          # 2026-09-27：打卡巡检 + 写草稿顺带互动
        "default_cap": 1,
        # 一天只排一次班（一次把该做的都做完，不分散在多个时间点）
        "job_mode": "single",
        # 单次任务轴：谁在轴上、以及先后次序（阶段小的先跑）
        "axis": "single",
        "single_stage": 2,            # 阶段 2：必须等回复评论（阶段 1）结束才允许派发
        # 默认落在晚上：它同时是「今天打卡成没成」的兜底与数据源。
        # 20:30–22:30 留出重试余量：补做失败会自动补位（最晚 22:30）。
        "default_window": {"start": "20:30", "end": "22:30"},
        "desc": "检查关注、赞同与评论是否达成；欠项继续补做，未达成则如实报告",
        "params": {},
        # 用户口径（2026-10-01）：打卡**本身只有一次** —— 次数固定为 1，
        # 设置页不显示「每日 N 项 / 最小间隔」输入框（只显示一句说明）。
        "cap_fixed": True,
    },
    "reply_comment": {
        "label": "回复评论",
        "unit": "条",
        "lane": 3,
        "implemented": True,          # 2026-09-27：挑最友善的读者评论回复
        "default_cap": 3,
        "job_mode": "single",         # 一天一班，一次把该回的都回完
        "axis": "single",
        "single_stage": 1,            # 阶段 1：回复必须先做完，打卡检查才动手
        # 窗口收在 20:00 前：保证「回复 → 检查」这条链在当天留出余量
        "default_window": {"start": "10:00", "end": "20:00"},
        "desc": "每天检查一次自有故事评论；没有合适对象时随读取故事补评论（默认演练）",
        # dry_run 默认 True：用户要求先演练两天，语气确认后再切自动
        "params": {"dry_run": True},
        # 用户口径（2026-10-01）：评论是**一次性回复** —— 只设条数，不设间隔。
        # （一天一班把该回的都回完，所以"同类最小间隔"对它没有意义。）
    },
    "publish_drafts": {
        "label": "发布时间",
        "unit": "篇",
        "lane": 0,
        "implemented": True,           # M2 已接入（2026-09-19 真机探针 + 发布链路）
        "default_cap": 3,
        "desc": "从草稿箱逐篇公开发布，独立排班优先发较早的合格存稿",
        "params": {"order": "newest_first", "source": "all"},
    },
    "full_chain": {
        "label": "创作时间",
        "unit": "篇",
        "lane": 1,
        "implemented": True,
        "default_cap": 3,
        "desc": "选题 → 提取 → 生成 → 校验 → 写入草稿箱（不公开）",
        "params": {"mode": "single", "rounds": 1},   # single=经典链路，clean=纯净链路
    },
    "feedback_refresh": {
        "label": "每日内容快照",
        "unit": "次",
        "lane": 4,
        "implemented": True,
        # 每晚固定采集一次已发布内容的真实互动快照。它不是写作配额的一部分，
        # 也不参加随机铺排或普通任务的去碰撞。
        "job_mode": "fixed_daily",
        "axis": "single",
        "default_cap": 1,
        "default_at": "23:00",
        "desc": "每日保存已发表内容的原始快照与真实指标，留存在本地供演进重算；不占写作发布配额",
        "params": {},
        "cap_fixed": True,
    },
    "prepare_relay": {
        "label": "人工接力备料",
        "unit": "篇",
        "lane": 5,
        "implemented": True,
        "default_cap": 1,
        "max_cap": 3,
        "job_mode": "single",
        "axis": "single",
        "default_window": {"start": "08:00", "end": "12:00"},
        "desc": "定时完成精准选题与 Prompt 封装，生成待写卡片（0 大模型调用），等待你复制到外部模型创作",
        "params": {},
    },
}

# 执行顺序上的偏好（同一分钟到点时按此排序）：
#   先发布（对外可见的动作尽量落在白天）→ 再写草稿 → 然后回复评论 → 最后打卡检查。
# ★ 打卡检查排在最后不是"顺手"，是语义：它要确认的是"今天该做的都做完了没"。
#   真正的保障是 planner 的「阶段闸门」（single_stage），这里只是同刻排序的兜底。
TASK_PRIORITY = {"publish_drafts": 0, "full_chain": 1, "reply_comment": 2,
                 "checkin": 3, "feedback_refresh": 4, "prepare_relay": 5}

# 全局去碰撞：任意两个作业至少隔开的分钟数（避免同一分钟挤成一堆）
DECOLLISION_MINUTES = 15

# 新装默认开启的任务类型。
# ★ 2026-09-29 稳定期调整：reply_comment **移出默认**。
#   它是四个任务里唯一需要「共享浏览器 + 网页版大模型」双通道的一环，也是最
#   容易出错的一环（09-27/28 连续误判失败、09-29 的跨线程崩溃又把它和发布链路
#   一起带崩）。稳定期先不默认开启；要用的用户在面板上手动打开即可。
#   注意：**只在计划里没有这个键时生效**——用户已有的显式开关（含熔断自动停用、
#   以及本次手工关闭）永远不会被覆盖。
DEFAULT_ENABLED = ("full_chain", "publish_drafts", "checkin", "feedback_refresh")

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_hhmm(text, default=_time(8, 0)):
    """'09:30' → datetime.time；非法值回退 default（配置永远不该让程序崩）。"""
    m = _HHMM.match(str(text or "").strip())
    if not m:
        return default
    return _time(int(m.group(1)), int(m.group(2)))


def hhmm(t):
    """datetime.time → '09:30'。"""
    if t is None:
        return ""
    return "%02d:%02d" % (t.hour, t.minute)


SCHEDULE_MODES = ("random", "offpeak_peak", "independent")
INDEPENDENT_TASKS = ("publish_drafts", "full_chain")
TIME_PRESETS = {
    "random": [{"start": "00:00", "end": "23:59"}],
    "offpeak": [{"start": "00:00", "end": "09:00"},
                {"start": "12:00", "end": "14:00"},
                {"start": "18:00", "end": "23:59"}],
    "peak": [{"start": "12:00", "end": "14:00"},
             {"start": "18:00", "end": "23:00"}],
}

# 北京本地时间，含起止分钟。按配额优先级排列，每档依次为撰写窗口和发布窗口。
# 一篇优先晚间，两篇午晚各一，深夜用于加量或补位，四篇起才使用早间。
OFFPEAK_PEAK_SLOTS = {
    "lunch":   (("12:02", "12:30"), ("12:35", "13:35")),
    "evening": (("18:08", "19:15"), ("19:30", "21:30")),
    "night":   (("21:40", "22:25"), ("22:30", "23:20")),
    "morning": (("08:05", "08:45"), ("09:00", "10:30")),
}


DEFAULT_PLAN = {
    "enabled": False,                 # 总开关（用户点「开始」才置 True）
    "schedule_mode": "random",
    "stock_limit": 10,
    "window": {"start": "08:00", "end": "23:30"},
    "jitter_minutes": 8,              # 触发点随机抖动上限（±）
    "min_gap_minutes": 60,            # 同类任务最小间隔（用户要求 ≥1 小时）
    "gap_jitter_ratio": 0.6,          # 间隔随机化：实际 ∈ [min, min*(1+ratio)]
    "catch_up": "same_day",           # none | same_day | next_window
    "pause_when_user_busy": True,     # 手动任务在跑时，自动化让路
    "notify_on_needs_human": True,    # 登录失效/验证码 → 暂停并通知
    "pair_write_publish": True,       # 先写后发：发布槽位优先与当天撰写配对
    "tasks": {},                      # 见 normalize_plan：按 TASK_TYPES 补齐
}


def _normalize_windows(raw):
    """清洗、拆分跨午夜时段并合并重叠部分。无效时段不扩大成全天。"""
    spans = []
    for span in raw if isinstance(raw, list) else ():
        if not isinstance(span, dict):
            continue
        start = parse_hhmm(span.get("start"), None)
        end = parse_hhmm(span.get("end"), None)
        if start is None or end is None:
            continue
        if start > end:
            spans.extend([("00:00", hhmm(end)), (hhmm(start), "23:59")])
        else:
            spans.append((hhmm(start), hhmm(end)))
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1]["end"]:
            merged[-1]["end"] = max(merged[-1]["end"], end)
        else:
            merged.append({"start": start, "end": end})
    return merged


def _independent_task(plan, task_type, raw):
    cfg = plan["tasks"][task_type]
    raw = raw if isinstance(raw, dict) else {}
    try:
        low = int(raw.get("daily_min", cfg["daily_cap"]))
    except (TypeError, ValueError, OverflowError):
        low = cfg["daily_cap"]
    cfg["daily_min"] = min(cfg["daily_cap"], max(0, low))
    preset = "peak" if task_type == "publish_drafts" else "offpeak"
    mode = str(raw.get("time_mode") or ("custom" if "windows" in raw else preset))
    if mode in TIME_PRESETS:
        spans = copy.deepcopy(TIME_PRESETS[mode])
    else:
        mode = "custom"
        spans = _normalize_windows(raw.get("windows", [cfg.get("window") or plan["window"]]))
    cfg.update(time_mode=mode, windows=spans)
    cfg["window"] = {"start": spans[0]["start"], "end": spans[-1]["end"]} if spans else None
    if not spans:
        cfg["enabled"] = False
    if task_type == "publish_drafts":
        cfg["params"] = {"independent": True, "order": "oldest_first", "source": "all"}
    else:
        cfg["params"] = {"independent": True, "mode": "single", "rounds": 1,
                         "stock_limit": plan["stock_limit"]}


def _norm_task(task_type, raw):
    """归一单个任务配置：缺省值来自 TASK_TYPES，非法值退回默认。"""
    meta = TASK_TYPES[task_type]
    raw = raw if isinstance(raw, dict) else {}
    cap = raw.get("daily_cap", meta["default_cap"])
    try:
        cap = max(0, int(cap))
    except (TypeError, ValueError, OverflowError):
        cap = meta["default_cap"]
    cap = min(cap, meta.get("max_cap", cap))
    params = copy.deepcopy(meta["params"])
    if isinstance(raw.get("params"), dict):
        params.update(raw["params"])
    if task_type == "publish_drafts":
        order = params.get("order")
        order = order.strip() if isinstance(order, str) else ""
        if order not in ("newest_first", "oldest_first"):
            order = "newest_first"
        params["order"] = order
    enabled = bool(raw.get("enabled", task_type in DEFAULT_ENABLED))
    # 间隔：一天一班的单次任务（job_mode=single：打卡、回复评论）不设间隔——
    # 用户口径 2026-10-01：「打卡只有一次，不需要次数也不需要间隔；
    # 评论只需要次数，不需要间隔，因为评论都是一次性回复的」。
    if meta.get("job_mode") in ("single", "fixed_daily"):
        gap = 0
    else:
        gap = raw.get("min_gap_minutes")                 # None = 用计划全局值
        if gap is not None:
            try:
                value = float(gap)
                if not 5 <= value <= 720:              # 同时排除 NaN 和正负无穷
                    gap = None
                elif isinstance(gap, str):
                    gap = int(value) if value.is_integer() else value
            except (TypeError, ValueError, OverflowError):
                gap = None
    out = {
        "enabled": enabled,
        # 每天只有一次的项（打卡）：次数固定 1、不可配
        "daily_cap": 1 if meta.get("cap_fixed") else cap,
        "min_gap_minutes": gap,
        # None = 用计划全局值；任务类型自带默认时段时用它的（如打卡巡检在晚上）
        "window": (raw.get("window") if isinstance(raw.get("window"), dict) else None)
                  or copy.deepcopy(meta.get("default_window")),
        "params": params,
    }
    if meta.get("job_mode") == "fixed_daily":
        # 固定任务只认一个本地时刻；非法手改回退默认，并统一成 HH:MM。
        out["at"] = hhmm(parse_hhmm(raw.get("at"),
                                     parse_hhmm(meta.get("default_at", "23:00"))))
        # 这是固定任务在单次轴上的真实可执行窗口，而不是全局写作窗口。
        # 强制从 at 到 23:59，避免手改 window 或默认的全局窗口误导看板。
        out["window"] = {"start": out["at"], "end": "23:59"}
    return out


def normalize_plan(raw):
    """把任意（可能残缺/手改坏）的计划归一成完整可用的计划。

    约定：**永不因为配置问题抛错**——无法识别的值一律回退默认，
    保证自动化在用户改坏配置后仍能按安全默认值运行。
    """
    raw = raw if isinstance(raw, dict) else {}
    plan = copy.deepcopy(DEFAULT_PLAN)
    plan["enabled"] = bool(raw.get("enabled", False))
    mode = str(raw.get("schedule_mode") or "").strip().lower()
    plan["schedule_mode"] = mode if mode in SCHEDULE_MODES else "random"
    try:
        plan["stock_limit"] = max(1, int(raw.get("stock_limit", DEFAULT_PLAN["stock_limit"])))
    except (TypeError, ValueError, OverflowError):
        plan["stock_limit"] = DEFAULT_PLAN["stock_limit"]
    win = raw.get("window") if isinstance(raw.get("window"), dict) else {}
    start = parse_hhmm(win.get("start"), parse_hhmm(DEFAULT_PLAN["window"]["start"]))
    end = parse_hhmm(win.get("end"), parse_hhmm(DEFAULT_PLAN["window"]["end"]))
    if end <= start:                      # 跨天或写反 → 退回默认，避免排班为空
        start = parse_hhmm(DEFAULT_PLAN["window"]["start"])
        end = parse_hhmm(DEFAULT_PLAN["window"]["end"])
    plan["window"] = {"start": hhmm(start), "end": hhmm(end)}
    for key, lo, hi, default in (("jitter_minutes", 0, 120, 8),
                                 ("min_gap_minutes", 5, 720, 60),
                                 ("gap_jitter_ratio", 0.0, 1.0, 0.6)):
        try:
            val = float(raw.get(key, default))
        except (TypeError, ValueError, OverflowError):
            val = default
        val = default if math.isnan(val) else min(max(val, lo), hi)
        plan[key] = int(val) if key != "gap_jitter_ratio" else val
    catch_up = str(raw.get("catch_up", "same_day")).strip()
    plan["catch_up"] = catch_up if catch_up in ("none", "same_day", "next_window") \
        else "same_day"
    plan["pause_when_user_busy"] = bool(raw.get("pause_when_user_busy", True))
    plan["notify_on_needs_human"] = bool(raw.get("notify_on_needs_human", True))
    plan["pair_write_publish"] = bool(raw.get("pair_write_publish", True))
    tasks_raw = raw.get("tasks") if isinstance(raw.get("tasks"), dict) else {}
    plan["tasks"] = {t: _norm_task(t, tasks_raw.get(t)) for t in TASK_TYPES}
    if plan["schedule_mode"] == "independent":
        plan["pair_write_publish"] = False
        for task_type in INDEPENDENT_TASKS:
            _independent_task(plan, task_type, tasks_raw.get(task_type))
    return plan


def task_label(task_type):
    """任务类型的中文名（UI/台账/日志共用）。"""
    return TASK_TYPES.get(task_type, {}).get("label", task_type)


def task_lane(task_type):
    return int(TASK_TYPES.get(task_type, {}).get("lane", 99))


def job_key(task_type, day, target="", seq=0):
    """幂等键：同一天 + 同类型 + 同目标 只执行一次（重启/重试都不重复）。"""
    return ":".join(["auto", str(day), task_type, str(target or "-"), str(seq)])


def initial_plan():
    """首次安装使用独立排班。已有计划缺失模式时仍走历史随机排班。"""
    return normalize_plan({"schedule_mode": "independent"})


def day_state(day, *, plan_hash="", counters=None, notes=None):
    return {"date": day, "plan_hash": plan_hash, "schedule": [], "counters": dict(counters or {}),
            "rescheduled": 0, "notes": list(notes or ())}


def retry_allowed(job):
    """正式重试、熔断探测使用同一许可。不得将演练或明确禁止重试的回执送回排班。"""
    return isinstance(job, dict) and not (job.get("dry_run") or job.get("no_retry"))


def consumed_jobs(schedule, task):
    """已完成与正在执行的正式任务占用配额，演练不占。"""
    return [j for j in schedule if j.get("type") == task
            and j.get("status") in CONSUMED and not j.get("dry_run")]


def job_time(job):
    """同一作业用于间隔校核的时间以完成、开始、计划时间依次为准。"""
    stamp = job.get("finished_at") or job.get("started_at") or job.get("planned_at")
    try:
        return datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None


def slot_keys(day, task, schedule, start, *, kind="slot"):
    """按本次已消耗数量接续编号，重排时跳过所有保留的旧键。"""
    occupied = {job.get("key") for job in schedule}
    seq = start
    while True:
        key = job_key(task, day, kind, seq)
        if key not in occupied:
            yield key
        seq += 1


def scheduled_job(task, key, when, params, *, note="", units=1, paired_key=None):
    """所有排班模式写入相同作业结构。无可用时刻的占位项不会消耗配额。"""
    job = {"key": key, "type": task, "params": dict(params or {}), "note": note,
           "planned_at": when.replace(microsecond=0).isoformat() if when else "",
           "status": STATUS_PLANNED if when else STATUS_SKIPPED,
           "units": units if when else 0}
    if paired_key:
        job["paired_write_key"] = paired_key
    return job


def job_result(status, message, *, units=0, artifacts=None, **details):
    """执行器和调度器的统一回执。零产出也可能是已完成的检查任务。"""
    return {"ok": status == STATUS_DONE, "units": units, "status": status,
            "message": message, "artifacts": artifacts or [], **details}
