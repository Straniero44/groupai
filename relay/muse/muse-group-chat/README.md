# muse-group-chat — Muse 多人群聊中继器（零依赖 CDP + Muse 内部 RPC 版）

> 本工具为 **Muse 专用**：实现 groupai skill 形态 A（编排器中继）在 Muse 上的传输适配。采用 **Python 标准库直连本机 Chrome/Edge CDP + 复用 Muse 内部解密 RPC 通道 + 独立聊天窗口** 架构——**零 `pip install` 第三方依赖、零浏览器插件、零 DOM 文本/媒体抓取、平时零 Muse 浏览器窗口**。

用户 + N 个 Muse 在一个群聊里聊天。每个 Muse 账号使用独立的无头持久化 Profile，后台以 `--headless=new` 静默运行，直接复用 Muse 前端自带的 `Noise_XX_25519_AESGCM_SHA256` 网关 RPC 客户端（`sessions.list` / `identity` / `chat.stream` / `chat.subscribe` / `chat.cancel` / `fs.raw`）。

## 核心特性

1. **左侧侧边栏「号池管理 / 协作管理 / Bot 管理 + 群聊列表」多视图架构（统一深色弹窗与 Toast 风格，告别原生浏览器弹窗与手写配置）。**
   - **🗂 号池管理**：集中添加/删除/管理所有 Muse 账号及每个账号的全部会话（超 5 条自动折叠，一键展开滚动查看）。点击 **「+ 添加 Muse 账号」** 自动弹出隔离登录窗口，登录成功后自动鉴权、读取角色名与全部会话列表并**按账号唯一标识去重覆盖**，**自动关闭登录窗口**并切回后台 `--headless=new` 无头运行；支持改名、专属配色、一键新建会话、刷新/重连、重登、删除账号（级联移出各群聊并可选清理本地缓存）；
   - **🔗 协作管理**：与特定 Skill 协议彻底解耦的通用多 Agent 协作编排系统，支持 **主要协作（自定义 DAG：串行/并行/混合）**、**备用协作（严格串行链）** 与 **并行豁免（`#并行` 模板）** 三种类型；内置通用 `FIRST → MIDDLE → LAST` 默认模板，并首次初始化附带可自由修改或删除的 `groupai` 双人串行主要/备用及并行豁免预设，持久化至 `collab_configs.json`；左侧列表支持关键词搜索、分类筛选标签（全部/主要/备用/并行）、分组折叠及每类超 5 条自动折叠；
     - 节点按**阶段序号（`≥ 1`）** 分层：同序号节点同期并行并执行**严格阶段栅栏同步**（等待前置阶段全部完成后才同批启动），有向连线严格由低序号指向高序号；
     - 点击节点即可配置**输入消息模板**（支持 `{user_msg}`、`{role}`、`{node_name}`、`{stage}`、`{participants}`、`{queue}`、`{next_queue}`、`{next_nodes}`、`{upstream_outputs}`、`{upstream.<节点名>}`、`{upstream.<节点名>.<字段名>}`、`{upstream_fields}`、`{fault_note}`）与**通用输出处理策略**（`show_to_user`、提取模式 `full_text` / `extract_block` / `final_only`、自定义起止标记与剥离、可选 `key: value` 解析、缺失兜底 `fallback_full` / `retry_once` / `fail` 及节点失败策略 `skip` / `abort` / `takeover`）；
   - **🤖 Bot 管理**：预留独立导航入口，供后续扩展各 Bot 人设与路由配置；
   - **群聊列表**：每个群聊条目支持直接 **✎ 重命名** 与 **✕ 删除**，群聊采用三栏布局——右侧独立展示 **📡 会话状态**（同时呈现 Agent 名与会话名）、**⚙ 管理会话**、**🔗 协作配置**（绑定主要协作、备用协作与并行豁免配置，备用协作以「已绑定标签 + 下拉添加」紧凑展示，主要协作支持节点→会话映射并禁止同阶段绑定同一会话）与 **🔀 协作流程** 分层 DAG 流程图（绑定主要协作后即展示拓扑，协作运行时实时高亮各节点状态，单聊与并行自动隐藏）。
2. **精细化会话管理与双重唯一约束。**
   - 在每个群聊右侧的 **「⚙ 管理会话」** 面板中，可从号池自由挑选任意账号的任意可发送会话加入群聊（自动过滤并禁用 `can_send_messages: false` 的只读会话，也可现场 **「+ 新建会话」**）；
   - **同一群聊禁止添加同一账号的不同会话，且已被某群聊绑定的会话禁止重复加入其他群聊**（前后端双重强制拦截，已入群账号可在成员行内直接下拉更换未占用的会话或移出）；
   - **同一账号可在不同群聊中绑定不同会话并真并发收发**，后台仍仅需 1 个无头实例按任务 `session_id` 多路并发路由（不同会话同时收发、互不阻塞，同一会话内自动保序，按群聊精准中断互不影响）；账号与群聊配置自动持久化到 `headless/accounts.json`（兼容自动迁移旧版 `accounts.json` 与 `agents.json`）。
3. **直走 Muse 内部 RPC，彻底根治 DOM 抓取、丢消息与多气泡截断问题。**
   - 文字与整轮生命周期同步监听 `delta.text_append`（按分片序号去重防叠字）/ `delta.message_done` / `message.assistant` / `delta.tool_*` / `agent.status` / `task.status`（对齐 Muse 停止按钮的活跃态判定），**单轮内每条已落盘的文字气泡与图片/语音会按序实时分条显示**（不再憋到整轮结束才合并，同时自动剥离/隐藏内部协议区块，协作接力仍保留完整输出传给下游）；
   - **空闲期常驻监听与重启离线补拉**：所有已加入群聊的会话在非 `runTurn` 期间维持长连接订阅并每 15 秒轻量对账 `chat.history`，Agent 结单后通过后台任务二次补发或定时任务主动发出的文字与媒体会实时推送进群；同时在 `history.json` 持久化各会话同步游标（`session_cursors`），关闭中继期间 Muse 主动发出的消息在下次重开上线时自动按原时间顺序补拉（首次加群仅锚定当前最新 `seq` 不倒灌旧历史，手动清空或删消息不会复活）；
   - 图片与语音同时监听 `delta.presentation` 与 `message.assistant` 附件列表，结合 `transcript_revision` / `chat_event_seq` / `stream_seq` / `occurred_at_ms` 四重基线过滤旧回合回放，并在慢生图或 WS 丢包时通过 `chat.subscribe` 拉取服务端权威状态对账，通过 `fs.raw`（兜底 `fs.read`）拉取原生 `Blob`，**天然与本轮消息绑定**，绝不会混入旧回合回放图片、3D 文件图标或旧语音波形；
   - 每轮独立 `AbortController` + `subscriptionTag` 订阅 `chat.subscribe`（隔离同会话空闲订阅）并在结束后自动释放，配合云端 VM 休眠自动唤醒与断线重订，避免并行或连续 `@` 时漏接回复；
   - **Muse 审批实时转发与决策**：实时监听网关 `approvals.snapshot` 与 `egress.approvals`，当 Agent 触发人工确认（`needs_approval` / `pending_user_confirmation`）时自动保活防超时，并在中继聊天窗口与侧栏弹出审批卡片，支持直接调用 `egress.approval.decide` 完成「仅本次允许 / 本会话允许 / 始终允许 / 拒绝」（支付与凭证类审批自动提示前往 Muse 网页允许并保留拒绝）；
   - 输入框支持中文输入法（IME）防误发、点击聊天流 Agent 头像/名称快捷插入 `@`、键入 `@` 弹出群成员自动补全候选菜单、**Muse 选项小组件（`[[hatch_widget:...]]`）自动解析为可点击快捷选项按钮**（点击填入 `@Agent 选项`，按住 `Shift` 点击直接发送），以及**聊天消息单条悬停删除与「☑ 选择消息」批量多选删除**（支持 `Shift` 连续区间勾选、全选删除、`Esc` 退出、SSE 多窗同步移除及未引用媒体即时清理）；
   - 点击 **「■ 中断」** 直接调用 `chat.cancel` 精准停止生成。
4. **可编排协作路由、全协作锁与协议解耦引擎。**
   - **路由规则**：单独 `@` 一人走单聊（同群内连续分别单独 `@` 不同成员立即并发派发）；**不加 `@`** 仅触发已绑定的主要协作中的会话（未绑定主要协作时拒绝发送）；**手动多 `@`** 若恰好匹配主要协作绑定的会话集合则走主要协作，否则从群聊绑定的**多个备用协作**中按 `@` 会话数量优先匹配节点数最契合的一套并随机分配角色（同距离优先不漏人的方案；被 `@` 人数多于节点时随机抽取并提示未选中成员，少于时随机补齐，无备用协作时拒绝发送）；**`#并行` / `【并行】` / `#parallel`** 需群聊已绑定并行豁免配置才可用（未绑定时前端按钮自动禁用且后端返回 400）；
   - **全协作周期锁与待发送队列悬浮条**：协作一旦启动，参与该协作的全部会话在整个协作期间统一锁定；若新消息命中锁内任意成员（即便尚未轮到该阶段），将自动停留在输入框上方的待发送队列中（不提前污染时间线），支持等待锁解除后自动发送、点击文本或 **「✎ 修改」** 撤销并回填到输入框修改、点击 **「✕ 取消」** 撤回，或点击 **「⚡ 立即发出」** 精准终止冲突任务并立即插队发送（不影响同群其他无关并发成员）；
   - 支持主动探活心跳续期、故障跳过/中止/末位接管、FIFO 排队、HTTP `Range`（`206`/`416`）音视频拖动播放、自定义 Agent 配色与历史持久化。
5. **本地安全加固。**
   - 仅监听 `127.0.0.1`，严格校验 `Host` 与绑定端口的本机回环 `Origin` 白名单（防御 DNS Rebinding 与跨端口 CSRF）；
   - 状态变更接口仅接受 `POST`（拦截跨站 `GET` CSRF），SSE 订阅队列与写入均设上限与超时防慢客户端积压；
   - `/media/` 支持 `GET`/`HEAD`、HTTP `Range` 与分块流式传输，启用路径防逃逸校验、安全媒体 MIME/扩展名白名单与 `X-Content-Type-Options: nosniff`（非媒体文件强制附件下载中和同源 XSS），`_download_source_url` 禁止访问内网/环回地址防 SSRF。

## 目录结构

```text
muse-group-chat/
├── headless/
│   ├── cdp.py              # 零依赖 Python 标准库 RFC 6455 WebSocket + 本机 Chrome/Edge CDP 控制器
│   ├── muse_rpc.js         # MAIN world Muse 内部 RPC 桥（复用 React Context 网关 sendRequest / onEvent / fs.raw）
│   ├── manager.py          # 多账号持久化、一键弹窗登录、会话管理与后台 --headless=new RPC 工作线程
│   └── runner.py           # 兼容启动入口（直接转发启动 relay.py）
├── relay/
│   ├── collab.py           # 通用协作配置存储（主 DAG / 备串行 / 并行）、通用区块提取、KV 合并与模板渲染
│   ├── relay.py            # 本地中继（阶段栅栏 DAG 编排器 + /collabs/* & /accounts/* & /groups/* API + 安全媒体服务）
│   └── chat.html           # 暗色独立聊天窗口（号池/Bot/协作管理、DAG 节点编排器、群聊协作绑定与实时 DAG 流程图）
└── tests/
    └── smoke_test.py       # 29 项回归自测（无需真实 Muse 账号与浏览器）
```

## 快速开始

只需要 **Python 3** 与本机已安装的 **Google Chrome 或 Microsoft Edge**，无需安装任何第三方库：

```bash
python3 relay/relay.py --user <你的称呼>
# 或使用等价入口：
python3 headless/runner.py --user <你的称呼>
```

1. 首次启动会自动弹出「多人群聊」独立窗口，无账号时自动停留在左侧 **「🗂 号池管理」** 页；
2. 点击 **「+ 添加 Muse 账号」**，在弹出的窗口登录你的 Muse 账号（登录完成后窗口自动关闭并在后台无头上线）；
3. 在左侧群聊列表点击默认群聊（或点 `+ 新建` 创建新群聊），在右侧点击 **「⚙ 管理会话」** 从号池挑选账号与会话加入群聊（同一群聊每个账号仅允许加入 1 个会话），并按需绑定 **「🔗 协作配置」**；
4. 在底部输入框发送消息即可开始多人群聊（关闭独立聊天窗口会自动优雅停止所有后台无头会话）。

常用参数：
- `--port <端口>`（默认 `8765`）
- `--user <称呼>`（时间线中的用户显示名，默认 `用户`）
- `--accounts <路径>`（账号配置文件路径，默认 `headless/accounts.json`）
- `--browser auto|chrome|edge|<路径>`（指定本机浏览器）
- `--headed`（调试模式：让后台托管的 Chrome/Edge 窗口可见）
- `--no-window`（仅运行纯中继服务，不自动打开独立应用窗口）
- `--history <路径>` / `--no-history` / `--media-dir <路径>`
- `--stall-timeout <秒>`（默认 `90`）、`--claim-timeout <秒>`（默认 `30`）

## 自测（不需要浏览器）

```bash
python3 tests/smoke_test.py
```

运行 **29 项回归测试**，分模块覆盖以下场景：

- **基础消息路由与接力协议**
  - 单 `@` 单聊、4 人串行接力、`#并行` / `【并行】` / `#parallel` 并行豁免、角色名大小写规范化、邮箱 `@` 与正文关键词误匹配防护；
  - `SKILL.md` §3.2 转发格式、多行 / 粘连 / 加粗 / 原始 `[GROUPAI_HANDOFF]` 解析与剥离、正文提及 `[GROUPAI_HANDOFF]` 不误截断。
- **协作编排引擎（`/collabs/*` + `/groups/collab`）**
  - 主协作 DAG 阶段栅栏并发与扇入 `{upstream.<节点名>}`、通用 `extract_block` / `retry_once` / `fallback_full`、节点失败接管（`takeover`）重渲染；
  - 多备协作按 `@` 人数择优匹配与 `M > N` 随机抽选、全协作周期锁、未绑定配置与非群成员 `@` 的 HTTP 400 拦截。
- **账号、群聊、并发与队列调度**
  - `/accounts/*` 账号与会话管理、旧版配置自动迁移、`/groups/*` 多群聊 CRUD、删号级联清理；
  - 同群禁止重复账号与跨群禁止重复会话（HTTP 400）、同群分别单独 `@` 与同账号跨群多会话真并发；
  - 待发送队列悬浮条（多轮 FIFO 排队、解锁自动续发、`/queue/cancel` 撤销与 `/queue/send-now` 定向插队）。
- **容错、生命周期、媒体、消息删除与审批**
  - 离线 `@` 快失败、故障跳过与末位接管、主动探活心跳、断连/刷新即时中止、手动 `/cancel`、历史持久化与 `/reset`；
  - 单轮实时分条气泡推送（`deliver_bubble`）、空闲期后台主动消息捕获（`deliver_proactive_message`）与 `session_cursors` 重启游标持久化（`/reset` 保留游标防复活）；
  - 选择性消息删除（`POST /messages/delete`、SSE `messages_deleted` 推送、关联未引用媒体即时清理、`400` 参数校验）；
  - 媒体保存与 `video/mp4` MIME 识别、`/media/` `HEAD` 与 HTTP `Range`（`206`/`416`）、RFC 6455 WebSocket 编解码；
  - Muse 审批接口（`GET /approvals`、`POST /approvals/decide`、群聊会话归属关联与参数校验）。
- **本地安全与解析边界加固**
  - 本机 `Host` 与绑定端口 `Origin` 白名单（防 DNS Rebinding / 跨端口 CSRF）、状态变更接口 `405` 拦截、非媒体附件下载中和 XSS、SSRF 环回拦截、非法入参 `400`；
  - 单遍模板渲染防变量二次注入、KV 解析保留 URL、代码围栏奇偶配对与空 `[HANDOFF][/HANDOFF]` 块拒绝。
