"""Exercise Yuanbao's asynchronous nested menus in isolated Edge."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from applications.zhihu_story.browser_utils import EDGE_PATH
from config import WEB_DRIVERS
from web_drivers import capabilities
from web_drivers.site_options import apply_options, discover_options
from web_drivers.yuanbao import YuanbaoDriver


_PAGE = """
<style>
  [role=menu] { background: white; width: 210px; }
  [aria-label='模型列表'] { position: absolute; left: 240px; top: 40px; }
  button { display: block; width: 200px; min-height: 30px; }
</style>
<textarea aria-label='输入'></textarea>
<button aria-label='切换模型' aria-expanded='false'>深度思考</button>
<div role='menu' id='modes' hidden>
  <button aria-label='选择模型'><span class='text-xs'>DeepSeek</span></button>
  <div id='modeRows'></div>
</div>
<div role='menu' aria-label='模型列表' id='models' hidden></div>
<script>
  let model = 'DeepSeek', mode = '深度思考', pending;
  const modes = document.querySelector('#modes'), models = document.querySelector('#models');
  const trigger = document.querySelector('[aria-label="切换模型"]');
  const choices = {
    Hy4: ['快速回答', '深度思考', '专家模式'],
    Hy3: ['快速回答', '深度思考', '专家模式'],
    DeepSeek: ['快速回答', '深度思考']
  };
  const close = () => {
    clearTimeout(pending); modes.hidden = models.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
  };
  document.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
  document.querySelector('textarea').onclick = close;
  function renderModes() {
    document.querySelector('[aria-label="选择模型"] .text-xs').textContent = model;
    trigger.textContent = mode;
    document.querySelector('#modeRows').innerHTML = choices[model].map(label =>
      `<button role="menuitemradio" aria-checked="${mode === label}" aria-disabled="false">
        <span class="text-sm"><span class="truncate">${label}</span></span>
        <span class="text-xs">说明文字</span></button>`).join('') +
      '<button role="menuitemradio" aria-disabled="true"><span class="text-sm"><span class="truncate">暂不可用模式</span></span></button>';
    document.querySelectorAll('#modeRows [aria-disabled="false"]').forEach(e => {
      e.onclick = () => { mode = e.querySelector('.truncate').textContent; renderModes(); close(); };
    });
  }
  function renderModels() {
    models.innerHTML = Object.keys(choices).map(label =>
      `<button role="menuitemradio" aria-checked="${model === label}">
        <span class="text-sm">${label}</span><span>新升级</span><span class="text-xs">模型说明</span></button>`).join('');
    models.querySelectorAll('button').forEach(e => {
      e.onclick = () => {
        const selected = e.querySelector('.text-sm').textContent;
        close();
        setTimeout(() => { model = selected; if (!choices[model].includes(mode)) mode = choices[model][0]; renderModes(); }, 250);
      };
    });
    models.hidden = false;
  }
  trigger.onclick = () => { const wasOpen = !modes.hidden; close(); modes.hidden = wasOpen; trigger.setAttribute('aria-expanded', String(!modes.hidden)); };
  document.querySelector('[aria-label="选择模型"]').onmouseenter = () => {
    clearTimeout(pending); pending = setTimeout(renderModels, 450);
  };
  renderModes();
</script>
"""


@unittest.skipUnless(EDGE_PATH, "Edge is required for offline DOM verification")
class YuanbaoOptionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(executable_path=EDGE_PATH, headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.set_content(_PAGE)

    def tearDown(self):
        self.page.close()

    def test_discovery_waits_for_submenu_and_restores_original_model_and_mode(self):
        catalog = discover_options('Yuanbao', self.page)
        self.assertEqual(catalog['current'], {'model': 'DeepSeek', 'options': {'mode': '深度思考'}})
        models = {m['id']: m for m in catalog['models']}
        self.assertEqual(set(models), {'Hy4', 'Hy3', 'DeepSeek'})
        for name, spec in models.items():
            expected = ['快速回答', '深度思考'] + ([] if name == 'DeepSeek' else ['专家模式'])
            self.assertEqual([c['id'] for c in spec['options'][0]['choices']], expected)
        self.assertEqual(self.page.locator('[aria-label="选择模型"] .text-xs').inner_text(), 'DeepSeek')
        self.assertEqual(self.page.locator('[aria-label="切换模型"]').inner_text(), '深度思考')
        self.assertFalse(self.page.locator('#modes').is_visible())

    def test_apply_confirms_model_change_and_both_answer_modes(self):
        for model, mode in (('Hy4', '快速回答'), ('Hy3', '深度思考'), ('DeepSeek', '快速回答')):
            with self.subTest(model=model, mode=mode):
                expected = {'model': model, 'options': {'mode': mode}}
                self.assertEqual(apply_options('Yuanbao', self.page, expected), expected)
                self.assertFalse(self.page.locator('#modes').is_visible())

    def test_saved_selection_reaches_driver_setup_and_observed_model(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                capabilities.paths, 'data', side_effect=lambda *parts: str(Path(tmp).joinpath(*parts))):
            catalog = discover_options('Yuanbao', self.page)
            capabilities.remember_catalog('Yuanbao', dict(catalog, status='ready'))
            saved = capabilities.save_provider_selection('Yuanbao', 'Hy4', {'mode': '深度思考'})
            driver = YuanbaoDriver(WEB_DRIVERS['Yuanbao'])
            driver._page = self.page
            driver._browser = SimpleNamespace(context=self.page.context)
            with mock.patch.object(driver, '_raise_if_logged_out'):
                driver.setup()
            self.assertEqual(driver.observed_model_selection, saved['selection'])
            self.assertEqual(driver.observed_model_selection, {'model': 'Hy4', 'options': {'mode': '深度思考'}})

    def test_unavailable_choices_fail_without_changing_the_original_selection(self):
        for selection in ({'model': 'Hy', 'options': {}},
                          {'model': 'DeepSeek', 'options': {'mode': '暂不可用模式'}}):
            with self.subTest(selection=selection), self.assertRaisesRegex(ValueError, '不可用'):
                apply_options('Yuanbao', self.page, selection)
        self.assertEqual(self.page.locator('[aria-label="选择模型"] .text-xs').inner_text(), 'DeepSeek')
        self.assertEqual(self.page.locator('[aria-label="切换模型"]').inner_text(), '深度思考')


if __name__ == '__main__':
    unittest.main()
