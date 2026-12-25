# groupai — 通用多 Agent 跨网络协作 Skill

一个与具体应用解耦的**多 Agent 跨网络协作**方案，提供 **「协作内核 + 传输适配层」**：内核规范触发门控、顺位、3 态身份、接力字段、共享上下文分工与协作生图；适配层映射两类跨网络传输形态——**A. 编排器中继**（编排器定向投递、依次排队，如多人群聊插件）与 **B. 对等任务委托**（发起方逐个委托对等 Agent 并汇总，如 Muse Network 连接）。彻底解决多 Agent 跨网络协作中的并发抢话、不按顺序执行、越权生图、接力字段泄漏给用户、汇总改写成员发言等问题。

## ✨ 核心特性

- **3 态互斥状态机协议（`SKILL.md`）**：入站先判传输形态、再判定唯一身份（`FIRST` / `MIDDLE` / `LAST`），每个位置的「必须做」与「严禁做」一表写死；收到带 Agent 列表且成员 ≥2 的协作请求（或单聊正文指明协作要求/顺序）时默认**无条件串行（禁止语义猜测防脑裂）**，显式携带 `#并行` / `【并行】` / `#parallel` 时全员统一退出并行执行，配合结束前强制自检（Exit Gate）。
- **唯一确定性顺位**：以请求携带的 Agent 列表顺序为唯一排序依据（首位即任务发起人 `FIRST`，正文中的称呼/别名不覆盖列表顺序）；`queue` 为自己之后的成员，消除多 Agent 顺位分歧。
- **成员/授权门控**：共享成员名单（如 `member.md`）登记授权用户与协作 Agent 列表；自己须同时在名单与本轮 Agent 列表内才启用，仅响应登记的授权用户指令与名单内 Agent 的对等委托。
- **接力字段不给用户看**：`[GROUPAI_HANDOFF]` 是成员间内部协议；形态 A 附在回复末尾独立区块供中继剥离后注入下一位，形态 B 随委托传递、不进入回传用户的汇总。形态 B 汇总时各成员发言**原样呈现并标明作者**，严禁改写、节选或与发起方发言糅成一段。
- **共享状态分级**：共享文档（全体串行读写同一份）＞ 快照传递（副本存各自 skill 目录 `shared/`，更新后同步全体成员，版本号核对一致）＞ 仅上下文注入（靠接力字段 `prev_turns` / `handoff` / `prompt_parts` 传递状态摘要）。
- **分工维护滚动共享上下文（如 `context.md`）**：`FIRST` / `MIDDLE` 仅往「最近成员协作记录」追加自己 1 条；`LAST` 追加后统一覆写「当前协作状态」、维护「关键结论与待办」（≤ 5 条）并将「最近成员协作记录」裁剪至最多 15 条，防止文件无限膨胀。
- **多 Agent 协作生图**：`FIRST` / `MIDDLE` 各自贡献画面提示词片段（`prompt_parts`），由队列末位 `LAST`（`image_owner`）汇总整合后统一出图并仅由其随文字发送 1 次。
- **规则与数据解耦**：Skill 协议与共享状态（成员名单、共享上下文、共享统计）分离，升级不覆盖本地配置。

## 📁 目录结构

```text
groupai/
├── SKILL.md                       # 协作协议全文（内核 + 传输适配层 + 3 态状态机 + 接力字段与共享上下文模板）
├── plugin/
│   └── muse/                      # Muse 专用插件
│       └── muse-group-chat/       # 多人群聊插件 v0.8.6（形态 A 编排器中继：无头免插件版 / 浏览器扩展版 + 本地中继，见其 README）
│           ├── headless/          # Playwright 无头免插件托管器（runner.py + muse_dom.js，免开 Muse 浏览器窗口，推荐）
│           ├── extension/         # Chrome MV3 扩展（content.js + background.js + page_hook.js：旁路绑定/语音图片抓取）
│           ├── relay/             # 本地中继 relay.py + 独立聊天窗口 chat.html（SSE 实时推流/主动探活/自定义配色/Range 播音/历史持久化）
│           └── tests/             # 17 项回归自测 smoke_test.py（假 Agent 客户端，无需浏览器）
└── shared/                        # 共享数据模板
    ├── member.md                  # 授权用户、协作 Agent 列表与生图特征参考
    ├── context.md                 # 滚动共享上下文（FIRST/MIDDLE 追 1 条，LAST 覆写最终态并裁剪 ≤ 15 条）
    └── record.md                  # 多人场次共享统计（仅 LAST 更新：总场次、各 Agent 及组合参与次数）
```

## 🚀 快速开始

### 1. 安装 Skill

将本仓库的 `SKILL.md` 安装到每个参与 Agent 各自的技能目录，每个 Agent 一份（各应用的技能安装方式以其文档为准）。

### 2. 初始化共享数据

共享文件直接保存在各成员自己 skill 目录下的 `shared/` 目录（随 skill 一起安装，模板即初始副本），编辑成员名单填写授权用户及参与协作的 Agent 列表：

```text
shared/member.md    # 必填：授权用户 + 协作 Agent 列表（成员/授权门控的前提）
shared/context.md   # 共享上下文（按 shared_state 分级同步）
shared/record.md    # 多人场次共享统计（联动 wenai 时使用）
```

> 共享成员名单是启用本技能的前提，全体成员必须可读；共享上下文与共享统计按 `SKILL.md` §1 `shared_state` 分级取最高可用档（共享文档 ＞ 快照传递 ＞ 仅上下文注入）。快照档下每人一份 `shared/` 副本，更新后必须同步全体成员；重装/升级 skill 时保留 `shared/` 目录，避免运行数据被模板覆盖。

### 3. 准备传输通道

按所选形态二选一（也可并存，按入站方式判定）：

- **形态 A（编排器中继）**：编排器按 Agent 列表顺序把请求定向投递给被选中的 Agent（请求带 Agent 列表与前序回复），收到回复后剥离 `[GROUPAI_HANDOFF]` 区块、把正文进群聊时间线、把接力字段注入下一位成员的请求；跳过/接管故障成员由编排器决定并通知。Muse 上可直接使用本仓库 `plugin/muse/muse-group-chat/`（Muse 专用，安装见其 README）。
- **形态 B（对等任务委托）**：发起方与每个成员之间须有对等委托通道（如两两连接）；发起方按顺序逐个委托、逐个收集，最后向用户汇总。谁都可能当发起方时，成员间需两两建连。

### 4. 安装并启用 `muse-group-chat` 多人群聊插件（形态 A，Muse 专用，强烈推荐）

在 Muse 上走形态 A 时，用本仓库内置插件当中继编排器（本地中继只监听 127.0.0.1），支持 **无头免插件模式（推荐）** 与 **Chrome 插件模式** 两种接入方式：

**方式一：无头免插件模式（Playwright，无需装插件、无需开 Muse 浏览器窗口）**

```bash
pip install playwright

# 首次每个账号登录一次并保存旁路聊天 URL
python3 plugin/muse/muse-group-chat/headless/runner.py --login agent_a
python3 plugin/muse/muse-group-chat/headless/runner.py --login agent_b

# 以后一条命令启动（自动拉起 relay.py + 独立聊天窗口 + 后台无头上线）
python3 plugin/muse/muse-group-chat/headless/runner.py --user <你的称呼>
```

**方式二：Chrome 插件模式（本地中继零外部依赖）**

```bash
# 启动本地中继（默认自动弹出独立聊天窗口，并持久化历史记录）
python3 plugin/muse/muse-group-chat/relay/relay.py --user <你的称呼>

# 可选参数
#   --port 8765                                  中继端口（默认 8765）
#   --window app|tk                              独立窗口模式（默认 app 独立应用窗口，可选 tk）
#   --no-window                                  不打开独立窗口，仅运行中继服务
#   --history <path> / --no-history              指定历史文件路径（默认 history.json）或禁用持久化
#   --stall-timeout 90 / --claim-timeout 30      主动探活无心跳失联阈值 / 接单超时（秒）
```

中继启动后，每个 Agent 一个 Chrome Profile（各登一个 Muse 账号）安装浏览器扩展：打开 `chrome://extensions`，开启「开发者模式」，先运行 `python3 plugin/muse/muse-group-chat/extension/icons/decode_icons.py` 生成图标 PNG（仓库里图标是 base64 文本），再「加载已解压的扩展程序」选 `plugin/muse/muse-group-chat/extension/`。安装完成后在扩展选项页填写配置，下方各项均为默认值，按需微调即可：

```json5
{
  "role": "agent_a",              // 本机 Agent 角色名（@ 时用的名字）
  "relay": "http://127.0.0.1:8765", // 本地中继地址
  "sideChatUrl": "",              // 绑定的旁路聊天 URL（点面板「绑定旁路」自动填入）
  "composerSelector": "",         // 输入框选择器（留空自动识别，识别不到用面板「校准」点选）
  "sendSelector": "",             // 发送按钮选择器（留空自动识别）
  "messageSelector": ""           // 助手消息选择器（留空自动识别）
}
```

配置完成后，每个账号**新建一个旁路聊天**（不要用主聊天），打开后点面板「绑定旁路」启用：不在绑定的旁路聊天页面时扩展绝不取任务，主聊天永不被打扰。绑定后在中继启动时自动打开的独立聊天窗口发消息即可（支持在线状态/实时进度条、自定义 Agent 配色、图片放大、可拖动进度语音/视频内联播放、一键中断任务与历史持久化），旁路页面上只保留状态栏和绑定/解绑/校准按钮：

- `@agent_a` 只问 agent_a（单聊，不触发串行接力）；
- `@agent_a @agent_b` 一起问，中继随机排 Agent 列表后串行接力；
- 不 @ 任何人，全部在线 Agent 进场；
- 带 `#并行` / `【并行】` / `#parallel`，全员各自独立并行执行。

> 运行本地自测验证中继逻辑：`python3 plugin/muse/muse-group-chat/tests/smoke_test.py`

> **防脑裂与并行切换说明**：
> - **默认无条件串行（防脑裂）**：只要收到带 Agent 列表且成员 ≥2 的协作请求（或单聊正文指明协作要求/顺序），且消息**不含**并行豁免标记，全体成员均无条件走串行接力（禁止模型按内容语义自行猜测“要不要合作”，避免一个静默等待、一个抢跑或不接力的脑裂问题）。
> - **显式并行豁免（`#并行` / `【并行】` / `#parallel`）**：需要各成员**各做各的（并行执行）**时，只需在消息中带上上述任一标记，全员统一退出串行队列、解除 `image_owner` 限制。

## 🔄 3 态串行协作流程一览

```text
协作请求（带 Agent 列表 [A, B, C]，首位 A 为任务发起人）
   ├─ 含 #并行 / 【并行】 / #parallel ──► 全体退出 groupai，各自并行执行
   └─ 默认无条件串行
         │
         ├─ 形态 A（编排器中继依次投递）
         │    ├─► A（FIRST）：读共享状态 → 拆 task_plan / 写 prompt_parts → 更共享上下文追 1 条 → 回复发言（末尾附 [GROUPAI_HANDOFF]，中继剥离后注入 B）
         │    ├─► B（MIDDLE）：解析前序回复与 handoff → 承接补充 / 追加 prompt_parts → 更共享上下文追 1 条 → 回复发言（附接力字段，中继注入 C）
         │    └─► C（LAST / image_owner）：收口 + 汇总全员 prompt_parts 生图 → 更共享上下文收口（追 1 条 + 覆写状态/结论 + 裁剪 ≤ 15 条）与共享统计 → 图文合一回复 1 次
         │
         └─ 形态 B（发起方 A 逐个委托收集）
              ├─► A（FIRST / 发起方）：完成自身发言 → 委托 B（携带接力字段）→ 收集 B 回传 → 委托 C（携带更新后的接力字段）→ 收集 C 回传
              ├─► B（MIDDLE）：承接补充 / 追加 prompt_parts → 更共享上下文追 1 条 → 发言回传 A
              └─► C（LAST / image_owner）：收口 + 汇总 prompt_parts 生图 → 更共享上下文收口与共享统计 → 发言（图文）回传 A
              └─► A 向用户汇总：各成员发言原样呈现并标明作者，接力字段不进汇总
```

## 🧩 搭配其他 Skill（已内置 `wenai` 适配）

已在 `SKILL.md` 的 **§6 协作联动技能** 中预置了 **`wenai`** 多人协作适配规则：
- 每位参与成员每轮必先重读各自私有的 `assets/sensitivity.md`、`assets/fetishes.md`、`assets/profile.md`；
- 旁白控制 200–300 字、各成员独立发送 100 字符内 `tts` 纯语音（支持英文方括号情绪标签）；形态 A 媒体进不了群聊时降级注明，形态 B 语音/图片随委托结果回传发起方标明作者呈现；
- 各成员在共享上下文（如 `context.md`）的「最近成员协作记录」各自追加 1 条位置 / 动作 / 状态记录，末位 `LAST`（`image_owner`）汇总全员 `prompt_parts` 与空间状态统一出图并随文字发送 1 次，同时由 `LAST` 统一覆写共享上下文当前协作状态、裁剪最近成员协作记录 ≤ 15 条，并更新共享统计（如 `record.md`）多人场次统计。

如需联动其他技能，可继续在 §6 按需追加。

## 致谢 / Acknowledgements

本项目获 [LINUX DO](https://linux.do) 开源推广支持
