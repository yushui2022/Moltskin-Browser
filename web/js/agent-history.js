/* Side Agent history & settings: thread history search/load, drawer toggle & provider config forms. */
/* ---------------- 历史对话列表切换 ---------------- */
const threadHistory = $("agentThreadHistory");
const historySearch = $("agentHistorySearch");
const historyClearBtn = $("agentHistoryClearBtn");
const historyNewBtn = $("agentHistoryNewBtn");
const historyList = $("agentHistoryList");
let historyItems = null;
let historyRequest = 0;
let historySelection = 0;
let renamingThreadId = null;
let confirmDeleteThreadId = null;
const expandedThreadScopes = new Set();
const expandedHistoryGroups = new Set();
const HISTORY_GROUP_LIMIT = { "近 7 天": 10, "更早": 6 };
const escapeRegExp = (v) => String(v).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
let historySearchTimer = 0;

function historyHighlight(text, terms) {
  const raw = String(text ?? "");
  if (!terms.length) return esc(raw);
  const re = new RegExp(`(${terms.map(escapeRegExp).join("|")})`, "gi");
  return raw.split(re).map((part, i) => (i % 2 ? `<mark class="thread-hit">${esc(part)}</mark>` : esc(part))).join("");
}

function threadWindowLabels(thread) {
  return (thread.scope_profiles || [])
    .map(id => {
      const p = state.profiles.find(profile => profile.id === id);
      return p ? `#${profileSeq(id)} ${p.name}` : "";
    })
    .filter(Boolean);
}

function placeThreadHistory() {
  const bar = $("agentThreadsBtn").closest(".agent-head").getBoundingClientRect();
  threadHistory.style.setProperty("--history-top", `${bar.bottom + 5}px`);
  threadHistory.style.setProperty("--history-right", `${Math.max(8, document.documentElement.clientWidth - bar.right + 8)}px`);
  threadHistory.style.setProperty("--history-width", `${bar.width - 16}px`);
}
new ResizeObserver(() => {
  if (threadHistory.matches(":popover-open")) placeThreadHistory();
}).observe($("agentDock"));

function formatHistoryTime(date, isToday, isYesterday, sameYear, inPinnedGroup) {
  if (!Number.isFinite(date.getTime())) return "";
  const hm = date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  if (isToday) return hm;
  if (isYesterday) return inPinnedGroup ? `昨天 ${hm}` : hm;
  const md = `${date.getMonth() + 1}/${date.getDate()}`;
  return sameYear ? md : `${date.getFullYear()}/${md}`;
}

function renderThreadHistory() {
  if (!historyItems) return;
  const rawQuery = historySearch.value.trim();
  if (historyClearBtn) historyClearBtn.hidden = !rawQuery;
  const terms = rawQuery.toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const today = new Date();
  const todayStart = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  const yesterdayStart = todayStart - 86400000;
  const weekStart = todayStart - 6 * 86400000;

  const groupOrder = ["置顶", "今天", "昨天", "近 7 天", "更早"];
  const groups = new Map(groupOrder.map(g => [g, []]));
  let matches = 0;

  for (const thread of historyItems) {
    const title = thread.title || "新对话";
    const preview = (thread.preview || "").trim();
    const windows = thread._wins || (thread._wins = threadWindowLabels(thread));
    if (terms.length) {
      const hay = thread._hay || (thread._hay = [title, preview, thread.search_text || "", ...windows].join("\n").toLocaleLowerCase());
      if (!terms.every(t => hay.includes(t))) continue;
    }
    matches++;

    const tsRaw = thread.updated_at || thread.created_at || "";
    const date = new Date(tsRaw);
    const dated = Number.isFinite(date.getTime());
    const dayMs = dated ? new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime() : NaN;
    const isToday = dayMs === todayStart;
    const isYesterday = dayMs === yesterdayStart;
    const sameYear = dated && date.getFullYear() === today.getFullYear();

    let group = "更早";
    if (thread.pinned) group = "置顶";
    else if (isToday) group = "今天";
    else if (isYesterday) group = "昨天";
    else if (dated && dayMs >= weekStart) group = "近 7 天";

    const time = dated ? formatHistoryTime(date, isToday, isYesterday, sameYear, group === "置顶") : "";
    const current = thread.id === agentState.sessionId;
    const isRenaming = renamingThreadId === thread.id;
    const isConfirming = confirmDeleteThreadId === thread.id;
    const turnCount = Number(thread.turn_count || 0);
    const expandedWins = expandedThreadScopes.has(thread.id);
    const shownWins = expandedWins || windows.length <= 2 ? windows : windows.slice(0, 2);
    const hiddenWinCount = windows.length - shownWins.length;
    const hasMeta = turnCount > 1 || windows.length > 0;

    if (isRenaming) {
      groups.get(group).push(`<div class="thread-history-row is-renaming ${current ? 'is-current' : ''}" data-thread-id="${esc(thread.id)}">
        <form class="thread-rename-form" data-rename-form="${esc(thread.id)}">
          <input type="text" class="thread-rename-input" value="${esc(title)}" maxlength="60" aria-label="重命名对话" autocomplete="off">
          <button type="submit" class="thread-act-btn" title="保存 (Enter)" aria-label="保存标题">${icon("check")}</button>
          <button type="button" class="thread-act-btn" data-cancel-rename title="取消 (Esc)" aria-label="取消重命名">${icon("x")}</button>
        </form>
      </div>`);
      continue;
    }

    groups.get(group).push(`<div class="thread-history-row ${current ? 'is-current' : ''} ${thread.pinned ? 'is-pinned' : ''} ${isConfirming ? 'is-confirming' : ''}" data-thread-id="${esc(thread.id)}">
      <button type="button" class="thread-history-open" data-load-thread="${esc(thread.id)}" ${current ? 'aria-current="true"' : ''}>
        <span class="thread-history-top">
          <span class="thread-history-title-wrap">
            ${thread.pinned && group !== "置顶" ? `<span class="thread-history-pin-mark" aria-hidden="true">${icon("pin")}</span>` : ""}
            <span class="thread-history-title" title="${esc(title)}">${historyHighlight(title, terms)}</span>
            ${current ? '<span class="thread-history-badge">当前</span>' : ""}
          </span>
          ${time ? `<time class="thread-history-time" datetime="${esc(tsRaw)}">${esc(time)}</time>` : '<span class="thread-history-time"></span>'}
        </span>
        ${preview ? `<span class="thread-history-preview">${historyHighlight(preview, terms)}</span>` : ""}
      </button>
      ${hasMeta ? `<div class="thread-history-meta" data-meta-load="${esc(thread.id)}">
        ${turnCount > 1 ? `<span class="thread-meta-turns">${turnCount} 轮</span>` : ""}
        ${shownWins.map(w => `<span class="thread-meta-pill" title="${esc(w)}">${esc(w)}</span>`).join("")}
        ${hiddenWinCount > 0 ? `<button type="button" class="thread-win-more" data-expand-wins="${esc(thread.id)}" title="${esc(windows.slice(2).join(" · "))}">+${hiddenWinCount}</button>` : ""}
      </div>` : ""}
      <div class="thread-history-actions">
        ${isConfirming ? `
          <button type="button" class="thread-del-pill confirm" data-confirm-del="${esc(thread.id)}">删除</button>
          <button type="button" class="thread-del-pill cancel" data-cancel-del>取消</button>
        ` : `
          <button type="button" class="thread-act-btn ${thread.pinned ? 'active' : ''}" data-pin-thread="${esc(thread.id)}" title="${thread.pinned ? '取消置顶' : '置顶对话'}" aria-label="${thread.pinned ? '取消置顶' : '置顶对话'}">${icon("pin")}</button>
          <button type="button" class="thread-act-btn" data-rename-thread="${esc(thread.id)}" title="重命名" aria-label="重命名对话">${icon("edit")}</button>
          <button type="button" class="thread-act-btn danger" data-del-thread="${esc(thread.id)}" title="删除" aria-label="删除对话">${icon("trash")}</button>
        `}
      </div>
    </div>`);
  }

  const sectionsHtml = groupOrder
    .filter(label => groups.get(label).length > 0)
    .map(label => {
      const rows = groups.get(label);
      const limit = terms.length ? Infinity : (HISTORY_GROUP_LIMIT[label] || Infinity);
      const folded = !expandedHistoryGroups.has(label) && rows.length > limit;
      const shown = folded ? rows.slice(0, limit) : rows;
      const more = folded
        ? `<button type="button" class="thread-history-more" data-expand-group="${esc(label)}">展开其余 ${rows.length - limit} 段</button>`
        : "";
      return `<section class="thread-history-section"><h3 class="thread-history-group">${esc(label)}<span class="thread-history-group-count">${rows.length}</span></h3>${shown.join("")}${more}</section>`;
    })
    .join("");

  historyList.innerHTML = sectionsHtml || (terms.length
    ? `<p class="thread-history-state" role="status">没有找到「${esc(rawQuery)}」相关的对话<br><button type="button" class="btn small" data-history-clear-search>清除搜索</button></p>`
    : '<p class="thread-history-state" role="status">暂无历史对话，发送消息后将自动保存</p>');
  $("agentHistoryCount").textContent = terms.length ? `匹配 ${matches} / ${historyItems.length} 段` : `共 ${matches} 段对话`;

  if (renamingThreadId) {
    const inp = historyList.querySelector(".thread-rename-input");
    if (inp) {
      inp.focus();
      inp.select();
    }
  }
}

async function fetchThreadHistory() {
  const request = ++historyRequest;
  historyItems = null;
  renamingThreadId = null;
  confirmDeleteThreadId = null;
  $("agentHistoryCount").textContent = "";
  historyList.innerHTML = '<p class="thread-history-state" role="status">加载中…</p>';
  try {
    const data = await api("/agent/threads");
    if (request !== historyRequest) return;
    historyItems = Array.isArray(data) ? data : [];
    renderThreadHistory();
  } catch (err) {
    if (request !== historyRequest) return;
    historyList.innerHTML = `<p class="thread-history-state" role="status">未能加载历史对话 <button type="button" class="btn small" data-history-retry>重试</button></p>`;
  }
}

threadHistory.addEventListener("beforetoggle", event => {
  const open = event.newState === "open";
  $("agentThreadsBtn").setAttribute("aria-expanded", String(open));
  if (open) {
    placeThreadHistory();
    historySearch.value = "";
    expandedHistoryGroups.clear();
    if (historyClearBtn) historyClearBtn.hidden = true;
    fetchThreadHistory();
  } else {
    ++historyRequest;
    renamingThreadId = null;
    confirmDeleteThreadId = null;
  }
});

historySearch.addEventListener("input", () => {
  confirmDeleteThreadId = null;
  clearTimeout(historySearchTimer);
  historySearchTimer = setTimeout(renderThreadHistory, 90);
});
if (historyClearBtn) {
  historyClearBtn.addEventListener("click", event => {
    event.preventDefault();
    historySearch.value = "";
    historyClearBtn.hidden = true;
    renderThreadHistory();
    historySearch.focus();
  });
}
if (historyNewBtn) {
  historyNewBtn.addEventListener("click", async () => {
    if (agentState.streaming) return toast("请先停止当前回复，再新建对话。", true);
    threadHistory.hidePopover();
    await $("agentResetBtn").onclick();
    $("agentInput")?.focus();
  });
}

threadHistory.addEventListener("keydown", event => {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.target.matches(".thread-rename-input") && event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    renamingThreadId = null;
    renderThreadHistory();
    historySearch.focus();
    return;
  }
  if (confirmDeleteThreadId && event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    confirmDeleteThreadId = null;
    renderThreadHistory();
    return;
  }
  if (event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
  const inSearch = event.target === historySearch;
  if (!inSearch && !event.target.matches("[data-load-thread]")) return;
  const entries = [...historyList.querySelectorAll("[data-load-thread]")];
  if (!entries.length) return;
  const index = entries.indexOf(event.target);
  if (event.key === "ArrowDown") {
    event.preventDefault();
    entries[Math.min(index + 1, entries.length - 1)].focus();
  } else if (event.key === "ArrowUp") {
    event.preventDefault();
    (inSearch ? entries.at(-1) : entries[index - 1] || historySearch).focus();
  } else if (event.key === "Enter" && inSearch) {
    event.preventDefault();
    entries[0].click();
  }
});

historyList.addEventListener("submit", async event => {
  const form = event.target.closest("[data-rename-form]");
  if (!form) return;
  event.preventDefault();
  const id = form.dataset.renameForm;
  const input = form.querySelector(".thread-rename-input");
  const nextTitle = (input?.value || "").trim();
  if (!nextTitle) return toast("请输入对话标题", true);
  try {
    const updated = await api(`/agent/threads/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({ title: nextTitle }),
    });
    if (historyItems) {
      historyItems = historyItems.map(item => (item.id === id ? { ...item, ...updated, title: updated.title || nextTitle, title_custom: true } : item));
    }
    if (id === agentState.sessionId) {
      agentState.title = updated?.title || nextTitle;
      syncAgentModeUI();
    }
    renamingThreadId = null;
    renderThreadHistory();
  } catch (err) {
    toast(err.message || "重命名失败", true);
  }
});

historyList.addEventListener("click", async event => {
  const button = event.target.closest("button");
  if (button?.hasAttribute("data-history-retry")) {
    fetchThreadHistory();
    return;
  }
  if (button?.hasAttribute("data-expand-group")) {
    expandedHistoryGroups.add(button.dataset.expandGroup);
    renderThreadHistory();
    return;
  }
  if (button?.hasAttribute("data-history-clear-search")) {
    historySearch.value = "";
    renderThreadHistory();
    historySearch.focus();
    return;
  }
  const row = event.target.closest(".thread-history-row");
  if (!row) return;
  const id = row.dataset.threadId;

  if (button?.hasAttribute("data-expand-wins")) {
    event.stopPropagation();
    expandedThreadScopes.add(id);
    renderThreadHistory();
    return;
  }
  if (button?.hasAttribute("data-cancel-rename")) {
    renamingThreadId = null;
    renderThreadHistory();
    return;
  }
  if (button?.hasAttribute("data-rename-thread")) {
    confirmDeleteThreadId = null;
    renamingThreadId = id;
    renderThreadHistory();
    return;
  }
  if (button?.hasAttribute("data-pin-thread")) {
    const currentItem = historyItems?.find(item => item.id === id);
    if (!currentItem) return;
    const nextPinned = !currentItem.pinned;
    try {
      const updated = await api(`/agent/threads/${encodeURIComponent(id)}`, {
        method: "PATCH",
        body: JSON.stringify({ pinned: nextPinned }),
      });
      if (historyItems) {
        historyItems = historyItems
          .map(item => (item.id === id ? { ...item, ...updated, pinned: nextPinned } : item))
          .sort((a, b) => (Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))) || String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
      }
      renderThreadHistory();
    } catch (err) {
      toast(err.message || "置顶状态更新失败", true);
    }
    return;
  }
  if (button?.hasAttribute("data-del-thread")) {
    if (agentState.streaming && id === agentState.sessionId) return toast("请先停止当前回复，再删除对话。", true);
    renamingThreadId = null;
    confirmDeleteThreadId = id;
    renderThreadHistory();
    return;
  }
  if (button?.hasAttribute("data-cancel-del")) {
    confirmDeleteThreadId = null;
    renderThreadHistory();
    return;
  }
  if (button?.hasAttribute("data-confirm-del")) {
    if (agentState.streaming && id === agentState.sessionId) return toast("请先停止当前回复，再删除对话。", true);
    button.disabled = true;
    try {
      await api(`/agent/threads/${encodeURIComponent(id)}`, { method: "DELETE" });
      if (id === agentState.sessionId) await $("agentResetBtn").onclick();
      if (historyItems) historyItems = historyItems.filter(item => item.id !== id);
      confirmDeleteThreadId = null;
      if (threadHistory.matches(":popover-open")) {
        renderThreadHistory();
        if (!threadHistory.contains(document.activeElement)) historySearch.focus();
      }
      toast("对话已删除");
    } catch (err) {
      button.disabled = false;
      toast(err.message || "删除失败，请重试", true);
    }
    return;
  }
  if (button?.hasAttribute("data-load-thread") || event.target.closest("[data-meta-load]")) {
    if (agentState.streaming && id !== agentState.sessionId) return toast("请先停止当前回复，再切换对话。", true);
    threadHistory.hidePopover();
    if (id !== agentState.sessionId) await loadSavedAgentThread(id);
  }
});

async function loadSavedAgentThread(threadId) {
  const selection = ++historySelection;
  try {
    const data = await api(`/agent/threads/${encodeURIComponent(threadId)}`);
    if (selection !== historySelection || agentState.streaming) return;
    if (typeof clearPendingSessionUI === "function") clearPendingSessionUI({ bumpEpoch: true });
    agentState.sessionId = data.id;
    agentState.title = data.title || "新对话";
    agentState.pinnedIds = Array.isArray(data.scope_profiles) ? data.scope_profiles : [];
    syncAgentModeUI();
    renderPinnedWindowChips();
    const timeline = $("agentTimeline");
    timeline.replaceChildren();
    $("agentWelcome").hidden = Boolean(data.ui_events?.length || data.pending_confirm);
    let curBot = null;
    let lastBot = null;
    let curBotModel = "";
    let curBotTs = "";
    const finalizeReplayedBot = () => {
      if (curBot) {
        attachAgentBotMeta(curBot, { model: curBotModel, ts: curBotTs });
        lastBot = curBot;
      }
      curBot = null;
      curBotModel = "";
      curBotTs = "";
    };
    for (const ev of data.ui_events || []) {
      if (ev.type === "user") {
        finalizeReplayedBot();
        lastBot = null;
        const uTurn = buildAgentUserTurnEl({
          text: ev.text || "",
          pinned: Array.isArray(ev.pinned) ? ev.pinned : [],
          endpoints: Array.isArray(ev.endpoints) ? ev.endpoints : [],
          media: Array.isArray(ev.media) ? ev.media : [],
          ts: ev.ts || data.created_at || "",
        });
        timeline.appendChild(uTurn);
      } else {
        if (!curBot) {
          curBot = document.createElement("div");
          curBot.className = "agent-msg-bot";
          curBot._rawMarkdown = "";
          timeline.appendChild(curBot);
        }
        if (ev.type === "reasoning" && ev.text) {
          const det = document.createElement("details");
          det.className = "agent-reasoning";
          const sum = document.createElement("summary");
          sum.textContent = "思考过程";
          const pre = document.createElement("pre");
          pre.textContent = ev.text;
          det.append(sum, pre);
          curBot.appendChild(det);
        } else if (ev.type === "step") {
          const s = document.createElement("div");
          s.className = "agent-step " + (ev.ok ? "ok" : "err");
          s.innerHTML = `<span class="agent-step-ico">${agentStepIcon(ev.ok ? "ok" : "err")}</span>
            <div class="agent-step-body"><strong>${esc(ev.title || ev.tool)}</strong><small>${esc(agentStepSummary(ev))}</small></div>`;
          curBot.appendChild(s);
          if (ev.card) curBot.appendChild(renderStructuredCard(ev.card));
        } else if (ev.type === "notice") {
          curBot.appendChild(renderAgentNoticeEl(ev));
        } else if (ev.type === "bot_text") {
          const rawTxt = ev.text || "";
          curBot._rawMarkdown = curBot._rawMarkdown ? `${curBot._rawMarkdown}\n\n${rawTxt}` : rawTxt;
          if (ev.model) curBotModel = ev.model;
          if (ev.ts) curBotTs = ev.ts;
          const t = document.createElement("div");
          t.className = "agent-bot-text";
          t.innerHTML = renderAgentMarkdown(rawTxt);
          curBot.appendChild(t);
        }
      }
    }
    finalizeReplayedBot();
    if (data.pending_confirm && data.pending_confirm.confirm_id && typeof buildInteractiveConfirmCard === "function") {
      const pEv = data.pending_confirm;
      const gateProfs = Array.isArray(pEv.profiles) && pEv.profiles.length ? pEv.profiles : (pEv.profile ? [pEv.profile] : []);
      if (pEv.confirm_kind === "takeover") {
        agentState.pausedForTakeoverPid = gateProfs[0]?.id || "";
        agentState.awaitingConfirmPids.clear();
      } else {
        agentState.awaitingConfirmPids = new Set(gateProfs.map((p) => p?.id).filter(Boolean));
      }
      for (const gp of gateProfs) {
        if (gp?.id && gp.status === "running" && !agentState.windowFrames.has(gp.id) && typeof upsertMonitorFrame === "function") {
          upsertMonitorFrame(gp, "");
        }
      }
      if (typeof syncAgentMonitorChrome === "function") syncAgentMonitorChrome();
      let hostBot = lastBot;
      if (!hostBot) {
        hostBot = document.createElement("div");
        hostBot.className = "agent-msg-bot";
        hostBot._rawMarkdown = "";
        timeline.appendChild(hostBot);
      }
      hostBot.appendChild(buildInteractiveConfirmCard(pEv, hostBot));
    }
    syncAgentModeUI();
    scrollAgentBottom();
  } catch (err) {
    if (selection === historySelection) toast(err.message, true);
  }
}

/* ---------------- 侧栏开关、宽屏切换与拖拽调宽 ---------------- */
async function loadAgentConfig() {
  syncProviderFormScope("settings", agentState.provider, agentState.model);
  try {
    const cfg = await api("/agent/config");
    applyAgentConfigPayload(cfg);
  } catch (_) { /* ignore on offline */ }
}

function setAgentFocusMode(next) {
  const enable = Boolean(next);
  if (enable && !agentState.open) {
    toggleSideAgent(true, { userInitiated: true });
  }
  agentState.focus = enable;
  if (enable) {
    agentState.wide = false;
    $("agentDock")?.classList.remove("wide");
    $("agentWideBtn")?.classList.remove("active");
  }
  $("agentDock")?.classList.toggle("focus", enable);
  $("agentFocusBtn")?.classList.toggle("active", enable);
  if (enable && !agentState.windowFrames.size && typeof recallRunningWindowsToMonitor === "function") {
    recallRunningWindowsToMonitor({ silent: true });
  }
}
window.setAgentFocusMode = setAgentFocusMode;

function toggleSideAgent(forceOpen, opts = {}) {
  const next = typeof forceOpen === "boolean" ? forceOpen : !agentState.open;
  if (!next && threadHistory.matches(":popover-open")) threadHistory.hidePopover();
  if (!next && agentState.focus) setAgentFocusMode(false);
  agentState.open = next;
  if (opts.userInitiated && location.hostname !== "panel.test") {
    try { localStorage.setItem("moltskin.agentClosed", next ? "0" : "1"); } catch (_) {}
  }
  $("agentDock").classList.toggle("open", next);
  document.querySelectorAll(".agent-trigger").forEach((btn) => {
    btn.classList.toggle("active", next);
    btn.setAttribute("aria-pressed", String(next));
  });
  $("agentEdgeHandle").hidden = next;
  if (next) {
    agentState.monitorHiddenByUser = false;
    renderPinnedWindowChips();
    syncRunningWindowsToMonitor();
    if (!opts.boot && !phoneLayout.matches) setTimeout(() => $("agentInput")?.focus(), 120);
  } else {
    for (const pid of [...agentMonitorStreams.keys()]) {
      teardownMonitorStream(pid, { keepMeta: true });
    }
  }
}

document.addEventListener("click", (e) => {
  if (e.target.closest(".agent-trigger")) {
    toggleSideAgent(undefined, { userInitiated: true });
  }
});
if ($("homeHeroAgentBtn")) $("homeHeroAgentBtn").onclick = () => toggleSideAgent(true, { userInitiated: true });
if ($("helpOpenAgentBtn")) $("helpOpenAgentBtn").onclick = () => toggleSideAgent(true, { userInitiated: true });
if ($("helpCopyMcpBtn")) $("helpCopyMcpBtn").onclick = async () => {
  try {
    await navigator.clipboard.writeText($("helpMcpCmd").textContent.trim());
    toast("已复制 MCP 接入命令");
  } catch (_) { toast("请手动选中命令复制", true); }
};
if ($("helpCopyGithubBtn")) $("helpCopyGithubBtn").onclick = async () => {
  try {
    await navigator.clipboard.writeText($("helpGithubUrl").textContent.trim());
    toast("已复制 GitHub 仓库地址");
  } catch (_) { toast("请手动选中地址复制", true); }
};
$("agentEdgeHandle").onclick = () => toggleSideAgent(true, { userInitiated: true });
$("agentCollapseBtn").onclick = () => toggleSideAgent(false, { userInitiated: true });
if ($("agentFocusBtn")) {
  $("agentFocusBtn").onclick = () => setAgentFocusMode(!agentState.focus);
}
if ($("agentShowMonitorBtn")) {
  $("agentShowMonitorBtn").onclick = () => {
    if ($("agentLiveMonitor").hidden) {
      recallRunningWindowsToMonitor();
    } else {
      $("agentHideMonitorBtn").onclick();
    }
  };
}
$("agentWideBtn").onclick = () => {
  if (agentState.focus) setAgentFocusMode(false);
  agentState.wide = !agentState.wide;
  $("agentDock").classList.toggle("wide", agentState.wide);
  $("agentWideBtn").classList.toggle("active", agentState.wide);
  if (agentState.wide && agentState.windowFrames.size > 1) {
    agentState.monitorGrid = true;
    renderAgentMonitor();
  }
};
$("agentHideMonitorBtn").onclick = () => {
  agentState.monitorHiddenByUser = true;
  for (const pid of [...agentMonitorStreams.keys()]) teardownMonitorStream(pid);
  agentState.windowFrames.clear();
  agentState.activeMonitorPid = "";
  agentState.monitorGrid = false;
  if ($("agentMonitorTabs")) $("agentMonitorTabs").dataset.sig = "";
  if ($("agentMonitorGrid")) $("agentMonitorGrid").dataset.sig = "";
  $("agentLiveMonitor").hidden = true;
  syncAgentMonitorChrome();
};
$("agentMonitorSingleStage").title = "点击打开内嵌实时操控视口（可直接点击、输入、扫码）";
$("agentMonitorSingleStage").onclick = () => {
  const pid = agentState.activeMonitorPid;
  if (pid && pid !== "default") openLiveViewport(pid);
};

function _agentMaxDockWidth() {
  return Math.min(1080, Math.max(720, window.innerWidth - 320));
}
function _persistAgentDockWidth(w) {
  if (location.hostname === "panel.test") return;
  try { localStorage.setItem("moltskin.agentWidth", String(Math.round(w))); } catch (_) {}
}
(function _restoreAgentDockWidth() {
  if (location.hostname === "panel.test") return;
  try {
    const saved = Number(localStorage.getItem("moltskin.agentWidth"));
    if (Number.isFinite(saved) && saved >= 360) {
      const clamped = Math.max(360, Math.min(_agentMaxDockWidth(), saved));
      document.documentElement.style.setProperty("--agent-w", Math.round(clamped) + "px");
    }
  } catch (_) {}
})();

// Drag / double-click / keyboard resize for Side Agent width
$("agentResizeGrip").addEventListener("mousedown", (e) => {
  e.preventDefault();
  if (agentState.focus) setAgentFocusMode(false);
  agentState.wide = false;
  $("agentDock").classList.remove("wide");
  $("agentWideBtn").classList.remove("active");
  document.body.style.userSelect = "none";
  let lastW = $("agentDock").getBoundingClientRect().width || 440;
  const onMove = (ev) => {
    const isRtl = document.documentElement.dir === "rtl";
    const w = Math.max(360, Math.min(_agentMaxDockWidth(), isRtl ? ev.clientX : window.innerWidth - ev.clientX));
    lastW = w;
    document.documentElement.style.setProperty("--agent-w", w + "px");
  };
  const onUp = () => {
    document.body.style.userSelect = "";
    _persistAgentDockWidth(lastW);
    window.removeEventListener("mousemove", onMove);
    window.removeEventListener("mouseup", onUp);
  };
  window.addEventListener("mousemove", onMove);
  window.addEventListener("mouseup", onUp);
});
$("agentResizeGrip").addEventListener("dblclick", () => {
  if (agentState.focus) setAgentFocusMode(false);
  agentState.wide = false;
  $("agentDock").classList.remove("wide");
  $("agentWideBtn").classList.remove("active");
  document.documentElement.style.setProperty("--agent-w", "440px");
  _persistAgentDockWidth(440);
});
$("agentResizeGrip").addEventListener("keydown", (e) => {
  if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
  e.preventDefault();
  if (agentState.focus) setAgentFocusMode(false);
  agentState.wide = false;
  $("agentDock").classList.remove("wide");
  $("agentWideBtn").classList.remove("active");
  const cur = $("agentDock").getBoundingClientRect().width || 440;
  const isRtl = document.documentElement.dir === "rtl";
  const grow = isRtl ? e.key === "ArrowRight" : e.key === "ArrowLeft";
  const next = Math.max(360, Math.min(_agentMaxDockWidth(), cur + (grow ? 24 : -24)));
  document.documentElement.style.setProperty("--agent-w", Math.round(next) + "px");
  _persistAgentDockWidth(next);
});

document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "j") {
    e.preventDefault();
    toggleSideAgent();
  }
});

if ($("agentModeSelect")) {
  $("agentModeSelect").onchange = async (e) => {
    agentState.mode = e.target.value;
    syncAgentModeUI();
    try { await api("/agent/config", { method: "PUT", body: JSON.stringify({ mode: agentState.mode }) }); } catch (_) {}
  };
}
if ($("agentInputModeSelect")) {
  $("agentInputModeSelect").onchange = async (e) => {
    agentState.inputMode = e.target.value;
    syncAgentModeUI();
    try { await api("/agent/config", { method: "PUT", body: JSON.stringify({ input_mode: agentState.inputMode }) }); } catch (_) {}
  };
}

/* ---------------- Composer Upward Floating Popovers (Model / Input Mode / Permission Mode) ---------------- */
(function initAgentComposerPopovers() {
  const pop = $("agentComposerPop");
  const box = $("agentComposerBox");
  if (!pop || !box) return;
  let openKind = "";

  const INPUT_OPTIONS = [
    {
      value: "auto",
      icon: "#i-sliders",
      title: "智能操控",
      badge: "推荐",
      tone: "smart",
      scene: "input:auto",
      spec: "ADAPTIVE · AI",
      micro: "高风控走拟人 · 常规页极速",
      desc: "社媒与高风控页自动走拟人轨迹，常规页走极速直达",
    },
    {
      value: "fast",
      icon: "#i-bolt",
      title: "极速操控",
      badge: "",
      tone: "fast",
      scene: "input:fast",
      spec: "DOM · <2ms",
      micro: "毫秒级直达点击与采集",
      desc: "毫秒级 DOM 直达点击与输入，适合常规网页与高速采集",
    },
    {
      value: "human",
      icon: "#i-finger",
      title: "生物特征",
      badge: "",
      tone: "human",
      scene: "input:human",
      spec: "BIO · BEZIER",
      micro: "贝塞尔轨迹 · 真人击键节律",
      desc: "全程贝塞尔鼠标轨迹与真人击键节律，更稳更抗风控",
    },
  ];

  const EXEC_OPTIONS = [
    {
      value: "confirm_account",
      icon: "#i-shield",
      title: "审批模式",
      badge: "",
      tone: "safe",
      scene: "exec:confirm_account",
      spec: "2× GATE · SAFE",
      micro: "账号操作与发布均需确认",
      desc: "操作账号与最终发布前均需人工确认，可在卡片中直接改稿",
    },
    {
      value: "confirm_publish",
      icon: "#i-clock",
      title: "自动模式",
      badge: "",
      tone: "auto",
      scene: "exec:confirm_publish",
      spec: "DRAFT · 1 GATE",
      micro: "自动填草稿 · 发布前停驻",
      desc: "开窗与填写草稿自动执行，仅在最终发布前请你确认",
    },
    {
      value: "auto",
      icon: "#i-bolt",
      title: "Solo 模式",
      badge: "",
      tone: "solo",
      scene: "exec:auto",
      spec: "3× MATRIX · LIVE",
      micro: "全程自主并发 · 实时回传",
      desc: "全程自主并发执行，实时画面回传，适合批量矩阵任务",
    },
  ];

  const REASONING_ALL_STOPS = [
    { value: "off", label: "关闭", title: "关闭思考", desc: "直出不推理 · 延迟最低", hz: "0 Hz" },
    { value: "low", label: "低", title: "轻量思考", desc: "简短审题 · 快速响应", hz: "1×" },
    { value: "medium", label: "中", title: "均衡思考", desc: "常规多步 · 速度兼顾", hz: "2×" },
    { value: "high", label: "高", title: "深度推演", desc: "复杂页面与异常排错", hz: "3×" },
    { value: "xhigh", label: "极高", title: "极限推理", desc: "满血预算 · 长链攻坚", hz: "4× MAX" },
  ];

  function reasoningStopIndex(effort) {
    return REASONING_ALL_STOPS.findIndex((s) => s.value === effort);
  }

  function reasoningMeta(effort) {
    if (effort === "auto") {
      return { title: "自动适配", desc: "跟随所选模型默认", hz: "AUTO", valIdx: 2 };
    }
    const idx = reasoningStopIndex(effort);
    if (idx >= 0) {
      return { ...REASONING_ALL_STOPS[idx], valIdx: idx };
    }
    return { title: "自动适配", desc: "跟随所选模型默认", hz: "AUTO", valIdx: 2 };
  }

  let _rsWaveRaf = 0;
  let _rsAnimPos = 2; // continuous 0..4 stop index for gliding thumb
  let _rsTargetPos = 2;
  let _rsWaveLevel = 2; // smooth harmonic intensity 0..4
  let _rsTargetWaveLevel = 2;
  let _rsWavePhase = 0;
  let _rsDragging = false;
  let _rsDragVal = "";
  let _rsDragRatio = -1;

  function _stopReasoningAnim() {
    if (_rsWaveRaf) {
      cancelAnimationFrame(_rsWaveRaf);
      _rsWaveRaf = 0;
    }
    _rsDragRatio = -1;
  }

  function _applyRsRailDom(pos) {
    _rsAnimPos = pos;
    const trackWrap = $("agentRsTrack");
    const card = $("agentReasoningCard");
    if (!trackWrap || !card) return;
    trackWrap.style.setProperty("--rs-pos", pos.toFixed(4));
    const eff = card.dataset.effort || "auto";
    const manual = eff !== "auto";
    const nearest = Math.max(0, Math.min(REASONING_ALL_STOPS.length - 1, Math.round(pos)));
    card.querySelectorAll(".ag-rs-stage").forEach((btn, i) => {
      const current = manual && i === nearest;
      btn.classList.toggle("is-active", current);
      btn.setAttribute("aria-pressed", String(current));
    });
  }

  function _drawReasoningWaveFrame() {
    const scope = $("agentRsScope");
    const canvas = $("agentRsWave");
    const card = $("agentReasoningCard");
    if (!scope || !canvas || !card) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = scope.clientWidth || 272;
    const h = scope.clientHeight || 50;
    const cw = Math.round(w * dpr);
    const ch = Math.round(h * dpr);
    if (canvas.width !== cw || canvas.height !== ch) {
      canvas.width = cw;
      canvas.height = ch;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const isDark = document.documentElement.dataset.mode === "dark";
    const r = isDark ? 226 : 30;
    const g = isDark ? 232 : 41;
    const b = isDark ? 240 : 59;
    const isAuto = card.dataset.effort === "auto";
    const lvl = _rsWaveLevel;

    // Subtle precision oscilloscope grid hairlines
    ctx.strokeStyle = `rgba(${r},${g},${b},${isDark ? 0.08 : 0.06})`;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, h / 2);
    ctx.lineTo(w, h / 2);
    for (let i = 1; i < 4; i++) {
      const gx = (w * i) / 4;
      ctx.moveTo(gx, 6);
      ctx.lineTo(gx, h - 6);
    }
    ctx.stroke();

    // Subtle vertical scrub hairline while dragging across the oscilloscope
    if (_rsDragging && _rsDragRatio >= 0) {
      const sx = 8 + (w - 16) * _rsDragRatio;
      ctx.strokeStyle = `rgba(${r},${g},${b},0.24)`;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(sx, 4);
      ctx.lineTo(sx, h - 4);
      ctx.stroke();
    }

    // Three harmonic monochrome sine layers whose frequency & amplitude scale smoothly with depth
    const layers = [
      { freq: 1.15 + lvl * 0.92, amp: lvl * 3.35, alpha: 0.90, lw: 1.65, sp: 1.0 },
      { freq: 1.85 + lvl * 1.42, amp: Math.max(0, lvl - 0.5) * 2.65, alpha: 0.34, lw: 1.15, sp: -1.35 },
      { freq: 2.75 + lvl * 2.05, amp: Math.max(0, lvl - 1.5) * 2.15, alpha: 0.17, lw: 0.95, sp: 1.85 },
    ];
    for (const L of layers) {
      ctx.beginPath();
      for (let x = 0; x <= w; x += 2) {
        const nx = x / w;
        const env = Math.sin(nx * Math.PI);
        const y = h / 2 + Math.sin(nx * Math.PI * 2 * L.freq + _rsWavePhase * L.sp) * L.amp * env;
        if (x === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.strokeStyle = `rgba(${r},${g},${b},${(isAuto ? L.alpha * 0.44 : L.alpha).toFixed(3)})`;
      ctx.lineWidth = L.lw;
      ctx.stroke();
    }
  }

  function _startReasoningWaveLoop() {
    _stopReasoningAnim();
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    if (reduced) {
      _rsWaveLevel = _rsTargetWaveLevel;
      _applyRsRailDom(_rsTargetPos);
      _drawReasoningWaveFrame();
      return;
    }
    let last = performance.now();
    const tick = (now) => {
      if (pop.hidden || openKind !== "reasoning" || !$("agentRsWave")) {
        _rsWaveRaf = 0;
        return;
      }
      const dt = Math.min(0.04, Math.max(0.008, (now - last) / 1000));
      last = now;
      const lerp = 1 - Math.exp(-14 * dt);
      _rsWaveLevel += (_rsTargetWaveLevel - _rsWaveLevel) * lerp;
      _rsWavePhase += dt * (1.45 + _rsWaveLevel * 0.72);
      const nextPos = _rsDragging
        ? _rsTargetPos
        : _rsAnimPos + (_rsTargetPos - _rsAnimPos) * (1 - Math.exp(-18 * dt));
      if (Math.abs(nextPos - _rsAnimPos) > 0.0005) {
        _applyRsRailDom(Math.abs(_rsTargetPos - nextPos) < 0.002 ? _rsTargetPos : nextPos);
      }
      _drawReasoningWaveFrame();
      _rsWaveRaf = requestAnimationFrame(tick);
    };
    _drawReasoningWaveFrame();
    _rsWaveRaf = requestAnimationFrame(tick);
  }

  function buildReasoningSliderHtml() {
    const cur = String(agentState.reasoningEffort || "auto");
    const isAuto = cur === "auto";
    const stopIdx = reasoningStopIndex(cur);
    const visualPos = stopIdx >= 0 ? stopIdx : 2;
    const meta = reasoningMeta(cur);

    _rsAnimPos = visualPos;
    _rsTargetPos = visualPos;
    _rsWaveLevel = visualPos;
    _rsTargetWaveLevel = visualPos;

    const stagesHtml = REASONING_ALL_STOPS.map((s, i) => {
      const active = !isAuto && stopIdx === i;
      return `<button type="button" class="ag-rs-stage${active ? " is-active" : ""}" data-rs-stop="${esc(s.value)}" data-stage-i="${i}" aria-pressed="${active}">${esc(s.label)}</button>`;
    }).join("");

    return `
      <div class="ag-rs-card${isAuto ? " is-auto" : ""}${cur === "off" ? " is-off" : ""}" id="agentReasoningCard" data-idx="${meta.valIdx}" data-effort="${esc(cur)}">
        <div class="ag-rs-head">
          <div class="ag-rs-readout" id="agentRsReadout">
            <strong class="ag-rs-title" id="agentRsTitle">${esc(meta.title)}</strong>
            <span class="ag-rs-sep" aria-hidden="true">·</span>
            <span class="ag-rs-desc" id="agentRsSub">${esc(meta.desc)}</span>
          </div>
          <button type="button" class="ag-rs-auto-btn${isAuto ? " is-on" : ""}" data-rs-reset="1" aria-pressed="${isAuto}" title="跟随当前模型原生默认思考深度">自动</button>
        </div>

        <div class="ag-rs-scope" id="agentRsScope" title="左右拖动波形或滚动鼠标滚轮调节思考深度">
          <canvas class="ag-rs-wave" id="agentRsWave"></canvas>
          <span class="ag-rs-hz" id="agentRsHz">${esc(meta.hz)}</span>
        </div>

        <div class="ag-rs-deck-wrap" id="agentRsTrack" style="--rs-pos:${visualPos}" role="slider" tabindex="0" aria-label="思考深度" aria-valuemin="0" aria-valuemax="${REASONING_ALL_STOPS.length - 1}" aria-valuenow="${meta.valIdx}" aria-valuetext="${esc(meta.title)}">
          <div class="ag-rs-rail">
            <div class="ag-rs-thumb" id="agentRsThumb" aria-hidden="true"></div>
            <div class="ag-rs-stages">${stagesHtml}</div>
          </div>
          <input type="range" class="ag-rs-range" id="agentRsRange" min="0" max="${REASONING_ALL_STOPS.length - 1}" step="1" value="${meta.valIdx}" tabindex="-1" aria-hidden="true">
        </div>
      </div>`;
  }

  function updateReasoningPopoverVisual(effort, { rawPos = null } = {}) {
    const card = $("agentReasoningCard");
    if (!card) return;
    const prevEffort = card.dataset.effort || "";
    const prevIdx = Number(card.dataset.idx ?? 2);
    const isAuto = effort === "auto";
    const stopIdx = reasoningStopIndex(effort);
    const meta = reasoningMeta(effort);
    const maxI = REASONING_ALL_STOPS.length - 1;
    const targetPos = rawPos !== null
      ? Math.max(0, Math.min(maxI, rawPos))
      : (stopIdx >= 0 ? stopIdx : 2);

    card.classList.toggle("is-auto", isAuto);
    card.classList.toggle("is-off", effort === "off");
    card.dataset.idx = String(meta.valIdx);
    card.dataset.effort = effort;

    const titleEl = $("agentRsTitle");
    const subEl = $("agentRsSub");
    const hzEl = $("agentRsHz");
    const readoutEl = $("agentRsReadout");
    if (titleEl) titleEl.textContent = meta.title;
    if (subEl) subEl.textContent = meta.desc;
    if (hzEl) hzEl.textContent = meta.hz;
    if (readoutEl && prevEffort && prevEffort !== effort) {
      const dirClass = meta.valIdx >= prevIdx ? "is-shift-up" : "is-shift-down";
      readoutEl.classList.remove("is-shift-up", "is-shift-down");
      void readoutEl.offsetWidth;
      readoutEl.classList.add(dirClass);
    }

    const autoBtn = card.querySelector("[data-rs-reset]");
    if (autoBtn) {
      autoBtn.classList.toggle("is-on", isAuto);
      autoBtn.setAttribute("aria-pressed", String(isAuto));
    }

    const trackWrap = $("agentRsTrack");
    if (trackWrap) {
      trackWrap.setAttribute("aria-valuenow", String(meta.valIdx));
      trackWrap.setAttribute("aria-valuetext", meta.title);
    }
    const rangeEl = $("agentRsRange");
    if (rangeEl) rangeEl.value = String(meta.valIdx);

    _rsTargetPos = targetPos;
    _rsTargetWaveLevel = targetPos;
    if (rawPos !== null || window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches) {
      _applyRsRailDom(targetPos);
      if (window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches) {
        _rsWaveLevel = targetPos;
        _drawReasoningWaveFrame();
      }
    } else if (isAuto) {
      _applyRsRailDom(targetPos);
    }
  }

  // 6-Scene 3D Surging Particle VFX Engine for Browser Input Mode & Execution Permission Popovers
  const _MP_BIO_PTS = (() => {
    const pts = [];
    for (let ring = 1; ring <= 11; ring++) {
      const count = 13 + ring * 5;
      for (let k = 0; k < count; k++) {
        const a = (k / count) * Math.PI * 2;
        const r = ring * 0.088;
        const warp = Math.sin(a * 2 + ring * 0.42) * 0.088 + Math.cos(a * 3 - ring * 0.28) * 0.042;
        const nx = Math.cos(a) * (r + warp) * 1.56;
        const ny = Math.sin(a) * (r + warp) * 0.80;
        pts.push({ nx, ny, dist: Math.hypot(nx, ny), ring, a });
      }
    }
    return pts;
  })();

  const _MP_SPEED_PTS = Array.from({ length: 92 }, (_, i) => ({
    a: ((i * 137.508) % 360) * (Math.PI / 180),
    z: ((i * 17.3) % 100) / 100,
    spd: 0.48 + (i % 9) * 0.075,
    rad: 0.7 + (i % 4) * 0.35,
  }));

  const _MP_VAULT_PTS = (() => {
    const pts = [];
    const n = 220;
    const golden = Math.PI * (3 - Math.sqrt(5));
    for (let i = 0; i < n; i++) {
      const y = 1 - (i / (n - 1)) * 2;
      const r = Math.sqrt(Math.max(0, 1 - y * y));
      const th = golden * i;
      const layer = i % 3 === 0 ? 0.68 : 1.0;
      pts.push({ x: Math.cos(th) * r * layer, y: y * layer, z: Math.sin(th) * r * layer, inner: layer < 0.9 });
    }
    return pts;
  })();

  const _MP_STREAM_PTS = Array.from({ length: 168 }, (_, i) => ({
    u: ((i * 29.7) % 100) / 100,
    lane: ((i % 11) - 5) / 5,
    spd: 0.14 + (i % 7) * 0.022,
    ph: i * 1.13,
    sz: 0.75 + (i % 4) * 0.38,
  }));

  let _mpRaf = 0;
  let _mpActiveScene = "";
  let _mpBaseOpt = null;
  let _mpTilt = { tx: 0, ty: 0, cx: 0, cy: 0 };

  function _stopModePreviewAnim() {
    if (_mpRaf) {
      cancelAnimationFrame(_mpRaf);
      _mpRaf = 0;
    }
    _mpActiveScene = "";
    _mpBaseOpt = null;
    _mpTilt = { tx: 0, ty: 0, cx: 0, cy: 0 };
  }

  function _setModeStageMeta(opt) {
    if (!opt) return;
    _mpActiveScene = opt.scene || "";
    const stage = $("agentMpStage");
    if (stage) stage.dataset.tone = opt.tone || "";
    const titleEl = $("agentMpTitle");
    const microEl = $("agentMpMicro");
    const specEl = $("agentMpSpec");
    if (titleEl) titleEl.textContent = opt.title || "";
    if (microEl) microEl.textContent = opt.micro || "";
    if (specEl) specEl.textContent = opt.spec || "";
  }

  function _drawModeVfxFrame(t) {
    const stage = $("agentMpStage");
    const cv = $("agentMpCanvas");
    if (!stage || !cv) return;
    const ctx = cv.getContext("2d");
    if (!ctx) return;
    const r = cv.getBoundingClientRect();
    if (r.width < 12 || r.height < 12) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const tw = Math.round(r.width * dpr);
    const th = Math.round(r.height * dpr);
    if (cv.width !== tw || cv.height !== th) { cv.width = tw; cv.height = th; }
    const w = r.width;
    const h = r.height;

    _mpTilt.cx += (_mpTilt.tx - _mpTilt.cx) * 0.10;
    _mpTilt.cy += (_mpTilt.ty - _mpTilt.cy) * 0.10;

    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);
    ctx.globalCompositeOperation = "lighter";

    const scene = _mpActiveScene;
    const cx = w * 0.56 + _mpTilt.cx * 7;
    const cy = h * 0.50 + _mpTilt.cy * 4;

    if (scene === "input:human") {
      // Surging 3D Biometric Fingerprint Particle Ocean (zero wireframe rings)
      const sc = Math.min(w * 0.38, h * 0.72);
      const bg = ctx.createRadialGradient(cx, cy, 4, cx, cy, sc * 1.7);
      bg.addColorStop(0, "rgba(99,102,241,0.34)");
      bg.addColorStop(0.55, "rgba(56,189,248,0.12)");
      bg.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = bg; ctx.fillRect(0, 0, w, h);

      const wavePos = (t * 0.44) % 1.45;
      const waveFade = Math.max(0, 1 - wavePos / 1.45);
      const sweepX = ((t * 0.28) % 1.45 - 0.22) * w;
      const sg = ctx.createLinearGradient(sweepX - 58, 0, sweepX + 58, 0);
      sg.addColorStop(0, "rgba(129,140,248,0)");
      sg.addColorStop(0.5, "rgba(129,140,248,0.11)");
      sg.addColorStop(1, "rgba(129,140,248,0)");
      ctx.fillStyle = sg; ctx.fillRect(sweepX - 58, 0, 116, h);

      for (let i = 0; i < _MP_BIO_PTS.length; i++) {
        const pt = _MP_BIO_PTS[i];
        const zW = Math.sin(pt.dist * 7.5 - t * 2.1 + pt.a * 0.8) * 0.82 + Math.cos(pt.nx * 3.1 - t * 1.1) * 0.18;
        const persp = 1 + zW * 0.055;
        const px = cx + (pt.nx * persp + _mpTilt.cx * (zW + 1) * 0.05) * sc;
        const py = cy + ((pt.ny * 0.92 - zW * 0.062) * persp + _mpTilt.cy * (zW + 1) * 0.035) * sc;
        const wS = Math.max(0, 1 - Math.abs(pt.dist - wavePos * 1.25) * 3.8) * (0.35 + 0.65 * waveFade);
        const bS = Math.max(0, 1 - Math.abs(px - sweepX) / 46);
        const en = Math.min(1, wS * 0.88 + bS * 0.72);
        const dp = (zW + 1) * 0.5;
        const rad = 0.82 + dp * 0.92 + en * 1.15;
        const al = 0.18 + dp * 0.27 + en * 0.55;
        if (en > 0.28) {
          ctx.beginPath(); ctx.arc(px, py, rad * 2.45, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(165,180,252,${(en * 0.23).toFixed(3)})`; ctx.fill();
        }
        ctx.beginPath(); ctx.arc(px, py, rad, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(${en > 0.44 ? "238,242,255" : (pt.ring % 2 === 0 ? "165,180,252" : "125,211,252")},${Math.min(0.98, al).toFixed(3)})`;
        ctx.fill();
      }
    } else if (scene === "input:fast") {
      // 3D Hyperspeed Optical Tunnel + Precision Coordinate Lock Nodes
      const vx = w * 0.60 + _mpTilt.cx * 14;
      const vy = h * 0.48 + _mpTilt.cy * 8;
      const bg = ctx.createRadialGradient(vx, vy, 2, vx, vy, w * 0.58);
      bg.addColorStop(0, "rgba(56,189,248,0.34)");
      bg.addColorStop(0.5, "rgba(37,99,235,0.14)");
      bg.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = bg; ctx.fillRect(0, 0, w, h);

      for (let i = 0; i < _MP_SPEED_PTS.length; i++) {
        const s = _MP_SPEED_PTS[i];
        const z = (s.z + t * s.spd) % 1;
        const p1 = Math.pow(z, 1.9);
        const p0 = Math.pow(Math.max(0, z - 0.09), 1.9);
        const rx = w * 0.62, ry = h * 0.78;
        const x1 = vx + Math.cos(s.a) * p1 * rx;
        const y1 = vy + Math.sin(s.a) * p1 * ry;
        const x0 = vx + Math.cos(s.a) * p0 * rx;
        const y0 = vy + Math.sin(s.a) * p0 * ry;
        const al = Math.sin(z * Math.PI) * 0.85;
        if (al < 0.04) continue;
        ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1);
        ctx.strokeStyle = `rgba(${z > 0.62 ? "224,242,254" : "96,165,250"},${(al * 0.78).toFixed(3)})`;
        ctx.lineWidth = 0.75 + p1 * 1.45;
        ctx.lineCap = "round";
        ctx.stroke();

        ctx.beginPath(); ctx.arc(x1, y1, s.rad * (0.55 + p1 * 1.15), 0, Math.PI * 2);
        ctx.fillStyle = `rgba(240,249,255,${Math.min(0.96, al * 1.05).toFixed(3)})`;
        ctx.fill();
      }
    } else if (scene === "input:auto") {
      // Dual-Realm Adaptive Particle Split (Left: surging biometric droplets | Right: blazing cyan pulses)
      const splitX = w * 0.54 + _mpTilt.cx * 5;
      const gL = ctx.createRadialGradient(w * 0.28, h * 0.5, 4, w * 0.28, h * 0.5, w * 0.44);
      gL.addColorStop(0, "rgba(20,184,166,0.28)");
      gL.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = gL; ctx.fillRect(0, 0, w, h);

      const gR = ctx.createRadialGradient(w * 0.80, h * 0.5, 4, w * 0.80, h * 0.5, w * 0.40);
      gR.addColorStop(0, "rgba(56,189,248,0.26)");
      gR.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = gR; ctx.fillRect(0, 0, w, h);

      // Soft optical prism divider sheen
      const pg = ctx.createLinearGradient(splitX - 18, 0, splitX + 18, 0);
      pg.addColorStop(0, "rgba(94,234,212,0)");
      pg.addColorStop(0.5, "rgba(186,230,253,0.22)");
      pg.addColorStop(1, "rgba(56,189,248,0)");
      ctx.fillStyle = pg; ctx.fillRect(splitX - 18, 0, 36, h);

      // Left realm: undulating biometric cluster
      const lcx = w * 0.30 + _mpTilt.cx * 5, lcy = h * 0.52 + _mpTilt.cy * 3;
      const lsc = h * 0.56;
      for (let i = 0; i < _MP_BIO_PTS.length; i += 2) {
        const pt = _MP_BIO_PTS[i];
        const zW = Math.sin(pt.dist * 7.2 - t * 2.0 + pt.a) * 0.85;
        const px = lcx + pt.nx * 0.72 * lsc;
        const py = lcy + (pt.ny * 0.86 - zW * 0.065) * lsc;
        if (px > splitX - 2) continue;
        const dp = (zW + 1) * 0.5;
        const en = Math.max(0, 1 - Math.abs(pt.dist - ((t * 0.45) % 1.4)) * 3.5);
        const rad = 0.8 + dp * 0.85 + en * 0.95;
        if (en > 0.32) {
          ctx.beginPath(); ctx.arc(px, py, rad * 2.3, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(94,234,212,${(en * 0.22).toFixed(3)})`; ctx.fill();
        }
        ctx.beginPath(); ctx.arc(px, py, rad, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(${en > 0.48 ? "204,251,241" : "94,234,212"},${(0.22 + dp * 0.28 + en * 0.48).toFixed(3)})`;
        ctx.fill();
      }
      // Right realm: rapid parallel DOM light packets streaking out of the prism
      for (let i = 0; i < 64; i++) {
        const s = _MP_STREAM_PTS[i];
        const u = (s.u + t * (s.spd * 2.4)) % 1;
        const px = splitX + 4 + u * (w - splitX);
        const py = h * 0.50 + s.lane * (h * 0.38) + _mpTilt.cy * 3;
        const al = Math.sin(u * Math.PI) * 0.82;
        ctx.beginPath(); ctx.moveTo(Math.max(splitX + 2, px - 14), py); ctx.lineTo(px, py);
        ctx.strokeStyle = `rgba(125,211,252,${(al * 0.65).toFixed(3)})`;
        ctx.lineWidth = 1.0 + s.sz * 0.35;
        ctx.stroke();
        ctx.beginPath(); ctx.arc(px, py, 0.9 + s.sz * 0.55, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(224,242,254,${Math.min(0.95, al * 1.1).toFixed(3)})`;
        ctx.fill();
      }
    } else if (scene === "exec:confirm_account") {
      // 3D Dual-Layer Rotating Titanium Vault Shield Dome (220 particles)
      const sc = Math.min(w * 0.32, h * 0.56);
      const bg = ctx.createRadialGradient(cx, cy, 4, cx, cy, sc * 1.9);
      bg.addColorStop(0, "rgba(148,163,184,0.28)");
      bg.addColorStop(0.55, "rgba(99,102,241,0.11)");
      bg.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = bg; ctx.fillRect(0, 0, w, h);

      const ryO = t * 0.36 + _mpTilt.cx * 0.45;
      const ryI = -t * 0.52 + _mpTilt.cx * 0.35;
      const rxT = 0.32 + _mpTilt.cy * 0.30;
      const cRx = Math.cos(rxT), sRx = Math.sin(rxT);
      const sweepY = Math.sin(t * 1.15) * 0.85;

      for (let i = 0; i < _MP_VAULT_PTS.length; i++) {
        const p = _MP_VAULT_PTS[i];
        const ang = p.inner ? ryI : ryO;
        const cA = Math.cos(ang), sA = Math.sin(ang);
        const x1 = p.x * cA - p.z * sA;
        const z1 = p.x * sA + p.z * cA;
        const y2 = p.y * cRx - z1 * sRx;
        const z2 = p.y * sRx + z1 * cRx;
        const persp = 1.65 / (2.35 - z2);
        const px = cx + x1 * sc * 1.48 * persp;
        const py = cy + y2 * sc * 0.92 * persp;
        const depth = Math.max(0, Math.min(1, (z2 + 1) * 0.5));
        const band = Math.max(0, 1 - Math.abs(p.y - sweepY) * 2.8);
        const rad = (p.inner ? 0.72 : 0.92) + depth * 0.95 + band * 0.85;
        const al = 0.14 + depth * 0.38 + band * 0.45;
        if (band > 0.38 && depth > 0.45) {
          ctx.beginPath(); ctx.arc(px, py, rad * 2.3, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(226,232,240,${(band * 0.22).toFixed(3)})`; ctx.fill();
        }
        ctx.beginPath(); ctx.arc(px, py, rad, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(${band > 0.48 ? "248,250,252" : (p.inner ? "165,180,252" : "203,213,225")},${Math.min(0.95, al).toFixed(3)})`;
        ctx.fill();
      }
    } else if (scene === "exec:confirm_publish") {
      // 3D Warm Champagne Drafting Starlight Stream pausing before a luminous optical Publish Gate
      const gateX = w * 0.77 + _mpTilt.cx * 5;
      const gBg = ctx.createRadialGradient(gateX, h * 0.5, 4, gateX, h * 0.5, w * 0.48);
      gBg.addColorStop(0, "rgba(251,191,36,0.26)");
      gBg.addColorStop(0.55, "rgba(217,119,6,0.09)");
      gBg.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = gBg; ctx.fillRect(0, 0, w, h);

      // Luminous vertical optical gate curtain
      const gg = ctx.createLinearGradient(gateX - 18, 0, gateX + 18, 0);
      gg.addColorStop(0, "rgba(251,191,36,0)");
      gg.addColorStop(0.5, "rgba(253,230,138,0.34)");
      gg.addColorStop(1, "rgba(251,191,36,0)");
      ctx.fillStyle = gg; ctx.fillRect(gateX - 18, 8, 36, h - 16);

      ctx.beginPath(); ctx.moveTo(gateX, 12); ctx.lineTo(gateX, h - 12);
      ctx.strokeStyle = "rgba(254,243,199,0.52)";
      ctx.lineWidth = 1.2;
      ctx.stroke();

      for (let i = 0; i < _MP_STREAM_PTS.length; i++) {
        const s = _MP_STREAM_PTS[i];
        const rawU = (s.u + t * s.spd) % 1;
        // Ease-out deceleration as particles glide up to the publish checkpoint
        const eased = 1 - Math.pow(1 - rawU, 2.4);
        const px = 8 + eased * (gateX - 16);
        const wave = Math.sin(eased * 6.5 - t * 1.9 + s.ph) * (9 * (1 - eased * 0.55));
        const py = h * 0.50 + s.lane * (h * 0.34) * (1 - eased * 0.32) + wave + _mpTilt.cy * 4;
        const nearGate = Math.pow(eased, 2.2);
        const fadeOut = rawU > 0.88 ? (1 - rawU) / 0.12 : Math.min(1, rawU / 0.12);
        const rad = s.sz * (0.75 + nearGate * 0.85);
        const al = (0.24 + nearGate * 0.68) * fadeOut;
        if (nearGate > 0.45) {
          ctx.beginPath(); ctx.arc(px, py, rad * 2.4, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(251,191,36,${(nearGate * 0.22 * fadeOut).toFixed(3)})`; ctx.fill();
        }
        ctx.beginPath(); ctx.arc(px, py, rad, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(${nearGate > 0.58 ? "254,249,195" : "252,211,77"},${Math.min(0.96, al).toFixed(3)})`;
        ctx.fill();
      }
    } else {
      // exec:auto — 3D 3-Lane Parallel Matrix Particle Surge (Solo Mode)
      const bg = ctx.createRadialGradient(w * 0.55, h * 0.5, 4, w * 0.55, h * 0.5, w * 0.58);
      bg.addColorStop(0, "rgba(16,185,129,0.32)");
      bg.addColorStop(0.55, "rgba(56,189,248,0.12)");
      bg.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = bg; ctx.fillRect(0, 0, w, h);

      const lanes = [h * 0.26, h * 0.50, h * 0.74];
      for (let i = 0; i < _MP_STREAM_PTS.length; i++) {
        const s = _MP_STREAM_PTS[i];
        const li = i % 3;
        const u = (s.u + t * (s.spd * 1.45 + li * 0.03)) % 1;
        const px = u * w;
        const env = Math.sin(u * Math.PI);
        const swell = Math.sin(u * 8.5 - t * (2.3 + li * 0.35) + li * 2.1);
        const py = lanes[li] + swell * (7.5 * env) + (s.lane * 5.5) + _mpTilt.cy * (li - 1) * 3;
        const crest = (swell + 1) * 0.5;
        const pulse = Math.max(0, 1 - Math.abs(u - ((t * 0.42 + li * 0.33) % 1)) * 5.5);
        const en = Math.min(1, crest * 0.45 + pulse * 0.85);
        const rad = 0.75 + s.sz * 0.62 + en * 0.95;
        const al = (0.20 + en * 0.74) * Math.min(1, env * 2.2);
        if (pulse > 0.32) {
          ctx.beginPath(); ctx.arc(px, py, rad * 2.5, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(110,231,183,${(pulse * 0.24).toFixed(3)})`; ctx.fill();
        }
        ctx.beginPath(); ctx.arc(px, py, rad, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(${en > 0.55 ? "220,252,231" : (li === 1 ? "94,234,212" : "110,231,183")},${Math.min(0.96, al).toFixed(3)})`;
        ctx.fill();
      }
    }

    ctx.restore();
  }

  function _startModePreviewLoop() {
    if (_mpRaf) { cancelAnimationFrame(_mpRaf); _mpRaf = 0; }
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    if (reduced) {
      requestAnimationFrame(() => _drawModeVfxFrame(1.6));
      return;
    }
    const tick = (now) => {
      if (pop.hidden || (openKind !== "inputMode" && openKind !== "execMode") || !$("agentMpCanvas")) {
        _mpRaf = 0;
        return;
      }
      if (!document.hidden) _drawModeVfxFrame(now * 0.001);
      _mpRaf = requestAnimationFrame(tick);
    };
    _drawModeVfxFrame(performance.now() * 0.001);
    _mpRaf = requestAnimationFrame(tick);
  }

  function closeComposerPop() {
    _stopReasoningAnim();
    _stopModePreviewAnim();
    if (!openKind && pop.hidden) return;
    openKind = "";
    pop.hidden = true;
    pop.innerHTML = "";
    box.querySelectorAll("[data-cpop]").forEach((b) => b.setAttribute("aria-expanded", "false"));
  }
  window.closeAgentComposerPop = closeComposerPop;

  function modelCapabilityTag(m) {
    const hay = `${m.id || ""} ${m.label || ""}`.toLowerCase();
    if (/vision|vl|视觉|gpt-4o|gpt-4\.1|gpt-5|gpt-6|claude-(3|4|sonnet|opus)|gemini|kimi-latest|glm-4v|doubao.*seed/i.test(hay)) {
      return `<span class="ag-cpop-tag">视觉</span>`;
    }
    if (/reasoner|r1|o1|o3|o4|qwq|thinking|推理/i.test(hay)) {
      return `<span class="ag-cpop-tag is-reason">推理</span>`;
    }
    return "";
  }

  function buildModelMenuHtml() {
    const list = getAgentProviders();
    const visible = list.filter((p) => p.has_api_key || p.is_local || p.id === agentState.provider);
    const activeVal = `${agentState.provider}::${agentState.model}`;
    const sections = visible.map((p) => {
      const models = Array.isArray(p.models) ? [...p.models] : [];
      if (p.id === agentState.provider && agentState.model && !models.some((m) => m.id === agentState.model)) {
        models.unshift({ id: agentState.model, label: agentState.modelLabel || agentState.model });
      }
      const logo = window.ProviderHub?.miniLogoHtml
        ? window.ProviderHub.miniLogoHtml(p, 13)
        : `<svg class="i" aria-hidden="true"><use href="#i-brain"></use></svg>`;
      const lat = p.last_test_ok && p.last_latency_ms
        ? `<span class="ag-cpop-lat">${Math.round(Number(p.last_latency_ms))}ms</span>`
        : "";
      const rows = models.map((m) => {
        const val = `${p.id}::${m.id}`;
        const on = val === activeVal;
        const cleanLabel = String(m.label || m.id).replace(/\s*[（(](?:视觉|推理)[)）]\s*$/u, "");
        return `
          <button type="button" class="ag-cpop-model${on ? " is-active" : ""}" role="option" aria-selected="${on}" data-cpop-model="${esc(val)}">
            <span class="ag-cpop-mname" translate="no">${esc(cleanLabel)}</span>
            ${modelCapabilityTag(m)}
            <svg class="i ag-cpop-chk" aria-hidden="true"><use href="#i-check"></use></svg>
          </button>`;
      }).join("");
      return `
        <div class="ag-cpop-group">
          <div class="ag-cpop-ghead">
            <span class="ag-cpop-glogo" aria-hidden="true">${logo}</span>
            <span class="ag-cpop-gtitle" translate="no">${esc(p.name)}</span>
            ${lat}
          </div>
          ${rows}
        </div>`;
    }).join("");

    return `
      <div class="ag-cpop-scroll">${sections}</div>
      <div class="ag-cpop-foot">
        <button type="button" class="ag-cpop-foot-btn" data-cpop-manage-keys="1">
          <svg class="i" aria-hidden="true"><use href="#i-plus"></use></svg>
          <span>管理 / 导入 API-Key</span>
        </button>
      </div>`;
  }

  function buildRichModeMenuHtml(headerTitle, options, currentVal, attrName) {
    const curOpt = options.find((o) => o.value === currentVal) || options[0];
    _mpBaseOpt = curOpt;
    _mpActiveScene = curOpt.scene || "";
    const items = options.map((opt) => {
      const on = opt.value === currentVal;
      return `
        <button type="button" class="ag-cpop-opt${on ? " is-active" : ""}" role="option" aria-selected="${on}" ${attrName}="${esc(opt.value)}" data-tone="${esc(opt.tone || "")}" data-scene="${esc(opt.scene || "")}">
          <span class="ag-cpop-opt-ico" aria-hidden="true"><svg class="i"><use href="${opt.icon}"></use></svg></span>
          <span class="ag-cpop-opt-body">
            <span class="ag-cpop-opt-top">
              <strong>${esc(opt.title)}</strong>
              ${opt.badge ? `<span class="ag-cpop-rec">${esc(opt.badge)}</span>` : ""}
            </span>
            <small>${esc(opt.desc)}</small>
          </span>
          <svg class="i ag-cpop-chk" aria-hidden="true"><use href="#i-check"></use></svg>
        </button>`;
    }).join("");
    return `
      <div class="ag-mp-stage" id="agentMpStage" data-tone="${esc(curOpt.tone || "")}">
        <canvas class="ag-mp-canvas" id="agentMpCanvas" aria-hidden="true"></canvas>
        <div class="ag-mp-hud">
          <span class="ag-mp-cat">${esc(headerTitle)}</span>
          <span class="ag-mp-spec" id="agentMpSpec">${esc(curOpt.spec || "")}</span>
        </div>
        <div class="ag-mp-focus">
          <strong id="agentMpTitle">${esc(curOpt.title)}</strong>
          <span id="agentMpMicro">${esc(curOpt.micro || "")}</span>
        </div>
      </div>
      <div class="ag-cpop-opts">${items}</div>`;
  }

  function openComposerPop(kind, triggerBtn) {
    if (openKind === kind && !pop.hidden) {
      closeComposerPop();
      return;
    }
    _stopReasoningAnim();
    _stopModePreviewAnim();
    openKind = kind;
    box.querySelectorAll("[data-cpop]").forEach((b) => b.setAttribute("aria-expanded", String(b === triggerBtn)));
    pop.dataset.kind = kind;
    if (kind === "model") {
      pop.innerHTML = buildModelMenuHtml();
    } else if (kind === "inputMode") {
      const cur = ["auto", "fast", "human"].includes(agentState.inputMode) ? agentState.inputMode : "auto";
      pop.innerHTML = buildRichModeMenuHtml("浏览器操控方式", INPUT_OPTIONS, cur, "data-cpop-input");
    } else if (kind === "execMode") {
      const cur = ["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account";
      pop.innerHTML = buildRichModeMenuHtml("安全执行权限", EXEC_OPTIONS, cur, "data-cpop-exec");
    } else if (kind === "reasoning") {
      pop.innerHTML = buildReasoningSliderHtml();
    }
    pop.hidden = false;
    if (kind === "reasoning") {
      _startReasoningWaveLoop();
    } else if (kind === "inputMode" || kind === "execMode") {
      _startModePreviewLoop();
    }

    // Align horizontally over the clicked trigger while clamping cleanly inside the composer box.
    const boxRect = box.getBoundingClientRect();
    const btnRect = triggerBtn.getBoundingClientRect();
    const popW = pop.offsetWidth || 274;
    if (kind === "model") {
      pop.style.left = "8px";
      pop.style.right = "auto";
    } else {
      const idealLeft = btnRect.right - boxRect.left - popW;
      const clampedLeft = Math.max(8, Math.min(boxRect.width - popW - 8, idealLeft));
      pop.style.left = `${Math.round(clampedLeft)}px`;
      pop.style.right = "auto";
    }
  }

  box.addEventListener("click", (e) => {
    const trig = e.target.closest("[data-cpop]");
    if (trig) {
      e.stopPropagation();
      openComposerPop(trig.dataset.cpop, trig);
      return;
    }
    const modelBtn = e.target.closest("[data-cpop-model]");
    if (modelBtn) {
      const val = modelBtn.dataset.cpopModel;
      closeComposerPop();
      const sel = $("agentModelSelect");
      if (sel) {
        if (![...sel.options].some((o) => o.value === val)) {
          const opt = document.createElement("option");
          opt.value = val;
          sel.appendChild(opt);
        }
        sel.value = val;
        sel.onchange?.({ target: sel });
      }
      return;
    }
    const manageBtn = e.target.closest("[data-cpop-manage-keys]");
    if (manageBtn) {
      closeComposerPop();
      go("settings");
      window.openSettingsSection?.("ai");
      setTimeout(() => window.openAiProviderEditor?.("", { openPresets: true }), 80);
      return;
    }
    const inBtn = e.target.closest("[data-cpop-input]");
    if (inBtn) {
      const val = inBtn.dataset.cpopInput;
      closeComposerPop();
      const sel = $("agentInputModeSelect");
      if (sel) {
        sel.value = val;
        sel.onchange?.({ target: sel });
      }
      return;
    }
    const exBtn = e.target.closest("[data-cpop-exec]");
    if (exBtn) {
      const val = exBtn.dataset.cpopExec;
      closeComposerPop();
      const sel = $("agentModeSelect");
      if (sel) {
        sel.value = val;
        sel.onchange?.({ target: sel });
      }
      return;
    }
    const rsStopBtn = e.target.closest("[data-rs-stop]");
    if (rsStopBtn) {
      if (Date.now() - _rsLastPointerUpAt < 120) return;
      const val = rsStopBtn.dataset.rsStop;
      updateReasoningPopoverVisual(val);
      window.saveAgentReasoningEffort?.(val, { silent: true });
      return;
    }
    const rsResetBtn = e.target.closest("[data-rs-reset]");
    if (rsResetBtn) {
      updateReasoningPopoverVisual("auto");
      window.saveAgentReasoningEffort?.("auto", { silent: true });
      return;
    }
  });

  // Live hover preview & 3D pointer parallax for inputMode / execMode popovers
  pop.addEventListener("pointermove", (e) => {
    const stage = e.target.closest("#agentMpStage");
    if (stage) {
      const r = stage.getBoundingClientRect();
      if (r.width && r.height) {
        const nx = (e.clientX - r.left) / r.width;
        const ny = (e.clientY - r.top) / r.height;
        stage.style.setProperty("--mx", `${(nx * 100).toFixed(1)}%`);
        stage.style.setProperty("--my", `${(ny * 100).toFixed(1)}%`);
        _mpTilt.tx = (nx - 0.5) * 2;
        _mpTilt.ty = (ny - 0.5) * 2;
      }
      return;
    }
    const optBtn = e.target.closest(".ag-cpop-opt[data-scene]");
    if (optBtn && optBtn.dataset.scene !== _mpActiveScene) {
      const list = openKind === "inputMode" ? INPUT_OPTIONS : (openKind === "execMode" ? EXEC_OPTIONS : null);
      if (list) {
        const found = list.find((o) => o.scene === optBtn.dataset.scene);
        if (found) _setModeStageMeta(found);
      }
    }
  });
  pop.addEventListener("pointerleave", () => {
    _mpTilt.tx = 0;
    _mpTilt.ty = 0;
    if (_mpBaseOpt && (openKind === "inputMode" || openKind === "execMode")) {
      _setModeStageMeta(_mpBaseOpt);
    }
  });

  // Real-time continuous scrub-drag & wheel across both the live oscilloscope and 5-stop rail
  let _rsLastPointerUpAt = 0;
  let _rsDragHost = null;

  function _rsMetricsFromPointer(clientX, hostEl) {
    const el = hostEl || $("agentRsTrack");
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    const count = REASONING_ALL_STOPS.length;
    const pad = el.id === "agentRsScope" ? 8 : 3;
    const innerW = Math.max(1, rect.width - pad * 2);
    const ratio = Math.max(0, Math.min(1, (clientX - (rect.left + pad)) / innerW));
    const rawPos = el.id === "agentRsScope"
      ? ratio * (count - 1)
      : Math.max(0, Math.min(count - 1, ratio * count - 0.5));
    const nearestIdx = Math.round(rawPos);
    return { ratio, pos: rawPos, idx: nearestIdx, effort: REASONING_ALL_STOPS[nearestIdx].value };
  }

  pop.addEventListener("pointermove", (e) => {
    if (!_rsDragging) return;
    const m = _rsMetricsFromPointer(e.clientX, _rsDragHost);
    if (!m) return;
    _rsDragVal = m.effort;
    _rsDragRatio = m.ratio;
    updateReasoningPopoverVisual(m.effort, { rawPos: m.pos });
  });

  pop.addEventListener("pointerdown", (e) => {
    const host = e.target.closest("#agentRsScope, #agentRsTrack");
    if (!host) return;
    e.preventDefault();
    _rsDragging = true;
    _rsDragHost = host;
    const track = $("agentRsTrack");
    if (track) track.classList.add("is-dragging");
    try { host.setPointerCapture(e.pointerId); } catch (_) {}
    const m = _rsMetricsFromPointer(e.clientX, host);
    if (m) {
      _rsDragVal = m.effort;
      _rsDragRatio = m.ratio;
      updateReasoningPopoverVisual(m.effort, { rawPos: m.pos });
    }
  });

  function _finishRsDrag(e) {
    if (!_rsDragging) return;
    _rsDragging = false;
    _rsDragRatio = -1;
    _rsLastPointerUpAt = Date.now();
    const track = $("agentRsTrack");
    if (track) track.classList.remove("is-dragging");
    if (_rsDragHost && e && typeof e.pointerId === "number") {
      try { _rsDragHost.releasePointerCapture(e.pointerId); } catch (_) {}
    }
    _rsDragHost = null;
    const finalEffort = _rsDragVal || "medium";
    _rsDragVal = "";
    updateReasoningPopoverVisual(finalEffort);
    window.saveAgentReasoningEffort?.(finalEffort, { silent: true });
  }

  pop.addEventListener("pointerup", _finishRsDrag);
  pop.addEventListener("pointercancel", _finishRsDrag);

  pop.addEventListener("wheel", (e) => {
    if (!e.target.closest("#agentRsScope, #agentRsTrack")) return;
    e.preventDefault();
    const card = $("agentReasoningCard");
    const curEffort = card?.dataset.effort || "auto";
    const curIdx = curEffort === "auto" ? 2 : reasoningMeta(curEffort).valIdx;
    const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : -e.deltaY;
    const dir = delta > 0 ? 1 : -1;
    const nextIdx = Math.max(0, Math.min(REASONING_ALL_STOPS.length - 1, curIdx + dir));
    const nextVal = REASONING_ALL_STOPS[nextIdx].value;
    updateReasoningPopoverVisual(nextVal);
    window.saveAgentReasoningEffort?.(nextVal, { silent: true });
  }, { passive: false });

  pop.addEventListener("keydown", (e) => {
    const track = e.target.closest("#agentRsTrack");
    if (!track) return;
    const card = $("agentReasoningCard");
    const curEffort = card?.dataset.effort || "auto";
    let idx = reasoningMeta(curEffort).valIdx;
    if (e.key === "ArrowRight" || e.key === "ArrowUp") {
      e.preventDefault();
      idx = Math.min(REASONING_ALL_STOPS.length - 1, curEffort === "auto" ? 2 : idx + 1);
    } else if (e.key === "ArrowLeft" || e.key === "ArrowDown") {
      e.preventDefault();
      idx = Math.max(0, curEffort === "auto" ? 2 : idx - 1);
    } else if (e.key === "Home") {
      e.preventDefault();
      idx = 0;
    } else if (e.key === "End") {
      e.preventDefault();
      idx = REASONING_ALL_STOPS.length - 1;
    } else {
      return;
    }
    const nextVal = REASONING_ALL_STOPS[idx].value;
    updateReasoningPopoverVisual(nextVal);
    window.saveAgentReasoningEffort?.(nextVal, { silent: true });
  });

  pop.addEventListener("input", (e) => {
    if (e.target && e.target.id === "agentRsRange") {
      const idx = Math.max(0, Math.min(REASONING_ALL_STOPS.length - 1, Number(e.target.value) || 0));
      updateReasoningPopoverVisual(REASONING_ALL_STOPS[idx].value);
    }
  });

  pop.addEventListener("change", (e) => {
    if (e.target && e.target.id === "agentRsRange") {
      const idx = Math.max(0, Math.min(REASONING_ALL_STOPS.length - 1, Number(e.target.value) || 0));
      const val = REASONING_ALL_STOPS[idx].value;
      updateReasoningPopoverVisual(val);
      window.saveAgentReasoningEffort?.(val, { silent: true });
    }
  });

  window.openAgentReasoningPopover = () => {
    const btn = $("agentReasoningBtn");
    if (!btn) return;
    if (openKind !== "reasoning" || pop.hidden) {
      openComposerPop("reasoning", btn);
    }
  };

  document.addEventListener("click", (e) => {
    if (!pop.hidden && !pop.contains(e.target) && !e.target.closest("[data-cpop]")) {
      closeComposerPop();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !pop.hidden) {
      e.stopPropagation();
      closeComposerPop();
    }
  });
})();

$("agentModelSelect").onchange = async (e) => {
  const rawVal = e.target.value;
  if (rawVal === "__configure_new__") {
    renderComposerModelSelect();
    go("settings");
    window.openSettingsSection?.("ai");
    setTimeout(() => window.openAiProviderEditor?.("", { openPresets: true }), 80);
    return;
  }
  const prevProvider = agentState.provider;
  const prevModel = agentState.model;
  try {
    const cfg = await api("/agent/config", { method: "PUT", body: JSON.stringify({ model: rawVal }) });
    applyAgentConfigPayload(cfg);
  } catch (err) {
    agentState.provider = prevProvider;
    agentState.model = prevModel;
    syncAgentModeUI();
    toast(err?.message || "切换模型失败", true);
  }
};

function bindProviderFormEvents(scope) {
  const isSettings = scope === "settings";
  const provSel = $(isSettings ? "sAgentProvider" : "agentQuickProvider");
  const modSel = $(isSettings ? "sDeepseekModel" : "agentQuickModel");
  const customWrap = $(isSettings ? "sAgentCustomModelWrap" : "agentQuickCustomModelWrap");
  const customInput = $(isSettings ? "sAgentCustomModel" : "agentQuickCustomModel");
  if (provSel) {
    provSel.onchange = () => {
      syncProviderFormScope(scope, provSel.value);
    };
  }
  if (modSel) {
    modSel.onchange = () => {
      const provObj = findAgentProvider(provSel?.value);
      const hasFetched = Number(provObj?.fetched_count || 0) > 0;
      const hasCuratedPreset = Boolean(provObj?.preset_id) && Array.isArray(provObj?.models) && provObj.models.length > 0;
      const showCustom = (isCustomAgentProvider(provObj) && !hasFetched && !hasCuratedPreset) || modSel.value === "__custom__";
      if (customWrap) customWrap.hidden = !showCustom;
      if (showCustom && customInput) customInput.focus();
    };
  }
}
bindProviderFormEvents("settings");

function collectAgentFormPayload(scope) {
  const isSettings = scope === "settings";
  const prov = $(isSettings ? "sAgentProvider" : "agentQuickProvider")?.value || agentState.provider;
  const provObj = findAgentProvider(prov);
  const isCustomProv = isCustomAgentProvider(provObj);
  const modVal = $(isSettings ? "sDeepseekModel" : "agentQuickModel")?.value || "";
  const customWrap = $(isSettings ? "sAgentCustomModelWrap" : "agentQuickCustomModelWrap");
  const customVisible = customWrap ? !customWrap.hidden : true;
  const customMod = ($(isSettings ? "sAgentCustomModel" : "agentQuickCustomModel")?.value || "").trim();
  const useCustom = modVal === "__custom__" || (isCustomProv && customVisible && Boolean(customMod));
  const finalModel = useCustom ? customMod : modVal;
  if (!finalModel) {
    throw new Error("请填写自定义模型名称（Model ID）");
  }
  const baseUrl = ($(isSettings ? "sAgentBaseUrl" : "agentQuickBaseUrl")?.value || "").trim();
  const keyInput = $(isSettings ? "sDeepseekKey" : "agentQuickKey");
  const rawKey = (keyInput?.value || "").trim();
  const modeVal = isSettings ? ($("sAgentDefaultMode")?.value || agentState.mode) : agentState.mode;
  const customName = isSettings && isCustomProv ? ($("sAgentCustomName")?.value || "").trim() : undefined;
  const customProtocol = isSettings && canEditAgentProtocol(provObj) ? $("sAgentCustomProtocol")?.value : undefined;
  return { prov, finalModel, baseUrl, rawKey, keyInput, modeVal, customName, customProtocol };
}

async function saveAgentProviderFrom(scope, { activate = true } = {}) {
  const hintEl = $(scope === "settings" ? "sAgentTestResult" : "agentQuickHintText");
  try {
    const { prov, finalModel, baseUrl, rawKey, keyInput, modeVal, customName, customProtocol } = collectAgentFormPayload(scope);
    const body = {
      provider: prov,
      base_url: baseUrl,
      api_key: rawKey || undefined,
      model: finalModel,
      mode: modeVal,
      activate,
    };
    if (customName) body.name = customName;
    if (customProtocol) body.protocol = customProtocol;
    const cfg = await api("/agent/config", {
      method: "PUT",
      body: JSON.stringify(body),
    });
    if (keyInput) keyInput.value = "";
    if (scope === "settings") {
      window.ProviderHub?.clearDirty?.();
      agentState.editorExpanded = false;
      window.ProviderHub?.flash?.(prov);
    }
    applyAgentConfigPayload(cfg);
    const savedProv = findAgentProvider(prov);
    const msg = activate
      ? `✓ 已启用 ${cfg.provider_name}（${cfg.model_label || cfg.model}${cfg.masked_key ? " · " + cfg.masked_key : ""}）`
      : `✓ 已保存「${savedProv.name}」备用线路参数（当前仍使用 ${cfg.provider_name}）`;
    if (hintEl) hintEl.textContent = msg;
    toast(activate ? `${cfg.provider_name} 接口配置已保存并启用` : `${savedProv.name} 参数已保存`);
    if (scope === "quick" && cfg.has_api_key && $("agentQuickCfg")) $("agentQuickCfg").hidden = true;
  } catch (err) {
    if (hintEl) hintEl.textContent = `✕ ${err.message}`;
    toast(err.message, true);
  }
}

async function testAgentProviderFrom(scope, btn) {
  const hintEl = $(scope === "settings" ? "sAgentTestResult" : "agentQuickHintText");
  const labelNode = btn.querySelector("span") || btn;
  btn.disabled = true;
  const orig = labelNode.textContent;
  labelNode.textContent = "测速中…";
  try {
    const { prov, finalModel, baseUrl, rawKey, customProtocol } = collectAgentFormPayload(scope);
    const res = await api("/agent/test", {
      method: "POST",
      body: JSON.stringify({
        provider: prov,
        base_url: baseUrl,
        api_key: rawKey,
        model: finalModel,
        protocol: customProtocol || undefined,
      }),
    });
    if (res?.config) applyAgentConfigPayload(res.config);
    const unsavedNote = res?.telemetry_saved === false ? "（使用未保存的参数，保存后生效）" : "";
    const msg = `✓ ${res.provider_name || prov} 接口连通正常（${res.model} · ${res.latency_ms}ms）${unsavedNote}`;
    if (hintEl) hintEl.textContent = msg;
    toast(msg);
  } catch (err) {
    try {
      const latestCfg = await api("/agent/config");
      if (latestCfg) applyAgentConfigPayload(latestCfg);
    } catch (_) {}
    if (hintEl) hintEl.textContent = `✕ ${err.message}`;
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    labelNode.textContent = orig;
  }
}

async function fetchAgentModelsFrom(scope, btn) {
  const isSettings = scope === "settings";
  const hintEl = $(isSettings ? "sAgentTestResult" : "agentQuickHintText");
  const prov = $(isSettings ? "sAgentProvider" : "agentQuickProvider")?.value || agentState.provider;
  const baseUrl = ($(isSettings ? "sAgentBaseUrl" : "agentQuickBaseUrl")?.value || "").trim();
  const keyInput = $(isSettings ? "sDeepseekKey" : "agentQuickKey");
  const rawKey = (keyInput?.value || "").trim();
  const labelNode = btn.querySelector("span") || btn;
  btn.disabled = true;
  const orig = labelNode.textContent;
  labelNode.textContent = "拉取中…";
  try {
    const provObj = findAgentProvider(prov);
    const customProtocol = isSettings && canEditAgentProtocol(provObj) ? $("sAgentCustomProtocol")?.value : undefined;
    const res = await api("/agent/fetch-models", {
      method: "POST",
      body: JSON.stringify({
        provider: prov,
        base_url: baseUrl,
        api_key: rawKey,
        protocol: customProtocol,
      }),
    });
    if (keyInput && rawKey) keyInput.value = "";
    if (res.config && Array.isArray(res.config.providers)) {
      agentState.providers = res.config.providers;
    }
    const picked = $(isSettings ? "sDeepseekModel" : "agentQuickModel")?.value;
    const fetchedIds = new Set((res.models || []).map((m) => m.id));
    const preferMod = (picked && fetchedIds.has(picked)) ? picked : (res.models?.[0]?.id || "");
    syncProviderFormScope(scope, prov, preferMod);
    const otherScope = isSettings ? "quick" : "settings";
    const otherProv = $(otherScope === "settings" ? "sAgentProvider" : "agentQuickProvider")?.value;
    if (otherProv === prov) {
      syncProviderFormScope(otherScope, prov, preferMod);
    }
    syncAgentModeUI();
    const msg = `✓ 已从接口拉取 ${res.count} 个可用模型`;
    if (hintEl) hintEl.textContent = msg;
    toast(msg);
  } catch (err) {
    if (hintEl) hintEl.textContent = `✕ ${err.message}`;
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    labelNode.textContent = orig;
  }
}

$("sSaveDeepseekBtn").onclick = () => saveAgentProviderFrom("settings", { activate: true });
if ($("sSaveOnlyProviderBtn")) {
  $("sSaveOnlyProviderBtn").onclick = () => saveAgentProviderFrom("settings", { activate: false });
}
$("sTestDeepseekBtn").onclick = (e) => testAgentProviderFrom("settings", e.currentTarget);
$("sFetchModelsBtn").onclick = (e) => fetchAgentModelsFrom("settings", e.currentTarget);

$("agentSaveFlowBtn")?.addEventListener("click", async () => {
  const sid = String(agentState.sessionId || "").trim();
  if (!sid) return toast("当前还没有可固化的 AI 对话操作记录", true);
  if (typeof window.openScheduleModal !== "function") return toast("定时任务模块尚未就绪", true);
  const btn = $("agentSaveFlowBtn");
  btn.disabled = true;
  try {
    const res = await api(`/agent/sessions/${encodeURIComponent(sid)}/extract-flow`, { method: "POST" });
    const pids = Array.isArray(res?.profile_ids) && res.profile_ids.length ? res.profile_ids : (agentState.pinnedIds || []);
    await window.openScheduleModal({
      name: res?.name || "AI 固化多步动作流",
      action: "custom_flow",
      mode: "manual",
      target_type: pids.length ? "ids" : "all",
      target_ids: pids,
      task_config: {
        steps: Array.isArray(res?.steps) ? res.steps : [],
        ai_fallback: true,
        post_action: "hibernate",
      },
      permissions: { window_lifecycle: true, page_read: true, interact: true, publish: false },
    });
    toast(`已提取 ${res?.step_count || 0} 个确定性步骤（0 Token 复跑），可先单窗试跑再保存`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("agentResetBtn").onclick = async () => {
  ++historySelection;
  if (typeof clearPendingSessionUI === "function") clearPendingSessionUI({ bumpEpoch: true });
  if (agentState.streaming) await stopAgentStream();
  try {
    const res = await api("/agent/reset", { method: "POST", body: JSON.stringify({ session_id: agentState.sessionId }) });
    agentState.sessionId = res.session_id || "";
  } catch (_) {
    agentState.sessionId = "";
  }
  agentState.title = "新对话";
  agentState.pinnedIds = [];
  agentState.attachedEndpoints = [];
  agentState.attachedMedia = [];
  if (typeof renderPinnedWindowChips === "function") renderPinnedWindowChips();
  agentState.windowFrames.clear();
  agentState.activeMonitorPid = "";
  agentState.userChoseSingle = false;
  for (const pid of [...agentMonitorStreams.keys()]) teardownMonitorStream(pid);
  if ($("agentMonitorTabs")) $("agentMonitorTabs").dataset.sig = "";
  if ($("agentMonitorGrid")) $("agentMonitorGrid").dataset.sig = "";
  syncAgentModeUI();
  $("agentTimeline").replaceChildren();
  $("agentWelcome").hidden = false;
  syncAgentModeUI();
  $("agentLiveMonitor").hidden = true;
  if (!agentState.monitorHiddenByUser) syncRunningWindowsToMonitor();
  toast("已开启新对话");
};

