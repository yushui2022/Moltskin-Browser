/* Moltskin Cross-Border E-Commerce Workbench — Anti-Hijack Listings, Profit Calculator, VOC & Affiliates. */
(function () {
  "use strict";

  const E = window.__moltskinEcom;

  function recomputeLiveProfitCard() {
    if (!$("pfSalePrice")) return;
    const fx = Math.max(0.01, Number($("pfFxRate").value) || 7.2);
    const sale = Math.max(0, Number($("pfSalePrice").value) || 0);
    const cogsCny = Math.max(0, Number($("pfCogsCny").value) || 0);
    const legCny = Math.max(0, Number($("pfFirstLegCny").value) || 0);
    const fba = Math.max(0, Number($("pfFulfillment").value) || 0);
    const platPct = Math.max(0, Number($("pfPlatFeePct").value) || 0);
    const adPct = Math.max(0, Number($("pfAdPct").value) || 0);
    const retPct = Math.max(0, Number($("pfReturnPct").value) || 0);
    const other = Math.max(0, Number($("pfOtherCost").value) || 0);

    const landedUsd = (cogsCny + legCny) / fx;
    const fixedUsd = landedUsd + fba + other;
    const platUsd = sale * (platPct / 100);
    const adUsd = sale * (adPct / 100);
    const retUsd = sale * (retPct / 100);
    const totalCost = fixedUsd + platUsd + adUsd + retUsd;
    const netUsd = sale - totalCost;
    const netCny = netUsd * fx;
    const margin = sale > 0 ? (netUsd / sale) * 100 : 0;
    const roi = landedUsd > 0 ? (netUsd / landedUsd) * 100 : 0;
    const keepRatio = 1 - (platPct + adPct + retPct) / 100;
    const bePrice = keepRatio > 0.02 ? fixedUsd / keepRatio : 0;
    const preAdRatio = sale > 0 ? (sale - fixedUsd - platUsd - retUsd) / sale : 0;
    const beRoas = preAdRatio > 0.02 ? 1 / preAdRatio : 0;
    const maxCpa = Math.max(0, sale - fixedUsd - platUsd - retUsd);

    $("pfHeroWrap").classList.toggle("loss", netUsd < 0);
    $("pfNetUsd").textContent = `${netUsd < 0 ? "-" : ""}$${Math.abs(netUsd).toFixed(2)}`;
    $("pfNetCny").textContent = `≈ ${netCny < 0 ? "-" : ""}¥${Math.abs(netCny).toFixed(2)} / 单`;
    $("pfMarginPct").textContent = `${margin.toFixed(1)}%`;
    $("pfRoiPct").textContent = `${roi.toFixed(1)}%`;
    $("pfBreakevenPrice").textContent = `$${bePrice.toFixed(2)}`;
    $("pfBreakevenRoas").textContent = beRoas > 0 ? `${beRoas.toFixed(2)}x ($${maxCpa.toFixed(2)})` : "亏损不可投";
    $("pfCostBreakdown").textContent =
      `成本拆解：头程到岸 $${landedUsd.toFixed(2)} + 尾程 $${fba.toFixed(2)} + 平台佣金 $${platUsd.toFixed(2)} + 营销佣金 $${adUsd.toFixed(2)} + 退货损耗 $${retUsd.toFixed(2)}`;

    const badge = $("pfVerdictBadge");
    if (margin >= 20) { badge.className = "ops-badge ok"; badge.textContent = "高毛利推荐立项"; }
    else if (margin >= 10) { badge.className = "ops-badge warn"; badge.textContent = "薄利需控投流"; }
    else { badge.className = "ops-badge danger"; badge.textContent = netUsd < 0 ? "单品亏损预警" : "利润过薄慎入"; }
  }

  // Listing Anti-Hijack & Warning Letter Listeners
  $("ecomAddListingBtn")?.addEventListener("click", () => {
    $("ecomListingForm").reset();
    const nonGuarded = [...(state.profiles || [])]
      .filter((p) => !p.store_guard_enabled)
      .sort((a, b) => profileSeq(a.id) - profileSeq(b.id));
    $("elScoutProfile").innerHTML = `<option value="">不指定（公用买家侦察）</option>` +
      nonGuarded.map((p) => `<option value="${esc(p.id)}">#${profileSeq(p.id)} ${esc(p.name)}</option>`).join("");
    openModal("ecomListingMask");
  });

  $("ecomListingForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/ecommerce-ops/listings", {
        method: "POST",
        body: JSON.stringify({
          platform: $("elPlatform").value,
          sku_or_asin: $("elAsin").value.trim(),
          product_title: $("elTitle").value.trim(),
          scout_profile_id: $("elScoutProfile").value || null,
          product_url: $("elUrl").value.trim(),
          our_price: Number($("elOurPrice").value) || 0,
          buybox_price: Number($("elBuyboxPrice").value) || 0,
          seller_count: Number($("elSellerCount").value) || 1,
          hijacker_names: $("elHijackers").value.trim(),
          bsr_rank: Number($("elBsr").value) || 0,
          rating: Number($("elRating").value) || 4.8,
        }),
      });
      closeModal("ecomListingMask");
      toast("已加入防跟卖与购物车监控");
      window.loadEcommerceHub();
    } catch (err) { toast(err.message, true); }
  });

  async function loadHijackLetterModal(itemId) {
    E.activeWarningListingId = itemId;
    try {
      const brand = $("elBrandInput")?.value.trim() || "PrimeGear";
      const res = await api(`/ecommerce-ops/listings/${encodeURIComponent(itemId)}/warning-letter`, {
        method: "POST",
        body: JSON.stringify({ brand_name: brand }),
      });
      $("elChecklistBox").innerHTML = (res.checklist || []).map((c) => `<div>${esc(c)}</div>`).join("");
      $("elLetterText").value = res.letter || "";
      openModal("ecomLetterMask");
    } catch (err) { toast(err.message, true); }
  }

  $("elRegenLetterBtn")?.addEventListener("click", () => {
    if (E.activeWarningListingId) loadHijackLetterModal(E.activeWarningListingId);
  });
  $("elCopyLetterBtn")?.addEventListener("click", async () => {
    await navigator.clipboard.writeText($("elLetterText").value || "");
    toast("已复制英文 Cease & Desist 警告信全文");
  });

  $("page-ecommerce-listings")?.addEventListener("click", async (e) => {
    const letterBtn = e.target.closest("[data-ec-letter]");
    if (letterBtn) {
      await loadHijackLetterModal(letterBtn.dataset.ecLetter);
      return;
    }
    const delLst = e.target.closest("[data-ec-del-listing]");
    if (delLst) {
      try {
        await api(`/ecommerce-ops/listings/${delLst.dataset.ecDelListing}`, { method: "DELETE" });
        toast("已移除防跟卖监控条目");
        window.loadEcommerceHub();
      } catch (err) { toast(err.message, true); }
    }
  });

  // Profit & Unit Economics Calculator Listeners
  $("pfPlatform")?.addEventListener("change", () => {
    const p = E.LOCAL_FEE_PRESETS[$("pfPlatform").value];
    if (p) {
      $("pfPlatFeePct").value = p.platform_fee_pct;
      $("pfFulfillment").value = p.fulfillment_fee;
      $("pfAdPct").value = p.affiliate_or_ad_pct;
      $("pfReturnPct").value = p.return_rate_pct;
      if ($("profitPresetHint")) $("profitPresetHint").textContent = p.note;
    }
    recomputeLiveProfitCard();
  });
  $("profitCalcInputs")?.addEventListener("input", recomputeLiveProfitCard);
  $("pfFilterStage")?.addEventListener("change", () => E.renderEcommerceHub?.());

  $("pfSaveModelBtn")?.addEventListener("click", async () => {
    const skuName = $("pfSkuName").value.trim() || `${$("pfPlatform").value} 选品测算`;
    try {
      await api("/ecommerce-ops/profit-models", {
        method: "POST",
        body: JSON.stringify({
          sku_name: skuName,
          platform: $("pfPlatform").value,
          fx_rate: Number($("pfFxRate").value) || 7.2,
          sale_price: Number($("pfSalePrice").value) || 0,
          cogs_cny: Number($("pfCogsCny").value) || 0,
          first_leg_cny: Number($("pfFirstLegCny").value) || 0,
          fulfillment_fee: Number($("pfFulfillment").value) || 0,
          platform_fee_pct: Number($("pfPlatFeePct").value) || 0,
          affiliate_or_ad_pct: Number($("pfAdPct").value) || 0,
          return_rate_pct: Number($("pfReturnPct").value) || 0,
          other_cost: Number($("pfOtherCost").value) || 0,
          stage: $("pfStage").value,
        }),
      });
      $("pfSkuName").value = "";
      toast(`已将「${skuName}」保存至选品测算立项表`);
      window.loadEcommerceHub();
    } catch (err) { toast(err.message, true); }
  });

  $("page-ecommerce-profit")?.addEventListener("click", async (e) => {
    const stgBtn = e.target.closest("[data-pf-stage]");
    if (stgBtn) {
      try {
        await api(`/ecommerce-ops/profit-models/${stgBtn.dataset.pfStage}`, {
          method: "PATCH",
          body: JSON.stringify({ stage: stgBtn.dataset.next }),
        });
        window.loadEcommerceHub();
      } catch (err) { toast(err.message, true); }
      return;
    }
    const delBtn = e.target.closest("[data-pf-del]");
    if (delBtn) {
      try {
        await api(`/ecommerce-ops/profit-models/${delBtn.dataset.pfDel}`, { method: "DELETE" });
        window.loadEcommerceHub();
      } catch (err) { toast(err.message, true); }
    }
  });

  // VOC & Affiliate Seeding Listeners
  $("ecomVocTabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-evoc-tab]");
    if (!btn) return;
    E.vocTab = btn.dataset.evocTab;
    document.querySelectorAll("#ecomVocTabs button").forEach((b) => b.classList.toggle("active", b === btn));
    E.renderEcommerceHub?.();
  });
  $("ecomVocStatusFilter")?.addEventListener("change", () => E.renderEcommerceHub?.());
  $("ecomAffStageFilter")?.addEventListener("change", () => E.renderEcommerceHub?.());

  $("ecomAddVocBtn")?.addEventListener("click", () => {
    $("ecomVocForm").reset();
    $("evProfile").innerHTML = profileOptionsHtml("不指定特定店铺窗口");
    openModal("ecomVocMask");
  });
  $("ecomVocForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/ecommerce-ops/voc", {
        method: "POST",
        body: JSON.stringify({
          profile_id: $("evProfile").value || null,
          ticket_type: $("evType").value,
          order_or_asin: $("evOrderAsin").value.trim(),
          buyer_handle: $("evBuyer").value.trim(),
          rating: Number($("evRating").value) || 1,
          content: $("evContent").value.trim(),
        }),
      });
      closeModal("ecomVocMask");
      E.vocTab = "voc";
      document.querySelectorAll("#ecomVocTabs button").forEach((b) => b.classList.toggle("active", b.dataset.evocTab === "voc"));
      toast("已生成平台合规售后回复草稿并入库");
      window.loadEcommerceHub();
    } catch (err) { toast(err.message, true); }
  });

  $("ecomAddAffBtn")?.addEventListener("click", () => {
    $("ecomAffForm").reset();
    openModal("ecomAffMask");
  });
  $("ecomAffForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/ecommerce-ops/affiliates", {
        method: "POST",
        body: JSON.stringify({
          platform: $("eaPlatform").value,
          creator_handle: $("eaCreator").value.trim(),
          product_sku: $("eaSku").value.trim(),
          commission_pct: Number($("eaCommission").value) || 15,
          sample_tracking_no: $("eaTracking").value.trim(),
          stage: $("eaStage").value,
          orders_driven: Number($("eaOrders").value) || 0,
          gmv_driven: Number($("eaGmv").value) || 0,
        }),
      });
      closeModal("ecomAffMask");
      E.vocTab = "affiliates";
      document.querySelectorAll("#ecomVocTabs button").forEach((b) => b.classList.toggle("active", b.dataset.evocTab === "affiliates"));
      toast("已登记达人寄样履约记录");
      window.loadEcommerceHub();
    } catch (err) { toast(err.message, true); }
  });

  $("page-ecommerce-voc")?.addEventListener("click", async (e) => {
    const cp = e.target.closest("[data-voc-copy]");
    if (cp) {
      const item = (E.dash?.voc_tickets || []).find((x) => x.id === cp.dataset.vocCopy);
      if (item?.compliant_reply) {
        await navigator.clipboard.writeText(item.compliant_reply);
        toast("已复制平台合规售后回复草稿");
      }
      return;
    }
    const op = e.target.closest("[data-voc-open]");
    if (op) {
      await startProfile(op.dataset.vocOpen);
      return;
    }
    const resBtn = e.target.closest("[data-voc-resolve]");
    if (resBtn) {
      try {
        await api(`/ecommerce-ops/voc/${resBtn.dataset.vocResolve}`, {
          method: "PATCH",
          body: JSON.stringify({ status: "resolved" }),
        });
        window.loadEcommerceHub();
      } catch (err) { toast(err.message, true); }
      return;
    }
    const delVoc = e.target.closest("[data-voc-del]");
    if (delVoc) {
      try {
        await api(`/ecommerce-ops/voc/${delVoc.dataset.vocDel}`, { method: "DELETE" });
        window.loadEcommerceHub();
      } catch (err) { toast(err.message, true); }
      return;
    }
    const affNext = e.target.closest("[data-aff-next]");
    if (affNext) {
      try {
        await api(`/ecommerce-ops/affiliates/${affNext.dataset.affNext}`, {
          method: "PATCH",
          body: JSON.stringify({ stage: affNext.dataset.stage }),
        });
        window.loadEcommerceHub();
      } catch (err) { toast(err.message, true); }
      return;
    }
    const affDel = e.target.closest("[data-aff-del]");
    if (affDel) {
      try {
        await api(`/ecommerce-ops/affiliates/${affDel.dataset.affDel}`, { method: "DELETE" });
        window.loadEcommerceHub();
      } catch (err) { toast(err.message, true); }
    }
  });

  Object.assign(E, {
    recomputeLiveProfitCard,
    loadHijackLetterModal,
  });
})();
