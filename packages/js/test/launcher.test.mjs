import assert from "node:assert/strict";
import childProcess from "node:child_process";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { EventEmitter } from "node:events";

import { _buildChromiumArgs, launchBrowser, MoltskinBrowser } from "../src/launcher.mjs";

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
