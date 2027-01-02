/* Profiles trash bin: recycle modal, standalone #page-trash view, restore/purge & pending cleanups. */
const trashDialog = $("trashDialog");
const trashConfirm = $("trashConfirm");
let trashProfiles = [];
let pendingCleanups = [];
let trashLoadId = 0;
let trashLoading = false;
let trashLoadError = "";
let trashNotice = "";
let trashPending = null;
const trashErrors = new Map();
const trashSelected = new Set();

function _filterTrash(rawQuery) {
  const q = String(rawQuery || "").trim().toLocaleLowerCase();
  if (!q) return trashProfiles;
  return trashProfiles.filter((p) => {
    const hay = [p.name, p.remark, p.account_username, p.social_platform, p.id].filter(Boolean).join(" ").toLocaleLowerCase();
    return hay.includes(q);
  });
}

async function _confirmTrashAction(title, text, { okText = "永久删除", danger = true } = {}) {
  if ($("trashConfirmTitle")) $("trashConfirmTitle").textContent = title;
  $("trashConfirmText").textContent = text;
  const okBtn = $("trashConfirmOk") || trashConfirm?.querySelector('button[value="purge"]');
  if (okBtn) {
    okBtn.textContent = okText;
    okBtn.className = "btn " + (danger ? "danger" : "primary");
  }
  trashConfirm.returnValue = "cancel";
  trashConfirm.showModal();
  await new Promise((resolve) => trashConfirm.addEventListener("close", resolve, { once: true }));
  return trashConfirm.returnValue === "purge";
}

function renderTrash() {
  const validIds = new Set(trashProfiles.map((p) => p.id));
  for (const id of [...trashSelected]) if (!validIds.has(id)) trashSelected.delete(id);

  // 1) 弹窗视图（保留兼容）
  const modalQuery = $("trashSearch") ? $("trashSearch").value.trim().toLocaleLowerCase() : "";
  const modalRows = _filterTrash(modalQuery);
  const notice = $("trashNotice");
  if (notice) {
    let message = trashNotice;
    if (trashLoading) message = "正在读取回收站…";
    else if (trashLoadError) message = trashLoadError;
    else if (!modalRows.length) message = [message, modalQuery ? "没有匹配的环境。" : "回收站为空。"].filter(Boolean).join(" ");
    notice.textContent = message;
    notice.classList.toggle("trash-error", Boolean(trashLoadError));
  }
  if ($("trashRefresh")) $("trashRefresh").disabled = trashLoading || Boolean(trashPending);
  if ($("trashEmptyAll")) $("trashEmptyAll").disabled = trashLoading || Boolean(trashPending) || !trashProfiles.length;
  if ($("trashItems")) {
    $("trashItems").innerHTML = trashLoadError ? "" : modalRows.map((p) => {
      const pending = trashPending?.id === p.id ? trashPending.action : null;
      const disabled = trashPending || trashLoading ? "disabled" : "";
      const error = trashErrors.get(p.id);
      return `<li class="trash-item" data-id="${esc(p.id)}">
        <div class="trash-meta"><strong>${esc(p.name)}</strong>
          <div class="hint">${esc(engineName(p))} · 移入于 ${esc(fmtTime(p.trashed_at))}</div>
          ${p.purge_started ? '<div class="hint">删除中断，请重试永久删除。</div>' : ""}
          ${error ? `<div class="trash-error" role="alert">${esc(error)}</div>` : ""}
        </div>
        <button class="btn small" data-trash-action="restore" ${disabled || (p.purge_started ? "disabled" : "")}>${pending === "restore" ? "恢复中…" : "恢复"}</button>
        <button class="btn small danger" data-trash-action="purge" ${disabled}>${pending === "purge" ? "删除中…" : "永久删除"}</button>
      </li>`;
    }).join("");
  }

  // 2) 侧边栏独立回收站页面 (#page-trash)
  const pageQuery = $("trashPageSearch") ? $("trashPageSearch").value.trim() : "";
  const pageRows = _filterTrash(pageQuery);
  const total = trashProfiles.length;
  const busy = trashLoading || Boolean(trashPending);

  if ($("trashPageRefreshBtn")) $("trashPageRefreshBtn").disabled = busy;
  if ($("trashPageEmptyBtn")) {
    $("trashPageEmptyBtn").disabled = busy || !total;
    const isEmptying = trashPending?.action === "empty";
    $("trashPageEmptyBtn").innerHTML = `<svg class="i" aria-hidden="true"><use href="#i-trash"/></svg>${isEmptying ? "正在清空…" : "一键清空回收站"}`;
  }
  if ($("trashPageCount")) {
    $("trashPageCount").textContent = pageQuery
      ? `匹配 ${pageRows.length} / 共 ${total} 个已删除窗口`
      : (total ? `共 ${total} 个已删除窗口` : "");
  }
  const pageNotice = $("trashPageNotice");
  if (pageNotice) {
    let pMsg = trashNotice;
    if (trashLoading) pMsg = "正在读取回收站…";
    else if (trashLoadError) pMsg = trashLoadError;
    else if (pageQuery && !pageRows.length && total > 0) pMsg = "没有匹配的已删除窗口。";
    pageNotice.textContent = pMsg;
    pageNotice.classList.toggle("trash-error", Boolean(trashLoadError));
  }

  const cleanupBox = $("trashPendingCleanup");
  if (cleanupBox) {
    cleanupBox.hidden = !pendingCleanups.length;
    cleanupBox.innerHTML = pendingCleanups.length ? `
      <strong>待清理的本地目录 · ${pendingCleanups.length}</strong>
      <p class="hint">窗口记录已经删除。重试只会清理原目录中的剩余文件。</p>
      ${pendingCleanups.map((item) => `
        <div class="field-row" style="justify-content:space-between;gap:12px;margin-top:8px">
          <span>${esc(item.name)} <span class="muted mono">${esc(item.profile_id)}</span></span>
          <button class="btn small" type="button" data-trash-cleanup="${esc(item.id)}" ${busy ? "disabled" : ""}>重试清理</button>
        </div>`).join("")}` : "";
  }
  const batchBar = $("trashBatchBar");
  if (batchBar) {
    const selCount = trashSelected.size;
    batchBar.hidden = selCount === 0;
    if ($("trashSelectedCount")) $("trashSelectedCount").textContent = `已选 ${selCount} 个`;
    const restorableCount = [...trashSelected].filter((id) => {
      const item = trashProfiles.find((x) => x.id === id);
      return item && !item.purge_started;
    }).length;
    if ($("trashBatchRestoreBtn")) $("trashBatchRestoreBtn").disabled = busy || restorableCount === 0;
    if ($("trashBatchPurgeBtn")) $("trashBatchPurgeBtn").disabled = busy || selCount === 0;
  }

  const selectAll = $("trashSelectAll");
  if (selectAll) {
    const visibleSelected = pageRows.filter((p) => trashSelected.has(p.id)).length;
    selectAll.disabled = busy || !pageRows.length;
    selectAll.checked = pageRows.length > 0 && visibleSelected === pageRows.length;
    selectAll.indeterminate = visibleSelected > 0 && visibleSelected < pageRows.length;
  }

  const tableWrap = $("trashPageTableWrap");
  const emptyWrap = $("trashPageEmpty");
  const tbody = $("trashPageRows");
  const showEmpty = !trashLoading && !trashLoadError && total === 0 && !pendingCleanups.length;
  if (tableWrap) tableWrap.style.display = showEmpty || (!total && pendingCleanups.length) ? "none" : "";
  if (emptyWrap) emptyWrap.style.display = showEmpty ? "" : "none";
  if (tbody) {
    if (trashLoadError || showEmpty) {
      tbody.replaceChildren();
    } else if (!pageRows.length) {
      tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;padding:28px 16px" class="muted">没有匹配的已删除窗口</td></tr>`;
    } else {
      tbody.innerHTML = pageRows.map((p) => {
        const checked = trashSelected.has(p.id);
        const pending = trashPending?.id === p.id ? trashPending.action : null;
        const disabled = busy ? "disabled" : "";
        const error = trashErrors.get(p.id);
        const platRaw = String(p.social_platform || "").trim();
        const platLabel = platRaw && typeof SOCIAL_META !== "undefined" && SOCIAL_META[platRaw.toLowerCase()]
          ? SOCIAL_META[platRaw.toLowerCase()].label
          : platRaw;
        const metaChips = [];
        if (platLabel) metaChips.push(`<span class="trash-meta-chip">${esc(platLabel)}</span>`);
        if (p.account_username) metaChips.push(`<span class="trash-meta-chip mono">@${esc(String(p.account_username).replace(/^@/, ""))}</span>`);
        const iconHtml = typeof window.bareBrandMarkHtml === "function"
          ? window.bareBrandMarkHtml(p, "profile-row-ico", true)
          : "";
        const remarkText = String(p.remark || "").trim();
        return `<tr data-id="${esc(p.id)}">
          <td style="text-align:center"><input type="checkbox" data-trash-check="${esc(p.id)}" ${checked ? "checked" : ""} ${disabled} aria-label="选择 ${esc(p.name)}"></td>
          <td>
            <div class="profile-row trash-row-id">
              ${iconHtml}
              <div class="trash-id-copy">
                <div class="trash-name-line">
                  <strong class="trash-name" title="${esc(p.name)}">${esc(p.name)}</strong>
                  ${metaChips.join("")}
                </div>
                ${p.purge_started ? '<div class="trash-err-line">删除中断，请重试永久删除。</div>' : ""}
                ${error ? `<div class="trash-err-line" role="alert">${esc(error)}</div>` : ""}
              </div>
            </div>
          </td>
          <td>${remarkText ? `<span class="trash-remark" title="${esc(remarkText)}">${esc(remarkText)}</span>` : '<span class="log-target-id">—</span>'}</td>
          <td class="trash-time">${esc(fmtTime(p.trashed_at))}</td>
          <td style="text-align:right;white-space:nowrap">
            <div class="trash-row-acts">
              <button class="btn small trash-restore-btn" type="button" data-trash-action="restore" ${disabled || (p.purge_started ? "disabled" : "")}><svg class="i" aria-hidden="true"><use href="#i-undo"/></svg>${pending === "restore" ? "恢复中…" : "恢复"}</button>
              <button class="btn icon small trash-purge-btn" type="button" data-trash-action="purge" ${disabled} title="${pending === "purge" ? "删除中…" : "永久删除"}" aria-label="${pending === "purge" ? "删除中…" : "永久删除"}"><svg class="i" aria-hidden="true"><use href="#i-trash"/></svg></button>
            </div>
          </td>
        </tr>`;
      }).join("");
    }
  }
}

async function loadTrash() {
  const loadId = ++trashLoadId;
  trashLoading = true;
  trashLoadError = "";
  renderTrash();
  try {
    const [rows, cleanup] = await Promise.all([api("/trash/profiles"), api("/trash/profile-cleanups")]);
    if (loadId === trashLoadId) {
      pendingCleanups = Array.isArray(cleanup) ? cleanup : [];
      trashProfiles = Array.isArray(rows) ? rows : [];
      setTrashBadge(trashProfiles.length + pendingCleanups.length);
    }
  } catch (err) {
    if (loadId === trashLoadId) trashLoadError = `读取失败。${err.message}`;
  } finally {
    if (loadId === trashLoadId) {
      trashLoading = false;
      renderTrash();
    }
  }
}
window.loadTrash = loadTrash;

$("trashPendingCleanup")?.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-trash-cleanup]");
  if (!button || trashLoading || trashPending) return;
  const item = pendingCleanups.find((entry) => entry.id === button.dataset.trashCleanup);
  if (!item) return;
  if (!await askConfirm({
    title: "重试清理目录",
    text: `确认永久删除「${esc(item.name)}」原目录中的剩余文件？`,
    okText: "清理", danger: true,
  })) return;
  trashPending = { id: item.profile_id, action: "cleanup" };
  renderTrash();
  try {
    await api(`/profiles/${encodeURIComponent(item.profile_id)}/cleanup/${encodeURIComponent(item.id)}`, { method: "POST" });
    toast("原目录已清理");
  } catch (err) {
    toast(err.message, true);
  } finally {
    trashPending = null;
    await loadTrash();
  }
});

async function handleSingleTrashAction(profileId, action) {
  if (trashPending || trashLoading) return;
  const profile = trashProfiles.find((p) => p.id === profileId);
  if (!profile) return;
  if (action === "purge") {
    const confirmed = await _confirmTrashAction(
      "永久删除环境",
      `永久删除「${profile.name}」及其本地浏览数据？此操作无法撤销。`,
    );
    if (!confirmed) return;
  }
  trashPending = { id: profile.id, action };
  trashErrors.delete(profile.id);
  trashNotice = "";
  renderTrash();
  const path = "/trash/profiles/" + encodeURIComponent(profile.id);
  try {
    if (action === "restore") {
      let restored;
      try {
        restored = await api(path + "/restore", { method: "POST" });
      } catch (err) {
        if (err.code === "TRASH_DIRECTORY_MISSING") {
          const ok = await _confirmTrashAction(
            "原目录缺失，确认恢复为空环境？",
            `「${profile.name}」的本地数据目录不存在（如来自仅配置备份或目录已被移除）。继续恢复将新建空白目录，不会包含原有 Cookie 或登录态。确定仍仅恢复环境配置吗？`,
            { okText: "仍恢复空环境", danger: true },
          );
          if (!ok) {
            trashErrors.set(profile.id, err.message);
            trashNotice = `已取消恢复「${profile.name}」。`;
            return;
          }
          restored = await api(path + "/restore?allow_empty_dir=true", { method: "POST" });
        } else if (err.code === "TRASH_LEGACY_UNVERIFIED") {
          const ok = await _confirmTrashAction(
            "旧版记录无法自动校验目录身份",
            `「${profile.name}」来自旧版本回收站，缺少目录身份标识，无法自动核验磁盘目录是否属于原环境（存在串登录态风险）。请确认目录归属无误后再继续恢复。`,
            { okText: "确认并恢复", danger: true },
          );
          if (!ok) {
            trashErrors.set(profile.id, err.message);
            trashNotice = `已取消恢复「${profile.name}」。`;
            return;
          }
          restored = await api(path + "/restore?allow_unverified_legacy=true", { method: "POST" });
        } else {
          throw err;
        }
      }
      trashSelected.delete(profile.id);
      if (restored?.restore_warning) {
        trashNotice = `已恢复「${restored.name}」（${restored.restore_warning}）。`;
        toast(`已恢复「${restored.name}」：${restored.restore_warning}`, true);
      } else {
        trashNotice = `已恢复「${restored.name}」。`;
        toast(`已恢复「${restored.name}」`);
      }
    } else {
      let purgedRes;
      try {
        purgedRes = await api(path, { method: "DELETE" });
      } catch (err) {
        if (err.code === "PROFILE_CHANGED") {
          const ok = await _confirmTrashAction(
            "原目录已被替换，仅删除回收站记录？",
            `「${profile.name}」的本地目录已被其他文件替换。为防止误删现有数据，可选择仅移除此条回收站记录并完整保留磁盘上的目录文件。`,
            { okText: "仅删除记录（保留文件）", danger: true },
          );
          if (!ok) {
            trashErrors.set(profile.id, err.message);
            trashNotice = `已取消删除「${profile.name}」。`;
            return;
          }
          purgedRes = await api(path + "?allow_record_only=true", { method: "DELETE" });
        } else {
          throw err;
        }
      }
      trashSelected.delete(profile.id);
      if (purgedRes?.record_only) {
        trashNotice = `已清理「${profile.name}」的回收站记录（已保留被替换的磁盘目录）。`;
        toast(`已仅删除「${profile.name}」记录（保留磁盘文件）`);
      } else {
        trashNotice = `已永久删除「${profile.name}」。`;
        toast(`已永久删除「${profile.name}」`);
      }
    }
  } catch (err) {
    trashErrors.set(profile.id, err.message);
    trashNotice = `「${profile.name}」操作失败。`;
    toast(err.message, true);
  } finally {
    trashPending = null;
    await Promise.all([loadTrash(), refresh({ silent: true })]);
    if (trashDialog.open && !trashDialog.contains(document.activeElement)) $("trashSearch").focus();
  }
}

async function emptyAllTrash() {
  if (trashPending || trashLoading || !trashProfiles.length) return;
  const total = trashProfiles.length;
  const confirmed = await _confirmTrashAction(
    "一键清空回收站",
    `将永久删除回收站内全部 ${total} 个浏览器窗口及其本地浏览数据（Cookie、缓存、本地存储）。此操作无法撤销，确定清空吗？`,
  );
  if (!confirmed) return;
  trashPending = { id: "__all__", action: "empty" };
  trashErrors.clear();
  trashNotice = "";
  renderTrash();
  try {
    const res = await api("/trash/profiles", { method: "DELETE" });
    const count = Number(res?.count || 0);
    const failed = Array.isArray(res?.failed) ? res.failed : [];
    for (const item of failed) {
      if (item?.id) trashErrors.set(item.id, item.message || "永久删除失败");
    }
    trashSelected.clear();
    if (failed.length) {
      const replacedIds = failed.filter((item) => item?.code === "PROFILE_CHANGED" && item?.id).map((item) => item.id);
      if (replacedIds.length) {
        const okRecordOnly = await _confirmTrashAction(
          "部分原目录已被替换，仅清理这些记录？",
          `有 ${replacedIds.length} 条回收站记录的原目录已被替换（未删文件）。是否仅清除这些回收站记录并保留磁盘上的现有目录？`,
          { okText: "仅清理记录（保留文件）", danger: true },
        );
        if (okRecordOnly) {
          const retryRes = await api("/trash/profiles/purge", {
            method: "POST",
            body: JSON.stringify({ ids: replacedIds, allow_record_only: true }),
          });
          for (const id of retryRes?.purged || []) trashErrors.delete(id);
          const totalDone = count + Number(retryRes?.count || 0);
          const leftFailed = (failed.length - replacedIds.length) + (Array.isArray(retryRes?.failed) ? retryRes.failed.length : 0);
          trashNotice = leftFailed
            ? `已清理 ${totalDone} 个（含 ${retryRes?.count || 0} 条仅删记录），另有 ${leftFailed} 个失败。`
            : `已清空回收站（共 ${totalDone} 个，其中 ${retryRes?.count || 0} 条仅删记录并保留磁盘文件）。`;
          toast(trashNotice, leftFailed > 0);
        } else {
          trashNotice = `已清空 ${count} 个，另有 ${failed.length} 个删除失败。`;
          toast(trashNotice, true);
        }
      } else {
        trashNotice = `已清空 ${count} 个，另有 ${failed.length} 个删除失败。`;
        toast(trashNotice, true);
      }
    } else {
      trashNotice = `已一键清空回收站（共永久删除 ${count} 个窗口）。`;
      toast(`已清空回收站（${count} 个）`);
    }
  } catch (err) {
    trashNotice = `清空失败：${err.message}`;
    toast(err.message, true);
  } finally {
    trashPending = null;
    await Promise.all([loadTrash(), refresh({ silent: true })]);
  }
}

async function batchRestoreTrash() {
  const ids = [...trashSelected].filter((id) => {
    const item = trashProfiles.find((x) => x.id === id);
    return item && !item.purge_started;
  });
  if (trashPending || trashLoading || !ids.length) return;
  trashPending = { id: "__batch__", action: "restore" };
  trashNotice = "";
  renderTrash();
  try {
    const res = await api("/trash/profiles/restore", {
      method: "POST",
      body: JSON.stringify({ ids }),
    });
    const count = Number(res?.count || 0);
    const failed = Array.isArray(res?.failed) ? res.failed : [];
    for (const id of res?.restored || []) trashSelected.delete(id);
    for (const item of failed) {
      if (item?.id) trashErrors.set(item.id, item.message || "恢复失败");
    }
    if (failed.length) {
      trashNotice = `已恢复 ${count} 个，失败 ${failed.length} 个。`;
      toast(trashNotice, true);
    } else {
      trashNotice = `已批量恢复 ${count} 个窗口。`;
      toast(`已恢复 ${count} 个窗口`);
    }
  } catch (err) {
    trashNotice = `批量恢复失败：${err.message}`;
    toast(err.message, true);
  } finally {
    trashPending = null;
    await Promise.all([loadTrash(), refresh({ silent: true })]);
  }
}

async function batchPurgeTrash() {
  const ids = [...trashSelected];
  if (trashPending || trashLoading || !ids.length) return;
  const confirmed = await _confirmTrashAction(
    "批量永久删除",
    `永久删除已选中的 ${ids.length} 个窗口及其本地浏览数据？此操作无法撤销。`,
  );
  if (!confirmed) return;
  trashPending = { id: "__batch__", action: "purge" };
  trashNotice = "";
  renderTrash();
  try {
    const res = await api("/trash/profiles/purge", {
      method: "POST",
      body: JSON.stringify({ ids }),
    });
    const count = Number(res?.count || 0);
    const failed = Array.isArray(res?.failed) ? res.failed : [];
    for (const id of res?.purged || []) trashSelected.delete(id);
    for (const item of failed) {
      if (item?.id) trashErrors.set(item.id, item.message || "永久删除失败");
    }
    if (failed.length) {
      const replacedIds = failed.filter((item) => item?.code === "PROFILE_CHANGED" && item?.id).map((item) => item.id);
      if (replacedIds.length) {
        const okRecordOnly = await _confirmTrashAction(
          "部分原目录已被替换，仅清理这些记录？",
          `有 ${replacedIds.length} 条回收站记录的原目录已被替换（未删文件）。是否仅清除这些回收站记录并保留磁盘上的现有目录？`,
          { okText: "仅清理记录（保留文件）", danger: true },
        );
        if (okRecordOnly) {
          const retryRes = await api("/trash/profiles/purge", {
            method: "POST",
            body: JSON.stringify({ ids: replacedIds, allow_record_only: true }),
          });
          for (const id of retryRes?.purged || []) {
            trashSelected.delete(id);
            trashErrors.delete(id);
          }
          const totalDone = count + Number(retryRes?.count || 0);
          const leftFailed = (failed.length - replacedIds.length) + (Array.isArray(retryRes?.failed) ? retryRes.failed.length : 0);
          trashNotice = leftFailed
            ? `已永久删除 ${totalDone} 个，失败 ${leftFailed} 个。`
            : `已批量处理 ${totalDone} 个（其中 ${retryRes?.count || 0} 条仅删记录并保留磁盘文件）。`;
          toast(trashNotice, leftFailed > 0);
        } else {
          trashNotice = `已永久删除 ${count} 个，失败 ${failed.length} 个。`;
          toast(trashNotice, true);
        }
      } else {
        trashNotice = `已永久删除 ${count} 个，失败 ${failed.length} 个。`;
        toast(trashNotice, true);
      }
    } else {
      trashNotice = `已批量永久删除 ${count} 个窗口。`;
      toast(`已永久删除 ${count} 个窗口`);
    }
  } catch (err) {
    trashNotice = `批量删除失败：${err.message}`;
    toast(err.message, true);
  } finally {
    trashPending = null;
    await Promise.all([loadTrash(), refresh({ silent: true })]);
  }
}

function openTrashModal() {
  if ($("trashSearch")) $("trashSearch").value = "";
  trashProfiles = [];
  trashNotice = "";
  trashErrors.clear();
  trashDialog.showModal();
  loadTrash();
}

if ($("trashClose")) $("trashClose").onclick = () => trashDialog.close();
if ($("trashSearch")) $("trashSearch").oninput = renderTrash;
if ($("trashRefresh")) $("trashRefresh").onclick = () => { trashNotice = ""; loadTrash(); };
if ($("trashEmptyAll")) $("trashEmptyAll").onclick = emptyAllTrash;
if ($("trashItems")) {
  $("trashItems").addEventListener("click", (event) => {
    const button = event.target.closest("[data-trash-action]");
    if (!button) return;
    const id = button.closest(".trash-item")?.dataset.id;
    if (id) handleSingleTrashAction(id, button.dataset.trashAction);
  });
}
if ($("trashPageSearch")) $("trashPageSearch").oninput = renderTrash;
if ($("trashPageRefreshBtn")) $("trashPageRefreshBtn").onclick = () => { trashNotice = ""; loadTrash(); };
if ($("trashPageEmptyBtn")) $("trashPageEmptyBtn").onclick = emptyAllTrash;
if ($("trashBatchRestoreBtn")) $("trashBatchRestoreBtn").onclick = batchRestoreTrash;
if ($("trashBatchPurgeBtn")) $("trashBatchPurgeBtn").onclick = batchPurgeTrash;
if ($("trashSelectAll")) {
  $("trashSelectAll").onchange = (e) => {
    const pageRows = _filterTrash($("trashPageSearch")?.value || "");
    if (e.target.checked) {
      pageRows.forEach((p) => trashSelected.add(p.id));
    } else {
      pageRows.forEach((p) => trashSelected.delete(p.id));
    }
    renderTrash();
  };
}
if ($("trashPageRows")) {
  $("trashPageRows").addEventListener("change", (event) => {
    const cb = event.target.closest("[data-trash-check]");
    if (!cb) return;
    const id = cb.dataset.trashCheck;
    if (cb.checked) trashSelected.add(id);
    else trashSelected.delete(id);
    renderTrash();
  });
  $("trashPageRows").addEventListener("click", (event) => {
    const button = event.target.closest("[data-trash-action]");
    if (!button) return;
    const id = button.closest("tr")?.dataset.id;
    if (id) handleSingleTrashAction(id, button.dataset.trashAction);
  });
}
