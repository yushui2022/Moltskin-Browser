/* ============================================================================
 * 销售与询盘工作台：真实内嵌指纹窗口 · 窗口命令行终端 · 客户档案记录 · 找客雷达 · AI破冰队列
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

  let salesState = {
    tab: "chat",          // "chat" | "radar" | "outreach"
    stageMode: "live",    // "live" | "terminal" | "record"
    rhythm: "",           // "" | "needs_reply" | "followup_48h" | "pending_icebreak"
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

  /* ---------------- 真实内嵌指纹窗口 WebSocket 引擎 ---------------- */
  const slLive = {
    profileId: "",
    ws: null,
    decoding: false,
    latestBuf: null,
    deviceWidth: 1280,
    deviceHeight: 800,
    composing: false,
    reconnectTimer: null,
    pendingMove: null,
    moveRaf: 0,
    wheelAcc: null,
    wheelRaf: 0,
  };
  const _slTextDecoder = new TextDecoder("utf-8");

  function _slSetStatus(text, ok = false) {
    const pill = $("scLiveStatusPill");
    if (!pill) return;
    pill.textContent = text;
    if (ok) {
      pill.setAttribute("style", "margin:0;font-size:10.5px;flex-shrink:0;background:#dcfce7;color:#166534;border-color:#86efac");
    } else {
      pill.setAttribute("style", "margin:0;font-size:10.5px;flex-shrink:0");
    }
  }

  function _slTeardown() {
    if (slLive.reconnectTimer) { clearTimeout(slLive.reconnectTimer); slLive.reconnectTimer = null; }
    if (slLive.moveRaf) { cancelAnimationFrame(slLive.moveRaf); slLive.moveRaf = 0; }
    if (slLive.wheelRaf) { cancelAnimationFrame(slLive.wheelRaf); slLive.wheelRaf = 0; }
    slLive.pendingMove = null;
    slLive.wheelAcc = null;
    if (slLive.ws) {
      const old = slLive.ws;
      slLive.ws = null;
      old.onopen = old.onmessage = old.onerror = old.onclose = null;
      try { old.close(); } catch (_) {}
    }
    slLive.profileId = "";
  }

  function _slCoords(ev) {
    const canvas = $("scLiveCanvas");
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
    const pid = slLive.profileId || salesState.activeLead?.profile_id || "";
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
    if (meta.viewport?.width && meta.viewport?.height) {
      slLive.deviceWidth = meta.viewport.width;
      slLive.deviceHeight = meta.viewport.height;
    }
    const urlInp = $("scLiveUrlInput");
    if (meta.url && urlInp && document.activeElement !== urlInp) {
      urlInp.value = String(meta.url).startsWith("about:") ? "" : meta.url;
    }
    const bar = $("scLiveTabsBar");
    if (bar && Array.isArray(meta.tabs) && meta.tabs.length) {
      bar.hidden = false;
      const sig = meta.tabs.map((t) => `${t.target_id}:${t.active ? 1 : 0}:${t.title || t.url || ""}`).join("|");
      if (bar.dataset.sig !== sig) {
        bar.dataset.sig = sig;
        bar.innerHTML = meta.tabs.map((t) => {
          const lbl = String(t.title || t.url || "新标签页").slice(0, 22);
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
    const canvas = $("scLiveCanvas");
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
        if (header.url && $("scLiveUrlInput") && document.activeElement !== $("scLiveUrlInput")) {
          $("scLiveUrlInput").value = String(header.url).startsWith("about:") ? "" : header.url;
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
        if ($("scLiveOverlay")) $("scLiveOverlay").hidden = true;
        _slSetStatus("实时操控中", true);
      }
    } catch (_) {
    } finally {
      slLive.decoding = false;
      if (slLive.latestBuf) _slPumpFrames();
    }
  }

  async function _slConnect(profileId) {
    if (!profileId) return;
    if (slLive.profileId === profileId && slLive.ws && slLive.ws.readyState === WebSocket.OPEN) return;
    _slTeardown();
    slLive.profileId = profileId;
    _slSetStatus("连接投屏中…", false);
    try {
      const stageEl = $("scLiveStage");
      const sw = Math.max(640, Math.round(stageEl?.clientWidth || 960));
      const sh = Math.max(420, Math.round(stageEl?.clientHeight || 600));
      const sess = await api(`/profiles/${encodeURIComponent(profileId)}/live/session`, {
        method: "POST",
        body: JSON.stringify({ width: sw, height: sh }),
      });
      if (slLive.profileId !== profileId || salesState.tab !== "chat" || salesState.stageMode !== "live") return;
      _slApplyMeta(sess);
      const ws = new WebSocket(sess.ws_url);
      ws.binaryType = "arraybuffer";
      slLive.ws = ws;
      ws.onopen = () => _slSetStatus("实时操控中", true);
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
        _slSetStatus("已断开", false);
      };
    } catch (_) {
      _slSetStatus("窗口未启动", false);
      if ($("scLiveOverlay")) $("scLiveOverlay").hidden = false;
    }
  }

  function syncEmbeddedLiveView(lead) {
    const ov = $("scLiveOverlay");
    const ovTitle = $("scLiveOverlayTitle");
    const ovSub = $("scLiveOverlaySub");
    const tabsBar = $("scLiveTabsBar");
    if (!lead || salesState.tab !== "chat" || salesState.stageMode !== "live" || state.page !== "sales-hub") {
      _slTeardown();
      return;
    }
    const pid = lead.profile_id || "";
    const prof = (state.profiles || []).find((x) => x.id === pid);
    const isRunning = (prof?.status || lead.profile_status) === "running";
    if (!pid) {
      _slTeardown();
      if (tabsBar) tabsBar.hidden = true;
      if (ov) ov.hidden = false;
      if (ovTitle) ovTitle.textContent = "该客户尚未绑定社媒指纹窗口";
      if (ovSub) ovSub.textContent = "在右侧「绑定防封指纹窗口」选好对应社媒账号窗口并保存，即可直接在这里操作真实浏览器。";
      _slSetStatus("未绑窗", false);
      return;
    }
    if (!isRunning) {
      _slTeardown();
      if (tabsBar) tabsBar.hidden = true;
      if (ov) ov.hidden = false;
      if (ovTitle) ovTitle.textContent = `窗口「${lead.profile_name || pid}」当前未启动`;
      if (ovSub) ovSub.textContent = `点击下方按钮将启动该独立指纹浏览器并直达 ${lead.conversation_url || lead.profile_url || (CHANNEL_LABELS[lead.channel] || "社媒会话页")}，画面会实时投屏在此处直接交互。`;
      _slSetStatus("未启动", false);
      return;
    }
    _slConnect(pid);
  }

  /* ---------------- 通用格式化 ---------------- */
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
    } catch (_) {
      return "";
    }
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
    const ordered = (state.profiles || []).toSorted((a, b) => profileSeq(a.id) - profileSeq(b.id));
    const match = ordered.find((p) => {
      const plat = String(p.social_platform || "").toLowerCase();
      const name = String(p.name || "").toLowerCase();
      return plat === ch || keywords.some((k) => k && name.includes(k));
    });
    if (match && Array.from(sel.options).some((o) => o.value === match.id)) sel.value = match.id;
  }

  function populateProfileSelects() {
    const ordered = (state.profiles || []).toSorted((a, b) => profileSeq(a.id) - profileSeq(b.id));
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
      if (prev && Array.from(el.options).some((o) => o.value === prev)) el.value = prev;
      else if (id === "radarProfileSelect") autoSelectRadarProfileForChannel($("radarChannel")?.value || "linkedin");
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
    if (!isChat) _slTeardown();
    if (isRadar) renderRadarPane();
    else if (isOutreach) renderOutreachQueue();
    else {
      renderChatList();
      if (salesState.activeLead) syncEmbeddedLiveView(salesState.activeLead);
    }
  }

  function switchStageMode(mode) {
    salesState.stageMode = mode;
    if ($("scModeLive")) $("scModeLive").hidden = mode !== "live";
    if ($("scModeTerminal")) $("scModeTerminal").hidden = mode !== "terminal";
    if ($("scModeRecord")) $("scModeRecord").hidden = mode !== "record";
    $("scStageModeTabs")?.querySelectorAll("[data-stage-mode]").forEach((b) => {
      b.classList.toggle("active", b.dataset.stageMode === mode);
    });
    if (mode === "live") {
      syncEmbeddedLiveView(salesState.activeLead);
    } else {
      _slTeardown();
      if (mode === "terminal") {
        ensureTerminalWelcome();
        setTimeout(() => $("scTermInput")?.focus(), 40);
      }
    }
  }

  /* ==================== TAB 1：客户工作台 ==================== */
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
      box.innerHTML = `<div class="muted" style="padding:28px 14px;text-align:center;font-size:12px;line-height:1.6">当前筛选下暂无客户<br>去「社媒找客雷达」挖一波高净值客户吧</div>`;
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
      listBox.innerHTML = `<div class="muted" style="font-size:12px;padding:12px;border:1px dashed var(--border);border-radius:8px;text-align:center">暂无跟进记录，可在上方写入本次沟通要点或从实时窗口抓摘要。</div>`;
      return;
    }
    listBox.innerHTML = acts.map((a) => {
      const dirLbl = a.direction === "inbound" ? "客户反馈" : a.direction === "outbound" ? "我方跟进" : "系统事件";
      const kLbl = KIND_LABELS[a.kind] || a.kind;
      const badgeStyle = a.direction === "inbound"
        ? "background:#fef2f2;color:#b91c1c;border-color:#fca5a5"
        : a.direction === "outbound"
          ? "background:#eff6ff;color:#1d4ed8;border-color:#bfdbfe"
          : "";
      return `
        <div style="padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--panel-2);font-size:12px">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:4px">
            <div style="display:flex;align-items:center;gap:5px">
              <span class="tag" style="margin:0;font-size:10px;${badgeStyle}">${esc(dirLbl)}</span>
              <span class="muted" style="font-size:11px">${esc(kLbl)}${a.profile_name ? ` · ${esc(a.profile_name)}` : ""}</span>
            </div>
            <span class="mono muted" style="font-size:10.5px">${esc(fmtShortTime(a.created_at))}</span>
          </div>
          <div style="color:var(--text);white-space:pre-wrap;line-height:1.5">${esc(a.content)}</div>
        </div>
      `;
    }).join("");
  }

  function appendTermLine(text, color = "#e2e8f0") {
    const log = $("scTermLog");
    if (!log) return;
    const div = document.createElement("div");
    div.style.color = color;
    div.style.marginBottom = "6px";
    div.textContent = text;
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
  }

  function ensureTerminalWelcome() {
    const log = $("scTermLog");
    const lead = salesState.activeLead;
    if (!log) return;
    const tag = lead ? `${lead.id}:${lead.profile_id}` : "";
    if ($("scTermPrompt")) {
      $("scTermPrompt").textContent = lead?.profile_id
        ? `#${profileSeq(lead.profile_id) || "win"}&gt;`.replace("&gt;", ">")
        : "moltskin>";
    }
    if (log.dataset.boundTag !== tag) {
      log.dataset.boundTag = tag;
      log.replaceChildren();
      const winLabel = lead?.profile_name ? `#${profileSeq(lead.profile_id)} ${lead.profile_name}` : "未绑定指纹窗口";
      appendTermLine(`Moltskin 窗口终端已连接客户：${lead ? lead.name : "—"} | 绑定窗口：${winLabel}`, "#38bdf8");
      appendTermLine("输入 help 查看所有实时浏览器操控、抓客与 AI 话术命令，或直接点击上方快捷命令。", "#94a3b8");
    }
  }

  async function runTerminalCommand(cmdText) {
    const cmd = (cmdText || "").trim();
    if (!cmd) return;
    salesState.termHistory.unshift(cmd);
    if (salesState.termHistory.length > 40) salesState.termHistory.pop();
    salesState.termHistIdx = -1;

    const promptText = $("scTermPrompt")?.textContent || "moltskin>";
    appendTermLine(`${promptText} ${cmd}`, "#4ade80");
    try {
      const res = await api("/sales-ops/terminal/exec", {
        method: "POST",
        body: JSON.stringify({
          command: cmd,
          lead_id: salesState.activeLeadId || "",
          profile_id: salesState.activeLead?.profile_id || "",
        }),
      });
      appendTermLine(res.output || "OK", "#e2e8f0");
      if (res.refresh_lead && salesState.activeLeadId) {
        const fresh = await api(`/sales-ops/leads/${salesState.activeLeadId}`);
        renderActiveChat(fresh, { preserveAiOptions: true, preserveRecordInputs: true });
      }
      if (res.refresh_radar || res.refresh_live) {
        if (typeof refresh === "function") await refresh({ silent: true });
        loadSalesHub();
      }
    } catch (err) {
      appendTermLine(`错误：${err.message}`, "#f87171");
    }
  }

  function renderActiveChat(lead, { preserveAiOptions = false, preserveRecordInputs = false } = {}) {
    const sameLead = Boolean(lead && lead.id && lead.id === salesState.activeLeadId);
    salesState.activeLeadId = lead ? lead.id : "";
    salesState.activeLead = lead || null;
    if (!preserveAiOptions || !sameLead) {
      salesState.aiOptions = [];
      if ($("scAiOptionsBox")) { $("scAiOptionsBox").hidden = true; $("scAiOptionsBox").replaceChildren(); }
    }

    const hasLead = Boolean(lead);
    if ($("salesChatEmpty")) $("salesChatEmpty").hidden = hasLead;
    if ($("salesChatActive")) $("salesChatActive").hidden = !hasLead;
    if ($("scRightEmpty")) $("scRightEmpty").hidden = hasLead;
    if ($("scRightBody")) $("scRightBody").hidden = !hasLead;
    if (!lead) { _slTeardown(); return; }

    populateProfileSelects();
    $("scName").textContent = lead.name;
    $("scTierTag").textContent = `${lead.intent_tier} 级`;
    $("scTierTag").setAttribute("style", `margin:0;${TIER_STYLES[lead.intent_tier] || TIER_STYLES.B}`);
    $("scChannelTag").textContent = CHANNEL_LABELS[lead.channel] || lead.channel;
    $("scWindowTag").textContent = lead.profile_id
      ? `${lead.profile_status === "running" ? "● " : ""}#${profileSeq(lead.profile_id)} ${lead.profile_name || lead.profile_id}`
      : "未绑定窗口";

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

    // Update all 3 middle-stage views
    if ($("scLiveUrlInput") && !sameLead) {
      $("scLiveUrlInput").value = lead.conversation_url || lead.profile_url || "";
    }
    renderRecordPanel(lead, { preserveInputs: preserveRecordInputs && sameLead });
    if (salesState.stageMode === "terminal") ensureTerminalWelcome();
    if (salesState.stageMode === "live") syncEmbeddedLiveView(lead);

    // Right dossier card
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
      ? sigs.map((s) => `<span class="tag" style="margin:0;font-size:10.5px">${esc(s)}</span>`).join("")
      : `<span class="muted" style="font-size:11.5px">暂无标签</span>`;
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
    renderChatList();
  }

  async function selectChatLead(leadId) {
    if (!leadId) return;
    try {
      const lead = await api(`/sales-ops/leads/${leadId}`);
      renderActiveChat(lead);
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

  /* ==================== TAB 3：AI 半自动破冰队列 ==================== */
  function getOutreachList() {
    return (salesState.items || []).filter((it) => it.pending_icebreak);
  }

  function renderOutreachQueue() {
    populateProfileSelects();
    const queue = getOutreachList();
    if ($("outreachEmpty")) $("outreachEmpty").hidden = queue.length > 0;
    if ($("outreachActive")) $("outreachActive").hidden = queue.length === 0;
    if (!queue.length) return;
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
      ? sigs.map((s) => `<span class="tag" style="margin:0;font-size:11px">${esc(s)}</span>`).join("")
      : `<span class="muted" style="font-size:11.5px">高意向线索</span>`;
    $("oqContext").textContent = cur.notes || cur.last_message_snippet || "暂无原帖背景";
    $("oqProfileSelect").value = cur.profile_id || "";

    if ($("oqMessageBox").dataset.leadId !== cur.id) {
      $("oqMessageBox").dataset.leadId = cur.id;
      const m = (cur.notes || "").match(/【AI 建议破冰】(.+)/);
      $("oqMessageBox").value = m ? m[1].trim() : "";
      if ($("oqOptionChips")) { $("oqOptionChips").hidden = true; $("oqOptionChips").replaceChildren(); }
      if (!$("oqMessageBox").value) {
        requestAiThreeOptions(cur.id, "icebreaker", $("oqLangSelect")?.value || "en", "oqOptionChips", "oqMessageBox", "");
      }
    }
  }

  /* ==================== 核心加载 ==================== */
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
      } else if (salesState.items.length) {
        await selectChatLead(salesState.items[0].id);
      } else {
        renderActiveChat(null);
      }
    } catch (err) { toast(err.message, true); }
  }
  window.loadSalesHub = loadSalesHub;
  window.addEventListener("hashchange", () => {
    if (location.hash !== "#/sales-hub") _slTeardown();
  });

  /* ==================== 事件绑定：内嵌实时窗口交互 ==================== */
  const slCanvas = $("scLiveCanvas");
  const slIme = $("scLiveIme");
  if (slCanvas) {
    slCanvas.addEventListener("contextmenu", (e) => e.preventDefault());
    slCanvas.addEventListener("mousedown", (e) => {
      e.preventDefault();
      slCanvas.focus({ preventScroll: true });
      const { x, y } = _slCoords(e);
      const btn = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
      const mods = _slMods(e);
      _slPostInput([
        { kind: "mouse", type: "mouseMoved", x, y, button: "none", buttons: 0, modifiers: mods },
        { kind: "mouse", type: "mousePressed", x, y, button: btn, buttons: e.buttons || 1, clickCount: e.detail || 1, modifiers: mods },
      ]);
    });
    slCanvas.addEventListener("mouseup", (e) => {
      const { x, y } = _slCoords(e);
      const btn = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
      _slPostInput([{ kind: "mouse", type: "mouseReleased", x, y, button: btn, buttons: e.buttons || 0, clickCount: e.detail || 1, modifiers: _slMods(e) }]);
    });
    slCanvas.addEventListener("mousemove", (e) => {
      if (!slLive.profileId) return;
      const { x, y } = _slCoords(e);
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
    slCanvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      const { x, y } = _slCoords(e);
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
    slCanvas.addEventListener("keydown", (e) => {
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
  if (slIme) {
    slIme.addEventListener("compositionstart", () => { slLive.composing = true; });
    slIme.addEventListener("compositionend", (e) => {
      slLive.composing = false;
      const txt = e.data || slIme.value;
      slIme.value = "";
      if (txt) _slPostInput([{ kind: "insertText", text: txt }]);
    });
  }

  async function launchAndConnectLiveWindow() {
    if (!salesState.activeLeadId) return;
    const btn = $("scLiveLaunchBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await api(`/sales-ops/leads/${salesState.activeLeadId}/open-chat`, { method: "POST", body: JSON.stringify({}) });
      toast(`已启动并连接指纹窗口「${res.profile_name}」`);
      if (typeof refresh === "function") await refresh({ silent: true });
      const fresh = await api(`/sales-ops/leads/${salesState.activeLeadId}`);
      renderActiveChat(fresh, { preserveAiOptions: true, preserveRecordInputs: true });
      await _slConnect(res.profile_id);
    } catch (err) { toast(err.message, true); }
    finally { if (btn) btn.disabled = false; }
  }

  $("scLiveLaunchBtn")?.addEventListener("click", launchAndConnectLiveWindow);
  $("scLiveOverlayStartBtn")?.addEventListener("click", launchAndConnectLiveWindow);
  $("scLiveGoTermBtn")?.addEventListener("click", () => switchStageMode("terminal"));
  $("scLiveGoRecBtn")?.addEventListener("click", () => switchStageMode("record"));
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

  /* ==================== 事件绑定：工作台与终端、档案、雷达、破冰 ==================== */
  $("salesMainTabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-sales-tab]");
    if (btn) switchMainTab(btn.dataset.salesTab);
  });
  $("scStageModeTabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-stage-mode]");
    if (btn) switchStageMode(btn.dataset.stageMode);
  });
  $("salesEmptyGoRadarBtn")?.addEventListener("click", () => switchMainTab("radar"));
  $("outreachGoRadarBtn")?.addEventListener("click", () => switchMainTab("radar"));
  $("salesRefreshBtn")?.addEventListener("click", loadSalesHub);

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
    const btn = e.target.closest("[data-chat-select]");
    if (btn) selectChatLead(btn.dataset.chatSelect);
  });

  $("scOpenWindowBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return;
    try {
      const res = await api(`/sales-ops/leads/${salesState.activeLeadId}/open-chat`, { method: "POST", body: JSON.stringify({}) });
      toast(`已将外部桌面指纹窗口「${res.profile_name}」置顶到前台`);
      if (typeof refresh === "function") await refresh({ silent: true });
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  $("scBannerActionBtn")?.addEventListener("click", () => {
    if (!salesState.activeLeadId) return;
    const sc = $("scBannerActionBtn").dataset.bannerScenario || "followup_warmup";
    $("scAiScenario").value = sc;
    switchStageMode("live");
    requestAiThreeOptions(salesState.activeLeadId, sc, $("scAiLang").value, "scAiOptionsBox", "scComposer", "scAiProviderHint");
  });
  $("scGenOptionsBtn")?.addEventListener("click", () => {
    if (!salesState.activeLeadId) return;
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
    if (slLive.ws && slLive.ws.readyState === WebSocket.OPEN) {
      _slPostInput([{ kind: "insertText", text: txt }]);
      slCanvas?.focus({ preventScroll: true });
      toast("已直接键入到上方实时窗口当前焦点（请核对后按回车发送）");
      return;
    }
    if (!salesState.activeLeadId) return;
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
    if (!salesState.activeLeadId) return;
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

  // 终端输入与快捷命令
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

  // 客户信息记录页保存与日志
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
        body: JSON.stringify({
          kind: $("recLogKind").value,
          direction: $("recLogDir").value,
          content,
        }),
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

  $("scSaveRightBtn")?.addEventListener("click", async () => {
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
      renderActiveChat(updated, { preserveAiOptions: true });
      toast("客户状态与窗口绑定已更新");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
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
      _slTeardown();
      toast("已删除");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  // 委托点击（AI 选项 / 快捷终端命令 / 找客雷达预设与操作）
  $("page-sales-hub")?.addEventListener("click", (e) => {
    const termBtn = e.target.closest("[data-term-cmd]");
    if (termBtn) {
      runTerminalCommand(termBtn.dataset.termCmd);
      return;
    }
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
        toast(`已将「${lead.name}」加入${goMode === "chat" ? "客户工作台" : "AI 破冰队列"}`);
        loadSalesHub().then(() => {
          if (goMode === "chat") {
            switchMainTab("chat");
            selectChatLead(lead.id);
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

  // Tab 2 Radar actions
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

  // Tab 3 Outreach Queue actions
  $("oqPrevBtn")?.addEventListener("click", () => { salesState.outreachIndex -= 1; renderOutreachQueue(); });
  $("oqNextBtn")?.addEventListener("click", () => { salesState.outreachIndex += 1; renderOutreachQueue(); });
  $("oqRegenBtn")?.addEventListener("click", () => {
    const cur = getOutreachList()[salesState.outreachIndex];
    if (!cur) return;
    $("oqMessageBox").value = "";
    requestAiThreeOptions(cur.id, "icebreaker", $("oqLangSelect").value, "oqOptionChips", "oqMessageBox", "");
  });
  $("oqStep1OpenBtn")?.addEventListener("click", async () => {
    const cur = getOutreachList()[salesState.outreachIndex];
    if (!cur) return;
    const pid = $("oqProfileSelect").value || cur.profile_id;
    try {
      const res = await api(`/sales-ops/leads/${cur.id}/open-chat`, { method: "POST", body: JSON.stringify({ profile_id: pid }) });
      toast(`已在指纹窗口「${res.profile_name}」打开 TA 的主页/会话`);
    } catch (err) { toast(err.message, true); }
  });
  $("oqStep2FillBtn")?.addEventListener("click", async () => {
    const cur = getOutreachList()[salesState.outreachIndex];
    if (!cur) return;
    const msg = ($("oqMessageBox")?.value || "").trim();
    if (!msg) return toast("请先生成或填写破冰私信", true);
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

  // Secondary modals (Quick Paste / Scraper Import / CSV)
  function openCreateModal() {
    populateProfileSelects();
    $("salesCreateForm")?.reset();
    if ($("salesSmartConflictWarn")) { $("salesSmartConflictWarn").hidden = true; $("salesSmartConflictWarn").textContent = ""; }
    openModal("salesCreateMask", $("salesSmartText"));
  }
  $("salesNewLeadBtn")?.addEventListener("click", openCreateModal);
  $("salesEmptyNewBtn")?.addEventListener("click", openCreateModal);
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
    } catch (err) { toast(err.message, true); }
  });
  $("salesImportScraperBtn")?.addEventListener("click", () => {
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
