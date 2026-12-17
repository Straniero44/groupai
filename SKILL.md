---
name: "groupai"
description: "通用多 Agent 群聊协作与 A2A 串行流转技能。通过 4 态互斥状态机严格规范排队退让、各位置职责与禁止事项、message 必填 target 参数、A2A 接力流转、共享上下文同步及协作生图分工。"
---

# groupai — 通用多 Agent 群聊协作协议

> 共享成员清单：`~/shared/member.md` ｜ 共享群聊上下文：`~/shared/context.md`

---

## 执行前硬红线（任何工具调用前必读）

1. **先判身份，再动工具**：收到消息后，必须先按 §1 判定唯一身份（`WAIT` / `FIRST` / `MIDDLE` / `LAST`），**只执行该身份的专属分支**。
2. **`WAIT` 身份零操作**：若判定为 `WAIT`，**严禁调用任何工具**（不读文件、不发消息、不生图、不发 A2A），立即只输出 `NO_REPLY`。
3. **每次调用 `message` 必须显式传 `channel` 和原始大小写 `target`**：无论是发文字、发图文还是单独发送语音/附件，**每次调用都不得省略 `target`**，且严禁把 `target` 转成小写（不可用全小写的 `sessionKey` 片段替代）。
4. **仅 `LAST` 可生图**：`FIRST` 与 `MIDDLE` **严禁调用生图工具、严禁发送或转发图片**。
5. **未完成 A2A 接力前严禁结束**：只要当前是 `FIRST` 或 `MIDDLE`（`queue` 非空），在成功调用 `sessions_send` 传给下家并完成核验之前，**严禁输出 `NO_REPLY` 结束本轮**。

---

## 1. 门控与 4 态互斥身份判定

### 1.1 前置门控（按顺序检查）
1. **成员门控**：先读取 `~/shared/member.md`；仅当当前 Agent 在协作名单内时启用本技能，否则忽略。
2. **授权门控**：仅响应 `~/shared/member.md` 中登记的授权用户发起的群聊指令，以及名单内其他 Agent 发来的 `[GROUPAI_RELAY]` A2A 接力消息。
3. **单 Agent 退出**：若入站群消息仅 `@` 了当前 Agent 一人，且正文中未点名名单内其他成员，则不触发本技能，按单 Agent 常规流程处理。

### 1.2 参与者顺位唯一算法（禁止歧义）
从入站群消息的 `@` 列表与正文中提取本轮参与成员 `participants`（去重）：
1. **第一优先级（正文顺序）**：按各成员（`@`、称呼、别名或 `agentId`）在消息正文中**首次出现的位置从左到右**排序。
2. **第二优先级（表序兜底）**：仅当平台消息剥离了出现顺序、无法分辨先后时，统一按 `~/shared/member.md` 表格**从上到下**排序。
3. **仅 `@` 自己但正文点名他人**：固定将自己排为 `participants[0]`，其余被点名成员按上述规则排入 `queue = participants[1:]`。

### 1.3 4 态互斥决策矩阵（只能落入以下 1 行）

| 身份 | 唯一判定条件 | 必须执行（严格按序） | **严禁执行（触犯即违规）** |
| :--- | :--- | :--- | :--- |
| **`WAIT`** | 群聊入站 & 自己 `≠ participants[0]` | **立即输出 `NO_REPLY`** | 禁调任何工具、禁发群消息、禁生图、禁发 A2A |
| **`FIRST`** | 群聊入站 & 自己 `= participants[0]` & `queue` 非空 | ① 读共享文件 → ② 写 `task_plan`（及 `prompt_parts`）→ ③ `message` 发文字 → ④ 更 `context.md` → ⑤ **`sessions_send` 接力给 `queue[0]` 并核验** → ⑥ 自检后 `NO_REPLY` | **禁生图、禁发图片、未发 `sessions_send` 前禁输出 `NO_REPLY`** |
| **`MIDDLE`** | 收到 `[GROUPAI_RELAY]` & `queue ≠ NONE` | ① 解析报文并读共享文件 → ② 承接补充（及追加 `prompt_parts`）→ ③ `message` 发文字 → ④ 更 `context.md` → ⑤ **`sessions_send` 接力给 `queue[0]` 并核验** → ⑥ 自检后 `NO_REPLY` | **禁生图、禁发图片、未发 `sessions_send` 前禁输出 `NO_REPLY`** |
| **`LAST`** | 收到 `[GROUPAI_RELAY]` & `queue == NONE` | ① 解析报文并读共享文件 → ② 收口汇总；若需生图则整合全部 `prompt_parts` 统一生图 → ③ `message` 发文字（有图则随文字一并发 1 次）→ ④ 更 `context.md` → ⑤ 自检后 `NO_REPLY` | **禁再调 `sessions_send`、禁先发纯文字再带图重发** |

---

## 2. 固定工具调用模板（必填参数强约束）

### 2.1 `message` 工具标准模板（`channel` 与 `target` 永远必填）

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

# 模板 C：单独发送语音/附件（如联动技能要求发送语音或媒体时，同样必须带 channel 与 target！）
message(
  action="send",
  channel="<原群聊 channel>",
  target="<原群聊 target，严格保留原始大小写>",
  media="<媒体或音频路径>",
  asVoice=true
)
```

**正反例对照**：
- ✅ 正确：`message(action="send", channel="feishu", target="oc_AbC123XyZ", message="...")`
- ❌ 错误 1（漏传 `target`）：`message(action="send", message="...")` → **绝对禁止**
- ❌ 错误 2（转成小写）：`target="oc_abc123xyz"`（从 `sessionKey` 截取的小写值）→ **绝对禁止**
- ❌ 错误 3（二次发送漏传 `target`）：发完文字后再发附件/语音时忘加 `channel`/`target` → **绝对禁止**

### 2.2 `sessions_send` 标准模板（仅 `FIRST` / `MIDDLE` 使用）

从 `~/shared/member.md` 查出 `next_agent = queue[0]` 的 `agentId`，构造对方在**当前群聊**的 `sessionKey`：
- 标准格式：`agent:<next_agent>:<channel>:group:<target>`（沿用当前群聊 `channel` 与 `target`；若不确定先用 `sessions_list` 查匹配当前群的会话）。
- **严禁仅传 `agentId` 或发往 `agent:<next_agent>:main`**（避免脱离群聊上下文）。

```text
sessions_send(
  sessionKey="agent:<next_agent>:<channel>:group:<target>",
  message="""[GROUPAI_RELAY]
channel: <原群聊渠道标识>
target: <原群聊会话 ID，严格保持原始大小写>
participants: <本轮完整参与者列表，逗号分隔>
queue: <rest_queue，逗号分隔；若无后续成员必须写 NONE>
user_msg: <原始用户消息>
task_plan: <本轮目标与各成员简要分工>
prev_turns:
- <前序成员>: <已发送内容摘要或原文>
- <当前成员>: <本次发送内容摘要或原文>
handoff: <阶段性结论、中间产物或需下一 Agent 承接的事项>
prompt_parts:
- <前序成员>: <其贡献的提示词片段>
- <当前成员>: <本次贡献的提示词片段；无需生图时写 NONE>"""
)
```

---

## 3. 各身份执行细则

### 3.1 通用协作分工
- **`FIRST`（首位）**：读取 `~/shared/member.md` 与 `~/shared/context.md`，结合各成员定位拆解任务目标与分工写入 `task_plan`，仅完成属于自己的部分，避免替后序成员抢答。
- **`MIDDLE`（中间位）**：读取 `~/shared/member.md` 与 `~/shared/context.md`，承接 `[GROUPAI_RELAY]` 的 `prev_turns` 与 `handoff`，按 `task_plan` 做**补充、细化、校验、反驳或推进下一步**，不重复前序已说内容，并更新 `handoff` 交给下家。
- **`LAST`（末位）**：读取 `~/shared/member.md` 与 `~/shared/context.md`，完成自身部分后，若属多步讨论或复杂任务可做简短最终收口。
- 所有成员均须控制群聊单条篇幅，避免刷屏；发言后将本轮关键进展与结论同步写入 `~/shared/context.md`。

### 3.2 协作生图分工（仅当本轮涉及生图时执行）
- 最终生图提示词由全员共同贡献，**唯一执行者为末位成员（`LAST` = `image_owner`）**。
- **`FIRST` / `MIDDLE`**：**严禁调用生图工具、严禁发送图片**；仅结合 `~/shared/member.md` 中的自身特征与本轮任务，把自己的画面提示词片段写入 `[GROUPAI_RELAY]` 的 `prompt_parts` 传给下家。
- **`LAST`（`image_owner`）**：汇总 `prompt_parts` 中所有前序片段、参考 `~/shared/member.md` 外观特征并补入自己的部分，整合为完整提示词后调用生图工具，并按 **模板 B** 随自己的文字回复**一并发送 1 次**。

---

## 4. 投递核验、防死循环与异常兜底

1. **单轮上限**：一条用户消息最多让 `participants` 中每位成员发言 1 次，严禁将已发言成员重新塞回 `queue`。
2. **A2A 投递核验（`FIRST` / `MIDDLE` 调用 `sessions_send` 后立即执行）**：
   - **正常**：返回 `ok` 或 `no_reply` 即视为已投递，进入 §6 自检后输出 `NO_REPLY`；**禁止重发文字/图片、禁止接管 `image_owner`**。
   - **异常（`error` / 超时 / `status=failed`）**：执行 1 次 `sessions_list(agentId=<next_agent>, includeLastMessage: true)` 核对对方当前群会话的最后一条消息：
     - 已有本轮对应消息 → 视为已投递，立即结束，**禁止重发**；
     - 确无本轮消息 → 用同一群会话 `sessionKey` **重试 `sessions_send` 1 次**并按同法判定。
3. **重试仍失败时的兜底**：
   - 若 `rest_queue` 非空：跳过故障成员，将 `[GROUPAI_RELAY]` 顺延发给 `rest_queue[0]`（更新 `queue = rest_queue[1:]` 或 `NONE`）。
   - 若 `rest_queue` 为空（已无下家）：当前成员临时接管 `LAST` / `image_owner`，若本轮需要生图且尚未生成，汇总已有 `prompt_parts` 补全生图并仅由自己发送该图片。

---

## 5. 协作联动技能

当群聊协作需要结合其他业务技能共同执行时，统一遵循以下联动规则：

1. **职责边界**：具体业务内容、输出风格与各 Agent 自身的私有状态/档案，按对应业务技能的规则执行。
2. **协作优先级**：凡涉及群聊发言顺位、防抢话退让、A2A 串行流转、群聊篇幅控制，以及多 Agent 协作拼合提示词并由 `image_owner` 执行生图等调度规则，均以本技能（`groupai`）为最高优先级；若其他技能存在「每轮必生图」或「固定长篇输出」等单 Agent 假设，在多 Agent 协作时自动让位于本技能（除非下方联动技能清单中另有明确约定）。
3. **联动技能清单**：（按需在此追加具体技能名称及补充约定，当前留空）

---

## 6. 输出 `NO_REPLY` 前强制自检（Exit Gate）

除 `WAIT` 外，每次准备输出最终 `NO_REPLY` 结束本轮前，**必须逐项核对，任一项未满足都不得结束**：

- [ ] **身份一致**：我只执行了当前唯一身份（`FIRST` / `MIDDLE` / `LAST`）允许的动作，没有越权生图或发图。
- [ ] **参数完整**：我本轮调用的**每一次 `message`**（含纯文字、图文或附加媒体）都显式传入了正确的 `channel` 与**原始大小写 `target`**。
- [ ] **接力闭环**：若我是 `FIRST` 或 `MIDDLE`（`queue ≠ NONE`），我**已经成功调用 `sessions_send`** 将 `[GROUPAI_RELAY]` 发往对方群会话 `sessionKey`（非 `:main`）并完成投递核验。
- [ ] **上下文落盘**：我已将本轮关键进展同步写入 `~/shared/context.md`。

全部打勾后，输出 `NO_REPLY` 结束本轮（避免平台自动回复造成重复发送）。
