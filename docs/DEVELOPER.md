# AutoQuill 开发者文档

| 项目 | 内容 |
|---|---|
| **适用版本** | v5.11.0 起 |
| **最后更新** | 2026-12-01 |
| **状态** | 活跃 |
| **说明** | 架构分层、运行方式、CLI 命令、配置参考与扩展指南 |

> 面向开发者的架构说明、运行方式、CLI 命令、配置参考与扩展指南。
> 使用者请阅读 [README.md](../README.md)。

---

## 1. 系统概览

AutoQuill 是一套以 LLM 为认知中枢、以 **Playwright DOM 通道**为浏览器交互方式的创作自动化框架。当前成熟实例：知乎故事创作自动化（作者文风蒸馏 → 双层风格注入 → 批量生成发布）。旧 OCR/坐标实现已退役，可从 Git 历史回溯。

### 1.1 四条核心原则

| 原则 | 含义 |
|---|---|
| **DOM 直连优先** | 目标环境有 DOM/接口可编程交互时直接用 Playwright 原生操作，与屏幕坐标/分辨率解绑 |
| **能力优先于流程** | 脑/眼/手是长期稳定能力，不同业务只是对这些能力的不同编排 |
| **框架优先于实例** | 任何单一业务不应反向定义框架，抽象必须能同时容纳多种场景 |
| **行动闭环优先于单次调用** | 最小闭环单元是：观察→理解→规划→执行→校验→必要时恢复 |

### 1.2 分层架构（5 层）

```
┌──────────────────────────────────────────────────┐
│  Layer 5: Applications / Scenarios               │
│  applications/zhihu_story/  (知乎故事创作实例)     │
│   ├ browser_adapter.py  DOM 通道（Playwright）    │
│   │                    + 浏览器工厂注册           │
│   ├ collector.py        作者故事采集（断点续采）   │
│   ├ author_profiler.py  作者文风蒸馏               │
│   └ prompts.py/config.py 业务 prompt 与参数        │
├──────────────────────────────────────────────────┤
│  Layer 4: Workflows (流程编排)                    │
│  workflows/zhihu.py  →  知乎专属：采集→蒸馏注入    │
│                        →生成→评分→发布            │
├──────────────────────────────────────────────────┤
│  Layer 3: Adapters (适配器)                       │
│  web_drivers/  →  Web LLM 驱动与能力适配         │
│   ├ browser_pool.py  浏览器基础设施（共享单例/     │
│   │                 取消钩子/有界交互；工厂由      │
│   │                 应用层注册，不依赖上层）       │
│   ├ base.py          WebLLMDriver 与统一生成快照   │
│   ├ capabilities.py  站内模型目录/选择/验收记录   │
│   ├ site_options.py  模型菜单及绑定参数发现/应用   │
│   └ session_ui.py    本任务会话归属与精确清理      │
│  llm_client.py → API LLM 接入，story_prompt.py    │
│                   负责文风与参考素材注入          │
├──────────────────────────────────────────────────┤
│  Layer 2: Core Capabilities (核心能力)            │
│  core/story_text.py  →  故事文本管线（清洗/断句/   │
│                          格式修复校验）            │
│  core/paths.py       →  程序/数据目录解析（安装版   │
│                          分离）                   │
│  core/version.py     →  版本号单一来源             │
│  story_* 模块        →  生成编排/prompt/评分       │
│  desktop_utils.py    →  桌面原语                  │
├──────────────────────────────────────────────────┤
│  Layer 1: Runtime (运行时)                        │
│  main.py    →  生命周期、日志、CLI 入口            │
│  config/    →  框架配置 + JSON 运行时数据          │
│  webui/     →  本地 Web 控制台（FastAPI+SSE）      │
│  tools/     →  开发期工具与打包脚本                │
└──────────────────────────────────────────────────┘
```

---

## 2. 源码运行

### 2.1 环境要求

- Windows 10/11、Python 3.10+、Microsoft Edge

### 2.2 安装依赖

```bash
pip install -r requirements.txt
python -m playwright install msedge   # 若用浏览器登录态
```

### 2.3 配置模型

```bash
cp config/llm_providers.example.json config/llm_providers.json
# 编辑 config/llm_providers.json 填入 API Key
# 在 config/__init__.py 修改 LLM_PROVIDER / LLM_MODEL_ID 切换模型
```

### 2.4 常用命令

```bash
python main.py --web                 # Web 控制台（127.0.0.1:8787，推荐）
python main.py                       # 批量模式：收集素材→生成→发布
python main.py --single              # 传统模式：逐轮生成即发布
python main.py --headless            # 浏览器无头运行（工作模式）
python main.py --test-api            # 测试 LLM API 连通性
python tools/launcher.py             # 一键启动器（源码态检查环境后拉起服务）
```

旧坐标/OCR 时代命令（`--calibrate` / `--test-ocr` / `--debug-ocr-region` / `--probe-a11y` / `--resume` / `--image-gen`）已随对应代码退役移除；目录归属与历史回溯见 [目录职责](REPOSITORY-GUIDE.md)。

调试/探测脚本（需真实浏览器与登录态，选择器改版时先用它们实测 DOM）：

```bash
python -m web_drivers.deepseek --probe   # DeepSeek 关键 selector 探测
python -m web_drivers.doubao --probe     # 豆包消息状态/卡片/生成中探测
# 逐块重建 markdown 的真机验证（合成 DOM，不登录不联网，改 walker 后跑一次）
python tools/archive/probes/probe_markdown_rebuild.py
# 历史探查脚本（选择器改版时的回归参考，已归档）：
#   tools/archive/probes/probe_stop_button.py / verify_dom_clicks.py
#   tools/archive/probes/debug_ds_modes.py
```

站点运维工具（需真实登录态，默认无头）：

```bash
# DeepSeek 历史会话审计与清理（30 天前写故事链路残留，防风控）
python tools/ds_history_cleanup.py scan            # 只读扫描 + 统计报告
python tools/ds_history_cleanup.py scan --all-content   # 旧会话全部拉内容确认
python tools/ds_history_cleanup.py delete --report data/cleanup/scan_*.json --yes
python tools/ds_history_cleanup.py smoke           # 删除链路自检（建空会话再删）
```

作者风格工具：

```bash
python tools/collect_author_pw.py [--count N]   # 批量采集作者回答
python -m applications.zhihu_story.author_profiler 作者名  # 提炼文风签名
python tools/generate_with_author.py --question "..." --author 作者名
```

知识库管理（`kb_manager.py`）：`--stats` / `--rebuild` / `--compress` / `--show [题材]` / `--ranking`

### 2.5 测试

```bash
python tests/run_all.py                  # 全量单测（514 例；自动跳过真实浏览器/登录态用例）
python -m unittest discover -s tests     # 同上但不跳过浏览器依赖用例（需本机 Edge 与登录态）
python tools/auto_test.py --quick        # 后端单测 + Python/app.js 语法自检
python tools/auto_test.py                # 再加前端 Playwright 全流程 + 服务端日志检查
```

**提交与发布检查**：按改动执行相关测试及 Python/JS 语法检查，复用仍有效的结果；大范围改动再扩大验证。发布统一走 `tools/release.py`，小更新默认跳过远程 CI。版本分级、构建和资产校验见 [发布规范](RELEASE-GUIDE.md)。

---

## 3. 目录解析（core/paths.py）

V4 起程序文件与用户数据分离：

- `PROGRAM_ROOT`：冻结态 = PyInstaller `_MEIPASS`（onedir 的 `_internal/`）；源码态 = 项目根
- `DATA_ROOT`：`AQ_DATA_DIR` 环境变量 > 冻结态 `%APPDATA%\AutoQuill` > 源码态项目根
- `program(*parts)` / `data(*parts)`：只读程序文件 / 可写用户数据
- `ensure_provider_file()`：安装态首启把 example 配置复制为 llm_providers.json（占位 key）
- `migrate_legacy_data()`：旧版（V3.x 解压目录）数据一次性迁移到 DATA_ROOT，失败不阻塞启动

原则：**只读文件走 PROGRAM_ROOT，可写文件走 DATA_ROOT**。

v5.13.0 起新增 `DATA_ROOT/data/state/story_models.jsonl`：按已发布作品追加最小模型索引，保存名称、链接、时间及生成时的渠道/型号/参数/工作模式，不保存正文、提示词或凭据。网页型号只采用站内已确认的选择；未识别时写 `null`，不采用闲置 API 配置。草稿延后发布时沿用原稿模型快照，重复回执去重。

该文件是长期业务索引，**不轮转、不按年龄或数量清理**。清理 `logs/`、`output/`、草稿/作品看板及升级迁移均保留；删除线上文章也保留原关联，供后续核验。

### 3.1 正文检查与发布边界

v5.13.0 起，`core/story_text.py` 的 `story_content_issues()` 统一检查明确的模型元内容，`ensure_story_content()` 在发现问题时抛出 `StoryContentError`。规则覆盖全文，保留正常对白和题材用词。

V6 默认关闭 `STORY_EDITOR_ENABLE` 和 `CLEAN_PARAGRAPH_AUDIT_ENABLE`，写作策略以 [WRITING-STRATEGY.md](WRITING-STRATEGY.md) 为准。`core/story_editor.py` 保留可选的全文精审，开关位于「设置 → 创作参数」，保存在 `story_tunables`。主动开启后，以当前通道复核完整稿件；网页复核使用共享浏览器内的独立驱动和页面，修稿继续使用原创作会话。复核协议无效时补审一次，仍不可用或超过 24,000 字符时留存本地并停止本篇发布。默认链路不发起此请求。

经典素材模式保留参考、配方、作者签名和独立写作开关；关闭读者契约不会恢复旧爽文硬模板。纯净模式不叠加经典的读者与技法指导。`story_prompt.build_revision_prompt()` 接收完整 `previous_story` 与具体问题，不重新注入参考和配方；仅安全完整稿的明确篇幅问题或主动开启精审后发现的实质问题，在既有次数预算内修订。污染与原创失败从头创作。默认常规与纯净预算各为两次，显式保存的旧值继续生效；批量快速并行路径共用无模型请求的必要检查，不以章节、标点或开篇形态拒稿。

`core/story_length.py` 统一解析题目中的阿拉伯数字字数区间（如 `80～120字`、`4000到5000字`），独立于精审按去空白正文字符检查，不含 Markdown 数字章节标题。其他写法尚不由该解析器保证。明确的微故事/短篇意图可越过常规 500 字通用下限，纯净模式没有这个下限。

`core/writing_sources.py` 是运行时与发布历史的写作指纹清单；新模块不存在的历史 tag 跳过对应可选路径，避免重写旧方案归属。`core/account_metrics.py` 在 `data/state/account_metrics.jsonl` 追加最小的账号关注观测，使用站点时区排序、分账号统计，不保存原始用户资料。现有反馈刷新读取官方登录账号的 `follower_count`，采集失败不将关注补零，也不丢弃有效的作品快照。演进页与 `tools/growth_report.py` 展示账号级观测；单篇新增关注仍不可核验。

v5.14.2 起，反馈刷新幂等判断、观测日期解析和演进报表默认“今天”统一使用 `core.release_windows.ZH_TZ`（UTC+8）。带偏移时间先转换再取日期；不依赖运行主机时区，避免业务日跨日后重复刷新或把已归档观测当成未来数据排除。

- 经典与批量生成的格式检查将非故事内容视为硬否决并计零分，合格重写稿可以正常替换；纯净模式在原创审核之前独立检查并反馈原因，关闭原创审核不关闭正文检查。
- `browser_write.publish_story()` 在接触编辑器、清除旧草稿之前检查传入正文。
- `browser_write.publish_draft()` 在首次公开发布动作之前读取服务端当前完整 HTML，由 `browser_utils.story_html_to_text()` 按段落还原文本后检查。读取失败、空正文或内容被拒时返回确定的未发布结果，保留草稿并摘除回执监听；不进入“可能已经发布”的核对分支。演练仍不点击发布。

---

## 4. 首启引导（webui）

安装版首次打开控制台会弹出三步引导（Edge → API Key → 知乎登录）：

| 端点 | 说明 |
|---|---|
| `GET /api/setup/status` | 引导状态：`edge_ok` / `llm_configured` / `zhihu_logged_in` / `web_llm_logged_in` / `setup_needed` |
| `POST /api/setup/apikey` | 写入服务商 API Key（DATA_ROOT 的 llm_providers.json）并立即生效 |
| `POST /api/setup/test-api` | 实测当前配置的 API 连接（返回 ok + 服务端回复） |
| `POST /api/setup/zhihu-login` | 后台线程拉起可见 Edge 登录知乎（前端轮询 status 收尾） |
| `POST /api/setup/web-login` | 后台线程拉起可见 Edge 登录当前网页版大模型（前端轮询 status 收尾） |
| `GET /api/web-preferences` | 读取站点能力目录、当前站内模型/参数和验收记录 |
| `POST /api/web-preferences` | 校验并保存指定站点的模型与参数选择 |

知乎登录逻辑抽为 `browser_adapter.login_zhihu_flow()`（CLI `--login` 与引导共用）；DeepSeek 网页版登录/判定在 `web_drivers/deepseek.web_llm_logged_in()` / `login_deepseek_web_flow()`（随驱动下沉 Layer 3，经 browser_pool 工厂创建独立实例）。

DeepSeek 检查只在聊天界面已就绪时返回成功，在明确登录页返回未登录。浏览器或网络异常以 `WebLoginCheckError` 表示，运行前检测不会因此要求重新登录；`setup/status` 的 `web_llm_check_error` 提供暂时无法检测的提示，与按驱动保存的最近明确登录结果分开。异常缓存 3 秒，正常缓存 15 秒，均从检测结束计时。

v5.9.2 起，登录检查解析 `localStorage.userToken` 的 JSON 内 `value`，空值不能确认登录成功。运行中遇登录页，或 `deepseek_auth.DeepSeekAuthObserver` 捕获本站 API 的 HTTP 401 / 认证码 40002、40003，驱动抛出 `WebLoginRequired`。筛选、生成和批量链路透传到 `TaskRunner`，显示登录引导并使自动化暂停；不进入 API 降级或继续发布。观察器只读取已下载完的 JSON 响应，不读取 SSE 流，日志仅保存静态接口路径与数字错误码；不保存请求头、令牌和响应正文。网络错误、403、429、5xx 本身不作为登录失效依据。

`SessionMixin` 对登录态快照采用同目录原子替换；损坏快照只记录警告并继续使用持久化 profile。启动失败会关闭上下文和驱动后释放租约，不保存失败状态。Windows 残留清理仅匹配完整 profile 参数，并对每个 PID 显式传入 `/PID`；清理失败日志不能当作锁已释放。

---

## 5. 打包与发布

### 5.1 PyInstaller 打包

```bash
python -m PyInstaller installer/AutoQuill.spec --noconfirm
# 产物：dist/AutoQuill/（onedir：AutoQuill.exe + _internal/）
```

spec 要点：

- datas：前端静态文件、示例配置、只读资源及独立更新宿主；完整清单以 `installer/AutoQuill.spec` 为准。
- **排除**：`llm_providers.json`（真实 key）、`browser_state.json`（登录态）、`webui_model.json`、`data/`
- hiddenimports：uvicorn 全部动态 import 子模块
- 入口 `tools/launcher.py`：冻结态 `sys.executable --service` 自拉起服务进程

冒烟：`AQ_DATA_DIR=$(mktemp -d)` 启动 dist 中的 exe，验证 /api/status 与 example 引导复制。

### 5.2 安装包

```bash
ISCC installer/AutoQuill.iss    # 需要 Inno Setup 6（winget install JRSoftware.InnoSetup）
# 产物：release/AutoQuill-Setup-<VERSION>.exe
```

设计约束：`PrivilegesRequired=lowest` 用户目录安装；卸载**不删** `%APPDATA%\AutoQuill`（用户数据）。

### 5.3 版本号

`core/version.py` 的 `VERSION` 是单一事实来源（banner / webui / README / iss / git tag 均引用）。

---

## 6. 核心概念

### 6.1 双脑模式

| 模式 | 说明 | 适用场景 |
|---|---|---|
| **API** (`LLM_MODE = "api"`) | 直接调用 LLM API，快速稳定 | 日常批量生成 |
| **Web** (`LLM_MODE = "web"`) | 通过浏览器操作网页版大模型 | 按网站额度使用、API 不可用时 |

网页版通道支持多个站点驱动（`config.WEB_DRIVERS` 注册表），控制台先切换网站，再选择该网站能力检查发现的模型和参数。登录态、能力目录、选择、会话归属和验证记录都按驱动名隔离。能力发现不等于经典模式验收。

### 6.2 工作流生命周期

`WorkflowBase` 定义标准流水线：`选题 → 提取内容 → 提炼配方 → 生成故事 → 评分筛选 → 发布`。

自动化开启打卡与回复任务时，首次读取参考故事后先检查自有故事评论。成功检查的结果保存在当日快照中，同日重启和独立回复作业复用结果；读取或模型判断异常允许重试。没有合适回复对象、生成或发送未成功时，在已读取的参考故事下尝试补评论；失败保留欠项，后续故事继续尝试，真实发送后当天不再补做。演练不记评论达成。晚间巡检同时核对关注、赞同与评论，欠项继续在时段内补位并如实报告；有效巡检发现欠项不触发连续技术失败熔断。

- **选题**：创作中心推荐页（`/creator/featured-question/recommend`）解析候选，按互动评分自动排序，关键词白名单强制生效
- **提取**：DOM 读取首答全文与互动数据；「撤销删除」检测走 DOM
- **发布**：富文本粘贴（md→HTML + Ctrl+V，Draft.js 落盘格式）；成功判定轮询服务端草稿 API（可验证）

### 6.3 作者风格链路

```
采集（collector.py，断点续采）→ 提炼（author_profiler.py，统计+LLM 剖析）
  → 双层注入（story_prompt.build_story_prompt：通用层 + 作者层）
```

样本权重 = log1p(点赞数) × 新鲜度衰减（90 天 1.0 → 730 天 0.3）。

### 6.4 Web 控制台结构

- `webui/server.py`：FastAPI 单进程（127.0.0.1:8787，Host/Origin 白名单防跨站盲打）。TaskRunner 绑定本次运行的 watchdog；网页驱动通过 `browser_pool.generation_activity_scope` 报告健康轮询和实际生成推进，避免把正常网页检查的日志静默误判为卡死，驱动自身 `max_wait` 仍是生成期限。取消检查由任务线程通过 `cancellation_scope` 注册。
- `webui/log_capture.py`：root logger 捕获 + 里程碑解析 → SSE 事件
- `webui/static/index.html`：单页控制台（运行控制 / 配置速览 / 实时日志 / 结果卡片 / 首启引导）

### 6.5 自动化故障恢复（v5.4.1 起）

- 写作超时保留 `timeout` 原因，用户停止标为 `stopped`；执行器等待 `worker_alive=false`，确保会话删除与浏览器释放完成后再派下一项。未成功的写作不记完成配额。
- 每个自动化作业使用自己的取消上下文；停止只中断当前作业，并允许有界清理。正常完成的回执优先，不因最后一刻停止而丢失已完成结果。
- 同类技术失败连续三次后，冷却状态写入当天排班，60 分钟内只阻止该类任务；用户计划中的开关、配额不变。重启保留剩余冷却，到期后在有效时段内重试，次日重新排班。手动开始/继续或指定立即执行可解除冷却。
- 登录失效等必须人工处理的问题仍暂停并说明原因。发布等有副作用任务不会仅因遗留 `running` 状态就自动重放；只读反馈采集沿用同一任务键确认结果。
- 排查安装版时读取 `%APPDATA%/AutoQuill/logs/` 与 `data/state/automation/`，不要只看源码目录日志。旧版已经关闭的任务开关需依据用户意图或事故证据恢复，不批量开启所有任务。

### 6.6 自动化执行与状态写入

- `automation/planner.py` 决定何时运行，`automation/executor.py` 将计划任务交给工作流或浏览器操作。Web 控制台与定时撰写共用 `TaskRunner`。经典和纯净模式在工作流记录当轮失败原因，由运行器写入任务状态和台账。
- 排班、线上进度和打卡快照通过 `core/atomic_file.py` 写入。状态查询从快照与回复台账计算展示结果。实际任务负责更新打卡快照。
- 打卡巡检和评论回复复用 `read_current_checkin_tasks()`。创作中心返回候选活动入口，读取活动标识及任务后更新缓存，换期时无需在代码中更新活动编号。

---

## 7. 配置参考

### 网页生成约束（v5.11.0）

所有站点共享 `poll_generation()` 活动快照；watchdog 只依据生成活动推进判定健康，完成前不得读取旧答或未完成答。目录按站点持久化，同名模型用完整路径 ID 区分；图片和 DeepResearch 项的 `selectable=false` 不进入标准文字 workflow。验证码、平台 busy 和受限账号必须透传为可处理状态。

Aizex 的登录顺序是中转站登录 → “一键使用”授权 → 动态聊天站。授权后的地址只在同一浏览器 context 内复用，不落盘为下次入口；每个 driver 持有独立聊天页面。模型路径 ID 区分跨组同名模型。实际验收组合见 [网页版模型与账号管理](WEB-PROVIDERS.md)，发现目录不代表所有组合已验收。千问长提示使用完整 TXT 附件，发送前验证输入完整性。显式验证码、平台拥堵和连续响应中断沿统一错误类型上传，不能伪装成评分或原创审核的回退结果。

### 框架级配置（config/__init__.py）

| 配置项 | 说明 | 默认值 |
|---|---|---|
| `LLM_MODE` | LLM 调用模式 | `"api"` |
| `LLM_PROVIDER` | 故事生成服务商 | `"DeepSeek"` |
| `LLM_MODEL_ID` | 故事生成模型 | `"deepseek-v4-pro"` |
| `KB_PROVIDER` / `KB_MODEL_ID` | 知识库任务服务商/模型 | `"DeepSeek"` / `"deepseek-v4-pro"` |
| `BROWSER_HEADLESS` | 浏览器无头模式 | `False` |
| `WEB_DRIVER_NAME` / `WEB_DRIVERS` | 网页版驱动注册表 | `"DeepSeek"` |

运行时切换（`config.set_runtime_*`）：模型 / 通道 / 浏览器模式 / 文风 / 选题来源，全部持久化到 `config/webui_model.json`（gitignored），启动自动恢复。（网页模式预设随 2026-09 官网改版取消，已整体退役。）

### 知乎专用配置（applications/zhihu_story/config.py）

`MIN_ANSWER_LENGTH`、`MAX_ANSWER_RETRIES`、`ZHIHU_RECOMMEND_URL`、`ZHIHU_INVITED_URL`、`QUESTION_SELECT_MODE`、`STORY_MATERIAL_MODE`、`MATERIAL_MIN_LIKES` 等（OCR_*/WAIT_* 常量已随 OCR 栈归档移除）。

---

## 8. 扩展指南

### 8.1 新增应用实例

```
applications/paper_review/
├── __init__.py
├── config.py        # 业务专用参数
├── prompts.py       # 专用 prompt
├── perception.py    # 页面感知
└── action.py        # 平台操作
```

### 8.2 新增工作流

```python
from workflows.base import WorkflowBase

class PaperReviewWorkflow(WorkflowBase):
    name = "paper_review"

    def select_topic(self):       ...  # 选题 → 返回 URL
    def extract_content(self):    ...  # 提取内容
    def publish(self, story, ...): ...  # 提交/发布
```

### 8.3 新增 Web LLM 驱动

```python
from web_drivers.base import MARKDOWN_REBUILD_JS, WebLLMDriver

class NewSiteDriver(WebLLMDriver):
    def new_chat(self):       ...  # 新会话（并行调度每任务一个会话）
    def setup(self):          ...  # 站点设置（多数站点已无模式可切 → 空操作）
    def input(self, prompt):  ...  # 填 prompt（DOM 语义，禁止坐标/剪贴板）
    def send(self):           ...  # 发送 + 确认真的被接收（消息条数/输入框清空）
    def wait_complete(self):  ...  # 等待完成（文本稳定 + read-back 重读 + UI 空闲）
    def read_result(self):    ...  # 读回复：必须逐块重建 markdown（见下）
```

新增驱动还必须提供站点模型菜单与绑定参数的发现/应用实现，使用 `capabilities.refresh_capabilities()` 保存目录，使用 `capabilities.apply_selection()` 在发送前再次确认网页实际选择。完成判定通过公共 `poll_generation()` 快照返回；不得让 workflow 或并行调度直接调用 DeepSeek 私有方法。真实验收使用隔离运行目录和 profile，不能用合成 DOM 或登录成功替代经典模式证据。

**两条硬约束（2026-09-19 事故后固化）**：

1. **读回复保留实际段落与标题**：用 `base.MARKDOWN_REBUILD_JS` 从站点 h1-h6 等元素重建 markdown，避免 `innerText` 丢失原稿标题。V6 已取消章节数量扣分；通用后处理不再把普通数字行猜成标题。
2. **判完成前看正文末尾**：末尾停在章节标题 = 只读到半截稿（`doubao.py` 的
   `reply_tail_is_chapter_heading`），不要判完成；超时返回 False 让上层重试。

浏览器基础设施一律走 `web_drivers/browser_pool`：共享单例 `get_browser()`（锁内懒启动）、`safe_evaluate()`（有界交互）、`set_cancel_hook()`（停止按钮）。浏览器本体（知乎域）由应用层注册工厂——`browser_pool` 自身禁止 import applications。

---

## 10. 设计债务（已记录，暂不修复）

- **业务 prompt 耦合**：`applications/zhihu_story/prompts.py` 被通用生成模块及 `core/originality.py` 的延迟审核入口引用，属于通用层对应用层的依赖。当前保留单一知乎业务的既有审核规则；扩展第二个业务实例时，应由应用层构建或注入 prompt，避免核心主动选择业务规则。本轮不改变原创审核口径。
- **workflows → applications 残留**：`workflows/zhihu.py` 的 `normalize_question_url` 从 browser_adapter 导入（纯 URL 函数，属 Layer 4 引用 Layer 5）。可后续下沉 web_drivers 或 core。
- **tools/ 探测脚本**：probe_*/debug_* 多为一次性诊断脚本，保留在仓库作为选择器改版时的回归参考。

---

## 9. 安全与注意事项

- **API Key 隔离**：真实 Key 保存在 `config/llm_providers.json`（gitignored）；example 模板只使用占位符（`sk-your-*`），提交前核对文件范围。
- **登录态等同账号凭证**：`config/browser_state.json`、`data/browser_profile/` 不入库、不打进安装包
- 修改 Web 代码前**先探测 DOM**（feedback_web_dom_first）：不臆想页面结构
- 日志在 `logs/` 按时间戳命名；Web 服务日志 `logs/webui.log`
