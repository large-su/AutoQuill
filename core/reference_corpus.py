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

from datetime import date, datetime
import glob
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import re
import sqlite3
import statistics
import tempfile
import threading

from core import paths, topic_ledger
from core.detectors import check_avoided_theme, classify_genre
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


# ============================================================
# v7.2.0 M3 多轮同作者流形范文匹配引擎（纯本地零 LLM、三层平滑降级）
# ============================================================

_EXEMPLAR_ANCIENT_RE = re.compile(
    r"古言|古代|宫斗|宅斗|权谋|侯府|王爷|世子|将军|皇上|皇帝|太后|娘娘|贵妃|"
    r"嫡女|庶女|修仙|仙侠|宗门|奴婢|衙门|嫁妆|和离|进宫|陛下|朕|本宫|朝堂|"
    r"王妃|殿下|皇子|丫鬟|嬷嬷|公公|龙族|驯龙|灵根|师尊|剑尊|宗主|江湖|武林|"
    r"圣旨|府邸|花轿|银子|铜板|郎君|夫君|妾室|庶妹"
)
_EXEMPLAR_MODERN_RE = re.compile(
    r"现代|现言|职场|都市|校园|豪门|霸总|社畜|公司|老板|地铁|手机|微信|相亲|"
    r"加班|大学|宿舍|高中|影帝|综艺|朋友圈|快递|外卖|奶茶|电梯|电脑|咖啡|"
    r"出租车|公寓|别墅|面试|工资|房租|信用卡|医院|班群|教室"
)
_EXEMPLAR_TAG_BUCKETS = (
    ("甜哭治愈", r"甜哭|甜宠|甜文|小甜文|超甜|撒娇|青梅竹马|先婚后爱|救赎|团宠|HE|破镜重圆|没人接|星光|桂子|桃李|被爱"),
    ("搞笑沙雕", r"搞笑|沙雕|爆笑|喜剧|轻喜|发疯|大病|穿书|拼好家|太后|瓜瓜|男妈妈|乐子|路人甲"),
    ("清醒大女主", r"清醒|大女主|打脸|爽文|逆袭|女性成长|反击|人间清醒|独立|敢作敢当|追妻火葬场|跻身上流|月光宝盒"),
    ("古言权谋", r"古言|古代|宫斗|宅斗|权谋|侯府|王爷|将军|换嫁|嫡女|庶妹|女官|雾失楼台|愿上青云|喜钱"),
    ("病娇偏执", r"病娇|强制爱|偏执|疯批|重力系|占有欲|攻略"),
    ("悬疑反转", r"悬疑|反转|神转折|脑洞|秘密|诡计|细思"),
    ("现实世情", r"现实|世情|家庭|婚姻|原生家庭|职场|阶层"),
)
_EXEMPLAR_TRAIL_RE = re.compile(
    r"^(?:end\.?|the\s+end\.?|收尾[。.]?|[（(\[【\-\s—]*(?:全文完|完结|完|正文完)[）)\]】\-\s—。.]*|——.*——|备案号[:：].*)$",
    re.I,
)
_EXEMPLAR_COOLDOWN_LOCK = threading.Lock()


_EXEMPLAR_EXPLICIT_ANCIENT_RE = re.compile(
    r"古言|古代|宫斗|宅斗|权谋|侯府|王爷|世子|将军|皇上|皇帝|太后|娘娘|贵妃|"
    r"嫡女|庶女|修仙|仙侠|宗门|奴婢|衙门|嫁妆|和离|进宫|陛下|朕|本宫|朝堂|"
    r"王妃|殿下|皇子|圣旨|府邸|花轿|郎君|夫君|妾室|庶妹"
)
_EXEMPLAR_EXPLICIT_MODERN_RE = re.compile(
    r"现代|现言|职场|都市|校园|豪门|霸总|社畜|公司|老板|地铁|手机|微信|相亲|"
    r"加班|大学|宿舍|高中|影帝|综艺|朋友圈|快递|外卖|奶茶|电梯|电脑|咖啡|"
    r"出租车|公寓|面试|工资|房租|信用卡|医院|班群|教室"
)
_OPAQUE_KEY_RE = re.compile(r"^ex:[0-9a-f]{16}$")


def _opaque_exemplar_id(source_key: str) -> str:
    """Deterministic opaque hash for cooldown storage (never writes titles or raw identifiers)."""
    raw = str(source_key or "").strip()
    if _OPAQUE_KEY_RE.fullmatch(raw):
        return raw
    return "ex:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def exemplar_recent_path(state_path: Path | str | None = None) -> Path:
    return Path(state_path) if state_path else Path(paths.data("data", "state", "exemplar_recent.json"))


def _read_recent_exemplar_hashes(limit: int = 15, *, state_path: Path | str | None = None) -> list[str]:
    if limit <= 0:
        return []
    path = exemplar_recent_path(state_path)
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(rows, list):
        return []
    valid = []
    for r in rows[-max(limit * 2, 1):]:
        if not isinstance(r, dict):
            continue
        kh = r.get("key_hash")
        if isinstance(kh, str) and _OPAQUE_KEY_RE.fullmatch(kh.strip()):
            valid.append(kh.strip())
    return valid[-limit:]


def record_exemplar_used(source_key: str, *, state_path: Path | str | None = None) -> None:
    """Persist strictly whitelisted {date, key_hash} in a bounded local cooldown file (zero PII/titles)."""
    key = str(source_key or "").strip()
    if not key or key == "ref_answer":
        return
    key_hash = _opaque_exemplar_id(key)
    path = exemplar_recent_path(state_path)
    with _EXEMPLAR_COOLDOWN_LOCK:
        clean_rows = []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for r in raw[-29:]:
                    if not isinstance(r, dict):
                        continue
                    d = str(r.get("date") or "").strip()
                    kh = r.get("key_hash")
                    if re.fullmatch(r"\d{4}-\d\d-\d\d", d) and isinstance(kh, str) and _OPAQUE_KEY_RE.fullmatch(kh.strip()):
                        clean_rows.append({"date": d, "key_hash": kh.strip()})
        except (OSError, ValueError):
            clean_rows = []
        clean_rows.append({"date": date.today().isoformat(), "key_hash": key_hash})
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False)
        try:
            with tmp:
                json.dump(clean_rows[-30:], tmp, ensure_ascii=False)
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _classify_exemplar_era(title: str, genre: str, body: str) -> str:
    sample = f"{title or ''} {genre or ''} {(body or '')[:1500]}"
    anc = len(_EXEMPLAR_ANCIENT_RE.findall(sample))
    mod = len(_EXEMPLAR_MODERN_RE.findall(sample))
    if mod >= 3 and anc <= 1:
        return "modern"
    if anc >= 3 and mod == 0:
        return "ancient"
    if anc > mod:
        return "ancient"
    if mod > anc:
        return "modern"
    return "unknown"


def _infer_exemplar_buckets(text: str) -> set[str]:
    s = str(text or "")
    return {name for name, pat in _EXEMPLAR_TAG_BUCKETS if re.search(pat, s)}


def _clean_exemplar_lines(full_text: str) -> list[str]:
    clean = []
    for raw in str(full_text or "").splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if ln.startswith(("《", "作者：", "作者:", "来源：", "来源:", "====", "备案号:", "备案号：", "署名：")):
            continue
        if _EXEMPLAR_TRAIL_RE.match(ln):
            continue
        clean.append(ln)
    for idx in range(len(clean) // 2, len(clean)):
        if re.match(r"^[【\[（(]*番外", clean[idx]):
            return clean[:idx]
    return clean


def _clip_segment(text: str, limit: int, *, from_end: bool = False) -> str:
    if len(text) <= limit:
        return text
    if from_end:
        chunk = text[-limit:]
        pos = max(chunk.find("。"), chunk.find("！"), chunk.find("？"), chunk.find("\n"))
        return chunk[pos + 1:].strip() if 0 <= pos <= limit // 3 else chunk.strip()
    chunk = text[:limit]
    pos = max(chunk.rfind("。"), chunk.rfind("！"), chunk.rfind("？"), chunk.rfind("\n"))
    return chunk[:pos + 1].strip() if pos >= limit // 2 else chunk.strip()


def build_manifold_turn1_text(full_text: str, target_total: int = 8200) -> str:
    """Build <=9,700-char clean real prose for M3 Turn 1 assistant voice conditioning."""
    lines = _clean_exemplar_lines(full_text)
    if not lines:
        return ""
    hard_cap = target_total + 1500
    joined = "\n\n".join(lines)
    if len(joined) <= hard_cap:
        return joined

    head_c = int(target_total * 0.58)
    mid_c = int(target_total * 0.24)
    tail_c = int(target_total * 0.18)

    # Single-line or ultra-long-paragraph fallback: slice cleanly on character/sentence boundaries
    if len(lines) < 6 or len(lines[0]) > head_c:
        h_s = _clip_segment(joined, head_c, from_end=False)
        mid_start = max(len(h_s) + 100, len(joined) // 2 - mid_c // 2)
        m_s = _clip_segment(joined[mid_start:mid_start + mid_c + 200], mid_c, from_end=False)
        t_s = _clip_segment(joined, tail_c, from_end=True)
        out = f"{h_s}\n\n【……中段过渡略……】\n\n{m_s}\n\n【……后段过渡略……】\n\n{t_s}"
        return out[:hard_cap]

    head_parts, h_len, head_end = [], 0, 0
    for i, ln in enumerate(lines):
        if head_parts and h_len + len(ln) > head_c + 300:
            break
        head_parts.append(_clip_segment(ln, head_c - h_len + 200) if len(ln) > head_c else ln)
        h_len += len(head_parts[-1])
        head_end = i + 1
        if h_len >= head_c:
            break

    mid_start = max(head_end + 2, int(len(lines) * 0.50))
    for j in range(mid_start, min(len(lines) - 5, mid_start + 15)):
        if re.match(r"^\d{1,2}$", lines[j]):
            mid_start = j
            break
    mid_parts, m_len, mid_end = [], 0, mid_start
    for i in range(mid_start, len(lines)):
        if mid_parts and m_len + len(lines[i]) > mid_c + 250:
            break
        mid_parts.append(_clip_segment(lines[i], mid_c) if len(lines[i]) > mid_c else lines[i])
        m_len += len(mid_parts[-1])
        mid_end = i + 1
        if m_len >= mid_c:
            break

    tail_parts, t_len = [], 0
    for i in range(len(lines) - 1, max(mid_end, 0) - 1, -1):
        if tail_parts and t_len + len(lines[i]) > tail_c + 250:
            break
        tail_parts.append(_clip_segment(lines[i], tail_c, from_end=True) if len(lines[i]) > tail_c else lines[i])
        t_len += len(tail_parts[-1])
        if t_len >= tail_c:
            break
    tail_parts.reverse()

    out = (
        "\n\n".join(head_parts)
        + "\n\n【……中段过渡略……】\n\n"
        + "\n\n".join(mid_parts)
        + "\n\n【……后段过渡略……】\n\n"
        + "\n\n".join(tail_parts)
    )
    return out[:hard_cap]


def _synthesize_turn1_question(genre: str, era: str, *, is_ref_fallback: bool = False) -> str:
    if is_ref_fallback:
        return "能否分享一个节奏紧凑、情绪张力很强、让人一口气看完的原创知乎短篇故事？"
    g = str(genre or "")
    if re.search(r"搞笑|沙雕|喜剧|轻喜|穿书|系统", g):
        return "有没有反套路、一本正经却笑点密布的高赞轻喜短篇故事？"
    if re.search(r"甜|宠|治愈|救赎|HE|破镜重圆|竹马", g):
        return "有没有那种细节戳心、后劲极强的深情高赞短篇故事？"
    if re.search(r"病娇|强制爱|偏执|疯批|攻略", g):
        return "有没有人物张力拉满、情绪推拉极具反差感的高赞短篇故事？"
    if re.search(r"悬疑|反转|脑洞|诡计", g):
        return "有没有前段悬念紧绷、中后段反转惊艳的高赞现实悬疑故事？"
    if era == "ancient" or re.search(r"古言|宫斗|宅斗|权谋", g):
        return "古代世家或深宫里的女子，是如何凭清醒与手腕改写自己命运的？"
    if re.search(r"大女主|清醒|反击|爽文|职场|逆袭", g):
        return "在势利与偏见环伺的环境里，清醒又有手腕的主角是怎么漂亮反杀的？"
    return "能否写一篇节奏利落、人物鲜活、读完后劲十足的高赞知乎短篇故事？"


def select_exemplar_for_manifold(
    title: str,
    *,
    topic_tags: tuple[str, ...] | list[str] = (),
    ref_answer: str = "",
    exclude_keys: set[str] | tuple[str, ...] | list[str] = (),
    mode: str | None = None,
    cooldown: int | None = None,
    db_path: Path | str | None = None,
    state_path: Path | str | None = None,
    rng: random.Random | None = None,
) -> dict | None:
    """Zero-LLM 3-tier exemplar selector for M3 Multi-Turn Assistant-Voice Conditioning.

    Tier 1 (`corpus_first`): Local SQLite Yanxuan corpus (`yanxuan_member`) matched by
        tag/keyword + strict 1,500-char era alignment + 2026/likes boost + recent cooldown.
    Tier 2 (`corpus_first` fallback or `ref_only`): Clean slice of `ref_answer` (>= 1,200c).
    Tier 3 (`off` or no source available): Returns None so Studio gracefully falls back.
    """
    from config import story as settings
    eff_mode = str(mode if mode is not None else getattr(settings, "STORY_API_EXEMPLAR_MODE", "corpus_first")).strip().lower()
    if eff_mode == "off":
        return None
    eff_cooldown = int(cooldown if cooldown is not None else getattr(settings, "STORY_API_EXEMPLAR_COOLDOWN", 15))
    excluded = {str(k).strip() for k in (exclude_keys or ()) if str(k or "").strip()}
    excluded_hashes = {_opaque_exemplar_id(k) for k in excluded if k != "ref_answer"}
    recent_hashes = set(_read_recent_exemplar_hashes(eff_cooldown, state_path=state_path))
    picker = rng or random.Random()

    q_text = f"{title or ''} {' '.join(str(t) for t in (topic_tags or ()) if t)}"
    q_buckets = _infer_exemplar_buckets(q_text)
    anc_hits = len(_EXEMPLAR_EXPLICIT_ANCIENT_RE.findall(q_text))
    mod_hits = len(_EXEMPLAR_EXPLICIT_MODERN_RE.findall(q_text))
    want_ancient = anc_hits > 0 and anc_hits >= mod_hits
    want_modern = mod_hits > 0 and mod_hits > anc_hits

    # Tier 1: Local SQLite Yanxuan member corpus (strictly read-only, never creates empty DB)
    if eff_mode == "corpus_first":
        path = Path(db_path) if db_path else corpus_db_path()
        if path.is_file():
            try:
                con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3.0)
                con.row_factory = sqlite3.Row
                try:
                    cols = {r[1] for r in con.execute("PRAGMA table_info(reference_stories)").fetchall()}
                    has_pub = "published_at" in cols
                    sel_pub = ", published_at" if has_pub else ", '' AS published_at"
                    rows = con.execute(
                        f"SELECT source_key, title, genre_hint, likes, chars, content{sel_pub} "
                        "FROM reference_stories "
                        "WHERE kind = 'yanxuan_member' AND content IS NOT NULL AND length(content) >= 4000 "
                        "ORDER BY COALESCE(likes, 0) DESC, id DESC LIMIT 300"
                    ).fetchall()
                finally:
                    con.close()
            except Exception as exc:
                log.debug("reference_corpus 范文检索跳过：%s", exc)
                rows = []

            if rows:
                high_like_count = sum(1 for r in rows if int(r["likes"] or 0) >= 8000)
                min_likes_cut = 8000 if high_like_count >= 12 else 0
                scored = []
                for r in rows:
                    skey = str(r["source_key"] or "").strip()
                    if not skey or skey in excluded or _opaque_exemplar_id(skey) in excluded_hashes:
                        continue
                    likes_i = int(r["likes"] or 0)
                    if likes_i < min_likes_cut:
                        continue
                    ex_title = str(r["title"] or "").strip()
                    ex_genre = str(r["genre_hint"] or "").strip()
                    content = str(r["content"] or "")
                    if "历史留档" in ex_genre:
                        continue
                    if check_avoided_theme(f"{ex_title}\n{content[:1500]}").get("flagged"):
                        continue
                    era = _classify_exemplar_era(ex_title, ex_genre, content)
                    if want_ancient and era != "ancient":
                        continue
                    if want_modern and era != "modern":
                        continue
                    e_text = f"{ex_title} {ex_genre} {content[:350]}"
                    sweet_adj = 0.0
                    if "甜哭" in q_text:
                        sweet_adj = (
                            2.5
                            if re.search(r"甜|宠|竹马|治愈|救赎|HE|团宠|没人接|星光|幸福|被爱", e_text)
                            else -3.0
                        )
                    e_buckets = _infer_exemplar_buckets(e_text)
                    overlap = len(q_buckets & e_buckets)
                    raw_tags = [t for t in re.split(r"[/·、,\s|｜]+", ex_genre) if len(t) >= 2]
                    raw_hit = sum(1 for t in raw_tags if t in q_text)
                    is_2026 = str(r["published_at"] or "") >= "2026-01-01"
                    score = (
                        overlap * 3.5
                        + raw_hit * 2.0
                        + sweet_adj
                        + (1.8 if is_2026 else 0.0)
                        + min(likes_i / 45000.0, 2.8)
                    )
                    scored.append((score, overlap, likes_i, era, skey, ex_title, ex_genre, content))

                if scored:
                    scored.sort(key=lambda x: x[0], reverse=True)
                    matched = [x for x in scored if x[1] >= 1]
                    pool = matched if len(matched) >= 2 else scored
                    # Search the full eligible ranked pool before relaxing cooldown
                    fresh = [x for x in pool if _opaque_exemplar_id(x[4]) not in recent_hashes]
                    candidates = list(fresh[:5] if fresh else pool[:8])
                    picker.shuffle(candidates)
                    for picked in candidates:
                        turn1_text = build_manifold_turn1_text(picked[7], target_total=8200)
                        if len(turn1_text) < 1200:
                            continue
                        if check_avoided_theme(f"{picked[5]}\n{turn1_text}").get("flagged"):
                            continue
                        return {
                            "source": "local_yanxuan",
                            "source_key": picked[4],
                            "title": picked[5],
                            "genre": picked[6],
                            "likes": picked[2],
                            "era": picked[3],
                            "turn1_question": _synthesize_turn1_question(picked[6], picked[3]),
                            "turn1_text": turn1_text,
                            "full_content": picked[7],
                        }

    # Tier 2: Fallback to clean slice of the current question's Zhihu reference answer
    if eff_mode in ("corpus_first", "ref_only") and "ref_answer" not in excluded:
        ref = str(ref_answer or "").strip()
        if len(re.sub(r"\s+", "", ref)) >= 1200:
            turn1_text = build_manifold_turn1_text(ref, target_total=8200)
            if len(turn1_text) >= 1000 and not check_avoided_theme(turn1_text).get("flagged"):
                era = _classify_exemplar_era(title, "", ref)
                return {
                    "source": "zhihu_ref_answer",
                    "source_key": "ref_answer",
                    "title": "",
                    "genre": "",
                    "likes": 0,
                    "era": era,
                    "turn1_question": _synthesize_turn1_question("", era, is_ref_fallback=True),
                    "turn1_text": turn1_text,
                    "full_content": ref,
                }

    return None
