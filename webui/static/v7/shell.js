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

  const $ = (id) => document.getElementById(id);

  function _readLS(k, fallback) {
    try { return localStorage.getItem(k) || fallback; }
    catch (_) { return fallback; }
  }
  function _writeLS(k, v) {
    try { localStorage.setItem(k, v); }
    catch (_) { /* ignore */ }
  }

  // 7 个逻辑模式 → 3 个 V7 主导航 + 子页签映射
  const MODE_TO_NAV = {
    automation: { nav: "automation", sub: null },
    dashboard:  { nav: "datacenter", sub: "stats" },
    evolution:  { nav: "datacenter", sub: "evolution" },
    relay:      { nav: "studio",     sub: "relay" },
    drafts:     { nav: "studio",     sub: "drafts" },
    workspace:  { nav: "studio",     sub: "workspace" },
    distill:    { nav: "studio",     sub: "distill" },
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
      ],
    },
  };

  let activeNav = "automation";
  let lastDcSub = _readLS("aqV7DcSub", "stats");
  let lastStudioSub = _readLS("aqV7StudioSub", "relay");
  let logDrawerOpen = false;
  let logDrawerTall = false;
  let globalAutoTimer = null;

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
    tabsEl.querySelectorAll(".v7-subtab").forEach((b) => {
      b.addEventListener("click", () => navigate(b.dataset.nav, b.dataset.sub));
    });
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
      ["relay", "drafts", "workspace", "distill"].forEach((s) => {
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
    if (navId === "automation") {
      if (typeof window.applyLeftMode === "function") window.applyLeftMode("automation");
      else syncNavUI("automation");
      return;
    }
    if (navId === "datacenter") {
      const targetSub = subId || lastDcSub || "stats";
      lastDcSub = targetSub;
      _writeLS("aqV7DcSub", targetSub);
      if (targetSub === "evolution") {
        if (typeof window.applyLeftMode === "function") window.applyLeftMode("evolution");
        else syncNavUI("evolution");
      } else {
        // 已在数据中心看板内切换「账号概览 ↔ 内容分析」：0ms 纯本地视图切换，禁止重复网络请求
        const alreadyInDash = (activeNav === "datacenter" && typeof window.currentLeftMode !== "undefined" && window.currentLeftMode === "dashboard");
        if (window.AutoQuillDashboard) window.AutoQuillDashboard.applyView(targetSub);
        if (!alreadyInDash && typeof window.applyLeftMode === "function") {
          window.applyLeftMode("dashboard");
        } else {
          syncNavUI("dashboard");
        }
      }
      return;
    }
    if (navId === "studio") {
      const targetSub = subId || lastStudioSub || "relay";
      lastStudioSub = targetSub;
      _writeLS("aqV7StudioSub", targetSub);
      if (typeof window.applyLeftMode === "function") window.applyLeftMode(targetSub);
      else syncNavUI(targetSub);
    }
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

  function updateDcBadge(spanDays) {
    const el = $("navDcBadge");
    if (!el) return;
    if (spanDays && spanDays > 0) {
      el.textContent = spanDays + "天";
      el.hidden = false;
    } else {
      el.hidden = true;
    }
  }

  function updateRelayBadge(pendingCount) {
    const el = $("navRelayBadge");
    if (!el) return;
    if (pendingCount && pendingCount > 0) {
      el.textContent = String(pendingCount);
      el.hidden = false;
    } else {
      el.hidden = true;
    }
  }

  async function pollGlobalAutoBackground() {
    // 页面隐藏（最小化到托盘）或已在自动化页时不重复轮询
    if (activeNav === "automation" || document.hidden) return;
    try {
      const r = await fetch("/api/automation");
      if (!r.ok) return;
      const d = await r.json();
      updateGlobalAutoSummary(d);
    } catch (_) { /* ignore */ }
  }

  /* ---------- Init ---------- */
  function init() {
    // Sidebar collapse restore
    if (_readLS("aqV7SidebarCollapsed", "0") === "1") {
      applySidebarCollapsed(true);
    }
    if ($("btnSidebarToggle")) {
      $("btnSidebarToggle").addEventListener("click", () => {
        applySidebarCollapsed(!document.body.classList.contains("v7-sidebar-collapsed"));
      });
    }

    // Sidebar primary nav clicks
    document.querySelectorAll(".v7-nav-item[data-nav]").forEach((btn) => {
      btn.addEventListener("click", () => navigate(btn.dataset.nav));
    });

    // Global automation quick pill click → jump to Automation
    if ($("v7GlobalAutoPill")) {
      $("v7GlobalAutoPill").addEventListener("click", () => navigate("automation"));
    }

    // Real-time log drawer controls
    if ($("btnLogDrawerToggle")) $("btnLogDrawerToggle").addEventListener("click", toggleLogDrawer);
    if ($("statusPill")) $("statusPill").addEventListener("click", toggleLogDrawer);
    if ($("btnLogDrawerClose")) $("btnLogDrawerClose").addEventListener("click", () => setLogDrawer(false));
    if ($("btnLogDrawerTall")) $("btnLogDrawerTall").addEventListener("click", () => setLogDrawer(true, !logDrawerTall));

    // Automation Config Drawer controls
    if ($("btnAutoConfig")) $("btnAutoConfig").addEventListener("click", openAutoDrawer);
    if ($("btnAutoDrawerClose")) $("btnAutoDrawerClose").addEventListener("click", closeAutoDrawer);
    if ($("autoConfigDrawerMask")) {
      $("autoConfigDrawerMask").addEventListener("click", (e) => {
        if (e.target === $("autoConfigDrawerMask")) closeAutoDrawer();
      });
    }

    // Categorized Settings Tabs
    document.querySelectorAll("#settingsNav .settings-tab-btn").forEach((b) => {
      b.addEventListener("click", () => selectSettingsTab(b.dataset.stab));
    });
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
    globalAutoTimer = setInterval(pollGlobalAutoBackground, 15000);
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
    updateDcBadge,
    updateRelayBadge,
    showToast,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
