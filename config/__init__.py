"""全局设置及兼容旧版的运行时接口。故事规则在 config.story，服务商和个人偏好保存在用户目录。"""

from contextlib import contextmanager as _contextmanager
from contextvars import ContextVar as _ContextVar
from dataclasses import dataclass as _dataclass
import random
import logging as _logging
from threading import RLock as _RLock
from core.atomic_file import atomic_write_json as _write_json, read_json_dict as _read_settings
from core.file_lock import exclusive_file_lock as _file_lock
import time

# ============================================================
# LLM 调用模式（框架级——决定走 API 还是浏览器）
# ============================================================

# "api" = API 直接调用（付费，快）
# "web" = 浏览器操作网页版（免费但慢）——默认通道：新用户零成本起步，
# 首启引导让用户选择并配置对应信息；已配置 API 的老用户不受影响
# （运行时状态 webui_model.json 覆盖此默认值）
LLM_MODE = "web"
# Keep a concrete route for setup, comments and older versions. Random applies to writing only.
RANDOM_WRITING_CHANNEL = False
WRITING_STRATEGY = "v730"

# 浏览器是否无头运行（调试/工作模式）
# False = 弹到前台（默认，调试可观察；同账号下可见生成过程）
# True  = 无头后台运行（工作模式，不打扰电脑其他工作）
# 运行时可用 set_runtime_browser_headless() 切换，下次任务启动生效
BROWSER_HEADLESS = False

# ============================================================
# LLM API 配置
# ============================================================

# 模型服务商注册表
# 所有 API Key、模型列表、地址等集中管理在 config/llm_providers.json 中
# 首次使用请复制 config/llm_providers.example.json → config/llm_providers.json 并填入你的 Key
#
# 切换模型只需修改下面两行，无需改动其他代码：

LLM_PROVIDER = "DeepSeek"          # 故事生成用的服务商名称（对应 JSON 中的 name）
LLM_MODEL_ID = "deepseek-v4-pro"    # 故事生成用的模型 ID
KB_PROVIDER  = "DeepSeek"          # 知识库任务用的服务商（配方提炼、题材分类、评分等）
# ★ 曾用 deepseek-v4-flash：该模型是推理模型，reasoning_content 会吃光
# 全部输出预算（max_tokens 2700 → reasoning 2700，content 恒为空），
# 配方提炼 0/1 双失败。thinking=false 等参数实测无效，改回 pro 才能
# 完整输出配方 JSON（长文本生成任务与 flash 的推理行为不兼容）
KB_MODEL_ID  = "deepseek-v4-pro"    # 知识库/评分模型，正文同用 pro

# --- 以下为自动加载逻辑，一般无需修改 ---
import json as _json, os as _os

from core.paths import data as _data_path

_PROVIDERS_FILE = _data_path("config", "llm_providers.json")

_SETTINGS_LOCK = _RLock()


def _providers():
    try:
        with open(_PROVIDERS_FILE, encoding="utf-8-sig") as stream:
            entries = _json.load(stream)
    except FileNotFoundError:
        raise FileNotFoundError("未找到 llm_providers.json，请从配置示例复制后填写 API Key。") from None
    if not isinstance(entries, list) or not all(
            isinstance(p, dict) and isinstance(p.get("name"), str)
            and isinstance(p.get("models", []), list)
            and all(isinstance(m, dict) and isinstance(m.get("id"), str) for m in p.get("models", []))
            for p in entries):
        raise ValueError("llm_providers.json 的服务商或模型列表格式不正确")
    return entries


def _provider(entries, name):
    for provider in entries:
        if provider["name"] == name:
            return provider
    raise ValueError(f"llm_providers.json 中未找到服务商「{name}」")


def model_options():
    """供工作台展示的最小字段，密钥、地址和请求体均不离开配置层。"""
    with _SETTINGS_LOCK:
        return {
            "current": {"provider": LLM_PROVIDER, "model_id": LLM_MODEL_ID},
            "providers": [{"name": p["name"], "models": [{"id": m["id"]} for m in p.get("models", [])]}
                          for p in _providers()],
        }


def _resolve(provider, model_id):
    models = provider.get("models", [])
    # 沿用手工填写的模型 ID。没有该型号的附加参数时，仅借用同一服务商的地址。
    model = next((m for m in models if m["id"] == model_id), None)
    data = dict(model) if model else {"baseUrl": models[0].get("baseUrl", "") if models else ""}
    try:
        extra = dict(data.get("extra_body") or {})
        if data.get("maxOutputTokens"):
            data["maxOutputTokens"] = int(data["maxOutputTokens"])
    except (ValueError, TypeError, OverflowError):
        raise ValueError("模型的输出上限或附加参数格式不正确") from None
    return dict(data, apiKey=provider.get("apiKey", ""), baseUrl=data.get("baseUrl", ""),
                provider=provider["name"], model=model_id, extra_body=extra)


def _load_provider_config(provider_name, model_id):
    return _resolve(_provider(_providers(), provider_name), model_id)


def _use_model(cfg):
    global LLM_PROVIDER, LLM_MODEL_ID, LLM_PROVIDER_CONFIG, LLM_API_MAX_TOKENS
    global LLM_API_KEY, LLM_API_BASE_URL, LLM_API_MODEL, LLM_API_EXTRA_BODY
    limit = cfg.get("maxOutputTokens") or 65536
    LLM_PROVIDER, LLM_MODEL_ID, LLM_PROVIDER_CONFIG = cfg["provider"], cfg["model"], cfg
    LLM_API_KEY, LLM_API_BASE_URL = cfg.get("apiKey", ""), cfg.get("baseUrl", "")
    LLM_API_MODEL = LLM_MODEL_ID
    LLM_API_EXTRA_BODY, LLM_API_MAX_TOKENS = dict(cfg.get("extra_body") or {}), limit
    return {"provider": LLM_PROVIDER, "model_id": LLM_MODEL_ID, "api_model": LLM_API_MODEL}


def set_runtime_model(provider=None, model_id=None, persist=True):
    """完整解析后切换模型，不隐式切换知识库服务商。"""
    with _SETTINGS_LOCK:
        cfg = _load_provider_config(provider or LLM_PROVIDER, model_id or LLM_MODEL_ID)
        if persist:
            _save_webui_state(provider=cfg["provider"], model_id=cfg["model"], mode=LLM_MODE)
        return _use_model(cfg)


def _use_knowledge(cfg):
    global KB_PROVIDER_CONFIG, KB_LLM_API_KEY, KB_LLM_BASE_URL, KB_LLM_MODEL, KB_LLM_EXTRA_BODY
    KB_PROVIDER_CONFIG = cfg
    KB_LLM_API_KEY, KB_LLM_BASE_URL = cfg.get("apiKey", ""), cfg.get("baseUrl", "")
    KB_LLM_MODEL = cfg.get("model", KB_MODEL_ID)
    KB_LLM_EXTRA_BODY = dict(cfg.get("extra_body") or {})


def set_provider_key(name, key):
    """首次配置和换密钥共用。验证完成后落盘，同一服务商下的写作和审稿同时生效。"""
    if not key.strip():
        raise ValueError("API Key 不能为空")
    with _SETTINGS_LOCK, _file_lock(str(_PROVIDERS_FILE) + ".lock"):
        entries = _providers()
        provider = _provider(entries, name)
        old_provider = provider.copy()
        provider["apiKey"] = key.strip()
        models = provider.get("models") or []
        if not models:
            raise ValueError("服务商未配置可用模型")
        model = LLM_MODEL_ID if LLM_PROVIDER == name else models[0]["id"]
        primary = _resolve(provider, model)
        knowledge = _resolve(provider, KB_MODEL_ID) if name == KB_PROVIDER else None
        _write_json(_PROVIDERS_FILE, entries)
        try:
            _save_webui_state(provider=name, model_id=model, mode=LLM_MODE)
        except SettingsSaveError:
            # 未能持久化模型选择，撤销本次密钥改动。运行中的任务仍持原凭据。
            provider.clear()
            provider.update(old_provider)
            _write_json(_PROVIDERS_FILE, entries)
            raise
        if knowledge:
            _use_knowledge(knowledge)
        return _use_model(primary)


@_dataclass(frozen=True, repr=False)
class ApiProfile:
    provider: str
    key: str
    base_url: str
    model: str
    extra: dict
    max_tokens: int


_ACTIVE_API = _ContextVar("autoquill_model", default=None)


def _profiles():
    active = _ACTIVE_API.get()
    if active is not None:
        return active
    with _SETTINGS_LOCK:
        return (ApiProfile(LLM_PROVIDER, LLM_API_KEY, LLM_API_BASE_URL, LLM_API_MODEL,
                           dict(LLM_API_EXTRA_BODY or {}), LLM_API_MAX_TOKENS),
                ApiProfile(KB_PROVIDER, KB_LLM_API_KEY, KB_LLM_BASE_URL, KB_LLM_MODEL,
                           dict(KB_LLM_EXTRA_BODY or {}), 0))


def api_profile(*, knowledge=False):
    primary, auxiliary = _profiles()
    return auxiliary if knowledge else primary


def api_settings(*, knowledge=False):
    profile = api_profile(knowledge=knowledge)
    return profile.key, profile.base_url, profile.model, dict(profile.extra)


@_contextmanager
def api_session():
    """同一次任务冻结正文、审稿和署名的模型及凭据，不在网络请求期间占用设置锁。"""
    profiles = _profiles()
    token = _ACTIVE_API.set(profiles)
    try:
        yield profiles[0]
    finally:
        _ACTIVE_API.reset(token)


def _startup_provider(provider, model):
    try:
        return _load_provider_config(provider, model)
    except (ValueError, TypeError, KeyError):
        _logging.getLogger("config").warning("服务商配置不可用，已保留原文件，暂不启用该 API")
        return {"provider": provider, "model": model}


_use_model(_startup_provider(LLM_PROVIDER, LLM_MODEL_ID))
_use_knowledge(_startup_provider(KB_PROVIDER, KB_MODEL_ID))


LLM_API_TEMPERATURE = 0.9      # 温度：越高越有创意（0.0-2.0）
LLM_API_TIMEOUT = 300          # 兼容旧配置；流式请求主要使用下面两个超时
LLM_API_CONNECT_TIMEOUT = 20   # API 建连超时
LLM_API_STREAM_READ_TIMEOUT = 60  # Socket 读超时；服务端心跳会重置该计时
LLM_API_STREAM_FIRST_TOKEN_TIMEOUT = 45  # 建立流式响应后，45 秒未收到正文 token 则失败
LLM_API_STREAM_IDLE_TIMEOUT = 60  # 已开始生成后，连续 60 秒无正文 token 则失败
LLM_API_FREQUENCY_PENALTY = 0.5  # 频率惩罚：同一篇内已出现多次的词再出现概率降低（减少复读句式/AI味）
LLM_API_PRESENCE_PENALTY = 0.4  # 存在惩罚：已出现过的词后续一律降低概率（鼓励换新词新表达）

# ============================================================
# Web LLM 驱动配置
# ============================================================
# 切换网站只需改 WEB_DRIVER_NAME，新增网站在 WEB_DRIVERS 中添加条目

WEB_DRIVER_NAME = "Doubao"         # 当前使用的 Web 驱动；已有持久化选择会在启动时恢复

WEB_DRIVERS = {
    # DeepSeek 条目为 DOM 驱动（web_drivers/deepseek.py）使用；
    # 旧 OCR 参数（copy_icon 等）已随重写移除，并行参数为 DOM 版
    "DeepSeek": {
        "url": "https://chat.deepseek.com/",
        "label": "DeepSeek",
        "description": "推理、提纲与中文写作",
        # 2026-09 官网改版：取消「快速/专家/识图」三大模式，只留
        # 「深度思考 / 智能搜索」两个开关，且默认状态即账号上次的选择。
        # 用户未保存站内选择时保持网页当前状态；能力检查读取实际模型菜单。
        # 生成完成检测
        "poll_interval": 4,        # 轮询间隔（秒）
        "stable_count": 2,         # 文本长度连续 N 轮不变 → 完成
        "max_wait": 600,           # 单次生成最长等待（秒）
        # 单页低风控纪律（v6.6）：网页端全提供商强制单页串行，禁止同账号多开标签并发
        "parallel_tabs": 1,
        "consecutive_fail_threshold": 2,
        "scan_interval": 2,
    },
    # 豆包网页版：模型与模式由能力检查发现，按网站分别保存用户选择。
    "Doubao": {
        "url": "https://www.doubao.com/chat/",
        "label": "豆包",
        "description": "日常中文写作与改写",
        # 生成完成检测（与 DeepSeek 同构，先按通用参数，实测后按需调整）
        "poll_interval": 4,
        "stable_count": 2,
        "max_wait": 600,
        # 豆包网页版并行上限未知，保守起见先串行（1 个页面）
        "parallel_tabs": 1,
        "consecutive_fail_threshold": 2,
        "scan_interval": 2,
    },
    "Kimi": {
        "url": "https://www.kimi.com/",
        "label": "Kimi",
        "description": "长材料阅读、整理与写作",
        "poll_interval": 2, "stable_count": 2, "max_wait": 600,
        "parallel_tabs": 1, "consecutive_fail_threshold": 2, "scan_interval": 2,
    },
    "Qianwen": {
        "url": "https://www.qianwen.com/",
        "label": "千问",
        "description": "通用写作、改写与资料整理",
        "poll_interval": 2, "stable_count": 2, "max_wait": 600,
        "parallel_tabs": 1, "consecutive_fail_threshold": 2, "scan_interval": 2,
    },
    "Yuanbao": {
        "url": "https://yuanbao.tencent.com/chat/naQivTmsDa",
        "label": "元宝",
        "description": "中文问答与资料辅助写作",
        "poll_interval": 2, "stable_count": 2, "max_wait": 600,
        "parallel_tabs": 1, "consecutive_fail_threshold": 2, "scan_interval": 2,
    },
    "ChatGLM": {
        "url": "https://chatglm.cn/",
        "label": "智谱清言",
        "description": "提纲、文案与结构化写作",
        "poll_interval": 2, "stable_count": 2, "max_wait": 600,
        "parallel_tabs": 1, "consecutive_fail_threshold": 2, "scan_interval": 2,
    },
    "Aizex": {
        "url": "https://aizex.net/plusPool",
        "label": "Aizex 中转站", "description": "中转站积分模型，先登录并一键使用",
        "poll_interval": 2, "stable_count": 2, "max_wait": 900,
        "parallel_tabs": 1, "consecutive_fail_threshold": 2, "scan_interval": 2,
    },
}

# ============================================================
# 各环节等待时间（秒）—— 通用操作
# ============================================================

# --- 轮次间 ---
WAIT_BETWEEN_CYCLES = (1.5, 3)

# ============================================================
# 辅助函数
# ============================================================

def random_delay(delay_range):
    if isinstance(delay_range, (int, float)):
        time.sleep(delay_range)
        return delay_range
    delay = random.uniform(delay_range[0], delay_range[1])
    time.sleep(delay)
    return delay

_WEBUI_MODEL_FILE = _data_path("config", "webui_model.json")


_TUNABLE_KEYS = {
    "MAX_TOPIC_RETRY": (int, 0, 10),
    "MIN_ANSWER_LENGTH": (int, 100, 5000),
    "MATERIAL_MIN_LIKES": (int, 0, 100000),
    "STORY_GENERATE_MAX_ATTEMPTS": (int, 1, 10),
    "CLEAN_MAX_GEN_ATTEMPTS": (int, 1, 10),
    "STORY_EDITOR_ENABLE": (bool, 0, 1),
}
_TUNABLE_CHOICES = {
    "PUBLISH_DRAFT_ORDER": ("newest_first", "oldest_first"),
    "STORY_QUALITY_GATE_MODE": ("polish_and_shadow", "strict_enforce"),
}


class SettingsSaveError(RuntimeError):
    """设置未保存，调用方不得把内存中的新值当作已生效。"""


def _save_webui_state(**changes):
    """只更新这次选择的字段。保留其他版本字段、并行设置和手工选项。"""
    try:
        with _SETTINGS_LOCK, _file_lock(str(_WEBUI_MODEL_FILE) + ".lock"):
            saved = _read_settings(_WEBUI_MODEL_FILE, strict=True)
            tunables = saved.get("story_tunables")
            if isinstance(tunables, dict) and "story_tunables" in changes:
                changes["story_tunables"] = {**tunables, **changes["story_tunables"]}
            saved.setdefault("provider", LLM_PROVIDER)
            saved.setdefault("model_id", LLM_MODEL_ID)
            saved.update(changes)
            _write_json(_WEBUI_MODEL_FILE, saved)
    except (OSError, ValueError) as exc:
        raise SettingsSaveError("设置未保存，请检查本地配置文件格式和写入权限。") from exc


def set_story_tunable(key, value):
    """只允许设置界面公开的参数。历史版本的其他选项仍可从本机配置恢复。"""
    from config import story
    if key not in _TUNABLE_KEYS:
        raise ValueError(f"不可修改的参数：{key}")
    typ, lo, hi = _TUNABLE_KEYS[key]
    value = typ(max(lo, min(hi, value)))
    with _SETTINGS_LOCK:
        _save_webui_state(story_tunables={key: value})
        setattr(story, key, value)
    return value


def set_runtime_mode(mode, persist=True):
    """随机仅作用于写作。其他操作继续使用最近一次指定的实际通道。"""
    global LLM_MODE, RANDOM_WRITING_CHANNEL
    if mode not in ("api", "web", "random"):
        raise ValueError(f"未知生成通道：{mode}，可选：api / web / random")
    with _SETTINGS_LOCK:
        mixed = mode == "random"
        actual = LLM_MODE if mixed else mode
        if persist:
            _save_webui_state(mode=actual, random_writing_channel=mixed)
        LLM_MODE, RANDOM_WRITING_CHANNEL = actual, mixed
    return {"mode": mode}


def set_writing_strategy(strategy, persist=True):
    from core.writing_choice import STRATEGIES
    global WRITING_STRATEGY
    if strategy not in (*STRATEGIES, "random"):
        raise ValueError("未知创作策略")
    with _SETTINGS_LOCK:
        if persist:
            _save_webui_state(writing_strategy=strategy)
        WRITING_STRATEGY = strategy
    return strategy


def set_runtime_web_driver(name, persist=True):
    from web_drivers import _impl_available
    global WEB_DRIVER_NAME
    if not isinstance(name, str) or name not in WEB_DRIVERS:
        raise ValueError(f"未知网页版大模型：{name}，可用：{list(WEB_DRIVERS)}")
    if not _impl_available(name):
        raise ValueError(f"网页版大模型「{name}」尚未实现驱动")
    with _SETTINGS_LOCK:
        if persist:
            _save_webui_state(web_driver=name)
        WEB_DRIVER_NAME = name
    return {"web_driver": name}


def set_runtime_browser_headless(headless, persist=True):
    global BROWSER_HEADLESS
    with _SETTINGS_LOCK:
        if persist:
            _save_webui_state(headless=bool(headless))
        BROWSER_HEADLESS = bool(headless)
        return {"headless": BROWSER_HEADLESS}


def set_runtime_author_profile(name, persist=True):
    from config import story
    with _SETTINGS_LOCK:
        if persist:
            _save_webui_state(author_profile=name or "")
        story.AUTHOR_PROFILE = name or ""
        return {"author_profile": story.AUTHOR_PROFILE}


def set_runtime_question_source(source, persist=True, *, custom_url=None):
    """来源和对应的自选问题一起保存，单独切换来源时保留原链接。"""
    from config import story
    if source not in ("recommend", "invited", "custom"):
        raise ValueError(f"未知选题来源：{source}，可选：recommend / invited / custom")
    changes = {"question_source": source}
    if source == "custom" and custom_url is not None:
        changes["custom_question_url"] = custom_url.strip()
    with _SETTINGS_LOCK:
        if persist:
            _save_webui_state(**changes)
        if "custom_question_url" in changes:
            story.CUSTOM_QUESTION_URL = changes["custom_question_url"]
        story.QUESTION_SOURCE = source
    return changes


def set_runtime_custom_question_url(url, persist=True):
    from config import story
    with _SETTINGS_LOCK:
        value = (url or "").strip()
        if persist:
            _save_webui_state(custom_question_url=value)
        story.CUSTOM_QUESTION_URL = value
        return {"custom_question_url": value}


def _runtime_overrides_enabled():
    """是否应用本机运行时覆盖（webui_model.json）。

    测试进程（unittest discover / 单测文件）默认读出厂默认值——
    否则同一份代码在不同机器上测试基线不同（用户把 MAX_TOPIC_RETRY
    改成 8 会让 assertEqual(...,5) 挂掉）。需要模拟真实用户状态时，
    显式设环境变量 AUTOQUILL_ALLOW_RUNTIME_OVERRIDES=1 强制生效。
    """
    import sys as _sys
    if _os.environ.get("AUTOQUILL_ALLOW_RUNTIME_OVERRIDES") == "1":
        return True
    return "unittest" not in _sys.modules


def _restore_tunables(values):
    from config import story
    if not isinstance(values, dict):
        return
    for key, value in values.items():
        if key in _TUNABLE_CHOICES:
            if isinstance(value, str) and value.strip() in _TUNABLE_CHOICES[key]:
                setattr(story, key, value.strip())
        elif isinstance(value, int) and hasattr(story, key):
            # 老版本允许手动调整更多数值参数，读取时保留原值。
            setattr(story, key, value)


def _restore_author(name):
    if name and name != "通用":
        safe = "".join("_" if c in '\\/:*?"<>|' else c for c in name)
        if not _os.path.exists(_data_path("data", "authors", f"{safe}.json")):
            _logging.getLogger("config").warning("文风「%s」签名不存在，回退为「通用」", name)
            name = "通用"
    set_runtime_author_profile(name, persist=False)


def _apply_webui_model_override():
    """恢复已有选项。失效的服务商不触发其他付费通道，单项失效不丢其他偏好。"""
    data = _read_settings(_WEBUI_MODEL_FILE)
    if not data:
        return
    provider, model = data.get("provider"), data.get("model_id")
    try:
        if provider and model:
            set_runtime_model(provider, model, persist=False)
        if data.get("mode") in ("api", "web"):
            set_runtime_mode(data["mode"], persist=False)
        if data.get("random_writing_channel") is True:
            set_runtime_mode("random", persist=False)
    except (OSError, ValueError, TypeError, KeyError):
        _logging.getLogger("config").warning("保存的模型不可用，保留默认模型和通道")
    for key, apply in (
        ("writing_strategy", set_writing_strategy),
        ("web_driver", set_runtime_web_driver),
        ("question_source", set_runtime_question_source),
        ("custom_question_url", set_runtime_custom_question_url),
    ):
        if isinstance(data.get(key), str):
            try:
                apply(data[key], persist=False)
            except ValueError:
                pass
    if isinstance(data.get("headless"), bool):
        set_runtime_browser_headless(data["headless"], persist=False)
    if "author_profile" in data and isinstance(data["author_profile"], (str, type(None))):
        _restore_author(data["author_profile"])
    _restore_tunables(data.get("story_tunables"))


if _runtime_overrides_enabled():
    _apply_webui_model_override()
