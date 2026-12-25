# muse-group-chat — Muse 多人群聊中继器（无头免插件版，Muse 专用）

> 本工具为 **Muse 专用**：实现 groupai skill 形态 A（编排器中继）在 Muse 上的传输适配。采用 **Playwright 无头托管 + 本地中继 + 独立聊天窗口** 架构——无需安装浏览器插件、无需桌面常开多个 Muse 浏览器窗口、无窗口最小化冻结问题。

用户 + N 个 Muse 在一个群聊里聊天。除了用户，其他参与者都是 Muse：3 个人（用户 + 2 个 Agent）、4 个、5 个……原理一样，每个 Agent 对应一个 Muse 账号和一份独立的无头持久化 Profile 目录。

这是界面层自动化托管，不是 Muse 官方 API：由 Playwright 在后台静默打开各账号的 `muse.ai` 旁路聊天页面收发消息并抓取媒体，若 Muse 网页改版可在 `headless/agents.json` 中微调选择器。

## 核心规则与特性

1. **只用专用旁路聊天，不打扰主聊天。** 每个 Agent 账号新建一个旁路聊天（`/thread/<uuid>`），首次登录保存该旁路 URL 到 `headless/agents.json`，后台会话只在该旁路页面执行。
2. **单独 @ 一个时，只有那个 Agent 收到请求。**
   例：`@agent_b 只问你` → 仅 `agent_b` 执行单聊，不触发串行接力。
3. **一起 @ 多个或不 @ 时走 groupai 串行接力（形态 A）。**
   - 中继将在线目标 Agent 随机排成 Agent 列表（首位任务发起人 `FIRST`、末位 `LAST`/`image_owner`、其余 `MIDDLE`），依次投递；
   - 每份请求带 `participants` / `queue` / 身份与前序接力字段（`task_plan` / `prev_turns` / `handoff` / `prompt_parts` / `shared_snapshot`）；
   - 回复末尾的 `[GROUPAI_HANDOFF]` 区块由中继剥离，时间线只显示发言正文，接力字段仅注入下一位；
   - `FIRST` / `MIDDLE` 必须等到独立成行或紧跟协议字段名的真实 `[GROUPAI_HANDOFF]` 区块才允许交棒（兼容 `<br>` 换行、加粗、零空格粘连及原始块兜底；**不会截断正文中提及 `[GROUPAI_HANDOFF]` 的正常句子**）；
   - 连续发多条消息时按 FIFO 串行排队，不会串台。
4. **单聊与并行豁免。** 只 `@` 一个 Agent 时走单聊规则；消息带 `#并行` / `【并行】` / `#parallel` 时全员同时独立执行，不排队、不带接力字段。
5. **媒体接收（图片 / 语音 / 视频）。**
   - Playwright 直接在网络层（`page.on("response")`）拦截图片与 `.mp3` 语音字节（零 CORS），结合 `headless/page_hook.js` 兜底懒加载语音；
   - 按聊天列水平边界精准过滤左右侧边栏头像与落地页静态图，自动屏蔽 Muse 3D 文件占位图标与「查看更多」等 UI 噪声；
   - 单个 ≤ 25MB、每轮 ≤ 10 个，中继保存至 `media/` 并支持 HTTP `Range`（`206`）拖动进度播放，独立窗口内联展示图片灯箱与音视频播放器。
6. **主动探活、故障跳过与实时中止。**
   - 离线 `@` 目标秒级快失败；
   - 托管端定期向中继上报结构化心跳（停止按钮状态、DOM 活跃度、当前字数与媒体数）：只要 Muse 仍在思考、读写共享文件、生图或生成语音，中继自动续期耐心等待（硬上限 30 分钟），绝不误杀长耗时任务；
   - 仅在托管端失联无心跳（默认 90s）、发送后完全无启动迹象（120s）或停止生成后长时间缺 `[GROUPAI_HANDOFF]`（180s）时判定故障跳过，并向对应会话定向推送带 `task_id` 的 `cancel` 事件释放占用；末位故障时由**前一位最近发言的健康成员**接管 `LAST` / `image_owner`；
   - 独立窗口内置 **「■ 中断」** 按钮，随时一键中止本轮任务并触发 Muse 停止生成。
7. **对话历史与自定义配色持久化。** 对话记录与各 Agent 自定义颜色自动持久化到 `history.json`；点击独立窗口右上角 **「清空历史」** 可清空历史与缓存媒体（保留自定义配色）。

## 独立聊天窗口

运行 `headless/runner.py` 时默认自动启动 `relay.py` 并弹出暗色主题独立应用窗口（`--window app`，通过本机 Edge/Chrome 无地址栏应用模式打开 `chat.html`，找不到浏览器时回退 Tkinter；`--no-window` 仅跑服务）：

- **顶部状态栏**：显示中继连接状态、各 Agent 在线/离线/回复中标签（点击名字插入 `@名字`，**点击彩色圆点或聊天头像自定义该 Agent 专属颜色**）以及 **「清空历史」** 按钮；
- **实时进度条**：Agent 回复中实时显示当前角色、进度、计时器与 **「■ 中断」** 按钮；
- **输入栏**：支持 `#并行` 快捷插入、Enter 发送、Shift+Enter 换行。

## 目录结构

```text
muse-group-chat/
├── headless/
│   ├── runner.py              # Playwright 无头多 Agent 托管器（自动复用本机 Chrome/Edge，自动拉起 relay.py）
│   ├── muse_dom.js            # 页面 DOM 自动化与聊天列精准文本/媒体提取
│   ├── page_hook.js           # MAIN world 语音响应被动缓存、React Fiber 提取与静音点播兜底
│   └── agents.example.json    # Agent 配置模板（真实 agents.json / profiles/ / *.cookies.json 已 gitignore）
├── relay/
│   ├── relay.py               # 本地中继（Python 标准库，仅监听 127.0.0.1 + CORS Origin 白名单）
│   └── chat.html              # 独立聊天窗口前端（SSE 实时推流、自定义配色、灯箱、Range 音视频播放）
└── tests/
    └── smoke_test.py          # 20 项回归自测（无需浏览器）
```

## 快速开始

### 1. 安装依赖（仅需一次）

自动复用本机已安装的 Google Chrome 或 Microsoft Edge，无需额外下载 Chromium：

```bash
pip install playwright
```

### 2. 为每个角色完成一次性登录（自动新增或更新配置）

直接运行 `--login <角色名>` 即可（无需提前手改 `headless/agents.json`：角色不存在会自动新增条目，已存在则更新其登录态与旁路 URL）：

```bash
python3 headless/runner.py --login agent_a
python3 headless/runner.py --login agent_b
```

- 会弹出一次可见窗口：登录对应 Muse 账号，点进该账号的**专用旁路聊天（`/thread/<uuid>`）**后回终端按回车；
- 自动保存登录态到 `headless/profiles/<角色>/` 并写入或更新 `side_chat_url`；
- 也支持在 `headless/agents.json` 中填写 `cookies_file` 导入 Cookie-Editor 导出的 JSON。

### 3. 一键无头启动（以后只需这一条命令）

```bash
python3 headless/runner.py --user <你的称呼>
```

桌面上只弹出「多人群聊」独立窗口，各 Agent 在后台纯无头静默上线；关闭独立聊天窗口时会自动优雅退出全部后台会话。

常用参数：
- `headless/runner.py`：
  - `--config <路径>`：指定配置文件（默认 `headless/agents.json`）
  - `--login [ROLE]`：打开可见窗口登录并保存旁路 URL
  - `--headed`：调试模式，显示 Playwright 浏览器窗口
  - `--no-relay`：连接已单独运行的 `relay.py`
  - `--no-window`：不弹出独立聊天窗口
  - `--user <称呼>`：设置时间线中的用户显示名
- `relay/relay.py`（单独启动中继时可用）：
  - `--port <端口>`（默认 `8765`）、`--user <称呼>`、`--window app|tk`、`--no-window`
  - `--history <路径>` / `--no-history`
  - `--stall-timeout <秒>`（默认 `90`）、`--claim-timeout <秒>`（默认 `30`）

## 已知限制

- 媒体靠网络层拦截与 `page_hook.js` 捕获；若 Muse 前端结构大改导致个别媒体无法抓取，会降级跳过且不阻塞文字回复。附件上传与工具审批卡片不会被自动化处理，遇到审批需 `--headed` 调试介入。
- 若某轮发送后 15~20 秒仍未检测到文字响应，无头托管器会自动在 `headless/` 下保存 `debug_<角色>.png` 与 `debug_<角色>.json` 方便排查。
- 各 Agent 的旁路聊天历史里会留下带 `[多人群聊]` 前缀的提示词记录，这是上下文注入的代价——因此请务必绑定专用旁路聊天而非主聊天。
- 仅限本地自用，不要将中继端口暴露到局域网或公网（默认只监听 `127.0.0.1`）；自动化操作网页频率请保持正常聊天节奏。

## 自测（不需要浏览器）

```bash
python3 tests/smoke_test.py
```

使用模拟客户端运行 **20 项回归测试**，覆盖：单 `@` 路由、多行/粘连/加粗/原始 `[GROUPAI_HANDOFF]` 解析与剥离、正文提及 `[GROUPAI_HANDOFF]` 不截断、4 人串行接力（`FIRST`/`MIDDLE`/`LAST`）、`#并行` 豁免、媒体保存与 `video/mp4` MIME 识别、`/media/` HTTP `Range`（`206`/`416`）分片播放、离线 `@` 快失败、错误上报触发故障跳过与末位接管、多轮 FIFO 串行排队、CORS Origin 白名单、断连/刷新即时中止、历史持久化与 `/reset` 清空、手动 `/cancel` 与清理 `liveness`、`/state?lite=1` 轻量查询、主动探活心跳续期与失联快失败及定向 `cancel` 事件、安全加固（405 拦截 `GET` 变更 / HTML+SVG 媒体中和 / SSRF 防护 / 非对象 JSON 400）、邮箱 `@` 与正文关键词解析边界及角色名大小写规范化。
