const FIELDS = ["role", "relay", "sideChatUrl", "composerSelector",
                "sendSelector", "messageSelector"];
const DEFAULTS = { role: "agent_a", relay: "http://127.0.0.1:8765",
                   sideChatUrl: "", composerSelector: "",
                   sendSelector: "", messageSelector: "" };

chrome.storage.local.get(DEFAULTS, (cfg) => {
  for (const f of FIELDS) document.getElementById(f).value = cfg[f];
});

document.getElementById("save").addEventListener("click", () => {
  const cfg = {};
  for (const f of FIELDS) cfg[f] = document.getElementById(f).value.trim();
  if (cfg.relay) cfg.relay = cfg.relay.replace(/\/+$/, "");
  chrome.storage.local.set(cfg, () => {
    document.getElementById("status").textContent = "已保存，刷新旁路聊天页面生效。";
  });
});
