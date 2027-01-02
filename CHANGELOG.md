# AutoQuill 更新日志

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号递增按[发布规范](docs/RELEASE-GUIDE.md)：主版本由用户明确指定，
较大更新递增次版本，日常小更新递增修订版本。
版本号以 `core/version.py` 为唯一事实来源（发布 tag 为 `v<VERSION>`）。

## v8.1.0 — 2027-01-02

### Added

- **创作工坊新增「盐选蓄水」看板与后台轻扫引擎（`core/yanxuan_pool.py`、`workflows/creator/yanxuan_scanner.py`、`webui/yanxuan_pool_api.py`、`webui/static/v7/yanxuan_pool.js`、`webui/static/v7/yanxuan_pool.css`）**：
  - 将「扫盘蓄水」与「择优收录」正式拆为两步：后台低频拟人轮扫仅采集知乎盐选列表元数据并落盘至 `%APPDATA%/AutoQuill/data/reference_corpus/yanxuan_pool.json`（不抓取正文、不改动本地参考库 SQLite），在线择优收录与字形核验继续由 Agent 配合完成，支持一键复制带当前筛选参数的收录指令。
  - 提供「日常轻扫（榜单 + 今日必读 + 3 轮动态推荐池轮扫）」与「深度补扫（6 轮动态推荐池 + 可选最多 5 个关键词检索）」两种模式；支持分轮增量检查点保存、HTTP/业务码 429 与风控提示即刻熔断保护、浏览器席位短租及自动化排班窗口提前让路避让。
  - 新增可视化蓄水统计界面：5 张核心 KPI 卡片（累计已扫、本地库已录入与重合率、待收高赞/新锐存货、待收万赞爆款、最近一次新扫增量）、按年份已录入 vs 待收热度堆叠柱图、历次扫盘增量明细表与趋势图，以及与本地 SQLite 实时对账去重的多维度可筛选分页清单（状态/年份含 2027 与未知/最低赞数/综合排序/关键词检索）。
- **新增 30 项专项离线回归测试（`tests/test_yanxuan_pool.py`）**，覆盖池模型与去重对账、雷区精确过滤、429 熔断、排班缓存让路、增量检查点恢复、FastAPI 路由、PyInstaller 打包资产与前端状态机异步竞态保护。

### Changed

- `webui/static/v7/shell.js`、`webui/static/app.js` 与 `webui/static/index.html` 在「创作工坊」顶部二级标签接入「盐选蓄水」，并同步登记 PyInstaller 隐藏导入（`installer/AutoQuill.spec`）。

## v8.0.4 — 2027-01-02

### Fixed

- 独立排班按可发布库存和剩余库位协调创作与发布。空箱先写，有稿可先发，满箱先腾位置。保留原有的每日数量、时段和间隔设置。
- 站点确认空箱或满库时保留当天名额，库存变化后在剩余时段内重新安排。当天升级时补回旧版明确因空箱跳过的名额。未确认的发布不自动重发。
- 自动化进度卡显示可发库存、剩余已安排和等待中的篇数。

## v8.0.3 — 2027-01-02

### Fixed

- 常规故事以约 8,000 字为写作目标，收稿下限调整为正文 3,000 字。排除空白和章节号，题目明确指定的篇幅优先。漏写编号可以本地补齐，明显断尾的稿件仍会拦截。
- 元宝启动时等待账号恢复，避免把短暂出现的登录入口误判为掉线。区分尚未响应、仍在思考、已停止但正文为空以及回复中断。
- 设置页分开显示登录状态和本次启动后的最近请求结果。检查登录不发送消息。标明常规创作次数包含首稿，以及网页单独构思会占用一次发送。

## v8.0.2 — 2027-01-02

### Fixed

- 常规创作按设置中的尝试次数修订同一份稿件。未通过时同时显示篇幅、章节与审稿原因，记录实际尝试次数。
- 元宝长时间没有正文且思考连续 90 秒未增长时结束等待。对话明显截断时先等页面补齐，仍未补齐则停止使用残稿。
- 随机通道的单篇任务遇到上述空稿停滞时，若还有次数，可在原题下用 API 重新起稿。不会重复选题、打卡或提交。固定网页模式继续只用网页。

## v8.0.1 — 2027-01-02

### Fixed

- 安装器先在临时目录启动新版进行离线自检，核对版本和关键资源。自检失败会在覆盖旧版之前停止，适用于从 7.3.1 直接升级。
- 8.0.1 客户端在更新重启失败时显示原因和日志位置。识别到 Windows 安全拦截后，停止推荐或重复安装上次被拦截的版本。

## v8.0.0 — 2027-01-02

### Changed

- 手动创作和自动排班共用任务执行器、取消和浏览器占用规则。单篇、仅生成、批量复用候选稿处理，纯净模式和人工接力保留各自的审核及写入条件。
- 四种写法和两种生成通道继续可选、可随机。模型配置跟随在写的稿件，修改设置会在下一次进入相应通道时生效。
- 统一草稿、作品、进度核对和官方统计的读取路径。历史表现按原有证据回看，V8 起写作代码标识也覆盖策略及范文选择模块。
- 保持本机数据目录、旧排班及本地接口。Windows 版本回退目录收录 7.3.1。

### Fixed

- 发布前记录待核实操作。请求后中断且结果未知时，后续排班跳过该稿，避免重复点击。无可用草稿时不会用其他来源凑数。
- 浏览器登录、采集、写作互斥。修正相同评论跨回答选择、任务线程启动失败、审核时停止、接口返回不完整时的状态处理。
- 设置保存失败时保留原文件，台账写入处理半行和并发。更新下载中断后可以清理重试，回退中断须重新确认。

### Maintenance

- 增加隔离回归、依赖检查、旧版差分和代码规模统计。详情见 [V8 重构与验证](docs/V8-ARCHITECTURE.md)。

## v7.3.1 — 2027-01-02

### Added

- 常规写作支持四种策略和两种生成通道，均可固定或无放回随机轮换。每篇分别记录实际写法、模型、通道与生成时间。
- 独立安排创作与发布，可设多个时段、固定或随机日配额、库存上限。随机日配额跨重启保持不变。
- 版本演进新增「创作回看」，支持按策略、通道筛选，核对创作、发布和反馈记录，比较同龄作品的指标中位数。

### Changed

- 已有排班须确认后才切换。独立排班按保存顺序发布符合条件的稿件，满库暂停创作，缺稿跳过，手工改动的稿件留给用户处理。
- 将 7.3.0 安装包加入内置回退列表，发布查询受限时仍可选择。

## v7.3.0 — 2027-01-01

### Added

- Windows 安装版可在「系统设置 → 托盘与系统 → 版本回退」选择历史正式版。确认目标后下载、核验 SHA-256、覆盖安装并检查重启后的版本。普通更新只允许升级。
- GitHub 历史版本查询受限时可使用内置的 7.2.0、7.1.0、7.0.1、7.0.0 发布校验记录，安装包仍从官方发布页下载。

### Changed

- 网页和 API、各题材共用完整原文阅读与直接起草流程。按题意选择最多两篇本地盐选原作，一篇也可用。没有本地匹配时可用同题回答。取消旧网页两步提纲、模拟作者上一轮回答、独立策划及换稿重写。
- 常规篇幅统一为目标 7,000–9,200 字，题目明示要求优先。保留知乎排版、原稿和排版后逐篇查重、API 审稿和一次定向修订。DeepSeek V4 起草使用 high 思考。记录实际使用的通道和参考数量。
- 「仅生成」与单篇、批量共用常规写作入口。保留手动接力的原文摘录选择。

### Fixed

- Windows 更新宿主不再依赖 PowerShell 的 Get-FileHash 命令。校验失败会停止安装。
- 审稿因题意、逻辑等单项分数未达标时，显示具体未达标项。

## v7.2.0 — 2027-01-01

### Added

- **API 端 M3 多轮同作者流形条件化（Multi-Turn Assistant-Voice Conditioning）与本地盐选三层范文引擎（`core/reference_corpus.py`、`core/story_studio.py`、`llm_client.py`、`config/story.py`）**：
  - 彻底突破传统大段抽象规则的「输入熵坍塌」与模型默认先验漂移问题：将真实同圈高赞盐选真迹（约 8,200 字头/中转折/尾干净正文，单行超长稿硬截断保底）放进 Turn 1 `assistant` 角色，在 Turn 2 以全新知乎问题要求同一作者笔力创作全新故事，实测稳定落入高分真迹的 `[r_min, r_max]` 黄金环带——零换皮洗稿、彻底跳出「竹马恋爱军师 / 出轨做年审 / 姑母旧账册 / 双系统宫女 / 老铺子手艺人」固有先验，单篇错峰成本约 ¥0.03–¥0.07；
  - 新增纯本地零 LLM 三层平滑降级范文检索 `select_exemplar_for_manifold()`（`STORY_API_EXEMPLAR_MODE = "corpus_first"`）：① 优先从本机 `%APPDATA%/AutoQuill/data/reference_corpus/reference_corpus.sqlite3` 按题材标签 + 前 1,500 字严格年代对齐 + 2026 高赞加权 + 忌讳题材全文组装复检 + 脱敏哈希冷却（`data/state/exemplar_recent.json` 仅存 `ex:<16位哈希>`，已加入 `.gitignore`）挑选真迹；② 本机无库或无匹配时自动降级为本题知乎高赞参考回答切片；③ 两者皆无或设为 `"off"` 时平滑回退既有「策划 → 起草」路径；
  - 新增 API M3 盐选投稿篇幅策略（`STORY_API_MANIFOLD_MIN_CHARS = 6000`、`STORY_API_MANIFOLD_MAX_CHARS = 11500`，自然分 7–9 节，同时 100% 优先服从题目明示字数/视角/指定首句契约）、格式化后双源查重硬门禁（同时对原稿与终稿比对参考回答与流形范文）、第一人称「我」守护、`TropeLedger` 跨篇「查账算账审计」冷却，以及底子受损/硬门禁命中时「换全新范文重摇（无替换范文则回退无条件重摇）」与保长外科手术修订；
  - `llm_client.call_llm_non_streaming()` 新增完整校验的 `messages=` 多轮入参支持、保留字段防覆盖保护与 `reject_truncated=True` 截断正文拒收机制，并同步透传单篇与批量线程隔离 `topic_tags`（`workflows/workflow_generation.py`、`workflows/workflow_batch.py`）。
- **DeepSeek-V4 Flash 思考模式、五票铁面独立主编门禁与原子跨进程 API 日预算硬熔断（`llm_client.py`、`llm_token_tracker.py`、`core/route_metrics.py`、`config/model_pricing.json`、`core/story_studio.py`）**：
  - 适配 `deepseek-v4-flash` 思考模式（`reasoning_effort="low"`，`max_tokens=32768/24576`，思考耗尽触发 `finish_reason="length"` 时在剩余时限与日预算内自动降级关闭思考重试并校验二轮截断态）；
  - 上线五票独立主编盲审（`feed_card_ctr`、`title_promise`、`logic_realism`、`soul_collect`、`freshness_voice` 满分 50，附模拟知乎 110 字无换行折叠卡预览，强制校验顶层 `hard_defects` 数组并严禁 scores 夹带错位字段；API V8 启用时独立严格拦截无有效复核稿件，同时保持全局 `STORY_QUALITY_GATE_MODE = "polish_and_shadow"` 不影响既有网页端用户）；
  - 新增 `API_DAILY_BUDGET_GUARD_ENABLE = True`（默认 24 次 / ¥3.00）、北京时间（UTC+8）官方错峰 5 折定价与 `msvcrt`/`fcntl` 跨进程文件锁 fail-closed 原子预算预占：按有效载荷与 `max_tokens` 保守估算预占额，连接建立后不明超时（`ReadTimeout` / `ConnectionError` / HTTP 200 畸形响应）及缺失输入或输出 token 的不完整 usage 均保守保留残余预占，非预算遥测绝不覆盖损坏账本；
  - 扩展 `core/evolution.py::_compact_studio_meta()` 支持 50 分制总分、五票维度分、`exemplar_source` 与 `api_action` 归档（严禁写入范文标题或正文），并扩展高频 AI 套路人名检测覆盖「`*小满`」等字根（豁免「小满节气」）。
- **多波次实证选题池、活跃机会乘数与跨轮失败 QID 冷却（`core/topic_selector.py`、`core/topic_radar.py`、`workflows/zhihu.py`）**：
  - 新增 `TOPIC_MIN_VERIFIED_POOL = 3` 与 `TOPIC_VERIFY_MAX_WAVES = 3` 多波次实证扩池，避免首轮仅剩 1 个幸存题被迫将就；
  - 新增 `TOPIC_BROAD_STORY_EVIDENCE_ENABLE = True`（泛标签在可见回答实证为故事场时放行）、近期活跃高热问题机会乘数与 `TOPIC_REJECT_COOLDOWN_ENABLE = True` 跨轮失败 QID 冷却。
- **自动化「错峰写 + 高峰发（`offpeak_peak`）」可切换排班与控制台界面（`automation/model.py`、`automation/planner.py`、`webui/static/index.html`、`webui/static/automation.js`）**：
  - 新增可切换 `schedule_mode`（`random` 全天随机 vs `offpeak_peak` 精准贴合 DeepSeek 错峰 5 折撰写 + 知乎午/晚阅读高峰发布），Web 控制台排班抽屉新增直观模式切换并保持历史配置向后兼容。

### Fixed

- `core/zhihu_format.py` 新增幂等剥离文末残留独立收尾标记（`end.`、`the end.`、`收尾。`、`（全文完）`、`【完】` 及 8 位以上字母数字 `备案号:...`），不误伤正常叙述句。
- `core/detectors.py` 强化丧葬白事、骨灰段子与鬼怪灵异全篇扫描拦截（含中后段跨换行写法），同时严格豁免「追妻火葬场」常见言情标签。
- 新增 `tests/test_v720_manifold_m3.py`、`tests/test_v800_api_studio_v8.py`、`tests/test_v800_topic_selector_pool.py`、`tests/test_v800_offpeak_scheduler.py` 回归套件并经四轮独立只读代码审计清零全部 P0/P1，全量 `tests/run_all.py` **2,183/2,183 全部通过**。

## v7.1.0 — 2026-12-30

### Added

- **Soul Engine 2.1 写「神」架构升级（基于 2026 盐选日均涨赞 Top 9 全文复盘与 6 道实盘真题两轮 A/B 实测，`core/story_studio.py`）**：
  - **题目硬承诺提取器（`_extract_title_promises`）**：自动识别并锁死知乎问题标题中的显式阅读预期（`重生`、`双豪门联姻/先婚后爱`、`全程无虐`、`青梅竹马`、`甜哭`、`病娇/强制爱`、`古言/古代`、`爆笑沙雕`），同步补齐 `_genre_craft_cue()` 与 `_soul_step1_track_pack()` 此前漏匹配的「甜哭 / 超甜 / 超级甜 / 不虐甜 / 爆笑 / 病娇强制爱」赛道分支，根治此前将甜哭题误写成护工家庭剧、将重生文漏写重生等跑题问题；
  - **情绪同频 + 舞台异构的 2026 Top 9 笔触校准切片（`_YANXUAN_2026_SLICES`）**：精选 2026 年日均涨赞 690–1,411 的真爆款开篇（去数字、零冒号改造版），按「现代题给古代/仙侠切片、古代题给现代/仙侠切片」严格异构投放，既对准荷尔蒙/笑点/偏执张力之「神」，又保证实测 `sliceLCS ≤ 4` 零抄袭；
  - **Step 1 升级为【两案速比 + 终选五件套灵魂蓝图】**：不再把算力浪费在 3 个孤立开篇，改为 2 案速比拍板后直接构建 5 根承重梁——①110–150 字零受气短行成稿导语、②有体温具体生活物件的 180° 首尾含义翻转、③零内耗主角 + 反差软肋 + 精准对照组（零无脑雌竞）、④三大必写高能名场面与 1 句截屏金句、⑤第 5 节生活画面闭环；同时双端封杀「失真破坏公物行为艺术」与「茶馆掏清单/改联姻合同条款谈判局」，并清除括号微桥段示例防止甜宠连撞「偷练台词」；
  - **Step 2 严杀 AI 空洞旁白并收紧短段呼吸**：显式禁止 `我心里咯噔一下`、`我脑子里嗡了一下`、`我当时脑子里只有一个念头`、`他沉默三秒`、`我愣住了`、`空气瞬间凝固` 等空洞套话，将单段上限收紧至 **≤36 字**、带直角引号直接对白精控在 **24%–38%**（严禁无引号复述对话墙），并同步将 `rubric_version` 升级为 **`v7.1.0-soul-engine-2`**，方便后续在数据中心与版本演进页按真实阅读/点赞/完读率直接对比验证；
  - 人工接力单发提示词（`build_web_single_pass_prompt`）与 API 策划提示词（`build_architect_prompt`）同步接入上述升级。
- **跨篇防撞与防跑题护栏增强（`core/story_studio.py`、`core/detectors.py`）**：
  - `TropeLedger` 扩展识别并避重 `偷练台词`、`相亲谈判清单`、`荒诞行为艺术` 三类高频新套路，`_STOCK_AI_NAMES` 补充 `傅怀瑾`、`贺铮`、`谢知微`、`裴知让`；
  - `deterministic_studio_check()` 新增重生题防漏检（标题含「重生」且正文全无重生/前世交代时自动触发软体检提醒）；
  - `check_avoided_theme()` 新增 `_PORTRAIT_GAG_RE` 拦截「抱亲人遗像闯拍卖会/押保证金」等戏谑遗像越界用法，同时保留对正常缅怀先人遗像的放行。
- 新增 `tests/test_v710_soul_engine_v2.py` 回归套件并同步更新相关单测基线，全量回归 `tests/run_all.py` **2,107/2,107 全部通过**。

## v7.0.1 — 2026-12-29

### Fixed

- **根治 V7 界面点击卡顿、偶发长时间无响应（「时而卡时而不卡」）与加载抖动（全栈前后端性能优化）**：
  - **消除设置弹窗与首启偶发 4–5 秒冻结（`webui/api_setup.py`、`webui/static/app.js`）**：为 `GET /api/setup/status` 新增 `fast=1` 快速模式（仅读本地状态与新鲜内存缓存，绝不阻塞在浏览器探测锁上，热/快路径耗时从 ~4,778 ms 降至 ~1.4 ms），并将 `_WEB_LLM_CACHE_TTL` 从 120 秒提升至 600 秒同时支持按 Unix 时间戳 / ISO 时间优先采信更新的显式退出态；前端 `refreshZhihuLoginState()` 与首启快路径改为优先走 `?fast=1`（仅在未配置 API 且无缓存态时按需回退完整探测），并去重首启重复请求与懒加载隐藏工作区（创作工坊/日志历史），首启请求数从 32 降至 20；
  - **根治「版本演进」切页与侧边栏折叠 1.6–4.0 秒假死（`webui/evolution_api.py`、`core/evolution.py`、`core/feedback_archive.py`、`webui/static/evolution.js`）**：
    - 后端新增 `compact=1` 精简载荷 + HTTP 序列化缓存 + Gzip 协商（传输体积从 **12.5 MB 压缩至 ~163 KB，降幅 98.7%**），`core/evolution.py` 新增复合指纹缓存，`core/feedback_archive.py` 新增基于内容 `BLAKE2b` 指纹的校验缓存与深拷贝隔离（保持同等严格防篡改校验与重建强制重验）；
    - 前端 `evolution.js` 升级为 `compact=1` 请求、50 篇分页渲染（`.evo-pager`）、`O(N)` `Map` 映射赋值（根除 1,019 行 × 45 选项 = 45,000+ DOM 节点与百万次 `O(N²)` `querySelectorAll` 死循环）、60 秒查询缓存、`AbortController` 与 `rAF` 异步图表缩放；侧边栏折叠/展开从 **3,984 ms 降至 4–8 ms（0 长任务）**；
  - **消除「数据中心」高频重算与重绘卡顿（`webui/_snapshot.py`、`webui/published.py`、`webui/drafts.py`、`webui/server.py`、`webui/static/dashboard.js`、`webui/static/v7/shell.js`）**：
    - `webui/_snapshot.py` 与 `webui/published.py` 新增线程安全文件/目录/组合缓存与写后失效（`drafts.py` 写入同步失效，并拒绝越界符号链接写入），热请求从 ~1,116 ms 降至 ~10–24 ms；`webui/server.py::run()` 新增延迟 0.8s 的后台静默缓存预热线程（不阻塞首屏且不影响 `TestClient`），让首次点进数据中心也能 ~22 ms 响应；
    - `shell.js` 实现「账号概览 ↔ 内容分析」**0 网络请求本地瞬切**并移除重复 `syncNavUI` 与过渡期间同步图表重排；`dashboard.js` 点击 12 张指标卡改为精准仅切换选中态与单张趋势图（不再整块重建 12 卡与 3 张画像图），增加 `dashReqSeq` 防乱序覆盖、缓存命中分页同步校验与隐藏图表延迟渲染；
  - **消除自动化页每 4 秒轮询吞点击与配置回显失效（`automation/store.py`、`core/route_metrics.py`、`webui/api_library.py`、`webui/static/automation.js`、`webui/static/relay.js`）**：
    - `automation/store.py` 与 `core/route_metrics.py` 新增指纹缓存且绝不缓存瞬时读错误（文件锁期间跳过落盘，防止误覆盖历史路由统计）；`api_library.py` `/api/stories` 改为单次 `os.scandir`（~47 ms → ~4 ms）；
    - `automation.js` 与 `relay.js` 增加按区块签名比对（无变化时 **0 次 DOM 重建**，保存排班后自动清签名确保服务端归一化值准确回显）、并发防重入锁与页面不可见自动暂停轮询；
  - **移除 WebView2 合成卡顿瓶颈（`webui/static/v7/shell.css`、`dashboard.css`、`v7/automation.css`、`v7/studio.css`）**：移除顶栏、遮罩、Toast 与图表 Tooltip 上引发 GPU 重绘掉帧的 `backdrop-filter: blur(...)`，收紧侧边栏过渡至 `140ms ease-out`，并为内容分析卡片/表格行启用 `content-visibility: auto` 与 `contain: layout style`。
- 新增 `tests/test_v7_performance.py`（13 项缓存正确性、并发隔离、内容防篡改、瞬时锁容错、符号链接防护与 Gzip/Fast 契约回归测试）。

## v7.0.0 — 2026-12-29

### Added

- **全新 V7「Obsidian Studio」自动驾驶舱前端架构（`webui/static/index.html`、`webui/static/v7/tokens.css`、`shell.css`、`automation.css`、`studio.css`、`shell.js`）**：
  - 彻底告别旧版下拉菜单 + 固定左右分栏布局，重构为现代桌面端 **可折叠左侧极简导航轨 + 54px 顶部指挥栏 + 100% 全宽主画布**；
  - 将 7 个松散入口按日常使用频次收拢为 **3 大核心工作区**：
    1. **自动化（默认首页）**：采用「监控与配置解耦」架构——主画布全宽呈现指挥条 Hero、6 格均衡单行进度 KPI、全宽 24 小时调度与单次任务双时间轴（支持「撰写 ↔ 发布」配对悬停联动高亮），下方采用 6:4 非对称双栏呈现执行台账（带 `全部 / 已完成 / 异常跳过` 快筛）、打卡/回复卡、路由健康卡（事件明细可折叠）、运行通知与本地快照归档条；原 300px 左侧排班配置栏迁入 540px **右侧毛玻璃滑出抽屉**（`⚙ 排班与配额`，改动自动保存）；
    2. **数据中心**（顶栏二级切换：`账号概览 | 内容分析 | 版本演进`）：移除原 280px 左侧筛选列，改用账号概览与内容分析共享的全宽紧凑顶部筛选条与可展开高级筛选栏，整页空间 100% 释放给趋势曲线、结构图表、高密度表格与 2 列卡片流；原「演进记录」并入第三子页签并按 V7 暗夜设计语言统一重绘；
    3. **创作工坊**（顶栏二级切换：`人工接力 | 草稿箱 | 手动运行 | 文风蒸馏`）：将 4 个低频人工工具归并至同一清爽工作区，按 V7 视觉体系重构并保持既有全部交互契约；
  - **全局底部实时日志抽屉（`#logDrawer`）**：可在任意页面点击侧栏「实时日志」或顶栏状态胶囊一键滑出/展开查看 SSE 逐行日志，手动启动创作或蒸馏任务时自动平滑呼出；
  - **顶栏全局自动化状态胶囊**：切离自动化首页浏览数据中心或创作工坊时自动浮现，实时提示当前运行/待机状态与下一次执行时间，点击一键回到驾驶舱；
  - **分类式现代系统设置弹窗**：重构为左侧分类导航（`模型与通道 | 知乎与浏览器 | 创作策略 | 托盘与系统`）+ 右侧聚焦编辑区，7 路网页版模型账号一屏尽览。
- **知乎创作中心官方数据融合与一键快同步（`webui/zhihu_analytics.py`、`webui/dashboard_analytics.py`、`webui/dashboard_api.py`、`webui/published.py`）**：
  - 新增 `webui/zhihu_analytics.py` 与 `POST /api/dashboard/sync-official` 独立快同步端点（实测约 1.4s 完成），复用已登录上下文静默拉取官方近 180 天零缺口日度统计（曝光、阅读、CTR、完读率、赞同、评论、喜欢、收藏、分享、发布数）、创作者等级/创作分、今日盘中实时与读者画像（流量来源 / 性别 / 年龄），严格白名单脱敏（零账号 PII）并按北京时间原子合并至 `data/state/zhihu_analytics.json` 永久累积留档（不断突破知乎 30/180 天展示上限）；
  - 全量刷新作品快照时自动旁路同步官方数据与单日漏斗归档（`data/state/funnel_daily.jsonl`），任何官方子接口异常均不影响既有本地快照主链路；
  - 数据中心前端升级为 **12 张自适应可点选指标卡**（作品与流量 6 卡：`发布数 / 曝光量 / 阅读数 / 点击率 CTR / 完读率 / 粉丝数`；互动与增长 6 卡：`赞同数 / 赞同率 / 收藏数 / 评论数 / 喜欢数 / 分享数`），新增顶栏 **Lv. 等级与创作分徽章**、**今日盘中实时脉冲条**（22:30 前盘中数据独立展示，不拉低完整日趋势线且跨日自动失效）、趋势图 **叠加完读率** 右轴选项，以及 **流量来源 / 读者性别 / 读者年龄（按年龄段升序）** 3 卡 ECharts 画像分析。
- 新增 `tests/test_zhihu_analytics.py`（15 项离线单测），并在 `webui/server.py` 挂载带路径穿越防护与 `Cache-Control: no-store` 的 `/v7/{asset_path:path}` 静态资源路由。

### Changed

- **测试工具链与发布映射全面同步 V7（`tools/auto_test.py`、`tools/release.py`、`tests/test_dashboard_views.py`、`tests/test_feedback_ui.py`、`tests/test_archive_ui.py`、`tests/test_evolution_ui.py`）**：
  - `tools/auto_test.py` 扩展至 6 个前端脚本语法检查并全面迁移至 V7 三大主导航、子页签、全局日志抽屉、右侧排班抽屉与分类式设置弹窗回归；
  - `tools/release.py` 新增 `webui/static/v7/*` 与 `dashboard.*` 的智能测试选择映射。

## v6.11.0 — 2026-12-29

### Added

- **本地长期监测数据中心（突破知乎 30 日上限，`webui/dashboard_analytics.py`、`webui/dashboard_api.py`）**：
  - 新增只读历史监测分析引擎 `webui/dashboard_analytics.py` 及 `GET /api/dashboard/history?window=7d|30d|90d|180d|all` 接口，合并 `data/feedback_archive` 与历史 `published_answers_*.json` 快照、按 UTC+08:00 自然日去重并采用线程安全指纹缓存（73 个快照日 × 500 篇实测缓存命中 P95 约 2.6 ms）；
  - 采用逐篇高水位增量算法计算每日新增阅读、赞同、收藏、评论、喜欢、赞同率与发布数，自动免疫个别回答展示数值异常回落及早期截断旧文重现污染，跨日未抓取缺口保留实测合并总量并以日均速率展示，绝不插值伪造缺失日；
  - 整合 `data/state/account_metrics.jsonl` 账号粉丝观测（不暴露账号标识，且在上一对比周期覆盖不足时自动抑制失真环比），提供等长周期环比（百分比与百分点 `pp`）及单篇近 7 日新增阅读/赞同追踪。
- **「已发布内容看板」全面重构为旗舰深色数据中心 + 内容分析双视图（`webui/static/dashboard.css`、`webui/static/dashboard.js`、`webui/static/index.html`、`webui/server.py`）**：
  - **账号概览**：顶部新增「账号数据中心」Hero，支持 `近7日 / 近30日 / 近90日 / 近180日 / 全部` 与 `每日新增 / 累计走势` 切换，分组呈现 8 张可点选指标卡（作品与流量：发布数、阅读数、赞同率、粉丝数；互动表现：赞同数、收藏数、评论数、喜欢数），点击任意卡片即切换下方平滑渐变面积趋势图，并支持 `7日均线` 与 `叠加赞同率` 双轴叠加及长周期底部缩放滑块；
  - **作品库结构分析**：保留筛选口径摘要条、6 维核心 KPI（补充中位数与漏斗 CTR）与 6 张 ECharts 结构图，全面升级为月度发布节奏+月赞同率组合图、含真实曝光/CTR 的横向内容转化漏斗、题材分布扇区点击联动筛选、支持 `赞同 / 阅读 / 赞同率 / 近7日蹿升` 切换且可点击打开原文的高表现榜单，以及带中位数四象限与悬停标题的阅读×赞同散点图；
  - **内容分析（明细视图）**：新增顶部题材快筛药丸条、快捷排序下拉（新增赞同率、日均赞、近 7 日阅读/赞同增量、曝光、点击率）、可点击排序表头、近 7 日绿色增量小标与曝光/CTR 列，并支持一键在「高密度表格」与知乎内容分析风「带双行正文预览与 8 维指标条的卡片流」之间切换。
- 新增 `tests/test_dashboard_analytics.py`（15 项离线回归测试）并同步扩展 `tests/test_dashboard_views.py`（9 项结构回归测试）。

### Changed

- **看板代码解耦与接口扩展（`webui/published.py`、`webui/dashboard_api.py`、`webui/static/app.js`）**：
  - 将看板前端逻辑从 `app.js` 独立拆分至 `dashboard.js` 与 `dashboard.css` 并于 `webui/server.py` 挂载无缓存静态路由；
  - `GET /api/dashboard` 保持原有字段完全兼容，扩展 `genre` 筛选、`genres` 计数列表、`excerpt` 正文摘要、`like_rate`、`recent_reads_7d` / `recent_likes_7d` 与 `funnel_summary` 漏斗汇总。

## v6.10.0 — 2026-12-28

### Added

- **网页端 Soul+Form 两步法架构与跨题材 2026 盐选笔触校准（`core/story_studio.py`、`config/story.py`、`core/evolution.py`）**：
  - 新增默认开启配置 `WEB_STORY_SOUL_TWO_STEP_ENABLE = True` 与 `WEB_STORY_MAX_SENDS = 3`（同步至 `STORY_STUDIO_MAX_WEB_SENDS` 并纳入演进追踪 `core/evolution.py`），在保持纯网页单标签页、单会话、零并发复核页、零自动删会话与零 API Token 的前提下，将「逼神构思」与「保形写稿」彻底解耦：
    - **Step 1（`build_web_soul_step1_prompt`）**：按题目反向挑选 2 段极短、与本题题材无关的 2026 盐选真爆款开篇切片做零冒号短行与关系重力笔触校准（经实测验证 `sliceLCS=0` 零抄袭），显式禁「我有个毛病：…」冒号说明书开场、廉价超能力段子（测谎/读心/听心声）与低烈度温吞日常（借住多煮一碗饭/室友磨牙拌嘴），在 6 条分赛道高烈度维度上做 3 案竞选与主编终选；
    - **Step 2（`build_web_form_step2_prompt`）**：同会话沿用终选短行开篇续写完整正文，精控 **22%–34%** 有效对话占比、**≤38 字** 呼吸短段、纯数字 `1`–`5` 分节与第 5 节严禁新开配角/支线；若会话中途断开则自动携带蓝图独立续写；仅在本地全维度体检命中问题且预算允许时触发最多 1 次同会话兜底修订（正常 2 发完稿，最坏 3 发）；Step 1 异常、关闭开关或预算降为 1 时平滑回退单发直出模式。
- **跨篇防桥段复读私密台账 `TropeLedger`（`core/story_studio.py`、`workflows/base.py`）**：
  - 在 `data/state/story_tropes.json` 维护上限 30 条、仅记录 `{date, trope}` 零 PII 的桥段台账（与 `DiversityLedger` 完全独立不改动既有 schema），自动识别读心测谎、订婚宴退婚、合租借住、恶毒女配、真假千金、年会职场、替身悬疑、婚前契约、拳台竞技等高频套路，成稿后自动记账并在后续出题时要求换新舞台与新设定。
- **本地 2026 盐选资产库冷启动节奏基准（`core/story_studio.py`）**：
  - 新增零网络只读 `_cold_start_2026_rhythm_cue()`，在无本题参考回答时自动读取本地去重语料库（`reference_corpus.sqlite3`）2026 盐选爆款中位数（首句/句均/段均/对白占比）注入 Step 2、单发直出与 API 策划提示词，无库时静默返回空串。
- 新增 `tests/test_v610_soul_form_two_step.py` 回归套件，覆盖跨题材切片反向挑选、零粉红大象、高烈度赛道禁令、冷启动基准、两步法全路径（2 发成稿 / 断会话兜底 / 3 发修订 / 预算上限 / Step 1 失败回退 / 开关降级）、`TropeLedger` 隐私边界及检测器精细化，并同步更新既有单测基线与 `rubric_version` 至 `v6.10.0-soul-form`。

### Changed

- **同步升级单发直出（人工接力）与 API 策划提示词（`core/story_studio.py`）**：
  - `build_web_single_pass_prompt()` 与 `build_architect_prompt()` 同步接入跨题材 2026 盐选笔触校准、冒号说明书与廉价超能力硬禁令、22%–34% 精控对白、≤38 字单段上限、第 5 节禁新支线、`TropeLedger` 防复读与本地 2026 冷启动基准；扩展 `_STOCK_AI_NAMES` 并新增「`*晚/*舟/*洲/*砚`」常见模板字防撞提醒。

### Fixed

- **补全骨灰寄递/外卖/拍卖变体拦截并消除口语量词误报（`core/detectors.py`）**：
  - `_BONE_ASH_JOKE_RE` 补充拦截「骨灰盒寄给/快递/到付/塞进/放进/装进/外卖/拍卖」等新变体；
  - `_NUM_IDIOM_RE` 豁免「几千人/几百人/几十人/上千人/上百人/几万人/三回合/两回合/几回合」等常见文学口语表达，避免去量化门禁误杀自然叙事。

## v6.9.1 — 2026-12-27

### Added

- **三层正交题材边界防护（禁写丧葬白事、轻浮消费生死与灵异鬼怪，保留正常现实悬疑与其他赛道）**：
  - **第一层 · 选题源头硬排除（`config/story.py`、`core/topic_selector.py`）**：将 `恐怖故事`、`鬼故事`、`灵异故事`、`民俗故事`、`规则怪谈`、`都市传说`、`志怪` 从 `TOPIC_STORY_TAGS` 移出，新增优先于宽故事标签的 `TOPIC_HARD_EXCLUDED_TAGS` 与标题级硬排除正则（豁免常见言情人设词「阴湿男鬼」），源头不再接单鬼怪、灵异与丧葬类题目；正常悬疑、推理、甜宠、古言、双男主、病娇等赛道原样保留；
  - **第二层 · 提示词清零粉红大象 + 正向人间烟火引导（`core/story_studio.py`、`config/builtin_general_profile.json`）**：彻底清除提示词内所有「头皮发麻、生死钩子、殡仪馆、遗体化妆、凶宅、鬼屋、红嫁衣棺材、冲喜、人皮」等反向诱导词，新增正向「人间烟火与生命敬畏边界」引导，并修复 `有什么甜文小说推荐？` 漏匹配 `纯甜/甜宠` 锚点的正则缺陷；经第 6 轮 6 道高危真题纯元宝无头实测验证 **6/6 零白事/骨灰/鬼怪 + 6/6 去量化全过 + 句均 17.5 / 标准差 9.6 完整保住 v6.9 盐选节奏**；
  - **第三层 · 本地确定性题材越界硬门禁（`core/detectors.py`、`core/story_studio.py`）**：新增零 LLM `check_avoided_theme()` 精准拦截丧葬白事职业/仪式、拿骨灰当段子及灵异鬼怪核心设定（不误杀正常刑侦悬疑中的「尸体/命案」或日常顺口提及先人），命中后记入 `hard_issues` 自动触发同会话最高优先换设定重写，二轮仍越界则直接拦截不发布；同步接入人工接力本地体检硬红灯提示。
- 在 `tests/test_v69_shortbeat_and_nonregression.py` 新增 `AvoidedThemeThreeLayerDefenseV691Test` 专项回归测试，并更新旧版灵异测试夹具。

## v6.9.0 — 2026-12-27

### Added

- **本地去重参考故事资产库（`core/reference_corpus.py`、`core/prompt_relay.py`、`workflows/zhihu.py`）**：
  - 新增 `core/reference_corpus.py`，在用户数据目录 `data/reference_corpus/reference_corpus.sqlite3` 建立按 `(kind, source_key)` 与 `(kind, content_sha256)` 双键去重的本地 SQLite 资产库，同时自动计算确定性节奏指标（首段/首句/前 150 字段数与均长、段均/P90、句均/P90/标准差、对话占比）；
  - 支持幂等归档历史盐选会员研究稿（`import_yanxuan_study_files()`，自动剥离元信息并跳过盲评/对照草稿），后续新抽读盐选前可先通过 `has_source()` 避重，绝不重复看同一篇；
  - 日常自动化选题（`workflows/zhihu.py::extract_content()`）与人工接力备料（`core/prompt_relay.py::_new_card()`）抓到达标高赞知乎参考回答后静默沉淀入库（零额外请求、零阻塞），为未来大模型跃迁后的离线复蒸馏持续积累素材。
- **人工接力工作台可选「附高赞前 200 字语感切片」即时切换（`core/story_studio.py`、`core/prompt_relay.py`、`webui/relay_api.py`、`webui/static/index.html`、`webui/static/relay.js`）**：
  - `build_web_single_pass_prompt()` 新增默认关闭的 `include_ref_excerpt=False` 开关：自动化链路严格保持零参考原文防洗稿；人工接力工作台在 Step 1 新增可选勾选「附高赞前200字切片」，通过零浏览器接口 `POST /api/relay/tasks/{task_id}/prompt`（`rebuild_relay_prompt()`）即时重装卡片 Prompt，供旗舰网页模型参考起手钩子与口吻节奏，并附严格禁借人物/职业/事件指令与本地 `originality` 查重兜底。
- **确定性首屏过肥、长句泡沫与「我叫XX」履历门禁（`core/story_studio.py`）**：
  - `deterministic_studio_check()` 新增零 LLM `_rhythm_and_bloat_audit()` 软体检，精准捕获肥首屏、超长句修饰泡沫（句均 ≥28 字且 ≥42 字长句 ≥20%）及第 1 节「我叫XX，……」履历式刹车，并在 30 篇盐选与历史基准稿上验证零误杀；同时保持 `core/detectors.py::check_numeric_overload()` 文学去量化红线零放松。

### Changed

- **Story Studio v6.9.0 盐选写魂、长短错落与去量化单调不退化升级（`core/story_studio.py`、`core/story_length.py`、`core/zhihu_format.py`、`config/builtin_general_profile.json`）**：
  - 经 5 轮纯元宝无头真机真题实测（V1→V5）与 15 篇盐选会员全文对标，将常规非显式目标篇幅由 `4,500–7,500 字 / 6–8 节` 校准为高赞黄金窗 `4,000–5,200 字 / 5 节`（软/硬下限 `3,000 / 2,600` 字），`zhihu_format.py` 移动段落墙拆分阈值由 `72/85` 收紧至 `60/72` 字；
  - 全面融合盐选爆款底层四魂：反常规高反差核心引擎（显式避开相亲拼桌、租假男友、隐瞒怪病等公版套路）、第 1 节立人设名场面禁倒叙水前戏、主角自带弹幕冷幽默与 30%–38% 有效交锋对话（禁查户口问答）、长短句错落爆破（22–32 字扎实中句配 4–12 字短刀吐槽，打破均质节拍器），并在 Prompt 末尾固钉 100–150 字导语与 1–5 纯数字分节硬核自检、补禁「第一条/第二条/第三条」条列清单量化及扩展高频套路名防撞表；
  - `_reference_craft_cue()` 升级接入 `story_prompt.analyze_reference_opening()` 零 LLM 起手式识别、对话占比与 P90 长短起伏区间（零原文、零额外调用），自动化 Web 与人工接力双链路同步生效。
- **「作者签名」精简转型与旧版跨题材污染自动退役（`core/story_studio.py`、`webui/api_settings.py`、`webui/static/app.js`）**：
  - 新增 `is_legacy_author_profile()` 自动识别 2026-12 前提炼或含惊悚/撕裂词条的旧版单作者签名（如旧版 `卫雨`），在 Studio 单发成稿时自动让位给 v6.9 赛道盐选通用工艺并保留用户磁盘文件不动；同时强化 `render_studio_voice()` 跨题材惊悚词脱敏，并在 Web 控制台文风下拉明确标注推荐的「通用（盐选赛道工艺）」与旧版签名退役提示。
- 新增 `tests/test_v69_shortbeat_and_nonregression.py` 回归套件并同步更新 `docs/YANXUAN-STORY-CRAFT.md`、`docs/WRITING-STRATEGY.md` 及相关单测基线。

## v6.8.2 — 2026-12-26

### Fixed

- **修复知乎登录态顶部吸顶导航栏双 `<h1>` 导致官方话题标签仍全空（`applications/zhihu_story/browser_utils.py`）**：
  - 知乎 2026 登录态页面在 `HEADER.LeanAppHeaderBar[role="banner"]` 中存在吸顶 `h1[0]` 且 DOM 顺序排在话题胶囊之前，导致原有 `h1` 选择器命中吸顶条而使 `inModernHeader` 全部落空；现显式跳过顶部吸顶条、导航、页脚及回答正文内 `h1`，精准锚定 `.QuestionPage` 主标题 `h1`，恢复登录态问题页官方话题胶囊 100% 正常读取。
- **修复热评操作栏修饰符 `ContentItem-actions--hasHotComment` 误杀万赞故事点赞与展开按钮（`applications/zhihu_story/browser_utils.py`）**：
  - `outside` 选择器补充精确豁免 `.ContentItem-actions.ContentItem-actions--hasHotComment`（仍严格保留 `data-ad`、`role="dialog"`、`Modal` 与独立评论区硬排除），恢复热门带热评故事题的 `.VoteButton`（如 `赞同 1.8 万`）、评论数与登录态底栏「展开」按钮识别，不再把高赞真故事题误判为 `low_likes:likes_unknown` 淘汰；
  - 回答发布时间提取优先校验 `.ContentItem-time` 及其链接上满足 `/^发布于\s*(?:\d|刚刚|昨天|前天)/` 的原始发布时间戳 `aria-label`（忽略「发布于北京」等非时间标签及父级「编辑于」标签），无匹配时回落可见文本。

### Changed

- **人工接力与全自动撰写统一严格限定 A 档明确故事标签（`config/story.py`、`core/topic_selector.py`、`workflows/zhihu.py`）**：
  - 新增默认开启配置 `TOPIC_REQUIRE_STORY_TAG = True`，`verify_question_answers()` 新增 `require_story_tag` 开关并在并行自动选题（`_extract_auto_parallel`）、批量素材采集（`collect_materials_batch`）及纯净模式非自选源（`extract_content_clean`）统一强制生效（独立于 `ENABLE_STORY_FILTER` 与 `QUESTION_SELECT_MODE`，且在记录兜底候选与作者反向采集前拦截）；
  - B 档泛标签（如 `时间管理`、`早起`）与未读到官方标签的题目均直接拒绝（分别记 `broad_tag:<标签>` / `missing_story_tag`），彻底杜绝非故事干货、经验贴或人物评价题混入人工接力任务队列或自动撰写；
  - 补充实机高频明确故事标签（`大女主文`、`重生文`、`双男主`、`双男主文`、`宅斗文`、`宫斗文`、`甜宠文`、`现言脑洞`、`古言脑洞`），并将无标签兜底评价正则扩展覆盖 `如何理性/客观评价XX`。
- 补齐登录态吸顶双 `h1`、`ContentItem-actions--hasHotComment` 万赞读取、发布时间 `aria-label` 校验及全路径 A 档故事标签硬门禁回归测试（`tests/test_v680_answer_expansion.py`、`tests/test_v680_topic_precision.py`），并同步更新历史合成夹具的模拟话题标签。

## v6.8.1 — 2026-12-26

### Fixed

- **修复人工接力写草稿误报「无法确认知乎服务端草稿内容，已停止写入」并收严草稿接口白名单（`applications/zhihu_story/browser_write.py`、`core/prompt_relay.py`）**：
  - 知乎已登录态在无草稿的新问题上会返回 `HTTP 200 {}`、`{"content": null}`、HTTP `204` 或草稿专属 `404` JSON；`get_draft_content(..., raise_on_error=True)` 现显式白名单识别合法空草稿，区分 `HTTP 401`（直抛 `ZhihuLoginRequired` 提示重登），并拒绝一切未知响应信封（如 `{"code":403,"content":""}`、`{"success":false,"content":""}`、`{"data":{"content":...}}`、`206`、HTML 404 页及非草稿 404 错误），杜绝误判故障或覆盖已有人工稿；
  - 消除指纹校验的双重 HTML 解析问题（统一直接对渲染 HTML 与服务端 HTML 单次解析计算指纹），并在 `story_markdown_to_html()` 中转义 `<`、`>`、`&`、对齐独立 `###` 行与零宽字符 `build_draft_marker()` 归一化；`publish_story(..., require_empty=True)` 轮询等待全文指纹落盘后再返回；
  - 人工接力写入路径新增页面跳 `/signin` 强检，并对半途中断后按钮显示「编辑回答」的场景优先核对服务端草稿（同指纹幂等关联，异稿明确报冲突，空草稿才报已答过），修复故障重试死锁。
- **修复知乎 2026 登录态问题页 3 处实机 DOM 兼容故障（`applications/zhihu_story/browser_utils.py`、`config/story.py`、`core/topic_selector.py`）**：
  - 修复 `outside` 选择器 `[class*="comment" i]` 误杀知乎热评回答修饰符 `.RichContent--hasHotComment` 导致热门故事题正文读成 `0 字` 的严重故障（仅精确豁免 `.RichContent.RichContent--hasHotComment`，保留 `data-ad`、`role="dialog"`、`CommentItem` 等硬排除，并在正文内嵌评论节点时过滤排除子树同时保留段落与 `<br>` 边界）；
  - 适配知乎登录态新版问题页头官方话题标签 DOM（`.Tag > .Tag-content > a.TopicLink[href*="/topic/"]`，严格锚定标题 `h1` 紧邻页头子树，排除导航、页脚、相关问题、侧边栏、正文与广告标签 `.Banner-adTag-new`，并在旧容器仅含空占位节点时正确回落新版）；补充实机高频故事标签（`小说创作`、`沙雕小说`、`脑洞文`、`古代言情`、`现代言情`）；
  - 适配登录态折叠回答挂载在 `.ContentItem-actions` 内的 `button[data-content-toggle-placement="overlay"]`「展开」按钮（要求已折叠、无付费墙、白名单 `data-action`、无外部表单且展开后等待延迟付费墙稳定），修正空文本收起图标（`data-zop-retract-question`）误判折叠状态，并区分正文内联盐选专栏 `LinkCard` 归属标记与正文外阻断型付费墙。
- **修复受保护编辑器定位、剪贴板粘贴守卫与发布确认防误报（`applications/zhihu_story/browser_write.py`）**：
  - 受保护写稿编辑器严格限定在 `.AnswerForm-editor` / `.AnswerForm` / `.QuestionAnswers-answerAdd` 容器内，并在粘贴守卫安装前与捕获粘贴瞬间双重核验焦点编辑器身份、容器归属、空内容状态、目标问题 ID 与剪贴板文本；
  - 非接力 `_paste_rich()` 写入剪贴板前先聚焦编辑器并同样要求 `copied is True` 确认，失败时降级纯文本 `fill()`，绝不在剪贴板写入未确认时误按 `Control+V` 贴入外部系统剪贴板内容；
  - 发布确认 `_publish_already_done()`、发布轮询与 `_draft_still_pending()` 改为严格区分「草稿确实清空」与「接口/页面读取失败」（校验 HTTP 状态码、`urlparse` 主机名与精确草稿箱路径、滚动后 URL 复核及已加载空态证据），杜绝接口 500/429、草稿箱 503、风控跳转或加载中壳体被误判为「发布成功」。
- 新增 10 组真实无头浏览器 DOM/Fetch 与单元回归测试（覆盖 `tests/test_v680_answer_expansion.py`、`tests/test_prompt_relay.py`、`tests/test_browser_adapter.py`），并同步修复 `TestGetBrowserConcurrency` 线程所有权并发测试。

## v6.8.0 — 2026-12-26

### Added

- **知乎官方话题标签精准门禁与盐选会员折叠回答安全展开（`applications/zhihu_story/browser_utils.py`、`browser_dom.py`、`config/story.py`、`core/topic_selector.py`、`core/topic_ledger.py`、`workflows/zhihu.py`）**：
  - **问题页官方话题标签提取与 A/B 分层优中选优（0 大模型调用）**：在打开候选问题页时零额外开销提取顶部官方话题标签（`.QuestionHeader-topics`）与逐回答元信号（`is_paid_yanxuan`、`has_fiction_disclaimer`、`expand_state`）；新增 `classify_question_topics()` 与可配置标签集 `TOPIC_STORY_TAGS` / `TOPIC_EXCLUDED_TAGS`（精确词集匹配、强故事标签优先于附带排除标签），直接一票否决娱乐八卦、明星人物评价、影视综艺、语录摘抄等非故事题（含作者反向召回 `author_pool` 全渠道同口径拦截，杜绝再选出《马蓉》《黄渤》《句子》类非故事题）；**保留** `情感`/`婚姻`/`职场`/`悬疑` 等泛标签进入展开实证（不第一轮一刀切误杀），并在终选 `select_best_verified()` 中跨池按「全局近重复过滤 → A 档明确故事标签优先于 B 档泛标签 → 实时流量机会分 `S` / 探索配额」优中选优；
  - **盐选会员折叠回答安全展开与双层 300 字预览阈值**：升级 `_EXPAND_FIRST_COLLAPSED_JS`、`_PRIMARY_ANSWER_JS`、`_VISIBLE_ANSWERS_JS` 为统一受限展开逻辑，安全兼容普通长答与盐选可展开正文（严格限定在单条回答 `.RichContent` 内、拦截购买/开通会员/付费预览容器与祖先 `data-action` 属性、避开评论区与外部链接、每条回答至多点一次、展开后按回答 ID 防 DOM 重排回查），同时针对仍停留在盐选付费预览卡片（`is_paid_yanxuan=True` 且 `expand_state="paid_preview"`）的回答按双层 300 字门槛放行（仍严验年龄感知赞门槛与完整叙事证据），不再误杀日增十万 PV 的高热盐选故事题；决策遥测 `topic_decisions.jsonl` 与 `topic_ledger` 同步记录 `topics`、`topic_tier`、`expand_state` 与 `is_paid_yanxuan`。
- **独立「人工接力 / Prompt 工作台（Prompt Relay）」模块（`core/prompt_relay.py`、`webui/relay_api.py`、`webui/static/relay.js`、`webui/static/index.html`、`webui/static/style.css`、`webui/server.py`、`webui/browser_tasks.py`、`webui/run_manager.py`、`applications/zhihu_story/browser_write.py`、`core/story_studio.py`）**：
  - **三步极简人工接力闭环（备料与体检全程 0 大模型调用）**：在控制台左侧模式切换新增独立「人工接力」工作台——①「⚡ 一键备料」（1–3 篇）自动复用精准话题标签选题与 `build_web_single_pass_prompt()` 封装完整盐选级 Prompt 卡片，持久化至 `data/state/relay_tasks.json`（满 50 张时仅安全淘汰已归档/已存草稿卡片，绝不静默删掉待处理或已修改稿件）；②「一键复制 Prompt」交由你自行在 Gemini Pro 等任意网页模型创作；③粘贴回正文后秒级完成本地知乎体排版（直角引号、纯数字分节与安全分节补救）+ 本地体检，有问题时自动生成可一键复制的同会话修订指令，确认后一键写入知乎草稿箱并无缝接入现有定时「发布草稿」；
  - **严格草稿安全、剪贴板竞争防护与幂等落账**：写入前双重校验知乎服务端草稿与编辑器未同步内容（发现已有其他人工草稿立即中止并报冲突，绝不覆盖；发现同指纹草稿幂等复用）、以 Markdown 渲染后 HTML 一致计算全文指纹校验落盘、采用捕获阶段 `paste` 事件守卫防止外部修改系统剪贴板导致误贴错误正文、采用按卡片与修订号固定的 `.md` 文件名与按 `manual_relay + session_id + qid` 去重的台账记录保证故障恢复零重复落账，归属演进链路记为 `channel="manual_relay"`；前后端全链路维护任务修订号 `revision` 并发保护、切卡本地编辑缓存与空正文/脏正文禁存保护。
- **可选自动化「人工接力备料」定时任务（`automation/model.py`、`automation/planner.py`、`automation/executor.py`、`webui/static/automation.js`）**：新增 `prepare_relay`（默认关闭、不改变旧用户升级后的 `plan_fingerprint` 避免中途重排、每日配额上限 3 篇、零大模型路由依赖、拒绝 `dry_run` 防演练建卡、部分完成按实产篇数记账）。
- 新增 81 项 v6.8.0 专项回归与离线无头浏览器 DOM 验证（`tests/test_v680_topic_precision.py`、`tests/test_v680_answer_expansion.py`、`tests/test_prompt_relay.py`、`tests/test_relay_api.py`、`tests/test_automation_relay.py`），覆盖标签门禁与跨池排序、盐选安全展开与付费拦截、剪贴板防竞争、版本并发与故障幂等、浏览器统一准入互斥及自动化计划指纹兼容。

### Changed

- `webui/browser_tasks.py` 与 `webui/run_manager.py` 接入统一原子任务准入锁（`try_acquire_browser_task` / `release_browser_task`），确保人工接力备料/存草稿与工作台 `TaskRunner`、自动化任务严格互斥，杜绝并发抢占浏览器 profile。
- `applications/zhihu_story/browser_write.py` 的 `get_draft_content()` 支持 `raise_on_error=True`，明确区分「服务端无草稿」与「草稿查询失败」。

## v6.7.1 — 2026-12-26

### Added

- **网页端全链路被动观测、快败与禁止误重试护栏（`web_drivers/deepseek_auth.py`、`web_drivers/deepseek.py`、`web_drivers/base.py`、`web_drivers/browser_pool.py`、`web_drivers/account_status.py`、`webui/run_manager.py`、`automation/executor.py`、`automation/scheduler.py`）**：
  - 升级 `DeepSeekAuthObserver` 监听 `request` / `requestfailed` / `requestfinished`（关联轮次序号防止旧轮延迟事件串扰），被动识别官网风控与业务状态码：IP 限流 `40029`（`WebRateLimited`）、人机验证 `40303/40304` 与 AWS WAF `405/202` / Cloudflare `403/429` 网关验证头（`WebVerificationRequired`）、PoW 失败 `40300/40301`、`/api/v0/chat/completion` 业务码（`3/5/11/15` 及非 `0/22`）及 HTTP `5xx`（在 SSE/JSON 解析前即时快败），精准区分停用 `40012` 与禁言 `50006`；
  - 新增 `WebGenerationTimeout` 与 75 秒首响应超时快败（`no_first_response`，叠加累计 `response_seen` 防中途闪空误判）、DeepSeek 发送确认检查 `_confirm_sent()`（严格受 `WEB_ALLOW_AUTOMATIC_RESEND` 约束且在途请求已发时不重复点击）以及页内 toast 异常识别（收紧中文正则，不把「人机验证成功」误判为拦截）；超时与未确认发送仅记录脱敏结构化诊断，绝不输出 Token、提示词或完整 URL；
  - 新增任务级 `no_retry` 护栏并贯通 `Story Studio`（含首稿/修订超时）→ `TaskRunner`（含 watchdog 超时）→ `automation/executor.py` → `automation/scheduler.py` 与熔断恢复探测 `_schedule_circuit_probe()`：网页生成超时或模型限额不再盲目安排 20 分钟自动重试或冷却探测，而 `WebRateLimited` / `WebVerificationRequired` / `WebPromptNotConfirmed` / `WebAccountRestricted` / `WebLoginRequired` 透传并触发 `NeedHuman` 立即暂停。
- **无编号完整长稿确定性分节补救（`core/zhihu_format.py`、`core/story_studio.py`）**：新增严格幂等的 `auto_insert_section_numbers()`，仅针对原始稿已满足篇幅底线、无硬伤且通篇漏写 `0` 个分节符的完整长稿，在精炼导语后按自然非对话段边界插入纯数字分节 `1`、`2`、`3`…（绝不改写正文、绝不垫高短稿绕过篇幅门禁、绝不丢失 API 已核实审稿问题、不干预半残分节稿），消除元宝 / DeepSeek 产出 3,400–4,800 字完整长稿因漏标纯数字分节被误杀的问题。
- 新增 25 项 v6.7.1 专项与 Codex 审计反例回归测试（`tests/test_v671_web_resilience_and_format.py`），覆盖被动观测器、共享浏览器线程所有权、禁重发、全路径 `no_retry`、脱敏错误传播、验证状态映射、Cookie 净化、篇幅放宽、章节补救门禁与幂等单换行修复。

### Changed

- **单任务合并为单次浏览器生命周期与线程所有权保护（`web_drivers/__init__.py`、`web_drivers/browser_pool.py`、`web_drivers/account_status.py`、`web_drivers/text_chat.py`、`web_drivers/{deepseek,doubao,yuanbao,kimi,qianwen,chatglm,aizex}.py`、`webui/run_manager.py`、`webui/api_setup.py`、`automation/executor.py`）**：
  - 任务前网页登录预检通过 `web_llm_logged_in(use_shared_browser=True)` 直接复用当前任务线程的共享浏览器上下文（对元宝 / DeepSeek / 豆包等七家驱动均生效），消除「预检冷启关一次 Edge、1 秒后正式执行再冷启第二次 Edge」的异常浏览器抖动，同时保持所有驱动单测入口可替换性；
  - 共享浏览器与驱动单例登记所有者线程（`reset_driver` 默认 `only_if_owner=True`、`close_shared_browser(only_if_owner=True)`），阻止跨线程使用或误关其他任务线程的活跃浏览器；`/api/setup/status` 被动缓存 TTL 由 15s 提升至 120s 并同步记录 `challenge` / `rate_limited` 检查结果。
- **浏览器 Cookie 净化与本机 Edge UA 版本对齐（`applications/zhihu_story/browser_session.py`、`applications/zhihu_story/browser_utils.py`）**：
  - `load_storage_state()` 改为仅对未过期的知乎域 Cookie 兜底补缺并规范化 `expires=None/0`，彻底停止跨重启回填网页大模型站点临时会话 Cookie（如 `HWWAFSESID`、`HWWAFSESTIME`、`ds_session_id`、元宝会话 Cookie），读取现有 Cookie 失败时跳过补入并如实记录补入条数；
  - 无头模式 `_CLEAN_EDGE_UA` 动态检测本机安装的 Edge 主版本号（自动对齐本机 Edge 版本），不再写死旧版 `Chrome/151`。
- **放宽常规故事篇幅区间并强化漏分节修订提示（`core/story_length.py`、`core/story_studio.py`）**：常规故事篇幅策略调整为 `floor=3000`、`hard_floor=2600`、`ceiling=15000`、`target=(4500, 7500)`（显式篇幅题与 `<2600` 硬底线不变），避免 9,000–12,000 字优质长稿因旧 7,800 字上限被误杀，也避免 3,000–3,400 字紧凑好稿被误判偏短。

### Fixed

- **修复任务超时/模型无输出被伪装成「故事正文为空；常规故事不足2600字」质量错误及敏感上游正文透传风险（`core/story_studio.py`）**：新增 `_generation_failed_result()` 独立上报 `GENERATION_FAILED` 与脱敏原因（仅保留阶段、异常类型与 HTTP 状态码，不暴露上游原始响应正文）。
- **修复知乎体排版在收引号后逗号处拆出孤立逗号段及句中误换行（`core/zhihu_format.py`）**：禁止在收引号后紧跟 `，,、；;：:。！？…` 时断段；将 `_merge_broken_single_newlines()` 前置于引号标准化并严格跳过 Markdown 标题/列表/引用/代码块与独立对话起始行，保证完整幂等。
- **修复预检包装器吞掉 `WebRateLimited` / `WebVerificationRequired` 与通用账号检查将验证异常误归为 `unknown` 的缺陷（`web_drivers/__init__.py`、`web_drivers/account_status.py`、`webui/api_setup.py`）**。

## v6.7.0 — 2026-12-25

### Added

- **第一性原理三阶段选题决策引擎（`core/topic_selector.py`、`config/story.py`）**：遵循奥卡姆剃刀原则，将原有 8 层标题黑白名单 / 复合正则 / 九赛道硬权重 / 四套冷却乘数 / 双重终选彻底精简并重构为单一、清晰、模块化的三阶段闭环（全程本地计算，**0 额外 Web LLM 发送、0 模型 API 调用**）：
  - **阶段 1 · 多源召回（`recall_candidates` + `allocate_verify_batch`）**：打破单领域 `domain=1000031` 回音室，并行合并「热题雷达 + 创作中心推荐页 DOM + 优质故事作者反向召回」三条来源，按规范 `qid` 去重合并且保留实时流量；每轮 5 页预算默认按 **3 实时流量 + 2 探索来源**（推荐页与作者池交替，不足自动互补）分配；召回阶段只保留 3 条硬排除（已答/草稿/不可答与雷达 `have_answer=True` 全局同步、明确不可答、显式短篇幅微题），不再因标题词误杀或降权历史爆款题。
  - **阶段 2 · 多回答实证（`verify_question_answers` + `browser_utils._VISIBLE_ANSWERS_JS` + `browser_dom.get_visible_answers`）**：在已打开的问题页零额外开页读取前 3 条独立可见回答（先按 `answer_id` 去重再截断、先读发布时间再展开并做有界正文稳定检测）；只要存在高互动真实叙事故事回答即通过实证并选最佳故事回答作为参考素材（即便首答是书单而第 2 答是高赞故事也不误杀）；以**年龄感知互动门槛**（近 7 天 / 近 30 天 / 成熟回答恒定标准，不把「编辑于」冒充首次发布）取代随重试次数自动降标。
  - **阶段 3 · 统一机会排序 + 单一本地去重 + 透明探索配额（`select_best_verified` + `rank_candidates_unified`）**：实时流量候选按匹配窗口的统一公式 `S = daily_pv / sqrt(1 + daily_new_answers)` 排序（召回阶段一次定型、缺失竞争值按池中位数且不低于 2.0 保守填补，不因无关候选淘汰引发排名反转）；缺实时 PV 的探索候选独立按近期故事互动排序，每 3 轮触发一次透明探索配额（`TOPIC_EXPLORE_EVERY_N = 3`，且要求存在非重复探索候选）；以单一本地字符 3-gram Jaccard 相似度规则（同时对照近期稿件与本批 `batch_texts`）在机会分相近（top 20%）候选中优先选重复度更低的题目。
  - **优质故事作者自举反向召回与决策遥测（`data/state/story_authors.json`、`author_topic_cache.json`、`topic_decisions.jsonl`）**：开启叙事故事实证时自动采集高赞（≥500 赞）故事回答的公开作者页作为低频反向召回种子（6 小时磁盘缓存、每次最多扫 2 位、严格要求含 `/question/<qid>` 链接且解析万单位赞同）；每轮完整记录各来源召回量、通过与被淘汰候选及淘汰原因、胜出模式与机会分至 `topic_decisions.jsonl`（自动滚动保留最近 500 条），支撑 7 日对照复盘。
- 新增 22 项 v6.7.0 专项回归测试（`tests/test_v670_topic_selector.py`），覆盖历史真实爆款无误杀放行、多源合并与 3+2 预算分配、多回答实证与年龄感知门槛、统一公式 `S` 与排名不变性、Codex 审计反例（真实仓库文档/教程/测评拦截、跨窗口零污染、`have_answer` 全局排除、取消异常传播与页面释放、微题屏不无限刷新、Web 非法配置零额外发送、裸 `/answer/` 防错认）。

### Changed

- **大减法清理历史补丁层与重复评分**（`config/story.py`、`core/topic_strategy.py`、`workflows/zhihu.py`、`workflows/base.py`、`workflows/workflow_batch.py`、`story_scoring.py`、`core/detectors.py`、`applications/zhihu_story/prompts.py`）：
  - 删除 `STORY_INCLUDE_KEYWORDS`、`STORY_EXCLUDE_KEYWORDS`、`STORY_DOWNWEIGHT_KEYWORDS`、`STORY_DOWNWEIGHT_FACTOR`、`TOPIC_TYPE_PRIOR_ENABLE`、`TOPIC_TYPE_PENALTY`、`TOPIC_TRACK_WEIGHTS`、`TOPIC_TRACK_STRATEGY_ENABLE`、`TOPIC_REALISTIC_FILTER_ENABLE`、`TOPIC_GENRE_COOLDOWN_ENABLE`、`TOPIC_BATCH_MAX_PER_TRACK`、`TOPIC_BATCH_MAX_HORROR`；`ENABLE_STORY_FILTER` 收敛为「问题页回答内容叙事故事实证」开关；
  - `core/topic_strategy.py` 收敛为纯赛道标签分类器 `classify_track()`，仅服务于 Story Studio 写作技法锚点与复盘统计，彻底退出选题准入与排序；
  - 移除 `ZhihuWorkflow._topic_prior_multiplier`、`_apply_track_strategy`、`_apply_story_filter`、`_ai_pick_best`、`all_horror` 特例回退及 `BatchGenerationMixin._apply_prior_to_scores`（`TOPIC_PRIOR_IN_SCORE = False`），消除单篇与批量路径的双重/三重偏好叠加；`story_scoring._local_screen_candidates()` 统一委托 `topic_selector.rank_candidates_unified()`；
  - 批量单轮精选（`_collect_materials_single_style`）向下透传本批 `batch_texts` 并在成稿对象保留逐篇 `topic_meta`（发布落账一并写入 `q_decision_mode`、`q_opportunity_s`、`q_ref_likes`、`q_ref_age_days`）；同步将 `core/topic_selector.py` 登记入 `core/writing_sources.py` 并更新 [docs/AUTOQUILL-EVOLUTION.html](docs/AUTOQUILL-EVOLUTION.html)。
- **强化正文叙事故事实证与 Web 零发送兜底**（`core/topic_radar.py`、`story_scoring.py`、`core/originality.py`）：
  - 升级 `is_narrative_story_reference()`，在剥离 Markdown 前拦截代码块、表格、多级标题和教程清单，结合中文正文比例、说明文词密度、跨段落人物主体及对话/强场景推进证据，可靠拦截技术文档、操作教程、商品测评与书单（同时保留移动端短段对话与强叙事独白故事）；收敛 `_MICRO_TITLE_RE`，不再误杀「婚礼上哪一句话让你决定离开？」等自然故事问句；
  - Web 路由下 `WEB_TOPIC_SCREEN_MODE`、`WEB_BATCH_SCORE_MODE`、`WEB_ORIGINALITY_MODE` 均改为 fail-closed（仅显式 `"llm"` 才调网页模型，任何默认/空值/拼写错误配置严格 0 次额外网页发送）。

### Fixed

- **修复热题雷达跨时间窗口指标拼接与零流量被周数据掩盖问题**（`core/topic_radar.py`、`core/topic_selector.py`）：新增 `_paired_daily_metrics()` 成对按同一窗口提取并折算 `daily_pv` 与 `daily_new_answers`（小时新增回答按同口径 ×14、周按 ÷7、当日显式 `new_pv=0` 不回退周流量）；`_daily_upvotes()` 缺失新增赞时返回 `None`，不再拿累计赞同冒充日增赞同；下游严格区分 `daily_new_answers=None` 与缺键，彻底杜绝跨窗口旧字段回填污染。
- **修复取消/交互异常吞没、页面泄漏与粗采批量全微题无限刷新**（`workflows/zhihu.py`、`workflows/base.py`）：并行提取、滚动补池、串行提取与纯净模式统一优先重抛 `WorkflowCancelled` / `WebInteractionError`，并行提取外层 `finally` 关闭全部未关闭候选页；`collect_materials_batch()` 全微题屏正确记录访问并累加空轮计数，防止外层无限刷新；`_call_optional_kwargs()` 改用签名绑定筛选参数，不再捕获并重复执行内部 `TypeError`。

## v6.6.9 — 2026-12-25

### Added

- **高转化赛道分类、选题准入与防同质化轮动冷却引擎（`core/topic_strategy.py`、`config/story.py`）**：
  - **九大精细赛道体系（`classify_track`）**：彻底拆分「现实心理悬疑」（枕边人秘密、婚姻/原生家庭反常细节、老宅/规则怪谈、人性反转）与纯「恐怖灵异」（传统鬼故事/民间恐怖）；独立识别四大高转化核心赛道（`清醒大女主`、`现实心理悬疑`、`职场爽文`、`都市轻奇幻`）与两大已验证爆款辅赛道（`古言权谋`、`双男主`），不再把高赞大女主/职场/微脑洞题混入 `其他` 大杂烩；
  - **升级版现实向选题准入（`matches_story_topic`）**：在兼容 `STORY_INCLUDE_KEYWORDS` 白名单与黑名单的基础上，新增「现实场景词 × 冲突/反转/反击词」复合匹配，放行知乎高赞的现实婚姻心理悬疑、反套路清醒大女主、职场反杀与都市轻奇幻自然问句，同时以非故事问答防火墙拦截数码测评、教程、书单与时政问答（提取端继续由 `≥1200` 字叙事参考门禁兜底）；
  - **赛道战略权重 + 近 N 篇防连发冷却 + 批次多样性配额（`diversify_batch`）**：通过 `TOPIC_TRACK_WEIGHTS` 对四大核心赛道适度加权、对纯 `恐怖灵异` 显式降权（`0.45×`）并实施近 10 篇严限频冷却（`0.35×`）；对所有常规赛道实施连续同赛道降温、近 12 篇占比上限（`≥33%` 降权 `0.55×`）与冷门核心赛道探索奖励（`1.12×`）；每批 5 题并行提取强制跨赛道分散（普通赛道最多 2 席、恐怖灵异最多 1 席），并在热题雷达仅剩纯恐怖灵异时自动补充扫描 DOM 推荐池。
- 新增 11 项 v6.6.9 专项回归测试（`tests/test_v669_topic_strategy.py`），覆盖赛道分桶、现实向准入与非故事防火墙、恐怖灵异严限频、连发与占比冷却、批次多样性、不可回答题持久化落账（且不污染赛道冷却）、全恐怖池 DOM 回退、Web 本地筛选一致性与四大黄金赛道写作锚点。

### Changed

- **反馈闭环、Web 本地优选与写作锚点全面对齐九大精细赛道**（`core/feedback_loop.py`、`workflows/zhihu.py`、`story_scoring.py`、`core/story_studio.py`、`core/topic_ledger.py`、`applications/zhihu_story/prompts.py`）：
  - `topic_like_multiplier()` 切换为按 `classify_track()` 聚合 7 日实测赞同，使真实高赞的 `清醒大女主` 与低表现 `恐怖灵异` 各自独立统计，不再错位互相拉分；
  - `ZhihuWorkflow._remember_topic()` 与 `topic_ledger.record()` 持久化记录 `q_track`，便于后续复盘各赛道真实表现；
  - Web 模式 `_local_screen_candidates()` 与 `_extract_auto_parallel()` 统一消费赛道战略与冷却乘数，消除“雷达已降权、筛选端又把鬼故事顶回第一”的口径分裂；
  - Story Studio `_genre_craft_cue()` 与 API 选题提示 `QUESTION_SCREEN_PROMPT` 全面对齐 2026 知乎四大核心赛道（现实心理悬疑 / 反套路清醒大女主 / 职场写实爽文 / 都市轻奇幻）专属写作锚点。
- 同步更新离线交互演进图谱 [docs/AUTOQUILL-EVOLUTION.html](docs/AUTOQUILL-EVOLUTION.html) 至 `v6.6.9`。

### Fixed

- **修复并行自动选题未持久化记录「撤销删除 / 编辑回答」废题的历史缺陷**（`workflows/zhihu.py`、`core/topic_ledger.py`）：
  - 此前默认并行提取路径（`_extract_batch_parallel`）在检测到「撤销删除」「查看我的回答」「编辑回答」时未写入 `topic_ledger`，串行路径也仅记录「已发布过回答」，导致每次运行反复重开同一批不可回答旧题（浪费多轮批次与几十秒加载）；现统一通过 `_record_unanswerable_if_permanent()` 持久化记入台账（标注 `source="unanswerable"`，跨轮自动跳过且绝不污染赛道冷却计数）。

## v6.6.8 — 2026-12-25

### Added

- **轻量化路由、网页发信与登录统计（`core/route_metrics.py`、`core/llm_route.py`、`automation/scheduler.py`、`webui/automation_api.py`）**：
  - 新增纯本地、零网络、线程安全的原子计数与 14 天滚动持久化模块 `core/route_metrics.py`（落盘至 `data/state/route_metrics.json`，已纳入 `.gitignore` 排除，严格不记录任何提示词、正文或账号凭证）；
  - 在 `route_scope()` 新增上下文事件标签 `event_scope()` / `current_event()`，接入 `automation/executor.py`、`webui/run_manager.py`、`web_drivers/base.py`、`llm_client.py`、`web_drivers/deepseek.py`、`web_drivers/deepseek_auth.py`、`web_drivers/account_status.py` 与 `webui/api_setup.py`，精准统计网页路由 vs API 路由总次数、按事件细分（全链路撰写 / 回复评论 / 打卡互动 / 发布草稿 / 手动任务 / 账号检查 / 登录引导）、网页版发消息数（区分新开对话与复用会话）、API 请求数、登录状态检测数、主动触发登录数及登录失效/HTTP 429 限流拦截数；
  - 新增接口 `GET /api/automation/route-stats` 并在 `/api/automation` 状态快照中附带 `route_stats`，前端「自动化」界面新增**「路由与调用统计」**轻量化监控卡（支持今日 / 近 7 天切换、零 API 串台徽标、四项核心指标、按事件细分表与可折叠最近轨迹）。
- **交互式项目演进图谱（`docs/AUTOQUILL-EVOLUTION.html`）**：梳理自 V1.0.0 至 v6.6.8 的 89 个真实演进版本，采用纯离线单文件图解化设计（六大时代互动路线图 SVG、四组前后对比跃迁卡、各月版本密度柱状图、四维能力速览表及可搜索/按时代筛选的版本档案）。
- 新增 9 项 v6.6.8 专项回归测试（`tests/test_v668_route_metrics_and_lead_hygiene.py`），覆盖真实线上导语标签泄漏复现与剥离、括号/加粗/独立行/正文标签变体清理、正常正文名词保护、Studio 零二次发送清洗及路由/发信/登录统计聚合与接口暴露。

### Fixed

- **彻底消除故事开篇「导语：」等结构标签泄漏**（`core/story_text.py`、`core/zhihu_format.py`、`core/story_studio.py`、`story_prompt.py`、`applications/zhihu_story/prompts.py`）：
  - 根因修复：针对模型偶发把提示词里的结构词「导语」「引子」「正文」照抄进正文首行（如 `导语：我嫁进侯府头一夜…`）导致发布稳定性波动的问题，在全链路提示词中显式禁止输出「导语：」「引子：」「正文：」等结构标签字样，明确导语即正文前几段自然开篇；
  - 确定性兜底：新增纯本地零 LLM 的 `strip_structural_labels()` 并接入 `format_zhihu_story()` 与 `clean_story_output()`，确定性剥离文首 `导语：` / `【导语】` / `**导语**：` / `开篇导语：` / `引子：` / `楔子：` / 独立 `导语` 行、第 1 节前后 `正文：` / `【正文】` 以及文末独立 `（完）`/`全文完` 标签，同时严格保护「导语写得太烂…」「引子点着了…」「「导语：别信他。」」等正常正文不被误伤；Studio 体检基于清洗后首行判定 `_BAD_OPENING`，避免因模型偶发输出 `【导语】` 浪费额外网页发送。
- **修复「自动化」页面顶栏胶囊状态空白与运行器重复实例化**（`webui/static/automation.js`、`webui/run_manager.py`）：`renderAutoState()` 补齐顶栏 `今天 / 下次 / 时段` 三个状态胶囊的实时渲染（修复此前长期停留在 `-` 的缺陷），并清理 `webui/run_manager.py` 末尾重复的 `runner = TaskRunner()` 语句。

## v6.6.6 — 2026-12-24

### Added

- **知乎体标准化排版引擎与格式自查器（`core/zhihu_format.py`）**：新增纯本地零 LLM、严格幂等的确定性排版管线 `format_zhihu_story()` 与 `zhihu_format_audit()`，并登记入 `core/writing_sources.py`：
  - **对话直角引号标准化**：自动将成对弯引号 `“...”` 转为知乎体直角引号 `「...」`，引号内嵌套单引号 `‘...’` 转为 `『...』`，同行成对含中文直双引号转 `「...」`，原样保留系统/群公告提示 `【...】`、书名号 `《...》` 与未闭合异常引号；
  - **纯数字分节归一化**：自动将连续 `01`/`02`、`1、`、`1.`、`【1】`、`〖1〗`、`第1节`/`第一章` 等非标准分节符归一为纯数字独占一行 `1`、`2`、`3`…（不误伤倒计时或正文内数字）；
  - **移动端短段、顶格写与对话独立成段**：自动剥离全角/半角缩进（顶格写）、清除装饰分隔线、统一段落空行，并在外层完整句末/收引号安全边界拆分超 85 字的移动端砖墙段（目标每段 ≤72 字），同时自动分离黏连在一起的不同说话人对话，严格保护「前半句。」他喊，「后半句。」插叙不被切裂；克制非对话区泛滥的 `——`（保留对话内打断破折号）。
- 新增 10 项 v6.6.6 专项回归测试（`tests/test_v666_zhihu_format.py`），覆盖真实线上 v6.5 样本的直角引号与嵌套引号转换、对话独立拆分、中段插叙保护、分节符归一化、富文本纯数字分节加粗、导语过长检测与知乎短段防误伤。

### Changed

- **全链路提示词与篇幅分节契约对齐知乎体规范**（`core/story_studio.py`、`core/story_length.py`、`story_prompt.py`、`applications/zhihu_story/prompts.py`、`docs/YANXUAN-STORY-CRAFT.md`、`docs/WRITING-STRATEGY.md`）：
  - **导语 + 千字一钩 6–8 节节奏**：常规篇幅目标升级为 **4,500–6,200 字**（宽容上限 `7,800` 字，下限门禁保持 `3,400`/`2,600` 字；6–8 节 × 每节 550–850 字，每 600–900 字留小高潮或转折钩子）；第 1 节前确立 100–160 字短段导语（「起→承→转→钩子」，前 30–50 字定生死、前 300 字亮明谁在说话、前 500 字明主角动机），并在 Studio 本地体检新增导语过长软提示（`>280` 字）。
  - **标点排版与情绪呈现规范**：全链路提示词统一强调第一人称「我」贯穿、对话一律用直角引号 `「」`/`『』`（系统提示可用 `【】`）、顶格写/每段 1–3 句/段落空行/对话独立成段、禁止用形容词替读者解释情绪（改用台词交锋与行动后果）；调整 `_choppy_paragraph_ratio()` 仅拦截 `≤10` 字的极端五字碎句水文，不再误伤知乎体 15–50 字标准短段；Studio 评判版本升级为 `v6.6.6-zhihu-spec`。
- **Studio 落盘与知乎富文本编辑器排版对齐**（`applications/zhihu_story/browser_utils.py`、`applications/zhihu_story/browser_write.py`、`core/story_studio.py`）：
  - `story_markdown_to_html()` 自动识别连续纯数字分节行（`1`、`2`、`3`…）并渲染为加粗 `<p><b>1</b></p>`，在知乎编辑器与手机端呈现清晰的分节层次；
  - Story Studio 候选成稿与 `publish_story()` 写入知乎草稿前均自动执行 `format_zhihu_story()`，保证每篇 Studio 存盘稿与所有模式发布到知乎的草稿均符合知乎体排版规范（元内容/JSON 泄漏仍原样交硬门禁拦截）。

## v6.6.0 — 2026-12-24

### Added

- **单源不可变双路由隔离层（`core/llm_route.py`）**：新增 `route_scope()`、`current_route()`、`require_api_route()`、`require_web_route()` 与 `RouteIsolationError`，在任务启动前将本次运行的路由（`web` 或 `api`）冻结至线程/协程上下文（并向线程池传播），禁止嵌套切换相反路由。
  - 选择网页路由（`web`）时，全仓库 HTTP API 出口（`llm_client`、`story_generation`）硬拦截所有模型 API 发包，严格零 API Token 消耗（仅人工点击连通性测试通过 `allow_explicit_api_probe()` 例外）；
  - 选择 API 路由（`api`）时，全仓库网页模型驱动入口（`web_drivers.get_driver` / `create_driver` / `generate_isolated`）硬拦截，控制台 `/api/setup/status` 仅读取内存缓存而不再拉起浏览器探活网页版模型站点。
- **网页端限流与未确认发送显式停止异常（`WebRateLimited`、`WebPromptNotConfirmed`）**（`web_drivers/browser_pool.py`、`web_drivers/deepseek_auth.py`、`web_drivers/account_status.py`、`webui/run_manager.py`、`automation/executor.py`）：
  - 统一识别 HTTP `429` / `42900` 与页面「请求过于频繁 / rate limit」提示，透传至任务终态与自动化调度器并映射为 `NeedHuman` 立即暂停，不再被吞掉或触发 20 分钟自动重试；
  - 发送操作（Enter / 发送按钮）状态未确认且禁止自动重发时，立即抛出 `WebPromptNotConfirmed` 并标记会话损坏，避免向网页重复提交同一提示词。
- 新增 17 项 v6.6 专项回归测试（`tests/test_v66_light_harness_isolation.py`），覆盖双路由硬隔离、原子化 KB 凭据防混拼、零自动删会话、零私有删除接口、单页串行上限、防重复提交、限流直达 `NeedHuman` 暂停、单会话 1–2 次发送轻量化与长篇滑动窗口原创检测。

### Changed

- **网页端写作流水线彻底轻量化（单页、单会话、每篇 1–2 次发送）**（`core/story_studio.py`、`story_scoring.py`、`core/originality.py`、`config/story.py`、`workflows/base.py`、`workflows/workflow_batch.py`）：
  - **Studio 网页单会话轻量化模式（`rubric_version = "v6.6-light-harness"`、`execution_mode = "web_light_single_session"`）**：取消网页模式独立策划轮与多开独立复核页，将 v6.5 盐选前百字强钩、文学去量化、题材真味锚点（`_genre_craft_cue`）与净化后的作者声口融合为单次成稿提示（`build_web_single_pass_prompt`）；成稿后由增强的本地确定性体检（`deterministic_studio_check`，覆盖内容洁净度、篇幅/章节结构、去量化检测、公文拍桌开篇模板、机械碎句换行比与滑动窗口原创度）自动把关；仅在命中具体问题时在同一会话内发第 2 轮定向修订（会话意外断开时自动回退携带原稿的独立局部修订）。单篇网页发送次数由原先 6–11 次压降至 **1–2 次**，同时完整保留 API 模式独立多阶段审稿链路。
  - **网页端辅助环节本地化**：新增配置 `WEB_TOPIC_SCREEN_MODE = "local"`、`WEB_BATCH_SCORE_MODE = "local"`、`WEB_ORIGINALITY_MODE = "local"`，网页模式下选题池筛选、批量打分与原创性审核默认走零网页调用的本地确定性引擎（并扩展 `core/originality.py` 为覆盖全文的滑动重叠窗口，消除超长稿件中段盲区）；批量质量优先模式移除重复二次全局选题筛查。
- **规范化网页端合规去风控底层原语**（`config/story.py`、`web_drivers/base.py`、`web_drivers/deepseek.py`、`web_drivers/doubao.py`、`web_drivers/parallel.py`）：
  - 默认 `WEB_AUTO_DELETE_SESSION = False`、`WEB_PRIVATE_API_ENABLED = False`、`WEB_ALLOW_AUTOMATIC_RESEND = False`、`WEB_MAX_ACTIVE_PAGES = 1`、`WEB_STORY_MAX_SENDS = 2`、`WEB_MIN_SEND_INTERVAL_SECONDS = 4.0`，DeepSeek 默认 `parallel_tabs = 1`；
  - 正常任务结束、批量切篇与 `reset_driver()` 仅关闭本地标签页、保留平台聊天历史，默认不再自动触发远端删会话或读取页面 `localStorage.userToken` 调用未公开删除接口；
  - 单页连续发送前加入温和节拍缓冲（`_pace_before_send`），禁止同账号多标签并发压测与响应中断后的隐式自动重发；任务运行期间 `/api/mode` 禁止中途切换路由（返回 HTTP 409）。

### Fixed

- **彻底移除跨路由降级与半配置凭据混拼风险**（`llm_client.py`、`workflows/workflow_generation.py`、`applications/zhihu_story/author_profiler.py`）：移除 Web→API 降级与 API→Web 交互切换；`resolve_kb_llm_config()` 改为严格原子束解析，阻止 KB 独立 Key 拼接到主服务商 URL、主 Key 拼接到不同源 KB URL 及 `author_profiler` 丢失 KB `extra_body` 等跨服务商串台问题。
- **修复回复评论 API 模式三元组解包缺陷与异常吞咽链**（`applications/zhihu_story/reply_task.py`、`applications/zhihu_story/checkin_task.py`、`applications/zhihu_story/comment_fallback.py`、`main.py`）：修复 `reply_task.ask_llm()` 在 API 模式把 `(content, elapsed, error)` 整元组转字符串导致耗时数字被误解析为候选编号的问题；打通 `checkin_task`、`comment_fallback`、`workflows/base.py` 与 CLI 批量入口对 `WebInteractionError` / `WorkflowCancelled` 的显式透传，并为 CLI 连续失败增加安全上限。

## v6.5.0 — 2026-12-23

### Added

- **文学去量化本地硬检测器（`check_numeric_overload`）**（`core/detectors.py`、`core/story_text.py`、`core/story_studio.py`）：针对 AI 写作根深蒂固的“论文/笔录数字癖”，新增纯本地去量化检测并接入 Story Studio `deterministic_studio_check()`。跳过独立章节编号、自然成语口语（如一瞬间、三言两语、千万别、110、两个人等）与题目显式点名的数字，精准拦截开篇前 220 字具象数字过载（`≥2` 处）及全文具象/审计笔录型数字过密（钟表时刻如「上午十点二十」、编号序数如「第七号/第三十七页」、份票人数如「十一双/八票/四十七份/二十几号人」、精确时长与年份金额如「四个小时/1958年/四十七万」），命中后带具体问题词自动送入精修定点改写成有画面感的文学口语。
- 新增 8 项 v6.5 专项回归测试（`tests/test_v65_hooks_and_antiquant.py`），覆盖真实线上数字过载样本拦截、自然口语与题目数字豁免、纯网页五步闭环复核（零 API 消耗）、新骨架防泄漏与作者签名清洗。

### Changed

- **二轮精读 11 篇知乎盐选爆款并重构「前百字引子 + 趣味起伏 + 题材真味」创作引擎**（`core/story_studio.py`、`applications/zhihu_story/prompts.py`、`story_prompt.py`、`config/builtin_general_profile.json`、`docs/YANXUAN-STORY-CRAFT.md`、`docs/WRITING-STRATEGY.md`）：
  - **前 30–100 字生死引子重构**：在第 1 节之前确立零数字、高转化短引子，内置 8 大盐选开篇引擎轮换（日常抓包撞见非人异象/微信群诡异提醒、异能怪规反讽、邪修破局骚操作、羞辱当场冷毒掀桌、一眼拆穿冒领、荒诞毒誓社死、错位修罗场、生死怪规循环），明确禁用「把一张印着 XX 声明/通知书拍在桌上，对方眼皮都没抬」公文起手；移除经典轮换表 `OPENING_STYLES` 中的「时间/数字断语起手」并替换为「异常反差切入」。
  - **全链路严守文学去量化与题材真味**：在策划、起草、复核、精修、批量评分、纯净模式及内置通用签名中确立「①前百字生死引子 → ②故事有趣带劲跌宕起伏 → ③自然顺畅的逻辑」三级优先级，明确禁用「伪造签字 + 假账本 + 录音笔/U盘 + 报警判刑」的干瘪普法流水线（严禁把灵异/鬼故事/言情强行写成民事纠纷或庭审笔录），要求前中段早给爽点/惊悚点与连环局势翻转；复核标准升级至 `v6.5-yanxuan-v2`，明确禁止复核为挑刺而逼稿件补钟表时刻或页码细节。
  - **进一步净化历史作者签名渲染**：`render_studio_voice()` 增补过滤旧签名中「短句+白描」「常用重复短句」「外化到身体反应」「用动作和对话直接替代心理描写」「偶现对方视角插叙」等条款，并在起草提示中确立题目题材与趣味性绝对优先于作者基调。

### Fixed

- **纯网页模式精修稿不再因 4 次预算卡死而失去复核或被丢弃**（`config/story.py`）：将 `STORY_STUDIO_MAX_WEB_SENDS` 默认从 `4` 提升至 `5`（完整支持「策划 → 起草 → 独立复核 → 精修 → 复核精修稿」五步闭环），保持 `STORY_STUDIO_HYBRID_API_AUX = False` 与 `WEB_FAILOVER_TO_API = False` 严格零 API Token 消耗。
- **补齐 v6.4/v6.5 故事骨架标题防泄漏拦截**（`core/story_text.py`）：扩展 `_STUDIO_SPINE_RE` 覆盖新旧全部 Studio 骨架栏目标题，避免模型误将策划骨架栏头写入发布正文。

## v6.4.0 — 2026-12-23

### Changed

- **基于知乎盐选高热爆款大面积重构故事写作架构、技能渲染与全套提示词**（`core/story_studio.py`、`applications/zhihu_story/prompts.py`、`story_prompt.py`、`config/builtin_general_profile.json`、`docs/YANXUAN-STORY-CRAFT.md`、`docs/WRITING-STRATEGY.md`）：
  - **策划与起草引擎升级**：将 Story Studio 骨架从“四个轻支点 + 单一转折 + 生活烟火余味”重构为盐选爆款结构（前 150 字零热身强钩入局、常规长篇 3–4 次分节筹码翻转与节尾钩子、快进无聊日常/特写高张力交锋、道具伏笔前埋后收、鲜明活人声口与潜台词对话、干脆痛快收束），明确禁用反复堆砌环境空镜、微动作白描（手抖/眼红/呼吸一滞/气味疤痕等）、无信息量家常问答与通篇五字碎句机械换行水文；按题目显式人称自适应视角，并从高赞参考提取纯抽象节奏/视角线索（不泄漏原文或情节）。
  - **作者技能签名注入净化**：`render_studio_voice()` 补入 `voice_signature`、`info_control`、`satisfaction_mechanics`、`reader_promises` 等核心叙事引擎字段，同时在不改动用户磁盘 JSON 的前提下自动剥离旧作者/通用签名中的 `P10/P50/P90` 统计配额、“用身体反应代替情绪”、“以视觉/触觉切断语言流畅性”、“少写心理/感叹号”等致僵机械条款；同步更新 `AUTHOR_PROFILE_PROMPT`、`GENERAL_PROFILE_PROMPT` 与内置通用技能 `config/builtin_general_profile.json`。
  - **审稿与精修标准纠偏（`v6.4-yanxuan-v1`）**：重塑 `build_review_prompt`、`build_polish_prompt` 与批量 `SCORE_PROMPT`、`QUESTION_SCREEN_PROMPT`，严厉扣分平缓单转折、微动作/场景注水、机械碎句换行与硬凹“生活烟火”收尾，精修阶段优先删注水、拉高戏剧冲突与反转落差；移除多样性台账提示中“本篇换个生活场景”的日常流牵引。
- **先写后发配对间隔真正随机化**（`automation/planner.py`、`webui/static/index.html`）：排班算法版本升级至 `sched=5`，将每组「全链路撰写 → 发布草稿」延迟从原先近乎固定的 25–35 分钟改为按可用窗口与下班撰写间距动态裁剪的 25–150 分钟分层打乱随机分布（精确到秒），严格保证先写后发顺序、发布最小间隔与不与下一班撰写碰撞；撰写失败补位顺延同样附带窗口内随机抖动。

### Fixed

- **网页版运行不再后台消耗 API Token**（`config/story.py`、`core/story_studio.py`、`workflows/workflow_generation.py`）：将 `STORY_STUDIO_HYBRID_API_AUX` 与 `WEB_FAILOVER_TO_API` 默认改为 `False`，并在 `_StudioCalls` 与 `GenerationMixin` 增加纯网页模式硬拦截；选择网页版（`LLM_MODE="web"`）时，策划、起草、独立复核、修订全链路严格走共享浏览器网页通道，不再因本机存在闲置 API Key 而悄悄扣费。
- **历史会话清理指纹与测试隔离同步**（`tools/ds_history_cleanup.py`、`tests/test_v62_topic_radar.py`）：收录 v6.4 新提示词指纹并将 v6.0–v6.3 旧指纹归入历史指纹集；为 `test_executor_forwards_order` 补齐浏览器 profile 占用桩，新增 9 项 v6.4 专项回归（`tests/test_v64_yanxuan_and_isolation.py`）。

## v6.3.0 — 2026-12-19

### Added

- **Studio 质量分进入可校准的事实链路**（`core/evolution.py`、`workflows/base.py`、`tools/growth_report.py`、`tests/test_v63_quality_loop.py`）：每次 Studio 复核的四维分、总分、门禁模式、`would_hold_strict`、结构问题与修订信息经白名单压缩后写入生成记录（不含正文引文、提示词或配置）；增长报告新增 `studio_gate` 汇总，按分档与影子门结论聚合真实固定成熟窗口指标，让 7–14 天后的门禁校准有可复核的配对数据。
- **雷达与 DOM 共用选题乘数**（`workflows/zhihu.py`）：抽出 `_topic_prior_multiplier`，雷达候选现在与 DOM 路径一样优先使用同龄 `topic_like_multiplier`，缺失时才回退旧题材先验，并同样应用题型先验与“求推荐”降权，避免仅靠机会分把低转化题型送进前五候选。
- 新增 10 项 v6.3 专项回归，覆盖结构暂缓与修订后放行、影子分持久化与隐私、增长报告分组、小样本题材先验、雷达/ DOM 乘数一致性和提示词题材适配。

### Changed

- **Studio 结构门落地**（`core/story_studio.py`）：质量门开启时，复核后仍低于常规稿 3,400 字下限或编号分节不足 4 节的稿件暂缓发布（先走既有的一轮局部修订）；起草契约明确 3,400/6,400 边界，修订提示要求保留或补齐 1–5 节编号。此前这两类问题仅属软提示，影子模式下仍可发布。
- **写作提示服从题目题材**（`core/story_studio.py`）：策划、起草与修订不再把日常烟火气当作所有题材的统一终点；仙侠、悬疑、爽文、治愈等各自兑现题目承诺的开场与结尾，不再强行改成生活流。作者签名白名单增加 `narrative_techniques`（最多 2 条，130 字/条）；本地多样性词表补齐古言、仙侠、悬疑等识别词。
- **题材先验抑制小样本噪声**（`core/feedback_loop.py`）：旧题材先验的最低样本数由 2 提高到 8，并对有效分做 12 个伪样本的向全局均值收缩，避免仅凭两篇爆款把整个题材的乘数顶到 ×2.0 上限。

### Fixed

- **Studio 静默阶段触发 watchdog 误杀**（`core/story_studio.py`）：网页作者、独立网页复核与 API 复核在开始/结束时记录阶段、字数与耗时 INFO 日志；12-16 一次起草完成后 248 秒无日志被判定卡死并丢失发布槽位的问题不再因复核静默而复发。原有单篇时限与取消检查不变。
- 修正 `docs/WRITING-STRATEGY.md` 质量门旧数值摘录（硬底线总分 `<26`、首屏 `<6`），并在 `docs/GROWTH-EXPERIMENTS.md` 记录本轮只读诊断、假设边界与发布后校准口径。

## v6.2.1 — 2026-12-15

### Added

- **自动化「先写后发」配对排班**（`automation/model.py`、`automation/planner.py`、`automation/executor.py`、`automation/scheduler.py`）：新增 `pair_write_publish` 计划开关（默认开启）。当「全链路撰写」与「发布草稿」同时启用时，系统先安排撰写时间点，再把对应发布槽位锚定在撰写后（预留 25–35 分钟撰写缓冲并保持发布最小间隔）；撰写完成后自动把产出的新 `qid` 传递给配对发布，优先精准发布刚写完的新鲜故事而不依赖草稿箱存稿。
- **配对运行期保护与重试联动**：若配对撰写尚未结束（`planned`/`running`），依赖闸门 `_pair_blocked` 与派发前守卫自动等待；撰写失败触发补位重试时，配对发布自动改指向补位作业并顺延；若配对撰写最终未产出新稿，配对发布记为跳过并落入台账，既不触发熔断也不误发草稿箱既有存稿。写少发多时，超出撰写配额的发布槽位仍按原逻辑处理存稿。
- **自动化面板交互升级**（`webui/static/index.html`、`webui/static/automation.js`）：新增「先写后发」复选框；「发布草稿」卡片由只读文本升级为可切换下拉框（「顺序：从新到旧」/「顺序：从旧到新」），方便老用户一键更新既有计划中的发布顺序。
- 新增 31 项专项回归测试（`tests/test_v621_write_before_publish.py`），覆盖配对排班、写少发多、中途重排保留运行中撰写、历史未配对发布抵扣、失败重试联动、跳过不触发熔断及 DeepSeek V4 API 预算透传。

### Fixed

- **DeepSeek V4 API 短 JSON 思考预算防饿死**（`story_scoring.py`、`llm_client.py`）：在模型名含 `deepseek-v4` 且未显式配置 `thinking`/`reasoning_effort` 时，问题池筛选 `screen_question_pool` 与连通性测试 `test_api_connection` 默认关闭思考链（`thinking={"type":"disabled"}`），批量文学评分 `score_stories` 默认使用 `reasoning_effort="low"` 并将 `max_tokens` 下限抬升至 `6000`（含 KB Key 回退主 Key 路径），避免思考过程耗尽输出预算导致空回复；用户显式配置或非 DeepSeek V4 模型原样透传。

## v6.2.0 — 2026-12-15

### Security

- `core/story_studio.py` 新增原子化服务商凭据解析 `_resolve_atomic_provider_pair()`，阻止在未配置独立 `KB_LLM_API_KEY` 时将主通道 `LLM_API_KEY` 误发至不同厂商的 `KB_LLM_BASE_URL`。
- `applications/zhihu_story/browser_write.py` 在不可逆的 `_click_publish_native()` 与礼物设置重试点击前增加即时取消检查 `_check_cancel()`，避免用户停止任务后仍发出公开回答。

### Added

- **知乎故事领域热点雷达与叙事参考门禁**（`core/topic_radar.py`）：对接知乎故事领域（`domain=1000031`）小时/日/周热榜、潜力榜与推荐池，按归一化日增阅读、互动与竞争度综合评分（推荐位独立封顶 62）；自动跳过低转化微故事题（`MICRO_STORY_AUTO_SKIP`），并在进入生成前拦截书单合集、金句堆叠与无叙事信号的非故事参考回答。
- **Light Human-Flow Story Studio**（`core/story_studio.py`）：在常规创作链引入「三案轻构思 → 独立正文起草 → 原文引文证据四维复核 → 单调局部修订」四段式流水线（`STORY_STUDIO_ENABLE` 默认开启），结合第四批盐选完整阅读（`salt-2026-12-15`，100,664 字符）与四轮跨模型盲评结论，强化前 120 字直接在场开篇、3,800–5,200 字目标体量、自然短段拆分与“我”亲自兑现高潮；支持网页模式混合 API 辅助（`STORY_STUDIO_HYBRID_API_AUX`）、单篇发送上限/时限保护及确认前端改版时的 `WEB_FAILOVER_TO_API` 回退。
- **持久化跨篇多样性台账**（`data/state/story_diversity.json`、`STORY_DIVERSITY_LEDGER_ENABLE`）：有界、原子写入近期作品题材与机制标签（不含正文或标题隐私），减少连续发文同质化。
- **创作中心实时冷启动漏斗与增长报告聚合**（`webui/published.py`、`core/feedback_loop.py`、`tools/growth_report.py`）：只读旁路采集每篇作品的实时曝光（`show`）、阅读（`pv`）、点击率（`ctr`）、赞同与新增关注（`new_follow_uv`）并持久化至 `data/state/funnel_metrics.json`（不修改每日原始快照契约）；`growth_report.py` 新增隐私安全的 `cold_start_funnel` 汇总段，使用严格配对样本计算加权 CTR、千阅赞同与 72 小时 ≥ 30 赞达成率。
- **单向新增自动化配置与覆盖测试**：新增 `tests/test_v62_topic_radar.py` 与 `tests/test_v62_story_studio.py`（共 86 项定向单测），并将 `core/topic_radar.py`、`core/story_studio.py` 纳入 `installer/AutoQuill.spec` 冻结隐藏导入与 `core/writing_sources.py` 可选清单（完整保持 v6.1.0 及更早历史版本演进指纹不变）。

### Changed

- **自动化草稿发布顺序默认新鲜度优先**：`config/story.py`（`PUBLISH_DRAFT_ORDER="newest_first"`）、`automation/model.py`、`automation/executor.py` 与前端 `webui/static/automation.js` 默认从最新草稿开始发布，抢占热点窗口；底层 `WriteActionsMixin.publish_draft()` 保持默认 `order="oldest_first"` 向后兼容。
- **作者文风渲染收窄与净化**：`core/story_studio.py` 的 `render_studio_voice()` 按白名单注入风格特征并剔除平台求赞话术与跨题材摘录；`core/story_length.py` 新增 `resolve_studio_length_policy()`，始终保持题目显式字数与指定开头高于默认篇幅目标。
- **模型 Token 与推理预算适配**：`Story Studio` 对 `deepseek-v4` 系列按阶段设置 `architect`（禁用思考、`3200` tokens）、`draft/polish`（`16000` tokens）、`review`（`reasoning_effort="low"`、`8000` tokens），其他模型遵守 `LLM_API_MAX_TOKENS` 上限，避免思考过程耗尽输出配额或触发小窗口模型报错。
- **演进追踪与忽略清单**：`core/evolution.py` 追踪全部 v6.2.0 新增开关与数值参数；`.gitignore` 排除 `data/state/story_diversity.json*` 与 `data/state/funnel_metrics.json*`。

### Fixed

- 修复 `core/story_text.py` 未拦截混入正文中的 Studio 四维审稿 JSON（`studio_review_payload`）及 Studio 骨架标题行的问题。
- 修复 `core/story_studio.py` 混合模式首次网页起草错误沿用前序会话、混合辅助接口失败后未降级至独立网页复核、以及超 3,000 字长稿尾部抄袭（短参考答案对照长正文尾部）漏检的问题。
- 修复 `workflows/workflow_batch.py` 质量并发池未通过 `copy_context().run` 传播取消上下文的问题，以及 `workflows/zhihu.py` 筛选空轮计数与异常中断传播问题。
- 修复 `core/topic_ledger.py` 的 `canonical_qid()` 在含 `/api/v4/question/<id>` URL 时误匹配版本号而非问题 ID 的问题，以及 `core/topic_radar.py` / `webui/published.py` 对知乎嵌套 `reaction`、`question.have_answer`、`answer.id` 字段的实测解析问题。

## v6.1.0 — 2026-12-14

### Added

- 纯本地跨篇人名防撞模块 `core/recent_names.py`（`RECENT_NAMES_AVOID_ENABLE` 默认开启，零网络、零额外模型调用），在生成提示中提醒避开本账号近期高频人名，并作为可选文件纳入方案指纹以保持历史版本指纹不变。
- 题目引号指定开头确定性校验（`core.originality.mandated_opening_text` / `mandated_opening_issue`）及经典/纯净预算内定向修订。
- 单边数字字数约束解析与校验（`core.story_length.explicit_bounds`，支持“不超过N字 / N字以内 / 不少于N字 / N字以上”等），微故事判定与预算提示同步适配。
- 非引号内异常中英词元泄漏及自纠错片段检测（`mixed_latin_glitch`），内置现代常见缩略词与品牌白名单，避免误伤正常都市/职场正文。

### Changed

- 结合第三批盐选完整阅读（《跻身上流》《千山霜雪赴》《傻子小姐要换嫁！》及反例对照《冷知识：遇到「鬼」，除了正面硬刚还有什么办法》，共 67,274 字符，批次 `salt-2026-12-14`），升级 `CRAFT_LEARNING_RULE`，强化鲜明人物声口、配角独立处境、拒绝旁观说教与尾声细节呼应；不增加默认模型调用。
- 启用参考开篇 `cliche_tail` 变体提示，避免多篇开头落入同类句式；`INLINE_OUTPUT_RULE` 明确正文直接起手，不附书名标题或完结声明。
- `clean_story_output` 在保留章节标题与正常正文的前提下，保守剥离文首 `【已完结】`、`全文免费完结` 及后方含多段正文的非章节独立 `#`/`##`/`《书名》` 标题行，保护知乎信息流首屏预览。
- 作者文风渲染（`render_style_section`）在渲染期过滤历史签名中的平台求赞口头禅并省略未提炼空白段落，不改写磁盘签名文件；作者/通用提炼提示词移除遗留的爽文与每节留钩示例。
- `config/story.py` 补全全部当前开关的 `__all__` 导出并将 `RECENT_NAMES_AVOID_ENABLE` 纳入演进方案记录；`attach_snapshot_rows` 优化为单次读取与单次追加，消除日刷新 `O(N²)` 读盘开销。

### Fixed

- 修复知乎主答抓取脚本 `_PRIMARY_ANSWER_JS` 无法正确解析 `1.2 万` 与千分位 `1,234` 点赞数、导致高赞参考答案被误拒的问题；推荐选题标题截取长度由 60 放宽至 120，筛选摘要同步放宽至 120。
- 修复批量模式在 `run_batch` 调用全局 AI 筛选前未给候选分配 `index` 导致 `KeyError` 静默回退并浪费一次模型调用的问题；`screen_question_pool` 同步自动补齐缺失索引。
- 修复单作者批量素材采集 `_collect_materials_single_style` 未将同批已用 URL 传入 `extract_content` 导致重复抽题的问题。
- 修复并行抓取 `_extract_batch_parallel` 在 `goto` 异常路径泄漏已打开浏览器标签页的问题。
- 修复纯净模式 `run_clean` 重复调用 `select_topic_clean` 导致多选题与元数据缺失的问题，并补齐 `last_topic_meta` 记录。
- 修复纯净模式全文精审返回 `unavailable` 时被误记为“编辑复核未通过”的问题，统一记为“编辑复核未完成”。
- 修复 API 质量并发批量生成共享 `_last_story_model_chain` 引发的模型归属串线，改为线程隔离并显式传入存盘链路；同步补齐实时进度更新与自适应并发退避/恢复。
- 修复批量评分 `score_stories` 未校验各维度数值范围且未按六维重算 `total` 的问题。

## v6.0.0 — 2026-12-01

### Changed

- 整合历史创作路线，以题意、人物声口和读者兴趣为核心：默认关闭全文精审和纯净模式段落比例审核；常规与纯净创作默认最多两次尝试，保留用户已保存的次数与开关。
- 撤去固定六章、四千字、统一引言、强制首句、爽文反转与结尾留钩模板。缩短经典各素材模式的提示词，参考采样、全文参考、配方、元知识、单作者文风及独立读者/技法开关继续可用；纯净模式恢复极简提示，不叠加经典读者与技法模块。
- 文本后处理保留自然段、引号、破折号、标题和数字行；格式检查只判断空稿和明确非故事内容，文学评分用于批量择优。
- 通用文风的内置规则及后续提炼提示不再制造固定句长、章节或每节留钩要求；用户已保存的作者/通用签名继续保留，题意优先。
- 题目明确的数字字数范围独立检查，合格的微故事可越过常规 500 字下限；安全完整稿的篇幅问题可在原预算内定向修订，照抄和污染稿重新创作。
- 设置区分“常规创作尝试”和“纯净创作尝试”，标明可选全文精审的额外请求及阻断行为。

### Fixed

- 旧批量快速/并行路径统一必要检查，允许符合题意的微故事，阻止照抄开篇、明确字数不符和模型元内容进入发布候选；尝试次数为 1 时不追加批量补试。
- 题目明确指定的共同开头不再误算为照抄；指定句子之后的参考原文仍接受连续重合检查。
- API 流式生成中断后，已收到的部分正文不再作为成功稿返回。

### Added

- [V6 写作策略](docs/WRITING-STRATEGY.md)与[历史整合决策](docs/archive/V6-INTEGRATION-2026-12.md)，记录各路线的取舍、能力交互、默认值和数据证据。

## v5.15.1 — 2026-12-01

### Fixed

- 元宝模型目录等待异步菜单中的实际选中项，修复刷新失败后设置中无法选择模型和回答模式的问题。切换模型或模式后读回确认，再进入生成。

### Added

- 站内模型设置增加“刷新模型选项”按钮，可读取当前账号提供的 Hy4、Hy3、DeepSeek 及对应回答模式。刷新失败可重试，切换网站时保留对应网站的设置。

### Changed

- 普通小更新通过必要本地检查后直接打包发布，默认跳过远程 CI；需要跨平台验证时显式使用 `--with-ci`。小更新提升第三位，较大更新提升第二位，第一位仅按用户明确要求修改。

## v5.15.0 — 2026-11-29

### Changed

- 经典自动选题使用近 56 天作品发布后第 7～10 天的实测赞同，结合题型和题材调整候选排序。模型保留的候选评分相近时，优先采用同龄赞同反馈支持的选题。
- 自动选题在并行提取前排除台账中的历史草稿和已答问题，省去一次先选题再进入并行批次的导航。台账记录最终采用的问题及其卡片信号。
- 模型筛选按题意判断一篇原创故事能否直接回应，区分可用故事回答的开放题和明确索要书目、真实经历或可核验来源的问题。

### Fixed

- 筛选缺少结论或索引无效时沿用本地合格候选。仅在模型对每个候选都给出明确否决时更换整批。
- 关闭反馈闭环时停止使用历史表现加权。

## v5.14.3 — 2026-11-29

### Fixed

- 网页全文复核检查完整稿件。复核结果格式或引文无效时，在独立会话中补审一次。复核保留创作会话，修稿继续使用原上下文。
- 自动化任务详情与执行历史显示完整的失败原因。经典与纯净模式共用轮次执行路径，模型不可用、登录异常和取消会及时结束当前任务。
- 知乎打卡巡检核验创作中心的多个活动入口，读取当期任务后才更新缓存，兼容轮播中的无文字链接和活动页通用标题。
- 自动化状态查询在内存中显示回复台账的打卡结果。排班、进度和打卡快照共用同目录原子写入，避免轮询与任务争用临时文件。
- 打卡授权、停止信号和任务结果绑定到对应执行。自动化与手动作业交接时各自保留状态。

## v5.14.2 — 2026-11-27

### Fixed

- 统一反馈刷新幂等判断与演进报表默认日期的知乎时区口径；修复 UTC 主机在业务日跨日后重复刷新、已归档观测被错误排除的问题。

## v5.14.1 — 2026-11-26

### Fixed

- 正文检查识别夹在故事开头、中段或结尾的终稿审核 JSON，避免只检查整篇结构化输出时漏过审核数据；保留人物对白中的示例和普通故事内 JSON。

## v5.14.0 — 2026-11-26

### Added

- 默认启用全文终稿编辑，经典、纯净与批量流程检查题意、因果、关系发展、主线收束与重复场景；问题必须附可核对的原文，修正沿用原有生成次数上限。
- 随现有作品反馈采集记录真实账号关注人数，保留最小本地观测；演进页显示账号级净变化，不推算单篇带来的关注。
- 增长报告补充收藏/喜欢转化率、P25与有效阅读分母，以及同题材、模式、方案和实际模型链路的联合分组；缺失归属保持未知。

### Changed

- 根据四篇新盐选主文的完整阅读，强化人物目标、信息改变行动、双方回应和对立者制约的写作指导，不复制人物、原句或情节骨架。
- 默认读者契约模板将格式要求集中到一处，避免章节下限、篇幅与多套自检重复竞争；保留参考采样、配方、作者签名及独立写作开关。
- API与网页、经典与纯净流程支持带完整原稿的定向修订；保留有效人物和情节，携带实际字数与具体问题修复相关上下文，沿用既有次数预算。污染或原创失败仍重新创作，修订稿重新经过全部验收。
- 网页全文编辑使用同一配置模型的独立会话，核对人物、时间线和固定规则；审核事实表不进入正文或修订输出。
- 网页全文编辑使用独立审核会话，先核对人物、时间线与固定规则，再检查叙事；原文证据不成立时停止放行。审核事实登记与意见不进入发布正文。
- 对明确的阿拉伯数字篇幅区间统一生成预算与本地字数检查；参考原文保持不变。超范围、证据无效或复核不可用的稿件留存本地，本篇停止发布。
- 运行时与发布工具共用写作指纹文件清单，新增模块不改变历史版本指纹。

### Fixed

- 批量流程不再将格式合格但编辑未通过的稿件重新放入发布队列。
- 修复题材先验消费方绕过小样本保护、仍使用单篇原始分的问题。
- 修复元宝使用 `## **一**` 等中文数字章节标题时计数为零的问题，统一引言与正文计数识别，保留正文和原有阿拉伯数字兼容。

## v5.13.0 — 2026-11-26

### Added

- 独立保留最小故事模型索引，记录文章名称、发布链接及生成时实际使用的网页/API渠道、模型和工作模式；生成后切换设置不改变原稿归属，普通日志、正文与看板清理不删除索引。
- 正文内容检查覆盖明确的思考/计划标签、用户要求复述、结构化模型数据、交付菜单及疑似中断的对白结尾；正常对白、系统文与AI题材不因关键词单独被拒。

### Changed

- 经典、纯净与批量流程共用正文检查；纯净模式独立于原创审核开关，失败后携带具体原因重新生成。非故事稿格式分归零，允许合格重写稿被批量流程采用。
- 写入草稿前检查全文；公开发布前重新读取服务端当前草稿，只有全文可读取且通过内容检查才点击发布。问题稿保留供核对，不记为发布成功。
- 工作流直连提示构建/故事生成模块，移除运行时对已废弃 `llm_api` 门面的引用；关注/赞同标签状态解析统一到核心层，保留应用层调用兼容。

### Fixed

- 修复草稿正文采集失败后仍继续点击发布的问题，读取异常、空正文或检测到污染时明确停止。
- 补齐原始HTML转义标签与段落的检查，防止正文中途的元内容绕过开头/尾部清洗。

## v5.12.1 — 2026-11-26

### Fixed

- 清理故事末尾的交付提问、续写/打磨快捷选项，以及与交付尾部相邻的元宝文档标题和创建时间，修复已发布正文回查中确认的尾部杂项漏清理问题。
- 新增真实尾部形态与正常对白、正文中途同类提问的回归检查；仅在完整尾部符合交付结构时清理。

## v5.12.0 — 2026-11-26

### Changed

- 根据元宝近期稿件修订公共行文指导，移除强制拆句、单句数字配额及大段逐词禁令，关注连续表达、有效细节、人物选择和双方关系的发展。
- 明确题目字数区间优先于默认篇幅，重试使用相同口径；统一公共自检的「」对话引号，配方模板保留时间线、账目和推理所需的精确数字。
- 编辑评分核对温暖甜文的题意与关系发展，关注无信息碎句和重复动作，沿用现有分数结构与片段证据边界。

### Added

- 增长报告支持 `--compare-from` / `--compare-to` 精确日期快照对比，分别统计留存、缺失、新出现作品及同一作品双侧有效的指标变化，区分集合变化与留存作品表现。
- 保存元宝同题试稿、编辑复核和后续反馈口径。小样结果各有长短，暂不代表平台阅读或互动增长。

### Fixed

- 修复元宝 Hy3 深度思考面板混入故事正文的问题：按真实页面结构排除思考子树，单独显示思考进度；只有思考、没有正文时不再判定生成完成。

## v5.11.0 — 2026-11-05

### Added

- 设置支持网站内部的具体模型与思考强度等参数；“检查状态”刷新真实账号可用目录、选项变化与检查时间。每个网站分别保存选择，已下架选项提示重新选择。
- 增加 Aizex 中转站网页驱动：先登录中转站，通过“一键使用”取得聊天授权，再操作对应聊天网页；支持嵌套模型组与各模型实际提供的强度选项。同名模型按分组区分，图像和 Deep Research 模型不进入标准文字工作流。
- 增加真实网页工作流验收工具，覆盖经典模式到知乎草稿服务端确认、筛选、评分、原创审核、回复生成、文风提炼、纯净与并行生成，逐项记录具体模型、参数和会话清理证据。

### Changed

- 网页驱动统一发送、生成状态轮询、完成确认和本轮正文提取接口，串行与并行流程使用同一套生成判据，各网站负责自身页面差异。
- 任务超时区分浏览器状态失联与模型生成期限，正常轮询不再因 240 秒没有日志而被误判卡死。状态区持续显示等待、思考和正文进展。
- 千问长提示通过官网 TXT 附件完整传递；输入后读回检查，避免 10000 字符限制截掉任务和输出格式要求。

### Fixed

- 修复网页已完成但正文或完成选择器未命中、Kimi 侧栏入口在视口外、驱动实例误用全局网站地址等问题。
- 结构化输出保留官网复制原文中的 JSON 引号和转义；故事正文保留段落与 Markdown。评分可解析附带说明文字的合法 JSON 块，旧回答和思考内容不作为本轮结果。
- 完善各站点本任务会话的精确识别与清理，排除 Kimi 临时会话编号，不删除用户已有聊天。
- Aizex 明确提示“本轮响应中断”时保存诊断用部分内容并在原模型重试一次，连续中断则报告失败；部分回答不交给后续流程。网页验证码和 Kimi 平台拥堵会明确提示。

### Notes

- 验收以具体网站、模型和参数组合为准；发现新模型不代表该模型已经完成经典模式验收。DeepSeek 账号受限，本轮保留其回归检查，按用户要求跳过真实账号测试。
- Aizex 按网站积分与额度计费；平台上游中断、拥堵和额度限制会保留真实失败状态，不自动切换其他模型。

## v5.10.0 — 2026-11-04

### Added

- 网页版模型增加 Kimi、千问、腾讯元宝和智谱清言，与豆包、DeepSeek 共六家；设置中分别登录、检查账号状态，切换当前模型不清除其他网站的登录态。
- 状态区分已登录、未登录、账号受限、需要人工验证、浏览器忙和暂无法确认；检查结果附带时间，仅在用户操作或当前通道预检时启动检测。

### Changed

- 新安装默认使用豆包；升级保留已保存的选择。用户可先选择未登录的网站，再打开该网站登录。
- 新增四家驱动使用各自的站点地址、空白新会话检查和本轮回复锚点；排除思考区域，恢复 Markdown 标题，未确认完成的回复不会进入后续流程。

### Fixed

- 修复从 DeepSeek 切换豆包时，因目标未登录而撤回选择、登录入口继续打开 DeepSeek 的问题；登录操作绑定明确的网站，独立检查其他账号不改变当前选择。
- DeepSeek 明确返回账号封禁或禁言状态时停止任务并暂停自动化，显示账号受限提示；不再将其误导为反复重新登录。浏览器忙和网络检测异常不等同于登录成功或退出。

### Notes

- 六家均支持独立登录管理；新增四家的页面适配依据当前公开网页和官方前端脚本，并经过离线浏览器验证。真实账号的完整生成验收需要首次登录后进行；新增通道的网页历史对话暂保留。
- 账号状态以网站明确反馈为准；“已登录”确认当前聊天界面与登录凭据，不能预先保证下一次请求不被限流或限制。手动切换平台不能保证避免封号。

## v5.9.2 — 2026-11-04

### Fixed

- DeepSeek 在生成、筛选或批量任务中跳回登录页时，及时停止并显示重新登录引导，自动化随之暂停；不再空等 600 秒、误报前端改版，或将明确的登录失效转为 API 降级和后续重试。
- 登录检查解析 `userToken` 内的实际值，拒绝值为 null、空字符串或结构无效的残留记录，避免登录引导误报完成。
- 监听页面所属 DeepSeek 接口的 HTTP 401 和认证码 40002/40003，日志仅记录接口路径、状态和数字错误码。网络异常、限流和验证页继续与账号退出区分；重新登录后的新页面不继承旧认证错误。

### Verification

- 增加凭证解析、运行中退出、认证日志脱敏、生成/筛选/批量异常传播与登录引导回归；使用隔离 Edge 离线页面验证真实浏览器事件与退出处理。

## v5.9.1 — 2026-11-02

### Fixed

- 修复修改任一任务配额后，重排的发布槽位复用已完成任务编号，导致同一待执行项反复发布、草稿发空后仍持续重试的严重问题。剩余槽位使用未占用编号，完成数量随真实台账同步。
- 执行前重新核对任务是否已完成、是否重新推迟，以及当天发布配额和距上次实际完成的间隔；手动立即发布也受发布间隔与配额保护。任务领取状态无法保存时暂停，不执行外部操作。
- 读取旧排班时归并重复编号，将重复项留作审计，并用原始成功台账恢复被后续空草稿结果覆盖的完成状态；演练不计入真实完成数量。原始台账不改写。

## v5.9.0 — 2026-10-30

### Changed

- 经典写作模式的行文守则与题意保持一致：题目要求完整结局时，不再要求结尾留下悬念，改为兑现主线并用已有动作或画面收束。其余语言、格式、原创和质量约束保持原样，不增加模型调用。

### Added

- `STORY_ENDING_CLOSURE_ENABLE` 独立开关，关闭时精确恢复旧行文守则；纯净模式提示不变。生成记录保存开关并参与方案指纹，支持后续真实反馈追溯。
- 留存会员旧片段复读范围、两轮未采用候选、隔离试稿及 v5.8.1 运行/反馈基线。未将精简或放宽规则的失败试稿作为成功证据，效果尚待同龄真实样本验证。

## v5.8.1 — 2026-10-28

### Fixed

- 打卡巡检和评论后的状态刷新在旧活动无任务时重新发现并验证当前活动，验证成功后才保存链接；活动换期不再持续读取失效缓存。读取失败保留本地完成证据并返回具体诊断。
- 全链路与纯净模式所有轮次失败时，将原始失败原因带入任务状态和自动化台账；候选耗尽提示涵盖故事适配筛选，避免将所有失败误指向长度或点赞门槛。

### Notes

- 保留现有素材质量门槛、计划、补位规则与历史失败记录。一次选题耗尽仍如实记录失败，后续补位成功单独记录。

## v5.8.0 — 2026-10-27

### Added

- 每日内容快照线路复用原 23:00 调度，完整采集先写独立的只追加原始归档；同日多次采集分别保存，包含实际采集时刻、来源、完整性和 SHA256 校验。看板刷新、清理不修改归档。
- 自动化与演进页显示最近成功日期、连续记录天数、漏采日期、历史导入和校验问题；启动跟踪后未成功采集的日期仍可识别。
- 本地重建入口只读取快照、旧观测台账和随包 Git/已缓存版本历史。旧快照与旧台账观测可幂等归档，保留原精度，未知完整性不充当新采集成功。

### Changed

- 演进统计可直接由校验有效的归档离线计算，保留缺失和真实零；即使派生台账写入失败，已保存的原始快照仍可用于恢复指标。生成证据与人工分配继续独立保留。
- “刷新本地记录”改为“从本地快照更新”；知乎手动采集和版本时间同步仍是独立动作。日内版本继续归并到当天最终版本。

## v5.7.1 — 2026-10-27

### Changed

- 评价最小间隔调整为北京时间自然日：同日全部版本动作与作品合并到当天最后发布的版本节点，无新版本日继续沿用前一节点。固定日节点 ID，保留每版实际时刻、改动和生成证据。
- 版本视图改为每日节点，显示合并版本数、日评价区间和可展开的同日改动；查询当天较早版本时也定位同一个评价节点。
- API 同时提供每日节点与逐版本 `release_history`，真实指标、观测时间与人工方案归属保持独立，不回填缺失反馈。

### Fixed

- 版本时间测试接受 Git 在 UTC 环境返回的 `Z` 时区；v5.7.0 原安装包未受影响，其测试修复提交为 `396e98d`。

### Verification

- 增加同日合并、跨 UTC/北京时间日期、无更新日延续、原动作保留、成员版本查询、零与缺失分离的回归；隔离界面验证日节点与改动展开。完整发布结果见 Release。

## v5.7.0 — 2026-10-27

### Added

- 演进页默认按版本发布至下一版发布的时间区间统计作品，逐篇标明“按时间推定”。保留生成版本、正文证据与人工方案归属，跨版本生成/发布可分别查看。
- “同步版本时间”从 GitHub 获取稳定版的实际发布时间并保存在本机；离线继续使用缓存与随包 Git 时间。网络失败不覆盖原记录，不影响知乎采集。
- API/CLI 增加 `attribution_basis=publication` / `--attribution-basis publication`，版本输出增加独立时间归属指标；旧证据查询保持兼容。

### Changed

- 演进页重构为版本导航、概览、版本表现和作品明细，突出知乎反馈更新、本地刷新与版本时间同步入口，保留方案视图与采集失败记录。
- 保留知乎发布时间的时分秒、时区和精度；从旧原始快照恢复仍存在的时间，避免被旧日粒度状态覆盖。同日或同分钟跨换版边界且无法唯一判断时显示待核实。

### Notes

- 发布时间区间是默认分析约定，不等于本机实际安装时段，不覆盖原生成证据。7/14/30/90 天表现仍只采用真实年龄窗口观测，不回填缺失指标；未提供新增关注或每小时增长结论。
- 验证结果、发布资产和安装检查见本版 Release；历史指标原件保留。

## v5.6.1 — 2026-10-27

### Fixed

- 演进记录不再让证据完整的新作品一直等待人工确认：生成正文、草稿全文指纹、回答 ID 回执与公开快照一致时，自动归入原生成版本和方案；正文不符、歧义、冲突、未公开及人工清除仍不自动确认。
- 旧选题台账的运行版本不再冒充生成版本；历史缺正文证据的作品单列候选统计，不与确认样本混合。人工调整保留审计记录，缺回答 ID 的成功回执不再直接丢弃。
- 先保存演进观测再替换每日快照；前者失败保留旧快照，后者失败明确报告部分保存。每日副本保留原始零值与缺失字段。

### Added

- 演进界面展示归属原因、确认/候选/冲突数量、观测新鲜度和缺失指标；新增关注与每小时回报明确标为暂不可用。
- API 支持固定截止日和生成版本筛选，CLI 增加 `--version`；旧标题/日期推断工具标明仅供排查，正式比较使用证据查询。

### Verification

- 回归覆盖跨版本发布、正文变化、歧义与冲突、人工清除重放、演练与取消、原始指标持久化、部分保存失败和 API/CLI 转发；隔离浏览器验证演进界面。
- 安装态历史只读审计保留原件，候选统计不代表已确认版本效果。最终测试和发布校验结果见 Release。

## v5.6.0 — 2026-10-27

### Changed

- 经典采样模式在同一 3000 字符总预算内展示参考回答的开头、中部和原文末段，补足只看开场时缺少的局部推进与收束表达；标签和省略说明计入预算，短参考原样保留，不增加常规模型请求。
- 明确片段之间不连续、原文末段不等于完整结局，只学表达方法，不续写参考或借用人物、情节与结构顺序；纯净、全参考与配方路径保持原行为。

### Added

- 独立 `REFERENCE_NARRATIVE_SAMPLE_ENABLE` 开关，可恢复原开头采样；生成设置、方案指纹与演进历史记录本轮改动，保留旧版本指纹和未知历史设置。
- 本轮官方资料核对、既有会员阅读资料复核、同预算覆盖对照，以及固定截止日和来源哈希的 7/14/30 天反馈基线。会员文本、账号数据和实验样稿仅保留本机。

### Verification

- 验证字符预算、片段顺序与原文连续性、真实末尾保留、五条路径的旧方案逐字回退、其他模式不变，以及开关与代码归属。完整测试、构建与两平台 CI 的实际统计见 Release。
- 真实 API 对照与失败样本另存本机；短篇样稿和片段覆盖不构成阅读、互动或关注增长的证明。当前基线缺已确认版本归属，新增关注与完整每运行小时回报仍不可用。

## v5.5.1 — 2026-10-24

### Fixed

- 自动化规划、手动入队和任务收尾以短事务更新当日状态；执行器运行期间保持界面响应，完成时按作业标识更新最新记录，避免丢失新排队任务或恢复已解除的熔断。
- 并发状态写入采用每次写入唯一的临时文件名，避免同一进程的不同线程提交彼此的数据；无效的排班 JSON 类型回退为可读状态，读取时保留原文件。
- 已发布内容和草稿快照遇到错误根节点或缺失字段时回退可用历史；本地剔除操作先写临时文件再替换，磁盘写入失败保留原快照。
- 多个控制台各自接收完整实时日志，互不争抢队列；无人查看或慢客户端的缓存限制为最近 2000 行，断开连接及时释放订阅，完整历史仍保存到磁盘日志。
- 已知大小的安装包下载在替换前校验字节数，截短响应进入重试，失败保留已有文件；压缩响应正确区分传输大小与解压大小，无效资产大小返回可读错误。
- 界面回归工具同步“演进记录”入口，并以独立数据目录启动测试服务，避免测试期间恢复用户的自动化排班。

### Verification

- 为入队竞争、执行期间恢复、暂停间隙、并发写入、坏快照和写盘失败、多客户端日志、截短下载分别补充隔离回归；修复前失败证据和修复后结果保留本机。
- 完整测试、构建及精确提交的 Windows/Linux CI 统计见本版 Release。测试未调用真实模型生成或发布文章。

## v5.5.0 — 2026-10-24

### Changed

- 经典故事四种素材路径默认采用按题意取舍的阅读承诺，替换通用强制受辱、套娃真相、当众打脸及结尾续篇钩子；保留既有格式、参考风格、原创与重试检查，不增加常规模型调用。
- 新增独立 `READER_CONTRACT_ENABLE` 开关；关闭后可恢复此前模板。纯净模式已有独立读者自检，本轮保持不变，避免重复叠加指导。
- 每篇生成设置与方案指纹记录新开关，便于区分启用、关闭及再次启用的试用阶段，不改写历史作品归属。

### Added

- 演进反馈 CLI 支持 `--as-of YYYY-MM-DD` 固定查询截止日期，排除之后观测；结合冻结报告和来源哈希复查某轮基线。
- 本轮第一手研究、模板对照、逐作品年龄窗口基线与编辑反例记录；账户原始数据和试稿保留本机，后续按可归因的 7/14/30 天窗口评价，不以样稿或模型评分宣称增长。

### Fixed

- 冷启动恢复自动化前先注册应用浏览器工厂，避免到期的首轮写作因工厂尚未就绪而误报检测异常、浪费一次重试。

### Verification

- 开关关闭的五条生成路径与 v5.4.2 模板逐字一致；新方案经典提示长度降低，纯净提示不变。真实网页生成六份试稿及清理回执保留本机，编辑复核保留超长和因果不足反例。
- 常规长度新旧样稿均通过现有格式检查，但并未完全满足题目篇幅；少量耗时与主观评审不构成质量、速度或真实互动增长的证明。完整工程检查及两平台 CI 统计见本版 Release。

## v5.4.2 — 2026-10-23

### Fixed

- 登录态快照改为同目录临时文件写完后原子替换，写入失败保留旧文件；空文件、损坏 JSON 和无效 cookie 不再阻止浏览器使用持久化 profile。
- 浏览器启动半途失败时关闭已创建的上下文和驱动，再释放租约；活跃计数按实际注册维护，避免遗留 Edge 占用目录导致重启后登录窗口打不开。
- 修正 Windows 多 PID 清理命令，按完整 profile 参数匹配，并检查查询和清理返回值；活动实例和用户日常浏览器继续受保护。
- DeepSeek 登录判断使用聊天输入框和页面账号状态；导航等待超时后仍检查已渲染界面。浏览器、网络或未就绪页面返回“暂时无法检测”，不再误判成退出登录或暂停为需要重新登录。
- 登录检测异常按驱动短时缓存并保留最近明确结果；登录成功立即更新对应驱动。引导失败原因在后台线程结束后仍可见，恢复成功后清除旧提示。

### Verification

- 真实账号无头检查与可见登录引导通过；另用空快照验证仍可使用 profile 中的登录，关闭后实例与租约均释放。未发送模型消息或发布测试文章。
- 新增快照损坏、原子写失败、启动收尾、进程清理、登录错误分类及缓存恢复回归；完整统计、构建、安装和两平台 CI 结果见本版 Release。

## v5.4.1 — 2026-10-16

### Fixed

- 修复写作超时或停止后，全局取消钩子污染后续发布、打卡、回复和反馈刷新的问题；取消检查改为当前任务的独立上下文，清理结束后不影响其他任务。
- 保留超时的真实原因，避免显示成“用户停止”；任务返回未成功不再计为完成，预检异常也能正常结束。超时监控绑定单次运行，任务清理完成后才允许自动化继续。
- 连续三次技术失败改为该任务类型冷却 60 分钟，运行状态与用户计划分开保存；到期、次日或明确手动恢复后可以重试，不再永久关闭任务开关。其他任务继续按计划执行。
- 修复停止后立即开始可能丢失调度线程的竞态，以及作业收尾异常后残留运行占用的问题；用户停止不计技术失败、不触发补位重试。

### Notes

- v5.4.0 或更早版本已被熔断关闭的任务开关仍按用户保存值保留；升级后可重新启用受影响的任务。本次本机事故按日志备份并恢复，不对其他安装猜测用户的开关意图。
- 写作/发布配额、已有完成台账、每日反馈观测与网页登录态继续保留。外部模型长时间无响应仍会超时，但不再拖停其他自动化任务。

### Verification

- 确定性复现覆盖“超时后下一任务被取消”、超时原因覆盖、持久化停用；补充当前任务取消、清理后继续、冷却到期、重启恢复和快速停止/开始回归。完整统计与实际安装验证结果见本版 Release。

## v5.4.0 — 2026-10-14

### Added

- 日常自动化新增“反馈刷新”：默认每天本机时间 23:00 独立采集已发布内容，可调整固定时刻或关闭；既有任务设置和总开关保留，不占写作/发布配额、不使用写作模型。
- 演进状态保存每次采集的开始、完成、失败或中断节点；看板与演进页面展示更新时间、来源、作品数和失败原因，重启后仍能查询。
- 演进反馈查询支持阅读、赞同、评论、收藏、喜欢，按作品发布年龄选择 7/14/30/90 天真实窗口观测，支持发布日期、作品 ID 和行动节点筛选。各指标独立报告有效样本、中位数、P25、均值、集中度及缺失。
- 新增只读维护工具 `tools/evolution_feedback.py` 与 API `/api/evolution/feedback`，返回逐作品阶段值、7→14/14→30 天两端实际观测差值、生成版本和行动证据；说明见 `docs/FEEDBACK-OBSERVATIONS.md`。

### Changed

- 固定反馈任务独立于写作窗口和随机排班，仍通过调度器串行执行；浏览器忙时当天延后，失败可重试，错过或跨午夜如实记为未采集，不回填过去。
- 当日反馈任务遗留 `running` 可恢复确认；采集已成功而作业台账尚未完成时，同一任务键复用当天成功节点，避免重复抓取。写作/发布等有副作用任务沿用既有策略。
- 一次刷新使用统一带时区的完成时间；原始缺失/实测零和重复作品的 first-wins 去重在看板、演进观测和可选表现台账中一致，看板文件原子替换。
- 每次 Release 的反馈仅统计有明确生成版本证据且已确认归属的作品；方案行动按 episode 分组，人工确认/清除保持优先。旧记录缺少版本时显示未知，不套当前版本。

### Fixed

- 质量异常、未到滚动终点、取消、登录失效或演进观测写入失败不再被计为成功采集；失败节点和旧快照保留，执行器明确区分排队、失败与需要登录。
- 同日看板文件的镜像不再成为第二个虚构“午夜观测”，避免实际每日反馈变化被相同副本抵消；指标下降保留负差值，缺少任一端时不计算差值。

### Notes

- 查询窗口沿用目标第 N 天到 N+3 天的容差，并展示实际观测年龄；日期只有日精度时不宣称精确到小时的前 N 天表现。历史缺失与未知归属继续标明，样本不成熟时暂不评价版本效果。
- 本版建立持续反馈链路，未宣称读者互动已增长。用户数据、台账、账号基线及验证报告只留本机，不进入仓库或安装包。

### Verification

- 专项覆盖固定时间、独立配额、旧设置保留、当日恢复/跨午夜、停止后提交结果、采集去重/空值/时间戳、窗口选择、差值、未知版本和只读查询。
- 实际 Edge 隔离验证自动化时间编辑、空编辑保留、看板节点、演进指标/窗口切换与归属操作，页面无脚本错误。
- 真实知乎只读采集 577 条内容，观测时间 2026-10-14 08:12:49+08:00；原计划字节不变，快照、原始观测和成功节点一致。统计与缺失基线保存在本机，未据此归因版本效果。
- 统一发布入口执行完整回归、语法检查、构建和线上资产校验，准确统计留在发布日志和 Release。

## v5.3.1 — 2026-10-10

### Fixed

- 修复网页模型在新开对话或故障恢复时丢失旧对话的清理责任：替换前尝试删除，失败的本任务会话保留到退出重试；发送异常和并行发送也登记归属，关闭页面前再次尽力清理。
- 修复停止任务时取消检查阻止删除：仅在当前执行上下文的有界清理期间豁免，后续操作及其他线程仍保持取消状态。
- 回复筛选与撰写复用同一对话；回复及评论兜底采用独立驱动并在成功、失败或取消时删除和关页。作者分析重试保持同一对话，模块结束后统一清理。
- CLI 单轮任务、串行批量生成和重试通过 `finally` 清理；每篇文章独立开新对话，取消批处理立即停止。
- 修复共享 DOM 执行器向 Playwright 传递多个参数时的调用错误。删除 API 加入超时并要求明确业务成功，DOM 删除要求确认侧栏项消失，已知 ID 不再回退删除其他同标题或当前会话。
- 新开对话后仍停在已有会话时停止发送；DeepSeek 会话 ID 仅取当前 URL，不再从可能残留旧 ID 的存储中猜测。

### Notes

- 沿用“一项完整业务模块一个新对话，正常追问与重写复用，用完尽力删除”的规范；仅在故障恢复时换对话。只清理本次任务所属记录，不批量删除既有历史。
- 站点不可用或页面已失效时无法保证删除；失败不再冒充成功，保留本任务重试责任并记录未确认的会话 ID。
- 发布规范记录三位版本号的用户约定，本轮属于修订版本修复。

### Verification

- 换会话、取消豁免、发送异常、并行归属、删除重试与错误成功判定先复现再修复；新增任务边界和安全删除回归。
- 真实 DeepSeek 两条自检对话验证正常追问复用、故障替换清理和停止后删除，重新读取列表确认自检记录消失且既有历史保留；实际 Edge 合成页面验证精确删除、无 ID 不猜目标及 DOM 消失确认。
- 统一发布入口执行公共模块完整回归、语法检查、安装包构建和线上资产校验，准确统计留在发布日志与 Release。

## v5.3.0 — 2026-10-09

### Added

- 新增本地故事学习台账 `tools/story_study.py`：按来源记录目录、作者、阅读范围、批次、抽象经验与应用版本；支持来源去重、记录修订留痕和未读/部分/完整查询。完整阅读后的片段复习不降低状态，重复导入不增加历史，批次先完整校验再事务写入。
- 新增阅读方法与改进依据 `docs/STORY-LEARNING.md`：完整研究三篇盐选故事，保留可迁移技法、样稿反例及真实反馈观察方法。会员正文、账号数据、个人台账和样稿仅在本机忽略目录保存。

### Changed

- 经典四种素材模式与纯净模式共享约 337 字符的可取舍技法：人物选择与日常代价、重复细节承担新作用、解决危机的条件和限制提前建立。题目与参考文风优先，不为煽情擅加悲剧、不套固定物件配额、不用术语替代因果。
- 新增独立源码实验开关 `CRAFT_LEARNING_ENABLE`，关闭后保留 v5.2.0 叙事兑现自检；开关进入演进方案记录，便于后续将真实反馈与本轮改进关联。

### Fixed

- 修复 Windows 深色标题栏真实窗口测试的回调提前释放：窗口销毁前保留回调引用，使用指针宽度的 LRESULT 和完整 WinAPI 类型声明，避免完整回归因原生访问异常退出。

### Notes

- 常规生成与评分调用次数不增加，沿用既有自动化流程和设置；学习笔记不会自动改变创作提示词。
- 学习台账为仓库维护工具；安装版默认采用经审核的通用指导，不包含会员正文或本机阅读记录。
- 本轮样稿结果混合，幻想规则与篇幅仍有问题，尚未证明稳定质量提升或阅读、赞同、评论、关注增长。新增关注和每运行小时指标继续标为不可用。

### Verification

- 台账去重、记录修订、批次验证、只读、schema 与首次并发建库专项通过；所有素材模式和纯净模式覆盖、独立关闭、重试优先级、演进归属及既有生成回归通过。
- 真实网页生成首轮两题各一对样稿，定稿再各复查一次，六次均返回成功；独立盲审与主审核保留失败例子。日常定稿未再加入禁用死亡背景，幻想稿仍有因果矛盾；小样验证不作为增长证明。
- 统一发布入口执行完整回归、改动语法检查、实际构建和线上资产校验，准确统计留在发布日志与 Release。

## v5.2.0 — 2026-10-09

### Added

- 经典与纯净模式新增叙事兑现自检：关注清楚的人物处境、可信行动与主线结果，完整结局不追加未解释的神秘线索；服从题目要求与参考文风，不要求固定反转或互动喊话。
- 新增只读增长报告 `tools/growth_report.py`：合并原始演进观测与公开作品快照，区分最新成熟表现和 7/14/30/90 天固定窗口，记录有效样本、缺失数据与每千阅读互动。研究依据与复现方法见 `docs/GROWTH-EXPERIMENTS.md`，账号基线与样稿留在本机。

### Changed

- 故事评分由只看头尾改为开头、两处中段和结尾，默认正文预算仍为 1500 字；评分按实际展示的证据判断，保留既有六维输出与失败回退，不再使用固定秒数、反转频率或反转位置的公式。
- 评分保留更多题目上下文，明确完整结局被违反或展示的因果存在硬矛盾时，相应维度降档，避免点评与分数不一致；省略部分不臆断为硬伤。
- 创作方案指纹增加评分实现、采样配置、自检开关和实际写作模式，为后续版本对照保留依据。

### Fixed

- 修复纯净模式稿件台账被标为 `classic` 的归因问题，新稿记录为 `clean`；历史归属保持原记录供核对。
- 增长报告保守处理旧归一化快照中的零值，原始实测零与缺失分开，避免误判作品互动表现。

### Notes

- 常规生成与评分调用次数不增加；增长方向仍待真实读者反馈验证，新增关注和每运行小时产出尚无可靠采集。
- 覆盖安装保留本机配置、登录态与业务数据；自动化任务沿用已有设置。

### Verification

- 新增自检、采样与增长报告专项回归通过；发布入口执行完整回归、语法检查与资产校验，准确统计留在发布日志。
- 真实网页版完成两轮、每轮两题的旧/新提示词样稿对照，以及评分契约检查；温柔题第二轮略有改善，悬疑题尚未显示稳定优势。小样本编辑评价不作为增长证明。

## v5.1.2 — 2026-10-07

### Changed

- 每天优先检查一次自有故事评论，并在重启后复用当天已完成的检查结果；没有合适对象或暂时未发送时，后续读取故事会继续尝试补评论。
- 晚间打卡如实报告评论欠项，并在运行时段内继续补做；有效的欠项不会因为连续未达成而停用任务。

### Fixed

- 修复已有评论的回答无法打开补评入口、发布按钮尚未出现却提前判定就绪，以及输入后工具栏收起导致补评未发出的问题；现在兼容“添加评论”和“N 条评论”，只对匹配正文的编辑器做一次焦点恢复并保留实际回答链接。
- 真实发送成功后停止继续尝试，避免重复回复；失败则继续在后续故事读取流程中尝试。

### Notes

- 覆盖安装保留现有配置、登录态和本机业务台账；本版不改变任务启用状态或演练设置。

### Verification

- 本地完整回归执行 1099 个用例，0 失败、0 错误、3 跳过；改动 Python 语法检查和 `git diff --check` 通过。
- 真实页面 dry-run 两次均确认可发布并清空未发送；升级后的实际发布与持续运行仍待观察。

## v5.1.1 — 2026-10-02

### Fixed

- 修复实际退出时托盘 `NotifyIcon` 未可靠清理的问题：显式隐藏并释放图标，窗口关闭和退出收尾路径统一清理，并以锁和幂等处理避免退出后排队或晚到的构建任务重新创建图标。
- 需要时将托盘清理派发到 WinForms UI 线程；close-to-tray 仍保留托盘图标。

### Notes

- 从 v5.1.0 升级后，旧实例仍使用旧版退出代码；到达新版后正常退出并重新打开，即可观察新版清理逻辑。

### Verification

- `tests.test_launcher_instance`、`tests.test_launcher`、`tests.test_update_lifecycle` 共 73 项专项测试通过（2.132 秒，0 跳过）；改动 Python 语法检查通过。实际安装和托盘行为由用户升级后验证，尚未完成人工验证。

## v5.1.0 — 2026-10-02

### Added

- 新增演进记录与作品反馈观察：支持按写作方案和 Release 查看演进节点，观察 7/14/30/90 天的赞同中位数、P25、篇均、最大单篇占比与作品分布，并可人工确认或撤销公开作品归属。

### Notes

- 观察目标是判断多数作品是否稳定改善；草稿与发布回执不直接评分，缺失或尚未成熟的观测不计为零，长期反馈归回原方案。
- 演进记录、稿件保存时的版本和白名单配置留在本机，不记录密钥或正文；首次历史基线取最近 16 个 Release，初始化后固定起点并追加本版，历史配置与能力不作完全相同的假设。

### Verification

- 本地完整回归执行 1053 个用例，0 失败、0 错误、3 跳过；演进补充测试 22、固定基线回归 9、发布流程回归 15 全部通过；Edge 隔离界面测试通过。

## v5.0.8 — 2026-10-01

### Changed

- 根目录新增 Agent 入口，发布规范集中为固定步骤、验证分级、失败恢复和结果报告；发布脚本自动保存构建日志并输出总耗时。
- 删除 20 个已退役的 OCR/UIA、知识库与图像链路文件；保留仍有专项诊断用途的历史探针，旧 Agent 操作实录与工作记忆归档。
- PyInstaller spec 从生成缓存目录迁到 `installer/`，构建与专项验证入口同步；两份本机业务台账取消版本跟踪并保持本机内容完整。

### Fixed

- 核对历史 CI 失败，校正相对日期测试的根因说明，增加跨月与跨年固定时钟断言，避免把正确的上月日期判为失败。

## v5.0.7 — 2026-10-01

### Changed

- 应用内更新只确认一次，下载与校验完成后由后台继续安装和重启；启动后静默检查一次，新版通过顶部按钮提醒。
- 发布资产简化为 EXE 与 SHA256 文件，不再制作备用安装 ZIP。
- 发布提交与 Release 标题以版本号开头；版本元数据在提交前同步，main 与本次 tag 原子推送，保留已存在的 tag 和 Release。
- 小版本发布默认只运行相关测试和语法检查一次，完整 CI 仅由 main 触发，在后台执行；完整回下载和隔离安装演练按改动范围追加。

## v5.0.6 — 2026-10-01

### Fixed

- 修复自动化打卡显示矛盾：本地已成功完成评论、平台任务页尚未同步时，汇总显示已达标而单项仍显示叉号。
- `webui/static/automation.js` 的单项卡片统一使用平台或本地完成记录判定状态；本地完成但平台尚未同步时显示勾号、完成时间及“平台待同步”。

### Added

- 增加 4 例前端渲染回归，覆盖本地完成、平台完成、未完成及平台旧快照。
- 隔离安装验证支持使用真实旧版冻结产物，检查跨版本安装与自动重启。

## v5.0.5 — 2026-10-01

### Added

- 增加独立重启按钮，以及更新结果和当前运行版本的恢复显示。
- 构建提供可双击的手动安装入口及安装 ZIP，支持系统默认 Temp 拒绝创建目录的机器。
- 增加真实 PowerShell/WMI 回归、隔离冻结版安装验证与 Windows CI。

### Fixed

- 修复应用内更新交接：WMI 正确接收进程号，实际更新宿主就绪后才退出旧实例。
- 安装前再次校验 SHA-256，等待启动器与服务退出；失败保留安装包与原因。
- 安装后确认目标文件版本和实际运行版本，成功重启后才记录完成并清理安装包。
- 修复 Windows PowerShell 5.1 的中文路径和 JSON 编码兼容性。
- 安装器使用专用临时目录，避免系统默认 Temp 拒绝创建目录时更新失败。

## v5.0.4 — 2026-10-01

仓库与文档规范化，无功能变更。

### Changed

- **移除第三方 AI 工具包。** `.claude/skills/`（`superpowers`、`code-review-skill`）
  共 245 个文件移出版本控制并加入 `.gitignore`。这些文件属于第三方工具，
  含其自身的 README、计划与测试，此前占仓库文件总数的 47% 并显示在仓库首页。
  本地文件保留，不影响工具使用。
- **README 重写。** 结构规范化为「元信息表 → 功能 → 系统要求 → 安装 → 首次使用 →
  使用指南 → 生成通道 → 数据与隐私 → 常见问题 → 卸载 → 版本历史 → 开发」；
  版本历史由 40 余条超长条目收敛为「版本 / 日期 / 一句话」表，完整记录指向 CHANGELOG。
  篇幅由 341 行降至 243 行。
- **历史文档归档。** `REVIEW-2026-08-30.md`、`REVIEW-2026-08-versions.md`、
  `REVIEW-perf-2026-09-23.md`、`IMPROVEMENT-PLAN-2026-08.md` 及
  `guidance/AutoQuill_change_request_01.md` 移入 `docs/archive/`，
  文档头状态标记为「已归档」，正文不改动。
- 根目录散落脚本归位：`count_code.py`、`visualize_usage.py`、`feedback.py`
  移入 `tools/`，并修正移动后的路径假设（仓库根定位、`sys.path` 引导）。
- `tools/count_code.py` 增加目录排除规则：`.claude`、`.venv`、`build`、`dist`、
  `release` 不再计入统计（此前第三方包会带偏结果）。
- `tools/visualize_usage.py` 的 matplotlib 改为显式可选依赖，缺失时输出安装指引。

### Added

- `CONTRIBUTING.md`：目录职责、文档头格式、文档生命周期、提交信息类型与
  发布资产范围。
- `docs/RELEASE-GUIDE.md`：Release 说明与 CHANGELOG 的写作规范、章节顺序、
  用词约定与发布流程。
- `archive/README.md`、`tools/archive/README.md`：说明两个归档目录的内容与
  「只读、不再维护」约定。
- 全部自有文档增加统一文档头（适用版本 / 最后更新 / 状态 / 说明），共 14 份。

### Notes

- 平台支持：Windows 10/11（x64）。
- 本版无功能变更，可用应用内更新直接升级。
- 单元测试 978 passed, 2 skipped。
## v5.0.3 — 2026-10-01

### Fixed

- **应用内安装失败（HTTP 500）。** `/api/update/apply` 中使用了不存在的方法名
  `stage.file()`（正确为 `stage.stage_file()`），接口抛出 `AttributeError`，
  界面收到纯文本 500 后以 `r.json()` 解析，仅显示
  `Unexpected token 'I', "Internal S"... is not valid JSON`。已更正方法名。
- **安装阶段不再访问网络。** 安装所需的安装包路径、校验和与安装目录在下载阶段
  已写入 `stage.json`，安装接口不再请求 GitHub API（此前叠加 API 限流会失败）。
- **接口异常统一返回 JSON。** `api_update_apply()` 增加异常包装，内部错误转为
  含原因的可读消息，避免向界面返回纯文本错误页。
- **界面错误提示。** 新增 `readApiJson()`：响应非 JSON 时提示 HTTP 状态码并给出
  日志路径，替代原来的 JSON 解析报错。

### Added

- 新增 6 例测试覆盖 `/api/update/apply` 真实调用路径（此前只覆盖纯函数，
  因此未捕获上述方法名错误）：正常路径、内部异常转 JSON、未暂存时拒绝、
  安装包缺失、演练模式不请求退出、测试不得写入真实配置。

### Notes

- 平台支持：Windows 10/11（x64）。
- 单元测试 978 passed, 2 skipped。
## v5.0.2 — 2026-10-01

发布校验版（release validation build），用于验证应用内一键更新全链路。

### Changed

- Release 说明改用标准格式（Added / Changed / Fixed），条目只陈述改动内容。
- 发布资产确认为 2 项：Windows 安装包 + SHA256 校验文件。
- 版本号同步至 5.0.2（`core/version.py`、`README.md`）。

### Notes

- 本版无代码改动（`git diff v5.0.1..v5.0.2` 仅版本号与文档）。
- 平台支持：Windows 10/11（x64）。

## v5.0.1 — 2026-10-01

### Fixed

- **一键更新：安装进程不再随主程序退出而终止。** 换装进程此前由主程序以子进程
  方式启动，主程序退出时被一并结束，导致安装未执行、程序未重启。现改为经 WMI
  （`Win32_Process.Create`）创建，进程挂载于 WMI 服务，不随主程序退出而结束。
- **脚本宿主编码。** `wscript.exe` 为 ANSI 引擎，UTF-8 编码的 `.vbs` 会导致路径
  解析错误。生成脚本改为仅含 ASCII，非 ASCII 路径自动转换为 8.3 短路径。
- **VBScript 引号转义。** 字面量中的嵌套引号转义会破坏路径（`""""x""""` → `""x""`）。
  改为运行时以 `Chr(34)` 拼接；仅对含空格的参数加引号，避免开关参数被误引。
- **环境变量传递。** WMI 创建的进程由 `WmiPrvSE` 派生，不继承调用方环境，
  `AQ_DATA_DIR` 丢失导致更新状态读取为空。现通过 `cmd /c set K=V && ...`
  将环境写入命令行。

### Added

- 换装日志记录安装前后 `AutoQuill.exe` 时间戳；若安装后未变化，日志明确标注
  「警告：exe 时间戳未变化，安装可能没有真正覆盖」。
- `tools/apply_update.py` 新增 `--installer`、`--relaunch-exe`（仅用于自测）。

## v5.0.0 — 2026-10-01

### Added

- **打卡评论兜底。** 当天最后一班若「发布评论」未达成，在参考故事下发布一条
  贴合内容的评论。
- **打卡状态台账追溯。** 已发送的评论可补记达成状态，不再依赖打卡页统计时效。
- `checkin.heal_from_ledger()`、`applications/zhihu_story/comment_fallback.py`。

### Changed

- 打卡任务：每日固定 1 次，不提供次数与间隔设置。
- 回复评论任务：仅提供条数设置，不提供间隔设置。
- 深色标题栏：由单次设置改为多档重试（0.3 / 1.2 / 3 / 6 秒）。

### Fixed

- **打卡「发布评论」状态不更新。** 回复成功后未记录本地台账，且页面读取结果会
  覆盖本地已达成状态，导致界面长期显示未完成。
- **排班上限计算。** `feasible_count()` 在时段短于最小间隔时返回 1，会排出一个
  无法容纳的作业并在去重阶段再次标注跳过。现返回 0。
- **实例文件写入。** 临时文件使用固定名，并发写入时报 `PermissionError`；
  改为进程唯一临时名并退避重试。

## v5.0.1（2026-10-01）

### 修复：点「重启并安装」后程序关了、没装、也没重启（第三次、也是真正的根因）

**用户现象**：下载完成 → 点重启 → 程序关闭 → **再也没回来**；重新打开还是旧版本。

**真机日志给出的答案**

```
12:35:33 换装开始（PowerShell 宿主）
12:35:33 等待主程序退出 pid=6420      ← 之后再无一行
12:36:48 等待主程序退出 pid=19408     ← 同样到此为止
```

宿主只写了「等待主程序退出」就没了。如果它是「看到主程序退出后失败」，
会写「主程序已退出」或超时那行。**它一行都没再写** → 宿主本身被结束了。

**根因**：宿主是我用 `subprocess.Popen` 从主程序里起的**子进程**。
主程序退出时，Windows 会把子进程一起结束（进程树/作业对象）——
于是「宿主人没了 → 安装器没跑 → 自然没装上、也没重启」。

**修法（这次做了因果验证，不是"应该好了"）**

宿主改用 **WMI（`Win32_Process.Create`）** 创建 —— 它挂在 WMI 服务
（`WmiPrvSE.exe`）名下，**根本不在主程序的进程树里**。为此新增
`updater.vbs_detach_launcher()`：用系统自带的 `wscript.exe` 跑一小段
VBScript 去调用 WMI（无额外依赖）。

**实测证据（假父进程 + 强杀）**

```
宿主存活 1 秒 … 宿主存活 14 秒     ← 父进程被强杀后它照样活着
主程序已退出 → 执行安装 → 安装完成（返回码 0）→ 已重新启动 → 更新完成
```

**过程中又踩到三个坑（都已修，都写了注释）**

1. **VBScript 只认 ANSI**：用 UTF-8 写 `.vbs`，里面的路径会被解成乱码，
   表现为「WMI 报 rc=0 但宿主根本没跑」→ 脚本改为**只含 ASCII**
   （非 ASCII 路径自动转 8.3 短路径）；
2. **VBScript 字面量里的双引号要写 `""`**，嵌套转义会算错（`""""x""""` → `""x""`）
   → 改用 `Chr(34)` **运行时拼引号**，源码里不出现引号；
   同时**只给含空格的片段加引号**（把 `--pid` 也包成 `"--pid"` 会让宿主收不到开关）；
3. **WMI 子进程不继承调用方环境变量**（它由 WmiPrvSE 派生），
   `AQ_DATA_DIR` 会丢 → 宿主拿着空状态报「校验和无效」。
   现在用 `cmd /c set K=V && 真正的命令` 把环境**内联进命令行**。

**宿主日志也补全了**：安装前后各记一次 `AutoQuill.exe` 时间戳，
装完没变化会在日志里明确写「警告：exe 时间戳未变化，安装可能没有真正覆盖」。

### 测试
新增 9 例（宿主日志完整性 / VBS 必须走 WMI / 必须只含 ASCII / 引号运行时拼 /
开关不加引号 / 环境内联 / 短路径 / 分词）；
全量 `tests/run_all.py` **971 例 0 失败**。
## v5.0.0（2026-10-01）

### 修复：评论发出去了，打卡却显示未完成（用户反馈）

**现象**：回复完读者评论，打卡挑战那里一直显示「发布评论✗」——其实评论已经发出去了。

**两个根因**

1. **回复成功后本地从没记账**：`reply_task` 里根本没有 `mark_done`，
   「发布评论✓」完全依赖**读打卡页**；
2. **打卡页有自己的统计延迟**：刚发完就读往往还是「去评论」，
   而旧的 `update_tasks` 会用页面数据**直接覆盖**本地认知 —— 于是永远是 ✗。

**修法（三层，缺一不可）**

- 回复真的发出去了 → **立刻记账**（`checkin.mark_done(state, 'comment')`）；
- `update_tasks` 改为**只升不降**：页面本次读到达成即置位，
  但**已置位的绝不因为一次页面读回 False 而降级**（当天的达成事实不可否认）；
- 新增 `checkin.heal_from_ledger()` **台账追溯**：已经发出去的评论（`sent=True`
  且非演练）即使当时没记账也补上——已经发过的评论不可能再发一次，
  所以必须能从台账追溯，不能干等页面。

同时 `automation/scheduler._checkin_detail()` 在读出状态前先做一次追溯，
**界面下次刷新就会自愈**（今天已经错掉的那条也会变成 ✓）。

### 调整：任务设置只显示真正需要的项（用户口径）

| 任务 | 次数 | 最小间隔 |
|---|---|---|
| 打卡互动 | **固定 1**（不显示输入框） | **不显示**（本身只有一次） |
| 回复评论 | 可设条数 | **不显示**（一天一班，一次性回完） |
| 发布草稿 / 全链路 | 可设篇数 | 保留（多班任务需要） |

实现上复用已有的 `job_mode == "single"` 语义（一天一班），打卡另加 `cap_fixed`
（次数恒为 1，用户手改配置也无效）。

### 修复：窗口顶部又变成白色（深色标题栏）

原来只在窗口显示后 0.3 秒补设一次 DWM 深色属性；真机上（慢启动 / WebView2
首次合成）之后会被重置回白色。现在按 **0.3 / 1.2 / 3 / 6 秒**多档补设
（幂等操作，重复设无副作用），并保留一个 4 秒的时间兜底。

### 修复：排班的两处数学与提示问题

- `feasible_count` 在 `W < G`（时段比最小间隔还短）时返回 1，等于**承诺一个
  放不进去的作业**：先排出来、再在「避让同刻任务」阶段降级成跳过，
  界面上同一件事报两遍（「配额排不下」+「避让后越出时段」）。现在正确返回 0；
- 顺带去掉重复提示：一个都排不下时只留一条说清原因的说明。

### 加固：实例文件写入的原子性

真机日志里出现过一次 `PermissionError(13)`（实例文件固定 `.tmp` 名被占用）。
统一为「进程唯一临时名 + 退避重试」——这是同类问题的第四处。

### 测试
新增 13 例（台账追溯 / 只升不降 / 任务设置形状 / 深色标题栏多档补设）；
全量 `tests/run_all.py` **963 例 0 失败**。

## v4.9.18（2026-09-29）

### 修复：v4.9.17 里换装宿主根本起不来（真机联调抓到）

v4.9.17 换掉了换装宿主（改用 PowerShell），但 spawn 时我同时给了
`CREATE_NO_WINDOW` **和** `DETACHED_PROCESS`——这两个标志**冲突**：
`DETACHED_PROCESS` 让子进程没有控制台，PowerShell 直接起不来。
后果最恶劣的地方在于：**接口照样返回「成功」**，用户点了更新却什么都没发生。

**修法**

- 只保留 `CREATE_NO_WINDOW` + `CREATE_NEW_PROCESS_GROUP`；
- 新增 `_wait_host_started()`：spawn 之后**等宿主写第一行日志**（最多 6 秒），
  没写就如实报「换装宿主没有启动」并把安装包路径留给用户手动兜底——
  绝不再报假的成功。

**真机联调证据（起真实服务 + 真实接口）**

```
POST /api/update/apply?dry_run=true  →  {"ok":true,"dry_run":true,...}
apply.log                            →  === 换装开始（PowerShell 宿主）===
GET  /api/update/status              →  HTTP 200（dry_run 不该退出，确实没退）
```

### 修复：提交记录中文变乱码（发版脚本的坑）

`tools/release.py` 原来只支持 `-m` 从命令行传提交信息，中文经 PowerShell 管道
会被转码 → **提交记录乱码**（v4.9.17 那条已修干净，tag 已前移到正确提交）。
现在支持 `--message-file`（按 UTF-8 读文件）。

### 测试
全量 `tests/run_all.py` **951 例 0 失败**。

## v4.9.17（2026-09-29）

### 修复：点「重启并安装」后黑框不停弹出、界面一直不关（v4.9.15 引入的严重 bug）

**用户实测**：点更新 → 前端显示下载成功 → 点「重启安装」→ **黑框不停弹出又关闭**，
界面始终不关，整个程序像卡住。

**两个根因（都在 v4.9.15 的自动更新里）**

1. **换装进程用错了宿主**：我 spawn 的是 `AutoQuill.exe --apply-update`，
   但冻结态的入口是 **launcher**（它先接管并开窗口）。启动器把这次调用当成
   「正常启动」：开窗口 → 抢单实例 → 失败退出，循环往复 → **黑框反复弹**；
   而主程序始终没退出。
2. **从没请求本程序退出**：`/api/update/apply` 只 spawn 子进程就返回了。
   而本程序的退出要由**启动器**执行（`/api/launcher/quit` 写标志，启动器 5 秒
   轮询到才退）。于是子进程等 60 秒超时 → `taskkill` 强杀 → 又一轮黑框。

**修法**

- 换装宿主改用 **Windows 自带的 PowerShell**（`-EncodedCommand` 编码，彻底避开
  引号/中文路径转义；`CREATE_NO_WINDOW` 隐藏窗口）——它**不是本程序**，
  绝不会自我循环，也不依赖 PyInstaller 的任何路径；
- spawn 之后**立刻写退出请求**（`launcher_config.request_quit()`），启动器随即
  干净退出（窗口 + 服务 + 自动化一起），宿主才开始安装；
- 等待窗口从 60 秒放宽到 **600 秒**，去掉"动不动就 taskkill"的行为；
- 卸载/安装全程 `-WindowStyle Hidden` + `CREATE_NO_WINDOW`，**不再弹黑框**。

**真机验证（用假父进程做的因果实验）**

```
等待主程序退出 pid=36320
主程序已退出              ← 5.3 秒，正好等于假父进程存活时间
安装器返回码=
安装失败，保留安装包供手动安装   ← 安装器故意指向不存在的路径
```

→ 证明宿主**确实在等父进程真的退出**、**没有强杀**、**失败也不破坏现场**。
退出请求那条链路也单测覆盖（写标志 → 启动器轮询条件为真 → 启动时清除）。

**顺带加固**

- 启动时若发现状态停在 `applying`（换装没走完就重启了），判为失败并给出
  安装包路径 —— 不让用户"点了更新却什么都没发生"；
- 新增 `ApplyHostTest` **10 例** + `QuitRequestTest` **2 例**，全量
  `tests/run_all.py` **948 例 0 失败**。

### 修复：排班落盘的原子写会撞锁（全量测试抓到的真实缺陷）

`automation/store._atomic_write` 的临时文件还用**固定名** `.tmp`：同一进程重入
或两个进程同时写同一文件时直接 `PermissionError`，**当日排班就写丢了**。
这是同类问题的第三处（另两处在 `core/progress.py`、`core/update_stage.py`），
现统一为「进程唯一临时名 + 退避重试」，并补 3 例回归测试锁住。
### 优化：CI 与发布流程提速（用户反馈"最后测试和发布太慢"）

- **CI**：去掉 `pull_request` 触发（本仓库直接推 main，推 main+打 tag 会白跑两次）、
  加 `concurrency` 取消排队中的重复运行、pip 缓存 + 一次 pip 调用；
- **新增 `tools/release.py` 一键发版**：测试 → 提交 → 打包 → 打 tag → 推送 →
  建 Release → 回下载校验 sha256 一条命令走完。关键是**全量测试只跑一次**
  （结果用 `--skip-test` 传给构建脚本复用，原来要跑两遍），提交信息走临时文件
  （不再被 PowerShell 的引号打断）。

## v4.9.16（2026-09-29）

### 新增：打卡「发布评论」兜底 —— 最后一班在参考故事下补一条

**用户口径**：回复读者评论那条链路会「挑不出合适的评论」而整体跳过——
界面显示任务完成，实际一条评论都没发出去，打卡的「发布评论」项永远达不成
（今天就是 `发布评论✗`）。而**参考故事此刻就在眼前**，评论别人的回答没有任何
限制条件，所以在当天最后一班就地补一条，做最可靠的保底。

**触发条件（缺一不可）**

1. 当天**最后一班**（`is_last_of_day`）——白天还有机会真的回复读者评论；
2. 打卡的「发布评论」项**还没达成**（`checkin.needs`）；
3. 拿到了参考故事的标题/正文/URL。

**质量要求（不是随便夸一句）**

- 提示词把**参考故事正文**喂进去，要求「点出一个具体细节/情节/感受」，
  并明确禁止「写得好/支持/加油/期待后续」这类空话（容易被判无效评论）；
- 本地硬校验（`comment_fallback.check_comment`）：长度 10-80 字、套话黑名单、
  硬刚语气、表情包文字、**与今天已发评论重复**、AI 味分数；
- 生成不达标 → **宁可不评论，也不留一条废评论**（一条都不发）。

**新增/改动**

| 文件 | 作用 |
|---|---|
| `applications/zhihu_story/comment_fallback.py` | 纯逻辑：提示词 + 校验 + 去重 + 生成重试 |
| `applications/zhihu_story/browser_interact.py` | 新增「给别人的回答发新评论」：`open_answer_comment_editor` / `send_answer_comment` / `verify_answer_comment_landed` |
| `applications/zhihu_story/checkin_task.py` | `maybe_comment_fallback`：触发条件、发送、记账（`source=checkin-fallback`）；关注/赞同都达成时也会走一次 |
| `workflows/base.py` | 把参考故事（标题/正文/URL）一并传进打卡上下文 |
| `automation/executor.py` | 上下文补 `comment` 决策项 |

**真机踩到的两个 DOM 坑（已修，都写进注释）**

- 回答页操作栏是 **fixed 布局**，`offsetParent` 恒为 null → 不能拿它当可见性判据
  （会把「添加评论」按钮全滤掉）；
- 点开评论框后编辑器**未必真的拿到焦点**，此时 `keyboard.type` 打在 body 上
  （文字一个字没进去、「发布」永远禁用）→ 改为优先用 Playwright 对元素
  `type()`（自己负责聚焦），并把「发布」按钮定位放宽（不做可见性过滤）。

**验证**

- 新增 `CommentFallbackTest` **16 例**（提示词 / 各项校验 / 生成重试与空输出 /
  触发条件 / 不达标不发 / 失败不记账 / 与今日评论去重），全量
  `tests/run_all.py` **938 例 0 失败**；
- **真机 dry-run（已登录会话）**：回到参考回答页 → 打开评论框 → 输入贴题评论 →
  「发布」由灰变亮 → 确认可发布后清空，**未点发布、账号未改动**；
- 排查过程中的两个教训也记一下：未登录会话下知乎**不渲染评论输入框**（探针一度
  误判为「页面改版」）；同一页面重复调用会因评论框已展开而误报「找不到入口」。

## v4.9.15（2026-09-29）

### 新增：一键自动更新（P1）——点一下，剩下的它自己做完

**用户口径**：像 Clash Verge 那样，检查到新版本 → 点一次「更新」→
自动下载、装好、重启，安装包自动删掉，不用再跳网站手动下载安装。

**流程**（一键到底）

```
检查更新（已有）→ 点「确定」
  → 后台下载（带进度，显示 已下载 xx MB / 43.5 MB）
  → SHA256 双源校验（release 的 .sha256 资产 + GitHub API 的 digest）
  → 校验通过 → 按钮变「重启并安装」→ 再确认一次
  → 拉起独立换装进程 → 主程序退出 → 静默安装到原目录 → 自动重启 → 删除安装包
```

**关键技术点**

- **运行中的 exe 不能被替换** → 换装由 `tools/apply_update.py` 这个
  **脱离主程序的独立进程**完成（DETACHED_PROCESS，父进程死掉不影响它）；
- **必须装回原安装目录**：从 `sys.executable` 取（你机器上是 `D:\AutoQuill`，
  而不是安装器默认的 `%LOCALAPPDATA%\Programs\AutoQuill`），显式传
  `/DIR="..."`；
- **安装器不许自己关程序**：新增 `CloseApplications=no` / `RestartApplications=no`，
  把「什么时候退」的控制权留给换装进程；
- **换装脚本必须进包**：`tools/apply_update.py` 加入 PyInstaller datas，
  并由 `main.py` 在**文件最顶端**按脚本路径分流（换装进程不加载任何业务模块）。

**安全底线**

- **双源校验**：`.sha256` 资产与 API digest 必须一致且匹配；不一致/拿不到校验和
  → **直接拒绝更新**（不提供"仍然安装"）；
- **永远由用户点确认**（两次：开始下载 + 开始安装），不会在你写文章时偷偷换装；
- **失败可手动兜底**：安装包保留、`/LOG` 全量日志、状态写
  `data/update/stage.json`；界面直接给出安装包路径与日志尾部；
- 下载**带重试**（3 次退避）、先写 `.part` 再原子改名、失败清理半截文件
  —— 真机实测：43.5 MB 一次成功 3.6 秒；首次实测遇到 CDN 读超时，故把超时
  拆成（连接, 读）并加重试。

**新增/改动**

| 文件 | 作用 |
|---|---|
| `core/updater.py` | 纯逻辑：解析 release、版本比较、下载（重试）、双源校验、安装参数、目录探测 |
| `core/update_stage.py` | 状态机落盘（idle→downloading→staged→applying→done/failed），跨进程唯一真相 |
| `tools/apply_update.py` | 独立换装进程：校验 → 等父进程退出 → 静默安装 → 重启 → 清理 |
| `webui/update_api.py` | 接口：`/api/update/status\|download\|apply\|restart\|cleanup` |
| `webui/static/app.js` | 「检查更新」按钮接一键流程（进度、二次确认、失败原因） |

**验证**

- 新增 `tests/test_updater.py` **37 例**（版本比较 / 资产解析 / digest 解析 /
  校验失败拒绝 / 状态机与坏文件回退 / 静默参数 / 安装目录探测 / 下载重试 /
  双源交叉验证），全量 `tests/run_all.py` **919 例 0 失败**；
- **真机端到端（dry-run）**：真下载 43.5 MB → 双源校验通过 → 状态 `staged` →
  `main.py --apply-update --dry-run` 走通 → 校验与参数正确 → 未安装、未重启、
  安装包保留；
- **唯一未测**：真的替换你机器上的 `D:\AutoQuill`（那会覆盖你正在用的安装）。
  这一步留给你第一次点「重启并安装」时验证。

### 补充修复（同版本内，真机验证时发现）

- **原子写在并发时会撞锁**：状态/快照的临时文件用了**固定名** `.tmp`，
  两个进程同时写就 `PermissionError`（真机实测：主程序校核与换装子进程并发）。
  现在临时名带 pid+序号，并在被占用时退避重试（`update_stage` 与 `progress` 两处）。
- **冻结态换装入口**：`--apply-update` 只在 main.py 里分流是不够的——
  打包后的真正入口是 `tools/launcher.py`（它先接管并开 GUI 窗口）。
  现在 launcher 与 main.py 都分流，并支持 `AQ_APPLY_UPDATE=1` 环境变量
  （比命令行参数更可靠）；换装进程第一步就把自己的 stdout/stderr 接到
  `apply.log`，任何异常都留痕，不再"点了没反应"。
- `tools/apply_update.py` 进 PyInstaller datas，并由 `core.updater` 统一
  在源码态/冻结态的所有可能位置定位它。

## v4.9.14（2026-09-29）

### 修复 + 稳定期收口：回滚「跨线程唤醒浏览器」的回归，reply_comment 退出默认

**事故（用户 09-29 反馈：加了打卡/回复之后开始频繁报错）**。先把账拆清楚：

| 日期 | full_chain | publish_drafts | checkin | reply_comment |
|---|---|---|---|---|
| 09-25 | 10 成功 | 9 成功 / 1 需人工 | — | — |
| 09-26 | 10 成功 | **10 成功 · 0 失败** | — | — |
| 09-27 | 10 成功 | **10 成功 · 0 失败** | 1 成功 | **3 失败** |
| 09-28 | 9 成功 | 7 成功 / **5 失败** | 1 成功 | **4 失败** |
| 09-29 | 1 成功 / 1 需人工 | 1 成功 / **2 失败** | — | — |

用户的判断准确。但要区分两件不同的事：

- **reply_comment 是新功能引入的真问题**（09-27 `profile_in_use` 漏 import、
  发送后误判；09-27/28 共 7 次失败）；
- **publish_drafts 的判定一直很脆弱，只是以前从不较真**——那两天「10 条全成功」
  是因为判定只读一次草稿箱、从不核对服务端回执；09-28 那 5 条失败**全是「其实
  发出去了」的误报**（老判定 + 我 4.9.11 前的改动）。

**本次回滚（我引入的回归，09-29）**

- 现象：`publish_drafts` 与 `full_chain` 连续报
  `It looks like you are using Playwright Sync API inside the asyncio loop`，
  自动化随后被暂停（`deepseek_login` 预检失败）。
- 根因：我在 v4.9.13 的「撰写前校核」里调了 `get_browser()`——而 full_chain 的
  浏览器是 **TaskRunner 在另一个线程**里创建的，于是共享单例被创建在调度线程，
  Playwright 的 sync API 跨线程使用直接抛错。**为了省一次浏览器启动，把单例在
  错误的线程里唤醒了。**
- 修法：
  · `_full_chain` 里**删掉**这次校核（进度校核只在「本线程自己建浏览器」的
    作业里搭车：发布前 / 发布失败后 / 打卡 / 回复，覆盖已足够）；
  · `_sync_progress` 只允许用 `get_shared_browser()`（**只取不建**，没有就跳过）；
  · browser_pool 新增 `get_shared_browser()`：没有实例返回 None，**绝不顺手创建**。

**稳定期收口（用户 09-29 选择「保守版」）**

- `reply_comment` 移出 `DEFAULT_ENABLED`：它是唯一需要「共享浏览器 + 网页版大模型」
  双通道的一环，也是连续出错并被熔断的那一环。**已有计划的显式开关不会被覆盖**，
  要用的用户在面板上手动打开即可；
- **打卡保持开启**（09-27/28 两次都是成功的，且它同时承载「撰写时顺带关注/赞同」，
  关掉会连带停掉每天要做的打卡）；
- 结果：稳定期只跑 `full_chain` + `publish_drafts` + `checkin`——就是 09-25/26
  两天 100% 干净的那个组合。

**新增护栏（这类 bug 不许再悄悄回来）**

`tests/test_automation_core.py::BrowserThreadingGuardTest`：用 AST 检查
（不看注释）确保 `_full_chain` 不调用 `get_browser` / `_sync_progress`，
`_sync_progress` 不调用 `get_browser`，且 `get_shared_browser()` 在无实例时
只返回 None 而不创建。

**验证**：全量 `tests/run_all.py` **882 例 0 失败**。

## v4.9.13（2026-09-28）

### 新增：进度校核 —— 计数只认线上（本地台账降级为审计日志）

**问题（用户 22:35 反馈）**：本地记录 7 篇，账号里其实发了 10 篇，
后面还规划着 3 篇、甚至排到时间轴之外。根因不是"数据脏了"，而是**计数口径放错了层**：
配额用「台账里 `status==done` 的 units」当已完成量，而**误报的失败会把已发布的内容漏掉**，
规划器于是以为还差 3 篇、重复排班。

**核心原则：让"今天做了多少"只有一个出口，且必须来自线上。**

数据源（真机确认是创作中心自己在用的正式接口，不用抠 DOM）：

| 用途 | 接口 | 关键字段 |
|---|---|---|
| 今日已发布 | `/api/v4/creators/creations/v2/answer?start=<今日0点>&end=<now>&sort_type=created` | `paging.totals` = 今日篇数；`data[].data.{id,created_time,question_id,title}` |
| 待发草稿 | `/api/v4/answer-drafts/count` | `count` |

时间区间由接口自己过滤，不解析「2 小时前」这种相对时间；两条各 <1 秒返回。

**模块划分（两个新模块，职责单一）**

```
core/progress.py                       纯逻辑：接口 JSON → 不可变快照、计数合并、差异记录
                                        （不认识浏览器、不认识 automation）
applications/zhihu_story/browser_progress.py   只读原语：把两个接口的原始 JSON 取回来
webui/site_progress.py                 编排：读页面 → core 解析 → 落盘 → 记差异
```

依赖方向单向：`automation → core ← webui`；`planner` 不认识网页，网页不认识台账。

**搭车校核（成本≈0）**

成本大头是拉起浏览器（~1.6s + 会话），不是读接口（<1s）——所以校核**搭车**在
已经开着的浏览器上，不额外拉起、不与任务抢 profile 锁：

- 每个自动化任务开始（发布草稿 / 打卡 / 回复评论 / 撰写前的共享浏览器）；
- **发布失败后当场再校核一次**（这篇草稿已不在草稿箱 → 线上数字会把它补回来）；
- 开机首次任务、日切自然发生。

**计数出口只改一处**

`automation/store.py::done_counts`：线上可核对的任务类型（publish_drafts）取
`max(台账, 线上今日篇数)`。取 max 的理由：线上更大 → 补回误报的漏算；
线上更小（接口滞后）→ 不把已完成的算没；**读不到 → 原样沿用台账，绝不猜**。

**时间轴自洽**

配额已满时，之前排下的「待执行」作业会退场并注明原因（`配额已满（已完成 10/10，
含线上校核修正）`），不再挂着永远不会执行的作业、也不会排到时间轴之外。
手动作业与演练作业永不退场。

**边界与失败处理**

- 读不到（未登录/改版/超时）→ 返回 None，计数**退回台账**并记 warning；
- 快照带 `day` 且**跨天自动失效**，不会拿昨天的数字算今天；
- 差异只追加 `data/state/reconcile.jsonl`，**不改写历史台账**（不为对账抹掉证据）。

**验证**

- 新增 `tests/test_progress.py` **25 例**（解析两层结构 / 跨天失效 / 坏文件回退 /
  取 max 语义 / 配额退场 / 手动作业豁免），全量 `tests/run_all.py` **879 例 0 失败**；
- 真机校核：线上读到「今日已发布 **10** 篇 · 待发草稿 2 篇」，与账号事实一致；
  差异记录自动写下「台账 7 vs 线上 10，差 +3」——正是今天那 3 条误报的失败。

### 测试
全量 `tests/run_all.py` **879 例 0 失败**。

## v4.9.12（2026-09-28）

### 修复：界面报「发布失败」但账号里真有新回答（前后不一致）

**事故（用户 21:35 反馈，双向确认）**：界面/台账显示 `publish_drafts` 失败
（「点击「发布回答」失败：no-button」），但账号里 21:32:59 确实多了一篇新回答
（id 2088018397955094230，作者=本人，发布时间与运行时刻一致）。

**根因：一次发布走了两条点击路径，第二条把第一条的成果报成了失败。**

`publish_draft` 里有一段「预检」用的 `_PUBLISH_BTN_JS`，它在**非演练时是真的会点
按钮的**（参数 `not dry_run`）——于是：

1. 预检那次点击把发布**发了出去**，按钮随即变灰、页面开始提交；
2. 紧随其后的「真实鼠标点击」因为按钮已 disabled，Playwright 的 actionability
   检查一直等到超时抛错；
3. 代码把这次超时当成「没点中」，直接返回 `no-button` 失败——
   而服务端那边已经发布成功了。

**修法（三层，缺一不可）**

- **只保留一条点击路径**：删掉预检点击（`_PUBLISH_BTN_JS` 现在只用于演练探测），
  且点击前先等按钮**可用**（`is_enabled()`），不再对着 disabled 按钮硬点；
- **点击超时不再等于失败**：`_click_publish_native` 遇到 actionability 超时返回
  「不确定」，再等一小会儿看结果（URL 是否跳到回答页 / 服务端草稿是否清空 /
  回执是否 `code=0`）；
- **判定收成一个纯函数** `_publish_verdict(...)`：把所有事实摆在桌面上，
  **成功优先于失败**；只有在「草稿确实还在草稿箱」时才敢说「确定没发出去」，
  否则一律按「不确定」上报（不确定就不许自动补发）。

失败路径还会**再跟草稿箱核对一次**（`_reconcile_failure`）：这篇草稿不在草稿箱里了，
就按成功收尾，绝不输出与账号事实相反的结论。

**验证**：新增 `PublishVerdictTest` 8 例覆盖全部事实组合（含本次事故的直接复现）；
全量 `tests/run_all.py` **854 例 0 失败**；真机演练（不点击）确认主流程未被改坏。

> 注：v4.9.11 是同一批修复的第一个包，本版（v4.9.12）**包含 v4.9.11 的全部内容**，
> 并补上这条一致性修复——请直接安装 v4.9.12。

## v4.9.11（2026-09-28）

### 修复：发布草稿「点了发布没反应」+「明明发出去了却报失败」

**背景（安装版真机日志）**：连续出现两类报错——
`发布草稿：已点发布，但 90s 内未确认到结果`（连败 3 次被自动停用）、
`回复评论：发送未确认：已点发送，未在本页确认到`（同样连败 3 次被停用）。

**1）发布草稿：三处真因，逐一坐实并修掉**

用真机探针一步步对照（JS 点击 vs Playwright 真实点击 + 抓包）拿到硬证据：

- **① JS 的 `hit.click()` 发不出发布请求**：点完按钮只是变灰，页面**没有任何网络请求**；
  换 Playwright **真实鼠标点击**后 `POST /api/v4/content/publish` 立刻发出。
  现在点击一律走真实鼠标点击（不可用时才退回 JS 点击），并**重试等按钮渲染**——
  真机上按钮晚于编辑器出现，单次查找会误报「找不到发布按钮」。
- **② 服务端用 HTTP 200 + `body.code` 表达业务失败**：
  该问题下服务端回 `{"code":403,"message":"当前问题不支持开启送礼物"}`
  （编辑页「发布设置 → 送礼物设置」默认是「开启送礼物」，而这个问题不支持）。
  旧代码只看状态码 → 把「被拒绝」当成「已在路上」，只能干等 90s 报「未确认」。
  现在**监听发布接口回执**：收到 `code!=0` 立刻如实上报服务端原话；
  命中「送礼物」时**自动把发布设置切成「关闭送礼物」并重试一次**。
- **③ 重试成功后仍被判失败**：`code=0`（已受理）但草稿/URL 未及时刷新时，
  旧循环会一直转到底再报失败。现在「已受理」即按成功收尾，并说明「草稿尚未刷新」。

修完后的真机验证：那篇卡了 3 次的草稿《在古代如果被皇上赐死…》
**一次跑通**（`code:403` → 关闭送礼物 → `code:0` → 跳到回答页）。

**2）评论回复：发送后的核实不再「自己把请求掐死」**

- 真因：点完「发布」后代码立刻 `goto` 同一 URL 重新采集管理页，
  **整页重载把还在飞的发布请求一起掐死**，于是每个回复都变成「已点发送，未确认到」；
- 现在：点完**先原地等**（等回执 + 等我们的回复渲染出来），
  读不到才跳到回答页做二次核实（重载 + 展开「最新」）；仍然读不到时按
  「已发送未确认」返回——**不重发、不算任务失败、不触发熔断**；
- 管理页采集支持 `go=False`（不导航，只读当前 DOM），核实路径不再换页。

**3）「已发出但没确认到」不再当成失败**

- 旧口径把它记 `failed`：连败 3 次触发熔断，把「回复评论」整类任务**自动停用**
  （用户侧表现：任务莫名消失、再也不回复）。现在按**完成（待人工核对）**处理：
  占配额、不补位、不熔断，通知里写清「已发送但未确认」；
- 顺带修：本轮一条都没回时，台账/通知不再把**前几轮的旧失败原因**一起带上
  （旧写法会出现「本轮没挑出评论：发送未确认：…（上一轮的旧账）」，看着像又失败了）。

**4）顺手加固**

- 网页版驱动偶发「读回空内容」（日志里 `判定完成（15s，1 字符）`）时，
  回复生成改为**另起一轮提问重试**（不复用那次空会话），不再白扔一次回复机会；
- 发布失败一律留**现场截图 + 页面状态**（`data/cleanup/page_*.png`），
  通知里能区分「请求根本没发出去」与「服务端拒绝」；
- 发布/回复相关单测新增 12 例（回执解析、送礼物重试只重试一次、
  监听器异常路径也要摘掉、空内容重试预算）。

**验证**：全量 `tests/run_all.py` **845 例 0 失败**；真机对照实验见
`tools/archive/probes/diagnose_publish_click.py`（JS 点击无请求 vs 真实点击有请求）、
`verify_publish_gift_fix.py`（403 → 关闭送礼物 → 成功发布）。

## v4.9.10（2026-09-27）

### 新增：评论回复改从「管理页」发起（修掉已知限制）+ 打卡/回复默认开启

**1）回复路径搬到评论管理页（推荐路径）**

- 背景：回复原先在**回答页**发起，而回答页按热度只渲染前 N 条评论（实测某回答 **76 条只渲染 11 条**），
  从管理页选中的评论一旦不在其中就「找不到这条评论」；
- 现在：**在管理页的评论卡片上直接回复**（评论就是从那儿挑的，必然在场）；
  只有「连卡片都找不到」时才回退到回答页路径再试一次；
- ★ 只要点过「发布」就绝不换路径重试——宁可漏一次确认，也不重复打扰读者；
- 发送后核实：重新采集管理页找我们的回复；找不到再用回答页「重新加载 + 切最新 + 正文搜索」核实；
- 附带修：知乎按钮文本是「零宽字符 + 换行 + 文字」，原来的清理函数比不出「回复」，
  新增 flat()（零宽 + 所有空白一起去掉）后才在管理页匹配上。

**2）打卡互动与回复评论默认开启**（用户 2026-09-27 口径）

- 新增 DEFAULT_ENABLED：新装（计划里没有该键）时四个任务默认全开；
- **已有计划里的显式开关永不被覆盖**——包括熔断自动停用后的 enabled=false（升级后仍需手动打开）；
- 回复评论仍默认**演练**（只生成不发送），面板上可一键切「自动发送」。

**3）测试护栏（顺手修掉的连环保育）**

- 默认开关改成全开后，test_automation_core 的 API 用例里有几个计划没显式关掉新任务，
  调度器真的跑了一班 → 拉起真浏览器、占住 profile 租约没释放 → 后面 test_automation_publish
  全部 BrowserBusy 报错；
- 修法：该测试类加**硬护栏**（禁止开浏览器 / 禁止启动作业），并在用例里显式关掉全部四类任务。

**验证**：全量 **833 例 0 失败** + 浏览器/登录态相关 **185 例**全通过 + tools/auto_test.py **31/31** +
pyflakes 全仓库无「未定义名字」；真机演练：管理页卡片 → 回复 → 编辑器 → 输入 → 「发布」可用 → 清空（未发送）。

## v4.9.9（2026-09-27）

### 修复：评论回复的两处真机问题（真机发送验证时发现）

**背景**：应要求把「真实发送」这一段也验证掉。真机跑通后发现两个问题——
发送其实成功了，但产品会**误报失败**；目标评论还可能**压根读不到**。

**问题 1：发送后误报「未确认到回复落地」**
- 现象：点完「发布」返回 `ok=false / 已点发送，但没确认到回复落地`，
  但刷新页面能看到回复确实发出去了（打卡页「发布评论」也已变 ✓）；
- 根因：点完发布**立刻读当前 DOM**——知乎要重新渲染嵌套结构，这一刻读不到，
  于是明明成功却报失败（假警报）；
- 修法：加「慢路径」核实 `verify_reply_landed()`——等几秒 → 重新加载页面 →
  展开评论区（切「最新」）→ 在评论区正文里找我们的回复文本，找到才算落地；
  `comment_replied()`（发送前判断「这条回过没有」）同样加了正文兜底。

**问题 2：目标评论读不到（回答页只渲染前 N 条）**
- 现象：某回答有 **76 条评论**，页面默认按「热度」只渲染 11 条；从管理页选中的评论
  若不在其中，回答页上就「找不到这条评论」；
- 修法：`read_answer_comments()` 展开后**自动切到「最新」排序**（真机实测：切完就
  读到了目标评论），再做有界加载。

**真机验证（2026-09-27 晚）**：
- 评论回复全链路**首次真跑通**：管理页 20 条 → 预筛 → 选中 → 读原文 → 生成 → 发送 → 落地；
- 实际发出的回复（用户过目过）：「你这篇文到底啥意思」→
  「没啥深意，就一狗血爽文，看个热闹。」；回答页确认显示为「朔风鸣朗月清 · 作者 · 刚刚」；
- 顺带把当日打卡补齐：**关注知友✓ / 送出赞同✓ / 发布评论✓（3/3）**。

**已知限制（下一步）**：回复仍在**回答页**发起。若目标评论既不在该回答的「最新」批次、
也不在管理页首屏 20 条里，会「找不到这条评论」而跳过（安全失败，绝不会发错）。
更稳的做法是从**管理页卡片**直接回复（评论就是从那儿挑的、必然在场），列入下个版本。

## v4.9.8（2026-09-27）

### 修复：回复评论在真机上「一执行就失败」（用户 2026-09-27 安装后实测）

**现象**：安装后打开「回复评论」，每次执行都失败，连试 3 次后被熔断自动停用该类任务。

**真机日志取证**（`%APPDATA%\AutoQuill\logs\autoquill_20260927_134501.log`）：

```
18:02:09 [ERROR] 自动化作业异常：auto:2026-09-27:reply_comment:single:0
Traceback (most recent call last):
  File "automation\scheduler.py", line 321, in _run_job
  File "automation\executor.py", line 354, in execute
  File "automation\executor.py", line 297, in _reply_comment
NameError: name 'profile_in_use' is not defined
→ 18:32 重试同样报错 → 19:02 第三次 → 「回复评论 连续失败 3 次，已自动停用该类任务」
```

**根因**：`_reply_comment` 里 `if profile_in_use():` 写在了 import 之前（漏 import）。
处理器一进来就炸，一次真实的挑评论/写回复都没跑到。单元测试全绿是因为
**没有任何用例真的调用过这个处理器**（浏览器相关的处理器一直是「靠真机验证」的盲区）。

**修法**：
- 前置检查要用的 import 全部提到使用之前（并把这段事故写进注释，防止再犯）；
- 顺带修掉 pyflakes 扫出的另一处同类隐患：`main.py` 批量循环的异常分支调用早已随 OCR
  模块删除的 `take_screenshot()`——真走到那里会二次抛错、把真实错误盖掉；
- **新增两道发布前防线**（`tests/test_static_checks.py`）：
  1. **pyflakes 静态扫描**全仓库的「未定义名字」（`from x import *` 的提示不算）；
  2. **处理器冒烟**：把每个作业处理器的前置检查段真跑一遍（浏览器/驱动全部 mock 掉），
     任何 `NameError` / `AttributeError` / `ImportError` 一律判失败；
  已用带 bug 的版本反向验证过：两条防线都会红（不带防线时是「全绿装机、真机才炸」）；
- `pyflakes` 加入 `requirements.txt`，CI 也跑这道扫描。

**测试**：全量 **831 例 0 失败**（新增 2 例防线用例）。

### 给已安装用户的说明

熔断已经把「回复评论」任务自动停用了（`plan.json` 里 `enabled=false`）——装上本版后
需要在自动化面板里**重新打开**该任务的开关。

## v4.9.7（2026-09-27）
### 修复：检查更新「有时能查到、有时弹无法连接更新服务器」（用户 2026-09-27 反馈）

**现象**：安装版点「检查更新」，有时正常、有时弹「无法连接更新服务器：HTTPError」。

**根因**：原来的实现只有**一条通道**——匿名打 `api.github.com/repos/.../releases/latest`。
GitHub 匿名接口每小时只给 60 次，共用出口 IP（或经代理）时很容易吃到 403 限流；
GitHub 自身的瞬时 5xx 也会直接命中。而代码是「拿不到就立刻放弃」，并把异常类名
（`HTTPError`）原样抛给用户——既不重试、也没有第二通道、更没说清到底怎么了。

**修法**：
- **三条通道依次兜底**：① GitHub API（信息最全）→ ② `releases/latest` 的网页跳转
  （普通网页请求，**不吃 API 限流**）→ ③ `releases.atom` 订阅源（最省流量，几乎不会限流）；
- **瞬时错误重试**：429/500/502/503/504 自动重试一次再换通道；
- **人话报错**：区分「限流（并解释 60 次/小时）」「GitHub 暂时不可用」「网络超时/代理」
  「仓库不存在」，任何失败都附上发布页链接；
- **缓存分级**：成功缓存 60 秒（避免连点烧额度）、失败只缓存 10 秒（再点一次能真重试）；
- **失败时附带上次成功结果**（`last_latest`），界面提示「上次成功检查到的最新版本：x.x.x」；
- 前端失败弹窗改成「原因 + 上次结果 + 点确定打开发布页」，不再只丢一句 HTTPError。

**测试**：新增 7 例（API 成功走 api 通道 / 403 限流自动降级到网页跳转 / 跳转失败再降级到订阅源 /
限流文案带「限流」且保留下载页链接 / 5xx 重试一次 / 失败短缓存 / 失败时回报上次成功结果），
`tests/test_webui_server.py` 92 例全绿。

## v4.9.6（2026-09-27）

### 新增：打卡挑战（创作打卡挑战赛）——写草稿顺带关注/赞同 + 晚间巡检兜底（2026-09-27）

**背景**：知乎「创作打卡挑战赛」每日要求「1 个以上创作任务 + 3 个以上互动任务」。
创作任务（发布回答）早已由自动化覆盖；互动任务池有 5 项，取其中 3 项即可达标，
本版把「关注 1 位知友」「送出 1 个赞同」两项搭在写草稿的顺风车上（零额外导航），
「发布 1 条评论」由后续的评论回复链路承担。

**真机探针（2026-09-27，用户授权）**：
- 打卡页：`https://www.zhihu.com/parker/campaign/<id>`，今日任务 = `div.tasktree-item`
  （`-top` 是分组容器），按钮文案即状态（`已完成` / `去发布` / `去评论`…）；
- **当期入口自动发现**：创作中心首页的「去打卡」链接直接指向当期 campaign，
  每期换 id 也不用改配置；
- **关注 / 取关 / 赞同 / 取消赞同都是一次点击直接生效、没有确认弹窗**
  （原以为取关要二次确认，实测不需要），动作真落服务端（reload 后状态保持）；
- 关注按钮三态：`关注` / `已关注` / `互相关注`；赞同按钮：`赞同 N` / `已赞同 N`。

**新增能力**：
- `applications/zhihu_story/browser_interact.py`：互动 DOM 原语（打卡页解析、
  回答页目标列表、关注/赞同与幂等设置、评论管理页采集、回答页评论区读取）；
- `applications/zhihu_story/checkin_task.py`：把决策落成页面动作（含「翻转」：
  取关再关注 / 取消赞同再赞同）；
- `core/checkin.py`：当日快照 + 台账 + 决策纯逻辑（跨天自动重置；
  **打卡页状态优先**——你手动点过的不会被重复操作），以及评论回复台账（同一条永不回第二次）；
- 自动化新增任务类型 `checkin`（打卡互动巡检，默认**关闭**，晚上 20:30–22:30 一班）：
  刷新当日打卡状态；关注/赞同没达成时自己找目标补做（当天最后一班允许翻转）；
- 写草稿顺带互动：`full_chain` 启动时按当日打卡状态注入上下文，提取成功后由工作流执行；
  没启用打卡任务时**零开销、零行为变化**；当天最后一班写草稿才允许「翻转」兜底。

**排班语义新增 `job_mode: single`**：这类任务一天只排一次班、一个作业扛全部配额，
「时段内随机取一个时间点，一次把该做的都做完」，不摊成好几波（用户 2026-09-27 口径）。

**测试**：新增 `tests/test_browser_interact.py`（28 例：按钮态/任务解析/时间解析/去重键/JS 锚点）、
`tests/test_checkin.py`（12 例：跨天重置/状态并集/决策分支/翻转判定/台账去重），
并在 `test_automation_core.py` 补打卡排班契约 9 例；全量 `tests/run_all.py` **768 例 0 失败**。

**真机串联验证**（`tools/archive/probes/verify_checkin_flow.py`，只读）：入口自动发现 ✓、
今日任务解析 ✓（7 项状态全对）、回答页目标列表 ✓（作者+关注/赞同态）、
`run_checkin_job` 全链路 ✓ 且当日已完成时**正确零动作**。

### 新增：评论回复链路（默认演练，2026-09-27）

**做什么**：从评论管理页首屏 20 条里挑**最友善**的读者评论回复；戾气大的、引流的、
纯表情的、已经回过的自动过滤；回复长度跟着对方走（对方几个字就回几个字，下限 10 字，
不出现对方用户名，只用「您 / 你」）。每天条数在面板上设，一天一班、一次把该回的都回完。

**新增能力**：
- `applications/zhihu_story/reply_prompts.py`：两套提示词（① 只喂编号+正文、**刻意不喂用户名**，
  挑最友善的一条；② 结合对方评论+当时题目+回答节选写回复）+ 本地硬校验（长度区间 / 套话 /
  硬刚语气 / 用户名 / 表情包 / AI 味）+ 带反馈重写指令；
- `applications/zhihu_story/reply_task.py`：编排（采集 → 预筛 → 大模型挑人 → 读回当时题目与回答
  → 写回复 → 校验重写 → 发送/演练 → 落台账 → 删会话）；
- `browser_interact.ReplyActionsMixin`：按**评论正文**定位（不用序号，新评论会让序号漂移）、
  打开回复编辑器、键盘输入中文、等「发布」变可用、发送、以及「这条评论我回过没有」的核实；
- 自动化新增任务类型 `reply_comment`（默认**关闭**、默认**演练**）；面板上「模式」一键切「自动发送」；
- 台账 `data/state/comment_replies.jsonl`：同一条评论永不回第二次；**演练草稿不算占用**
  （切自动后那条评论仍可回复）。

**真机证据**：
- 演练编辑器（`verify_reply_dryrun.py`）：填入 → 确认可发布 → **未发送** → 编辑器已清空 →
  评论区嵌套数不变（四步全对，零真实评论产生）；
- 端到端演练（`verify_reply_job_dryrun.py`，真跑网页版大模型、真读回答页、**不发送**）：
  · 评论管理页读到 20 条 → 预筛剩 10 条（过滤 7 条：戾气 3 / 无内容 4）
  · 大模型选中「被抢走的提成得上百万了吧，不走劳动仲裁？」，生成的回复是
    「想过，提成都是口头画的饼，聊天记录也删了，仲裁没证据。」（24 字 → 27 字，本地校验 0 问题）
  · 收尾顺手刷新打卡状态：关注知友✓ / 送出赞同✓ / 发布评论✗
- 修掉两个真机踩出来的坑：回答页顶部**问题头部也有「N 条评论」**（点错会展开问题的评论，
  现在只在「本回答的操作栏」里找按钮）；论坛式表情 `[蹲][哇]` 之前没被识别成「无内容」。



### 新增：单次任务轴（打卡互动 / 回复评论从主时间轴搬家）+ 阶段闸门（2026-09-27 用户第二轮反馈）

**问题（用户指出，实测确认）**：打卡检查与回复评论的随机落点互相独立，检查可能抢在回复前面跑，
报告一个「还没做完」的假象；调度器原来只看「到点没 + 优先级」，没有任何先后保证。

**修法**：
- **阶段闸门**（`automation/planner.due_jobs`）：阶段 2 的打卡检查必须等阶段 1 的回复评论进入终态才派发；
  判据只要「已结束」不要求「成功」（回复失败/跳过也放行，否则回复一挂检查也废）；
  安全阀：前序作业时段已过 → 放行，不把检查卡死一整天；
- 窗口与优先级：回复 10:00–20:00、检查 20:30–22:30（留重试余量）；优先级 发布→写草稿→回复→检查；
  打卡检查失败自动补位重试一次；
- **UI 重构**：主时间轴只留「要做 N 次」的任务；新增「单次任务轴」（点 + 阶段编号 + 连线）；
  轴下方两张详情卡（打卡：三项达成/谁完成的/补做记录；回复：抓取与过滤统计/今天的回复全文/演练或已发送）；
- **视觉分工**：颜色继续只表达状态；任务身份用形状（◆回复 ●检查 ■生成 ▲发布）+ 编号 + 中文标签。

**验证**：`tools/archive/probes/shot_single_axis.py`（独立数据目录起服务 + 真开页面截图）
渲染出 2 个标记 / 2 张卡 / 主时间轴只剩 2 条泳道、0 console 错误；`tools/auto_test.py` 31/31 通过；
全量 `tests/run_all.py` **819 例 0 失败**（新增阶段闸门与详情组装 12 例）。
**UI 对齐修订（同日第二轮）**：单次任务轴改为**复用主时间轴的组件**——同一套刻度尺（含左侧标签列，
两条轴时间原点对齐）、同样的泳道行结构、「允许执行时段」淡紫底与现在线；单次任务只是把长条块换成
药丸标记（◆/● 形状 + ① 编号 + 时间，底色=状态）。修掉一个真 bug：轴上的药丸与卡片状态标签曾共用
同一个 class（前者绝对定位），导致卡片上的「还差 1 项」「演练（不发送）」飘到轴那一行；现已拆成
`.sa-pill`（轴）与 `.sa-chip`（卡片）。验证：截图复核 + 819 例单测 + `tools/auto_test.py` 31/31 全绿。

## v4.9.5（2026-09-26）

### 修复：知乎登录态「隔天/重启就失效」+ 重新登录打不开窗口（用户 2026-09-26 实测）
- **现象**：安装版常驻运行后，每次重启电脑或放置一天左右，知乎登录态就失效、要求重新登录；
  这次连「重新登录知乎」都开不出窗口，日志里一堆报错
- **真机日志取证**（`%APPDATA%/AutoQuill/logs/autoquill_20260926_085549.log`）：
  · 08:55:50 启动即按计划恢复调度 → 立刻跑 full_chain（共享浏览器 08:55:53 起来）
  · 08:55:57 另一个实例（登录检查/面板轮询）也想开浏览器 → 08:55:58 起
    **「清理残留 Edge 进程」把 9 个 PID 全杀了**，而且每次重试杀得更多（9→10→13→14→18）
  · 随后 `浏览器 3 次启动失败 … exitCode=21`、`首启引导：知乎登录异常：
    Target page, context or browser has been closed`，以及
    `检查失败：It looks like you are using Playwright Sync API inside the asyncio loop`
- **三个真 bug（互相放大）**：
  1. **同一 profile 并发启动**：自动化常驻后，任务浏览器、网页版登录检查、知乎登录态检查、
     登录引导、看板/草稿箱会**同时**去开同一个 user-data-dir——第二个必然 exitCode=21 失败；
  2. **「清理残留进程」自伤**：它按命令行匹配 taskkill，会把**自己正在干活**的浏览器一起杀掉
     → 任务中断、**cookie 来不及落盘**（SESSIONID 这类会话 cookie 丢失 = 知乎判定登出），
     并形成「越杀越起不来」的死循环——这就是「隔天/重启就要重登」的直接机制；
  3. **启动失败泄漏 Playwright 驱动**：`sync_playwright().start()` 会在当前线程跑一个事件循环，
     失败路径只把 `self._pw` 置空、没有 `stop()` → 该线程之后任何 `sync_playwright()` 都报
     「inside the asyncio loop」，把 FastAPI 线程池的 worker 逐个毒化（所以检查接口接连报错）
- **修法**：
  · **profile 生命周期租约**（`web_drivers/browser_pool`）：谁 `start()` 谁持有、`close()` 才释放。
    任务/登录引导拿不到就**排队等**（任务 90s、登录引导 240s），只读检查（知乎/网页版登录态）
    拿不到就**立刻回报「暂缓」**，绝不再并发、绝不再互杀；
  · **清理残留进程自保**：进程内还有活着的浏览器实例（`live_browsers() > 0`）就跳过清理，
    只在「确认没有自己人」时才清真正的残留；
  · **失败路径必须 `stop()` 驱动**（`_stop_driver`），close 也复用它；
  · **每次优雅关闭都把登录态写回 `browser_state.json`**（仅在仍是登录态时）——
    万一会话 cookie 真丢了，下次启动能靠快照补回来（`load_storage_state` 只补缺不覆盖）；
  · **登录引导先等 profile 空出来**再开窗口（不持 launch 锁，避免与「任务收尾关浏览器」互等），
    可见实例给 120s 租约等待；失败时给人话（「浏览器正被其它任务占用…」）而不是 Playwright 英文栈；
  · **忙 ≠ 未登录**：`verify_zhihu_login` 在忙时返回 `None`（未判定），接口回报 `status=busy`，
    **绝不**据此把登录态标成失效；网页版登录检查在忙时沿用判断、不误报「未登录」；
  · 自动化遇到 profile 被占 → 记 `BrowserBusy` **顺延**（不计失败、不触发熔断）
- **兼容**：`close_shared_browser()` 改为在 launch 锁外关闭（否则与 `get_browser` 的
  「锁→租约」顺序相反，两边互等）
- **测试**：新增 `tests/test_profile_lease.py` 9 例（租约申请/释放/幂等、活实例计数、
  第二个实例被拒而不是并发、失败路径 stop 驱动并释放租约、关闭时写回登录态并释放、
  有自己人时绝不 taskkill、忙时检查返回「未判定」且不标失效、自动化顺延）；
  全量 tests/run_all.py **719 例 0 失败**；浏览器/流程类 202 例 0 失败
## v4.9.4（2026-09-25）

### 修复：自动化「每日配额」改几遍都弹回旧值（用户 2026-09-25 实测）
- **现象**：在「任务与配额」里改「每日 N 篇」，过一会儿数字自己变回旧值，要反复改几次才生效
- **根因（两处叠加，已真机复现）**：
  1. 面板每 4 秒轮询一次状态，`renderAutoTaskConfig()` 会**整块重建**配置表单
     （`box.innerHTML = …`）→ 正在输入时输入框被销毁重建，刚敲的数字与焦点一起丢；
  2. 保存只挂在 `change`（失焦）上 → 被重建掉的编辑连一次保存都触发不了；更糟的是
     `collectAutoPlan()` 是「读 DOM」收集配置，重建后用**旧值回写服务器**——所以服务端
     也变回旧值，看起来就是「改几遍都弹回默认」；
  3. 附带：`parseInt(cap.value) || 0` 会把「清空重打」的中间态存成 0（该任务直接不排班）
- **修法**：① 有未保存编辑、或焦点还在配置表单里时，轮询只更新数据、**不重建表单**
  （焦点离开/保存成功后再补一次渲染）；② **输入即存**（`input` 事件 + 500ms 防抖），
  不再依赖失焦；③ 保存失败保留编辑并有界重试（≤3 次）；④ 空/非法输入一律**保留原值**
- **回归用例（tools/auto_test.py）**：自动化接口整块 mock（**绝不写用户真实的 plan.json**），
  真实键盘逐键输入「7」，跨过一次轮询与防抖窗口后断言 ①输入框仍是 7 ②服务端收到的
  `daily_cap` 是 7。**故意关掉修复后该用例会失败**（实测：输入框回退成 3、服务端也收到 3），
  确认它抓的就是这个 bug——先证明用例有效，再修
- **顺带**：auto_test 的「时间轴泳道 = 5」断言随任务类型收窄改为 2
- 验证：tools/auto_test.py **31/31 通过**；tests/run_all.py 710 例 0 失败
### 调整：自动化只留「写故事 + 发布故事」两件事（用户 2026-09-24 口径）
- **用户口径**：打卡挑战（网页端不好操作）不做；感谢赞同/喜欢、回复评论等互动功能不保留
  （看着太乱）；核心逻辑把「写故事」「发布故事」写准、写清、写稳就够
- **改动**：`automation/model.py` 删除 checkin / thank / reply_comment 三个预留类型
  （TASK_TYPES 只剩 publish_drafts + full_chain，TASK_PRIORITY 同步收窄），
  `automation/executor.py` 删掉 `_unimplemented` 与三处 handler；前端本就按接口数据渲染
  泳道/配置表，因此无需改 JS——接口里没有的类型自然不出现
- **兼容性**：老 `plan.json` 里残留的 checkin/thank/reply_comment 由 `normalize_plan` 安静丢弃
  （用户不必手工改文件）；新增回归用例锁住这条（`test_removed_types_in_old_plan_are_ignored`）
- **文档**：docs/AUTOMATION-PLAN.md 的第 0 节决策表与第 5 节任务目录已标注取消

### 修复：两处日志暴露的问题（2026-09-24 全天实跑复盘）
- **背景**：当天自动化全程 0 ERROR、7 篇草稿全部成功、0 废稿、0 失败；以下两条是打磨项
- **① 题型先验在「最终选优」处没生效**：日志实证 17:41 那轮，大模型筛选把一篇命题作文
  （「怎样以「一觉醒来我变成了一只猫」为题写一篇小说」）挑成了「最适合写故事」——
  前一天刚加的题型折扣只作用在候选卡片打分上，等于白打。修法：`core/detectors` 新增
  `order_prefer_large_audience()`，在**保留候选**里把非命题作文提到前面（全是/全不是时
  顺序不变，大模型的判断仍然算数），单轮（`_ai_pick_best`）与批量（`_ai_screen_questions`）
  两条筛选链路都接上；覆盖了大模型的选择时会在日志里留痕「题型先验：跳过命题作文《…》」
- **② 提取门槛放宽的日志措辞误导**：「首轮未获合格素材，第 N 轮放宽提取门槛」在第 2~N 批
  重选时也会打，写成「首轮」会让人误以为只发生在第一轮、数不清重选了几批 → 改为「本批」
- **顺带修一个测试脆弱性**：`test_schedule_spreads_across_whole_window` 断言「首尾跨度 ≥60% 时段」，
  但那不是排班算法的保证（实测不同随机种子下 3 篇跨度 445~730 分钟），任务类型精简改变了
  排班种子后就翻了。改断言以守住真正的契约——**时段等分 N 份、每个动作落在自己那一段**，
  并连跑 6 个种子防「碰巧通过」（改测试而不是改算法：均匀铺开本就允许份内抖动）
- **测试**：全量 tests/run_all.py 710 例 0 失败；流程/浏览器类 179 例 0 失败
### 优化：按效果复盘结论落地 P1-P5（用户 2026-09-23 口径：五项全改，跑几天看效果）

依据见 docs/REVIEW-perf-2026-09-23.md（近 60 天效果复盘：46 篇有反馈稿件，
阅读合计 13577 / 赞 135 / 藏 55）。五项都做成**可开关**，随时能回退：

- **P1 题型先验**（`core/detectors.classify_topic_type` / `topic_type_multiplier`）：
  命题作文/微小说类（"以…为开头写一篇微小说""用十个字写一个故事"）打分 ×0.4。
  依据：题型之间的阅读/天中位差 13 倍（命题作文 2.0 / 求推荐 13.4 / 观点讨论 28.5），
  而它们在推荐页里的出现频率并不低。**是打折不是排除**——选不到别的题时仍可用，
  且不依赖反馈数据，冷启动期也生效。开关 `TOPIC_TYPE_PRIOR_ENABLE` / `TOPIC_TYPE_PENALTY`
- **P2 篇幅规格改回下限**（`story_prompt`）：「每节 500-800 字」→「每节不少于 500 字（不设上限）」；
  「全篇达到 4000 字上下」→「不少于 4000 字，鼓励 5000-7000 字，写长不扣分」。
  依据：规格收紧后稿件中位从 5606 字掉到 2960 字，而本账号效果最好的两篇是 5709 / 4560 字
- **P3 「求推荐」类从硬排除改降权**（`config.story`）：`STORY_EXCLUDE_KEYWORDS` 只留纯书单
  （书荒/书单/求书/求文/推文/文推荐）与写作教学类；新增 `STORY_DOWNWEIGHT_KEYWORDS`
  （求推荐/小说推荐/推荐小说/好看的小说/文推荐…）配 `STORY_DOWNWEIGHT_FACTOR = 0.6`；
  回放时还发现「文推荐」是子串陷阱（同时命中「爽文推荐」这类正常题），一并挪到降权——
  改完后最近 101 条已发题目里**硬排除 0 条、降权 7 条**
  依据：回放 46 篇有反馈稿件，被旧黑名单拦掉的 5 篇里含本期第一（3639 阅读/33 赞/14 藏，
  标题命中「小说推荐」）——那条黑名单把自家最好的选题来源一起封了
- **P4 开篇命名硬规则降级为建议**（`story_prompt`）：删掉「【硬性·最高优先级】开头前 5 段
  不得出现任何全名」，改为建议级；保留「开头 1500 字内真名 ≤3 个」这条真正要守的线。
  依据：两篇爆款第一句就点名（「那是我跟赵恒结婚的第三年」），且实测各版本开头含全名
  比例 55%~69%（模型并未真遵守）；一条没人遵守的硬规则只会挤占模型的注意力
- **P5 题材先验只采纳发布满 7 天的篇目**（`core/feedback_loop`，`TOPIC_GENRE_PRIOR_MIN_AGE_DAYS = 7`）：
  依据：本期两篇爆款第 3 天只有 674 / 296 阅读（9 / 2 个赞），那时计入先验会得出「先婚后爱/
  追妻火葬场是劣质题材」——它们最终贡献了本期 45% 的赞同（61/135）。用前三天的数据调选题，
  错误会自我强化（越不选越拿不到翻身数据）。真机效果：当前 4 篇新稿被挡在先验之外

- **测试**：tests/test_p1_quality_gates.py 新增 TopicPriorTest / PriorObservationAgeTest /
  PromptSpecRegressionTest（题型分类与打折、降权而非排除、打分乘数、先验年龄门槛、
  篇幅与命名的提示词回归）；tests/test_feedback_loop.py 新增求推荐降权用例并修正「题材先验不干预」
  旧断言（改用中性标题）；全量 tests/run_all.py 708 例 0 失败；test_zhihu_workflow /
  test_browser_adapter / test_opening_* / test_generate_retry / test_batch_quality 194 例 0 失败

- **观察口径（跑几天后怎么判断）**：`python tools/published_review.py --days 30 --write` 看
  「按题型聚合」与「按版本聚合」两张表；重点看 ①命题作文类是否基本不再被选中；
  ②新稿件的篇幅中位是否回到 5000+；③求推荐类被选中后还有没有长尾（本期第一就是这类）。
  注意：效果要看**发布 7 天后**的数据，头三天会误导（P5 的教训）
### 复盘：近两月已发布内容的效果回归（用户 2026-09-23 口径：哪些内容好、出自哪一版、后来被改掉了什么）
- **做法**：新增 `tools/published_review.py`（发布台账 × 知乎反馈快照 × output/ 正文 × git tag 时间线），
  口径为「阅读/天」并辅以「固定 20 天窗口增量」交叉验证；结果落 `docs/REVIEW-perf-2026-09-23.md`。
  与既有 `tools/version_feedback_report.py`（看生成侧：生成量/合规/重试/废稿）互补，一个看过程一个看结果
- **结论**（46 篇有反馈数据，阅读合计 13577 / 赞 135 / 藏 55）：
  - 头部两篇都出自 **v4.7.0（08-27/08-28）**：「有好看的先婚后爱…」3639 阅读/33 赞/14 藏、
    「有没有男主后悔到绝望的追妻火葬场?」3058/28/13 —— 阅读/天 151.6 / 133.0，是其余内容的 10 倍以上；
  - **它们是慢热的**：08-30 时只有 674 / 296 阅读，之后 20 天又涨 +2965 / +2762（+24 / +26 赞）
    → 用发布头三天的数据判断内容好坏会得出相反结论（题材先验尤其要防这一点）；
  - **选题比写作值钱**：题型之间的阅读/天差 13 倍——观点/讨论 28.5、求推荐/书单 13.4、
    命题作文/微小说（「以…为开头写一篇微小说」）**2.0**；
  - 账号没有被限流：固定 20 天窗口里我们 16 篇有 94% 仍在涨（中位 +36 阅读），账号其它内容 39% 零增长
- **三处「后来被改动、值得回滚或实验」的地方（附证据）**：
  1. **篇幅规格从下限变目标**（v4.7.2，ad40565：「每节 500-800 字」「全篇 4000 字上下」）→
     篇幅中位 5606 字(v4.7.0) → 2960 字(v4.7.3)；两篇爆款是 5709/4560 字，都在规格收紧之前；
  2. **选题排除词把效果最好的那类题硬排除**（v4.7.3，cd9be5b：`STORY_EXCLUDE_KEYWORDS` 含
     「小说推荐/好看的小说/推荐小说/求推荐」）→ 回放 46 篇，**5 篇会被拦掉，含本期第一**
     （3639 阅读那篇命中「小说推荐」）；被拦组阅读/天中位 4.8 < 保留组 11.0，但唯一爆款在被拦组里；
  3. **开篇命名硬规则与爆款写法相反**（v4.7.3：【硬性·最高优先级】开头前 5 段不得出现全名）→
     两篇爆款第一句就点名（「那是我跟赵恒结婚的第三年。」「阮棠发烧那天，贺燃在陪别人挑订婚戒指。」）；
     但实测各版本开篇含全名比例 55%~69%，模型并未真遵守，效果差异也不显著 → 建议降级为建议
- **可观测性补强（本次直接落地）**：`topic_ledger.record` 与发布落账现在会一并记下
  **稿件特征**（`chars`/`chapters`/`mode`，新增 `story_meta()`）与**题目侧信号**
  （`q_score`/`q_followers`/`q_answers`/`q_likes`/`q_hot`，由 `_select_auto` 在选题那一刻留痕）——
  下次复盘才能把「内容不行」与「题目本来就没人看」分开（本期只能用题型粗分）
- **测试**：tests/test_feedback_loop.py +2 例（落账字段、两种章节写法都认）；全量 tests/run_all.py 698 例
  0 失败；test_zhihu_workflow/test_browser_adapter/test_automation_* 204 例 0 失败；auto_test --quick 3/3
---

## v4.9.3（2026-09-24）

### 修复：知乎登录引导「登完了不关窗 / 登了等于没登」（用户 2026-09-23 第二轮实测）
- **现象**：重新登录后登录页不再秒关（第一轮修好了），但用户登完后窗口一直不自动保存、
  不关闭，等满 5 分钟报「超时未检测到登录」；随后实测仍是登出态
- **现场取证**（`logs/autoquill_*.log` + profile 的 History/Cookies 库）：
  - 20:51:05 打开登录页 → 20:56:06 超时结束（窗口被关）→ 20:56:07 紧接着一次
    「已恢复登录态（79 条 cookie）」；20:56:56 手动实测：仍是登出态，且知乎把 z_c0 清掉了
  - 登录页本身**完全正常**（新探针实测：二维码节点 5 个、短信/密码表单齐全、无风控话术），
    所以不是被知乎拦了；profile 浏览历史显示这 5 分钟里页面基本停在 /signin
- **根因（三个独立缺陷叠加）**：
  1. **登录完成判定太窄**：只看「当前页 URL 不在 /signin」。登录可能在**新标签页/弹窗**里
     完成，或登录接口已换发 token 而页面还没跳转 —— 两种情况都会一直判「没登上」
  2. **陈旧登录态文件会覆盖新登录**：`load_storage_state()` 每次启动都无条件
     `add_cookies(文件里的 79 条)`。文件是 20:23 存的旧登录态，于是**用户刚登录出来的新
     z_c0 会被旧值盖掉**（时间线：20:56:06 窗口关闭 → 20:56:07 网页版登录检查启动浏览器
     又把旧 cookie 写回）——「登了等于没登」的直接机制
  3. **等满窗口前不做最后确认**：用户可能刚好在最后几秒登完（实测 z_c0 落盘时间就是
     超时后 1 秒），差一两秒白登一次
- **修法**：
  - `zhihu_login_confirmed()` 升级为三判据（都必须先有 z_c0）：① 凭证被**换新**（与开始
    时的值不同）；② 当前页**或上下文里任一页**已离开登录页；③ 会话探测——用共享 cookie
    的 `context.request` 问一次 https://www.zhihu.com/（实测：登出态 302→/signin，
    登录态 200），**不开标签页、不碰用户正在操作的页面**，每 4 轮（约 12 秒）一次
  - 判失败前再跑一次含探测的权威判定（把「最后一秒登完」救回来）
  - `load_storage_state()` 改为**只补缺、绝不覆盖**：profile 已有的 cookie 一律保留，
    文件的作用收回到「profile 为空/新建时兜底」（失败时打印补入条数，现场可查）
  - `api_setup._web_llm_logged_in_cached()`：取不到 `_browser_lock` 时**不做真实检测**
    （沿用上次结果且不写缓存）。此前登录引导持锁 5 分钟期间，前端每 2.5~3 秒一次的
    setup/status 轮询会全部阻塞在锁上、很快占满 FastAPI 线程池——整个控制台（包括
    「登录完成没有」的那个轮询）一起卡死。实测修复前 setup/status 阻塞 >10s，修复后 1.5s
  - 全链路选题：候选页解析为空时先判「是否停在登录页」，是就直接抛「登录态失效，请重新
    登录」，不再用「页面结构可能变了」耗掉两轮重试（用户侧看到的就是这句话）
- **新增探针**：`tools/archive/probes/probe_signin_page.py`（登录页到底给了什么：二维码
  节点数/输入框/按钮文案/正文开头/风控词命中；`--profile` 可换成 AutoQuill 的 profile）
- **测试**：tests/test_browser_adapter.py 增至 77 例（三判据、新标签页登录、换发 token、
  最后一秒登完、文件只补缺不覆盖）；tests/test_zhihu_workflow.py 54 例（新增「候选页跳登录页
  → 一轮定性」）；全量 tests/run_all.py 696 例 0 失败；tools/auto_test.py --quick 3/3 通过
### 修复：知乎「重新登录」弹窗闪一下就被关闭 + 自动化发布/撰写全链路趴窝（用户 2026-09-23 反馈）
- **现象**：设置 → 知乎账号，「检查登录状态」报失效，点「重新登录知乎」后 Edge 窗口一闪即关，
  怎么点都登不上；故事生成（经典/纯净全链路）与自动化的「发布草稿」随之全部跑不通
- **根因（登录）**：`login_zhihu_flow` 用 `is_logged_in()`（只看 z_c0 cookie）判「已登录」就 return。
  知乎把会话在服务端登出后 z_c0 仍留在 profile 里（实测 expires 2027-02-17），于是函数一进就判定
  成功、with 块走完立刻 close()。日志实证：20:23:38.008 拉起浏览器 → 20:23:38.807「登录态已保存」
  → 20:23:38.942「首启引导：知乎登录成功」，可见窗口只活了 0.9 秒。等待循环里那句
  `if browser.is_logged_in(): break` 同样会第一轮假成功——所以不能只补开头那一处
- **修法（登录）**：
  - 新增 `zhihu_login_confirmed()`＝「页面已离开登录页」**且**「z_c0 在」两个条件同时成立。
    只看 cookie 就是本次事故；只看页面又会把「未登录也能打开的首页」误判成成功
  - `login_zhihu_flow` 改为先打开 https://www.zhihu.com/ 看是否被 302 到 /signin，
    确实失效才打开登录页等用户操作（最长 5 分钟），期间用上面的双条件判定
  - `page_needs_login` 下沉 `browser_utils`（写通道也要用同一口径，避免 adapter ↔ write 循环
    引用）；adapter 继续 re-export，历史导入路径与测试打桩点不变
  - 登录成功后清「登录态已失效」标记（否则设置页仍挂红色警示，用户以为白登了）
  - `verify_zhihu_login` 补 `_browser_lock`（有界等待 8s）：它和登录引导/共享浏览器共用同一个
    user-data-dir，Chromium 单例锁禁止并发，撞上就是一次莫名的「检查失败」
- **根因（自动化，与登录叠加的三处断点）**：
  1. **总开关没开 + 重启不恢复**：plan.json 是 `enabled=false`（09-19 23:36 停过），而 tick 线程
     只在点「开始」时创建——控制台重启后线程没了，界面上的 enabled 来自计划文件，于是可能显示
     「运行中」却什么都不执行；台账 `data/state/automation/ledger.jsonl` 至今不存在 = 从模块上线
     起一个作业都没真正跑过
  2. **未开启时「立即执行」静默空转**：`run_now` 把作业写进当日排班并回一句「已安排立即执行」，
     但 `_tick` 在函数开头就 `if not enabled: return`，而且根本没有 tick 线程 → 作业永远挂在
     「待执行」（09-19 23:35—23:36 连点 4 次发布演练，day_2026-09-19.json 里那条至今仍是 planned）
  3. **发布链路的登录预检是死代码**：`_publish_drafts` 的 `page_needs_login(b.page)` 写在
     `b.start()` 之后、任何导航之前（page 还是 about:blank），恒为假 → 登录失效时照样去开草稿箱页、
     解析出 0 张卡，被归成「草稿箱里没有可发布的草稿 = 跳过」（不失败、不熔断、不通知），
     无人值守时静默空转，用户永远等不到「该重新登录了」这句话
- **修法（自动化）**：
  - 调度器：抽出 `_ensure_thread()` + 新增 `ensure_running()`；未开启时 `_tick` 只跑用户手动排的
    作业（自动派活仍然不做——停止就是停止）；`run_now` 在未开启时补线程，并在通知里写明
    「只做这一次，不启动自动排班」
  - `webui/server.py` 启动时按落盘计划恢复调度线程（重启 ≠ 停工；用户点过「停止」的不会复活，
    stop 会把 enabled 置回 false）。放在 run() 而不是 startup 事件：测试用 TestClient 直接拿 app，
    不该被拉起后台调度线程
  - 发布：登录识别下沉 `publish_draft`（草稿箱页真被 302 到 /signin 才判），返回
    `reason="need_login"` → 执行器转 NeedHuman（暂停全部自动化 + 通知人工，绝不记成发布失败重试）
  - 发布作业补 `_browser_lock`：独占 profile 与共享浏览器/登录引导/网页版登录检查串行
  - 顺手修两处 `timeout=_NAV_TIMEOUT * 1000`（毫秒常量被乘成 9.7 小时 ≈ 无界等待，不可逆动作没有出口）
- **测试**：tests/test_browser_adapter.py +5 例（陈旧 cookie 不秒回成功、真登录仍保存、等待期间登录
  成功、页面离开登录页但无 cookie 不算成功、双条件判定 + 源码锚点）；tests/test_automation_core.py
  +3 例（停止状态下手动立即执行真跑且不打开排班、停止后自动作业仍不执行、ensure_running 只在计划
  开启时恢复线程）；tests/test_automation_publish.py +1 改 1（302 到登录页报 need_login 而非 empty、
  发布作业持锁 + need_login→NeedHuman）；全量 tests/run_all.py 696 例 0 失败，
  tools/auto_test.py --quick 3/3 通过（test_browser_adapter 依赖真实浏览器，run_all 按既有约定跳过，
  单跑 70 例 0 失败）
### 修复：多次启动叠出多个托盘图标 + 退出入口收口（用户 2026-09-20 口径）
- **现象**：连点两次启动，右下角留下多个托盘图标
- **根因**：启动器没有单实例保护。"服务已在跑"分支（以及"上一次还在启动中"）会
  **再开一个窗口 + 再建一个 TrayController**；而关窗只是 Hide，于是每多启动一次就
  多留一个托盘图标——而且那个进程既不拥有服务，也不知道退出该由谁负责
- **修法（单实例，tools/launcher.py）**：
  - **权威锁** = Windows 命名互斥体（名字按数据目录取：源码态与安装版互不干扰；
    进程退出/被杀由系统自动释放，不留死锁文件）；`--service` 子进程不受影响
  - **通知通道** = 127.0.0.1 上的小 TCP 服务（端口写在
    DATA_ROOT/config/launcher_instance.json），只认 SHOW / PING；回复一律带
    AutoQuill 字样——本机实测 32xx 段有回显服务，不校验会把陌生回复当成"通知成功"
  - **重复启动**：绝不再建窗口/托盘 → 唤起已有窗口（show + restore + Activate）后
    本进程退出；对方还在启动中则记 pending，窗口一建出来就露面；开机自启 --tray
    撞上已有实例只探活、不抢焦点；对方是"浏览器回退"模式则照它开浏览器；
    完全通知不上时提示走托盘（打包态弹框），同样不建第二个窗口
- **退出入口（默认行为确认 + 补漏）**：关窗 = 最小化到托盘（close_to_tray，默认开，
  可在设置改成直接退出）；真退出 = 托盘菜单「退出 AutoQuill」，控制台设置页也有同一
  入口（写 quit_requested_at）；退出时 Job Object 连带停掉本启动器拉起的服务。
  **补漏**：退出请求的监听原本挂在托盘的轮询线程里——托盘建不起来时控制台的退出按钮
  就失效了，只剩任务管理器；现拆成独立的 `_start_quit_watcher`，与托盘可用性解耦
- **真机验证**（假实例只占互斥体 + 控制通道，不开窗口）三条路径全通：
  已在运行 → "已为你显示它的窗口"（对方窗口 show() 被调用、启动器 exit=0）；
  正在启动中 → "窗口马上就出来"（exit=0）；--tray 静默启动撞车 → 只探活（exit=0）。
  三种情况都没有新建窗口、托盘图标或服务进程
- **测试**：新增 tests/test_launcher_instance.py 34 例（命令语义、真 socket 往返、
  实例文件读写与残留容忍、通知重试与陌生回复拒收、重复启动不建窗口、--service 绕过
  守卫、窗口唤起三步、退出监听与托盘解耦）；全量 tests/run_all.py 688 例 0 失败；
  tools/auto_test.py --quick 3/3 通过

### 修复：正文首行变成"写作计划/自我汇报"（2026-09-20 真机产物）
- **现象**：昨晚真实产出里有一篇的正文第一行是模型在**复述我们的 prompt 要求**：
  「我严格遵循所有格式、剧情、文风要求，采用反差断语开篇打造合规引言，搭建 6 + 章节、
  先压后弹、多层反转、逐节留钩、全程女主无爱的虐文，满 4000 字，贴合知乎爆款短篇语感。」
  ——这句被当成"引言"直接发布了出去
- **根因**：clean_story_output 的「写作计划」判据只认「我将/我会」起手（2026-09-08 豆包
  实测形态），认不出"我严格遵循…"这种**复述 prompt**式的自我汇报；格式校验的
  「AI 废话前缀」词表也只覆盖"好的/收到/以下是"，于是 10/10 合规放行
- **修法**：
  - `_is_meta_plan_line` 判据升级：写作元词 >= 2 个，且（计划开头词起手｜「我」+ 计划动作
    起手且元词 >= 3 个——后者收紧，免得误删"我按照他说的把格式改了一遍"这类正常句子）
  - `validate_story_format` 第 5 项扩展：首行是写作计划 → 减 2 分且**一票否决**
    （与"引言缺失"同级：首行不是故事正文，读者第一眼看到的是模型的自述）
  - prompt「输出方式（硬性）」补一条：不许复述本 prompt 的要求当正文
- **回放**：全库 1967 篇里只有这一篇命中（改动零附带损伤）；该篇现在判 8/10 不合格
- **测试**：tests/test_story_text.py 新增 3 例（复述式计划行被清洗、正常句不误删、
  首行是计划时否决）；全量 tests/run_all.py 691 例 0 失败；auto_test --quick 3/3

### 修复：开篇"读不进去"——引言被写成了全书简介（用户 2026-09-19 口径）
- **现象**：用户反馈"打开第一页，每个字我都认识，但完全抓不住重点，也完全入不了戏；
  前五六句既没有情节推进，也没有冲突，单纯在描述环境或情绪"
- **回看实测**（我方 2026-09-19 批次 19 篇 vs 采集参考 35 篇，都只看引言前 10 句）：
  - 引言含对话比例 **16% vs 100%**；抽象评价句占比 **0.30 vs 0.00**；
    具体名词密度 **0.72 vs 2.40**（每百字）
  - 参考素材的开篇是"微型场景"：一句情境 + 一句带引号的对话 + 一个反转
    （"儿子被请家长，班主任是前男友。他扶了扶眼镜，「侄子。」我喝了一口茶，「儿子。」"）；
    我们的是"评价句简介"（"所有人都说…／没人知道…／只有我清楚…／这场…／可惜，晚了"）
- **根因**：写故事的所有守则只管引言的"形式"（3-8 句 / 60-300 字 / 第一行不能是
  章节标题 / 禁止空镜开场），没有一条管引言的"内容"必须是一件正在发生的事；
  起手式守则里的「反差断语起手」「时间·数字断语起手」还把"先给判断/结论"直接写成模板
  → 模型最省力的合规解就是写一段评价句。质检侧同样只看"第一行不是章节标题"，
  于是这类开篇一路 10/10 合规、直接发布
- **修法（生成侧）**：新增「开篇事件化守则」（story_prompt.OPENING_EVENT_RULE，随公共
  守则注入经典链路）：引言必须是一个微型场景——有人 + 一件看得见的动作（或一句带引号
  的对话）+ 当场可见的后果；至少 1 句对话、前 3 句内出现动作或对话；严禁评价句开场／
  性格自述开场／一句话讲完一生／引言结尾金句升华；附三条自检（谁？干了什么？然后呢？）
  与正反例。STORY_SYSTEM_PROMPT / STORY_RECIPE_PROMPT 的引言要求同步收紧；起手式指令
  （轮换表 + 参考起手）补上"起手式只管第一句，不许把引言写成简介"
- **修法（起手识别）**：analyze_reference_opening 新增「情境/事件陈述起手」一类——参考首句
  常是"儿子被请家长，班主任是前男友。"这种既非「我」起手、也无物件量词的情境陈述，
  早先一律落到 judgment 分支，prompt 于是要求模型"先给一句反常识的判断"，正是总结体
  开头的来源之一；顺带修掉"把/件/条"兼作介词被误判成物件起手（量词前必须有指示/数量词）
- **修法（质检侧）**：新增检测器 core/detectors.py::check_summary_opening（三种硬形态：
  总结体模板 ≥2 处 / 性格自述 / 评价句占比 ≥50%，前提都是引言无一句对话），注册进
  DETECTORS 与 PROMPT_RULE_MAP（提示词小节 ↔ 检测器成对，防止规则与体检脱节）；
  validate_story_format 新增第 8 项，减 2 分并**与"引言缺失"同为一票否决**
  （开篇读不下去属于"宁可不发"的问题），失败原因自动进重试反馈
- **验证**：采集参考 35 篇误报 0；2026-09-19 批次 11 篇"看不懂"开头全部命中；全库回放
  命中率 2%（2026-04/05/06 各 1-2%，2026-09 达 17%——确认是最近几批叠加出来的）；
  新增 tests/test_opening_event.py 22 例；全量 tests/run_all.py 654 例 0 失败；
  新增探查脚本 tools/archive/probes/opening_stats.py（一条命令对比参考/我方开篇指标）

### 新功能：自动化模块（24 小时时间轴调度 · 无人化运营，M1 骨架+首个任务）
- **定位**：把「每天打开软件挨个点按钮」变成「给时间轴派活，到点自动执行，想干预时才进去看」。
  规划全文见 `docs/AUTOMATION-PLAN.md`
- **时间轴与排班**（`automation/planner.py`）：按「任务类型 + 每日配额 + 运行时段 +
  最小间隔（≥1 小时，可随机上浮）+ 抖动」展开当天作业；**不固定时间点**（当日完成即可）；
  随机种子 = (日期, 计划指纹) → 重启后时间轴稳定，不会每次刷新都变
- **执行与续做**（`automation/scheduler.py` + `executor.py`）：tick 只做时间比较（极轻，
  浏览器只在作业真正执行时拉起）；同一时刻只跑一个作业；**手动操作优先**（浏览器被占用则
  顺延、不算失败）；**随时可停**，再次开始时按台账统计「今天已发布/已写多少」只补差额；
  失败当日补位（最多补 2 次），连续失败 3 次自动熔断该类任务并通知；登录失效/通道未配置
  → 暂停全部自动化并提示（不硬闯）
- **首批任务**：**全链路撰写**（复用经典/纯净完整链路，一次作业 = 一篇）与
  **发布草稿**（M2，见下节）已可用；打卡挑战、感谢赞同/喜欢、回复评论只登记契约，
  UI 显示「待接入」，按里程碑逐个接入
- **可视化**（`webui/static/automation.js` + style.css）：24 小时刻度 + 每类任务一条泳道 +
  状态配色（待执行/执行中/已完成/失败/已跳过/需要人工）+ 「现在」指针 + 运行时段底纹；
  今日进度卡（配额 / 下一次执行 / 运行时段）；点作业块看详情（计划·实际·产出·说明）；
  左侧控制台：开始 / 暂停 / 停止 / 立即执行 + 时段与间隔设置 + 任务配额（改动即存）
- **API**：`GET /api/automation`（状态）、`/api/automation/types`（任务目录）、
  `/api/automation/history`（台账）；`POST /api/automation/plan|start|stop|pause|resume|run-now`
- **数据**：`data/state/automation/{plan.json, day_YYYY-MM-DD.json, ledger.jsonl}`
  （本机运行数据，已加入 .gitignore）
- **测试**：新增 `tests/test_automation_core.py` 23 例（排班配额/时段/间隔、续做、错过补做、
  去碰撞、幂等、浏览器占用顺延、需要人工暂停、熔断、手动立即执行 + API 边界）；
  `tools/auto_test.py` 新增自动化前端四项检查（五大模式/泳道/刻度图例/控制与配置/进度卡）；
  全量 `tests/run_all.py` **578 例 0 失败**；`tools/auto_test.py` 全流程 **27/27 通过**
- 新增 `tools/archive/probes/shot_automation.py`：独立数据目录 + 造当天排班 → 截图时间轴
  （改样式后一眼验收，产物 data/cleanup/auto_timeline.png）

### 新功能：自动化 M2 —— 发布草稿（真机探针 + 发布链路 + 演练模式）
- **真机探针**（`tools/archive/probes/probe_draft_publish.py`，只读）：草稿箱
  `https://www.zhihu.com/creator/manage/creation/draft?type=answer` 实测 12 张草稿卡
  （`.CreationManage-CreationCard`，DOM 顺序 = 「编辑于」倒序，**最旧的在最后一张**），
  每张卡的编辑入口是 `a[href*="/question/"][href*="#write"]`；编辑页容器
  `#AnswerFormPortalContainer` / `#js-answerAddCard`、`DraftEditor-content` 可等；
  发布按钮 = `BUTTON` 文本**「发布回答」**（`Button--primary Button--blue`），旁边另有
  「发布设置」；弹窗容器 `ModalLoading-content`；抓到的接口路径
  `/api/v4/content/publish`、`/api/v4/answers/`、`/api/v4/questions/<qid>/draft`。
  结论落盘 `data/cleanup/draft_publish_probe_*.json`（本机运行数据，不入库）
- **发布链路**（`applications/zhihu_story/browser_write.py`）：`list_draft_cards()` +
  `publish_draft()`——草稿箱列表 → 打开目标草稿编辑页 → 等编辑器 → 点「发布回答」→
  有确认弹窗就点（确认发布/确定）→ 校验（URL 变成 `/answer/<aid>` **或**服务端草稿 API
  已清空）；**qid 为空 = 发最旧的一篇**（与用户口径「从旧到新」一致）
- **安全护栏**：① **空草稿箱 = 跳过，不算失败**（不触发熔断、不占当日配额，也避免
  「机器一开机就三连失败把自己停掉」）；② **登录失效 → 暂停全部自动化并通知**，绝不
  误判成发布失败反复重试；③ **发布失败不自动重试**（不可逆动作只补位一次、留给人工核对）；
  ④ **演练模式**：左侧「演练发布」按钮走完「找草稿 → 开编辑页 → 确认发布按钮」，
  **不点发布**，用于首次验证链路（`POST /api/automation/run-now {type, dry_run:true}`）；
  **发布任务没启用/配额用完也能演练**（临时造一次性演练作业，units=0 不占配额），
  报告里带「草稿箱 N 篇 / 将发最旧的一篇《…》」方便人工核对
- **接线**：`automation/executor.py::_publish_drafts`（无头浏览器按需拉起、用完即关；
  浏览器被手动任务占用则顺延）+ `TASK_TYPES["publish_drafts"]["implemented"]=True`，
  时间轴泳道由「待接入」变为可派活；同一时刻撞车时发布优先（对外可见动作落在白天）
- **测试**：新增 `tests/test_automation_publish.py` 18 例（最旧优先的选择、空箱跳过、
  按钮缺失、演练不点击、执行器结果归一、登录失效转「需要人工」、浏览器占用顺延、
  排班接入）；`tools/auto_test.py` 增加「发布草稿已接入」（不再是「待接入」）检查；
  全量 `tests/run_all.py` **605 例 0 失败**；`tools/auto_test.py` **28/28 通过**
- 顺手修：`tests/test_user_feedback.py` 的临时目录固定在工作区根下，本机同时跑两份
  全量测试（`auto_test.py` 内部也会跑）会互相踩出「6 != 2」假失败 → 目录名带 pid

### 修复：到点了却没执行、时间轴上显示「已跳过」（用户 2026-09-19 实测）
- **现象**：用户把配额改成「发布 6 / 撰写 8」、时段 05:00–23:30，22:40 启动自动化；
  时间轴上后面还有一个「作品发布」，等到过了那个点也没执行，直接显示已跳过；
  台账里一条记录都没有（`data/state/automation/` 只剩当天排班与计划）
- **根因一（真 bug）**：`apply_catch_up` 里 `anchor.get(type, t) + gap` 的写法，
  在没有「上一项」时会退化成**「该项自己的时间 + 一个完整间隔」**——一个还**没到点**的作业
  被凭空往后推 60 分钟，凑巧越过时段末端就被判「顺延后已超出当天时段」。
  用户看到的那条 22:50 发布就是这样被判死的。修正：只有真的存在被顺延的前一项时才跟着推
- **根因二（设计缺口）**：22:40 改计划触发当天时间轴**从早上 05:00 重铺**，
  14 项里 13 项在生成的那一刻就已经过期；再加 60 分钟最小间隔，
  剩下的 50 分钟只排得下 0 项 → 一片「错过时间点且当天时段已过（未补做）」。
  修正：新排班**只落在「现在之后」**（`_build_schedule(not_before=now)`）——
  同样的场景现在排出「发布 23:11 + 撰写 23:26」两条，并且提示
  「配额 6 篇排不下：时段剩 50 分钟、最小间隔 60 分钟 → 最多 1 篇」
- **根因三**：顺延过的作业如果又错过（电脑休眠/tick 被拖长），会被**反复顺延到 now+2**，
  永远轮不到执行 → 现在顺延过一次的作业下一轮直接执行
- **可解释性**：跳过也要进台账——「今日执行记录」以前只记「执行过的」，
  所以「为什么没做」在界面上查不到；现在跳过/需要人工的作业也会补记一行（含原因），
  重启后按 key 去重不会重复记
- 排班指纹版本 +1（v3）：升级后已存在的当天排班会自动按新规则重排一次，不用手工删文件
- **测试**：新增 3 例（深夜改计划不再堆过期作业、未来作业不被凭空顺延、反复顺延后必须执行）；
  调度器测试改为「落盘后再按真实时间点驱动」（排班现在与生成时刻有关）；全量 **632 例 0 失败**

### 明确：「运行时段」到底管什么（用户 2026-09-19 提问）
- **时段 = 动作可以发生的时间窗**，不代表「程序运行的时间」。点「开始」不检查当前时间：
  凌晨点开始也能开，程序全天待命，到时段内才派活（时间轴上淡紫底纹就是时段）
- **时段外不派活**（自动作业一律等时段），但**不会自动退出/自动停止**：调度线程继续跑，
  跨零点自动进入新一天的排班，不需要重新点「开始」
- **时段结束时今天没做完的会明确收尾**：标成「已跳过」并在通知里给一句
  「今天完成 X 项、未执行 Y 项（原因见时间轴）；明天 08:00 继续」——不再出现"挂着不动的待执行"
- **手动优先于时段**：手动点「立即执行下一个」（控制台或托盘菜单）在时段外也照做，
  并在通知里说明「当前不在运行时段，手动执行照做」；托盘里遇到发布作业仍会先确认（不可逆）
- 测试：新增 3 例（时段外手动可执行、时段结束收尾+只通知一次、跨零点自动续排）；全量 **629 例 0 失败**

### 改进：排班改成「时段内铺开」+ 数量上限算给你看（2026-09-19 用户口径）
- **问题**：原实现是「从时段起点开始，间隔 1 小时随机一下、再累加随机一下」的**随机游走**——
  3 篇全挤在上午、后半天一个都不动，用户要的「在整个时段里相对随机地分布」没做到
- **新做法**（`automation/planner.py::spread_times`）：把时段**等分成 N 份**，每份里随机取一点
  （`随机幅度` 控制份内随机程度：0 = 完全均匀、1 = 份内随便放），叠加时间抖动后统一**修复**
  （正向推保证两两间隔 ≥ 最小间隔，越界则回推）→ 动作铺满整段时间，间隔只当下限
  · 3 篇 / 08:00–23:30 → 约 10:30 / 16:06 / 21:01（旧实现是 08:0x / 09:2x / 10:5x）
  · 16 篇（把时段排满）→ 自动收敛成整点一小时一个，最后一个正好落在 23:30 前
- **数量上限是算出来的**（`feasible_count`）：N 个动作之间只有 N-1 个间隔，
  **(N-1) × 间隔 ≤ 时段长度 → N ≤ floor(时段 ÷ 间隔) + 1**；08:00–23:30（930 分钟）配
  60 分钟间隔 → 上限 16 个。设多了不再硬排：按上限排 + 时间轴上留一条「排不下」的说明
  （写明时段、间隔、上限、以及「想多排就拉长时段或调小间隔」）
- **UI**：任务卡直接写「时段 930 分钟 ÷ 间隔 60 分钟 + 1 → 最多 16 篇/天」；设超了当场变黄
  提示「多出的 N 篇排不下」；设置项改名「随机幅度（0=均匀铺开）」（原「间隔随机化上限（倍）」）
- **顺带**：去碰撞（15 分钟）只往后推，密集排班时可能把作业推出运行时段 → 现在越界就标记
  跳过并写明原因（排了也不会执行，不如说实话）
- **测试**：新增 6 例（铺满时段、间隔是下限而不是步长、上限数学关系、上限说明、续做在剩余时段
  内铺开、密集排班不出时段）；原「错过补做」与「熔断」用例改为按真实排班时间驱动

### 修复：关窗后找不到托盘图标（真机踩到的竞态）
- **现象**：用户双击 `start_autoquill.bat` 启动，关窗后托盘区找不到图标，程序看似没了
- **根因**（`logs/launcher.log` 实证）：pywebview 的 `start(func)` 是**先起回调线程、再创建窗口**
  （`webview/__init__.py`：`thread.start()` 在 `guilib.create_window()` 之前），所以回调里
  `window.native` 可能还是 None → 托盘建不起来 → 退化成普通窗口，关窗即退出。同一份代码
  22:06 拿到（托盘就绪）、22:15 没拿到（"拿不到窗口原生对象"），是概率性问题
- **修复**：`TrayController.wait_native()` 有界等待窗口原生对象（最多 15 秒）再挂托盘；
  探针现在会在回调第一时刻记录 native 是否就绪（实测 `immediate=False` → 等待后成功），
  把竞态钉死在回归里
- **顺带**：① 真拿不到托盘时**改为最小化到任务栏**（任务栏按钮看得见、程序继续跑），不再直接关掉；
  ② 每次启动把托盘自检结果写进 `config/launcher.json`（`tray_ok` / `tray_checked_at`），
  设置页「常驻与启动」直接显示——托盘问题不该只躺在日志里；
  ③ 设置页新增「退出 AutoQuill」按钮（`POST /api/launcher/quit` → 启动器最长 20 秒内退出），
  托盘图标被系统折叠进 ^ 时用户也有个看得见的退出入口

### 新功能：自动化 M4 —— 托盘常驻 + 开机自启（关窗不再等于停工）
- **先 spike 再动手**（`tools/archive/probes/spike_tray.py`）：M4 的风险点是「pywebview
  的 WinForms 窗口里能不能用 .NET NotifyIcon」，三件事先问清楚——图标能不能建、
  关窗能不能取消、取消后进程会不会一起死。真机结果：**11/11 通过**；随后把探针改成
  **直接跑生产代码**（launcher.TrayController + 假 API），**15/15 通过**（图标句柄有效、
  菜单项齐全、点 X 后窗口隐藏且进程仍在、菜单动作真的打到 API、能从托盘唤回、可干净退出）
- **关窗行为**：默认「最小化到托盘」——窗口 Hide()、`webview.start` 不返回，服务与
  时间轴自动化照跑；设置页「常驻与启动」可切换成「直接退出」，**改完立刻生效**
  （启动器每次关窗都重新读配置，不需要重启程序）
- **托盘右键菜单**：打开控制台 / 状态行（如「运行中 · 发布 1/3 · 撰写 2/3」）/
  暂停·恢复自动化 / 立即执行下一个 / 退出 AutoQuill；双击图标 = 打开控制台；20 秒刷一次状态
- **安全护栏**：① 托盘图标建不起来时**自动退化为真关闭**（没有图标还隐藏窗口 = 用户
  再也找不回来）；② 「立即执行下一个」若下一个作业是**发布草稿**，先弹确认框（不可逆）；
  ③ 「退出」时有作业在跑会确认一次，避免手滑中断；④ 首次藏进托盘提示一次
  （Win11 会把新图标收进折叠区，不提示用户会以为程序没了）
- **开机自启**（设置页开关，**默认关闭**）：写 `HKCU\Software\Microsoft\Windows\
  CurrentVersion\Run`（用户级，不需要管理员）；命令带 `--tray` → 开机静默驻留托盘、
  不弹窗打断；启动时自愈（设置开着但注册表项被杀软清了会补写）。安装态 =
  `"<AutoQuill.exe>" --tray`，源码态 = `"<pythonw.exe>" "<tools/launcher.py>" --tray`
  （pythonw 避免开机闪黑框）
- **配置单一来源**（`core/launcher_config.py`）：`DATA_ROOT/config/launcher.json`，
  启动器进程与控制台服务共读写；坏 JSON/怪值（"0"/"no"）一律回退默认，不让一份写坏的
  配置把启动行为带偏。API：`GET/POST /api/launcher/settings`
- **测试**：新增 `tests/test_launcher_config.py` 13 例（默认值、读写往返、坏 JSON 回退、
  字符串布尔解析、自启命令行拼接、注册表后端替身的写入/删除/异常上报、自愈、API 读写）；
  `tools/auto_test.py` 增加「设置-常驻与启动」检查；全量 `tests/run_all.py` **624 例 0 失败**
  （含本轮排班与托盘改动新增的 8 例）；`tools/auto_test.py` **29/29 通过**；托盘探针 **17/17 通过**

### 待办（自动化后续里程碑）
- **M3 互动类**：打卡挑战 / 感谢赞同喜欢 / 评论回复（按 M0 探针结论接入；评论回复默认
  「生成后待批准」）

## v4.9.2（2026-09-19）

### 改进（2026-09-19：看板拆成「统计 / 明细」双视图 + 统计页重排）
- **视图切换**：看板标题栏新增「统计 / 明细」分段控件（默认统计，选择记 localStorage）——
  统计 = 6 张 KPI + 数据摘要条 + 6 个图表卡；明细 = 筛选 chips + 表格工具条 + 表格。
  两个视图各自完整，不再把 KPI、图表 tab、表格堆在同一列里互相打架
- **统计页重排**：KPI 六卡（已发布 / 阅读合计 / 赞同合计 / 评论合计 / 赞同率 / 篇均互动）
  + 摘要条（统计口径 / 数据窗口 / 快照总量与本次纳入量）；图表改为 12 栅格卡片：
  发布节奏(8) + 互动漏斗(4)、赞同分布(6) + 题材分布(6)、Top20(7) + 阅读·赞同散点(5)；
  **去掉原来的图表 tab**（一次看全，不必来回点）；窄屏自动收敛单列、KPI 降为 3/2 列
- **修「图看不到」**（用户实测反馈）：应用窗口默认 1280×820，统计内容比看板卡高，而看板卡
  是固定高度的 flex 列且没有滚动 → 下面的图表被直接裁掉。现在 `#dashViewStats` 自带
  纵向滚动（`overflow-y:auto`），并把中屏排版收紧：KPI 一行 6 张（≤1180 才收 3 列）、
  图表高度 190/250（≤1440 降到 176/224）、卡片内边距缩小——1280×820 下内容高 836px，
  只需一次轻微滚动即可看全，不再有「超出界面框看不到」的部分
- **图表细节**：互动漏斗标签改到形状内部（原来「阅读 1013」会被卡片右边缘截断）+ 分段提亮；
  题材分布改用右侧竖排图例、扇区不再挂外标签（窄卡片下不再拥挤/被裁）；
  Top20 标签栏加宽 + 逆序（高赞在上）+ 轴指示 tooltip；赞同分布把最高峰
  高亮；漏斗左右留白与间隙调整；散点/分布统一走基础主题色
- **明细页**：只留筛选 chips + 表格（粘性表头、数字右对齐 + tabular-nums、行悬浮高亮照旧）；
  标题栏「显示 / 共 N 条」「快照日期」两颗 pill 只在明细视图显示（统计视图由摘要条承担）
- 新增 `tools/archive/probes/shot_dashboard.py`：起临时服务 + 造一批接近真实的样例数据 →
  截图统计/明细两个视图，并内置「末图可达性」自检（1280/1100/960 三种宽度实测 PASS，
  滚动容器分别为 #dashViewStats 与 window）；产物 data/cleanup/dash_*.png
- 测试：新增 tests/test_dashboard_views.py（7 例：视图开关与容器、六图六卡、旧 tab 逻辑清除、
  localStorage 记忆与 charts resize、KPI 六项、栅格 CSS 与响应式、auto_test 同步）；
  tools/auto_test.py 看板断言按新 DOM 重写，并修正草稿预览入口（点整行是打开知乎编辑页，
  预览要点行内「详情」按钮——原断言与实际 UI 不符，属历史遗留）
- 验证：tests/run_all.py **561 例 0 失败**；tools/auto_test.py 全流程 **23/23 通过**（含 Edge 真实渲染）

### 修复（2026-09-19：看板/草稿箱「刷新失败」与「删了本地不同步」）
- **问题①现象**：看板与草稿箱刷新都只报「刷新失败 / 未取到有效数据」，用户不知道
  该怎么办。**真因**：知乎服务端把会话登出了——本机 cookie 里的 z_c0 还在
  （`is_logged_in()` 只看 cookie → 仍报「已登录」），但任何页面都会被 302 到
  `/signin`，抓取自然 0 条。用真实 profile 与保存的登录态文件分别实测：可见/无头
  浏览器都停在登录页 → 是登录态失效，不是页面改版、也不是无头被识别
- **修复①（识别 + 可执行提示）**：新增 `page_needs_login()` / `ZhihuLoginRequired`
  （browser_adapter）。看板与草稿箱的抓取、以及两条删除链路，导航后一旦发现停在
  登录页就立即中止并抛专用异常；API 层捕获取而代之的模糊文案，前端显示
  「知乎登录已失效：请点右上角「设置」重新登录知乎，再回来刷新」（15 秒不自动消失），
  同时把失效标记经 `/api/setup/status` 带给首启引导（知乎步骤显示 ⚠ 并给出重新登录按钮），
  不再假装「已登录」
- **问题②现象**：在知乎上删掉已发布回答/草稿后，本地快照不更新，用户必须整页重抓。
  **修复②（删除即同步本地）**：新增共用助手 `_snapshot.prune_rows()`；
  `published.prune_aids()` 改走它，草稿箱补上 `drafts.prune_qids()`。
  看板/草稿箱的删除任务在知乎删除成功后**自动剔除本地快照对应行**，并把
  `removed` 条数回给前端（提示「已删除 N/M 条，本地看板同步移除 N 条」）；
  前端删除完成后本来就会重载列表，因此删完立刻消失，无需再刷新整页
- **诊断脚本**：新增 `tools/archive/probes/probe_creator_dom.py`（创作中心 DOM 结构
  与候选类名统计）与 `probe_state_login.py`（用保存的登录态直连验证是否被跳登录页），
  下次再遇「抓取 0 条」可一条命令定性是登录态还是页面改版
- **问题③现象（用户提问）**：装好之后在界面里找不到登录知乎的入口——登录按钮只
  存在于首启引导的第 3 步，而「有登录态文件」就被判为已完成，连引导里的按钮都被
  隐藏；一旦会话被服务端登出，用户没有任何地方可以重新登录。
  **修复③（常驻登录入口 + 真实检查）**：设置弹窗新增「知乎账号」区块——显示当前状态
  （未登录 / 已保存登录态 / ⚠ 登录态已失效）、「检查登录状态」与「重新登录知乎」两个
  按钮。检查走新增端点 `POST /api/setup/zhihu-check`：真实打开知乎首页看是否被重定向
  到登录页（不再只看 cookie），并把结果同步到失效标记；重新登录复用既有可见 Edge 引导，
  完成后自动实测确认。新增 `browser_adapter.verify_zhihu_login()` 供两处共用。
  首启引导的知乎步骤在「失效」状态下也会重新显示登录按钮（此前会被判「已完成」而隐藏）
- **测试**：新增 tests/test_local_sync_and_login.py（12 例：快照剔除的命中/空值/坏文件/
  取最新文件、两个业务包装、登录页识别与异常安全、抓取与删除链路的守卫、删除端点同步本地）
  与 tests/test_zhihu_login_entry.py（8 例：真实检查的登录/登出/异常三态、检查端点的
  失效标记置位与清除、任务占用时不开浏览器、设置弹窗入口接线）

### 测试
- 全量 tests/run_all.py：**561 例，0 失败 0 错误**（浏览器依赖用例自动跳过）
- tools/auto_test.py：全流程 **23/23 通过**（含 Edge 真实渲染：四大模式/设置弹窗/看板
  统计与明细视图/分页/筛选 chips/草稿箱预览与删除流/无 console 错误/服务端日志无 ERROR）
- 用户真实环境验证（dev 版日志 2026-09-19 15:27–15:40）：重新登录知乎后看板抓取 405 条、
  草稿箱 15 个；删除 2 个草稿与 7 条已发布内容后，本地快照分别自动剔除 2 / 7 条

## v4.9.1（2026-09-19）

### 修复（2026-09-19：经典模式篇篇「我」字开头，开篇同质化）
- **现象**：经典模式最近 22 篇里 20 篇以「我」开头（最近 20 篇 100%、今天 16/16），
  且都是同构的「我 + 强动作/物件/数字」（我撬开丈夫的抽屉 / 我把离婚协议放在茶几上 /
  我数了数…）
- **根因（不是模型能力，是守则叠加把开头挤成唯一解）**：① 写作守则第 6 条「确立唯一
  叙述声口：第一人称就要有『我的声口』」+ 作者签名（闲得无聊的仙女）里的「第一人称
  内心OS」；② 引言一票否决（正文第一行必须是正文）；③ 禁止空镜开场 +「第一行直接进入
  动作或对话」→ 最省力的合规解只剩「我+动作」。实测排除项：参考素材（高赞回答）本身
  只有 23% 以「我」开头，不是它带偏的；纯净模式（不注入这些守则）只有 33%，同批数据
  里对比明显
- **修复一（守则）**：`story_prompt.OPENING_VARIETY_RULE` 新增「开篇起手式多样化」硬条款，
  写明作者签名的「第一人称」是声口偏好而非「每篇我起手」，并给出 5 种起手式菜单（对话 /
  他人 / 物件 / 时间·数字断语 / 反差断语），要求引言第一句不默认落回「我+动作」；每种
  起手式都要求在首段出现人/对话，避免被判「空镜开场」扣分；不放宽任何格式门槛
- **修复二（起手方式以参考文章为准，不搞固定循环）**：`analyze_reference_opening()` 本地
  识别「本题最受认可那篇参考文章」的起手方式（对话/他人/物件/时间·数字/判断断语/
  第一人称/场景；纯启发式、零 LLM 调用），`build_story_prompt` 据此注入「本篇开篇起手
  方式：学它的手法、换掉内容与措辞」；参考本身就是「我」起手时额外要求换句式与切入口
  （别把同构学回来）。**只有没有参考文章时才用 5 种起手式轮换兜底**
  （`next_opening_style()`，多线程安全）——轮换是兜底而非固定指派。选择写进日志 mode_str
  （如 `采样模式… · 起手式:参考起手:物件起手`）
- **修复三（模仿的「度」）**：新增 `core/originality.opening_copy_signals()`——故事引言 vs
  参考回答开头的最长连续重合达到阈值（`OPENING_COPY_MIN_RUN`，默认 12 字）即判抄；
  `generate_story_with_retry` 命中后带反馈重写（只允许学起手手法，句子/人物/道具/情节
  必须全部换新），三次仍命中则整轮弃稿（宁可不发也不冒险）
- **开关**：`config/story.py` 的 `OPENING_MIRROR_REFERENCE`（参考优先，默认 True）、
  `OPENING_VARIETY`（无参考时轮换兜底，默认 True）、`OPENING_COPY_MIN_RUN`（抄袭红线，默认 12）
- **实测参考素材的起手分布**（collected_stories 35 篇，本地识别）：判断/反差断语 51%、
  第一人称 23%、物件 23%、时间·数字 3% —— 按题模仿参考天然就有多样性，不需要人为循环
- 新增/更新测试：tests/test_opening_variety.py（18 例：轮换覆盖与回环、多线程不重不漏、
  参考起手识别、注入策略（参考优先 / 轮换兜底 / 显式覆盖 / 全关）、抄袭红线阈值与片段）；
  tests/test_generate_retry.py 新增 2 例（命中红线重写 / 三次都命中弃稿）

### 首启引导与文档（同日修订）
- 首启引导文案不再写死 DeepSeek：Web 卡片说明与登录按钮改为「网页版大模型
  （DeepSeek / 豆包）」（按钮文字本由前端按当前驱动动态覆盖，这里修默认值）
- README：标题与安装步骤版本号同步；版本历史补 v4.9.1 / v4.9.0 / v4.8.1；FAQ 模式名更新；
  Web 通道成本行补豆包
- docs/DEVELOPER.md：架构图补 doubao.py 与 base 的 markdown 逐块重建；探测脚本路径修正
  （三个脚本已归档到 tools/archive/probes/）；8.3「新增 Web LLM 驱动」补齐两条硬约束
- docs/QA-PLAYBOOK.md：发版流程按 2026-09-19 实跑校准（先提交 → build --skip-browser →
  提交 iss 版本号 → tag/push → gh release create → 回下载比对 sha256 → 盯 CI）
- docs/PROJECT_MEMORY.md / AGENT-OPERATING-NOTES.md：发布记录、网页端提取坑、网络实测说明同步

### 测试
- 全量 tests/run_all.py：534 例，0 失败 0 错误（浏览器依赖用例自动跳过）
- tools/auto_test.py --quick：后端单测 + Python 文件语法 + app.js 语法全通过
- 用户真实运行验证：经典模式开篇起手方式已按参考文章走（本篇 log 可见「起手式:参考起手:…」）


## v4.9.0（2026-09-19）

### 适配 2026-09 DeepSeek 官网改版（网页端重新具备主力资格）
- **取消模式与开关切换**：官网取消「快速 / 专家 / 识图」三大模式，只留
  「深度思考 / 智能搜索」两个开关。`setup()` 改为空操作——登录后用账号默认状态，
  不再点任何模式 tab 或开关（旧 `radiogroup` 已不存在，留着只会打出误导性日志）
- **多轮读取锚定最新回复（修线上误判）**：改版后消息列表是虚拟列表（每条消息
  一个 `div.ds-message`，旧回复仍挂在 DOM 里），旧实现用 `querySelector` 取「第一个
  正文容器」→ 多轮会话读到上一轮回复（2026-09-09 真实日志：生成 prompt 发出
  11s 后读回上一步筛选的 191 字，误判「故事过短」重试）。现在发送前给最后一条
  消息打锚点，之后只读锚点之后的新消息；一条都没读到就 loud-fail，绝不拿旧回复顶包
- **会话删除打通（改版后真实链路）**：`POST /api/v0/chat_session/delete`（body
  `{"chat_session_ids": ["<uuid>"]}`，Bearer 取页面 `localStorage.userToken`；旧 `/api/v0/chat/*`
  端点已随改版下线、且不带 Bearer 会 401）+ DOM 兜底「侧栏项悬停 → ⋯ → 菜单
  删除 → 弹窗『删除该对话』」。成功还要过业务码（code/biz_code = 0）
- **前端/接口清理**：删除 `/api/web-preset` 端点、`WEB_PRESET` 配置项、设置面板
  「网页预设」行与 `set_web_mode_preset`；启动横幅不再显示模式名
- 真机 E2E（2026-09-12，无头）：两轮生成各自读回新回复（锚点生效）+ 会话删除成功

### 网页版会话管理（防风控）
- **单条完整链路只开一个聊天会话**：串行 Web 生成（经典/纯净/环节测试·生成）全程
  复用同一个网页会话——重试带反馈追问、评分/筛选/原创审核等连续请求走同会话续聊，
  不再反复新开会话；仅当原会话损坏（找不到输入框/发送失败/页面改版/生成超时）才
  自动新开会话
- **故事生成完成后自动删除该会话**：任务结束在网页端把本次会话删掉（DeepSeek 走
  站点内部删除 API + DOM 兜底），并行批量在 teardown 时逐个删除；只删本程序自己
  创建/使用过的会话，绝不误删用户已有会话；删除失败仅记日志不阻断任务

### 历史会话清理工具（30 天前写故事残留，一次性运维）
- **新增 `tools/ds_history_cleanup.py`**：自动删除上线前堆积的历史会话。三个子命令：
  `scan`（只读统计报告，不删任何东西）/ `delete`（默认 dry-run，`--yes` 才真删）/
  `smoke`（自建空会话→删除，自检删除链路，不碰历史数据）
- **两道判定闸**：① 最后活动（`updated_at`）早于 `--days` 天（默认 30）；
  ② 拉取会话消息匹配 AutoQuill 提示词指纹（story_prompt / zhihu_story.prompts 的签名
  短语，跨版本收录，权重 ≥2 即确认）。标题关键词只用于决定「值不值得拉内容」，
  本身不作为删除依据；默认跳过置顶会话
- **删除前逐条备份正文**（`data/cleanup/backup_<ts>/`，备份失败的条目直接不删），
  分批提交 + 连续失败熔断 + 删后重新枚举列表复核，全过程日志落
  `data/cleanup/delete_<ts>.json`
- 真机校准（2026-09-15，只读）：列表 `GET /api/v0/chat_session/fetch_page`
  （游标 `lte_cursor.updated_at`，每页 100）、内容
  `GET /api/v0/chat/history_messages?chat_session_id=…`。**坑**：不带站点
  `x-client-*` 客户端头时游标被忽略、每次只回第一页（实测 1243 条只读到 100 条）——
  客户端头改为进站时从页面自身请求捕获（版本升级自动跟随），缺省有兜底值
- **消息格式坑（首次真机扫描踩到）**：同站点新旧会话的消息结构不同——新会话正文在
  `message.content`，旧会话没有 content、正文在 `message.fragments[{type:REQUEST}].content`。
  只读 content 会把 2026-08 之前的所有会话读成「空内容」→ 指纹 0 命中 → 344 条真故事
  会话被判「无关」（漏删）。修复：`normalize_messages` 兼容两种结构
- 指纹表跨版本收录（V1.0.0 `请你扮演一位顶尖的故事创作大师` / V2.3.0
  `顶尖的知乎故事创作大师`+`开头铁律` / V3+ `知乎故事区`+`核心铁律`+生成守则与
  选题/评分/原创审核/配方/文风全链路）
- **真机全量扫描结果（2026-09-17，账号 1243 条会话）**：30 天前旧会话 1053 条 →
  165 条确认 AutoQuill 写故事链路（可删）、74 条模板式长提示词（疑似早期未入库版本生成，
  与 output/ 里同分钟的同款提示词产物对应 → 归入「写故事但非 AutoQuill」档，默认不删）、
  76 条用户手写写故事会话（盐选投稿咨询/拆书/300 字小故事，默认不删）、2 条弱指纹疑似、
  736 条无关。可读报告 `data/cleanup/report_20260917.md`
- **实际清理（2026-09-17 用户确认后执行）**：删除 314 条（165 确认 + 149 写故事会话；
  315 个目标里 1 条置顶的「语音转换」实为研究语音笔记，按 `跳过置顶` 保护性保留），
  失败 0 / 备份失败跳过 0；正文备份 `data/cleanup/backup_20260917_085832/`（315 文件 32MB），
  日志 `data/cleanup/delete_20260917_090054.json`。删后全量复核（739 条旧会话逐条拉内容）：
  确认命中 0、模板式 0，仅剩 1 条置顶手写会话 + 2 条「洗稿是什么意思」弱指纹
- 回归测试：`tests/test_ds_history_cleanup.py`（31 例：指纹/三态判定/响应解析/分页/
  消息格式兼容/delete 备份与熔断/删除档位）

### 适配更多网页端大模型（Web 驱动框架）
- 新增「网页版大模型」运行时切换（设置 → 生成通道 → 网页版大模型），随 webui_model.json
  持久化；首启引导/登录引导/登录态检测按当前驱动分发
- **豆包（Doubao）驱动已按真实登录页面 E2E 校准**（2026-09-07 实测 + 2026-09-08
  长文修复）：输入框 div[contenteditable=true]、Enter 发送、会话 ID 在 URL /chat/{id}、
  回复读取取 [class*=md-box-root] 里「最后一条用户消息之后的第一条助手消息」正文
  （innerText，保留段落）；模型固定「豆包快速」（用户约定）
- **会话删除（2026-09-12 两条链路都打通）**：
  · DeepSeek：POST /api/v0/chat_session/delete（Bearer 取页面 localStorage
    userToken）+ 侧栏「⋯ → 删除 → 删除该对话」DOM 兜底
  · 豆包：内部接口仍是 401，改走侧栏会话项「悬停 → ⋯ → 菜单『删除』→
    弹窗『确定删除对话?』」（操作按钮 hover 才显示，必须 Playwright 真
    hover；JS mouseover 无效）——此前「无头环境未命中菜单」的结论已修正
- **豆包「卡片式交付」兜底**：豆包对部分长写作请求会走独立写作/文档交付界面
  （对话里只留一句引言 + flow-product-card 卡片：标题 + 创建时间），正文不在
  对话 DOM 里。驱动读到短文本且「本次提问之后」出现该卡片容器时，在同一会话
  补问「直接输出全文正文，不要卡片/文档/任务交付界面」，最多 2 次；卡片渲染
  晚于对话文本稳定，补问前最多等 45s。实测有效：短故事 607 字、长暗恋文
  8022 字均完整取回
- 每个站点驱动独立封装（登录判定、登录引导、会话删除各站实现），新增站点只需在
  web_drivers 注册表与 config.WEB_DRIVERS 各加一条

### 修复（豆包切换实测暴露的问题）
- 登录态缓存按驱动名区分：DeepSeek 已登录 ≠ 豆包已登录（此前切豆包直接放行不弹登录）
- set_runtime_web_driver 持久化 web_driver 字段到 webui_model.json（此前重启丢失）
- 豆包不支持 fast/expert 预设：后端拒绝 + 前端隐藏预设行（按约定固定豆包快速）
  （2026-09 官网改版后 DeepSeek 也取消三大模式 → 预设机制整体退役，见下节）
- 豆包登录判定只认 passport 登录 cookie（sessionid 等），忽略匿名跟踪 cookie
  （此前未登录也会误判已登录、登录引导秒过不弹窗）

### 修复（2026-09-08：豆包模式读不到故事正文）
- **根因**：豆包对长写作请求走「写作/文档交付」——对话里只剩一句引言（86-91 字），
  正文在独立交付界面（不在对话 DOM 里）。驱动把引言当正文返回，故事被判「字数
  过短」连废 3 次（真实日志 2026-09-08 19:59：3 次重试都只读到 91 字，存盘 267
  字节废稿）
- **主修：prompt 明确要求内联输出**（story_prompt.INLINE_OUTPUT_RULE）——所有模式
  prompt 末尾追加「直接在对话里输出完整正文，不要使用卡片/文档/工作任务/附件等
  交付界面，不要任何前后缀说明，一次写完」。真实 E2E（8278 字 prompt）：修复前
  对话正文 91 字 + 交付卡片；修复后 6305 字全文内联、无卡片，格式校验 score=6 通过
- **驱动修正（取错正文）**：回复正文改为「最后一条用户消息之后的第一条助手消息」
  + innerText。原实现取「最后一个 md-box-root」：豆包回复后追加的追问建议条
  （如「需要我帮你微调每章字数吗？」）同样是 md-box，会被当成正文；发送后助手
  未开始输出时还会把用户自己刚发的 prompt 读成「已生成 10058 字」。textContent
  会把整篇故事压成一行（段落/章节行全丢，实测 6305 字挤成一行），innerText 保留换行
- **发送确认**：发送后以「用户消息条数增加」确认消息真的被接收。真实日志里上一轮
  写作任务仍在跑时豆包会忽略新输入，重试的 prompt 根本没发出去，随后读回的是上一条
  旧回复（3 次重试读到同一段 91 字）——现在未接收会重试一次发送按钮，仍失败标记
  会话损坏并抛错，不再把旧回复当成本次结果
- **站点 chrome 剥离**：豆包在正文首尾附带「我将贴合…风格/遵守…要求」写作计划句和
  「需要我帮你…吗？」追问建议条。clean_story_output 新增「写作计划」开场识别
  （计划动词 + ≥2 个写作元词，避免误删「我将永远记得那天」这类正常首句）；
  驱动剥离正文末尾的追问建议条

### 修复（2026-09-09：豆包全链路复核暴露的问题）
- **章节标题丢失导致格式判废（最关键）**：豆包把 markdown 渲染成 DOM
  （`## **N**` → `<h2>N</h2>`），只读 innerText 会丢掉 `## **` 语法 → 格式校验
  「章节 0 个」扣 4 分。真实全链路因此 3/10 判废（章节 0 个 -4 / 字数 3979<4000 -2 /
  量化 -1）。改为「逐块重建」：遍历消息的块级子元素，h1-h6 还原成 `## **N**`、
  其余块按段落拼接。同一篇真实输出重建后实测 **10/10 通过**（无需重试）
- **文本稳定 ≠ 生成结束**：豆包生成期间发送按钮 `#flow-end-msg-send` 是 disabled，
  正文却可能长时间不变（写作任务还在跑）。原判定按「文本稳定 2 轮」提前返回，
  紧接着的重试消息被豆包吞掉 → 发送确认失败 → 会话被判损坏、整轮报废
  （真实日志 21:43:21 判定完成 → 21:43:23 重试发送 → 21:44:13 失败退出，而豆包
  其实已把重试版故事写完，只是没被读取）。现在 `wait_complete` 判定完成前要求
  「UI 空闲（发送按钮可用）」，`send()` 发送前先等 UI 空闲（最长 240s）
- **发送确认改双判据**：用户消息条数增加 **或** 输入框从有内容变空（长对话里消息
  可能被虚拟化/延迟渲染，只数消息会被骗过）
- **发送按钮兜底选择器修正**：`[class*='send']` 会命中用户消息气泡、隐藏包装层等
  4 个元素 → Playwright strict mode violation（真实日志）。改用精确 id
  `#flow-end-msg-send` + `.first`

### 精简与进度条（2026-09-09 二次整理）
- **豆包模式终于有进度条**：心跳文案由「豆包生成中…」改为「故事生成中… 已生成
  N 字」——旧文案不匹配 `webui/log_capture._PROGRESS_RE`，前端进度条压根不出现
  （这就是豆包模式看不到进度条的原因）。现在与 DeepSeek 完全同源，前端显示
  「故事生成中… 已生成 N 字（估算目标 8000）」百分比条
- **阶段提示**：新增「任务进度：…」阶段行（前端切换为不定进度动画 + 计时）——
  等待豆包响应 / 豆包正在用写作任务撰写正文 / 正文在交付卡片里，正在要求豆包
  直接输出全文 / 等豆包完成上一轮生成后继续。卡片写作任务要跑 2-3 分钟，
  不再让进度条停在 1% 干等
- **精简防御性冗余**（抓故事的核心路径不变，仍稳定 10/10）：
  - 删除从未使用的 selector 候选（_SEND_SELECTORS / _STOP_SELECTORS /
    _RESULT_SELECTORS / _MODEL_SELECTORS）
  - 删除「对话头更多菜单 → 删除对话」DOM 路径（两轮真实探测均无可命中项）；
    删除接口候选 4 → 2，逐条日志降 DEBUG
  - 「文本稳定但仍在生成中」由每轮一条改为只提示一次（同一段链路实测重复 18 行
    → 1 行）；模型检查日志降 DEBUG
  - `--probe` 改为只探测真正在用的 selector + 一次消息状态探测（正文/卡片/生成中）
  - 驱动 941 → 850 行；同一段生成链路的驱动日志 26 行 → 9 行
- 复核：真实 E2E 6261 字、无卡片、格式 **10/10 ✓合规**

### 修复（2026-09-19：网页端丢章节标题，合规稿被误判废稿）
- **根因**：DeepSeek 与豆包一样把 markdown 渲染成 DOM（`## **N**` → `<h2>N</h2>`），
  而 DeepSeek 驱动的 `_read_probe` 直接取容器 innerText → 章节语法整体丢失，
  12 篇稿子无一含 `## **`。格式校验「章节 0 个」必扣 4 分（通道满分只剩 6/10），
  字数略欠（<4000）的完整稿直接判废：真实事故 2026-09-19 上午 3+5+5 共 13 轮，
  8 篇进草稿箱、5 篇废稿里 4 篇是这么丢的（其中一篇 3976 字，差 24 字）
- **主修：把豆包的「逐块重建 markdown」移植到 DeepSeek**——实现抽到
  `web_drivers/base.py` 的 `MARKDOWN_REBUILD_JS`，两个驱动共用同一份
  （h1-h6 → `## **N**`，其余块按段落拼接），避免同类问题再次在两个通道分叉
- **文本侧兜底**：`core/story_text.restore_bare_chapter_headings` 在
  `fix_story_format` 里把「独占一行、从 1 起逐行 +1、至少 3 行」的裸章节号补回
  `## **N**`（判据从严：倒计时 3/2/1、正文里的数字行一律不动）
- **校验侧兼容**：`validate_story_format` 的章节统计改走 `count_chapter_headings`，
  同时认「规范 `## **N**`」「`第N章`」「裸章节号」三种形态，引言判定同步
  （开头就是裸章节号 → 缺引言，一票否决）——API 通道等不做文本修复的调用点同样不再误杀
- **豆包残稿判据**：`wait_complete` 新增「正文末尾停在章节标题 = 没写完」，不再判完成。
  真实事故里那一轮 3 次尝试都只读到「引言 + 第 1 章正文 + 5 个空壳标题」的 597 字
  半截稿，而前三条判据（长度稳定 / 重读一致 / UI 空闲）全部成立；现在等到超时按
  「未完成」交上层重试，不再把半截稿当成品交出去
- **真实数据回归**：2026-09-19 的 5 篇废稿重跑校验，4 篇 DeepSeek 稿由 4/10 变
  8-10/10（合规）、豆包残稿仍 5/10（正确判废）
- 新增合成 DOM 真机探针 `tools/archive/probes/probe_markdown_rebuild.py`
  （不登录不联网，用真实浏览器引擎跑同一段 walker，验证 h2 → `## **N**`）

### 测试
- 新增 tests/test_web_session_lifecycle.py（41 例：会话复用/损坏新开/归属删除/
  reset/驱动框架/API 端点/豆包单元——含正文提取/markdown 重建/卡片兜底/发送确认/
  生成中判定/进度心跳与前端解析同源/阶段提示/写作计划句清洗回归）
- 2026-09-19 补测：story_text 章节三形态容错（裸章节号/第N章/正文数字行不误判/
  裸章节号开头判缺引言）、驱动 walker 同源（deepseek 与 doubao 共用 base 常量 +
  `_read_probe` 注入校验）、豆包残稿判据（真实半截稿 + `wait_complete` 拒绝判完成）
## v4.8.1（2026-09-02）

### 经典模式完整链路（原「单轮」改名）+ 说明文档补全
- 「单轮（完整链路）」正式改名「经典模式 · 完整链路」，并同样支持「发布几篇（轮数）」
  （默认 1，设为 N 即循环完整链路 N 轮，每轮独立选题/生成/审核/发布，轮间小憩 2s，
  看门狗按批量口径放宽总时长）
- 后端轮数语义统一：新增 _RunSpec.rounds（默认 1）专用于经典/纯净完整链路，
  批量模式 publish_count 不受影响
- 说明文档新增「经典模式 vs 纯净模式」五环节对比（选题/提取/生成/审核/发布），
  讲清两条完整链路的约束深度差异与选型建议

### 测试
- 全量 tests/run_all.py：430 例，0 失败 0 错误
## v4.8.0（2026-09-02）

### 新增「纯净模式」（工作台 · 完整链路）

工作台新增纯净模式运行项（运行控制 → 「纯净模式 · 完整链路」）：刻意去掉
选题规则筛选、大模型题材筛选、首答长度门槛、生成格式/字数/章节/去AI味守则
等层层限制，只保留：

- **选题**：有飙升选飙升，无飙升按问题关注量选（不做故事关键词过滤）
- **提取**：首答 ≥「最短回答」（MIN_ANSWER_LENGTH，默认 500 字）+ 点赞 ≥
  「最低点赞」（MATERIAL_MIN_LIKES，门槛逐轮放宽、重试耗尽回退池内最高赞），
  其余长度/体裁/领域不限
- **生成**：给定题目 + 学习参考高赞回答风格，只禁抄袭与洗稿（build_clean_prompt/
  generate_story_clean，无格式硬约束）
- **审核**：core/originality.py 对比新回答与参考高赞回答——本地相似度信号
  （最长公共子串/字符 bigram Dice/句子重复率）+ LLM 综合判定（原创/洗稿/抄袭），
  不通过自动带原因重写（CLEAN_MAX_GEN_ATTEMPTS 次）
- **发布**：与单轮一致，写入知乎草稿箱

配置（config/story.py）：素材点赞门槛即 Web 控制台「设置→选题参数→最低点赞」
（MATERIAL_MIN_LIKES，纯净模式不再另设独立门槛，避免与 UI 设置错位）；
另可调 CLEAN_MAX_GEN_ATTEMPTS / CLEAN_AUDIT_ENABLE（关闭审核则生成后直接发布）。新增 tests/test_originality.py
（19 例：本地信号、审核判定、纯净 prompt、纯净选题/提取、run_clean 契约、
已答过台账、反馈升级）。

首轮实测迭代（2026-09-02 真机一轮：升频选题→已答过→换题→两次洗稿重审→
第三版通过并发布）：
- 「此问题已发布过回答」拒绝时写入 published_topics.jsonl（source=manual），
  跨轮/跨天选题直接跳过，不再每次白耗一轮打开+提取
- 洗稿重试反馈升级为「结构性大改」清单（换背景/人物/事件顺序/台词句式/视角），
  连续两版洗稿再叠加「换完全不同背景」的强指令，收敛速度显著加快
- 审核日志去重：判定依据只由生成循环输出一次
- 生成阶段新增「学习参考回答段落长度」：统计参考回答的段落特征
  （平均/中位/主区间，跳过章节标题与分隔线），注入纯净模式 prompt，
  新回答的段落长短向参考习惯看齐（实测段落偏长的问题）
- 浏览器启动容错（连续运行后偶发「Target page, context or browser has
  been closed」/误报未登录）：启动前与每次重试前自动清理仍占用
  data/browser_profile profile 锁的残留 msedge.exe（只按命令行匹配本
  profile 路径，不碰日常 Edge）；预检失败提示区分「浏览器启动失败」
  与「未登录」，不再只甩一句去登录
- 消除「黑框一闪」：所有后台 PowerShell/taskkill 调用（截图取屏、窗口
  聚焦、残留进程清理）统一走 run_process_silent（CREATE_NO_WINDOW +
  SW_HIDE），运行链路不再弹黑色终端框
- 纯净模式审核新增「段落长度分布对比」（纯数学）：生成后统计生成文的
  段落分布（短<50/中50-150/长>150 占比 + 平均段长），与参考回答对比，
  差异过大（CLEAN_PARAGRAPH_BUCKET_DIFF_MAX=0.55 / AVG_MIN_RATIO=0.30）
  判「段落长度不符」并带原因重写——实测生成故事平均段长 20~80 字波动，
  与参考短段风格对不齐时会被拦截重写
- 纯净模式新增「最短回答」底线：提取的首答需 ≥ 设置里「最短回答」
  （MIN_ANSWER_LENGTH，默认 500 字），一句话/太离谱的题目被过滤掉；
  兜底素材也只从「长度达标」候选中取
- 纯净/经典完整链路支持多轮：运行控制可设「发布几篇（轮数）」，默认 1，
  设置 >1 时把完整链路循环执行多轮（每轮独立选题/生成/审核/发布，轮间
  小憩 2s，看门狗按批量口径放宽总时长）；「单轮（完整链路）」改名
  「经典模式 · 完整链路」，同样可配轮数
- 提取防空转（8/31 实测复现：池内唯一飙升题已答过、其余首答点赞 3~37，
  固定 200 赞门槛 9 连拒整轮报错）：点赞门槛改为逐轮放宽
  （200→120→60，下限 CLEAN_MIN_LIKES_FLOOR=20），重试耗尽仍无合格素材时
  回退取整轮所见最高赞首答（警告后继续，不再报错中断）；选题无飙升/候选
  不足时自动滚动扩池（CLEAN_SELECT_SCREENS=3）

## v4.7.3（2026-09-01）

### 批量质量优先
批量运行改回「单轮链路循环 + 末尾筛选」的原设计（用户实测反馈：旧批量
为效率做的并行化拉低了故事质量；口径改为质量第一、效率第二）。

- BATCH_QUALITY_FIRST=True（默认）：
  - 素材收集 = 逐轮走单轮链路的 extract_content（热度选题 → 并行 5 候选
    取点赞最优 → LLM 问题池筛选），不再整页滚动取前 N 凑数；连续空轮上限
    BATCH_COLLECT_MAX_EMPTY_ROUNDS 防死循环（旧 collect_materials_batch 保留可切回）
  - 生成 = 每篇走 generate_story_with_retry（与单轮一字不差：带失败原因
    反馈的重试循环，最多 STORY_GENERATE_MAX_ATTEMPTS 次，最高分版兜底；
    Web 模式含前端改版自动降级 API）。API 模式保留多线程并行外壳（不伤质量）；
    Web 模式质量优先改为串行（反馈重试需同会话往返，效率让位于质量）
  - 阶段2.5 不再盲重试（生成已重试过），仍不合格者标记废稿不发布
  - 评分择优排序乘账号题材先验 TOPIC_PRIOR_IN_SCORE（发布 top N 向口碑题材倾斜）
- 新增 12 例 tests/test_batch_quality.py（分支锚点守护、单轮式精选去重/异常/空轮、
  单篇质量生成、API 并行/Web 串行、题材先验排序）

### 故事生成逻辑强化（故事质量）
- 引言缺失一票否决：validate_story_format 的「引言存在性」从软扣分改为硬校验——
  正文第一行直接是章节标题 `## **1**` 时，即使其余项满分也判不合格并带原因重试
  （此前只扣 2 分、满分 8/10 照样放行，缺引言废稿因此漏网）；并把「# 第一章/第一章」
  等非标准章节标题也识别为缺引言
- 前 5 段禁虚构人名：行文守则新增硬性条款，开头前 5 段（约引言及 300-500 字）不得
  出现虚构人物全名，用代词/身份/关系/称呼顶着，真名推迟到第 6 段之后
- 学习参考回答的开头引入：生成 prompt 明确要求拆解参考回答「第一句如何抛钩子、
  用什么视角/语气引入人物与事件」，学其开头引入的手法（情节仍严禁搬运）
- 问题题目优先：新增 QUESTION_FIRST_RULE 注入所有生成模式，题目原始要求（题材/人称/
  篇幅/结局/语气）为最高优先级，与本 prompt 写作要求冲突时以题目为准

### 选题质量修复（痛点：通过了硬性筛选却非故事）
- 关键词白名单+反例黑名单：STORY_INCLUDE_KEYWORDS 移除「文推荐/书荒/求文/推文/
  好看的小说/推荐小说/小说推荐/码字/新人写」等推荐/写作教学类词，新增
  STORY_EXCLUDE_KEYWORDS（求推荐/书单/写作教学/变现），_apply_story_filter 改为
  「命中白名单且未命中黑名单」才保留
- _ai_pick_best 不再「退而求其次」：单个候选也过 LLM 筛选；LLM 判定候选全部不适合
  写故事时返回哨兵 _AI_SCREEN_REJECT_ALL 触发整批重新选题，而非回退到点赞最高的非故事题
- _ai_screen_questions 区分「全部被否」与「LLM 失败」：前者中止本批（返回空），后者
  才回退原候选，不再把「全否」误当「不可用」而放行
- 顺带修复 workflows/base.py 3 处 log f-string 格式 bug（logging 抛 TypeError）

### 意见反馈模块（新功能）
- 控制台右上角「反馈」按钮：分类 + 问题描述 + 可选上下文，随时记录使用中遇到的问题
- 存储为 feedback.md（源码态项目根 / 安装态 %APPDATA%\AutoQuill），供后续迭代直接翻阅
- 终端也可用 `python feedback.py "描述" -c 选题`（--list 查看历史）
- 后端 webui/api_feedback.py（POST/GET /api/feedback）+ core/user_feedback.py（线程安全追加）

### 测试
- 新增 tests/test_user_feedback.py 4 例 + test_zhihu_ai_pick.py 重写单候选/全否用例
- 全量 tests/run_all.py：392 例，0 失败 0 错误

## v4.7.2（2026-08-30）

发布数据反馈闭环 + 稳定性保障 + 复盘自动化（P0/P1/P2 一次交付）。

### P0：发布数据反馈闭环（core/feedback_loop.py 从预留桩变为完整实现）
- core/feedback_loop.py 从预留桩变为完整实现：
  - record_story_published(url, title, meta) 与 core/topic_ledger 合流，台账落账追加 version / aid / genre / story_file / session_id——复盘可按版本直接出账，不再靠日志时间戳反推
  - attach_performance(...)：看板抓取时自动把每篇的阅读/赞/评/藏/喜欢写入 data/state/story_performance.jsonl（每条=一篇的一次观测，天然时间序列；幂等不重复）
  - attach_snapshot_rows(...)：兼容新（扁平字段）/老（metrics 字典）两种快照格式
  - seed_from_snapshots()：历史快照一键回填（tools/seed_feedback.py），本次已回填 813 篇、1576 条观测
  - summarize(genre=None)：按题材聚合「发布后日均互动分」（沿用 READER_SCORE_* 权重：赞1/评3/藏2.5/喜欢2，90 天指数衰减），观测不足 2 篇的题材回落全局中位
- 题材反馈加权选题（P0-B）：workflows/zhihu.py _dom_score 在热度分后叠加 topic_genre_multiplier（boost 钳制 0.5~2.0，默认权重 0.5；无数据/未知题材/失败时恒为 1.0，不改变原打分行为）
- 题材分类下沉：GENRE_RULES / genre_of 移入 core/detectors.py（classify_genre），看板 /api/dashboard 语义不变（webui/published.py re-export）
- 配置：config/story.py 新增 FEEDBACK_LOOP_ENABLE / TOPIC_GENRE_PRIOR_ENABLE / TOPIC_GENRE_PRIOR_WEIGHT / TOPIC_GENRE_BOOST_MIN/MAX（默认开启）
- 工具：tools/seed_feedback.py 回填历史快照 + 打印题材先验摘要（幂等，可反复执行）

### P1：生成-守则对齐 + 通道容错 + 提取自适应
- **守则前置**：story_prompt.py 新增 FORMAT_SELF_CHECK_RULE「发布前自检」（引言/章节/量化克制/环境空镜/对话句式/篇幅六条，与 validate_story_format 扣分点一一对应），所有模式生成 prompt 末尾注入——让稿子一次过，减少 8/29 式废稿与重试
- **Web 通道自动降级**：workflows 新增 _generate_web_with_failover——DeepSeek 前端改版/输入框丢失类故障自动降级到 API 通道补跑本轮；同任务连续失败 >= WEB_FAILOVER_MAX_CONSECUTIVE（默认 2）后跳过 Web 直走 API（断路器）；成功重置计数；非界面类异常（超时/风控）照常抛出
- **提取门槛自适应**：workflows/zhihu.py 新增 _adaptive_min_length/_adaptive_min_likes——首轮按 MIN_ANSWER_LENGTH/MATERIAL_MIN_LIKES 原值，之后每轮按 EXTRACT_LENGTH_FACTORS/LIKES_FACTORS 逐级放宽（长度 500→400→300 地板 250；点赞 200→120→60 地板 20），放宽时日志明示，消灭「重试 9 次仍无合格首答」的整轮空转；EXTRACT_ADAPTIVE_RELAX 可整体关闭
- 配置：config/story.py 新增 WEB_FAILOVER_TO_API / WEB_FAILOVER_MAX_CONSECUTIVE / EXTRACT_ADAPTIVE_RELAX / EXTRACT_LENGTH_FACTORS / EXTRACT_LIKES_FACTORS / EXTRACT_MIN_LENGTH_FLOOR / EXTRACT_MIN_LIKES_FLOOR

### P2：复盘自动化
- **tools/version_feedback_report.py**：每周一键复盘工具——日志事件解析（文件/标题/格式分/重试/废稿）→ git 提交时间线归因版本（新→旧自动处理，无版本号的开发提交按提交主题分组）→ 与最新知乎快照按标题归一化匹配（支持截断标题唯一前缀兜底）→ 按版本聚合发布率/格式合规/重试/废稿/互动中位 → 控制台摘要 + --write 落 docs/REVIEW-<日期>.md + 题材先验输出
- **看板「日均赞」列**：webui/published.py 为每行计算 likes_per_day / reads_per_day / engagement_per_day（互动分=赞+3×评+2.5×藏+2×喜欢，与反馈闭环同口径），前端列表新增「日均赞（/天）」列，悬停显示日均互动分——反馈梯度在控制台直接可见
- 工具已用真实数据运行：docs/REVIEW-2026-08-30.md（53 事件 / 356 快照 / 11 版本分组，与手工复盘完全一致）

### 测试
- 新增 tests/test_feedback_loop.py 10 例（落账版本/元数据、幂等观测、双格式回填、题材先验与乘数钳制、稀有题材回落、无数据时选题打分不变）+ tests/test_p1_quality_gates.py 11 例（自检清单注入、Web 降级/断路器/成功重置/非界面异常不吞、提取门槛步进与地板、看板日均指标）+ tests/test_version_report.py 12 例（日志解析、版本归因新→旧、标题归一匹配、截断前缀兜底、歧义不匹配、双格式快照）
- 全量 tests/run_all.py：375 例，0 失败 0 错误（跳过浏览器依赖 2 例）

## v4.7.0（2026-08-26）

本轮聚焦「让故事更有趣」的作者能力升级 + 单次链路可回答性死循环修复。

### 新功能
- 作者蒸馏升级到「法」层：作者技能签名新增 5 个结构性字段——叙述声口 voice_signature、信息控制与反转构造 info_control、爽点/满足机制 satisfaction_mechanics、章末钩子方式 chapter_hooks、读者承诺/题材契约 reader_promises。把"学句长/比喻的味儿"升级为"学节奏、信息差、爽点、声口的法"，生成时注入让模型锁结构而非只仿句式
- 通用写作风格新增 engagement_mechanics（通用「有趣/爽感」机制），默认「通用」模式同样受益
- 生成侧新增「爽感与趣味硬约束」：先压后弹、每节章末钩子、≥2 层套娃真相、一次打脸四部曲、≥2 种爽点类型交替、确立唯一叙述声口、龙头凤尾水蛇腰自检——采样/配方/参考模式全生效
- 旧版作者签名缺失新字段时渲染优雅降级为「（未提炼）」，不阻断生成

### 修复
- 单次完整链路反复回答同一问题的死循环：check_answerable 原先把「编辑回答」（本账号已答过此题）误判为可回答，导致已答问题被反复提取/发布；现按「写回答=未答可答、编辑回答=已答跳过、撤销删除=删过跳过、查看我的回答=发布过跳过」精确区分，已答/已删问题直接跳过并换题（发布通道仍接受写回答/编辑回答，仅选题判定收紧）

### 测试
- 渲染层：旧签名降级与「法」层新字段渲染均验证通过；构建门禁全量测试（unittest）通过

---

## v4.6.1（2026-08-25）

v4.6.0 上线实测后的修复版。

### 修复
- 草稿箱刷新完成后前端进度条不消失：完成/失败时明确清除「正在抓取」状态，成功时弹出「刷新完成」提示（此前成功路径从未被走到，进度条永远停在转圈）
- 安装版快照路径错误：webui/drafts.py 与 published.py 的 `_DATA_DIR` 由 `__file__` 相对路径改为 `core.paths.data("data")`（源码态不变，安装版正确落到 `%APPDATA%\AutoQuill\data`，不再写进安装目录 `_internal`）

### 测试
- 草稿箱/看板/服务端相关 98 例 + 全量 341 例通过；node 语法检查通过

---

## v4.6.0（2026-08-24）

本版为「草稿箱素材模块修复 + Web 模式双头化（评分/筛选走网页版大模型）」修复发布。

### 修复（草稿箱素材模块）
- qid 提取正则语法错误（`/question/(d+)/`，两个斜杠未转义且 `\d` 丢失反斜杠）→ 修正为 `/question\/(\d+)/`，浏览器 evaluate 不再抛 SyntaxError（此前网页端永远显示无草稿）
- 适配知乎草稿卡改版 DOM：标题/时间/正文均为 `div`（时间文本形如「编辑于 5 小时前」，不再有 span/data-tooltip），卡片不再只能抓到 qid
- 字数统计改为抓取服务端草稿全文（`/api/v4/questions/{qid}/draft`），不再显示卡片固定约 200 字摘要；「详情」可查看全文
- 相对时间（分钟/小时/昨天/前天/N 天/周/月前）换算为日期，供排序与筛选
- 草稿列表点击条目可直接在浏览器打开知乎对应编辑页（新标签）；原误删风险消除——删除按真实 qid 精确匹配卡片的「删除」按钮

### 新功能（Web 模式双头化）
- 评分（score_stories）与问题池筛选（screen_question_pool）在 Web 链路下改走 DeepSeek 网页版大模型（与故事生成同一浏览器通道），不再依赖 API Key；Web 不可用时自动回退原顺序/原候选，不阻断链路
- API 链路保持不变：KB Key + 401/403 自动回退生成 Key
- 批量「并行/串行」日志标签按实际通道显示（Web 并行模式不再误标串行）；评分失败提示按模式区分（Web 提示确认网页版登录）

### 测试
- 新增草稿箱（qid 正则、卡片选择器、相对时间、全文转换）与评分 Web 通道（成功/回退）回归测试；全量tests/run_all.py 341 用例通过

---

## v4.5.0（2026-08-23）

本版为「草稿箱 + 去 AI 味 + 自动化测试 + Web 窗口复用 + 大模型问题筛选」综合发布。

### 新增功能
- 草稿箱素材管理模块：预览（题目/摘要/字数/更新时间）、关键词/时间/字数筛选、勾选后批量「从知乎删除」（二次确认，不可逆），不含发布；与看板共用快照层、浏览器互斥与任务状态。
- 去 AI 味体系：
  - 采样参数：frequency/presence penalty 打开（专治复读句式）
  - 行文去 AI 味守则：万能连接词禁词、三连排比/否定排比禁令、中文 AI 高频句式（关联句式/揭露比喻/极值判断/金句）清单
  - 评分新增「语言自然度（去 AI 味）」维度与专项扣分、natural 参考分
  - 本地检测器 tools/ai_flavor_check.py（真人 1/100 vs AI 稿 28/100 区分度）
- Web 网页通道窗口复用：同一会话连续提问（continue_chat，问题连贯、不新开窗口）；并行窗口损坏（长时间无输出/输出错误/重置超限）自动开新窗口补位，一次抖动不重建。
- 大模型问题池筛选：批量与单轮链路在硬性规则（关键词/关注度/点赞门槛）之后，先由 LLM 排除不适合写知乎故事/小说的候选，再挑最适合的 1 个；失败/Web 模式/开关关闭自动回退原规则。开关 config/story.py 的 QUESTION_AI_SCREEN。
- 自动回归测试工具 tools/auto_test.py：一键跑后端 324+ 用例 + Python/app.js 语法 + Playwright 前端全流程回归 + 服务端日志检查，替代人工测试；--quick 供 CI。
- 统一测试入口 tests/run_all.py（本地/CI 共用，自动跳过浏览器依赖用例）+ GitHub Actions CI。

### 可靠性修复
- 批量 watchdog 总时长按模式放宽（batch 60min），避免正常推进被 15 分钟一刀切误杀，日志标注是否用户操作
- 评分 Key 401/403 自动回退「故事生成」Key 重试一次，失败时给出明确提示
- 双击启动黑屏：launcher 顶部 from core.ports 找不到 core 包（pythonw 以 tools/ 为 cwd）→ sys.path 注入 + 打包态兜底
- 草稿/看板快照质量防护：零数据/坏指标不落盘，自动回退最近好快照；双格式归一兼容
- 草稿删除/看板删除单条容错：页面导航异常/找不到按钮自动跳过继续，结束汇总成功/跳过/异常
- 浏览器任务四路互斥：刷新/删除之间禁止并发抢占同一 profile
- 草稿删除完成提示被 loadDrafts 清空 → 保留 8s 完成 toast
- 自动回归工具首发即抓出 4 个问题（含上述黑屏与 toast），全部修复

### 工程化（P0-P3）
- 统一快照层 webui/_snapshot.py（published/drafts 共用）
- server 拆分：browser_tasks / dashboard_api / drafts_api
- 前端抽离 webui/static/style.css + app.js，共享渲染助手去重
- 端口单一来源 core/ports.py；19 个一次性探查脚本归档 tools/archive/probes
- 日志轮转（启动清理 30 天前日志、保留最近 20 份）；关键模块类型注解
- 新增单测：drafts / published 快照 / ai_flavor / 评分回退 / question_screen / 并行 continue / zhihu ai_pick / launcher 等

### 测试
- 全量 tests/run_all.py：336 用例，0 失败 0 错误（跳过的浏览器依赖用例在 CI 自动排除）

---

## v4.4.0（2026-08-23）

与 v4.5.0 同轮迭代（草稿箱主体、去 AI 味主体、批量可靠性、无黑框启动、评分失败提示），详细条目见 v4.5.0；本行保留以对版本提交对齐。

## v4.3.0

修复作者蒸馏/生成链路多问题 + 一键启动（详见 README「版本历史」）。
