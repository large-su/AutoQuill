# ============================================================
# applications/zhihu_story/browser_session.py
# 会话生命周期：启动/关闭/登录态/storage/多页管理与滚动
# P0 拆分自 browser_adapter.ZhihuBrowser；方法体逐字搬运未改动，
# 行为由 test_browser_adapter 的源码锚点断言守护。
# ============================================================

import json
import logging
import math
import os
import time

log = logging.getLogger(__name__)

from core.task_context import WorkflowCancelled, check_cancel

from .browser_utils import (
    EDGE_PATH,
    _CLEAN_EDGE_UA,
    _LAUNCH_TIMEOUT_MS,
    _ZHIHU_HOME,
)




def _kill_stale_profile_processes(user_data_dir):
    """清理仍占用本 profile 的残留 Edge 进程（Windows，尽力而为）。

    现象：任务被停止/进程被杀后，msedge.exe 可能还握着 user-data-dir
    的 profile 锁；下次新实例启动立即以 exit 21 /
    \"Target page, context or browser has been closed\" 退出，
    并让 Web 通道预检误报「未登录 DeepSeek」。
    只按命令行里的本 profile 路径匹配，绝不碰用户日常浏览器。

    ★★ 2026-09-26 修「互相残杀」（安装版真机事故）：本函数按命令行匹配，
    会连**我们自己正在干活的浏览器**一起 taskkill。自动化常驻后浏览器启动
    频繁（任务 + 网页版登录检查 + 知乎登录态检查 + 登录引导），于是每次新
    启动都杀一遍正在跑的实例——任务被打断、cookie 来不及落盘（会话 cookie
    丢失 = 知乎判定登出），还会形成「越杀越起不来」的死循环。
    现在：进程内还有活着的实例（live_browsers() > 0）就直接返回，
    只在确认「没有自己人」时才清理真正的残留。
    """
    if not user_data_dir or os.name != "nt":
        return
    try:
        from web_drivers.browser_pool import live_browsers
        alive = live_browsers()
        if alive > 0:
            # 自己人还活着：所谓「残留」就是正在工作的浏览器，绝不强杀
            log.debug("跳过残留进程清理（进程内有 %d 个活着的浏览器实例）",
                      alive)
            return
    except Exception:              # noqa: BLE001 拿不到计数就不清理（更安全）
        return
    # PowerShell 单引号字符串中，单引号必须成对转义；按完整
    # --user-data-dir 参数匹配，避免 profile 前缀相同的目录被误杀。
    profile_literal = str(user_data_dir).replace("'", "''")
    script = (
        f"$profile = '{profile_literal}'; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -eq 'msedge.exe' -and "
        "$_.CommandLine -match ('--user-data-dir=\"?' + "
        "[regex]::Escape($profile) + '\"?([ ]|$)') } | "
        "ForEach-Object { [int]$_.ProcessId }")
    try:
        from desktop_utils import run_process_silent
        out = run_process_silent(
            ["powershell", "-NoProfile", "-Command", script],
            text=True, timeout=15)
        if getattr(out, "returncode", 1) != 0:
            log.warning("查询残留 Edge 进程失败（不执行清理）: %s",
                        (getattr(out, "stderr", "") or "").strip())
            return
        pids = [ln.strip() for ln in (out.stdout or "").splitlines()
                if ln.strip().isdigit()]
        if not pids:
            return
        log.warning("尝试清理残留 Edge 进程（占用 profile 锁）: %s",
                    ", ".join(pids))
        kill_args = ["taskkill", "/F"]
        for pid in pids:
            kill_args.extend(["/PID", pid])
        killed = run_process_silent(kill_args, text=True, timeout=15)
        if getattr(killed, "returncode", 1) != 0:
            log.error("清理残留 Edge 进程失败（未确认释放 profile 锁）: %s",
                      (getattr(killed, "stderr", "") or "").strip())
            return
        time.sleep(0.8)   # 等锁释放
    except Exception as exc:
        log.debug("清理残留 Edge 进程失败(不影响启动重试): %s", exc)


def _restorable_cookie(cookie, now):
    """只恢复知乎域的未过期凭证，不向共用 profile 的其他网站回填快照。"""
    if not all(isinstance(cookie.get(field), str) for field in ("name", "domain", "path")):
        return None
    domain = cookie["domain"].lstrip(".").lower()
    if not (domain == "zhihu.com" or domain.endswith(".zhihu.com")):
        return None
    clean = dict(cookie)
    expiry = clean.pop("expires", None)
    if expiry is not None and not isinstance(expiry, bool):
        try:
            expiry = float(expiry)
        except (TypeError, ValueError, OverflowError):
            return clean
        if 0 < expiry <= now:
            return None
        if math.isfinite(expiry):
            clean["expires"] = -1 if expiry <= 0 else expiry
    return clean


class SessionMixin:

    # profile 生命周期租约的等待上限（秒）：单个浏览器实例独占 profile，
    # 拿不到就等——任务默认 90s（够一个任务收尾），登录引导会调大（见 240s）。
    lease_timeout = 90.0

    def start(self):
        """启动持久化上下文，若存在已保存的登录态则自动恢复。
        （持久化 profile 本身也保留 cookie，这里双保险——
        无状态文件时保持全新会话，供首次手动登录。）

        ★ 2026-09-26：启动前先申请 profile 生命周期租约（close 时释放）。
        同一 user-data-dir 并发起两个 Chromium 必然第二个 exitCode=21 失败，
        旧代码还会在失败路径 taskkill 掉正在干活的浏览器——「登录态隔天失效」
        与「重新登录打不开窗口」都源于此。
        """
        from web_drivers.browser_pool import acquire_profile
        if not acquire_profile(self.lease_timeout, purpose="ZhihuBrowser"):
            from web_drivers.browser_pool import ProfileBusy
            raise ProfileBusy(
                "浏览器正被其它任务占用（同一 profile 只能开一个实例）；"
                "若正在跑任务或登录引导，请等它结束再试。")
        self._lease_held = True
        self._browser_opened = False
        try:
            return self._start_locked()
        except BaseException:
            self._shutdown(save=False)
            raise

    def _start_locked(self):
        """真正拉起浏览器（调用方已持有 profile 租约）。"""
        from playwright.sync_api import sync_playwright
        check_cancel()
        t0 = time.time()
        log.info("browser_adapter: 启动浏览器…（Playwright 驱动）")
        self._pw = sync_playwright().start()
        log.info("browser_adapter: 驱动就绪（%.1fs），拉起 Edge 持久化上下文…",
                 time.time() - t0)
        os.makedirs(self.user_data_dir, exist_ok=True)
        if not EDGE_PATH:
            raise RuntimeError(
                "未找到系统 Microsoft Edge！请安装 Edge 后重试"
                "（或设置 AQ_EDGE_PATH 环境变量指向 msedge.exe）")
        launch_kwargs = dict(
            user_data_dir=self.user_data_dir,
            executable_path=EDGE_PATH,
            headless=self.headless,
            locale="zh-CN",
            timeout=_LAUNCH_TIMEOUT_MS,
            args=["--disable-blink-features=AutomationControlled"],
        )
        if self.headless:
            # 无头 UA 含 HeadlessChrome → 知乎不渲染作者列表，
            # 用去掉 Headless 的正常 Edge UA 覆盖。
            launch_kwargs["user_agent"] = _CLEAN_EDGE_UA

        # 后台任务（删除/抓取）刚结束时，同一个持久化 profile 的 Edge
        # 可能还没释放锁，导致新实例启动后立即被关闭。启动前先清残留
        # 进程（任务被停止/进程被杀时最常残留），再进入自动重试。
        for attempt in range(1, 4):
            check_cancel()
            _kill_stale_profile_processes(self.user_data_dir)
            if attempt > 1:
                time.sleep(2.5)
            check_cancel()
            try:
                self.context = self._pw.chromium.launch_persistent_context(**launch_kwargs)
                break
            except WorkflowCancelled:
                raise
            except Exception as exc:
                log.warning("browser_adapter: 浏览器启动失败（第 %d 次）：%s", attempt, exc)
                if attempt == 3:
                    if "browser has been closed" in str(exc):
                        log.error("浏览器 3 次启动失败，可能有 msedge.exe 残留占用 profile 锁。"
                                  "请关闭残留 Edge 进程或重启 AutoQuill 后重试")
                    raise
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.load_storage_state()
        from web_drivers.browser_pool import note_browser_opened
        note_browser_opened()          # 活实例 +1：清理残留进程时据此自保
        self._browser_opened = True
        log.info("browser_adapter: 浏览器就绪（共 %.1fs）", time.time() - t0)
        return self

    def _stop_driver(self):
        """停掉 Playwright 驱动（幂等）：失败路径与 close 共用。"""
        pw, self._pw = getattr(self, "_pw", None), None
        stop = getattr(pw, "stop", None)
        if stop:
            try:
                stop()
            except Exception:          # noqa: BLE001
                pass

    def _release_lease(self):
        """释放 profile 租约（幂等）。"""
        if not getattr(self, "_lease_held", False):
            return
        self._lease_held = False
        from web_drivers.browser_pool import (
            note_browser_closed, release_profile,
        )
        release_profile()
        if getattr(self, "_browser_opened", None) is not False:
            note_browser_closed()
        self._browser_opened = False

    def close(self):
        """只在正常关闭且仍有登录凭证时备份会话，供下次启动补回丢失的 cookie。"""
        self._shutdown(save=True)

    def _shutdown(self, *, save):
        """启动半途失败也必须停掉 Playwright，否则同步事件循环会留在线程池内。"""
        context = getattr(self, "context", None)
        try:
            if save and context and self.is_logged_in():
                self.save_storage_state()
        except Exception:
            log.debug("关闭前保存登录态失败（忽略）", exc_info=True)
        finally:
            self.page = self.context = None
            try:
                if context:
                    context.close()
            except Exception:
                log.debug("关闭浏览器上下文失败", exc_info=True)
            finally:
                try:
                    self._stop_driver()
                finally:
                    self._release_lease()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.close()

    # ----------------------------------------------------------
    # 登录态
    # ----------------------------------------------------------

    def is_logged_in(self):
        """登录检测：以知乎登录凭证 cookie z_c0 为准（httpOnly，
        DOM 选择器会随改版失效，cookie 检测与页面结构无关）。"""
        cookies = self.context.cookies(_ZHIHU_HOME)
        return any(c["name"] == "z_c0" and c.get("value") for c in cookies)

    def save_storage_state(self, path=None):
        """把当前登录态保存到本地文件（含会话 Cookie，勿提交 git）。"""
        path = path or self.storage_state
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        state = self.context.storage_state()
        from core.atomic_file import atomic_write_json
        atomic_write_json(path, state, indent=None)
        log.info("browser_adapter: 登录态已保存 → %s", path)

    def load_storage_state(self, path=None):
        """从本地文件恢复登录态；文件不存在时返回 False（需手动登录一次）。

        ★ 2026-09-23 修：**只补缺，绝不覆盖**。持久化 profile 本身就带 cookie，
        而这份文件可能是几小时前的旧登录态——原先无条件 add_cookies 会用文件里
        的旧 z_c0 盖掉 profile 里刚登录出来的新 z_c0。线上现象：用户在登录窗口
        里登成功，窗口一关（20:56:06）紧接着网页版登录检查启动浏览器又把旧
        cookie 写回（20:56:07「已恢复登录态（79 条 cookie）」）→「登了等于没登」。
        文件的作用只剩「profile 是空的/新建的」时兜底，语义与注释一致。
        """
        path = path or self.storage_state
        if not os.path.exists(path):
            log.info("browser_adapter: 无登录态文件 %s，需手动登录一次", path)
            return False
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError, TypeError) as exc:
            log.warning("browser_adapter: 登录态文件损坏，忽略快照并使用 profile: %s", exc)
            return False
        if not isinstance(state, dict) or not isinstance(state.get("cookies", []), list):
            log.warning("browser_adapter: 登录态文件结构无效，忽略快照并使用 profile")
            return False
        saved = [c for c in (state.get("cookies", []) or [])
                 if isinstance(c, dict)]
        try:
            live = {(c.get("name"), c.get("domain"), c.get("path"))
                    for c in self.context.cookies()}
        except Exception as exc:   # noqa: BLE001 读不到现有 cookie 时不盲目回填
            log.warning("browser_adapter: 读取当前 profile cookie 失败，跳过快照补入（%s）",
                        type(exc).__name__)
            return False

        now = time.time()

        added = 0
        for raw in saved:
            cookie = _restorable_cookie(raw, now)
            if cookie is None:
                continue
            key = (cookie["name"], cookie["domain"], cookie["path"])
            if key in live:
                continue
            try:
                self.context.add_cookies([cookie])
                live.add(key)
                added += 1
            except Exception as exc:  # noqa: BLE001 单条损坏不阻塞启动
                log.warning("browser_adapter: 忽略无效登录态 cookie（%s）", type(exc).__name__)
        log.info("browser_adapter: 已恢复知乎登录态（快照 %d 条，有效补入 %d 条，"
                 "跳过非知乎/过期项，profile 已有的不覆盖）", len(saved), added)
        return True

    # ----------------------------------------------------------
    # 底层：有界页面交互
    # ----------------------------------------------------------

    def open_new_page(self, url=None):
        """新开一个页面（替代中键新开 tab）。"""
        page = self.context.new_page()
        if url:
            page.goto(url, wait_until="domcontentloaded")
        return page

    def switch_page(self, page):
        """切换当前操作页面（批量采集新开 tab 后指向新页）。"""
        self.page = page

    def close_page(self, page):
        try:
            page.close()
        except Exception:
            pass

    def scroll_feed(self, pixels=1500):
        """推荐页滚动加载更多：JS 滚动窗口，与键盘/鼠标解绑。"""
        self._safe_evaluate(f"() => window.scrollBy(0, {int(pixels)})")
        self.page.wait_for_timeout(1200)

    # ----------------------------------------------------------
    # 底层工具（供发布环节等扩展使用）
    # ----------------------------------------------------------
