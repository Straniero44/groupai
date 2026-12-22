import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const DEFAULT_CONFIG = {
  sharedDir: "~/shared",
  autoFixTarget: true,
  strictTargetWhenUnknown: true,
  enforceQueueAndImageOwner: true,
  enforceGroupSessionKey: true,
  turnTtlSec: 600,
  parallelKeywords: ["#并行", "【并行】", "#parallel"],
  imageToolNames: ["image_generate", "generate_image", "text_to_image", "imagen", "draw_image"],
};

function expandHome(p) {
  if (!p || typeof p !== "string") return path.join(os.homedir(), "shared");
  if (p === "~") return os.homedir();
  if (p.startsWith("~/") || p.startsWith("~\\")) {
    return path.join(os.homedir(), p.slice(2));
  }
  return p;
}

function readPluginConfig(api) {
  const raw =
    (api && (api.pluginConfig || api.config?.plugins?.entries?.["groupai-guard"]?.config)) || {};
  return {
    ...DEFAULT_CONFIG,
    ...raw,
    parallelKeywords: Array.isArray(raw.parallelKeywords)
      ? raw.parallelKeywords.map((s) => String(s).trim()).filter(Boolean)
      : DEFAULT_CONFIG.parallelKeywords,
    imageToolNames: Array.isArray(raw.imageToolNames) && raw.imageToolNames.length > 0
      ? raw.imageToolNames.map((s) => String(s).trim().toLowerCase()).filter(Boolean)
      : DEFAULT_CONFIG.imageToolNames,
  };
}

export function hasParallelBypassKeyword(text, keywords) {
  if (!text || typeof text !== "string" || !Array.isArray(keywords) || keywords.length === 0) {
    return false;
  }
  const low = text.toLowerCase();
  return keywords.some((kw) => {
    const k = String(kw || "").trim().toLowerCase();
    return Boolean(k) && low.includes(k);
  });
}

const GROUP_SESSION_KINDS = new Set(["group", "channel", "room"]);

/**
 * Parse agent:<agentId>:<channel>:(group|channel|room):<target> (also handles topic/thread suffixes).
 */
export function parseGroupSessionKey(sessionKey) {
  if (!sessionKey || typeof sessionKey !== "string") return null;
  const parts = sessionKey.trim().split(":");
  // Expected: ["agent", agentId, channel, "group"|"channel"|"room", target, ...]
  if (parts.length < 5 || parts[0] !== "agent") return null;
  let kindIdx = -1;
  for (let i = 3; i < parts.length - 1; i++) {
    if (GROUP_SESSION_KINDS.has(parts[i].toLowerCase())) {
      kindIdx = i;
      break;
    }
  }
  if (kindIdx < 3 || kindIdx + 1 >= parts.length) return null;
  const agentId = parts[1];
  const channel = parts[kindIdx - 1];
  const kind = parts[kindIdx].toLowerCase();
  const target = parts.slice(kindIdx + 1).join(":");
  if (!agentId || !channel || !target) return null;
  return { agentId, channel, kind, target, groupKey: `${channel.toLowerCase()}:${target.toLowerCase()}` };
}

function hasUppercase(s) {
  return /[A-Z]/.test(String(s || ""));
}

function hasAsciiLetters(s) {
  return /[a-zA-Z]/.test(String(s || ""));
}

/**
 * Normalize an inbound target candidate from OpenClaw channel metadata.
 * Strips wrapper prefixes like "group:", "chat:", "channel:", "room:", "<channel>:group:"
 * when the unwrapped ID matches the sessionKey's group target (or looks like a standard wrapper).
 */
export function normalizeInboundTarget(raw, channel, parsedSkTarget) {
  let val = String(raw || "").trim();
  if (!val) return "";
  const skLow = String(parsedSkTarget || "").trim().toLowerCase();

  // Try stripping optional "<channel>:" then "(group|chat|channel|room):"
  const ch = String(channel || "").trim();
  const stripOnce = (s) => {
    let cur = s;
    if (ch && cur.toLowerCase().startsWith(ch.toLowerCase() + ":")) {
      cur = cur.slice(ch.length + 1);
    }
    const m = cur.match(/^(?:group|chat|channel|room):(.+)$/i);
    return m ? m[1].trim() : cur;
  };

  const unwrapped = stripOnce(val);
  if (skLow) {
    if (val.toLowerCase() === skLow) return val;
    if (unwrapped.toLowerCase() === skLow) return unwrapped;
  }
  // Even without sessionKey, unwrap obvious "group:"/"chat:"/"channel:"/"room:" wrappers
  if (unwrapped && unwrapped !== val) return unwrapped;
  return val;
}

/**
 * Parse ~/shared/member.md collaborative agent table.
 * Returns [{ agentId, accountId, tokens: [...aliases/ids] }] in table order.
 */
export function parseMembersMarkdown(mdText) {
  const members = [];
  if (!mdText || typeof mdText !== "string") return members;
  const lines = mdText.split(/\r?\n/);
  let inAgentSection = false;

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (/^##\s+/.test(line)) {
      inAgentSection = /协作\s*Agent|Agent\s*列表|Members/i.test(line);
      continue;
    }
    if (!inAgentSection || !line.startsWith("|")) continue;
    const cells = line
      .slice(1, line.endsWith("|") ? -1 : undefined)
      .split("|")
      .map((c) => c.trim());
    if (cells.length < 3) continue;
    // Skip header & separator rows
    if (/^-+$/.test(cells[0].replace(/[:\s]/g, ""))) continue;
    if (/agentId|OpenClaw/i.test(cells[0])) continue;

    const cleanCell = (s) =>
      (s || "")
        .replace(/`/g, "")
        .replace(/^\[可选\]$/i, "")
        .trim();

    const agentId = cleanCell(cells[0]);
    if (!agentId) continue;
    const accountId = cleanCell(cells[1]) || agentId;
    const aliasCell = cleanCell(cells[2]);
    const botIdCell = cleanCell(cells[4] || "");

    const tokens = new Set([agentId]);
    if (accountId) tokens.add(accountId);
    for (const part of aliasCell.split(/[/,，、\s]+/)) {
      const t = part.trim();
      if (t && t.length >= 1) tokens.add(t);
    }
    for (const part of botIdCell.split(/[/,，、\s]+/)) {
      const t = part.trim();
      if (t && t.length >= 2) tokens.add(t);
    }

    members.push({
      agentId,
      accountId,
      tokens: Array.from(tokens).filter(Boolean),
    });
  }
  return members;
}

/**
 * Strip injected channel directive lines (e.g. [DingTalk Bot Context], [DingTalk Mentioned Bots])
 * before scanning plain body text for body-only member mentions.
 */
function stripInjectedDirectiveLines(text) {
  return String(text || "").replace(
    /^\[[^\]]*(?:Mentioned\s+Bots|Bot\s+Context)\][^\n]*$/gim,
    ""
  );
}

/**
 * Parse structured mention directive like:
 *   [DingTalk Mentioned Bots] current=aria; all=[aria, main]; others=[main]
 *   [DingTalk Mentioned Bots] current=aria(艾莉亚); all=[aria(艾莉亚), main(安米)]; others=[main(安米)]
 * Preserves the exact order inside `all=[...]`.
 */
export function extractMentionedBotsDirective(text, members) {
  if (!text || typeof text !== "string" || !Array.isArray(members) || members.length === 0) return [];
  const matches = [...text.matchAll(/\[[^\]]*Mentioned\s+Bots\][^\n]*?\ball\s*=\s*\[([^\]]+)\]/gi)];
  if (matches.length === 0) return [];
  // Use the last directive in prompt if multiple appear in history
  const rawList = matches[matches.length - 1][1];
  const rawItems = rawList
    .split(/[,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);

  const resolved = [];
  const seen = new Set();
  for (const item of rawItems) {
    const low = item.toLowerCase();
    const baseLow = item.replace(/\([^)]*\)\s*$/, "").trim().toLowerCase();
    const candidates = baseLow && baseLow !== low ? [low, baseLow] : [low];
    const matched = members.find((m) =>
      candidates.some(
        (c) =>
          m.agentId.toLowerCase() === c ||
          m.accountId.toLowerCase() === c ||
          m.tokens.some((t) => t.toLowerCase() === c)
      )
    );
    if (matched && !seen.has(matched.agentId)) {
      seen.add(matched.agentId);
      resolved.push(matched.agentId);
    }
  }
  return resolved;
}

function escapeRegex(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function findAtTokenPosition(bodyLow, tokenLow) {
  if (!bodyLow || !tokenLow) return Infinity;
  if (/^[a-z0-9_-]+$/i.test(tokenLow)) {
    const rx = new RegExp(`@${escapeRegex(tokenLow)}(?![a-z0-9_-])`, "i");
    const m = rx.exec(bodyLow);
    return m ? m.index : Infinity;
  }
  const atPos = bodyLow.indexOf("@" + tokenLow);
  return atPos >= 0 ? atPos : Infinity;
}

function findPlainTokenPosition(bodyLow, tokenLow) {
  if (!bodyLow || !tokenLow) return Infinity;
  // For pure ASCII identifier tokens (like "main", "alice", "aria"), require non-alphanumeric boundaries
  // so words like "domain" or "remain" never false-match agentId "main".
  if (/^[a-z0-9_-]+$/i.test(tokenLow)) {
    const rx = new RegExp(`(?<![a-z0-9_-])${escapeRegex(tokenLow)}(?![a-z0-9_-])`, "i");
    const m = rx.exec(bodyLow);
    return m ? m.index : Infinity;
  }
  const plainPos = bodyLow.indexOf(tokenLow);
  return plainPos >= 0 ? plainPos : Infinity;
}

/**
 * Deterministic 2-tier participant extraction matching SKILL.md §1.2 across all channels:
 * - Tier 0 (`mentioned`): platform @ directive (`all=[...]`) > ordered `explicitMentions` > inline `@token` left-to-right
 * - Tier 1 (`bodyOnly`): remaining members mentioned in plain body text left-to-right (always after all @-mentioned bots)
 */
export function extractParticipantTiers(text, members, explicitMentions = []) {
  if (!Array.isArray(members) || members.length === 0) {
    return { mentioned: [], bodyOnly: [], all: [] };
  }

  const mentioned = [];
  const mentionedSet = new Set();
  const addMentioned = (agentId) => {
    if (agentId && !mentionedSet.has(agentId)) {
      mentionedSet.add(agentId);
      mentioned.push(agentId);
    }
  };

  // 1. Structured platform mention directive (e.g. [DingTalk Mentioned Bots] ... all=[aria, main])
  for (const aid of extractMentionedBotsDirective(text, members)) {
    addMentioned(aid);
  }

  // 2. Ordered platform metadata mentions (e.g. Feishu / Slack / Discord event.mentions)
  if (Array.isArray(explicitMentions)) {
    for (const entry of explicitMentions) {
      const cands =
        typeof entry === "string"
          ? [entry]
          : [entry?.agentId, entry?.accountId, entry?.id, entry?.name].filter(Boolean);
      for (const raw of cands) {
        const low = String(raw).trim().toLowerCase();
        if (!low) continue;
        const matched = members.find(
          (m) =>
            m.agentId.toLowerCase() === low ||
            m.accountId.toLowerCase() === low ||
            m.tokens.some((t) => t.toLowerCase() === low)
        );
        if (matched) {
          addMentioned(matched.agentId);
          break;
        }
      }
    }
  }

  // Strip injected directive/context lines before scanning user body text
  const cleanBodyLow = stripInjectedDirectiveLines(text).toLowerCase();

  // 3. Inline @token mentions in body text (left-to-right)
  const atHits = [];
  for (let idx = 0; idx < members.length; idx++) {
    const mem = members[idx];
    if (mentionedSet.has(mem.agentId)) continue;
    let firstAtPos = Infinity;
    for (const tok of mem.tokens) {
      const pos = findAtTokenPosition(cleanBodyLow, tok.toLowerCase());
      if (pos < firstAtPos) firstAtPos = pos;
    }
    if (firstAtPos < Infinity) {
      atHits.push({ agentId: mem.agentId, firstPos: firstAtPos, tableIdx: idx });
    }
  }
  atHits.sort((a, b) => a.firstPos - b.firstPos || a.tableIdx - b.tableIdx);
  for (const h of atHits) {
    addMentioned(h.agentId);
  }

  // 4. Body-only plain text mentions (always after all @-mentioned bots, left-to-right)
  const bodyHits = [];
  for (let idx = 0; idx < members.length; idx++) {
    const mem = members[idx];
    if (mentionedSet.has(mem.agentId)) continue;
    let firstPlainPos = Infinity;
    for (const tok of mem.tokens) {
      const pos = findPlainTokenPosition(cleanBodyLow, tok.toLowerCase());
      if (pos < firstPlainPos) firstPlainPos = pos;
    }
    if (firstPlainPos < Infinity) {
      bodyHits.push({ agentId: mem.agentId, firstPos: firstPlainPos, tableIdx: idx });
    }
  }
  bodyHits.sort((a, b) => a.firstPos - b.firstPos || a.tableIdx - b.tableIdx);
  const bodyOnly = bodyHits.map((h) => h.agentId);

  return {
    mentioned,
    bodyOnly,
    all: [...mentioned, ...bodyOnly],
  };
}

/**
 * Deterministic participant extraction matching SKILL.md §1.2.
 */
export function extractParticipantsFromText(text, members, explicitMentions = []) {
  return extractParticipantTiers(text, members, explicitMentions).all;
}

/**
 * Parse [GROUPAI_RELAY] structured header fields.
 */
export function parseRelayMessage(msgText) {
  if (!msgText || typeof msgText !== "string") return null;
  const trimmed = msgText.trim();
  if (!trimmed.startsWith("[GROUPAI_RELAY]")) return null;

  const getField = (key) => {
    const rx = new RegExp(`^${key}\\s*:\\s*(.+)$`, "im");
    const m = trimmed.match(rx);
    return m ? m[1].trim() : "";
  };

  const splitList = (raw) => {
    if (!raw || /^NONE$/i.test(raw)) return [];
    return raw
      .split(/[,，]+/)
      .map((s) => s.trim())
      .filter((s) => s && !/^NONE$/i.test(s));
  };

  return {
    channel: getField("channel"),
    target: getField("target"),
    participants: splitList(getField("participants")),
    queue: splitList(getField("queue")),
  };
}

function makeGroupKey(channel, target) {
  if (!channel || !target) return "";
  return `${String(channel).trim().toLowerCase()}:${String(target).trim().toLowerCase()}`;
}

export default function register(api) {
  const cfg = readPluginConfig(api);
  const sharedDir = expandHome(cfg.sharedDir);
  const memberFilePath = path.join(sharedDir, "member.md");
  const stateFilePath = path.join(sharedDir, ".groupai_guard_state.json");
  const imageToolSet = new Set(cfg.imageToolNames);

  const log = {
    info: (m) => api?.logger?.info?.(`[groupai-guard] ${m}`),
    warn: (m) => api?.logger?.warn?.(`[groupai-guard] ${m}`),
  };

  let cachedMembers = [];
  let cachedMemberMtime = 0;

  function loadMembers() {
    try {
      const stat = fs.statSync(memberFilePath);
      if (stat.mtimeMs !== cachedMemberMtime) {
        cachedMembers = parseMembersMarkdown(fs.readFileSync(memberFilePath, "utf8"));
        cachedMemberMtime = stat.mtimeMs;
      }
    } catch {
      // member.md not created yet -> degrade gracefully
    }
    return cachedMembers;
  }

  function resolveAgentId(token, members) {
    const low = String(token || "").trim().toLowerCase();
    if (!low) return "";
    for (const m of members) {
      if (m.agentId.toLowerCase() === low || m.accountId.toLowerCase() === low) return m.agentId;
      if (m.tokens.some((t) => t.toLowerCase() === low)) return m.agentId;
    }
    return String(token || "").trim();
  }

  function loadState() {
    const empty = { originalTargets: {}, turns: {}, inboundBatches: {} };
    try {
      if (!fs.existsSync(stateFilePath)) return empty;
      const parsed = JSON.parse(fs.readFileSync(stateFilePath, "utf8"));
      const now = Date.now();
      const ttlMs = Math.max(60, Number(cfg.turnTtlSec) || 600) * 1000;
      const turns = {};
      for (const [k, t] of Object.entries(parsed.turns || {})) {
        if (t && now - (t.updatedAt || t.startedAt || 0) <= ttlMs) {
          turns[k] = t;
        }
      }
      const inboundBatches = {};
      for (const [k, b] of Object.entries(parsed.inboundBatches || {})) {
        if (b && now - (b.startedAt || 0) <= 60_000) {
          inboundBatches[k] = b;
        }
      }
      return {
        originalTargets: parsed.originalTargets && typeof parsed.originalTargets === "object"
          ? parsed.originalTargets
          : {},
        turns,
        inboundBatches,
      };
    } catch {
      return empty;
    }
  }

  function saveState(state) {
    try {
      fs.mkdirSync(sharedDir, { recursive: true });
      const tmp = `${stateFilePath}.${process.pid}.${Math.random().toString(36).slice(2, 8)}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(state, null, 2), "utf8");
      fs.renameSync(tmp, stateFilePath);
    } catch (err) {
      log.warn(`Failed to persist state: ${err?.message || err}`);
    }
  }

  // Track pending sessions_send calls by toolCallId/runId so after_tool_call can advance turn state accurately
  const pendingRelays = new Map();

  function rememberOriginalTarget(state, channel, target) {
    if (!channel || !target) return false;
    const ch = String(channel).trim();
    const tgt = String(target).trim();
    if (!ch || !tgt) return false;
    const gk = makeGroupKey(ch, tgt);
    const existing = state.originalTargets[gk];
    // Never downgrade a mixed-case target to an all-lowercase one
    if (existing && hasUppercase(existing.target) && !hasUppercase(tgt)) {
      return false;
    }
    if (!existing || (!hasUppercase(existing.target) && hasUppercase(tgt)) || existing.target === tgt) {
      state.originalTargets[gk] = { channel: ch, target: tgt, updatedAt: Date.now() };
      return true;
    }
    return false;
  }

  function isDirectOrMainSessionKey(sessionKey) {
    if (!sessionKey || typeof sessionKey !== "string") return false;
    const sk = sessionKey.trim().toLowerCase();
    return /:main$/.test(sk) || sk.includes(":direct:") || sk.includes(":dm:");
  }

  function findActiveTurnForContext(state, ctx, explicitChannel, explicitTarget) {
    const gkFromExplicit = makeGroupKey(explicitChannel, explicitTarget);
    if (gkFromExplicit) {
      return state.turns[gkFromExplicit]
        ? { groupKey: gkFromExplicit, turn: state.turns[gkFromExplicit] }
        : null;
    }
    const parsedSk = parseGroupSessionKey(ctx?.sessionKey);
    if (parsedSk) {
      return state.turns[parsedSk.groupKey]
        ? { groupKey: parsedSk.groupKey, turn: state.turns[parsedSk.groupKey] }
        : null;
    }
    // Never leak a group turn lock into a private DM or :main session
    if (isDirectOrMainSessionKey(ctx?.sessionKey)) {
      return null;
    }
    // Fallback only when no sessionKey or group identity is available
    const aid = String(ctx?.agentId || "").trim();
    if (aid) {
      const matching = Object.entries(state.turns).filter(
        ([, t]) => t.activeAgent === aid || (Array.isArray(t.participants) && t.participants.includes(aid))
      );
      if (matching.length === 1) {
        return { groupKey: matching[0][0], turn: matching[0][1] };
      }
      const activeOnly = matching.filter(([, t]) => t.activeAgent === aid);
      if (activeOnly.length === 1) {
        return { groupKey: activeOnly[0][0], turn: activeOnly[0][1] };
      }
    }
    return null;
  }

  function resolveCanonicalTarget(state, ctx, paramChannel, paramTarget, activeTurnEntry) {
    const parsedSk = parseGroupSessionKey(ctx?.sessionKey);
    const ch = String(
      paramChannel ||
      activeTurnEntry?.turn?.channel ||
      ctx?.channelId ||
      parsedSk?.channel ||
      ctx?.requester?.channel ||
      ""
    ).trim();

    // 1. Exact original-case from active turn
    if (activeTurnEntry?.turn?.target) {
      const t = activeTurnEntry.turn.target;
      if (!paramTarget || paramTarget.toLowerCase() === t.toLowerCase()) {
        // Never downgrade a mixed-case paramTarget if turn.target somehow lacked uppercase
        if (paramTarget && hasUppercase(paramTarget) && !hasUppercase(t)) {
          return { channel: ch || activeTurnEntry.turn.channel, target: paramTarget, verified: true };
        }
        return { channel: ch || activeTurnEntry.turn.channel, target: t, verified: true };
      }
    }

    // 2. Exact original-case from cached originalTargets
    const probeTarget = String(paramTarget || parsedSk?.target || "").trim();
    if (ch && probeTarget) {
      const gk = makeGroupKey(ch, probeTarget);
      const orig = state.originalTargets[gk];
      if (orig?.target) {
        if (paramTarget && hasUppercase(paramTarget) && !hasUppercase(orig.target)) {
          return { channel: orig.channel || ch, target: paramTarget, verified: true };
        }
        return {
          channel: orig.channel || ch,
          target: orig.target,
          verified: true,
        };
      }
    }

    // 3. If caller supplied a mixed-case target, treat it as verified original-case (never downgrade to sessionKey)
    if (ch && paramTarget && hasUppercase(paramTarget)) {
      return { channel: ch, target: paramTarget, verified: true };
    }

    // 4. Fallback to sessionKey target (if group/channel/room session)
    // Purely numeric IDs (e.g. Telegram -100...) have no case ambiguity -> verified=true;
    // alphabetic all-lowercase sessionKey IDs (e.g. DingTalk cid.../Feishu oc_...) are unverified.
    if (parsedSk?.target) {
      const gk = parsedSk.groupKey;
      const orig = state.originalTargets[gk];
      if (orig?.target) {
        return {
          channel: orig.channel || ch || parsedSk.channel,
          target: orig.target,
          verified: true,
        };
      }
      return {
        channel: ch || parsedSk.channel,
        target: parsedSk.target,
        verified: !hasAsciiLetters(parsedSk.target),
      };
    }

    return ch && probeTarget ? { channel: ch, target: probeTarget, verified: !hasAsciiLetters(probeTarget) || hasUppercase(probeTarget) } : null;
  }

  // ==================== Hook 1: message_received ====================
  api.on("message_received", async (event, ctx) => {
    try {
      const sessionKey = String(ctx?.sessionKey || event?.sessionKey || "").trim();
      const parsedSk = parseGroupSessionKey(sessionKey);
      const meta = event?.metadata && typeof event.metadata === "object" ? event.metadata : {};

      const channel = String(
        ctx?.channelId ||
        meta.originatingChannel ||
        meta.provider ||
        event?.channel ||
        ctx?.requester?.channel ||
        parsedSk?.channel ||
        ""
      ).trim();

      // Collect inbound target candidates across OpenClaw 2026.x canonical fields & legacy/custom fields
      const rawCandidates = [
        ctx?.conversationId,
        meta.originatingTo,
        meta.to,
        meta.groupId,
        event?.target,
        event?.chatId,
        event?.conversationId,
        event?.groupId,
        event?.to,
        event?.from,
      ]
        .map((c) => normalizeInboundTarget(c, channel, parsedSk?.target))
        .filter(Boolean);

      // Prefer a candidate matching parsedSk.target case-insensitively (especially mixed-case),
      // otherwise prefer the first mixed-case candidate, else the first non-empty candidate.
      let target = "";
      if (parsedSk?.target) {
        const skLow = parsedSk.target.toLowerCase();
        const matchingSk = rawCandidates.filter((c) => c.toLowerCase() === skLow);
        target = matchingSk.find((c) => hasUppercase(c)) || matchingSk[0] || "";
      }
      if (!target) {
        target = rawCandidates.find((c) => hasUppercase(c)) || rawCandidates[0] || "";
      }

      const text = String(event?.text || event?.content || event?.message || event?.body || "");

      const state = loadState();
      let dirty = false;

      if (channel && target) {
        if (rememberOriginalTarget(state, channel, target)) dirty = true;
      }

      // Skip A2A relay messages here (handled via sessions_send hooks)
      const trimmedText = text.trim();
      if (trimmedText.startsWith("[GROUPAI_RELAY]")) {
        const relay = parseRelayMessage(trimmedText);
        if (relay?.channel && relay?.target) {
          if (rememberOriginalTarget(state, relay.channel, relay.target)) dirty = true;
        }
        if (dirty) saveState(state);
        return;
      }

      // Skip slash commands (e.g. /new, /reset, /status, /compact) so they never create phantom turn locks;
      // on /new or /reset, actively clear any stale turn lock on this group.
      if (/^\/[a-z0-9_-]+(?:\s|$)/i.test(trimmedText)) {
        if (/^\/(new|reset)(?:\s|$)/i.test(trimmedText)) {
          const gkToClear = parsedSk?.groupKey || makeGroupKey(channel, target);
          if (gkToClear && state.turns[gkToClear]) {
            delete state.turns[gkToClear];
            log.info(`Cleared turn lock on ${gkToClear} due to ${trimmedText.split(/\s+/)[0]} command.`);
            dirty = true;
          }
        }
        if (dirty) saveState(state);
        return;
      }

      const isGroup =
        Boolean(event?.isGroup) ||
        Boolean(parsedSk) ||
        Boolean(meta.groupId || meta.guildId) ||
        String(event?.chatType || "").toLowerCase() === "group";

      if (!isGroup || !cfg.enforceQueueAndImageOwner) {
        if (dirty) saveState(state);
        return;
      }

      // Explicit parallel bypass keyword (e.g. #并行 / 【并行】 / #parallel):
      // Clear any stale lock on this group and skip creating/expanding a serial turn lock,
      // while still keeping originalTargets cached for target auto-repair.
      if (hasParallelBypassKeyword(trimmedText, cfg.parallelKeywords)) {
        const gkToClear = parsedSk?.groupKey || makeGroupKey(channel, target);
        if (gkToClear && state.turns[gkToClear]) {
          delete state.turns[gkToClear];
          dirty = true;
        }
        log.info(`Parallel bypass marker matched on ${gkToClear || "group"}; skipping queue/image lock.`);
        if (dirty) saveState(state);
        return;
      }

      const members = loadMembers();
      if (members.length < 2) {
        if (dirty) saveState(state);
        return;
      }

      const memberOrder = new Map(members.map((m, idx) => [m.agentId, idx]));
      const textTiers = extractParticipantTiers(text, members, event?.mentions);
      const textParticipants = textTiers.all;
      const effCtx = sessionKey ? { ...ctx, sessionKey } : ctx;
      const resolved = resolveCanonicalTarget(state, effCtx, channel, target, null);

      let participants = [...textParticipants];

      // Co-arrival multi-bot detection: platforms like DingTalk strip @BotName from text.content,
      // but deliver the exact same messageId to every mentioned bot within ~100-400ms.
      if (resolved?.channel && resolved?.target) {
        const gk = makeGroupKey(resolved.channel, resolved.target);
        const msgId = String(event?.messageId || ctx?.messageId || meta.messageId || "").trim();
        const inboundAgentRaw = parsedSk?.agentId || ctx?.agentId || ctx?.accountId || "";
        const inboundAgent = resolveAgentId(inboundAgentRaw, members);
        const isMemberAgent = Boolean(inboundAgent && memberOrder.has(inboundAgent));

        if (isMemberAgent) {
          const now = Date.now();
          const batchKey = msgId ? `${gk}:msg:${msgId}` : `${gk}:win:${Math.floor(now / 3000)}`;
          const batch = state.inboundBatches[batchKey] || {
            groupKey: gk,
            messageId: msgId,
            agents: [],
            startedAt: now,
          };
          if (!batch.agents.includes(inboundAgent)) {
            batch.agents.push(inboundAgent);
          }
          batch.updatedAt = now;
          state.inboundBatches[batchKey] = batch;
          dirty = true;

          // Merge co-arrived bots with textTiers matching SKILL.md §1.2:
          // 1) Explicit @ / metadata mentions first (preserving order)
          // 2) Platform-routed co-arrived bots (for platforms that strip @BotName from text, sorted by member.md table order)
          // 3) Body-only plain text mentions always last (preserving text appearance order)
          const extraCoArrived = batch.agents
            .filter((aid) => !textTiers.mentioned.includes(aid))
            .sort((a, b) => (memberOrder.get(a) ?? 999) - (memberOrder.get(b) ?? 999));

          const atTier = [...textTiers.mentioned, ...extraCoArrived];
          const bodyTier = textTiers.bodyOnly.filter((aid) => !atTier.includes(aid));
          const merged = [...atTier, ...bodyTier];
          if (merged.length >= 2) {
            participants = merged;
          }
        }

        if (participants.length >= 2) {
          const existing = state.turns[gk];
          const sameMsgId = Boolean(msgId && existing?.messageId && existing.messageId === msgId);
          const sameInbound =
            existing &&
            Date.now() - (existing.startedAt || 0) < 15_000 &&
            existing.participants.join(",") === participants.join(",");

          // If a 3rd bot arrives for the same messageId before anyone has spoken, expand the turn cleanly
          const canExpandSameBatch =
            existing &&
            sameMsgId &&
            (!existing.spokenAgents || existing.spokenAgents.length === 0) &&
            participants.length > existing.participants.length;

          if (!sameInbound && (!sameMsgId || canExpandSameBatch)) {
            state.turns[gk] = {
              channel: resolved.channel,
              target: resolved.target,
              kind: parsedSk?.kind || existing?.kind || "group",
              messageId: msgId || existing?.messageId || "",
              source: textParticipants.length >= 2 ? "text" : "co_arrival",
              participants,
              activeAgent: participants[0],
              queue: participants.slice(1),
              imageOwner: participants[participants.length - 1],
              spokenAgents: [],
              failedRelayAgents: [],
              startedAt: existing && canExpandSameBatch ? existing.startedAt : Date.now(),
              updatedAt: Date.now(),
            };
            log.info(
              `${canExpandSameBatch ? "Expanded" : "New"} turn on ${gk} (${state.turns[gk].source}): [${participants.join(" -> ")}], ` +
              `active=${participants[0]}, imageOwner=${participants[participants.length - 1]}`
            );
            dirty = true;
          }
        }
      }

      if (dirty) saveState(state);
    } catch (err) {
      log.warn(`message_received error: ${err?.message || err}`);
    }
  });

  // ==================== Hook 2: before_tool_call ====================
  api.on(
    "before_tool_call",
    async (event, ctx) => {
      const toolName = String(event?.toolName || "").trim();
      const toolLow = toolName.toLowerCase();
      const params = event?.params && typeof event.params === "object" ? event.params : {};
      const state = loadState();
      const members = loadMembers();
      const rawAgentId = String(ctx?.agentId || parseGroupSessionKey(ctx?.sessionKey)?.agentId || "").trim();
      const agentId = rawAgentId ? resolveAgentId(rawAgentId, members) : "";

      // ---------- Guard A: Image Generation Tools (LAST / image_owner only) ----------
      if (cfg.enforceQueueAndImageOwner && imageToolSet.has(toolLow)) {
        const activeEntry = findActiveTurnForContext(state, ctx, "", "");
        if (activeEntry) {
          const { turn } = activeEntry;
          const inTurn = Array.isArray(turn.participants) && turn.participants.includes(agentId);
          if (inTurn && agentId !== turn.imageOwner) {
            return {
              block: true,
              blockReason:
                `[groupai-guard] 禁止越权生图：本轮协作参与者为 [${turn.participants.join(" -> ")}]，仅末位成员 ${turn.imageOwner}（image_owner）可调用生图工具。` +
                `你（${agentId}）请勿生图，将画面提示词片段写入 [GROUPAI_RELAY] 的 prompt_parts 字段接力给下家。`,
            };
          }
        }
        return {};
      }

      // ---------- Guard A2: TTS Tool (block WAIT agents from generating voice out of turn) ----------
      if (cfg.enforceQueueAndImageOwner && toolLow === "tts" && agentId) {
        const activeEntry = findActiveTurnForContext(state, ctx, "", "");
        if (activeEntry) {
          const { turn } = activeEntry;
          if (Array.isArray(turn.participants) && turn.participants.includes(agentId) && agentId !== turn.activeAgent) {
            return {
              block: true,
              blockReason:
                `[groupai-guard] 禁止抢跑：当前群聊多 Agent 协作轮次为 [${turn.participants.join(" -> ")}]，` +
                `当前轮到 ${turn.activeAgent}，尚未轮到你（${agentId}）。请勿调用 tts 或其他工具，立即输出 NO_REPLY 等待 [GROUPAI_RELAY] 接力。`,
            };
          }
        }
        return {};
      }

      // ---------- Guard B: message tool (queue lock + mandatory original-case target) ----------
      if (toolLow === "message") {
        const action = String(params.action || "send").trim().toLowerCase();
        if (action !== "send") return {};

        const activeEntry = findActiveTurnForContext(state, ctx, params.channel, params.target);

        // B1. Queue lock: non-active participants in an active multi-agent turn MUST NOT speak out of turn
        if (cfg.enforceQueueAndImageOwner && activeEntry && agentId) {
          const { turn } = activeEntry;
          if (Array.isArray(turn.participants) && turn.participants.includes(agentId) && agentId !== turn.activeAgent) {
            return {
              block: true,
              blockReason:
                `[groupai-guard] 禁止抢话：当前群聊处于多 Agent 串行协作轮次 [${turn.participants.join(" -> ")}]，` +
                `当前轮到 ${turn.activeAgent} 发言，尚未轮到你（${agentId}）。请立即停止调用工具并输出 NO_REPLY 等待 [GROUPAI_RELAY] 接力。`,
            };
          }
        }

        // B2. Mandatory channel & original-case target check / auto-repair
        const parsedSk = parseGroupSessionKey(ctx?.sessionKey);
        const inGroupContext = Boolean(parsedSk || activeEntry);
        const paramTarget = String(params.target || "").trim();
        const paramChannel = String(params.channel || "").trim();

        // If caller explicitly passed a mixed-case target and we know the channel, learn it first so we never downgrade it
        const knownChannel =
          paramChannel ||
          activeEntry?.turn?.channel ||
          ctx?.channelId ||
          parsedSk?.channel ||
          ctx?.requester?.channel ||
          "";
        if (knownChannel && paramTarget && hasUppercase(paramTarget)) {
          if (rememberOriginalTarget(state, knownChannel, paramTarget)) {
            saveState(state);
          }
        }

        const canonical = resolveCanonicalTarget(state, ctx, paramChannel, paramTarget, activeEntry);
        const missingTarget = !paramTarget;
        const missingChannel = !paramChannel && Boolean(canonical?.channel);
        const wrongCaseTarget =
          Boolean(paramTarget && canonical?.target && canonical.verified) &&
          paramTarget.toLowerCase() === canonical.target.toLowerCase() &&
          paramTarget !== canonical.target &&
          // Never treat a mixed-case caller target as "wrong" compared to an all-lowercase target
          !(hasUppercase(paramTarget) && !hasUppercase(canonical.target));

        if (missingTarget || missingChannel || wrongCaseTarget) {
          const canAutoFixTarget = !missingTarget && !wrongCaseTarget
            ? true
            : Boolean(canonical?.target && canonical.verified);
          const repairedTarget = missingTarget || wrongCaseTarget ? canonical?.target : paramTarget;

          if (cfg.autoFixTarget && canonical?.channel && repairedTarget && canAutoFixTarget) {
            log.warn(
              `Auto-repaired message params for ${agentId || "agent"}: ` +
              `channel "${paramChannel}" -> "${canonical.channel}", target "${paramTarget}" -> "${repairedTarget}"`
            );
            return {
              params: {
                ...params,
                channel: canonical.channel,
                target: repairedTarget,
              },
            };
          }
          if (inGroupContext && (cfg.strictTargetWhenUnknown || wrongCaseTarget || missingTarget)) {
            const hint = canonical?.target && canonical.verified
              ? `请显式传入 channel="${canonical.channel}" 与原始大小写 target="${canonical.target}"。`
              : "请显式传入原群聊的 channel 与原始大小写 target（不可省略，也不可使用小写 sessionKey 片段）。";
            const reasonPrefix = wrongCaseTarget
              ? `[groupai-guard] message 工具的 target 大小写错误（传入了 "${paramTarget}"，不可使用全小写）。`
              : `[groupai-guard] message 工具缺少必填参数（channel/target）。`;
            return {
              block: true,
              blockReason: `${reasonPrefix}${hint}`,
            };
          }
        }

        // Record non-empty original target if seen for the first time
        if (paramChannel && paramTarget) {
          if (rememberOriginalTarget(state, paramChannel, paramTarget)) {
            saveState(state);
          }
        }
        return {};
      }

      // ---------- Guard C: sessions_send ([GROUPAI_RELAY] group sessionKey & queue integrity) ----------
      if (toolLow === "sessions_send") {
        const msgText = String(params.message || "");
        const relay = parseRelayMessage(msgText);
        if (!relay) return {};

        // Persist original-case target from relay payload
        if (relay.channel && relay.target) {
          rememberOriginalTarget(state, relay.channel, relay.target);
        }

        const sk = String(params.sessionKey || "").trim();
        const parsedTargetSk = parseGroupSessionKey(sk);

        if (cfg.enforceGroupSessionKey) {
          if (!sk) {
            return {
              block: true,
              blockReason:
                `[groupai-guard] 发送 [GROUPAI_RELAY] 时禁止省略 sessionKey（严禁仅传 agentId）。` +
                `必须使用群会话格式：agent:<next_agent>:${relay.channel || "<channel>"}:group:${relay.target || "<target>"}`,
            };
          }
          if (!parsedTargetSk || /:main$/i.test(sk)) {
            return {
              block: true,
              blockReason:
                `[groupai-guard] 发送 [GROUPAI_RELAY] 时禁止发往非群会话/主会话（当前 sessionKey="${sk}"）。` +
                `必须指定对方在当前群聊的 sessionKey：agent:<next_agent>:${relay.channel || "<channel>"}:group:${relay.target || "<target>"}`,
            };
          }
        }

        const nextAgent = parsedTargetSk
          ? resolveAgentId(parsedTargetSk.agentId, members)
          : "";
        const activeEntry = findActiveTurnForContext(state, ctx, relay.channel, relay.target);

        if (cfg.enforceQueueAndImageOwner && activeEntry && agentId) {
          const { turn } = activeEntry;
          if (Array.isArray(turn.participants) && turn.participants.includes(agentId) && agentId !== turn.activeAgent) {
            return {
              block: true,
              blockReason:
                `[groupai-guard] 当前轮到 ${turn.activeAgent}，非当前发言者（${agentId}）禁止发送 [GROUPAI_RELAY] 接力。`,
            };
          }
          if (nextAgent && Array.isArray(turn.spokenAgents) && turn.spokenAgents.includes(nextAgent)) {
            return {
              block: true,
              blockReason:
                `[groupai-guard] 防死循环拦截：${nextAgent} 在本轮已经发言过，严禁再次向其发送 [GROUPAI_RELAY]。`,
            };
          }
        }

        // Advance turn state eagerly before sessions_send executes (sessions_send may run nextAgent
        // synchronously before after_tool_call fires on fromAgent). Snapshot prior state for rollback on failure.
        const relayChannel = relay.channel || parsedTargetSk?.channel || activeEntry?.turn?.channel || "";
        const relayTarget = relay.target || activeEntry?.turn?.target || parsedTargetSk?.target || "";
        const gk = makeGroupKey(relayChannel, relayTarget);
        const callKey = event?.toolCallId || `${ctx?.runId || "run"}:${agentId}:${Date.now()}`;
        const nowTs = Date.now();
        for (const [k, v] of pendingRelays.entries()) {
          if (nowTs - (v.createdAt || 0) > 300_000) pendingRelays.delete(k);
        }

        const existingTurn = gk ? state.turns[gk] : null;
        const prevTurnSnapshot = existingTurn ? JSON.parse(JSON.stringify(existingTurn)) : null;
        const participants = relay.participants.length > 0
          ? relay.participants.map((p) => resolveAgentId(p, members))
          : (existingTurn?.participants || [agentId, nextAgent].filter(Boolean));
        const restQueue = relay.queue.map((q) => resolveAgentId(q, members));

        pendingRelays.set(callKey, {
          groupKey: gk,
          channel: relayChannel,
          target: relayTarget,
          fromAgent: agentId,
          nextAgent,
          participants,
          restQueue,
          prevTurnSnapshot,
          createdAt: nowTs,
        });

        if (gk && nextAgent) {
          const spoken = new Set(existingTurn?.spokenAgents || []);
          if (agentId) spoken.add(agentId);
          const imageOwner =
            restQueue.length === 0
              ? nextAgent
              : restQueue[restQueue.length - 1];
          state.turns[gk] = {
            channel: relayChannel || existingTurn?.channel || "",
            target: relayTarget || existingTurn?.target || "",
            kind: parsedTargetSk?.kind || existingTurn?.kind || "group",
            messageId: existingTurn?.messageId || "",
            source: existingTurn?.source || "relay",
            participants,
            activeAgent: nextAgent,
            queue: restQueue,
            imageOwner,
            spokenAgents: Array.from(spoken),
            failedRelayAgents: existingTurn?.failedRelayAgents || [],
            startedAt: existingTurn?.startedAt || nowTs,
            updatedAt: nowTs,
          };
          log.info(
            `Relay handoff (pre-send): turn ${gk} -> active=${nextAgent}, queue=[${restQueue.join(",")}]`
          );
        }
        saveState(state);

        // Auto-repair wrong-case target inside sessionKey if needed (only when relayTarget has uppercase)
        if (
          cfg.autoFixTarget &&
          parsedTargetSk &&
          relayTarget &&
          hasUppercase(relayTarget) &&
          parsedTargetSk.target.toLowerCase() === relayTarget.toLowerCase() &&
          parsedTargetSk.target !== relayTarget
        ) {
          const fixedSk = `agent:${parsedTargetSk.agentId}:${parsedTargetSk.channel}:${parsedTargetSk.kind}:${relayTarget}`;
          log.warn(`Auto-repaired sessions_send sessionKey casing: "${sk}" -> "${fixedSk}"`);
          return {
            params: {
              ...params,
              sessionKey: fixedSk,
            },
          };
        }

        return {};
      }

      return {};
    },
    { priority: 50 }
  );

  // ==================== Hook 3: after_tool_call (advance turn state on relay result) ====================
  api.on("after_tool_call", async (event, ctx) => {
    try {
      const toolLow = String(event?.toolName || "").trim().toLowerCase();
      if (toolLow !== "sessions_send") return;

      const callKey = event?.toolCallId;
      let pending = callKey ? pendingRelays.get(callKey) : null;
      if (pending && callKey) {
        pendingRelays.delete(callKey);
      } else {
        // Fallback match by agentId if toolCallId wasn't provided
        for (const [k, v] of pendingRelays.entries()) {
          if (v.fromAgent === String(ctx?.agentId || "").trim()) {
            pending = v;
            pendingRelays.delete(k);
            break;
          }
        }
      }
      if (!pending || !pending.groupKey) return;

      const res = event?.result;
      const resStr = typeof res === "string" ? res : JSON.stringify(res || "");
      const failed =
        Boolean(event?.error) ||
        res?.ok === false ||
        String(res?.status || "").toLowerCase() === "failed" ||
        String(res?.status || "").toLowerCase() === "error" ||
        /\b(error|failed|timeout)\b/i.test(String(res?.status || ""));

      const state = loadState();
      const existing = state.turns[pending.groupKey];

      if (failed) {
        // Roll back eager handoff on relay failure; if no remaining members in restQueue,
        // promote current agent to imageOwner per SKILL.md §4.
        const rollbackTurn = pending.prevTurnSnapshot
          ? JSON.parse(JSON.stringify(pending.prevTurnSnapshot))
          : existing;
        if (rollbackTurn) {
          const failedList = new Set(rollbackTurn.failedRelayAgents || []);
          if (pending.nextAgent) failedList.add(pending.nextAgent);
          rollbackTurn.failedRelayAgents = Array.from(failedList);
          rollbackTurn.activeAgent = pending.fromAgent || rollbackTurn.activeAgent;
          rollbackTurn.updatedAt = Date.now();
          if (pending.restQueue.length === 0) {
            rollbackTurn.imageOwner = pending.fromAgent;
            rollbackTurn.queue = [];
            log.warn(`Relay to ${pending.nextAgent} failed with no fallback left; rolled back and promoted ${pending.fromAgent} to imageOwner.`);
          } else {
            log.warn(`Relay to ${pending.nextAgent} failed; rolled back activeAgent to ${rollbackTurn.activeAgent}.`);
          }
          state.turns[pending.groupKey] = rollbackTurn;
          saveState(state);
        } else if (state.turns[pending.groupKey]?.activeAgent === pending.nextAgent) {
          delete state.turns[pending.groupKey];
          saveState(state);
        }
        return;
      }

      // Delivery succeeded: turn was already eagerly handed off in before_tool_call.
      // Do NOT resurrect a turn that LAST already completed & released during synchronous sessions_send,
      // and do NOT overwrite a turn that already advanced further (e.g. B -> C).
      if (existing && existing.activeAgent === pending.fromAgent && pending.nextAgent) {
        const spoken = new Set(existing.spokenAgents || []);
        if (pending.fromAgent) spoken.add(pending.fromAgent);
        const imageOwner =
          pending.restQueue.length === 0
            ? pending.nextAgent
            : pending.restQueue[pending.restQueue.length - 1];
        state.turns[pending.groupKey] = {
          ...existing,
          channel: pending.channel || existing.channel || "",
          target: pending.target || existing.target || "",
          participants: pending.participants.length > 0 ? pending.participants : existing.participants,
          activeAgent: pending.nextAgent,
          queue: pending.restQueue,
          imageOwner,
          spokenAgents: Array.from(spoken),
          updatedAt: Date.now(),
        };
        saveState(state);
      }
      log.info(
        `Relay confirmed (${resStr.slice(0, 60)}): turn ${pending.groupKey} -> active=${pending.nextAgent}, queue=[${pending.restQueue.join(",")}]`
      );
    } catch (err) {
      log.warn(`after_tool_call error: ${err?.message || err}`);
    }
  });

  // ==================== Hook 4: agent_end (release turn lock after LAST completes) ====================
  api.on("agent_end", async (_event, ctx) => {
    try {
      // Never let a private DM or :main run release an active group turn lock
      if (isDirectOrMainSessionKey(ctx?.sessionKey)) return;

      const parsedSk = parseGroupSessionKey(ctx?.sessionKey);
      const members = loadMembers();
      const rawAgentId = String(ctx?.agentId || parsedSk?.agentId || "").trim();
      const agentId = rawAgentId ? resolveAgentId(rawAgentId, members) : "";
      if (!agentId) return;

      const state = loadState();
      let dirty = false;

      if (parsedSk) {
        const turn = state.turns[parsedSk.groupKey];
        if (turn && turn.activeAgent === agentId && (!turn.queue || turn.queue.length === 0)) {
          delete state.turns[parsedSk.groupKey];
          log.info(`Turn completed by LAST agent (${agentId}) on ${parsedSk.groupKey}; lock released.`);
          dirty = true;
        }
      } else {
        for (const [gk, turn] of Object.entries(state.turns)) {
          if (turn.activeAgent === agentId && (!turn.queue || turn.queue.length === 0)) {
            delete state.turns[gk];
            log.info(`Turn completed by LAST agent (${agentId}) on ${gk}; lock released.`);
            dirty = true;
          }
        }
      }
      if (dirty) saveState(state);
    } catch (err) {
      log.warn(`agent_end error: ${err?.message || err}`);
    }
  });

  // ==================== Hook 5: llm_input (read-only; parses BodyForAgent mention directives like [DingTalk Mentioned Bots]) ====================
  function extractMessageText(msg) {
    if (!msg) return "";
    if (typeof msg.content === "string") return msg.content;
    if (Array.isArray(msg.content)) {
      return msg.content
        .map((c) => (typeof c === "string" ? c : c?.text || ""))
        .filter(Boolean)
        .join("\n");
    }
    return "";
  }

  api.on("llm_input", async (event, ctx) => {
    try {
      if (!cfg.enforceQueueAndImageOwner) return;
      const parsedSk = parseGroupSessionKey(ctx?.sessionKey);
      if (!parsedSk) return;

      let candidateText = String(event?.prompt || "").trim();
      if (!candidateText && Array.isArray(event?.historyMessages)) {
        for (let i = event.historyMessages.length - 1; i >= 0; i--) {
          const m = event.historyMessages[i];
          if (m && m.role === "user") {
            candidateText = extractMessageText(m).trim();
            break;
          }
        }
      }
      if (!candidateText) return;

      // Defensive handoff calibration when [GROUPAI_RELAY] arrives at nextAgent
      if (/^\[GROUPAI_RELAY\]/m.test(candidateText)) {
        const relayIdx = candidateText.indexOf("[GROUPAI_RELAY]");
        const relay = parseRelayMessage(relayIdx >= 0 ? candidateText.slice(relayIdx) : candidateText);
        if (relay) {
          const members = loadMembers();
          const currentAgent = resolveAgentId(String(ctx?.agentId || parsedSk.agentId || "").trim(), members);
          const state = loadState();
          const gk = makeGroupKey(relay.channel || parsedSk.channel, relay.target || parsedSk.target) || parsedSk.groupKey;
          const existing = gk ? state.turns[gk] : null;
          if (gk && currentAgent && existing && existing.activeAgent !== currentAgent) {
            const participants = relay.participants.length > 0
              ? relay.participants.map((p) => resolveAgentId(p, members))
              : existing.participants;
            const restQueue = relay.queue.map((q) => resolveAgentId(q, members));
            const spoken = new Set(existing.spokenAgents || []);
            if (existing.activeAgent && existing.activeAgent !== currentAgent) {
              spoken.add(existing.activeAgent);
            }
            const imageOwner =
              restQueue.length === 0
                ? currentAgent
                : restQueue[restQueue.length - 1];
            state.turns[gk] = {
              ...existing,
              channel: relay.channel || existing.channel,
              target: relay.target || existing.target,
              participants,
              activeAgent: currentAgent,
              queue: restQueue,
              imageOwner,
              spokenAgents: Array.from(spoken),
              updatedAt: Date.now(),
            };
            log.info(`Calibrated turn on [GROUPAI_RELAY] arrival (${gk}): active=${currentAgent}, queue=[${restQueue.join(",")}]`);
            saveState(state);
          }
        }
        return;
      }

      // Check explicit parallel bypass marker before locking from mention directive
      let lastUserTextFromHistory = "";
      if (Array.isArray(event?.historyMessages)) {
        for (let i = event.historyMessages.length - 1; i >= 0; i--) {
          const m = event.historyMessages[i];
          if (m && m.role === "user") {
            lastUserTextFromHistory = extractMessageText(m).trim();
            break;
          }
        }
      }
      if (
        hasParallelBypassKeyword(candidateText, cfg.parallelKeywords) ||
        (lastUserTextFromHistory && hasParallelBypassKeyword(lastUserTextFromHistory, cfg.parallelKeywords))
      ) {
        const state = loadState();
        if (state.turns[parsedSk.groupKey]) {
          delete state.turns[parsedSk.groupKey];
          saveState(state);
        }
        return;
      }

      const members = loadMembers();
      if (members.length < 2) return;

      // Read-only extraction of platform mention directives (e.g. [DingTalk Mentioned Bots] current=aria; all=[aria, main]; others=[main])
      // Also merges body-only mentioned members AFTER the directive list per SKILL.md §1.2 (supports single-@ + body mention -> A -> B).
      let directiveSourceText = candidateText;
      let directiveOnly = extractMentionedBotsDirective(candidateText, members);
      if (directiveOnly.length === 0 && lastUserTextFromHistory && !/^\[GROUPAI_RELAY\]/m.test(lastUserTextFromHistory)) {
        directiveSourceText = lastUserTextFromHistory;
        directiveOnly = extractMentionedBotsDirective(lastUserTextFromHistory, members);
      }
      if (directiveOnly.length === 0) return;

      const directiveParticipants = extractParticipantTiers(directiveSourceText, members).all;
      if (directiveParticipants.length < 2) return;

      const state = loadState();
      const gk = parsedSk.groupKey;
      const existing = state.turns[gk];

      // Check if a newer inbound batch arrived after `existing` (meaning `existing` is stale from a prior message)
      let latestBatch = null;
      for (const b of Object.values(state.inboundBatches || {})) {
        if (b && b.groupKey === gk && (!latestBatch || (b.startedAt || 0) > (latestBatch.startedAt || 0))) {
          latestBatch = b;
        }
      }
      const hasNewerInbound = Boolean(
        existing &&
        latestBatch &&
        ((latestBatch.messageId && existing.messageId && latestBatch.messageId !== existing.messageId) ||
          (latestBatch.startedAt || 0) > (existing.updatedAt || existing.startedAt || 0) + 1000)
      );

      // Never override an already-progressing turn for the SAME inbound message
      if (existing && !hasNewerInbound && Array.isArray(existing.spokenAgents) && existing.spokenAgents.length > 0) {
        return;
      }

      // Skip if identical directive turn was already recorded for this message within 15s
      if (
        existing &&
        !hasNewerInbound &&
        existing.source === "directive" &&
        Date.now() - (existing.startedAt || 0) < 15_000 &&
        existing.participants.join(",") === directiveParticipants.join(",")
      ) {
        return;
      }

      const orig = state.originalTargets[gk];
      const channel = orig?.channel || existing?.channel || parsedSk.channel;
      const target = orig?.target || existing?.target || parsedSk.target;

      state.turns[gk] = {
        channel,
        target,
        kind: parsedSk.kind || existing?.kind || "group",
        messageId: latestBatch?.messageId || (hasNewerInbound ? "" : existing?.messageId || ""),
        source: "directive",
        participants: directiveParticipants,
        activeAgent: directiveParticipants[0],
        queue: directiveParticipants.slice(1),
        imageOwner: directiveParticipants[directiveParticipants.length - 1],
        spokenAgents: [],
        failedRelayAgents: [],
        startedAt: !hasNewerInbound && existing?.startedAt ? existing.startedAt : Date.now(),
        updatedAt: Date.now(),
      };
      log.info(
        `Turn locked from mention directive on ${gk}: [${directiveParticipants.join(" -> ")}], ` +
        `active=${directiveParticipants[0]}, imageOwner=${directiveParticipants[directiveParticipants.length - 1]}`
      );
      saveState(state);
    } catch (err) {
      log.warn(`llm_input error: ${err?.message || err}`);
    }
  });

  log.info(`Loaded (sharedDir=${sharedDir}, autoFixTarget=${cfg.autoFixTarget}, enforceQueue=${cfg.enforceQueueAndImageOwner})`);
}
