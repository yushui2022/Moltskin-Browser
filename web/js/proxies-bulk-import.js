/* ---------------- 批量导入代理（Clash YAML / 端口段 / CSV / URL 列表） ---------------- */
class ProxyImportError extends Error {}

function _unquoteYamlScalar(raw) {
  const s = String(raw || "").trim();
  if ((s.startsWith('"') && s.endsWith('"')) || (s.startsWith("'") && s.endsWith("'"))) {
    return s.slice(1, -1).replace(/\\"/g, '"').replace(/\\'/g, "'");
  }
  return s;
}

function _parseYamlInlineMap(inner) {
  const obj = {};
  let cur = "", inQuote = null;
  const parts = [];
  for (let i = 0; i < inner.length; i++) {
    const ch = inner[i];
    if (inQuote) {
      if (ch === inQuote && inner[i - 1] !== "\\") inQuote = null;
      cur += ch;
    } else if (ch === '"' || ch === "'") {
      inQuote = ch;
      cur += ch;
    } else if (ch === ",") {
      parts.push(cur);
      cur = "";
    } else {
      cur += ch;
    }
  }
  if (cur.trim()) parts.push(cur);
  for (const part of parts) {
    const idx = part.indexOf(":");
    if (idx <= 0) continue;
    const k = part.slice(0, idx).trim().toLowerCase();
    const v = _unquoteYamlScalar(part.slice(idx + 1));
    if (k) obj[k] = v;
  }
  return obj;
}

function _tryParseClashYaml(text) {
  const rawLines = text.split(/\r\n|\r|\n/);
  const hasYamlMarker = rawLines.some((l) => /^\s*(?:listeners|proxies)\s*:\s*(?:#.*)?$/i.test(l))
    || (rawLines.some((l) => /^\s*-\s*(?:\{.*\bport\s*:|name\s*:|type\s*:)/i.test(l))
        && rawLines.some((l) => /^\s*(?:-\s*)?(?:port|server|proxy|listen)\s*:/i.test(l)));
  if (!hasYamlMarker) return null;

  let section = "";
  let sectionIndent = -1;
  let current = null;
  const entries = [];

  const flush = () => {
    if (current) {
      entries.push(current);
      current = null;
    }
  };

  rawLines.forEach((rawLine, idx) => {
    const lineNo = idx + 1;
    const stripped = rawLine.trim();
    if (!stripped || stripped.startsWith("#")) return;
    const indent = rawLine.length - rawLine.trimStart().length;

    const secMatch = rawLine.match(/^(\s*)(listeners|proxies)\s*:\s*(?:#.*)?$/i);
    if (secMatch) {
      flush();
      section = secMatch[2].toLowerCase();
      sectionIndent = secMatch[1].length;
      return;
    }
    if (section && indent <= sectionIndent && !stripped.startsWith("-")) {
      flush();
      section = "";
      sectionIndent = -1;
      return;
    }
    if (section && section !== "listeners" && section !== "proxies") return;

    const flowMatch = stripped.match(/^-\s*\{(.+)\}\s*(?:#.*)?$/);
    if (flowMatch) {
      flush();
      entries.push({
        line: lineNo,
        section: section || "listeners",
        fields: _parseYamlInlineMap(flowMatch[1]),
      });
      return;
    }

    const itemStart = stripped.match(/^-\s+([A-Za-z0-9_-]+)\s*:\s*(.*)$/);
    if (itemStart) {
      flush();
      current = {
        line: lineNo,
        section: section || "listeners",
        fields: {},
      };
      const val = itemStart[2].replace(/\s+#.*$/, "");
      current.fields[itemStart[1].toLowerCase()] = _unquoteYamlScalar(val);
      return;
    }
    if (current) {
      const kv = stripped.match(/^([A-Za-z0-9_-]+)\s*:\s*(.*)$/);
      if (kv) {
        const val = kv[2].replace(/\s+#.*$/, "");
        current.fields[kv[1].toLowerCase()] = _unquoteYamlScalar(val);
      }
    }
  });
  flush();
  return entries.length ? entries : null;
}

function _normalizeBulkProtocol(raw, fallback = "http") {
  const p = String(raw || fallback || "http").trim().toLowerCase();
  if (["socks5-tls", "socks5+tls", "socks5_tls", "socks5s", "socks5hs"].includes(p)) return "socks5-tls";
  if (["socks5", "socks5h", "socks"].includes(p)) return "socks5";
  if (["ssh", "ssh-tunnel", "ssh_tunnel", "ssh-socks", "ssh-dynamic"].includes(p)) return "ssh";
  return p;
}

function _resolveDefaultBulkProtocol(raw) {
  const norm = _normalizeBulkProtocol(raw, "http");
  return ["http", "https", "socks5", "socks5-tls", "ssh"].includes(norm) ? norm : "http";
}

function _expandPortRangeLine(line, defaultProtocol = "http") {
  // Matches `[proto://]host:start-end[#prefix]` (max 500 ports per line)
  const m = line.match(/^(?:(http|https|socks5(?:-tls|\+tls|_tls|s|hs|h)?):\/\/)?(\[[^\]]+\]|[^:\s/#@]+):(\d{1,5})-(\d{1,5})(?:\s*#\s*(.+))?$/i);
  if (!m) return null;
  const proto = _normalizeBulkProtocol(m[1] || _resolveDefaultBulkProtocol(defaultProtocol));
  if (proto === "ssh") {
    throw new ProxyImportError("SSH 批量导入需包含用户名与密码（私钥认证请单条添加）");
  }
  const host = canonicalProxyHost(m[2]);
  const start = Number(m[3]);
  const end = Number(m[4]);
  const prefix = (m[5] || "").trim();
  if (start < 1 || end < 1 || start > 65535 || end > 65535 || end < start) {
    throw new ProxyImportError("端口段范围无效（需满足 1 ≤ 起始端口 ≤ 结束端口 ≤ 65535）");
  }
  const count = end - start + 1;
  if (count > 500) {
    throw new ProxyImportError(`单次端口段最多 500 个端口（当前 ${count} 个）`);
  }
  const items = [];
  for (let p = start; p <= end; p++) {
    items.push({
      protocol: proto,
      host,
      port: p,
      username: null,
      password: "",
      name: prefix ? `${prefix} :${p}` : `${host}:${p}`,
    });
  }
  return items;
}

function canonicalProxyHost(input) {
  if (!/^[\x21-\x7e]+$/.test(input)) throw new ProxyImportError("请输入 IP 地址或 ASCII 域名");
  const host = input.toLowerCase();
  if (/^\[[a-f\d:.]+\]$/i.test(host)) {
    try { return new URL(`http://${host}/`).hostname; }
    catch { throw new ProxyImportError("IPv6 地址无效"); }
  }
  const dns = host.replace(/\.$/, "");
  const labels = dns.split(".");
  if (dns.length > 253 || labels.some(label => !/^[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?$/.test(label))) {
    throw new ProxyImportError("主机名或 IP 地址无效");
  }
  if (/^(?:\d+|0x[\da-f]*)$/.test(labels.at(-1)) &&
      (labels.length !== 4 || labels.some(part => !/^(?:0|[1-9]\d{0,2})$/.test(part) || Number(part) > 255))) {
    throw new ProxyImportError("IPv4 地址无效");
  }
  return dns;
}

function splitProxyColumns(line) {
  // Only the delimiter after the first field determines the format. A password
  // can contain other delimiters, or the same delimiter inside CSV quotes.
  const delimited = line.match(/^(?:"(?:[^"]|"")*"|[^,;"\s]+)[ \t]*([,;])/);
  if (!delimited) return line.split(/\s+/);
  const separator = delimited[1];
  const cell = separator === ","
    ? /(?:[ \t]*"((?:[^"]|"")*)"[ \t]*|([^",]*)),/y
    : /(?:[ \t]*"((?:[^"]|"")*)"[ \t]*|([^";]*));/y;
  const terminated = line + separator;
  const fields = [];
  while (cell.lastIndex < terminated.length) {
    const match = cell.exec(terminated);
    if (!match) throw new ProxyImportError("CSV 引号格式错误");
    fields.push(match[1] === undefined ? match[2].trim() : match[1].replace(/""/g, '"'));
  }
  return fields;
}

function parseProxyLine(line, defaultProtocol = "http") {
  let protocol = _resolveDefaultBulkProtocol(defaultProtocol), host, port, username = "", password = "", label = "";
  if (/^[a-z][a-z\d+._-]*:\/\//i.test(line)) {
    const url = line.match(/^([a-z][a-z\d+._-]*):\/\/(?:([^@\s/?#\\]*)@)?(\[[^\]]+\]|[^:@\s/?#\\]+)(?::(\d+))?\/?(?:#([^\s]+))?$/i);
    if (!url) throw new ProxyImportError("代理网址格式错误，需要主机和端口");
    [, protocol, , host, port] = url;
    const normScheme = _normalizeBulkProtocol(protocol);
    if (!port) {
      if (normScheme === "ssh") port = "22";
      else throw new ProxyImportError("代理网址格式错误，需要主机和端口");
    }
    if (url[5]) {
      try { label = decodeURIComponent(url[5].trim()); }
      catch { label = url[5].trim(); }
    }
    if (url[2] !== undefined) {
      const [user, ...rest] = url[2].split(":");
      if (!user) throw new ProxyImportError("代理网址缺少用户名");
      try {
        username = decodeURIComponent(user);
        password = decodeURIComponent(rest.join(":"));
      } catch { throw new ProxyImportError("用户名或密码的百分号编码无效"); }
    }
  } else {
    // Bare scheme-less `user:pass@host:port[#label]` requires explicit `user:pass` so malformed
    // lines like `invalid@host:8080` are rejected rather than imported as passwordless HTTP proxies.
    const atCompact = line.match(/^([^:@\s]+:[^@\s]+)@(\[[^\]]+\]|[^:@\s/#\\]+):(\d{1,5})(?:#([^\s]+))?$/);
    const compact = atCompact ? null : line.match(/^(\[[^\]]+\]|[^\[\]:\s,;]+):([^:\s,;#]+)(?::([^:]*):(.*)|#([^\s]+))?$/);
    if (atCompact) {
      const [, creds, h, p, frag = ""] = atCompact;
      host = h;
      port = p;
      const idx = creds.indexOf(":");
      username = creds.slice(0, idx);
      password = creds.slice(idx + 1);
      if (frag) {
        try { label = decodeURIComponent(frag.trim()); }
        catch { label = frag.trim(); }
      }
    } else if (compact) {
      [, host, port, username = "", password = ""] = compact;
      if (compact[5]) {
        try { label = decodeURIComponent(compact[5].trim()); }
        catch { label = compact[5].trim(); }
      }
    } else {
      const fields = splitProxyColumns(line);
      const header = fields.map(field => field.toLowerCase());
      if (header[0] === "protocol") header.shift();
      if (header[0] === "host" && header[1] === "port" &&
          (header.length === 2 || (header.length === 4 && header[2] === "username" && header[3] === "password"))) return null;
      if (/^(http|https|socks5(?:-tls|\+tls|_tls|s|hs|h)?|ssh(?:[-_](?:tunnel|socks|dynamic))?)$/i.test(fields[0])) protocol = fields.shift();
      if (fields.length !== 2 && fields.length !== 4) {
        throw new ProxyImportError("需要主机、端口；账号和密码请成对提供");
      }
      [host, port, username = "", password = ""] = fields;
    }
  }
  protocol = _normalizeBulkProtocol(protocol);
  if (!["http", "https", "socks5", "socks5-tls", "ssh"].includes(protocol)) throw new ProxyImportError("仅支持 HTTP、HTTPS、SOCKS5、SOCKS5-TLS、SSH");
  host = canonicalProxyHost(host);
  if (!/^\d+$/.test(port) || Number(port) < 1 || Number(port) > 65535) {
    throw new ProxyImportError("端口必须是 1–65535 的整数");
  }
  if (password && !username) throw new ProxyImportError("填写密码时也需要用户名");
  if (protocol === "ssh" && (!username || !password)) {
    throw new ProxyImportError("SSH 批量导入需包含用户名与密码（私钥认证请单条添加）");
  }
  const allowColonUser = protocol === "socks5" || protocol === "socks5-tls" || protocol === "ssh";
  if ([username, password].some(part => /[\x00-\x1f\x7f-\x9f\uD800-\uDFFF]/u.test(part)) ||
      (!allowColonUser && username.includes(":"))) {
    throw new ProxyImportError("用户名或密码含有无效字符");
  }
  const result = { protocol, host, port: Number(port), username: username || null, password };
  if (label) result.name = label;
  return result;
}

function parseProxyImport(text, existing = [], defaultProtocol = "http") {
  const defProto = _resolveDefaultBulkProtocol(defaultProtocol);
  const key = proxy => JSON.stringify([proxy.protocol.toLowerCase(), proxy.host, Number(proxy.port)]);
  const known = new Set();
  for (const proxy of existing) {
    // A legacy record may store an IPv6 literal without URL brackets.
    const host = proxy.host.includes(":") && !proxy.host.startsWith("[") ? `[${proxy.host}]` : proxy.host;
    try { known.add(key({ ...proxy, host: canonicalProxyHost(host.trim()) })); }
    catch { /* Malformed legacy rows cannot match a valid endpoint. */ }
  }
  const seen = new Map();
  const rows = [];
  let batchSeq = 0;

  const pushItem = (line, item) => {
    batchSeq += 1;
    const endpoint = key(item);
    if (known.has(endpoint) || seen.has(endpoint)) {
      const reason = known.has(endpoint) ? "代理池中已存在" : `与第 ${seen.get(endpoint)} 行重复`;
      rows.push({ line, batchLine: batchSeq, status: "duplicate", item: { protocol: item.protocol, host: item.host, port: item.port, name: item.name }, reason });
    } else {
      seen.set(endpoint, line);
      rows.push({ line, batchLine: batchSeq, status: "valid", item });
    }
  };

  const yamlEntries = _tryParseClashYaml(text);
  if (yamlEntries) {
    const hasListeners = yamlEntries.some((e) => e.section === "listeners" || (Boolean(e.fields?.listen || e.fields?.proxy) && !e.fields?.server));
    for (const entry of yamlEntries) {
      const f = entry.fields || {};
      const rawType = String(f.type || "").toLowerCase();
      const isListener = entry.section === "listeners" || (Boolean(f.listen || f.proxy) && !f.server);
      if (isListener) {
        if (!["mixed", "http", "https", "socks", "socks5", ""].includes(rawType)) {
          rows.push({ line: entry.line, batchLine: ++batchSeq, status: "invalid", reason: `跳过非 HTTP/SOCKS 监听器（type: ${f.type}）` });
          continue;
        }
        const fallbackListenerProto = ["http", "https", "socks5"].includes(defProto) ? defProto : "http";
        const proto = (rawType === "socks" || rawType === "socks5")
          ? "socks5"
          : (rawType === "https" ? "https" : (rawType ? "http" : fallbackListenerProto));
        const listenRaw = String(f.listen || "127.0.0.1").trim();
        const hostRaw = (!listenRaw || listenRaw === "0.0.0.0" || listenRaw === "::" || listenRaw === "[::]") ? "127.0.0.1" : listenRaw;
        try {
          const host = canonicalProxyHost(hostRaw);
          const port = Number(f.port);
          if (!Number.isInteger(port) || port < 1 || port > 65535) throw new ProxyImportError("监听端口无效");
          const label = f.proxy || f.name || `${host}:${port}`;
          pushItem(entry.line, { protocol: proto, host, port, username: null, password: "", name: label });
        } catch (err) {
          rows.push({ line: entry.line, batchLine: ++batchSeq, status: "invalid", reason: err instanceof ProxyImportError ? err.message : "Clash listener 格式无效" });
        }
      } else {
        if (!["http", "https", "socks", "socks5", "socks5-tls", "socks5s"].includes(rawType)) {
          // When a full Clash config already declares local `listeners:`, skip tunnel-only `proxies:` silently.
          if (hasListeners) continue;
          rows.push({
            line: entry.line,
            batchLine: ++batchSeq,
            status: "invalid",
            reason: `协议 ${f.type || "未知"} 非标准 HTTP/SOCKS5（请在 Clash 配置 listeners 多端口，或启用「前置代理」中转）`,
          });
          continue;
        }
        const tlsEnabled = String(f.tls ?? "").trim().toLowerCase() === "true";
        const proto = (rawType === "socks5-tls" || rawType === "socks5s" || ((rawType === "socks" || rawType === "socks5") && tlsEnabled))
          ? "socks5-tls"
          : (rawType === "socks" ? "socks5" : rawType);
        try {
          const host = canonicalProxyHost(String(f.server || ""));
          const port = Number(f.port);
          if (!Number.isInteger(port) || port < 1 || port > 65535) throw new ProxyImportError("端口无效");
          const username = f.username || null;
          const password = f.password || "";
          if (password && !username) throw new ProxyImportError("填写密码时也需要用户名");
          pushItem(entry.line, { protocol: proto, host, port, username, password, name: f.name || `${host}:${port}` });
        } catch (err) {
          rows.push({ line: entry.line, batchLine: ++batchSeq, status: "invalid", reason: err instanceof ProxyImportError ? err.message : "YAML 代理格式无效" });
        }
      }
    }
    return rows;
  }

  text.split(/\r\n|\r|\n/).forEach((raw, index) => {
    const value = raw.trim();
    if (!value || value.startsWith("#")) return;
    const line = index + 1;
    try {
      const expanded = _expandPortRangeLine(value, defProto);
      if (expanded) {
        for (const item of expanded) pushItem(line, item);
        return;
      }
      const item = parseProxyLine(value, defProto);
      if (!item) return;
      pushItem(line, item);
    } catch (error) {
      const reason = error instanceof ProxyImportError ? error.message : "代理格式无效";
      rows.push({ line, batchLine: ++batchSeq, status: "invalid", reason });
    }
  });
  return rows;
}

let bulkProxyDraft = null;

function renderBulkProxyImport() {
  const draft = bulkProxyDraft;
  if (!draft) return;
  const defaultProto = _resolveDefaultBulkProtocol($("bulkProxyDefaultProto")?.value || "http");
  const rows = parseProxyImport($("bulkProxyText").value, [...state.proxies, ...draft.added], defaultProto);
  for (const row of rows) {
    const issue = draft.serverIssues.get(row.batchLine);
    if (issue) Object.assign(row, {status: issue.status, reason: issue.reason});
  }
  draft.rows = rows;
  const valid = rows.filter(row => row.status === "valid").length;
  const duplicate = rows.filter(row => row.status === "duplicate").length;
  const invalid = rows.length - valid - duplicate;
  $("bulkProxyPreview").hidden = !rows.length;
  $("bulkProxyCounts").innerHTML = `<span class="valid">可导入 ${valid} 条</span><span class="duplicate">重复 ${duplicate} 条</span><span class="invalid">无效 ${invalid} 条</span>`
    + (valid > 500 ? '<span class="invalid">请分批导入，每次最多 500 条</span>' : "");
  const labels = {valid: "有效", duplicate: "重复", invalid: "无效"};
  $("bulkProxyRows").innerHTML = rows.slice(0, draft.visible).map(row => {
    const endpoint = row.item ? `${row.item.protocol}://${row.item.host}:${row.item.port}` : "";
    const edit = row.status === "invalid" ? `<button type="button" data-line="${row.line}" aria-label="修改第 ${row.line} 行">修改</button>` : "";
    const nameTag = row.item?.name && row.item.name !== `${row.item.host}:${row.item.port}`
      ? `<span class="muted" style="margin-right:6px">${esc(row.item.name)}</span>`
      : "";
    const address = endpoint ? `${nameTag}<code>${esc(endpoint)}</code>` : "";
    const reason = row.reason ? `<small>${esc(row.reason)}</small>` : "";
    return `<div class="preview-row" role="listitem"><span class="row-line">第 ${row.line} 行</span><span class="row-status ${row.status}">${labels[row.status]}</span>${edit}<span class="row-detail">${address}${reason}</span></div>`;
  }).join("");
  $("bulkProxyMore").hidden = rows.length <= draft.visible;
  $("bulkProxyChoose").disabled = draft.reading || draft.saving;
  $("bulkProxyFile").disabled = draft.reading || draft.saving;
  if ($("bulkProxyDefaultProto")) $("bulkProxyDefaultProto").disabled = draft.reading || draft.saving;
  $("bulkProxyText").readOnly = draft.saving;
  $("bulkProxyMask").querySelectorAll("[data-close]").forEach(btn => { btn.disabled = draft.saving; });
  const submit = $("confirmBulkProxy");
  submit.disabled = !valid || valid > 500 || draft.reading || draft.saving;
  submit.textContent = draft.saving ? "正在导入…" : valid ? `导入 ${valid} 条有效代理` : "导入";
}

if ($("bulkRangeAddBtn")) {
  $("bulkRangeAddBtn").onclick = () => {
    const proto = $("bulkRangeProto")?.value || "http";
    const host = ($("bulkRangeHost")?.value || "127.0.0.1").trim();
    const start = Number($("bulkRangeStart")?.value);
    const end = Number($("bulkRangeEnd")?.value);
    const prefix = ($("bulkRangePrefix")?.value || "").trim();
    if (!host || !Number.isInteger(start) || !Number.isInteger(end) || start < 1 || end > 65535 || end < start) {
      toast("请填写有效主机与端口范围（1–65535，结束端口 ≥ 起始端口）", true);
      return;
    }
    if (end - start + 1 > 500) {
      toast("单次最多生成 500 个端口", true);
      return;
    }
    const expr = `${proto}://${host}:${start}-${end}${prefix ? `#${prefix}` : ""}`;
    const ta = $("bulkProxyText");
    if (ta) {
      ta.value += (ta.value && !ta.value.endsWith("\n") ? "\n" : "") + expr + "\n";
      if (bulkProxyDraft) bulkProxyDraft.serverIssues.clear();
      renderBulkProxyImport();
      toast(`已生成 ${end - start + 1} 个端口到预览列表`);
    }
  };
}

$("bulkProxyBtn").onclick = () => {
  bulkProxyDraft = {rows: [], added: [], serverIssues: new Map(), visible: 50, reading: false, saving: false};
  renderBulkProxyImport();
  openModal("bulkProxyMask", $("bulkProxyText"));
};
$("bulkProxyMore").onclick = () => {
  bulkProxyDraft.visible += 50;
  renderBulkProxyImport();
};
$("bulkProxyRows").onclick = event => {
  const edit = event.target.closest("button[data-line]");
  if (!edit || bulkProxyDraft?.saving) return;
  const textarea = $("bulkProxyText");
  const lines = textarea.value.split("\n");
  const index = Number(edit.dataset.line) - 1;
  const start = lines.slice(0, index).reduce((offset, line) => offset + line.length + 1, 0);
  textarea.focus();
  textarea.setSelectionRange(start, start + lines[index].length);
};
$("bulkProxyText").oninput = () => {
  bulkProxyDraft.serverIssues.clear();
  bulkProxyDraft.visible = 50;
  $("bulkProxyResult").textContent = "";
  renderBulkProxyImport();
};
if ($("bulkProxyDefaultProto")) {
  $("bulkProxyDefaultProto").onchange = () => {
    if (!bulkProxyDraft) return;
    bulkProxyDraft.serverIssues.clear();
    bulkProxyDraft.visible = 50;
    $("bulkProxyResult").textContent = "";
    renderBulkProxyImport();
  };
}
$("bulkProxyChoose").onclick = () => $("bulkProxyFile").click();
$("bulkProxyFile").onchange = async () => {
  const draft = bulkProxyDraft;
  const file = $("bulkProxyFile").files[0];
  if (!draft || !file || draft.saving || draft.reading) return;
  $("bulkProxyFile").value = "";
  if (file.size > 2 * 1024 * 1024) {
    $("bulkProxyResult").textContent = "文件超过 2 MiB，请拆分后再选择。";
    return;
  }
  draft.reading = true;
  renderBulkProxyImport();
  try {
    const text = new TextDecoder("utf-8", {fatal: true}).decode(await file.arrayBuffer());
    if (bulkProxyDraft !== draft) return;
    if (!text.trim()) {
      $("bulkProxyResult").textContent = "文件中没有代理记录。";
      return;
    }
    const input = $("bulkProxyText");
    input.value += (input.value && !input.value.endsWith("\n") ? "\n" : "") + text;
    draft.serverIssues.clear();
    $("bulkProxyResult").textContent = `已读取 ${file.name}，请核对预览后导入。`;
  } catch {
    if (bulkProxyDraft === draft) $("bulkProxyResult").textContent = "无法读取文件，请选择 UTF-8 编码的文本文件。";
  } finally {
    draft.reading = false;
    if (bulkProxyDraft === draft) renderBulkProxyImport();
  }
};
$("confirmBulkProxy").onclick = async () => {
  const draft = bulkProxyDraft;
  if (!draft || draft.reading || draft.saving) return;
  renderBulkProxyImport();
  const valid = draft.rows.filter(row => row.status === "valid");
  if (!valid.length || valid.length > 500) return;
  const skippedInPreview = draft.rows.length - valid.length;
  const needsCorrection = draft.rows.some(row => row.status === "invalid");
  draft.saving = true;
  renderBulkProxyImport();
  try {
    const defaultGroup = ($("bulkProxyGroup")?.value || "").trim();
    const result = await api("/proxies/bulk", {
      method: "POST",
      body: JSON.stringify({
        default_group_name: defaultGroup,
        proxies: valid.map(({batchLine, item}) => ({...item, line: batchLine})),
      }),
    });
    const skipped = new Map(result.skipped.map(row => [row.line, row]));
    for (const {batchLine, item} of valid) {
      if (skipped.has(batchLine)) {
        const issue = skipped.get(batchLine);
        draft.serverIssues.set(batchLine, {status: issue.status === "duplicate" ? "duplicate" : "invalid", reason: issue.reason});
      } else {
        draft.added.push({protocol: item.protocol, host: item.host, port: item.port});
      }
    }
    const totalSkipped = skippedInPreview + skipped.size;
    const summary = `已导入 ${result.created} 条代理` + (totalSkipped ? `，跳过 ${totalSkipped} 条` : "");
    let refreshError = false;
    try { await refreshProxies(); } catch { refreshError = true; }
    draft.saving = false;
    if (needsCorrection || skipped.size || refreshError) {
      $("bulkProxyResult").textContent = summary + (refreshError ? "。代理列表刷新失败，请稍后刷新。" : "。");
    } else {
      closeModal("bulkProxyMask");
      toast(summary);
    }
  } catch (err) {
    $("bulkProxyResult").textContent = err.message;
  } finally {
    draft.saving = false;
    if (bulkProxyDraft === draft) renderBulkProxyImport();
  }
};
