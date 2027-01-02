"""草稿箱素材管理 — 数据层。

负责：抓取知乎创作中心草稿箱（回答草稿）快照 data/drafts_*.json、
预览/筛选/统计、以及「从知乎删除草稿」（批量，确认后调用）。
零 UI 依赖；由 webui/server.py 的 /api/drafts 系列端点调用。
"""

from __future__ import annotations

import html as _html
import logging
import re
import time
from datetime import datetime

from core.feedback_snapshot import publication_day
from workflows.creator import _snapshot as _snap, creator_cards

log = logging.getLogger(__name__)

_DRAFT_URL = "https://www.zhihu.com/creator/manage/creation/draft?type=answer"


# 抽草稿卡 JS：复用 CreationManage-CreationCard（草稿卡与已发布卡同构）
_EXTRACT_JS = r"""
() => {
  const out = [];
  document.querySelectorAll('.CreationManage-CreationCard').forEach(card => {
    const editA = card.querySelector('a[href*="/question/"][href*="#write"]');
    const qm = editA ? editA.href.match(/question\/(\d+)/) : null;
    // 知乎改版（2026-08）：标题在 .CreationCardTitle-wrapper 下的 div 里，
    // 时间为普通 div 文本「编辑于 …」（无 data-tooltip），正文直接写在
    // .CreationCardContent-text 里（无 span）。
    const titleEl = card.querySelector('.CreationCardTitle-wrapper');
    const timeEl = Array.from(card.querySelectorAll('div'))
      .find(d => /^编辑于/.test((d.innerText || '').trim()));
    const textEl = card.querySelector('.CreationCardContent-text');
    out.push({
      qid: qm ? qm[1] : '',
      url: editA ? editA.href : '',
      title: titleEl ? (titleEl.innerText || '').trim() : '',
      updated: timeEl ? (timeEl.innerText || '').trim() : '',
      content: textEl ? (textEl.innerText || '').trim() : '',
    });
  });
  return out;
}
"""


def _rel_to_date(s):
    """把知乎卡片上的相对时间（「5 小时前/昨天/3 天前」）近似成 YYYY-MM-DD。

    遇到过绝对时间（2026-08-22 14:47 / 08-22 14:47）时交给 publication_day；
    无法识别返回 ''（不影响主流程）。
    """
    s = (s or "").strip()
    if not s or re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return publication_day(s, datetime.now().date())
    # 相对时间常带时刻后缀：「昨天 20:21」「3 天前 12:00」
    time_suffix = re.sub(r"\s+\d{1,2}:\d{2}$", "", s)
    s = time_suffix
    from datetime import timedelta
    now = datetime.now()
    m = re.match(r"^(\d+)\s*分钟前$", s)
    if m:
        return (now - timedelta(minutes=int(m.group(1)))).strftime("%Y-%m-%d")
    m = re.match(r"^(\d+)\s*小时前$", s)
    if m:
        return (now - timedelta(hours=int(m.group(1)))).strftime("%Y-%m-%d")
    if s == "昨天":
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if s == "前天":
        return (now - timedelta(days=2)).strftime("%Y-%m-%d")
    m = re.match(r"^(\d+)\s*天前$", s)
    if m:
        return (now - timedelta(days=int(m.group(1)))).strftime("%Y-%m-%d")
    m = re.match(r"^(\d+)\s*周前$", s)
    if m:
        return (now - timedelta(weeks=int(m.group(1)))).strftime("%Y-%m-%d")
    m = re.match(r"^(\d+)\s*个月前$", s)
    if m:
        return (now - timedelta(days=30 * int(m.group(1)))).strftime("%Y-%m-%d")
    if s in ("刚刚", "几分钟前"):
        return now.strftime("%Y-%m-%d")
    return ""


def _draft_html_text(html_text):
    """服务端草稿 HTML → 纯文本（剥标签 + 还原实体）。

    草稿卡正文只是约 200 字的固定摘要，字数统计与全文查看必须用
    /api/v4/questions/{qid}/draft 返回的完整 HTML。
    """
    if not html_text:
        return ""
    return _html.unescape(re.sub(r"<[^>]+>", "", html_text)).strip()


def _normalize_row(r):
    title = (r.get("title") or "").strip()
    content = (r.get("content") or "").strip()
    updated = (r.get("updated") or "").strip()
    # 时间文本形如「编辑于 08-22 14:47」（旧版）或「编辑于 5 小时前」（新版）
    updated = re.sub(r"^编辑于\s*", "", updated)
    return {
        "qid": str(r.get("qid") or ""),
        "url": r.get("url") or "",
        "title": title,
        "updated": updated,
        "updated_date": _rel_to_date(updated),
        "content": content,
        "chars": len(re.sub(r"\s+", "", content)),
    }


def _latest_file():
    """返回最新的 drafts_*.json（按修改时间），无则 None。"""
    return _snap.latest_file(_snap.data_dir(), "drafts_*.json")


def _coerce_draft_row(r):
    """草稿行归一化：新格式（已含 updated_date）原样，旧格式走 _normalize_row。"""
    if "updated_date" not in r:
        r = _normalize_row(r)
    return r


def _draft_quality(rows):
    """快照质量：草稿总字符数（全空视为异常，回退上一份）。"""
    return sum(r["chars"] or 0 for r in rows)


def load() -> dict:
    """读取最新草稿快照（最新为空/损坏时回退上一份）。"""
    return _snap.load_snapshot(
        _snap.data_dir(), "drafts_*.json",
        coerce_row=_coerce_draft_row, id_keys=("qid",),
        quality_of=_draft_quality)


def filter_rows(rows: list[dict], q="", start="", end="", min_chars=0,
                max_chars=0, sort="updated", direction="desc") -> list[dict]:
    """筛选 + 搜索 + 排序。q 匹配标题/正文；start/end 为 YYYY-MM-DD（含）。
    min/max_chars：字数范围（>0 生效）。sort: updated | chars。"""
    q = (q or "").strip().lower()
    out = []
    for r in rows:
        if q and q not in r["title"].lower() and q not in r["content"].lower():
            continue
        if min_chars and r["chars"] < min_chars:
            continue
        if max_chars and r["chars"] > max_chars:
            continue
        d = r["updated_date"]
        if start and d and d < start:
            continue
        if end and d and d > end:
            continue
        out.append(r)
    key = {
        "updated": lambda r: (r["updated_date"] or "0000-00-00",
                              r["chars"]),
        "chars": lambda r: (r["chars"], r["updated_date"] or "0000-00-00"),
    }.get(sort, lambda r: r["updated_date"] or "0000-00-00")
    out.sort(key=key, reverse=(direction == "desc"))
    return out


def summarize(rows) -> dict:
    if not rows:
        return {"total": 0, "sum_chars": 0, "avg_chars": 0,
                "date_min": "", "date_max": ""}
    dates = [r["updated_date"] for r in rows if r["updated_date"]]
    chars = sum(r["chars"] for r in rows)
    return {
        "total": len(rows),
        "sum_chars": chars,
        "avg_chars": int(chars / len(rows)) if rows else 0,
        "date_min": min(dates) if dates else "",
        "date_max": max(dates) if dates else "",
    }


def scrape(progress=None, stop_flag=None):
    """抓取草稿箱（回答草稿）快照落盘。返回归一化 rows；空结果不落盘。"""
    from applications.zhihu_story.browser_adapter import _check_cancel
    from web_drivers.browser_pool import WorkflowCancelled

    with creator_cards.session(_DRAFT_URL, progress, "打开草稿箱…") as b:
        raw, _ = creator_cards.collect(b, _EXTRACT_JS, "qid", progress, stop_flag, rounds=59)
        if raw is None:
            return []
        dedup = [_normalize_row(r) for r in raw]
        if not dedup:
            log.warning("草稿箱抓取结果为空（可能未登录或页面结构变化），保留上次快照")
            if progress:
                progress("未抓取到草稿（可能未登录/页面改版），已保留上次快照", None)
            return []

        # ★ 卡片正文只是固定长度摘要（约 200 字），字数统计/全文查看必须
        # 取服务端草稿全文：逐个请求 /api/v4/questions/{qid}/draft
        # （与发布确认同一接口，凭当前登录态；失败时保留卡片摘要不阻断）
        full_ok = 0
        for i, row in enumerate(dedup):
            if stop_flag and stop_flag():
                return []
            _check_cancel()
            try:
                draft_html = b.get_draft_content(row["qid"])
            except WorkflowCancelled:
                raise
            except Exception as exc:
                log.warning("草稿全文获取失败 qid=%s：%s", row["qid"], exc)
                draft_html = ""
            full_text = _draft_html_text(draft_html)
            if full_text:
                row["content"] = _html.unescape(full_text)
                row["chars"] = len(re.sub(r"\s+", "", row["content"]))
                full_ok += 1
            if progress and (i + 1) % 6 == 0:
                progress(f"已获取全文 {i + 1}/{len(dedup)} 个…", None)
        log.info("草稿全文获取完成：%d/%d 篇", full_ok, len(dedup))

        path = _snap.data_dir() / f"drafts_{datetime.now():%Y-%m-%d}.json"
        if stop_flag and stop_flag():
            return []
        _check_cancel()
        _snap.save_rows(path, dedup)
        if progress:
            progress(f"已抓取 {len(dedup)} 个草稿，已保存", 100)
        log.info("草稿箱抓取完成：%d 个 → %s", len(dedup), path)
        return dedup


# 点击与回执复用同一条路由匹配规则。编号 12 绝不能匹配编号 123。
_DRAFT_CARD = r"""([qid, action]) => {
  if (location.pathname.replace(/\/$/, '') !== '/creator/manage/creation/draft') return false;
  const cards = document.querySelectorAll('.CreationManage-CreationCard');
  const card = Array.from(cards).find(item => {
    const a = item.querySelector('a[href*="/question/"][href*="#write"]');
    const m = a && a.pathname.match(/^\/question\/(\d+)(?:\/|$)/);
    return m && m[1] === qid;
  });
  if (action === 'gone') return !card && document.readyState !== 'loading';
  if (!card || action !== 'delete') return false;
  const btn = Array.from(card.querySelectorAll('button'))
    .find(b => (b.innerText || '').replace(/[\u200b-\u200d\ufeff]/g, '').trim() === '删除');
  if (!btn || btn.disabled) return false;
  btn.click();
  return true;
}"""


def prune_qids(qids):
    """从最新草稿快照剔除指定 qid（本地同步用）。返回剔除数量。

    2026-09-19 起：知乎草稿删除成功后由 drafts_api 自动调用——网页端删掉了，
    本地草稿箱同步剔除，用户不必再整页重抓一次。"""
    return _snap.prune_rows(_snap.data_dir(), "drafts_*.json", "qid", qids)


def delete_drafts(qids, progress=None, stop_flag=None):
    """从知乎草稿箱删除指定回答草稿（不可逆）。★ 由界面显式确认后调用。
    单页处理：定位卡片→点删除→确认弹窗→校验消失。单条失败自动跳过继续。"""
    ids = creator_cards.identifiers(qids)
    with creator_cards.session(_DRAFT_URL, progress, "打开草稿箱…") as b:
        for _ in range(4):
            creator_cards.scroll(b, 1.5)

        def try_one(qid):
            creator_cards.check_login(b)
            if not b._safe_evaluate(_DRAFT_CARD, [qid, "delete"]):
                return "skip", "未找到该草稿，跳过"
            time.sleep(1.2)
            b._safe_evaluate(creator_cards.CONFIRM_DELETE)
            time.sleep(1.5)
            creator_cards.check_login(b)
            if b._safe_evaluate(_DRAFT_CARD, [qid, "gone"]):
                return "deleted", "已删除"
            return "unconfirmed", "未确认删除结果，请人工核对"

        return creator_cards.delete_each(ids, try_one, unit="个", progress=progress, stop_flag=stop_flag)
