# -*- coding: utf-8 -*-
"""V7.0.0 数据中心双视图、官方数据融合与导航壳层结构回归。

守住核心结构与接线：
- V7 左侧导航轨（自动化 / 数据中心 / 创作工坊）+ 顶部子页签 + 底部全局日志抽屉 + 自动化排班抽屉；
- 数据中心双视图切换（stats / detail）与 localStorage 记忆；
- 顶部账号数据中心 Hero（7d/30d/90d/180d/all，突破知乎 30 日上限，
  每日新增 / 累计走势切换，官方 12 卡自适应融合、今日盘中实时条、创作等级徽章、读者画像 3 卡）；
- 作品库结构分析（摘要条 + KPI 六卡 + 六张 ECharts 图表栅格 + Top 榜多维切换）；
- 内容分析明细视图（顶部共享筛选条 + 题材快筛 + 快捷排序 + 表格 / 知乎风卡片双布局 + 分页）；
- 旧 chartTabs 逻辑保持彻底移除，静态路由 /dashboard.css、/dashboard.js 与 /v7/{asset_path:path} 已挂载。
"""
import re
import unittest


class DashboardViewsTest(unittest.TestCase):
    def _src(self, rel):
        with open(rel, encoding="utf-8") as f:
            return f.read()

    def test_html_has_v7_shell_and_data_center_views(self):
        html = self._src("webui/static/index.html")
        for needle in (
            "v7Sidebar", "v7SubTabs", "logDrawer", "autoConfigDrawerMask",
            'data-nav="automation"', 'data-nav="datacenter"', 'data-nav="studio"',
            "v7/tokens.css", "v7/shell.css", "v7/automation.css", "v7/studio.css", "v7/shell.js",
            "dashViewSwitch", 'data-view="stats"', 'data-view="detail"',
            "dashViewStats", "dashViewDetail", "dashSummary",
            "dashChartsEmpty", "dashboard.css", "dashboard.js",
        ):
            self.assertIn(needle, html, needle)
        # 内容分析/明细视图默认隐藏（默认先看账号概览）
        self.assertRegex(html, r'id="dashViewDetail" hidden')

    def test_html_has_data_center_hero_official_and_detail_upgrades(self):
        html = self._src("webui/static/index.html")
        for needle in (
            "dcHero", "dcSpanBadge", "dcLevelPill", "dcLiveStrip",
            "btnDashSyncOfficial", "dcPortraitSection", "chartSource", "chartGender", "chartAge",
            "dcWindowSwitch", "dcModeSwitch",
            'data-win="7d"', 'data-win="30d"', 'data-win="90d"',
            'data-win="180d"', 'data-win="all"',
            'data-mode="delta"', 'data-mode="cum"',
            "dcMetricGroups", "chartHistoryTrend", "dcToggleMA",
            "dcToggleRateOverlay", "dcToggleFinishOverlay", "dcFootnote",
            "dashFilterDock", "dashDetailFilterSlot", "btnDashAdvToggle", "dashAdvPanel",
            "dashGenre", "dashGenrePills", "dashDetailSort",
            "dashLayoutSwitch", 'data-layout="table"', 'data-layout="cards"',
            "topModeTabs",
        ):
            self.assertIn(needle, html, needle)

    def test_stat_cards_cover_all_charts(self):
        html = self._src("webui/static/index.html")
        for chart in ("chartTrend", "chartFunnel", "chartDist", "chartGenre",
                      "chartTop", "chartScatter"):
            self.assertIn('id="%s"' % chart, html, chart)
        # 六张结构分析图各占一个栅格卡
        self.assertEqual(len(re.findall('class="stat-card span-', html)), 6)
        for span in ("span-8", "span-4", "span-6", "span-7", "span-5"):
            self.assertIn('class="stat-card ' + span, html, span)

    def test_old_chart_tabs_fully_removed(self):
        html = self._src("webui/static/index.html")
        js = self._src("webui/static/app.js") + "\n" + self._src("webui/static/dashboard.js")
        css = (self._src("webui/static/v7/shell.css")
               + "\n" + self._src("webui/static/dashboard.css"))
        self.assertNotIn("chartTabs", html)
        self.assertNotIn("chartPane-", html)
        self.assertNotIn("switchDashTab", js)
        self.assertNotIn("dashChartSection", js)
        self.assertNotIn(".chart-tab", css)
        self.assertNotIn(".dash-chart-pane", css)

    def test_view_switch_official_sync_and_resize(self):
        js = self._src("webui/static/dashboard.js")
        for needle in (
            "function applyDashView(", "aqDashView", "c.resize()",
            "applyDashView(dashView)", "#dashViewSwitch .view-btn",
            "/api/dashboard/history", "/api/dashboard/sync-official",
            "renderTodayLiveStrip", "renderPortraitCharts", "renderOfficialLevel",
            "window.AutoQuillDashboard",
        ):
            self.assertIn(needle, js, needle)

    def test_kpi_row_has_six_metrics(self):
        js = self._src("webui/static/dashboard.js")
        block = js[js.index("function renderKpis("):js.index("function activeFilterItems(")]
        for label in ("已发布", "阅读合计", "赞同合计", "评论合计", "赞同率", "篇均互动"):
            self.assertIn(label, block, label)
        self.assertEqual(block.count("kpiCard("), 7)   # 6 张卡 + 1 处空态
        self.assertIn("dashSummary", block)            # 摘要条

    def test_css_defines_v7_shell_stats_grid_and_data_center(self):
        shell_css = self._src("webui/static/v7/shell.css")
        dcss = self._src("webui/static/dashboard.css")
        for needle in (".v7-sidebar", ".v7-topbar", ".v7-log-drawer",
                       ".v7-drawer-mask", ".settings-shell"):
            self.assertIn(needle, shell_css, needle)
        for needle in (".dc-hero", ".dc-mcard", ".dc-mcard.sel", ".dc-live-strip",
                       ".dc-portrait-grid", ".dc-trend-canvas", ".dc-work-card",
                       ".dash-genre-pills", ".layout-switch", ".stats-kpis",
                       ".stats-grid", ".stat-card", ".stat-chart",
                       ".dash-summary", ".stats-empty"):
            self.assertIn(needle, dcss, needle)
        self.assertIn("@media (max-width: 1140px)", dcss)
        self.assertIn("@media (max-width: 1380px)", dcss)

    def test_server_mounts_v7_and_dashboard_static_assets(self):
        srv = self._src("webui/server.py")
        self.assertIn('@app.get("/dashboard.css")', srv)
        self.assertIn('@app.get("/dashboard.js")', srv)
        self.assertIn('@app.get("/v7/{asset_path:path}")', srv)

    def test_auto_test_harness_matches_new_dom(self):
        src = self._src("tools/auto_test.py")
        self.assertIn("v7-subtab[data-sub='detail']", src)
        self.assertIn("dashViewStats", src)
        self.assertNotIn("#chartTabs", src)


if __name__ == "__main__":
    unittest.main()
