# muse-group-chat — Muse 多人群聊插件 v0.8.6（Muse 专用）

> 本插件为 **Muse 专用**：实现 groupai skill 形态 A（编排器中继）在 Muse 上的传输适配，靠操作 muse.ai 网页 DOM 工作，不适用于其他应用。

用户 + N 个 Muse 在一个群聊里聊天。除了用户，其他参与者都是
Muse：3 个人（用户 + 2 个 Agent）、4 个、5 个……原理一样，
每个 Agent 一个 Muse 账号、一个 Chrome Profile。

这是界面层模拟，不是 Muse 官方功能：没有官方聊天 API，插件靠操作
muse.ai 网页 DOM 发消息、读回复，网页改版可能失效，失效时用面板
“校准”重新点选输入框，或在插件设置页填选择器。

## 规则与特性

1. **不用主聊天，用新的旁路聊天。** 每个 Agent 账号新建一个旁路聊天，
   在那个旁路聊天页面点面板“绑定旁路”。不在绑定的旁路聊天页面时，
   插件绝不取任务、绝不往输入框填字——主聊天永远不会被打扰，
   任务留在中继队列里，回到旁路聊天才执行。
2. **单独 @ 一个时，只有那个 Agent 收到会话请求。**
   例：`@agent_b 只问你` → 只有 agent_b 的旁路聊天收到消息。
3. **一起 @ 多个时走 groupai 串行接力（形态 A）。** 中继把被 @ 的 Agent
   随机排成 Agent 列表（首位任务发起人 `FIRST`、末位 `LAST`/`image_owner`、
   其余 `MIDDLE`），依次投递；每份请求带 `participants` / `queue` / 身份与前序接力字段（`task_plan` / `prev_turns` / `handoff` / `prompt_parts` / `shared_snapshot`）。
   回复末尾的 `[GROUPAI_HANDOFF]` 区块由中继剥离，时间线只显示发言正文，
   接力字段只注入下一位。`FIRST` / `MIDDLE` 必须等到独立成行或紧跟协议字段名的真实 `[GROUPAI_HANDOFF]`
   区块才允许交棒（兼容 `<br>` 换行、加粗与零空格粘连格式，并带原始块兜底；**不会截断正文中提及 `[GROUPAI_HANDOFF]` 的正常句子**）。
4. **不只 3 个人：** 想加 Agent 就加账号 + Profile，角色名填新的名字，
   @ 谁谁进场。不 @ 任何人时，全部在线 Agent 进场；连续发多条消息时中继按 FIFO 串行排队，不会串台。
5. **单聊与并行豁免。** 只 @ 一个 Agent 时按单聊规则处理，不触发串行
   接力；消息带 `#并行` / `【并行】` / `#parallel` 时全员同时收到、
   各自独立执行，不排队、不带接力字段。
6. **媒体接收（图片 / 语音 / 视频）。**
   - **无头模式**：Playwright 直接从网络层 `page.on("response")` 捕获图片与 `.mp3` 语音字节（零 CORS、`*.metaaivm.com` 直拿），未预加载的懒音频复用 `extension/page_hook.js` 兜底；
   - **插件模式**：扩展多层并发捕获（页面同源抓取 → MV3 `background.js` 跨域无 CORS → `page_hook.js` 被动缓存 / React Fiber / 静音点播直拿字节，带 `captureSeq` 防并发串音）；
   - 单个 ≤ 25MB、每轮 ≤ 10 个，自动过滤 Muse 3D 文件占位图标与「查看更多」等工具卡片噪声；中继保存到 `media/` 目录并支持 HTTP `Range`（`206`）拖动进度播放。抓不到的媒体跳过，不阻塞文字回复。
7. **故障跳过与实时中止。**
   - 离线 `@` 目标秒级快失败，不傻等超时；
   - 浏览器关闭、页面刷新或解绑旁路时立即通知下线并中止在途任务；
   - 某成员出错或超时未回复，中继跳过并向其定向推送带 `task_id` 的 `cancel` 事件释放 `busy` 状态，同时通知下一位更新后的 `participants` / `queue` 与身份；末位故障时由**前一位最近发言的健康成员**接管 `LAST` / `image_owner`，无人可接管时系统注明本轮无生图；
   - 独立窗口内置 **「■ 中断」** 按钮，任务卡住时可一键中止本轮队列并通知扩展/无头端点击 Muse 停止生成按钮。
8. **对话历史与配色持久化。** 默认自动持久化到 `history.json`，重启中继不丢记录；需要清空时在独立窗口右上角点击 **「清空历史」**（同时可清理缓存媒体，**不会清空你自定义的 Agent 颜色**）。

## 独立聊天窗口

启动中继时默认自动打开暗色主题独立应用窗口（`--window app`，通过 Edge/Chrome 无地址栏应用模式打开 `chat.html`，找不到浏览器时回退 Tkinter；`--no-window` 仅跑服务）：

- **顶部状态栏**：显示中继连接状态、各 Agent 在线/离线/回复中标签（点击名字插入 `@名字`、**点击彩色小圆点或聊天头像自定义该 Agent 专属颜色**）以及 **「清空历史」** 按钮；
- **实时进度条**：Agent 回复中实时展示当前角色、已接收字数/媒体数、计时器与 **「■ 中断」** 按钮；
- **输入栏**：支持 `#并行` 快捷插入、Enter 发送、Shift+Enter 换行；
- 旁路页面上只保留悬浮状态栏和绑定/解绑/校准按钮。

## 结构

- `relay/relay.py` — 本地中继（Python 标准库，零外部依赖，仅监听 `127.0.0.1` + CORS Origin 白名单）：负责 @ 解析、随机 Agent 列表与 3 态身份、FIFO 串行投递、SSE 实时推任务（`/task-stream`）与时间线推送（`/events`）、接力字段解析/剥离/注入、故障跳过与末位接管、媒体保存与魔数 MIME 识别、历史持久化、手动中断。
  - 可选参数：
    - `--user <称呼>`：发起用户称呼（时间线显示名，默认 `用户`）
    - `--port <端口>`：中继端口（默认 `8765`）
    - `--window app|tk`：独立窗口模式（默认 `app`，无地址栏独立应用窗口；可选 `tk`）
    - `--no-window`：不打开窗口，仅运行中继服务
    - `--history <路径>`：历史持久化 JSON 路径（默认 `../history.json`）
    - `--no-history`：禁用历史读写（测试用）
    - `--stall-timeout <秒>`：扩展无活跃心跳失联阈值（默认 `90` 秒）
    - `--claim-timeout <秒>`：等待扩展接单超时（默认 `30` 秒）
- `relay/chat.html` — 独立聊天窗口前端页面（暗色主题、SSE 实时时间线/在线状态/进度条、自定义 Agent 配色、灯箱、可拖动进度音视频播放、中断与清空历史）。
- `headless/` — **无头免插件 Playwright 托管器（推荐）**：
  - `runner.py`：自动复用本机 Chrome/Edge、自动拉起 `relay.py` 与独立聊天窗口、独立持久化登录目录 `profiles/<角色>/`（支持 `--login` 或导入 `cookies_file`）、底层网络直抓图片与语音字节、SSE 接单与主动探活；
  - `muse_dom.js`：无插件版 DOM 驱动脚本（同步 `v0.8.6` 全部解析与防误判逻辑）；
  - `agents.example.json`：Agent 配置模板（真实 `agents.json`、`profiles/`、`*.cookies.json` 已被 `.gitignore` 忽略）。
- `extension/` — Chrome MV3 插件（v0.8.6），注入 `https://muse.ai/*`：
  - `content.js`：悬浮面板、旁路聊天绑定、SSE 任务接收与断线降级轮询、DOM 自动化发送/流式监听与并发媒体汇总；
  - `page_hook.js`（`MAIN` world，无头模式亦会复用此文件）：被动缓存音频 `fetch`/`XHR` 响应、读取 Muse 自定义音频组件 React Fiber 与静音点播字节兜底（带 `captureSeq` 防串音）；
  - `background.js`（MV3 Service Worker）：无 CORS 跨域带 Cookie 下载受保护媒体资源；
  - `options.html` / `options.js`：角色名、中继地址与自定义 DOM 选择器设置页。

## 安装（方式一：无头免插件托管，推荐——无需开浏览器窗口）

不想装 Chrome 插件、也不想桌面开着多个 Muse 浏览器窗口时，直接用内置的 Playwright 无头托管器（自动复用本机 Chrome/Edge，无需额外下载 Chromium，且会自动拉起 `relay.py` 与独立聊天窗口）：

1. 安装 Playwright（仅需一次）：

   ```bash
   pip install playwright
   ```

2. 复制配置（首次运行 `--login` 也会自动生成 `headless/agents.json`）并完成每个账号**仅一次**的登录与旁路聊天 URL 保存：

   ```bash
   python3 headless/runner.py --login agent_a
   python3 headless/runner.py --login agent_b
   ```

   （会弹一次可见窗口登录 Muse 并停留在要绑定的旁路聊天页面，回车后自动保存登录态到 `headless/profiles/<角色>/` 并把 URL 写入 `headless/agents.json`。也支持在 `agents.json` 中填 `cookies_file` 导入 Cookie-Editor JSON。）

3. 以后一条命令直接启动（**桌面上只弹出「多人群聊」独立窗口，无任何 Muse 浏览器窗口**）：

   ```bash
   python3 headless/runner.py
   ```

   常用参数：`--headed`（调试时显示窗口）、`--no-relay`（连接已运行的 `relay.py`）、`--no-window`（不弹聊天窗口）、`--user <称呼>`。

## 安装（方式二：Chrome 插件模式）

1. 启动中继（保持终端窗口开着）：

   ```bash
   python3 relay/relay.py --user <你的称呼>
   ```

2. 每个 Agent 一个 Chrome Profile（或 Chromium 浏览器），各登一个 Muse 账号。

3. 每个 Profile 里打开 `chrome://extensions`，开启“开发者模式”，
   先运行 `python3 extension/icons/decode_icons.py` 生成图标 PNG（仓库里图标是 base64 文本），再“加载已解压的扩展程序”，选本包的 `extension/` 目录。

4. 点插件的“扩展程序选项”：角色名填该 Agent 的名字（@ 时用的名字），
   中继地址保持 `http://127.0.0.1:8765`，保存。

5. **每个账号新建一个旁路聊天**（不要用主聊天），打开它，
   点右下角面板的“绑定旁路”。绑定后该 Agent 立刻上线接任务。

6. 在中继自动打开的独立聊天窗口发消息：`@agent_a` 只问 agent_a，
   `@agent_a @agent_b` 一起问，不 @ 问全部在线 Agent。

## Windows Chrome 最小化防冻结建议

如果你希望把跑着 Muse 旁路页面的 Chrome 窗口**最小化**到任务栏而不断流/不卡发消息，Windows 下 Chrome 的原生窗口遮挡检测（Occlusion）与后台节流会挂起最小化标签页。建议在启动 Muse 的 Chrome 快捷方式「目标」末尾追加以下参数（重启该 Chrome 生效）：

```text
--disable-features=CalculateNativeWinOcclusion --disable-background-timer-throttling --disable-renderer-backgrounding --disable-backgrounding-occluded-windows
```

（若不方便改快捷方式，保持浏览器窗口置于后台而不最小化也可正常工作。）

## 已知限制

- 媒体靠抓回复 DOM 与页面请求拦截并带登录态下载；若 Muse 前端结构大改或媒体使用未覆盖的新渲染形态，可能抓不到（按降级处理，文字照常进群聊）。附件上传、工具审批不会被自动化，遇到审批卡片要在对应账号页面手动处理。
- 主动探活监控：扩展每 6 秒向中继上报结构化心跳（停止按钮状态、DOM 活跃度、当前字数与媒体数）；只要 Muse 仍在思考/调用工具/生图/生成语音，中继自动续期耐心等待（硬上限 30 分钟），不再用固定 4~5 分钟墙钟超时误杀正常慢任务；仅在扩展失联无心跳（90s）、发送后完全无启动迹象（120s）、或已停止生成却长时间缺 `[GROUPAI_HANDOFF]`（180s）时才判定故障（随时也可点「■ 中断」）。发言是依次进行的，Agent 越多一轮越久。
- 助手消息自动识别采用通用选择器 + 提示词锚点切片（带历史计数校验防误命中旧回复）；如仍异常可在设置页填“助手消息选择器”。
- 各 Agent 的旁路聊天历史里会留下带 `[多人群聊]` 前缀的提示词记录，这是上下文注入的代价——这正是用旁路聊天而不是主聊天的原因。
- 插件能读页面聊天内容，只应本地自用，不要把中继端口暴露到局域网/公网（默认只绑 `127.0.0.1`，不要改成 `0.0.0.0`）。
- 自动化操作网页可能不符合平台规则，账号风险自担；频率保持正常聊天节奏。

## 自测（不需要浏览器）

```bash
python3 tests/smoke_test.py
```

用假的 `agent_a` / `agent_b` / `agent_c` / `agent_d` 客户端运行 **17 项回归测试**，验证：
单 `@` 路由、多行/粘连/加粗/原始 `[GROUPAI_HANDOFF]` 解析与剥离、正文提及 `[GROUPAI_HANDOFF]` 不截断、4 人串行接力（`FIRST`/`MIDDLE`/`LAST`）、`#并行` 豁免、媒体保存与 `video/mp4` MIME 识别、`/media/` HTTP `Range`（`206`/`416`）分片播放、离线 `@` 快失败、错误上报触发故障跳过与末位接管、多轮 FIFO 串行排队、CORS Origin 白名单、页面刷新/断连即时中止在途任务、历史持久化与 `/reset` 清空、手动 `/cancel` 中断与清理 `liveness`、`/state?lite=1` 轻量查询、主动探活心跳续期与失联快失败及定向 `cancel` 事件。
旁路聊天绑定与真实 DOM/音频抓取需在真实 Muse 页面验证。
