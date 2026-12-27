"""Local deduplicated reference story corpus (Yanxuan member works & Zhihu high-upvote answers).

Stores clean full-text reference works and deterministic rhythm metrics in a
local SQLite database under ``data/reference_corpus/reference_corpus.sqlite3``
(outside Git, scoped via ``core.paths.data`` so tests overriding ``AQ_DATA_DIR``
stay isolated).

Goals:
1. Never re-read the same Yanxuan member story twice (``has_source`` / dedup by
   ``(kind, source_key)`` and ``(kind, content_sha256)``).
2. Silently archive qualifying high-upvote Zhihu reference answers collected
   during daily automation or manual relay preparation (zero extra network or
   LLM calls, never blocks or raises into the main workflow).
3. Preserve structured full texts and deterministic metrics for future offline
   re-distillation as foundation models improve.
"""

from __future__ import annotations

from datetime import datetime
import glob
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import statistics
import threading

from core import paths, topic_ledger
from core.detectors import classify_genre
from core.story_text import is_chapter_heading_line

log = logging.getLogger(__name__)

_LOCK = threading.RLock()
_SYNTHETIC_PREFIXES = ("blind-", "own-", "mystery-", "romance-")
_SENT_SPLIT_RE = re.compile(r"[。！？!?]+(?:[」』”\"])?|[：:]\s*(?=[「『“\"])")
_PAID_COL_RE = re.compile(r"paid_column/(\d+)(?:/section/(\d+))?")
_META_START_PREFIXES = (
    "#", "标题", "书名", "作者", "URL", "http", "===", "---", "来源", "专栏", "验证",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS reference_stories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    source_key TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    qid TEXT NOT NULL DEFAULT '',
    likes INTEGER,
    comments INTEGER,
    chars INTEGER NOT NULL,
    genre_hint TEXT NOT NULL DEFAULT '',
    rhythm_json TEXT NOT NULL DEFAULT '{}',
    content TEXT NOT NULL,
    source_path TEXT NOT NULL DEFAULT '',
    collected_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(kind, source_key),
    UNIQUE(kind, content_sha256)
);
CREATE INDEX IF NOT EXISTS idx_ref_stories_kind_likes
    ON reference_stories(kind, likes DESC);
CREATE INDEX IF NOT EXISTS idx_ref_stories_qid
    ON reference_stories(qid);
"""


def corpus_db_path() -> Path:
    return Path(paths.data("data", "reference_corpus", "reference_corpus.sqlite3"))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else corpus_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(_SCHEMA_SQL)
    return con


def _normalized_sha256(text: str) -> str:
    compact = re.sub(r"\s+", "", str(text or ""))
    return hashlib.sha256(compact.encode("utf-8")).hexdigest()


def strip_yanxuan_header(text: str) -> tuple[str, dict]:
    """Strip leading study metadata header lines and extract structured metadata."""
    lines = [ln.strip() for ln in str(text or "").splitlines()]
    meta: dict = {}
    start = 0
    while start < min(10, len(lines)):
        ln = lines[start]
        if not ln:
            start += 1
            continue
        if ln.startswith("#"):
            meta.setdefault("title", ln.lstrip("# ").strip())
            start += 1
            continue
        if ln.startswith(("作者:", "作者：")):
            m_a = re.search(r"作者[:：]\s*([^|｜\n]+)", ln)
            if m_a:
                meta["author"] = m_a.group(1).strip()
            m_l = re.search(r"赞同[:：]\s*(\d+)", ln)
            if m_l:
                meta["likes"] = int(m_l.group(1))
            m_c = re.search(r"评论[:：]\s*(\d+)", ln)
            if m_c:
                meta["comments"] = int(m_c.group(1))
            start += 1
            continue
        if ln.startswith(("来源:", "来源：", "URL:", "URL：")):
            m_u = re.search(r"(https?://\S+)", ln)
            if m_u:
                meta["url"] = m_u.group(1).strip()
            start += 1
            continue
        if ln.startswith(_META_START_PREFIXES):
            start += 1
            continue
        if start == 0 and len(ln) <= 22 and not any(c in ln for c in "。！？，：「“"):
            meta.setdefault("title", ln)
            start += 1
            continue
        break
    body = "\n".join(lines[start:]).strip()
    return body, meta


def compute_rhythm_metrics(text: str) -> dict:
    """Compute zero-LLM deterministic rhythm & density metrics for offline analysis."""
    raw = str(text or "").strip()
    if not raw:
        return {}
    paras = [
        ln.strip() for ln in raw.splitlines()
        if ln.strip() and not is_chapter_heading_line(ln.strip())
    ]
    if not paras:
        return {}
    sents = []
    for p in paras:
        for sp in _SENT_SPLIT_RE.split(p):
            c = re.sub(r"\s+", "", sp)
            if len(c) >= 2:
                sents.append(c)
    if not sents:
        return {}
    acc = 0
    head_paras = []
    for p in paras:
        head_paras.append(p)
        acc += len(re.sub(r"\s+", "", p))
        if acc >= 150:
            break
    para_lens = sorted(len(re.sub(r"\s+", "", p)) for p in paras)
    sent_lens = sorted(len(s) for s in sents)
    dial_paras = sum(1 for p in paras if any(q in p for q in ("「", "“", '"', "『")))

    def _pct(arr, q):
        idx = min(len(arr) - 1, max(0, int(round((len(arr) - 1) * q))))
        return arr[idx]

    return {
        "first_para": len(re.sub(r"\s+", "", paras[0])),
        "first_sent": len(sents[0]),
        "head150_paras": len(head_paras),
        "head150_avg": round(
            statistics.mean(len(re.sub(r"\s+", "", p)) for p in head_paras), 1
        ),
        "avg_para": round(statistics.mean(para_lens), 1),
        "p50_para": _pct(para_lens, 0.50),
        "p90_para": _pct(para_lens, 0.90),
        "short_para_le20_pct": round(
            sum(1 for x in para_lens if x <= 20) / len(para_lens) * 100, 1
        ),
        "avg_sent": round(statistics.mean(sent_lens), 1),
        "p50_sent": _pct(sent_lens, 0.50),
        "p90_sent": _pct(sent_lens, 0.90),
        "sent_std": round(statistics.stdev(sent_lens), 1) if len(sent_lens) > 1 else 0.0,
        "long_sent_ge35_pct": round(
            sum(1 for x in sent_lens if x >= 35) / len(sent_lens) * 100, 1
        ),
        "dial_pct": round(dial_paras / len(paras) * 100, 1),
    }


def _safe_int(val):
    if isinstance(val, bool) or val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _derive_source_key(kind: str, title: str, url: str, qid: str, sha: str) -> str:
    if kind == "yanxuan_member":
        m = _PAID_COL_RE.search(str(url or ""))
        if m:
            return f"yanxuan:{m.group(1)}:{m.group(2) or 'main'}"
        clean_title = re.sub(r"\s+", "", str(title or ""))[:40]
        return f"yanxuan:title:{clean_title or sha[:16]}"
    clean_qid = str(qid or "").strip()
    if clean_qid:
        return f"zhihu:{clean_qid}:{sha[:16]}"
    return f"zhihu:{sha[:24]}"


def record_reference_story(
    kind: str,
    title: str,
    content: str,
    *,
    source_key: str = "",
    author: str = "",
    url: str = "",
    qid: str = "",
    likes=None,
    comments=None,
    source_path: str = "",
    db_path: Path | str | None = None,
) -> dict:
    """Insert or deduplicate one reference story into the local corpus."""
    clean_kind = str(kind or "").strip()
    if clean_kind not in ("yanxuan_member", "zhihu_top_answer"):
        raise ValueError(f"Unsupported reference corpus kind: {clean_kind!r}")
    body = str(content or "").strip()
    if not body:
        return {"inserted": False, "deduplicated": False, "reason": "empty"}
    clean_title = str(title or "").strip() or "未命名"
    sha = _normalized_sha256(body)
    clean_qid = str(qid or "").strip() or (topic_ledger.canonical_qid(url) if url else "")
    key = str(source_key or "").strip() or _derive_source_key(
        clean_kind, clean_title, url, clean_qid, sha
    )
    chars = len(re.sub(r"\s+", "", body))
    genre = classify_genre(f"{clean_title}\n{body[:800]}")
    metrics = compute_rhythm_metrics(body)
    now = _now()
    likes_i = _safe_int(likes)
    comments_i = _safe_int(comments)

    with _LOCK:
        con = _connect(db_path)
        try:
            existing = con.execute(
                "SELECT id, likes, comments, url, author FROM reference_stories "
                "WHERE kind = ? AND (source_key = ? OR content_sha256 = ?) LIMIT 1",
                (clean_kind, key, sha),
            ).fetchone()
            if existing:
                # Enrich missing metadata without duplicating the story row.
                new_likes = likes_i if (likes_i is not None and (existing["likes"] is None or likes_i > existing["likes"])) else existing["likes"]
                new_comments = comments_i if (comments_i is not None and (existing["comments"] is None or comments_i > existing["comments"])) else existing["comments"]
                new_url = existing["url"] or str(url or "")
                new_author = existing["author"] or str(author or "")
                con.execute(
                    "UPDATE reference_stories SET likes = ?, comments = ?, url = ?, author = ?, updated_at = ? "
                    "WHERE id = ?",
                    (new_likes, new_comments, new_url, new_author, now, existing["id"]),
                )
                con.commit()
                return {
                    "inserted": False,
                    "deduplicated": True,
                    "source_key": key,
                    "chars": chars,
                }
            con.execute(
                """
                INSERT INTO reference_stories (
                    kind, source_key, content_sha256, title, author, url, qid,
                    likes, comments, chars, genre_hint, rhythm_json, content,
                    source_path, collected_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_kind, key, sha, clean_title, str(author or ""),
                    str(url or ""), clean_qid, likes_i, comments_i, chars,
                    genre, json.dumps(metrics, ensure_ascii=False), body,
                    str(source_path or ""), now, now,
                ),
            )
            con.commit()
            return {
                "inserted": True,
                "deduplicated": False,
                "source_key": key,
                "chars": chars,
            }
        finally:
            con.close()


def record_zhihu_reference(
    title: str,
    answer: str,
    *,
    url: str = "",
    likes=None,
    footer: dict | None = None,
    min_likes: int = 30,
    min_chars: int = 800,
    db_path: Path | str | None = None,
) -> dict | None:
    """Silently archive a qualifying Zhihu high-upvote reference answer.

    Never raises into caller workflows.
    """
    try:
        body = str(answer or "").strip()
        compact_len = len(re.sub(r"\s+", "", body))
        if compact_len < int(min_chars):
            return None
        ft = footer if isinstance(footer, dict) else {}
        eff_likes = _safe_int(likes if likes is not None else ft.get("likes"))
        if eff_likes is not None and eff_likes < int(min_likes):
            return None
        eff_comments = _safe_int(ft.get("comments"))
        eff_author = str(ft.get("author") or "").strip()
        return record_reference_story(
            "zhihu_top_answer",
            title,
            body,
            author=eff_author,
            url=str(url or ""),
            likes=eff_likes,
            comments=eff_comments,
            db_path=db_path,
        )
    except Exception as exc:  # noqa: BLE001
        log.debug("reference_corpus 静默归档跳过：%s", exc)
        return None


def _load_sibling_yanxuan_meta(txt_path: Path) -> dict:
    meta: dict = {}
    stem = txt_path.name.replace(".private.txt", "")
    # 1. Check sibling works_summary.json (e.g. yanxuan-study-20261215)
    summary_file = txt_path.parent / "works_summary.json"
    if summary_file.is_file():
        try:
            rows = json.loads(summary_file.read_text(encoding="utf-8"))
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and (
                        row.get("safe_name") == stem or row.get("title") == stem
                    ):
                        meta["title"] = row.get("title") or stem
                        authors = row.get("authors") or []
                        if isinstance(authors, list) and authors:
                            meta["author"] = "、".join(str(a) for a in authors if a)
                        if row.get("likes") is not None:
                            meta["likes"] = _safe_int(row.get("likes"))
                        if row.get("comments") is not None:
                            meta["comments"] = _safe_int(row.get("comments"))
                        if row.get("col_id") and row.get("sec_id"):
                            meta["url"] = (
                                f"https://www.zhihu.com/market/paid_column/"
                                f"{row['col_id']}/section/{row['sec_id']}"
                            )
                        break
        except Exception:
            pass
    # 2. Check sibling <stem>.member.json or <stem>-member.json
    for cand in (
        txt_path.parent / f"{stem}.member.json",
        txt_path.parent / f"{stem}-member.json",
    ):
        if not cand.is_file():
            continue
        try:
            raw = json.loads(cand.read_text(encoding="utf-8"))
            m = (
                raw.get("appContext", {})
                .get("__connectedAutoFetch", {})
                .get("manuscript", {})
                .get("data", {})
                .get("manuscriptData", {})
            )
            if isinstance(m, dict) and m:
                if m.get("title"):
                    meta.setdefault("title", str(m["title"]).strip())
                col = m.get("paid_column") or {}
                if isinstance(col, dict):
                    authors = col.get("authors") or []
                    names = []
                    for a in authors:
                        if isinstance(a, dict) and a.get("name"):
                            names.append(str(a["name"]))
                        elif isinstance(a, str) and a:
                            names.append(a)
                    if names:
                        meta.setdefault("author", "、".join(names))
                    col_id = col.get("id") or m.get("business_id")
                    sec_id = m.get("id")
                    if col_id and sec_id:
                        meta.setdefault(
                            "url",
                            f"https://www.zhihu.com/market/paid_column/{col_id}/section/{sec_id}",
                        )
        except Exception:
            pass
    return meta


def import_yanxuan_study_files(roots=None, *, db_path: Path | str | None = None) -> dict:
    """Idempotently archive local Yanxuan member study ``*.private.txt`` files."""
    if roots is None:
        base = Path(paths.PROGRAM_ROOT) / "logs"
        patterns = (
            str(base / "yanxuan-study-*" / "*.private.txt"),
            str(base / "salt-study" / "*.private.txt"),
            str(base / "growth-upgrade-*" / "*.private.txt"),
            str(base / "writer-release-*" / "*.private.txt"),
        )
        files = []
        for pat in patterns:
            files.extend(Path(p) for p in sorted(glob.glob(pat)))
    else:
        files = []
        for root in roots:
            p = Path(root)
            if p.is_file():
                files.append(p)
            elif p.is_dir():
                files.extend(sorted(p.rglob("*.private.txt")))

    imported = 0
    deduplicated = 0
    skipped = 0
    for fpath in files:
        if any(fpath.name.startswith(pre) for pre in _SYNTHETIC_PREFIXES):
            skipped += 1
            continue
        try:
            raw = fpath.read_text(encoding="utf-8").strip()
        except OSError:
            skipped += 1
            continue
        body, header_meta = strip_yanxuan_header(raw)
        if len(re.sub(r"\s+", "", body)) < 1200:
            skipped += 1
            continue
        sib_meta = _load_sibling_yanxuan_meta(fpath)
        stem = fpath.name.replace(".private.txt", "")
        title = header_meta.get("title") or sib_meta.get("title") or stem
        author = header_meta.get("author") or sib_meta.get("author") or ""
        url = header_meta.get("url") or sib_meta.get("url") or ""
        likes = header_meta.get("likes") if header_meta.get("likes") is not None else sib_meta.get("likes")
        comments = header_meta.get("comments") if header_meta.get("comments") is not None else sib_meta.get("comments")
        res = record_reference_story(
            "yanxuan_member",
            title,
            body,
            author=author,
            url=url,
            likes=likes,
            comments=comments,
            source_path=str(fpath),
            db_path=db_path,
        )
        if res.get("inserted"):
            imported += 1
        elif res.get("deduplicated"):
            deduplicated += 1
        else:
            skipped += 1
    stats = corpus_stats(db_path=db_path)
    return {
        "imported": imported,
        "deduplicated": deduplicated,
        "skipped": skipped,
        "total_yanxuan": stats.get("by_kind", {}).get("yanxuan_member", 0),
        "total": stats.get("total", 0),
    }


def has_source(kind: str, source_key: str, *, db_path: Path | str | None = None) -> bool:
    with _LOCK:
        con = _connect(db_path)
        try:
            row = con.execute(
                "SELECT 1 FROM reference_stories WHERE kind = ? AND source_key = ? LIMIT 1",
                (str(kind or ""), str(source_key or "")),
            ).fetchone()
            return row is not None
        finally:
            con.close()


def list_sources(
    kind: str | None = None,
    *,
    limit: int = 200,
    db_path: Path | str | None = None,
) -> list[dict]:
    with _LOCK:
        con = _connect(db_path)
        try:
            if kind:
                rows = con.execute(
                    "SELECT kind, source_key, title, author, url, qid, likes, comments, "
                    "chars, genre_hint, rhythm_json, collected_at "
                    "FROM reference_stories WHERE kind = ? "
                    "ORDER BY COALESCE(likes, -1) DESC, id DESC LIMIT ?",
                    (kind, int(limit)),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT kind, source_key, title, author, url, qid, likes, comments, "
                    "chars, genre_hint, rhythm_json, collected_at "
                    "FROM reference_stories "
                    "ORDER BY COALESCE(likes, -1) DESC, id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["rhythm"] = json.loads(d.pop("rhythm_json") or "{}")
                except ValueError:
                    d["rhythm"] = {}
                out.append(d)
            return out
        finally:
            con.close()


def corpus_stats(*, db_path: Path | str | None = None) -> dict:
    with _LOCK:
        con = _connect(db_path)
        try:
            rows = con.execute(
                "SELECT kind, COUNT(*) AS cnt, SUM(chars) AS total_chars "
                "FROM reference_stories GROUP BY kind"
            ).fetchall()
            by_kind = {r["kind"]: int(r["cnt"]) for r in rows}
            chars_by_kind = {r["kind"]: int(r["total_chars"] or 0) for r in rows}
            return {
                "total": sum(by_kind.values()),
                "by_kind": by_kind,
                "chars_by_kind": chars_by_kind,
                "db_path": str(Path(db_path) if db_path else corpus_db_path()),
            }
        finally:
            con.close()
