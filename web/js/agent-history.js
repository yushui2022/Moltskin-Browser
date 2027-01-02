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
    agentState.contextUsage = null;
    if (typeof renderAgentContextRing === "function") renderAgentContextRing();
    if (typeof window.refreshAgentContextUsage === "function") {
      window.refreshAgentContextUsage({ silent: true });
    }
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
    if (typeof window.refreshAgentContextUsage === "function") {
      window.refreshAgentContextUsage({ silent: true });
    }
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
if ($("helpCopyQqBtn")) $("helpCopyQqBtn").onclick = async () => {
  try {
    await navigator.clipboard.writeText("1107954733");
    toast("已复制 QQ 群号 1107954733");
  } catch (_) { toast("QQ 群号：1107954733"); }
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
      value: "human",
      short: "生物",
      title: "生物特征",
      desc: "全程拟人轨迹 · 更抗风控",
      tag: "BEZIER",
    },
    {
      value: "auto",
      short: "智能",
      title: "智能操控",
      desc: "高风控拟人 · 常规页极速",
      tag: "AUTO",
    },
    {
      value: "fast",
      short: "极速",
      title: "极速操控",
      desc: "毫秒级 DOM 直达操作",
      tag: "0.4ms",
    },
  ];

  const EXEC_OPTIONS = [
    {
      value: "confirm_account",
      short: "审批",
      title: "审批模式",
      desc: "账号与发布前均人工确认",
    },
    {
      value: "confirm_publish",
      short: "自动",
      title: "自动模式",
      desc: "自动填稿 · 仅发布前确认",
    },
    {
      value: "auto",
      short: "Solo",
      title: "Solo 模式",
      desc: "全程自主多窗并发执行",
    },
  ];

  function inputOptionIdx(val) {
    const i = INPUT_OPTIONS.findIndex((o) => o.value === val);
    return i >= 0 ? i : 1;
  }

  function execOptionIdx(val) {
    const i = EXEC_OPTIONS.findIndex((o) => o.value === val);
    return i >= 0 ? i : 0;
  }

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
    const effNow = card.dataset.effort || "auto";
    const isAuto = effNow === "auto";
    const lvl = _rsWaveLevel;

    // Subtle precision oscilloscope grid hairlines (neutral ink)
    const gr = isDark ? 226 : 30;
    const gg = isDark ? 232 : 41;
    const gb = isDark ? 240 : 59;
    ctx.strokeStyle = `rgba(${gr},${gg},${gb},${isDark ? 0.08 : 0.06})`;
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

    // Harmonized Swiss Mineral Ceramic waveform ink:
    // calm slate for auto/off/low -> Prussian mineral blue for medium -> Smoked Iris for high/xhigh
    let r = gr, g = gg, b = gb;
    if (!isAuto && (effNow === "high" || effNow === "xhigh" || lvl >= 2.6)) {
      r = isDark ? 178 : 94;
      g = isDark ? 163 : 75;
      b = isDark ? 226 : 142;
    } else if (!isAuto && (effNow === "medium" || lvl >= 1.6)) {
      r = isDark ? 108 : 44;
      g = isDark ? 164 : 82;
      b = isDark ? 220 : 130;
    }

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

    if (typeof window.syncAgentReasoningBtnVisual === "function") {
      window.syncAgentReasoningBtnVisual(effort);
    }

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

  // Minimalist Monochrome Ink Unified Execution Control Popover (1:1 Sibling of .ag-rs-card)
  // Scope modes: 0 = Bio B (Braun Halftone Biometric Dot-Field), 1 = Smart (Leica Rangefinder Dual-Phase Morph), 2 = Fast (Hypersonic Streaks + Target Reticle)
  let _ecRaf = 0;
  let _ecPhase = 0;
  let _ecBlend = 1;
  let _ecTargetBlend = 1;
  let _ecDragging = null; // null | { kind: "in"|"ex", host: Element, val: string, ratio: number }
  let _ecLastPointerUpAt = 0;

  function _stopExecControlAnim() {
    if (_ecRaf) {
      cancelAnimationFrame(_ecRaf);
      _ecRaf = 0;
    }
    _ecDragging = null;
  }

  function _ecClamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function _ecLerp(a, b, t) {
    return a + (b - a) * t;
  }

  function _drawExecControlScopeFrame(t) {
    const scope = $("agentEcScope");
    const cv = $("agentEcCanvas");
    if (!scope || !cv) return;
    const ctx = cv.getContext("2d");
    if (!ctx) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = scope.clientWidth || 290;
    const h = scope.clientHeight || 52;
    const cw = Math.round(w * dpr);
    const ch = Math.round(h * dpr);
    if (cv.width !== cw || cv.height !== ch) {
      cv.width = cw;
      cv.height = ch;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const isDark = document.documentElement.dataset.mode === "dark";
    const r = isDark ? 241 : 15;
    const g = isDark ? 245 : 23;
    const b = isDark ? 249 : 42;
    const rgba = (a) => `rgba(${r},${g},${b},${_ecClamp(a, 0, 1).toFixed(3)})`;
    const midY = h * 0.51;

    // Whisper-quiet precision vertical grid hairlines (identical to .ag-rs-scope)
    ctx.strokeStyle = rgba(isDark ? 0.055 : 0.042);
    ctx.lineWidth = 1;
    for (let i = 1; i <= 3; i++) {
      const gx = Math.round((w / 4) * i) + 0.5;
      ctx.beginPath();
      ctx.moveTo(gx, 6);
      ctx.lineTo(gx, h - 6);
      ctx.stroke();
    }

    // Subtle vertical scrub hairline while dragging across the scope well
    if (_ecDragging && _ecDragging.kind === "in" && _ecDragging.host === scope && _ecDragging.ratio >= 0) {
      const sx = 8 + (w - 16) * _ecDragging.ratio;
      ctx.strokeStyle = rgba(0.24);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(sx, 4);
      ctx.lineTo(sx, h - 4);
      ctx.stroke();
    }

    const bioW = _ecClamp(1 - _ecBlend, 0, 1);
    const autoW = _ecClamp(1 - Math.abs(_ecBlend - 1), 0, 1);
    const fastW = _ecClamp(_ecBlend - 1, 0, 1);

    // 1) BIO B: Braun Monochrome Halftone Biometric Dot-Field (30x6 precision ink micro-dots)
    if (bioW > 0.01) {
      const cols = 30;
      const rows = 6;
      const padX = 14;
      const padY = 9;
      const waveX = ((t * 0.38) % 1.4) - 0.2;
      for (let ri = 0; ri < rows; ri++) {
        const nr = ri / (rows - 1);
        const nrEnv = 0.45 + 0.55 * Math.sin(nr * Math.PI);
        for (let ci = 0; ci < cols; ci++) {
          const nc = ci / (cols - 1);
          const arch = Math.exp(-Math.pow((nc - 0.46) * 2.8, 2)) * (1.0 - Math.abs(nr - 0.5) * 1.4) * 9.5;
          const drift = Math.sin(nc * 7.5 - t * 1.35 + nr * 2.4) * 3.2;
          const x = _ecLerp(padX, w - padX, nc);
          const y = _ecLerp(padY, h - padY, nr) - arch * 0.65 + drift;

          const dWave = nc - waveX;
          const surge = Math.exp(-dWave * dWave * 20.0);
          const localRidge = 0.5 + 0.5 * Math.sin(nc * 9.0 + nr * 5.0 - t * 1.8);
          const centerEnv = Math.sin(nc * Math.PI) * nrEnv;

          const radius = 0.65 + (localRidge * 0.75 + surge * 1.35) * (0.55 + 0.45 * centerEnv);
          const tagFadeX = _ecClamp((nc - 0.74) / 0.12, 0, 1);
          const tagFadeY = _ecClamp((0.40 - nr) / 0.24, 0, 1);
          const tagClear = 1 - tagFadeX * tagFadeY * 0.88;
          const alpha = (0.14 + localRidge * 0.28 + surge * 0.58) * (0.4 + 0.6 * centerEnv) * tagClear * bioW;

          ctx.beginPath();
          ctx.arc(x, y, radius, 0, Math.PI * 2);
          ctx.fillStyle = rgba(alpha);
          ctx.fill();
        }
      }
    }

    // 2) AUTO: Leica Rangefinder Dual-Phase Morph (Left: Braun Bio Halftone Dot-Field | Right: Hypersonic Express Tracks + Reticle)
    if (autoW > 0.01) {
      const splitX = Math.round(w * 0.50) + 0.5;
      const rawCyc = (t * 0.42) % 1;
      const inLeftPhase = rawCyc < 0.62;
      const leftWaveNc = inLeftPhase ? _ecLerp(-0.18, 1.06, rawCyc / 0.62) : 1.35;

      // Left half: exact Braun monochrome halftone biometric dot-field feeding into the center caliper
      const lCols = 14;
      const lRows = 6;
      const lPadX = 14;
      const lPadY = 9;
      const lEndX = splitX - 7.5;
      for (let ri = 0; ri < lRows; ri++) {
        const nr = ri / (lRows - 1);
        const nrEnv = 0.48 + 0.52 * Math.sin(nr * Math.PI);
        for (let ci = 0; ci < lCols; ci++) {
          const nc = ci / (lCols - 1);
          const arch = Math.exp(-Math.pow((nc - 0.50) * 2.5, 2)) * (1.0 - Math.abs(nr - 0.5) * 1.4) * 8.2;
          const drift = Math.sin(nc * 6.2 - t * 1.35 + nr * 2.4) * 2.8;
          const baseY = _ecLerp(lPadY, h - lPadY, nr) - arch * 0.62 + drift;
          // Gently focus trailing edge toward the 3 caliper lanes as dots meet the optical split
          const funnel = Math.pow(nc, 2.6) * 0.24;
          const x = _ecLerp(lPadX, lEndX, nc);
          const y = _ecLerp(baseY, midY + (nr - 0.5) * 20, funnel);

          const dWave = nc - leftWaveNc;
          const surge = Math.exp(-dWave * dWave * 11.5);
          const localRidge = 0.5 + 0.5 * Math.sin(nc * 7.2 + nr * 4.8 - t * 1.8);
          const edgeEnv = Math.sin(_ecLerp(0.10, 0.94, nc) * Math.PI) * nrEnv;

          const radius = 0.62 + (localRidge * 0.68 + surge * 1.38) * (0.55 + 0.45 * edgeEnv);
          const alpha = (0.14 + localRidge * 0.26 + surge * 0.60) * (0.42 + 0.58 * edgeEnv) * autoW;

          ctx.beginPath();
          ctx.arc(x, y, radius, 0, Math.PI * 2);
          ctx.fillStyle = rgba(alpha);
          ctx.fill();
        }
      }

      // Leica rangefinder center optical caliper line + precision top/bottom graduation ticks
      ctx.strokeStyle = rgba(0.24 * autoW);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(splitX, 6);
      ctx.lineTo(splitX, h - 6);
      ctx.stroke();

      ctx.strokeStyle = rgba(0.46 * autoW);
      ctx.beginPath();
      ctx.moveTo(splitX - 3.5, 6.5);
      ctx.lineTo(splitX + 3.5, 6.5);
      ctx.moveTo(splitX - 3.5, h - 6.5);
      ctx.lineTo(splitX + 3.5, h - 6.5);
      ctx.stroke();

      // Right half: taut laser-straight horizontal express tracks + hypersonic monochrome velocity streaks
      for (let lane = -1; lane <= 1; lane++) {
        const isMain = lane === 0;
        const ry = midY + lane * 7.2;
        ctx.strokeStyle = rgba((isMain ? 0.24 : 0.11) * autoW);
        ctx.lineWidth = isMain ? 1.15 : 0.95;
        ctx.beginPath();
        ctx.moveTo(splitX, ry);
        ctx.lineTo(w, ry);
        ctx.stroke();

        const spd = 1.25 + Math.abs(lane) * 0.42;
        const p = (t * spd + (lane + 1) * 0.34) % 1;
        const sx1 = _ecLerp(splitX, w + 28, p);
        const sx0 = Math.max(splitX, sx1 - (isMain ? 40 : 24));
        if (sx1 > splitX && sx0 < w) {
          const gr = ctx.createLinearGradient(sx0, ry, Math.min(w, sx1), ry);
          gr.addColorStop(0, rgba(0));
          gr.addColorStop(1, rgba((isMain ? 0.90 : 0.46) * autoW));
          ctx.strokeStyle = gr;
          ctx.lineWidth = isMain ? 1.95 : 1.2;
          ctx.lineCap = "round";
          ctx.beginPath();
          ctx.moveTo(sx0, ry);
          ctx.lineTo(Math.min(w, sx1), ry);
          ctx.stroke();
        }
      }

      // Crisp optical caliper flash right when the biometric dot surge crosses into hypersonic DOM mode
      const crossFlash = Math.exp(-Math.pow((rawCyc - 0.62) * 18, 2));
      if (crossFlash > 0.05) {
        ctx.strokeStyle = rgba(crossFlash * 0.78 * autoW);
        ctx.lineWidth = 1.7;
        ctx.beginPath();
        ctx.moveTo(splitX, midY - 13);
        ctx.lineTo(splitX, midY + 13);
        ctx.stroke();
      }

      // Phase 2: razor-sharp square targeting reticle launching out of the caliper across the right express lane
      if (!inLeftPhase) {
        const s = (rawCyc - 0.62) / 0.38;
        const rx = _ecLerp(splitX + 8, w - 14, Math.pow(s, 0.74));
        const rAlpha = Math.sin(Math.min(1, s * 1.15) * Math.PI) * 0.25 + 0.75;
        ctx.strokeStyle = rgba(0.88 * rAlpha * autoW);
        ctx.lineWidth = 1.3;
        ctx.strokeRect(rx - 4.5, midY - 4.5, 9, 9);
        ctx.fillStyle = rgba(0.95 * rAlpha * autoW);
        ctx.fillRect(rx - 1.5, midY - 1.5, 3, 3);
      }
    }

    // 3) FAST: Hypersonic Monochrome Velocity Streaks + Instant-Snap DOM Target Reticle
    if (fastW > 0.01) {
      ctx.strokeStyle = rgba(0.24 * fastW);
      ctx.lineWidth = 1.1;
      ctx.beginPath();
      ctx.moveTo(0, midY);
      ctx.lineTo(w, midY);
      ctx.stroke();

      for (let i = 0; i < 9; i++) {
        const lane = (i - 4) * 4.4;
        const spd = 1.35 + (i % 3) * 0.55;
        const head = ((t * spd + i * 0.27) % 1.35) - 0.15;
        const len = 0.18 + (i % 4) * 0.08;
        const x1 = head * w;
        const x0 = (head - len) * w;
        const y = midY + lane;
        const gr = ctx.createLinearGradient(x0, y, x1, y);
        const peakA = (i === 4 ? 0.90 : (i % 2 === 0 ? 0.55 : 0.28)) * fastW;
        gr.addColorStop(0, rgba(0));
        gr.addColorStop(1, rgba(peakA));
        ctx.strokeStyle = gr;
        ctx.lineWidth = i === 4 ? 2.0 : 1.2;
        ctx.lineCap = "round";
        ctx.beginPath();
        ctx.moveTo(x0, y);
        ctx.lineTo(x1, y);
        ctx.stroke();
      }

      const step = Math.floor(t * 4.2) % 3;
      const tx = w * (0.22 + step * 0.28);
      ctx.strokeStyle = rgba(0.88 * fastW);
      ctx.lineWidth = 1.35;
      ctx.strokeRect(tx - 5.5, midY - 5.5, 11, 11);
      ctx.fillStyle = rgba(0.94 * fastW);
      ctx.fillRect(tx - 1.5, midY - 1.5, 3, 3);
    }
  }

  function _startExecControlLoop() {
    _stopExecControlAnim();
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    if (reduced) {
      _ecBlend = _ecTargetBlend;
      _drawExecControlScopeFrame(1.4);
      return;
    }
    let lastTs = 0;
    const tick = (now) => {
      if (pop.hidden || openKind !== "execControl" || !$("agentEcCanvas")) {
        _ecRaf = 0;
        return;
      }
      const dt = lastTs ? _ecClamp((now - lastTs) / 1000, 0.001, 0.05) : 0.016;
      lastTs = now;
      if (!document.hidden) {
        _ecPhase += dt;
        const lerpRate = _ecDragging && _ecDragging.kind === "in" ? 1 : (1 - Math.exp(-10 * dt));
        _ecBlend = _ecLerp(_ecBlend, _ecTargetBlend, lerpRate);
        if (Math.abs(_ecTargetBlend - _ecBlend) < 0.001) _ecBlend = _ecTargetBlend;
        _drawExecControlScopeFrame(_ecPhase);
      }
      _ecRaf = requestAnimationFrame(tick);
    };
    _drawExecControlScopeFrame(_ecPhase);
    _ecRaf = requestAnimationFrame(tick);
  }

  function buildExecControlHtml() {
    const curIn = ["human", "auto", "fast"].includes(agentState.inputMode) ? agentState.inputMode : "auto";
    const curEx = ["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account";
    const inIdx = inputOptionIdx(curIn);
    const exIdx = execOptionIdx(curEx);
    const inOpt = INPUT_OPTIONS[inIdx];
    const exOpt = EXEC_OPTIONS[exIdx];
    const isDef = curIn === "auto" && curEx === "confirm_account";

    _ecBlend = inIdx;
    _ecTargetBlend = inIdx;

    const inStops = INPUT_OPTIONS.map((o, i) => `
      <button type="button" class="ag-ec-stop${i === inIdx ? " is-active" : ""}" data-ec-in="${esc(o.value)}" aria-pressed="${i === inIdx}">${esc(o.short)}</button>`).join("");
    const exStops = EXEC_OPTIONS.map((o, i) => `
      <button type="button" class="ag-ec-stop${i === exIdx ? " is-active" : ""}" data-ec-ex="${esc(o.value)}" aria-pressed="${i === exIdx}">${esc(o.short)}</button>`).join("");

    return `
      <div class="ag-ec-card" id="agentExecControlCard" data-in-idx="${inIdx}" data-ex-idx="${exIdx}">
        <div class="ag-rs-head">
          <div class="ag-rs-readout" id="agentEcInReadout">
            <strong class="ag-rs-title" id="agentEcInTitle">${esc(inOpt.title)}</strong>
            <span class="ag-rs-sep" aria-hidden="true">·</span>
            <span class="ag-rs-desc" id="agentEcInSub">${esc(inOpt.desc)}</span>
          </div>
          <button type="button" class="ag-rs-auto-btn${isDef ? " is-muted" : ""}" id="agentEcResetBtn" data-ec-reset="1" title="恢复为默认（智能操控 · 审批模式）">${isDef ? "默认" : "恢复默认"}</button>
        </div>

        <div class="ag-rs-scope ag-ec-scope" id="agentEcScope" title="左右拖动或滚动滚轮切换操控方式">
          <canvas class="ag-rs-wave" id="agentEcCanvas"></canvas>
          <span class="ag-rs-hz" id="agentEcTag">${esc(inOpt.tag)}</span>
        </div>

        <div class="ag-ec-deck-wrap" id="agentEcInTrack" style="--ec-pos:${inIdx}" role="slider" tabindex="0" aria-label="操控模式" aria-valuemin="0" aria-valuemax="${INPUT_OPTIONS.length - 1}" aria-valuenow="${inIdx}" aria-valuetext="${esc(inOpt.title)}">
          <div class="ag-rs-rail">
            <div class="ag-ec-thumb" aria-hidden="true"></div>
            <div class="ag-ec-stops">${inStops}</div>
          </div>
        </div>

        <div class="ag-ec-div" aria-hidden="true"></div>

        <div class="ag-ec-sub-blk">
          <div class="ag-rs-head">
            <div class="ag-rs-readout" id="agentEcExReadout">
              <strong class="ag-ec-sub-title" id="agentEcExTitle">${esc(exOpt.title)}</strong>
              <span class="ag-rs-sep" aria-hidden="true">·</span>
              <span class="ag-rs-desc" id="agentEcExSub">${esc(exOpt.desc)}</span>
            </div>
          </div>

          <div class="ag-ec-deck-wrap" id="agentEcExTrack" style="--ec-pos:${exIdx}" role="slider" tabindex="0" aria-label="安全执行模式" aria-valuemin="0" aria-valuemax="${EXEC_OPTIONS.length - 1}" aria-valuenow="${exIdx}" aria-valuetext="${esc(exOpt.title)}">
            <div class="ag-rs-rail">
              <div class="ag-ec-thumb" aria-hidden="true"></div>
              <div class="ag-ec-stops">${exStops}</div>
            </div>
          </div>
        </div>
      </div>`;
  }

  function updateExecControlVisual(inVal, exVal, { rawInPos = null, rawExPos = null } = {}) {
    const card = $("agentExecControlCard");
    if (!card) return;
    const prevInIdx = Number(card.dataset.inIdx ?? 1);
    const prevExIdx = Number(card.dataset.exIdx ?? 0);
    const inIdx = inputOptionIdx(inVal);
    const exIdx = execOptionIdx(exVal);
    const inOpt = INPUT_OPTIONS[inIdx];
    const exOpt = EXEC_OPTIONS[exIdx];
    const inPos = rawInPos !== null ? _ecClamp(rawInPos, 0, INPUT_OPTIONS.length - 1) : inIdx;
    const exPos = rawExPos !== null ? _ecClamp(rawExPos, 0, EXEC_OPTIONS.length - 1) : exIdx;

    card.dataset.inIdx = String(inIdx);
    card.dataset.exIdx = String(exIdx);

    const inTitle = $("agentEcInTitle");
    const inSub = $("agentEcInSub");
    const inTag = $("agentEcTag");
    const inReadout = $("agentEcInReadout");
    if (inTitle) inTitle.textContent = inOpt.title;
    if (inSub) inSub.textContent = inOpt.desc;
    if (inTag) inTag.textContent = inOpt.tag;
    if (inReadout && prevInIdx !== inIdx) {
      inReadout.classList.remove("is-shift-up", "is-shift-down");
      void inReadout.offsetWidth;
      inReadout.classList.add(inIdx > prevInIdx ? "is-shift-up" : "is-shift-down");
    }

    const exTitle = $("agentEcExTitle");
    const exSub = $("agentEcExSub");
    const exReadout = $("agentEcExReadout");
    if (exTitle) exTitle.textContent = exOpt.title;
    if (exSub) exSub.textContent = exOpt.desc;
    if (exReadout && prevExIdx !== exIdx) {
      exReadout.classList.remove("is-shift-up", "is-shift-down");
      void exReadout.offsetWidth;
      exReadout.classList.add(exIdx > prevExIdx ? "is-shift-up" : "is-shift-down");
    }

    const inTrack = $("agentEcInTrack");
    if (inTrack) {
      inTrack.style.setProperty("--ec-pos", inPos.toFixed(4));
      inTrack.setAttribute("aria-valuenow", String(inIdx));
      inTrack.setAttribute("aria-valuetext", inOpt.title);
      inTrack.querySelectorAll("[data-ec-in]").forEach((btn, i) => {
        const active = i === inIdx;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-pressed", String(active));
      });
    }

    const exTrack = $("agentEcExTrack");
    if (exTrack) {
      exTrack.style.setProperty("--ec-pos", exPos.toFixed(4));
      exTrack.setAttribute("aria-valuenow", String(exIdx));
      exTrack.setAttribute("aria-valuetext", exOpt.title);
      exTrack.querySelectorAll("[data-ec-ex]").forEach((btn, i) => {
        const active = i === exIdx;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-pressed", String(active));
      });
    }

    const resetBtn = $("agentEcResetBtn");
    if (resetBtn) {
      const isDef = inOpt.value === "auto" && exOpt.value === "confirm_account";
      resetBtn.textContent = isDef ? "默认" : "恢复默认";
      resetBtn.classList.toggle("is-muted", isDef);
    }

    _ecTargetBlend = inPos;
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches) {
      _ecBlend = inPos;
      _drawExecControlScopeFrame(1.4);
    }
  }

  async function _persistExecControl(patch) {
    if (patch.input_mode) agentState.inputMode = patch.input_mode;
    if (patch.mode) agentState.mode = patch.mode;
    syncAgentModeUI();
    try {
      await api("/agent/config", { method: "PUT", body: JSON.stringify(patch) });
    } catch (_) {}
  }

  window._syncAgentExecControlPop = () => {
    if (pop.hidden || openKind !== "execControl" || _ecDragging) return;
    const curIn = ["human", "auto", "fast"].includes(agentState.inputMode) ? agentState.inputMode : "auto";
    const curEx = ["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account";
    updateExecControlVisual(curIn, curEx);
  };

  function closeComposerPop() {
    _stopReasoningAnim();
    _stopExecControlAnim();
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

  let _ctxCompactDrawerOpen = false;
  let _ctxHoveredCat = "";
  let _ctxFetchSeq = 0;

  async function refreshAgentContextUsage({ silent = false } = {}) {
    const seq = ++_ctxFetchSeq;
    agentState.contextRefreshing = true;
    if (openKind === "context" && !pop.hidden) _renderContextPopBody();
    try {
      const qs = new URLSearchParams();
      if (agentState.sessionId) qs.set("session_id", agentState.sessionId);
      if (agentState.provider && agentState.model) qs.set("model", `${agentState.provider}::${agentState.model}`);
      const ws = typeof currentWorkspaceKey === "function" ? currentWorkspaceKey() : "";
      if (ws) qs.set("workspace", ws);
      const snap = await api(`/agent/context?${qs.toString()}`);
      if (seq !== _ctxFetchSeq) return snap;
      if (snap && typeof snap === "object") {
        agentState.contextUsage = snap;
        if (typeof renderAgentContextRing === "function") renderAgentContextRing();
      }
      return snap;
    } catch (err) {
      if (!silent) toast(err?.message || "刷新上下文占用失败", true);
      return null;
    } finally {
      if (seq === _ctxFetchSeq) {
        agentState.contextRefreshing = false;
        if (openKind === "context" && !pop.hidden) _renderContextPopBody();
      }
    }
  }
  window.refreshAgentContextUsage = refreshAgentContextUsage;

  async function runManualAgentCompact(instructions = "") {
    if (agentState.contextCompacting) return;
    if (agentState.streaming) {
      toast("请先等待当前回复完成或停止后，再压缩上下文。", true);
      return;
    }
    if (!agentState.sessionId) {
      toast("当前尚未开始对话，暂无需压缩。");
      return;
    }
    agentState.contextCompacting = true;
    if (openKind === "context" && !pop.hidden) _renderContextPopBody();
    try {
      const modelVal = agentState.provider && agentState.model ? `${agentState.provider}::${agentState.model}` : "";
      const res = await api("/agent/compact", {
        method: "POST",
        body: JSON.stringify({
          session_id: agentState.sessionId,
          instructions: String(instructions || "").trim(),
          model: modelVal,
        }),
      });
      if (res?.context_usage) {
        agentState.contextUsage = res.context_usage;
        if (typeof renderAgentContextRing === "function") renderAgentContextRing();
      }
      if (res?.compacted) {
        _ctxCompactDrawerOpen = false;
        const saved = Number(res.saved_tokens) || 0;
        const pct = Number(res.saved_percent) || 0;
        toast(saved > 0 ? `上下文已压缩：释放 ${formatAgentTokenCount(saved)} tokens（-${pct}%）` : "上下文已完成整理与压缩");
      } else {
        toast(res?.reason || "当前对话内容较少，暂无需压缩");
      }
    } catch (err) {
      toast(err?.message || "上下文压缩失败", true);
    } finally {
      agentState.contextCompacting = false;
      if (openKind === "context" && !pop.hidden) _renderContextPopBody();
    }
  }

  function buildContextPopoverHtml() {
    const snap = agentState.contextUsage;
    const used = Math.max(0, Number(snap?.used_tokens) || 0);
    const maxTok = Math.max(1, Number(snap?.max_tokens) || 128000);
    const pct = typeof snap?.percent_used === "number" ? snap.percent_used : (used / maxTok) * 100;
    const rem = Math.max(0, Number(snap?.remaining_tokens ?? (maxTok - used)));
    const sections = Array.isArray(snap?.sections) ? snap.sections.filter((s) => Number(s.tokens) > 0) : [];
    const webPages = Array.isArray(snap?.web_pages) ? snap.web_pages.filter((p) => p && (p.host || p.title)) : [];
    const cmp = snap?.compaction || {};
    const cacheRead = Math.max(0, Number(snap?.cache_read_tokens) || 0);
    const cacheHitPct = Math.round(Math.max(0, Number(snap?.cache_hit_rate) || 0) * 100);
    const tone = used <= 0 ? "unused" : (pct >= 95 ? "critical" : (pct >= 80 ? "warning" : "normal"));

    let statusPill = "";
    if (cmp.rolled_up_groups > 0) {
      statusPill = `<span class="ag-ctx-pill is-compacted">已归档 ${esc(cmp.rolled_up_groups)} 轮操控</span>`;
    } else if (cmp.folded_tool_outputs > 0) {
      statusPill = `<span class="ag-ctx-pill is-compacted">已折叠 ${esc(cmp.folded_tool_outputs)} 处网页</span>`;
    } else if (cmp.manual_compact_count > 0) {
      statusPill = `<span class="ag-ctx-pill is-compacted">已压缩 ${esc(cmp.manual_compact_count)} 次</span>`;
    } else if (snap && snap.source === "estimated") {
      statusPill = `<span class="ag-ctx-pill">实时估算</span>`;
    }

    const barHtml = sections.length > 0
      ? sections.map((s) => {
          const wPct = Math.min(100, Math.max(1.4, (Number(s.tokens) / maxTok) * 100));
          const dimmed = _ctxHoveredCat && _ctxHoveredCat !== s.key ? " is-dim" : "";
          const active = _ctxHoveredCat && _ctxHoveredCat === s.key ? " is-active" : "";
          const tip = `${s.label}：${formatAgentTokenCount(s.tokens)} tokens（占已用 ${s.percent}%）`;
          return `<span class="ag-ctx-seg${dimmed}${active}" data-cat="${esc(s.key)}" style="width:${wPct.toFixed(2)}%" title="${esc(tip)}"></span>`;
        }).join("")
      : `<span class="ag-ctx-seg is-empty" style="width:${Math.min(100, pct).toFixed(2)}%"></span>`;

    const renderWebPagesStrip = () => {
      if (!webPages.length) return "";
      const visible = webPages.slice(0, 3);
      const extra = webPages.length - visible.length;
      const chips = visible.map((p) => {
        const host = String(p.host || p.title || "").slice(0, 22);
        const tokStr = Number(p.tokens) > 0 ? formatAgentTokenCount(p.tokens) : "";
        const tipParts = [
          p.window ? p.window : "",
          p.title ? p.title : "",
          p.url ? p.url : p.host,
          p.elements > 0 ? `${p.elements} 个交互节点` : "",
          p.folded ? "已自动折叠历史 DOM" : "",
          tokStr ? `约 ${tokStr} tokens` : "",
        ].filter(Boolean);
        return `
          <span class="ag-ctx-page-chip${p.folded ? " is-folded" : ""}" data-cat="web_dom" title="${esc(tipParts.join(" · "))}">
            <span class="ag-ctx-page-host">${esc(host)}</span>
            ${tokStr ? `<span class="ag-ctx-page-tok">${esc(tokStr)}</span>` : ""}
          </span>`;
      }).join("");
      const moreChip = extra > 0
        ? `<span class="ag-ctx-page-chip is-more" data-cat="web_dom" title="另有 ${extra} 个网页上下文">+${extra}</span>`
        : "";
      const activeCls = _ctxHoveredCat === "web_dom" ? " is-hover" : "";
      return `<div class="ag-ctx-pages${activeCls}" data-cat="web_dom">${chips}${moreChip}</div>`;
    };

    const rowsHtml = sections.length > 0
      ? sections.map((s) => {
          const hoverCls = _ctxHoveredCat === s.key ? " is-hover" : "";
          const detailHtml = s.detail ? `<span class="ag-ctx-row-det">${esc(s.detail)}</span>` : "";
          const subPagesHtml = s.key === "web_dom" ? renderWebPagesStrip() : "";
          return `
            <div class="ag-ctx-row${hoverCls}" data-cat="${esc(s.key)}">
              <span class="ag-ctx-swatch" data-cat="${esc(s.key)}" aria-hidden="true"></span>
              <span class="ag-ctx-row-lbl">${esc(s.label)}</span>
              ${detailHtml}
              <span class="ag-ctx-row-pct">${Number(s.percent) > 0 ? `${esc(s.percent)}%` : "&lt;1%"}</span>
              <span class="ag-ctx-row-tok">${esc(formatAgentTokenCount(s.tokens))}</span>
            </div>${subPagesHtml}`;
        }).join("")
      : `<div class="ag-ctx-empty">${agentState.contextRefreshing ? "正在计算当前上下文占用…" : "发送消息后将展示网页与对话上下文构成"}</div>`;

    const cacheHtml = cacheRead > 0 && cacheHitPct >= 5
      ? `<div class="ag-ctx-cache">
           <span class="ag-ctx-cache-l">
             <svg class="ag-ctx-cache-ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.2 2.6 5.2 8 8.2l5.4-3L8 2.2Z"/><path d="M2.6 8.3 8 11.3l5.4-3"/><path d="M2.6 11.2 8 14.2l5.4-3"/></svg>
             <span class="ag-ctx-cache-k">KV 缓存命中</span>
             <span class="ag-ctx-cache-rate">${esc(cacheHitPct)}%</span>
           </span>
           <span class="ag-ctx-cache-v">复用 ${esc(formatAgentTokenCount(cacheRead))} tokens</span>
         </div>`
      : "";

    const compactHint = cmp.last_saved_tokens > 0
      ? `上次压缩释放 ${formatAgentTokenCount(cmp.last_saved_tokens)}`
      : (cmp.auto_compacted ? "已自动折叠历史网页快照" : `自动压缩 · 软上限 ${formatAgentTokenCount(cmp.soft_budget_tokens || 40000)}`);

    const canCompact = Boolean(agentState.sessionId) && Number(snap?.message_count || 0) >= 3 && !agentState.streaming && !agentState.contextCompacting;

    return `
      <div class="ag-ctx-card" id="agentContextCard" data-tone="${esc(tone)}">
        <div class="ag-rs-head">
          <div class="ag-rs-readout">
            <strong class="ag-rs-title">上下文占用</strong>
            ${statusPill}
          </div>
          <div class="ag-ctx-head-r">
            <button type="button" class="ag-ctx-ico-btn${agentState.contextRefreshing ? " is-spin" : ""}" data-ctx-refresh="1" title="刷新上下文占用" aria-label="刷新上下文占用" ${agentState.contextRefreshing ? "disabled" : ""}>
              <svg class="i" aria-hidden="true"><use href="#i-refresh"/></svg>
            </button>
            <span class="ag-ctx-pct-badge" data-tone="${esc(tone)}">${pct.toFixed(1)}%</span>
          </div>
        </div>

        <div class="ag-ctx-summary">
          <span class="ag-ctx-tok-main">${esc(formatAgentTokenCount(used))} / ${esc(formatAgentTokenCount(maxTok))} tokens</span>
          <span class="ag-ctx-tok-rem">剩余 ${esc(formatAgentTokenCount(rem))}</span>
        </div>

        ${cacheHtml}

        <div class="ag-ctx-bar" id="agentCtxBar">${barHtml}</div>

        <div class="ag-ctx-list" id="agentCtxList">${rowsHtml}</div>

        <div class="ag-ec-div" aria-hidden="true"></div>

        <div class="ag-ctx-compact">
          <div class="ag-ctx-compact-row">
            <span class="ag-ctx-compact-hint">${esc(compactHint)}</span>
            <div class="ag-ctx-compact-acts">
              <button type="button" class="ag-ctx-ico-btn" data-ctx-compact-toggle="1" title="填写压缩保留要点" aria-label="展开压缩选项" aria-expanded="${_ctxCompactDrawerOpen}">
                <svg class="i ag-ctx-toggle-chev${_ctxCompactDrawerOpen ? " is-open" : ""}" aria-hidden="true"><use href="#i-chev"/></svg>
              </button>
              <button type="button" class="ag-ctx-compact-btn" data-ctx-compact-run="1" ${canCompact ? "" : "disabled"}>
                ${agentState.contextCompacting ? "压缩中…" : "压缩上下文"}
              </button>
            </div>
          </div>
          <div class="ag-ctx-compact-extra"${_ctxCompactDrawerOpen ? "" : " hidden"}>
            <input type="text" class="ag-ctx-compact-input" id="agentCtxCompactInput" placeholder="可选：优先保留网页数据或窗口状态（如 #1 Grok）" maxlength="300" autocomplete="off">
          </div>
        </div>
      </div>`;
  }

  function _renderContextPopBody() {
    if (pop.hidden || openKind !== "context") return;
    const prevVal = $("agentCtxCompactInput")?.value || "";
    const wasFocused = document.activeElement && document.activeElement.id === "agentCtxCompactInput";
    pop.innerHTML = buildContextPopoverHtml();
    const inp = $("agentCtxCompactInput");
    if (inp && prevVal) inp.value = prevVal;
    if (inp && wasFocused) inp.focus();
  }

  function _applyContextHover(cat) {
    _ctxHoveredCat = cat || "";
    const bar = $("agentCtxBar");
    const list = $("agentCtxList");
    if (bar) {
      bar.querySelectorAll(".ag-ctx-seg[data-cat]").forEach((el) => {
        el.classList.toggle("is-dim", Boolean(_ctxHoveredCat) && el.dataset.cat !== _ctxHoveredCat);
        el.classList.toggle("is-active", Boolean(_ctxHoveredCat) && el.dataset.cat === _ctxHoveredCat);
      });
    }
    if (list) {
      list.querySelectorAll(".ag-ctx-row[data-cat], .ag-ctx-pages[data-cat]").forEach((el) => {
        el.classList.toggle("is-hover", Boolean(_ctxHoveredCat) && el.dataset.cat === _ctxHoveredCat);
      });
    }
  }

  window._syncAgentContextPop = () => {
    if (!pop.hidden && openKind === "context") _renderContextPopBody();
  };

  function openComposerPop(kind, triggerBtn) {
    if (kind === "inputMode" || kind === "execMode") kind = "execControl";
    if (openKind === kind && !pop.hidden) {
      closeComposerPop();
      return;
    }
    _stopReasoningAnim();
    _stopExecControlAnim();
    _ctxHoveredCat = "";
    openKind = kind;
    box.querySelectorAll("[data-cpop]").forEach((b) => b.setAttribute("aria-expanded", String(b === triggerBtn)));
    pop.dataset.kind = kind;
    if (kind === "model") {
      pop.innerHTML = buildModelMenuHtml();
    } else if (kind === "context") {
      pop.innerHTML = buildContextPopoverHtml();
      refreshAgentContextUsage({ silent: true });
    } else if (kind === "execControl") {
      pop.innerHTML = buildExecControlHtml();
    } else if (kind === "reasoning") {
      pop.innerHTML = buildReasoningSliderHtml();
    }
    pop.hidden = false;
    if (kind === "reasoning") {
      _startReasoningWaveLoop();
    } else if (kind === "execControl") {
      _startExecControlLoop();
    }

    // Align horizontally over the clicked trigger while clamping cleanly inside the composer box.
    const boxRect = box.getBoundingClientRect();
    const btnRect = triggerBtn.getBoundingClientRect();
    const popW = pop.offsetWidth || 274;
    if (kind === "model" || kind === "context") {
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
    const ecInBtn = e.target.closest("[data-ec-in]");
    if (ecInBtn) {
      if (Date.now() - _ecLastPointerUpAt < 120) return;
      const val = ecInBtn.dataset.ecIn;
      const curEx = ["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account";
      updateExecControlVisual(val, curEx);
      _persistExecControl({ input_mode: val });
      return;
    }
    const ecExBtn = e.target.closest("[data-ec-ex]");
    if (ecExBtn) {
      if (Date.now() - _ecLastPointerUpAt < 120) return;
      const val = ecExBtn.dataset.ecEx;
      const curIn = ["human", "auto", "fast"].includes(agentState.inputMode) ? agentState.inputMode : "auto";
      updateExecControlVisual(curIn, val);
      _persistExecControl({ mode: val });
      return;
    }
    const ecResetBtn = e.target.closest("[data-ec-reset]");
    if (ecResetBtn) {
      updateExecControlVisual("auto", "confirm_account");
      _persistExecControl({ input_mode: "auto", mode: "confirm_account" });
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
    const ctxRefreshBtn = e.target.closest("[data-ctx-refresh]");
    if (ctxRefreshBtn) {
      e.stopPropagation();
      refreshAgentContextUsage({ silent: false });
      return;
    }
    const ctxToggleBtn = e.target.closest("[data-ctx-compact-toggle]");
    if (ctxToggleBtn) {
      e.stopPropagation();
      _ctxCompactDrawerOpen = !_ctxCompactDrawerOpen;
      _renderContextPopBody();
      if (_ctxCompactDrawerOpen) setTimeout(() => $("agentCtxCompactInput")?.focus(), 20);
      return;
    }
    const ctxCompactBtn = e.target.closest("[data-ctx-compact-run]");
    if (ctxCompactBtn) {
      e.stopPropagation();
      const instr = $("agentCtxCompactInput")?.value || "";
      runManualAgentCompact(instr);
      return;
    }
  });

  pop.addEventListener("pointerover", (e) => {
    if (openKind !== "context") return;
    const item = e.target.closest("[data-cat]");
    if (item && item.dataset.cat !== _ctxHoveredCat) {
      _applyContextHover(item.dataset.cat);
    }
  });
  pop.addEventListener("pointerleave", () => {
    if (openKind === "context" && _ctxHoveredCat) _applyContextHover("");
  });
  pop.addEventListener("keydown", (e) => {
    if (e.target && e.target.id === "agentCtxCompactInput" && e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      runManualAgentCompact(e.target.value || "");
    }
  });

  // Real-time continuous scrub-drag, wheel & keyboard controls for the Unified Execution Control Popover
  function _ecMetricsFromPointer(clientX, hostEl, opts) {
    const rect = hostEl.getBoundingClientRect();
    const count = opts.length;
    const isScope = hostEl.id === "agentEcScope";
    const pad = isScope ? 8 : 3;
    const innerW = Math.max(1, rect.width - pad * 2);
    let ratio = _ecClamp((clientX - (rect.left + pad)) / innerW, 0, 1);
    if (!isScope && document.documentElement.dir === "rtl") ratio = 1 - ratio;
    const rawPos = isScope
      ? ratio * (count - 1)
      : _ecClamp(ratio * count - 0.5, 0, count - 1);
    const nearestIdx = Math.round(rawPos);
    return { ratio, pos: rawPos, idx: nearestIdx, val: opts[nearestIdx].value };
  }

  pop.addEventListener("pointerdown", (e) => {
    const host = e.target.closest("#agentEcScope, #agentEcInTrack, #agentEcExTrack");
    if (!host) return;
    e.preventDefault();
    const kind = host.id === "agentEcExTrack" ? "ex" : "in";
    const opts = kind === "ex" ? EXEC_OPTIONS : INPUT_OPTIONS;
    const track = $(kind === "ex" ? "agentEcExTrack" : "agentEcInTrack");
    if (track) track.classList.add("is-dragging");
    try { host.setPointerCapture(e.pointerId); } catch (_) {}
    const m = _ecMetricsFromPointer(e.clientX, host, opts);
    _ecDragging = { kind, host, val: m.val, ratio: m.ratio };
    const curIn = kind === "in" ? m.val : (["human", "auto", "fast"].includes(agentState.inputMode) ? agentState.inputMode : "auto");
    const curEx = kind === "ex" ? m.val : (["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account");
    updateExecControlVisual(curIn, curEx, kind === "in" ? { rawInPos: m.pos } : { rawExPos: m.pos });
  });

  pop.addEventListener("pointermove", (e) => {
    if (!_ecDragging) return;
    const { kind, host } = _ecDragging;
    const opts = kind === "ex" ? EXEC_OPTIONS : INPUT_OPTIONS;
    const m = _ecMetricsFromPointer(e.clientX, host, opts);
    _ecDragging.val = m.val;
    _ecDragging.ratio = m.ratio;
    const curIn = kind === "in" ? m.val : (["human", "auto", "fast"].includes(agentState.inputMode) ? agentState.inputMode : "auto");
    const curEx = kind === "ex" ? m.val : (["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account");
    updateExecControlVisual(curIn, curEx, kind === "in" ? { rawInPos: m.pos } : { rawExPos: m.pos });
  });

  function _finishEcDrag(e) {
    if (!_ecDragging) return;
    const { kind, host, val } = _ecDragging;
    _ecDragging = null;
    _ecLastPointerUpAt = Date.now();
    const track = $(kind === "ex" ? "agentEcExTrack" : "agentEcInTrack");
    if (track) track.classList.remove("is-dragging");
    if (host && e && typeof e.pointerId === "number") {
      try { host.releasePointerCapture(e.pointerId); } catch (_) {}
    }
    const curIn = kind === "in" ? val : (["human", "auto", "fast"].includes(agentState.inputMode) ? agentState.inputMode : "auto");
    const curEx = kind === "ex" ? val : (["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account");
    updateExecControlVisual(curIn, curEx);
    _persistExecControl(kind === "in" ? { input_mode: curIn } : { mode: curEx });
  }

  pop.addEventListener("pointerup", _finishEcDrag);
  pop.addEventListener("pointercancel", _finishEcDrag);

  pop.addEventListener("wheel", (e) => {
    const host = e.target.closest("#agentEcScope, #agentEcInTrack, #agentEcExTrack");
    if (!host) return;
    e.preventDefault();
    const isEx = host.id === "agentEcExTrack";
    const opts = isEx ? EXEC_OPTIONS : INPUT_OPTIONS;
    const curIn = ["human", "auto", "fast"].includes(agentState.inputMode) ? agentState.inputMode : "auto";
    const curEx = ["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account";
    const curIdx = isEx ? execOptionIdx(curEx) : inputOptionIdx(curIn);
    const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : -e.deltaY;
    const nextIdx = _ecClamp(curIdx + (delta > 0 ? 1 : -1), 0, opts.length - 1);
    const nextVal = opts[nextIdx].value;
    if (isEx) {
      updateExecControlVisual(curIn, nextVal);
      _persistExecControl({ mode: nextVal });
    } else {
      updateExecControlVisual(nextVal, curEx);
      _persistExecControl({ input_mode: nextVal });
    }
  }, { passive: false });

  pop.addEventListener("keydown", (e) => {
    const track = e.target.closest("#agentEcInTrack, #agentEcExTrack");
    if (!track) return;
    const isEx = track.id === "agentEcExTrack";
    const opts = isEx ? EXEC_OPTIONS : INPUT_OPTIONS;
    const curIn = ["human", "auto", "fast"].includes(agentState.inputMode) ? agentState.inputMode : "auto";
    const curEx = ["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account";
    let idx = isEx ? execOptionIdx(curEx) : inputOptionIdx(curIn);
    if (e.key === "ArrowRight" || e.key === "ArrowUp") {
      e.preventDefault();
      idx = Math.min(opts.length - 1, idx + 1);
    } else if (e.key === "ArrowLeft" || e.key === "ArrowDown") {
      e.preventDefault();
      idx = Math.max(0, idx - 1);
    } else if (e.key === "Home") {
      e.preventDefault();
      idx = 0;
    } else if (e.key === "End") {
      e.preventDefault();
      idx = opts.length - 1;
    } else {
      return;
    }
    const nextVal = opts[idx].value;
    if (isEx) {
      updateExecControlVisual(curIn, nextVal);
      _persistExecControl({ mode: nextVal });
    } else {
      updateExecControlVisual(nextVal, curEx);
      _persistExecControl({ input_mode: nextVal });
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
    if (typeof window.refreshAgentContextUsage === "function") {
      window.refreshAgentContextUsage({ silent: true });
    }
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
  agentState.contextUsage = null;
  if (typeof renderAgentContextRing === "function") renderAgentContextRing();
  if (typeof window.refreshAgentContextUsage === "function") {
    window.refreshAgentContextUsage({ silent: true });
  }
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

