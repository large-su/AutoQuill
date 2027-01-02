# -*- coding: utf-8 -*-
"""Regression tests for the read-only single-task automation cards."""

import json
import os
import re
import shutil
import subprocess
import unittest


class AutomationUiRenderTests(unittest.TestCase):
    def setUp(self):
        self.node = shutil.which("node")
        if not self.node:
            self.skipTest("node is not installed")
        self.script = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "webui", "static", "automation.js")
        )

    def render(self, task, local_done, stale_page=False, pending=()):
        data = {
            "single": {
                "axis": [],
                "checkin": {
                    "line": "打卡页已读取",
                    "tasks": {
                        "follow": {"done": True},
                        "vote": {"done": True},
                        "comment": dict(task, stale_page=stale_page),
                    },
                    "done": {"comment": local_done},
                    "pending": list(pending),
                    "notes": [{"kind": "comment", "at": "2026-10-01T09:15:00"}],
                },
                "replies": {"today": []},
            }
        }
        runner = r"""
const fs = require('fs'), vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const input = JSON.parse(process.argv[2]);
const elements = {autoSingleCards: {innerHTML: ''}, autoStartBtn: null};
const context = {
  console, fetch: () => { throw new Error('network disabled'); },
  $: id => elements[id] || null, input,
  esc: value => String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
  applyLeftMode: () => {}, document: {body: {classList: {toggle: () => {}}}},
};
vm.createContext(context);
vm.runInContext(source + '\nautoData = input; renderAutoSingleCards();', context, {timeout: 1000});
process.stdout.write(elements.autoSingleCards.innerHTML);
"""
        proc = subprocess.run(
            [self.node, "-e", runner, self.script, json.dumps(data, ensure_ascii=False)],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, proc.args, proc.stdout, proc.stderr)
        return proc.stdout

    def assert_comment_row(self, html, done, explanation):
        rows = [row for row in re.findall(r'<div class="sa-item">(.*?)</div>', html)
                if "发布 1 条评论" in row]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertIn('<span class="ok">√</span>' if done else '<span class="no">×</span>', row)
        self.assertIn(explanation, row)

    def test_platform_false_local_true_is_pending_sync(self):
        html = self.render({"done": False, "action": "去评论"}, True)
        self.assert_comment_row(html, True, "自动化 09:15（平台待同步）")
        self.assertIn("今日已达标", html)

    def test_platform_true_local_false_is_done(self):
        html = self.render({"done": True, "action": "待评论"}, False)
        self.assert_comment_row(html, True, "已完成")
        self.assertIn("今日已达标", html)

    def test_both_false_keeps_action_and_cross(self):
        html = self.render({"done": False, "action": "去评论"}, False, pending=["comment"])
        self.assert_comment_row(html, False, "去评论")
        self.assertIn("还差 1 项", html)

    def test_stale_platform_done_local_true_is_pending_sync(self):
        html = self.render({"done": True, "action": "待评论"}, True, stale_page=True)
        self.assert_comment_row(html, True, "自动化 09:15（平台待同步）")


    def test_persisted_cooling_is_visible_without_in_memory_notices(self):
        runner = r"""
const fs = require('fs'), vm = require('vm');
const elements = {autoHint: {textContent: ''}};
const context = {$: id => elements[id] || null, applyLeftMode: () => {}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + `
autoData = {enabled: true, notices: [], summary: {per_type: {
  full_chain: {label: '全链路撰写'}}}, circuit_breakers: {
  full_chain: {until: '2026-10-16T12:36:00'}}};
renderAutoState();`, context, {timeout: 1000});
process.stdout.write(elements.autoHint.textContent);
"""
        proc = subprocess.run([self.node, "-e", runner, self.script],
                              capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("全链路撰写 冷却至 12:36", proc.stdout)
        self.assertIn("到期自动重试", proc.stdout)

    def test_separate_lanes_collect_random_quota_custom_times_and_stock(self):
        runner = r"""
const fs = require('fs'), vm = require('vm');
const values = {enabled: {checked:true}, numberMode:{value:'range'}, cap:{value:'4'},
  low:{value:'2'}, timeMode:{value:'custom'}, gap:{value:'60'}};
const spans = [{start:'12:00',end:'14:00'}, {start:'18:00',end:'23:00'}];
const role = s => s.split('=')[1].slice(0,-1);
const lane = {dataset:{type:'publish_drafts'},querySelector:s => values[role(s)],
  querySelectorAll:s => s === '.slotRow' ? spans.map(span => ({querySelector:q => ({value:span[role(q)]})})) : []};
const elements = {autoLanes:{querySelectorAll:()=>[lane]},autoStockLimit:{value:'9'}};
const context = {console, $:id=>elements[id] || null, applyLeftMode:()=>{},
  document:{querySelectorAll:()=>[],body:{classList:{toggle:()=>{}}}}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1],'utf8') + `
autoData={plan:{tasks:{full_chain:{enabled:true}}}};
roundTrip=collectAutoPlan();
`, context, {timeout:1000});
process.stdout.write(JSON.stringify(context.roundTrip));
"""
        proc = subprocess.run([self.node, "-e", runner, self.script], capture_output=True,
                              text=True, encoding="utf-8", timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plan = json.loads(proc.stdout)
        self.assertEqual(plan["schedule_mode"], "independent")
        self.assertFalse(plan["pair_write_publish"])
        self.assertEqual(plan["stock_limit"], 9)
        publish = plan["tasks"]["publish_drafts"]
        self.assertEqual((publish["daily_min"], publish["daily_cap"]), (2, 4))
        self.assertEqual([w["start"] for w in publish["windows"]], ["12:00", "18:00"])
        self.assertTrue(plan["tasks"]["full_chain"]["enabled"])

    def test_progress_card_explains_inventory_and_waiting_slots(self):
        runner = r"""
const fs = require('fs'), vm = require('vm');
const elements = {autoProgress: {innerHTML: ''}};
const context = {
  console, $: id => elements[id] || null,
  esc: value => String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
  formatWindows: windows => (windows || []).map(w => w.start + '–' + w.end).join('、'),
  document: {activeElement: null},
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + `
autoData = {now: '2027-01-02T12:00:00', plan: {schedule_mode: 'independent'},
  schedule: [{type: 'publish_drafts', status: 'planned', planned_at: ''}],
  summary: {in_window: true, done_total: 0, plan_total: 3, rescheduled: 0,
    per_type: {publish_drafts: {implemented: true, enabled: true, lane: 1,
      label: '发布草稿', unit: '篇', done: 0, cap: 3, min_gap_minutes: 60,
      windows: [{start: '18:00', end: '23:00'}], available: 0, scheduled: 2, waiting: 1}}}};
renderAutoProgress();`, context, {timeout: 1000});
process.stdout.write(elements.autoProgress.innerHTML);
"""
        proc = subprocess.run([self.node, "-e", runner, self.script], capture_output=True,
                              text=True, encoding="utf-8", timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("可发库存 0 篇", proc.stdout)
        self.assertIn("已安排 2 篇", proc.stdout)
        self.assertIn("等待 1 篇", proc.stdout)


if __name__ == "__main__":
    unittest.main()
