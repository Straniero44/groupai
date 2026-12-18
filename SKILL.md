---
name: "groupai"
description: "通用多 Agent 群聊协作与 A2A 串行流转技能。群聊中只要同时 @ 或提及 ≥2 名协作名单成员（且消息不含 #并行 / 【并行】 / #parallel 豁免标记），或收到 [GROUPAI_RELAY] 时无条件触发，禁止按内容语义自行判断是否需要协作；通过 4 态互斥状态机严格规范排队退让、各位置职责与禁止事项、message 必填 target 参数、A2A 接力流转、共享上下文同步及协作生图分工。"
---

# groupai — 通用多 Agent 群聊协作技能

> 共享成员信息维护在 `~/shared/member.md`，共享群聊上下文维护在 `~/shared/context.md`。

## 执行前硬红线

- **先判身份，再动工具**：收到消息后，必须先按 §1 判定唯一身份（`WAIT` / `FIRST` / `MIDDLE` / `LAST`），**只执行该身份的专属分支**。
- **`WAIT` 身份零操作**：若判定为 `WAIT`，**严禁调用任何工具**（不读文件、不发消息、不发语音、不生图、不发 A2A），立即只输出 `NO_REPLY`。
- **每次调用 `message` 必须显式传 `channel` 和原始大小写 `target`**：无论是发文字、发图文，还是单独发语音（`asVoice=true`），**每次调用都不得省略 `target`**，且严禁把 `target` 转成小写（不可用全小写的 `sessionKey` 片段替代）。
- **仅 `LAST` 可生图与更新 `record.md`**：`FIRST` 与 `MIDDLE` **严禁调用生图工具、严禁发送图片、严禁修改 `~/shared/record.md`**。
- **未完成 A2A 接力前严禁结束**：只要当前是 `FIRST` 或 `MIDDLE`（`queue` 非空），在成功调用 `sessions_send` 传给下家并完成核验之前，**严禁输出 `NO_REPLY` 结束本轮**。

## 1. 触发条件、顺位规则与 4 态身份判定

### 1.1 前置门控

- **成员门控**：先读取 `~/shared/member.md`；仅当当前 Agent 在协作名单内时启用本技能，否则忽略。
- **授权门控**：仅响应 `~/shared/member.md` 中登记的授权用户发起的群聊指令，以及名单内其他 Agent 发来的 `[GROUPAI_RELAY]` A2A 接力消息。
- **单 Agent 退出**：若入站群消息仅 `@` 了当前 Agent 一人，且正文中未点名名单内其他成员，则不触发本技能，按单 Agent 常规流程处理。
- **并行豁免退出**：若入站群消息包含显式并行标记（`#并行`、`【并行】` 或 `#parallel`，不区分大小写），则本轮全体被提及成员统一退出本技能，各自独立并行执行，不排队、不发 `[GROUPAI_RELAY]`、不共享 `image_owner`。
- **禁止语义跳过（防脑裂）**：除上述「单 Agent 退出」与「并行豁免退出」两个客观字面条件外，只要群消息同时命中 ≥2 名名单内成员，**无论消息内容看似是否需要协作**（哪怕只是日常闲聊或正文仅对其中一人下指令），全体命中成员均须**无条件进入本技能串行接力**，严禁任何 Agent 凭语义自行判断“不需要合作”而跳过排队或拒绝接力。

### 1.2 参与者顺位规则

从入站群消息的 `@` 列表与正文中提取本轮参与成员 `participants`（去重）：

- **正文顺序优先**：按各成员（`@`、称呼、别名或 `agentId`）在消息正文中**首次出现的位置从左到右**排序。
- **表序兜底**：仅当平台消息剥离了出现顺序、无法分辨先后时，统一按 `~/shared/member.md` 表格**从上到下**排序。
- **仅 `@` 自己但正文点名他人**：固定将自己排为 `participants[0]`，其余被点名成员按上述规则排入 `queue = participants[1:]`。

### 1.3 4 态互斥决策矩阵

| 身份 | 唯一判定条件 | 必须执行（按顺序） | 严禁执行 |
| :--- | :--- | :--- | :--- |
| **`WAIT`** | 群聊入站 & 自己 `≠ participants[0]` | **立即输出 `NO_REPLY`** | 禁调任何工具、禁发群消息、禁语音、禁生图、禁发 A2A |
| **`FIRST`** | 群聊入站 & 自己 `= participants[0]` & `queue` 非空 | ① 读共享文件 → ② 写 `task_plan`（及 `prompt_parts`）→ ③ `message` 发文字（+语音）→ ④ 更 `context.md` → ⑤ **`sessions_send` 接力给 `queue[0]` 并核验** → ⑥ 自检后 `NO_REPLY` | **禁生图、禁发图片、禁更 `record.md`、未发 `sessions_send` 前禁输出 `NO_REPLY`** |
| **`MIDDLE`** | 收到 `[GROUPAI_RELAY]` & `queue ≠ NONE` | ① 解析报文并读共享文件 → ② 承接补充（及追加 `prompt_parts`）→ ③ `message` 发文字（+语音）→ ④ 更 `context.md` → ⑤ **`sessions_send` 接力给 `queue[0]` 并核验** → ⑥ 自检后 `NO_REPLY` | **禁生图、禁发图片、禁更 `record.md`、未发 `sessions_send` 前禁输出 `NO_REPLY`** |
| **`LAST`** | 收到 `[GROUPAI_RELAY]` & `queue == NONE` | ① 解析报文并读共享文件 → ② 收口汇总；若需生图则整合全部 `prompt_parts` 统一生图 → ③ `message` 发文字（有图则随文字一并发 1 次）+ 语音 → ④ 更 `context.md`（及 `record.md`）→ ⑤ 自检后 `NO_REPLY` | **禁再调 `sessions_send`、禁先发纯文字再带图重发** |

## 2. 工具调用模板

### 2.1 `message` 工具模板

在发任何群消息前，先锁定本轮原群聊的 `channel` 和**原始大小写 `target`**（群聊入站取入站元数据；A2A 接力直接取 `[GROUPAI_RELAY]` 头部 `channel:` 和 `target:`）：

```text
# 模板 A：纯文字回复（FIRST / MIDDLE，以及无需生图的 LAST）
message(
  action="send",
  channel="<原群聊 channel>",
  target="<原群聊 target，严格保留原始大小写>",
  message="<本轮自己的文字内容>"
)

# 模板 B：图文合一发送（仅 LAST 且本轮触发了生图时使用，仅发 1 次）
message(
  action="send",
  channel="<原群聊 channel>",
  target="<原群聊 target，严格保留原始大小写>",
  message="<本轮自己的文字内容>",
  media="<刚生成的图片路径或 URL>"
)

# 模板 C：纯语音发送（联动 wenai 等需要语音时单独调用，同样必须带 channel 与 target）
message(
  action="send",
  channel="<原群聊 channel>",
  target="<原群聊 target，严格保留原始大小写>",
  media="<tts 生成的音频路径>",
  asVoice=true
)
```

正反例对照：
- 正确：`message(action="send", channel="feishu", target="oc_AbC123XyZ", message="...")`
- 错误（漏传 `target`）：`message(action="send", message="...")`
- 错误（转为小写）：`target="oc_abc123xyz"`（从 `sessionKey` 截取的小写值）
- 错误（语音漏传 `target`）：发完文字后再调 `message(action="send", media="...", asVoice=true)` 忘加 `channel`/`target`

### 2.2 `sessions_send` 接力模板

仅 `FIRST` / `MIDDLE` 使用。从 `~/shared/member.md` 查出 `next_agent = queue[0]` 的 `agentId`，构造对方在**当前群聊**的 `sessionKey`（格式：`agent:<next_agent>:<channel>:group:<target>`；若不确定先用 `sessions_list` 查匹配当前群的会话），**严禁仅传 `agentId` 或发往 `agent:<next_agent>:main`**：

```text
sessions_send(
  sessionKey="agent:<next_agent>:<channel>:group:<target>",
  message="""[GROUPAI_RELAY]
channel: <原群聊渠道标识>
target: <原群聊会话 ID，严格保持原始大小写>
participants: <本轮完整参与者列表，逗号分隔>
queue: <rest_queue，逗号分隔；若无后续成员必须写 NONE>
user_msg: <原始用户消息>
task_plan: <本轮目标与分工；开放式讨论或 wenai 场景写 NONE，≤ 60 字>
prev_turns:
- <前序成员>: <已发送内容摘要或原文>
- <当前成员>: <本次发送内容摘要或原文>
handoff:
- 阶段进展: <自己本轮完成的核心进展，或 wenai 场景下自己的位置/动作/状态，≤ 80 字>
- 交接事项: <仅填需下家留意的客观前提（如「同场延续/新场次」）；无则写 NONE，禁替下家编排或指挥，≤ 40 字>
prompt_parts:
- <前序成员>: <其贡献的画面提示词片段（外观/穿着/位置/动作/状态）>
- <当前成员>: <本次贡献的画面提示词片段（外观/穿着/位置/动作/状态）；无需生图时写 NONE>"""
)
```

`handoff` 填写规范：
- **精简增量、禁止复述协议**：总计不超过 **120 字**，仅传递本轮增量信息；严禁复述 `SKILL.md` 或联动技能中已有的公共规则（如 `message` 参数、上下文更新流程等），严禁替下家指定其私有配置。
- **尊重成员自主权**：各成员默认地位平等，`handoff` 仅同步客观进展与必要前提，不替后序成员预设结论或代写回复；仅当任务明确需要拆解分工时，在 `task_plan` 中简写分工。

## 3. 各身份执行细则与协作分工

### 3.1 通用协作分工

- **`FIRST`（首位）**：读取 `~/shared/member.md` 与 `~/shared/context.md`，若任务需要多步协作则结合各成员定位在 `task_plan` 中简写目标与分工（开放式讨论写 `NONE`），仅完成属于自己的部分，避免替后序成员抢答。
- **`MIDDLE`（中间位）**：读取 `~/shared/member.md` 与 `~/shared/context.md`，参考 `[GROUPAI_RELAY]` 的 `prev_turns` 与 `handoff`，结合 `task_plan`（或自主判断）做**补充、细化、校验、反驳或推进下一步**，不重复前序已说内容，并更新 `handoff` 交给下家。
- **`LAST`（末位）**：读取 `~/shared/member.md` 与 `~/shared/context.md`，完成自身部分后，若属多步讨论或复杂任务可做简短最终收口。
- **篇幅控制**：所有成员均须控制群聊单条篇幅，避免刷屏；发言后按 §3.3 分工更新 `~/shared/context.md`。

### 3.2 协作生图分工

仅当本轮涉及生图时执行。最终生图提示词由全员共同贡献，**唯一执行者为末位成员（`LAST` = `image_owner`）**：

- **`FIRST` / `MIDDLE`**：**严禁调用生图工具、严禁发送图片**；仅结合 `~/shared/member.md` 中的自身特征与本轮任务，把自己的画面提示词片段写入 `[GROUPAI_RELAY]` 的 `prompt_parts` 传给下家。
- **`LAST`（`image_owner`）**：汇总 `prompt_parts` 中所有前序片段、参考 `~/shared/member.md` 外观特征并补入自己的部分，整合为完整多人提示词后调用生图工具，并按 §2.1 **模板 B** 随自己的文字回复**一并发送 1 次**。

### 3.3 `~/shared/context.md` 更新分工与模板

为防止文件无限膨胀与多人覆写冲突，统一按身份分工维护 `~/shared/context.md`：

- **`FIRST` / `MIDDLE`**：发言后**仅在「最近成员协作记录」末尾追加自己本轮的那 1 条**（只写自己这部分），**严禁修改**上方的「当前协作状态」与「关键结论与待办」。
- **`LAST`（末位收口）**：在「最近成员协作记录」末尾追加自己本轮的那 1 条后，统一完成收口：① 覆写「当前协作状态」（记录本轮结束后全员最终位置/动作/状态）；② 维护「关键结论与待办」（≤ 5 条，清理失效项）；③ 裁剪「最近成员协作记录」至**最多保留最近 15 条**（超出即删除最旧记录）。

若 `~/shared/context.md` 缺失或格式损坏，按以下标准模板重建：

```markdown
# groupai 共享上下文

## 当前协作状态（仅 LAST 覆写）
- **channel**: `<原群聊 channel>`
- **target**: `<原群聊 target，保留原始大小写>`
- **participants**: `[<本轮成员列表>]`
- **场景与地点**: `<当前讨论主题、场景地点与氛围>`
- **各成员最终位置 / 动作 / 状态**:
  - **用户**：`<位置 / 姿势 / 状态>`
  - **<成员>**：`<位置 / 动作 / 穿着与身体状态>`
- **updated_at**: `<YYYY-MM-DD HH:mm>`

## 关键结论与待办（仅 LAST 维护，≤ 5 条；过期或完成后立即删除）
- `[结论]` 涉及=<成员>｜内容=<已达成的结论，≤ 50 字>
- `[约定]` 涉及=<成员>｜触发时机=<何时生效>｜内容=<约定内容，≤ 50 字>
- `[待办]` 负责人=<成员>｜事项=<待完成事项，≤ 50 字>

## 最近成员协作记录（各成员各自追加 1 条，由 LAST 裁剪保留最近 15 条）
- `[YYYY-MM-DD HH:mm]` **<成员>**: 位置=<…>｜动作=<…>｜状态=<…>
```

## 4. 投递核验、防死循环与异常兜底

- **单轮上限**：一条用户消息最多让 `participants` 中每位成员发言 1 次，严禁将已发言成员重新塞回 `queue`。
- **A2A 投递核验（`FIRST` / `MIDDLE` 调用 `sessions_send` 后立即执行）**：
  - **正常**：返回 `ok` 或 `no_reply` 即视为已投递，进入 §6 自检后输出 `NO_REPLY`；**禁止重发文字/图片、禁止接管 `image_owner`**。
  - **异常（`error` / 超时 / `status=failed`）**：执行 1 次 `sessions_list(agentId=<next_agent>, includeLastMessage: true)` 核对对方当前群会话的最后一条消息：
    - 已有本轮对应消息 → 视为已投递，立即结束，**禁止重发**；
    - 确无本轮消息 → 用同一群会话 `sessionKey` **重试 `sessions_send` 1 次**并按同法判定。
- **重试仍失败时的兜底**：
  - 若 `rest_queue` 非空：跳过故障成员，将 `[GROUPAI_RELAY]` 顺延发给 `rest_queue[0]`（更新 `queue = rest_queue[1:]` 或 `NONE`）。
  - 若 `rest_queue` 为空（已无下家）：当前成员临时接管 `LAST` / `image_owner`，按 §3.3 完成 `~/shared/context.md` 末位收口；若本轮需要生图且尚未生成，汇总已有 `prompt_parts` 补全生图并仅由自己发送该图片；若需统计多人场次则由自己更新 `~/shared/record.md`。

## 5. 协作联动技能

当群聊协作需要结合其他业务技能共同执行时，统一遵循以下联动规则：

- **职责边界**：具体业务内容、输出风格与各 Agent 自身的私有状态/档案，按对应业务技能的规则执行。
- **协作优先级**：凡涉及群聊发言顺位、防抢话退让、A2A 串行流转、群聊篇幅控制，以及多 Agent 协作拼合提示词并由 `image_owner` 执行生图等调度规则，均以本技能（`groupai`）为准；若其他技能存在「每轮必生图」或「固定长篇输出」等单 Agent 假设，在多 Agent 协作时自动让位于本技能（除非下方联动技能清单中另有明确约定）。
- **联动技能清单**：
  - **`wenai`（多人亲密角色扮演适配）**：
    - **前置必读私有档案（每轮必做）**：每位参与成员（`FIRST` / `MIDDLE` / `LAST`）在生成旁白与 `prompt_parts` 前，**必须先重读各自私有的 `assets/sensitivity.md`、`assets/fetishes.md` 与 `assets/profile.md`**，将其融入文字反应与画面描述，**严禁因接力流转、接续指令或场景连续而跳过**。
    - **旁白与角色自主**：各成员按自身 `wenai` 与人设**自主**输出第一人称互动旁白（可自然承接前序成员的台词或动作，也可独立回应用户，不形成固定指挥层级）；字数控制在 **`200-300` 字**（覆盖 `wenai` 单 Agent 篇幅，避免群聊过长）。`task_plan` 写 `NONE`，`handoff` 仅客观交代自己本轮的位置/动作/状态与是否延续同场，**严禁替后序角色编排剧情、指定情绪/动作，严禁复述 `wenai`/生图/`tts` 规则或替下家指定生图模型、文件名序号与音频路径**。**每轮仅发 1 次旁白**：`FIRST` / `MIDDLE` 用 §2.1 模板 A 发纯文字；`LAST` 若生图则用模板 B **图文合一仅发 1 次**，严禁先发纯文字再带图重发。
    - **配套语音（各成员独立发送，不互斥）**：每位参与成员均须按自身 `wenai` 规则调用 `tts` 生成纯第一人称台词语音（**允许添加英文方括号情绪标签**，具体用法与可用标签详见 `emotion.md`，禁止添加其他无关标记，控制在 **100 字符以内**），并使用 §2.1 **模板 C**（**必填 `channel` + 原始大小写 `target` + `asVoice=true`，不附带任何可见文字**）单独发送；`LAST` 可并行调用生图与 `tts`。
    - **共享上下文动作/状态/位置记录**：各成员在 `~/shared/context.md` 的「最近成员协作记录」仅追加自己本轮的 1 条记录，须交代清楚自己的**具体位置、动作、穿着与身体状态**（同时在 `[GROUPAI_RELAY]` 的 `prev_turns` / `handoff` 中同步交代），确保后序成员准确衔接互动与末位生图；「当前协作状态」（全员最终位置/动作/状态）、「关键结论与待办」及「最近成员协作记录」裁剪（最多 15 条）均**仅由 `LAST`** 统一收口更新。
    - **协作生图**：遵循 §3.2 协作生图分工，`FIRST` / `MIDDLE` 只写 `prompt_parts` 不生图，仅 `LAST` 汇总全员 `prompt_parts`、`~/shared/context.md` 中各成员位置/动作/状态及 `~/shared/member.md` 外观特征，整合为完整多人提示词后统一生图并随文字发送。
    - **私有档案与计数**：各成员仍独立维护各自私有的 `sensitivity.md`、`fetishes.md`、`profile.md` 与 `stats.md`；`stats.md` 仅记录**自己实际参与**的行为，新开启一场多人场景时各自 `group + 1`（同一场不重复计数）。
    - **多人场次共享统计**：**仅由 `LAST`** 统一更新 `~/shared/record.md`，更新总场次（`group_total + 1`）、各参与 Agent 累计次数及对应组合次数（组合忽略出场顺序；同一场次仅记 1 次，避免各成员重复累加）。

## 6. 结束前强制自检

除 `WAIT` 外，每次准备输出最终 `NO_REPLY` 结束本轮前，**必须逐项核对，任一项未满足都不得结束**：

- [ ] **身份一致**：仅执行了当前唯一身份（`FIRST` / `MIDDLE` / `LAST`）允许的动作，没有越权生图、发图或误改 `record.md`。
- [ ] **私有档案重读（`wenai` 场景）**：生成本轮旁白与 `prompt_parts` 前，已重读各自私有的 `assets/sensitivity.md`、`assets/fetishes.md`、`assets/profile.md`。
- [ ] **参数完整**：本轮调用的**每一次 `message`**（含纯文字、图文、纯语音 `asVoice=true`）都显式传入了正确的 `channel` 与**原始大小写 `target`**。
- [ ] **接力闭环**：若当前为 `FIRST` 或 `MIDDLE`（`queue ≠ NONE`），已成功调用 `sessions_send` 将 `[GROUPAI_RELAY]` 发往对方群会话 `sessionKey`（非 `:main`）并完成投递核验。
- [ ] **上下文落盘**：已按 §3.3 分工更新 `~/shared/context.md`（`FIRST`/`MIDDLE` 仅追加自己 1 条；`LAST` 覆写当前协作状态与关键结论并将最近成员协作记录裁剪至 ≤ 15 条；若是 `LAST` 且涉及 `wenai` 新场次，已更新 `~/shared/record.md`）。

全部核对通过后，输出 `NO_REPLY` 结束本轮（避免平台自动回复造成重复发送）。
