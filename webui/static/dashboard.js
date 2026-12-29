/* ============================================================
   dashboard.js —— 已发布内容看板 · 本地长期数据中心 + 内容分析
   依赖 app.js 全局辅助函数（$, esc, fmtNum, baseName,
   _showTaskStatus, _setTaskBar, refreshBarHTML）。
   ============================================================ */

(function () {
  "use strict";

  const EC_TXT = "#dbe3f0";
  const EC_MUTED = "#8a97b3";
  const EC_BORDER = "#2b3550";
  const EC_SPLIT = "rgba(43, 53, 80, 0.55)";
  const EC_PALETTE = [
    "#38bdf8", "#818cf8", "#34d399", "#fbbf24",
    "#f472b6", "#2dd4bf", "#fb923c", "#a78bfa",
  ];

  const SORT_META = {
    newest:          { label: "最新发布",       dir: "desc" },
    oldest:          { label: "最早发布",       dir: "asc"  },
    likes:           { label: "赞同最多",       dir: "desc" },
    reads:           { label: "阅读最多",       dir: "desc" },
    like_rate:       { label: "赞同率最高",     dir: "desc" },
    likes_per_day:   { label: "日均赞最高",     dir: "desc" },
    recent_reads_7d: { label: "近7日阅读增量",  dir: "desc" },
    recent_likes_7d: { label: "近7日赞同增量",  dir: "desc" },
    impressions:     { label: "曝光最多",       dir: "desc" },
    ctr:             { label: "点击率最高",     dir: "desc" },
    comments:        { label: "评论最多",       dir: "desc" },
    collects:        { label: "收藏最多",       dir: "desc" },
    favors:          { label: "喜欢最多",       dir: "desc" },
  };

  const METRIC_SPECS = [
    { key: "published",          group: "works", label: "发布数",     unit: "篇", color: "#a78bfa", areaTop: "rgba(167,139,250,0.34)", areaBot: "rgba(167,139,250,0.01)" },
    { key: "impressions",        group: "works", label: "曝光量",     unit: "",   color: "#38bdf8", areaTop: "rgba(56,189,248,0.34)",  areaBot: "rgba(56,189,248,0.01)",  officialOnly: true },
    { key: "reads",              group: "works", label: "阅读数",     unit: "",   color: "#60a5fa", areaTop: "rgba(96,165,250,0.34)",  areaBot: "rgba(96,165,250,0.01)" },
    { key: "ctr",                group: "works", label: "点击率 CTR", unit: "%",  color: "#22d3ee", areaTop: "rgba(34,211,238,0.30)",  areaBot: "rgba(34,211,238,0.01)",  isRate: true, officialOnly: true },
    { key: "read_finished_rate", group: "works", label: "完读率",     unit: "%",  color: "#818cf8", areaTop: "rgba(129,140,248,0.32)", areaBot: "rgba(129,140,248,0.01)", isRate: true, officialOnly: true },
    { key: "followers",          group: "works", label: "粉丝数",     unit: "人", color: "#f472b6", areaTop: "rgba(244,114,182,0.32)", areaBot: "rgba(244,114,182,0.01)", isFollower: true },
    { key: "likes",              group: "inter", label: "赞同数",     unit: "",   color: "#fbbf24", areaTop: "rgba(251,191,36,0.32)",  areaBot: "rgba(251,191,36,0.01)" },
    { key: "like_rate",          group: "inter", label: "赞同率",     unit: "%",  color: "#34d399", areaTop: "rgba(52,211,153,0.32)",  areaBot: "rgba(52,211,153,0.01)",  isRate: true },
    { key: "collects",           group: "inter", label: "收藏数",     unit: "",   color: "#2dd4bf", areaTop: "rgba(45,212,191,0.32)",  areaBot: "rgba(45,212,191,0.01)" },
    { key: "comments",           group: "inter", label: "评论数",     unit: "",   color: "#c084fc", areaTop: "rgba(192,132,252,0.32)", areaBot: "rgba(192,132,252,0.01)" },
    { key: "favors",             group: "inter", label: "喜欢数",     unit: "",   color: "#fb923c", areaTop: "rgba(251,146,60,0.32)",  areaBot: "rgba(251,146,60,0.01)" },
    { key: "shares",             group: "inter", label: "分享数",     unit: "",   color: "#f43f5e", areaTop: "rgba(244,63,94,0.30)",   areaBot: "rgba(244,63,94,0.01)",   officialOnly: true },
  ];

  const WINDOW_LABELS = {
    "7d": "近 7 日",
    "30d": "近 30 日",
    "90d": "近 90 日",
    "180d": "近 180 日",
    "all": "全部历史",
  };

  function _readLS(k, fallback) {
    try { return localStorage.getItem(k) || fallback; }
    catch (_) { return fallback; }
  }
  function _writeLS(k, v) {
    try { localStorage.setItem(k, v); }
    catch (_) { /* ignore */ }
  }

  let dashState = {
    q: "", start: "", end: "", genre: "",
    minLikes: 0, minReads: 0, minComments: 0,
    sort: "newest", direction: "desc",
    page: 1, pageSize: 50,
  };

  let dashData = {
    rows: [], total: 0, all_total: 0, stats: {}, genres: [],
    funnel_summary: {}, recent_span_days: 0,
    generated_at: "", source_file: "",
  };

  let histState = {
    window: _readLS("aqDcWindow", "30d"),
    mode: _readLS("aqDcMode", "delta"),      // "delta" | "cum"
    metric: _readLS("aqDcMetric", "reads"),
    showMA: _readLS("aqDcShowMA", "1") !== "0",
    overlayRate: _readLS("aqDcOverlayRate", "0") === "1",
    overlayFinish: _readLS("aqDcOverlayFinish", "0") === "1",
  };
  let histData = null;
  let histReqSeq = 0;
  let dashReqSeq = 0;
  let officialSyncBusy = false;
  let lastHistKey = "";
  let lastHistLoadedAt = 0;
  let lastDashKey = "";
  let lastDashLoadedAt = 0;
  let lastRenderedPage = 1;
  let lastPortraitSig = "";
  let chartsDirty = false;
  let histAbort = null;
  let dashAbort = null;
  let resizeTimer = null;

  let dashView = _readLS("aqDashView", "stats") === "detail" ? "detail" : "stats";
  let detailLayout = _readLS("aqDashLayout", "table") === "cards" ? "cards" : "table";
  let topMode = _readLS("aqDashTopMode", "likes");  // likes | reads | like_rate | recent_reads_7d

  let dashDebounce = null;
  let dashPollTimer = null;
  let dashJustRefreshed = false;
  const dashHideTimer = { current: null };
  let ecCharts = {};

  // 待清理弹窗状态
  let clRows = [];
  let _clArmPrune = false;
  let _clArmDel = false;

  const SAFE_ZHIHU_RE = /^https:\/\/(?:www\.)?zhihu\.com\//i;
  function safeUrl(u) {
    const s = String(u || "").trim();
    return SAFE_ZHIHU_RE.test(s) ? s : "#";
  }

  function fmtExact(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    return Number(v).toLocaleString("zh-CN");
  }

  function fmtDeltaVal(v, isRate) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    const n = Number(v);
    if (isRate) return n.toFixed(2) + "%";
    if (n > 0) return "+" + fmtNum(n);
    return String(n);
  }

  function fmtRate(v, digits) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    return Number(v).toFixed(digits == null ? 2 : digits) + "%";
  }

  function fmtCompact(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    const n = Number(v);
    if (n < 0) return "-" + fmtNum(Math.abs(n));
    return fmtNum(n);
  }

  function showDashStatus(html, cls, autoHideMs) {
    _showTaskStatus("dashStatus", html, cls, autoHideMs);
  }
  function hideDashStatus() {
    const el = $("dashStatus");
    if (el) el.className = "dash-status";
  }
  function setRefreshBar(pct, text, keepMs) {
    _setTaskBar(pct, text, keepMs, "dashRefreshHint", "dpFill", "dpText", dashHideTimer);
  }

  function ecInit(id) {
    if (typeof echarts === "undefined") return null;
    const dom = document.getElementById(id);
    if (!dom) return null;
    if (!ecCharts[id]) ecCharts[id] = echarts.init(dom);
    return ecCharts[id];
  }

  function ecBase() {
    return {
      color: EC_PALETTE,
      textStyle: { color: EC_TXT, fontFamily: '"Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif' },
      tooltip: {
        backgroundColor: "rgba(15, 21, 35, 0.96)",
        borderColor: "rgba(99, 102, 241, 0.35)",
        borderWidth: 1,
        textStyle: { color: EC_TXT, fontSize: 12 },
        extraCssText: "box-shadow: 0 10px 28px rgba(0,0,0,0.45); border-radius: 10px;",
        confine: true,
      },
    };
  }

  function resizeAllCharts() {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      Object.values(ecCharts).forEach((c) => {
        try {
          if (!c || c.isDisposed()) return;
          const dom = c.getDom && c.getDom();
          if (dom && dom.offsetWidth > 0 && dom.offsetHeight > 0) c.resize();
        } catch (_) { /* ignore */ }
      });
    }, 60);
  }

  /* ============================================================
     一、本地长期数据中心（/api/dashboard/history）
     ============================================================ */

  async function loadHistory(win, force) {
    if (win) {
      histState.window = win;
      _writeLS("aqDcWindow", win);
    }
    syncDcControls();
    if (!force && histData && lastHistKey === histState.window && Date.now() - lastHistLoadedAt < 60000) {
      return;
    }
    const seq = ++histReqSeq;
    if (histAbort) { try { histAbort.abort(); } catch (_) {} }
    histAbort = typeof AbortController !== "undefined" ? new AbortController() : null;
    try {
      const r = await fetch(
        "/api/dashboard/history?window=" + encodeURIComponent(histState.window),
        histAbort ? { signal: histAbort.signal } : undefined
      );
      if (!r.ok) throw new Error("HTTP " + r.status);
      const d = await r.json();
      if (seq !== histReqSeq) return;
      // 兼容离线测试 mock 返回不含 cards/points 的情况
      if (!d || typeof d !== "object" || !d.cards || !Array.isArray(d.points)) {
        histData = null;
        lastHistKey = "";
        renderDataCenter(null);
        return;
      }
      histData = d;
      lastHistKey = histState.window;
      lastHistLoadedAt = Date.now();
      renderDataCenter(d);
    } catch (e) {
      if (e && e.name === "AbortError") return;
      if (seq !== histReqSeq) return;
      histData = null;
      lastHistKey = "";
      renderDataCenter(null);
    }
  }

  function syncDcControls() {
    document.querySelectorAll("#dcWindowSwitch .dc-seg-btn").forEach((b) => {
      b.classList.toggle("sel", b.dataset.win === histState.window);
    });
    document.querySelectorAll("#dcModeSwitch .dc-seg-btn").forEach((b) => {
      b.classList.toggle("sel", b.dataset.mode === histState.mode);
    });
    const maBtn = $("dcToggleMA");
    if (maBtn) {
      maBtn.classList.toggle("on", histState.showMA);
      maBtn.hidden = histState.mode !== "delta";
    }
    const rateBtn = $("dcToggleRateOverlay");
    if (rateBtn) {
      const canOverlay = histState.mode === "delta" && ["impressions", "reads", "published", "likes"].includes(histState.metric);
      rateBtn.hidden = !canOverlay;
      rateBtn.classList.toggle("on", histState.overlayRate && canOverlay);
    }
    const finishBtn = $("dcToggleFinishOverlay");
    if (finishBtn) {
      const hasOfficial = !!(histData && histData.official && histData.official.available);
      const canFinish = hasOfficial && histState.mode === "delta" && ["impressions", "reads", "published", "likes", "ctr"].includes(histState.metric);
      finishBtn.hidden = !canFinish;
      finishBtn.classList.toggle("on", histState.overlayFinish && canFinish);
    }
  }

  function _popBadgeHTML(changeVal, isPP) {
    if (changeVal === null || changeVal === undefined || Number.isNaN(Number(changeVal))) {
      return '<span class="dc-pop flat">—</span>';
    }
    const n = Number(changeVal);
    if (Math.abs(n) < 0.05) return '<span class="dc-pop flat">持平</span>';
    const cls = n > 0 ? "up" : "down";
    const arrow = n > 0 ? "↑ " : "↓ ";
    const txt = isPP
      ? (n > 0 ? "+" : "") + n.toFixed(2) + "pp"
      : (n > 0 ? "+" : "") + n.toFixed(1) + "%";
    return '<span class="dc-pop ' + cls + '" title="较上一等长周期变化">' + arrow + esc(txt) + "</span>";
  }

  function renderOfficialLevel(official) {
    const pill = $("dcLevelPill");
    if (!pill) return;
    const lv = official && official.level;
    if (!lv || lv.level == null) {
      pill.hidden = true;
      return;
    }
    const deltaTxt = lv.yesterday_updated_score > 0 ? (" · 昨日 +" + fmtExact(lv.yesterday_updated_score)) : "";
    const ratioTxt = lv.ratio != null ? (" (" + lv.ratio + "%)") : "";
    pill.hidden = false;
    pill.innerHTML = "✦ Lv." + esc(lv.level) + " · 创作分 <b>" + fmtExact(lv.score) + "</b>"
      + (lv.score_upper ? ("/" + fmtExact(lv.score_upper)) : "") + esc(ratioTxt + deltaTxt);
    pill.title = "知乎官方创作等级与创作分";
  }

  function renderTodayLiveStrip(official) {
    const strip = $("dcLiveStrip");
    if (!strip) return;
    const today = official && official.today;
    const hp = (official && official.homepage_stats) || {};
    if (!today) {
      strip.hidden = true;
      return;
    }
    const items = [];
    if (today.show != null) items.push("<span>曝光 <b class=\"hot\">" + fmtCompact(today.show) + "</b></span>");
    if (today.pv != null) items.push("<span>阅读 <b class=\"hot\">" + fmtCompact(today.pv) + "</b></span>");
    if (today.click_rate != null) items.push("<span>CTR <b>" + Number(today.click_rate).toFixed(2) + "%</b></span>");
    if (today.read_finished_rate != null) items.push("<span>完读 <b>" + Number(today.read_finished_rate).toFixed(2) + "%</b></span>");
    if (today.upvote != null) items.push("<span>赞同 <b class=\"up\">+" + fmtCompact(today.upvote) + "</b></span>");
    if (today.collect != null) items.push("<span>收藏 <b>+" + fmtCompact(today.collect) + "</b></span>");
    if (today.comment != null) items.push("<span>评论 <b>+" + fmtCompact(today.comment) + "</b></span>");
    if (today.share != null) items.push("<span>分享 <b>+" + fmtCompact(today.share) + "</b></span>");
    if (hp.today_new_follower_count != null) {
      items.push("<span>新粉 <b class=\"up\">+" + fmtCompact(hp.today_new_follower_count) + "</b></span>");
    }
    if (!items.length) {
      strip.hidden = true;
      return;
    }
    const syncAt = official.synced_at ? String(official.synced_at).slice(11, 16) : "";
    strip.hidden = false;
    strip.innerHTML =
      '<span class="dc-live-tag"><i></i>今日盘中实时 (' + esc((today.day || "").slice(5)) + ")</span>"
      + '<div class="dc-live-items">' + items.join("") + "</div>"
      + '<span class="dc-live-time">' + (syncAt ? ("官方同步于 " + esc(syncAt) + " · 盘中数据不拉低上方完整日曲线") : "盘中实时观测") + "</span>";
  }

  function _normalizePortraitList(list) {
    if (!Array.isArray(list) || !list.length) return [];
    const maxV = Math.max(...list.map((x) => Number(x.value || 0)));
    const scale = maxV > 0 && maxV <= 1.05 ? 100 : 1;
    return list
      .map((x) => ({
        label: String(x.label || x.name || "其他"),
        pct: Number((Number(x.value || 0) * scale).toFixed(1)),
        real: x.real_value,
      }))
      .filter((x) => x.pct > 0 || (x.real != null && x.real > 0));
  }

  function renderPortraitCharts(official) {
    const sec = $("dcPortraitSection");
    if (!sec) return;
    const portrait = official && official.portrait;
    if (!portrait || typeof echarts === "undefined") {
      sec.hidden = true;
      lastPortraitSig = "";
      return;
    }
    const sig = JSON.stringify(portrait);
    if (sig === lastPortraitSig && !sec.hidden) return;
    lastPortraitSig = sig;
    const sources = _normalizePortraitList(portrait.source).sort((a, b) => b.pct - a.pct).slice(0, 6);
    const genders = _normalizePortraitList(portrait.gender).sort((a, b) => b.pct - a.pct);
    const ageRank = (lbl) => {
      if (/以下/.test(lbl)) return 10;
      const m = lbl.match(/(\d+)/);
      return m ? (parseInt(m[1], 10) + (/以上/.test(lbl) ? 50 : 20)) : 99;
    };
    const ages = _normalizePortraitList(portrait.age).sort((a, b) => ageRank(a.label) - ageRank(b.label));
    if (!sources.length && !genders.length && !ages.length) {
      sec.hidden = true;
      return;
    }
    sec.hidden = false;

    // 1) 流量来源横向条形图
    const chSrc = ecInit("chartSource");
    if (chSrc) {
      chSrc.setOption({
        ...ecBase(),
        grid: { left: 82, right: 48, top: 8, bottom: 8 },
        tooltip: {
          ...ecBase().tooltip,
          trigger: "axis",
          axisPointer: { type: "shadow" },
          formatter: (ps) => {
            const it = ps && ps[0] ? sources[ps[0].dataIndex] : null;
            if (!it) return "";
            return "<b>" + esc(it.label) + "</b>：<b>" + it.pct.toFixed(1) + "%</b>"
              + (it.real != null ? '<div style="font-size:11px;color:#93a3c0">累计访客 ' + fmtExact(it.real) + "</div>" : "");
          },
        },
        xAxis: { type: "value", show: false, max: Math.max(...sources.map((x) => x.pct), 10) * 1.12 },
        yAxis: {
          type: "category", inverse: true, data: sources.map((x) => x.label),
          axisLine: { show: false }, axisTick: { show: false },
          axisLabel: { color: EC_TXT, fontSize: 11, width: 74, overflow: "truncate" },
        },
        series: [{
          type: "bar", barMaxWidth: 14,
          data: sources.map((x, idx) => ({
            value: x.pct,
            itemStyle: {
              borderRadius: [0, 5, 5, 0],
              color: idx === 0
                ? { type: "linear", x: 0, y: 0, x2: 1, y2: 0, colorStops: [{ offset: 0, color: "#0284c7" }, { offset: 1, color: "#38bdf8" }] }
                : { type: "linear", x: 0, y: 0, x2: 1, y2: 0, colorStops: [{ offset: 0, color: "#4f46e5" }, { offset: 1, color: "#818cf8" }] },
            },
          })),
          label: { show: true, position: "right", color: EC_MUTED, fontSize: 10.5, formatter: (p) => Number(p.value).toFixed(1) + "%" },
        }],
      }, true);
    }

    // 2) 性别分布环形图
    const chGen = ecInit("chartGender");
    if (chGen) {
      const topG = genders[0] || { label: "—", pct: 0 };
      const gColor = (lbl) => lbl.includes("女") ? "#f472b6" : (lbl.includes("男") ? "#38bdf8" : "#818cf8");
      chGen.setOption({
        ...ecBase(),
        tooltip: {
          ...ecBase().tooltip,
          formatter: (p) => {
            const it = genders[p.dataIndex];
            return "<b>" + esc(p.name) + "</b>：<b>" + Number(p.value).toFixed(1) + "%</b>"
              + (it && it.real != null ? '<div style="font-size:11px;color:#93a3c0">读者数 ' + fmtExact(it.real) + "</div>" : "");
          },
        },
        legend: {
          orient: "vertical", right: 8, top: "middle", itemWidth: 9, itemHeight: 9,
          textStyle: { color: EC_MUTED, fontSize: 11 },
          formatter: (name) => {
            const g = genders.find((x) => x.label === name);
            return name + (g ? ("  " + g.pct.toFixed(1) + "%") : "");
          },
        },
        series: [{
          type: "pie", radius: ["52%", "76%"], center: ["34%", "50%"],
          itemStyle: { borderColor: "#141c2c", borderWidth: 2, borderRadius: 4 },
          label: {
            show: true, position: "center",
            formatter: () => "{big|" + topG.pct.toFixed(0) + "%}\n{sm|" + topG.label + "读者}",
            rich: {
              big: { fontSize: 18, fontWeight: 700, color: "#edf2fb", lineHeight: 22 },
              sm: { fontSize: 10.5, color: EC_MUTED, lineHeight: 15 },
            },
          },
          labelLine: { show: false },
          data: genders.map((g) => ({ name: g.label, value: g.pct, itemStyle: { color: gColor(g.label) } })),
        }],
      }, true);
    }

    // 3) 年龄段柱状图
    const chAge = ecInit("chartAge");
    if (chAge) {
      const peakAge = Math.max(...ages.map((x) => x.pct), 0);
      chAge.setOption({
        ...ecBase(),
        grid: { left: 32, right: 12, top: 22, bottom: 26 },
        tooltip: {
          ...ecBase().tooltip,
          trigger: "axis",
          formatter: (ps) => {
            const it = ps && ps[0] ? ages[ps[0].dataIndex] : null;
            if (!it) return "";
            return "<b>" + esc(it.label) + "</b>：<b>" + it.pct.toFixed(1) + "%</b>"
              + (it.real != null ? '<div style="font-size:11px;color:#93a3c0">读者数 ' + fmtExact(it.real) + "</div>" : "");
          },
        },
        xAxis: {
          type: "category", data: ages.map((x) => x.label.replace("岁", "")),
          axisLine: { lineStyle: { color: EC_BORDER } }, axisTick: { show: false },
          axisLabel: { color: EC_MUTED, fontSize: 10, interval: 0 },
        },
        yAxis: {
          type: "value", axisLabel: { color: EC_MUTED, fontSize: 10, formatter: "{value}%" },
          splitLine: { lineStyle: { color: EC_SPLIT, type: "dashed" } },
        },
        series: [{
          type: "bar", barMaxWidth: 26,
          label: { show: true, position: "top", color: EC_MUTED, fontSize: 10, formatter: (p) => Number(p.value).toFixed(0) + "%" },
          data: ages.map((x) => ({
            value: x.pct,
            itemStyle: {
              borderRadius: [5, 5, 0, 0],
              color: x.pct === peakAge
                ? { type: "linear", x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: "#34d399" }, { offset: 1, color: "#0284c7" }] }
                : { type: "linear", x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: "#818cf8" }, { offset: 1, color: "#4338ca" }] },
            },
          })),
        }],
      }, true);
    }
    resizeAllCharts();
  }

  function renderDataCenter(d) {
    const badge = $("dcSpanBadge");
    const groupsEl = $("dcMetricGroups");
    const emptyEl = $("dcTrendEmpty");
    const chartEl = $("chartHistoryTrend");
    const footEl = $("dcFootnote");
    if (!groupsEl) return;

    const official = (d && d.official) || {};
    const hasOfficial = !!official.available;
    renderOfficialLevel(official);
    renderTodayLiveStrip(official);
    renderPortraitCharts(official);

    if (!d || !d.available) {
      if (badge) {
        badge.className = "dc-span-badge";
        badge.innerHTML = '<span class="live-dot"></span>本地快照积累中';
      }
      groupsEl.innerHTML = "";
      if (chartEl) chartEl.hidden = true;
      if (emptyEl) {
        emptyEl.hidden = false;
        emptyEl.innerHTML = "<span>📡 暂无多日历史快照</span>"
          + '<span style="font-size:11.5px;opacity:.8">点击右上角「⚡ 同步官方概览」3 秒拉取近 180 天完整日度数据，或每日自动累积本地快照</span>';
      }
      if (footEl) footEl.innerHTML = "<span>支持本地长期快照 + 知乎官方 180 天日度数据无缝融合，突破知乎 30 日展示限制。</span>";
      if (window.AutoQuillShell) window.AutoQuillShell.updateDcBadge(0);
      return;
    }

    const meta = d.meta || {};
    const cards = d.cards || {};
    if (window.AutoQuillShell) window.AutoQuillShell.updateDcBadge(meta.span_days || 0);

    // 若当前选中的是官方专属指标，但官方数据不可用，自动回落到 reads
    const curSpec = METRIC_SPECS.find((s) => s.key === histState.metric);
    if (curSpec && curSpec.officialOnly && !hasOfficial) {
      histState.metric = "reads";
      _writeLS("aqDcMetric", "reads");
    }

    if (badge) {
      const exceeds = !!meta.exceeds_zhihu_30d;
      badge.className = "dc-span-badge" + (exceeds ? " exceeds" : "");
      const offDays = meta.official_days || official.official_days || 0;
      const zeroGap = (meta.missing_days || 0) === 0 ? "零缺口" : "";
      badge.innerHTML = '<span class="live-dot"></span>'
        + "持续监测 <b>" + fmtExact(meta.span_days || 0) + "</b> 天 · "
        + (hasOfficial ? ("含官方 <b>" + fmtExact(offDays) + "</b> 天" + zeroGap) : (fmtExact(meta.snapshot_days || 0) + " 个快照日"))
        + (exceeds ? " · 已突破知乎 30 日上限" : "");
    }

    const renderGroup = (title, tip, groupKey) => {
      const specs = METRIC_SPECS.filter((s) => {
        if (hasOfficial) return s.group === groupKey;
        // 兼容未同步官方数据时的经典 4+4 分组
        if (s.officialOnly) return false;
        if (s.key === "like_rate") return groupKey === "works";
        return s.group === groupKey;
      });
      const colCls = specs.length === 6 ? " cols-6" : (specs.length === 5 ? " cols-5" : "");
      let html = '<div class="dc-group">'
        + '<div class="dc-group-head"><span class="dc-group-label">' + esc(title)
        + '</span><span class="dc-group-tip">' + esc(tip) + "</span></div>"
        + '<div class="dc-card-row' + colCls + '">';
      for (const spec of specs) {
        const c = cards[spec.key] || {};
        const sel = histState.metric === spec.key ? " sel" : "";
        let mainVal = "—";
        let popHTML = '<span class="dc-pop flat">—</span>';
        let latestLabel = meta.latest_day ? meta.latest_day.slice(5) : "最新";
        let latestValHTML = "<b>—</b>";
        let cumText = "";

        if (spec.isRate) {
          const val = (histState.mode === "cum" && c.cum_rate != null) ? c.cum_rate : c.period_rate;
          mainVal = val == null ? "—" : Number(val).toFixed(2) + '<span class="unit">%</span>';
          popHTML = histState.mode === "delta" ? _popBadgeHTML(c.change_pp, true) : '<span class="dc-pop flat">均值</span>';
          if (c.latest_rate != null) {
            const goodTh = spec.key === "ctr" ? 15 : (spec.key === "read_finished_rate" ? 20 : 1.5);
            const cls = Number(c.latest_rate) >= goodTh ? "pos" : (Number(c.latest_rate) > 0 ? "hot" : "");
            latestLabel = c.latest_day ? c.latest_day.slice(5) : latestLabel;
            latestValHTML = '<b class="' + cls + '">' + Number(c.latest_rate).toFixed(2) + "%</b>";
          }
          cumText = c.cum_rate != null
            ? ("全库 " + Number(c.cum_rate).toFixed(2) + "%")
            : (c.prev_rate != null ? ("上期 " + Number(c.prev_rate).toFixed(2) + "%") : "");
        } else if (spec.isFollower) {
          if (!c.available) {
            mainVal = "—";
            latestValHTML = "<b>暂无观测</b>";
          } else if (histState.mode === "cum") {
            mainVal = fmtCompact(c.cum_latest) + '<span class="unit">人</span>';
            popHTML = _popBadgeHTML(c.change_pct, false);
            if (c.latest_delta != null) {
              const cls = c.latest_delta > 0 ? "pos" : "";
              latestValHTML = '<b class="' + cls + '">' + fmtDeltaVal(c.latest_delta, false) + "</b>";
            }
            cumText = c.period_delta != null ? "区间 " + fmtDeltaVal(c.period_delta, false) : "";
          } else {
            mainVal = c.period_delta != null
              ? ((c.period_delta > 0 ? "+" : "") + fmtCompact(c.period_delta) + '<span class="unit">人</span>')
              : "—";
            popHTML = _popBadgeHTML(c.change_pct, false);
            if (c.latest_delta != null) {
              const cls = c.latest_delta > 0 ? "pos" : "";
              latestValHTML = '<b class="' + cls + '">' + fmtDeltaVal(c.latest_delta, false) + "</b>";
            }
            cumText = c.cum_latest != null ? "当前 " + fmtExact(c.cum_latest) : "";
          }
        } else {
          const unavailable = !!spec.officialOnly && c.available === false;
          const mainRaw = unavailable ? null : ((histState.mode === "cum" && c.cum_latest != null) ? c.cum_latest : c.period_total);
          mainVal = mainRaw == null ? "—" : fmtCompact(mainRaw) + (spec.unit ? '<span class="unit">' + esc(spec.unit) + "</span>" : "");
          popHTML = unavailable ? '<span class="dc-pop flat">—</span>'
            : (histState.mode === "delta" ? _popBadgeHTML(c.change_pct, false) : '<span class="dc-pop flat">累计</span>');
          if (c.latest_delta != null) {
            const cls = c.latest_delta > 0 ? (["reads", "likes", "impressions"].includes(spec.key) ? "hot" : "pos") : "";
            const gapTag = (c.latest_gap_days && c.latest_gap_days > 1) ? ("(" + c.latest_gap_days + "日)") : "";
            latestLabel = (c.latest_day ? c.latest_day.slice(5) : latestLabel) + gapTag;
            latestValHTML = '<b class="' + cls + '">' + fmtDeltaVal(c.latest_delta, false) + "</b>";
          }
          const cumLabel = spec.key === "published" ? "现存 " : "累计 ";
          cumText = c.cum_latest != null
            ? (histState.mode === "cum"
              ? ("区间 +" + fmtCompact(c.period_total || 0))
              : (cumLabel + fmtCompact(c.cum_latest)))
            : (c.daily_avg ? ("日均 " + fmtCompact(c.daily_avg)) : "");
        }

        html += '<button type="button" class="dc-mcard' + sel + '" data-metric="' + spec.key + '" style="--mc:' + spec.color + '">'
          + '<div class="dc-mc-top"><span class="dc-mc-name"><i class="dc-mc-dot"></i>' + esc(spec.label) + "</span>" + popHTML + "</div>"
          + '<div class="dc-mc-val">' + mainVal + "</div>"
          + '<div class="dc-mc-foot">'
          + '<span class="dc-mc-latest">' + esc(latestLabel) + " " + latestValHTML + "</span>"
          + (cumText ? '<span class="dc-mc-cum">' + esc(cumText) + "</span>" : "")
          + "</div></button>";
      }
      html += "</div></div>";
      return html;
    };

    groupsEl.innerHTML =
      renderGroup("作品与流量", hasOfficial ? "融合官方曝光 / CTR / 完读率 · 点击任意卡片切换趋势曲线" : "点击任意卡片切换下方趋势曲线", "works")
      + renderGroup("互动与增长", hasOfficial ? "官方精准日增 + 本地逐篇高水位双源校验" : "逐篇高水位增量，不受单篇回落干扰", "inter");

    groupsEl.querySelectorAll(".dc-mcard").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (histState.metric === btn.dataset.metric) return;
        histState.metric = btn.dataset.metric;
        _writeLS("aqDcMetric", histState.metric);
        // 仅切换高亮样式 + 重绘主趋势图，绝不重建 12 张卡与 3 张画像图
        groupsEl.querySelectorAll(".dc-mcard").forEach((x) => {
          x.classList.toggle("sel", x.dataset.metric === histState.metric);
        });
        syncDcControls();
        renderHistoryTrendChart(histData);
      });
    });

    syncDcControls();
    renderHistoryTrendChart(d);

    if (footEl) {
      const spanTxt = (meta.first_date || "—") + " ~ " + (meta.last_date || "—");
      const winGaps = (d.points || []).filter((p) => p.is_gap).length;
      const gapNote = winGaps > 0
        ? " · 当前窗口含 <b>" + winGaps + "</b> 处跨日合并点（空心点按日均展示，悬浮看区间实测总量）"
        : " · 当前窗口连续记录无缺口";
      const offNote = hasOfficial
        ? (" · 官方同步于 " + esc(String(official.synced_at || "").replace("T", " ").slice(0, 16)))
        : " · 可点右上角「⚡ 同步官方概览」补全曝光/CTR/完读率与读者画像";
      const anomNote = meta.anomaly_points > 0
        ? " · 已过滤 <b>" + meta.anomaly_points + "</b> 处单篇指标异常回落"
        : "";
      footEl.innerHTML =
        '<span>归档跨度：<b>' + esc(spanTxt) + "</b>（共 " + fmtExact(meta.snapshot_days || 0) + " 个实测日" + gapNote + anomNote + offNote + "）</span>"
        + "<span>突破知乎 30 日展示限制 · 本地永久留档</span>";
    }
  }

  function _movingAverage(values, win) {
    const out = [];
    for (let i = 0; i < values.length; i++) {
      let sum = 0;
      let cnt = 0;
      for (let j = Math.max(0, i - win + 1); j <= i; j++) {
        const v = values[j];
        if (v !== null && v !== undefined && !Number.isNaN(Number(v))) {
          sum += Number(v);
          cnt++;
        }
      }
      out.push(cnt ? Number((sum / cnt).toFixed(2)) : null);
    }
    return out;
  }

  function renderHistoryTrendChart(d) {
    const chartEl = $("chartHistoryTrend");
    const emptyEl = $("dcTrendEmpty");
    const titleEl = $("dcChartTitle");
    const metaEl = $("dcChartMeta");
    if (!chartEl) return;

    const spec = METRIC_SPECS.find((s) => s.key === histState.metric) || METRIC_SPECS[1];
    const pts = (d && Array.isArray(d.points)) ? d.points : [];
    const winLabel = WINDOW_LABELS[histState.window] || histState.window;
    const modeLabel = histState.mode === "cum" ? "累计走势" : "每日新增";

    if (titleEl) {
      titleEl.innerHTML = '<i class="dot" style="background:' + spec.color + ';color:' + spec.color + '"></i>'
        + esc(spec.label + " · " + modeLabel)
        + '<span style="font-size:11px;font-weight:400;color:var(--muted)">(' + esc(winLabel) + ")</span>";
    }

    if (!pts.length) {
      chartEl.hidden = true;
      if (emptyEl) {
        emptyEl.hidden = false;
        emptyEl.innerHTML = "<span>当前时间窗口内暂无趋势点</span>";
      }
      if (metaEl) metaEl.innerHTML = "";
      return;
    }

    const days = pts.map((p) => p.day);
    let runningSum = 0;
    let hasRunning = false;
    const yValues = pts.map((p) => {
      if (histState.mode === "cum") {
        const direct = (p.cum || {})[spec.key];
        if (direct != null) return Number(direct);
        const dv = (p.delta || {})[spec.key];
        if (spec.isRate) return dv == null ? null : Number(dv);
        if (dv != null) {
          runningSum += Number(dv);
          hasRunning = true;
          return runningSum;
        }
        return hasRunning ? runningSum : null;
      }
      const src = p.daily_rate || p.delta || {};
      const v = src[spec.key];
      return v == null ? null : Number(v);
    });

    const hasAnyValue = yValues.some((v) => v !== null && v !== undefined);
    if (!hasAnyValue) {
      chartEl.hidden = true;
      if (emptyEl) {
        emptyEl.hidden = false;
        if (d && !d.has_deltas && histState.mode === "delta") {
          emptyEl.innerHTML = "<span>📌 当前仅有 1 天快照基线</span>"
            + '<span style="font-size:11.5px;opacity:.8">明日新增快照后将自动呈现每日新增趋势；可先切换右上角「累计走势」查看</span>';
        } else {
          emptyEl.innerHTML = "<span>当前窗口暂无「" + esc(spec.label) + "」观测记录</span>"
            + '<span style="font-size:11.5px;opacity:.8">切换到其他指标或更长时间范围查看</span>';
        }
      }
      if (metaEl) metaEl.innerHTML = "";
      return;
    }

    chartEl.hidden = false;
    if (emptyEl) emptyEl.hidden = true;

    // 顶部摘要（合计 / 日均 / 峰值）
    if (metaEl) {
      const card = (d.cards || {})[spec.key] || {};
      let peakVal = -Infinity;
      let peakDay = "";
      pts.forEach((p, idx) => {
        const v = yValues[idx];
        if (v != null && v > peakVal) { peakVal = v; peakDay = p.day; }
      });
      const parts = [];
      if (spec.isRate) {
        if (card.period_rate != null) parts.push("区间综合 <b>" + Number(card.period_rate).toFixed(2) + "%</b>");
        if (peakDay) parts.push("峰值 <b>" + peakDay.slice(5) + " (" + peakVal.toFixed(2) + "%)</b>");
      } else if (spec.isFollower) {
        if (card.cum_latest != null) parts.push("最新 <b>" + fmtExact(card.cum_latest) + "</b>");
        if (card.period_delta != null) parts.push("区间净增 <b>" + fmtDeltaVal(card.period_delta, false) + "</b>");
      } else if (histState.mode === "cum") {
        if (card.cum_latest != null) parts.push("当前累计 <b>" + fmtExact(card.cum_latest) + "</b>");
        if (card.period_total != null) parts.push("区间新增 <b>+" + fmtExact(card.period_total) + "</b>");
      } else {
        if (card.period_total != null) parts.push("区间合计 <b>" + fmtExact(card.period_total) + "</b>");
        if (card.daily_avg != null) parts.push("日均 <b>" + fmtCompact(card.daily_avg) + "</b>");
        if (peakDay && peakVal > 0) parts.push("峰值 <b>" + peakDay.slice(5) + " (" + fmtCompact(peakVal) + ")</b>");
      }
      metaEl.innerHTML = parts.map((s) => "<span>" + s + "</span>").join("");
    }

    const hasOfficial = !!(d && d.official && d.official.available);
    const canOverlayRate = histState.mode === "delta"
      && histState.overlayRate
      && ["impressions", "reads", "published", "likes"].includes(spec.key);
    const canOverlayFinish = hasOfficial
      && histState.mode === "delta"
      && histState.overlayFinish
      && ["impressions", "reads", "published", "likes", "ctr"].includes(spec.key);
    const hasRightAxis = canOverlayRate || canOverlayFinish;

    const seriesData = pts.map((p, idx) => {
      const v = yValues[idx];
      if (v === null) return null;
      const isGap = histState.mode === "delta" && !!p.is_gap;
      return {
        value: v,
        symbol: isGap ? "emptyCircle" : "circle",
        symbolSize: isGap ? 7 : (pts.length <= 15 ? 6 : 4),
        itemStyle: isGap
          ? { color: "#0b0e14", borderColor: spec.color, borderWidth: 2 }
          : { color: spec.color },
      };
    });

    const series = [
      {
        name: spec.label,
        type: "line",
        smooth: 0.28,
        connectNulls: true,
        showSymbol: pts.length <= 35,
        lineStyle: { width: 2.5, color: spec.color, shadowColor: spec.areaTop, shadowBlur: 10 },
        itemStyle: { color: spec.color },
        areaStyle: {
          color: {
            type: "linear", x: 0, y: 0, x2: 0, y2: 1,
            colorStops: [
              { offset: 0, color: spec.areaTop },
              { offset: 1, color: spec.areaBot },
            ],
          },
        },
        data: seriesData,
      },
    ];

    if (histState.mode === "delta" && histState.showMA && pts.length >= 4) {
      series.push({
        name: "7日均线",
        type: "line",
        smooth: 0.35,
        connectNulls: true,
        showSymbol: false,
        lineStyle: { width: 1.6, type: "dashed", color: "rgba(226, 232, 240, 0.55)" },
        itemStyle: { color: "#cbd5e1" },
        data: _movingAverage(yValues, 7),
      });
    }

    const yAxes = [
      {
        type: "value",
        scale: histState.mode === "cum" || spec.isFollower,
        axisLabel: {
          color: EC_MUTED,
          fontSize: 11,
          formatter: (val) => spec.isRate ? (val + "%") : fmtCompact(val),
        },
        splitLine: { lineStyle: { color: EC_SPLIT, type: "dashed" } },
      },
    ];

    if (hasRightAxis) {
      const rightName = (canOverlayRate && canOverlayFinish) ? "比率(%)" : (canOverlayFinish ? "完读率" : "赞同率");
      const rightColor = canOverlayFinish && !canOverlayRate ? "#a5b4fc" : "#6ee7b7";
      yAxes.push({
        type: "value",
        name: rightName,
        nameGap: 10,
        nameTextStyle: { color: rightColor, fontSize: 10.5 },
        axisLabel: { color: rightColor, fontSize: 10.5, formatter: "{value}%" },
        splitLine: { show: false },
      });
      if (canOverlayRate) {
        series.push({
          name: "赞同率(%)",
          type: "line",
          yAxisIndex: 1,
          smooth: 0.3,
          connectNulls: true,
          showSymbol: pts.length <= 20,
          symbolSize: 4,
          lineStyle: { width: 1.8, color: "#34d399", type: "solid" },
          itemStyle: { color: "#34d399" },
          data: pts.map((p) => (p.delta && p.delta.like_rate != null ? p.delta.like_rate : null)),
        });
      }
      if (canOverlayFinish) {
        series.push({
          name: "完读率(%)",
          type: "line",
          yAxisIndex: 1,
          smooth: 0.3,
          connectNulls: true,
          showSymbol: pts.length <= 20,
          symbolSize: 4,
          lineStyle: { width: 1.8, color: "#818cf8", type: "solid" },
          itemStyle: { color: "#818cf8" },
          data: pts.map((p) => (p.delta && p.delta.read_finished_rate != null ? p.delta.read_finished_rate : null)),
        });
      }
    }

    const needZoom = pts.length > 36;
    const ch = ecInit("chartHistoryTrend");
    if (!ch) return;

    ch.setOption({
      ...ecBase(),
      grid: {
        left: 50,
        right: hasRightAxis ? 52 : 18,
        top: hasRightAxis ? 32 : 22,
        bottom: needZoom ? 54 : 30,
      },
      tooltip: {
        ...ecBase().tooltip,
        trigger: "axis",
        axisPointer: {
          type: "line",
          lineStyle: { color: "rgba(148, 163, 184, 0.35)", width: 1, type: "dashed" },
        },
        formatter: (params) => {
          if (!params || !params.length) return "";
          const idx = params[0].dataIndex;
          const pt = pts[idx];
          if (!pt) return "";
          let html = '<div style="font-weight:600;margin-bottom:4px;color:#f1f5fd">' + esc(pt.day);
          if (histState.mode === "delta" && pt.is_gap) {
            html += ' <span style="font-size:10.5px;font-weight:400;color:#fbbf24">跨 ' + pt.gap_days + " 天合并观测 (" + esc((pt.prev_day || "").slice(5)) + "→" + esc(pt.day.slice(5)) + ")</span>";
          }
          html += "</div>";
          const rawDelta = (pt.delta || {})[spec.key];
          const rateVal = (pt.daily_rate || {})[spec.key];
          const cumVal = (pt.cum || {})[spec.key];
          if (histState.mode === "cum") {
            const shownCum = cumVal != null ? cumVal : yValues[idx];
            html += '<div><span style="color:' + spec.color + '">●</span> ' + esc(spec.label)
              + (spec.isRate ? "：" : "累计：") + "<b>"
              + (spec.isRate ? fmtRate(shownCum, 2) : fmtExact(shownCum)) + "</b></div>";
            if (rawDelta != null && !spec.isRate) {
              html += '<div style="color:#93a3c0;font-size:11px">当日增量：' + esc(fmtDeltaVal(rawDelta, false)) + "</div>";
            }
          } else {
            if (spec.isRate) {
              html += '<div><span style="color:' + spec.color + '">●</span> 当期' + esc(spec.label) + "：<b>" + fmtRate(rawDelta, 2) + "</b></div>";
              if (spec.key === "like_rate") {
                html += '<div style="color:#93a3c0;font-size:11px">新增赞同 ' + fmtExact((pt.delta || {}).likes)
                  + " / 新增阅读 " + fmtExact((pt.delta || {}).reads) + "</div>";
              } else if (spec.key === "ctr") {
                html += '<div style="color:#93a3c0;font-size:11px">当日阅读 ' + fmtExact((pt.delta || {}).reads)
                  + " / 当日曝光 " + fmtExact((pt.delta || {}).impressions) + "</div>";
              }
            } else {
              html += '<div><span style="color:' + spec.color + '">●</span> '
                + (pt.is_gap ? "折合日均：" : "当日新增：")
                + "<b>" + fmtExact(pt.is_gap ? rateVal : rawDelta) + (spec.unit ? " " + esc(spec.unit) : "") + "</b></div>";
              if (pt.is_gap) {
                html += '<div style="color:#fcd34d;font-size:11px">该区间实测总新增：+' + fmtExact(rawDelta) + "</div>";
              }
              if (cumVal != null) {
                html += '<div style="color:#93a3c0;font-size:11px">当日累计总量：' + fmtExact(cumVal) + "</div>";
              }
            }
          }
          // 额外叠加线展示
          params.slice(1).forEach((item) => {
            if (item.value != null) {
              const vStr = item.seriesName.includes("%") ? Number(item.value).toFixed(2) + "%" : fmtExact(item.value);
              html += '<div style="font-size:11px;color:#cbd5e1">' + item.marker + esc(item.seriesName) + "：<b>" + vStr + "</b></div>";
            }
          });
          if (pt.anomaly_count > 0) {
            html += '<div style="font-size:10.5px;color:#fbbf24;margin-top:3px">⚠ 当日已过滤 ' + pt.anomaly_count + " 篇单篇回落异常</div>";
          }
          return html;
        },
      },
      xAxis: {
        type: "category",
        boundaryGap: false,
        data: days,
        axisLine: { lineStyle: { color: EC_BORDER } },
        axisTick: { show: false },
        axisLabel: {
          color: EC_MUTED,
          fontSize: 11,
          formatter: (val) => (days.length > 90 ? val.slice(2, 10) : val.slice(5)),
        },
      },
      yAxis: yAxes,
      dataZoom: needZoom ? [
        { type: "inside", start: 0, end: 100 },
        {
          type: "slider", height: 18, bottom: 6,
          borderColor: "rgba(43,53,80,0.8)",
          backgroundColor: "rgba(15,20,32,0.8)",
          fillerColor: "rgba(99,102,241,0.22)",
          handleStyle: { color: spec.color, borderColor: spec.color },
          textStyle: { color: EC_MUTED, fontSize: 10 },
        },
      ] : [],
      series: series,
    }, true);
    ch.resize();
  }

  /* ============================================================
     二、筛选口径作品库查询（/api/dashboard）
     ============================================================ */

  function dashParams() {
    const p = new URLSearchParams();
    p.set("q", dashState.q.trim());
    p.set("start", dashState.start);
    p.set("end", dashState.end);
    p.set("genre", dashState.genre || "");
    p.set("min_likes", dashState.minLikes || 0);
    p.set("min_reads", dashState.minReads || 0);
    p.set("min_comments", dashState.minComments || 0);
    p.set("sort", dashState.sort);
    p.set("direction", dashState.direction);
    return p.toString();
  }

  async function loadDashboard(keepPage, reloadHistory, force) {
    const reqSeq = ++dashReqSeq;
    if (dashAbort) { try { dashAbort.abort(); } catch (_) {} dashAbort = null; }
    if (!keepPage) dashState.page = 1;
    const qs = dashParams();
    const histFresh = reloadHistory === false;
    if (!histFresh) {
      loadHistory(histState.window, !!force);
    }
    if (!force && dashData && dashData.generated_at !== "" && lastDashKey === qs && Date.now() - lastDashLoadedAt < 60000) {
      if (!keepPage || dashState.page !== lastRenderedPage) {
        renderDashDetail(dashData.rows || []);
      }
      if (dashView === "stats" && chartsDirty) {
        chartsDirty = false;
        renderCharts(dashData.rows || [], dashData.funnel_summary || {});
      } else {
        resizeAllCharts();
      }
      return;
    }
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    dashAbort = ctrl;
    try {
      const r = await fetch("/api/dashboard?" + qs, ctrl ? { signal: ctrl.signal } : undefined);
      const d = await r.json();
      if (reqSeq !== dashReqSeq) return;
      dashData = d;
      lastDashKey = qs;
      lastDashLoadedAt = Date.now();
      renderDashHeader(d);
      renderGenreOptions(d.genres || []);
      renderKpis(d.stats || {}, d.all_total || 0, d.funnel_summary || {});
      renderFilterChips();
      if (dashView === "stats") {
        chartsDirty = false;
        renderCharts(d.rows || [], d.funnel_summary || {});
      } else {
        chartsDirty = true;
      }
      renderDashDetail(d.rows || []);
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
      if (e && e.name === "AbortError") return;
      const wrap = $("dashTable");
      if (wrap) wrap.innerHTML = '<div class="dash-empty"><span class="em">⚠️</span>加载失败：' + esc(e.message) + "</div>";
    }
  }

  function renderDashHeader(d) {
    const cnt = $("dashCount");
    if (cnt) cnt.innerHTML = "显示 <b>" + (d.total || 0) + "</b> / 共 <b>" + (d.all_total || 0) + "</b> 条";
    const snap = $("dashSnap");
    if (snap) {
      snap.textContent = d.generated_at ? "快照 " + d.generated_at.slice(0, 10) : "快照 · 暂无";
      snap.classList.toggle("ok", !!d.generated_at);
    }
  }

  function renderSrcInfo(d) {
    const el = $("dashSrcLine");
    if (!el) return;
    const gen = d.generated_at ? d.generated_at.replace("T", " ").slice(0, 16) : "无快照";
    el.innerHTML = "<span>快照文件：<b>" + esc(baseName(d.source_file)) + "</b> · 抓取时间：" + esc(gen) + "</span>";
    const feedback = d.feedback_refresh || {};
    const statusNames = { done: "完成", error: "失败", running: "进行中", stopped: "已停止", interrupted: "上次中断" };
    const rows = (feedback.history || []).slice(0, 7);
    if (rows.length) {
      el.innerHTML += '<details><summary>最近反馈更新节点（' + rows.length + '）</summary>'
        + rows.map((node) => "<p>" + esc((node.observed_at || node.finished_at || node.started_at || "").replace("T", " ").slice(0, 16))
          + " · " + (node.source === "automation" ? "每日自动" : "手动") + " · "
          + esc(statusNames[node.status] || node.status)
          + (node.status === "done" ? " · " + fmtNum(node.count || 0) + " 篇" : " · " + esc(node.message || "")) + "</p>").join("")
        + "</details>";
    }
  }

  function renderGenreOptions(genres) {
    // 1) 左侧筛选下拉
    const sel = $("dashGenre");
    if (sel) {
      const prev = dashState.genre || "";
      let html = '<option value="">全部题材</option>';
      genres.forEach((g) => {
        html += '<option value="' + esc(g.name) + '">' + esc(g.name) + " (" + g.count + ")</option>";
      });
      sel.innerHTML = html;
      sel.value = prev;
    }
    // 2) 明细顶部快筛 pills（知乎内容分析风格）
    const pills = $("dashGenrePills");
    if (pills) {
      if (!genres.length) {
        pills.innerHTML = "";
        return;
      }
      const allCnt = dashData.all_total || genres.reduce((s, g) => s + (g.count || 0), 0);
      let html = '<button type="button" class="genre-pill-btn' + (!dashState.genre ? " sel" : "") + '" data-genre="">'
        + '全部 <span class="cnt">' + allCnt + "</span></button>";
      genres.slice(0, 12).forEach((g) => {
        html += '<button type="button" class="genre-pill-btn' + (dashState.genre === g.name ? " sel" : "")
          + '" data-genre="' + esc(g.name) + '">' + esc(g.name)
          + ' <span class="cnt">' + g.count + "</span></button>";
      });
      pills.innerHTML = html;
      pills.querySelectorAll(".genre-pill-btn").forEach((b) => {
        b.addEventListener("click", () => {
          dashState.genre = b.dataset.genre || "";
          if ($("dashGenre")) $("dashGenre").value = dashState.genre;
          loadDashboard(false, false);
        });
      });
    }
  }

  function kpiCard(label, value, sub, barPct) {
    let bar = "";
    if (barPct !== undefined) {
      const p = Math.min(100, Math.max(0, barPct));
      bar = '<div class="kpi-bar"><i style="width:' + p + '%"></i></div>';
    }
    return '<div class="kpi-card"><div class="kpi-label">' + esc(label)
      + '</div><div class="kpi-value">' + value
      + '</div><div class="kpi-sub">' + esc(sub) + "</div>" + bar + "</div>";
  }

  function renderKpis(st, allTotal, funnel) {
    const box = $("dashKpis");
    const sum = $("dashSummary");
    if (!box) return;
    if (!st || !st.total) {
      box.innerHTML = kpiCard("当前结果", "0", "无匹配内容，调整左侧筛选试试");
      if (sum) sum.innerHTML = "";
      return;
    }
    const likeRate = st.sum_reads ? (st.sum_likes * 100 / st.sum_reads) : 0;
    const engage = (st.sum_likes || 0) + (st.sum_comments || 0) + (st.sum_collects || 0) + (st.sum_favors || 0);
    const medReadsTxt = st.median_reads != null ? (" · 中位 " + fmtNum(st.median_reads)) : "";
    const medLikesTxt = st.median_likes != null ? (" · 中位 " + fmtNum(st.median_likes)) : "";
    const ctrSub = (funnel && funnel.covered > 0 && funnel.avg_ctr != null)
      ? (" · 漏斗CTR " + Number(funnel.avg_ctr).toFixed(1) + "%")
      : "";
    box.innerHTML =
      kpiCard("已发布", fmtNum(st.total) + '<span class="sub"> 篇</span>',
              "有赞 " + st.liked + " · 覆盖 " + st.liked_ratio + "%", st.liked_ratio) +
      kpiCard("阅读合计", fmtNum(st.sum_reads), "篇均 " + fmtNum(st.avg_reads) + medReadsTxt) +
      kpiCard("赞同合计", fmtNum(st.sum_likes), "篇均 " + fmtNum(st.avg_likes) + medLikesTxt) +
      kpiCard("评论合计", fmtNum(st.sum_comments),
              "藏 " + fmtNum(st.sum_collects) + " / 喜 " + fmtNum(st.sum_favors)) +
      kpiCard("赞同率", likeRate.toFixed(2) + "%", "赞同 ÷ 阅读" + ctrSub, Math.min(100, likeRate * 25)) +
      kpiCard("篇均互动", fmtNum(Math.round(engage / st.total)), "赞+评+藏+喜 / 篇");
    if (sum) {
      const dmin = (st.date_min || "").slice(0, 10);
      const dmax = (st.date_max || "").slice(0, 10);
      const funnelTag = (funnel && funnel.covered > 0)
        ? '<span><span class="k">漏斗覆盖</span><b>' + funnel.covered + "</b>/" + funnel.total
          + " 篇 · 总曝光 <b>" + fmtNum(funnel.sum_impressions || 0) + "</b></span>"
        : "";
      sum.innerHTML =
        '<span><span class="k">统计口径</span>' + (dashState.genre ? ("题材「" + esc(dashState.genre) + "」+ ") : "") + "当前筛选条件</span>"
        + '<span><span class="k">数据窗口</span><b>' + esc(dmin || "—") + " ~ " + esc(dmax || "—") + "</b></span>"
        + '<span><span class="k">快照总量</span><b>' + fmtNum(allTotal || st.total) + "</b> 篇，本次纳入 <b>" + fmtNum(st.total) + "</b> 篇</span>"
        + funnelTag;
    }
  }

  function activeFilterItems() {
    const items = [];
    if (dashState.q.trim()) {
      items.push({ key: "q", label: "关键词：" + dashState.q.trim(),
        clean: () => { dashState.q = ""; $("dashQ").value = ""; } });
    }
    if (dashState.genre) {
      items.push({ key: "genre", label: "题材：" + dashState.genre,
        clean: () => { dashState.genre = ""; if ($("dashGenre")) $("dashGenre").value = ""; } });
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
        clean: () => {
          dashState.sort = "newest"; dashState.direction = "desc";
          $("dashSort").value = "newest";
          if ($("dashDetailSort")) $("dashDetailSort").value = "newest";
        } });
    }
    return items;
  }

  function renderFilterChips() {
    const bar = $("dashFilterbar");
    if (!bar) return;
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
      if (it) { it.clean(); loadDashboard(false, false); }
    }));
    const clr = $("dashClearAll");
    if (clr) clr.addEventListener("click", resetDashboard);
  }

  /* ============================================================
     三、升级 6 图结构分析（保留全部 ID 并强化可读性与交互）
     ============================================================ */

  function _monthStats(rows) {
    const map = {};
    rows.forEach((r) => {
      const m = (r.publish_date || "").slice(0, 7);
      if (!m) return;
      if (!map[m]) map[m] = { n: 0, likes: 0, reads: 0 };
      map[m].n += 1;
      map[m].likes += r.likes || 0;
      map[m].reads += r.reads || 0;
    });
    const labels = Object.keys(map).sort();
    return {
      labels,
      counts: labels.map((k) => map[k].n),
      avgLikes: labels.map((k) => map[k].n ? Number((map[k].likes / map[k].n).toFixed(1)) : 0),
      likeRates: labels.map((k) => map[k].reads ? Number((map[k].likes * 100 / map[k].reads).toFixed(2)) : 0),
    };
  }

  function _bucket(likes) {
    if (likes <= 0) return "0";
    if (likes <= 10) return "1-10";
    if (likes <= 50) return "11-50";
    if (likes <= 100) return "51-100";
    if (likes <= 500) return "101-500";
    return "500+";
  }

  function _median(arr) {
    if (!arr.length) return 0;
    const s = [...arr].sort((a, b) => a - b);
    const mid = Math.floor(s.length / 2);
    return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
  }

  function renderTopChart(rows) {
    const ch = ecInit("chartTop");
    if (!ch) return;
    let pool = [...rows];
    let valFn = (r) => r.likes || 0;
    let fmtLabel = (v) => fmtNum(v);
    let barColor = ["#6366f1", "#a78bfa"];
    let titleName = "赞同";

    if (topMode === "reads") {
      valFn = (r) => r.reads || 0;
      barColor = ["#0284c7", "#38bdf8"];
      titleName = "阅读";
    } else if (topMode === "like_rate") {
      pool = pool.filter((r) => (r.reads || 0) >= 30);
      if (!pool.length) pool = [...rows];
      valFn = (r) => r.like_rate != null ? Number(r.like_rate) : (r.reads ? Number((r.likes * 100 / r.reads).toFixed(2)) : 0);
      fmtLabel = (v) => Number(v).toFixed(1) + "%";
      barColor = ["#059669", "#34d399"];
      titleName = "赞同率";
    } else if (topMode === "recent_reads_7d") {
      pool = pool.filter((r) => r.recent_reads_7d != null && r.recent_reads_7d > 0);
      valFn = (r) => r.recent_reads_7d || 0;
      barColor = ["#d97706", "#fbbf24"];
      titleName = "近7日新增阅读";
    }

    const top = pool.sort((a, b) => valFn(b) - valFn(a)).slice(0, 12);
    if (!top.length) {
      ch.setOption({
        ...ecBase(),
        title: { text: "暂无近 7 日增量排名（需积累多日快照）", left: "center", top: "middle",
                 textStyle: { color: EC_MUTED, fontSize: 12, fontWeight: 400 } },
        xAxis: { show: false }, yAxis: { show: false }, series: [],
      }, true);
      return;
    }

    const labels = top.map((r) => (r.title || "(无标题)").slice(0, 18));
    ch.setOption({
      ...ecBase(),
      title: { show: false },
      grid: { left: 162, right: 54, top: 8, bottom: 22 },
      tooltip: {
        ...ecBase().tooltip,
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: (ps) => {
          const item = ps && ps[0];
          if (!item) return "";
          const row = top[item.dataIndex];
          if (!row) return "";
          return '<div style="font-weight:600;max-width:280px;white-space:normal;margin-bottom:4px">' + esc(row.title) + "</div>"
            + '<div style="font-size:11px;color:#93a3c0">' + esc(row.publish_date || "") + " · " + esc(row.genre || "其他") + "</div>"
            + '<div style="margin-top:4px">' + esc(titleName) + "：<b>" + esc(fmtLabel(valFn(row))) + "</b></div>"
            + '<div style="font-size:11px;color:#cbd5e1">阅读 ' + fmtExact(row.reads)
            + " · 赞同 " + fmtExact(row.likes) + " · 收藏 " + fmtExact(row.collects) + "</div>"
            + '<div style="font-size:10.5px;color:#7dd3fc;margin-top:3px">点击柱条打开知乎原文 ↗</div>';
        },
      },
      xAxis: {
        type: "value",
        axisLabel: { color: EC_MUTED, fontSize: 10.5, formatter: (v) => fmtLabel(v) },
        splitLine: { lineStyle: { color: EC_SPLIT, type: "dashed" } },
      },
      yAxis: {
        type: "category", data: labels, inverse: true,
        axisLabel: { color: EC_TXT, fontSize: 11, width: 148, overflow: "truncate", interval: 0 },
        axisLine: { lineStyle: { color: EC_BORDER } },
        axisTick: { show: false },
      },
      series: [{
        type: "bar",
        name: titleName,
        barMaxWidth: 16,
        data: top.map((r) => valFn(r)),
        label: {
          show: true, position: "right", color: EC_MUTED, fontSize: 10.5,
          formatter: (p) => fmtLabel(p.value),
        },
        itemStyle: {
          borderRadius: [0, 5, 5, 0],
          color: {
            type: "linear", x: 0, y: 0, x2: 1, y2: 0,
            colorStops: [
              { offset: 0, color: barColor[0] },
              { offset: 1, color: barColor[1] },
            ],
          },
        },
      }],
    }, true);

    ch.off("click");
    ch.on("click", (params) => {
      const row = top[params.dataIndex];
      const href = row ? safeUrl(row.url) : "#";
      if (href !== "#") window.open(href, "_blank", "noopener");
    });
  }

  function renderCharts(rows, funnelSummary) {
    if (typeof echarts === "undefined") return;
    const emptyEl = $("dashChartsEmpty");
    if (!rows.length) {
      if (emptyEl) emptyEl.hidden = false;
      ["chartTrend", "chartFunnel", "chartDist", "chartGenre", "chartTop", "chartScatter"].forEach((id) => {
        if (ecCharts[id]) ecCharts[id].clear();
      });
      return;
    }
    if (emptyEl) emptyEl.hidden = true;

    // 1) 发布节奏 + 月度赞同率
    const tr = _monthStats(rows);
    ecInit("chartTrend").setOption({
      ...ecBase(),
      grid: { left: 42, right: 44, top: 26, bottom: 30 },
      tooltip: { ...ecBase().tooltip, trigger: "axis" },
      legend: { top: 0, right: 4, itemWidth: 10, itemHeight: 6, textStyle: { color: EC_MUTED, fontSize: 10.5 } },
      xAxis: {
        type: "category", data: tr.labels,
        axisLine: { lineStyle: { color: EC_BORDER } },
        axisTick: { show: false },
        axisLabel: { color: EC_MUTED, fontSize: 10.5, interval: Math.max(0, Math.ceil(tr.labels.length / 10) - 1) },
      },
      yAxis: [
        { type: "value", axisLabel: { color: EC_MUTED, fontSize: 10.5 }, splitLine: { lineStyle: { color: EC_SPLIT, type: "dashed" } } },
        { type: "value", axisLabel: { color: "#6ee7b7", fontSize: 10.5, formatter: "{value}%" }, splitLine: { show: false } },
      ],
      series: [
        {
          type: "bar", name: "发布篇数", data: tr.counts, barMaxWidth: 28,
          itemStyle: {
            borderRadius: [5, 5, 0, 0],
            color: { type: "linear", x: 0, y: 0, x2: 0, y2: 1,
              colorStops: [{ offset: 0, color: "#818cf8" }, { offset: 1, color: "rgba(99,102,241,0.35)" }] },
          },
        },
        {
          type: "line", name: "月赞同率", yAxisIndex: 1, smooth: 0.3, symbolSize: 5,
          lineStyle: { width: 2, color: "#34d399" },
          itemStyle: { color: "#34d399" },
          data: tr.likeRates,
        },
      ],
    }, true);

    // 2) 内容转化漏斗（清晰横向比例条 + 真实曝光漏斗）
    const n = Math.max(rows.length, 1);
    const sumOf = (k) => rows.reduce((s, r) => s + (r[k] || 0), 0);
    const totReads = sumOf("reads"), totLikes = sumOf("likes"), totCollects = sumOf("collects"),
          totComments = sumOf("comments"), totFavors = sumOf("favors");
    const stages = [];
    const hasImp = funnelSummary && funnelSummary.covered > 0 && funnelSummary.sum_impressions > 0;
    if (hasImp) {
      const avgImp = Math.round(funnelSummary.sum_impressions / funnelSummary.covered);
      stages.push({ name: "篇均曝光", raw: avgImp, logv: Math.log10(avgImp + 1), color: "#38bdf8",
                    rate: "覆盖 " + funnelSummary.covered + " 篇" });
    }
    const avgReads = Math.round(totReads / n);
    const avgLikes = Number((totLikes / n).toFixed(1));
    const avgCollects = Number((totCollects / n).toFixed(1));
    const avgComments = Number((totComments / n).toFixed(1));
    const avgFavors = Number((totFavors / n).toFixed(2));
    stages.push(
      { name: "篇均阅读", raw: avgReads, logv: Math.log10(avgReads + 1), color: "#818cf8",
        rate: hasImp && funnelSummary.avg_ctr != null ? ("CTR " + Number(funnelSummary.avg_ctr).toFixed(1) + "%") : "基准" },
      { name: "篇均赞同", raw: avgLikes, logv: Math.log10(avgLikes + 1), color: "#fbbf24",
        rate: totReads ? ("赞阅 " + (totLikes * 100 / totReads).toFixed(2) + "%") : "" },
      { name: "篇均收藏", raw: avgCollects, logv: Math.log10(avgCollects + 1), color: "#2dd4bf",
        rate: totReads ? ("藏阅 " + (totCollects * 100 / totReads).toFixed(2) + "%") : "" },
      { name: "篇均评论", raw: avgComments, logv: Math.log10(avgComments + 1), color: "#a78bfa",
        rate: totReads ? ("评阅 " + (totComments * 100 / totReads).toFixed(2) + "%") : "" },
      { name: "篇均喜欢", raw: avgFavors, logv: Math.log10(avgFavors + 1), color: "#fb923c", rate: "" },
    );
    ecInit("chartFunnel").setOption({
      ...ecBase(),
      grid: { left: 66, right: 86, top: 8, bottom: 10 },
      tooltip: {
        ...ecBase().tooltip,
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: (ps) => {
          const item = ps && ps[0];
          if (!item) return "";
          const st = stages[item.dataIndex];
          return "<b>" + esc(st.name) + "</b>：" + fmtExact(st.raw) + (st.rate ? "<br><span style='color:#93a3c0'>" + esc(st.rate) + "</span>" : "");
        },
      },
      xAxis: { type: "value", show: false, max: Math.max(...stages.map((s) => s.logv), 1) * 1.05 },
      yAxis: {
        type: "category", inverse: true, data: stages.map((s) => s.name),
        axisLine: { show: false }, axisTick: { show: false },
        axisLabel: { color: EC_TXT, fontSize: 11 },
      },
      series: [{
        type: "bar", barMaxWidth: 16,
        data: stages.map((s) => ({
          value: s.logv,
          itemStyle: { color: s.color, borderRadius: [0, 6, 6, 0] },
        })),
        label: {
          show: true, position: "right", color: EC_MUTED, fontSize: 10.5,
          formatter: (p) => {
            const st = stages[p.dataIndex];
            return fmtCompact(st.raw) + (st.rate ? " · " + st.rate : "");
          },
        },
      }],
    }, true);

    // 3) 赞同分布（分桶）
    const buckets = ["0", "1-10", "11-50", "51-100", "101-500", "500+"];
    const counts = buckets.map((b) => rows.filter((r) => _bucket(r.likes) === b).length);
    const peak = Math.max(...counts);
    ecInit("chartDist").setOption({
      ...ecBase(),
      grid: { left: 40, right: 16, top: 24, bottom: 28 },
      tooltip: {
        ...ecBase().tooltip,
        trigger: "axis",
        formatter: (ps) => {
          const item = ps && ps[0];
          if (!item) return "";
          const pct = (item.value * 100 / n).toFixed(1);
          return "赞同 <b>" + esc(item.name) + "</b>：" + item.value + " 篇（占 " + pct + "%）";
        },
      },
      xAxis: {
        type: "category", data: buckets,
        axisLine: { lineStyle: { color: EC_BORDER } }, axisTick: { show: false },
        axisLabel: { color: EC_MUTED, fontSize: 11 },
      },
      yAxis: {
        type: "value", axisLabel: { color: EC_MUTED, fontSize: 10.5 },
        splitLine: { lineStyle: { color: EC_SPLIT, type: "dashed" } },
      },
      series: [{
        type: "bar", name: "篇数", barMaxWidth: 38,
        label: {
          show: true, position: "top", color: EC_MUTED, fontSize: 10.5,
          formatter: (p) => p.value > 0 ? p.value : "",
        },
        data: counts.map((v) => ({
          value: v,
          itemStyle: {
            borderRadius: [5, 5, 0, 0],
            color: v === peak && peak > 0
              ? { type: "linear", x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: "#a78bfa" }, { offset: 1, color: "#6366f1" }] }
              : { type: "linear", x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: "#52628d" }, { offset: 1, color: "#323d5b" }] },
          },
        })),
      }],
    }, true);

    // 4) 题材分布（点击联动筛选）
    const gmap = {};
    rows.forEach((r) => {
      const g = r.genre || "其他";
      if (!gmap[g]) gmap[g] = { n: 0, likes: 0, reads: 0 };
      gmap[g].n += 1;
      gmap[g].likes += r.likes || 0;
      gmap[g].reads += r.reads || 0;
    });
    const gKeys = Object.keys(gmap).sort((a, b) => gmap[b].n - gmap[a].n);
    const chGenre = ecInit("chartGenre");
    chGenre.setOption({
      ...ecBase(),
      tooltip: {
        ...ecBase().tooltip,
        formatter: (p) => {
          const info = gmap[p.name] || { n: 0, likes: 0, reads: 0 };
          const avgL = info.n ? (info.likes / info.n).toFixed(1) : "0";
          const lr = info.reads ? (info.likes * 100 / info.reads).toFixed(2) + "%" : "—";
          return "<b>" + esc(p.name) + "</b>：" + info.n + " 篇（" + p.percent + "%）"
            + '<div style="font-size:11px;color:#93a3c0;margin-top:3px">篇均赞 ' + avgL + " · 赞同率 " + lr + "</div>"
            + '<div style="font-size:10.5px;color:#7dd3fc;margin-top:2px">点击扇区筛选该题材</div>';
        },
      },
      legend: {
        orient: "vertical", right: 6, top: "middle", itemWidth: 9, itemHeight: 9,
        itemGap: 7, textStyle: { color: EC_MUTED, fontSize: 11 },
        formatter: (name) => name + "  " + (gmap[name] ? gmap[name].n : 0),
      },
      series: [{
        type: "pie", radius: ["48%", "74%"], center: ["32%", "50%"],
        avoidLabelOverlap: true,
        itemStyle: { borderColor: "#141a24", borderWidth: 2, borderRadius: 4 },
        label: {
          show: true, position: "center",
          formatter: () => "{big|" + n + "}\n{sm|总篇数}",
          rich: {
            big: { fontSize: 20, fontWeight: 700, color: "#edf2fb", lineHeight: 24 },
            sm: { fontSize: 10.5, color: EC_MUTED, lineHeight: 16 },
          },
        },
        labelLine: { show: false },
        data: gKeys.map((k) => ({ name: k, value: gmap[k].n })),
      }],
    }, true);
    chGenre.off("click");
    chGenre.on("click", (params) => {
      if (!params || !params.name) return;
      dashState.genre = (dashState.genre === params.name) ? "" : params.name;
      if ($("dashGenre")) $("dashGenre").value = dashState.genre;
      loadDashboard(false, false);
    });

    // 5) Top 榜单（支持切换维度）
    renderTopChart(rows);

    // 6) 阅读 · 赞同 质量象限散点
    const sample = rows.slice(0, 600);
    const medReads = _median(sample.map((r) => r.reads || 0));
    const medLikes = _median(sample.map((r) => r.likes || 0));
    const chScatter = ecInit("chartScatter");
    chScatter.setOption({
      ...ecBase(),
      grid: { left: 52, right: 42, top: 30, bottom: 34 },
      tooltip: {
        ...ecBase().tooltip,
        formatter: (p) => {
          const row = p.data && p.data.row;
          if (!row) return "";
          const lr = row.reads ? (row.likes * 100 / row.reads).toFixed(2) + "%" : "0%";
          return '<div style="font-weight:600;max-width:260px;white-space:normal;margin-bottom:3px">' + esc(row.title) + "</div>"
            + '<div style="font-size:11px;color:#93a3c0">' + esc(row.publish_date || "") + " · " + esc(row.genre || "其他") + "</div>"
            + '<div style="margin-top:4px">阅读 <b>' + fmtExact(row.reads) + "</b> · 赞同 <b>" + fmtExact(row.likes) + "</b> · 赞同率 <b>" + lr + "</b></div>"
            + '<div style="font-size:10.5px;color:#7dd3fc;margin-top:2px">点击圆点打开知乎原文 ↗</div>';
        },
      },
      xAxis: {
        type: "value", name: "阅读", nameGap: 8, nameTextStyle: { color: EC_MUTED, fontSize: 10.5 },
        axisLabel: { color: EC_MUTED, fontSize: 10.5, formatter: (v) => fmtCompact(v) },
        splitLine: { lineStyle: { color: EC_SPLIT, type: "dashed" } },
      },
      yAxis: {
        type: "value", name: "赞同", nameGap: 10, nameTextStyle: { color: EC_MUTED, fontSize: 10.5 },
        axisLabel: { color: EC_MUTED, fontSize: 10.5, formatter: (v) => fmtCompact(v) },
        splitLine: { lineStyle: { color: EC_SPLIT, type: "dashed" } },
      },
      series: [{
        type: "scatter",
        symbolSize: (val, params) => {
          const r = params && params.data && params.data.row;
          const lr = (r && r.reads > 0) ? (r.likes * 100 / r.reads) : 0;
          return lr >= 2.0 ? 9 : (lr >= 1.0 ? 7 : 5.5);
        },
        data: sample.map((r) => {
          const lr = r.reads > 0 ? (r.likes * 100 / r.reads) : 0;
          return {
            value: [r.reads || 0, r.likes || 0],
            row: r,
            itemStyle: {
              color: lr >= 2.0 ? "rgba(52, 211, 153, 0.78)"
                : (lr >= 1.0 ? "rgba(56, 189, 248, 0.72)" : "rgba(129, 140, 248, 0.55)"),
            },
          };
        }),
        markLine: {
          silent: true,
          symbol: "none",
          lineStyle: { color: "rgba(148, 163, 184, 0.30)", type: "dashed", width: 1 },
          label: { show: false },
          data: [{ xAxis: medReads }, { yAxis: medLikes }],
        },
      }],
    }, true);
    chScatter.off("click");
    chScatter.on("click", (params) => {
      const row = params.data && params.data.row;
      const href = row ? safeUrl(row.url) : "#";
      if (href !== "#") window.open(href, "_blank", "noopener");
    });

    resizeAllCharts();
  }

  /* ============================================================
     四、内容分析 / 明细视图（表格 + 知乎风卡片双布局）
     ============================================================ */

  function metricCell(v, maxv, highlight, recentDelta) {
    const pct = maxv > 0 ? Math.min(100, Math.round((v / maxv) * 100)) : 0;
    const cls = highlight ? "cell-metric likes" : "cell-metric";
    const sub = (recentDelta != null && recentDelta > 0)
      ? '<span class="delta-sub" title="近 7 日新增">+' + fmtNum(recentDelta) + "</span>"
      : "";
    return '<td class="t-num"><span class="' + cls + '"><span class="v">' + fmtNum(v || 0)
      + '</span><span class="b"><i style="width:' + pct + '%"></i></span></span>' + sub + "</td>";
  }

  function _sortHeader(colKey, label, alignRight, title) {
    const active = dashState.sort === colKey;
    const arrow = active ? (dashState.direction === "asc" ? "↑" : "↓") : "";
    return '<th class="' + (alignRight ? "t-num " : "") + 'sortable' + (active ? " active" : "")
      + '" data-sort="' + colKey + '"' + (title ? ' title="' + esc(title) + '"' : "") + ">"
      + esc(label) + (arrow ? '<span class="sort-arrow">' + arrow + "</span>" : "") + "</th>";
  }

  function renderDashDetail(rows) {
    const total = rows.length;
    const pageSize = dashState.pageSize;
    const pages = Math.max(1, Math.ceil(total / pageSize));
    if (dashState.page > pages) dashState.page = pages;
    lastRenderedPage = dashState.page;
    const start = (dashState.page - 1) * pageSize;
    const end = Math.min(start + pageSize, total);
    const pageRows = rows.slice(start, end);

    const infoEl = $("dashTableInfo");
    if (infoEl) {
      infoEl.innerHTML = total
        ? "第 <b>" + (start + 1) + "-" + end + "</b> 条 / 共 <b>" + total + "</b> 条"
        : "无匹配内容";
    }
    if ($("dashPageNo")) $("dashPageNo").textContent = dashState.page + "/" + pages;
    if ($("dashPrev")) $("dashPrev").disabled = dashState.page <= 1;
    if ($("dashNext")) $("dashNext").disabled = dashState.page >= pages;

    const detailSort = $("dashDetailSort");
    if (detailSort && detailSort.value !== dashState.sort) detailSort.value = dashState.sort;

    document.querySelectorAll("#dashLayoutSwitch .layout-btn").forEach((b) => {
      b.classList.toggle("sel", b.dataset.layout === detailLayout);
    });

    const wrap = $("dashTable");
    if (!wrap) return;

    if (!pageRows.length) {
      wrap.innerHTML = '<div class="dash-empty"><span class="em">🔍</span>无匹配内容，试试放宽筛选条件</div>';
      return;
    }

    const medals = {};
    [...rows].sort((a, b) => (b.likes || 0) - (a.likes || 0)).slice(0, 3).forEach((r, i) => {
      medals[r.aid] = ["🥇", "🥈", "🥉"][i];
    });

    if (detailLayout === "cards") {
      renderDashCards(wrap, pageRows, medals);
      return;
    }

    const maxBy = (k) => Math.max(1, ...rows.map((r) => r[k] || 0));
    const maxLikes = maxBy("likes"), maxReads = maxBy("reads");
    const maxComments = maxBy("comments"), maxCollects = maxBy("collects"), maxFavors = maxBy("favors");
    const hasFunnel = rows.some((r) => r.impressions != null);

    let html = '<table class="dash-table"><thead><tr>'
      + "<th>标题</th>"
      + _sortHeader("newest", "发布时间", false)
      + _sortHeader("reads", "阅读", true, "绿色小字为近 7 日新增")
      + _sortHeader("likes", "赞同", true, "绿色小字为近 7 日新增")
      + _sortHeader("like_rate", "赞同率", true, "赞同 ÷ 阅读")
      + (hasFunnel ? _sortHeader("impressions", "曝光 / CTR", true, "创作中心实时内容漏斗") : "")
      + _sortHeader("comments", "评论", true)
      + _sortHeader("collects", "收藏", true)
      + _sortHeader("favors", "喜欢", true)
      + _sortHeader("likes_per_day", "日均赞", true, "发布后日均赞同")
      + "</tr></thead><tbody>";

    for (const r of pageRows) {
      const lr = r.like_rate != null ? Number(r.like_rate) : (r.reads ? Number((r.likes * 100 / r.reads).toFixed(2)) : 0);
      const lrCls = lr >= 2.0 ? "good" : (lr >= 1.0 ? "mid" : "");
      let funnelTd = "";
      if (hasFunnel) {
        if (r.impressions != null) {
          const ctrTxt = r.ctr != null ? ("CTR " + (Number(r.ctr) * 100).toFixed(1) + "%") : "";
          funnelTd = '<td class="t-num"><div class="funnel-cell">' + fmtNum(r.impressions)
            + (ctrTxt ? '<span class="ctr-sub">' + esc(ctrTxt) + "</span>" : "") + "</div></td>";
        } else {
          funnelTd = '<td class="t-num"><span class="muted-dash">—</span></td>';
        }
      }
      html += "<tr>"
        + '<td class="t-title"><div class="t-title-line">'
        + (medals[r.aid] ? '<span class="t-medal">' + medals[r.aid] + "</span>" : "")
        + '<span class="title-text"><a href="' + esc(safeUrl(r.url)) + '" target="_blank" rel="noopener" title="' + esc(r.title) + '">' + esc(r.title || "(无标题)") + "</a></span>"
        + (r.genre ? '<span class="genre-chip">' + esc(r.genre) + "</span>" : "")
        + "</div></td>"
        + '<td class="t-date">' + esc(r.publish_date || "-") + "</td>"
        + metricCell(r.reads, maxReads, false, r.recent_reads_7d)
        + metricCell(r.likes, maxLikes, true, r.recent_likes_7d)
        + '<td class="t-num"><span class="rate-pill ' + lrCls + '">' + lr.toFixed(2) + "%</span></td>"
        + funnelTd
        + '<td class="t-num">' + fmtNum(r.comments || 0) + "</td>"
        + '<td class="t-num">' + fmtNum(r.collects || 0) + "</td>"
        + '<td class="t-num">' + fmtNum(r.favors || 0) + "</td>"
        + '<td class="t-num"><span class="v">'
        + (r.likes_per_day == null ? "0.00" : Number(r.likes_per_day).toFixed(2))
        + '</span><span class="rate-hint" title="日均互动 ' + (r.engagement_per_day || 0) + '">/天</span></td>'
        + "</tr>";
    }
    html += "</tbody></table>";
    wrap.innerHTML = html;

    wrap.querySelectorAll("thead th.sortable").forEach((th) => {
      th.addEventListener("click", () => {
        const key = th.dataset.sort;
        if (!key) return;
        if (dashState.sort === key) {
          dashState.direction = dashState.direction === "desc" ? "asc" : "desc";
        } else {
          dashState.sort = key;
          dashState.direction = (SORT_META[key] || {}).dir || "desc";
        }
        if ($("dashSort")) $("dashSort").value = dashState.sort;
        if ($("dashDetailSort")) $("dashDetailSort").value = dashState.sort;
        loadDashboard(false, false);
      });
    });
  }

  function renderDashCards(wrap, pageRows, medals) {
    let html = '<div class="dash-cards-list">';
    for (const r of pageRows) {
      const lr = r.like_rate != null ? Number(r.like_rate) : (r.reads ? Number((r.likes * 100 / r.reads).toFixed(2)) : 0);
      const pubTime = r.publish || r.publish_date || "-";
      const hotParts = [];
      if (r.recent_reads_7d != null && r.recent_reads_7d > 0) hotParts.push("+" + fmtNum(r.recent_reads_7d) + " 阅");
      if (r.recent_likes_7d != null && r.recent_likes_7d > 0) hotParts.push("+" + fmtNum(r.recent_likes_7d) + " 赞");
      const hotBadge = hotParts.length
        ? '<span class="dc-wc-hot">🔥 近7日 ' + esc(hotParts.join(" / ")) + "</span>"
        : "";
      const excerpt = r.excerpt ? '<div class="dc-wc-excerpt">' + esc(r.excerpt) + "</div>" : "";
      const funnelBlock = (r.impressions != null)
        ? '<div class="dc-wc-m funnel"><span class="k">曝光 / CTR</span><span class="v">' + fmtNum(r.impressions)
          + (r.ctr != null ? ' <small style="font-size:10.5px;font-weight:500">(' + (Number(r.ctr) * 100).toFixed(1) + "%)</small>" : "")
          + "</span></div>"
        : "";
      html += '<article class="dc-work-card">'
        + '<div class="dc-wc-head">'
        + (medals[r.aid] ? "<span>" + medals[r.aid] + "</span>" : "")
        + "<span>" + esc(pubTime) + "</span>"
        + (r.genre ? '<span class="genre-chip">' + esc(r.genre) + "</span>" : "")
        + hotBadge
        + "</div>"
        + '<a class="dc-wc-title" href="' + esc(safeUrl(r.url)) + '" target="_blank" rel="noopener">'
        + esc(r.title || "(无标题)") + "</a>"
        + excerpt
        + '<div class="dc-wc-metrics">'
        + '<div class="dc-wc-m"><span class="k">阅读</span><span class="v">' + fmtNum(r.reads || 0) + "</span></div>"
        + '<div class="dc-wc-m likes"><span class="k">赞同</span><span class="v">' + fmtNum(r.likes || 0) + "</span></div>"
        + '<div class="dc-wc-m rate"><span class="k">赞同率</span><span class="v">' + lr.toFixed(2) + "%</span></div>"
        + '<div class="dc-wc-m"><span class="k">收藏</span><span class="v">' + fmtNum(r.collects || 0) + "</span></div>"
        + '<div class="dc-wc-m"><span class="k">评论</span><span class="v">' + fmtNum(r.comments || 0) + "</span></div>"
        + '<div class="dc-wc-m"><span class="k">喜欢</span><span class="v">' + fmtNum(r.favors || 0) + "</span></div>"
        + funnelBlock
        + '<div class="dc-wc-m"><span class="k">日均赞</span><span class="v">'
        + (r.likes_per_day == null ? "0.00" : Number(r.likes_per_day).toFixed(2)) + "</span></div>"
        + "</div></article>";
    }
    html += "</div>";
    wrap.innerHTML = html;
  }

  /* ============================================================
     五、视图切换、刷新与待清理操作
     ============================================================ */

  function applyDashView(view) {
    dashView = view === "detail" ? "detail" : "stats";
    _writeLS("aqDashView", dashView);
    document.querySelectorAll("#dashViewSwitch .view-btn").forEach((b) => {
      const sel = b.dataset.view === dashView;
      b.classList.toggle("sel", sel);
      b.setAttribute("aria-selected", sel ? "true" : "false");
    });
    const stats = $("dashViewStats");
    const detail = $("dashViewDetail");
    if (stats) stats.hidden = dashView !== "stats";
    if (detail) detail.hidden = dashView !== "detail";
    // 在概览与内容分析之间无缝复用顶部共享筛选条
    const dock = $("dashFilterDock");
    if (dock) {
      if (dashView === "detail") {
        const slot = $("dashDetailFilterSlot");
        if (slot && dock.parentNode !== slot) slot.appendChild(dock);
      } else {
        const summary = $("dashSummary");
        if (summary && summary.parentNode && dock.parentNode !== summary.parentNode) {
          summary.parentNode.insertBefore(dock, summary);
        }
      }
    }
    if (window.AutoQuillShell && typeof currentLeftMode !== "undefined" && currentLeftMode === "dashboard") {
      window.AutoQuillShell.syncNavUI("dashboard");
    }
    if (dashView === "stats") {
      if (chartsDirty && dashData && Array.isArray(dashData.rows)) {
        chartsDirty = false;
        renderCharts(dashData.rows, dashData.funnel_summary || {});
      } else {
        resizeAllCharts();
      }
    }
  }

  async function syncOfficialAnalytics() {
    if (officialSyncBusy) return;
    const btn = $("btnDashSyncOfficial");
    officialSyncBusy = true;
    const orig = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; btn.textContent = "⚡ 同步中…"; }
    showDashStatus('<span class="spin"></span>正在同步知乎官方 180 天日度数据、今日盘中与读者画像…', "refreshing");
    try {
      const r = await fetch("/api/dashboard/sync-official", { method: "POST" });
      const d = await r.json().catch(() => ({}));
      if (d.ok) {
        const msg = "官方数据已同步 · 共覆盖 " + (d.official_days || 0) + " 天"
          + (d.today && d.today.pv != null ? (" · 今日阅读 " + fmtCompact(d.today.pv)) : "");
        showDashStatus(esc(msg), "ok", 7000);
        if (window.AutoQuillShell) window.AutoQuillShell.showToast("✓ " + msg, "ok");
        await loadHistory(histState.window, true);
      } else if (d.need_login) {
        const errText = "知乎登录已失效：请打开左下角「系统设置 → 知乎与浏览器」重新登录知乎后再同步";
        showDashStatus(esc(errText), "err", 14000);
        if (window.AutoQuillShell) window.AutoQuillShell.showToast(errText, "err", 6000);
      } else {
        const msg = d.message || "官方数据同步未完成";
        showDashStatus(esc(msg), d.status === "busy" ? "" : "err", 7000);
        if (window.AutoQuillShell) window.AutoQuillShell.showToast(msg, "err", 4500);
      }
    } catch (e) {
      showDashStatus("官方数据同步请求失败：" + esc(e.message), "err", 7000);
    } finally {
      officialSyncBusy = false;
      if (btn) { btn.disabled = false; btn.textContent = orig || "⚡ 同步官方概览"; }
    }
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
        showDashStatus(esc(d.message || "刷新未启动"), "err", 6000);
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
            loadDashboard(true, true, true);
          } else if (["error", "stopped", "busy"].includes(s.status)) {
            clearInterval(dashPollTimer); dashPollTimer = null;
            const errText = s.need_login
              ? "知乎登录已失效：请点右上角「设置」重新登录知乎，再回来刷新"
              : ("刷新失败：" + (s.error || ""));
            setRefreshBar(null, errText);
            showDashStatus(esc(errText), "err", s.need_login ? 15000 : 8000);
            loadDashboard(true, false, true);
          }
        } catch (_) { /* ignore */ }
      }, 3000);
    } finally {
      btns.forEach((b) => (b.disabled = false));
    }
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
    if (from === "today-7")  { const d = new Date(now); d.setDate(d.getDate() - 7);  return { start: isoDate(d), end: isoDate(now) }; }
    if (from === "today-30") { const d = new Date(now); d.setDate(d.getDate() - 30); return { start: isoDate(d), end: isoDate(now) }; }
    if (from === "today-90") { const d = new Date(now); d.setDate(d.getDate() - 90); return { start: isoDate(d), end: isoDate(now) }; }
    return { start: "", end: "" };
  }

  function syncQuickSel() {
    document.querySelectorAll("#pane-dashboard .df-quick .chip-btn").forEach((b) => {
      const r = rangeFor(b.dataset.from);
      const active = b.dataset.from === "all"
        ? (!dashState.start && !dashState.end)
        : (r.start === dashState.start && r.end === dashState.end);
      b.classList.toggle("sel", active);
    });
  }

  function applyQuick(from) {
    const r = rangeFor(from);
    dashState.start = r.start; dashState.end = r.end;
    if ($("dashStart")) $("dashStart").value = r.start;
    if ($("dashEnd")) $("dashEnd").value = r.end;
    syncQuickSel();
    loadDashboard(false, false);
  }

  function resetDashboard() {
    dashState.q = ""; dashState.start = ""; dashState.end = ""; dashState.genre = "";
    dashState.minLikes = 0; dashState.minReads = 0; dashState.minComments = 0;
    dashState.sort = "newest"; dashState.direction = "desc";
    if ($("dashQ")) $("dashQ").value = "";
    if ($("dashStart")) $("dashStart").value = "";
    if ($("dashEnd")) $("dashEnd").value = "";
    if ($("dashGenre")) $("dashGenre").value = "";
    if ($("dashMinLikes")) $("dashMinLikes").value = "0";
    if ($("dashMinReads")) $("dashMinReads").value = "0";
    if ($("dashMinComments")) $("dashMinComments").value = "0";
    if ($("dashSort")) $("dashSort").value = "newest";
    if ($("dashDetailSort")) $("dashDetailSort").value = "newest";
    syncQuickSel();
    if (dashDebounce) clearTimeout(dashDebounce);
    loadDashboard(false, false);
  }

  /* ---------- 待清理弹窗 ---------- */
  function openClearModal() {
    if ($("clBefore") && !$("clBefore").value) {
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
    return Array.from(document.querySelectorAll(".cl-check")).filter((c) => c.checked).map((c) => c.value);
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
      const r = await fetch("/api/dashboard/prune", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ aids }),
      });
      const d = await r.json();
      $("clStatus").textContent = "已移除 " + d.removed + " 条";
      $("dashClearMask").classList.remove("show");
      loadDashboard(false, false, true);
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
    const r = await fetch("/api/dashboard/delete-zhihu", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ aids }),
    });
    const d = await r.json();
    if (!d.ok) { $("clStatus").textContent = d.message || "未启动"; return; }
    $("clStatus").textContent = "删除中…"; _clArmDel = false;
    $("clDeleteZhihuBtn").textContent = "从知乎删除（不可逆）";
    const poll = setInterval(async () => {
      try {
        const sr = await fetch("/api/dashboard/delete-zhihu/status");
        const s = await sr.json();
        $("clStatus").textContent = s.status === "running"
          ? "删除中：" + s.progress
          : (s.status === "done"
            ? ("已删除 " + s.deleted + "/" + s.count + " 条"
               + (s.removed ? "，本地看板同步移除 " + s.removed + " 条" : ""))
            : (s.need_login ? "知乎登录已失效：请到「设置」重新登录知乎" : "删除失败：" + s.error));
        if (s.status === "done" || s.status === "error") { clearInterval(poll); loadDashboard(false, true, true); }
      } catch (_) { /* ignore */ }
    }, 3000);
  }

  /* ============================================================
     六、初始化与事件绑定
     ============================================================ */

  let _inited = false;
  function init() {
    if (_inited) return;
    _inited = true;

    // 1) 本地长期数据中心切换
    document.querySelectorAll("#dcWindowSwitch .dc-seg-btn").forEach((b) => {
      b.addEventListener("click", () => loadHistory(b.dataset.win, true));
    });
    document.querySelectorAll("#dcModeSwitch .dc-seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        histState.mode = b.dataset.mode;
        _writeLS("aqDcMode", histState.mode);
        syncDcControls();
        renderDataCenter(histData);
      });
    });
    const maBtn = $("dcToggleMA");
    if (maBtn) maBtn.addEventListener("click", () => {
      histState.showMA = !histState.showMA;
      _writeLS("aqDcShowMA", histState.showMA ? "1" : "0");
      syncDcControls();
      renderHistoryTrendChart(histData);
    });
    const rateBtn = $("dcToggleRateOverlay");
    if (rateBtn) rateBtn.addEventListener("click", () => {
      histState.overlayRate = !histState.overlayRate;
      _writeLS("aqDcOverlayRate", histState.overlayRate ? "1" : "0");
      syncDcControls();
      renderHistoryTrendChart(histData);
    });
    const finishBtn = $("dcToggleFinishOverlay");
    if (finishBtn) finishBtn.addEventListener("click", () => {
      histState.overlayFinish = !histState.overlayFinish;
      _writeLS("aqDcOverlayFinish", histState.overlayFinish ? "1" : "0");
      syncDcControls();
      renderHistoryTrendChart(histData);
    });
    const syncBtn = $("btnDashSyncOfficial");
    if (syncBtn) syncBtn.addEventListener("click", syncOfficialAnalytics);
    const advBtn = $("btnDashAdvToggle");
    if (advBtn) advBtn.addEventListener("click", () => {
      const panel = $("dashAdvPanel");
      if (!panel) return;
      panel.hidden = !panel.hidden;
      advBtn.classList.toggle("cyan", !panel.hidden);
    });

    // 2) Top 榜切换
    document.querySelectorAll("#topModeTabs .stat-mini-btn").forEach((b) => {
      b.classList.toggle("sel", b.dataset.top === topMode);
      b.addEventListener("click", () => {
        topMode = b.dataset.top;
        _writeLS("aqDashTopMode", topMode);
        document.querySelectorAll("#topModeTabs .stat-mini-btn").forEach((x) => {
          x.classList.toggle("sel", x.dataset.top === topMode);
        });
        renderTopChart(dashData.rows || []);
      });
    });

    // 3) 刷新 & 待清理
    ["btnDashRefresh", "btnDashRefresh2"].forEach((id) => {
      const el = $(id); if (el) el.addEventListener("click", refreshDashboard);
    });
    ["btnDashClean", "btnDashClean2"].forEach((id) => {
      const el = $(id); if (el) el.addEventListener("click", openClearModal);
    });

    // 4) 筛选与排序
    if ($("btnDashApply")) $("btnDashApply").addEventListener("click", () => {
      if (dashDebounce) clearTimeout(dashDebounce);
      loadDashboard(false, false, true);
    });
    if ($("btnDashReset")) $("btnDashReset").addEventListener("click", resetDashboard);

    ["dashQ", "dashStart", "dashEnd", "dashGenre", "dashMinLikes", "dashMinReads", "dashMinComments", "dashSort"].forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener("change", () => {
        if (id === "dashQ") dashState.q = el.value;
        else if (id === "dashStart") dashState.start = el.value;
        else if (id === "dashEnd") dashState.end = el.value;
        else if (id === "dashGenre") dashState.genre = el.value;
        else if (id === "dashMinLikes") dashState.minLikes = parseInt(el.value || "0", 10) || 0;
        else if (id === "dashMinReads") dashState.minReads = parseInt(el.value || "0", 10) || 0;
        else if (id === "dashMinComments") dashState.minComments = parseInt(el.value || "0", 10) || 0;
        else if (id === "dashSort") {
          dashState.sort = el.value;
          dashState.direction = (SORT_META[el.value] || {}).dir || "desc";
          if ($("dashDetailSort")) $("dashDetailSort").value = dashState.sort;
        }
        syncQuickSel();
        if (dashDebounce) clearTimeout(dashDebounce);
        dashDebounce = setTimeout(() => loadDashboard(false, false), 350);
      });
    });

    if ($("dashDetailSort")) {
      $("dashDetailSort").addEventListener("change", (e) => {
        dashState.sort = e.target.value;
        dashState.direction = (SORT_META[dashState.sort] || {}).dir || "desc";
        if ($("dashSort")) $("dashSort").value = dashState.sort;
        loadDashboard(false, false);
      });
    }

    if ($("dashQ")) {
      $("dashQ").addEventListener("input", () => {
        dashState.q = $("dashQ").value;
        if (dashDebounce) clearTimeout(dashDebounce);
        dashDebounce = setTimeout(() => loadDashboard(false, false), 550);
      });
      $("dashQ").addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          if (dashDebounce) clearTimeout(dashDebounce);
          loadDashboard(false, false);
        }
      });
    }

    document.querySelectorAll("#pane-dashboard .df-quick .chip-btn").forEach((b) => {
      b.addEventListener("click", () => applyQuick(b.dataset.from));
    });

    // 5) 统计 / 明细 视图切换 & 表格 / 卡片 切换
    document.querySelectorAll("#dashViewSwitch .view-btn").forEach((b) => {
      b.addEventListener("click", () => applyDashView(b.dataset.view));
    });
    document.querySelectorAll("#dashLayoutSwitch .layout-btn").forEach((b) => {
      b.addEventListener("click", () => {
        detailLayout = b.dataset.layout === "cards" ? "cards" : "table";
        _writeLS("aqDashLayout", detailLayout);
        renderDashDetail(dashData.rows || []);
      });
    });
    applyDashView(dashView);

    // 6) 分页
    if ($("dashPrev")) $("dashPrev").addEventListener("click", () => {
      if (dashState.page > 1) { dashState.page--; renderDashDetail(dashData.rows || []); }
    });
    if ($("dashNext")) $("dashNext").addEventListener("click", () => {
      const pages = Math.max(1, Math.ceil((dashData.rows || []).length / dashState.pageSize));
      if (dashState.page < pages) { dashState.page++; renderDashDetail(dashData.rows || []); }
    });
    if ($("dashPageSize")) $("dashPageSize").addEventListener("change", (e) => {
      dashState.pageSize = parseInt(e.target.value, 10) || 50;
      dashState.page = 1;
      renderDashDetail(dashData.rows || []);
    });

    window.addEventListener("resize", resizeAllCharts);

    // 7) 待清理弹窗
    if ($("dashClearClose")) $("dashClearClose").addEventListener("click", () => $("dashClearMask").classList.remove("show"));
    if ($("dashClearMask")) $("dashClearMask").addEventListener("click", (e) => {
      if (e.target === $("dashClearMask")) $("dashClearMask").classList.remove("show");
    });
    if ($("clFilterBtn")) $("clFilterBtn").addEventListener("click", runClFilter);
    if ($("clResetBtn")) $("clResetBtn").addEventListener("click", clReset);
    if ($("clAllBtn")) $("clAllBtn").addEventListener("click", () => setAll(true));
    if ($("clNoneBtn")) $("clNoneBtn").addEventListener("click", () => setAll(false));
    if ($("clPruneBtn")) $("clPruneBtn").addEventListener("click", clPrune);
    if ($("clDeleteZhihuBtn")) $("clDeleteZhihuBtn").addEventListener("click", clDeleteZhihu);
  }

  window.AutoQuillDashboard = {
    init,
    load: (keepPage, force) => loadDashboard(keepPage, true, !!force),
    loadHistory,
    syncOfficial: syncOfficialAnalytics,
    applyView: applyDashView,
    getView: () => dashView,
    refresh: refreshDashboard,
    reset: resetDashboard,
    openClearModal,
    resize: resizeAllCharts,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
