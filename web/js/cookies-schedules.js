/* ---------------- Cookie ---------------- */
let cookieSummaryRequest = 0;
async function loadCookieSummary(id) {
  const request = ++cookieSummaryRequest;
  const current = () => request === cookieSummaryRequest && detailId === id;
  const box = $("cookieSummary");
  const pendingBox = $("cookiePendingBox");
  if (pendingBox && pendingBox._profileId !== id) {
    pendingBox.hidden = true;
    pendingBox.replaceChildren();
  }
  try {
    const data = await api(`/profiles/${id}/cookies`);
    if (!current()) return;
    const domains = new Set(data.cookies.map((c) => c.domain));
    box.textContent = data.pending_error || (data.total
      ? `共 ${data.total} 条，覆盖 ${domains.size} 个域名`
      : "该环境还没有 Cookie");
    if (pendingBox) {
      if (data.pending_count || data.pending_error || data.snapshot_blocked || data.quarantined_count || data.quarantined_error) {
        const pdata = await api(`/profiles/${id}/cookies/pending`);
        if (!current()) return;
        renderPendingCookiesBox(id, pdata);
      } else {
        pendingBox.hidden = true;
        pendingBox.innerHTML = "";
      }
    }
  } catch (err) {
    if (current()) {
      box.textContent = err.message;
      if (pendingBox) { pendingBox.hidden = true; pendingBox.innerHTML = ""; }
    }
  }
}

function renderPendingCookiesBox(profileId, pdata) {
  const pendingBox = $("cookiePendingBox");
  if (!pendingBox) return;
  const items = Array.isArray(pdata?.items) ? pdata.items : [];
  const quarantined = Array.isArray(pdata?.quarantined) ? pdata.quarantined : [];
  const blocked = Boolean(pdata?.snapshot_blocked);
  if (!items.length && !blocked && !quarantined.length && !pdata?.quarantined_error) {
    pendingBox.hidden = true;
    pendingBox.innerHTML = "";
    return;
  }
  const profile = state.profiles.find((p) => p.id === profileId);
  const running = profile?.status === "running";
  const parts = [];
  if (items.length || blocked) {
    const head = items.length
      ? `有 ${items.length} 条待注入 / 失败 Cookie，关窗快照已暂停覆盖以防丢失。`
      : "检测到无法读取的待注入 Cookie 队列，关窗快照已暂停覆盖。";
    const rows = items.slice(0, 20).map((it, idx) => `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:3px 0;border-top:1px solid rgba(148,163,184,.2)">
        <div style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(it.reason || "")}">
          <span class="mono">${esc(it.domain)}/${esc(it.name)}</span>
          ${it.reason ? `<span class="hint" style="margin-left:6px">${esc(it.reason)}</span>` : ""}
        </div>
        <button type="button" class="btn small danger" data-pc-act="del-one" data-pc-idx="${idx}">删除</button>
      </div>`).join("");
    const extra = items.length > 20 ? `<div class="hint" style="margin-top:4px">仅显示前 20 条，共 ${items.length} 条</div>` : "";
    parts.push(`
      <div style="font-weight:600;color:#b45309;margin-bottom:6px">${esc(head)}</div>
      <div class="field-row" style="flex-wrap:wrap;margin-bottom:${items.length ? "6px" : "0"}">
        ${running && items.length ? `<button type="button" class="btn small" data-pc-act="retry">重试注入</button>` : ""}
        ${items.length && !pdata.quarantined_error ? `<button type="button" class="btn small" data-pc-act="quarantine">移入隔离区并恢复快照</button>` : ""}
        <button type="button" class="btn small danger" data-pc-act="clear-all">清空待注入</button>
      </div>
      ${rows}${extra}`);
  }
  if (quarantined.length || pdata.quarantined_error) {
    parts.push(`
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:${parts.length ? "8px" : "0"};padding-top:${parts.length ? "6px" : "0"};border-top:${parts.length ? "1px solid rgba(148,163,184,.25)" : "none"}">
        <span class="hint">${pdata.quarantined_error ? esc(pdata.quarantined_error) : `隔离区现有 ${quarantined.length} 条失败 Cookie（不再阻塞快照）`}</span>
        <button type="button" class="btn small danger" data-pc-act="clear-q">清空隔离区</button>
      </div>`);
  }
  pendingBox._items = items;
  pendingBox._profileId = profileId;
  pendingBox.innerHTML = parts.join("");
  pendingBox.hidden = false;
}

$("cookiePendingBox")?.addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-pc-act]");
  const box = $("cookiePendingBox");
  if (!btn || !box) return;
  const pid = box._profileId;
  const items = box._items || [];
  const act = btn.dataset.pcAct;
  if (!pid || pid !== detailId) return;
  const view = detailView;
  btn.disabled = true;
  try {
    if (act === "del-one") {
      const it = items[Number(btn.dataset.pcIdx)];
      if (!it) return;
      const qs = new URLSearchParams({ domain: it.domain, path: it.path || "/", name: it.name });
      await api(`/profiles/${pid}/cookies/pending?${qs}`, { method: "DELETE" });
      toast("已删除该条待注入 Cookie");
    } else if (act === "clear-all") {
      const ok = await askConfirm({
        title: "清空待注入 Cookie",
        text: "清除全部待注入 / 失败 Cookie 并恢复快照保存？已注入到浏览器的 Cookie 不受影响。",
        okText: "清空", danger: true,
      });
      if (!ok || view !== detailView || pid !== detailId) return;
      await api(`/profiles/${pid}/cookies/pending`, { method: "DELETE" });
      toast("已清空待注入队列，快照保存已恢复");
    } else if (act === "quarantine") {
      const res = await api(`/profiles/${pid}/cookies/pending/quarantine`, { method: "POST" });
      toast(`已将 ${res.quarantined} 条移入隔离区，快照保存已恢复`);
    } else if (act === "retry") {
      const res = await api(`/profiles/${pid}/cookies/pending/retry`, { method: "POST" });
      const warning = res.warnings?.[0] || (res.failed ? `仍有 ${res.failed} 条失败` : "");
      toast(warning || `重试成功（已注入 ${res.applied} 条）`, Boolean(warning));
    } else if (act === "clear-q") {
      if (!await askConfirm({title: "清空隔离区", text: "确认永久删除该窗口隔离区内的全部 Cookie？", okText: "清空", danger: true})) return;
      if (view !== detailView || pid !== detailId) return;
      await api(`/profiles/${pid}/cookies/quarantined`, { method: "DELETE" });
      toast("已清空隔离区");
    }
    if (detailId === pid) await loadCookieSummary(pid);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("cookieRefresh").onclick = () => detailId && loadCookieSummary(detailId);

let cookieImportTarget = null;
$("cookieImportBtn").onclick = () => {
  const profile = state.profiles.find((p) => p.id === detailId);
  if (!profile) return;
  cookieImportTarget = { id: profile.id, name: profile.name };
  $("cookieTarget").textContent = `目标环境　${profile.name}（${profile.id}）`;
  $("cookieFile").value = "";
  $("cookieText").value = "";
  $("cookieMode").value = "merge";
  setCookieImportBusy(false);
  openModal("cookieMask");
};

$("cookieFile").addEventListener("change", () => {
  if ($("cookieFile").files.length) $("cookieText").value = "";
});
$("cookieText").addEventListener("input", () => {
  if ($("cookieText").value) $("cookieFile").value = "";
});

function setCookieImportBusy(busy) {
  for (const id of ["cookieFile", "cookieText", "cookieMode", "cookieImportOk"]) {
    $(id).disabled = busy;
  }
  $("cookieImportOk").textContent = busy ? "正在导入…" : "导入";
}

$("cookieImportOk").onclick = async () => {
  const target = cookieImportTarget;
  if (!target || $("cookieImportOk").disabled) return;
  const file = $("cookieFile").files[0];
  const pasted = $("cookieText").value.trim();
  const mode = $("cookieMode").value;
  if (!file && !pasted) return toast("请选择文件或粘贴 Cookie 内容", true);
  setCookieImportBusy(true);
  try {
    const text = file ? await file.text() : pasted;
    if (target !== cookieImportTarget) return;
    const result = await api(`/profiles/${target.id}/cookies`, {
      method: "PUT",
      body: JSON.stringify({ text, mode }),
    });
    if (target === cookieImportTarget) closeModal("cookieMask");
    toast(`已向「${target.name}」写入 ${result.applied} 条 Cookie`);
    if (detailId === target.id) await loadCookieSummary(target.id);
  } catch (err) {
    if (target === cookieImportTarget) toast(err.message, true);
  } finally {
    if (target === cookieImportTarget) setCookieImportBusy(false);
  }
};

async function exportCookies(format) {
  if (!detailId) return;
  const p = state.profiles.find((x) => x.id === detailId);
  try {
    const res = await fetch(`/api/v1/profiles/${detailId}/cookies/export?format=${format}`, {
      headers: { Authorization: "Bearer " + TOKEN },
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.error?.message || "导出失败");
    }
    const blob = await res.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    const name = (p?.name || detailId).replace(/[^\p{L}\p{N}_.-]+/gu, "_").slice(0, 40);
    a.download = `cookies-${name}.${format === "netscape" ? "txt" : "json"}`;
    a.click();
    URL.revokeObjectURL(a.href);
    toast("已导出");
  } catch (err) { toast(err.message, true); }
}
$("cookieExportJson").onclick = () => exportCookies("json");
$("cookieExportNetscape").onclick = () => exportCookies("netscape");

$("cookieCopyBtn").onclick = async () => {
  if (!detailId) return;
  const pid = detailId, view = detailView;
  const others = state.profiles.filter((p) => p.id !== pid);
  if (!others.length) return toast("没有其他环境", true);
  const res = await askChoose({
    title: "从其他环境复制 Cookie",
    label: "源环境（会合并到当前环境）",
    options: others.map((p) => ({ value: p.id, label: `${p.name} · ${p.group?.name || "未分组"}` })),
  });
  if (!res || !res.value || pid !== detailId || view !== detailView) return;
  try {
    const result = await api(`/profiles/${pid}/cookies/copy-from/${res.value}`, { method: "POST" });
    toast(`已复制 ${result.applied} 条 Cookie`);
    if (pid === detailId) await loadCookieSummary(pid);
  } catch (err) { toast(err.message, true); }
};

$("cookieClearBtn").onclick = async () => {
  if (!detailId) return;
  const pid = detailId, view = detailView;
  const label = state.profiles.find((p) => p.id === pid)?.name || pid;
  const ok = await askConfirm({
    title: "清空 Cookie",
    text: `删除「${esc(label)}」的全部 Cookie？下次打开需要重新登录。`,
    okText: "清空", danger: true,
  });
  if (!ok || pid !== detailId || view !== detailView) return;
  try {
    await api(`/profiles/${pid}/cookies`, { method: "DELETE" });
    toast("已清空");
    if (pid === detailId) await loadCookieSummary(pid);
  } catch (err) { toast(err.message, true); }
};

/* ---------------- 定时任务 ---------------- */
async function loadSchedules() {
  try {
    state.schedules = await api("/schedules");
    renderSchedules();
    setNavBadge("navSchedules", state.schedules.filter((s) => s.enabled).length);
  } catch (err) { toast(err.message, true); }
}

const WEEK_NAMES = ["", "一", "二", "三", "四", "五", "六", "日"];

function scheduleTargetLabel(s) {
  if (s.target_type === "all") return "全部环境";
  if (s.target_type === "group") {
    const names = s.target_ids.map((id) => state.groups.find((g) => g.id === id)?.name).filter(Boolean);
    return names.length ? `分组：${names.join("、")}` : "分组：已删除";
  }
  const names = s.target_ids.map((id) => state.profiles.find((p) => p.id === id)?.name).filter(Boolean);
  return names.length ? `${names.length} 个环境` : "环境：已删除";
}

const WARMUP_PRESET_LABELS = {
  social_global: "社媒轨迹",
  ecommerce_us: "电商轨迹",
  tech_creator: "极客轨迹",
};

function schedulePermBadgeHtml(s) {
  if (["launch", "stop", "hibernate", "proxy_check"].includes(s.action)) {
    return '<span class="ops-badge">系统调度</span>';
  }
  const p = s.permissions || {};
  if (p.publish) {
    return '<span class="ops-badge warn" title="已授权 Solo 高敏发布/提交无人值守权限">Solo 全权</span>';
  }
  if (p.interact) {
    return '<span class="ops-badge accent" title="允许点击与拟人输入，高敏发布自动拦截待审">交互 · 发帖拦截</span>';
  }
  return '<span class="ops-badge ok" title="仅限打开网页、滚动浏览与读取内容快照">只读安全</span>';
}

function renderSchedules() {
  const list = state.schedules || [];
  if ($("scheduleResultCount")) {
    const enCnt = list.filter((s) => s.enabled).length;
    $("scheduleResultCount").textContent = list.length ? `共 ${list.length} 条计划（启用 ${enCnt} 条）` : "暂无计划";
  }
  $("scheduleEmpty").style.display = list.length ? "none" : "block";
  $("scheduleRows").innerHTML = list.map((s) => {
    const cfg = s.task_config || {};
    const days = s.mode === "manual"
      ? "不自动定时"
      : (s.mode === "interval"
        ? "循环间隔"
        : (s.mode === "once"
          ? "单次定时"
          : (s.weekdays.length === 7
            ? "每天"
            : (JSON.stringify(s.weekdays.toSorted()) === "[1,2,3,4,5]" ? "周一至周五" : "周" + s.weekdays.map((d) => WEEK_NAMES[d]).join("、")))));

    let triggerMain = s.time_of_day || "09:00";
    if (s.mode === "manual") triggerMain = "手动按需";
    else if (s.mode === "interval") triggerMain = `每 ${s.interval_minutes} 分钟`;
    else if (s.mode === "multi_time") triggerMain = (cfg.run_times && cfg.run_times.length) ? cfg.run_times.join(", ") : s.time_of_day;
    else if (s.mode === "once") triggerMain = (cfg.run_at || "").replace("T", " ") || "单次";
    else if (cfg.jitter_minutes > 0) triggerMain = `${s.time_of_day} ±${cfg.jitter_minutes}m`;
    const tzBadge = (s.mode !== "interval" && s.mode !== "manual")
      ? (cfg.timezone_mode === "proxy" ? " · 跟随代理时区" : (cfg.timezone_mode === "custom" && cfg.timezone ? ` · ${cfg.timezone}` : ""))
      : "";
    const retryCfgBadge = Number(cfg.retry_max_attempts || 0) > 0
      ? ` · 失败重试 ${cfg.retry_max_attempts}次/${cfg.retry_delay_minutes || 5}m`
      : "";

    const awaitingCnt = Number(s.last_result?.awaiting_approval || 0);
    const resSummary = s.last_result?.summary ? ` · ${s.last_result.summary.slice(0, 26)}` : "";
    const retryPendingNote = s.enabled && s.retry_state && s.retry_state.next_at
      ? `等待重试 (${s.retry_state.attempts}/${s.retry_state.max_attempts})`
      : "";
    const result = s.running ? "执行中" : (retryPendingNote
      ? `${retryPendingNote}${resSummary}`
      : (s.last_result
        ? `成功 ${s.last_result.ok ?? 0}${s.last_result.failed ? ` · 失败 ${s.last_result.failed}` : ""}${awaitingCnt ? ` · 待审批 ${awaitingCnt}` : ""}${resSummary}`
        : "尚未执行"));

    const actMap = {
      ai_agent: { label: "AI 智能体", cls: "launch" },
      custom_flow: { label: "多步动作流", cls: "launch" },
      social_warmup: { label: "阶梯养号", cls: "warmup" },
      warmup: { label: "Cookie 预热", cls: "warmup" },
      launch: { label: "打开窗口", cls: "launch" },
      hibernate: { label: "智能休眠", cls: "" },
      stop: { label: "关闭窗口", cls: "" },
      proxy_check: { label: "代理巡检", cls: "" },
    };
    const actInfo = actMap[s.action] || { label: s.action, cls: "" };
    let detailSub = "";
    if (s.action === "ai_agent" && cfg.agent_prompt) {
      detailSub = cfg.agent_prompt.slice(0, 32);
    } else if (s.action === "custom_flow") {
      if (Array.isArray(cfg.steps) && cfg.steps.length) {
        detailSub = `${cfg.steps.length} 步动作流${cfg.ai_fallback ? " · AI 救场" : " · 0 Token"}`;
      } else if (Array.isArray(cfg.custom_urls) && cfg.custom_urls.length) {
        detailSub = `${cfg.custom_urls.length} 个网址 · 滑动 ${cfg.scroll_rounds ?? 2} 轮`;
      }
    } else if (s.action === "social_warmup") {
      detailSub = cfg.warmup_template_key ? `模版 ${cfg.warmup_template_key}` : "按窗口养号计划推进";
    } else if (s.action === "warmup") {
      detailSub = WARMUP_PRESET_LABELS[s.warmup_preset] || "社媒轨迹";
    } else if (cfg.post_action === "hibernate" && !["launch", "stop", "hibernate", "proxy_check"].includes(s.action)) {
      detailSub = "跑完自动休眠";
    }
    const subHtml = detailSub ? `<span class="proxy-detail" title="${esc(detailSub)}">${esc(detailSub)}</span>` : "";
    const tgt = s.action === "proxy_check" && s.target_type === "all" ? "全部代理节点" : scheduleTargetLabel(s);
    const nextRunLabel = s.mode === "manual"
      ? (s.enabled && s.next_run_at ? esc(fmtTime(s.next_run_at)) : "点击右侧运行")
      : (s.enabled && s.next_run_at ? esc(fmtTime(s.next_run_at)) : "已暂停");

    return `<tr>
      <td><div class="proxy-lines"><button type="button" class="group-name-btn" data-sch-edit="${s.id}" title="${esc(s.name)}">${esc(s.name)}</button><span class="proxy-detail" title="${esc(tgt)}">${esc(tgt)}</span></div></td>
      <td><div class="proxy-lines"><span class="sch-act-pill ${actInfo.cls}">${esc(actInfo.label)}</span>${subHtml}</div></td>
      <td>${schedulePermBadgeHtml(s)}</td>
      <td><div class="proxy-lines"><span class="mono">${esc(triggerMain)}</span><span class="proxy-detail">${esc(days + tzBadge + retryCfgBadge)}</span></div></td>
      <td><div class="proxy-lines"><span class="mono">${nextRunLabel}</span><span class="proxy-detail" title="${esc(result)}">${esc(result)}</span></div></td>
      <td><div class="action-cell" style="gap:7px">
        <label class="switch" title="${s.enabled ? "已启用" : "已暂停"}"><input type="checkbox" data-sch-toggle="${s.id}" data-version="${s.version}" ${s.enabled ? "checked" : ""}><span></span></label>
        <button class="btn small" type="button" data-sch-run="${s.id}" data-version="${s.version}">运行</button>
        <button class="icon-btn" type="button" data-sch-edit="${s.id}" aria-label="编辑">${icon("edit")}</button>
        <button class="icon-btn danger" type="button" data-sch-del="${s.id}" aria-label="删除">${icon("trash")}</button>
      </div></td>
    </tr>`;
  }).join("");
}

function isSocialPluginActive() {
  return (window.MOLTSKIN_EXTENSIONS || []).some((e) => e.id === "social");
}

let editingSchedule = null;
let editingScheduleVersion = null;
let editingScheduleOrigTrigger = null;
let flowStepsState = [];
let flowDryRunTraceMap = new Map();
let flowRecActive = false;
let flowRecPollTimer = null;

const FLOW_STEP_TYPE_OPTIONS = [
  { value: "navigate", label: "打开网址" },
  { value: "click", label: "点击按钮" },
  { value: "fill", label: "拟人输入" },
  { value: "wait", label: "等待加载" },
  { value: "press", label: "按下按键" },
  { value: "scroll", label: "拟人滑动" },
  { value: "extract", label: "提取文本" },
];

function legacyConfigToClientSteps(cfg = {}) {
  if (Array.isArray(cfg.steps) && cfg.steps.length) {
    return cfg.steps.map((s) => ({ ...s }));
  }
  const steps = [];
  const urls = Array.isArray(cfg.custom_urls)
    ? cfg.custom_urls
    : String(cfg.custom_urls || "").replace(/,/g, "\n").split("\n").map((s) => s.trim()).filter(Boolean);
  const dwell = Number(cfg.dwell_seconds ?? 2.5);
  const rounds = Number(cfg.scroll_rounds ?? 2);
  for (const u of urls) {
    steps.push({ type: "navigate", url: u, ...(dwell > 0 ? { wait_seconds: dwell } : {}) });
    if (rounds > 0) steps.push({ type: "scroll", rounds, delta_y: 520 });
  }
  if (cfg.fill_selector && cfg.fill_text) {
    steps.push({ type: "fill", selector: cfg.fill_selector, text: "", value: cfg.fill_text, clear: true });
  }
  if (cfg.click_selector) {
    steps.push({ type: "click", selector: cfg.click_selector, text: "" });
  }
  if (cfg.extract_selector) {
    steps.push({ type: "extract", selector: cfg.extract_selector });
  }
  return steps;
}

function populateFlowProfileSelector(preferredId = "") {
  const sel = $("scFlowProfileSel");
  if (!sel) return;
  const all = (state.profiles || []).toSorted((a, b) => {
    const aRun = a.status === "running" ? 0 : 1;
    const bRun = b.status === "running" ? 0 : 1;
    if (aRun !== bRun) return aRun - bRun;
    return profileSeq(a.id) - profileSeq(b.id);
  });
  if (!all.length) {
    sel.innerHTML = `<option value="">请先创建浏览器窗口</option>`;
    return;
  }
  const prevVal = preferredId || sel.value;
  sel.innerHTML = all.map((p) => {
    const tag = p.status === "running" ? "运行中" : "未打开";
    return `<option value="${esc(p.id)}">#${profileSeq(p.id)} ${esc(p.name)}（${tag}）</option>`;
  }).join("");
  if (prevVal && all.some((p) => p.id === prevVal)) {
    sel.value = prevVal;
  }
}

function setFlowDryRunBanner(text = "", kind = "") {
  const el = $("scFlowDryRunBanner");
  if (!el) return;
  if (!text) {
    el.hidden = true;
    el.textContent = "";
    el.className = "flow-dryrun-banner";
    return;
  }
  el.hidden = false;
  el.textContent = text;
  el.className = `flow-dryrun-banner${kind ? " is-" + kind : ""}`;
}

function formatStepTargetDisplay(step) {
  if (step.selector) return step.selector;
  if (step.text) return step.text;
  if (step.rx != null && step.ry != null) return `坐标(${Math.round(step.rx * 100)}%, ${Math.round(step.ry * 100)}%)`;
  return "";
}

function applyStepTargetInput(step, rawVal) {
  const v = String(rawVal || "").trim();
  if (!v) {
    step.selector = "";
    step.text = "";
    return;
  }
  if (/^text=/i.test(v)) {
    step.selector = "";
    step.text = v.slice(5).trim();
    return;
  }
  // Treat obvious CSS/shadow selectors as selector; plain visible button copy goes to `text`.
  const looksLikeCss = /^[#.\[]|>>>|\w+\[|:\w+|\s>\s/.test(v);
  if (looksLikeCss) {
    step.selector = v;
  } else {
    step.selector = "";
    step.text = v;
  }
}

function renderFlowSteps() {
  const box = $("scFlowStepsList");
  if (!box) return;
  if (!flowStepsState.length) {
    box.innerHTML = `<div class="flow-steps-empty">暂无步骤：可点上方「窗口录制」亲自操作一遍，或点「添加步骤」手动编排。</div>`;
    return;
  }
  box.innerHTML = flowStepsState.map((st, idx) => {
    const tr = flowDryRunTraceMap.get(idx + 1);
    let badgeHtml = `<span class="flow-step-idx">${idx + 1}</span>`;
    if (tr) {
      const iconMap = { ok: "✓", skipped: "⏭", ai_healed: "AI", awaiting_approval: "审", failed: "✕" };
      badgeHtml = `<span class="flow-trace-badge is-${esc(tr.status)}" title="${esc(tr.detail || "")}">${iconMap[tr.status] || (idx + 1)}</span>`;
    }
    const typeOpts = FLOW_STEP_TYPE_OPTIONS.map(
      (o) => `<option value="${o.value}"${st.type === o.value ? " selected" : ""}>${o.label}</option>`
    ).join("");
    let fieldsHtml = "";
    if (st.type === "navigate") {
      fieldsHtml = `
        <input class="input flow-in-main" data-flow-field="url" data-idx="${idx}" dir="ltr" spellcheck="false" placeholder="https:// 目标网页地址" value="${esc(st.url || "")}">
        <input class="input flow-in-num" data-flow-field="wait_seconds" data-idx="${idx}" type="number" min="0" max="30" step="0.5" placeholder="停留秒" title="打开后额外停留秒数（选填）" value="${st.wait_seconds ?? ""}">`;
    } else if (st.type === "click") {
      const targetStr = formatStepTargetDisplay(st);
      const subHint = st.selector && st.text ? `兜底文字：${st.text}` : "";
      fieldsHtml = `
        <input class="input flow-in-main" data-flow-field="target" data-idx="${idx}" placeholder="按钮文字（如 立即签到）或 CSS 选择器" title="${esc(subHint || targetStr)}" value="${esc(targetStr)}">
        <button type="button" class="btn small ghost flow-pick-btn" data-flow-pick="${idx}" title="去已打开的窗口里直接点一下目标按钮/图标">吸管</button>`;
    } else if (st.type === "fill") {
      const targetStr = formatStepTargetDisplay(st);
      fieldsHtml = `
        <input class="input flow-in-half" data-flow-field="target" data-idx="${idx}" placeholder="输入框文字或选择器" value="${esc(targetStr)}">
        <input class="input flow-in-half" data-flow-field="value" data-idx="${idx}" placeholder="要拟人输入的内容" value="${esc(st.value || "")}">
        <button type="button" class="btn small ghost flow-pick-btn" data-flow-pick="${idx}" title="去已打开的窗口里直接点一下输入框">吸管</button>`;
    } else if (st.type === "wait") {
      const targetStr = st.selector || st.text || "";
      fieldsHtml = `
        <input class="input flow-in-main" data-flow-field="target" data-idx="${idx}" placeholder="等待某文字/选择器出现（留空则按秒等）" value="${esc(targetStr)}">
        <input class="input flow-in-num" data-flow-field="seconds" data-idx="${idx}" type="number" min="0.5" max="60" step="0.5" placeholder="秒" title="等待秒数或超时秒数" value="${esc(st.seconds ?? st.timeout ?? 2)}">`;
    } else if (st.type === "press") {
      fieldsHtml = `
        <input class="input flow-in-main" data-flow-field="key" data-idx="${idx}" dir="ltr" placeholder="按键名（Enter / Escape / Tab）" value="${esc(st.key || "Enter")}">`;
    } else if (st.type === "scroll") {
      fieldsHtml = `
        <input class="input flow-in-num" data-flow-field="rounds" data-idx="${idx}" type="number" min="1" max="15" title="滑动轮数" value="${esc(st.rounds ?? 2)}">
        <span class="flow-unit">轮 · 距离</span>
        <input class="input flow-in-num" data-flow-field="delta_y" data-idx="${idx}" type="number" min="-3000" max="3000" step="100" title="每轮纵向像素（正数向下）" value="${esc(st.delta_y ?? 520)}">`;
    } else if (st.type === "extract") {
      fieldsHtml = `
        <input class="input flow-in-main" data-flow-field="selector" data-idx="${idx}" placeholder="要提取的选择器（留空提取页面摘要）" value="${esc(st.selector || "")}">`;
    }

    return `<div class="flow-step-row${tr ? " is-" + esc(tr.status) : ""}" data-step-idx="${idx}">
      ${badgeHtml}
      <select class="select flow-type-sel" data-flow-type="${idx}">${typeOpts}</select>
      <div class="flow-fields">${fieldsHtml}</div>
      <label class="flow-opt-chk" title="勾选后：该步若未找到元素将自动跳过，不中断后续步骤（适合关闭偶发弹窗）">
        <input type="checkbox" data-flow-opt="${idx}"${st.optional ? " checked" : ""}><span>跳过</span>
      </label>
      <div class="flow-row-ops">
        <button type="button" class="icon-btn" data-flow-move="${idx}:-1" title="上移"${idx === 0 ? " disabled" : ""}><svg class="i"><use href="#i-up"/></svg></button>
        <button type="button" class="icon-btn" data-flow-move="${idx}:1" title="下移"${idx === flowStepsState.length - 1 ? " disabled" : ""}><svg class="i"><use href="#i-down"/></svg></button>
        <button type="button" class="icon-btn danger" data-flow-del="${idx}" title="删除步骤"><svg class="i"><use href="#i-x"/></svg></button>
      </div>
    </div>`;
  }).join("");
}

function stopFlowRecPolling() {
  if (flowRecPollTimer) {
    clearInterval(flowRecPollTimer);
    flowRecPollTimer = null;
  }
}

function syncFlowRecUi(active, stepCount = 0) {
  flowRecActive = Boolean(active);
  const btn = $("scFlowRecordBtn");
  const txt = $("scFlowRecordBtnText");
  if (btn) btn.classList.toggle("recording", flowRecActive);
  if (txt) txt.textContent = flowRecActive ? `停止录制（已录 ${stepCount} 步）` : "窗口录制";
}

async function stopFlowRecordingIfActive({ silent = false } = {}) {
  stopFlowRecPolling();
  if (!flowRecActive) return;
  try {
    const res = await api("/schedules/flow/record/stop", { method: "POST" });
    if (Array.isArray(res?.steps) && res.steps.length) {
      flowStepsState = res.steps.map((s) => ({ ...s }));
      flowDryRunTraceMap.clear();
      renderFlowSteps();
      if (!silent) toast(`录制完成，已导入 ${flowStepsState.length} 个步骤`);
    } else if (!silent) {
      toast("录制已停止（未捕获到可保存步骤）");
    }
  } catch (err) {
    if (!silent) toast(err.message, true);
  } finally {
    syncFlowRecUi(false, 0);
  }
}

$("scFlowAddStepBtn")?.addEventListener("click", () => {
  if (flowStepsState.length >= 30) return toast("最多支持 30 个步骤", true);
  const next = flowStepsState.length === 0
    ? { type: "navigate", url: "" }
    : { type: "click", selector: "", text: "" };
  flowStepsState.push(next);
  flowDryRunTraceMap.clear();
  setFlowDryRunBanner("");
  renderFlowSteps();
});

$("scFlowRecordBtn")?.addEventListener("click", async () => {
  if (flowRecActive) {
    await stopFlowRecordingIfActive();
    return;
  }
  const pid = $("scFlowProfileSel")?.value || "";
  if (!pid) return toast("请先选择一个已打开的浏览器窗口", true);
  try {
    const res = await api("/schedules/flow/record/start", {
      method: "POST",
      body: JSON.stringify({ profile_id: pid }),
    });
    flowDryRunTraceMap.clear();
    setFlowDryRunBanner("");
    if (Array.isArray(res?.steps)) {
      flowStepsState = res.steps.map((s) => ({ ...s }));
      renderFlowSteps();
    }
    syncFlowRecUi(true, res?.step_count || flowStepsState.length);
    toast("已开始录制：请在目标浏览器窗口中正常点击与输入，完成后点「停止录制」");
    stopFlowRecPolling();
    flowRecPollTimer = setInterval(async () => {
      try {
        const st = await api("/schedules/flow/record/status");
        if (Array.isArray(st?.steps)) {
          flowStepsState = st.steps.map((s) => ({ ...s }));
          renderFlowSteps();
        }
        syncFlowRecUi(Boolean(st?.active), st?.step_count || flowStepsState.length);
        if (!st?.active) {
          stopFlowRecPolling();
          if (st?.last_error) toast(st.last_error, true);
        }
      } catch (_) {
        stopFlowRecPolling();
      }
    }, 550);
  } catch (err) {
    syncFlowRecUi(false, 0);
    toast(err.message, true);
  }
});

$("scFlowDryRunBtn")?.addEventListener("click", async () => {
  if (flowRecActive) await stopFlowRecordingIfActive({ silent: true });
  const pid = $("scFlowProfileSel")?.value || "";
  if (!pid) return toast("请先选择用于试跑的浏览器窗口", true);
  if (!flowStepsState.length) return toast("请先录制或添加至少 1 个步骤", true);
  const btn = $("scFlowDryRunBtn");
  btn.disabled = true;
  flowDryRunTraceMap.clear();
  renderFlowSteps();
  setFlowDryRunBanner("正在目标窗口逐步试跑，请稍候…", "running");
  try {
    const res = await api("/schedules/flow/dry-run", {
      method: "POST",
      body: JSON.stringify({
        profile_id: pid,
        steps: flowStepsState,
        ai_fallback: Boolean($("scFlowAiFallback")?.checked),
        permissions: {
          window_lifecycle: Boolean($("scPermLifecycle")?.checked),
          page_read: Boolean($("scPermRead")?.checked),
          interact: Boolean($("scPermInteract")?.checked),
          publish: Boolean($("scPermPublish")?.checked),
          respect_ip_guard: true,
        },
      }),
    });
    for (const item of res?.trace || []) {
      flowDryRunTraceMap.set(item.step, item);
    }
    renderFlowSteps();
    const kind = res?.status === "ok" ? "ok" : (res?.status === "awaiting_approval" ? "warn" : "err");
    setFlowDryRunBanner(`${res?.profile_name || pid} 试跑结果：${res?.summary || res?.error || res?.status}`, kind);
    toast(res?.summary || "试跑完成", res?.status === "failed");
  } catch (err) {
    setFlowDryRunBanner(`试跑失败：${err.message}`, "err");
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("scFlowStepsList")?.addEventListener("change", (e) => {
  const typeSel = e.target.closest("[data-flow-type]");
  if (typeSel) {
    const idx = Number(typeSel.dataset.flowType);
    const nextType = typeSel.value;
    const prevOpt = Boolean(flowStepsState[idx]?.optional);
    const defaults = {
      navigate: { type: "navigate", url: "" },
      click: { type: "click", selector: "", text: "" },
      fill: { type: "fill", selector: "", text: "", value: "", clear: true },
      wait: { type: "wait", seconds: 2, selector: "", text: "" },
      press: { type: "press", key: "Enter" },
      scroll: { type: "scroll", rounds: 2, delta_y: 520 },
      extract: { type: "extract", selector: "" },
    };
    flowStepsState[idx] = { ...(defaults[nextType] || { type: nextType }), ...(prevOpt ? { optional: true } : {}) };
    flowDryRunTraceMap.clear();
    renderFlowSteps();
    return;
  }
  const optChk = e.target.closest("[data-flow-opt]");
  if (optChk) {
    const idx = Number(optChk.dataset.flowOpt);
    if (flowStepsState[idx]) flowStepsState[idx].optional = Boolean(optChk.checked);
  }
});

$("scFlowStepsList")?.addEventListener("input", (e) => {
  const inp = e.target.closest("[data-flow-field]");
  if (!inp) return;
  const idx = Number(inp.dataset.idx);
  const field = inp.dataset.flowField;
  const step = flowStepsState[idx];
  if (!step) return;
  if (field === "target") {
    applyStepTargetInput(step, inp.value);
  } else if (["wait_seconds", "seconds", "rounds", "delta_y"].includes(field)) {
    const num = Number(inp.value);
    if (field === "seconds" && (step.selector || step.text)) {
      step.timeout = Number.isFinite(num) ? num : 10;
    } else if (inp.value === "") {
      delete step[field];
    } else if (Number.isFinite(num)) {
      step[field] = num;
    }
  } else {
    step[field] = inp.value;
  }
});

$("scFlowStepsList")?.addEventListener("click", async (e) => {
  const delBtn = e.target.closest("[data-flow-del]");
  if (delBtn) {
    flowStepsState.splice(Number(delBtn.dataset.flowDel), 1);
    flowDryRunTraceMap.clear();
    renderFlowSteps();
    return;
  }
  const moveBtn = e.target.closest("[data-flow-move]");
  if (moveBtn) {
    const [rawIdx, rawDelta] = moveBtn.dataset.flowMove.split(":");
    const idx = Number(rawIdx);
    const dst = idx + Number(rawDelta);
    if (dst >= 0 && dst < flowStepsState.length) {
      const [item] = flowStepsState.splice(idx, 1);
      flowStepsState.splice(dst, 0, item);
      flowDryRunTraceMap.clear();
      renderFlowSteps();
    }
    return;
  }
  const pickBtn = e.target.closest("[data-flow-pick]");
  if (pickBtn) {
    const idx = Number(pickBtn.dataset.flowPick);
    const pid = $("scFlowProfileSel")?.value || "";
    if (!pid) return toast("请先在上方选择一个已打开的浏览器窗口", true);
    pickBtn.disabled = true;
    const orig = pickBtn.textContent;
    pickBtn.textContent = "等待点选…";
    toast("请切换到目标浏览器窗口，左键点击想要拾取的按钮或输入框（按 Esc 取消）");
    try {
      const res = await api("/schedules/flow/pick-element", {
        method: "POST",
        body: JSON.stringify({ profile_id: pid, timeout: 30 }),
      });
      if (res?.picked) {
        const step = flowStepsState[idx];
        if (step) {
          step.selector = res.selector || "";
          step.text = res.text || "";
          step.label = res.label || res.text || res.selector || "";
          if (res.rx != null && res.ry != null) {
            step.rx = res.rx;
            step.ry = res.ry;
            if (!step.selector && !step.text) step.use_coord_fallback = true;
          }
          renderFlowSteps();
          toast(`已拾取：${step.label || "目标元素"}`);
        }
      } else if (res?.cancelled) {
        toast("已取消拾取");
      } else {
        toast("拾取超时，请重试", true);
      }
    } catch (err) {
      toast(err.message, true);
    } finally {
      pickBtn.disabled = false;
      pickBtn.textContent = orig;
    }
  }
});

$("scheduleMask")?.addEventListener("close", () => {
  stopFlowRecordingIfActive({ silent: true });
});

function formatScheduleOnceInput(rawRunAt, tzMode, customTz) {
  const trimmed = String(rawRunAt || "").trim();
  if (!trimmed) {
    const defOnce = new Date(Date.now() + 3600 * 1000);
    defOnce.setMinutes(defOnce.getMinutes() - defOnce.getTimezoneOffset());
    return defOnce.toISOString().slice(0, 16);
  }
  const iso = trimmed.replace(/^(\d{4}-\d{2}-\d{2})\s+/, "$1T");
  // Python's fromisoformat accepts hour-only offsets and offset seconds.
  // Parse the clock as UTC and apply the offset explicitly for display only.
  const zone = iso.match(/(?:Z|([+-])(\d{2})(?::?(\d{2}))?(?::?(\d{2}))?(?:[.,](\d+))?)$/i);
  if (!zone) return iso.slice(0, 16);
  const [, sign, hours = 0, minutes = 0, seconds = 0, fraction = ""] = zone;
  const offsetMs = (hours * 3600 + minutes * 60 + Number(seconds)) * 1000
    + Number(fraction.padEnd(3, "0").slice(0, 3));
  const clock = iso.slice(0, zone.index).replace(",", ".");
  const dt = new Date(Date.parse(clock + "Z") - (sign === "-" ? -offsetMs : offsetMs));
  if (Number.isNaN(dt.getTime())) {
    return iso.slice(0, 16);
  }
  if (tzMode === "custom" && customTz) {
    try {
      const parts = {};
      for (const p of new Intl.DateTimeFormat("en-CA", {
        timeZone: customTz,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
      }).formatToParts(dt)) {
        if (p.type !== "literal") parts[p.type] = p.value;
      }
      if (parts.year && parts.month && parts.day && parts.hour && parts.minute) {
        return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
      }
    } catch (_) {
      // Fall back to local representation if customTz is unrecognized.
    }
  }
  const localDt = new Date(dt.getTime() - dt.getTimezoneOffset() * 60000);
  return localDt.toISOString().slice(0, 16);
}
async function populateScheduleWarmupTemplates(selectedKey = "") {
  const sel = $("scSocialWarmupTpl");
  if (!sel) return;
  if (!isSocialPluginActive()) {
    sel.innerHTML = `<option value="tiktok_7d">TikTok 新号破冷启动（7 天）</option>`;
    return;
  }
  try {
    const d = await api("/social-ops/warmup");
    const pbs = d.playbooks || [];
    sel.innerHTML = `<option value="">优先沿用窗口已绑定的养号计划（未绑定则默认 TikTok 7 天）</option>` + pbs.map((tpl) =>
      `<option value="${esc(tpl.key)}">${esc(tpl.label)}（${tpl.total_days} 天${tpl.custom ? " · 自定义" : ""}）</option>`
    ).join("");
    sel.value = selectedKey || "";
  } catch (_) {
    sel.innerHTML = `<option value="tiktok_7d">TikTok 新号破冷启动（7 天）</option>`;
  }
}

function syncScheduleSocialPluginUi(allowLegacy = false) {
  const active = isSocialPluginActive();
  const swPreset = document.querySelector('[data-sch-preset="social_warmup"]');
  if (swPreset) swPreset.hidden = !active;
  const swOpt = document.querySelector('#scAction option[value="social_warmup"]');
  if (swOpt) {
    swOpt.hidden = !active && !allowLegacy;
    swOpt.disabled = !active && !allowLegacy;
  }
}

async function openScheduleModal(schedule = null) {
  editingSchedule = schedule && schedule.id ? schedule.id : null;
  editingScheduleVersion = schedule?.version ?? null;
  editingScheduleOrigTrigger = null;
  $("scheduleModalTitle").textContent = editingSchedule ? "编辑定制化定时任务" : "新建定制化定时任务";
  const act = schedule?.action || "ai_agent";
  syncScheduleSocialPluginUi(act === "social_warmup");
  const cfg = schedule?.task_config || {};
  const perms = schedule?.permissions || {
    window_lifecycle: true,
    page_read: true,
    interact: ["ai_agent", "custom_flow"].includes(act),
    publish: false,
  };

  $("scName").value = schedule?.name || "";
  $("scAction").value = act;
  if ($("scWarmupPreset")) $("scWarmupPreset").value = schedule?.warmup_preset || "social_global";
  $("scAgentPrompt").value = cfg.agent_prompt || "";
  flowStepsState = legacyConfigToClientSteps(cfg);
  flowDryRunTraceMap.clear();
  setFlowDryRunBanner("");
  if ($("scFlowAiFallback")) $("scFlowAiFallback").checked = Boolean(cfg.ai_fallback);
  const preferredFlowPid = Array.isArray(schedule?.target_ids) && schedule.target_type === "ids" ? (schedule.target_ids[0] || "") : "";
  populateFlowProfileSelector(preferredFlowPid);
  renderFlowSteps();

  $("scMode").value = schedule?.mode || "daily";
  $("scInterval").value = schedule?.interval_minutes || 60;
  $("scTime").value = schedule?.time_of_day || "09:00";
  $("scJitter").value = cfg.jitter_minutes ?? 0;
  $("scMultiTimes").value = Array.isArray(cfg.run_times) && cfg.run_times.length ? cfg.run_times.join(", ") : "09:00, 15:00, 21:00";
  const effTzMode = cfg.timezone_mode || "local";
  const savedTz = cfg.timezone || "America/Los_Angeles";
  if ($("scTimezoneMode")) $("scTimezoneMode").value = effTzMode;
  if ($("scCustomTz")) {
    if (![...$("scCustomTz").options].some((o) => o.value === savedTz)) {
      const opt = document.createElement("option");
      opt.value = savedTz;
      opt.textContent = savedTz;
      $("scCustomTz").appendChild(opt);
    }
    $("scCustomTz").value = savedTz;
  }
  if ($("scOnceAt")) {
    $("scOnceAt").value = formatScheduleOnceInput(cfg.run_at, effTzMode, savedTz);
  }
  if (editingSchedule) {
    editingScheduleOrigTrigger = {
      mode: schedule?.mode || "daily",
      hasSavedRunAt: Boolean(String(cfg.run_at || "").trim()),
      displayedOnceAt: $("scOnceAt") ? $("scOnceAt").value : "",
      timezoneMode: $("scTimezoneMode") ? $("scTimezoneMode").value : effTzMode,
      timezone: effTzMode === "custom" ? ($("scCustomTz") ? $("scCustomTz").value : savedTz) : "",
    };
  }

  const days = new Set(schedule?.weekdays || [1, 2, 3, 4, 5, 6, 7]);
  $("scWeekdays").querySelectorAll("input").forEach((el) => { el.checked = days.has(Number(el.value)); });

  $("scTarget").value = schedule?.target_type || "all";
  $("scStaggerSec").value = cfg.stagger_seconds ?? 3;
  if ($("scRetryMax")) $("scRetryMax").value = cfg.retry_max_attempts ?? 0;
  if ($("scRetryDelay")) $("scRetryDelay").value = cfg.retry_delay_minutes ?? 5;
  syncScheduleRetryFields();
  renderScheduleTarget(schedule?.target_type || "all", schedule?.target_ids || []);

  $("scPermLifecycle").checked = perms.window_lifecycle !== false;
  $("scPermRead").checked = perms.page_read !== false;
  $("scPermInteract").checked = Boolean(perms.interact);
  $("scPermPublish").checked = Boolean(perms.publish);
  $("scPostAction").value = cfg.post_action || (["launch", "stop", "hibernate", "proxy_check"].includes(act) ? "keep" : "hibernate");
  $("scWebhookUrl").value = cfg.webhook_url || "";

  await populateScheduleWarmupTemplates(cfg.warmup_template_key || "");
  toggleScheduleMode();
  openModal("scheduleMask");
}

function renderScheduleTarget(type, selected = []) {
  const wrap = $("scTargetWrap");
  const grid = $("scTargetChecks");
  if (!wrap || !grid) return;
  if (type === "all") {
    wrap.style.display = "none";
    grid.replaceChildren();
    return;
  }
  wrap.style.display = "";
  const selSet = new Set(selected || []);
  if (type === "group") {
    $("scTargetLabel").textContent = "勾选生效分组（可多选）";
    grid.innerHTML = state.groups.length
      ? state.groups.map((g) => `<label class="pool-check-item">
          <input type="checkbox" name="scTargetCheck" value="${esc(g.id)}"${selSet.has(g.id) ? " checked" : ""}>
          <span>${esc(g.name)}</span>
        </label>`).join("")
      : '<div class="muted" style="font-size:12px">暂无分组</div>';
  } else {
    $("scTargetLabel").textContent = "勾选目标浏览器窗口（可多选）";
    const sorted = (state.profiles || []).toSorted((a, b) => profileSeq(a.id) - profileSeq(b.id));
    grid.innerHTML = sorted.length
      ? sorted.map((p) => `<label class="pool-check-item">
          <input type="checkbox" name="scTargetCheck" value="${esc(p.id)}"${selSet.has(p.id) ? " checked" : ""}>
          <span>#${profileSeq(p.id)} ${esc(p.name)}</span>
        </label>`).join("")
      : '<div class="muted" style="font-size:12px">暂无浏览器窗口</div>';
  }
}

function syncScheduleRetryFields() {
  const maxEl = $("scRetryMax");
  const delayEl = $("scRetryDelay");
  if (!maxEl || !delayEl) return;
  const enabled = Number(maxEl.value || 0) > 0;
  delayEl.disabled = !enabled;
}
$("scRetryMax")?.addEventListener("input", syncScheduleRetryFields);
$("scRetryMax")?.addEventListener("change", syncScheduleRetryFields);

$("scTarget").addEventListener("change", (e) => renderScheduleTarget(e.target.value, []));
$("scTargetAllBtn")?.addEventListener("click", () => {
  document.querySelectorAll('input[name="scTargetCheck"]').forEach((el) => { el.checked = true; });
});
$("scTargetClearBtn")?.addEventListener("click", () => {
  document.querySelectorAll('input[name="scTargetCheck"]').forEach((el) => { el.checked = false; });
});
$("scPermPublish")?.addEventListener("change", () => {
  if ($("scPermPublish").checked) $("scPermInteract").checked = true;
});

function toggleScheduleMode() {
  const mode = $("scMode").value;
  const act = $("scAction").value;
  $("scTimeWrap").style.display = mode === "daily" ? "" : "none";
  $("scMultiTimeWrap").style.display = mode === "multi_time" ? "" : "none";
  $("scIntervalWrap").style.display = mode === "interval" ? "" : "none";
  $("scOnceWrap").style.display = mode === "once" ? "" : "none";
  $("scWeekWrap").style.display = (mode === "daily" || mode === "multi_time") ? "" : "none";
  const showTz = mode !== "interval" && mode !== "manual";
  const tzMode = $("scTimezoneMode")?.value || "local";
  if ($("scTzModeWrap")) $("scTzModeWrap").style.display = showTz ? "" : "none";
  if ($("scCustomTzWrap")) $("scCustomTzWrap").style.display = (showTz && tzMode === "custom") ? "" : "none";

  $("scAgentWrap").style.display = act === "ai_agent" ? "" : "none";
  $("scFlowWrap").style.display = act === "custom_flow" ? "" : "none";
  $("scSocialWarmupWrap").style.display = act === "social_warmup" ? "" : "none";
  if ($("scWarmupWrap")) $("scWarmupWrap").style.display = act === "warmup" ? "" : "none";

  const isSimpleSys = ["launch", "stop", "hibernate", "proxy_check"].includes(act);
  if ($("scPermSection")) $("scPermSection").style.display = isSimpleSys ? "none" : "";
  if ($("scPostActionWrap")) $("scPostActionWrap").style.display = isSimpleSys ? "none" : "";
}
$("scMode").addEventListener("change", toggleScheduleMode);
$("scTimezoneMode")?.addEventListener("change", toggleScheduleMode);
$("scAction").addEventListener("change", () => {
  const act = $("scAction").value;
  if (["ai_agent", "custom_flow"].includes(act)) $("scPermInteract").checked = true;
  toggleScheduleMode();
});

if ($("schedulePresets")) {
  $("schedulePresets").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-sch-preset]");
    if (!btn) return;
    const key = btn.dataset.schPreset;
    const firstGrp = state.groups?.[0]?.id ? [state.groups[0].id] : [];
    const presets = {
      ai_patrol: {
        name: "每日 AI 智能体消息与通知巡检",
        action: "ai_agent",
        mode: "daily",
        time_of_day: "10:00",
        weekdays: [1, 2, 3, 4, 5, 6, 7],
        target_type: firstGrp.length ? "group" : "all",
        target_ids: firstGrp,
        task_config: {
          agent_prompt: "打开当前窗口的主页与通知页，检查是否有未读私信、客户评论或异常安全提示，并用简短要点总结。",
          jitter_minutes: 10,
          post_action: "hibernate",
        },
        permissions: { window_lifecycle: true, page_read: true, interact: false, publish: false },
      },
      custom_flow: {
        name: "每日多步网页签到动作流",
        action: "custom_flow",
        mode: "daily",
        time_of_day: "09:30",
        weekdays: [1, 2, 3, 4, 5, 6, 7],
        target_type: firstGrp.length ? "group" : "all",
        target_ids: firstGrp,
        task_config: {
          steps: [
            { type: "navigate", url: "https://example.com/", wait_seconds: 2 },
            { type: "click", text: "立即签到" },
            { type: "scroll", rounds: 2, delta_y: 520 },
          ],
          ai_fallback: true,
          jitter_minutes: 10,
          post_action: "hibernate",
        },
        permissions: { window_lifecycle: true, page_read: true, interact: true, publish: false },
      },
      social_warmup: {
        name: "每日社媒阶梯模版自动养号",
        action: "social_warmup",
        mode: "daily",
        time_of_day: "11:00",
        weekdays: [1, 2, 3, 4, 5, 6, 7],
        target_type: firstGrp.length ? "group" : "all",
        target_ids: firstGrp,
        task_config: { jitter_minutes: 15, post_action: "hibernate", stagger_seconds: 5 },
        permissions: { window_lifecycle: true, page_read: true, interact: false, publish: false },
      },
      morning_launch: {
        name: "工作日早间错峰批量开窗",
        action: "launch",
        mode: "daily",
        time_of_day: "09:00",
        weekdays: [1, 2, 3, 4, 5],
        target_type: firstGrp.length ? "group" : "all",
        target_ids: firstGrp,
        task_config: { stagger_seconds: 5, post_action: "keep" },
      },
      night_hibernate: {
        name: "夜间自动保存标签并休眠释放内存",
        action: "hibernate",
        mode: "daily",
        time_of_day: "23:30",
        weekdays: [1, 2, 3, 4, 5, 6, 7],
        target_type: "all",
        target_ids: [],
      },
      proxy_patrol: {
        name: "每小时代理池连通性与出口 IP 巡检",
        action: "proxy_check",
        mode: "interval",
        interval_minutes: 60,
        time_of_day: "09:00",
        weekdays: [1, 2, 3, 4, 5, 6, 7],
        target_type: "all",
        target_ids: [],
      },
    };
    if (key === "social_warmup" && !isSocialPluginActive()) {
      return toast("请先在「扩展中心 → 工作台插件」启用社媒运营工作台", true);
    }
    if (presets[key]) openScheduleModal(presets[key]);
  });
}
syncScheduleSocialPluginUi(false);

$("newScheduleBtn").onclick = () => openScheduleModal();
$("emptyScheduleAdd").onclick = () => openScheduleModal();
$("refreshSchedules").onclick = () => loadSchedules();

$("saveSchedule").onclick = async () => {
  if (flowRecActive) await stopFlowRecordingIfActive({ silent: true });
  const name = $("scName").value.trim();
  if (!name) return toast("请填写任务名称", true);
  const mode = $("scMode").value;
  const action = $("scAction").value;
  if (action === "custom_flow" && !flowStepsState.length) {
    return toast("请先录制或添加至少 1 个动作步骤", true);
  }
  const weekdays = [...$("scWeekdays").querySelectorAll("input")]
    .filter((el) => el.checked)
    .map((el) => Number(el.value));
  if ((mode === "daily" || mode === "multi_time") && !weekdays.length) {
    return toast("请至少勾选一天生效星期", true);
  }
  const targetType = $("scTarget").value;
  const targetIds = targetType === "all"
    ? []
    : [...document.querySelectorAll('input[name="scTargetCheck"]:checked')].map((o) => o.value).filter(Boolean);
  if (targetType !== "all" && !targetIds.length) {
    return toast("请至少勾选 1 个目标分组或窗口", true);
  }

  const effTzMode = $("scTimezoneMode")?.value || "local";
  const effCustomTz = effTzMode === "custom" ? ($("scCustomTz")?.value || "") : "";
  const onceVal = $("scOnceAt")?.value || "";
  const orig = editingScheduleOrigTrigger;
  // Clearing an unchanged, hidden custom zone would reset per-profile run history.
  const includeTimezone = !orig || effTzMode !== orig.timezoneMode || effCustomTz !== orig.timezone;
  const includeRunAt = !orig || (mode === "once" && (
    orig.mode !== "once" || !orig.hasSavedRunAt || includeTimezone || onceVal !== orig.displayedOnceAt
  ));

  const payload = {
    name,
    action,
    warmup_preset: $("scWarmupPreset") ? $("scWarmupPreset").value : "social_global",
    mode,
    interval_minutes: Number($("scInterval").value) || 60,
    time_of_day: $("scTime").value || "09:00",
    weekdays: weekdays.length ? weekdays : [1, 2, 3, 4, 5, 6, 7],
    target_type: targetType,
    target_ids: targetIds,
    task_config: {
      ...(includeRunAt ? { run_at: onceVal } : {}),
      run_times: $("scMultiTimes")?.value || "",
      ...(includeTimezone ? { timezone_mode: effTzMode, timezone: effCustomTz } : {}),
      jitter_minutes: Number($("scJitter")?.value || 0),
      retry_max_attempts: Number($("scRetryMax")?.value || 0),
      retry_delay_minutes: Number($("scRetryDelay")?.value || 5),
      stagger_seconds: Number($("scStaggerSec")?.value ?? 3),
      post_action: $("scPostAction")?.value || "hibernate",
      webhook_url: $("scWebhookUrl")?.value.trim() || "",
      agent_prompt: $("scAgentPrompt")?.value.trim() || "",
      warmup_template_key: $("scSocialWarmupTpl")?.value || "",
      steps: action === "custom_flow" ? flowStepsState : [],
      ai_fallback: action === "custom_flow" ? Boolean($("scFlowAiFallback")?.checked) : false,
      custom_urls: [],
    },
    permissions: {
      window_lifecycle: Boolean($("scPermLifecycle")?.checked),
      page_read: Boolean($("scPermRead")?.checked),
      interact: Boolean($("scPermInteract")?.checked),
      publish: Boolean($("scPermPublish")?.checked),
      respect_ip_guard: true,
    },
  };

  const btn = $("saveSchedule");
  btn.disabled = true;
  try {
    if (editingSchedule) {
      payload.version = editingScheduleVersion;
      await api(`/schedules/${editingSchedule}`, { method: "PATCH", body: JSON.stringify(payload) });
    } else {
      await api("/schedules", { method: "POST", body: JSON.stringify(payload) });
    }
    toast("定时任务已保存");
    closeModal("scheduleMask");
    await loadSchedules();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
};

$("scheduleRows").addEventListener("change", async (e) => {
  const toggle = e.target.closest("[data-sch-toggle]");
  if (!toggle) return;
  try {
    await api(`/schedules/${toggle.dataset.schToggle}`, {
      method: "PATCH",
      body: JSON.stringify({ enabled: toggle.checked, version: Number(toggle.dataset.version) }),
    });
    await loadSchedules();
  } catch (err) {
    toast(err.message, true);
    toggle.checked = !toggle.checked;
  }
});

$("scheduleRows").addEventListener("click", async (e) => {
  const run = e.target.closest("[data-sch-run]");
  const edit = e.target.closest("[data-sch-edit]");
  const del = e.target.closest("[data-sch-del]");
  if (run) {
    run.disabled = true;
    run.textContent = "执行中…";
    try {
      const result = await api(`/schedules/${run.dataset.schRun}/run?version=${run.dataset.version}`, { method: "POST" });
      const awaiting = Number(result.awaiting_approval || 0);
      toast(result.reason === "profile_busy" ? result.summary : `成功 ${result.ok}${result.failed ? `，失败 ${result.failed}` : ""}${awaiting ? `，待审批 ${awaiting}` : ""}${result.skipped ? `，跳过 ${result.skipped}` : ""}`, result.failed > 0);
    } catch (err) {
      toast(err.message, true);
    }
    await loadSchedules();
    await refresh();
    return;
  }
  if (edit) {
    const schedule = state.schedules.find((s) => s.id === edit.dataset.schEdit);
    if (schedule) openScheduleModal(schedule);
    return;
  }
  if (del) {
    const schedule = state.schedules.find((s) => s.id === del.dataset.schDel);
    const ok = await askConfirm({
      title: "删除定时任务",
      text: `删除「<b>${esc(schedule?.name || "")}</b>」？`,
      okText: "删除", danger: true,
    });
    if (!ok) return;
    try {
      await api(`/schedules/${schedule.id}?version=${schedule.version}`, { method: "DELETE" });
      toast("已删除");
      await loadSchedules();
    } catch (err) { toast(err.message, true); }
  }
});

window.openScheduleModal = openScheduleModal;
window.runSavedFlowOnProfiles = async (profileIds) => {
  const ids = Array.isArray(profileIds) ? profileIds.filter(Boolean) : [];
  if (!ids.length) return;
  try {
    if (!state.schedules || !state.schedules.length) {
      state.schedules = await api("/schedules");
    }
  } catch (err) {
    return toast(err.message, true);
  }
  const flows = (state.schedules || []).filter((s) => s.action === "custom_flow");
  if (!flows.length) {
    toast("还没有已保存的多步动作流，先创建一个吧");
    return openScheduleModal({
      name: "批量多步网页动作流",
      action: "custom_flow",
      mode: "manual",
      target_type: "ids",
      target_ids: ids,
      task_config: { steps: [{ type: "navigate", url: "" }], ai_fallback: false, post_action: "hibernate" },
      permissions: { window_lifecycle: true, page_read: true, interact: true, publish: false },
    });
  }
  const picked = await askChoose({
    title: `为选中的 ${ids.length} 个窗口批量运行动作流`,
    label: "选择已保存的多步动作流（RPA）",
    options: flows.map((f) => ({
      value: f.id,
      label: `${f.name}（${(f.task_config?.steps || []).length || (f.task_config?.custom_urls || []).length} 步）`,
    })),
  });
  if (!picked || !picked.value) return;
  const targetSch = flows.find((f) => f.id === picked.value);
  if (!targetSch) return;
  toast(`正在为 ${ids.length} 个窗口执行「${targetSch.name}」…`);
  try {
    const res = await api(`/schedules/${targetSch.id}/run?version=${targetSch.version}`, {
      method: "POST",
      body: JSON.stringify({ profile_ids: ids }),
    });
    const awaiting = Number(res.awaiting_approval || 0);
    toast(
      `动作流执行完毕：成功 ${res.ok ?? 0}${res.failed ? `，失败 ${res.failed}` : ""}${awaiting ? `，待审批 ${awaiting}` : ""}`,
      (res.failed || 0) > 0,
    );
    await loadSchedules();
    await refresh();
  } catch (err) {
    toast(err.message, true);
  }
};

