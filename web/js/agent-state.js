/* Side Agent state: platform metadata, provider registry, mode UI, uploads & pinned windows. */
/* ---------------- DeepSeek 多窗口 AI 中控 Side Agent（记忆库 · 多窗监视器 · 五类交互卡片） ---------------- */
const AGENT_MODE_HINTS = {
  confirm_account: "审批模式：操作账号与最终发布前均需人工确认，可在卡片中直接改稿。",
  confirm_publish: "自动模式：开窗与写草稿自动执行，仅在最终发布前请你确认。",
  auto: "Solo模式：全程自主并发操控，实时画面同步回传，可随时中断。",
};
const AGENT_INPUT_MODE_HINTS = {
  auto: "智能操控：社媒与高风控页自动走生物特征拟人，常规页走极速直达",
  fast: "极速操控：AI 毫秒级直达点击与输入，无拟人延迟，速度最快",
  human: "生物特征：全程强制拟人贝塞尔轨迹与真人击键节奏，更稳更抗风控",
};
const AGENT_INPUT_MODE_ICONS = {
  auto: "#i-sliders",
  fast: "#i-bolt",
  human: "#i-finger",
};
const AGENT_INPUT_MODE_LABELS = {
  human: "生物",
  auto: "智能",
  fast: "极速",
};
const AGENT_EXEC_MODE_ICONS = {
  confirm_account: "#i-shield",
  confirm_publish: "#i-clock",
  auto: "#i-bolt",
};
const AGENT_EXEC_MODE_LABELS = {
  confirm_account: "审批",
  confirm_publish: "自动",
  auto: "Solo",
};
const AGENT_REASONING_STOPS = ["off", "low", "medium", "high", "xhigh"];
const AGENT_REASONING_META = {
  auto: { label: "自动", title: "自动", desc: "跟随模型原生默认思考深度" },
  off: { label: "关闭", title: "关闭", desc: "关闭思考，响应最快最省 Token" },
  low: { label: "低", title: "低", desc: "轻量思考，兼顾速度与准确度" },
  medium: { label: "中", title: "中", desc: "均衡思考深度，适合日常多步任务" },
  high: { label: "高", title: "高", desc: "深度推演，适合复杂网页与排错" },
  xhigh: { label: "极高", title: "极高", desc: "最大思考预算，攻克复杂长链任务" },
};
const AGENT_REASONING_WAVES = {
  off: {
    main: "M1.2 6 L16.8 6",
    ghost: "",
  },
  auto: {
    main: "M1.2 6 C4.2 2.7 6.8 2.7 9 6 C11.2 9.3 13.8 9.3 16.8 6",
    ghost: "",
  },
  low: {
    main: "M1.2 6 C4.4 3.8 6.8 3.8 9 6 C11.2 8.2 13.6 8.2 16.8 6",
    ghost: "",
  },
  medium: {
    main: "M1.2 6 C2.9 2.3 4.6 2.3 6.4 6 C8.1 9.7 9.9 9.7 11.6 6 C13.4 2.3 15.1 2.3 16.8 6",
    ghost: "M1.2 6 C4.2 3.3 6.8 3.3 9 6 C11.2 8.7 13.8 8.7 16.8 6",
  },
  high: {
    main: "M1.2 6 C2.5 1.7 3.8 1.7 5.1 6 C6.4 10.3 7.7 10.3 9 6 C10.3 1.7 11.6 1.7 12.9 6 C14.2 10.3 15.5 10.3 16.8 6",
    ghost: "M1.2 6 C3.2 2.8 5.1 2.8 7.0 6 C9.0 9.2 10.9 9.2 12.9 6 C14.4 3.6 15.6 3.6 16.8 6",
  },
  xhigh: {
    main: "M1.2 6 C2.1 1.4 2.9 1.4 3.8 6 C4.7 10.6 5.5 10.6 6.4 6 C7.3 1.4 8.1 1.4 9 6 C9.9 10.6 10.7 10.6 11.6 6 C12.5 1.4 13.3 1.4 14.2 6 C15.1 10.6 15.9 10.6 16.8 6",
    ghost: "M1.2 6 C2.7 2.2 4.1 2.2 5.6 6 C7.1 9.8 8.6 9.8 10.1 6 C11.6 2.2 13.0 2.2 14.5 6 C15.4 8.2 16.1 8.2 16.8 6",
  },
};

function syncAgentReasoningBtnVisual(effortRaw) {
  const effort = AGENT_REASONING_META[effortRaw] ? effortRaw : "auto";
  const effortMeta = AGENT_REASONING_META[effort];
  const wave = AGENT_REASONING_WAVES[effort] || AGENT_REASONING_WAVES.auto;
  if ($("agentReasoningLabel")) {
    $("agentReasoningLabel").textContent = effortMeta.label;
  }
  if ($("agentReasoningWavePath")) {
    $("agentReasoningWavePath").setAttribute("d", wave.main);
  }
  if ($("agentReasoningWaveGhost")) {
    $("agentReasoningWaveGhost").setAttribute("d", wave.ghost || wave.main);
  }
  if ($("agentReasoningBtn")) {
    $("agentReasoningBtn").dataset.reasoning = effort;
    $("agentReasoningBtn").title = `推理强度：${effortMeta.title}（${effortMeta.desc}）`;
  }
}
window.syncAgentReasoningBtnVisual = syncAgentReasoningBtnVisual;

const AGENT_PLATFORMS = {
  x: ["x", "#09090b"],
  twitter: ["x", "#09090b"],
  tiktok: ["tiktok", "#09090b"],
  instagram: ["instagram", "linear-gradient(135deg, #f58529, #dd2a7b 55%, #8134af)"],
  facebook: ["facebook", "#0866FF"],
  reddit: ["reddit", "#FF4500"],
  youtube: ["youtube", "#FF0000"],
  discord: ["discord", "#5865F2"],
  linkedin: ["linkedin", "#0A66C2"],
  telegram: ["telegram", "#26A5E4"],
  pinterest: ["pinterest", "#BD081C"],
  amazon: ["amazon", "#232F3E"],
  tiktok_shop: ["tiktok", "#0f172a"],
  shopify: ["shopify", "#5E8E3E"],
  shopee: ["shopee", "#EE4D2D"],
  temu: ["temu", "#FB7701"],
  ebay: ["ebay", "#0064D2"],
  etsy: ["etsy", "#F1641E"],
  walmart: ["walmart", "#0071CE"],
  chatgpt: ["chatgpt", "#10a37f"],
  claude: ["claude", "#d97757"],
  gemini: ["gemini", "linear-gradient(135deg, #3186FF, #7A5AF8 55%, #D96570)"],
  grok: ["grok", "#09090b"],
  perplexity: ["perplexity", "#20808d"],
  deepseek: ["deepseek", "#4d6bfe"],
  muse: ["muse", "#0064E0"],
  cue: ["cue", "#429DFA"],
  hark: ["hark", "#18181b"],
  doubao: ["doubao", "#3b82f6"],
  gmail: ["gmail", "#EA4335"],
  outlook: ["outlook", "#0078D4"],
  protonmail: ["protonmail", "#6D4AFF"],
  yahoo: ["yahoo", "#6001D2"],
  email: ["email", "#0284c7"],
};
const AGENT_PLATFORM_NAMES = {
  x: "X", twitter: "X", tiktok: "TikTok", instagram: "Instagram", facebook: "Facebook", reddit: "Reddit",
  youtube: "YouTube", discord: "Discord", linkedin: "LinkedIn", telegram: "Telegram", pinterest: "Pinterest",
  amazon: "Amazon", tiktok_shop: "TikTok Shop", shopify: "Shopify", shopee: "Shopee", temu: "Temu",
  ebay: "eBay", etsy: "Etsy", walmart: "Walmart",
  chatgpt: "ChatGPT", claude: "Claude", gemini: "Gemini", grok: "Grok", perplexity: "Perplexity", deepseek: "DeepSeek",
  muse: "Muse", cue: "Cue", hark: "Hark", doubao: "豆包",
  gmail: "Gmail", outlook: "Outlook", protonmail: "Proton", yahoo: "Yahoo", email: "企业邮箱",
};

function agentAvatar(p, small = false) {
  if (typeof window.bareBrandMarkHtml === "function") {
    return window.bareBrandMarkHtml(p, `mem-row-ico is-bare${small ? " sm" : ""}`, true);
  }
  return `<span class="agent-avatar neutral${small ? " sm" : ""}" aria-hidden="true">${icon("window")}</span>`;
}

function monitorPlatformIcon(p) {
  if (typeof window.bareBrandMarkHtml === "function") {
    return window.bareBrandMarkHtml(p, "mem-row-ico is-bare", false);
  }
  return "";
}

function agentProfileMain(p) {
  const plat = parseProfilePlatforms(p).map((k) => AGENT_PLATFORM_NAMES[k]).filter(Boolean).join(" / ");
  const subParts = [];
  if (p?.account_username) subParts.push(`<span class="mono">${esc(p.account_username)}</span>`);
  if (plat) subParts.push(`<span>${esc(plat)}</span>`);
  if (p?.proxy) subParts.push(`<span>${esc(p.proxy)}</span>`);
  const sub = subParts.join('<i class="agent-prof-dot"></i>');
  return `<div class="agent-prof-main">
    <div class="agent-prof-line">
      <span class="agent-prof-seq">#${esc(p?.seq ?? "?")}</span>
      <strong>${esc(p?.name || p?.id || "未知窗口")}</strong>
      ${p?.has_memory || p?.persona_brief ? `<span class="agent-mem-chip" title="${esc(p?.persona_brief || "已保存窗口记忆")}">已设记忆</span>` : ""}
    </div>
    ${sub ? `<div class="agent-prof-sub">${sub}</div>` : ""}
  </div>`;
}

function agentProfileState(p) {
  const on = p?.status === "running";
  return `<span class="agent-prof-state${on ? " on" : ""}">${on ? "运行中" : "未打开"}</span>`;
}

function agentStepIcon(stateName) {
  if (stateName === "ok") return icon("check");
  if (stateName === "err") return icon("x");
  return "";
}

function agentResolvedHtml(ok, text) {
  return `<span class="agent-resolved ${ok ? "ok" : "no"}">${icon(ok ? "check" : "x")}${esc(text)}</span>`;
}

const FALLBACK_AGENT_PROVIDERS = [
  { id: "deepseek", name: "DeepSeek", default_base_url: "https://api.deepseek.com", base_url: "https://api.deepseek.com", key_placeholder: "sk-…", has_api_key: false, masked_key: "", selected_model: "deepseek-chat", models: [{ id: "deepseek-chat", label: "DeepSeek V4.1 Flash" }, { id: "deepseek-reasoner", label: "DeepSeek R1" }] },
  { id: "openai", name: "OpenAI", default_base_url: "https://api.openai.com/v1", base_url: "https://api.openai.com/v1", key_placeholder: "sk-proj-…", has_api_key: false, masked_key: "", selected_model: "gpt-4.1", models: [{ id: "gpt-4.1", label: "GPT-4.1" }, { id: "gpt-4.1-mini", label: "GPT-4.1 Mini" }, { id: "gpt-4o", label: "GPT-4o" }, { id: "o4-mini", label: "o4-mini" }] },
  { id: "anthropic", name: "Anthropic Claude", default_base_url: "https://api.anthropic.com/v1", base_url: "https://api.anthropic.com/v1", key_placeholder: "sk-ant-…", has_api_key: false, masked_key: "", selected_model: "claude-sonnet-4-20250514", models: [{ id: "claude-sonnet-4-20250514", label: "Claude Sonnet 4" }, { id: "claude-3-7-sonnet-latest", label: "Claude 3.7 Sonnet" }, { id: "claude-3-5-haiku-latest", label: "Claude 3.5 Haiku" }] },
  { id: "gemini", name: "Google Gemini", default_base_url: "https://generativelanguage.googleapis.com/v1beta/openai", base_url: "https://generativelanguage.googleapis.com/v1beta/openai", key_placeholder: "AIzaSy…", has_api_key: false, masked_key: "", selected_model: "gemini-2.5-flash", models: [{ id: "gemini-2.5-flash", label: "Gemini 2.5 Flash" }, { id: "gemini-2.5-pro", label: "Gemini 2.5 Pro" }] },
  { id: "qwen", name: "通义千问 (百炼)", default_base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1", base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1", key_placeholder: "sk-…", has_api_key: false, masked_key: "", selected_model: "qwen-plus", models: [{ id: "qwen-plus", label: "Qwen-Plus" }, { id: "qwen-max", label: "Qwen-Max" }, { id: "qwen-vl-max", label: "Qwen-VL-Max (视觉)" }, { id: "qwen3-235b-a22b", label: "Qwen3-235B" }] },
  { id: "volcengine", name: "火山方舟 (豆包)", default_base_url: "https://ark.cn-beijing.volces.com/api/v3", base_url: "https://ark.cn-beijing.volces.com/api/v3", key_placeholder: "API Key…", has_api_key: false, masked_key: "", selected_model: "doubao-seed-1-6-250615", models: [{ id: "doubao-seed-1-6-250615", label: "Doubao Seed 1.6" }, { id: "doubao-1-5-pro-32k-250115", label: "Doubao 1.5 Pro" }] },
  { id: "moonshot", name: "Moonshot (Kimi)", default_base_url: "https://api.moonshot.cn/v1", base_url: "https://api.moonshot.cn/v1", key_placeholder: "sk-…", has_api_key: false, masked_key: "", selected_model: "kimi-k2-0711-preview", models: [{ id: "kimi-k2-0711-preview", label: "Kimi K2" }, { id: "kimi-latest", label: "Kimi Latest (视觉)" }, { id: "moonshot-v1-128k", label: "Moonshot v1 128K" }] },
  { id: "openrouter", name: "OpenRouter", default_base_url: "https://openrouter.ai/api/v1", base_url: "https://openrouter.ai/api/v1", key_placeholder: "sk-or-v1-…", has_api_key: false, masked_key: "", selected_model: "anthropic/claude-sonnet-4", models: [{ id: "anthropic/claude-sonnet-4", label: "Claude Sonnet 4 · OR" }, { id: "openai/gpt-4.1", label: "GPT-4.1 · OR" }, { id: "google/gemini-2.5-pro", label: "Gemini 2.5 Pro · OR" }, { id: "deepseek/deepseek-chat-v3-0324", label: "DeepSeek V3 · OR" }] },
  { id: "custom", name: "自定义兼容接口", default_base_url: "https://api.openai.com/v1", base_url: "https://api.openai.com/v1", key_placeholder: "sk-…（本地 Ollama 可填 local）", has_api_key: false, masked_key: "", selected_model: "gpt-4o-mini", models: [{ id: "gpt-4o-mini", label: "gpt-4o-mini (示例)" }] },
];

const FALLBACK_AGENT_PRESETS = [
  { id: "deepseek", builtin_id: "deepseek", category: "official", badge: "DS", name: "DeepSeek", desc: "官方直连 · Chat / Flash 视觉 / Reasoner", protocol: "openai", default_base_url: "https://api.deepseek.com" },
  { id: "openai", builtin_id: "openai", category: "official", badge: "OA", name: "OpenAI", desc: "官方直连 · GPT-4.1 / GPT-4o / o4-mini", protocol: "openai", default_base_url: "https://api.openai.com/v1" },
  { id: "anthropic", builtin_id: "anthropic", category: "official", badge: "AN", name: "Anthropic Claude", desc: "官方 Messages 原生协议 · Claude Sonnet 4", protocol: "anthropic", default_base_url: "https://api.anthropic.com/v1" },
  { id: "gemini", builtin_id: "gemini", category: "official", badge: "GM", name: "Google Gemini", desc: "官方兼容接口 · Gemini 2.5 Flash / Pro", protocol: "openai", default_base_url: "https://generativelanguage.googleapis.com/v1beta/openai" },
  { id: "qwen", builtin_id: "qwen", category: "official", badge: "QW", name: "通义千问 (百炼)", desc: "阿里云百炼 · Qwen-Max / VL-Max / Qwen3", protocol: "openai", default_base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1" },
  { id: "volcengine", builtin_id: "volcengine", category: "official", badge: "VB", name: "火山方舟 (豆包)", desc: "字节火山引擎 · Doubao Seed 1.6 / Pro", protocol: "openai", default_base_url: "https://ark.cn-beijing.volces.com/api/v3" },
  { id: "moonshot", builtin_id: "moonshot", category: "official", badge: "KM", name: "Moonshot (Kimi)", desc: "月之暗面官方 · Kimi K2 / Kimi 视觉", protocol: "openai", default_base_url: "https://api.moonshot.cn/v1" },
  { id: "zhipu", builtin_id: "", category: "official", badge: "ZP", name: "智谱 GLM", desc: "BigModel 官方 · GLM-4.5 / GLM-4V-Plus", protocol: "openai", default_base_url: "https://open.bigmodel.cn/api/paas/v4" },
  { id: "xai", builtin_id: "", category: "official", badge: "XA", name: "xAI Grok", desc: "xAI 官方直连 · Grok-3 / Grok-3 Mini", protocol: "openai", default_base_url: "https://api.x.ai/v1" },
  { id: "openrouter", builtin_id: "openrouter", category: "relay", badge: "OR", name: "OpenRouter", desc: "全球多模型统一路由 · Claude / GPT / Gemini", protocol: "openai", default_base_url: "https://openrouter.ai/api/v1" },
  { id: "siliconflow", builtin_id: "", category: "relay", badge: "SF", name: "SiliconFlow (硅基流动)", desc: "国内高速聚合 · DeepSeek V3/R1 / Qwen-VL", protocol: "openai", default_base_url: "https://api.siliconflow.cn/v1" },
  { id: "aihubmix", builtin_id: "", category: "relay", badge: "AH", name: "AIHubMix", desc: "全模型企业级聚合中转 · 支持一键拉取列表", protocol: "openai", default_base_url: "https://aihubmix.com/v1" },
  { id: "302ai", builtin_id: "", category: "relay", badge: "302", name: "302.AI", desc: "按量聚合网关 · GPT / Claude / 视觉模型", protocol: "openai", default_base_url: "https://api.302.ai/v1" },
  { id: "openai_relay", builtin_id: "", category: "relay", badge: "API", name: "NewAPI / RightCode 中转", desc: "任意 OpenAI 兼容中转站（OneAPI / NewAPI / 自建网关）", protocol: "openai", default_base_url: "" },
  { id: "anthropic_relay", builtin_id: "", category: "relay", badge: "CC", name: "Claude Code 原生中转", desc: "Anthropic /v1/messages 原生协议镜像与专属线路", protocol: "anthropic", default_base_url: "" },
  { id: "openai_responses_relay", builtin_id: "", category: "relay", badge: "RS", name: "OpenAI Responses 中转", desc: "OpenAI /v1/responses 原生协议中转与 GPT-5/6 专属线路", protocol: "responses", default_base_url: "" },
  { id: "ollama", builtin_id: "", category: "local", badge: "OL", name: "Ollama 本地模型", desc: "本机 11434 端口 · 支持免密钥拉取已装模型", protocol: "openai", default_base_url: "http://127.0.0.1:11434/v1" },
  { id: "lmstudio", builtin_id: "", category: "local", badge: "LM", name: "LM Studio 本地服务", desc: "本机 1234 端口 · OpenAI 兼容推理服务", protocol: "openai", default_base_url: "http://127.0.0.1:1234/v1" },
  { id: "vllm", builtin_id: "", category: "local", badge: "VL", name: "vLLM / SGLang 私有推理", desc: "私有 GPU 推理节点（默认 8000 端口）", protocol: "openai", default_base_url: "http://127.0.0.1:8000/v1" },
];

const agentState = {
  open: false,
  wide: false,
  focus: false,
  _wideInit: false,
  monitorHiddenByUser: false,
  sessionEpoch: 0,
  sessionId: "",
  title: "新对话",
  mode: "confirm_account",
  inputMode: "auto",
  maxToolRounds: 0,
  reasoningEffort: "auto",
  provider: "deepseek",
  providerName: "DeepSeek",
  baseUrl: "https://api.deepseek.com",
  model: "deepseek-chat",
  modelLabel: "DeepSeek V4.1 Flash",
  supportsVision: "no",
  hasApiKey: false,
  maskedKey: "",
  providers: FALLBACK_AGENT_PROVIDERS.map((p) => ({ ...p, models: p.models.map((m) => ({ ...m })) })),
  presets: FALLBACK_AGENT_PRESETS.map((p) => ({ ...p })),
  editingProviderId: "",
  editorExpanded: false,
  presetCategory: "all",
  streaming: false,
  abortCtrl: null,
  pendingTakeover: null,
  pausedForTakeoverPid: "",
  queuedPrompt: "",
  pinnedIds: [],
  attachedEndpoints: [],
  attachedMedia: [],
  windowFrames: new Map(), // profile_id -> { profile, preview_image }
  activeMonitorPid: "",
  monitorGrid: false,
  userChoseSingle: false,
  activeAiCalls: new Map(), // call_id -> string[] (profile_ids)
  turnAiPids: new Set(),    // profile_ids touched during the current streaming AI turn
  automationActivePids: new Set(), // profile_ids with live backend CDP/agent automation
  activeAiLabels: new Map(), // profile_id -> concise action label string
  aiHoldUntil: new Map(),   // profile_id -> timestamp ms
  aiHoldTimers: new Map(),  // profile_id -> timeout id
  awaitingConfirmPids: new Set(),
  contextUsage: null,
  contextRefreshing: false,
  contextCompacting: false,
};

function formatAgentTokenCount(raw) {
  const n = Math.max(0, Math.round(Number(raw) || 0));
  if (n >= 1000000) return `${(n / 1000000).toFixed(1).replace(/\.0$/, "")}M`;
  if (n >= 1000) return `${(n / 1000).toFixed(1).replace(/\.0$/, "")}K`;
  return String(n);
}
window.formatAgentTokenCount = formatAgentTokenCount;

function renderAgentContextRing() {
  const btn = $("agentContextBtn");
  const fill = $("agentContextRingFill");
  const pctEl = $("agentContextRingPct");
  if (!btn || !fill) return;
  const snap = agentState.contextUsage;
  const circ = 2 * Math.PI * 5.6; // ~35.186
  if (!snap || typeof snap !== "object" || !(Number(snap.max_tokens) > 0)) {
    btn.dataset.tone = "unused";
    fill.setAttribute("stroke-dasharray", `0 ${circ.toFixed(2)}`);
    if (pctEl) pctEl.hidden = true;
    btn.title = "上下文占用：点击查看构成与压缩";
    return;
  }
  const used = Math.max(0, Number(snap.used_tokens) || 0);
  const maxTok = Math.max(1, Number(snap.max_tokens) || 128000);
  const pct = typeof snap.percent_used === "number" ? snap.percent_used : (used / maxTok) * 100;
  const clamped = Math.max(0, Math.min(100, pct));
  const filled = clamped > 0 ? Math.max(1.2, (clamped / 100) * circ) : 0;
  const gap = Math.max(0, circ - filled);
  const tone = used <= 0 ? "unused" : (pct >= 95 ? "critical" : (pct >= 80 ? "warning" : "normal"));
  btn.dataset.tone = tone;
  fill.setAttribute("stroke-dasharray", `${filled.toFixed(2)} ${gap.toFixed(2)}`);
  if (pctEl) {
    const showNum = pct >= 80;
    pctEl.hidden = !showNum;
    if (showNum) pctEl.textContent = `${Math.round(pct)}%`;
  }
  const cmp = snap.compaction || {};
  const cmpNote = cmp.auto_compacted
    ? " · 已自动压缩"
    : (cmp.manual_compact_count > 0 ? ` · 已压缩 ${cmp.manual_compact_count} 次` : "");
  btn.title = `上下文占用：${pct.toFixed(1)}% · ${formatAgentTokenCount(used)} / ${formatAgentTokenCount(maxTok)} tokens${cmpNote}`;
}
window.renderAgentContextRing = renderAgentContextRing;

function clearPendingSessionUI({ bumpEpoch = true } = {}) {
  if (bumpEpoch) agentState.sessionEpoch = (agentState.sessionEpoch || 0) + 1;
  agentState.queuedPrompt = "";
  if (typeof window.renderAgentQueueBar === "function") window.renderAgentQueueBar();
  const prevTakeoverPid = agentState.pausedForTakeoverPid;
  agentState.awaitingConfirmPids.clear();
  agentState.pendingTakeover = null;
  agentState.pausedForTakeoverPid = "";
  if (typeof syncAgentMonitorChrome === "function") syncAgentMonitorChrome();
  if (prevTakeoverPid && typeof window._syncLiveStageAiAura === "function") {
    window._syncLiveStageAiAura(prevTakeoverPid, 0);
  }
  document.querySelectorAll("#agentTimeline .agent-confirm-card").forEach((c) => {
    if (!c.dataset.resolved) {
      c.dataset.superseded = "1";
      c.querySelectorAll("button, input, textarea").forEach((el) => { el.disabled = true; });
      c.querySelectorAll('input[type="password"]').forEach((el) => { el.value = ""; });
    }
  });
}
window.clearPendingSessionUI = clearPendingSessionUI;

function getAgentProviders() {
  return Array.isArray(agentState.providers) && agentState.providers.length
    ? agentState.providers
    : FALLBACK_AGENT_PROVIDERS;
}

function findAgentProvider(providerId) {
  const list = getAgentProviders();
  return list.find((p) => p.id === providerId) || list[0];
}

function isCustomAgentProvider(prov) {
  if (!prov) return false;
  const pid = typeof prov === "string" ? prov : String(prov.id || "");
  if (typeof prov === "object" && prov.is_custom) return true;
  return pid === "custom" || pid.startsWith("custom_");
}

function canEditAgentProtocol(prov) {
  return prov?.id === "openai" || isCustomAgentProvider(prov);
}

function renderComposerModelSelect() {
  const sel = $("agentModelSelect");
  if (!sel) return;
  const list = getAgentProviders();
  const visibleProviders = list.filter((p) => p.has_api_key || p.is_local || p.id === agentState.provider);
  const groupsHtml = visibleProviders.map((p) => {
    const models = Array.isArray(p.models) ? [...p.models] : [];
    if (p.id === agentState.provider && agentState.model && !models.some((m) => m.id === agentState.model)) {
      models.unshift({ id: agentState.model, label: agentState.modelLabel || agentState.model });
    }
    const opts = models.map((m) => `<option value="${esc(p.id + "::" + m.id)}">${esc(m.label || m.id)}</option>`).join("");
    return `<optgroup label="${esc(p.name)}">${opts}</optgroup>`;
  }).join("");
  const moreHtml = `<optgroup label="更多模型接口"><option value="__configure_new__">+ 配置其他模型 API…</option></optgroup>`;
  sel.innerHTML = groupsHtml + moreHtml;
  const targetVal = `${agentState.provider}::${agentState.model}`;
  if ([...sel.options].some((o) => o.value === targetVal)) {
    sel.value = targetVal;
  }
  const fullLabel = sel.options[sel.selectedIndex]?.text || agentState.modelLabel || agentState.model || "DeepSeek Flash";
  sel.title = fullLabel;
  const activeProv = findAgentProvider(agentState.provider);
  if ($("agentModelBtnLabel")) {
    $("agentModelBtnLabel").textContent = fullLabel.replace(/\s*[（(](?:视觉|推理|示例)[)）]\s*$/u, "");
  }
  if ($("agentModelBtn")) {
    $("agentModelBtn").title = `${activeProv.name} · ${fullLabel}`;
  }
  if ($("agentModelBtnLogo")) {
    const probeProv = { ...activeProv, selected_model: agentState.model };
    $("agentModelBtnLogo").innerHTML = window.ProviderHub?.miniLogoHtml
      ? window.ProviderHub.miniLogoHtml(probeProv, 14)
      : `<svg class="i" aria-hidden="true"><use href="#i-brain"></use></svg>`;
  }
}

function syncProviderFormScope(scope, providerId, preferredModel = "") {
  const isSettings = scope === "settings";
  const provSel = $(isSettings ? "sAgentProvider" : "agentQuickProvider");
  const modSel = $(isSettings ? "sDeepseekModel" : "agentQuickModel");
  const customWrap = $(isSettings ? "sAgentCustomModelWrap" : "agentQuickCustomModelWrap");
  const customInput = $(isSettings ? "sAgentCustomModel" : "agentQuickCustomModel");
  const baseInput = $(isSettings ? "sAgentBaseUrl" : "agentQuickBaseUrl");
  const keyInput = $(isSettings ? "sDeepseekKey" : "agentQuickKey");
  if (!provSel || !modSel) return;

  const list = getAgentProviders();
  const prov = findAgentProvider(providerId || agentState.provider);
  if (isSettings) {
    agentState.editingProviderId = prov.id;
  }
  provSel.innerHTML = list.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}${p.has_api_key ? " · 已配" : ""}</option>`).join("");
  provSel.value = prov.id;

  const presetModels = Array.isArray(prov.models) ? prov.models : [];
  const activeMod = preferredModel || (prov.id === agentState.provider ? agentState.model : prov.selected_model) || (presetModels[0]?.id || "");
  modSel.innerHTML = presetModels.map((m) => `<option value="${esc(m.id)}">${esc(m.label || m.id)}</option>`).join("")
    + `<option value="__custom__">自定义模型 ID…</option>`;

  const isCustomProv = isCustomAgentProvider(prov);
  const inPreset = presetModels.some((m) => m.id === activeMod);
  const hasFetched = Number(prov.fetched_count || 0) > 0;
  const hasCuratedPreset = Boolean(prov.preset_id) && presetModels.length > 0;
  const useCustom = (isCustomProv && !hasFetched && !hasCuratedPreset) || (Boolean(activeMod) && !inPreset);
  modSel.value = useCustom && !inPreset ? "__custom__" : (inPreset ? activeMod : (presetModels[0]?.id || "__custom__"));
  if (customWrap && customInput) {
    const showCustom = (isCustomProv && !hasFetched && !hasCuratedPreset) || modSel.value === "__custom__";
    customWrap.hidden = !showCustom;
    if (showCustom && activeMod && (!inPreset || isCustomProv)) {
      customInput.value = activeMod;
    } else if (!showCustom) {
      customInput.value = "";
    }
  }
  if (isSettings) {
    const nameWrap = $("sAgentCustomNameWrap");
    const nameInput = $("sAgentCustomName");
    const protoWrap = $("sAgentCustomProtoWrap");
    const protoSel = $("sAgentCustomProtocol");
    const delBtn = $("sDeleteCustomProviderBtn");
    // Custom gateways with no fetched/curated list only need the free-form Model ID box (no duplicate dropdown).
    const modelField = $("sAgentModelField");
    if (modelField) modelField.hidden = isCustomProv && !hasFetched && !hasCuratedPreset;
    if (nameWrap) nameWrap.hidden = !isCustomProv;
    if (nameInput && isCustomProv) nameInput.value = prov.name || "";
    const showProtocol = canEditAgentProtocol(prov);
    if (protoWrap) protoWrap.hidden = !showProtocol;
    if (protoSel && showProtocol) {
      const anthropic = protoSel.querySelector('option[value="anthropic"]');
      anthropic.hidden = anthropic.disabled = !isCustomProv;
      protoSel.value = ["openai", "responses", "anthropic"].includes(prov.protocol) ? prov.protocol : "openai";
    }
    if (delBtn) delBtn.hidden = true;
  }
  if (baseInput) {
    baseInput.placeholder = prov.base_url_placeholder || prov.default_base_url || "https://api.openai.com/v1";
    baseInput.value = prov.base_url || prov.default_base_url || "";
  }
  if (keyInput) {
    keyInput.value = "";
    keyInput.placeholder = prov.has_api_key
      ? `已存 ${prov.masked_key}（留空保持不变）`
      : (prov.key_placeholder || "sk-…");
  }
  if (!isSettings && $("agentKeySavedTag")) {
    $("agentKeySavedTag").textContent = prov.has_api_key ? `已连接 · ${prov.masked_key}` : "未配置";
    $("agentKeySavedTag").className = "agent-pill " + (prov.has_api_key ? "ok" : "warn");
  }
  const activeProv = findAgentProvider(agentState.provider);
  if (isSettings && $("sAgentKeyBadge")) {
    $("sAgentKeyBadge").textContent = (activeProv.has_api_key || activeProv.is_local)
      ? `${activeProv.name} · ${activeProv.masked_key || "本地免密"}`
      : `${activeProv.name} · 未配置`;
    $("sAgentKeyBadge").className = "agent-pill " + ((activeProv.has_api_key || activeProv.is_local) ? "ok" : "warn");
  }
  if (isSettings) {
    window.ProviderHub?.clearDirty?.();
    window.ProviderHub?.render?.();
  }
}

function applyAgentConfigPayload(cfg) {
  if (!cfg || typeof cfg !== "object") return;
  if (Array.isArray(cfg.providers) && cfg.providers.length) {
    agentState.providers = cfg.providers;
  }
  if (Array.isArray(cfg.presets) && cfg.presets.length) {
    agentState.presets = cfg.presets;
  }
  agentState.provider = cfg.provider || "deepseek";
  agentState.providerName = cfg.provider_name || findAgentProvider(agentState.provider).name;
  agentState.baseUrl = cfg.base_url || findAgentProvider(agentState.provider).base_url || "";
  agentState.hasApiKey = Boolean(cfg.has_api_key);
  agentState.maskedKey = cfg.masked_key || "";
  agentState.model = cfg.model || "deepseek-chat";
  agentState.modelLabel = cfg.model_label || agentState.model;
  agentState.supportsVision = cfg.supports_vision || "unknown";
  agentState.mode = cfg.mode || "confirm_account";
  agentState.inputMode = cfg.input_mode || "auto";
  const parsedRounds = Number(cfg.max_tool_rounds);
  if (Number.isInteger(parsedRounds) && (parsedRounds === 0 || (parsedRounds >= 5 && parsedRounds <= 500))) {
    agentState.maxToolRounds = parsedRounds;
  }
  const rawEffort = String(cfg.reasoning_effort || "").trim().toLowerCase();
  if (rawEffort && AGENT_REASONING_META[rawEffort]) {
    agentState.reasoningEffort = rawEffort;
  }

  const editingStillExists = Boolean(agentState.editingProviderId)
    && agentState.providers.some((p) => p.id === agentState.editingProviderId);
  if (!editingStillExists) agentState.editorExpanded = false;
  const targetEditId = agentState.editorExpanded && editingStillExists
    ? agentState.editingProviderId
    : agentState.provider;
  syncProviderFormScope("quick", agentState.provider, agentState.model);
  // Never wipe what the user is typing in the inline editor just because a background refresh landed.
  if (agentState.editorExpanded && editingStillExists && window.ProviderHub?.isDirty?.()) {
    window.ProviderHub.render();
  } else {
    syncProviderFormScope("settings", targetEditId, targetEditId === agentState.provider ? agentState.model : "");
  }
  syncAgentModeUI();
}

const _WELCOME_LINES = [
  { match: (h) => h >= 5 && h < 9, text: "晨光初起，窗已推开" },
  { match: (h) => h >= 9 && h < 12, text: "早安，窗外已是万里" },
  { match: (h) => h >= 12 && h < 14, text: "此刻，从哪一扇窗开始" },
  { match: (h) => h >= 14 && h < 18, text: "午后好，风正顺，宜远行" },
  { match: (h) => h >= 18 && h < 22, text: "暮色四合，彼岸正值白昼" },
  { match: (h) => h >= 22 || h < 5, text: "夜深了，余下的交给我" },
  { match: () => false, text: "隐于无形，千窗同往" },
  { match: () => false, text: "尺幅之内，山海同频" },
];
let _welcomeLineOffset = 0;



function renderAgentWelcomeState(advance = false) {
  const wrap = $("agentWelcome");
  const titleEl = $("agentWelcomeTitle");
  if (!wrap || !titleEl) return;

  const hour = new Date().getHours();
  const lines = _WELCOME_LINES;
  let baseIdx = lines.findIndex((item) => item.match(hour));
  if (baseIdx < 0) baseIdx = 1;
  if (advance) _welcomeLineOffset = (_welcomeLineOffset + 1) % lines.length;
  const chosen = lines[(baseIdx + _welcomeLineOffset) % lines.length].text;

  if (advance) {
    wrap.classList.add("fading");
    setTimeout(() => {
      titleEl.textContent = chosen;
      wrap.classList.remove("fading");
    }, 150);
  } else {
    titleEl.textContent = chosen;
  }
}

function syncAgentModeUI() {
  const execMode = ["confirm_account", "confirm_publish", "auto"].includes(agentState.mode) ? agentState.mode : "confirm_account";
  const inMode = ["auto", "fast", "human"].includes(agentState.inputMode) ? agentState.inputMode : "auto";
  if ($("agentModeSelect")) {
    $("agentModeSelect").value = execMode;
  }
  if ($("agentInputModeSelect")) {
    $("agentInputModeSelect").value = inMode;
  }
  const combinedHint = `${AGENT_INPUT_MODE_HINTS[inMode] || "操控模式"}\n${AGENT_MODE_HINTS[execMode] || "安全执行模式"}`;
  if ($("agentExecControlWrap")) {
    $("agentExecControlWrap").dataset.inputMode = inMode;
    $("agentExecControlWrap").dataset.execMode = execMode;
    $("agentExecControlWrap").title = combinedHint;
  }
  if ($("agentExecControlBtn")) {
    $("agentExecControlBtn").dataset.inputMode = inMode;
    $("agentExecControlBtn").dataset.execMode = execMode;
    $("agentExecControlBtn").title = combinedHint;
  }
  if ($("agentInputModeIcon")) {
    $("agentInputModeIcon").setAttribute("href", AGENT_INPUT_MODE_ICONS[inMode] || "#i-sliders");
  }
  if ($("agentInputModeLabel")) {
    $("agentInputModeLabel").textContent = AGENT_INPUT_MODE_LABELS[inMode] || "智能";
  }
  if ($("agentExecModeLabel")) {
    $("agentExecModeLabel").textContent = AGENT_EXEC_MODE_LABELS[execMode] || "审批";
  }
  if (typeof window._syncAgentExecControlPop === "function") {
    window._syncAgentExecControlPop();
  }
  const rawRoundsNum = Number(agentState.maxToolRounds);
  const maxRounds = Number.isInteger(rawRoundsNum) && (rawRoundsNum === 0 || (rawRoundsNum >= 5 && rawRoundsNum <= 500))
    ? rawRoundsNum
    : 0;
  agentState.maxToolRounds = maxRounds;
  if ($("sAgentMaxRoundsInput") && document.activeElement !== $("sAgentMaxRoundsInput")) {
    $("sAgentMaxRoundsInput").value = String(maxRounds);
  }
  document.querySelectorAll("#sAgentRoundsChips [data-ai-rounds]").forEach((btn) => {
    const on = Number(btn.dataset.aiRounds) === maxRounds;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-checked", on ? "true" : "false");
  });
  const effort = AGENT_REASONING_META[agentState.reasoningEffort] ? agentState.reasoningEffort : "auto";
  agentState.reasoningEffort = effort;
  syncAgentReasoningBtnVisual(effort);
  document.querySelectorAll("#sAgentReasoningChips [data-ai-reasoning]").forEach((btn) => {
    const on = btn.dataset.aiReasoning === effort;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-checked", on ? "true" : "false");
  });
  if ($("agentModeHint")) $("agentModeHint").textContent = AGENT_MODE_HINTS[agentState.mode] || "";
  if ($("sAgentDefaultMode")) {
    $("sAgentDefaultMode").value = agentState.mode;
    document.querySelectorAll("#sAgentModeCards .ai-mode-card").forEach((c) => {
      const on = c.getAttribute("data-ai-mode") === agentState.mode;
      c.classList.toggle("active", on);
      c.setAttribute("aria-checked", on ? "true" : "false");
    });
  }
  renderComposerModelSelect();
  if ($("agentTitleText")) {
    const hasTurns = Boolean($("agentTimeline")?.children.length);
    const realTitle = agentState.title && agentState.title !== "新对话" ? agentState.title : "";
    $("agentTitleText").textContent = realTitle;
    $("agentTitleText").hidden = !(hasTurns && realTitle);
  }
  const activeProv = findAgentProvider(agentState.provider);
  const matchedLabel = (activeProv.models || []).find((m) => m.id === agentState.model)?.label;
  agentState.modelLabel = matchedLabel || agentState.modelLabel || agentState.model || "DeepSeek V4.1 Flash";
  if ($("agentQuickProvider")?.value === agentState.provider && $("agentKeySavedTag")) {
    $("agentKeySavedTag").textContent = agentState.hasApiKey ? `已连接 · ${agentState.maskedKey}` : "未配置";
    $("agentKeySavedTag").className = "agent-pill " + (agentState.hasApiKey ? "ok" : "warn");
  }
  if ($("sAgentKeyBadge")) {
    const ready = Boolean(agentState.hasApiKey || activeProv.is_local);
    $("sAgentKeyBadge").textContent = ready
      ? `${agentState.providerName} · ${agentState.maskedKey || "本地免密"}`
      : `${agentState.providerName} · 未配置`;
    $("sAgentKeyBadge").className = "agent-pill " + (ready ? "ok" : "warn");
  }
  renderAgentWelcomeState(false);
}

function agentMediaPreviewUrl(u) {
  if (!u) return "";
  const s = String(u);
  if (s.startsWith("/api/v1/social-ops/media/") || s.startsWith("/api/v1/social-ops/evidence/")) {
    return `${s}${s.includes("?") ? "&" : "?"}token=${encodeURIComponent(TOKEN)}`;
  }
  return "";
}

function renderAgentUserMediaHtml(mediaList) {
  const items = Array.isArray(mediaList) ? mediaList : [];
  if (!items.length) return { thumbsHtml: "", videoPinsHtml: "" };
  const imgThumbs = [];
  const videoPins = [];
  for (const m of items) {
    if (!m || typeof m !== "object") continue;
    const fname = m.filename || "media";
    if (m.kind === "image" && m.url) {
      const src = agentMediaPreviewUrl(m.url);
      if (src) {
        imgThumbs.push(
          `<a class="agent-user-img-thumb" href="${esc(src)}" target="_blank" rel="noopener noreferrer" title="${esc(fname)}"><img src="${esc(src)}" alt="${esc(fname)}" loading="lazy"></a>`
        );
        continue;
      }
    }
    videoPins.push(`<span class="agent-user-pin is-media">${m.kind === "video" ? "🎬" : "🖼"} ${esc(fname)}</span>`);
  }
  return {
    thumbsHtml: imgThumbs.length ? `<div class="agent-user-media">${imgThumbs.join("")}</div>` : "",
    videoPinsHtml: videoPins.join(""),
  };
}

async function saveAgentMaxToolRounds(rawVal, { silent = false } = {}) {
  const s = String(rawVal ?? "").trim();
  const n = /^\d+$/.test(s) ? Number.parseInt(s, 10) : NaN;
  if (!Number.isInteger(n) || (n !== 0 && (n < 5 || n > 500))) {
    if (!silent) toast("单轮最大工具执行轮次需为 0（无限轮）或 5–500 之间的整数", true);
    return false;
  }
  try {
    const cfg = await api("/agent/config", {
      method: "PUT",
      body: JSON.stringify({ max_tool_rounds: n }),
    });
    applyAgentConfigPayload(cfg);
    if (!silent) toast(n === 0 ? "已设为单轮无限工具执行（带自动压缩与防死循环熔断）" : `已将单轮最大工具执行轮次调整为 ${n} 轮`);
    return true;
  } catch (err) {
    if (!silent) toast(err?.message || "保存轮次上限失败", true);
    return false;
  }
}
window.saveAgentMaxToolRounds = saveAgentMaxToolRounds;

async function saveAgentReasoningEffort(rawEffort, { silent = false } = {}) {
  const effort = String(rawEffort ?? "").trim().toLowerCase();
  if (!AGENT_REASONING_META[effort]) {
    if (!silent) toast("不支持的推理强度档位", true);
    return false;
  }
  // Optimistic UI update so slider feels instantaneous
  agentState.reasoningEffort = effort;
  syncAgentModeUI();
  try {
    const cfg = await api("/agent/config", {
      method: "PUT",
      body: JSON.stringify({ reasoning_effort: effort }),
    });
    applyAgentConfigPayload(cfg);
    if (!silent) {
      const m = AGENT_REASONING_META[effort];
      toast(effort === "auto" ? "已重置为自动推理强度" : `推理强度已设为「${m.title}」`);
    }
    return true;
  } catch (err) {
    if (!silent) toast(err?.message || "保存推理强度失败", true);
    return false;
  }
}
window.saveAgentReasoningEffort = saveAgentReasoningEffort;

function renderAgentNoticeEl(ev) {
  const box = document.createElement("div");
  box.className = "agent-bot-notice" + (ev?.level === "warn" ? " is-warn" : "");
  const txt = document.createElement("span");
  txt.textContent = ev?.message || "";
  box.appendChild(txt);
  if (ev?.code === "VISION_UNSUPPORTED") {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn small";
    btn.textContent = "切换视觉模型";
    btn.onclick = () => {
      go("settings");
      window.openSettingsSection?.("ai");
      setTimeout(() => {
        window.openAiProviderEditor?.(agentState.provider);
      }, 100);
    };
    box.appendChild(btn);
  } else if (ev?.code === "MAX_ROUNDS_REACHED") {
    const actions = document.createElement("div");
    actions.className = "agent-notice-actions";

    const contBtn = document.createElement("button");
    contBtn.type = "button";
    contBtn.className = "btn small primary";
    contBtn.textContent = "继续执行";
    contBtn.onclick = () => {
      if (agentState.streaming) return;
      if (typeof sendAgentPrompt === "function") {
        sendAgentPrompt("继续");
      }
    };

    const tuneBtn = document.createElement("button");
    tuneBtn.type = "button";
    tuneBtn.className = "btn small";
    tuneBtn.textContent = "前往设置调整轮次";
    tuneBtn.onclick = (e) => {
      e.stopPropagation();
      go("settings");
      window.openSettingsSection?.("ai");
      setTimeout(() => $("sAgentMaxRoundsInput")?.focus(), 120);
    };

    actions.appendChild(contBtn);
    actions.appendChild(tuneBtn);
    box.appendChild(actions);
  }
  return box;
}

async function uploadAgentMediaFiles(fileList) {
  const files = [...(fileList || [])];
  if (!files.length) return;
  let okCnt = 0;
  let imgCnt = 0;
  for (const file of files) {
    try {
      const safeName = file.name && file.name.includes(".")
        ? file.name
        : `pasted-${Date.now()}.${(file.type || "image/png").split("/")[1]?.replace("jpeg", "jpg") || "png"}`;
      const res = await authedFetch(`/social-ops/media?filename=${encodeURIComponent(safeName)}`, {
        method: "POST",
        headers: {
          "Content-Type": file.type || "application/octet-stream",
        },
        body: file,
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body?.error?.message || "素材上传失败");
      const asset = body.data;
      if (asset?.url && !agentState.attachedMedia.some((m) => m.url === asset.url)) {
        const kind = asset.kind || (file.type?.startsWith("video/") ? "video" : "image");
        agentState.attachedMedia.push({
          id: asset.id || "",
          url: asset.url,
          filename: asset.filename || safeName,
          kind,
        });
        okCnt += 1;
        if (kind === "image") imgCnt += 1;
      }
    } catch (err) {
      toast(err.message || "素材上传失败", true);
    }
  }
  if (okCnt) {
    renderPinnedWindowChips();
    if (imgCnt > 0 && agentState.supportsVision === "no") {
      toast(`已添加 ${okCnt} 个附件（当前模型不支持直接看图，可切换视觉模型或仅作发帖素材）`);
    } else if (imgCnt > 0) {
      toast(`已添加 ${okCnt} 个附件，可直接让 AI 看图分析或排入发帖`);
    } else {
      toast(`已添加 ${okCnt} 个素材到 AI 对话，可直接交代排入定时发帖日历`);
    }
    $("agentInput")?.focus();
  }
}

function renderPinnedWindowChips() {
  const box = $("agentPinnedChips");
  const addBtn = $("agentPinAddBtn");
  if (!box) return;
  const totalCount = agentState.pinnedIds.length + agentState.attachedEndpoints.length + agentState.attachedMedia.length;
  if (addBtn) addBtn.classList.toggle("compact", totalCount > 0);
  const winChips = agentState.pinnedIds.map((pid) => {
    const p = state.profiles.find((x) => x.id === pid);
    const seq = p ? `#${profileSeq(pid)}` : "";
    const name = p ? p.name : pid;
    const full = seq ? `${seq} ${name}` : name;
    return `<span class="agent-pin-chip" title="${esc(full)}">${agentAvatar(p || { name: pid }, true)}${seq ? `<em class="pin-seq">${esc(seq)}</em>` : ""}<span class="pin-name">${esc(name)}</span><button type="button" data-unpin="${esc(pid)}" aria-label="移除绑定"><svg class="i" aria-hidden="true"><use href="#i-x"/></svg></button></span>`;
  }).join("");
  const epChips = agentState.attachedEndpoints.map((ep) => {
    const key = ep.endpoint || `${ep.platform}/${ep.action}`;
    return `<span class="agent-pin-chip is-endpoint" title="${esc(ep.title)} (${esc(key)})"><span class="pin-ep-ico" aria-hidden="true">⚡</span><span class="pin-name">${esc(ep.title || key)}</span><button type="button" data-unpin-ep="${esc(key)}" aria-label="移除接口"><svg class="i" aria-hidden="true"><use href="#i-x"/></svg></button></span>`;
  }).join("");
  const mediaChips = agentState.attachedMedia.map((m) => {
    const thumb = m.kind === "image" ? agentMediaPreviewUrl(m.url) : "";
    const lead = thumb
      ? `<img class="agent-chip-thumb" src="${esc(thumb)}" alt="">`
      : `<span class="pin-ep-ico" aria-hidden="true">${m.kind === "video" ? "🎬" : "🖼"}</span>`;
    return `<span class="agent-pin-chip is-media" title="${esc(m.filename)}">${lead}<span class="pin-name">${esc(m.filename)}</span><button type="button" data-unpin-media="${esc(m.url)}" aria-label="移除素材"><svg class="i" aria-hidden="true"><use href="#i-x"/></svg></button></span>`;
  }).join("");
  box.innerHTML = winChips + epChips + mediaChips;
  box.querySelectorAll("[data-unpin]").forEach((btn) => {
    btn.onclick = () => {
      agentState.pinnedIds = agentState.pinnedIds.filter((x) => x !== btn.dataset.unpin);
      renderPinnedWindowChips();
    };
  });
  box.querySelectorAll("[data-unpin-ep]").forEach((btn) => {
    btn.onclick = () => {
      const k = btn.dataset.unpinEp;
      agentState.attachedEndpoints = agentState.attachedEndpoints.filter((x) => (x.endpoint || `${x.platform}/${x.action}`) !== k);
      renderPinnedWindowChips();
    };
  });
  box.querySelectorAll("[data-unpin-media]").forEach((btn) => {
    btn.onclick = () => {
      const u = btn.dataset.unpinMedia;
      agentState.attachedMedia = agentState.attachedMedia.filter((x) => x.url !== u);
      renderPinnedWindowChips();
    };
  });
  if (typeof syncAgentComposerInputState === "function") syncAgentComposerInputState();
}

function openPinWindowPopover(anchor, opts = {}) {
  if (!state.profiles.length) return toast("当前还没有创建浏览器窗口", true);
  const stripTrailingAt = Boolean(opts && opts.stripTrailingAt);
  const ordered = state.profiles.toSorted((a, b) => profileSeq(a.id) - profileSeq(b.id));
  const itemsHtml = `<div class="pop-title">引用窗口至当前对话</div><div class="scroll-list">` +
    ordered.map((p) => {
      const checked = agentState.pinnedIds.includes(p.id) ? "checked" : "";
      const st = p.status === "running" ? `<small style="margin-left:auto;font-size:10.5px;color:#15803d;font-weight:550">运行中</small>` : "";
      return `<label class="opt" style="gap:7px"><input type="checkbox" data-pin-opt="${esc(p.id)}" ${checked}>${agentAvatar(p, true)}<span style="color:#64748b;font-size:11.5px;font-variant-numeric:tabular-nums">#${profileSeq(p.id)}</span><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(p.name)}</span>${st}</label>`;
    }).join("") + `</div>`;
  openPop(anchor, itemsHtml);
  pop.querySelectorAll("[data-pin-opt]").forEach((cb) => {
    cb.onchange = () => {
      const pid = cb.dataset.pinOpt;
      if (cb.checked && !agentState.pinnedIds.includes(pid)) {
        agentState.pinnedIds.push(pid);
        if (stripTrailingAt) {
          const inp = $("agentInput");
          if (inp && /(?:^|\s)@$/.test(inp.value)) {
            inp.value = inp.value.replace(/@$/, "");
            if (typeof syncAgentComposerInputState === "function") syncAgentComposerInputState();
          }
        }
      } else if (!cb.checked) {
        agentState.pinnedIds = agentState.pinnedIds.filter((x) => x !== pid);
      }
      renderPinnedWindowChips();
    };
  });
}

$("agentPinAddBtn").onclick = (e) => openPinWindowPopover(e.currentTarget);

