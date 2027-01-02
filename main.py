"""源码及安装版的服务入口。无参数批量创作，--single 逐篇写入草稿。"""

import logging
import math
import os
import sys
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)


def _cleanup_old_logs(days=30, keep_recent=20):
    from core.paths import data
    cutoff = time.time() - days * 86400
    try:
        files = sorted(Path(data("logs")).glob("autoquill_*.log"),
                       key=lambda path: path.stat().st_mtime, reverse=True)
        for path in files[keep_recent:]:
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                log.debug("保留正在使用的日志 %s", path)
    except OSError:
        log.debug("跳过日志清理", exc_info=True)


def _prepare():
    """先准备用户目录，再导入需要读模型配置的业务模块。"""
    from core import paths
    if os.name == "nt":
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except (AttributeError, OSError):
                pass
    if getattr(sys, "frozen", False):
        result = paths.migrate_legacy_data()
        if result["error"]:
            print(f"旧数据迁移未完成，保留原件：{result['error']}")
    else:
        # 源码显式指定 AQ_DATA_DIR 时，隔离测试或便携目录与开发者的真实数据。
        paths.ensure_provider_file()
    folder = Path(paths.data("logs"))
    folder.mkdir(parents=True, exist_ok=True)
    if not logging.getLogger().handlers:
        file = folder / f"autoquill_{datetime.now():%Y%m%d_%H%M%S}.log"
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                            handlers=[logging.FileHandler(file, encoding="utf-8"), logging.StreamHandler()])
    _cleanup_old_logs()


def _ask_int(prompt, default_value, minimum=1):
    while True:
        value = input(f"  {prompt}（回车用默认 {default_value}）>> ").strip()
        if not value:
            return default_value
        try:
            number = int(value)
        except ValueError:
            print("请输入整数")
            continue
        if number >= minimum:
            return number
        print(f"必须 ≥ {minimum}，请重新输入")


def _batch_plan(target, cfg):
    """把目标均摊到各轮，每轮单独计算候补数量。"""
    limit = cfg.BATCH_MAX_PUBLISH_PER_ROUND if cfg.BATCH_ROUND_SPLIT_ENABLE else 0
    count = math.ceil(target / limit) if limit and target > limit else 1
    size, remainder = divmod(target, count)
    rounds = []
    for i in range(count):
        publish = size + (i < remainder)
        generate = max(publish + max(0, cfg.BATCH_GENERATE_MIN_EXTRA),
                       math.ceil(publish * (1 + cfg.BATCH_GENERATE_REDUNDANCY_RATIO)))
        rounds.append(dict(round=i + 1, gen_count=generate, pub_count=publish))
    return rounds


def ask_batch_params():
    from config import story as cfg
    auto = cfg.BATCH_AUTO_GENERATE_COUNT
    if not auto:
        generate = _ask_int("要生成多少篇故事？", cfg.DEFAULT_BATCH_GENERATE_COUNT)
    publish = _ask_int("要写入多少篇知乎草稿？", cfg.DEFAULT_BATCH_PUBLISH_COUNT)
    if auto:
        rounds = _batch_plan(publish, cfg)
        generate = sum(r["gen_count"] for r in rounds)
    else:
        rounds = [dict(round=1, gen_count=generate, pub_count=publish)]
    for row in rounds:
        plan = "择优" if row["gen_count"] > row["pub_count"] else "全部"
        count = min(row["gen_count"], row["pub_count"])
        print(f"  第 {row['round']} 轮生成 {row['gen_count']} 篇，合格后{plan}写入至多 {count} 篇")
    return generate, publish, rounds


def _run_single(workflow, target, article, cfg):
    from core.task_context import WebInteractionError, WorkflowCancelled
    limit = cfg.story.MAX_TOTAL_ATTEMPTS
    done = failures = 0
    for attempt in range(1, limit + 1):
        if done >= target:
            break
        try:
            with article():
                success = workflow.run_single()
        except (KeyboardInterrupt, WorkflowCancelled, WebInteractionError) as exc:
            log.warning("本次任务已停止：%s", exc)
            break
        except Exception as exc:
            log.error("本轮失败：%s", exc)
            success = False
        if success:
            done += 1
        failures = 0 if success else failures + 1
        log.info("已完成 %d/%d 篇，尝试 %d/%d 次", done, target, attempt, limit)
        if failures >= 5:
            log.error("连续失败 5 次，停止重试")
            break
        if done < target and attempt < limit:
            cfg.random_delay(cfg.WAIT_BETWEEN_CYCLES)
    return done


def _run_batch(workflow, rounds, cfg):
    from core.task_context import WebInteractionError, WorkflowCancelled
    done = 0
    for row in rounds:
        log.info("第 %d/%d 轮生成 %d 篇，目标 %d 篇", row["round"], len(rounds),
                 row["gen_count"], row["pub_count"])
        try:
            done += workflow.run_batch(row["gen_count"], publish_count=row["pub_count"]) or 0
        except (KeyboardInterrupt, WorkflowCancelled, WebInteractionError) as exc:
            log.warning("批量任务已停止：%s", exc)
            break
        if row["round"] < len(rounds):
            cfg.random_delay(cfg.WAIT_BETWEEN_CYCLES)
    return done


def _create(single, cfg):
    import applications.zhihu_story.browser_adapter  # noqa: F401 注册浏览器工厂
    from core.llm_route import route_scope
    from core.writing_choice import article_choice, strategy_scope
    from web_drivers import release_owned_browser
    from workflows.zhihu import ZhihuWorkflow

    mixed, strategy = cfg.RANDOM_WRITING_CHANNEL, cfg.WRITING_STRATEGY
    mode = "single" if single else "batch"
    route = cfg.LLM_MODE
    if single:
        target = _ask_int("要成功执行几轮？", 1)
        print(f"  每轮写入一篇知乎草稿，最多尝试 {cfg.story.MAX_TOTAL_ATTEMPTS} 轮")
    else:
        generate, target, rounds = ask_batch_params()
        print(f"  共生成 {generate} 篇，分 {len(rounds)} 轮")
    print("  本次仅保存草稿。公开发布由独立的发布时间安排。")
    input("按 Enter 开始 >> ")
    workflow = ZhihuWorkflow()
    used = set() if mixed else {route}

    @contextmanager
    def article():
        scope = article_choice(strategy, event=f"cli:{mode}") if mixed else nullcontext((strategy, route))
        with scope as (selected, channel):
            used.add(channel)
            log.info("本篇创作 %s / %s", selected, channel)
            try:
                yield
            finally:
                if channel == "web":
                    release_owned_browser(web=True, browser=False)

    if mixed:
        workflow._mixed_story_scope = article
    started = time.monotonic()
    try:
        scope = nullcontext() if mixed else route_scope(route)
        with scope, strategy_scope(strategy):
            done = (_run_single(workflow, target, article, cfg) if single
                    else _run_batch(workflow, rounds, cfg))
    finally:
        release_owned_browser(web="web" in used)
        if "api" in used:
            try:
                from llm_token_tracker import tracker
                tracker.summary()
                tracker.save(run_type=mode)
            except Exception:
                log.warning("未能保存本次用量摘要", exc_info=True)
    log.info("本次确认写入草稿 %d/%d 篇，耗时 %.1f 秒", done, target, time.monotonic() - started)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    # 换装进程不能初始化配置、日志、浏览器和调度器，也不能持有安装目录的文件。
    if "--apply-update" in args:
        from core.updater import run_apply_script
        raise SystemExit(run_apply_script(args))
    _prepare()
    import config
    if "--headless" in args:
        config.set_runtime_browser_headless(True, persist=False)
    if "--web" in args or "--service" in args:
        from webui.server import run
        return run()
    if "--test-api" in args:
        from core.llm_route import allow_explicit_api_probe
        from llm_client import test_api_connection
        with allow_explicit_api_probe():
            test_api_connection()
        return

    from core.version import VERSION
    from llm_client import _valid_api_key
    print(f"AutoQuill v{VERSION}   默认批量  --single 逐篇  --test-api 测试  --web 控制台")
    if (config.RANDOM_WRITING_CHANNEL or config.LLM_MODE == "api") and not _valid_api_key(config.LLM_API_KEY):
        print("API Key 未配置，请先在设置中填写或选择固定网页版通道。")
        return
    if config.RANDOM_WRITING_CHANNEL:
        channel = f"逐篇随机（{config.WEB_DRIVER_NAME} 网页版或付费 API）"
    else:
        channel = "付费 API" if config.LLM_MODE == "api" else f"{config.WEB_DRIVER_NAME} 网页版"
    print(f"  选题 {config.story.QUESTION_SELECT_MODE}　创作策略 {config.WRITING_STRATEGY}　通道 {channel}")
    _create("--single" in args or "-s" in args, config)


if __name__ == "__main__":
    main()
