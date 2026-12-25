// Injected into https://muse.ai/* by headless/runner.py.
// Handles Muse side-chat DOM automation and cooperates with
// headless/page_hook.js (loaded via add_init_script) for lazy-audio extraction.
(() => {
  if (window.__museHeadless) return;

  const BLOCK_TAGS = new Set([
    "ADDRESS", "ARTICLE", "ASIDE", "BLOCKQUOTE", "BR", "DD", "DETAILS",
    "DIALOG", "DIV", "DL", "DT", "FIELDSET", "FIGCAPTION", "FIGURE",
    "FOOTER", "FORM", "H1", "H2", "H3", "H4", "H5", "H6", "HEADER", "HR",
    "LI", "MAIN", "NAV", "OL", "P", "PRE", "SECTION", "TABLE", "TBODY",
    "TD", "TFOOT", "TH", "THEAD", "TR", "UL",
  ]);
  const NON_SEND_RE =
    /attach|upload|file|image|photo|mic|voice|record|audio|emoji|new|close|stop|cancel|附件|上传|图片|语音|麦克风|新建|关闭|停止|取消|表情/i;
  const STOP_BTN_RE =
    /^(stop|停止)$|\bstop(\s+generating)?\b|停止生成|停止回复|中止生成/i;
  const TRAILING_UI_LINE_RE =
    /^(copy|copied|regenerate|retry|stop|like|dislike|share|edit|show more|show less|view more|view details|hide details|expand|collapse|复制|已复制|重新生成|重试|停止生成|点赞|踩|分享|编辑|查看更多|查看详情|展开|收起|折叠|\d{1,2}:\d{2}(?:\s*\/\s*\d{1,2}:\d{2})?)$/i;
  const TRANSIENT_STATUS_RE =
    /^(仍在发送中|发送中\.{0,3}|正在发送\.{0,3}|sending\.{0,3}|思考中\.{0,3}|正在思考\.{0,3}|thinking\.{0,3}|生成中\.{0,3}|generating\.{0,3}|加载中\.{0,3}|loading\.{0,3}|查看更多|查看详情|展开|收起|折叠|show more|show less|view more|view details|hide details|正在调用工具\.{0,3}|calling tools?\.{0,3})$/i;
  const HANDOFF_BLOCK_RE =
    /(?:^|\n)[ \t]*(?:```[a-zA-Z]*[ \t]*\n[ \t]*)?(?:#{1,6}[ \t]+)?(?:\*{1,3}|_{1,2})?\[\s*GROUPAI_HANDOFF\s*\](?:\*{1,3}|_{1,2})?(?=[ \t]*(?:\n|$|\*{0,2}(?:participants|queue|user_msg|task_plan|prev_turns|handoff|prompt_parts|shared_snapshot)\*{0,2}\s*[:：]))/i;
  const MEDIA_URL_EXT_RE =
    /\.(png|jpe?g|webp|gif|bmp|mp3|wav|ogg|m4a|opus|aac|flac|mp4|webm|mov)(\?|$)/i;

  let cfg = { composerSelector: "", sendSelector: "", messageSelector: "" };
  let turnState = null;

  function isVisible(el) {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.display !== "none" && cs.visibility !== "hidden" && cs.opacity !== "0";
  }

  function findComposer() {
    if (cfg.composerSelector) {
      const el = document.querySelector(cfg.composerSelector);
      if (el && isVisible(el)) return el;
    }
    const candidates = [...document.querySelectorAll(
      'textarea, [contenteditable="true"], [role="textbox"]'
    )].filter((el) => isVisible(el));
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
      bubbles: true, cancelable: true,
      clientX: r.left + r.width / 2, clientY: r.top + r.height / 2,
    };
    for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
      el.dispatchEvent(new MouseEvent(type, opts));
    }
  }

  function buttonHint(b) {
    return [
      b.getAttribute("aria-label"),
      b.getAttribute("title"),
      b.getAttribute("data-testid"),
      b.textContent,
    ].filter(Boolean).join(" ").trim();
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
      const fr = form.getBoundingClientRect();
      if (fr.height > 0 && fr.height <= 320 &&
          !form.querySelector('[data-testid="hatch-chat-attachment-presentation-audio"]')) {
        return form;
      }
    }
    let node = composer;
    for (let depth = 0; depth < 3 && node.parentElement && node.parentElement !== document.body; depth++) {
      const parent = node.parentElement;
      if (chatRoot && (parent === chatRoot || parent.contains(chatRoot))) break;
      const r = parent.getBoundingClientRect();
      if (r.height === 0 || r.height > 260) break;
      if (parent.querySelector('[data-testid="hatch-chat-attachment-presentation-audio"]')) break;
      node = parent;
    }
    return node;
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

    const cr = composer.getBoundingClientRect();
    const hasRect = cr.width > 0 || cr.height > 0;
    let scopeButtons = buttons;
    if (!hasRect) {
      let box = findComposerContainer(composer);
      for (let d = 0; d < 3 && box && box !== document.body; d++) {
        const btns = [...box.querySelectorAll("button")].filter((b) => isVisible(b) && !b.disabled);
        if (btns.length > 0 && btns.length <= 10) { scopeButtons = btns; break; }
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
          r.left >= cr.left - 20 && r.right <= cr.right + 120 &&
          r.top >= cr.top - 20 && r.bottom <= cr.bottom + 90
        ))
      .sort((a, b2) =>
        ((b2.b.type === "submit") - (a.b.type === "submit")) ||
        (b2.r.right - a.r.right) ||
        (b2.r.bottom - a.r.bottom));
    if (near.length) { realClick(near[0].b); return true; }
    for (const type of ["keydown", "keypress", "keyup"]) {
      composer.dispatchEvent(new KeyboardEvent(type, {
        key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true,
      }));
    }
    return true;
  }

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
        if (btns.length > 0 && btns.length <= 12) { pool = btns; break; }
        if (box.parentElement && box.parentElement !== document.body && box.parentElement.tagName !== "MAIN") {
          box = box.parentElement;
        } else {
          break;
        }
      }
    }
    return pool.filter((b) => STOP_BTN_RE.test(buttonHint(b)));
  }

  function isGenerating(composer, chatRoot, beforeStopBtns) {
    for (const b of findStopButtons(composer)) {
      if (!beforeStopBtns || !beforeStopBtns.has(b)) return true;
    }
    const root = chatRoot || document.body;
    const streamingEl = root.querySelector('[data-streaming="true"], [data-status="streaming"]');
    return Boolean(streamingEl && isVisible(streamingEl));
  }

  function assistantNodes(chatRoot) {
    if (cfg.messageSelector) {
      return [...document.querySelectorAll(cfg.messageSelector)];
    }
    const root = chatRoot || document;
    for (const sel of [
      '[data-message-author-role="assistant"]',
      '[data-role="assistant"]',
      '[data-author="assistant"]',
      '.assistant-message',
    ]) {
      const found = [...root.querySelectorAll(sel)];
      if (found.length) return found;
    }
    return [];
  }

  function nearestBlock(el, root) {
    let node = el;
    while (node && node !== root) {
      if (BLOCK_TAGS.has(node.tagName)) return node;
      node = node.parentElement;
    }
    return root;
  }

  function composerColumnBounds(composer, chatRoot) {
    if (!composer) return null;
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
            if (composerBox && composerBox.contains(node)) return NodeFilter.FILTER_REJECT;
            if (skipTags.has(node.tagName)) return NodeFilter.FILTER_REJECT;
            // 按输入框水平列裁剪：直接剔除左侧旁聊栏与右侧角色/活动记录面板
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
          if (!node.parentElement) return NodeFilter.FILTER_REJECT;
          return node.nodeValue ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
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
      if (lastBlock && blk !== lastBlock && out && !out.endsWith("\n")) out += "\n";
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

  function cleanTrailingUiNoise(text) {
    const lines = String(text || "").split(/\r?\n/).filter((line) => {
      const s = line.trim();
      if (!s) return true;
      if (/^\d{1,2}:\d{2}(?:\s*\/\s*\d{1,2}:\d{2})?$/.test(s)) return false;
      if (TRANSIENT_STATUS_RE.test(s)) return false;
      return true;
    });
    while (lines.length && (!lines[lines.length - 1].trim() ||
           TRAILING_UI_LINE_RE.test(lines[lines.length - 1].trim()))) {
      lines.pop();
    }
    while (lines.length && !lines[0].trim()) lines.shift();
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
    // 若聊天区后方仍有未裁剪到的静态尾部（且不是重复出现的协议块结尾），先剥离公共尾部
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
      const suffix = chatText.slice(chatText.length - s);
      if (!/GROUPAI_HANDOFF|shared_snapshot/i.test(suffix)) {
        coreBefore = beforeChatText.slice(0, beforeChatText.length - s);
        coreChat = chatText.slice(0, chatText.length - s);
        if (coreChat.startsWith(coreBefore)) {
          return { region: coreChat.slice(coreBefore.length), matchedBoundary: true };
        }
      }
    }
    const slices = [
      coreBefore.slice(-120),
      coreBefore.length > 240 ? coreBefore.slice(-240, -120) : "",
      coreBefore.length > 360 ? coreBefore.slice(-360, -240) : "",
    ];
    for (const seg of slices) {
      const idx = seg.length >= 24 ? coreChat.lastIndexOf(seg) : -1;
      if (idx >= 0) return { region: coreChat.slice(idx + seg.length), matchedBoundary: true };
    }
    return { region: coreChat, matchedBoundary: false };
  }

  function extractReplyAfterPrompt(chatText, beforeChatText, anchors, beforeAnchorCounts) {
    const { region, matchedBoundary } = extractNewRegion(chatText, beforeChatText);
    if (matchedBoundary) {
      for (const anchor of anchors) {
        const idx = region.lastIndexOf(anchor);
        if (idx >= 0) return cleanTrailingUiNoise(region.slice(idx + anchor.length));
      }
      // 注意：若因顶部浮条变化 + 新旧回复末尾文本相似导致 region 切偏（未包含任何提示词锚点），
      // 绝不直接返回空串，必须继续走下方基于锚点计数严格递增的全量精确定位！
    }
    const searchText = matchedBoundary ? chatText : region;
    for (let i = 0; i < anchors.length; i++) {
      const anchor = anchors[i];
      if (beforeAnchorCounts) {
        const prevCount = beforeAnchorCounts.get(anchor) || 0;
        if (countOccurrences(chatText, anchor) <= prevCount) continue;
      }
      const idx = searchText.lastIndexOf(anchor);
      if (idx < 0) continue;
      let tail = searchText.slice(idx + anchor.length);
      if (i > 0) {
        for (let j = 0; j < Math.min(i, 2); j++) {
          const endIdx = tail.indexOf(anchors[j]);
          if (endIdx >= 0 && endIdx < 300) {
            tail = tail.slice(endIdx + anchors[j].length);
            break;
          }
        }
      }
      return cleanTrailingUiNoise(tail);
    }
    return "";
  }

  function looksLikePromptEcho(text, promptText) {
    if (!text) return true;
    const t = text.trim();
    const p = String(promptText || "").trim();
    if (t === p || t.endsWith(p)) return true;
    if (t.startsWith("[多人群聊]") && p.startsWith("[多人群聊]")) return true;
    return false;
  }

  function mediaSrcOf(el) {
    if (!el) return "";
    if (el.tagName === "A") return el.href || "";
    const direct = el.currentSrc || el.src || el.getAttribute("data-src") || "";
    if (direct) return direct;
    const srcChild = el.querySelector && el.querySelector("source[src]");
    return srcChild ? (srcChild.src || srcChild.getAttribute("src") || "") : "";
  }

  function buildPromptBubbleAnchors(promptText, tailAnchors) {
    const out = [];
    const lines = String(promptText || "")
      .split(/\r?\n/)
      .map((s) => s.trim());
    for (const line of lines) {
      if ((/^user_msg\s*[:：]/i.test(line) && line.length >= 4) || (line.includes("说：") && line.length >= 4)) {
        out.push(line);
        if (line.length > 36) out.push(line.slice(-36));
      }
    }
    for (const a of tailAnchors || []) out.push(a);
    return [...new Set(out)];
  }

  function findMatchingPromptElements(chatRoot, composer, anchor) {
    const matches = [];
    const seen = new Set();
    if (!anchor) return matches;
    const root = chatRoot || document.body;
    const composerBox = findComposerContainer(composer, root);
    const colBounds = composerColumnBounds(composer, root);
    const skipTags = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "SVG", "TEXTAREA", "INPUT", "NAV", "ASIDE"]);
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, {
      acceptNode(node) {
        if (node.nodeType === Node.ELEMENT_NODE) {
          if (composerBox && composerBox.contains(node)) return NodeFilter.FILTER_REJECT;
          if (skipTags.has(node.tagName)) return NodeFilter.FILTER_REJECT;
          if (colBounds && node !== root && !node.contains(composer)) {
            const nr = node.getBoundingClientRect();
            if (nr.width > 0 && nr.height > 0 &&
                (nr.left >= colBounds.right + 12 || nr.right <= colBounds.left - 12)) {
              return NodeFilter.FILTER_REJECT;
            }
          }
          return NodeFilter.FILTER_SKIP;
        }
        if (!node.nodeValue || !node.nodeValue.includes(anchor)) return NodeFilter.FILTER_SKIP;
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    let n;
    while ((n = walker.nextNode())) {
      if (n.parentElement) {
        const blk = nearestBlock(n.parentElement, root);
        if (blk && !seen.has(blk)) {
          seen.add(blk);
          matches.push(blk);
        }
      }
    }
    if (matches.length > 0) return matches;
    // 若提示词单行被拆进多个 inline span，降级扫块级元素文本
    for (const blk of root.querySelectorAll("p, div, pre, li")) {
      if (composerBox && composerBox.contains(blk)) continue;
      if (blk === root || blk.contains(composer)) continue;
      if (blk.children.length > 8) continue;
      const txt = blk.textContent || "";
      if (txt.length <= 4000 && txt.includes(anchor) && !seen.has(blk)) {
        seen.add(blk);
        matches.push(blk);
      }
    }
    return matches;
  }

  function snapshotPromptMatches(chatRoot, composer, anchors) {
    const existing = new Set();
    for (const anchor of anchors || []) {
      for (const el of findMatchingPromptElements(chatRoot, composer, anchor)) {
        existing.add(el);
      }
    }
    return existing;
  }

  function findLatestPromptElement(chatRoot, composer, anchors, excludeEls = null) {
    if (!anchors || !anchors.length) return null;
    // 优先用最具唯一性的 user_msg / “用户 说：...” 锚点，其次回退尾行定位本轮刚发出的提示词气泡节点
    const ordered = [...anchors].sort((a, b) => {
      const aUser = (/^user_msg\s*[:：]/i.test(a) || a.includes("说：")) ? 0 : 1;
      const bUser = (/^user_msg\s*[:：]/i.test(b) || b.includes("说：")) ? 0 : 1;
      return aUser - bUser;
    });
    for (const anchor of ordered) {
      const matches = findMatchingPromptElements(chatRoot, composer, anchor);
      const fresh = excludeEls ? matches.filter((el) => !excludeEls.has(el)) : matches;
      if (fresh.length > 0) return fresh[fresh.length - 1];
    }
    return null;
  }

  function isStrictlyAfter(anchorEl, targetEl, requireAnchor = false) {
    if (!targetEl) return false;
    if (!anchorEl) return !requireAnchor;
    if (anchorEl === targetEl) return false;
    const pos = anchorEl.compareDocumentPosition(targetEl);
    if (pos & Node.DOCUMENT_POSITION_CONTAINED_BY) return false;
    return Boolean(pos & Node.DOCUMENT_POSITION_FOLLOWING);
  }

  function mediaElements(chatRoot, composer, afterEl = null, requireAnchor = false) {
    const root = chatRoot || document.body;
    const colBounds = composerColumnBounds(composer || findComposer(), root);
    const found = [];
    const seenSrc = new Set();
    if (requireAnchor && !afterEl) return found;
    for (const el of root.querySelectorAll("img, audio, video, a[href]")) {
      if (el.closest("nav, aside")) continue;
      if ((afterEl || requireAnchor) && !isStrictlyAfter(afterEl, el, requireAnchor)) continue;
      if (colBounds) {
        const er = el.getBoundingClientRect();
        if (er.width > 0 && er.height > 0 &&
            (er.left >= colBounds.right + 12 || er.right <= colBounds.left - 12)) {
          continue;
        }
      }
      const src = mediaSrcOf(el);
      if (!src || src.startsWith("data:image/svg") || seenSrc.has(src)) continue;
      if (el.tagName === "A") {
        if (!MEDIA_URL_EXT_RE.test(src) && !el.hasAttribute("download")) continue;
      } else if (el.tagName === "IMG") {
        const alt = (el.getAttribute("alt") || "").trim();
        if (/^(file|document|attachment|icon|avatar|文件|图标|头像)$/i.test(alt)) continue;
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.width <= 96 && r.height <= 96) continue;
        if (el.naturalWidth > 0 && el.naturalHeight > 0 && el.naturalWidth < 96 && el.naturalHeight < 96) continue;
      }
      seenSrc.add(src);
      found.push(el);
    }
    return found;
  }

  function audioWidgetElements(chatRoot) {
    const root = chatRoot || document;
    const inside = [...root.querySelectorAll('[data-testid="hatch-chat-attachment-presentation-audio"]')]
      .filter((el) => !el.closest("nav, aside"));
    if (inside.length > 0 || root === document) return inside;
    return [...document.querySelectorAll('[data-testid="hatch-chat-attachment-presentation-audio"]')]
      .filter((el) => !el.closest("nav, aside"));
  }

  function extractAudioFromWidgets(widgetEls, forceBytes = true) {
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

  window.__museHeadless = {
    configure(newCfg) {
      cfg = { ...cfg, ...(newCfg || {}) };
    },

    hasComposer() {
      return Boolean(findComposer());
    },

    beginTurn(promptText) {
      const composer = findComposer();
      if (!composer) return { ok: false, error: "找不到 Muse 输入框（请检查是否已登录或配置 composer_selector）" };
      const chatRoot = findChatRoot(composer);
      const beforeNodes = assistantNodes(chatRoot);
      const beforeLastNodeText = beforeNodes.length
        ? (beforeNodes[beforeNodes.length - 1].innerText || "").trim()
        : "";
      const beforeChatText = extractCleanChatText(chatRoot, composer);
      const beforeBodyText = chatRoot === document.body
        ? beforeChatText
        : extractCleanChatText(document.body, composer);
      const beforeMedia = new Set(
        mediaElements(chatRoot, composer).map((el) => mediaSrcOf(el)).filter(Boolean)
      );
      const beforeAudioWidgets = new Set(audioWidgetElements(chatRoot));
      const beforeStopBtns = new Set(findStopButtons(composer));
      const anchors = buildPromptAnchors(promptText);
      const promptBubbleAnchors = buildPromptBubbleAnchors(promptText, anchors);
      const beforePromptEls = snapshotPromptMatches(chatRoot, composer, promptBubbleAnchors);
      const beforeAnchorCounts = new Map(
        anchors.map((a) => [a, countOccurrences(beforeChatText, a)])
      );
      const beforeBodyAnchorCounts = new Map(
        anchors.map((a) => [a, countOccurrences(beforeBodyText, a)])
      );
      const obsBounds = composerColumnBounds(composer, chatRoot);
      turnState = {
        promptText: String(promptText || ""),
        beforeNodesLen: beforeNodes.length,
        beforeLastNodeText,
        beforeChatText,
        beforeBodyText,
        beforeMedia,
        beforeAudioWidgets,
        beforeStopBtns,
        anchors,
        promptBubbleAnchors,
        beforePromptEls,
        beforeAnchorCounts,
        beforeBodyAnchorCounts,
        mutationCount: 0,
        lastMutationAt: 0,
      };
      if (window.__museDomObs) {
        try { window.__museDomObs.disconnect(); } catch {}
      }
      const obs = new MutationObserver((records) => {
        if (!turnState) return;
        let inChatCol = !obsBounds;
        if (!inChatCol) {
          for (const rec of records) {
            const t = rec.target;
            const el = t && t.nodeType === Node.ELEMENT_NODE ? t : (t && t.parentElement);
            if (!el) continue;
            if (el === document.body || el === chatRoot) { inChatCol = true; break; }
            const r = el.getBoundingClientRect();
            if (r.width === 0 && r.height === 0) continue;
            if (r.left < obsBounds.right + 12 && r.right > obsBounds.left - 12) {
              inChatCol = true;
              break;
            }
          }
        }
        if (inChatCol) {
          turnState.mutationCount++;
          turnState.lastMutationAt = Date.now();
        }
      });
      obs.observe(chatRoot, { childList: true, subtree: true, characterData: true });
      window.__museDomObs = obs;

      setComposerText(composer, promptText);
      return { ok: true };
    },

    trySend() {
      const composer = findComposer();
      if (!composer) return { ok: false, cleared: false };
      if (!composerValue(composer)) return { ok: true, cleared: true };
      clickSend(composer);
      return { ok: true, cleared: !composerValue(composer) };
    },

    isComposerEmpty() {
      const composer = findComposer();
      return !composer || !composerValue(composer);
    },

    hasSendActivity() {
      const composer = findComposer();
      if (!composer || !composerValue(composer)) return true;
      const chatRoot = findChatRoot(composer);
      if (isGenerating(composer, chatRoot, turnState ? turnState.beforeStopBtns : null)) return true;
      return Boolean(turnState && turnState.mutationCount > 0);
    },

    pollTurn() {
      if (!turnState) return { ok: false, error: "no_turn" };
      const composer = findComposer();
      const chatRoot = findChatRoot(composer);
      let current = "";
      const nodes = assistantNodes(chatRoot);
      if (nodes.length > 0) {
        const latest = (nodes[nodes.length - 1].innerText || "").trim();
        const isNewNode = nodes.length > turnState.beforeNodesLen || latest !== turnState.beforeLastNodeText;
        if (isNewNode && !looksLikePromptEcho(latest, turnState.promptText)) {
          current = cleanTrailingUiNoise(latest);
        }
      }
      if (!current) {
        const chatText = extractCleanChatText(chatRoot, composer);
        const afterPrompt = extractReplyAfterPrompt(
          chatText, turnState.beforeChatText, turnState.anchors, turnState.beforeAnchorCounts
        );
        if (afterPrompt && !looksLikePromptEcho(afterPrompt, turnState.promptText)) {
          current = afterPrompt;
        }
      }
      // 兜底：若 chatRoot 选窄了导致未读到正文，回退扫描整个 document.body（排除 nav/aside/输入框）
      if (!current && chatRoot !== document.body) {
        const bodyText = extractCleanChatText(document.body, composer);
        const afterPromptBody = extractReplyAfterPrompt(
          bodyText, turnState.beforeBodyText, turnState.anchors, turnState.beforeBodyAnchorCounts
        );
        if (afterPromptBody && !looksLikePromptEcho(afterPromptBody, turnState.promptText)) {
          current = afterPromptBody;
        }
      }
      const promptEl = findLatestPromptElement(
        chatRoot, composer, turnState.promptBubbleAnchors || turnState.anchors, turnState.beforePromptEls
      );
      const freshAudioCount = audioWidgetElements(chatRoot)
        .filter((el) => !turnState.beforeAudioWidgets.has(el) && isStrictlyAfter(promptEl, el, true)).length;
      const freshDomMediaCount = mediaElements(chatRoot, composer, promptEl, true)
        .filter((el) => !turnState.beforeMedia.has(mediaSrcOf(el))).length;
      const stopActive = isGenerating(composer, chatRoot, turnState.beforeStopBtns);
      const domRecentlyActive =
        turnState.lastMutationAt > 0 && (Date.now() - turnState.lastMutationAt < 10000);
      return {
        ok: true,
        text: current,
        hasHandoff: HANDOFF_BLOCK_RE.test(current),
        freshMediaCount: freshDomMediaCount + freshAudioCount,
        freshAudioCount,
        stopActive,
        domRecentlyActive,
      };
    },

    async collectMedia() {
      if (!turnState) return { domUrls: [], audioBlobs: [], audioUrls: [], newAudioWidgets: 0, cacheSize: 0 };
      const composer = findComposer();
      const chatRoot = findChatRoot(composer);
      const promptEl = findLatestPromptElement(
        chatRoot, composer, turnState.promptBubbleAnchors || turnState.anchors, turnState.beforePromptEls
      );
      const domUrls = [];
      for (const el of mediaElements(chatRoot, composer, promptEl, true)) {
        const src = mediaSrcOf(el);
        if (!src || turnState.beforeMedia.has(src)) continue;
        const kind = el.tagName === "IMG" ? "image"
          : el.tagName === "AUDIO" ? "audio"
          : el.tagName === "VIDEO" ? "video"
          : "";
        domUrls.push({ src, kind, name: (src.split("/").pop() || "").split("?")[0] });
      }
      const freshWidgets = audioWidgetElements(chatRoot)
        .filter((el) => !turnState.beforeAudioWidgets.has(el) && isStrictlyAfter(promptEl, el, true));
      let audioRes = { urls: [], blobs: [], cacheSize: 0 };
      if (freshWidgets.length > 0) {
        audioRes = await extractAudioFromWidgets(freshWidgets, true);
      }
      // 顺便给新 DOM 图片做页面内 blob 转 base64（防止缓存图片未触发 Playwright response 事件）
      for (const d of domUrls) {
        if (d.kind === "image" && d.src && d.src.startsWith("blob:")) {
          try {
            const resp = await fetch(d.src);
            if (resp.ok) {
              const blob = await resp.blob();
              if (blob.size > 4096 && blob.size <= 25 * 1024 * 1024) {
                const b64 = await new Promise((resolve, reject) => {
                  const fr = new FileReader();
                  fr.onload = () => resolve(String(fr.result).split(",")[1]);
                  fr.onerror = reject;
                  fr.readAsDataURL(blob);
                });
                d.data_b64 = b64;
                d.mime = blob.type || "image/webp";
              }
            }
          } catch {}
        }
      }
      return {
        domUrls: domUrls.slice(0, 10),
        audioBlobs: audioRes.blobs || [],
        audioUrls: audioRes.urls || [],
        newAudioWidgets: freshWidgets.length,
        cacheSize: audioRes.cacheSize || 0,
      };
    },

    clickStop() {
      const composer = findComposer();
      for (const b of findStopButtons(composer)) {
        if (!turnState || !turnState.beforeStopBtns.has(b)) {
          realClick(b);
          return true;
        }
      }
      return false;
    },

    debugSnapshot() {
      const composer = findComposer();
      const chatRoot = findChatRoot(composer);
      const chatText = extractCleanChatText(chatRoot, composer);
      const nodes = assistantNodes(chatRoot);
      const composerBox = findComposerContainer(composer, chatRoot);
      const info = {
        url: location.href,
        hasComposer: Boolean(composer),
        composerTag: composer ? composer.tagName : "",
        chatRootTag: chatRoot ? chatRoot.tagName : "",
        chatRootCls: chatRoot && typeof chatRoot.className === "string" ? chatRoot.className.slice(0, 120) : "",
        composerBoxTag: composerBox ? composerBox.tagName : "",
        composerBoxTextLen: composerBox ? (composerBox.innerText || "").length : 0,
        nodesLen: nodes.length,
        chatTextLen: chatText.length,
        chatTextTail: chatText.slice(-600),
      };
      if (turnState) {
        const reg = extractNewRegion(chatText, turnState.beforeChatText);
        info.beforeNodesLen = turnState.beforeNodesLen;
        info.beforeChatTextLen = turnState.beforeChatText.length;
        info.beforeChatTextTail = turnState.beforeChatText.slice(-200);
        info.matchedBoundary = reg.matchedBoundary;
        info.regionLen = reg.region.length;
        info.regionSample = reg.region.slice(0, 600);
        info.anchors = turnState.anchors.slice(0, 6);
        info.mutationCount = turnState.mutationCount;
        info.promptTail = turnState.promptText.slice(-240);
      }
      return info;
    },

    endTurn() {
      if (window.__museDomObs) {
        try { window.__museDomObs.disconnect(); } catch {}
        window.__museDomObs = null;
      }
      turnState = null;
    },
  };
})();
