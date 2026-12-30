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
    $("agentWelcome").hidden = Boolean(data.ui_events?.length);
    let curBot = null;
    let curBotModel = "";
    let curBotTs = "";
    const finalizeReplayedBot = () => {
      if (curBot) {
        attachAgentBotMeta(curBot, { model: curBotModel, ts: curBotTs });
      }
      curBot = null;
      curBotModel = "";
      curBotTs = "";
    };
    for (const ev of data.ui_events || []) {
      if (ev.type === "user") {
        finalizeReplayedBot();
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
      desc: "社媒与高风控页自动走拟人轨迹，常规页走极速直达",
    },
    {
      value: "fast",
      icon: "#i-bolt",
      title: "极速操控",
      badge: "",
      desc: "毫秒级 DOM 直达点击与输入，适合常规网页与高速采集",
    },
    {
      value: "human",
      icon: "#i-finger",
      title: "生物特征",
      badge: "",
      desc: "全程贝塞尔鼠标轨迹与真人击键节律，更稳更抗风控",
    },
  ];

  const EXEC_OPTIONS = [
    {
      value: "confirm_account",
      icon: "#i-shield",
      title: "审批模式",
      badge: "",
      desc: "操作账号与最终发布前均需人工确认，可在卡片中直接改稿",
    },
    {
      value: "confirm_publish",
      icon: "#i-clock",
      title: "自动模式",
      badge: "",
      desc: "开窗与填写草稿自动执行，仅在最终发布前请你确认",
    },
    {
      value: "auto",
      icon: "#i-bolt",
      title: "Solo 模式",
      badge: "",
      desc: "全程自主并发执行，实时画面回传，适合批量矩阵任务",
    },
  ];

  const REASONING_STOPS = [
    { value: "off", label: "关闭", title: "关闭", desc: "跳过思考 · 极速直出" },
    { value: "low", label: "低", title: "低", desc: "轻量思考 · 快速响应" },
    { value: "medium", label: "中", title: "中", desc: "均衡思考 · 日常多步" },
    { value: "high", label: "高", title: "高", desc: "深度推演 · 复杂排错" },
    { value: "xhigh", label: "极高", title: "极高", desc: "满血思考 · 长链攻坚" },
  ];

  function reasoningStopIndex(effort) {
    const idx = REASONING_STOPS.findIndex((s) => s.value === effort);
    return idx >= 0 ? idx : 2; // neutral visual center when `auto`
  }

  let _rsWaveRaf = 0;
  let _rsSpringRaf = 0;
  let _rsAnimFrac = 0.5;
  let _rsTargetFrac = 0.5;
  let _rsVel = 0;
  let _rsWavePhase = 0;

  function _stopReasoningAnim() {
    if (_rsWaveRaf) {
      cancelAnimationFrame(_rsWaveRaf);
      _rsWaveRaf = 0;
    }
    if (_rsSpringRaf) {
      cancelAnimationFrame(_rsSpringRaf);
      _rsSpringRaf = 0;
    }
    _rsVel = 0;
  }

  function _lerp(a, b, t) {
    return a + (b - a) * t;
  }

  function _lerpRgb(c1, c2, t) {
    const k = Math.max(0, Math.min(1, t));
    return [
      Math.round(_lerp(c1[0], c2[0], k)),
      Math.round(_lerp(c1[1], c2[1], k)),
      Math.round(_lerp(c1[2], c2[2], k)),
    ];
  }

  function _rsPaletteFor(frac, isAuto, isDark) {
    if (isAuto) {
      return isDark
        ? { c0: [52, 88, 102], c1: [48, 148, 128], c2: [72, 182, 158], alpha: 0.55, energy: 0.30 }
        : { c0: [126, 154, 168], c1: [72, 166, 146], c2: [102, 194, 174], alpha: 0.56, energy: 0.30 };
    }
    if (frac <= 0.02) {
      return isDark
        ? { c0: [48, 60, 78], c1: [62, 76, 96], c2: [72, 88, 110], alpha: 0.85, energy: 0 }
        : { c0: [203, 213, 225], c1: [186, 198, 214], c2: [203, 213, 225], alpha: 0.9, energy: 0 };
    }
    // Crystal-clear luminous jade -> emerald -> aquamarine progression (never muddy dark on the left)
    const stops = [
      { p: 0.25, c0: [38, 162, 135], c1: [58, 194, 164], c2: [96, 218, 188] },
      { p: 0.50, c0: [24, 146, 120], c1: [36, 188, 154], c2: [78, 216, 184] },
      { p: 0.75, c0: [19, 138, 124], c1: [26, 190, 160], c2: [72, 226, 194] },
      { p: 1.00, c0: [16, 132, 126], c1: [24, 198, 165], c2: [94, 238, 206] },
    ];
    let s0 = stops[0];
    let s1 = stops[stops.length - 1];
    for (let i = 0; i < stops.length - 1; i++) {
      if (frac <= stops[i + 1].p) {
        s0 = stops[i];
        s1 = stops[i + 1];
        break;
      }
    }
    const localT = s1.p > s0.p ? (frac - s0.p) / (s1.p - s0.p) : 0;
    return {
      c0: _lerpRgb(s0.c0, s1.c0, localT),
      c1: _lerpRgb(s0.c1, s1.c1, localT),
      c2: _lerpRgb(s0.c2, s1.c2, localT),
      alpha: 1,
      energy: Math.max(0.2, Math.min(1, frac)),
    };
  }

  function _startReasoningWaveLoop() {
    if (_rsWaveRaf) return;
    let lastTs = performance.now();
    const tick = (now) => {
      const card = $("agentReasoningCard");
      const canvas = $("agentRsWaveCanvas");
      if (!card || !canvas || pop.hidden) {
        _rsWaveRaf = 0;
        return;
      }
      const dt = Math.min(0.05, Math.max(0.004, (now - lastTs) / 1000));
      lastTs = now;

      const dpr = Math.min(2.5, window.devicePixelRatio || 1);
      const cssW = canvas.clientWidth || 238;
      const cssH = canvas.clientHeight || 28;
      const pxW = Math.max(1, Math.round(cssW * dpr));
      const pxH = Math.max(1, Math.round(cssH * dpr));
      if (canvas.width !== pxW || canvas.height !== pxH) {
        canvas.width = pxW;
        canvas.height = pxH;
      }

      const ctx = canvas.getContext("2d");
      if (ctx) {
        ctx.save();
        ctx.scale(dpr, dpr);
        ctx.clearRect(0, 0, cssW, cssH);

        const isAuto = card.classList.contains("is-auto");
        const isDark = document.documentElement.dataset.mode === "dark";
        const frac = Math.max(0, Math.min(1, _rsAnimFrac));
        const pal = _rsPaletteFor(frac, isAuto, isDark);

        _rsWavePhase += dt * (1.1 + pal.energy * 2.6);

        // 1. Rich 3-stop luminous jade-glass base fill
        const grad = ctx.createLinearGradient(0, 0, cssW, 0);
        grad.addColorStop(0, `rgba(${pal.c0[0]}, ${pal.c0[1]}, ${pal.c0[2]}, ${pal.alpha})`);
        grad.addColorStop(0.62, `rgba(${pal.c1[0]}, ${pal.c1[1]}, ${pal.c1[2]}, ${pal.alpha})`);
        grad.addColorStop(1, `rgba(${pal.c2[0]}, ${pal.c2[1]}, ${pal.c2[2]}, ${pal.alpha})`);
        ctx.fillStyle = grad;
        ctx.fillRect(0, 0, cssW, cssH);

        // 2. Volumetric soft aurora silk swells (no thin ECG wires or dust colliding with the 5 stop dots)
        if (pal.energy > 0.05 && cssW > 20) {
          const amp = 2.2 + pal.energy * 3.6;
          const freq = 0.028 + pal.energy * 0.014;

          // Soft lower silk ribbon
          const waveGrad = ctx.createLinearGradient(0, 2, 0, cssH);
          waveGrad.addColorStop(0, `rgba(255, 255, 255, ${(0.18 + pal.energy * 0.12).toFixed(3)})`);
          waveGrad.addColorStop(1, "rgba(255, 255, 255, 0.02)");
          ctx.beginPath();
          ctx.moveTo(0, cssH);
          for (let x = 0; x <= cssW; x += 4) {
            const y = cssH * 0.50
              + Math.sin(x * freq - _rsWavePhase * 1.45) * amp
              + Math.cos(x * (freq * 0.58) - _rsWavePhase * 0.85) * (amp * 0.4);
            ctx.lineTo(x, y);
          }
          ctx.lineTo(cssW, cssH);
          ctx.closePath();
          ctx.fillStyle = waveGrad;
          ctx.fill();

          // Soft travelling caustic light bloom gliding smoothly into the porcelain knob
          const cycle = (_rsWavePhase * 0.34) % 1;
          const bloomX = -24 + cycle * (cssW + 38);
          const bloomR = Math.max(36, cssW * 0.38);
          const bloom = ctx.createRadialGradient(bloomX, cssH * 0.38, 2, bloomX, cssH * 0.5, bloomR);
          bloom.addColorStop(0, `rgba(255, 255, 255, ${(0.16 + pal.energy * 0.18).toFixed(3)})`);
          bloom.addColorStop(0.55, `rgba(255, 255, 255, ${(0.06 + pal.energy * 0.07).toFixed(3)})`);
          bloom.addColorStop(1, "rgba(255, 255, 255, 0)");
          ctx.fillStyle = bloom;
          ctx.fillRect(0, 0, cssW, cssH);

          // Warm lens refraction glow right behind the porcelain circular knob
          const knobGlow = ctx.createRadialGradient(cssW - 14, cssH * 0.5, 2, cssW - 14, cssH * 0.5, 30);
          knobGlow.addColorStop(0, `rgba(255, 255, 255, ${(0.20 + pal.energy * 0.18).toFixed(3)})`);
          knobGlow.addColorStop(1, "rgba(255, 255, 255, 0)");
          ctx.fillStyle = knobGlow;
          ctx.fillRect(Math.max(0, cssW - 48), 0, 48, cssH);
        }

        ctx.restore();
      }

      if (window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches) {
        _rsWaveRaf = 0;
        return;
      }
      _rsWaveRaf = requestAnimationFrame(tick);
    };
    _rsWaveRaf = requestAnimationFrame(tick);
  }

  function _applyRsFracDom(frac, stretch = 0) {
    _rsAnimFrac = frac;
    const trackWrap = $("agentRsTrack");
    if (trackWrap) {
      trackWrap.style.setProperty("--rs-frac", frac.toFixed(4));
      trackWrap.style.setProperty("--rs-rot", `${(frac * 180).toFixed(1)}deg`);
    }
    const rail = trackWrap?.querySelector(".ag-rs-rail");
    if (rail) {
      if (Math.abs(stretch) > 0.0005) {
        const origin = stretch < 0 ? "100% 50%" : "0% 50%";
        const sx = 1 + Math.min(0.032, Math.abs(stretch) * 0.032);
        const sy = 1 - Math.min(0.022, Math.abs(stretch) * 0.022);
        const tx = stretch * 3.5;
        rail.style.transformOrigin = origin;
        rail.style.transform = `translateX(${tx.toFixed(2)}px) scale(${sx.toFixed(4)}, ${sy.toFixed(4)})`;
      } else {
        rail.style.transform = "";
      }
    }
    const card = $("agentReasoningCard");
    if (card) {
      const isAuto = card.classList.contains("is-auto");
      card.querySelectorAll(".ag-rs-dot").forEach((dot, i) => {
        const pos = i / (REASONING_STOPS.length - 1);
        const underThumb = Math.abs(frac - pos) < 0.085;
        dot.classList.toggle("is-under", underThumb);
        dot.classList.toggle("is-passed", !isAuto && !underThumb && pos < frac);
      });
    }
  }

  function _animateRsFracTo(targetFrac, immediate = false) {
    _rsTargetFrac = Math.max(0, Math.min(1, targetFrac));
    if (immediate || window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches) {
      if (_rsSpringRaf) {
        cancelAnimationFrame(_rsSpringRaf);
        _rsSpringRaf = 0;
      }
      _rsVel = 0;
      _applyRsFracDom(_rsTargetFrac, 0);
      return;
    }
    if (_rsSpringRaf) return;
    let last = performance.now();
    const step = (now) => {
      const trackWrap = $("agentRsTrack");
      if (!trackWrap || pop.hidden) {
        _rsSpringRaf = 0;
        return;
      }
      const dt = Math.min(0.032, Math.max(0.004, (now - last) / 1000));
      last = now;
      // Critically-damped silky spring
      const stiffness = 340;
      const damping = 32;
      const force = (_rsTargetFrac - _rsAnimFrac) * stiffness - _rsVel * damping;
      _rsVel += force * dt;
      const next = _rsAnimFrac + _rsVel * dt;
      if (Math.abs(_rsTargetFrac - next) < 0.0012 && Math.abs(_rsVel) < 0.008) {
        _rsVel = 0;
        _applyRsFracDom(_rsTargetFrac, 0);
        _rsSpringRaf = 0;
        return;
      }
      _applyRsFracDom(next, 0);
      _rsSpringRaf = requestAnimationFrame(step);
    };
    _rsSpringRaf = requestAnimationFrame(step);
  }

  function buildReasoningSliderHtml() {
    const cur = String(agentState.reasoningEffort || "auto");
    const isAuto = cur === "auto";
    const idx = reasoningStopIndex(cur);
    const stop = REASONING_STOPS[idx];
    const title = isAuto ? "自动" : stop.title;
    const sub = isAuto ? "跟随模型默认思考深度" : stop.desc;
    const frac = idx / (REASONING_STOPS.length - 1);
    _rsAnimFrac = frac;
    _rsTargetFrac = frac;
    _rsVel = 0;

    // 5 clean ascending detent dots sitting directly inside the capsule track
    const dotSizes = [3.6, 4.5, 5.4, 6.4, 7.4];
    const dotsHtml = REASONING_STOPS.map((_, i) => {
      const f = i / (REASONING_STOPS.length - 1);
      const under = Math.abs(frac - f) < 0.085;
      const passed = !isAuto && !under && f < frac;
      return `<i class="ag-rs-dot${passed ? " is-passed" : ""}${under ? " is-under" : ""}" style="--dot-f:${f};width:${dotSizes[i]}px;height:${dotSizes[i]}px"></i>`;
    }).join("");

    const ticksHtml = REASONING_STOPS.map((s, i) => {
      const active = !isAuto && i === idx;
      const f = i / (REASONING_STOPS.length - 1);
      return `<button type="button" class="ag-rs-tick${active ? " is-active" : ""}" data-rs-stop="${esc(s.value)}" style="--tick-f:${f}" aria-pressed="${active}">${esc(s.label)}</button>`;
    }).join("");

    return `
      <div class="ag-rs-card${isAuto ? " is-auto" : ""}" id="agentReasoningCard" data-idx="${idx}" data-effort="${esc(cur)}">
        <button type="button" class="ag-rs-reset${isAuto ? " is-on" : ""}" data-rs-reset="1" aria-pressed="${isAuto}" title="自动跟随模型原生默认推理强度">
          <svg class="ag-rs-reset-ico" viewBox="0 0 12 12" fill="none" aria-hidden="true">
            <path d="M2.2 6a3.8 3.8 0 1 1 1.1 2.7M2.2 3.2V6h2.8" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>
          </svg>
          <span>自动</span>
        </button>
        <div class="ag-rs-focal">
          <strong class="ag-rs-title" id="agentRsTitle">${esc(title)}</strong>
          <p class="ag-rs-sub" id="agentRsSub">${esc(sub)}</p>
        </div>
        <div class="ag-rs-rail-wrap" id="agentRsTrack" style="--rs-frac:${frac};--rs-rot:${(frac * 180).toFixed(1)}deg" role="slider" tabindex="0" aria-label="推理强度" aria-valuemin="0" aria-valuemax="${REASONING_STOPS.length - 1}" aria-valuenow="${idx}" aria-valuetext="${esc(title)}">
          <div class="ag-rs-rail">
            <div class="ag-rs-fill" id="agentRsFill">
              <canvas class="ag-rs-wave" id="agentRsWaveCanvas" aria-hidden="true"></canvas>
            </div>
            <div class="ag-rs-dots" id="agentRsDots" aria-hidden="true">${dotsHtml}</div>
            <div class="ag-rs-thumb" id="agentRsThumb" aria-hidden="true">
              <span class="ag-rs-ripple" id="agentRsRipple"></span>
            </div>
          </div>
          <input type="range" class="ag-rs-range" id="agentRsRange" min="0" max="${REASONING_STOPS.length - 1}" step="1" value="${idx}" tabindex="-1" aria-hidden="true">
        </div>
        <div class="ag-rs-scale" id="agentRsScale">${ticksHtml}</div>
      </div>`;
  }

  function updateReasoningPopoverVisual(effort, { burst = true, rawFrac = null, stretch = 0 } = {}) {
    const card = $("agentReasoningCard");
    if (!card) return;
    const prevEffort = card.dataset.effort || "";
    const isAuto = effort === "auto";
    const idx = reasoningStopIndex(effort);
    const stop = REASONING_STOPS[idx];
    const targetFrac = rawFrac !== null ? Math.max(0, Math.min(1, rawFrac)) : idx / (REASONING_STOPS.length - 1);
    card.classList.toggle("is-auto", isAuto);
    card.dataset.idx = String(idx);
    card.dataset.effort = effort;
    const titleEl = $("agentRsTitle");
    if (titleEl) titleEl.textContent = isAuto ? "自动" : stop.title;
    const subEl = $("agentRsSub");
    if (subEl) subEl.textContent = isAuto ? "跟随模型默认思考深度" : stop.desc;
    const resetBtn = card.querySelector("[data-rs-reset]");
    if (resetBtn) {
      resetBtn.classList.toggle("is-on", isAuto);
      resetBtn.setAttribute("aria-pressed", String(isAuto));
    }
    const trackWrap = $("agentRsTrack");
    if (trackWrap) {
      trackWrap.setAttribute("aria-valuenow", String(idx));
      trackWrap.setAttribute("aria-valuetext", isAuto ? "自动" : stop.title);
    }
    const rangeEl = $("agentRsRange");
    if (rangeEl) rangeEl.value = String(idx);

    if (rawFrac !== null) {
      if (_rsSpringRaf) {
        cancelAnimationFrame(_rsSpringRaf);
        _rsSpringRaf = 0;
      }
      _rsVel = 0;
      _rsTargetFrac = targetFrac;
      _applyRsFracDom(targetFrac, stretch);
    } else {
      _animateRsFracTo(targetFrac, false);
    }

    card.querySelectorAll(".ag-rs-tick").forEach((btn, i) => {
      const on = !isAuto && i === idx;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-pressed", String(on));
    });
    if (burst && prevEffort !== effort) {
      const ripple = $("agentRsRipple");
      if (ripple) {
        ripple.classList.remove("is-burst");
        void ripple.offsetWidth;
        ripple.classList.add("is-burst");
      }
      const thumb = $("agentRsThumb");
      if (thumb) {
        thumb.classList.remove("is-detent");
        void thumb.offsetWidth;
        thumb.classList.add("is-detent");
      }
    }
    _startReasoningWaveLoop();
  }

  function closeComposerPop() {
    _stopReasoningAnim();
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
    const items = options.map((opt) => {
      const on = opt.value === currentVal;
      return `
        <button type="button" class="ag-cpop-opt${on ? " is-active" : ""}" role="option" aria-selected="${on}" ${attrName}="${esc(opt.value)}">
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
    return `<div class="ag-cpop-head">${esc(headerTitle)}</div><div class="ag-cpop-opts">${items}</div>`;
  }

  function openComposerPop(kind, triggerBtn) {
    if (openKind === kind && !pop.hidden) {
      closeComposerPop();
      return;
    }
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

  // Real-time continuous magnetic pointer drag + iOS elastic rubber-band overscroll
  let _rsDragging = false;
  let _rsDragVal = "";

  function _rsMetricsFromPointer(clientX) {
    const track = $("agentRsTrack");
    if (!track) return null;
    const rect = track.getBoundingClientRect();
    const pad = 14;
    const span = Math.max(1, rect.width - pad * 2);
    const unclamped = (clientX - rect.left - pad) / span;
    const raw = Math.max(0, Math.min(1, unclamped));
    let stretch = 0;
    if (unclamped < 0) stretch = -Math.tanh(-unclamped * 2.2);
    else if (unclamped > 1) stretch = Math.tanh((unclamped - 1) * 2.2);
    const maxI = REASONING_STOPS.length - 1;
    const nearestIdx = Math.round(raw * maxI);
    const detent = nearestIdx / maxI;
    // Gentle magnetic attraction when within 5.5% of a calibrated detent
    const magnetized = Math.abs(raw - detent) < 0.055 ? raw + (detent - raw) * 0.45 : raw;
    return { frac: magnetized, idx: nearestIdx, effort: REASONING_STOPS[nearestIdx].value, stretch };
  }

  pop.addEventListener("pointermove", (e) => {
    if (!_rsDragging) return;
    const m = _rsMetricsFromPointer(e.clientX);
    if (!m) return;
    _rsDragVal = m.effort;
    updateReasoningPopoverVisual(m.effort, { burst: true, rawFrac: m.frac, stretch: m.stretch });
  });

  pop.addEventListener("pointerdown", (e) => {
    const track = e.target.closest("#agentRsTrack");
    if (!track) return;
    e.preventDefault();
    _rsDragging = true;
    track.classList.add("is-dragging");
    try { track.setPointerCapture(e.pointerId); } catch (_) {}
    const m = _rsMetricsFromPointer(e.clientX);
    if (m) {
      _rsDragVal = m.effort;
      updateReasoningPopoverVisual(m.effort, { burst: true, rawFrac: m.frac, stretch: m.stretch });
    }
  });

  function _finishRsDrag(e) {
    if (!_rsDragging) return;
    _rsDragging = false;
    const track = $("agentRsTrack");
    if (track) {
      track.classList.remove("is-dragging");
      if (e && typeof e.pointerId === "number") {
        try { track.releasePointerCapture(e.pointerId); } catch (_) {}
      }
    }
    const finalEffort = _rsDragVal || (REASONING_STOPS[Number($("agentReasoningCard")?.dataset.idx || 2)]?.value || "medium");
    _rsDragVal = "";
    updateReasoningPopoverVisual(finalEffort, { burst: false });
    window.saveAgentReasoningEffort?.(finalEffort, { silent: true });
  }

  pop.addEventListener("pointerup", _finishRsDrag);
  pop.addEventListener("pointercancel", _finishRsDrag);

  pop.addEventListener("keydown", (e) => {
    const track = e.target.closest("#agentRsTrack");
    if (!track) return;
    const card = $("agentReasoningCard");
    const curEffort = card?.dataset.effort || "auto";
    let idx = reasoningStopIndex(curEffort);
    if (e.key === "ArrowRight" || e.key === "ArrowUp") {
      e.preventDefault();
      idx = Math.min(REASONING_STOPS.length - 1, curEffort === "auto" ? 2 : idx + 1);
    } else if (e.key === "ArrowLeft" || e.key === "ArrowDown") {
      e.preventDefault();
      idx = Math.max(0, curEffort === "auto" ? 2 : idx - 1);
    } else if (e.key === "Home") {
      e.preventDefault();
      idx = 0;
    } else if (e.key === "End") {
      e.preventDefault();
      idx = REASONING_STOPS.length - 1;
    } else {
      return;
    }
    const nextVal = REASONING_STOPS[idx].value;
    updateReasoningPopoverVisual(nextVal, { burst: true });
    window.saveAgentReasoningEffort?.(nextVal, { silent: true });
  });

  pop.addEventListener("input", (e) => {
    if (e.target && e.target.id === "agentRsRange") {
      const idx = Math.max(0, Math.min(REASONING_STOPS.length - 1, Number(e.target.value) || 0));
      updateReasoningPopoverVisual(REASONING_STOPS[idx].value, { burst: true });
    }
  });

  pop.addEventListener("change", (e) => {
    if (e.target && e.target.id === "agentRsRange") {
      const idx = Math.max(0, Math.min(REASONING_STOPS.length - 1, Number(e.target.value) || 0));
      const val = REASONING_STOPS[idx].value;
      updateReasoningPopoverVisual(val, { burst: false });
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
  const customProtocol = isSettings && isCustomProv ? ($("sAgentCustomProtocol")?.value || "openai") : undefined;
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
    const customProtocol = isSettings && isCustomAgentProvider(provObj) ? ($("sAgentCustomProtocol")?.value || "openai") : undefined;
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

