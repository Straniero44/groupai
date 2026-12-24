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
  let cfg = { ...DEFAULTS };
  let busy = false;
  let taskStream = null;
  let taskStreamUrl = "";
  const tickListeners = new Set();

  // ---------- 面板 UI ----------
  const panel = document.createElement("div");
  panel.id = "muse-group-chat-panel";
  panel.innerHTML = `
    <div class="tr-head"><span>多人群聊 v0.6.2</span><span class="tr-role"></span>
      <button class="tr-bind" title="把当前聊天绑定为本 Agent 的群聊旁路聊天">绑定旁路</button>
      <button class="tr-unbind" title="清除当前旁路绑定">解绑</button>
      <button class="tr-cal" title="校准输入框">校准</button>
      <button class="tr-toggle">—</button></div>
    <div class="tr-body"><div class="tr-status"></div></div>`;
  document.documentElement.appendChild(panel);
  const $ = (s) => panel.querySelector(s);
  const statusEl = $(".tr-status");

  $(".tr-toggle").onclick = () => panel.classList.toggle("tr-collapsed");

  function setStatus(t) { statusEl.textContent = t; }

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
    setStatus(cfg.role + " 已绑定旁路聊天：" + url);
  };

  $(".tr-unbind").onclick = () => {
    cfg.sideChatUrl = "";
    chrome.storage.local.set({ sideChatUrl: "" });
    setStatus(cfg.role + " 已清除旁路绑定，打开要绑定的旁路后点“绑定旁路”");
  };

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
    const cr = composer.getBoundingClientRect();
    const near = buttons
      .filter((b) => !NON_SEND_RE.test(buttonHint(b)))
      .map((b) => ({ b, r: b.getBoundingClientRect() }))
      .filter(({ r }) =>
        r.left >= cr.left - 20 &&
        r.right <= cr.right + 120 &&
        r.top >= cr.top - 20 &&
        r.bottom <= cr.bottom + 90)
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

  function findChatRoot(composer) {
    const main = document.querySelector("main");
    if (main && isVisible(main)) return main;
    // 从 composer 向上找包含消息列表的最近大容器（不含侧边栏）
    let node = composer ? composer.parentElement : null;
    while (node && node !== document.body) {
      const r = node.getBoundingClientRect();
      if (r.height > window.innerHeight * 0.55 && r.width > 360) {
        return node;
      }
      node = node.parentElement;
    }
    return document.body;
  }

  function findComposerContainer(composer) {
    if (!composer) return null;
    const form = composer.closest("form");
    if (form) return form;
    let node = composer;
    while (node.parentElement && node.parentElement !== document.body) {
      const r = node.parentElement.getBoundingClientRect();
      if (r.height > 260) break;
      node = node.parentElement;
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

  function extractCleanChatText(chatRoot, composer) {
    const root = chatRoot || document.body;
    const composerBox = findComposerContainer(composer);
    const skipTags = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "SVG", "TEXTAREA", "INPUT"]);
    let out = "";
    let lastBlock = null;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const el = node.parentElement;
        if (!el) return NodeFilter.FILTER_REJECT;
        if (panel.contains(el)) return NodeFilter.FILTER_REJECT;
        if (composerBox && composerBox.contains(el)) return NodeFilter.FILTER_REJECT;
        if (skipTags.has(el.tagName)) return NodeFilter.FILTER_REJECT;
        if (el.closest("nav, aside")) return NodeFilter.FILTER_REJECT;
        return node.nodeValue
          ? NodeFilter.FILTER_ACCEPT
          : NodeFilter.FILTER_SKIP;
      },
    });
    let n;
    while ((n = walker.nextNode())) {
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
    /^(copy|copied|regenerate|retry|stop|like|dislike|share|edit|复制|已复制|重新生成|重试|停止生成|点赞|踩|分享|编辑|\d{1,2}:\d{2}(?:\s*\/\s*\d{1,2}:\d{2})?)$/i;

  const TRANSIENT_STATUS_RE =
    /^(仍在发送中|发送中\.{0,3}|正在发送\.{0,3}|sending\.{0,3}|思考中\.{0,3}|正在思考\.{0,3}|thinking\.{0,3}|生成中\.{0,3}|generating\.{0,3}|加载中\.{0,3}|loading\.{0,3})$/i;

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

  function extractNewRegion(chatText, beforeChatText) {
    if (!beforeChatText) return chatText;
    if (chatText.startsWith(beforeChatText)) {
      return chatText.slice(beforeChatText.length);
    }
    // 虚拟滚动导致头部裁剪时，用旧文本尾部定位新区域起点
    const tail = beforeChatText.slice(-120);
    const idx = tail.length >= 20 ? chatText.lastIndexOf(tail) : -1;
    if (idx >= 0) return chatText.slice(idx + tail.length);
    return chatText;
  }

  function extractReplyAfterPrompt(chatText, beforeChatText, anchors) {
    const region = extractNewRegion(chatText, beforeChatText);
    for (const anchor of anchors) {
      const idx = region.lastIndexOf(anchor);
      if (idx >= 0) {
        const tail = region.slice(idx + anchor.length);
        return cleanTrailingUiNoise(tail);
      }
    }
    return "";
  }

  function isGenerating(composer, chatRoot) {
    const cr = composer ? composer.getBoundingClientRect() : null;
    if (cr && cr.height > 0) {
      const stopBtns = [...document.querySelectorAll("button")].filter((b) => {
        if (!isVisible(b) || b.disabled) return false;
        const r = b.getBoundingClientRect();
        const nearComposer = r.top >= cr.top - 40 && r.bottom <= cr.bottom + 100;
        return nearComposer && /\bstop(\s+generating)?\b|停止生成|停止回复|中止生成/i.test(buttonHint(b));
      });
      if (stopBtns.length) return true;
    }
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

  function mediaElements(chatRoot) {
    const root = chatRoot || document.body;
    return [...root.querySelectorAll("img, audio, video")]
      .filter((el) => {
        if (panel.contains(el)) return false;
        if (el.closest("nav, aside")) return false;
        const src = el.currentSrc || el.src;
        if (!src || src.startsWith("data:image/svg")) return false;
        if (el.tagName === "IMG") {
          const alt = (el.getAttribute("alt") || "").trim();
          if (/^(file|document|attachment|icon|avatar|文件|图标|头像)$/i.test(alt)) {
            return false;
          }
          // 优先检查页面实际渲染尺寸（过滤 Muse 文件附件的 3D 文档小图标）
          const r = el.getBoundingClientRect();
          if (r.width > 0 && r.height > 0 && r.width <= 96 && r.height <= 96) {
            return false;
          }
          const nw = el.naturalWidth || 0;
          const nh = el.naturalHeight || 0;
          if (nw > 0 && nh > 0 && nw < 96 && nh < 96) return false;
        }
        return true;
      });
  }

  async function captureMedia(chatRoot, beforeSrcs) {
    const fresh = mediaElements(chatRoot)
      .filter((el) => !beforeSrcs.has(el.currentSrc || el.src))
      .slice(0, 10);
    const out = [];
    for (const el of fresh) {
      try {
        const src = el.currentSrc || el.src;
        const resp = await fetch(src, { credentials: "include" });
        const blob = await resp.blob();
        if (!blob.size || blob.size > 25 * 1024 * 1024) continue;
        const data_b64 = await new Promise((resolve, reject) => {
          const fr = new FileReader();
          fr.onload = () => resolve(String(fr.result).split(",")[1]);
          fr.onerror = reject;
          fr.readAsDataURL(blob);
        });
        const kind = el.tagName === "IMG" ? "image"
          : el.tagName === "AUDIO" ? "audio" : "video";
        out.push({
          kind,
          mime: blob.type || "application/octet-stream",
          name: src.split("/").pop().split("?")[0] || kind,
          data_b64,
        });
      } catch { /* 抓不到的媒体跳过，不阻塞文字回复 */ }
    }
    return out;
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
      mediaElements(chatRoot).map((el) => el.currentSrc || el.src)
    );
    const promptAnchors = buildPromptAnchors(task.prompt);

    setComposerText(composer, task.prompt);
    await sleepFast(300);
    clickSend(composer);
    // 发送成功后输入框会清空；没清空说明没点中，再试一次
    await sleepFast(800);
    if (composerValue(composer)) { clickSend(composer); await sleepFast(800); }
    if (composerValue(composer)) {
      throw new Error("提示词填入了但没发出去：发送按钮没识别到，" +
                      "在扩展选项页填 sendSelector，或手动点一次发送");
    }

    setStatus(`${cfg.role} 已发送，等待回复…`);
    const deadline = Date.now() + 230000;
    const needsHandoff = Array.isArray(task.queue) && task.queue.length > 0;
    const mayGenerateMedia =
      task.identity === "LAST" ||
      Boolean(task.takeover_last) ||
      Boolean(task.parallel) ||
      (Array.isArray(task.bot_list) && task.bot_list.length <= 1);

    // 使用 MutationObserver + 中继 2s SSE tick + 定时兜底，后台标签页不被 Chrome 60s 节流卡死
    return await new Promise((resolve, reject) => {
      let settled = false;
      let last = "";
      let lastMediaCount = 0;
      let stableSince = Date.now();
      let checking = false;

      const finish = async (result, err) => {
        if (settled) return;
        settled = true;
        observer.disconnect();
        tickListeners.delete(check);
        clearInterval(timer);
        if (err) {
          reject(err);
        } else {
          try {
            const media = await captureMedia(chatRoot, beforeMedia);
            resolve({ text: result, media });
          } catch {
            resolve({ text: result, media: [] });
          }
        }
      };

      const check = () => {
        if (settled || checking) return;
        checking = true;
        try {
          if (Date.now() >= deadline) {
            if (last) {
              finish(last, null);
            } else {
              finish(null, new Error("等待回复超时，请检查页面是否正常回复或在扩展选项页配置 messageSelector"));
            }
            return;
          }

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

          // 策略 2：通用提示词尾锚点切片（仅在本次新增文本区域里、严格取刚发出提示词之后的新内容）
          if (!current) {
            const chatText = extractCleanChatText(chatRoot, composer);
            const afterPrompt = extractReplyAfterPrompt(chatText, beforeChatText, promptAnchors);
            if (afterPrompt && !looksLikePromptEcho(afterPrompt, task.prompt)) {
              current = afterPrompt;
            }
          }

          const freshMediaCount = mediaElements(chatRoot)
            .filter((el) => !beforeMedia.has(el.currentSrc || el.src)).length;
          const generating = isGenerating(composer, chatRoot);

          if (current || freshMediaCount > 0) {
            if (current !== last || freshMediaCount !== lastMediaCount) {
              last = current;
              lastMediaCount = freshMediaCount;
              stableSince = Date.now();
              setStatus(`${cfg.role} 接收回复中（${last.length} 字${freshMediaCount ? ` + ${freshMediaCount} 媒体` : ""}）…`);
            } else if (generating && Date.now() - stableSince < 25000) {
              // 仍在流式生成或调用工具（生图/语音），不提前截断（但最多等 25 秒无变化兜底防死等）
              setStatus(`${cfg.role} 仍在生成/调用工具中（${last.length} 字）…`);
            } else {
              const requiredStableMs =
                (needsHandoff && last.includes("[GROUPAI_HANDOFF]")) ? 3000 :
                mayGenerateMedia ? 5000 : 3500;
              if (Date.now() - stableSince >= requiredStableMs) {
                finish(last, null);
              }
            }
          }
        } finally {
          checking = false;
        }
      };

      const observer = new MutationObserver(() => check());
      observer.observe(chatRoot, { childList: true, subtree: true, characterData: true });
      tickListeners.add(check);
      const timer = setInterval(check, 1000);
      check();
    });
  }

  // ---------- 中继连接（SSE 实时推任务 + 轮询兜底，防 Chrome 后台标签节流） ----------
  async function tryFetchTask() {
    if (busy || !onSideChat()) return;
    try {
      const res = await fetch(
        `${cfg.relay}/next-task?role=${encodeURIComponent(cfg.role)}`);
      const { task } = await res.json();
      if (!task) return;
      busy = true;
      const tag = task.is_initiator ? "（任务发起人）" : "";
      setStatus(`${cfg.role}${tag} 正在回复… Agent 列表：` +
                `[${(task.bot_list || []).join(", ")}]`);
      try {
        const { text, media } = await runTask(task);
        await fetch(cfg.relay + "/reply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ task_id: task.task_id, text, media }),
        });
        setStatus("");
      } catch (err) {
        const msg = String(err?.message || err);
        setStatus("出错：" + msg);
        // 上报 error 字段，触发中继真实故障跳过 / 末位接管机制，而非当成正常发言
        await fetch(cfg.relay + "/reply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ task_id: task.task_id, error: msg }),
        }).catch(() => {});
      } finally {
        busy = false;
        // 若队列里还有下一条任务，立刻拉取
        setTimeout(() => tryFetchTask(), 100);
      }
    } catch { /* 中继没开，静默重试 */ }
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
    const url = `${cfg.relay}/task-stream?role=${encodeURIComponent(cfg.role)}`;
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
      es.addEventListener("tick", () => {
        for (const fn of tickListeners) {
          try { fn(); } catch {}
        }
        if (!busy) tryFetchTask();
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
        await tryFetchTask();
      } else if (!busy) {
        setStatus(sideChatStatus());
      }
      await sleep(2000);
    }
  }

  chrome.storage.local.get(DEFAULTS, (loaded) => {
    cfg = { ...DEFAULTS, ...loaded };
    $(".tr-role").textContent = "本机 Agent：" + cfg.role;
    const heartbeat = () => {
      syncTaskStream();
      if (onSideChat())
        fetch(`${cfg.relay}/heartbeat?role=${encodeURIComponent(cfg.role)}`)
          .catch(() => {});
    };
    heartbeat();
    setInterval(heartbeat, 3000);
    pollTasks();
  });
})();
