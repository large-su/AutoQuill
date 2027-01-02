"""Discovered website capabilities and explicit per-website user selections.

Catalogs contain public model labels and option values, never login material.
Discovery and workflow validation are separate pieces of evidence.
"""
import copy
import json
from pathlib import Path
import threading
import time

from core import paths
from core.atomic_file import atomic_write_json, read_json_dict as _read

_lock = threading.RLock()


def _write(filename, value):
    Path(filename).parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(filename, value)


def _provider(name):
    from config import WEB_DRIVERS
    if name not in WEB_DRIVERS:
        raise ValueError("未知的网页版模型")


def _catalog_file():
    return paths.data("data", "web_llm_capabilities.json")


def _selection_file():
    return paths.data("config", "web_llm_preferences.json")


def get_provider_settings(name):
    _provider(name)
    with _lock:
        catalog = _read(_catalog_file()).get(name) or {
            "status": "not_checked", "checked_at": None, "models": [],
            "current": {"model": "", "options": {}},
            "changes": {"added": [], "removed": []},
            "message": "点击“刷新模型选项”查看该网站的可用模型和回答模式",
        }
        selection = _read(_selection_file()).get(name) or {"model": "", "options": {}}
        return copy.deepcopy({"provider": name, "selection": selection,
                              "catalog": catalog,
                              "validation": catalog.get("validation", {})})


def validate_selection(catalog, model, options):
    if catalog.get("status") != "ready":
        raise ValueError("请先点击“刷新模型选项”，确认网页内可用模型")
    match = next((m for m in catalog.get("models", []) if m["id"] == model), None)
    if not match:
        raise ValueError("所选模型已不可用，请刷新模型选项后重新选择")
    if match.get("selectable") is False:
        raise ValueError(match.get("unsupported_reason") or "该模型不支持当前文字工作流")
    if not isinstance(options, dict):
        raise ValueError("模型选项必须为对象")
    specs = {s["key"]: s for s in match.get("options", [])}
    for key, value in options.items():
        if key not in specs or value not in {c["id"] for c in specs[key]["choices"]}:
            raise ValueError(f"所选模型不支持选项 {key}={value}，请刷新并重新选择")
    return match


def save_provider_selection(name, model, options):
    _provider(name)
    with _lock:
        settings = get_provider_settings(name)
        spec = validate_selection(settings["catalog"], model, options)
        options = {**spec.get("defaults", {}), **options}
        validate_selection(settings["catalog"], model, options)
        selections = _read(_selection_file())
        selections[name] = {"model": model, "options": dict(options)}
        _write(_selection_file(), selections)
        return get_provider_settings(name)


def remember_catalog(name, catalog):
    _provider(name)
    with _lock:
        catalogs = _read(_catalog_file())
        previous = catalogs.get(name) or {}
        old = {m["id"] for m in previous.get("models", [])}
        new = {m["id"] for m in catalog.get("models", [])}
        def option_signature(model):
            return {g["key"]: sorted(c["id"] for c in g.get("choices", []))
                    for g in model.get("options", [])}
        old_models = {m["id"]: m for m in previous.get("models", [])}
        updated = sorted(m["id"] for m in catalog.get("models", [])
                         if m["id"] in old_models and option_signature(m) != option_signature(old_models[m["id"]]))
        catalog = copy.deepcopy(catalog)
        catalog.update(checked_at=time.time(), changes={
            "added": sorted(new - old), "removed": sorted(old - new)})
        if updated:
            catalog["changes"]["updated"] = updated
        # Validation applies to one exact model/options combination and records
        # the tested runtime version. Discovery alone never promotes it.
        catalog["validation"] = previous.get("validation", {})
        catalogs[name] = catalog
        _write(_catalog_file(), catalogs)
        return copy.deepcopy(catalog)


def refresh_capabilities(name, page):
    from web_drivers.site_options import discover_options
    from web_drivers.browser_pool import WorkflowCancelled, WebLoginRequired
    try:
        catalog = discover_options(name, page)
        if not catalog.get("models"):
            raise RuntimeError("未识别到可选择的聊天模型，网页可能已改版")
        catalog.update(status="ready", message="已从当前账号网页刷新")
    except (WorkflowCancelled, WebLoginRequired):
        raise
    except Exception as exc:
        # Preserve last known choices for diagnosis, but do not present them as
        # fresh or accept new selections on a failed refresh.
        catalog = get_provider_settings(name)["catalog"]
        catalog.update(status="error", message=f"模型选项刷新失败：{type(exc).__name__}")
    return remember_catalog(name, catalog)


def apply_selection(driver):
    from web_drivers.site_options import apply_options
    name = driver.provider_name
    # 使用同一份快照校验选择，避免菜单刷新时混用新旧目录。
    settings = get_provider_settings(name)
    selection = settings["selection"]
    if not selection.get("model"):
        return None
    validate_selection(settings["catalog"], selection["model"], selection.get("options", {}))
    return apply_options(name, driver._page_instance(), selection)


def record_validation(name, workflow, selection, result, evidence):
    """Called only by the real workflow acceptance runner, with saved evidence."""
    from core.version import VERSION
    with _lock:
        catalogs = _read(_catalog_file())
        catalog = catalogs.setdefault(name, {})
        key = json.dumps({"workflow": workflow, "selection": selection},
                         ensure_ascii=False, sort_keys=True)
        catalog.setdefault("validation", {})[key] = {
            "workflow": workflow, "selection": selection, "result": result,
            "version": VERSION, "tested_at": time.time(), "evidence": evidence,
        }
        _write(_catalog_file(), catalogs)
