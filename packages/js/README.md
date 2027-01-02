# moltskin

Open-source **anti-detect Chromium browser** (`159.0.8154.113`, 10 orthogonal C++ patches) with per-profile isolation, loopback proxy authentication bridge, and zero-dependency Node.js / TypeScript CDP integration for **Playwright**, **Puppeteer**, **Stagehand**, and AI Agents.

- **Zero runtime dependencies** — pure Node.js 18+ ESM & CommonJS + TypeScript types
- **Real C++ Chromium patches** — WebGL, WebGPU, Canvas/ClientRects/Audio noise, hardware anti-correlation, WebRTC relay, port-scan protection, compliant external Widevine CDM, native zero-DOM toolbar & Dock/Taskbar profile badges (`39` native capabilities)
- **Automatic SHA-256 verified kernel downloads** — shares the exact same local kernel cache with `pip install moltskin` and Moltskin Desktop

## Quick Start

```bash
npm install moltskin
npx moltskin install    # Optional: pre-fetch & SHA-256 verify patched Chromium 159
```

### Playwright / Stagehand / Puppeteer

```ts
import { chromium } from "playwright";
import { launchBrowser } from "moltskin";

const moltskin = await launchBrowser({
  profile: "us-demo-1",                          // Persistent cookies + stable fingerprint
  proxy: "socks5://user:pass@proxy.example:1080", // Auth handled via private loopback bridge
  osFamily: "auto",                              // "auto" | "macos" | "windows" | "linux" | "android" | "ios"
});

try {
  const browser = await moltskin.connectPlaywright({ chromium });
  const page = browser.contexts()[0].pages()[0];
  await page.goto("https://bot.sannysoft.com");
} finally {
  await moltskin.close();
}
```

### Geolocation & WebRTC

```ts
await launchBrowser({
  proxy: "socks5://user:pass@proxy.example:1080",
  geolocation: "37.7749,-122.4194,25", // or "blocked", or { latitude, longitude, accuracy }
  webrtcPolicy: "proxy",               // "standard" | "proxy" | "forward" | "local" | "disabled"
  webrtcPublicIp: "203.0.113.10",      // optional IPv4/IPv6; emitted only under proxy policy
});
```

- `geolocation` omitted keeps the safe default `--moltskin-block-geolocation` when the kernel supports it and `extraArgs` does not already contain a geolocation switch. An explicit `geolocation` option overrides geolocation switches in `extraArgs` (including a space-separated `--moltskin-geolocation <value>`) and requires the matching kernel capability: `"blocked"` needs `moltskin-block-geolocation`, while coordinate strings/objects need `moltskin-geolocation`; missing capabilities throw before launch. Coordinate bounds match the Python launcher (`lat` in `[-90, 90]`, `lon` in `[-180, 180]`, `accuracy > 0`, default accuracy `25.0`) and emit 6/6/1 decimal digits; validation is bounds-compatible rather than bit-identical (tie-rounding and numeric-literal edge cases may differ from Python). Invalid values throw before launch.
- `webrtcPolicy` uses the same five values and handling-policy flags as the Python standalone launcher: direct links default to `standard` (no extra flags), proxies default to `proxy` (`disable_non_proxied_udp`). `forward` uses `default_public_interface_only` on direct links; `local` leaves interfaces unrestricted. An explicit `webrtcPolicy` overrides WebRTC IP-handling-policy switches in `extraArgs`. Unknown policy names, whitespace-only strings, or non-string values throw before launch.
- `webrtcPublicIp` is emitted only when the effective `webrtcPolicy` is `"proxy"` (explicitly or defaulted through a configured proxy) and the kernel supports `moltskin-webrtc-public-ip`. Invalid IP values are ignored.

### CLI

```bash
npx moltskin version
npx moltskin kernels
npx moltskin install
npx moltskin launch --profile us-demo-1 --url https://example.com
```

## Proxy bridge limits

The authenticated proxy bridge listens on IPv4 loopback. Each bridge accepts
up to 128 simultaneous client sockets, with a shared budget of 512 across
bridges in the same SDK instance. Idle clients occupy slots. Browser exit or
`await browser.close()` closes the bridge and its pending connections.

The Node SDK checks the proxy request format and the loopback address.
Other local processes can still send valid proxy requests. Use a separate
machine or operating system environment when local programs are untrusted.
The desktop Python service also checks which process owns the client socket.

## Links

- GitHub Repository: https://github.com/yushui2022/Moltskin-Browser
- PyPI Package (`pip install moltskin`): https://pypi.org/project/moltskin/
- Desktop Releases (macOS / Windows): https://github.com/yushui2022/Moltskin-Browser/releases
