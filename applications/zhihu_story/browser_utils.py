# ============================================================
# browser_utils.py — 浏览器适配层纯工具/常量（P0 拆分叶子模块）
#
# 仅标准库依赖，被 browser_adapter 与三个 mixin 共享；放叶子是
# 为了让 mixin -> utils 单向引用、adapter 组合类再收敛三方，杜绝环。
# ============================================================

import html as _html
import logging
import os
import re
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

from core.paths import data as _data_path
from core.zhihu_links import extract_answer_id, normalize_author_url, normalize_question_url
from core.task_context import WebInteractionError, WorkflowCancelled


def story_html_to_text(html):
    """保留段落与转义文字，供服务端草稿全文检查使用。"""
    class Text(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts = []

        def handle_starttag(self, tag, attrs):
            if tag in ('p', 'div', 'br', 'li', 'h1', 'h2', 'h3', 'blockquote'):
                self.parts.append('\n')

        def handle_endtag(self, tag):
            if tag in ('p', 'div', 'li', 'h1', 'h2', 'h3', 'blockquote'):
                self.parts.append('\n')

        def handle_data(self, value):
            self.parts.append(value)

    parser = Text()
    parser.feed(html or '')
    return re.sub(r'[\u200b-\u200d\ufeff]', '', ''.join(parser.parts)).strip()


def _find_edge():
    """定位系统 Edge 可执行文件：AQ_EDGE_PATH 环境变量 → x86 → x64 →
    注册表 App Paths（用户级/便携安装兜底）。找不到返回 None。"""
    cand = os.environ.get("AQ_EDGE_PATH", "").strip()
    if cand and os.path.isfile(cand):
        return cand
    for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if os.path.isfile(p):
            return p
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(
                        hive, "Software\\Microsoft\\Windows\\"
                              "CurrentVersion\\App Paths\\msedge.exe") as key:
                    path, _ = winreg.QueryValueEx(key, "")
                    if path and os.path.isfile(path):
                        return path
            except OSError:
                continue
    except Exception:
        pass
    return None


EDGE_PATH = _find_edge()
USER_DATA_DIR = _data_path("data", "browser_profile")
STORAGE_STATE_PATH = _data_path("config", "browser_state.json")

def _detect_edge_major_version(edge_path):
    """从本机 Edge 安装目录读取真实主版本号（无子进程开销，失败回落默认版本）。"""
    if edge_path:
        try:
            app_dir = os.path.dirname(edge_path)
            majors = []
            for entry in os.listdir(app_dir):
                m = re.match(r"^(\d{2,3})\.\d+\.\d+\.\d+$", entry)
                if m and os.path.isdir(os.path.join(app_dir, entry)):
                    majors.append(int(m.group(1)))
            if majors:
                return max(majors)
        except OSError:
            pass
    return 159


_EDGE_MAJOR_VERSION = _detect_edge_major_version(EDGE_PATH)

# 无头模式下 Playwright 默认 UA 含 "HeadlessChrome"，知乎据此不加载
# 作者内容列表（列表空 → 采集 0 篇、判定失败；前台正常）。动态对齐本机实装
# Edge 主版本号，避免写死过时版本号造成 UA 与真实浏览器内核漂移。
_CLEAN_EDGE_UA = (
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{_EDGE_MAJOR_VERSION}.0.0.0 "
    f"Safari/537.36 Edg/{_EDGE_MAJOR_VERSION}.0.0.0"
)

_ZHIHU_HOME = "https://www.zhihu.com/"

# 页面交互超时（毫秒）：所有 evaluate/goto 必须有界。
# 历史事故：风控页/加载中页面会让 evaluate 无限阻塞（进程挂死数
# 分钟无日志），任何交互都不允许无界等待。
_EVAL_TIMEOUT = 15000
# 知乎问题页脚本较重，20s 常不够（2026-08-27 两次真实运行均在
# open_question goto 20s 超时击穿任务）；提到 35s + 调用处双重试。
_NAV_TIMEOUT = 35000
# 浏览器进程启动超时（毫秒）。启动无日志是历史卡死事故的高发段：
# playwright 驱动或 Edge 拉起失败时无任何输出，必须显式超时。
_LAUNCH_TIMEOUT_MS = 60000


LOGIN_EXPIRED_MSG = (
    "知乎登录态已失效（页面被重定向到登录页），请在控制台右上角「设置」里"
    "重新登录知乎，然后再点刷新")


class ZhihuLoginRequired(RuntimeError):
    """知乎登录态失效，需用户重新登录。"""


# 捕获页面抖动而降级时，取消、登录失效或网站明确限制必须交回上层。
INTERACTION_ABORTS = (WorkflowCancelled, WebInteractionError, ZhihuLoginRequired)


def report_progress(logger, source, progress, text):
    """进度展示失败不阻断业务，用户取消和登录失效必须向上传递。"""
    logger.info("%s：%s", source, text)
    if progress:
        try:
            progress(text)
        except INTERACTION_ABORTS:
            raise
        except Exception:
            logger.debug("界面进度更新失败", exc_info=True)


def page_needs_login(page):
    """当前页面是否停在知乎登录页（登录态失效的直接证据）。

    判定口径唯一来源：cookie 里的 z_c0 会因「服务端已登出」而假阳性
    （2026-09-19 看板/草稿箱「刷新失败」的真因），页面被 302 到
    /signin 才是硬证据。放叶子模块供 adapter / 写通道 / 抓取链路共用
    （2026-09-23 从 browser_adapter 迁入，adapter 继续 re-export 兼容）。
    """
    try:
        url = page.url or ""
    except Exception:             # noqa: BLE001 页面已关/上下文已断
        return False
    return isinstance(url, str) and "/signin" in url


def require_login(page):
    if page_needs_login(page):
        raise ZhihuLoginRequired(LOGIN_EXPIRED_MSG)


def require_answer_target(page, requested_url):
    """发评论前核对真实回答页，避免被重定向后误评另一篇或问题首页。"""
    require_login(page)
    wanted = extract_answer_id(str(requested_url or ""))
    if wanted:
        actual = urlsplit(str(page.url or ""))
        if extract_answer_id(actual.path) != wanted:
            raise RuntimeError("已离开目标回答，停止互动")


def build_draft_marker(text, limit=60):
    """从故事原文生成草稿确认 marker：剥掉全部空白与零宽字符。

    知乎把 md 导入为 HTML（段落 \n\n → <br><br>），纯文本在两侧的
    空白形态不同；剥空白与零宽字符后双方可逐字匹配。"""
    return re.sub(r"[\s\u200b-\u200d\ufeff]+", "", text or "")[:limit]


def clean_story_markdown(text):
    """故事 md → 纯文本：`## **N**` → `N`、`**x**` → `x`。

    知乎编辑器不识别 md 符号，直接 fill 会把 `## **1**` 原样写进
    草稿。此函数同时供 text/plain 粘贴通道和保存确认 marker 使用。"""
    if not text:
        return ""
    text = re.sub(r"^#{1,6}[ \t]+", "", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    paras = [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]
    return "\n\n".join(paras)


def _sequential_numeric_heading_indices(paras):
    """识别独占一行的连续纯数字分节号（1, 2, 3… 至少 3 节），用于富文本加粗渲染。"""
    nums = [(i, int(p)) for i, p in enumerate(paras) if re.fullmatch(r"[1-9]\d?", p)]
    start = next((pos for pos, (_, val) in enumerate(nums) if val == 1), None)
    if start is None:
        return set()
    run = [nums[start]]
    for item in nums[start + 1:]:
        if item[1] == run[-1][1] + 1:
            run.append(item)
        else:
            break
    return {idx for idx, _ in run} if len(run) >= 3 else set()


def story_markdown_to_html(text):
    """故事 md → 粘贴 HTML：`## **N**` 或连续纯数字分节 `1`/`2`/`3` → `<p><b>N</b></p>`，`**x**` → `<b>x</b>`。

    知乎编辑器是 Draft.js，粘贴富文本时按块解析并落盘（<p>/<b> 真实
    保存）；fill 纯文本做不到格式。空段丢弃，段落转 <p> 块；先转义
    文本里的 `<`、`>`、`&`，防止 Draft.js 把正文符号当 HTML 标签吞掉。"""
    paras = [p.strip() for p in re.split(r"\n\s*\n+", text or "") if p.strip()]
    bold_headings = _sequential_numeric_heading_indices(paras)
    blocks = []
    for idx, p in enumerate(paras):
        if idx in bold_headings:
            blocks.append(f"<p><b>{_html.escape(p, quote=False)}</b></p>")
            continue
        m = re.match(r"^#{1,6}[ \t]+(.+)$", p)
        escaped = _html.escape(m.group(1) if m else p, quote=False)
        inner = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
        blocks.append(f"<p>{inner}</p>")
    return "".join(blocks)


# 三个入口共用回答边界和点击白名单。首答就绪轮询与后续读取共用本页点击记录。
_ANSWER_SCOPE_JS = r"""
  const roots = '.QuestionAnswer-content, .AnswerItem';
  // 排除评论/弹窗/推荐/广告区；仅豁免知乎热评修饰符 .RichContent--hasHotComment 与
  // .ContentItem-actions--hasHotComment，绝不豁免 data-ad / role="dialog" / CommentItem 等硬排除节点。
  const outside = '[class*="comment" i]:not(.RichContent.RichContent--hasHotComment):not(.ContentItem-actions.ContentItem-actions--hasHotComment), ' +
    '[class*="reply" i], [class*="replies" i], ' +
    'dialog, [role="dialog"], [class*="modal" i], [class*="dialog" i], ' +
    '[class*="recommend" i], .Ad, .Ads, .AdCard, [data-ad], [class*="advert" i], .Banner, .Promo';
  const visible = el => !!el && el.isConnected && el.getClientRects().length > 0 &&
    !el.closest('[hidden], [inert], [aria-hidden="true"]') &&
    el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
  const compact = s => (s || '').replace(/[\s\u200b-\u200d\ufeff]/g, '');
  const rootOf = el => el.closest(roots);
  const own = (scope, el) => el && rootOf(el) === scope && !el.closest(outside);
  const richOf = scope => {
    const rich = scope.querySelector('.RichContent');
    return own(scope, rich) ? rich : null;
  };
  const bodyOf = scope => {
    const root = richOf(scope) || scope;
    const body = root.querySelector('.RichContent-inner') || root.querySelector('.RichText');
    return own(scope, body) ? body : null;
  };
  const blockTag = /^(?:P|DIV|LI|BLOCKQUOTE|H[1-6]|SECTION|ARTICLE|PRE|TR)$/;
  const readBodyText = body => {
    if (!body) return '';
    if (!body.querySelector(outside)) return body.innerText || '';
    const walk = node => {
      if (node.nodeType === 3) return node.nodeValue || '';
      if (node.nodeType !== 1 || node.matches(outside) || !visible(node)) return '';
      if (node.tagName === 'BR') return '\n';
      const text = !node.querySelector(outside)
        ? (node.innerText || '')
        : Array.from(node.childNodes, walk).join('');
      return blockTag.test(node.tagName) && text ? ('\n' + text + '\n') : text;
    };
    return walk(body).replace(/\n{3,}/g, '\n\n').trim();
  };
  const answerLink = scope => scope.querySelector('.ContentItem-time a[href*="/answer/"], ' +
    'a.ContentItem-time[href*="/answer/"], a.answerpermalink, .ContentItem-actions a[href*="/answer/"]') ||
    scope.querySelector('a[href*="/answer/"]:not(.RichContent a)');
  const answerId = scope => scope.getAttribute('data-answer-id') ||
    scope.getAttribute('data-zop')?.match(/"itemId"\s*:\s*"?(\d+)/)?.[1] ||
    (answerLink(scope)?.href || '').match(/\/answer\/(\d+)/)?.[1] || '';
  const paidContainer = '.PaidAnswer, .PaidPreview, [class*="Paid" i], ' +
    '[class*="Paywall" i], [class*="Vip" i], [class*="Member" i]';
  const signals = scope => {
    const has = (selector, pattern) => findNodes(scope, selector).some(el =>
      own(scope, el) && visible(el) && (!pattern || pattern.test(compact(el.innerText))));
    const body = bodyOf(scope);
    // 只有嵌套在正文 bodyOf(scope) 内部的专栏 LinkCard 才是归属卡片；正文外的 .LinkCard 仍按付费墙处理。
    const isInlineCard = el => !!body && body.contains(el) && !!el.closest('.RichText-LinkCardContainer, .LinkCard');
    const paidLinks = findNodes(scope, 'a[href*="/market/paid_column/"]').filter(el =>
      own(scope, el) && visible(el));
    const paywallLink = paidLinks.some(el => !isInlineCard(el));
    const inlineYanxuan = paidLinks.some(el => isInlineCard(el));
    // 会员徽标不代表正文付费。只有明确的付费卡片、预览或专栏提示才算盐选信号。
    const paywall = has('[class*="PaidPreview" i], .PaidAnswer-preview, [class*="Paywall" i]') ||
      paywallLink ||
      has('button, a, span, [class*="paid" i], [class*="yanxuan" i], .RichContent > div',
          /^(?:开通盐选会员|付费专栏|盐选会员专享)/);
    const paid_marker = paywall || scope.matches('.PaidAnswer, .PaidPreview, [class*="Paywall" i]') ||
      has('[class*="PaidAnswer"], [class*="PaidColumn"], [class*="YanxuanCard"]') ||
      has('a, span, .RichContent > div, [class*="yanxuan" i]', /^盐选专栏/);
    return {
      paywall,
      paid_marker,
      is_paid_yanxuan: paid_marker || inlineYanxuan,
      has_fiction_disclaimer: has('[class*="badge" i], [class*="notice" i], [class*="disclaimer" i], ' +
        '[class*="label" i], [class*="tag" i], [class*="fiction" i], [role="note"]', /虚构创作/),
    };
  };
  const historyKey = Symbol.for('autoquill.answerExpansions');
  const clicks = document[historyKey] ||= new Map();
  const snapshot = (scope, index = 0) => {
    const id = answerId(scope);
    // 缺少永久链接时，首答轮询也不能在节点被替换后反复点同一位置。
    const key = id || location.href + '#slot:' + index;
    if (clicks.has(scope)) return clicks.get(scope);
    if (clicks.has(key)) return clicks.get(key);
    const timeEl = scope.querySelector('.ContentItem-time');
    const pubLabelRe = /^发布于\s*(?:\d|刚刚|昨天|前天)/;
    const pubLabel = [
      timeEl?.getAttribute('aria-label') || '',
      timeEl?.querySelector('a[aria-label]')?.getAttribute('aria-label') || '',
    ].map(s => s.trim()).find(s => pubLabelRe.test(s)) || '';
    const timeRaw = pubLabel || (timeEl?.textContent || '');
    const author = scope.querySelector('.AuthorInfo a[href*="/people/"], a.UserLink-link[href*="/people/"]') ||
      scope.querySelector('a[href*="/people/"]:not(.RichContent a)');
    const path = author?.getAttribute('href')?.match(/(\/people\/[^/?#]+)/);
    const rich = richOf(scope);
    return {
      ...signals(scope), id, key, length: readBodyText(bodyOf(scope)).length,
      was_collapsed: !!rich?.matches('.is-collapsed, [aria-expanded="false"]'),
      publish_time: timeRaw.trim().replace(/^发布于/, '').trim() || '',
      answer_url: answerLink(scope)?.href || location.href,
      author_url: path ? 'https://www.zhihu.com' + path[1] + '/answers' : '',
      author_name: (author?.textContent || '').replace(/[\u200b-\u200d\ufeff]/g, '').trim().slice(0, 40),
    };
  };
"""

_ANSWER_EXPAND_JS = r"""
  const normal = '.RichContent-collapsedText, button.ContentItem-more, button.ContentItem-rightButton';
  const forbiddenBase = 'a[href], [href], [role="link"], [data-href], [data-url], [target], ' +
    '[disabled], [aria-disabled="true"], [aria-expanded="true"], [aria-haspopup], form, ' +
    '[form], [formaction], [class*="purchase" i], [class*="upsell" i], [class*="paywall" i], ' +
    '[class*="buy" i], [class*="subscribe" i], [class*="unlock" i], [class*="cta" i], ' +
    '[onclick*="location" i], [onclick*="window.open" i], [class*="promotion" i], ' +
    '[class*="member" i], [class*="paybutton" i], [class*="paidcolumn" i]';
  const forbidden = forbiddenBase + ', .ContentItem-actions';
  const expandText = /^(?:阅读全文|展开阅读全文|继续阅读|展开全文)$/;
  const safeOverlayAction = /^(?:expand|toggle|unfold)$/i;
  // 登录态新版 UI 的「展开」遮罩按钮挂载在折叠回答的 .ContentItem-actions 内：
  // 必须同时满足已折叠、无付费墙、精确属性与文案、无外部表单/未知 data-action 才放行点击。
  const isOverlayToggle = btn => !!btn && btn.matches('button[data-content-toggle-placement="overlay"]') &&
    !!btn.closest('.ContentItem-actions') && compact(btn.innerText) === '展开';
  const isSafeOverlayExpand = (rich, before, btn) => {
    if (!isOverlayToggle(btn) || !rich?.matches('.is-collapsed, [aria-expanded="false"]') || before.paywall) return false;
    const aria = compact(btn.getAttribute('aria-label') || '');
    if (aria && aria !== '展开') return false;
    const action = (btn.getAttribute('data-action') || '').trim();
    if (action && !safeOverlayAction.test(action)) return false;
    return !btn.hasAttribute('form') && !btn.hasAttribute('formaction');
  };
  const blocked = /购买|开通|付费|解锁|会员|登录|下载|App|收起/i;
  const actionRisk = /purchase|buy|pay|vip|unlock|member|subscribe|upsell/i;
  const hasPurchaseAction = el => [
    el.getAttribute('data-action'), el.getAttribute('class'), el.getAttribute('aria-label')
  ].some(value => actionRisk.test(value || ''));
  const expand = (scope, before, el) => {
    const rich = richOf(scope);
    if (!rich || !el || clicks.has(before.key) || !own(scope, el) ||
        el.closest('.RichContent') !== rich) return false;
    // 折叠文案常嵌在真正的按钮里，先核对整个按钮，避免只读到 CTA 中的局部文案。
    const btn = el.closest('button, [role="button"]') || el;
    const overlay = isSafeOverlayExpand(rich, before, btn);
    if (!rich.contains(btn) || !visible(btn) || btn.closest(overlay ? forbiddenBase : forbidden) ||
        el.closest(paidContainer) || hasPurchaseAction(btn) || hasPurchaseAction(el) ||
        btn.querySelector('a[href]') || btn.matches(':disabled, a, [type="submit"]') ||
        getComputedStyle(btn).pointerEvents === 'none') return false;
    const body = bodyOf(scope);
    for (let parent = btn.parentElement; parent && parent !== scope; parent = parent.parentElement) {
      if (hasPurchaseAction(parent)) return false;
      if (parent === rich || parent.contains(body)) continue;
      if (overlay && parent.matches('.ContentItem-actions')) continue;
      if (rich.contains(parent) && blocked.test(compact(parent.innerText))) return false;
    }
    const text = compact(btn.innerText);
    if (blocked.test(compact(btn.textContent + (btn.title || '') + (btn.getAttribute('aria-label') || '')))) return false;
    if (!overlay && !expandText.test(text)) return false;
    if (!btn.matches('button, [role="button"]') &&
        !(btn.matches(normal) && /^(?:阅读全文|展开阅读全文)$/.test(text))) return false;
    clicks.set(scope, before);
    clicks.set(before.key, before);
    btn.click();
    return true;
  };
"""

# 就绪阶段只检查首答，不扫描其余回答。
_EXPAND_FIRST_COLLAPSED_JS = r"""
() => {
  // 只在首答内部查找所有信号，跳过排在可见徽标前的隐藏副本。
  const findNodes = (root, selector) =>
    Array.from(root.getElementsByTagName('*')).filter(el => el.matches(selector));
""" + _ANSWER_SCOPE_JS + _ANSWER_EXPAND_JS + r"""
  const first = document.querySelector('.QuestionAnswer-content, .AnswerItem');
  if (!first || first.closest(outside)) return false;
  const scope = first.matches('.AnswerItem') ? first : first.querySelector('.AnswerItem') || first;
  const rich = richOf(scope);
  if (!rich) return false;
  const btn = rich.querySelector('.RichContent-collapsedText') ||
    rich.querySelector('button[data-content-toggle-placement="overlay"]') ||
    rich.querySelector('button.ContentItem-more, button.ContentItem-rightButton') ||
    rich.querySelector('button, [role="button"]');
  return expand(scope, snapshot(scope), btn);
}
"""

# 首答与多答走同一条读取路径。先为所有候选保存时间和作者，再并行等待各自正文稳定。
_READ_ANSWERS_JS = r"""
  const findNodes = (root, selector) => Array.from(root.querySelectorAll(selector));
""" + _ANSWER_SCOPE_JS + r"""
  // 跳过顶部吸顶条 HEADER.LeanAppHeaderBar[role="banner"] 里的隐藏/吸顶 h1，精确定位主问题标题 h1。
  const skipH1 = roots + ', .QuestionAnswers-answers, .RichContent, header:not(.QuestionHeader), [role="banner"], nav, footer';
  const h1 = Array.from(document.querySelectorAll('h1.QuestionHeader-title, .QuestionPage h1, main h1, h1'))
    .find(el => !el.closest(skipH1)) || document.querySelector('h1');
  const title = h1?.textContent.trim() || '';
  const legacyPills = Array.from(document.querySelectorAll(
    '.QuestionHeader-topics .TopicLink, .QuestionHeader-topics a[href*="/topic/"], .QuestionHeader-tags .Tag'));
  const legacyTopics = [...new Set(legacyPills.map(el => compact(el.textContent)).filter(Boolean))];
  const inModernHeader = el => {
    if (el.closest(roots + ', .QuestionAnswers-answers, .RichContent, .Question-sideColumn, ' +
        '[class*="Banner"], [class*="AdTag" i], nav, header:not(.QuestionHeader), footer, ' +
        '[class*="Related" i], [class*="Similar" i]') || el.closest(outside)) return false;
    if (el.closest('.QuestionHeader')) return true;
    if (!h1) return false;
    // 登录态新版页头：话题胶囊位于标题 h1 之前，且必须与 h1 同属紧邻的页头子树（不跨到整页容器）。
    const beforeTitle = !!(el.compareDocumentPosition(h1) & Node.DOCUMENT_POSITION_FOLLOWING);
    if (!beforeTitle) return false;
    let cur = h1.parentElement;
    for (let depth = 0; cur && cur !== document.body && !cur.matches('.QuestionPage, main') && depth < 3; depth++, cur = cur.parentElement) {
      if (cur.contains(el)) return true;
    }
    return false;
  };
  const modernTopics = legacyTopics.length ? [] : [...new Set(
    Array.from(document.querySelectorAll('.Tag a.TopicLink[href*="/topic/"], .Tag-content a[href*="/topic/"]'))
      .filter(inModernHeader)
      .map(el => compact(el.textContent))
      .filter(Boolean)
  )];
  const topics = (legacyTopics.length ? legacyTopics : modernTopics).slice(0, 12);
  const containers = [];
  const seenIds = new Set();
  for (const scope of document.querySelectorAll(roots)) {
    if (!visible(scope) || scope.closest(outside) ||
        (scope.matches('.QuestionAnswer-content') && scope.querySelector('.AnswerItem')) ||
        containers.some(parent => parent.contains(scope))) continue;
    const id = answerId(scope);
    if (id && seenIds.has(id)) continue;
    if (id) seenIds.add(id);
    containers.push(scope);
    if (containers.length === limit) break;
  }
  const preTimes = containers.map(snapshot);
""" + _ANSWER_EXPAND_JS + r"""
  const controls = rich => rich ? Array.from(rich.querySelectorAll(normal + ', button, [role="button"], a[href]')) : [];
  const locate = (original, id) => {
    // 重排有时仅移除带 permalink 的时间节点，此时仍可使用原回答节点。
    if (original.isConnected && (!id || !answerId(original) || answerId(original) === id)) return original;
    if (!id) return null;
    return Array.from(document.querySelectorAll(roots)).find(el =>
      !el.closest(outside) && !el.querySelector('.AnswerItem') && answerId(el) === id);
  };
  const clean = s => (s || '').replace(/[^\w一-龥 .\-]/g, ' ').replace(/\s+/g, ' ').trim();
  // 统一互动数字解析（与推荐页 numOf 同口径）：支持「1.2 万」「1.2万」
  // 「1,234」「1234」。clean() 会把逗号替换成空格，故这里先归一空白再解析。
  const parseNum = s => {
    const text = (s || '').replace(/,/g, '').replace(/\s+/g, '');
    const mm = text.match(/(\d+(?:\.\d+)?)(万)?/);
    if (!mm) return null;
    const n = parseFloat(mm[1]);
    if (isNaN(n)) return null;
    return Math.round(n * (mm[2] ? 1e4 : 1));
  };

  const read = async (original, i) => {
    const before = preTimes[i];
    let scope = locate(original, before.id);
    if (!scope) return null;
    const clicked = controls(richOf(scope)).some(el => !el.matches('a') && expand(scope, before, el));
    if (clicked) {
      let prev = before.length, stable = 0;
      for (let step = 0; step < 10; step++) {
        await new Promise(r => setTimeout(r, 350));
        scope = locate(original, before.id);
        const len = scope ? readBodyText(bodyOf(scope)).length : 0;
        if (scope && signals(scope).paywall) break;
        const grewNow = len !== before.length;
        const unwrappedNow = before.was_collapsed && !!scope &&
          !richOf(scope)?.matches('.is-collapsed, [aria-expanded="false"]');
        const neededStable = (!grewNow && unwrappedNow) ? 4 : 2;
        stable = len && (grewNow || unwrappedNow) && len === prev ? stable + 1 : 0;
        if (stable >= neededStable) break;
        prev = len;
      }
    }
    if (!scope || !scope.isConnected) return null;
    const answerEl = bodyOf(scope);
    const rawBody = readBodyText(answerEl);
    const answer = rawBody.replace(/\n{3,}/g, '\n\n').replace(/[\u200b-\u200d\ufeff]/g, '').trim();
    const after = signals(scope);
    const paid = before.is_paid_yanxuan || after.is_paid_yanxuan;
    const paidMarker = before.paid_marker || after.paid_marker;
    const rich = richOf(scope);
    const buttons = controls(rich).filter(el => own(scope, el) && visible(el) &&
      (!el.closest('.ContentItem-actions') || isOverlayToggle(el)) &&
      el.closest('.RichContent') === rich);
    const collapsed = rich?.matches('.is-collapsed, [aria-expanded="false"]') ||
      buttons.some(el => expandText.test(compact(el.innerText)) || isOverlayToggle(el) ||
        (el.matches(normal) && !!compact(el.innerText) &&
         !el.hasAttribute('data-zop-retract-question') && !/收起/.test(el.innerText)));
    const grew = clicks.has(before.key) && rawBody.length > before.length;
    const unwrapped = clicks.has(before.key) && before.was_collapsed && !collapsed;
    const open = buttons.some(el => /^收起(?:全文)?$/.test(compact(el.innerText))) ||
      findNodes(scope, '.ContentItem-actions button').some(el =>
        own(scope, el) && visible(el) && /^收起(?:全文)?$/.test(compact(el.innerText)));
    const full = answer && !collapsed && !after.paywall &&
      (grew || open || unwrapped || (!paidMarker && !clicks.has(before.key)));
    const expand_state = full ? 'expanded' : (paid ? 'paid_preview' : 'unknown');
    const allBtns = Array.from(scope.querySelectorAll('.ContentItem-actions button, .ContentItem-actions span'));
    const labels = allBtns.filter(el => own(scope, el)).map(el => clean(el.textContent)).filter(Boolean);
    const likesEl = findNodes(scope, '.VoteButton').find(el => own(scope, el));
    const likes = likesEl ? parseNum(likesEl.textContent) : null;
    const commentsMatch = labels.find(l => l.includes('条评论'));
    const commentsNum = commentsMatch ? parseNum(commentsMatch) : null;
    const comments = commentsMatch ? (commentsNum === null ? 0 : commentsNum) : null;
    const numeric = labels
      .filter(l => /^\d[\d,.\s]*万?$/.test(l))
      .map(l => parseNum(l))
      .filter(n => n !== null);
    const others = numeric.filter(n => n !== likes);
    const collects = others.length > 0 ? others[0] : null;
    const hearts = others.length > 1 ? others[1] : null;
    return {
      answer, is_paid_yanxuan: paid, expand_state,
      has_fiction_disclaimer: before.has_fiction_disclaimer || after.has_fiction_disclaimer,
      footer: {
        likes, comments, collects, hearts,
        publish_time: before.publish_time || scope.querySelector('.ContentItem-time')?.innerText.trim() || '',
        answer_url: before.answer_url, author_url: before.author_url, author_name: before.author_name,
      },
    };
  };
  const answers = (await Promise.all(containers.map(read))).filter(Boolean);
"""

_PRIMARY_ANSWER_JS = "async () => { const limit = 1;" + _READ_ANSWERS_JS + r"""
  return { title, topics, ...(answers[0] || {answer: '', footer: {}, expand_state: 'unknown'}) };
}
"""

_VISIBLE_ANSWERS_JS = r"""
async (maxAnswers) => {
  const limit = Math.max(1, Math.min(5, Number(maxAnswers) || 3));
""" + _READ_ANSWERS_JS + r"""
  return { title, topics, answers };
}
"""

# 作者页答案链接列表：标题 + URL + 互动摘要
_AUTHOR_LINKS_JS = r"""
() => {
  const items = Array.from(document.querySelectorAll('.List-item, .AnswerItem, .ContentItem'));
  const out = [];
  const seen = new Set();
  const parseNum = s => {
    const text = (s || '').replace(/,/g, '').replace(/\s+/g, '');
    const mm = text.match(/(\d+(?:\.\d+)?)(万)?/);
    if (!mm) return null;
    const n = parseFloat(mm[1]);
    if (isNaN(n)) return null;
    return Math.round(n * (mm[2] ? 1e4 : 1));
  };
  const normHref = raw => {
    if (!raw) return '';
    if (raw.startsWith('//')) return 'https:' + raw;
    if (raw.startsWith('/')) return 'https://www.zhihu.com' + raw;
    return raw;
  };
  for (const it of items) {
    const link = it.querySelector('a[href*="/answer/"]');
    if (!link) continue;
    const titleEl = it.querySelector('.ContentItem-title, h2');
    const title = titleEl ? titleEl.textContent.trim() : link.textContent.trim();
    if (seen.has(title) || title.length < 4) continue;
    seen.add(title);
    const text = it.textContent || '';
    const likeMatch = text.match(/(?:([\d.,]+\s*万?)\s*赞同|赞同\s*([\d.,]+\s*万?))/);
    const commentMatch = text.match(/([\d.,]+\s*万?)\s*条评论/);
    const href = normHref(link.getAttribute('href') || '');
    const qLink = it.querySelector('a[href*="/question/"]');
    const questionHref = qLink ? normHref(qLink.getAttribute('href') || '') : '';
    const likesRaw = likeMatch ? (likeMatch[1] || likeMatch[2]) : '';
    out.push({
      title: title.slice(0, 120),
      href,
      question_href: questionHref,
      likes: likesRaw ? parseNum(likesRaw) : null,
      comments: commentMatch ? parseNum(commentMatch[1]) : null,
    });
  }
  return out;
}
"""

# 推荐页候选：标题 + 纯问题 URL + 互动指标
# 兼容两种候选页：
#   A) 创作中心问题推荐页 /creator/featured-question/recommend
#      （原 workflow 选题入口；行卡片 .ToolsQuestion，问题链接是纯
#       /question/{id}，互动数据形如「N 浏览 · N 回答 · N 万关注」）
#   B) 首页推荐流（.TopstoryItem 卡片，链接指向答案需规整，互动为赞/评论）
# 互动字段统一为 likes/comments/followers，评分公式在 workflow 侧自适应
_RECOMMEND_QUESTIONS_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  const clean = s => (s || '').replace(/​-‍﻿/g, '').replace(/\s+/g, ' ');
  const numOf = (text, pat) => {
    const mm = text.match(pat);
    if (!mm) return null;
    // 字符类不含空白：卡片文本「获得过 N 个赞同」中「赞同」后的
    // 换行不能被当作数字（曾因此解析出 NaN 评分）
    const s = mm[1].replace(/[,\s]/g, '');
    const n = parseFloat(s);
    if (isNaN(n)) return null;
    return Math.round(n * (s.includes('万') ? 1e4 : 1));
  };
  const links = Array.from(document.querySelectorAll('a[href*="/question/"]'));
  for (const link of links) {
    const href = (link.getAttribute('href') || '');
    const qm = href.match(/\/question\/(\d+)/);
    if (!qm) continue;
    const qid = qm[1];
    const title = clean(link.textContent);
    if (title.length < 4 || seen.has(qid)) continue;
    seen.add(qid);
    // 容器取文本：首页类卡片用 closest；创作中心行卡片无固定类，
    // 用 link 父级（标题+互动行在同一 div 内）。注意 .ToolsQuestion
    // 是整页容器，绝不能作为文本来源（会把整页数字算到每张卡上）
    let card = link.closest('.TopstoryItem, .List-item, .QuestionItem, .ContentItem');
    if (!card) card = link.parentElement;
    const text = clean(card ? card.innerText : title);
    // 互动数据（创作中心页：浏览/回答/关注；首页：赞同/评论）
    // 万前可能有空白（「1.2 万关注」）：空白与万一起收进捕获组，
    // 否则只捕获到 1.2 再乘 1，会把 12000 误解析成 1。
    const likes = numOf(text, /(?:赞同|赞)\s*([\d.,]+\s*万?)/);
    const comments = numOf(text, /([\d.,]+\s*万?)\s*条评论/);
    const answers = numOf(text, /([\d.,]+\s*万?)\s*回答/);
    const followers = numOf(text, /([\d.,]+\s*万?)\s*关注/);
    const hotBadge = card ? card.querySelector('img[src*="hot"], img[alt*="热"], [class*="HotBadge"], [class*="hotTag"]') : null;
    const isHot = !!hotBadge || ['飙升', '火爆', '热门'].some(kw => text.includes(kw));
    out.push({
      title: title.slice(0, 120),
      href: 'https://www.zhihu.com/question/' + qid,
      likes, comments, answers, followers, is_hot: isHot,
    });
  }
  return out;
}
"""

def build_story_record(data, author, source="author_page_dom"):
    """把提取结果构造成采集库记录（补作者/来源/时间戳）。"""
    footer = dict(data.get("footer") or {})
    return {
        "title": (data.get("title") or "").strip(),
        "answer": (data.get("answer") or "").strip(),
        "footer": footer,
        "author": author,
        "source": source,
        "collected_at": time.strftime("%Y-%m-%d"),
    }
