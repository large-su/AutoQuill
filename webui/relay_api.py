"""HTTP boundary for the local Prompt Relay workbench.

The expensive operations are always moved to a worker thread.  The pure check
endpoint remains synchronous so the editor can render its result immediately.
"""

from __future__ import annotations

import threading
from datetime import datetime

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from workflows import prompt_relay as relay
from workflows.browser_tasks import (
    _RELAY_PREPARE, _RELAY_SAVE, release_browser_task, try_acquire_browser_task,
)

router = APIRouter()


class _PrepareBody(BaseModel):
    count: int = 1
    include_ref_excerpt: bool = False

    @field_validator("count", mode="before")
    @classmethod
    def validate_count(cls, value):
        if type(value) is not int or not 1 <= value <= 3:
            raise HTTPException(400, "一次只能准备 1 至 3 张卡片")
        return value

    @field_validator("include_ref_excerpt", mode="before")
    @classmethod
    def validate_include_ref_excerpt(cls, value):
        if type(value) is not bool:
            raise HTTPException(400, "参考开篇切片开关必须是布尔值")
        return value


class _StoryBody(BaseModel):
    revision: int | None = None

    @field_validator("revision", mode="before")
    @classmethod
    def validate_revision(cls, value):
        if value is not None and (type(value) is not int or value < 1):
            raise HTTPException(400, "卡片版本无效")
        return value


class _CheckBody(_StoryBody):
    story: str = ""


class _PromptBody(_StoryBody):
    include_ref_excerpt: bool = False

    @field_validator("include_ref_excerpt", mode="before")
    @classmethod
    def validate_include_ref_excerpt(cls, value):
        if type(value) is not bool:
            raise HTTPException(400, "参考开篇切片开关必须是布尔值")
        return value


class _SaveBody(_StoryBody):
    story: str | None = None
    force: bool = False

    @field_validator("force", mode="before")
    @classmethod
    def validate_force(cls, value):
        if type(value) is not bool:
            raise HTTPException(400, "请明确是否强制保存")
        return value


def _public(card):
    """The list is for a local UI, but long reference prose need not be polled."""
    result = dict(card or {})
    if "reference_answer" in result:
        result["reference_answer"] = ""
    return result


def _job(state):
    return dict(state)


def _status_summary(tasks):
    return {
        "total": len(tasks),
        "pending": sum(1 for task in tasks if task.get("status") in relay.PENDING_STATES),
        "saved": sum(1 for task in tasks if task.get("status") == "saved"),
        "discarded": sum(1 for task in tasks if task.get("status") == "discarded"),
    }


def _snapshot_is_stale(tasks):
    try:
        from workflows.creator import drafts

        def parse(value):
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()

        saved_times = [parse(card["saved_at"]) for card in tasks if card.get("saved_at")]
        if not saved_times:
            return False
        snapshot_at = (drafts.load() or {}).get("generated_at")
        if not snapshot_at:
            return True
        return parse(snapshot_at) < max(saved_times)
    except Exception:
        return True


def _as_http(exc, *, task_id=None):
    if isinstance(exc, KeyError):
        raise HTTPException(404, "未找到该人工接力卡片") from exc
    if isinstance(exc, relay.RelayConflict):
        raise HTTPException(409, str(exc)) from exc
    can_force = bool(getattr(exc, "can_force_save", False))
    detail = {"detail": str(exc), "can_force_save": can_force}
    # Checking supplied text increments the revision before a quality hold.  Send
    # that card back with the error so the editor can offer force-save against
    # the fresh revision instead of issuing a stale second request.
    if task_id and can_force:
        try:
            detail["task"] = _public(relay.get_relay_task(task_id))
        except KeyError:
            pass
    if can_force:
        return JSONResponse(status_code=400, content=detail)
    raise HTTPException(400, str(exc)) from exc


@router.get("/api/relay/tasks")
def api_relay_tasks():
    tasks = relay.list_relay_tasks()
    return {"tasks": [_public(task) for task in tasks], "summary": _status_summary(tasks),
            "prepare_job": _job(_RELAY_PREPARE), "save_job": _job(_RELAY_SAVE),
            "drafts_snapshot_stale": _snapshot_is_stale(tasks)}


@router.post("/api/relay/prepare")
def api_relay_prepare(body: _PrepareBody):
    ok, detail = try_acquire_browser_task(
        _RELAY_PREPARE, initial_updates={"target": body.count, "count": 0, "progress": "准备中…"})
    if not ok:
        raise HTTPException(409, detail)

    def progress(data):
        _RELAY_PREPARE.update(progress=str((data or {}).get("message") or ""),
                              count=int((data or {}).get("count") or _RELAY_PREPARE["count"]))

    def work():
        try:
            result = relay.prepare_relay_tasks(
                body.count, prepared_by="manual", progress=progress,
                include_ref_excerpt=body.include_ref_excerpt)
            created = result.get("created") or []
            release_browser_task(_RELAY_PREPARE, status="done" if result.get("ok") else "error",
                                 updates={"count": len(created), "progress": result.get("error") or "完成",
                                          "error": result.get("error") or ""})
        except Exception as exc:  # noqa: BLE001
            release_browser_task(_RELAY_PREPARE, status="error", updates={
                "error": str(exc), "progress": "", "need_login": relay.is_zhihu_login_error(exc)})

    try:
        threading.Thread(target=work, daemon=True, name="relay-prepare").start()
    except Exception as exc:  # noqa: BLE001
        release_browser_task(_RELAY_PREPARE, status="error", updates={"error": str(exc)})
        raise HTTPException(500, "无法启动人工接力备料任务") from exc
    return {"ok": True, "started": True, "target": body.count, "prepare_job": _job(_RELAY_PREPARE)}


@router.post("/api/relay/tasks/{task_id}/prompt")
def api_relay_rebuild_prompt(task_id: str, body: _PromptBody):
    try:
        task = relay.rebuild_relay_prompt(
            task_id,
            include_ref_excerpt=body.include_ref_excerpt,
            expected_revision=body.revision,
        )
    except Exception as exc:  # noqa: BLE001
        return _as_http(exc, task_id=task_id)
    return {"ok": True, "task": _public(task)}


@router.post("/api/relay/tasks/{task_id}/check")
def api_relay_check(task_id: str, body: _CheckBody):
    try:
        task = relay.check_relay_story(task_id, body.story, expected_revision=body.revision)
    except Exception as exc:  # noqa: BLE001
        return _as_http(exc, task_id=task_id)
    return {"ok": True, "task": _public(task)}


@router.post("/api/relay/tasks/{task_id}/save-draft")
def api_relay_save(task_id: str, body: _SaveBody):
    try:
        task = relay.validate_relay_save(task_id, raw_story=body.story, force=body.force,
                                         expected_revision=body.revision)
    except Exception as exc:  # noqa: BLE001
        return _as_http(exc, task_id=task_id)
    if task.get("status") == "saved":
        return {"ok": True, "already_saved": True, "task": _public(task)}
    ok, detail = try_acquire_browser_task(
        _RELAY_SAVE, initial_updates={"task_id": task_id, "target": 1, "count": 0,
                                       "progress": "准备写入知乎草稿…"})
    if not ok:
        raise HTTPException(409, detail)

    def progress(data):
        _RELAY_SAVE.update(progress=str((data or {}).get("message") or ""),
                           count=int((data or {}).get("count") or _RELAY_SAVE["count"]))

    def work():
        try:
            result = relay.save_relay_to_draft(
                task_id, raw_story=None, force=body.force,
                expected_revision=task.get("revision"), progress=progress)
            saved = bool(result.get("ok"))
            release_browser_task(
                _RELAY_SAVE, status="done" if saved else "error",
                updates={"count": 1 if saved else 0, "progress": result.get("error") or ("完成" if saved else ""),
                         "error": result.get("error") or "", "conflict": bool(result.get("conflict"))})
        except Exception as exc:  # noqa: BLE001
            release_browser_task(_RELAY_SAVE, status="error", updates={
                "error": str(exc), "progress": "", "need_login": relay.is_zhihu_login_error(exc)})

    try:
        threading.Thread(target=work, daemon=True, name="relay-save").start()
    except Exception as exc:  # noqa: BLE001
        release_browser_task(_RELAY_SAVE, status="error", updates={"error": str(exc)})
        raise HTTPException(500, "无法启动人工接力写草稿任务") from exc
    return {"ok": True, "started": True, "task_id": task_id, "save_job": _job(_RELAY_SAVE)}


@router.post("/api/relay/tasks/{task_id}/discard")
def api_relay_discard(task_id: str):
    try:
        return {"ok": True, "task": _public(relay.discard_relay_task(task_id))}
    except Exception as exc:  # noqa: BLE001
        return _as_http(exc)


@router.delete("/api/relay/tasks/{task_id}")
def api_relay_delete(task_id: str):
    try:
        relay.delete_relay_task(task_id)
    except Exception as exc:  # noqa: BLE001
        return _as_http(exc)
    return {"ok": True, "deleted": task_id}
