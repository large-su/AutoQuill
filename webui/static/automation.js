// 自动化面板只渲染调度器状态。排班草稿在服务端确认前保留在表单里。
let autoData = null;
let autoTimer = null;
let autoSaveTimer = null;
let autoEditRevision = 0;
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

// 轮询期间保留焦点与未提交的编辑，失焦且保存成功后再重建表单。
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

function renderAutomation(status) {
  autoData = status;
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
}

async function loadAutomation(force) {
  if (autoPollInFlight || (!force && document.hidden)) return;
  autoPollInFlight = true;
  const previous = autoData;
  let status;
  try {
    status = await getJson("/api/automation");
  } catch (_) { return; }
  finally { autoPollInFlight = false; }
  // 等待 GET 时，保存或启停可能已返回更新的快照。
  if (previous !== autoData) return;
  if (window.currentLeftMode === "automation") {
    renderAutomation(status);
    window.AutoQuillEvolution?.loadArchive();
  } else {
    window.AutoQuillShell?.updateGlobalAutoSummary(status);
  }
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
    const coordination = [];
    if (Number.isFinite(m.available)) coordination.push("可发库存 " + m.available + " 篇");
    if (Number.isFinite(m.scheduled)) coordination.push("已安排 " + m.scheduled + " 篇");
    if (m.waiting > 0) coordination.push("等待 " + m.waiting + " 篇");
    const desc = fixedDaily
      ? ("每天 " + esc(m.at || "23:00") + " 到点串行刷新 · "+ jstatus)
      : single
      ? ("窗口 " + esc((m.window || {}).start || "-") + "–" + esc((m.window || {}).end || "-")
         + " · " + jstatus + " " + when)
      : ("窗口 " + esc(formatWindows(m.windows || [m.window || {}]))
         + " · 间隔 ≥ " + m.min_gap_minutes + " 分钟"
         + (coordination.length ? "<br>" + esc(coordination.join(" · ")) : ""));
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

function timelineRuler() {
  let html = '<div class="tl-ruler"><div></div><div class="tl-ticks">';
  for (let h = 0; h <= 24; h += 2) {
    html += '<span style="left:' + (h / 24 * 100) + '%">' + autoPad(h) + ':00</span>';
  }
  return html + '</div></div>';
}

function timelineLane(label, cap, windows, marks, nowMin, off = "") {
  let html = '<div class="tl-lane"><div class="tl-lane-label' + off + '">' + esc(label)
    + '<span class="cap">' + esc(cap) + '</span></div><div class="tl-track">';
  for (const span of windows) {
    const start = autoHHMMToMin(span.start), end = autoHHMMToMin(span.end);
    html += '<div class="tl-window" style="left:' + (start / 1440 * 100)
      + '%;width:' + (Math.max(1, end - start) / 1440 * 100) + '%"></div>';
  }
  html += marks;
  if (nowMin >= 0) html += '<div class="tl-now" style="left:' + (nowMin / 1440 * 100) + '%"></div>';
  return html + '</div></div>';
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
  let html = timelineRuler();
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
    let marks = "";
    jobs.forEach(function (j) {
      if (!j.planned_at) return;
      const mMin = autoMinutes(j.planned_at);
      if (mMin < 0) return;
      const left = Math.max(0, Math.min(99.4, mMin / 1440 * 100));
      const safeSt = AUTO_STATUS_TEXT[j.status] ? j.status : "planned";
      const title = (AUTO_STATUS_TEXT[j.status] || j.status) + " · " + autoClock(j.planned_at)
        + (j.note ? " · " + j.note : "");
      const pairKey = j.paired_write_key || "";
      marks += "<div class=\"tl-block " + safeSt + "\" data-key=\"" + esc(j.key)
        + "\"" + (pairKey ? " data-pair=\"" + esc(pairKey) + "\"" : "")
        + " style=\"left:" + left + "%\" title=\"" + esc(title) + "\"></div>";
    });
    html += timelineLane(m.label, capText, m.windows || [m.window || win], marks, nowMin, off);
  });
  html += "<div class=\"tl-legend\">";
  ["planned", "running", "done", "failed", "skipped", "needs_human"].forEach(function (k) {
    html += "<span><i style=\"background:" + AUTO_STATUS_COLOR[k] + "\"></i>"
      + AUTO_STATUS_TEXT[k] + "</span>";
  });
  html += "<span style=\"margin-left:auto\">竖线 = 现在 · 淡紫底 = 运行时段</span></div>";
  box.innerHTML = html;
}

// 旧配对计划的关联高亮。事件只在稳定容器上注册一次。
function highlightPair(event) {
  const block = event.target.closest(".tl-block");
  if (!block) return;
  const { key, pair } = block.dataset;
  const active = event.type === "mouseover";
  for (const other of event.currentTarget.querySelectorAll(".tl-block")) {
    if ((pair && other.dataset.key === pair) || (key && other.dataset.pair === key)) {
      block.classList.toggle("pair-hi", active);
      other.classList.toggle("pair-hi", active);
    }
  }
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
  let html = head + '<div class="tl">' + timelineRuler();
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
    const cap = (j.dry_run ? "演练 · " : "") + saStatusText(j.status);
    const mark = '<div class="sa-pill ' + esc(j.status) + '" style="left:' + left
      + '%;--c:' + saColorOf(j.status) + '" data-key="' + esc(j.key || "")
      + '" title="' + esc(title) + '">'
      + '<i class="sa-shape sa-shape-' + saShapeOf(j.type) + '"></i>'
      + '<span class="sa-stage">' + stage + '</span>'
      + '<span class="sa-time">' + when + '</span></div>';
    html += timelineLane(j.label, cap, hasWin ? [w] : [], mark, nowMin);
  });
  html += '<div class="tl-legend">';
  SA_ROLE.forEach(function (r) {
    html += '<span><i class="sa-shape sa-shape-' + r[0] + '" style="--c:#34d399"></i>'
      + r[1] + '</span>';
  });
  html += '<span style="margin-left:auto">底色 = 状态（同主时间轴）· 竖线 = 现在 · 淡紫底 = 该任务允许执行的时段</span>';
  html += '</div></div>';
  box.innerHTML = html;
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
  if (!_autoChanged("singleCards", single)) return;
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
  const last = el.querySelectorAll(".slotRow").length === 1;
  el.querySelectorAll("[data-slot=remove]").forEach(button => { button.disabled = last; });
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
    const desc = index ? "最早保存的合格稿先公开。缺稿时保留发布名额，等创作完成后再发。" : "选题并写入知乎草稿箱，暂不公开。";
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
}

function renderAutoTaskConfig() {
  const box = $("autoTaskConfig");
  if (!box) return;
  if (autoFormBusy()) {          // 用户正在改配置：不重建表单（见文件头说明）
    autoPendingRender = true;
    return;
  }
  autoPendingRender = false;
  const st = autoData || {};
  const plan = st.plan || {};
  const per = st.summary?.per_type || {};
  if (!_autoChanged("config", [plan, per, st.today_caps, st.time_presets])) return;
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
    const field = role => el.querySelector("[data-role=" + role + "]");
    const enabled = field("enabled"), at = field("at"), dryrun = field("dryrun");
    if (enabled) cfg.enabled = enabled.checked;
    // 编辑期间可能暂时清空数字或时间框，保留上次已保存的值。
    for (const [role, key, fallback] of [["cap", "daily_cap", 0], ["gap", "min_gap_minutes", 60]]) {
      const input = field(role);
      if (!input) continue;
      const value = parseInt(input.value, 10);
      cfg[key] = Number.isNaN(value) ? (parseInt(cfg[key], 10) || fallback) : value;
    }
    if (at && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(at.value)) cfg.at = at.value;
    if (dryrun) {
      cfg.params ||= {};
      cfg.params.dry_run = dryrun.value === "1";
    }
    plan.tasks[t] = cfg;
  });
  return plan;
}

function scheduleAutoSave(delay) {
  clearTimeout(autoSaveTimer);
  // 旧计划必须由用户点击「应用独立排班」后才允许自动提交。
  if ($("autoUpgrade") && !$("autoUpgrade").hidden) return;
  autoSaveTimer = setTimeout(saveAutoPlan, delay);
}

function queueAutoSave() {
  ++autoEditRevision;
  autoDirty = true;
  autoSaveRetry = 0;
  scheduleAutoSave(500);
}

let autoSaving = false;
async function saveAutoPlan() {
  if (autoSaving) return;
  const revision = autoEditRevision;
  const state = $("autoSaveState");
  let plan;
  try { plan = collectAutoPlan(); }
  catch (e) { if (state) state.textContent = e.message; return; }
  autoSaving = true;
  if (state) state.textContent = "保存中…";
  try {
    const data = await postJson("/api/automation/plan", { plan });
    if (revision !== autoEditRevision) return;
    if (!data?.status || data.ok === false) throw Error(data?.message || "未能保存排班");
    if ($("autoUpgrade")) $("autoUpgrade").hidden = true;
    if (state) state.textContent = "已保存";
    autoDirty = false;
    autoSaveRetry = 0;
    delete _autoSigs.config;
    renderAutomation(data.status);
  } catch (e) {
    if (revision !== autoEditRevision) return;
    if (state) state.textContent = "保存失败：" + e.message;
    if (autoSaveRetry < 3) {
      ++autoSaveRetry;
      scheduleAutoSave(2500);
    }
  } finally {
    autoSaving = false;
    // 新一次输入可能发生在上次请求期间。只提交最后一份，不让旧回执覆盖表单。
    if (revision !== autoEditRevision) scheduleAutoSave(500);
  }
}

async function autoPost(path, body = {}) {
  try {
    const d = await postJson(path, body);
    if (!d.status) throw new Error(d.message || d.detail || "操作未完成");
    renderAutomation(d.status);
    if (d.ok === false) throw new Error(d.message || "操作未完成");
  } catch (error) {
    $("autoHint").textContent = "自动化操作失败：" + error.message;
  }
}

function initAutomationPanel() {
  if (!$("autoStartBtn")) return;
  onClick("autoStartBtn", () => autoPost("/api/automation/start"));
  onClick("autoStopBtn", () => autoPost("/api/automation/stop"));
  onClick("autoPauseBtn", () => autoPost(autoData?.paused
    ? "/api/automation/resume" : "/api/automation/pause"));
  onClick("autoRunNowBtn", () => autoPost("/api/automation/run-now"));
  onClick("autoDryRunBtn", () => autoPost("/api/automation/run-now", {
    type: "publish_drafts", dry_run: true,
  }));
  onClick("autoRefreshBtn", () => {
    for (const key of Object.keys(_autoSigs)) delete _autoSigs[key];
    loadAutomation(true);
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && autoTimer) loadAutomation(true);
  });
  onChoice("autoHistFilters", "hfilter", value => {
    autoHistFilter = value || "all";
    markChoice("autoHistFilters", "hfilter", autoHistFilter);
    renderAutoHistory();
  });
  onChoice("autoTimeline", "key", showAutoJob);
  onChoice("autoSingleAxis", "key", showAutoJob);
  for (const type of ["mouseover", "mouseout"]) {
    $("autoTimeline")?.addEventListener(type, highlightPair);
  }
  initLanes();
  // 监听稳定的容器，重建内部表单不会重复注册事件。
  for (const id of [...AUTO_PLAN_INPUT_IDS, "autoTaskConfig", "autoLanes"]) {
    const el = $(id);
    if (!el) continue;
    el.addEventListener("input", queueAutoSave);
    if (id !== "autoLanes") el.addEventListener("change", queueAutoSave);
    el.addEventListener("focusout", () => setTimeout(flushAutoRender, 700));
  }
}

initAutomationPanel();
