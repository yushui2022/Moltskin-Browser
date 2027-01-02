/* Side Agent cards & voice: voice dictation, markdown renderer, dataset & interactive confirm cards. */
/* ---------------- Turn Bubbles, Relative Timestamps & Action Toolbars ---------------- */
function formatAgentTurnTime(tsInput) {
  if (!tsInput) return "";
  const d = tsInput instanceof Date ? tsInput : new Date(tsInput);
  if (!Number.isFinite(d.getTime())) return "";
  const diffSec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
  const lang = (window.MoltskinI18n && window.MoltskinI18n.getLang && window.MoltskinI18n.getLang()) || "zh-CN";
  const isZh = String(lang).startsWith("zh");
  const isTw = lang === "zh-TW";
  if (diffSec < 45) return isTw ? "剛剛" : (isZh ? "刚刚" : "just now");
  if (diffSec < 3600) {
    const m = Math.max(1, Math.floor(diffSec / 60));
    return isTw ? `${m} 分鐘前` : (isZh ? `${m} 分钟前` : `${m}m ago`);
  }
  if (diffSec < 86400) {
    const h = Math.floor(diffSec / 3600);
    return isTw ? `${h} 小時前` : (isZh ? `${h} 小时前` : `${h}h ago`);
  }
  const now = new Date();
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const dayStart = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const hm = d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  if (dayStart === todayStart - 86400000) {
    return isZh ? `昨天 ${hm}` : `Yesterday ${hm}`;
  }
  const md = `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
  return d.getFullYear() === now.getFullYear() ? md : `${d.getFullYear()}/${md}`;
}

function refreshAgentTurnTimes() {
  document.querySelectorAll("#agentTimeline time.agent-turn-time[data-ts]").forEach((el) => {
    const txt = formatAgentTurnTime(el.dataset.ts);
    if (txt && el.textContent !== txt) el.textContent = txt;
  });
}
setInterval(refreshAgentTurnTimes, 30000);

function flashAgentTurnBtn(btn) {
  if (!btn) return;
  const useEl = btn.querySelector("use");
  const prevHref = useEl ? (useEl.getAttribute("href") || "#i-copy") : "";
  if (useEl) useEl.setAttribute("href", "#i-check");
  btn.classList.add("is-done");
  clearTimeout(btn._flashTimer);
  btn._flashTimer = setTimeout(() => {
    if (useEl && prevHref) useEl.setAttribute("href", prevHref);
    btn.classList.remove("is-done");
  }, 1400);
}

function buildAgentUserTurnEl({ text = "", pinned = [], endpoints = [], media = [], ts = "" } = {}) {
  const isoTs = ts || new Date().toISOString();
  const wrap = document.createElement("div");
  wrap.className = "agent-turn-user";
  wrap._turnPayload = {
    text: String(text || ""),
    pinned: Array.isArray(pinned) ? [...pinned] : [],
    endpoints: Array.isArray(endpoints) ? [...endpoints] : [],
    media: Array.isArray(media) ? [...media] : [],
    ts: isoTs,
  };

  const bubble = document.createElement("div");
  bubble.className = "agent-msg-user";
  bubble.title = "按住 Alt 双击可回退并重新编辑";
  const pins = wrap._turnPayload.pinned;
  const eps = wrap._turnPayload.endpoints;
  const mediaParts = renderAgentUserMediaHtml(wrap._turnPayload.media);
  if (pins.length || eps.length || mediaParts.videoPinsHtml || mediaParts.thumbsHtml) {
    const winPinsHtml = pins.map((pid) => {
      const p = state.profiles.find((x) => x.id === pid);
      return `<span class="agent-user-pin">@ ${esc(p ? `#${profileSeq(pid)} ${p.name}` : pid)}</span>`;
    }).join("");
    const epPinsHtml = eps.map((ep) =>
      `<span class="agent-user-pin is-endpoint">⚡ ${esc(ep.title || ep.endpoint || `${ep.platform}/${ep.action}`)}</span>`
    ).join("");
    const allPins = `${winPinsHtml}${epPinsHtml}${mediaParts.videoPinsHtml}`;
    bubble.innerHTML = `${allPins ? `<div class="agent-user-pins">${allPins}</div>` : ""}${mediaParts.thumbsHtml}<div class="agent-msg-user-text">${esc(wrap._turnPayload.text)}</div>`;
  } else {
    const txtDiv = document.createElement("div");
    txtDiv.className = "agent-msg-user-text";
    txtDiv.textContent = wrap._turnPayload.text;
    bubble.appendChild(txtDiv);
  }

  const timeStr = formatAgentTurnTime(isoTs);
  const fullTimeTitle = (() => {
    const d = new Date(isoTs);
    return Number.isFinite(d.getTime()) ? d.toLocaleString() : "";
  })();
  const meta = document.createElement("div");
  meta.className = "agent-user-meta";
  meta.innerHTML = `
    ${timeStr ? `<time class="agent-turn-time" datetime="${esc(isoTs)}" data-ts="${esc(isoTs)}" title="${esc(fullTimeTitle)}">${esc(timeStr)}</time>` : ""}
    <button type="button" class="agent-turn-act" data-user-act="copy" title="复制消息" aria-label="复制消息"><svg class="i" aria-hidden="true"><use href="#i-copy"></use></svg></button>
    <button type="button" class="agent-turn-act" data-user-act="rewind" title="回退并重新编辑此条指令" aria-label="回退并重新编辑"><svg class="i" aria-hidden="true"><use href="#i-undo"></use></svg></button>`;

  wrap.append(bubble, meta);
  return wrap;
}

function _shortAgentModelTag(rawModel) {
  const s = String(rawModel || "").trim();
  if (!s) return "";
  const bare = s.includes("::") ? s.split("::").slice(1).join("::") : s;
  for (const prov of agentState.providers || []) {
    const hit = (prov.models || []).find((m) => m.id === bare);
    if (hit?.label) return hit.label;
  }
  return bare;
}

function extractAgentBotCopyText(botContainer) {
  if (!botContainer) return "";
  if (typeof botContainer._rawMarkdown === "string" && botContainer._rawMarkdown.trim()) {
    return botContainer._rawMarkdown.trim();
  }
  const chunks = [...botContainer.querySelectorAll(".agent-bot-text")]
    .map((el) => (el.innerText || el.textContent || "").trim())
    .filter(Boolean);
  if (chunks.length) return chunks.join("\n\n");
  const steps = [...botContainer.querySelectorAll(".agent-step-body")]
    .map((el) => (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim())
    .filter(Boolean);
  return steps.join("\n");
}

function attachAgentBotMeta(botContainer, { durationMs = 0, model = "", ts = "" } = {}) {
  if (!botContainer) return;
  const hasCopyable = Boolean(
    botContainer.querySelector(".agent-bot-text") ||
    botContainer.querySelector(".agent-step") ||
    botContainer.querySelector(".agent-card, .agent-batch-card, .agent-memory-card")
  );
  if (!hasCopyable) return;
  botContainer.querySelector(":scope > .agent-bot-meta")?.remove();

  const statParts = [];
  if (Number(durationMs) >= 150) {
    statParts.push(`${(Number(durationMs) / 1000).toFixed(1)}s`);
  }
  const modelTag = _shortAgentModelTag(model);
  if (modelTag) statParts.push(modelTag);

  const timeStr = ts ? formatAgentTurnTime(ts) : "";
  const meta = document.createElement("div");
  meta.className = "agent-bot-meta";
  meta.innerHTML = `
    <button type="button" class="agent-turn-act has-label" data-bot-act="copy" title="复制回复内容" aria-label="复制回复内容"><svg class="i" aria-hidden="true"><use href="#i-copy"></use></svg><span>复制</span></button>
    <button type="button" class="agent-turn-act has-label" data-bot-act="regen" title="重新生成本轮回复" aria-label="重新生成"><svg class="i" aria-hidden="true"><use href="#i-refresh"></use></svg><span>重新生成</span></button>
    ${statParts.length ? `<span class="agent-bot-stat">${esc(statParts.join(" · "))}</span>` : ""}
    ${!durationMs && timeStr ? `<time class="agent-turn-time is-bot" datetime="${esc(ts)}" data-ts="${esc(ts)}">${esc(timeStr)}</time>` : ""}`;
  botContainer.appendChild(meta);
}

function scrollAgentBottom() {
  const box = $("agentChatScroll");
  box.scrollTop = box.scrollHeight;
}

const voiceState = {
  recording: false,
  mode: "", // "speech" | "media"
  recog: null,
  mediaRec: null,
  mediaStream: null,
  chunks: [],
  baseText: "",
  finalText: "",
  origPlaceholder: "",
};

function syncComposerActionButtons() {
  const busy = Boolean(agentState.streaming);
  const rec = Boolean(voiceState.recording);
  const sendBtn = $("agentSendBtn");
  const stopBtn = $("agentStopBtn");
  const voiceBtn = $("agentVoiceBtn");
  const hasDraft = Boolean(($("agentInput")?.value || "").trim());
  if (sendBtn) {
    sendBtn.hidden = rec || (busy && !hasDraft);
    sendBtn.title = busy ? "排队发送（本轮结束后自动发送）" : "发送 (Enter)";
  }
  if (stopBtn) {
    stopBtn.hidden = !(busy || rec);
    stopBtn.title = rec ? "停止录音" : "停止生成";
  }
  if (voiceBtn) {
    voiceBtn.classList.toggle("recording", rec);
    voiceBtn.title = rec ? "正在听写（点击完成）" : "语音输入指令";
  }
}

function setAgentStreaming(busy) {
  agentState.streaming = busy;
  syncComposerActionButtons();
}

function getSpeechLangTag() {
  const uiLang = (window.MoltskinI18n && window.MoltskinI18n.getLang && window.MoltskinI18n.getLang()) || "zh-CN";
  const map = {
    "zh-CN": "zh-CN", "zh-TW": "zh-TW", en: "en-US", ja: "ja-JP", ko: "ko-KR",
    ru: "ru-RU", pt: "pt-BR", vi: "vi-VN", de: "de-DE", es: "es-ES", fr: "fr-FR",
    tr: "tr-TR", id: "id-ID", th: "th-TH", uk: "uk-UA", hi: "hi-IN", pl: "pl-PL", it: "it-IT",
    fa: "fa-IR", ar: "ar-SA",
  };
  return map[uiLang] || "zh-CN";
}

function cleanupVoiceMedia() {
  if (voiceState.mediaStream) {
    voiceState.mediaStream.getTracks().forEach((t) => t.stop());
    voiceState.mediaStream = null;
  }
  voiceState.mediaRec = null;
}

async function startMediaRecorderFallback() {
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    toast("当前浏览器环境不支持麦克风录音", true);
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    voiceState.mediaStream = stream;
    voiceState.chunks = [];
    const mime = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
      ? "audio/webm;codecs=opus"
      : (MediaRecorder.isTypeSupported("audio/mp4") ? "audio/mp4" : "");
    const mr = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
    voiceState.mediaRec = mr;
    voiceState.mode = "media";
    voiceState.recording = true;
    const inp = $("agentInput");
    if (inp) {
      voiceState.origPlaceholder = voiceState.origPlaceholder || inp.placeholder;
      inp.placeholder = "正在录音，说完点击右侧红色按钮转写…";
    }
    syncComposerActionButtons();

    mr.ondataavailable = (ev) => {
      if (ev.data && ev.data.size > 0) voiceState.chunks.push(ev.data);
    };
    mr.onstop = async () => {
      const usedMime = mr.mimeType || "audio/webm";
      const blob = new Blob(voiceState.chunks, { type: usedMime });
      cleanupVoiceMedia();
      voiceState.recording = false;
      syncComposerActionButtons();
      if (inp && voiceState.origPlaceholder) inp.placeholder = voiceState.origPlaceholder;
      if (blob.size < 200) return;
      try {
        toast("正在识别语音…");
        const b64 = await new Promise((resolve, reject) => {
          const r = new FileReader();
          r.onloadend = () => resolve(String(r.result || ""));
          r.onerror = reject;
          r.readAsDataURL(blob);
        });
        const res = await api("/agent/transcribe", {
          method: "POST",
          body: JSON.stringify({ audio_base64: b64, mime_type: usedMime, lang: getSpeechLangTag() }),
        });
        if (res?.text && inp) {
          const sep = inp.value && !/\s$/.test(inp.value) ? " " : "";
          inp.value = inp.value + sep + res.text;
          syncAgentComposerInputState();
          inp.focus();
        }
      } catch (err) {
        toast(err.message || "语音识别失败", true);
      }
    };
    mr.start();
  } catch (err) {
    cleanupVoiceMedia();
    voiceState.recording = false;
    syncComposerActionButtons();
    toast("无法访问麦克风，请允许麦克风权限", true);
  }
}

function stopVoiceDictation() {
  if (!voiceState.recording) return;
  if (voiceState.mode === "speech" && voiceState.recog) {
    try { voiceState.recog.stop(); } catch (_) {}
    voiceState.recog = null;
  } else if (voiceState.mode === "media" && voiceState.mediaRec && voiceState.mediaRec.state !== "inactive") {
    try { voiceState.mediaRec.stop(); } catch (_) {}
    return; // mr.onstop resets state after uploading
  }
  voiceState.recording = false;
  const inp = $("agentInput");
  if (inp && voiceState.origPlaceholder) inp.placeholder = voiceState.origPlaceholder;
  syncComposerActionButtons();
  if (inp) inp.focus();
}

function toggleVoiceDictation() {
  if (agentState.streaming) return;
  if (voiceState.recording) {
    stopVoiceDictation();
    return;
  }
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const inp = $("agentInput");
  if (!SR) {
    startMediaRecorderFallback();
    return;
  }
  try {
    const recog = new SR();
    recog.lang = getSpeechLangTag();
    recog.continuous = true;
    recog.interimResults = true;
    voiceState.recog = recog;
    voiceState.mode = "speech";
    voiceState.recording = true;
    voiceState.baseText = inp ? inp.value : "";
    voiceState.finalText = "";
    if (inp) {
      voiceState.origPlaceholder = voiceState.origPlaceholder || inp.placeholder;
      inp.placeholder = "正在听写，直接说话即可转为文字…";
    }
    syncComposerActionButtons();

    recog.onresult = (ev) => {
      let interim = "";
      for (let i = ev.resultIndex; i < ev.results.length; i++) {
        const seg = ev.results[i][0]?.transcript || "";
        if (ev.results[i].isFinal) voiceState.finalText += seg;
        else interim += seg;
      }
      if (inp) {
        const sep = voiceState.baseText && !/\s$/.test(voiceState.baseText) ? " " : "";
        inp.value = voiceState.baseText + (voiceState.finalText || interim ? sep : "") + voiceState.finalText + interim;
        syncAgentComposerInputState();
      }
    };
    recog.onerror = (ev) => {
      const code = ev?.error || "";
      voiceState.recog = null;
      voiceState.recording = false;
      if (inp && voiceState.origPlaceholder) inp.placeholder = voiceState.origPlaceholder;
      syncComposerActionButtons();
      if (code === "network" || code === "service-not-allowed") {
        startMediaRecorderFallback();
        return;
      }
      if (code && code !== "aborted" && code !== "no-speech") {
        toast(code === "not-allowed" ? "请在系统或浏览器中允许麦克风权限" : `语音听写中断：${code}`, true);
      }
    };
    recog.onend = () => {
      if (voiceState.mode === "speech" && voiceState.recording) {
        voiceState.recording = false;
        voiceState.recog = null;
        if (inp && voiceState.origPlaceholder) inp.placeholder = voiceState.origPlaceholder;
        syncComposerActionButtons();
        if (inp) inp.focus();
      }
    };
    recog.start();
  } catch (_) {
    startMediaRecorderFallback();
  }
}

async function stopAgentStream() {
  if (voiceState.recording && !agentState.streaming) {
    stopVoiceDictation();
    return;
  }
  if (voiceState.recording) stopVoiceDictation();
  if (agentState.abortCtrl) {
    agentState.abortCtrl.abort();
    agentState.abortCtrl = null;
  }
  if (typeof clearAllAiActing === "function") clearAllAiActing(0);
  if (agentState.sessionId) {
    try { await api("/agent/stop", { method: "POST", body: JSON.stringify({ session_id: agentState.sessionId }) }); } catch (_) {}
  }
  setAgentStreaming(false);
}
$("agentStopBtn").onclick = stopAgentStream;
$("agentVoiceBtn").onclick = toggleVoiceDictation;
window.addEventListener("pagehide", () => {
  if (!agentState.streaming || !agentState.sessionId || typeof authedFetch !== "function") return;
  try {
    authedFetch("/agent/stop", {
      method: "POST",
      body: JSON.stringify({ session_id: agentState.sessionId }),
      keepalive: true,
    }).catch(() => {});
  } catch (_) {}
});

/* ---------------- Streaming-Safe GFM Markdown Renderer & Clean Cards ---------------- */
function findProfileBySeq(seqNum) {
  const target = Number(seqNum);
  if (!Number.isInteger(target) || target <= 0) return null;
  for (const p of state.profiles || []) {
    if (p && Number(profileSeq(p.id)) === target) return p;
  }
  return null;
}

function renderAgentWinChipHtml(seqNum, suffixText = "") {
  const prof = findProfileBySeq(seqNum);
  if (!prof) return "";
  const running = prof.status === "running";
  const tip = running
    ? `点击聚焦窗口 #${seqNum} ${prof.name}（按住 Alt 引用到对话）`
    : `点击直接打开窗口 #${seqNum} ${prof.name}（按住 Alt 引用到对话）`;
  const extra = suffixText ? ` ${esc(suffixText)}` : "";
  return `<button type="button" class="ag-win-chip${running ? " is-running" : ""}" data-ag-win-id="${esc(prof.id)}" data-ag-win-seq="${seqNum}" title="${esc(tip)}"><span class="ag-win-dot" aria-hidden="true"></span><span>#${seqNum}${extra}</span></button>`;
}

function renderAgentInlineMd(rawLine) {
  const codes = [];
  const withPlaceholders = String(rawLine ?? "").replace(/`([^`\n]+)`/g, (_, codeTxt) => {
    const idx = codes.length;
    const winMatch = String(codeTxt).trim().match(/^#(\d{1,4})(?:\s+([^\n]{1,36}))?$/);
    const chipHtml = winMatch ? renderAgentWinChipHtml(Number(winMatch[1]), winMatch[2] || "") : "";
    codes.push(chipHtml || `<code>${esc(codeTxt)}</code>`);
    return `\x00CODE${idx}\x00`;
  });
  let html = esc(withPlaceholders);
  html = html.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;，。！？：；]|$)/g, "$1<em>$2</em>");
  html = html.replace(/(^|[\s(（：:、，,])#(\d{1,4})(?=\s+[\u4e00-\u9fffA-Za-z0-9]|[\s).,!?:;，。！？：；、）]|$)/g, (full, pre, numStr) => {
    const chip = renderAgentWinChipHtml(Number(numStr));
    return chip ? `${pre}${chip}` : full;
  });
  html = html.replace(/\x00CODE(\d+)\x00/g, (_, idx) => codes[Number(idx)] || "");
  return html;
}

function renderAgentMarkdown(rawText) {
  const src = String(rawText ?? "").replace(/\r\n/g, "\n");
  if (!src.trim()) return "";

  // Extract fenced code blocks (including unclosed trailing block during streaming)
  const blocks = [];
  const tokenized = src.replace(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)(?:```|$)/g, (_, lang, body) => {
    const idx = blocks.length;
    const langTag = String(lang || "").trim();
    blocks.push(
      `<div class="ag-code-block"><div class="ag-code-bar"><span class="ag-code-lang">${esc(langTag || "code")}</span><button type="button" class="ag-code-copy" data-ag-copy-code="1" title="复制代码"><svg class="i" aria-hidden="true"><use href="#i-copy"></use></svg><span>复制</span></button></div><pre class="ag-pre"><code>${esc(body.replace(/\n$/, ""))}</code></pre></div>`
    );
    return `\n\x00BLOCK${idx}\x00\n`;
  });

  const lines = tokenized.split("\n");
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) { i++; continue; }

    const blkMatch = trimmed.match(/^\x00BLOCK(\d+)\x00$/);
    if (blkMatch) {
      out.push(blocks[Number(blkMatch[1])] || "");
      i++;
      continue;
    }

    if (/^(-{3,}|\*{3,})$/.test(trimmed)) {
      out.push("<hr>");
      i++;
      continue;
    }

    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const tag = hMatch[1].length <= 2 ? "h4" : "h5";
      out.push(`<${tag}>${renderAgentInlineMd(hMatch[2])}</${tag}>`);
      i++;
      continue;
    }

    // GFM Table
    if (trimmed.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      const parseRow = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => renderAgentInlineMd(c.trim()));
      const headers = parseRow(line);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().includes("|") && !lines[i].trim().startsWith("\x00BLOCK")) {
        bodyRows.push(parseRow(lines[i]));
        i++;
      }
      const thHtml = headers.map((h) => `<th>${h}</th>`).join("");
      const tbHtml = bodyRows.map((r) => `<tr>${headers.map((_, ci) => `<td>${r[ci] ?? ""}</td>`).join("")}</tr>`).join("");
      out.push(`<div class="ag-table-wrap"><table class="ag-table"><thead><tr>${thHtml}</tr></thead><tbody>${tbHtml}</tbody></table></div>`);
      continue;
    }

    // Blockquote
    if (trimmed.startsWith(">")) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        qLines.push(renderAgentInlineMd(lines[i].trim().replace(/^>\s?/, "")));
        i++;
      }
      out.push(`<blockquote class="ag-quote">${qLines.join("<br>")}</blockquote>`);
      continue;
    }

    // Unordered list
    if (/^[-*•]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
        items.push(`<li>${renderAgentInlineMd(lines[i].trim().replace(/^[-*•]\s+/, ""))}</li>`);
        i++;
      }
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(`<li>${renderAgentInlineMd(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
        i++;
      }
      out.push(`<ol>${items.join("")}</ol>`);
      continue;
    }

    // Paragraph
    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(\x00BLOCK\d+\x00|#{1,4}\s+|[-*•]\s+|\d+\.\s+|>\s?|(-{3,}|\*{3,})$)/.test(lines[i].trim()) &&
      !(lines[i].includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1]))
    ) {
      pLines.push(renderAgentInlineMd(lines[i].trim()));
      i++;
    }
    if (pLines.length) out.push(`<p>${pLines.join("<br>")}</p>`);
  }

  return out.join("");
}

function agentCardHead(title, sub, rightHtml = "") {
  return `<div class="agent-card-head">
    <div class="agent-card-title"><strong>${esc(title)}</strong>${sub ? `<small>${esc(sub)}</small>` : ""}</div>
    ${rightHtml}
  </div>`;
}

function agentStepSummary(ev) {
  const summary = ev.summary || "";
  if (ev.tool === "compare_windows_snapshots" && !ev.card) {
    // Older releases counted returned screenshots and saved no per-window read status.
    const legacy = /^已并发采集 (\d+\/\d+) 个窗口的实时快照$/.exec(summary);
    if (legacy) return `截图 ${legacy[1]} · 未记录逐窗页面读取状态`;
  }
  return summary;
}

async function downloadAgentDataset(fmt, card) {
  try {
    const res = await authedFetch("/agent/export-data", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        format: fmt,
        title: card.title || card.endpoint || "moltskin-data",
        rows: Array.isArray(card.rows) ? card.rows : [],
        raw: card.raw ?? null,
        summary: `接口：${card.endpoint || ""}${card.query ? ` · 关键词：${card.query}` : ""}${card.profile ? ` · 窗口：${card.profile}` : ""}`,
      }),
    });
    if (!res.ok) throw new Error(`导出失败 (${res.status})`);
    const blob = await res.blob();
    const disp = res.headers.get("Content-Disposition") || "";
    const m = disp.match(/filename\*=UTF-8''([^;]+)/i);
    const filename = m ? decodeURIComponent(m[1]) : `${(card.endpoint || "data").replace(/[^\w-]+/g, "_")}.${fmt}`;
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
    toast(`已导出 ${filename}`);
  } catch (err) {
    toast(err.message || "导出失败", true);
  }
}

function renderStructuredCard(card) {
  const el = document.createElement("div");
  if (card.card_type === "scrape_data") {
    el.className = "agent-data-card";
    const rows = Array.isArray(card.rows) ? card.rows : [];
    const cols = [];
    const colSeen = new Set();
    for (const r of rows.slice(0, 20)) {
      if (!r || typeof r !== "object") continue;
      for (const k of Object.keys(r)) {
        if (!colSeen.has(k) && cols.length < 8) { colSeen.add(k); cols.push(k); }
      }
    }
    const fmtCell = (v) => {
      if (v == null) return "";
      const s = typeof v === "object" ? JSON.stringify(v) : String(v);
      return s.length > 80 ? s.slice(0, 80) + "…" : s;
    };
    const previewRows = rows.slice(0, 10);
    const hasShot = typeof card.screenshot === "string" && card.screenshot.startsWith("data:image/");
    const shotCaption = card.blocked
      ? "页面现场截图 · 触发登录或验证码限制（点击查看大图）"
      : (previewRows.length
          ? "页面现场截图 · 采集完成时的页面画面（点击查看大图）"
          : "页面现场截图 · 本次未解析到列表数据，可直接查看页面实际状态（点击查看大图）");
    const safeCardUrl = safeHttpUrl(card.url);
    const shotHtml = hasShot
      ? `<div class="agent-data-shot">
          <div class="agent-data-shot-head">
            <span>${esc(shotCaption)}</span>
            ${safeCardUrl ? `<a href="${esc(safeCardUrl)}" target="_blank" rel="noopener noreferrer" class="agent-data-shot-url" title="${esc(safeCardUrl)}">${esc(card.page_title || safeCardUrl)}</a>` : (card.page_title ? `<span class="agent-data-shot-url">${esc(card.page_title)}</span>` : "")}
          </div>
          <button type="button" class="agent-data-shot-btn" data-shot-zoom="1" title="点击放大查看完整截图">
            <img src="${esc(card.screenshot)}" alt="采集页面现场截图" loading="lazy">
          </button>
        </div>`
      : "";
    const hasTable = Boolean(cols.length && previewRows.length);
    const defaultView = (!hasTable || card.blocked) && hasShot ? "shot" : "table";
    const tableHtml = hasTable
      ? `<div class="agent-data-table-wrap"><table class="agent-data-table"><thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>${previewRows.map((r) => `<tr>${cols.map((c) => `<td title="${esc(typeof r[c] === "object" ? JSON.stringify(r[c]) : String(r[c] ?? ""))}">${esc(fmtCell(r[c]))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>${rows.length > 10 ? `<div class="agent-data-more">仅预览前 10 条（共 ${rows.length} 条），导出文件包含全部数据</div>` : ""}`
      : `<div class="agent-data-empty">暂无表格行，请切换 JSON 或现场截图查看</div>`;
    const jsonText = JSON.stringify(card.raw ?? rows, null, 2);
    const metaBadges = [
      `<span class="agent-data-pill ep">${esc(card.endpoint || card.title)}</span>`,
      card.profile ? `<span class="agent-data-pill">窗口 · ${esc(card.profile)}</span>` : `<span class="agent-data-pill">公共直连</span>`,
      `<span class="agent-data-pill">${Number(card.count || rows.length)} 条</span>`,
      card.elapsed_ms ? `<span class="agent-data-pill">${Number(card.elapsed_ms)}ms</span>` : "",
    ].filter(Boolean).join("");
    el.innerHTML = `
      <div class="agent-data-head">
        <div class="agent-data-title"><strong>本次调用</strong>${metaBadges}</div>
        <div class="agent-data-tabs" role="tablist">
          <button type="button" class="agent-data-tab${defaultView === "table" ? " active" : ""}" data-view="table">表格预览</button>
          ${hasShot ? `<button type="button" class="agent-data-tab${defaultView === "shot" ? " active" : ""}" data-view="shot">现场截图</button>` : ""}
          <button type="button" class="agent-data-tab" data-view="json">JSON</button>
        </div>
      </div>
      <div class="agent-data-pane" data-pane="table"${defaultView !== "table" ? " hidden" : ""}>${tableHtml}</div>
      ${hasShot ? `<div class="agent-data-pane" data-pane="shot"${defaultView !== "shot" ? " hidden" : ""}>${shotHtml}</div>` : ""}
      <div class="agent-data-pane" data-pane="json" hidden>
        <div class="agent-data-json-bar"><button type="button" class="btn small" data-copy-json="1">复制 JSON</button></div>
        <pre class="agent-data-json">${esc(jsonText.length > 24000 ? jsonText.slice(0, 24000) + "\n…（已截断，请点击下方 JSON 按钮导出完整文件）" : jsonText)}</pre>
      </div>
      <div class="agent-data-foot">
        <span class="agent-data-foot-label">导出：</span>
        <button type="button" class="btn small primary" data-export="xlsx">Excel (.xlsx)</button>
        <button type="button" class="btn small" data-export="csv">CSV</button>
        <button type="button" class="btn small" data-export="json">JSON</button>
        <button type="button" class="btn small" data-export="md">Markdown</button>
      </div>`;
    el.querySelectorAll("[data-view]").forEach((btn) => {
      btn.onclick = () => {
        const v = btn.dataset.view;
        el.querySelectorAll("[data-view]").forEach((b) => b.classList.toggle("active", b.dataset.view === v));
        el.querySelectorAll("[data-pane]").forEach((p) => { p.hidden = p.dataset.pane !== v; });
      };
    });
    el.querySelector("[data-copy-json]")?.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(jsonText);
        toast("已复制 JSON 到剪贴板");
      } catch {
        toast("复制失败，请使用导出 JSON 按钮", true);
      }
    });
    el.querySelectorAll("[data-export]").forEach((btn) => {
      btn.onclick = () => downloadAgentDataset(btn.dataset.export, card);
    });
    el.querySelector("[data-shot-zoom]")?.addEventListener("click", () => {
      if (!hasShot) return;
      const dlg = document.createElement("dialog");
      dlg.className = "agent-shot-lightbox";
      dlg.setAttribute("closedby", "any");
      dlg.innerHTML = `<div class="agent-shot-lightbox-bar"><span>${esc(card.page_title || card.endpoint || "页面截图")}</span><form method="dialog"><button class="btn small">关闭</button></form></div><img src="${esc(card.screenshot)}" alt="采集页面现场截图">`;
      bindDialogLightDismissFallback(dlg);
      dlg.addEventListener("close", () => dlg.remove());
      document.body.appendChild(dlg);
      dlg.showModal();
    });
    return el;
  }

  if (card.card_type === "memory_saved") {
    el.className = "agent-memory-card";
    const p = card.profile || {};
    const factsHtml = (card.facts || []).slice(-6).map((f) =>
      `<span class="agent-mem-fact" title="${esc(f.key)}：${esc(f.value)}"><span><b>${esc(f.key)}</b> · ${esc(f.value)}</span></span>`
    ).join("");
    el.innerHTML = `
      ${agentCardHead("已更新窗口记忆", `#${p.seq || "?"} ${p.name || ""}${p.account_username ? " · " + p.account_username : ""}`)}
      ${(card.persona || card.sop_playbook || factsHtml) ? `<div class="agent-card-body">
        ${card.persona ? `<div><div class="agent-sub-label" style="margin-bottom:3px">定位与语气</div><div class="agent-mem-persona">${esc(card.persona)}</div></div>` : ""}
        ${card.sop_playbook ? `<div><div class="agent-sub-label" style="margin-bottom:4px">标准操作流程 SOP</div><pre class="agent-mem-sop-pre">${esc(card.sop_playbook)}</pre></div>` : ""}
        ${factsHtml ? `<div><div class="agent-sub-label" style="margin-bottom:5px">规则</div><div class="agent-mem-facts">${factsHtml}</div></div>` : ""}
      </div>` : ""}`;
    return el;
  }

  if (card.card_type === "snapshot_report") {
    el.className = "agent-batch-card";
    const items = card.items || [];
    const readCount = items.filter((it) => it.ok).length;
    const imageCount = items.filter((it) => it.has_preview).length;
    const fields = card.requested_fields || [];
    let locatedCount = 0;
    const rows = items.map((it) => {
      const status = [it.ok ? "页面已读取" : "读取失败", it.has_preview ? "已截图" : "无截图"];
      if (it.ok && it.next_text_offset != null) status.push("还有后续正文");
      let fieldStatus = "";
      if (fields.length) {
        if (!it.ok || !Array.isArray(it.missing_fields)) {
          fieldStatus = "指定文本未核对";
        } else if (it.missing_fields.length) {
          fieldStatus = `未定位：${it.missing_fields.join("、")}`;
        } else {
          fieldStatus = "指定文本均已定位";
          locatedCount++;
        }
      }
      return `<div class="agent-batch-row">
        <div class="agent-prof-main">
          <div class="agent-prof-line">
            ${it.seq != null ? `<span class="agent-prof-seq">#${esc(it.seq)}</span>` : ""}
            <strong>${esc(it.name || it.profile_id)}</strong>
          </div>
          <div class="agent-prof-sub">${status.join(" · ")}</div>
          ${fieldStatus ? `<div class="agent-snapshot-source">${esc(fieldStatus)}</div>` : ""}
          ${[it.title, it.url, it.error].filter(Boolean).map((s) => `<div class="agent-snapshot-source">${esc(s)}</div>`).join("")}
        </div>
      </div>`;
    }).join("");
    let counts = `页面读取 ${readCount}/${items.length} · 截图 ${imageCount}/${items.length}`;
    if (fields.length) counts += ` · 指定文本全部定位 ${locatedCount}/${items.length} 窗`;
    el.innerHTML = agentCardHead("多窗口页面快照", counts) +
      `<div class="agent-card-body"><div class="agent-batch-list">${rows}</div></div>`;
    return el;
  }

  if (card.card_type === "batch_report") {
    el.className = "agent-batch-card";
    const items = card.items || [];
    const okCount = items.filter((it) => it.ok).length;
    const failCount = items.length - okCount;
    const pills = `<div class="agent-batch-stats">
      <span class="agent-pill ok">${okCount} 个窗口操作完成</span>
      ${failCount ? `<span class="agent-pill warn">${failCount} 失败</span>` : ""}
    </div>`;
    const rowsHtml = items.map((it) => `
      <div class="agent-batch-row">
        <span class="agent-row-status${it.ok ? "" : " err"}">${icon(it.ok ? "check" : "x")}</span>
        <div class="agent-prof-main">
          <div class="agent-prof-line"><span class="agent-prof-seq">#${esc(it.seq ?? "?")}</span><strong>${esc(it.name || it.profile_id)}</strong></div>
          <div class="agent-prof-sub"><span title="${esc(it.detail || it.error || "")}">${esc(it.detail || it.error || "已完成")}</span></div>
        </div>
        ${it.preview_image ? `<img src="${esc(it.preview_image)}" data-focus-frame="${esc(it.profile_id)}" width="52" height="34" alt="窗口预览">` : ""}
      </div>`).join("");
    el.innerHTML = `
      ${agentCardHead(card.title || "多窗口执行结果", `共 ${items.length} 个窗口`, pills)}
      <div class="agent-card-body"><div class="agent-batch-list">${rowsHtml}</div></div>`;
    el.querySelectorAll("[data-focus-frame]").forEach((img) => {
      img.onclick = () => {
        agentState.activeMonitorPid = img.dataset.focusFrame;
        agentState.monitorGrid = false;
        renderAgentMonitor();
      };
    });
    return el;
  }
  return el;
}

// Pre-computed 3D surging biometric fingerprint dot field (~460 particles, zero wireframe rings)
const _TAKEOVER_BIO_POINTS = (() => {
  const pts = [];
  for (let ring = 1; ring <= 12; ring++) {
    const count = 14 + ring * 5;
    for (let k = 0; k < count; k++) {
      const a = (k / count) * Math.PI * 2;
      const r = ring * 0.086;
      const warp = Math.sin(a * 2 + ring * 0.42) * 0.088 + Math.cos(a * 3 - ring * 0.28) * 0.042;
      const rx = (r + warp) * 1.48;
      const ry = (r + warp) * 0.82;
      const nx = Math.cos(a) * rx;
      const ny = Math.sin(a) * ry;
      pts.push({ nx, ny, dist: Math.hypot(nx, ny), ring, a });
    }
  }
  return pts;
})();

const _CF_BRAND_SVG = `<svg class="tk-brand-cf" viewBox="0 0 24 14" aria-hidden="true"><path fill="#F48120" d="M16.6 11.4h-11c-1.8 0-3.2-1.3-3.2-3 0-1.5 1.1-2.8 2.6-3 .6-2.4 2.8-4.2 5.4-4.2 2.8 0 5.1 2 5.5 4.7.3-.1.6-.1.9-.1 1.6 0 2.9 1.3 2.9 2.8 0 1.6-1.4 2.8-3.1 2.8Z"/><path fill="#FAAE40" d="M19.8 7.5c-.2 0-.4 0-.6.1.3.5.5 1.1.5 1.8 0 1-.4 1.8-1 2.4h2c1.2 0 2.1-.9 2.1-2.1 0-1.2-1-2.2-3-2.2Z"/></svg>`;

function _classifyTakeoverContext(title, reason, instructions, proxyRaw) {
  const combined = `${title || ""} ${reason || ""} ${instructions || ""}`;
  const hostMatch = combined.match(/\b([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z]{2,})+)\b/i);
  const host = hostMatch ? hostMatch[1].toLowerCase() : "";
  const proxyShort = String(proxyRaw || "").replace(/（跟随本机\s*IP）/g, "本机 IP").trim();
  const proxyTag = proxyShort ? ` · ${proxyShort}` : "";

  if (/cloudflare|turnstile|正在进行安全验证/i.test(combined)) {
    return {
      isCloudflare: true,
      hudIconHtml: _CF_BRAND_SVG,
      hudLabel: "需要过 Cloudflare",
      capText: `${host ? `${host} 需要过 Cloudflare` : "需要过 Cloudflare 验证"}${proxyTag}`,
      step1Title: "去大屏完成 Cloudflare 验证",
      step1Sub: reason || "自动等待未通过，请在大屏勾选或完成滑块验证",
      step2Title: "完成后点「已完成，继续」",
      step2Sub: "会自动确认页面，接着往下执行",
    };
  }
  if (/扫码|二维码|\bqr\b/i.test(combined)) {
    return {
      isCloudflare: false,
      hudIconHtml: `<svg class="i" aria-hidden="true"><use href="#i-shield"></use></svg>`,
      hudLabel: "需要扫码登录",
      capText: `${host ? `${host} 需要扫码登录` : "请去大屏扫码登录"}${proxyTag}`,
      step1Title: "去大屏扫码登录",
      step1Sub: reason || instructions || "扫描页面二维码完成登录",
      step2Title: "登录后点「已完成，继续」",
      step2Sub: "会自动确认登录状态，接着往下执行",
    };
  }
  if (/2fa|二次验证|短信|验证码|人机|滑块|captcha|recaptcha|hcaptcha|totp|otp|风控/i.test(combined)) {
    const is2fa = /2fa|二次验证|短信|totp|otp/i.test(combined);
    return {
      isCloudflare: false,
      hudIconHtml: `<svg class="i" aria-hidden="true"><use href="#i-shield"></use></svg>`,
      hudLabel: is2fa ? "需要二次验证" : "需要过安全验证",
      capText: `${host ? `${host} ` : ""}${is2fa ? "需要二次验证" : "需要安全验证"}${proxyTag}`,
      step1Title: is2fa ? "去大屏完成二次验证" : "去大屏完成安全验证",
      step1Sub: reason || instructions || "请在大屏手动完成页面校验",
      step2Title: "验证完点「已完成，继续」",
      step2Sub: "会自动确认页面，接着往下执行",
    };
  }
  return {
    isCloudflare: false,
    hudIconHtml: `<svg class="i" aria-hidden="true"><use href="#i-window"></use></svg>`,
    hudLabel: host ? `${host} · 需手动操作` : "需手动操作",
    capText: `${title || "请在大屏处理"}${proxyTag}`,
    step1Title: "去大屏完成当前操作",
    step1Sub: reason || instructions || "已暂停自动执行，请在大屏处理",
    step2Title: "弄完点「已完成，继续」",
    step2Sub: "会自动确认页面，接着往下执行",
  };
}

function _mountTakeoverBioCanvas(stageEl, canvasEl, cardEl, getState) {
  if (!stageEl || !canvasEl) return () => {};
  const ctx = canvasEl.getContext("2d");
  if (!ctx) return () => {};

  const tilt = { tx: 0, ty: 0, cx: 0, cy: 0 };
  const onMove = (e) => {
    const r = stageEl.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const nx = (e.clientX - r.left) / r.width;
    const ny = (e.clientY - r.top) / r.height;
    stageEl.style.setProperty("--mx", `${(nx * 100).toFixed(1)}%`);
    stageEl.style.setProperty("--my", `${(ny * 100).toFixed(1)}%`);
    tilt.tx = (nx - 0.5) * 2;
    tilt.ty = (ny - 0.5) * 2;
  };
  const onLeave = () => { tilt.tx = 0; tilt.ty = 0; };
  stageEl.addEventListener("pointermove", onMove);
  stageEl.addEventListener("pointerleave", onLeave);

  let rafId = 0;
  let stopped = false;
  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const drawFrame = (t) => {
    const r = canvasEl.getBoundingClientRect();
    if (r.width < 12 || r.height < 12) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const tw = Math.round(r.width * dpr);
    const th = Math.round(r.height * dpr);
    if (canvasEl.width !== tw || canvasEl.height !== th) {
      canvasEl.width = tw;
      canvasEl.height = th;
    }
    const w = r.width;
    const h = r.height;
    const st = getState();
    const opened = Boolean(st.opened);
    const resolved = Boolean(st.resolved);
    const hasLiveBg = Boolean(st.hasLiveBg);
    const op = resolved ? 0.35 : (hasLiveBg ? 0.72 : 1.0);

    tilt.cx += (tilt.tx - tilt.cx) * 0.09;
    tilt.cy += (tilt.ty - tilt.cy) * 0.09;

    const cx = w * 0.5 + tilt.cx * 7;
    const cy = h * 0.53 + tilt.cy * 4.5;
    const scale = Math.min(w * 0.42, h * 0.67);

    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);
    ctx.globalCompositeOperation = "lighter";

    const cMain = opened ? "16,185,129" : "99,102,241";
    const cSec = "56,189,248";
    const bg1 = ctx.createRadialGradient(cx, cy, 4, cx, cy, scale * 1.65);
    bg1.addColorStop(0, `rgba(${cMain}, ${(0.30 * op).toFixed(3)})`);
    bg1.addColorStop(0.55, `rgba(${cSec}, ${(0.12 * op).toFixed(3)})`);
    bg1.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = bg1;
    ctx.fillRect(0, 0, w, h);

    const wavePos = (t * 0.44) % 1.45;
    const waveFade = Math.max(0, 1 - wavePos / 1.45);
    const sweepX = ((t * 0.26) % 1.45 - 0.22) * w;
    const sGrad = ctx.createLinearGradient(sweepX - 64, 0, sweepX + 64, 0);
    sGrad.addColorStop(0, "rgba(129,140,248,0)");
    sGrad.addColorStop(0.5, `rgba(${opened ? "52,211,153" : "129,140,248"}, ${(0.11 * op).toFixed(3)})`);
    sGrad.addColorStop(1, "rgba(129,140,248,0)");
    ctx.fillStyle = sGrad;
    ctx.fillRect(sweepX - 64, 0, 128, h);

    for (let i = 0; i < _TAKEOVER_BIO_POINTS.length; i++) {
      const pt = _TAKEOVER_BIO_POINTS[i];
      const zWave =
        Math.sin(pt.dist * 7.5 - t * 2.1 + pt.a * 0.8) * 0.82 +
        Math.cos(pt.nx * 3.2 - t * 1.15) * 0.18;
      const tiltY = pt.ny * 0.92 - zWave * 0.062;
      const persp = 1 + zWave * 0.055;
      const px = cx + (pt.nx * persp + tilt.cx * (zWave + 1) * 0.05) * scale;
      const py = cy + (tiltY * persp + tilt.cy * (zWave + 1) * 0.035) * scale;

      const distToWave = Math.abs(pt.dist - wavePos * 1.25);
      const waveSpark = Math.max(0, 1 - distToWave * 3.8) * (0.35 + 0.65 * waveFade);
      const beamSpark = Math.max(0, 1 - Math.abs(px - sweepX) / 48);
      const energy = Math.min(1, waveSpark * 0.88 + beamSpark * 0.72);

      const depth = (zWave + 1) * 0.5;
      const rad = 0.85 + depth * 0.98 + energy * 1.22;
      const alpha = (0.18 + depth * 0.27 + energy * 0.56) * op;

      if (energy > 0.28) {
        ctx.beginPath();
        ctx.arc(px, py, rad * 2.55, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(${opened ? "110,231,183" : "165,180,252"}, ${(energy * 0.24 * op).toFixed(3)})`;
        ctx.fill();
      }

      ctx.beginPath();
      ctx.arc(px, py, rad, 0, Math.PI * 2);
      const col = energy > 0.44
        ? (opened ? "209,250,229" : "238,242,255")
        : (opened ? "94,234,212" : (pt.ring % 2 === 0 ? "165,180,252" : "125,211,252"));
      ctx.fillStyle = `rgba(${col}, ${Math.min(0.98, alpha).toFixed(3)})`;
      ctx.fill();
    }
    ctx.restore();
  };

  const loop = (now) => {
    if (stopped) return;
    if (!cardEl.isConnected || cardEl.dataset.resolved === "1" || cardEl.dataset.superseded === "1") {
      if (cardEl.isConnected) drawFrame(1.4);
      stop();
      return;
    }
    if (!document.hidden) drawFrame(now * 0.001);
    rafId = requestAnimationFrame(loop);
  };

  const stop = () => {
    stopped = true;
    if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    stageEl.removeEventListener("pointermove", onMove);
    stageEl.removeEventListener("pointerleave", onLeave);
  };

  if (reduced) {
    requestAnimationFrame(() => drawFrame(1.6));
  } else {
    rafId = requestAnimationFrame(loop);
  }
  return stop;
}

function buildInteractiveConfirmCard(ev, botContainer) {
  const card = document.createElement("div");
  const kind = ev.confirm_kind || "account";
  card.className = ("agent-confirm-card " + (kind === "takeover" ? "takeover" : kind === "publish" ? "publish" : kind === "picker" ? "picker" : "")).trim();

  // Card Type 0: Human Takeover Card (3D Surging Biometric Lightfield × 01→02 Porcelain Dual-Step Rail)
  if (kind === "takeover") {
    const prof = ev.profile || (Array.isArray(ev.profiles) ? ev.profiles[0] : null);
    const targetPid = String(prof?.id || "");
    const title = ev.title || "等待人工接管处理";
    const reason = String(ev.reason || "").trim();
    const instructions = String(ev.instructions || "").trim();
    const winLabel = prof ? `#${prof.seq ?? "?"} ${prof.name || prof.id || "目标窗口"}` : "目标浏览器窗口";
    const ctxInfo = _classifyTakeoverContext(title, reason, instructions, prof?.proxy || "");

    // Optional live frame backdrop if monitor already holds a crisp frame for this exact window
    const monImg = typeof $ === "function" ? $("agentMonitorImg") : null;
    const liveSrc = (targetPid && monImg && monImg.src && monImg.src.startsWith("data:image/") && agentState.monitorPid === targetPid)
      ? monImg.src
      : "";

    card.innerHTML = `
      <div class="tk-bio-stage${targetPid ? " is-clickable" : ""}" data-tk-stage="1">
        ${liveSrc ? `<img class="tk-bio-liveimg" src="${liveSrc}" alt="" aria-hidden="true">` : ""}
        <canvas class="tk-bio-canvas" aria-hidden="true"></canvas>
        <div class="tk-hud-top">
          <span class="tk-hud-chip tk-hud-win">
            ${prof ? `<span class="tk-hud-ico" aria-hidden="true">${agentAvatar(prof, true)}</span>` : ""}
            <span>${esc(winLabel)}</span>
          </span>
          <span class="tk-hud-chip tk-hud-ctx${ctxInfo.isCloudflare ? " is-cf" : ""}">
            ${ctxInfo.hudIconHtml}
            <span>${esc(ctxInfo.hudLabel)}</span>
          </span>
        </div>
        <div class="tk-stage-center">
          ${targetPid
            ? `<button type="button" class="tk-launch-pill" data-takeover-open="${esc(targetPid)}"><svg class="i" aria-hidden="true"><use href="#i-arrow-up-right"></use></svg><span>进入接管大屏</span></button>`
            : `<span class="tk-launch-pill is-static">${ctxInfo.hudIconHtml}<span>${esc(ctxInfo.hudLabel)}</span></span>`}
          <span class="tk-stage-cap">${esc(ctxInfo.capText)}</span>
        </div>
      </div>
      <div class="agent-card-body tk-body">
        <div class="tk-steps">
          <div class="tk-step is-active" data-tk-step="1">
            <span class="tk-step-num" data-tk-num="1">01</span>
            <div class="tk-step-txt">
              <strong>${esc(ctxInfo.step1Title)}</strong>
              <small>${esc(ctxInfo.step1Sub)}</small>
            </div>
            <span class="tk-step-state" data-tk-state="1">${targetPid ? "待打开" : "待处理"}</span>
          </div>
          <div class="tk-step" data-tk-step="2">
            <span class="tk-step-num" data-tk-num="2">02</span>
            <div class="tk-step-txt">
              <strong>${esc(ctxInfo.step2Title)}</strong>
              <small>${esc(ctxInfo.step2Sub)}</small>
            </div>
          </div>
        </div>
        <div class="tk-note-wrap" data-tk-note-wrap>
          <input type="text" class="agent-takeover-note" data-takeover-note placeholder="带句话给 AI（可选，如：已过验证 / 已登录），回车继续" autocomplete="off">
        </div>
      </div>
      <div class="agent-card-foot agent-confirm-btns tk-foot">
        <button type="button" class="btn small agent-takeover-abort" data-cfm="no">停止</button>
        <div class="tk-foot-right">
          <button type="button" class="btn small tk-note-toggle" data-tk-note-toggle aria-expanded="false">备注</button>
          <button type="button" class="btn small primary agent-takeover-resume" data-cfm="yes">已完成，继续</button>
        </div>
      </div>`;

    let takeoverResolved = false;
    let takeoverInFlight = false;
    let viewportOpened = false;

    const stageEl = card.querySelector("[data-tk-stage]");
    const canvasEl = card.querySelector(".tk-bio-canvas");
    const stopBioCanvas = _mountTakeoverBioCanvas(stageEl, canvasEl, card, () => ({
      opened: viewportOpened,
      resolved: takeoverResolved,
      hasLiveBg: Boolean(liveSrc),
    }));

    const markViewportOpened = () => {
      if (takeoverResolved) return;
      viewportOpened = true;
      card.dataset.opened = "1";
      const launchBtn = card.querySelector("[data-takeover-open]");
      if (launchBtn) {
        launchBtn.classList.add("is-opened");
        const span = launchBtn.querySelector("span");
        if (span) span.textContent = "大屏已打开 · 重新聚焦";
      }
      const s1 = card.querySelector('[data-tk-step="1"]');
      const s2 = card.querySelector('[data-tk-step="2"]');
      const n1 = card.querySelector('[data-tk-num="1"]');
      const st1 = card.querySelector('[data-tk-state="1"]');
      if (s1) { s1.classList.remove("is-active"); s1.classList.add("is-done"); }
      if (s2) s2.classList.add("is-active");
      if (n1) n1.innerHTML = `<svg class="i" aria-hidden="true"><use href="#i-check"></use></svg>`;
      if (st1) st1.textContent = "已打开";
    };

    const openTargetViewport = () => {
      if (!targetPid || takeoverResolved) return;
      markViewportOpened();
      if (typeof openLiveViewport === "function") {
        openLiveViewport(targetPid);
      }
    };

    const resolveTakeover = async (approved, noteOverride) => {
      if (takeoverResolved || takeoverInFlight || agentState.streaming || card.dataset.superseded === "1") return;
      takeoverInFlight = true;
      const noteInput = card.querySelector("[data-takeover-note]");
      const note = typeof noteOverride === "string" && noteOverride.trim()
        ? noteOverride.trim()
        : (noteInput?.value || "").trim();
      const clickedBtn = card.querySelector(approved ? '[data-cfm="yes"]' : '[data-cfm="no"]');
      const origClickedHtml = clickedBtn ? clickedBtn.innerHTML : "";
      if (clickedBtn) clickedBtn.textContent = "提交中…";
      if (noteInput) noteInput.disabled = true;
      card.querySelectorAll("button").forEach((b) => { b.disabled = true; });
      const finalizeResolved = (okFlag, labelText) => {
        if (takeoverResolved) return;
        takeoverResolved = true;
        card.dataset.resolved = "1";
        stopBioCanvas();
        const s1 = card.querySelector('[data-tk-step="1"]');
        const s2 = card.querySelector('[data-tk-step="2"]');
        const n1 = card.querySelector('[data-tk-num="1"]');
        const n2 = card.querySelector('[data-tk-num="2"]');
        const st1 = card.querySelector('[data-tk-state="1"]');
        if (okFlag) {
          if (s1) { s1.classList.remove("is-active"); s1.classList.add("is-done"); }
          if (s2) { s2.classList.remove("is-active"); s2.classList.add("is-done"); }
          if (n1) n1.innerHTML = `<svg class="i" aria-hidden="true"><use href="#i-check"></use></svg>`;
          if (n2) n2.innerHTML = `<svg class="i" aria-hidden="true"><use href="#i-check"></use></svg>`;
          if (st1) st1.textContent = "已完成";
        }
        if (agentState.pendingTakeover?.confirm_id === ev.confirm_id) {
          agentState.pendingTakeover = null;
        }
        agentState.pausedForTakeoverPid = "";
        agentState.awaitingConfirmPids.clear();
        syncAgentMonitorChrome();
        if (targetPid && typeof window._syncLiveStageAiAura === "function") {
          window._syncLiveStageAiAura(targetPid, 0);
        }
        const foot = card.querySelector(".agent-confirm-btns");
        if (foot) foot.innerHTML = agentResolvedHtml(okFlag, labelText);
      };
      const resolvedText = approved
        ? (note ? `已继续执行（${note}）` : "已继续执行")
        : "已停止任务";
      const res = await consumeAgentSSE("/agent/confirm", {
        session_id: agentState.sessionId,
        confirm_id: ev.confirm_id,
        approved,
        reject_note: note || undefined,
        mode: agentState.mode,
        input_mode: agentState.inputMode,
      }, botContainer, {
        onConfirmResolved: () => finalizeResolved(approved, resolvedText),
      });
      takeoverInFlight = false;
      if (takeoverResolved || res?.confirmed) return;
      if (res?.errorCode === "CONFIRM_EXPIRED") {
        finalizeResolved(false, "确认已过期");
        return;
      }
      if (card.isConnected && card.dataset.superseded !== "1") {
        if (clickedBtn) clickedBtn.innerHTML = origClickedHtml;
        if (noteInput) noteInput.disabled = false;
        card.querySelectorAll("button").forEach((b) => { b.disabled = false; });
        agentState.pausedForTakeoverPid = targetPid;
        agentState.pendingTakeover = takeoverHandle;
        syncAgentMonitorChrome();
        if (targetPid && typeof window._syncLiveStageAiAura === "function") {
          window._syncLiveStageAiAura(targetPid, 0);
        }
      }
    };

    const takeoverHandle = {
      confirm_id: ev.confirm_id,
      profile_id: targetPid,
      submit: (noteText) => resolveTakeover(true, noteText),
      cancel: () => resolveTakeover(false, ""),
    };
    agentState.pausedForTakeoverPid = targetPid;
    agentState.pendingTakeover = takeoverHandle;
    window._resumeAgentTakeover = (noteText) => {
      if (agentState.pendingTakeover?.submit) {
        return agentState.pendingTakeover.submit(noteText);
      }
    };
    if (targetPid && typeof window._syncLiveStageAiAura === "function") {
      window._syncLiveStageAiAura(targetPid, 0);
    }

    card.querySelector("[data-takeover-open]")?.addEventListener("click", (e) => {
      e.stopPropagation();
      openTargetViewport();
    });
    if (targetPid && stageEl) {
      stageEl.addEventListener("click", openTargetViewport);
    }
    card.querySelector("[data-tk-note-toggle]")?.addEventListener("click", (e) => {
      const wrap = card.querySelector("[data-tk-note-wrap]");
      const btn = e.currentTarget;
      if (!wrap) return;
      const open = wrap.classList.toggle("is-open");
      if (btn) {
        btn.classList.toggle("is-active", open);
        btn.setAttribute("aria-expanded", String(open));
      }
      if (open) {
        card.querySelector("[data-takeover-note]")?.focus();
      }
    });
    card.querySelector("[data-takeover-note]")?.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        resolveTakeover(true);
      }
    });
    card.querySelector('[data-cfm="yes"]').onclick = () => resolveTakeover(true);
    card.querySelector('[data-cfm="no"]').onclick = () => resolveTakeover(false);
    return card;
  }

  // Card Type A: Interactive Multi-Account Picker (`ask_account_choice`)
  if (kind === "picker") {
    const candidates = ev.profiles || (ev.profile ? [ev.profile] : []);
    const inputType = ev.allow_multiple === false ? "radio" : "checkbox";
    const optsHtml = candidates.map((p, idx) => {
      const checked = idx === 0;
      const stateHtml = p.virtual
        ? `<span class="agent-prof-state">将新建</span>`
        : agentProfileState(p);
      return `
      <label class="agent-picker-opt">
        <input type="${inputType}" name="cfm_${esc(ev.confirm_id)}" value="${esc(p.id)}" ${checked ? "checked" : ""}>
        ${p.virtual ? `<span class="agent-avatar" aria-hidden="true">${icon("plus")}</span>` : agentAvatar(p)}
        ${agentProfileMain(p)}
        ${stateHtml}
      </label>`;
    }).join("");

    card.innerHTML = `
      ${agentCardHead("选择目标窗口", ev.question || "勾选本次要操作的浏览器窗口",
        `<span class="agent-pill">${inputType === "radio" ? "单选" : "可多选"}</span>`)}
      <div class="agent-card-body"><div class="agent-confirm-profs">${optsHtml}</div></div>
      <div class="agent-card-foot agent-confirm-btns">
        <button type="button" class="btn small" data-cfm="no">取消</button>
        <button type="button" class="btn small primary" data-cfm="yes">继续</button>
      </div>`;

    const updateCount = () => {
      const n = card.querySelectorAll("input:checked").length;
      const btn = card.querySelector('[data-cfm="yes"]');
      if (btn) btn.textContent = n ? `继续 (${n})` : "继续";
    };
    card.querySelectorAll("input").forEach((i) => { i.onchange = updateCount; });
    updateCount();

    let pickerResolved = false;
    let pickerInFlight = false;
    const submitPicker = async (approved) => {
      if (pickerResolved || pickerInFlight || agentState.streaming || card.dataset.superseded === "1") return;
      const selected = [...card.querySelectorAll("input:checked")].map((i) => i.value);
      if (approved && !selected.length) return toast("请至少勾选 1 个目标窗口", true);
      pickerInFlight = true;
      const clickedBtn = card.querySelector(approved ? '[data-cfm="yes"]' : '[data-cfm="no"]');
      const origClickedText = clickedBtn ? clickedBtn.textContent : "";
      if (clickedBtn) clickedBtn.textContent = "提交中…";
      card.querySelectorAll("input, button").forEach((el) => { el.disabled = true; });
      const resolvedText = approved ? `已选定 ${selected.length} 个窗口` : "已取消";
      const finalizePicker = (okFlag, labelText) => {
        if (pickerResolved) return;
        pickerResolved = true;
        card.dataset.resolved = "1";
        card.querySelectorAll("input").forEach((i) => { i.disabled = true; });
        const foot = card.querySelector(".agent-confirm-btns");
        if (foot) foot.innerHTML = agentResolvedHtml(okFlag, labelText);
      };
      const res = await consumeAgentSSE("/agent/confirm", {
        session_id: agentState.sessionId,
        confirm_id: ev.confirm_id,
        approved,
        selected_profile_ids: selected,
        mode: agentState.mode,
        input_mode: agentState.inputMode,
      }, botContainer, {
        onConfirmResolved: () => finalizePicker(approved, resolvedText),
      });
      pickerInFlight = false;
      if (pickerResolved || res?.confirmed) return;
      if (res?.errorCode === "CONFIRM_EXPIRED") {
        finalizePicker(false, "确认已过期");
        return;
      }
      if (card.isConnected && card.dataset.superseded !== "1") {
        if (clickedBtn) clickedBtn.textContent = origClickedText;
        card.querySelectorAll("input, button").forEach((el) => { el.disabled = false; });
        updateCount();
      }
    };
    card.querySelector('[data-cfm="yes"]').onclick = () => submitPicker(true);
    card.querySelector('[data-cfm="no"]').onclick = () => submitPicker(false);
    return card;
  }

  // Card Type B & C: Clean Approval Gate Card (zero demo boilerplate)
  const profList = (ev.profiles && ev.profiles.length) ? ev.profiles : (ev.profile ? [ev.profile] : []);
  const isPublish = kind === "publish";
  const actionsArr = Array.isArray(ev.actions) ? ev.actions : [];
  const hasAutofill = actionsArr.some((a) => a.tool === "autofill_login");
  const isMultiWin = profList.length > 1;
  card.classList.add("gate-card");
  if (hasAutofill) card.classList.add("cred-gate");

  const headTitle = hasAutofill
    ? "确认填入账号凭据"
    : (isMultiWin ? `确认操作 ${profList.length} 个窗口` : "确认执行窗口操作");

  const gateRowsHtml = profList.map((prof) => {
    const pid = String(prof.id || "");
    const matched = actionsArr.filter((a) => a.profile?.id === pid);
    const autofillAct = matched.find((a) => a.tool === "autofill_login")
      || (!isMultiWin ? actionsArr.find((a) => a.tool === "autofill_login") : null);
    const isRunning = prof.status === "running";
    const stateDot = `<span class="agent-win-state${isRunning ? " on" : ""}" title="${isRunning ? "窗口运行中" : "待后台启动"}">${isRunning ? "运行中" : "待启动"}</span>`;
    const proxyRaw = String(prof.proxy || "").replace("（跟随本机 IP）", "");
    const hasSavedCred = Boolean(prof.account_username || prof.has_password || prof.has_totp);
    const autoOpenCred = Boolean(autofillAct && !hasSavedCred);
    const defaultSubmit = Boolean(autofillAct && autofillAct.submit);

    let credMetaHtml = "";
    if (autofillAct) {
      if (hasSavedCred) {
        const parts = [];
        if (prof.account_username) parts.push(`账号 ${esc(prof.account_username)}`);
        if (prof.has_password) parts.push("已存密码");
        if (prof.has_totp) parts.push("2FA");
        credMetaHtml = `<span class="agent-cred-tag ok">${parts.join(" · ")}</span>`;
      } else {
        credMetaHtml = `<span class="agent-cred-tag missing">未保存账密</span>`;
      }
    } else if (prof.account_username) {
      credMetaHtml = `<span class="agent-gate-handle">${esc(prof.account_username)}</span>`;
    }

    const chipTxt = isMultiWin && matched.length
      ? matched.map((a) => a.chip || a.title).slice(0, 2).join(" · ")
      : "";

    const credDrawerHtml = autofillAct ? `
      <div class="agent-cred-drawer" data-cred-box="${esc(pid)}" ${autoOpenCred ? "" : "hidden"}>
        <div class="agent-cred-fields">
          <input type="text" class="agent-cred-input" data-cred-user="${esc(pid)}" value="${esc(prof.account_username || "")}" placeholder="账号 / 手机号 / 邮箱" autocomplete="off" spellcheck="false">
          <input type="password" class="agent-cred-input" data-cred-pass="${esc(pid)}" placeholder="${prof.has_password ? "已托管（留空不变）" : "登录密码（本地加密）"}" autocomplete="new-password">
        </div>
        <div class="agent-cred-opts">
          <label class="agent-inline-chk"><input type="checkbox" data-cred-save="${esc(pid)}" checked><span>保存到窗口凭据</span></label>
          <label class="agent-inline-chk"><input type="checkbox" data-cred-submit="${esc(pid)}" ${defaultSubmit ? "checked" : ""}><span>自动点击登录</span></label>
        </div>
      </div>` : "";

    return `<div class="agent-gate-item" data-gate-pid="${esc(pid)}">
      <div class="agent-gate-row">
        ${isMultiWin ? `<input type="checkbox" class="agent-gate-win-chk" data-win-chk value="${esc(pid)}" checked aria-label="勾选窗口 #${esc(prof.seq ?? "?")}">` : ""}
        ${agentAvatar(prof, true)}
        <div class="agent-gate-win-main">
          <div class="agent-gate-win-top">
            <span class="agent-prof-seq">#${esc(prof.seq ?? "?")}</span>
            <strong>${esc(prof.name || pid)}</strong>
            ${stateDot}
            ${chipTxt ? `<span class="agent-gate-act">${esc(chipTxt)}</span>` : ""}
          </div>
          <div class="agent-gate-win-sub">
            ${proxyRaw ? `<span class="agent-gate-proxy">${esc(proxyRaw)}</span>` : ""}
            ${credMetaHtml}
          </div>
        </div>
        <div class="agent-gate-win-btns">
          ${autofillAct ? `<button type="button" class="agent-mini-btn${autoOpenCred ? " active" : ""}" data-toggle-cred="${esc(pid)}" title="在本地直接补填或修改账号密码">${hasSavedCred ? "改账密" : "补填"}</button>` : ""}
          <button type="button" class="agent-mini-btn icon-only" data-preview-win="${esc(pid)}" data-win-running="${isRunning ? "1" : "0"}" title="${isRunning ? "打开内嵌画面" : "窗口尚未启动"}"><svg class="i"><use href="#i-eye"/></svg></button>
        </div>
      </div>
      ${credDrawerHtml}
    </div>`;
  }).join("");

  const showPlanList = !(actionsArr.length === 1 && actionsArr[0].tool === "autofill_login");
  const renderPlanStep = (a, idx) => {
    const cleanTitle = String(a.title || a.chip || a.tool || "").replace(/\s*·\s*#\d+\s+.+$/, "");
    const hasFullArgs = typeof a.args_json === "string" && a.args_json.length > 0;
    const extra = hasFullArgs ? "" : (a.url || a.selector || a.detail || "");
    const showExtra = extra && extra !== "Page.createIsolatedWorld" && !cleanTitle.includes(extra);
    const totalChars = Number(a.args_total_chars || (a.args_json ? a.args_json.length : 0));
    const truncNote = a.args_truncated ? `，已截断至 ${a.args_json.length} 字符` : "";
    const isMcp = String(a.tool || "").startsWith("mcp__");
    const argsBlockHtml = hasFullArgs
      ? `<details class="agent-plan-args"${isMcp ? " open" : ""}>
          <summary>完整参数（${totalChars} 字符${truncNote}）</summary>
          <pre class="agent-plan-args-pre">${esc(a.args_json)}</pre>
        </details>`
      : "";
    return `<li class="agent-plan-step${hasFullArgs ? " has-args" : ""}">
      <div class="agent-plan-step-head">
        ${actionsArr.length > 1 ? `<span class="agent-plan-idx">${idx + 1}</span>` : ""}
        <span class="agent-plan-title">${esc(cleanTitle || a.chip || a.tool)}</span>
        ${showExtra ? `<code class="agent-plan-detail" title="${esc(extra)}">${esc(extra)}</code>` : ""}
      </div>
      ${argsBlockHtml}
    </li>`;
  };
  const visibleActions = showPlanList ? actionsArr.slice(0, 6) : [];
  const overflowActions = showPlanList ? actionsArr.slice(6) : [];
  const planItemsHtml = visibleActions.map((a, idx) => renderPlanStep(a, idx)).join("");
  const hasOverflowMcp = overflowActions.some((a) => String(a.tool || "").startsWith("mcp__") || (typeof a.args_json === "string" && a.args_json.length > 0));
  const overflowHtml = overflowActions.length
    ? `<details class="agent-plan-more"${hasOverflowMcp ? " open" : ""}><summary>其余 ${overflowActions.length} 步按序执行</summary><ol class="agent-plan-list" start="7">${overflowActions.map((a, idx) => renderPlanStep(a, idx + 6)).join("")}</ol></details>`
    : "";

  const drafts = ev.editable_drafts || [];
  const draftsHtml = drafts.map((d) => {
    const p = d.profile || {};
    const label = p.name ? `#${p.seq || "?"} ${p.name}` : "待输入文案";
    return `<div class="agent-draft-editor">
      <div class="agent-draft-editor-head">${agentAvatar(p, true)}<strong>${esc(label)}</strong><small data-count>${String(d.text || "").length} 字</small></div>
      <textarea data-draft-key="${esc(d.key)}" aria-label="${esc(label)} 草稿">${esc(d.text)}</textarea>
    </div>`;
  }).join("");

  const baseApproveText = "批准执行";
  const initApproveLabel = isMultiWin ? `${baseApproveText} (${profList.length})` : baseApproveText;

  card.innerHTML = `
    ${agentCardHead(headTitle, "")}
    <div class="agent-card-body">
      ${gateRowsHtml ? `<div class="agent-gate-list">${gateRowsHtml}</div>` : ""}
      ${planItemsHtml ? `<div class="agent-gate-plan">${actionsArr.length > 1 ? `<div class="agent-sub-label">执行步骤（${actionsArr.length}）</div>` : ""}<ol class="agent-plan-list">${planItemsHtml}</ol>${overflowHtml}</div>` : ""}
      ${draftsHtml ? `<div style="display:flex;flex-direction:column;gap:8px"><div class="agent-sub-label">草稿内容</div>${draftsHtml}</div>` : ""}
    </div>
    <div class="agent-card-foot agent-confirm-btns">
      ${!isPublish
        ? `<label class="agent-trust-chk" title="勾选后，本对话后续操控该窗口不再重复询问"><input type="checkbox" data-trust-session><span>本对话免审此窗</span></label>`
        : ""}
      <button type="button" class="btn small" data-cfm="no">取消</button>
      <button type="button" class="btn small primary" data-cfm="yes" title="快捷键 ⌘Enter / Ctrl+Enter"><span data-approve-lbl>${initApproveLabel}</span></button>
    </div>`;

  card.querySelectorAll("textarea[data-draft-key]").forEach((ta) => {
    ta.addEventListener("input", () => {
      const counter = ta.parentElement.querySelector("[data-count]");
      if (counter) counter.textContent = `${ta.value.length} 字`;
    });
  });

  // Multi-window selective checkboxes
  const winChks = [...card.querySelectorAll("[data-win-chk]")];
  if (winChks.length) {
    const syncWinCount = () => {
      const n = winChks.filter((c) => c.checked).length;
      const lbl = card.querySelector("[data-approve-lbl]");
      const yesBtn = card.querySelector('[data-cfm="yes"]');
      if (lbl) lbl.textContent = n ? `${baseApproveText} (${n})` : baseApproveText;
      if (yesBtn) yesBtn.disabled = n === 0;
      winChks.forEach((c) => {
        const item = c.closest(".agent-gate-item");
        if (item) item.classList.toggle("is-unchecked", !c.checked);
      });
    };
    winChks.forEach((c) => { c.onchange = syncWinCount; });
  }

  // Toggle inline local credential drawer
  card.querySelectorAll("[data-toggle-cred]").forEach((btn) => {
    btn.onclick = () => {
      const pid = btn.dataset.toggleCred;
      const box = card.querySelector(`[data-cred-box="${CSS.escape(pid)}"]`);
      if (!box) return;
      const willShow = box.hasAttribute("hidden");
      if (willShow) {
        box.removeAttribute("hidden");
        btn.classList.add("active");
        const firstInput = box.querySelector("input");
        if (firstInput) firstInput.focus();
      } else {
        box.setAttribute("hidden", "");
        btn.classList.remove("active");
      }
    };
  });

  // One-click live viewport preview
  card.querySelectorAll("[data-preview-win]").forEach((btn) => {
    btn.onclick = () => {
      const pid = btn.dataset.previewWin;
      if (btn.dataset.winRunning !== "1" && !agentState.windowFrames.has(pid)) {
        return toast("该窗口尚未启动，点击「批准执行」后将自动启动", false);
      }
      if (typeof openLiveViewport === "function") {
        openLiveViewport(pid);
      }
    };
  });

  let isResolved = false;
  let isInFlight = false;
  const onKeyShortcut = (e) => {
    if (isResolved || !card.isConnected || card.dataset.superseded === "1") {
      document.removeEventListener("keydown", onKeyShortcut);
      return;
    }
    if (!agentState.open || agentState.streaming || isInFlight) return;
    if (e.isComposing || e.keyCode === 229) return;
    if (document.querySelector("dialog[open]")) return;
    const dock = $("agentDock");
    const active = document.activeElement;
    if (!dock || (active && active !== document.body && !dock.contains(active))) return;
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      resolveCard(true);
    }
  };
  document.addEventListener("keydown", onKeyShortcut);

  const resolveCard = async (approved) => {
    if (isResolved || isInFlight || agentState.streaming || card.dataset.superseded === "1") return;
    const selectedPids = winChks.length
      ? winChks.filter((c) => c.checked).map((c) => c.value)
      : undefined;
    if (approved && selectedPids && !selectedPids.length) {
      return toast("请至少勾选 1 个目标窗口", true);
    }

    const autofillOverrides = {};
    card.querySelectorAll("[data-cred-box]").forEach((box) => {
      const pid = box.dataset.credBox;
      const uEl = box.querySelector(`[data-cred-user="${CSS.escape(pid)}"]`);
      const pEl = box.querySelector(`[data-cred-pass="${CSS.escape(pid)}"]`);
      const sEl = box.querySelector(`[data-cred-save="${CSS.escape(pid)}"]`);
      const subEl = box.querySelector(`[data-cred-submit="${CSS.escape(pid)}"]`);
      const uVal = uEl ? uEl.value.trim() : "";
      const pVal = pEl ? pEl.value : "";
      autofillOverrides[pid] = {
        ...(uVal ? { username: uVal } : {}),
        ...(pVal ? { password: pVal } : {}),
        save: sEl ? Boolean(sEl.checked) : true,
        submit: subEl ? Boolean(subEl.checked) : false,
      };
    });

    const trustChk = card.querySelector("[data-trust-session]");
    const trustSession = Boolean(approved && trustChk && trustChk.checked);

    const overrides = {};
    card.querySelectorAll("textarea[data-draft-key]").forEach((ta) => {
      overrides[ta.dataset.draftKey] = ta.value;
      ta.readOnly = true;
    });

    isInFlight = true;
    const clickedBtn = card.querySelector(approved ? '[data-cfm="yes"]' : '[data-cfm="no"]');
    const clickedLabelEl = (approved && clickedBtn?.querySelector("[data-approve-lbl]")) || clickedBtn;
    const origClickedText = clickedLabelEl ? clickedLabelEl.textContent : "";
    if (clickedLabelEl) clickedLabelEl.textContent = "提交中…";
    card.querySelectorAll("input, button").forEach((el) => {
      el.disabled = true;
    });

    const resolvedLabel = approved
      ? `已批准执行${selectedPids ? ` (${selectedPids.length} 窗)` : ""}${trustSession ? " · 本对话免审" : ""}`
      : "已取消";
    const finalizeGate = (okFlag, labelText) => {
      if (isResolved) return;
      isResolved = true;
      card.dataset.resolved = "1";
      document.removeEventListener("keydown", onKeyShortcut);
      card.querySelectorAll("[data-cred-pass]").forEach((pEl) => { pEl.value = ""; });
      card.querySelectorAll("textarea[data-draft-key]").forEach((ta) => { ta.readOnly = true; });
      card.querySelectorAll("input, button.agent-mini-btn").forEach((el) => { el.disabled = true; });
      agentState.awaitingConfirmPids.clear();
      syncAgentMonitorChrome();
      const foot = card.querySelector(".agent-confirm-btns");
      if (foot) foot.innerHTML = agentResolvedHtml(okFlag, labelText);
    };

    const res = await consumeAgentSSE("/agent/confirm", {
      session_id: agentState.sessionId,
      confirm_id: ev.confirm_id,
      approved,
      selected_profile_ids: selectedPids,
      draft_overrides: Object.keys(overrides).length ? overrides : undefined,
      autofill_overrides: Object.keys(autofillOverrides).length ? autofillOverrides : undefined,
      trust_session: trustSession,
      mode: agentState.mode,
      input_mode: agentState.inputMode,
    }, botContainer, {
      onConfirmResolved: () => finalizeGate(approved, resolvedLabel),
    });
    isInFlight = false;
    if (isResolved || res?.confirmed) return;
    if (res?.errorCode === "CONFIRM_EXPIRED") {
      finalizeGate(false, "确认已过期");
      return;
    }
    if (card.isConnected && card.dataset.superseded !== "1") {
      if (clickedLabelEl) clickedLabelEl.textContent = origClickedText;
      card.querySelectorAll("textarea[data-draft-key]").forEach((ta) => { ta.readOnly = false; });
      card.querySelectorAll("input, button").forEach((el) => { el.disabled = false; });
      if (winChks.length) {
        const checkedCnt = winChks.filter((c) => c.checked).length;
        const yesBtn = card.querySelector('[data-cfm="yes"]');
        if (yesBtn) yesBtn.disabled = checkedCnt === 0;
      }
    }
  };
  card.querySelector('[data-cfm="yes"]').onclick = () => resolveCard(true);
  card.querySelector('[data-cfm="no"]').onclick = () => resolveCard(false);
  return card;
}

