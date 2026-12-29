"""已发布内容的只读历史。按北京时间选快照，先算全历史高水位，再切窗口。"""

from __future__ import annotations

import json
import os
import threading
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from core import account_metrics, evolution, feedback_archive, release_windows
from webui import published, zhihu_analytics

_PRIORITY = {"state-import": 0, "mirror": 1, "legacy-import": 2, "capture": 3}
_WINDOWS = {"7d": 7, "30d": 30, "90d": 90, "180d": 180, "all": None}
_METRICS = tuple(evolution._METRICS)
_COUNTERS = ("published", *_METRICS)
_OFFICIAL_FIELDS = {
    "impressions": "show", "reads": "pv", "likes": "upvote", "comments": "comment",
    "collects": "collect", "favors": "like", "shares": "share", "published": "publish_cnt",
    "ctr": "click_rate", "read_finished_rate": "read_finished_rate",
}
_EXTRA = ("impressions", "shares", "ctr", "read_finished_rate")
_LOCK = threading.Lock()


def _mirrors(directory):
    """DirEntry 在 Windows 上可直接复用目录枚举获得的文件属性。"""
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if (entry.name.startswith("published_answers_") and
                        entry.name.endswith(".json") and entry.is_file()):
                    stat = entry.stat()
                    yield entry.path, stat.st_mtime_ns, stat.st_size
    except OSError:
        return


@lru_cache(maxsize=2048)
def _archive_paths(directory, modified_ns):
    # 仅复用文件名。增删会更新日期目录时间，原地修改仍由逐文件 stat 发现。
    with os.scandir(directory) as entries:
        return tuple(e.path for e in entries if e.name.startswith("snapshot-")
                     and e.name.endswith(".json") and e.is_file())


def _beijing_today():
    return datetime.now(release_windows.ZH_TZ).date()


def _fingerprint(root):
    archive = []
    try:
        with os.scandir(root / "feedback_archive") as entries:
            for directory in entries:
                if not directory.is_dir():
                    continue
                for path in _archive_paths(directory.path, directory.stat().st_mtime_ns):
                    stat = os.stat(path)
                    archive.append((path, stat.st_mtime_ns, stat.st_size))
    except OSError:
        pass
    state = []
    for filename in ("account_metrics.jsonl", "zhihu_analytics.json"):
        try:
            stat = (root / "state" / filename).stat()
            state.append((stat.st_mtime_ns, stat.st_size))
        except OSError:
            state.append(None)
    # 保留每个文件的时间和大小及当前北京日期，既发现文件变更也在跨日后自动失效缓存。
    return tuple(sorted(archive)), tuple(sorted(_mirrors(root))), tuple(state), _beijing_today().isoformat()


def _work_rows(raw, day):
    """只保留分析所需字段。无年份的发布时间必须相对观测日解析。"""
    rows = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("aid") or "").strip()
        if not aid or aid in rows:
            continue
        metrics = item.get("metrics")
        if not isinstance(metrics, dict):
            metrics = item
        try:
            values = {
                key: published._to_number(metrics.get(label, metrics.get(key)))
                for key, label in evolution._METRICS.items()
            }
        except (ValueError, OverflowError):
            continue
        pub = evolution._publish(item.get("publish_date") or item.get("publish"), day)
        if pub and not release_windows.timestamp(pub):
            pub = ""
        rows[aid] = dict(values, publish_date=pub)
    return rows


def _read_days(root):
    candidates = defaultdict(list)
    try:
        entries, _ = feedback_archive.load(archive_dir=root / "feedback_archive")
    except OSError:
        entries = []
    for item in entries:
        stamp = release_windows.timestamp(item["observed_at"])
        candidates[stamp.date()].append((_PRIORITY[item["source"]], stamp, item["rows"]))
    for path in root.glob("published_answers_*.json"):
        stamp = release_windows.timestamp(path.stem.removeprefix("published_answers_"))
        if stamp:
            candidates[stamp.date()].append((_PRIORITY["mirror"], stamp, path))

    daily = {}
    previous = 0
    for day, choices in sorted(candidates.items()):
        # 高优先级快照损坏时仍可尝试同日的其他观测。
        for _, _, raw in sorted(choices, key=lambda c: c[:2], reverse=True):
            if isinstance(raw, Path):
                try:
                    raw = json.loads(raw.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
            if not isinstance(raw, list):
                continue
            rows = _work_rows(raw, day)
            score = published._engagement(rows.values())
            if not rows or score * 5 < previous:
                continue
            daily[day] = rows
            previous = score
            break
    return daily


def _read_followers(root):
    try:
        lines = (root / "state" / "account_metrics.jsonl").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return {}
    observations = []
    for line in lines:
        try:
            item = json.loads(line)
            if not isinstance(item, dict) or item.get("source") != "zhihu_me":
                continue
            ident = item.get("id")
            at = account_metrics._timestamp(item.get("at"))
            count = account_metrics._count(item.get("count"))
            if isinstance(ident, str) and ident.strip() and at and count is not None:
                observations.append((at, ident.strip(), count))
        except (ValueError, OverflowError):
            continue
    if not observations:
        return {}
    observations.sort(key=lambda obs: obs[0])
    latest_id = observations[-1][1]
    counts = {date.fromisoformat(at[:10]): count for at, ident, count in observations
              if ident == latest_id}
    # 粉丝观测与作品采集可以独立缺失，分别计算间隔。
    followers = {}
    prev = None
    for day, count in counts.items():
        delta = count - counts[prev] if prev else None
        rate = round(delta / (day - prev).days, 1) if prev else None
        followers[day] = (count, delta, rate)
        prev = day
    return followers


def _like_rate(totals):
    return round(totals["likes"] * 100.0 / totals["reads"], 2) if totals["reads"] > 0 else None


def _timeline(daily, followers):
    high_water = {}
    points = []
    prev = None
    for day, rows in daily.items():
        gap = (day - prev).days if prev else 0
        today = day.isoformat()
        previous = prev.isoformat() if prev else None
        anomalies = 0
        cum = dict.fromkeys(_COUNTERS, 0)
        cum["published"] = len(rows)
        delta = dict.fromkeys(_COUNTERS, 0)
        for aid, row in rows.items():
            pub = row["publish_date"]
            if previous and previous < pub <= today:
                delta["published"] += 1
            if aid not in high_water:
                # 早期快照可能截断。首次见到的旧文只建立基线。
                new = previous and (not pub or pub > previous)
                high_water[aid] = {m: 0 if new else row[m] for m in _METRICS}
            high = high_water[aid]
            for metric in _METRICS:
                value = row[metric]
                cum[metric] += value
                change = value - high[metric]
                if change >= 0:
                    delta[metric] += change
                    high[metric] = value
                elif metric == "reads" and change <= -50:
                    anomalies += 1
        count, net, net_rate = followers.get(day, (None, None, None))
        cum.update(like_rate=_like_rate(cum), followers=count)
        if prev:
            # 阅读增量非负，恰好半次时向上取整。
            rate = {m: (v + gap // 2) // gap if m == "reads" else round(v / gap, 1)
                    for m, v in delta.items()}
            delta.update(like_rate=_like_rate(delta), followers=net)
            rate.update(like_rate=delta["like_rate"], followers=net_rate)
        else:
            delta = dict.fromkeys(cum)
            rate = dict.fromkeys(cum)
        points.append({
            "day": today, "prev_day": previous,
            "gap_days": gap, "is_gap": gap > 1, "delta": delta, "daily_rate": rate,
            "cum": cum, "anomaly_count": anomalies,
        })
        prev = day
    return points


def _merge_timeline(local, followers, official, today_date=None):
    """保留逐篇高水位计算的独立基线，官方日增量从首日就可计入。"""
    rows = official.get("daily", {})
    stamp = official.get("synced_at")
    today = zhihu_analytics.today_stats(official, today=today_date)
    summary = {
        "available": bool(rows), "synced_at": stamp, "today": today,
        "official_days": len(rows), "level": official.get("level"),
        "portrait": official.get("portrait"), "homepage_stats": official.get("homepage_stats"),
        "my_content": official.get("my_content"),
    }
    if not rows:
        return local, summary
    snapshots = {p["day"]: p for p in local}
    if today and stamp and stamp[11:16] < "22:30" and today["day"] not in snapshots:
        rows = {d: r for d, r in rows.items() if d != today["day"]}
    points = []
    cum = dict.fromkeys(_COUNTERS, 0)
    for day in sorted(snapshots.keys() | rows.keys()):
        snapshot = snapshots.get(day)
        if snapshot:
            cum = snapshot["cum"].copy()
        if day not in rows:
            for field in ("delta", "daily_rate"):
                snapshot[field].update(dict.fromkeys(_EXTRA))
            points.append(dict(snapshot, source="local_snapshot"))
            continue
        row = rows[day]
        delta = {key: row.get(field) for key, field in _OFFICIAL_FIELDS.items()}
        delta["like_rate"] = (_like_rate(delta) if delta["reads"] and delta["likes"] is not None
                              else None)
        count, net, rate = followers.get(date.fromisoformat(day), (None, None, None))
        delta["followers"] = net
        if not snapshot:
            # 只估算展示累计量，遇到真实快照立即重新锚定。
            cum = {m: cum[m] + (delta[m] or 0) for m in _COUNTERS}
            cum.update(like_rate=_like_rate(cum), followers=count)
        points.append({
            "day": day, "prev_day": points[-1]["day"] if points else None,
            "source": "official", "gap_days": 1, "is_gap": False,
            "delta": delta, "daily_rate": dict(delta, followers=rate), "cum": cum,
            "anomaly_count": snapshot["anomaly_count"] if snapshot else 0,
        })
    return points, summary


@dataclass
class _History:
    daily: dict
    followers: dict
    points: list
    official: dict


@lru_cache(maxsize=1)
def _load(directory, fingerprint):
    root = Path(directory)
    daily = _read_days(root)
    followers = _read_followers(root)
    today_date = date.fromisoformat(fingerprint[3])
    points, summary = _merge_timeline(_timeline(daily, followers), followers,
                                      zhihu_analytics.load(data_dir=root), today_date=today_date)
    return _History(daily, followers, points, summary)


def _history(data_dir):
    root = Path(published._DATA_DIR if data_dir is None else data_dir).absolute()
    with _LOCK:
        return _load(str(root), _fingerprint(root))


def load_daily_snapshots(data_dir=None):
    """按自然日升序返回只读使用的 {date: {aid: 指标及发布日期}} 缓存。"""
    return _history(data_dir).daily


def get_recent_work_deltas(days=7, data_dir=None):
    """选最接近目标跨度的实际基线。等距时优先取较早的观测。"""
    daily = load_daily_snapshots(data_dir)
    if len(daily) < 2:
        return {}, 0
    last = next(reversed(daily))
    candidates = [d for d in daily if 1 <= (last - d).days <= 2 * days]
    if not candidates:
        return {}, 0
    base = min(candidates, key=lambda d: abs((last - d).days - days))
    result = {}
    for aid, row in daily[last].items():
        old = daily[base].get(aid)
        if old is not None:
            result[aid] = {m: max(0, row[m] - old[m]) for m in _METRICS}
        elif base.isoformat() < row["publish_date"] <= last.isoformat():
            result[aid] = {m: row[m] for m in _METRICS}
        else:
            result[aid] = None
    return result, (last - base).days


def _change(current, previous):
    if current is None or not previous:
        return None
    return round((current - previous) * 100.0 / previous, 1)


def _card_intervals(points):
    """保留曲线上的原始高水位差，卡片只累加跨度中尚未由官方覆盖的部分。"""
    for index, point in enumerate(points):
        gap = point["gap_days"]
        if not gap:
            continue
        if gap > 1 and points[index - 1]["day"] > point["prev_day"]:
            # 先按快照的实际基线扣除已知日增，再切窗口，避免跨窗口重复。
            delta = point["delta"].copy()
            for i in range(index - 1, -1, -1):
                covered = points[i]
                if covered["day"] <= point["prev_day"]:
                    break
                gap -= 1
                for m in _COUNTERS:
                    delta[m] = max(0, delta[m] - (covered["delta"][m] or 0))
            delta["like_rate"] = _like_rate(delta)
            point = dict(point, gap_days=gap, delta=delta)
        yield point


def _cards(current, previous, cum):
    totals = {m: sum(p["delta"][m] or 0 for p in current) for m in _COUNTERS}
    prior = {m: sum(p["delta"][m] or 0 for p in previous) for m in _COUNTERS} if previous else {}
    elapsed = sum(p["gap_days"] for p in current)
    latest = current[-1] if current else None
    stamp = {"latest_day": latest["day"] if latest else None,
             "latest_gap_days": latest["gap_days"] if latest else 0}
    cards = {}
    for metric, total in totals.items():
        cards[metric] = {
            **stamp, "period_total": total,
            "latest_delta": latest["delta"][metric] if latest else None,
            "daily_avg": round(total / elapsed, 1) if elapsed else 0.0,
            "cum_latest": cum.get(metric, 0),
            "prev_total": prior.get(metric), "change_pct": _change(total, prior.get(metric)),
        }
    rate = _like_rate(totals)
    prev_rate = _like_rate(prior) if prior else None
    cards["like_rate"] = {
        **stamp, "period_rate": rate, "prev_rate": prev_rate,
        "latest_rate": latest["delta"]["like_rate"] if latest else None,
        "cum_rate": cum.get("like_rate"),
        "change_pp": round(rate - prev_rate, 2) if rate is not None and prev_rate is not None else None,
    }

    return cards


def _period_rate(points, metric):
    numerator = denominator = 0
    for point in points:
        delta = point["delta"]
        pv = delta["reads"]
        if pv is None:
            continue
        if metric == "ctr":
            if delta.get("impressions") is not None:
                numerator += pv * 100
                denominator += delta["impressions"]
        elif delta.get(metric) is not None:
            numerator += pv * delta[metric]
            denominator += pv
    return round(numerator / denominator, 2) if denominator else None


def _official_cards(current, previous):
    cards = {}
    for metric in _EXTRA:
        valid = [p for p in current if p["delta"].get(metric) is not None]
        latest = valid[-1] if valid else None
        card = {"available": bool(valid), "latest_day": latest["day"] if latest else None}
        value = latest["delta"][metric] if latest else None
        if metric in ("impressions", "shares"):
            total = sum(p["delta"][metric] for p in valid)
            prior = [p["delta"][metric] for p in previous if p["delta"].get(metric) is not None]
            prev = sum(prior) if prior else None
            card.update(period_total=total, latest_delta=value, latest_gap_days=1 if valid else 0,
                        daily_avg=round(total / len(valid), 1) if valid else 0.0,
                        prev_total=prev, change_pct=_change(total, prev) if valid else None)
        else:
            rate = _period_rate(current, metric)
            prev = _period_rate(previous, metric)
            card.update(available=bool(valid) or rate is not None, period_rate=rate,
                        latest_rate=value, prev_rate=prev,
                        change_pp=round(rate - prev, 2) if rate is not None and prev is not None else None)
        cards[metric] = card
    return cards


def _follower_card(followers, first, end, days, has_previous):
    # 粉丝净增按账号实际观测日求和，作品快照恰好缺失时也不会丢掉该日变化。
    current, previous = [], []
    earliest_obs = min(followers) if followers else None
    prev_covered = bool(
        has_previous and days and end and earliest_obs
        and earliest_obs <= end - timedelta(days=int(days * 1.6))
    )
    for day, (_, delta, _) in followers.items():
        if delta is None or day <= first:
            continue
        age = (end - day).days
        if days is None or age < days:
            current.append(delta)
        elif prev_covered and age < 2 * days:
            previous.append(delta)
    net = sum(current) if current else None
    prev_net = sum(previous) if (prev_covered and previous) else None
    last = next(reversed(followers), None)
    return {
        "available": bool(followers), "cum_latest": followers[last][0] if last else None,
        "latest_day": last.isoformat() if last else None,
        "latest_delta": followers[last][1] if last else None,
        "period_delta": net, "prev_delta": prev_net, "change_pct": _change(net, prev_net),
    }


def get_history_report(window="30d", data_dir=None, *, include_empty_cards=False):
    """按增量区间的结束日划分周期。跨缺口的增量完整保留，不插值。"""
    if window not in _WINDOWS:
        window = "30d"
    history = _history(data_dir)
    first = date.fromisoformat(history.points[0]["day"]) if history.points else None
    last = date.fromisoformat(history.points[-1]["day"]) if history.points else None
    span = (last - first).days if last else 0
    days = _WINDOWS[window]
    start = first
    official = history.official["available"]
    current = list(_card_intervals(history.points)) if official else history.points[1:]
    previous = []
    if last and days:
        start = max(first, last - timedelta(days=days - 1))
        cutoff = (last - timedelta(days=days)).isoformat()
        prev_cutoff = (last - timedelta(days=2 * days)).isoformat()
        previous = [p for p in current if prev_cutoff < p["day"] <= cutoff]
        current = [p for p in current if p["day"] > cutoff]

    # 融合时展示完整并集（包括仅有累计量的本地基线），基线不参与区间汇总。
    visible = current or history.points[:1]
    if official and start:
        first_visible = start.isoformat()
        visible = [p for p in history.points if p["day"] >= first_visible]
    # 调用方可能改动返回值，不能把缓存中可变的指标字典交给它。
    points = [dict(p, cum=p["cum"].copy(), delta=p["delta"].copy(),
                   daily_rate=p["daily_rate"].copy()) for p in visible]
    cum = points[-1]["cum"] if points else {}
    followers = {d: obs for d, obs in history.followers.items() if last and d <= last}
    cards = _cards(current, previous, cum)
    cards["followers"] = _follower_card(followers, first, last, days, bool(previous))
    # 旧 Python 调用在完全空库时依赖原有八个键。HTTP 接口始终提供全套卡片。
    if include_empty_cards or history.points or official:
        cards.update(_official_cards(current, previous))
    extra_meta = {}
    if official:
        extra_meta["official_days"] = sum(p["source"] == "official" for p in history.points)
    return {
        "window": window, "available": bool(points), "has_deltas": bool(current),
        "meta": {
            "first_date": first.isoformat() if first else None,
            "last_date": last.isoformat() if last else None,
            "span_days": span, "snapshot_days": len(history.points), **extra_meta,
            "missing_days": span + 1 - len(history.points) if last else 0,
            "exceeds_zhihu_30d": span > 30,
            "window_start": start.isoformat() if start else None,
            "window_end": last.isoformat() if last else None,
            "window_points": len(points),
            "latest_day": cards["reads"]["latest_day"],
            "latest_gap_days": cards["reads"]["latest_gap_days"],
            "follower_first_date": min(followers).isoformat() if followers else None,
            "follower_days": len(followers),
            "anomaly_points": sum(p["anomaly_count"] > 0 for p in history.points),
        },
        "cards": cards, "points": points, "official": deepcopy(history.official),
    }
