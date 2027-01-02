"""旧文件、异常中断、并发和人工编辑的兼容性。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from applications.zhihu_story import author_profiler, collector
from automation import store
from core import atomic_file, checkin, jsonl, paths, topic_ledger


class HistoricalFilesTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        scope = patch.object(paths, "DATA_ROOT", directory.name)
        scope.start()
        self.addCleanup(scope.stop)

    def test_windows_reader_releases_target_without_replaying_the_writer(self):
        path = self.root / "schedule.json"
        path.write_bytes(b"old")
        replace = os.replace
        sources = []

        def busy_once(source, target):
            sources.append(source)
            self.assertEqual(path.read_bytes(), b"old")
            if len(sources) == 1:
                exc = PermissionError("busy")
                exc.winerror = 32
                raise exc
            replace(source, target)

        with patch.object(os, "replace", side_effect=busy_once), patch.object(os, "fsync", wraps=os.fsync) as sync:
            atomic_file.atomic_write_json(path, {"count": 2})
        sync.assert_called_once()
        self.assertEqual(len(sources), 2)
        self.assertEqual(sources[0], sources[1])
        self.assertEqual(json.loads(path.read_text()), {"count": 2})

    def test_permanently_locked_file_is_preserved(self):
        path = self.root / "schedule.json"
        path.write_bytes(b"old")
        exc = PermissionError("still open")
        exc.winerror = 5
        with patch.object(os, "replace", side_effect=exc), patch("core.atomic_file.time.sleep"), \
                self.assertRaises(PermissionError):
            atomic_file.atomic_write_json(path, {"count": 2})
        self.assertEqual(path.read_bytes(), b"old")
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_old_last_line_isolated_even_if_missing_newline_or_invalid(self):
        file = self.root / "ledger.jsonl"
        for old in (b'{"id":0}', b'{"id":0}\r\n', b'{"id":0}\n{"damaged":', b'{"id":0}\n\xff'):
            file.write_bytes(old)
            self.assertEqual(jsonl.append_rows(file, ({"id": n} for n in (1, 2))), 2)
            self.assertTrue(file.read_bytes().startswith(old))
            self.assertEqual(list(jsonl.iter_rows(file)), [{"id": n} for n in range(3)])

    def test_no_empty_append_or_concurrent_partial_lines(self):
        path = self.root / "ledger.jsonl"
        self.assertEqual(jsonl.append_rows(path, []), 0)
        self.assertFalse(path.exists())
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda i: jsonl.append_row(path, {"i": i, "s": "正文" * 3500}), range(50)))
        rows = list(jsonl.iter_rows(path, include_invalid=True))
        self.assertCountEqual([row["i"] for row in rows], range(50))
        self.assertTrue(all(len(row["s"]) == 7000 for row in rows))

    def test_storylib_delete_preserves_unknown_fields_bad_lines_and_manual_spacing(self):
        path = self.root / "library.jsonl"
        keep = b'\xef\xbb\xbf{ "title": "x", "author":"kept", "unknown":true }\r\n\xff\n[]\n{partial\n'
        url = "https://www.zhihu.com/question/98/answer/12"
        path.write_bytes(keep + json.dumps({"author": "remove", "answer_url": url + "?etc"}).encode())
        with patch.object(collector, "STORY_LIB", str(path)):
            self.assertEqual(collector.delete_stories(url=url + "#faq"), 1)
            self.assertEqual(path.read_bytes(), keep)
            self.assertEqual(collector.delete_stories(author="missing"), 0)
            self.assertEqual(path.read_bytes(), keep)
            with patch("core.atomic_file.os.replace", side_effect=PermissionError), self.assertRaises(OSError):
                collector.delete_stories(author="kept")
            self.assertEqual(path.read_bytes(), keep)
            self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_collection_deduplicates_one_page_and_bypasses_invalid_library_rows(self):
        path = self.root / "library.jsonl"
        path.write_bytes(b'[]\n\xff\n{"author":"x","answer":5,"footer":"old"}')
        from unittest.mock import Mock
        browser = Mock()
        url = "https://www.zhihu.com/question/99/answer/12"
        browser.get_author_answer_links.return_value = [{"href": url}, {"href": url + "?x"}]
        browser.get_author_answer.return_value = dict(title="题", answer="新" * 300,
                                                       footer={"answer_url": url})
        with patch.object(collector, "_scroll_load_more", return_value=[]), \
                patch.object(collector, "detect_author", return_value="x"):
            result = collector.collect_author_stories("https://www.zhihu.com/people/x/answers",
                                                      count=3, out_file=path, browser=browser)
        browser.get_author_answer.assert_called_once()
        self.assertEqual(len(result["collected"]), 1)
        self.assertEqual(len(author_profiler.load_author_stories("x", source=path)), 1)

    def test_broken_signature_write_cannot_damage_an_existing_profile(self):
        profile = {"author": "甲/乙", "signature": {"style": "旧签名"}}
        saved = Path(author_profiler.save_profile(profile, self.root))
        self.assertEqual(saved.name, "甲_乙.json")
        with patch("core.atomic_file.os.replace", side_effect=OSError), self.assertRaises(OSError):
            author_profiler.save_profile({**profile, "signature": {}}, self.root)
        self.assertEqual(author_profiler.load_author_profile("甲/乙", self.root), profile)

    def test_publication_marker_survives_a_damaged_previous_line(self):
        file = store.ledger_file()
        file.write_bytes(b'{"key":"old"}\n\xff')
        row = dict(key="job", started_at="2026-12-29T11:00:00", type="publish_drafts",
                   publication_pending={"qid": "12", "fingerprint": "text", "account": "owner"})
        store.append_ledger(row)
        self.assertEqual(store.pending_publications("owner"), {"12": {"text"}})
        self.assertEqual(store.load_ledger(), [{"key": "old"}, row])
        self.assertEqual(store.pending_publications("other"), {})

    def test_replaced_ledger_invalidates_index_even_with_same_size_and_timestamp(self):
        file = store.ledger_file()
        store.append_ledger({"key": "x", "day": "d"})
        self.assertEqual(store.load_ledger("d")[0]["key"], "x")
        self._replace(file, b'"x"', b'"y"')
        self.assertEqual(store.load_ledger("d")[0]["key"], "y")
        topic_ledger.record("https://www.zhihu.com/question/123")
        self.assertTrue(topic_ledger.is_published("123"))
        self._replace(topic_ledger._ledger_path(), b"question/123", b"question/987")
        self.assertFalse(topic_ledger.is_published("123"))
        self.assertTrue(topic_ledger.is_published("987"))

    @staticmethod
    def _replace(path, old, new):
        copy = path.with_suffix(".swap")
        ts = path.stat().st_mtime_ns
        copy.write_bytes(path.read_bytes().replace(old, new))
        os.utime(copy, ns=(ts, ts))
        copy.replace(path)

    def test_checkin_reads_recoverable_state_and_keeps_legacy_reply_keys(self):
        path = Path(checkin.state_path())
        path.write_text(json.dumps({"date": date.today().isoformat(), "done": 1, "tried": {},
                                    "tasks": [], "custom": 42}), encoding="utf-8")
        state = checkin.load_state()
        self.assertEqual((state["tried"], state["tasks"], state["custom"]), ([], {}, 42))
        Path(checkin.replies_path()).write_bytes(b'{"key":"a","sent":true}\n\xff')
        checkin.append_reply({"key": "b", "dry_run": True})
        checkin.append_reply({"key": "c", "attempted": True})
        self.assertEqual(checkin.replied_keys(), {"a", "c"})
        self.assertEqual(checkin.dryrun_keys(), {"b"})
