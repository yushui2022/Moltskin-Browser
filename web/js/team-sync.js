/* ---------------- 团队协作（E2EE 云盘同步 + 占用锁 + .mskin 迁移包） ---------------- */
(() => {
  let currentProvider = "s3";
  let pollTimer = null;
  let selectedTeamId = "";
  let teamBarRefs = null;
  let bindBoxRefs = null;
  let knownTeams = [];
  let defaultTeamId = "";
  let unboundProfileCount = 0;
  window.__teamSyncStatus = { enabled: false, locks: {}, profiles: {}, conflicts: [] };

  function _withTeam(path, teamId) {
    const tid = teamId || selectedTeamId;
    if (!tid) return path;
    return path + (path.includes("?") ? "&" : "?") + "team_id=" + encodeURIComponent(tid);
  }

  window.teamSyncEnabledForProfile = function teamSyncEnabledForProfile(p) {
    const st = window.__teamSyncStatus;
    if (!st) return false;
    const teams = Array.isArray(st.teams) ? st.teams : [];
    if (!teams.length) return Boolean(st.enabled);
    const tid = (st.bindings && st.bindings[p?.id]) || st.default_team_id || st.team_id;
    const team = teams.find((t) => t.team_id === tid);
    return Boolean(team ? team.enabled : st.enabled);
  };

  const S3_PRESETS = {
    r2: {
      endpointHint: "https://<account_id>.r2.cloudflarestorage.com",
      region: "auto",
      pathStyle: true,
      label: "Cloudflare R2",
    },
    aliyun: {
      endpointHint: "https://oss-cn-hangzhou.aliyuncs.com",
      region: "oss-cn-hangzhou",
      pathStyle: false,
      label: "阿里云 OSS",
    },
    tencent: {
      endpointHint: "https://cos.ap-guangzhou.myqcloud.com",
      region: "ap-guangzhou",
      pathStyle: false,
      label: "腾讯云 COS",
    },
    minio: {
      endpointHint: "http://192.168.1.10:9000",
      region: "us-east-1",
      pathStyle: true,
      label: "自建 MinIO",
    },
  };

  function _authHeaders(extra = {}) {
    const tok = window.__MOLTSKIN_API_TOKEN__ || (typeof TOKEN === "string" ? TOKEN : "");
    return tok ? { Authorization: "Bearer " + tok, ...extra } : { ...extra };
  }

  function _setProviderUI(prov) {
    currentProvider = ["s3", "webdav", "local"].includes(prov) ? prov : "s3";
    document.querySelectorAll("#tsProviderSeg [data-ts-provider]").forEach((btn) => {
      const active = btn.dataset.tsProvider === currentProvider;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-checked", active ? "true" : "false");
    });
    document.querySelectorAll("#teamSyncPanelCard [data-ts-group]").forEach((el) => {
      el.hidden = el.dataset.tsGroup !== currentProvider;
    });
  }

  function _renderTeamBar(cfg) {
    const bar = $("tsTeamBar");
    if (!bar) return;
    if (!teamBarRefs) {
      bar.className = "ts-team-bar";
      const label = document.createElement("span");
      label.className = "ai-cfg-label ts-team-label";
      label.textContent = "团队";
      const controls = document.createElement("div");
      controls.className = "ts-team-controls";
      const sel = document.createElement("select");
      sel.className = "select ts-team-select";
      sel.setAttribute("aria-label", "选择同步团队");
      const name = document.createElement("input");
      name.className = "input ts-team-name";
      name.maxLength = 60;
      name.placeholder = "团队名称";
      name.setAttribute("aria-label", "团队名称");
      const renameBtn = document.createElement("button");
      renameBtn.type = "button";
      renameBtn.className = "btn small ts-team-btn";
      renameBtn.textContent = "保存名称";
      const newBtn = document.createElement("button");
      newBtn.type = "button";
      newBtn.className = "btn small ts-team-btn";
      newBtn.textContent = "+ 新建团队";
      const defBtn = document.createElement("button");
      defBtn.type = "button";
      defBtn.className = "btn small ts-team-btn";
      defBtn.textContent = "设为默认";
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn small danger ts-team-btn";
      delBtn.textContent = "删除团队";
      const secondary = document.createElement("div");
      secondary.className = "ts-team-secondary";
      controls.append(label, sel, name, renameBtn, newBtn);
      const hint = document.createElement("span");
      hint.className = "hint ts-team-hint";
      secondary.append(defBtn, delBtn, hint);
      bar.append(controls, secondary);
      bar.hidden = false;
      teamBarRefs = { sel, name, renameBtn, newBtn, defBtn, delBtn, hint };
      sel.addEventListener("change", () => {
        selectedTeamId = sel.value;
        window.loadTeamSync({ keepSelection: true });
      });
      renameBtn.addEventListener("click", () => _teamAction("rename"));
      newBtn.addEventListener("click", () => _teamAction("create"));
      defBtn.addEventListener("click", () => _teamAction("default"));
      delBtn.addEventListener("click", () => _teamAction("delete"));
      name.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          _teamAction("rename");
        }
      });
    }
    const refs = teamBarRefs;
    knownTeams = Array.isArray(cfg?.teams) ? cfg.teams : [];
    defaultTeamId = cfg?.default_team_id || "";
    unboundProfileCount = Number(cfg?.unbound_profile_count || 0);
    refs.sel.innerHTML = "";
    for (const t of knownTeams) {
      const opt = document.createElement("option");
      opt.value = t.team_id;
      opt.textContent = t.name + (t.is_default ? " · 默认" : "");
      refs.sel.appendChild(opt);
    }
    refs.sel.value = cfg?.team_id || selectedTeamId;
    refs.name.value = cfg?.team_name || "";
    const isDefault = Boolean(cfg?.is_default);
    const current = knownTeams.find((t) => t.team_id === cfg?.team_id);
    const profileCount = Number(current?.profile_count || 0);
    refs.defBtn.disabled = isDefault;
    refs.delBtn.disabled = isDefault || knownTeams.length <= 1 || profileCount > 0;
    refs.delBtn.title = profileCount > 0
      ? "该团队仍有窗口绑定，请先调整窗口归属"
      : (isDefault ? "默认团队不可删除" : "");
    _updateTeamHint();
  }

  function _updateTeamHint() {
    if (!teamBarRefs) return;
    const tid = selectedTeamId || teamBarRefs.sel.value;
    const current = knownTeams.find((t) => t.team_id === tid);
    const profileCount = Number(current?.profile_count || 0);
    teamBarRefs.hint.textContent = `共 ${knownTeams.length} 个团队 · 当前团队窗口数 ${profileCount}`;
  }

  async function _teamAction(kind) {
    const refs = teamBarRefs;
    if (!refs) return;
    try {
      if (kind === "create") {
        const created = await api("/sync/teams", { method: "POST", body: JSON.stringify({}) });
        selectedTeamId = created.team_id;
        _renderTeamBar(created);
        _applyConfigToForm(created);
        toast("已新建团队，可修改名称并配置存储后保存");
        refs.name.focus();
        refs.name.select();
        await refreshTeamSyncStatus(true);
        return;
      }
      if (kind === "rename") {
        const name = (refs.name.value || "").trim();
        if (!name) return toast("团队名称不能为空", true);
        const saved = await api(`/sync/teams/${encodeURIComponent(selectedTeamId)}`, {
          method: "PUT",
          body: JSON.stringify({ name }),
        });
        _renderTeamBar(saved);
        toast("团队已重命名");
        await refreshTeamSyncStatus(true);
        return;
      }
      if (kind === "default") {
        try {
          const fresh = await api(_withTeam("/sync/config"));
          if (fresh && "unbound_profile_count" in fresh) {
            unboundProfileCount = Number(fresh.unbound_profile_count || 0);
          }
          if (Array.isArray(fresh?.teams)) knownTeams = fresh.teams;
        } catch (_) { /* fall back to last known count */ }
        const teamName = (refs.name.value || "").trim() || "该团队";
        const ok = await askConfirm({
          title: "设为默认团队",
          text: `设为默认后，未绑定窗口（${unboundProfileCount} 个）将改为跟随「${teamName}」，同步时会推送到该团队存储。确认吗？`,
          okText: "设为默认",
        });
        if (!ok) return;
        await api(`/sync/teams/${encodeURIComponent(selectedTeamId)}/default`, { method: "POST" });
        toast("已设为默认团队");
        await window.loadTeamSync({ keepSelection: true });
        return;
      }
      if (kind === "delete") {
        const ok = await askConfirm({
          title: "删除团队",
          text: "删除后该团队的存储配置与本地同步记录将被移除；已推送到云端的文件不会被删除。",
          okText: "删除团队",
          danger: true,
        });
        if (!ok) return;
        await api(`/sync/teams/${encodeURIComponent(selectedTeamId)}`, { method: "DELETE" });
        selectedTeamId = "";
        toast("团队已删除");
        await window.loadTeamSync();
      }
    } catch (err) {
      toast(err.message, true);
      await refreshTeamSyncStatus(true);
    }
  }

  function _renderProfileBindings(status) {
    const box = $("tsBindBox");
    if (!box) return;
    const teams = Array.isArray(status?.teams) ? status.teams : [];
    if (!teams.length) {
      box.hidden = true;
      return;
    }
    if (!bindBoxRefs) {
      box.className = "ts-locks-box ts-bind-box";
      const head = document.createElement("div");
      head.className = "ts-locks-head ts-bind-head";
      const title = document.createElement("strong");
      title.textContent = "窗口团队归属";
      const hint = document.createElement("span");
      hint.className = "hint";
      hint.textContent = "未绑定的窗口跟随默认团队；运行中的窗口需先关闭再更改";
      head.append(title, hint);
      const list = document.createElement("div");
      list.className = "ts-locks-list ts-bind-list";
      box.append(head, list);
      bindBoxRefs = { list };
    }
    const profiles = Array.isArray(state?.profiles) ? state.profiles : [];
    const bindings = status?.bindings || {};
    const defTeam = teams.find((t) => t.is_default);
    const defLabel = defTeam ? `跟随默认团队 · ${defTeam.name}` : "跟随默认团队";
    const list = bindBoxRefs.list;
    list.innerHTML = "";
    if (!profiles.length) {
      const empty = document.createElement("div");
      empty.className = "hint";
      empty.textContent = "暂无本地窗口";
      list.appendChild(empty);
    }
    for (const p of profiles) {
      const row = document.createElement("div");
      row.className = "ts-lock-item ts-bind-row";
      const info = document.createElement("div");
      info.className = "ts-bind-info";
      const strong = document.createElement("strong");
      strong.textContent = p.name || p.id;
      info.appendChild(strong);
      if (p.status === "running") {
        const runTag = document.createElement("span");
        runTag.className = "muted ts-bind-running";
        runTag.textContent = "运行中";
        info.appendChild(runTag);
      }
      const sel = document.createElement("select");
      sel.className = "select ts-bind-select";
      sel.setAttribute("aria-label", "选择同步团队");
      const defOpt = document.createElement("option");
      defOpt.value = "";
      defOpt.textContent = defLabel;
      sel.appendChild(defOpt);
      for (const t of teams) {
        const opt = document.createElement("option");
        opt.value = t.team_id;
        opt.textContent = t.name + (t.enabled ? "" : " · 未启用同步");
        sel.appendChild(opt);
      }
      sel.value = bindings[p.id] || "";
      sel.disabled = p.status === "running";
      sel.onchange = async () => {
        const teamId = sel.value || null;
        sel.disabled = true;
        try {
          if (teamId) {
            await api(`/sync/profiles/${encodeURIComponent(p.id)}/team`, {
              method: "PUT",
              body: JSON.stringify({ team_id: teamId }),
            });
          } else {
            await api(`/sync/profiles/${encodeURIComponent(p.id)}/team`, { method: "DELETE" });
          }
          toast("已更新窗口的团队归属");
          await refreshTeamSyncStatus(true);
        } catch (err) {
          toast(err.message, true);
          sel.disabled = false;
          sel.value = bindings[p.id] || "";
        }
      };
      row.append(info, sel);
      list.appendChild(row);
    }
    box.hidden = false;
  }

  function _renderStatusPill(cfg) {
    const pill = $("tsStatusPill");
    if (!pill) return;
    if (!cfg?.enabled) {
      pill.textContent = "未开启 · 纯本地模式";
      pill.className = "agent-pill";
      return;
    }
    const labelMap = { s3: "S3 兼容", webdav: "WebDAV", local: "共享目录" };
    pill.textContent = `已开启 · ${labelMap[cfg.provider] || cfg.provider}`;
    pill.className = "agent-pill ok";
  }

  function _collectFormPayload() {
    return {
      enabled: $("tsEnabled")?.value === "true",
      provider: currentProvider,
      member_name: ($("tsMemberName")?.value || "").trim(),
      passphrase: ($("tsPassphrase")?.value || "").trim() || undefined,
      prefix: ($("tsPrefix")?.value || "").trim() || "moltskin-team",
      s3_endpoint: ($("tsS3Endpoint")?.value || "").trim(),
      s3_bucket: ($("tsS3Bucket")?.value || "").trim(),
      s3_region: ($("tsS3Region")?.value || "").trim() || "auto",
      s3_access_key: ($("tsS3AccessKey")?.value || "").trim(),
      s3_secret_key: ($("tsS3SecretKey")?.value || "").trim() || undefined,
      s3_path_style: Boolean($("tsS3PathStyle")?.checked),
      webdav_url: ($("tsWebdavUrl")?.value || "").trim(),
      webdav_user: ($("tsWebdavUser")?.value || "").trim(),
      webdav_password: ($("tsWebdavPass")?.value || "").trim() || undefined,
      local_dir: ($("tsLocalDir")?.value || "").trim(),
      auto_lock_pull: Boolean($("tsAutoLockPull")?.checked),
      auto_push_on_close: Boolean($("tsAutoPushClose")?.checked),
      warn_cross_os: Boolean($("tsWarnCrossOs")?.checked),
    };
  }

  function _applyConfigToForm(cfg) {
    if (!cfg) return;
    if ($("tsEnabled")) $("tsEnabled").value = cfg.enabled ? "true" : "false";
    if ($("tsEnabledSwitch")) $("tsEnabledSwitch").setAttribute("aria-checked", cfg.enabled ? "true" : "false");
    _setProviderUI(cfg.provider || "s3");
    if ($("tsMemberName")) $("tsMemberName").value = cfg.member_name || "";
    if ($("tsPassphrase")) {
      $("tsPassphrase").value = "";
      $("tsPassphrase").placeholder = cfg.has_passphrase
        ? "已保存团队加密口令（留空保持不变）"
        : "至少 4 位；所有成员填相同口令";
    }
    if ($("tsPrefix")) $("tsPrefix").value = cfg.prefix || "moltskin-team";
    if ($("tsS3Endpoint")) $("tsS3Endpoint").value = cfg.s3_endpoint || "";
    if ($("tsS3Bucket")) $("tsS3Bucket").value = cfg.s3_bucket || "";
    if ($("tsS3Region")) $("tsS3Region").value = cfg.s3_region || "auto";
    if ($("tsS3AccessKey")) $("tsS3AccessKey").value = cfg.s3_access_key || "";
    if ($("tsS3SecretKey")) {
      $("tsS3SecretKey").value = "";
      $("tsS3SecretKey").placeholder = cfg.has_s3_secret_key ? "已保存 Secret Key（留空保持不变）" : "Secret Access Key";
    }
    if ($("tsS3PathStyle")) $("tsS3PathStyle").checked = cfg.s3_path_style !== false;
    if ($("tsWebdavUrl")) $("tsWebdavUrl").value = cfg.webdav_url || "";
    if ($("tsWebdavUser")) $("tsWebdavUser").value = cfg.webdav_user || "";
    if ($("tsWebdavPass")) {
      $("tsWebdavPass").value = "";
      $("tsWebdavPass").placeholder = cfg.has_webdav_password ? "已保存密码（留空保持不变）" : "WebDAV 密码 / 应用密码";
    }
    if ($("tsLocalDir")) $("tsLocalDir").value = cfg.local_dir || "";
    if ($("tsAutoLockPull")) $("tsAutoLockPull").checked = cfg.auto_lock_pull !== false;
    if ($("tsAutoPushClose")) $("tsAutoPushClose").checked = cfg.auto_push_on_close !== false;
    if ($("tsWarnCrossOs")) $("tsWarnCrossOs").checked = cfg.warn_cross_os !== false;
    _renderStatusPill(cfg);
  }

  function _setWinSyncLabel(teamName, multi) {
    const btn = $("winTeamSyncBtn");
    if (!btn) return;
    const name = String(teamName || "").trim();
    const showTeam = Boolean(multi && name);
    btn.title = showTeam ? `立即执行团队云端双向同步 · ${name}` : "立即执行团队云端双向同步";
    let label = btn.querySelector(".ts-win-sync-label");
    if (!label) {
      const svg = btn.querySelector("svg");
      btn.replaceChildren();
      if (svg) btn.appendChild(svg);
      label = document.createElement("span");
      label.className = "ts-win-sync-label";
      btn.appendChild(label);
    }
    label.textContent = showTeam ? `云同步 · ${name}` : "云同步";
  }

  function _renderStatusDetails(status) {
    const enabled = Boolean(status?.enabled);
    _setWinSyncLabel(status?.team_name, Array.isArray(status?.teams) && status.teams.length > 1);
    if ($("winTeamSyncBtn")) $("winTeamSyncBtn").hidden = !enabled;

    // Meta summary pills
    const metaEl = $("tsMetaSummary");
    const locks = Object.values(status?.locks || {}).filter((l) => l && l.active);
    const conflicts = Array.isArray(status?.conflicts) ? status.conflicts : [];
    if (metaEl) {
      metaEl.hidden = !enabled;
      if (enabled) {
        const pills = [
          `<span class="ti-pill">团队 · ${esc(status.team_name || "")}</span>`,
          `<span class="ti-pill">本机：${esc(status.member_name || "")} (${esc(status.current_os || "")})</span>`,
          `<span class="ti-pill ok">已同步窗口 ${status.synced_count || 0}</span>`,
          `<span class="ti-pill ${locks.length ? "warn" : ""}">云端活跃锁 ${locks.length}</span>`,
        ];
        if (conflicts.length) pills.push(`<span class="ti-pill err">冲突/异常 ${conflicts.length}</span>`);
        if (status.remote_error) pills.push(`<span class="ti-pill err">连接异常：${esc(status.remote_error)}</span>`);
        metaEl.innerHTML = pills.join("");
      }
    }

    // Conflicts list
    const cBox = $("tsConflictsBox");
    const cList = $("tsConflictsList");
    const nameMap = new Map((state?.profiles || []).map((p) => [p.id, p.name]));
    if (cBox && cList) {
      cBox.hidden = !enabled || conflicts.length === 0;
      cList.innerHTML = cBox.hidden ? "" : conflicts.map((c) => {
        const pname = nameMap.get(c.profile_id) || c.profile_id;
        const blocked = status.profiles?.[c.profile_id]?.needs_review;
        return `<div class="ts-lock-item">
          <div>
            <strong>${esc(pname)}</strong>
            <div class="muted" style="font-size:11.5px;margin-top:2px;color:#b91c1c">${esc(c.message)}</div>
          </div>
          <div style="display:flex;gap:6px;flex:none">
            <button class="btn small" type="button" data-ts-resolve-pull="${esc(c.profile_id)}">以云端为准</button>
            <button class="btn small danger" type="button" data-ts-resolve-push="${esc(c.profile_id)}" ${blocked ? 'disabled title="请先检查窗口并从面板关闭"' : ""}>以本机覆盖</button>
          </div>
        </div>`;
      }).join("");
    }

    // Active locks list
    const box = $("tsLocksBox");
    const listEl = $("tsLocksList");
    if (box && listEl) {
      box.hidden = !enabled || locks.length === 0;
      listEl.innerHTML = box.hidden ? "" : locks.map((lk) => {
        const pname = nameMap.get(lk.profile_id) || lk.profile_id;
        const who = lk.held_by_me ? `${lk.holder}（本机）` : lk.holder;
        return `<div class="ts-lock-item">
          <div>
            <strong>${esc(pname)}</strong>
            <span class="muted" style="margin-left:8px">占用人：${esc(who)} · ${esc(lk.host_os || "")} · ${lk.age_sec || 0} 秒前活跃</span>
          </div>
          <button class="btn small danger" type="button" data-ts-unlock="${esc(lk.profile_id)}" data-lock-token="${esc(lk.lock_token || "")}">强制释放锁</button>
        </div>`;
      }).join("");
    }

    _ensureLockPoller(enabled);
  }

  function _anyTeamEnabled() {
    const st = window.__teamSyncStatus;
    return Boolean(st?.enabled) || Boolean((st?.teams || []).some((t) => t.enabled));
  }

  function _ensureLockPoller(enabled) {
    const anyEnabled = Boolean(enabled) || _anyTeamEnabled();
    if (anyEnabled && !pollTimer) {
      pollTimer = setInterval(() => {
        if (!document.hidden && _anyTeamEnabled()) {
          refreshTeamSyncStatus(true);
        }
      }, 30000);
    } else if (!anyEnabled && pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  async function refreshTeamSyncStatus(silent = true) {
    try {
      const st = await api(_withTeam("/sync/status"));
      window.__teamSyncStatus = st || { enabled: false, locks: {}, profiles: {}, conflicts: [] };
      if (Array.isArray(st?.teams)) {
        knownTeams = st.teams;
        defaultTeamId = st.default_team_id || defaultTeamId;
      }
      if (st && typeof st.unbound_profile_count !== "undefined") {
        unboundProfileCount = Number(st.unbound_profile_count || 0);
      }
      _updateTeamHint();
      _renderStatusDetails(window.__teamSyncStatus);
      _renderProfileBindings(window.__teamSyncStatus);
      if (state?.page === "windows" && typeof renderList === "function") {
        renderList();
      }
      return window.__teamSyncStatus;
    } catch (err) {
      if (!silent) toast(err.message, true);
      return window.__teamSyncStatus;
    }
  }

  window.loadTeamSync = async function loadTeamSync() {
    try {
      let cfg = await api("/sync/config");
      const teams = Array.isArray(cfg?.teams) ? cfg.teams : [];
      let target = selectedTeamId;
      if (!target || !teams.some((t) => t.team_id === target)) {
        target = cfg.default_team_id || cfg.team_id || "";
      }
      if (target && target !== cfg.team_id) {
        cfg = await api(`/sync/config?team_id=${encodeURIComponent(target)}`);
      }
      selectedTeamId = cfg.team_id || target;
      if (!state?.profiles?.length) {
        try {
          const list = await api("/profiles");
          if (Array.isArray(list?.items)) state.profiles = list.items;
        } catch (_) { /* profiles load is optional for the team panel */ }
      }
      _renderTeamBar(cfg);
      _applyConfigToForm(cfg);
      await refreshTeamSyncStatus(true);
    } catch (err) {
      if ($("tsActionMsg")) $("tsActionMsg").textContent = `读取团队配置失败：${err.message}`;
    }
  };

  window.teamSyncRowBadge = function teamSyncRowBadge(p) {
    const st = window.__teamSyncStatus;
    if (!st || !p?.id) return "";
    const parts = [];
    const teams = Array.isArray(st.teams) ? st.teams : [];
    const explicit = (st.bindings && st.bindings[p.id]) || "";
    const effectiveTeam = explicit || st.default_team_id || st.team_id || "";
    if (teams.length > 1) {
      const team = teams.find((t) => t.team_id === effectiveTeam);
      if (team) {
        parts.push(`<span class="ti-pill" title="同步团队 · ${esc(team.name)}${team.enabled ? "" : " · 未启用同步"}">${esc(team.name)}</span>`);
      }
    }
    const eligible = typeof window.teamSyncEnabledForProfile === "function"
      ? window.teamSyncEnabledForProfile(p)
      : Boolean(st.enabled);
    if (!eligible) return parts.join("");
    // Locks and conflicts in the status payload belong to the currently selected team.
    if (effectiveTeam === st.team_id) {
      const lk = st.locks?.[p.id];
      if (lk && lk.active && !lk.held_by_me) {
        parts.push(`<span class="ts-lock-pill" title="正由团队成员 ${esc(lk.holder)} 使用中（${lk.age_sec || 0} 秒前活跃）">🔒 ${esc(lk.holder)} 使用中</span>`);
      }
      const pState = st.profiles?.[p.id];
      if (pState?.last_error) {
        const label = pState.needs_review ? "同步待确认" : "同步冲突";
        parts.push(`<span class="ts-conflict-pill" title="${esc(pState.last_error)}">⚠ ${label}</span>`);
      }
    }
    return parts.join("");
  };

  window.teamSyncNow = async function teamSyncNow(allowCrossOs = false, approvedCrossOs = null) {
    const btns = [$("tsSyncNowBtn"), $("winTeamSyncBtn")].filter(Boolean);
    btns.forEach((b) => { b.disabled = true; });
    if ($("tsActionMsg")) $("tsActionMsg").textContent = "正在执行团队三路双向同步…";
    let pendingCrossOs = [];
    try {
      const body = { allow_cross_os: Boolean(allowCrossOs) };
      if (selectedTeamId) body.team_id = selectedTeamId;
      if (Array.isArray(approvedCrossOs) && approvedCrossOs.length) {
        body.approved_cross_os = approvedCrossOs;
      }
      const res = await api("/sync/now", {
        method: "POST",
        body: JSON.stringify(body),
      });
      pendingCrossOs = Array.isArray(res.cross_os_pending) ? res.cross_os_pending : [];
      const parts = [
        `拉取 ${res.pulled || 0}`,
        `推送 ${res.pushed || 0}`,
      ];
      if (res.unchanged) parts.push(`无变化 ${res.unchanged}`);
      if (pendingCrossOs.length) parts.push(`跨系统待确认 ${pendingCrossOs.length}`);
      if (res.conflicts?.length) parts.push(`冲突 ${res.conflicts.length}`);
      if (res.skipped_locked) parts.push(`占用跳过 ${res.skipped_locked}`);
      if (res.errors?.length) parts.push(`异常 ${res.errors.length}`);
      const msg = `同步完成：${parts.join("，")}`;
      if ($("tsActionMsg")) $("tsActionMsg").textContent = msg;
      toast(msg, Boolean(pendingCrossOs.length || res.conflicts?.length || res.errors?.length));
      await Promise.all([
        refreshTeamSyncStatus(true),
        typeof refresh === "function" ? refresh({ silent: true }) : Promise.resolve(),
      ]);
    } catch (err) {
      if ($("tsActionMsg")) $("tsActionMsg").textContent = `同步失败：${err.message}`;
      toast(err.message, true);
    } finally {
      btns.forEach((b) => { b.disabled = false; });
    }
    if (pendingCrossOs.length && !allowCrossOs && !Array.isArray(approvedCrossOs)) {
      const preview = pendingCrossOs
        .slice(0, 5)
        .map((item) => `· ${esc(item.name || item.profile_id)}（${esc(item.origin_os || "未知")} → ${esc(item.current_os || "当前")}）`)
        .join("<br>");
      const more = pendingCrossOs.length > 5 ? `<br>…等共 ${pendingCrossOs.length} 个窗口` : "";
      const ok = await askConfirm({
        title: "跨系统指纹风险提示",
        text: `以下 ${pendingCrossOs.length} 个云端窗口来自其他操作系统，尚未写入本地：<br>${preview}${more}<br>跨系统打开可能导致字体与渲染指纹差异，确认仍要拉取吗？`,
        okText: "仍要同步",
      });
      if (ok) {
        return window.teamSyncNow(
          false,
          pendingCrossOs.map((item) => ({
            profile_id: item.profile_id,
            remote_rev: Number(item.remote_rev || 0),
          })),
        );
      }
    }
  };

  window.teamSyncPushProfile = async function teamSyncPushProfile(profileId, force = false) {
    try {
      const path = `/sync/profiles/${encodeURIComponent(profileId)}`;
      let expectedRevision;
      if (force) {
        const remote = await api(`${path}/revision`);
        expectedRevision = remote.revision;
        const version = expectedRevision ? `v${expectedRevision}（${esc(remote.updated_by || "成员")}）` : "暂无版本";
        const ok = await askConfirm({
          title: "确认以本机覆盖云端",
          text: `当前云端为 ${version}，确定用本机配置和 Cookie 覆盖吗？`,
          okText: "覆盖云端",
          danger: true,
        });
        if (!ok) return;
      }
      const res = await api(`${path}/push`, {
        method: "POST",
        body: JSON.stringify({ force: Boolean(force), expected_revision: expectedRevision }),
      });
      toast(`已加密推送「${res.name}」（v${res.revision}）`);
      await refreshTeamSyncStatus(true);
    } catch (err) {
      if (err.code === "SYNC_CONFLICT" && !force) return window.teamSyncPushProfile(profileId, true);
      if (err.code === "SYNC_CONFLICT") await refreshTeamSyncStatus(true);
      toast(err.message, true);
    }
  };

  window.teamSyncPullProfile = async function teamSyncPullProfile(profileId, allowCrossOs = false) {
    try {
      const res = await api(`/sync/profiles/${encodeURIComponent(profileId)}/pull`, {
        method: "POST",
        body: JSON.stringify({ allow_cross_os: Boolean(allowCrossOs) }),
      });
      toast(`已拉取「${res.name}」（v${res.revision}，还原 ${res.cookies_applied || 0} 条 Cookie）`);
      await Promise.all([refreshTeamSyncStatus(true), typeof refresh === "function" ? refresh({ silent: true }) : Promise.resolve()]);
    } catch (err) {
      if (err.code === "CROSS_OS_MISMATCH" && !allowCrossOs) {
        const ok = await askConfirm({
          title: "跨系统指纹风险提示",
          text: `${esc(err.message)}`,
          okText: "仍要拉取",
        });
        if (!ok) return;
        return window.teamSyncPullProfile(profileId, true);
      }
      toast(err.message, true);
    }
  };

  // Wire provider segmented tabs & S3 quick presets
  document.querySelectorAll("#tsProviderSeg [data-ts-provider]").forEach((btn) => {
    btn.addEventListener("click", () => _setProviderUI(btn.dataset.tsProvider));
  });
  document.querySelectorAll("#teamSyncPanelCard [data-ts-s3-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = S3_PRESETS[btn.dataset.tsS3Preset];
      if (!p) return;
      _setProviderUI("s3");
      if ($("tsS3Endpoint")) $("tsS3Endpoint").placeholder = p.endpointHint;
      if ($("tsS3Region")) $("tsS3Region").value = p.region;
      if ($("tsS3PathStyle")) $("tsS3PathStyle").checked = p.pathStyle;
      if ($("tsActionMsg")) $("tsActionMsg").textContent = `已套用 ${p.label} 参数模板，填入 Endpoint、Bucket 与 Key 即可测试连通。`;
    });
  });

  // Password eye toggles
  document.querySelectorAll("#teamSyncPanelCard [data-ts-eye]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const inp = $(btn.dataset.tsEye);
      if (!inp) return;
      inp.type = inp.type === "password" ? "text" : "password";
    });
  });

  if ($("tsSaveBtn")) {
    $("tsSaveBtn").onclick = async () => {
      const btn = $("tsSaveBtn");
      btn.disabled = true;
      try {
        const saved = await api(_withTeam("/sync/config"), {
          method: "PUT",
          body: JSON.stringify(_collectFormPayload()),
        });
        _renderTeamBar(saved);
        _applyConfigToForm(saved);
        if ($("tsActionMsg")) $("tsActionMsg").textContent = saved.enabled ? "团队协作配置已保存并启用。" : "团队协作配置已保存（当前为纯本地模式）。";
        toast("团队协作配置已保存");
        await refreshTeamSyncStatus(true);
      } catch (err) {
        if ($("tsActionMsg")) $("tsActionMsg").textContent = `保存失败：${err.message}`;
        toast(err.message, true);
      } finally {
        btn.disabled = false;
      }
    };
  }

  if ($("tsTestBtn")) {
    $("tsTestBtn").onclick = async () => {
      const btn = $("tsTestBtn");
      btn.disabled = true;
      if ($("tsActionMsg")) $("tsActionMsg").textContent = "正在测试存储读写和占用锁…";
      try {
        const res = await api(_withTeam("/sync/test"), {
          method: "POST",
          body: JSON.stringify(_collectFormPayload()),
        });
        const msg = `存储读写与${res.provider === "local" ? "本机文件锁" : "条件写入"}测试通过（${res.latency_ms} ms）`;
        if ($("tsActionMsg")) $("tsActionMsg").textContent = msg;
        toast(msg);
      } catch (err) {
        if ($("tsActionMsg")) $("tsActionMsg").textContent = `连通测试失败：${err.message}`;
        toast(err.message, true);
      } finally {
        btn.disabled = false;
      }
    };
  }

  if ($("tsSyncNowBtn")) $("tsSyncNowBtn").onclick = () => window.teamSyncNow();
  if ($("winTeamSyncBtn")) $("winTeamSyncBtn").onclick = () => window.teamSyncNow();
  if ($("tsRefreshLocksBtn")) $("tsRefreshLocksBtn").onclick = () => refreshTeamSyncStatus(false);

  if ($("tsConflictsList")) {
    $("tsConflictsList").addEventListener("click", async (e) => {
      const pullBtn = e.target.closest("[data-ts-resolve-pull]");
      if (pullBtn) return window.teamSyncPullProfile(pullBtn.dataset.tsResolvePull, false);
      const pushBtn = e.target.closest("[data-ts-resolve-push]");
      if (pushBtn) return window.teamSyncPushProfile(pushBtn.dataset.tsResolvePush, true);
    });
  }

  if ($("tsLocksList")) {
    $("tsLocksList").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-ts-unlock]");
      if (!btn) return;
      const pid = btn.dataset.tsUnlock;
      const expectedToken = btn.dataset.lockToken;
      const ok = await askConfirm({
        title: "强制释放占用锁",
        text: "请确认对方已关闭该窗口或设备已离线；强制释放后本机将可打开此窗口。",
        okText: "强制释放",
        danger: true,
      });
      if (!ok) return;
      try {
        const result = await api(`/sync/profiles/${encodeURIComponent(pid)}/unlock`, {
          method: "POST",
          body: JSON.stringify({ force: true, expected_token: expectedToken || undefined }),
        });
        toast(result.released ? "已强制释放占用锁" : "窗口占用已变更，请重新确认", !result.released);
      } catch (err) {
        toast(err.message, true);
      } finally {
        await refreshTeamSyncStatus(true);
      }
    });
  }

  // Team invite export / import (with inline fallback box)
  if ($("tsExportInviteBtn")) {
    $("tsExportInviteBtn").onclick = async () => {
      try {
        const res = await api(_withTeam("/sync/invite/export"), { method: "POST" });
        const code = res.invite_code || "";
        if ($("tsInviteOutInput")) $("tsInviteOutInput").value = code;
        if ($("tsInviteOutBox")) $("tsInviteOutBox").hidden = !code;
        try {
          if (navigator.clipboard && code) await navigator.clipboard.writeText(code);
          toast("已生成并复制团队加密邀请码，发给同事并告知口令即可接入");
        } catch {
          toast("已生成团队邀请码，请从下方输入框复制");
        }
        if ($("tsActionMsg")) $("tsActionMsg").textContent = "已生成团队加密邀请码（不含明文口令）。";
      } catch (err) {
        toast(err.message, true);
      }
    };
  }
  if ($("tsInviteOutClose")) $("tsInviteOutClose").onclick = () => { if ($("tsInviteOutBox")) $("tsInviteOutBox").hidden = true; };
  if ($("tsInviteOutCopy")) {
    $("tsInviteOutCopy").onclick = async () => {
      const val = $("tsInviteOutInput")?.value || "";
      if (!val) return;
      try {
        await navigator.clipboard.writeText(val);
        toast("已复制邀请码");
      } catch {
        $("tsInviteOutInput").select();
        document.execCommand("copy");
        toast("已复制邀请码");
      }
    };
  }

  if ($("tsImportInviteBtn")) {
    $("tsImportInviteBtn").onclick = () => {
      if ($("tiInviteCodeInput")) $("tiInviteCodeInput").value = "";
      if ($("tiInvitePassInput")) $("tiInvitePassInput").value = "";
      if ($("tiInviteMemberInput")) $("tiInviteMemberInput").value = $("tsMemberName")?.value || "";
      if ($("tiInviteErr")) { $("tiInviteErr").hidden = true; $("tiInviteErr").textContent = ""; }
      openModal("teamInviteMask");
    };
  }

  if ($("tiInviteJoinBtn")) {
    $("tiInviteJoinBtn").onclick = async () => {
      const btn = $("tiInviteJoinBtn");
      const errEl = $("tiInviteErr");
      if (errEl) errEl.hidden = true;
      btn.disabled = true;
      try {
        const saved = await api("/sync/invite/import", {
          method: "POST",
          body: JSON.stringify({
            invite_code: ($("tiInviteCodeInput")?.value || "").trim(),
            passphrase: ($("tiInvitePassInput")?.value || "").trim(),
            member_name: ($("tiInviteMemberInput")?.value || "").trim(),
          }),
        });
        selectedTeamId = saved.team_id || selectedTeamId;
        _renderTeamBar(saved);
        _applyConfigToForm(saved);
        closeModal("teamInviteMask");
        toast("已接入团队，可点击「立即双向同步」拉取窗口");
        await refreshTeamSyncStatus(true);
      } catch (err) {
        if (errEl) { errEl.textContent = err.message; errEl.hidden = false; }
      } finally {
        btn.disabled = false;
      }
    };
  }

  // .mskin Encrypted Profile Bundle Export / Import
  window.openBundleExportModal = function openBundleExportModal(profileId = "") {
    const sel = $("beProfileSelect");
    if (sel) {
      const items = (state?.profiles || []).filter((p) => p.status !== "running");
      sel.innerHTML = items.length
        ? items.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("")
        : `<option value="">暂无已关闭的可导出窗口</option>`;
      if (profileId && items.some((p) => p.id === profileId)) sel.value = profileId;
    }
    if ($("bePassInput")) $("bePassInput").value = "";
    if ($("beIncludeState")) $("beIncludeState").checked = true;
    if ($("beErr")) { $("beErr").hidden = true; $("beErr").textContent = ""; }
    openModal("bundleExportMask");
  };

  window.openBundleImportModal = function openBundleImportModal() {
    if ($("biFileInput")) $("biFileInput").value = "";
    if ($("biPassInput")) $("biPassInput").value = "";
    if ($("biModeSelect")) $("biModeSelect").value = "new";
    if ($("biErr")) { $("biErr").hidden = true; $("biErr").textContent = ""; }
    openModal("bundleImportMask");
  };

  if ($("tsExportBundleBtn")) $("tsExportBundleBtn").onclick = () => window.openBundleExportModal();
  if ($("tsImportBundleBtn")) $("tsImportBundleBtn").onclick = () => window.openBundleImportModal();

  if ($("beExportGoBtn")) {
    $("beExportGoBtn").onclick = async () => {
      const btn = $("beExportGoBtn");
      const errEl = $("beErr");
      const pid = $("beProfileSelect")?.value || "";
      const passphrase = ($("bePassInput")?.value || "").trim();
      const includeState = Boolean($("beIncludeState")?.checked);
      if (errEl) errEl.hidden = true;
      if (!pid) {
        if (errEl) { errEl.textContent = "请选择一个已关闭的窗口"; errEl.hidden = false; }
        return;
      }
      if (passphrase.length < 4) {
        if (errEl) { errEl.textContent = "加密口令至少需要 4 位字符"; errEl.hidden = false; }
        return;
      }
      btn.disabled = true;
      try {
        const res = await fetch(`/api/v1/sync/profiles/${encodeURIComponent(pid)}/export-bundle`, {
          method: "POST",
          headers: _authHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({ passphrase, include_state: includeState }),
        });
        if (!res.ok) {
          let msg = `导出失败 (${res.status})`;
          try { const j = await res.json(); msg = j?.error?.message || j?.detail?.message || msg; } catch { /* ignore */ }
          throw new Error(msg);
        }
        const blob = await res.blob();
        let filename = `${pid}.mskin`;
        const disp = res.headers.get("content-disposition") || "";
        const mUtf = disp.match(/filename\*=UTF-8''([^;]+)/i);
        if (mUtf) { try { filename = decodeURIComponent(mUtf[1]); } catch { /* ignore */ } }
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 2500);
        closeModal("bundleExportMask");
        toast(`已导出加密迁移包：${filename}`);
      } catch (err) {
        if (errEl) { errEl.textContent = err.message; errEl.hidden = false; }
      } finally {
        btn.disabled = false;
      }
    };
  }

  async function _doImportBundle(allowCrossOs) {
    const file = $("biFileInput")?.files?.[0];
    const passphrase = ($("biPassInput")?.value || "").trim();
    const mode = $("biModeSelect")?.value || "new";
    if (!file) throw new Error("请先选择 .mskin 迁移包文件");
    if (passphrase.length < 4) throw new Error("请输入解密口令");
    const fd = new FormData();
    fd.append("file", file, file.name);
    fd.append("passphrase", passphrase);
    fd.append("mode", mode);
    fd.append("allow_cross_os", allowCrossOs ? "true" : "false");
    const res = await fetch("/api/v1/sync/import-bundle", {
      method: "POST",
      headers: _authHeaders(),
      body: fd,
    });
    const text = await res.text();
    let payload = null;
    try { payload = text ? JSON.parse(text) : null; } catch { payload = null; }
    if (!res.ok) {
      const errObj = payload?.error || payload?.detail || {};
      const err = new Error(errObj.message || `导入失败 (${res.status})`);
      err.code = errObj.code || "";
      throw err;
    }
    return payload?.data ?? payload;
  }

  if ($("biImportGoBtn")) {
    $("biImportGoBtn").onclick = async () => {
      const btn = $("biImportGoBtn");
      const errEl = $("biErr");
      if (errEl) errEl.hidden = true;
      btn.disabled = true;
      try {
        let data;
        try {
          data = await _doImportBundle(false);
        } catch (err) {
          if (err.code === "CROSS_OS_MISMATCH") {
            const ok = await askConfirm({
              title: "跨系统指纹风险提示",
              text: esc(err.message),
              okText: "继续导入",
            });
            if (!ok) return;
            data = await _doImportBundle(true);
          } else {
            throw err;
          }
        }
        closeModal("bundleImportMask");
        toast(`已还原窗口「${data.name}」（Cookie ${data.cookies_applied || 0} 条）`);
        await Promise.all([
          typeof refresh === "function" ? refresh({ silent: true }) : Promise.resolve(),
          typeof refreshProxies === "function" ? refreshProxies() : Promise.resolve(),
        ]);
      } catch (err) {
        if (errEl) { errEl.textContent = err.message; errEl.hidden = false; }
      } finally {
        btn.disabled = false;
      }
    };
  }

  setTimeout(() => { refreshTeamSyncStatus(true); }, 1000);
})();
