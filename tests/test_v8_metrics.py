"""日预算、请求计价、V7 台账兼容。所有路径和 HTTP 响应均隔离。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from core import paths, route_metrics as metrics
import llm_client
import llm_token_tracker as tokens


FLASH = "deepseek-v4-flash"
PEAK = datetime(2026, 12, 31, 9, 59, tzinfo=timezone.utc)  # 北京时间 17:59
USAGE = {"prompt_tokens": 10000, "prompt_cache_hit_tokens": 2000, "completion_tokens": 10000}


class AccountingTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enter(patch.object(paths, "DATA_ROOT", tmp.name))
        self.path = metrics._metrics_path()
        self.limits = self.enter(patch.object(metrics, "_budget_limits", return_value=(True, 20, 3)))
        self.tracker = self.enter(patch.object(tokens, "tracker", tokens.TokenTracker()))

    def enter(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def reserve(self, amount=0.2, model=FLASH):
        ok, res = metrics.reserve_api_call(provider=model, now=PEAK, reserve_rmb=amount)
        self.assertTrue(ok, res)
        return res

    def day(self):
        return json.loads(self.path.read_text(encoding="utf8"))["days"]["2026-12-31"]

    def test_history_and_budget_use_one_quote_for_the_actual_model(self):
        model = "DEEPSEEK-V4-PRO"
        reservation = self.reserve(0.5, model)
        next_day = tokens.beijing_now(datetime(2027, 1, 1, 1))
        with patch.object(metrics, "_beijing_dt", return_value=next_day), \
                patch.object(tokens, "_load_pricing", wraps=tokens._load_pricing) as prices:
            llm_client._book_api_usage(model, USAGE, reservation=reservation)
        self.assertEqual(prices.call_count, 1)
        # 即使结算时已跨越午夜，也按预占的北京时间及请求使用的 Pro 模型计价。
        day = self.day()
        self.assertEqual(day["api_cost_rmb"], 0.3426)
        self.assertEqual(day["api_reserved_rmb"], 0)
        self.assertEqual(day["by_provider"][model]["api_cost_rmb"], 0.3426)
        self.assertEqual(metrics.get_today_api_usage(now=datetime(2027, 1, 1))["api_calls"], 0)
        line = json.loads(Path(self.tracker.save("batch")).read_text(encoding="utf8"))
        self.assertEqual(line["total_cost"], day["api_cost_rmb"])
        self.assertEqual(line["models"][model]["cost"], day["api_cost_rmb"])
        self.assertIn("¥0.3426", self.tracker.summary())

    def test_missing_tracker_snapshot_does_not_drop_daily_cost(self):
        for result in (None, Mock(), RuntimeError("tracker unavailable")):
            with patch.object(self.tracker, "report", side_effect=[result]):
                llm_client._book_api_usage(FLASH, USAGE, reservation=self.reserve())
        self.assertEqual(self.day()["api_cost_rmb"], 0.28824)
        self.assertEqual(self.day()["api_reserved_rmb"], 0)

    def test_old_budget_fields_and_unrecognized_metadata_survive_updates(self):
        self.path.parent.mkdir(parents=True)
        before = {
            "version": 1,
            "days": {
                "2026-12-30": {"totals": {"api_calls": 7}},
                "2026-12-31": {"totals": {"api_calls": 1}, "api_cost_rmb": 0.1, "tag": "V7"},
            },
        }
        self.path.write_text(json.dumps(before), encoding="utf8")
        self.limits.return_value = True, 20, 0.3
        res = self.reserve(0.2)
        self.assertFalse(metrics.check_api_daily_budget(now=PEAK)[0])
        self.assertFalse(metrics.reserve_api_call(reserve_rmb=0.01, now=PEAK)[0])
        metrics.release_api_reservation(res)
        self.assertTrue(metrics.check_api_daily_budget(now=PEAK)[0])
        self.assertEqual(self.day()["tag"], "V7")
        self.assertEqual(self.day()["totals"]["api_calls"], 2)
        self.assertEqual(metrics.get_today_api_usage(now=datetime(2026, 12, 30))["api_calls"], 7)

    def test_equal_size_and_time_external_replacement_updates_the_dashboard(self):
        self.reserve()
        self.assertEqual(metrics.get_today_api_usage(now=PEAK)["api_calls"], 1)
        original = self.path.stat()
        replacement = self.path.with_suffix(".external")
        data = json.loads(self.path.read_text(encoding="utf8"))
        data["days"]["2026-12-31"]["totals"]["api_calls"] = 2
        replacement.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf8")
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(replacement, self.path)
        self.assertEqual(self.path.stat().st_size, original.st_size)
        self.assertEqual(self.path.stat().st_mtime_ns, original.st_mtime_ns)
        self.assertEqual(metrics.get_today_api_usage(now=PEAK)["api_calls"], 2)

    def test_partial_receipt_then_parallel_finalization_keeps_other_reservations(self):
        res = self.reserve()
        metrics.record_api_usage(model=FLASH, usage={"prompt_tokens": 1234}, reservation=res)
        other = self.reserve(0.1)
        last = self.reserve(0.3)
        self.assertEqual(self.day()["api_reserved_rmb"], 0.597532)
        full = {"prompt_tokens": 1234, "completion_tokens": 1000}

        def finish(index):
            if index % 2:
                metrics.release_api_reservation(other)
            else:
                metrics.record_api_usage(model=FLASH, usage=full, reservation=res)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(finish, range(16)))
        metrics.release_api_reservation(res)
        self.assertEqual(self.day()["api_cost_rmb"], 0.010468)
        self.assertEqual(self.day()["api_reserved_rmb"], last["reserved_rmb"])
        self.assertEqual(self.day()["totals"]["api_calls"], 3)

    def test_unknown_price_or_missing_usage_holds_the_reservation(self):
        for model, usage in ((FLASH, None), (FLASH, {}), ("unknown", USAGE), (FLASH, {"total_tokens": 10})):
            llm_client._book_api_usage(model, usage, reservation=self.reserve(model=model))
        self.assertEqual(self.day()["api_reserved_rmb"], 0.8)
        self.assertEqual(self.day()["api_cost_rmb"], 0)
        row = json.loads(Path(self.tracker.save()).read_text(encoding="utf8"))
        self.assertNotIn("cost", row["models"]["unknown"])
        self.assertEqual(row["total_tokens"], 20010)

    def test_connect_failures_and_http_errors_release_but_read_timeouts_retain(self):
        responses = [
            requests.ConnectTimeout(), requests.exceptions.ProxyError(), Mock(status_code=429),
            requests.ReadTimeout(),
        ]
        payload = {"model": FLASH, "messages": [{"content": "test"}], "max_tokens": 256, "stream": False}
        with patch.object(metrics, "_beijing_dt", return_value=tokens.beijing_now(PEAK)), \
                patch.object(llm_client.requests, "post", side_effect=responses):
            for _ in responses:
                with self.assertRaises(requests.RequestException):
                    llm_client._post_chat("https://example.invalid", {}, payload, 1, "test")
        self.assertEqual(self.day()["totals"]["api_calls"], 4)
        self.assertEqual(self.day()["api_reserved_rmb"], 0.08)

    def test_ledger_errors_never_overwrite_history_even_if_guard_disabled(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("truncated", encoding="utf8")
        self.assertFalse(metrics.check_api_daily_budget(now=PEAK)[0])
        self.assertFalse(metrics.reserve_api_call(now=PEAK)[0])
        self.limits.return_value = False, 0, 0
        self.assertEqual(self.reserve()["reserved_rmb"], 0)
        self.assertEqual(self.path.read_text(encoding="utf8"), "truncated")
        with patch.object(metrics, "_ledger_lock", side_effect=OSError("locked")), \
                patch.object(metrics, "_load_locked") as read:
            self.assertEqual(self.reserve()["reserved_rmb"], 0)
            read.assert_not_called()

    def test_failed_write_does_not_mark_reservation_settled(self):
        res = self.reserve()
        with patch.object(metrics, "atomic_write_text", side_effect=OSError("read only")):
            metrics.record_api_usage(model=FLASH, usage=USAGE, reservation=res)
            self.assertFalse(metrics.reserve_api_call(now=PEAK)[0])
        self.assertEqual(self.day()["api_reserved_rmb"], 0.2)
        metrics.record_api_usage(model=FLASH, usage=USAGE, reservation=res)
        self.assertEqual(self.day()["api_cost_rmb"], 0.09608)
        self.assertEqual(self.day()["api_reserved_rmb"], 0)

    def test_concurrent_reports_and_jsonl_append_preserve_the_v7_snapshot(self):
        history = Path(paths.data("data", "usage_history.jsonl"))
        history.parent.mkdir(parents=True)
        history.write_text('{"label":"V7"}', encoding="utf8")  # 旧文件末行可能没有换行
        offpeak = datetime(2026, 12, 31, 18)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda dt: self.tracker.report(FLASH, USAGE, now=dt), [PEAK, offpeak] * 40))
            list(pool.map(lambda n: self.tracker.save("batch", str(n)), range(8)))
        prior, *rows = [json.loads(line) for line in history.read_text(encoding="utf8").splitlines()]
        self.assertEqual(prior, {"label": "V7"})
        self.assertEqual(sorted(row["label"] for row in rows), list("01234567"))
        for row in rows:
            self.assertEqual(row["total_calls"], 80)
            self.assertEqual(row["total_tokens"], 1600000)
            self.assertEqual(row["total_cost"], 5.7648)
            self.assertEqual(row["models"][FLASH]["cache_hit_tokens"], 160000)
        self.tracker.reset()
        self.assertEqual(self.tracker.summary(), "")
