/* ============================================================================
 * 社媒运营工作台插件 — 7/14 天自动养号、模版管理与页面钩子入口
 * ============================================================================ */
(function initSocialWarmupAndHooks() {
  let warmupDash = null;

  function renderWarmupPage() {
    if (!warmupDash) return;
    const s = warmupDash.summary || {};
    if ($("navSocialWarmup")) {
      $("navSocialWarmup").hidden = !(s.total_plans || 0);
      $("navSocialWarmup").textContent = String(s.total_plans || 0);
    }

    const playbooks = warmupDash.playbooks || [];
    if ($("wmpTemplatesGrid")) {
      const cardsHtml = playbooks.map((tpl) => {
        const isCustom = Boolean(tpl.custom);
        const icoHtml = typeof window.bareBrandMarkHtml === "function"
          ? window.bareBrandMarkHtml(tpl.icon || tpl.platform || tpl.label, "wmp-tpl-ico is-bare", true)
          : "";
        return `<div class="wmp-tpl-card">
          <div class="wmp-tpl-top">
            ${icoHtml}
            <span class="wmp-tpl-name">${esc(tpl.label)}</span>
            ${isCustom ? `<span class="wmp-tpl-actions"><span class="ops-badge accent">自定义</span><button class="wmp-tpl-icon-btn" type="button" data-edit-tpl="${esc(tpl.key)}" title="编辑模版" aria-label="编辑模版">${icon("edit")}</button><button class="wmp-tpl-icon-btn danger" type="button" data-del-tpl="${esc(tpl.key)}" title="删除模版" aria-label="删除模版">${icon("trash")}</button></span>` : ""}
          </div>
          <div class="wmp-tpl-desc">${esc(tpl.summary || (tpl.phases && tpl.phases[0]) || "")}</div>
          <div class="wmp-tpl-foot">
            <span style="white-space:nowrap">${tpl.total_days} 天周期 · 每次 ${tpl.default_minutes} 分钟</span>
            <button class="btn small" type="button" data-use-tpl="${esc(tpl.key)}">使用模版</button>
          </div>
        </div>`;
      }).join("");
      const addCardHtml = `<button type="button" class="wmp-tpl-card is-add" data-open-custom-tpl="1">
        <div class="wmp-tpl-top">
          <span class="wmp-tpl-ico"><svg class="i" aria-hidden="true"><use href="#i-plus"/></svg></span>
          <span class="wmp-tpl-name">新建自定义养号模版</span>
        </div>
        <div class="wmp-tpl-desc">自定义所属平台、目标访问网址列表、养号周期天数、冷启动禁发帖与拟人滑动轮数</div>
      </button>`;
      $("wmpTemplatesGrid").innerHTML = cardsHtml + addCardHtml;
    }
    if ($("wmTemplate") && playbooks.length) {
      const prev = $("wmTemplate").value;
      $("wmTemplate").innerHTML = playbooks.map((tpl) =>
        `<option value="${esc(tpl.key)}">${esc(tpl.label)}（${tpl.total_days} 天${tpl.custom ? " · 自定义" : ""}）</option>`
      ).join("");
      if (playbooks.some((t) => t.key === prev)) $("wmTemplate").value = prev;
    }

    const plans = warmupDash.plans || [];
    if ($("wmpPlansCount")) $("wmpPlansCount").textContent = plans.length ? `· 共 ${plans.length} 个` : "";
    if ($("wmpPlansRows")) {
      $("wmpPlansRows").innerHTML = plans.length
        ? plans.map((w) => {
            const pct = Math.min(100, Math.round((w.current_day / Math.max(1, w.total_days)) * 100));
            const icoHtml = typeof window.bareBrandMarkHtml === "function"
              ? window.bareBrandMarkHtml(w.template_icon || w.platform, "wmp-inline-ico", true)
              : "";
            return `<tr>
              <td style="width:22%">
                <div style="font-weight:580;color:var(--text)">#${profileSeq(w.profile_id)} ${esc(w.profile_name)}</div>
                <div class="muted" style="font-size:11.5px">${esc(w.platform)}${w.account_username ? ` · ${esc(w.account_username)}` : ""}${w.proxy_country ? ` · ${esc(w.proxy_country)}` : ""}</div>
              </td>
              <td style="width:27%">
                <div style="display:flex;align-items:center;gap:6px;font-weight:550">
                  ${icoHtml}
                  <span>${esc(w.template_label)}</span>
                </div>
                <div class="muted" style="font-size:11.5px;margin-top:2px">${esc(w.niche_keywords || "推荐流自然浏览")} · ${w.daily_minutes} 分钟/次</div>
              </td>
              <td>
                <div class="wmp-prog-row">
                  <strong>第 ${w.current_day} / ${w.total_days} 天</strong>
                  <span class="wmp-prog-bar" aria-hidden="true"><span style="width:${pct}%"></span></span>
                  ${w.post_lock ? '<span class="ops-badge">冷启动禁发帖</span>' : ""}
                </div>
                <div class="muted" style="font-size:11.5px;margin-top:3px">${esc(w.progress_note || "")}</div>
              </td>
              <td style="text-align:right;white-space:nowrap">
                <button class="btn small primary" type="button" data-wmp-advance="${esc(w.id)}">执行一次</button>
                ${w.post_lock ? `<button class="btn small" type="button" data-wmp-lock="${esc(w.id)}" data-locked="1">解锁发帖</button>` : ""}
                <button class="btn small" type="button" data-wmp-del="${esc(w.id)}">移除</button>
              </td>
            </tr>`;
          }).join("")
        : `<tr><td colspan="4" class="panel-empty">暂无养号中的窗口，点击上方预置模版的「使用模版」即可添加</td></tr>`;
    }
  }

  function syncWarmupModalPreview() {
    if (!warmupDash || !$("wmTemplate") || !$("wmPhasePreview")) return;
    const tpl = (warmupDash.playbooks || []).find((p) => p.key === $("wmTemplate").value) || (warmupDash.playbooks || [])[0];
    if (tpl) {
      $("wmDailyMin").value = tpl.default_minutes || 12;
      $("wmStartDay").max = String(tpl.total_days || 14);
      if (tpl.default_keywords && $("wmKeywords") && !$("wmKeywords").value) {
        $("wmKeywords").value = tpl.default_keywords;
      }
      $("wmPhasePreview").innerHTML = (tpl.phases || []).map((ph) => `<div>· ${esc(ph)}</div>`).join("");
    }
  }

  function openWarmupCustomTplModal(editTpl = null) {
    $("warmupCustomTplForm")?.reset();
    if ($("warmupCustomTplTitle")) {
      $("warmupCustomTplTitle").textContent = editTpl ? "编辑自定义养号模版" : "新建自定义养号模版";
    }
    $("wctEditKey").value = editTpl ? editTpl.key : "";
    $("wctLabel").value = editTpl ? (editTpl.label || "") : "";
    $("wctIcon").value = editTpl ? (editTpl.icon || "custom") : "facebook";
    $("wctUrls").value = editTpl && Array.isArray(editTpl.target_urls) ? editTpl.target_urls.join("\n") : "";
    $("wctTotalDays").value = editTpl ? (editTpl.total_days || 7) : 7;
    $("wctColdDays").value = editTpl ? (editTpl.cold_start_days ?? 3) : 3;
    $("wctMinutes").value = editTpl ? (editTpl.default_minutes || 10) : 10;
    $("wctKeywords").value = editTpl ? (editTpl.default_keywords || "") : "";
    $("wctScrolls").value = editTpl ? (editTpl.scroll_steps || 3) : 3;
    $("wctSummary").value = editTpl ? (editTpl.summary || "") : "";
    openModal("warmupCustomTplMask", $("wctLabel"));
  }

  async function openWarmupEnrollModal(presetKey = "") {
    if (!warmupDash) await window.loadSocialWarmup();
    $("warmupEnrollForm").reset();
    if (presetKey && $("wmTemplate")) $("wmTemplate").value = presetKey;
    syncWarmupModalPreview();
    const sorted = (state.profiles || []).toSorted((a, b) => profileSeq(a.id) - profileSeq(b.id));
    const eligible = sorted.filter((p) => !p.store_guard_enabled);
    const activeByProfile = new Map();
    for (const pl of warmupDash?.plans || []) {
      const list = activeByProfile.get(pl.profile_id) || [];
      list.push(pl.platform || pl.template_label || pl.template_key);
      activeByProfile.set(pl.profile_id, list);
    }
    $("wmProfileGrid").innerHTML = sorted.length
      ? sorted.map((p) => {
          const guarded = Boolean(p.store_guard_enabled);
          const autoCheck = !guarded && eligible.length === 1;
          const existingTags = activeByProfile.get(p.id) || [];
          const existingSuffix = existingTags.length ? ` · 已挂 ${existingTags.join("/")}` : "";
          return `<label class="pool-check-item${guarded ? " guarded" : ""}">
            <input type="checkbox" name="wmProfId" value="${esc(p.id)}" ${guarded ? "disabled" : ""}${autoCheck ? " checked" : ""}>
            <span>#${profileSeq(p.id)} ${esc(p.name)}${guarded ? " · 店铺" : esc(existingSuffix)}</span>
          </label>`;
        }).join("")
      : `<div class="muted" style="font-size:12px">请先创建一个浏览器窗口</div>`;
    openModal("warmupEnrollMask");
  }

  window.loadSocialWarmup = async function loadSocialWarmup() {
    try {
      warmupDash = await api("/social-ops/warmup");
      renderWarmupPage();
    } catch (err) { toast(err.message, true); }
  };

  $("wmpRefreshBtn")?.addEventListener("click", () => window.loadSocialWarmup());
  $("wmpCustomTplOpenBtn")?.addEventListener("click", () => openWarmupCustomTplModal());
  $("wmTemplate")?.addEventListener("change", syncWarmupModalPreview);
  $("wmpEnrollOpenBtn")?.addEventListener("click", () => openWarmupEnrollModal());

  $("warmupCustomTplForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const editKey = $("wctEditKey").value.trim();
    const btn = $("wctSaveBtn");
    if (btn) btn.disabled = true;
    try {
      const saved = await api(editKey ? `/social-ops/warmup/templates/${encodeURIComponent(editKey)}` : "/social-ops/warmup/templates", {
        method: editKey ? "PUT" : "POST",
        body: JSON.stringify({
          label: $("wctLabel").value.trim(),
          icon: $("wctIcon").value,
          target_urls: $("wctUrls").value,
          total_days: Number($("wctTotalDays").value) || 7,
          cold_start_days: Number($("wctColdDays").value ?? 3),
          default_minutes: Number($("wctMinutes").value) || 10,
          default_keywords: $("wctKeywords").value.trim(),
          scroll_steps: Number($("wctScrolls").value) || 3,
          summary: $("wctSummary").value.trim(),
        }),
      });
      closeModal("warmupCustomTplMask");
      await window.loadSocialWarmup();
      toast(editKey ? `已更新自定义模版：${saved.label}` : `已创建自定义模版：${saved.label}`);
    } catch (err) {
      toast(err.message, true);
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  $("warmupEnrollForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const pids = [...document.querySelectorAll('input[name="wmProfId"]:checked')].map((el) => el.value);
    if (!pids.length) {
      toast("请至少勾选 1 个窗口", true);
      return;
    }
    try {
      const res = await api("/social-ops/warmup", {
        method: "POST",
        body: JSON.stringify({
          profile_ids: pids,
          template_key: $("wmTemplate").value,
          niche_keywords: $("wmKeywords").value.trim(),
          daily_minutes: Number($("wmDailyMin").value) || 12,
          current_day: Number($("wmStartDay").value) || 1,
        }),
      });
      closeModal("warmupEnrollMask");
      toast(`已添加 ${res.enrolled_count} 个养号任务`);
      window.loadSocialWarmup();
    } catch (err) { toast(err.message, true); }
  });

  $("page-social-warmup")?.addEventListener("click", async (e) => {
    const openCustomBtn = e.target.closest("[data-open-custom-tpl]");
    if (openCustomBtn) {
      openWarmupCustomTplModal();
      return;
    }
    const editTplBtn = e.target.closest("[data-edit-tpl]");
    if (editTplBtn) {
      const hit = (warmupDash?.playbooks || []).find((x) => x.key === editTplBtn.dataset.editTpl);
      if (hit) openWarmupCustomTplModal(hit);
      return;
    }
    const delTplBtn = e.target.closest("[data-del-tpl]");
    if (delTplBtn) {
      try {
        await api(`/social-ops/warmup/templates/${encodeURIComponent(delTplBtn.dataset.delTpl)}`, { method: "DELETE" });
        toast("已删除自定义养号模版");
        window.loadSocialWarmup();
      } catch (err) { toast(err.message, true); }
      return;
    }
    const tplBtn = e.target.closest("[data-use-tpl]");
    if (tplBtn) {
      openWarmupEnrollModal(tplBtn.dataset.useTpl);
      return;
    }
    const advBtn = e.target.closest("[data-wmp-advance]");
    if (advBtn) {
      const origText = advBtn.textContent;
      advBtn.disabled = true;
      advBtn.textContent = "执行中…";
      try {
        const res = await api(`/social-ops/warmup/${advBtn.dataset.wmpAdvance}/advance`, {
          method: "POST",
          body: JSON.stringify({ auto_launch_slice: true }),
        });
        toast(`已完成一次养号浏览（当前第 ${res.current_day}/${res.total_days} 天）`);
        window.loadSocialWarmup();
      } catch (err) {
        advBtn.disabled = false;
        advBtn.textContent = origText;
        toast(err.message, true);
      }
      return;
    }
    const lckBtn = e.target.closest("[data-wmp-lock]");
    if (lckBtn) {
      const nextLock = lckBtn.dataset.locked !== "1";
      try {
        await api(`/social-ops/warmup/${lckBtn.dataset.wmpLock}`, {
          method: "PATCH",
          body: JSON.stringify({ post_lock: nextLock }),
        });
        toast(nextLock ? "已开启冷启动禁发帖" : "已解锁正常发帖");
        window.loadSocialWarmup();
      } catch (err) { toast(err.message, true); }
      return;
    }
    const delBtn = e.target.closest("[data-wmp-del]");
    if (delBtn) {
      try {
        await api(`/social-ops/warmup/${delBtn.dataset.wmpDel}`, { method: "DELETE" });
        window.loadSocialWarmup();
      } catch (err) { toast(err.message, true); }
    }
  });

  if (typeof window.registerPageHooks === "function") {
    window.registerPageHooks("social-accounts", {
      open() { window.loadSocialAccountWindows?.(); },
      onRefresh() { window.loadSocialAccountWindows?.(); },
    });
    window.registerPageHooks("social-calendar", {
      open() { window.loadSocialCalendar?.(); },
      onRefresh() { window.loadSocialCalendar?.(); },
    });
    window.registerPageHooks("social-warmup", {
      open() { window.loadSocialWarmup?.(); },
      onRefresh() { window.loadSocialWarmup?.(); },
    });
    window.registerPageHooks("social-radar", {
      open() { window.loadSocialRadar?.(); },
      onRefresh() { window.loadSocialRadar?.(); },
    });
    const activePage = ["social-accounts", "social-calendar", "social-warmup", "social-radar"].find(
      (pg) => $(`page-${pg}`)?.classList.contains("active"),
    );
    if (activePage) {
      window.syncWorkspaceModeForPage?.(activePage);
      if (activePage === "social-accounts") window.loadSocialAccountWindows?.();
      else if (activePage === "social-calendar") window.loadSocialCalendar?.();
      else if (activePage === "social-warmup") window.loadSocialWarmup?.();
      else if (activePage === "social-radar") window.loadSocialRadar?.();
    }
  }
})();
