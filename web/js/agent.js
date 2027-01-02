/* Side Agent stream & boot: SSE consumer, prompt dispatch, drop zone & startup initialization. */
function renderAgentQueueBar() {
  const bar = $("agentQueueBar");
  if (!bar) return;
  const q = String(agentState.queuedPrompt || "").trim();
  if (!q) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  bar.hidden = false;
  bar.innerHTML = `
    <span class="agent-queue-tag">已排队</span>
    <span class="agent-queue-text" title="${esc(q)}">${esc(q)}</span>
    <button type="button" class="agent-queue-btn" data-queue-now="1" title="立刻中止当前回复并改发此指令">立即改发</button>
    <button type="button" class="agent-queue-cancel" data-queue-cancel="1" title="取消排队指令" aria-label="取消排队指令"><svg class="i"><use href="#i-x"/></svg></button>`;
  bar.querySelector("[data-queue-now]")?.addEventListener("click", async () => {
    const nextQ = String(agentState.queuedPrompt || "").trim();
    agentState.queuedPrompt = "";
    renderAgentQueueBar();
    if (!nextQ) return;
    const clickEpoch = agentState.sessionEpoch || 0;
    if (agentState.streaming) await stopAgentStream();
    setTimeout(() => {
      if ((agentState.sessionEpoch || 0) !== clickEpoch) return;
      sendAgentPrompt(nextQ);
    }, 40);
  });
  bar.querySelector("[data-queue-cancel]")?.addEventListener("click", () => {
    agentState.queuedPrompt = "";
    renderAgentQueueBar();
  });
}
window.renderAgentQueueBar = renderAgentQueueBar;

function _attachStepDetailDrawer(stepEl, detailText) {
  if (!stepEl || !detailText) return;
  let pre = stepEl.querySelector(".agent-step-detail-pre");
  if (!pre) {
    pre = document.createElement("pre");
    pre.className = "agent-step-detail-pre";
    pre.hidden = true;
    stepEl.appendChild(pre);
  }
  pre.textContent = pre.textContent ? `${pre.textContent}\n\n${detailText}` : detailText;
  stepEl.classList.add("has-detail");
  const headBtn = stepEl.querySelector(".agent-step-head-btn");
  if (headBtn && !headBtn.querySelector(".agent-step-caret")) {
    const caret = document.createElement("span");
    caret.className = "agent-step-caret";
    caret.textContent = "▸";
    caret.setAttribute("aria-hidden", "true");
    headBtn.appendChild(caret);
  }
  if (headBtn && !headBtn.dataset.boundDetail) {
    headBtn.dataset.boundDetail = "1";
    headBtn.onclick = () => {
      const nextOpen = pre.hidden;
      pre.hidden = !nextOpen;
      stepEl.classList.toggle("is-expanded", nextOpen);
    };
  }
}

function parseAgentSSEFrame(rawFrame) {
  const lines = String(rawFrame || "").split("\n");
  const dataLines = [];
  for (const rawLine of lines) {
    if (!rawLine || rawLine.startsWith(":")) continue;
    if (rawLine.startsWith("data:")) {
      dataLines.push(rawLine.slice(5).replace(/^ /, ""));
    }
  }
  if (!dataLines.length) return null;
  const payloadStr = dataLines.join("\n").trim();
  if (!payloadStr || payloadStr === "[DONE]") return null;
  try {
    return JSON.parse(payloadStr);
  } catch (_) {
    return null;
  }
}
window.parseAgentSSEFrame = parseAgentSSEFrame;

async function consumeAgentSSE(path, payload, botContainer, opts = {}) {
  const startEpoch = agentState.sessionEpoch || 0;
  const isStaleEpoch = () => (agentState.sessionEpoch || 0) !== startEpoch;
  if (agentState.turnAiPids) agentState.turnAiPids.clear();
  setAgentStreaming(true);
  const ctrl = new AbortController();
  agentState.abortCtrl = ctrl;
  let aborted = false;
  let awaitingConfirm = false;
  let receivedDone = false;
  let hasError = false;
  let confirmed = false;
  let committed = false;
  let errorCode = "";

  let reasoningEl = null;
  let reasoningStartMs = 0;
  let textEl = null;
  let rawTextBuf = "";
  const markdownSegments = botContainer._rawMarkdown ? [botContainer._rawMarkdown] : [];
  let segIdx = -1;
  let hasVisibleOutput = false;
  const turnStartMs = performance.now();
  const stepEls = new Map();

  const sealReasoningTimer = ({ collapse = false, reset = false } = {}) => {
    if (reasoningEl && reasoningStartMs && !reasoningEl.dataset.timed) {
      reasoningEl.dataset.timed = "1";
      const sec = Math.max(0.1, (performance.now() - reasoningStartMs) / 1000).toFixed(1);
      const sum = reasoningEl.querySelector("summary");
      if (sum) sum.textContent = `思考过程 · ${sec}s`;
    }
    if (collapse && reasoningEl) reasoningEl.open = false;
    if (reset) {
      reasoningEl = null;
      reasoningStartMs = 0;
    }
  };

  const resetTextSegment = () => {
    textEl = null;
    rawTextBuf = "";
    segIdx = -1;
  };

  const ensureTextEl = () => {
    if (!textEl) {
      textEl = document.createElement("div");
      textEl.className = "agent-bot-text";
      botContainer.appendChild(textEl);
      markdownSegments.push("");
      segIdx = markdownSegments.length - 1;
    }
    return textEl;
  };

  try {
    const res = await authedFetch(path, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
      signal: ctrl.signal,
    });
    if (isStaleEpoch()) {
      aborted = true;
      try { await res.body?.cancel?.(); } catch (_) {}
      return { ok: false, aborted: true, hasError: false, receivedDone: false, confirmed: false, committed: false, errorCode: "" };
    }
    if (!res.ok) {
      let msg = `请求失败 (${res.status})`;
      try {
        const j = await res.json();
        msg = j?.error?.message || msg;
        if (j?.error?.code) errorCode = String(j.error.code);
      } catch (_) {}
      const reqErr = new Error(msg);
      reqErr.code = errorCode;
      throw reqErr;
    }
    const contentType = String(res.headers?.get?.("content-type") || "").toLowerCase();
    if (contentType.includes("application/json")) {
      const j = await res.json().catch(() => null);
      const msg = j?.error?.message || "服务端返回了非流式响应";
      if (j?.error?.code) errorCode = String(j.error.code);
      const jsonErr = new Error(msg);
      jsonErr.code = errorCode;
      throw jsonErr;
    }
    if (!res.body || typeof res.body.getReader !== "function") {
      throw new Error("当前浏览器环境不支持流式响应读取");
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";

    const processFrame = (rawFrame) => {
      if (isStaleEpoch()) return;
      const ev = parseAgentSSEFrame(rawFrame);
      if (!ev || typeof ev !== "object") return;

      if (ev.type === "session") {
        agentState.sessionId = ev.session_id || agentState.sessionId;
        if (ev.title) {
          agentState.title = ev.title;
          syncAgentModeUI();
        }
      } else if (ev.type === "reasoning") {
        hasVisibleOutput = true;
        committed = true;
        if (!reasoningStartMs) reasoningStartMs = performance.now();
        if (!reasoningEl) {
          reasoningEl = document.createElement("details");
          reasoningEl.className = "agent-reasoning";
          reasoningEl.open = true;
          reasoningEl.innerHTML = `<summary>思考中…</summary><pre></pre>`;
          botContainer.appendChild(reasoningEl);
        }
        const preEl = reasoningEl.querySelector("pre");
        if (preEl) {
          const nextTxt = (preEl.textContent || "") + (ev.delta || "");
          preEl.textContent = nextTxt.length > 32000
            ? `…(前序思考内容已折叠以防内存溢出)\n${nextTxt.slice(-28000)}`
            : nextTxt;
        }
        resetTextSegment();
      } else if (ev.type === "text") {
        hasVisibleOutput = true;
        committed = true;
        sealReasoningTimer({ collapse: true, reset: true });
        rawTextBuf += ev.delta || "";
        const targetTextEl = ensureTextEl();
        if (segIdx >= 0) {
          markdownSegments[segIdx] = rawTextBuf;
          botContainer._rawMarkdown = markdownSegments.filter(Boolean).join("\n\n");
        }
        targetTextEl.innerHTML = renderAgentMarkdown(rawTextBuf);
      } else if (ev.type === "step_start") {
        hasVisibleOutput = true;
        committed = true;
        sealReasoningTimer({ collapse: true, reset: true });
        resetTextSegment();
        markAiStepStart(ev.call_id, ev.tool, ev.profile, ev.profiles, ev.title || "");
        const step = document.createElement("div");
        step.className = "agent-step";
        const rNum = Number(ev.round);
        const rMax = Number(ev.max_rounds);
        const roundBadge = rNum > 0
          ? `<span class="agent-step-round">${rMax > 0 ? `R${rNum}/${rMax}` : `R${rNum}`}</span>`
          : "";
        step.innerHTML = `
          <span class="agent-step-ico"><svg class="agent-spin-svg" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-opacity="0.18" stroke-width="1.8"/><path d="M8 2a6 6 0 0 1 6 6" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg></span>
          <div class="agent-step-body">
            <button type="button" class="agent-step-head-btn">
              ${roundBadge}
              <strong>${esc(ev.title || ev.tool)}</strong>
              ${ev.detail ? `<small>${esc(ev.detail)}</small>` : `<small>执行中…</small>`}
            </button>
          </div>`;
        if (ev.args_preview && typeof ev.args_preview === "object" && Object.keys(ev.args_preview).length) {
          try {
            _attachStepDetailDrawer(step, `参数:\n${JSON.stringify(ev.args_preview, null, 2)}`);
          } catch (_) {}
        }
        botContainer.appendChild(step);
        stepEls.set(ev.call_id, step);
      } else if (ev.type === "step_done") {
        hasVisibleOutput = true;
        committed = true;
        markAiStepDone(ev.call_id);
        const step = stepEls.get(ev.call_id);
        stepEls.delete(ev.call_id);
        if (step) {
          step.classList.add(ev.ok ? "ok" : "err");
          step.querySelector(".agent-step-ico").innerHTML = agentStepIcon(ev.ok ? "ok" : "err");
          const sub = step.querySelector("small");
          if (sub) sub.textContent = agentStepSummary(ev);
          if (!ev.ok && ev.error_detail) {
            _attachStepDetailDrawer(step, `错误详情:\n${String(ev.error_detail)}`);
          }
        }
        if (ev.tool === "stop_profile" && ev.profile?.id) {
          if (typeof stopProfileAiActing === "function") stopProfileAiActing(ev.profile.id);
          teardownMonitorStream(ev.profile.id);
        }
        if (Array.isArray(ev.window_frames) && ev.window_frames.length) {
          for (const wf of ev.window_frames) {
            if (wf.preview_image) upsertMonitorFrame(wf.profile, wf.preview_image);
          }
          if (ev.window_frames.length > 1) {
            agentState.userChoseSingle = false;
            agentState.monitorGrid = true;
            renderAgentMonitor();
          }
        } else if (ev.preview_image) {
          upsertMonitorFrame(ev.profile, ev.preview_image);
        }
        if (ev.cursors && typeof ev.cursors === "object") {
          for (const [cpid, cmsg] of Object.entries(ev.cursors)) {
            if (cmsg) _handleAiCursorPacket(cpid, { ...cmsg, replay: true });
          }
        }
        if (ev.card) {
          botContainer.appendChild(renderStructuredCard(ev.card));
        }
        if ((ev.tool === "schedule_calendar_post" || ev.tool === "manage_calendar_post") && ev.ok) {
          if (typeof window.loadSocialCalendar === "function") {
            window.loadSocialCalendar();
          }
          if (ev.tool === "schedule_calendar_post") {
            const calJump = document.createElement("button");
            calJump.type = "button";
            calJump.className = "btn small";
            calJump.style.marginTop = "6px";
            calJump.textContent = "前往定时发帖日历查看";
            calJump.onclick = () => {
              if (!document.getElementById("page-social-calendar")) {
                toast("请先在「扩展中心 → 工作台插件」启用社媒运营工作台", true);
                return;
              }
              if (typeof window.setWorkspaceMode === "function") window.setWorkspaceMode("social", false);
              go("social-calendar");
            };
            botContainer.appendChild(calJump);
          }
        }
        if (ev.tool === "check_proxy_purity" && ev.ok && typeof refreshProxies === "function") {
          refreshProxies().catch(() => {});
        }
        if (ev.tool === "ai_window_manage" && ev.ok) {
          if (typeof window.loadAiWebHub === "function") window.loadAiWebHub();
          refresh({ silent: true }).catch(() => {});
        }
        if ((ev.tool === "create_recurring_schedule" || ev.tool === "manage_schedule") && ev.ok && typeof loadSchedules === "function") {
          loadSchedules().catch(() => {});
        }
        if (["create_profile", "launch_profile", "batch_launch_profiles", "batch_dispatch_windows", "stop_profile", "assign_profile_proxy", "warmup_profile"].includes(ev.tool)) {
          refresh({ silent: true }).catch(() => {});
        }
      } else if (ev.type === "confirm_required") {
        hasVisibleOutput = true;
        committed = true;
        awaitingConfirm = true;
        sealReasoningTimer({ collapse: true, reset: true });
        resetTextSegment();
        const gateProfs = Array.isArray(ev.profiles) && ev.profiles.length ? ev.profiles : (ev.profile ? [ev.profile] : []);
        if (ev.confirm_kind === "takeover") {
          agentState.pausedForTakeoverPid = gateProfs[0]?.id || "";
          agentState.awaitingConfirmPids.clear();
        } else {
          agentState.awaitingConfirmPids = new Set(gateProfs.map((p) => p?.id).filter(Boolean));
        }
        if (Array.isArray(ev.window_frames) && ev.window_frames.length) {
          for (const wf of ev.window_frames) {
            if (wf.preview_image) upsertMonitorFrame(wf.profile, wf.preview_image);
          }
        } else {
          for (const gp of gateProfs) {
            if (gp?.id && gp.status === "running" && !agentState.windowFrames.has(gp.id)) {
              upsertMonitorFrame(gp, "");
            }
          }
        }
        if (ev.cursors && typeof ev.cursors === "object") {
          for (const [cpid, cmsg] of Object.entries(ev.cursors)) {
            if (cmsg) _handleAiCursorPacket(cpid, { ...cmsg, replay: true });
          }
        }
        syncAgentMonitorChrome();
        botContainer.appendChild(buildInteractiveConfirmCard(ev, botContainer));
      } else if (ev.type === "confirm_resolved") {
        confirmed = true;
        committed = true;
        const prevTakeoverPid = agentState.pausedForTakeoverPid;
        agentState.awaitingConfirmPids.clear();
        agentState.pendingTakeover = null;
        agentState.pausedForTakeoverPid = "";
        syncAgentMonitorChrome();
        if (prevTakeoverPid && typeof window._syncLiveStageAiAura === "function") {
          window._syncLiveStageAiAura(prevTakeoverPid, 0);
        }
        if (typeof opts?.onConfirmResolved === "function") {
          try { opts.onConfirmResolved(ev); } catch (_) {}
        }
      } else if (ev.type === "context_usage" && ev.context_usage) {
        agentState.contextUsage = ev.context_usage;
        if (typeof renderAgentContextRing === "function") renderAgentContextRing();
        if (typeof window._syncAgentContextPop === "function") window._syncAgentContextPop();
      } else if (ev.type === "done") {
        receivedDone = true;
        if (!hasError) committed = true;
        if (ev.awaiting_confirm) awaitingConfirm = true;
      } else if (ev.type === "notice") {
        hasVisibleOutput = true;
        committed = true;
        sealReasoningTimer({ collapse: true, reset: true });
        resetTextSegment();
        botContainer.appendChild(renderAgentNoticeEl(ev));
      } else if (ev.type === "error") {
        hasVisibleOutput = true;
        hasError = true;
        if (ev.code) errorCode = String(ev.code);
        const errBox = document.createElement("div");
        errBox.className = "agent-bot-err";
        errBox.textContent = ev.message || "发生错误";
        if (ev.code === "NO_API_KEY") {
          const cfgBtn = document.createElement("button");
          cfgBtn.type = "button";
          cfgBtn.className = "btn small";
          cfgBtn.style.marginLeft = "8px";
          cfgBtn.textContent = "前往设置配置";
          cfgBtn.onclick = () => {
            go("settings");
            window.openSettingsSection?.("ai");
            setTimeout(() => window.openAiProviderEditor?.(agentState.provider), 80);
          };
          errBox.appendChild(cfgBtn);
        }
        botContainer.appendChild(errBox);
      }
      scrollAgentBottom();
    };

    while (true) {
      const { value, done } = await reader.read();
      if (isStaleEpoch()) {
        aborted = true;
        try { await reader.cancel(); } catch (_) {}
        break;
      }
      if (done) break;
      buf = (buf + decoder.decode(value, { stream: true })).replace(/\r\n/g, "\n");
      let sepIdx;
      while ((sepIdx = buf.indexOf("\n\n")) !== -1) {
        const frame = buf.slice(0, sepIdx);
        buf = buf.slice(sepIdx + 2);
        processFrame(frame);
        if (isStaleEpoch()) break;
      }
      if (isStaleEpoch()) {
        aborted = true;
        try { await reader.cancel(); } catch (_) {}
        break;
      }
    }
    if (!isStaleEpoch()) {
      const tail = (buf + decoder.decode()).replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
      if (tail) {
        for (const part of tail.split("\n\n")) {
          processFrame(part);
        }
      }
    }
    if (!aborted && !isStaleEpoch() && !hasVisibleOutput) {
      hasError = true;
      const errBox = document.createElement("div");
      errBox.className = "agent-bot-err";
      errBox.textContent = "模型未返回任何内容，请检查接口地址（Base URL）、API Key 或所选模型兼容性。";
      botContainer.appendChild(errBox);
    } else if (!aborted && !isStaleEpoch() && !receivedDone && !hasError) {
      hasError = true;
      const errBox = document.createElement("div");
      errBox.className = "agent-bot-err";
      errBox.textContent = "连接已意外中断，本轮响应未完整结束。";
      botContainer.appendChild(errBox);
    }
  } catch (err) {
    if (err?.name === "AbortError" || isStaleEpoch()) {
      aborted = true;
    } else {
      hasError = true;
      if (err?.code && !errorCode) errorCode = String(err.code);
      const errBox = document.createElement("div");
      errBox.className = "agent-bot-err";
      errBox.textContent = err?.message || "发生错误";
      botContainer.appendChild(errBox);
    }
  } finally {
    sealReasoningTimer({ collapse: false, reset: true });
    for (const [, step] of stepEls) {
      if (!step.classList.contains("ok") && !step.classList.contains("err")) {
        step.classList.add("err");
        const ico = step.querySelector(".agent-step-ico");
        if (ico) ico.innerHTML = agentStepIcon("err");
        const sub = step.querySelector("small");
        if (sub && (!sub.textContent || sub.textContent === "执行中…")) sub.textContent = "已中断";
      }
    }
    if (!aborted && !isStaleEpoch() && hasVisibleOutput && !awaitingConfirm) {
      attachAgentBotMeta(botContainer, {
        durationMs: performance.now() - turnStartMs,
        model: agentState.modelLabel || agentState.model,
        ts: new Date().toISOString(),
      });
    }
    if (!awaitingConfirm && !agentState.pendingTakeover && agentState.pausedForTakeoverPid && !isStaleEpoch()) {
      const staleTakeoverPid = agentState.pausedForTakeoverPid;
      agentState.pausedForTakeoverPid = "";
      syncAgentMonitorChrome();
      if (typeof window._syncLiveStageAiAura === "function") {
        window._syncLiveStageAiAura(staleTakeoverPid, 0);
      }
    }
    if (agentState.abortCtrl === ctrl) {
      agentState.abortCtrl = null;
      setAgentStreaming(false);
      clearAllAiActing(aborted ? 0 : 650);
      if (!aborted && !awaitingConfirm && !hasError && receivedDone && !isStaleEpoch() && agentState.queuedPrompt) {
        const nextQueued = String(agentState.queuedPrompt).trim();
        agentState.queuedPrompt = "";
        renderAgentQueueBar();
        if (nextQueued) {
          setTimeout(() => {
            if ((agentState.sessionEpoch || 0) !== startEpoch) return;
            sendAgentPrompt(nextQueued);
          }, 60);
        }
      }
    }
    if (!isStaleEpoch()) scrollAgentBottom();
  }
  return {
    ok: !hasError && receivedDone && !aborted,
    aborted,
    hasError,
    receivedDone,
    confirmed,
    committed,
    errorCode,
  };
}

function syncAgentComposerInputState() {
  const inp = $("agentInput");
  const box = $("agentComposerBox");
  if (!inp || !box) return;
  const hasPayload = Boolean(
    inp.value.trim() || agentState.attachedMedia.length || agentState.attachedEndpoints.length
  );
  box.classList.toggle("has-text", hasPayload);
  if (typeof syncComposerActionButtons === "function") syncComposerActionButtons();
  if (!CSS.supports("field-sizing", "content")) {
    inp.style.height = "auto";
    inp.style.height = Math.min(152, Math.max(46, inp.scrollHeight)) + "px";
  }
}

async function sendAgentPrompt(customText, turnOpts = null) {
  if (voiceState.recording) stopVoiceDictation();
  let text = (typeof customText === "string" ? customText : $("agentInput").value).trim();
  if (agentState.streaming) {
    if (!text) return;
    agentState.queuedPrompt = text;
    if (typeof customText !== "string") {
      $("agentInput").value = "";
      syncAgentComposerInputState();
    }
    renderAgentQueueBar();
    toast("已排队，当前轮次完成后自动发送");
    return;
  }
  const sentPinned = Array.isArray(turnOpts?.pinned) ? [...turnOpts.pinned] : [...agentState.pinnedIds];
  const sentEndpoints = Array.isArray(turnOpts?.endpoints) ? [...turnOpts.endpoints] : [...agentState.attachedEndpoints];
  const sentMedia = Array.isArray(turnOpts?.media) ? [...turnOpts.media] : [...agentState.attachedMedia];
  if (!text && sentMedia.length) {
    const hasImg = sentMedia.some((m) => m.kind === "image");
    text = hasImg
      ? "请查看并分析附带的图片内容"
      : `请帮我把附带的 ${sentMedia.length} 个素材排入定时发帖日历`;
  } else if (!text && sentEndpoints.length) {
    text = `请帮我调用已拖入的采集接口（${sentEndpoints.map((e) => e.title || e.endpoint).join("、")}）并整理结果`;
  }
  if (!text) return;
  if (typeof customText !== "string") {
    $("agentInput").value = "";
    syncAgentComposerInputState();
  }
  if (!turnOpts && (sentEndpoints.length || sentMedia.length)) {
    agentState.attachedEndpoints = [];
    agentState.attachedMedia = [];
    renderPinnedWindowChips();
  }
  agentState.awaitingConfirmPids.clear();
  agentState.pendingTakeover = null;
  agentState.pausedForTakeoverPid = "";
  syncAgentMonitorChrome();
  // Supersede any unresolved confirmation cards so stale Cmd/Ctrl+Enter listeners never fire.
  document.querySelectorAll("#agentTimeline .agent-confirm-card").forEach((c) => {
    if (!c.dataset.resolved) {
      c.dataset.superseded = "1";
      c.querySelectorAll("button, input, textarea").forEach((el) => { el.disabled = true; });
    }
  });
  $("agentWelcome").hidden = true;

  const timeline = $("agentTimeline");
  const uTurn = buildAgentUserTurnEl({
    text,
    pinned: sentPinned,
    endpoints: sentEndpoints,
    media: sentMedia,
    ts: new Date().toISOString(),
  });
  timeline.appendChild(uTurn);
  if (!agentState.title || agentState.title === "新对话") {
    agentState.title = text.replace(/\s+/g, " ").slice(0, 22);
  }
  syncAgentModeUI();

  const botBox = document.createElement("div");
  botBox.className = "agent-msg-bot";
  timeline.appendChild(botBox);
  scrollAgentBottom();

  const streamRes = await consumeAgentSSE("/agent/chat", {
    message: text,
    session_id: agentState.sessionId,
    mode: agentState.mode,
    input_mode: agentState.inputMode,
    model: `${agentState.provider}::${agentState.model}`,
    max_tool_rounds: agentState.maxToolRounds,
    reasoning_effort: agentState.reasoningEffort,
    pinned_profile_ids: sentPinned,
    attached_endpoints: sentEndpoints,
    attached_media: sentMedia,
    workspace: localStorage.getItem("moltskin.ws_mode") || "base",
  }, botBox);
  if (streamRes && !streamRes.committed) {
    uTurn.dataset.uncommitted = "1";
  }
}

async function rewindAgentToUserTurn(userTurnEl, { resend = false } = {}) {
  const timeline = $("agentTimeline");
  if (!timeline || !userTurnEl) return;
  const allUserTurns = [...timeline.querySelectorAll(":scope > .agent-turn-user")];
  const rawIdx = allUserTurns.indexOf(userTurnEl);
  if (rawIdx < 0) return;
  const committedTurns = allUserTurns.filter((el) => el.dataset.uncommitted !== "1");
  let backendTurnIdx = -1;
  if (userTurnEl.dataset.uncommitted !== "1") {
    backendTurnIdx = committedTurns.indexOf(userTurnEl);
  } else {
    const firstCommittedAfter = allUserTurns.slice(rawIdx + 1).find((el) => el.dataset.uncommitted !== "1");
    if (firstCommittedAfter) backendTurnIdx = committedTurns.indexOf(firstCommittedAfter);
  }
  const payload = userTurnEl._turnPayload || {
    text: (userTurnEl.querySelector(".agent-msg-user-text")?.textContent || "").trim(),
    pinned: [],
    endpoints: [],
    media: [],
  };

  if (typeof clearPendingSessionUI === "function") clearPendingSessionUI({ bumpEpoch: true });
  if (agentState.streaming) {
    await stopAgentStream();
  }
  if (agentState.sessionId && backendTurnIdx >= 0) {
    try {
      await api("/agent/rewind", {
        method: "POST",
        body: JSON.stringify({ session_id: agentState.sessionId, turn_index: backendTurnIdx }),
      });
    } catch (err) {
      toast(err.message || "回退对话失败", true);
      return;
    }
  }

  let cursor = userTurnEl;
  while (cursor) {
    const next = cursor.nextSibling;
    cursor.remove();
    cursor = next;
  }

  const hasRemaining = Boolean(timeline.children.length);
  $("agentWelcome").hidden = hasRemaining;
  if (!hasRemaining) {
    agentState.title = "新对话";
  }
  syncAgentModeUI();

  if (resend) {
    await sendAgentPrompt(payload.text, payload);
    return;
  }

  const inp = $("agentInput");
  if (Array.isArray(payload.pinned) && payload.pinned.length) {
    agentState.pinnedIds = [...new Set(payload.pinned)];
  }
  if (Array.isArray(payload.endpoints) && payload.endpoints.length) {
    agentState.attachedEndpoints = [...payload.endpoints];
  }
  if (Array.isArray(payload.media) && payload.media.length) {
    agentState.attachedMedia = [...payload.media];
  }
  renderPinnedWindowChips();
  if (inp) {
    inp.value = payload.text || "";
    syncAgentComposerInputState();
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
  }
}

/* ---------------- 对话时间轴交互（复制 / 回退重编 / 重新生成 / 点击 #序号 启窗） ---------------- */
$("agentTimeline")?.addEventListener("click", async (e) => {
  const userBtn = e.target.closest("[data-user-act]");
  if (userBtn) {
    const turnEl = userBtn.closest(".agent-turn-user");
    if (!turnEl) return;
    const act = userBtn.dataset.userAct;
    if (act === "copy") {
      const txt = turnEl._turnPayload?.text ?? (turnEl.querySelector(".agent-msg-user-text")?.textContent || "");
      try {
        await navigator.clipboard.writeText(txt);
        flashAgentTurnBtn(userBtn);
      } catch (_) {
        toast("复制失败，请手动选中复制", true);
      }
      return;
    }
    if (act === "rewind") {
      await rewindAgentToUserTurn(turnEl, { resend: false });
      return;
    }
  }

  const botBtn = e.target.closest("[data-bot-act]");
  if (botBtn) {
    const botEl = botBtn.closest(".agent-msg-bot");
    if (!botEl) return;
    const act = botBtn.dataset.botAct;
    if (act === "copy") {
      const txt = extractAgentBotCopyText(botEl);
      if (!txt) return;
      try {
        await navigator.clipboard.writeText(txt);
        flashAgentTurnBtn(botBtn);
      } catch (_) {
        toast("复制失败，请手动选中复制", true);
      }
      return;
    }
    if (act === "regen") {
      let prev = botEl.previousElementSibling;
      while (prev && !prev.classList.contains("agent-turn-user")) {
        prev = prev.previousElementSibling;
      }
      if (prev) {
        await rewindAgentToUserTurn(prev, { resend: true });
      }
      return;
    }
  }

  const codeBtn = e.target.closest("[data-ag-copy-code]");
  if (codeBtn) {
    const codeTxt = codeBtn.closest(".ag-code-block")?.querySelector("pre code")?.textContent || "";
    try {
      await navigator.clipboard.writeText(codeTxt);
      flashAgentTurnBtn(codeBtn);
    } catch (_) {
      toast("复制代码失败", true);
    }
    return;
  }

  const winChip = e.target.closest("[data-ag-win-id]");
  if (winChip) {
    const pid = winChip.dataset.agWinId;
    const prof = state.profiles.find((x) => x.id === pid);
    if (!prof) return;
    const seq = winChip.dataset.agWinSeq || profileSeq(pid);
    if (e.altKey) {
      if (!agentState.pinnedIds.includes(pid)) {
        agentState.pinnedIds.push(pid);
        renderPinnedWindowChips();
      }
      toast(`已引用窗口 #${seq} ${prof.name}`);
      $("agentInput")?.focus();
      return;
    }
    if (typeof startProfile === "function") {
      winChip.disabled = true;
      try {
        await startProfile(pid);
        winChip.classList.add("is-running");
      } finally {
        winChip.disabled = false;
      }
    }
  }
});

$("agentTimeline")?.addEventListener("dblclick", (e) => {
  const bubble = e.target.closest(".agent-msg-user");
  if (!bubble || e.target.closest("a, button")) return;
  // Require Alt+dblclick so normal text selection or accidental double-clicks during streaming never rewind the turn.
  if (!e.altKey) return;
  const turnEl = bubble.closest(".agent-turn-user");
  if (turnEl) rewindAgentToUserTurn(turnEl, { resend: false });
});

/* ---------------- 左侧拖入右侧 AI 对话（采集接口卡片 / 浏览器窗口） ---------------- */
(function initAgentDropZone() {
  const dock = $("agentDock");
  const overlay = $("agentDropOverlay");
  if (!dock || !overlay) return;
  let depth = 0;

  const isAgentDrop = (e) => {
    const types = Array.from(e.dataTransfer?.types || []);
    return types.includes("application/x-moltskin-agent-drop") || types.includes("Files");
  };

  dock.addEventListener("dragenter", (e) => {
    if (!isAgentDrop(e)) return;
    e.preventDefault();
    depth += 1;
    overlay.hidden = false;
    dock.classList.add("is-drop-active");
  });

  dock.addEventListener("dragover", (e) => {
    if (!isAgentDrop(e)) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
    overlay.hidden = false;
    dock.classList.add("is-drop-active");
  });

  dock.addEventListener("dragleave", (e) => {
    if (!dock.classList.contains("is-drop-active")) return;
    depth = Math.max(0, depth - 1);
    if (depth === 0 || !dock.contains(e.relatedTarget)) {
      depth = 0;
      overlay.hidden = true;
      dock.classList.remove("is-drop-active");
    }
  });

  dock.addEventListener("drop", async (e) => {
    depth = 0;
    overlay.hidden = true;
    dock.classList.remove("is-drop-active");
    const raw = e.dataTransfer?.getData("application/x-moltskin-agent-drop");
    if (!raw) {
      if (e.dataTransfer?.files?.length) {
        e.preventDefault();
        await uploadAgentMediaFiles(e.dataTransfer.files);
      }
      return;
    }
    e.preventDefault();
    let item;
    try { item = JSON.parse(raw); } catch { return; }
    if (!item || typeof item !== "object") return;

    if (item.type === "profile" && item.id) {
      if (!agentState.pinnedIds.includes(item.id)) {
        agentState.pinnedIds.push(item.id);
        renderPinnedWindowChips();
      }
      const p = state.profiles.find((x) => x.id === item.id);
      toast(`已引用窗口「${p ? p.name : item.id}」到 AI 对话`);
      $("agentInput")?.focus();
      return;
    }

    if (item.type === "endpoint" && item.platform && item.action) {
      const key = item.endpoint || `${item.platform}/${item.action}`;
      if (!agentState.attachedEndpoints.some((x) => (x.endpoint || `${x.platform}/${x.action}`) === key)) {
        agentState.attachedEndpoints.push({
          platform: item.platform,
          action: item.action,
          endpoint: key,
          title: item.title || key,
        });
        renderPinnedWindowChips();
      }
      toast(`已拖入采集接口「${item.title || key}」`);
      $("agentInput")?.focus();
    }
  });
})();

$("agentAttachMediaBtn")?.addEventListener("click", () => $("agentMediaInput")?.click());
$("agentMediaInput")?.addEventListener("change", (e) => {
  if (e.target.files?.length) uploadAgentMediaFiles(e.target.files);
  e.target.value = "";
});
$("agentSendBtn").onclick = () => sendAgentPrompt();
$("agentInput").addEventListener("input", (e) => {
  syncAgentComposerInputState();
  // Trigger window picker only for standalone `@` (start of input or after whitespace), not emails like foo@bar.com.
  if (/(?:^|\s)@$/.test(e.target.value)) {
    openPinWindowPopover($("agentPinAddBtn"), { stripTrailingAt: true });
  }
});
$("agentInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    sendAgentPrompt();
  }
});
$("agentInput").addEventListener("paste", (e) => {
  const items = Array.from(e.clipboardData?.items || []);
  const imgFiles = items
    .filter((it) => it.kind === "file" && String(it.type || "").startsWith("image/"))
    .map((it) => it.getAsFile())
    .filter(Boolean);
  if (imgFiles.length) {
    e.preventDefault();
    uploadAgentMediaFiles(imgFiles);
  }
});
if ($("agentWelcomeHero")) {
  $("agentWelcomeHero").onclick = () => renderAgentWelcomeState(true);
}
document.querySelectorAll("[data-agent-prompt]").forEach((chip) => {
  chip.onclick = () => sendAgentPrompt(chip.dataset.agentPrompt);
});

/* ---------------- 启动 ---------------- */
(function init() {
  $("searchShortcut").textContent = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K";
  setView(state.view);
  fillSelects();
  renderList();
  openDashboardRoute();
  if (location.hostname !== "panel.test" && window.innerWidth >= 1220 && localStorage.getItem("moltskin.agentClosed") !== "1") {
    toggleSideAgent(true, { boot: true });
  }
  Promise.all([
    refresh({ silent: true }).catch(() => {}),
    loadAgentConfig().catch(() => {}),
    location.hostname !== "panel.test" ? probeSystemNetworkSilently().catch(() => {}) : Promise.resolve(),
  ]).then(() => {
    renderAgentWelcomeState(false);
  });
  // Adaptive polling: 4s when any browser window is active (or edit modal open), 10s when idle (Issue #80).
  const scheduleDashboardPoll = () => {
    const hasRunning = Array.isArray(state.profiles) && state.profiles.some((p) => p && p.status === "running");
    const modalOpen = Boolean(state.editingId && $("profileMask").classList.contains("show"));
    const delayMs = hasRunning || modalOpen ? 4000 : 10000;
    setTimeout(async () => {
      try {
        if (!document.hidden) {
          const edited = state.editingId;
          if (edited && $("profileMask").classList.contains("show") && $("fEngine").value === "chromium") {
            await api(`/profiles/${edited}/status`).then((p) => updateEditLock(edited, p.status)).catch(() => {});
          } else if (canAutoRefresh()) {
            await pollDashboard().catch(() => {});
          }
        }
      } finally {
        scheduleDashboardPoll();
      }
    }, delayMs);
  };
  scheduleDashboardPoll();
  if (location.hostname !== "panel.test") {
    setInterval(() => {
      if (!document.hidden && canAutoRefresh() && state.directIpProbeEnabled !== false) {
        probeSystemNetworkSilently().catch(() => {});
      }
    }, 300000);
  }
})();

