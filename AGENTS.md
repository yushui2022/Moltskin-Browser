# Moltskin 项目架构与 AI Agent 路由指南

## 0. AI Agent 快速路由（必读：先区分「帮用户使用浏览器」与「开发本仓库源码」）

- **场景 A —— 你的任务是帮用户安装部署 Moltskin、零面板创建指纹窗口/配置代理、采集数据或自动发帖/存草稿**：
  1. **请立即跳转阅读 [`docs/i18n/AI_QUICKSTART.zh-CN.md`](docs/i18n/AI_QUICKSTART.zh-CN.md)**（英文版：[`docs/AI_QUICKSTART.md`](docs/AI_QUICKSTART.md)）与 **[`skills/moltskin-browser/SKILL.md`](skills/moltskin-browser/SKILL.md)**，**无需继续阅读下方的 C++ 编译规范**。
  2. **严禁编译 Chromium 源码**：终端用户环境直接执行 `.venv/bin/moltskin install`（20 秒自动下载并校验 SHA-256 预编译 `159.0.8154.113` 指纹内核）+ 后台启动 `.venv/bin/moltskin serve` + `.venv/bin/moltskin-browser install-skills --with-mcp`，全程无需点击图形面板即可通过代码建窗、绑代理、过首次登录并执行多平台发帖或草稿任务。
- **场景 B —— 你的任务是开发、调试、打包或维护 Moltskin 仓库本身的源码与 Chromium 补丁**：
  请继续阅读下文第 1–8 节的架构边界、SQLite 字段守恒与发版验收规范。

---

本文件下文面向参与项目研发的 agent 和维护者，记录产品定位、代码边界、平台策略、当前阶段和跨平台构建规范。修改架构级行为前先读本文件。

## 1. 产品定位

Moltskin 是一个面向社媒运营和电商场景的开源指纹浏览器：

- 一个产品代码库
- 一套 Chromium 补丁
- 按平台构建和发布多个二进制产物
- 同系统画像优先：Windows 仿 Windows、macOS 仿 macOS、Linux 仿 Linux
- 跨系统画像只作为兼容性/测试能力，不承诺与宿主系统完全无痕

跨系统伪装仍会暴露字体、Emoji、语音、字体度量和系统字形回退差异。社媒/电商生产环境默认使用同系统画像。

## 2. 总体架构

```text
web/index.html, web/runtime.html, web/workbench.html
        │
        ▼
moltskin/services/core/main.py       FastAPI 入口、认证中间件与路由挂载
        ├── services/routers/        27 个模块化业务域 FastAPI APIRouter
        ├── db.py                    SQLite schema、迁移、事务（纯 Moltskin Chromium 单内核）
        ├── launcher.py              启动、停止、状态回收、会话
        ├── chromium.py              Chromium 启动参数与 43 项能力校验
        ├── chromium_presets.py      一键生成自洽真实 Chromium 指纹画像
        ├── cdp_ops/                 Sans-I/O 共享 CDP 操作引擎（同步 cdp.py / 异步 cdp_async.py）
        ├── mcp_server.py            75 个结构化 MCP 工具服务端
        ├── proxy_bridge.py          每环境 asyncio 本地代理桥（HTTP/HTTPS/SOCKS5 认证）
        ├── proxy_checker.py         自研代理连通性与出口地区探测
        ├── workbench_location.py    离线 MaxMind MMDB 公网 IP 定位解析
        ├── secret_store.py          Fernet / OS Keychain / DPAPI 密钥存储与两阶段安全轮换
        ├── local_profile_import.py  从本机 AdsPower / Chrome 目录只读导入 LocalStorage / IndexedDB / 书签 / 历史
        ├── geoip.py                 出口国家到语言/时区映射与经纬度防关联微抖动
        ├── config.py                预设、路径、产物配置
        ├── observation.py           Chromium 启动采样实测
        ├── selftest.py              Chromium CreepJS 无头自检截图
        ├── platform_preview.py      Chromium 本地平台 UA-CH 预览
        └── ...
        │
        ├── moltskin/_platforms/     跨平台适配层（macOS / Linux / Windows，PyPI 命名空间）
        ├── moltskin/_chromium/      打包进 PyPI wheel 的内核目录与版本清单
        └── chromium/                自研 Chromium 159.0.8154.113 补丁序列（0001..0010）、构建与能力探测
              ├── patches/0001..0010 （10 个正交 C++ 子系统补丁，131 个 Chromium 文件，+10,351/-189 行 diff / 13,801 行补丁 + patches/v8/）
              ├── native.py
              ├── rebase_upstream.py
              ├── build_linux.py
              └── ...
```

### 2.1 数据与配置

- SQLite 是唯一产品数据库。
- Chromium 环境字段目前包括：
  - 引擎、内核版本、UA
  - 网站首选语言、时区、启动窗口大小
  - 屏幕预设、平台预设、WebGL 显卡预设
  - 字体、媒体、定位、WebRTC 策略与自定义公网 IP、Canvas、WebGL 调试信息
  - Canvas/Audio 噪声
  - 硬件并发数/设备内存、硬件报告上限、渲染进程、JS 堆
  - Do Not Track（DNT）、GPU 硬件加速模式
- 导入导出格式当前为 **19**。
- 修改环境字段必须同步检查：
  1. `main.py` 模型
  2. `db.py` 新库 schema 和迁移
  3. 三处 `INSERT INTO profiles`
  4. duplicate
  5. import/export
  6. `PROFILE_FORMAT_VERSION`
  7. API 文档和测试

### 2.2 指纹能力

当前已实现的 **43 项**原生内核能力（`chromium/patches/0001-moltskin-switches-and-flags.patch` 导出，可用 `--version --moltskin-capabilities` 验证）：

```text
moltskin-audio-noise
moltskin-block-canvas-readback
moltskin-block-geolocation
moltskin-block-media-capture
moltskin-block-webgl-debug-info
moltskin-brand
moltskin-canvas-noise
moltskin-cdp-stealth
moltskin-client-rects-noise
moltskin-cross-os-fonts
moltskin-disable-local-font-access
moltskin-dock-badge
moltskin-font-filter
moltskin-font-filter-profiles
moltskin-geolocation
moltskin-hardware-profile
moltskin-media-devices
moltskin-hide-webdriver
moltskin-limit-hardware-reporting
moltskin-locale
moltskin-mobile
moltskin-panel
moltskin-panel-wco
moltskin-platform
moltskin-port-scan-protection
moltskin-profile-badge
moltskin-quit-on-last-window-close
moltskin-widevine-cdm-path
moltskin-runtime-enable-stealth
moltskin-screen-avail
moltskin-screen-metrics
moltskin-speech-voices
moltskin-speech-factory-only
moltskin-toolbar
moltskin-webgl-gpu-families
moltskin-webgl-info
moltskin-webgl-params
moltskin-webgpu
moltskin-webgpu-limits
moltskin-webrtc-ipv6-relay
moltskin-webrtc-native-stats
moltskin-webrtc-public-ip
moltskin-workbench-button
```

10 组正交 C++ 子系统补丁（`0001..0010`，共改动 **131** 个唯一 Chromium 文件、**`+10,351 / -189`** 行 diff / `13,801` 行补丁总长，另附 V8 子仓补丁 `patches/v8/0001-v8-inspector-suppress-console-preview.patch`，由原 42 个增量补丁整合而来，每个上游文件最多被 1 个补丁修改）：

| 补丁 | 改动规模 | 能力 |
|---|---|---|
| `0001-moltskin-switches-and-flags.patch` | 17 文件, `+1,050/-9` | 全部 `--moltskin-*` 命令行开关、`moltskin_media_devices.h` 单一真相源、外部 Widevine CDM 注册、渲染/子进程转发与 43 项 `--moltskin-capabilities` 探针 |
| `0002-moltskin-ui-panel-and-branding.patch` | 17 文件, `+740/-18` | 原生 Views 面板/工具栏按钮、Windows 面板无标题栏 WCO（`--moltskin-panel-wco`）、Dock/任务栏零 DOM 注入环境胶囊徽章、macOS 最后窗口红叉直走 `CloseAllBrowsersAndQuit` 原生退出与品牌信息 |
| `0003-canvas-and-clientrects-fingerprint.patch` | 17 文件, `+757/-14` | Canvas 2D / WebGL / OffscreenCanvas 边缘感知 `±1` 确定性噪声、读取限制与 `float32` 亚像素 `ClientRects`/`measureText` 微扰 |
| `0004-audio-fingerprint.patch` | 9 文件, `+296/-8` | `OfflineAudioContext` / `decodeAudioData` / `AnalyserNode` 静音保真 `±1e-5` 音频噪声 |
| `0005-webgl-and-webgpu-fingerprint.patch` | 10 文件, `+2,373/-16` | WebGL 厂商/型号、5 套 GPU/OS 硬件家族参数表（`windows-intel/nvidia/amd`、`macos-apple`、`linux-mesa`）、Windows-only D3D11 HLSL `WEBGL_debug_shaders` 与 WebGPU 适配器/上限同步 |
| `0006-fonts-filter.patch` | 11 文件, `+2,348/-15` | 目标系统完整出厂字体白名单（CSS、`document.fonts.check`、Worker、`FontFace(local)`）、单窗口可选字体差异池、跨系统 SIL OFL 1.1 替换字体包与 Blink 私有别名层、本地字体枚举限制 |
| `0007-webrtc-geolocation-and-network.patch` | 19 文件, `+1,157/-78` | WebRTC 代理公网 `srflx` 候选与 `getStats()` 原生 `"I"+8位` Base62 ID/桌面 `network-cost 10/50`/RFC 5245 优先级去特征、IPv6 relay、Geolocation 代理拟真、原生/机型感知 `mediaDevices`（含 `default`/`communications`、按 kind 严格校验约束与 `MediaStreamTrack` 一致性）与本地端口扫描防护 |
| `0008-navigator-screen-platform-and-mobile.patch` | 19 文件, `+714/-19` | `navigator.platform`、UA/Client Hints、跨系统 CSS `ActiveText`/系统色板对齐、屏幕分辨率/工作区/DPR、`MouseEvent/PointerEvent.screenX/Y` 伪装屏幕对齐、硬件并发/内存、Battery/MediaDevices 防关联与移动端预设 |
| `0009-locale-speech-and-timezone.patch` | 4 文件, `+532/-3` | 网站语言同步 ICU/Intl 默认区域、跨系统 Windows `speechSynthesis` 语音列表与 Windows/POSIX 每环境独立时区 |
| `0010-cdp-and-automation-stealth.patch` | 8 文件 + V8 补丁 | 关闭 `AutomationControlled` 与自动化提示栏，Blink/V8 Inspector 零副作用 `Error` 镜像序列化与 `suppressConsolePreview()` 抑制 `console.table`/预览泄漏，以及 `InputHandler` 的 `mouseup/pointerup` `buttons===0` 与 `pointerdown` 默认 `pressure===0.5` 修复（原版 Playwright 可过 rebrowser / Pixelscan / FingerprintJS） |

### 2.3 平台差异边界

Chromium 二进制本身必须按平台分别构建。产品代码不应复制成三套。

平台适配层位于 `moltskin/_platforms/`（顶级 `platforms/` 保留为开发兼容转发层）：

```text
moltskin/_platforms/
  __init__.py
  base.py       统一接口
  posix.py      POSIX 公共实现
  macos.py      .app、Keychain、POSIX 进程、macOS 打包
  linux.py      chrome、POSIX 进程、tar/deb 打包
  windows.py    chrome.exe、Job Object、DPAPI、zip/安装器
```

统一接口至少包括：

- 查找 Chromium 可执行文件
- 启动进程
- 停止进程树
- 判断进程是否存活
- 时区传递
- 面板安装入口
- 打包/发布路径

现有代码中的 `sys.platform` 判断只能作为过渡，不应继续扩散到业务层。

## 3. 当前支持状态

| 项目 | macOS (`arm64`) | Linux (`x86_64`) | Windows (`x64`) |
|---|---|---|---|
| Chromium `159.0.8154.113` 内核 | 已发布 `v1.0.19`（`v118` 40/40 能力） | 已发布 `v1.0.8`（`159.0.8154.59` 37/37），支持源码构建（`chromium/build_linux.py`） | 已发布 `v1.0.20`（`v120` 39/39 能力，安装版 `.exe` + 便携 `.zip` + 独立内核） |
| 产品启动器与面板/工具栏 | 已支持并实测 | 已支持并实测 | 已支持并接入 Windows Native CI |
| 同系统画像 | 支持 | 支持 | 支持 |
| 跨系统画像 | 支持（5 套 WebGL 硬件家族表 + 字体/语音同步） | 支持 | 支持 |

`moltskin/_platforms/windows.py` 已实现 `supports_chromium = True`，Windows 适配层包含 Win32 进程枚举、`WM_CLOSE` 优雅退出、`lockfile` 独占检测、窗口置顶与 `msvcrt.locking` 跨平台 rebase 锁。

Windows 构建产物不能直接用于 macOS，macOS `.app` 也不能在 Windows 运行。

## 4. Windows 构建与打包要点

Windows 编译与打包均使用同一套 `chromium/patches/0001..0010` 补丁序列（其中原 Windows 适配与时区补丁已分别整合进 `0002` 与 `0009`）：

- `moltskin/_platforms/windows.py`：Win32 进程/窗口/锁检测，`process_list` 走 PEB 命令行读取。
- `moltskin/services/core/window_manager.py`：Windows 环境按命令行找回 PID，平铺后置顶窗口。
- `moltskin/services/core/launcher.py`：前台窗口捕获、面板唤起与恢复的 `win32` 分支。
- `chromium/open_panel.py`：Windows 服务拉起（子进程自行绑定端口）、`panel.lock` 跨平台加锁。
- `chromium/build_windows.py`：按 `0001..0010` 补丁逐个应用、`gn gen` + `autoninja`。
- `chromium/windows_bundle.py`：`dist/Moltskin-<version>-Windows-x64/` 便携包与启动脚本。
- `release/windows/launcher.cpp`：`Moltskin.exe` 双击入口，内置便携 Python 并打开控制面板。

便携包约定：

- 浏览器运行时放在 `Browser/`，不能叫 `Chromium/`：Windows 不区分大小写，会和 Python 包 `chromium/` 合并。
- `chrome.exe` 依赖同目录的 `<version>.manifest`（`chrome_elf.dll` 私有 SxS 程序集），打包必须带上。
- 启动器会给 `Browser/` 授予 `ALL APPLICATION PACKAGES` 读取权限，ZIP 解压后 AppContainer 沙箱才能启动内核。

Windows 时区：已整合在 `0009-locale-speech-and-timezone.patch` 中，在 ICU 初始化时读取 `TZ` 并 `adoptDefault`，per-window 时区与 macOS/Linux 一致。

### 4.1 P0：数据与生命周期

- [ ] SQLite 迁移幂等、可回滚、字段约束完整
- [ ] 所有 profile INSERT/UPDATE/duplicate/import/export 字段守恒
- [ ] 导入导出版本升级和旧版本兼容测试
- [ ] 启动预留、单实例锁、PID 复用、崩溃回收
- [ ] 停止 Chromium 时优雅退出并清理进程树
- [ ] 环境目录权限、符号链接、路径穿越防护
- [ ] 备份/恢复覆盖 Chromium 全量数据与密钥边界（含同机 OS 密钥与便携口令跨机迁移）

### 4.2 P0：平台抽象

- [ ] 抽出 `platforms/base.py` 接口
- [ ] macOS/Linux 行为迁移到适配器，不改变现有行为
- [ ] 去掉业务层重复的 `sys.platform` 分支
- [ ] Windows 适配器只实现接口，不复制产品逻辑
- [ ] 为平台无关行为补单元测试

### 4.3 P0：网络与代理

- [ ] 代理密码不明文泄漏到日志/API
- [ ] 固定代理、WebRTC、DNS 的边界行为验收
- [ ] 代理地区、时区、语言的一致性提示
- [ ] 代理断开时禁止静默回退系统网络
- [ ] WebRTC 候选地址策略明确（当前仅非代理 UDP 限制，不等同地址替换）

### 4.4 P1：指纹一致性

- [ ] 同系统画像默认不启用跨系统字体/语音/WebGL 辅助项
- [ ] 屏幕工作区按平台区分（Windows/Linux 任务栏，macOS 菜单栏/Dock）
- [ ] 字体 API、Canvas、WebGL、Audio 的稳定性回归
- [ ] 文档明确说明跨系统 Emoji、字体度量、ClientRects 仍可能泄漏
- [ ] 所有噪声开关都有稳定性和可检测性测试

### 4.5 P1：工程与发布

- [ ] 单元测试与原生浏览器测试分层
- [ ] CI 在 macOS/Linux 上运行基础测试
- [ ] 发布产物带平台标识和校验和
- [ ] CHANGELOG、README、API 文档与行为同步
- [ ] 安全报告入口和依赖更新流程

## 5. Windows 统一基线与构建要求

Windows 不是“复制一份代码”，而是：

1. 同一锁定上游基线：`chromium/upstream.json`（当前 `159.0.8154.113`，commit `d5259508ce2741a8a95a777bc5322901f84ffbf2`）
2. 同一正交补丁序列：`chromium/patches/0001..0010`
3. Windows x64 原生编译（`chromium/build_windows.py`）
4. `moltskin/_platforms/windows.py` 适配层
5. 完整运行目录打包（`chromium/windows_bundle.py`）
6. Windows 真机与 GitHub Actions `Native Chromium 159 (Windows x64)` 验收

### 5.1 构建环境

- Windows 10/11 x64
- Visual Studio 2022，Desktop development with C++
- Windows 11 SDK
- depot_tools、Python 3、Git
- 推荐 32 GB 内存、8 核以上、100 GB 以上空闲磁盘
- 不建议依赖 GitHub 托管 runner 做完整 Chromium 构建；使用自托管 Windows runner 或专用机器

### 5.2 Windows 适配点

- `chrome.exe` 路径探测
- Job Object / `taskkill /T` 进程树管理
- Windows 时区传递和 Chromium 参数
- DPAPI 替代 Keychain
- 面板/工具栏补丁的 Windows 编译验证
- 安装器/快捷方式
- 完整运行目录打包（`chrome.exe`、DLL、PAK、locales、icudtl.dat 等）

### 5.3 Windows 发布产物

```text
Moltskin-Windows-x64.zip
```

包内是完整 Chromium 运行目录，不是只有 `chrome.exe`。

## 6. 构建与测试命令

### 普通单元测试

```bash
cd Moltskin
python -m pytest -q
```

### 原生 Chromium 回归

```bash
cd Moltskin
MOLTSKIN_TEST_NATIVE_BROWSERS=1 \
MOLTSKIN_CHROMIUM_BINARY="$HOME/chromium-baseline/src/out/MoltskinHardwarePrivacy/Chromium.app/Contents/MacOS/Chromium" \
python -m pytest -q
```

### 增量构建 Chromium

```bash
cd "$HOME/chromium-baseline/src"
export PATH="$HOME/depot_tools:$PATH"
autoninja -C out/Moltskin -j 12 chrome
```

### 验证补丁序列

```bash
cd Moltskin
python - <<'PY'
from pathlib import Path
from chromium.build_linux import apply_series, MODULE
apply_series(Path.home() / "chromium-baseline" / "src",
             sorted((MODULE / "patches").glob("*.patch")))
PY
```

## 7. Agent 工作约定

- 不创建 `mac/`、`windows/`、`linux/` 三套完整产品代码。
- 不按平台分叉 Git 分支。
- 平台差异只进入适配层、构建脚本、打包脚本和条件编译补丁。
- 修改产品字段时同时更新 DB、API、导入导出、UI、文档和测试。
- 修改内核行为时同时更新补丁、能力列表、启动器和真实浏览器回归。
- 跨系统能力默认不污染同系统画像。
- 不把生成的 Chromium 二进制提交进仓库。
- 大改动后运行单元测试和原生回归，并在最终回复中报告真实结果。
- Windows 编译按 `WINDOWS_AGENT_GUIDE.md` 执行，源码改动并回 `main`，不新建平台分支。
- 绝不暂存或提交本地未跟踪的 `HANDOFF.md`、`.env`、`chromium/.rebase.lock` 或 `data/`。
- **Open-Core 扩展隔离与自动分流提交约定**：本地私有/商业扩展位于 `extensions/<name>/`（已由 `.gitignore`、`pyproject.toml` 的 `ruff`/`setuptools` 与 `tests/conftest.py` 强制忽略，各自维护独立 `.git`）。用户说「提交 / 推送」（未单独指定某一个仓）时，采用**自动分流提交**：同时检查主仓与 `extensions/<name>/` 子仓的 `git status`，主仓有改动则提交推送至公开开源仓 `Moltskin`，私有扩展子仓有改动则进入该子目录独立提交推送至其对应私有远端，无改动的仓库跳过不做空提交；严禁将 `extensions/` 下任何商业代码复制或合入公开仓。
- **推送 `main` 前轻量 CI 安检（保长绿，日常本地迭代不额外拖慢）**：每次执行 `git push` 推送至 `main` 前，按本次实际改动范围自动跑完对应门禁再推：
  1. **必跑（约 5 秒）**：`uv run ruff check --select E9,F chromium moltskin tests scripts`、前端 JS 语法检查（`for f in web/i18n.js web/js/*.js; do node --check "$f"; done`）、`uv run python -m compileall -q chromium moltskin tests scripts`，以及本次改动直接对应的单测。
  2. **改动 `web/`、面板交互、插件挂载或 `web/i18n/`（约 30–60 秒）**：加跑 `uv run pytest -q tests/test_panel_assets.py tests/test_i18n_english_completeness.py`，并用 `MOLTSKIN_TEST_NATIVE_BROWSERS=1 MOLTSKIN_KEY_BACKEND=file` 跑受影响的真浏览器 Playwright UI 测试（`tests/test_panel_navigation.py`、`tests/test_smart_proxy_module.py`、`tests/test_ai_accounts_panel.py` 等）。编写 Playwright 测试时，`wait_for_function` 必须传箭头函数（如 `"() => ..."`），禁止传裸表达式字符串以免在严格 CSP（`script-src 'self'`）下偶发 `EvalError`。
  3. **改动 `packages/js/` 或文档/版本/补丁口径（约 3 秒）**：加跑 `npm --prefix packages/js test` 与 `uv run pytest -q tests/test_docs_consistency.py`。
  4. **改动 `chromium/`、内核补丁或指纹启动参数（约 10 秒）**：加跑 `MOLTSKIN_KEY_BACKEND=file uv run python chromium/benchmark_fingerprint.py` 确认 20/20 全过（注意 `FP05` ClientRects 噪声只作用于行内文字 `<span>`，不作用于 `inline-block` 块盒）。

### 7.1 跨平台真机实测与状态持久化验收铁律（严禁单平台 / Mock 盲签）

历史回归教训（如 `#384/#398` Windows 安装目录自更新、`#399/#406/#425` Windows DPAPI 离线对账与 LPAC `Default\Network\Cookies` 跨目录替换掉登录、`#402` Windows 托盘重复图标）证明：**仅靠 macOS 离线单元测试或 Mock CDP 无法暴露 OS 沙箱权限、NTFS 安全描述符继承、独占文件锁与多轮重启持久化问题**。所有研发 Agent 修改功能与发包时必须严格执行以下 4 条硬规范：

1. **禁止仅靠单平台单测或 Mock 推断跨平台功能“已修好”**：
   - 凡触及**文件系统原子替换/移动**（`os.replace` / `shutil.move` / SQLite `VACUUM`）、**系统沙箱与文件 ACL**（Windows LPAC `S-1-15-3-*` + `Mandatory Label\Low Mandatory Level`、macOS Keychain / Gatekeeper、Linux AppArmor）、**系统凭据解密**（Windows DPAPI `Local State` / OS Keychain）、**桌面进程退出与覆盖安装**（`WM_CLOSE` / 原生右上角 `X` 关窗 / `TerminateProcess` / Inno Setup `{app}` 升级）的改动，**必须在目标系统的真实原生 Chromium 内核上跑出「修复前复现（Before）→ 修复后通过（After）」的 A/B 实测证据**。
   - 未在对应目标系统真机验证前，严禁合并入 `main` 或在 Issue / PR 中声称“已验证修复”。
2. **Windows 远程真机验收必须投递至交互式桌面会话（Session 1）**：
   - 通过 OpenSSH 连入 Windows 测试机时，`sshd` 运行在 **Session 0（服务会话）**：Chromium 的 Windows **LPAC `NetworkService` 沙箱、系统托盘窗口（`Chrome_StatusTrayWindow`）与桌面窗口消息（`WM_CLOSE`）在 Session 0 下均会失真或无法初始化 `Default\Network\Cookies`**。
   - Agent 远程在 Windows 真机实测浏览器行为时，必须通过计划任务 `schtasks /Create ... /SC ONCE /ST 00:00 /IT /F` + `schtasks /Run` 投递到当前登录用户的**交互式桌面会话（Session 1）**执行；Python 脚本读取 SQLite 时必须使用 `with closing(sqlite3.connect(...)):` 立即释放句柄（防止触发 Chromium `set_exclusive_database_file_lock(true)` 独占锁冲突而静默回退内存库），测试结束后立即清理临时计划任务与临时目录。
3. **状态持久化、团队同步与备份恢复的「双启动闭环 + 升级自愈」硬门禁**：
   - 由于启动期 CDP 注入（`moltskin-pending-session-cookies.enc`）或 Chromium 内存 `CookieMonster` 会制造“第 1 次开窗登录正常、底层 SQLite 实际 0 行未落盘、第 2 次重开全掉”的假阳性，凡涉及 **Cookie 读写、团队同步（`sync.push` / `sync.pull`）、备份与恢复（`backup.create` / `backup.restore`）、离线对账（`reconcile_portable_snapshot_from_sqlite`）或清缓存保登录态** 的改动，必须实测通过以下三步闭环：
     1) **已初始化老环境覆盖测试**：先用真实 Chromium 启动过一次环境（生成原生 `Default\Network` LPAC ACL 与旧状态）后再执行 `pull` / `restore` / `write_cookies`，**严禁只测从未启动过的空目录**；
     2) **`Launch 1 → 关窗（覆盖面板 stop() 与原生 X 关窗）→ 离线查盘 → Launch 2 重启`**：第 1 次关窗后离线校验 `Default/Network/Cookies` 真实行数 `> 0`、无明文 `value`（Windows 额外用 `icacls` 校验同时具备 `S-1-15-3-*` 与 `Low Mandatory Level`），随后在 `pending` 已清空的前提下执行 **Launch 2 重启**，通过 CDP 读取活体 Cookie 确认 100% 留存；
     3) **历史已受损环境无感自愈（Upgrade Self-Heal）**：构造或保留上一已发版遗留的异常目录现场（如 `needs_review=1` 或 0 行无沙箱写权限的 `Cookies` 空壳 + `pending` 已删空），直接启动验证用户**无需手动删文件或重新登录**即可自动恢复并在二次重启后持续留存。
4. **大局观横向排查（禁止“指哪修哪”）**：
   - 动笔改代码前，必须横向检索全仓所有同类机制一并收敛至统一抽象层（系统差异统一收入 `moltskin/_platforms/`）：例如修复 `team_sync._install_profile_state` 跨目录替换文件丢失 Windows 沙箱权限时，必须同步覆盖 `backup.restore`、`_scrub_sqlite_file` 等所有写盘入口；修改 Chromium 启动开关（如合并 `--disable-features`）时，必须同步检查 `chromium.py`、`open_panel.py`、`standalone.py` 等全部拉起点。

## 8. 标准发版、可复核原生验收与 Chromium 上游升级 SOP

### 8.1 当前内核与补丁基线

- 当前锁定上游：**Chromium Stable**（见 `chromium/upstream.json`，当前 `159.0.8154.113`，由 `chromium/verify_upstream.py` 校验 Gitiles 官方 tag 与 40 位 commit）。
- 补丁结构：**10 个正交 C++ 子系统补丁**（`chromium/patches/0001-*.patch` .. `0010-*.patch`，原 42 个增量补丁合并，共改动 **131** 个唯一 Chromium 文件、**`+10,351 / -189`** 行 diff / `13,801` 行补丁总长，另附 V8 子仓补丁 `patches/v8/0001-v8-inspector-suppress-console-preview.patch`，提供 **43** 项原生能力探针）。
- 职责边界（文档与发布说明必须诚实准确，不得夸大）：
  - `0010-cdp-and-automation-stealth.patch`（631 行，8 文件 + V8 补丁）在 C++ 层关闭 `AutomationControlled`（`navigator.webdriver`）与自动化提示栏，在 Blink/V8 Inspector 层提供零副作用 `Error` 镜像序列化与 `suppressConsolePreview()` 控制台预览抑制以屏蔽 `Runtime.enable` 探针泄漏，并在 `InputHandler` 中修复 CDP `mouseup/pointerup` `buttons` 位掩码与 `pointerdown` 默认 `pressure`；
  - 免 `Runtime.enable` 隔离世界 CDP 调度与拟人鼠标/击键/滚动位于 Python 控制层（`moltskin/services/core/cdp_ops/`、`cdp.py`、`cdp_async.py`），不是独立 C++ 输入栈；
  - GitHub Actions CI（`.github/workflows/ci.yml`）运行 **4 个并行 Job**：`Lint & Offline Suite (Ubuntu)`（含 JS SDK 测试与文档一致性检查）、`Native Chromium 159 (macOS ARM64 · Shard 1/2 & 2/2)` 与 `Native Chromium 159 (Windows x64)`（自动拉取并校验 SHA-256 后的真实预编译内核跑真机指纹基准与原生回归）。

### 8.2 发新版前必做检查（版本口径对齐）

在运行打包脚本前，必须先确认以下位置口径一致并提交推送至 `main`（确保 `repo_dirty=false`）：

1. `moltskin/__init__.py`、`pyproject.toml`、`packages/js/package.json`、`uv.lock`：版本号一致
2. `chromium/kernels_catalog.json`、`moltskin/_chromium/kernels_catalog.json`、`packages/js/kernels_catalog.json`：三份逐字节一致
3. `NOTICE`：补丁数与 Chromium 版本号
4. `README.md`、`docs/i18n/README.zh-CN.md` 及文档：
   - **禁止**在 GitHub Release 实际上传安装包之前提前放出会返回 404 的下载链接；
   - 诚实区分已发布预编译包版本与源码版本（例如 Windows 预编译包若仍为旧版，必须如实标注）；
   - 未正式发包的移动端（iOS/Android）不写入 README。
5. `chromium/README.md`、`chromium/fingerprint-coverage.md`、`docs/i18n/fingerprint-coverage.zh-CN.md`、`chromium/UPSTREAM_SLA.md`、`AGENTS.md`、`docs/API.md`：通过 `tests/test_docs_consistency.py` 校验口径无漂移。
6. 运行离线门禁并确保通过：
   ```bash
   uv tool run ruff check --select E9,F chromium moltskin tests scripts
   uv run python -m compileall -q chromium moltskin tests scripts
   npm --prefix packages/js test
   MOLTSKIN_CHROMIUM_BINARY=/nonexistent uv run pytest -q
   ```

### 8.3 macOS 一键发版与可复核证据包（推荐）

只要本地 `out/Moltskin/Chromium.app` 已是当前 `chromium/upstream.json` 版本，**无需重新编译 Chromium**，直接执行：

```bash
# 本地干跑校验（构建 + 签名公证 + 101 项真机验收 + 生成证据包，不上传 GitHub）
./release/macos/publish_release.sh --dry-run

# 正式发布到 GitHub Releases（若已打包过可加 --skip-build 跳过重打 DMG）
./release/macos/publish_release.sh
```

该脚本自动串行执行以下不可手工跳过的证据链：
1. 校验 Git 工作区干净（无已跟踪未提交改动）并跑 Ruff + `compileall`；
2. 运行 `./release/macos/build_dmg.sh` 生成 Developer ID 签名并经 Apple 公证盖章的 `.dmg` 与 `.sha256`；
3. 运行 `spctl --assess` 校验 Gatekeeper 签名；
4. 直接对 **`dist/Moltskin.app/Contents/Resources/Moltskin Browser.app/Contents/MacOS/Chromium`**（即 DMG 内同一份二进制，而非其他本地缓存）运行 `chromium/run_native_acceptance.py`，强制校验：
   - `version == chromium/upstream.json`
   - 原生 C++ 能力探针 `>= 35`
   - `failed == 0`、`skipped == 0`、`passed >= 100`
   - 任何一项不满足均直接判 **`FAIL`** 并中止发布，禁止手工改为 PASS；
5. 自动归档原始证据包 `moltskin-evidence-v<VERSION>-macos-arm64.tar.gz`（含 `build-manifest.json`、`junit.xml`、`pytest.log`、`acceptance-report.json`、`acceptance-report.md`）并连同 `.dmg`、`.sha256` 一并上传至 GitHub Release；
6. 自动 `curl -sIL` 验证公网下载链接返回 `HTTP 200`（杜绝 404）。

### 8.4 双端（macOS + Windows 11 真机）正式发包硬性签收清单

任何正式版本（`v1.0.x`）构建安装包并对外发布前，除跑通上述编译、签名与 `run_native_acceptance.py`（100+ 项）外，**必须在 macOS 真机与 Windows 11 真机（Session 1 交互式桌面会话）上对打包产物同时跑通以下端到端签收项**，缺任何一端实测日志不得发版：

1. **内核与指纹/行为基准**：打包产物内置 `Chromium` / `Browser\chrome.exe` 的 `--version --moltskin-capabilities` 探针数达标，`chromium/benchmark_fingerprint.py`（`20/20`）与 `chromium/benchmark_behavioral.py`（`6/6`）全绿。
2. **双关闭路径持久化闭环**：新建/已有环境写入持久化 Cookie 与 LocalStorage → 分别测试**面板优雅关闭（`stop()`）**与**窗口右上角原生 `X` 关闭** → 重启环境确认登录态完整保留且 `needs_review == 0`。
3. **团队同步与全量备份「双启动闭环」**：在已启动过的环境上分别执行 `sync.pull` 与 `backup.restore` → `Launch 1` 开窗并关窗 → 校验磁盘 `Default/Network/Cookies` 行数 `> 0`（Windows `icacls` 含 `S-1-15-3-*` 与 `Low Mandatory Level`）→ `Launch 2` 二次重开确认登录态 100% 不掉。
4. **Windows 安装器与便携包自更新闭环**：验证 Inno Setup 安装包（含 `{app}\data\updates\` 覆盖升级，退出码 `0`）与便携 `.zip` 原地更新后正常拉起面板与环境窗口，托盘无多余原生 Chromium 图标泄漏。

### 8.5 Chromium 上游版本升级流程

- 巡检最新 Stable 版本（零费用、免 Key）：
  ```bash
  uv run python chromium/rebase_upstream.py check --channel stable --json
  ```
- 半自动隔离 Rebase（POSIX 文件锁防重入 + 单补丁临时分支 + 可选 `--ai-fix` 冲突文件白名单）：
  ```bash
  uv run python chromium/rebase_upstream.py rebase \
    --chromium-dir "$HOME/chromium-baseline/src" \
    --target-version <新版本> --target-ref <commit> --ai-fix
  ```
- 导出补丁并创建 Draft PR（**绝不直推 `main`**）：
  ```bash
  uv run python chromium/rebase_upstream.py export \
    --chromium-dir "$HOME/chromium-baseline/src" \
    --base-commit <commit> --target-version <新版本> --draft-pr
  ```
- 本机定时巡检脚本：`./chromium/schedule_rebase.sh` 与 `chromium/com.moltskin.chromium-rebase.plist.template`（API Key 仅放 gitignored `.env`，绝不入库）。
