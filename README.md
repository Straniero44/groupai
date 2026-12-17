# groupai — OpenClaw 通用多 Agent 群聊协作 Skill（含 `groupai-guard` 硬校验插件）

一个面向 **OpenClaw** 的通用多 Agent 群聊协作与 **A2A 串行流转** 方案，提供 **「强状态机 Skill 协议 + `before_tool_call` 硬校验插件」** 双层保障，彻底解决多 Agent 群聊中的并发抢话、不按队列执行、越权生图、A2A 发错主会话以及调用 `message` 漏传/误转小写 `target` 等问题。

## ✨ 核心特性

- **4 态互斥状态机协议（`SKILL.md`）**：入站先判定唯一身份（`WAIT` / `FIRST` / `MIDDLE` / `LAST`），每个位置的「必须做」与「严禁做」一表写死，配合固定工具调用模板与输出 `NO_REPLY` 前强制自检（Exit Gate）。
- **唯一确定性顺位算法**：按入站正文中成员首次出现位置从左到右排序，无顺位信息时统一按 `~/shared/member.md` 表序兜底，消除多 Agent 顺位分歧。
- **宿主层硬兜底插件（`plugin/groupai-guard/`）**：零外部依赖原生 OpenClaw 插件，基于 `before_tool_call` / `message_received` / `after_tool_call` / `agent_end` 钩子实现：
  - **`message` 漏传/小写 `target` 自动修复（或拦截）**：缓存入站原始大小写 `target`，每次调用 `message`（含纯文字、图文、纯语音 `asVoice=true`）漏传或误转小写时自动补齐还原；
  - **严格排队锁（防抢话）**：非当前轮次 `activeAgent` 试图发群消息时直接硬拦截并提示输出 `NO_REPLY`；
  - **唯一生图权硬锁**：非本轮末位 `image_owner` 试图调用生图工具时直接硬拦截；
  - **A2A 群会话校验与防死循环**：拦截漏传 `sessionKey`、误发 `:main` 主会话或回传给已发言成员的 `[GROUPAI_RELAY]`，并在接力成功后自动推进队列，接力彻底失败时按 §4 规则自动移交 `image_owner`。
- **通用任务分工与增量协作**：支持首位拆解 `task_plan`、中间位基于 `prev_turns` / `handoff` 增量推进、末位收口汇总。
- **多 Agent 协作生图**：前序成员各自贡献画面提示词片段（`prompt_parts`），由队列末位 `image_owner` 汇总整合后统一出图并仅由其随文字发送 1 次。
- **规则与数据解耦**：全局 Skill / 插件与共享状态目录 `~/shared/` 分离，升级不覆盖本地配置。

## 📁 目录结构

```text
groupai/
├── SKILL.md                          # 全局协作协议（4 态状态机 + 工具模板，放至 ~/.openclaw/skills/groupai/）
├── plugin/
│   └── groupai-guard/                # 可选（强烈推荐）OpenClaw 原生 before_tool_call 硬校验插件（零依赖）
│       ├── openclaw.plugin.json      # 插件清单与 configSchema
│       ├── package.json              # OpenClaw 扩展入口声明
│       ├── index.js                  # 钩子核心逻辑（排队锁 / target 自动修复 / 生图权与 A2A 校验）
│       └── test.mjs                  # 本地自测脚本（node test.mjs）
└── shared/                           # 共享数据模板（复制到 ~/shared/ 使用）
    ├── member.md                     # 授权用户、协作 Agent 列表与可选特征表
    ├── context.md                    # 动态群聊共享上下文（由各 Agent 协作更新）
    └── record.md                     # 多人场次统计（参与成员、各 Agent 及组合参与次数）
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

### 4. 安装并启用 `groupai-guard` 硬校验插件（强烈推荐）

在 OpenClaw 宿主机上通过官方 CLI 链接或安装本仓库内置插件（零 npm 依赖，无需编译）：

```bash
# 本地开发/直接链接目录安装
openclaw plugins install --link /path/to/groupai/plugin/groupai-guard

# 启用插件（如未自动启用）
openclaw plugins enable groupai-guard
```

安装完成后重启 OpenClaw 网关生效。如需微调行为，可在 `~/.openclaw/openclaw.json` 的 `plugins.entries["groupai-guard"].config` 中配置（以下均为默认值，开箱即用无需手动填写）：

```json5
{
  "plugins": {
    "entries": {
      "groupai-guard": {
        "enabled": true,
        "hooks": {
          "allowConversationAccess": true     // 允许只读 llm_input（解析平台提及数组）与 agent_end（末位完成后释放轮次锁），不做提示词注入
        },
        "config": {
          "sharedDir": "~/shared",
          "autoFixTarget": true,              // true=漏传/小写 target 时自动补齐修复；false=直接拦截报错
          "strictTargetWhenUnknown": true,    // 群聊上下文无法推断 target 时严格拦截
          "enforceQueueAndImageOwner": true,  // 开启排队防抢话与仅末位可生图硬锁
          "enforceGroupSessionKey": true,     // 拦截发往 :main 或缺 sessionKey 的 [GROUPAI_RELAY]
          "turnTtlSec": 600,                  // 轮次锁超时自动释放（秒），防止异常死锁
          "imageToolNames": ["image_generate", "generate_image", "text_to_image", "imagen", "draw_image"]
        }
      }
    }
  }
}
```

> 运行本地自测验证插件逻辑：`node plugin/groupai-guard/test.mjs`

> **使用注意（并行任务限制）**：当 `enforceQueueAndImageOwner` 为 `true`（默认）时，只要在同一群聊中**同时 `@` 了 ≥2 个位于 `~/shared/member.md` 协作名单内的 Bot**，即使本条消息并未要求它们协作分工，插件也会统一将其纳入串行队列并拦截非当前发言者的并发回复与生图（也就是说，名单内多 Bot 的**正常并行任务无法同时执行**；若首位未发起 `[GROUPAI_RELAY]` 接力，后序 Bot 会被拦在等待态直至新消息覆盖、发送 `/new` 清锁或 `turnTtlSec` 超时释放）。
> - 如需在群聊中同时 `@` 多个 Bot 并行独立作答，可将 `enforceQueueAndImageOwner` 设为 `false`（此时仍保留零干扰的 `message` 大小写 `target` 自动修复与 `[GROUPAI_RELAY]` 群会话校验，排队退让交由 `SKILL.md` 软约束），或临时停用插件。
> - 私聊（`:direct:` / `:main`）以及仅命中 `<2` 个名单内 Bot 的群聊消息不受排队锁影响。

## 🔄 4 态串行协作流程一览

```text
群聊消息 (@A @B @C ...)  ──► groupai-guard 记录原始大小写 target 与轮次 [A -> B -> C]
   │
   ├─► A（FIRST）：读 member.md / context.md → 拆 task_plan / 写 prompt_parts → message(带 channel+target) 发文字 → 写 context.md → sessions_send 接力至 B 群会话 → 自检后 NO_REPLY
   ├─► B（WAIT → MIDDLE）
   │      ├─ 入站时 WAIT：零工具调用，立即 NO_REPLY（抢话会被 groupai-guard 硬拦截）
   │      └─ 收到 [GROUPAI_RELAY] 进入 MIDDLE：承接补充 / 追加 prompt_parts → message(带 channel+target) 发文字 → 写 context.md → sessions_send 接力至 C 群会话 → 自检后 NO_REPLY
   └─► C（WAIT → LAST / image_owner）
          ├─ 入站时 WAIT：零工具调用，立即 NO_REPLY
          └─ 收到 [GROUPAI_RELAY] 进入 LAST：收口 + 汇总全员 prompt_parts 生图 → message(带 channel+target 图文合一发 1 次) → 更 context.md 与 record.md → 自检后 NO_REPLY（自动释放轮次锁）
```

## 🧩 搭配其他 Skill（本分支已内置 `wenai` 适配）

本分支已在 `SKILL.md` 的 **§5 协作联动技能** 中预置了 **`wenai`** 多人协作适配规则（旁白 200–300 字、各成员独立 100 字符内 `tts` 纯语音且支持情绪标签并必填 `channel`/`target`、全员拼合 `prompt_parts` 由末位 `image_owner` 统一出图、私有 `stats.md` 独立计数，以及由末位统一更新 `~/shared/record.md`）。如需联动其他技能，可继续在 §5 按需追加。

## 致谢 / Acknowledgements

本项目获 [LINUX DO](https://linux.do) 开源推广支持
