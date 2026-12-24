#!/usr/bin/env python3
"""Local relay for the Muse multi-agent group chat (groupai form A).

Binds to 127.0.0.1 only. No third-party dependencies.

Model:
  - One user + N Muse Agents (agent_a, agent_b, ...). Each Agent
    runs in its own Chrome Profile / account with the extension installed,
    bound to a dedicated SIDE chat (never the main chat; enforced client-side).
  - Panel POST /message {text}. Mentions are parsed from the text:
      "@agent_b 你好"        -> only agent_b receives a task
      "@agent_a @agent_b 你们好" -> both receive a task
      "你们好" (no mention)  -> every currently online bot receives a task
  - Groupai form A (orchestrator relay): the mentioned Agents are shuffled
    into a random Agent list; [0] is the initiator (FIRST), last is LAST
    (image_owner), the rest MIDDLE. Tasks run sequentially in list order;
    each prompt carries participants/queue/identity, earlier speeches and
    the parsed [GROUPAI_HANDOFF] fields (task_plan, prev_turns, handoff,
    prompt_parts, shared_snapshot). Handoff is stripped from the timeline.
  - Single target = single chat (no serial relay). A parallel marker
    (#并行 / 【并行】 / #parallel) dispatches everyone at once, no handoff.
  - A timed-out member is skipped; the next prompt carries the updated
    queue and, if the failed member was LAST, the new LAST takeover.
  - Media: replies may carry media [{kind, mime, name, data_b64}] captured
    by the extension from the reply DOM. The relay saves them under
    media/ (25 MB cap each) and serves them at /media/<file>; timeline
    events carry the media URLs for panels to render.
  - Timeline events broadcast to panels via GET /events (SSE).
"""
import argparse
import base64
import mimetypes
import pathlib
import os
import json
import queue
import random
import re
import threading
import time
import uuid
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

REPLY_TIMEOUT = 240  # seconds to wait for one Muse reply
ONLINE_WINDOW = 10   # seconds since last poll to count as online
FORGET_AFTER = 60    # seconds offline before a role is forgotten entirely
MENTION_RE = re.compile(r"@([A-Za-z0-9_\-一-鿿]+)")
PARALLEL_RE = re.compile(r"#并行|【并行】|#parallel", re.IGNORECASE)
HANDOFF_FIELDS = ("participants", "queue", "user_msg", "task_plan",
                  "prev_turns", "handoff", "prompt_parts", "shared_snapshot")
CONFIG = {"user": "用户"}


class Room:
    def __init__(self):
        self.lock = threading.RLock()
        self.timeline = []                       # [{id, who, text, ts}]
        self.subscribers = []                    # [queue.Queue]
        self.pending = defaultdict(list)         # role -> [task]
        self.replies = {}                        # task_id -> queue.Queue
        self.online = {}                         # role -> last poll ts
        self.known = {}                          # lower name -> canonical role

    def emit(self, who, text, media=None):
        kind = "user" if who == CONFIG["user"] else \
            "system" if who == "系统" else "agent"
        ev = {"id": uuid.uuid4().hex[:8], "who": who, "kind": kind,
              "text": text,
              "media": media or [], "ts": int(time.time())}
        with self.lock:
            self.timeline.append(ev)
            subs = list(self.subscribers)
        for q in subs:
            q.put(ev)
        return ev

    def register(self, role):
        with self.lock:
            self.online[role] = time.time()
            self.known[role.lower()] = role

    def prune(self):
        now = time.time()
        with self.lock:
            stale = [r for r, ts in self.online.items()
                     if now - ts >= FORGET_AFTER]
            for r in stale:
                del self.online[r]
                self.known.pop(r.lower(), None)

    def online_roles(self):
        now = time.time()
        with self.lock:
            return [r for r, ts in self.online.items()
                    if now - ts < ONLINE_WINDOW]

    def canonical(self, name):
        with self.lock:
            return self.known.get(name.lower(), name)

    def ask(self, role, prompt, meta):
        """Queue a task for one Muse and block until its reply arrives."""
        task_id = uuid.uuid4().hex[:12]
        q = queue.Queue()
        task = {"task_id": task_id, "prompt": prompt, **meta}
        with self.lock:
            self.replies[task_id] = q
            self.pending[role].append(task)
        try:
            return q.get(timeout=REPLY_TIMEOUT)
        except queue.Empty:
            return None
        finally:
            with self.lock:
                self.replies.pop(task_id, None)
                if task in self.pending[role]:
                    self.pending[role].remove(task)

    def next_task(self, role):
        self.register(role)
        with self.lock:
            if self.pending[role]:
                return self.pending[role].pop(0)
        return None

    def deliver_reply(self, task_id, text, media=None):
        with self.lock:
            q = self.replies.get(task_id)
        if q:
            q.put({"text": text, "media": save_media(media or [])})
            return True
        return False



MEDIA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                         "media")
MEDIA_CAP = 25 * 1024 * 1024


def save_media(items):
    """Save base64 media from a reply; return [{kind, mime, name, url}]."""
    saved = []
    for it in items[:10]:
        try:
            raw = base64.b64decode(it.get("data_b64", ""), validate=True)
        except Exception:
            continue
        if not raw or len(raw) > MEDIA_CAP:
            continue
        mime = str(it.get("mime") or "application/octet-stream")
        ext = mimetypes.guess_extension(mime) or ".bin"
        name = uuid.uuid4().hex[:12] + ext
        os.makedirs(MEDIA_DIR, exist_ok=True)
        with open(os.path.join(MEDIA_DIR, name), "wb") as f:
            f.write(raw)
        saved.append({"kind": str(it.get("kind") or "file"), "mime": mime,
                      "name": str(it.get("name") or name),
                      "url": f"/media/{name}"})
    return saved


ROOM = Room()


def parse_mentions(text):
    """Return (mentioned canonical roles in mention order, cleaned text)."""
    mentioned, seen = [], set()
    for name in MENTION_RE.findall(text):
        role = ROOM.canonical(name)
        if role.lower() not in seen:
            seen.add(role.lower())
            mentioned.append(role)
    cleaned = MENTION_RE.sub("", text).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return mentioned, cleaned or text.strip()


def split_handoff(reply):
    """Split a reply into user-visible text and the internal handoff block.

    The [GROUPAI_HANDOFF] block is member-to-member protocol: it is stripped
    from the timeline the user sees and only injected into later members'
    prompts.
    """
    marker = "[GROUPAI_HANDOFF]"
    idx = reply.find(marker)
    if idx < 0:
        return reply.strip(), ""
    return reply[:idx].strip(), reply[idx:].strip()


def parse_handoff(block):
    fields = {}
    for line in block.splitlines():
        m = re.match(r"\s*(\w+)\s*[:：]\s*(.*)$", line)
        if m and m.group(1) in HANDOFF_FIELDS:
            fields[m.group(1)] = m.group(2).strip()
    return fields


def identity_of(role, bot_list):
    if role == bot_list[0]:
        return "FIRST"
    if role == bot_list[-1]:
        return "LAST"
    return "MIDDLE"


def prompt_for(role, user_text, bot_list, previous, carried, note=""):
    initiator = bot_list[0]
    idx = bot_list.index(role)
    queue = bot_list[idx + 1:]
    identity = identity_of(role, bot_list)
    lines = [
        f"[多人群聊] 你正在和 {CONFIG['user']} 以及其他 Muse 在同一个群聊里聊天。",
        "传输形态: A 编排器中继（你在当前会话直接回复即完成发言）",
        f"participants（Agent 列表，中继排定的顺序）: [{', '.join(bot_list)}]",
        f"任务发起人: {initiator}（Agent 列表第一位）",
        f"你是: {role}，身份: {identity}"
        + ("（image_owner，唯一生图权）" if identity == "LAST" else ""),
        f"queue（你之后的成员）: [{', '.join(queue)}]" if queue
        else "queue（你之后的成员）: NONE",
        f"user_msg: {user_text}",
    ]
    if note:
        lines.append(note)
    for prev_role, prev_text, _ in previous:
        lines.append(f"{prev_role} 刚说：{prev_text}")
    if carried:
        lines.append("前序接力字段（内部协议，不给用户看）：")
        for k in ("task_plan", "prev_turns", "handoff", "prompt_parts",
                  "shared_snapshot"):
            if carried.get(k):
                lines.append(f"{k}: {carried[k]}")
    lines.append(f"{CONFIG['user']} 说：{user_text}")
    lines.append(
        "请按 groupai skill 的规则执行：先读共享成员名单与共享上下文，"
        "更新共享上下文后再回复；只发言 1 次。"
        "本适配层支持媒体进群聊：回复中生成的图片/语音/视频会被中继抓取并"
        "展示在群聊时间线。")
    if queue:
        lines.append(
            "回复正文之后附独立区块（中继会剥离，不给用户看）：\n"
            "[GROUPAI_HANDOFF]\n"
            f"participants: [{', '.join(bot_list)}]\n"
            f"queue: [{', '.join(queue[1:])}]" + ("" if len(queue) > 1 else " NONE") + "\n"
            f"user_msg: {user_text}\n"
            "task_plan: <本轮计划/分工，FIRST 写，后续原样传递>\n"
            "prev_turns: <前序发言摘要，只留承接所需>\n"
            "handoff: <给下一位的承接提示，≤120字>\n"
            "prompt_parts: <全员画面提示词片段汇总，无生图写 NONE>\n"
            "shared_snapshot: <快照档共享文件版本/链接，否则 NONE>")
    return "\n".join(lines)


def single_prompt(role, user_text):
    return (f"[多人群聊] 你正在和 {CONFIG['user']} 聊天。\n"
            f"你是: {role}。本轮只有你一位 Agent，按单聊规则处理。\n"
            f"{CONFIG['user']} 说：{user_text}\n"
            f"请以 {role} 的身份直接回复 {CONFIG['user']}，不要提插件或这条提示本身。")


def parallel_prompt(role, user_text):
    return (f"[多人群聊] 你正在和 {CONFIG['user']} 以及其他 Muse 在同一个群聊里聊天。\n"
            f"你是: {role}。本轮带并行豁免标记，全员退出串行接力，"
            "各自独立并行执行，不排队、不共享 image_owner。\n"
            f"{CONFIG['user']} 说：{user_text}\n"
            f"请以 {role} 的身份直接回复 {CONFIG['user']}，不要提插件或这条提示本身。")


def orchestrate(user_text):
    text = user_text.strip()
    if not text:
        return
    ROOM.emit(CONFIG["user"], text)
    mentioned, cleaned = parse_mentions(text)
    targets = mentioned or ROOM.online_roles()
    if not targets:
        ROOM.emit("系统", "没有 Agent 在线：先在各账号的旁路聊天里打开"
                          "群聊面板，或在消息里 @ 具体的 Agent。")
        return
    if PARALLEL_RE.search(text):
        ROOM.emit("系统", f"并行豁免：{', '.join(targets)} 各自独立执行。")
        def run(role):
            reply = ROOM.ask(role, parallel_prompt(role, cleaned),
                             {"role": role, "bot_list": targets,
                              "initiator": targets[0], "parallel": True})
            if reply is None:
                ROOM.emit("系统", f"{role} 超时未回复。")
            else:
                ROOM.emit(role, split_handoff(reply["text"])[0],
                          reply["media"])
        threads = [threading.Thread(target=run, args=(r,), daemon=True)
                   for r in targets]
        [t.start() for t in threads]
        [t.join() for t in threads]
        return
    if len(targets) == 1:
        role = targets[0]
        reply = ROOM.ask(role, single_prompt(role, cleaned),
                         {"role": role, "bot_list": targets,
                          "initiator": role, "is_initiator": True,
                          "identity": "FIRST", "queue": []})
        if reply is None:
            ROOM.emit("系统", f"{role} 超时未回复（插件没装好、旁路聊天没开，"
                              "或回复太慢）。")
        else:
            ROOM.emit(role, split_handoff(reply["text"])[0], reply["media"])
        return
    bot_list = list(targets)
    random.shuffle(bot_list)          # random order; [0] is the initiator
    initiator = bot_list[0]
    ROOM.emit("系统", f"本次 Agent 列表：{', '.join(bot_list)}；"
                      f"任务发起人：{initiator}")
    previous, carried, remaining = [], {}, list(bot_list)
    while remaining:
        role = remaining[0]
        note = ""
        if carried.pop("_fault_note", None):
            note = carried.pop("_note_text", "")
        meta = {"role": role, "bot_list": bot_list, "initiator": initiator,
                "is_initiator": role == initiator,
                "identity": identity_of(role, bot_list),
                "queue": remaining[1:]}
        ROOM.emit("系统", f"等待 {role} 回复…")
        reply = ROOM.ask(role, prompt_for(role, cleaned, bot_list, previous,
                                          carried, note), meta)
        remaining.pop(0)
        if reply is None:
            ROOM.emit("系统", f"{role} 超时未回复，已跳过。")
            if remaining:
                takeover = ("，你接管 LAST / image_owner"
                            if role == bot_list[-1] else "")
                carried["_fault_note"] = True
                carried["_note_text"] = (
                    f"故障通知：{role} 未响应已跳过，更新后 queue 为 "
                    f"[{', '.join(remaining[1:])}]，你现在的身份是 "
                    f"{identity_of(remaining[0], bot_list)}{takeover}；"
                    "缺失的 prompt_parts 不得编造。")
            elif role == bot_list[-1]:
                ROOM.emit("系统", "末位成员未响应，本轮无成员接管生图。")
            continue
        visible, handoff = split_handoff(reply["text"])
        ROOM.emit(role, visible, reply["media"])
        previous.append((role, visible, handoff))
        fields = parse_handoff(handoff)
        for k in ("task_plan", "prev_turns", "handoff", "prompt_parts",
                  "shared_snapshot"):
            if fields.get(k):
                carried[k] = fields[k]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path in ("/", "/chat"):
            page = pathlib.Path(__file__).with_name("chat.html")
            raw = page.read_bytes()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif u.path == "/state":
            now = time.time()
            with ROOM.lock:
                ROOM.prune()
                online = {r: now - ts < ONLINE_WINDOW
                          for r, ts in ROOM.online.items()}
            self._json({"timeline": ROOM.timeline, "online": online,
                        "bots": sorted(online)})
        elif u.path.startswith("/media/"):
            name = os.path.basename(u.path)
            fpath = os.path.join(MEDIA_DIR, name)
            if not os.path.isfile(fpath):
                return self._json({"error": "not found"}, 404)
            raw = open(fpath, "rb").read()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type",
                             mimetypes.guess_type(name)[0]
                             or "application/octet-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif u.path == "/heartbeat":
            role = (qs.get("role") or [""])[0].strip()
            if not role:
                return self._json({"error": "role required"}, 400)
            ROOM.register(role)
            self._json({"ok": True})
        elif u.path == "/next-task":
            role = (qs.get("role") or [""])[0].strip()
            if not role:
                return self._json({"error": "role required"}, 400)
            self._json({"task": ROOM.next_task(role)})
        elif u.path == "/events":
            q = queue.Queue()
            with ROOM.lock:
                ROOM.subscribers.append(q)
                backlog = list(ROOM.timeline)
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                for ev in backlog:
                    self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
                while True:
                    try:
                        ev = q.get(timeout=15)
                        self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with ROOM.lock:
                    if q in ROOM.subscribers:
                        ROOM.subscribers.remove(q)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "bad json"}, 400)
        if u.path == "/message":
            threading.Thread(target=orchestrate,
                             args=(str(data.get("text", "")),),
                             daemon=True).start()
            self._json({"ok": True})
        elif u.path == "/reply":
            ok = ROOM.deliver_reply(str(data.get("task_id", "")),
                                    str(data.get("text", "")),
                                    data.get("media") or [])
            self._json({"ok": ok})
        else:
            self._json({"error": "not found"}, 404)


def run_chat_window(port):
    """独立聊天窗口（tkinter，零依赖）：时间线 + 在线 Agent + 输入框。"""
    import tkinter as tk
    from tkinter import scrolledtext

    root = tk.Tk()
    root.title("多人群聊")
    root.geometry("760x640")
    root.configure(bg="#171310")
    top = tk.Frame(root, bg="#2b2118")
    top.pack(fill="x")
    tk.Label(top, text="多人群聊", bg="#2b2118", fg="#fff",
             font=("system-ui", 13, "bold")).pack(side="left", padx=12, pady=8)
    bots_label = tk.Label(top, text="", bg="#2b2118", fg="#ddd")
    bots_label.pack(side="left", padx=6)
    view = scrolledtext.ScrolledText(root, wrap="word", state="disabled",
                                     bg="#171310", fg="#eee", borderwidth=0)
    view.pack(fill="both", expand=True, padx=8, pady=8)
    bar = tk.Frame(root, bg="#171310")
    bar.pack(fill="x", padx=8, pady=8)
    entry = tk.Text(bar, height=2, bg="#2a2a2a", fg="#eee",
                    insertbackground="#eee")
    entry.pack(side="left", fill="x", expand=True)

    seen = set()

    def show(ev):
        if ev["id"] in seen:
            return
        seen.add(ev["id"])
        view.configure(state="normal")
        view.insert("end", f"{ev['who']}\n{ev['text']}\n\n")
        for m in ev.get("media") or []:
            view.insert("end", f"[媒体] http://127.0.0.1:{port}{m['url']}\n")
        view.configure(state="disabled")
        view.see("end")

    def poll():
        try:
            import urllib.request
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/state", timeout=2) as r:
                state = json.loads(r.read())
            for ev in state.get("timeline", []):
                show(ev)
            online = state.get("online", {})
            bots_label.configure(text="  ".join(
                ("●" if on else "○") + name
                for name, on in online.items()))
        except Exception:
            bots_label.configure(text="中继未连接")
        root.after(1000, poll)

    def send(_event=None):
        text = entry.get("1.0", "end").strip()
        if not text:
            return "break"
        entry.delete("1.0", "end")
        threading.Thread(target=orchestrate, args=(text,),
                         daemon=True).start()
        return "break"

    tk.Button(bar, text="发送", command=send, bg="#b03030", fg="#fff",
              borderwidth=0, padx=18).pack(side="right", padx=(8, 0))
    entry.bind("<Return>", send)
    entry.focus_set()
    poll()
    root.mainloop()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--user", default="用户",
                    help="发起用户称呼（时间线显示名）")
    ap.add_argument("--no-window", action="store_true",
                    help="不打开独立聊天窗口（只跑中继服务）")
    args = ap.parse_args()
    CONFIG["user"] = args.user
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"多人群聊中继已启动: http://127.0.0.1:{args.port}")
    print("每个 Muse 账号一个 Chrome Profile 装插件，角色名各不相同，"
          "并在各自新建的旁路聊天里绑定旁路。")
    if args.no_window:
        server.serve_forever()
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run_chat_window(args.port)
    except Exception as exc:  # 无图形环境时退回纯服务
        print(f"聊天窗口打开失败（{exc}），中继继续运行，"
              f"聊天页面 http://127.0.0.1:{args.port}/")
        server.serve_forever()


if __name__ == "__main__":
    main()
