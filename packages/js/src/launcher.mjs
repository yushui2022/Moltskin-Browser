/**
 * Standalone stealth Moltskin Chromium launcher for Node.js / TypeScript.
 * Works directly with Playwright (`connectOverCDP`), Puppeteer (`connect`), Stagehand, or raw CDP.
 */

import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { defaultDataDir, ensureKernel } from "./kernels.mjs";
import { hostOsFamily, loadOrCreateFingerprint } from "./presets.mjs";
import { resolveProxy } from "./proxy-bridge.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..", "..");
const SAFE_PROFILE_RE = /[^A-Za-z0-9._-]+/g;

const MACOS_DESKTOP_SCREEN_DIMS = new Set([
  "1920x1080", "2304x1296", "2560x1440", "3008x1692", "3840x2160",
]);
const MACOS_LAPTOP_SCREEN_DIMS = new Set([
  "1280x800", "1280x832", "1352x878", "1440x900", "1470x956", "1496x967",
  "1512x982", "1680x1050", "1710x1112", "1728x1117", "1800x1169", "2048x1280",
]);
const DESKTOP_ONLY_SCREEN_DIMS = new Set(["2560x1440", "3008x1692", "3840x2160"]);
// GPU renderer traits used to infer desktop chassis at mainstream 1080p-class
// displays. Laptop/mobile tokens always win over desktop discrete GPU tokens.
const DESKTOP_GPU_LAPTOP_RE =
  /\b(?:laptop|mobile|max-q)\b|\biris\s+xe\b|\buhd(?:\s+graphics)?\s+620\b|\bradeon\s+(?:rx\s+)?[0-9]{3,4}m\b|\bradeon\s+graphics\b/;
const DESKTOP_GPU_DESKTOP_RE =
  /\bgeforce\s+(?:rtx|gtx)\b|\bradeon\s+rx\b|\buhd(?:\s+graphics)?\s+(?:630|730|750|770)\b/;
const SCREEN_DPR_RE = /^[0-9]+(?:\.[0-9]+)?$/;
const DESKTOP_GPU_DPRS = [1, 1.25];
const MEDIA_CHASSIS_PIN_FILE = ".moltskin-media-chassis.json";
const PREEXISTING_PROFILE_MARKERS = [
  "Local State",
  path.join("Default", "Preferences"),
  path.join("Default", "Network", "Cookies"),
  path.join("Default", "Cookies"),
  "moltskin-portable-cookies.enc",
  "moltskin-pending-session-cookies.enc",
];
const WEBRTC_POLICIES = new Set(["standard", "proxy", "forward", "local", "disabled"]);
const DEFAULT_GEOLOCATION_ACCURACY = 25.0;
const GEOLOCATION_BLOCK_SWITCH = "--moltskin-block-geolocation";
const GEOLOCATION_SPOOF_SWITCH = "--moltskin-geolocation";
const GEO_NUMBER_RE = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;
// Keep in sync with moltskin/services/core/config.py CHROMIUM_SCREEN_AVAIL.
const SCREEN_AVAIL_DESKTOP = {
  "1280x720x24@1": "1280x680",
  "1280x800x24@1.5": "1280x760",
  "1280x800x24@2": "1280x760",
  "1280x832x24@2": "1280x792",
  "1352x878x24@2": "1352x838",
  "1366x768x24@1": "1366x728",
  "1440x900x24@1": "1440x860",
  "1440x900x24@2": "1440x860",
  "1470x956x24@2": "1470x916",
  "1496x967x24@2": "1496x927",
  "1512x982x24@2": "1512x942",
  "1536x864x24@1.25": "1536x824",
  "1536x960x24@1.25": "1536x920",
  "1600x900x24@1": "1600x860",
  "1680x1050x24@2": "1680x1010",
  "1707x960x24@1.5": "1707x920",
  "1710x1112x24@2": "1710x1072",
  "1728x1117x24@2": "1728x1077",
  "1800x1169x24@2": "1800x1129",
  "1920x1080x24@1": "1920x1040",
  "1920x1080x24@1.25": "1920x1040",
  "1920x1080x24@2": "1920x1040",
  "2048x1152x24@1.25": "2048x1112",
  "2048x1280x24@2": "2048x1240",
  "2304x1296x24@2": "2304x1256",
  "2560x1440x24@1": "2560x1400",
  "2560x1440x24@1.25": "2560x1400",
  "2560x1440x24@2": "2560x1400",
  "2560x1600x24@1.5": "2560x1560",
  "3008x1692x24@2": "3008x1652",
  "3840x2160x24@1.5": "3840x2120",
};
const SCREEN_AVAIL_MACOS = {
  "1280x720x24@1": "1280x640",
  "1280x800x24@1.5": "1280x720",
  "1280x800x24@2": "1280x720",
  "1280x832x24@2": "1280x752",
  "1352x878x24@2": "1352x798",
  "1366x768x24@1": "1366x688",
  "1440x900x24@1": "1440x820",
  "1440x900x24@2": "1440x820",
  "1470x956x24@2": "1470x876",
  "1496x967x24@2": "1496x887",
  "1512x982x24@2": "1512x902",
  "1536x864x24@1.25": "1536x784",
  "1536x960x24@1.25": "1536x880",
  "1600x900x24@1": "1600x820",
  "1680x1050x24@2": "1680x970",
  "1707x960x24@1.5": "1707x880",
  "1710x1112x24@2": "1710x1032",
  "1728x1117x24@2": "1728x1037",
  "1800x1169x24@2": "1800x1089",
  "1920x1080x24@1": "1920x1000",
  "1920x1080x24@1.25": "1920x1000",
  "1920x1080x24@2": "1920x1000",
  "2048x1152x24@1.25": "2048x1072",
  "2048x1280x24@2": "2048x1200",
  "2304x1296x24@2": "2304x1216",
  "2560x1440x24@1": "2560x1360",
  "2560x1440x24@1.25": "2560x1360",
  "2560x1440x24@2": "2560x1360",
  "2560x1600x24@1.5": "2560x1520",
  "3008x1692x24@2": "3008x1612",
  "3840x2160x24@1.5": "3840x2080",
};
const SCREEN_AVAIL_MOBILE = {
  "360x780x24@3": "360x780",
  "390x844x24@3": "390x844",
  "393x852x24@3": "393x852",
  "412x915x24@2.625": "412x915",
  "430x932x24@3": "430x932",
};
const SCREEN_AVAIL_BY_OS = {
  windows: SCREEN_AVAIL_DESKTOP,
  linux: SCREEN_AVAIL_DESKTOP,
  macos: SCREEN_AVAIL_MACOS,
  android: SCREEN_AVAIL_MOBILE,
  ios: SCREEN_AVAIL_MOBILE,
};

function screenDimsToken(chromiumScreen) {
  if (!chromiumScreen) return "";
  const base = String(chromiumScreen).split("|", 1)[0].split("@", 1)[0];
  const parts = base.split("x");
  if (parts.length >= 2 && /^\d+$/.test(parts[0]) && /^\d+$/.test(parts[1])) {
    return `${parts[0]}x${parts[1]}`;
  }
  return "";
}

function screenMetrics(chromiumScreen) {
  if (!chromiumScreen) return { width: 0, height: 0, dpr: null };
  const primary = String(chromiumScreen).split("|", 1)[0];
  const atIdx = primary.indexOf("@");
  const base = atIdx >= 0 ? primary.slice(0, atIdx) : primary;
  const dprRaw = atIdx >= 0 ? primary.slice(atIdx + 1).trim() : "";
  const parts = base.split("x");
  if (parts.length < 2 || !/^[0-9]+$/.test(parts[0]) || !/^[0-9]+$/.test(parts[1])) {
    return { width: 0, height: 0, dpr: null };
  }
  const width = Number.parseInt(parts[0], 10);
  const height = Number.parseInt(parts[1], 10);
  if (!SCREEN_DPR_RE.test(dprRaw)) return { width, height, dpr: null };
  const dpr = Number.parseFloat(dprRaw);
  return { width, height, dpr: Number.isFinite(dpr) ? dpr : null };
}

function isDesktopGpuScreen(chromiumScreen) {
  const { width, height, dpr } = screenMetrics(chromiumScreen);
  return width >= 1920 && height >= 1080 && dpr !== null && DESKTOP_GPU_DPRS.some((expected) => Math.abs(dpr - expected) < 1e-9);
}

function desktopGpuChassisTrait(chromiumWebgl) {
  const normalized = String(chromiumWebgl || "").toLowerCase().replace(/\(r\)|\(tm\)/g, "");
  if (!normalized) return "";
  if (DESKTOP_GPU_LAPTOP_RE.test(normalized)) return "laptop";
  if (DESKTOP_GPU_DESKTOP_RE.test(normalized)) return "desktop";
  return "";
}

function resolveMediaDevicesArg(targetOs, crossOs, chromiumScreen, fp) {
  const hasNoise = Boolean(fp.canvas_noise_seed || fp.audio_noise_seed || fp.client_rects_noise_seed);
  if (!crossOs && !hasNoise) return "native";
  if (targetOs === "android" || targetOs === "ios") return "virtual:mobile";
  const dims = screenDimsToken(chromiumScreen);
  if (targetOs === "macos") {
    if (MACOS_LAPTOP_SCREEN_DIMS.has(dims)) return "virtual:laptop";
    if (MACOS_DESKTOP_SCREEN_DIMS.has(dims)) return "virtual:desktop";
    return "virtual:laptop";
  }
  if (DESKTOP_ONLY_SCREEN_DIMS.has(dims)) return "virtual:desktop";
  const gpuTrait = desktopGpuChassisTrait(fp.chromium_webgl);
  if (gpuTrait === "laptop") return "virtual:laptop";
  if (gpuTrait === "desktop" && isDesktopGpuScreen(chromiumScreen)) return "virtual:desktop";
  return "virtual:laptop";
}

function mediaChassisSignature(targetOs, chromiumScreen, chromiumWebgl) {
  return `${targetOs || ""}|${chromiumScreen || ""}|${chromiumWebgl || ""}`;
}

function resolveProfileMediaDevicesArg(profileDir, targetOs, crossOs, chromiumScreen, fp) {
  const hasNoise = Boolean(fp.canvas_noise_seed || fp.audio_noise_seed || fp.client_rects_noise_seed);
  if (!crossOs && !hasNoise) return "native";
  if (profileDir) {
    const pinPath = path.join(profileDir, MEDIA_CHASSIS_PIN_FILE);
    const sig = mediaChassisSignature(targetOs, chromiumScreen, fp.chromium_webgl);
    try {
      const lst = fs.existsSync(pinPath) ? fs.lstatSync(pinPath) : null;
      if (lst && lst.isFile() && !lst.isSymbolicLink()) {
        const parsed = JSON.parse(fs.readFileSync(pinPath, "utf8"));
        if (
          parsed &&
          parsed.sig === sig &&
          (parsed.chassis === "laptop" || parsed.chassis === "desktop" || parsed.chassis === "mobile")
        ) {
          return `virtual:${parsed.chassis}`;
        }
      } else if (
        fs.existsSync(profileDir) &&
        PREEXISTING_PROFILE_MARKERS.some((rel) => {
          try {
            return fs.statSync(path.join(profileDir, rel)).isFile();
          } catch {
            return false;
          }
        })
      ) {
        return resolveMediaDevicesArg(targetOs, crossOs, chromiumScreen, { ...fp, chromium_webgl: "" });
      }
    } catch {
      // fall through to fresh inference
    }
  }
  return resolveMediaDevicesArg(targetOs, crossOs, chromiumScreen, fp);
}

function persistProfileMediaChassisPin(profileDir, targetOs, chromiumScreen, chromiumWebgl, args) {
  if (!profileDir) return;
  const flag = args.find((a) => a.startsWith("--moltskin-media-devices=virtual:"));
  if (!flag) return;
  const chassis = flag.slice("--moltskin-media-devices=virtual:".length);
  if (chassis !== "laptop" && chassis !== "desktop" && chassis !== "mobile") return;
  try {
    const dirStat = fs.lstatSync(profileDir);
    if (!dirStat.isDirectory() || dirStat.isSymbolicLink()) return;
    const pinPath = path.join(profileDir, MEDIA_CHASSIS_PIN_FILE);
    const sig = mediaChassisSignature(targetOs, chromiumScreen, chromiumWebgl);
    const tmpPath = `${pinPath}.tmp.${process.pid}`;
    fs.writeFileSync(tmpPath, `${JSON.stringify({ sig, chassis })}\n`, { mode: 0o600 });
    fs.renameSync(tmpPath, pinPath);
  } catch {
    // non-fatal
  }
}

function resolveCrossOsFontsDir(binary) {
  const candidates = [];
  if (binary) {
    const resolved = path.resolve(String(binary));
    if (resolved.endsWith(".app")) {
      candidates.push(path.join(resolved, "Contents", "Resources", "cross_os_fonts"));
    } else if (
      path.basename(path.dirname(resolved)) === "MacOS" &&
      path.basename(path.dirname(path.dirname(resolved))) === "Contents" &&
      path.basename(path.dirname(path.dirname(path.dirname(resolved)))).endsWith(".app")
    ) {
      candidates.push(path.join(path.dirname(path.dirname(resolved)), "Resources", "cross_os_fonts"));
    } else {
      candidates.push(path.join(path.dirname(resolved), "cross_os_fonts"));
    }
  }
  if (hostOsFamily() !== "macos") {
    candidates.push(path.join(REPO_ROOT, "chromium", "cross_os_fonts"));
  }
  for (const cand of candidates) {
    if (fs.existsSync(path.join(cand, "windows", "selawik-regular.ttf"))) {
      return cand;
    }
  }
  return "";
}

const MIN_MOLTSKIN_KERNEL_MAJOR = 156;

function syncAutoKernelUserAgent(userAgent, launchedVersion) {
  if (!userAgent || !launchedVersion) return String(userAgent || "");
  const major = String(launchedVersion).split(".", 1)[0];
  if (!/^\d+$/.test(major)) return String(userAgent);
  return String(userAgent).replace(/\b(Chrome|CriOS)\/(\d+)\.0\.0\.0\b/g, (full, token, uaMajor) => {
    if (Number.parseInt(uaMajor, 10) < MIN_MOLTSKIN_KERNEL_MAJOR || uaMajor === major) {
      return full;
    }
    return `${token}/${major}.0.0.0`;
  });
}

function iosReducedUaVersion(chromiumPlatform) {
  const parts = String(chromiumPlatform || "").split(":");
  if (parts.length >= 2 && parts[0].trim().toLowerCase() === "ios") {
    const version = parts[1].trim();
    if (/^\d+(?:\.\d+){0,3}$/.test(version)) {
      return version.replaceAll(".", "_");
    }
  }
  return "18_2";
}

function defaultTargetReducedUa(targetOs, reducedVersion, chromiumPlatform = "") {
  if (targetOs === "macos") {
    return `Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${reducedVersion} Safari/537.36`;
  }
  if (targetOs === "windows") {
    return `Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${reducedVersion} Safari/537.36`;
  }
  if (targetOs === "linux") {
    return `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${reducedVersion} Safari/537.36`;
  }
  if (targetOs === "android") {
    return `Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${reducedVersion} Mobile Safari/537.36`;
  }
  if (targetOs === "ios") {
    const iosVer = iosReducedUaVersion(chromiumPlatform);
    return `Mozilla/5.0 (iPhone; CPU iPhone OS ${iosVer} like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/${reducedVersion} Mobile/15E148 Safari/604.1`;
  }
  return "";
}

function webgpuProfile(webglPreset) {
  if (!webglPreset) return null;
  const lower = String(webglPreset).toLowerCase();
  if (lower.includes("nvidia")) {
    if (/\brtx\s*50\d{2}\b/.test(lower)) return ["nvidia", "blackwell"];
    if (/\brtx\s*40\d{2}\b/.test(lower)) return ["nvidia", "ada-lovelace"];
    if (/\b(?:rtx\s*20\d{2}|gtx\s*16\d{2})\b/.test(lower)) return ["nvidia", "turing"];
    return ["nvidia", "ampere"];
  }
  if (lower.includes("amd") || lower.includes("radeon")) {
    return ["amd", /\b(?:rx\s*7\d{3}|780m)\b/.test(lower) ? "rdna-3" : "rdna-2"];
  }
  if (lower.includes("qualcomm") || lower.includes("adreno")) return ["qualcomm", "adreno-7xx"];
  if (lower.includes("mali") || lower.includes("arm")) return ["arm", "valhall"];
  if (lower.includes("intel")) {
    if (lower.includes("arc")) return ["intel", "xe-lpg"];
    if (/\buhd\s*(?:graphics\s*)?6\d{2}\b/.test(lower)) return ["intel", "gen-9"];
    return ["intel", "gen-12lp"];
  }
  if (lower.includes("apple")) return ["apple", "metal-3"];
  return ["google", "swiftshader"];
}

function webglProfileFamily(targetOs, webglPreset) {
  const lower = String(webglPreset || "").toLowerCase();
  if (targetOs === "ios") return "ios-apple";
  if (lower.includes("direct3d11") || lower.includes("d3d11")) {
    if (["nvidia", "geforce", "rtx", "gtx"].some((token) => lower.includes(token))) return "windows-nvidia";
    if (lower.includes("amd") || lower.includes("radeon")) return "windows-amd";
    if (lower.includes("intel")) return "windows-intel";
    return "windows";
  }
  if (lower.includes("angle metal renderer: apple m")) return "macos-apple";
  if (lower.includes("adreno")) return "android-adreno";
  if (lower.includes("mali-")) return "android-mali";
  if (lower.includes("apple gpu") && !lower.includes("angle")) return "ios-apple";
  if (targetOs === "windows") {
    if (["nvidia", "geforce", "rtx", "gtx"].some((token) => lower.includes(token))) return "windows-nvidia";
    if (lower.includes("amd") || lower.includes("radeon")) return "windows-amd";
    if (lower.includes("intel")) return "windows-intel";
    return "windows";
  }
  if (targetOs === "macos") return "macos-apple";
  if (targetOs === "linux") return "linux-mesa";
  if (targetOs === "android") {
    return lower.includes("mali") || lower.includes("arm") ? "android-mali" : "android-adreno";
  }
  if (targetOs === "ios") return "ios-apple";
  return "";
}

function screenAvailMapFor(targetOs) {
  return SCREEN_AVAIL_BY_OS[targetOs] || SCREEN_AVAIL_BY_OS.windows;
}

function parseSingletonLockTarget(target) {
  const raw = String(target || "");
  const idx = raw.lastIndexOf("-");
  if (idx <= 0) return null;
  const host = raw.slice(0, idx);
  const pidRaw = raw.slice(idx + 1);
  if (!host || !/^\d+$/.test(pidRaw)) return null;
  const pid = Number.parseInt(pidRaw, 10);
  if (!Number.isInteger(pid) || pid <= 0 || pid > 2147483647) return null;
  return { host, pid };
}

function normalizeHostname(host) {
  return String(host || "").trim().replace(/\.+$/, "").toLowerCase();
}

function hostMatchesLocal(host, localHostname = os.hostname()) {
  const norm = normalizeHostname(host);
  const local = normalizeHostname(localHostname);
  if (!norm || !local) return false;
  return norm === local || norm.split(".", 1)[0] === local.split(".", 1)[0];
}

function probeProcessState(pid) {
  if (!Number.isInteger(pid) || pid <= 1) return "dead";
  try {
    process.kill(pid, 0);
    return "alive";
  } catch (err) {
    if (err && err.code === "EPERM") return "eperm";
    return "dead";
  }
}

function processAlive(pid) {
  return probeProcessState(pid) !== "dead";
}

function candidateUserDataPaths(profileDir) {
  const raw = String(profileDir);
  let resolved = raw;
  try {
    resolved = fs.realpathSync(raw);
  } catch {
    // keep unresolved path
  }
  return resolved === raw ? [raw] : [raw, resolved];
}

function argvUsesUserData(argv, profileDir) {
  const candidates = new Set(candidateUserDataPaths(profileDir));
  for (let i = 0; i < argv.length; i++) {
    const arg = String(argv[i]);
    if (arg.startsWith("--user-data-dir=")) {
      if (candidates.has(arg.slice("--user-data-dir=".length))) return true;
    } else if (arg === "--user-data-dir" && i + 1 < argv.length && candidates.has(String(argv[i + 1]))) {
      return true;
    }
  }
  return false;
}

function commandUsesUserData(command, profileDir) {
  const text = String(command || "");
  if (!text) return false;
  for (const cand of candidateUserDataPaths(profileDir)) {
    const needle = `--user-data-dir=${cand}`;
    let start = 0;
    while (true) {
      const pos = text.indexOf(needle, start);
      if (pos === -1) break;
      const beforeOk = pos === 0 || /\s/.test(text[pos - 1]);
      const afterPos = pos + needle.length;
      const afterOk = afterPos === text.length || /\s/.test(text[afterPos]);
      if (beforeOk && afterOk) return true;
      start = pos + 1;
    }
  }
  return false;
}

// true: live process owns profile; false: dead/unrelated; null: unverifiable.
function processUsesProfileDir(pid, profileDir) {
  if (process.platform === "linux") {
    try {
      const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
      const closeParen = stat.lastIndexOf(")");
      if (closeParen >= 0) {
        const state = stat.slice(closeParen + 1).trim().split(/\s+/, 1)[0];
        if (state === "Z") return false;
      }
    } catch (err) {
      if (err && err.code === "ENOENT") return false;
    }
    try {
      const raw = fs.readFileSync(`/proc/${pid}/cmdline`, "utf8");
      const argv = raw.split("\0");
      if (argv.length > 0 && argv[argv.length - 1] === "") argv.pop();
      return argvUsesUserData(argv, profileDir);
    } catch (err) {
      if (err && err.code === "ENOENT") return false;
      return null;
    }
  }
  try {
    const statOut = execFileSync("ps", ["-p", String(pid), "-o", "stat="], {
      encoding: "utf8",
      timeout: 3000,
      stdio: ["ignore", "pipe", "ignore"],
    });
    const trimmed = String(statOut).trim();
    if (!trimmed) return false;
    if (trimmed.startsWith("Z")) return false;
  } catch {
    return false;
  }
  try {
    const cmd = execFileSync("ps", ["-ww", "-p", String(pid), "-o", "command="], {
      encoding: "utf8",
      timeout: 3000,
      stdio: ["ignore", "pipe", "ignore"],
    });
    return commandUsesUserData(cmd, profileDir);
  } catch {
    return null;
  }
}

function localProcessCommands() {
  if (process.platform === "linux") {
    try {
      const commands = [];
      for (const entry of fs.readdirSync("/proc")) {
        if (!/^\d+$/.test(entry)) continue;
        try {
          const raw = fs.readFileSync(`/proc/${entry}/cmdline`, "utf8");
          if (raw) commands.push(raw.split("\0").join(" "));
        } catch {
          // process exited or is not readable
        }
      }
      return commands;
    } catch {
      return null;
    }
  }
  try {
    const out = execFileSync("ps", ["-ww", "-ax", "-o", "command="], {
      encoding: "utf8",
      timeout: 5000,
      stdio: ["ignore", "pipe", "ignore"],
    });
    return String(out).split(/\r?\n/);
  } catch {
    return null;
  }
}

function anyLocalProcessUsesProfileDir(profileDir) {
  const commands = localProcessCommands();
  if (commands === null) return true; // unverifiable: fail closed
  return commands.some((cmd) => commandUsesUserData(cmd, profileDir));
}

function singletonSocketTarget(profileDir) {
  const sockLink = path.join(profileDir, "SingletonSocket");
  try {
    const lst = fs.lstatSync(sockLink);
    if (lst.isSymbolicLink()) {
      const target = fs.readlinkSync(sockLink);
      return path.isAbsolute(target) ? target : path.join(profileDir, target);
    }
    return sockLink;
  } catch {
    return "";
  }
}

async function isSingletonSocketAlive(profileDir, timeoutMs = 200) {
  const target = singletonSocketTarget(profileDir);
  if (!target) return false;
  return await new Promise((resolve) => {
    let settled = false;
    const finish = (alive) => {
      if (settled) return;
      settled = true;
      try {
        client.destroy();
      } catch {
        // ignore
      }
      resolve(alive);
    };
    let client;
    try {
      client = net.connect({ path: target });
    } catch {
      resolve(true); // fail closed
      return;
    }
    client.setTimeout(Math.max(50, timeoutMs), () => finish(true));
    client.once("connect", () => finish(true));
    client.once("error", (err) => {
      const dead = new Set(["ENOENT", "ECONNREFUSED", "ENOTDIR", "ENOTSOCK", "EINVAL", "EPROTOTYPE"]);
      finish(!(err && err.code && dead.has(err.code)));
    });
  });
}

async function classifySingletonLockOwner(target, checks = {}) {
  const pidState =
    checks.pidState ||
    (checks.pidAlive ? (pid) => (checks.pidAlive(pid) ? "alive" : "dead") : probeProcessState);
  const pidUsesProfileDir = checks.pidUsesProfileDir || (() => null);
  const socketAlive = checks.socketAlive || (async () => false);
  const hostMatches = checks.hostMatchesLocal || (() => false);
  const anyUses = checks.anyProcessUsesProfileDir || (() => false);
  const parsed = parseSingletonLockTarget(target);
  if (parsed) {
    const { host, pid } = parsed;
    const state = pidState(pid);
    if (state === "eperm") {
      // PID exists under a different OS user (e.g. root/system daemon reusing a
      // pre-reboot PID). Match Python PosixPlatformAdapter: check live socket or
      // readable local process list so hidepid/unreadable /proc/<pid>/cmdline
      // never permanently wedges a stale profile lock.
      return Boolean((await socketAlive()) || anyUses());
    }
    if (state === "alive" || state === true) {
      const verdict = pidUsesProfileDir(pid);
      if (verdict === true) return true;
      if (verdict === null || verdict === undefined) return true;
      return Boolean(await socketAlive());
    }
    if (await socketAlive()) return true;
    if (hostMatches(host)) return false;
    return Boolean(anyUses());
  }
  return Boolean((await socketAlive()) || anyUses());
}

function windowsLockfileHeld(profileDir, options = {}) {
  const lockfile = path.join(profileDir, "lockfile");
  try {
    if (!fs.statSync(lockfile).isFile()) return false;
  } catch {
    return false;
  }
  const openFn = options.openLockfile || ((p) => fs.openSync(p, "r+"));
  const closeFn = options.closeLockfile || ((fd) => fs.closeSync(fd));
  try {
    const fd = openFn(lockfile);
    try {
      closeFn(fd);
    } catch {
      // ignore
    }
    return false; // opened exclusively: stale leftover from a crash
  } catch (err) {
    // Chromium holds lockfile without FILE_SHARE_* access, so Node's Windows
    // fs.openSync maps ERROR_SHARING_VIOLATION to EBUSY (libuv UV_EBUSY).
    // Match Python's ERROR_SHARING_VIOLATION-only check: EACCES/EPERM on a
    // stale read-only or ACL-restricted lockfile must not wedge launch.
    const code = err && err.code;
    return code === "EBUSY" || code === "EAGAIN" || code === "EWOULDBLOCK";
  }
}

async function chromiumOwnsDirectory(profileDir, options = {}) {
  const platform = options.platform || process.platform;
  if (platform === "win32") return windowsLockfileHeld(profileDir, options);
  const lockPath = path.join(profileDir, "SingletonLock");
  let lst;
  try {
    lst = fs.lstatSync(lockPath);
  } catch {
    return false;
  }
  if (!lst.isSymbolicLink()) return true;
  let target;
  try {
    target = fs.readlinkSync(lockPath);
  } catch (err) {
    if (err && err.code === "ENOENT") return false;
    return true;
  }
  return await classifySingletonLockOwner(target, {
    pidState: options.pidState || (options.pidAlive ? undefined : probeProcessState),
    pidAlive: options.pidAlive,
    pidUsesProfileDir: options.pidUsesProfileDir || ((pid) => processUsesProfileDir(pid, profileDir)),
    socketAlive: options.socketAlive || (() => isSingletonSocketAlive(profileDir)),
    hostMatchesLocal:
      options.hostMatchesLocal || ((host) => hostMatchesLocal(host, options.hostname || os.hostname())),
    anyProcessUsesProfileDir:
      options.anyProcessUsesProfileDir || (() => anyLocalProcessUsesProfileDir(profileDir)),
  });
}

async function cleanupStaleChromiumLocks(profileDir, options = {}) {
  if (await chromiumOwnsDirectory(profileDir, options)) return false;
  let removed = false;
  for (const name of ["SingletonLock", "SingletonSocket", "SingletonCookie"]) {
    const entry = path.join(profileDir, name);
    try {
      const lst = fs.lstatSync(entry);
      if (lst.isSymbolicLink()) {
        fs.unlinkSync(entry);
        removed = true;
      }
    } catch {
      // missing or inaccessible
    }
  }
  return removed;
}

async function assertProfileUnlocked(profileDir, options = {}) {
  if (await chromiumOwnsDirectory(profileDir, options)) {
    throw new Error(`Profile is already in use by another browser process: ${profileDir}`);
  }
}

async function prepareDevToolsActivePort(profileDir, options = {}) {
  await assertProfileUnlocked(profileDir, options);
  fs.rmSync(path.join(profileDir, "DevToolsActivePort"), { force: true });
  return true;
}

function defaultCrossOsGpu(targetOs, targetArch = "") {
  if (targetOs === "linux") {
    return ["Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) UHD Graphics 630 (CFL GT2), OpenGL 4.6)", "intel", "gen-9", "linux-mesa"];
  }
  if (targetOs === "windows") {
    return ["Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E9B) Direct3D11 vs_5_0 ps_5_0, D3D11)", "intel", "gen-9", "windows-intel"];
  }
  if (targetOs === "macos") {
    if (targetArch === "x86_64") {
      return ["Google Inc. (Intel)", "ANGLE (Intel Inc., Intel(R) Iris(TM) Plus Graphics OpenGL Engine, OpenGL 4.1)", "intel", "gen-9", "macos-apple"];
    }
    return ["Google Inc. (Apple)", "ANGLE (Apple, ANGLE Metal Renderer: Apple M2, Unspecified Version)", "apple", "metal-3", "macos-apple"];
  }
  if (targetOs === "android") return ["ARM", "Mali-G715", "arm", "valhall", "android-mali"];
  if (targetOs === "ios") return ["Apple Inc.", "Apple GPU", "apple", "metal-3", "ios-apple"];
  return null;
}

function resolveProfileDir(profile) {
  if (!profile) {
    return {
      profileDir: fs.mkdtempSync(path.join(os.tmpdir(), "moltskin-profile-")),
      temporary: true,
      displayName: "",
    };
  }
  const raw = String(profile).trim();
  if (!raw) {
    return {
      profileDir: fs.mkdtempSync(path.join(os.tmpdir(), "moltskin-profile-")),
      temporary: true,
      displayName: "",
    };
  }
  if (raw.includes("/") || raw.includes("\\") || raw.startsWith(".") || raw.startsWith("~")) {
    const dir = path.resolve(raw.replace(/^~(?=$|[\\/])/, os.homedir()));
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    return { profileDir: dir, temporary: false, displayName: path.basename(dir) };
  }
  const safe = raw.replace(SAFE_PROFILE_RE, "_").replace(/^[._-]+|[._-]+$/g, "") || "default";
  const base = path.resolve(defaultDataDir(), "standalone-profiles");
  const dir = path.resolve(base, safe);
  if (!dir.startsWith(base + path.sep)) {
    throw new Error(`Invalid profile name: ${profile}`);
  }
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  return { profileDir: dir, temporary: false, displayName: raw };
}

function parseGeolocationStringField(value, label) {
  const text = value.trim();
  if (!GEO_NUMBER_RE.test(text)) {
    throw new Error(`Invalid geolocation ${label}: ${JSON.stringify(value)} is not a number`);
  }
  const parsed = Number(text);
  if (!Number.isFinite(parsed)) {
    throw new RangeError(`Invalid geolocation ${label}: expected a finite number`);
  }
  return parsed;
}

function requireGeolocationNumber(value, label) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new TypeError(`Invalid geolocation ${label}: expected a finite number`);
  }
  return value;
}

function formatGeolocationSwitch(geolocation, caps) {
  const raw = typeof geolocation === "string" ? geolocation.trim() : geolocation;
  if (typeof raw === "string" && raw.toLowerCase() === "blocked") {
    if (!caps.has("moltskin-block-geolocation")) {
      throw new Error(
        'Cannot block geolocation: kernel lacks required capability "moltskin-block-geolocation"',
      );
    }
    return GEOLOCATION_BLOCK_SWITCH;
  }
  let lat;
  let lon;
  let accuracy = DEFAULT_GEOLOCATION_ACCURACY;
  if (typeof raw === "string") {
    const parts = raw.split(",").map((part) => part.trim());
    if (parts.length !== 2 && parts.length !== 3) {
      throw new Error(
        'Invalid geolocation: expected "blocked", "lat,lon[,accuracy]", or { latitude, longitude, accuracy }',
      );
    }
    lat = parseGeolocationStringField(parts[0], "latitude");
    lon = parseGeolocationStringField(parts[1], "longitude");
    if (parts.length === 3) {
      accuracy = parseGeolocationStringField(parts[2], "accuracy");
    }
  } else if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    const rawLat = raw.latitude !== undefined ? raw.latitude : raw.lat;
    const rawLon = raw.longitude !== undefined ? raw.longitude : raw.lon;
    if (rawLat === undefined || rawLon === undefined) {
      throw new Error("Invalid geolocation: latitude and longitude are required");
    }
    lat = requireGeolocationNumber(rawLat, "latitude");
    lon = requireGeolocationNumber(rawLon, "longitude");
    if (raw.accuracy !== undefined && raw.accuracy !== null) {
      accuracy = requireGeolocationNumber(raw.accuracy, "accuracy");
    }
  } else {
    throw new TypeError(
      'Invalid geolocation: expected "blocked", "lat,lon[,accuracy]", or { latitude, longitude, accuracy }',
    );
  }
  if (!(lat >= -90 && lat <= 90)) {
    throw new RangeError(`Invalid geolocation latitude ${lat}: expected -90..90`);
  }
  if (!(lon >= -180 && lon <= 180)) {
    throw new RangeError(`Invalid geolocation longitude ${lon}: expected -180..180`);
  }
  if (!(accuracy > 0)) {
    throw new RangeError(`Invalid geolocation accuracy ${accuracy}: expected > 0`);
  }
  if (!caps.has("moltskin-geolocation")) {
    throw new Error(
      'Cannot spoof geolocation: kernel lacks required capability "moltskin-geolocation"',
    );
  }
  return `${GEOLOCATION_SPOOF_SWITCH}=${lat.toFixed(6)},${lon.toFixed(6)},${accuracy.toFixed(1)}`;
}

function isGeolocationExtraArg(arg) {
  return (
    arg === GEOLOCATION_BLOCK_SWITCH ||
    arg.startsWith(`${GEOLOCATION_BLOCK_SWITCH}=`) ||
    arg === GEOLOCATION_SPOOF_SWITCH ||
    arg.startsWith(`${GEOLOCATION_SPOOF_SWITCH}=`)
  );
}

function stripGeolocationExtraArgs(extraArgs) {
  const kept = [];
  for (let i = 0; i < extraArgs.length; i++) {
    const arg = extraArgs[i];
    if (isGeolocationExtraArg(arg)) {
      // Also drop a space-separated value paired with a bare --moltskin-geolocation switch.
      if (arg === GEOLOCATION_SPOOF_SWITCH && i + 1 < extraArgs.length && !extraArgs[i + 1].startsWith("--")) {
        i++;
      }
      continue;
    }
    kept.push(arg);
  }
  return kept;
}

const WEBRTC_HANDLING_SWITCHES = [
  "--force-webrtc-ip-handling-policy",
  "--webrtc-ip-handling-policy",
];

function isWebrtcHandlingExtraArg(arg) {
  return WEBRTC_HANDLING_SWITCHES.some((sw) => arg === sw || arg.startsWith(`${sw}=`));
}

function stripWebrtcHandlingExtraArgs(extraArgs) {
  const kept = [];
  for (let i = 0; i < extraArgs.length; i++) {
    const arg = extraArgs[i];
    if (isWebrtcHandlingExtraArg(arg)) {
      // Also drop a space-separated value paired with a bare policy switch.
      if (
        WEBRTC_HANDLING_SWITCHES.includes(arg) &&
        i + 1 < extraArgs.length &&
        !extraArgs[i + 1].startsWith("--")
      ) {
        i++;
      }
      continue;
    }
    kept.push(arg);
  }
  return kept;
}

function buildChromiumArgs(build, profileDir, fp, options, proxyServer) {
  const caps = build.capabilities;
  const headless = Boolean(options.headless);
  const targetOs = String(fp.os_family || "");
  const crossOs = Boolean(targetOs && targetOs !== hostOsFamily());
  const disabledFeatures = ["OmniboxEverywhere"];
  let passthroughExtraArgs = [];
  let extraArgsHaveGeolocation = false;
  if (Array.isArray(options.extraArgs) && options.extraArgs.length > 0) {
    for (const rawArg of options.extraArgs.map(String)) {
      if (rawArg.startsWith("--disable-features=")) {
        for (const feat of rawArg.slice("--disable-features=".length).split(",")) {
          const clean = feat.trim();
          if (clean && !disabledFeatures.includes(clean)) {
            disabledFeatures.push(clean);
          }
        }
      } else {
        if (isGeolocationExtraArg(rawArg)) {
          extraArgsHaveGeolocation = true;
        }
        passthroughExtraArgs.push(rawArg);
      }
    }
  }

  const hasGeolocationOption =
    options.geolocation !== undefined &&
    options.geolocation !== null &&
    !(typeof options.geolocation === "string" && options.geolocation.trim() === "");
  let geolocationFlag = "";
  if (hasGeolocationOption) {
    geolocationFlag = formatGeolocationSwitch(options.geolocation, caps);
    if (extraArgsHaveGeolocation) {
      passthroughExtraArgs = stripGeolocationExtraArgs(passthroughExtraArgs);
    }
  } else if (!extraArgsHaveGeolocation && caps.has("moltskin-block-geolocation")) {
    geolocationFlag = GEOLOCATION_BLOCK_SWITCH;
  }
  const args = [
    `--user-data-dir=${profileDir}`,
    "--no-first-run",
    "--no-default-browser-check",
    `--disable-features=${disabledFeatures.join(",")}`,
    "--remote-debugging-port=0",
    "--hide-crash-restore-bubble",
  ];

  if (!headless) {
    args.push("--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding");
    if (
      hostOsFamily() === "macos" &&
      options.quitOnLastWindowClose !== false &&
      caps.has("moltskin-quit-on-last-window-close")
    ) {
      args.push("--moltskin-quit-on-last-window-close");
    }
  }
  if (caps.has("moltskin-hide-webdriver")) {
    args.push("--moltskin-hide-webdriver");
  }
  if (caps.has("moltskin-port-scan-protection")) {
    args.push("--moltskin-port-scan-protection=1");
  }
  if (geolocationFlag) {
    args.push(geolocationFlag);
  }
  if (caps.has("moltskin-brand")) {
    const major = build.version.split(".")[0] || "159";
    args.push("--moltskin-brand=chrome");
    args.push(`--moltskin-brand-version=${major}.0.0.0`);
    args.push(`--moltskin-brand-full-version=${build.version}`);
  }

  const cleanProxy = String(proxyServer || "").trim();
  if (cleanProxy) {
    args.push(`--proxy-server=${cleanProxy}`);
  }
  let effectiveWebrtcPolicy = cleanProxy ? "proxy" : "standard";
  const rawWebrtcPolicy = options.webrtcPolicy;
  if (rawWebrtcPolicy !== undefined && rawWebrtcPolicy !== null && rawWebrtcPolicy !== "") {
    if (typeof rawWebrtcPolicy !== "string") {
      throw new TypeError("Invalid webrtcPolicy: expected a string");
    }
    effectiveWebrtcPolicy = rawWebrtcPolicy.trim().toLowerCase();
    if (!WEBRTC_POLICIES.has(effectiveWebrtcPolicy)) {
      throw new Error(
        `Unsupported webrtcPolicy: ${JSON.stringify(rawWebrtcPolicy)} (expected standard, proxy, forward, local, or disabled)`,
      );
    }
    passthroughExtraArgs = stripWebrtcHandlingExtraArgs(passthroughExtraArgs);
  }
  let webrtcHandlingPolicy = "";
  if (effectiveWebrtcPolicy === "proxy" || effectiveWebrtcPolicy === "disabled") {
    webrtcHandlingPolicy = "disable_non_proxied_udp";
  } else if (effectiveWebrtcPolicy === "forward") {
    webrtcHandlingPolicy = cleanProxy ? "disable_non_proxied_udp" : "default_public_interface_only";
  } else if (effectiveWebrtcPolicy === "standard" && cleanProxy) {
    webrtcHandlingPolicy = "disable_non_proxied_udp";
  }
  if (webrtcHandlingPolicy) {
    args.push(`--force-webrtc-ip-handling-policy=${webrtcHandlingPolicy}`);
    args.push(`--webrtc-ip-handling-policy=${webrtcHandlingPolicy}`);
  }
  const webrtcIp = String(options.webrtcPublicIp || "").trim();
  if (
    effectiveWebrtcPolicy === "proxy" &&
    webrtcIp &&
    net.isIP(webrtcIp) &&
    caps.has("moltskin-webrtc-public-ip")
  ) {
    args.push(`--moltskin-webrtc-public-ip=${webrtcIp}`);
  }

  const reducedMajor = `${build.version.split(".")[0] || "159"}.0.0.0`;
  let effUserAgent = fp.chromium_user_agent
    ? syncAutoKernelUserAgent(fp.chromium_user_agent, build.version)
    : "";
  if (!effUserAgent && (crossOs || targetOs === "android" || targetOs === "ios")) {
    effUserAgent = defaultTargetReducedUa(targetOs, reducedMajor, fp.chromium_platform || "");
  }
  if (effUserAgent) {
    args.push(`--user-agent=${effUserAgent}`);
  }
  if (fp.chromium_platform && caps.has("moltskin-platform")) {
    args.push(`--moltskin-platform=${fp.chromium_platform}`);
  }
  let effectiveWindowSize = fp.browser_window_size ? String(fp.browser_window_size) : "";
  if (fp.chromium_screen && caps.has("moltskin-screen-metrics")) {
    let screenValue = String(fp.chromium_screen);
    let screenAvail = "";
    if (!screenValue.includes("|") && caps.has("moltskin-screen-avail")) {
      const avail = screenAvailMapFor(targetOs)[screenValue];
      if (avail) {
        screenValue = `${screenValue}|${avail}`;
        screenAvail = avail;
      }
    } else if (screenValue.includes("|")) {
      screenAvail = screenValue.split("|", 2)[1];
    }
    if (effectiveWindowSize && screenAvail && effectiveWindowSize.includes("x") && screenAvail.includes("x")) {
      const [winW, winH] = effectiveWindowSize.split("x").map((part) => Number.parseInt(part, 10));
      const [availW, availH] = screenAvail.split("x").map((part) => Number.parseInt(part, 10));
      if ([winW, winH, availW, availH].every(Number.isFinite)) {
        effectiveWindowSize = `${Math.min(winW, availW)}x${Math.min(winH, availH)}`;
      }
    }
    if (effectiveWindowSize) {
      args.push(`--window-size=${effectiveWindowSize.replace("x", ",")}`);
    }
    args.push(`--moltskin-screen-metrics=${screenValue}`);
    if (caps.has("moltskin-speech-factory-only") && String(fp.chromium_screen).includes("@")) {
      const dprToken = String(fp.chromium_screen).split("@", 2)[1].split("|", 1)[0].trim();
      const dprNum = Number.parseFloat(dprToken);
      if (Number.isFinite(dprNum) && dprNum >= 0.5 && dprNum <= 4.0) {
        args.push(`--force-device-scale-factor=${dprToken}`);
      }
    }
  } else if (effectiveWindowSize) {
    args.push(`--window-size=${effectiveWindowSize.replace("x", ",")}`);
  }
  if (fp.browser_language) {
    const lang = String(fp.browser_language);
    const base = lang.includes("-") ? lang.split("-", 1)[0] : "";
    args.push(`--accept-lang=${base && base !== lang ? `${lang},${base}` : lang}`);
    if (caps.has("moltskin-locale")) {
      args.push(`--moltskin-locale=${lang}`);
    }
  }

  if (
    targetOs === "windows" &&
    (crossOs || fp.browser_language) &&
    caps.has("moltskin-speech-voices")
  ) {
    args.push(`--moltskin-speech-voices=${fp.browser_language || "en-US"}`);
  }
  if (options.speechFactoryOnly && caps.has("moltskin-speech-factory-only")) {
    args.push("--moltskin-speech-factory-only");
  }
  if (crossOs && targetOs === "windows") {
    if (caps.has("moltskin-font-filter")) args.push("--moltskin-font-filter=windows");
  } else if (
    caps.has("moltskin-font-filter") &&
    caps.has("moltskin-font-filter-profiles") &&
    (crossOs || options.restrictLocalFonts) &&
    ["windows", "macos", "linux", "android", "ios"].includes(targetOs)
  ) {
    args.push(`--moltskin-font-filter=${targetOs}`);
  }
  if (crossOs && caps.has("moltskin-cross-os-fonts")) {
    const crossFontsDir = resolveCrossOsFontsDir(build.binary);
    if (crossFontsDir) {
      args.push(`--moltskin-cross-os-fonts-dir=${crossFontsDir}`);
    }
  }
  if (options.restrictLocalFonts && caps.has("moltskin-disable-local-font-access")) {
    args.push("--moltskin-disable-local-font-access");
  }
  const blinkParts = [];
  if (targetOs === "android" || targetOs === "ios") {
    args.push("--touch-events=enabled", "--enable-viewport");
    blinkParts.push("primaryPointerType=2", "availablePointerTypes=2", "primaryHoverType=1", "availableHoverTypes=1");
  } else if (crossOs && targetOs === "macos") {
    args.push("--touch-events=disabled");
    blinkParts.push("primaryPointerType=4", "availablePointerTypes=4", "primaryHoverType=2", "availableHoverTypes=2");
  }
  if (options.blockImages) {
    blinkParts.push("imagesEnabled=false");
  }
  if (blinkParts.length > 0) {
    args.push(`--blink-settings=${blinkParts.join(",")}`);
  }

  if (fp.chromium_webgl && caps.has("moltskin-webgl-info")) {
    const parts = String(fp.chromium_webgl).split("|");
    if (parts.length >= 3) {
      args.push(`--moltskin-webgl-vendor=${parts[1]}`);
      args.push(`--moltskin-webgl-renderer=${parts.slice(2).join("|")}`);
    }
    // Prefer desktop preset metadata when present; infer Android/iOS and other
    // explicit WebGL presets with the same rules as Python _webgpu_profile(#427).
    const webgpu =
      Array.isArray(fp.webgpu) && fp.webgpu.length === 2
        ? fp.webgpu
        : webgpuProfile(fp.chromium_webgl);
    if (webgpu && caps.has("moltskin-webgpu")) {
      args.push(`--moltskin-webgpu-vendor=${webgpu[0]}`);
      args.push(`--moltskin-webgpu-architecture=${webgpu[1]}`);
    }
    if (caps.has("moltskin-webgl-params")) {
      const webglProfile = webglProfileFamily(targetOs, fp.chromium_webgl);
      if (webglProfile) {
        if (caps.has("moltskin-webgl-gpu-families")) {
          args.push(`--moltskin-webgl-profile=${webglProfile}`);
        } else if (crossOs && targetOs === "windows") {
          args.push("--moltskin-webgl-profile=windows");
        }
      }
    }
  } else if (crossOs) {
    const platParts = String(fp.chromium_platform || "").split(":");
    const platArch = platParts.length >= 3 ? platParts[2] : "";
    const defGpu = defaultCrossOsGpu(targetOs, platArch);
    if (defGpu) {
      const [vendor, renderer, gpuVendor, gpuArch, glProfile] = defGpu;
      if (caps.has("moltskin-webgl-info")) {
        args.push(`--moltskin-webgl-vendor=${vendor}`);
        args.push(`--moltskin-webgl-renderer=${renderer}`);
      }
      if (caps.has("moltskin-webgpu")) {
        args.push(`--moltskin-webgpu-vendor=${gpuVendor}`);
        args.push(`--moltskin-webgpu-architecture=${gpuArch}`);
      }
      if (glProfile) {
        if (caps.has("moltskin-webgl-gpu-families")) {
          args.push(`--moltskin-webgl-profile=${glProfile}`);
        } else if (caps.has("moltskin-webgl-params") && targetOs === "windows") {
          args.push("--moltskin-webgl-profile=windows");
        }
      }
    }
  }

  if (fp.chromium_hardware_concurrency && caps.has("moltskin-hardware-profile")) {
    args.push(`--moltskin-hardware-concurrency=${fp.chromium_hardware_concurrency}`);
  }
  if (fp.chromium_device_memory && caps.has("moltskin-hardware-profile")) {
    args.push(`--moltskin-device-memory=${fp.chromium_device_memory}`);
  }
  if (fp.hardware_seed && caps.has("moltskin-hardware-profile")) {
    args.push(`--moltskin-hardware-seed=${fp.hardware_seed}`);
  }
  if (fp.hardware_seed && caps.has("moltskin-media-devices")) {
    args.push(`--moltskin-media-devices=${resolveProfileMediaDevicesArg(profileDir, targetOs, crossOs, fp.chromium_screen, fp)}`);
  }
  if (fp.canvas_noise_seed && caps.has("moltskin-canvas-noise")) {
    args.push(`--moltskin-canvas-noise=${fp.canvas_noise_seed}`);
  }
  if (fp.client_rects_noise_seed && caps.has("moltskin-client-rects-noise")) {
    args.push(`--moltskin-client-rects-noise=${fp.client_rects_noise_seed}`);
  }
  if (fp.audio_noise_seed && caps.has("moltskin-audio-noise")) {
    args.push(`--moltskin-audio-noise=${fp.audio_noise_seed}`);
  }

  // Native zero-DOM toolbar & Dock/Taskbar profile badge
  const rawColor = String(options.badgeColor || "").trim().replace(/^#/, "").toLowerCase();
  if (!headless && rawColor !== "none") {
    const label = String(options.badgeText || options._displayName || "").replace(/[\r\n\t\x00]+/g, " ").trim().slice(0, 32);
    const dock = label.slice(0, 8).trim();
    if (label && caps.has("moltskin-profile-badge")) {
      args.push(`--moltskin-profile-label=${label}`);
      const effColor = rawColor === "plain" || rawColor === "text" || /^[0-9a-f]{6}$/.test(rawColor) ? rawColor : "1e6f63";
      args.push(`--moltskin-badge-color=${effColor}`);
    }
    if (dock && caps.has("moltskin-dock-badge")) {
      if (caps.has("moltskin-profile-badge") || /^[\x20-\x7e]+$/.test(dock)) {
        args.push(`--moltskin-dock-badge=${dock}`);
      }
    }
  }

  if (Array.isArray(options.extensions) && options.extensions.length > 0) {
    const resolvedExts = options.extensions.map((ext) => path.resolve(String(ext)));
    args.push(`--load-extension=${resolvedExts.join(",")}`);
  }
  if (passthroughExtraArgs.length > 0) {
    args.push(...passthroughExtraArgs);
  }
  if (headless) {
    args.push("--headless");
  }

  const urls = Array.isArray(options.startupUrls) ? options.startupUrls.filter(Boolean).map(String) : [];
  if (urls.length > 0) {
    args.push(...urls);
  } else {
    args.push("about:blank");
  }
  return args;
}

function hasExited(child) {
  return child.exitCode != null || child.signalCode != null;
}

async function waitForDevToolsActivePort(profileDir, child, timeoutMs = 20000) {
  const portFile = path.join(profileDir, "DevToolsActivePort");
  const deadline = Date.now() + Math.max(500, timeoutMs);
  while (Date.now() < deadline) {
    if (hasExited(child)) {
      throw new Error(`Moltskin Chromium exited unexpectedly during startup (code=${child.exitCode ?? child.signalCode})`);
    }
    if (fs.existsSync(portFile)) {
      try {
        const lines = fs.readFileSync(portFile, "utf8").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
        if (lines.length >= 2 && /^\d+$/.test(lines[0]) && lines[1].startsWith("/")) {
          const port = Number.parseInt(lines[0], 10);
          if (port >= 1 && port <= 65535) {
            return { port, wsPath: lines[1] };
          }
        }
      } catch {
        // file may still be flushing
      }
    }
    await new Promise((r) => setTimeout(r, 50));
  }
  throw new Error(`Timed out waiting for Chromium DevToolsActivePort in ${profileDir}`);
}

export class MoltskinBrowser {
  constructor({ process: child, profileDir, temporary, port, wsPath, chromiumVersion, capabilities, fingerprint, bridge }) {
    this.process = child;
    this.profileDir = profileDir;
    this._temporary = temporary;
    this.port = port;
    this.wsPath = wsPath;
    this.chromiumVersion = chromiumVersion;
    this.capabilities = capabilities;
    this.fingerprint = fingerprint;
    this._bridge = bridge;
    this._closed = false;
  }

  get pid() {
    return this.process.pid;
  }

  get cdpUrl() {
    return `http://127.0.0.1:${this.port}`;
  }

  get wsUrl() {
    return `ws://127.0.0.1:${this.port}${this.wsPath}`;
  }

  isRunning() {
    return !hasExited(this.process) && !this.process.killed;
  }

  async connectPlaywright(playwright, options = {}) {
    return playwright.chromium.connectOverCDP(this.cdpUrl, options);
  }

  async connectPuppeteer(puppeteer, options = {}) {
    return puppeteer.connect({ browserWSEndpoint: this.wsUrl, ...options });
  }

  async close(timeoutMs = 10000) {
    if (this._closed) return;
    this._closed = true;
    try {
      if (!hasExited(this.process)) {
        const exited = new Promise((resolve) => this.process.once("exit", resolve));
        const stopSignal = process.platform === "win32" ? "SIGTERM" : "SIGINT";
        try {
          this.process.kill(stopSignal);
        } catch {
          // ignore
        }
        let timer;
        try {
          await Promise.race([exited, new Promise((resolve) => { timer = setTimeout(resolve, timeoutMs); })]);
        } finally {
          clearTimeout(timer);
        }
        if (!hasExited(this.process)) {
          try {
            this.process.kill("SIGKILL");
          } catch {
            // ignore
          }
        }
      }
    } finally {
      if (this._bridge) {
        try {
          await this._bridge.close();
        } catch {
          // ignore
        }
        this._bridge = null;
      }
      if (this._temporary) {
        try {
          fs.rmSync(this.profileDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 120 });
        } catch {
          // ignore Windows EBUSY leftover lock on temp dir
        }
      }
    }
  }

  async [Symbol.asyncDispose]() {
    await this.close();
  }
}

export async function launchBrowser(options = {}) {
  const build = await ensureKernel(options.kernelVersion || "", {
    autoInstall: options.autoInstall !== false,
    showProgress: options.showProgress !== false,
  });
  const { profileDir, temporary, displayName } = resolveProfileDir(options.profile);
  let bridge = null;
  let child = null;

  try {
    // Refuse to touch a profile owned by a live Chromium instance; only stale
    // Singleton* locks are cleaned (mirrors Python chromium_owns_directory).
    await assertProfileUnlocked(profileDir);
    await cleanupStaleChromiumLocks(profileDir);
    const resolved = await resolveProxy(options.proxy || "");
    bridge = resolved.bridge;
    const fp = loadOrCreateFingerprint(profileDir, {
      osFamily: options.osFamily || "auto",
      chromiumVersion: build.version,
      seed: options.seed,
      language: options.language,
      timezone: options.timezone,
      windowSize: options.windowSize,
    });

    const args = buildChromiumArgs(
      build,
      profileDir,
      fp,
      { ...options, _displayName: displayName },
      resolved.proxyServer,
    );
    persistProfileMediaChassisPin(
      profileDir,
      String(fp.os_family || ""),
      fp.chromium_screen,
      fp.chromium_webgl,
      args,
    );
    const env = fp.browser_timezone ? { ...process.env, TZ: fp.browser_timezone } : process.env;
    // A previous run's port file can satisfy the readiness check before Chromium rewrites it.
    // Re-check profile ownership first so a concurrent live instance's port file is never removed.
    await prepareDevToolsActivePort(profileDir);
    child = spawn(build.binary, args, {
      stdio: "ignore",
      env,
      detached: false,
    });
    // A window may be closed by the user without calling the SDK's close().
    if (bridge) child.once("exit", () => { void bridge.close().catch(() => {}); });

    const { port, wsPath } = await waitForDevToolsActivePort(profileDir, child, options.cdpTimeoutMs || 20000);
    return new MoltskinBrowser({
      process: child,
      profileDir,
      temporary,
      port,
      wsPath,
      chromiumVersion: build.version,
      capabilities: build.capabilities,
      fingerprint: fp,
      bridge,
    });
  } catch (err) {
    if (child && !hasExited(child)) {
      try {
        child.kill("SIGKILL");
      } catch {
        // ignore
      }
    }
    if (bridge) {
      try {
        await bridge.close();
      } catch {
        // ignore
      }
    }
    if (temporary) {
      fs.rmSync(profileDir, { recursive: true, force: true });
    }
    throw err;
  }
}

export {
  buildChromiumArgs as _buildChromiumArgs,
  resolveMediaDevicesArg as _resolveMediaDevicesArg,
  resolveProfileDir as _resolveProfileDir,
  syncAutoKernelUserAgent as _syncAutoKernelUserAgent,
  webglProfileFamily as _webglProfileFamily,
  webgpuProfile as _webgpuProfile,
  parseSingletonLockTarget as _parseSingletonLockTarget,
  classifySingletonLockOwner as _classifySingletonLockOwner,
  chromiumOwnsDirectory as _chromiumOwnsDirectory,
  cleanupStaleChromiumLocks as _cleanupStaleChromiumLocks,
  prepareDevToolsActivePort as _prepareDevToolsActivePort,
  SCREEN_AVAIL_BY_OS as _SCREEN_AVAIL_BY_OS,
};
