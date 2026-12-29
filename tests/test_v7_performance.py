"""Cache regressions use read/compute counts, independent of machine speed."""
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from automation import store
from core import evolution, feedback_archive, paths, route_metrics
from webui import _snapshot, api_library, api_setup, published, server


class PerformanceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        (self.data / "state").mkdir(parents=True)
        for obj, attr, value in ((paths, "DATA_ROOT", str(self.root)),
                                 (paths, "PROGRAM_ROOT", str(self.root)),
                                 (published, "_DATA_DIR", self.data)):
            scope = patch.object(obj, attr, value)
            scope.start()
            self.addCleanup(scope.stop)

    def seed(self, name, value, stamp=10):
        path = self.data / name
        path.write_text(json.dumps(value), encoding="utf8")
        os.utime(path, (stamp, stamp))
        return path

    def test_snapshot_callbacks_quality_and_single_file_reuse(self):
        self.seed("a.json", [{"id": "old", "n": 100}])
        self.seed("b.json", [{"id": "new", "n": 1}], 20)
        with patch.object(_snapshot.json, "load", wraps=json.load) as read:
            def score(rows):
                return rows[0]["n"]

            def query(**kw):
                return _snapshot.load_snapshot(self.data, "*.json", dict, ("id",), **kw)["rows"][0]

            query(quality_of=score)["id"] = "mutated"
            self.assertEqual(query(quality_of=score)["id"], "old")
            self.assertEqual(query(quality_of=score, minimal_ratio=0)["id"], "new")
            self.assertEqual(read.call_count, 2)
            self.seed("b.json", [{"id": "longer", "n": 50}], 20)
            self.assertEqual(query(quality_of=score)["id"], "longer")
            self.assertEqual(read.call_count, 3)
            self.assertEqual(query(quality_of=len)["id"], "longer")
            self.assertEqual(read.call_count, 5)
            result = _snapshot.load_snapshot(self.data, "*.json", lambda r: {"id": "custom"}, ("id",))
            self.assertEqual(result["rows"], [{"id": "custom"}])

    def test_snapshot_timestamp_matches_original_stat_rounding(self):
        path = self.seed("a.json", [{"id": 1}])
        stamp = 1798470133759679500
        os.utime(path, ns=(stamp, stamp))
        expected = datetime.fromtimestamp(path.stat().st_mtime).isoformat()
        for _ in range(2):
            result = _snapshot.load_snapshot(self.data, "*.json", dict, ("id",))
            self.assertEqual(result["generated_at"], expected)

    def test_published_copies_concurrent_hits_sidecar_rollover_and_prune(self):
        name = "published_answers_2025-01-01.json"
        self.seed(name, [{"aid": aid, "metrics": {"赞同": "10"}} for aid in ("1", "2")])
        funnel = "state/funnel_metrics.json"
        self.seed(funnel, {"1": {"impressions": 1}})
        with patch.object(published, "_engagement_rates", wraps=published._engagement_rates) as enrich:
            with ThreadPoolExecutor(6) as pool:
                results = list(pool.map(lambda _: published.load(), range(12)))
            self.assertEqual(enrich.call_count, 2)
            results[0]["rows"][0]["recent_reads_7d"] = 123
            results[0]["rows"][0]["metrics"].clear()
            self.assertNotIn("recent_reads_7d", published.load()["rows"][0])
            self.assertEqual(published.load()["rows"][0]["metrics"], {"赞同": "10"})
            self.seed(funnel, {"1": {"impressions": 1234}})
            self.assertEqual(published.load()["rows"][0]["impressions"], 1234)
            with patch.object(published, "date") as clock:
                clock.today.return_value = date(2035, 1, 2)
                published.load()
            self.assertEqual(enrich.call_count, 6)
        self.assertEqual(published.prune_aids(["1"]), 1)
        self.assertEqual([r["aid"] for r in published.load()["rows"]], ["2"])
        with patch.object(published, "_DATA_DIR", self.root):
            self.assertEqual(published.load()["total"], 0)

    def test_archive_rechecks_only_changed_files_and_caches_warnings(self):
        first = feedback_archive.save([{"aid": "abc"}], "2025-01-01")
        feedback_archive.save([{"aid": "def"}], "2025-01-02")
        path = Path(first["path"])
        with patch.object(feedback_archive, "_digest", wraps=feedback_archive._digest) as digest:
            entries, warnings = feedback_archive.load()
            entries[0]["count"] = 99
            warnings.append("mutated")
            self.assertEqual(feedback_archive.load()[0][0]["count"], 1)
            self.assertEqual(feedback_archive.load()[1], [])
            self.assertEqual(digest.call_count, 2)
            # 1) Nested row mutation must not contaminate cached archive entries.
            entries[0]["rows"][0]["aid"] = "tampered"
            self.assertEqual(feedback_archive.load()[0][0]["rows"][0]["aid"], "abc")
            # 2) Same-size + same-mtime tamper must still be detected by both
            #    direct archive load AND outer evolution caches.
            stamp = path.stat().st_mtime_ns
            fp_before = feedback_archive.fingerprint()
            path.write_text(path.read_text(encoding="utf8").replace("abc", "xyz"), encoding="utf8")
            os.utime(path, ns=(stamp, stamp))
            self.assertNotEqual(feedback_archive.fingerprint(), fp_before)
            self.assertEqual(len(feedback_archive.load()[0]), 1)
            self.assertIn("校验和", feedback_archive.load()[1][0])
            self.assertEqual(evolution.archive_status()["invalid_count"], 1)
            self.assertEqual(digest.call_count, 3)
            # 3) Explicit rebuild must reverify from disk after clearing caches.
            feedback_archive.clear_cache()
            self.assertIn("校验和", feedback_archive.load(verify=True)[1][0])
            self.assertEqual(digest.call_count, 5)
            path.unlink()
            self.assertEqual(feedback_archive.load()[1], [])

    def test_evolution_dependency_files_day_and_cutoff(self):
        key = evolution.read_fingerprint()
        for name in ("state/release_times.json", "state/published_topics.jsonl",
                     "state/account_metrics.jsonl", "state/automation/ledger.jsonl",
                     "published_answers_2025-01-01.json", "feedback_archive/tracking.json",
                     "../core/evolution_history.json", "../build_info.json"):
            (self.data / name).parent.mkdir(parents=True, exist_ok=True)
            for value in ({}, {"changed": 1}):
                self.seed(name, value)
                changed = evolution.read_fingerprint()
                self.assertNotEqual(key, changed, name)
                key = changed
        with patch.object(evolution, "datetime") as clock:
            keys = []
            for day, hour in ((1, 22), (1, 23), (2, 0)):
                clock.now.return_value = datetime(2026, 1, day, hour)
                keys.append(evolution.read_fingerprint())
            self.assertEqual(len(set(keys)), 3)

    def test_evolution_cache_nested_isolation_and_invalidation(self):
        evolution.ingest_snapshot([{"aid": "1", "likes": 6}], "2025-01-02")
        report = evolution.contract()
        report["articles"][0]["observations"][0]["likes"] = 0
        evolution.archive_status()["warnings"].append("mutated")
        with patch.object(evolution, "_load", side_effect=AssertionError("unexpected read")):
            self.assertEqual(evolution.contract()["articles"][0]["latest"]["likes"], 6)
            self.assertEqual(evolution.archive_status()["warnings"], [])
        self.assertEqual(evolution.contract(aid="2")["articles"], [])
        feedback_archive.save([{"aid": "2"}], "2025-01-03")
        self.assertEqual(evolution.archive_status()["snapshot_count"], 1)
        self.assertEqual(len(evolution.contract(aid="2")["articles"]), 1)
        node = evolution.start_refresh()
        self.assertEqual(evolution.archive_status()["refreshes"]["latest"]["status"], "running")
        evolution.finish_refresh(node["id"], status="done")
        self.assertEqual(evolution.contract()["refreshes"]["latest"]["status"], "done")

    def test_http_compact_and_default_have_separate_cache_entries(self):
        for day in range(1, 4):
            evolution.ingest_snapshot([{"aid": "1", "likes": day}], f"2025-01-0{day}")
        with TestClient(server.app) as client:
            url = "/api/evolution/feedback"
            full = client.get(url).json()
            compact = client.get(url + "?compact=1", headers={"accept-encoding": "gzip"})
            self.assertEqual(compact.headers["content-encoding"], "gzip")
            result = compact.json()
            article = result["articles"][0]
            self.assertIn("release_history", full)
            self.assertNotIn("release_history", result)
            self.assertEqual(article["observations"], full["articles"][0]["observations"][-1:])
            self.assertEqual(article["observations_count"], 3)
            self.assertFalse({"windows", "window_deltas", "horizon_observations"} & article.keys())
            self.assertEqual(client.get(url).json(), full)
            plain = client.get(url + "?compact=1", headers={"accept-encoding": "gzip;q=0"})
            self.assertNotIn("content-encoding", plain.headers)
            self.assertEqual(plain.json(), result)
            evolution.ingest_snapshot([{"aid": "1", "likes": 9}], "2025-01-04")
            self.assertEqual(client.get(url).json()["articles"][0]["latest"]["likes"], 9)
            empty = client.get(url + "?compact=1&as_of=2024-01-01").json()["articles"][0]
            self.assertEqual((empty["observations"], empty["observations_count"]), ([], 0))

    def test_fast_login_does_not_probe_or_wait_for_slow_probe(self):
        self.seed("state/account_status.json", {"Doubao": {"status": "ready"}})
        cache = {}
        with patch("config.WEB_DRIVER_NAME", "Doubao"), patch("config.LLM_MODE", "web"), \
                patch.object(api_setup, "_web_llm_cache", cache), \
                patch.object(api_setup, "_web_account_status_for", return_value={"status": "unknown"}), \
                patch.object(api_setup, "_web_llm_logged_in_for") as probe, \
                ThreadPoolExecutor(1) as pool:
            with api_setup._web_llm_cache_lock:
                result = pool.submit(api_setup.api_setup_status, fast=True).result(timeout=2)
            self.assertTrue(result["web_llm_logged_in"])
            now_ts = time.time()
            cache["Doubao"] = {"ok": False, "ts": now_ts}
            self.assertFalse(api_setup.api_setup_status(fast=True)["web_llm_logged_in"])
            # Expired positive cache must not override explicit logged-out status.
            cache["Doubao"] = {"ok": True, "ts": 0}
            with patch.object(api_setup, "_web_account_status_for",
                              return_value={"provider": "Doubao", "status": "logged_out", "checked_at": None}):
                self.assertFalse(api_setup.api_setup_status(fast=True)["web_llm_logged_in"])
            # Newer explicit logged-out evidence overrides an older fresh cache hit
            # (both numeric Unix timestamps from account_status.py and ISO strings).
            cache["Doubao"] = {"ok": True, "ts": now_ts - 60}
            with patch.object(api_setup, "_web_account_status_for",
                              return_value={"provider": "Doubao", "status": "logged_out", "checked_at": now_ts + 5}):
                self.assertFalse(api_setup.api_setup_status(fast=True)["web_llm_logged_in"])
            newer_iso = datetime.fromtimestamp(now_ts + 5, tz=timezone.utc).isoformat()
            with patch.object(api_setup, "_web_account_status_for",
                              return_value={"provider": "Doubao", "status": "logged_out", "checked_at": newer_iso}):
                self.assertFalse(api_setup.api_setup_status(fast=True)["web_llm_logged_in"])
            cache.clear()
            self.seed("state/account_status.json", {"DeepSeek": {"status": "ready"}})
            self.assertFalse(api_setup.api_setup_status(fast=True)["web_llm_logged_in"])
            probe.assert_not_called()
            self.assertEqual(api_setup._WEB_LLM_CACHE_TTL, 600)

    def test_automation_copy_filter_and_write_invalidation(self):
        store.save_plan({"enabled": True})
        store.append_ledger({"day": "1", "nested": [1]})
        plan = store.load_plan()
        plan["tasks"].clear()
        store.load_ledger()[0]["nested"].clear()
        with patch("builtins.open", side_effect=AssertionError("unexpected read")):
            self.assertTrue(store.load_plan()["tasks"])
            self.assertEqual(store.load_ledger("1")[0]["nested"], [1])
        store.save_plan({"enabled": False})
        self.assertFalse(store.load_plan()["enabled"])
        store.append_ledger({"day": "1", "nested": [2]})
        store.append_ledger({"day": "2"})
        self.assertEqual(store.load_ledger("1", 1), [{"day": "1", "nested": [2]}])

    def test_route_metrics_same_timestamp_replacement(self):
        day = "2025-01-01"
        with route_metrics._LOCK:
            store_data = {"days": {day: {"n": 1}}}
            route_metrics._save_locked(store_data, day)
            path = route_metrics._metrics_path()
            stamp = path.stat().st_mtime_ns
            route_metrics._load_locked()["days"].clear()
            with patch.object(Path, "read_text", side_effect=AssertionError("unexpected read")):
                self.assertEqual(route_metrics._load_locked(), store_data)
            store_data["days"][day]["n"] = 2
            route_metrics._save_locked(store_data, day)
            os.utime(path, ns=(stamp, stamp))
            self.assertEqual(route_metrics._load_locked(), store_data)

    def test_story_list_uses_one_scan_and_preserves_format(self):
        for name, stamp in (("story_a.md", 10), ("story_b.md", 20), ("other.md", 30)):
            self.seed(name, {}, stamp)
        with patch.object(api_library, "OUTPUT_DIR", self.data), patch("os.scandir", wraps=os.scandir) as scan:
            self.assertEqual(api_library.api_stories(), {"stories": [
                {"name": "story_b.md", "size": 2, "mtime": 20},
                {"name": "story_a.md", "size": 2, "mtime": 10},
            ]})
            scan.assert_called_once()

    def test_transient_read_errors_are_not_cached_and_preserve_metrics(self):
        store.save_plan({"enabled": True})
        store.append_ledger({"day": "2025-01-01", "key": "k1"})
        store._read_plan.cache_clear()
        store._read_ledger.cache_clear()
        with patch("builtins.open", side_effect=PermissionError("locked")):
            self.assertFalse(store.load_plan()["enabled"])
            self.assertEqual(store.load_ledger(), [])
        # Subsequent read after lock clears must load real persisted data, not cached defaults.
        self.assertTrue(store.load_plan()["enabled"])
        self.assertEqual(len(store.load_ledger()), 1)

        day = "2025-01-01"
        with route_metrics._LOCK:
            route_metrics._save_locked({"version": 1, "days": {day: {"totals": {"routes_total": 5}}}}, day)
            route_metrics._read_store.cache_clear()
        with patch.object(Path, "read_text", side_effect=PermissionError("locked")):
            route_metrics.record_route("web", provider="Doubao", now=datetime(2025, 1, 1, 12, 0))
        # Unreadable metrics file must never be overwritten with an empty store.
        with route_metrics._LOCK:
            loaded = route_metrics._load_locked()
        self.assertEqual(loaded["days"][day]["totals"]["routes_total"], 5)

    def test_snapshot_prune_rejects_symlinks_outside_data_dir(self):
        outside = self.root / "outside_secret.json"
        outside.write_text('[{"aid": "1"}, {"aid": "2"}]', encoding="utf-8")
        link = self.data / "published_answers_2025-01-01.json"
        try:
            os.symlink(outside, link)
        except OSError:
            # Windows without Developer Mode / admin privileges: simulate via mock.
            with patch.object(_snapshot, "latest_file", return_value=outside):
                self.assertEqual(_snapshot.prune_rows(self.data, "published_answers_*.json", "aid", ["1"]), 0)
            self.assertEqual(json.loads(outside.read_text(encoding="utf-8")), [{"aid": "1"}, {"aid": "2"}])
            return
        self.assertEqual(_snapshot.prune_rows(self.data, "published_answers_*.json", "aid", ["1"]), 0)
        self.assertEqual(json.loads(outside.read_text(encoding="utf-8")), [{"aid": "1"}, {"aid": "2"}])
