"""已发布内容数据看板数据层。

负责：读取知乎创作中心已发布内容快照（data/published_answers_*.json）、
从创作中心完整滚动抓取并落盘、数值/日期归一化、筛选搜索排序、汇总。
零 UI 依赖；由 webui/server.py 的 /api/dashboard 系列端点调用。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import threading
from datetime import date, datetime
from pathlib import Path
from statistics import median

from core import paths
from webui import _snapshot as _snap

log = logging.getLogger(__name__)

# 用户数据目录：源码态=项目根/data，安装版=%APPDATA%/AutoQuill/data
# （不能用 __file__ 相对路径——安装版会把快照写进 _internal 安装目录）
_DATA_DIR = Path(paths.data("data"))
_URL = "https://www.zhihu.com/creator/manage/creation/answer"
_FEEDBACK_REFRESH_LOCK = threading.Lock()
_MAX_SCROLL_ROUNDS = 500
_SCROLL_BUDGET_SECONDS = 600
_LOAD_CACHE_LOCK = threading.Lock()
_LOAD_CACHE = {}


def _invalidate_load_cache():
    with _LOAD_CACHE_LOCK:
        _LOAD_CACHE.clear()


# 抽卡片 JS：每张 .CreationManage-CreationCard 提取 id/标题/发布/正文/互动
_EXTRACT_JS = r"""
() => {
  const out = [];
  document.querySelectorAll('.CreationManage-CreationCard').forEach(card => {
    const a = card.querySelector('a[href*="/answer/"]');
    const href = a ? a.href : '';
    const m = href.match(/answer\/(\d+)/);
    const titleEl = card.querySelector('.CreationCardTitle-wrapper span');
    const pubEl = card.querySelector('[data-tooltip]');
    const textEl = card.querySelector('.CreationCardContent-text span');
    const metrics = {};
    card.querySelectorAll('div').forEach(d => {
      const t = (d.innerText || '').replace(/\s+/g, '').trim();
      if (/^(阅读|赞同|评论|收藏|喜欢)$/.test(t) && !metrics[t]) {
        const parent = d.parentElement;
        let valEl = null;
        if (parent) {
          const kids = Array.from(parent.querySelectorAll(':scope > div, :scope > span'));
          const idx = kids.indexOf(d);
          valEl = kids[idx - 1] || kids[idx + 1] || parent.querySelector('div');
        }
        metrics[t] = valEl ? (valEl.innerText || '').replace(/[\u200b-\u200d\ufeff]/g, '').trim() : '';
      }
    });
    // 兜底：整卡文本按「值+标签 / 标签+值」抓取，兼容知乎页面结构小版本差异
    if (Object.keys(metrics).length < 5) {
      const text = (card.innerText || '').replace(/\s+/g, '').replace(/[\u200b-\u200d\ufeff]/g, '');
      const grab = (label) => {
        const hit = text.match(new RegExp('(\\d+(?:\\.\\d+)?(?:万|千|w|k|W|K)?)' + label))
                 || text.match(new RegExp(label + '(\\d+(?:\\.\\d+)?(?:万|千|w|k|W|K)?)'));
        return hit ? hit[1] : '';
      };
      ['阅读', '赞同', '评论', '收藏', '喜欢'].forEach((l) => { if (!metrics[l]) metrics[l] = grab(l); });
    }
    out.push({
      aid: m ? m[1] : '',
      url: href,
      title: titleEl ? (titleEl.innerText || '').trim() : '',
      publish: pubEl ? (pubEl.getAttribute('data-tooltip') || '').replace(/^发布于\s*/, '') : '',
      content: textEl ? (textEl.innerText || '').trim() : '',
      metrics: metrics,
    });
  });
  return out;
}
"""


def _to_number(v):
    """把互动值解析为整数：'30'->30，'1.1 万'->11000，'2.3 千'->2300。"""
    if v is None:
        return 0
    s = str(v).replace(" ", "").strip()
    if not s:
        return 0
    m = re.match(r"^([\d.]+)(万|千|[wWkK]?)$", s)
    if not m:
        try:
            return int(float(s))
        except ValueError:
            return 0
    n = float(m.group(1))
    unit = m.group(2)
    if unit in ("万", "w", "W"):
        n *= 10000
    elif unit in ("千", "k", "K"):
        n *= 1000
    return int(n)


# 近期 tooltip 形如 "08-22 14:47"（无年份），较早形如 "2022-01-02 13:21"。
# 无年份的按最近 2 年推断：取当前年；若未来于今天则归属前一年。
_FULL_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_MMDD = re.compile(r"^(\d{2})-(\d{2})")


def _norm_date(s):
    """归一化为 YYYY-MM-DD（用于排序/筛选），无法识别返回 ''。"""
    s = (s or "").strip()
    m = _FULL_DATE.match(s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = _MMDD.match(s)
    if m:
        now = datetime.now()
        y = now.year
        cand = f"{y}-{m.group(1)}-{m.group(2)}"
        try:
            if datetime.strptime(cand, "%Y-%m-%d") > now.replace(hour=23, minute=59):
                y -= 1
                cand = f"{y}-{m.group(1)}-{m.group(2)}"
        except ValueError:
            pass
        return cand
    return ""


# 题材分类统一在 core/detectors.py（看板、反馈闭环、选题加权共用）。
# 此处只保留 re-export，保证既有 import（含历史规则语义）不受影响。
from core.detectors import GENRE_RULES, classify_genre  # noqa: F401


def genre_of(r):
    """按标题 + 正文开头识别题材，返回规则名或「其他」。"""
    return classify_genre(
        (r.get("title") or "") + " " + (r.get("content") or ""))


def _normalize_row(r):
    m = r.get("metrics") or {}
    row = {
        "aid": str(r.get("aid") or ""),
        "url": r.get("url") or "",
        "title": (r.get("title") or "").strip(),
        "publish": (r.get("publish") or "").strip(),
        "publish_date": _norm_date(r.get("publish")),
        "content": (r.get("content") or "").strip(),
        "reads": _to_number(m.get("阅读")),
        "likes": _to_number(m.get("赞同")),
        "comments": _to_number(m.get("评论")),
        "collects": _to_number(m.get("收藏")),
        "favors": _to_number(m.get("喜欢")),
        # 保留原始指标，区分「页面明确显示 0」与「没有取到该指标」。
        "metrics": dict(m),
    }
    row["genre"] = genre_of(row)
    return row


def _latest_file():
    """返回最新的 published_answers_*.json（按修改时间），无则 None。"""
    return _snap.latest_file(_DATA_DIR, "published_answers_*.json")


def _coerce_row(r):
    """兼容两种快照行格式：
    - 原始行：含 metrics 字典（老格式）→ 走 _normalize_row
    - 已归一化行：扁平字段 reads/likes/...（当前 scrape 落盘格式）→ 直接补齐 genre
    """
    if isinstance(r.get("metrics"), dict):
        return _normalize_row(r)
    if r.get("genre") is None:
        r = dict(r)
        r["genre"] = genre_of(r)
    return r


def _engagement_rates(r):
    """补充赞读比、正文预览，并按发布天数归一互动。

    在原行上追加 likes_per_day / reads_per_day / engagement_per_day
    （互动分 = 赞 + 3×评 + 2.5×藏 + 2×喜欢，/天数）；无法解析日期返回 0。
    """
    out = dict(r)
    likes = _to_number(r.get("likes"))
    reads = _to_number(r.get("reads"))
    out["like_rate"] = round(likes * 100.0 / reads, 2) if reads > 0 else 0.0
    text = " ".join((r.get("content") or "").split())
    out["excerpt"] = text[:120] + ("…" if len(text) > 120 else "")
    pd = r.get("publish_date") or ""
    try:
        y, mo, d = (int(x) for x in pd.split("-"))
        age = max(1, (datetime.now() - datetime(y, mo, d)).days)
    except (ValueError, TypeError):
        age = None
    if age is None:
        out["likes_per_day"] = 0.0
        out["reads_per_day"] = 0.0
        out["engagement_per_day"] = 0.0
        return out
    comments = _to_number(r.get("comments"))
    collects = _to_number(r.get("collects"))
    favors = _to_number(r.get("favors"))
    out["likes_per_day"] = round(likes / age, 2)
    out["reads_per_day"] = round(reads / age, 2)
    out["engagement_per_day"] = round(
        (likes + 3.0 * comments + 2.5 * collects + 2.0 * favors) / age, 2)
    return out


def _engagement(rows):
    """快照互动合计，用于判断快照是否「有真实数据」（全 0 视为异常）。"""
    return sum(
        r["likes"] + r["reads"] + r["comments"] + r["collects"] + r["favors"]
        for r in rows)


_FUNNEL_SIDECAR_FIELDS = (
    "impressions", "ctr", "new_follows", "positive_interact_rate",
    "upvote_rate",
)


def _funnel_path():
    return _DATA_DIR / "state" / "funnel_metrics.json"


def _number_or_none(value):
    """数值解析（保留 0）；缺失/非法返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not num == num or num in (float("inf"), float("-inf")):
            return None
        return int(num) if isinstance(value, int) or num.is_integer() else num
    text = str(value).strip().replace(",", "").replace(" ", "")
    if not text:
        return None
    try:
        num = float(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (num == num) or num in (float("inf"), float("-inf")):
        return None
    return int(num) if num.is_integer() else num


def _rate_or_none(value):
    """比率解析：数值原样保留，百分数字符串转小数比例。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not (num == num) or num in (float("inf"), float("-inf")):
            return None
        return num
    text = str(value).strip()
    if not text:
        return None
    is_percent = text.endswith("%")
    if is_percent:
        text = text[:-1].strip()
    number = _number_or_none(text)
    if number is None:
        return None
    num = float(number)
    return num / 100.0 if is_percent else num


def _first_present(mapping, *keys):
    for key in keys:
        if key in mapping:
            return mapping.get(key)
    return None


def _fetch_realtime_funnel(browser, max_pages=15, stop_flag=None):
    """拉取创作中心实时内容漏斗（只读）；异常/畸形响应一律安全返回 {}。"""
    try:
        context = getattr(browser, "context", None)
        request = getattr(context, "request", None)
        getter = getattr(request, "get", None)
        if not callable(getter):
            return {}
    except Exception:
        return {}
    try:
        from core import release_windows
        observed_at = datetime.now(release_windows.ZH_TZ).isoformat(
            timespec="seconds")
    except Exception:
        observed_at = datetime.now().astimezone().isoformat(timespec="seconds")

    url_tpl = ("https://www.zhihu.com/api/v4/creators/analysis/"
               "realtime/content/list?type=answer&offset={offset}&limit=20")
    out = {}
    seen_offsets = set()
    try:
        max_pages = max(1, int(max_pages))
    except (TypeError, ValueError):
        max_pages = 15
    offset = 0
    funnel_headers = {
        "Referer": "https://www.zhihu.com/creator/analytics/content-analysis/answer?page=1&tab=single",
        "Accept": "application/json, text/plain, */*",
    }
    for _page in range(max_pages):
        if stop_flag and stop_flag():
            break
        if offset in seen_offsets:
            break
        seen_offsets.add(offset)
        req_url = url_tpl.format(offset=offset)
        try:
            try:
                resp = getter(req_url, headers=funnel_headers, timeout=8000)
            except TypeError:
                resp = getter(req_url, timeout=8000)
        except Exception as exc:      # noqa: BLE001 只读旁路，绝不拖垮抓取
            log.debug("实时漏斗请求失败（offset=%s）：%s", offset, exc)
            break
        try:
            ok = getattr(resp, "ok", None)
            status = getattr(resp, "status", None)
            if ok is False:
                break
            if status is not None:
                try:
                    if int(status) != 200:
                        break
                except (TypeError, ValueError):
                    break
            elif ok is None:
                break
            payload = resp.json()
        except Exception as exc:      # noqa: BLE001
            log.debug("实时漏斗响应解析失败（offset=%s）：%s", offset, exc)
            break
        if not isinstance(payload, dict):
            break
        items = payload.get("data")
        if not isinstance(items, list) or not items:
            break
        new_in_page = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_aid = _first_present(item, "aid", "answer_id", "content_id")
            if raw_aid is None:
                ans_obj = item.get("answer")
                if isinstance(ans_obj, dict):
                    raw_aid = _first_present(ans_obj, "id", "url_token", "aid")
            if raw_aid is None:
                continue
            aid = str(raw_aid).strip()
            if not aid:
                continue
            impressions = _number_or_none(
                _first_present(item, "show", "impressions"))
            pv = _number_or_none(
                _first_present(item, "pv", "read_num"))
            upvotes = _number_or_none(
                _first_present(item, "upvote", "upvotes"))
            new_follows = _number_or_none(
                _first_present(item, "new_follow_uv", "new_follows"))
            positive_rate = _rate_or_none(
                _first_present(item, "positive_interact_rate"))
            try:
                ctr = (round(float(pv) / float(impressions), 4)
                       if pv is not None and impressions is not None
                       and float(impressions) > 0 else None)
            except (TypeError, ValueError, ZeroDivisionError):
                ctr = None
            try:
                upvote_rate = (round(float(upvotes) / float(pv), 4)
                               if upvotes is not None and pv is not None
                               and float(pv) > 0 else None)
            except (TypeError, ValueError, ZeroDivisionError):
                upvote_rate = None
            if aid not in out:
                new_in_page += 1
            out[aid] = {
                "impressions": impressions,
                "pv": pv,
                "upvotes": upvotes,
                "new_follows": new_follows,
                "positive_interact_rate": positive_rate,
                "ctr": ctr,
                "upvote_rate": upvote_rate,
                "observed_at": observed_at,
            }
        if new_in_page == 0:
            break
        offset += 20
        if len(items) < 20:
            break
    return out


def _load_funnel_sidecar(path=None):
    """读取漏斗旁路文件，兼容平铺 {aid: {...}} 与 {metrics: {...}} 形状。"""
    fp = Path(path) if path is not None else _funnel_path()
    if not fp.exists():
        return {}
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    for wrapper in ("metrics", "items", "data"):
        nested = data.get(wrapper)
        if isinstance(nested, dict):
            data = nested
            break
    clean = {}
    for aid, info in data.items():
        if isinstance(aid, str) and isinstance(info, dict):
            clean[aid] = info
    return clean


def _merge_funnel_sidecar(funnel_map, path=None):
    """把本次漏斗指标原子合并进旁路文件（非致命）。"""
    if not isinstance(funnel_map, dict) or not funnel_map:
        return None
    fp = Path(path) if path is not None else _funnel_path()
    merged = _load_funnel_sidecar(path=fp)
    merged.update(funnel_map)
    tmp = None
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp = fp.with_name(
            fp.name + ".%s.%s.tmp" % (os.getpid(), time.time_ns()))
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(merged, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, fp)
        _invalidate_load_cache()
        return fp
    except OSError as exc:            # noqa: BLE001 旁路失败不影响主流程
        log.warning("实时漏斗旁路写入失败（不影响快照）：%s", exc)
        try:
            if tmp is not None and tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        return None


def load() -> dict:
    """读取看板快照。若最新快照互动数据异常（如页面改版导致全 0），
    自动回退到最近一份有真实互动的快照，避免看板被清空。

    返回 {rows(已归一化), total, generated_at, source_file}。
    """
    day = date.today().isoformat()
    with _LOAD_CACHE_LOCK:
        d, source = _snap.load_snapshot(
            _DATA_DIR, "published_answers_*.json", coerce_row=_coerce_row,
            id_keys=("aid",), quality_of=_engagement, cache_day=day, with_fingerprint=True)
        funnel = _funnel_path()
        try:
            stat = funnel.stat()
            sidecar = (str(funnel), stat.st_mtime_ns, stat.st_size)
        except OSError:
            sidecar = (str(funnel), None, None)
        key = (str(_DATA_DIR.resolve()), source, sidecar, day)
        if key not in _LOAD_CACHE:
            rows = [_engagement_rates(r) for r in d["rows"]]
            funnel_map = _load_funnel_sidecar()
            for row in rows:
                info = funnel_map.get(str(row.get("aid") or ""))
                if isinstance(info, dict):
                    row.update({k: info[k] for k in _FUNNEL_SIDECAR_FIELDS if k in info})
            _LOAD_CACHE.clear()
            _LOAD_CACHE[key] = rows
        d["rows"] = [dict(r) for r in _LOAD_CACHE[key]]
        for row in d["rows"]:
            if isinstance(row.get("metrics"), dict):
                row["metrics"] = dict(row["metrics"])
        return d


def filter_rows(rows: list[dict], q="", start="", end="", min_likes=0,
                min_reads=0, min_comments=0, min_collects=0, min_favors=0,
                sort="newest", direction="desc", genre: str = "") -> list[dict]:
    """筛选 + 搜索 + 排序。

    q 匹配标题/正文；start/end 为 YYYY-MM-DD（含）。
    各 min_* 门槛：>0 时生效，0 表示不限。
    题材精确匹配。指标类排序默认降序，缺测值在两个方向都排在末尾。
    次级排序：指标类取发布时间，时间类取赞同，让同值条目顺序稳定。
    """
    q = (q or "").strip().lower()
    out = []
    for r in rows:
        if genre and r.get("genre") != genre:
            continue
        if q and q not in r["title"].lower() and q not in r["content"].lower():
            continue
        if min_likes and r["likes"] < min_likes:
            continue
        if min_reads and r["reads"] < min_reads:
            continue
        if min_comments and r["comments"] < min_comments:
            continue
        if min_collects and r["collects"] < min_collects:
            continue
        if min_favors and r["favors"] < min_favors:
            continue
        d = r["publish_date"]
        if start and d and d < start:
            continue
        if end and d and d > end:
            continue
        out.append(r)
    sort = sort or "newest"
    if sort in {"likes", "reads", "comments", "collects", "favors", "like_rate",
                "likes_per_day", "recent_reads_7d", "recent_likes_7d", "impressions", "ctr"}:
        known = [r for r in out if r.get(sort) is not None]
        known.sort(key=lambda r: (r[sort], r["publish_date"] or "0000-00-00"),
                   reverse=(direction or "").lower() != "asc")
        known.extend(r for r in out if r.get(sort) is None)
        return known
    out.sort(key=lambda r: (r["publish_date"] or "0000-00-00", r["likes"], r["reads"]),
             reverse=sort != "oldest" and (direction or "").lower() != "asc")
    return out


def summarize(rows) -> dict:
    """汇总统计（供看板 KPI 卡使用）。"""
    n = len(rows)
    likes = sum(r["likes"] for r in rows)
    reads = sum(r["reads"] for r in rows)
    comments = sum(r["comments"] for r in rows)
    collects = sum(r["collects"] for r in rows)
    favors = sum(r["favors"] for r in rows)
    liked = sum(1 for r in rows if r["likes"] > 0)
    dates = [r["publish_date"] for r in rows if r["publish_date"]]
    return {
        "total": n,
        "liked": liked,
        "sum_likes": likes,
        "sum_reads": reads,
        "sum_comments": comments,
        "sum_collects": collects,
        "sum_favors": favors,
        "like_rate": round(likes * 100.0 / reads, 2) if reads > 0 else 0.0,
        "collect_rate": round(collects * 100.0 / reads, 2) if reads > 0 else 0.0,
        "avg_engage": round((likes + comments + collects + favors) / n, 1) if n else 0.0,
        "median_likes": int(median(r["likes"] for r in rows)) if n else 0,
        "median_reads": int(median(r["reads"] for r in rows)) if n else 0,
        "avg_likes": int(likes / n) if n else 0,
        "avg_reads": int(reads / n) if n else 0,
        "liked_ratio": int(liked * 100 / n) if n else 0,
        "date_min": min(dates) if dates else "",
        "date_max": max(dates) if dates else "",
    }


def summarize_funnel(rows) -> dict:
    """只在有曝光观测的作品上计算加权点击率（百分数）。"""
    covered = [r for r in rows if r.get("impressions") is not None]
    impressions = sum(r["impressions"] for r in covered)
    reads = sum(r["reads"] for r in covered)
    return {
        "covered": len(covered), "total": len(rows),
        "sum_impressions": impressions, "sum_reads_covered": reads,
        "avg_ctr": round(reads * 100.0 / impressions, 2) if impressions > 0 else None,
        "sum_new_follows": sum(r.get("new_follows") or 0 for r in covered),
    }


def poor_and_old(rows, before="", max_likes=5, max_reads=100,
                 max_comments=1, max_collects=0, max_favors=0):
    """筛选「时间久远 + 数据不佳」：before(YYYY-MM-DD) 之前发布，且各项均低于阈值。

    默认阈值即「数据不佳」的默认评判：赞同<=5、阅读<=100、评论<=1、收藏<=0、喜欢<=0。
    返回命中行（已归一化）。
    """
    out = []
    for r in rows:
        d = r["publish_date"]
        if before and (not d or d >= before):
            continue
        if r["likes"] > max_likes:
            continue
        if r["reads"] > max_reads:
            continue
        if r["comments"] > max_comments:
            continue
        if r["collects"] > max_collects:
            continue
        if r["favors"] > max_favors:
            continue
        out.append(r)
    # 按时间旧→新排序，便于批量清
    out.sort(key=lambda r: r["publish_date"])
    return out


def prune_aids(aids):
    """从最新快照移除指定 aid（本地看板数据，可重抓恢复）。返回移除数量。

    2026-09-19 起：知乎删除成功后由 dashboard_api 自动调用——网页端删掉了，
    本地看板同步剔除，用户不必再整页重抓一次。"""
    removed = _snap.prune_rows(_DATA_DIR, "published_answers_*.json", "aid", aids)
    if removed:
        _invalidate_load_cache()
    return removed


def delete_zhihu(aids, progress=None, stop_flag=None):
    """从知乎创作中心删除指定答案（不可逆）。★ 仅由界面显式确认后调用。

    对每个 aid：直接打开该回答页（/answer/{aid}）→ 点「设置」→ 下拉里点「删除」
    → 确认弹窗里点「确定/删除」。不依赖创作中心列表滚动，已实测答案页「设置」
    下拉里有「删除」。返回成功删除的 aid 列表。
    """
    from applications.zhihu_story.browser_adapter import (
        LOGIN_EXPIRED_MSG, ZhihuBrowser, ZhihuLoginRequired, page_needs_login,
    )
    b = ZhihuBrowser(headless=True)
    deleted = []
    _CLICK_SET = """() => {
      const clean = s => (s||'').replace(/[\\u200b-\\u200d\\ufeff]/g, '').trim();
      const btn = Array.from(document.querySelectorAll('button'))
        .find(e => clean(e.innerText) === '设置' && e.offsetParent);
      if (btn) { btn.click(); return true; }
      return false;
    }"""
    _CLICK_DEL = """() => {
      const clean = s => (s||'').replace(/[\\u200b-\\u200d\\ufeff]/g, '').trim();
      const btn = Array.from(document.querySelectorAll('button'))
        .find(e => clean(e.innerText) === '删除' && e.offsetParent);
      if (btn) { btn.click(); return true; }
      return false;
    }"""
    _CLICK_CONF = """() => {
      const clean = s => (s||'').replace(/[\\u200b-\\u200d\\ufeff]/g, '').trim();
      const modals = Array.from(document.querySelectorAll(
        '[class*="Modal"], [class*="Dialog"], [class*="modal"], [role="dialog"]'));
      const pool = modals.length
        ? modals.flatMap(m => Array.from(m.querySelectorAll('button')))
        : Array.from(document.querySelectorAll('button'));
      const t = pool.find(e => {
        const c = clean(e.innerText);
        return (c === '删除' || c === '确定' || c === '确认' || c === '是'
                || c.startsWith('删除') || c.startsWith('确认') || c.startsWith('确定'))
               && e.offsetParent;
      });
      if (t) { t.click(); return true; }
      return false;
    }"""
    try:
        b.start()
        skipped = unknown = errors = 0

        _DEAD_JS = ("() => /被删除|已删除|内容不存在|该回答已被删除/"
                    ".test(document.body.innerText || '')")

        def _try_one(aid):
            """尝试删除单条。返回 (outcome, detail)：
            deleted / skip_deleted / skip_menu / unconfirmed / error"""
            try:
                # 页面导航偶发 ERR_ABORTED/超时：重试一次
                try:
                    b.page.goto(f"https://www.zhihu.com/answer/{aid}",
                                wait_until="domcontentloaded", timeout=30000)
                except Exception as exc:  # noqa: BLE001
                    time.sleep(2.0)
                    log.warning("删除任务 %d/%d：%s 页面导航异常（%s），重试一次",
                                i, len(aids), aid, exc)
                    b.page.goto(f"https://www.zhihu.com/answer/{aid}",
                                wait_until="domcontentloaded", timeout=30000)
                time.sleep(2.5)
                # 登录态失效 → 整批中止（继续跑只会每条都「未找到按钮」）
                if page_needs_login(b.page):
                    log.warning("删除任务被中止：页面跳转到登录页 %s", b.page.url)
                    raise ZhihuLoginRequired(LOGIN_EXPIRED_MSG)
                # 已删除/不存在的页面：快速识别并跳过，不再浪费时间找按钮
                if b._safe_evaluate(_DEAD_JS):
                    return "skip_deleted", "页面显示已删除/不存在"
                if not b._safe_evaluate(_CLICK_SET):
                    return "skip_menu", "未找到「设置」按钮"
                time.sleep(1.2)
                if not b._safe_evaluate(_CLICK_DEL):
                    # 菜单可能未展开：再次点「设置」并等待后重找
                    time.sleep(0.6)
                    if not b._safe_evaluate(_CLICK_SET):
                        return "skip_menu", "「设置」菜单未展开"
                    time.sleep(1.0)
                    if not b._safe_evaluate(_CLICK_DEL):
                        return "skip_menu", "未找到「删除」"
                conf = b._safe_evaluate(_CLICK_CONF)
                time.sleep(1.5)
                gone = bool(b._safe_evaluate(_DEAD_JS))
                if conf or gone:
                    return "deleted", ""
                return "unconfirmed", "已点「删除」但未确认到结果"
            except ZhihuLoginRequired:
                raise          # 登录失效要中断整批，不能降级成「单条异常」
            except Exception as exc:  # noqa: BLE001
                return "error", str(exc)

        for i, aid in enumerate(aids, 1):
            if stop_flag and stop_flag():
                log.info("删除任务被中止：已删除 %d 条", len(deleted))
                break
            log.info("删除任务 %d/%d：回答 %s 开始处理", i, len(aids), aid)
            if progress:
                progress(f"第 {i}/{len(aids)} 条：打开回答 {aid}…", None)
            outcome, detail = _try_one(aid)
            # 「未找到删除」往往只是菜单渲染慢：整条重试一次
            if outcome == "skip_menu":
                log.info("删除任务 %d/%d：%s %s，整条重试一次", i, len(aids), aid, detail)
                if progress:
                    progress(f"第 {i}/{len(aids)} 条：{detail}，重试一次…", None)
                outcome, detail = _try_one(aid)
            if outcome == "deleted":
                deleted.append(aid)
                log.info("删除任务 %d/%d：✓ %s 已删除", i, len(aids), aid)
                if progress:
                    progress(f"✓ 已删除第 {i}/{len(aids)} 条（{aid}）", None)
            elif outcome == "skip_deleted":
                skipped += 1
                log.info("删除任务 %d/%d：%s 已删除/不存在，跳过", i, len(aids), aid)
                if progress:
                    progress(f"第 {i}/{len(aids)} 条：已删除/不存在，跳过", None)
            elif outcome == "skip_menu":
                skipped += 1
                log.warning("删除任务 %d/%d：%s %s，跳过", i, len(aids), aid, detail)
                if progress:
                    progress(f"第 {i}/{len(aids)} 条：{detail}，跳过", None)
            elif outcome == "unconfirmed":
                unknown += 1
                log.warning("删除任务 %d/%d：%s %s，请人工核对", i, len(aids), aid, detail)
                if progress:
                    progress(f"第 {i}/{len(aids)} 条：{detail}，请人工核对", None)
            else:
                errors += 1
                log.warning("删除任务 %d/%d：%s 处理异常已跳过：%s",
                            i, len(aids), aid, detail)
                if progress:
                    progress(f"第 {i}/{len(aids)} 条：处理异常已跳过（{detail[:50]}）", None)
        log.info("删除任务结束：成功 %d / 跳过 %d / 未确认 %d / 异常 %d / 共 %d",
                 len(deleted), skipped, unknown, errors, len(aids))
        if progress:
            progress(f"完成：共 {len(aids)} 条，已删除 {len(deleted)}，"
                     f"跳过 {skipped}，未确认 {unknown}，异常 {errors}", None)
    finally:
        b.close()
    return deleted


def scrape(progress=None, stop_flag=None, result_meta=None):
    """从创作中心完整滚动抓取已发布回答，落盘到 data/published_answers_YYYY-MM-DD.json。

    返回归一化后的 rows（同 load）。progress(text, pct) 可选；stop_flag() 返回
    True 时中止。需要已登录的知乎会话（复用 browser_adapter 登录态）。
    """
    from applications.zhihu_story.browser_adapter import (
        LOGIN_EXPIRED_MSG, ZhihuBrowser, ZhihuLoginRequired, _check_cancel,
        page_needs_login,
    )

    def _count(b):
        return b._safe_evaluate(
            "() => document.querySelectorAll('.CreationManage-CreationCard').length") or 0

    # 进度基准：以上次快照条数估算本次收录进度（无快照时用不定状态）
    prev_total = 0
    prev_path = _latest_file()
    if prev_path:
        try:
            with open(prev_path, encoding="utf-8") as f:
                prev_total = len([r for r in json.load(f) if r.get("aid")])
        except Exception:
            prev_total = 0

    def _pct(cur):
        if not prev_total:
            return None
        return min(99, int(cur * 100 / prev_total))

    def _meta(**values):
        if isinstance(result_meta, dict):
            result_meta.update(values)

    from core import feedback_archive
    feedback_archive.initialize(archive_dir=_DATA_DIR / 'feedback_archive')
    b = ZhihuBrowser(headless=True)
    try:
        b.start()
        if progress:
            progress("打开创作中心内容管理页…", None)
        b.page.goto(_URL, wait_until="domcontentloaded", timeout=30000)
        time.sleep(6)
        # 登录态失效的直接证据：被重定向到登录页（cookie 还在但服务端已不认，
        # 2026-09-19 真实事故：刷新只报「未取到有效数据」，用户不知道该重新登录）
        if page_needs_login(b.page):
            log.warning("看板抓取被重定向到登录页：%s", b.page.url)
            raise ZhihuLoginRequired(LOGIN_EXPIRED_MSG)

        prev = _count(b)
        stable = 0
        complete = False
        deadline = time.monotonic() + _SCROLL_BUDGET_SECONDS
        for i in range(1, _MAX_SCROLL_ROUNDS + 1):
            if stop_flag and stop_flag():
                break
            if time.monotonic() >= deadline:
                break
            _check_cancel()
            b._safe_evaluate(
                "() => { window.scrollTo(0, document.body.scrollHeight); return true; }")
            time.sleep(1.8)
            cur = _count(b)
            if cur == prev:
                stable += 1
            else:
                stable = 0
            prev = cur
            if stable >= 3:
                complete = True
                break
            if progress and i % 8 == 0:
                progress(f"已加载 {cur} 条…", _pct(cur))
        if progress and prev > 0:
            progress(f"已加载 {prev} 条（滚动完成），正在提取数据…", None)

        raw = b._safe_evaluate(_EXTRACT_JS) or []
        if stop_flag and stop_flag():
            _meta(error="stopped")
            return []
        if not complete:
            _meta(error="滚动未达到稳定终点，未确认完整抓取")
            if progress:
                progress("滚动未达到稳定终点，已保留上次快照", None)
            return []
        raw_dedup = []
        seen_raw = set()
        for item in raw:
            aid = str(item.get("aid") or "") if isinstance(item, dict) else ""
            if not aid or aid in seen_raw:
                continue
            seen_raw.add(aid)
            raw_dedup.append(item)
        rows = [_normalize_row(r) for r in raw_dedup]
        # 去重
        seen, dedup = set(), []
        for r in rows:
            if r["aid"] in seen:
                continue
            seen.add(r["aid"])
            dedup.append(r)
        # 质量防护：空结果或互动数据明显异常时（未登录 / 页面改版 / 被风控），
        # 不覆盖上次快照，避免看板数据被清零。
        prev_eng = 0
        if prev_path and prev_total:
            try:
                with open(prev_path, encoding="utf-8") as f:
                    for r in json.load(f):
                        rr = _coerce_row(r)
                        prev_eng += (rr["reads"] + rr["likes"] + rr["comments"]
                                     + rr["collects"] + rr["favors"])
            except Exception:
                prev_eng = 0
        new_eng = sum(
            r["likes"] + r["reads"] + r["comments"] + r["collects"] + r["favors"]
            for r in dedup)
        from core import evolution
        raw_metrics = [r['metrics'] if isinstance(r.get('metrics'), dict) else r for r in raw_dedup]
        valid_metrics = sum(
            evolution._number(source.get(key, source.get(label))) is not None
            for source in raw_metrics for key, label in evolution._METRICS.items())
        broken = (not dedup) or valid_metrics == 0 \
                  or (prev_eng > 0 and new_eng < prev_eng * 0.2)
        if broken:
            log.warning(
                "抓取结果质量异常（新 %d 条 / 互动合计 %d，上次 %d），"
                "跳过落盘并保留上次快照",
                len(dedup), new_eng, prev_eng)
            if progress:
                progress("抓取到的互动数据异常（可能未登录/页面改版），已保留上次快照", None)
            _meta(error="抓取结果质量异常，已保留上次快照")
            return []

        # 实时漏斗是附加观测：只写旁路文件，绝不修改 raw_dedup（原始快照
        # 归归档/每日镜像/演进观测共用，任何提前改写都会污染原始证据）。
        funnel_map = {}
        try:
            funnel_map = _fetch_realtime_funnel(b, stop_flag=stop_flag) or {}
            if funnel_map:
                _merge_funnel_sidecar(funnel_map)
        except Exception as exc:      # noqa: BLE001 旁路失败不影响主流程
            try:
                from web_drivers.browser_pool import WorkflowCancelled
                if isinstance(exc, WorkflowCancelled):
                    raise
            except ImportError:
                pass
            log.warning("实时漏斗采集失败（不影响快照）：%s", exc)
            funnel_map = {}
        if stop_flag and stop_flag():
            _meta(error="stopped")
            return []

        from core import feedback_archive, release_windows
        stamp = datetime.now(release_windows.ZH_TZ).isoformat(timespec="microseconds")
        from web_drivers.browser_pool import WorkflowCancelled
        from webui import zhihu_analytics
        if funnel_map:
            try:
                zhihu_analytics.record_funnel_daily(funnel_map, stamp, data_dir=_DATA_DIR)
            except WorkflowCancelled:
                raise
            except Exception:
                log.debug("当日漏斗汇总未保存", exc_info=True)
        try:
            zhihu_analytics.sync_with_browser(b, data_dir=_DATA_DIR)
        except WorkflowCancelled:
            raise
        except Exception:
            log.debug("官方统计同步未完成", exc_info=True)
        if stop_flag and stop_flag():
            _meta(error="stopped")
            return []
        path = _DATA_DIR / f"published_answers_{stamp[:10]}.json"
        # The daily dashboard mirror can be replaced or pruned. Commit the
        # original observation independently before updating any derived state.
        try:
            feedback_archive.import_legacy(archive_dir=_DATA_DIR / 'feedback_archive',
                                           data_dir=_DATA_DIR)
            archived = feedback_archive.save(raw_dedup, stamp,
                                             archive_dir=_DATA_DIR / 'feedback_archive')
        except (OSError, ValueError) as exc:
            _meta(error="原始快照归档失败，未更新台账或替换看板：%s" % exc, count=0)
            return []
        ingest_error = None
        try:
            from core import evolution
            # 原始指标才能区分「缺失」与实测 0；看板归一后的旧字段已丢失这个区别。
            ingested = evolution.ingest_snapshot(raw_dedup, observed_at=stamp)
            if ingested != len(raw_dedup):
                ingest_error = "演进观测未完整写入"
        except Exception as exc:
            ingest_error = "演进观测保存失败：%s" % exc
            log.warning("演进记录：反馈观测保存失败（保留上次看板快照）", exc_info=True)
        if ingest_error:
            _meta(error=ingest_error + "，未替换上次快照", count=0)
            return []

        # Account-level growth is observed directly, independently of article votes.
        # A missing count must not become zero or invalidate a good article snapshot.
        try:
            response = b.context.request.get(
                'https://www.zhihu.com/api/v4/me?include=follower_count', timeout=8000)
            if response.ok:
                profile = response.json()
                from core.account_metrics import record_observation
                record_observation(profile.get('id'), profile.get('follower_count'),
                                   stamp, data_root=_DATA_DIR.parent)
        except Exception as exc:
            log.warning('账号关注观测未保存（作品观测保留）：%s', type(exc).__name__)
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                # Preserve explicit zero vs absent fields in the durable daily mirror too.
                json.dump(raw_dedup, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            _snap.invalidate(path)
            _invalidate_load_cache()
        except OSError as exc:
            _meta(observed_at=stamp, count=len(dedup),
                  error="演进观测已保存，但看板快照保存失败：%s" % exc)
            return []
        if progress:
            progress(f"已抓取 {len(dedup)} 条，已保存", 100)
        log.info("已发布内容抓取完成：%d 条 → %s", len(dedup), path)
        try:
            from core import feedback_loop
            from config.story import FEEDBACK_LOOP_ENABLE
            if FEEDBACK_LOOP_ENABLE:
                enriched_rows = [
                    ({**r, "funnel": funnel_map[str(r.get("aid") or "")]}
                     if str(r.get("aid") or "") in funnel_map else r)
                    for r in raw_dedup
                ]
                feedback_loop.attach_snapshot_rows(enriched_rows, observed=stamp)
        except Exception:
            log.debug("反馈闭环入账失败（不影响快照）", exc_info=True)
        _meta(observed_at=stamp, source_file=str(path), count=len(dedup), error=ingest_error,
              archive_file=archived.get('path'), archive_sha256=archived.get('sha256'))
        return dedup
    finally:
        b.close()


def refresh_feedback(progress=None, stop_flag=None, source="manual", refresh_key=""):
    """执行一次带演进节点的看板刷新；不会并发启动第二个浏览器抓取。"""
    def _dash(update):
        try:
            from webui.browser_tasks import _DASH_REFRESH
            _DASH_REFRESH.update(**update)
        except Exception:
            pass

    def _progress(text, pct=None):
        _dash({"status": "running", "progress": text or "", "pct": pct})
        if progress:
            try:
                progress(text, pct)
            except Exception:
                log.debug("反馈刷新进度回调失败", exc_info=True)

    if not _FEEDBACK_REFRESH_LOCK.acquire(blocking=False):
        return {"ok": False, "status": "busy", "count": 0,
                "observed_at": None, "source_file": None, "node_id": None,
                "message": "反馈刷新正在进行", "need_login": False}
    node = None
    meta = {}

    def _finish(status, **kwargs):
        if node is None:
            return None
        try:
            from core import evolution
            return evolution.finish_refresh(node["id"], status=status, **kwargs)
        except Exception as exc:
            _dash({"status": "error", "error": "刷新节点保存失败：%s" % exc,
                   "need_login": False})
            log.warning("反馈刷新节点收尾失败", exc_info=True)
            return None

    try:
        if stop_flag and stop_flag():
            return {"ok": False, "status": "stopped", "count": 0,
                    "observed_at": None, "source_file": None, "node_id": None,
                    "message": "反馈刷新已取消", "need_login": False}
        from core import evolution
        if source == "automation" and refresh_key:
            existing = evolution.find_refresh(refresh_key, source="automation")
            if existing:
                from core import release_windows
                observed = release_windows.timestamp(existing.get("observed_at"))
                today = datetime.now(release_windows.ZH_TZ).date()
                if (observed and observed.date() == today
                        and int(existing.get("count") or 0) > 0 and existing.get("source_file")):
                    _dash({"status": "done", "count": existing["count"], "pct": 100,
                           "progress": "今日反馈已采集，恢复完成记录", "error": "", "need_login": False})
                    return {"ok": True, "status": "done",
                            "count": int(existing.get("count") or 0),
                            "observed_at": existing.get("observed_at"),
                            "source_file": existing.get("source_file"),
                            "node_id": existing.get("id"),
                            "message": "复用今日已完成的反馈刷新",
                            "need_login": False}
        try:
            node = evolution.start_refresh(source, refresh_key)
        except Exception as exc:
            _dash({"status": "error", "error": "刷新节点启动失败：%s" % exc,
                   "need_login": False})
            return {"ok": False, "status": "error", "count": 0,
                    "observed_at": None, "source_file": None, "node_id": None,
                    "message": str(exc), "need_login": False}
        try:
            _dash({"status": "running", "progress": "启动反馈刷新…", "count": 0,
                   "pct": None, "error": "", "need_login": False})
            rows = scrape(progress=_progress, stop_flag=stop_flag, result_meta=meta)
        except Exception as exc:
            from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
            from web_drivers.browser_pool import WorkflowCancelled
            if isinstance(exc, WorkflowCancelled):
                _finish("stopped", message="反馈刷新已取消")
                _dash({"status": "stopped", "error": "反馈刷新已取消", "need_login": False})
                return {"ok": False, "status": "stopped", "count": 0,
                        "observed_at": None, "source_file": None,
                        "node_id": node["id"], "message": "反馈刷新已取消",
                        "need_login": False}
            if isinstance(exc, ZhihuLoginRequired):
                from webui.browser_tasks import mark_zhihu_login_stale
                mark_zhihu_login_stale(str(exc))
                _finish("error", message=str(exc))
                _dash({"status": "error", "error": str(exc), "need_login": True})
                return {"ok": False, "status": "error", "count": 0,
                        "observed_at": None, "source_file": None,
                        "node_id": node["id"], "message": str(exc),
                        "need_login": True}
            _finish("error", message=str(exc))
            _dash({"status": "error", "error": str(exc), "need_login": False})
            return {"ok": False, "status": "error", "count": 0,
                    "observed_at": None, "source_file": None,
                    "node_id": node["id"], "message": str(exc),
                    "need_login": False}
        committed = bool(meta.get("observed_at") and meta.get("source_file")
                         and rows and not meta.get("error"))
        if meta.get("error") == "stopped" or ((stop_flag and stop_flag()) and not committed):
            _finish("stopped", message="反馈刷新已取消")
            _dash({"status": "stopped", "error": "反馈刷新已取消", "need_login": False})
            return {"ok": False, "status": "stopped", "count": 0,
                    "observed_at": None, "source_file": None,
                    "node_id": node["id"], "message": "反馈刷新已取消",
                    "need_login": False}
        if meta.get("error"):
            saved_count = int(meta.get("count") or len(rows))
            _finish("error", count=saved_count,
                                     observed_at=meta.get("observed_at"),
                                     source_file=meta.get("source_file"),
                                     message=meta["error"])
            _dash({"status": "error", "error": meta["error"], "need_login": False})
            return {"ok": False, "status": "error", "count": saved_count,
                    "observed_at": meta.get("observed_at"),
                    "source_file": meta.get("source_file"),
                    "node_id": node["id"], "message": meta["error"],
                    "need_login": False}
        if not committed:
            message = meta.get("error") or "刷新未产生完整快照"
            _finish("error", count=len(rows), message=message)
            _dash({"status": "error", "error": message, "need_login": False})
            return {"ok": False, "status": "error", "count": len(rows),
                    "observed_at": meta.get("observed_at"),
                    "source_file": meta.get("source_file"), "node_id": node["id"],
                    "message": message, "need_login": False}
        from webui.browser_tasks import clear_zhihu_login_stale
        clear_zhihu_login_stale()
        finished = _finish("done", count=len(rows),
                                 observed_at=meta.get("observed_at"),
                                 source_file=meta.get("source_file"),
                                 message="反馈刷新完成")
        if finished is None:
            return {"ok": False, "status": "error", "count": len(rows),
                    "observed_at": meta.get("observed_at"),
                    "source_file": meta.get("source_file"), "node_id": node["id"],
                    "message": "刷新节点收尾失败", "need_login": False}
        _dash({"status": "done", "count": len(rows), "pct": 100,
               "progress": "反馈刷新完成，共 %d 条" % len(rows), "error": "",
               "need_login": False})
        return {"ok": True, "status": "done", "count": len(rows),
                "observed_at": meta.get("observed_at"),
                "source_file": meta.get("source_file"), "node_id": node["id"],
                "message": "反馈刷新完成，共 %d 条" % len(rows), "need_login": False}
    finally:
        _FEEDBACK_REFRESH_LOCK.release()
