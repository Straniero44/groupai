// Runs in MAIN world on https://muse.ai/* to inspect React Fiber audio attachments
// and silently capture lazy-loaded audio URLs for [data-testid="hatch-chat-attachment-presentation-audio"].
(() => {
  if (window.__museAudioHookInstalled) return;
  window.__museAudioHookInstalled = true;

  let captureActive = false;
  let capturedUrls = [];
  let capturedBlobs = [];
  const blobUrlToData = new Map();

  function recordUrl(u) {
    if (!u || typeof u !== "string") return;
    if (!/^(https?:|blob:|\/api\/|\/files\/)/i.test(u)) return;
    if (!capturedUrls.includes(u)) capturedUrls.push(u);
  }

  async function bufToBase64(buf) {
    const bytes = new Uint8Array(buf);
    let bin = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
    }
    return btoa(bin);
  }

  async function recordAudioBlob(blob, urlHint) {
    try {
      if (!blob || !blob.size || blob.size > 25 * 1024 * 1024) return;
      const buf = await blob.arrayBuffer();
      const data_b64 = await bufToBase64(buf);
      capturedBlobs.push({
        url: urlHint || "",
        mime: blob.type || "audio/mpeg",
        data_b64,
      });
    } catch {}
  }

  // Track URL.createObjectURL for audio blobs
  const origCreateObjUrl = URL.createObjectURL.bind(URL);
  URL.createObjectURL = function (obj) {
    const u = origCreateObjUrl(obj);
    try {
      if (obj instanceof Blob && (!obj.type || obj.type.startsWith("audio/") || obj.type === "application/octet-stream")) {
        blobUrlToData.set(u, obj);
        if (captureActive) {
          recordUrl(u);
          recordAudioBlob(obj, u);
        }
      }
    } catch {}
    return u;
  };

  // Hook window.Audio & HTMLMediaElement.prototype.play for silent lazy-audio capture
  const OrigAudio = window.Audio;
  if (typeof OrigAudio === "function") {
    window.Audio = function (src) {
      if (captureActive && src) recordUrl(String(src));
      const inst = new OrigAudio(src);
      if (captureActive) inst.muted = true;
      return inst;
    };
    window.Audio.prototype = OrigAudio.prototype;
  }

  const origPlay = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...args) {
    if (captureActive) {
      const s = this.currentSrc || this.src;
      if (s) recordUrl(s);
      try {
        this.muted = true;
        this.pause();
      } catch {}
      return Promise.resolve();
    }
    return origPlay.apply(this, args);
  };

  const srcDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, "src");
  if (srcDesc && srcDesc.set) {
    Object.defineProperty(HTMLMediaElement.prototype, "src", {
      configurable: true,
      enumerable: srcDesc.enumerable,
      get: srcDesc.get,
      set(val) {
        if (captureActive && val) recordUrl(String(val));
        return srcDesc.set.call(this, val);
      },
    });
  }

  // Hook fetch during silent capture to catch audio/* or binary file UUID responses
  const origFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    const p = origFetch(input, init);
    if (captureActive) {
      const url = typeof input === "string" ? input : (input && input.url) || "";
      p.then((resp) => {
        try {
          if (!resp.ok) return;
          const ct = (resp.headers.get("content-type") || "").toLowerCase();
          const isAudioOrBinary =
            ct.startsWith("audio/") ||
            ct.includes("octet-stream") ||
            /\.(mp3|wav|ogg|m4a|opus|aac|flac)(\?|$)/i.test(url) ||
            (!ct.includes("json") && !ct.includes("text/") && !ct.includes("html") &&
             !ct.includes("javascript") && !ct.startsWith("image/") && /file|media|audio|voice|attachment|storage|blob/i.test(url));
          if (isAudioOrBinary) {
            recordUrl(url);
            resp.clone().blob().then((b) => recordAudioBlob(b, url)).catch(() => {});
          }
        } catch {}
      }).catch(() => {});
    }
    return p;
  };

  // Also hook XMLHttpRequest for audio arraybuffer/blob downloads during silent capture
  const origXhrOpen = XMLHttpRequest.prototype.open;
  const origXhrSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__museUrl = String(url || "");
    return origXhrOpen.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    if (captureActive) {
      this.addEventListener("load", () => {
        try {
          const url = this.__museUrl || "";
          const ct = (this.getResponseHeader("content-type") || "").toLowerCase();
          if (ct.startsWith("audio/") || /\.(mp3|wav|ogg|m4a|opus|aac|flac)(\?|$)/i.test(url)) {
            recordUrl(url);
            if (this.response instanceof Blob) {
              recordAudioBlob(this.response, url);
            } else if (this.response instanceof ArrayBuffer) {
              recordAudioBlob(new Blob([this.response], { type: ct || "audio/mpeg" }), url);
            }
          }
        } catch {}
      });
    }
    return origXhrSend.apply(this, args);
  };

  function isLikelyAudioUrl(str, keyHint) {
    if (typeof str !== "string") return false;
    const s = str.trim();
    if (s.length < 8 || s.length > 2000) return false;
    if (!/^(https?:\/\/|blob:|\/api\/|\/files\/)/i.test(s)) return false;
    if (/\.(png|jpe?g|webp|gif|svg|css|js)(\?|$)/i.test(s)) return false;
    if (/\.(mp3|wav|ogg|m4a|opus|aac|flac)(\?|$)/i.test(s)) return true;
    if (/audio|voice|tts|speech|sound/i.test(s)) return true;
    if (keyHint && /src|url|uri|href|link|audio|voice|media|file|download|stream|signed|asset|object|blob|source/i.test(keyHint)) return true;
    return false;
  }

  function scanObjectForAudioUrls(rootObj, found, maxDepth = 6) {
    const visited = new Set();
    const stack = [{ obj: rootObj, depth: 0, key: "" }];
    let steps = 0;
    while (stack.length && steps < 800) {
      steps++;
      const { obj, depth, key } = stack.pop();
      if (!obj || depth > maxDepth) continue;
      if (typeof obj === "string") {
        if (isLikelyAudioUrl(obj, key)) found.add(obj.trim());
        continue;
      }
      if (typeof obj !== "object") continue;
      if (obj instanceof Node || obj === window || obj === document) continue;
      if (visited.has(obj)) continue;
      visited.add(obj);
      if (Array.isArray(obj)) {
        for (let i = 0; i < Math.min(obj.length, 25); i++) {
          stack.push({ obj: obj[i], depth: depth + 1, key });
        }
      } else {
        const keys = Object.keys(obj);
        for (let i = 0; i < Math.min(keys.length, 40); i++) {
          const k = keys[i];
          if (k.startsWith("_owner") || k === "children" || k === "return" || k === "sibling" || k === "child") {
            continue;
          }
          try {
            stack.push({ obj: obj[k], depth: depth + 1, key: k });
          } catch {}
        }
      }
    }
  }

  function extractUrlsFromFiber(el) {
    const found = new Set();
    const candidates = [el, ...el.querySelectorAll("button, [role='slider']")];
    for (const node of candidates) {
      let fiber = null;
      for (const k of Object.keys(node)) {
        if (k.startsWith("__reactFiber$") || k.startsWith("__reactInternalInstance$")) {
          fiber = node[k];
        } else if (k.startsWith("__reactProps$")) {
          scanObjectForAudioUrls(node[k], found, 5);
        }
      }
      let cur = fiber;
      for (let hops = 0; cur && hops < 16; hops++, cur = cur.return) {
        if (cur.memoizedProps) scanObjectForAudioUrls(cur.memoizedProps, found, 5);
        if (cur.memoizedState) scanObjectForAudioUrls(cur.memoizedState, found, 5);
      }
      if (found.size > 0) break;
    }
    return [...found];
  }

  async function extractForWidget(widgetEl, forceCaptureBytes = false) {
    // 1. Try zero-click React Fiber inspection first (unless caller asked for authenticated bytes)
    if (!forceCaptureBytes) {
      const fiberUrls = extractUrlsFromFiber(widgetEl);
      if (fiberUrls.length > 0) return { urls: fiberUrls, blobs: [] };
    }

    // 2. Silently click play button while Audio/fetch/XHR/createObjectURL hooks intercept & mute playback
    const playBtn = widgetEl.querySelector('button[aria-label*="播放"], button[aria-label*="Play" i], button');
    if (!playBtn) return { urls: [], blobs: [] };
    capturedUrls = [];
    capturedBlobs = [];
    captureActive = true;
    try {
      playBtn.click();
      for (let i = 0; i < 20; i++) {
        await new Promise((r) => setTimeout(r, 150));
        if (capturedBlobs.length > 0) break;
        if (!forceCaptureBytes && capturedUrls.length > 0) break;
      }
    } finally {
      captureActive = false;
      try {
        const pauseBtn = widgetEl.querySelector('button[aria-label*="暂停"], button[aria-label*="Pause" i]');
        if (pauseBtn) pauseBtn.click();
      } catch {}
    }
    return { urls: [...capturedUrls], blobs: [...capturedBlobs] };
  }

  window.addEventListener("muse-group-chat-extract-audio", async (ev) => {
    const reqId = ev.detail && ev.detail.reqId;
    const indices = (ev.detail && ev.detail.indices) || [];
    const forceBytes = Boolean(ev.detail && ev.detail.forceBytes);
    const widgets = [...document.querySelectorAll('[data-testid="hatch-chat-attachment-presentation-audio"]')];
    const results = [];
    const blobs = [];
    for (const idx of indices) {
      const w = widgets[idx];
      if (!w) continue;
      try {
        const res = await extractForWidget(w, forceBytes);
        for (const u of res.urls) {
          if (!results.includes(u)) results.push(u);
        }
        for (const b of res.blobs) {
          blobs.push(b);
        }
      } catch {}
    }
    window.dispatchEvent(new CustomEvent("muse-group-chat-extract-audio-result", {
      detail: { reqId, urls: results, blobs },
    }));
  });
})();
