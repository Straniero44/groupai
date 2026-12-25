#!/usr/bin/env python3
"""Extension-free headless Playwright runner for Muse group chat (groupai form A).

Reuses relay/relay.py and relay/chat.html 100% as-is while eliminating Chrome extensions,
manual side-chat binding, visible Muse browser windows, and Windows minimization throttling.

Usage:
  1. One-time login per account (auto-creates headless/agents.json & saves session into profiles/<role>/):
       python headless/runner.py --login agent_a
       python headless/runner.py --login agent_b
     (Or provide a Cookie-Editor JSON export via cookies_file in agents.json.)
  2. Run everything headless with one command (auto-starts relay.py + standalone chat window):
       python headless/runner.py
"""
import argparse
import base64
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
PAGE_HOOK_JS = HERE / "page_hook.js"
MUSE_DOM_JS = HERE / "muse_dom.js"
RELAY_PY = ROOT / "relay" / "relay.py"
DEFAULT_CONFIG = HERE / "agents.json"
EXAMPLE_CONFIG = HERE / "agents.example.json"
RUNNER_VERSION = "headless-0.2.5"
MEDIA_CAP = 25 * 1024 * 1024
IGNORED_MEDIA_SHA256 = {
    "ff3273268c9a8f48ddedbba7f0a915086445fcf195049d41654e92d6568216f2",
}
SKIP_URL_RE = re.compile(
    r"(/_next/|/static/|/images/landing/|muse\.ai/images/|favicon|avatar|icon|logo|\.svg(\?|$)|\.css(\?|$)|\.js(\?|$))",
    re.IGNORECASE,
)
AUDIO_URL_RE = re.compile(
    r"\.(mp3|wav|ogg|m4a|opus|aac|flac)(\?|$)|/(tts|audio|voice)\b",
    re.IGNORECASE,
)
IMAGE_URL_RE = re.compile(
    r"\.(png|jpe?g|webp|gif)(\?|$)",
    re.IGNORECASE,
)
CHAT_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27,}", re.IGNORECASE)


def find_browser_executable(preferred="auto"):
    """Prefer local Google Chrome / Edge so no extra Playwright Chromium download is needed."""
    pref = (preferred or "auto").lower()
    if pref not in ("auto", "chrome", "msedge", "edge", "chromium"):
        if os.path.isfile(preferred):
            return preferred
    candidates = []
    if os.name == "nt":
        chrome_paths = [
            os.path.join(os.environ.get(k, ""), "Google", "Chrome", "Application", "chrome.exe")
            for k in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData")
        ]
        edge_paths = [
            os.path.join(os.environ.get(k, ""), "Microsoft", "Edge", "Application", "msedge.exe")
            for k in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData")
        ]
        if pref in ("edge", "msedge"):
            candidates = edge_paths + chrome_paths
        else:
            candidates = chrome_paths + edge_paths
    else:
        for name in (
            ("microsoft-edge", "google-chrome", "chromium", "chromium-browser")
            if pref in ("edge", "msedge")
            else ("google-chrome", "microsoft-edge", "chromium", "chromium-browser")
        ):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        for mac_p in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ):
            candidates.append(mac_p)
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
NON_MEDIA_CT_PREFIXES = ("text/", "application/json", "application/javascript", "application/xml", "application/xhtml")
CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)


def _open_url(req_or_url, timeout=10):
    raw_url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    host = (urllib.parse.urlparse(raw_url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return _NO_PROXY_OPENER.open(req_or_url, timeout=timeout)
    return urllib.request.urlopen(req_or_url, timeout=timeout)


def _is_full_206(headers):
    cr = (headers.get("content-range") or "").strip()
    m = CONTENT_RANGE_RE.match(cr)
    if not m:
        return False
    start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return start == 0 and total > 0 and end == total - 1


def _safe_profile_slug(role):
    slug = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", str(role or "").strip()).strip("_")
    return slug or "agent"


def http_json(method, url, body=None, timeout=10):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    with _open_url(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def is_relay_up(relay_url):
    try:
        http_json("GET", f"{relay_url}/state?lite=1", timeout=1.5)
        return True
    except Exception:
        return False


def ensure_config(path, empty_agents=False):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    if not empty_agents and EXAMPLE_CONFIG.exists():
        shutil.copyfile(EXAMPLE_CONFIG, path)
    else:
        default_cfg = {
            "relay": "http://127.0.0.1:8765",
            "user": "用户",
            "browser": "auto",
            "headless": True,
            "agents": [],
        }
        save_config(path, default_cfg)
    print(f"已创建配置文件：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_config(path, cfg):
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def normalize_cookies(raw_cookies):
    """Convert Cookie-Editor / Chrome DevTools JSON exports into Playwright add_cookies format."""
    if isinstance(raw_cookies, dict) and isinstance(raw_cookies.get("cookies"), list):
        items = raw_cookies["cookies"]
    elif isinstance(raw_cookies, list):
        items = raw_cookies
    else:
        return []
    out = []
    same_site_map = {
        "no_restriction": "None",
        "none": "None",
        "lax": "Lax",
        "strict": "Strict",
    }
    for c in items:
        if not isinstance(c, dict) or not c.get("name") or "value" not in c:
            continue
        domain = c.get("domain") or ".muse.ai"
        entry = {
            "name": str(c["name"]),
            "value": str(c["value"]),
            "domain": str(domain),
            "path": str(c.get("path") or "/"),
            "secure": bool(c.get("secure", True)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        exp = c.get("expirationDate") or c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0:
            entry["expires"] = float(exp)
        ss = str(c.get("sameSite") or "").lower()
        if ss in same_site_map:
            entry["sameSite"] = same_site_map[ss]
        out.append(entry)
    return out


def maybe_import_cookies(ctx, agent_cfg, base_dir):
    cookie_path = (agent_cfg.get("cookies_file") or "").strip()
    if not cookie_path:
        return
    p = pathlib.Path(cookie_path)
    if not p.is_absolute():
        p = base_dir / p
    if not p.is_file():
        print(f"[{agent_cfg['role']}] 提示：未找到 cookies_file：{p}")
        return
    try:
        cookies = normalize_cookies(json.loads(p.read_text(encoding="utf-8")))
        if cookies:
            ctx.add_cookies(cookies)
            print(f"[{agent_cfg['role']}] 已从 {p.name} 导入 {len(cookies)} 条 Cookie")
    except Exception as exc:
        print(f"[{agent_cfg['role']}] 导入 Cookie 失败：{exc}")


def launch_context(pw, profile_dir, browser_pref="auto", headless=True):
    os.makedirs(profile_dir, exist_ok=True)
    exe = find_browser_executable(browser_pref)
    kwargs = {
        "headless": headless,
        "viewport": {"width": 1280, "height": 900},
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--mute-audio",
        ],
    }
    if exe:
        kwargs["executable_path"] = exe
    try:
        return pw.chromium.launch_persistent_context(str(profile_dir), **kwargs)
    except Exception:
        # Fall back to Playwright-managed Chromium if system Chrome/Edge failed to launch
        kwargs.pop("executable_path", None)
        return pw.chromium.launch_persistent_context(str(profile_dir), **kwargs)


def run_login(cfg_path, cfg, role_filter=""):
    from playwright.sync_api import sync_playwright

    agents = cfg.setdefault("agents", [])
    role_filter = (role_filter or "").strip()
    targets = [
        (a, False) for a in agents
        if not role_filter or a.get("role", "").lower() == role_filter.lower()
    ]
    if not targets:
        if not role_filter:
            print(f"{cfg_path} 中没有配置任何 Agent，请使用 --login <角色名> 新增并登录。")
            sys.exit(1)
        new_agent = {
            "role": role_filter,
            "side_chat_url": "",
            "profile_dir": f"profiles/{_safe_profile_slug(role_filter)}",
            "cookies_file": "",
            "composer_selector": "",
            "send_selector": "",
            "message_selector": "",
        }
        print(f"[{role_filter}] 未在 {cfg_path.name} 中找到该角色，登录完成后将自动新增到配置中。")
        targets = [(new_agent, True)]

    with sync_playwright() as pw:
        for agent, is_new in targets:
            role = agent["role"]
            pdir = pathlib.Path(agent.get("profile_dir") or f"profiles/{role}")
            if not pdir.is_absolute():
                pdir = cfg_path.parent / pdir
            start_url = agent.get("side_chat_url") or "https://muse.ai/"
            action_label = "新增并登录" if is_new else "更新登录态与旁路配置"
            print(f"\n[{role}] 正在打开登录窗口（{action_label}）：{start_url}")
            print(f"[{role}] 请在浏览器中登录 Muse，并打开你要绑定的旁路聊天页面。")
            ctx = launch_context(pw, pdir, browser_pref=cfg.get("browser", "auto"), headless=False)
            try:
                maybe_import_cookies(ctx, agent, cfg_path.parent)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(start_url, wait_until="domcontentloaded", timeout=60000)
                input(f"[{role}] 完成登录并停留在旁路聊天页面后，按回车保存并关闭窗口… ")
                # input() 阻塞期间 Playwright 未消费新 CDP 导航事件，先 pump 事件循环并用 location.href 取实时 URL
                live_urls = []
                try:
                    page.wait_for_timeout(200)
                except Exception:
                    pass
                for p in list(ctx.pages):
                    u = ""
                    try:
                        u = str(p.evaluate("() => window.location.href") or "")
                    except Exception:
                        u = p.url or ""
                    if u:
                        live_urls.append(u)
                muse_urls = [u for u in live_urls if u.startswith("https://muse.ai")]
                uuid_urls = [u for u in muse_urls if CHAT_UUID_RE.search(u)]
                if len(live_urls) > 1:
                    print(f"[{role}] 检测到 {len(live_urls)} 个标签页：" + " | ".join(live_urls))
                cur_url = uuid_urls[-1] if uuid_urls else (muse_urls[-1] if muse_urls else (live_urls[-1] if live_urls else ""))
                if is_new and agent not in agents:
                    agents.append(agent)
                if cur_url.startswith("https://muse.ai"):
                    if CHAT_UUID_RE.search(cur_url):
                        agent["side_chat_url"] = cur_url
                        save_config(cfg_path, cfg)
                        print(f"[{role}] 已{'新增并保存' if is_new else '更新'}旁路聊天 URL：{cur_url}")
                    else:
                        print(
                            f"[{role}] 警告：当前 URL ({cur_url}) 不包含旁路聊天 ID（UUID），"
                            "看起来像是首页或主聊天！建议先点进专用旁路聊天再回车，或手动填入 headless/agents.json。"
                        )
                        if not agent.get("side_chat_url"):
                            agent["side_chat_url"] = cur_url
                            save_config(cfg_path, cfg)
                        else:
                            if is_new:
                                save_config(cfg_path, cfg)
                            print(f"[{role}] 登录态已保存（保留原 side_chat_url：{agent['side_chat_url']}）")
                elif is_new:
                    save_config(cfg_path, cfg)
                    print(f"[{role}] 已新增角色到 {cfg_path.name}（未检测到 muse.ai 页面，请稍后补填 side_chat_url）。")
            finally:
                ctx.close()
    print("\n登录保存完成！现在可以运行 `python headless/runner.py` 进入纯后台无窗口模式。")


class HeadlessAgentWorker(threading.Thread):
    def __init__(self, relay_url, agent_cfg, cfg_dir, browser_pref="auto", headless=True, stop_event=None):
        super().__init__(daemon=True)
        self.relay = relay_url.rstrip("/")
        self.agent = agent_cfg
        self.role = str(agent_cfg["role"]).strip()
        self.cfg_dir = cfg_dir
        self.browser_pref = browser_pref
        self.headless = headless
        self.stop_event = stop_event or threading.Event()
        self.client_id = f"pw-{uuid.uuid4().hex[:10]}"
        self.task_wake = threading.Event()
        self.cancel_event = threading.Event()
        self.cancel_task_id = ""
        self.active_task_id = ""
        self.lock = threading.Lock()
        # Network-level media capture buffer for the active turn
        self.capture_lock = threading.Lock()
        self.capturing = False
        self.captured_media = []
        self.seen_media_urls = set()
        self.delivered_media_hashes = []
        self.delivered_media_set = set()

    def _remember_hash(self, digest):
        if not digest or digest in self.delivered_media_set:
            return
        self.delivered_media_hashes.append(digest)
        self.delivered_media_set.add(digest)
        if len(self.delivered_media_hashes) > 200:
            oldest = self.delivered_media_hashes.pop(0)
            self.delivered_media_set.discard(oldest)

    def _log(self, msg):
        print(f"[{self.role}] {msg}", flush=True)

    def _sse_loop(self):
        url = (
            f"{self.relay}/task-stream"
            f"?role={urllib.parse.quote(self.role)}"
            f"&client_id={urllib.parse.quote(self.client_id)}"
            f"&ver={urllib.parse.quote(RUNNER_VERSION)}"
        )
        while not self.stop_event.is_set():
            try:
                with _open_url(url, timeout=30) as resp:
                    cur_event = ""
                    while not self.stop_event.is_set():
                        raw = resp.readline()
                        if not raw:
                            break
                        line = raw.decode("utf-8", errors="ignore").strip()
                        if not line:
                            cur_event = ""
                            continue
                        if line.startswith("event:"):
                            cur_event = line[6:].strip()
                        elif line.startswith("data:") and cur_event in ("ready", "wakeup"):
                            self.task_wake.set()
                        elif line.startswith("data:") and cur_event == "cancel":
                            payload = {}
                            try:
                                payload = json.loads(line[5:].strip() or "{}")
                            except Exception:
                                pass
                            target_tid = str(payload.get("task_id") or "")
                            with self.lock:
                                if self.active_task_id and (not target_tid or target_tid == self.active_task_id):
                                    self.cancel_task_id = target_tid
                                    self.cancel_event.set()
            except Exception:
                if not self.stop_event.is_set():
                    time.sleep(1.5)

    def _report_status(self, detail, task_id="", state="", generating=None, chars=None, media_count=None):
        payload = {"role": self.role, "detail": detail}
        if task_id:
            payload["task_id"] = task_id
        if state:
            payload["state"] = state
        if generating is not None:
            payload["generating"] = bool(generating)
        if chars is not None:
            payload["chars"] = int(chars)
        if media_count is not None:
            payload["media_count"] = int(media_count)
        try:
            http_json("POST", f"{self.relay}/status", payload, timeout=5)
        except Exception:
            pass

    def _notify_offline(self):
        try:
            http_json(
                "POST",
                f"{self.relay}/offline",
                {"role": self.role, "client_id": self.client_id},
                timeout=3,
            )
        except Exception:
            pass

    def _on_response(self, resp):
        """Capture image and audio bytes directly from Playwright's network stack (no CORS issues)."""
        with self.capture_lock:
            if not self.capturing:
                return
        try:
            url = resp.url or ""
            if not url or url.startswith("data:") or SKIP_URL_RE.search(url):
                return
            if resp.status == 206:
                if not _is_full_206(resp.headers):
                    return
            elif resp.status != 200:
                return
            ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if ct and (any(ct.startswith(p) for p in NON_MEDIA_CT_PREFIXES) or "svg" in ct or "icon" in ct):
                return
            cl = resp.headers.get("content-length") or ""
            if cl.isdigit() and int(cl) > MEDIA_CAP:
                return
            is_audio = ct.startswith("audio/") or (not ct or ct == "application/octet-stream") and bool(AUDIO_URL_RE.search(url))
            is_image = ct.startswith("image/") or (not ct or ct == "application/octet-stream") and bool(IMAGE_URL_RE.search(url))
            if not (is_audio or is_image):
                return
            with self.capture_lock:
                if url in self.seen_media_urls:
                    return
                if len(self.captured_media) >= 60:
                    return
            body = resp.body()
            if not body or len(body) > MEDIA_CAP:
                return
            if is_image and len(body) < 4096:
                return
            digest = hashlib.sha256(body).hexdigest()
            if digest in IGNORED_MEDIA_SHA256:
                return
            kind = "audio" if is_audio else "image"
            mime = ct or ("audio/mpeg" if is_audio else "image/png")
            name = (urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]) or kind
            with self.capture_lock:
                if not self.capturing or url in self.seen_media_urls:
                    return
                if digest in self.delivered_media_set:
                    return
                self.seen_media_urls.add(url)
                self.captured_media.append({
                    "kind": kind,
                    "mime": mime,
                    "name": name,
                    "url": url,
                    "sha256": digest,
                    "data_b64": base64.b64encode(body).decode("ascii"),
                })
        except Exception:
            pass

    def _run_one_task(self, page, task):
        task_id = task["task_id"]
        prompt = task["prompt"]
        needs_handoff = bool(task.get("queue"))
        may_gen_media = (
            task.get("identity") == "LAST"
            or bool(task.get("takeover_last"))
            or bool(task.get("parallel"))
            or len(task.get("bot_list") or []) <= 1
        )
        with self.lock:
            self.active_task_id = task_id
            self.cancel_event.clear()
        with self.capture_lock:
            self.captured_media = []
            self.seen_media_urls = set()
            self.capturing = True

        try:
            self._report_status(
                f"{self.role} 正在填入消息并发送…",
                task_id=task_id, state="sending", generating=True, chars=0, media_count=0,
            )
            begin = page.evaluate("p => window.__museHeadless.beginTurn(p)", prompt)
            if not begin or not begin.get("ok"):
                raise RuntimeError((begin or {}).get("error") or "无法初始化消息发送")

            page.wait_for_timeout(120)
            sent = False
            for attempt in range(2):
                if attempt > 0 and page.evaluate("() => Boolean(window.__museHeadless && window.__museHeadless.hasSendActivity())"):
                    sent = True
                    break
                page.evaluate("() => window.__museHeadless.trySend()")
                for _ in range(8):
                    page.wait_for_timeout(100)
                    if page.evaluate("() => Boolean(window.__museHeadless && window.__museHeadless.hasSendActivity())"):
                        sent = True
                        break
                if sent:
                    break
            if not sent:
                raise RuntimeError("提示词填入了但没发出去（请检查 send_selector 或登录状态）")

            sent_at = time.time()
            last_text = ""
            last_media_count = 0
            stable_since = sent_at
            last_hb = sent_at
            saw_activity = False
            saw_stop = False
            saved_debug_shot = False

            def _save_debug_dump(reason):
                nonlocal saved_debug_shot
                if saved_debug_shot:
                    return
                saved_debug_shot = True
                shot_path = self.cfg_dir / f"debug_{self.role}.png"
                json_path = self.cfg_dir / f"debug_{self.role}.json"
                try:
                    page.screenshot(path=str(shot_path), timeout=5000)
                except Exception as exc:
                    self._log(f"诊断截图失败：{exc}")
                try:
                    info = page.evaluate("() => window.__museHeadless.debugSnapshot()") or {}
                    with self.capture_lock:
                        info["net_media"] = [
                            {"kind": m["kind"], "mime": m["mime"], "name": m["name"], "url": m["url"]}
                            for m in self.captured_media
                        ]
                    info["reason"] = reason
                    json_path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
                    self._log(f"{reason}（URL：{page.url}），已保存诊断：{shot_path.name} / {json_path.name}")
                except Exception as exc:
                    self._log(f"{reason}（URL：{page.url}，诊断信息保存失败：{exc}）")

            self._report_status(
                f"{self.role} 已发送，等待 Muse 开始响应…",
                task_id=task_id, state="waiting_start", generating=False, chars=0, media_count=0,
            )

            while not self.stop_event.is_set():
                if self.cancel_event.is_set():
                    try:
                        page.evaluate("() => window.__museHeadless.clickStop()")
                    except Exception:
                        pass
                    return None, True

                snap = page.evaluate("() => window.__museHeadless.pollTurn()")
                now = time.time()
                current = snap.get("text") or ""
                has_handoff = bool(snap.get("hasHandoff"))
                stop_active = bool(snap.get("stopActive"))
                dom_active = bool(snap.get("domRecentlyActive"))
                is_muse_site = (page.url or "").startswith("https://muse.ai")
                with self.capture_lock:
                    net_audio_count = 0 if is_muse_site else sum(
                        1 for m in self.captured_media if m.get("kind") == "audio"
                    )
                fresh_media = max(int(snap.get("freshMediaCount") or 0), net_audio_count)

                if stop_active:
                    saw_stop = True
                if stop_active or current or fresh_media > 0:
                    saw_activity = True

                if current or fresh_media > 0:
                    media_tag = f" + {fresh_media} 媒体" if fresh_media else ""
                    if current != last_text or fresh_media != last_media_count:
                        last_text = current
                        last_media_count = fresh_media
                        stable_since = now
                        if now - last_hb >= 0.8:
                            last_hb = now
                            self._report_status(
                                f"{self.role} 接收回复中（{len(last_text)} 字{media_tag}）…",
                                task_id=task_id, state="streaming", generating=True,
                                chars=len(last_text), media_count=last_media_count,
                            )
                    else:
                        idle_s = now - stable_since
                        if stop_active:
                            if now - last_hb >= 5.0:
                                last_hb = now
                                self._report_status(
                                    f"{self.role} 思考/调用工具中（{len(last_text)} 字{media_tag}）…",
                                    task_id=task_id, state="generating", generating=True,
                                    chars=len(last_text), media_count=last_media_count,
                                )
                        elif needs_handoff and not has_handoff:
                            if not last_text.strip() and not saved_debug_shot and now - sent_at >= 20.0:
                                _save_debug_dump("已收到媒体但仍读出 0 字")
                            if now - last_hb >= 5.0:
                                last_hb = now
                                st = "generating" if dom_active else "waiting_handoff"
                                detail = (
                                    f"{self.role} 处理中（{len(last_text)} 字{media_tag}），等待 [GROUPAI_HANDOFF]…"
                                    if dom_active
                                    else f"{self.role} 已收到 {len(last_text)} 字{media_tag}，等待 [GROUPAI_HANDOFF]…"
                                )
                                self._report_status(
                                    detail, task_id=task_id, state=st, generating=dom_active,
                                    chars=len(last_text), media_count=last_media_count,
                                )
                        else:
                            has_text = bool(last_text.strip())
                            req_idle = (
                                (4.5 if may_gen_media else 4.0)
                                if not has_text
                                else (
                                    (0.8 if needs_handoff else (1.2 if may_gen_media else 0.8))
                                    if saw_stop
                                    else (2.0 if needs_handoff else (3.0 if may_gen_media else 2.0))
                                )
                            )
                            if idle_s >= req_idle:
                                break
                            if now - last_hb >= 5.0:
                                last_hb = now
                                self._report_status(
                                    f"{self.role} 接收回复中（{len(last_text)} 字{media_tag}）…",
                                    task_id=task_id, state="streaming", generating=True,
                                    chars=len(last_text), media_count=last_media_count,
                                )
                elif stop_active or dom_active:
                    if now - last_hb >= 5.0:
                        last_hb = now
                        self._report_status(
                            f"{self.role} 思考/调用工具中…",
                            task_id=task_id, state="generating", generating=True, chars=0, media_count=0,
                        )
                else:
                    if not saw_activity and not saved_debug_shot and now - sent_at >= 15.0:
                        _save_debug_dump("等待 15s 仍未检测到响应")
                    if not saw_activity and now - sent_at >= 120.0:
                        raise RuntimeError("发送后超过 120 秒未检测到 Muse 开始响应")
                    if now - last_hb >= 5.0:
                        last_hb = now
                        self._report_status(
                            f"{self.role} 已发送，等待 Muse 开始响应…",
                            task_id=task_id, state="waiting_start", generating=False, chars=0, media_count=0,
                        )
                page.wait_for_timeout(250)

            if self.stop_event.is_set():
                return None, True

            if not last_text.strip():
                _save_debug_dump("回复收口时读出 0 字")

            # Capture media: trigger page_hook lazy-audio click if an audio widget appeared without network audio yet
            self._report_status(
                f"{self.role} 正在抓取媒体附件…",
                task_id=task_id, state="capturing_media", generating=True,
                chars=len(last_text), media_count=last_media_count,
            )
            dom_media = page.evaluate("() => window.__museHeadless.collectMedia()") or {}
            if self.cancel_event.is_set() or self.stop_event.is_set():
                return None, True
            # Small grace wait (pumping Playwright event loop) so any response triggered by silent-play lands in _on_response
            widget_audio_urls_pre = set(dom_media.get("audioUrls") or [])
            with self.capture_lock:
                has_matching_net_audio = any(
                    m.get("kind") == "audio" and (not widget_audio_urls_pre or m.get("url") in widget_audio_urls_pre)
                    for m in self.captured_media
                )
            if dom_media.get("newAudioWidgets") and not has_matching_net_audio and not dom_media.get("audioBlobs"):
                page.wait_for_timeout(600)

            dom_urls_list = dom_media.get("domUrls") or []
            dom_img_urls = {d["src"] for d in dom_urls_list if d.get("src")}
            has_dom_audio = any(d.get("kind") == "audio" for d in dom_urls_list)
            new_audio_widgets = int(dom_media.get("newAudioWidgets") or 0)
            widget_audio_urls = set(dom_media.get("audioUrls") or [])
            is_muse_site = (page.url or "").startswith("https://muse.ai")
            items = []
            captured_urls = set()
            turn_hashes = set()
            added_audio = 0
            hook_blobs = 0

            # 1. 优先采信 page_hook.js 从本次新增语音组件精准提取的音频字节（过滤历史已发重复字节）
            for b in dom_media.get("audioBlobs") or []:
                if not b or not b.get("data_b64"):
                    continue
                try:
                    raw_b = base64.b64decode(b["data_b64"])
                    digest = hashlib.sha256(raw_b).hexdigest()
                except Exception:
                    continue
                if digest in IGNORED_MEDIA_SHA256 or digest in turn_hashes or digest in self.delivered_media_set:
                    continue
                burl = b.get("url") or ""
                if burl:
                    captured_urls.add(burl)
                turn_hashes.add(digest)
                hook_blobs += 1
                added_audio += 1
                name = (burl.rsplit("/", 1)[-1].split("?")[0]) if burl else "voice.mp3"
                items.append({
                    "kind": "audio",
                    "mime": b.get("mime") or "audio/mpeg",
                    "name": name,
                    "data_b64": b["data_b64"],
                })

            # 2. 合并网络层捕获：
            #    - 图片仅保留真正挂载在聊天列 DOM 的新图；
            #    - 音频在 muse.ai 上必须存在新增语音组件（或 DOM <audio>），绝不把旧消息重绘波形的 blob: 误当成本轮语音！
            with self.capture_lock:
                for m in self.captured_media:
                    u = m.get("url") or ""
                    digest = m.get("sha256") or ""
                    if digest and (digest in turn_hashes or digest in self.delivered_media_set):
                        continue
                    if m.get("kind") == "image":
                        if u not in dom_img_urls:
                            continue
                    elif m.get("kind") == "audio":
                        if is_muse_site and new_audio_widgets == 0 and not has_dom_audio:
                            continue
                        if new_audio_widgets > 0:
                            if added_audio >= new_audio_widgets:
                                continue
                            if widget_audio_urls and u and u not in widget_audio_urls:
                                continue
                        added_audio += 1
                    if u:
                        captured_urls.add(u)
                    if digest:
                        turn_hashes.add(digest)
                    items.append({k: v for k, v in m.items() if k not in ("url", "sha256")})

            # 3. 补充 DOM 聊天列中新出现但未走 _on_response 的图片（如缓存图片或 blob: 图片）
            for d in dom_urls_list:
                src = d.get("src") or ""
                if not src or src in captured_urls or len(items) >= 10:
                    continue
                if d.get("data_b64"):
                    try:
                        digest = hashlib.sha256(base64.b64decode(d["data_b64"])).hexdigest()
                    except Exception:
                        digest = ""
                    if digest and (digest in IGNORED_MEDIA_SHA256 or digest in turn_hashes or digest in self.delivered_media_set):
                        continue
                    if digest:
                        turn_hashes.add(digest)
                    captured_urls.add(src)
                    items.append({
                        "kind": d.get("kind") or "image",
                        "mime": d.get("mime") or "image/webp",
                        "name": d.get("name") or "image.webp",
                        "data_b64": d["data_b64"],
                    })
                elif src.startswith(("http://", "https://")):
                    # 优先通过 Playwright 上下文带完整 Cookie/TLS 栈拉取，避免受保护域名被 Python 直连拒连
                    fetched_ok = False
                    try:
                        api_resp = page.context.request.get(src, timeout=15000)
                        if api_resp.ok:
                            raw_img = api_resp.body()
                            if raw_img and len(raw_img) <= MEDIA_CAP:
                                fetched_ok = True
                                captured_urls.add(src)
                                digest = hashlib.sha256(raw_img).hexdigest()
                                if digest not in IGNORED_MEDIA_SHA256 and digest not in turn_hashes and digest not in self.delivered_media_set:
                                    turn_hashes.add(digest)
                                    ct = (api_resp.headers.get("content-type") or "").split(";")[0].strip()
                                    items.append({
                                        "kind": d.get("kind") or "image",
                                        "mime": ct or "image/webp",
                                        "name": d.get("name") or "image.webp",
                                        "data_b64": base64.b64encode(raw_img).decode("ascii"),
                                    })
                    except Exception:
                        pass
                    if not fetched_ok and src not in captured_urls:
                        captured_urls.add(src)
                        items.append({
                            "kind": d.get("kind") or "image",
                            "mime": "",
                            "name": d.get("name") or "image",
                            "source_url": src,
                        })

            # 4. 仅在确实有新增语音组件且音频完全未拿到字节时回退 source_url
            if added_audio == 0 and (new_audio_widgets > 0 or has_dom_audio):
                for raw_u in dom_media.get("audioUrls") or []:
                    if raw_u and raw_u not in captured_urls and len(items) < 10:
                        captured_urls.add(raw_u)
                        items.append({
                            "kind": "audio",
                            "mime": "audio/mpeg",
                            "name": raw_u.rsplit("/", 1)[-1].split("?")[0] or "voice.mp3",
                            "source_url": raw_u,
                        })

            if self.cancel_event.is_set() or self.stop_event.is_set():
                return None, True

            debug = {
                "ver": RUNNER_VERSION,
                "newAudioWidgets": new_audio_widgets,
                "widgetUrls": (dom_media.get("audioUrls") or [])[:5],
                "cacheSize": dom_media.get("cacheSize", 0),
                "captured": len(items),
                "netCaptured": len(self.captured_media),
                "hookBlobs": hook_blobs,
            }
            return {"text": last_text, "media": items[:10], "media_debug": debug, "turn_hashes": list(turn_hashes)}, False
        finally:
            with self.capture_lock:
                self.capturing = False
            try:
                page.evaluate("() => window.__museHeadless.endTurn()")
            except Exception:
                pass
            with self.lock:
                self.active_task_id = ""
                self.cancel_event.clear()

    def _configure_dom(self, page):
        if page.evaluate("() => Boolean(window.__museHeadless)"):
            page.evaluate(
                "c => window.__museHeadless.configure(c)",
                {
                    "composerSelector": self.agent.get("composer_selector", ""),
                    "sendSelector": self.agent.get("send_selector", ""),
                    "messageSelector": self.agent.get("message_selector", ""),
                },
            )
            return True
        return False

    def run(self):
        from playwright.sync_api import sync_playwright

        side_url = (self.agent.get("side_chat_url") or "").strip()
        if not side_url:
            self._log("未配置 side_chat_url，跳过启动。请先运行：python headless/runner.py --login " + self.role)
            return

        pdir = pathlib.Path(self.agent.get("profile_dir") or f"profiles/{_safe_profile_slug(self.role)}")
        if not pdir.is_absolute():
            pdir = self.cfg_dir / pdir

        self._log(f"正在以{'无头后台' if self.headless else '可见窗口'}模式启动…")
        sse_thread = threading.Thread(target=self._sse_loop, daemon=True)
        try:
            with sync_playwright() as pw:
                ctx = launch_context(pw, pdir, browser_pref=self.browser_pref, headless=self.headless)
                try:
                    maybe_import_cookies(ctx, self.agent, self.cfg_dir)
                    if PAGE_HOOK_JS.is_file():
                        ctx.add_init_script(path=str(PAGE_HOOK_JS))
                    ctx.add_init_script(path=str(MUSE_DOM_JS))
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.on("response", self._on_response)
                    page.goto(side_url, wait_until="domcontentloaded", timeout=60000)
                    # Wait up to 25s for SPA hydration + configure selectors once muse_dom.js is ready
                    ready = False
                    configured = False
                    for _ in range(50):
                        if self.stop_event.is_set():
                            return
                        try:
                            if not configured and self._configure_dom(page):
                                configured = True
                            if configured and page.evaluate("() => window.__museHeadless.hasComposer()"):
                                ready = True
                                break
                        except Exception:
                            pass
                        page.wait_for_timeout(500)
                    if not ready:
                        shot_path = self.cfg_dir / f"debug_{self.role}_login.png"
                        try:
                            page.screenshot(path=str(shot_path), timeout=5000)
                        except Exception:
                            pass
                        self._log(
                            f"错误：25s 内未检测到 Muse 输入框（当前 URL：{page.url}，已截图 {shot_path.name}），"
                            f"拒绝假在线。请运行：python headless/runner.py --login {self.role}"
                        )
                        return
                    self._log(f"就绪并上线（{page.url}）")

                    expected_path = urllib.parse.urlparse(side_url).path.rstrip("/")
                    sse_thread.start()
                    while not self.stop_event.is_set():
                        self.task_wake.wait(timeout=3.0)
                        self.task_wake.clear()
                        if self.stop_event.is_set():
                            break
                        try:
                            data = http_json(
                                "POST",
                                f"{self.relay}/next-task",
                                {
                                    "role": self.role,
                                    "client_id": self.client_id,
                                    "ver": RUNNER_VERSION,
                                },
                                timeout=8,
                            )
                            task = data.get("task")
                        except Exception:
                            task = None
                        if not task:
                            continue
                        # 接单前自检页面是否意外跳离旁路聊天，若偏离则自动跳回、重新注入选择器配置并等输入框就绪
                        try:
                            cur_path = urllib.parse.urlparse(page.url or "").path.rstrip("/")
                            if expected_path and cur_path != expected_path:
                                self._log(f"检测到页面偏离旁路（{page.url}），自动恢复至 {side_url}…")
                                page.goto(side_url, wait_until="domcontentloaded", timeout=60000)
                                reconfigured = False
                                for _ in range(30):
                                    if not reconfigured and self._configure_dom(page):
                                        reconfigured = True
                                    if reconfigured and page.evaluate("() => window.__museHeadless.hasComposer()"):
                                        break
                                    page.wait_for_timeout(500)
                        except Exception as exc:
                            self._log(f"页面自检恢复失败：{exc}")
                        self._log(f"接到任务 {task['task_id']}（identity={task.get('identity')}）")
                        try:
                            res, cancelled = self._run_one_task(page, task)
                            if cancelled:
                                self._log(f"任务 {task['task_id']} 已中断")
                                continue
                            reply_ack = http_json(
                                "POST",
                                f"{self.relay}/reply",
                                {
                                    "task_id": task["task_id"],
                                    "role": self.role,
                                    "text": res["text"],
                                    "media": res["media"],
                                    "media_debug": res["media_debug"],
                                },
                                timeout=60,
                            )
                            if reply_ack and reply_ack.get("ok"):
                                with self.capture_lock:
                                    for h in res.get("turn_hashes") or []:
                                        self._remember_hash(h)
                            self._log(
                                f"完成任务 {task['task_id']}（{len(res['text'])} 字，"
                                f"{len(res['media'])} 媒体）"
                            )
                        except Exception as exc:
                            err_msg = str(exc)
                            self._log(f"任务失败：{err_msg}")
                            try:
                                http_json(
                                    "POST",
                                    f"{self.relay}/reply",
                                    {"task_id": task["task_id"], "error": err_msg},
                                    timeout=10,
                                )
                            except Exception:
                                pass
                finally:
                    self._notify_offline()
                    ctx.close()
        except Exception as exc:
            self._log(f"无头托管异常退出：{exc}")
            self._notify_offline()


def main():
    ap = argparse.ArgumentParser(description="Muse 无头免插件多 Agent 托管器（配合 relay.py 使用）")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="配置文件路径（默认 headless/agents.json）")
    ap.add_argument("--login", nargs="?", const="", metavar="ROLE",
                    help="打开可见浏览器窗口完成登录并保存旁路聊天 URL（可指定单个角色名）")
    ap.add_argument("--headed", action="store_true", help="调试模式：显示 Playwright 浏览器窗口")
    ap.add_argument("--no-relay", action="store_true", help="不自动启动 relay.py（仅连接已有中继）")
    ap.add_argument("--no-window", action="store_true", help="自动启动 relay.py 时不弹出独立聊天窗口")
    ap.add_argument("--user", default="", help="覆盖发起用户称呼（传给自动启动的 relay.py）")
    args = ap.parse_args()

    cfg_path = pathlib.Path(args.config).resolve()
    cfg = ensure_config(cfg_path, empty_agents=bool(args.login))

    if args.login is not None:
        run_login(cfg_path, cfg, role_filter=args.login)
        return

    relay_url = (cfg.get("relay") or "http://127.0.0.1:8765").rstrip("/")
    parsed = urllib.parse.urlparse(relay_url)
    port = parsed.port or 8765
    relay_proc = None
    stop_event = threading.Event()

    if not args.no_relay and not is_relay_up(relay_url):
        cmd = [sys.executable, str(RELAY_PY), "--port", str(port)]
        user_name = args.user or cfg.get("user") or ""
        if user_name:
            cmd += ["--user", str(user_name)]
        if args.no_window:
            cmd.append("--no-window")
        print(f"正在自动启动中继与独立聊天窗口：{relay_url}")
        relay_proc = subprocess.Popen(cmd)
        for _ in range(40):
            if is_relay_up(relay_url):
                break
            time.sleep(0.15)
        if not is_relay_up(relay_url):
            print("错误：relay.py 启动失败或未就绪。")
            if relay_proc:
                relay_proc.terminate()
            sys.exit(1)

    agents = cfg.get("agents") or []
    headless = (not args.headed) and bool(cfg.get("headless", True))
    workers = [
        HeadlessAgentWorker(
            relay_url=relay_url,
            agent_cfg=a,
            cfg_dir=cfg_path.parent,
            browser_pref=cfg.get("browser", "auto"),
            headless=headless,
            stop_event=stop_event,
        )
        for a in agents
        if a.get("role")
    ]
    if not workers:
        print(f"未在 {cfg_path} 中配置任何 Agent。")
        sys.exit(1)

    for w in workers:
        w.start()

    try:
        while not stop_event.is_set():
            if relay_proc is not None and relay_proc.poll() is not None:
                print("独立聊天窗口已关闭，正在停止所有无头 Agent…")
                break
            if not any(w.is_alive() for w in workers):
                print("所有 Agent 工作线程已退出。")
                break
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n收到中断信号，正在优雅关闭无头会话…")
    finally:
        stop_event.set()
        for w in workers:
            w.task_wake.set()
        for w in workers:
            w.join(timeout=5)
        if relay_proc is not None and relay_proc.poll() is None:
            relay_proc.terminate()
            try:
                relay_proc.wait(timeout=3)
            except Exception:
                relay_proc.kill()


if __name__ == "__main__":
    main()
