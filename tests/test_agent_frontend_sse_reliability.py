"""Regression tests for PR 4: Side Agent frontend SSE, reversible confirm cards, authedFetch, and races."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_JS = REPO_ROOT / "web" / "js"
WEB_I18N = REPO_ROOT / "web" / "i18n"

NODE_BIN = shutil.which("node")


def _run_node(script: str) -> dict:
    assert NODE_BIN, "node executable is required for frontend JS regression tests"
    proc = subprocess.run(
        [NODE_BIN, "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node test failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    return json.loads(lines[-1])


@pytest.mark.skipif(not NODE_BIN, reason="node not installed")
def test_sse_parser_multiline_and_crlf_chunk_boundary():
    """Verify parseAgentSSEFrame handles event/comment/multi-line data and consumeAgentSSE handles split CRLF."""
    script = r"""
const fs = require("fs");
const vm = require("vm");

function makeEl(tag = "div") {
  const listeners = {};
  const attrs = {};
  const el = {
    tagName: tag.toUpperCase(),
    className: "",
    dataset: {},
    style: {},
    hidden: false,
    disabled: false,
    value: "",
    children: [],
    classList: {
      _set: new Set(),
      add(...cs) { cs.forEach((c) => this._set.add(c)); },
      remove(...cs) { cs.forEach((c) => this._set.delete(c)); },
      contains(c) { return this._set.has(c); },
      toggle(c, f) { if (f === undefined) { this._set.has(c) ? this._set.delete(c) : this._set.add(c); } else if (f) this._set.add(c); else this._set.delete(c); },
    },
    _text: "",
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v ?? ""); },
    _html: "",
    get innerHTML() { return this._html; },
    set innerHTML(v) { this._html = String(v ?? ""); },
    appendChild(c) { c.parentElement = el; el.children.push(c); return c; },
    append(...cs) { cs.forEach((c) => el.appendChild(c)); },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] ?? null; },
    querySelector(sel) {
      if (sel === "pre" || sel === "summary" || sel === "small" || sel === ".agent-step-ico") {
        return makeEl(sel);
      }
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    removeEventListener() {},
    closest() { return null; },
    isConnected: true,
    _listeners: listeners,
  };
  return el;
}

const queuedCalls = [];
const agentSrc = fs.readFileSync("web/js/agent.js", "utf8");
// Extract up to syncAgentComposerInputState (pure SSE + queue helpers, skip top-level DOM init)
const cutIdx = agentSrc.indexOf("function syncAgentComposerInputState");
const sliceSrc = agentSrc.slice(0, cutIdx);

let nextFetchImpl = null;
const ctx = {
  window: {},
  document: {
    createElement: (tag) => makeEl(tag),
    querySelectorAll: () => [],
  },
  performance: { now: () => 100 },
  TextDecoder,
  AbortController,
  setTimeout: (fn) => { queuedCalls.push(fn); return 1; },
  clearTimeout: () => {},
  $: () => null,
  esc: (s) => String(s ?? ""),
  toast: () => {},
  go: () => {},
  refresh: async () => {},
  renderAgentMarkdown: (s) => s,
  attachAgentBotMeta: () => {},
  scrollAgentBottom: () => {},
  setAgentStreaming: (b) => { ctx.agentState.streaming = b; },
  clearAllAiActing: () => {},
  syncAgentModeUI: () => {},
  syncAgentMonitorChrome: () => {},
  markAiStepStart: () => {},
  markAiStepDone: () => {},
  agentStepIcon: () => "",
  agentStepSummary: () => "",
  renderStructuredCard: () => makeEl(),
  renderAgentNoticeEl: () => makeEl(),
  buildInteractiveConfirmCard: () => makeEl(),
  upsertMonitorFrame: () => {},
  renderAgentMonitor: () => {},
  teardownMonitorStream: () => {},
  _handleAiCursorPacket: () => {},
  sendAgentPrompt: (txt) => { ctx._sentQueued.push(txt); },
  stopAgentStream: async () => {},
  authedFetch: (...args) => nextFetchImpl(...args),
  _sentQueued: [],
  agentState: {
    sessionEpoch: 1,
    sessionId: "s1",
    title: "新对话",
    streaming: false,
    abortCtrl: null,
    queuedPrompt: "",
    awaitingConfirmPids: new Set(),
    pendingTakeover: null,
    pausedForTakeoverPid: "",
    turnAiPids: new Set(),
    windowFrames: new Map(),
    modelLabel: "test-model",
    model: "test-model",
    provider: "openai",
  },
};
vm.runInNewContext(sliceSrc, ctx);

function makeStreamResponse(chunks, contentType = "text/event-stream") {
  const enc = new TextEncoder();
  let idx = 0;
  return {
    ok: true,
    status: 200,
    headers: { get: (k) => (k.toLowerCase() === "content-type" ? contentType : null) },
    body: {
      getReader() {
        return {
          async read() {
            if (idx >= chunks.length) return { value: undefined, done: true };
            return { value: enc.encode(chunks[idx++]), done: false };
          },
          async cancel() {},
        };
      },
    },
  };
}

(async () => {
  // 1) Multi-line data + event + comment + [DONE]
  const p1 = ctx.parseAgentSSEFrame(': keepalive\nevent: message\ndata: {"type":"text",\ndata: "delta":"hi"}');
  const p2 = ctx.parseAgentSSEFrame("data: [DONE]");
  const p3 = ctx.parseAgentSSEFrame("data: {broken");

  // 2) Split CRLF boundary across chunks + queuedPrompt fires on clean done
  ctx.agentState.queuedPrompt = "follow-up-ok";
  ctx._sentQueued = [];
  queuedCalls.length = 0;
  nextFetchImpl = async () => makeStreamResponse([
    'event: msg\r\ndata: {"type":"text","delta":"hello"}\r',
    '\n\r\ndata: {"type":"done"}\r\n\r\n',
  ]);
  const bot1 = makeEl();
  const r1 = await ctx.consumeAgentSSE("/agent/chat", {}, bot1);
  queuedCalls.forEach((fn) => fn());

  // 3) Unexpected EOF without done -> marks error & BLOCKS queuedPrompt
  ctx.agentState.queuedPrompt = "must-not-fire-on-eof";
  ctx._sentQueued = [];
  queuedCalls.length = 0;
  nextFetchImpl = async () => makeStreamResponse([
    'data: {"type":"text","delta":"partial"}\n\n',
  ]);
  const bot2 = makeEl();
  const r2 = await ctx.consumeAgentSSE("/agent/chat", {}, bot2);
  queuedCalls.forEach((fn) => fn());
  const eofErrText = bot2.children.map((c) => c.textContent).join(" | ");

  // 4) SSE error event -> BLOCKS queuedPrompt & marks uncommitted
  ctx.agentState.queuedPrompt = "must-not-fire-on-error";
  ctx._sentQueued = [];
  queuedCalls.length = 0;
  nextFetchImpl = async () => makeStreamResponse([
    'data: {"type":"error","code":"NO_API_KEY","message":"missing key"}\n\n',
    'data: {"type":"done"}\n\n',
  ]);
  const bot3 = makeEl();
  const r3 = await ctx.consumeAgentSSE("/agent/chat", {}, bot3);
  queuedCalls.forEach((fn) => fn());

  // 5) confirm_resolved triggers onConfirmResolved callback
  let resolvedHookCalled = false;
  nextFetchImpl = async () => makeStreamResponse([
    'data: {"type":"confirm_resolved","confirm_id":"c1","approved":true}\n\n',
    'data: {"type":"done"}\n\n',
  ]);
  const bot4 = makeEl();
  const r4 = await ctx.consumeAgentSSE("/agent/confirm", {}, bot4, {
    onConfirmResolved: () => { resolvedHookCalled = true; },
  });

  // 6) Non-SSE application/json response raises error cleanly
  nextFetchImpl = async () => ({
    ok: true,
    status: 200,
    headers: { get: (k) => (k.toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => ({ error: { code: "BAD_GATEWAY", message: "json error body" } }),
  });
  const bot5 = makeEl();
  const r5 = await ctx.consumeAgentSSE("/agent/chat", {}, bot5);

  // 7) Epoch bump before timer runs prevents stale queued prompt from firing into new thread
  ctx.agentState.queuedPrompt = "stale-thread-prompt";
  ctx._sentQueued = [];
  queuedCalls.length = 0;
  nextFetchImpl = async () => makeStreamResponse(['data: {"type":"done"}\n\n']);
  const bot6 = makeEl();
  await ctx.consumeAgentSSE("/agent/chat", {}, bot6);
  ctx.agentState.sessionEpoch += 1;
  queuedCalls.forEach((fn) => fn());

  console.log(JSON.stringify({
    p1, p2, p3,
    r1, r1_text: bot1._rawMarkdown,
    r2, eofErrText,
    r2_queued_left: ctx.agentState.queuedPrompt === "must-not-fire-on-eof",
    r3,
    r4, resolvedHookCalled,
    r5,
    r7_sent: ctx._sentQueued,
  }));
})();
"""
    out = _run_node(script)
    assert out["p1"] == {"type": "text", "delta": "hi"}
    assert out["p2"] is None
    assert out["p3"] is None
    assert out["r1"]["ok"] is True
    assert out["r1"]["committed"] is True
    assert out["r1_text"] == "hello"
    assert out["r2"]["ok"] is False
    assert out["r2"]["hasError"] is True
    assert "连接已意外中断" in out["eofErrText"]
    assert out["r3"]["ok"] is False
    assert out["r3"]["hasError"] is True
    assert out["r3"]["committed"] is False
    assert out["r3"]["errorCode"] == "NO_API_KEY"
    assert out["r4"]["confirmed"] is True
    assert out["resolvedHookCalled"] is True
    assert out["r5"]["ok"] is False
    assert out["r5"]["errorCode"] == "BAD_GATEWAY"
    assert out["r7_sent"] == []


@pytest.mark.skipif(not NODE_BIN, reason="node not installed")
def test_authed_fetch_401_retry_and_blob_content_type():
    """Verify authedFetch retries once on 401 LAN token expiry and preserves Blob Content-Type."""
    script = r"""
const fs = require("fs");
const vm = require("vm");

const src = fs.readFileSync("web/js/core.js", "utf8");
const start = src.indexOf("async function authedFetch");
const end = src.indexOf("/* ---------------- 弹层 ---------------- */");
const snippet = src.slice(start, end);

const calls = [];
let versionSeen = "";
let removedKey = "";
const ctx = {
  window: {},
  Headers,
  FormData,
  Blob,
  localStorage: { removeItem: (k) => { removedKey = k; } },
  TOKEN: "expired-tok",
  _HAS_INJECTED_TOKEN: false,
  _LAN_TOKEN_STORAGE_KEY: "moltskin.lan_token",
  syncServerVersion: (v) => { if (v) versionSeen = v; },
  _promptLanApiToken: () => { ctx.TOKEN = "fresh-tok"; return "fresh-tok"; },
  fetch: async (url, opts) => {
    const auth = opts.headers.get("Authorization");
    const ct = opts.headers.get("Content-Type");
    calls.push({ url, auth, ct });
    if (auth === "Bearer expired-tok") {
      return { status: 401, ok: false, headers: { get: () => "1.0.99" }, json: async () => ({ error: { message: "unauthorized" } }) };
    }
    return { status: 200, ok: true, headers: { get: () => "1.0.99" }, json: async () => ({ data: { ok: true } }) };
  },
};
vm.runInNewContext(snippet, ctx);

(async () => {
  const data = await ctx.api("/agent/config");
  const blobRes = await ctx.authedFetch("/social-ops/media?filename=a.png", {
    method: "POST",
    headers: { "Content-Type": "image/png" },
    body: new Blob(["abc"], { type: "image/png" }),
  });
  console.log(JSON.stringify({ data, calls, versionSeen, removedKey, blobStatus: blobRes.status }));
})();
"""
    out = _run_node(script)
    assert out["data"] == {"ok": True}
    assert out["versionSeen"] == "1.0.99"
    assert out["removedKey"] == "moltskin.lan_token"
    assert out["calls"][0]["auth"] == "Bearer expired-tok"
    assert out["calls"][1]["auth"] == "Bearer fresh-tok"
    assert out["calls"][2]["ct"] == "image/png"
    assert out["blobStatus"] == 200


@pytest.mark.skipif(not NODE_BIN, reason="node not installed")
def test_monitor_connect_seq_prevents_zombie_websocket():
    """Verify teardownMonitorStream while live/session is in flight prevents opening a zombie WebSocket."""
    script = r"""
const fs = require("fs");
const vm = require("vm");

const src = fs.readFileSync("web/js/agent-monitor.js", "utf8");
const tdStart = src.indexOf("function teardownMonitorStream");
const endIdx = src.indexOf("function recallRunningWindowsToMonitor");
const snippet = src.slice(tdStart, endIdx);

let resolveSession;
const wsCreated = [];
class FakeWS {
  static OPEN = 1;
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    wsCreated.push(url);
  }
  close() { this.closed = true; }
}

const ctx = {
  WebSocket: FakeWS,
  URL: { createObjectURL: () => "blob:1", revokeObjectURL: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  $: () => null,
  esc: (s) => String(s ?? ""),
  agentMonitorStreams: new Map(),
  agentState: { windowFrames: new Map(), activeMonitorPid: "" },
  syncAgentMonitorChrome: () => {},
  isProfileAiActing: () => false,
  _applyMonitorFrameUrl: () => {},
  _handleAiCursorPacket: () => {},
  pulseProfileAiActing: () => {},
  liveViewState: { profileId: "" },
  window: {},
  _monHeaderDecoder: new TextDecoder(),
  api: () => new Promise((res) => { resolveSession = res; }),
};
vm.runInNewContext(snippet, ctx);

(async () => {
  const p = ctx.ensureMonitorLiveStream("pf_1");
  // Teardown while POST /live/session is still in flight
  ctx.teardownMonitorStream("pf_1", { keepMeta: false });
  resolveSession({ ws_url: "ws://127.0.0.1:9999/zombie", url: "https://example.com", tabs: [] });
  await p;
  console.log(JSON.stringify({ wsCreated, hasEntry: ctx.agentMonitorStreams.has("pf_1") }));
})();
"""
    out = _run_node(script)
    assert out["wsCreated"] == []
    assert out["hasEntry"] is False


def test_frontend_pr4_structural_invariants():
    """Verify all PR 4 JS reliability fixes and absence of raw fetch/unsafe patterns across modules."""
    agent_js = (WEB_JS / "agent.js").read_text(encoding="utf-8")
    state_js = (WEB_JS / "agent-state.js").read_text(encoding="utf-8")
    cards_js = (WEB_JS / "agent-cards.js").read_text(encoding="utf-8")
    history_js = (WEB_JS / "agent-history.js").read_text(encoding="utf-8")
    live_js = (WEB_JS / "live-view.js").read_text(encoding="utf-8")
    core_js = (WEB_JS / "core.js").read_text(encoding="utf-8")

    # 1. authedFetch extracted and used everywhere in Side Agent
    assert "async function authedFetch(" in core_js
    assert 'fetch("/api/v1"' not in agent_js
    assert 'fetch(`/api/v1/' not in state_js
    assert 'fetch("/api/v1/agent/export-data"' not in cards_js
    assert "authedFetch(path," in agent_js
    assert "authedFetch(`/social-ops/media" in state_js
    assert 'authedFetch("/agent/export-data"' in cards_js

    # 2. dblclick rewind requires Alt unconditionally
    assert "if (!e.altKey) return;" in agent_js
    assert "sel.trim().length > 0 && !agentState.streaming" not in agent_js
    assert 'uTurn.dataset.uncommitted = "1"' in agent_js

    # 3. Reversible confirm cards & stopAgentStream + Cmd/Ctrl+Enter guards
    assert "voiceState.recording && !agentState.streaming" in cards_js
    assert "clearAllAiActing(0)" in cards_js
    assert "e.isComposing || e.keyCode === 229" in cards_js
    assert 'document.querySelector("dialog[open]")' in cards_js
    assert "onConfirmResolved:" in cards_js
    assert cards_js.count("onConfirmResolved:") >= 3
    assert 'res?.errorCode === "CONFIRM_EXPIRED"' in cards_js

    # 4. History & config fixes
    assert 'rawVal.split("::", 2)' not in history_js
    assert 'toast(err?.message || "切换模型失败", true)' in history_js
    assert "const customVisible = customWrap ? !customWrap.hidden : true;" in history_js
    assert "clearPendingSessionUI({ bumpEpoch: true })" in history_js
    assert "clearPendingSessionUI({ bumpEpoch: true })" in agent_js

    # 5. Live view takeover pausing state & non-self-aborting stop
    assert 'takeBtn.dataset.mode = "pausing"' in live_js
    assert "takeBtn.disabled = true;" in live_js
    assert 'if (btn?.disabled || btn?.dataset.mode === "pausing") return;' in live_js
    assert "if (stopBtn && !stopBtn.hidden) stopBtn.click();" not in live_js
    assert "await agentState.pendingTakeover.cancel();" in live_js


def test_pr4_new_i18n_keys_complete_in_all_19_languages():
    """Verify every new PR 4 UI string is translated in all 19 non-zh-CN language packs."""
    expected_keys = [
        "连接已意外中断，本轮响应未完整结束。",
        "服务端返回了非流式响应",
        "当前浏览器环境不支持流式响应读取",
        "提交中…",
        "确认已过期",
        "切换模型失败",
        "正在暂停 AI…",
        "暂停中…",
        "按住 Alt 双击可回退并重新编辑",
    ]
    lang_files = sorted(WEB_I18N.glob("*.json"))
    assert len(lang_files) == 19
    for lf in lang_files:
        data = json.loads(lf.read_text(encoding="utf-8"))
        static = data.get("static", {})
        for k in expected_keys:
            assert k in static, f"{lf.name} missing static key: {k}"
            val = static[k]
            assert isinstance(val, str) and val.strip(), f"{lf.name} empty value for: {k}"
            if lf.stem != "zh-TW":
                assert val != k, f"{lf.name} untranslated key: {k}"


@pytest.mark.skipif(not NODE_BIN, reason="node not installed")
def test_reversible_confirm_cards_and_cmd_enter_guards():
    """Verify Takeover, Picker, and Gate confirm cards revert cleanly on error and lock on confirm_resolved."""
    script = r"""
const fs = require("fs");
const vm = require("vm");

// Minimal DOM tree supporting querySelector / querySelectorAll for attribute selectors
class FakeNode {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    this.disabled = false;
    this.readOnly = false;
    this.checked = false;
    this.hidden = false;
    this.value = "";
    this.type = "";
    this.isConnected = true;
    this._text = "";
    this._html = "";
    this._listeners = {};
    this.classList = {
      _set: new Set(),
      add(...cs) { cs.forEach((c) => this._set.add(c)); },
      remove(...cs) { cs.forEach((c) => this._set.delete(c)); },
      contains(c) { return this._set.has(c); },
      toggle(c, f) { if (f) this._set.add(c); else this._set.delete(c); },
    };
  }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v ?? ""); }
  get innerHTML() { return this._html; }
  set innerHTML(v) {
    this._html = String(v ?? "");
    // Rebuild minimal child nodes needed by confirm card tests
    if (this.className.includes("agent-confirm-card")) {
      this._buildConfirmTree(this._html);
    }
  }
  _buildConfirmTree(html) {
    this.children = [];
    const add = (n) => { n.parentElement = this; this.children.push(n); return n; };
    const foot = add(new FakeNode("div"));
    foot.className = "agent-card-foot agent-confirm-btns";
    const yesBtn = new FakeNode("button");
    yesBtn.attributes["data-cfm"] = "yes";
    yesBtn.textContent = "批准执行";
    const lbl = new FakeNode("span");
    lbl.attributes["data-approve-lbl"] = "";
    lbl.textContent = "批准执行";
    lbl.parentElement = yesBtn;
    yesBtn.children.push(lbl);
    foot.children.push(yesBtn);
    yesBtn.parentElement = foot;
    const noBtn = new FakeNode("button");
    noBtn.attributes["data-cfm"] = "no";
    noBtn.textContent = "取消";
    foot.children.push(noBtn);
    noBtn.parentElement = foot;

    if (html.includes("data-takeover-note")) {
      const note = add(new FakeNode("input"));
      note.attributes["data-takeover-note"] = "";
    }
    if (html.includes("agent-picker-opt")) {
      const chk = add(new FakeNode("input"));
      chk.type = "checkbox";
      chk.value = "pf_1";
      chk.checked = true;
    }
    if (html.includes("data-cred-box")) {
      const box = add(new FakeNode("div"));
      box.dataset.credBox = "pf_1";
      box.attributes["data-cred-box"] = "pf_1";
      const u = new FakeNode("input");
      u.attributes["data-cred-user"] = "pf_1";
      u.value = "alice";
      const p = new FakeNode("input");
      p.type = "password";
      p.attributes["data-cred-pass"] = "pf_1";
      p.value = "s3cr3t";
      box.children.push(u, p);
      u.parentElement = box;
      p.parentElement = box;
    }
    if (html.includes("data-draft-key")) {
      const ta = add(new FakeNode("textarea"));
      ta.dataset.draftKey = "d1";
      ta.attributes["data-draft-key"] = "d1";
      ta.value = "hello draft";
    }
  }
  _walk(out = []) {
    for (const c of this.children) {
      out.push(c);
      c._walk(out);
    }
    return out;
  }
  _matches(sel) {
    const parts = sel.split(",").map((s) => s.trim());
    return parts.some((p) => {
      if (p === "input") return this.tagName === "INPUT";
      if (p === "button") return this.tagName === "BUTTON";
      if (p === "input:checked") return this.tagName === "INPUT" && this.checked;
      if (p === ".agent-confirm-btns") return this.className.includes("agent-confirm-btns");
      if (p === "button.agent-mini-btn") return this.tagName === "BUTTON" && this.className.includes("agent-mini-btn");
      if (p === "textarea[data-draft-key]") return this.tagName === "TEXTAREA" && "data-draft-key" in this.attributes;
      const attrEq = p.match(/^\[([a-zA-Z0-9_-]+)="([^"]+)"\]$/);
      if (attrEq) return this.attributes[attrEq[1]] === attrEq[2];
      const attrOnly = p.match(/^\[([a-zA-Z0-9_-]+)\]$/);
      if (attrOnly) return attrOnly[1] in this.attributes;
      return false;
    });
  }
  querySelectorAll(sel) { return this._walk().filter((n) => n._matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  addEventListener(ev, fn) { (this._listeners[ev] ||= []).push(fn); }
  contains(node) { return node === this || this._walk().includes(node); }
}

const docListeners = {};
const dockEl = new FakeNode("aside");
const dockInput = new FakeNode("textarea");
dockEl.children.push(dockInput);
const outsideInput = new FakeNode("input");
let openDialog = null;

const cardsSrc = fs.readFileSync("web/js/agent-cards.js", "utf8");
const fnStart = cardsSrc.indexOf("function buildInteractiveConfirmCard");
const snippet = cardsSrc.slice(fnStart);

let nextConfirmOutcome = null;
const ctx = {
  window: {},
  CSS: { escape: (s) => String(s) },
  document: {
    body: new FakeNode("body"),
    activeElement: outsideInput,
    createElement: (tag) => new FakeNode(tag),
    querySelector: (sel) => (sel === "dialog[open]" ? openDialog : null),
    addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
    removeEventListener: (ev, fn) => {
      if (docListeners[ev]) docListeners[ev] = docListeners[ev].filter((f) => f !== fn);
    },
  },
  $: (id) => (id === "agentDock" ? dockEl : null),
  esc: (s) => String(s ?? ""),
  icon: () => "",
  toast: () => {},
  agentCardHead: () => "",
  agentAvatar: () => "",
  agentProfileMain: () => "",
  agentProfileState: () => "",
  agentResolvedHtml: (ok, txt) => `<resolved ok="${ok}">${txt}</resolved>`,
  syncAgentMonitorChrome: () => {},
  consumeAgentSSE: async (_path, _payload, _bot, opts) => {
    const out = nextConfirmOutcome();
    if (out.confirmed && opts?.onConfirmResolved) opts.onConfirmResolved({ type: "confirm_resolved" });
    return out;
  },
  agentState: {
    open: true,
    streaming: false,
    sessionId: "s1",
    mode: "confirm_account",
    inputMode: "auto",
    pendingTakeover: null,
    pausedForTakeoverPid: "",
    awaitingConfirmPids: new Set(),
    windowFrames: new Map(),
  },
};
vm.runInNewContext(snippet, ctx);

(async () => {
  // 1) Gate card: first call fails (LOCAL_ONLY_BLOCKED) -> must revert and keep password!
  const gateCard = ctx.buildInteractiveConfirmCard({
    confirm_id: "cfm_gate",
    confirm_kind: "account",
    profiles: [{ id: "pf_1", seq: 1, name: "Win1", status: "running" }],
    actions: [{ tool: "autofill_login", profile: { id: "pf_1" } }],
    editable_drafts: [{ key: "d1", text: "draft" }],
  }, new FakeNode("div"));

  // Cmd+Enter with focus outside dock -> ignored!
  let called = 0;
  nextConfirmOutcome = () => { called += 1; return { confirmed: false, errorCode: "LOCAL_ONLY_BLOCKED" }; };
  ctx.document.activeElement = outsideInput;
  for (const fn of [...(docListeners.keydown || [])]) fn({ metaKey: true, key: "Enter", preventDefault() {} });
  const ignoredOutside = called === 0;

  // Cmd+Enter with IME composing inside dock -> ignored!
  ctx.document.activeElement = dockInput;
  for (const fn of [...(docListeners.keydown || [])]) fn({ metaKey: true, key: "Enter", isComposing: true, preventDefault() {} });
  const ignoredIme = called === 0;

  // Cmd+Enter with open <dialog open> -> ignored!
  openDialog = new FakeNode("dialog");
  for (const fn of [...(docListeners.keydown || [])]) fn({ metaKey: true, key: "Enter", preventDefault() {} });
  const ignoredDialog = called === 0;
  openDialog = null;

  // Click approve -> fails with LOCAL_ONLY_BLOCKED -> card reverts, password NOT wiped!
  await gateCard.querySelector('[data-cfm="yes"]').onclick();
  const gateAfterFail = {
    resolved: gateCard.dataset.resolved || "",
    passVal: gateCard.querySelector('[data-cred-pass="pf_1"]').value,
    yesDisabled: gateCard.querySelector('[data-cfm="yes"]').disabled,
    draftReadOnly: gateCard.querySelector("textarea[data-draft-key]").readOnly,
  };

  // Second click -> succeeds with confirm_resolved -> card locks, password wiped!
  nextConfirmOutcome = () => ({ confirmed: true, errorCode: "" });
  await gateCard.querySelector('[data-cfm="yes"]').onclick();
  const gateAfterOk = {
    resolved: gateCard.dataset.resolved || "",
    passVal: gateCard.querySelector('[data-cred-pass="pf_1"]').value,
    footHtml: gateCard.querySelector(".agent-confirm-btns").innerHTML,
  };

  // 2) Takeover card: fails transiently -> pendingTakeover restored; then CONFIRM_EXPIRED -> locked!
  const tkCard = ctx.buildInteractiveConfirmCard({
    confirm_id: "cfm_tk",
    confirm_kind: "takeover",
    profile: { id: "pf_1", name: "Win1" },
  }, new FakeNode("div"));
  nextConfirmOutcome = () => ({ confirmed: false, errorCode: "SESSION_BUSY" });
  await tkCard.querySelector('[data-cfm="yes"]').onclick();
  const tkAfterFail = {
    resolved: tkCard.dataset.resolved || "",
    hasPending: Boolean(ctx.agentState.pendingTakeover),
    yesDisabled: tkCard.querySelector('[data-cfm="yes"]').disabled,
  };
  nextConfirmOutcome = () => ({ confirmed: false, errorCode: "CONFIRM_EXPIRED" });
  await tkCard.querySelector('[data-cfm="yes"]').onclick();
  const tkAfterExpired = {
    resolved: tkCard.dataset.resolved || "",
    hasPending: Boolean(ctx.agentState.pendingTakeover),
    footHtml: tkCard.querySelector(".agent-confirm-btns").innerHTML,
  };

  console.log(JSON.stringify({
    ignoredOutside, ignoredIme, ignoredDialog,
    gateAfterFail, gateAfterOk,
    tkAfterFail, tkAfterExpired,
  }));
})();
"""
    out = _run_node(script)
    assert out["ignoredOutside"] is True
    assert out["ignoredIme"] is True
    assert out["ignoredDialog"] is True
    assert out["gateAfterFail"] == {
        "resolved": "",
        "passVal": "s3cr3t",
        "yesDisabled": False,
        "draftReadOnly": False,
    }
    assert out["gateAfterOk"]["resolved"] == "1"
    assert out["gateAfterOk"]["passVal"] == ""
    assert "已批准执行" in out["gateAfterOk"]["footHtml"]
    assert out["tkAfterFail"] == {
        "resolved": "",
        "hasPending": True,
        "yesDisabled": False,
    }
    assert out["tkAfterExpired"]["resolved"] == "1"
    assert out["tkAfterExpired"]["hasPending"] is False
    assert "确认已过期" in out["tkAfterExpired"]["footHtml"]
