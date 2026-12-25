# muse-group-chat — Muse 多人群聊中继器（零依赖 CDP + Muse 内部 RPC 版）

> 本工具为 **Muse 专用**：实现 groupai skill 形态 A（编排器中继）在 Muse 上的传输适配。采用 **Python 标准库直连本机 Chrome/Edge CDP + 复用 Muse 内部解密 RPC 通道 + 独立聊天窗口** 架构——**零 `pip install` 第三方依赖、零浏览器插件、零 DOM 文本/媒体抓取、平时零 Muse 浏览器窗口**。

用户 + N 个 Muse 在一个群聊里聊天。每个 Muse 账号使用独立的无头持久化 Profile，后台以 `--headless=new` 静默运行，直接复用 Muse 前端自带的 `Noise_XX_25519_AESGCM_SHA256` 网关 RPC 客户端（`sessions.list` / `identity` / `chat.stream` / `chat.subscribe` / `chat.cancel` / `fs.raw`）。

## 核心特性

1. **界面内一键弹窗登录与自动鉴权（告别命令行和手写配置）。**
   - 在聊天窗口点击 **「+ 登录账号」**，后台自动弹出隔离登录窗口打开 `https://muse.ai/`；
   - 登录成功后通过 `/api/auth/check` 自动检测鉴权通过，读取角色名（`identity`）与全部会话列表（`sessions.list`），**自动关闭登录窗口**并切回后台 `--headless=new` 无头运行；
   - 账号与选中会话自动持久化到 `headless/accounts.json`（兼容自动迁移旧版 `headless/agents.json`），登录态过期时页面直接标红提示并支持一键重登。
2. **查看全部会话、自由切换与直接新建会话。**
   - 在 **「⚙ 账号与会话」** 抽屉中可查看每个账号下的全部 Muse 会话（主聊与旁聊），下拉框即选即切（毫秒级生效，无需重载页面）；
   - 点击 **「+ 新建会话」** 可直接为该账号创建新旁路会话并加入群聊；
   - 每个账号支持 **「进群」** 勾选开关，灵活控制本轮哪些 Agent 参与群聊，双击称呼可自定义 `@` 显示名。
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
│   ├── relay.py            # 本地中继（编排器 + /accounts/* API + 安全媒体服务 + 独立应用窗口启动）
│   └── chat.html           # 暗色独立聊天窗口（账号与会话抽屉、一键登录/建会话、SSE 实时推流、灯箱与 Range 播音）
└── tests/
    └── smoke_test.py       # 22 项回归自测（无需真实 Muse 账号与浏览器）
```

## 快速开始

只需要 **Python 3** 与本机已安装的 **Google Chrome 或 Microsoft Edge**，无需安装任何第三方库：

```bash
python3 relay/relay.py --user <你的称呼>
# 或使用等价入口：
python3 headless/runner.py --user <你的称呼>
```

1. 首次启动会自动弹出「多人群聊」独立窗口并展开 **「账号与会话」** 面板；
2. 点击 **「+ 登录账号」**，在弹出的窗口登录你的 Muse 账号（登录完成后窗口自动关闭并在后台无头上线）；
3. 为每个账号下拉选择要加入群聊的会话，或点击 **「+ 新建会话」** 直接创建新旁路会话；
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

运行 **22 项回归测试**，覆盖：单 `@` 路由、`SKILL.md` §3.2 转发格式、多行/粘连/加粗/原始 `[GROUPAI_HANDOFF]` 解析与剥离、正文提及 `[GROUPAI_HANDOFF]` 不截断、4 人串行接力、`#并行` 豁免、媒体保存与 `video/mp4` 识别、`/media/` HTTP `Range`（`206`/`416`）、离线 `@` 快失败、故障跳过与末位接管、多轮 FIFO 排队、本机 CORS 白名单、断连/刷新即时中止、历史持久化与 `/reset`、手动 `/cancel`、主动探活心跳与定向 `cancel`、安全加固（`405`/XSS 中和/SSRF 拦截/400）、邮箱 `@` 与正文关键词解析、角色大小写规范化、RFC 6455 WebSocket 编解码，以及 `/accounts/*` 账号/会话管理与旧配置自动迁移。
