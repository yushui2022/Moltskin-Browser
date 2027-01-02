/* ---------------- 日志 ---------------- */
const LOG_TOOL_LABELS = {
  snapshot_page: "页面快照",
  navigate_page: "打开网页",
  list_profiles: "读取窗口列表",
  launch_profile: "启动窗口",
  stop_profile: "关闭窗口",
  click_element: "点击元素",
  fill_input: "填写表单",
  arrange_windows: "排列窗口",
  check_proxies: "检测代理",
  dry_run_flow: "单窗试跑动作流",
  create_recurring_schedule: "创建定时任务",
  manage_schedule: "管理定时任务",
};
const LOG_LAYOUT_LABELS = {
  grid: "网格平铺",
  cascade: "层叠排列",
  horizontal: "横向平铺",
  vertical: "纵向平铺",
};
const LOG_SCHEDULE_ACTION_LABELS = {
  custom_flow: "多步动作流",
  ai_agent: "AI 智能体",
  social_warmup: "阶梯养号",
  warmup: "Cookie 预热",
  launch: "批量开窗",
  hibernate: "智能休眠",
  stop: "关闭窗口",
  proxy_check: "代理巡检",
  trash: "移入回收站",
  restore: "恢复环境",
  delete: "永久删除",
  proxy: "分配代理",
};
const LOG_MODE_LABELS = {
  pool: "代理池分配",
  manual: "手动按需",
  daily: "每天定时",
  multi_time: "多时段",
  interval: "固定间隔",
  once: "单次执行",
};
const LOG_REASON_LABELS = {
  idle_timeout: "空闲超时",
  manual: "手动触发",
  capacity: "满额换出",
  pool_full: "满额换出",
  eviction: "满额换出",
  quota: "达到上限",
  schedule: "定时休眠",
  shutdown: "退出清理",
};
const LOG_STATUS_LABELS = {
  ok: "正常",
  failed: "失败",
  slow: "偏慢",
  timeout: "超时",
  error: "错误",
  skipped: "已跳过",
};
const LOG_AUTOFILL_FIELD_LABELS = {
  username: "用户名",
  password: "密码",
  otp: "验证码",
  totp: "验证码",
  email: "邮箱",
};
const LOG_TASK_TYPE_LABELS = {
  post: "定时发帖",
  warmup: "阶梯养号",
  dm: "社媒私信",
  comment: "评论互动",
};
const LOG_SOURCE_LABELS = {
  account_oauth_bundle: "OAuth 账号包",
  csv: "CSV 表格",
  xlsx: "Excel 表格",
  json: "JSON 导入",
};
const LOG_FIELD_LABELS = {
  status: "状态",
  source: "来源",
  reason: "原因",
  tabs_saved: "保存标签页",
  created: "新增",
  updated: "更新",
  deleted: "删除",
  proxies_created: "新建代理",
  proxies_reused: "复用代理",
  groups_created: "新建分组",
  provider_id: "平台",
  task_type: "任务类型",
  exit_ip: "出口 IP",
  country: "地区",
  latency_ms: "延迟",
  version: "版本",
  group: "分组",
  platform: "平台",
};
const LOG_SKIP_EXTRA_KEYS = new Set([
  "profile_id", "account_id", "task_id", "evidence", "swapped_out",
  "skipped_duplicates", "level", "message", "auto", "filled", "fields", "enabled",
]);

function _parseLogDetail(rawDetail) {
  if (!rawDetail) return null;
  try {
    const parsed = JSON.parse(rawDetail);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch (_) {
    return null;
  }
}

function resolveLogTarget(targetId, parsed = null) {
  if (!targetId) return '<span class="log-target-id">—</span>';
  const prof = (state.profiles || []).find((p) => p.id === targetId);
  if (prof) {
    return `<span class="log-target" title="${esc(targetId)}"><span class="log-target-name">${esc(prof.name)}</span></span>`;
  }
  if (targetId === "pf_default_personal") {
    return `<span class="log-target" title="${esc(targetId)}"><span class="log-target-name">个人浏览器</span></span>`;
  }
  const px = (state.proxies || []).find((p) => p.id === targetId);
  if (px) {
    return `<span class="log-target" title="${esc(targetId)}"><span class="log-target-name">${esc(px.name || px.host)}</span></span>`;
  }
  const grp = (state.groups || []).find((g) => g.id === targetId);
  if (grp) {
    return `<span class="log-target" title="${esc(targetId)}"><span class="log-target-name">${esc(grp.name)}</span></span>`;
  }
  const sch = (state.schedules || []).find((s) => s.id === targetId);
  if (sch) {
    return `<span class="log-target" title="${esc(targetId)}"><span class="log-target-name">${esc(sch.name)}</span></span>`;
  }
  const hintName = parsed && (parsed.schedule_name || parsed.profile_name || parsed.name);
  if (hintName && (targetId.startsWith("sch_") || targetId.startsWith("pf_") || targetId.startsWith("px_"))) {
    return `<span class="log-target" title="${esc(targetId)}"><span class="log-target-name">${esc(hintName)}</span></span>`;
  }
  if (targetId.startsWith("vt_")) {
    return `<span class="log-target" title="${esc(targetId)}"><span class="log-target-id">凭证 #${esc(targetId.slice(3, 9))}</span></span>`;
  }
  return `<span class="log-target-id" title="${esc(targetId)}">${esc(targetId)}</span>`;
}

function logActionMeta(action, parsed) {
  const act = String(action || "");
  const isErr = Boolean(
    (parsed && (parsed.ok === false || Number(parsed.failed || 0) > 0 || parsed.error || parsed.status === "failed" || parsed.level === "error"))
    || /(crashed|error|fail)/i.test(act)
  );
  if (isErr) return { icon: "x", cls: "is-err" };
  if (/(delete|purge|trash|cleaned|remove|clear)/i.test(act)) return { icon: "trash", cls: "" };
  if (/schedule\.run/i.test(act)) return { icon: "bolt", cls: "" };
  if (/schedule\./i.test(act)) return { icon: "clock", cls: "" };
  if (/(hibernate)/i.test(act)) return { icon: "clock", cls: "" };
  if (/(stop|reap|pause)/i.test(act)) return { icon: "stop-o", cls: "" };
  if (/(launch|start|open|resumed)/i.test(act)) return { icon: "play-o", cls: "" };
  if (/(restore|reset)/i.test(act)) return { icon: "undo", cls: "" };
  if (/(import|backup)/i.test(act)) return { icon: "import", cls: "" };
  if (/(export)/i.test(act)) return { icon: "export", cls: "" };
  if (/(cookie)/i.test(act)) return { icon: "cookie", cls: "" };
  if (/(proxy)/i.test(act)) return { icon: "globe", cls: "" };
  if (/(vault|autofill|otp|oauth)/i.test(act)) return { icon: "key", cls: "" };
  if (/(agent)/i.test(act)) return { icon: "spark", cls: "" };
  if (/(plugin|extension)/i.test(act)) return { icon: "puzzle", cls: "" };
  if (/(social|calendar)/i.test(act)) return { icon: "calendar", cls: "" };
  if (/(sync)/i.test(act)) return { icon: "refresh", cls: "" };
  if (/(window|arrange|synchronizer)/i.test(act)) return { icon: "window", cls: "" };
  if (/(create|duplicate|install|enroll)/i.test(act)) return { icon: "plus", cls: "" };
  if (/(update|config|assign|align|reorder|toggle|batch)/i.test(act)) return { icon: "sliders", cls: "" };
  if (/(guard|security|selftest)/i.test(act)) return { icon: "shield", cls: "" };
  return { icon: "log", cls: "" };
}

function _chipIco(name) {
  return `<svg class="i" aria-hidden="true"><use href="#i-${name}"/></svg>`;
}

function formatLogDetailChips(rawDetail, targetId = "") {
  if (!rawDetail) return '<span class="log-target-id">—</span>';
  const parsed = _parseLogDetail(rawDetail);
  if (!parsed) {
    return `<div class="log-detail-wrap"><span class="log-detail-main" title="${esc(rawDetail)}">${esc(rawDetail)}</span></div>`;
  }

  const chips = [];
  let summaryText = "";

  // Result / numeric outcome chips (suppress noisy zero counters)
  if (typeof parsed.ok === "boolean") {
    chips.push(`<span class="log-chip ${parsed.ok ? "ok" : "err"}">${_chipIco(parsed.ok ? "check" : "x")}${parsed.ok ? "成功" : "失败"}</span>`);
  } else if (typeof parsed.ok === "number" || typeof parsed.failed === "number") {
    const okN = Number(parsed.ok || 0);
    const failN = Number(parsed.failed || 0);
    const waitN = Number(parsed.awaiting_approval || 0);
    const skipN = Number(parsed.skipped || 0);
    if (okN > 0 && failN === 0) chips.push(`<span class="log-chip ok">${_chipIco("check")}成功 ${okN}</span>`);
    else if (okN > 0) chips.push(`<span class="log-chip">成功 ${okN}</span>`);
    if (failN > 0) chips.push(`<span class="log-chip err">${_chipIco("x")}失败 ${failN}</span>`);
    if (waitN > 0) chips.push(`<span class="log-chip warn">${_chipIco("clock")}待审批 ${waitN}</span>`);
    if (skipN > 0) chips.push(`<span class="log-chip">跳过 ${skipN}</span>`);
  }

  if (parsed.status) {
    const stKey = String(parsed.status).toLowerCase();
    const stCls = stKey === "ok" ? "ok" : (stKey === "slow" ? "warn" : (stKey === "failed" || stKey === "error" || stKey === "timeout" ? "err" : ""));
    const stIco = stCls === "ok" ? _chipIco("check") : (stCls === "err" ? _chipIco("x") : (stCls === "warn" ? _chipIco("clock") : ""));
    chips.push(`<span class="log-chip ${stCls}">${stIco}${esc(LOG_STATUS_LABELS[stKey] || parsed.status)}</span>`);
  }
  if (parsed.level) {
    const lv = String(parsed.level).toLowerCase();
    if (lv === "error") chips.push(`<span class="log-chip err">${_chipIco("x")}异常</span>`);
    else if (lv === "warn" || lv === "warning") chips.push(`<span class="log-chip warn">${_chipIco("info")}预警</span>`);
  }
  if (typeof parsed.enabled === "boolean") {
    chips.push(`<span class="log-chip ${parsed.enabled ? "ok" : ""}">${parsed.enabled ? _chipIco("check") : ""}${parsed.enabled ? "已启用" : "已停用"}</span>`);
  }
  if (parsed.action && LOG_SCHEDULE_ACTION_LABELS[parsed.action]) {
    chips.push(`<span class="log-chip strong">${esc(LOG_SCHEDULE_ACTION_LABELS[parsed.action])}</span>`);
  }
  if (parsed.mode) {
    chips.push(`<span class="log-chip">${esc(LOG_MODE_LABELS[parsed.mode] || parsed.mode)}</span>`);
  }
  if (parsed.reason) {
    const rVal = LOG_REASON_LABELS[parsed.reason] || parsed.reason;
    chips.push(`<span class="log-chip">原因 · ${esc(rVal)}</span>`);
  }
  if (parsed.tool) {
    const tl = LOG_TOOL_LABELS[parsed.tool] || parsed.tool;
    chips.push(`<span class="log-chip strong" title="${esc(parsed.tool)}">${esc(tl)}</span>`);
  }
  if (parsed.layout) {
    chips.push(`<span class="log-chip">${esc(LOG_LAYOUT_LABELS[parsed.layout] || parsed.layout)}</span>`);
  }
  if (Array.isArray(parsed.filled) && parsed.filled.length) {
    const names = parsed.filled.map((f) => LOG_AUTOFILL_FIELD_LABELS[f] || f).join(" / ");
    chips.push(`<span class="log-chip">${parsed.auto ? "自动填充" : "填充"} · ${esc(names)}</span>`);
  }
  if (Array.isArray(parsed.fields) && parsed.fields.length) {
    chips.push(`<span class="log-chip" title="${esc(parsed.fields.join(", "))}">更新 ${parsed.fields.length} 项配置</span>`);
  }
  if (typeof parsed.delete_data === "boolean") {
    chips.push(`<span class="log-chip">${parsed.delete_data ? "含本地数据" : "保留数据目录"}</span>`);
  }
  if (parsed.count != null) {
    chips.push(`<span class="log-chip">${esc(parsed.count)} 项</span>`);
  }
  if (parsed.proxy_id) {
    const px = (state.proxies || []).find((p) => p.id === parsed.proxy_id);
    chips.push(`<span class="log-chip">${esc(px ? (px.name || px.host) : `#${String(parsed.proxy_id).slice(3, 9)}`)}</span>`);
  }
  if (parsed.session_id) {
    chips.push(`<span class="log-chip mono" title="${esc(parsed.session_id)}">会话 #${esc(String(parsed.session_id).slice(3, 9))}</span>`);
  }
  if (parsed.error) {
    chips.push(`<span class="log-chip err" title="${esc(parsed.error)}">${_chipIco("x")}${esc(String(parsed.error).slice(0, 80))}</span>`);
  }

  // Primary summary text (avoid duplicating target name already resolved in 对象 column)
  if (parsed.summary) {
    summaryText = String(parsed.summary).trim();
  } else if (parsed.title && parsed.message) {
    summaryText = `${String(parsed.title).trim()} · ${String(parsed.message).trim()}`;
  } else if (parsed.title) {
    summaryText = String(parsed.title).trim();
  } else if (parsed.message) {
    summaryText = String(parsed.message).trim();
  } else if (parsed.name && !(targetId && (targetId.startsWith("sch_") || targetId.startsWith("pf_")))) {
    summaryText = String(parsed.name).trim();
  }

  const handled = new Set([
    "ok", "failed", "awaiting_approval", "skipped", "errors", "status", "reason",
    "summary", "title", "name", "schedule_name", "profile_name",
    "action", "mode", "tool", "layout", "delete_data", "count",
    "proxy_id", "session_id", "error",
  ]);
  let extraCount = 0;
  Object.entries(parsed).forEach(([k, v]) => {
    if (handled.has(k) || LOG_SKIP_EXTRA_KEYS.has(k) || extraCount >= 3) return;
    if (v === false || v === 0 || v == null || v === "") return;
    const rawStr = Array.isArray(v) ? v.filter(Boolean).join(", ") : String(v).trim();
    if (!rawStr) return;
    const lbl = LOG_FIELD_LABELS[k] || k;
    let valText = rawStr;
    if (k === "latency_ms") valText = `${rawStr}ms`;
    else if (k === "task_type") valText = LOG_TASK_TYPE_LABELS[rawStr] || rawStr;
    else if (k === "source") valText = LOG_SOURCE_LABELS[rawStr] || rawStr;
    chips.push(`<span class="log-chip" title="${esc(lbl + ": " + valText)}">${esc(lbl)} · ${esc(valText)}</span>`);
    extraCount += 1;
  });

  if (!summaryText && !chips.length) return '<span class="log-target-id">—</span>';
  const chipsHtml = chips.length ? `<span class="log-chips">${chips.join("")}</span>` : "";
  const sumHtml = summaryText ? `<span class="log-detail-main" title="${esc(summaryText)}">${esc(summaryText)}</span>` : "";
  return `<div class="log-detail-wrap">${chipsHtml}${sumHtml}</div>`;
}

async function loadLogs() {
  try {
    const params = new URLSearchParams({ page: state.logs.page, page_size: state.logs.pageSize });
    if (state.logs.action) params.set("action", state.logs.action);
    const res = await fetch(`/api/v1/logs?${params}`, { headers: { Authorization: "Bearer " + TOKEN } });
    const body = await res.json();
    state.logs.total = Number(res.headers.get("X-Total-Count") || 0);
    const rows = body?.data || [];
    $("logEmpty").style.display = rows.length ? "none" : "block";
    $("logRows").innerHTML = rows.map((l) => {
      const parsed = _parseLogDetail(l.detail);
      const actMeta = logActionMeta(l.action || "", parsed);
      return `<tr>
        <td class="log-time">${fmtTime(l.created_at)}</td>
        <td><span class="log-act" title="${esc(l.action)}"><span class="log-ico ${actMeta.cls}" aria-hidden="true"><svg class="i"><use href="#i-${actMeta.icon}"/></svg></span><span class="log-act-txt">${esc(actionLabel(l.action))}</span></span></td>
        <td>${resolveLogTarget(l.target_id, parsed)}</td>
        <td>${formatLogDetailChips(l.detail, l.target_id)}</td>
      </tr>`;
    }).join("");
    const totalPages = Math.max(1, Math.ceil(state.logs.total / state.logs.pageSize));
    $("logTotal").textContent = `共 ${state.logs.total} 条`;
    syncPager($("logPager"), state.logs.page, totalPages, "data-logpage", state.logs.pageSize);
  } catch (err) {
    toast(err.message, true);
  }
}
$("logPager").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-logpage]");
  if (!btn || btn.disabled || !$("logPager").contains(btn)) return;
  const nextPage = Number(btn.dataset.logpage);
  if (!Number.isFinite(nextPage) || nextPage < 1) return;
  state.logs.page = nextPage;
  loadLogs();
});
$("refreshLogs").onclick = loadLogs;
$("logAction").addEventListener("change", (e) => {
  state.logs.action = e.target.value;
  state.logs.page = 1;
  loadLogs();
});
$("logFilterPills")?.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-log-filter]");
  if (!btn) return;
  const val = btn.getAttribute("data-log-filter") || "";
  state.logs.action = val;
  state.logs.page = 1;
  if ($("logAction")) $("logAction").value = val;
  document.querySelectorAll("#logFilterPills [data-log-filter]").forEach((b) => {
    b.classList.toggle("active", b === btn);
  });
  loadLogs();
});

