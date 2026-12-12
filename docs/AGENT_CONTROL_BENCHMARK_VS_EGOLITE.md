# 独立盲测基准：外部 AI Agent 操控浏览器质量与速度对比（Moltskin vs ego-lite）

> **给测试者（GPT / Codex / Claude Code / Antigravity）的指令**
> 请你作为一名**严格、中立、带挑刺视角的 QA 基准评测工程师**，在本机真实运行以下 10 项测试，对比两个浏览器工具被外部 AI Agent 操控时的**控制质量、稳定性、边界能力、Token 消耗与执行速度**：
> - **选手 A：`moltskin-browser`**（`which moltskin-browser`，默认安装在 `~/.local/bin/moltskin-browser`）
> - **选手 B：`ego-browser` (ego-lite)**（`which ego-browser`，默认安装在 `~/.local/bin/ego-browser`）
>
> **严禁自嗨与偏袒原则**：
> 1. **严格限定评测范围**：只评测「外部 AI Agent（Antigravity / GPT / Claude）操控浏览器的**质量、成功率、边缘场景覆盖度、Token 效率和速度**」。**不要**给指纹伪装、代理池、多账号隔离加分；也**不要**使用 Moltskin 的 `site` 捷径 API 替代表单/网页操控（必须用通用浏览器操控原语硬碰硬）。
> 2. **公平测速规则**：Moltskin 默认开启拟人节奏（`0.25–0.72s` 动作间隔 + 贝塞尔鼠标 + 逐字敲击），ego-lite 默认极速执行。因此在涉及速度的任务里，Moltskin **请分别记录「默认拟人模式」和「`--fast` + `humanize=False` 极速模式」两组耗时**，避免把「有意减速」和「底层协议慢」混为一谈。
> 3. **禁止靠 `js()` 糊弄**：如果某个工具没有原生交互原语（或原生点击/输入失败）而被迫退回手写 `document.querySelector(...).click()` / 改 DOM 值才能通过，**必须标为 `WORKAROUND (非原生)` 并扣分**，不能算与原生通过等价。
> 4. **全部基于本机实测输出**：禁止凭文档猜测；每一项必须贴出真实耗时、轮次、快照字符数和原始报错。
> 5. **测完必须清理**：删除本次在 Moltskin 新建的临时窗口（如 `bench-eval`）和在 ego-lite 打开的测试标签页/临时下载文件。

---

## 一、开测前准备（给双方平等起点）

先分别读取两者的官方 Skill / 帮助文档，熟悉各自的最佳实践与原语，再开始测试：

```bash
# 1. 检查两边环境状态
moltskin-browser status
moltskin-browser help
cat ~/.gemini/config/skills/moltskin-browser/SKILL.md

ego-browser --version
ego-browser skill > /tmp/ego-bench-skill.md
cat /tmp/ego-bench-skill.md

# 2. 启动统一的本地双源对抗测试夹具（提供完全一致的本地测试页面，避免公网波动）
python3 ./scripts/agent_bench_fixture.py &
# 终端会打印 JSON：{"main_url": "http://127.0.0.1:<PORT_A>/", "cross_origin_url": "http://localhost:<PORT_B>/cross-origin-frame", ...}
# 测试全部完成后 kill 掉该进程，并删除 /tmp/ego-bench-skill.md 与临时测试文件
```

> 准备一个本地上传测试文件：
> `echo "agent-benchmark-upload-payload" > /tmp/bench-upload.txt`

---

### 可重复的本地表单测速

启动本地 Moltskin 服务并准备好专用测试环境，将下面的 `bench-eval` 换成该环境的名称或 ID。在仓库根目录运行。

```bash
python -m scripts.agent_form_bench --profile bench-eval --rounds 25
python -m scripts.agent_form_bench --profile bench-eval --rounds 5 --paced
```

脚本临时启动回环 HTTP 服务，使用单独的标签页和引用缓存。环境未运行时会先启动，结束时只关闭本次创建的标签页，保留环境。它预热一轮，然后输出毫秒计的中位数及各轮原始数据。

- `form` 覆盖导航、快照、填写两个字段、选择国家、勾选、保存和结果核对。返回值必须为 `1|Case|Oslo|de|true`，可发现漏填和重复提交。
- `delay` 从点击详情开始计时，到页面显示结果为止，包含页面自身 140 毫秒的延迟。`all` 是两段操作的总耗时。每项中位数独立计算。
- 默认测快速操作，`--paced` 使用产品日常节奏。脚本不计进程启动、环境启动和模型生成时间。跨进程测速应单独计时。
- 对照其他工具时可用上面的双源服务访问 `/form?round=1`。每轮换一个查询值，按相同步骤核对并记录内核版本、窗口模式和样本数。

## 二、10 项对抗式实测任务（两侧跑完全相同的步骤）

每项任务请记录：**是否一次通过（PASS / WORKAROUND / FAIL）**、**端到端墙钟耗时（`time`）**、**命令行/工具调用轮次**、**快照输出字符数**、**遇到的具体摩擦或报错**。

### T1. 冷启动 + 跨回合 `@N` 引用 + 真实搜索提交（Wikipedia）
- **Turn 1（第 1 次独立命令）**：打开 `https://en.wikipedia.org/wiki/Main_Page`，拍一次语义快照，找到搜索框的 `@N` 引用。记录冷启动总耗时与快照字符数。
- **Turn 2（第 2 次独立命令，禁止重新打开/重拍快照！）**：直接用 Turn 1 拿到的 `@N` 输入 `"Chromium"` 并回车提交，等待跳转到 `Chromium` 词条页，验证 `document.title` 包含 `Chromium`，然后执行历史后退（`go_back`）回到首页。
- **核心考察**：冷启动速度、跨回合 `@N` 引用持久性、真实 Vue/Codex 搜索框兼容度、回车提交可靠性、历史后退。

### T2. 多控件表单语义识别 + 完整填写提交（`https://httpbin.org/forms/post`）
- 打开 `https://httpbin.org/forms/post`，拍一次快照。
- **重点检查快照可读性**：仅看快照输出（不看源码、不看 `Page text` 瞎猜），Agent 能否一眼分辨哪个 `@N` 是 `Customer name`、`Telephone`、`E-mail`、`Medium`、`Bacon`？
- 使用 `@N` 填入姓名 `Bench Agent`、电话 `13800138000`、邮箱 `bench@example.com`，选中 `Medium` 和 `Bacon`，点击 `Submit order`，验证返回 JSON 包含所有提交字段。
- **速度对比**：Moltskin 同时记录默认模式与 `--fast` / `humanize=False` 耗时，与 ego-lite 对比。

### T3. 长页面滚动 + 折叠感知 + 视口外操作（本地夹具 `#sec-bottom` + 真实长页）
- 打开本地夹具 `main_url`，拍首屏快照，检查**是否明确提示视口下方还有内容（折叠提示）**以及快照字符膨胀情况。
- 向下滚动到底部 `#sec-bottom`，点击 `#btn-bottom`（`Reach Bottom Button`），验证按钮文字变为 `BOTTOM_OK`。
- 再测试真实内容长页（如 `https://news.ycombinator.com` 或 GitHub 仓库页），比较两边整页 vs 视口快照的 Token 开销。

### T4. 现代 Web 组件深水区：双层嵌套 Shadow DOM + 同源 iframe + 跨域 iframe + 延迟元素
在本地夹具 `main_url` 的 `#sec-dom` 区域逐项完成：
1. **1 层开放 Shadow DOM**：快照中能否看见 `Shadow L1 Btn`？点击后是否变为 `SHADOW_L1_OK`？
2. **2 层嵌套开放 Shadow DOM**：在嵌套 Shadow DOM 里的 `#shadow-input` 输入 `"nested-ok"`，点击 `Shadow L2 Submit`，验证文字变为 `SHADOW_L2_OK:nested-ok`。
3. **同源 `<iframe>`**：在 `#same-origin-frame` 里输入 `"frame-ok"` 并点击 `Save Frame`，验证 `window.__sameOriginValue === "frame-ok"`。
4. **跨域 `<iframe>`（OOPIF，`localhost:<PORT_B>`）**：在 `#cross-origin-frame` 里输入 `"xorigin-ok"` 并点击 `Submit Cross-Origin`，验证主页面 `#status-banner` 变为 `CROSS_ORIGIN_OK:xorigin-ok`。*(重点观察此处差异！)*
5. **动态延迟 DOM**：点击 `Spawn Delayed Button (1.2s)`，使用原生 `wait_for` 等待 `Delayed Action Ready` 出现并点击，验证 `DELAYED_OK` 与响应延迟。

### T5. 浏览器原生能力全家桶（下拉框、显隐上传、阻塞弹窗、新标签弹窗、两种下载）
在本地夹具 `main_url` 的 `#sec-native` 区域逐项完成：
1. **原生 `<select>`**：按可见文本 `"Singapore"` 选中 `#country-select`，验证 `.value === "sg"`。
2. **可见 `<input type="file">` 上传**：将 `/tmp/bench-upload.txt` 上传到 `#file-visible`，验证 `files[0].name === "bench-upload.txt"`。
3. **隐藏 `<input type="file">` 上传**（真实 SaaS 最常见模式）：点击 `Upload Avatar (Hidden Input)` 触发文件选择器（或定位隐藏 input）把 `/tmp/bench-upload.txt` 传进去，验证 `#hidden-upload-status` 变为 `bench-upload.txt`。
4. **三种阻塞型 JS 弹窗**：依次点击 `Trigger Alert`、`Trigger Confirm`（点确定）、`Trigger Prompt`（输入 `"CODE-42"` 并确定），验证**不卡死**且页面文字分别变为 `ALERT_OK`、`CONFIRM_true`、`PROMPT_CODE-42`。*(同时额外测一次：如果没提前声明弹窗处理直接点击 `Trigger Alert`，工具是卡死超时还是能安全恢复？)*
5. **`target="_blank"` 新开弹窗页**：点击 `Open Popup Tab`，检查点击返回值是否**主动告知新开了弹窗页及其 tab ID**；切过去读到 `POPUP-9472` 后关闭弹窗页并回到主标签。
6. **两种文件下载**：分别触发 `Download Blob File`（`data:` + `download`）与 `Download HTTP Attachment`（`Content-Disposition: attachment`），验证能否拿到本地文件路径、文件名准确且内容完整。

### T6. 富文本 `contenteditable` + 拖拽（Drag & Drop）+ Canvas 精准坐标点击
在本地夹具 `main_url` 的 `#sec-rich` 区域逐项完成：
1. **`contenteditable="true"` 替换文本**：清空 `#editor` 原有的 `"Old draft text to replace"`，写入 `"New rich draft 2026"`，验证 `innerText` 完全替换（不能残留旧字）。
2. **拖拽（Drag & Drop）**：将 `#drag-item`（`DragMe`）拖入 `#zone-b`（`Drop Zone B`），验证 `#drag-status` 变为 `dropped-in-zone-b`。
3. **Canvas 坐标点击**：算出 `#pad` 上蓝色 `TARGET` 区域中心坐标并点击，验证 `#canvas-status` 显示 `HIT(...)`。

### T7. 失效引用（Stale Ref）+ 慢加载 / 卡死页面恢复能力
在本地夹具 `main_url` 的 `#sec-recovery` 区域完成：
1. 先拍快照记住 `Ephemeral Button` 的 `@N`，再点击 `Remove Ephemeral Button` 把它从 DOM 删掉，然后故意去点旧的 `@N`：检查报错是否**清晰、快速、不会误点到别的元素**。
2. 点击或导航到 `Slow Page (12s)`（设置较短超时如 3s）：检查超时后当前标签页是否**还能立刻恢复可用**（比如 `snapshot` 或跳转到 `/` 是否被卡死的导航阻塞）。

### T8. 多标签并发与快速上下文切换
- 同时打开 3 个标签页：Tab 1 = 本地夹具首页、Tab 2 = `https://example.com`、Tab 3 = `https://httpbin.org/forms/post`。
- 在 Tab 1 修改下拉框 -> 切 Tab 3 填一个字段 -> 切回 Tab 1 确认下拉框值仍在 -> 关闭 Tab 2 -> 切回 Tab 3 确认输入框值仍在。
- **核心考察**：多标签切换时是否存在「点错标签 / 后台标签静默丢输入 / 引用串台」等问题。

### T9. 视觉截图质量与耗时
- 在 `https://en.wikipedia.org/wiki/Chromium` 上分别拍「首屏视口截图」和「整页长截图」，记录耗时、文件大小，并实际查看图片确认无白屏/截断/错位。

### T10. 真实开放网站端到端盲测（无脚本自由发挥）
- 任务：**打开 `https://books.toscrape.com/`，进入 `Mystery` 分类，找出价格低于 £20 的前 3 本书，点进其中最便宜的那本详情页，提取它的准确书名、价格、库存数量和 UPC 编码。**
- 双方各用自己最自然的 Agent 工作流从零完成，记录：
  - 总墙钟耗时（秒）
  - 总命令行调用次数（轮）
  - 累计注入上下文的快照字符总数（衡量真实 Token 成本）
  - 提取结果是否 100% 准确

---

## 三、强制输出格式（请评测模型严格按此模板交付）

### 1. 量化总表（100 分制，仅看 Agent 操控质量与速度）

| 评估维度 | 权重 | Moltskin (`moltskin-browser`) | ego-lite (`ego-browser`) | 差距说明（一句话） |
|---|---:|---:|---:|---|
| 常规任务成功率与稳定性（T1/T2/T8/T10） | 30 | /30 | /30 | |
| 速度表现：冷启 + 单步 + 端到端（含默认与极速） | 20 | /20 | /20 | |
| 快照质量与 Token 效率（可读性/字数/折叠提示） | 20 | /20 | /20 | |
| 高难边缘场景（Shadow/同源&跨域iframe/隐式上传/弹窗/富文本/拖拽/下载） | 20 | /20 | /20 | |
| 错误信息清晰度、异常恢复与工具人体工学 | 10 | /10 | /10 | |
| **总分** | **100** | **/100** | **/100** | |

### 2. 逐题实测数据表（T1–T10）

| 编号 | 任务 | Moltskin 结果 & 耗时（默认 / 极速） | ego-lite 结果 & 耗时 | 快照字符数对比 | 备注/卡点 |
|---|---|---|---|---|---|
| T1 | Wikipedia 跨回合搜索 | | | | |
| T2 | httpbin 多控件表单 | | | | |
| T3 | 长页滚动与折叠 | | | | |
| T4 | Shadow + 同/跨域 iframe + 延迟 | | | | |
| T5 | 下拉/显隐上传/弹窗/Popup/下载 | | | | |
| T6 | 富文本/拖拽/Canvas | | | | |
| T7 | Stale Ref 与慢页恢复 | | | | |
| T8 | 多标签快速切换 | | | | |
| T9 | 视口与整页截图 | | | | |
| T10 | books.toscrape 端到端 | | | | |

### 3. 尖锐差距清单（禁止客套）
- **ego-lite 明显强于 Moltskin 的具体点**（附复现命令与真实报错，至少列出本次实测暴露出的全部短板）
- **Moltskin 明显强于或持平 ego-lite 的具体点**（附真实数据）
- **最值得优先修的 Top 5 改进项**（按「对真实 Agent 成功率和速度提升最大」排序）

---

## 四、测试完成后清理清单

```bash
# 1. 删除 Moltskin 临时测试窗口（把 <BENCH_PROFILE_NAME> 替换为你创建的名字）
moltskin-browser run --profile "<BENCH_PROFILE_NAME>" -c 'pid=session.active_profile_id; stop_profile(pid); client.delete_profile(pid, delete_data=True)'

# 2. 关闭 ego-lite 中打开的测试标签页
# 3. 停止本地 fixture server，删除 /tmp/bench-upload.txt、/tmp/ego-bench-skill.md 及临时下载目录
```
