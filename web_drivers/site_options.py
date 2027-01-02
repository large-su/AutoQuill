"""Website-specific model menus, probed against their logged-in DOM.

The workflow deals with selections. Only these adapters know where each
website places models, modes, and thinking controls.
"""
import re

from web_drivers.browser_pool import _check_cancel, session_cleanup


def _exact(value):
    return re.compile(r"^\s*" + re.escape(value) + r"\s*$")


def _visible(page, selector):
    return page.locator(selector).filter(visible=True)


def _rows(locator, label=None, id_attr=None):
    return locator.evaluate_all("""(nodes, spec) => nodes.map(e => {
      const label = (spec.label ? e.querySelector(spec.label)?.innerText : e.innerText)?.trim() || '';
      return {id: (spec.id ? e.getAttribute(spec.id) : label) || label, label,
        selected:e.getAttribute('aria-checked') === 'true' || e.classList.contains('selected'),
        disabled:e.getAttribute('aria-disabled') === 'true' || e.hasAttribute('disabled') || e.hasAttribute('data-disabled')};
    }).filter(e=>e.label && !e.disabled)""", {"label": label, "id": id_attr})


def _option(key, label, choices):
    current = next((row["id"] for row in choices if row.get("selected")), "")
    return {"key": key, "label": label,
            "choices": [{"id": r["id"], "label": r["label"]} for r in choices],
            "current": current}


class ModelMenu:
    trigger = ""

    def __init__(self, page):
        self.page = page

    def close(self):
        self.page.keyboard.press("Escape")
        self.page.mouse.move(10, 10)
        composer = _visible(self.page, 'textarea,[contenteditable="true"]')
        if composer.count():
            composer.first.click(timeout=3000)
        self.page.wait_for_timeout(100)

    def open(self):
        _check_cancel()
        self.close()
        _visible(self.page, self.trigger).first.click(timeout=5000)
        self.page.wait_for_timeout(200)

    def models(self):
        raise NotImplementedError

    def options(self, model):
        return []

    def choose(self, model):
        raise NotImplementedError

    def set_option(self, model, key, value):
        raise ValueError(f"网页未适配选项：{key}")

    def _read(self):
        """一次读取返回列表、选中项与可持久化的选择，保留站点独有的分组信息。"""
        models = self.models()
        current = next((row for row in models if row.get("selected")), None)
        if not current:
            raise RuntimeError("无法确认网页当前模型")
        options = {spec["key"]: spec["current"] for spec in self.options(current)}
        return models, current, {"model": current["id"], "options": options}

    def _select(self, model, options, previous=None):
        changed = not previous or previous["model"] != model["id"]
        if changed:
            self.choose(model)
        for key, value in options.items():
            if changed or previous["options"].get(key) != value:
                self.set_option(model, key, value)
        return self._read()[2]

    def discover(self):
        """检查账号可用模型。即使被取消，也要先恢复原选择再退出。"""
        try:
            models, original, saved = self._read()
            try:
                for model in models:
                    specs = []
                    if model.get("selectable", True):
                        self.choose(model)
                        specs = self.options(model)
                    model.update(options=specs, defaults={s["key"]: s["current"] for s in specs})
                    model.pop("selected", None)
                    model.pop("disabled", None)
            finally:
                with session_cleanup():
                    if self._select(original, saved["options"]) != saved:
                        raise RuntimeError("模型能力检查未能恢复网页原选择")
            return {"models": models, "current": saved}
        finally:
            self.close()

    def apply(self, selection):
        """只应用有变化的选项，回读网页确认成功后才允许发送。"""
        try:
            models, _, current = self._read()
            target = next((row for row in models if row["id"] == selection["model"]), None)
            if not target:
                raise ValueError("所选网页模型已不可用")
            if target.get("selectable") is False:
                raise ValueError(target.get("unsupported_reason") or "该模型不适合文字故事工作流")
            options = selection.get("options", {})
            actual = self._select(target, options, current)
            if actual["model"] != target["id"] or any(
                    actual["options"].get(key) != value for key, value in options.items()):
                raise RuntimeError("未确认所选模型或参数，已停止发送")
            return actual
        finally:
            self.close()


class _ChatGLM(ModelMenu):
    trigger = ".think-mode-trigger"
    model_rows = ".think-mode-list > .think-mode-item:not(.has-submenu)"

    def open(self):
        _check_cancel()
        if _visible(self.page, ".think-mode-list").count():
            return
        _visible(self.page, self.trigger).first.click(timeout=5000)
        self.page.locator(".think-mode-list").filter(visible=True).first.wait_for(
            state="visible", timeout=5000)
        self.page.wait_for_timeout(400)

    def models(self):
        self.open()
        return _rows(_visible(self.page, self.model_rows), ".item-name")

    def choose(self, model):
        self.open()
        _visible(self.page, self.model_rows).filter(
            has=self.page.locator(".item-name", has_text=_exact(model["id"]))).first.click(timeout=5000)
        self.page.wait_for_timeout(450)

    def options(self, model):
        self.open()
        parent = _visible(self.page, ".think-mode-item.has-submenu")
        if not parent.count():
            return []
        parent.first.hover(timeout=5000)
        self.page.wait_for_timeout(150)
        rows = _rows(_visible(self.page, ".think-submenu .think-mode-item"), ".item-name")
        return [_option("thinking", "思考强度", rows)] if rows else []

    def set_option(self, model, key, value):
        if key != "thinking":
            return super().set_option(model, key, value)
        self.options(model)
        _visible(self.page, ".think-submenu .think-mode-item").filter(
            has=self.page.locator(".item-name", has_text=_exact(value))).first.click(timeout=5000)
        self.page.wait_for_timeout(450)


class _Kimi(ModelMenu):
    trigger = '[data-testid="model-select-trigger"]'

    def models(self):
        self.open()
        rows = _rows(_visible(self.page, '[data-testid="model-option"]'), ".name", "data-moon-key")
        more = _visible(self.page, '[data-testid="model-more-trigger"]')
        if more.count():
            more.first.hover(timeout=5000)
            self.page.wait_for_timeout(200)
            rows += _rows(_visible(self.page, '[data-testid="model-more-option"]'),
                          ".kimi-menu-item__label", "data-model-id")
        return rows

    def choose(self, model):
        rows = self.models()
        if model["id"] not in {r["id"] for r in rows}:
            raise ValueError("Kimi 模型已不可用")
        loc = self.page.locator('[data-testid="model-option"], [data-testid="model-more-option"]')
        for attr in ("data-moon-key", "data-model-id"):
            target = loc.filter(visible=True)
            for i in range(target.count()):
                item = target.nth(i)
                if item.get_attribute(attr) == model["id"]:
                    item.click(timeout=5000)
                    self.page.wait_for_timeout(200)
                    return
        raise RuntimeError("Kimi 模型入口无法确认")

    def options(self, model):
        specs = []
        for key, label, testid, choice in (
                ("thinking", "思考强度", "model-effort-item", "model-effort-option"),
                ("context_length", "对话长度", "model-context-length-item", "model-context-length-option")):
            self.open()
            entry = _visible(self.page, f'[data-testid="{testid}"]')
            if not entry.count():
                continue
            entry.first.hover(timeout=5000)
            self.page.wait_for_timeout(200)
            rows = _rows(_visible(self.page, f'[data-testid="{choice}"]'), ".effort-name")
            if rows:
                specs.append(_option(key, label, rows))
        return specs

    def set_option(self, model, key, value):
        names = {"thinking": ("model-effort-item", "model-effort-option"),
                 "context_length": ("model-context-length-item", "model-context-length-option")}
        if key not in names:
            return super().set_option(model, key, value)
        entry, choice = names[key]
        self.open()
        _visible(self.page, f'[data-testid="{entry}"]').first.hover(timeout=5000)
        _visible(self.page, f'[data-testid="{choice}"]').filter(has_text=_exact(value)).first.click(timeout=5000)


class _Doubao(ModelMenu):
    trigger = '[data-testid="chat_input_action_model"]'

    def close(self):
        self.page.keyboard.press("Escape")
        self.page.mouse.move(10, 10)
        self.page.wait_for_timeout(150)

    def open(self):
        _check_cancel()
        self.close()
        _visible(self.page, self.trigger).first.click(timeout=5000)
        self.page.locator('[role="menu"][data-state="open"] [role="menuitem"]').first.wait_for(
            state="visible", timeout=5000)

    def models(self):
        current = _visible(self.page, self.trigger).first.inner_text().strip()
        self.open()
        rows = _rows(_visible(self.page, '[role="menu"][data-state="open"] [role="menuitem"]'))
        for row in rows:
            row["selected"] = row["label"] == current
        return rows

    def choose(self, model):
        self.open()
        _visible(self.page, '[role="menu"][data-state="open"] [role="menuitem"]').filter(has_text=_exact(model["id"])).first.click(timeout=5000)


class _Yuanbao(ModelMenu):
    trigger = 'button[aria-label="切换模型"]'
    model_rows = '[role="menu"][aria-label="模型列表"] [role="menuitemradio"]'
    mode_rows = '[role="menu"]:not([aria-label="模型列表"]) [role="menuitemradio"]'

    def open(self):
        _check_cancel()
        entry = _visible(self.page, 'button[aria-label="选择模型"]')
        if not entry.count():
            _visible(self.page, self.trigger).first.click(timeout=5000)
        entry.first.wait_for(state="visible", timeout=5000)

    def models(self):
        self.open()
        _visible(self.page, 'button[aria-label="选择模型"]').first.hover(timeout=5000)
        # The hover submenu is populated asynchronously. An elapsed delay does
        # not establish that the selected model has reached the DOM.
        _visible(self.page, self.model_rows + '[aria-checked="true"]').first.wait_for(
            state="visible", timeout=5000)
        return _rows(_visible(self.page, self.model_rows), "span.text-sm")

    def choose(self, model):
        rows = self.models()
        if model["id"] not in {r["id"] for r in rows}:
            raise ValueError("元宝模型已不可用")
        if any(r["id"] == model["id"] and r["selected"] for r in rows):
            return
        target = _visible(self.page, self.model_rows).filter(
            has=self.page.locator("span.text-sm", has_text=_exact(model["id"])))
        target.first.click(timeout=5000)
        self.models()
        _visible(self.page, self.model_rows + '[aria-checked="true"]').filter(
            has=self.page.locator("span.text-sm", has_text=_exact(model["id"]))).first.wait_for(
                state="visible", timeout=5000)

    def options(self, model):
        self.open()
        _visible(self.page, self.mode_rows + '[aria-checked="true"]').first.wait_for(
            state="visible", timeout=5000)
        rows = _rows(_visible(self.page, self.mode_rows),
                     "span.text-sm span.truncate")
        return [_option("mode", "回答模式", rows)] if rows else []

    def set_option(self, model, key, value):
        if key != "mode":
            return super().set_option(model, key, value)
        specs = self.options(model)
        if not specs or value not in {c["id"] for c in specs[0]["choices"]}:
            raise ValueError("元宝回答模式已不可用")
        target = _visible(self.page, self.mode_rows).filter(
            has=self.page.locator("span.truncate", has_text=_exact(value)))
        target.first.click(timeout=5000)
        self.open()
        _visible(self.page, self.mode_rows + '[aria-checked="true"]').filter(
            has=self.page.locator("span.truncate", has_text=_exact(value))).first.wait_for(
                state="visible", timeout=5000)


class _Qianwen(ModelMenu):
    trigger = 'div[type="button"][aria-haspopup="dialog"]'

    def models(self):
        self.open()
        rows = _visible(self.page, '[role="dialog"][data-state="open"] div.group.cursor-pointer')
        return rows.evaluate_all("""nodes=>nodes.map(e=>{
          const label=e.querySelector('.truncate')?.innerText.trim();
          const check=e.querySelector('[data-icon-type="qwpcicon-check"]');
          return {id:label,label,selected:!!check&&!check.classList.contains('invisible')};
        }).filter(e=>e.id)""")

    def choose(self, model):
        self.open()
        _visible(self.page, '[role="dialog"][data-state="open"] div.group.cursor-pointer').filter(
            has=self.page.locator(".truncate", has_text=_exact(model["id"]))).first.click(timeout=5000)
        self.page.wait_for_timeout(200)

    def options(self, model):
        self.close()
        entry = _visible(self.page, 'button[aria-label="快速"], button[aria-label="思考研究"]')
        if not entry.count():
            return []
        entry.first.click(timeout=5000)
        self.page.wait_for_timeout(150)
        rows = _rows(_visible(self.page, '[role="menu"] [role="menuitemcheckbox"]'), ".text-14")
        return [_option("mode", "回答模式", rows)] if rows else []

    def set_option(self, model, key, value):
        if key != "mode":
            return super().set_option(model, key, value)
        self.options(model)
        _visible(self.page, '[role="menu"] [role="menuitemcheckbox"]').filter(
            has=self.page.locator(".text-14", has_text=_exact(value))).first.click(timeout=5000)


_MENUS = {"ChatGLM": _ChatGLM, "Kimi": _Kimi, "Doubao": _Doubao,
          "Yuanbao": _Yuanbao, "Qianwen": _Qianwen}


def _menu(name, page):
    if name == "Aizex":
        from web_drivers.aizex_options import AizexOptions
        return AizexOptions(page)
    if name not in _MENUS:
        raise ValueError(f"{name} 站内模型菜单尚未适配")
    return _MENUS[name](page)


def discover_options(name, page):
    return _menu(name, page).discover()


def apply_options(name, page, selection):
    return _menu(name, page).apply(selection)
