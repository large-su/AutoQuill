"""盐选元数据扫描编排。排班快照由组装入口提供，浏览器只在登录检查和搜索时占用。"""

from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime
import math
import random
import re
import sqlite3
import threading
import time
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import requests

from applications.zhihu_story.browser_utils import ZhihuLoginRequired, require_login
from core import yanxuan_pool as pool
from web_drivers.browser_pool import ProfileBusy
from workflows import browser_tasks


def schedule_guard(state, task_types):
    busy = bool(state.get("running"))
    upcoming = []
    if not state.get("paused"):
        upcoming = [j for j in state.get("schedule", [])
                    if j.get("status") == "planned" and j.get("planned_at")
                    and (state.get("enabled") or j.get("manual"))]
        if not upcoming and state.get("enabled") and state.get("summary", {}).get("next_job"):
            upcoming.append(state["summary"]["next_job"])
    job = min(upcoming, key=lambda j: j["planned_at"], default={})
    kind = job.get("type", "")
    label = task_types.get(kind, {}).get("label", kind)
    planned = job.get("planned_at", "")
    minutes = None
    warning = ""
    if planned:
        delta = datetime.fromisoformat(planned) - datetime.fromisoformat(state["now"])
        minutes = max(0, math.ceil(delta.total_seconds() / 60))
        if delta.total_seconds() < 600:
            warning = f"距离自动化任务「{label}」开始不足 10 分钟，建议稍后扫盘"
    if busy:
        warning = "自动化任务正在运行，请完成后再扫盘"
    return dict(safe=not warning, busy=busy, warning=warning, next_job_type=kind,
                next_job_label=label, next_job_at=planned, minutes_until_next=minutes)


class ScheduleChecker:
    """单次扫描内复用排班快照，避免每翻一页都重算全日计划。"""

    def __init__(self, guard, ttl=3):
        self.guard = guard
        self.ttl = ttl
        self.expires = 0
        self.snapshot = None

    def __call__(self):
        now = time.monotonic()
        if self.snapshot is None or now >= self.expires:
            self.snapshot = self.guard()
            self.expires = now + self.ttl
        return self.snapshot


_HOME = "https://www.zhihu.com/fiore/h5/vip-web"
_TAB = "https://api.zhihu.com/km-vip-zhihu-web/vip_tab/svip_story?"
_LIMITED = {401, 403, 429, 451}
_RISK = re.compile(r"安全验证|安全校验|人机验证|验证码|验证身份|风控|频率限制|频率过高|频繁|"
                   r"访问受限|限流|rate.?limit|too many requests|captcha", re.I)
_MODES = {"light": ([0, 0, 1000], 30, (8, 12)),
          "deep": ([0, 0, 1000, 0, 2500, 4500], 35, (10, 14))}


class _Stopped(Exception):
    pass


class _RateLimited(Exception):
    pass


def _check_http(status):
    status = int(status)
    if status in _LIMITED:
        raise _RateLimited(f"知乎返回 HTTP {status}，已停止扫盘")
    if status >= 300:
        raise requests.HTTPError(f"HTTP {status}")


def _read_response(response, status):
    """普通列表与 search_v3 先检查 HTTP 状态，再检查 JSON 业务错误。"""
    _check_http(status)
    payload = response if isinstance(response, (dict, list)) else response.json()
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        raise ValueError("无效的列表响应")
    error = payload.get("error")
    detail = error if isinstance(error, dict) else {}
    for code in (payload.get("status_code"), payload.get("code"), detail.get("code"), error):
        if str(code).isdigit() and int(code) in _LIMITED:
            raise _RateLimited(f"知乎返回限制码 {code}，已停止扫盘")
    # 仅检查错误字段，避免标题、简介中的同名词触发熔断。
    messages = [obj.get(k) for obj in (payload, detail)
                for k in ("message", "msg", "reason", "error_msg", "error_message")]
    if isinstance(error, str):
        messages.append(error)
    if any(_RISK.search(str(message)) for message in messages if message):
        raise _RateLimited("知乎要求安全验证或限制访问频率，已停止扫盘")
    if error:
        raise _RateLimited("知乎列表接口拒绝了请求，已停止扫盘")
    if payload.get("status_code"):
        _check_http(payload["status_code"])
    return payload


@contextmanager
def _browser():
    from applications.zhihu_story.browser_adapter import ZhihuBrowser

    slot = browser_tasks._YANXUAN_SCAN
    ok, reason = browser_tasks.try_acquire_browser_task(slot)
    if not ok:
        raise _Stopped("浏览器正忙，已自动收尾：" + reason)
    try:
        with ZhihuBrowser(headless=True, lease_timeout=0) as browser:
            yield browser
    except ProfileBusy as exc:
        raise _Stopped("浏览器正忙，已自动收尾") from exc
    finally:
        browser_tasks.release_browser_task(slot)


def _navigate(page, url):
    response = page.goto(url, wait_until="domcontentloaded", timeout=15000)
    require_login(page)
    if response:
        _check_http(response.status)


def _cookies():
    with _browser() as browser:
        _navigate(browser.page, _HOME)
        return {c["name"]: c["value"] for c in browser.context.cookies("https://www.zhihu.com")}


def _fetch(url, cookies):
    return requests.get(url, cookies=cookies, timeout=(5, 12), allow_redirects=False,
                        headers={"Referer": _HOME, "Accept": "application/json"})


def _initial_status():
    return dict(status="idle", mode="", progress="", pct=None, round=0, total_rounds=0,
                slots_scanned=0, requests=0, new_cards=0, new_qualifying=0,
                new_2026_qualifying=0, new_2025_qualifying=0, new_10k_plus=0,
                error="", stop_reason="", need_login=False, last_run=None)


class PoolScanner:
    """一个 WebUI 实例一个扫描线程。浏览器席位与扫描生命周期分离。"""

    def __init__(self, pool_path=None, db_path=None, staging_dir=None, *,
                 fetcher=None, cookie_provider=None, wait=None, guard, schedule_checker=None):
        self.pool_path, self.db_path, self.staging_dir = pool_path, db_path, staging_dir
        self.fetcher = fetcher or _fetch
        self.cookie_provider = cookie_provider or _cookies
        self.guard = guard
        self._checker = schedule_checker
        self._finishing = False
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self.wait = wait or self._interruptible_wait
        self._state = _initial_status()
        self._thread = None
        self._unflushed_delta = {}

    def summary(self, today=None):
        return pool.build_summary(self.pool_path, self.db_path, self.staging_dir, today,
                                  scan_status=self.status(), schedule_guard=self.guard())

    def list_cards(self, **filters):
        return pool.list_cards(self.pool_path, self.db_path, self.staging_dir, **filters)

    def status(self):
        with self._lock:
            return deepcopy(self._state)

    def _update(self, **changes):
        with self._lock:
            self._state.update(changes)

    def start(self, mode="light", keywords=None, ignore_schedule_warn=False):
        if mode not in _MODES:
            raise ValueError("未知扫盘模式")
        with self._lock:
            if self._state["status"] in ("running", "stopping"):
                return dict(ok=False, status="busy", message="盐选扫盘正在进行中")
            guard = self.guard()
            reason = guard["warning"] if guard["busy"] else browser_tasks.busy_message()
            if guard["busy"] or reason:
                return dict(ok=False, status="busy", message=reason or "自动化任务正在运行")
            if not guard["safe"] and not ignore_schedule_warn:
                return dict(ok=False, status="schedule_warn", message=guard["warning"],
                            schedule_guard=guard)
            words = list(dict.fromkeys(w.strip() for w in keywords or [] if w.strip()))[:5]
            self._stop_event.clear()
            self.schedule_checker = self._checker or ScheduleChecker(self.guard)
            self._finishing = False
            self._state = dict(_initial_status(), status="running", mode=mode,
                               total_rounds=len(_MODES[mode][0]), progress="准备扫盘")
            self._thread = threading.Thread(target=self._run, args=(mode, words),
                                            name="yanxuan-pool", daemon=True)
            try:
                self._thread.start()
            except RuntimeError:
                self._state = _initial_status()
                raise
            return dict(ok=True, status="started", mode=mode)

    def stop(self):
        with self._lock:
            if self._finishing or self._state["status"] not in ("running", "stopping"):
                return dict(ok=True, status="idle")
            self._stop_event.set()
            self._state.update(status="stopping", stop_reason="手动停止")
            return dict(ok=True, status="stopping")

    def join(self, timeout=5):
        if self._thread:
            self._thread.join(timeout)

    def _check(self, schedule=False):
        if self._stop_event.is_set():
            raise _Stopped("手动停止")
        if schedule:
            guard = self.schedule_checker()
            minutes = guard.get("minutes_until_next")
            if guard["busy"]:
                raise _Stopped("自动化任务启动，已自动让路收尾")
            if minutes is not None and minutes <= 3:
                raise _Stopped("临近自动化排班窗口，已提前安全收尾")

    def _interruptible_wait(self, delay):
        # 轮间最长等待 14 秒，期间也按缓存时限检查排班。
        deadline = time.monotonic() + delay
        while delay > 0 and not self._stop_event.wait(min(delay, 3)):
            self._check(schedule=True)
            delay = deadline - time.monotonic()

    def _pause(self, low, high):
        self._check(schedule=True)
        self.wait(random.uniform(low, high))
        self._check()

    def _run(self, mode, words):
        run = dict(run_id=uuid4().hex, mode=mode, started_at=pool.timestamp(), status="done", note="")
        self._delta, self._rows = dict(self._unflushed_delta), []
        self._titles, self._url_titles, self._eligible = defaultdict(dict), {}, {}
        self._failures = 0
        try:
            self._check(schedule=True)
            original = pool.load_pool(self.pool_path, self.staging_dir)
            for url, card in original["cards"].items():
                key = card["norm_title"] or url
                self._url_titles[url] = key
                self._titles[key][url] = card
            self._rows = pool.read_archive(self.db_path)
            self._update(progress="获取知乎登录态")
            self._check(schedule=True)
            cookies = self.cookie_provider()
            self._scan(run, cookies)
            if mode == "deep" and words:
                self._check(schedule=True)
                self._search(run, words)
            self._check()
        except _Stopped as exc:
            run.update(status="stopped", note=str(exc))
        except _RateLimited as exc:
            run.update(status="rate_limited", note=str(exc))
        except ZhihuLoginRequired as exc:
            run.update(status="error", note=str(exc))
            self._update(need_login=True)
            browser_tasks.mark_zhihu_login_stale(str(exc))
        except Exception as exc:
            run.update(status="error", note=f"扫盘异常：{exc}")
        # 同一临界区关闭停止入口并确定终态，之后的 stop 不再改变本次历史。
        with self._lock:
            self._finishing = True
            if self._stop_event.is_set() and run["status"] == "done":
                run.update(status="stopped", note="手动停止")
            run.update(stop_reason=run["note"], finished_at=pool.timestamp(),
                       slots_scanned=self._state["slots_scanned"], requests=self._state["requests"],
                       **{k: v for k, v in self._state.items() if k.startswith("new_")})
        try:
            self._save(run)
            self._unflushed_delta.clear()
        except Exception as exc:
            self._unflushed_delta = dict(self._delta or {})
            message = f"扫盘保存失败：{exc}"
            run.update(status="error", note=message, stop_reason=run["stop_reason"] or message)
        self._titles = self._url_titles = self._eligible = self._rows = self._delta = None
        done = run["status"] == "done"
        self._update(status=run["status"], progress="扫盘完成" if done else run["note"],
                     error=run["note"] if run["status"] in ("error", "rate_limited") else "",
                     last_run=run, stop_reason=run["stop_reason"], pct=100 if done else self._state["pct"],
                     **{k: v for k, v in run.items() if k.startswith("new_")})

    def _save(self, run):
        # 跨进程重新读取底池，合并本次增量；网络等待期间不持有文件锁。
        try:
            rows = pool.read_archive(self.db_path)
        except (sqlite3.Error, OSError):
            rows = self._rows
            run["note"] = (run["note"] + " 收尾时参考库不可读，新增统计沿用开扫时的库。").strip()
        pool.persist_scan(self._delta, self.pool_path, self.staging_dir, run=run, rows=rows)

    def _checkpoint(self):
        pool.persist_scan(self._delta, self.pool_path, self.staging_dir)
        self._delta.clear()
        self._unflushed_delta.clear()

    def _accept(self, run, payload, channel):
        items, filters = pool.parse_page(payload, channel)
        stamp = pool.timestamp()
        touched = set()
        new = self._state["new_cards"]
        for item in items:
            card = pool.normalize_card(item, run["run_id"], stamp)
            if card:
                url = card["url"]
                key = card["norm_title"] or url
                if url in self._url_titles:
                    key = self._url_titles[url]
                else:
                    self._url_titles[url] = key
                    new += 1
                touched.add(key)
                pool.merge_card(self._titles[key], card)
                pool.merge_card(self._delta, card)
        if items:
            # 只重算本页涉及的书名，防止已有同名高赞卡暂时被双计。
            changed = [c for key in touched for c in self._titles[key].values()]
            current, _ = pool.classify_cards(changed, self._rows, date.today(), run["run_id"])
            for key in touched:
                self._eligible.pop(key, None)
            for c in current:
                if c["status"] == "candidate" and c["is_latest_new"]:
                    self._eligible[c["norm_title"] or c["url"]] = c
            self._update(slots_scanned=self._state["slots_scanned"] + len(items),
                         new_cards=new, **pool.scan_increments(self._eligible.values()))
        return filters

    def _request(self, run, cookies, query, channel):
        self._check(schedule=True)
        self._update(requests=self._state["requests"] + 1, progress=channel)
        try:
            response = self.fetcher(_TAB + query, cookies)
            payload = _read_response(response, getattr(response, "status_code", 200))
        except _RateLimited:
            raise
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in _LIMITED:
                raise _RateLimited(f"知乎返回 HTTP {status}，已停止扫盘") from exc
            self._failures += 1
            if self._failures >= 3:
                raise RuntimeError("连续三次列表请求失败，已停止扫盘") from exc
            return {}
        self._failures = 0
        return self._accept(run, payload, channel)

    def _scan(self, run, cookies):
        filters = self._request(run, cookies, "modules=billboard,today_read,feed_card", "首页")
        for (kind, key), channel in filters.items():
            self._pause(0.85, 1.5)
            query = urlencode(dict(modules="billboard", billboard_type=kind, billboard_filter=key))
            self._request(run, cookies, query, channel)
        self._checkpoint()
        bases, pages, interval = _MODES[run["mode"]]
        for index, base in enumerate(bases):
            if index:
                self._pause(*interval)
            self._check(schedule=True)
            self._update(round=index + 1)
            for page in range(pages):
                if page or not index:
                    self._pause(0.9, 1.55)
                query = urlencode(dict(modules="feed_card", offset=base + page * 10, limit=10))
                self._request(run, cookies, query, f"推荐第 {index+1} 轮 {page+1}/{pages} 页")
                self._update(pct=round(95 * (index * pages + page + 1) / (pages * len(bases))))
            self._checkpoint()

    def _search(self, run, words):
        # Playwright 同步事件在浏览器调用期间派发，按小段等待并检查停止信号。
        with _browser() as browser:
            page = browser.page
            pending = []

            def receive(response):
                if "search_v3" in response.url and urlsplit(response.url).hostname in (
                        "www.zhihu.com", "api.zhihu.com"):
                    pending.append(response)

            page.on("response", receive)
            try:
                for word in words:
                    self._check(schedule=True)
                    channel = "km_search/" + word
                    self._update(progress=f"搜索「{word}」")
                    _navigate(page, "https://www.zhihu.com/search?" + urlencode(
                        dict(type="km_general", q=word)))
                    for step in range(4):
                        if step:
                            self._check(schedule=True)
                            page.mouse.wheel(0, 650)
                        for _ in range(10):
                            self._check()
                            page.wait_for_timeout(100)
                            require_login(page)
                            while pending:
                                response = pending.pop(0)
                                self._update(requests=self._state["requests"] + 1)
                                self._accept(run, _read_response(response, response.status), channel)
                    self._checkpoint()
            finally:
                page.remove_listener("response", receive)
