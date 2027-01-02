"""盐选列表元数据蓄水。JSON 保存观察事实，对账和筛选始终使用当前参考库。"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
import html
import math
from pathlib import Path
import re
import sqlite3
import threading
from urllib.parse import urlsplit

from core import paths, reference_corpus
from core.atomic_file import atomic_write_json, read_json_dict
from core.file_lock import exclusive_file_lock

_LOCK = threading.RLock()
_CATALOGS = ("2027-01-02_master_catalog_v3.json", "2027-01-02_master_catalog_v2.json",
             "2027-01-02_master_catalog.json", "latest_catalog.json")
_SECTION = re.compile(r"/market/paid_column/(\d+)/section/(\d+)/?$")
_BEIJING = timezone(timedelta(hours=8))
_AVOID = re.compile(
    r"入殓|殡仪|火化|火化炉|殡葬|骨灰|哭丧|守灵|出殡|灵堂|抬棺|扎纸|纸扎|纸人|冥婚|配阴婚|阴亲|"
    r"缝尸|赶尸|停尸|殓尸|法医解剖|坟头|守墓|盗墓|掘墓|下葬|棺材|寿衣|白事|送葬|灵异|鬼怪|"
    r"撞鬼|闹鬼|恶鬼|女鬼|厉鬼|画皮|鬼市|鬼屋|凶宅|中邪|驱鬼|抓鬼|道士捉鬼|风水道士|打魂|"
    r"魂归|阴阳|恐怖|惊悚|诡异|怪谈|规则怪谈|克苏鲁|丧尸|僵尸|招魂|还魂夜|冥界|阴间|地府|"
    r"阎王|鬼差|阴官|阴差|阴司|冥府|民间奇闻|民俗怪谈|通灵|招鬼|撞邪|亡魂|幽灵|冤魂|怨灵|"
    r"鬼打墙|鬼压床|绣花鞋|黄皮子|出马仙|赊刀人|活死人|尸变|死鬼|鬼夫|鬼妻|鬼新娘|冥王|判官|"
    r"孟婆|奈何桥|鬼门关|百鬼|驱邪|镇魂|笔仙|碟仙|买命|借命|替死|死人|尸体|腐尸|干尸|殉葬|"
    r"活埋|蛊虫|降头|诅咒|邪祟|阴气")
_NON_STORY = re.compile(r"^冷知识[:：]|^科普[:：]|^盘点[:：]|^如何看待|^为什么|^揭秘[:：]|真实案件|历史真相|第\s*\d+\s*[章回节]")


def pool_path() -> Path:
    return Path(paths.data("data", "reference_corpus", "yanxuan_pool.json"))


def _resolve_path(path):
    return pool_path() if path is None else Path(path)


def timestamp():
    return datetime.now().isoformat(timespec="seconds")


def _norm(title):
    return re.sub(r"\W+", "", title).lower()


def _section(url):
    try:
        parts = urlsplit(str(url or "").strip())
        if parts.netloc and parts.hostname not in ("www.zhihu.com", "zhihu.com", "m.zhihu.com"):
            return None
        return _SECTION.fullmatch(parts.path)
    except ValueError:
        return None


def _pub_date(item, section=None):
    for key in ("published_at", "publish_time", "published_time", "publish_date",
                "created_time", "created_at", "est_pub_date"):
        value = str(item.get(key) or "")
        if not value:
            continue
        try:
            if re.fullmatch(r"\d{10,13}(\.\d+)?", value):
                ts = float(value)
                day = datetime.fromtimestamp(ts / 1000 if ts >= 1e12 else ts, _BEIJING).date()
            else:
                day = date.fromisoformat(value[:10])
            if 2018 <= day.year <= 2035:
                return day.isoformat()
        except (ValueError, OverflowError, OSError):
            continue
    if section and len(section) <= 20:
        ts = (1292800000000 + (int(section) >> 22)) / 1000
        day = datetime.fromtimestamp(ts, _BEIJING).date()
        if 2018 <= day.year <= 2035:
            return day.isoformat()
    return ""


def _count(value):
    if value is None or isinstance(value, bool):
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(万|[wW])?\+?", str(value).replace(",", "").strip())
    if match:
        number = float(match[1]) * (10000 if match[2] else 1)
        if math.isfinite(number):
            return int(number)
    return None


def normalize_card(item, run_id, now=None):
    """只保留列表字段，绝不把响应对象、Cookie 或正文写入底池。"""
    if not isinstance(item, dict) or item.get("space_type") == "LongSpace" or item.get("is_mid_long"):
        return None
    match = _section(item.get("url"))
    if not match:
        return None
    col, sec = match.groups()
    title = str(item.get("title") or "").strip()
    labels = item.get("labels") or []
    if isinstance(labels, str):
        labels = [labels]
    labels = [str(label).strip() for label in labels if label]
    published = _pub_date(item, sec)
    stamp = now.isoformat(timespec="seconds") if isinstance(now, datetime) else now or timestamp()
    return {
        "url": f"https://www.zhihu.com/market/paid_column/{col}/section/{sec}",
        "source_key": f"yanxuan:{col}:{sec}", "title": title, "norm_title": _norm(title),
        "labels": list(dict.fromkeys(labels)), "likes": _count(item.get("likes")),
        "comments": _count(item.get("comments")), "desc": str(item.get("desc") or ""),
        "space_type": str(item.get("space_type") or "ShortSpace"),
        "est_pub_date": published, "pub_year": published[:4],
        "channel": str(item.get("channel") or ""), "first_seen_at": stamp,
        "last_seen_at": stamp, "first_run_id": run_id, "seen_count": 1,
    }


def merge_card(cards, card):
    old = cards.get(card["url"])
    if old is None:
        cards[card["url"]] = card.copy()
        return
    old["last_seen_at"] = max(old["last_seen_at"], card["last_seen_at"])
    old["seen_count"] += card["seen_count"]
    for key in ("likes", "comments"):
        if card[key] is not None and (old[key] is None or card[key] > old[key]):
            old[key] = card[key]
    for key in ("labels", "desc"):
        if len(card[key]) > len(old[key]):
            old[key] = card[key]
    for key in ("title", "norm_title", "est_pub_date", "pub_year", "channel"):
        if not old[key]:
            old[key] = card[key]


def block_reason(card):
    title = card.get("title", "")
    hit = _AVOID.search(" ".join([title, *card.get("labels", []), card.get("desc", "")]))
    if hit:
        return "雷区：" + hit[0]
    hit = _NON_STORY.search(title)
    return "非故事或分章连载：" + hit[0] if hit else ""


def _load_locked(path, staging_dir):
    if path.exists():
        pool = read_json_dict(path, strict=True)
        if not isinstance(pool.get("cards"), dict) or not isinstance(pool.get("runs"), list):
            raise ValueError("盐选蓄水池格式有误，已保留原文件")
        return pool
    pool = {"cards": {}, "runs": [], "updated_at": ""}
    if staging_dir is None:
        return pool
    for name in _CATALOGS:
        source = Path(staging_dir) / name
        if not source.is_file():
            continue
        catalog = read_json_dict(source, strict=True)
        items = catalog.get("all_items")
        if not isinstance(items, list) or not items:
            continue
        stamp = catalog.get("scanned_at") or timestamp()
        for item in items:
            card = normalize_card(item, "seed_initial", stamp)
            if card:
                merge_card(pool["cards"], card)
        if pool["cards"]:
            pool["updated_at"] = timestamp()
            pool["runs"].append(dict(run_id="seed_initial", mode="seed", status="done",
                                     stop_reason="", note="继承历史扫盘底池",
                                     started_at=stamp, finished_at=stamp,
                                     new_cards=len(pool["cards"]), slots_scanned=len(items), requests=0))
            atomic_write_json(path, pool)
            break
    return pool


@contextmanager
def _transaction(path, staging_dir):
    default = path is None
    path = _resolve_path(path)
    if default and staging_dir is None:
        staging_dir = path.parent / "staging"
    with _LOCK, exclusive_file_lock(path.with_suffix(".json.lock")):
        yield path, _load_locked(path, staging_dir)


def seed_from_staging_if_empty(pool_path=None, staging_dir=None):
    with _transaction(pool_path, staging_dir) as (_, pool):
        return pool


def load_pool(pool_path=None, staging_dir=None):
    return seed_from_staging_if_empty(pool_path, staging_dir)


def read_archive(db_path):
    path = Path(db_path) if db_path is not None else reference_corpus.corpus_db_path()
    rows = []
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            columns = {r["name"] for r in db.execute("PRAGMA table_info(reference_stories)")}
            if columns:
                fields = "source_key,title,likes,comments,chars,author,genre_hint,url"
                if "published_at" in columns:
                    fields += ",published_at"
                rows = [dict(r) for r in db.execute(
                    f"SELECT {fields} FROM reference_stories WHERE kind='yanxuan_member'")]
    for row in rows:
        match = _section(row["url"])
        published = _pub_date(row, match[2] if match else None)
        row.update(norm_title=_norm(row["title"] or ""), est_pub_date=published, pub_year=published[:4])
    return rows


_TIERS = ((50000, ">=50k", "uncol_50k"), (10000, "10k-50k", "uncol_10k_50k"),
          (5000, "5k-10k", "uncol_5k_10k"), (1000, "1k-5k", "uncol_1k_5k"),
          (500, "500-999", "uncol_500_999"), (0, "<500", "uncol_lt500"),
          (-1, "unknown", "uncol_unknown"))
_TIER_FIELDS = {tier: field for _, tier, field in _TIERS}


def _likes(card):
    return card["likes"] if card["likes"] is not None else -1


def _score(card, today):
    likes = _likes(card)
    published = card["est_pub_date"]
    age = (today - date.fromisoformat(published)).days if published else None
    days = max(7, age if age is not None else 3650)
    card.update(likes_tier=next(tier for floor, tier, _ in _TIERS if likes >= floor),
                qualifying=likes >= 1000 or (likes >= 500 and age is not None and 0 <= age <= 18),
                velocity=round(likes / days, 1) if likes >= 0 else None,
                comp_score=round(likes / days ** 0.55, 1) if likes >= 0 else -1.0)


def _archived_card(row, match, today):
    card = dict(labels=[], desc="", channel="", first_seen_at="", last_seen_at="",
                seen_count=0, is_latest_new=False, block_reason="", status="archived")
    if match:
        card.update(match)
    for key in ("title", "source_key"):
        card[key] = row[key] or card.get(key, "")
    link = _section(row["url"])
    if link:
        card["url"] = f"https://www.zhihu.com/market/paid_column/{link[1]}/section/{link[2]}"
    else:
        card.setdefault("url", "")
    card.update(est_pub_date=row["est_pub_date"], pub_year=row["pub_year"])
    for key in ("likes", "comments"):
        if card.get(key) is None:
            card[key] = _count(row[key])
    if not card["labels"] and row["genre_hint"]:
        card["labels"] = [row["genre_hint"]]
    card.update(chars=row["chars"], author=row["author"] or "")
    _score(card, today)
    return card


def classify_cards(raw_cards, rows, today, run_id):
    keys = {row["source_key"]: i for i, row in enumerate(rows)}
    titles = {row["norm_title"]: i for i, row in enumerate(rows) if row["norm_title"]}
    matched, candidates, cards = {}, {}, []
    for raw in raw_cards:
        card = dict(raw, is_latest_new=bool(run_id and raw["first_run_id"] == run_id))
        _score(card, today)
        title = card["norm_title"]
        i = keys.get(card["source_key"], titles.get(title))
        reason = "" if i is not None else block_reason(card)
        status = "archived" if i is not None else "blocked" if reason else "candidate"
        card.update(status=status, block_reason=reason)
        if status == "candidate":
            key = title or card["url"]
            if key not in candidates or _likes(card) > _likes(candidates[key]):
                candidates[key] = card
            continue
        if i is not None:
            previous = matched.get(i)
            if previous is None or card["source_key"] == rows[i]["source_key"]:
                matched[i] = card
            card.update(author=rows[i]["author"], chars=rows[i]["chars"])
        cards.append(card)
    cards.extend(candidates.values())
    return cards, matched


def _reconcile(pool, rows, today):
    latest = next((r for r in reversed(pool["runs"]) if r["mode"] != "seed"), None)
    run_id = latest["run_id"] if latest else ""
    cards, matched = classify_cards(pool["cards"].values(), rows, today, run_id)
    return dict(cards=cards, archived=[_archived_card(r, matched.get(i), today)
                                      for i, r in enumerate(rows)],
                latest_scan_run_id=run_id, latest_run=latest, pool_total=len(pool["cards"]),
                year_totals=Counter(c["pub_year"] or "未知" for c in pool["cards"].values()),
                updated_at=pool.get("updated_at", ""), runs=pool["runs"][:-31:-1])


def reconcile_pool(pool_path=None, db_path=None, staging_dir=None, today=None):
    pool = load_pool(pool_path, staging_dir)
    return _reconcile(pool, read_archive(db_path), today or date.today())


def _year_row():
    return dict(archived=0, uncol_10k=0, uncol_qualifying=0, blocked=0, total_pool=0,
                **dict.fromkeys(_TIER_FIELDS.values(), 0))


def _statistics(result):
    years = defaultdict(_year_row)
    for year, total in result["year_totals"].items():
        years[year]["total_pool"] = total
    for row in result["archived"]:
        years[row["pub_year"] or "未知"]["archived"] += 1
    matched = mid = 0
    for card in result["cards"]:
        stats = years[card["pub_year"] or "未知"]
        if card["status"] == "archived":
            matched += 1
        elif card["status"] == "blocked":
            stats["blocked"] += 1
        else:
            stats[_TIER_FIELDS[card["likes_tier"]]] += 1
            stats["uncol_10k"] += _likes(card) >= 10000
            stats["uncol_qualifying"] += card["qualifying"]
            # 顶部筛选计数互斥；年份图则按原始赞数分档。
            mid += card["likes_tier"] == "500-999" and not card["qualifying"]

    def total(field):
        return sum(y[field] for y in years.values())

    kpis = dict(pool_total=result["pool_total"], pool_archived_matched=matched,
                all_display_total=len(result["cards"]),
                latest_new_count=sum(c["is_latest_new"] for c in result["cards"]),
                archived_total=len(result["archived"]), latest_run=result["latest_run"],
                qualifying_unarchived=total("uncol_qualifying"), qualifying_10k_plus=total("uncol_10k"),
                mid_500_999=mid, low_lt500=total("uncol_lt500"),
                unknown_likes=total("uncol_unknown"), blocked_total=total("blocked"))
    for year in ("2026", "2025", "2024"):
        kpis["qualifying_" + year] = years.get(year, {}).get("uncol_qualifying", 0)
    order = sorted(years, key=lambda y: int(y) if y.isdigit() else 0, reverse=True)
    return kpis, [dict(year=y, **years[y]) for y in order]


def build_summary(pool_path=None, db_path=None, staging_dir=None, today=None, *,
                  scan_status=None, schedule_guard=None):
    result = reconcile_pool(pool_path, db_path, staging_dir, today)
    kpis, by_year = _statistics(result)
    return dict(pool_path=str(_resolve_path(pool_path)),
                db_path=str(db_path or reference_corpus.corpus_db_path()),
                updated_at=result["updated_at"], kpis=kpis, by_year=by_year,
                runs=result["runs"], scan_status=scan_status or {}, schedule_guard=schedule_guard or {})


def _item(card):
    item = {k: card[k] for k in (
        "title", "url", "source_key", "status", "block_reason", "est_pub_date", "pub_year",
        "likes", "comments", "velocity", "comp_score", "labels", "desc", "channel",
        "first_seen_at", "last_seen_at", "seen_count", "is_latest_new")}
    if card["status"] == "archived":
        item.update(chars=card["chars"], author=card["author"])
    elif card["status"] == "candidate":
        if card["qualifying"]:
            item["status"] = "qualifying"
        elif card["likes"] is None:
            item["status"] = "unknown_likes"
        else:
            item["status"] = "mid_likes" if card["likes"] >= 500 else "low_likes"
    return item


def list_cards(pool_path=None, db_path=None, staging_dir=None, today=None, *,
               status="qualifying", year="all", min_likes=0, q="", sort="composite",
               page=1, page_size=30):
    result = reconcile_pool(pool_path, db_path, staging_dir, today)
    rows = result["archived"] if status == "archived" else result["cards"]
    query = q.strip().lower()
    filtered = []
    for card in rows:
        candidate = card["status"] == "candidate"
        if status == "qualifying" and not (candidate and card["qualifying"]):
            continue
        if status == "candidate_all" and not candidate:
            continue
        if status == "latest_new" and not card["is_latest_new"]:
            continue
        if status == "blocked" and card["status"] != "blocked":
            continue
        if status == "low_likes" and not (candidate and not card["qualifying"] and _likes(card) >= 0):
            continue
        if year == "older":
            if not card["pub_year"] or card["pub_year"] >= "2022":
                continue
        elif year == "unknown":
            if card["pub_year"]:
                continue
        elif year != "all" and card["pub_year"] != year:
            continue
        if min_likes > 0 and _likes(card) < min_likes:
            continue
        if query and query not in " ".join([card["title"], *card["labels"], card["desc"],
                                             card["channel"], card.get("author") or ""]).lower():
            continue
        filtered.append(card)
    field = {"newest": "est_pub_date", "recent_seen": "last_seen_at"}.get(sort, "comp_score")
    filtered.sort(key=_likes if sort == "likes" else lambda c: (c[field], _likes(c)), reverse=True)
    size, page = max(10, min(100, page_size)), max(1, page)
    start = (page - 1) * size
    return dict(items=[_item(c) for c in filtered[start:start + size]], total=len(filtered),
                page=page, page_size=size, total_pages=math.ceil(len(filtered) / size))


def _plain(value):
    return html.unescape(re.sub(r"<[^>]*>", "", str(value or ""))).strip()


def _metadata(raw, channel):
    labels = raw.get("labels") or raw.get("tags") or []
    if isinstance(labels, str):
        labels = [labels]
    labels = [_plain(x.get("name") or x.get("text") if isinstance(x, dict) else x) for x in labels]
    likes = raw.get("likes", raw.get("like_count", raw.get("voteup_count")))
    if likes is None:
        hit = re.search(r"([\d.,]+\s*万?)\s*赞", str(raw.get("subtitle", "")))
        if hit:
            likes = hit[1].strip()
    return dict(raw, title=_plain(raw.get("title") or raw.get("name")),
                desc=_plain(raw.get("desc") or raw.get("description") or raw.get("excerpt")),
                labels=labels, likes=likes, comments=raw.get("comments", raw.get("comment_count")),
                channel=raw.get("channel") or channel)


def parse_page(payload, channel):
    """兼容会员页的 module_data.data、单榜返回和搜索的嵌套 object。"""
    items, filters = [], {}
    aliases = {"moduleType": "module_type", "spaceType": "space_type",
               "likeCount": "like_count", "commentCount": "comment_count",
               "isMidLong": "is_mid_long", "publishTime": "publish_time"}

    def visit(node, source):
        if isinstance(node, list):
            for child in node:
                visit(child, source)
            return
        if not isinstance(node, dict):
            return
        data = {aliases.get(k, k): v for k, v in node.items()}
        if data.get("space_type") == "LongSpace" or data.get("is_mid_long"):
            return
        head = data.get("head") or {}
        if isinstance(head, dict) and head.get("type"):
            kind = str(head["type"])
            if kind == "well" or "长篇" in str(head.get("title", "")):
                return
            source = head.get("title") or kind
            for entry in head.get("filters") or ():
                key = str(entry.get("key", ""))
                name = entry.get("name") or ""
                if key and key not in {"4", "20"} and not re.search("恐怖|惊悚|灵异|鬼", name):
                    filters[kind, key] = f"{source}/{name}"
        if data.get("module_type") in ("billboard", "today_read", "feed_card"):
            source = data["module_type"]
        url = data.get("section_url") or data.get("url") or data.get("link_url")
        col = data.get("column_id") or data.get("paid_column_id")
        if not url and data.get("section_id") and col:
            url = f'/market/paid_column/{col}/section/{data["section_id"]}'
        if url and _section(url):
            items.append(_metadata(dict(data, url=url), source))
            return
        for key, child in data.items():
            if key not in ("head", "paging", "author", "labels") and isinstance(child, (dict, list)):
                visit(child, key if key in ("billboard", "feed_card", "today_read") else source)

    visit(payload, channel)
    return items, filters


def scan_increments(cards):
    eligible = [c for c in cards if c["status"] == "candidate" and c["qualifying"]
                and c["is_latest_new"]]
    return dict(new_qualifying=len(eligible),
                new_2026_qualifying=sum(c["pub_year"] == "2026" for c in eligible),
                new_2025_qualifying=sum(c["pub_year"] == "2025" for c in eligible),
                new_10k_plus=sum(_likes(c) >= 10000 for c in eligible))


def persist_scan(delta, pool_path=None, staging_dir=None, *, run=None, rows=None):
    """合并自上次落盘以来的观察。仅收尾时按首次发现的 run_id 统计整次扫描。"""
    if not delta and run is None:
        return
    with _transaction(pool_path, staging_dir) as (path, pool):
        for card in delta.values():
            merge_card(pool["cards"], card)
        pool["updated_at"] = timestamp()
        if run is not None:
            raw = pool["cards"].values()
            cards, _ = classify_cards(raw, rows, date.today(), run["run_id"])
            new = sum(c["first_run_id"] == run["run_id"] for c in raw)
            slots = run["slots_scanned"]
            run.update(new_cards=new, finished_at=pool["updated_at"],
                       marginal_new_rate=round(new / slots, 4) if slots else 0,
                       **scan_increments(cards))
            pool["runs"].append(run)
        atomic_write_json(path, pool)
