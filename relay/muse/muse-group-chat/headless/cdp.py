#!/usr/bin/env python3
"""Zero-dependency Python stdlib Chrome/Edge CDP controller & RFC 6455 WebSocket client.

Works out-of-the-box on macOS, Windows, and Linux using locally installed Google Chrome
or Microsoft Edge (no Playwright or pip dependencies required).
"""
import base64
import hashlib
import json
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def find_browser_executable(preferred="auto"):
    """Locate locally installed Google Chrome or Microsoft Edge."""
    pref = (preferred or "auto").strip().lower()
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
        candidates = (edge_paths + chrome_paths) if pref in ("edge", "msedge") else (chrome_paths + edge_paths)
    else:
        names = (
            ("microsoft-edge", "google-chrome", "chromium", "chromium-browser")
            if pref in ("edge", "msedge")
            else ("google-chrome", "microsoft-edge", "chromium", "chromium-browser")
        )
        for name in names:
            found = shutil.which(name)
            if found:
                candidates.append(found)
        mac_paths = (
            (
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            )
            if pref in ("edge", "msedge")
            else (
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            )
        )
        candidates.extend(mac_paths)
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


def encode_ws_frame(payload, opcode=0x1, mask=True):
    """Encode a single RFC 6455 WebSocket frame (client frames must be masked)."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    n = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    mask_bit = 0x80 if mask else 0x00
    if n < 126:
        header.append(mask_bit | n)
    elif n < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", n))
    if mask:
        mask_key = os.urandom(4)
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        return bytes(header) + masked
    return bytes(header) + payload


def decode_ws_frame(recv_fn):
    """Read and decode a single RFC 6455 frame using recv_fn(n) -> bytes."""
    h2 = recv_fn(2)
    b1, b2 = h2[0], h2[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", recv_fn(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_fn(8))[0]
    mask_key = recv_fn(4) if masked else b""
    data = recv_fn(length) if length > 0 else b""
    if masked and data:
        data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
    return fin, opcode, data


class SimpleWS:
    """Minimal thread-safe RFC 6455 client for local ws://127.0.0.1 CDP endpoints."""

    def __init__(self, ws_url, timeout=15.0):
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise ValueError(f"Only ws:// CDP endpoints are supported, got: {ws_url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._send_lock = threading.Lock()
        self._closed = False
        self._buf = bytearray()

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"\r\n"
        ).encode("ascii")
        try:
            self._sock.sendall(req)

            # Read HTTP 101 response headers
            raw_hdr = bytearray()
            while b"\r\n\r\n" not in raw_hdr:
                chunk = self._sock.recv(4096)
                if not chunk:
                    raise ConnectionError("CDP WebSocket handshake closed unexpectedly")
                raw_hdr.extend(chunk)
                if len(raw_hdr) > 65536:
                    raise ConnectionError("CDP WebSocket handshake header too large")
            sep = raw_hdr.index(b"\r\n\r\n")
            head_text = raw_hdr[:sep].decode("iso-8859-1", errors="replace")
            self._buf.extend(raw_hdr[sep + 4:])
            status_line = head_text.splitlines()[0] if head_text else ""
            if " 101 " not in status_line:
                raise ConnectionError(f"CDP WebSocket upgrade failed: {status_line}")
            hdrs = {}
            for line in head_text.splitlines()[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            if hdrs.get("sec-websocket-accept") != expected_accept:
                raise ConnectionError("CDP WebSocket accept key mismatch")
            self._sock.settimeout(None)
        except Exception:
            self.close()
            raise

    def _read_bytes(self, n):
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_text(self, text):
        frame = encode_ws_frame(text, opcode=0x1, mask=True)
        with self._send_lock:
            if self._closed:
                raise ConnectionError("WebSocket closed")
            self._sock.sendall(frame)

    def _send_pong(self, payload):
        frame = encode_ws_frame(payload, opcode=0xA, mask=True)
        with self._send_lock:
            if not self._closed:
                try:
                    self._sock.sendall(frame)
                except OSError:
                    pass

    def recv_text(self):
        """Receive one complete text message, transparently handling fragmentation and pings."""
        msg_chunks = []
        msg_opcode = None
        while True:
            fin, opcode, data = decode_ws_frame(self._read_bytes)
            if opcode == 0x8:  # CLOSE
                raise EOFError("WebSocket closed by peer")
            if opcode == 0x9:  # PING
                self._send_pong(data)
                continue
            if opcode == 0xA:  # PONG
                continue
            if opcode in (0x1, 0x2):
                msg_opcode = opcode
                msg_chunks = [data]
            elif opcode == 0x0 and msg_opcode is not None:
                msg_chunks.append(data)
            else:
                continue
            if fin:
                full = b"".join(msg_chunks)
                if msg_opcode == 0x1:
                    return full.decode("utf-8", errors="replace")
                msg_opcode = None
                msg_chunks = []

    def close(self):
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._sock.settimeout(0.5)
                self._sock.sendall(encode_ws_frame(b"", opcode=0x8, mask=True))
            except OSError:
                pass
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass


class CDPPage:
    """Thread-safe CDP Page session over SimpleWS with command/event demultiplexing."""

    def __init__(self, ws_url):
        self.ws = SimpleWS(ws_url)
        self._lock = threading.Lock()
        self._next_id = 0
        self._pending = {}          # id -> (threading.Event, result_box)
        self._event_handlers = {}   # method -> [fn(params)]
        self._binding_handlers = {} # name -> [fn(payload_str)]
        self._closed = False
        self._on_close_cbs = []
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def on_close(self, fn):
        with self._lock:
            self._on_close_cbs.append(fn)

    def on_event(self, method, fn):
        with self._lock:
            self._event_handlers.setdefault(method, []).append(fn)

    def _read_loop(self):
        try:
            while not self._closed:
                raw = self.ws.recv_text()
                msg = json.loads(raw)
                if "id" in msg:
                    mid = msg["id"]
                    with self._lock:
                        entry = self._pending.pop(mid, None)
                    if entry:
                        ev, box = entry
                        box["msg"] = msg
                        ev.set()
                elif "method" in msg:
                    method = msg["method"]
                    params = msg.get("params") or {}
                    if method == "Runtime.bindingCalled":
                        bname = params.get("name", "")
                        bpayload = params.get("payload", "")
                        with self._lock:
                            bh = list(self._binding_handlers.get(bname, []))
                        for fn in bh:
                            try:
                                fn(bpayload)
                            except Exception:
                                pass
                    with self._lock:
                        handlers = list(self._event_handlers.get(method, []))
                    for fn in handlers:
                        try:
                            fn(params)
                        except Exception:
                            pass
        except Exception:
            pass
        finally:
            self._closed = True
            with self._lock:
                pending = list(self._pending.values())
                self._pending.clear()
                cbs = list(self._on_close_cbs)
            for ev, box in pending:
                box["closed"] = True
                ev.set()
            for cb in cbs:
                try:
                    cb()
                except Exception:
                    pass

    @property
    def closed(self):
        return self._closed

    def send(self, method, params=None, timeout=30.0):
        ev = threading.Event()
        box = {}
        with self._lock:
            if self._closed:
                raise ConnectionError("CDP session is closed")
            self._next_id += 1
            cid = self._next_id
            self._pending[cid] = (ev, box)
        payload = {"id": cid, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self.ws.send_text(json.dumps(payload, ensure_ascii=False))
        except Exception:
            with self._lock:
                self._pending.pop(cid, None)
            raise
        if not ev.wait(timeout=timeout):
            with self._lock:
                self._pending.pop(cid, None)
            raise TimeoutError(f"CDP command {method} timed out after {timeout}s")
        if box.get("closed"):
            raise ConnectionError(f"CDP session closed during {method}")
        msg = box.get("msg") or {}
        if "error" in msg:
            err = msg["error"]
            raise RuntimeError(f"CDP {method} error: {err.get('message') or err}")
        return msg.get("result") or {}

    def enable_domains(self):
        self.send("Page.enable", timeout=10)
        self.send("Runtime.enable", timeout=10)

    def add_binding(self, name, callback):
        with self._lock:
            self._binding_handlers.setdefault(name, []).append(callback)
        self.send("Runtime.addBinding", {"name": name}, timeout=10)

    def add_init_script(self, source):
        return self.send("Page.addScriptToEvaluateOnNewDocument", {"source": source}, timeout=10)

    def navigate(self, url):
        return self.send("Page.navigate", {"url": url}, timeout=30)

    def evaluate(self, expression, await_promise=True, timeout=30.0):
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": bool(await_promise),
                "returnByValue": True,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            exc_obj = details.get("exception") or {}
            msg = exc_obj.get("description") or details.get("text") or "JS evaluation error"
            raise RuntimeError(msg)
        return (res.get("result") or {}).get("value")

    def close(self):
        self._closed = True
        self.ws.close()


def _http_get_json(url, timeout=3.0):
    with _NO_PROXY_OPENER.open(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cleanup_profile_locks(profile_dir):
    """Terminate orphaned Chrome/Edge processes holding profile_dir and remove stale lock files."""
    pdir = pathlib.Path(profile_dir).resolve()
    target = str(pdir)
    if not target or len(target) < 8:
        return 0
    killed = 0
    if os.name == "nt":
        target_low = target.lower().rstrip("\\/")
        ps_script = (
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" "
            "| ForEach-Object { if ($_.CommandLine) { \"$($_.ProcessId)`t$($_.CommandLine)\" } }"
        )
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=8.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            pids = []
            for line in (r.stdout or "").splitlines():
                if "\t" not in line:
                    continue
                pid_s, cmd = line.split("\t", 1)
                if not pid_s.strip().isdigit():
                    continue
                cmd_low = cmd.lower().replace("/", "\\")
                if f"--user-data-dir={target_low}" in cmd_low or f'--user-data-dir="{target_low}"' in cmd_low:
                    pids.append(int(pid_s.strip()))
            for pid in pids:
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5.0,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    killed += 1
                except Exception:
                    pass
        except Exception:
            pass
    else:
        try:
            r = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, timeout=5.0)
            for line in (r.stdout or "").splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) < 2 or not parts[0].isdigit():
                    continue
                pid, cmd = int(parts[0]), parts[1]
                if f"--user-data-dir={target}" in cmd or f'--user-data-dir="{target}"' in cmd:
                    try:
                        os.kill(pid, 15)
                        killed += 1
                    except Exception:
                        pass
            if killed:
                time.sleep(0.5)
        except Exception:
            pass

    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile", "DevToolsActivePort"):
        lp = pdir / lock_name
        if lp.exists() or lp.is_symlink():
            try:
                lp.unlink()
            except OSError:
                pass
    if killed:
        time.sleep(0.4)
    return killed


class CDPBrowser:
    """Manages an isolated Chrome/Edge subprocess (headless or visible login window) over CDP."""

    def __init__(self, profile_dir, browser_pref="auto", headless=True, start_url="about:blank"):
        self.profile_dir = pathlib.Path(profile_dir).resolve()
        self.browser_pref = browser_pref
        self.headless = headless
        self.start_url = start_url
        self._lock = threading.Lock()
        self.proc = None
        self.port = 0
        self.page = None

    def start(self, timeout=20.0):
        exe = find_browser_executable(self.browser_pref)
        if not exe:
            raise RuntimeError(
                "未找到本机 Google Chrome 或 Microsoft Edge，请先安装其中之一或在配置中指定 browser 路径。"
            )
        os.makedirs(self.profile_dir, exist_ok=True)
        port_file = self.profile_dir / "DevToolsActivePort"
        if port_file.exists():
            try:
                port_file.unlink()
            except OSError:
                pass

        cmd = [
            exe,
            f"--user-data-dir={self.profile_dir}",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
        ]
        if self.headless:
            cmd.extend([
                "--headless=new",
                "--window-size=1280,900",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--mute-audio",
            ])
        else:
            cmd.append("--window-size=1100,820")
        cmd.append(self.start_url)

        creationflags = 0
        if os.name == "nt" and self.headless:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        for attempt in range(2):
            if port_file.exists():
                try:
                    port_file.unlink()
                except OSError:
                    pass
            self.port = 0
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )

            deadline = time.time() + timeout
            profile_in_use = False
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    rc = self.proc.returncode
                    if rc == 21 and attempt == 0:
                        profile_in_use = True
                        break
                    raise RuntimeError(f"浏览器进程提前退出（exit={rc}）")
                if port_file.is_file():
                    try:
                        lines = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                        if lines and lines[0].strip().isdigit():
                            self.port = int(lines[0].strip())
                            break
                    except OSError:
                        pass
                time.sleep(0.1)
            if profile_in_use:
                cleanup_profile_locks(self.profile_dir)
                continue
            break
        if not self.port:
            self.close()
            raise TimeoutError(f"等待浏览器调试端口就绪超时（{timeout}s）")

        ws_url = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("浏览器进程已退出")
            try:
                targets = _http_get_json(f"http://127.0.0.1:{self.port}/json/list", timeout=2.0)
                pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                muse_pages = [t for t in pages if "muse.ai" in (t.get("url") or "")]
                chosen = muse_pages[0] if muse_pages else (pages[0] if pages else None)
                if chosen:
                    ws_url = chosen["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.15)
        if not ws_url:
            self.close()
            raise TimeoutError("未获取到浏览器页面 CDP WebSocket 地址")

        self._page_ws_url = ws_url
        try:
            page = CDPPage(ws_url)
            page.enable_domains()
            with self._lock:
                self.page = page
            return page
        except Exception:
            try:
                page.close()
            except Exception:
                pass
            self.close()
            raise

    def _pick_page_ws(self):
        if not self.port:
            return ""
        targets = _http_get_json(f"http://127.0.0.1:{self.port}/json/list", timeout=2.0)
        pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if not pages:
            return ""
        muse_pages = [t for t in pages if (t.get("url") or "").startswith("https://muse.ai")]
        chosen = muse_pages[-1] if muse_pages else pages[-1]
        return chosen["webSocketDebuggerUrl"]

    def reattach_page(self):
        """Re-attach CDP to the active muse.ai tab after cross-origin redirects or new tabs."""
        with self._lock:
            if not self.has_process():
                return None
            try:
                ws_url = self._pick_page_ws()
            except Exception:
                return None
            if not ws_url:
                return None
            if self.page is not None and not self.page.closed and getattr(self, "_page_ws_url", "") == ws_url:
                return self.page
            if self.page is not None:
                try:
                    self.page.close()
                except Exception:
                    pass
                self.page = None
            new_page = None
            try:
                new_page = CDPPage(ws_url)
                new_page.enable_domains()
                self._page_ws_url = ws_url
                self.page = new_page
                return new_page
            except Exception:
                if new_page is not None:
                    try:
                        new_page.close()
                    except Exception:
                        pass
                return None

    def has_process(self):
        proc = self.proc
        return proc is not None and proc.poll() is None

    def is_alive(self):
        page = self.page
        return (
            self.has_process()
            and page is not None
            and not page.closed
        )

    def close(self):
        with self._lock:
            page = self.page
            self.page = None
            proc = self.proc
            self.proc = None
        if page is not None:
            try:
                page.send("Browser.close", timeout=1.5)
            except Exception:
                pass
            try:
                page.close()
            except Exception:
                pass
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
            if proc.poll() is None:
                if os.name == "nt":
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=4.0,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    except Exception:
                        pass
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        except Exception:
                            pass
