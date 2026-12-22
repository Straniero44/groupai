import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import register, { extractParticipantsFromText } from "./index.js";

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "groupai-guard-test-"));
fs.writeFileSync(
  path.join(tmpDir, "member.md"),
  `# groupai 成员清单
## 协作 Agent 列表
| OpenClaw Agent ID (agentId) | 渠道账号 | 成员称呼 / 别名 | 定位 | 平台机器人 ID |
|---|---|---|---|---|
| \`agent_a\` | \`agent_a\` | 成员A / Alice | 拆解 | bot_a |
| \`agent_b\` | \`agent_b\` | 成员B / Bob | 补充 | bot_b |
| \`agent_c\` | \`agent_c\` | 成员C / Carol | 收口 | bot_c |
`,
  "utf8"
);

function createHarness(pluginConfig = {}) {
  const hooks = new Map();
  const api = {
    pluginConfig: { sharedDir: tmpDir, ...pluginConfig },
    logger: { info: () => {}, warn: () => {} },
    on(name, fn) {
      hooks.set(name, fn);
    },
  };
  register(api);
  return hooks;
}

try {
  const hooks = createHarness({ autoFixTarget: true });
  const msgRec = hooks.get("message_received");
  const before = hooks.get("before_tool_call");
  const after = hooks.get("after_tool_call");
  const agentEnd = hooks.get("agent_end");

  const origTarget = "oc_AbC123XyZ";
  const lowerSk = (aid) => `agent:${aid}:feishu:group:${origTarget.toLowerCase()}`;

  // 1. Multi-agent inbound mention (@Bob @Alice @Carol -> deterministic left-to-right order: agent_b -> agent_a -> agent_c)
  await msgRec(
    { channel: "feishu", target: origTarget, isGroup: true, text: "@Bob @Alice @Carol 一起画张图" },
    { agentId: "agent_b", sessionKey: lowerSk("agent_b") }
  );

  // 2. Out-of-turn agent_a (WAIT) tries to send message -> BLOCKED
  let r = await before(
    { toolName: "message", params: { action: "send", channel: "feishu", target: origTarget, message: "抢话" } },
    { agentId: "agent_a", sessionKey: lowerSk("agent_a") }
  );
  assert.equal(r.block, true, "Out-of-turn WAIT agent must be blocked");

  // 3. First agent (agent_b) tries to call image_generate -> BLOCKED
  r = await before(
    { toolName: "image_generate", params: { prompt: "test" } },
    { agentId: "agent_b", sessionKey: lowerSk("agent_b") }
  );
  assert.equal(r.block, true, "Non-LAST agent must be blocked from image_generate");

  // 4. First agent (agent_b) calls message WITHOUT target -> AUTO-FIXED to original-case target!
  r = await before(
    { toolName: "message", params: { action: "send", message: "Bob 回复" } },
    { agentId: "agent_b", sessionKey: lowerSk("agent_b") }
  );
  assert.equal(r.block, undefined);
  assert.equal(r.params.channel, "feishu");
  assert.equal(r.params.target, origTarget);

  // 4b. Wrong-case target in voice call (asVoice=true) -> AUTO-FIXED to original-case target!
  r = await before(
    { toolName: "message", params: { action: "send", channel: "feishu", target: origTarget.toLowerCase(), media: "/tmp/v.ogg", asVoice: true } },
    { agentId: "agent_b", sessionKey: lowerSk("agent_b") }
  );
  assert.equal(r.params.target, origTarget);

  // 5. Relay to :main session -> BLOCKED
  const relayBtoA = `[GROUPAI_RELAY]
channel: feishu
target: ${origTarget}
participants: agent_b, agent_a, agent_c
queue: agent_c
user_msg: 一起画张图`;
  r = await before(
    { toolName: "sessions_send", toolCallId: "c1", params: { sessionKey: "agent:agent_a:main", message: relayBtoA } },
    { agentId: "agent_b", sessionKey: lowerSk("agent_b") }
  );
  assert.equal(r.block, true, "Relay to :main session must be blocked");

  // 6. Valid relay B -> A on group session (with lowercased target in sessionKey -> auto-repaired!)
  r = await before(
    { toolName: "sessions_send", toolCallId: "c2", params: { sessionKey: lowerSk("agent_a"), message: relayBtoA } },
    { agentId: "agent_b", sessionKey: lowerSk("agent_b") }
  );
  assert.equal(r.block, undefined);
  assert.equal(r.params.sessionKey, `agent:agent_a:feishu:group:${origTarget}`);
  await after({ toolName: "sessions_send", toolCallId: "c2", result: { status: "ok" } }, { agentId: "agent_b" });

  // 7. Now agent_a is active MIDDLE: allowed message (auto-fixed), still blocked from image_generate!
  r = await before(
    { toolName: "message", params: { action: "send", message: "Alice 补充" } },
    { agentId: "agent_a", sessionKey: lowerSk("agent_a") }
  );
  assert.equal(r.params.target, origTarget);

  r = await before(
    { toolName: "image_generate", params: { prompt: "test" } },
    { agentId: "agent_a", sessionKey: lowerSk("agent_a") }
  );
  assert.equal(r.block, true, "MIDDLE agent must still be blocked from image_generate");

  // Relay A -> C (queue: NONE)
  const relayAtoC = `[GROUPAI_RELAY]
channel: feishu
target: ${origTarget}
participants: agent_b, agent_a, agent_c
queue: NONE
user_msg: 一起画张图`;
  r = await before(
    { toolName: "sessions_send", toolCallId: "c3", params: { sessionKey: `agent:agent_c:feishu:group:${origTarget}`, message: relayAtoC } },
    { agentId: "agent_a", sessionKey: lowerSk("agent_a") }
  );
  assert.equal(r.block, undefined);
  await after({ toolName: "sessions_send", toolCallId: "c3", result: { status: "ok" } }, { agentId: "agent_a" });

  // 8. Now agent_c is LAST (image_owner): ALLOWED image_generate + message!
  r = await before(
    { toolName: "image_generate", params: { prompt: "full group scene" } },
    { agentId: "agent_c", sessionKey: lowerSk("agent_c") }
  );
  assert.equal(r.block, undefined, "LAST agent (image_owner) must be allowed to generate image");

  // Loop protection: agent_c trying to relay back to agent_b -> BLOCKED
  r = await before(
    { toolName: "sessions_send", toolCallId: "c4", params: { sessionKey: `agent:agent_b:feishu:group:${origTarget}`, message: relayAtoC } },
    { agentId: "agent_c", sessionKey: lowerSk("agent_c") }
  );
  assert.equal(r.block, true, "Relay back to already-spoken agent must be blocked");

  // agent_end releases turn lock
  await agentEnd({ success: true }, { agentId: "agent_c" });

  // Verify autoFixTarget=false mode blocks missing target cleanly
  const strictHooks = createHarness({ autoFixTarget: false, strictTargetWhenUnknown: true });
  r = await strictHooks.get("before_tool_call")(
    { toolName: "message", params: { action: "send", message: "forgot target" } },
    { agentId: "agent_a", sessionKey: lowerSk("agent_a") }
  );
  assert.equal(r.block, true, "Strict mode with autoFixTarget=false must block missing target");

  // 10. OpenClaw 2026.x canonical message_received payload (DingTalk ctx.channelId + ctx.conversationId + event.metadata)
  const dtOrig = "cidgddiHmrihiZdkgACtbZouQ==";
  const dtSk = (aid) => `agent:${aid}:dingtalk-connector:group:${dtOrig.toLowerCase()}`;
  await msgRec(
    {
      from: "user_1",
      content: "@Alice @Bob 钉钉群测试",
      sessionKey: dtSk("agent_a"),
      metadata: {
        originatingChannel: "dingtalk-connector",
        originatingTo: `group:${dtOrig}`,
        to: dtOrig,
      },
    },
    {
      channelId: "dingtalk-connector",
      conversationId: dtOrig,
      sessionKey: dtSk("agent_a"),
    }
  );
  // agent_b (WAIT) blocked on DingTalk
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtOrig, message: "抢话" } },
    { agentId: "agent_b", sessionKey: dtSk("agent_b") }
  );
  assert.equal(r.block, true, "Out-of-turn agent_b must be blocked on OpenClaw 2026.x DingTalk payload");

  // agent_a passing all-lowercase target -> auto-repaired back to mixed-case dtOrig!
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtOrig.toLowerCase(), message: "Alice 回复" } },
    { agentId: "agent_a", sessionKey: dtSk("agent_a") }
  );
  assert.equal(r.block, undefined);
  assert.equal(r.params.target, dtOrig, "Lowercase DingTalk target must be repaired to original mixed-case");

  // Strict mode (autoFixTarget=false) must BLOCK lowercased DingTalk target and give feedback!
  r = await strictHooks.get("before_tool_call")(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtOrig.toLowerCase(), message: "Alice 回复" } },
    { agentId: "agent_a", sessionKey: dtSk("agent_a") }
  );
  assert.equal(r.block, true, "Strict mode must block lowercased target");
  assert.ok(r.blockReason.includes(dtOrig), "Block reason must tell agent the exact original-case target");

  // 11. Cold start (uncached target): agent passes mixed-case target without channel -> MUST NOT downgrade target to lowercase!
  const freshOrig = "cidFreshMixCaseXyZ==";
  const freshSk = `agent:agent_a:dingtalk-connector:group:${freshOrig.toLowerCase()}`;
  r = await before(
    { toolName: "message", params: { action: "send", target: freshOrig, message: "hi" } },
    { agentId: "agent_a", sessionKey: freshSk }
  );
  assert.equal(r.block, undefined);
  assert.equal(r.params.channel, "dingtalk-connector");
  assert.equal(r.params.target, freshOrig, "Must NEVER downgrade mixed-case paramTarget to lowercase sessionKey target");

  // 12. Cold start (uncached alphabetic target): agent omits target -> MUST NOT inject unverified lowercase sessionKey target!
  const uncachedLowerSk = "agent:agent_a:dingtalk-connector:group:cidnevercachedlowercase==";
  r = await before(
    { toolName: "message", params: { action: "send", message: "missing target on cold start" } },
    { agentId: "agent_a", sessionKey: uncachedLowerSk }
  );
  assert.equal(r.block, true, "Must block missing target instead of injecting unverified lowercase sessionKey target");

  // 13. Discord :channel: and Matrix :room: session keys supported as group sessions
  const slackTarget = "C01AbCdEf99";
  const slackSk = (aid) => `agent:${aid}:slack:channel:${slackTarget.toLowerCase()}`;
  await msgRec(
    { content: "@Carol @Alice Slack频道测试", metadata: { originatingChannel: "slack", originatingTo: `channel:${slackTarget}` } },
    { channelId: "slack", conversationId: slackTarget, sessionKey: slackSk("agent_c") }
  );
  r = await before(
    { toolName: "message", params: { action: "send", target: slackTarget.toLowerCase(), message: "Carol" } },
    { agentId: "agent_c", sessionKey: slackSk("agent_c") }
  );
  assert.equal(r.params.channel, "slack");
  assert.equal(r.params.target, slackTarget, "Slack :channel: lowercased target must be repaired to original case");

  // 14. Read-only llm_input parses [DingTalk Mentioned Bots] all=[agent_c, agent_a] (NO prompt injection!)
  assert.equal(hooks.has("before_prompt_build"), false, "Must NOT register prompt injection hook");
  const llmInput = hooks.get("llm_input");
  const dtCoOrig = "cidCoArrivalMixCase123==";
  const dtCoSk = (aid) => `agent:${aid}:dingtalk-connector:group:${dtCoOrig.toLowerCase()}`;
  const sharedMsgId = "msgDingTalkSharedId999==";

  // Bot 1 (agent_a) & Bot 2 (agent_c) receive stripped text via message_received (co-arrival tentatively orders agent_a -> agent_c)
  await msgRec(
    {
      content: "聊聊今天吃什么并画张图",
      messageId: sharedMsgId,
      sessionKey: dtCoSk("agent_a"),
      metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${dtCoOrig}` },
    },
    { channelId: "dingtalk-connector", conversationId: dtCoOrig, messageId: sharedMsgId, sessionKey: dtCoSk("agent_a") }
  );
  await msgRec(
    {
      content: "聊聊今天吃什么并画张图",
      messageId: sharedMsgId,
      sessionKey: dtCoSk("agent_c"),
      metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${dtCoOrig}` },
    },
    { channelId: "dingtalk-connector", conversationId: dtCoOrig, messageId: sharedMsgId, sessionKey: dtCoSk("agent_c") }
  );

  // Then read-only llm_input sees DingTalk's shuffled [DingTalk Mentioned Bots] all=[agent_c, agent_a]
  // -> overrides tentative co-arrival order to exact [agent_c -> agent_a]!
  await llmInput(
    { prompt: "聊聊今天吃什么并画张图\n\n[DingTalk Mentioned Bots] current=agent_c; all=[agent_c, agent_a]; others=[agent_a]" },
    { agentId: "agent_c", sessionKey: dtCoSk("agent_c") }
  );

  // agent_a (WAIT per all=[agent_c, agent_a]) trying to jump queue with message or tts -> BLOCKED!
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtCoOrig, message: "抢跑" } },
    { agentId: "agent_a", sessionKey: dtCoSk("agent_a") }
  );
  assert.equal(r.block, true, "WAIT agent_a must be blocked per [DingTalk Mentioned Bots] all=[agent_c, agent_a]");

  r = await before(
    { toolName: "tts", params: { text: "抢跑语音" } },
    { agentId: "agent_a", sessionKey: dtCoSk("agent_a") }
  );
  assert.equal(r.block, true, "WAIT agent_a must be blocked from calling tts out of turn");

  // agent_c (FIRST per all=[agent_c, agent_a]) allowed message, blocked from image_generate!
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtCoOrig.toLowerCase(), message: "Carol 先说" } },
    { agentId: "agent_c", sessionKey: dtCoSk("agent_c") }
  );
  assert.equal(r.block, undefined, "FIRST agent_c must be allowed to send message");
  assert.equal(r.params.target, dtCoOrig, "Lowercase target must be repaired to original case");

  r = await before(
    { toolName: "image_generate", params: { prompt: "test" } },
    { agentId: "agent_c", sessionKey: dtCoSk("agent_c") }
  );
  assert.equal(r.block, true, "FIRST agent_c must be blocked from image_generate (imageOwner is agent_a)");

  // 15. DM isolation: while group turn is active on agent_c & agent_a, DM on agent_a must NOT be blocked!
  r = await before(
    { toolName: "image_generate", params: { prompt: "private dm image" } },
    { agentId: "agent_a", sessionKey: "agent:agent_a:feishu:direct:ou_private123" }
  );
  assert.equal(r.block, undefined, "Private DM must NEVER be blocked by an active group turn");

  r = await before(
    { toolName: "message", params: { action: "send", message: "dm reply" } },
    { agentId: "agent_a", sessionKey: "agent:agent_a:main" }
  );
  assert.equal(r.block, undefined, "Main DM session must NEVER be blocked by an active group turn");

  // 16. agent_end on DM or another group must NOT release dtCoOrig's active turn lock!
  // Relay agent_c -> agent_a so agent_a becomes LAST on dtCoOrig
  const relayCtoA = `[GROUPAI_RELAY]\nchannel: dingtalk-connector\ntarget: ${dtCoOrig}\nparticipants: agent_c, agent_a\nqueue: NONE\nuser_msg: test`;
  r = await before(
    { toolName: "sessions_send", toolCallId: "c16", params: { sessionKey: dtCoSk("agent_a"), message: relayCtoA } },
    { agentId: "agent_c", sessionKey: dtCoSk("agent_c") }
  );
  await after({ toolName: "sessions_send", toolCallId: "c16", result: { status: "ok" } }, { agentId: "agent_c" });

  // DM ends for agent_a -> must NOT clear dtCoOrig turn lock!
  await agentEnd({ success: true }, { agentId: "agent_a", sessionKey: "agent:agent_a:main" });
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtCoOrig, message: "agent_c 再次抢话" } },
    { agentId: "agent_c", sessionKey: dtCoSk("agent_c") }
  );
  assert.equal(r.block, true, "DM agent_end must NOT release active group turn lock");

  // 17. Slash commands: /new clears existing group turn lock; /status must NOT create a phantom lock
  await msgRec(
    { content: "/new", messageId: "msgSlashNew", sessionKey: dtCoSk("agent_a"), metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${dtCoOrig}` } },
    { channelId: "dingtalk-connector", conversationId: dtCoOrig, messageId: "msgSlashNew", sessionKey: dtCoSk("agent_a") }
  );
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtCoOrig, message: "after /new" } },
    { agentId: "agent_c", sessionKey: dtCoSk("agent_c") }
  );
  assert.equal(r.block, undefined, "/new slash command must clear stale group turn lock");

  await msgRec(
    { content: "/status", messageId: "msgSlashStatus", sessionKey: dtCoSk("agent_a"), metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${dtCoOrig}` } },
    { channelId: "dingtalk-connector", conversationId: dtCoOrig, messageId: "msgSlashStatus", sessionKey: dtCoSk("agent_a") }
  );
  await msgRec(
    { content: "/status", messageId: "msgSlashStatus", sessionKey: dtCoSk("agent_c"), metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${dtCoOrig}` } },
    { channelId: "dingtalk-connector", conversationId: dtCoOrig, messageId: "msgSlashStatus", sessionKey: dtCoSk("agent_c") }
  );
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtCoOrig, message: "after /status" } },
    { agentId: "agent_c", sessionKey: dtCoSk("agent_c") }
  );
  assert.equal(r.block, undefined, "/status slash command must NOT create a phantom turn lock");

  // 18. ASCII word-boundary protection: "domain" / "remain" must NOT false-match agentId "main"
  const wordMembers = [
    { agentId: "main", accountId: "main", tokens: ["main", "Ammy"] },
    { agentId: "aria", accountId: "aria", tokens: ["aria", "Aria"] },
  ];
  const noFalseHit = extractParticipantsFromText("please check the domain and remain calm @Aria", wordMembers);
  assert.deepEqual(noFalseHit, ["aria"], "Substring 'main' inside 'domain'/'remain' must NOT false-match agentId 'main'");

  // 19. llm_input parses [DingTalk Mentioned Bots] from historyMessages when event.prompt is empty
  await llmInput(
    {
      prompt: "",
      historyMessages: [
        { role: "user", content: [{ type: "text", text: "你好\n\n[DingTalk Mentioned Bots] current=agent_b; all=[agent_b, agent_a]; others=[agent_a]" }] },
      ],
    },
    { agentId: "agent_b", sessionKey: dtCoSk("agent_b") }
  );
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtCoOrig, message: "agent_a 抢跑" } },
    { agentId: "agent_a", sessionKey: dtCoSk("agent_a") }
  );
  assert.equal(r.block, true, "llm_input historyMessages fallback must lock turn [agent_b -> agent_a] and block agent_a");

  // 20. Explicit #并行 bypass marker: clears stale turn lock, skips queue/image locks across both message_received & llm_input,
  //     and STILL auto-repairs lowercased target!
  await msgRec(
    {
      content: "#并行 各自查一下天气并出图",
      messageId: "msgParallel1",
      sessionKey: dtCoSk("agent_a"),
      metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${dtCoOrig}` },
    },
    { channelId: "dingtalk-connector", conversationId: dtCoOrig, messageId: "msgParallel1", sessionKey: dtCoSk("agent_a") }
  );
  await msgRec(
    {
      content: "#并行 各自查一下天气并出图",
      messageId: "msgParallel1",
      sessionKey: dtCoSk("agent_b"),
      metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${dtCoOrig}` },
    },
    { channelId: "dingtalk-connector", conversationId: dtCoOrig, messageId: "msgParallel1", sessionKey: dtCoSk("agent_b") }
  );
  await llmInput(
    { prompt: "#并行 各自查一下天气并出图\n\n[DingTalk Mentioned Bots] current=agent_b; all=[agent_b, agent_a]; others=[agent_a]" },
    { agentId: "agent_b", sessionKey: dtCoSk("agent_b") }
  );

  // Both agent_a and agent_b can freely send messages (with lowercase target auto-repaired!) and generate images concurrently
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtCoOrig.toLowerCase(), message: "Alice 并行回复" } },
    { agentId: "agent_a", sessionKey: dtCoSk("agent_a") }
  );
  assert.equal(r.block, undefined, "agent_a must be allowed in #并行 mode");
  assert.equal(r.params.target, dtCoOrig, "target auto-repair must still work in #并行 mode");

  r = await before(
    { toolName: "image_generate", params: { prompt: "Alice parallel img" } },
    { agentId: "agent_a", sessionKey: dtCoSk("agent_a") }
  );
  assert.equal(r.block, undefined, "agent_a must be allowed to generate image in #并行 mode");

  r = await before(
    { toolName: "image_generate", params: { prompt: "Bob parallel img" } },
    { agentId: "agent_b", sessionKey: dtCoSk("agent_b") }
  );
  assert.equal(r.block, undefined, "agent_b must be allowed to generate image in #并行 mode");

  // 21. #PARALLEL (case-insensitive) & 【并行】 work identically
  await llmInput(
    { prompt: "【并行】各画一张\n\n[DingTalk Mentioned Bots] current=agent_a; all=[agent_a, agent_c]; others=[agent_c]" },
    { agentId: "agent_a", sessionKey: dtCoSk("agent_a") }
  );
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtCoOrig, message: "Carol 并行回复" } },
    { agentId: "agent_c", sessionKey: dtCoSk("agent_c") }
  );
  assert.equal(r.block, undefined, "【并行】 marker must bypass queue lock");

  // 22. Synchronous sessions_send handoff:
  //     Order [agent_b -> agent_a]. agent_a jumps queue -> blocked; agent_b relays to agent_a;
  //     BEFORE agent_b's after_tool_call fires, agent_a executes message + image_generate (MUST succeed!)
  //     and finishes via agent_end; when agent_b's after_tool_call later resolves ok, it must NOT resurrect a zombie lock!
  const syncOrig = "cidSyncHandoff999==";
  const syncSk = (aid) => `agent:${aid}:dingtalk-connector:group:${syncOrig.toLowerCase()}`;
  await msgRec(
    {
      content: "@Bob @Alice 同步接力测试",
      messageId: "msgSync1",
      sessionKey: syncSk("agent_b"),
      metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${syncOrig}` },
    },
    { channelId: "dingtalk-connector", conversationId: syncOrig, messageId: "msgSync1", sessionKey: syncSk("agent_b") }
  );
  // agent_a jumps queue -> blocked
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: syncOrig, message: "agent_a 抢跑" } },
    { agentId: "agent_a", sessionKey: syncSk("agent_a") }
  );
  assert.equal(r.block, true, "Out-of-turn agent_a must be blocked before relay");

  // agent_b starts synchronous sessions_send to agent_a (before_tool_call only; after_tool_call has NOT fired yet!)
  const syncRelay = `[GROUPAI_RELAY]\nchannel: dingtalk-connector\ntarget: ${syncOrig}\nparticipants: agent_b, agent_a\nqueue: NONE\nuser_msg: 同步接力测试`;
  r = await before(
    { toolName: "sessions_send", toolCallId: "sync1", params: { sessionKey: syncSk("agent_a"), message: syncRelay } },
    { agentId: "agent_b", sessionKey: syncSk("agent_b") }
  );
  assert.equal(r.block, undefined, "agent_b relay to agent_a must be allowed");

  // While agent_b is STILL blocked inside sessions_send, agent_a runs and calls message + image_generate -> MUST SUCCEED!
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: syncOrig, message: "Alice 正式发言" } },
    { agentId: "agent_a", sessionKey: syncSk("agent_a") }
  );
  assert.equal(r.block, undefined, "agent_a must be allowed to call message during synchronous sessions_send handoff");
  r = await before(
    { toolName: "image_generate", params: { prompt: "Alice LAST image" } },
    { agentId: "agent_a", sessionKey: syncSk("agent_a") }
  );
  assert.equal(r.block, undefined, "agent_a (LAST) must be allowed to call image_generate during synchronous handoff");

  // agent_a finishes its turn (releases lock)
  await agentEnd({ success: true }, { agentId: "agent_a", sessionKey: syncSk("agent_a") });
  // NOW agent_b's sessions_send finally returns -> after_tool_call fires; must NOT resurrect turn lock!
  await after({ toolName: "sessions_send", toolCallId: "sync1", result: { status: "ok" } }, { agentId: "agent_b" });
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: syncOrig, message: "新消息" } },
    { agentId: "agent_b", sessionKey: syncSk("agent_b") }
  );
  assert.equal(r.block, undefined, "after_tool_call must NOT resurrect a released turn lock");

  // 23. Failed sessions_send rolls back activeAgent to fromAgent and promotes imageOwner when queue is empty
  const failOrig = "cidFailRollback888==";
  const failSk = (aid) => `agent:${aid}:dingtalk-connector:group:${failOrig.toLowerCase()}`;
  await msgRec(
    {
      content: "@Bob @Alice 失败回滚测试",
      messageId: "msgFail1",
      sessionKey: failSk("agent_b"),
      metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${failOrig}` },
    },
    { channelId: "dingtalk-connector", conversationId: failOrig, messageId: "msgFail1", sessionKey: failSk("agent_b") }
  );
  const failRelay = `[GROUPAI_RELAY]\nchannel: dingtalk-connector\ntarget: ${failOrig}\nparticipants: agent_b, agent_a\nqueue: NONE\nuser_msg: 失败回滚测试`;
  r = await before(
    { toolName: "sessions_send", toolCallId: "fail1", params: { sessionKey: failSk("agent_a"), message: failRelay } },
    { agentId: "agent_b", sessionKey: failSk("agent_b") }
  );
  assert.equal(r.block, undefined);
  await after({ toolName: "sessions_send", toolCallId: "fail1", result: { status: "failed" } }, { agentId: "agent_b" });
  // Rolled back -> agent_b is active again AND promoted to imageOwner!
  r = await before(
    { toolName: "image_generate", params: { prompt: "Bob fallback image" } },
    { agentId: "agent_b", sessionKey: failSk("agent_b") }
  );
  assert.equal(r.block, undefined, "Failed relay with empty queue must roll back and promote fromAgent to imageOwner");
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: failOrig, message: "agent_a 仍不可抢话" } },
    { agentId: "agent_a", sessionKey: failSk("agent_a") }
  );
  assert.equal(r.block, true, "After failed relay rollback, agent_a must be blocked again");

  // 24. DingTalk single @agent_a + body mentions Bob (stripped @ in message_received + all=[agent_a] in llm_input)
  //     Must lock [agent_a -> agent_b] (NOT reversed agent_b -> agent_a!), allowing agent_a to speak & relay to agent_b.
  const dtSingleBodyOrig = "cidSingleMentionBody111==";
  const dtSingleBodySk = (aid) => `agent:${aid}:dingtalk-connector:group:${dtSingleBodyOrig.toLowerCase()}`;
  await msgRec(
    {
      content: "刚才 Bob 真配合",
      messageId: "msgDtSingleBody1",
      sessionKey: dtSingleBodySk("agent_a"),
      metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${dtSingleBodyOrig}` },
    },
    { channelId: "dingtalk-connector", conversationId: dtSingleBodyOrig, messageId: "msgDtSingleBody1", sessionKey: dtSingleBodySk("agent_a") }
  );
  await llmInput(
    {
      prompt:
        "刚才 Bob 真配合\n\n" +
        "[DingTalk Bot Context] Current bot clientId: ding123. Always pass --client-id ding123.\n\n" +
        "[DingTalk Mentioned Bots] current=agent_a; all=[agent_a]; others=[]",
    },
    { agentId: "agent_a", sessionKey: dtSingleBodySk("agent_a") }
  );
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtSingleBodyOrig, message: "Alice 先回" } },
    { agentId: "agent_a", sessionKey: dtSingleBodySk("agent_a") }
  );
  assert.equal(r.block, undefined, "Single-@ agent_a + body Bob must allow agent_a (FIRST) to send message");
  r = await before(
    { toolName: "image_generate", params: { prompt: "Alice img" } },
    { agentId: "agent_a", sessionKey: dtSingleBodySk("agent_a") }
  );
  assert.equal(r.block, true, "Single-@ agent_a + body Bob must block agent_a from image_generate (agent_b is LAST)");
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtSingleBodyOrig, message: "Bob 抢跑" } },
    { agentId: "agent_b", sessionKey: dtSingleBodySk("agent_b") }
  );
  assert.equal(r.block, true, "Body-mentioned agent_b must wait for agent_a relay");

  // 25. DingTalk multi-@ (all=[agent_b, agent_a]) + body mentions Carol -> [agent_b -> agent_a -> agent_c]
  const dtMultiBodyOrig = "cidMultiMentionBody222==";
  const dtMultiBodySk = (aid) => `agent:${aid}:dingtalk-connector:group:${dtMultiBodyOrig.toLowerCase()}`;
  await llmInput(
    {
      prompt:
        "刚才 Carol 真配合\n\n" +
        "[DingTalk Mentioned Bots] current=agent_b; all=[agent_b, agent_a]; others=[agent_a]",
    },
    { agentId: "agent_b", sessionKey: dtMultiBodySk("agent_b") }
  );
  r = await before(
    { toolName: "message", params: { action: "send", channel: "dingtalk-connector", target: dtMultiBodyOrig, message: "Bob 先说" } },
    { agentId: "agent_b", sessionKey: dtMultiBodySk("agent_b") }
  );
  assert.equal(r.block, undefined, "agent_b (FIRST in all=[agent_b, agent_a]) must be allowed");
  r = await before(
    { toolName: "image_generate", params: { prompt: "Alice img" } },
    { agentId: "agent_a", sessionKey: dtMultiBodySk("agent_a") }
  );
  assert.equal(r.block, true, "agent_a must be blocked from image_generate when body-mentioned agent_c is LAST");

  // 26. Non-DingTalk channels: inline @ AFTER body mention & ordered event.mentions ALWAYS precede body-only mentions
  const feishuOrderOrig = "oc_OrderTierTest333";
  const feishuOrderSk = (aid) => `agent:${aid}:feishu:group:${feishuOrderOrig.toLowerCase()}`;
  await msgRec(
    {
      channel: "feishu",
      target: feishuOrderOrig,
      isGroup: true,
      text: "刚才 Bob 真配合 @Alice",
    },
    { agentId: "agent_a", sessionKey: feishuOrderSk("agent_a") }
  );
  r = await before(
    { toolName: "message", params: { action: "send", channel: "feishu", target: feishuOrderOrig, message: "Alice 先说" } },
    { agentId: "agent_a", sessionKey: feishuOrderSk("agent_a") }
  );
  assert.equal(r.block, undefined, "Trailing @Alice must precede earlier plain-text Bob -> agent_a is FIRST");
  r = await before(
    { toolName: "message", params: { action: "send", channel: "feishu", target: feishuOrderOrig, message: "Bob 抢跑" } },
    { agentId: "agent_b", sessionKey: feishuOrderSk("agent_b") }
  );
  assert.equal(r.block, true, "Earlier plain-text Bob must be placed after trailing @Alice");

  const metaMembers = [
    { agentId: "agent_a", accountId: "agent_a", tokens: ["agent_a", "Alice"] },
    { agentId: "agent_b", accountId: "agent_b", tokens: ["agent_b", "Bob"] },
    { agentId: "agent_c", accountId: "agent_c", tokens: ["agent_c", "Carol"] },
  ];
  assert.deepEqual(
    extractParticipantsFromText("顺便叫上 Bob 一起", metaMembers, ["agent_c", "agent_a"]),
    ["agent_c", "agent_a", "agent_b"],
    "Ordered explicitMentions must preserve order and precede body-only mentions"
  );

  // 27. dingai account name format `accId(name)` in [DingTalk Mentioned Bots]
  assert.deepEqual(
    extractParticipantsFromText(
      "一起聊聊\n\n[DingTalk Mentioned Bots] current=agent_c(Carol); all=[agent_c(Carol), agent_a(Alice)]; others=[agent_a(Alice)]",
      metaMembers
    ),
    ["agent_c", "agent_a"],
    "Directive items formatted as accId(name) must resolve cleanly to member agentIds"
  );

  // 28. Pure single-@ message with NO other member in body must NOT create a turn lock
  const dtPureSingleOrig = "cidPureSingle444==";
  const dtPureSingleSk = (aid) => `agent:${aid}:dingtalk-connector:group:${dtPureSingleOrig.toLowerCase()}`;
  await msgRec(
    {
      content: "在做什么呢",
      messageId: "msgPureSingle1",
      sessionKey: dtPureSingleSk("agent_a"),
      metadata: { originatingChannel: "dingtalk-connector", originatingTo: `group:${dtPureSingleOrig}` },
    },
    { channelId: "dingtalk-connector", conversationId: dtPureSingleOrig, messageId: "msgPureSingle1", sessionKey: dtPureSingleSk("agent_a") }
  );
  await llmInput(
    {
      prompt:
        "在做什么呢\n\n" +
        "[DingTalk Bot Context] Current bot clientId: ding123.\n\n" +
        "[DingTalk Mentioned Bots] current=agent_a; all=[agent_a]; others=[]",
    },
    { agentId: "agent_a", sessionKey: dtPureSingleSk("agent_a") }
  );
  r = await before(
    { toolName: "image_generate", params: { prompt: "solo image" } },
    { agentId: "agent_a", sessionKey: dtPureSingleSk("agent_a") }
  );
  assert.equal(r.block, undefined, "Pure single-@ message must not lock image_generate");

  console.log("ALL 28 GROUPAI-GUARD PLUGIN TESTS PASSED!");
} finally {
  fs.rmSync(tmpDir, { recursive: true, force: true });
}
