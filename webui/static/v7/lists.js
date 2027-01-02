"use strict";

// 草稿与已发布内容的公共列表行为。页面提供字段和取数函数，各自维护查询状态。
const trimZero = (s) => {
  if (s.indexOf(".") < 0) return s;
  while (s.endsWith("0")) s = s.slice(0, -1);
  return s.endsWith(".") ? s.slice(0, -1) : s;
};

const fmtNum = (v) => {
  const n = Number(v || 0);
  if (n >= 10000) return trimZero((n / 10000).toFixed(n >= 100000 ? 0 : 1)) + "万";
  if (n >= 1000) return trimZero((n / 1000).toFixed(1)) + "千";
  return String(n);
};

function baseName(path) {
  return (path || "-").split(/[\\/]/).pop();
}

function kpiCard(label, value, sub, barPct) {
  let bar = "";
  if (barPct !== undefined) {
    const p = Math.min(100, Math.max(0, barPct));
    bar = '<div class="kpi-bar"><i style="width:' + p + '%"></i></div>';
  }
  return '<div class="kpi-card"><div class="kpi-label">' + esc(label) + '</div><div class="kpi-value">' + value + '</div><div class="kpi-sub">' + esc(sub) + '</div>' + bar + "</div>";
}

function isoDate(d) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  return y + "-" + m + "-" + dd;
}
function rangeFor(from) {
  const end = new Date();
  if (from === "year") return { start: end.getFullYear() + "-01-01", end: isoDate(end) };
  const match = /^today-(7|30|90)$/.exec(from);
  if (!match) return { start: "", end: "" };
  const start = new Date(end);
  start.setDate(start.getDate() - Number(match[1]));
  return { start: isoDate(start), end: isoDate(end) };
}

// 每类列表独立跟踪最近一次查询。切回缓存命中项也会取消此前在途的查询。
function createListQuery() {
  let active, lastUrl, loadedAt;
  function cancel() {
    active?.controller?.abort();
    active = null;
  }
  function query(url) {
    cancel();
    const request = { controller: typeof AbortController === "undefined" ? null : new AbortController() };
    active = request;
    return {
      fresh: url === lastUrl && Date.now() - loadedAt < 60000,
      async read() {
        try {
          const data = await getJson(url, { signal: request.controller?.signal });
          if (active !== request) return;
          lastUrl = url;
          loadedAt = Date.now();
          return data;
        } catch (error) {
          if (active === request) throw error;
        } finally {
          if (active === request) active = null;
        }
      },
    };
  }
  query.cancel = cancel;
  return query;
}

function createListFilters({ pane, prefix, buttons, state, limits, sortChanged, load, delay }) {
  const keys = ["q", "start", "end", "sort", ...Object.keys(limits)];
  if ("genre" in state) keys.push("genre");
  const defaults = { ...state };
  const input = key => $(prefix + key[0].toUpperCase() + key.slice(1));
  const quick = document.querySelectorAll("#pane-" + pane + " .df-quick .chip-btn");
  let timer;
  function syncDates() {
    for (const button of quick) {
      const dates = rangeFor(button.dataset.from);
      button.classList.toggle("sel", dates.start === state.start && dates.end === state.end);
    }
  }
  function set(key, value) {
    state[key] = value;
    const field = input(key);
    if (field && field.value !== String(value)) field.value = value;
    if (key === "sort") sortChanged?.(value);
  }
  function apply(force = false) {
    clearTimeout(timer);
    syncDates();
    load(force);
  }
  function reset(fields = keys) {
    for (const key of fields) set(key, defaults[key]);
    apply();
  }
  function changed(key, field, ms) {
    // 编辑数字时允许暂时清空输入框，直到用户确认筛选。
    state[key] = key in limits ? parseInt(field.value, 10) || 0 : field.value;
    if (key === "sort") sortChanged?.(state.sort);
    syncDates();
    clearTimeout(timer);
    timer = setTimeout(apply, ms);
  }
  for (const key of keys) {
    const field = input(key);
    field?.addEventListener("change", () => changed(key, field, delay));
  }
  const search = input("q");
  search?.addEventListener("input", () => changed("q", search, delay + 200));
  search?.addEventListener("keydown", event => { if (event.key === "Enter") apply(); });
  onClick(buttons + "Apply", () => apply(true));
  onClick(buttons + "Reset", () => reset());
  for (const button of quick) {
    button.addEventListener("click", () => {
      const dates = rangeFor(button.dataset.from);
      set("start", dates.start);
      set("end", dates.end);
      apply();
    });
  }

  function items(sortLabel) {
    const result = [];
    if (state.q.trim()) result.push({ key: "q", label: "关键词：" + state.q.trim() });
    if (state.genre) result.push({ key: "genre", label: "题材：" + state.genre });
    if (state.start || state.end) {
      result.push({ key: "date", fields: ["start", "end"], label: "时间：" + (state.start || "…") + " ~ " + (state.end || "…") });
    }
    for (const [field, { label, key = field }] of Object.entries(limits)) {
      if (state[field] > 0) result.push({ key, fields: [field], label: label + state[field] });
    }
    if (state.sort !== defaults.sort) result.push({ key: "sort", label: "排序：" + sortLabel });
    return result;
  }
  function render(filters) {
    const bar = $(prefix + "Filterbar");
    if (!bar) return;
    bar.classList.toggle("show", !!filters.length);
    bar.innerHTML = filters.map(({ key, label }) =>
      '<span class="f-chip">' + esc(label) + '<button data-key="' + esc(key) + '" title="移除条件">×</button></span>'
    ).join("") + (filters.length ? '<button class="f-btn" id="' + prefix + 'ClearAll">清除全部条件</button>' : "");
    bar.onclick = event => {
      const button = event.target.closest("button");
      if (!button) return;
      const filter = filters.find(item => item.key === button.dataset.key);
      if (filter) reset(filter.fields || [filter.key]);
      else if (button.id === prefix + "ClearAll") reset();
    };
  }
  function params() {
    const query = new URLSearchParams({ q: state.q.trim(), start: state.start, end: state.end });
    if ("genre" in state) query.set("genre", state.genre || "");
    for (const field of Object.keys(limits)) {
      const name = field.replace(/[A-Z]/g, c => "_" + c.toLowerCase());
      query.set(name, state[field] || 0);
    }
    query.set("sort", state.sort);
    query.set("direction", state.direction || "desc");
    return query.toString();
  }
  function select(key, value, reverse = false) {
    if (reverse && key === "sort" && state.sort === value) {
      state.direction = state.direction === "desc" ? "asc" : "desc";
    } else {
      set(key, value);
    }
    apply();
  }
  return { render, items, params, select, reset: () => reset() };
}

function renderSnapshot(prefix, data, unit) {
  const count = $(prefix + "Count");
  if (count) count.innerHTML = "显示 <b>" + (data.total || 0) + "</b> / 共 <b>" + (data.all_total || 0) + "</b> " + unit;
  const snap = $(prefix + "Snap");
  if (snap) {
    snap.textContent = data.generated_at ? "快照 " + data.generated_at.slice(0, 10) : "快照 · 暂无";
    snap.classList.toggle("ok", !!data.generated_at);
  }
  const source = $(prefix + "SrcLine");
  if (!source) return;
  const file = "<b>" + esc(baseName(data.source_file)) + "</b>";
  const time = data.generated_at ? esc(data.generated_at.replace("T", " ").slice(0, 16)) : "无快照";
  source.innerHTML = prefix === "draft" ? "快照：" + file + " · " + time
    : "<span>快照文件：" + file + " · 抓取时间：" + time + "</span>";
  return source;
}

function refreshBarHTML(pct, text) {
  const fill = (pct === null || pct === undefined)
    ? '<i class="dp-fill indet"></i>'
    : '<i class="dp-fill" style="width:' + Math.min(100, Math.max(0, pct)) + '%"></i>';
  return '<span class="spin"></span>' + esc(text || "刷新中…") + '<span class="dp-bar">' + fill + "</span>";
}

function createListProgress(prefix, barPrefix) {
  const status = $(prefix + "Status");
  const wrap = $(prefix + "RefreshHint");
  const fill = $(barPrefix + "Fill");
  const label = $(barPrefix + "Text");
  let hideStatus, hideBar;
  function hide() {
    clearTimeout(hideStatus);
    if (status) status.className = "dash-status";
  }
  function show(html, cls, ms) {
    if (!status) return;
    clearTimeout(hideStatus);
    status.className = "dash-status show" + (cls ? " " + cls : "");
    status.innerHTML = html;
    if (ms) hideStatus = setTimeout(hide, ms);
  }
  function bar(pct, text, ms) {
    if (!wrap || !fill || !label) return;
    clearTimeout(hideBar);
    fill.className = pct == null ? "dp-fill indet" : "dp-fill";
    fill.style.width = pct == null ? "" : Math.min(100, Math.max(0, pct)) + "%";
    label.textContent = text || "";
    wrap.hidden = false;
    if (ms) hideBar = setTimeout(() => { wrap.hidden = true; }, ms);
  }
  function restore(state = {}) {
    if (state.status === "running") {
      const text = prefix === "draft"
        ? '<span class="spin"></span>刷新中：' + esc(state.progress || "…")
        : refreshBarHTML(state.pct, state.progress);
      show(text, "refreshing");
      bar(state.pct, state.progress);
    } else if (state.status === "error") {
      show("上次刷新失败：" + esc(state.error || state.message), "err", 8000);
    } else if (prefix !== "draft" || state.status === "done") {
      hide();
    }
  }
  return { show, hide, bar, restore };
}

// 每个后台动作只提交一次。后续只读状态，上轮查询返回后再计时。
const activeListJobs = new Set();
async function runListJob(path, body, progress) {
  if (activeListJobs.has(path)) throw new Error("该任务正在执行中");
  activeListJobs.add(path);
  try {
    const start = await postJson(path, body ?? undefined);
    if (!start.ok) throw new Error(start.message || start.detail || "任务未启动");
    progress({ status: "started" });
    for (;;) {
      await new Promise(resolve => setTimeout(resolve, 3000));
      let state;
      try {
        state = await getJson(path + "/status");
      } catch (_) {
        progress({ status: "running", progress: "暂时无法读取进度，正在重试…" });
        continue;
      }
      if (state.status !== "running") return state;
      progress(state);
    }
  } finally {
    activeListJobs.delete(path);
  }
}

async function refreshList({ path, buttons, progress, initial, hint, unit, finish }) {
  if (activeListJobs.has(path)) return;
  const controls = buttons.map($).filter(Boolean);
  controls.forEach(button => { button.disabled = true; });
  progress.bar(null, hint);
  progress.show(initial, "refreshing");
  try {
    const state = await runListJob(path, null, s => {
      if (s.status === "started") return;
      const stage = s.progress || "正在抓取…";
      progress.bar(s.pct, stage);
      progress.show(refreshBarHTML(s.pct, stage), "refreshing");
    });
    const done = state.status === "done";
    if (done) {
      progress.bar(100, "刷新完成，共 " + (state.count || 0) + unit, 8000);
    } else {
      const message = state.need_login
        ? "知乎登录已失效：请在「系统设置 → 知乎与浏览器」重新登录知乎，再回来刷新"
        : "刷新失败：" + (state.error || state.message || "任务已结束");
      progress.bar(null, message);
      progress.show(esc(message), "err", state.need_login ? 15000 : 8000);
    }
    finish(done, state.count || 0);
  } catch (error) {
    progress.bar(null, error.message);
    progress.show(esc(error.message), "err", 6000);
  } finally {
    controls.forEach(button => { button.disabled = false; });
  }
}
