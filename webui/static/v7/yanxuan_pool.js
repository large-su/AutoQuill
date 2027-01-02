/* ============================================================
   v7/yanxuan_pool.js —— 创作工坊 · 盐选蓄水看板与扫盘控制器
   职责：
     · 读取 /api/yanxuan-pool/summary 与 /cards，实时呈现已扫/已录/待收/每次新增
     · 渲染两张 ECharts 可视化图表（年份×录入热度堆叠图 + 历次扫盘增量趋势）
     · 启动/优雅停止后台拟人扫盘，单飞轮询、竞态防护与精确停止原因展示
     · 一键复制给 Agent 的精准择优收录提示词
   ============================================================ */

(function () {
  "use strict";

  const VALID_SCAN_STATUSES = new Set([
    "idle", "running", "stopping", "done", "stopped", "rate_limited", "error",
  ]);

  const state = {
    active: false,
    mode: "light",           // light | deep
    runsView: "table",       // table | chart
    status: "qualifying",    // qualifying | latest_new | archived | candidate_all | low_likes | blocked | all
    year: "all",
    minLikes: 0,
    sort: "composite",
    q: "",
    page: 1,
    pageSize: 30,
    summary: null,
    cards: null,
    pollTimer: null,
    pollInFlight: false,
    wantPoll: false,
    scanEpoch: 0,
    searchTimer: null,
    resizeTimer: null,
    summarySeq: 0,
    cardsSeq: 0,
    wasScanning: false,
    charts: { year: null, runs: null },
    bound: false,
  };

  function el(id) { return document.getElementById(id); }

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function safeZhihuUrl(u) {
    const s = String(u || "").trim();
    return /^https:\/\/([a-z0-9-]+\.)?zhihu\.com\//i.test(s) ? s : "";
  }

  function fmtNum(n) {
    if (n == null || Number.isNaN(Number(n))) return "—";
    return Number(n).toLocaleString("zh-CN");
  }

  function fmtLikes(n) {
    if (n == null || Number.isNaN(Number(n))) return "待核";
    const v = Number(n);
    if (v >= 10000) return (v / 10000).toFixed(v >= 100000 ? 1 : 2).replace(/\.0+$/, "") + "万";
    return v.toLocaleString("zh-CN");
  }

  function fmtTimeShort(iso) {
    if (!iso) return "—";
    const s = String(iso).replace("T", " ");
    return s.length >= 16 ? s.slice(5, 16) : s;
  }

  function fmtChannel(ch) {
    const s = String(ch || "").trim();
    if (!s) return "—";
    if (s === "home" || s === "home_deep") return "首页推荐";
    if (s.startsWith("feed_") || s === "feed_card") return "大家在看";
    if (s.startsWith("km_search/")) return "检索 · " + s.slice("km_search/".length);
    return s;
  }

  function toast(msg, cls) {
    if (window.AutoQuillShell && typeof window.AutoQuillShell.showToast === "function") {
      window.AutoQuillShell.showToast(msg, cls);
    }
  }

  async function apiJson(url, opts) {
    const resp = await fetch(url, opts);
    const raw = await resp.text();
    let data = null;
    if (raw) {
      try {
        data = JSON.parse(raw);
      } catch (_e) {
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        throw new Error("接口返回了无效 JSON");
      }
    }
    if (!resp.ok) {
      throw new Error((data && (data.detail || data.message)) || ("HTTP " + resp.status));
    }
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      throw new Error("接口返回格式异常");
    }
    return data;
  }

  /* ---------- 1. 渲染总览 KPI + 调度守卫 ---------- */
  function renderGuard(guard) {
    const pill = el("yxGuardPill");
    if (!pill) return;
    if (!guard) {
      pill.className = "yx-guard-pill";
      pill.innerHTML = '<span class="dot"></span><span>排班状态未知</span>';
      return;
    }
    let cls = "safe";
    let text = "当前时段安全 · 可直接扫盘";
    if (guard.busy) {
      cls = "busy";
      text = guard.warning || "自动化任务执行中，暂缓扫盘";
    } else if (!guard.safe) {
      cls = "warn";
      text = guard.warning || "临近定时任务窗口";
    } else if (guard.next_job_at && guard.minutes_until_next != null) {
      const hm = String(guard.next_job_at).slice(11, 16);
      text = "时段安全 · 距 " + hm + " " + (guard.next_job_label || "下次任务") + " " + guard.minutes_until_next + " 分钟";
    }
    pill.className = "yx-guard-pill " + cls;
    pill.innerHTML = '<span class="dot"></span><span>' + esc(text) + "</span>";
  }

  function renderKpis(summary) {
    const k = (summary && summary.kpis) || {};
    const lr = k.latest_run || null;

    if (el("yxKpiTotal")) el("yxKpiTotal").textContent = fmtNum(k.pool_total || 0);
    if (el("yxKpiTotalSub")) {
      const activeCnt = Math.max(0, (k.pool_total || 0) - (k.blocked_total || 0));
      el("yxKpiTotalSub").textContent =
        "有效卡片 " + fmtNum(activeCnt) + " · 雷区排除 " + fmtNum(k.blocked_total || 0);
    }

    if (el("yxKpiArchived")) el("yxKpiArchived").textContent = fmtNum(k.archived_total || 0);
    if (el("yxKpiArchivedSub")) {
      const y26 = ((summary.by_year || []).find((r) => r.year === "2026") || {}).archived || 0;
      const y25 = ((summary.by_year || []).find((r) => r.year === "2025") || {}).archived || 0;
      el("yxKpiArchivedSub").textContent = "2026年 " + fmtNum(y26) + " 篇 · 2025年 " + fmtNum(y25) + " 篇";
    }
    if (el("yxKpiArchivedTag")) {
      const pct = k.pool_total ? Math.min(100, Math.round((k.pool_archived_matched || 0) * 100 / k.pool_total)) : 0;
      el("yxKpiArchivedTag").textContent = "池内重合 " + pct + "%";
    }

    if (el("yxKpiPending")) el("yxKpiPending").textContent = fmtNum(k.qualifying_unarchived || 0);
    if (el("yxKpiPendingSub")) {
      el("yxKpiPendingSub").textContent =
        "2026: " + fmtNum(k.qualifying_2026 || 0)
        + " · 2025: " + fmtNum(k.qualifying_2025 || 0)
        + " · 2024: " + fmtNum(k.qualifying_2024 || 0);
    }

    if (el("yxKpiHot")) el("yxKpiHot").textContent = fmtNum(k.qualifying_10k_plus || 0);
    if (el("yxKpiHotSub")) {
      const y50 = (summary.by_year || []).reduce((acc, r) => acc + (r.uncol_50k || 0), 0);
      el("yxKpiHotSub").textContent = "其中 5万赞+ 头部 " + fmtNum(y50) + " 篇";
    }

    if (el("yxKpiDelta")) {
      el("yxKpiDelta").textContent = lr ? ("+" + fmtNum(lr.new_cards || 0)) : "—";
    }
    if (el("yxKpiDeltaTag")) {
      if (!lr) el("yxKpiDeltaTag").textContent = "尚未扫盘";
      else if (lr.mode === "seed") el("yxKpiDeltaTag").textContent = "初始导入";
      else el("yxKpiDeltaTag").textContent = fmtTimeShort(lr.finished_at || lr.started_at);
    }
    if (el("yxKpiDeltaSub")) {
      if (!lr) {
        el("yxKpiDeltaSub").textContent = "点击上方「开始扫盘蓄水」启动首轮";
      } else {
        el("yxKpiDeltaSub").textContent =
          "新达标高赞 +" + fmtNum(lr.new_qualifying || 0)
          + " · 万赞 +" + fmtNum(lr.new_10k_plus || 0);
      }
    }

    // 状态筛选胶囊数字与后端去重后列表 total 严格保持一致（P2-03）
    const latestNewCount = k.latest_new_count != null
      ? k.latest_new_count
      : ((lr && lr.mode !== "seed") ? (lr.new_cards || 0) : 0);
    const candAll = (k.qualifying_unarchived || 0) + (k.mid_500_999 || 0)
      + (k.low_lt500 || 0) + (k.unknown_likes || 0);
    const allDisplay = k.all_display_total != null ? k.all_display_total : (k.pool_total || 0);
    const pillCounts = {
      qualifying: k.qualifying_unarchived || 0,
      latest_new: latestNewCount,
      archived: k.archived_total || 0,
      candidate_all: candAll,
      low_likes: (k.mid_500_999 || 0) + (k.low_lt500 || 0),
      blocked: k.blocked_total || 0,
      all: allDisplay,
    };
    document.querySelectorAll("#yxStatusPills .yx-pill").forEach((btn) => {
      const c = btn.querySelector(".cnt");
      if (c && Object.hasOwn(pillCounts, btn.dataset.st)) {
        c.textContent = fmtNum(pillCounts[btn.dataset.st]);
      }
    });
  }

  /* ---------- 2. 渲染 ECharts 年份分布图 & 年份速览条 ---------- */
  function renderYearChart(byYear) {
    const strip = el("yxYearStrip");
    const rows = (byYear || []).filter((r) =>
      ((r.archived || 0) + (r.uncol_qualifying || 0) + (r.uncol_500_999 || 0) > 0)
    );
    const numericRows = rows.filter((r) => r.year !== "未知");
    const unknownRow = rows.find((r) => r.year === "未知");
    const chartRows = numericRows.slice(0, 6);
    const stripRows = unknownRow ? chartRows.slice(0, 5).concat([unknownRow]) : chartRows;

    if (strip) {
      strip.innerHTML = stripRows.map((r) => {
        const yrKey = r.year === "未知" ? "unknown" : r.year;
        const yrTitle = r.year === "未知" ? "点击筛选未知年份故事" : ("点击筛选 " + r.year + " 年故事");
        return '<button type="button" class="yx-year-chip" data-yr="' + esc(yrKey) + '" title="' + esc(yrTitle) + '">'
          + "<b>" + esc(r.year) + "</b>"
          + '<span class="c-arch">已录 ' + fmtNum(r.archived) + "</span>"
          + '<span style="opacity:.35">/</span>'
          + '<span class="c-pend">待收高赞 ' + fmtNum(r.uncol_qualifying) + "</span>"
          + "</button>";
      }).join("");
    }

    const host = el("yxChartYear");
    if (!host || typeof echarts === "undefined") return;
    if (!state.charts.year) {
      state.charts.year = echarts.init(host);
      state.charts.year.on("click", (params) => {
        if (params && params.name) {
          selectYearFilter(params.name);
        }
      });
    }

    const display = chartRows;
    const xLabels = display.map((r) => r.year);
    state.charts.year.setOption({
      backgroundColor: "transparent",
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        backgroundColor: "rgba(13, 18, 29, 0.96)",
        borderColor: "rgba(148, 163, 184, 0.25)",
        textStyle: { color: "#e6edf8", fontSize: 12 },
      },
      legend: {
        top: 0,
        right: 4,
        itemWidth: 10,
        itemHeight: 10,
        textStyle: { color: "#a8b6cf", fontSize: 11.5 },
      },
      grid: { left: 42, right: 14, top: 34, bottom: 26 },
      xAxis: {
        type: "category",
        data: xLabels,
        axisLine: { lineStyle: { color: "rgba(148,163,184,0.22)" } },
        axisLabel: { color: "#cbd5e1", fontSize: 12, fontWeight: 600 },
        axisTick: { show: false },
      },
      yAxis: {
        type: "value",
        splitLine: { lineStyle: { color: "rgba(148,163,184,0.10)" } },
        axisLabel: { color: "#7888a4", fontSize: 11 },
      },
      series: [
        {
          name: "已入库",
          type: "bar",
          stack: "total",
          barMaxWidth: 34,
          itemStyle: { color: "#34d399", borderRadius: [0, 0, 3, 3] },
          data: display.map((r) => r.archived || 0),
        },
        {
          name: "待收·万赞爆款",
          type: "bar",
          stack: "total",
          barMaxWidth: 34,
          itemStyle: { color: "#818cf8" },
          data: display.map((r) => r.uncol_10k || 0),
        },
        {
          name: "待收·千赞精品",
          type: "bar",
          stack: "total",
          barMaxWidth: 34,
          itemStyle: { color: "#38bdf8" },
          data: display.map((r) => (r.uncol_5k_10k || 0) + (r.uncol_1k_5k || 0)),
        },
        {
          name: "500–999赞",
          type: "bar",
          stack: "total",
          barMaxWidth: 34,
          itemStyle: { color: "#475569", borderRadius: [4, 4, 0, 0] },
          data: display.map((r) => r.uncol_500_999 || 0),
        },
      ],
    }, true);
  }

  /* ---------- 3. 历次扫盘明细 & 增量趋势图 ---------- */
  function modeLabel(m) {
    if (m === "light") return "轻扫";
    if (m === "deep") return "深扫";
    if (m === "seed") return "初始底池";
    return m || "扫描";
  }

  function runStatusBadge(r) {
    const st = r.status;
    const tip = r.stop_reason || r.note || "";
    const titleAttr = tip ? (' title="' + esc(tip) + '"') : "";
    if (st === "done") return '<span class="yx-badge b-archived"' + titleAttr + ">完成</span>";
    if (st === "stopped") {
      const lbl = (tip && /排班|自动化|让路/.test(tip)) ? "排班让路" : "已停止";
      return '<span class="yx-badge b-mid"' + titleAttr + ">" + lbl + "</span>";
    }
    if (st === "rate_limited") return '<span class="yx-badge b-blocked"' + titleAttr + ">限流熔断</span>";
    if (st === "error") return '<span class="yx-badge b-blocked"' + titleAttr + ">异常</span>";
    return '<span class="yx-badge b-qual"' + titleAttr + ">" + esc(st || "—") + "</span>";
  }

  function renderRuns(runs) {
    const list = runs || [];
    const tblWrap = el("yxRunsTableWrap");
    const chartBox = el("yxChartRuns");
    const tbody = el("yxRunsTbody");

    if (tbody) {
      if (!list.length) {
        tbody.innerHTML = '<tr><td colspan="6" class="yx-empty">暂无扫盘记录</td></tr>';
      } else {
        tbody.innerHTML = list.map((r) => {
          const isSeed = r.mode === "seed";
          const nc = r.new_cards || 0;
          const nq = r.new_qualifying;
          const nh = r.new_10k_plus;
          const rate = r.marginal_new_rate != null ? Math.round(r.marginal_new_rate * 100) + "%" : "";
          const qualCell = (isSeed && nq == null)
            ? '<td class="num yx-delta-zero">—</td>'
            : '<td class="num ' + ((nq || 0) > 0 ? "yx-delta-qual" : "yx-delta-zero") + '">+' + fmtNum(nq || 0) + "</td>";
          const hotCell = (isSeed && nh == null)
            ? '<td class="num yx-delta-zero">—</td>'
            : '<td class="num" style="color:' + ((nh || 0) > 0 ? "#fcd34d" : "var(--dim)") + '">+' + fmtNum(nh || 0) + "</td>";
          return "<tr>"
            + '<td class="yx-date">' + esc(fmtTimeShort(r.finished_at || r.started_at)) + "</td>"
            + "<td>" + esc(modeLabel(r.mode)) + "</td>"
            + '<td class="num ' + (nc > 0 ? "yx-delta-pos" : "yx-delta-zero") + '">+' + fmtNum(nc) + "</td>"
            + qualCell
            + hotCell
            + "<td>" + runStatusBadge(r) + (rate ? (' <span style="font-size:10.5px;color:var(--dim)">' + rate + "</span>") : "") + "</td>"
            + "</tr>";
        }).join("");
      }
    }

    if (tblWrap) tblWrap.hidden = (state.runsView !== "table");
    if (chartBox) chartBox.hidden = (state.runsView !== "chart");

    if (state.runsView === "chart" && chartBox && typeof echarts !== "undefined") {
      if (!state.charts.runs) state.charts.runs = echarts.init(chartBox);
      const chron = list.filter((r) => r.mode !== "seed").slice(0, 12).reverse();
      const seriesData = chron.length ? chron : list.slice(0, 8).reverse();
      state.charts.runs.setOption({
        backgroundColor: "transparent",
        tooltip: {
          trigger: "axis",
          backgroundColor: "rgba(13, 18, 29, 0.96)",
          borderColor: "rgba(148, 163, 184, 0.25)",
          textStyle: { color: "#e6edf8", fontSize: 12 },
        },
        legend: {
          top: 0,
          right: 4,
          itemWidth: 10,
          itemHeight: 10,
          textStyle: { color: "#a8b6cf", fontSize: 11.5 },
        },
        grid: { left: 40, right: 12, top: 34, bottom: 26 },
        xAxis: {
          type: "category",
          data: seriesData.map((r) => fmtTimeShort(r.finished_at || r.started_at)),
          axisLine: { lineStyle: { color: "rgba(148,163,184,0.22)" } },
          axisLabel: { color: "#94a3b8", fontSize: 10.5 },
        },
        yAxis: {
          type: "value",
          splitLine: { lineStyle: { color: "rgba(148,163,184,0.10)" } },
          axisLabel: { color: "#7888a4", fontSize: 11 },
        },
        series: [
          {
            name: "新扫总卡",
            type: "bar",
            barMaxWidth: 22,
            itemStyle: { color: "#38bdf8", borderRadius: [4, 4, 0, 0] },
            data: seriesData.map((r) => r.new_cards || 0),
          },
          {
            name: "新达标高赞",
            type: "bar",
            barMaxWidth: 22,
            itemStyle: { color: "#818cf8", borderRadius: [4, 4, 0, 0] },
            data: seriesData.map((r) => r.new_qualifying || 0),
          },
          {
            name: "新万赞爆款",
            type: "line",
            smooth: true,
            symbolSize: 6,
            itemStyle: { color: "#fbbf24" },
            lineStyle: { width: 2, color: "#fbbf24" },
            data: seriesData.map((r) => r.new_10k_plus || 0),
          },
        ],
      }, true);
      state.charts.runs.resize();
    }
  }

  /* ---------- 4. 扫盘实时状态条 & 按钮切换 ---------- */
  function renderScanStatus(st) {
    if (!st) return;
    const isRunning = st.status === "running" || st.status === "stopping";
    const startBtn = el("btnYxScanStart");
    const stopBtn = el("btnYxScanStop");
    const banner = el("yxScanBanner");
    const fill = el("yxScanFill");
    const msg = el("yxScanMsg");
    const metrics = el("yxScanMetrics");

    if (startBtn) {
      startBtn.hidden = isRunning;
      startBtn.disabled = isRunning;
    }
    if (stopBtn) {
      stopBtn.hidden = !isRunning;
      stopBtn.disabled = st.status === "stopping";
      stopBtn.textContent = st.status === "stopping" ? "正在安全落盘…" : "■ 安全停止";
    }

    if (!banner) return;
    if (st.status === "idle") {
      banner.hidden = true;
      return;
    }

    banner.hidden = false;
    banner.className = "yx-scan-banner"
      + (st.status === "done" ? " done"
        : (st.status === "stopped" || st.status === "rate_limited") ? " warn"
        : st.status === "error" ? " error" : "");

    if (msg) {
      const reason = st.stop_reason || (st.last_run && st.last_run.stop_reason) || "";
      if (st.status === "error" || st.status === "rate_limited") {
        msg.textContent = (st.need_login ? "知乎登录态已失效，请前往系统设置重新登录：" : "") + (st.error || reason || st.progress || "扫盘已中断");
      } else if (st.status === "done") {
        msg.textContent = "本轮扫盘已完成 · 已安全落盘并完成对账";
      } else if (st.status === "stopped") {
        msg.textContent = (reason ? (reason + " · ") : "已安全停止 · ") + "已扫到的新卡片已全部落盘";
      } else {
        msg.textContent = st.progress || "正在温和扫盘中…";
      }
    }

    if (metrics) {
      const parts = [];
      if (st.total_rounds > 0) parts.push("轮次 <b>" + st.round + "/" + st.total_rounds + "</b>");
      if (st.slots_scanned > 0) parts.push("已扫 <b>" + fmtNum(st.slots_scanned) + "</b> 坑位");
      parts.push('本次新扫 <b class="hi-new">+' + fmtNum(st.new_cards || 0) + "</b>");
      parts.push('新达标高赞 <b class="hi-qual">+' + fmtNum(st.new_qualifying || 0) + "</b>");
      parts.push('新万赞 <b class="hi-hot">+' + fmtNum(st.new_10k_plus || 0) + "</b>");
      metrics.innerHTML = parts.join('<span style="opacity:.35">·</span>');
    }

    if (fill) {
      if (isRunning && (st.pct == null || st.pct <= 0)) {
        fill.className = "yx-bar-fill indet";
        fill.style.width = "";
      } else {
        fill.className = "yx-bar-fill";
        const pct = st.status === "done" ? 100 : Math.max(0, Math.min(100, Number(st.pct || 0)));
        fill.style.width = pct + "%";
      }
    }
  }

  /* ---------- 5. 故事明细表渲染 ---------- */
  function cardStatusBadge(item) {
    const st = item.status;
    if (st === "archived") return '<span class="yx-badge b-archived">已入库</span>';
    if (st === "blocked") {
      return '<span class="yx-badge b-blocked" title="' + esc(item.block_reason || "雷区排除") + '">雷区排除</span>';
    }
    if (st === "qualifying") {
      if ((item.likes || 0) >= 10000) return '<span class="yx-badge b-hot">万赞待收</span>';
      if ((item.likes || 0) >= 1000) return '<span class="yx-badge b-qual">千赞待收</span>';
      return '<span class="yx-badge b-qual" title="发表 18 天内新锐达标（≥500赞）">新锐待收</span>';
    }
    if (st === "mid_likes") return '<span class="yx-badge b-mid">500–999</span>';
    if (st === "unknown_likes") return '<span class="yx-badge b-mid">待核赞数</span>';
    return '<span class="yx-badge b-low">低赞</span>';
  }

  function renderCards(data) {
    state.cards = data;
    const tbody = el("yxCardsTbody");
    const info = el("yxPagerInfo");
    const prev = el("btnYxPrev");
    const next = el("btnYxNext");

    const items = (data && data.items) || [];
    const total = (data && data.total) || 0;
    const page = (data && data.page) || 1;
    const totalPages = Math.max(1, (data && data.total_pages) || 1);
    state.page = page;

    if (tbody) {
      if (!items.length) {
        tbody.innerHTML = '<tr><td colspan="6" class="yx-empty">当前筛选条件下暂无故事</td></tr>';
      } else {
        tbody.innerHTML = items.map((it) => {
          const tags = (it.labels || []).slice(0, 3)
            .map((t) => '<span class="yx-tag">' + esc(t) + "</span>").join("");
          const newTag = it.is_latest_new ? '<span class="yx-new-dot">本次新扫</span>' : "";
          const metaLine = it.status === "archived" && it.chars
            ? ("已录正文 · " + fmtNum(it.chars) + " 字" + (it.author ? " · " + it.author : ""))
            : (it.desc || "");
          const safeHref = safeZhihuUrl(it.url);
          const titleHtml = safeHref
            ? '<a class="yx-story-link" href="' + esc(safeHref) + '" target="_blank" rel="noopener noreferrer">《' + esc(it.title) + "》</a>"
            : '<span class="yx-story-link">《' + esc(it.title) + "》</span>";
          const velHtml = it.velocity > 0 ? '<div class="yx-likes-vel">' + it.velocity + "/天</div>" : "";
          return "<tr>"
            + '<td class="yx-story-cell"><div class="yx-story-head">' + titleHtml + newTag + "</div>"
            + (metaLine ? '<div class="yx-story-desc" title="' + esc(metaLine) + '">' + esc(metaLine) + "</div>" : "")
            + "</td>"
            + "<td>" + cardStatusBadge(it) + "</td>"
            + '<td class="yx-date">' + esc(it.est_pub_date || "未知") + "</td>"
            + '<td class="num"><div class="yx-likes-main">' + esc(fmtLikes(it.likes)) + "</div>" + velHtml + "</td>"
            + '<td><div class="yx-tags">' + (tags || '<span style="color:var(--dim)">—</span>') + "</div></td>"
            + '<td class="yx-chan">' + esc(fmtChannel(it.channel)) + "</td>"
            + "</tr>";
        }).join("");
      }
    }

    if (info) {
      info.textContent = "第 " + page + " / " + totalPages + " 页 · 共 " + fmtNum(total) + " 篇";
    }
    if (prev) prev.disabled = page <= 1;
    if (next) next.disabled = page >= totalPages;
  }

  /* ---------- 6. 数据加载（带过期响应保护）与单飞轮询 ---------- */
  async function loadSummary() {
    const seq = ++state.summarySeq;
    const epoch = state.scanEpoch;
    try {
      const data = await apiJson("/api/yanxuan-pool/summary");
      if (seq !== state.summarySeq || !state.active) return false;
      if (!data.kpis || typeof data.kpis !== "object" || !Array.isArray(data.runs)) {
        throw new Error("蓄水池总览返回结构不完整");
      }
      state.summary = data;
      renderGuard(data.schedule_guard);
      renderKpis(data);
      renderYearChart(data.by_year);
      renderRuns(data.runs);

      // 仅在同一扫描生命周期内同步 scan_status，避免旧 summary 覆盖新启动的运行态
      const st = data.scan_status;
      if (epoch === state.scanEpoch && st && typeof st === "object" && VALID_SCAN_STATUSES.has(st.status)) {
        renderScanStatus(st);
        const running = st.status === "running" || st.status === "stopping";
        if (running) {
          state.wasScanning = true;
          state.wantPoll = true;
          startPoll(1500);
        }
      }
      return true;
    } catch (err) {
      if (seq === state.summarySeq && state.active) {
        toast("加载盐选蓄水池失败：" + err.message, "err");
      }
      return false;
    }
  }

  async function loadCards() {
    const seq = ++state.cardsSeq;
    const params = new URLSearchParams({
      status: state.status,
      year: state.year,
      min_likes: String(state.minLikes || 0),
      sort: state.sort,
      q: state.q || "",
      page: String(state.page),
      page_size: String(state.pageSize),
    });
    try {
      const data = await apiJson("/api/yanxuan-pool/cards?" + params.toString());
      if (seq !== state.cardsSeq || !state.active) return false;
      if (!Array.isArray(data.items) || typeof data.total !== "number") {
        throw new Error("故事清单返回结构不完整");
      }
      // 若筛选变化导致当前页超出总页数，自动回退到最后一页重拉
      if (data.total_pages > 0 && state.page > data.total_pages) {
        state.page = data.total_pages;
        return loadCards();
      }
      renderCards(data);
      return true;
    } catch (err) {
      if (seq === state.cardsSeq && state.active) {
        toast("加载故事清单失败：" + err.message, "err");
      }
      return false;
    }
  }

  async function refreshAll() {
    const [ok1, ok2] = await Promise.all([loadSummary(), loadCards()]);
    return !!(ok1 && ok2);
  }

  function schedulePoll(delayMs) {
    if (!state.active || !state.wantPoll || state.pollTimer) return;
    state.pollTimer = setTimeout(pollOnce, Math.max(0, Number(delayMs) || 0));
  }

  async function pollOnce() {
    state.pollTimer = null;
    if (!state.active || !state.wantPoll || state.pollInFlight) return;
    const epoch = state.scanEpoch;
    state.pollInFlight = true;
    let nextDelay = 1500;
    try {
      const st = await apiJson("/api/yanxuan-pool/scan/status");
      if (!state.active || epoch !== state.scanEpoch) {
        nextDelay = 100;
        return;
      }
      if (!VALID_SCAN_STATUSES.has(st.status)) {
        throw new Error("扫描状态值无效");
      }
      renderScanStatus(st);
      const running = st.status === "running" || st.status === "stopping";
      if (running) {
        state.wasScanning = true;
        state.wantPoll = true;
      } else {
        state.wantPoll = false;
        if (state.wasScanning) {
          state.wasScanning = false;
          await refreshAll();
          if (!state.active || epoch !== state.scanEpoch) {
            nextDelay = 100;
            return;
          }
          const reason = st.stop_reason || (st.last_run && st.last_run.stop_reason) || "";
          if (st.status === "done") {
            toast("扫盘完成：新扫 +" + fmtNum(st.new_cards || 0) + " 篇（达标高赞 +" + fmtNum(st.new_qualifying || 0) + "）", "ok");
          } else if (st.status === "stopped") {
            toast((reason || "已安全停止扫盘") + "，本次新扫 +" + fmtNum(st.new_cards || 0) + " 篇已落盘");
          } else if (st.status === "rate_limited") {
            toast("触发风控熔断保护，已安全停止并保存当前成果", "err");
          }
        }
      }
    } catch (_e) {
      // 瞬时网络/解析波动不丢失扫描控制，保持 wantPoll 继续重连轮询
      if (state.active && epoch === state.scanEpoch && state.wasScanning) {
        state.wantPoll = true;
      }
    } finally {
      state.pollInFlight = false;
      // 若在当前请求飞行期间触发了新一轮扫描或仍需轮询，在此统一续接，绝不丢单
      if (state.active && state.wantPoll && !state.pollTimer) {
        schedulePoll(epoch !== state.scanEpoch ? 100 : nextDelay);
      }
    }
  }

  function startPoll(delayMs) {
    if (!state.active) return;
    state.wantPoll = true;
    const delay = delayMs == null ? 1500 : delayMs;
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    if (!state.pollInFlight) {
      schedulePoll(delay);
    }
    // 若 pollInFlight 为 true，当前飞行中的 pollOnce 在 finally 中会自动看到 wantPoll=true 并立即续接
  }

  function stopPoll() {
    state.wantPoll = false;
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  /* ---------- 7. 扫盘启停 & 复制收录指令 ---------- */
  async function startScan(ignoreWarn, frozenPayload) {
    const payload = frozenPayload || (() => {
      const kwInput = el("yxKeywords");
      const keywords = (state.mode === "deep" && kwInput && kwInput.value.trim())
        ? kwInput.value.split(/[,，、\s]+/).map((s) => s.trim()).filter(Boolean).slice(0, 5)
        : [];
      return { mode: state.mode, keywords };
    })();

    try {
      const res = await apiJson("/api/yanxuan-pool/scan/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          mode: payload.mode,
          keywords: payload.keywords,
          ignore_schedule_warn: !!ignoreWarn,
        }),
      });
      if (!res.ok) {
        if (res.status === "schedule_warn") {
          const ok = window.confirm((res.message || "临近自动化定时任务窗口") + "\n\n确定仍要现在开始扫盘吗？（扫盘会在定时任务临近时自动提前收手）");
          if (ok) return startScan(true, payload);
          return;
        }
        toast(res.message || "无法启动扫盘", "err");
        return;
      }
      // P1-05 / P1-R01：推进扫描生命周期序号并令在途旧 summary 失效，
      // 首次状态同步与周期轮询统一走单飞 pollOnce，杜绝连续启动/乱序丢控
      state.scanEpoch += 1;
      state.summarySeq += 1;
      state.wasScanning = true;
      state.wantPoll = true;
      renderScanStatus({
        status: "running",
        mode: payload.mode,
        progress: "已启动后台扫盘，正在同步实时进度…",
        pct: null,
        round: 0,
        total_rounds: 0,
        slots_scanned: 0,
        new_cards: 0,
        new_qualifying: 0,
        new_10k_plus: 0,
      });
      toast(payload.mode === "deep" ? "已启动深度轮扫蓄水（拟人低频）" : "已启动日常轻扫蓄水（拟人低频）", "ok");
      startPoll(120);
    } catch (err) {
      toast("启动扫盘失败：" + err.message, "err");
    }
  }

  async function stopScan() {
    try {
      const res = await apiJson("/api/yanxuan-pool/scan/stop", { method: "POST" });
      if (res.status === "stopping") {
        toast("已发送安全停止信号，等待当前请求完成后落盘…");
        startPoll(300);
      } else {
        await refreshAll();
      }
    } catch (err) {
      toast("停止失败：" + err.message, "err");
    }
  }

  async function copyAgentPrompt() {
    const s = state.summary || {};
    const k = s.kpis || {};
    let yrTxt = "优先 2026、再顺延 2025/2024";
    if (state.year === "older") yrTxt = "优先 2021 年及更早高赞故事";
    else if (state.year === "unknown") yrTxt = "优先核实未知年份的高赞候选";
    else if (state.year !== "all") yrTxt = "优先 " + state.year + " 年";
    const minLk = state.minLikes >= 500 ? state.minLikes : 1000;
    const prompt = [
      "请直接读取本地盐选蓄水池（" + (s.pool_path || "%APPDATA%\\AutoQuill\\data\\reference_corpus\\yanxuan_pool.json") + "），按老规则温和择优收录一批高赞完整短篇入库：",
      "1. 当前蓄水池待收高赞 " + fmtNum(k.qualifying_unarchived || 0) + " 篇（2026年 " + fmtNum(k.qualifying_2026 || 0) + " 篇 / 2025年 " + fmtNum(k.qualifying_2025 || 0) + " 篇 / 万赞爆款 " + fmtNum(k.qualifying_10k_plus || 0) + " 篇）；",
      "2. 本轮筛选：" + yrTxt + "，按年份+热度综合从高到低取，≥" + fmtNum(minLk) + " 赞，排除连载首章与灵异/丧葬 A 类雷区；",
      "3. 分波次拟人间隔执行、全解字验 80/80 双射、避开今天 AutoQuill 定时窗口，完成后交付批次目录和阅读提示词。",
    ].join("\n");

    try {
      await navigator.clipboard.writeText(prompt);
      toast("已复制给 Agent 的择优收录指令", "ok");
    } catch (_e) {
      window.prompt("请复制下方提示词发给 Agent：", prompt);
    }
  }

  /* ---------- 8. 筛选交互 & 生命周期 ---------- */
  function selectYearFilter(yr) {
    const raw = String(yr || "all").trim();
    const mapped = raw === "未知" ? "unknown" : raw;
    const known = new Set(["all", "2027", "2026", "2025", "2024", "2023", "2022", "older", "unknown"]);
    state.year = known.has(mapped) ? mapped : "older";
    state.page = 1;
    document.querySelectorAll("#yxYearPills .yx-pill").forEach((b) => {
      b.classList.toggle("sel", b.dataset.yr === state.year);
    });
    loadCards();
  }

  function bindEvents() {
    if (state.bound) return;
    state.bound = true;

    document.querySelectorAll("#yxModeSwitch .yx-mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.mode = btn.dataset.mode || "light";
        document.querySelectorAll("#yxModeSwitch .yx-mode-btn").forEach((b) => {
          b.classList.toggle("sel", b.dataset.mode === state.mode);
        });
        const deepRow = el("yxDeepRow");
        if (deepRow) deepRow.hidden = (state.mode !== "deep");
      });
    });

    document.querySelectorAll("#yxRunsSwitch .yx-mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.runsView = btn.dataset.rv || "table";
        document.querySelectorAll("#yxRunsSwitch .yx-mode-btn").forEach((b) => {
          b.classList.toggle("sel", b.dataset.rv === state.runsView);
        });
        renderRuns(state.summary ? state.summary.runs : []);
      });
    });

    const btnStart = el("btnYxScanStart");
    if (btnStart) btnStart.addEventListener("click", () => startScan(false));
    const btnStop = el("btnYxScanStop");
    if (btnStop) btnStop.addEventListener("click", stopScan);
    const btnCopy = el("btnYxCopyPrompt");
    if (btnCopy) btnCopy.addEventListener("click", copyAgentPrompt);
    const btnRef = el("btnYxRefresh");
    if (btnRef) btnRef.addEventListener("click", async () => {
      const ok = await refreshAll();
      if (ok) toast("已与本地参考库重新对账", "ok");
    });

    document.querySelectorAll("#yxStatusPills .yx-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.status = btn.dataset.st || "qualifying";
        state.page = 1;
        document.querySelectorAll("#yxStatusPills .yx-pill").forEach((b) => {
          b.classList.toggle("sel", b.dataset.st === state.status);
        });
        loadCards();
      });
    });

    document.querySelectorAll("#yxYearPills .yx-pill").forEach((btn) => {
      btn.addEventListener("click", () => selectYearFilter(btn.dataset.yr));
    });

    const yearStrip = el("yxYearStrip");
    if (yearStrip) {
      yearStrip.addEventListener("click", (e) => {
        const chip = e.target.closest(".yx-year-chip");
        if (chip && chip.dataset.yr) {
          selectYearFilter(chip.dataset.yr);
        }
      });
    }

    const selMin = el("yxMinLikes");
    if (selMin) selMin.addEventListener("change", () => {
      state.minLikes = Number(selMin.value || 0);
      state.page = 1;
      loadCards();
    });

    const selSort = el("yxSort");
    if (selSort) selSort.addEventListener("change", () => {
      state.sort = selSort.value || "composite";
      state.page = 1;
      loadCards();
    });

    const inpSearch = el("yxSearch");
    if (inpSearch) inpSearch.addEventListener("input", () => {
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => {
        if (!state.active) return;
        state.q = inpSearch.value.trim();
        state.page = 1;
        loadCards();
      }, 280);
    });

    const btnPrev = el("btnYxPrev");
    if (btnPrev) btnPrev.addEventListener("click", () => {
      if (state.page > 1) { state.page -= 1; loadCards(); }
    });
    const btnNext = el("btnYxNext");
    if (btnNext) btnNext.addEventListener("click", () => {
      if (state.cards && state.page < (state.cards.total_pages || 1)) {
        state.page += 1;
        loadCards();
      }
    });

    window.addEventListener("resize", resize);
  }

  function resize() {
    if (state.charts.year) state.charts.year.resize();
    if (state.charts.runs) state.charts.runs.resize();
  }

  function enter() {
    state.active = true;
    bindEvents();
    refreshAll().then(() => {
      if (!state.active) return;
      clearTimeout(state.resizeTimer);
      state.resizeTimer = setTimeout(() => {
        state.resizeTimer = null;
        if (state.active) resize();
      }, 60);
    });
  }

  function leave() {
    state.active = false;
    state.scanEpoch += 1;
    stopPoll();
    if (state.searchTimer) {
      clearTimeout(state.searchTimer);
      state.searchTimer = null;
    }
    if (state.resizeTimer) {
      clearTimeout(state.resizeTimer);
      state.resizeTimer = null;
    }
  }

  window.AutoQuillYanxuanPool = {
    enter,
    leave,
    resize,
    refresh: refreshAll,
  };
})();
