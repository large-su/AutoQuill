"""Aizex hosted-chat model menu adapter.

The Aizex launcher is handled elsewhere.  This module starts after its
"one-click use" route has reached the hosted ChatGPT-style chat page.
It uses only visible menu controls and does not call undocumented endpoints.
"""
from __future__ import annotations

import json

from web_drivers.site_options import ModelMenu, _option


ROOT_TRIGGER = "main button[aria-haspopup='menu'][class~='group/pill']"
GROUP_ITEM = "[role='menuitem'][data-nextc-group]"
EFFORT_TRIGGER = "[role='menuitem'][data-nextc-effort-trigger]"
RADIO_ITEM = "[role='menuitemradio']"


def _visible(locator):
    return locator.filter(visible=True)


def _label(locator):
    """Read the first human-visible label from the menu item, not its detail."""
    return (locator.evaluate("""el => {
      const candidate = el.querySelector('div.min-w-0 > span, .min-w-0 > span')
        || el.querySelector('.truncate') || el.querySelector('span');
      return (candidate || el).innerText.trim().split('\\n')[0].trim();
    }""") or "").strip()


def _model_id(group, label):
    """Stable catalog ID; labels can repeat across independent Aizex groups."""
    return json.dumps([group or "", label], ensure_ascii=False, separators=(",", ":"))


class AizexOptions(ModelMenu):
    """Small menu adapter for dynamically exposed Aizex hosted models."""

    def close(self):
        self.page.keyboard.press("Escape")
        self.page.wait_for_timeout(80)

    def _menus(self):
        return _visible(self.page.locator("[role='menu']"))

    def _active_menu(self):
        menus = self._menus()
        if not menus.count():
            raise RuntimeError("Aizex 未显示模型菜单")
        return menus.nth(menus.count() - 1)

    @staticmethod
    def _is_model_menu(menu):
        return menu.locator(f"{RADIO_ITEM}, {GROUP_ITEM}").count() > 0

    def open(self):
        """Open the model menu, skipping unrelated composer menus."""
        from web_drivers.browser_pool import _check_cancel
        _check_cancel()
        self.close()
        trigger = self.page.locator(ROOT_TRIGGER)
        trigger.first.wait_for(state="visible", timeout=5000)
        trigger = _visible(trigger)
        if not trigger.count():
            raise RuntimeError("Aizex 未找到当前模型菜单入口")
        for index in range(trigger.count()):
            trigger.nth(index).click(timeout=5000)
            self.page.wait_for_timeout(120)
            menus = self._menus()
            for menu_index in range(menus.count() - 1, -1, -1):
                menu = menus.nth(menu_index)
                if self._is_model_menu(menu):
                    return menu
            self.close()
        raise RuntimeError("Aizex 未找到包含模型项的菜单")

    @staticmethod
    def _items(menu, selector):
        return _visible(menu.locator(selector))

    def _click_label(self, menu, selector, label):
        candidates = self._items(menu, selector)
        for index in range(candidates.count()):
            item = candidates.nth(index)
            if _label(item) == label:
                item.evaluate('(element)=>element.click()')
                self.page.wait_for_timeout(120)
                return item
        raise ValueError(f"Aizex 菜单中没有可选项：{label}")

    def _radios(self, menu):
        radios = self._items(menu, RADIO_ITEM)
        for index in range(radios.count()):
            item = radios.nth(index)
            label = _label(item)
            if label:
                yield {"id": label, "label": label,
                       "selected": item.get_attribute("aria-checked") == "true"}

    def _models_in(self, menu, group=None):
        for row in self._radios(menu):
            reason = self._unsupported(row)
            row.update(id=_model_id(group, row["label"]), group=group,
                       selectable=not reason, unsupported_reason=reason or None)
            yield row

    def models(self):
        root = self.open()
        entries = list(self._models_in(root))
        for index in range(self._items(root, GROUP_ITEM).count()):
            item = self._items(root, GROUP_ITEM).nth(index)
            group = item.get_attribute("data-nextc-group") or _label(item)
            if not group:
                continue
            item.evaluate('(element)=>element.click()')
            self.page.wait_for_timeout(120)
            entries.extend(self._models_in(self._active_menu(), group))
            self.close()
            root = self.open()
        if len({row["id"] for row in entries}) != len(entries):
            raise RuntimeError("Aizex 当前菜单存在重名模型，无法安全保存选择")
        return entries

    def choose(self, model):
        root = self.open()
        if model["group"]:
            self._click_label(root, GROUP_ITEM, model["group"])
            root = self._active_menu()
        self._click_label(root, RADIO_ITEM, model["label"])

    def _effort_menu(self, model):
        triggers = self._items(self.open(), EFFORT_TRIGGER)
        for index in range(triggers.count()):
            item = triggers.nth(index)
            label = (item.get_attribute("aria-label") or "").split("·", 1)[0].strip()
            if label == model["label"]:
                item.evaluate('(element)=>element.click()')
                self.page.wait_for_timeout(120)
                return self._active_menu()
        return None

    def options(self, model):
        menu = self._effort_menu(model)
        choices = list(self._radios(menu)) if menu is not None else []
        return [_option("thinking", "思考强度", choices)] if choices else []

    def set_option(self, model, key, value):
        if key != "thinking":
            raise ValueError(f"Aizex 不支持选项：{key}")
        menu = self._effort_menu(model)
        if menu is None:
            raise ValueError("当前 Aizex 模型没有思考强度选项")
        self._click_label(menu, RADIO_ITEM, value)

    @staticmethod
    def _unsupported(model):
        source = model["label"].lower()
        if "banana" in source or "图片" in source or "image" in source:
            return "图像模型不能用于标准文字故事工作流"
        if "deep research" in source or "deepresearch" in source:
            return "Deep Research 交付方式不适合标准文字故事工作流"
        return ""


def discover_options(page):
    return AizexOptions(page).discover()


def apply_options(page, selection):
    return AizexOptions(page).apply(selection)
