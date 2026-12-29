/* Local Side Agent skills. Scanning edits a draft only, never the source files. */
(() => {
  const dialog = $("localSkillsMask");
  const path = $("localSkillsPath");
  const search = $("localSkillsSearch");
  const list = $("localSkillsList");
  const error = $("localSkillsError");
  const save = $("localSkillsSave");
  let sources = [];
  let initial = "";
  let generation = 0;
  let loaded = false;

  function payload() {
    return JSON.stringify({ sources: sources.map(({ path, enabled }) => ({ path, enabled })) });
  }

  function updateSelection() {
    const count = sources.reduce((sum, src) => sum + src.enabled.length, 0);
    const total = sources.reduce((sum, src) => sum + src.skills.length, 0);
    $("localSkillsCount").textContent = `${count} / ${total}`;
    const dirty = payload() !== initial;
    for (const btn of list.querySelectorAll("[data-use-skill]")) {
      btn.hidden = !btn.closest(".local-skill").querySelector("input").checked;
      btn.textContent = dirty ? "保存并使用" : "使用技能";
    }
  }

  function render() {
    search.hidden = !sources.length;
    const query = search.value.trim().toLowerCase();
    list.innerHTML = sources.map((src, index) => {
      const matches = src.skills.filter(s => `${s.name} ${s.summary}`.toLowerCase().includes(query));
      if (query && !matches.length) return "";
      const rows = matches.map((skill, i) => {
        const id = `local-skill-${index}-${i}`;
        return `<div class="local-skill">
          <input type="checkbox" aria-labelledby="${id}" aria-describedby="${id}-summary"
            value="${esc(skill.name)}" ${src.enabled.includes(skill.name) ? "checked" : ""}>
          <div class="local-skill-info">
            <strong id="${id}" dir="auto" data-no-i18n>${esc(skill.name)}</strong>
            ${skill.manual ? '<span class="local-skill-manual">仅手动调用</span>' : ""}
            <div id="${id}-summary" dir="auto" data-no-i18n>${esc(skill.summary)}</div>
          </div>
          <button type="button" class="btn small" data-use-skill="${esc(skill.name)}" hidden></button>
        </div>`;
      }).join("");
      return `<section data-source-index="${index}">
        <div class="local-skill-source">
          ${icon("folder")}<span class="mono" dir="ltr" title="${esc(src.path)}" data-no-i18n>${esc(src.path)}</span>
          <button type="button" class="btn small ghost" data-remove-source>移除</button>
        </div>
        ${src.unavailable ? '<div class="local-skill-warning">目录不可用，请重新扫描或移除。</div>' : ""}
        ${src.skipped.length ? `<div class="local-skill-warning"><span>已跳过</span> <span data-no-i18n>${esc(src.skipped.join(", "))}</span></div>` : ""}
        ${rows}
      </section>`;
    }).join("");
    if (!list.childElementCount) {
      list.innerHTML = query
        ? '<div class="local-skill-empty">没有匹配的技能</div>'
        : '<div class="local-skill-empty">扫描包含 SKILL.md 的目录，勾选要启用的技能。</div>';
    }
    updateSelection();
  }

  async function run(action) {
    const current = ++generation;
    error.textContent = "";
    dialog.setAttribute("aria-busy", "true");
    $("localSkillsForm").inert = list.inert = true;
    save.disabled = true;
    try {
      await action(() => current === generation && dialog.open);
    } catch (err) {
      if (current === generation && dialog.open) error.textContent = err.message;
    } finally {
      if (current === generation) {
        dialog.setAttribute("aria-busy", "false");
        $("localSkillsForm").inert = list.inert = save.disabled = !loaded;
      }
    }
  }

  function open() {
    loaded = false;
    sources = [];
    path.value = search.value = "";
    search.hidden = true;
    list.innerHTML = '<div class="local-skill-empty">加载中…</div>';
    $("localSkillsCount").textContent = "—";
    openModal(dialog.id);
    run(async active => {
      const data = await api("/agent/skills");
      if (!active()) return;
      sources = data.sources;
      for (const src of sources) {
        const selected = new Set(src.enabled);
        src.skills.sort((a, b) => Number(selected.has(b.name)) - Number(selected.has(a.name)));
      }
      initial = payload();
      loaded = true;
      render();
    }).then(() => {
      if (loaded && dialog.open) (sources.length ? search : path).focus();
    });
  }

  function scan(pick) {
    run(async active => {
      if (pick) {
        const res = await api("/system/pick-directory", {
          method: "POST", body: JSON.stringify({ prompt: "仓库或技能目录" }),
        });
        if (!active() || res.cancelled) return;
        if (!res.path) throw new Error("请粘贴本地目录的绝对路径。");
        path.value = res.path;
      }
      const source = await api("/agent/skills/scan", {
        method: "POST", body: JSON.stringify({ path: path.value.trim() }),
      });
      if (!active()) return;
      const existing = sources.find(s => s.path === source.path);
      if (existing) {
        source.enabled = existing.enabled.filter(name => source.skills.some(s => s.name === name));
        sources.splice(sources.indexOf(existing), 1);
      }
      sources.unshift(source);
      path.value = search.value = "";
      render();
      list.scrollTop = 0;
      search.focus();
    }).then(() => {
      if (error.textContent && dialog.open) path.focus();
    });
  }

  function apply(name = "") {
    if (!name && path.value.trim() && payload() === initial) {
      scan(false);
      return;
    }
    run(async active => {
      if (payload() !== initial) await api("/agent/skills", { method: "PUT", body: payload() });
      if (!active()) return;
      closeModal(dialog.id);
      if (name) {
        const input = $("agentInput");
        const draft = input.value.replace(/^\$(\S+)(?:\s+|$)/, (prefix, key) =>
          sources.some(src => src.enabled.includes(key)) ? "" : prefix);
        input.value = `$${name} ${draft}`;
        if (!agentState.open) toggleSideAgent(true, { userInitiated: true });
        syncAgentComposerInputState();
        input.focus();
      } else {
        toast("已保存");
      }
    });
  }

  list.addEventListener("change", e => {
    if (!e.target.matches('input[type="checkbox"]')) return;
    const src = sources[e.target.closest("section").dataset.sourceIndex];
    if (e.target.checked) src.enabled.push(e.target.value);
    else src.enabled = src.enabled.filter(name => name !== e.target.value);
    updateSelection();
  });
  list.addEventListener("click", e => {
    const btn = e.target.closest("button");
    if (!btn) return;
    if (btn.hasAttribute("data-remove-source")) {
      sources.splice(Number(btn.closest("section").dataset.sourceIndex), 1);
      if (!sources.length) search.value = "";
      render();
    } else if (btn.dataset.useSkill) apply(btn.dataset.useSkill);
  });
  search.addEventListener("input", render);
  $("localSkillsForm").addEventListener("submit", e => { e.preventDefault(); scan(false); });
  $("localSkillsPick").addEventListener("click", () => scan(true));
  save.addEventListener("click", () => apply());
  $("sLocalSkillsBtn").addEventListener("click", open);
  $("agentLocalSkillsBtn").addEventListener("click", open);
})();
