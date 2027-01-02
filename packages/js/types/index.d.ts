export const VERSION: string;

export interface InstalledKernel {
  binary: string;
  version: string;
  capabilities: Set<string>;
}

export interface InstallKernelOptions {
  force?: boolean;
  showProgress?: boolean;
  downloadUrl?: string;
  sha256?: string;
}

export interface EnsureKernelOptions extends InstallKernelOptions {
  autoInstall?: boolean;
}

export interface LaunchBrowserOptions {
  /** Persistent profile name or directory path. Omit for an auto-cleaned temporary profile. */
  profile?: string;
  /** HTTP, HTTPS, or SOCKS5 proxy URL (optional username:password supported via local loopback bridge). */
  proxy?: string;
  /** Target OS fingerprint family ("auto" | "macos" | "windows" | "linux" | "android" | "ios"). */
  osFamily?: "auto" | "macos" | "windows" | "linux" | "android" | "ios";
  /** Specific Moltskin Chromium version (default: recommended 159.x). */
  kernelVersion?: string;
  /** Run browser in headless mode. */
  headless?: boolean;
  /** Browser language tag (e.g. "en-US", "zh-CN"). */
  language?: string;
  /** IANA timezone (e.g. "America/New_York"). */
  timezone?: string;
  /** Window size preset (e.g. "1440x900"). */
  windowSize?: string;
  /** Disable image loading. */
  blockImages?: boolean;
  /**
   * Restrict local font enumeration and apply the target-OS font whitelist,
   * matching Python standalone `local_fonts="restricted"`. Emits
   * `--moltskin-disable-local-font-access` when supported and
   * `--moltskin-font-filter=<osFamily>` for cross-OS profiles or restricted
   * local fonts. Defaults to false (standard local font access).
   */
  restrictLocalFonts?: boolean;
  /**
   * Render `speechSynthesis` voices only from the target-OS factory list
   * (`--moltskin-speech-factory-only`) when the kernel supports it, matching
   * Python `speech_factory_only`. Defaults to false.
   */
  speechFactoryOnly?: boolean;
  /**
   * On macOS hosts, pass `--moltskin-quit-on-last-window-close` so closing the
   * last window quits Chromium cleanly (default: true). Set false to keep the
   * browser process alive after the last window closes.
   */
  quitOnLastWindowClose?: boolean;
  /**
   * Geolocation behavior. `"blocked"` denies geolocation; `"lat,lon[,accuracy]"`
   * or a coordinate object spoofs coordinates (accuracy in meters, default 25).
   * Omit to keep the default block when the kernel supports it and `extraArgs`
   * does not already supply a geolocation switch. An explicit option overrides
   * geolocation switches in `extraArgs` (including `--moltskin-geolocation <value>`)
   * and requires the matching kernel capability (`moltskin-block-geolocation` for
   * `"blocked"`, `moltskin-geolocation` for coordinates); missing capabilities or
   * invalid values throw before launch. Bounds match the Python launcher, while
   * numeric tie-rounding and numeric-literal edge cases may differ.
   */
  geolocation?:
    | "blocked"
    | (string & {})
    | {
        latitude?: number;
        lat?: number;
        longitude?: number;
        lon?: number;
        accuracy?: number;
      };
  /**
   * WebRTC IP handling policy using the same values and flags as the Python standalone
   * launcher: `"standard"` follows Chromium defaults (proxy-safe when a proxy is
   * configured), `"proxy"` forces `disable_non_proxied_udp`, `"forward"` uses
   * `default_public_interface_only` on direct links and `disable_non_proxied_udp` via proxy,
   * `"local"` leaves interfaces unrestricted, and `"disabled"` forces
   * `disable_non_proxied_udp`. Omit (`undefined`, `null`, or `""`) to default to
   * `"proxy"` with a proxy, else `"standard"`. An explicit policy overrides WebRTC
   * IP-handling-policy switches in `extraArgs`; unknown names, whitespace-only
   * strings, or non-string values throw before launch.
   */
  webrtcPolicy?: "standard" | "proxy" | "forward" | "local" | "disabled";
  /**
   * IPv4/IPv6 address synthesized for WebRTC `srflx` candidates. Emitted only when
   * the effective `webrtcPolicy` is `"proxy"` (explicitly or via a configured proxy)
   * and the kernel supports `moltskin-webrtc-public-ip`; invalid IP values are ignored.
   */
  webrtcPublicIp?: string;
  /** Initial tab URLs to open on startup. */
  startupUrls?: string[];
  /** Unpacked Chrome extension directories to load. */
  extensions?: string[];
  /** Custom native toolbar & Dock/Taskbar badge text (zero DOM injection). */
  badgeText?: string;
  /** Hex pill color (e.g. "1e6f63"), "plain" for text-only, or "none" to hide. */
  badgeColor?: string;
  /** Deterministic fingerprint seed. */
  seed?: number | string;
  /** Auto-download & SHA-256 verify missing Chromium kernel on first run (default: true). */
  autoInstall?: boolean;
  /** Print download progress to stderr (default: true). */
  showProgress?: boolean;
  /** Timeout in milliseconds waiting for DevToolsActivePort (default: 20000). */
  cdpTimeoutMs?: number;
  /**
   * Additional raw Chromium CLI flags. Geolocation switches here are ignored when
   * `geolocation` is set; WebRTC IP-handling-policy switches here are ignored when
   * `webrtcPolicy` is set.
   */
  extraArgs?: string[];
}

export class MoltskinBrowser {
  readonly pid: number | undefined;
  readonly profileDir: string;
  readonly port: number;
  readonly wsPath: string;
  readonly cdpUrl: string;
  readonly wsUrl: string;
  readonly chromiumVersion: string;
  readonly capabilities: Set<string>;
  readonly fingerprint: Record<string, unknown>;

  isRunning(): boolean;
  connectPlaywright<T = unknown>(playwright: { chromium: { connectOverCDP: (url: string, opts?: Record<string, unknown>) => Promise<T> } }, options?: Record<string, unknown>): Promise<T>;
  connectPuppeteer<T = unknown>(puppeteer: { connect: (opts: Record<string, unknown>) => Promise<T> }, options?: Record<string, unknown>): Promise<T>;
  close(timeoutMs?: number): Promise<void>;
  [Symbol.asyncDispose](): Promise<void>;
}

export class ProxyBridge {
  readonly port: number;
  readonly url: string;
  constructor(upstream: { protocol: "http" | "https" | "socks5"; host: string; port: number; username?: string; password?: string });
  start(): Promise<this>;
  close(): Promise<void>;
}

export function launchBrowser(options?: LaunchBrowserOptions): Promise<MoltskinBrowser>;
export function installKernel(version?: string, options?: InstallKernelOptions): Promise<InstalledKernel>;
export function ensureKernel(version?: string, options?: EnsureKernelOptions): Promise<InstalledKernel>;
export function resolveKernel(version?: string): InstalledKernel;
export function discoverInstalledKernels(): Map<string, InstalledKernel>;
export function probeCapabilities(binaryPath: string): InstalledKernel;
export function loadCatalog(): Array<Record<string, unknown>>;
export function recommendedKernelVersion(): string;
export function platformKey(): "macos_arm64" | "macos_x64" | "windows_x64" | "linux_x86_64";
export function defaultDataDir(): string;
export function kernelsDir(): string;
export function resolveProxy(proxyUrl: string): Promise<{ proxyServer: string; bridge: ProxyBridge | null }>;
export function loadOrCreateFingerprint(profileDir: string, options?: Record<string, unknown>): Record<string, unknown>;
