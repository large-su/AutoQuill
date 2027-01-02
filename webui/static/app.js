"use strict";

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
};

let es = null;
let currentMode = "extract";
let formatScore = null;
let genMode = null;
let browserHeadless = false;
let taskState = "idle";

/* ---------- 状态 ---------- */

function setState(state, message, guide) {
  taskState = state;
  const pill = $("statusPill");
  pill.className = "status-pill " + state;
  $("statusText").textContent = STATE_TEXT[state] || state;
  $("btnRun").disabled = (state === "running" || state === "stopping");
  $("btnStop").disabled = !(state === "running" || state === "stopping");
  const logBtn = $("btnLogDrawerToggle");
  if (logBtn) logBtn.classList.toggle("running", state === "running");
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
    hideSetupWizard();  // loadSetupStatus 内部可能已显示引导窗，关掉
    return;
  }
  // loadSetupStatus 可能已因整体配置完成而自动收尾关闭窗口——重新打开
  manualGuideOpen = true;
  $("setupMask").classList.add("show");
  renderModeCardState(st);
  selectModeCard(st);
  const wd = st.web_driver || "网页版大模型";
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

function renderTaskResult({ context, story }) {
  if (context && (context.title || context.profile || context.collect)) renderContext(context);
  if (story?.text) renderStory(story, context?.title || null);
}

function refreshTaskLists() {
  loadStories();
  loadAuthors();
  loadProfileSources();
}

// 启动和轮询复用 /api/status 的完整响应。SSE 先到时不允许旧查询回退任务状态。
let statusVersion = 0;
let statusPending = false;
async function pollTaskProgress(initial = false, resultOnly = false) {
  if (!resultOnly && (statusPending || (!initial && document.hidden && taskState !== "running"))) return;
  const revision = statusVersion;
  statusPending = true;
  try {
    const st = await getJson("/api/status");
    if (revision !== statusVersion) return;
    if (resultOnly) return renderTaskResult(st);
    const changed = taskState !== st.state;
    if (initial || changed) setState(st.state, st.message, st.guide_needed);
    if (st.state === "running") {
      if (!es) connectSSE();
      if (st.progress) applyTaskProgress(st.progress);
    } else if (initial || changed) {
      renderTaskResult(st);
      if (!initial) refreshTaskLists();
    }
  } catch (_) {
    if (initial && revision === statusVersion) setState("error", "无法连接后端");
  } finally {
    if (revision === statusVersion) statusPending = false;
  }
}

setInterval(pollTaskProgress, 5000);

/* ---------- 日志 ---------- */

async function loadLogHistory() {
  if (window.__logCleared) return;  // 用户已手动清空：不回放历史，只显示清空后的新日志
  try {
    const d = await getJson("/api/logs/latest?lines=150");
    if (window.__logCleared) return;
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

async function copyLog() {
  const lines = Array.from($("logBox").querySelectorAll(".log-line"), (line) => line.textContent);
  const text = lines.join("\n");
  if (!text) return showStStatus("日志为空", "err");
  if (await copyText(text)) showStStatus('日志已复制（' + text.split("\n").length + ' 行）', "ok");
  else showStStatus("复制失败：剪贴板不可用", "err");
}

$("btnLogClear").addEventListener("click", clearLog);
$("btnLogCopy").addEventListener("click", copyLog);

function handleLogEvent(ev, cls) {
  if (!ev.data) return;  // EventSource 断线重连的 error 事件没有业务数据。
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
    const data = await getJson("/api/stories");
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
        renderStoryItems(all.slice(STORY_MAX_VISIBLE));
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
    const data = await getJson("/api/story?name=" + encodeURIComponent(name));
    $("modalName").textContent = data.name;
    $("modalBody").textContent = data.text;
    $("modalMask").classList.add("show");
  } catch (e) {
    addLog("读取历史故事失败：" + e.message, "error");
  }
}

/* ---------- 配置速览 ---------- */

/* 创作参数：前端可修改（POST /api/config，持久化到 webui_model.json），在设置弹窗中编辑 */
const TUNABLE_KEYS = new Set(["MAX_TOPIC_RETRY", "MIN_ANSWER_LENGTH", "MATERIAL_MIN_LIKES", "STORY_GENERATE_MAX_ATTEMPTS", "CLEAN_MAX_GEN_ATTEMPTS", "STORY_EDITOR_ENABLE"]);
const TUNABLE_HINTS = {
  MAX_TOPIC_RETRY: "首答不合格时最多重试次数（默认 5）",
  MIN_ANSWER_LENGTH: "首答最短字数，低于则重试（默认 500）",
  MATERIAL_MIN_LIKES: "素材最低点赞门槛（默认 200；纯净模式同样生效）",
  STORY_GENERATE_MAX_ATTEMPTS: "含首稿，合格可提前结束。设 3 次即首稿加最多 2 次修订。网页每篇最多发送 3 次，单独构思会占 1 次。",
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
        if (e.key === "Enter") input.blur();
      });
      input.addEventListener("blur", () => saveTunable(k, input));
    }
    box.appendChild(row);
  });
}

async function saveTunable(key, input) {
  const val = key === "STORY_EDITOR_ENABLE" ? (input.value === "1" ? 1 : 0) : parseInt(input.value, 10);
  if (!Number.isInteger(val)) { showStStatus("请输入整数", "err"); return; }
  input.disabled = true;
  try {
    const d = await postJson("/api/config", { key, value: val });
    addLog(`创作参数 ${CFG_LABELS[key] || key} → ${d.value}`, "result");
    showStStatus(`${CFG_LABELS[key] || key} → ${d.value}`, "ok");
    loadConfig();
  } catch (e) {
    showStStatus("保存失败：" + e.message, "err");
  } finally {
    input.disabled = false;
  }
}

async function loadConfig() {
  try {
    const cfg = await getJson("/api/config");
    const grid = $("cfgGrid");
    grid.innerHTML = "";
    Object.entries(CFG_LABELS).forEach(([k, label]) => {
      if (!(k in cfg) || TUNABLE_KEYS.has(k)) return;  // 可调参数在设置弹窗中编辑
      let v = cfg[k];
      const cls = (typeof v === "boolean") ? (v ? "on" : "off") : "";
      let txt = (typeof v === "boolean") ? (v ? "开" : "关") : String(v);
      if (k === "QUESTION_SOURCE") txt = QUESTION_SOURCE_LABELS[v] || txt;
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
function fillOptions(select, values) {
  select.replaceChildren(...values.map(value => new Option(value, value)));
}

async function loadModels() {
  try {
    const data = await getJson("/api/models");
    if (!data.providers?.length) return;
    modelProviders = data.providers;
    modelCurrent = data.current;
    $("modelRow").hidden = false;
    const providers = modelProviders.map(provider => provider.name);
    for (const select of [providerSel, $("setupProviderSel")]) {
      if (!select) continue;
      fillOptions(select, providers);
      if (modelCurrent) select.value = modelCurrent.provider;
    }
    renderModelOptions();
    if (modelCurrent) modelSel.value = modelCurrent.model_id;
  } catch (_) { /* 配置不可用时不显示选择器 */ }
}

function renderModelOptions() {
  const provider = modelProviders.find(item => item.name === providerSel.value);
  fillOptions(modelSel, (provider?.models || []).map(model => model.id));
}

/* 模型切换：修改即自动保存（切 provider 时自动选其默认模型一并提交） */
let _modelSubmitTimer = null;
async function applyModel() {
  const data = await postJson("/api/model", { provider: providerSel.value, model_id: modelSel.value });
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
modelSel.addEventListener("change", queueModelSubmit);

const strategyHints = {
  v730: "阅读最多两篇完整原作，自主构思，一次写完初稿。",
  v720: "阅读一篇作品的开头、中段和结尾，沿着语感写新故事。",
  v710: "先比较两个方案，定好开头、道具、人物、三场戏和收尾，再写正文。",
  v701: "先看开篇短例，构思三个开头，选一个写成完整故事。",
  random: "每篇抽取一次。通道也随机时，八种组合打乱后轮流使用。"
};
const strategySelect = $("writingStrategy");
function syncStrategy(value) {
  if (!strategySelect) return;
  strategySelect.value = value;
  strategySelect.dataset.saved = value;
  $("writingHint").textContent = strategyHints[value];
}
strategySelect?.addEventListener("change", async () => {
  strategySelect.disabled = true;
  try {
    const data = await postJson("/api/writing-strategy", { strategy: strategySelect.value });
    if (!data.ok) throw new Error(data.detail || "设置未保存");
    syncStrategy(data.strategy);
    showStStatus("创作策略已保存", "ok");
  } catch (e) {
    syncStrategy(strategySelect.dataset.saved || "v730");
    showStStatus(e.message, "err");
  } finally {
    strategySelect.disabled = false;
  }
});

function selectRadio(name, value) {
  for (const radio of document.querySelectorAll('input[name="' + name + '"]')) {
    radio.checked = radio.value === String(value);
  }
}

let _modeSubmitBusy = false;
async function applyMode() {
  if (_modeSubmitBusy) return;
  const sel = document.querySelector('input[name="genMode"]:checked');
  if (!sel || sel.value === genMode) return;
  const target = sel.value;
  _modeSubmitBusy = true;
  try {
    await setModeChoice(target);
    hideSetupWizard();
    const label = { web: "网页版", api: "API", random: "随机轮换" }[genMode];
    addLog("生成通道已切换 → " + label, "result");
    showStStatus("生成通道 → " + label, "ok");
    syncWebDriverUI();
  } catch (e) {
    // 还原选择并提示
    selectRadio("genMode", genMode);
    if (e.needs) return showSetupGuide(e.needs);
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
    const data = await getJson("/api/mode");
    genMode = data.mode;
    syncStrategy(data.strategy || "v730");
    selectRadio("genMode", genMode);
  } catch (e) { /* 旧服务无 /api/mode，保持默认 */ }
  syncWebDriverUI();
}

/* ---------- 网页版大模型（Web 通道驱动）切换 ---------- */

const webDriverSel = $("webDriverSel");
let webDrivers = [];
let webDriverCurrent = null;
let webDriversLoading = false;
let webPreferencesSaveTimer = null;
let webPreferencesRequest = 0;

async function loadWebDrivers() {
  if (webDriversLoading) return;
  webDriversLoading = true;
  try {
    const data = await getJson("/api/web-drivers");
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
  if (selectedAvailable) {
    parts.push(pref.selection?.model ? "已保存。下次网页生成时会先核对模型和回答模式。" : "未单独设置，跟随网站当前选择。");
  }
  if (validatedItem) parts.push("曾通过完整创作测试（版本 " + (validatedItem.version || "未知") + "）。");
  hintText.textContent = parts.join(" ");
}

async function loadWebPreferences(name) {
  if (!name) return;
  const requestId = ++webPreferencesRequest;
  try {
    const result = await getJson("/api/web-preferences?name=" + encodeURIComponent(name));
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
    const result = await postJson("/api/web-preferences", { name, model: selectedModel, options });
    if (name === webDriverCurrent && result.provider === name) renderWebPreferences(result);
  } catch (e) { showStStatus("站内模型设置保存失败：" + e.message, "err"); }
}

function renderWebDriverAccounts() {
  const row = $("webDriverAccountsRow");
  const box = $("webDriverAccounts");
  if (!row || !box) return;
  row.hidden = !webDrivers.length;
  const accounts = setupCache?.web_accounts || [];
  box.innerHTML = webDrivers.map(driver => {
    const cached = accounts.find(item => item.provider === driver.name);
    return '<span class="web-account-item" data-driver="' + esc(driver.name) + '">'
      + '<span title="' + esc(driver.description) + '">' + esc(driver.label || driver.name) + '</span>'
      + '<button class="btn ghost" data-check>检查登录</button>'
      + '<button class="btn primary">登录</button>'
      + '<span class="web-account-state">' + esc(formatWebAccountStatus(cached)) + '</span></span>';
  }).join("");
}

onClick("webDriverAccounts", event => {
  const button = event.target.closest("button");
  const name = button?.closest("[data-driver]")?.dataset.driver;
  if (!name) return;
  if (button.hasAttribute("data-check")) checkWebAccount(name);
  else loginWebAccount(name);
});

function setWebAccountStatus(name, text) {
  // 登录状态轮询会更新账号列表，始终写入对应网站当前的卡片。
  const card = $("webDriverAccounts").querySelector('[data-driver="' + CSS.escape(name) + '"]');
  if (card) card.querySelector(".web-account-state").textContent = text;
}

function formatWebAccountStatus(d) {
  if (!d) return "未检查";
  if (d.status === "ready") {
    if (d.capabilities?.status === "error") return "已登录，模型选项刷新失败";
    if (!d.last_reply || !d.last_reply_at) return "已登录，未测试回复";
    const time = new Date(d.last_reply_at * 1000).toLocaleTimeString("zh-CN", {
      month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false
    });
    return "已登录 · 上次请求 " + time + " " + d.last_reply;
  }
  const labels = {logged_out: "未登录", restricted: "账号受限", rate_limited: "请求受限",
    challenge: "需要验证", busy: "浏览器忙", unknown: "暂无法确认"};
  return (labels[d.status] || "暂无法确认") + (d.message ? "：" + d.message : "");
}

async function checkWebAccount(name) {
  setWebAccountStatus(name, "检查中…");
  try {
    const result = await postJson("/api/setup/web-account-check", { name });
    if (setupCache && result.provider === name) {
      setupCache.web_accounts = [...(setupCache.web_accounts || []).filter(a => a.provider !== name), result];
    }
    setWebAccountStatus(name, formatWebAccountStatus(result));
    if (name === webDriverCurrent) loadWebPreferences(name);
  } catch (e) {
    setWebAccountStatus(name, "暂无法确认：" + e.message);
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
    const data = await postJson("/api/setup/web-account-check", { name });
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

// 登录线程结束后再判定结果。依次查询，避免慢响应覆盖新状态或叠加请求。
async function waitForLogin(done, interval) {
  const deadline = Date.now() + 340000;
  while (Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, interval));
    const status = await fetchSetupStatus();
    if (status && done(status)) return status;
  }
  throw new Error("等待登录结果超时，请重新检查状态");
}

const webLogins = new Set();
async function loginWebAccount(name) {
  if (webLogins.has(name)) return;
  webLogins.add(name);
  setWebAccountStatus(name, "登录引导中…");
  try {
    await postJson("/api/setup/web-login", { name });
    setWebAccountStatus(name, "请在弹出的 Edge 中完成登录");
    const result = await waitForLogin(st => st.login_driver === name && !st.login_running, 2500);
    if (result.login_error) setWebAccountStatus(name, "登录未完成：" + result.login_error);
  } catch (e) {
    setWebAccountStatus(name, "登录未启动：" + e.message);
  } finally {
    webLogins.delete(name);
  }
}

async function applyWebDriver() {
  const name = webDriverSel.value;
  if (!name || name === webDriverCurrent) return;
  clearTimeout(webPreferencesSaveTimer);
  webPreferencesSaveTimer = null;
  ++webPreferencesRequest;
  try {
    const data = await postJson("/api/web-driver", { name });
    webDriverCurrent = data.effective.web_driver;
    if (setupCache) setupCache.web_driver = webDriverCurrent;
    loadWebPreferences(webDriverCurrent);
    await fetchSetupStatus();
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
    if (e.needs) return showSetupGuide(e.needs);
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
    setupCache = await getJson("/api/setup/status");
    renderWebDriverAccounts();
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
    const data = await postJson("/api/browser", { headless: sel.value === "true" });
    browserHeadless = data.effective.headless;
    addLog(`浏览器模式已切换 → ${browserHeadless ? "无头（工作，下次任务生效）" : "前台（调试）"}`, "result");
    showStStatus(`浏览器模式 → ${browserHeadless ? "无头" : "前台"}`, "ok");
  } catch (e) {
    selectRadio("browserMode", browserHeadless);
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
    const data = await getJson("/api/browser");
    browserHeadless = data.headless;
    selectRadio("browserMode", browserHeadless);
  } catch (e) { /* 旧服务无 /api/browser，保持默认 */ }
}

/* ---------- 常驻与启动（M4：关窗最小化到托盘 + 开机自启） ---------- */

let launcherSettings = { close_to_tray: true, autostart: false };

async function loadLauncherSettings() {
  try {
    const data = await getJson("/api/launcher/settings");
    launcherSettings = data.settings || launcherSettings;
    applyLauncherSettingsToUi(data);
  } catch (e) { /* 旧服务无此端点：保持默认（托盘常驻） */ }
}

function applyLauncherSettingsToUi(data) {
  const cfg = (data && data.settings) || launcherSettings;
  selectRadio("closeToTray", !!cfg.close_to_tray);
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
    const data = await postJson("/api/launcher/settings", patch);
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

onClick("btnQuitApp", async () => {
  if (!confirm("确定退出 AutoQuill？\n\n窗口、后台服务与自动化都会停止（正在执行的作业会被中断）。")) return;
  try {
    const d = await postJson("/api/launcher/quit");
    showStStatus(d.message || "已请求退出…", "ok");
  } catch (e) {
    showStStatus("退出请求失败：" + e.message, "err");
  }
});

$("autostartChk")?.addEventListener("change", (e) => {
  const on = e.target.checked;
  saveLauncherSettings({ autostart: on },
    on ? "已开启开机自启（下次开机静默驻留托盘）" : "已关闭开机自启");
});

/* ---------- 选题来源 ---------- */

let questionSource = "recommend";

const QUESTION_SOURCE_LABELS = {recommend: "推荐话题", invited: "邀请回答", custom: "自选问题"};

async function loadQuestionSource() {
  try {
    const data = await getJson("/api/question-source");
    questionSource = data.source;
    $("questionSourceSel").value = data.source;
    $("customUrlInput").value = data.custom_url || "";
    $("customUrlRow").hidden = (data.source !== "custom");
  } catch (e) { /* 旧服务无此端点 */ }
}

async function saveQuestionSource(changing) {
  const source = changing ? $("questionSourceSel").value : "custom";
  if (changing && source === questionSource) return;
  const action = changing ? "切换" : "保存";
  try {
    const data = await postJson("/api/question-source", { source, custom_url: $("customUrlInput").value.trim() });
    if (!changing) {
      $("customUrlInput").value = data.effective.custom_question_url || "";
      showStStatus("自选问题链接已保存", "ok");
      return;
    }
    questionSource = data.effective.question_source;
    $("customUrlRow").hidden = questionSource !== "custom";
    loadConfig();
    addLog("选题来源已切换 → " + QUESTION_SOURCE_LABELS[questionSource], "result");
    showStStatus("选题来源 → " + QUESTION_SOURCE_LABELS[questionSource], "ok");
  } catch (e) {
    if (changing) $("questionSourceSel").value = questionSource;
    showStStatus(action + "失败：" + e.message, "err");
  }
}

$("questionSourceSel").addEventListener("change", () => saveQuestionSource(true));
$("customUrlInput").addEventListener("change", () => saveQuestionSource(false));

/* ---------- 作者文风 ---------- */

const authorSel = $("authorSel");

async function loadAuthors() {
  try {
    const data = await getJson("/api/authors");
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
    authorSel.value = data.current || "";
    authorSel.dataset.current = authorSel.value;
    authorSel.disabled = false;
  } catch (e) { /* 旧服务无 /api/authors */ }
}

async function applyAuthorProfile() {
  const name = authorSel.value;
  const prev = authorSel.dataset.current || "";
  if (name === prev) return;
  try {
    const data = await postJson("/api/author", { name });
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

/* 主导航、隐藏的历史下拉框与快捷跳转共用同一入口。
   视图切换只启动当前页轮询。首次加载等所有脚本注册完成。 */
const views = {
  automation: { desc: "创作和发布时间分开设置，按库存自动执行", css: "auto-mode",
    enter: () => startAutoPoll(), leave: () => stopAutoPoll() },
  dashboard: { desc: "管理已发布内容：账号概览、内容分析、官方数据融合", css: "dash-mode",
    enter: () => window.AutoQuillDashboard.load() },
  evolution: { desc: "查看近期改动、写作方案与公开作品的反馈", css: "evolution-mode",
    enter: () => window.AutoQuillEvolution.load() },
  relay: { desc: "0 大模型一键备料（精准标签选题 + Prompt）→ 复制给 Gemini 创作 → 贴回自动排版存草稿", css: "relay-mode",
    enter: () => window.AutoQuillRelay.start(), leave: () => window.AutoQuillRelay.stop() },
  drafts: { desc: "预览/筛选/批量删除知乎草稿（不含发布）", css: "drafts-mode", enter: loadDrafts },
  workspace: { desc: "故事生成主流程：选题、提取、生成、批量运行", init() { loadConfig(); loadStories(); } },
  distill: { desc: "扩展模块：采集作者样本 → 提炼文风签名", init: loadProfileSources },
  yanxuan: { desc: "盐选元数据扫盘蓄水、与本地参考库实时对账及统计看板",
    enter: () => window.AutoQuillYanxuanPool && window.AutoQuillYanxuanPool.enter(),
    leave: () => window.AutoQuillYanxuanPool && window.AutoQuillYanxuanPool.leave() },
};
window.currentLeftMode = "automation";

function applyLeftMode(id) {
  if (!Object.hasOwn(views, id)) return;
  const previous = views[window.currentLeftMode];
  const view = views[id];
  if (previous !== view) previous?.leave?.();
  window.currentLeftMode = id;
  $("leftModeSel").value = id;
  $("leftModeDesc").textContent = view.desc;
  document.querySelectorAll(".mode-pane").forEach((p) => {
    p.hidden = p.id !== "pane-" + id;
  });
  for (const page of Object.values(views)) {
    if (page.css) document.body.classList.toggle(page.css, page === view);
  }
  window.AutoQuillShell.syncNavUI(id);
  if (view.init) {
    view.init();
    delete view.init;
  }
  view.enter?.();
}

/* ---------- 草稿箱素材管理 ---------- */

const draftState = { q: "", start: "", end: "", minChars: 0, maxChars: 0, sort: "updated" };
let draftData = { rows: [], total: 0, all_total: 0, stats: {} };
const draftSel = new Set();
const draftFilters = createListFilters({
  pane: "drafts", prefix: "draft", buttons: "btnDrafts", state: draftState,
  limits: {
    minChars: { key: "minC", label: "字数 ≥ " },
    maxChars: { key: "maxC", label: "字数 ≤ " },
  },
  load: () => loadDrafts(), delay: 400,
});
const draftProgress = createListProgress("draft", "drf");
const draftQuery = createListQuery();

async function loadDrafts(keepStatus = false) {
  try {
    const d = await draftQuery("/api/drafts?" + draftFilters.params()).read();
    if (d === undefined) return;
    draftData = d;
    renderSnapshot("draft", d, "个");
    renderDraftKpis(d.stats || {});
    draftFilters.render(draftFilters.items("字数最多"));
    renderDraftList();
    if (!keepStatus) draftProgress.restore(d.refresh || {});
  } catch (e) {
    $("draftList").innerHTML = '<div class="dft-empty">⚠️ 加载失败：' + esc(e.message) + "</div>";
  }
}

function renderDraftKpis(st) {
  const box = $("draftKpis");
  if (!st || !st.total) {
    box.innerHTML = kpiCard("草稿数", "0", "还未抓取草稿");
    return;
  }
  const lo = (st.date_min || "").slice(0, 7);
  const hi = (st.date_max || "").slice(0, 7);
  box.innerHTML =
    kpiCard("草稿数", fmtNum(st.total), "快照共 " + fmtNum(draftData.all_total) + " 个") +
    kpiCard("总字数", fmtNum(st.sum_chars), "") +
    kpiCard("平均字数", fmtNum(st.avg_chars), "") +
    kpiCard("更新范围", (lo && hi) ? lo + " ~ " + hi : "—", "最早 ~ 最近");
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
    const selected = draftSel.has(String(r.qid));
    html += '<div class="dft-row' + (selected ? " sel" : "") + '" data-qid="' + esc(r.qid) + '">'
      + '<input type="checkbox" class="cb" data-qid="' + esc(r.qid) + '"' + (selected ? " checked" : "") + '>'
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
    toggleDraftSel(row, e.target.checked);
    updateDraftSelAll();
    return;
  }
  const r = (draftData.rows || []).find((x) => String(x.qid) === qid);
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

function toggleDraftSel(row, on) {
  const qid = row.dataset.qid;
  if (on && qid) draftSel.add(qid); else draftSel.delete(qid);
  row.classList.toggle("sel", on);
}

function updateDraftSelAll() {
  const n = draftSel.size;
  $("draftSelStatus").textContent = n ? "已选 " + n + " 个" : "";
  $("btnDraftsDelete").disabled = !n || activeListJobs.has("/api/drafts/delete");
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

function refreshDrafts() {
  return refreshList({
    path: "/api/drafts/refresh", buttons: ["btnDraftsRefresh", "btnDraftsRefresh2"],
    progress: draftProgress, unit: " 个",
    hint: "正在后台抓取草稿箱…（约 1-3 分钟）",
    initial: '<span class="spin"></span>正在后台抓取草稿箱…',
    finish(done, count) {
      if (done) {
        draftSel.clear();
        draftProgress.show("刷新完成，共 " + count + " 个草稿", "ok", 6000);
      }
      loadDrafts(true);
    },
  });
}

async function draftsDeleteSelected() {
  const path = "/api/drafts/delete";
  const qids = Array.from(draftSel);
  if (!qids.length || activeListJobs.has(path)) return;
  const visible = new Set(Array.from(document.querySelectorAll("#draftList .cb"), cb => cb.dataset.qid));
  const hidden = qids.filter(id => !visible.has(id)).length;
  const warning = hidden ? "\n其中有 " + hidden + " 个不在当前筛选结果中。" : "";
  if (!confirm("确认从知乎草稿箱删除 " + qids.length + " 个草稿？" + warning + "\n此操作不可恢复！")) return;
  $("btnDraftsDelete").disabled = true;
  try {
    const result = await runListJob(path, { qids }, s => {
      draftProgress.show('<span class="spin"></span>' + esc(s.progress || "删除中…"), "refreshing");
    });
    if (result.status === "done") {
      qids.forEach(id => draftSel.delete(id));
      draftProgress.show(esc(result.progress || ("已删除 " + (result.deleted || 0) + " 个")), "ok", 8000);
    } else {
      draftProgress.show("删除失败：" + esc(result.error || result.message), "err", 8000);
    }
    loadDrafts(true);
  } catch (error) {
    draftProgress.show("删除请求失败：" + esc(error.message), "err", 8000);
  } finally {
    updateDraftSelAll();
  }
}

/* ---------- 文风提炼 ---------- */

const profileSourceSel = $("profileSourceSel");
const btnProfile = $("btnProfile");
const btnGeneralProfile = $("btnGeneralProfile");

async function loadProfileSources() {
  try {
    const data = await getJson("/api/profile-sources");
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
  return startTask(body);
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

async function runCollect() {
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
  btnCollect.disabled = true;
  btnCollect.textContent = "采集中…";
  try {
    await startTask(body);
  } finally {
    btnCollect.disabled = false;
    btnCollect.textContent = "开始采集";
  }
}

btnCollect.addEventListener("click", runCollect);

/* ---------- 采集库管理 ---------- */

const libMask = $("libMask");
const libBody = $("libBody");
let libAuthors = [];

async function loadStoryLib() {
  try {
    const data = await getJson("/api/storylib");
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
      <div class="slib-author" data-author="${esc(a.name)}">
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
    const data = await getJson("/api/storylib?author=" + encodeURIComponent(author));
    return data.records || [];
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
      <div class="slib-item" data-url="${esc(rec.answer_url)}">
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

  if (act !== "del" && act !== "delOne") return;
  const item = act === "delOne" ? btn.closest(".slib-item") : null;
  const message = item
    ? '删除单条记录「' + item.querySelector(".t").textContent + '」？\n（不可恢复）'
    : '删除作者「' + author + '」的全部采集记录？\n（' + row.querySelector(".dt").textContent + '，不可恢复）';
  if (!confirm(message)) return;
  try {
    await postJson("/api/storylib", item ? { url: item.dataset.url } : { author }, "DELETE");
    if (item) {
      item.remove();
      if (!row.querySelector(".slib-item")) row.querySelector(".slib-detail")?.remove();
    }
    loadStoryLib();
    loadProfileSources();
  } catch (e) {
    alert("删除失败：" + e.message);
  }
});

$("btnManageLib").addEventListener("click", () => {
  libMask.classList.add("show");
  loadStoryLib();
});
bindDismiss("libMask", "libClose");

/* ---------- 首启引导（Edge → API Key → 知乎登录） ---------- */

let setupTimer = null;
let settingsPanelOpen = false;

async function setModeChoice(mode) {
  const data = await postJson("/api/mode", { mode });
  genMode = data.effective.mode;
  selectRadio("genMode", genMode);
  loadConfig();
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
      (uncertain ? "登录状态暂无法确认，请点击对应模型的‘检查登录’。" :
      (st.web_llm_logged_in ? "✓ 已登录。检查登录不会发送消息，回复情况以实际生成为准。" :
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

async function loadSetupStatus(allowFast) {
  try {
    let st = await getJson(allowFast ? "/api/setup/status?fast=1" : "/api/setup/status");
    // 首启快速探测命中已配置状态直接放行（2ms），仅在需要进一步实测 Web 登录态时才回退完整探测
    if (allowFast && st.setup_needed && st.edge_ok && st.zhihu_logged_in && !st.llm_configured && !st.web_llm_logged_in) {
      st = await getJson("/api/setup/status");
    }
    setupCache = st;
    if (st.version) $("setupVersion").textContent = "v" + st.version;
    if (!st.setup_needed && !manualGuideOpen) { hideSetupWizard(); return st; }
    if (!modelProviders.length) loadModels();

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
    // 只读登录和上次生成记录，打开设置不会拉起 Edge 或试发消息。
    const st = await getJson("/api/setup/status?fast=1");
    setupCache = st;
    renderWebDriverAccounts();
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
    const d = await postJson("/api/setup/zhihu-check");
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
    const result = await postJson("/api/setup/zhihu-login");
    if (!result.ok) throw new Error(result.detail || result.message || "无法启动登录");
    setZhihuLoginState("请在弹出的 Edge 窗口完成登录…", "");
    const st = await waitForLogin(status => !status.login_running, 3000);
    if (st.zhihu_login_stale || !st.zhihu_logged_in) {
      setZhihuLoginState("登录未完成：" + (st.zhihu_login_stale_reason || st.login_error || "请重试"), "err");
    } else {
      setZhihuLoginState("✓ 已登录（正在实测确认…）", "ok");
      await checkZhihuLogin();
    }
  } catch (e) {
    setZhihuLoginState("登录请求失败：" + e.message, "err");
  } finally {
    btn.disabled = false;
  }
}

onClick("btnZhihuCheck", checkZhihuLogin);
onClick("btnZhihuRelogin", reloginZhihu);

function openSettingsPanel() {
  hideSetupWizard();
  settingsPanelOpen = true;
  $("settingsMask").classList.add("show");
  if (window.AutoQuillShell) window.AutoQuillShell.selectSettingsTab("model");
  loadConfig(); loadModels(); loadMode(); loadBrowserMode();
  loadAuthors(); loadQuestionSource();
  loadLauncherSettings();
  refreshZhihuLoginState();
}

window.closeSettingsPanel = () => {
  settingsPanelOpen = false;
  $("settingsMask").classList.remove("show");
};

$("btnSetup").addEventListener("click", openSettingsPanel);
$("btnOpenSettingsModels").addEventListener("click", openSettingsPanel);

bindDismiss("settingsMask", "settingsClose", window.closeSettingsPanel);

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

let blockedUpdate = null;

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
    if (blockedUpdate && (d.error || d.latest === blockedUpdate.version)) {
      alert([d.error, blockedUpdate.error].filter(Boolean).join("\n"));
      return;
    }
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
    if (blockedUpdate && info.latest === blockedUpdate.version) return;
    const btn = $("btnUpdate");
    if (info.has_update && !info.error && !btn.disabled && !btn.dataset.staged && !_updTimer) {
      showAvailableUpdate(info);
    }
  } catch (e) { /* 后台检查失败保持静默，用户仍可手动检查。 */ }
}

/* ---------- 一键更新：下载 → 校验 → 安装 → 重启 ---------- */

let _updTimer = null;

async function loadRollbackVersions() {
  const load = $("btnRollbackVersions"), select = $("rollbackVersion");
  const submit = $("btnRollback"), hint = $("rollbackHint");
  load.disabled = true;
  select.hidden = submit.hidden = submit.disabled = true;
  hint.textContent = "正在查询 GitHub 正式版…";
  try {
    const d = await readApiJson(await fetch("/api/update/rollback/versions"));
    if (!d.ok) throw new Error(d.message || "请稍后重试");
    if (!d.versions.length) {
      hint.textContent = "当前 v" + d.current + "，暂无可回退的历史正式版。";
      return;
    }
    select.replaceChildren(new Option("选择历史版本", ""));
    for (const version of d.versions) select.add(new Option("v" + version, version));
    select.dataset.current = d.current;
    select.hidden = submit.hidden = false;
    load.textContent = "刷新列表";
    hint.textContent = "当前 v" + d.current + "。" + (d.source === "catalog"
      ? "GitHub 查询暂不可用，已列出内置核验过的版本。下载仍需联网。"
      : "回退保留本机数据，旧版可能不支持新设置。");
    select.focus();
  } catch (e) {
    hint.textContent = e.message;
  } finally {
    load.disabled = false;
  }
}

async function startRollback() {
  const select = $("rollbackVersion"), target = select.value;
  const load = $("btnRollbackVersions"), submit = $("btnRollback");
  const btn = $("btnUpdate"), hint = $("rollbackHint");
  if (!target || submit.disabled) return;
  if (btn.disabled || _updTimer) {
    hint.textContent = "正在检查或安装其他版本，请稍候。";
    return;
  }
  if (!confirm(`确认从 v${select.dataset.current} 回退到 v${target}？\n\n`
    + "下载并校验通过后，当前任务会停止，程序将覆盖安装并自动重启。\n"
    + "本机配置、登录状态和草稿会保留。旧版可能不支持新设置，请先保存正在编辑的内容。")) return;
  load.disabled = select.disabled = submit.disabled = btn.disabled = true;
  hint.textContent = "正在核对 v" + target + " 的发布信息和校验值…";
  try {
    const d = await readApiJson(await fetch("/api/update/rollback", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ version: target, confirmed: true }),
    }));
    if (!d.ok) throw new Error(d.message || "请重新选择版本");
    delete btn.dataset.staged;
    btn.classList.remove("update-available");
    btn.textContent = "准备回退至 v" + target + "…";
    hint.textContent = "已开始回退至 v" + target + "，进度显示在顶部更新按钮。";
    window.closeSettingsPanel();
    pollUpdateStatus(target);
  } catch (e) {
    hint.textContent = "无法开始回退：" + e.message;
    btn.disabled = false;
  } finally {
    load.disabled = select.disabled = submit.disabled = false;
  }
}

$("btnRollbackVersions").addEventListener("click", loadRollbackVersions);
$("rollbackVersion").addEventListener("change", () => {
  $("btnRollback").disabled = !$("rollbackVersion").value;
});
$("btnRollback").addEventListener("click", startRollback);

function completedUpdateText(st) {
  const label = st.operation === "restart" ? "已重启" : st.operation === "rollback" ? "已回退至" : "已更新至";
  return label + " v" + st.running_version;
}

function canSuggestInstaller(st) {
  return st.installer_exists && st.sha256 && !["security_blocked", "missing_program", "preflight_failed"].includes(st.phase);
}

function rememberSecurityBlock(st) {
  if (st.phase === "security_blocked") {
    blockedUpdate = {version: st.version, error: st.error};
    $("btnUpdate").classList.remove("update-available");
  }
}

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
    const action = st.operation === "rollback" ? "回退" : "更新";
    if (st.stage === "downloading" || (dl.running && !["staged", "applying"].includes(st.stage))) {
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
      btn.textContent = action + "失败";
      rememberSecurityBlock(st);
      let msg = action + "失败：" + (st.error || "未知原因");
      if (canSuggestInstaller(st)) {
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
      btn.textContent = completedUpdateText(st);
      btn.title = "当前运行版本 v" + st.running_version;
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
      btn.textContent = completedUpdateText(st);
    } else if (st.stage === "failed") {
      rememberSecurityBlock(st);
      const key = "aq-update-result-" + (st.attempt_id || st.updated_at);
      if (!localStorage.getItem(key)) {
        localStorage.setItem(key, "1");
        const action = st.operation === "rollback" ? "回退" : "更新";
        alert("上次" + action + "未完成：" + st.error + "\n\n当前运行版本：v" + st.running_version
          + (canSuggestInstaller(st) ? "\n安装包已保留：\n" + st.installer : ""));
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
    await postJson("/api/setup/apikey", { provider: $("setupProviderSel").value, api_key: key });
    const td = await postJson("/api/setup/test-api");
    if (td.ok) {
      $("keyOk").textContent = "已保存，连接测试成功：" + td.detail;
      $("setupApiKey").value = "";
      await setModeChoice("api").catch(() => {});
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

async function startSetupLogin(web) {
  const button = $(web ? "btnWebLogin" : "btnZhihuLogin");
  const prefix = web ? "web" : "zhihu";
  const driver = setupCache?.web_driver || webDriverCurrent;
  const label = button.textContent;
  button.disabled = true;
  button.textContent = "登录引导中，请在弹出的 Edge 窗口完成…";
  $(prefix + "Err").textContent = $(prefix + "Ok").textContent = "";
  try {
    if (web) {
      if (!driver) throw new Error("尚未加载模型配置，请重试");
      await postJson("/api/setup/web-login", { name: driver });
      // 账号仍处登录过程中，模式预检可能暂时拒绝切换。继续等登录线程结束。
      await setModeChoice("web").catch(() => {});
    } else {
      await postJson("/api/setup/zhihu-login");
    }
    clearInterval(setupTimer);
    setupTimer = setInterval(pollSetupStatus, 2500);
  } catch (e) {
    $(prefix + "Err").textContent = e.message;
    button.disabled = false;
    button.textContent = label;
  }
}

onClick("btnWebLogin", () => startSetupLogin(true));
onClick("btnZhihuLogin", () => startSetupLogin(false));

/* ---------- 任务运行 ---------- */

function connectSSE() {
  if (es) es.close();
  es = new EventSource("/api/events");
  for (const type of ["stage", "result", "error", "log", "run_end"]) {
    es.addEventListener(type, e => handleLogEvent(e, type === "log" ? "" : type));
  }
  es.addEventListener("progress", (e) => {
    if (taskState !== "running") return;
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
    const genChars = p.chars;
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
    statusVersion++;
    statusPending = false;
    setState(s.state, s.message, s.guide_needed);
    if (["done", "error", "stopped", "timeout"].includes(s.state)) {
      refreshTaskLists();
      pollTaskProgress(false, true);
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
  return startTask(body);
}

function reportTaskError(message) {
  addLog(message, "error");
  window.AutoQuillShell?.showToast(message, "err", 6000);
}

async function startTask(body) {
  $("logBox").innerHTML = "";
  formatScore = null;
  try {
    await postJson("/api/run", body);
    ++statusVersion;
    statusPending = false;
    connectSSE();
    if (window.AutoQuillShell) window.AutoQuillShell.setLogDrawer(true);
  } catch (e) {
    reportTaskError((e.status ? "启动失败：" : "无法连接服务：") + e.message);
  }
}

async function stop() {
  const button = $("btnStop");
  button.disabled = true;
  try {
    const result = await postJson("/api/stop");
    if (result.ok === false) throw new Error(result.message || "服务端拒绝停止");
    addLog(result.message || "已发送停止请求…", "error");
  } catch (e) {
    reportTaskError("停止请求失败：" + e.message);
  } finally {
    button.disabled = !["running", "stopping"].includes(taskState);
  }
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
bindDismiss("modalMask", "modalClose");

(async () => {
  document.addEventListener("DOMContentLoaded", () => applyLeftMode(window.currentLeftMode), { once: true });
  $("leftModeSel").addEventListener("change", (e) => applyLeftMode(e.target.value));
  initTunables();
  // 草稿箱素材
  onClick("btnDraftsRefresh", refreshDrafts);
  onClick("btnDraftsRefresh2", refreshDrafts);
  $("draftSelAll").addEventListener("change", (e) => {
    const on = e.target.checked;
    document.querySelectorAll("#draftList .cb").forEach((cb) => {
      cb.checked = on;
      toggleDraftSel(cb.closest(".dft-row"), on);
    });
    updateDraftSelAll();
  });
  onClick("draftList", onDraftListClick);
  onClick("btnDraftsDelete", draftsDeleteSelected);
  bindDismiss("draftViewMask", "draftViewClose");
  // 按需懒加载：隐藏页签（手动运行 / 文风蒸馏 / 系统设置 / 历史日志）延后到首次访问或抽屉展开
  loadSetupStatus(true);  // 优先走 fast=1，2ms 完成首启判定
  restoreUpdateStatus().then(checkUpdateOnStartup);
  await pollTaskProgress(true);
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
  bindDismiss("feedbackMask", "feedbackClose", close);

  submit.addEventListener("click", async () => {
    const t = text.value.trim();
    if (!t) { msg.textContent = "请先填写问题描述"; text.focus(); return; }
    submit.disabled = true;
    msg.textContent = "提交中…";
    try {
      const d = await postJson("/api/feedback", { text: t, category: cat.value, context: ctx.value.trim() });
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
