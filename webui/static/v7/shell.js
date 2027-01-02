/* ============================================================
   v7/shell.js —— AutoQuill V7.0.0 全局驾驶舱路由与交互壳层
   管理：
     · 3 大主导航（自动化 / 数据中心 / 创作工坊）+ 顶部二级子页签
     · 与历史 leftModeSel / applyLeftMode 的双向兼容同步
     · 左侧可折叠导航轨 + 底部全局实时日志抽屉 + 自动化排班配置抽屉
     · 分类式现代设置弹窗 + 全局顶栏自动化状态胶囊 + Toast
   ============================================================ */

(function () {
  "use strict";

  // 7 个逻辑模式 → 3 个 V7 主导航 + 子页签映射
  const MODE_TO_NAV = {
    automation: { nav: "automation", sub: null },
    dashboard:  { nav: "datacenter", sub: "stats" },
    evolution:  { nav: "datacenter", sub: "evolution" },
    relay:      { nav: "studio",     sub: "relay" },
    drafts:     { nav: "studio",     sub: "drafts" },
    workspace:  { nav: "studio",     sub: "workspace" },
    distill:    { nav: "studio",     sub: "distill" },
    yanxuan:    { nav: "studio",     sub: "yanxuan" },
  };

  const NAV_META = {
    automation: {
      icon: "⏱",
      title: "自动化驾驶舱",
      subtabs: [],
    },
    datacenter: {
      icon: "📊",
      title: "数据中心",
      subtabs: [
        { id: "stats",     label: "账号概览" },
        { id: "detail",    label: "内容分析" },
        { id: "evolution", label: "版本演进" },
      ],
    },
    studio: {
      icon: "✍",
      title: "创作工坊",
      subtabs: [
        { id: "relay",     label: "人工接力" },
        { id: "drafts",    label: "草稿箱" },
        { id: "workspace", label: "手动运行" },
        { id: "distill",   label: "文风蒸馏" },
        { id: "yanxuan",   label: "盐选蓄水" },
      ],
    },
  };

  let activeNav = "automation";
  let lastDcSub = _readLS("aqV7DcSub", "stats");
  let lastStudioSub = _readLS("aqV7StudioSub", "relay");
  let logDrawerOpen = false;
  let logDrawerTall = false;

  function showToast(text, cls, ms) {
    const host = $("v7ToastHost");
    if (!host) return;
    const item = document.createElement("div");
    item.className = "v7-toast" + (cls ? " " + cls : "");
    item.textContent = text;
    host.appendChild(item);
    setTimeout(() => {
      item.style.opacity = "0";
      item.style.transition = "opacity 0.22s ease";
      setTimeout(() => item.remove(), 240);
    }, ms || 3200);
  }

  /* ---------- Sidebar Collapse ---------- */
  let _sidebarResizeTimer = null;
  function applySidebarCollapsed(collapsed) {
    document.body.classList.toggle("v7-sidebar-collapsed", !!collapsed);
    _writeLS("aqV7SidebarCollapsed", collapsed ? "1" : "0");
    const btn = $("btnSidebarToggle");
    if (btn) {
      btn.textContent = collapsed ? "⟩" : "⟨";
      btn.title = collapsed ? "展开侧边栏" : "收起侧边栏";
    }
    // 等侧栏 140ms 宽度过渡结束后再统一调整当前可见图表，避免动画过程中同步卡顿
    clearTimeout(_sidebarResizeTimer);
    _sidebarResizeTimer = setTimeout(() => {
      if (activeNav === "datacenter") {
        if (lastDcSub === "evolution" && window.AutoQuillEvolution) window.AutoQuillEvolution.resize();
        else if (window.AutoQuillDashboard) window.AutoQuillDashboard.resize();
      } else if (activeNav === "studio" && lastStudioSub === "yanxuan" && window.AutoQuillYanxuanPool) {
        window.AutoQuillYanxuanPool.resize();
      }
    }, 170);
  }

  /* ---------- Top Sub-tabs & Primary Views ---------- */
  function renderTopHeader(navId, activeSub) {
    const meta = NAV_META[navId] || NAV_META.automation;
    const titleEl = $("v7PageTitle");
    if (titleEl) {
      titleEl.innerHTML = '<span>' + meta.icon + "</span><span>" + meta.title + "</span>";
    }
    const tabsEl = $("v7SubTabs");
    if (!tabsEl) return;
    if (!meta.subtabs.length) {
      tabsEl.hidden = true;
      tabsEl.innerHTML = "";
      return;
    }
    tabsEl.hidden = false;
    tabsEl.innerHTML = meta.subtabs.map((t) =>
      '<button type="button" class="v7-subtab' + (t.id === activeSub ? " sel" : "")
      + '" data-nav="' + navId + '" data-sub="' + t.id + '" role="tab" aria-selected="'
      + (t.id === activeSub ? "true" : "false") + '">' + t.label + "</button>"
    ).join("");
  }

  function syncNavUI(modeId) {
    const mapped = MODE_TO_NAV[modeId] || MODE_TO_NAV.automation;
    activeNav = mapped.nav;
    let sub = mapped.sub;
    if (activeNav === "datacenter") {
      if (modeId === "dashboard") {
        sub = (window.AutoQuillDashboard && window.AutoQuillDashboard.getView)
          ? window.AutoQuillDashboard.getView()
          : (lastDcSub === "detail" ? "detail" : "stats");
      }
      lastDcSub = sub || "stats";
      _writeLS("aqV7DcSub", lastDcSub);
    } else if (activeNav === "studio") {
      lastStudioSub = sub || "relay";
      _writeLS("aqV7StudioSub", lastStudioSub);
    }

    // Highlight sidebar primary nav
    document.querySelectorAll(".v7-nav-item[data-nav]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.nav === activeNav);
    });

    // Show active main view container
    ["automation", "datacenter", "studio"].forEach((v) => {
      const el = $("view-" + v);
      if (el) el.hidden = (v !== activeNav);
    });

    // Inside Data Center: toggle #dashCard vs #pane-evolution
    if (activeNav === "datacenter") {
      const isEvo = (sub === "evolution");
      const dashCard = $("dashCard");
      const evoPane = $("pane-evolution");
      if (dashCard) dashCard.hidden = isEvo;
      if (evoPane) evoPane.hidden = !isEvo;
    }

    // Inside Studio: show active studio sub-pane
    if (activeNav === "studio") {
      ["relay", "drafts", "workspace", "distill", "yanxuan"].forEach((s) => {
        const el = $("studio-pane-" + s);
        if (el) el.hidden = (s !== sub);
      });
    }

    renderTopHeader(activeNav, sub);

    // Hide redundant global automation quick pill when already on Automation page
    const autoPill = $("v7GlobalAutoPill");
    if (autoPill) autoPill.hidden = (activeNav === "automation");
  }

  function navigate(navId, subId) {
    if (navId === "automation") return applyLeftMode("automation");
    if (navId === "studio") return applyLeftMode(subId || lastStudioSub || "relay");
    if (navId !== "datacenter") return;
    const sub = subId || lastDcSub || "stats";
    if (sub === "evolution") return applyLeftMode("evolution");
    // 账号概览与内容分析复用同一份数据，同页切换只重新布局。
    window.AutoQuillDashboard.applyView(sub);
    if (window.currentLeftMode !== "dashboard") applyLeftMode("dashboard");
  }

  /* ---------- Global Real-Time Log Drawer ---------- */
  let _logResizeTimer = null;
  function setLogDrawer(open, tall) {
    logDrawerOpen = !!open;
    if (typeof tall === "boolean") logDrawerTall = tall;
    const drawer = $("logDrawer");
    if (drawer) {
      drawer.classList.toggle("open", logDrawerOpen);
      drawer.classList.toggle("tall", logDrawerOpen && logDrawerTall);
    }
    const btn = $("btnLogDrawerToggle");
    if (btn) btn.classList.toggle("active", logDrawerOpen);
    const tallBtn = $("btnLogDrawerTall");
    if (tallBtn) tallBtn.textContent = logDrawerTall ? "标准高度" : "展开高度";
    if (logDrawerOpen) {
      if (!window.__logHistoryLoaded && typeof window.loadLogHistory === "function") {
        window.__logHistoryLoaded = true;
        window.loadLogHistory();
      }
      const box = $("logBox");
      if (box && $("autoScroll") && $("autoScroll").checked) {
        setTimeout(() => { box.scrollTop = box.scrollHeight; }, 60);
      }
    }
    clearTimeout(_logResizeTimer);
    _logResizeTimer = setTimeout(() => {
      if (activeNav === "datacenter" && lastDcSub !== "evolution" && window.AutoQuillDashboard) {
        window.AutoQuillDashboard.resize();
      }
    }, 210);
  }

  function toggleLogDrawer() {
    setLogDrawer(!logDrawerOpen);
  }

  /* ---------- Automation Schedule Config Drawer ---------- */
  function openAutoDrawer() {
    const mask = $("autoConfigDrawerMask");
    if (mask) mask.classList.add("show");
  }

  function closeAutoDrawer() {
    const mask = $("autoConfigDrawerMask");
    if (mask) mask.classList.remove("show");
  }

  /* ---------- Categorized Settings Modal Tabs ---------- */
  function selectSettingsTab(tabKey) {
    document.querySelectorAll("#settingsNav .settings-tab-btn").forEach((b) => {
      b.classList.toggle("sel", b.dataset.stab === tabKey);
    });
    document.querySelectorAll("#settingsGroups .st-group").forEach((g) => {
      g.hidden = g.dataset.sgroup !== tabKey;
    });
  }

  /* ---------- Global Live Status Sync (Sidebar dots + Topbar Auto Pill) ---------- */
  function updateGlobalAutoSummary(st) {
    if (!st || typeof st !== "object") return;
    const dot = $("navAutoDot");
    const pill = $("v7GlobalAutoPill");
    const s = st.summary || {};
    const nxt = s.next_job || {};
    const clock = nxt.planned_at ? String(nxt.planned_at).slice(11, 16) : "";

    let cls = "";
    let label = "自动化未启用";
    if (st.running) {
      cls = "busy";
      label = "执行中 · " + (((s.per_type || {})[st.running.type] || {}).label || st.running.type || "任务");
    } else if (st.paused) {
      cls = "paused";
      label = "自动化已暂停";
    } else if (st.enabled) {
      cls = "on";
      label = "自动化运行中" + (clock ? (" · 下次 " + clock) : "");
    }
    if (dot) dot.className = "v7-nav-dot " + cls;
    if (pill) {
      pill.className = "v7-auto-pill " + cls;
      pill.textContent = "";
      const d = document.createElement("span");
      d.className = "dot";
      const s = document.createElement("span");
      s.textContent = label;
      pill.appendChild(d);
      pill.appendChild(s);
    }
  }

  function updateBadge(id, count, suffix = "") {
    const el = $(id);
    if (!el) return;
    el.hidden = !(count > 0);
    el.textContent = el.hidden ? "" : count + suffix;
  }

  function pollGlobalAutoBackground() {
    // 其他页面只更新顶栏；与自动化页共用一个在途请求和过期响应检查。
    if (activeNav !== "automation") loadAutomation(false);
  }

  /* ---------- Init ---------- */
  function init() {
    // Sidebar collapse restore
    if (_readLS("aqV7SidebarCollapsed", "0") === "1") {
      applySidebarCollapsed(true);
    }
    onClick("btnSidebarToggle", () => {
      applySidebarCollapsed(!document.body.classList.contains("v7-sidebar-collapsed"));
    });
    document.querySelectorAll(".v7-nav-item[data-nav]").forEach(btn => {
      btn.addEventListener("click", () => navigate(btn.dataset.nav));
    });
    onChoice("v7SubTabs", "sub", (sub, tab) => navigate(tab.dataset.nav, sub));
    onClick("v7GlobalAutoPill", () => navigate("automation"));
    onClick("btnLogDrawerToggle", toggleLogDrawer);
    onClick("statusPill", toggleLogDrawer);
    onClick("btnLogDrawerClose", () => setLogDrawer(false));
    onClick("btnLogDrawerTall", () => setLogDrawer(true, !logDrawerTall));
    onClick("btnAutoConfig", openAutoDrawer);
    bindDismiss("autoConfigDrawerMask", "btnAutoDrawerClose", closeAutoDrawer);

    // Categorized Settings Tabs
    onChoice("settingsNav", "stab", selectSettingsTab);
    selectSettingsTab("model");

    // ESC closes active drawer or top modal
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if ($("autoConfigDrawerMask") && $("autoConfigDrawerMask").classList.contains("show")) {
        closeAutoDrawer();
        return;
      }
      ["feedbackMask", "draftViewMask", "dashClearMask", "libMask", "modalMask", "settingsMask"].forEach((id) => {
        const m = $(id);
        if (m && m.classList.contains("show")) {
          if (id === "settingsMask" && typeof window.closeSettingsPanel === "function") {
            window.closeSettingsPanel();
          } else {
            m.classList.remove("show");
          }
        }
      });
    });

    // Lightweight background status heartbeat for the topbar automation pill
    setTimeout(pollGlobalAutoBackground, 1500);
    setInterval(pollGlobalAutoBackground, 15000);
  }

  window.AutoQuillShell = {
    init,
    navigate,
    syncNavUI,
    setLogDrawer,
    toggleLogDrawer,
    openAutoDrawer,
    closeAutoDrawer,
    selectSettingsTab,
    updateGlobalAutoSummary,
    updateDcBadge: (n) => updateBadge("navDcBadge", n, "天"),
    updateRelayBadge: (n) => updateBadge("navRelayBadge", n),
    showToast,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
