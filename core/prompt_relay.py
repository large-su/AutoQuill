"""人工接力。浏览器只用于知乎选题与草稿，提示词和正文检查完全在本地完成。"""

from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import threading

from applications.zhihu_story.browser_utils import (
    normalize_question_url, page_needs_login, story_markdown_to_html,
)
from core import evolution, feedback_loop, paths, reference_corpus, story_studio, topic_ledger, topic_selector
from core.llm_route import route_scope
from core.story_text import ensure_story_content, story_content_issues
from core.zhihu_format import format_zhihu_story, zhihu_format_audit
from web_drivers.browser_pool import (
    ProfileBusy, WorkflowCancelled, _check_cancel, cancellation_scope, close_shared_browser,
)


_LOCK = threading.RLock()
_SAVING = set()
PENDING_STATES = frozenset({"prepared", "checked", "saving", "needs_review"})
_MAX_CARDS = 50
_MAX_STORY = 200_000
_CONFLICT = "知乎服务端该问题已存在其他草稿，为避免覆盖人工草稿已自动停止写入"


class RelayConflict(ValueError):
    """卡片状态或版本已变化，需先刷新。"""


class RelayQualityError(ValueError):
    can_force_save = True


def is_zhihu_login_error(exc):
    from applications.zhihu_story.browser_adapter import ZhihuLoginRequired
    return isinstance(exc, ZhihuLoginRequired)


def _rendered_fingerprint(story):
    return evolution.content_fingerprint(story_markdown_to_html(story))


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _path():
    return Path(paths.data("data", "state", "relay_tasks.json"))


def _write(cards):
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(cards, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read():
    try:
        cards = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(cards, list) or not all(isinstance(c, dict) and c.get("id") for c in cards):
        raise ValueError("接力卡片文件格式异常，已保留原文件")
    recovered = False
    for card in cards:
        if card["status"] == "saving" and card["id"] not in _SAVING:
            card.update(status="needs_review", updated_at=_now(),
                        save_note="上次写入中断，重试时会先核对知乎草稿与本地稿件")
            recovered = True
    if recovered:
        _write(cards)
    return cards


def list_relay_tasks():
    with _LOCK:
        return _read()


def _find(cards, task_id):
    for card in cards:
        if card["id"] == task_id:
            return card
    raise KeyError("找不到接力卡片")


def get_relay_task(task_id):
    return _find(list_relay_tasks(), task_id)


def _assert_editable(card, revision=None, *, recheck=False):
    if card["status"] in ("saving", "discarded") or (card["status"] == "saved" and not recheck):
        raise RelayConflict("卡片正在保存、已保存或已放弃，不能修改")
    if revision is not None and card["revision"] != revision:
        raise RelayConflict("卡片已更新，请刷新后重试")


def discard_relay_task(task_id):
    with _LOCK:
        cards = _read()
        card = _find(cards, task_id)
        if card["status"] != "discarded":
            _assert_editable(card)
            card.update(status="discarded", revision=card["revision"] + 1, updated_at=_now())
            _write(cards)
        return card


def delete_relay_task(task_id):
    with _LOCK:
        cards = _read()
        card = _find(cards, task_id)
        if card["status"] == "saving":
            raise RelayConflict("正在保存的接力卡片不能删除")
        cards.remove(card)
        _write(cards)


@contextmanager
def _browser_scope(event, should_stop, *, auto_recommend=False):
    with route_scope(event=event, record=False), cancellation_scope(should_stop):
        try:
            _check_cancel()
            # 注册浏览器工厂只发生在实际浏览器作业中，导入 WebUI 和本地体检均不注册。
            from applications.zhihu_story import browser_adapter  # noqa: F401
            from workflows.zhihu import ZhihuWorkflow
            yield ZhihuWorkflow(auto_recommend=auto_recommend)
        finally:
            close_shared_browser(only_if_owner=True)


def _new_card(wf, title, answer, footer, url, prepared_by, *, include_ref_excerpt=False):
    meta = getattr(wf, "last_topic_meta", None) or {}
    author = wf.author or ""
    likes = meta.get("q_ref_likes")
    eff_likes = likes if likes is not None else footer.get("likes")
    use_excerpt = bool(include_ref_excerpt)
    prompt = story_studio.build_web_single_pass_prompt(
        title, ref_answer=answer, include_ref_excerpt=use_excerpt,
        **story_studio.local_prompt_context(author))
    # 静默沉淀高质量参考回答到本地去重资产库，零额外请求、绝不阻断备料
    reference_corpus.record_zhihu_reference(
        title, answer, url=url, likes=eff_likes, footer=footer)
    now = _now()
    return dict(
        id=f"rel_{datetime.now():%Y%m%d_%H%M%S}_{secrets.token_hex(4)}",
        status="prepared", qid=topic_ledger.canonical_qid(url), question_url=url, title=title,
        topics=meta.get("q_topics") or [], topic_tier=meta.get("q_topic_tier") or "broad",
        track=meta.get("q_track") or "", source=meta.get("q_source_pool") or "",
        decision_mode=meta.get("q_decision_mode") or "", daily_pv=meta.get("q_daily_pv"),
        daily_new_answers=meta.get("q_new_answers"), opportunity_s=meta.get("q_opportunity_s"),
        ref_likes=eff_likes, ref_chars=len(answer),
        author_profile=author, include_ref_excerpt=use_excerpt,
        prompt=prompt, reference_answer=answer, topic_meta=meta,
        raw_story="", formatted_story="", check_result=None, revision_prompt="",
        revision=1, md_path="", save_note="", prepared_by=prepared_by,
        created_at=now, updated_at=now, saved_at="")


def _insert(card):
    with _LOCK:
        cards = _read()
        if any(c["qid"] == card["qid"] and c["status"] != "discarded" for c in cards):
            raise RelayConflict("该问题已有接力卡片")
        cards.insert(0, card)
        for status in ("discarded", "saved"):
            if len(cards) <= _MAX_CARDS:
                break
            for i in range(len(cards) - 1, 0, -1):
                if cards[i]["status"] == status:
                    cards.pop(i)
                    if len(cards) <= _MAX_CARDS:
                        break
        if len(cards) > _MAX_CARDS:
            raise RelayConflict(f"待处理接力卡片已达上限（{_MAX_CARDS} 张），请先归档或处理旧卡片后再备料")
        _write(cards)


def prepare_relay_tasks(count=1, *, prepared_by="manual", should_stop=None, progress=None,
                        include_ref_excerpt=False):
    if type(count) is not int or not 1 <= count <= 3:
        raise ValueError("备料数量必须是 1 至 3 的整数")
    if prepared_by not in ("manual", "automation"):
        raise ValueError("无效的备料来源")
    created, batch_texts = [], []
    error = ""
    with _browser_scope("relay:prepare", should_stop, auto_recommend=True) as wf:
        avoid = set(topic_ledger.load_seen_urls())
        avoid.update(topic_ledger.canonical_qid(url) for url in tuple(avoid))
        for card in list_relay_tasks():
            if card["status"] != "discarded":
                avoid.update((card["qid"], card["question_url"]))
        for index in range(count):
            try:
                _check_cancel()
                if progress:
                    progress(dict(message=f"正在准备第 {index + 1}/{count} 篇", count=index))
                title, answer, footer, url = wf.extract_content(
                    extra_avoid=set(avoid), batch_texts=list(batch_texts))
                _check_cancel()
                url = normalize_question_url(url)
                if not (title or "").strip() or not (answer or "").strip() or not url:
                    raise ValueError("没有提取到完整的问题与参考回答")
                if url in avoid or topic_ledger.canonical_qid(url) in avoid:
                    raise RelayConflict("该问题已有卡片或草稿")
                card = _new_card(
                    wf, title, answer, footer or {}, url, prepared_by,
                    include_ref_excerpt=bool(include_ref_excerpt))
                _insert(card)
                created.append(card)
                avoid.update((url, card["qid"]))
                batch_texts.append(topic_selector.candidate_fingerprint(title, answer))
            except Exception as exc:
                if not created and (isinstance(exc, (WorkflowCancelled, ProfileBusy))
                                    or is_zhihu_login_error(exc)):
                    raise
                error = str(exc) or "接力备料失败"
                break
    return dict(ok=bool(created), created=created, count=len(created), requested=count, error=error)


def rebuild_relay_prompt(task_id, *, include_ref_excerpt=None, expected_revision=None):
    """纯本地重装卡片 Prompt（零浏览器、零大模型），用于即时切换前 200 字参考切片或升级新版提示词。"""
    with _LOCK:
        cards = _read()
        card = _find(cards, task_id)
        _assert_editable(card, revision=expected_revision)
        use_excerpt = (
            bool(card.get("include_ref_excerpt"))
            if include_ref_excerpt is None
            else bool(include_ref_excerpt)
        )
        prompt = story_studio.build_web_single_pass_prompt(
            card["title"],
            ref_answer=card.get("reference_answer") or "",
            include_ref_excerpt=use_excerpt,
            **story_studio.local_prompt_context(card.get("author_profile") or ""),
        )
        card.update(
            include_ref_excerpt=use_excerpt,
            prompt=prompt,
            revision=card["revision"] + 1,
            updated_at=_now(),
        )
        _write(cards)
        return card


def _validate_story(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("请粘贴故事正文")
    if len(raw) > _MAX_STORY:
        raise ValueError("故事正文不能超过 200000 字")


def _evaluate(card, raw):
    _validate_story(raw)
    title = card["title"]
    content = [item["message"] for item in story_content_issues(raw)]
    formatted = format_zhihu_story(raw)
    raw_len = len(raw.strip())
    final = formatted if content else story_studio.rescue_missing_sections(title, formatted, raw_len)
    if not final.strip():
        raise ValueError("格式化后正文为空")
    if final != raw:
        content.extend(i["message"] for i in story_content_issues(final) if i["message"] not in content)
    checks = story_studio.deterministic_studio_check(
        final, title, card["reference_answer"], raw_length=raw_len)
    audit = zhihu_format_audit(final, title)
    hard, soft = checks["hard_issues"], checks["soft_issues"]
    structural = story_studio.structural_issues(soft)
    result = dict(ok=not (hard or structural or content), can_force_save=not content,
                  hard_issues=hard, soft_issues=soft, structural_issues=structural,
                  content_issues=content, chars=len(final.strip()), chapters=audit["chapters"],
                  lead_chars=audit["lead_chars"], rescued_sections=final != formatted)
    prompt = story_studio.build_web_same_session_revision_prompt(title, hard + soft) if hard or soft else ""
    return dict(raw_story=raw, formatted_story=final, check_result=result, revision_prompt=prompt)


def check_relay_story(task_id, raw_story, *, expected_revision=None):
    card = get_relay_task(task_id)
    _assert_editable(card, revision=expected_revision, recheck=True)
    return _check_card(card, raw_story)


def _check_card(card, raw_story):
    # 检查可能耗时。提交时只允许更新同一版本，不能覆盖其他标签页的修改。
    updates = _evaluate(card, raw_story)
    with _LOCK:
        cards = _read()
        current = _find(cards, card["id"])
        if card["status"] == "saved":
            # 允许复检已保存的同稿，但不能让卡片脱离已确认的 MD 和草稿。
            if (current["status"] != "saved" or current["revision"] != card["revision"]
                    or current["formatted_story"] != updates["formatted_story"]):
                raise RelayConflict("已保存卡片只能复检同一篇稿件")
        else:
            _assert_editable(current, card["revision"])
            current["status"] = "checked"
        if current["formatted_story"] != updates["formatted_story"]:
            current.update(md_path="", save_note="")
            current.pop("diversity_recorded", None)
            current.pop("topic_recorded", None)
        current.update(updates, updated_at=_now(), revision=card["revision"] + 1)
        _write(cards)
        return current


def validate_relay_save(task_id, *, raw_story=None, force=False, expected_revision=None):
    """在启动后台线程前给出可操作的错误；领取写入时仍须再次核对版本。"""
    card = get_relay_task(task_id)
    if card["status"] == "saved":
        if raw_story is None or raw_story == card["raw_story"]:
            return card
        _validate_story(raw_story)
        if _rendered_fingerprint(raw_story) == _rendered_fingerprint(card["formatted_story"]):
            return card
        raise RelayConflict("该卡片已保存，不能覆盖已写入的草稿")
    _assert_editable(card, expected_revision)
    retry = card["status"] == "needs_review" and raw_story == card["raw_story"] and card["check_result"]
    if raw_story is not None and not retry:
        card = _check_card(card, raw_story)
    result = card["check_result"]
    if not result or not card["formatted_story"].strip():
        raise ValueError("请先粘贴并检查正文")
    if result["content_issues"]:
        raise ValueError("正文包含非故事内容，不能写入：" + "；".join(result["content_issues"]))
    ensure_story_content(card["formatted_story"])
    if not result["ok"] and force is not True:
        raise RelayQualityError("；".join(result["hard_issues"] + result["structural_issues"])
                                + "。确认后可选择仍写入草稿")
    return card


def _save_update(task_id, **updates):
    with _LOCK:
        cards = _read()
        card = _find(cards, task_id)
        card.update(updates, updated_at=_now())
        _write(cards)
        return card


def _save_manuscript(card, meta):
    """按卡片版本固定稿件路径。即使落盘后尚未回写卡片，重试仍对应同一条生成记录。"""
    task_id, revision = card["id"], card["revision"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", task_id) or type(revision) is not int or revision < 1:
        raise ValueError("接力卡片编号或版本无效")
    story = card["formatted_story"]
    path = Path(paths.data("output", f"story_relay_{task_id}_r{revision}.md"))
    # 兼容升级前已关联的稿件和同稿复检后保留的路径。
    if card["md_path"]:
        previous = Path(card["md_path"])
        if previous.is_file() and previous.read_text(encoding="utf-8") == story:
            path = previous
    if path.exists():
        if path.read_text(encoding="utf-8") != story:
            raise RelayConflict("本地稿件已被修改，已停止写入，请核对稿件")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".md.tmp")
        try:
            tmp.write_text(story, encoding="utf-8")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    md_path = str(path.absolute())
    evolution.record_generation(
        md_path, story, workflow_mode="classic", studio_meta=meta,
        model_chain={"channel": "manual_relay", "workflow": "classic"})
    if card["md_path"] != md_path:
        _save_update(task_id, md_path=md_path)
    return md_path


def _save_confirmed(wf, card, progress):
    from applications.zhihu_story.browser_adapter import LOGIN_EXPIRED_MSG, ZhihuLoginRequired
    from applications.zhihu_story.browser_write import DraftConflict, guarded_draft_text

    task_id, qid = card["id"], card["qid"]
    url, title, story = card["question_url"], card["title"], card["formatted_story"]
    if url != f"https://www.zhihu.com/question/{qid}" or not qid.isdigit():
        raise ValueError("接力卡片的问题链接与编号不一致")
    expected = _rendered_fingerprint(story)
    if not expected:
        raise ValueError("正文缺少可核验的内容")
    if progress:
        progress(dict(message="正在核对知乎草稿", count=0))
    browser = wf._browser()
    browser.open_question(url, force=True)
    wf._require_login(browser)
    if page_needs_login(getattr(browser, "page", None)):
        raise ZhihuLoginRequired(LOGIN_EXPIRED_MSG)
    can_answer, reason = browser.check_answerable()
    existing_html = None
    if not can_answer:
        # 已有未发布草稿时知乎按钮会显示「编辑回答」；先读草稿核对，
        # 同稿走幂等恢复，异稿报冲突，空草稿说明确实已发布过回答。
        if "编辑回答" in (reason or ""):
            existing_html = browser.get_draft_content(qid, raise_on_error=True)
            existing = guarded_draft_text(existing_html)
            if not existing:
                raise RuntimeError(reason or "该问题目前不可回答")
            if evolution.content_fingerprint(existing_html) != expected:
                raise DraftConflict(_CONFLICT)
        else:
            raise RuntimeError(reason or "该问题目前不可回答")
    else:
        existing_html = browser.get_draft_content(qid, raise_on_error=True)
        existing = guarded_draft_text(existing_html)
        if existing and evolution.content_fingerprint(existing_html) != expected:
            raise DraftConflict(_CONFLICT)
    _check_cancel()

    meta = dict(card["check_result"], gate_mode="manual_relay", review_available=False,
                web_sends=0, would_hold_strict=not card["check_result"]["ok"])
    md_path = _save_manuscript(card, meta)

    if not existing:
        if progress:
            progress(dict(message="正在写入知乎草稿", count=0))
        _check_cancel()
        if wf.publish(story, title, url, md_path=md_path, guarded=True) is False:
            raise RuntimeError("知乎未确认草稿写入")
        saved_html = browser.get_draft_content(qid, raise_on_error=True)
        if evolution.content_fingerprint(saved_html) != expected:
            raise RuntimeError("知乎服务端草稿全文与本地稿件不一致，请核对后重试")
    else:
        saved_html = existing_html

    # 相同服务端草稿与新写入共用确认路径。演进记录按 generation_id 和指纹去重。
    linked = evolution.record_draft(url, md_path, title, story_text=story, rendered_html=saved_html)
    if linked is None:
        raise RuntimeError("知乎草稿已确认，演进记录关联失败，请核对本地稿件后重试")
    if not card.get("diversity_recorded"):
        wf._record_diversity(title, story, meta)
        _save_update(task_id, diversity_recorded=True)
    ledger_meta = {**card.get("topic_meta", {}), **topic_ledger.story_meta(story, "classic"),
                   "story_file": md_path, "source": "manual_relay", "session_id": task_id}
    if not card.get("topic_recorded"):
        feedback_loop.record_story_published(url, title, ledger_meta)
        _save_update(task_id, topic_recorded=True)
    saved = _save_update(task_id, status="saved", saved_at=_now(),
                         save_note="已写入知乎草稿箱并校验指纹一致")
    return dict(ok=True, task=saved)


def save_relay_to_draft(task_id, *, raw_story=None, force=False, expected_revision=None,
                        should_stop=None, progress=None):
    card = validate_relay_save(task_id, raw_story=raw_story, force=force,
                               expected_revision=expected_revision)
    if card["status"] == "saved":
        return dict(ok=True, already_saved=True, task=card)
    from applications.zhihu_story.browser_write import DraftConflict

    with _LOCK:
        cards = _read()
        current = _find(cards, task_id)
        _assert_editable(current, card["revision"])
        current.update(status="saving", updated_at=_now(), save_note="")
        _write(cards)
        _SAVING.add(task_id)
    try:
        with _browser_scope("relay:save_draft", should_stop) as wf:
            return _save_confirmed(wf, current, progress)
    except DraftConflict as exc:
        note = str(exc) or _CONFLICT
        task = _save_update(task_id, status="needs_review", save_note=note)
        return dict(ok=False, conflict=True, error=note, task=task)
    except Exception as exc:
        if get_relay_task(task_id)["status"] == "saving":
            _save_update(task_id, status="needs_review", save_note=str(exc) or "写入中断，请核对草稿")
        raise
    finally:
        with _LOCK:
            _SAVING.discard(task_id)

