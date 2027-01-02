"""按请求计价，汇总单轮 API 调用，并向 V7 用量历史追加一条 JSONL。"""

from collections import Counter
import datetime
import json
import logging
import math
from pathlib import Path
import threading
from typing import NamedTuple

from core.file_lock import exclusive_file_lock
from core.jsonl import append_row
from core.paths import data as _data_path, program as _program_path

log = logging.getLogger(__name__)
_PRICING_FILE = _program_path("config", "model_pricing.json")
_BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))


def beijing_now(dt=None) -> datetime.datetime:
    """无时区时间沿用北京时间，有时区时间换算至 UTC+8。"""
    if not isinstance(dt, datetime.datetime):
        return datetime.datetime.now(_BJ_TZ)
    return dt.astimezone(_BJ_TZ) if dt.tzinfo else dt.replace(tzinfo=_BJ_TZ)


def is_deepseek_offpeak(dt=None) -> bool:
    """周末全天及工作日北京时间 00–09、12–14、18–24 点。"""
    now = beijing_now(dt)
    return now.weekday() >= 5 or now.hour < 9 or 12 <= now.hour < 14 or now.hour >= 18


def _safe_nonneg_int(value) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return int(num) if math.isfinite(num) and num > 0 else 0


def extract_usage_tokens(usage: dict | None) -> tuple[int, int, int]:
    """逐项校验 OpenAI/DeepSeek 用量，返回输入、输出、缓存命中数量。"""
    if not isinstance(usage, dict):
        return 0, 0, 0
    prompt = _safe_nonneg_int(usage.get("prompt_tokens"))
    completion = _safe_nonneg_int(usage.get("completion_tokens"))
    details = usage.get("prompt_tokens_details")
    cached = _safe_nonneg_int(usage.get("prompt_cache_hit_tokens"))
    if not cached and isinstance(details, dict):
        cached = _safe_nonneg_int(details.get("cached_tokens"))
    if not prompt:
        prompt = _safe_nonneg_int(usage.get("prompt_cache_miss_tokens")) + cached
    return prompt, completion, min(cached, prompt)


def _load_pricing():
    try:
        raw = json.loads(Path(_PRICING_FILE).read_text(encoding="utf-8"))
        return {k: v for k, v in raw.items() if not k.startswith("_") and isinstance(v, dict)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as exc:
        log.warning("加载定价文件失败：%s", exc)
        return {}


def _price(model, pricing):
    key = str(model or "").strip()
    return pricing.get(key) or pricing.get(key.lower())


def _discount(model, price, now):
    factor = price.get("offpeak_discount")
    if (isinstance(factor, (int, float)) and 0 < factor < 1
            and "deepseek" in str(model).lower() and is_deepseek_offpeak(now)):
        return factor
    return 1.0


def _cost_parts(price, prompt, completion, cached):
    """返回缓存命中、未命中、输出三部分的未折扣原价（元）。"""
    return (
        cached / 1_000_000 * float(price.get("input_cache_hit") or 0),
        (prompt - cached) / 1_000_000 * float(price.get("input_cache_miss") or 0),
        completion / 1_000_000 * float(price.get("output") or 0),
    )


class Usage(NamedTuple):
    """同一响应在历史用量与日预算之间共享的计价结果。"""
    prompt_tokens: int
    completion_tokens: int
    cache_hit_tokens: int
    total_tokens: int
    accrued_cost: float


def measure_usage(model: str, usage: dict | None, *, now=None) -> Usage:
    prompt, completion, cached = extract_usage_tokens(usage)
    total = _safe_nonneg_int(usage.get("total_tokens")) if isinstance(usage, dict) else 0
    price = _price(model, _load_pricing()) if model and usage else None
    cost = 0.0
    if price:
        cost = sum(_cost_parts(price, prompt, completion, cached)) * _discount(model, price, now)
    return Usage(prompt, completion, cached, max(total, prompt + completion), round(max(0.0, cost), 6))


def estimate_call_cost_rmb(model: str, usage: dict | None, *, now=None) -> float:
    return measure_usage(model, usage, now=now).accrued_cost


class TokenTracker:
    """同步单轮计数，保存时使用稳定快照，避免并发请求穿插更新。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._models = {}

    def reset(self):
        with self._lock:
            self._models.clear()

    def report(self, model: str, usage: dict, *, now=None) -> Usage | None:
        if not isinstance(usage, dict) or not usage:
            return None
        measured = measure_usage(model, usage, now=now)
        with self._lock:
            row = self._models.setdefault(model, Counter())
            row.update(measured._asdict())
            row["calls"] += 1
            row["accrued_cost"] = round(row["accrued_cost"], 6)
        return measured

    def _calc_cost(self, model, *, row=None, pricing=None):
        if row is None:
            with self._lock:
                row = self._models.get(model, {}).copy()
        price = _price(model, _load_pricing() if pricing is None else pricing)
        if not price or not row:
            return None
        prompt = row.get("prompt_tokens", 0)
        completion = row.get("completion_tokens", 0)
        cached = row.get("cache_hit_tokens", 0)
        parts = _cost_parts(price, prompt, completion, cached)
        raw = sum(parts)
        # 采用逐次计价之和，跨峰谷时段汇总时沿用 V7 的分项比例。
        total = row.get("accrued_cost")
        if isinstance(total, (int, float)) and total >= 0 and raw > 0:
            scale = total / raw
        else:
            scale = _discount(model, price, None)
            total = sum(amount * scale for amount in parts)
        hit, miss, output = (amount * scale for amount in parts)
        return {
            "cache_hit": cached, "cache_miss": prompt - cached,
            "prompt_tokens": prompt, "completion_tokens": completion,
            "cost_hit": hit, "cost_miss": miss, "cost_output": output,
            "total_cost": total,
        }

    def _snapshot(self):
        with self._lock:
            rows = {key: row.copy() for key, row in self._models.items()}
        pricing = _load_pricing() if rows else {}
        return [(key, row, self._calc_cost(key, row=row, pricing=pricing))
                for key, row in sorted(rows.items())]

    def summary(self) -> str:
        rows = self._snapshot()
        if not rows:
            log.info("[Token] 本轮无 API 调用")
            return ""

        lines = ["=" * 60, "📊 API Token 用量汇总", "=" * 60]
        for model, m, cost in rows:
            lines.extend([
                f"\n  🧠 {model}（{m['calls']} 次调用）",
                f"     输入: {m['prompt_tokens']:>10,} tokens",
                f"     输出: {m['completion_tokens']:>10,} tokens",
                f"     合计: {m['total_tokens']:>10,} tokens",
            ])
            if not cost:
                lines.append("     ⚠ 无定价信息，费用未计算")
                continue
            lines.extend([
                f"     缓存命中: {cost['cache_hit']:>10,} tokens",
                f"     缓存未命中: {cost['cache_miss']:>10,} tokens",
                "     ──────────────────────────",
                f"     输入费用（命中）: ¥{cost['cost_hit']:.4f}",
                f"     输入费用（未命中）: ¥{cost['cost_miss']:.4f}",
                f"     输出费用:           ¥{cost['cost_output']:.4f}",
                f"     小计:               ¥{cost['total_cost']:.4f}",
            ])

        lines.append(f"\n  {'─' * 40}")
        total_calls = sum(row["calls"] for _, row, _ in rows)
        lines.append(f"  📞 本轮 API 调用次数: {total_calls}")
        costs = [cost["total_cost"] for _, _, cost in rows if cost]
        lines.append(f"  💰 本轮预估总费用: ¥{sum(costs):.4f}" if costs else "  💰 本轮无定价模型，费用未计算")
        lines.append("=" * 60)
        text = "\n".join(lines)
        log.info(text)
        return text

    def save(self, run_type="auto", label=""):
        """保留 V7 JSONL 字段和模型 ID，整条记录在进程锁内追加。"""
        rows = self._snapshot()
        models = {}
        for model, row, cost in rows:
            models[model] = {key: row[key] for key in (
                "calls", "prompt_tokens", "completion_tokens", "total_tokens", "cache_hit_tokens",
            )}
            if cost:
                models[model]["cost"] = round(cost["total_cost"], 6)
        record = {
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "run_type": run_type,
            "label": label or "",
            "models": models,
            "total_cost": round(sum((cost["total_cost"] for _, _, cost in rows if cost), 0.0), 6),
            "total_tokens": sum(row["total_tokens"] for _, row, _ in rows),
            "total_calls": sum(row["calls"] for _, row, _ in rows),
        }
        history_file = _data_path("data", "usage_history.jsonl")
        with exclusive_file_lock(Path(history_file).with_suffix(".lock")):
            append_row(history_file, record)
        log.info("[Token] 用量已保存至 %s", history_file)
        return history_file


tracker = TokenTracker()
