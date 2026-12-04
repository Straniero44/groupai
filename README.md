# groupai — OpenClaw 通用多 Agent 群聊协作 Skill

一个面向 **OpenClaw** 的通用多 Agent 群聊协作与 **A2A 串行流转** 技能模板。用于解决群聊中同时 `@` 多个 Agent 时的并发抢话、上下文断层、重复回答与生图冲突问题。

## ✨ 核心特性

- **顺位退让防抢话**：同时 `@` 多个 Agent（或正文点名多个成员）时，仅首位成员响应，其余成员静默等待 A2A 流转，避免并发刷屏与死循环。
- **A2A 串行流转**：通过 OpenClaw 内置 A2A（`sessions_send`）传递结构化接力消息（`[GROUPAI_RELAY]`），平台无关，即使聊天平台不支持 Bot 互看消息也能稳定协作。
- **通用任务分工与增量协作**：支持首位成员拆解 `task_plan`、后续成员基于 `prev_turns` 与 `handoff` 增量补充/校验/推进、末位成员收口汇总。
- **多 Agent 协作生图**：当本轮涉及生图时，前序成员各自贡献画面提示词片段（`prompt_parts`），由队列末位 `image_owner` 汇总整合后统一调用生图工具并仅由其发送图片，避免重复出图。
- **规则与数据解耦**：全局 Skill 规则与共享状态目录 `~/shared/` 分离，升级 Skill 不覆盖本地数据。
- **可联动其他业务 Skill**：通过独立「协作联动技能」模块声明优先级与职责边界，可自由搭配其他业务技能使用。

## 📁 目录结构

```text
groupai/
├── SKILL.md              # 全局协作协议（放置于 ~/.openclaw/skills/groupai/）
└── shared/               # 共享数据模板（复制到 ~/shared/ 使用）
    ├── member.md         # 授权用户、协作 Agent 列表与可选特征表
    ├── context.md        # 动态群聊共享上下文（由各 Agent 协作更新）
    └── record.md         # 多人场次统计（参与成员、各 Agent 及组合参与次数）
```

## 🚀 快速开始

### 1. 安装全局 Skill

将本仓库的 `SKILL.md` 放到 OpenClaw 全局 Skill 目录：

```bash
mkdir -p ~/.openclaw/skills/groupai
cp SKILL.md ~/.openclaw/skills/groupai/SKILL.md
```

> 若某个 Agent 在 `~/.openclaw/openclaw.json` 中配置了显式 `skills` 白名单（如 `agents.entries.<id>.skills`），请将 `"groupai"` 加入该列表。

### 2. 初始化共享数据目录

将 `shared/` 模板复制到 `~/shared/`，并编辑 `~/shared/member.md` 填写授权用户及参与协作的 Agent 列表：

```bash
mkdir -p ~/shared
cp shared/member.md ~/shared/member.md
cp shared/context.md ~/shared/context.md
cp shared/record.md ~/shared/record.md
```

### 3. 开启 OpenClaw A2A 权限

确认 `~/.openclaw/openclaw.json` 中已启用 `agentToAgent` 并放行参与协作的 Agent：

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

配置完成后重启 OpenClaw 网关即可生效。

## 🔄 协作流程一览

```text
群聊消息 (@A @B @C ...)
   │
   ├─► A（首位）：读 member.md / context.md → 拆解 task_plan → 回复群聊 → 写 context.md → A2A 流转至 B 群会话（并核验投递）
   ├─► B（非首位，入站时 NO_REPLY 静默）
   │      └─► 收到 A 的 [GROUPAI_RELAY] → 读 member.md / context.md → 承接补充 / 贡献 prompt_parts → 回复群聊 → 写 context.md → A2A 流转至 C 群会话（并核验投递）
   └─► C（末位 = image_owner，入站时 NO_REPLY 静默）
          └─► 收到 B 的 [GROUPAI_RELAY] → 读 member.md / context.md → 收口回复 + 汇总 prompt_parts 生图 → 发送群聊 → 更新 context.md 与 record.md
```

## 🧩 搭配其他 Skill（本分支已内置 `wenai` 适配）

本分支已在 `SKILL.md` 的 **§5 协作联动技能** 中预置了 **`wenai`** 多人协作适配规则（旁白 200–300 字、各成员独立 `tts` 配套语音（100 字符以内，允许添加情绪标签）、全员拼合 `prompt_parts` 由末位 `image_owner` 统一出图、私有 `stats.md` 独立计数，以及通过 `~/shared/record.md` 共享记录多人总场次与组合次数）。如需联动其他技能，可继续在 §5 按需追加。

## 致谢 / Acknowledgements

本项目获 [LINUX DO](https://linux.do) 开源推广支持
