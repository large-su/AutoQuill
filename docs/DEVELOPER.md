# AutoQuill 开发者文档

| 项目 | 内容 |
|---|---|
| **适用版本** | v8.0.0 起 |
| **最后更新** | 2027-01-02 |
| **状态** | 活跃 |
| **说明** | 架构分层、运行方式、CLI 命令、配置参考与扩展指南 |

使用说明见 [README](../README.md)，V8 的实际变化、规模和回归范围见[重构与验证记录](V8-ARCHITECTURE.md)。

## 1. 从入口找到业务代码

```text
工作台请求 ─────────────────┐
自动排班 → scheduler → executor ├→ TaskRunner → ZhihuWorkflow → 取得候选稿 → 核验草稿
命令行 main.py ─────────────┴──────────────→ ZhihuWorkflow
自动发布 → executor → 查草稿与写作记录 → 核对当前正文 → 记录发布意图 → 平台确认
效果回看 → workflows/creator → 作品与官方快照 → core/evolution → 工作台
```

| 改动目标 | 主要入口 | 负责的决定 |
|---|---|---|
| 选题与参考回答 | `core/topic_radar.py`、`topic_selector.py`、`topic_evidence.py` | 召回、去重、候选排序及回答证据。`workflows/topic_material.py` 连接浏览器取材 |
| 决定写法与通道 | `core/writing_choice.py`、`core/llm_route.py` | 每篇选择一次。`core/story_studio.py` 和 `core/writing_strategies.py` 使用具体选择 |
| 生成与复核 | `workflows/workflow_generation.py`、`story_scoring.py` | `write_candidate` 返回正文、是否合格、本地路径、模型元数据和原因。API 由 `llm_client.py` 调用，网页请求交给 `web_drivers/` |
| 工作流 | `workflows/base.py`、`zhihu.py`、`workflow_batch.py` | 单篇、纯净、选优批次分别编排。`workflows/prompt_relay.py` 管理人工接力和版本冲突 |
| 作业协调 | `workflows/runner.py`、`browser_tasks.py` | 任务准入、停止、超时和释放资源。控制台把 `RunRejected` 转为 HTTP 错误 |
| 知乎操作 | `applications/zhihu_story/` | 页面、登录、草稿确认、公开发布与互动。`workflows/creator/` 管理草稿和作品快照、官方统计及进度核对 |
| 自动化 | `automation/model.py`、`planner.py`、`scheduler.py`、`executor.py`、`store.py` | 计划解释、时段和数量、调度、执行、回执各有归属 |
| 工作台 | `webui/server.py`、`webui/*_api.py`、`webui/api_*.py`、`webui/static/` | 解析输入、转换错误、提供页面与日志。旧版模块转发到同一运行实例 |

业务模块不需要启动 Web 服务。`workflows`、`automation` 不导入 `webui`，底层规则不导入调度器。`core` 中创作服务仍使用模型适配器，纯文本、链接与统计规则可以直接离线测试。`tests/test_v8_architecture.py` 检查依赖方向和兼容入口。

## 2. 源码运行

### 2.1 环境要求

- Windows 10/11、Python 3.11+、Microsoft Edge

### 2.2 安装依赖

在仓库根目录的 PowerShell 中运行。下文 `python` 均指此虚拟环境的解释器。

```powershell
$env:PYTHONIOENCODING = 'utf-8'
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
```

### 2.3 配置模型

首次源码运行时，若 `config/llm_providers.json` 尚不存在，从 `config/llm_providers.example.json` 复制一份。已有文件保留。启动工作台，在系统设置中选择模型、通道和写法。API 密钥只写入本机服务商配置。

### 2.4 常用命令

```bash
python main.py --web                 # Web 控制台（127.0.0.1:8787，推荐）
python main.py                       # 批量模式，选优写入草稿
python main.py --single              # 逐轮生成并写入草稿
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

### 2.5 验证

```powershell
.venv/Scripts/python.exe tests/run_all.py --isolated --ui
.venv/Scripts/python.exe tools/code_size.py v7.3.1 HEAD
```

第一条在临时副本中运行后端和 Edge 交互用例。第二条只比较 Git 中已保存的版本。日常改动按[测试手册](QA-PLAYBOOK.md)选受影响测试，构建与发布见[发布规范](RELEASE-GUIDE.md)。

## 3. 目录解析（core/paths.py）

V4 起程序文件与用户数据分离：

- `PROGRAM_ROOT`：冻结态 = PyInstaller `_MEIPASS`（onedir 的 `_internal/`）；源码态 = 项目根
- `DATA_ROOT`：`AQ_DATA_DIR` 环境变量 > 冻结态 `%APPDATA%\AutoQuill` > 源码态项目根
- `program(*parts)` / `data(*parts)`：只读程序文件 / 可写用户数据
- `ensure_provider_file()` 在安装版首次启动时补齐服务商文件。旧版真实配置优先，只有缺失时才采用示例模板
- `migrate_legacy_data()`：旧版（V3.x 解压目录）数据一次性迁移到 DATA_ROOT，失败不阻塞启动

原则：**只读文件走 PROGRAM_ROOT，可写文件走 DATA_ROOT**。

v5.13.0 起新增 `DATA_ROOT/data/state/story_models.jsonl`：按已发布作品追加最小模型索引，保存名称、链接、时间及生成时的渠道/型号/参数/工作模式，不保存正文、提示词或凭据。网页型号只采用站内已确认的选择；未识别时写 `null`，不采用闲置 API 配置。草稿延后发布时沿用原稿模型快照，重复回执去重。

该文件是长期业务索引，**不轮转、不按年龄或数量清理**。清理 `logs/`、`output/`、草稿/作品看板及升级迁移均保留；删除线上文章也保留原关联，供后续核验。

### 3.1 正文检查与发布边界

v5.13.0 起，`core/story_text.py` 的 `story_content_issues()` 统一检查明确的模型元内容，`ensure_story_content()` 在发现问题时抛出 `StoryContentError`。规则覆盖全文，保留正常对白和题材用词。

默认关闭 `STORY_EDITOR_ENABLE` 和 `CLEAN_PARAGRAPH_AUDIT_ENABLE`，写作策略以 [WRITING-STRATEGY.md](WRITING-STRATEGY.md) 为准。`core/story_editor.py` 保留可选的全文精审，开关位于「设置 → 创作参数」，保存在 `story_tunables`。主动开启后，以当前通道复核完整稿件；网页复核使用共享浏览器内的独立驱动和页面，修稿继续使用原创作会话。复核协议无效时补审一次，仍不可用或超过 24,000 字符时留存本地并停止本篇发布。默认链路不发起此请求。

经典素材模式保留参考、配方、作者签名和独立写作开关；关闭读者契约不会恢复旧爽文硬模板。纯净模式不叠加经典的读者与技法指导。`story_prompt.build_revision_prompt()` 接收完整 `previous_story` 与具体问题，不重新注入参考和配方；仅安全完整稿的明确篇幅问题或主动开启精审后发现的实质问题，在既有次数预算内修订。污染与原创失败从头创作。默认常规与纯净预算各为两次，显式保存的旧值继续生效；批量快速并行路径共用无模型请求的必要检查，不以章节、标点或开篇形态拒稿。

`core/story_length.py` 统一解析题目中的阿拉伯数字字数区间（如 `80～120字`、`4000到5000字`），独立于精审按去空白正文字符检查，不含 Markdown 数字章节标题。其他写法尚不由该解析器保证。明确的微故事/短篇意图可越过常规 500 字通用下限，纯净模式没有这个下限。

`core/writing_sources.py` 为运行时和发布历史提供写作指纹清单。旧标签沿用 V7 的文件范围，V8 起计入写法选择、范文库、文本检查和选题证据。`core/account_metrics.py` 在 `data/state/account_metrics.jsonl` 追加最小的账号关注观测，使用站点时区排序、分账号统计，不保存原始用户资料。现有反馈刷新读取官方登录账号的 `follower_count`，采集失败不将关注补零，也不丢弃有效的作品快照。演进页与 `tools/growth_report.py` 展示账号级观测；单篇新增关注仍不可核验。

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

### 6.1 通道与写法

`core/writing_choice.py` 按策略和通道设置分别保存尚未用过的组合。两个维度都随机时，每轮八种组合各用一次。选题前因库存上限跳过的任务不抽签。任务执行期间，`core.llm_route.route_scope` 约束通道，`config.api_session` 保留对应的 API 设置。网页账号、模型偏好、会话及验证状态按站点隔离。

### 6.2 工作流生命周期

- `core/zhihu_links.py` 区分问题编号与回答编号。选题使用问题地址，采集单个作者的回答保留独立回答地址。
- `write_candidate` 只生成并保存候选。通过题目、完整性、原创等适用检查后，工作流才请求向知乎写稿。保留本地候选文件方便检查失败原因。
- `WorkflowBase.publish` 在知乎实现中保存草稿。平台确认草稿成功后记录本篇的模型和策略。`automation.executor` 在发布时段单独处理公开操作。
- 独立排班只选有对应写作记录且内容匹配的常规草稿。发布按钮触发前记录意图，确认结果后落回执。结果未知的同一笔操作会跨日保留，优先核实平台实际状态。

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

### 6.4 控制台与持久化

工作台默认监听 `127.0.0.1:8787`。`core/run_log.py` 负责按任务记录活动和分发日志，`webui/log_capture.py` 将日志解析为工作台事件。每个订阅者有独立的有界队列。

配置写入先完成校验和持久化，再更新内存。`core/atomic_file.py` 在同一目录写临时文件，刷新后替换。`core/file_lock.py` 为需要跨进程的读改写提供互斥。`core/jsonl.py` 处理台账追加、残缺尾行和按条件删除。原子替换只保证单个文件的完整性，多个写入者共享状态时，锁要覆盖读取、判断和写入全过程。

### 6.5 自动化故障恢复（v5.4.1 起）

- 独立排班在 `automation/independent.py` 中联合安排两种任务。设当前可发稿为 S，草稿箱空位为 R，计划中到某时刻已写 W 篇、已发 P 篇。发下一篇须满足 S + W − P > 0，写下一篇须满足 R + P − W > 0。总库存包括人工稿，只有核验合格的常规稿计入 S。
- 在每种 (W, P) 下保留创作和发布最早完成时刻互不占优的排法。优先最大化可执行的发布数，再最大化创作数。确定顺序后从后向前为每班留出最晚时点，再向前落到各自时段内。随机时间只在可行范围内选取。
- 调度器用本地合格稿、当日站点快照和回执校正剩余计划，不为排班另开浏览器。未排定的名额用 `stock_wait` 标识，时间为空，不能自动派发。现场核验空箱时保留原键，发布结果不明确仍按待核实流程处理。旧配对模式不参与此计算。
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

## 7. 配置和扩展

| 对象 | 来源 | 维护时注意 |
|---|---|---|
| 初始值与保存入口 | `config/__init__.py` | 新装默认网页通道、完整原文写法。`config/webui_model.json` 优先于初始值 |
| 策略、选题和审稿开关 | `config/story.py` | `applications/zhihu_story/config.py` 为兼容入口。受控设置通过 `set_story_tunable` 校验 |
| 模型服务商 | `config/llm_providers.json` | 示例文件是安装资源。真实密钥、登录态和工作目录均不进入仓库或安装包 |
| 网页站点 | `config.WEB_DRIVERS`、`web_drivers/` | 新站点实现会话和账号检查后，核对驱动注册、动态导入、打包及站点专用能力 |
| 新写法 | `core/writing_choice.py`、`core/writing_strategies.py` | 为选择器登记稳定标识，核对起草、预算、复核和回看。历史标识保留原意 |
| 新排班任务 | `automation/model.py` 与 `executor.py` | 分开测试时间、额度、成功回执和中断后能否重试。接口只负责转换请求和响应 |

测试所用的登录态、浏览器目录、真实日程和业务数据应与日常运行隔离。用户数据结构的变更需要同时验证旧文件读入、未知字段保留、写失败后恢复和回退后的可读性。
