# -*- coding: utf-8 -*-
"""Focused contract tests for the unified story-reference selector."""

from pathlib import Path
import json
import tempfile
import unittest

from core import reference_corpus as rc


def _story(seed: str) -> str:
    return "\n\n".join(
        [f"{seed}开篇的冲突在雨夜发生。"]
        + [f"{i}\n\n{seed}的人物在办公室和家门之间反复选择，终于把秘密说出口。" * 8 for i in range(1, 8)]
    )


class StoryReferenceSelectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "reference.sqlite3"
        self.state = Path(self.tmp.name) / "recent.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_local_returns_at_most_two_complete_works(self):
        for key, title, likes in (
            ("yanxuan:one", "现代职场反击", 100),
            ("yanxuan:two", "现代职场清醒", 90),
            ("yanxuan:three", "现代职场备用", 80),
        ):
            rc.record_reference_story(
                "yanxuan_member", title, _story(title), source_key=key,
                likes=likes, db_path=self.db,
            )
        refs = rc.select_story_references(
            "现代职场如何反击", topic_tags=("现代", "职场"),
            ref_answer=_story("知乎"), db_path=self.db, state_path=self.state,
        )
        self.assertEqual(len(refs), 2)
        self.assertTrue(all(r["source"] == "local_yanxuan" for r in refs))
        self.assertTrue(all(r["full_content"] for r in refs))
        self.assertEqual(len({r["source_key"] for r in refs}), 2)
        self.assertNotIn("……中段过渡略……", refs[0]["full_content"])

    def test_one_local_work_does_not_mix_zhihu_fallback(self):
        rc.record_reference_story(
            "yanxuan_member", "古代侯府", _story("古代侯府"),
            source_key="yanxuan:only", likes=100, db_path=self.db,
        )
        refs = rc.select_story_references(
            "古代侯府里的选择", topic_tags=("古言",),
            ref_answer=_story("知乎"), db_path=self.db, state_path=self.state,
        )
        self.assertEqual([r["source_key"] for r in refs], ["yanxuan:only"])

    def test_no_local_match_falls_back_and_modes_are_preserved(self):
        answer = _story("同题知乎回答")
        refs = rc.select_story_references(
            "现代职场", ref_answer=answer, mode="ref_only",
            db_path=self.db, state_path=self.state,
        )
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["source"], "zhihu_ref_answer")
        self.assertEqual(refs[0]["full_content"], answer)
        self.assertEqual(rc.select_story_references("现代职场", ref_answer=answer, mode="off"), [])

    def test_cooldown_is_opaque_and_record_call_remains_usable(self):
        rc.record_reference_story(
            "yanxuan_member", "现代职场", _story("现代职场"),
            source_key="yanxuan:private-title", db_path=self.db,
        )
        rc.record_exemplar_used("yanxuan:private-title", state_path=self.state)
        raw = self.state.read_text(encoding="utf-8")
        self.assertNotIn("private-title", raw)
        self.assertEqual(set(json.loads(raw)[0]), {"date", "key_hash"})


if __name__ == "__main__":
    unittest.main()
