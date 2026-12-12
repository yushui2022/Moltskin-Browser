/* ============================================================================
 * 销售与询盘工作台（社媒高净值客户挖掘 · 跨窗口防撞号 · 原窗直达聊天 · AI 破冰话术）
 * ============================================================================ */
(function initSalesWorkspace() {
  const CHANNEL_LABELS = {
    linkedin: "LinkedIn",
    x: "X / Twitter",
    instagram: "Instagram",
    tiktok: "TikTok",
    youtube: "YouTube",
    whatsapp: "WhatsApp",
    email: "邮件询盘",
    xiaohongshu: "小红书",
    website: "独立站",
    other: "其他",
  };
  const STAGE_LABELS = {
    new: "新线索",
    to_contact: "待破冰",
    chatting: "聊天跟进中",
    quoted: "已报价/方案",
    negotiating: "深度谈判",
    won: "已成交",
    lost: "暂搁置",
  };
  const BOARD_STAGES = ["new", "to_contact", "chatting", "quoted", "negotiating", "won"];
  const TIER_STYLES = {
    S: "background:#fef3c7;color:#92400e;border-color:#f59e0b",
    A: "background:#dbeafe;color:#1e40af;border-color:#93c5fd",
    B: "background:#f3f4f6;color:#374151;border-color:#d1d5db",
    C: "background:#fafafa;color:#6b7280;border-color:#e5e7eb",
  };

  let salesState = {
    items: [],
    summary: {},
    scraperJobs: [],
    view: "list",
    overdueOnly: false,
    activeLeadId: "",
    activeLead: null,
    scanCandidates: [],
    searchTimer: null,
  };

  function fmtMoney(v) {
    const n = Number(v || 0);
    if (!n) return "$0";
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
      if (Number.isNaN(d.getTime())) return iso.slice(0, 16).replace("T", " ");
      const m = String(d.getMonth() + 1).padStart(2, "0");
      const day = String(d.getDate()).padStart(2, "0");
      const hh = String(d.getHours()).padStart(2, "0");
      const mm = String(d.getMinutes()).padStart(2, "0");
      return `${m}-${day} ${hh}:${mm}`;
    } catch (_) {
      return iso.slice(0, 16);
    }
  }

  function toDatetimeLocalValue(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
    const pad = (x) => String(x).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function populateProfileSelects() {
    const ordered = (state.profiles || []).toSorted((a, b) => profileSeq(a.id) - profileSeq(b.id));
    const buildOpts = (emptyLabel, onlyRunning = false) => {
      const list = onlyRunning ? ordered.filter((p) => p.status === "running") : ordered;
      const head = emptyLabel ? `<option value="">${esc(emptyLabel)}</option>` : "";
      if (onlyRunning && !list.length) {
        return `<option value="">当前没有运行中的指纹窗口（请先打开目标社媒窗口）</option>`;
      }
      return head + list.map((p) => {
        const tag = p.status === "running" ? " · 运行中" : "";
        return `<option value="${esc(p.id)}">#${profileSeq(p.id)} ${esc(p.name)}${tag}</option>`;
      }).join("");
    };
    const targets = [
      ["salesProfileFilter", "全部指纹窗口", false],
      ["slProfileBind", "暂不绑定", false],
      ["sdProfileBind", "未绑定", false],
      ["salesScraperProfileSelect", "保留原采集窗口", false],
      ["salesScanProfileSelect", "", true],
    ];
    for (const [id, emptyLbl, onlyRun] of targets) {
      const el = $(id);
      if (!el) continue;
      const prev = el.value;
      el.innerHTML = buildOpts(emptyLbl, onlyRun);
      if (prev && Array.from(el.options).some((o) => o.value === prev)) el.value = prev;
    }
  }

  function renderSummary() {
    const s = salesState.summary || {};
    if ($("salesKpiTotal")) $("salesKpiTotal").textContent = String(s.total || 0);
    if ($("salesKpiToday")) $("salesKpiToday").textContent = `今日新增 ${s.today_new || 0}`;
    if ($("salesKpiTierS")) $("salesKpiTierS").textContent = String(s.tier_s || 0);
    if ($("salesKpiPipeline")) $("salesKpiPipeline").textContent = `在途预估 ${fmtMoney(s.pipeline_value)}`;
    if ($("salesKpiOverdue")) $("salesKpiOverdue").textContent = String(s.overdue || 0);
    if ($("salesKpiConflicts")) $("salesKpiConflicts").textContent = `跨窗撞号 ${s.conflict_leads || 0}`;
    if ($("salesKpiChatting")) $("salesKpiChatting").textContent = String(s.chatting || 0);
    if ($("salesKpiQuoted")) $("salesKpiQuoted").textContent = `已报价/谈判 ${s.quoted_or_negotiating || 0}`;
    if ($("salesKpiWon")) $("salesKpiWon").textContent = String(s.won || 0);
    if ($("salesKpiConv")) $("salesKpiConv").textContent = `转化率 ${s.conversion_rate || 0}% · ${fmtMoney(s.won_value)}`;
  }

  function renderLeadList() {
    const tbody = $("salesLeadRows");
    const empty = $("salesEmptyState");
    if (!tbody || !empty) return;
    const items = salesState.items || [];
    if (!items.length) {
      tbody.replaceChildren();
      empty.hidden = false;
      return;
    }
    empty.hidden = true;
    tbody.innerHTML = items.map((it) => {
      const tierStyle = TIER_STYLES[it.intent_tier] || TIER_STYLES.B;
      const subBits = [it.role_title, it.company, fmtFollowers(it.followers_count), it.social_handle].filter(Boolean);
      const conflictBadge = it.conflict_count > 0
        ? `<span class="tag" style="background:#fef2f2;color:#b91c1c;border-color:#fca5a5" title="检测到跨窗口同客户线索">防撞号 ${it.conflict_count}</span>`
        : "";
      const overdueBadge = it.overdue
        ? `<span class="tag" style="background:#fef2f2;color:#dc2626;border-color:#fca5a5">逾期未跟进</span>`
        : (it.next_followup_at ? `<span class="muted" style="font-size:11.5px">下次：${esc(fmtShortTime(it.next_followup_at))}</span>` : "");
      const profileBadge = it.profile_id
        ? `<span class="tag ellipsis" style="margin:0;max-width:150px;display:inline-block;vertical-align:middle" title="${esc(it.profile_name || it.profile_id)}">${it.profile_status === "running" ? "● " : ""}#${profileSeq(it.profile_id) || "?"} ${esc(it.profile_name || it.profile_id)}</span>`
        : `<span class="muted" style="font-size:12px">未绑定窗口</span>`;
      const estHtml = it.estimated_value > 0
        ? `<div class="mono" style="font-size:11.5px;margin-top:3px;color:var(--text-2)">${esc(fmtMoney(it.estimated_value))}</div>`
        : "";
      const snippet = it.last_message_snippet
        ? `<div class="ellipsis" style="max-width:185px;font-size:12px;color:var(--text-2)" title="${esc(it.last_message_snippet)}">${esc(it.last_message_snippet)}</div>`
        : `<div class="muted" style="font-size:11.5px">暂无聊天摘录</div>`;
      return `
        <tr data-sales-row="${esc(it.id)}">
          <td>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <button type="button" class="link-btn" data-sales-open="${esc(it.id)}" style="font-weight:600;font-size:13px;padding:0;background:none;border:0;color:var(--text);cursor:pointer;text-align:left">${esc(it.name)}</button>
              ${conflictBadge}
            </div>
            <div class="muted ellipsis" style="font-size:11.5px;max-width:195px;margin-top:2px">${esc(subBits.join(" · ") || it.email || it.whatsapp || "—")}</div>
          </td>
          <td><span class="tag" style="margin:0">${esc(CHANNEL_LABELS[it.channel] || it.channel)}</span></td>
          <td>
            <span class="tag" style="margin:0;${tierStyle}">${esc(it.intent_tier)} 级</span>
            ${estHtml}
          </td>
          <td><span class="tag" style="margin:0">${esc(STAGE_LABELS[it.stage] || it.stage)}</span></td>
          <td>${profileBadge}</td>
          <td>
            ${snippet}
            <div style="margin-top:3px">${overdueBadge}</div>
          </td>
          <td style="text-align:right;white-space:nowrap">
            <button type="button" class="btn small primary" data-sales-chat="${esc(it.id)}" ${it.profile_id ? "" : 'title="请先绑定指纹窗口"'}>原窗聊天</button>
            <button type="button" class="btn small" data-sales-open="${esc(it.id)}">跟进</button>
          </td>
        </tr>
      `;
    }).join("");
  }

  function renderKanbanBoard() {
    const grid = $("salesKanbanGrid");
    if (!grid) return;
    const byStage = {};
    for (const s of BOARD_STAGES) byStage[s] = [];
    for (const it of salesState.items || []) {
      if (byStage[it.stage]) byStage[it.stage].push(it);
    }
    grid.innerHTML = BOARD_STAGES.map((st) => {
      const list = byStage[st] || [];
      const cardsHtml = list.length
        ? list.map((it) => {
            const tierStyle = TIER_STYLES[it.intent_tier] || TIER_STYLES.B;
            return `
              <div style="padding:10px;border:1px solid var(--border);border-radius:8px;background:var(--panel);display:flex;flex-direction:column;gap:6px">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:6px">
                  <strong class="ellipsis" style="font-size:12.5px;cursor:pointer" data-sales-open="${esc(it.id)}">${esc(it.name)}</strong>
                  <span class="tag" style="margin:0;font-size:10.5px;${tierStyle}">${esc(it.intent_tier)}</span>
                </div>
                <div class="muted ellipsis" style="font-size:11.5px">${esc([CHANNEL_LABELS[it.channel] || it.channel, it.company || it.role_title].filter(Boolean).join(" · "))}</div>
                ${it.estimated_value > 0 ? `<div class="mono" style="font-size:11.5px;font-weight:600">${esc(fmtMoney(it.estimated_value))}</div>` : ""}
                <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center;margin-top:2px">
                  ${it.overdue ? `<span class="tag" style="margin:0;font-size:10px;background:#fef2f2;color:#dc2626;border-color:#fca5a5">逾期</span>` : ""}
                  ${it.conflict_count > 0 ? `<span class="tag" style="margin:0;font-size:10px;background:#fef2f2;color:#b91c1c;border-color:#fca5a5">撞号</span>` : ""}
                  <button type="button" class="btn small" style="margin-left:auto;height:24px;padding:0 8px;font-size:11px" data-sales-chat="${esc(it.id)}">聊天</button>
                  <button type="button" class="btn small" style="height:24px;padding:0 8px;font-size:11px" data-sales-open="${esc(it.id)}">详情</button>
                </div>
              </div>
            `;
          }).join("")
        : `<div class="muted" style="font-size:11.5px;text-align:center;padding:18px 6px">暂无</div>`;
      return `
        <div style="background:var(--panel-2);border:1px solid var(--border);border-radius:10px;padding:10px;display:flex;flex-direction:column;gap:8px;min-height:220px">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <strong style="font-size:12.5px">${esc(STAGE_LABELS[st] || st)}</strong>
            <span class="tag" style="margin:0">${list.length}</span>
          </div>
          ${cardsHtml}
        </div>
      `;
    }).join("");
  }

  function renderWorkspace() {
    renderSummary();
    const isBoard = salesState.view === "board";
    if ($("salesListPane")) $("salesListPane").hidden = isBoard;
    if ($("salesBoardPane")) $("salesBoardPane").hidden = !isBoard;
    if ($("salesViewListBtn")) $("salesViewListBtn").classList.toggle("active", !isBoard);
    if ($("salesViewBoardBtn")) $("salesViewBoardBtn").classList.toggle("active", isBoard);
    if (isBoard) renderKanbanBoard();
    else renderLeadList();
  }

  async function loadSalesHub() {
    populateProfileSelects();
    const qs = new URLSearchParams();
    const q = ($("salesSearchInput")?.value || "").trim();
    const ch = $("salesChannelFilter")?.value || "";
    const tier = $("salesTierFilter")?.value || "";
    const st = $("salesStageFilter")?.value || "";
    const pid = $("salesProfileFilter")?.value || "";
    if (q) qs.set("q", q);
    if (ch) qs.set("channel", ch);
    if (tier) qs.set("tier", tier);
    if (st) qs.set("stage", st);
    if (pid) qs.set("profile_id", pid);
    if (salesState.overdueOnly) qs.set("overdue_only", "true");
    try {
      const data = await api(`/sales-ops/overview?${qs.toString()}`);
      salesState.items = data.items || [];
      salesState.summary = data.summary || {};
      salesState.scraperJobs = data.scraper_jobs || [];
      renderWorkspace();
    } catch (err) {
      toast(err.message, true);
    }
  }
  window.loadSalesHub = loadSalesHub;

  function renderLeadDetailModal(lead) {
    salesState.activeLeadId = lead.id;
    salesState.activeLead = lead;
    populateProfileSelects();

    $("salesDetailTitle").textContent = `客户跟进 · ${lead.name}`;
    $("sdName").textContent = lead.name;
    $("sdTierBadge").textContent = `${lead.intent_tier} 级`;
    $("sdTierBadge").setAttribute("style", `margin:0;${TIER_STYLES[lead.intent_tier] || TIER_STYLES.B}`);
    $("sdChannelBadge").textContent = CHANNEL_LABELS[lead.channel] || lead.channel;

    const metaBits = [
      lead.role_title,
      lead.company,
      fmtFollowers(lead.followers_count),
      lead.estimated_value > 0 ? `预估 ${fmtMoney(lead.estimated_value)}` : "",
      lead.tags?.length ? `标签：${lead.tags.join(" / ")}` : "",
    ].filter(Boolean);
    $("sdMetaLine").textContent = metaBits.join(" · ") || "可补充职位、公司或预估客单";

    const contactBits = [
      lead.social_handle,
      lead.email,
      lead.whatsapp ? `WA: ${lead.whatsapp}` : "",
      lead.phone ? `Tel: ${lead.phone}` : "",
      lead.conversation_url || lead.profile_url,
    ].filter(Boolean);
    $("sdContactLine").textContent = contactBits.join("  |  ") || "暂无联系方式";

    const cBar = $("salesDetailConflictBar");
    if (lead.conflicts && lead.conflicts.length) {
      cBar.hidden = false;
      const lines = lead.conflicts.map((c) => {
        const win = c.profile_name ? `窗口「${c.profile_name}」` : "未绑定窗口";
        return `「${c.name}」(${CHANNEL_LABELS[c.channel] || c.channel} · ${win} · ${STAGE_LABELS[c.stage] || c.stage} · 命中 ${c.matched_key})`;
      });
      cBar.textContent = `跨窗口防撞号提醒：检测到同客户已有 ${lead.conflicts.length} 条关联线索：${lines.join("；")}，请避免多号重复触达！`;
    } else {
      cBar.hidden = true;
      cBar.textContent = "";
    }

    $("sdStage").value = lead.stage || "new";
    $("sdTier").value = lead.intent_tier || "A";
    $("sdProfileBind").value = lead.profile_id || "";
    $("sdNextFollowup").value = toDatetimeLocalValue(lead.next_followup_at);
    $("sdDraftText").value = "";
    $("sdDraftProvider").textContent = "";

    const tl = $("sdTimelineList");
    const acts = lead.activities || [];
    if (!acts.length) {
      tl.innerHTML = `<div class="muted" style="font-size:12px;padding:10px;border:1px dashed var(--border);border-radius:8px;text-align:center">暂无跟进记录，记录第一次破冰或聊天进展吧。</div>`;
    } else {
      tl.innerHTML = acts.map((a) => {
        const dirLabel = a.direction === "inbound" ? "客户" : a.direction === "outbound" ? "我方" : "系统";
        return `
          <div style="padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--panel-2);font-size:12px">
            <div style="display:flex;justify-content:space-between;gap:8px;color:var(--muted);font-size:11px;margin-bottom:3px">
              <span>${esc(dirLabel)} · ${esc(a.kind)}${a.profile_name ? ` · ${esc(a.profile_name)}` : ""}</span>
              <span class="mono">${esc(fmtShortTime(a.created_at))}</span>
            </div>
            <div style="color:var(--text);white-space:pre-wrap;line-height:1.5">${esc(a.content)}</div>
          </div>
        `;
      }).join("");
    }
  }

  async function openLeadDetail(leadId) {
    try {
      const lead = await api(`/sales-ops/leads/${leadId}`);
      renderLeadDetailModal(lead);
      openModal("salesLeadDetailMask");
    } catch (err) {
      toast(err.message, true);
    }
  }

  async function openLeadChat(leadId) {
    try {
      const res = await api(`/sales-ops/leads/${leadId}/open-chat`, { method: "POST", body: JSON.stringify({}) });
      toast(`已通过指纹窗口「${res.profile_name}」直达会话${res.launched_now ? "（已自动拉起窗口）" : ""}`);
      if (salesState.activeLeadId === leadId) {
        const fresh = await api(`/sales-ops/leads/${leadId}`);
        renderLeadDetailModal(fresh);
      }
      loadSalesHub();
    } catch (err) {
      toast(err.message, true);
    }
  }

  function openCreateModal() {
    populateProfileSelects();
    $("salesCreateForm")?.reset();
    if ($("salesSmartConflictWarn")) { $("salesSmartConflictWarn").hidden = true; $("salesSmartConflictWarn").textContent = ""; }
    openModal("salesCreateMask", $("salesSmartText"));
  }

  function openScraperImportModal() {
    populateProfileSelects();
    const sel = $("salesScraperJobSelect");
    if (sel) {
      const jobs = salesState.scraperJobs || [];
      sel.innerHTML = jobs.length
        ? jobs.map((j) => `<option value="${esc(j.id)}">${esc(j.name)}（${j.record_count} 条记录 · ${esc(j.status)}）</option>`).join("")
        : `<option value="">暂无已执行的数据采集任务（可先在「数据采集」抓一波客户）</option>`;
    }
    openModal("salesScraperMask");
  }

  function openScanModal() {
    populateProfileSelects();
    salesState.scanCandidates = [];
    $("salesScanResults").innerHTML = `<div class="muted" style="font-size:12.5px;padding:12px;border:1px solid var(--border);border-radius:var(--r-md);background:var(--panel-2)">选择运行中的指纹窗口后点击「抓取当前页客户」即可预览候选名单。</div>`;
    openModal("salesScanMask");
  }

  /* ---------------- 事件绑定 ---------------- */
  $("salesNewLeadBtn")?.addEventListener("click", openCreateModal);
  $("salesEmptyNewBtn")?.addEventListener("click", openCreateModal);
  $("salesImportScraperBtn")?.addEventListener("click", openScraperImportModal);
  $("salesEmptyScraperBtn")?.addEventListener("click", openScraperImportModal);
  $("salesScanWindowBtn")?.addEventListener("click", openScanModal);
  $("salesEmptyScanBtn")?.addEventListener("click", openScanModal);
  $("salesRefreshBtn")?.addEventListener("click", loadSalesHub);

  $("salesExportCsvBtn")?.addEventListener("click", async () => {
    try {
      const res = await fetch("/api/v1/sales-ops/export-csv", {
        headers: { Authorization: "Bearer " + TOKEN },
      });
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
      toast("已导出高净值线索 CSV");
    } catch (err) {
      toast(err.message, true);
    }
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
    const pid = $("salesProfileFilter")?.value || "";
    if (pid) fd.append("profile_id", pid);
    try {
      const resp = await fetch("/api/v1/sales-ops/import-csv", {
        method: "POST",
        headers: { Authorization: "Bearer " + TOKEN },
        body: fd,
      });
      let body = null;
      try { body = await resp.json(); } catch (_) {}
      if (!resp.ok || (body && body.error)) {
        throw new Error(body?.error?.message || `导入失败 (${resp.status})`);
      }
      const res = body?.data || {};
      toast(`已导入 ${res.created || 0} 条线索（跳过重复 ${res.skipped_duplicate || 0} 条）`);
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  $("salesSearchInput")?.addEventListener("input", () => {
    clearTimeout(salesState.searchTimer);
    salesState.searchTimer = setTimeout(loadSalesHub, 180);
  });
  for (const id of ["salesChannelFilter", "salesTierFilter", "salesStageFilter", "salesProfileFilter"]) {
    $(id)?.addEventListener("change", () => {
      salesState.overdueOnly = false;
      loadSalesHub();
    });
  }

  $("salesKpiGrid")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-sales-kpi]");
    if (!btn) return;
    const mode = btn.dataset.salesKpi;
    $("salesTierFilter").value = "";
    $("salesStageFilter").value = "";
    salesState.overdueOnly = false;
    if (mode === "tier_s") $("salesTierFilter").value = "S";
    else if (mode === "overdue") salesState.overdueOnly = true;
    else if (mode === "chatting") $("salesStageFilter").value = "chatting";
    else if (mode === "won") $("salesStageFilter").value = "won";
    loadSalesHub();
  });

  $("salesViewListBtn")?.addEventListener("click", () => { salesState.view = "list"; renderWorkspace(); });
  $("salesViewBoardBtn")?.addEventListener("click", () => { salesState.view = "board"; renderWorkspace(); });

  $("page-sales-hub")?.addEventListener("click", (e) => {
    const openBtn = e.target.closest("[data-sales-open]");
    if (openBtn) { openLeadDetail(openBtn.dataset.salesOpen); return; }
    const chatBtn = e.target.closest("[data-sales-chat]");
    if (chatBtn) { openLeadChat(chatBtn.dataset.salesChat); return; }
    const addCand = e.target.closest("[data-sales-add-cand]");
    if (addCand) {
      const idx = Number(addCand.dataset.salesAddCand);
      const cand = salesState.scanCandidates[idx];
      if (!cand) return;
      addCand.disabled = true;
      api("/sales-ops/leads", { method: "POST", body: JSON.stringify(cand) })
        .then(() => {
          addCand.textContent = "已入池";
          toast(`已将「${cand.name}」加入高净值线索池`);
          loadSalesHub();
        })
        .catch((err) => {
          addCand.disabled = false;
          toast(err.message, true);
        });
    }
  });

  $("salesSmartParseBtn")?.addEventListener("click", async () => {
    const text = ($("salesSmartText")?.value || "").trim();
    if (!text) return toast("请先粘贴客户主页简介或询盘内容", true);
    try {
      const d = await api("/sales-ops/parse-text", { method: "POST", body: JSON.stringify({ text }) });
      if (d.name) $("slName").value = d.name;
      if (d.company) $("slCompany").value = d.company;
      if (d.role_title) $("slRole").value = d.role_title;
      if (d.channel) $("slChannel").value = d.channel;
      if (d.social_handle) $("slHandle").value = d.social_handle;
      if (d.email) $("slEmail").value = d.email;
      if (d.whatsapp || d.phone) $("slWhatsapp").value = d.whatsapp || d.phone;
      if (d.conversation_url || d.profile_url) $("slConvUrl").value = d.conversation_url || d.profile_url;
      if (d.intent_tier) $("slTier").value = d.intent_tier;
      if (d.estimated_value) $("slEstValue").value = String(d.estimated_value);
      if (d.tags?.length) $("slTags").value = d.tags.join(", ");
      if (d.last_message_snippet) $("slSnippet").value = d.last_message_snippet;
      const warn = $("salesSmartConflictWarn");
      if (d.conflicts?.length && warn) {
        warn.hidden = false;
        warn.textContent = `防撞号预警：该客户已存在于线索池（${d.conflicts.map((c) => `${c.name} / ${c.profile_name || "未绑窗"} / ${STAGE_LABELS[c.stage] || c.stage}`).join("；")}）`;
      } else if (warn) {
        warn.hidden = true;
      }
      toast(`已自动识别字段并评为 ${d.intent_tier} 级`);
    } catch (err) { toast(err.message, true); }
  });

  $("salesCreateForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      name: $("slName").value.trim(),
      channel: $("slChannel").value,
      company: $("slCompany").value.trim(),
      role_title: $("slRole").value.trim(),
      social_handle: $("slHandle").value.trim(),
      email: $("slEmail").value.trim(),
      whatsapp: $("slWhatsapp").value.trim(),
      profile_id: $("slProfileBind").value,
      intent_tier: $("slTier").value,
      estimated_value: Number($("slEstValue").value || 0),
      conversation_url: $("slConvUrl").value.trim(),
      profile_url: $("slConvUrl").value.trim(),
      tags: $("slTags").value.trim(),
      next_followup_at: $("slNextFollowup").value ? new Date($("slNextFollowup").value).toISOString() : "",
      last_message_snippet: $("slSnippet").value.trim(),
    };
    try {
      await api("/sales-ops/leads", { method: "POST", body: JSON.stringify(payload) });
      closeModal("salesCreateMask");
      toast("已加入高净值线索池");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  $("sdOpenChatBtn")?.addEventListener("click", () => {
    if (salesState.activeLeadId) openLeadChat(salesState.activeLeadId);
  });

  $("sdDeleteBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return;
    const ok = await askConfirm({
      title: "删除线索",
      text: `确定删除线索「${salesState.activeLead?.name || ""}」及其跟进记录吗？`,
      okText: "删除",
      danger: true,
    });
    if (!ok) return;
    try {
      await api(`/sales-ops/leads/${salesState.activeLeadId}`, { method: "DELETE" });
      closeModal("salesLeadDetailMask");
      toast("已删除线索");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  $("sdSaveMetaBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return;
    const nextVal = $("sdNextFollowup").value ? new Date($("sdNextFollowup").value).toISOString() : "";
    try {
      const updated = await api(`/sales-ops/leads/${salesState.activeLeadId}`, {
        method: "PATCH",
        body: JSON.stringify({
          stage: $("sdStage").value,
          intent_tier: $("sdTier").value,
          profile_id: $("sdProfileBind").value,
          next_followup_at: nextVal,
        }),
      });
      renderLeadDetailModal(updated);
      toast("线索状态已更新");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  $("sdGenerateDraftBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return;
    const btn = $("sdGenerateDraftBtn");
    btn.disabled = true;
    try {
      const res = await api(`/sales-ops/leads/${salesState.activeLeadId}/draft-reply`, {
        method: "POST",
        body: JSON.stringify({
          scenario: $("sdDraftScenario").value,
          language: $("sdDraftLang").value,
          offer_context: $("sdOfferContext").value.trim(),
        }),
      });
      $("sdDraftText").value = res.draft || "";
      $("sdDraftProvider").textContent = res.used_llm ? `AI 生成 · ${res.provider}` : `${res.provider}（配置大模型 Key 后自动升级个性定制）`;
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $("sdCopyDraftBtn")?.addEventListener("click", async () => {
    const txt = ($("sdDraftText")?.value || "").trim();
    if (!txt) return toast("请先生成或填写回复话术", true);
    try {
      await navigator.clipboard.writeText(txt);
      toast("话术已复制到剪贴板");
    } catch (_) {
      toast("复制失败，请手动选中复制", true);
    }
  });

  $("sdFillWindowBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return;
    const txt = ($("sdDraftText")?.value || "").trim();
    if (!txt) return toast("请先生成或填写回复话术", true);
    try {
      const res = await api(`/sales-ops/leads/${salesState.activeLeadId}/fill-reply`, {
        method: "POST",
        body: JSON.stringify({ text: txt, profile_id: $("sdProfileBind").value }),
      });
      toast(res.hint || "已填入指纹窗口聊天框（请人工核对后发送）");
    } catch (err) { toast(err.message, true); }
  });

  $("sdLogDraftSentBtn")?.addEventListener("click", async () => {
    if (!salesState.activeLeadId) return;
    const txt = ($("sdDraftText")?.value || "").trim();
    if (!txt) return toast("没有可记录的话术内容", true);
    try {
      const updated = await api(`/sales-ops/leads/${salesState.activeLeadId}/activities`, {
        method: "POST",
        body: JSON.stringify({ kind: "dm", direction: "outbound", content: txt }),
      });
      renderLeadDetailModal(updated);
      toast("已记录到跟进时间线");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  });

  async function submitSalesActivity() {
    if (!salesState.activeLeadId) return;
    const content = ($("sdActContent")?.value || "").trim();
    if (!content) return toast("请输入跟进内容", true);
    try {
      const updated = await api(`/sales-ops/leads/${salesState.activeLeadId}/activities`, {
        method: "POST",
        body: JSON.stringify({
          kind: $("sdActKind").value,
          direction: $("sdActDir").value,
          content,
        }),
      });
      $("sdActContent").value = "";
      renderLeadDetailModal(updated);
      toast("已记录跟进");
      loadSalesHub();
    } catch (err) { toast(err.message, true); }
  }

  $("sdActAddBtn")?.addEventListener("click", submitSalesActivity);
  $("sdActContent")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      submitSalesActivity();
    }
  });

  $("salesScraperConfirmBtn")?.addEventListener("click", async () => {
    const jobId = $("salesScraperJobSelect")?.value || "";
    if (!jobId) return toast("请选择一个数据采集任务", true);
    const btn = $("salesScraperConfirmBtn");
    btn.disabled = true;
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
      toast(`已从「${res.job_name}」导入 ${res.created} 条线索（去重跳过 ${res.skipped_duplicate} 条）`);
      loadSalesHub();
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $("salesScanRunBtn")?.addEventListener("click", async () => {
    const pid = $("salesScanProfileSelect")?.value || "";
    if (!pid) return toast("请先打开并选择一个运行中的社媒指纹窗口", true);
    const btn = $("salesScanRunBtn");
    btn.disabled = true;
    try {
      const res = await api("/sales-ops/scan-window", { method: "POST", body: JSON.stringify({ profile_id: pid }) });
      salesState.scanCandidates = res.candidates || [];
      const box = $("salesScanResults");
      if (!salesState.scanCandidates.length) {
        box.innerHTML = `<div class="muted" style="font-size:12.5px;padding:12px">未在当前页识别到明显的客户信息，建议切换到客户主页、评论区或私信收件箱后重试。</div>`;
      } else {
        box.innerHTML = salesState.scanCandidates.map((c, idx) => {
          const dup = c.conflicts?.length
            ? `<span class="tag" style="background:#fef2f2;color:#b91c1c;border-color:#fca5a5">线索池已存在 (${c.conflicts.length})</span>`
            : "";
          return `
            <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--panel-2)">
              <div style="min-width:0;flex:1">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                  <strong style="font-size:13px">${esc(c.name)}</strong>
                  <span class="tag" style="margin:0;${TIER_STYLES[c.intent_tier] || TIER_STYLES.B}">${esc(c.intent_tier)} 级</span>
                  ${dup}
                </div>
                <div class="muted ellipsis" style="font-size:11.5px;margin-top:3px">${esc([c.social_handle, c.email, c.whatsapp, c.role_title, c.company].filter(Boolean).join(" · ") || c.profile_url)}</div>
              </div>
              <button type="button" class="btn small primary" data-sales-add-cand="${idx}">加入线索池</button>
            </div>
          `;
        }).join("");
      }
      toast(`已在「${res.profile_name}」识别到 ${salesState.scanCandidates.length} 位候选客户`);
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });
})();
