import assert from "node:assert/strict";
import childProcess from "node:child_process";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { EventEmitter } from "node:events";

import {
  _buildChromiumArgs,
  _classifySingletonLockOwner,
  _cleanupStaleChromiumLocks,
  _chromiumOwnsDirectory,
  _parseSingletonLockTarget,
  _prepareDevToolsActivePort,
  _resolveMediaDevicesArg,
  _syncAutoKernelUserAgent,
  _webglProfileFamily,
  _webgpuProfile,
  launchBrowser,
  MoltskinBrowser,
} from "../src/launcher.mjs";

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

  // Same-OS Windows with explicit language and proxy WebRTC policy emits speech, media, and public IP flags
  const winArgs = _buildChromiumArgs(
    build,
    "/tmp/pf_test",
    { os_family: "windows", browser_language: "en-US", hardware_seed: 42, chromium_screen: "1920x1080x24@2" },
    { speechFactoryOnly: true, webrtcPolicy: "proxy", webrtcPublicIp: "203.0.113.5" },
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

  // Invalid IP is ignored under the proxy policy
  const badIpArgs = _buildChromiumArgs(
    build,
    "/tmp/pf_test",
    { os_family: "windows", hardware_seed: 42 },
    { webrtcPolicy: "proxy", webrtcPublicIp: "not-an-ip" },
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

  // Existing pre-upgrade profile directory (already contains Default/Preferences) stays frozen on virtual:laptop
  // unless its fingerprint signature explicitly changes after pinning.
  const legacyDir = fs.mkdtempSync(path.join(os.tmpdir(), "moltskin-legacy-chassis-"));
  try {
    fs.mkdirSync(path.join(legacyDir, "Default"), { recursive: true });
    fs.writeFileSync(path.join(legacyDir, "Default", "Preferences"), "{}");
    const legacyArgs = _buildChromiumArgs(
      build,
      legacyDir,
      { ...baseFp, chromium_webgl: RTX_3060 },
      {},
      "",
    );
    assert.ok(legacyArgs.includes("--moltskin-media-devices=virtual:laptop"));
  } finally {
    fs.rmSync(legacyDir, { recursive: true, force: true });
  }
});

test("buildChromiumArgs geolocation defaults, blocking, spoofing and extraArgs precedence (#409)", () => {
  const geoBuild = {
    binary: "/fake/chrome",
    version: "159.0.8154.113",
    capabilities: new Set([
      "moltskin-block-geolocation",
      "moltskin-geolocation",
      "moltskin-webrtc-public-ip",
    ]),
  };
  const geoArgs = (options = {}, capabilities = geoBuild.capabilities) =>
    _buildChromiumArgs(
      { ...geoBuild, capabilities },
      "/tmp/pf_test",
      {},
      options,
      "",
    );
  const spoofArgs = (args) => args.filter((a) => a === "--moltskin-block-geolocation" || a.startsWith("--moltskin-geolocation"));

  // Omitted geolocation preserves the safe default block.
  assert.deepEqual(spoofArgs(geoArgs({})), ["--moltskin-block-geolocation"]);
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: null })), ["--moltskin-block-geolocation"]);
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: "   " })), ["--moltskin-block-geolocation"]);
  // Explicit "blocked" (case-insensitive, trimmed) emits only the block switch.
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: "blocked" })), ["--moltskin-block-geolocation"]);
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: " BLOCKED " })), ["--moltskin-block-geolocation"]);

  // String "lat,lon[,accuracy]" with default accuracy (25.0) and 6/6/1 decimal formatting.
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: "37.7749,-122.4194" })), [
    "--moltskin-geolocation=37.774900,-122.419400,25.0",
  ]);
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: " 35.6762 , 139.6503 , 21.5 " })), [
    "--moltskin-geolocation=35.676200,139.650300,21.5",
  ]);
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: "90,180,0.1" })), [
    "--moltskin-geolocation=90.000000,180.000000,0.1",
  ]);
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: "-90,-180,100000" })), [
    "--moltskin-geolocation=-90.000000,-180.000000,100000.0",
  ]);

  // Object form with latitude/longitude (or lat/lon aliases), optional accuracy defaulting to 25.0.
  assert.deepEqual(
    spoofArgs(geoArgs({ geolocation: { latitude: 40.7128, longitude: -74.006, accuracy: 30 } })),
    ["--moltskin-geolocation=40.712800,-74.006000,30.0"],
  );
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: { lat: 51.5074, lon: -0.1278 } })), [
    "--moltskin-geolocation=51.507400,-0.127800,25.0",
  ]);
  assert.deepEqual(
    spoofArgs(geoArgs({ geolocation: { latitude: 0, longitude: 0, accuracy: null } })),
    ["--moltskin-geolocation=0.000000,0.000000,25.0"],
  );

  // extraArgs geolocation switches are honored without duplicating the default block.
  assert.deepEqual(spoofArgs(geoArgs({ extraArgs: ["--moltskin-geolocation=1.5,2.5,10"] })), [
    "--moltskin-geolocation=1.5,2.5,10",
  ]);
  assert.deepEqual(spoofArgs(geoArgs({ extraArgs: ["--moltskin-block-geolocation"] })), [
    "--moltskin-block-geolocation",
  ]);

  // Explicit options.geolocation takes precedence and removes conflicting extraArgs switches.
  const overrideSpoof = geoArgs({
    geolocation: "10,20,30",
    extraArgs: ["--moltskin-block-geolocation", "--moltskin-geolocation=1,2,3", "--mute-audio"],
  });
  assert.deepEqual(spoofArgs(overrideSpoof), ["--moltskin-geolocation=10.000000,20.000000,30.0"]);
  assert.ok(overrideSpoof.includes("--mute-audio"));
  const overrideBlock = geoArgs({
    geolocation: "blocked",
    extraArgs: ["--moltskin-geolocation=1,2,3"],
  });
  assert.deepEqual(spoofArgs(overrideBlock), ["--moltskin-block-geolocation"]);
  // Bare space-separated "--moltskin-geolocation <value>" pairs in extraArgs are stripped too.
  const overrideSpacedSpoof = geoArgs({
    geolocation: "10,20,30",
    extraArgs: ["--moltskin-geolocation", "1,2,3", "--mute-audio"],
  });
  assert.deepEqual(spoofArgs(overrideSpacedSpoof), ["--moltskin-geolocation=10.000000,20.000000,30.0"]);
  assert.ok(!overrideSpacedSpoof.includes("1,2,3"));
  assert.ok(overrideSpacedSpoof.includes("--mute-audio"));
  const overrideSpacedBlock = geoArgs({
    geolocation: "blocked",
    extraArgs: ["--moltskin-geolocation", "1,2,3", "--mute-audio"],
  });
  assert.deepEqual(spoofArgs(overrideSpacedBlock), ["--moltskin-block-geolocation"]);
  assert.ok(!overrideSpacedBlock.includes("1,2,3"));
  assert.ok(overrideSpacedBlock.includes("--mute-audio"));

  // Omitted geolocation keeps capability-gated default block behavior.
  const blockOnlyCaps = new Set(["moltskin-block-geolocation"]);
  assert.deepEqual(spoofArgs(geoArgs({}, blockOnlyCaps)), ["--moltskin-block-geolocation"]);
  const spoofOnlyCaps = new Set(["moltskin-geolocation"]);
  assert.deepEqual(spoofArgs(geoArgs({}, spoofOnlyCaps)), []);
  // Explicit geolocation requires the matching kernel capability and throws otherwise.
  assert.throws(
    () => geoArgs({ geolocation: "37.7749,-122.4194" }, blockOnlyCaps),
    /moltskin-geolocation/,
  );
  assert.throws(
    () => geoArgs({ geolocation: { latitude: 37.7749, longitude: -122.4194 } }, blockOnlyCaps),
    /moltskin-geolocation/,
  );
  assert.throws(
    () =>
      geoArgs(
        { geolocation: "37.7749,-122.4194", extraArgs: ["--moltskin-block-geolocation"] },
        blockOnlyCaps,
      ),
    /moltskin-geolocation/,
  );
  assert.throws(() => geoArgs({ geolocation: "blocked" }, spoofOnlyCaps), /moltskin-block-geolocation/);
  assert.throws(() => geoArgs({ geolocation: "blocked" }, new Set()), /moltskin-block-geolocation/);
  assert.deepEqual(spoofArgs(geoArgs({ geolocation: "37.7749,-122.4194" }, spoofOnlyCaps)), [
    "--moltskin-geolocation=37.774900,-122.419400,25.0",
  ]);

  // Invalid geolocation values throw instead of emitting malformed or unsafe flags.
  const badGeolocations = [
    "90.0001,0",
    "-91,0",
    "0,180.0001",
    "0,-181",
    "122.4194,-37.7749", // reversed latitude/longitude string
    "37.7749",
    "1,2,3,4",
    "abc,0",
    ",0",
    "1,,3",
    "1,2,0",
    "1,2,-5",
    "1,2,NaN",
    "1,2,Infinity",
    "1,2,0x10",
    { latitude: "37.7749", longitude: -122.4194 }, // object fields must be numbers
    { latitude: NaN, longitude: 0 },
    { latitude: 0, longitude: Infinity },
    { latitude: 0, longitude: 0, accuracy: 0 },
    { latitude: 0, longitude: 0, accuracy: -1 },
    { latitude: 0, longitude: 0, accuracy: NaN },
    { latitude: 0, longitude: 0, accuracy: "25" },
    { latitude: 90.1, longitude: 0 },
    { latitude: 0, longitude: -180.1 },
    { lat: 10 },
    { lon: 10 },
    true,
    123,
    [],
  ];
  for (const value of badGeolocations) {
    assert.throws(() => geoArgs({ geolocation: value }), /geolocation/i, `expected rejection for ${JSON.stringify(value)}`);
  }
});

test("buildChromiumArgs webrtcPolicy maps five modes to Python standalone flags (#409)", () => {
  const webrtcBuild = {
    binary: "/fake/chrome",
    version: "159.0.8154.113",
    capabilities: new Set(["moltskin-block-geolocation", "moltskin-webrtc-public-ip"]),
  };
  const webrtcArgs = (options = {}, proxyServer = "") =>
    _buildChromiumArgs(webrtcBuild, "/tmp/pf_test", {}, options, proxyServer);
  const webrtcFlags = (args) => args.filter((a) => a.includes("webrtc-ip-handling-policy"));
  const handling = (args) => {
    const flags = webrtcFlags(args);
    assert.equal(flags.length, flags.length ? 2 : 0, `expected paired policy switches, got ${JSON.stringify(flags)}`);
    const values = new Set(flags.map((a) => a.split("=")[1]));
    if (flags.length) {
      assert.equal(values.size, 1, `conflicting policy switches: ${JSON.stringify(flags)}`);
    }
    return flags.length ? [...values][0] : "";
  };
  const proxy = "http://127.0.0.1:8080";

  // Omitted policy keeps existing defaults: direct = standard (no flags), proxy = proxy policy (disable UDP).
  assert.equal(handling(webrtcArgs({})), "");
  assert.ok(!webrtcArgs({}).some((a) => a.startsWith("--proxy-server=")));
  assert.equal(handling(webrtcArgs({}, proxy)), "disable_non_proxied_udp");
  assert.ok(webrtcArgs({}, proxy).includes(`--proxy-server=${proxy}`));

  // All five explicit policies, direct and proxied.
  for (const [policy, expectedDirect, expectedProxy] of [
    ["standard", "", "disable_non_proxied_udp"],
    ["proxy", "disable_non_proxied_udp", "disable_non_proxied_udp"],
    ["forward", "default_public_interface_only", "disable_non_proxied_udp"],
    ["local", "", ""],
    ["disabled", "disable_non_proxied_udp", "disable_non_proxied_udp"],
  ]) {
    assert.equal(handling(webrtcArgs({ webrtcPolicy: policy })), expectedDirect, `${policy} direct`);
    const proxied = webrtcArgs({ webrtcPolicy: policy }, proxy);
    assert.equal(handling(proxied), expectedProxy, `${policy} proxied`);
    assert.ok(proxied.includes(`--proxy-server=${proxy}`), `${policy} keeps proxy-server`);
  }

  // Case normalization plus empty-string/null/undefined omission default.
  assert.equal(handling(webrtcArgs({ webrtcPolicy: " Forward " })), "default_public_interface_only");
  assert.equal(handling(webrtcArgs({ webrtcPolicy: "" })), "");
  assert.equal(handling(webrtcArgs({ webrtcPolicy: "" }, proxy)), "disable_non_proxied_udp");
  assert.equal(handling(webrtcArgs({ webrtcPolicy: undefined }, proxy)), "disable_non_proxied_udp");
  assert.equal(handling(webrtcArgs({ webrtcPolicy: null })), "");

  // Whitespace-only policy values are invalid (matching Python), not treated as omitted.
  for (const value of [" ", "  ", "\t\n"]) {
    assert.throws(() => webrtcArgs({ webrtcPolicy: value }), /webrtcPolicy/i, `expected rejection for ${JSON.stringify(value)}`);
    assert.throws(() => webrtcArgs({ webrtcPolicy: value }, proxy), /webrtcPolicy/i);
  }

  // Invalid policy names or types throw before launch.
  for (const value of ["bogus", "auto", "none", 42, true, {}, []]) {
    assert.throws(() => webrtcArgs({ webrtcPolicy: value }), /webrtcPolicy/i, `expected rejection for ${JSON.stringify(value)}`);
    assert.throws(() => webrtcArgs({ webrtcPolicy: value }, proxy), /webrtcPolicy/i);
  }

  // Explicit webrtcPolicy overrides conflicting handling-policy switches in extraArgs.
  const overridePolicy = webrtcArgs(
    {
      webrtcPolicy: "local",
      extraArgs: [
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--mute-audio",
      ],
    },
    proxy,
  );
  assert.equal(handling(overridePolicy), "");
  assert.ok(overridePolicy.includes("--mute-audio"));
  const overrideSpacedPolicy = webrtcArgs({
    webrtcPolicy: "disabled",
    extraArgs: ["--webrtc-ip-handling-policy", "default_public_interface_only", "--mute-audio"],
  });
  assert.equal(handling(overrideSpacedPolicy), "disable_non_proxied_udp");
  assert.ok(!overrideSpacedPolicy.includes("default_public_interface_only"));
  assert.ok(overrideSpacedPolicy.includes("--mute-audio"));

  // webrtcPublicIp is emitted only when the effective policy is "proxy":
  // explicit proxy (direct or proxied) and proxy defaulted via a configured proxy.
  for (const [options, proxyServer] of [
    [{ webrtcPolicy: "proxy", webrtcPublicIp: " 203.0.113.5 " }, ""],
    [{ webrtcPolicy: "proxy", webrtcPublicIp: " 203.0.113.5 " }, proxy],
    [{ webrtcPublicIp: "203.0.113.5" }, proxy],
  ]) {
    assert.ok(
      webrtcArgs(options, proxyServer).includes("--moltskin-webrtc-public-ip=203.0.113.5"),
      `expected public IP for ${JSON.stringify(options)} proxy=${proxyServer || "(none)"}`,
    );
  }
  // Direct standard, explicit standard (direct/proxied), forward (direct/proxied),
  // local (direct/proxied), and disabled (direct/proxied) never emit the public-IP switch.
  for (const [options, proxyServer] of [
    [{ webrtcPublicIp: "203.0.113.5" }, ""],
    [{ webrtcPolicy: "standard", webrtcPublicIp: "203.0.113.5" }, ""],
    [{ webrtcPolicy: "standard", webrtcPublicIp: "203.0.113.5" }, proxy],
    [{ webrtcPolicy: "forward", webrtcPublicIp: "203.0.113.5" }, ""],
    [{ webrtcPolicy: "forward", webrtcPublicIp: "203.0.113.5" }, proxy],
    [{ webrtcPolicy: "local", webrtcPublicIp: "203.0.113.5" }, ""],
    [{ webrtcPolicy: "local", webrtcPublicIp: "203.0.113.5" }, proxy],
    [{ webrtcPolicy: "disabled", webrtcPublicIp: "203.0.113.5" }, ""],
    [{ webrtcPolicy: "disabled", webrtcPublicIp: "203.0.113.5" }, proxy],
  ]) {
    assert.ok(
      !webrtcArgs(options, proxyServer).some((a) => a.startsWith("--moltskin-webrtc-public-ip=")),
      `unexpected public IP for ${JSON.stringify(options)} proxy=${proxyServer || "(none)"}`,
    );
  }
  // Invalid IP is still ignored under proxy policy; missing capability also suppresses it.
  assert.ok(
    !webrtcArgs({ webrtcPolicy: "proxy", webrtcPublicIp: "not-an-ip" }).some((a) =>
      a.startsWith("--moltskin-webrtc-public-ip="),
    ),
  );
  const noIpCapBuild = { ...webrtcBuild, capabilities: new Set(["moltskin-block-geolocation"]) };
  assert.ok(
    !_buildChromiumArgs(
      noIpCapBuild,
      "/tmp/pf_test",
      {},
      { webrtcPolicy: "proxy", webrtcPublicIp: "203.0.113.5" },
      proxy,
    ).some((a) => a.startsWith("--moltskin-webrtc-public-ip=")),
  );
});

test("buildChromiumArgs maps Android/iOS explicit WebGL/WebGPU profiles and syncs future-kernel UA (#427)", () => {
  const caps = new Set([
    "moltskin-hide-webdriver",
    "moltskin-port-scan-protection",
    "moltskin-block-geolocation",
    "moltskin-brand",
    "moltskin-platform",
    "moltskin-screen-metrics",
    "moltskin-screen-avail",
    "moltskin-webgl-info",
    "moltskin-webgl-params",
    "moltskin-webgl-gpu-families",
    "moltskin-webgpu",
    "moltskin-hardware-profile",
    "moltskin-media-devices",
    "moltskin-locale",
    "moltskin-speech-voices",
    "moltskin-speech-factory-only",
    "moltskin-font-filter",
    "moltskin-font-filter-profiles",
    "moltskin-cross-os-fonts",
    "moltskin-disable-local-font-access",
  ]);
  const build159 = { binary: "/fake/chrome", version: "159.0.8154.113", capabilities: caps };
  const build160 = { binary: "/fake/chrome", version: "160.0.9000.1", capabilities: caps };
  const buildArgs = (build, fp, options = {}) =>
    _buildChromiumArgs(build, "/tmp/pf_427", fp, { headless: true, ...options }, "");

  // Pure helper parity with Python _webgl_profile_family / _webgpu_profile.
  assert.equal(_webglProfileFamily("android", "ARM Mali-G715|ARM|Mali-G715"), "android-mali");
  assert.equal(_webglProfileFamily("android", "Qualcomm Adreno 740|Qualcomm|Adreno (TM) 740"), "android-adreno");
  assert.equal(_webglProfileFamily("ios", "Apple GPU (iOS)|Apple Inc.|Apple GPU"), "ios-apple");
  assert.equal(_webglProfileFamily("macos", "NVIDIA RTX 3060|Google Inc. (NVIDIA)|ANGLE (NVIDIA, RTX 3060 Direct3D11)"), "windows-nvidia");
  assert.equal(_webglProfileFamily("linux", ""), "linux-mesa");
  assert.deepEqual(_webgpuProfile("ARM Mali-G715|ARM|Mali-G715"), ["arm", "valhall"]);
  assert.deepEqual(_webgpuProfile("Qualcomm Adreno 740|Qualcomm|Adreno (TM) 740"), ["qualcomm", "adreno-7xx"]);
  assert.deepEqual(_webgpuProfile("Apple GPU (iOS)|Apple Inc.|Apple GPU"), ["apple", "metal-3"]);
  assert.deepEqual(
    _webgpuProfile("Intel UHD 630|Google Inc. (Intel)|ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11)"),
    ["intel", "gen-9"],
  );

  // Android Mali: explicit WebGL preset now emits profile + WebGPU identity.
  const maliArgs = buildArgs(build159, {
    os_family: "android",
    chromium_platform: "android:15.0.0:arm64:Pixel 9",
    chromium_webgl: "ARM Mali-G715|ARM|Mali-G715",
    webgpu: null,
    chromium_screen: "412x915x24@2.625",
    browser_window_size: "412x915",
    browser_language: "en-US",
    chromium_user_agent:
      "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36",
  });
  assert.ok(maliArgs.includes("--moltskin-webgl-vendor=ARM"));
  assert.ok(maliArgs.includes("--moltskin-webgl-renderer=Mali-G715"));
  assert.ok(maliArgs.includes("--moltskin-webgl-profile=android-mali"));
  assert.ok(maliArgs.includes("--moltskin-webgpu-vendor=arm"));
  assert.ok(maliArgs.includes("--moltskin-webgpu-architecture=valhall"));
  assert.ok(maliArgs.includes("--moltskin-screen-metrics=412x915x24@2.625|412x915"));
  assert.ok(maliArgs.includes("--window-size=412,915"));
  assert.ok(maliArgs.includes("--force-device-scale-factor=2.625"));
  assert.ok(maliArgs.includes("--touch-events=enabled"));

  // Android Adreno.
  const adrenoArgs = buildArgs(build159, {
    os_family: "android",
    chromium_platform: "android:14.0.0:arm64:SM-S921B",
    chromium_webgl: "Qualcomm Adreno 740|Qualcomm|Adreno (TM) 740",
    chromium_user_agent: "",
  });
  assert.ok(adrenoArgs.includes("--moltskin-webgl-profile=android-adreno"));
  assert.ok(adrenoArgs.includes("--moltskin-webgpu-vendor=qualcomm"));
  assert.ok(adrenoArgs.includes("--moltskin-webgpu-architecture=adreno-7xx"));

  // iOS explicit WebGL/WebGPU + future kernel CriOS AU sync preserving the OS token.
  const iosUa =
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 " +
    "(KHTML, like Gecko) CriOS/158.0.0.0 Mobile/15E148 Safari/604.1";
  const iosArgs = buildArgs(build160, {
    os_family: "ios",
    chromium_platform: "ios:17.6:arm64",
    chromium_webgl: "Apple GPU (iOS)|Apple Inc.|Apple GPU",
    chromium_screen: "390x844x24@3",
    browser_window_size: "390x844",
    chromium_user_agent: iosUa,
  });
  assert.ok(iosArgs.includes("--moltskin-webgl-profile=ios-apple"));
  assert.ok(iosArgs.includes("--moltskin-webgpu-vendor=apple"));
  assert.ok(iosArgs.includes("--moltskin-webgpu-architecture=metal-3"));
  assert.ok(iosArgs.includes("--moltskin-font-filter=ios"));
  assert.ok(iosArgs.includes("--moltskin-screen-metrics=390x844x24@3|390x844"));
  assert.ok(iosArgs.some((a) => a.startsWith("--user-agent=") && a.includes("CriOS/160.0.0.0") && a.includes("CPU iPhone OS 17_6")));
  assert.ok(iosArgs.includes("--moltskin-brand-version=160.0.0.0"));
  assert.ok(iosArgs.includes("--moltskin-brand-full-version=160.0.9000.1"));

  // Desktop behavior preserved: explicit preset webgpu metadata still wins.
  const winArgs = buildArgs(build159, {
    os_family: "windows",
    chromium_platform: "windows:15.0.0:x86_64",
    chromium_webgl: "NVIDIA GeForce RTX 3060|Google Inc. (NVIDIA)|ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)",
    webgpu: ["nvidia", "ampere"],
    chromium_user_agent: "",
  });
  assert.ok(winArgs.includes("--moltskin-webgl-profile=windows-nvidia"));
  assert.ok(winArgs.includes("--moltskin-webgpu-vendor=nvidia"));
  assert.ok(winArgs.includes("--moltskin-webgpu-architecture=ampere"));
  const macArgs = buildArgs(build159, {
    os_family: "macos",
    chromium_platform: "macos:15.5.0:arm64",
    chromium_webgl: "Apple M1|Google Inc. (Apple)|ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)",
    webgpu: ["apple", "metal-3"],
    chromium_user_agent: "",
  });
  assert.ok(macArgs.includes("--moltskin-webgl-profile=macos-apple"));
  assert.ok(macArgs.includes("--moltskin-webgpu-vendor=apple"));
  assert.ok(macArgs.includes("--moltskin-webgpu-architecture=metal-3"));

  // UA sync helper: Moltskin kernel majors (>= 156) rebase; pre-156 custom reduced & full pinned versions stay.
  assert.equal(_syncAutoKernelUserAgent("Chrome/159.0.0.0", "160.0.9000.1"), "Chrome/160.0.0.0");
  assert.equal(_syncAutoKernelUserAgent("CriOS/159.0.0.0", "160.0.9000.1"), "CriOS/160.0.0.0");
  assert.equal(_syncAutoKernelUserAgent("Chrome/126.0.0.0", "160.0.9000.1"), "Chrome/126.0.0.0");
  assert.equal(_syncAutoKernelUserAgent("Chrome/126.0.6478.126", "160.0.9000.1"), "Chrome/126.0.6478.126");
  assert.equal(_syncAutoKernelUserAgent("CustomAgent/1.0", "160.0.9000.1"), "CustomAgent/1.0");
  assert.ok(adrenoArgs.some((a) => a.startsWith("--user-agent=") && a.includes("Android 10; K") && a.includes("Chrome/159.0.0.0")));
});

test("buildChromiumArgs clamps windowSize to screen avail and honors restrictLocalFonts (#427)", () => {
  const caps = new Set([
    "moltskin-block-geolocation",
    "moltskin-screen-metrics",
    "moltskin-screen-avail",
    "moltskin-speech-factory-only",
    "moltskin-font-filter",
    "moltskin-font-filter-profiles",
    "moltskin-disable-local-font-access",
    "moltskin-webgl-info",
    "moltskin-webgl-params",
    "moltskin-webgl-gpu-families",
  ]);
  const build = { binary: "/fake/chrome", version: "159.0.8154.113", capabilities: caps };
  const argsFor = (fp, options = {}) =>
    _buildChromiumArgs(build, "/tmp/pf_427_clamp", fp, { headless: true, ...options }, "");

  // Windows/Linux screen avail map lookup + window clamping.
  const clamped = argsFor(
    {
      os_family: "windows",
      chromium_screen: "1366x768x24@1",
      browser_window_size: "1920x1080",
      chromium_user_agent: "",
    },
    { restrictLocalFonts: true },
  );
  assert.ok(clamped.includes("--moltskin-screen-metrics=1366x768x24@1|1366x728"));
  assert.ok(clamped.includes("--window-size=1366,728"));
  assert.ok(clamped.includes("--force-device-scale-factor=1"));
  assert.ok(clamped.includes("--moltskin-disable-local-font-access"));
  assert.ok(clamped.includes("--moltskin-font-filter=windows"));

  const standardFonts = argsFor(
    {
      os_family: "windows",
      chromium_screen: "1366x768x24@1",
      browser_window_size: "1920x1080",
      chromium_user_agent: "",
    },
    { restrictLocalFonts: false },
  );
  assert.ok(!standardFonts.includes("--moltskin-disable-local-font-access"));

  // macOS map uses menu-bar + Dock work area.
  const macClamped = argsFor({
    os_family: "macos",
    chromium_screen: "1920x1080x24@1.25",
    browser_window_size: "1920x1080",
    chromium_user_agent: "",
  });
  assert.ok(macClamped.includes("--moltskin-screen-metrics=1920x1080x24@1.25|1920x1000"));
  assert.ok(macClamped.includes("--window-size=1920,1000"));

  // Embedded avail suffix is respected and not duplicated.
  const embedded = argsFor({
    os_family: "windows",
    chromium_screen: "1920x1080x24@1|1920x1040",
    browser_window_size: "2560x1440",
    chromium_user_agent: "",
  });
  assert.ok(embedded.includes("--moltskin-screen-metrics=1920x1080x24@1|1920x1040"));
  assert.ok(embedded.includes("--window-size=1920,1040"));

  // Without a screen metric, window size is emitted unchanged.
  const noScreen = argsFor({
    os_family: "windows",
    browser_window_size: "1920x1080",
    chromium_user_agent: "",
  });
  assert.ok(noScreen.includes("--window-size=1920,1080"));
});

test("profile lock helpers refuse active instances and only clean stale locks before removing DevToolsActivePort (#427)", async () => {
  assert.deepEqual(_parseSingletonLockTarget("MyHost.local-1234"), { host: "MyHost.local", pid: 1234 });
  assert.deepEqual(_parseSingletonLockTarget("my-host-name-4321"), { host: "my-host-name", pid: 4321 });
  for (const bad of ["", "no-pid", "host-", "host-abc", "host-0", "-1", "host-2147483648"]) {
    assert.equal(_parseSingletonLockTarget(bad), null, `expected invalid lock target: ${bad}`);
  }

  const deadSocket = async () => false;
  const liveSocket = async () => true;
  // Live PID that genuinely owns the profile.
  assert.equal(
    await _classifySingletonLockOwner("host-100", {
      pidAlive: () => true,
      pidUsesProfileDir: () => true,
      socketAlive: deadSocket,
    }),
    true,
  );
  // Live PID reuse by an unrelated process: stale only if socket is dead.
  assert.equal(
    await _classifySingletonLockOwner("host-100", {
      pidAlive: () => true,
      pidUsesProfileDir: () => false,
      socketAlive: deadSocket,
    }),
    false,
  );
  assert.equal(
    await _classifySingletonLockOwner("host-100", {
      pidAlive: () => true,
      pidUsesProfileDir: () => false,
      socketAlive: liveSocket,
    }),
    true,
  );
  // Unverifiable same-user live PID fails closed.
  assert.equal(
    await _classifySingletonLockOwner("host-100", {
      pidAlive: () => true,
      pidUsesProfileDir: () => null,
      socketAlive: deadSocket,
    }),
    true,
  );
  // Cross-user PID reuse (EPERM, e.g. system daemon on Linux with hidepid): does not
  // wedge when SingletonSocket is dead and no readable local process uses the profile.
  assert.equal(
    await _classifySingletonLockOwner("host-100", {
      pidState: () => "eperm",
      pidUsesProfileDir: () => null,
      socketAlive: deadSocket,
      anyProcessUsesProfileDir: () => false,
    }),
    false,
  );
  assert.equal(
    await _classifySingletonLockOwner("host-100", {
      pidState: () => "eperm",
      pidUsesProfileDir: () => null,
      socketAlive: liveSocket,
      anyProcessUsesProfileDir: () => false,
    }),
    true,
  );
  // Dead PID: live socket blocks; local hostname stale; remote hostname scans processes.
  assert.equal(
    await _classifySingletonLockOwner("host-999999", {
      pidAlive: () => false,
      socketAlive: liveSocket,
      hostMatchesLocal: () => true,
      anyProcessUsesProfileDir: () => false,
    }),
    true,
  );
  assert.equal(
    await _classifySingletonLockOwner("host-999999", {
      pidAlive: () => false,
      socketAlive: deadSocket,
      hostMatchesLocal: () => true,
      anyProcessUsesProfileDir: () => true,
    }),
    false,
  );
  assert.equal(
    await _classifySingletonLockOwner("old-host-999999", {
      pidAlive: () => false,
      socketAlive: deadSocket,
      hostMatchesLocal: () => false,
      anyProcessUsesProfileDir: () => true,
    }),
    true,
  );
  assert.equal(
    await _classifySingletonLockOwner("old-host-999999", {
      pidAlive: () => false,
      socketAlive: deadSocket,
      hostMatchesLocal: () => false,
      anyProcessUsesProfileDir: () => false,
    }),
    false,
  );

  // Cross-platform Windows lockfile fallback using temp dirs.
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "moltskin-lock-427-"));
  const portFile = path.join(dir, "DevToolsActivePort");
  const lockfile = path.join(dir, "lockfile");
  try {
    // No lockfile: stale port file is removed.
    fs.writeFileSync(portFile, "11111\n/devtools/browser/stale\n");
    assert.equal(await _chromiumOwnsDirectory(dir, { platform: "win32" }), false);
    assert.equal(await _prepareDevToolsActivePort(dir, { platform: "win32" }), true);
    assert.equal(fs.existsSync(portFile), false);

    // Stale (unheld) lockfile: leftover from a crash; safe to remove port file.
    fs.writeFileSync(lockfile, "");
    fs.writeFileSync(portFile, "22222\n/devtools/browser/stale-two\n");
    assert.equal(await _chromiumOwnsDirectory(dir, { platform: "win32" }), false);
    assert.equal(await _prepareDevToolsActivePort(dir, { platform: "win32" }), true);
    assert.equal(fs.existsSync(portFile), false);

    // Actively held lockfile (Windows sharing violation): refuse and keep the live port file.
    fs.writeFileSync(portFile, "33333\n/devtools/browser/active\n");
    const busyOpen = () => {
      const err = new Error("resource busy");
      err.code = "EBUSY";
      throw err;
    };
    assert.equal(await _chromiumOwnsDirectory(dir, { platform: "win32", openLockfile: busyOpen }), true);
    await assert.rejects(
      () => _prepareDevToolsActivePort(dir, { platform: "win32", openLockfile: busyOpen }),
      /already in use/i,
    );
    assert.equal(fs.existsSync(portFile), true);
    assert.equal(fs.readFileSync(portFile, "utf8"), "33333\n/devtools/browser/active\n");

    // Non-sharing errors (stale read-only / ACL-restricted lockfile) are not treated as held.
    for (const code of ["EACCES", "EPERM"]) {
      const deniedOpen = () => {
        const err = new Error("access denied");
        err.code = code;
        throw err;
      };
      assert.equal(await _chromiumOwnsDirectory(dir, { platform: "win32", openLockfile: deniedOpen }), false);
      assert.equal(await _prepareDevToolsActivePort(dir, { platform: "win32", openLockfile: deniedOpen }), true);
      assert.equal(fs.existsSync(portFile), false);
      fs.writeFileSync(portFile, "33333\n/devtools/browser/active\n");
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test(
  "POSIX SingletonLock symlinks distinguish active holders from stale PID reuse (#427)",
  { skip: process.platform === "win32" ? "POSIX SingletonLock symlink test" : false },
  async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "moltskin-posix-lock-427-"));
    const lockPath = path.join(dir, "SingletonLock");
    const portFile = path.join(dir, "DevToolsActivePort");
    const assertLockAbsent = () => {
      assert.throws(
        () => fs.lstatSync(lockPath),
        (err) => err && err.code === "ENOENT",
      );
    };
    let holder = null;
    try {
      // PID reuse: current test process is alive but does not own --user-data-dir=dir.
      fs.symlinkSync(`${os.hostname()}-${process.pid}`, lockPath);
      assert.equal(await _chromiumOwnsDirectory(dir), false);
      assert.equal(await _cleanupStaleChromiumLocks(dir), true);
      assertLockAbsent();

      // Genuine live holder with --user-data-dir=dir, even with drifted hostname.
      holder = childProcess.spawn(
        process.execPath,
        ["-e", "setTimeout(() => {}, 30000)", "--", `--user-data-dir=${dir}`],
        { stdio: "ignore" },
      );
      const driftedTarget = `old-drifted-host-${holder.pid}`;
      fs.symlinkSync(driftedTarget, lockPath);
      fs.writeFileSync(portFile, "44444\n/devtools/browser/active\n");
      assert.equal(await _chromiumOwnsDirectory(dir), true);
      assert.equal(await _cleanupStaleChromiumLocks(dir), false);
      // The symlink target does not exist on disk, so existsSync would follow it and
      // return false; lstat/readlink verify the dangling symlink itself is still intact.
      assert.equal(fs.lstatSync(lockPath).isSymbolicLink(), true);
      assert.equal(fs.readlinkSync(lockPath), driftedTarget);
      await assert.rejects(() => _prepareDevToolsActivePort(dir), /already in use/i);
      assert.equal(fs.existsSync(portFile), true);

      holder.kill("SIGKILL");
      await new Promise((resolve) => holder.once("exit", resolve));
      holder = null;
      assert.equal(await _chromiumOwnsDirectory(dir), false);
      assert.equal(await _cleanupStaleChromiumLocks(dir), true);
      assertLockAbsent();
      assert.equal(await _prepareDevToolsActivePort(dir), true);
      assert.equal(fs.existsSync(portFile), false);
    } finally {
      if (holder && holder.exitCode === null) {
        try {
          holder.kill("SIGKILL");
        } catch {
          // ignore
        }
      }
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

test("types declare restrictLocalFonts and related launcher options (#427)", () => {
  const dts = fs.readFileSync(new URL("../types/index.d.ts", import.meta.url), "utf8");
  assert.match(dts, /restrictLocalFonts\?: boolean;/);
  assert.match(dts, /speechFactoryOnly\?: boolean;/);
  assert.match(dts, /quitOnLastWindowClose\?: boolean;/);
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
