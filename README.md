# groupai — 通用多 Agent 群聊协作 Skill

一个面向 **OpenClaw（兼容同类 Agent 框架）** 的通用多 Agent 群聊协作与 **A2A 串行流转** 方案，通过 **强状态机 Skill 协议** 规范多 Agent 群聊协作流程，解决并发抢话、不按队列执行、越权生图、A2A 发错主会话以及调用 `message` 漏传/误转小写 `target` 等问题。

## ✨ 核心特性

- **4 态互斥状态机协议（`SKILL.md`）**：入站先判定唯一身份（`WAIT` / `FIRST` / `MIDDLE` / `LAST`），每个位置的「必须做」与「严禁做」一表写死；群聊命中 ≥2 名名单内成员时默认**无条件串行（禁止语义猜测防脑裂）**，显式携带 `#并行` / `【并行】` / `#parallel` 时全员统一退出并行执行，配合固定工具调用模板与输出 `NO_REPLY` 前强制自检（Exit Gate）。
- **唯一确定性顺位算法**：以平台 `@` 列表顺序为唯一排序依据（正文中的称呼/别名不覆盖列表顺序）；仅正文点名未 `@` 者排在所有被 `@` 成员之后按出现先后排序；均无可分辨顺位时统一按 `~/shared/member.md` 表序兜底，消除多 Agent 顺位分歧。
- **分工维护滚动共享上下文（`~/shared/context.md`）**：`FIRST` / `MIDDLE` 仅往「最近成员协作记录」追加自己 1 条；`LAST` 追加后统一覆写「当前协作状态」、维护「关键结论与待办」（≤ 5 条）并将「最近成员协作记录」裁剪至最多 15 条，防止文件无限膨胀。
- **多 Agent 协作生图**：`FIRST` / `MIDDLE` 各自贡献画面提示词片段（`prompt_parts`），由队列末位 `LAST`（`image_owner`）汇总整合后统一出图并仅由其随文字发送 1 次。
- **规则与数据解耦**：全局 Skill 与共享状态目录 `~/shared/` 分离，升级不覆盖本地配置。
- **可联动其他业务 Skill**：通过独立「协作联动技能」模块声明优先级与职责边界，可自由搭配其他业务技能使用。

## 📁 目录结构

```text
groupai/
├── SKILL.md                          # 全局协作协议（4 态状态机 + 工具与 context.md 模板，放至 ~/.openclaw/skills/groupai/）
└── shared/                           # 共享数据模板（复制到 ~/shared/ 使用）
    ├── member.md                     # 授权用户、协作 Agent 列表（含兜底顺位）与可选成员参考信息
    └── context.md                    # 滚动共享上下文（FIRST/MIDDLE 追 1 条，LAST 覆写最终态并裁剪 ≤ 15 条）
```

## 🚀 快速开始

### 1. 安装全局 Skill

将本仓库的 `SKILL.md` 放到 OpenClaw 全局 Skill 目录（使用其他同类 Agent 框架时，按对应框架的 Skill 目录放置即可）：

```bash
mkdir -p ~/.openclaw/skills/groupai
cp SKILL.md ~/.openclaw/skills/groupai/SKILL.md
```

> 若使用 OpenClaw 且某个 Agent 在 `~/.openclaw/openclaw.json` 中配置了显式 `skills` 白名单（如 `agents.entries.<id>.skills`），请将 `"groupai"` 加入该列表。

### 2. 初始化共享数据目录

将 `shared/` 模板复制到 `~/shared/`，并编辑 `~/shared/member.md` 填写授权用户及参与协作的 Agent 列表：

```bash
mkdir -p ~/shared
cp shared/member.md ~/shared/member.md
cp shared/context.md ~/shared/context.md
```

### 3. 开启 A2A 权限（以 OpenClaw 为例）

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

> **防脑裂与并行切换说明**：
> - **默认无条件串行（防脑裂）**：只要群聊同时命中 ≥2 个位于 `~/shared/member.md` 名单内的 Bot，且消息**不含**并行豁免标记，全体成员均无条件走 `groupai` 串行接力（禁止模型按内容语义自行猜测“要不要合作”，避免出现一个静默等待、一个抢跑或不接力的脑裂问题）。
> - **显式并行豁免（`#并行` / `【并行】` / `#parallel`）**：需要同时 `@` 多个 Bot **各做各的（并行执行）** 时，只需在消息中带上上述任一标记，全员统一退出串行队列、解除 `image_owner` 限制，各自独立并行执行。

## 🔄 4 态串行协作流程一览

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

## 🧩 搭配其他 Skill

如需在群聊协作中结合其他业务技能（如专属领域助手、角色扮演等），只需在 `SKILL.md` 的 **§5 协作联动技能** 中按需补充约定即可：业务逻辑与各自私有状态遵循对应技能，群聊顺位、A2A 流转与协作生图分工遵循 `groupai`。

## 致谢 / Acknowledgements

本项目获 [LINUX DO](https://linux.do) 开源推广支持
