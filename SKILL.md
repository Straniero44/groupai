---
name: "groupai"
description: "通用多 Agent 群聊协作与 A2A 串行流转技能。定义多 Agent 同时被 @ 时的顺位退让、任务分工与增量协作、A2A 上下文流转、共享上下文同步及协作生图分工。"
---

# groupai — 通用多 Agent 群聊协作技能

> 共享成员信息维护在 `~/shared/member.md`，共享群聊上下文维护在 `~/shared/context.md`。

## 1. 触发条件与门控

1. **成员门控**：先读取 `~/shared/member.md`，仅当当前 Agent 在协作名单内时启用本技能；不在名单内的 Agent 直接忽略。
2. **授权门控**：仅响应 `~/shared/member.md` 中登记的授权用户发起的群聊指令，以及来自名单内其他 Agent 的 `[GROUPAI_RELAY]` A2A 接力消息。
3. **单 Agent 退出**：若消息仅 `@` 了当前 Agent 一人，且正文中未点名名单内其他成员，则不触发本技能，按单 Agent 常规流程处理。

## 2. 多 Agent 被 @ 时的顺位退让

### 情况 A：收到群聊入站消息
从入站消息的被 `@` 列表或正文中提取本轮参与者 `participants`：

1. **同时 `@` 了多个 Agent**：
   - 按被 `@` 顺序（或 `~/shared/member.md` 默认顺位）确定 `participants`。
   - **当前 Agent 为 `participants[0]`**：作为本轮首位发言者，设定剩余队列 `queue = participants[1:]`，进入 §3。
   - **当前 Agent 不是 `participants[0]`**：**立即输出 `NO_REPLY` 保持静默**，不发送群消息、不调用生图工具，等待前序成员通过 A2A 流转。
2. **仅 `@` 了当前 Agent，但正文点名了其他成员**：
   - 当前 Agent 作为首位，将被点名成员依次加入 `queue`，设定 `participants = [自己, ...queue]`，进入 §3。

### 情况 B：收到 A2A 接力消息（以 `[GROUPAI_RELAY]` 开头）
- 解析 `channel`、`target`、`participants`、`queue`、`user_msg`、`task_plan`、`prev_turns`、`handoff`、`prompt_parts`，直接进入 §3。

## 3. 串行协作、通用分工与 A2A 流转

按顺序执行：

1. **读取共享数据**：读取 `~/shared/member.md` 与 `~/shared/context.md`，获取成员定位、协作信息与群聊共享上下文。
2. **通用任务协作与分工（所有协作任务适用）**：
   - **首位成员（`participants[0]`）**：结合 `~/shared/member.md` 中各成员的定位，先拆解本轮任务目标与简要分工（写入 `task_plan`），完成属于自己的部分，避免各成员重复回答同一内容。
   - **后续成员**：承接 `prev_turns` 与 `handoff` 中的前序进展，按 `task_plan` 执行**补充、细化、校验、反驳或推进下一步**，不重复复述前序成员已经说过的内容；若有阶段性结论或需下家处理的事项，写入 `handoff` 继续流转。
   - **末位成员（`queue` 为空）**：完成自身部分后，若本轮属于多步讨论或复杂任务，可顺带做简短的最终汇总收口。
   - 群聊多 Agent 同轮发言时注意控制各自篇幅，避免刷屏。
3. **协作生图分工（仅当本轮涉及生图时执行）**：
   - 图片的最终提示词由本轮参与的多个 Agent **共同协作产出**，并由队列最后一位成员（`queue` 为空者，担任 `image_owner`）统一整合后调用生图工具。
   - **非最后一位（`queue` 非空）**：不调用生图工具；结合 `~/shared/member.md` 与本轮内容产出自己负责的提示词片段，写入 A2A 接力消息的 `prompt_parts` 流转至下一 Agent。
   - **最后一位（`queue` 为空 = `image_owner`）**：汇总 `prompt_parts` 中所有前序成员提供的片段、参考 `~/shared/member.md` 中的成员信息并补充自己的部分，整合成完整提示词后调用生图工具。
4. **发送群消息并更新共享上下文**（注意：`message` 工具指定的 `target` **严格区分大小写**，必须原样保留入站消息或 `[GROUPAI_RELAY]` 中的原始大小写，禁止使用被转为小写的 `sessionKey` 片段替代）：
   - **非最后一位（`queue` 非空）**：仅使用 `message` 工具将**自己的文字回复**发送到原群聊会话（沿用 `channel` 与 `target`），不发送也不转发任何图片；接力投递前将关键进展与结论同步写入 `~/shared/context.md`。
   - **最后一位（`queue` 为空）**：使用 `message` 工具将**自己的文字回复**（若本轮触发了生图，仅由自己附带刚生成的图片）发送到原群聊会话；将本轮关键进展与结论同步写入 `~/shared/context.md`。
5. **A2A 流转与防重复投递**：
   - 若 `queue` 非空，取 `next_agent = queue[0]`、`rest_queue = queue[1:]`（在 `~/shared/member.md` 查对应 `agentId`），**必须指定对方在当前群聊的 `sessionKey`**（格式：`agent:<next_agent>:<channel>:group:<target>`，直接沿用当前群聊的 `channel` 与 `target`；若不确定可先通过 `sessions_list` 查找匹配当前 `target` 的群会话），**禁止仅传 `agentId`（避免误落入对方主会话 `agent:<next_agent>:main` 导致脱离群聊上下文）**，然后调用 `sessions_send(sessionKey=..., message=...)` 发送 A2A 接力消息：
     ```text
     [GROUPAI_RELAY]
     channel: <原群聊渠道标识>
     target: <原群聊会话 ID（严格保持原始大小写）>
     participants: <本轮完整参与者列表，逗号分隔>
     queue: <rest_queue，逗号分隔；为空时写 NONE>
     user_msg: <原始用户消息>
     task_plan: <本轮目标与各成员简要分工>
     prev_turns:
     - <前序成员>: <已发送内容摘要或原文>
     - <当前成员>: <本次发送内容摘要或原文>
     handoff: <阶段性结论、中间产物或需下一 Agent 承接的事项>
     prompt_parts:
     - <前序成员>: <其贡献的提示词片段>
     - <当前成员>: <本次贡献的提示词片段（无需生图时留空）>
     ```
   - 因步骤 4 已通过 `message` 工具显式投递，本轮结束输出 `NO_REPLY`，避免渠道自动回复造成重复发送。
6. **接力投递核验与兜底（发出 `sessions_send` 后执行）**：
   - **核验依据**：
     - **正常**：`sessions_send` 返回 `ok` / `no_reply` 即视为已投递，立即结束；**禁止重发文字或图片、禁止接管 `image_owner`**。
     - **异常（`error` / 超时 / `status=failed`）**：用一次 `sessions_list(agentId=<接手成员>, includeLastMessage: true)` 定位到**当前群会话 `sessionKey`**，核对其最后一条消息。有本轮对应消息表示已投递，结束；没有本轮对应消息则用同一群会话 `sessionKey` 重试接力一次，结果按同法判定。
   - **判定规则**：
     - **已确认投递**：立即结束，**禁止重发文字或图片**。
     - **确认无投递且重试失败**：方可按 §4 兜底规则顺延至下一 Agent，或在已无下一位时接管 `image_owner`。

## 4. 防死循环与异常兜底

1. **单轮上限**：一条用户消息最多让 `participants` 中每个成员发言 1 次，严禁将已发言成员重新加入 `queue`。
2. **流转失败兜底**：按 §3 步骤 6 完成核验与重试后，若仍确认无投递，跳过该成员并流转至 `rest_queue` 中的下一 Agent；若已无下一位且本轮需要生图但尚未生成，由当前成员接管 `image_owner`，汇总已有 `prompt_parts` 完成生图并仅由当前成员发送该图片。

## 5. 协作联动技能

当群聊协作需要结合其他业务技能共同执行时，统一遵循以下联动规则：

1. **职责边界**：具体业务内容、输出风格与各 Agent 自身的私有状态/档案，按对应业务技能的规则执行。
2. **协作优先级**：凡涉及群聊发言顺位、防抢话退让、A2A 串行流转、群聊篇幅控制，以及多 Agent 协作拼合提示词并由 `image_owner` 执行生图等调度规则，均以本技能（`groupai`）为准；若其他技能存在「每轮必生图」或「固定长篇输出」等单 Agent 假设，在多 Agent 协作时自动让位于本技能（除非下方联动技能清单中另有明确约定）。
3. **联动技能清单**：
   - **`wenai`（多人亲密角色扮演适配）**：
     - **旁白与篇幅**：各成员按自身 `wenai` 与人设输出第一人称互动旁白，承接前序成员的台词或动作；字数控制在 **`200-300` 字**（覆盖 `wenai` 单 Agent 篇幅，避免群聊过长）。**旁白每轮仅通过 `message` 工具发送 1 次；若当前成员负责生图（`image_owner`），则随图片一并发送 1 次，禁止先发纯文字再随图重发。**
     - **配套语音（各成员独立发送，不互斥）**：与生图不同，**每位参与成员均须按自身 `wenai` 规则调用 `tts` 生成并发送自己的配套语音**（纯第一人称台词，**允许添加英文方括号情绪标签**，具体用法与可用标签详见 `emotion.md`，禁止添加其他无关标记，控制在 **100 字符以内**）；**每条语音只发纯语音、禁止附带任何可见文字**（单独调用一次 `message` 以 `asVoice=true` 发送；`image_owner` 仍可并行调用生图与 `tts`）。
     - **协作生图**：覆盖 `wenai` 单 Agent 每轮必生图规则；前序成员不直接调用 `image_generate`，而是结合 `~/shared/member.md` 中自己的固定外观特征与本轮动作，在 `prompt_parts` 中补充画面片段；由末位 `image_owner` 汇总全员 `prompt_parts` 与 `~/shared/member.md` 外观特征，整合为完整多人提示词后统一生图并仅由自己发送图片（随本轮文字旁白一并发送）。
     - **私有档案与计数**：各成员仍独立维护各自私有的 `sensitivity.md`、`fetishes.md`、`profile.md` 与 `stats.md`；`stats.md` 仅记录**自己实际参与**的行为，新开启一场多人场景时各自 `group + 1`（同一场不重复计数）。
     - **多人场次共享统计**：由每场多人场景的末位成员统一更新 `~/shared/record.md`，更新总场次（`group_total + 1`）、各参与 Agent 累计次数及对应组合次数（组合忽略出场顺序；同一场次仅记 1 次，避免各成员重复累加）。
