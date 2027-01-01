"use strict";

// 版本时间窗和真实反馈的本地可视化。网络抓取只由用户主动点击触发。
window.AutoQuillEvolution = (() => {
  const PAGE_SIZE = 50;
  let data = null, archive = null, view = "release", selected = null, distribution = null;
  let requestNumber = 0, archiveLoadedAt = 0, evoPage = 1;
  let lastQueryKey = "", lastLoadedAt = 0, loadAbort = null;
  const metricNames = {likes: "赞同", reads: "阅读", comments: "评论", collects: "收藏", favors: "喜欢"};
  const reasons = {daily_release_window: "按发布日推定", time_window: "按发布时间推定", boundary_ambiguous: "处于版本边界", before_history: "早于可用版本历史", missing_publish_time: "缺少发布时间", missing_public_snapshot: "缺少公开快照", verified_chain: "证据已确认", manual: "人工确认", manual_clear: "人工清除", missing_content_evidence: "缺少正文一致性证据", missing_generation: "缺少生成记录", ambiguous_generation: "生成记录有歧义", conflicting_receipt: "发布回执冲突"};
  const el = (id) => document.getElementById(id);
  const h = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const num = (v) => v == null ? "—" : Number(v).toLocaleString("zh-CN", {maximumFractionDigits: 1});
  const key = () => data?.metric || el("evoMetric").value || "likes";
  const name = () => metricNames[key()] || "赞同";
  const releases = () => data?.releases || [], nodes = () => data?.nodes || [];
  const metric = (a) => a.horizon_observation?.metrics || a.horizon_observation || {};
  const selectedRelease = () => releases().find((r) => r.tag === selected);
  const selectedNode = () => nodes().find((n) => n.id === selected);
  const item = () => view === "release" ? selectedRelease() : selectedNode();
  const currentMetrics = () => view === "release" ? (selectedRelease()?.time_metrics || {}) : (selectedNode()?.metrics || {});
  const releaseDate = (r) => r.released_at || r.date || "时间未知";
  const sourceLabel = (source) => ({"github-release":"GitHub Release", "git-tag":"Git 标签时间（估计）", "git-commit":"Git 提交时间（估计）", "git-date-estimate":"Git 日期（时间未知）", "synthetic-ui":"合成测试时间", "build-time-estimate":"构建时间（估计）", "working-tree":"本地待发布"}[source] || source || "本地 Git 历史");
  const versionOf = (a) => a.attributed_version || a.time_attribution?.version || "";
  const belongs = (a) => view === "release"
    ? (selectedRelease()?.time_article_ids || []).includes(a.aid)
    : a.node_id === selected;
  const publicLink = (url) => { try { const p = new URL(url); return p.protocol === "https:" && /(^|\.)zhihu\.com$/.test(p.hostname) ? p.href : ""; } catch (_) { return ""; } };

  function archiveText(a) {
    if (!a) return "尚未读取本地快照状态。";
    const state = a.today_status === "recorded" ? "今日已记录" : a.today_status === "missing" ? "今日缺失" : "今日待记录";
    const gaps = Array.isArray(a.missing_dates) && a.missing_dates.length ? " · 缺口 " + a.missing_dates.slice(0, 6).join("、") + (a.missing_dates.length > 6 ? " 等" : "") : " · 无已发现缺口";
    const stateCount = a.state_import_count ? " · 旧台账归档 " + num(a.state_import_count) + " 条" : "";
    return state + " · " + num(a.snapshot_count || 0) + " 份快照 · " + num(a.day_count || 0) + " 个记录日 · 最近成功 " + (a.last_success_date || "暂无") + " · 连续 " + num(a.consecutive_days || 0) + " 天" + stateCount + gaps;
  }
  function renderArchive() {
    [el("evoArchiveSummary"), el("autoArchiveStatus")].forEach((box) => { if (box) box.textContent = archiveText(archive); });
    const state = el("evoArchiveState"); if (state) state.textContent = archive ? (archive.today_status === "recorded" ? "已记录" : archive.today_status === "missing" ? "今日缺失" : "待记录") : "";
    const warnings = [];
    if (archive?.invalid_count) warnings.push("校验异常 " + num(archive.invalid_count) + " 份，已跳过，不参与重算。");
    if (archive?.legacy_count) warnings.push("历史导入 " + num(archive.legacy_count) + " 份；仅知日期，完整性未知，不补造采集时刻。");
    if (archive?.state_import_count) warnings.push("旧台账观测归档 " + num(archive.state_import_count) + " 条；不计为新的采集。");
    if (Array.isArray(archive?.warnings)) warnings.push(...archive.warnings);
    if (Array.isArray(archive?.missing_dates) && archive.missing_dates.length) warnings.push("缺口日期：" + archive.missing_dates.slice(0, 30).join("、"));
    const latest = archive?.refreshes?.latest;
    const success = archive?.refreshes?.last_success;
    if (success) warnings.push("最近成功：" + String(success.finished_at || success.observed_at || "").replace("T", " ").slice(0, 19) + " · " + num(success.count || 0) + " 条");
    if (latest && ["error", "failed", "interrupted", "stopped"].includes(latest.status)) warnings.push("最近失败：" + String(latest.finished_at || latest.started_at || "").replace("T", " ").slice(0, 19) + " · " + (latest.message || latest.error || "未完成"));
    const text = warnings.join("\n") || "未发现校验异常。缺口只表示当天没有可用快照，不代表当天没有发表内容。";
    [el("evoArchiveWarnings"), el("autoArchiveWarnings")].forEach((box) => { if (box) box.textContent = text; });
    [el("evoArchive"), el("autoArchiveGaps")].forEach((box) => { if (box) box.hidden = false; });
  }
  async function loadArchive(force) {
    if (!force && archiveLoadedAt && Date.now() - archiveLoadedAt < 60000) return archive;
    try { const r = await fetch("/api/evolution/archive"); if (!r.ok) throw new Error("HTTP " + r.status); archive = await r.json(); archiveLoadedAt = Date.now(); renderArchive(); }
    catch (error) { const box = el("evoArchiveSummary"); if (box) box.textContent = "本地快照状态读取失败：" + error.message; }
    return archive;
  }
  async function rebuildArchive(button) {
    if (button) { button.disabled = true; button.textContent = "重建中…"; }
    try { const r = await fetch("/api/evolution/rebuild", {method:"POST", headers:{"Content-Type":"application/json"}, body:"{}"}); const v = await r.json(); if (!r.ok || !v.ok) throw new Error(v.message || "本地重建未完成"); archive = v.archive || archive; archiveLoadedAt = Date.now(); renderArchive(); if (!await load(true)) throw new Error("归档已保存，但演进结果读取失败，请重试"); const box = button?.id === "autoArchiveRebuild" ? el("autoArchiveStatus") : el("evoStatus"); if (box) box.textContent = "本地快照更新完成。" + (archiveText(archive) || ""); }
    catch (error) { const box = button?.id === "autoArchiveRebuild" ? el("autoArchiveStatus") : el("evoStatus"); if (box) { box.textContent = "本地快照更新未完成：" + error.message; box.classList.add("evo-error"); } }
    finally { if (button) { button.disabled = false; button.textContent = "从本地快照更新"; } }
  }

  async function load(force) {
    const q = new URLSearchParams({
      horizon: el("evoHorizon").value,
      metric: el("evoMetric").value,
      since: el("evoSince").value,
      until: el("evoUntil").value,
      attribution_basis: "publication",
      compact: "1",
    });
    const qKey = q.toString();
    if (!force && data && lastQueryKey === qKey && Date.now() - lastLoadedAt < 60000) {
      if (distribution) {
        requestAnimationFrame(() => {
          if (!el("pane-evolution").hidden && distribution) distribution.resize();
        });
      }
      return true;
    }
    const request = ++requestNumber;
    if (loadAbort) { try { loadAbort.abort(); } catch (_) {} }
    loadAbort = typeof AbortController !== "undefined" ? new AbortController() : null;
    el("evoStatus").textContent = "正在读取本地版本、时间窗和反馈记录…";
    el("evoStatus").classList.remove("evo-error");
    try {
      const response = await fetch("/api/evolution/feedback?" + qKey, loadAbort ? { signal: loadAbort.signal } : undefined);
      if (!response.ok) throw new Error("读取失败（HTTP " + response.status + "）");
      const result = await response.json();
      if (request !== requestNumber) return false;
      data = result;
      lastQueryKey = qKey;
      lastLoadedAt = Date.now();
      evoPage = 1;
      archive = result.archive || archive;
      if (archive) { archiveLoadedAt = Date.now(); renderArchive(); }
      const ids = (view === "release" ? releases() : nodes()).map((x) => view === "release" ? x.tag : x.id);
      if (!ids.includes(selected)) selected = ids.at(-1) || null;
      render(); return true;
    } catch (error) {
      if (error && error.name === "AbortError") return false;
      if (request === requestNumber) { el("evoStatus").textContent = "读取未完成：" + error.message + "。可点击从本地快照更新重试。"; el("evoStatus").classList.add("evo-error"); }
      return false;
    }
  }

  const reviewTime = stamp => stamp ? h(String(stamp).replace("T", " ").slice(0,16)) : "—";
  function renderWritingReview() {
    if (!el("writingReview")) return;
    const pick = el("reviewStrategy").value, channel = el("reviewChannel").value;
    const rows = (data?.writing_history || []).filter(r =>
      (!pick || r.strategy === pick) && (!channel || r.channel === channel));
    el("reviewCount").textContent = rows.length + " 篇";
    el("reviewStage").textContent = "按发布后第 " + data.horizon + " 天的" + name() + "中位数比较，缺少观测不计入。";
    const groups = new Map();
    rows.forEach(row => {
      const id = row.strategy + "/" + row.channel;
      if (!groups.has(id)) groups.set(id, {label:row.label, channel:row.channel, samples:[], posts:0});
      const g = groups.get(id);
      if (row.status === "已发布" || row.status === "已发待反馈") g.posts++;
      const v = row.stage?.[key()];
      if (Number.isFinite(v)) g.samples.push(v);
    });
    const route = v => ({web:"网页",api:"API"})[v] || "未知";
    el("reviewGroups").innerHTML = Array.from(groups.keys()).sort().map(id => {
      const g = groups.get(id), s = g.samples.sort((a,b) => a - b);
      const i = Math.floor(s.length/2);
      const median = s.length ? (s[i] + s[s.length - 1 - i])/2 : null;
      return `<div><span>${h(g.label)} · ${route(g.channel)}</span>
        <strong>${num(median)}</strong><small>${s.length} 篇有观测 / ${g.posts} 篇已发</small></div>`;
    }).join("");
    el("reviewItems").innerHTML = rows.length ? `<table class="evo-table"><thead>
      <tr><th>作品</th><th>写法与模型</th><th>创作 / 发布</th>
      <th class="evo-num">阅读</th><th class="evo-num">赞同</th><th class="evo-num">收藏</th><th class="evo-num">评论</th></tr>
      </thead><tbody>${rows.map(row => {
        const link = publicLink(row.url);
        const label = link ? `<a href="${h(link)}" target="_blank" rel="noopener">${h(row.title)} ↗</a>` : h(row.title);
        const model = [row.provider,row.model].filter(Boolean).join(" · ") || "未识别模型";
        const stageMetric = row.stage?.[key()];
        const hint = stageMetric == null ? "" : " · 第 " + row.stage.age_days + " 天" + name() + " " + num(stageMetric);
        return `<tr><td><span class="evo-title">${label}</span><small>${h(row.status + hint)}</small></td>
          <td>${h(row.label)} · ${route(row.channel)}<small>${h(model)}</small></td>
          <td class="reviewDates">${reviewTime(row.created_at)}<small>${reviewTime(row.published_at)}</small></td>
          ${["reads","likes","collects","comments"].map(k => `<td class="evo-num">${num(row.latest?.[k])}</td>`).join("")}</tr>`;
      }).join("")}</tbody></table>` : '<p class="evo-muted">没有匹配的创作记录。从 7.3.1 开始记录每篇新稿的写法与通道。</p>';
  }
  ["reviewStrategy","reviewChannel"].forEach(id => el(id)?.addEventListener("change", () => {
    if (data) renderWritingReview();
  }));

  function render() {
    renderWritingReview();
    const quality = data.quality || {}, records = data.articles || [];
    el("evoStatus").textContent = "当前 v" + data.current_version + " · " + releases().length + " 个每日版本节点 · " + num(quality.public_articles || records.filter((a) => a.observations?.length).length) + " 篇公开作品 · 按发布日推定 " + num(quality.time_attributed || 0) + " 篇 · 方案已确认 " + num(quality.confirmed || 0) + " 篇";
    const warnings = [...(data.warnings || [])];
    if (quality.time_ambiguous) warnings.push("版本边界未归属 " + num(quality.time_ambiguous) + " 篇");
    if (quality.time_unassigned) warnings.push("未能按时间窗归属 " + num(quality.time_unassigned) + " 篇");
    if (quality.unavailable?.followers) warnings.push("关注归属：" + quality.unavailable.followers);
    if (quality.unavailable?.per_run_hour) warnings.push("每小时回报不可用：" + quality.unavailable.per_run_hour);
    el("evoWarnings").hidden = !warnings.length; el("evoWarnings").textContent = warnings.join("；");
    el("evoWindowNote").textContent = "阶段成绩使用发布后第 " + data.horizon + "～" + (data.horizon + 3) + " 天内最接近目标日的一次实际观测。没有窗口内观测时保持缺失，不反推历史成绩。";
    const sync = data.release_sync || {};
    el("evoSyncStatus").textContent = sync.synced_at ? "版本时间最近同步：" + String(sync.synced_at).replace("T", " ").slice(0, 16) + " · " + num(sync.count) + " 个版本" : "版本时间来自随包历史；可同步 GitHub 发布时间";
    feedback(); timeline(); detail(); articles();
  }

  function feedback() {
    const refreshes = data.refreshes || {}, good = refreshes.last_success, latest = refreshes.latest, names = {done:"完成", error:"失败", running:"进行中", stopped:"已停止", interrupted:"上次中断"};
    el("evoFeedbackStatus").textContent = good ? "最近成功采集：" + String(good.observed_at || "时间未知").replace("T", " ").slice(0, 19) + " · " + num(good.count) + " 篇；从知乎更新只会新增当前观测，不改写过往成绩。" : latest ? "最新采集尝试：" + (names[latest.status] || latest.status) + " · " + (latest.message || "尚无成功观测") : "尚无每日采集节点；可先从知乎更新反馈，或浏览已保存的历史快照。";
    if (good && latest && latest.id !== good.id) {
      el("evoFeedbackStatus").textContent += " 最新尝试：" + (names[latest.status] || latest.status) + " · " + (latest.message || "");
    }
    const q = data.quality || {};
    el("evoFeedbackStatus").textContent += " 最新观测：" + (q.latest_observed_at || "暂无") + "；距今 " + num(q.stale_days) + " 天。";
    const followers = data.account_followers || {}, accounts = followers.accounts || [];
    if (accounts.length === 1) {
      const account = accounts[0];
      el("evoFeedbackStatus").textContent += " 账号关注：" + num(account.latest_count)
        + "（" + account.latest_date + "）；"
        + (account.change === "observed"
          ? account.earliest_date + " 至 " + account.latest_date + " 净变化 " + (account.net_change > 0 ? "+" : "") + num(account.net_change) + "。"
          : "已留存首次观测，净变化待后续观测。")
        + " 账号观测独立于作品日期筛选，不归因到单篇。";
    } else if (accounts.length > 1) {
      el("evoFeedbackStatus").textContent += " 已分别记录 " + accounts.length + " 个账号的关注观测，未合并统计。";
    }
    el("evoRefreshNodes").innerHTML = (refreshes.history || []).map((x) => "<p>" + h(String(x.observed_at || x.finished_at || x.started_at || "").replace("T", " ").slice(0,19)) + " · " + (x.source === "automation" ? "每日自动采集" : "手动采集") + " · " + h(names[x.status] || x.status) + " · " + (x.status === "done" ? num(x.count) + " 篇" : h(x.message || "")) + "</p>").join("") || "暂无采集记录。";
  }

  function timeline() {
    const values = view === "release" ? [...releases()].reverse() : [...nodes()].reverse();
    el("evoListTitle").textContent = view === "release" ? "每日版本节点" : "写作方案阶段";
    el("evoListHint").textContent = view === "release" ? "最小评价间隔为自然日；同日发布合并到当天最后版本，作品按发布日归属。" : "方案视图只展示有明确生成／人工归属的证据链。";
    el("evoNodeList").innerHTML = values.map((x) => {
      const id = view === "release" ? x.tag : x.id;
      const m = view === "release" ? (x.time_metrics || {}) : (x.metrics || {});
      const count = view === "release" ? (x.time_article_ids || []).length : (x.article_ids || []).length;
      const when = view === "release" ? String(x.evaluation_date || releaseDate(x)).replace("T", " ").slice(0, 16)
        : (x.source === "runtime" ? "已记录试用" : "历史代码");
      const sampleLabel = view === "release" ? num(x.release_count || 1) + " 版合并 · " + num(count) + " 篇归属" : num(count) + " 篇证据归属";
      return '<button class="evo-time-item ' + (id === selected ? "sel" : "") + '" data-evo-node="' + h(id) + '"><span class="evo-time-dot"></span><span class="evo-time-main"><b>' + h(view === "release" ? x.tag : (x.label || x.id)) + '</b><small>' + h(when) + '</small></span><span class="evo-time-score">' + h(m.median == null ? "等待样本" : name() + "中位数 " + num(m.median)) + '<small>' + sampleLabel + '</small></span></button>';
    }).join("") || '<p class="evo-muted">尚无可展示的版本或方案记录。</p>';
  }

  function detail() {
    const x = item(); if (!x) { el("evoDetail").innerHTML = '<p class="evo-muted">尚无可查看的记录。</p>'; return; }
    const m = currentMetrics(), release = selectedRelease(), ids = view === "release" ? (release.time_article_ids || []) : (x.article_ids || []);
    const timing = view === "release" ? '<p class="evo-detail-time">评价日：' + h(x.evaluation_date || "未知") + ' · 当天最后发布：' + h(String(releaseDate(x)).replace("T"," ").slice(0,19)) + ' · ' + h(sourceLabel(x.release_time_source)) + '<br>评价区间：' + h(String(x.interval_start || "未知").replace("T"," ").slice(0,19)) + " 至 " + h(String(x.interval_end || "暂无后续发布日").replace("T"," ").slice(0,19)) + "</p>" : "";
    const link = view === "release" ? '<a class="evo-release-link" target="_blank" rel="noopener" href="https://github.com/large-su/AutoQuill/releases/tag/' + encodeURIComponent(x.tag) + '">查看 GitHub Release ↗</a>' : "";
    const included = (x.included_releases || []).map((release) => '<li><a target="_blank" rel="noopener" href="https://github.com/large-su/AutoQuill/releases/tag/' + encodeURIComponent(release.tag) + '">' + h(release.tag || release.version) + ' ↗</a> · ' + h(String(release.released_at || "").replace("T", " ").slice(0,19)) + ' · ' + h(release.summary || "无摘要") + '</li>').join("");
    const releaseDetails = view === "release" ? '<details><summary>当天合并的 ' + num(x.release_count || 1) + ' 次发布</summary><ul>' + (included || '<li>仅保留当天最后版本记录。</li>') + '</ul></details>' : "";
    el("evoDetail").innerHTML = '<div class="evo-detail-kicker">' + (view === "release" ? "按发布日推定" : "证据链归属") + '</div><h3>' + h(view === "release" ? x.tag : (x.label || x.id)) + '</h3>' + timing + '<p class="evo-muted">' + h(view === 'release' && x.release_count > 1 ? '同日 ' + x.release_count + ' 个版本的全部改动已合并，可展开下方记录查看。' : (x.summary || x.summaries?.[0] || '暂无改动摘要')) + '</p><dl><div><dt>' + name() + '中位数</dt><dd>' + num(m.median) + '</dd></div><div><dt>P25 · 较低四分位</dt><dd>' + num(m.p25) + '</dd></div><div><dt>阶段有效观测</dt><dd>' + num(m.observed) + '</dd></div><div><dt>归属作品</dt><dd>' + num(ids.length) + '</dd></div></dl>' + link + releaseDetails + '<details><summary>数据口径与缺失</summary><p>最小评价间隔为自然日：同日所有版本并入当天最后发布的版本节点，作品按发布日归属。已归属 ' + num(m.assigned ?? ids.length) + ' 篇；有效观测 ' + num(m.observed) + ' 篇；尚未成熟 ' + num(m.immature) + ' 篇；缺少阶段指标 ' + num(m.missing) + ' 篇。篇均 ' + num(m.mean) + '，最高篇占比 ' + (m.top_share == null ? '—' : num(m.top_share * 100) + '%') + '。方案视图保留生成证据与人工方案归属。缺失指标与未成熟作品不按零处理。</p></details>';
  }

  function articles(skipChart) {
    const all = data.articles || [];
    const values = el("evoOnlySelected").checked ? all.filter(belongs) : all;
    if (!values.length) {
      el("evoArticles").innerHTML = '<p class="evo-muted" style="padding:14px">当前筛选没有作品。可取消“只看所选版本或方案”查看全部记录。</p>';
      if (!skipChart) chart([]);
      return;
    }
    const pages = Math.max(1, Math.ceil(values.length / PAGE_SIZE));
    if (evoPage > pages) evoPage = pages;
    if (evoPage < 1) evoPage = 1;
    const start = (evoPage - 1) * PAGE_SIZE;
    const end = Math.min(start + PAGE_SIZE, values.length);
    const pageRows = values.slice(start, end);
    const optionsHtml = ['<option value="">未确认方案</option>'].concat(
      nodes().map((n) => '<option value="' + h(n.id) + '">' + h(n.label || n.id) + '</option>')
    ).join("");
    const pagerHtml = pages > 1
      ? '<div class="evo-pager"><span>第 <b>' + (start + 1) + '–' + end + '</b> 篇 / 共 <b>' + num(values.length) + '</b> 篇</span>'
        + '<div class="evo-pager-ops">'
        + '<button type="button" class="btn ghost xs" data-evo-page="prev"' + (evoPage <= 1 ? ' disabled' : '') + '>‹ 上一页</button>'
        + '<span class="evo-pg-no">' + evoPage + ' / ' + pages + '</span>'
        + '<button type="button" class="btn ghost xs" data-evo-page="next"' + (evoPage >= pages ? ' disabled' : '') + '>下一页 ›</button>'
        + '</div></div>'
      : '';
    const rowsHtml = pageRows.map((a) => {
      const link = publicLink(a.url);
      const title = link ? '<a class="evo-title" href="' + h(link) + '" target="_blank" rel="noopener">' + h(a.title || "未命名作品") + " ↗</a>" : '<span class="evo-title">' + h(a.title || "未命名作品") + "</span>";
      const time = a.time_attribution || {}, version = versionOf(a);
      const status = a.horizon_observation && metric(a)[key()] != null ? "第 " + num(a.horizon_observation.age_days) + " 天实际观测" : a.age_days != null && a.age_days < data.horizon ? "尚未到观察日" : "缺少窗口内有效观测";
      const inference = (reasons[time.reason] || reasons[a.attribution_reason] || "待核对") + (time.precision ? " · " + ({day:"日", minute:"分钟", second:"秒"}[time.precision] || time.precision) + "精度" : "") + (time.source ? " · " + sourceLabel(time.source) : "");
      const evidence = reasons[a.attribution_reason] || "生成证据待确认";
      return '<tr><td>' + title + '<span class="evo-muted">' + h(a.publish_time || a.publish_date || "发布时间未知") + (a.generation_version ? " · 生成记录 v" + h(String(a.generation_version).replace(/^v/, "")) : "") + '</span></td><td><span class="evo-state ' + (version ? "confirmed" : "") + '">' + h(version || reasons[time.reason] || reasons[a.attribution_reason] || "待核对") + '</span><small class="evo-muted">' + h(inference) + '</small></td><td class="evo-num">' + num((a.latest?.metrics || a.latest || {})[key()]) + '</td><td class="evo-num">' + num(metric(a)[key()]) + '</td><td>' + h(status) + '</td><td><div class="evo-assignment-box"><select class="evo-assignment" data-evo-aid="' + h(a.aid) + '">' + optionsHtml + '</select><button class="btn ghost" data-evo-save="' + h(a.aid) + '">确认</button></div><small class="evo-muted">' + h(evidence) + '</small></td></tr>';
    }).join("");
    el("evoArticles").innerHTML = pagerHtml + '<table class="evo-table"><thead><tr><th>作品 / 发布时间</th><th>版本归属</th><th class="evo-num">当前' + name() + '</th><th class="evo-num">阶段' + name() + '</th><th>观测状态</th><th>方案证据</th></tr></thead><tbody>' + rowsHtml + "</tbody></table>" + pagerHtml;
    // O(N) 单次遍历设置下拉选中值（取代旧 O(N²) 百万级 DOM 查找）
    const nodeByAid = new Map(pageRows.map((a) => [String(a.aid), a.node_id || ""]));
    el("evoArticles").querySelectorAll("select[data-evo-aid]").forEach((s) => {
      s.value = nodeByAid.get(s.dataset.evoAid) || "";
    });
    if (!skipChart) chart(values);
  }

  function chart(values) {
    const samples = values.filter((a) => belongs(a) && metric(a)[key()] != null).sort((a,b) => metric(a)[key()] - metric(b)[key()]);
    el("evoDistribution").hidden = !samples.length;
    if (!samples.length || !window.echarts) return;
    if (!distribution) distribution = echarts.init(el("evoDistribution"));
    distribution.setOption({
      animation: false,
      title: { text: "所选" + (view === "release" ? "版本" : "方案") + " · 每篇作品阶段" + name(), textStyle: { color: "#e8eef8", fontSize: 12.5, fontWeight: 600 }, left: 6, top: 6 },
      tooltip: {
        trigger: "axis",
        backgroundColor: "rgba(15, 21, 33, 0.96)",
        borderColor: "rgba(99, 102, 241, 0.35)",
        textStyle: { color: "#edf2fb", fontSize: 12 },
        formatter: (ps) => {
          const item = ps && ps[0];
          if (!item) return "";
          const art = samples[item.dataIndex];
          return '<div style="font-weight:600;max-width:260px;white-space:normal">' + h(art?.title || "作品 #" + (item.dataIndex + 1)) + '</div>'
            + '<div style="color:#93a3c0;font-size:11px;margin-top:3px">阶段' + h(name()) + '：<b>' + num(item.value) + '</b></div>';
        },
      },
      grid: { left: 48, right: 18, top: 42, bottom: 28 },
      xAxis: { type: "category", data: samples.map((_, i) => i + 1), axisLabel: { color: "#8896b3", fontSize: 11 }, axisLine: { lineStyle: { color: "#253048" } }, axisTick: { show: false } },
      yAxis: { type: "value", axisLabel: { color: "#8896b3", fontSize: 11 }, splitLine: { lineStyle: { color: "rgba(43,53,80,0.45)", type: "dashed" } } },
      series: [{
        type: "bar", barMaxWidth: 28,
        data: samples.map((a) => metric(a)[key()]),
        itemStyle: {
          borderRadius: [5, 5, 0, 0],
          color: { type: "linear", x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: "#38bdf8" }, { offset: 1, color: "#6366f1" }] },
        },
      }],
    }, true);
    distribution.resize();
  }
  async function save(aid, button) {
    const select = el("evoArticles").querySelector('select[data-evo-aid="' + CSS.escape(String(aid)) + '"]');
    if (!select) return;
    button.disabled = true; button.textContent = "保存中…";
    try {
      const r = await fetch("/api/evolution/assign", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({aid, node_id: select.value || null})});
      const result = await r.json();
      if (!r.ok) throw new Error(result.detail || "保存失败");
      await load(true);
    } catch (error) {
      el("evoStatus").textContent = "方案归属未保存：" + error.message;
      el("evoStatus").classList.add("evo-error");
      button.disabled = false; button.textContent = "确认";
    }
  }
  el("evoRefresh").textContent = "从本地快照更新";
  el("evoRefresh").addEventListener("click", () => rebuildArchive(el("evoRefresh")));
  el("autoArchiveRebuild")?.addEventListener("click", () => rebuildArchive(el("autoArchiveRebuild")));
  ["evoHorizon","evoMetric","evoSince","evoUntil"].forEach((id) => el(id).addEventListener("change", () => load(true)));
  el("evoOnlySelected").addEventListener("change", () => { evoPage = 1; if (data) articles(); });
  el("evoReleaseRefresh").addEventListener("click", async () => { const b = el("evoReleaseRefresh"); b.disabled = true; b.textContent = "同步中…"; try { const r = await fetch("/api/evolution/releases/refresh", {method:"POST"}), v = await r.json(); if (!r.ok || !v.ok) throw new Error(v.message || "同步未完成"); await load(true); } catch (e) { el("evoSyncStatus").textContent = "版本时间同步未完成：" + e.message; } finally { b.disabled = false; b.textContent = "同步版本时间"; } });
  el("evoFeedbackRefresh").addEventListener("click", async () => { const b = el("evoFeedbackRefresh"); b.disabled = true; try { const r = await fetch("/api/dashboard/refresh", {method:"POST"}), v = await r.json(); if (!r.ok || !v.ok) throw new Error(v.message || "刷新未启动"); el("evoFeedbackStatus").textContent = "正在从知乎采集反馈，可离开此页；完成后会保存新的观测节点。"; while (true) { await new Promise((ok) => setTimeout(ok, 3000)); const s = await (await fetch("/api/dashboard/refresh/status")).json(); if (s.status === "running") { el("evoFeedbackStatus").textContent = s.progress || "正在采集…"; continue; } if (!await load(true) || s.status !== "done") throw new Error(s.error || "本次采集未完成，已有观测仍保留"); break; } } catch (e) { el("evoFeedbackStatus").textContent = "反馈采集未完成：" + e.message; } finally { b.disabled = false; } });
  el("evoViewSwitch").addEventListener("click", (e) => { const b = e.target.closest("[data-evo-view]"); if (!b) return; view = b.dataset.evoView; evoPage = 1; el("evoViewSwitch").querySelectorAll("button").forEach((x) => { x.classList.toggle("sel", x === b); x.setAttribute("aria-selected", String(x === b)); }); el("evoOnlySelected").parentElement.lastChild.textContent = "只看所选" + (view === "release" ? "版本" : "方案"); selected = null; if (data) { selected = (view === "release" ? releases().at(-1)?.tag : nodes().at(-1)?.id) || null; render(); } });
  el("evoNodeList").addEventListener("click", (e) => { const b = e.target.closest("[data-evo-node]"); if (b) { selected = b.dataset.evoNode; evoPage = 1; timeline(); detail(); articles(); } });
  el("evoArticles").addEventListener("click", (e) => {
    const pg = e.target.closest("[data-evo-page]");
    if (pg) {
      evoPage += pg.dataset.evoPage === "next" ? 1 : -1;
      if (data) articles(true);
      return;
    }
    const b = e.target.closest("[data-evo-save]");
    if (b) save(b.dataset.evoSave, b);
  });
  let _evoResizeTimer = null;
  window.addEventListener("resize", () => {
    if (el("pane-evolution").hidden || !distribution) return;
    clearTimeout(_evoResizeTimer);
    _evoResizeTimer = setTimeout(() => { if (!el("pane-evolution").hidden) distribution?.resize(); }, 120);
  });
  return { load, loadArchive, resize: () => { if (!el("pane-evolution").hidden) distribution?.resize(); } };
})();
