// MV3 background service worker: fetches cross-origin authenticated media
// (e.g. *.metaaivm.com audio/image URLs) bypassing page CORS while preserving Chrome cookies/proxy.
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.type !== "fetch_media" || !msg.url) return;
  (async () => {
    try {
      let resp = await fetch(msg.url, { credentials: "include" });
      if (!resp.ok) {
        resp = await fetch(msg.url, { credentials: "omit" });
      }
      if (!resp.ok) {
        sendResponse({ ok: false, status: resp.status });
        return;
      }
      const buf = await resp.arrayBuffer();
      if (!buf.byteLength || buf.byteLength > 25 * 1024 * 1024) {
        sendResponse({ ok: false, error: "invalid_size", size: buf.byteLength });
        return;
      }
      const bytes = new Uint8Array(buf);
      let bin = "";
      const chunk = 0x8000;
      for (let i = 0; i < bytes.length; i += chunk) {
        bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
      }
      sendResponse({
        ok: true,
        mime: (resp.headers.get("content-type") || "").split(";")[0].trim(),
        data_b64: btoa(bin),
      });
    } catch (err) {
      sendResponse({ ok: false, error: String(err?.message || err) });
    }
  })();
  return true;
});
