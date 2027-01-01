# ============================================================
# AutoQuill 配置包 v3.1（2026-08 由顶层 config.py 迁入）
#
# 框架级通用配置。业务参数分层存放：
#   config/story.py                 故事创作域共享参数（单一事实来源）
#   config/*.json                   运行时数据（服务商注册表、模型定价等）
#   applications/zhihu_story/config.py  知乎应用层参数（re-export 兼容层）
#   applications/zhihu_story/prompts.py 知乎故事提示词
# ============================================================

import random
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

def _load_provider_config(provider_name, model_id):
    """从 config/llm_providers.json 中解析指定服务商和模型的完整配置"""
    if not _os.path.exists(_PROVIDERS_FILE):
        raise FileNotFoundError(
            f"未找到 {_PROVIDERS_FILE}！\n"
            f"请复制 config/llm_providers.example.json 为 config/llm_providers.json 并填入 API Key。"
        )
    with open(_PROVIDERS_FILE, 'r', encoding='utf-8') as f:
        providers = _json.load(f)

    for p in providers:
        if p["name"] == provider_name:
            api_key = p.get("apiKey", "")
            for m in p.get("models", []):
                if m["id"] == model_id:
                    cfg = dict(m)
                    cfg["apiKey"] = api_key
                    cfg["baseUrl"] = m.get("baseUrl", "")
                    cfg["model"] = model_id
                    cfg["provider"] = provider_name
                    cfg["extra_body"] = dict(m.get("extra_body") or {})
                    return cfg
            # 找到服务商但没匹配到模型 → 用服务商下第一个模型的 baseUrl 兜底
            first_url = p["models"][0]["baseUrl"] if p["models"] else ""
            return {
                "apiKey": api_key,
                "baseUrl": first_url,
                "model": model_id,
                "provider": provider_name,
                "extra_body": {},
            }

    raise ValueError(f"config/llm_providers.json 中未找到服务商「{provider_name}」")


# 解析故事生成模型
LLM_PROVIDER_CONFIG = _load_provider_config(LLM_PROVIDER, LLM_MODEL_ID)
LLM_API_KEY = LLM_PROVIDER_CONFIG.get("apiKey", "")
LLM_API_BASE_URL = LLM_PROVIDER_CONFIG.get("baseUrl", "")
LLM_API_MODEL = LLM_PROVIDER_CONFIG.get("model", LLM_MODEL_ID)
LLM_API_EXTRA_BODY = dict(LLM_PROVIDER_CONFIG.get("extra_body") or {})

# 解析知识库模型（可以和故事生成用不同的服务商/模型）
KB_PROVIDER_CONFIG = _load_provider_config(KB_PROVIDER, KB_MODEL_ID)
# 如果 KB 用了不同的服务商，其 key/url 通过 KB_LLM_API_KEY / KB_LLM_BASE_URL 暴露
KB_LLM_API_KEY = KB_PROVIDER_CONFIG.get("apiKey", "")
KB_LLM_BASE_URL = KB_PROVIDER_CONFIG.get("baseUrl", "")
KB_LLM_MODEL = KB_PROVIDER_CONFIG.get("model", KB_MODEL_ID)
KB_LLM_EXTRA_BODY = dict(KB_PROVIDER_CONFIG.get("extra_body") or {})

# API 请求参数
LLM_API_MAX_TOKENS = int(LLM_PROVIDER_CONFIG.get("maxOutputTokens") or 65536)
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

# ============================================================
# 运行时模型切换（Web 控制台用）
#
# 原理：llm_api 等模块在函数内 `from config import ...`，每次
# 调用都读取当前模块属性——直接重赋值 LLM_PROVIDER / LLM_MODEL_ID
# 及其派生常量即可让切换立即生效，无需重启服务。
# 选择持久化到 config/webui_model.json（已 gitignore，不入库），
# 下次启动自动恢复。
# ============================================================

_WEBUI_MODEL_FILE = _data_path("config", "webui_model.json")


def _save_webui_state(**extra):
    """持久化 Web 控制台运行时选择到 webui_model.json。

    先读旧文件再合并：模型/通道/浏览器/文风 四组字段共存，
    任何一次切换都不能覆盖掉其他字段（否则重启后丢失）。
    仅当当前 provider 真实存在于注册表时落盘——测试里用假服务商
    切换时 persist=True 会污染真实配置文件，启动恢复即炸。"""
    try:
        _load_provider_config(LLM_PROVIDER, LLM_MODEL_ID)
    except ValueError:
        return
    data = {}
    try:
        with open(_WEBUI_MODEL_FILE, encoding="utf-8") as f:
            data = _json.load(f)
    except (OSError, _json.JSONDecodeError):
        pass
    if not isinstance(data, dict):
        data = {}
    data["provider"] = LLM_PROVIDER
    data["model_id"] = LLM_MODEL_ID
    data.update(extra)
    try:
        with open(_WEBUI_MODEL_FILE, "w", encoding="utf-8") as f:
            _json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def set_runtime_model(provider=None, model_id=None, persist=True):
    """运行时切换故事生成模型（服务商 + 模型 ID），返回生效配置。

    provider / model_id 缺省则保持当前值；persist=False 不落盘。
    仅影响故事生成（LLM_*）；知识库任务（KB_*）保持独立配置。
    """
    global LLM_PROVIDER, LLM_MODEL_ID
    global LLM_PROVIDER_CONFIG, LLM_API_KEY, LLM_API_BASE_URL, LLM_API_MODEL
    global LLM_API_EXTRA_BODY, LLM_API_MAX_TOKENS

    # 先 resolve 目标再验证：无效 provider 抛 ValueError 时全局不被污染，
    # 否则测试里假服务商切换会污染真实配置、后续恢复即炸
    target_provider = provider or LLM_PROVIDER
    target_model = model_id or LLM_MODEL_ID
    cfg = _load_provider_config(target_provider, target_model)

    LLM_PROVIDER = target_provider
    LLM_MODEL_ID = target_model
    LLM_PROVIDER_CONFIG = cfg
    LLM_API_KEY = cfg.get("apiKey", "")
    LLM_API_BASE_URL = cfg.get("baseUrl", "")
    LLM_API_MODEL = cfg.get("model", LLM_MODEL_ID)
    LLM_API_EXTRA_BODY = dict(cfg.get("extra_body") or {})
    LLM_API_MAX_TOKENS = int(cfg.get("maxOutputTokens") or 65536)

    if persist:
        _save_webui_state(mode=LLM_MODE)

    return {"provider": LLM_PROVIDER, "model_id": LLM_MODEL_ID,
            "api_model": LLM_API_MODEL}


def set_runtime_mode(mode, persist=True):
    """运行时切换生成通道：api（API 调用）/ web（网页版浏览器操作）。

    LLM_MODE 在 workflows 里都是函数内动态读取，重赋值后下次生成
    立即生效；持久化到 webui_model.json（已 gitignore，不入库），
    下次启动自动恢复。
    """
    global LLM_MODE, RANDOM_WRITING_CHANNEL
    if mode not in ("api", "web", "random"):
        raise ValueError(f"未知生成通道：{mode}，可选：api / web / random")
    RANDOM_WRITING_CHANNEL = mode == "random"
    if not RANDOM_WRITING_CHANNEL:
        LLM_MODE = mode
    if persist:
        _save_webui_state(mode=LLM_MODE, random_writing_channel=RANDOM_WRITING_CHANNEL)
    return {"mode": mode}


def set_writing_strategy(strategy, persist=True):
    from core.writing_choice import STRATEGIES
    global WRITING_STRATEGY
    if strategy not in (*STRATEGIES, "random"):
        raise ValueError("未知创作策略")
    WRITING_STRATEGY = strategy
    if persist:
        _save_webui_state(writing_strategy=strategy)
    return strategy


def set_runtime_web_driver(name, persist=True):
    """运行时切换网页版大模型（Web 通道使用的浏览器驱动）。

    name 对应 WEB_DRIVERS 的键（DeepSeek / Doubao …），同时必须已在
    web_drivers 注册表中实现。切换后持久化到 webui_model.json 的
    web_driver 字段，下次启动自动恢复。
    """
    global WEB_DRIVER_NAME
    if not isinstance(name, str) or name not in WEB_DRIVERS:
        raise ValueError(
            f"未知网页版大模型：{name}，可用：{list(WEB_DRIVERS.keys())}")
    # 注册表校验放在这里（不 import web_drivers，避免 config↔web_drivers
    # 循环依赖）：WEB_DRIVERS 与注册表必须同步更新，防御性检查用惰性导入
    try:
        from web_drivers import _impl_available
        if not _impl_available(name):
            raise ValueError(
                f"网页版大模型「{name}」尚未实现驱动（web_drivers 注册表缺失）")
    except Exception as exc:
        if "尚未实现" in str(exc):
            raise
        # web_drivers 不可用（纯配置场景/测试）时只做配置层校验
        pass
    WEB_DRIVER_NAME = name
    if persist:
        _save_webui_state(web_driver=name, mode=LLM_MODE)
    return {"web_driver": WEB_DRIVER_NAME}


def set_runtime_browser_headless(headless, persist=True):
    """运行时切换浏览器无头模式（调试 False=弹前台 / 工作 True=后台）。

    get_browser() 每次任务启动时动态读取，切换后下一次任务生效
    （当前运行中的任务不受影响）；持久化到 webui_model.json。
    """
    global BROWSER_HEADLESS
    BROWSER_HEADLESS = bool(headless)
    if persist:
        _save_webui_state(headless=BROWSER_HEADLESS)
    return {"headless": BROWSER_HEADLESS}


def set_runtime_author_profile(name, persist=True):
    """运行时切换故事生成注入的作者文风（空串/None = 不注入）。

    直接重赋值 config.story.AUTHOR_PROFILE（单一事实来源）——workflow
    每次任务新建实例时函数内重新 import 读取，切换后下一任务立即生效；
    持久化到 webui_model.json（author_profile 字段），启动自动恢复。
    """
    from config import story
    story.AUTHOR_PROFILE = name or ""
    if persist:
        _save_webui_state(author_profile=story.AUTHOR_PROFILE)
    return {"author_profile": story.AUTHOR_PROFILE}


def set_runtime_question_source(source, persist=True):
    """运行时切换选题来源：recommend（推荐话题）/ invited（邀请回答）
    / custom（自选问题，配 CUSTOM_QUESTION_URL）。

    重赋值 config.story.QUESTION_SOURCE——workflow 每次选题时函数内
    重新读取，切换后下一任务立即生效；持久化到 webui_model.json。
    """
    from config import story
    if source not in ("recommend", "invited", "custom"):
        raise ValueError(
            f"未知选题来源：{source}，可选：recommend / invited / custom")
    story.QUESTION_SOURCE = source
    if persist:
        _save_webui_state(question_source=source)
    return {"question_source": story.QUESTION_SOURCE}


def set_runtime_custom_question_url(url, persist=True):
    """运行时更新自选问题链接（custom 选题来源用）。"""
    from config import story
    story.CUSTOM_QUESTION_URL = (url or "").strip()
    if persist:
        _save_webui_state(
            custom_question_url=story.CUSTOM_QUESTION_URL)
    return {"custom_question_url": story.CUSTOM_QUESTION_URL}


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


def _apply_webui_model_override():
    """启动时恢复 Web 控制台上次选择的模型与生成通道（若存在且仍有效）。"""
    try:
        if not _os.path.exists(_WEBUI_MODEL_FILE):
            return
        with open(_WEBUI_MODEL_FILE, "r", encoding="utf-8") as f:
            data = _json.load(f)
        provider, model_id = data.get("provider"), data.get("model_id")
        if provider and model_id:
            set_runtime_model(provider, model_id, persist=False)
        mode = data.get("mode")
        if mode in ("api", "web"):
            set_runtime_mode(mode, persist=False)
        if data.get("random_writing_channel") is True:
            set_runtime_mode("random", persist=False)
        if isinstance(data.get("writing_strategy"), str):
            try:
                set_writing_strategy(data["writing_strategy"], persist=False)
            except ValueError:
                pass
        headless = data.get("headless")
        if isinstance(headless, bool):
            set_runtime_browser_headless(headless, persist=False)
        if "author_profile" in data:
            name = data["author_profile"]
            # 具体作者签名文件已不存在（如换了电脑/清了数据）→ 回退内置通用文风
            if name and name != "通用":
                safe = "".join(
                    "_" if c in '\\/:*?"<>|' else c for c in name)
                if not _os.path.exists(
                        _data_path("data", "authors", f"{safe}.json")):
                    import logging as _logging
                    _logging.getLogger("config").warning(
                        "文风「%s」签名不存在，回退为「通用」", name)
                    name = "通用"
            set_runtime_author_profile(name, persist=False)
        web_driver = data.get("web_driver")
        if web_driver:
            try:
                set_runtime_web_driver(web_driver, persist=False)
            except ValueError:
                pass  # 该驱动已下线/未实现 → 保持默认
        question_source = data.get("question_source")
        if question_source in ("recommend", "invited", "custom"):
            set_runtime_question_source(question_source, persist=False)
        if "custom_question_url" in data:
            set_runtime_custom_question_url(
                data["custom_question_url"], persist=False)
        tunables = data.get("story_tunables")
        if isinstance(tunables, dict):
            from config import story as _story
            choices = {
                "PUBLISH_DRAFT_ORDER": ("newest_first", "oldest_first"),
                "STORY_QUALITY_GATE_MODE": ("polish_and_shadow", "strict_enforce"),
            }
            for k, v in tunables.items():
                if k in choices:
                    if isinstance(v, str) and v.strip() in choices[k]:
                        setattr(_story, k, v.strip())
                elif hasattr(_story, k) and isinstance(v, int):
                    setattr(_story, k, v)
    except Exception:
        pass  # 配置损坏/服务商被移除 → 保持默认


if _runtime_overrides_enabled():
    _apply_webui_model_override()
