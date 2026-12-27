
"use strict";

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const STATE_TEXT = {
  idle: "空闲", running: "运行中", stopping: "停止中",
  done: "完成", error: "出错", stopped: "已停止", timeout: "超时",
};

const CFG_LABELS = {
  LLM_MODE: "LLM 模式", LLM_PROVIDER: "提供商", LLM_MODEL: "模型",
  QUESTION_SELECT_MODE: "选题模式",
  QUESTION_SOURCE: "选题来源",
  STORY_MATERIAL_MODE: "素材模式", AUTHOR_PROFILE: "作者风格",
  ENABLE_FORMAT_RETRY: "格式重试", MIN_ANSWER_LENGTH: "最短回答",
  STORY_EDITOR_ENABLE: "可选全文精审",
  STORY_GENERATE_MAX_ATTEMPTS: "常规创作尝试",
  CLEAN_MAX_GEN_ATTEMPTS: "纯净创作尝试",
  MAX_TOPIC_RETRY: "选题重试",
  ENABLE_STORY_FILTER: "故事过滤", ENABLE_MATERIAL_LIKES_GATE: "点赞门槛",
  MATERIAL_MIN_LIKES: "最低点赞",
  KB_ENABLE: "知识库",
};

let es = null;
let currentMode = "extract";
let genChars = 0;
let formatScore = null;
let genMode = null;
let browserHeadless = false;
let taskState = "idle";

/* ---------- 状态 ---------- */

function setState(state, message, guide) {
  taskState = state;
  const pill = $("statusPill");
  pill.className = "status-pill " + (state === "running" ? "running" : state);
  $("statusText").textContent = STATE_TEXT[state] || state;
  if (message && state !== "running") $("statusText").textContent = STATE_TEXT[state] || state;
  $("btnRun").disabled = (state === "running" || state === "stopping");
  $("btnStop").disabled = !(state === "running" || state === "stopping");
  if (state !== "running") {
    stopTaskTimer();
    $("progressWrap").classList.remove("show");
  }
  // 运行前检测失败（当前通道缺必要信息）：直接弹引导，不只看报错
  if (state === "error" && guide) showSetupGuide(guide);
}

async function showSetupGuide(need) {
  manualGuideOpen = true;
  await loadSetupStatus();
  // 按 need 对应的具体配置判断就绪，而非整体 allDone：用户可能已配好
  // API Key 但切到 Web 未登录（整体配置「已完成」），此时仍须弹引导
  const st = setupCache || {};
  const accountStatus = st.web_account_status && st.web_account_status.status;
  if (need === "web_verification") {
    $("setupMask").classList.add("show");
    showStStatus("网页需要验证，请打开当前网站完成验证后再运行。", "err");
    return;
  }
  // 受限账号不是登录态缺失：不要把平台风控结果再次引导成「重新登录」。
  if (need === "web_account_restricted" ||
      (need !== "api_key" && accountStatus === "restricted")) {
    manualGuideOpen = true;
    $("setupMask").classList.add("show");
    renderModeCardState(st);
    selectModeCard(st);
    showStStatus((st.web_account_status && st.web_account_status.message) ||
      "账号可能受到平台限制：请查看平台提示/申诉，或手动切换其他网页版模型。", "err");
    return;
  }
  const ready = need === "api_key" ? !!st.llm_configured
                                   : !!st.web_llm_logged_in;
  if (ready) {
    manualGuideOpen = false;
    hideSetupWizard();  // loadSetupStatus 内部可能已显示引导窗，关掉
    return;
  }
  // loadSetupStatus 可能已因整体配置完成而自动收尾关闭窗口——重新打开
  manualGuideOpen = true;
  $("setupMask").classList.add("show");
  renderModeCardState(setupCache);
  selectModeCard(setupCache);
  const wd = (setupCache && setupCache.web_driver) || "网页版大模型";
  showStStatus(need === "api_key"
    ? "API 模式需要先配置 API Key（见引导窗口）"
    : "Web 模式需要先登录" + wd + " 网页版（见引导窗口）", "err");
}

/* ---------- 任务阶段进度（文风提炼等） ---------- */

function applyTaskProgress(p) {
  // SSE 顺序：state(done) 事件先于最后一条进度行到达，这里用本地状态
  // 拦截过期进度，避免任务结束后进度条又被弹出来
  if (taskState !== "running") return;
  $("progressWrap").classList.add("show");
  if (typeof p.pct === "number") {
    stopTaskTimer();
    $("progressFill").classList.remove("indeterminate");
    $("progressFill").style.width = Math.min(100, p.pct) + "%";
    $("progressText").textContent = p.text || "";
  } else {
    $("progressFill").classList.add("indeterminate");
    $("progressFill").style.width = "100%";
    startTaskTimer(p.text || "处理中…");
  }
}

async function pollTaskProgress() {
  // SSE 断连时（任务由命令行/其他页面触发）轮询 /api/status 兜底：
  // 以服务端状态为准同步本地状态，并应用当前阶段进度
  try {
    const r = await fetch("/api/status");
    const st = await r.json();
    if (st.state !== taskState) {
      setState(st.state, st.message, st.guide_needed);
      if (st.state === "running") {
        if (!es) connectSSE();
      } else {
        refreshStatus();
        loadStories();
        loadAuthors();
        loadProfileSources();
      }
    }
    if (st.state === "running" && st.progress) applyTaskProgress(st.progress);
  } catch (e) { /* ignore */ }
}

setInterval(pollTaskProgress, 3000);

/* ---------- 日志 ---------- */

async function loadLogHistory() {
  if (window.__logCleared) return;  // 用户已手动清空：不回放历史，只显示清空后的新日志
  try {
    const r = await fetch("/api/logs/latest?lines=150");
    const d = await r.json();
    if (d.path) $("logFile").textContent = "日志文件：" + d.path.split(/[\\/]/).pop();
    (d.lines || []).forEach((ln) => {
      if (ln.trim()) {
        // 回放也按严重级高亮，方便快速定位历史错误
        const cls = /\[ERROR\]/.test(ln) ? "error"
          : /\[WARNING\]|失败|异常/.test(ln) ? "warn" : "muted";
        addLog(ln, cls);
      }
    });
  } catch (e) { /* ignore */ }
}

function addLog(text, cls) {
  const box = $("logBox");
  const ph = box.querySelector(".placeholder");
  if (ph) ph.remove();
  const line = document.createElement("div");
  line.className = "log-line " + (cls || "");
  line.textContent = text;
  box.appendChild(line);
  if ($("autoScroll").checked) box.scrollTop = box.scrollHeight;
}

function clearLog() {
  const box = $("logBox");
  box.innerHTML = '<div class="placeholder">日志已清空。点击「运行」开始，日志将实时显示在这里。</div>';
  window.__logCleared = true;  // 本次会话内不再回放历史日志，新日志从头开始
}

function copyLog() {
  const box = $("logBox");
  const text = [...box.querySelectorAll(".log-line")].map((l) => l.textContent).join("\n");
  if (!text) { showStStatus("日志为空", "err"); return; }
  const lines = text.split("\n").length;
  const ok = () => showStStatus(`日志已复制（${lines} 行）`, "ok");
  const fail = () => showStStatus("复制失败：剪贴板不可用", "err");
  // 主路径：Clipboard API（要求页面焦点）
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(ok, () => legacyCopy(text) ? ok() : fail());
  } else {
    legacyCopy(text) ? ok() : fail();
  }
}

function legacyCopy(text) {
  // 后备：execCommand 复制（无焦点/旧环境仍可用）
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const done = document.execCommand("copy");
    ta.remove();
    return done;
  } catch (e) { return false; }
}

$("btnLogClear").addEventListener("click", clearLog);
$("btnLogCopy").addEventListener("click", copyLog);

function handleLogEvent(ev, cls) {
  const payload = JSON.parse(ev.data);
  addLog(payload.raw || payload.text, cls);
}

/* ---------- 结果渲染 ---------- */

function renderContext(ctx) {
  if (!ctx) return;
  if (ctx.title) {
    $("extractCard").classList.add("show");
    $("extractTitle").textContent = ctx.title;
    $("extractUrl").textContent = ctx.url || "";
    const chips = [];
    if (ctx.answer) chips.push(`回答 ${ctx.answer.length} 字`);
    const f = ctx.footer || {};
    if (f.likes) chips.push(`赞 ${f.likes}`);
    if (f.comments) chips.push(`评 ${f.comments}`);
    if (f.favorites) chips.push(`藏 ${f.favorites}`);
    if (f.thanks) chips.push(`喜 ${f.thanks}`);
    if (f.time) chips.push(`发表 ${f.time}`);
    $("extractChips").innerHTML = chips
      .map((c) => `<span class="chip acc">${esc(c)}</span>`).join("");
    $("answerBody").textContent = ctx.answer || "(无内容)";
  }
  if (ctx.sample_preview) {
    $("samplePreview").textContent = ctx.sample_preview;
    $("sampleDetail").style.display = "";
  } else {
    $("sampleDetail").style.display = "none";
  }
  if (ctx.collect) {
    $("collectCard").classList.add("show");
    $("collectTitle").textContent = ctx.collect.title || "故事采集";
    $("collectSummary").textContent = ctx.collect.summary || "";
  }
  if (ctx.profile) {
    $("profileCard").classList.add("show");
    $("profileTitle").textContent = ctx.profile.title || "文风签名";
    $("profilePath").textContent = ctx.profile.path || "";
    $("profileBody").textContent = ctx.profile.summary || "(无摘要)";
  }
}

function renderStory(story, title) {
  if (!story || !story.text) return;
  $("storyCard").classList.add("show");
  $("storyTitle").textContent = title || "已生成";
  const meta = [{ t: `${story.chars} 字`, c: "acc" }];
  if (story.md_path) meta.push({ t: story.md_path, c: "acc" });
  if (formatScore !== null) meta.push({ t: `格式检测 ${formatScore}/10`, c: "acc" });
  if (story.ai_flavor !== undefined && story.ai_flavor !== null) {
    const f = Number(story.ai_flavor) || 0;
    const c = f >= 40 ? "danger" : f >= 20 ? "warn" : "ok";
    meta.push({ t: `AI味 ${f}/100`, c: c });
  }
  if (story.audit) {
    const a = story.audit;
    const ok = !!a.passed;
    meta.push({ t: `原创审核：${ok ? "通过" : "未过"} ${a.verdict || ""}`, c: ok ? "ok" : "danger" });
  }
  $("storyMeta").innerHTML = meta.map((m) => `<span class="chip ${m.c}">${esc(m.t)}</span>`).join("");
  $("storyBody").textContent = story.text;
}

/* ---------- 历史故事 ---------- */

const STORY_MAX_VISIBLE = 10;

async function loadStories() {
  try {
    const r = await fetch("/api/stories");
    const data = await r.json();
    const list = $("storyList");
    if (!data.stories.length) {
      list.innerHTML = '<div class="empty-note">暂无故事（运行后自动生成）</div>';
      return;
    }
    list.innerHTML = "";
    const all = data.stories;
    renderStoryItems(all.slice(0, STORY_MAX_VISIBLE));
    if (all.length > STORY_MAX_VISIBLE) {
      const btn = document.createElement("button");
      btn.className = "story-more";
      btn.textContent = `展开全部（共 ${all.length} 条）`;
      btn.onclick = () => {
        btn.remove();
        renderStoryItems(all);
      };
      list.appendChild(btn);
    }
  } catch (e) {
    $("storyList").innerHTML = '<div class="empty-note">加载失败</div>';
  }
}

function renderStoryItems(stories) {
  const list = $("storyList");
  stories.forEach((s) => {
    const item = document.createElement("div");
    item.className = "story-item";
    const d = new Date(s.mtime * 1000);
    const time = `${d.getMonth() + 1}-${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
    item.innerHTML = `<span class="n">${esc(s.name)}</span><span class="s">${(s.size / 1024).toFixed(1)}k · ${time}</span>`;
    item.onclick = () => openStory(s.name);
    list.appendChild(item);
  });
}

async function openStory(name) {
  try {
    const r = await fetch("/api/story?name=" + encodeURIComponent(name));
    const data = await r.json();
    $("modalName").textContent = data.name;
    $("modalBody").textContent = data.text;
    $("modalMask").classList.add("show");
  } catch (e) { /* ignore */ }
}

/* ---------- 配置速览 ---------- */

/* 创作参数：前端可修改（POST /api/config，持久化到 webui_model.json），在设置弹窗中编辑 */
const TUNABLE_KEYS = new Set(["MAX_TOPIC_RETRY", "MIN_ANSWER_LENGTH", "MATERIAL_MIN_LIKES", "STORY_GENERATE_MAX_ATTEMPTS", "CLEAN_MAX_GEN_ATTEMPTS", "STORY_EDITOR_ENABLE"]);
const TUNABLE_HINTS = {
  MAX_TOPIC_RETRY: "首答不合格时最多重试次数（默认 5）",
  MIN_ANSWER_LENGTH: "首答最短字数，低于则重试（默认 500）",
  MATERIAL_MIN_LIKES: "素材最低点赞门槛（默认 200；纯净模式同样生效）",
  STORY_GENERATE_MAX_ATTEMPTS: "含首稿在内的尝试上限；默认 2，即首稿加一次必要修复",
  CLEAN_MAX_GEN_ATTEMPTS: "含首稿在内的纯净创作上限；默认 2，即首稿加一次必要修复",
  STORY_EDITOR_ENABLE: "默认关闭。开启后每稿会额外请求全文精审；复核失败或不可用会留稿并停止发布",
};

/* 设置操作状态条（顶栏下方）：设置项修改即自动提交，成败在此反馈 */
let _stStatusTimer = null;
function showStStatus(text, kind) {
  const el = $("stStatus");
  el.textContent = text;
  el.className = "st-status show " + (kind || "ok");
  if (_stStatusTimer) clearTimeout(_stStatusTimer);
  _stStatusTimer = setTimeout(() => el.classList.remove("show"), 4000);
}

function initTunables() {
  const box = $("tunableBox");
  box.innerHTML = "";
  TUNABLE_KEYS.forEach((k) => {
    const row = document.createElement("div");
    row.className = "tun-row";
    const control = k === "STORY_EDITOR_ENABLE"
      ? `<select id="tun_${k}" title="修改后自动保存，下次启动保留"><option value="1">开启</option><option value="0">关闭</option></select>`
      : `<input type="number" id="tun_${k}" min="0" title="修改后自动保存，下次启动保留">`;
    row.innerHTML =
      `<span class="tun-k">${esc(CFG_LABELS[k] || k)}</span>` + control +
      `<span class="tun-hint">${esc(TUNABLE_HINTS[k] || "")}</span>`;
    const input = row.querySelector("input");
    if (k === "STORY_EDITOR_ENABLE") {
      const select = row.querySelector("select");
      select.addEventListener("change", () => saveTunable(k, select));
    } else {
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { saveTunable(k, input, null); input.blur(); }
      });
      input.addEventListener("blur", () => saveTunable(k, input, null));
    }
    box.appendChild(row);
  });
}

async function saveTunable(key, input) {
  const val = key === "STORY_EDITOR_ENABLE" ? (input.value === "1" ? 1 : 0) : parseInt(input.value, 10);
  if (!Number.isInteger(val)) { showStStatus("请输入整数", "err"); return; }
  const prev = input.value;
  input.disabled = true;
  try {
    const r = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key, value: val }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "保存失败");
    const d = await r.json();
    addLog(`创作参数 ${CFG_LABELS[key] || key} → ${d.value}`, "result");
    showStStatus(`${CFG_LABELS[key] || key} → ${d.value}`, "ok");
    loadConfig();
  } catch (e) {
    input.value = prev;
    showStStatus("保存失败：" + e.message, "err");
  } finally {
    input.disabled = false;
  }
}

async function loadConfig() {
  try {
    const r = await fetch("/api/config");
    const cfg = await r.json();
    const grid = $("cfgGrid");
    grid.innerHTML = "";
    Object.entries(CFG_LABELS).forEach(([k, label]) => {
      if (!(k in cfg) || TUNABLE_KEYS.has(k)) return;  // 可调参数在设置弹窗中编辑
      let v = cfg[k];
      const cls = (typeof v === "boolean") ? (v ? "on" : "off") : "";
      let txt = (typeof v === "boolean") ? (v ? "开" : "关") : String(v);
      if (k === "QUESTION_SOURCE") txt = ({recommend: "推荐话题", invited: "邀请回答", custom: "自选问题"})[v] || txt;
      const cell = document.createElement("div");
      cell.className = "cfg-cell";
      cell.innerHTML = `<div class="k">${esc(label)}</div><div class="v ${cls}">${esc(txt)}</div>`;
      grid.appendChild(cell);
    });
    // 同步设置弹窗中的可调参数当前值
    TUNABLE_KEYS.forEach((k) => {
      if (!(k in cfg)) return;
      const input = $("tun_" + k);
      if (input) input.value = k === "STORY_EDITOR_ENABLE" ? (cfg[k] ? "1" : "0") : cfg[k];
    });
  } catch (e) {
    $("cfgGrid").innerHTML = '<div class="empty-note">配置加载失败</div>';
  }
}

/* ---------- 模型切换 ---------- */

const providerSel = $("providerSel");
const modelSel = $("modelSel");
let modelProviders = [];
let modelCurrent = null;
let modelDirty = false;

async function loadModels() {
  try {
    const r = await fetch("/api/models");
    const data = await r.json();
    modelProviders = data.providers;
    modelCurrent = data.current;
    if (!modelProviders.length) return;
    $("modelRow").hidden = false;
    providerSel.innerHTML = "";  // 重复加载（如保存 key 后）时先清空再填充
    modelProviders.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.name;
      opt.textContent = p.name;
      providerSel.appendChild(opt);
    });
    providerSel.value = modelCurrent.provider;
    renderModelOptions();
    modelSel.value = modelCurrent.model_id;
  } catch (e) { /* 配置不可用时不显示选择器 */ }
}

function renderModelOptions() {
  const p = modelProviders.find((x) => x.name === providerSel.value);
  modelSel.innerHTML = "";
  (p ? p.models : []).forEach((m) => {
    const opt = document.createElement("option");
    opt.value = m.id;
    opt.textContent = m.id;
    modelSel.appendChild(opt);
  });
  modelDirty = true;
}

/* 模型切换：修改即自动保存（切 provider 时自动选其默认模型一并提交） */
let _modelSubmitTimer = null;
async function applyModel() {
  const r = await fetch("/api/model", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ provider: providerSel.value, model_id: modelSel.value }),
  });
  const data = await r.json();
  if (!r.ok) throw new Error(data.detail || r.status);
  modelCurrent = data.effective;
  loadConfig();
  addLog(`模型已切换 → ${data.effective.provider} / ${data.effective.api_model}`, "result");
  showStStatus(`模型已切换 → ${data.effective.api_model}`, "ok");
}

function queueModelSubmit() {
  if (_modelSubmitTimer) clearTimeout(_modelSubmitTimer);
  _modelSubmitTimer = setTimeout(() => {
    _modelSubmitTimer = null;
    const cur = modelCurrent;
    const same = cur && cur.provider === providerSel.value && cur.model_id === modelSel.value;
    if (same) return;  // 选择未实际变化（如重载后重建选项）不提交
    applyModel().catch((e) => {
      showStStatus("模型切换失败：" + e.message, "err");
    });
  }, 300);
}

providerSel.addEventListener("change", () => {
  renderModelOptions();
  queueModelSubmit();
});
modelSel.addEventListener("change", () => { queueModelSubmit(); });

let _modeSubmitBusy = false;
async function applyMode() {
  if (_modeSubmitBusy) return;
  const sel = document.querySelector('input[name="genMode"]:checked');
  if (!sel || sel.value === genMode) return;
  const target = sel.value;
  _modeSubmitBusy = true;
  try {
    const r = await fetch("/api/mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: target }),
    });
    if (!r.ok) {
      // 还原选择（服务端拒绝，等配置完成后重新切换）
      document.querySelectorAll('input[name="genMode"]').forEach((el) => {
        el.checked = (el.value === genMode);
      });
      // 服务端闭环预检拒绝：detail 为 {detail, needs} → 弹对应引导
      const body = await r.json().catch(() => null);
      const d = body && body.detail;
      if (d && typeof d === "object" && d.needs) {
        showSetupGuide(d.needs);
        return;
      }
      throw new Error(typeof d === "string" ? d : "切换失败");
    }
    const data = await r.json();
    genMode = data.effective.mode;
    loadConfig();
    hideSetupWizard();
    addLog(`生成通道已切换 → ${genMode === "web" ? "Web 网页版" : "API"}`, "result");
    showStStatus(`生成通道 → ${genMode === "web" ? "Web 网页版" : "API"}`, "ok");
    syncWebDriverUI();
  } catch (e) {
    // 还原选择并提示
    document.querySelectorAll('input[name="genMode"]').forEach((el) => {
      el.checked = (el.value === genMode);
    });
    showStStatus("切换失败：" + e.message, "err");
  } finally {
    _modeSubmitBusy = false;
  }
}

/* 生成通道：单选 change 即自动切换 */
document.querySelectorAll('input[name="genMode"]').forEach((el) => {
  el.addEventListener("change", applyMode);
});

async function loadMode() {
  try {
    const r = await fetch("/api/mode");
    const data = await r.json();
    genMode = data.mode;
    document.querySelectorAll('input[name="genMode"]').forEach((el) => {
      el.checked = (el.value === genMode);
    });
  } catch (e) { /* 旧服务无 /api/mode，保持默认 */ }
  syncWebDriverUI();
}

/* ---------- 网页版大模型（Web 通道驱动）切换 ---------- */

const webDriverSel = $("webDriverSel");
let webDrivers = [];
let webDriverCurrent = null;
let webDriversLoading = false;
let webPreferences = null;
let webPreferencesSaveTimer = null;
let webPreferencesRequest = 0;

async function loadWebDrivers() {
  if (webDriversLoading) return;
  webDriversLoading = true;
  try {
    const r = await fetch("/api/web-drivers");
    const data = await r.json();
    webDrivers = data.drivers || [];
    webDriverCurrent = data.current || null;
    renderWebDriverAccounts();
    webDriverSel.innerHTML = "";
    if (!webDrivers.length) { $("webDriverRow").hidden = true; return; }
    webDrivers.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.name;
      opt.textContent = d.label || d.name;
      webDriverSel.appendChild(opt);
    });
    if (webDriverCurrent) webDriverSel.value = webDriverCurrent;
    loadWebPreferences(webDriverCurrent);
  } catch (e) { /* 旧服务无该端点：隐藏选择器 */ $("webDriverRow").hidden = true; }
  finally {
    // Keep the guard during sync: an empty/failed response must not recurse
    // into another immediate request. A later settings open can retry.
    syncWebDriverUI();
    webDriversLoading = false;
  }
}

function preferenceModelCatalog(pref) {
  return (pref && pref.catalog && Array.isArray(pref.catalog.models)) ? pref.catalog.models.filter((m) => m.selectable !== false) : [];
}

function renderWebPreferences(pref) {
  webPreferences = pref || null;
  const row = $("webPreferenceRow");
  const box = $("webPreferencesControls");
  const hint = $("webPreferencesHint");
  const hintText = $("webPreferencesHintText");
  if (!row || !box || !hint || !hintText) return;
  row.hidden = !webDriverCurrent;
  box.innerHTML = "";
  const catalog = pref && pref.catalog;
  const models = preferenceModelCatalog(pref);
  if (!catalog || catalog.status !== "ready" || !models.length) {
    hintText.textContent = (catalog && catalog.message) || "点击“刷新模型选项”即可发现当前网站提供的模型和回答模式。";
    return;
  }
  const model = document.createElement("select");
  model.id = "webPreferenceModel";
  model.setAttribute("aria-label", "站内模型");
  const selected = (pref.selection && pref.selection.model) || (catalog.current && catalog.current.model);
  const selectedAvailable = !selected || models.some((m) => m.id === selected);
  if (selected && !selectedAvailable) {
    const unavailable = document.createElement("option");
    unavailable.value = ""; unavailable.textContent = "原选择已不可用：" + selected + "，请重新选择";
    model.appendChild(unavailable); model.disabled = false;
  }
  models.forEach((m) => {
    const opt = document.createElement("option"); opt.value = m.id; opt.textContent = (m.label || m.id) + (m.group ? " · " + m.group : "");
    model.appendChild(opt);
  });
  if (selected && models.some((m) => m.id === selected)) model.value = selected;
  box.appendChild(model);
  const renderOptions = () => {
    box.querySelectorAll("select.web-preference-option").forEach((e) => e.remove());
    const m = models.find((x) => x.id === model.value) || {};
    const sameModel = !!(pref.selection && pref.selection.model === model.value);
    if (!model.value) return;
    const savedOptions = sameModel ? (pref.selection.options || {}) : {};
    const defaults = m.defaults || {};
    (m.options || []).forEach((group) => {
      const select = document.createElement("select"); select.className = "web-preference-option"; select.dataset.key = group.key;
      select.setAttribute("aria-label", group.label || group.key);
      (group.choices || []).forEach((choice) => { const o = document.createElement("option"); o.value = choice.id; o.textContent = choice.label || choice.id; select.appendChild(o); });
      const current = savedOptions[group.key] || defaults[group.key] || group.current;
      if (current && (group.choices || []).some((x) => x.id === current)) select.value = current;
      select.addEventListener("change", scheduleSaveWebPreferences); box.appendChild(select);
    });
  };
  model.addEventListener("change", () => { renderOptions(); scheduleSaveWebPreferences(); });
  renderOptions();
  const changes = catalog.changes || {};
  const added = changes.added || [], removed = changes.removed || [], updated = changes.updated || [];
  const checked = catalog.checked_at ? new Date(catalog.checked_at * 1000).toLocaleString() : "未知时间";
  const currentOptions = {};
  box.querySelectorAll(".web-preference-option").forEach((e) => { currentOptions[e.dataset.key] = e.value; });
  const validation = (pref && pref.validation) || {};
  const validatedItem = Object.values(validation).find((item) => {
    if (!item || item.workflow !== "classic" || item.result !== "passed" || !item.selection || item.selection.model !== model.value) return false;
    const expected = item.selection.options || {}; const keys = new Set([...Object.keys(expected), ...Object.keys(currentOptions)]);
    return [...keys].every((key) => expected[key] === currentOptions[key]);
  });
  const parts = ["最近检查：" + checked, "已发现 " + models.length + " 个可选模型。"];
  if (selected && !selectedAvailable) parts.push("原选择已不可用：" + selected + "，请重新选择。");
  if (added.length) parts.push("新增：" + added.join("、"));
  if (removed.length) parts.push("移除：" + removed.join("、"));
  if (updated.length) parts.push("参数更新：" + updated.join("、"));
  parts.push(validatedItem ? "当前模型与参数已有经典模式验收记录（版本 " + (validatedItem.version || "未知") + "）。" : "当前模型与参数尚未完成经典模式验收。");
  hintText.textContent = parts.join(" ");
}

async function loadWebPreferences(name) {
  if (!name) return;
  const requestId = ++webPreferencesRequest;
  try {
    const r = await fetch("/api/web-preferences?name=" + encodeURIComponent(name));
    if (!r.ok) throw new Error("读取失败");
    const result = await r.json();
    if (requestId === webPreferencesRequest && result.provider === webDriverCurrent) renderWebPreferences(result);
  } catch (e) {
    if (requestId === webPreferencesRequest && name === webDriverCurrent) {
      renderWebPreferences({provider: name, catalog: {status: "error", models: [], message: "暂无法读取网站模型设置"}});
    }
  }
}

function scheduleSaveWebPreferences() {
  clearTimeout(webPreferencesSaveTimer);
  const model = $("webPreferenceModel");
  if (!model || !webDriverCurrent) return;
  const name = webDriverCurrent;
  const selectedModel = model.value;
  const options = {};
  document.querySelectorAll(".web-preference-option").forEach((e) => { options[e.dataset.key] = e.value; });
  webPreferencesSaveTimer = setTimeout(() => saveWebPreferences(name, selectedModel, options), 180);
}

async function saveWebPreferences(name, selectedModel, options) {
  if (!name || name !== webDriverCurrent) return;
  try {
    const r = await fetch("/api/web-preferences", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({name, model: selectedModel, options})});
    if (!r.ok) throw new Error((await r.json().catch(() => null) || {}).detail || "保存失败");
    const result = await r.json();
    if (name === webDriverCurrent && result.provider === name) renderWebPreferences(result);
  } catch (e) { showStStatus("站内模型设置保存失败：" + e.message, "err"); }
}

function renderWebDriverAccounts() {
  const row = $("webDriverAccountsRow");
  const box = $("webDriverAccounts");
  if (!row || !box) return;
  row.hidden = !webDrivers.length;
  box.innerHTML = "";
  webDrivers.forEach((d) => {
    const wrap = document.createElement("span");
    wrap.className = "web-account-item";
    wrap.dataset.driver = d.name;
    const label = document.createElement("span");
    label.textContent = d.label || d.name;
    label.title = d.description || "";
    const check = document.createElement("button");
    check.className = "btn ghost";
    check.textContent = "检查状态";
    check.addEventListener("click", () => checkWebAccount(d.name, wrap));
    const login = document.createElement("button");
    login.className = "btn primary";
    login.textContent = "登录";
    login.addEventListener("click", () => loginWebAccount(d.name, wrap));
    const state = document.createElement("span");
    state.className = "web-account-state";
    const cached = ((setupCache && setupCache.web_accounts) || []).find((x) => x.provider === d.name);
    state.textContent = formatWebAccountStatus(cached);
    wrap.append(label, check, login, state);
    box.appendChild(wrap);
  });
}

function formatWebAccountStatus(d) {
  if (!d) return "未检查";
  const labels = {ready: "已登录", logged_out: "未登录", restricted: "账号受限",
    challenge: "需要验证", busy: "浏览器忙", unknown: "暂无法确认"};
  return (labels[d.status] || "暂无法确认") + (d.message ? "：" + d.message : "");
}

async function checkWebAccount(name, wrap) {
  const state = wrap && wrap.querySelector(".web-account-state");
  if (state) state.textContent = "检查中…";
  try {
    const r = await fetch("/api/setup/web-account-check", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    const d = await r.json();
    if (state) state.textContent = formatWebAccountStatus(d);
    if (name === webDriverCurrent) loadWebPreferences(name);
  } catch (e) {
    if (state) state.textContent = "暂无法确认：" + e.message;
  }
}

let webPreferencesRefreshBusy = false;
async function refreshWebPreferences() {
  const name = webDriverCurrent;
  const button = $("btnRefreshWebPreferences");
  const hintText = $("webPreferencesHintText");
  if (!name || webPreferencesRefreshBusy || !button) return;
  webPreferencesRefreshBusy = true;
  const requestId = ++webPreferencesRequest;
  button.disabled = true;
  button.textContent = "刷新中…";
  try {
    const r = await fetch("/api/setup/web-account-check", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      const detail = typeof data.detail === "string" ? data.detail : "刷新失败";
      throw new Error(detail);
    }
    // A provider switch can complete while the check is in flight. Do not
    // let the old response overwrite the newly selected provider's settings.
    if (requestId !== webPreferencesRequest || name !== webDriverCurrent) return;
    await loadWebPreferences(name);
    // Load the fresh catalog first, then retain an account/refresh failure
    // message. Otherwise loadWebPreferences would immediately replace it.
    if (data.status !== "ready" && name === webDriverCurrent && hintText) {
      hintText.textContent = data.message || "暂无法刷新，请先登录并检查网站状态。";
    }
  } catch (e) {
    if (requestId === webPreferencesRequest && name === webDriverCurrent && hintText) {
      hintText.textContent = "刷新模型选项失败：" + e.message;
    }
  } finally {
    button.disabled = false;
    button.textContent = "刷新模型选项";
    webPreferencesRefreshBusy = false;
  }
}

const webAccountPollers = {};
function stopWebAccountPoll(name) {
  if (webAccountPollers[name]) {
    clearInterval(webAccountPollers[name].timer || webAccountPollers[name]);
    delete webAccountPollers[name];
  }
}
function pollWebAccount(name, wrap) {
  stopWebAccountPoll(name);
  const poll = { timer: null, inflight: false, deadline: Date.now() + 340000 };
  const tick = async () => {
    if (poll.inflight) return;
    if (Date.now() >= poll.deadline) { stopWebAccountPoll(name); return; }
    poll.inflight = true;
    try {
    const r = await fetchSetupStatus();
    const st = setupCache || {};
    const account = (st.web_accounts || []).find((x) => x.provider === name);
    const currentCard = Array.from($("webDriverAccounts").children)
      .find((card) => card.dataset.driver === name);
    const state = currentCard && currentCard.querySelector(".web-account-state");
    if (state) {
      if (st.login_error && st.login_driver === name) state.textContent = "登录未完成：" + st.login_error;
      else if (account) state.textContent = formatWebAccountStatus(account);
    }
    // 登录窗口对应的后台线程结束后才停止；初始 logged_out/unknown
    // 都不能提前终止轮询。
    if (st.login_driver === name && !st.login_running) {
      stopWebAccountPoll(name);
    }
    } finally { poll.inflight = false; }
  };
  webAccountPollers[name] = poll;
  poll.timer = setInterval(tick, 2500);
}

async function loginWebAccount(name, wrap) {
  const state = wrap && wrap.querySelector(".web-account-state");
  if (state) state.textContent = "登录引导中…";
  try {
    const r = await fetch("/api/setup/web-login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "启动失败");
    if (state) state.textContent = "请在弹出的 Edge 中完成登录";
    pollWebAccount(name, wrap);
  } catch (e) {
    if (state) state.textContent = "登录未启动：" + e.message;
  }
}

async function applyWebDriver() {
  const name = webDriverSel.value;
  if (!name || name === webDriverCurrent) return;
  clearTimeout(webPreferencesSaveTimer);
  webPreferencesSaveTimer = null;
  ++webPreferencesRequest;
  try {
    const r = await fetch("/api/web-driver", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => null);
      const d = body && body.detail;
      if (d && typeof d === "object" && d.needs) {
        if (webDriverCurrent) webDriverSel.value = webDriverCurrent;
        showSetupGuide(d.needs);
        return;
      }
      throw new Error(typeof d === "string" ? d : "切换失败");
    }
    const data = await r.json();
    webDriverCurrent = data.effective.web_driver;
    if (setupCache) setupCache.web_driver = webDriverCurrent;
    loadWebPreferences(webDriverCurrent);
    await fetchSetupStatus();
    renderWebDriverAccounts();
    const targetStatus = setupCache && setupCache.web_account_status;
    if (targetStatus && targetStatus.status === "logged_out") {
      showSetupGuide("web_login");
    } else if (targetStatus && ["unknown", "challenge", "restricted"].includes(targetStatus.status)) {
      // Keep the selected provider's actionable state visible in the setup
      // card as well as in Settings. In particular a restriction must disable
      // the login button instead of looking like a retryable logout.
      if (targetStatus.status === "restricted") renderModeCardState(setupCache);
      showStStatus(formatWebAccountStatus(targetStatus), "err");
    } else {
      addLog("网页版大模型已切换 → " + webDriverCurrent, "result");
      showStStatus("网页版大模型 → " + webDriverCurrent, "ok");
    }
    loadConfig();
  } catch (e) {
    if (webDriverCurrent) webDriverSel.value = webDriverCurrent;
    showStStatus("网页版大模型切换失败：" + e.message, "err");
  }
}

webDriverSel.addEventListener("change", applyWebDriver);
$("btnRefreshWebPreferences").addEventListener("click", refreshWebPreferences);

function syncWebDriverUI() {
  // Login state is per provider and can be prepared before switching the
  // generation channel.  Hiding this in API mode made the Web model picker
  // unreachable whenever the current Web account had expired.
  $("webDriverRow").hidden = !webDrivers.length;
  if (!webDrivers.length) loadWebDrivers();
}

/* 生成通道状态（setup/status 查询结果缓存，首次切换引导用） */
let setupCache = null;
/* 引导窗是否为按需弹出（模式切换/运行检测失败触发）。
   为 true 时轮询不得自动关闭窗口——首启引导完成后可自动收尾，
   按需引导要等用户点「进入控制台」或主动操作完成。 */
let manualGuideOpen = false;
async function fetchSetupStatus() {
  try {
    const r = await fetch("/api/setup/status");
    setupCache = await r.json();
    // setup/status 是登录检查和登录引导后的唯一共享状态源；刷新卡片
    // 使六个提供商显示最新缓存，而不是只在首次加载时显示 unknown。
    if (typeof renderWebDriverAccounts === "function") renderWebDriverAccounts();
  } catch (e) { setupCache = null; }
  return setupCache;
}


let _browserSubmitBusy = false;
async function applyBrowserMode() {
  if (_browserSubmitBusy) return;
  const sel = document.querySelector('input[name="browserMode"]:checked');
  if (!sel || sel.value === String(browserHeadless)) return;
  _browserSubmitBusy = true;
  try {
    const r = await fetch("/api/browser", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ headless: sel.value === "true" }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "切换失败");
    const data = await r.json();
    browserHeadless = data.effective.headless;
    addLog(`浏览器模式已切换 → ${browserHeadless ? "无头（工作，下次任务生效）" : "前台（调试）"}`, "result");
    showStStatus(`浏览器模式 → ${browserHeadless ? "无头" : "前台"}`, "ok");
  } catch (e) {
    document.querySelectorAll('input[name="browserMode"]').forEach((el) => {
      el.checked = (el.value === String(browserHeadless));
    });
    showStStatus("切换失败：" + e.message, "err");
  } finally {
    _browserSubmitBusy = false;
  }
}

document.querySelectorAll('input[name="browserMode"]').forEach((el) => {
  el.addEventListener("change", applyBrowserMode);
});

async function loadBrowserMode() {
  try {
    const r = await fetch("/api/browser");
    const data = await r.json();
    browserHeadless = data.headless;
    document.querySelectorAll('input[name="browserMode"]').forEach((el) => {
      el.checked = (el.value === String(browserHeadless));
    });
  } catch (e) { /* 旧服务无 /api/browser，保持默认 */ }
}

/* ---------- 常驻与启动（M4：关窗最小化到托盘 + 开机自启） ---------- */

let launcherSettings = { close_to_tray: true, autostart: false };

async function loadLauncherSettings() {
  try {
    const r = await fetch("/api/launcher/settings");
    const data = await r.json();
    launcherSettings = data.settings || launcherSettings;
    applyLauncherSettingsToUi(data);
  } catch (e) { /* 旧服务无此端点：保持默认（托盘常驻） */ }
}

function applyLauncherSettingsToUi(data) {
  const cfg = (data && data.settings) || launcherSettings;
  document.querySelectorAll('input[name="closeToTray"]').forEach((el) => {
    el.checked = (el.value === String(!!cfg.close_to_tray));
  });
  const chk = $("autostartChk");
  if (chk) {
    chk.checked = !!data.autostart_enabled;
    chk.disabled = !data.autostart_supported;
  }
  const tray = $("trayStatus");
  if (tray) {
    const cfg2 = (data && data.settings) || {};
    const at = cfg2.tray_checked_at || "";
    if (!at) {
      tray.textContent = "尚未自检（下次启动程序时写入）";
    } else if (cfg2.tray_ok) {
      tray.textContent = "正常 —— 关窗后驻留托盘（最近自检 " + at + "）";
    } else {
      tray.textContent = "不可用 —— 关窗会最小化到任务栏（最近自检 " + at + "，详见 logs/launcher.log）";
    }
  }
  const hint = $("autostartHint");
  if (hint) {
    if (!data.autostart_supported) {
      hint.textContent = "当前系统不支持（仅 Windows 支持开机自启）";
    } else if (data.autostart_enabled) {
      hint.textContent = "已开启：" + (data.autostart_installed_command || "");
    } else {
      hint.textContent = "开机后静默驻留托盘（不弹窗），到点继续跑自动化；默认关闭";
    }
  }
}

async function saveLauncherSettings(patch, okText) {
  try {
    const r = await fetch("/api/launcher/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    const data = await r.json();
    applyLauncherSettingsToUi(data);
    launcherSettings = data.settings || launcherSettings;
    if (data.ok === false) {
      showStStatus(data.message || "保存失败", "err");
      return;
    }
    showStStatus(okText, "ok");
  } catch (e) {
    showStStatus("保存失败：" + e.message, "err");
  }
}

document.querySelectorAll('input[name="closeToTray"]').forEach((el) => {
  el.addEventListener("change", () => {
    const val = el.value === "true";
    saveLauncherSettings({ close_to_tray: val },
      val ? "关闭窗口 → 最小化到托盘（立即生效）" : "关闭窗口 → 直接退出（立即生效）");
  });
});

$("btnQuitApp") && $("btnQuitApp").addEventListener("click", async () => {
  if (!confirm("确定退出 AutoQuill？\n\n窗口、后台服务与自动化都会停止（正在执行的作业会被中断）。")) return;
  try {
    const r = await fetch("/api/launcher/quit", { method: "POST" });
    const d = await r.json();
    showStStatus(d.message || "已请求退出…", "ok");
  } catch (e) {
    showStStatus("退出请求失败：" + e.message, "err");
  }
});

$("autostartChk") && $("autostartChk").addEventListener("change", (e) => {
  const on = e.target.checked;
  saveLauncherSettings({ autostart: on },
    on ? "已开启开机自启（下次开机静默驻留托盘）" : "已关闭开机自启");
});

/* ---------- 选题来源 ---------- */

let questionSource = "recommend";

const QUESTION_SOURCE_LABELS = {recommend: "推荐话题", invited: "邀请回答", custom: "自选问题"};

async function loadQuestionSource() {
  try {
    const r = await fetch("/api/question-source");
    const data = await r.json();
    questionSource = data.source;
    $("questionSourceSel").value = data.source;
    $("customUrlInput").value = data.custom_url || "";
    $("customUrlRow").hidden = (data.source !== "custom");
  } catch (e) { /* 旧服务无此端点 */ }
}

async function applyQuestionSource() {
  const val = $("questionSourceSel").value;
  if (val === questionSource) return;
  try {
    const r = await fetch("/api/question-source", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source: val, custom_url: $("customUrlInput").value.trim() }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "切换失败");
    const data = await r.json();
    questionSource = data.effective.question_source;
    $("customUrlRow").hidden = (questionSource !== "custom");
    loadConfig();
    addLog(`选题来源已切换 → ${QUESTION_SOURCE_LABELS[questionSource]}`, "result");
    showStStatus(`选题来源 → ${QUESTION_SOURCE_LABELS[questionSource]}`, "ok");
  } catch (e) {
    $("questionSourceSel").value = questionSource;
    showStStatus("切换失败：" + e.message, "err");
  }
}

async function saveCustomUrl() {
  const url = $("customUrlInput").value.trim();
  try {
    const r = await fetch("/api/question-source", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source: "custom", custom_url: url }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "保存失败");
    const data = await r.json();
    $("customUrlInput").value = data.effective.custom_question_url || "";
    showStStatus("自选问题链接已保存", "ok");
  } catch (e) {
    showStStatus("保存失败：" + e.message, "err");
  }
}

$("questionSourceSel").addEventListener("change", applyQuestionSource);
$("customUrlInput").addEventListener("change", saveCustomUrl);


/* ---------- 作者文风 ---------- */

const authorSel = $("authorSel");

async function loadAuthors() {
  try {
    const r = await fetch("/api/authors");
    const data = await r.json();
    authorSel.innerHTML = '<option value="">（不注入文风）</option>';
    (data.authors || []).forEach((a) => {
      const opt = document.createElement("option");
      opt.value = a.name;
      opt.textContent = a.general
        ? `通用（盐选赛道工艺，推荐）`
        : a.legacy
          ? `${a.name}（旧版签名·Studio 自动走赛道工艺）`
          : `${a.name}（${a.stories_count} 篇样本）`;
      authorSel.appendChild(opt);
    });
    const cur = data.current || "";
    authorSel.value = (cur === "通用") ? "通用" : cur;
    authorSel.dataset.current = authorSel.value;
    authorSel.disabled = false;
    // 提炼完成后自动把新文风加进下拉
    window._authorsCache = data.authors || [];
  } catch (e) { /* 旧服务无 /api/authors */ }
}

async function applyAuthorProfile() {
  const name = authorSel.value;
  const prev = authorSel.dataset.current || "";
  if (name === prev) return;
  try {
    const r = await fetch("/api/author", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "切换失败");
    const data = await r.json();
    authorSel.dataset.current = data.effective.author_profile || "";
    addLog(`作者文风已切换 → ${data.effective.author_profile || "（不注入）"}`, "result");
    showStStatus(`作者文风 → ${data.effective.author_profile || "不注入"}`, "ok");
    loadConfig();
  } catch (e) {
    authorSel.value = prev;
    showStStatus("文风切换失败：" + e.message, "err");
  }
}

authorSel.addEventListener("change", applyAuthorProfile);

/* ---------- 任务进度计时器（剖析中无百分比 → 显示已等待秒数） ---------- */

let taskTimer = null;
let taskTimerBase = 0;
let taskTimerText = "";

function startTaskTimer(text) {
  if (taskTimer && taskTimerText === text) return;  // 重复轮询不重置计时
  stopTaskTimer();
  taskTimerText = text;
  taskTimerBase = Date.now();
  const tick = () => {
    const sec = Math.floor((Date.now() - taskTimerBase) / 1000);
    const mm = String(Math.floor(sec / 60)).padStart(2, "0");
    const ss = String(sec % 60).padStart(2, "0");
    $("progressText").textContent = `${text} 已等待 ${mm}:${ss}（通常 1-3 分钟，可随时点停止）`;
  };
  tick();
  taskTimer = setInterval(tick, 1000);
}

function stopTaskTimer() {
  if (taskTimer) { clearInterval(taskTimer); taskTimer = null; }
  taskTimerText = "";
}

/* ---------- 左列模式切换（扩展点：新增模式 = 加一项 + 对应 pane 容器） ---------- */

const LEFT_MODES = [
  { id: "workspace", name: "工作台",
    desc: "故事生成主流程：选题、提取、生成、批量运行" },
  { id: "distill", name: "作者蒸馏",
    desc: "扩展模块：采集作者样本 → 提炼文风签名" },
  { id: "dashboard", name: "已发布内容看板",
    desc: "管理已发布内容：查看、刷新、筛选、搜索" },
  { id: "evolution", name: "演进记录",
    desc: "查看近期改动、写作方案与公开作品的反馈" },
  { id: "drafts", name: "草稿箱素材",
    desc: "预览/筛选/批量删除知乎草稿（不含发布）" },
];
let currentLeftMode = "workspace";

function renderLeftMode() {
  const sel = $("leftModeSel");
  sel.innerHTML = "";
  LEFT_MODES.forEach((m) => {
    const opt = document.createElement("option");
    opt.value = m.id;
    opt.textContent = m.name;
    sel.appendChild(opt);
  });
  sel.value = currentLeftMode;
  applyLeftMode(currentLeftMode);
}

function applyLeftMode(id) {
  currentLeftMode = id;
  const mode = LEFT_MODES.find((m) => m.id === id);
  $("leftModeDesc").textContent = mode ? mode.desc : "";
  document.querySelectorAll(".mode-pane").forEach((p) => {
    p.hidden = p.id !== "pane-" + id;
  });
  document.body.classList.toggle("dash-mode", id === "dashboard");
  document.body.classList.toggle("drafts-mode", id === "drafts");
  document.body.classList.toggle("evolution-mode", id === "evolution");
  if (id === "dashboard") loadDashboard();
  if (id === "drafts") loadDrafts();
  if (id === "evolution" && window.AutoQuillEvolution) window.AutoQuillEvolution.load();
}

/* ---------- 已发布内容看板 ---------- */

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

const SORT_META = {
  newest:   { label: "最新发布", dir: "desc" },
  oldest:   { label: "最早发布", dir: "asc" },
  likes:    { label: "赞同最多", dir: "desc" },
  reads:    { label: "阅读最多", dir: "desc" },
  comments: { label: "评论最多", dir: "desc" },
  collects: { label: "收藏最多", dir: "desc" },
  favors:   { label: "喜欢最多", dir: "desc" },
};

let dashState = {
  q: "", start: "", end: "",
  minLikes: 0, minReads: 0, minComments: 0,
  sort: "newest", direction: "desc",
  page: 1, pageSize: 50,
};
let dashData = { rows: [], total: 0, all_total: 0, stats: {}, generated_at: "", source_file: "" };
// 看板视图：stats（统计：KPI + 图表）/ detail（明细：筛选 + 表格）。
// 用户在标题栏切换，选择记 localStorage —— 两个视图互不干扰（2026-09-19 布局重构）
function _loadDashView() {
  try { return localStorage.getItem("aqDashView") === "detail" ? "detail" : "stats"; }
  catch (e) { return "stats"; }
}
let dashView = _loadDashView();
let dashDebounce = null;
let dashPollTimer = null;
let dashJustRefreshed = false;

const BS = String.fromCharCode(92);
function baseName(p) {
  const s = p || "";
  const i = Math.max(s.lastIndexOf(BS), s.lastIndexOf("/"));
  return i >= 0 ? s.slice(i + 1) : (s || "-");
}

function dashParams() {
  const p = new URLSearchParams();
  p.set("q", dashState.q.trim());
  p.set("start", dashState.start);
  p.set("end", dashState.end);
  p.set("min_likes", dashState.minLikes || 0);
  p.set("min_reads", dashState.minReads || 0);
  p.set("min_comments", dashState.minComments || 0);
  p.set("sort", dashState.sort);
  p.set("direction", dashState.direction);
  return p.toString();
}

function _showTaskStatus(elId, html, cls, autoHideMs) {
  const el = $(elId);
  el.className = "dash-status show" + (cls ? " " + cls : "");
  el.innerHTML = html;
  if (autoHideMs) setTimeout(() => {
    if (el.classList.contains("show")) el.className = "dash-status";
  }, autoHideMs);
}
function showDashStatus(html, cls, autoHideMs) { _showTaskStatus("dashStatus", html, cls, autoHideMs); }
function hideDashStatus() { $("dashStatus").className = "dash-status"; }
function showDraftStatus(html, cls, autoHideMs) { _showTaskStatus("draftStatus", html, cls, autoHideMs); }
function hideDraftStatus() { const el = $("draftStatus"); if (el) el.className = "dash-status"; }

const dashHideTimer = { current: null };
const draftHideTimer = { current: null };

function refreshBarHTML(pct, text) {
  const fill = (pct === null || pct === undefined)
    ? '<i class="dp-fill indet"></i>'
    : '<i class="dp-fill" style="width:' + Math.min(100, Math.max(0, pct)) + '%"></i>';
  return '<span class="spin"></span>' + esc(text || "刷新中…") + '<span class="dp-bar">' + fill + "</span>";
}
function _setTaskBar(pct, text, keepMs, wrapId, fillId, txtId, timerRef) {
  const wrap = $(wrapId);
  const fill = $(fillId);
  const t = $(txtId);
  if (pct === null || pct === undefined) {
    fill.style.width = "";
    fill.className = "dp-fill indet";
  } else {
    fill.className = "dp-fill";
    fill.style.width = Math.min(100, Math.max(0, pct)) + "%";
  }
  t.textContent = text || "";
  wrap.hidden = false;
  clearTimeout(timerRef.current);
  if (keepMs) timerRef.current = setTimeout(() => { wrap.hidden = true; }, keepMs);
}
function setRefreshBar(pct, text, keepMs) { _setTaskBar(pct, text, keepMs, "dashRefreshHint", "dpFill", "dpText", dashHideTimer); }
function setDrfBar(pct, text, keepMs) { _setTaskBar(pct, text, keepMs, "draftRefreshHint", "drfFill", "drfText", draftHideTimer); }

async function loadDashboard(keepPage) {
  if (!keepPage) dashState.page = 1;
  try {
    const r = await fetch("/api/dashboard?" + dashParams());
    const d = await r.json();
    dashData = d;
    renderDashHeader(d);
    renderKpis(d.stats || {}, d.all_total || 0);
    renderFilterChips();
    renderCharts(d.rows || []);
    renderDashTable(d.rows || []);
    renderSrcInfo(d);
    const rs = d.refresh || {};
    if (dashJustRefreshed) {
      dashJustRefreshed = false;
      showDashStatus("刷新完成，共 " + (rs.count || 0) + " 条", "ok", 6000);
    } else if (rs.status === "running") {
      showDashStatus(refreshBarHTML(rs.pct, rs.progress), "refreshing");
      setRefreshBar(rs.pct, rs.progress);
    } else if (rs.status === "error") {
      showDashStatus("上次刷新失败：" + esc(rs.error), "err", 8000);
    } else {
      hideDashStatus();
    }
  } catch (e) {
    $("dashTable").innerHTML = '<div class="dash-empty"><span class="em">⚠️</span>加载失败：' + esc(e.message) + "</div>";
  }
}

function renderDashHeader(d) {
  $("dashCount").innerHTML = "显示 <b>" + (d.total || 0) + "</b> / 共 <b>" + (d.all_total || 0) + "</b> 条";
  const snap = d.generated_at ? "快照 " + d.generated_at.slice(0, 10) : "快照 · 暂无";
  $("dashSnap").textContent = snap;
  $("dashSnap").classList.toggle("ok", !!d.generated_at);
}

function renderSrcInfo(d) {
  const gen = d.generated_at ? d.generated_at.replace("T", " ").slice(0, 16) : "无快照";
  $("dashSrcLine").innerHTML = "快照文件：<b>" + esc(baseName(d.source_file)) + "</b><br>抓取时间：" + esc(gen);
  const feedback = d.feedback_refresh || {};
  const statusNames = {done: "完成", error: "失败", running: "进行中", stopped: "已停止", interrupted: "上次中断"};
  const rows = (feedback.history || []).slice(0, 7);
  if (rows.length) {
    $("dashSrcLine").innerHTML += '<details style="margin-top:8px"><summary>最近反馈更新节点</summary>'
      + rows.map((node) => '<p>' + esc((node.observed_at || node.finished_at || node.started_at || "").replace("T", " ").slice(0, 16))
        + " · " + (node.source === "automation" ? "每日自动" : "手动") + " · "
        + esc(statusNames[node.status] || node.status)
        + (node.status === "done" ? " · " + fmtNum(node.count || 0) + " 篇" : " · " + esc(node.message || "")) + '</p>').join("")
      + '</details>';
  }
}

function kpiCard(label, value, sub, barPct) {
  let bar = "";
  if (barPct !== undefined) {
    const p = Math.min(100, Math.max(0, barPct));
    bar = '<div class="kpi-bar"><i style="width:' + p + '%"></i></div>';
  }
  return '<div class="kpi-card"><div class="kpi-label">' + esc(label) + '</div><div class="kpi-value">' + value + '</div><div class="kpi-sub">' + esc(sub) + '</div>' + bar + "</div>";
}

function renderKpis(st, allTotal) {
  const box = $("dashKpis");
  const sum = $("dashSummary");
  if (!st || !st.total) {
    box.innerHTML = kpiCard("当前结果", "0", "无匹配内容，调整左侧筛选试试");
    if (sum) sum.innerHTML = "";
    return;
  }
  // 互动率 = 赞同 / 阅读；篇均互动 = (赞+评+藏+喜) / 篇
  const likeRate = st.sum_reads ? (st.sum_likes * 100 / st.sum_reads) : 0;
  const engage = st.sum_likes + st.sum_comments + st.sum_collects + st.sum_favors;
  box.innerHTML =
    kpiCard("已发布", fmtNum(st.total) + '<span class="sub"> 篇</span>',
            "有赞 " + st.liked + " · 覆盖 " + st.liked_ratio + "%", st.liked_ratio) +
    kpiCard("阅读合计", fmtNum(st.sum_reads), "篇均 " + fmtNum(st.avg_reads)) +
    kpiCard("赞同合计", fmtNum(st.sum_likes), "篇均 " + fmtNum(st.avg_likes)) +
    kpiCard("评论合计", fmtNum(st.sum_comments),
            "藏 " + fmtNum(st.sum_collects) + " / 喜 " + fmtNum(st.sum_favors)) +
    kpiCard("赞同率", likeRate.toFixed(1) + "%", "赞同 ÷ 阅读", likeRate) +
    kpiCard("篇均互动", fmtNum(Math.round(engage / st.total)), "赞+评+藏+喜 / 篇");
  if (sum) {
    const dmin = (st.date_min || "").slice(0, 10), dmax = (st.date_max || "").slice(0, 10);
    sum.innerHTML =
      '<span><span class="k">统计口径</span>左侧筛选条件（清空即全量）</span>' +
      '<span><span class="k">数据窗口</span><b>' + esc(dmin || "—") + " ~ " + esc(dmax || "—") + "</b></span>" +
      '<span><span class="k">快照总量</span><b>' + fmtNum(allTotal || st.total) + "</b> 篇，本次纳入 <b>" + fmtNum(st.total) + "</b> 篇</span>";
  }
}

function activeFilterItems() {
  const items = [];
  if (dashState.q.trim()) {
    items.push({ key: "q", label: "关键词：" + dashState.q.trim(),
      clean: () => { dashState.q = ""; $("dashQ").value = ""; } });
  }
  if (dashState.start || dashState.end) {
    items.push({ key: "date", label: "时间：" + (dashState.start || "…") + " ~ " + (dashState.end || "…"),
      clean: () => { dashState.start = ""; dashState.end = ""; $("dashStart").value = ""; $("dashEnd").value = ""; syncQuickSel(); } });
  }
  if (dashState.minLikes > 0) {
    items.push({ key: "minLikes", label: "赞同 ≥ " + dashState.minLikes,
      clean: () => { dashState.minLikes = 0; $("dashMinLikes").value = "0"; } });
  }
  if (dashState.minReads > 0) {
    items.push({ key: "minReads", label: "阅读 ≥ " + dashState.minReads,
      clean: () => { dashState.minReads = 0; $("dashMinReads").value = "0"; } });
  }
  if (dashState.minComments > 0) {
    items.push({ key: "minComments", label: "评论 ≥ " + dashState.minComments,
      clean: () => { dashState.minComments = 0; $("dashMinComments").value = "0"; } });
  }
  if (dashState.sort !== "newest") {
    const meta = SORT_META[dashState.sort] || {};
    items.push({ key: "sort", label: "排序：" + (meta.label || dashState.sort),
      clean: () => { dashState.sort = "newest"; dashState.direction = "desc"; $("dashSort").value = "newest"; } });
  }
  return items;
}

function renderFilterChips() {
  const bar = $("dashFilterbar");
  const items = activeFilterItems();
  if (!items.length) { bar.className = "dash-filterbar"; bar.innerHTML = ""; return; }
  bar.className = "dash-filterbar show";
  let html = "";
  for (const it of items) {
    html += '<span class="f-chip">' + esc(it.label) + '<button data-key="' + it.key + '" title="移除条件">×</button></span>';
  }
  html += '<button class="f-btn" id="dashClearAll">清除全部条件</button>';
  bar.innerHTML = html;
  bar.querySelectorAll(".f-chip button").forEach((b) => b.addEventListener("click", () => {
    const it = items.find((x) => x.key === b.dataset.key);
    if (it) { it.clean(); loadDashboard(); }
  }));
  $("dashClearAll").addEventListener("click", () => {
    dashState.q = ""; dashState.start = ""; dashState.end = "";
    dashState.minLikes = 0; dashState.minReads = 0; dashState.minComments = 0;
    dashState.sort = "newest"; dashState.direction = "desc";
    $("dashQ").value = ""; $("dashStart").value = ""; $("dashEnd").value = "";
    $("dashMinLikes").value = "0"; $("dashMinReads").value = "0"; $("dashMinComments").value = "0";
    $("dashSort").value = "newest";
    syncQuickSel();
    loadDashboard();
  });
}

function renderDashTable(rows) {
  const total = rows.length;
  const pageSize = dashState.pageSize;
  const pages = Math.max(1, Math.ceil(total / pageSize));
  if (dashState.page > pages) dashState.page = pages;
  const start = (dashState.page - 1) * pageSize;
  const end = Math.min(start + pageSize, total);
  const pageRows = rows.slice(start, end);

  $("dashTableInfo").innerHTML = total
    ? "第 <b>" + (start + 1) + "-" + end + "</b> 条 / 共 <b>" + total + "</b> 条"
    : "无匹配内容";
  $("dashPageNo").textContent = dashState.page + "/" + pages;
  $("dashPrev").disabled = dashState.page <= 1;
  $("dashNext").disabled = dashState.page >= pages;

  const wrap = $("dashTable");
  if (!pageRows.length) {
    wrap.innerHTML = '<div class="dash-empty"><span class="em">🔍</span>无匹配内容，试试放宽筛选条件</div>';
    return;
  }
  const maxBy = (k) => Math.max(1, ...rows.map((r) => r[k] || 0));
  const maxLikes = maxBy("likes"), maxReads = maxBy("reads");
  const maxComments = maxBy("comments"), maxCollects = maxBy("collects"), maxFavors = maxBy("favors");
  const medals = {};
  [...rows].sort((a, b) => b.likes - a.likes).slice(0, 3).forEach((r, i) => {
    medals[r.aid] = ["🥇", "🥈", "🥉"][i];
  });

  let html = '<table class="dash-table"><thead><tr>'
    + "<th>标题</th><th>发布时间</th>"
    + '<th class="t-num">阅读</th><th class="t-num">赞同</th>'
    + '<th class="t-num">评论</th><th class="t-num">收藏</th><th class="t-num">喜欢</th>'
    + '<th class="t-num" title="发布后日均赞同（互动分=赞+3×评+2.5×藏+2×喜欢）">日均赞</th>'
    + "</tr></thead><tbody>";
  for (const r of pageRows) {
    html += "<tr>"
      + '<td class="t-title"><div class="t-title-line">'
      + (medals[r.aid] ? '<span class="t-medal">' + medals[r.aid] + "</span>" : "")
      + '<span class="title-text"><a href="' + esc(r.url) + '" target="_blank" rel="noopener" title="' + esc(r.title) + '">' + esc(r.title || "(无标题)") + "</a></span>"
      + (r.genre ? '<span class="genre-chip">' + esc(r.genre) + "</span>" : "")
      + "</div></td>"
      + '<td class="t-date">' + esc(r.publish_date || "-") + "</td>"
      + metricCell(r.reads, maxReads)
      + metricCell(r.likes, maxLikes, true)
      + metricCell(r.comments, maxComments)
      + metricCell(r.collects, maxCollects)
      + metricCell(r.favors, maxFavors)
      + '<td class="t-num"><span class="v">'
      + (r.likes_per_day == null ? "0.00" : r.likes_per_day.toFixed(2))
      + '</span><span class="rate-hint" title="日均互动 ' + (r.engagement_per_day || 0) + '">/天</span></td>'
      + "</tr>";
  }
  html += "</tbody></table>";
  wrap.innerHTML = html;
}

function metricCell(v, maxv, highlight) {
  const pct = maxv > 0 ? Math.min(100, Math.round((v / maxv) * 100)) : 0;
  const cls = highlight ? "cell-metric likes" : "cell-metric";
  return '<td class="t-num"><span class="' + cls + '"><span class="v">' + fmtNum(v || 0) + '</span><span class="b"><i style="width:' + pct + '%"></i></span></span></td>';
}

async function refreshDashboard() {
  const btns = [$("btnDashRefresh"), $("btnDashRefresh2")].filter(Boolean);
  btns.forEach((b) => (b.disabled = true));
  setRefreshBar(null, "正在后台抓取…（约 1-3 分钟，可离开此页）");
  showDashStatus(refreshBarHTML(null, "正在后台抓取最新内容…"), "refreshing");
  try {
    const r = await fetch("/api/dashboard/refresh", { method: "POST" });
    const d = await r.json();
    if (!d.ok) {
      setRefreshBar(null, d.message || "刷新未启动");
      showDashStatus(d.message || "刷新未启动", "err", 6000);
      return;
    }
    if (dashPollTimer) clearInterval(dashPollTimer);
    dashPollTimer = setInterval(async () => {
      try {
        const sr = await fetch("/api/dashboard/refresh/status");
        const s = await sr.json();
        if (s.status === "running") {
          const stage = s.progress || "正在抓取…";
          setRefreshBar(s.pct ?? null, stage);
          showDashStatus(refreshBarHTML(s.pct, stage), "refreshing");
        } else if (s.status === "done") {
          clearInterval(dashPollTimer); dashPollTimer = null;
          setRefreshBar(100, "刷新完成，共 " + (s.count || 0) + " 条", 8000);
          dashJustRefreshed = true;
          loadDashboard(true);
        } else if (["error", "stopped", "busy"].includes(s.status)) {
          clearInterval(dashPollTimer); dashPollTimer = null;
          // 登录态失效（need_login）：直接给可执行指引，别只说「刷新失败」
          const errText = s.need_login
            ? "知乎登录已失效：请点右上角「设置」重新登录知乎，再回来刷新"
            : ("刷新失败：" + (s.error || ""));
          setRefreshBar(null, errText);
          showDashStatus(esc(errText), "err", s.need_login ? 15000 : 8000);
          loadDashboard(true);
        }
      } catch (e) { /* ignore */ }
    }, 3000);
  } finally {
    btns.forEach((b) => (b.disabled = false));
  }
}

function resetDashboard() {
  dashState.q = ""; dashState.start = ""; dashState.end = "";
  dashState.minLikes = 0; dashState.minReads = 0; dashState.minComments = 0;
  dashState.sort = "newest"; dashState.direction = "desc";
  $("dashQ").value = ""; $("dashStart").value = ""; $("dashEnd").value = "";
  $("dashMinLikes").value = "0"; $("dashMinReads").value = "0"; $("dashMinComments").value = "0";
  $("dashSort").value = "newest";
  syncQuickSel();
  if (dashDebounce) clearTimeout(dashDebounce);
  loadDashboard();
}

function isoDate(d) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  return y + "-" + m + "-" + dd;
}
function rangeFor(from) {
  const now = new Date();
  if (from === "year") return { start: now.getFullYear() + "-01-01", end: isoDate(now) };
  if (from === "today-7") { const d = new Date(now); d.setDate(d.getDate() - 7); return { start: isoDate(d), end: isoDate(now) }; }
  if (from === "today-30") { const d = new Date(now); d.setDate(d.getDate() - 30); return { start: isoDate(d), end: isoDate(now) }; }
  return { start: "", end: "" };
}
function applyQuick(from) {
  const r = rangeFor(from);
  dashState.start = r.start; dashState.end = r.end;
  $("dashStart").value = r.start; $("dashEnd").value = r.end;
  syncQuickSel();
  loadDashboard();
}
function syncQuickSel() {
  document.querySelectorAll(".df-quick .chip-btn").forEach((b) => {
    const r = rangeFor(b.dataset.from);
    const active = b.dataset.from === "all"
      ? (!dashState.start && !dashState.end)
      : (r.start === dashState.start && r.end === dashState.end);
    b.classList.toggle("sel", active);
  });
}

/* ---------- 已发布内容看板：图表 ---------- */

const EC_TXT = "#dbe3f0", EC_MUTED = "#8a97b3", EC_BORDER = "#2b3550",
      EC_SPLIT = "#1f2740", EC_PALETTE =
        ["#6366f1", "#a78bfa", "#34d399", "#fbbf24", "#fb923c",
         "#f87171", "#60a5fa", "#f472b6"];
let ecCharts = {};

function ecInit(id) {
  if (typeof echarts === "undefined") return null;
  if (!ecCharts[id]) ecCharts[id] = echarts.init(document.getElementById(id));
  return ecCharts[id];
}
function ecBase() {
  return {
    color: EC_PALETTE,
    textStyle: { color: EC_TXT },
    tooltip: {
      backgroundColor: "#1a2130", borderColor: EC_BORDER,
      textStyle: { color: EC_TXT }, confine: true,
    },
  };
}

function applyDashView(view) {
  dashView = view === "detail" ? "detail" : "stats";
  try { localStorage.setItem("aqDashView", dashView); } catch (e) { /* 无痕模式忽略 */ }
  document.querySelectorAll("#dashViewSwitch .view-btn").forEach((b) => {
    const sel = b.dataset.view === dashView;
    b.classList.toggle("sel", sel);
    b.setAttribute("aria-selected", sel ? "true" : "false");
  });
  const stats = $("dashViewStats"), detail = $("dashViewDetail");
  if (stats) stats.hidden = dashView !== "stats";
  if (detail) detail.hidden = dashView !== "detail";
  // 统计视图的摘要条已含「总量/筛选口径」，标题栏那两颗 pill 会重复（明细视图保留，
  // 因为它与表格的「第 X-Y 条 / 共 N 条」口径一致）
  ["dashCount", "dashSnap"].forEach((id) => {
    const el = $(id);
    if (el) el.hidden = dashView === "stats";
  });
  // 容器在 hidden 状态下尺寸为 0：切换后必须让 echarts 重新量一次
  setTimeout(() => Object.values(ecCharts).forEach((c) => c && c.resize()), 30);
}

function _monthCounts(rows) {
  const map = {};
  rows.forEach((r) => {
    const m = (r.publish_date || "").slice(0, 7);
    if (m) map[m] = (map[m] || 0) + 1;
  });
  const keys = Object.keys(map).sort();
  return { labels: keys, values: keys.map((k) => map[k]) };
}

function _bucket(likes) {
  if (likes <= 0) return "0";
  if (likes <= 10) return "1-10";
  if (likes <= 50) return "11-50";
  if (likes <= 100) return "51-100";
  if (likes <= 500) return "101-500";
  return "500+";
}

function renderCharts(rows) {
  if (typeof echarts === "undefined") return;
  const emptyEl = $("dashChartsEmpty");
  if (!rows.length) {
    if (emptyEl) emptyEl.hidden = false;
    Object.keys(ecCharts).forEach((id) => { const c = ecCharts[id]; if (c) c.clear(); });
    return;
  }
  if (emptyEl) emptyEl.hidden = true;

  // 1) 发布量趋势（按月）
  const tr = _monthCounts(rows);
  ecInit("chartTrend").setOption({
    ...ecBase(), grid: { left: 40, right: 16, top: 22, bottom: 34 },
    tooltip: { ...ecBase().tooltip, trigger: "axis" },
    xAxis: { type: "category", data: tr.labels,
      axisLine: { lineStyle: { color: EC_BORDER } },
      axisLabel: { color: EC_MUTED, interval: Math.max(0, Math.ceil(tr.labels.length / 12) - 1) } },
    yAxis: { type: "value", axisLabel: { color: EC_MUTED },
      splitLine: { lineStyle: { color: EC_SPLIT } } },
    series: [{ type: "bar", data: tr.values, name: "发布数",
      barMaxWidth: 42,
      itemStyle: { borderRadius: [4, 4, 0, 0] } }],
  }, true);

  // 2) 互动分布（赞同分桶）
  const buckets = ["0", "1-10", "11-50", "51-100", "101-500", "500+"];
  const counts = buckets.map((b) => rows.filter((r) => _bucket(r.likes) === b).length);
  const peak = Math.max(...counts);            // 最高峰高亮，扫一眼就知道主区间
  ecInit("chartDist").setOption({
    ...ecBase(), grid: { left: 40, right: 16, top: 22, bottom: 34 },
    xAxis: { type: "category", data: buckets,
      axisLine: { lineStyle: { color: EC_BORDER } }, axisLabel: { color: EC_MUTED } },
    yAxis: { type: "value", axisLabel: { color: EC_MUTED },
      splitLine: { lineStyle: { color: EC_SPLIT } } },
    series: [{ type: "bar", name: "篇数", barMaxWidth: 42,
      data: counts.map((v) => ({
        value: v,
        itemStyle: {
          borderRadius: [4, 4, 0, 0],
          color: v === peak && peak > 0 ? "#a78bfa" : "#5b6796",
        },
      })) }],
  }, true);

  // 3) 互动转化漏斗（篇均）
  const n = Math.max(rows.length, 1);
  const avg = (k) => rows.reduce((s, r) => s + (r[k] || 0), 0) / n;
  ecInit("chartFunnel").setOption({
    ...ecBase(), tooltip: { ...ecBase().tooltip, formatter: "{b}: {c}" },
    series: [{ type: "funnel", left: "8%", width: "84%", top: 10, bottom: 10, gap: 2,
      minSize: "18%", maxSize: "96%", sort: "descending",
      // 标签放形状内 + 浅色分段：窄卡片下不会被容器边缘裁掉（原来「阅读 1013」被截断）
      label: { position: "inside", color: "#0f1424", fontWeight: 600, fontSize: 11,
               formatter: "{b} {c}" },
      itemStyle: { borderWidth: 0 },
      data: [
        { value: Math.round(avg("reads")), name: "阅读", itemStyle: { color: "#a5b4fc" } },
        { value: Math.round(avg("likes")), name: "赞同", itemStyle: { color: "#c4b5fd" } },
        { value: Math.round(avg("comments")), name: "评论", itemStyle: { color: "#6ee7b7" } },
        { value: Math.round(avg("collects")), name: "收藏", itemStyle: { color: "#fcd34d" } },
        { value: Math.round(avg("favors")), name: "喜欢", itemStyle: { color: "#fdba74" } },
      ] }],
  }, true);

  // 4) 阅读 · 赞同 散点
  const scatter = rows.slice(0, 600).map((r) => [r.reads, r.likes]);
  ecInit("chartScatter").setOption({
    ...ecBase(), grid: { left: 46, right: 20, top: 22, bottom: 40 },
    xAxis: { type: "value", name: "阅读", nameTextStyle: { color: EC_MUTED },
      axisLabel: { color: EC_MUTED }, splitLine: { lineStyle: { color: EC_SPLIT } } },
    yAxis: { type: "value", name: "赞同", nameTextStyle: { color: EC_MUTED },
      axisLabel: { color: EC_MUTED }, splitLine: { lineStyle: { color: EC_SPLIT } } },
    series: [{ type: "scatter", data: scatter, symbolSize: 6,
      itemStyle: { color: "rgba(99,102,241,0.65)" } }],
  }, true);

  // 5) Top 20（按赞同）
  const top = [...rows].sort((a, b) => b.likes - a.likes).slice(0, 20);
  const topLabels = top.map((r) => (r.title || "(无标题)").slice(0, 16));
  ecInit("chartTop").setOption({
    ...ecBase(), grid: { left: 156, right: 46, top: 8, bottom: 22 },
    tooltip: { ...ecBase().tooltip, trigger: "axis", axisPointer: { type: "shadow" } },
    xAxis: { type: "value", axisLabel: { color: EC_MUTED },
      splitLine: { lineStyle: { color: EC_SPLIT } } },
    yAxis: { type: "category", data: topLabels, inverse: true,
      axisLabel: { color: EC_TXT, fontSize: 11, width: 140, overflow: "truncate" },
      axisLine: { lineStyle: { color: EC_BORDER } } },
    series: [{ type: "bar", data: top.map((r) => r.likes),
      barMaxWidth: 22,
      itemStyle: { borderRadius: [0, 4, 4, 0] } }],
  }, true);

  // 6) 题材分布（后端已按标题 + 正文识别）
  const gmap = {};
  rows.forEach((r) => { const g = r.genre || "其他"; gmap[g] = (gmap[g] || 0) + 1; });
  const keys = Object.keys(gmap);
  // 题材种类多、卡片不高：图例竖排放右侧，扇区不再挂外标签（避免拥挤与被裁）
  ecInit("chartGenre").setOption({
    ...ecBase(), tooltip: { ...ecBase().tooltip, formatter: "{b}: {c} 篇 ({d}%)" },
    legend: { orient: "vertical", right: 4, top: "middle", itemWidth: 8, itemHeight: 8,
              itemGap: 6, textStyle: { color: EC_MUTED, fontSize: 11 } },
    series: [{ type: "pie", radius: ["46%", "70%"], center: ["34%", "50%"],
      avoidLabelOverlap: true, label: { show: false }, labelLine: { show: false },
      data: keys.map((k) => ({ name: k, value: gmap[k] })) }],
  }, true);

  // 视图刚切换/容器刚显示时尺寸可能为 0 → 统一重算一次
  Object.values(ecCharts).forEach((c) => c && c.resize());
}

/* ---------- 已发布内容：筛选待清理 / 删除 ---------- */
let clRows = [];
let _clArmPrune = false, _clArmDel = false;

function openClearModal() {
  if (!$("clBefore").value) {
    const d = new Date(); d.setMonth(d.getMonth() - 6);
    $("clBefore").value = d.toISOString().slice(0, 10);
  }
  _clArmPrune = _clArmDel = false;
  $("clPruneBtn").textContent = "移除出看板（本地）";
  $("clDeleteZhihuBtn").textContent = "从知乎删除（不可逆）";
  $("clList").innerHTML = '<div class="empty-note">设置条件后点「开始筛选」</div>';
  $("clCount").textContent = ""; $("clStatus").textContent = "";
  updateClButtons();
  $("dashClearMask").classList.add("show");
}

function clReset() {
  $("clBefore").value = ""; $("clLikes").value = 5; $("clReads").value = 100;
  $("clComments").value = 1; $("clCollects").value = 0; $("clFavors").value = 0;
  openClearModal();
}

async function runClFilter() {
  const p = new URLSearchParams({
    before: $("clBefore").value,
    max_likes: $("clLikes").value || 0,
    max_reads: $("clReads").value || 0,
    max_comments: $("clComments").value || 0,
    max_collects: $("clCollects").value || 0,
    max_favors: $("clFavors").value || 0,
  });
  _clArmPrune = _clArmDel = false;
  $("clList").innerHTML = '<div class="empty-note">筛选中…</div>';
  try {
    const r = await fetch("/api/dashboard/poor?" + p.toString());
    const d = await r.json();
    clRows = d.rows || [];
    renderClList();
    $("clCount").textContent = "共 " + d.count + " 条（全部 " + d.all_total + "）";
  } catch (e) {
    $("clList").innerHTML = '<div class="empty-note">筛选失败：' + esc(e.message) + "</div>";
  }
}

function renderClList() {
  const box = $("clList");
  if (!clRows.length) {
    box.innerHTML = '<div class="empty-note">无匹配内容，试试调低阈值/放宽范围</div>';
    updateClButtons(); return;
  }
  box.innerHTML = clRows.map((r) =>
    '<div class="cl-item"><label><input type="checkbox" class="cl-check" value="' + esc(r.aid) + '">'
    + '<span class="ct" title="' + esc(r.title) + '">' + esc(r.title) + "</span>"
    + (r.genre ? '<span class="genre-chip">' + esc(r.genre) + "</span>" : "")
    + "</label>"
    + '<span class="cm">' + esc(r.publish_date) + " · 赞" + fmtNum(r.likes) + " · 读" + fmtNum(r.reads) + " · 评" + fmtNum(r.comments) + "</span></div>"
  ).join("");
  box.querySelectorAll(".cl-check").forEach((cb) => cb.addEventListener("change", updateClButtons));
  updateClButtons();
}

function selectedAids() {
  return Array.from(document.querySelectorAll(".cl-check"))
    .filter((c) => c.checked).map((c) => c.value);
}
function setAll(v) {
  document.querySelectorAll(".cl-check").forEach((c) => (c.checked = v));
  updateClButtons();
}
function updateClButtons() {
  const n = selectedAids().length;
  $("clPruneBtn").disabled = n === 0;
  $("clDeleteZhihuBtn").disabled = n === 0;
  $("clStatus").textContent = n ? "已选 " + n + " 条" : "";
}

async function clPrune() {
  const aids = selectedAids();
  if (!aids.length) return;
  if (!_clArmPrune) {
    _clArmPrune = true; _clArmDel = false;
    $("clPruneBtn").textContent = "再点一次确认移除 " + aids.length + " 篇";
    $("clDeleteZhihuBtn").textContent = "从知乎删除（不可逆）";
    $("clStatus").textContent = "将从看板移除 " + aids.length + " 篇（仅本地，可重新刷新恢复）";
    return;
  }
  try {
    const r = await fetch("/api/dashboard/prune", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ aids }) });
    const d = await r.json();
    $("clStatus").textContent = "已移除 " + d.removed + " 条";
    $("dashClearMask").classList.remove("show");
    loadDashboard();
  } catch (e) { $("clStatus").textContent = "移除失败：" + e.message; }
}

async function clDeleteZhihu() {
  const aids = selectedAids();
  if (!aids.length) return;
  if (!_clArmDel) {
    _clArmDel = true; _clArmPrune = false;
    $("clDeleteZhihuBtn").textContent = "再点一次确认删除 " + aids.length + " 篇";
    $("clPruneBtn").textContent = "移除出看板（本地）";
    $("clStatus").textContent = "⚠ 将从知乎删除 " + aids.length + " 篇，不可恢复！";
    return;
  }
  const r = await fetch("/api/dashboard/delete-zhihu", { method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ aids }) });
  const d = await r.json();
  if (!d.ok) { $("clStatus").textContent = d.message || "未启动"; return; }
  $("clStatus").textContent = "删除中…"; _clArmDel = false;
  $("clDeleteZhihuBtn").textContent = "从知乎删除（不可逆）";
  const poll = setInterval(async () => {
    try {
      const sr = await fetch("/api/dashboard/delete-zhihu/status");
      const s = await sr.json();
      $("clStatus").textContent = s.status === "running"
        ? "删除中：" + s.progress : (s.status === "done"
          ? ("已删除 " + s.deleted + "/" + s.count + " 条"
           + (s.removed ? "，本地看板同步移除 " + s.removed + " 条" : ""))
        : (s.need_login
           ? "知乎登录已失效：请到「设置」重新登录知乎"
           : "删除失败：" + s.error));
      if (s.status === "done" || s.status === "error") { clearInterval(poll); loadDashboard(); }
    } catch (e) { /* ignore */ }
  }, 3000);
}

/* ---------- 草稿箱素材管理 ---------- */

let draftState = { q: "", start: "", end: "", minChars: 0, maxChars: 0, sort: "updated" };
let draftData = { rows: [], total: 0, all_total: 0, stats: {} };
let draftSel = new Set();
let draftDebounce = null;
let draftPollTimer = null;
// 进度条隐藏计时器使用共享的 draftHideTimer 对象（见上方仪表盘区域）

function draftParams() {
  const p = new URLSearchParams();
  p.set("q", draftState.q.trim());
  p.set("start", draftState.start);
  p.set("end", draftState.end);
  p.set("min_chars", draftState.minChars || 0);
  p.set("max_chars", draftState.maxChars || 0);
  p.set("sort", draftState.sort);
  p.set("direction", "desc");
  return p.toString();
}

async function loadDrafts() {
  try {
    const r = await fetch("/api/drafts?" + draftParams());
    const d = await r.json();
    draftData = d;
    renderDraftHeader(d);
    renderDraftKpis(d.stats || {});
    renderDraftChips();
    renderDraftList();
    renderDraftSrc(d);
    const rs = d.refresh || {};
    if (rs.status === "running") {
      showDraftStatus('<span class="spin"></span>刷新中：' + esc(rs.progress || "…"), "refreshing");
      setDrfBar(rs.pct, rs.progress);
    } else if (rs.status === "error") {
      showDraftStatus("上次刷新失败：" + esc(rs.error), "err", 8000);
    } else if (rs.status === "done") {
      hideDraftStatus();
    }
    // refresh/delete 完成提示由各自流程的 showDraftStatus 负责保留并自动隐藏
  } catch (e) {
    $("draftList").innerHTML = '<div class="dft-empty">⚠️ 加载失败：' + esc(e.message) + "</div>";
  }
}

function renderDraftHeader(d) {
  $("draftCount").innerHTML = "显示 <b>" + (d.total || 0) + "</b> / 共 <b>" + (d.all_total || 0) + "</b> 个";
  const gen = d.generated_at ? d.generated_at.slice(0, 10) : "";
  $("draftSnap").textContent = gen ? "快照 " + gen : "快照 · 暂无";
  $("draftSnap").classList.toggle("ok", !!gen);
}

function renderDraftSrc(d) {
  const gen = d.generated_at ? d.generated_at.replace("T", " ").slice(0, 16) : "无快照";
  $("draftSrcLine").innerHTML = "快照文件：<b>" + esc(baseName(d.source_file)) + "</b><br>抓取时间：" + esc(gen);
}

function dtkpi(label, value, sub) {
  return '<div class="kpi-card"><div class="kpi-label">' + esc(label) + '</div><div class="kpi-value">' + value + '</div><div class="kpi-sub">' + esc(sub) + '</div></div>';
}

function renderDraftKpis(st) {
  const box = $("draftKpis");
  if (!st || !st.total) {
    box.innerHTML = dtkpi("草稿数", "0", "还未抓取草稿");
    return;
  }
  const lo = (st.date_min || "").slice(0, 7);
  const hi = (st.date_max || "").slice(0, 7);
  box.innerHTML =
    dtkpi("草稿数", fmtNum(st.total), "快照共 " + fmtNum(draftData.all_total) + " 个") +
    dtkpi("总字数", fmtNum(st.sum_chars), "") +
    dtkpi("平均字数", fmtNum(st.avg_chars), "") +
    dtkpi("更新范围", (lo && hi) ? lo + " ~ " + hi : "—", "最早 ~ 最近");
}

function draftFilterItems() {
  const items = [];
  if (draftState.q.trim()) {
    items.push({ key: "q", label: "关键词：" + draftState.q.trim(),
      clean: () => { draftState.q = ""; $("draftQ").value = ""; } });
  }
  if (draftState.start || draftState.end) {
    items.push({ key: "date", label: "时间：" + (draftState.start || "…") + " ~ " + (draftState.end || "…"),
      clean: () => { draftState.start = ""; draftState.end = ""; $("draftStart").value = ""; $("draftEnd").value = ""; syncDraftQuick(); } });
  }
  if (draftState.minChars > 0) {
    items.push({ key: "minC", label: "字数 ≥ " + draftState.minChars,
      clean: () => { draftState.minChars = 0; $("draftMinChars").value = "0"; } });
  }
  if (draftState.maxChars > 0) {
    items.push({ key: "maxC", label: "字数 ≤ " + draftState.maxChars,
      clean: () => { draftState.maxChars = 0; $("draftMaxChars").value = "0"; } });
  }
  if (draftState.sort !== "updated") {
    items.push({ key: "sort", label: "排序：字数最多",
      clean: () => { draftState.sort = "updated"; $("draftSort").value = "updated"; } });
  }
  return items;
}

function renderDraftChips() {
  const bar = $("draftFilterbar");
  const items = draftFilterItems();
  if (!items.length) { bar.className = "dash-filterbar"; bar.innerHTML = ""; return; }
  bar.className = "dash-filterbar show";
  let html = "";
  for (const it of items) {
    html += '<span class="f-chip">' + esc(it.label) + '<button data-key="' + it.key + '" title="移除条件">×</button></span>';
  }
  html += '<button class="f-btn" id="draftClearAll">清除全部条件</button>';
  bar.innerHTML = html;
  bar.querySelectorAll(".f-chip button").forEach((b) => b.addEventListener("click", () => {
    const it = items.find((x) => x.key === b.dataset.key);
    if (it) { it.clean(); loadDrafts(); }
  }));
  $("draftClearAll").addEventListener("click", resetDrafts);
}

function renderDraftList() {
  const rows = draftData.rows || [];
  const wrap = $("draftList");
  $("draftTableInfo").innerHTML = "共 <b>" + rows.length + "</b> 个草稿";
  if (!rows.length) {
    wrap.innerHTML = '<div class="dft-empty">🔍 无匹配草稿，调整筛选或先「从知乎刷新草稿箱」</div>';
    updateDraftSelAll();
    return;
  }
  let html = "";
  for (const r of rows) {
    const cb = draftSel.has(r.qid) ? " checked" : "";
    html += '<div class="dft-row' + (draftSel.has(r.qid) ? " sel" : "") + '" data-qid="' + esc(r.qid) + '">'
      + '<input type="checkbox" class="cb" data-qid="' + esc(r.qid) + '"' + cb + '>'
      + '<div class="dft-main"><div class="dft-title" title="点击在浏览器中打开知乎编辑页">' + esc(r.title || "(无标题)") + '</div>'
      + '<div class="dft-excerpt">' + esc((r.content || "").slice(0, 90)) + '</div></div>'
      + '<div class="dft-meta"><span>' + esc(r.updated_date || "-") + "</span><span class='chars'>" + fmtNum(r.chars) + " 字</span>"
      + '<button class="dft-view" type="button" title="查看本地全文">详情</button></div>'
      + "</div>";
  }
  wrap.innerHTML = html;
  updateDraftSelAll();
}

function onDraftListClick(e) {
  const row = e.target.closest(".dft-row");
  if (!row) return;
  const qid = row.dataset.qid;
  if (e.target.classList.contains("cb")) {
    toggleDraftSel(qid, e.target.checked);
    return;
  }
  const r = (draftData.rows || []).find((x) => x.qid === qid);
  if (!r) return;
  if (e.target.closest(".dft-view")) {
    openDraftView(r);
    return;
  }
  // 点击条目 → 在浏览器新标签打开知乎对应草稿编辑页
  if (r.url) {
    window.open(r.url, "_blank");
  }
}

function toggleDraftSel(qid, on) {
  if (on) draftSel.add(qid); else draftSel.delete(qid);
  const row = document.querySelector('.dft-row[data-qid="' + CSS.escape(qid) + '"]');
  if (row) row.classList.toggle("sel", on);
  updateDraftSelAll();
}

function selectedDraftQids() { return Array.from(draftSel); }

function updateDraftSelAll() {
  const n = selectedDraftQids().length;
  $("draftSelStatus").textContent = n ? "已选 " + n + " 个" : "";
  $("btnDraftsDelete").disabled = n === 0;
  const totalRows = document.querySelectorAll("#draftList .dft-row").length;
  const checked = document.querySelectorAll("#draftList .cb:checked").length;
  $("draftSelAll").checked = totalRows > 0 && checked === totalRows;
}

function openDraftView(r) {
  $("draftViewTitle").textContent = r.title || "(无标题)";
  const head = ((r.updated_date ? "更新于 " + r.updated_date : "") + (r.chars ? " · " + r.chars + " 字" : ""));
  $("draftViewBody").textContent = (head ? head + "\n\n" : "") + (r.content || "(无正文)");
  $("draftViewMask").classList.add("show");
}

function closeDraftView() {
  $("draftViewMask").classList.remove("show");
}

async function refreshDrafts() {
  const btns = [$("btnDraftsRefresh"), $("btnDraftsRefresh2")].filter(Boolean);
  btns.forEach((b) => (b.disabled = true));
  setDrfBar(null, "正在后台抓取草稿箱…（约 1-3 分钟）");
  showDraftStatus('<span class="spin"></span>正在后台抓取草稿箱…', "refreshing");
  try {
    const r = await fetch("/api/drafts/refresh", { method: "POST" });
    const d = await r.json();
    if (!d.ok) {
      setDrfBar(null, d.message || "刷新未启动");
      showDraftStatus(d.message || "刷新未启动", "err", 6000);
      return;
    }
    if (draftPollTimer) clearInterval(draftPollTimer);
    draftPollTimer = setInterval(async () => {
      try {
        const sr = await fetch("/api/drafts/refresh/status");
        const s = await sr.json();
        if (s.status === "running") {
          const stage = s.progress || "正在抓取…";
          setDrfBar(s.pct ?? null, stage);
          showDraftStatus(refreshBarHTML(s.pct, stage), "refreshing");
        } else if (s.status === "done") {
          clearInterval(draftPollTimer); draftPollTimer = null;
          setDrfBar(100, "刷新完成，共 " + (s.count || 0) + " 个", 8000);
          draftSel.clear();
          loadDrafts();
          showDraftStatus("刷新完成，共 " + (s.count || 0) + " 个草稿", "ok", 6000);
        } else if (s.status === "error") {
          clearInterval(draftPollTimer); draftPollTimer = null;
          const errText = s.need_login
            ? "知乎登录已失效：请点右上角「设置」重新登录知乎，再回来刷新"
            : ("刷新失败：" + (s.error || ""));
          setDrfBar(null, errText);
          showDraftStatus(esc(errText), "err", s.need_login ? 15000 : 8000);
          loadDrafts(true);
        }
      } catch (e) { /* ignore */ }
    }, 3000);
  } finally {
    btns.forEach((b) => (b.disabled = false));
  }
}

function syncDraftQuick() {
  document.querySelectorAll("#pane-drafts .df-quick .chip-btn").forEach((b) => {
    const r = rangeFor(b.dataset.from);
    const active = b.dataset.from === "all"
      ? (!draftState.start && !draftState.end)
      : (r.start === draftState.start && r.end === draftState.end);
    b.classList.toggle("sel", active);
  });
}

function applyDraftQuick(from) {
  const r = rangeFor(from);
  draftState.start = r.start;
  draftState.end = r.end;
  $("draftStart").value = r.start;
  $("draftEnd").value = r.end;
  syncDraftQuick();
  loadDrafts();
}

function resetDrafts() {
  draftState = { q: "", start: "", end: "", minChars: 0, maxChars: 0, sort: "updated" };
  $("draftQ").value = ""; $("draftStart").value = ""; $("draftEnd").value = "";
  $("draftMinChars").value = "0"; $("draftMaxChars").value = "0"; $("draftSort").value = "updated";
  syncDraftQuick();
  if (draftDebounce) clearTimeout(draftDebounce);
  loadDrafts();
}

async function draftsDeleteSelected() {
  const qids = selectedDraftQids();
  if (!qids.length) return;
  if (!confirm("确认从知乎草稿箱删除 " + qids.length + " 个草稿？\n此操作不可恢复！")) return;
  try {
    const r = await fetch("/api/drafts/delete", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ qids }) });
    const d = await r.json();
    if (!d.ok) { showDraftStatus(d.message || "删除未启动", "err", 8000); return; }
    showDraftStatus('<span class="spin"></span>删除中…', "refreshing");
    if (draftPollTimer) clearInterval(draftPollTimer);
    draftPollTimer = setInterval(async () => {
      try {
        const sr = await fetch("/api/drafts/delete/status");
        const s = await sr.json();
        if (s.status === "running") {
          showDraftStatus('<span class="spin"></span>' + esc(s.progress || "删除中…"), "refreshing");
        } else if (s.status === "done") {
          clearInterval(draftPollTimer); draftPollTimer = null;
          showDraftStatus(s.progress || ("已删除 " + (s.deleted || 0) + " 个"), "ok", 8000);
          draftSel.clear();
          loadDrafts();
        } else if (s.status === "error") {
          clearInterval(draftPollTimer); draftPollTimer = null;
          showDraftStatus("删除失败：" + esc(s.error), "err", 8000);
          loadDrafts();
        }
      } catch (e) { /* ignore */ }
    }, 3000);
  } catch (e) {
    showDraftStatus("删除请求失败：" + esc(e.message), "err", 8000);
  }
}

/* ---------- 文风提炼 ---------- */

const profileSourceSel = $("profileSourceSel");
const btnProfile = $("btnProfile");
const btnGeneralProfile = $("btnGeneralProfile");

async function loadProfileSources() {
  try {
    const r = await fetch("/api/profile-sources");
    const data = await r.json();
    const hint = $("profileLibHint");
    if (!data.authors.length) {
      profileSourceSel.innerHTML = '<option value="">（采集库为空）</option>';
      if (hint) hint.textContent = '采集库为空，请先在上方「故事采集」添加样本';
      return;
    }
    const total = data.authors.reduce((s, a) => s + (a.records || 0), 0);
    if (hint) hint.textContent = `采集库现有 ${data.authors.length} 位作者、共 ${total} 篇样本`;
    profileSourceSel.innerHTML = "";
    data.authors.forEach((a) => {
      const opt = document.createElement("option");
      opt.value = a.name;
      opt.textContent = `${a.name}（${a.records} 条记录）`;
      profileSourceSel.appendChild(opt);
    });
    profileSourceSel.disabled = false;
    btnProfile.disabled = false;
  } catch (e) { /* ignore */ }
}

function runProfileMode(mode, author) {
  const body = { mode };
  if (author) body.author = author;
  $("logBox").innerHTML = "";
  genChars = 0;
  formatScore = null;
  fetch("/api/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }).then((r) => {
    if (!r.ok) {
      return r.json().catch(() => ({})).then((err) => {
        addLog("启动失败：" + (err.detail || r.status), "error");
        return null;
      });
    }
    connectSSE();
    return null;
  }).catch((e) => addLog("无法连接服务：" + e, "error"));
}

btnProfile.addEventListener("click", () => {
  if (profileSourceSel.disabled || !profileSourceSel.value) return;
  runProfileMode("profile", profileSourceSel.value);
});

btnGeneralProfile.addEventListener("click", () => {
  runProfileMode("general_profile");
});

/* ---------- 故事采集 ---------- */

const btnCollect = $("btnCollect");

function runCollect() {
  const url = $("collectUrl").value.trim();
  if (!url) {
    alert("请输入作者回答列表 URL（形如 https://www.zhihu.com/people/xxx/answers）");
    return;
  }
  if (!/^https?:\/\//.test(url)) {
    alert("URL 须以 http(s):// 开头");
    return;
  }
  const count = parseInt($("collectCount").value, 10) || 10;
  const body = {
    mode: "collect",
    url,
    count: Math.min(500, Math.max(1, count)),
  };
  $("logBox").innerHTML = "";
  genChars = 0;
  formatScore = null;
  btnCollect.disabled = true;
  btnCollect.textContent = "采集中…";
  fetch("/api/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }).then((r) => {
    if (!r.ok) {
      return r.json().catch(() => ({})).then((err) => {
        addLog("启动失败：" + (err.detail || r.status), "error");
        return null;
      });
    }
    connectSSE();
    return null;
  }).catch((e) => addLog("无法连接服务：" + e, "error"))
    .finally(() => {
      btnCollect.disabled = false;
      btnCollect.textContent = "开始采集";
    });
}

btnCollect.addEventListener("click", runCollect);

/* ---------- 采集库管理 ---------- */

const libMask = $("libMask");
const libBody = $("libBody");
let libAuthors = [];

function escAttr(s) {
  return String(s ?? "").replace(/"/g, "&quot;");
}

async function loadStoryLib() {
  try {
    const r = await fetch("/api/storylib");
    const data = await r.json();
    libAuthors = data.authors || [];
    renderStoryLib();
  } catch (e) {
    libBody.innerHTML = '<div class="empty-note">采集库加载失败</div>';
  }
}

function renderStoryLib() {
  if (!libAuthors.length) {
    libBody.innerHTML = '<div class="empty-note">采集库为空（还没有采集过任何故事）</div>';
    return;
  }
  const total = libAuthors.reduce((n, a) => n + a.records, 0);
  let html = `<div class="slib-total" style="margin-bottom:10px">共 ${libAuthors.length} 位作者，${total} 条记录。删除后不可恢复。</div>`;
  libAuthors.forEach((a) => {
    const hp = a.has_profile
      ? `<div class="has-profile">⚠ 已有文风签名（data/authors/）——删除样本不会删签名，可另行处理</div>` : "";
    html += `
      <div class="slib-author" data-author="${escAttr(a.name)}">
        <div class="info">
          <div class="nm">${esc(a.name)}</div>
          <div class="dt">${a.records} 条记录${hp ? "" : ""}</div>
          ${hp}
        </div>
        <button class="btn-sm" data-act="toggle">展开</button>
        <button class="btn-sm" data-act="del">删除全部</button>
      </div>`;
  });
  libBody.innerHTML = html;
}

async function loadAuthorDetails(author) {
  try {
    const r = await fetch("/api/storylib?author=" + encodeURIComponent(author));
    return (await r.json()).records || [];
  } catch (e) { return []; }
}

libBody.addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const row = btn.closest(".slib-author");
  const author = row.dataset.author;
  const act = btn.dataset.act;

  if (act === "toggle") {
    const open = (btn.textContent === "收起");
    btn.textContent = open ? "展开" : "收起";
    const detail = row.querySelector(".slib-detail");
    if (open) { if (detail) detail.remove(); return; }
    const records = await loadAuthorDetails(author);
    const items = records.map((rec) => `
      <div class="slib-item" data-url="${escAttr(rec.answer_url)}">
        <span class="t">${esc(rec.title)}</span>
        <span class="m">${rec.chars} 字 · ${esc(rec.collected_at)}</span>
        <button class="btn-sm" data-act="delOne">删除</button>
      </div>`).join("");
    const d = document.createElement("div");
    d.className = "slib-detail";
    d.innerHTML = items || '<div class="empty-note">（无记录）</div>';
    row.appendChild(d);
    return;
  }

  if (act === "del") {
    const n = row.querySelector(".dt").textContent;
    if (!confirm(`删除作者「${author}」的全部采集记录？\n（${n}，不可恢复）`)) return;
    const r = await fetch("/api/storylib", {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ author }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      alert("删除失败：" + (err.detail || r.status));
      return;
    }
    loadStoryLib();
    loadProfileSources();
    return;
  }

  if (act === "delOne") {
    const url = btn.closest(".slib-item").dataset.url;
    const t = btn.closest(".slib-item").querySelector(".t").textContent;
    if (!confirm(`删除单条记录「${t}」？\n（不可恢复）`)) return;
    const r = await fetch("/api/storylib", {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      alert("删除失败：" + (err.detail || r.status));
      return;
    }
    // 刷新列表 + 重新展开该作者详情
    loadStoryLib();
    loadProfileSources();
    btn.closest(".slib-item").remove();
    const left = row.querySelectorAll(".slib-item").length;
    if (!left) { const d = row.querySelector(".slib-detail"); if (d) d.remove(); }
    return;
  }
});

$("btnManageLib").addEventListener("click", () => {
  libMask.classList.add("show");
  loadStoryLib();
});
$("libClose").addEventListener("click", () => libMask.classList.remove("show"));
libMask.addEventListener("click", (e) => {
  if (e.target === libMask) libMask.classList.remove("show");
});

/* ---------- 首启引导（Edge → API Key → 知乎登录） ---------- */

let setupNeeded = false;
let setupTimer = null;
let settingsPanelOpen = false;

async function fillSetupProviders() {
  try {
    const r = await fetch("/api/models");
    const data = await r.json();
    const sel = $("setupProviderSel");
    (data.providers || []).forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.name;
      opt.textContent = p.name;
      sel.appendChild(opt);
    });
    if (data.current) sel.value = data.current.provider;
  } catch (e) { /* 服务不可用时保持空 */ }
}

async function setModeChoice(mode) {
  try {
    const r = await fetch("/api/mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    });
    if (!r.ok) return;
    const data = await r.json();
    genMode = data.effective.mode;
    document.querySelectorAll('input[name="genMode"]').forEach((el) => {
      el.checked = (el.value === genMode);
    });
    loadConfig();
  } catch (e) { /* 旧服务无 /api/mode */ }
}

/* 用户手动点选的卡片（null=未点选，按后端状态取默认）。
   轮询每 2.5s 重算默认选中，用户点选后不得被覆盖——
   否则未配置 API 时刚点开的输入框会被轮询切走。 */
let cardUserPick = null;

/* 卡片选中状态：用户点选优先；否则默认选中已配置的一方；
   都未配置时默认 Web（免费）。 */
function selectModeCard(st) {
  const mcApi = $("mcApi"), mcWeb = $("mcWeb");
  if (cardUserPick === "api") {
    mcApi.classList.add("sel"); mcWeb.classList.remove("sel");
    return;
  }
  if (cardUserPick === "web") {
    mcWeb.classList.add("sel"); mcApi.classList.remove("sel");
    return;
  }
  mcApi.classList.toggle("sel", !!st.llm_configured && !st.web_llm_logged_in);
  mcWeb.classList.toggle("sel", !mcApi.classList.contains("sel"));
}

function renderModeCardState(st) {
  const mcApi = $("mcApi"), mcWeb = $("mcWeb");
  const checkError = st.web_llm_check_error;
  const webErr = $("webErr");
  webErr.textContent = "";
  mcApi.classList.toggle("done", !!st.llm_configured);
  mcApi.querySelector(".mc-d").textContent =
    st.llm_configured ? "✓ 已配置 API Key，可随时切换使用。" :
    "付费、响应快。DeepSeek 开放平台申请 API Key。";
  mcWeb.classList.toggle("done", !!st.web_llm_logged_in);
  const wd = st.web_driver || webDriverCurrent || "网页版大模型";
  const accountState = (st.web_account_status && st.web_account_status.status) || "unknown";
  const restricted = accountState === "restricted";
  const uncertain = accountState === "unknown" || accountState === "challenge" || accountState === "busy";
  mcWeb.querySelector(".mc-d").textContent = checkError
    ? "登录状态检测暂不可用，请稍后重试。"
    : (restricted ? "账号受到平台限制，请查看平台提示或申诉，也可切换其他网页版模型。" :
      (uncertain ? "登录状态暂无法确认，请点击对应模型的‘检查状态’。" :
      (st.web_llm_logged_in ? "✓ 已登录该网页版大模型，可直接使用。" :
      "免费。登录网页版大模型后由浏览器自动操作。")));
  if (restricted) {
    const b = $("btnWebLogin");
    b.disabled = true;
    b.textContent = "账号受限，查看平台提示或切换模型";
  } else if (st.login_running && st.login_kind === "deepseek") {
    const b = $("btnWebLogin");
    b.disabled = true;
    b.textContent = "登录引导中，请在弹出的 Edge 窗口完成…";
    webErr.textContent = checkError || "";
  } else {
    $("btnWebLogin").disabled = false;
    $("btnWebLogin").textContent = "打开 Edge 登录 " + wd;
  }
  if (st.login_error && st.login_kind === "deepseek") {
    webErr.textContent = "登录未完成：" + st.login_error;
  } else if (restricted) {
    webErr.textContent = "账号可能受到平台限制：请查看平台提示/申诉，或手动切换其他网页版模型。";
  } else if (checkError) {
    webErr.textContent = "登录状态检测暂不可用，请稍后重试。";
  }
}

async function loadSetupStatus() {
  try {
    const r = await fetch("/api/setup/status");
    const st = await r.json();
    setupCache = st;
    if (st.version) $("setupVersion").textContent = "v" + st.version;
    setupNeeded = !!st.setup_needed;
    if (!st.setup_needed && !manualGuideOpen) { hideSetupWizard(); return; }

    const edge = $("stepEdge");
    const mode = $("stepMode");
    const zhihu = $("stepZhihu");

    if (st.edge_ok) {
      edge.classList.add("done");
      edge.querySelector(".s-badge").textContent = "✓";
      $("stepEdgeDesc").textContent = "已检测到 Microsoft Edge。";
    } else {
      edge.classList.remove("done");
      edge.querySelector(".s-badge").textContent = "1";
      $("stepEdgeDesc").innerHTML =
        "未找到 Microsoft Edge。AutoQuill 需要 Edge 来操作知乎。<br>" +
        "请安装：<a href=\"https://www.microsoft.com/edge\" target=\"_blank\" rel=\"noopener\">microsoft.com/edge</a>，安装完成后点「重新检测」。";
    }
    edge.style.display = "";

    const modeDone = st.llm_configured || st.web_llm_logged_in;
    mode.classList.toggle("done", modeDone);
    mode.querySelector(".s-badge").textContent = modeDone ? "✓" : "2";
    mode.style.display = "";
    renderModeCardState(st);
    selectModeCard(st);

    if (st.zhihu_logged_in && st.zhihu_login_stale) {
      // ★ 2026-09-19：cookie 还在但服务端已不认（页面被重定向到登录页）——
      // 抓取/删除都会失败，这里直接提示重新登录，不再假装「已登录」
      zhihu.classList.remove("done");
      zhihu.querySelector(".s-badge").textContent = "3";
      zhihu.querySelector(".s-ctl").style.display = "";
      $("stepZhihuDesc").innerHTML =
        "⚠ 知乎登录态已失效（网页端已把会话登出）：请重新登录一次知乎，"
        + "否则看板/草稿箱刷新与发布都会失败。";
      $("btnZhihuLogin").disabled = false;
      $("btnZhihuLogin").textContent = "打开 Edge 重新登录知乎";
    } else if (st.zhihu_logged_in) {
      zhihu.classList.add("done");
      zhihu.querySelector(".s-badge").textContent = "✓";
      $("stepZhihuDesc").textContent = "已保存知乎登录态。";
      zhihu.querySelector(".s-ctl").style.display = "none";
    } else {
      zhihu.classList.remove("done");
      zhihu.querySelector(".s-badge").textContent = "3";
      zhihu.querySelector(".s-ctl").style.display = "";
      $("stepZhihuDesc").innerHTML =
        "用于采集素材与发布草稿。点击后弹出 Edge 窗口，扫码或短信登录即可，检测到登录会自动保存。";
      if (st.login_running && st.login_kind === "zhihu") {
        $("btnZhihuLogin").disabled = true;
        $("btnZhihuLogin").textContent = "登录引导中，请在弹出的 Edge 窗口完成…";
      } else {
        $("btnZhihuLogin").disabled = false;
        $("btnZhihuLogin").textContent = "打开 Edge 登录知乎";
      }
      if (st.login_error && st.login_kind === "zhihu") {
        $("zhihuErr").textContent = "登录未完成：" + st.login_error;
      }
    }
    zhihu.style.display = "";

    // An open settings dialog is a valid configuration surface.  Do not let
    // an in-flight setup refresh put the first-run mask above it.
    if (!settingsPanelOpen) $("setupMask").classList.add("show");
    const allDone = st.edge_ok && st.zhihu_logged_in
      && (st.llm_configured || st.web_llm_logged_in);
    // allDone 收尾只适用于首启引导；按需引导（manual）等用户点
    // 「进入控制台」关闭——用户可能整体配置完成但当前模式仍缺配置
    if (allDone && !manualGuideOpen) hideSetupWizard();
    return st;
  } catch (e) { /* 旧服务无 setup 端点 */ }
}

function hideSetupWizard() {
  manualGuideOpen = false;
  $("setupMask").classList.remove("show");
  if (setupTimer) { clearInterval(setupTimer); setupTimer = null; }
}

async function pollSetupStatus() {
  try {
    const st = await loadSetupStatus();
    if (st && st.setup_needed) {
      if (!st.login_running) {
        $("btnZhihuLogin").disabled = false;
        $("btnZhihuLogin").textContent = "打开 Edge 登录知乎";
      }
    } else if (st && !st.setup_needed) {
      if (!manualGuideOpen) hideSetupWizard();  // 按需引导窗由用户关闭
    }
  } catch (e) { /* ignore */ }
}

/* ---------- 知乎账号（设置弹窗：检查登录态 / 重新登录） ----------
   2026-09-19：此前只有首启引导里能登录知乎，装好之后找不到入口；而且
   「有 cookie」被当成「已登录」，服务端把会话登出后一路绿灯直到抓取失败。
   这里给常驻入口：真实检查 + 重新登录。 */
function setZhihuLoginState(text, kind) {
  const el = $("zhihuLoginState");
  if (!el) return;
  el.textContent = text;
  el.style.color = kind === "ok" ? "var(--ok, #2ecc71)"
    : kind === "err" ? "var(--err, #e74c3c)" : "var(--muted, #888)";
}

async function refreshZhihuLoginState() {
  setZhihuLoginState("检测中…", "");
  try {
    const r = await fetch("/api/setup/status");
    const st = await r.json();
    if (!st.zhihu_logged_in) {
      setZhihuLoginState("未登录（点右侧「重新登录知乎」）", "err");
    } else if (st.zhihu_login_stale) {
      setZhihuLoginState("⚠ 登录态已失效（需重新登录）", "err");
    } else {
      setZhihuLoginState("已保存登录态（可点「检查登录状态」实测）", "ok");
    }
  } catch (e) {
    setZhihuLoginState("状态读取失败", "err");
  }
}

async function checkZhihuLogin() {
  const btn = $("btnZhihuCheck");
  btn.disabled = true;
  setZhihuLoginState("正在打开知乎确认登录态…", "");
  try {
    const r = await fetch("/api/setup/zhihu-check", { method: "POST" });
    const d = await r.json();
    if (!d.ok) { setZhihuLoginState(d.message || "检查未执行", "err"); return; }
    setZhihuLoginState(d.logged_in
      ? ("✓ 登录态有效（" + (d.detail || "") + "）")
      : ("✗ " + (d.detail || "登录态失效") + "，请点「重新登录知乎」"),
      d.logged_in ? "ok" : "err");
  } catch (e) {
    setZhihuLoginState("检查请求失败：" + e.message, "err");
  } finally {
    btn.disabled = false;
  }
}

async function reloginZhihu() {
  const btn = $("btnZhihuRelogin");
  btn.disabled = true;
  try {
    const r = await fetch("/api/setup/zhihu-login", { method: "POST" });
    const d = await r.json();
    if (!d.ok) { setZhihuLoginState(d.detail || d.message || "无法启动登录", "err"); return; }
    setZhihuLoginState("请在弹出的 Edge 窗口完成登录…", "");
    const timer = setInterval(async () => {
      try {
        const sr = await fetch("/api/setup/status");
        const st = await sr.json();
        if (st.login_running) return;
        clearInterval(timer);
        btn.disabled = false;
        if (st.zhihu_login_stale) {
          setZhihuLoginState("登录未完成：" + (st.zhihu_login_stale_reason || ""), "err");
        } else {
          setZhihuLoginState("✓ 已登录（正在实测确认…）", "ok");
          checkZhihuLogin();
        }
      } catch (e) { /* 继续轮询 */ }
    }, 3000);
  } catch (e) {
    btn.disabled = false;
    setZhihuLoginState("登录请求失败：" + e.message, "err");
  }
}

$("btnZhihuCheck") && $("btnZhihuCheck").addEventListener("click", checkZhihuLogin);
$("btnZhihuRelogin") && $("btnZhihuRelogin").addEventListener("click", reloginZhihu);

function openSettingsPanel() {
  hideSetupWizard();
  settingsPanelOpen = true;
  $("settingsMask").classList.add("show");
  loadConfig(); loadMode(); loadBrowserMode();
  loadAuthors(); loadQuestionSource();
  loadLauncherSettings();
  refreshZhihuLoginState();
}

$("btnSetup").addEventListener("click", openSettingsPanel);
$("btnOpenSettingsModels").addEventListener("click", openSettingsPanel);

$("settingsClose").addEventListener("click", () => {
  settingsPanelOpen = false;
  $("settingsMask").classList.remove("show");
});
$("settingsMask").addEventListener("click", (e) => {
  if (e.target === $("settingsMask")) {
    settingsPanelOpen = false;
    $("settingsMask").classList.remove("show");
  }
});

$("btnSetupFinish").addEventListener("click", hideSetupWizard);

$("mcApi").addEventListener("click", () => {
  cardUserPick = "api";
  selectModeCard(setupCache || {});
  if (!$("setupApiKey").value && !$("mcApi").classList.contains("done")) {
    $("setupApiKey").focus();
  }
});
$("mcWeb").addEventListener("click", () => {
  cardUserPick = "web";
  selectModeCard(setupCache || {});
  if (!$("mcWeb").classList.contains("done")) {
    $("btnWebLogin").focus();
  }
});

/* ---------- 检查更新 ---------- */

/** 解析接口响应：服务端异常时返回的是纯文本（不是 JSON），不能直接 r.json()。
 *  ★ 2026-10-01 实测：apply 接口 500 时界面弹出
 *    「Unexpected token 'I', "Internal S"... is not valid JSON」——
 *    用户完全看不懂。这里统一转成人话。 */
async function readApiJson(r) {
  const text = await r.text();
  try {
    return JSON.parse(text);
  } catch (e) {
    if (!r.ok) {
      throw new Error("服务端返回 " + r.status + "（内部错误）；"
        + "请查看日志 %APPDATA%\\AutoQuill\\logs\\launcher.log");
    }
    throw new Error("服务端返回格式异常：" + String(text).slice(0, 120));
  }
}

async function checkUpdate() {
  const btn = $("btnUpdate");
  if (btn.disabled) return;
  if (btn.dataset.staged === "1") { applyUpdate(); return; }
  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = "检查中…";
  try {
    const r = await fetch("/api/update/check");
    const d = await readApiJson(r);
    if (d.error) {
      btn.textContent = orig;
      // 失败也要给出路：说清原因 + 上次已知结果 + 一键打开发布页
      let msg = "检查更新失败：" + d.error;
      if (d.last_latest) {
        msg += "\n\n上次成功检查到的最新版本：" + d.last_latest
          + (d.last_has_update ? "（比当前新，可以先手动下载）" : "（当时已是最新）");
      }
      msg += "\n\n点「确定」打开发布页，可手动查看/下载最新版。";
      if (confirm(msg)) window.open(d.url, "_blank");
      return;
    }
    if (d.has_update) {
      showAvailableUpdate(d);
      // 一键更新：确认后自动下载 → 校验 → 换装 → 重启 → 清理（P1）
      if (confirm(`发现新版本 ${d.latest}（当前 ${d.current}）\n\n`
        + `点击「确定」自动完成升级：下载 → 校验 → 安装 → 重启，安装包自动删除。\n`
        + `你的数据（登录态、草稿、计划）会全部保留。`)) {
        await startAutoUpdate(d.latest);
        return;
      }
      return;
    }
    btn.textContent = "已是最新版本";
    btn.classList.remove("update-available");
    setTimeout(() => { btn.textContent = "检查更新"; }, 3000);
  } catch (e) {
    btn.textContent = orig;
    alert("检查更新失败：" + e.message);
  } finally {
    if (!_updTimer) btn.disabled = false;
  }
}

function showAvailableUpdate(info) {
  const btn = $("btnUpdate");
  btn.textContent = "发现 v" + info.latest;
  btn.title = "当前版本 v" + info.current + "，点击确认更新至 v" + info.latest;
  btn.classList.add("update-available");
}

let _startupUpdateChecked = false;
async function checkUpdateOnStartup() {
  if (_startupUpdateChecked) return;
  _startupUpdateChecked = true;
  try {
    const info = await readApiJson(await fetch("/api/update/check"));
    const btn = $("btnUpdate");
    if (info.has_update && !info.error && !btn.disabled && !btn.dataset.staged && !_updTimer) {
      showAvailableUpdate(info);
    }
  } catch (e) { /* 后台检查失败保持静默，用户仍可手动检查。 */ }
}

/* ---------- 一键更新：下载 → 校验 → 安装 → 重启 ---------- */

let _updTimer = null;

function fmtMB(n) {
  return (Number(n || 0) / 1048576).toFixed(1) + " MB";
}

async function startAutoUpdate(version) {
  const btn = $("btnUpdate");
  btn.disabled = true;
  btn.classList.remove("update-available");
  btn.textContent = "准备下载…";
  try {
    const r = await fetch("/api/update/download?auto_install=true", { method: "POST" });
    const d = await readApiJson(r);
    if (!d.ok) { alert("无法开始更新：" + (d.message || "未知原因")); 
      btn.textContent = "检查更新"; btn.disabled = false; return; }
    pollUpdateStatus(version);
  } catch (e) {
    alert("无法开始更新：" + e.message);
    btn.textContent = "检查更新";
    btn.disabled = false;
  }
}

function pollUpdateStatus(version) {
  if (_updTimer) clearInterval(_updTimer);
  const btn = $("btnUpdate");
  btn.disabled = true;
  const tick = async () => {
    let st;
    try {
      st = await readApiJson(await fetch("/api/update/status"));
    } catch (e) { return; }               // 网络抖动：下一轮再试
    const dl = st.download || {};
    if (st.stage === "downloading" || dl.running) {
      btn.textContent = dl.total
        ? `下载中 ${fmtMB(dl.bytes)} / ${fmtMB(dl.total)}`
        : `下载中 ${fmtMB(dl.bytes)}`;
      btn.disabled = true;
      return;
    }
    if (st.stage === "staged") {
      if (st.auto_install) {
        btn.disabled = true;
        btn.textContent = "准备安装并重启…";
        return;
      }
      clearInterval(_updTimer); _updTimer = null;
      btn.disabled = false;
      btn.dataset.staged = "1";
      btn.textContent = "重启并安装";
      return;
    }
    if (st.stage === "failed") {
      clearInterval(_updTimer); _updTimer = null;
      btn.disabled = false;
      delete btn.dataset.staged;
      btn.textContent = "更新失败";
      let msg = "更新失败：" + (st.error || "未知原因");
      if (st.installer_exists) {
        msg += "\n\n安装包已保留，可手动运行：\n" + st.installer;
      }
      if (st.log_tail) msg += "\n\n日志尾部：\n" + st.log_tail;
      alert(msg);
      return;
    }
    if (st.stage === "applying") {
      btn.disabled = true;
      btn.textContent = "正在安装并重启…";
      return;
    }
    if (st.stage === "done") {
      clearInterval(_updTimer); _updTimer = null;
      btn.disabled = false;
      delete btn.dataset.staged;
      btn.textContent = (st.operation === "restart" ? "已重启 v" : "已更新至 v") + st.running_version;
      btn.title = "更新已完成，当前运行版本 v" + st.running_version;
      return;
    }
    // idle / done / 其它：停轮询，恢复按钮
    clearInterval(_updTimer); _updTimer = null;
    btn.disabled = false;
    btn.textContent = "检查更新";
  };
  _updTimer = setInterval(tick, 1000);
  tick();
}

async function applyUpdate() {
  const btn = $("btnUpdate");
  btn.disabled = true;
  btn.textContent = "正在安装…";
  try {
    const r = await fetch("/api/update/apply", { method: "POST" });
    const d = await readApiJson(r);
    if (!d.ok) {
      alert("无法开始安装：" + (d.message || "未知原因"));
      btn.disabled = false;
      btn.textContent = "重启并安装";
      return;
    }
    btn.textContent = "即将重启…";
    delete btn.dataset.staged;
    // 换装宿主会结束本程序并重启新版本；这里不必再做什么
  } catch (e) {
    alert("无法开始安装：" + (e && e.message ? e.message : e));
    btn.disabled = false;
    btn.textContent = "重启并安装";
  }
}

$("btnUpdate").addEventListener("click", checkUpdate);
$("btnRestart").addEventListener("click", async () => {
  if (!confirm("立即重启 AutoQuill？当前正在执行的任务会停止。")) return;
  const btn = $("btnRestart");
  btn.disabled = true;
  btn.textContent = "准备重启…";
  try {
    const d = await readApiJson(await fetch("/api/update/restart", { method: "POST" }));
    if (!d.ok) throw new Error(d.message || "无法开始重启");
    btn.textContent = "即将重启…";
  } catch (e) {
    alert("重启失败：" + e.message);
    btn.disabled = false;
    btn.textContent = "重启";
  }
});

async function restoreUpdateStatus() {
  try {
    const st = await readApiJson(await fetch("/api/update/status"));
    const btn = $("btnUpdate");
    btn.title = "当前运行版本 v" + st.running_version;
    if (st.stage === "applying" || st.stage === "downloading") {
      pollUpdateStatus(st.version);
    } else if (st.stage === "staged") {
      if (st.auto_install) {
        pollUpdateStatus(st.version);
      } else {
        btn.dataset.staged = "1";
        btn.textContent = "安装 v" + st.version + " 并重启";
      }
    } else if (st.stage === "done") {
      btn.textContent = (st.operation === "restart" ? "已重启 v" : "已更新至 v") + st.running_version;
    } else if (st.stage === "failed") {
      const key = "aq-update-result-" + (st.attempt_id || st.updated_at);
      if (!localStorage.getItem(key)) {
        localStorage.setItem(key, "1");
        alert("上次更新未完成：" + st.error + "\n\n当前运行版本：v" + st.running_version
          + (st.installer_exists ? "\n安装包已保留：\n" + st.installer : ""));
      }
    }
  } catch (e) { /* Service may still be starting; normal actions remain available. */ }
}

$("btnEdgeOk").addEventListener("click", () => {
  loadSetupStatus();
});

$("btnKeySave").addEventListener("click", async () => {
  const key = $("setupApiKey").value.trim();
  $("keyErr").textContent = "";
  $("keyOk").textContent = "";
  if (!key) { $("keyErr").textContent = "请粘贴 API Key"; return; }
  const btn = $("btnKeySave");
  btn.disabled = true;
  btn.textContent = "保存中…";
  try {
    const r = await fetch("/api/setup/apikey", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ provider: $("setupProviderSel").value, api_key: key }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "保存失败");
    const t = await fetch("/api/setup/test-api", { method: "POST" });
    const td = await t.json();
    if (td.ok) {
      $("keyOk").textContent = "已保存，连接测试成功：" + td.detail;
      $("setupApiKey").value = "";
      await setModeChoice("api");
      loadSetupStatus();
      loadModels(); loadConfig();
    } else {
      $("keyErr").textContent = "已保存，但连接测试未通过：" + td.detail;
      loadSetupStatus();
    }
  } catch (e) {
    $("keyErr").textContent = "保存失败：" + e.message;
  } finally {
    btn.disabled = false;
    btn.textContent = "保存并测试连接";
  }
});

$("btnWebLogin").addEventListener("click", async () => {
  const btn = $("btnWebLogin");
  btn.disabled = true;
  btn.textContent = "登录引导中，请在弹出的 Edge 窗口完成…";
  $("webErr").textContent = "";
  $("webOk").textContent = "";
  try {
    const targetDriver = (setupCache && setupCache.web_driver) || webDriverCurrent;
    if (!targetDriver) {
      throw new Error("尚未加载模型配置，请重试");
    }
    const r = await fetch("/api/setup/web-login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: targetDriver }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "启动失败");
    await setModeChoice("web");
    if (setupTimer) clearInterval(setupTimer);
    setupTimer = setInterval(pollSetupStatus, 2500);
  } catch (e) {
    $("webErr").textContent = e.message;
    btn.disabled = false;
    btn.textContent = "打开 Edge 登录 " + ((setupCache && setupCache.web_driver) || "网页版");
  }
});

$("btnZhihuLogin").addEventListener("click", async () => {
  const btn = $("btnZhihuLogin");
  btn.disabled = true;
  btn.textContent = "登录引导中，请在弹出的 Edge 窗口完成…";
  $("zhihuErr").textContent = "";
  $("zhihuOk").textContent = "";
  try {
    const r = await fetch("/api/setup/zhihu-login", { method: "POST" });
    if (!r.ok) throw new Error((await r.json()).detail || "启动失败");
    if (setupTimer) clearInterval(setupTimer);
    setupTimer = setInterval(pollSetupStatus, 2500);
  } catch (e) {
    $("zhihuErr").textContent = e.message;
    btn.disabled = false;
    btn.textContent = "打开 Edge 登录知乎";
  }
});

/* ---------- 任务运行 ---------- */

function connectSSE() {
  if (es) es.close();
  es = new EventSource("/api/events");
  es.addEventListener("stage", (e) => handleLogEvent(e, "stage"));
  es.addEventListener("result", (e) => handleLogEvent(e, "result"));
  es.addEventListener("error", (e) => handleLogEvent(e, "error"));
  es.addEventListener("log", (e) => handleLogEvent(e, ""));
  es.addEventListener("run_end", (e) => handleLogEvent(e, "run_end"));
  es.addEventListener("progress", (e) => {
    const p = JSON.parse(e.data);
    if (p.task) {
      // 阶段进度（文风提炼等）：pct 有值=定宽；无值=不确定（LLM 剖析中）
      applyTaskProgress(p);
      return;
    }
    $("progressWrap").classList.add("show");
    if (p.think) {
      // 思考阶段：无字数目标，用不确定动画 + 思考字符数
      $("progressFill").classList.add("indeterminate");
      $("progressText").textContent = `模型思考中… 已思考 ${p.chars} 字符`;
      return;
    }
    genChars = p.chars;
    const pct = Math.min(100, Math.round((genChars / 8000) * 100));
    $("progressFill").classList.remove("indeterminate");
    $("progressFill").style.width = pct + "%";
    $("progressText").textContent = `故事生成中… 已生成 ${genChars} 字（估算目标 8000）`;
    // 顺手从日志行里抓格式分
    const m = (p.text || "").match(/格式检测[：:]\s*(\d+)\s*\/\s*10/);
    if (m) formatScore = parseInt(m[1], 10);
  });
  es.addEventListener("state", (e) => {
    const s = JSON.parse(e.data);
    setState(s.state, s.message, s.guide_needed);
    if (["done", "error", "stopped", "timeout"].includes(s.state)) {
      genChars = 0;
      refreshStatus();
      loadStories();
      loadAuthors();  // 文风提炼完成后下拉即时更新
      loadProfileSources();  // 采集完成后来源下拉即时更新
    }
  });
  es.onopen = () => {
    addLog("已连接实时日志通道", "result");
    if (!window.__logHistoryLoaded) {
      window.__logHistoryLoaded = true;
      loadLogHistory();  // 页面刷新后回放最近日志（SSE 不补历史）
    }
  };
}

async function refreshStatus() {
  try {
    const r = await fetch("/api/status");
    const st = await r.json();
    if (st.context && (st.context.title || st.context.profile || st.context.collect)) {
      renderContext(st.context);
    }
    if (st.story && st.story.text) {
      const ctx = st.context || {};
      renderStory(st.story, ctx.title || null);
    }
  } catch (e) { /* ignore */ }
}

async function run() {
  const body = { mode: currentMode };
  if (currentMode === "batch") {
    body.gen_count = parseInt($("genCount").value, 10) || 5;
    body.publish_count = parseInt($("pubCount").value, 10) || 3;
  }
  if (currentMode === "clean") {
    body.rounds = parseInt($("cleanRounds").value, 10) || 1;
  }
  if (currentMode === "single") {
    body.rounds = parseInt($("classicRounds").value, 10) || 1;
  }
  $("logBox").innerHTML = "";
  genChars = 0;
  formatScore = null;
  try {
    const r = await fetch("/api/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      addLog("启动失败：" + (err.detail || r.status), "error");
      return;
    }
    connectSSE();
  } catch (e) {
    addLog("无法连接服务：" + e, "error");
  }
}

async function stop() {
  try {
    await fetch("/api/stop", { method: "POST" });
    addLog("已发送停止请求…", "error");
  } catch (e) { /* ignore */ }
}

/* ---------- 初始化 ---------- */

document.querySelectorAll("#modeGroup input[name=mode]").forEach((el) => {
  el.addEventListener("change", () => {
    currentMode = el.value;
    document.querySelectorAll(".mode-opt").forEach((o) =>
      o.classList.toggle("sel", o.querySelector("input").checked));
    $("batchParams").style.display = (currentMode === "batch") ? "" : "none";
    $("cleanParams").style.display = (currentMode === "clean") ? "" : "none";
    $("classicParams").style.display = (currentMode === "single") ? "" : "none";
  });
});

$("btnRun").onclick = run;
$("btnStop").onclick = stop;
$("modalClose").onclick = () => $("modalMask").classList.remove("show");
$("modalMask").addEventListener("click", (e) => {
  if (e.target === $("modalMask")) $("modalMask").classList.remove("show");
});

(async () => {
  renderLeftMode();
  $("leftModeSel").addEventListener("change", (e) => applyLeftMode(e.target.value));
  initTunables();
  loadConfig();
  loadModels();
  loadMode();
  loadBrowserMode();
  loadAuthors();
  loadProfileSources();
  // 已发布内容看板
  $("btnDashRefresh").addEventListener("click", refreshDashboard);
  $("btnDashRefresh2").addEventListener("click", refreshDashboard);
  $("btnDashClean").addEventListener("click", openClearModal);
  $("btnDashClean2").addEventListener("click", openClearModal);
  $("btnDashApply").addEventListener("click", () => {
    if (dashDebounce) clearTimeout(dashDebounce);
    loadDashboard();
  });
  $("btnDashReset").addEventListener("click", resetDashboard);
  ["dashQ", "dashStart", "dashEnd", "dashMinLikes", "dashMinReads", "dashMinComments", "dashSort"].forEach((id) => {
    const el = $(id);
    el.addEventListener("change", () => {
      if (id === "dashQ") dashState.q = el.value;
      else if (id === "dashStart") dashState.start = el.value;
      else if (id === "dashEnd") dashState.end = el.value;
      else if (id === "dashMinLikes") dashState.minLikes = parseInt(el.value || "0", 10) || 0;
      else if (id === "dashMinReads") dashState.minReads = parseInt(el.value || "0", 10) || 0;
      else if (id === "dashMinComments") dashState.minComments = parseInt(el.value || "0", 10) || 0;
      else if (id === "dashSort") { dashState.sort = el.value; dashState.direction = (SORT_META[el.value] || {}).dir || "desc"; }
      syncQuickSel();
      if (dashDebounce) clearTimeout(dashDebounce);
      dashDebounce = setTimeout(() => loadDashboard(), 400);
    });
  });
  $("dashQ").addEventListener("input", () => {
    dashState.q = $("dashQ").value;
    if (dashDebounce) clearTimeout(dashDebounce);
    dashDebounce = setTimeout(() => loadDashboard(), 600);
  });
  $("dashQ").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      if (dashDebounce) clearTimeout(dashDebounce);
      loadDashboard();
    }
  });
  document.querySelectorAll("#pane-dashboard .df-quick .chip-btn").forEach((b) =>
    b.addEventListener("click", () => applyQuick(b.dataset.from)));
  document.querySelectorAll("#dashViewSwitch .view-btn").forEach((b) =>
    b.addEventListener("click", () => applyDashView(b.dataset.view)));
  applyDashView(dashView);
  $("dashPrev").addEventListener("click", () => {
    if (dashState.page > 1) { dashState.page--; renderDashTable(dashData.rows || []); }
  });
  $("dashNext").addEventListener("click", () => {
    const pages = Math.max(1, Math.ceil((dashData.rows || []).length / dashState.pageSize));
    if (dashState.page < pages) { dashState.page++; renderDashTable(dashData.rows || []); }
  });
  $("dashPageSize").addEventListener("change", (e) => {
    dashState.pageSize = parseInt(e.target.value, 10) || 50;
    dashState.page = 1;
    renderDashTable(dashData.rows || []);
  });
  window.addEventListener("resize", () => {
    Object.values(ecCharts).forEach((c) => c && c.resize());
  });
  // 已发布内容·筛选待清理
  $("dashClearClose").addEventListener("click", () => $("dashClearMask").classList.remove("show"));
  $("dashClearMask").addEventListener("click", (e) => {
    if (e.target === $("dashClearMask")) $("dashClearMask").classList.remove("show");
  });
  $("clFilterBtn").addEventListener("click", runClFilter);
  $("clResetBtn").addEventListener("click", clReset);
  $("clAllBtn").addEventListener("click", () => setAll(true));
  $("clNoneBtn").addEventListener("click", () => setAll(false));
  $("clPruneBtn").addEventListener("click", clPrune);
  $("clDeleteZhihuBtn").addEventListener("click", clDeleteZhihu);
  // 草稿箱素材
  $("btnDraftsRefresh").addEventListener("click", refreshDrafts);
  $("btnDraftsRefresh2").addEventListener("click", refreshDrafts);
  $("btnDraftsApply").addEventListener("click", () => {
    if (draftDebounce) clearTimeout(draftDebounce);
    loadDrafts();
  });
  $("btnDraftsReset").addEventListener("click", resetDrafts);
  ["draftQ", "draftStart", "draftEnd", "draftMinChars", "draftMaxChars", "draftSort"].forEach((id) => {
    const el = $(id);
    el.addEventListener("change", () => {
      if (id === "draftQ") draftState.q = el.value;
      else if (id === "draftStart") draftState.start = el.value;
      else if (id === "draftEnd") draftState.end = el.value;
      else if (id === "draftMinChars") draftState.minChars = parseInt(el.value || "0", 10) || 0;
      else if (id === "draftMaxChars") draftState.maxChars = parseInt(el.value || "0", 10) || 0;
      else if (id === "draftSort") draftState.sort = el.value;
      syncDraftQuick();
      if (draftDebounce) clearTimeout(draftDebounce);
      draftDebounce = setTimeout(() => loadDrafts(), 400);
    });
  });
  $("draftQ").addEventListener("input", () => {
    draftState.q = $("draftQ").value;
    if (draftDebounce) clearTimeout(draftDebounce);
    draftDebounce = setTimeout(() => loadDrafts(), 600);
  });
  $("draftQ").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      if (draftDebounce) clearTimeout(draftDebounce);
      loadDrafts();
    }
  });
  document.querySelectorAll("#pane-drafts .df-quick .chip-btn").forEach((b) =>
    b.addEventListener("click", () => applyDraftQuick(b.dataset.from)));
  $("draftSelAll").addEventListener("change", (e) => {
    const on = e.target.checked;
    document.querySelectorAll("#draftList .cb").forEach((cb) => {
      cb.checked = on;
      const qid = cb.dataset.qid;
      if (on) draftSel.add(qid); else draftSel.delete(qid);
    });
    document.querySelectorAll("#draftList .dft-row").forEach((row) => row.classList.toggle("sel", on));
    updateDraftSelAll();
  });
  $("draftList").addEventListener("click", onDraftListClick);
  $("btnDraftsDelete").addEventListener("click", draftsDeleteSelected);
  $("draftViewClose").addEventListener("click", closeDraftView);
  $("draftViewMask").addEventListener("click", (e) => {
    if (e.target === $("draftViewMask")) closeDraftView();
  });
  loadStories();
  loadLogHistory().then(() => { window.__logHistoryLoaded = true; });  // 页面加载即回放最近日志；标记防首次运行重复回放
  fillSetupProviders();
  loadSetupStatus();  // 首启引导（未配置时弹出遮罩）
  restoreUpdateStatus().then(checkUpdateOnStartup);
  try {
    const r = await fetch("/api/status");
    const st = await r.json();
    setState(st.state, st.message);
    if (st.state === "running") {
      connectSSE();
      if (st.progress) applyTaskProgress(st.progress);  // SSE 连接前的进度
    }
    else refreshStatus();  // 空闲时恢复上次运行的结果卡片
  } catch (e) {
    setState("error", "无法连接后端");
  }
})();

/* ---------- 意见反馈 ---------- */
(function initFeedback() {
  const mask = $("feedbackMask");
  if (!mask) return;  // 旧版 HTML 无此元素时静默跳过

  const cat = $("feedbackCat");
  const text = $("feedbackText");
  const ctx = $("feedbackContext");
  const msg = $("feedbackMsg");
  const submit = $("feedbackSubmit");

  function open() {
    msg.textContent = "";
    mask.classList.add("show");
    setTimeout(() => text.focus(), 30);
  }
  function close() { mask.classList.remove("show"); }

  $("btnFeedback").addEventListener("click", open);
  $("feedbackClose").addEventListener("click", close);
  mask.addEventListener("click", (e) => { if (e.target === mask) close(); });

  submit.addEventListener("click", async () => {
    const t = text.value.trim();
    if (!t) { msg.textContent = "请先填写问题描述"; text.focus(); return; }
    submit.disabled = true;
    msg.textContent = "提交中…";
    try {
      const r = await fetch("/api/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: t,
          category: cat.value,
          context: ctx.value.trim(),
        }),
      });
      const d = await r.json();
      if (d && d.ok) {
        msg.textContent = "✓ 已记录，感谢反馈";
        text.value = "";
        ctx.value = "";
        setTimeout(close, 900);
      } else {
        msg.textContent = "提交失败：" + ((d && d.error) || "未知错误");
      }
    } catch (e) {
      msg.textContent = "提交失败：" + e.message;
    } finally {
      submit.disabled = false;
    }
  });
})();
