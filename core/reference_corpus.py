"""严选和知乎高赞参考库。按来源及去空白正文分别去重，离线写入节奏指标。

创作检索只读已有的 SQLite 库，不创建空库，不截断原文。最近命中只保留匿名哈希。
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import date, datetime
import glob
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import statistics
import threading

from core import paths, topic_ledger
from core.atomic_file import atomic_write_json, read_json_dict
from core.detectors import check_avoided_theme, classify_genre
from core.file_lock import exclusive_file_lock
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


def _decode_text(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


@contextmanager
def _database(db_path):
    path = Path(db_path) if db_path else corpus_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK, closing(sqlite3.connect(path, timeout=10.0)) as con:
        con.row_factory = sqlite3.Row
        con.text_factory = _decode_text
        try:
            con.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError as exc:
            # 多个进程首次建库时，切换日志模式可能不等 busy_timeout 就返回 BUSY。
            # 此时沿用数据库已有模式，建表与写事务仍由 SQLite 正常等锁、报错。
            if getattr(exc, "sqlite_errorname", str(exc)) not in ("SQLITE_BUSY", "database is locked"):
                raise
        con.executescript(_SCHEMA_SQL)
        with con:
            yield con


def _safe_int(value):
    """损坏的赞评不能让整批 SQLite 导入失败。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if -(2**63) <= number < 2**63 else None


def strip_yanxuan_header(text: str) -> tuple[str, dict]:
    """去掉前十行内的学习资料头。首行无标点的短句可作为标题。"""
    lines = [line.strip() for line in str(text or "").splitlines()]
    meta = {}
    start = 0
    for line in lines[:10]:
        if line.startswith("#"):
            meta.setdefault("title", line.lstrip("# ").strip())
        elif line.startswith(("作者:", "作者：")):
            if author := re.search(r"作者[:：]\s*([^|｜\n]+)", line):
                meta["author"] = author[1].strip()
            for label, key in (("赞同", "likes"), ("评论", "comments")):
                if match := re.search(label + r"[:：]\s*(\d+)", line):
                    meta[key] = _safe_int(match[1])
        elif line.startswith(("来源:", "来源：", "URL:", "URL：")):
            if url := re.search(r"https?://\S+", line):
                meta["url"] = url[0]
        elif line and not line.startswith(_META_START_PREFIXES):
            if start or len(line) > 22 or any(c in line for c in "。！？，：「“"):
                break
            meta.setdefault("title", line)
        start += 1
    return "\n".join(lines[start:]).strip(), meta


def _compact(text):
    return "".join(text.split())


def compute_rhythm_metrics(text: str) -> dict:
    """一次统计段长、句长和对话，避免重复存储全文和句子正文。"""
    paras, sents = [], []
    head_chars = head_count = dialogue = 0
    for line in str(text or "").strip().splitlines():
        p = line.strip()
        if not p or is_chapter_heading_line(p):
            continue
        length = len(_compact(p))
        paras.append(length)
        if head_chars < 150:
            head_chars += length
            head_count += 1
        if any(q in p for q in ('「', '“', '"', '『')):
            dialogue += 1
        for part in _SENT_SPLIT_RE.split(p):
            size = len(_compact(part))
            if size >= 2:
                sents.append(size)
    if not sents:
        return {}

    first_para, first_sent = paras[0], sents[0]
    head_avg = statistics.mean(paras[:head_count])
    paras.sort()
    sents.sort()

    def pct(values, q):
        return values[round((len(values) - 1) * q)]

    return {
        "first_para": first_para,
        "first_sent": first_sent,
        "head150_paras": head_count,
        "head150_avg": round(head_avg, 1),
        "avg_para": round(statistics.mean(paras), 1),
        "p50_para": pct(paras, 0.50),
        "p90_para": pct(paras, 0.90),
        "short_para_le20_pct": round(sum(x <= 20 for x in paras) / len(paras) * 100, 1),
        "avg_sent": round(statistics.mean(sents), 1),
        "p50_sent": pct(sents, 0.50),
        "p90_sent": pct(sents, 0.90),
        "sent_std": round(statistics.stdev(sents), 1) if len(sents) > 1 else 0.0,
        "long_sent_ge35_pct": round(sum(x >= 35 for x in sents) / len(sents) * 100, 1),
        "dial_pct": round(dialogue / len(paras) * 100, 1),
    }


def _derive_source_key(kind: str, title: str, url: str, qid: str, sha: str) -> str:
    if kind == "yanxuan_member":
        m = _PAID_COL_RE.search(str(url or ""))
        if m:
            return f"yanxuan:{m.group(1)}:{m.group(2) or 'main'}"
        clean_title = _compact(title)[:40]
        return f"yanxuan:title:{clean_title or sha[:16]}"
    if qid:
        return f"zhihu:{qid}:{sha[:16]}"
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
    compact = _compact(body)
    sha = hashlib.sha256(compact.encode("utf-8")).hexdigest()
    clean_qid = str(qid or "").strip() or (topic_ledger.canonical_qid(url) if url else "")
    key = str(source_key or "").strip() or _derive_source_key(
        clean_kind, clean_title, url, clean_qid, sha
    )
    likes, comments = _safe_int(likes), _safe_int(comments)
    author, url = str(author or ""), str(url or "")
    with _database(db_path) as con:
        # 在查重前拿写锁，两个进程同时导入时也不能让后写的低赞数覆盖高值。
        con.execute("BEGIN IMMEDIATE")
        matches = con.execute(
            "SELECT id, likes, comments, url, author FROM reference_stories "
            "WHERE kind = ? AND (source_key = ? OR content_sha256 = ?)",
            (clean_kind, key, sha),
        ).fetchall()
        now = datetime.now().isoformat(timespec="seconds")
        if not matches:
            genre = classify_genre(f"{clean_title}\n{body[:800]}")
            metrics = json.dumps(compute_rhythm_metrics(body), ensure_ascii=False)
            con.execute(
                """INSERT INTO reference_stories (
                    kind, source_key, content_sha256, title, author, url, qid,
                    likes, comments, chars, genre_hint, rhythm_json, content,
                    source_path, collected_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (clean_kind, key, sha, clean_title, author, url, clean_qid, likes,
                 comments, len(compact), genre, metrics, body, str(source_path or ""), now, now),
            )
        elif len(matches) == 1:
            old = matches[0]

            def higher(field, incoming):
                previous = _safe_int(old[field])
                if incoming is None or (previous is not None and previous >= incoming):
                    return old[field]
                return incoming

            con.execute(
                "UPDATE reference_stories SET likes = ?, comments = ?, url = ?, "
                "author = ?, updated_at = ? WHERE id = ?",
                (higher("likes", likes), higher("comments", comments), old["url"] or url,
                 old["author"] or author, now, old["id"]),
            )
        # 若来源和正文分别指向两条旧记录，无法归属的元数据不写到任何一条。
    return {
        "inserted": not matches, "deduplicated": bool(matches),
        "source_key": key, "chars": len(compact),
    }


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
    """复用已采集的知乎回答，不因本地归档失败阻塞创作。"""
    try:
        body = str(answer or "").strip()
        if len(_compact(body)) < int(min_chars):
            return None
        ft = footer if isinstance(footer, dict) else {}
        count = _safe_int(likes if likes is not None else ft.get("likes"))
        if count is not None and count < int(min_likes):
            return None
        return record_reference_story(
            "zhihu_top_answer", title, body, author=str(ft.get("author") or "").strip(),
            url=str(url or ""), likes=count, comments=ft.get("comments"), db_path=db_path,
        )
    except Exception as exc:  # noqa: BLE001
        log.debug("reference_corpus 静默归档跳过：%s", exc)
        return None


def _json_rows(path, *, writing=False):
    try:
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError, RecursionError):
        return []
    except OSError:
        if writing:  # 临时读不到时不覆盖一份可能完好的记录
            raise
        return []
    return rows if isinstance(rows, list) else []


def _summary_index(directory):
    """同一批导入中每个目录只解析一次目录表。与原扫描一致，重名取第一条。"""
    index = {}
    for row in _json_rows(directory / "works_summary.json"):
        if isinstance(row, dict):
            for name in (row.get("safe_name"), row.get("title")):
                if isinstance(name, str):
                    index.setdefault(name, row)
    return index


def _add_column_url(meta, column, section):
    if column and section:
        meta.setdefault("url", f"https://www.zhihu.com/market/paid_column/{column}/section/{section}")


def _study_meta(path, summaries):
    directory = path.parent
    stem = path.name.replace(".private.txt", "")
    if directory not in summaries:
        summaries[directory] = _summary_index(directory)
    row = summaries[directory].get(stem)
    meta = {}
    if row is not None:
        meta["title"] = row.get("title") or stem
        authors = row.get("authors")
        if isinstance(authors, list) and authors:
            meta["author"] = "、".join(str(a) for a in authors if a)
        for key in ("likes", "comments"):
            if row.get(key) is not None:
                meta[key] = _safe_int(row[key])
        _add_column_url(meta, row.get("col_id"), row.get("sec_id"))

    for suffix in (".member.json", "-member.json"):
        try:
            data = read_json_dict(directory / (stem + suffix))
        except RecursionError:
            continue
        for field in ("appContext", "__connectedAutoFetch", "manuscript", "data", "manuscriptData"):
            data = data.get(field) if isinstance(data, dict) else None
        if not isinstance(data, dict) or not data:
            continue
        if data.get("title"):
            meta.setdefault("title", str(data["title"]).strip())
        column = data.get("paid_column") or {}
        if not isinstance(column, dict):
            continue
        authors = column.get("authors")
        if isinstance(authors, list):
            names = [a.get("name") if isinstance(a, dict) else a for a in authors]
            names = [name for name in names if isinstance(name, str) and name]
            if names:
                meta.setdefault("author", "、".join(names))
        _add_column_url(meta, column.get("id") or data.get("business_id"), data.get("id"))
    return meta


def _study_files(roots):
    if roots is None:
        base = Path(paths.PROGRAM_ROOT) / "logs"
        for folder in ("yanxuan-study-*", "salt-study", "growth-upgrade-*", "writer-release-*"):
            yield from map(Path, sorted(glob.glob(str(base / folder / "*.private.txt"))))
        return
    if isinstance(roots, (str, Path)):
        roots = (roots,)
    for root in roots:
        path = Path(root)
        if path.is_file():
            yield path
        elif path.is_dir():
            yield from sorted(path.rglob("*.private.txt"))


def import_yanxuan_study_files(roots=None, *, db_path: Path | str | None = None) -> dict:
    """按旧目录顺序、文件头优先的规则，幂等导入本地严选学习资料。"""
    summaries = {}
    counts = {"imported": 0, "deduplicated": 0, "skipped": 0}
    for path in _study_files(roots):
        if path.name.startswith(_SYNTHETIC_PREFIXES):
            counts["skipped"] += 1
            continue
        try:
            body, header = strip_yanxuan_header(path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError):
            counts["skipped"] += 1
            continue
        if len(_compact(body)) < 1200:
            counts["skipped"] += 1
            continue
        meta = _study_meta(path, summaries)
        meta.update((key, value) for key, value in header.items() if value or value == 0)
        title = meta.pop("title", None) or path.name.replace(".private.txt", "")
        try:
            result = record_reference_story(
                "yanxuan_member", title, body, source_path=str(path), db_path=db_path, **meta,
            )
        except UnicodeError:  # sidecar 中的孤立代理字符不能写入 SQLite
            counts["skipped"] += 1
            continue
        counts["imported" if result["inserted"] else "deduplicated"] += 1
    stats = corpus_stats(db_path=db_path)
    return {
        **counts,
        "total_yanxuan": stats["by_kind"].get("yanxuan_member", 0),
        "total": stats["total"],
    }


def has_source(kind: str, source_key: str, *, db_path: Path | str | None = None) -> bool:
    with _database(db_path) as con:
        return con.execute(
            "SELECT 1 FROM reference_stories WHERE kind = ? AND source_key = ?",
            (str(kind or ""), str(source_key or "")),
        ).fetchone() is not None


def list_sources(
    kind: str | None = None,
    *,
    limit: int = 200,
    db_path: Path | str | None = None,
) -> list[dict]:
    where = "WHERE kind = ?" if kind else ""
    params = (kind, int(limit)) if kind else (int(limit),)
    with _database(db_path) as con:
        rows = con.execute(
            "SELECT kind, source_key, title, author, url, qid, likes, comments, "
            f"chars, genre_hint, rhythm_json, collected_at FROM reference_stories {where} "
            "ORDER BY COALESCE(likes, -1) DESC, id DESC LIMIT ?", params,
        )
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["rhythm"] = json.loads(item.pop("rhythm_json") or "{}")
            except (ValueError, TypeError, RecursionError):
                item["rhythm"] = {}
            out.append(item)
        return out


def corpus_stats(*, db_path: Path | str | None = None) -> dict:
    with _database(db_path) as con:
        rows = con.execute(
            "SELECT kind, COUNT(*) AS cnt, SUM(chars) AS total_chars "
            "FROM reference_stories GROUP BY kind"
        ).fetchall()
    by_kind = {r["kind"]: int(r["cnt"]) for r in rows}
    return {
        "total": sum(by_kind.values()),
        "by_kind": by_kind,
        "chars_by_kind": {r["kind"]: int(r["total_chars"] or 0) for r in rows},
        "db_path": str(Path(db_path) if db_path else corpus_db_path()),
    }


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
# 题目只用明确的时代信号，正文可额外采信语境。两者共用相同的平局规则。
_EXEMPLAR_ANCIENT_RE = re.compile(
    _EXEMPLAR_EXPLICIT_ANCIENT_RE.pattern
    + r"|丫鬟|嬷嬷|公公|龙族|驯龙|灵根|师尊|剑尊|宗主|江湖|武林|银子|铜板"
)
_EXEMPLAR_MODERN_RE = re.compile(_EXEMPLAR_EXPLICIT_MODERN_RE.pattern + "|别墅")
_OPAQUE_KEY_RE = re.compile(r"^ex:[0-9a-f]{16}$")


def _opaque_exemplar_id(source_key: str) -> str:
    """Deterministic opaque hash for cooldown storage (never writes titles or raw identifiers)."""
    raw = str(source_key or "").strip()
    if _OPAQUE_KEY_RE.fullmatch(raw):
        return raw
    return "ex:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def exemplar_recent_path(state_path: Path | str | None = None) -> Path:
    return Path(state_path) if state_path else Path(paths.data("data", "state", "exemplar_recent.json"))


@contextmanager
def _cooldown_lock(path, *, writing):
    # Windows 不允许替换仍在被读的文件。已有锁时读写共用它，但纯检索不创建状态文件。
    lock = path.with_name(path.name + ".lock")
    with _EXEMPLAR_COOLDOWN_LOCK:
        if writing or lock.is_file():
            with exclusive_file_lock(lock):
                yield
        else:
            yield


def _recent_entries(path, count, *, writing=False):
    for row in _json_rows(path, writing=writing)[-count:]:
        if not isinstance(row, dict):
            continue
        key = row.get("key_hash")
        if isinstance(key, str) and _OPAQUE_KEY_RE.fullmatch(key.strip()):
            yield str(row.get("date") or "").strip(), key.strip()


def _read_recent_exemplar_hashes(limit: int = 15, *, state_path: Path | str | None = None) -> list[str]:
    if limit <= 0:
        return []
    path = exemplar_recent_path(state_path)

    def hashes():
        return [key for _, key in _recent_entries(path, 2 * limit)][-limit:]

    try:
        with _cooldown_lock(path, writing=False):
            return hashes()
    except OSError:  # 只读目录无法以写入模式打开锁文件时，仍可读取已有记录。
        return hashes()


def record_exemplar_used(source_key: str, *, state_path: Path | str | None = None) -> None:
    """跨进程串行更新最近 30 条记录，只允许日期与匿名哈希落盘。"""
    key = str(source_key or "").strip()
    if not key or key == "ref_answer":
        return
    path = exemplar_recent_path(state_path)
    with _cooldown_lock(path, writing=True):
        rows = [
            {"date": day, "key_hash": digest}
            for day, digest in _recent_entries(path, 29, writing=True)
            if re.fullmatch(r"\d{4}-\d\d-\d\d", day)
        ]
        rows.append({"date": date.today().isoformat(), "key_hash": _opaque_exemplar_id(key)})
        atomic_write_json(path, rows, indent=None)


def _era(text, *, question=False):
    ancient = _EXEMPLAR_EXPLICIT_ANCIENT_RE if question else _EXEMPLAR_ANCIENT_RE
    modern = _EXEMPLAR_EXPLICIT_MODERN_RE if question else _EXEMPLAR_MODERN_RE
    difference = len(ancient.findall(text)) - len(modern.findall(text))
    if difference:
        return "ancient" if difference > 0 else "modern"
    return "" if question else "unknown"


def _infer_exemplar_buckets(text: str) -> set[str]:
    return {name for name, pat in _EXEMPLAR_TAG_BUCKETS if re.search(pat, text)}


def _clean_exemplar(text):
    if not isinstance(text, str):
        return ""
    clean = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("作者：", "作者:", "来源：", "来源:", "====", "备案号:", "备案号：", "署名：")):
            continue
        if (not clean and re.fullmatch(r"《[^》]+》", line)) or _EXEMPLAR_TRAIL_RE.match(line):
            continue
        clean.append(line)
    return "\n\n".join(clean)


def _load_body(con, row_id):
    # 正文不进入 SQLite 排序临时表。按主键只读取当前需要清洗、检查的那篇。
    row = con.execute("SELECT content FROM reference_stories WHERE id = ?", (row_id,)).fetchone()
    return _clean_exemplar(row[0])


def _rank_candidates(con, query, recent):
    wanted = _era(query, question=True)
    buckets = _infer_exemplar_buckets(query)
    rows = con.execute(
        "SELECT id, source_key, title, likes, genre_hint FROM reference_stories "
        "WHERE kind = 'yanxuan_member' AND content IS NOT NULL "
        "ORDER BY COALESCE(likes, 0) DESC, id DESC LIMIT 500"
    )
    for row in rows:
        key = row["source_key"]
        genre = str(row["genre_hint"] or "").strip()
        if not isinstance(key, str) or not key.strip() or "历史留档" in genre:
            continue
        body = _load_body(con, row["id"])
        if len(_compact(body)) < 1200:
            continue
        title = str(row["title"] or "").strip()
        era = _era(f"{title} {genre} {body[:1500]}")
        if wanted and era not in (wanted, "unknown"):
            continue
        tags = re.split(r"[/·、,，\s|｜]+", genre)
        hits = sum(1 for tag in tags if len(tag) >= 2 and tag in query)
        if buckets:
            hits += len(buckets & _infer_exemplar_buckets(f"{title} {genre} {body[:1200]}"))
            if not hits and era != wanted:
                continue
        key = key.strip()
        likes = _safe_int(row["likes"]) or 0
        # 先选有题材命中的组，再选该组中未冷却的子集。两层均有空池回退。
        group = (bool(hits), _opaque_exemplar_id(key) not in recent)
        rank = (group, era == wanted, 4000 <= len(body) <= 15000, hits, likes)
        yield rank, row["id"], {
            "source": "local_yanxuan", "source_key": key, "title": title,
            "genre": genre, "likes": likes, "era": era,
        }


def _local_pair(path, query, recent):
    # 只为排序保存元数据。按排名在同一个只读快照中取回全文，逐篇检查到篇尾。
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3.0)) as con:
        con.row_factory = sqlite3.Row
        con.text_factory = _decode_text
        con.execute("BEGIN")
        ranked = sorted(_rank_candidates(con, query, recent), key=lambda item: item[0], reverse=True)
        pair = []
        chosen_group = None
        for rank, row_id, item in ranked:
            if pair:
                if rank[0] != chosen_group:
                    break
                era = pair[0]["era"]
                if era != "unknown" and item["era"] not in ("unknown", era):
                    continue
            body = _load_body(con, row_id)
            if pair and body == pair[0]["full_content"]:
                continue
            if check_avoided_theme(f"{item['title']}\n{body}").get("flagged"):
                continue
            chosen_group = rank[0]
            item["full_content"] = body
            pair.append(item)
            if len(pair) == 2:
                break
        return pair


def select_story_references(
    title: str,
    *,
    topic_tags: tuple[str, ...] | list[str] = (),
    ref_answer: str = "",
    mode: str | None = None,
    cooldown: int | None = None,
    db_path: Path | str | None = None,
    state_path: Path | str | None = None,
) -> list[dict]:
    """优先使用一到两篇完整严选原作；没有合适原作时才使用同题知乎回答。"""
    from config import story as settings

    if mode is None:
        mode = getattr(settings, "STORY_API_EXEMPLAR_MODE", "corpus_first")
    mode = str(mode).strip().lower()
    if mode == "off":
        return []
    if mode != "ref_only":
        path = Path(db_path) if db_path else corpus_db_path()
        if path.is_file():
            if cooldown is None:
                cooldown = getattr(settings, "STORY_API_EXEMPLAR_COOLDOWN", 15)
            recent = set(_read_recent_exemplar_hashes(int(cooldown), state_path=state_path))
            tags = " ".join(str(t) for t in (topic_tags or ()) if t)
            try:
                pair = _local_pair(path, f"{title or ''} {tags}".strip(), recent)
                if pair:
                    return pair
            except (OSError, sqlite3.Error) as exc:
                log.debug("reference_corpus 范文检索跳过：%s", exc)

    body = _clean_exemplar(str(ref_answer or ""))
    if len(_compact(body)) < 1200 or check_avoided_theme(body).get("flagged"):
        return []
    return [{
        "source": "zhihu_ref_answer", "source_key": "ref_answer", "title": str(title or ""),
        "genre": "", "likes": None, "era": _era(f"{title or ''}  {body[:1500]}"),
        "full_content": body,
    }]
