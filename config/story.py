# ============================================================
# config/story.py — 故事创作业务参数（单一事实来源）
#
# 架构位置：Config 层 — 被 workflows / core / llm_api / kb_manager 等
# 跨层共享。原位于 applications/zhihu_story/config.py，因被底层/中间层
# 反向引用造成分层倒置，2026-08 迁出收敛于此。
#
# 原则：只放「故事创作域」参数；框架级通用参数在顶层 config.py；
# 应用私有参数（browser_adapter 等内部用、无跨层引用的）也可在此，
# 应用层通过 applications/zhihu_story/config.py 的 re-export 读取。
# ============================================================

__all__ = [
    "TOPIC_RADAR_HOT_ENABLE", "TOPIC_RADAR_STORY_DOMAIN",
    "TOPIC_RADAR_MIN_REF_CHARS", "MICRO_STORY_AUTO_SKIP", "PUBLISH_DRAFT_ORDER",
    # v6.7.0 第一性原理选题决策层（多源召回 -> 回答实证 -> 机会排序）
    "TOPIC_VERIFY_RADAR_SLOTS", "TOPIC_VERIFY_EXPLORE_SLOTS",
    "TOPIC_VERIFY_MAX_ANSWERS", "TOPIC_EXPLORE_EVERY_N",
    "TOPIC_AUTHOR_RECALL_ENABLE", "TOPIC_AUTHOR_SEEDS",
    "TOPIC_AUTHOR_CACHE_TTL_SECONDS", "TOPIC_AUTHOR_SCAN_PER_REFRESH",
    "TOPIC_SIMILARITY_NEAR_DUP", "TOPIC_SIMILARITY_TIE_BAND",
    "TOPIC_STORY_TAGS", "TOPIC_EXCLUDED_TAGS", "TOPIC_REQUIRE_STORY_TAG",
    "TOPIC_BROAD_STORY_EVIDENCE_ENABLE", "TOPIC_REJECT_COOLDOWN_ENABLE",
    "TOPIC_MIN_VERIFIED_POOL", "TOPIC_VERIFY_MAX_WAVES",
    "STORY_STUDIO_ENABLE", "STORY_STUDIO_HYBRID_API_AUX",
    "STORY_STUDIO_MAX_POLISH_ROUNDS", "STORY_STUDIO_DEADLINE_SECONDS",
    "STORY_STUDIO_MAX_WEB_SENDS", "STORY_QUALITY_GATE_ENABLE",
    "STORY_QUALITY_GATE_MODE", "STORY_QUALITY_MIN_TOTAL", "STORY_QUALITY_MIN_CTR",
    "STORY_QUALITY_HARD_FLOOR_TOTAL", "STORY_QUALITY_HARD_FLOOR_CTR",
    "STORY_DIVERSITY_LEDGER_ENABLE",
    # v8.0 API 质量引擎、五票铁面审稿门与每日 API 费用安全熔断
    "API_DAILY_BUDGET_GUARD_ENABLE", "API_DAILY_MAX_CALLS", "API_DAILY_MAX_RMB",
    "STORY_API_ALLOW_REROLL", "STORY_QUALITY_V8_ENABLE",
    "STORY_QUALITY_V8_MIN_TOTAL", "STORY_QUALITY_V8_MIN_CTR",
    "STORY_QUALITY_V8_MIN_TITLE_PROMISE", "STORY_QUALITY_V8_MIN_LOGIC",
    "STORY_QUALITY_V8_MIN_SOUL", "STORY_QUALITY_V8_MIN_FRESHNESS",
    # v7.2.0 多轮同作者流形条件化（M3）与本地盐选语料库三层范文引擎
    "STORY_API_EXEMPLAR_MODE", "STORY_API_EXEMPLAR_COOLDOWN",
    "STORY_API_MANIFOLD_MIN_CHARS", "STORY_API_MANIFOLD_MAX_CHARS",
    # v6.6 轻量化网页原语、去风控约束与双路由严格隔离；v6.10.0 网页两步法（先逼神、再保形）
    "ROUTE_ISOLATION_STRICT",
    "WEB_STORY_SOUL_TWO_STEP_ENABLE",
    "WEB_STORY_MAX_SENDS", "WEB_MAX_ACTIVE_PAGES",
    "WEB_AUTO_DELETE_SESSION", "WEB_PRIVATE_API_ENABLED",
    "WEB_ALLOW_AUTOMATIC_RESEND", "WEB_MIN_SEND_INTERVAL_SECONDS",
    "WEB_TOPIC_SCREEN_MODE", "WEB_BATCH_SCORE_MODE", "WEB_ORIGINALITY_MODE",
    # 模式设置
    "QUESTION_SELECT_MODE", "ENABLE_STORY_FILTER", "QUESTION_SOURCE",
    "CUSTOM_QUESTION_URL",
    # 选题翻屏与先验观测口径
    "MAX_SELECT_SCREENS",
    "TOPIC_GENRE_PRIOR_MIN_AGE_DAYS",
    # 格式与素材
    "ENABLE_FORMAT_RETRY", "STORY_MATERIAL_MODE",
    "READER_EXPERIENCE_ENABLE", "CRAFT_LEARNING_ENABLE",
    "STORY_EDITOR_ENABLE",
    "STORY_ENDING_CLOSURE_ENABLE",
    "REFERENCE_NARRATIVE_SAMPLE_ENABLE",
    "RECENT_NAMES_AVOID_ENABLE",
    # 开篇策略与问题池筛选（补齐 export）
    "READER_CONTRACT_ENABLE", "OPENING_MIRROR_REFERENCE",
    "OPENING_COPY_MIN_RUN", "OPENING_VARIETY", "QUESTION_AI_SCREEN",
    # 知识库
    "KB_MAX_PER_GENRE", "KB_MERGE_TRIGGER", "KB_ENABLE", "RECIPE_VERBOSE_MODE",
    # reader_score
    "READER_SCORE_W_LIKES", "READER_SCORE_W_COMMENTS", "READER_SCORE_W_COLLECTS",
    "READER_SCORE_W_HEARTS", "READER_SCORE_REF_AGE_DAYS", "READER_SCORE_DECAY_EXPONENT",
    # 反馈闭环（core/feedback_loop）
    "FEEDBACK_LOOP_ENABLE", "TOPIC_GENRE_PRIOR_ENABLE",
    "TOPIC_GENRE_PRIOR_WEIGHT", "TOPIC_GENRE_BOOST_MIN",
    "TOPIC_GENRE_BOOST_MAX",
    # P1 质量与可靠性：守则前置已内置于 prompt（story_prompt 常量）；
    # Web 降级 / 提取自适应为以下配置
    "WEB_FAILOVER_TO_API", "WEB_FAILOVER_MAX_CONSECUTIVE",
    "EXTRACT_ADAPTIVE_RELAX", "EXTRACT_LENGTH_FACTORS",
    "EXTRACT_LIKES_FACTORS", "EXTRACT_MIN_LENGTH_FLOOR",
    "EXTRACT_MIN_LIKES_FLOOR",
    "BATCH_QUALITY_FIRST", "BATCH_COLLECT_MAX_EMPTY_ROUNDS",
    "TOPIC_PRIOR_IN_SCORE",
    # URL
    "ZHIHU_RECOMMEND_URL", "ZHIHU_INVITED_URL",
    # 自动选题与提取
    "MIN_ANSWER_LENGTH", "MAX_ANSWER_RETRIES", "MAX_TOPIC_RETRY",
    "ENABLE_DOM_ANSWER_EXTRACTION", "PARALLEL_EXTRACT_LIMIT",
    "ENABLE_MATERIAL_LIKES_GATE", "MATERIAL_MIN_LIKES", "MATERIAL_UNKNOWN_LIKES_POLICY",
    "AUTHOR_PROFILE",
    # 批量模式
    "DEFAULT_BATCH_GENERATE_COUNT", "DEFAULT_BATCH_PUBLISH_COUNT",
    "BATCH_AUTO_GENERATE_COUNT", "BATCH_GENERATE_REDUNDANCY_RATIO",
    "BATCH_GENERATE_MIN_EXTRA", "BATCH_ROUND_SPLIT_ENABLE", "BATCH_MAX_PUBLISH_PER_ROUND",
    "BATCH_QUESTIONS_PER_PAGE", "SCROLLS_PER_REFRESH", "MAX_TOTAL_ATTEMPTS",
    "ENABLE_PARAGRAPH_ANALYSIS",
    "SCORE_STORY_HEAD_CHARS", "SCORE_STORY_MIDDLE_CHARS", "SCORE_STORY_TAIL_CHARS",
    "STORY_GENERATE_CONCURRENCY", "STORY_GENERATE_CONCURRENCY_AUTO",
    "STORY_GENERATE_CONCURRENCY_MIN", "STORY_GENERATE_CONCURRENCY_MAX",
    "STORY_GENERATE_MAX_ATTEMPTS",
    # 纯净模式（工作台·完整链路）
    "CLEAN_MAX_GEN_ATTEMPTS", "CLEAN_AUDIT_ENABLE",
    "CLEAN_SELECT_SCREENS", "CLEAN_LIKES_RELAX_FACTORS", "CLEAN_MIN_LIKES_FLOOR",
    # 纯净模式段落长度分布审核
    "CLEAN_PARAGRAPH_AUDIT_ENABLE", "CLEAN_PARAGRAPH_BUCKET_DIFF_MAX",
    "CLEAN_PARAGRAPH_AVG_MIN_RATIO",
]

# ============================================================
# 模式设置
# ============================================================

TOPIC_RADAR_HOT_ENABLE = True
TOPIC_RADAR_STORY_DOMAIN = "1000031"
TOPIC_RADAR_MIN_REF_CHARS = 1200
MICRO_STORY_AUTO_SKIP = True
PUBLISH_DRAFT_ORDER = "newest_first"

# v6.7.0 第一性原理选题决策层（多源召回 → 回答实证 → 机会排序，0 额外 Web 发送）
TOPIC_VERIFY_RADAR_SLOTS = 3
TOPIC_VERIFY_EXPLORE_SLOTS = 2
TOPIC_VERIFY_MAX_ANSWERS = 3
TOPIC_EXPLORE_EVERY_N = 3
TOPIC_AUTHOR_RECALL_ENABLE = True
TOPIC_AUTHOR_SEEDS = ()
TOPIC_AUTHOR_CACHE_TTL_SECONDS = 21600
TOPIC_AUTHOR_SCAN_PER_REFRESH = 2
TOPIC_SIMILARITY_NEAR_DUP = 0.45
TOPIC_SIMILARITY_TIE_BAND = 0.20
TOPIC_STORY_TAGS = (
    "故事", "短篇故事", "原创故事", "知乎故事", "盐选故事", "知乎盐选", "睡前故事",
    "情感故事", "职场故事", "悬疑故事",
    "脑洞故事", "治愈故事", "科幻故事", "小说", "短篇小说", "网络小说", "小说创作", "言情",
    "言情小说", "古言", "现言", "幻言", "古代言情", "现代言情", "奇幻小说", "推理小说", "悬疑小说", "同人",
    "爽文", "甜文", "甜宠", "甜宠文", "虐文", "沙雕文", "沙雕小说", "脑洞文", "现言脑洞", "古言脑洞",
    "大女主", "大女主文", "大女主爽文", "爽文小说", "女配文", "言情文", "古言文", "现言文",
    "病娇", "追妻火葬场", "先婚后爱", "破镜重圆", "双男主", "双男主文",
    "替身", "白月光", "宫斗", "宫斗文", "宅斗", "宅斗文", "重生", "重生文", "穿越", "系统文", "修仙",
    "脑洞", "逆袭", "打脸", "复仇", "大快人心", "逆风翻盘", "权谋", "古风",
)
# v6.9.1：硬排除用户明确忌讳的鬼怪/灵异/民俗怪谈与丧葬白事题材标签（优先级高于「小说/故事」宽标签）。
TOPIC_HARD_EXCLUDED_TAGS = (
    "恐怖故事", "鬼故事", "灵异故事", "民俗故事", "规则怪谈", "都市传说", "志怪",
    "恐怖", "灵异", "鬼怪", "惊悚", "丧葬", "殡仪", "冥婚",
)
# v6.8.2：人工接力与自动全链路默认要求故事标签；
# v8.0：新增 TOPIC_BROAD_STORY_EVIDENCE_ENABLE，对 B 档泛标签在可见回答实证为故事场（盐选/虚构声明/≥2条长叙事故事）时放行，
# 同时启用失败 QID 跨轮冷却与多波次验证池（攒够 ≥3 个合格候选再终选）。
TOPIC_REQUIRE_STORY_TAG = True
TOPIC_BROAD_STORY_EVIDENCE_ENABLE = True
TOPIC_REJECT_COOLDOWN_ENABLE = True
TOPIC_MIN_VERIFIED_POOL = 3
TOPIC_VERIFY_MAX_WAVES = 3
TOPIC_EXCLUDED_TAGS = (
    "娱乐圈", "明星", "演员", "歌手", "网红", "综艺", "电影", "电视剧", "动漫", "八卦",
    "绯闻", "娱乐", "影视", "影视演员", "社会新闻", "时政", "国际政治", "财经", "股票", "基金",
    "房地产", "数码", "手机", "电脑", "编程", "程序员", "人工智能", "游戏", "游戏攻略", "体育",
    "足球", "篮球", "医学", "法律", "教育", "高考", "考研", "句子", "文案", "摘抄", "语录",
    "壁纸", "头像", "表情包", "购物", "测评", "美食", "旅游", "历史人物",
)

STORY_STUDIO_ENABLE = True
# 双路由严格隔离（v6.6）：网页模式与 API 模式完全分立，禁止隐式混用或静默降级。
ROUTE_ISOLATION_STRICT = True
STORY_STUDIO_HYBRID_API_AUX = False
STORY_STUDIO_MAX_POLISH_ROUNDS = 1
STORY_STUDIO_DEADLINE_SECONDS = 480
# v6.10.0 网页端 Soul+Form 两步法（单标签页、单会话、零并发复核页、零自动删会话、零 API Token）：
# 正常单篇 2 次发送（Step 1 跨题材真爆款笔触校准逼「神」→ 同会话 Step 2 保「形」续写完整正文），
# 预留至多 1 次本地体检命中硬/软伤时的同会话兜底修订（总发送 ≤ 3）。关闭开关则回退单轮成稿模式。
WEB_STORY_SOUL_TWO_STEP_ENABLE = True
WEB_STORY_MAX_SENDS = 3
STORY_STUDIO_MAX_WEB_SENDS = WEB_STORY_MAX_SENDS
WEB_MAX_ACTIVE_PAGES = 1
WEB_AUTO_DELETE_SESSION = False
WEB_PRIVATE_API_ENABLED = False
WEB_ALLOW_AUTOMATIC_RESEND = False
WEB_MIN_SEND_INTERVAL_SECONDS = 4.0
# 网页模式下默认把选题、批量排序、原创相似度下沉为纯本地确定性计算（0 额外网页消息）
WEB_TOPIC_SCREEN_MODE = "local"
WEB_BATCH_SCORE_MODE = "local"
WEB_ORIGINALITY_MODE = "local"
STORY_QUALITY_GATE_ENABLE = True
STORY_QUALITY_GATE_MODE = "polish_and_shadow"  # 保持网页端兼容；API 五票门禁由 STORY_QUALITY_V8_ENABLE 独立严格执行
STORY_QUALITY_MIN_TOTAL = 32  # 四项，各 10 分
STORY_QUALITY_MIN_CTR = 8
STORY_QUALITY_HARD_FLOOR_TOTAL = 26
STORY_QUALITY_HARD_FLOOR_CTR = 6
STORY_DIVERSITY_LEDGER_ENABLE = True

# v8.0 API 每日调用与花费硬熔断（防止 API 账单失控；仅约束业务调用，不影响手动连通测试）
API_DAILY_BUDGET_GUARD_ENABLE = True
API_DAILY_MAX_CALLS = 24
API_DAILY_MAX_RMB = 3.0

# v8.0 API 五票铁面主编门禁与智能重摇/外科手术修订（5 项各 10 分，满分 50）
STORY_API_ALLOW_REROLL = True
STORY_QUALITY_V8_ENABLE = True
STORY_QUALITY_V8_MIN_TOTAL = 38
STORY_QUALITY_V8_MIN_CTR = 8
STORY_QUALITY_V8_MIN_TITLE_PROMISE = 8
STORY_QUALITY_V8_MIN_LOGIC = 7
STORY_QUALITY_V8_MIN_SOUL = 7
STORY_QUALITY_V8_MIN_FRESHNESS = 7

# v7.2.0 API 多轮同作者流形条件化（M3）与本地盐选语料库范文引擎
#   "corpus_first"（默认）：优先从本机 SQLite 盐选库按题材/年代动态匹配未近期使用的高赞真迹；
#                           无本地库/无匹配时自动降级到本题知乎参考回答；两者皆无则回退策划→起草。
#   "ref_only"            ：仅使用本题知乎参考回答；
#   "off"                 ：关闭 M3 范文流形引擎，直接走策划→起草路径。
STORY_API_EXEMPLAR_MODE = "corpus_first"
STORY_API_EXEMPLAR_COOLDOWN = 15
STORY_API_MANIFOLD_MIN_CHARS = 6000
STORY_API_MANIFOLD_MAX_CHARS = 11500

# 选题模式："manual" = 手动选题 / "auto" = 全自动评分选题
QUESTION_SELECT_MODE = "auto"

# 选题来源："recommend" = 创作中心推荐话题（默认）/ "invited" = 邀请回答
#           / "custom" = 自选问题（CUSTOM_QUESTION_URL，跳过选题直接提取）
QUESTION_SOURCE = "recommend"

# 自选问题模式的问题链接（Web 控制台设置里填写，运行时校验）
CUSTOM_QUESTION_URL = ""

# 故事实证过滤开关（True = 在问题页通过可见回答内容实证是否存在叙事故事回答；
# v6.7.0 起不再使用标题关键词黑白名单/降权词猜题材）
ENABLE_STORY_FILTER = True

# 自动选题时推荐页滚动扩池上限（屏数）。
MAX_SELECT_SCREENS = 3

# 全自动选题的并行提取候选数：一批同时打开 N 个问题页并行提取，
# 取点赞最高的合格者进入生成（失败原因不阻塞其他候选，整批全败才重选）。
# 页面加载在浏览器进程并行，单个问题页的等待不再串行累加。
PARALLEL_EXTRACT_LIMIT = 5

# 开篇起手方式（2026-09-19 用户口径）：不搞固定循环，优先模仿「本题最受认可
# 那篇参考文章」的起手方式（学手法、不抄句子）；没有参考文章时才用轮换表兜底。
OPENING_MIRROR_REFERENCE = True

# 「模仿起手方式」的抄袭红线：故事引言与参考回答开头的最长连续重合字数达到
# 该值即判抄（换词不换骨架的改写通常留 8-15 字连续片段；12 可避开
# 「我把离婚协议放在茶几上」这类通用短句）。命中后带反馈重写，仍命中则整轮弃稿。
OPENING_COPY_MIN_RUN = 12

# 开篇起手式多样化（防「篇篇都以『我』字开头」的同构）：
# 真实产物统计（2026-09-19）：经典模式最近 22 篇里 20 篇以「我」起手（最近 20 篇
# 100%），根因是「第一人称声口 + 引言一票否决 + 禁空镜开场 + 首句进动作」叠加
# 把开头挤成唯一解。开启后按篇轮换指定起手式（对话/他人/物件/时间/反差），
# 一次运行内不重样；关掉则退回到不注入（纯净模式本来就不注入）。
OPENING_VARIETY = True

# 格式不合规时是否自动重试。单轮/批量生成现已统一走
# generate_story_with_retry（按 STORY_GENERATE_MAX_ATTEMPTS 带失败原因
# 反馈重试），此开关主要控制批量模式阶段2.5 的格式补重试。
# False = 直接跳过，不浪费 token；True = 对不合规文章再重试一次。
ENABLE_FORMAT_RETRY = True

# 跨篇人名防撞：从本账号近期 output/story_*.md 提取高置信人名，生成时追加
# 一句「近期已用过的名字尽量换新」提示。纯本地、零模型调用；关闭或没有近期
# 稿件时不注入，现有 prompt 与单测输出保持稳定。
RECENT_NAMES_AVOID_ENABLE = True

# 故事创作素材模式：
#   "sample"               参考文章采样（默认）：本地片段采样注入，零 LLM 提炼
#   "recipe"               纯配方驱动（从当前文章提炼配方后生成，不附参考原文）
#   "reference"            纯参考文章（旧模式，用 STORY_SYSTEM_PROMPT + 参考文章）
#   "recipe_and_reference" 配方 + 参考文章结合（配方指引 + 参考文章风格借鉴）
STORY_MATERIAL_MODE = "sample"

# 仅 sample 模式：同一 3000 字符总预算覆盖开头/中部/原文末段。
# False 精确恢复旧开头采样；不改纯净、全参考或配方模式，不增加模型调用。
REFERENCE_NARRATIVE_SAMPLE_ENABLE = True

# 读者体验实验：同一次生成内提示开篇承诺、选择后果与结尾兑现。
# False 只撤去本层指导；状态进入演进方案指纹，便于后续对照。
READER_EXPERIENCE_ENABLE = True

# 读者承诺实验：用题意驱动的阅读承诺替换经典模板中的通用爽文硬套路。
# 纯净模式不叠加本层。False 使用 V6 的简短基础模板，不恢复旧爽文硬套路；
# 不影响 READER_EXPERIENCE/CRAFT 的独立开关。
READER_CONTRACT_ENABLE = True

# 阅读学习实验：人物选择、细节变义和规则代价，只注入抽象技法。
# 与读者体验独立；False 只撤去技法层。
# 不读取本地会员正文/学习笔记，不增加模型请求。
CRAFT_LEARNING_ENABLE = True

# 全文终稿编辑：正常稿增加一次审核请求；实质问题沿用既有重试预算。
# 默认关闭；主动启用后，不可用时留存本地稿并停止本篇发布。
STORY_EDITOR_ENABLE = False

# 结尾指导：经典模式按题意收束；False 只撤去本句，不恢复旧强制留钩规则。
# 纯净模式不读取此开关。
STORY_ENDING_CLOSURE_ENABLE = True

# ============================================================
# 知识库配置
# ============================================================

KB_MAX_PER_GENRE = 30
KB_MERGE_TRIGGER = 120
# [2026-08 已退役] kb_manager 配方闭环停止维护（2404 配方零消费）；
# 反馈闭环的后续形态见 core/feedback_loop.py。保留 False 以兼容旧读取。
KB_ENABLE = False

# 配方提炼详细模式开关（影响 RECIPE_EXTRACT_PROMPT 组装）
RECIPE_VERBOSE_MODE = True

# ============================================================
# reader_score：基于真实读者互动的评分
# ============================================================

READER_SCORE_W_LIKES    = 1.0
READER_SCORE_W_COMMENTS = 3.0
READER_SCORE_W_COLLECTS = 2.5
READER_SCORE_W_HEARTS   = 2.0
READER_SCORE_REF_AGE_DAYS = 90
READER_SCORE_DECAY_EXPONENT = 0.5

# ============================================================
# 反馈闭环（core/feedback_loop.py）
# ============================================================

# 是否启用发布数据反馈闭环（落账/表现观测/题材先验）。
# False = 关闭后：发布只走 topic_ledger 原有台账，选题不做题材加权，
# 看板抓取不再自动入账（历史快照仍可用 seed_from_snapshots 手动回填）。
FEEDBACK_LOOP_ENABLE = True

# 在候选排序及模型近分候选之间使用真实读者反馈。样本不足沿用历史题材口碑。
TOPIC_GENRE_PRIOR_ENABLE = True

# 先验乘数的干预强度：boost = 1 + W × (预测赞同/全局基线 - 1)。
# 0.5 = 题材分是全局 2 倍时乘 1.5 倍分；0 关闭。
TOPIC_GENRE_PRIOR_WEIGHT = 0.5

# 乘数上下限（防止口碑题材垄断选题 / 冷门题材被完全排除）。
TOPIC_GENRE_BOOST_MIN = 0.5
TOPIC_GENRE_BOOST_MAX = 2.0

# 历史题材口碑只采纳「发布满 N 天」的篇目（2026-09-23 复盘 P5）。
# 为什么：本期两篇爆款在发布第 3 天只有 674 / 296 阅读、9 / 2 个赞，若那时就
# 计入先验，会得出「先婚后爱/追妻火葬场是劣质题材」——而它们最终贡献了本期
# 45% 的赞同（61/135）。用前三天的数据调选题，等于只看首映三天票房就决定
# 「这个类型不能拍」，而且错误会自我强化（越不选越拿不到翻身数据）。
# 0 = 关闭该保护（恢复旧行为）。
TOPIC_GENRE_PRIOR_MIN_AGE_DAYS = 7

# ============================================================
# Web 通道自动降级（P1：8/29 曾因 DeepSeek 前端改版 3 连败）
# ============================================================

# Web 生成通道遇「前端改版/输入框丢失」类错误时，默认不静默降级消耗 API Token；
# 仅在显式开启时自动降级到 API 通道（需已配置 API Key）。
WEB_FAILOVER_TO_API = False

# 同一次生成任务内连续失败多少次后，跳过 Web 直接走 API（断路器）。
WEB_FAILOVER_MAX_CONSECUTIVE = 2

# ============================================================
# 提取门槛自适应（P1：消灭「重试 9 次仍无合格首答」的整轮空转）
# ============================================================

# 首轮按 MIN_ANSWER_LENGTH / MATERIAL_MIN_LIKES 原值筛选；之后每轮
# 按下方因子逐级放宽（并受地板约束），并在日志中明示放宽幅度。
EXTRACT_ADAPTIVE_RELAX = True

# 长度门槛逐级系数（第 0 轮 1.0 → 第 1 轮 ×0.8 → 第 2 轮及以后 ×0.6）
EXTRACT_LENGTH_FACTORS = (1.0, 0.8, 0.6)
# 点赞门槛逐级系数（第 0 轮 1.0 → 第 1 轮 ×0.6 → 第 2 轮及以后 ×0.3）
EXTRACT_LIKES_FACTORS = (1.0, 0.6, 0.3)
# 放宽地板（避免把低质素材放进来）
EXTRACT_MIN_LENGTH_FLOOR = 250
EXTRACT_MIN_LIKES_FLOOR = 20


# ============================================================
# 批量模式：质量优先（默认开启；想把效率摆在质量前面的旧模式可关闭）
# ============================================================

# True = 批量完全复用单轮链路语义：
#   素材 = 逐轮「选题 → 并行 5 候选取最优 → LLM 筛选 → 提取」（extract_content），
#         不再用整页滚动取前 N 凑数；
#   生成 = 每篇走带失败原因反馈的重试循环（generate_story_with_retry，
#         与单轮一致），格式不合格不再盲重试；
#   发布 = 评分择优时乘账号题材先验（TOPIC_PRIOR_IN_SCORE）。
# False = 旧批量（collect_materials_batch 整页滚动 + 无反馈生成 +
#         单次盲重试）——仅当数量优先于质量时使用。
BATCH_QUALITY_FIRST = True

# 单轮式精选：连续多少轮拿不到新素材即停止（防推荐池枯竭死循环）
BATCH_COLLECT_MAX_EMPTY_ROUNDS = 8

# 批量评分排序是否叠加旧题材先验（v6.7.0 默认关闭：成稿择优只评价成稿质量，
# 避免重复施加题材偏好）
TOPIC_PRIOR_IN_SCORE = False

# ============================================================
# URL
# ============================================================

ZHIHU_RECOMMEND_URL = "https://www.zhihu.com/creator/featured-question/recommend"
ZHIHU_INVITED_URL = "https://www.zhihu.com/creator/featured-question/invited"


# ============================================================
# 自动选题参数
# ============================================================

MIN_ANSWER_LENGTH = 500
MAX_ANSWER_RETRIES = 3

# 选题重试次数：首答过短 / 问题不可回答 / 未过点赞门槛时重新选题的次数。
# 总尝试 = MAX_TOPIC_RETRY + 1（默认 5 次重试共 6 次尝试）。
# 旧版硬编码 3（共 4 次尝试）——知乎推荐流低质题变多，提高重试后
# 单轮成功概率显著上升；可配项，Web 控制台「设置」可调。
MAX_TOPIC_RETRY = 5

# DOM 通道（browser_adapter）：唯一提取通道。UIA/OCR 屏幕降级已随
# V4.0.2 移除——纯 DOM 可无头运行，不再需要坐标校准。
ENABLE_DOM_ANSWER_EXTRACTION = True

# 素材赞同数门槛：通过门槛的回答才进入生成池，并触发配方提炼
ENABLE_MATERIAL_LIKES_GATE = True       # True=启用赞同数过滤；False=所有合格回答都进入生成池
MATERIAL_MIN_LIKES = 200                 # 最低赞同数；已识别赞同数低于此值时跳过该素材
MATERIAL_UNKNOWN_LIKES_POLICY = "drop"  # 未识别到赞同数时：keep=保留，drop=跳过

# 作者技能注入：生成故事时把该作者的蒸馏技能 profile 注入 prompt。
# 置空字符串关闭注入；profile 文件位于 data/authors/{name}.json。
# 默认「通用」：注入内置通用写作规则（config/builtin_general_profile.json，
# 随安装包分发，新环境开箱可用；也可用「提炼通用文风」生成更定制化的版本）
AUTHOR_PROFILE = "通用"

# ============================================================
# 批量模式默认值
# ============================================================

DEFAULT_BATCH_GENERATE_COUNT = 20
DEFAULT_BATCH_PUBLISH_COUNT = 12

# 大模型问题池筛选：批量收集到的问题+回答候选，先由 LLM 排除
# 不适合写知乎故事/小说的，再从剩余中挑最适合的（API 模式生效；
# 失败/禁用时回退原硬性规则结果，不阻断流程）。
QUESTION_AI_SCREEN = True

# True：批量入口只询问发布数，生成/采集数按冗余比例自动计算
# False：沿用旧模式，分别询问生成数和发布数
BATCH_AUTO_GENERATE_COUNT = True
BATCH_GENERATE_REDUNDANCY_RATIO = 1.20
BATCH_GENERATE_MIN_EXTRA = 2

# 大批量发布时自动拆成多轮，降低单轮采集/评分/发布失败成本
BATCH_ROUND_SPLIT_ENABLE = True
BATCH_MAX_PUBLISH_PER_ROUND = 30

BATCH_QUESTIONS_PER_PAGE = 3
SCROLLS_PER_REFRESH = 5          # 每次刷新推荐页后 PageDown 轮数
MAX_TOTAL_ATTEMPTS = 1000

# 正式跑批默认关闭段落分布图；调试段落长度时再打开
ENABLE_PARAGRAPH_ANALYSIS = False

# 评分正文总预算仍为 1500 字：开头 + 两处中段 + 结尾。
# 采样片段只能支持编辑判断，不能证明未展示部分的完整因果链。
SCORE_STORY_HEAD_CHARS = 600
SCORE_STORY_MIDDLE_CHARS = 400
SCORE_STORY_TAIL_CHARS = 500

# API 模式下故事并行生成的并发数（增大可缩短阶段2耗时，上限取决于 API 限流策略）
STORY_GENERATE_CONCURRENCY = 10
STORY_GENERATE_CONCURRENCY_AUTO = True
STORY_GENERATE_CONCURRENCY_MIN = 3
STORY_GENERATE_CONCURRENCY_MAX = 10

# 故事生成最大尝试次数（含首次）。默认只留首稿加一次必要修复：无输出、
# 显性内容污染、照抄风险或题目明确字数契约不符才会重试。值 >=1；1 = 不重试。
STORY_GENERATE_MAX_ATTEMPTS = 2

# ============================================================
# 纯净模式（工作台 · 完整链路）：只保留最少必要限制
# ============================================================
# 设计初衷：工作台主流程的选题规则筛选/大模型问题池筛选/长度门槛/
# 格式硬校验等大量限制，压住了大模型自身能力。纯净模式刻意只留：
#   选题：只按「有飙升选飙升、无飙升按关注量」选流量题（不做故事关键词过滤）
#   提取：只卡点赞门槛，长度/体裁/领域不限
#   生成：给定题目 + 学习高赞回答风格，只禁抄袭/洗稿（无格式硬约束）
#   审核：对比参考高赞回答，判定是否涉嫌洗稿/抄袭；发布环节与单轮一致

# 纯净模式提取素材的点赞门槛 = 设置里的「最低点赞」MATERIAL_MIN_LIKES
# （Web 控制台 设置→选题参数 可调；纯净模式只限制这一项，不再另设私货）

# 纯净模式「生成 + 原创审核」的最大尝试次数（含首次）。审核不过时
# 会把审核意见注入重试 prompt 重新创作；值 >=1；1 = 不重试。
CLEAN_MAX_GEN_ATTEMPTS = 2

# 纯净模式是否启用「洗稿/抄袭对比审核」（False = 生成后直接发布，
# 仅供需要完全零限制时关闭；默认开启以守住原创底线）
CLEAN_AUDIT_ENABLE = True

# 纯净模式选题滚动扩池屏数：候选不足或无飙升题时多滚几屏找更好的题。
# 首次扫描后若候选池过小/无飙升，每增加 1 屏多一轮 PageDown 加载更多卡片。
CLEAN_SELECT_SCREENS = 3

# 纯净模式点赞门槛逐轮放宽系数（第 0 轮 1.0 → 第 1 轮 ×0.6 → 第 2 轮及以后 ×0.3）。
# 推荐池常有「唯一飙升题已答过、其余题首答低赞」的场景，固定门槛会让整轮空转报错；
# 放宽后仍无 ≥ floor 的素材时，回退取池内最高赞首答（带警告继续，不中断本轮）。
CLEAN_LIKES_RELAX_FACTORS = (1.0, 0.6, 0.3)
CLEAN_MIN_LIKES_FLOOR = 20

# ============================================================
# 纯净模式段落长度分布审核（生成后与参考回答做纯数学对比）
# ============================================================
# 默认关闭，避免把段落形态差异当成原创问题。主动启用时才注入参考段落
# 特征并检查分布；这是一项文风模仿实验，与抄袭检测独立。
#   - bucket_diff：短(<50字)/中(50-150)/长(>150) 三段占比向量的 L1 距离/2，
#     0=分布完全一致，1=完全相反；超过上限判不合格
#   - avg_ratio：min(平均段长)/max(平均段长)；低于下限判不合格
#     （如参考平均 30 字/段、生成平均 200 字/段 → avg_ratio≈0.15）
CLEAN_PARAGRAPH_AUDIT_ENABLE = False
CLEAN_PARAGRAPH_BUCKET_DIFF_MAX = 0.55
CLEAN_PARAGRAPH_AVG_MIN_RATIO = 0.30
