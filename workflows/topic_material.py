"""将知乎页面的采集结果交给同一个素材判断，保留各入口需要的原始证据。"""

from core import topic_selector


def verify_material(result):
    """兼容多回答和旧首答。以问题页实测标题和标签为准，失败不能回退到推荐卡片猜测。"""
    from config import story
    question = dict(result.get("q") or {})
    question["title"] = result.get("title") or question.get("title") or ""
    question["topics"] = result.get("topics", question.get("topics")) or []
    if not result.get("can_answer"):
        code = "extract_failed" if result.get("extract_failed") else "unanswerable"
        return question, {"verified": False, "reject_reason": f"{code}:{result.get('reason') or ''}"}

    answers = result.get("answers")
    if not isinstance(answers, list) or not answers:
        answers = [result] if (result.get("answer") or "").strip() else []
    check = topic_selector.verify_question_answers(
        question, answers, min_answer_length=story.MIN_ANSWER_LENGTH,
        min_ref_chars=int(story.TOPIC_RADAR_MIN_REF_CHARS or 1200), min_likes=story.MATERIAL_MIN_LIKES,
        likes_gate_enabled=story.ENABLE_MATERIAL_LIKES_GATE,
        unknown_likes_policy=story.MATERIAL_UNKNOWN_LIKES_POLICY,
        story_filter_enabled=story.ENABLE_STORY_FILTER,
        require_story_tag=bool(story.TOPIC_REQUIRE_STORY_TAG),
        allow_verified_broad=bool(story.TOPIC_BROAD_STORY_EVIDENCE_ENABLE))
    return question, check


def candidate_log(question, result, check, wave):
    """日志只收录判定字段，保留旧版统计口径，不写原文。"""
    q = question
    entry = {
        "qid": q.get("qid") or topic_selector.canonical_qid(q.get("href")),
        "wave": wave, "title": q["title"][:80],
        "source": q.get("source") or q.get("radar_source") or "",
        "topics": q["topics"], "topic_tier": None,
        "expand_state": "unknown", "is_paid_yanxuan": False,
        "daily_pv": q.get("daily_pv"), "daily_new_answers": topic_selector.daily_new_answers(q),
        "opportunity_s": q.get("opportunity_s"), "verified": check["verified"],
        "reject_reason": "", "selected": False,
    }
    if not check["verified"]:
        entry["reject_reason"] = check.get("reject_reason") or "verify_failed"
    if not result.get("can_answer"):
        return entry
    answers = result.get("answers") or [result]
    evidence = check.get("verification") or next((a for a in answers if isinstance(a, dict)), {})
    entry.update(
        topics=check.get("topics", q["topics"]), topic_tier=check.get("topic_tier", "broad"),
        topics_missing=check.get("topics_missing", not q["topics"]),
        expand_state=evidence.get("expand_state") or "unknown",
        is_paid_yanxuan=evidence.get("is_paid_yanxuan") is True,
        has_fiction_disclaimer=evidence.get("has_fiction_disclaimer") is True)
    if check["verified"]:
        entry.update(likes=evidence.get("best_answer_likes"), age_days=evidence.get("best_answer_age_days"))
        for key in ("newest_answer_age_days", "recent_30d_story_count", "verified_story_count", "inspected_count"):
            entry[key] = evidence.get(key)
    else:
        entry["inspected_count"] = check.get("inspected_count", 0)
    return entry


def remember_authors(check):
    from config import story
    if story.ENABLE_STORY_FILTER:
        for answer in check.get("qualified_answers") or ():
            footer = answer.get("footer") or {}
            if footer.get("author_url"):
                topic_selector.record_verified_story_author(
                    footer["author_url"], author_name=footer.get("author_name") or "", likes=answer.get("likes"))
