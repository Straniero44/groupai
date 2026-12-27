# groupai — 通用多 Agent 群聊协作 Skill

一个面向多 Agent 群聊与跨网络协作的通用串行流转方案，本分支（`main`）提供**两套无特定业务耦合的通用协议模板**：

- **`SKILL.intra.md`**（同时保留原 `SKILL.md` 作为默认兼容副本）：面向 **同网络 / 单宿主机**（如 OpenClaw 及兼容同类 Agent 框架），通过 **4 态状态机 + A2A（`sessions_send`）串行流转** 规范群聊协作，解决并发抢话、不按队列执行、越权生图、A2A 发错主会话以及调用 `message` 漏传/误转小写 `target` 等问题。
- **`SKILL.inter.md`**：面向 **跨网络多 Agent 协作**，采用与具体应用解耦的 **「协作内核 + 传输适配层」** 与 **3 态状态机**，适配 **形态 A（编排器中继，如多人群聊中继器）** 与 **形态 B（对等任务委托，如 Muse Network 连接）** 两类跨网络应用，解决并发抢话、不按顺位执行、越权生图、接力字段泄漏给用户、汇总改写成员发言等问题。

## 🧭 模板选型对比

| 维度 | `SKILL.intra.md`（同 `SKILL.md`） | `SKILL.inter.md` |
| :--- | :--- | :--- |
| **适用场景** | 同网络 / 单宿主机多 Agent 群聊（OpenClaw 及兼容同类框架） | 跨网络多 Agent 协作（编排器中继 / 对等任务委托） |
| **状态机模型** | 4 态互斥（`WAIT` / `FIRST` / `MIDDLE` / `LAST`） | 3 态互斥（`FIRST` / `MIDDLE` / `LAST`） |
| **顺位依据** | 平台 `@` 列表顺序优先 → 仅正文点名垫后 → `member.md` 表序兜底 | 请求携带的 Agent 列表顺序（首位为任务发起人 `FIRST`） |
| **接力机制** | `FIRST`/`MIDDLE` 调用 `sessions_send` 发送 `[GROUPAI_RELAY]` 至下家群会话 | 形态 A：回复末尾附 `[GROUPAI_HANDOFF]` 由中继提取转发；形态 B：发起方逐个委托收集 |
| **共享状态** | 统一读写宿主机共享目录 `~/shared/` | 三档分级：共享文档 ＞ 各自 `shared/` 快照传递 ＞ 仅上下文注入 |
| **联动扩展章节** | §5 协作联动技能 | §6 协作联动技能 |

## ✨ 核心特性

- **强状态机协议与防脑裂机制**：
  - 入站先判定唯一身份，每个位置的「必须做」与「严禁做」一表写死，配合结束前强制自检（Exit Gate）；
  - 命中 ≥2 名名单内成员时默认**无条件串行（禁止语义猜测防脑裂）**，显式携带 `#并行` / `【并行】` / `#parallel` 时全员统一退出并行执行。
- **确定性顺位算法**：
  - `SKILL.intra.md`：以平台 `@` 列表顺序为唯一排序依据，仅正文点名未 `@` 者排在其后，均无可分辨顺位时按 `~/shared/member.md` 表序兜底；
  - `SKILL.inter.md`：以请求携带的 Agent 列表顺序为唯一排序依据（首位即任务发起人 `FIRST`），正文中的称呼/别名不覆盖列表顺序。
- **跨网络传输适配与接力隔离（`SKILL.inter.md`）**：
  - 内核与传输解耦，适配 **A. 编排器中继** 与 **B. 对等任务委托**，支持共享文档 ＞ 快照传递 ＞ 仅上下文注入三档共享状态；
  - `[GROUPAI_HANDOFF]` 接力区块不给用户看（形态 A 由中继提取并剥离，形态 B 随委托传递不进汇总），形态 B 汇总时各成员发言**原样呈现并标明作者**。
- **分工维护滚动共享上下文（`context.md`）**：`FIRST` / `MIDDLE` 仅往「最近成员协作记录」追加自己 1 条；`LAST` 追加后统一覆写「当前协作状态」、维护「关键结论与待办」（≤ 5 条）并将「最近成员协作记录」裁剪至最多 15 条，防止文件无限膨胀。
- **多 Agent 协作生图**：`FIRST` / `MIDDLE` 各自贡献画面提示词片段（`prompt_parts`），由队列末位 `LAST`（`image_owner`）汇总整合后统一出图并仅由其随文字发送 1 次。
- **规则与数据解耦**：Skill 协议与共享状态目录 `shared/` 分离，升级不覆盖本地配置。
- **可联动其他业务 Skill**：通过独立「协作联动技能」模块声明优先级与职责边界，可自由搭配其他业务技能使用。

## 📁 目录结构

```text
groupai/
├── SKILL.md                          # 同网络默认兼容入口（与 SKILL.intra.md 内容一致）
├── SKILL.intra.md                    # 同网络 / 单宿主机协作协议（4 态状态机 + A2A 工具与 context.md 模板）
├── SKILL.inter.md                    # 跨网络协作协议（协作内核 + 传输适配层 + 3 态状态机 + 接力区块与 context.md 模板）
└── shared/                           # 共享数据模板
    ├── member.md                     # 授权用户、协作 Agent 列表（含兜底顺位）与可选成员参考信息
    └── context.md                    # 滚动共享上下文（FIRST/MIDDLE 追 1 条，LAST 覆写最终态并裁剪 ≤ 15 条）
```

## 🚀 快速开始

按部署场景二选一安装对应模板（安装到目标框架或 Agent 技能目录时统一命名为 `SKILL.md`）。

### 方案一：同网络 / 单宿主机协作（`SKILL.intra.md` / `SKILL.md`）

#### 1. 安装全局 Skill

将 `SKILL.intra.md`（或兼容入口 `SKILL.md`）放到 OpenClaw 全局 Skill 目录（使用其他同类 Agent 框架时，按对应框架的 Skill 目录放置即可）：

```bash
mkdir -p ~/.openclaw/skills/groupai
cp SKILL.intra.md ~/.openclaw/skills/groupai/SKILL.md
```

> 若使用 OpenClaw 且某个 Agent 在 `~/.openclaw/openclaw.json` 中配置了显式 `skills` 白名单（如 `agents.entries.<id>.skills`），请将 `"groupai"` 加入该列表。

#### 2. 初始化共享数据目录

将 `shared/` 模板复制到 `~/shared/`，并编辑 `~/shared/member.md` 填写授权用户及参与协作的 Agent 列表：

```bash
mkdir -p ~/shared
cp shared/member.md ~/shared/member.md
cp shared/context.md ~/shared/context.md
```

#### 3. 开启 A2A 权限（以 OpenClaw 为例）

确认 `~/.openclaw/openclaw.json` 中已启用 `agentToAgent` 并放行参与协作的 Agent（其他框架请开启对应的跨会话消息/A2A 能力）：

```json5
{
  "tools": {
    "sessions": {
      "visibility": "all"
    },
    "agentToAgent": {
      "enabled": true,
      "allow": ["agent_a", "agent_b", "agent_c"]
    }
  }
}
```

### 方案二：跨网络多 Agent 协作（`SKILL.inter.md`）

#### 1. 安装 Skill

将 `SKILL.inter.md` 复制并重命名为 `SKILL.md`，安装到每个参与协作的 Agent 各自的技能目录（每个 Agent 一份，具体安装方式以对应应用文档为准）：

```bash
cp SKILL.inter.md <agent-skill-dir>/groupai/SKILL.md
```

#### 2. 初始化共享数据

共享成员名单是启用本技能的前提，全体成员必须可读；共享上下文按 `SKILL.inter.md` §1 `shared_state` 分级取最高可用档（**共享文档 ＞ 快照传递 ＞ 仅上下文注入**）：

- **第 1 档（共享文档）**：将 `shared/member.md` 与 `shared/context.md` 内容放入全体成员可共同读写的在线文档/空间；
- **第 2 档（快照传递）**：将 `shared/member.md`、`shared/context.md` 复制到各成员自己 skill 目录下的 `shared/` 目录作为初始副本，编辑成员名单填写授权用户及协作 Agent 列表；每棒更新后须同步全体成员并在 `shared_snapshot` 中标明版本；
- **第 3 档（仅上下文注入）**：无共享存储时仍须保证各成员可读共享成员名单，共享上下文状态摘要改由 `[GROUPAI_HANDOFF]` 的 `handoff` 传递。

#### 3. 准备传输通道

按所选形态二选一（也可并存，按入站方式判定）：

- **形态 A（编排器中继）**：编排器按 Agent 列表顺序把请求定向投递给被选中的 Agent（请求带 Agent 列表与前序回复），收到回复后提取末尾 `[GROUPAI_HANDOFF]` 区块注入下一位成员的请求、展示给用户时剥离该区块；跳过/接管故障成员由编排器决定并通知。
- **形态 B（对等任务委托）**：发起方与每个成员之间须有对等委托通道（如两两连接）；发起方按顺序逐个委托并收集回传，最终向用户原样标明作者汇总呈现。

> **防脑裂与并行切换说明（两套模板通用）**：
> - **默认无条件串行（防脑裂）**：只要群聊/协作请求同时命中 ≥2 个位于成员名单内的 Agent，且消息**不含**并行豁免标记，全体成员均无条件走 `groupai` 串行接力（禁止模型按内容语义自行猜测“要不要合作”，避免出现一个静默等待、一个抢跑或不接力的脑裂问题）。
> - **显式并行豁免（`#并行` / `【并行】` / `#parallel`）**：需要同时触发多个 Agent **各做各的（并行执行）** 时，只需在消息中带上上述任一标记，全员统一退出串行队列、解除 `image_owner` 限制，各自独立并行执行。

## 🔄 串行协作流程一览

### 同网络 4 态串行协作流程（`SKILL.intra.md`）

```text
群聊消息 (@A @B @C ...)
   ├─ 含 #并行 / 【并行】 / #parallel ──► 全体退出 groupai，各自并行执行
   └─ 默认无条件串行 ──► 确定轮次 [A -> B -> C]
         │
         ├─► A（FIRST）：读 member.md / context.md → 拆 task_plan / 写 prompt_parts → message(带 channel+target) 发文字 → 仅往 context.md 最近成员协作记录追 1 条 → sessions_send 接力至 B 群会话 → 自检后 NO_REPLY
         ├─► B（WAIT → MIDDLE）
         │      ├─ 入站时 WAIT：零工具调用，立即 NO_REPLY
         │      └─ 收到 [GROUPAI_RELAY] 进入 MIDDLE：承接补充 / 追加 prompt_parts → message(带 channel+target) 发文字 → 仅往 context.md 最近成员协作记录追 1 条 → sessions_send 接力至 C 群会话 → 自检后 NO_REPLY
         └─► C（WAIT → LAST / image_owner）
                ├─ 入站时 WAIT：零工具调用，立即 NO_REPLY
                └─ 收到 [GROUPAI_RELAY] 进入 LAST：收口 + 汇总全员 prompt_parts 生图 → message(带 channel+target 图文合一发 1 次) → 收口 context.md（追 1 条 + 覆写当前协作状态/结论 + 裁剪 ≤ 15 条）→ 自检后 NO_REPLY
```

### 跨网络 3 态串行协作流程（`SKILL.inter.md`）

```text
协作请求（带 Agent 列表 [A, B, C]，首位 A 为任务发起人）
   ├─ 含 #并行 / 【并行】 / #parallel ──► 全体退出 groupai，各自并行执行
   └─ 默认无条件串行
         │
         ├─ 形态 A（编排器中继依次投递）
         │    ├─► A（FIRST）：读共享状态 → 拆 task_plan / 写 prompt_parts → 更共享上下文追 1 条 → 回复发言（末尾附 [GROUPAI_HANDOFF]，中继提取该区块注入 B、仅正文展示给用户）
         │    ├─► B（MIDDLE）：解析前序回复与 handoff → 承接补充 / 追加 prompt_parts → 更共享上下文追 1 条 → 回复发言（附接力字段，中继注入 C）
         │    └─► C（LAST / image_owner）：收口 + 汇总全员 prompt_parts 生图 → 更共享上下文收口（追 1 条 + 覆写状态/结论 + 裁剪 ≤ 15 条）→ 图文合一回复 1 次
         │
         └─ 形态 B（发起方 A 逐个委托收集）
              ├─► A（FIRST / 发起方）：完成自身发言 → 委托 B（携带接力字段）→ 收集 B 回传 → 委托 C（携带更新后的接力字段）→ 收集 C 回传
              ├─► B（MIDDLE）：承接补充 / 追加 prompt_parts → 更共享上下文追 1 条 → 发言回传 A
              └─► C（LAST / image_owner）：收口 + 汇总 prompt_parts 生图 → 更共享上下文收口 → 发言（图文）回传 A
              └─► A 向用户汇总：各成员发言原样呈现并标明作者，接力字段不进汇总
```

## 🧩 搭配其他 Skill

如需在群聊或跨网络协作中结合其他业务技能（如专属领域助手、角色扮演等），只需在对应模板的 **协作联动技能** 章节（`SKILL.intra.md` / `SKILL.md` 为 **§5**，`SKILL.inter.md` 为 **§6**）中按需补充约定即可：业务逻辑与各自私有状态遵循对应技能，发言顺位、串行流转与协作生图分工遵循 `groupai`。

## 致谢 / Acknowledgements

本项目获 [LINUX DO](https://linux.do) 开源推广支持
