// Muse 多人群聊（原型 v2）content script
// - 用户 + N 个 Muse：每个 Agent 一个 Chrome Profile / 账号，各装一份插件
// - 每个 Agent 绑定一个新建的旁路聊天（不用主聊天）：不在绑定的旁路聊天页面时，
//   插件绝不取任务、绝不往输入框填字，任务留在中继队列里等回到旁路聊天
// - 面板里 @ 单个 Agent 只有它收到；@ 多个时中继随机排 Agent 列表，
//   列表第一位是任务发起人，列表与发起人写进每个 Agent 的请求提示词
// - DOM 识别用启发式 + 可校准选择器；网页改版时点面板“校准”重新点选输入框
(() => {
  if (window.__museGroupChat) return;
  window.__museGroupChat = true;

  const DEFAULTS = { role: "agent_a", relay: "http://127.0.0.1:8765",
                     sideChatUrl: "", composerSelector: "",
                     sendSelector: "", messageSelector: "" };
  let cfg = { ...DEFAULTS };
  const seen = new Set();
  let busy = false;

  // ---------- 面板 UI ----------
  const panel = document.createElement("div");
  panel.id = "muse-group-chat-panel";
  panel.innerHTML = `
    <div class="tr-resize" title="拖动调整大小，双击恢复默认"></div>
    <div class="tr-head"><span>多人群聊</span><span class="tr-role"></span>
      <button class="tr-bind" title="把当前聊天绑定为本 Agent 的群聊旁路聊天">绑定旁路</button>
      <button class="tr-unbind" title="清除当前旁路绑定">解绑</button>
      <button class="tr-cal" title="校准输入框">校准</button>
      <button class="tr-toggle">—</button></div>
    <div class="tr-body">
      <div class="tr-bots"></div>
      <div class="tr-msgs"></div>
      <div class="tr-status"></div>
      <div class="tr-input">
        <textarea rows="2" placeholder="@agent_a 只问一个；@agent_a @agent_b 一起问（随机顺序，第一个是发起人）；不 @ 则问全部在线 Agent"></textarea>
        <button class="tr-send">发送</button>
      </div>
    </div>`;
  document.documentElement.appendChild(panel);
  const $ = (s) => panel.querySelector(s);
  const msgsEl = $(".tr-msgs"), statusEl = $(".tr-status"),
        inputEl = $(".tr-input textarea"), botsEl = $(".tr-bots");

  $(".tr-toggle").onclick = () => panel.classList.toggle("tr-collapsed");

  // ---------- 面板大小：拖左上角调整，记住尺寸，双击恢复默认 ----------
  const DEFAULT_W = 420, DEFAULT_H = 560;
  function applySize(w, h) {
    panel.style.width = Math.max(300, Math.min(w, innerWidth * 0.96)) + "px";
    panel.style.height = Math.max(320, Math.min(h, innerHeight * 0.92)) + "px";
  }
  $(".tr-resize").addEventListener("mousedown", (e) => {
    e.preventDefault();
    const x0 = e.clientX, y0 = e.clientY,
          w0 = panel.offsetWidth, h0 = panel.offsetHeight;
    const move = (ev) => applySize(w0 + (x0 - ev.clientX),
                                   h0 + (y0 - ev.clientY));
    const up = () => {
      removeEventListener("mousemove", move);
      removeEventListener("mouseup", up);
      chrome.storage.local.set({ panelW: panel.offsetWidth,
                                 panelH: panel.offsetHeight });
    };
    addEventListener("mousemove", move);
    addEventListener("mouseup", up);
  });
  $(".tr-resize").addEventListener("dblclick", () => {
    applySize(DEFAULT_W, DEFAULT_H);
    chrome.storage.local.set({ panelW: DEFAULT_W, panelH: DEFAULT_H });
  });
  $(".tr-send").onclick = sendFromPanel;
  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendFromPanel(); }
  });

  function setStatus(t) { statusEl.textContent = t; }

  function addMsg(who, text, media, kind) {
    const div = document.createElement("div");
    div.className = "tr-msg tr-" + (kind || "agent");
    div.innerHTML = `<b></b><p></p>`;
    div.querySelector("b").textContent = who;
    div.querySelector("p").textContent = text;
    for (const m of media || []) {
      const url = cfg.relay + m.url;
      let el;
      if (m.kind === "image") { el = document.createElement("img"); el.src = url; }
      else if (m.kind === "audio") { el = document.createElement("audio"); el.controls = true; el.src = url; }
      else if (m.kind === "video") { el = document.createElement("video"); el.controls = true; el.src = url; }
      else { el = document.createElement("a"); el.href = url; el.textContent = m.name || "附件"; el.target = "_blank"; }
      el.className = "tr-media";
      div.appendChild(el);
    }
    msgsEl.appendChild(div);
    msgsEl.scrollTop = msgsEl.scrollHeight;
  }

  async function sendFromPanel() {
    const text = inputEl.value.trim();
    if (!text) return;
    inputEl.value = "";
    try {
      await fetch(cfg.relay + "/message", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
    } catch {
      setStatus("连不上本地中继，先运行 relay/relay.py");
    }
  }

  // 在线 Agent 列表：点名字把 @名字 插入输入框
  async function refreshBots() {
    try {
      const { online } = await (await fetch(cfg.relay + "/state")).json();
      botsEl.innerHTML = "";
      for (const [name, isOn] of Object.entries(online || {})) {
        const chip = document.createElement("button");
        chip.className = "tr-chip" + (isOn ? " tr-on" : "");
        chip.textContent = "@" + name;
        chip.title = isOn ? "在线，点一下 @ 它" : "离线";
        chip.onclick = () => {
          inputEl.value = (inputEl.value + " @" + name + " ").trimStart();
          inputEl.focus();
        };
        botsEl.appendChild(chip);
      }
    } catch { /* 中继没开 */ }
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
  function findComposer() {
    if (cfg.composerSelector) {
      const el = document.querySelector(cfg.composerSelector);
      if (el) return el;
    }
    const candidates = [...document.querySelectorAll(
      'textarea, [contenteditable="true"], [role="textbox"]')]
      .filter((el) => !panel.contains(el) && el.offsetParent !== null);
    return candidates[candidates.length - 1] || null;
  }

  function setComposerText(el, text) {
    el.focus();
    if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
      const proto = el.tagName === "TEXTAREA"
        ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, "value").set.call(el, text);
      el.dispatchEvent(new Event("input", { bubbles: true }));
    } else {
      document.execCommand("selectAll", false, null);
      document.execCommand("insertText", false, text);
    }
  }

  function realClick(el) {
    const r = el.getBoundingClientRect();
    const opts = { bubbles: true, cancelable: true,
                   clientX: r.left + r.width / 2,
                   clientY: r.top + r.height / 2 };
    for (const type of ["pointerdown", "mousedown", "pointerup",
                        "mouseup", "click"])
      el.dispatchEvent(new MouseEvent(type, opts));
  }

  function clickSend(composer) {
    if (cfg.sendSelector) {
      const btn = document.querySelector(cfg.sendSelector);
      if (btn) { realClick(btn); return true; }
    }
    const buttons = [...document.querySelectorAll("button")]
      .filter((b) => !panel.contains(b) && b.offsetParent !== null &&
                     !b.disabled);
    const labelled = buttons.find((b) =>
      /send|发送/i.test(b.getAttribute("aria-label") || b.textContent || ""));
    if (labelled) { realClick(labelled); return true; }
    // 图标发送键（↑）没有文字标签：取输入框右下最近的按钮
    const cr = composer.getBoundingClientRect();
    const near = buttons
      .map((b) => ({ b, r: b.getBoundingClientRect() }))
      .filter(({ r }) => r.left >= cr.left && r.top >= cr.top - 10 &&
                         r.bottom <= cr.bottom + 80)
      .sort((a, b2) => (b2.r.right - a.r.right) ||
                        (b2.r.bottom - a.r.bottom));
    if (near.length) { realClick(near[0].b); return true; }
    for (const type of ["keydown", "keypress", "keyup"])
      composer.dispatchEvent(new KeyboardEvent(type,
        { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
    return true;
  }

  function assistantTexts() {
    let nodes = [];
    if (cfg.messageSelector) nodes = [...document.querySelectorAll(cfg.messageSelector)];
    if (!nodes.length) {
      nodes = [...document.querySelectorAll(
        '[data-message-author-role="assistant"], [data-role="assistant"], .assistant-message')];
    }
    if (!nodes.length) {
      const blocks = [...document.querySelectorAll("main p, main li")]
        .filter((el) => !panel.contains(el) && el.innerText.trim().length > 1);
      return blocks.length ? [blocks.map((b) => b.innerText).join("\n")] : [];
    }
    return nodes.map((n) => n.innerText.trim()).filter(Boolean);
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function mediaElements() {
    return [...document.querySelectorAll("main img, main audio, main video")]
      .filter((el) => !panel.contains(el) && (el.currentSrc || el.src));
  }

  async function captureMedia(beforeSrcs) {
    const fresh = mediaElements()
      .filter((el) => !beforeSrcs.has(el.currentSrc || el.src)).slice(0, 10);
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
        out.push({ kind, mime: blob.type || "application/octet-stream",
                   name: src.split("/").pop().split("?")[0] || kind,
                   data_b64 });
      } catch { /* 抓不到的媒体跳过，不阻塞文字回复 */ }
    }
    return out;
  }

  async function runTask(task) {
    if (!onSideChat()) throw new Error("不在绑定的旁路聊天，已拒绝执行");
    const composer = findComposer();
    if (!composer) throw new Error("找不到 Muse 输入框，点面板“校准”重新点选");
    const before = assistantTexts();
    const beforeLast = before[before.length - 1] || "";
    const beforeMedia = new Set(mediaElements().map((el) => el.currentSrc || el.src));
    setComposerText(composer, task.prompt);
    await sleep(300);
    clickSend(composer);
    // 发送成功后输入框会清空；没清空说明没点中，再试一次
    await sleep(800);
    const left = (composer.value ?? composer.innerText ?? "").trim();
    if (left) { clickSend(composer); await sleep(800); }
    if ((composer.value ?? composer.innerText ?? "").trim())
      throw new Error("提示词填入了但没发出去：发送按钮没识别到，" +
                      "在扩展选项页填 sendSelector，或手动点一次发送");
    let last = "", stableSince = Date.now();
    const deadline = Date.now() + 240000;
    while (Date.now() < deadline) {
      await sleep(1000);
      const texts = assistantTexts();
      const current = texts[texts.length - 1] || "";
      const isNew = texts.length > before.length || current !== beforeLast;
      if (isNew && current && current !== task.prompt) {
        if (current !== last) { last = current; stableSince = Date.now(); }
        else if (Date.now() - stableSince >= 3000) {
          return { text: last, media: await captureMedia(beforeMedia) };
        }
      }
    }
    if (last) return { text: last, media: await captureMedia(beforeMedia) };
    throw new Error("等待回复超时，可能消息选择器不对，在设置页填助手消息选择器");
  }

  // ---------- 中继连接 ----------
  async function pollTasks() {
    while (true) {
      // 不在绑定的旁路聊天时不取任务：任务留在中继队列，主聊天永不被打扰
      if (!busy && onSideChat()) {
        try {
          const res = await fetch(
            `${cfg.relay}/next-task?role=${encodeURIComponent(cfg.role)}`);
          const { task } = await res.json();
          if (task) {
            busy = true;
            const tag = task.is_initiator ? "（任务发起人）" : "";
            setStatus(`${cfg.role}${tag} 正在回复… Agent 列表：` +
                      `[${(task.bot_list || []).join(", ")}]`);
            try {
              const { text, media } = await runTask(task);
              await fetch(cfg.relay + "/reply", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ task_id: task.task_id, text, media }),
              });
              setStatus("");
            } catch (err) {
              setStatus(String(err.message || err));
              await fetch(cfg.relay + "/reply", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ task_id: task.task_id,
                                       text: "（" + cfg.role + " 这边出错：" + err.message + "）" }),
              }).catch(() => {});
            } finally { busy = false; }
          }
        } catch { /* 中继没开，静默重试 */ }
      } else if (!busy) {
        setStatus(sideChatStatus());
      }
      await sleep(1000);
    }
  }

  function connectEvents() {
    const es = new EventSource(cfg.relay + "/events");
    es.onmessage = (e) => {
      const ev = JSON.parse(e.data);
      if (seen.has(ev.id)) return;
      seen.add(ev.id);
      addMsg(ev.who, ev.text, ev.media, ev.kind);
    };
    es.onerror = () => { es.close(); setTimeout(connectEvents, 3000); };
  }

  chrome.storage.local.get({ ...DEFAULTS, panelW: 0, panelH: 0 },
    (loaded) => {
    cfg = { ...DEFAULTS, ...loaded };
    if (loaded.panelW && loaded.panelH)
      applySize(loaded.panelW, loaded.panelH);
    $(".tr-role").textContent = "本机 Agent：" + cfg.role;
    connectEvents();
    // 心跳独立于任务轮询：执行任务期间也保持在线，不再显示掉线
    const heartbeat = () => {
      if (onSideChat())
        fetch(`${cfg.relay}/heartbeat?role=${encodeURIComponent(cfg.role)}`)
          .catch(() => {});
    };
    heartbeat();
    setInterval(heartbeat, 3000);
    pollTasks();
    refreshBots();
    setInterval(refreshBots, 3000);
  });
})();
