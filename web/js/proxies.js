/* ---------------- 代理列表渲染与基础增删测速 ---------------- */
function _shortRelayAddr(url) {
  return String(url || "").replace(/^[a-z][a-z0-9+.-]*:\/\//i, "").replace(/\/+$/, "");
}

function renderProxyRelayBadgeHtml(p) {
  const rm = String(p?.relay_mode || "inherit").toLowerCase();
  if (rm === "inherit") return "";
  const pid = esc(p.id);
  if (rm === "off") {
    return `<button type="button" class="px-relay-tag is-direct" data-proxy-relay="${pid}" title="此代理已设为强制直连，跳过全局前置代理（点击修改）"><i class="px-relay-dot" aria-hidden="true"></i><span>跳过前置 · 直连</span></button>`;
  }
  const modeHint = rm === "always" ? "始终中转" : "智能回退";
  const cls = rm === "always" ? "is-custom" : "is-auto";
  let target = "";
  let tip = "";
  let isAddr = false;
  if (p?.relay_proxy_name) {
    target = p.relay_proxy_name;
    tip = `专属前置节点（${modeHint}）：${p.relay_proxy_name}`;
  } else if (p?.relay_url) {
    target = _shortRelayAddr(p.relay_url);
    isAddr = true;
    tip = `专属前置代理（${modeHint}）：${p.relay_url}`;
  } else {
    tip = `覆盖中转策略：${modeHint}（沿用全局前置地址）`;
  }
  const targetHtml = target
    ? `<b class="px-relay-target${isAddr ? " is-addr" : ""}">${esc(target)}</b>`
    : `<b class="px-relay-target"><span>${modeHint}</span></b>`;
  return `<button type="button" class="px-relay-tag ${cls}" data-proxy-relay="${pid}" title="${esc(tip)}"><i class="px-relay-dot" aria-hidden="true"></i><span>前置</span>${targetHtml}</button>`;
}

function syncAddProxySshFields() {
  const isSsh = ($("pProtocol")?.value || "http") === "ssh";
  if ($("pSshKeyBox")) $("pSshKeyBox").hidden = !isSsh;
  if ($("pUser")) $("pUser").placeholder = isSsh ? "必填（如 root / ubuntu）" : "可选";
  if ($("pPass")) $("pPass").placeholder = isSsh ? "密码或下方填 SSH 私钥" : "可选";
  if (isSsh && $("pPort")) {
    const cur = ($("pPort").value || "").trim();
    if (!cur || ["8080", "1080", "443", "10001"].includes(cur)) $("pPort").value = "22";
  }
}

$("pProtocol")?.addEventListener("change", syncAddProxySshFields);
const _syncAddProxySshClear = bindSshKeyPicker(
  "pSshPrivateKey",
  "pSshKeyFileBtn",
  "pSshKeyFile",
  "pSshKeyClearBtn",
  "pSshPassphrase"
);

function syncAddProxyRelayFields() {
  const mode = $("pRelayMode")?.value || "inherit";
  const custom = mode === "always" || mode === "auto";
  if ($("pRelayUrl")) $("pRelayUrl").hidden = !custom;
  if ($("pRelayNode")) $("pRelayNode").hidden = !custom;
}

function populateAddProxyRelayNodes() {
  const sel = $("pRelayNode");
  if (!sel) return;
  const cur = sel.value;
  const opts = (state.proxies || [])
    .map((px) => {
      const tag = px.has_ssh_key ? " · SSH 私钥" : "";
      return `<option value="${esc(px.id)}">${esc(px.name)} (${esc(px.protocol)}://${esc(px.host)}:${esc(px.port)}${tag})</option>`;
    }).join("");
  sel.innerHTML = `<option value="">— 或选代理池前置节点（支持 HTTP/SOCKS5/SSH）—</option>${opts}`;
  if (cur && [...sel.options].some((o) => o.value === cur)) sel.value = cur;
}

$("pRelayMode")?.addEventListener("change", syncAddProxyRelayFields);
$("pRelayNode")?.addEventListener("change", () => {
  if ($("pRelayNode").value && $("pRelayUrl")) $("pRelayUrl").value = "";
});
$("pRelayUrl")?.addEventListener("input", () => {
  if ($("pRelayUrl").value.trim() && $("pRelayNode")) $("pRelayNode").value = "";
});

function renderProxies() {
  populateAddProxyRelayNodes();
  syncAddProxyRelayFields();
  const list = state.proxies || [];
  const query = $("proxySearch").value.trim().toLowerCase();
  const proto = $("proxyProtoFilter")?.value || "all";
  const status = $("proxyStatusFilter").value;
  const matched = list.filter(p =>
    (proto === "all" || (p.protocol || "").toLowerCase() === proto) &&
    (status === "all" || p.status === status) &&
    (!query || [p.name, `${p.protocol}://${p.host}:${p.port}`, p.exit_ip].some(v => v?.toLowerCase().includes(query)))
  );
  $("proxyTotal").textContent = list.length;
  $("proxyAvailable").textContent = list.filter(p => p.status === "ok" || p.status === "slow").length;
  const failedCnt = list.filter(p => p.status === "failed").length;
  $("proxyFailed").textContent = failedCnt;
  const failDot = document.querySelector("#page-proxies .proxy-indicator.failed");
  if (failDot) failDot.classList.toggle("has-err", failedCnt > 0);
  $("proxyUnchecked").textContent = list.filter(p => p.status === "unchecked").length;
  const isFiltered = Boolean(query) || status !== "all" || proto !== "all";
  $("proxyResultCount").textContent = isFiltered ? `匹配 ${matched.length} 条` : `共 ${list.length} 条`;
  $("proxyEmpty").hidden = list.length > 0;
  $("proxyNoMatches").hidden = list.length === 0 || matched.length > 0;
  $("checkAllProxies").hidden = !list.length;
  $("checkAllProxies").disabled = !list.length || $("checkAllProxies").getAttribute("aria-busy") === "true";
  $("proxyRows").innerHTML = matched.map(p => {
    const endpoint = `${p.protocol}://${p.host}:${p.port}${p.has_ssh_key ? " · 私钥" : ""}`;
    const usedCnt = Number(p.used_by || 0);
    const conflictPlats = (() => {
      const counts = {};
      (state.profiles || []).forEach((prof) => {
        if (prof.proxy_id !== p.id) return;
        String(prof.social_platform || "").split(",").map((s) => s.trim().toLowerCase()).filter((s) => s && s !== "custom").forEach((pl) => {
          counts[pl] = (counts[pl] || 0) + 1;
        });
      });
      return Object.entries(counts).filter(([, c]) => c >= 2).map(([pl]) => (SOCIAL_PLATFORMS[pl]?.label || pl));
    })();
    const riskBadge = conflictPlats.length
      ? `<span class="proxy-risk-pill" title="同平台多窗口共用此代理：${esc(conflictPlats.join(" / "))}">关联风险</span>`
      : "";
    const countryTxt = p.country ? `${flagOf(p.country)} ${countryNameZh(p.country)}` : "";
    const flagChar = p.country ? flagOf(p.country) : "";
    const protoBadge = (p.protocol || "HTTP").toUpperCase().slice(0, 4);
    const badgeHtml = `<span class="proxy-flag-badge${flagChar ? "" : " is-code"}" title="${esc(countryTxt || protoBadge)}">${flagChar || esc(protoBadge)}<span class="proxy-flag-dot ${esc(p.status || "unchecked")}"></span></span>`;
    return `<tr>
    <td class="proxy-id-cell"><div class="proxy-identity">${badgeHtml}<div class="proxy-lines"><strong title="${esc(p.name)}">${esc(p.name)}</strong>
      <span class="mono proxy-detail" title="${esc(endpoint)}">${esc(endpoint)}</span>${renderProxyRelayBadgeHtml(p)}</div></div></td>
    <td class="proxy-exit-cell" data-label="出口 IP / 地区"><div class="proxy-lines"><span class="mono">${esc(p.exit_ip || "—")}</span>
      ${countryTxt ? `<span class="proxy-detail">${esc(countryTxt)}</span>` : ""}</div></td>
    <td class="proxy-purity-cell" data-label="IP 类型 / 纯净度">${renderIpPurityBadgeHtml(p)}</td>
    <td class="proxy-state-cell"><div class="proxy-lines"><div class="proxy-state-inline"><span class="proxy-status ${esc(p.status)}">${esc(PROXY_STATUS[p.status] || p.status)}</span></div>
      ${p.latency_ms != null ? `<span class="mono proxy-detail">${esc(p.latency_ms)} ms</span>` : ""}</div></td>
    <td class="proxy-use-cell" data-label="绑定环境"><span class="proxy-use-pill ${usedCnt ? "" : "zero"}">${usedCnt ? `${usedCnt} 窗口` : "0"}</span>${riskBadge}</td>
    <td class="proxy-time-cell mono" data-label="最近检测">${esc(fmtTime(p.last_checked_at))}</td>
    <td class="proxy-action-cell"><div class="action-cell">
      <button class="btn small" data-check="${p.id}">检测</button>
      ${p.refresh_url ? `<button class="icon-btn" data-proxy-refresh="${p.id}" title="请求刷新 URL 切换新出口 IP 并复测" aria-label="请求刷新 URL 切换新出口 IP 并复测">${icon("refresh")}</button>` : ""}
      <button class="icon-btn${(p.relay_mode && p.relay_mode !== "inherit") ? " is-on" : ""}" data-proxy-relay="${p.id}" title="单条代理前置配置" aria-label="单条代理前置配置">${icon("sliders")}</button>
      <button class="icon-btn danger" data-proxy-del="${p.id}" title="删除代理" aria-label="删除代理">${icon("trash")}</button>
    </div></td>
  </tr>`;
  }).join("");
}

$("proxySearch").oninput = renderProxies;
if ($("proxyProtoFilter")) $("proxyProtoFilter").onchange = renderProxies;
$("proxyStatusFilter").onchange = renderProxies;
$("clearProxyFilters").onclick = () => {
  $("proxySearch").value = "";
  if ($("proxyProtoFilter")) $("proxyProtoFilter").value = "all";
  $("proxyStatusFilter").value = "all";
  renderProxies();
  $("proxySearch").focus();
};

function showProxyForm(open) {
  $("proxyForm").hidden = !open;
  $("toggleProxyForm").setAttribute("aria-expanded", String(open));
  (open ? $("pName") : $("toggleProxyForm")).focus();
}
$("toggleProxyForm").onclick = () => {
  showProxyForm($("proxyForm").hidden);
};
$("emptyProxyAdd").onclick = () => showProxyForm(true);
$("cancelProxy").onclick = () => showProxyForm(false);
$("refreshProxies").onclick = async () => { await refreshProxies(); toast("已刷新"); };

$("proxyForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const relayMode = $("pRelayMode")?.value || "inherit";
  const relayCustom = relayMode === "always" || relayMode === "auto";
  const relayNodeId = relayCustom ? ($("pRelayNode")?.value || "") : "";
  const relayUrl = (relayCustom && !relayNodeId) ? ($("pRelayUrl")?.value || "").trim() : "";
  const proto = $("pProtocol").value;
  const sshKey = proto === "ssh" ? ($("pSshPrivateKey")?.value || "").trim() : "";
  const sshPassphrase = (proto === "ssh" && sshKey) ? ($("pSshPassphrase")?.value || "") : "";
  const payload = {
    name: $("pName").value.trim(),
    protocol: proto,
    host: $("pHost").value.trim(),
    port: Number($("pPort").value),
    username: $("pUser").value.trim() || null,
    password: $("pPass").value || null,
    ssh_private_key: sshKey || null,
    ssh_passphrase: sshPassphrase || null,
    relay_mode: relayMode,
    relay_url: relayUrl,
    relay_proxy_id: relayNodeId || null,
    refresh_url: ($("pRefreshUrl")?.value || "").trim(),
    auto_refresh: Boolean($("pAutoRefresh")?.checked),
  };
  if (!payload.name || !payload.host || !payload.port) return toast("名称/主机/端口必填", true);
  try {
    const created = await api("/proxies", { method: "POST", body: JSON.stringify(payload) });
    $("pName").value = ""; $("pHost").value = ""; $("pPort").value = "";
    $("pUser").value = ""; $("pPass").value = "";
    if ($("pSshPrivateKey")) $("pSshPrivateKey").value = "";
    if ($("pSshPassphrase")) $("pSshPassphrase").value = "";
    _syncAddProxySshClear();
    syncAddProxySshFields();
    if ($("pRelayMode")) $("pRelayMode").value = "inherit";
    if ($("pRelayUrl")) $("pRelayUrl").value = "";
    if ($("pRelayNode")) $("pRelayNode").value = "";
    syncAddProxyRelayFields();
    if ($("pRefreshUrl")) $("pRefreshUrl").value = "";
    if ($("pAutoRefresh")) $("pAutoRefresh").checked = false;
    showProxyForm(false);
    toast("已添加，正在检测…");
    await refreshProxies();
    try {
      const ch = typeof activeProxyCheckChannel === "function" ? activeProxyCheckChannel() : "ipinfo";
      const r = await api(`/proxies/${created.id}/check?channel=${encodeURIComponent(ch)}`, { method: "POST" });
      const dupNote = exitIpUsageToastNote(r?.exit_ip_usage);
      const gNote = r?.google_label ? ` · ${r.google_label}` : "";
      toast(r.status === "ok" || r.status === "slow" ? `可用：${r.exit_ip} (${r.latency_ms}ms)${gNote}${dupNote}` : `不可用：${r.error || r.status}`, r.status !== "ok" && r.status !== "slow");
    } catch (err) { toast(err.message, true); }
    await refreshProxies();
  } catch (err) { toast(err.message, true); }
});

$("proxyRows").addEventListener("click", async (e) => {
  const relayBtn = e.target.closest("[data-proxy-relay]");
  const refreshBtn = e.target.closest("[data-proxy-refresh]");
  const check = e.target.closest("[data-check]");
  const del = e.target.closest("[data-proxy-del]");
  if (relayBtn) {
    if (typeof openProxyItemRelayModal === "function") {
      openProxyItemRelayModal(relayBtn.dataset.proxyRelay);
    }
    return;
  }
  if (refreshBtn) {
    refreshBtn.disabled = true;
    refreshBtn.classList.add("is-busy");
    refreshBtn.setAttribute("aria-busy", "true");
    try {
      const ch = typeof activeProxyCheckChannel === "function" ? activeProxyCheckChannel() : "ipinfo";
      const r = await api(`/proxies/${encodeURIComponent(refreshBtn.dataset.proxyRefresh)}/refresh-ip?channel=${encodeURIComponent(ch)}`, { method: "POST" });
      const chk = r?.check;
      if (chk && (chk.status === "ok" || chk.status === "slow")) {
        const dupNote = exitIpUsageToastNote(chk.exit_ip_usage);
        const gNote = chk.google_label ? ` · ${chk.google_label}` : "";
        toast(`已刷新出口 IP：${chk.exit_ip} (${chk.latency_ms}ms)${gNote}${dupNote}`);
      } else {
        toast("已发送刷新请求，请稍后复测出口 IP");
      }
    } catch (err) {
      toast(err.message, true);
    } finally {
      await refreshProxies();
      await refresh({ silent: true });
    }
    return;
  }
  if (check) {
    check.disabled = true; check.textContent = "检测中…";
    try {
      const ch = typeof activeProxyCheckChannel === "function" ? activeProxyCheckChannel() : "ipinfo";
      const r = await api(`/proxies/${check.dataset.check}/check?channel=${encodeURIComponent(ch)}`, { method: "POST" });
      const dupNote = exitIpUsageToastNote(r?.exit_ip_usage);
      const gNote = r?.google_label ? ` · ${r.google_label}` : "";
      const isOk = r.status === "ok" || r.status === "slow";
      toast(isOk ? `可用：${r.exit_ip} (${r.latency_ms}ms)${gNote}${dupNote}` : `不可用：${r.error || r.status}`, !isOk);
    } catch (err) { toast(err.message, true); }
    finally { await refreshProxies(); }
  }
  if (del) {
    const p = state.proxies.find((x) => x.id === del.dataset.proxyDel);
    const ok = await askConfirm({
      title: "删除代理",
      text: `删除「<b>${esc(p?.name || "")}</b>」？${p?.used_by ? "请先解绑正在使用它的浏览器环境。" : ""}`,
      okText: "删除", danger: true,
    });
    if (!ok) return;
    try {
      await api(`/proxies/${p.id}`, { method: "DELETE" });
      toast("已删除");
      await refreshProxies();
      await refresh();
    } catch (err) { toast(err.message, true); }
  }
});

$("checkAllProxies").onclick = async (e) => {
  const btn = e.currentTarget;
  if (!state.proxies.length) return toast("没有可检测的代理", true);
  btn.disabled = true;
  btn.setAttribute("aria-busy", "true");
  btn.querySelector("span").textContent = "检测中…";
  try {
    const ch = typeof activeProxyCheckChannel === "function" ? activeProxyCheckChannel() : "ipinfo";
    const data = await api("/proxies/check-batch", { method: "POST", body: JSON.stringify({ ids: state.proxies.map((p) => p.id), channel: ch }) });
    const list = data.results || data || [];
    const okCount = list.filter((r) => r.status === "ok" || r.status === "slow").length;
    const cnCount = list.filter((r) => r.google_status === "send_to_cn").length;
    toast(cnCount ? `检测完成，可用 ${okCount} 个（⚠ ${cnCount} 个疑似 Google 送中）` : `检测完成，可用 ${okCount} 个`);
    await refreshProxies();
  } catch (err) { toast(err.message, true); }
  finally {
    btn.removeAttribute("aria-busy");
    btn.disabled = !state.proxies.length;
    btn.querySelector("span").textContent = "全部检测";
  }
};

async function refreshProxies() {
  state.proxies = await api("/proxies");
  renderProxies();
  fillSelects();
  setNavBadge("navProxies", state.proxies.length);
}
