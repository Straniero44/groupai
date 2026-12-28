// MAIN-world Muse internal RPC bridge injected via Chrome/Edge CDP.
// Reuses Muse's own Noise_XX_25519_AESGCM_SHA256 decrypted React Context client
// ({ isReady, sendRequest, onEvent, ensureLiveConnection, gatewayUrl }) —
// zero DOM scraping, zero selectors, zero Noise re-implementation.
(() => {
  if (window.__museRpcBridge) return;

  const MEDIA_EXT_RE = /\.(png|jpe?g|webp|gif|bmp|mp3|wav|ogg|m4a|opus|aac|flac|mp4|webm|mov)(\?|$)/i;
  const NON_MEDIA_EXT_RE = /\.(md|txt|json|jsonl|yaml|yml|toml|ini|cfg|csv|tsv|py|js|ts|jsx|tsx|html|htm|css|xml|svg|sh|bat|log|pdf|docx?|xlsx?|pptx?|zip|tar|gz)(\?|$)/i;
  const HATCH_WIDGET_RE = /\[\[hatch_widget:([A-Za-z0-9._:-]+)\]\]/g;
  const MEDIA_CAP = 25 * 1024 * 1024;
  const HANDOFF_BLOCK_RE =
    /(?:^|\n)[ \t]*(?:```[a-zA-Z]*[ \t]*\n[ \t]*)?(?:#{1,6}[ \t]+)?(?:\*{1,3}|_{1,2})?\[\s*GROUPAI_HANDOFF\s*\](?:\*{1,3}|_{1,2})?(?=[ \t]*(?:\n|$|\*{0,2}(?:participants|queue|user_msg|task_plan|prev_turns|handoff|prompt_parts|shared_snapshot)\*{0,2}\s*[:：]))/i;

  const ACTIVE_APPROVAL_TASK_STATUSES = new Set([
    "pending_user_confirmation",
    "background_pending_user_confirmation",
  ]);
  const RESOLVED_APPROVAL_TASK_STATUSES = new Set([
    "user_confirmed",
    "user_denied",
    "resumed_after_confirmation",
  ]);
  const REQUIRES_MUSE_UI_TYPES = new Set([
    "purchase_preapproval",
    "browser_checkout",
    "stripe_link_checkout",
    "shopify_checkout",
    "reservation_checkout",
    "flight_checkout",
    "delivery_checkout",
  ]);
  const ALLOWED_DECISIONS = new Set([
    "allow_once",
    "allow_session",
    "allow_always",
    "deny",
    "deny_always",
  ]);
  const DECISION_LABELS = {
    allow_once: "仅本次允许",
    allow_session: "本会话允许",
    allow_always: "始终允许",
    deny: "拒绝",
    deny_always: "始终拒绝",
  };

  let approvalSubGw = null;
  let approvalSubUnsub = null;
  let cachedPendingApprovals = [];
  let approvalsReceivedAt = 0;

  function normalizeApprovalItem(raw) {
    if (!raw || typeof raw !== "object") return null;
    const aid = String(raw.approval_id || raw.approvalId || raw.id || "").trim();
    if (!aid) return null;
    const status = String(raw.status || "pending").trim().toLowerCase();
    if (status && status !== "pending") return null;

    const disp = (raw.display && typeof raw.display === "object") ? raw.display : {};
    const scope = (raw.scope && typeof raw.scope === "object") ? raw.scope : {};
    const proc = (raw.process && typeof raw.process === "object") ? raw.process : {};
    const pay = (raw.payload && typeof raw.payload === "object") ? raw.payload : {};
    const netPay = (pay.network_payload && typeof pay.network_payload === "object")
      ? pay.network_payload
      : ((pay.connector_payload && typeof pay.connector_payload === "object")
        ? pay.connector_payload
        : ((pay.device_payload && typeof pay.device_payload === "object") ? pay.device_payload : {}));

    const approvalType = String(raw.approval_type || pay.type || "").trim();
    const title = String(
      disp.card_title || disp.summary_title || disp.action_label || disp.display_name ||
      raw.action_label || raw.display_name || approvalType || "需要审批"
    ).trim();
    const summary = String(
      disp.purpose_summary || disp.short_explanation || disp.action_description ||
      (disp.permission_question && (disp.permission_question.text || disp.permission_question.question)) ||
      raw.purpose_summary || raw.short_explanation || raw.action_description || ""
    ).trim();
    const description = String(
      disp.rich_explanation || disp.review_text || raw.rich_explanation || raw.payload_preview || netPay.payload_preview || ""
    ).trim();
    const reason = String(disp.reason || raw.reason || "").trim();

    const detailRows = [];
    if (Array.isArray(disp.detail_rows)) {
      for (const r of disp.detail_rows.slice(0, 12)) {
        if (!r || typeof r !== "object") continue;
        const lbl = String(r.label || "").trim();
        const val = String(r.value ?? "").trim();
        if (lbl || val) detailRows.push({ label: lbl, value: val });
      }
    }

    const host = String(netPay.host || raw.host || "").trim();
    const method = String(netPay.method || raw.method || "").trim();
    const path = String(netPay.path || raw.path || "").trim();
    const command = String(
      proc.observed_command || proc.registered_command || raw.command || proc.binary_path || raw.binary_path || ""
    ).trim();

    const rawOpts = Array.isArray(raw.decision_options) ? raw.decision_options : [];
    const decisionOptions = [];
    for (const o of rawOpts) {
      if (!o || typeof o !== "object") continue;
      const kind = String(o.kind || "").trim();
      if (!ALLOWED_DECISIONS.has(kind)) continue;
      const lblObj = (o.label && typeof o.label === "object") ? o.label : {};
      const alwaysScope = String(lblObj.scope || o.scope || "").trim();
      decisionOptions.push({
        kind,
        label: String(o.label_text || DECISION_LABELS[kind] || kind).trim(),
        always_scope: alwaysScope,
        opens_url: String(o.opens_url || "").trim(),
      });
    }
    if (!decisionOptions.length) {
      decisionOptions.push(
        { kind: "allow_once", label: DECISION_LABELS.allow_once, always_scope: "", opens_url: "" },
        { kind: "allow_session", label: DECISION_LABELS.allow_session, always_scope: "", opens_url: "" },
        { kind: "deny", label: DECISION_LABELS.deny, always_scope: "", opens_url: "" }
      );
    }

    const credRequired = Boolean(
      netPay.credential_selection_required || raw.browser_credential_selection_required
    );
    const requiresMuseUi = Boolean(
      REQUIRES_MUSE_UI_TYPES.has(approvalType) ||
      credRequired ||
      disp.payment_provider ||
      disp.payment_setup ||
      disp.purchase_preapproval ||
      raw.checkout_provider
    );

    const threadId = String(scope.thread_id || raw.thread_id || "").trim();
    const sessionScopeId = String(scope.session_scope_id || raw.session_scope_id || "").trim();

    return {
      approval_id: aid,
      status: "pending",
      approval_type: approvalType,
      title,
      summary,
      description: description.slice(0, 1200),
      reason,
      detail_rows: detailRows,
      host,
      method,
      path,
      command: command.slice(0, 400),
      thread_id: threadId,
      session_scope_id: sessionScopeId,
      task_id: String(scope.task_id || raw.task_id || "").trim(),
      requested_at_ms: Number(raw.requested_at_ms || 0) || 0,
      expires_at_ms: Number(raw.request_expires_at_ms || raw.expires_at_ms || 0) || 0,
      attention_mode: String(disp.attention_mode || "").trim(),
      decision_options: decisionOptions,
      requires_muse_ui: requiresMuseUi,
    };
  }

  function extractPendingApprovals(resp) {
    if (!resp || typeof resp !== "object") return [];
    const rawList = Array.isArray(resp.pending_approvals)
      ? resp.pending_approvals
      : (Array.isArray(resp.pending) ? resp.pending : []);
    const seen = new Set();
    const out = [];
    for (const item of rawList) {
      const norm = normalizeApprovalItem(item);
      if (norm && !seen.has(norm.approval_id)) {
        seen.add(norm.approval_id);
        out.push(norm);
      }
    }
    return out;
  }

  let lastEmittedApprovalsSig = "";

  function emitApprovalsSnapshot(force = false) {
    try {
      if (typeof window.__museRpcEmit !== "function") return;
      const sig = JSON.stringify(cachedPendingApprovals.map((a) => [a.approval_id, a.status, a.title]));
      if (!force && sig === lastEmittedApprovalsSig) return;
      lastEmittedApprovalsSig = sig;
      window.__museRpcEmit(JSON.stringify({
        type: "approvals",
        pending: cachedPendingApprovals,
      }));
    } catch {}
  }

  function ensureApprovalSubscription(gw) {
    if (!gw || typeof gw.onEvent !== "function") return;
    if (approvalSubGw === gw && approvalSubUnsub) return;
    if (approvalSubUnsub) {
      try { approvalSubUnsub(); } catch {}
      approvalSubUnsub = null;
    }
    approvalSubGw = gw;
    try {
      const unsub = gw.onEvent("approvals.snapshot", (payload) => {
        cachedPendingApprovals = extractPendingApprovals(payload);
        approvalsReceivedAt = Date.now();
        emitApprovalsSnapshot(false);
      });
      if (typeof unsub === "function") approvalSubUnsub = unsub;
    } catch {}
  }

  async function refreshApprovalsNow(gw, timeoutMs = 8000) {
    if (!gw || !gw.isReady) return cachedPendingApprovals;
    ensureApprovalSubscription(gw);
    try {
      const resp = await withTimeout(gw.sendRequest("egress.approvals", {}), timeoutMs);
      cachedPendingApprovals = extractPendingApprovals(resp);
      approvalsReceivedAt = Date.now();
      emitApprovalsSnapshot(false);
    } catch {}
    return cachedPendingApprovals;
  }

  function escapeRegex(s) {
    return String(s || "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function buildBlockMatcher(startTag, endTag) {
    const st = String(startTag || "").trim();
    const et = String(endTag || "").trim();
    if (!st) return (txt) => HANDOFF_BLOCK_RE.test(String(txt || ""));
    const core = (t) => {
      const m = /^\[(.+)\]$/.exec(t);
      return m ? `\\[\\s*${escapeRegex(m[1].trim())}\\s*\\]` : escapeRegex(t);
    };
    const startRe = new RegExp(
      `(?:^|\\n)[ \\t]*(?:\`\`\`[a-zA-Z0-9_-]*[ \\t]*\\n[ \\t]*)?(?:#{1,6}[ \\t]+)?(?:\\*{1,3}|_{1,2})?${core(st)}(?:\\*{1,3}|_{1,2})?`,
      "ig"
    );
    const endRe = et
      ? new RegExp(`(?:\\*{1,3}|_{1,2})?${core(et)}(?:\\*{1,3}|_{1,2})?`, "i")
      : null;
    return (txt) => {
      const s = String(txt || "");
      startRe.lastIndex = 0;
      const ms = [];
      let m;
      while ((m = startRe.exec(s)) !== null) ms.push(m.index + m[0].length);
      if (!ms.length) return false;
      if (endRe) {
        for (let i = ms.length - 1; i >= 0; i--) {
          const tail = s.slice(ms[i]);
          const em = endRe.exec(tail);
          if (em && tail.slice(0, em.index).trim()) return true;
        }
        return false;
      }
      const after = s.slice(ms[ms.length - 1]);
      return /^[ \t]*(?:\n|$|\*{0,2}[A-Za-z_][A-Za-z0-9_\-]{0,39}\*{0,2}\s*[:：])/.test(after) && Boolean(after.trim());
    };
  }

  function withTimeout(promise, ms, signal = null) {
    return new Promise((resolve, reject) => {
      let done = false;
      const finish = (fn, val) => {
        if (done) return;
        done = true;
        clearTimeout(tid);
        if (signal) signal.removeEventListener("abort", onAbort);
        fn(val);
      };
      const onAbort = () => finish(reject, new Error("aborted"));
      if (signal && signal.aborted) { onAbort(); return; }
      if (signal) signal.addEventListener("abort", onAbort, { once: true });
      const tid = setTimeout(() => finish(reject, new Error("timeout")), ms);
      Promise.resolve(promise).then((v) => finish(resolve, v), (e) => finish(reject, e));
    });
  }

  let cachedGw = null;
  const activeTurns = new Map(); // turnKey (taskId || sessionId) -> { taskId, sessionId, cancel }
  const activeSessionCounts = new Map(); // sessionId -> active runTurn count
  const idleSubAbortMap = new Map();
  const watchedSessions = new Map(); // sessionId -> { sessionId, groupId, lastSeq, lastOccurredMs, subAc, seenIds, emitQueue }
  const sessionHighStreamSeq = new Map(); // sessionId -> { wsId, seq }
  const processedBubbleIds = new Set();
  const processedBubbleIdOrder = [];
  let watchGw = null;
  let watchUnsubs = [];

  function extractWsId(meta) {
    if (!meta || typeof meta !== "object") return "";
    return String(meta.websocketConnectionID || meta.websocket_connection_id || meta.wsId || "").trim();
  }

  function noteSessionStreamSeq(sessionId, seq, meta = null) {
    const n = Number(seq || 0) || 0;
    if (!sessionId || n <= 0) return;
    const wsId = extractWsId(meta);
    const prev = sessionHighStreamSeq.get(sessionId);
    if (!prev || (wsId && prev.wsId && prev.wsId !== wsId)) {
      sessionHighStreamSeq.set(sessionId, { wsId, seq: n });
      return;
    }
    if (n > prev.seq || (wsId && !prev.wsId)) {
      sessionHighStreamSeq.set(sessionId, { wsId: wsId || prev.wsId, seq: Math.max(prev.seq, n) });
    }
  }

  function getSessionStreamSeq(sessionId, expectedWsId = "") {
    const rec = sessionHighStreamSeq.get(sessionId);
    if (!rec) return 0;
    if (expectedWsId && rec.wsId && rec.wsId !== expectedWsId) return 0;
    return Number(rec.seq || 0) || 0;
  }

  function markProcessedId(id) {
    const s = String(id || "").trim();
    if (!s || processedBubbleIds.has(s)) return;
    processedBubbleIds.add(s);
    processedBubbleIdOrder.push(s);
    if (processedBubbleIdOrder.length > 800) {
      const drop = processedBubbleIdOrder.splice(0, processedBubbleIdOrder.length - 600);
      for (const old of drop) processedBubbleIds.delete(old);
    }
  }

  function hasProcessedId(id) {
    const s = String(id || "").trim();
    return Boolean(s && processedBubbleIds.has(s));
  }

  function extractChatEventSeq(ev, isHistoryOrCommitted = false) {
    if (!ev || typeof ev !== "object") return 0;
    const inner = (ev.payload && typeof ev.payload === "object") ? ev.payload : null;
    if (isHistoryOrCommitted) {
      return Number(
        ev.chat_event_seq || ev.seq || ev.event_seq ||
        (inner && (inner.chat_event_seq || inner.seq || inner.event_seq)) ||
        0
      ) || 0;
    }
    return Number(ev.chat_event_seq || (inner && inner.chat_event_seq) || 0) || 0;
  }

  function extractStreamSeq(ev, meta = null) {
    const mSeq = (meta && typeof meta === "object") ? Number(meta.seq || 0) : 0;
    if (mSeq > 0) return mSeq;
    if (!ev || typeof ev !== "object") return 0;
    const inner = (ev.payload && typeof ev.payload === "object") ? ev.payload : null;
    return Number(ev.stream_seq || (inner && inner.stream_seq) || 0) || 0;
  }

  function extractEventId(ev) {
    if (!ev || typeof ev !== "object") return "";
    const inner = (ev.payload && typeof ev.payload === "object") ? ev.payload : null;
    return String(
      ev.message_id || ev.messageId ||
      (inner && (inner.message_id || inner.messageId)) ||
      ev.host_message_id || ev.event_id || ev.id ||
      (inner && (inner.event_id || inner.id)) ||
      ""
    ).trim();
  }

  function extractEventTsMs(ev, meta = null) {
    if (ev && typeof ev === "object") {
      const inner = (ev.payload && typeof ev.payload === "object") ? ev.payload : null;
      const raw =
        ev.occurred_at_ms ?? ev.created_at_ms ?? ev.timestamp_ms ?? ev.ts_ms ?? ev.created_at ?? ev.timestamp ?? ev.ts ??
        (inner && (inner.occurred_at_ms ?? inner.created_at_ms ?? inner.timestamp_ms ?? inner.created_at ?? inner.ts)) ??
        0;
      if (typeof raw === "number" && raw > 0) {
        return raw < 1e12 ? raw * 1000 : raw;
      }
      if (typeof raw === "string" && raw.trim()) {
        const parsed = Date.parse(raw);
        if (!Number.isNaN(parsed)) return parsed;
      }
    }
    const mTs = (meta && typeof meta === "object") ? Number(meta.ts_ms || 0) : 0;
    if (mTs > 0) return mTs < 1e12 ? mTs * 1000 : mTs;
    return 0;
  }

  function resourceIdentityKeys(r) {
    const keys = [];
    if (!r || typeof r !== "object") return keys;
    for (const raw of [r.path, r.uri, r.url, r.variants && r.variants.original]) {
      const s = String(raw || "").trim();
      if (!s) continue;
      keys.push(s);
      const norm = normalizeWorkspacePath(s);
      if (norm) keys.push("ws:" + norm);
    }
    return keys;
  }

  function canonicalResourceKey(r) {
    const keys = resourceIdentityKeys(r);
    if (!keys.length) return "";
    return keys.find((k) => k.startsWith("ws:")) || keys[0];
  }

  function extractTagFromMeta(meta) {
    if (!meta) return "";
    if (typeof meta === "string") return meta;
    if (typeof meta === "object") {
      return String(meta.subscriptionTag || meta.subscription_tag || meta.tag || "").trim();
    }
    return "";
  }

  function resolveSessionIdFromEvent(payload, meta = null) {
    const tag = extractTagFromMeta(meta);
    if (tag && tag.startsWith("groupai-watch-")) {
      return tag.slice("groupai-watch-".length);
    }
    if (!payload || typeof payload !== "object") return "";
    const inner = (payload.payload && typeof payload.payload === "object") ? payload.payload : null;
    const tid = String(
      payload.thread_id || payload.threadId || (inner && (inner.thread_id || inner.threadId)) || ""
    ).trim();
    if (tid) return tid;
    return String(
      payload.session_id || payload.sessionId || (inner && (inner.session_id || inner.sessionId)) || ""
    ).trim();
  }

  function ensureWatchListeners(gw) {
    if (!gw || typeof gw.onEvent !== "function") return;
    if (watchGw === gw && watchUnsubs.length > 0) return;
    for (const u of watchUnsubs) {
      try { u(); } catch {}
    }
    watchUnsubs = [];
    watchGw = gw;

    const handleIdleEvent = (evType, p, meta) => {
      if (!p || typeof p !== "object") return;
      const tag = extractTagFromMeta(meta);
      if (tag && tag.startsWith("groupai-") && !tag.startsWith("groupai-watch-")) return;
      const sid = resolveSessionIdFromEvent(p, meta);
      if (!sid) return;
      const w = watchedSessions.get(sid);
      if (!w) return;
      if ((activeSessionCounts.get(sid) || 0) > 0) return;
      const st = String(p.state || "ACTIVE").toUpperCase();
      if (st === "DELETED") return;
      const sSeq = extractStreamSeq(p, meta);
      if (sSeq > 0) noteSessionStreamSeq(sid, sSeq, meta);
      const mid = extractEventId(p);
      const evTsMs = extractEventTsMs(p, meta);

      // Muse's live WS streams assistant text via delta.message_start -> delta.text_append -> delta.message_done,
      // and frequently delivers delta.presentation (image/audio) BEFORE delta.message_done closes that text bubble!
      // Hold presentations arriving during an open text stream and flush them right after delta.message_done
      // so both live order AND timestamps strictly match Muse Web UI (Text -> Image -> Audio).
      const flushIdlePresentations = () => {
        if (w.presFlushTimer) {
          clearTimeout(w.presFlushTimer);
          w.presFlushTimer = null;
        }
        const pending = w.pendingPresentations.splice(0);
        for (const item of pending) {
          w.emitQueue = w.emitQueue.then(async () => {
            const curGw = findGateway() || gw;
            const mediaItems = [];
            for (const res of item.mediaRes.slice(0, 10)) {
              try {
                const fetched = await fetchResourceItem(curGw, res, null);
                if (fetched) mediaItems.push(fetched);
              } catch {}
            }
            if (!mediaItems.length) return;
            emitHost({
              type: "proactive",
              session_id: sid,
              group_id: w.groupId,
              source_id: item.sourceId,
              seq: item.seq,
              text: "",
              media: mediaItems,
              occurred_at_ms: item.evTsMs,
            });
          }).catch(() => {});
        }
      };

      if (evType === "delta.message_start") {
        if (mid && (w.seenIds.has(mid) || hasProcessedId(mid))) return;
        if (w.lastOccurredMs > 0 && evTsMs > 0 && evTsMs <= w.lastOccurredMs) return;
        if (w.pendingPresentations.length > 0 && w.activeStreamIds.size === 0) flushIdlePresentations();
        const key = mid || `idle_anon_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
        w.curStreamKey = key;
        w.activeStreamIds.add(key);
        w.msgStreaming = true;
        if (!w.streamedByMsg.has(key)) w.streamedByMsg.set(key, "");
        if (evTsMs > 0 && !w.msgStartTs.has(key)) w.msgStartTs.set(key, evTsMs);
        return;
      }
      if (evType === "delta.text_append") {
        if (mid && (w.seenIds.has(mid) || hasProcessedId(mid))) return;
        if (w.lastOccurredMs > 0 && evTsMs > 0 && evTsMs <= w.lastOccurredMs) return;
        indexWidgets(w.widgetMap, p);
        const delta = (p.delta ?? p.text ?? p.content) || "";
        if (typeof delta !== "string" || !delta) return;
        const key = mid || w.curStreamKey || `idle_anon_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
        w.curStreamKey = key;
        w.activeStreamIds.add(key);
        w.msgStreaming = true;
        if (evTsMs > 0 && !w.msgStartTs.has(key)) w.msgStartTs.set(key, evTsMs);
        const chunkSeq = Number(p.seq || 0) || 0;
        const dedupKey = chunkSeq > 0 ? `c:${chunkSeq}` : (sSeq > 0 ? `s:${sSeq}` : "");
        if (dedupKey) {
          let seen = w.seenChunks.get(key);
          if (!seen) {
            seen = new Set();
            w.seenChunks.set(key, seen);
          }
          if (seen.has(dedupKey)) return;
          seen.add(dedupKey);
        }
        w.streamedByMsg.set(key, (w.streamedByMsg.get(key) || "") + delta);
        return;
      }

      const isCommitted = evType === "message.assistant";
      const isDone = evType === "delta.message_done";
      const isPres = evType === "delta.presentation";
      const cSeq = extractChatEventSeq(p, isCommitted);
      if (w.lastSeq > 0 && cSeq > 0 && cSeq <= w.lastSeq) return;
      if (mid && (w.seenIds.has(mid) || hasProcessedId(mid))) return;
      if (w.lastOccurredMs > 0 && evTsMs > 0 && evTsMs <= w.lastOccurredMs) return;

      indexWidgets(w.widgetMap, p);
      let txt = "";
      let sourceId = mid;
      let bubbleTsMs = evTsMs;
      if (isDone) {
        const key = mid || w.curStreamKey || "";
        if (key) w.activeStreamIds.delete(key);
        if (w.curStreamKey === key) w.curStreamKey = "";
        w.msgStreaming = w.activeStreamIds.size > 0;
        txt = String((key && w.streamedByMsg.get(key)) || extractTextFromMessage(p) || "").trim();
        if (key && w.msgStartTs.has(key)) {
          bubbleTsMs = w.msgStartTs.get(key);
          w.msgStartTs.delete(key);
        }
        if (key) {
          w.streamedByMsg.delete(key);
          w.seenChunks.delete(key);
        }
        if (!sourceId && key) sourceId = key;
      } else if (isCommitted) {
        if (mid) w.activeStreamIds.delete(mid);
        w.msgStreaming = w.activeStreamIds.size > 0;
        txt = extractTextFromMessage(p).trim();
        if (mid) {
          if (w.msgStartTs.has(mid)) {
            if (!bubbleTsMs) bubbleTsMs = w.msgStartTs.get(mid);
            w.msgStartTs.delete(mid);
          }
          w.streamedByMsg.delete(mid);
          w.seenChunks.delete(mid);
          if (w.curStreamKey === mid) w.curStreamKey = "";
        }
      }
      const mediaRes = extractResources(p).filter(isLikelyMediaResource);
      if (sourceId) {
        w.seenIds.add(sourceId);
        markProcessedId(sourceId);
      }
      if (cSeq > w.lastSeq) w.lastSeq = cSeq;
      if (evTsMs > w.lastOccurredMs) w.lastOccurredMs = evTsMs;

      if (isPres && mediaRes.length > 0 && w.msgStreaming) {
        w.pendingPresentations.push({
          sourceId: sourceId || `idle_${sid}_${cSeq || Date.now()}`,
          seq: cSeq || w.lastSeq,
          mediaRes,
          evTsMs: bubbleTsMs,
        });
        if (!w.presFlushTimer) {
          w.presFlushTimer = setTimeout(() => {
            w.presFlushTimer = null;
            flushIdlePresentations();
          }, 2500);
        }
        return;
      }

      if (!txt && !mediaRes.length) {
        if (cSeq > 0) {
          emitHost({ type: "cursor", session_id: sid, group_id: w.groupId, seq: w.lastSeq });
        }
        if ((isDone || isCommitted) && !w.msgStreaming) flushIdlePresentations();
        return;
      }
      w.emitQueue = w.emitQueue.then(async () => {
        const curGw = findGateway() || gw;
        if (txt && txt.includes("[[hatch_widget:")) {
          await ensureWidgetsLoaded(curGw, sid, txt, w.widgetMap, null);
        }
        const resolved = resolveWidgetsInText(txt, w.widgetMap, false);
        const mediaItems = [];
        for (const res of mediaRes.slice(0, 10)) {
          try {
            const item = await fetchResourceItem(curGw, res, null);
            if (item) mediaItems.push(item);
          } catch {}
        }
        if (!resolved.text && !mediaItems.length && !resolved.options.length) return;
        emitHost({
          type: "proactive",
          session_id: sid,
          group_id: w.groupId,
          source_id: sourceId || `idle_${sid}_${cSeq || Date.now()}`,
          seq: cSeq || w.lastSeq,
          text: resolved.text,
          media: mediaItems,
          options: resolved.options,
          occurred_at_ms: bubbleTsMs,
        });
      }).catch(() => {});
      if ((isDone || isCommitted) && !w.msgStreaming) flushIdlePresentations();
    };

    for (const evName of ["delta.message_start", "delta.text_append", "delta.message_done", "message.assistant", "delta.presentation"]) {
      try {
        const u = gw.onEvent(evName, (p, meta) => handleIdleEvent(evName, p, meta));
        if (typeof u === "function") watchUnsubs.push(u);
      } catch {}
    }
  }

  async function startWatchSubscribe(gw, w) {
    if (!gw || !gw.isReady || !w || !w.sessionId) return;
    if ((activeSessionCounts.get(w.sessionId) || 0) > 0) return;
    const oldIdle = idleSubAbortMap.get(w.sessionId);
    if (oldIdle) {
      try { oldIdle.abort(); } catch {}
      idleSubAbortMap.delete(w.sessionId);
    }
    if (w.subAc) {
      try { w.subAc.abort(); } catch {}
      w.subAc = null;
    }
    const subAc = new AbortController();
    w.subAc = subAc;
    const afterChatSeq = w.lastSeq || 0;
    const afterStreamSeq = afterChatSeq;
    try {
      await Promise.race([
        gw.sendRequest(
          "chat.subscribe",
          {
            after_stream_seq: afterStreamSeq,
            after_chat_event_seq: afterChatSeq,
            capabilities: [],
            session_id: w.sessionId,
          },
          { signal: subAc.signal, subscriptionTag: "groupai-watch-" + w.sessionId }
        ),
        new Promise((r) => setTimeout(r, 3000)),
      ]);
    } catch {}
  }

  async function catchUpWatchedSession(gw, w, initCursorOnly = false, limit = 50) {
    if (!gw || !gw.isReady || !w || !w.sessionId) return { caughtUp: 0, cursor: w ? w.lastSeq : 0 };
    if ((activeSessionCounts.get(w.sessionId) || 0) > 0) return { caughtUp: 0, cursor: w.lastSeq };
    let hist = null;
    try {
      hist = await withTimeout(
        gw.sendRequest("chat.history", { limit, session_id: w.sessionId }),
        12000
      );
    } catch {
      return { caughtUp: 0, cursor: w.lastSeq };
    }
    if (!hist || (activeSessionCounts.get(w.sessionId) || 0) > 0) {
      return { caughtUp: 0, cursor: w.lastSeq };
    }
    const rev = (typeof hist === "object")
      ? (Number(hist.transcript_revision || hist.latest_seq || hist.last_seq || hist.max_seq || 0) || 0)
      : 0;
    const rawEvs = extractHistoryEvents(hist).filter((ev) => ev && typeof ev === "object");
    const evs = rawEvs.slice().sort((a, b) => extractChatEventSeq(a, true) - extractChatEventSeq(b, true));
    let maxSeq = rev;
    let maxTs = w.lastOccurredMs || 0;
    for (const ev of evs) {
      const sq = extractChatEventSeq(ev, true);
      if (sq > maxSeq) maxSeq = sq;
      const ts = extractEventTsMs(ev);
      if (ts > maxTs) maxTs = ts;
    }
    if (initCursorOnly || w.lastSeq <= 0) {
      for (const ev of evs) {
        const mid = extractEventId(ev);
        if (mid) w.seenIds.add(mid);
      }
      if (maxSeq > w.lastSeq) w.lastSeq = maxSeq;
      if (maxTs > w.lastOccurredMs) w.lastOccurredMs = maxTs;
      if (w.lastSeq > 0) {
        emitHost({ type: "cursor", session_id: w.sessionId, group_id: w.groupId, seq: w.lastSeq });
      }
      return { caughtUp: 0, cursor: w.lastSeq };
    }
    let caughtUp = 0;
    let hasUnreadyEvent = false;
    const prevCursor = w.lastSeq;
    for (const ev of evs) {
      if ((activeSessionCounts.get(w.sessionId) || 0) > 0) break;
      const st = String(ev.state || "ACTIVE").toUpperCase();
      if (st === "DELETED") continue;
      const sq = extractChatEventSeq(ev, true);
      if (sq <= 0 || sq <= prevCursor) continue;
      const mid = extractEventId(ev);
      if (mid && (w.seenIds.has(mid) || hasProcessedId(mid))) continue;
      const evName = String(ev.event_name || ev.event || ev.role || "").toLowerCase();
      const isPres =
        evName === "delta.presentation" ||
        Boolean(ev.data && (ev.data.audio || ev.data.images || ev.data.image || ev.data.video)) ||
        Boolean(ev.payload && ev.payload.data && (ev.payload.data.audio || ev.payload.data.images || ev.payload.data.image || ev.payload.data.video));
      const isAssistant = evName.includes("assistant") || Boolean(ev.author && ev.author.kind === "own_agent");
      if (!isPres && !isAssistant) continue;
      // NEVER capture a mid-stream assistant message from chat.history (display_text_ready: false)
      // or one actively streaming on the live WS — wait until it completes!
      if (isAssistant && (!isEventTextReady(ev) || (mid && w.activeStreamIds && w.activeStreamIds.has(mid)))) {
        hasUnreadyEvent = true;
        continue;
      }
      if (mid) {
        w.seenIds.add(mid);
        markProcessedId(mid);
      }
      indexWidgets(w.widgetMap, ev);
      const txt = isAssistant ? extractTextFromMessage(ev).trim() : "";
      const resolved = resolveWidgetsInText(txt, w.widgetMap, false);
      const mediaRes = extractResources(ev).filter(isLikelyMediaResource);
      const tsMs = extractEventTsMs(ev);
      const mediaItems = [];
      for (const res of mediaRes.slice(0, 10)) {
        try {
          const item = await fetchResourceItem(gw, res, null);
          if (item) mediaItems.push(item);
        } catch {}
      }
      if (sq > w.lastSeq) w.lastSeq = sq;
      if (tsMs > w.lastOccurredMs) w.lastOccurredMs = tsMs;
      if (resolved.text || mediaItems.length > 0 || resolved.options.length > 0) {
        caughtUp++;
        emitHost({
          type: "proactive",
          session_id: w.sessionId,
          group_id: w.groupId,
          source_id: mid || `hist_${w.sessionId}_${sq}`,
          seq: sq,
          text: resolved.text,
          media: mediaItems,
          options: resolved.options,
          occurred_at_ms: tsMs,
          catchup: true,
        });
      }
    }
    if (!hasUnreadyEvent && maxSeq > w.lastSeq) {
      w.lastSeq = maxSeq;
      emitHost({ type: "cursor", session_id: w.sessionId, group_id: w.groupId, seq: w.lastSeq });
    }
    if (maxTs > w.lastOccurredMs) w.lastOccurredMs = maxTs;
    return { caughtUp, cursor: w.lastSeq };
  }
  const ACTIVE_AGENT_CODES = new Set([
    "responding",
    "composing",
    "making_something",
    "working",
    "waiting_for_subagents",
    "compacting",
  ]);
  const TERMINAL_TASK_STATUSES = new Set([
    "completed",
    "interrupted",
    "errored",
    "shutdown",
  ]);

  function emitHost(payload) {
    try {
      if (typeof window.__museRpcEmit === "function") {
        window.__museRpcEmit(JSON.stringify(payload));
      }
    } catch {}
  }

  function isGatewayObject(v) {
    return Boolean(
      v &&
      typeof v === "object" &&
      typeof v.sendRequest === "function" &&
      typeof v.onEvent === "function" &&
      "gatewayUrl" in v &&
      "isReady" in v
    );
  }

  function resolveCurrentRoot(fiber) {
    if (!fiber || typeof fiber !== "object") return null;
    let root = fiber;
    let guard = 0;
    while (root.return && guard < 1000) {
      root = root.return;
      guard++;
    }
    if (root.stateNode && root.stateNode.current && typeof root.stateNode.current === "object") {
      return root.stateNode.current;
    }
    return null;
  }

  function bfsFiberForGateway(rootFiber, maxSteps = 6000) {
    if (!rootFiber || typeof rootFiber !== "object") return null;
    const queue = [rootFiber];
    let qi = 0;
    let fallback = null;
    while (qi < queue.length && qi < maxSteps) {
      const node = queue[qi++];
      if (!node || typeof node !== "object") continue;
      const val = node.memoizedProps && node.memoizedProps.value;
      if (isGatewayObject(val)) {
        if (val.isReady) return val;
        if (!fallback) fallback = val;
      }
      let child = node.child;
      while (child && queue.length < maxSteps) {
        queue.push(child);
        child = child.sibling;
      }
    }
    return fallback;
  }

  function scanFiberForGateway(startFiber, maxSteps = 6000) {
    if (!startFiber) return null;
    // 1. Always prefer React's authoritative committed tree (FiberRootNode.current) via BFS.
    //    Child DOM nodes can keep __reactFiber$ pointing at an alternate (stale) tree after
    //    <GatewayProvider> re-renders on WS reconnect, causing false isReady=false loops.
    const currentRoot = resolveCurrentRoot(startFiber);
    if (currentRoot) {
      const committedGw = bfsFiberForGateway(currentRoot, maxSteps);
      if (committedGw) return committedGw;
    }

    // 2. Fallback when FiberRootNode.current is unavailable: walk upward checking both
    //    cur and cur.alternate, preferring an isReady=true gateway object.
    let cur = startFiber;
    let upSteps = 0;
    let fallback = null;
    while (cur && upSteps < 200) {
      const val = cur.memoizedProps && cur.memoizedProps.value;
      const altVal = cur.alternate && cur.alternate.memoizedProps && cur.alternate.memoizedProps.value;
      if (isGatewayObject(val) && val.isReady) return val;
      if (isGatewayObject(altVal) && altVal.isReady) return altVal;
      if (!fallback && isGatewayObject(val)) fallback = val;
      if (!fallback && isGatewayObject(altVal)) fallback = altVal;
      cur = cur.return;
      upSteps++;
    }
    if (fallback) return fallback;

    // 3. Final fallback: BFS from top ancestor (and its alternate)
    let root = startFiber;
    while (root.return) root = root.return;
    const gw = bfsFiberForGateway(root, maxSteps);
    if (gw && gw.isReady) return gw;
    const altGw = root.alternate ? bfsFiberForGateway(root.alternate, maxSteps) : null;
    if (altGw && altGw.isReady) return altGw;
    return gw || altGw || null;
  }

  function findGateway() {
    const seeds = [
      document,
      document.documentElement,
      document.getElementById("__next"),
      document.body,
      document.body && document.body.firstElementChild,
      document.querySelector('[role="log"]'),
      document.querySelector("main"),
      document.querySelector("textarea"),
    ].filter(Boolean);
    const seenRoots = new Set();
    const seenFibers = new Set();
    let fallbackGw = null;
    for (const el of seeds) {
      for (const k of Object.keys(el)) {
        if (k.startsWith("__reactContainer$") || k.startsWith("__reactFiber$")) {
          const f = el[k];
          if (!f || seenFibers.has(f)) continue;
          seenFibers.add(f);
          const curRoot = resolveCurrentRoot(f);
          if (curRoot) {
            if (seenRoots.has(curRoot)) continue;
            seenRoots.add(curRoot);
          }
          const gw = scanFiberForGateway(f);
          if (gw) {
            if (gw.isReady) {
              cachedGw = gw;
              return gw;
            }
            if (!fallbackGw) fallbackGw = gw;
          }
        }
      }
    }
    if (fallbackGw) {
      cachedGw = fallbackGw;
      return fallbackGw;
    }
    return cachedGw;
  }

  async function requireReadyGateway(bridge, timeoutMs = 35000) {
    let gw = findGateway();
    if (gw && gw.isReady) return gw;
    const st = await bridge.ensureReady(timeoutMs);
    gw = findGateway();
    if (!gw || !gw.isReady) {
      const stateStr = (st && st.connectionState) || (gw && gw.connectionState) || "missing";
      throw new Error(`[GATEWAY_NOT_READY] Muse gateway is not ready (state=${stateStr})`);
    }
    return gw;
  }

  function getDeviceId() {
    try {
      for (const k of ["hatch_device_id", "hatch_node_id", "muse_device_id", "device_id"]) {
        const v = localStorage.getItem(k);
        if (v && v.length >= 6) return v;
      }
    } catch {}
    if (!window.__museRpcDeviceId) {
      window.__museRpcDeviceId =
        (typeof crypto !== "undefined" && crypto.randomUUID)
          ? crypto.randomUUID()
          : ("web-" + Math.random().toString(36).slice(2, 12));
    }
    return window.__museRpcDeviceId;
  }

  function normalizeWorkspacePath(rawUri) {
    let u = String(rawUri || "").trim();
    if (!u) return "";
    if (/^sandbox:\/\//i.test(u)) {
      u = u.replace(/^sandbox:\/\//i, "");
    }
    if (/fileserver-read/i.test(u)) {
      try {
        const parsed = new URL(u, location.origin);
        const p = parsed.searchParams.get("path");
        if (p) u = p;
      } catch {}
    }
    const vmPathMatch = /\/(?:fs|media)\/raw\/(.+?)(?:\?|$)/i.exec(u);
    if (vmPathMatch) {
      try { u = decodeURIComponent(vmPathMatch[1]); } catch { u = vmPathMatch[1]; }
    }
    u = u.replace(/^\/+/, "");
    return u;
  }

  function inferKind(mime, nameOrPath) {
    const m = String(mime || "").toLowerCase();
    if (m.startsWith("image/")) return "image";
    if (m.startsWith("audio/")) return "audio";
    if (m.startsWith("video/")) return "video";
    const s = String(nameOrPath || "").toLowerCase();
    if (/\.(png|jpe?g|webp|gif|bmp)(\?|$)/i.test(s)) return "image";
    if (/\.(mp3|wav|ogg|m4a|opus|aac|flac)(\?|$)/i.test(s)) return "audio";
    if (/\.(mp4|webm|mov)(\?|$)/i.test(s)) return "video";
    return "file";
  }

  function isLikelyMediaResource(res) {
    if (!res || typeof res !== "object") return false;
    const rk = String(res.kind || res.type || "").toLowerCase();
    if (rk === "citation") return false;
    const meta = (res.metadata && typeof res.metadata === "object") ? res.metadata : {};
    const uri = String(res.path || res.uri || meta.path || res.url || (res.variants && res.variants.original) || "").trim();
    const label = String(res.label || res.name || meta.filename || "").trim();
    const mime = String(res.mime || res.mime_type || meta.mime_type || res.content_type || "").toLowerCase();
    if (!uri) return false;
    if (mime.startsWith("image/") || mime.startsWith("audio/") || mime.startsWith("video/")) {
      return !mime.includes("svg");
    }
    if (MEDIA_EXT_RE.test(uri) || MEDIA_EXT_RE.test(label)) return true;
    if (NON_MEDIA_EXT_RE.test(uri) || NON_MEDIA_EXT_RE.test(label)) return false;
    if (rk.includes("audio") || rk.includes("image") || rk.includes("video")) return true;
    return false;
  }

  function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => {
        const s = String(fr.result || "");
        const idx = s.indexOf(",");
        resolve(idx >= 0 ? s.slice(idx + 1) : s);
      };
      fr.onerror = () => reject(fr.error || new Error("FileReader failed"));
      fr.readAsDataURL(blob);
    });
  }

  function extractWidgets(obj) {
    if (!obj || typeof obj !== "object") return [];
    const rawLists = [];
    if (Array.isArray(obj.widgets)) rawLists.push(obj.widgets);
    if (obj.payload && typeof obj.payload === "object" && Array.isArray(obj.payload.widgets)) {
      rawLists.push(obj.payload.widgets);
    }
    const out = [];
    for (const list of rawLists) {
      for (const w of list) {
        if (!w || typeof w !== "object") continue;
        const wid = String(w.widget_id || w.widgetId || w.id || "").trim();
        if (!wid) continue;
        const kind = String(w.kind || w.type || "").trim().toLowerCase();
        const data = (w.data && typeof w.data === "object") ? w.data : {};
        const opts = [];
        if (Array.isArray(data.options)) {
          for (const o of data.options) {
            if (typeof o === "string" && o.trim()) {
              opts.push(o.trim());
            } else if (o && typeof o === "object") {
              const lbl = String(o.label || o.text || o.title || o.value || "").trim();
              if (lbl) opts.push(lbl);
            }
          }
        }
        out.push({
          widget_id: wid,
          kind,
          options: opts,
          fallback_text: String(w.fallback_text || w.fallbackText || "").trim(),
          display_text: String(w.display_text || w.displayText || "").trim(),
        });
      }
    }
    return out;
  }

  function indexWidgets(widgetMap, obj) {
    if (!widgetMap) return;
    for (const w of extractWidgets(obj)) {
      widgetMap.set(w.widget_id, w);
    }
  }

  function findMissingWidgetIds(rawText, widgetMap) {
    const s = String(rawText || "");
    if (!s.includes("[[hatch_widget:")) return [];
    const missing = [];
    HATCH_WIDGET_RE.lastIndex = 0;
    let m;
    while ((m = HATCH_WIDGET_RE.exec(s)) !== null) {
      const wid = String(m[1] || "").trim();
      if (wid && (!widgetMap || !widgetMap.has(wid)) && !missing.includes(wid)) {
        missing.push(wid);
      }
    }
    return missing;
  }

  async function ensureWidgetsLoaded(gw, sessionId, rawText, widgetMap, signal = null) {
    const missing = findMissingWidgetIds(rawText, widgetMap);
    if (!missing.length || !gw || !gw.isReady || !sessionId) return;
    try {
      const hist = await withTimeout(
        gw.sendRequest("chat.history", { limit: 10, session_id: sessionId }),
        5000,
        signal
      );
      for (const ev of extractHistoryEvents(hist)) {
        indexWidgets(widgetMap, ev);
      }
    } catch {}
  }

  function resolveWidgetsInText(rawText, widgetMap, inlineOptions = false) {
    const s = String(rawText || "");
    if (!s.includes("[[hatch_widget:")) {
      return { text: s.trim(), options: [] };
    }
    const options = [];
    const seenOpt = new Set();
    const replaced = s.replace(HATCH_WIDGET_RE, (_, rawId) => {
      const wid = String(rawId || "").trim();
      const w = widgetMap ? widgetMap.get(wid) : null;
      if (!w) return "";
      if (w.options && w.options.length > 0) {
        for (const opt of w.options) {
          if (!seenOpt.has(opt)) {
            seenOpt.add(opt);
            options.push(opt);
          }
        }
        if (inlineOptions) {
          return w.fallback_text || w.options.map((o) => `- ${o}`).join("\n");
        }
        return "";
      }
      return w.fallback_text || w.display_text || "";
    });
    const cleaned = replaced
      .replace(/[ \t]+\n/g, "\n")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
    return { text: cleaned, options };
  }

  function isEventTextReady(ev) {
    if (!ev || typeof ev !== "object") return true;
    if (ev.display_text_ready === false) return false;
    if (ev.payload && typeof ev.payload === "object" && ev.payload.display_text_ready === false) return false;
    const st = String(ev.status || (ev.payload && ev.payload.status) || "").trim().toLowerCase();
    if (st === "streaming" || st === "in_progress" || st === "running" || st === "pending") return false;
    return true;
  }

  function extractTextFromMessage(msg) {
    if (!msg || typeof msg !== "object") return "";
    if (typeof msg.display_text === "string" && msg.display_text.trim()) return msg.display_text;
    const p = msg.payload;
    if (typeof p === "string" && p.trim()) return p;
    if (p && typeof p === "object") {
      if (typeof p.content === "string" && p.content.trim()) return p.content;
      if (typeof p.text === "string" && p.text.trim()) return p.text;
      if (Array.isArray(p.items)) {
        const joined = p.items
          .map((it) => (it && typeof it.text === "string" ? it.text : ""))
          .filter(Boolean)
          .join("\n");
        if (joined.trim()) return joined;
      }
    }
    if (typeof msg.text === "string" && msg.text.trim()) return msg.text;
    if (typeof msg.content === "string" && msg.content.trim()) return msg.content;
    return "";
  }

  function extractResources(obj) {
    if (!obj || typeof obj !== "object") return [];
    const list = [];
    const pushNormalized = (item, forcedKind = "") => {
      if (!item || typeof item !== "object" || item.missing) return;
      const meta = (item.metadata && typeof item.metadata === "object") ? item.metadata : {};
      const variants = (item.variants && typeof item.variants === "object")
        ? item.variants
        : (meta.variants && typeof meta.variants === "object" ? meta.variants : null);
      const pathVal = String(item.path || item.uri || meta.path || "").trim();
      const urlVal = String(item.url || (variants && variants.original) || "").trim();
      if (!pathVal && !urlVal) return;
      list.push({
        kind: forcedKind || String(item.kind || item.type || ""),
        path: pathVal,
        uri: pathVal || urlVal,
        url: urlVal,
        label: String(item.label || item.name || meta.filename || "").trim(),
        mime: String(item.mime || item.mime_type || meta.mime_type || item.content_type || "").trim(),
        variants,
      });
    };

    // 1. Standard message.assistant resource arrays
    for (const key of ["resources", "attachments", "files", "media", "images"]) {
      if (Array.isArray(obj[key])) {
        const fk = key === "images" ? "image" : "";
        for (const it of obj[key]) pushNormalized(it, fk);
      }
      if (obj.payload && Array.isArray(obj.payload[key])) {
        const fk = key === "images" ? "image" : "";
        for (const it of obj.payload[key]) pushNormalized(it, fk);
      }
    }

    // 2. delta.presentation payloads (primary path for hatch-chat-attachment-presentation-audio & -image!)
    const pData = (obj.data && typeof obj.data === "object")
      ? obj.data
      : (obj.payload && obj.payload.data && typeof obj.payload.data === "object" ? obj.payload.data : null);
    if (pData) {
      const pKind = String(obj.kind || (obj.payload && obj.payload.kind) || "").toLowerCase();
      if (pData.audio && typeof pData.audio === "object") {
        pushNormalized(pData.audio, "audio");
      }
      if (Array.isArray(pData.audios)) {
        for (const it of pData.audios) pushNormalized(it, "audio");
      }
      if (Array.isArray(pData.images)) {
        for (const it of pData.images) pushNormalized(it, "image");
      }
      if (pData.image && typeof pData.image === "object") {
        pushNormalized(pData.image, "image");
      }
      if (pData.video && typeof pData.video === "object") {
        pushNormalized(pData.video, "video");
      }
      if (Array.isArray(pData.videos)) {
        for (const it of pData.videos) pushNormalized(it, "video");
      }
      if (pData.file && typeof pData.file === "object") {
        pushNormalized(pData.file, pKind);
      }
      if (Array.isArray(pData.files)) {
        for (const it of pData.files) pushNormalized(it, pKind);
      }
    }
    return list;
  }

  function extractHistoryEvents(hist) {
    if (!hist) return [];
    if (Array.isArray(hist)) return hist;
    for (const k of ["chat_events", "messages", "events", "items"]) {
      if (Array.isArray(hist[k])) return hist[k];
    }
    return [];
  }

  async function fetchResourceItem(gw, res, signal = null) {
    const rawPath = String(res.path || "").trim();
    const rawUrl = String(res.url || (res.variants && res.variants.original) || "").trim();
    const rawUri = rawPath || String(res.uri || "").trim() || rawUrl;
    if (!rawUri || (signal && signal.aborted)) return null;
    const label = String(res.label || res.name || rawUri.split("/").pop() || "media").split("?")[0];
    const hintedMime = String(res.mime || res.mime_type || res.content_type || "").split(";")[0].trim().toLowerCase();
    const hintedKind = String(res.kind || "").toLowerCase();
    if (hintedMime.includes("svg") || hintedMime.startsWith("text/html")) return null;

    const looksVmUrl = (u) => /\/(?:fs|media)\/raw\//i.test(u) || /^sandbox:\/\//i.test(u);
    const directUrl = rawUrl && /^https?:\/\//i.test(rawUrl) && !looksVmUrl(rawUrl) ? rawUrl : "";
    const wsCandidate = rawPath && !/^https?:\/\//i.test(rawPath)
      ? rawPath
      : (looksVmUrl(rawUri) ? rawUri : (!/^https?:\/\//i.test(rawUri) ? rawUri : ""));

    // 1. Prefer direct workspace Noise fetch via fs.raw (handles sandbox://workspace/... for audio & images)
    if (wsCandidate) {
      const wsPath = normalizeWorkspacePath(wsCandidate);
      if (wsPath) {
        let oversized = false;
        try {
          const blob = await withTimeout(gw.sendRequest("fs.raw", { path: wsPath }), 30000, signal);
          if (blob instanceof Blob) {
            if (blob.size > MEDIA_CAP) {
              oversized = true;
            } else if (blob.size > 0) {
              const mime = (blob.type || hintedMime || "").split(";")[0].trim().toLowerCase();
              if (mime.includes("svg") || mime.startsWith("text/html")) return null;
              const data_b64 = await blobToBase64(blob);
              const k = (hintedKind === "audio" || hintedKind === "image" || hintedKind === "video")
                ? hintedKind : inferKind(mime, label || wsPath);
              return { kind: k, mime: mime || (k === "audio" ? "audio/mpeg" : "application/octet-stream"), name: label, data_b64 };
            }
          }
        } catch {}
        if (oversized || (signal && signal.aborted)) return null;
        try {
          const chunks = [];
          let offset = 0;
          let total = 0;
          for (let step = 0; step < 26; step++) {
            if (signal && signal.aborted) return null;
            const part = await withTimeout(gw.sendRequest("fs.read", { path: wsPath, offset, len: 1048576 }), 20000, signal);
            if (!part || !part.data_base64) break;
            const bin = atob(part.data_base64);
            const arr = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
            chunks.push(arr);
            total += arr.length;
            offset += Number(part.len || arr.length);
            if (part.eof || total > MEDIA_CAP) break;
          }
          if (total > 0 && total <= MEDIA_CAP) {
            const blob = new Blob(chunks, { type: hintedMime || "application/octet-stream" });
            const data_b64 = await blobToBase64(blob);
            const k = (hintedKind === "audio" || hintedKind === "image" || hintedKind === "video")
              ? hintedKind : inferKind(hintedMime, label || wsPath);
            return { kind: k, mime: hintedMime || (k === "audio" ? "audio/mpeg" : "application/octet-stream"), name: label, data_b64 };
          }
        } catch {}
      }
    }

    // 2. HTTPS URL: try browser-context fetch (with cookies) first, then fall back to source_url
    const fetchUrl = directUrl || (/^https?:\/\//i.test(rawUri) ? rawUri : "");
    if (!fetchUrl || (signal && signal.aborted)) return null;
    try {
      const fAc = new AbortController();
      const onPA = () => fAc.abort();
      if (signal) signal.addEventListener("abort", onPA, { once: true });
      const fTid = setTimeout(() => fAc.abort(), 25000);
      try {
        const resp = await fetch(fetchUrl, {
          credentials: fetchUrl.startsWith(location.origin) ? "include" : "omit",
          signal: fAc.signal,
        });
        if (resp.ok) {
          const blob = await resp.blob();
          if (blob && blob.size > 0 && blob.size <= MEDIA_CAP) {
            const mime = (blob.type || hintedMime || "").split(";")[0].trim().toLowerCase();
            if (!mime.includes("svg") && !mime.startsWith("text/html")) {
              const data_b64 = await blobToBase64(blob);
              const k = (hintedKind === "audio" || hintedKind === "image" || hintedKind === "video")
                ? hintedKind : inferKind(mime, label || fetchUrl);
              return { kind: k, mime: mime || (k === "audio" ? "audio/mpeg" : "application/octet-stream"), name: label, data_b64 };
            }
          }
        }
      } finally {
        clearTimeout(fTid);
        if (signal) signal.removeEventListener("abort", onPA);
      }
    } catch {}
    const k = (hintedKind === "audio" || hintedKind === "image" || hintedKind === "video")
      ? hintedKind : inferKind(hintedMime, label || fetchUrl);
    return { kind: k, mime: hintedMime, name: label, source_url: fetchUrl };
  }

  window.__museRpcBridge = {
    async checkAuth() {
      try {
        const resp = await fetch("/api/auth/check", { method: "POST", credentials: "include" });
        if (!resp.ok) return { ok: false, status: resp.status };
        const j = await resp.json();
        return {
          ok: Boolean(j && j.ok),
          outcome: (j && j.outcome) || "",
          hasToken: Boolean(j && j.access_token),
        };
      } catch (e) {
        return { ok: false, error: String(e) };
      }
    },

    async wakeVm() {
      try {
        const resp = await fetch("/api/hatch/vm/wake", { method: "POST", credentials: "include" });
        return { ok: resp.ok, status: resp.status };
      } catch (e) {
        return { ok: false, error: String(e) };
      }
    },

    status() {
      const gw = findGateway();
      return {
        url: location.href,
        hasGateway: Boolean(gw),
        isReady: Boolean(gw && gw.isReady),
        connectionState: gw ? String(gw.connectionState || "") : "missing",
        vmName: gw ? String(gw.vmName || "") : "",
      };
    },

    async keepalive() {
      const gw = findGateway();
      if (gw && gw.isReady) {
        return {
          ok: true,
          isReady: true,
          hasGateway: true,
          connectionState: String(gw.connectionState || "connected"),
          vmName: String(gw.vmName || ""),
        };
      }
      try { await this.wakeVm(); } catch {}
      if (gw && typeof gw.ensureLiveConnection === "function") {
        try { gw.ensureLiveConnection(); } catch {}
      }
      await new Promise((r) => setTimeout(r, 800));
      const gw2 = findGateway();
      return {
        ok: Boolean(gw2 && gw2.isReady),
        isReady: Boolean(gw2 && gw2.isReady),
        hasGateway: Boolean(gw2),
        connectionState: gw2 ? String(gw2.connectionState || "") : "missing",
        vmName: gw2 ? String(gw2.vmName || "") : "",
      };
    },

    async ensureReady(timeoutMs = 35000) {
      const start = Date.now();
      const deadline = start + Number(timeoutMs || 35000);
      let lastEnsureAt = 0;
      let wakeCount = 0;
      while (Date.now() < deadline) {
        const now = Date.now();
        const gw = findGateway();
        if (gw && gw.isReady) {
          return {
            ok: true,
            isReady: true,
            hasGateway: true,
            connectionState: String(gw.connectionState || "connected"),
            vmName: String(gw.vmName || ""),
          };
        }
        // Trigger VM wake at t=0 and retry once after 12s if still not ready
        if (wakeCount === 0 || (wakeCount === 1 && now - start >= 12000)) {
          wakeCount++;
          try { await this.wakeVm(); } catch {}
        }
        const gwAfterWake = findGateway();
        if (gwAfterWake) {
          if (gwAfterWake.isReady) {
            return {
              ok: true,
              isReady: true,
              hasGateway: true,
              connectionState: String(gwAfterWake.connectionState || "connected"),
              vmName: String(gwAfterWake.vmName || ""),
            };
          }
          if (typeof gwAfterWake.ensureLiveConnection === "function" && now - lastEnsureAt >= 6000) {
            lastEnsureAt = now;
            try { gwAfterWake.ensureLiveConnection(); } catch {}
          }
        }
        await new Promise((r) => setTimeout(r, 300));
      }
      const gw = findGateway();
      return {
        ok: Boolean(gw && gw.isReady),
        isReady: Boolean(gw && gw.isReady),
        hasGateway: Boolean(gw),
        connectionState: gw ? String(gw.connectionState || "") : "missing",
        vmName: gw ? String(gw.vmName || "") : "",
      };
    },

    async getIdentity() {
      const gw = await requireReadyGateway(this, 20000);
      const res = await gw.sendRequest("identity", {});
      return {
        name: String((res && (res.name || res.display_name || res.muse_name)) || "").trim(),
        vmName: String(gw.vmName || "").trim(),
      };
    },

    async listSessions() {
      const gw = await requireReadyGateway(this, 25000);
      const res = await gw.sendRequest("sessions.list", { include_peer_sidechats: true });
      const raw = Array.isArray(res) ? res : (Array.isArray(res && res.sessions) ? res.sessions : []);
      const sessions = raw
        .filter((s) => {
          if (!s || !s.session_id) return false;
          if (s.archived || s.deleted || s.is_deleted || s.deleted_at || s.archived_at) return false;
          const st = String(s.status || "").trim().toLowerCase();
          if (st === "deleted" || st === "archived" || st === "removed") return false;
          return true;
        })
        .map((s) => {
          const ts = Number(s.updated_at_ms || s.created_at_ms || 0) ||
            (s.updated_at ? Date.parse(s.updated_at) || 0 : 0) ||
            (s.created_at ? Date.parse(s.created_at) || 0 : 0);
          return {
            session_id: String(s.session_id),
            title: String(s.title || (s.is_primary ? "主聊天" : "") || "").trim(),
            snippet: String(s.snippet || "").trim().slice(0, 80),
            is_primary: Boolean(s.is_primary),
            is_thread: Boolean(s.is_thread),
            pinned: Boolean(s.pinned),
            channel: String(s.channel || ""),
            can_send_messages: s.can_send_messages !== false,
            updated_at_ms: ts,
          };
        })
        .sort((a, b) => (Number(b.pinned) - Number(a.pinned)) || (b.updated_at_ms - a.updated_at_ms));
      return { sessions };
    },

    async ensureSubscribed(sessionId) {
      const gw = await requireReadyGateway(this, 15000);
      if (!sessionId) return { ok: true };
      const prevAc = idleSubAbortMap.get(sessionId);
      if (prevAc) {
        try { prevAc.abort(); } catch {}
        idleSubAbortMap.delete(sessionId);
      }
      if (idleSubAbortMap.size >= 24) {
        const oldestKey = idleSubAbortMap.keys().next().value;
        if (oldestKey) {
          try { idleSubAbortMap.get(oldestKey).abort(); } catch {}
          idleSubAbortMap.delete(oldestKey);
        }
      }
      const subAc = new AbortController();
      idleSubAbortMap.set(sessionId, subAc);
      let afterChatSeq = 0;
      try {
        const h = await withTimeout(
          gw.sendRequest("chat.history", { limit: 1, session_id: sessionId }),
          3000,
          subAc.signal
        );
        if (h && typeof h === "object") {
          afterChatSeq = Number(h.transcript_revision || h.latest_seq || h.last_seq || h.max_seq || 0) || 0;
          for (const m of extractHistoryEvents(h)) {
            const sq = Number((m && (m.chat_event_seq || m.seq || m.event_seq)) || 0) || 0;
            if (sq > afterChatSeq) afterChatSeq = sq;
          }
        }
      } catch {}
      const afterStreamSeq = afterChatSeq;
      try {
        await Promise.race([
          gw.sendRequest(
            "chat.subscribe",
            {
              after_stream_seq: afterStreamSeq,
              after_chat_event_seq: afterChatSeq,
              capabilities: [],
              session_id: sessionId,
            },
            { signal: subAc.signal, subscriptionTag: "groupai-idle-" + sessionId }
          ),
          new Promise((r) => setTimeout(r, 3000)),
        ]);
      } catch {}
      return { ok: true };
    },

    async syncWatchedSessions(entries = []) {
      const gw = await requireReadyGateway(this, 20000);
      ensureWatchListeners(gw);
      const desired = new Map();
      for (const it of Array.isArray(entries) ? entries : []) {
        if (!it || typeof it !== "object") continue;
        const sid = String(it.session_id || "").trim();
        const gid = String(it.group_id || "").trim();
        if (!sid || !gid) continue;
        desired.set(sid, {
          session_id: sid,
          group_id: gid,
          last_seq: Number(it.last_seq || 0) || 0,
        });
      }
      for (const [sid, w] of [...watchedSessions.entries()]) {
        if (!desired.has(sid)) {
          if (w.presFlushTimer) {
            clearTimeout(w.presFlushTimer);
            w.presFlushTimer = null;
          }
          if (w.subAc) {
            try { w.subAc.abort(); } catch {}
          }
          watchedSessions.delete(sid);
        }
      }
      let totalCaughtUp = 0;
      for (const [sid, spec] of desired.entries()) {
        let w = watchedSessions.get(sid);
        if (!w) {
          w = {
            sessionId: sid,
            groupId: spec.group_id,
            lastSeq: spec.last_seq,
            lastOccurredMs: 0,
            subAc: null,
            seenIds: new Set(),
            curStreamKey: "",
            activeStreamIds: new Set(),
            msgStreaming: false,
            msgStartTs: new Map(),
            streamedByMsg: new Map(),
            seenChunks: new Map(),
            widgetMap: new Map(),
            pendingPresentations: [],
            presFlushTimer: null,
            emitQueue: Promise.resolve(),
          };
          watchedSessions.set(sid, w);
          const res = await catchUpWatchedSession(gw, w, w.lastSeq <= 0, 50);
          totalCaughtUp += res.caughtUp || 0;
          await startWatchSubscribe(gw, w);
        } else {
          w.groupId = spec.group_id;
          if (spec.last_seq > w.lastSeq) w.lastSeq = spec.last_seq;
          if (!w.subAc && (activeSessionCounts.get(sid) || 0) === 0) {
            await startWatchSubscribe(gw, w);
          }
        }
      }
      return { ok: true, watched: watchedSessions.size, caught_up: totalCaughtUp };
    },

    async pollWatchedSessions() {
      const gw = findGateway();
      if (!gw || !gw.isReady) return { ok: false, ready: false, caught_up: 0 };
      const gwChanged = watchGw !== gw;
      ensureWatchListeners(gw);
      let totalCaughtUp = 0;
      for (const w of [...watchedSessions.values()]) {
        if ((activeSessionCounts.get(w.sessionId) || 0) > 0) continue;
        const res = await catchUpWatchedSession(gw, w, w.lastSeq <= 0, 20);
        totalCaughtUp += res.caughtUp || 0;
        if (gwChanged || !w.subAc) {
          await startWatchSubscribe(gw, w);
        }
      }
      return { ok: true, ready: true, caught_up: totalCaughtUp };
    },

    async createSession(title = "") {
      const gw = await requireReadyGateway(this, 25000);
      const sessionId =
        (typeof crypto !== "undefined" && crypto.randomUUID)
          ? crypto.randomUUID()
          : ("thread-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10));
      const cleanTitle = String(title || "").trim();
      try {
        await gw.sendRequest("session.start", {
          session_id: sessionId,
          ...(cleanTitle ? { title: cleanTitle } : {}),
        });
      } catch {
        // Muse frontend also creates threads lazily on first chat.stream with client-generated UUID
      }
      return {
        session_id: sessionId,
        title: cleanTitle || "新建群聊会话",
        is_primary: false,
        is_thread: true,
        updated_at_ms: Date.now(),
      };
    },

    async cancelTurn(sessionId = "", taskId = "") {
      const targetSid = String(sessionId || "").trim();
      const targetTid = String(taskId || "").trim();
      const cancelSids = new Set();
      if (targetTid) {
        const t = activeTurns.get(targetTid);
        if (t) {
          if (t.sessionId) cancelSids.add(t.sessionId);
          t.cancel();
        }
        if (targetSid) cancelSids.add(targetSid);
      } else if (targetSid) {
        cancelSids.add(targetSid);
        for (const t of [...activeTurns.values()]) {
          if (t.sessionId === targetSid) t.cancel();
        }
      } else {
        for (const t of [...activeTurns.values()]) {
          if (t.sessionId) cancelSids.add(t.sessionId);
          t.cancel();
        }
      }
      const gw = findGateway();
      if (gw && gw.isReady) {
        const sids = cancelSids.size > 0 ? [...cancelSids] : ((!targetTid && !targetSid) ? [""] : []);
        let lastErr = null;
        for (const sid of sids) {
          try {
            await gw.sendRequest("chat.cancel", sid ? { session_id: sid } : {});
          } catch (e) {
            lastErr = e;
          }
        }
        if (lastErr) return { ok: false, error: String(lastErr) };
        return { ok: true };
      }
      return { ok: true };
    },

    async getApprovals(opts = {}) {
      const gw = findGateway();
      if (!gw || !gw.isReady) {
        return { ok: true, ready: false, pending: cachedPendingApprovals };
      }
      ensureApprovalSubscription(gw);
      const shouldFetch = Boolean(opts && opts.refresh) || approvalsReceivedAt === 0 || (Date.now() - approvalsReceivedAt > 15000);
      if (shouldFetch) {
        await refreshApprovalsNow(gw, 8000);
      }
      return { ok: true, ready: true, pending: cachedPendingApprovals, updated_at: approvalsReceivedAt };
    },

    async decideApproval(opts = {}) {
      const approvalId = String((opts && (opts.approval_id || opts.approvalId)) || "").trim();
      const decision = String((opts && opts.decision) || "").trim();
      const alwaysScope = String((opts && (opts.always_scope || opts.alwaysScope)) || "").trim();
      const reason = String((opts && opts.reason) || "").trim();
      if (!approvalId) return { ok: false, error: "approval_id required" };
      if (!ALLOWED_DECISIONS.has(decision)) return { ok: false, error: `unsupported decision: ${decision}` };

      const gw = await requireReadyGateway(this, 15000);
      ensureApprovalSubscription(gw);
      const body = { approval_id: approvalId, decision };
      if ((decision === "allow_always" || decision === "deny_always") && alwaysScope) {
        body.always_scope = alwaysScope;
        if (decision === "allow_always") body.allow_always_scope = alwaysScope;
      }
      if (reason) body.reason = reason;

      const resp = await withTimeout(gw.sendRequest("egress.approval.decide", body), 15000);
      await refreshApprovalsNow(gw, 8000);
      return {
        ok: true,
        approval: (resp && resp.approval) ? resp.approval : null,
        pending: cachedPendingApprovals,
      };
    },

    async runTurn(opts) {
      const sessionId = String((opts && opts.sessionId) || "").trim();
      const promptText = String((opts && opts.prompt) || "");
      const taskId = String((opts && opts.taskId) || "");
      const needsHandoff = Boolean(opts && opts.needsHandoff);
      const blockStartTag = String((opts && opts.blockStartTag) || "").trim();
      const blockEndTag = String((opts && opts.blockEndTag) || "").trim();
      const hasExpectedBlock = buildBlockMatcher(blockStartTag, blockEndTag);
      const pendingTitle = String((opts && opts.renameTitle) || "").trim();
      if (!sessionId) throw new Error("未选择该账号的会话（session_id 为空）");

      let cancelled = false;
      let turnResolved = false;
      const ac = new AbortController();
      let subAc = new AbortController();
      let resolveTurn = null;
      let finishTimer = null;
      const cancelFinishTimer = () => {
        if (finishTimer) { clearTimeout(finishTimer); finishTimer = null; }
      };
      const turnNonce = `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
      const turnKey = taskId || `${sessionId}_${turnNonce}`;
      const turnHandle = {
        turnKey,
        sessionId,
        taskId,
        cancel() {
          cancelled = true;
          try { ac.abort(); } catch {}
          try { subAc.abort(); } catch {}
          cancelFinishTimer();
          if (resolveTurn) resolveTurn();
        },
      };
      activeTurns.set(turnKey, turnHandle);
      activeSessionCounts.set(sessionId, (activeSessionCounts.get(sessionId) || 0) + 1);
      let unsubs = [];
      let hbTimer = null;
      let presFlushTimer = null;

      try {
      let gw = await requireReadyGateway(this, 35000);
      if (cancelled) return { cancelled: true, text: "", media: [] };

      // Abort any idle/watch subscription on this session so live delta events are never double-delivered
      // alongside turnSubTag/turnStreamTag.
      const idleAc = idleSubAbortMap.get(sessionId);
      if (idleAc) {
        try { idleAc.abort(); } catch {}
        idleSubAbortMap.delete(sessionId);
      }
      const watchedEntry = watchedSessions.get(sessionId);
      if (watchedEntry && watchedEntry.subAc) {
        try { watchedEntry.subAc.abort(); } catch {}
        watchedEntry.subAc = null;
      }

      // Snapshot latest chat_event_seq, stream_seq (scoped to websocketConnectionID!), occurred_at_ms, event IDs,
      // AND existing media resource keys before sending so neither chat.subscribe replay nor chat.history scans
      // can leak previous-turn media, while a WS reconnect (meta.seq rollback) NEVER drops live events!
      let beforeMaxChatSeq = 0;
      const prevStreamRec = sessionHighStreamSeq.get(sessionId);
      let beforeMaxStreamSeq = prevStreamRec ? (Number(prevStreamRec.seq || 0) || 0) : 0;
      let baselineWsId = prevStreamRec ? String(prevStreamRec.wsId || "") : "";
      let beforeMaxOccurredMs = 0;
      let latestSeenChatSeq = 0;
      let lastTurnOccurredMs = 0;
      let staleEventsDropped = 0;
      let beforeHistoryOk = false;
      const beforeEventIds = new Set();
      const beforeResourceKeys = new Set();

      const syncWsEpoch = (meta) => {
        const wsId = extractWsId(meta);
        if (!wsId) return "";
        if (baselineWsId && wsId !== baselineWsId) {
          // WebSocket reconnected to a new connection ID whose meta.seq counter may be lower than the old WS!
          baselineWsId = wsId;
          beforeMaxStreamSeq = 0;
        } else if (!baselineWsId) {
          baselineWsId = wsId;
        }
        return wsId;
      };

      const recordBaselineEvent = (ev, meta = null, isHistoryOrCommitted = true, recordOccurredTs = true) => {
        if (!ev || typeof ev !== "object") return;
        const cSeq = extractChatEventSeq(ev, isHistoryOrCommitted);
        if (cSeq > beforeMaxChatSeq) beforeMaxChatSeq = cSeq;
        if (cSeq > latestSeenChatSeq) latestSeenChatSeq = cSeq;
        const wsId = syncWsEpoch(meta);
        const sSeq = extractStreamSeq(ev, meta);
        if (sSeq > 0) {
          noteSessionStreamSeq(sessionId, sSeq, meta);
          if (!wsId || !baselineWsId || wsId === baselineWsId) {
            if (sSeq > beforeMaxStreamSeq) beforeMaxStreamSeq = sSeq;
          }
        }
        if (recordOccurredTs) {
          const tsMs = extractEventTsMs(ev, meta);
          if (tsMs > beforeMaxOccurredMs) beforeMaxOccurredMs = tsMs;
          if (tsMs > lastTurnOccurredMs) lastTurnOccurredMs = tsMs;
        }
        const mid = extractEventId(ev);
        if (mid) beforeEventIds.add(mid);
        for (const r of extractResources(ev)) {
          for (const k of resourceIdentityKeys(r)) beforeResourceKeys.add(k);
        }
      };

      try {
        const h0 = await gw.sendRequest("chat.history", { limit: 30, session_id: sessionId });
        beforeHistoryOk = true;
        if (h0 && typeof h0 === "object") {
          const rev = Number(h0.transcript_revision || h0.latest_seq || h0.last_seq || h0.max_seq || 0) || 0;
          if (rev > beforeMaxChatSeq) beforeMaxChatSeq = rev;
          if (rev > latestSeenChatSeq) latestSeenChatSeq = rev;
        }
        for (const m of extractHistoryEvents(h0)) {
          recordBaselineEvent(m, null, true, true);
        }
      } catch {}

      if (cancelled) return { cancelled: true, text: "", media: [] };
      const turnSubTag = `groupai-sub-${turnNonce}`;
      const turnStreamTag = `groupai-stream-${turnNonce}`;

      // Multi-message accumulation + real-time per-bubble streaming:
      // Each committed message.assistant and delta.presentation is emitted immediately as its own bubble
      // while full combined text is still retained for collab handoff extraction at turn completion.
      const msgOrder = [];
      const streamedByMsg = new Map();
      const msgStartTs = new Map();
      const seenTextDeltaKeys = new Map();
      const committedByMsg = new Map();
      const turnEmittedIds = new Set();
      const turnEmittedMediaKeys = new Set();
      const turnWidgets = new Map();
      const activeStreamIds = new Set();
      const pendingPresentations = [];
      let bubbleQueue = Promise.resolve();
      let emittedBubbleCount = 0;
      let emittedMediaCount = 0;
      let syntheticMsgSeq = 0;
      let currentStreamMsgKey = "";
      let assistantMsgId = "";
      let sentMsgId = "";
      let rootAgentId = "";
      let rootTaskId = "";
      let lastMsgDoneStatus = "";
      let taskTerminalStatus = "";
      let streamSent = false;
      let turnStartedAtMs = Date.now();
      let sawActivity = false;
      let sawAssistantMsg = false;
      let sawPresentation = false;
      let sawAgentStatus = false;
      let sawBusyAgentStatus = false;
      let sawIdleAfterBusy = false;
      let agentActive = false;
      let awaitingApproval = false;
      let msgStreaming = false;
      let activeTools = 0;
      let lastEmitAt = 0;
      let lastLiveEventAt = 0;
      let reconciledByHistory = false;
      const resourceMap = new Map();

      const queueLiveBubble = ({ sourceId = "", seq = 0, text = "", resources = [], occurredAtMs = 0 }) => {
        const src = String(sourceId || "").trim();
        const cleanText = String(text || "").trim();
        if (src && turnEmittedIds.has(src)) return;
        const freshRes = [];
        for (const r of resources || []) {
          if (!isLikelyMediaResource(r)) continue;
          const ck = canonicalResourceKey(r);
          if (!ck || turnEmittedMediaKeys.has(ck)) continue;
          turnEmittedMediaKeys.add(ck);
          freshRes.push(r);
        }
        if (!cleanText && !freshRes.length) return;
        const finalSrc = src || `bubble_${turnNonce}_${++syntheticMsgSeq}`;
        turnEmittedIds.add(finalSrc);
        markProcessedId(finalSrc);
        const w = watchedSessions.get(sessionId);
        if (w) w.seenIds.add(finalSrc);
        const seqVal = Number(seq || 0) || latestSeenChatSeq || 0;
        const oms = Number(occurredAtMs || 0) || 0;
        if (oms > lastTurnOccurredMs) lastTurnOccurredMs = oms;
        bubbleQueue = bubbleQueue.then(async () => {
          if (cancelled) return;
          const curGw = findGateway() || gw;
          if (cleanText && cleanText.includes("[[hatch_widget:")) {
            await ensureWidgetsLoaded(curGw, sessionId, cleanText, turnWidgets, ac.signal);
          }
          const resolved = resolveWidgetsInText(cleanText, turnWidgets, false);
          const fetchedMedia = [];
          if (freshRes.length > 0) {
            emitProgress("capturing_media", true, false);
            for (const res of freshRes.slice(0, 10)) {
              if (cancelled) return;
              try {
                const item = await fetchResourceItem(curGw, res, ac.signal);
                if (item) fetchedMedia.push(item);
              } catch {}
            }
          }
          if (cancelled || (!resolved.text && !fetchedMedia.length && !resolved.options.length)) return;
          emittedBubbleCount++;
          emittedMediaCount += fetchedMedia.length;
          emitHost({
            type: "bubble",
            task_id: taskId,
            session_id: sessionId,
            source_id: finalSrc,
            seq: seqVal,
            text: resolved.text,
            media: fetchedMedia,
            options: resolved.options,
            occurred_at_ms: oms,
          });
        }).catch(() => {});
      };

      const flushPendingPresentations = () => {
        if (presFlushTimer) {
          clearTimeout(presFlushTimer);
          presFlushTimer = null;
        }
        const items = pendingPresentations.splice(0);
        for (const item of items) {
          queueLiveBubble(item);
        }
      };

      const isStaleLiveEvent = (ev, meta, isDelta = true) => {
        const wsId = syncWsEpoch(meta);
        const sSeq = extractStreamSeq(ev, meta);
        if (sSeq > 0) noteSessionStreamSeq(sessionId, sSeq, meta);
        const cSeq = extractChatEventSeq(ev, !isDelta);
        if (cSeq > latestSeenChatSeq) latestSeenChatSeq = cSeq;
        if (beforeMaxChatSeq > 0 && cSeq > 0 && cSeq <= beforeMaxChatSeq) {
          staleEventsDropped++;
          return true;
        }
        const mid = extractEventId(ev);
        if (mid && beforeEventIds.has(mid)) {
          staleEventsDropped++;
          return true;
        }
        const evTsMs = extractEventTsMs(ev, meta);
        const clearlyFreshByTs =
          evTsMs > 0 &&
          evTsMs >= turnStartedAtMs - 5000 &&
          (beforeMaxOccurredMs === 0 || evTsMs > beforeMaxOccurredMs);
        if (
          !clearlyFreshByTs &&
          beforeMaxStreamSeq > 0 &&
          sSeq > 0 &&
          sSeq <= beforeMaxStreamSeq &&
          (!wsId || !baselineWsId || wsId === baselineWsId)
        ) {
          staleEventsDropped++;
          return true;
        }
        if (evTsMs > 0) {
          if (beforeMaxOccurredMs > 0 && evTsMs <= beforeMaxOccurredMs) {
            staleEventsDropped++;
            return true;
          }
          if (beforeMaxOccurredMs === 0 && evTsMs < turnStartedAtMs - 60000) {
            staleEventsDropped++;
            return true;
          }
          if (evTsMs > lastTurnOccurredMs) lastTurnOccurredMs = evTsMs;
        }
        return false;
      };

      const ensureMsgKey = (mid) => {
        const key = String(mid || "").trim() || currentStreamMsgKey || `anon_${++syntheticMsgSeq}`;
        if (!msgOrder.includes(key)) msgOrder.push(key);
        return key;
      };

      const appendStreamed = (mid, delta, chunkSeq = 0, streamSeq = 0) => {
        if (!delta) return;
        const key = ensureMsgKey(mid);
        currentStreamMsgKey = key;
        const dedupId = chunkSeq > 0 ? `c:${chunkSeq}` : (streamSeq > 0 ? `s:${streamSeq}` : "");
        if (dedupId) {
          let seen = seenTextDeltaKeys.get(key);
          if (!seen) {
            seen = new Set();
            seenTextDeltaKeys.set(key, seen);
          }
          if (seen.has(dedupId)) return;
          seen.add(dedupId);
        }
        streamedByMsg.set(key, (streamedByMsg.get(key) || "") + delta);
      };

      const setCommitted = (mid, text) => {
        const clean = String(text || "").trim();
        if (!clean) return;
        // Migrate any matching anonymous streamed slot (even if delta.message_done already cleared currentStreamMsgKey)
        if (mid && !committedByMsg.has(mid)) {
          let migrateKey = "";
          if (currentStreamMsgKey && currentStreamMsgKey.startsWith("anon_")) {
            migrateKey = currentStreamMsgKey;
          } else {
            for (const k of msgOrder) {
              if (!k.startsWith("anon_") || committedByMsg.has(k)) continue;
              const st = (streamedByMsg.get(k) || "").trim();
              if (!st || st === clean || clean.includes(st) || st.includes(clean)) {
                migrateKey = k;
                break;
              }
            }
          }
          if (migrateKey) {
            const anonIdx = msgOrder.indexOf(migrateKey);
            if (anonIdx >= 0 && !msgOrder.includes(mid)) {
              msgOrder[anonIdx] = mid;
            }
            if (turnEmittedIds.has(migrateKey)) {
              turnEmittedIds.add(mid);
              markProcessedId(mid);
              const wMig = watchedSessions.get(sessionId);
              if (wMig) wMig.seenIds.add(mid);
            }
            streamedByMsg.delete(migrateKey);
            if (currentStreamMsgKey === migrateKey) currentStreamMsgKey = mid;
          }
        }
        const key = ensureMsgKey(mid);
        committedByMsg.set(key, clean);
      };

      const getCombinedText = () => {
        const committedList = [];
        for (const k of msgOrder) {
          const c = (committedByMsg.get(k) || "").trim();
          if (c) committedList.push(c);
        }
        const parts = [];
        for (const k of msgOrder) {
          const c = (committedByMsg.get(k) || "").trim();
          if (c) {
            if (!parts.length || parts[parts.length - 1] !== c) parts.push(c);
            continue;
          }
          const s = (streamedByMsg.get(k) || "").trim();
          if (!s) continue;
          // Drop residual anonymous streamed text already superseded by a committed assistant message
          if (k.startsWith("anon_") && committedList.some((ct) => ct === s || ct.includes(s))) {
            continue;
          }
          if (!parts.length || parts[parts.length - 1] !== s) parts.push(s);
        }
        return parts.join("\n\n");
      };

      const hasTurnOutput = () => Boolean(getCombinedText() || sawPresentation || resourceMap.size > 0);
      const isTurnBusy = () => Boolean(agentActive || activeTools > 0 || msgStreaming || awaitingApproval);

      const addResources = (list) => {
        let added = 0;
        for (const r of list || []) {
          const keys = resourceIdentityKeys(r);
          if (!keys.length) continue;
          if (keys.some((k) => beforeResourceKeys.has(k))) continue;
          const canonicalKey = keys.find((k) => k.startsWith("ws:")) || keys[0];
          if (!resourceMap.has(canonicalKey)) {
            resourceMap.set(canonicalKey, r);
            added++;
          }
        }
        return added;
      };

      const extractTag = (meta) => {
        if (!meta) return "";
        if (typeof meta === "string") return meta;
        if (typeof meta === "object") {
          return String(meta.subscriptionTag || meta.subscription_tag || meta.tag || "").trim();
        }
        return "";
      };

      // Matches Muse's own 1dg-n67teq-si.js fM()/fL(): checks subscriptionTag, top-level & nested
      // session_id / thread_id, message correlation IDs, and thread-omitted session IDs.
      const matchesSession = (payload, meta, allowTagless = false) => {
        if (!payload || typeof payload !== "object") return false;
        const tag = extractTag(meta);
        if (tag) {
          if (tag === turnSubTag || tag === turnStreamTag) return true;
          if (tag.startsWith("groupai-")) return false;
        }
        const inner = (payload.payload && typeof payload.payload === "object") ? payload.payload : null;
        const tid = String(
          payload.thread_id || payload.threadId ||
          (inner && (inner.thread_id || inner.threadId)) ||
          ""
        ).trim();
        const sid = String(
          payload.session_id || payload.sessionId ||
          (inner && (inner.session_id || inner.sessionId)) ||
          ""
        ).trim();
        if (tid) return tid === sessionId;
        if (sid) return sid === sessionId;

        const hmid = String(payload.host_message_id || (inner && inner.host_message_id) || "").trim();
        if (assistantMsgId && hmid && hmid === assistantMsgId) return true;
        const mid = String(
          payload.message_id || payload.messageId ||
          (inner && (inner.message_id || inner.messageId)) ||
          ""
        ).trim();
        if (assistantMsgId && mid && mid === assistantMsgId) return true;
        const rto = String(payload.reply_to_message_id || (inner && inner.reply_to_message_id) || "").trim();
        if (sentMsgId && rto && rto === sentMsgId) return true;

        // Only allow untagged thread fallback when a single turn is active on this account;
        // when multiple sessions run concurrently, require explicit tag / session_id / message_id match.
        if (allowTagless && activeTurns.size <= 1) {
          const isThread = payload.is_thread ?? (inner && inner.is_thread);
          if (isThread === true) return true;
        }
        return false;
      };

      // Per Muse 1dg-n67teq-si.js: agent.status often has NO session_id/thread_id and is scoped
      // by agent_id. When multiple sessions on the same account run concurrently (activeTurns.size > 1),
      // ignore session-less agent.status so one session's busy/idle state never blocks or truncates another.
      const matchesAgentStatus = (payload, meta) => {
        if (!payload || typeof payload !== "object") return false;
        const tag = extractTag(meta);
        if (tag) {
          if (tag === turnSubTag || tag === turnStreamTag) return true;
          if (tag.startsWith("groupai-")) return false;
        }
        const inner = (payload.payload && typeof payload.payload === "object") ? payload.payload : null;
        const tid = String(
          payload.thread_id || payload.threadId ||
          (inner && (inner.thread_id || inner.threadId)) ||
          ""
        ).trim();
        const sid = String(
          payload.session_id || payload.sessionId ||
          (inner && (inner.session_id || inner.sessionId)) ||
          ""
        ).trim();
        if (tid) return tid === sessionId;
        if (sid) return sid === sessionId;
        const tsk = String(payload.task_id || (inner && inner.task_id) || "").trim();
        if (tsk && rootTaskId) return tsk === rootTaskId;
        if (activeTurns.size > 1) return false;
        const aid = payload.agent_id ?? (inner && inner.agent_id) ?? null;
        if (aid == null || aid === "") return true;
        if (!rootAgentId) return true;
        return String(aid) === rootAgentId;
      };

      const donePromise = new Promise((resolve) => {
        resolveTurn = () => {
          if (turnResolved) return;
          turnResolved = true;
          resolve();
        };
      });

      const scheduleFinish = (delayMs) => {
        if (turnResolved) return;
        cancelFinishTimer();
        finishTimer = setTimeout(() => {
          if (resolveTurn) resolveTurn();
        }, delayMs);
      };

      const emitProgress = (state, generating, force = false) => {
        const now = Date.now();
        if (!force && now - lastEmitAt < 800) return;
        lastEmitAt = now;
        const txt = getCombinedText();
        emitHost({
          type: "progress",
          task_id: taskId,
          state,
          generating: Boolean(generating),
          chars: txt.length,
          media_count: [...resourceMap.values()].filter(isLikelyMediaResource).length,
          has_handoff: hasExpectedBlock(txt),
        });
      };

      // Only schedule a fallback completion after per-message events when agent is NOT known to be busy
      // AND we actually have output (never cut off 0-char tool-call bubbles or mid-turn interim messages!).
      const maybeScheduleMessageFallback = () => {
        if (isTurnBusy() || !hasTurnOutput()) return;
        const curText = getCombinedText();
        if (needsHandoff && !hasExpectedBlock(curText)) {
          emitProgress("waiting_handoff", false, true);
          scheduleFinish(sawBusyAgentStatus ? 8000 : 6000);
        } else if (sawIdleAfterBusy || taskTerminalStatus) {
          scheduleFinish(sawPresentation ? 600 : 1200);
        } else {
          scheduleFinish(sawBusyAgentStatus ? 4500 : 3500);
        }
      };

      const attachListeners = (targetGw) => {
        for (const u of unsubs) {
          try { u(); } catch {}
        }
        unsubs = [];
        const sub = (evName, fn) => {
          try {
            const u = targetGw.onEvent(evName, fn);
            if (typeof u === "function") unsubs.push(u);
          } catch {}
        };

        sub("delta.message_start", (p, meta) => {
          if (!matchesSession(p, meta, true)) return;
          if (!streamSent) { recordBaselineEvent(p, meta, false, true); return; }
          if (isStaleLiveEvent(p, meta, true)) return;
          if (pendingPresentations.length > 0 && activeStreamIds.size === 0) flushPendingPresentations();
          sawActivity = true;
          lastLiveEventAt = Date.now();
          const mid = extractEventId(p);
          const evTsMs = extractEventTsMs(p, meta);
          if (mid) {
            assistantMsgId = mid;
            currentStreamMsgKey = mid;
            activeStreamIds.add(mid);
            ensureMsgKey(mid);
            if (evTsMs > 0 && !msgStartTs.has(mid)) msgStartTs.set(mid, evTsMs);
          } else {
            currentStreamMsgKey = `anon_${++syntheticMsgSeq}`;
            activeStreamIds.add(currentStreamMsgKey);
            msgOrder.push(currentStreamMsgKey);
            if (evTsMs > 0) msgStartTs.set(currentStreamMsgKey, evTsMs);
          }
          msgStreaming = activeStreamIds.size > 0;
          cancelFinishTimer();
          lastMsgDoneStatus = "";
          emitProgress("generating", true, true);
        });

        sub("delta.text_append", (p, meta) => {
          if (!matchesSession(p, meta, true)) return;
          if (!streamSent) { recordBaselineEvent(p, meta, false, true); return; }
          if (isStaleLiveEvent(p, meta, true)) return;
          indexWidgets(turnWidgets, p);
          sawActivity = true;
          lastLiveEventAt = Date.now();
          const mid = extractEventId(p);
          if (mid) assistantMsgId = mid;
          const delta = (p && (p.delta ?? p.text ?? p.content)) || "";
          if (typeof delta === "string" && delta) {
            cancelFinishTimer();
            const chunkSeq = Number((p && p.seq) || 0) || 0;
            const sSeq = extractStreamSeq(p, meta);
            appendStreamed(mid, delta, chunkSeq, sSeq);
            if (currentStreamMsgKey) activeStreamIds.add(currentStreamMsgKey);
            msgStreaming = activeStreamIds.size > 0;
            const evTsMs = extractEventTsMs(p, meta);
            if (evTsMs > 0 && currentStreamMsgKey && !msgStartTs.has(currentStreamMsgKey)) {
              msgStartTs.set(currentStreamMsgKey, evTsMs);
            }
            emitProgress("streaming", true, false);
          }
        });

        sub("delta.tool_start", (p, meta) => {
          if (!matchesSession(p, meta, true)) return;
          if (!streamSent) { recordBaselineEvent(p, meta, false, true); return; }
          if (isStaleLiveEvent(p, meta, true)) return;
          sawActivity = true;
          activeTools++;
          lastLiveEventAt = Date.now();
          cancelFinishTimer();
          emitProgress("generating", true, true);
        });

        sub("delta.tool_done", (p, meta) => {
          if (!matchesSession(p, meta, true)) return;
          if (!streamSent) { recordBaselineEvent(p, meta, false, true); return; }
          if (isStaleLiveEvent(p, meta, true)) return;
          sawActivity = true;
          activeTools = Math.max(0, activeTools - 1);
          lastLiveEventAt = Date.now();
          // Do NOT schedule finish here: follow-up messages / delta.presentation typically follow tool_done!
          emitProgress("generating", true, false);
        });

        // Audio & image attachments arrive here (hatch-chat-attachment-presentation-audio / -image)!
        // Muse frequently emits delta.presentation BEFORE delta.message_done closes the preceding text bubble;
        // when msgStreaming is true, hold presentations briefly so Text ALWAYS precedes Image -> Audio!
        sub("delta.presentation", (p, meta) => {
          if (!matchesSession(p, meta, true)) return;
          if (!streamSent) { recordBaselineEvent(p, meta, false, true); return; }
          if (isStaleLiveEvent(p, meta, true)) return;
          const rawRes = extractResources(p);
          const added = addResources(rawRes);
          if (added <= 0) return;
          sawActivity = true;
          sawPresentation = true;
          lastLiveEventAt = Date.now();
          const presItem = {
            sourceId: extractEventId(p),
            seq: extractChatEventSeq(p, false),
            text: "",
            resources: rawRes,
            occurredAtMs: extractEventTsMs(p, meta),
          };
          if (msgStreaming) {
            pendingPresentations.push(presItem);
            if (!presFlushTimer) {
              presFlushTimer = setTimeout(() => {
                presFlushTimer = null;
                flushPendingPresentations();
              }, 2500);
            }
          } else {
            queueLiveBubble(presItem);
          }
          emitProgress(isTurnBusy() ? "generating" : "streaming", isTurnBusy(), true);
          if (!isTurnBusy() && (sawIdleAfterBusy || taskTerminalStatus)) {
            scheduleFinish(700);
          }
        });

        // CRITICAL: delta.message_done is PER-MESSAGE BUBBLE, NOT per-turn!
        // Never flip agentActive=false or cut off while agent.status is still busy or output is empty.
        // Muse's live WS finishes assistant text bubbles with delta.message_done (not message.assistant),
        // so emit the finished text bubble immediately here and flush any held presentations right after!
        sub("delta.message_done", (p, meta) => {
          if (!matchesSession(p, meta, true)) return;
          if (!streamSent) { recordBaselineEvent(p, meta, false, true); return; }
          if (isStaleLiveEvent(p, meta, true)) return;
          indexWidgets(turnWidgets, p);
          sawActivity = true;
          lastLiveEventAt = Date.now();
          const mid = extractEventId(p);
          if (mid) assistantMsgId = mid;
          const msgKey = mid || currentStreamMsgKey;
          if (msgKey) activeStreamIds.delete(msgKey);
          if (currentStreamMsgKey === msgKey) currentStreamMsgKey = "";
          msgStreaming = activeStreamIds.size > 0;
          const doneRes = extractResources(p);
          addResources(doneRes);
          lastMsgDoneStatus = String((p && p.status) || "completed").toLowerCase();
          const doneText = String(
            (msgKey && (committedByMsg.get(msgKey) || streamedByMsg.get(msgKey))) ||
            extractTextFromMessage(p) ||
            ""
          ).trim();
          const startTs = (msgKey && msgStartTs.get(msgKey)) || extractEventTsMs(p, meta);
          if (doneText || doneRes.length > 0) {
            queueLiveBubble({
              sourceId: msgKey,
              seq: extractChatEventSeq(p, false),
              text: doneText,
              resources: doneRes,
              occurredAtMs: startTs,
            });
          }
          if (!msgStreaming) flushPendingPresentations();
          if (lastMsgDoneStatus === "interrupted" || lastMsgDoneStatus === "failed") {
            // Never prematurely end a 0-output turn on a failed/interrupted intermediate or tool bubble;
            // the agent often still writes a follow-up explanation message right after a failed tool call.
            if (!hasTurnOutput()) {
              emitProgress(isTurnBusy() ? "generating" : "waiting_start", isTurnBusy(), true);
              return;
            }
            if (!isTurnBusy()) {
              scheduleFinish(1500);
            }
            return;
          }
          emitProgress(isTurnBusy() ? "generating" : "streaming", isTurnBusy(), true);
          maybeScheduleMessageFallback();
        });

        sub("message.assistant", (p, meta) => {
          if (!matchesSession(p, meta, true)) return;
          if (!streamSent) { recordBaselineEvent(p, meta, true, true); return; }
          const st = String((p && p.state) || "ACTIVE").toUpperCase();
          if (st === "DELETED") return;
          if (isStaleLiveEvent(p, meta, false)) return;
          indexWidgets(turnWidgets, p);
          sawActivity = true;
          lastLiveEventAt = Date.now();
          const mid = extractEventId(p);
          if (mid) assistantMsgId = mid;
          if (!isEventTextReady(p)) return;
          if (mid) activeStreamIds.delete(mid);
          if (mid && currentStreamMsgKey === mid) currentStreamMsgKey = "";
          msgStreaming = activeStreamIds.size > 0;
          const txt = extractTextFromMessage(p);
          if (txt) setCommitted(mid, txt);
          const msgRes = extractResources(p);
          addResources(msgRes);
          sawAssistantMsg = true;
          if (txt || msgRes.length > 0) {
            queueLiveBubble({
              sourceId: mid,
              seq: extractChatEventSeq(p, true),
              text: txt,
              resources: msgRes,
              occurredAtMs: extractEventTsMs(p, meta) || (mid && msgStartTs.get(mid)) || 0,
            });
          }
          if (!msgStreaming) flushPendingPresentations();
          emitProgress(isTurnBusy() ? "generating" : "streaming", isTurnBusy(), true);
          maybeScheduleMessageFallback();
        });

        // Primary whole-turn busy/idle signal (exact same signal that drives Muse's Stop button!).
        // Idle activity_code can be null, "", "online", "idle", "waiting_for_user", "out_of_credits".
        // "needs_approval" pauses the turn while waiting on user approval (must NOT prematurely finish!).
        sub("agent.status", (p, meta) => {
          if (!matchesAgentStatus(p, meta)) return;
          const wsId = syncWsEpoch(meta);
          const sSeq = extractStreamSeq(p, meta);
          if (sSeq > 0) noteSessionStreamSeq(sessionId, sSeq, meta);
          if (!streamSent) {
            if ((!wsId || !baselineWsId || wsId === baselineWsId) && sSeq > beforeMaxStreamSeq) {
              beforeMaxStreamSeq = sSeq;
            }
            return;
          }
          const evTsMs = extractEventTsMs(p, meta);
          const freshTs = evTsMs > 0 && evTsMs >= turnStartedAtMs - 5000;
          if (!freshTs && beforeMaxStreamSeq > 0 && sSeq > 0 && sSeq <= beforeMaxStreamSeq && (!wsId || !baselineWsId || wsId === baselineWsId)) {
            return;
          }
          sawAgentStatus = true;
          const inner = (p.payload && typeof p.payload === "object") ? p.payload : null;
          const rawCode = ("activity_code" in p)
            ? p.activity_code
            : (inner && "activity_code" in inner ? inner.activity_code : undefined);
          if (rawCode === undefined) return;
          const code = rawCode == null ? "" : String(rawCode).trim().toLowerCase();
          lastLiveEventAt = Date.now();
          if (code === "needs_approval") {
            sawActivity = true;
            sawBusyAgentStatus = true;
            awaitingApproval = true;
            agentActive = false;
            cancelFinishTimer();
            emitProgress("awaiting_approval", true, true);
            refreshApprovalsNow(gw, 6000).catch(() => {});
            return;
          }
          if (ACTIVE_AGENT_CODES.has(code)) {
            sawActivity = true;
            sawBusyAgentStatus = true;
            awaitingApproval = false;
            agentActive = true;
            cancelFinishTimer();
            emitProgress("generating", true, false);
          } else {
            agentActive = false;
            if (code !== "needs_approval") awaitingApproval = false;
            if (sawBusyAgentStatus || sawActivity) {
              sawIdleAfterBusy = true;
            }
            if (!isTurnBusy() && hasTurnOutput() && (sawBusyAgentStatus || sawActivity)) {
              const curText = getCombinedText();
              if (needsHandoff && !hasExpectedBlock(curText)) {
                emitProgress("waiting_handoff", false, true);
                scheduleFinish(5000);
              } else {
                scheduleFinish(sawPresentation ? 600 : 1500);
              }
            }
          }
        });

        sub("task.status", (p, meta) => {
          const wsId = syncWsEpoch(meta);
          const sSeq = extractStreamSeq(p, meta);
          if (sSeq > 0) noteSessionStreamSeq(sessionId, sSeq, meta);
          if (!streamSent) {
            if ((!wsId || !baselineWsId || wsId === baselineWsId) && sSeq > beforeMaxStreamSeq) {
              beforeMaxStreamSeq = sSeq;
            }
            return;
          }
          const evTsMs = extractEventTsMs(p, meta);
          const freshTs = evTsMs > 0 && evTsMs >= turnStartedAtMs - 5000;
          if (!freshTs && beforeMaxStreamSeq > 0 && sSeq > 0 && sSeq <= beforeMaxStreamSeq && (!wsId || !baselineWsId || wsId === baselineWsId)) {
            return;
          }
          const inner = (p && p.payload && typeof p.payload === "object") ? p.payload : null;
          const tid = String((p && p.task_id) || (inner && inner.task_id) || "").trim();
          // Always ignore subagent / tool sub-task status events when rootTaskId is known and differs
          if (rootTaskId && tid && tid !== rootTaskId) return;
          const matched = matchesSession(p, meta, false) || Boolean(rootTaskId && tid && tid === rootTaskId);
          if (!matched) return;
          const st = String((p && p.status) || (inner && inner.status) || "").toLowerCase();
          if (!st) return;
          if (st === "running" || st === "queued" || st === "in_progress") {
            sawActivity = true;
            sawBusyAgentStatus = true;
            agentActive = true;
            lastLiveEventAt = Date.now();
            cancelFinishTimer();
            return;
          }
          if (ACTIVE_APPROVAL_TASK_STATUSES.has(st)) {
            sawActivity = true;
            sawBusyAgentStatus = true;
            awaitingApproval = true;
            lastLiveEventAt = Date.now();
            cancelFinishTimer();
            emitProgress("awaiting_approval", true, true);
            refreshApprovalsNow(gw, 6000).catch(() => {});
            return;
          }
          if (RESOLVED_APPROVAL_TASK_STATUSES.has(st)) {
            awaitingApproval = false;
            lastLiveEventAt = Date.now();
            refreshApprovalsNow(gw, 6000).catch(() => {});
            emitProgress("generating", true, true);
            return;
          }
          if (!TERMINAL_TASK_STATUSES.has(st)) return;
          awaitingApproval = false;
          // Never prematurely cut off a 0-output turn when a tool/sub-task errors or interrupts
          // before the assistant has written its actual reply!
          if (!hasTurnOutput()) {
            if ((st === "interrupted" || st === "errored") && !isTurnBusy()) {
              // Give a generous 15s grace window; any subsequent message/tool/busy event cancels it.
              taskTerminalStatus = st;
              scheduleFinish(15000);
            }
            return;
          }
          taskTerminalStatus = st;
          agentActive = false;
          sawIdleAfterBusy = true;
          lastLiveEventAt = Date.now();
          const curText = getCombinedText();
          if (st === "interrupted" || st === "errored") {
            scheduleFinish(1200);
          } else {
            if (!needsHandoff || hasExpectedBlock(curText)) {
              scheduleFinish(sawPresentation ? 600 : 1200);
            } else {
              emitProgress("waiting_handoff", false, true);
              scheduleFinish(5000);
            }
          }
        });
      };

      const scanHistorySnapshot = (hist, isFinal = false) => {
        if (hist && typeof hist === "object") {
          const rev = Number(hist.transcript_revision || hist.latest_seq || hist.last_seq || hist.max_seq || 0) || 0;
          if (rev > latestSeenChatSeq) latestSeenChatSeq = rev;
        }
        const rawEvs = extractHistoryEvents(hist).filter((ev) => ev && typeof ev === "object");
        const hasAnySeq = rawEvs.some((ev) => extractChatEventSeq(ev, true) > 0);
        const evs = hasAnySeq
          ? rawEvs.slice().sort((a, b) => extractChatEventSeq(a, true) - extractChatEventSeq(b, true))
          : rawEvs;

        // Anchor strictly AFTER the current turn's message.user event whenever present in chat.history!
        const normPromptHead = promptText.trim().slice(0, 80);
        let userAnchorIdx = -1;
        for (let i = evs.length - 1; i >= 0; i--) {
          const ev = evs[i];
          const evName = String(ev.event_name || ev.event || ev.role || "").toLowerCase();
          const isUser = evName === "message.user" || evName === "user" || (ev.author && ev.author.kind === "user");
          if (!isUser) continue;
          const mid = extractEventId(ev);
          const sq = extractChatEventSeq(ev, true);
          const tsMs = extractEventTsMs(ev);
          const utxt = extractTextFromMessage(ev).trim();
          const isNewBySeq = beforeMaxChatSeq > 0 && sq > beforeMaxChatSeq;
          const isNewById = Boolean(mid && !beforeEventIds.has(mid));
          const isNewByTs = beforeMaxOccurredMs > 0
            ? (tsMs > beforeMaxOccurredMs)
            : (tsMs > 0 && tsMs >= turnStartedAtMs - 10000);
          if (
            (sentMsgId && mid && mid === sentMsgId) ||
            ((isNewBySeq || isNewById || isNewByTs) && (!normPromptHead || utxt.startsWith(normPromptHead) || utxt.includes(normPromptHead))) ||
            (isNewBySeq && !sentMsgId)
          ) {
            userAnchorIdx = i;
            break;
          }
        }

        const candidateEvs = userAnchorIdx >= 0 ? evs.slice(userAnchorIdx + 1) : evs;
        let foundNewAssistant = false;
        let foundNewPresentation = false;
        let pendingToolCalls = 0;
        let lastHistoryAgentActive = null;
        for (const ev of candidateEvs) {
          const st = String(ev.state || "ACTIVE").toUpperCase();
          if (st === "DELETED") continue;
          const sq = extractChatEventSeq(ev, true);
          if (sq > latestSeenChatSeq) latestSeenChatSeq = sq;
          if (beforeMaxChatSeq > 0 && sq > 0 && sq <= beforeMaxChatSeq) continue;
          const mid = extractEventId(ev);
          if (mid && beforeEventIds.has(mid)) continue;
          const tsMs = extractEventTsMs(ev);
          if (beforeMaxOccurredMs > 0 && tsMs > 0 && tsMs <= beforeMaxOccurredMs) continue;
          // Without a message.user anchor in this history page, strictly require proof the event is newer than baseline
          if (userAnchorIdx < 0) {
            if (beforeMaxChatSeq > 0) {
              if (!(sq > beforeMaxChatSeq)) continue;
            } else if (beforeMaxOccurredMs > 0) {
              if (!(tsMs > beforeMaxOccurredMs)) continue;
            } else if (!beforeHistoryOk) {
              if (!tsMs || tsMs < turnStartedAtMs - 5000) continue;
            }
          }
          const evName = String(ev.event_name || ev.event || ev.role || "").toLowerCase();
          if (evName === "delta.tool_start") {
            pendingToolCalls++;
          } else if (evName === "delta.tool_done") {
            pendingToolCalls = Math.max(0, pendingToolCalls - 1);
          } else if (evName === "agent.status") {
            const rawCode = ("activity_code" in ev)
              ? ev.activity_code
              : (ev.payload && "activity_code" in ev.payload ? ev.payload.activity_code : undefined);
            if (rawCode !== undefined) {
              const code = rawCode == null ? "" : String(rawCode).trim().toLowerCase();
              lastHistoryAgentActive = ACTIVE_AGENT_CODES.has(code);
            }
          } else if (
            evName === "delta.presentation" ||
            (ev.data && (ev.data.audio || ev.data.images || ev.data.image || ev.data.video)) ||
            (ev.payload && ev.payload.data && (ev.payload.data.audio || ev.payload.data.images || ev.payload.data.image || ev.payload.data.video))
          ) {
            const pRes = extractResources(ev);
            if (addResources(pRes) > 0) {
              sawPresentation = true;
              foundNewPresentation = true;
            }
            if (pRes.length > 0) {
              const presItem = {
                sourceId: mid || `hist_pres_${sq}`,
                seq: sq,
                text: "",
                resources: pRes,
                occurredAtMs: tsMs,
              };
              if (!isFinal && msgStreaming) {
                pendingPresentations.push(presItem);
              } else {
                queueLiveBubble(presItem);
              }
            }
          } else if (evName.includes("assistant") || (ev.author && ev.author.kind === "own_agent")) {
            indexWidgets(turnWidgets, ev);
            const key = mid || `hist_seq_${sq || msgOrder.length}`;
            // CRITICAL: NEVER capture a mid-stream message (display_text_ready: false or currently in activeStreamIds)
            // during an in-flight reconcileFromHistory poll, otherwise partial 1-char text ("嗯") locks turnEmittedIds!
            if (!isEventTextReady(ev) || (!isFinal && activeStreamIds.has(key))) {
              continue;
            }
            const ht = extractTextFromMessage(ev).trim();
            if (ht) {
              const prevCommitted = (committedByMsg.get(key) || "").trim();
              setCommitted(key, ht);
              if (ht !== prevCommitted) foundNewAssistant = true;
            }
            if (mid) assistantMsgId = mid;
            const aRes = extractResources(ev);
            if (addResources(aRes) > 0) {
              sawPresentation = true;
              foundNewPresentation = true;
            }
            if (ht || aRes.length > 0) {
              queueLiveBubble({
                sourceId: key,
                seq: sq,
                text: ht,
                resources: aRes,
                occurredAtMs: tsMs,
              });
            }
            sawAssistantMsg = true;
          }
        }
        return { foundNewAssistant, foundNewPresentation, pendingToolCalls, lastHistoryAgentActive };
      };

      const startTurnSubscribe = async (targetGw, useLatestSeq = false) => {
        try { subAc.abort(); } catch {}
        subAc = new AbortController();
        const afterChatSeq = useLatestSeq ? Math.max(beforeMaxChatSeq, latestSeenChatSeq) : beforeMaxChatSeq;
        // Use chat_event_seq (transcript_revision) as after_stream_seq instead of a potentially stale
        // meta.seq from an older websocketConnectionID whose counter may be higher than the reconnected WS!
        const afterStreamSeq = afterChatSeq;
        try {
          const subAck = await Promise.race([
            targetGw.sendRequest(
              "chat.subscribe",
              {
                after_stream_seq: afterStreamSeq,
                after_chat_event_seq: afterChatSeq,
                capabilities: [],
                session_id: sessionId,
              },
              { signal: subAc.signal, subscriptionTag: turnSubTag }
            ),
            new Promise((r) => setTimeout(r, 3500)),
          ]);
          if (subAck && typeof subAck === "object" && subAck.agent_id) {
            rootAgentId = String(subAck.agent_id);
          }
        } catch {}
      };

      attachListeners(gw);
      await startTurnSubscribe(gw, false);
      if (cancelled) return { cancelled: true, text: "", media: [] };
      // Drain initial synchronous subscribe snapshot/replay frames into baseline before opening live capture
      await new Promise((r) => setTimeout(r, 150));
      if (cancelled) return { cancelled: true, text: "", media: [] };

      // Self-healing heartbeat + chat.history reconciliation (recovers seamlessly from mid-turn WS drops
      // while NEVER blindly clearing busy flags during slow image/audio/tool generation!).
      let pollBusy = false;
      let lastHistSig = "";
      let histStablePolls = 0;
      let lastStatusProbeAt = 0;

      const reconcileFromHistory = async () => {
        if (cancelled || turnResolved || pollBusy) return;
        const silentMs = lastLiveEventAt > 0 ? (Date.now() - lastLiveEventAt) : (Date.now() - turnStartedAtMs);
        if (lastLiveEventAt > 0 && silentMs < 4500) return;
        pollBusy = true;
        try {
          let curGw = findGateway();
          if (!curGw || !curGw.isReady) {
            try {
              curGw = await requireReadyGateway(this, 10000);
            } catch {
              return;
            }
          }
          if (!curGw || !curGw.isReady || cancelled || turnResolved) return;
          // Always rebind if React replaced the Gateway object, even when curGw is already isReady!
          if (curGw !== gw) {
            gw = curGw;
            attachListeners(gw);
            await startTurnSubscribe(gw, true);
            lastStatusProbeAt = Date.now();
          }
          if (cancelled || turnResolved) return;
          if (awaitingApproval) {
            const pend = await refreshApprovalsNow(curGw, 8000);
            if (cancelled || turnResolved) return;
            const stillMine = pend.some((a) =>
              (rootTaskId && a.task_id === rootTaskId) ||
              (a.thread_id && a.thread_id === sessionId) ||
              (a.session_scope_id && a.session_scope_id === sessionId) ||
              (!a.thread_id && !a.task_id)
            );
            if (stillMine) {
              emitProgress("awaiting_approval", true, true);
              return;
            }
            awaitingApproval = false;
          }
          // When local busy flags are still set, only query history after 20s of live-event silence,
          // and NEVER blindly clear busy flags just because chat.history omits transient tool/status events!
          if (isTurnBusy() && silentMs < 20000) return;
          const hist = await withTimeout(
            curGw.sendRequest("chat.history", { limit: 25, session_id: sessionId }),
            12000,
            ac.signal
          );
          if (cancelled || turnResolved) return;
          const scan = scanHistorySnapshot(hist);
          if (isTurnBusy()) {
            // If history shows new missed output OR live stream has been completely silent >= 45s,
            // re-subscribe to get an authoritative agent.status / task.status snapshot from Muse server.
            const shouldProbe =
              (scan.foundNewAssistant || scan.foundNewPresentation || silentMs >= 45000) &&
              (Date.now() - lastStatusProbeAt >= 30000);
            if (shouldProbe) {
              lastStatusProbeAt = Date.now();
              await startTurnSubscribe(curGw, true);
              if (cancelled || turnResolved) return;
              await new Promise((r) => setTimeout(r, 400));
              if (cancelled || turnResolved) return;
            }
            if (isTurnBusy()) {
              emitProgress(getCombinedText() ? "streaming" : "generating", true, true);
              return;
            }
          }
          const curText = getCombinedText();
          if (hasTurnOutput()) {
            // Never finish a 0-char turn via history reconciliation if agent went busy and never signaled idle/terminal
            if (!curText && sawBusyAgentStatus && !sawIdleAfterBusy && !taskTerminalStatus) {
              return;
            }
            sawActivity = true;
            const sig = `${curText.length}:${resourceMap.size}`;
            const stillBusy = isTurnBusy() || scan.pendingToolCalls > 0 || scan.lastHistoryAgentActive === true;
            if (sig !== lastHistSig) {
              lastHistSig = sig;
              histStablePolls = 0;
              emitProgress("streaming", true, true);
            } else if (!stillBusy) {
              histStablePolls++;
              const hasHandoff = hasExpectedBlock(curText);
              const explicitlyIdle = sawIdleAfterBusy || Boolean(taskTerminalStatus) || scan.lastHistoryAgentActive === false;
              const needPolls = explicitlyIdle
                ? 1
                : (needsHandoff && !hasHandoff ? 4 : 3);
              if (needsHandoff && !hasHandoff && histStablePolls < needPolls) {
                emitProgress("waiting_handoff", false, true);
              } else if (histStablePolls >= needPolls) {
                reconciledByHistory = true;
                if (resolveTurn) resolveTurn();
              }
            }
          }
        } catch {
        } finally {
          pollBusy = false;
        }
      };

      hbTimer = setInterval(() => {
        if (cancelled || turnResolved) return;
        const curText = getCombinedText();
        if (!sawActivity) {
          emitProgress("waiting_start", false, true);
        } else {
          const busy = isTurnBusy();
          const st = busy
            ? (curText ? "streaming" : "generating")
            : (needsHandoff && !hasExpectedBlock(curText) ? "waiting_handoff" : "streaming");
          emitProgress(st, busy, true);
        }
        reconcileFromHistory();
      }, 4500);

      emitProgress("sending", true, true);
      turnStartedAtMs = Date.now();
      streamSent = true;
      let sendAck = null;
      try {
        sendAck = await gw.sendRequest(
          "chat.stream",
          {
            message: promptText,
            session_id: sessionId,
            timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "Asia/Shanghai",
            node_id: getDeviceId(),
            capabilities: [],
          },
          { signal: ac.signal, subscriptionTag: turnStreamTag }
        );
      } catch (sendErr) {
        if (cancelled || ac.signal.aborted) {
          return { cancelled: true, text: "", media: [] };
        }
        throw sendErr;
      }
      if (cancelled) return { cancelled: true, text: "", media: [] };
      if (sendAck && typeof sendAck === "object") {
        if (sendAck.message_id) sentMsgId = String(sendAck.message_id);
        if (sendAck.agent_id && !rootAgentId) rootAgentId = String(sendAck.agent_id);
        if (sendAck.task_id) rootTaskId = String(sendAck.task_id);
      }
      if (!sawActivity) {
        emitProgress("waiting_start", false, true);
      }

      await donePromise;
      if (cancelled) {
        return { cancelled: true, text: "", media: [] };
      }

      // Always confirm committed chat_events (all assistant messages + delta.presentation audio/image!)
      try {
        const latestGw = findGateway();
        if (latestGw && latestGw.isReady) gw = latestGw;
        const hist = await withTimeout(
          gw.sendRequest("chat.history", { limit: 25, session_id: sessionId }),
          12000,
          ac.signal
        );
        scanHistorySnapshot(hist, true);
      } catch {}

      if (pendingTitle && !cancelled) {
        try {
          await withTimeout(
            gw.sendRequest("session.rename", { session_id: sessionId, title: pendingTitle }),
            8000,
            ac.signal
          );
        } catch {}
      }

      // Flush any streamed-only bubbles that never got a committed message.assistant event
      // before flushing any remaining held presentations so Text always precedes Media.
      if ((emittedBubbleCount > 0 || pendingPresentations.length > 0) && !cancelled) {
        const committedSet = new Set([...committedByMsg.values()].map((s) => String(s || "").trim()).filter(Boolean));
        for (const k of msgOrder) {
          if (turnEmittedIds.has(k)) continue;
          const txt = ((committedByMsg.get(k) || streamedByMsg.get(k)) || "").trim();
          if (!txt) continue;
          if (k.startsWith("anon_") && [...committedSet].some((ct) => ct === txt || ct.includes(txt))) continue;
          queueLiveBubble({ sourceId: k, seq: latestSeenChatSeq, text: txt, resources: [], occurredAtMs: msgStartTs.get(k) || 0 });
        }
      }
      flushPendingPresentations();

      // Wait for all live bubble media fetches & host emissions to finish BEFORE returning turn result
      await bubbleQueue;
      if (cancelled) {
        return { cancelled: true, text: "", media: [] };
      }

      const rawFinalText = getCombinedText().trim();
      if (rawFinalText && rawFinalText.includes("[[hatch_widget:")) {
        await ensureWidgetsLoaded(gw, sessionId, rawFinalText, turnWidgets, ac.signal);
      }
      const finalResolved = resolveWidgetsInText(rawFinalText, turnWidgets, false);
      const finalText = finalResolved.text;
      const finalOptions = finalResolved.options;
      const mediaResources = [...resourceMap.values()].filter((r) => {
        if (!isLikelyMediaResource(r)) return false;
        const ck = canonicalResourceKey(r);
        return !ck || !turnEmittedMediaKeys.has(ck);
      });
      const mediaItems = [];
      if (mediaResources.length > 0) {
        emitProgress("capturing_media", true, true);
        for (const res of mediaResources.slice(0, 10)) {
          if (cancelled) return { cancelled: true, text: "", media: [] };
          const item = await fetchResourceItem(gw, res, ac.signal);
          if (item) mediaItems.push(item);
        }
      }

      // Advance watched session cursor so idle watcher never re-emits anything from this turn
      const wEnd = watchedSessions.get(sessionId);
      if (wEnd) {
        if (latestSeenChatSeq > wEnd.lastSeq) wEnd.lastSeq = latestSeenChatSeq;
        if (lastTurnOccurredMs > wEnd.lastOccurredMs) wEnd.lastOccurredMs = lastTurnOccurredMs;
        if (latestSeenChatSeq > beforeMaxChatSeq) {
          emitHost({ type: "cursor", session_id: sessionId, group_id: wEnd.groupId, seq: wEnd.lastSeq });
        }
      } else if (latestSeenChatSeq > beforeMaxChatSeq) {
        emitHost({ type: "cursor", session_id: sessionId, group_id: "", seq: latestSeenChatSeq });
      }

      const finalStatus = taskTerminalStatus || lastMsgDoneStatus || (reconciledByHistory ? "reconciled" : "completed");
      const debugInfo = {
        ver: "rpc-2.1.0",
        sessionId,
        rootAgentId,
        assistantMsgId,
        messageCount: msgOrder.length,
        emittedBubbleCount,
        emittedMediaCount,
        baselineResources: beforeResourceKeys.size,
        baselineWsId,
        beforeMaxChatSeq,
        beforeMaxStreamSeq,
        beforeMaxOccurredMs,
        latestSeenChatSeq,
        staleEventsDropped,
        sawAssistantMsg,
        sawPresentation,
        sawAgentStatus,
        sawBusyAgentStatus,
        sawIdleAfterBusy,
        lastMsgDoneStatus,
        taskTerminalStatus,
        reconciledByHistory,
        resourceCount: resourceMap.size,
        captured: mediaItems.length + emittedMediaCount,
      };
      if (!finalText && mediaItems.length === 0 && emittedBubbleCount === 0 && emittedMediaCount === 0) {
        return {
          cancelled: false,
          status: finalStatus,
          error: `未捕获到有效正文或媒体（status=${finalStatus}）`,
          text: "",
          media: [],
          debug: debugInfo,
        };
      }
      return {
        cancelled: false,
        status: finalStatus,
        text: finalText,
        media: mediaItems,
        options: finalOptions,
        debug: debugInfo,
      };
      } finally {
        if (hbTimer) clearInterval(hbTimer);
        if (presFlushTimer) { clearTimeout(presFlushTimer); presFlushTimer = null; }
        cancelFinishTimer();
        try { ac.abort(); } catch {}
        try { subAc.abort(); } catch {}
        for (const u of unsubs) {
          try { u(); } catch {}
        }
        if (activeTurns.get(turnKey) === turnHandle) {
          activeTurns.delete(turnKey);
        }
        const remCount = Math.max(0, (activeSessionCounts.get(sessionId) || 1) - 1);
        if (remCount === 0) {
          activeSessionCounts.delete(sessionId);
          const wResume = watchedSessions.get(sessionId);
          const curGw = findGateway();
          if (wResume && curGw && curGw.isReady) {
            ensureWatchListeners(curGw);
            startWatchSubscribe(curGw, wResume).catch(() => {});
          }
        } else {
          activeSessionCounts.set(sessionId, remCount);
        }
      }
    },
  };
})();
