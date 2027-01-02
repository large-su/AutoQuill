"""参考库和跨稿人名回归。全文、数据库与冷却文件均为本测试创建。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core import reference_corpus as corpus
from core.recent_names import extract_character_names, recent_character_names
from core.reference_sample import sample_reference_narrative


class ReferenceTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "archive.sqlite3"
        self.state = self.root / "最近记录.json"

    def archive(self, key, *, body=None, title="现代职场", **kwargs):
        return corpus.record_reference_story(
            "yanxuan_member", title, body or (key + "。门内传来一声叹息。" * 500),
            source_key=key, db_path=self.db, **kwargs,
        )

    def select(self):
        return corpus.select_story_references(
            "现代职场", mode="corpus_first", cooldown=15, db_path=self.db, state_path=self.state,
        )

    def test_ties_cooldown_and_late_exclusion_do_not_mix_priority_groups(self):
        self.archive("older", likes=30)
        self.archive("newer", likes=30)
        self.archive("unmatched", title="现代", likes=1000)
        self.archive("blocked", likes=2000, body="写" * 5000 + "在火葬场给死人化妆。")
        self.assertEqual([r["source_key"] for r in self.select()], ["newer", "older"])
        corpus.record_exemplar_used("newer", state_path=self.state)
        self.assertEqual([r["source_key"] for r in self.select()], ["older"])
        corpus.record_exemplar_used("older", state_path=self.state)
        self.assertEqual([r["source_key"] for r in self.select()], ["newer", "older"])

    def test_read_only_snapshot_keeps_full_text_and_skips_unreadable_rows(self):
        original = "开始。" + "长" * 30000 + "原来如此。"
        self.archive("valid", body=original, likes=5)
        self.archive("duplicate", body="《题目》\n" + original + "\n全文完", likes=2)
        self.archive("bad", likes=100)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE reference_stories SET content = CAST(X'80' AS TEXT) WHERE source_key = 'bad'")
            db.execute("UPDATE reference_stories SET rhythm_json = '{'")
        self.assertTrue(all(not item["rhythm"] for item in corpus.list_sources(db_path=self.db)))
        self.assertEqual([r["full_content"] for r in self.select()], [original])
        self.assertFalse(self.state.exists())

    def test_selection_and_final_full_text_share_one_database_snapshot(self):
        self.archive("first", likes=11)
        self.archive("second", likes=10)
        checked = []

        def inspect(text):
            checked.append(text)
            if len(checked) == 1:
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute("UPDATE reference_stories SET content = '并发修订' WHERE source_key = 'second'")
            return {"flagged": False}

        with patch.object(corpus, "check_avoided_theme", inspect):
            first, second = self.select()
        self.assertEqual(first["source_key"], "first")
        self.assertTrue(second["full_content"].startswith("second"))
        self.assertEqual(len(checked), 2)
        self.assertEqual([r["source_key"] for r in self.select()], ["first"])

    def test_conflicting_key_and_body_never_copy_metadata_to_an_unrelated_row(self):
        self.archive("a", body="原文甲", likes=3)
        self.archive("b", body="原文乙", likes=5)
        result = self.archive("a", body="原 文 乙", likes=500, author="第三人")
        self.assertTrue(result["deduplicated"])
        rows = corpus.list_sources(db_path=self.db)
        self.assertEqual([(r["source_key"], r["likes"], r["author"]) for r in rows],
                         [("b", 5, ""), ("a", 3, "")])

    def test_study_import_skips_bad_encoding_preserves_header_zero_and_first_match(self):
        self.root.joinpath("bad.private.txt").write_bytes(b"\xff\xff")
        summary = [{"safe_name": "book", "title": title, "likes": 130} for title in ("第一条", "第二条")]
        self.root.joinpath("works_summary.json").write_text(json.dumps(summary), encoding="utf8")
        self.root.joinpath("book.private.txt").write_text(
            "作者：甲｜赞同：0｜评论：" + "1" * 90 + "\n" + "长" * 1500, encoding="utf8",
        )
        stats = corpus.import_yanxuan_study_files(self.root, db_path=self.db)
        self.assertEqual((stats["imported"], stats["skipped"]), (1, 1))
        row, = corpus.list_sources(db_path=self.db)
        self.assertEqual((row["title"], row["author"], row["likes"], row["comments"]),
                         ("第一条", "甲", 0, None))

    def test_parallel_updates_keep_highest_counts_and_only_opaque_history(self):
        def write(index):
            self.archive("shared", likes=index, comments=7 - index)
            corpus.record_exemplar_used(f"秘密{index}", state_path=self.state)

        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(write, range(8)))
        row, = corpus.list_sources(db_path=self.db)
        self.assertEqual((row["likes"], row["comments"]), (7, 7))
        entries = json.loads(self.state.read_text(encoding="utf8"))
        self.assertEqual(len({r["key_hash"] for r in entries}), 8)
        for item in entries:
            self.assertEqual(set(item), {"date", "key_hash"})
            self.assertRegex(item["key_hash"], r"^ex:[0-9a-f]{16}$")

    def test_reading_v7_hash_history_does_not_rewrite_it_or_create_an_empty_lock(self):
        self.archive("a", likes=1)
        self.archive("b", likes=2)
        legacy = json.dumps([{"key_hash": corpus._opaque_exemplar_id("b"), "old": True}])
        self.state.write_text(legacy, encoding="utf8")
        self.assertEqual([r["source_key"] for r in self.select()], ["a"])
        self.assertEqual(self.state.read_text(encoding="utf8"), legacy)
        self.assertEqual(list(self.root.glob("*.lock")), [])

    def test_temporary_read_failure_cannot_replace_a_cooldown_file(self):
        corpus.record_exemplar_used("known", state_path=self.state)
        before = self.state.read_bytes()
        with patch.object(Path, "read_text", side_effect=PermissionError), self.assertRaises(PermissionError):
            corpus.record_exemplar_used("next", state_path=self.state)
        self.assertEqual(self.state.read_bytes(), before)

    def test_first_occurrence_precedes_first_name_context_and_disappearing_file_is_skipped(self):
        text = "那赵然。那赵然。沈星。沈星。沈星。赵然。"
        self.assertEqual(extract_character_names(text), ["赵然", "沈星"])
        self.assertEqual(extract_character_names("王王王。王王王。王王王。"), ["王王王"])
        valid = self.root / "story_kept.md"
        valid.write_text(text, encoding="utf8")
        with patch.object(Path, "glob", return_value=[self.root / "missing.md", valid]):
            self.assertEqual(recent_character_names(self.root), ["沈星", "赵然"])

    def test_sample_keeps_the_exact_rounding_and_all_separators(self):
        text = "0123456789" * 100
        markers = "【开头片段】\n\n{}\n\n【中间省略】\n\n【中部片段】\n\n{}\n\n【中间省略】\n\n【原文末段】\n\n{}"
        for pieces in [
            ("01", "0", "9"),
            ("012", "0", "9"),
            ("012", "90", "89"),
            ("0123", "901", "789"),
            ("012345678", "789012", "456789"),
        ]:
            expected = markers.format(*pieces)
            self.assertEqual(sample_reference_narrative(text, len(expected)), expected)
