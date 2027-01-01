import assert from "node:assert/strict";
import childProcess from "node:child_process";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { EventEmitter } from "node:events";

import { _buildChromiumArgs, _resolveMediaDevicesArg, launchBrowser, MoltskinBrowser } from "../src/launcher.mjs";

test("restarting a profile waits for the new browser's DevToolsActivePort", async () => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "moltskin-restart-"));
  const portFile = path.join(profile, "DevToolsActivePort");
  const { execFileSync, spawn } = childProcess;
  const originalEnv = process.env;
  try {
    fs.writeFileSync(portFile, "43209\n/devtools/browser/previous\n");
    // Stub both the kernel probe and launch so no Chromium install is needed.
    process.env = { ...originalEnv, MOLTSKIN_DATA_DIR: profile, MOLTSKIN_CHROMIUM_BINARY: process.execPath };
    childProcess.execFileSync = () => "Chromium 159.0.8154.113\nmoltskin-disable-local-font-access\n";
    childProcess.spawn = () => {
      assert.equal(fs.existsSync(portFile), false, "stale port file still present at spawn");
      fs.writeFileSync(portFile, "43210\n/devtools/browser/current\n");
      return { exitCode: null, signalCode: null };
    };
    syncBuiltinESMExports();

    const browser = await launchBrowser({ profile, autoInstall: false });
    assert.equal(browser.cdpUrl, "http://127.0.0.1:43210");
    assert.equal(browser.wsUrl, "ws://127.0.0.1:43210/devtools/browser/current");
  } finally {
    Object.assign(childProcess, { execFileSync, spawn });
    syncBuiltinESMExports();
    process.env = originalEnv;
    fs.rmSync(profile, { recursive: true, force: true });
  }
});

test("buildChromiumArgs aligns cross-OS and stealth flags with Python launcher (#376)", () => {
  const fullCaps = new Set([
    "moltskin-hide-webdriver",
    "moltskin-webrtc-public-ip",
    "moltskin-screen-metrics",
    "moltskin-speech-voices",
    "moltskin-speech-factory-only",
    "moltskin-font-filter",
    "moltskin-font-filter-profiles",
    "moltskin-cross-os-fonts",
    "moltskin-media-devices",
    "moltskin-hardware-profile",
    "moltskin-webgl-info",
    "moltskin-webgl-params",
    "moltskin-webgl-gpu-families",
    "moltskin-webgpu",
  ]);
  const build = { binary: "/fake/chrome", version: "159.0.8154.113", capabilities: fullCaps };

  // Same-OS Windows with explicit language emits --moltskin-speech-voices and --moltskin-media-devices=native (no noise)
  const winArgs = _buildChromiumArgs(
    build,
    "/tmp/pf_test",
    { os_family: "windows", browser_language: "en-US", hardware_seed: 42, chromium_screen: "1920x1080x24@2" },
    { speechFactoryOnly: true, webrtcPublicIp: "203.0.113.5" },
    "",
  );
  assert.ok(winArgs.includes("--moltskin-speech-voices=en-US"));
  assert.ok(winArgs.includes("--moltskin-speech-factory-only"));
  assert.ok(winArgs.includes("--moltskin-webrtc-public-ip=203.0.113.5"));
  assert.ok(winArgs.includes("--force-device-scale-factor=2"));
  assert.deepEqual(
    winArgs.filter((a) => a.startsWith("--disable-features=")),
    ["--disable-features=OmniboxEverywhere"],
  );

  // Caller extraArgs --disable-features merges into a single switch without clobbering OmniboxEverywhere (#400)
  const mergedFeatArgs = _buildChromiumArgs(
    build,
    "/tmp/pf_test",
    { os_family: "windows", hardware_seed: 42 },
    { extraArgs: ["--disable-features=Translate,OmniboxEverywhere,CustomFeat", "--mute-audio"] },
    "",
  );
  assert.deepEqual(
    mergedFeatArgs.filter((a) => a.startsWith("--disable-features=")),
    ["--disable-features=OmniboxEverywhere,Translate,CustomFeat"],
  );
  assert.ok(mergedFeatArgs.includes("--mute-audio"));
  if (process.platform === "win32") {
    assert.ok(winArgs.includes("--moltskin-media-devices=native"));
  } else {
    assert.ok(winArgs.includes("--moltskin-media-devices=virtual:laptop"));
  }

  // Invalid IP is ignored
  const badIpArgs = _buildChromiumArgs(
    build,
    "/tmp/pf_test",
    { os_family: "windows", hardware_seed: 42 },
    { webrtcPublicIp: "not-an-ip" },
    "",
  );
  assert.ok(!badIpArgs.some((a) => a.startsWith("--moltskin-webrtc-public-ip=")));

  // Cross-OS macOS persona gets touch-events=disabled, fine pointer, default GPU fallback, virtual media devices
  if (process.platform !== "darwin") {
    const macArgs = _buildChromiumArgs(
      build,
      "/tmp/pf_test",
      { os_family: "macos", chromium_platform: "macos:15.3:arm64", hardware_seed: 99, chromium_screen: "1440x900x24@2" },
      {},
      "",
    );
    assert.ok(macArgs.includes("--touch-events=disabled"));
    assert.ok(macArgs.some((a) => a.startsWith("--blink-settings=") && a.includes("primaryPointerType=4")));
    assert.ok(macArgs.includes("--moltskin-media-devices=virtual:laptop"));
    assert.ok(macArgs.includes("--moltskin-webgl-profile=macos-apple"));
    assert.ok(macArgs.some((a) => a.startsWith("--moltskin-cross-os-fonts-dir=")));
  }

  // Android persona emits android font filter
  const andArgs = _buildChromiumArgs(
    build,
    "/tmp/pf_test",
    { os_family: "android", hardware_seed: 7 },
    {},
    "",
  );
  assert.ok(andArgs.includes("--moltskin-font-filter=android"));
  assert.ok(andArgs.includes("--moltskin-media-devices=virtual:mobile"));
  assert.ok(andArgs.includes("--moltskin-webgl-profile=android-mali"));
});

test("resolveMediaDevicesArg uses chromium_webgl to classify desktop GPU chassis at 1080p (#411)", () => {
  const RTX_3060 =
    "NVIDIA GeForce RTX 3060|Google Inc. (NVIDIA)|ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const RTX_3060_LAPTOP =
    "NVIDIA GeForce RTX 3060 Laptop GPU|Google Inc. (NVIDIA)|ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Laptop GPU (0x00002520) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const RTX_3060_MAX_Q =
    "NVIDIA GeForce RTX 3060 Max-Q|Google Inc. (NVIDIA)|ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 with Max-Q Design (0x00002520) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const IRIS_XE =
    "Intel Iris Xe|Google Inc. (Intel)|ANGLE (Intel, Intel(R) Iris(R) Xe Graphics (0x00009A49) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const UHD_620 =
    "Intel UHD Graphics 620|Google Inc. (Intel)|ANGLE (Intel, Intel(R) UHD Graphics 620 (0x00003EA0) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const UHD_630 =
    "Intel UHD 630|Google Inc. (Intel)|ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E9B) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const UHD_770 =
    "Intel UHD 770|Google Inc. (Intel)|ANGLE (Intel, Intel(R) UHD Graphics 770 (0x00004680) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const RADEON_RX_6700_XT =
    "AMD Radeon RX 6700 XT|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon RX 6700 XT (0x000073DF) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const RADEON_RX_6800M =
    "AMD Radeon RX 6800M|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon RX 6800M (0x000073D5) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const RADEON_RX_6700M =
    "AMD Radeon RX 6700M|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon RX 6700M (0x000073DF) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const RADEON_GRAPHICS =
    "AMD Radeon(TM) Graphics|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon(TM) Graphics (0x00001638) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const RADEON_780M =
    "AMD Radeon 780M|Google Inc. (AMD)|ANGLE (AMD, AMD Radeon 780M Graphics (0x000015BF) Direct3D11 vs_5_0 ps_5_0, D3D11)";

  const resolve = (targetOs, crossOs, screen, webgl = "", noise = false) =>
    _resolveMediaDevicesArg(targetOs, crossOs, screen, {
      chromium_webgl: webgl,
      canvas_noise_seed: noise ? 123 : 0,
    });

  // Desktop discrete / desktop iGPU + 1080p-class screen at DPR 1 or 1.25 -> desktop
  assert.equal(resolve("windows", true, "1920x1080x24@1|1920x1040", RTX_3060), "virtual:desktop");
  assert.equal(resolve("windows", true, "1920x1080x24@1.25", RTX_3060), "virtual:desktop");
  assert.equal(resolve("linux", true, "2048x1152x24@1.25", UHD_770), "virtual:desktop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", UHD_630), "virtual:desktop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", RADEON_RX_6700_XT), "virtual:desktop");

  // Laptop/mobile GPU tokens win over desktop RTX/GTX tokens
  assert.equal(resolve("windows", true, "1920x1080x24@1", RTX_3060_LAPTOP), "virtual:laptop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", RTX_3060_MAX_Q), "virtual:laptop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", IRIS_XE), "virtual:laptop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", UHD_620), "virtual:laptop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", RADEON_GRAPHICS), "virtual:laptop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", RADEON_780M), "virtual:laptop");
  // AMD Radeon RX mobile GPUs (M suffix) stay laptop and win over desktop Radeon RX tokens
  assert.equal(resolve("windows", true, "1920x1080x24@1", RADEON_RX_6800M), "virtual:laptop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", RADEON_RX_6700M), "virtual:laptop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", RADEON_RX_6700_XT), "virtual:desktop");

  // Non-desktop-realistic screens fall back to the legacy behavior
  assert.equal(resolve("windows", true, "1366x768x24@1", RTX_3060), "virtual:laptop");
  assert.equal(resolve("windows", true, "1920x1080x24@2", RTX_3060), "virtual:laptop");
  assert.equal(resolve("windows", true, "1920x1080", RTX_3060), "virtual:laptop");

  // Legacy desktop-only dims, macOS table, mobile targets, native gate, and noise
  assert.equal(resolve("windows", true, "2560x1440x24@2", RTX_3060_LAPTOP), "virtual:desktop");
  assert.equal(resolve("windows", true, "1920x1080x24@1", ""), "virtual:laptop");
  assert.equal(resolve("macos", true, "1440x900x24@2", RTX_3060), "virtual:laptop");
  assert.equal(resolve("macos", true, "1920x1080x24@1", RTX_3060), "virtual:desktop");
  assert.equal(resolve("android", true, "412x915x24@2.625", RTX_3060), "virtual:mobile");
  assert.equal(resolve("ios", true, "393x852x24@3"), "virtual:mobile");
  assert.equal(resolve("windows", false, "1920x1080x24@1", RTX_3060), "native");
  assert.equal(resolve("windows", false, "1920x1080x24@1", RTX_3060, true), "virtual:desktop");
});

test("buildChromiumArgs emits desktop media devices for a 1080p desktop GPU preset (#411)", () => {
  const caps = new Set(["moltskin-media-devices", "moltskin-hardware-profile"]);
  const build = { binary: "/fake/chrome", version: "159.0.8154.113", capabilities: caps };
  const RTX_3060 =
    "NVIDIA GeForce RTX 3060|Google Inc. (NVIDIA)|ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const RTX_3060_LAPTOP =
    "NVIDIA GeForce RTX 3060 Laptop GPU|Google Inc. (NVIDIA)|ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Laptop GPU (0x00002520) Direct3D11 vs_5_0 ps_5_0, D3D11)";
  const baseFp = {
    os_family: "windows",
    chromium_platform: "windows:15.0.0:x86_64",
    hardware_seed: 42,
    canvas_noise_seed: 123,
    chromium_screen: "1920x1080x24@1|1920x1040",
  };
  const desktopArgs = _buildChromiumArgs(
    build,
    "/tmp/pf_desktop",
    { ...baseFp, chromium_webgl: RTX_3060 },
    {},
    "",
  );
  assert.ok(desktopArgs.includes("--moltskin-media-devices=virtual:desktop"));
  const laptopArgs = _buildChromiumArgs(
    build,
    "/tmp/pf_laptop",
    { ...baseFp, chromium_webgl: RTX_3060_LAPTOP },
    {},
    "",
  );
  assert.ok(laptopArgs.includes("--moltskin-media-devices=virtual:laptop"));
  const smallScreenArgs = _buildChromiumArgs(
    build,
    "/tmp/pf_small",
    { ...baseFp, chromium_webgl: RTX_3060, chromium_screen: "1366x768x24@1" },
    {},
    "",
  );
  assert.ok(smallScreenArgs.includes("--moltskin-media-devices=virtual:laptop"));
});

test("MoltskinBrowser.close() sends SIGINT on POSIX and SIGTERM on Windows (#373)", async () => {
  const origDesc = Object.getOwnPropertyDescriptor(process, "platform");
  try {
    for (const [plat, expectedSig] of [
      ["linux", "SIGINT"],
      ["darwin", "SIGINT"],
      ["win32", "SIGTERM"],
    ]) {
      Object.defineProperty(process, "platform", { value: plat, configurable: true });
      const signals = [];
      const child = new EventEmitter();
      child.exitCode = null;
      child.signalCode = null;
      child.killed = false;
      child.kill = (sig) => {
        signals.push(sig);
        child.exitCode = 0;
        queueMicrotask(() => child.emit("exit", 0, null));
      };
      const browser = new MoltskinBrowser({ process: child, profileDir: "", temporary: false });
      await browser.close();
      assert.deepEqual(signals, [expectedSig], `expected ${expectedSig} on ${plat}`);
    }
  } finally {
    if (origDesc) Object.defineProperty(process, "platform", origDesc);
  }
});
