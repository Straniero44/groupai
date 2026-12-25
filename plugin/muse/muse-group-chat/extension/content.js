// Muse 多人群聊（groupai 形态 A）content script
// - 用户 + N 个 Muse：每个 Agent 一个 Chrome Profile / 账号，各装一份插件
// - 每个 Agent 绑定一个新建的旁路聊天（不用主聊天）：不在绑定的旁路聊天页面时，
//   插件绝不取任务、绝不往输入框填字，任务留在中继队列里等回到旁路聊天
// - 回复抓取采用「显式助手选择器优先 + 提示词尾锚点切片兜底」，绝不回抓刚发出的提示词；
//   流式输出 / 工具调用（生图、语音）期间通过停止按钮与 busy 状态避免 3 秒误截断
(() => {
  if (window.__museGroupChat) return;
  window.__museGroupChat = true;

  const DEFAULTS = {
    role: "agent_a",
    relay: "http://127.0.0.1:8765",
    sideChatUrl: "",
    composerSelector: "",
    sendSelector: "",
    messageSelector: "",
  };
  const EXT_VERSION = "0.8.6";
  let cfg = { ...DEFAULTS };
  const CLIENT_ID = Math.random().toString(36).slice(2) + Date.now().toString(36);
  let busy = false;
  let fetchingTask = false;
  let activeTaskId = "";
  let currentCancelFn = null;
  let taskStream = null;
  let taskStreamUrl = "";
  const tickListeners = new Set();

  // ---------- 面板 UI ----------
  const panel = document.createElement("div");
  panel.id = "muse-group-chat-panel";
  panel.innerHTML = `
    <div class="tr-head"><span>多人群聊 v${EXT_VERSION}</span><span class="tr-role"></span>
      <button class="tr-bind" title="把当前聊天绑定为本 Agent 的群聊旁路聊天">绑定旁路</button>
      <button class="tr-unbind" title="清除当前旁路绑定">解绑</button>
      <button class="tr-cal" title="校准输入框">校准</button>
      <button class="tr-toggle">—</button></div>
    <div class="tr-body"><div class="tr-status"></div></div>`;
  document.documentElement.appendChild(panel);
  const $ = (s) => panel.querySelector(s);
  const statusEl = $(".tr-status");

  $(".tr-toggle").onclick = () => panel.classList.toggle("tr-collapsed");

  let lastReportedStatus = "";
  let lastReportTs = 0;

  function reportStatusToRelay(text, extra = null) {
    if (!cfg.role || !cfg.relay) return;
    const now = Date.now();
    const force = Boolean(extra && extra.force);
    if (!force && text === lastReportedStatus && now - lastReportTs < 4000) return;
    if (!force && text && now - lastReportTs < 800) return;
    lastReportedStatus = text;
    lastReportTs = now;
    const payload = { role: cfg.role, detail: text };
    if (extra) {
      if (extra.task_id) payload.task_id = extra.task_id;
      if (extra.state) payload.state = extra.state;
      if (typeof extra.generating === "boolean") payload.generating = extra.generating;
      if (typeof extra.chars === "number") payload.chars = extra.chars;
      if (typeof extra.media_count === "number") payload.media_count = extra.media_count;
    }
    fetch(cfg.relay + "/status", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }).catch(() => {});
  }

  function setStatus(t, extra = null) {
    statusEl.textContent = t;
    if (busy) reportStatusToRelay(t, extra);
  }

  // ---------- 旁路聊天绑定（不用主聊天） ----------
  function sameChat(urlA, urlB) {
    try {
      const a = new URL(urlA), b = new URL(urlB);
      return a.origin === b.origin && a.pathname === b.pathname;
    } catch { return false; }
  }
  const onSideChat = () => !!cfg.sideChatUrl && sameChat(location.href, cfg.sideChatUrl);

  function sideChatStatus() {
    if (!cfg.sideChatUrl)
      return "未绑定旁路聊天：打开已有的旁路聊天后点“绑定旁路”";
    if (!onSideChat())
      return "当前不在绑定的旁路聊天，任务不会在这里执行（点“绑定旁路”可改绑当前聊天）";
    return "";
  }

  $(".tr-bind").onclick = () => {
    const url = location.href;
    // 旁路聊天 URL 一般带聊天 id；没有 id 的多半是主聊天，绑之前确认一下
    const looksLikeSide = /[0-9a-f]{8}-[0-9a-f-]{27,}/i.test(location.pathname);
    if (!looksLikeSide &&
        !confirm("当前页面看起来不像旁路聊天（可能是主聊天）。\n" +
                 "房间应该绑在新建的旁路聊天上，确定绑当前页面吗？"))
      return;
    cfg.sideChatUrl = url;
    chrome.storage.local.set({ sideChatUrl: url });
    syncTaskStream();
    setStatus(cfg.role + " 已绑定旁路聊天：" + url);
  };

  function notifyOffline() {
    if (taskStream) {
      taskStream.close();
      taskStream = null;
      taskStreamUrl = "";
    }
    if (!cfg.role || !cfg.relay) return;
    const url = `${cfg.relay}/offline?role=${encodeURIComponent(cfg.role)}&client_id=${encodeURIComponent(CLIENT_ID)}`;
    try {
      if (navigator.sendBeacon) {
        navigator.sendBeacon(url);
        return;
      }
    } catch {}
    fetch(url, { method: "POST", keepalive: true }).catch(() => {});
  }

  $(".tr-unbind").onclick = () => {
    cfg.sideChatUrl = "";
    chrome.storage.local.set({ sideChatUrl: "" });
    notifyOffline();
    setStatus(cfg.role + " 已清除旁路绑定，打开要绑定的旁路后点“绑定旁路”");
  };

  window.addEventListener("beforeunload", () => {
    if (onSideChat()) notifyOffline();
  });

  // ---------- 校准：点选页面元素生成选择器 ----------
  $(".tr-cal").onclick = () => {
    setStatus("校准中：点一下 Muse 的输入框（Esc 取消）");
    const handler = (e) => {
      if (e.key === "Escape") { cleanup(); setStatus("已取消校准"); }
    };
    const clicker = (e) => {
      if (panel.contains(e.target)) return;
      e.preventDefault(); e.stopPropagation();
      const sel = selectorFor(e.target);
      cfg.composerSelector = sel;
      chrome.storage.local.set({ composerSelector: sel });
      cleanup();
      setStatus("输入框已校准：" + sel);
    };
    const cleanup = () => {
      document.removeEventListener("click", clicker, true);
      document.removeEventListener("keydown", handler, true);
    };
    document.addEventListener("click", clicker, true);
    document.addEventListener("keydown", handler, true);
  };

  function selectorFor(el) {
    if (el.id) return "#" + CSS.escape(el.id);
    const parts = [];
    let node = el;
    while (node && node !== document.body && parts.length < 4) {
      let part = node.tagName.toLowerCase();
      if (node.className && typeof node.className === "string") {
        const cls = node.className.trim().split(/\s+/).slice(0, 2)
          .map((c) => "." + CSS.escape(c)).join("");
        part += cls;
      }
      parts.unshift(part);
      node = node.parentElement;
    }
    return parts.join(" > ");
  }

  // ---------- DOM 自动化 ----------
  function isVisible(el) {
    if (!el || panel.contains(el)) return false;
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return true;
    // Chrome 最小化/后台遮挡时布局尺寸可能为 0，改用 computedStyle 兜底
    if (document.hidden) {
      const cs = getComputedStyle(el);
      return cs.display !== "none" && cs.visibility !== "hidden" && cs.opacity !== "0";
    }
    return false;
  }

  function findComposer() {
    if (cfg.composerSelector) {
      const el = document.querySelector(cfg.composerSelector);
      if (el && isVisible(el)) return el;
    }
    const candidates = [...document.querySelectorAll(
      'textarea, [contenteditable="true"], [role="textbox"]')]
      .filter((el) => isVisible(el));
    return candidates[candidates.length - 1] || null;
  }

  function composerValue(el) {
    if (!el) return "";
    if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
      return (el.value || "").trim();
    }
    return (el.innerText || el.textContent || "").trim();
  }

  function setComposerText(el, text) {
    el.focus();
    if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
      const proto = el.tagName === "TEXTAREA"
        ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, "value").set.call(el, text);
      el.dispatchEvent(new InputEvent("input", {
        bubbles: true, cancelable: true, inputType: "insertText", data: text,
      }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    } else {
      document.execCommand("selectAll", false, null);
      document.execCommand("insertText", false, text);
      if (!composerValue(el)) {
        el.textContent = text;
        el.dispatchEvent(new InputEvent("input", {
          bubbles: true, cancelable: true, inputType: "insertText", data: text,
        }));
      }
    }
  }

  function realClick(el) {
    const r = el.getBoundingClientRect();
    const opts = {
      bubbles: true,
      cancelable: true,
      clientX: r.left + r.width / 2,
      clientY: r.top + r.height / 2,
    };
    for (const type of ["pointerdown", "mousedown", "pointerup",
                        "mouseup", "click"])
      el.dispatchEvent(new MouseEvent(type, opts));
  }

  const NON_SEND_RE =
    /attach|upload|file|image|photo|mic|voice|record|audio|emoji|new|close|stop|cancel|附件|上传|图片|语音|麦克风|新建|关闭|停止|取消|表情/i;

  function buttonHint(b) {
    return [
      b.getAttribute("aria-label"),
      b.getAttribute("title"),
      b.getAttribute("data-testid"),
      b.textContent,
    ].filter(Boolean).join(" ").trim();
  }

  function clickSend(composer) {
    if (cfg.sendSelector) {
      const btn = document.querySelector(cfg.sendSelector);
      if (btn && !btn.disabled) { realClick(btn); return true; }
    }
    const buttons = [...document.querySelectorAll("button")]
      .filter((b) => isVisible(b) && !b.disabled);
    const labelled = buttons.find((b) =>
      /\b(send|submit)\b|发送/i.test(buttonHint(b)) &&
      !NON_SEND_RE.test(buttonHint(b)));
    if (labelled) { realClick(labelled); return true; }
    // 图标发送键（↑）没有文字标签：优先 type=submit，否则取输入框右下最近的非功能按钮
    // 窗口最小化/隐藏时 rect 可能全为 0，向上找最近包含少量按钮的输入区容器，避免误点全页按钮
    const cr = composer.getBoundingClientRect();
    const hasRect = cr.width > 0 || cr.height > 0;
    let scopeButtons = buttons;
    if (!hasRect) {
      let box = findComposerContainer(composer);
      for (let d = 0; d < 3 && box && box !== document.body; d++) {
        const btns = [...box.querySelectorAll("button")].filter((b) => isVisible(b) && !b.disabled);
        if (btns.length > 0 && btns.length <= 10) {
          scopeButtons = btns;
          break;
        }
        if (box.parentElement && box.parentElement !== document.body && box.parentElement.tagName !== "MAIN") {
          box = box.parentElement;
        } else {
          break;
        }
      }
    }
    const near = scopeButtons
      .filter((b) => !NON_SEND_RE.test(buttonHint(b)))
      .map((b) => ({ b, r: b.getBoundingClientRect() }))
      .filter(({ r }) =>
        !hasRect || (
          r.left >= cr.left - 20 &&
          r.right <= cr.right + 120 &&
          r.top >= cr.top - 20 &&
          r.bottom <= cr.bottom + 90
        ))
      .sort((a, b2) =>
        ((b2.b.type === "submit") - (a.b.type === "submit")) ||
        (b2.r.right - a.r.right) ||
        (b2.r.bottom - a.r.bottom));
    if (near.length) { realClick(near[0].b); return true; }
    for (const type of ["keydown", "keypress", "keyup"])
      composer.dispatchEvent(new KeyboardEvent(type, {
        key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true,
      }));
    return true;
  }

  function narrowToComposerColumn(root, composer) {
    if (!root || !composer) return root;
    const cr = composer.getBoundingClientRect();
    if (cr.width <= 0 || cr.height <= 0) return root;
    let cur = root;
    for (let step = 0; step < 4; step++) {
      const cs = getComputedStyle(cur);
      const isRowFlex = cs.display.includes("flex") && !cs.flexDirection.startsWith("column");
      const isGrid = cs.display.includes("grid");
      if (!isRowFlex && !isGrid) break;
      const children = [...cur.children].filter((ch) => {
        const r = ch.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      });
      if (children.length < 2) break;
      const overlapping = children.filter((ch) => {
        const r = ch.getBoundingClientRect();
        const overlapW = Math.min(r.right, cr.right) - Math.max(r.left, cr.left);
        return overlapW > cr.width * 0.4 && r.height > window.innerHeight * 0.45;
      });
      if (overlapping.length === 1) {
        cur = overlapping[0];
      } else {
        break;
      }
    }
    return cur;
  }

  function findChatRoot(composer) {
    if (composer) {
      const ownMain = composer.closest("main");
      if (ownMain && isVisible(ownMain)) return narrowToComposerColumn(ownMain, composer);
    }
    const main = document.querySelector("main");
    if (main && isVisible(main) && (!composer || main.contains(composer))) {
      return narrowToComposerColumn(main, composer);
    }
    // 从 composer 向上找包含消息列表的最近大容器（不含侧边栏）
    let node = composer ? composer.parentElement : null;
    while (node && node !== document.body) {
      const r = node.getBoundingClientRect();
      if (r.height > window.innerHeight * 0.5 && r.width > 320) {
        return narrowToComposerColumn(node, composer);
      }
      node = node.parentElement;
    }
    return narrowToComposerColumn(document.body, composer);
  }

  function findComposerContainer(composer, chatRoot) {
    if (!composer) return null;
    const form = composer.closest("form");
    if (form && (!chatRoot || (form !== chatRoot && !form.contains(chatRoot)))) {
      return form;
    }
    let node = composer;
    for (let depth = 0; depth < 3 && node.parentElement && node.parentElement !== document.body; depth++) {
      const parent = node.parentElement;
      if (chatRoot && (parent === chatRoot || parent.contains(chatRoot))) break;
      const r = parent.getBoundingClientRect();
      // 窗口最小化/隐藏时 rect 高度为 0，必须立刻停止上爬，否则会爬到整页根容器导致聊天正文全被过滤成 0 字！
      if (r.height === 0 || r.height > 260) break;
      if (parent.querySelector('[data-testid="hatch-chat-attachment-presentation-audio"]')) break;
      node = parent;
    }
    return node;
  }

  function assistantNodes(chatRoot) {
    if (cfg.messageSelector) {
      return [...document.querySelectorAll(cfg.messageSelector)]
        .filter((el) => !panel.contains(el));
    }
    const root = chatRoot || document;
    const sels = [
      '[data-message-author-role="assistant"]',
      '[data-role="assistant"]',
      '[data-author="assistant"]',
      '.assistant-message',
    ];
    for (const sel of sels) {
      const found = [...root.querySelectorAll(sel)]
        .filter((el) => !panel.contains(el));
      if (found.length) return found;
    }
    return [];
  }

  const BLOCK_TAGS = new Set([
    "ADDRESS", "ARTICLE", "ASIDE", "BLOCKQUOTE", "BR", "DD", "DETAILS",
    "DIALOG", "DIV", "DL", "DT", "FIELDSET", "FIGCAPTION", "FIGURE",
    "FOOTER", "FORM", "H1", "H2", "H3", "H4", "H5", "H6", "HEADER", "HR",
    "LI", "MAIN", "NAV", "OL", "P", "PRE", "SECTION", "TABLE", "TBODY",
    "TD", "TFOOT", "TH", "THEAD", "TR", "UL",
  ]);

  function nearestBlock(el, root) {
    let node = el;
    while (node && node !== root) {
      if (BLOCK_TAGS.has(node.tagName)) return node;
      node = node.parentElement;
    }
    return root;
  }

  function composerColumnBounds(composer, chatRoot) {
    if (!composer || document.hidden) return null;
    const cr = composer.getBoundingClientRect();
    if (cr.width < 60 || cr.height <= 0) return null;
    let left = cr.left;
    let right = cr.right;
    const box = findComposerContainer(composer, chatRoot);
    if (box) {
      const br = box.getBoundingClientRect();
      if (br.width > 0 && br.width <= window.innerWidth * 0.78) {
        left = Math.min(left, br.left);
        right = Math.max(right, br.right);
      }
    }
    return { left, right };
  }

  function extractCleanChatText(chatRoot, composer) {
    const root = chatRoot || document.body;
    const composerBox = findComposerContainer(composer, root);
    const colBounds = composerColumnBounds(composer, root);
    const skipTags = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "SVG", "TEXTAREA", "INPUT", "NAV", "ASIDE"]);
    let out = "";
    let lastBlock = null;
    const walker = document.createTreeWalker(
      root,
      NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT,
      {
        acceptNode(node) {
          if (node.nodeType === Node.ELEMENT_NODE) {
            if (panel.contains(node)) return NodeFilter.FILTER_REJECT;
            if (composerBox && composerBox.contains(node)) return NodeFilter.FILTER_REJECT;
            if (skipTags.has(node.tagName)) return NodeFilter.FILTER_REJECT;
            if (colBounds && node !== root && !node.contains(composer)) {
              const nr = node.getBoundingClientRect();
              if (nr.width > 0 && nr.height > 0 &&
                  (nr.left >= colBounds.right + 12 || nr.right <= colBounds.left - 12)) {
                return NodeFilter.FILTER_REJECT;
              }
            }
            if (node.tagName === "BR") return NodeFilter.FILTER_ACCEPT;
            return NodeFilter.FILTER_SKIP;
          }
          const el = node.parentElement;
          if (!el) return NodeFilter.FILTER_REJECT;
          return node.nodeValue
            ? NodeFilter.FILTER_ACCEPT
            : NodeFilter.FILTER_SKIP;
        },
      }
    );
    let n;
    while ((n = walker.nextNode())) {
      if (n.nodeType === Node.ELEMENT_NODE && n.tagName === "BR") {
        if (out && !out.endsWith("\n")) out += "\n";
        continue;
      }
      const el = n.parentElement;
      const inPre = Boolean(el.closest("pre, code"));
      const raw = n.nodeValue;
      if (!inPre && !raw.trim()) continue;
      if (inPre && !raw.trim() && !raw.includes("\n")) {
        if (out && !out.endsWith(" ") && !out.endsWith("\n")) out += " ";
        continue;
      }
      const blk = nearestBlock(el, root);
      if (lastBlock && blk !== lastBlock && out && !out.endsWith("\n")) {
        out += "\n";
      }
      out += inPre ? raw : raw.replace(/[ \t]+/g, " ");
      lastBlock = blk;
    }
    return out.replace(/\r\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  }

  function buildPromptAnchors(promptText) {
    const lines = String(promptText || "")
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter((s) => s.length >= 6);
    const anchors = [];
    // 优先使用最后几行（最靠近助手回复起点），并兼容 Markdown 渲染去掉列表符/尖括号后的文本
    for (let i = lines.length - 1; i >= Math.max(0, lines.length - 6); i--) {
      const line = lines[i];
      anchors.push(line);
      if (line.length > 36) anchors.push(line.slice(-36));
      const noBullet = line.replace(/^[-*]\s+/, "").trim();
      if (noBullet && noBullet !== line && noBullet.length >= 6) anchors.push(noBullet);
      const noAngles = noBullet.replace(/<[^>]*>/g, "").trim();
      if (noAngles && noAngles !== noBullet && noAngles.length >= 6) anchors.push(noAngles);
    }
    return [...new Set(anchors)];
  }

  const TRAILING_UI_LINE_RE =
    /^(copy|copied|regenerate|retry|stop|like|dislike|share|edit|show more|show less|view more|view details|hide details|expand|collapse|复制|已复制|重新生成|重试|停止生成|点赞|踩|分享|编辑|查看更多|查看详情|展开|收起|折叠|\d{1,2}:\d{2}(?:\s*\/\s*\d{1,2}:\d{2})?)$/i;

  const TRANSIENT_STATUS_RE =
    /^(仍在发送中|发送中\.{0,3}|正在发送\.{0,3}|sending\.{0,3}|思考中\.{0,3}|正在思考\.{0,3}|thinking\.{0,3}|生成中\.{0,3}|generating\.{0,3}|加载中\.{0,3}|loading\.{0,3}|查看更多|查看详情|展开|收起|折叠|show more|show less|view more|view details|hide details|正在调用工具\.{0,3}|calling tools?\.{0,3})$/i;

  function cleanTrailingUiNoise(text) {
    const lines = String(text || "")
      .split(/\r?\n/)
      .filter((line) => {
        const s = line.trim();
        if (!s) return true;
        // 剔除 Muse 语音播放器时长（0:00）与发送/思考过渡态文案（仍在发送中）
        if (/^\d{1,2}:\d{2}(?:\s*\/\s*\d{1,2}:\d{2})?$/.test(s)) return false;
        if (TRANSIENT_STATUS_RE.test(s)) return false;
        return true;
      });
    while (lines.length && (!lines[lines.length - 1].trim() ||
           TRAILING_UI_LINE_RE.test(lines[lines.length - 1].trim()))) {
      lines.pop();
    }
    while (lines.length && !lines[0].trim()) {
      lines.shift();
    }
    return lines.join("\n").trim();
  }

  function countOccurrences(haystack, needle) {
    if (!haystack || !needle) return 0;
    let count = 0;
    let pos = 0;
    while ((pos = haystack.indexOf(needle, pos)) !== -1) {
      count++;
      pos += needle.length;
    }
    return count;
  }

  function extractNewRegion(chatText, beforeChatText) {
    if (!beforeChatText) return { region: chatText, matchedBoundary: true };
    if (chatText.startsWith(beforeChatText)) {
      return { region: chatText.slice(beforeChatText.length), matchedBoundary: true };
    }
    // 若聊天区后方存在右侧活动面板等静态 DOM 尾部，先剥离公共尾部再切片
    let coreBefore = beforeChatText;
    let coreChat = chatText;
    let s = 0;
    const maxS = Math.min(beforeChatText.length, chatText.length);
    while (
      s < maxS &&
      beforeChatText.charCodeAt(beforeChatText.length - 1 - s) ===
        chatText.charCodeAt(chatText.length - 1 - s)
    ) {
      s++;
    }
    if (s >= 40) {
      coreBefore = beforeChatText.slice(0, beforeChatText.length - s);
      coreChat = chatText.slice(0, chatText.length - s);
      if (coreChat.startsWith(coreBefore)) {
        return { region: coreChat.slice(coreBefore.length), matchedBoundary: true };
      }
    }
    // 虚拟滚动或末尾时间文案变化导致头部不匹配时，依次用旧文本末尾多个切片定位新区域起点
    const slices = [
      coreBefore.slice(-120),
      coreBefore.length > 240 ? coreBefore.slice(-240, -120) : "",
      coreBefore.length > 360 ? coreBefore.slice(-360, -240) : "",
    ];
    for (const seg of slices) {
      const idx = seg.length >= 24 ? coreChat.lastIndexOf(seg) : -1;
      if (idx >= 0) {
        return { region: coreChat.slice(idx + seg.length), matchedBoundary: true };
      }
    }
    return { region: coreChat, matchedBoundary: false };
  }

  function extractReplyAfterPrompt(chatText, beforeChatText, anchors, beforeAnchorCounts) {
    const { region, matchedBoundary } = extractNewRegion(chatText, beforeChatText);
    if (matchedBoundary) {
      for (const anchor of anchors) {
        const idx = region.lastIndexOf(anchor);
        if (idx >= 0) {
          return cleanTrailingUiNoise(region.slice(idx + anchor.length));
        }
      }
      return "";
    }
    // 未能精确切出边界时：先用计数严格增加的唯一提示词行定位本轮提示词，再越过提示词尾行（防把提示词里的 [GROUPAI_HANDOFF] 当回复）
    for (let i = 0; i < anchors.length; i++) {
      const anchor = anchors[i];
      if (beforeAnchorCounts) {
        const prevCount = beforeAnchorCounts.get(anchor) || 0;
        if (countOccurrences(chatText, anchor) <= prevCount) continue;
      }
      const idx = region.lastIndexOf(anchor);
      if (idx < 0) continue;
      let tail = region.slice(idx + anchor.length);
      if (i > 0) {
        for (let j = 0; j < Math.min(i, 2); j++) {
          const endAnchor = anchors[j];
          const endIdx = tail.indexOf(endAnchor);
          if (endIdx >= 0 && endIdx < 300) {
            tail = tail.slice(endIdx + endAnchor.length);
            break;
          }
        }
      }
      return cleanTrailingUiNoise(tail);
    }
    return "";
  }

  const STOP_BTN_RE = /^(stop|停止)$|\bstop(\s+generating)?\b|停止生成|停止回复|中止生成/i;

  function findStopButtons(composer) {
    const cr = composer ? composer.getBoundingClientRect() : null;
    const hasRect = Boolean(cr && cr.height > 0);
    let pool = [];
    if (hasRect) {
      pool = [...document.querySelectorAll("button")].filter((b) => {
        if (!isVisible(b) || b.disabled) return false;
        const r = b.getBoundingClientRect();
        return r.top >= cr.top - 40 && r.bottom <= cr.bottom + 100;
      });
    } else if (composer) {
      let box = findComposerContainer(composer);
      for (let d = 0; d < 3 && box && box !== document.body; d++) {
        const btns = [...box.querySelectorAll("button")].filter((b) => isVisible(b) && !b.disabled);
        if (btns.length > 0 && btns.length <= 12) {
          pool = btns;
          break;
        }
        if (box.parentElement && box.parentElement !== document.body && box.parentElement.tagName !== "MAIN") {
          box = box.parentElement;
        } else {
          break;
        }
      }
    }
    return pool.filter((b) => STOP_BTN_RE.test(buttonHint(b)));
  }

  function findStopButton(composer, ignoreSet = null) {
    const btns = findStopButtons(composer);
    for (const b of btns) {
      if (ignoreSet && ignoreSet.has(b)) continue;
      return b;
    }
    return null;
  }

  function isGenerating(composer, chatRoot, beforeStopBtns = null) {
    if (findStopButton(composer, beforeStopBtns)) return true;
    const root = chatRoot || document.body;
    const streamingEl = root.querySelector(
      '[data-streaming="true"], [data-status="streaming"]'
    );
    if (streamingEl && isVisible(streamingEl)) return true;
    return false;
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // 最小化/后台标签页下 setTimeout 会被 Chrome 节流到 60s，借助中继 1s SSE tick 尽快唤醒
  function sleepFast(ms) {
    return new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        clearTimeout(t);
        tickListeners.delete(finish);
        resolve();
      };
      const t = setTimeout(finish, ms);
      if (document.hidden) tickListeners.add(finish);
    });
  }

  const MEDIA_URL_EXT_RE = /\.(png|jpe?g|webp|gif|bmp|mp3|wav|ogg|m4a|opus|aac|flac|mp4|webm|mov)(\?|$)/i;

  function mediaSrcOf(el) {
    if (!el) return "";
    if (el.tagName === "A") return el.href || "";
    const direct = el.currentSrc || el.src || el.getAttribute("data-src") || "";
    if (direct) return direct;
    const srcChild = el.querySelector && el.querySelector("source[src]");
    return srcChild ? (srcChild.src || srcChild.getAttribute("src") || "") : "";
  }

  function inferMediaKind(el, src, mime) {
    if (mime) {
      if (mime.startsWith("image/")) return "image";
      if (mime.startsWith("audio/")) return "audio";
      if (mime.startsWith("video/")) return "video";
    }
    if (el) {
      if (el.tagName === "IMG") return "image";
      if (el.tagName === "AUDIO") return "audio";
      if (el.tagName === "VIDEO") return "video";
    }
    if (/\.(mp3|wav|ogg|m4a|opus|aac|flac)(\?|$)/i.test(src || "")) return "audio";
    if (/\.(mp4|webm|mov)(\?|$)/i.test(src || "")) return "video";
    if (/\.(png|jpe?g|webp|gif|bmp)(\?|$)/i.test(src || "")) return "image";
    return "file";
  }

  function mediaElements(chatRoot) {
    const root = chatRoot || document.body;
    const found = [];
    const seenSrc = new Set();
    for (const el of root.querySelectorAll("img, audio, video, a[href]")) {
      if (panel.contains(el)) continue;
      if (el.closest("nav, aside")) continue;
      const src = mediaSrcOf(el);
      if (!src || src.startsWith("data:image/svg") || seenSrc.has(src)) continue;
      if (el.tagName === "A") {
        if (!MEDIA_URL_EXT_RE.test(src) && !el.hasAttribute("download")) continue;
      } else if (el.tagName === "IMG") {
        const alt = (el.getAttribute("alt") || "").trim();
        if (/^(file|document|attachment|icon|avatar|文件|图标|头像)$/i.test(alt)) {
          continue;
        }
        // 优先检查页面实际渲染尺寸（过滤 Muse 文件附件的 3D 文档小图标）
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.width <= 96 && r.height <= 96) {
          continue;
        }
        const nw = el.naturalWidth || 0;
        const nh = el.naturalHeight || 0;
        if (nw > 0 && nh > 0 && nw < 96 && nh < 96) continue;
      }
      seenSrc.add(src);
      found.push(el);
    }
    return found;
  }

  function recentPerfAudioUrls(sincePerfTime, beforeSrcs) {
    try {
      const entries = performance.getEntriesByType("resource") || [];
      const urls = [];
      for (const e of entries) {
        if (e.startTime < sincePerfTime) continue;
        const u = e.name || "";
        if (!u || beforeSrcs.has(u) || u.startsWith(cfg.relay)) continue;
        if (/\.(mp3|wav|ogg|m4a|opus|aac|flac|mp4|webm)(\?|$)/i.test(u) ||
            /\/(tts|audio|voice)\b/i.test(u)) {
          urls.push(u);
        }
      }
      return [...new Set(urls)];
    } catch {
      return [];
    }
  }

  async function fetchBlobSmart(src) {
    // 1. 先带登录态拉取（适用于 muse.ai 同源受保护资源）
    try {
      const r1 = await fetch(src, { credentials: "include" });
      if (r1.ok) return await r1.blob();
    } catch { /* fall through */ }
    // 2. 不带 cookie 重试（适用于带 Access-Control-Allow-Origin: * 的对象存储/CDN 签名 URL）
    try {
      const r2 = await fetch(src, { credentials: "omit" });
      if (r2.ok) return await r2.blob();
    } catch { /* fall through */ }
    return null;
  }

  async function blobToBase64(blob) {
    return await new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result).split(",")[1]);
      fr.onerror = reject;
      fr.readAsDataURL(blob);
    });
  }

  function audioWidgetElements() {
    return [...document.querySelectorAll('[data-testid="hatch-chat-attachment-presentation-audio"]')]
      .filter((el) => !panel.contains(el) && !el.closest("nav, aside"));
  }

  function extractAudioFromWidgets(widgetEls, forceBytes = false) {
    if (!widgetEls || !widgetEls.length) return Promise.resolve({ urls: [], blobs: [], cacheSize: 0 });
    return new Promise((resolve) => {
      const reqId = Math.random().toString(36).slice(2);
      const cleanup = () => {
        for (const el of widgetEls) {
          try { el.removeAttribute("data-muse-audio-req"); } catch {}
        }
      };
      for (const el of widgetEls) {
        try { el.setAttribute("data-muse-audio-req", reqId); } catch {}
      }
      const timer = setTimeout(() => {
        window.removeEventListener("muse-group-chat-extract-audio-result", onRes);
        cleanup();
        resolve({ urls: [], blobs: [], cacheSize: 0 });
      }, 8000);
      const onRes = (ev) => {
        if (!ev.detail || ev.detail.reqId !== reqId) return;
        clearTimeout(timer);
        window.removeEventListener("muse-group-chat-extract-audio-result", onRes);
        cleanup();
        resolve({
          urls: Array.isArray(ev.detail.urls) ? ev.detail.urls : [],
          blobs: Array.isArray(ev.detail.blobs) ? ev.detail.blobs : [],
          cacheSize: Number(ev.detail.cacheSize || 0),
        });
      };
      window.addEventListener("muse-group-chat-extract-audio-result", onRes);
      window.dispatchEvent(new CustomEvent("muse-group-chat-extract-audio", {
        detail: { reqId, forceBytes },
      }));
    });
  }

  function fetchViaBackground(url) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage({ type: "fetch_media", url }, (res) => {
          if (chrome.runtime.lastError) {
            resolve({ ok: false, error: chrome.runtime.lastError.message });
            return;
          }
          resolve(res || { ok: false, error: "empty_response" });
        });
      } catch (e) {
        resolve({ ok: false, error: String(e?.message || e) });
      }
    });
  }

  const CROSS_ORIGIN_SKIP_PAGE_FETCH_RE = /^https?:\/\/[^/]*\.metaaivm\.com\//i;
  const HANDOFF_BLOCK_RE =
    /(?:^|\n)[ \t]*(?:```[a-zA-Z]*[ \t]*\n[ \t]*)?\[\s*GROUPAI_HANDOFF\s*\](?=[ \t]*(?:\n|$|\*{0,2}(?:participants|queue|user_msg|task_plan|prev_turns|handoff|prompt_parts|shared_snapshot)\*{0,2}\s*[:：]))/i;

  async function captureMedia(chatRoot, beforeSrcs, sincePerfTime = 0, beforeAudioWidgets = new Set()) {
    const domCandidates = [];
    const seen = new Set();
    const out = [];
    for (const el of mediaElements(chatRoot)) {
      const src = mediaSrcOf(el);
      if (!src || beforeSrcs.has(src) || seen.has(src)) continue;
      seen.add(src);
      domCandidates.push({ el, src, forcedKind: "" });
    }
    // 按 DOM 节点集合差精准识别本次新出现的 Muse 语音组件（不受虚拟滚动影响）
    const allDocWidgets = audioWidgetElements();
    const freshWidgets = allDocWidgets.filter((el) => !beforeAudioWidgets.has(el));
    const debug = {
      ver: EXT_VERSION,
      totalAudioWidgets: allDocWidgets.length,
      beforeAudioWidgets: beforeAudioWidgets.size,
      newAudioWidgets: freshWidgets.length,
      widgetUrls: [],
      cacheSize: 0,
      captured: 0,
      bgFetched: 0,
      bgErrors: [],
      hookBlobs: 0,
    };

    const fetchOneCandidate = async ({ el, src, forcedKind }) => {
      const kindHint = forcedKind || inferMediaKind(el, src, "");
      const name = src.split("/").pop().split("?")[0] || kindHint;
      try {
        // 1. 页面内直连（跳过已知 CORS 必拒的跨源域名）
        if (!CROSS_ORIGIN_SKIP_PAGE_FETCH_RE.test(src)) {
          const blob = await fetchBlobSmart(src);
          if (blob && blob.size > 0 && blob.size <= 25 * 1024 * 1024) {
            const data_b64 = await blobToBase64(blob);
            const mime = blob.type || (forcedKind === "audio" ? "audio/mpeg" : "application/octet-stream");
            return { kind: forcedKind || inferMediaKind(el, src, mime), mime, name, data_b64 };
          }
        }
        // 2. MV3 后台 Service Worker 无 CORS + 带 Cookie 下载
        if (/^https?:\/\//i.test(src)) {
          const bg = await fetchViaBackground(src);
          if (bg && bg.ok && bg.data_b64) {
            debug.bgFetched++;
            const mime = bg.mime || (forcedKind === "audio" ? "audio/mpeg" : "application/octet-stream");
            return { kind: forcedKind || inferMediaKind(el, src, mime), mime, name, data_b64: bg.data_b64 };
          }
          if (bg) debug.bgErrors.push(`${bg.status || bg.error || "fail"}`);
          return {
            kind: kindHint,
            mime: forcedKind === "audio" ? "audio/mpeg" : "",
            name,
            source_url: src,
          };
        }
      } catch { /* 抓不到的媒体跳过，不阻塞文字回复 */ }
      return null;
    };

    // 图片等 DOM 媒体与语音组件提取完全并发执行；语音组件直接走 page_hook 缓存/静音点播拿字节，跳过对 metaaivm.com 注定失败的后台重试
    const audioPromise = freshWidgets.length > 0
      ? extractAudioFromWidgets(freshWidgets, true)
      : Promise.resolve({ urls: [], blobs: [], cacheSize: 0 });
    const domPromise = Promise.all(domCandidates.slice(0, 10).map(fetchOneCandidate));

    const [extracted, domResults] = await Promise.all([audioPromise, domPromise]);
    for (const item of domResults) {
      if (item) out.push(item);
    }

    debug.widgetUrls = extracted.urls.slice(0, 5);
    debug.cacheSize = extracted.cacheSize || 0;
    const capturedAudioUrls = new Set();
    for (const b of extracted.blobs) {
      if (b && b.data_b64) {
        debug.hookBlobs++;
        if (b.url) {
          capturedAudioUrls.add(b.url);
          capturedAudioUrls.add(b.url.split("?")[0]);
        }
        const name = (b.url || "").split("/").pop().split("?")[0] || "voice.mp3";
        out.push({ kind: "audio", mime: b.mime || "audio/mpeg", name, data_b64: b.data_b64 });
      }
    }

    // 仅对 page_hook 未直接截获到字节的语音 URL 才走降级拉取
    const fallbackAudioCandidates = [];
    if (debug.hookBlobs === 0 || extracted.urls.length > debug.hookBlobs) {
      for (const rawUrl of extracted.urls) {
        let src = rawUrl;
        try { src = new URL(rawUrl, location.href).href; } catch {}
        if (!src || beforeSrcs.has(src) || seen.has(src)) continue;
        if (capturedAudioUrls.has(src) || capturedAudioUrls.has(src.split("?")[0])) continue;
        seen.add(src);
        fallbackAudioCandidates.push({ el: null, src, forcedKind: "audio" });
      }
    }
    if (debug.hookBlobs === 0) {
      for (const src of recentPerfAudioUrls(sincePerfTime, beforeSrcs)) {
        if (seen.has(src) || capturedAudioUrls.has(src)) continue;
        seen.add(src);
        fallbackAudioCandidates.push({ el: null, src, forcedKind: "audio" });
      }
    }
    if (fallbackAudioCandidates.length > 0) {
      const fbResults = await Promise.all(
        fallbackAudioCandidates.slice(0, Math.max(0, 10 - out.length)).map(fetchOneCandidate)
      );
      for (const item of fbResults) {
        if (item) out.push(item);
      }
    }

    debug.captured = out.length;
    return { items: out, debug };
  }

  function looksLikePromptEcho(text, promptText) {
    if (!text) return true;
    const t = text.trim();
    const p = String(promptText || "").trim();
    if (t === p || t.endsWith(p)) return true;
    if (t.startsWith("[多人群聊]") && p.startsWith("[多人群聊]")) return true;
    return false;
  }

  async function runTask(task) {
    if (!onSideChat()) throw new Error("不在绑定的旁路聊天，已拒绝执行");
    const composer = findComposer();
    if (!composer) throw new Error("找不到 Muse 输入框，点面板“校准”重新点选");
    const chatRoot = findChatRoot(composer);

    const beforeNodes = assistantNodes(chatRoot);
    const beforeLastNodeText = beforeNodes.length
      ? (beforeNodes[beforeNodes.length - 1].innerText || "").trim()
      : "";
    const beforeChatText = extractCleanChatText(chatRoot, composer);
    const beforeMedia = new Set(
      mediaElements(chatRoot).map((el) => mediaSrcOf(el)).filter(Boolean)
    );
    const beforeAudioWidgets = new Set(audioWidgetElements());
    const beforeStopBtns = new Set(findStopButtons(composer));
    const taskStartPerf = performance.now();
    const promptAnchors = buildPromptAnchors(task.prompt);
    const beforeAnchorCounts = new Map(
      promptAnchors.map((a) => [a, countOccurrences(beforeChatText, a)])
    );

    setStatus(`${cfg.role} 正在填入消息并发送…`, {
      task_id: task.task_id, state: "sending", generating: true, chars: 0, media_count: 0, force: true,
    });
    setComposerText(composer, task.prompt);
    await sleepFast(120);
    clickSend(composer);
    // 轮询输入框清空（通常 50~150ms 即清，不必死等 800ms）
    for (let i = 0; i < 8 && composerValue(composer); i++) {
      await sleepFast(100);
    }
    if (composerValue(composer)) {
      clickSend(composer);
      for (let i = 0; i < 8 && composerValue(composer); i++) {
        await sleepFast(100);
      }
    }
    if (composerValue(composer)) {
      throw new Error("提示词填入了但没发出去：发送按钮没识别到，" +
                      "在扩展选项页填 sendSelector，或手动点一次发送");
    }

    const sentAt = Date.now();
    const needsHandoff = Array.isArray(task.queue) && task.queue.length > 0;
    const mayGenerateMedia =
      task.identity === "LAST" ||
      Boolean(task.takeover_last) ||
      Boolean(task.parallel) ||
      (Array.isArray(task.bot_list) && task.bot_list.length <= 1);
    setStatus(`${cfg.role} 已发送，等待 Muse 开始响应…`, {
      task_id: task.task_id, state: "waiting_start", generating: false, chars: 0, media_count: 0, force: true,
    });

    // 主动探活监听：只要 Muse 在思考/调用工具/流式输出（停止按钮可见或 DOM 持续活跃），就定期向中继续期心跳，绝不误杀长耗时任务
    return await new Promise((resolve, reject) => {
      let settled = false;
      let last = "";
      let lastMediaCount = 0;
      let stableSince = Date.now();
      let lastDomMutationAt = 0;
      let lastHeartbeatSentAt = Date.now();
      let sawAnyActivity = false;
      let sawStopActive = false;
      let liveState = "waiting_start";
      let liveDetail = `${cfg.role} 已发送，等待 Muse 开始响应…`;
      let liveGenerating = false;
      let checking = false;
      let throttleTimer = null;
      let settleTimer = null;

      const clearSettleTimer = () => {
        if (settleTimer) {
          clearTimeout(settleTimer);
          settleTimer = null;
        }
      };

      const sendLivenessHeartbeat = (force = false) => {
        if (settled) return;
        const now = Date.now();
        if (!force && now - lastHeartbeatSentAt < 6000) return;
        lastHeartbeatSentAt = now;
        setStatus(liveDetail, {
          task_id: task.task_id,
          state: liveState,
          generating: liveGenerating,
          chars: last.length,
          media_count: lastMediaCount,
          force: true,
        });
      };

      const finish = async (result, err) => {
        if (settled) return;
        settled = true;
        currentCancelFn = null;
        if (throttleTimer) { clearTimeout(throttleTimer); throttleTimer = null; }
        clearSettleTimer();
        observer.disconnect();
        tickListeners.delete(check);
        clearInterval(timer);
        if (err) {
          reject(err);
        } else {
          setStatus(`${cfg.role} 正在抓取媒体附件…`, {
            task_id: task.task_id, state: "capturing_media", generating: true,
            chars: String(result || "").length, media_count: lastMediaCount, force: true,
          });
          try {
            const cap = await captureMedia(chatRoot, beforeMedia, taskStartPerf, beforeAudioWidgets);
            resolve({ text: result, media: cap.items, media_debug: cap.debug });
          } catch {
            resolve({ text: result, media: [], media_debug: { ver: EXT_VERSION, err: "capture_failed" } });
          }
        }
      };

      currentCancelFn = () => {
        try {
          const stopBtn = findStopButton(composer, beforeStopBtns);
          if (stopBtn) realClick(stopBtn);
        } catch {}
        const err = new Error("CANCELLED");
        err.isCancelled = true;
        finish(null, err);
      };

      const check = () => {
        if (settled || checking) return;
        checking = true;
        try {
          const now = Date.now();
          let current = "";
          // 策略 1：结构化助手消息节点（若命中）
          const nodes = assistantNodes(chatRoot);
          if (nodes.length > 0) {
            const latest = (nodes[nodes.length - 1].innerText || "").trim();
            const isNewNode = nodes.length > beforeNodes.length || latest !== beforeLastNodeText;
            if (isNewNode && !looksLikePromptEcho(latest, task.prompt)) {
              current = cleanTrailingUiNoise(latest);
            }
          }

          // 策略 2：通用提示词尾锚点切片（严格取刚发出提示词之后的新内容，杜绝误命中历史）
          if (!current) {
            const chatText = extractCleanChatText(chatRoot, composer);
            const afterPrompt = extractReplyAfterPrompt(
              chatText, beforeChatText, promptAnchors, beforeAnchorCounts
            );
            if (afterPrompt && !looksLikePromptEcho(afterPrompt, task.prompt)) {
              current = afterPrompt;
            }
          }

          const newAudioWidgets = audioWidgetElements().filter((el) => !beforeAudioWidgets.has(el)).length;
          const freshMediaCount = mediaElements(chatRoot)
            .filter((el) => !beforeMedia.has(mediaSrcOf(el))).length +
            newAudioWidgets +
            recentPerfAudioUrls(taskStartPerf, beforeMedia).length;
          const stopActive = isGenerating(composer, chatRoot, beforeStopBtns);
          const domRecentlyActive = lastDomMutationAt > 0 && (now - lastDomMutationAt < 10000);

          if (stopActive) sawStopActive = true;
          if (stopActive || current || freshMediaCount > 0) {
            sawAnyActivity = true;
          }

          if (current || freshMediaCount > 0) {
            const mediaTag = freshMediaCount ? ` + ${freshMediaCount} 媒体` : "";
            if (current !== last || freshMediaCount !== lastMediaCount) {
              clearSettleTimer();
              last = current;
              lastMediaCount = freshMediaCount;
              stableSince = now;
              liveState = "streaming";
              liveGenerating = true;
              liveDetail = `${cfg.role} 接收回复中（${last.length} 字${mediaTag}）…`;
              setStatus(liveDetail, {
                task_id: task.task_id, state: liveState, generating: true,
                chars: last.length, media_count: lastMediaCount,
              });
            } else {
              const hasHandoff = HANDOFF_BLOCK_RE.test(last);
              const idleMs = now - stableSince;
              // 只要 Muse 停止按钮仍在（长思考、写共享文件、生图、生成语音等），持续耐心等待并上报活跃心跳
              if (stopActive) {
                clearSettleTimer();
                liveState = "generating";
                liveGenerating = true;
                liveDetail = `${cfg.role} 思考/调用工具中（${last.length} 字${mediaTag}）…`;
                sendLivenessHeartbeat(false);
              } else if (needsHandoff && !hasHandoff) {
                clearSettleTimer();
                // FIRST/MIDDLE 必须等到真实 [GROUPAI_HANDOFF] 区块才允许交棒
                liveState = domRecentlyActive ? "generating" : "waiting_handoff";
                liveGenerating = domRecentlyActive;
                liveDetail = domRecentlyActive
                  ? `${cfg.role} 处理中（${last.length} 字${mediaTag}），等待 [GROUPAI_HANDOFF]…`
                  : `${cfg.role} 已收到 ${last.length} 字${mediaTag}，等待 [GROUPAI_HANDOFF]…`;
                sendLivenessHeartbeat(false);
              } else {
                // 若媒体气泡先于正文挂载（0 字），放宽等待避免误收成纯媒体；若本轮明确观测到停止按钮从出现→消失，缩短收尾等待
                const hasText = Boolean(last && last.trim());
                const requiredStableMs = !hasText
                  ? (mayGenerateMedia ? 4500 : 4000)
                  : (sawStopActive
                      ? (needsHandoff ? 800 : (mayGenerateMedia ? 1200 : 800))
                      : (needsHandoff ? 2000 : (mayGenerateMedia ? 3000 : 2000)));
                if (idleMs >= requiredStableMs) {
                  finish(last, null);
                  return;
                }
                if (!settleTimer) {
                  settleTimer = setTimeout(() => {
                    settleTimer = null;
                    check();
                  }, Math.max(50, requiredStableMs - idleMs + 30));
                }
                liveState = "streaming";
                liveGenerating = true;
                sendLivenessHeartbeat(false);
              }
            }
          } else if (stopActive || domRecentlyActive) {
            // 尚未吐出正文，但 Muse 正在思考/读文件/调工具（活跃响应中！）
            liveState = "generating";
            liveGenerating = true;
            liveDetail = `${cfg.role} 思考/调用工具中…`;
            sendLivenessHeartbeat(false);
          } else {
            // 发送后既没有停止按钮、也没有 DOM 变化与文字输出
            liveState = "waiting_start";
            liveGenerating = false;
            liveDetail = `${cfg.role} 已发送，等待 Muse 开始响应…`;
            if (!sawAnyActivity && now - sentAt >= 120000) {
              finish(null, new Error("发送后超过 120 秒未检测到 Muse 开始响应"));
              return;
            }
            sendLivenessHeartbeat(false);
          }
        } finally {
          checking = false;
        }
      };

      const scheduleCheck = () => {
        if (settled) return;
        lastDomMutationAt = Date.now();
        if (throttleTimer) return;
        throttleTimer = setTimeout(() => {
          throttleTimer = null;
          check();
        }, 150);
      };

      const observer = new MutationObserver(() => scheduleCheck());
      observer.observe(chatRoot, { childList: true, subtree: true, characterData: true });
      tickListeners.add(check);
      const timer = setInterval(check, 1000);
      check();
    });
  }

  // ---------- 中继连接（SSE 实时推任务为主；仅在 SSE 断线时降级轮询与心跳） ----------
  const isStreamOpen = () => Boolean(taskStream && taskStream.readyState === EventSource.OPEN);

  async function tryFetchTask() {
    if (busy || fetchingTask || !onSideChat()) return;
    fetchingTask = true;
    let task = null;
    try {
      const res = await fetch(
        `${cfg.relay}/next-task?role=${encodeURIComponent(cfg.role)}&client_id=${encodeURIComponent(CLIENT_ID)}&ver=${encodeURIComponent(EXT_VERSION)}`);
      const data = await res.json();
      task = data && data.task;
    } catch {
      /* 中继没开，静默重试 */
    } finally {
      fetchingTask = false;
    }
    if (!task || busy) return;
    busy = true;
    activeTaskId = String(task.task_id || "");
    const tag = task.is_initiator ? "（任务发起人）" : "";
    setStatus(`${cfg.role}${tag} 正在回复… Agent 列表：` +
              `[${(task.bot_list || []).join(", ")}]`);
    try {
      const { text, media, media_debug } = await runTask(task);
      await fetch(cfg.relay + "/reply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ task_id: task.task_id, role: cfg.role, text, media, media_debug }),
      });
      setStatus("");
    } catch (err) {
      if (err && err.isCancelled) {
        busy = false;
        setStatus("已中断");
      } else {
        const msg = String(err?.message || err);
        busy = false;
        setStatus("出错：" + msg);
        // 上报 error 字段，触发中继真实故障跳过 / 末位接管机制，而非当成正常发言
        await fetch(cfg.relay + "/reply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ task_id: task.task_id, error: msg }),
        }).catch(() => {});
      }
    } finally {
      currentCancelFn = null;
      activeTaskId = "";
      busy = false;
      // 若队列里还有下一条任务，立刻拉取
      setTimeout(() => tryFetchTask(), 100);
    }
  }

  function syncTaskStream() {
    if (!onSideChat()) {
      if (taskStream) {
        taskStream.close();
        taskStream = null;
        taskStreamUrl = "";
      }
      if (!busy) setStatus(sideChatStatus());
      return;
    }
    const url = `${cfg.relay}/task-stream?role=${encodeURIComponent(cfg.role)}&client_id=${encodeURIComponent(CLIENT_ID)}&ver=${encodeURIComponent(EXT_VERSION)}`;
    if (taskStream && taskStreamUrl === url && taskStream.readyState !== EventSource.CLOSED) {
      return;
    }
    if (taskStream) {
      taskStream.close();
      taskStream = null;
    }
    taskStreamUrl = url;
    try {
      const es = new EventSource(url);
      taskStream = es;
      es.addEventListener("ready", () => tryFetchTask());
      es.addEventListener("wakeup", () => tryFetchTask());
      es.addEventListener("cancel", (e) => {
        if (!currentCancelFn) return;
        let targetTaskId = "";
        try {
          const d = JSON.parse(e.data || "{}");
          if (d && d.task_id) targetTaskId = String(d.task_id);
        } catch {}
        // 无 task_id 表示全局手动中断；带 task_id 时只取消对应任务，防止超时跳过后扩展永久卡死在 busy=true
        if (!targetTaskId || targetTaskId === activeTaskId) {
          currentCancelFn();
        }
      });
      es.addEventListener("tick", () => {
        for (const fn of tickListeners) {
          try { fn(); } catch {}
        }
      });
      es.onerror = () => {
        // 断线由 EventSource 自动重连；若关闭则下次 sync 重建
      };
    } catch { /* 静默降级到轮询 */ }
  }

  async function pollTasks() {
    while (true) {
      syncTaskStream();
      if (!busy && onSideChat()) {
        // SSE 连通期间由 ready/wakeup 实时触发，仅在 SSE 断线时降级轮询与保活
        if (!isStreamOpen()) {
          await tryFetchTask();
          fetch(`${cfg.relay}/heartbeat?role=${encodeURIComponent(cfg.role)}&ver=${encodeURIComponent(EXT_VERSION)}`)
            .catch(() => {});
        }
      } else if (!busy) {
        setStatus(sideChatStatus());
      }
      await sleep(3000);
    }
  }

  chrome.storage.local.get(DEFAULTS, (loaded) => {
    cfg = { ...DEFAULTS, ...loaded };
    cfg.relay = (cfg.relay || DEFAULTS.relay).replace(/\/+$/, "");
    $(".tr-role").textContent = "本机 Agent：" + cfg.role;
    syncTaskStream();
    pollTasks();
  });
})();
