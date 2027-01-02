// 人工接力工作台。手改中的正文按任务卡缓存，并保留开始编辑时的版本号。
(function () {
  "use strict";

  const STATUS_TEXT = {
    prepared: "待创作",
    checked: "已体检",
    saving: "写入中",
    saved: "已存草稿",
    needs_review: "待复核",
    discarded: "已归档",
  };

  const SOURCE_TEXT = {
    radar: "热题雷达",
    recommend_dom: "创作中心推荐",
    author_pool: "故事作者池",
    batch_dom: "批量推荐",
  };

  const SAFE_ZHIHU_Q_RE = /^https:\/\/(?:www\.)?zhihu\.com\/question\/\d+(?:\/)?$/i;

  let relayData = null;
  let relayFilter = "pending";
  let selectedTaskId = "";
  let relayPollTimer = null;
  let storyDirty = false;
  let lastLoadedTaskId = "";
  let lastLoadedRevision = -1;
  let relayBusyLocal = false;
  let relayPollInFlight = false;
  let relayRequest = 0;
  let lastRelayQueueSig = "";
  let lastActionFeedback = { taskId: "", text: "", cls: "" };
  const draftEdits = Object.create(null);

  function safeQuestionHref(url) {
    const raw = String(url || "").trim();
    return SAFE_ZHIHU_Q_RE.test(raw) ? raw : "#";
  }

  function fmtNum(v) {
    if (v === null || v === undefined || v === "") return "-";
    const n = Number(v);
    if (!Number.isFinite(n)) return "-";
    if (n >= 10000) return (n / 10000).toFixed(n >= 100000 ? 0 : 1).replace(/\.0$/, "") + "万";
    return String(Math.round(n));
  }

  function fmtTime(iso) {
    if (!iso) return "-";
    const s = String(iso);
    return s.length >= 16 ? s.slice(5, 16).replace("T", " ") : s;
  }

  function setMsg(id, text, cls) {
    const el = $(id);
    if (!el) return;
    el.textContent = text || "";
    el.className = el.className.replace(/\b(ok|err|warn)\b/g, "").trim()
      + (cls ? " " + cls : "");
  }

  function setSaveFeedback(taskId, text, cls) {
    if (taskId !== selectedTaskId) return;
    lastActionFeedback = { taskId: taskId || "", text: text || "", cls: cls || "" };
    setMsg("relaySaveMsg", text, cls);
  }

  const taskPath = id => "/api/relay/tasks/" + encodeURIComponent(id);
  const tasks = () => Array.isArray(relayData?.tasks) ? relayData.tasks : [];
  const findTask = id => tasks().find(task => task.id === id);
  const isSavingTask = task => task.status === "saving" || relayData?.save_job?.status === "running";

  function filteredTasks() {
    const all = tasks();
    if (relayFilter === "pending") {
      return all.filter(task => ["prepared", "checked", "saving", "needs_review"].includes(task.status));
    }
    return relayFilter === "saved" ? all.filter(task => task.status === "saved") : all;
  }

  function applyLocalCardPatch(card) {
    if (!card?.id || !relayData) return;
    const index = tasks().findIndex(task => task.id === card.id);
    if (index >= 0) relayData.tasks[index] = card;
    else relayData.tasks = [card, ...tasks()];
  }

  function renderJobBanners() {
    const prep = (relayData && relayData.prepare_job) || {};
    const save = (relayData && relayData.save_job) || {};
    const prepRunning = prep.status === "running";
    const saveRunning = save.status === "running";

    const btnPrep = $("btnRelayPrepare");
    if (btnPrep) btnPrep.disabled = prepRunning || saveRunning || relayBusyLocal;
    const progWrap = $("relayPrepProgress");
    if (progWrap) progWrap.hidden = !prepRunning;
    if (prepRunning && $("relayPrepText")) {
      $("relayPrepText").textContent = prep.progress || ("正在备料（已完成 " + (prep.count || 0) + "/" + (prep.target || 1) + "）…");
    }

    if (prep.status === "error" && prep.error) {
      setMsg("relayPrepMsg", prep.need_login
        ? ("知乎登录态已失效：" + prep.error + "（请点右上角「设置」→「登录知乎」）")
        : prep.error, "err");
    } else if (prep.status === "done" && prep.progress) {
      setMsg("relayPrepMsg", prep.progress, "ok");
    }

    const banner = $("relayGlobalNotice");
    if (banner) {
      if (save.status === "error" && save.error) {
        banner.hidden = false;
        banner.className = "relay-banner " + (save.conflict ? "warn" : "err");
        banner.textContent = save.need_login
          ? ("写入草稿需要重新登录知乎：" + save.error)
          : save.error;
      } else if (save.status === "running") {
        banner.hidden = false;
        banner.className = "relay-banner";
        banner.textContent = save.progress || "正在写入知乎草稿箱并校验服务端指纹…";
      } else if (relayData && relayData.drafts_snapshot_stale) {
        banner.hidden = false;
        banner.className = "relay-banner";
        banner.textContent = "新稿已写入知乎草稿箱（可切到「草稿箱素材」刷新查看，或由自动化「发布草稿」按排班自动发布）。";
      } else {
        banner.hidden = true;
      }
    }
  }

  function renderQueue() {
    const summary = (relayData && relayData.summary) || { total: 0, pending: 0, saved: 0 };
    if ($("relayCntPending")) $("relayCntPending").textContent = String(summary.pending || 0);
    if ($("relayCntSaved")) $("relayCntSaved").textContent = String(summary.saved || 0);
    if ($("relayCntAll")) $("relayCntAll").textContent = String(summary.total || 0);
    if ($("relayPillPending")) $("relayPillPending").textContent = "待创作 · " + (summary.pending || 0);
    if ($("relayPillSaved")) $("relayPillSaved").textContent = "已存草稿 · " + (summary.saved || 0);
    if (window.AutoQuillShell) window.AutoQuillShell.updateRelayBadge(summary.pending || 0);

    const list = filteredTasks();
    // 若当前选中卡片仍在未提交编辑状态但从列表消失，不静默替换编辑框内容
    if (!selectedTaskId) {
      selectedTaskId = list.length ? list[0].id : "";
    } else if (!findTask(selectedTaskId)) {
      if (!storyDirty) {
        selectedTaskId = list.length ? list[0].id : "";
      }
    }
    const box = $("relayQueueList");
    if (!box) return;
    const queueSig = JSON.stringify([relayFilter, selectedTaskId, list.map((t) => [t.id, t.status, t.revision, t.title])]);
    if (queueSig === lastRelayQueueSig && box.childNodes.length) return;
    lastRelayQueueSig = queueSig;
    if (!list.length) {
      const tip = relayFilter === "pending"
        ? "暂无待写任务卡，点上方「一键备料」自动选好高流量故事题"
        : (relayFilter === "saved" ? "暂无已写入草稿的任务卡" : "暂无任务卡");
      box.innerHTML = '<div class="empty-note">' + esc(tip) + "</div>";
      return;
    }

    let html = "";
    list.forEach(function (t) {
      const sel = t.id === selectedTaskId ? " sel" : "";
      const tier = t.topic_tier === "story" ? "story" : "broad";
      const tierLabel = tier === "story" ? "A档故事标签" : "B档泛标签";
      const topics = (t.topics || []).slice(0, 4).map(function (tag) {
        return '<span class="relay-topic-pill">' + esc(tag) + "</span>";
      }).join("");
      const pvText = t.daily_pv ? ("日增 " + fmtNum(t.daily_pv)) : (t.ref_likes ? ("参考 " + fmtNum(t.ref_likes) + "赞") : "");
      html += '<div class="relay-qitem' + sel + '" data-id="' + esc(t.id) + '">'
        + '<div class="relay-qitem-top">'
        + '<span class="relay-status-tag ' + esc(t.status) + '">' + esc(STATUS_TEXT[t.status] || t.status) + "</span>"
        + '<span class="relay-tier-tag ' + tier + '">' + tierLabel + "</span>"
        + '<span style="margin-left:auto;font-size:10.5px;color:var(--muted)">' + esc(fmtTime(t.created_at)) + "</span>"
        + "</div>"
        + '<div class="relay-qitem-title">' + esc(t.title || "(无标题)") + "</div>"
        + (topics ? '<div class="relay-topic-pills">' + topics + "</div>" : "")
        + '<div class="relay-qitem-meta">'
        + (t.track ? "<span>" + esc(t.track) + "</span>" : "")
        + (pvText ? "<span>" + esc(pvText) + "</span>" : "")
        + (t.opportunity_s ? "<span>机会分 " + esc(fmtNum(t.opportunity_s)) + "</span>" : "")
        + "</div></div>";
    });
    box.innerHTML = html;
  }

  function updateSaveButtonsForEditor(task) {
    if (!task) return;
    const save = $("btnRelaySaveDraft");
    const force = $("btnRelayForceSave");
    const badge = $("relayCheckBadge");
    const checked = task.check_result;
    const saved = task.status === "saved";
    const saving = isSavingTask(task);
    const empty = !$("relayStoryInput").value.trim();
    const changed = !saved && !empty && storyDirty;
    const ready = !empty && !changed && !saved && !!checked;

    save.disabled = !ready || !checked.ok || saving || relayBusyLocal;
    if (saved) save.textContent = "✓ 已写入知乎草稿箱";
    else if (changed) save.textContent = "请先点「本地排版与体检」";
    else save.textContent = ready && saving ? "正在写入知乎草稿…" : "📤 写入知乎草稿箱";

    force.hidden = !ready || saving || checked.ok || !checked.can_force_save || !!checked.content_issues?.length;
    force.disabled = saving || relayBusyLocal;
    if (!saved && (empty || changed)) {
      badge.textContent = empty ? "正文为空，请先粘贴并体检" : "正文已修改，需重新体检";
      badge.className = "relay-check-badge" + (changed ? " warn" : "");
    }
  }

  function renderDetail() {
    const task = findTask(selectedTaskId);
    const emptyEl = $("relayEmptyState");
    const wsEl = $("relayWorkspace");
    if (!task) {
      if (storyDirty && selectedTaskId) {
        // 卡片意外消失但用户正在编辑：保留当前工作区编辑框不丢正文，并提示
        setMsg("relaySaveMsg", "⚠ 当前卡片已不在队列中，编辑框内容已为你保留，请先复制备份", "warn");
        return;
      }
      if (emptyEl) emptyEl.hidden = false;
      if (wsEl) wsEl.hidden = true;
      return;
    }
    if (emptyEl) emptyEl.hidden = true;
    if (wsEl) wsEl.hidden = false;

    const stTag = $("relayDetailStatus");
    if (stTag) {
      stTag.textContent = STATUS_TEXT[task.status] || task.status;
      stTag.className = "relay-status-tag " + task.status;
    }
    const titleEl = $("relayDetailTitle");
    if (titleEl) {
      titleEl.textContent = task.title || "(无标题)";
      titleEl.href = safeQuestionHref(task.question_url);
    }

    const topicsBox = $("relayDetailTopics");
    if (topicsBox) {
      const tier = task.topic_tier === "story" ? "story" : "broad";
      const tierHtml = '<span class="relay-tier-tag ' + tier + '">'
        + (tier === "story" ? "A档 · 明确故事标签" : "B档 · 泛标签故事实证") + "</span>";
      const pills = (task.topics || []).map(function (tg) {
        return '<span class="relay-topic-pill">' + esc(tg) + "</span>";
      }).join("");
      topicsBox.innerHTML = tierHtml + (pills || '<span class="relay-step-meta">（页内未抓到话题胶囊，已由正文叙事故事实证通过）</span>');
    }

    const metricsBox = $("relayDetailMetrics");
    if (metricsBox) {
      const parts = [];
      if (task.track) parts.push("赛道：" + task.track);
      if (task.source) parts.push("来源：" + (SOURCE_TEXT[task.source] || task.source));
      if (task.daily_pv) parts.push("日增阅读：" + fmtNum(task.daily_pv));
      if (task.daily_new_answers !== null && task.daily_new_answers !== undefined) {
        parts.push("日增回答：" + task.daily_new_answers);
      }
      if (task.opportunity_s) parts.push("机会分 S：" + fmtNum(task.opportunity_s));
      if (task.ref_likes) parts.push("参考赞同：" + fmtNum(task.ref_likes));
      if (task.author_profile) parts.push("文风：" + task.author_profile);
      metricsBox.innerHTML = parts.map(function (p) { return "<span>" + esc(p) + "</span>"; }).join("");
    }

    const promptText = task.prompt || "";
    if ($("relayPromptChars")) $("relayPromptChars").textContent = promptText.length + " 字";
    if ($("relayPromptBody")) $("relayPromptBody").textContent = promptText;
    const excerptChk = $("relayIncludeRefExcerpt");
    if (excerptChk) {
      excerptChk.checked = !!task.include_ref_excerpt;
      excerptChk.disabled = task.status === "saving" || task.status === "saved"
        || task.status === "discarded" || relayBusyLocal || !task.ref_chars;
    }

    // 严格维护本地编辑版本号（lastLoadedRevision）：绝不用轮询新版本号静默覆盖未提交编辑的基准版本
    const ta = $("relayStoryInput");
    const taskChanged = (task.id !== lastLoadedTaskId);
    const revChanged = (Number(task.revision || 0) !== lastLoadedRevision);
    if (ta) {
      if (taskChanged) {
        const cached = draftEdits[task.id];
        storyDirty = !!cached;
        ta.value = cached ? cached.text : (task.raw_story || task.formatted_story || "");
        lastLoadedTaskId = task.id;
        lastLoadedRevision = Number(cached?.baseRevision || task.revision || 1);
      } else if (revChanged && !storyDirty && document.activeElement !== ta) {
        ta.value = task.raw_story || task.formatted_story || "";
        lastLoadedRevision = Number(task.revision || 1);
      }
      if ($("relayInputChars")) {
        $("relayInputChars").textContent = (ta.value || "").trim().length + " 字";
      }
    }

    const isSaving = isSavingTask(task);
    const isSaved = task.status === "saved";

    if ($("btnRelayDiscard")) {
      $("btnRelayDiscard").disabled = isSaving || isSaved || task.status === "discarded";
    }
    if ($("btnRelayDelete")) $("btnRelayDelete").disabled = isSaving;
    if ($("btnRelayCheck")) $("btnRelayCheck").disabled = isSaving || isSaved || relayBusyLocal;
    if ($("btnRelayClearStory")) $("btnRelayClearStory").disabled = isSaving || isSaved;

    // Step 3: 体检与存草稿
    const chk = task.check_result || null;
    const badge = $("relayCheckBadge");
    const summaryEl = $("relayCheckSummary");
    const issuesEl = $("relayIssuesWrap");
    const revBox = $("relayRevBox");
    const previewDet = $("relayPreviewDetails");

    if (!chk) {
      if (badge) { badge.textContent = "待粘贴体检"; badge.className = "relay-check-badge"; }
      if (summaryEl) summaryEl.innerHTML = "";
      if (issuesEl) issuesEl.hidden = true;
      if (revBox) revBox.hidden = true;
      if (previewDet) previewDet.hidden = true;
    } else {
      const contentIssues = chk.content_issues || [];
      const hardIssues = chk.hard_issues || [];
      const structIssues = chk.structural_issues || [];
      const softIssues = chk.soft_issues || [];
      if (badge) {
        if (chk.ok) {
          badge.textContent = "✓ 体检通过";
          badge.className = "relay-check-badge ok";
        } else if (contentIssues.length) {
          badge.textContent = "✗ 含内容污染，禁止写入";
          badge.className = "relay-check-badge err";
        } else {
          badge.textContent = "⚠ 有待优化项";
          badge.className = "relay-check-badge warn";
        }
      }
      if (summaryEl) {
        const chips = [
          '<span class="chip acc">字数 ' + (chk.chars || 0) + "</span>",
          '<span class="chip acc">分节 ' + (chk.chapters || 0) + " 节</span>",
          '<span class="chip">导语 ' + (chk.lead_chars || 0) + " 字</span>",
        ];
        if (chk.rescued_sections) {
          chips.push('<span class="chip ok">已自动补齐纯数字分节</span>');
        }
        summaryEl.innerHTML = chips.join("");
      }

      const allHard = contentIssues.concat(hardIssues, structIssues).filter(function (v, idx, arr) {
        return v && arr.indexOf(v) === idx;
      });
      const onlySoft = softIssues.filter(function (v) { return allHard.indexOf(v) < 0; });
      if (issuesEl) {
        if (allHard.length || onlySoft.length) {
          issuesEl.hidden = false;
          let ih = "";
          allHard.forEach(function (m) {
            ih += '<div class="relay-issue-item hard">• [硬门禁] ' + esc(m) + "</div>";
          });
          onlySoft.forEach(function (m) {
            ih += '<div class="relay-issue-item soft">• [建议优化] ' + esc(m) + "</div>";
          });
          issuesEl.innerHTML = ih;
        } else {
          issuesEl.hidden = true;
        }
      }

      if (revBox) {
        const revText = task.revision_prompt || "";
        revBox.hidden = !revText;
        if (revText && $("relayRevBody")) $("relayRevBody").textContent = revText;
      }

      if (previewDet) {
        const fmt = task.formatted_story || "";
        previewDet.hidden = !fmt;
        if (fmt && $("relayPreviewBody")) $("relayPreviewBody").textContent = fmt;
      }
    }

    updateSaveButtonsForEditor(task);

    if (isSaved) {
      const note = task.save_note || ("已于 " + fmtTime(task.saved_at) + " 写入知乎草稿箱");
      const extra = task.md_path ? ("（留档：" + String(task.md_path).split(/[\\/]/).pop() + "）") : "";
      setMsg("relaySaveMsg", "✓ " + note + extra, "ok");
    } else if (task.status === "needs_review" && task.save_note) {
      setMsg("relaySaveMsg", "⚠ " + task.save_note, "warn");
    } else if (lastActionFeedback.taskId === task.id && lastActionFeedback.text) {
      setMsg("relaySaveMsg", lastActionFeedback.text, lastActionFeedback.cls);
    } else if (!isSaving) {
      setMsg("relaySaveMsg", "", "");
    }
  }

  async function loadRelay(force) {
    if (relayBusyLocal || (!force && (document.hidden || relayPollInFlight))) return;
    const request = ++relayRequest;
    relayPollInFlight = true;
    try {
      const result = await getJson("/api/relay/tasks");
      if (request !== relayRequest || relayBusyLocal) return;
      relayData = result;
      renderJobBanners();
      renderQueue();
      renderDetail();
    } catch (_) { /* 下次轮询重试 */ }
    finally { if (request === relayRequest) relayPollInFlight = false; }
  }

  async function startPrepare() {
    if (relayBusyLocal) return;
    const cntEl = $("relayPrepCount");
    const count = Math.max(1, Math.min(3, parseInt((cntEl && cntEl.value) || "1", 10) || 1));
    relayBusyLocal = true;
    setMsg("relayPrepMsg", "正在发起备料任务…", "");
    try {
      const r = await sendJson("/api/relay/prepare", { count });
      const d = await r.json().catch(function () { return {}; });
      if (!r.ok) {
        setMsg("relayPrepMsg", d.detail || "备料启动失败（请确认浏览器空闲）", "err");
      } else {
        setMsg("relayPrepMsg", "已开始备料（0 大模型调用），完成后任务卡将自动出现在下方队列…", "ok");
      }
    } catch (_) {
      setMsg("relayPrepMsg", "网络异常，无法启动备料", "err");
    } finally {
      relayBusyLocal = false;
      await loadRelay(true);
    }
  }

  // 操作捕获发起时的卡片。请求期间可以继续编辑、切卡，返回时只更新匹配的内容。
  async function changeTask(action) {
    const task = findTask(selectedTaskId);
    if (!task || relayBusyLocal) return;
    relayBusyLocal = true;
    try {
      await action(task);
    } catch (error) {
      setSaveFeedback(task.id, error.message || "请求失败，请重试", "err");
    } finally {
      relayBusyLocal = false;
      await loadRelay(true);
    }
  }

  async function toggleRefExcerpt(task) {
    const checkbox = $("relayIncludeRefExcerpt");
    const want = checkbox.checked;
    checkbox.disabled = true;
    const r = await sendJson(taskPath(task.id) + "/prompt", {
      include_ref_excerpt: want, revision: Number(task.revision || 1),
    });
    const result = await r.json().catch(() => ({}));
    if (selectedTaskId !== task.id) return;
    if (!r.ok) {
      checkbox.checked = !want;
      throw new Error(result.detail || "切换参考切片失败，请刷新重试");
    }
    if (result.task?.revision) lastLoadedRevision = Number(result.task.revision);
    setSaveFeedback(task.id, want
      ? "✓ 已在 Prompt 中附带前 200 字高赞开篇语感切片（严禁借情节）"
      : "✓ 已切回纯净无原文 Prompt 模式", "ok");
  }

  function submitStory(action, force = false) {
    const id = selectedTaskId;
    const input = $("relayStoryInput");
    const submitted = input.value;
    const story = submitted.trim();
    const check = action === "check";
    if (!story) {
      setSaveFeedback(id, check ? "请先粘贴模型生成的故事正文" : "编辑框正文为空，禁止写入旧稿，请先粘贴正文并体检", "warn");
      return;
    }
    if (!check && storyDirty) {
      setSaveFeedback(id, "正文已改动，请先点击「✨ 本地排版与体检」确认后再写入草稿", "warn");
      return;
    }
    return changeTask(async task => {
      const revision = lastLoadedRevision > 0 ? lastLoadedRevision : Number(task.revision || 1);
      setSaveFeedback(id, check ? "正在执行本地知乎体排版与体检…" : "正在启动写入知乎草稿箱…", "");
      const payload = check ? { story, revision } : { force, revision };
      const r = await sendJson(taskPath(id) + "/" + action, payload);
      const result = await r.json().catch(() => ({}));
      if ((check && r.ok) || (!check && (!r.ok || result.already_saved))) {
        applyLocalCardPatch(result.task);
        if (selectedTaskId === id && input.value === submitted && (check || result.task?.revision)) {
          storyDirty = false;
          delete draftEdits[id];
          if (result.task?.revision) lastLoadedRevision = Number(result.task.revision);
        }
      }
      if (!r.ok) throw new Error(result.detail || (check
        ? "本地体检失败（如卡片在其他标签页已更新请刷新）" : "写入草稿启动失败"));
      const message = result.already_saved
        ? "✓ 该任务卡已写入知乎草稿箱（无需重复写入）" : "正在后台写入知乎草稿箱并校验服务端指纹…";
      setSaveFeedback(id, check ? "本地排版与体检已完成" : message, "ok");
    });
  }

  function removeSelected(permanent) {
    if (permanent && !window.confirm("确定删除这张人工接力任务卡吗？（已写入知乎草稿箱的草稿不受影响）")) return;
    return changeTask(async ({ id }) => {
      const path = taskPath(id);
      const r = await (permanent
        ? fetch(path, { method: "DELETE" }) : fetch(path + "/discard", { method: "POST" }));
      if (!r.ok) {
        const result = await r.json().catch(() => ({}));
        throw new Error(result.detail || (permanent ? "删除失败" : "归档失败"));
      }
      delete draftEdits[id];
      if (selectedTaskId !== id) return;
      storyDirty = false;
      if (permanent) {
        selectedTaskId = lastLoadedTaskId = "";
        lastLoadedRevision = -1;
        lastActionFeedback = {};
      } else {
        setSaveFeedback(id, "任务卡已归档", "ok");
      }
    });
  }

  function startRelayPoll() {
    loadRelay(true);
    if (!relayPollTimer) {
      relayPollTimer = setInterval(() => loadRelay(false), 4000);
    }
  }

  function stopRelayPoll() {
    if (relayPollTimer) {
      clearInterval(relayPollTimer);
      relayPollTimer = null;
    }
  }

  function storyEdited() {
    const text = $("relayStoryInput").value;
    storyDirty = true;
    if (selectedTaskId) draftEdits[selectedTaskId] = { text, baseRevision: lastLoadedRevision };
    $("relayInputChars").textContent = text.trim().length + " 字";
    updateSaveButtonsForEditor(findTask(selectedTaskId));
  }

  function initRelayPanel() {
    onClick("btnRelayPrepare", startPrepare);
    onClick("btnRelayRefresh", () => loadRelay(true));
    onClick("relayFilterTabs", event => {
      const button = event.target.closest(".chip-btn");
      if (!button) return;
      relayFilter = button.dataset.filter || "pending";
      event.currentTarget.querySelectorAll(".chip-btn").forEach(b => b.classList.toggle("sel", b === button));
      renderQueue();
      renderDetail();
    });
    onClick("relayQueueList", event => {
      const card = event.target.closest(".relay-qitem");
      if (!card || card.dataset.id === selectedTaskId) return;
      selectedTaskId = card.dataset.id;
      lastActionFeedback = {};
      renderQueue();
      renderDetail();
    });
    onClick("btnRelayCopyPrompt", event => {
      const prompt = findTask(selectedTaskId)?.prompt;
      if (prompt) copyText(prompt, event.currentTarget, "✓ 已复制 Prompt（" + prompt.length + "字）");
    });
    onClick("btnRelayCopyRev", event => {
      copyText(findTask(selectedTaskId)?.revision_prompt, event.currentTarget, "✓ 已复制修订指令");
    });
    $("relayIncludeRefExcerpt").addEventListener("change", () => changeTask(toggleRefExcerpt));
    $("relayStoryInput").addEventListener("input", storyEdited);
    onClick("btnRelayClearStory", () => {
      $("relayStoryInput").value = "";
      storyEdited();
    });
    onClick("btnRelayCheck", () => submitStory("check"));
    onClick("btnRelaySaveDraft", () => submitStory("save-draft"));
    onClick("btnRelayForceSave", () => submitStory("save-draft", true));
    onClick("btnRelayDiscard", () => removeSelected(false));
    onClick("btnRelayDelete", () => removeSelected(true));
  }

  initRelayPanel();
  window.AutoQuillRelay = { start: startRelayPoll, stop: stopRelayPoll };
})();
