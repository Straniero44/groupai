# muse-group-chat — Muse 多人群聊中继器（零依赖 CDP + Muse 内部 RPC 版）

> 本工具为 **Muse 专用**：实现 groupai skill 形态 A（编排器中继）在 Muse 上的传输适配。采用 **Python 标准库直连本机 Chrome/Edge CDP + 复用 Muse 内部解密 RPC 通道 + 独立聊天窗口** 架构——**零 `pip install` 第三方依赖、零浏览器插件、零 DOM 文本/媒体抓取、平时零 Muse 浏览器窗口**。

用户 + N 个 Muse 在一个群聊里聊天。每个 Muse 账号使用独立的无头持久化 Profile，后台以 `--headless=new` 静默运行，直接复用 Muse 前端自带的 `Noise_XX_25519_AESGCM_SHA256` 网关 RPC 客户端（`sessions.list` / `identity` / `chat.stream` / `chat.subscribe` / `chat.cancel` / `fs.raw`）。

## 核心特性

1. **左侧侧边栏「号池 + 群聊」双视图架构（告别命令行和手写配置）。**
   - **🗂 号池**：集中添加/删除/管理所有 Muse 账号及每个账号的全部会话。点击 **「+ 添加 Muse 账号」** 自动弹出隔离登录窗口，登录成功后经 `/api/auth/check` 自动鉴权、读取角色名（`identity`）与全部会话列表（`sessions.list`），**自动关闭登录窗口**并切回后台 `--headless=new` 无头运行；支持改名、专属配色、一键新建会话、刷新/重连、重登、删除账号（级联移出各群聊并可选清理本地缓存），登录态过期自动标红提示；
   - **💬 群聊**：支持新建/重命名/删除**多个独立群聊**，每个群聊拥有独立的成员列表、聊天历史时间线、实时状态栏与中断/清空操作。
2. **精细化群成员管理与账号唯一约束。**
   - 在每个群聊的 **「👥 管理成员」** 面板中，可从号池自由挑选任意账号的任意可发送会话加入群聊（自动过滤并禁用 `can_send_messages: false` 的只读会话，也可现场 **「+ 新建会话」**）；
   - **同一群聊禁止添加同一账号的不同会话**（前后端双重强制拦截，已入群账号可在成员行内直接下拉更换会话或移出）；
   - **同一账号可在不同群聊中绑定不同会话**，后台仍仅需 1 个无头实例按任务 `session_id` 动态路由；账号与群聊配置自动持久化到 `headless/accounts.json`（兼容自动迁移旧版 `accounts.json` 与 `agents.json`）。
3. **直走 Muse 内部 RPC，彻底根治 DOM 抓取、丢消息与多气泡截断问题。**
   - 文字与整轮生命周期同步监听 `delta.text_append` / `delta.message_done` / `message.assistant` / `delta.tool_*` / `agent.status` / `task.status`（对齐 Muse 停止按钮的活跃态判定），单轮内多条连续消息与工具调用后的延迟回复会按序完整拼接，不再被中途过渡消息或 0 字工具气泡提前截断；
   - 图片与语音同时监听 `delta.presentation` 与 `message.assistant` 附件列表，结合 `chat.history`（`chat_events`）终扫与断线自愈对账，通过 `fs.raw`（兜底 `fs.read`）拉取原生 `Blob`，**天然与本轮消息绑定**，绝不会混入懒加载旧图、3D 文件图标或旧语音波形；
   - 每轮独立 `AbortController` + `subscriptionTag` 订阅 `chat.subscribe` 并在结束后自动释放，配合云端 VM 休眠自动唤醒与断线重订，避免并行或连续 `@` 时漏接回复；
   - 点击 **「■ 中断」** 直接调用 `chat.cancel` 精准停止生成。
4. **严格遵循 groupai 形态 A 串行协议。**
   - 单独 `@` 一人走单聊；`@` 多人或不 `@` 走串行接力（随机排 `participants`，首位 `FIRST`、末位 `LAST/image_owner`、其余 `MIDDLE`）；带 `#并行` / `【并行】` / `#parallel` 全员独立并行；
   - 转发消息严格按 `SKILL.md` §3.2 字段格式组织（列表字段与 `handoff` / `prompt_parts` 间自动留空行防 Markdown 缩进错乱，不重复堆积前序整段原文），`[GROUPAI_HANDOFF]` 区块由中继剥离，仅正文进入时间线；
   - 支持主动探活心跳续期、故障跳过、末位接管、FIFO 串行排队、HTTP `Range`（`206`/`416`）音视频拖动播放、自定义 Agent 配色与历史持久化。
5. **本地安全加固。**
   - 仅监听 `127.0.0.1`，CORS 严格白名单仅允许本机回环源；
   - 状态变更接口仅接受 `POST`（拦截跨站 `GET` CSRF）；
   - `/media/` 启用安全媒体 MIME/扩展名白名单与 `X-Content-Type-Options: nosniff`（非媒体文件强制附件下载中和同源 XSS），`_download_source_url` 禁止访问内网/环回地址防 SSRF。

## 目录结构

```text
muse-group-chat/
├── headless/
│   ├── cdp.py              # 零依赖 Python 标准库 RFC 6455 WebSocket + 本机 Chrome/Edge CDP 控制器
│   ├── muse_rpc.js         # MAIN world Muse 内部 RPC 桥（复用 React Context 网关 sendRequest / onEvent / fs.raw）
│   ├── manager.py          # 多账号持久化、一键弹窗登录、会话管理与后台 --headless=new RPC 工作线程
│   └── runner.py           # 兼容启动入口（直接转发启动 relay.py）
├── relay/
│   ├── relay.py            # 本地中继（多群聊编排器 + /accounts/* & /groups/* API + 安全媒体服务 + 独立应用窗口启动）
│   └── chat.html           # 暗色独立聊天窗口（左侧「号池 / 群聊」侧边栏、多群聊与成员管理、SSE 实时推流、灯箱与 Range 播音）
└── tests/
    └── smoke_test.py       # 23 项回归自测（无需真实 Muse 账号与浏览器）
```

## 快速开始

只需要 **Python 3** 与本机已安装的 **Google Chrome 或 Microsoft Edge**，无需安装任何第三方库：

```bash
python3 relay/relay.py --user <你的称呼>
# 或使用等价入口：
python3 headless/runner.py --user <你的称呼>
```

1. 首次启动会自动弹出「多人群聊」独立窗口，无账号时自动停留在左侧 **「🗂 号池」** 页；
2. 点击 **「+ 添加 Muse 账号」**，在弹出的窗口登录你的 Muse 账号（登录完成后窗口自动关闭并在后台无头上线）；
3. 切换到左侧 **「💬 群聊」**（或点 `+ 新建` 创建新群聊），点击 **「👥 管理成员」** 从号池挑选账号与会话加入群聊（同一群聊每个账号仅允许加入 1 个会话）；
4. 在底部输入框发送消息即可开始多人群聊（关闭独立聊天窗口会自动优雅停止所有后台无头会话）。

常用参数：
- `--port <端口>`（默认 `8765`）
- `--user <称呼>`（时间线中的用户显示名，默认 `用户`）
- `--accounts <路径>`（账号配置文件路径，默认 `headless/accounts.json`）
- `--browser auto|chrome|edge|<路径>`（指定本机浏览器）
- `--headed`（调试模式：让后台托管的 Chrome/Edge 窗口可见）
- `--window app|tk` / `--no-window`
- `--history <路径>` / `--no-history` / `--media-dir <路径>`
- `--stall-timeout <秒>`（默认 `90`）、`--claim-timeout <秒>`（默认 `30`）

## 自测（不需要浏览器）

```bash
python3 tests/smoke_test.py
```

运行 **23 项回归测试**，覆盖：单 `@` 路由、`SKILL.md` §3.2 转发格式、多行/粘连/加粗/原始 `[GROUPAI_HANDOFF]` 解析与剥离、正文提及 `[GROUPAI_HANDOFF]` 不截断、4 人串行接力、`#并行` 豁免、媒体保存与 `video/mp4` 识别、`/media/` HTTP `Range`（`206`/`416`）、离线 `@` 快失败、故障跳过与末位接管、多轮 FIFO 排队、本机 CORS 白名单、断连/刷新即时中止、历史持久化与 `/reset`、手动 `/cancel`、主动探活心跳与定向 `cancel`、安全加固（`405`/XSS 中和/SSRF 拦截/400）、邮箱 `@` 与正文关键词解析、角色大小写规范化、RFC 6455 WebSocket 编解码、`/accounts/*` 账号/会话管理与旧配置自动迁移，以及 `/groups/*` 多群聊 CRUD、同一群聊禁止重复添加同账号多会话（HTTP 400）与删号级联清理。
