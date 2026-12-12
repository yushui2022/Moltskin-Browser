/* ============================================================================
 * 销售与询盘工作台 v2：
 * 窗口先行实时操控 · 一键抓页建档 · 上下分屏终端 · 可折叠统一档案 · 找客雷达 · 内嵌实时破冰队列
 * ============================================================================ */
(function initSalesWorkspace() {
  const CHANNEL_LABELS = {
    linkedin: "LinkedIn",
    x: "X / Twitter",
    instagram: "Instagram",
    tiktok: "TikTok",
    youtube: "YouTube",
    whatsapp: "WhatsApp",
    email: "邮件",
    xiaohongshu: "小红书",
    website: "独立站",
    other: "其他",
  };
  const TIER_STYLES = {
    S: "background:#fef3c7;color:#92400e;border-color:#f59e0b",
    A: "background:#dbeafe;color:#1e40af;border-color:#93c5fd",
    B: "background:#f3f4f6;color:#374151;border-color:#d1d5db",
    C: "background:#fafafa;color:#6b7280;border-color:#e5e7eb",
  };
  const KIND_LABELS = {
    dm: "社媒私信",
    email: "邮件往来",
    quote: "报价/样品",
    call: "语音/视频",
    note: "跟进备忘",
    window_open: "打开窗口",
    stage_change: "阶段变更",
  };
  const SOCIAL_HINTS = ["linkedin", "x", "twitter", "instagram", "tiktok", "whatsapp", "youtube", "gmail", "xiaohongshu"];

  let salesState = {
    tab: "chat",          // "chat" | "radar" | "outreach"
    rhythm: "",           // "" | "needs_reply" | "followup_48h" | "pending_icebreak"
    stageProfileId: "",   // Currently selected fingerprint window in main stage (works even with 0 leads!)
    termOpen: false,      // Docked split terminal visible below live browser
    termExpanded: false,  // Full-stage terminal expansion
    drawerOpen: false,    // Collapsible right customer dossier drawer
    drawerTab: "timeline",// "timeline" | "edit"
    items: [],
    summary: {},
    scraperJobs: [],
    radarPresets: [],
    radarCandidates: [],
    radarMode: "keyword_comments",
    activeLeadId: "",
    activeLead: null,
    outreachIndex: 0,
    aiOptions: [],
    outreachOptions: [],
    termHistory: [],
    termHistIdx: -1,
    searchTimer: null,
  };

  /* ---------------- 真实内嵌指纹窗口 WebSocket 引擎（支持工作台 & 破冰队列双视口复用） ---------------- */
  const slLive = {
    slot: "chat",         // "chat" | "outreach"
    profileId: "",
    ws: null,
    decoding: false,
    latestBuf: null,
    deviceWidth: 1280,
    deviceHeight: 800,
    composing: false,
    pendingMove: null,
    moveRaf: 0,
    wheelAcc: null,
    wheelRaf: 0,
  };
  const _slTextDecoder = new TextDecoder("utf-8");

  function _slotEls(slot = slLive.slot) {
    if (slot === "outreach") {
      return {
        canvas: $("oqLiveCanvas"),
        stage: $("oqLiveStage"),
        overlay: $("oqLiveOverlay"),
        overlayTitle: $("oqLiveOverlayTitle"),
        overlaySub: $("oqLiveOverlaySub"),
        statusPill: $("oqLiveStatusPill"),
        urlInput: $("oqLiveUrlInput"),
        tabsBar: null,
      };
    }
    return {
      canvas: $("scLiveCanvas"),
      stage: $("scLiveStage"),
      overlay: $("scLiveOverlay"),
      overlayTitle: $("scLiveOverlayTitle"),
      overlaySub: $("scLiveOverlaySub"),
      statusPill: $("scLiveStatusPill"),
      urlInput: $("scLiveUrlInput"),
      tabsBar: $("scLiveTabsBar"),
    };
  }

  function _slSetStatus(text, ok = false, slot = slLive.slot) {
    const { statusPill } = _slotEls(slot);
    if (!statusPill) return;
    statusPill.textContent = text;
    if (ok) {
      statusPill.setAttribute("style", "margin:0;font-size:10.5px;flex-shrink:0;background:#dcfce7;color:#166534;border-color:#86efac");
    } else {
      statusPill.setAttribute("style", "margin:0;font-size:10.5px;flex-shrink:0");
    }
  }

  function _slTeardown() {
    if (slLive.moveRaf) { cancelAnimationFrame(slLive.moveRaf); slLive.moveRaf = 0; }
    if (slLive.wheelRaf) { cancelAnimationFrame(slLive.wheelRaf); slLive.wheelRaf = 0; }
    slLive.pendingMove = null;
    slLive.wheelAcc = null;
    slLive.latestBuf = null;
    if (slLive.ws) {
      const old = slLive.ws;
      slLive.ws = null;
      old.onopen = old.onmessage = old.onerror = old.onclose = null;
      try { old.close(); } catch (_) {}
    }
    slLive.profileId = "";
  }

  function _slCoords(ev, canvasEl) {
    const canvas = canvasEl || _slotEls().canvas;
    if (!canvas) return { x: 0, y: 0 };
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return { x: 0, y: 0 };
    const x = Math.max(0, Math.min(slLive.deviceWidth, ((ev.clientX - rect.left) / rect.width) * slLive.deviceWidth));
    const y = Math.max(0, Math.min(slLive.deviceHeight, ((ev.clientY - rect.top) / rect.height) * slLive.deviceHeight));
    return { x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10 };
  }

  function _slMods(ev) {
    return (ev.altKey ? 1 : 0) | (ev.ctrlKey ? 2 : 0) | (ev.metaKey ? 4 : 0) | (ev.shiftKey ? 8 : 0);
  }

  function _slPostInput(events) {
    if (!slLive.profileId || !events.length) return;
    if (slLive.ws && slLive.ws.readyState === WebSocket.OPEN) {
      slLive.ws.send(JSON.stringify({ type: "input", events }));
      return;
    }
    api(`/profiles/${encodeURIComponent(slLive.profileId)}/live/input`, {
      method: "POST",
      body: JSON.stringify({ events }),
    }).catch(() => {});
  }

  async function _slControl(action, extra = {}) {
    const pid = slLive.profileId || activeStageProfileId();
    if (!pid) return;
    if (slLive.ws && slLive.ws.readyState === WebSocket.OPEN) {
      slLive.ws.send(JSON.stringify({ type: "control", action, ...extra }));
      return;
    }
    try {
      const data = await api(`/profiles/${encodeURIComponent(pid)}/live/control`, {
        method: "POST",
        body: JSON.stringify({ action, ...extra }),
      });
      _slApplyMeta(data);
    } catch (err) { toast(err.message, true); }
  }

  function _slApplyMeta(meta) {
    if (!meta) return;
    const { urlInput, tabsBar } = _slotEls();
    if (meta.viewport?.width && meta.viewport?.height) {
      slLive.deviceWidth = meta.viewport.width;
      slLive.deviceHeight = meta.viewport.height;
    }
    if (meta.url && urlInput && document.activeElement !== urlInput) {
      urlInput.value = String(meta.url).startsWith("about:") ? "" : meta.url;
    }
    if (tabsBar && Array.isArray(meta.tabs) && meta.tabs.length) {
      tabsBar.hidden = false;
      const sig = meta.tabs.map((t) => `${t.target_id}:${t.active ? 1 : 0}:${t.title || t.url || ""}`).join("|");
      if (tabsBar.dataset.sig !== sig) {
        tabsBar.dataset.sig = sig;
        tabsBar.innerHTML = meta.tabs.map((t) => {
          const lbl = String(t.title || t.url || "新标签页").slice(0, 24);
          const actStyle = t.active
            ? "background:var(--accent);color:#fff;border-color:var(--accent)"
            : "background:var(--panel-2);color:var(--text-2);border-color:var(--border)";
          return `<button type="button" data-sl-tab="${esc(t.target_id)}" style="padding:2px 8px;border-radius:6px;border:1px solid;font-size:11px;cursor:pointer;white-space:nowrap;${actStyle}" title="${esc(t.url || lbl)}">${esc(lbl)}</button>`;
        }).join("") + `<button type="button" data-sl-newtab="1" style="padding:2px 7px;border-radius:6px;border:1px solid var(--border);background:var(--panel-2);font-size:11px;cursor:pointer">+</button>`;
      }
    }
  }

  async function _slPumpFrames() {
    if (slLive.decoding) return;
    slLive.decoding = true;
    const { canvas, overlay, urlInput } = _slotEls();
    const ctx = canvas?.getContext("2d", { alpha: false });
    try {
      while (slLive.latestBuf && canvas && ctx) {
        const buf = slLive.latestBuf;
        slLive.latestBuf = null;
        if (buf.byteLength < 8) continue;
        const metaLen = new DataView(buf, 0, 4).getUint32(0, false);
        if (4 + metaLen >= buf.byteLength) continue;
        let header;
        try { header = JSON.parse(_slTextDecoder.decode(new Uint8Array(buf, 4, metaLen))); } catch (_) { continue; }
        if (header.w > 0 && header.h > 0) {
          slLive.deviceWidth = header.w;
          slLive.deviceHeight = header.h;
        }
        if (header.url && urlInput && document.activeElement !== urlInput) {
          urlInput.value = String(header.url).startsWith("about:") ? "" : header.url;
        }
        const blob = new Blob([new Uint8Array(buf, 4 + metaLen)], { type: "image/jpeg" });
        if (typeof createImageBitmap === "function") {
          const bmp = await createImageBitmap(blob);
          if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
            canvas.width = bmp.width;
            canvas.height = bmp.height;
          }
          ctx.drawImage(bmp, 0, 0);
          bmp.close();
        }
        if (overlay) overlay.hidden = true;
        _slSetStatus("实时操控中", true);
      }
    } catch (_) {
    } finally {
      slLive.decoding = false;
      if (slLive.latestBuf) _slPumpFrames();
    }
  }

  async function _slConnect(profileId, slot = "chat") {
    if (!profileId) return;
    if (slLive.slot === slot && slLive.profileId === profileId && slLive.ws && slLive.ws.readyState === WebSocket.OPEN) return;
    _slTeardown();
    slLive.slot = slot;
    slLive.profileId = profileId;
    _slSetStatus("连接投屏中…", false, slot);
    const { stage, overlay } = _slotEls(slot);
    try {
      const sw = Math.max(720, Math.round(stage?.clientWidth || 1024));
      const sh = Math.max(460, Math.round(stage?.clientHeight || 640));
      const sess = await api(`/profiles/${encodeURIComponent(profileId)}/live/session`, {
        method: "POST",
        body: JSON.stringify({ width: sw, height: sh }),
      });
      if (slLive.profileId !== profileId || slLive.slot !== slot) return;
      if (slot === "chat" && (salesState.tab !== "chat" || salesState.termExpanded)) return;
      if (slot === "outreach" && salesState.tab !== "outreach") return;
      _slApplyMeta(sess);
      const ws = new WebSocket(sess.ws_url);
      ws.binaryType = "arraybuffer";
      slLive.ws = ws;
      ws.onopen = () => _slSetStatus("实时操控中", true, slot);
      ws.onmessage = (ev) => {
        if (ev.data instanceof ArrayBuffer) {
          slLive.latestBuf = ev.data;
          _slPumpFrames();
        } else if (typeof ev.data === "string") {
          try {
            const msg = JSON.parse(ev.data);
            if (msg.type === "meta") _slApplyMeta(msg);
          } catch (_) {}
        }
      };
      ws.onclose = () => {
        if (slLive.ws !== ws) return;
        slLive.ws = null;
        _slSetStatus("已断开", false, slot);
      };
    } catch (_) {
      _slSetStatus("窗口未启动", false, slot);
      if (overlay) overlay.hidden = false;
    }
  }

  /* ---------------- 通用工具与窗口优先级 ---------------- */
  function fmtMoney(v) {
    const n = Number(v || 0);
    if (!n) return "";
    if (n >= 10000) return `$${(n / 1000).toFixed(1)}k`;
    return `$${Math.round(n).toLocaleString()}`;
  }

  function fmtFollowers(n) {
    const v = Number(n || 0);
    if (!v) return "";
    if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M 粉`;
    if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K 粉`;
    return `${v} 粉`;
  }

  function fmtShortTime(iso) {
    if (!iso) return "";
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return iso.slice(5, 16).replace("T", " ");
      const m = String(d.getMonth() + 1).padStart(2, "0");
      const day = String(d.getDate()).padStart(2, "0");
      const hh = String(d.getHours()).padStart(2, "0");
      const mm = String(d.getMinutes()).padStart(2, "0");
      return `${m}-${day} ${hh}:${mm}`;
    } catch (_) { return ""; }
  }

  function orderedProfiles() {
    return (state.profiles || []).toSorted((a, b) => profileSeq(a.id) - profileSeq(b.id));
  }

  function isSocialProfile(p) {
    const plat = String(p.social_platform || "").toLowerCase();
    const name = String(p.name || "").toLowerCase();
    return Boolean(plat) || SOCIAL_HINTS.some((k) => name.includes(k));
  }

  function pickDefaultStageProfile() {
    const all = orderedProfiles();
    if (!all.length) return "";
    if (salesState.stageProfileId && all.some((p) => p.id === salesState.stageProfileId)) {
      return salesState.stageProfileId;
    }
    const runningSocial = all.find((p) => p.status === "running" && isSocialProfile(p));
    if (runningSocial) return runningSocial.id;
    const anyRunning = all.find((p) => p.status === "running");
    if (anyRunning) return anyRunning.id;
    const anySocial = all.find((p) => isSocialProfile(p));
    return (anySocial || all[0]).id;
  }

  function activeStageProfileId() {
    return salesState.stageProfileId || salesState.activeLead?.profile_id || pickDefaultStageProfile();
  }

  function findProfile(pid) {
    return (state.profiles || []).find((x) => x.id === pid) || null;
  }

  function autoSelectRadarProfileForChannel(channel) {
    const sel = $("radarProfileSelect");
    if (!sel) return;
    const ch = String(channel || "").toLowerCase();
    const keywords = {
      linkedin: ["linkedin", "领英"],
      x: ["x /", "twitter", " x ", "推特"],
      instagram: ["instagram", "ins", "ig"],
      tiktok: ["tiktok", "抖音"],
      youtube: ["youtube", "油管"],
    }[ch] || [ch];
    const match = orderedProfiles().find((p) => {
      const plat = String(p.social_platform || "").toLowerCase();
      const name = String(p.name || "").toLowerCase();
      return plat === ch || keywords.some((k) => k && name.includes(k));
    });
    if (match && Array.from(sel.options).some((o) => o.value === match.id)) sel.value = match.id;
  }

  function populateProfileSelects() {
    const ordered = orderedProfiles();
    const buildOpts = (emptyLabel) => {
      const head = emptyLabel ? `<option value="">${esc(emptyLabel)}</option>` : "";
      if (!ordered.length && !emptyLabel) return `<option value="">请先创建至少一个社媒指纹窗口</option>`;
      return head + ordered.map((p) => {
        const tag = p.status === "running" ? " ●运行中" : "";
        return `<option value="${esc(p.id)}">#${profileSeq(p.id)} ${esc(p.name)}${tag}</option>`;
      }).join("");
    };
    const targets = [
      ["salesProfileFilter", "全部窗口"],
      ["scStageProfileSelect", ""],
      ["scBindProfileSelect", "未绑定窗口"],
      ["radarProfileSelect", ""],
      ["oqProfileSelect", "未绑定窗口"],
      ["slProfileBind", "暂不绑定"],
      ["salesScraperProfileSelect", "保留原采集窗口"],
    ];
    for (const [id, emptyLbl] of targets) {
      const el = $(id);
      if (!el) continue;
      const prev = el.value;
      el.innerHTML = buildOpts(emptyLbl);
      if (id === "scStageProfileSelect") {
        const desired = salesState.stageProfileId || pickDefaultStageProfile();
        salesState.stageProfileId = desired;
        if (desired && Array.from(el.options).some((o) => o.value === desired)) el.value = desired;
      } else if (prev && Array.from(el.options).some((o) => o.value === prev)) {
        el.value = prev;
      } else if (id === "radarProfileSelect") {
        autoSelectRadarProfileForChannel($("radarChannel")?.value || "linkedin");
      }
    }
  }

  function renderHeaderBadges() {
    const s = salesState.summary || {};
    const urgent = (s.needs_reply || 0) + (s.followup_48h || 0);
    if ($("salesBadgeChat")) $("salesBadgeChat").textContent = String(urgent || s.total || 0);
    if ($("salesBadgeRadar")) $("salesBadgeRadar").textContent = String(salesState.radarCandidates.length || s.radar_pending || 0);
    if ($("salesBadgeOutreach")) $("salesBadgeOutreach").textContent = String(s.pending_icebreak || 0);
    if ($("srCntAll")) $("srCntAll").textContent = String(s.total || 0);
    if ($("srCntReply")) $("srCntReply").textContent = String(s.needs_reply || 0);
    if ($("srCnt48h")) $("srCnt48h").textContent = String(s.followup_48h || 0);
    if ($("srCntIce")) $("srCntIce").textContent = String(s.pending_icebreak || 0);
  }

  /* ---------------- 视图与布局切换（双栏/抽屉/分屏终端） ---------------- */
  function syncDrawerLayout() {
    const grid = $("salesPaneChat");
    const card = $("salesRightCard");
    const toggleBtn = $("scToggleDrawerBtn");
    const hasLead = Boolean(salesState.activeLead);
    const open = hasLead && salesState.drawerOpen;
    if (card) card.hidden = !open;
    if (grid) grid.classList.toggle("has-drawer", open);
    if (toggleBtn) {
      toggleBtn.classList.toggle("active", open);
      toggleBtn.disabled = !hasLead;
      toggleBtn.title = hasLead ? "展开/收起右侧客户档案与跟进记录" : "选中客户或点击「抓取当前页建档」后可查看档案";
    }
    if ($("scDrawerCount")) {
      const cnt = (salesState.activeLead?.activities || []).length;
      $("scDrawerCount").textContent = hasLead && cnt ? `(${cnt})` : "";
    }
  }

  function switchDrawerTab(tab) {
    salesState.drawerTab = tab;
    if ($("scDrawerTimeline")) $("scDrawerTimeline").hidden = tab !== "timeline";
    if ($("scDrawerEdit")) $("scDrawerEdit").hidden = tab !== "edit";
    $("scDrawerTabs")?.querySelectorAll("[data-drawer-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.drawerTab === tab);
    });
  }

  function syncTerminalLayout() {
    const dock = $("scModeTerminal");
    const liveStage = $("scLiveStage");
    const navRow = $("scLiveNavRow");
    const tabsBar = $("scLiveTabsBar");
    const compDock = $("scComposerDock");
    const toggleBtn = $("scToggleTermBtn");
    const expBtn = $("scTermExpandBtn");

    if (dock) {
      dock.hidden = !salesState.termOpen;
      dock.classList.toggle("expanded", salesState.termOpen && salesState.termExpanded);
    }
    const hideLive = salesState.termOpen && salesState.termExpanded;
    if (liveStage) liveStage.hidden = hideLive;
    if (navRow) navRow.hidden = hideLive;
    if (tabsBar && hideLive) tabsBar.hidden = true;
    if (compDock) compDock.hidden = hideLive;
    if (toggleBtn) toggleBtn.classList.toggle("active", salesState.termOpen);
    if (expBtn) expBtn.textContent = salesState.termExpanded ? "分屏模式" : "全屏终端";

    if (salesState.termOpen) {
      ensureTerminalWelcome();
      if (hideLive) _slTeardown();
      setTimeout(() => $("scTermInput")?.focus(), 40);
    }
    if (!hideLive && salesState.tab === "chat") {
      syncChatLiveView();
    }
  }

  function switchMainTab(tab) {
    salesState.tab = tab;
    const isChat = tab === "chat";
    const isRadar = tab === "radar";
    const isOutreach = tab === "outreach";
    if ($("salesPaneChat")) $("salesPaneChat").hidden = !isChat;
    if ($("salesPaneRadar")) $("salesPaneRadar").hidden = !isRadar;
    if ($("salesPaneOutreach")) $("salesPaneOutreach").hidden = !isOutreach;
    $("salesTabChatBtn")?.classList.toggle("active", isChat);
    $("salesTabRadarBtn")?.classList.toggle("active", isRadar);
    $("salesTabOutreachBtn")?.classList.toggle("active", isOutreach);
    _slTeardown();
    if (isRadar) renderRadarPane();
    else if (isOutreach) renderOutreachQueue();
    else {
      renderChatList();
      syncDrawerLayout();
      syncChatLiveView();
    }
  }

  /* ---------------- 实战工作台：实时指纹视口同步（窗口先行，0 客户立即可用） ---------------- */
  function syncChatLiveView() {
    const { overlay, overlayTitle, overlaySub, tabsBar } = _slotEls("chat");
    if (salesState.tab !== "chat" || state.page !== "sales-hub" || (salesState.termOpen && salesState.termExpanded)) {
      if (slLive.slot === "chat") _slTeardown();
      return;
    }
    const pid = activeStageProfileId();
    const prof = findProfile(pid);
    const lead = salesState.activeLead;
    if (!pid || !prof) {
      _slTeardown();
      if (tabsBar) tabsBar.hidden = true;
      if (overlay) overlay.hidden = false;
      if (overlayTitle) overlayTitle.textContent = "尚未创建任何社媒指纹窗口";
      if (overlaySub) overlaySub.textContent = "请先前往「浏览器窗口」创建一个社媒指纹窗口，即可直接在此工作台实时操控并抓客建档。";
      _slSetStatus("无窗口", false, "chat");
      return;
    }
    if ($("scStageProfileSelect") && $("scStageProfileSelect").value !== pid) {
      $("scStageProfileSelect").value = pid;
    }
    const isRunning = prof.status === "running";
    if (!isRunning) {
      if (slLive.slot === "chat") _slTeardown();
      if (tabsBar) tabsBar.hidden = true;
      if (overlay) overlay.hidden = false;
      if (overlayTitle) overlayTitle.textContent = `窗口「#${profileSeq(pid)} ${prof.name}」准备就绪`;
      if (overlaySub) {
        overlaySub.textContent = lead
          ? `点击下方按钮启动该独立指纹窗口并直达「${lead.name}」的 ${lead.conversation_url || lead.profile_url || (CHANNEL_LABELS[lead.channel] || "社媒主页")}，画面会实时投屏在此处直接交互。`
          : "无需先填客户表——点击下方按钮直接启动该指纹窗口并实时投屏到这里，边看私信边逛社媒，遇到意向客户点右上角「抓取当前页建档」即可一键沉淀。";
      }
      _slSetStatus("未启动", false, "chat");
      return;
    }
    _slConnect(pid, "chat");
  }

  /* ==================== TAB 1：左侧列表（有客户列客户，0 客户直接列可用社媒指纹窗口） ==================== */
  function rhythmPillHtml(it) {
    if (it.needs_reply) return `<span class="tag" style="margin:0;font-size:10px;background:#fef2f2;color:#dc2626;border-color:#fca5a5">待回复</span>`;
    if (it.followup_48h) {
      const h = it.hours_waiting >= 48 ? `${it.hours_waiting}h未回` : "48h回温";
      return `<span class="tag" style="margin:0;font-size:10px;background:#fffbeb;color:#b45309;border-color:#fcd34d">${esc(h)}</span>`;
    }
    if (it.pending_icebreak) return `<span class="tag" style="margin:0;font-size:10px;background:#f0fdf4;color:#15803d;border-color:#86efac">待破冰</span>`;
    if (it.stage === "won") return `<span class="tag" style="margin:0;font-size:10px;background:#dcfce7;color:#166534;border-color:#86efac">已成交</span>`;
    return "";
  }

  function renderChatList() {
    const box = $("salesChatList");
    if (!box) return;
    const items = salesState.items || [];
    if (!items.length) {
      const profiles = orderedProfiles()
        .toSorted((a, b) => {
          const score = (p) => (p.status === "running" ? 4 : 0) + (isSocialProfile(p) ? 2 : 0);
          return score(b) - score(a) || profileSeq(a.id) - profileSeq(b.id);
        })
        .slice(0, 8);
      const curPid = activeStageProfileId();
      const winHtml = profiles.length
        ? profiles.map((p) => {
            const running = p.status === "running";
            const active = p.id === curPid;
            const plat = CHANNEL_LABELS[String(p.social_platform || "").toLowerCase()] || (running ? "运行中 · 点即投屏" : "点即启动开窗");
            return `
              <button type="button" class="sales-win-item${active ? " active" : ""}" data-quick-win="${esc(p.id)}">
                <span class="sales-win-dot${running ? " running" : ""}"></span>
                <div style="min-width:0;flex:1">
                  <div class="ellipsis" style="font-size:12px;font-weight:600;color:var(--text)">#${profileSeq(p.id)} ${esc(p.name)}</div>
                  <div class="muted ellipsis" style="font-size:10.5px">${esc(plat)}</div>
                </div>
                <span class="tag" style="margin:0;font-size:10px;padding:1px 6px">${running ? "进入" : "开窗"}</span>
              </button>
            `;
          }).join("")
        : `<div class="muted" style="font-size:11.5px;text-align:center;padding:12px 6px">暂无指纹窗口，请先去「浏览器窗口」创建</div>`;

      box.innerHTML = `
        <div style="padding:10px;display:flex;flex-direction:column;gap:8px">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:4px">
            <span style="font-size:11.5px;font-weight:600;color:var(--text)">快捷打开社媒窗口</span>
            <span class="muted" style="font-size:10.5px">边逛边收客户</span>
          </div>
          <div style="display:flex;flex-direction:column;gap:6px">${winHtml}</div>
          <button type="button" class="btn small" data-empty-go-radar="1" style="margin-top:4px;justify-content:center;font-size:11.5px">去「社媒找客雷达」批量挖客 →</button>
        </div>
      `;
      return;
    }

    box.innerHTML = items.map((it) => {
      const active = it.id === salesState.activeLeadId;
      const tierStyle = TIER_STYLES[it.intent_tier] || TIER_STYLES.B;
      const conflictDot = it.conflict_count > 0
        ? `<span class="tag" style="margin:0;font-size:9.5px;background:#fef2f2;color:#b91c1c;border-color:#fca5a5">撞号</span>`
        : "";
      const bg = active ? "background:var(--panel-2);border-left:3px solid var(--accent)" : "border-left:3px solid transparent";
      return `
        <button type="button" data-chat-select="${esc(it.id)}" style="text-align:left;padding:9px 10px;border:0;border-bottom:1px solid var(--border);cursor:pointer;display:flex;flex-direction:column;gap:4px;${bg}">
          <div style="display:flex;align-items:center;gap:5px;min-width:0">
            <strong class="ellipsis" style="font-size:12.5px;flex:1;color:var(--text)">${esc(it.name)}</strong>
            <span class="tag" style="margin:0;font-size:10px;padding:0 5px;${tierStyle}">${esc(it.intent_tier)}</span>
            ${rhythmPillHtml(it)}
            ${conflictDot}
          </div>
          <div class="muted ellipsis" style="font-size:11px">
            ${esc([CHANNEL_LABELS[it.channel] || it.channel, it.profile_name ? `#${profileSeq(it.profile_id)} ${it.profile_name}` : "未绑窗"].join(" · "))}
          </div>
          <div class="ellipsis" style="font-size:11px;color:var(--text-2)">
            ${esc([it.role_title, it.company].filter(Boolean).join(" @ ") || it.last_message_snippet || "点击操控绑定指纹窗口")}
          </div>
        </button>
      `;
    }).join("");
  }

  function renderRecordPanel(lead, { preserveInputs = false } = {}) {
    if (!preserveInputs) {
      if ($("recName")) $("recName").value = lead.name || "";
      if ($("recCompany")) $("recCompany").value = lead.company || "";
      if ($("recRole")) $("recRole").value = lead.role_title || "";
      if ($("recEmail")) $("recEmail").value = lead.email || "";
      if ($("recWhatsapp")) $("recWhatsapp").value = lead.whatsapp || lead.phone || "";
      if ($("recEstValue")) $("recEstValue").value = lead.estimated_value ? String(lead.estimated_value) : "";
      if ($("recConvUrl")) $("recConvUrl").value = lead.conversation_url || lead.profile_url || "";
      if ($("recFollowers")) $("recFollowers").value = lead.followers_count ? String(lead.followers_count) : "";
      if ($("recNotes")) $("recNotes").value = lead.notes || "";
    }
    const listBox = $("scRecordList");
    if (!listBox) return;
    const acts = lead.activities || [];
    if (!acts.length) {
      listBox.innerHTML = `<div class="muted" style="font-size:11.5px;padding:10px;border:1px dashed var(--border);border-radius:7px;text-align:center">暂无跟进记录，可直接输入或点「抓窗口摘要」。</div>`;
      return;
    }
    listBox.innerHTML = acts.map((a) => {
      const dirLbl = a.direction === "inbound" ? "客户" : a.direction === "outbound" ? "我方" : "系统";
      const kLbl = KIND_LABELS[a.kind] || a.kind;
      const badgeStyle = a.direction === "inbound"
        ? "background:#fef2f2;color:#b91c1c;border-color:#fca5a5"
        : a.direction === "outbound"
          ? "background:#eff6ff;color:#1d4ed8;border-color:#bfdbfe"
          : "";
      return `
        <div style="padding:7px 8px;border:1px solid var(--border);border-radius:7px;background:var(--panel-2);font-size:11.5px">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:3px">
            <div style="display:flex;align-items:center;gap:4px">
              <span class="tag" style="margin:0;font-size:9.5px;padding:0 5px;${badgeStyle}">${esc(dirLbl)}</span>
              <span class="muted" style="font-size:10.5px">${esc(kLbl)}</span>
            </div>
            <span class="mono muted" style="font-size:10px">${esc(fmtShortTime(a.created_at))}</span>
          </div>
          <div style="color:var(--text);white-space:pre-wrap;line-height:1.45">${esc(a.content)}</div>
        </div>
      `;
    }).join("");
  }

  /* ---------------- 窗口终端 ---------------- */
  function appendTermLine(text, color = "#e2e8f0") {
    const log = $("scTermLog");
    if (!log) return;
    const div = document.createElement("div");
    div.style.color = color;
    div.style.marginBottom = "5px";
    div.textContent = text;
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
  }

  function ensureTerminalWelcome() {
    const log = $("scTermLog");
    if (!log) return;
    const pid = activeStageProfileId();
    const prof = findProfile(pid);
    const lead = salesState.activeLead;
    const tag = `${lead?.id || "free"}:${pid || "none"}`;
    if ($("scTermPrompt")) {
      $("scTermPrompt").textContent = pid ? `#${profileSeq(pid) || "win"}>` : "moltskin>";
    }
    if (log.dataset.boundTag !== tag) {
      log.dataset.boundTag = tag;
      log.replaceChildren();
      const winLabel = prof ? `#${profileSeq(pid)} ${prof.name}` : "未选择指纹窗口";
      appendTermLine(`Moltskin 窗口终端 · 窗口：${winLabel}${lead ? ` | 客户：${lead.name}` : " | 自由浏览模式"}`, "#38bdf8");
      appendTermLine("常用命令：inbox（直达私信箱）· snap · click @1 · fill @2 文本 · capture（抓当前页建档）· grab --save · help", "#94a3b8");
    }
  }

  async function runTerminalCommand(cmdText) {
    const cmd = (cmdText || "").trim();
    if (!cmd) return;
    salesState.termHistory.unshift(cmd);
    if (salesState.termHistory.length > 40) salesState.termHistory.pop();
    salesState.termHistIdx = -1;

    const pid = activeStageProfileId();
    const promptText = $("scTermPrompt")?.textContent || "moltskin>";
    appendTermLine(`${promptText} ${cmd}`, "#4ade80");
    try {
      const res = await api("/sales-ops/terminal/exec", {
        method: "POST",
        body: JSON.stringify({
          command: cmd,
          lead_id: salesState.activeLeadId || "",
          profile_id: pid || "",
        }),
      });
      appendTermLine(res.output || "OK", "#e2e8f0");
      if (res.created_lead_id) {
        await loadSalesHub();
        await selectChatLead(res.created_lead_id, { openDrawer: true });
      } else if (res.refresh_lead && salesState.activeLeadId) {
        const fresh = await api(`/sales-ops/leads/${salesState.activeLeadId}`);
        renderActiveChat(fresh, { preserveAiOptions: true, preserveRecordInputs: true });
      }
      if (res.refresh_radar || res.refresh_live) {
        if (typeof refresh === "function") await refresh({ silent: true });
        if (res.refresh_live && pid) {
          populateProfileSelects();
          if (!salesState.termExpanded) await _slConnect(pid, "chat");
        }
        if (res.refresh_radar) loadSalesHub();
      }
    } catch (err) {
      appendTermLine(`错误：${err.message}`, "#f87171");
    }
  }

  /* ---------------- 客户激活渲染（联动主舞台 + 可折叠右侧抽屉） ---------------- */
  function renderActiveChat(lead, { preserveAiOptions = false, preserveRecordInputs = false, openDrawer = null } = {}) {
    const sameLead = Boolean(lead && lead.id && lead.id === salesState.activeLeadId);
    salesState.activeLeadId = lead ? lead.id : "";
    salesState.activeLead = lead || null;
    if (!preserveAiOptions || !sameLead) {
      salesState.aiOptions = [];
      if ($("scAiOptionsBox")) { $("scAiOptionsBox").hidden = true; $("scAiOptionsBox").replaceChildren(); }
    }
    if (openDrawer !== null) salesState.drawerOpen = Boolean(openDrawer);
    else if (!lead) salesState.drawerOpen = false;

    const hasLead = Boolean(lead);
    if ($("scLeadContextBar")) $("scLeadContextBar").hidden = !hasLead;
    if ($("scLogSentQuickBtn")) $("scLogSentQuickBtn").disabled = !hasLead;
    if ($("scGenOptionsBtn")) $("scGenOptionsBtn").disabled = !hasLead;

    if (!lead) {
      if ($("scRhythmBanner")) $("scRhythmBanner").hidden = true;
      populateProfileSelects();
      syncDrawerLayout();
      if (salesState.termOpen) ensureTerminalWelcome();
      syncChatLiveView();
      renderChatList();
      return;
    }

    if (lead.profile_id) salesState.stageProfileId = lead.profile_id;
    populateProfileSelects();

    $("scName").textContent = lead.name;
    $("scTierTag").textContent = `${lead.intent_tier} 级`;
    $("scTierTag").setAttribute("style", `margin:0;font-size:10.5px;${TIER_STYLES[lead.intent_tier] || TIER_STYLES.B}`);
    $("scChannelTag").textContent = CHANNEL_LABELS[lead.channel] || lead.channel;

    const banner = $("scRhythmBanner");
    if (lead.needs_reply) {
      banner.hidden = false;
      banner.setAttribute("style", "padding:6px 12px;border-bottom:1px solid #fecaca;background:#fef2f2;color:#991b1b;display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:11.5px");
      $("scRhythmText").textContent = "客户有最新反馈待回复，可直接在窗口回复或点右侧 AI 生成 3 版接话";
      $("scBannerActionBtn").textContent = "AI 3 版接话";
      $("scBannerActionBtn").dataset.bannerScenario = "inquiry_reply";
    } else if (lead.followup_48h) {
      banner.hidden = false;
      banner.setAttribute("style", "padding:6px 12px;border-bottom:1px solid #fde68a;background:#fffbeb;color:#92400e;display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:11.5px");
      $("scRhythmText").textContent = `已超 ${Math.max(48, lead.hours_waiting || 48)} 小时未收到回复，建议轻度回温防冷场`;
      $("scBannerActionBtn").textContent = "48h 回温话术";
      $("scBannerActionBtn").dataset.bannerScenario = "followup_warmup";
    } else if (lead.pending_icebreak) {
      banner.hidden = false;
      banner.setAttribute("style", "padding:6px 12px;border-bottom:1px solid #bbf7d0;background:#f0fdf4;color:#166534;display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:11.5px");
      $("scRhythmText").textContent = "新入池的高净值客户，尚未发出首次破冰私信";
      $("scBannerActionBtn").textContent = "生成个性化破冰";
      $("scBannerActionBtn").dataset.bannerScenario = "icebreaker";
    } else {
      banner.hidden = true;
    }

    if ($("scLiveUrlInput") && !sameLead) {
      $("scLiveUrlInput").value = lead.conversation_url || lead.profile_url || "";
    }

    // Unified right dossier drawer
    const cCard = $("scConflictCard");
    if (lead.conflicts && lead.conflicts.length) {
      cCard.hidden = false;
      const hitStr = lead.conflicts.map((c) => `「${c.name}」(${c.profile_name || "未绑窗"})`).join("、");
      cCard.textContent = `跨窗口防撞号预警：该客户已在 ${hitStr} 存在记录，请避免多号重复触达。`;
    } else {
      cCard.hidden = true;
    }
    const sigs = [...(lead.signal_reasons || []), ...(lead.tags || [])].filter((v, i, arr) => v && arr.indexOf(v) === i);
    $("scSignalsBox").innerHTML = sigs.length
      ? sigs.map((s) => `<span class="tag" style="margin:0;font-size:10px">${esc(s)}</span>`).join("")
      : `<span class="muted" style="font-size:11px">暂无标签</span>`;
    $("scValueLine").textContent = [fmtFollowers(lead.followers_count), lead.estimated_value > 0 ? `预估 ${fmtMoney(lead.estimated_value)}` : ""].filter(Boolean).join(" · ");
    $("scOriginContext").textContent = lead.notes || lead.last_message_snippet || "暂无原帖摘录";
    $("scStageSelect").value = lead.stage || "new";
    $("scBindProfileSelect").value = lead.profile_id || "";
    $("scTierSelect").value = lead.intent_tier || "A";
    const contacts = [
      lead.social_handle,
      lead.email,
      lead.whatsapp ? `WA: ${lead.whatsapp}` : "",
      lead.conversation_url || lead.profile_url,
    ].filter(Boolean);
    $("scContactBox").textContent = contacts.join("\n") || "暂无公开联系方式";

    renderRecordPanel(lead, { preserveInputs: preserveRecordInputs && sameLead });
    syncDrawerLayout();
    if (salesState.termOpen) ensureTerminalWelcome();
    syncChatLiveView();
    renderChatList();
  }

  async function selectChatLead(leadId, { openDrawer = true } = {}) {
    if (!leadId) return;
    try {
      const lead = await api(`/sales-ops/leads/${leadId}`);
      renderActiveChat(lead, { openDrawer });
    } catch (err) { toast(err.message, true); }
  }

  async function requestAiThreeOptions(leadId, scenario, lang, targetBoxId, targetTextareaId, providerHintId) {
    try {
      const res = await api(`/sales-ops/leads/${leadId}/reply-options`, {
        method: "POST",
        body: JSON.stringify({
          scenario,
          language: lang,
          offer_context: targetBoxId === "oqOptionChips" ? ($("oqOfferHint")?.value || "").trim() : "",
        }),
      });
      const opts = res.options || [];
      if (targetBoxId === "oqOptionChips") salesState.outreachOptions = opts;
      else salesState.aiOptions = opts;
      if (providerHintId && $(providerHintId)) {
        $(providerHintId).textContent = res.used_llm ? `AI · ${res.provider}` : res.provider;
      }
      const box = $(targetBoxId);
      if (box) {
        box.hidden = !opts.length;
        box.innerHTML = opts.map((o, idx) => `
          <button type="button" data-pick-opt-box="${esc(targetBoxId)}" data-pick-opt-idx="${idx}" style="text-align:left;padding:6px 8px;border-radius:7px;border:1px solid var(--border);background:var(--panel-2);cursor:pointer;display:flex;flex-direction:column;gap:2px">
            <strong style="font-size:10.5px;color:var(--accent)">${esc(o.style)}</strong>
            <span style="font-size:11px;color:var(--text-2);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;line-height:1.35">${esc(o.text)}</span>
          </button>
        `).join("");
      }
      if (opts[0] && $(targetTextareaId) && !$(targetTextareaId).value.trim()) {
        $(targetTextareaId).value = opts[0].text;
      }
    } catch (err) { toast(err.message, true); }
  }

  /* ==================== TAB 2：社媒找客雷达 ==================== */
  function setRadarMode(mode) {
    salesState.radarMode = mode;
    const isKw = mode === "keyword_comments";
    if ($("radarFieldKeywords")) $("radarFieldKeywords").hidden = !isKw;
    if ($("radarFieldUrl")) $("radarFieldUrl").hidden = !isKw;
    if ($("radarFieldRole")) $("radarFieldRole").hidden = isKw;
    if ($("radarFieldIndustry")) $("radarFieldIndustry").hidden = isKw;
    $("radarModeSeg")?.querySelectorAll("button[data-radar-mode]").forEach((b) => {
      b.classList.toggle("active", b.dataset.radarMode === mode);
    });
  }

  function renderRadarPane() {
    populateProfileSelects();
    const presetsBar = $("radarPresetsBar");
    if (presetsBar && salesState.radarPresets.length) {
      presetsBar.innerHTML = salesState.radarPresets.map((p) => `
        <button type="button" class="btn small" data-radar-preset="${esc(p.id)}" style="height:26px;font-size:11.5px" title="${esc(p.desc)}">${esc(p.label)}</button>
      `).join("");
    }
    const list = salesState.radarCandidates || [];
    if ($("radarCountHint")) $("radarCountHint").textContent = `待筛选 ${list.length} 位高净值候选`;
    const box = $("radarCandidateList");
    if (!box) return;
    if (!list.length) {
      box.innerHTML = `
        <div class="card" style="grid-column:1/-1;padding:34px 20px;text-align:center">
          <div style="font-weight:600;font-size:14px;margin-bottom:6px">候选流暂无待审核客户</div>
          <div class="muted" style="font-size:12.5px;line-height:1.6">点上方常用打法或填入关键词/竞品帖子链接，选择社媒指纹窗口点「启动雷达找高净值客户」即可挖客。</div>
        </div>
      `;
      return;
    }
    box.innerHTML = list.map((c) => {
      const tierStyle = TIER_STYLES[c.intent_tier] || TIER_STYLES.B;
      const reasons = (c.signal_reasons || []).map((r) => `<span class="tag" style="margin:0;font-size:10.5px;background:#f0fdf4;color:#166534;border-color:#bbf7d0">${esc(r)}</span>`).join("");
      const conflictHtml = c.conflict_count > 0
        ? `<span class="tag" style="margin:0;font-size:10.5px;background:#fef2f2;color:#b91c1c;border-color:#fca5a5">线索池已存在 (${c.conflict_count})</span>`
        : "";
      return `
        <div class="card" style="padding:13px 14px;display:flex;flex-direction:column;gap:8px">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <strong style="font-size:14px">${esc(c.name)}</strong>
            <span class="tag" style="margin:0;font-size:10.5px;${tierStyle}">${esc(c.intent_tier)} 级</span>
            <span class="tag" style="margin:0;font-size:10.5px">${esc(CHANNEL_LABELS[c.channel] || c.channel)}</span>
            ${conflictHtml}
          </div>
          <div class="muted ellipsis" style="font-size:11.5px">${esc([c.role_title, c.company, c.social_handle, c.email, fmtFollowers(c.followers_count)].filter(Boolean).join(" · ") || c.profile_url)}</div>
          <div style="display:flex;flex-wrap:wrap;gap:4px">${reasons}</div>
          <div style="padding:8px 10px;border-radius:8px;background:var(--panel-2);border:1px solid var(--border);font-size:11.5px;line-height:1.5;color:var(--text-2);max-height:76px;overflow:hidden">${esc(c.post_context || "发现于社媒搜索页")}</div>
          ${c.suggested_opener ? `<div style="font-size:11.5px;color:var(--muted);line-height:1.45"><strong style="color:var(--text)">AI 建议破冰：</strong>${esc(c.suggested_opener)}</div>` : ""}
          <div style="display:flex;gap:6px;margin-top:auto;padding-top:4px">
            <button type="button" class="btn small primary" data-radar-accept="${esc(c.id)}" data-radar-mode-go="outreach">加入破冰队列</button>
            <button type="button" class="btn small" data-radar-accept="${esc(c.id)}" data-radar-mode-go="chat">进工作台开窗</button>
            <button type="button" class="btn small" data-radar-skip="${esc(c.id)}" style="margin-left:auto">跳过</button>
          </div>
        </div>
      `;
    }).join("");
  }

  /* ==================== TAB 3：AI 半自动破冰队列（含右侧内嵌实时窗口） ==================== */
  function getOutreachList() {
    return (salesState.items || []).filter((it) => it.pending_icebreak);
  }

  function syncOutreachLiveView(cur) {
    const { overlay, overlayTitle, overlaySub, urlInput } = _slotEls("outreach");
    if (!cur || salesState.tab !== "outreach" || state.page !== "sales-hub") {
      if (slLive.slot === "outreach") _slTeardown();
      return;
    }
    const pid = $("oqProfileSelect")?.value || cur.profile_id || "";
    const prof = findProfile(pid);
    if (urlInput && document.activeElement !== urlInput) {
      urlInput.value = cur.conversation_url || cur.profile_url || "";
    }
    if (!pid || !prof) {
      if (slLive.slot === "outreach") _slTeardown();
      if (overlay) overlay.hidden = false;
      if (overlayTitle) overlayTitle.textContent = "请先在左侧选择发送破冰的指纹窗口";
      if (overlaySub) overlaySub.textContent = "选好对应社媒指纹窗口后，点「1. 加载到右侧实时窗」即可直接在这里查看 TA 主页并键入私信。";
      _slSetStatus("未选窗", false, "outreach");
      return;
    }
    if (prof.status !== "running") {
      if (slLive.slot === "outreach") _slTeardown();
      if (overlay) overlay.hidden = false;
      if (overlayTitle) overlayTitle.textContent = `窗口「#${profileSeq(pid)} ${prof.name}」尚未启动`;
      if (overlaySub) overlaySub.textContent = `点击下方按钮或「1. 加载到右侧实时窗」，将启动该窗口并直达 ${cur.name} 的主页/私信框。`;
      _slSetStatus("未启动", false, "outreach");
      return;
    }
    _slConnect(pid, "outreach");
  }

  function renderOutreachQueue() {
    populateProfileSelects();
    const queue = getOutreachList();
    if ($("outreachEmpty")) $("outreachEmpty").hidden = queue.length > 0;
    if ($("outreachActive")) $("outreachActive").hidden = queue.length === 0;
    if (!queue.length) {
      if (slLive.slot === "outreach") _slTeardown();
      return;
    }
    if (salesState.outreachIndex >= queue.length) salesState.outreachIndex = 0;
    if (salesState.outreachIndex < 0) salesState.outreachIndex = queue.length - 1;
    const cur = queue[salesState.outreachIndex];

    $("oqProgressText").textContent = `待破冰第 ${salesState.outreachIndex + 1} / ${queue.length} 位`;
    $("oqName").textContent = cur.name;
    $("oqTierBadge").textContent = `${cur.intent_tier} 级`;
    $("oqTierBadge").setAttribute("style", `margin:0;${TIER_STYLES[cur.intent_tier] || TIER_STYLES.B}`);
    $("oqChannelBadge").textContent = CHANNEL_LABELS[cur.channel] || cur.channel;
    $("oqRoleCompany").textContent = [cur.role_title, cur.company, cur.social_handle, fmtFollowers(cur.followers_count), fmtMoney(cur.estimated_value)].filter(Boolean).join(" · ") || "高净值目标客户";

    const cWarn = $("oqConflictWarn");
    if (cur.conflicts && cur.conflicts.length) {
      cWarn.hidden = false;
      cWarn.textContent = `跨窗口撞号提示：已有 ${cur.conflicts.length} 条同客记录，建议确认后再发。`;
    } else {
      cWarn.hidden = true;
    }
    const sigs = [...(cur.signal_reasons || []), ...(cur.tags || [])].filter((v, i, arr) => v && arr.indexOf(v) === i);
    $("oqSignals").innerHTML = sigs.length
      ? sigs.map((s) => `<span class="tag" style="margin:0;font-size:10.5px">${esc(s)}</span>`).join("")
      : `<span class="muted" style="font-size:11px">高意向线索</span>`;
    $("oqContext").textContent = cur.notes || cur.last_message_snippet || "暂无原帖背景";
    $("oqProfileSelect").value = cur.profile_id || activeStageProfileId() || "";

    if ($("oqMessageBox").dataset.leadId !== cur.id) {
      $("oqMessageBox").dataset.leadId = cur.id;
      const m = (cur.notes || "").match(/【AI 建议破冰】(.+)/);
      $("oqMessageBox").value = m ? m[1].trim() : "";
      if ($("oqOptionChips")) { $("oqOptionChips").hidden = true; $("oqOptionChips").replaceChildren(); }
      if (!$("oqMessageBox").value) {
        requestAiThreeOptions(cur.id, "icebreaker", $("oqLangSelect")?.value || "en", "oqOptionChips", "oqMessageBox", "");
      }
    }
    syncOutreachLiveView(cur);
  }

  /* ==================== 核心数据加载 ==================== */
  async function loadSalesHub() {
    populateProfileSelects();
    const qs = new URLSearchParams();
    const q = ($("salesSearchInput")?.value || "").trim();
    const ch = $("salesChannelFilter")?.value || "";
    const pid = $("salesProfileFilter")?.value || "";
    if (q) qs.set("q", q);
    if (ch) qs.set("channel", ch);
    if (pid) qs.set("profile_id", pid);
    if (salesState.rhythm) qs.set("rhythm", salesState.rhythm);
    try {
      const data = await api(`/sales-ops/overview?${qs.toString()}`);
      salesState.items = data.items || [];
      salesState.summary = data.summary || {};
      salesState.scraperJobs = data.scraper_jobs || [];
      salesState.radarPresets = data.radar_presets || [];
      salesState.radarCandidates = data.radar_candidates || [];
      renderHeaderBadges();
      renderChatList();
      if (salesState.tab === "radar") renderRadarPane();
      if (salesState.tab === "outreach") renderOutreachQueue();
      if (salesState.activeLeadId && salesState.items.some((x) => x.id === salesState.activeLeadId)) {
        const fresh = await api(`/sales-ops/leads/${salesState.activeLeadId}`);
        renderActiveChat(fresh, { preserveAiOptions: true, preserveRecordInputs: true });
      } else if (!salesState.activeLeadId && salesState.items.length && !salesState.stageProfileId) {
        await selectChatLead(salesState.items[0].id, { openDrawer: true });
      } else if (salesState.activeLeadId && !salesState.items.some((x) => x.id === salesState.activeLeadId)) {
        renderActiveChat(null);
      } else {
        syncDrawerLayout();
        if (salesState.tab === "chat") syncChatLiveView();
      }
    } catch (err) { toast(err.message, true); }
  }
  window.loadSalesHub = loadSalesHub;
  window.addEventListener("hashchange", () => {
    if (location.hash !== "#/sales-hub") _slTeardown();
  });

  /* ==================== 事件绑定：双视口 Canvas 实时交互 ==================== */
  function bindLiveCanvasEvents(canvasEl) {
    if (!canvasEl) return;
    canvasEl.addEventListener("contextmenu", (e) => e.preventDefault());
    canvasEl.addEventListener("mousedown", (e) => {
      e.preventDefault();
      canvasEl.focus({ preventScroll: true });
      const { x, y } = _slCoords(e, canvasEl);
      const btn = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
      const mods = _slMods(e);
      _slPostInput([
        { kind: "mouse", type: "mouseMoved", x, y, button: "none", buttons: 0, modifiers: mods },
        { kind: "mouse", type: "mousePressed", x, y, button: btn, buttons: e.buttons || 1, clickCount: e.detail || 1, modifiers: mods },
      ]);
    });
    canvasEl.addEventListener("mouseup", (e) => {
      const { x, y } = _slCoords(e, canvasEl);
      const btn = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
      _slPostInput([{ kind: "mouse", type: "mouseReleased", x, y, button: btn, buttons: e.buttons || 0, clickCount: e.detail || 1, modifiers: _slMods(e) }]);
    });
    canvasEl.addEventListener("mousemove", (e) => {
      if (!slLive.profileId) return;
      const { x, y } = _slCoords(e, canvasEl);
      slLive.pendingMove = { kind: "mouse", type: "mouseMoved", x, y, button: e.buttons & 1 ? "left" : "none", buttons: e.buttons || 0, modifiers: _slMods(e) };
      if (!slLive.moveRaf) {
        slLive.moveRaf = requestAnimationFrame(() => {
          slLive.moveRaf = 0;
          const mv = slLive.pendingMove;
          slLive.pendingMove = null;
          if (mv) _slPostInput([mv]);
        });
      }
    });
    canvasEl.addEventListener("wheel", (e) => {
      e.preventDefault();
      const { x, y } = _slCoords(e, canvasEl);
      if (!slLive.wheelAcc) slLive.wheelAcc = { x, y, deltaX: 0, deltaY: 0, modifiers: _slMods(e) };
      slLive.wheelAcc.x = x;
      slLive.wheelAcc.y = y;
      slLive.wheelAcc.deltaX += e.deltaX;
      slLive.wheelAcc.deltaY += e.deltaY;
      if (!slLive.wheelRaf) {
        slLive.wheelRaf = requestAnimationFrame(() => {
          slLive.wheelRaf = 0;
          const w = slLive.wheelAcc;
          slLive.wheelAcc = null;
          if (w) _slPostInput([{ kind: "wheel", ...w }]);
        });
      }
    }, { passive: false });
    canvasEl.addEventListener("keydown", (e) => {
      if (slLive.composing || e.isComposing || e.keyCode === 229) return;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "v") {
        navigator.clipboard?.readText?.().then((txt) => {
          if (txt) _slPostInput([{ kind: "insertText", text: txt }]);
        }).catch(() => {});
        return;
      }
      e.preventDefault();
      if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
        _slPostInput([{ kind: "insertText", text: e.key }]);
      } else {
        const vk = e.keyCode || e.which || 0;
        const mods = _slMods(e);
        _slPostInput([
          { kind: "key", type: "rawKeyDown", key: e.key, code: e.code, windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk, modifiers: mods },
          { kind: "key", type: "keyUp", key: e.key, code: e.code, windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk, modifiers: mods },
        ]);
      }
    });
  }
  bindLiveCanvasEvents($("scLiveCanvas"));
  bindLiveCanvasEvents($("oqLiveCanvas"));

  const slIme = $("scLiveIme");
  if (slIme) {
    slIme.addEventListener("compositionstart", () => { slLive.composing = true; });
    slIme.addEventListener("compositionend", (e) => {
      slLive.composing = false;
      const txt = e.data || slIme.value;
      slIme.value = "";
      if (txt) _slPostInput([{ kind: "insertText", text: txt }]);
    });
  }

  /* ---------------- 窗口先行启动 / 私信箱直达 / 一键抓页建档 ---------------- */
  async function launchAndConnectStageWindow({ goInbox = false, overridePid = "" } = {}) {
    const pid = overridePid || activeStageProfileId();
    if (!pid) return toast("请先创建并选择一个社媒指纹窗口", true);
    salesState.stageProfileId = pid;
    const btn = $("scLiveLaunchBtn");
    if (btn) btn.disabled = true;
    try {
      if (goInbox) {
        const res = await api("/sales-ops/terminal/exec", {
          method: "POST",
          body: JSON.stringify({ command: "inbox", profile_id: pid, lead_id: salesState.activeLeadId || "" }),
        });
        toast(res.output || "已打开私信箱");
      } else if (salesState.activeLeadId && salesState.activeLead?.profile_id === pid) {
        const res = await api(`/sales-ops/leads/${salesState.activeLeadId}/open-chat`, { method: "POST", body: JSON.stringify({ profile_id: pid }) });
        toast(`已连接指纹窗口「${res.profile_name}」`);
      } else {
        const prof = findProfile(pid);
        if (!prof || prof.status !== "running") {
          await api(`/profiles/${encodeURIComponent(pid)}/launch`, { method: "POST", body: JSON.stringify({ background: true }) });
        }
        toast(`指纹窗口「${prof?.name || pid}」已就绪`);
      }
      if (typeof refresh === "function") await refresh({ silent: true });
      populateProfileSelects();
      renderChatList();
      if (salesState.termOpen) ensureTerminalWelcome();
      await _slConnect(pid, "chat");
    } catch (err) { toast(err.message, true); }
    finally { if (btn) btn.disabled = false; }
  }

  async function captureCurrentPageToLead() {
    const pid = activeStageProfileId();
    if (!pid) return toast("请先选择并启动一个社媒指纹窗口", true);
    const btn = $("scCapturePageBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/sales-ops/scan-window", {
        method: "POST",
        body: JSON.stringify({ profile_id: pid, auto_save: true }),
      });
      const lead = res.lead;
      if (res.duplicate && lead) {
        toast(`客户「${lead.name}」已在档案中，已为你定位并展开档案`);
      } else if (lead) {
        toast(`已从当前页建档「${lead.name}」（${lead.intent_tier} 级）并绑定本窗口`);
      }
      await loadSalesHub();
      if (lead?.id) await selectChatLead(lead.id, { openDrawer: true });
    } catch (err) { toast(err.message, true); }
    finally { if (btn) btn.disabled = false; }
  }

  $("scStageProfileSelect")?.addEventListener("change", (e) => {
    salesState.stageProfileId = e.target.value || "";
    if (salesState.termOpen) ensureTerminalWelcome();
    renderChatList();
    syncChatLiveView();
  });
  $("scClearLeadBtn")?.addEventListener("click", () => renderActiveChat(null, { openDrawer: false }));
  $("scCapturePageBtn")?.addEventListener("click", captureCurrentPageToLead);
  $("scLiveLaunchBtn")?.addEventListener("click", () => launchAndConnectStageWindow({ goInbox: false }));
  $("scLiveOverlayStartBtn")?.addEventListener("click", () => launchAndConnectStageWindow({ goInbox: false }));
  $("scLiveInboxBtn")?.addEventListener("click", () => launchAndConnectStageWindow({ goInbox: true }));
  $("scLiveOverlayInboxBtn")?.addEventListener("click", () => launchAndConnectStageWindow({ goInbox: true }));
  $("scLiveGoTermBtn")?.addEventListener("click", () => {
    salesState.termOpen = true;
    salesState.termExpanded = false;
    syncTerminalLayout();
  });
  $("scToggleTermBtn")?.addEventListener("click", () => {
    salesState.termOpen = !salesState.termOpen;
    if (!salesState.termOpen) salesState.termExpanded = false;
    syncTerminalLayout();
  });
  $("scTermExpandBtn")?.addEventListener("click", () => {
    salesState.termExpanded = !salesState.termExpanded;
    syncTerminalLayout();
  });
  $("scTermCloseBtn")?.addEventListener("click", () => {
    salesState.termOpen = false;
    salesState.termExpanded = false;
    syncTerminalLayout();
  });
  $("scToggleDrawerBtn")?.addEventListener("click", () => {
    if (!salesState.activeLead) return;
    salesState.drawerOpen = !salesState.drawerOpen;
    syncDrawerLayout();
  });
  $("scCloseDrawerBtn")?.addEventListener("click", () => {
    salesState.drawerOpen = false;
    syncDrawerLayout();
  });
  $("scDrawerTabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-drawer-tab]");
    if (btn) switchDrawerTab(btn.dataset.drawerTab);
  });

  $("scLiveBackBtn")?.addEventListener("click", () => _slControl("back"));
  $("scLiveFwdBtn")?.addEventListener("click", () => _slControl("forward"));
  $("scLiveReloadBtn")?.addEventListener("click", () => _slControl("reload"));
  $("scLiveUrlInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      const u = ($("scLiveUrlInput").value || "").trim();
      if (u) _slControl("navigate", { url: u });
    }
  });
  $("scLiveTabsBar")?.addEventListener("click", (e) => {
    const tabBtn = e.target.closest("[data-sl-tab]");
    if (tabBtn) { _slControl("switch_tab", { target_id: tabBtn.dataset.slTab }); return; }
    if (e.target.closest("[data-sl-newtab]")) _slControl("new_tab", { url: "https://www.google.com" });
  });
  $("scOpenWindowBtn")?.addEventListener("click", async () => {
    const pid = activeStageProfileId();
    if (!pid) return toast("请先选择一个指纹窗口", true);
    try {
      const res = await api("/sales-ops/terminal/exec", {
        method: "POST",
        body: JSON.stringify({ command: "focus", profile_id: pid }),
      });
      toast(res.output || "已置顶外部指纹窗口");
    } catch (err) { toast(err.message, true); }
  });

  /* ==================== 主导航、筛选、AI 话术与档案保存 ==================== */
  $("salesMainTabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-sales-tab]");
    if (btn) switchMainTab(btn.dataset.salesTab);
  });
  $("outreachGoRadarBtn")?.addEventListener("click", () => switchMainTab("radar"));
  $("outreachGoStageBtn")?.addEventListener("click", () => switchMainTab("chat"));
  $("salesRefreshBtn")?.addEventListener("click", loadSalesHub);

  // Close <details id="salesIoMenu"> cleanly when clicking outside
  document.addEventListener("click", (e) => {
    const menu = $("salesIoMenu");
    if (menu && menu.open && !menu.contains(e.target)) menu.open = false;
  });

  $("salesRhythmPills")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-rhythm]");
    if (!btn) return;
    salesState.rhythm = btn.dataset.rhythm || "";
    $("salesRhythmPills").querySelectorAll("[data-rhythm]").forEach((b) => b.classList.toggle("active", b === btn));
    loadSalesHub();
  });
  $("salesSearchInput")?.addEventListener("input", () => {
    clearTimeout(salesState.searchTimer);
    salesState.searchTimer = setTimeout(loadSalesHub, 180);
  });
  $("salesChannelFilter")?.addEventListener("change", loadSalesHub);
  $("salesProfileFilter")?.addEventListener("change", loadSalesHub);
  $("salesChatList")?.addEventListener("click", (e) => {
    const leadBtn = e.target.closest("[data-chat-select]");
    if (leadBtn) { selectChatLead(leadBtn.dataset.chatSelect, { openDrawer: true }); return; }
    const winBtn = e.target.closest("[data-quick-win]");
    if (winBtn) { launchAndConnectStageWindow({ overridePid: winBtn.dataset.quickWin, goInbox: false }); return; }
    if (e.target.closest("[data-empty-go-radar]")) switchMainTab("radar");
  });

  $("scBannerActionBtn")?.addEventListener("click", () => {
    if (!salesState.activeLeadId) return;
    const sc = $("scBannerActionBtn").dataset.bannerScenario || "followup_warmup";
    $("scAiScenario").value = sc;
    requestAiThreeOptions(salesState.activeLeadId, sc, $("scAiLang").value, "scAiOptionsBox", "scComposer", "scAiProviderHint");
  });
  $("scGenOptionsBtn")?.addEventListener("click", () => {
    if (!salesState.activeLeadId) return toast("请先选中一位客户或点右上角「抓取当前页建档」", true);
    requestAiThreeOptions(salesState.activeLeadId, $("scAiScenario").value, $("scAiLang").value, "scAiOptionsBox", "scComposer", "scAiProviderHint");
  });
  $("scTranslateBtn")?.addEventListener("click", async () => {
    const txt = ($("scComposer")?.value || "").trim();
    if (!txt) return toast("请先输入要翻译的内容", true);
    try {
      const res = await api("/sales-ops/translate", {
        method: "POST",
        body: JSON.stringify({ text: txt, target_language: $("scAiLang").value }),
      });
      $("scComposer").value = res.translated || txt;
      $("scAiProviderHint").textContent = res.used_llm ? `已翻译 · ${res.provider}` : res.provider;
      if (!res.used_llm) toast(res.provider, true);
    } catch (err) { toast(err.message, true); }
  });
  $("scInsertLiveBtn")?.addEventListener("click", async () => {
    const txt = ($("scComposer")?.value || "").trim();
    if (!txt) return toast("请先起草或点选一条 AI 话术", true);
    if (slLive.slot === "chat" && slLive.ws && slLive.ws.readyState === WebSocket.OPEN) {
      _slPostInput([{ kind: "insertText", text: txt }]);
      $("scLiveCanvas")?.focus({ preventScroll: true });
      toast("已直接键入到上方实时窗口当前焦点（请核对后按回车发送）");
      return;
    }
    if (!salesState.activeLeadId) return toast("请先启动上方实时窗口并点选聊天输入框", true);
    try {
      const res = await api(`/sales-ops/leads/${salesState.activeLeadId}/fill-reply`, {
        method: "POST",
        body: JSON.stringify({ text: txt }),
      });
      toast(res.hint || "已填入绑定窗口聊天框（未自动发送）");
    } catch (err) { toast(err.message, true); }
  });
  $("scCopyBtn")?.addEventListener("click", async () => {
    const txt = ($("scComposer")?.value || "").trim();
    if (!txt) return toast("输入框为空", true);
    try { await navigator.clipboard.writeText(txt); toast("已复制"); } catch (_) { toast("复制失败", true); }
  });
  $("scLogSentQuickBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return toast("请先选中或建档一位客户", true);
    const txt = ($("scComposer")?.value || "").trim();
    if (!txt) return toast("请先输入要记入档案的话术", true);
    try {
      const updated = await api(`/sales-ops/leads/${salesState.activeLeadId}/activities`, {
        method: "POST",
        body: JSON.stringify({ kind: "dm", direction: "outbound", content: txt }),
      });
      $("scComposer").value = "";
      renderActiveChat(updated, { preserveAiOptions: true, preserveRecordInputs: true });
      toast("已记入客户跟进档案，48h 未回将自动提醒");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  // 终端输入
  $("scTermRunBtn")?.addEventListener("click", () => {
    const inp = $("scTermInput");
    const cmd = (inp?.value || "").trim();
    if (!cmd) return;
    inp.value = "";
    runTerminalCommand(cmd);
  });
  $("scTermInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      const cmd = ($("scTermInput").value || "").trim();
      if (!cmd) return;
      $("scTermInput").value = "";
      runTerminalCommand(cmd);
    } else if (e.key === "ArrowUp") {
      if (salesState.termHistory.length) {
        e.preventDefault();
        salesState.termHistIdx = Math.min(salesState.termHistory.length - 1, salesState.termHistIdx + 1);
        $("scTermInput").value = salesState.termHistory[salesState.termHistIdx];
      }
    } else if (e.key === "ArrowDown") {
      if (salesState.termHistIdx > 0) {
        e.preventDefault();
        salesState.termHistIdx -= 1;
        $("scTermInput").value = salesState.termHistory[salesState.termHistIdx];
      } else {
        salesState.termHistIdx = -1;
        $("scTermInput").value = "";
      }
    }
  });
  $("scTermClearBtn")?.addEventListener("click", () => {
    if ($("scTermLog")) $("scTermLog").replaceChildren();
  });

  // 抽屉内状态/评级/绑窗变更即时自动保存（不再需要点两个不同的保存按钮）
  async function autoSaveDrawerMeta() {
    if (!salesState.activeLeadId) return;
    try {
      const updated = await api(`/sales-ops/leads/${salesState.activeLeadId}`, {
        method: "PATCH",
        body: JSON.stringify({
          stage: $("scStageSelect").value,
          profile_id: $("scBindProfileSelect").value,
          intent_tier: $("scTierSelect").value,
        }),
      });
      renderActiveChat(updated, { preserveAiOptions: true, preserveRecordInputs: true });
      toast("客户状态已同步保存");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  }
  $("scStageSelect")?.addEventListener("change", autoSaveDrawerMeta);
  $("scTierSelect")?.addEventListener("change", autoSaveDrawerMeta);
  $("scBindProfileSelect")?.addEventListener("change", autoSaveDrawerMeta);

  // 编辑资料统一保存
  $("scRecSaveProfileBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return;
    try {
      const updated = await api(`/sales-ops/leads/${salesState.activeLeadId}`, {
        method: "PATCH",
        body: JSON.stringify({
          name: $("recName").value.trim(),
          company: $("recCompany").value.trim(),
          role_title: $("recRole").value.trim(),
          email: $("recEmail").value.trim(),
          whatsapp: $("recWhatsapp").value.trim(),
          estimated_value: Number($("recEstValue").value || 0),
          conversation_url: $("recConvUrl").value.trim(),
          profile_url: $("recConvUrl").value.trim(),
          followers_count: Number($("recFollowers").value || 0),
          notes: $("recNotes").value.trim(),
        }),
      });
      renderActiveChat(updated, { preserveAiOptions: true });
      toast("客户完整档案已保存");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  async function submitRecordLog() {
    if (!salesState.activeLeadId) return;
    const content = ($("recLogInput")?.value || "").trim();
    if (!content) return toast("请输入要记录的跟进内容", true);
    try {
      const updated = await api(`/sales-ops/leads/${salesState.activeLeadId}/activities`, {
        method: "POST",
        body: JSON.stringify({ kind: $("recLogKind").value, direction: $("recLogDir").value, content }),
      });
      $("recLogInput").value = "";
      renderActiveChat(updated, { preserveAiOptions: true, preserveRecordInputs: true });
      toast("已写入客户跟进记录");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  }
  $("recLogAddBtn")?.addEventListener("click", submitRecordLog);
  $("recLogInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      submitRecordLog();
    }
  });
  $("scSyncWindowBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return;
    const btn = $("scSyncWindowBtn");
    btn.disabled = true;
    try {
      const res = await api(`/sales-ops/leads/${salesState.activeLeadId}/sync-messages`, { method: "POST", body: JSON.stringify({}) });
      toast(res.hint || "已抓取窗口摘要");
      if (res.lead) renderActiveChat(res.lead, { preserveAiOptions: true, preserveRecordInputs: true });
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
    finally { btn.disabled = false; }
  });
  $("scDeleteLeadBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return;
    const ok = await askConfirm({
      title: "删除客户档案",
      text: `确定删除「${salesState.activeLead?.name || ""}」及其跟进记录吗？`,
      okText: "删除",
      danger: true,
    });
    if (!ok) return;
    try {
      await api(`/sales-ops/leads/${salesState.activeLeadId}`, { method: "DELETE" });
      salesState.activeLeadId = "";
      salesState.drawerOpen = false;
      toast("已删除");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  // 委托点击（终端快捷命令 / AI 3 版选项 / 找客雷达预设与操作）
  $("page-sales-hub")?.addEventListener("click", (e) => {
    const termBtn = e.target.closest("[data-term-cmd]");
    if (termBtn) { runTerminalCommand(termBtn.dataset.termCmd); return; }

    const optBtn = e.target.closest("[data-pick-opt-box]");
    if (optBtn) {
      const boxId = optBtn.dataset.pickOptBox;
      const idx = Number(optBtn.dataset.pickOptIdx);
      const list = boxId === "oqOptionChips" ? salesState.outreachOptions : salesState.aiOptions;
      const chosen = list[idx];
      if (chosen) {
        const target = boxId === "oqOptionChips" ? $("oqMessageBox") : $("scComposer");
        if (target) { target.value = chosen.text; target.focus(); }
      }
      return;
    }

    const presetBtn = e.target.closest("[data-radar-preset]");
    if (presetBtn) {
      const p = salesState.radarPresets.find((x) => x.id === presetBtn.dataset.radarPreset);
      if (p) {
        setRadarMode(p.mode || "keyword_comments");
        $("radarChannel").value = p.channel || "linkedin";
        autoSelectRadarProfileForChannel(p.channel || "linkedin");
        if ($("radarKeywords")) $("radarKeywords").value = p.keywords || "";
        if ($("radarRole")) $("radarRole").value = p.role || "";
        if ($("radarIndustry")) $("radarIndustry").value = p.industry || "";
        if ($("radarTargetUrl")) $("radarTargetUrl").value = "";
        toast(`已填入打法：${p.label}`);
      }
      return;
    }

    const accBtn = e.target.closest("[data-radar-accept]");
    if (accBtn) {
      const cid = accBtn.dataset.radarAccept;
      const goMode = accBtn.dataset.radarModeGo;
      accBtn.disabled = true;
      api(`/sales-ops/radar/candidates/${cid}/accept`, {
        method: "POST",
        body: JSON.stringify({ profile_id: $("radarProfileSelect")?.value || "", stage: "to_contact" }),
      }).then((lead) => {
        toast(`已将「${lead.name}」加入${goMode === "chat" ? "实战工作台" : "AI 破冰队列"}`);
        loadSalesHub().then(() => {
          if (goMode === "chat") {
            switchMainTab("chat");
            selectChatLead(lead.id, { openDrawer: true });
          } else {
            switchMainTab("outreach");
          }
        });
      }).catch((err) => { accBtn.disabled = false; toast(err.message, true); });
      return;
    }

    const skipBtn = e.target.closest("[data-radar-skip]");
    if (skipBtn) {
      const cid = skipBtn.dataset.radarSkip;
      api(`/sales-ops/radar/candidates/${cid}/skip`, { method: "POST", body: JSON.stringify({}) })
        .then(() => {
          salesState.radarCandidates = salesState.radarCandidates.filter((x) => x.id !== cid);
          renderHeaderBadges();
          renderRadarPane();
        })
        .catch((err) => toast(err.message, true));
    }
  });

  // Tab 2 雷达操作
  $("radarChannel")?.addEventListener("change", (e) => autoSelectRadarProfileForChannel(e.target.value));
  $("radarModeSeg")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-radar-mode]");
    if (btn) setRadarMode(btn.dataset.radarMode);
  });
  $("radarRunBtn")?.addEventListener("click", async () => {
    const pid = $("radarProfileSelect")?.value || "";
    if (!pid) return toast("请先选择一个社媒指纹窗口", true);
    const btn = $("radarRunBtn");
    btn.disabled = true;
    try {
      const res = await api("/sales-ops/radar/run", {
        method: "POST",
        body: JSON.stringify({
          profile_id: pid,
          channel: $("radarChannel").value,
          mode: salesState.radarMode,
          keywords: ($("radarKeywords")?.value || "").trim(),
          role: ($("radarRole")?.value || "").trim(),
          industry: ($("radarIndustry")?.value || "").trim(),
          target_url: ($("radarTargetUrl")?.value || "").trim(),
          scan_current_page: Boolean($("radarCurrentPageOnly")?.checked),
          min_followers: Number($("radarMinFollowers")?.value || 0),
          only_high_value: Boolean($("radarOnlyHighValue")?.checked),
        }),
      });
      salesState.radarCandidates = res.candidates || [];
      renderHeaderBadges();
      renderRadarPane();
      toast(`雷达扫描完成：发现 ${res.found} 位候选，新增 ${res.saved} 位待审核`);
    } catch (err) { toast(err.message, true); }
    finally { btn.disabled = false; }
  });
  $("radarAcceptBatchBtn")?.addEventListener("click", async () => {
    try {
      const res = await api("/sales-ops/radar/candidates/accept-batch", {
        method: "POST",
        body: JSON.stringify({ tiers: ["S", "A"], profile_id: $("radarProfileSelect")?.value || "" }),
      });
      toast(`已批量加入 ${res.accepted} 位 S/A 级客户到破冰队列${res.skipped_conflict ? `（跳过撞号 ${res.skipped_conflict} 位）` : ""}`);
      await loadSalesHub();
      if (res.accepted > 0) switchMainTab("outreach");
    } catch (err) { toast(err.message, true); }
  });

  // Tab 3 破冰队列 + 内嵌实时窗口控制
  async function loadOutreachLeadIntoLiveWindow() {
    const cur = getOutreachList()[salesState.outreachIndex];
    if (!cur) return;
    const pid = $("oqProfileSelect")?.value || cur.profile_id || "";
    if (!pid) return toast("请先在左侧选择发送破冰的指纹窗口", true);
    const btn = $("oqStep1OpenBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await api(`/sales-ops/leads/${cur.id}/open-chat`, {
        method: "POST",
        body: JSON.stringify({ profile_id: pid }),
      });
      toast(`已加载到右侧实时窗口「${res.profile_name}」`);
      if (typeof refresh === "function") await refresh({ silent: true });
      await _slConnect(res.profile_id || pid, "outreach");
    } catch (err) { toast(err.message, true); }
    finally { if (btn) btn.disabled = false; }
  }

  $("oqPrevBtn")?.addEventListener("click", () => { salesState.outreachIndex -= 1; renderOutreachQueue(); });
  $("oqNextBtn")?.addEventListener("click", () => { salesState.outreachIndex += 1; renderOutreachQueue(); });
  $("oqProfileSelect")?.addEventListener("change", () => {
    const cur = getOutreachList()[salesState.outreachIndex];
    if (cur) syncOutreachLiveView(cur);
  });
  $("oqRegenBtn")?.addEventListener("click", () => {
    const cur = getOutreachList()[salesState.outreachIndex];
    if (!cur) return;
    $("oqMessageBox").value = "";
    requestAiThreeOptions(cur.id, "icebreaker", $("oqLangSelect").value, "oqOptionChips", "oqMessageBox", "");
  });
  $("oqStep1OpenBtn")?.addEventListener("click", loadOutreachLeadIntoLiveWindow);
  $("oqOverlayStartBtn")?.addEventListener("click", loadOutreachLeadIntoLiveWindow);
  $("oqLiveReloadBtn")?.addEventListener("click", () => _slControl("reload"));
  $("oqLiveUrlInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      const u = ($("oqLiveUrlInput").value || "").trim();
      if (u) _slControl("navigate", { url: u });
    }
  });
  $("oqOpenExternalBtn")?.addEventListener("click", async () => {
    const cur = getOutreachList()[salesState.outreachIndex];
    const pid = $("oqProfileSelect")?.value || cur?.profile_id || "";
    if (!pid) return toast("请先选择指纹窗口", true);
    try {
      const res = await api("/sales-ops/terminal/exec", { method: "POST", body: JSON.stringify({ command: "focus", profile_id: pid }) });
      toast(res.output || "已置顶外部指纹窗口");
    } catch (err) { toast(err.message, true); }
  });
  $("oqStep2FillBtn")?.addEventListener("click", async () => {
    const cur = getOutreachList()[salesState.outreachIndex];
    if (!cur) return;
    const msg = ($("oqMessageBox")?.value || "").trim();
    if (!msg) return toast("请先生成或填写破冰私信", true);
    if (slLive.slot === "outreach" && slLive.ws && slLive.ws.readyState === WebSocket.OPEN) {
      _slPostInput([{ kind: "insertText", text: msg }]);
      $("oqLiveCanvas")?.focus({ preventScroll: true });
      toast("已键入右侧实时窗口当前焦点（核对后在右侧按回车发出）");
      return;
    }
    try {
      const res = await api(`/sales-ops/leads/${cur.id}/fill-reply`, {
        method: "POST",
        body: JSON.stringify({ text: msg, profile_id: $("oqProfileSelect").value || cur.profile_id }),
      });
      toast(res.hint || "已填入原窗输入框（请人工审核发送）");
    } catch (err) { toast(err.message, true); }
  });
  $("oqStep3DoneBtn")?.addEventListener("click", async () => {
    const cur = getOutreachList()[salesState.outreachIndex];
    if (!cur) return;
    const msg = ($("oqMessageBox")?.value || "").trim();
    if (!msg) return toast("请先生成或填写破冰私信", true);
    try {
      await api(`/sales-ops/leads/${cur.id}/complete-icebreak`, {
        method: "POST",
        body: JSON.stringify({ message: msg, profile_id: $("oqProfileSelect").value || cur.profile_id, fill_window: false }),
      });
      toast(`已标记「${cur.name}」完成破冰，48h 未回将自动提醒`);
      $("oqMessageBox").dataset.leadId = "";
      $("oqMessageBox").value = "";
      await loadSalesHub();
      renderOutreachQueue();
    } catch (err) { toast(err.message, true); }
  });

  // 弹窗与导入导出（点击菜单项自动收起下拉）
  function closeIoMenu() {
    if ($("salesIoMenu")) $("salesIoMenu").open = false;
  }
  function openCreateModal() {
    populateProfileSelects();
    $("salesCreateForm")?.reset();
    if ($("slProfileBind") && salesState.stageProfileId) $("slProfileBind").value = salesState.stageProfileId;
    if ($("salesSmartConflictWarn")) { $("salesSmartConflictWarn").hidden = true; $("salesSmartConflictWarn").textContent = ""; }
    openModal("salesCreateMask", $("salesSmartText"));
  }
  $("salesNewLeadBtn")?.addEventListener("click", openCreateModal);
  $("salesSmartParseBtn")?.addEventListener("click", async () => {
    const text = ($("salesSmartText")?.value || "").trim();
    if (!text) return toast("请先粘贴客户主页简介或询盘内容", true);
    try {
      const d = await api("/sales-ops/parse-text", { method: "POST", body: JSON.stringify({ text }) });
      if (d.name) $("slName").value = d.name;
      if (d.company) $("slCompany").value = d.company;
      if (d.role_title) $("slRole").value = d.role_title;
      if (d.channel) $("slChannel").value = d.channel;
      if (d.email) $("slEmail").value = d.email;
      if (d.conversation_url || d.profile_url) $("slConvUrl").value = d.conversation_url || d.profile_url;
      if (d.intent_tier) $("slTier").value = d.intent_tier;
      if (d.estimated_value) $("slEstValue").value = String(d.estimated_value);
      if (d.last_message_snippet) $("slSnippet").value = d.last_message_snippet;
      const warn = $("salesSmartConflictWarn");
      if (d.conflicts?.length && warn) {
        warn.hidden = false;
        warn.textContent = `防撞号预警：该客户已存在于线索池（${d.conflicts.map((c) => `${c.name} / ${c.profile_name || "未绑窗"}`).join("；")}）`;
      } else if (warn) warn.hidden = true;
      toast(`已自动识别并评为 ${d.intent_tier} 级`);
    } catch (err) { toast(err.message, true); }
  });
  $("salesCreateForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const lead = await api("/sales-ops/leads", {
        method: "POST",
        body: JSON.stringify({
          name: $("slName").value.trim(),
          channel: $("slChannel").value,
          company: $("slCompany").value.trim(),
          role_title: $("slRole").value.trim(),
          email: $("slEmail").value.trim(),
          profile_id: $("slProfileBind").value,
          intent_tier: $("slTier").value,
          stage: "to_contact",
          estimated_value: Number($("slEstValue").value || 0),
          conversation_url: $("slConvUrl").value.trim(),
          profile_url: $("slConvUrl").value.trim(),
          last_message_snippet: $("slSnippet").value.trim(),
        }),
      });
      closeModal("salesCreateMask");
      toast(`已将「${lead.name}」加入破冰队列`);
      await loadSalesHub();
      await selectChatLead(lead.id, { openDrawer: true });
    } catch (err) { toast(err.message, true); }
  });
  $("salesImportScraperBtn")?.addEventListener("click", () => {
    closeIoMenu();
    populateProfileSelects();
    const sel = $("salesScraperJobSelect");
    if (sel) {
      const jobs = salesState.scraperJobs || [];
      sel.innerHTML = jobs.length
        ? jobs.map((j) => `<option value="${esc(j.id)}">${esc(j.name)}（${j.record_count} 条记录）</option>`).join("")
        : `<option value="">暂无已执行的数据采集任务</option>`;
    }
    openModal("salesScraperMask");
  });
  $("salesScraperConfirmBtn")?.addEventListener("click", async () => {
    const jobId = $("salesScraperJobSelect")?.value || "";
    if (!jobId) return toast("请选择采集任务", true);
    try {
      const res = await api("/sales-ops/import-scraper", {
        method: "POST",
        body: JSON.stringify({
          job_id: jobId,
          profile_id: $("salesScraperProfileSelect").value,
          min_followers: Number($("salesScraperMinFollowers").value || 0),
          default_tier: $("salesScraperDefaultTier").value,
          only_with_contact: Boolean($("salesScraperOnlyContact").checked),
        }),
      });
      closeModal("salesScraperMask");
      toast(`已导入 ${res.created} 位高净值客户（跳过重复 ${res.skipped_duplicate} 条）`);
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });
  $("salesExportCsvBtn")?.addEventListener("click", async () => {
    closeIoMenu();
    try {
      const res = await fetch("/api/v1/sales-ops/export-csv", { headers: { Authorization: "Bearer " + TOKEN } });
      if (!res.ok) throw new Error(`导出失败 (${res.status})`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `moltskin-sales-leads-${new Date().toISOString().slice(0, 10)}.csv`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      toast("已导出 CSV");
    } catch (err) { toast(err.message, true); }
  });
  $("salesImportCsvBtn")?.addEventListener("click", () => {
    closeIoMenu();
    const inp = $("salesCsvFileInput");
    if (inp) { inp.value = ""; inp.click(); }
  });
  $("salesCsvFileInput")?.addEventListener("change", async (e) => {
    const file = e.target?.files?.[0];
    if (!file) return;
    const fd = new FormData();
    fd.append("file", file);
    try {
      const resp = await fetch("/api/v1/sales-ops/import-csv", {
        method: "POST",
        headers: { Authorization: "Bearer " + TOKEN },
        body: fd,
      });
      let body = null;
      try { body = await resp.json(); } catch (_) {}
      if (!resp.ok || (body && body.error)) throw new Error(body?.error?.message || `导入失败 (${resp.status})`);
      const res = body?.data || {};
      toast(`已导入 ${res.created || 0} 条线索（跳过重复 ${res.skipped_duplicate || 0} 条）`);
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });
})();
