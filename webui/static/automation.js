/* ============================================================
   automation.js —— 自动化模块前端（24 小时时间轴 · 无人化调度）

   设计口径（用户 2026-09-19 定）：
     · 时间轴要「清晰好看」：24 小时刻度 + 每类任务一条泳道 + 状态配色 + 现在指针；
     · 全部只读展示 + 几个开关（开始/暂停/停止/立即执行/演练发布），配置改动即存；
     · 排班是「时段内铺开」而不是「发一个等一小时」：任务卡上写明
       上限 = 时段分钟 ÷ 最小间隔 + 1，设多了要当场提示排不下；
     · 独立文件，避免把 app.js 撑大（app.js 里的 $ / esc / LEFT_MODES 直接复用）。
   ============================================================ */

let autoData = null;
let autoTimer = null;
let autoSaveTimer = null;
let autoPollInFlight = false;
let autoRouteRange = "today";   // "today" | "window"（4 秒轮询期间保持用户所选视角）
let autoRouteRecentOpen = false;
let autoRouteEventsOpen = null; // null = 自动（≤4 项展开，否则折叠）
let autoHistFilter = "all";     // "all" | "done" | "issue"
const _autoSigs = {};           // 按区块签名跳过无变化的 DOM 整块重建，防轮询吞点击/抖动

function _autoChanged(key, payload) {
  const sig = JSON.stringify(payload);
  if (_autoSigs[key] === sig) return false;
  _autoSigs[key] = sig;
  return true;
}

/* ── 表单编辑保护（2026-09-25 修：用户实测「每日 N 篇」改几遍都弹回旧值）────
   事故链：面板每 4 秒轮询一次状态并**整块重建**配置表单（box.innerHTML=…），
   于是 ① 正在输入的框被销毁重建 → 刚敲的数字被清掉、焦点也丢了；
   ② 保存只挂在 change（失焦）上，被清掉的编辑连一次保存都触发不了；
   ③ 重建后用旧值回写服务器 → 服务端也变成旧值，看起来就是「自动改回默认」。
   现在：有未保存编辑、或焦点还在表单里时，轮询只更新数据、**不重建表单**；
   焦点离开（或保存成功）后再补一次渲染。 */
let autoDirty = false;          // 有未保存的编辑
let autoPendingRender = false;  // 被保护期间攒下的「该重建」信号
let autoSaveRetry = 0;          // 保存失败重试次数（有界，避免死循环）

const AUTO_PLAN_INPUT_IDS = ["autoWinStart", "autoWinEnd", "autoMinGap",
                             "autoGapRatio", "autoJitter", "autoCatchUp",
                             "autoPauseBusy", "autoStockLimit"];

function autoFormBusy() {
  const el = document.activeElement;
  const box = $("autoTaskConfig");
  const inTasks = !!(box && el && box.contains(el));
  const inPlan = !!(el && el.id && AUTO_PLAN_INPUT_IDS.indexOf(el.id) >= 0);
  return autoDirty || inTasks || inPlan || !!(el && $("autoLanes")?.contains(el));
}

function flushAutoRender() {
  if (autoFormBusy() || !autoPendingRender) return;
  autoPendingRender = false;
  renderAutoTaskConfig();
}

const AUTO_STATUS_TEXT = {
  planned: "待执行", running: "执行中", done: "已完成",
  failed: "失败", skipped: "已跳过", needs_human: "需要人工",
};
const AUTO_STATUS_COLOR = {
  planned: "#818cf8", running: "#a78bfa", done: "#34d399",
  failed: "#f87171", skipped: "#3b4762", needs_human: "#fbbf24",
};

// ── 单次任务轴（一天做一次的任务：回复评论 / 打卡互动）────────────────
// 视觉分工（用户 2026-09-27 口径）：**颜色只表达状态**，任务身份用形状 +
// 编号 + 中文标签表达。形状按「动作性质」归类，新增单次任务按性质挑形状即可：
//   菱形 = 回复 / 对话类 · 圆形 = 检查 / 巡检类 · 方形 = 生成 / 写入类 · 三角 = 对外发布类
const SA_SHAPE = { reply_comment: "diamond", checkin: "circle",
                   feedback_refresh: "circle", prepare_relay: "square" };
const SA_ROLE = [
  ["diamond", "回复 / 对话类"],
  ["circle", "检查 / 巡检类"],
  ["square", "生成 / 写入类"],
  ["triangle", "对外发布类"],
];
const SA_STAGE_CHAR = { 1: "\u2460", 2: "\u2461", 3: "\u2462", 4: "\u2463" };
const SA_STAGE_TEXT = { reply_comment: "先回复", checkin: "后检查",
                        feedback_refresh: "每日内容快照",
                        prepare_relay: "人工接力备料" };

function saShapeOf(t) { return SA_SHAPE[t] || "circle"; }
function saColorOf(s) { return AUTO_STATUS_COLOR[s] || "#818cf8"; }
function saStatusText(s) { return AUTO_STATUS_TEXT[s] || s || "-"; }

function autoPad(n) { return (n < 10 ? "0" : "") + n; }

function autoClock(iso) {
  if (!iso) return "-";
  const parts = String(iso).split("T");
  return parts.length > 1 ? parts[1].slice(0, 5) : String(iso).slice(11, 16);
}

function autoMinutes(iso) {
  if (!iso) return -1;
  const t = String(iso).split("T")[1] || "";
  const hm = t.split(":");
  if (hm.length < 2) return -1;
  return parseInt(hm[0], 10) * 60 + parseInt(hm[1], 10);
}

function autoHHMMToMin(s) {
  const p = String(s || "0:0").split(":");
  return (parseInt(p[0], 10) || 0) * 60 + (parseInt(p[1], 10) || 0);
}

function autoCountdown(nextIso, nowIso) {
  if (!nextIso || !nowIso) return "-";
  const a = new Date(nextIso).getTime(), b = new Date(nowIso).getTime();
  if (isNaN(a) || isNaN(b)) return "-";
  let mins = Math.round((a - b) / 60000);
  if (mins < 0) mins = 0;
  if (mins < 60) return mins + " 分钟后";
  return Math.floor(mins / 60) + " 小时 " + (mins % 60) + " 分钟后";
}

async function loadAutomation(force) {
  if (!force && typeof document !== "undefined" && document.hidden) return;
  if (autoPollInFlight) return;
  autoPollInFlight = true;
  try {
    const r = await fetch("/api/automation");
    if (!r.ok) return;
    autoData = await r.json();
  } catch (e) { return; }
  finally { autoPollInFlight = false; }
  renderAutoState();
  renderAutoProgress();
  renderAutoProgressFact();
  renderAutoRouteStats();
  renderAutoTimeline();
  renderAutoSingleAxis();
  renderAutoSingleCards();
  renderAutoTaskConfig();
  renderAutoNotices();
  renderAutoHistory();
  loadAutoArchive();
}

let autoArchiveLoadedAt = 0;
async function loadAutoArchive(force) {
  if (!force && autoArchiveLoadedAt && Date.now() - autoArchiveLoadedAt < 60000) return;
  const box = $("autoArchiveStatus");
  if (!box) return;
  try {
    const r = await fetch("/api/evolution/archive");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const a = await r.json(); autoArchiveLoadedAt = Date.now();
    const state = a.today_status === "recorded" ? "今日已记录" : a.today_status === "missing" ? "今日缺失" : "今日待记录";
    const gaps = Array.isArray(a.missing_dates) && a.missing_dates.length ? " · 缺口 " + a.missing_dates.slice(0, 6).join("、") + (a.missing_dates.length > 6 ? " 等" : "") : " · 无已发现缺口";
    const stateCount = a.state_import_count ? " · 旧台账归档 " + a.state_import_count + " 条" : "";
    box.textContent = state + " · " + (a.snapshot_count || 0) + " 份快照 · " + (a.day_count || 0) + " 个记录日 · 最近成功 " + (a.last_success_date || "暂无") + " · 连续 " + (a.consecutive_days || 0) + " 天" + stateCount + gaps;
    const latest = a.refreshes && a.refreshes.latest, success = a.refreshes && a.refreshes.last_success;
    const warning = $("autoArchiveWarnings"); if (warning) warning.textContent = [].concat(a.invalid_count ? ["校验异常 " + a.invalid_count + " 份，已跳过。"] : [], a.legacy_count ? ["历史导入 " + a.legacy_count + " 份；仅知日期，完整性未知。"] : [], a.state_import_count ? ["旧台账观测归档 " + a.state_import_count + " 条，不计为新的采集。"] : [], success ? ["最近成功：" + String(success.finished_at || success.observed_at || "").replace("T", " ").slice(0, 19) + " · " + (success.count || 0) + " 条"] : [], latest && ["error", "failed", "interrupted", "stopped"].includes(latest.status) ? ["最近失败：" + String(latest.finished_at || latest.started_at || "").replace("T", " ").slice(0, 19) + " · " + (latest.message || latest.error || "未完成")] : [], a.warnings || [], a.missing_dates?.length ? ["缺口只表示没有可用快照，不代表当天没有发表内容。"] : []).join("\n") || "未发现校验异常。";
  } catch (e) { box.textContent = "本地快照状态读取失败：" + e.message; }
}

// 进度事实：今天到底发了几篇，以**线上**为准（本地台账只作审计）。
// 没有快照（还没校核过 / 读不到）时整行隐藏，不显示可能过期的本地数字。
function renderAutoProgressFact() {
  const el = $("autoProgressFact");
  if (!el) return;
  const p = (autoData || {}).site_progress || {};
  const snap = p.snapshot;
  if (!p.ok || !snap) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  const when = (snap.at || "").slice(11, 16);
  const ageMin = p.age_minutes;
  let stale = "";
  if (typeof ageMin === "number" && ageMin > 60) {
    stale = "（" + Math.round(ageMin / 60) + " 小时前，可能已过期）";
  }
  let text = "线上进度 " + (when ? when + " 校核" : "已校核")
    + "：今日已发布 " + (snap.published_today || 0) + " 篇"
    + " · 待发草稿 " + (snap.drafts_pending || 0) + " 篇" + stale;
  const rec = p.reconcile || [];
  const gap = rec.length ? Number(rec[0].delta || 0) : 0;
  if (gap > 0) {
    // 台账曾少算：说明有「报了失败但其实发出去了」的作业，计数已按线上修正
    text += " · 已按线上修正 " + gap + " 篇（台账曾少算）";
  }
  el.hidden = false;
  el.textContent = text;
}

function startAutoPoll() {
  if (autoTimer) return;
  loadAutomation(true);
  autoTimer = setInterval(function () { loadAutomation(false); }, 4000);
}

function stopAutoPoll() {
  if (autoTimer) { clearInterval(autoTimer); autoTimer = null; }
}

function renderAutoState() {
  const st = autoData || {};
  const el = $("autoState"), pill = $("autoStatePill");
  let text = "未启用", cls = "";
  if (st.running) { text = "执行中：" + (st.running.type || ""); cls = "busy"; }
  else if (st.paused) { text = "已暂停"; cls = "paused"; }
  else if (st.enabled) { text = "运行中"; cls = "on"; }
  else if (st.summary && st.summary.in_window === false) { text = "运行中 · 时段外待机"; }
  if (el) { el.textContent = text; el.className = "auto-state " + cls; }
  if (pill) pill.textContent = text;
  const sTop = st.summary || {};
  const dayPill = $("autoDayPill");
  if (dayPill) dayPill.textContent = "今天 · " + (String(st.now || "").slice(0, 10) || "-");
  const nextPill = $("autoNextPill");
  if (nextPill) {
    const nxt = sTop.next_job || {};
    nextPill.textContent = "下次 · " + (nxt.planned_at ? autoClock(nxt.planned_at) : "暂无");
  }
  const winPill = $("autoWindowPill");
  if (winPill) winPill.textContent = "时段 · " + (sTop.window_label || "-");
  const on = !!st.enabled;
  if ($("autoStartBtn")) $("autoStartBtn").hidden = on;
  if ($("autoStopBtn")) $("autoStopBtn").hidden = !on;
  if ($("autoPauseBtn")) {
    $("autoPauseBtn").hidden = !on;
    $("autoPauseBtn").textContent = st.paused ? "继续" : "暂停";
  }
  const hint = $("autoHint");
  if (hint) {
    const s = (st.summary || {});
    hint.textContent = st.paused
      ? ("已暂停：" + (st.pause_reason || "") + "（点「继续」恢复）")
      : ("时段 " + (s.window_label || "-") + " · 今天已完成 " + (s.done_total || 0)
         + "/" + (s.plan_total || 0) + " 项 · 错过补做 " + (s.rescheduled || 0) + " 次");
    const cooling = Object.entries(st.circuit_breakers || {}).map(([type, detail]) => {
      const meta = (s.per_type || {})[type];
      return (meta ? meta.label : type) + " 冷却至 " + String(detail.until || "").slice(11, 16);
    });
    if (cooling.length) hint.textContent += " · " + cooling.join("；") + "，到期自动重试";
  }
  if (typeof window !== "undefined" && window.AutoQuillShell) {
    window.AutoQuillShell.updateGlobalAutoSummary(st);
  }
}

function renderAutoProgress() {
  const box = $("autoProgress");
  if (!box) return;
  const st = autoData || {};
  const s = st.summary || {};
  const per = s.per_type || {};
  const nowMinStr = String(st.now || "").slice(0, 16);
  if (!_autoChanged("progress", [s, nowMinStr, (st.schedule || []).map(function (j) { return [j.type, j.status, j.planned_at]; })])) return;
  const order = Object.keys(per).sort(function (a, b) { return per[a].lane - per[b].lane; });
  let html = "";
  order.forEach(function (t) {
    const m = per[t];
    if (!m.implemented || !m.enabled) return;
    const pct = m.cap ? Math.min(100, Math.round(m.done * 100 / m.cap)) : 0;
    const single = m.job_mode === "single" || m.job_mode === "fixed_daily";
    const fixedDaily = m.job_mode === "fixed_daily";
    // 单次任务（打卡互动）的「每日数量」是班次不是条数：显示成「0/1 项」
    // 会让人以为还差一项配额。这里按语义显示：一天一班 + 当前状态。
    const value = (single && m.cap <= 1) || fixedDaily
      ? "<span class=\"sub\">一天一班</span>"
      : m.done + "<span class=\"sub\"> / " + m.cap + " " + esc(m.unit) + "</span>";
    const jobs = (st.schedule || []).filter(function (j) { return j.type === t; });
    const jstatus = jobs.length ? (AUTO_STATUS_TEXT[jobs[0].status] || jobs[0].status) : "未排班";
    const when = (jobs.length && jobs[0].planned_at) ? autoClock(jobs[0].planned_at) : "-";
    const desc = fixedDaily
      ? ("每天 " + esc(m.at || "23:00") + " 到点串行刷新 · "+ jstatus)
      : single
      ? ("窗口 " + esc((m.window || {}).start || "-") + "–" + esc((m.window || {}).end || "-")
         + " · " + jstatus + " " + when)
      : ("窗口 " + esc(formatWindows(m.windows || [m.window || {}]))
         + " · 间隔 ≥ " + m.min_gap_minutes + " 分钟");
    html += "<div class=\"auto-pcard\">"
      + "<div class=\"l\">" + esc(m.label) + "</div>"
      + "<div class=\"v\">" + value + "</div>"
      + "<div class=\"d\">" + desc + "</div>"
      + "<div class=\"bar\"><i style=\"width:" + pct + "%\"></i></div>"
      + "</div>";
  });
  const next = (s.next_job || {});
  const nextLabel = next.type ? ((per[next.type] || {}).label || next.type) : "";
  const winTag = s.in_window
    ? (st.plan?.schedule_mode === "independent" ? "按任务独立排班" : "时段 " + esc(s.window_label || "-") + " 内")
    : ("时段外待机 · 反馈按点独立采集");
  html += "<div class=\"auto-pcard\"><div class=\"l\">下一次执行</div>"
    + "<div class=\"v\">" + esc(autoClock(next.planned_at)) + "</div>"
    + "<div class=\"d\">" + (next.type
        ? esc(nextLabel) + " · " + esc(autoCountdown(next.planned_at, st.now)) + " · " + winTag
        : "今天没有待执行任务 · " + winTag) + "</div></div>";
  box.innerHTML = html;
}

const AR_GROUP_TAG = {
  automation: ["自动化", "auto"],
  manual: ["手动", "manual"],
  setup: ["设置", "setup"],
  other: ["其他", "other"],
};
const AR_KIND_TEXT = {
  route: "进入路由",
  web_send: "网页发消息",
  api_call: "API 调用",
  login_check: "登录检测",
  login_trigger: "触发登录",
  login_required: "登录失效",
  rate_limited: "限流拦截",
};

function renderAutoRouteStats() {
  const box = $("autoRouteStats");
  if (!box) return;
  const rs = (autoData || {}).route_stats;
  if (!rs || (!rs.today && !rs.window)) {
    box.hidden = true;
    _autoSigs.route = "";
    return;
  }
  if (!_autoChanged("route", [autoRouteRange, rs])) return;
  box.hidden = false;
  const isWin = autoRouteRange === "window";
  const bucket = (isWin ? rs.window : rs.today) || {};
  const t = bucket.totals || {};
  const events = bucket.events || [];
  const recent = (rs.today && rs.today.recent) || bucket.recent || [];
  const activeRoute = rs.active_route || "web";
  const activeDriver = rs.active_driver || "DeepSeek";
  const winDays = (rs.window && rs.window.days) || 7;
  const routesTotal = Number(t.routes_total || 0);
  const webRoutes = Number(t.web_routes || 0);
  const apiRoutes = Number(t.api_routes || 0);
  const webSends = Number(t.web_sends || 0);
  const webNew = Number(t.web_new_chats || 0);
  const webReuse = Number(t.web_reused_chats || 0);
  const apiCalls = Number(t.api_calls || 0);
  const loginChecks = Number(t.login_checks || 0);
  const loginTriggers = Number(t.login_triggers || 0);
  const loginReq = Number(t.login_required || 0);
  const rateLim = Number(t.rate_limited || 0);
  const alerts = loginReq + rateLim;

  const routeBadge = activeRoute === "web"
    ? "<span class=\"ar-badge web\">网页路由 · " + esc(activeDriver) + "</span>"
    : "<span class=\"ar-badge api\">API 路由</span>";
  const guardBadge = activeRoute === "web"
    ? ((apiCalls === 0 && apiRoutes === 0)
        ? "<span class=\"ar-badge ok\">✓ 零 API 串台</span>"
        : "<span class=\"ar-badge warn\">含 API 调用 " + apiCalls + " 次</span>")
    : "";

  let html = "<div class=\"ar-head\">"
    + "<div class=\"ar-title-wrap\"><span class=\"ar-title\">⇄ 路由与调用统计</span>"
    + routeBadge + guardBadge + "</div>"
    + "<div class=\"ar-tabs\" role=\"tablist\">"
    + "<button type=\"button\" class=\"ar-tab" + (!isWin ? " on" : "") + "\" data-range=\"today\">今日</button>"
    + "<button type=\"button\" class=\"ar-tab" + (isWin ? " on" : "") + "\" data-range=\"window\">近 " + winDays + " 天</button>"
    + "</div></div>";

  html += "<div class=\"ar-kpis\">"
    + "<div class=\"ar-kpi\"><div class=\"k\">路由总访问</div>"
    + "<div class=\"v\">" + routesTotal + "<span class=\"u\"> 次</span></div>"
    + "<div class=\"s\">网页版 <b>" + webRoutes + "</b> · API <b>" + apiRoutes + "</b></div></div>"

    + "<div class=\"ar-kpi\"><div class=\"k\">网页版发消息</div>"
    + "<div class=\"v\">" + webSends + "<span class=\"u\"> 条</span></div>"
    + "<div class=\"s\">新对话 <b>" + webNew + "</b> · 复用会话 <b>" + webReuse + "</b></div></div>"

    + "<div class=\"ar-kpi\"><div class=\"k\">触发登录 / 状态检测</div>"
    + "<div class=\"v\">" + loginTriggers + "<span class=\"u\"> 次登录</span></div>"
    + "<div class=\"s\">检测 <b>" + loginChecks + "</b> 次"
    + (alerts > 0
        ? " · <span class=\"ar-err\">失效 " + loginReq + " / 限流 " + rateLim + "</span>"
        : " · <span class=\"ar-ok\">0 异常拦截</span>")
    + "</div></div>"

    + "<div class=\"ar-kpi\"><div class=\"k\">API 请求计数</div>"
    + "<div class=\"v" + (activeRoute === "web" && apiCalls === 0 ? " ar-ok" : "") + "\">"
    + apiCalls + "<span class=\"u\"> 次</span></div>"
    + "<div class=\"s\">" + (activeRoute === "web" && apiCalls === 0
        ? "<span class=\"ar-ok\">纯网页通道 · 0 Token</span>"
        : "实际 HTTP API 发包数")
    + "</div></div>"
    + "</div>";

  if (!events.length) {
    html += "<div class=\"ar-empty\">" + (isWin ? "近 " + winDays + " 天" : "今天")
      + "暂无路由、发信或登录记录（自动化或手动任务运行后实时累计）</div>";
  } else {
    const showTbl = autoRouteEventsOpen === null ? (events.length <= 3) : autoRouteEventsOpen;
    html += "<details class=\"ar-recent ar-events-det\"" + (showTbl ? " open" : "") + ">"
      + "<summary>事件来源明细（" + events.length + " 项）</summary>"
      + "<div class=\"ar-table-wrap\"><table class=\"ar-table\"><thead><tr>"
      + "<th>事件来源</th><th>网页</th><th>API</th>"
      + "<th>发消息</th><th>检测</th><th>登录</th><th>拦截</th>"
      + "</tr></thead><tbody>";
    events.forEach(function (ev) {
      const grp = AR_GROUP_TAG[ev.group] || AR_GROUP_TAG.other;
      const evAlerts = Number(ev.login_required || 0) + Number(ev.rate_limited || 0);
      const sendCell = ev.web_sends
        ? (ev.web_sends + "<span class=\"ar-dim\">（新" + (ev.web_new_chats || 0)
           + "/复" + (ev.web_reused_chats || 0) + "）</span>")
        : "<span class=\"ar-dim\">0</span>";
      html += "<tr>"
        + "<td><span class=\"ar-gtag " + grp[1] + "\">" + grp[0] + "</span>" + esc(ev.label || ev.event) + "</td>"
        + "<td class=\"num" + (ev.web_routes ? " hi" : "") + "\">" + (ev.web_routes || 0) + "</td>"
        + "<td class=\"num" + (ev.api_routes ? " warn" : " ar-dim") + "\">" + (ev.api_routes || 0) + "</td>"
        + "<td class=\"num\">" + sendCell + "</td>"
        + "<td class=\"num\">" + (ev.login_checks || 0) + "</td>"
        + "<td class=\"num" + (ev.login_triggers ? " hi" : " ar-dim") + "\">" + (ev.login_triggers || 0) + "</td>"
        + "<td class=\"num" + (evAlerts ? " ar-err" : " ar-dim") + "\">"
        + (evAlerts ? ("失效" + (ev.login_required || 0) + "/限" + (ev.rate_limited || 0)) : "0")
        + "</td></tr>";
    });
    html += "</tbody></table></div></details>";
  }

  if (recent.length) {
    html += "<details class=\"ar-recent ar-trace-det\"" + (autoRouteRecentOpen ? " open" : "") + ">"
      + "<summary>今日最近轨迹（" + recent.length + " 条）</summary><div class=\"ar-rec-list\">";
    recent.slice(0, 10).forEach(function (item) {
      html += "<div class=\"ar-rec-row\">"
        + "<span class=\"tm\">" + esc(String(item.at || "").slice(11, 19)) + "</span>"
        + "<span class=\"ev\">" + esc(item.label || item.event || "-") + "</span>"
        + "<span class=\"kd\">" + esc(AR_KIND_TEXT[item.kind] || item.kind || "") + "</span>"
        + "<span class=\"dt\">" + esc(item.detail || "")
        + (item.provider ? (" · " + esc(item.provider)) : "") + "</span>"
        + "</div>";
    });
    html += "</div></details>";
  }

  box.innerHTML = html;
  box.querySelectorAll(".ar-tab").forEach(function (btn) {
    btn.addEventListener("click", function () {
      autoRouteRange = btn.dataset.range === "window" ? "window" : "today";
      renderAutoRouteStats();
    });
  });
  const evDet = box.querySelector(".ar-events-det");
  if (evDet) {
    evDet.addEventListener("toggle", function () {
      autoRouteEventsOpen = evDet.open;
    });
  }
  const det = box.querySelector(".ar-trace-det");
  if (det) {
    det.addEventListener("toggle", function () {
      autoRouteRecentOpen = det.open;
    });
  }
}

function renderAutoTimeline() {
  const box = $("autoTimeline");
  if (!box) return;
  const st = autoData || {};
  const s = st.summary || {};
  const per = s.per_type || {};
  const plan = st.plan || {};
  const win = plan.window || {};
  if (!_autoChanged("timeline", [String(st.now || "").slice(0, 16), win, per, st.schedule || []])) return;
  const nowMin = autoMinutes(st.now);
  let html = "<div class=\"tl-ruler\"><div></div><div class=\"tl-ticks\">";
  for (let h = 0; h <= 24; h += 2) {
    html += "<span style=\"left:" + (h / 24 * 100) + "%\">" + autoPad(h) + ":00</span>";
  }
  html += "</div></div>";
  // 单次任务（axis=single）不画在这里：它们有自己的「单次任务轴」
  const order = Object.keys(per).filter(function (t) {
    return (per[t].axis || "") !== "single";
  }).sort(function (a, b) { return per[a].lane - per[b].lane; });
  order.forEach(function (t) {
    const m = per[t];
    const jobs = (st.schedule || []).filter(function (j) { return j.type === t; });
    const off = (!m.enabled || !m.implemented) ? " off" : "";
    const capText = m.implemented
      ? (m.enabled ? (m.done + "/" + m.cap + " " + m.unit) : "未启用")
      : "待接入（预留）";
    html += "<div class=\"tl-lane\"><div class=\"tl-lane-label" + off + "\">"
      + esc(m.label) + "<span class=\"cap\">" + esc(capText) + "</span></div>";
    html += "<div class=\"tl-track\">";
    (m.windows || [m.window || win]).forEach(function(span) {
      const start = autoHHMMToMin(span.start), end = autoHHMMToMin(span.end);
      html += "<div class=\"tl-window\" style=\"left:" + (start / 1440 * 100)
        + "%;width:" + (Math.max(1, end - start) / 1440 * 100) + "%\"></div>";
    });
    jobs.forEach(function (j) {
      if (!j.planned_at) return;
      const mMin = autoMinutes(j.planned_at);
      if (mMin < 0) return;
      const left = Math.max(0, Math.min(99.4, mMin / 1440 * 100));
      const safeSt = AUTO_STATUS_TEXT[j.status] ? j.status : "planned";
      const title = (AUTO_STATUS_TEXT[j.status] || j.status) + " · " + autoClock(j.planned_at)
        + (j.note ? " · " + j.note : "");
      const pairKey = j.paired_write_key || "";
      html += "<div class=\"tl-block " + safeSt + "\" data-key=\"" + esc(j.key)
        + "\"" + (pairKey ? " data-pair=\"" + esc(pairKey) + "\"" : "")
        + " style=\"left:" + left + "%\" title=\"" + esc(title) + "\"></div>";
    });
    if (nowMin >= 0) {
      html += "<div class=\"tl-now\" style=\"left:" + (nowMin / 1440 * 100) + "%\"></div>";
    }
    html += "</div></div>";
  });
  html += "<div class=\"tl-legend\">";
  ["planned", "running", "done", "failed", "skipped", "needs_human"].forEach(function (k) {
    html += "<span><i style=\"background:" + AUTO_STATUS_COLOR[k] + "\"></i>"
      + AUTO_STATUS_TEXT[k] + "</span>";
  });
  html += "<span style=\"margin-left:auto\">竖线 = 现在 · 淡紫底 = 运行时段</span></div>";
  box.innerHTML = html;
  const blocks = box.querySelectorAll(".tl-block");
  blocks.forEach(function (el) {
    el.addEventListener("click", function () { showAutoJob(el.dataset.key); });
    el.addEventListener("mouseenter", function () {
      const k = el.dataset.key, p = el.dataset.pair;
      blocks.forEach(function (other) {
        const match = (p && other.dataset.key === p) || (k && other.dataset.pair === k);
        if (match) {
          el.classList.add("pair-hi");
          other.classList.add("pair-hi");
        }
      });
    });
    el.addEventListener("mouseleave", function () {
      blocks.forEach(function (other) { other.classList.remove("pair-hi"); });
    });
  });
}

// 单次任务轴：与主时间轴共用刻度 / 泳道行 / 时段底 / 现在线，
// 只是把「长条块」换成「药丸标记」（形状=任务身份，底色=状态）。
function saCapText(j) {
  const parts = [];
  if (j.dry_run) parts.push("演练");
  parts.push(saStatusText(j.status));
  return parts.join(" · ");
}

function renderAutoSingleAxis() {
  const box = $("autoSingleAxis");
  if (!box) return;
  const st = autoData || {};
  const single = st.single || {};
  const axis = single.axis || [];
  if (!_autoChanged("singleAxis", [String(st.now || "").slice(0, 16), axis])) return;
  const nowMin = autoMinutes(st.now);
  const hasFeedback = axis.some(function (j) { return j.type === "feedback_refresh"; });
  const head = '<div class="sa-head"><span class="sa-title">◎ 单次任务轴</span>'
    + '<span class="sa-hint">一天一次 · ' + (hasFeedback
      ? '反馈按固定时间独立刷新，其他任务按 ①→② 顺序执行'
      : '按 ①→② 顺序执行（前面没结束，后面的不动手）') + '</span></div>';
  if (!axis.length) {
    box.innerHTML = head + '<div class="empty-note">今天没有单次任务：在下方「任务与配额」里打开「打卡互动」或「回复评论」</div>';
    return;
  }
  let html = head + '<div class="tl">';
  html += '<div class="tl-ruler"><div></div><div class="tl-ticks">';
  for (let h = 0; h <= 24; h += 2) {
    html += '<span style="left:' + (h / 24 * 100) + '%">' + autoPad(h) + ':00</span>';
  }
  html += '</div></div>';
  axis.forEach(function (j, i) {
    const w = j.window || {};
    const wStart = autoHHMMToMin(w.start), wEnd = autoHHMMToMin(w.end);
    const hasWin = wStart >= 0 && wEnd > wStart;
    const mMin = autoMinutes(j.planned_at);
    const left = mMin >= 0 ? Math.max(1.5, Math.min(98.5, mMin / 1440 * 100)) : 50;
    const when = mMin >= 0 ? autoClock(j.planned_at) : "未排班";
    const stage = j.type === "feedback_refresh"
      ? "↻"
      : (j.type === "prepare_relay" ? "⚡" : (SA_STAGE_CHAR[j.stage] || (i + 1)));
    const title = j.label + " · " + saStatusText(j.status) + " · " + when
      + (j.note ? " · " + j.note : "");
    html += '<div class="tl-lane"><div class="tl-lane-label">' + esc(j.label)
      + '<span class="cap">' + esc(saCapText(j)) + '</span></div>'
      + '<div class="tl-track">';
    if (hasWin) {
      html += '<div class="tl-window" style="left:' + (wStart / 1440 * 100)
        + '%;width:' + ((wEnd - wStart) / 1440 * 100) + '%"></div>';
    }
    html += '<div class="sa-pill ' + esc(j.status) + '" style="left:' + left
      + '%;--c:' + saColorOf(j.status) + '" data-key="' + esc(j.key || "")
      + '" title="' + esc(title) + '">'
      + '<i class="sa-shape sa-shape-' + saShapeOf(j.type) + '"></i>'
      + '<span class="sa-stage">' + stage + '</span>'
      + '<span class="sa-time">' + when + '</span></div>';
    if (nowMin >= 0) {
      html += '<div class="tl-now" style="left:' + (nowMin / 1440 * 100) + '%"></div>';
    }
    html += '</div></div>';
  });
  html += '<div class="tl-legend">';
  SA_ROLE.forEach(function (r) {
    html += '<span><i class="sa-shape sa-shape-' + r[0] + '" style="--c:#34d399"></i>'
      + r[1] + '</span>';
  });
  html += '<span style="margin-left:auto">底色 = 状态（同主时间轴）· 竖线 = 现在 · 淡紫底 = 该任务允许执行的时段</span>';
  html += '</div></div>';
  box.innerHTML = html;
  box.querySelectorAll(".sa-pill").forEach(function (el) {
    el.addEventListener("click", function () { showAutoJob(el.dataset.key); });
  });
}

function saDropLabel(k) {
  const m = { hostile: "戾气", spam: "引流", replied: "已回过",
              "no-content": "无内容", "no-answer-url": "无回答链接" };
  return m[k] || k;
}

function renderAutoSingleCards() {
  const box = $("autoSingleCards");
  if (!box) return;
  const st = autoData || {};
  const single = st.single || {};
  if (box.innerHTML && !_autoChanged("singleCards", single)) return;
  _autoSigs.singleCards = JSON.stringify(single);
  const ck = single.checkin || {};
  const rp = single.replies || {};
  const axis = single.axis || [];
  const today = rp.today || [];
  if (!axis.length && !today.length && !ck.line) { box.innerHTML = ""; return; }
  let html = "";

  // ── 打卡互动卡 ──
  const ckJob = axis.filter(function (j) { return j.type === "checkin"; })[0] || {};
  const tasks = ck.tasks || {};
  const localDone = ck.done || {};
  const noteAt = {};
  (ck.notes || []).forEach(function (n) {
    if (n && n.kind) noteAt[n.kind] = String(n.at || "").slice(11, 16);
  });
  const pending = ck.pending || [];
  html += '<div class="sa-card"><div class="sa-card-head"><b>打卡互动</b>'
    + '<span class="sa-chip ' + (pending.length ? "warn" : "ok") + '">'
    + (pending.length ? "还差 " + pending.length + " 项" : "今日已达标") + '</span>'
    + (ckJob.planned_at ? '<span class="sa-sub">检查/补做 · ' + autoClock(ckJob.planned_at) + '</span>' : '')
    + '</div><div class="sa-card-body">';
  if (ck.campaign) {
    html += '<div class="sa-line">' + esc(ck.campaign)
      + (ck.checked_at ? ' · 读取于 ' + esc(String(ck.checked_at).slice(11, 16)) : '') + '</div>';
  }
  html += '<div class="sa-line sa-strong">' + esc(ck.line || "（还没读过打卡页，晚上那一班会读）") + '</div>';
  [["follow", "关注 1 位知友"], ["vote", "送出 1 个赞同"],
   ["comment", "发布 1 条评论"]].forEach(function (r) {
    const t = tasks[r[0]];
    if (!t) return;
    const effectiveDone = Boolean(t.done || localDone[r[0]]);
    let how = t.action || "待完成";
    if (localDone[r[0]]) {
      how = "自动化" + (noteAt[r[0]] ? " " + noteAt[r[0]] : "");
      if (!t.done || t.stale_page) how += "（平台待同步）";
    } else if (t.done) how = "已完成";
    html += '<div class="sa-item"><span class="' + (effectiveDone ? "ok" : "no") + '">'
      + (effectiveDone ? "√" : "×") + '</span><span class="sa-item-name">' + esc(r[1])
      + '</span><span class="sa-item-how">' + esc(how) + '</span></div>';
  });
  const tried = ck.tried || [];
  if (tried.length) {
    html += '<div class="sa-line sa-dim">试过但跳过：' + tried.map(function (x) {
      return esc((x.author || "?") + "（" + (x.reason || "") + "）");
    }).join("、") + '</div>';
  }
  html += '</div></div>';

  // ── 回复评论卡 ──
  const rpJob = axis.filter(function (j) { return j.type === "reply_comment"; })[0] || {};
  const run = rp.last_run || {};
  const dry = rpJob.dry_run;
  html += '<div class="sa-card"><div class="sa-card-head"><b>回复评论</b>'
    + '<span class="sa-chip ' + (dry ? "dry" : "auto") + '">'
    + (dry ? "演练（不发送）" : "自动发送") + '</span>'
    + (rpJob.planned_at ? '<span class="sa-sub">今天 ' + autoClock(rpJob.planned_at) + '</span>' : '')
    + '</div><div class="sa-card-body">';
  if (run.collected != null) {
    const d = run.dropped || {};
    const dropText = Object.keys(d).map(function (k) { return saDropLabel(k) + " " + d[k]; }).join(" · ");
    html += '<div class="sa-line">抓取 <b>' + run.collected + '</b> 条 → 候选 <b>'
      + (run.candidates || 0) + '</b> 条' + (dropText ? '（过滤：' + esc(dropText) + '）' : '') + '</div>';
  } else {
    html += '<div class="sa-line sa-dim">今天还没跑过（每天一班，到点自动执行）</div>';
  }
  today.slice(0, 3).forEach(function (r) {
    const state = r.failed ? "生成不合格" : (r.sent ? "已发送" : (r.dry_run ? "演练" : "未发送"));
    html += '<div class="sa-reply"><div class="sa-cmt">' + esc(String(r.comment || "").slice(0, 60)) + '</div>'
      + '<div class="sa-ans">→ ' + esc(String(r.reply || "").slice(0, 90)) + '</div>'
      + '<div class="sa-meta">' + esc(r.author || "") + " · " + state
      + (r.at ? " · " + esc(String(r.at).slice(11, 16)) : "") + '</div></div>';
  });
  if (today.length > 3) {
    html += '<div class="sa-line sa-dim">另有 ' + (today.length - 3) + ' 条（见下方台账）</div>';
  }
  html += '</div></div>';
  box.innerHTML = html;
}
function showAutoJob(key) {
  const box = $("autoDetail");
  if (!box) return;
  const st = autoData || {};
  const job = (st.schedule || []).filter(function (j) { return j.key === key; })[0];
  if (!job) { box.hidden = true; return; }
  const per = ((st.summary || {}).per_type || {})[job.type] || {};
  const rows = (st.ledger || []).filter(function (r) { return r.key === key; });
  const last = rows.length ? rows[rows.length - 1] : null;
  let html = "<span class=\"k\">任务</span>" + esc(per.label || job.type)
    + "　<span class=\"k\">计划</span>" + esc(autoClock(job.planned_at))
    + "　<span class=\"k\">状态</span>" + esc(AUTO_STATUS_TEXT[job.status] || job.status);
  if (last) {
    html += "　<span class=\"k\">开始</span>" + esc(autoClock(last.started_at))
      + "　<span class=\"k\">结束</span>" + esc(autoClock(last.finished_at))
      + "　<span class=\"k\">产出</span>" + (last.units || 0);
  }
  if (job.note) {
    const label = job.status === "failed" ? "失败原因" : "说明";
    html += "<br><span class=\"k\">" + label + "</span>" + esc(job.note);
  }
  if (last && (last.artifacts || []).length) {
    html += "<br><span class=\"k\">产物</span>" + esc(last.artifacts.join("、"));
  }
  box.innerHTML = html;
  box.hidden = false;
}

function renderAutoHistory() {
  const box = $("autoHistoryList");
  if (!box) return;
  const st = autoData || {};
  const allRows = (st.ledger || []).filter(function (r) { return r.status !== "running"; });
  if (!_autoChanged("history", [autoHistFilter, allRows])) return;
  const rows = allRows.filter(function (r) {
    if (autoHistFilter === "done") return r.status === "done";
    if (autoHistFilter === "issue") return r.status !== "done";
    return true;
  });
  if (!rows.length) {
    const tip = !allRows.length
      ? "今天还没有执行记录"
      : (autoHistFilter === "issue" ? "今天没有异常或跳过的执行记录" : "当前筛选下暂无执行记录");
    box.innerHTML = "<div class=\"empty-note\">" + tip + "</div>";
    return;
  }
  const per = ((st.summary || {}).per_type || {});
  let html = "";
  rows.slice().reverse().forEach(function (r) {
    const m = per[r.type] || {};
    const message = r.message || "";
    html += "<div class=\"auto-hist-row\"><span class=\"tm\">"
      + esc(autoClock(r.finished_at || r.started_at)) + "</span>"
      + "<span class=\"st " + r.status + "\">" + esc(AUTO_STATUS_TEXT[r.status] || r.status) + "</span>"
      + "<span>" + esc(m.label || r.type) + "</span>"
      + "<span class=\"ms\">" + esc(r.status === "failed" ? message : message.slice(0, 90)) + "</span>"
      + (r.units ? ("<span>" + r.units + " " + esc(m.unit || "") + "</span>") : "")
      + "</div>";
  });
  box.innerHTML = html;
}

function renderAutoNotices() {
  const box = $("autoNoticeList");
  if (!box) return;
  const list = (autoData || {}).notices || [];
  if (!_autoChanged("notices", list)) return;
  if (!list.length) {
    box.innerHTML = "<div class=\"empty-note\">暂无通知</div>";
    return;
  }
  let html = "";
  list.slice().reverse().forEach(function (n) {
    html += "<div class=\"auto-notice " + esc(n.level || "") + "\"><span class=\"t\">"
      + esc(String(n.at || "").slice(11, 16)) + "</span>" + esc(n.text || "") + "</div>";
  });
  box.innerHTML = html;
}

const laneTypes = ["full_chain", "publish_drafts"];

function timeRow(span) {
  return `<div class="slotRow"><input aria-label="开始时间" type="time" data-role="start" value="${esc(span.start)}" required>
    <span>至</span><input aria-label="结束时间" type="time" data-role="end" value="${esc(span.end)}" required>
    <button type="button" data-slot="remove" aria-label="移除时段">×</button></div>`;
}

function formatWindows(spans) {
  return (spans || []).map(w => w.start + "–" + w.end).join("　");
}

function refreshLane(el) {
  const get = key => el.querySelector("[data-role=" + key + "]");
  const range = get("numberMode").value === "range";
  const mode = get("timeMode").value;
  el.querySelector(".rangeLow").hidden = !range;
  get("low").disabled = !range;
  el.querySelector(".laneSlots").hidden = mode !== "custom";
  const summary = el.querySelector(".slotSummary");
  summary.hidden = mode === "custom";
  summary.textContent = formatWindows((autoData.time_presets || {})[mode]);
  el.querySelectorAll("[data-slot=remove]").forEach(b => b.disabled = el.querySelectorAll(".slotRow").length === 1);
}

function renderLanes(plan, per) {
  const box = $("autoLanes");
  if (!box) return;
  const legacy = plan.schedule_mode !== "independent";
  $("autoUpgrade").hidden = !legacy;
  $("autoStockLimit").value = plan.stock_limit || 10;
  $("autoSaveState").textContent = legacy ? "待应用" : "改动自动保存";
  box.innerHTML = laneTypes.map((t, index) => {
    const cfg = plan.tasks?.[t] || {};
    const m = per[t] || {};
    const cap = cfg.daily_cap ?? 3, low = cfg.daily_min ?? cap;
    const mode = cfg.time_mode || (plan.schedule_mode === "offpeak_peak" ? (index ? "peak" : "offpeak") : "custom");
    const spans = cfg.windows?.length ? cfg.windows : [cfg.window || plan.window || {start:"08:00",end:"23:30"}];
    const title = index ? "发布时间" : "创作时间";
    const desc = index ? "最早保存的合格稿先公开。没有稿件就等下一班。" : "选题并写入知乎草稿箱，暂不公开。";
    const badge = legacy ? "预览" : cfg.enabled ? "今日 " + (autoData.today_caps?.[t] ?? m.cap ?? cap) + " 篇" : "已关闭";
    const options = {offpeak:"API 低峰时段",peak:"午间与晚间",random:"全天随机",custom:"自定义时段"};
    const note = !legacy && cfg.enabled && cap > m.max_per_day ? `<p class="auto-task-note warn">当前时段和间隔最多容纳 ${m.max_per_day} 篇。</p>` : "";
    return `<section class="drawer-section writeLane" data-type="${t}">
      <div class="laneTitle"><label><input type="checkbox" data-role="enabled" ${cfg.enabled ? "checked" : ""}>${title}</label><span>${badge}</span></div>
      <p class="laneDesc">${desc}</p>
      <div class="laneField"><span>每天</span><select data-role="numberMode" aria-label="${title}数量模式">
        <option value="fixed">固定</option><option value="range" ${low !== cap ? "selected" : ""}>随机</option>
      </select><span class="rangeLow"><input aria-label="${title}最少篇数" type="number" min="0" max="99" required data-role="low" value="${low}"> 至 </span>
      <input type="number" min="0" max="99" required data-role="cap" aria-label="${title}每日篇数上限" value="${cap}"> 篇</div>
      <div class="laneField"><span>时段</span><select aria-label="${title}选择" data-role="timeMode">${Object.keys(options).map(v =>
        `<option value="${v}" ${mode === v ? "selected" : ""}>${options[v]}</option>`).join("")}</select>
      <label>间隔 <input type="number" min="5" max="720" required data-role="gap" value="${cfg.min_gap_minutes || 60}"> 分钟</label></div>
      <p class="slotSummary"></p>
      <div class="laneSlots"><div class="slotList">${spans.map(timeRow).join("")}</div>
        <button type="button" data-slot="add">＋ 添加时段</button></div>${note}
    </section>`;
  }).join("");
  box.querySelectorAll(".writeLane").forEach(refreshLane);
}

function collectLanes(plan) {
  const lanes = $("autoLanes");
  if (!lanes) return;
  plan.schedule_mode = "independent";
  plan.pair_write_publish = false;
  plan.stock_limit = Number($("autoStockLimit").value);
  if (!Number.isInteger(plan.stock_limit) || plan.stock_limit < 1 || plan.stock_limit > 999) throw Error("请填写有效的库存上限");
  lanes.querySelectorAll(".writeLane").forEach(el => {
    const t = el.dataset.type;
    const cfg = plan.tasks[t] || {};
    const get = key => el.querySelector("[data-role=" + key + "]");
    cfg.enabled = get("enabled").checked;
    cfg.time_mode = get("timeMode").value;
    if (Array.from(el.querySelectorAll('input[type="number"]')).some(input => !input.checkValidity())) throw Error("请检查每日篇数和间隔");
    cfg.daily_cap = Number(get("cap").value);
    cfg.daily_min = get("numberMode").value === "range" ? Number(get("low").value) : cfg.daily_cap;
    if (cfg.daily_min > cfg.daily_cap) throw Error("最少篇数不能大于最多篇数");
    cfg.min_gap_minutes = Number(get("gap").value);
    if (cfg.time_mode === "custom") {
      cfg.windows = Array.from(el.querySelectorAll(".slotRow"), row => ({
        start: row.querySelector("[data-role=start]").value, end: row.querySelector("[data-role=end]").value
      }));
      if (!cfg.windows.length || cfg.windows.some(w => !w.start || !w.end)) throw Error("请填写完整时段");
    }
    plan.tasks[t] = cfg;
  });
}

function initLanes() {
  const box = $("autoLanes");
  if (!box) return;
  $("autoUpgradeApply").addEventListener("click", () => {
    autoDirty = true;
    saveAutoPlan();
  });
  box.addEventListener("click", event => {
    const button = event.target.closest("[data-slot]");
    if (!button) return;
    const el = button.closest(".writeLane");
    if (button.dataset.slot === "add") {
      el.querySelector(".slotList").insertAdjacentHTML("beforeend", timeRow({start:"18:00",end:"23:00"}));
    } else if (el.querySelectorAll(".slotRow").length > 1) {
      button.closest(".slotRow").remove();
    }
    refreshLane(el);
    queueAutoSave();
  });
  box.addEventListener("input", queueAutoSave);
  box.addEventListener("change", event => {
    const el = event.target.closest(".writeLane");
    const role = event.target.dataset.role;
    if (role === "numberMode" && event.target.value === "range") {
      const low = el.querySelector("[data-role=low]");
      const high = el.querySelector("[data-role=cap]");
      if (+low.value >= +high.value) low.value = Math.max(0, +high.value - 1);
    }
    refreshLane(el);
    queueAutoSave();
  });
  box.addEventListener("focusout", () => setTimeout(flushAutoRender, 700));
}

function renderAutoTaskConfig() {
  const box = $("autoTaskConfig");
  if (!box) return;
  if (autoFormBusy()) {          // 用户正在改配置：不重建表单（见文件头说明）
    autoPendingRender = true;
    return;
  }
  const st = autoData || {};
  const plan = st.plan || {};
  const per = ((st.summary || {}).per_type || {});
  if (box.childElementCount > 0 && !_autoChanged("config", [plan, per])) return;
  _autoSigs.config = JSON.stringify([plan, per]);
  renderLanes(plan, per);
  const order = Object.keys(per).filter(t => !laneTypes.includes(t)).sort(function (a, b) { return per[a].lane - per[b].lane; });
  let html = "";
  order.forEach(function (t) {
    const m = per[t];
    const cfg = ((plan.tasks || {})[t]) || {};
    html += "<div class=\"auto-task\" data-type=\"" + esc(t) + "\">"
      + "<div class=\"auto-task-head\"><label class=\"auto-check\">"
      + "<input type=\"checkbox\" data-role=\"enabled\"" + (cfg.enabled ? " checked" : "")
      + (m.implemented ? "" : " disabled") + "> " + esc(m.label) + "</label>"
      + "<span class=\"tag" + (m.implemented ? "" : " todo") + "\">"
      + (m.implemented ? "可用" : "待接入") + "</span></div>"
      + "<div class=\"auto-task-desc\">" + esc(m.desc || "") + "</div>";
    // 控制项按任务性质显示（用户口径 2026-10-01）：
    //   打卡（cap_fixed）：本身只有一次 → 不设次数、不设间隔，只显示一句说明
    //   回复评论（once_a_day）：一天一班一次回完 → 只设条数，不设间隔
    const fixedDaily = m.job_mode === "fixed_daily";
    const showCap = !m.cap_fixed && !fixedDaily;
    const showGap = !!m.show_interval;
    if (fixedDaily) {
      html += "<div class=\"auto-task-ctl\">每天 <b>一次</b>，固定时间 "
        + "<input type=\"time\" data-role=\"at\" value=\""
        + esc(cfg.at || m.at || "23:00") + "\">"
        + "　<span class=\"auto-hint\">到点串行刷新；写作时段外也可采集</span></div>";
    } else if (!showCap) {
      html += "<div class=\"auto-task-ctl\">每天 <b>1</b> 次"
        + "　<span class=\"auto-hint\">（本身只有一次，无需设置次数与间隔）</span></div>";
    } else {
      const maxCap = t === "prepare_relay" ? 3 : 99;
      html += "<div class=\"auto-task-ctl\">每日 <input type=\"number\" data-role=\"cap\" min=\"0\" max=\"" + maxCap + "\" value=\""
        + (cfg.daily_cap || 0) + "\"> " + esc(m.unit);
      if (showGap) {
        html += "　最小间隔 <input type=\"number\" data-role=\"gap\" min=\"5\" max=\"720\" step=\"5\" value=\""
          + (cfg.min_gap_minutes || m.min_gap_minutes || 60) + "\"> 分钟";
      } else {
        html += "　<span class=\"auto-hint\">（一天一班，一次做完，无需设置间隔）</span>";
      }
      html += "</div>";
    }
    // 上限提示：N 个作业只有 N-1 个间隔 → 时段内最多 floor(时段/间隔)+1 个
    const cap = cfg.daily_cap || 0;
    const maxN = m.max_per_day || 0;
    const over = maxN > 0 && cap > maxN;
    var note;
    if (fixedDaily) {
      note = "每天 " + esc(cfg.at || m.at || "23:00")
        + " 到点串行刷新（程序未运行不会回填过去观测）";
    } else if (!showCap) {
      note = "每天只跑一次（时段 " + (m.window_minutes || 0) + " 分钟内择时）";
    } else if (!showGap) {
      note = "时段 " + (m.window_minutes || 0) + " 分钟内跑一班，一次最多 <b>"
        + maxN + " " + esc(m.unit) + "</b>"
        + (over ? "　⚠ 你设了 " + cap + " " + esc(m.unit) + "，多出的 "
                  + (cap - maxN) + " " + esc(m.unit) + " 排不下" : "");
    } else {
      note = "时段 " + (m.window_minutes || 0) + " 分钟 ÷ 间隔 " + (m.min_gap_minutes || 60)
        + " 分钟 + 1 → 最多 <b>" + maxN + " " + esc(m.unit) + "</b>/天"
        + (over ? "　⚠ 你设了 " + cap + " " + esc(m.unit) + "，多出的 " + (cap - maxN) + " "
                  + esc(m.unit) + " 排不下（按上限排班，时间轴上会标原因）" : "");
    }
    html += "<div class=\"auto-task-note" + (over && showCap && showGap ? " warn" : "") + "\">"
      + note + "</div>";
    if (t === "reply_comment") {
      // 演练/自动开关：默认演练（只生成不发送），语气确认后再切自动
      const dry = ((cfg.params || {}).dry_run !== false);
      html += "<div class=\"auto-task-ctl\">模式 <select data-role=\"dryrun\">"
        + "<option value=\"1\"" + (dry ? " selected" : "") + ">演练（只生成不发送）</option>"
        + "<option value=\"0\"" + (!dry ? " selected" : "") + ">自动发送</option></select>"
        + "　一天一班，一次把该回的都回完</div>";
    }
    html += "</div>";
  });
  box.innerHTML = html;
  const w = plan.window || {};
  if ($("autoWinStart")) $("autoWinStart").value = w.start || "08:00";
  if ($("autoWinEnd")) $("autoWinEnd").value = w.end || "23:30";
  if ($("autoMinGap")) $("autoMinGap").value = plan.min_gap_minutes || 60;
  if ($("autoGapRatio")) $("autoGapRatio").value = (plan.gap_jitter_ratio != null ? plan.gap_jitter_ratio : 0.6);
  if ($("autoJitter")) $("autoJitter").value = (plan.jitter_minutes != null ? plan.jitter_minutes : 8);
  if ($("autoCatchUp")) $("autoCatchUp").value = plan.catch_up || "same_day";
  if ($("autoPauseBusy")) $("autoPauseBusy").checked = plan.pause_when_user_busy !== false;
  box.querySelectorAll("input,select").forEach(function (el) {
    // input = 边打边存（500ms 防抖）；change = 失焦/回车兜底
    el.addEventListener("input", queueAutoSave);
    el.addEventListener("change", queueAutoSave);
  });
  box.addEventListener("focusout", function () {
    // 等防抖保存落地（500ms）再放行重建，避免用旧值回写
    setTimeout(flushAutoRender, 700);
  });
}

function collectAutoPlan() {
  const st = autoData || {};
  const plan = JSON.parse(JSON.stringify(st.plan || {}));
  plan.window = {
    start: ($("autoWinStart") || {}).value || "08:00",
    end: ($("autoWinEnd") || {}).value || "23:30",
  };
  plan.min_gap_minutes = parseInt(($("autoMinGap") || {}).value, 10) || 60;
  plan.gap_jitter_ratio = parseFloat(($("autoGapRatio") || {}).value);
  plan.jitter_minutes = parseInt(($("autoJitter") || {}).value, 10) || 0;
  plan.catch_up = ($("autoCatchUp") || {}).value || "same_day";
  plan.pause_when_user_busy = !!($("autoPauseBusy") || {}).checked;
  plan.tasks = plan.tasks || {};
  collectLanes(plan);
  document.querySelectorAll("#autoTaskConfig .auto-task").forEach(function (el) {
    const t = el.dataset.type;
    const cfg = plan.tasks[t] || {};
    const en = el.querySelector("[data-role=enabled]");
    const cap = el.querySelector("[data-role=cap]");
    const gap = el.querySelector("[data-role=gap]");
    const at = el.querySelector("[data-role=at]");
    const dryrun = el.querySelector("[data-role=dryrun]");
    if (en) cfg.enabled = en.checked;
    // 空/非法一律**保留原值**：边打边存时用户可能正处在「清空重打」的中间态，
    // 用 `|| 0` 会把配额瞬间写成 0（任务直接不排班），也是「改几遍都变回去」的帮凶
    if (cap) {
      const v = parseInt(cap.value, 10);
      cfg.daily_cap = isNaN(v) ? (parseInt(cfg.daily_cap, 10) || 0) : v;
    }
    if (gap) {
      const v = parseInt(gap.value, 10);
      cfg.min_gap_minutes = isNaN(v) ? (parseInt(cfg.min_gap_minutes, 10) || 60) : v;
    }
    if (at) {
      // 空编辑期间保留原值；只接受合法的 HTML time 值，避免一次清空
      // 把用户已保存的固定采集时间覆盖掉。
      if (/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(at.value || "")) {
        cfg.at = at.value;
      }
    }
    if (dryrun) { cfg.params = cfg.params || {}; cfg.params.dry_run = dryrun.value === "1"; }
    plan.tasks[t] = cfg;
  });
  return plan;
}

function queueAutoSave() {
  autoDirty = true;              // 未保存期间禁止重建表单
  if (autoSaveTimer) clearTimeout(autoSaveTimer);
  if ($("autoUpgrade") && !$("autoUpgrade").hidden) return;
  autoSaveTimer = setTimeout(saveAutoPlan, 500);
}

let autoSaving = false;
async function saveAutoPlan() {
  if (autoSaving) { queueAutoSave(); return; }
  let plan;
  const state = $("autoSaveState");
  try { plan = collectAutoPlan(); }
  catch (e) { if (state) state.textContent = e.message; return; }
  autoSaving = true;
  if (state) state.textContent = "保存中…";
  const savedTimer = autoSaveTimer;
  try {
    const r = await fetch("/api/automation/plan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan }),
    });
    const d = await r.json();
    if (!r.ok || !d?.status) throw Error("未能保存排班");
    if (savedTimer === autoSaveTimer) {
      autoData = d.status;
      if ($("autoUpgrade")) $("autoUpgrade").hidden = true;
      if (state) state.textContent = "已保存";
      autoDirty = false;           // 服务端已确认 → 解除保护
      autoSaveRetry = 0;
      delete _autoSigs.config;     // 服务端可能归一化/回滚非法输入，强制允许回显确认值
      autoPendingRender = true;
      renderAutoState(); renderAutoProgress(); renderAutoRouteStats(); renderAutoTimeline();
      renderAutoSingleAxis(); renderAutoSingleCards();
      setTimeout(flushAutoRender, 0);
    }
  } catch (e) {
    if (state) state.textContent = "保存失败，请检查连接";
    // 保存失败：保留 dirty（不把用户刚输入的值冲掉），有界重试
    if (autoSaveRetry < 3) {
      autoSaveRetry += 1;
      setTimeout(function () { if (autoDirty) queueAutoSave(); }, 2000);
    }
  } finally {
    autoSaving = false;
  }
}

async function autoPost(path, body) {
  try {
    const r = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const d = await r.json();
    if (d && d.status) autoData = d.status;
    renderAutoState(); renderAutoProgress(); renderAutoRouteStats(); renderAutoTimeline();
    renderAutoSingleAxis(); renderAutoSingleCards(); renderAutoTaskConfig();
  } catch (e) { /* 忽略 */ }
}

function initAutomationPanel() {
  if (!$("autoStartBtn")) return;
  $("autoStartBtn").addEventListener("click", function () { autoPost("/api/automation/start"); });
  $("autoStopBtn").addEventListener("click", function () { autoPost("/api/automation/stop"); });
  $("autoPauseBtn").addEventListener("click", function () {
    const paused = (autoData || {}).paused;
    autoPost(paused ? "/api/automation/resume" : "/api/automation/pause");
  });
  $("autoRunNowBtn").addEventListener("click", function () { autoPost("/api/automation/run-now", {}); });
  // 演练：走完「找草稿 → 开编辑页 → 确认发布按钮」，不点发布（不可逆动作先验证）
  $("autoDryRunBtn").addEventListener("click", function () {
    autoPost("/api/automation/run-now", { type: "publish_drafts", dry_run: true });
  });
  $("autoRefreshBtn").addEventListener("click", function () {
    Object.keys(_autoSigs).forEach(function (k) { delete _autoSigs[k]; });
    loadAutomation(true);
  });
  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && autoTimer) loadAutomation(true);
    });
  }
  const hf = $("autoHistFilters");
  if (hf) {
    hf.querySelectorAll(".chip-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        autoHistFilter = btn.dataset.hfilter || "all";
        hf.querySelectorAll(".chip-btn").forEach(function (b) {
          b.classList.toggle("sel", b === btn);
        });
        renderAutoHistory();
      });
    });
  }
  initLanes();
  AUTO_PLAN_INPUT_IDS.forEach(function (id) {
    const el = $(id);
    if (!el) return;
    el.addEventListener("input", queueAutoSave);
    el.addEventListener("change", queueAutoSave);
    el.addEventListener("blur", function () { setTimeout(flushAutoRender, 700); });
  });
}

/* ---- 接入左侧模式切换：注册「自动化」模式 + 进出时启停轮询 ---- */
(function registerAutomationMode() {
  if (typeof LEFT_MODES !== "undefined" && !LEFT_MODES.some(function (m) { return m.id === "automation"; })) {
    LEFT_MODES.push({
      id: "automation",
      name: "自动化",
      desc: "创作和发布时间分开设置，按库存自动执行",
    });
  }
  const baseApply = applyLeftMode;
  applyLeftMode = function (id) {
    baseApply(id);
    if (typeof document !== "undefined" && document.body && document.body.classList) {
      document.body.classList.toggle("auto-mode", id === "automation");
    }
    if (id === "automation") startAutoPoll(); else stopAutoPoll();
  };
  initAutomationPanel();
  if (typeof renderLeftMode === "function") {
    renderLeftMode();
  }
})();
