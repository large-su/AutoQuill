"""Small, append-only provenance index for published stories."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import threading

from core import paths
from core.jsonl import append_row, iter_rows


_LOCK = threading.RLock()
_CHAIN_FIELDS = ("channel", "provider", "model", "options", "workflow")
_SENSITIVE_OPTION_PARTS = (
    "api_key", "apikey", "secret", "password", "passwd", "token",
    "prompt", "content", "正文", "提示词",
)


def index_path() -> Path:
    return Path(paths.data("data", "state", "story_models.jsonl"))


def _scalar(value):
    return value if value is None or isinstance(value, (str, int, float, bool)) else None


def _settings_value(settings, name):
    if isinstance(settings, dict):
        return settings.get(name)
    return getattr(settings, name, None)


def api_chain() -> dict:
    from config import api_profile
    profile = api_profile()
    return {"channel": "api", "provider": _scalar(profile.provider), "model": _scalar(profile.model)}


def web_chain(driver) -> dict:
    selection = getattr(driver, "observed_model_selection", None)
    if not isinstance(selection, dict):
        selection = {}
    return {
        "channel": "web",
        "provider": _scalar(getattr(driver, "provider_name", None)),
        "model": _scalar(selection.get("model")),
        "options": _safe_options(selection.get("options")),
    }


def chain_from_settings(settings) -> dict:
    mode = _settings_value(settings, "LLM_MODE")
    if mode == "web":
        chain = {
            "channel": "web",
            "provider": _scalar(
                _settings_value(settings, "WEB_LLM_DRIVER")
                or _settings_value(settings, "WEB_DRIVER_NAME")
            ),
            "model": None,
        }
    elif mode == "api":
        chain = {
            "channel": "api",
            "provider": _scalar(_settings_value(settings, "LLM_PROVIDER")),
            "model": _scalar(_settings_value(settings, "LLM_MODEL_ID")),
        }
    else:
        chain = {"channel": "unknown", "provider": None, "model": None}
    workflow = _scalar(_settings_value(settings, "WORKFLOW_MODE"))
    if workflow is not None:
        chain["workflow"] = workflow
    return chain


def _safe_options(options):
    if not isinstance(options, dict):
        return None
    return {str(key): value for key, value in options.items()
            if isinstance(value, (str, int, float, bool))
            and not any(part in str(key).lower() for part in _SENSITIVE_OPTION_PARTS)}


def clean_chain(chain):
    if not isinstance(chain, dict):
        return {}
    return {key: (_safe_options if key == "options" else _scalar)(chain[key])
            for key in _CHAIN_FIELDS if key in chain}


def append_publication(title, url, chain) -> bool:
    """Append publication provenance, returning False for an exact duplicate."""
    title = _scalar(title)
    url = _scalar(url)
    safe_chain = clean_chain(chain)
    path = index_path()
    with _LOCK:
        last_for_url = None
        for row in iter_rows(path):
            if row.get("url") == url:
                last_for_url = row
        if (
            last_for_url is not None
            and last_for_url.get("title") == title
            and clean_chain(last_for_url.get("chain")) == safe_chain
        ):
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "title": title,
            "url": url,
            "chain": safe_chain,
        }
        append_row(path, record, compact=True)
    return True
