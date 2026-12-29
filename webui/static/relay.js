/* ============================================================
   relay.js —— 人工接力 / Prompt 工作台前端（v6.8.0）

   设计理念：
     · AutoQuill 完成 0 大模型调用的精准选题与 Prompt 封装；
     · 用户一键复制 Prompt 到 Gemini Pro 等网页模型创作；
     · 粘贴回正文 → 本地瞬间排版与体检 → 一键复制修订指令或写入知乎草稿箱。
   独立文件，不挤占 app.js（复用 app.js 中的 $ / esc / LEFT_MODES）。
   ============================================================ */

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

  async function copyText(text, btn, doneLabel) {
    const val = String(text || "");
    if (!val) return false;
    let ok = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(val);
        ok = true;
      }
    } catch (_) { /* fallback below */ }
    if (!ok) {
      try {
        const ta = document.createElement("textarea");
        ta.value = val;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        ok = document.execCommand("copy");
        document.body.removeChild(ta);
      } catch (_) {
        ok = false;
      }
    }
    if (btn && ok) {
      const orig = btn.textContent;
      btn.textContent = doneLabel || "✓ 已复制";
      setTimeout(function () { btn.textContent = orig; }, 1800);
    }
    return ok;
  }

  function setMsg(id, text, cls) {
    const el = $(id);
    if (!el) return;
    el.textContent = text || "";
    el.className = el.className.replace(/\b(ok|err|warn)\b/g, "").trim()
      + (cls ? " " + cls : "");
  }

  function setSaveFeedback(taskId, text, cls) {
    lastActionFeedback = { taskId: taskId || "", text: text || "", cls: cls || "" };
    setMsg("relaySaveMsg", text, cls);
  }

  function isPendingStatus(st) {
    return st === "prepared" || st === "checked" || st === "saving" || st === "needs_review";
  }

  function filteredTasks() {
    const tasks = (relayData && Array.isArray(relayData.tasks)) ? relayData.tasks : [];
    if (relayFilter === "pending") {
      return tasks.filter(function (t) { return isPendingStatus(t.status); });
    }
    if (relayFilter === "saved") {
      return tasks.filter(function (t) { return t.status === "saved"; });
    }
    return tasks;
  }

  function findTask(id) {
    const tasks = (relayData && Array.isArray(relayData.tasks)) ? relayData.tasks : [];
    return tasks.find(function (t) { return t.id === id; }) || null;
  }

  function applyLocalCardPatch(card) {
    if (!card || !card.id || !relayData || !Array.isArray(relayData.tasks)) return;
    const idx = relayData.tasks.findIndex(function (t) { return t.id === card.id; });
    if (idx >= 0) {
      relayData.tasks[idx] = card;
    } else {
      relayData.tasks.unshift(card);
    }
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
    box.querySelectorAll(".relay-qitem").forEach(function (el) {
      el.addEventListener("click", function () {
        if (el.dataset.id !== selectedTaskId) {
          // 切卡前暂存当前卡未提交草稿，切回时不丢字
          const ta = $("relayStoryInput");
          if (selectedTaskId && ta && storyDirty) {
            draftEdits[selectedTaskId] = {
              text: ta.value,
              baseRevision: lastLoadedRevision,
            };
          }
          selectedTaskId = el.dataset.id;
          lastActionFeedback = { taskId: "", text: "", cls: "" };
          renderQueue();
          renderDetail();
        }
      });
    });
  }

  function updateSaveButtonsForEditor(task) {
    const ta = $("relayStoryInput");
    const btnSave = $("btnRelaySaveDraft");
    const btnForce = $("btnRelayForceSave");
    const badge = $("relayCheckBadge");
    if (!task) return;

    const currentText = ta ? (ta.value || "").trim() : "";
    const isSaving = task.status === "saving"
      || ((relayData && relayData.save_job && relayData.save_job.status === "running"));
    const isSaved = task.status === "saved";
    const chk = task.check_result || null;
    const contentIssues = (chk && chk.content_issues) || [];

    if (!currentText) {
      if (btnSave) {
        btnSave.disabled = true;
        btnSave.textContent = isSaved ? "✓ 已写入知乎草稿箱" : "📤 写入知乎草稿箱";
      }
      if (btnForce) btnForce.hidden = true;
      if (badge && !isSaved) {
        badge.textContent = "正文为空，请先粘贴并体检";
        badge.className = "relay-check-badge";
      }
      return;
    }

    if (storyDirty && !isSaved) {
      if (btnSave) {
        btnSave.disabled = true;
        btnSave.textContent = "请先点「本地排版与体检」";
      }
      if (btnForce) btnForce.hidden = true;
      if (badge) {
        badge.textContent = "正文已修改，需重新体检";
        badge.className = "relay-check-badge warn";
      }
      return;
    }

    if (!chk) {
      if (btnSave) {
        btnSave.disabled = true;
        btnSave.textContent = "📤 写入知乎草稿箱";
      }
      if (btnForce) btnForce.hidden = true;
      return;
    }

    if (btnSave) {
      if (isSaved) {
        btnSave.disabled = true;
        btnSave.textContent = "✓ 已写入知乎草稿箱";
      } else {
        btnSave.disabled = isSaving || relayBusyLocal || !chk.ok;
        btnSave.textContent = isSaving ? "正在写入知乎草稿…" : "📤 写入知乎草稿箱";
      }
    }
    if (btnForce) {
      const showForce = !isSaved && !isSaving && !chk.ok && !!chk.can_force_save && !contentIssues.length;
      btnForce.hidden = !showForce;
      btnForce.disabled = isSaving || relayBusyLocal;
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
        if (cached && typeof cached.text === "string") {
          ta.value = cached.text;
          lastLoadedTaskId = task.id;
          lastLoadedRevision = Number(cached.baseRevision || task.revision || 1);
          storyDirty = true;
        } else {
          ta.value = task.raw_story || task.formatted_story || "";
          lastLoadedTaskId = task.id;
          lastLoadedRevision = Number(task.revision || 1);
          storyDirty = false;
        }
      } else if (revChanged && !storyDirty && document.activeElement !== ta) {
        ta.value = task.raw_story || task.formatted_story || "";
        lastLoadedRevision = Number(task.revision || 1);
      }
      if ($("relayInputChars")) {
        $("relayInputChars").textContent = (ta.value || "").trim().length + " 字";
      }
    }

    const isSaving = task.status === "saving"
      || ((relayData && relayData.save_job && relayData.save_job.status === "running"));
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
    if (!force && document.hidden) return;
    if (relayPollInFlight) return;
    relayPollInFlight = true;
    try {
      const r = await fetch("/api/relay/tasks");
      if (!r.ok) return;
      relayData = await r.json();
      renderJobBanners();
      renderQueue();
      renderDetail();
    } catch (_) { /* ignore transient poll errors */ }
    finally { relayPollInFlight = false; }
  }

  async function startPrepare() {
    const cntEl = $("relayPrepCount");
    const count = Math.max(1, Math.min(3, parseInt((cntEl && cntEl.value) || "1", 10) || 1));
    relayBusyLocal = true;
    setMsg("relayPrepMsg", "正在发起备料任务…", "");
    try {
      const r = await fetch("/api/relay/prepare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ count: count }),
      });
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
      await loadRelay();
    }
  }

  async function toggleRefExcerpt() {
    const task = findTask(selectedTaskId);
    const chk = $("relayIncludeRefExcerpt");
    if (!task || !chk) return;
    const want = !!chk.checked;
    const reqTaskId = task.id;
    const reqRev = Number(task.revision || 1);
    relayBusyLocal = true;
    chk.disabled = true;
    try {
      const r = await fetch("/api/relay/tasks/" + encodeURIComponent(reqTaskId) + "/prompt", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ include_ref_excerpt: want, revision: reqRev }),
      });
      const d = await r.json().catch(function () { return {}; });
      if (!r.ok) {
        chk.checked = !want;
        setSaveFeedback(reqTaskId, d.detail || "切换参考切片失败，请刷新重试", "err");
      } else {
        if (d.task && d.task.revision) lastLoadedRevision = Number(d.task.revision);
        setSaveFeedback(
          reqTaskId,
          want ? "✓ 已在 Prompt 中附带前 200 字高赞开篇语感切片（严禁借情节）"
               : "✓ 已切回纯净无原文 Prompt 模式",
          "ok"
        );
      }
    } catch (_) {
      chk.checked = !want;
      setSaveFeedback(reqTaskId, "网络异常，无法切换参考切片", "err");
    } finally {
      relayBusyLocal = false;
      await loadRelay();
    }
  }

  async function runCheck() {
    const task = findTask(selectedTaskId);
    const ta = $("relayStoryInput");
    if (!task || !ta) return;
    const reqTaskId = task.id;
    const reqRev = lastLoadedRevision > 0 ? lastLoadedRevision : Number(task.revision || 1);
    const submittedText = ta.value || "";
    const raw = submittedText.trim();
    if (!raw) {
      setSaveFeedback(reqTaskId, "请先粘贴模型生成的故事正文", "warn");
      return;
    }
    relayBusyLocal = true;
    setSaveFeedback(reqTaskId, "正在执行本地知乎体排版与体检…", "");
    try {
      const r = await fetch("/api/relay/tasks/" + encodeURIComponent(reqTaskId) + "/check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ story: raw, revision: reqRev }),
      });
      const d = await r.json().catch(function () { return {}; });
      if (!r.ok) {
        setSaveFeedback(reqTaskId, d.detail || "本地体检失败（如卡片在其他标签页已更新请刷新）", "err");
      } else {
        if (d.task) applyLocalCardPatch(d.task);
        const stillSame = (selectedTaskId === reqTaskId && ta && ta.value === submittedText);
        if (stillSame) {
          storyDirty = false;
          delete draftEdits[reqTaskId];
          if (d.task && d.task.revision) {
            lastLoadedRevision = Number(d.task.revision);
          }
        }
        setSaveFeedback(reqTaskId, "本地排版与体检已完成", "ok");
      }
    } catch (_) {
      setSaveFeedback(reqTaskId, "请求失败，请重试", "err");
    } finally {
      relayBusyLocal = false;
      await loadRelay();
    }
  }

  async function runSaveDraft(force) {
    const task = findTask(selectedTaskId);
    const ta = $("relayStoryInput");
    if (!task || !ta) return;
    const reqTaskId = task.id;
    const reqRev = lastLoadedRevision > 0 ? lastLoadedRevision : Number(task.revision || 1);
    const submittedText = ta.value || "";
    const raw = submittedText.trim();
    if (!raw) {
      setSaveFeedback(reqTaskId, "编辑框正文为空，禁止写入旧稿，请先粘贴正文并体检", "warn");
      return;
    }
    if (storyDirty) {
      setSaveFeedback(reqTaskId, "正文已改动，请先点击「✨ 本地排版与体检」确认后再写入草稿", "warn");
      return;
    }
    relayBusyLocal = true;
    setSaveFeedback(reqTaskId, "正在启动写入知乎草稿箱…", "");
    try {
      const payload = { force: !!force, revision: reqRev };
      const r = await fetch("/api/relay/tasks/" + encodeURIComponent(reqTaskId) + "/save-draft", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const d = await r.json().catch(function () { return {}; });
      if (!r.ok) {
        if (d.task) {
          applyLocalCardPatch(d.task);
          if (selectedTaskId === reqTaskId && ta && ta.value === submittedText && d.task.revision) {
            lastLoadedRevision = Number(d.task.revision);
            storyDirty = false;
          }
        }
        setSaveFeedback(reqTaskId, d.detail || "写入草稿启动失败", "err");
      } else if (d.already_saved) {
        if (d.task) applyLocalCardPatch(d.task);
        setSaveFeedback(reqTaskId, "✓ 该任务卡已写入知乎草稿箱（无需重复写入）", "ok");
      } else {
        setSaveFeedback(reqTaskId, "正在后台写入知乎草稿箱并校验服务端指纹…", "ok");
      }
    } catch (_) {
      setSaveFeedback(reqTaskId, "请求失败，请重试", "err");
    } finally {
      relayBusyLocal = false;
      await loadRelay();
    }
  }

  async function discardSelected() {
    const task = findTask(selectedTaskId);
    if (!task) return;
    const reqTaskId = task.id;
    try {
      const r = await fetch("/api/relay/tasks/" + encodeURIComponent(reqTaskId) + "/discard", { method: "POST" });
      const d = await r.json().catch(function () { return {}; });
      if (!r.ok) {
        if (selectedTaskId === reqTaskId) {
          setSaveFeedback(reqTaskId, d.detail || "归档失败", "err");
        }
      } else {
        delete draftEdits[reqTaskId];
        if (selectedTaskId === reqTaskId) {
          storyDirty = false;
          setSaveFeedback(reqTaskId, "任务卡已归档", "ok");
        }
        await loadRelay();
      }
    } catch (_) {
      if (selectedTaskId === reqTaskId) {
        setSaveFeedback(reqTaskId, "网络异常，归档失败", "err");
      }
    }
  }

  async function deleteSelected() {
    const task = findTask(selectedTaskId);
    if (!task) return;
    const reqTaskId = task.id;
    if (!window.confirm("确定删除这张人工接力任务卡吗？（已写入知乎草稿箱的草稿不受影响）")) return;
    try {
      const r = await fetch("/api/relay/tasks/" + encodeURIComponent(reqTaskId), { method: "DELETE" });
      const d = await r.json().catch(function () { return {}; });
      if (!r.ok) {
        if (selectedTaskId === reqTaskId) {
          setSaveFeedback(reqTaskId, d.detail || "删除失败", "err");
        }
      } else {
        delete draftEdits[reqTaskId];
        if (selectedTaskId === reqTaskId) {
          selectedTaskId = "";
          lastLoadedTaskId = "";
          lastLoadedRevision = -1;
          storyDirty = false;
          lastActionFeedback = { taskId: "", text: "", cls: "" };
        }
        await loadRelay();
      }
    } catch (_) {
      if (selectedTaskId === reqTaskId) {
        setSaveFeedback(reqTaskId, "网络异常，删除失败", "err");
      }
    }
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

  function initRelayPanel() {
    if ($("btnRelayPrepare")) {
      $("btnRelayPrepare").addEventListener("click", startPrepare);
    }
    if ($("btnRelayRefresh")) {
      $("btnRelayRefresh").addEventListener("click", loadRelay);
    }
    if ($("relayFilterTabs")) {
      $("relayFilterTabs").querySelectorAll(".chip-btn").forEach(function (btn) {
        btn.addEventListener("click", function () {
          relayFilter = btn.dataset.filter || "pending";
          $("relayFilterTabs").querySelectorAll(".chip-btn").forEach(function (b) {
            b.classList.toggle("sel", b === btn);
          });
          renderQueue();
          renderDetail();
        });
      });
    }
    if ($("btnRelayCopyPrompt")) {
      $("btnRelayCopyPrompt").addEventListener("click", function () {
        const task = findTask(selectedTaskId);
        if (task && task.prompt) {
          copyText(task.prompt, $("btnRelayCopyPrompt"), "✓ 已复制 Prompt（" + task.prompt.length + "字）");
        }
      });
    }
    if ($("relayIncludeRefExcerpt")) {
      $("relayIncludeRefExcerpt").addEventListener("change", toggleRefExcerpt);
    }
    if ($("btnRelayCopyRev")) {
      $("btnRelayCopyRev").addEventListener("click", function () {
        const task = findTask(selectedTaskId);
        if (task && task.revision_prompt) {
          copyText(task.revision_prompt, $("btnRelayCopyRev"), "✓ 已复制修订指令");
        }
      });
    }
    if ($("relayStoryInput")) {
      $("relayStoryInput").addEventListener("input", function (e) {
        storyDirty = true;
        if (selectedTaskId) {
          draftEdits[selectedTaskId] = {
            text: e.target.value || "",
            baseRevision: lastLoadedRevision,
          };
        }
        if ($("relayInputChars")) {
          $("relayInputChars").textContent = (e.target.value || "").trim().length + " 字";
        }
        updateSaveButtonsForEditor(findTask(selectedTaskId));
      });
    }
    if ($("btnRelayClearStory")) {
      $("btnRelayClearStory").addEventListener("click", function () {
        const ta = $("relayStoryInput");
        if (ta) {
          ta.value = "";
          storyDirty = true;
          if (selectedTaskId) {
            draftEdits[selectedTaskId] = {
              text: "",
              baseRevision: lastLoadedRevision,
            };
          }
          if ($("relayInputChars")) $("relayInputChars").textContent = "0 字";
          updateSaveButtonsForEditor(findTask(selectedTaskId));
        }
      });
    }
    if ($("btnRelayCheck")) {
      $("btnRelayCheck").addEventListener("click", runCheck);
    }
    if ($("btnRelaySaveDraft")) {
      $("btnRelaySaveDraft").addEventListener("click", function () { runSaveDraft(false); });
    }
    if ($("btnRelayForceSave")) {
      $("btnRelayForceSave").addEventListener("click", function () { runSaveDraft(true); });
    }
    if ($("btnRelayDiscard")) {
      $("btnRelayDiscard").addEventListener("click", discardSelected);
    }
    if ($("btnRelayDelete")) {
      $("btnRelayDelete").addEventListener("click", deleteSelected);
    }
  }

  /* ---- 接入左侧模式切换：注册「人工接力」独立工作台 ---- */
  (function registerRelayMode() {
    if (typeof LEFT_MODES !== "undefined" && !LEFT_MODES.some(function (m) { return m.id === "relay"; })) {
      LEFT_MODES.push({
        id: "relay",
        name: "人工接力",
        desc: "0 大模型一键备料（精准标签选题 + Prompt）→ 复制给 Gemini 创作 → 贴回自动排版存草稿",
      });
    }
    if (typeof applyLeftMode === "function") {
      const baseApply = applyLeftMode;
      applyLeftMode = function (id) {
        baseApply(id);
        document.body.classList.toggle("relay-mode", id === "relay");
        if (id === "relay") startRelayPoll(); else stopRelayPoll();
      };
    }
    initRelayPanel();
    if (typeof renderLeftMode === "function") {
      renderLeftMode();
    }
  })();
})();
