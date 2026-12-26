#!/usr/bin/env python3
"""Local relay for the Muse multi-agent group chat (groupai form A).

Binds to 127.0.0.1 only. No third-party dependencies.

Model:
  - One user + N Muse Agents (agent_a, agent_b, ...). Each Agent runs in its
    own isolated headless browser profile managed by headless/runner.py,
    pointed at a dedicated SIDE chat (never the main chat).
  - Panel POST /message {text}. Mentions are parsed from the text:
      "@agent_b 你好"           -> only agent_b receives a task
      "@agent_a @agent_b 你们好" -> both receive a task
      "你们好" (no mention)     -> every currently online bot receives a task
  - Groupai form A (orchestrator relay): the mentioned Agents are shuffled
    into a random Agent list; [0] is the initiator (FIRST), last is LAST
    (image_owner), the rest MIDDLE. Tasks run sequentially in list order;
    each prompt carries participants/role/queue/user_msg and the parsed
    [GROUPAI_HANDOFF] fields (task_plan, prev_turns, handoff, prompt_parts,
    shared_snapshot) without duplicating verbatim previous speeches. Handoff
    is stripped from the timeline.
  - Multiple user messages are processed strictly in FIFO turn order via a
    room-level serial queue so concurrent rounds never interleave.
  - Single target = single chat (no serial relay). A parallel marker
    (#并行 / 【并行】 / #parallel) dispatches everyone at once, no handoff.
  - Offline @ targets fail fast instead of blocking for 240s.
  - A timed-out or errored member is skipped; remaining members receive the
    updated participants/identity/queue (promoting FIRST if needed). If LAST
    fails after earlier members spoke, the last healthy speaker is notified to
    take over LAST / image_owner per SKILL.md §5.
  - Media: replies may carry media [{kind, mime, name, data_b64}] captured
    by headless/runner.py from the reply network/DOM. The relay saves them
    under media/ (25 MB cap each) and serves them at /media/<file>; timeline
    events carry the media URLs for panels to render.
  - Timeline events broadcast to panels via GET /events (SSE).
"""
import argparse
import base64
import hashlib
import ipaddress
import json
import mimetypes
import os
import pathlib
import queue
import random
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

CLAIM_TIMEOUT = 30          # seconds for an online headless worker to claim a queued task
STALL_TIMEOUT = 90          # seconds without ANY heartbeat from worker before assuming frozen
NO_START_TIMEOUT = 120      # seconds after send with 0 chars, 0 media, and not generating
IDLE_HANDOFF_TIMEOUT = 180  # seconds after Muse stopped generating with still no [GROUPAI_HANDOFF]
MAX_TASK_TIMEOUT = 1800     # 30-minute hard safety ceiling even while actively generating
ONLINE_WINDOW = 25          # seconds since last poll to count as online (SSE streams stay online continuously)
FORGET_AFTER = 120          # seconds offline before a role is forgotten entirely
DISCONNECT_ABORT_GRACE = 8  # seconds after SSE drop before aborting in-flight task
MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9_\-\u4e00-\u9fff]+)")
PARALLEL_RE = re.compile(r"#并行|【并行】|#parallel", re.IGNORECASE)
HANDOFF_FIELDS = ("participants", "queue", "user_msg", "task_plan",
                  "prev_turns", "handoff", "prompt_parts", "shared_snapshot")
ALLOWED_ORIGIN_RE = re.compile(
    r"^http://(?:127\.0\.0\.1|localhost)(?::\d+)?$",
    re.IGNORECASE,
)
MAX_POST_BODY = 128 * 1024 * 1024
SAFE_MEDIA_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/mp4": ".m4a",
    "audio/webm": ".webm",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
    "audio/opus": ".opus",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
}
SAFE_MEDIA_EXT_MIME = {ext: mime for mime, ext in SAFE_MEDIA_MIME_EXT.items()}
SAFE_MEDIA_EXT_MIME[".jpeg"] = "image/jpeg"
CONFIG = {
    "user": "用户",
    "stall_timeout": STALL_TIMEOUT,
    "claim_timeout": CLAIM_TIMEOUT,
}


class Room:
    def __init__(self):
        self.lock = threading.RLock()
        self.timelines = {"default": []}         # group_id -> [{id, group_id, who, kind, text, media, ts}]
        self.timeline = self.timelines["default"]
        self.subscribers = []                    # [queue.Queue]
        self.pending = defaultdict(list)         # role -> [task]
        self.replies = {}                        # task_id -> queue.Queue
        self.task_liveness = {}                  # task_id -> active liveness & progress metadata
        self.in_flight = {}                      # role -> {task_id, client_id, group_id}
        self.online = {}                         # role -> last poll ts
        self.versions = {}                       # role -> runner version string
        self.known = {}                          # lower name -> canonical role
        self.status = {}                         # role -> {detail, started_at, ts, group_id}
        self.last_media_debug = {}               # role -> last media capture debug info
        self.last_handoff_debug = {}             # role -> last handoff parse debug info
        self.ui_colors = {}                      # role -> hex color string (#rrggbb)
        self.task_streams = defaultdict(list)    # role -> [(queue.Queue, client_id)]
        self.turn_queue = queue.Queue()          # default group FIFO queue (alias)
        self._group_queues = {"default": self.turn_queue}
        self._group_workers = set()
        self.cancel_gen = 0                      # global cancel gen (cancel_all)
        self.group_cancel_gen = defaultdict(int) # per-group cancel gen (cancel_group)
        self._worker_started = False
        self.history_path = None                 # optional JSON file for persistent timeline
        self._save_lock = threading.Lock()       # dedicated lock for disk persistence outside ROOM.lock

    def configure_history(self, path):
        self.history_path = path
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            tl_default = data.get("timeline") if isinstance(data, dict) else data
            tls_map = data.get("timelines") if isinstance(data, dict) else None
            colors = data.get("colors") if isinstance(data, dict) else None
            with self.lock:
                if isinstance(tls_map, dict):
                    loaded = {}
                    for gid, evs in tls_map.items():
                        if not isinstance(evs, list):
                            continue
                        clean = []
                        for ev in evs:
                            if isinstance(ev, dict) and ev.get("id"):
                                item = dict(ev)
                                item.setdefault("group_id", str(gid))
                                clean.append(item)
                        loaded[str(gid)] = clean
                    loaded.setdefault("default", [])
                    self.timelines = loaded
                    self.timeline = self.timelines["default"]
                elif isinstance(tl_default, list):
                    clean = []
                    for ev in tl_default:
                        if isinstance(ev, dict) and ev.get("id"):
                            item = dict(ev)
                            item.setdefault("group_id", "default")
                            clean.append(item)
                    self.timelines["default"] = clean
                    self.timeline = self.timelines["default"]
                if isinstance(colors, dict):
                    self.ui_colors = {
                        str(k): str(v) for k, v in colors.items()
                        if isinstance(v, str) and re.match(r"^#[0-9a-fA-F]{6}$", v)
                    }
        except Exception:
            pass

    def _write_history(self, timelines_snapshot=None, colors_snapshot=None):
        path = self.history_path
        if not path:
            return
        with self.lock:
            if timelines_snapshot is None:
                timelines_snapshot = {gid: list(evs) for gid, evs in self.timelines.items()}
            if colors_snapshot is None:
                colors_snapshot = dict(self.ui_colors)
        default_tl = list(timelines_snapshot.get("default", []))
        with self._save_lock:
            try:
                parent = os.path.dirname(os.path.abspath(path))
                os.makedirs(parent, exist_ok=True)
                tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "timeline": default_tl,
                            "timelines": timelines_snapshot,
                            "colors": colors_snapshot,
                        },
                        f, ensure_ascii=False, indent=2,
                    )
                for attempt in range(3):
                    try:
                        os.replace(tmp, path)
                        break
                    except PermissionError:
                        if attempt < 2:
                            time.sleep(0.05)
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass
            except Exception:
                pass

    def set_colors(self, colors):
        if not isinstance(colors, dict):
            return
        cleaned = {
            str(k).strip(): str(v).strip()
            for k, v in colors.items()
            if str(k).strip() and isinstance(v, str) and re.match(r"^#[0-9a-fA-F]{6}$", v.strip())
        }
        with self.lock:
            self.ui_colors = cleaned
            tls_snap = {gid: list(evs) for gid, evs in self.timelines.items()}
        self._write_history(tls_snap, cleaned)

    def _prune_unreferenced_media(self):
        if not os.path.isdir(MEDIA_DIR):
            return
        referenced = set()
        with self.lock:
            for evs in self.timelines.values():
                for ev in evs:
                    for m in ev.get("media") or []:
                        u = str((m or {}).get("url") or "")
                        if u.startswith("/media/"):
                            referenced.add(os.path.basename(u))
        for name in os.listdir(MEDIA_DIR):
            if name in referenced:
                continue
            fp = os.path.join(MEDIA_DIR, name)
            if os.path.isfile(fp):
                try:
                    os.remove(fp)
                except Exception:
                    pass

    def clear_history(self, clear_media=True, group_id=None):
        gid = str(group_id or "").strip()
        with self.lock:
            if gid:
                self.timelines[gid] = []
                if gid == "default":
                    self.timeline = self.timelines["default"]
            else:
                for k in list(self.timelines.keys()):
                    self.timelines[k] = []
                self.timelines.setdefault("default", [])
                self.timeline = self.timelines["default"]
            tls_snap = {k: list(v) for k, v in self.timelines.items()}
            subs = list(self.subscribers)
        self._write_history(tls_snap)
        if clear_media:
            self._prune_unreferenced_media()
        for q in subs:
            q.put(("reset", {"group_id": gid}))

    def delete_group_history(self, group_id):
        gid = str(group_id or "").strip()
        if not gid:
            return
        with self.lock:
            self.timelines.pop(gid, None)
            if gid == "default":
                self.timelines["default"] = []
                self.timeline = self.timelines["default"]
            tls_snap = {k: list(v) for k, v in self.timelines.items()}
            subs = list(self.subscribers)
        self._write_history(tls_snap)
        self._prune_unreferenced_media()
        for q in subs:
            q.put(("reset", {"group_id": gid}))

    def start_worker(self, group_id="default"):
        gid = str(group_id or "default").strip() or "default"
        with self.lock:
            self._worker_started = True
            if gid not in self._group_queues:
                self._group_queues[gid] = queue.Queue()
            if gid in self._group_workers:
                return
            self._group_workers.add(gid)
            q = self._group_queues[gid]
        threading.Thread(target=self._turn_loop, args=(gid, q), daemon=True).start()

    def _turn_loop(self, group_id, q):
        while True:
            text = q.get()
            try:
                orchestrate(text, group_id=group_id)
            except Exception as exc:
                self.emit("系统", f"编排器内部错误：{exc}", group_id=group_id)
            finally:
                q.task_done()

    def submit(self, text, group_id="default"):
        gid = str(group_id or "default").strip() or "default"
        self.start_worker(gid)
        with self.lock:
            q = self._group_queues[gid]
        q.put(text)

    def emit(self, who, text, media=None, group_id="default"):
        gid = str(group_id or "default").strip() or "default"
        kind = "user" if who == CONFIG["user"] else \
            "system" if who == "系统" else "agent"
        ev = {"id": uuid.uuid4().hex[:8], "group_id": gid, "who": who, "kind": kind,
              "text": text,
              "media": media or [], "ts": int(time.time())}
        with self.lock:
            tl = self.timelines.setdefault(gid, [])
            tl.append(ev)
            if gid == "default":
                self.timeline = tl
            tls_snap = {k: list(v) for k, v in self.timelines.items()}
            subs = list(self.subscribers)
        self._write_history(tls_snap)
        for q in subs:
            q.put(("message", ev))
        return ev

    def set_status(self, role, detail="", group_id=""):
        role = self.canonical(role)
        with self.lock:
            if detail:
                prev = self.status.get(role)
                started = prev["started_at"] if prev else int(time.time())
                gid = group_id or (prev.get("group_id") if prev else "")
                if not gid:
                    cur = self.in_flight.get(role)
                    if cur:
                        gid = cur.get("group_id") or ""
                self.status[role] = {
                    "detail": str(detail),
                    "started_at": started,
                    "ts": int(time.time()),
                    "group_id": gid or "default",
                }
            else:
                self.status.pop(role, None)
            snapshot = dict(self.status)
            subs = list(self.subscribers)
        for q in subs:
            q.put(("status", snapshot))

    def _online_snapshot_locked(self):
        now = time.time()
        self.prune()
        return {r: bool(self.task_streams.get(r)) or (now - ts < ONLINE_WINDOW)
                for r, ts in self.online.items()}

    def broadcast_accounts(self, snapshot):
        with self.lock:
            subs = list(self.subscribers)
        for q in subs:
            q.put(("accounts", snapshot))

    def _broadcast_online(self):
        with self.lock:
            snapshot = self._online_snapshot_locked()
            subs = list(self.subscribers)
        for q in subs:
            q.put(("online", snapshot))

    def current_cancel_gen(self, group_id=None):
        with self.lock:
            if group_id is not None:
                return (self.cancel_gen, self.group_cancel_gen[group_id])
            return self.cancel_gen

    def is_cancelled(self, gen, group_id=None):
        with self.lock:
            if isinstance(gen, tuple):
                g_all, g_grp = gen
                if self.cancel_gen != g_all:
                    return True
                if group_id is not None and self.group_cancel_gen[group_id] != g_grp:
                    return True
                return False
            return self.cancel_gen != gen

    def register(self, role, version=""):
        notify = False
        with self.lock:
            role = self.known.get(role.lower(), role)
            now = time.time()
            prev_ts = self.online.get(role)
            was_online = prev_ts is not None and (
                bool(self.task_streams.get(role)) or (now - prev_ts < ONLINE_WINDOW)
            )
            self.online[role] = now
            self.known[role.lower()] = role
            if version:
                self.versions[role] = version
            if not was_online:
                notify = True
        if notify:
            self._broadcast_online()
        return role

    def prune(self):
        now = time.time()
        with self.lock:
            stale = [r for r, ts in self.online.items()
                     if now - ts >= FORGET_AFTER and not self.task_streams.get(r)]
            for r in stale:
                del self.online[r]
                self.known.pop(r.lower(), None)

    def online_roles(self):
        now = time.time()
        with self.lock:
            return [r for r, ts in self.online.items()
                    if self.task_streams.get(r) or (now - ts < ONLINE_WINDOW)]

    def canonical(self, name):
        with self.lock:
            return self.known.get(name.lower(), name)

    def touch_liveness(self, role, task_id="", state="", generating=None,
                       chars=None, media_count=None):
        """Record active heartbeat/progress from an extension so long healthy Muse turns never false-timeout."""
        role = self.canonical(role)
        now = time.time()
        with self.lock:
            tid = task_id
            if not tid:
                cur = self.in_flight.get(role)
                tid = cur["task_id"] if cur else ""
            lv = self.task_liveness.get(tid) if tid else None
            if not lv:
                return False
            lv["last_heartbeat"] = now
            progressed = False
            if state:
                lv["state"] = state
            if generating is not None:
                lv["generating"] = bool(generating)
                if lv["generating"]:
                    progressed = True
            if chars is not None:
                c = int(chars)
                if c > lv["chars"]:
                    progressed = True
                lv["chars"] = c
            if media_count is not None:
                m = int(media_count)
                if m > lv["media_count"]:
                    progressed = True
                lv["media_count"] = m
            if state in ("sending", "streaming", "generating", "capturing_media"):
                progressed = True
            if progressed:
                lv["last_progress"] = now
            return True

    def _notify_cancel_task(self, role, task_id):
        role = self.canonical(role)
        with self.lock:
            streams = [sq for sq, _ in self.task_streams.get(role, [])]
        for sq in streams:
            sq.put(("cancel", {"task_id": task_id}))

    def ask(self, role, prompt, meta, expected_cancel_gen=None):
        """Queue a task for one Muse and wait using active-liveness monitoring instead of a blind wall-clock cap."""
        role = self.canonical(role)
        task_id = uuid.uuid4().hex[:12]
        group_id = str((meta or {}).get("group_id") or "default").strip() or "default"
        q = queue.Queue()
        task = {"task_id": task_id, "prompt": prompt, "group_id": group_id, **meta}
        now = time.time()
        lv = {
            "role": role,
            "group_id": group_id,
            "created_at": now,
            "claimed_at": None,
            "last_heartbeat": now,
            "last_progress": now,
            "state": "queued",
            "generating": False,
            "chars": 0,
            "media_count": 0,
        }
        with self.lock:
            if expected_cancel_gen is not None and self.is_cancelled(expected_cancel_gen, group_id=group_id):
                return {"cancelled": True, "text": "", "media": []}
            self.replies[task_id] = q
            self.task_liveness[task_id] = lv
            self.pending[role].append(task)
            streams = [sq for sq, _ in self.task_streams.get(role, [])]
        self.set_status(role, f"等待 {role} 接单…", group_id=group_id)
        for sq in streams:
            sq.put(("wakeup", {}))
        try:
            while True:
                try:
                    return q.get(timeout=1.0)
                except queue.Empty:
                    pass
                now = time.time()
                with self.lock:
                    if expected_cancel_gen is not None and self.is_cancelled(expected_cancel_gen, group_id=group_id):
                        return {"cancelled": True, "text": "", "media": []}
                    snap = dict(lv)
                if now - snap["created_at"] >= MAX_TASK_TIMEOUT:
                    self._notify_cancel_task(role, task_id)
                    return {"error": f"任务总时长超过 {MAX_TASK_TIMEOUT} 秒上限", "text": "", "media": []}
                if snap["claimed_at"] is None:
                    if now - snap["created_at"] >= CONFIG["claim_timeout"]:
                        self._notify_cancel_task(role, task_id)
                        return {
                            "error": f"超过 {CONFIG['claim_timeout']} 秒未接单（请检查无头托管进程或旁路会话状态）",
                            "text": "",
                            "media": [],
                        }
                    continue
                if now - snap["last_heartbeat"] >= CONFIG["stall_timeout"]:
                    self._notify_cancel_task(role, task_id)
                    return {
                        "error": f"托管客户端超过 {CONFIG['stall_timeout']} 秒无响应心跳（会话可能已卡死）",
                        "text": "",
                        "media": [],
                    }
                if not snap["generating"]:
                    if snap["state"] == "waiting_start" and now - snap["last_progress"] >= NO_START_TIMEOUT:
                        self._notify_cancel_task(role, task_id)
                        return {
                            "error": f"发送后超过 {NO_START_TIMEOUT} 秒未检测到 Muse 开始响应",
                            "text": "",
                            "media": [],
                        }
                    if snap["state"] == "waiting_handoff" and now - snap["last_progress"] >= IDLE_HANDOFF_TIMEOUT:
                        self._notify_cancel_task(role, task_id)
                        return {
                            "error": f"Muse 已停止生成且超过 {IDLE_HANDOFF_TIMEOUT} 秒未输出 [GROUPAI_HANDOFF]",
                            "text": "",
                            "media": [],
                        }
        finally:
            with self.lock:
                cur = self.in_flight.get(role)
                should_clear_status = (cur is None) or (cur.get("task_id") == task_id)
                self.replies.pop(task_id, None)
                self.task_liveness.pop(task_id, None)
                if task in self.pending[role]:
                    self.pending[role].remove(task)
                if cur and cur.get("task_id") == task_id:
                    self.in_flight.pop(role, None)
            if should_clear_status:
                self.set_status(role, "")

    def cancel_group(self, group_id):
        """Immediately cancel active/queued tasks belonging to a specific group."""
        gid = str(group_id or "default").strip() or "default"
        cancelled_any = False
        reply_queues = []
        cancel_notifs = []
        roles_to_clear = []
        with self.lock:
            self.group_cancel_gen[gid] += 1
            gq = self._group_queues.get(gid)
            if gq is not None:
                while True:
                    try:
                        gq.get_nowait()
                        gq.task_done()
                        cancelled_any = True
                    except queue.Empty:
                        break
            target_tids = set()
            for r in list(self.pending.keys()):
                kept = []
                for t in self.pending[r]:
                    if (t.get("group_id") or "default") == gid:
                        target_tids.add(t["task_id"])
                        cancelled_any = True
                    else:
                        kept.append(t)
                self.pending[r] = kept
            for r, cur in list(self.in_flight.items()):
                if (cur.get("group_id") or "default") == gid:
                    tid = cur["task_id"]
                    target_tids.add(tid)
                    self.in_flight.pop(r, None)
                    roles_to_clear.append(r)
                    for sq, _ in self.task_streams.get(r, []):
                        cancel_notifs.append((sq, tid))
                    cancelled_any = True
            for tid, lv in list(self.task_liveness.items()):
                if (lv.get("group_id") or "default") == gid:
                    target_tids.add(tid)
            for tid in target_tids:
                rq = self.replies.pop(tid, None)
                if rq is not None:
                    reply_queues.append(rq)
                    cancelled_any = True
                self.task_liveness.pop(tid, None)
            for r, st in list(self.status.items()):
                if (st.get("group_id") or "default") == gid and r not in roles_to_clear:
                    roles_to_clear.append(r)
        for rq in reply_queues:
            rq.put({"cancelled": True, "text": "", "media": []})
        for sq, tid in cancel_notifs:
            sq.put(("cancel", {"task_id": tid}))
        for r in roles_to_clear:
            self.set_status(r, "")
        return cancelled_any

    def cancel_all(self):
        """Immediately cancel all active/queued tasks and notify workers to stop."""
        cancelled_any = False
        with self.lock:
            self.cancel_gen += 1
            # Drain queued future user turns across all groups
            for gq in list(self._group_queues.values()):
                while True:
                    try:
                        gq.get_nowait()
                        gq.task_done()
                        cancelled_any = True
                    except queue.Empty:
                        break
            # Clear pending per-role tasks
            for r in list(self.pending.keys()):
                if self.pending[r]:
                    self.pending[r].clear()
                    cancelled_any = True
            # Wake up every blocked ask() with cancelled=True and clear replies map immediately
            reply_queues = list(self.replies.values())
            if reply_queues:
                cancelled_any = True
            self.replies.clear()
            self.task_liveness.clear()
            # Notify all connected worker streams to abort current task & click Stop
            all_streams = []
            for streams in self.task_streams.values():
                for sq, _ in streams:
                    all_streams.append(sq)
            self.in_flight.clear()
            roles_with_status = list(self.status.keys())
        for rq in reply_queues:
            rq.put({"cancelled": True, "text": "", "media": []})
        for sq in all_streams:
            sq.put(("cancel", {}))
        for r in roles_with_status:
            self.set_status(r, "")
        return cancelled_any

    def abort_in_flight(self, role, reason, expected_client_id=None, expected_task_id=None):
        """Immediately fail an in-flight task when its browser tab refreshes, unbinds, or disconnects."""
        role = self.canonical(role)
        q = None
        with self.lock:
            cur = self.in_flight.get(role)
            if not cur:
                return False
            if expected_client_id is not None and cur.get("client_id") != expected_client_id:
                return False
            if expected_task_id is not None and cur.get("task_id") != expected_task_id:
                return False
            task_id = cur["task_id"]
            q = self.replies.get(task_id)
            self.in_flight.pop(role, None)
        if q:
            q.put({"error": reason, "text": "", "media": []})
            return True
        return False

    def subscribe_tasks(self, role, client_id="", version=""):
        q = queue.Queue()
        abort_reason = None
        abort_tid = None
        with self.lock:
            role = self.register(role, version=version)
            # If a NEW worker/page instance (different client_id) connects while an older one held an in-flight task,
            # the old session was restarted/refreshed and will never deliver its reply -> abort immediately.
            cur = self.in_flight.get(role)
            if client_id and cur and cur.get("client_id") and cur["client_id"] != client_id:
                abort_tid = cur["task_id"]
                abort_reason = "页面已刷新，旧任务已中断"
            self.task_streams[role].append((q, client_id))
            if self.pending[role]:
                q.put(("wakeup", {}))
        if abort_tid:
            self.abort_in_flight(role, abort_reason, expected_task_id=abort_tid)
        return q, role

    def unsubscribe_tasks(self, role, q, client_id=""):
        role = self.canonical(role)
        watch_tid = None
        with self.lock:
            streams = self.task_streams.get(role)
            if streams:
                streams[:] = [(sq, cid) for sq, cid in streams if sq is not q]
            if streams is not None and not streams:
                self.task_streams.pop(role, None)
                # SSE 长连接断开后只留 4 秒重连宽限，避免进程退出后假在线
                if role in self.online:
                    self.online[role] = min(
                        self.online[role], time.time() - ONLINE_WINDOW + 4
                    )
                def _notify_offline_later():
                    time.sleep(4.2)
                    self._broadcast_online()
                threading.Thread(target=_notify_offline_later, daemon=True).start()
            # If the disconnected client owned an in-flight task and has no remaining active stream,
            # schedule a short grace watchdog so crashes don't stall for minutes.
            cur = self.in_flight.get(role)
            still_has_client = any(
                cid == client_id for _, cid in self.task_streams.get(role, [])
            ) if client_id else bool(self.task_streams.get(role))
            if cur and not still_has_client and (not client_id or cur.get("client_id") == client_id):
                watch_tid = cur["task_id"]
        if watch_tid:
            def _watchdog():
                time.sleep(DISCONNECT_ABORT_GRACE)
                with self.lock:
                    reconnected = any(
                        cid == client_id for _, cid in self.task_streams.get(role, [])
                    ) if client_id else bool(self.task_streams.get(role))
                if not reconnected:
                    self.abort_in_flight(
                        role,
                        f"托管连接断开超过 {DISCONNECT_ABORT_GRACE} 秒，任务中断",
                        expected_task_id=watch_tid,
                    )
            threading.Thread(target=_watchdog, daemon=True).start()

    def mark_offline(self, role, client_id=""):
        role = self.canonical(role)
        with self.lock:
            if client_id:
                streams = self.task_streams.get(role)
                if streams:
                    streams[:] = [(sq, cid) for sq, cid in streams if cid != client_id]
                    if not streams:
                        self.task_streams.pop(role, None)
            if not self.task_streams.get(role) and role in self.online:
                self.online[role] = 0
        self._broadcast_online()
        self.abort_in_flight(
            role,
            "托管会话已关闭或刷新，任务中断",
            expected_client_id=client_id if client_id else None,
        )

    def next_task(self, role, client_id="", version=""):
        role = self.register(role, version=version)
        abort_tid = None
        with self.lock:
            cur = self.in_flight.get(role)
            if client_id and cur and cur.get("client_id") and cur["client_id"] != client_id:
                abort_tid = cur["task_id"]
            task = self.pending[role].pop(0) if self.pending[role] else None
            if task:
                now = time.time()
                self.in_flight[role] = {
                    "task_id": task["task_id"],
                    "client_id": client_id,
                    "group_id": task.get("group_id") or "default",
                }
                lv = self.task_liveness.get(task["task_id"])
                if lv:
                    lv["claimed_at"] = now
                    lv["last_heartbeat"] = now
                    lv["last_progress"] = now
                    lv["state"] = "claimed"
        if abort_tid:
            self.abort_in_flight(role, "页面已刷新，旧任务已中断", expected_task_id=abort_tid)
        if task:
            self.set_status(role, f"{role} 正在填入消息并发送…", group_id=task.get("group_id") or "default")
        return task

    def deliver_reply(self, task_id, text="", media=None, error=None):
        with self.lock:
            q = self.replies.get(task_id)
        if not q:
            return False
        if error:
            q.put({"error": str(error), "text": text or "", "media": []})
            return True
        saved_media = save_media(media or [])
        with self.lock:
            q_now = self.replies.get(task_id)
        if not q_now:
            return False
        q_now.put({"text": text or "", "media": saved_media})
        return True


MEDIA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                         "media")
DEFAULT_HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                                    "history.json")
MEDIA_CAP = 25 * 1024 * 1024
# Muse static 3D document/file attachment placeholder icon (rendered when agent reads/writes .md files)
IGNORED_MEDIA_SHA256 = {
    "ff3273268c9a8f48ddedbba7f0a915086445fcf195049d41654e92d6568216f2",
}


def _is_public_url(url):
    """Reject non-HTTP(S) schemes and loopback/private/link-local/reserved IP targets (SSRF guard)."""
    if not isinstance(url, str):
        return False
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
        return not (
            ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
            or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified
        )
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for _, _, _, _, sockaddr in infos:
        try:
            ip_obj = ipaddress.ip_address(sockaddr[0])
            if (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
                    or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified):
                return False
        except ValueError:
            return False
    return True


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_public_url(newurl):
            raise urllib.error.URLError("Blocked unsafe redirect target")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_SAFE_URL_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _download_source_url(url, timeout=6):
    """Fallback backend download for signed CDN/S3 media URLs with SSRF protection."""
    if not _is_public_url(url):
        return b"", ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with _SAFE_URL_OPENER.open(req, timeout=timeout) as resp:
            mime = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            raw = resp.read(MEDIA_CAP + 1)
            if len(raw) > MEDIA_CAP:
                return b"", ""
            return raw, mime
    except Exception:
        return b"", ""


def _sniff_media_mime(raw, kind_hint="", orig_mime=""):
    """Detect real MIME type from file header magic bytes for extensionless UUID URLs."""
    if not raw or len(raw) < 12:
        return ""
    if raw[:4] == b"OggS":
        return "audio/ogg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return "audio/wav"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:3] == b"ID3" or (raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    if raw[:4] == b"fLaC":
        return "audio/flac"
    if raw[4:8] == b"ftyp":
        if kind_hint == "audio" or orig_mime.startswith("audio/"):
            return "audio/mp4"
        return "video/mp4"
    if raw[:4] == b"\x1a\x45\xdf\xa3":
        if kind_hint == "audio" or orig_mime.startswith("audio/"):
            return "audio/webm"
        return "video/webm"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def save_media(items):
    """Save base64 or backend-fetched media from a reply; return [{kind, mime, name, url}]."""
    saved = []
    seen_sha256 = set()
    dl_deadline = time.time() + 20.0
    for it in items[:10]:
        if not isinstance(it, dict):
            continue
        raw = b""
        mime = str(it.get("mime") or "").split(";")[0].strip().lower()
        kind_hint = str(it.get("kind") or "").strip().lower()
        b64 = it.get("data_b64") or ""
        if b64:
            try:
                raw = base64.b64decode(b64, validate=True)
            except Exception:
                raw = b""
        elif it.get("source_url"):
            rem = dl_deadline - time.time()
            if rem > 0.5:
                raw, dl_mime = _download_source_url(it.get("source_url"), timeout=min(6.0, rem))
                if dl_mime and (not mime or mime == "application/octet-stream"):
                    mime = dl_mime
        if not raw or len(raw) > MEDIA_CAP:
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if digest in IGNORED_MEDIA_SHA256 or digest in seen_sha256:
            continue
        seen_sha256.add(digest)
        sniffed = _sniff_media_mime(raw, kind_hint=kind_hint, orig_mime=mime)
        if sniffed and (not mime or mime == "application/octet-stream" or
                        mime not in SAFE_MEDIA_MIME_EXT or
                        (sniffed.startswith("audio/") and not mime.startswith(("audio/", "video/")))):
            mime = sniffed
        if not mime:
            mime = (mimetypes.guess_type(str(it.get("name") or ""))[0] or "").lower()
        # Strict allowlist: neutralize dangerous active types (text/html, image/svg+xml, js, etc.)
        if mime in SAFE_MEDIA_MIME_EXT:
            ext = SAFE_MEDIA_MIME_EXT[mime]
        else:
            mime = "application/octet-stream"
            ext = ".bin"
        name = uuid.uuid4().hex[:12] + ext
        os.makedirs(MEDIA_DIR, exist_ok=True)
        with open(os.path.join(MEDIA_DIR, name), "wb") as f:
            f.write(raw)
        kind = kind_hint if kind_hint in ("image", "audio", "video", "file") else ""
        if mime == "application/octet-stream":
            kind = "file"
        elif not kind:
            kind = "image" if mime.startswith("image/") else \
                "audio" if mime.startswith("audio/") else \
                "video" if mime.startswith("video/") else "file"
        saved.append({"kind": kind, "mime": mime,
                      "name": str(it.get("name") or name),
                      "url": f"/media/{name}"})
    return saved


ROOM = Room()
ACCOUNTS = None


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


# 仅匹配独立成行（或紧跟协议字段名）的真实 [GROUPAI_HANDOFF] 协议区块（兼容加粗/标题包裹），绝不截断正文中提及 "[GROUPAI_HANDOFF]" 的正常句子
HANDOFF_MARKER_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:```[a-zA-Z]*[ \t]*\n[ \t]*)?(?:#{1,6}[ \t]+)?(?:\*{1,3}|_{1,2})?\[\s*GROUPAI_HANDOFF\s*\](?:\*{1,3}|_{1,2})?(?=[ \t]*(?:\n|$|\*{0,2}(?:"
    + "|".join(HANDOFF_FIELDS)
    + r")\*{0,2}\s*[:：]))",
    re.IGNORECASE,
)


def split_handoff(reply):
    """Split a reply into user-visible text and the internal handoff block.

    Only strips a standalone/protocol [GROUPAI_HANDOFF] block (tolerating
    syntax-highlighted span splits like `[\\nGROUPAI_HANDOFF\\n]`, bold/heading
    wrappers, and glued keys like `[GROUPAI_HANDOFF]participants: ...`), never
    truncating normal prose that merely mentions `[GROUPAI_HANDOFF]` mid-sentence.
    """
    matches = list(HANDOFF_MARKER_RE.finditer(reply))
    if not matches:
        return reply.strip(), ""
    m = matches[-1]
    visible = reply[:m.start()].rstrip()
    # Strip trailing markdown code fence opener if model wrapped the handoff block
    visible = re.sub(r"\n?```(?:text|yaml|markdown)?\s*$", "", visible).strip()
    handoff = "[GROUPAI_HANDOFF]" + reply[m.end():]
    return visible, handoff.strip()


HANDOFF_INLINE_KEY_RE = re.compile(
    r"(?<!\n)(?:[ \t]*\*{0,2})(" + "|".join(HANDOFF_FIELDS) + r")\*{0,2}\s*[:：]",
    re.IGNORECASE,
)
HANDOFF_LINE_KEY_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?\*{0,2}(" + "|".join(HANDOFF_FIELDS) + r")\*{0,2}\s*[:：]",
    re.IGNORECASE,
)


SINGLE_LINE_HANDOFF_FIELDS = frozenset({"participants", "queue", "shared_snapshot"})


def parse_handoff(block):
    """Parse single-line, multi-line, bolded, or inline-glued fields from [GROUPAI_HANDOFF]."""
    if not block:
        return {}
    stripped_body = re.sub(r"^\[\s*GROUPAI_HANDOFF\s*\]\s*", "", block.strip(), flags=re.IGNORECASE)
    # Only apply aggressive inline-key splitting when the DOM glued keys onto one line
    # (avoids splitting normal prose like `handoff: 请检查 queue: 字段`).
    line_start_keys = sum(1 for ln in stripped_body.splitlines() if HANDOFF_LINE_KEY_RE.match(ln))
    if line_start_keys < 2:
        normalized = HANDOFF_INLINE_KEY_RE.sub(lambda m: f"\n{m.group(1).lower()}: ", stripped_body)
    else:
        normalized = stripped_body

    buckets = {}
    current_key = None
    for raw_line in normalized.splitlines():
        stripped = raw_line.strip()
        if (not stripped or stripped == "[GROUPAI_HANDOFF]" or stripped.startswith("```")
                or re.match(r"^\[\s*/\s*GROUPAI_HANDOFF\s*\]$", stripped, re.IGNORECASE)):
            continue
        m = re.match(r"^\s*(?:[-*•]\s*)?\*{0,2}(\w+)\*{0,2}\s*[:：]\s*(.*)$", raw_line)
        if m and m.group(1).lower() in HANDOFF_FIELDS:
            current_key = m.group(1).lower()
            val = m.group(2).strip()
            buckets[current_key] = [val] if val else []
        elif current_key is not None:
            # 单行字段（如 shared_snapshot: NONE）拿到值后不再吞入后续无关页面尾部行
            if current_key in SINGLE_LINE_HANDOFF_FIELDS and buckets.get(current_key):
                continue
            buckets[current_key].append(stripped)
    fields = {}
    for k, lines in buckets.items():
        joined = "\n".join(lines).strip()
        if joined:
            fields[k] = joined
    return fields


def identity_of(role, bot_list):
    if len(bot_list) == 1:
        return "LAST"
    if role == bot_list[0]:
        return "FIRST"
    if role == bot_list[-1]:
        return "LAST"
    return "MIDDLE"


LIST_HANDOFF_FIELDS = frozenset({"prev_turns", "prompt_parts"})


def _format_list_field(val):
    raw_lines = [ln.strip() for ln in str(val).splitlines() if ln.strip()]
    if not raw_lines:
        return []
    if len(raw_lines) == 1 and raw_lines[0].upper() == "NONE":
        return ["NONE"]
    out = []
    for ln in raw_lines:
        if re.match(r"^[-*•]\s+", ln):
            out.append("- " + re.sub(r"^[-*•]\s+", "", ln))
        else:
            out.append(f"- {ln}")
    return out


def _append_carried_lines(lines, carried):
    if not carried:
        return
    ordered_keys = (
        "task_plan", "prev_turns", "handoff", "prompt_parts", "shared_snapshot"
    )
    present = [(k, carried[k]) for k in ordered_keys if carried.get(k)]
    if present:
        present_keys = {k for k, _ in present}
        if "shared_snapshot" not in present_keys:
            present.append(("shared_snapshot", "NONE"))
        for idx, (k, val) in enumerate(present):
            if k in LIST_HANDOFF_FIELDS:
                items = _format_list_field(val)
                if len(items) == 1 and items[0] == "NONE":
                    lines.append(f"{k}: NONE")
                elif items:
                    lines.append(f"{k}:")
                    lines.extend(items)
                    if idx + 1 < len(present):
                        lines.append("")
            elif "\n" in val:
                lines.append(f"{k}:\n{val}")
                if k == "handoff" and idx + 1 < len(present) and present[idx + 1][0] == "prompt_parts":
                    lines.append("")
            else:
                lines.append(f"{k}: {val}")
                if k == "handoff" and idx + 1 < len(present) and present[idx + 1][0] == "prompt_parts":
                    lines.append("")
    elif carried.get("_raw_handoff"):
        lines.append(carried["_raw_handoff"])


def prompt_for(role, user_text, bot_list, previous, carried, note=""):
    idx = bot_list.index(role)
    queue_after = bot_list[idx + 1:]
    identity = identity_of(role, bot_list)
    ident_label = f"{identity}/image_owner" if identity == "LAST" else identity
    queue_str = f"[{', '.join(queue_after)}]" if queue_after else "NONE"
    lines = [
        "[多人群聊] 形态A（支持媒体）",
        f"participants: [{', '.join(bot_list)}]",
        f"role: {role} ({ident_label})",
        f"queue: {queue_str}",
        f"user_msg: {user_text}",
    ]
    _append_carried_lines(lines, carried)
    if note:
        lines.append(note)
    lines.append("")
    lines.append("按 groupai skill 执行")
    if queue_after:
        next_queue = f"[{', '.join(queue_after[1:])}]" if len(queue_after) > 1 else "NONE"
        lines.append(
            f"回复末尾按 §3.2 附 [GROUPAI_HANDOFF]（queue 填 {next_queue}）"
        )
    return "\n".join(lines)


def takeover_last_prompt(role, user_text, bot_list, failed_role, previous, carried):
    lines = [
        "[多人群聊] 形态A（末位接管）",
        f"participants: [{', '.join(bot_list)}]",
        f"role: {role} (临时接管 LAST/image_owner)",
        "queue: NONE",
        f"user_msg: {user_text}",
    ]
    _append_carried_lines(lines, carried)
    lines.append("")
    lines.append(
        f"故障通知：{failed_role} 未响应已跳过，由你按 groupai skill §4.3/§5 完成末位收口与生图"
        "（缺失片段不编造，勿重复已发正文）。"
    )
    return "\n".join(lines)


def single_prompt(role, user_text):
    return (
        "[多人群聊] 单聊\n"
        f"role: {role} (本轮仅你一人，按单聊规则直接回复)\n"
        f"user_msg: {user_text}"
    )


def parallel_prompt(role, user_text):
    return (
        "[多人群聊] 并行豁免\n"
        f"role: {role} (全员退出串行接力，各自独立执行，不共享 image_owner)\n"
        f"user_msg: {user_text}"
    )


def _reply_failure_reason(reply):
    if reply is None:
        return "超时未回复"
    if reply.get("error"):
        return f"执行出错（{reply['error']}）"
    return ""


def orchestrate(user_text, group_id="default"):
    gid = str(group_id or "default").strip() or "default"
    text = user_text.strip()
    if not text:
        return
    turn_cancel_gen = ROOM.current_cancel_gen(group_id=gid)
    ROOM.emit(CONFIG["user"], text, group_id=gid)
    mentioned, cleaned = parse_mentions(text)

    role_to_session = {}
    if ACCOUNTS is not None:
        members = ACCOUNTS.get_group_members_runtime(gid)
        if members is None:
            ROOM.emit("系统", "当前群聊不存在或已被删除，请重新选择群聊。", group_id=gid)
            return
        pool_snap = ACCOUNTS.snapshot()
        if not members and gid == "default" and not pool_snap.get("accounts") and ROOM.online_roles():
            # Pure mock/external worker mode with no AccountManager accounts configured
            online_now = ROOM.online_roles()
            group_role_lookup = {r.lower(): r for r in online_now}
        elif not members:
            ROOM.emit("系统", "当前群聊尚未添加任何账号会话，请点击上方「管理成员」从号池添加账号的会话。", group_id=gid)
            return
        else:
            for m in members:
                role_to_session[m["role"]] = m["session_id"]
            online_now = [m["role"] for m in members if m["online"]]
            group_role_lookup = {m["role"].lower(): m["role"] for m in members}
    else:
        online_now = ROOM.online_roles()
        group_role_lookup = {r.lower(): r for r in online_now}

    online_set = set(online_now)

    if mentioned:
        # Canonicalize mentions against this group's member list first
        norm_mentioned = []
        seen_m = set()
        for r in mentioned:
            canon = group_role_lookup.get(r.lower(), r)
            if canon.lower() not in seen_m:
                seen_m.add(canon.lower())
                norm_mentioned.append(canon)
        not_in_group = [r for r in norm_mentioned if ACCOUNTS is not None and role_to_session and r not in role_to_session]
        offline = [r for r in norm_mentioned if r not in online_set and r not in not_in_group]
        targets = [r for r in norm_mentioned if r in online_set]
        if not_in_group:
            ROOM.emit("系统", f"以下成员未加入当前群聊，已跳过：{', '.join(not_in_group)}", group_id=gid)
        if offline:
            ROOM.emit("系统", f"以下成员当前离线（无头托管未启动或已断开），已跳过：{', '.join(offline)}", group_id=gid)
        if not targets:
            ROOM.emit("系统", "没有在线的目标 Agent：请确认账号已在号池在线且已加入当前群聊，或检查 @ 角色名拼写。", group_id=gid)
            return
    else:
        targets = online_now
        if not targets:
            ROOM.emit("系统", "当前群聊没有在线的 Agent：请先在「号池」确认账号在线，或在群聊中添加成员。", group_id=gid)
            return

    def _base_meta(role, extra):
        m = {"role": role, "group_id": gid, **extra}
        sid = role_to_session.get(role)
        if sid:
            m["session_id"] = sid
        return m

    if PARALLEL_RE.search(text):
        ROOM.emit("系统", f"并行豁免：{', '.join(targets)} 各自独立执行。", group_id=gid)
        cancelled_flag = [False]

        def run(role):
            if ROOM.is_cancelled(turn_cancel_gen, group_id=gid):
                cancelled_flag[0] = True
                return
            reply = ROOM.ask(role, parallel_prompt(role, cleaned),
                             _base_meta(role, {"bot_list": targets,
                                               "initiator": targets[0], "parallel": True}),
                             expected_cancel_gen=turn_cancel_gen)
            if (reply and reply.get("cancelled")) or ROOM.is_cancelled(turn_cancel_gen, group_id=gid):
                cancelled_flag[0] = True
                return
            err = _reply_failure_reason(reply)
            if err:
                ROOM.emit("系统", f"{role} {err}。", group_id=gid)
            else:
                ROOM.emit(role, split_handoff(reply["text"])[0],
                          reply["media"], group_id=gid)

        threads = [threading.Thread(target=run, args=(r,), daemon=True)
                   for r in targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if cancelled_flag[0]:
            ROOM.emit("系统", "已手动中断本轮任务。", group_id=gid)
        return

    if len(targets) == 1:
        if ROOM.is_cancelled(turn_cancel_gen, group_id=gid):
            ROOM.emit("系统", "已手动中断本轮任务。", group_id=gid)
            return
        role = targets[0]
        reply = ROOM.ask(role, single_prompt(role, cleaned),
                         _base_meta(role, {"bot_list": targets,
                                           "initiator": role, "is_initiator": True,
                                           "identity": "LAST", "queue": []}),
                         expected_cancel_gen=turn_cancel_gen)
        if (reply and reply.get("cancelled")) or ROOM.is_cancelled(turn_cancel_gen, group_id=gid):
            ROOM.emit("系统", "已手动中断本轮任务。", group_id=gid)
            return
        err = _reply_failure_reason(reply)
        if err:
            ROOM.emit("系统", f"{role} {err}（请检查旁路会话登录状态或选择器设置）。", group_id=gid)
        else:
            ROOM.emit(role, split_handoff(reply["text"])[0], reply["media"], group_id=gid)
        return

    bot_list = list(targets)
    random.shuffle(bot_list)          # random order; [0] is the initiator
    active_list = list(bot_list)
    initiator = active_list[0]
    ROOM.emit("系统", f"本次 Agent 列表：{', '.join(active_list)}；"
                      f"任务发起人：{initiator}", group_id=gid)
    previous, carried, remaining = [], {}, list(active_list)
    fault_note = ""

    while remaining:
        if ROOM.is_cancelled(turn_cancel_gen, group_id=gid):
            ROOM.emit("系统", "已手动中断本轮任务。", group_id=gid)
            return
        role = remaining[0]
        initiator = active_list[0]
        ident = identity_of(role, active_list)
        meta = _base_meta(role, {
            "bot_list": list(active_list),
            "initiator": initiator,
            "is_initiator": role == initiator,
            "identity": ident,
            "queue": remaining[1:],
        })
        ROOM.emit("系统", f"等待 {role} 回复…", group_id=gid)
        reply = ROOM.ask(
            role,
            prompt_for(role, cleaned, active_list, previous, carried, fault_note),
            meta,
            expected_cancel_gen=turn_cancel_gen,
        )
        if (reply and reply.get("cancelled")) or ROOM.is_cancelled(turn_cancel_gen, group_id=gid):
            ROOM.emit("系统", "已手动中断本轮任务。", group_id=gid)
            return
        fault_note = ""
        remaining.pop(0)
        err = _reply_failure_reason(reply)
        if err:
            was_last = (role == active_list[-1])
            ROOM.emit("系统", f"{role} {err}，已跳过。", group_id=gid)
            if role in active_list:
                active_list.remove(role)
            if remaining:
                next_role = remaining[0]
                next_ident = identity_of(next_role, active_list)
                next_queue = f"[{', '.join(remaining[1:])}]" if len(remaining) > 1 else "NONE"
                fault_note = (
                    f"故障通知：{role} 未响应已跳过，更新后 participants 为 "
                    f"[{', '.join(active_list)}]，queue 为 {next_queue}，"
                    f"你现在的身份是 {next_ident}；缺失的 prompt_parts 不得编造。"
                )
            elif was_last and previous:
                online_now_set = set(ROOM.online_roles())
                fallback_role = next(
                    (r for r, _, _ in reversed(previous) if r in online_now_set), ""
                )
                if fallback_role:
                    if ROOM.is_cancelled(turn_cancel_gen, group_id=gid):
                        ROOM.emit("系统", "已手动中断本轮任务。", group_id=gid)
                        return
                    ROOM.emit("系统", f"末位成员 {role} 未响应，通知 {fallback_role} 接管 LAST / image_owner 收口…", group_id=gid)
                    tk_meta = _base_meta(fallback_role, {
                        "bot_list": list(active_list),
                        "initiator": active_list[0],
                        "is_initiator": fallback_role == active_list[0],
                        "identity": "LAST",
                        "queue": [],
                        "takeover_last": True,
                    })
                    tk_reply = ROOM.ask(
                        fallback_role,
                        takeover_last_prompt(
                            fallback_role, cleaned, active_list, role, previous, carried
                        ),
                        tk_meta,
                        expected_cancel_gen=turn_cancel_gen,
                    )
                    if (tk_reply and tk_reply.get("cancelled")) or ROOM.is_cancelled(turn_cancel_gen, group_id=gid):
                        ROOM.emit("系统", "已手动中断本轮任务。", group_id=gid)
                        return
                    tk_err = _reply_failure_reason(tk_reply)
                    if tk_err:
                        ROOM.emit("系统", f"{fallback_role} 接管 LAST 失败（{tk_err}），本轮无成员接管生图。", group_id=gid)
                    else:
                        visible, _ = split_handoff(tk_reply["text"])
                        ROOM.emit(fallback_role, visible, tk_reply["media"], group_id=gid)
                else:
                    ROOM.emit("系统", f"末位成员 {role} 未响应且无在线成员可接管，本轮无成员接管生图。", group_id=gid)
            elif was_last:
                ROOM.emit("系统", "末位成员未响应，本轮无成员接管生图。", group_id=gid)
            continue

        visible, handoff = split_handoff(reply["text"])
        ROOM.emit(role, visible, reply["media"], group_id=gid)
        previous.append((role, visible, handoff))
        fields = parse_handoff(handoff)
        with ROOM.lock:
            ROOM.last_handoff_debug[role] = {
                "raw_len": len(handoff),
                "parsed_keys": sorted(fields.keys()),
                "preview": handoff[:240],
            }
        updated_any = False
        for k in ("task_plan", "prev_turns", "handoff", "prompt_parts",
                  "shared_snapshot"):
            if fields.get(k):
                carried[k] = fields[k]
                updated_any = True
        if updated_any:
            carried.pop("_raw_handoff", None)
        elif handoff:
            # Never silently drop a non-empty [GROUPAI_HANDOFF] block even if keys weren't parsed
            carried["_raw_handoff"] = handoff


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _origin(self):
        return (self.headers.get("Origin") or "").strip()

    def _check_origin(self):
        origin = self._origin()
        if not origin:
            return True
        if ALLOWED_ORIGIN_RE.match(origin):
            return True
        self._json({"error": "origin not allowed"}, 403, allow_origin="")
        return False

    def _cors(self, allow_origin=None):
        origin = self._origin() if allow_origin is None else allow_origin
        if origin and ALLOWED_ORIGIN_RE.match(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, obj, code=200, allow_origin=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self._cors(allow_origin=allow_origin)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        if not self._check_origin():
            return
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if not self._check_origin():
            return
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
            lite = (qs.get("lite") or [""])[0] in ("1", "true")
            req_gid = (qs.get("group_id") or [""])[0].strip() or "default"
            with ROOM.lock:
                online = ROOM._online_snapshot_locked()
                status = dict(ROOM.status)
                versions = dict(ROOM.versions)
                media_debug = dict(ROOM.last_media_debug)
                handoff_debug = dict(ROOM.last_handoff_debug)
                colors = dict(ROOM.ui_colors)
                liveness = {
                    lv["role"]: {
                        "state": lv["state"],
                        "generating": lv["generating"],
                        "chars": lv["chars"],
                        "media_count": lv["media_count"],
                        "group_id": lv.get("group_id", "default"),
                        "idle_heartbeat_s": round(max(0.0, time.time() - lv["last_heartbeat"]), 1),
                        "idle_progress_s": round(max(0.0, time.time() - lv["last_progress"]), 1),
                    }
                    for lv in ROOM.task_liveness.values()
                }
                timeline = None if lite else list(ROOM.timelines.get(req_gid, []))
                timelines = None if lite else {k: list(v) for k, v in ROOM.timelines.items()}
            acc_snap = ACCOUNTS.snapshot() if ACCOUNTS is not None else {"accounts": [], "groups": [], "login": {"active": False}}
            payload = {"online": online, "status": status, "versions": versions,
                       "media_debug": media_debug, "handoff_debug": handoff_debug,
                       "colors": colors, "liveness": liveness, "bots": sorted(online),
                       "accounts": acc_snap, "groups": acc_snap.get("groups", [])}
            if timeline is not None:
                payload["timeline"] = timeline
                payload["timelines"] = timelines
            self._json(payload)
        elif u.path == "/accounts":
            snap = ACCOUNTS.snapshot() if ACCOUNTS is not None else {"accounts": [], "groups": [], "login": {"active": False}}
            self._json(snap)
        elif u.path == "/groups":
            groups = ACCOUNTS.list_groups() if ACCOUNTS is not None else []
            self._json({"groups": groups})
        elif u.path.startswith("/media/"):
            name = os.path.basename(u.path)
            fpath = os.path.join(MEDIA_DIR, name)
            if not name or not os.path.isfile(fpath):
                return self._json({"error": "not found"}, 404)
            ext = pathlib.Path(name).suffix.lower()
            is_safe_inline = ext in SAFE_MEDIA_EXT_MIME
            mime = SAFE_MEDIA_EXT_MIME[ext] if is_safe_inline else "application/octet-stream"
            total = os.path.getsize(fpath)
            range_hdr = (self.headers.get("Range") or "").strip()
            start, end, status = 0, total - 1, 200
            if range_hdr and total > 0:
                m = re.match(r"^bytes=(\d*)-(\d*)$", range_hdr)
                if not m or (not m.group(1) and not m.group(2)):
                    self.send_response(416)
                    self._cors()
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not m.group(1):
                    suffix = int(m.group(2))
                    start = max(0, total - suffix)
                    end = total - 1
                else:
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else total - 1
                if start >= total or end < start:
                    self.send_response(416)
                    self._cors()
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, total - 1)
                status = 206
            length = max(0, end - start + 1) if total > 0 else 0
            with open(fpath, "rb") as f:
                if start > 0:
                    f.seek(start)
                raw = f.read(length) if length > 0 else b""
            try:
                self.send_response(status)
                self._cors()
                self.send_header("Content-Type", mime)
                self.send_header("X-Content-Type-Options", "nosniff")
                if not is_safe_inline:
                    safe_dl_name = re.sub(r'[^A-Za-z0-9._-]', "_", name)
                    self.send_header("Content-Disposition", f'attachment; filename="{safe_dl_name}"')
                self.send_header("Accept-Ranges", "bytes")
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
        elif u.path == "/heartbeat":
            role = (qs.get("role") or [""])[0].strip()
            ver = (qs.get("ver") or [""])[0].strip()
            if not role:
                return self._json({"error": "role required"}, 400)
            ROOM.register(role, version=ver)
            self._json({"ok": True})
        elif u.path in ("/offline", "/next-task"):
            return self._json({"error": "method not allowed; use POST"}, 405)
        elif u.path == "/task-stream":
            role = (qs.get("role") or [""])[0].strip()
            client_id = (qs.get("client_id") or [""])[0].strip()
            ver = (qs.get("ver") or [""])[0].strip()
            if not role:
                return self._json({"error": "role required"}, 400)
            q, role = ROOM.subscribe_tasks(role, client_id=client_id, version=ver)
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                self.wfile.write(b"event: ready\ndata: {}\n\n")
                self.wfile.flush()
                while True:
                    try:
                        ev_name, ev_data = q.get(timeout=1)
                        ROOM.register(role)
                        self.wfile.write(
                            f"event: {ev_name}\ndata: {json.dumps(ev_data, ensure_ascii=False)}\n\n".encode()
                        )
                    except queue.Empty:
                        ROOM.register(role)
                        self.wfile.write(b"event: tick\ndata: {}\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                ROOM.unsubscribe_tasks(role, q, client_id=client_id)
        elif u.path == "/events":
            q = queue.Queue()
            with ROOM.lock:
                ROOM.subscribers.append(q)
                backlog = []
                for gid, evs in ROOM.timelines.items():
                    for ev in evs:
                        backlog.append(ev)
                backlog.sort(key=lambda e: (e.get("ts") or 0))
                cur_status = dict(ROOM.status)
                cur_online = ROOM._online_snapshot_locked()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                for ev in backlog:
                    self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                self.wfile.write(f"event: status\ndata: {json.dumps(cur_status, ensure_ascii=False)}\n\n".encode())
                self.wfile.write(f"event: online\ndata: {json.dumps(cur_online, ensure_ascii=False)}\n\n".encode())
                if ACCOUNTS is not None:
                    self.wfile.write(
                        f"event: accounts\ndata: {json.dumps(ACCOUNTS.snapshot(), ensure_ascii=False)}\n\n".encode()
                    )
                self.wfile.flush()
                while True:
                    try:
                        kind, payload = q.get(timeout=15)
                        if kind == "status":
                            self.wfile.write(f"event: status\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
                        elif kind == "online":
                            self.wfile.write(f"event: online\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
                        elif kind == "accounts":
                            self.wfile.write(f"event: accounts\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
                        elif kind == "reset":
                            self.wfile.write(f"event: reset\ndata: {json.dumps(payload or {}, ensure_ascii=False)}\n\n".encode())
                        else:
                            self.wfile.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                with ROOM.lock:
                    if q in ROOM.subscribers:
                        ROOM.subscribers.remove(q)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._check_origin():
            return
        u = urlparse(self.path)
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            length = int(raw_len)
        except ValueError:
            return self._json({"error": "invalid content-length"}, 400)
        if length < 0:
            return self._json({"error": "invalid content-length"}, 400)
        if length > MAX_POST_BODY:
            return self._json({"error": "payload too large"}, 413)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "bad json"}, 400)
        if not isinstance(data, dict):
            return self._json({"error": "json object required"}, 400)
        if u.path == "/message":
            gid = str(data.get("group_id", "") or "default").strip() or "default"
            ROOM.submit(str(data.get("text", "")), group_id=gid)
            self._json({"ok": True})
        elif u.path == "/next-task":
            qs = parse_qs(u.query)
            role = str(data.get("role", "") or (qs.get("role") or [""])[0]).strip()
            client_id = str(data.get("client_id", "") or (qs.get("client_id") or [""])[0]).strip()
            ver = str(data.get("ver", "") or (qs.get("ver") or [""])[0]).strip()
            if not role:
                return self._json({"error": "role required"}, 400)
            self._json({"task": ROOM.next_task(role, client_id=client_id, version=ver)})
        elif u.path == "/reply":
            ok = ROOM.deliver_reply(str(data.get("task_id", "")),
                                    str(data.get("text", "")),
                                    data.get("media") or [],
                                    error=data.get("error"))
            if ok and data.get("role") and data.get("media_debug"):
                with ROOM.lock:
                    ROOM.last_media_debug[ROOM.canonical(str(data["role"]))] = data["media_debug"]
            self._json({"ok": ok})
        elif u.path == "/status":
            role = str(data.get("role", "")).strip()
            if not role:
                return self._json({"error": "role required"}, 400)
            detail = str(data.get("detail", "")).strip()
            task_id = str(data.get("task_id", "")).strip()
            state = str(data.get("state", "")).strip()
            generating = data.get("generating") if "generating" in data else None
            chars = data.get("chars") if "chars" in data else None
            media_count = data.get("media_count") if "media_count" in data else None
            canon = ROOM.canonical(role)
            with ROOM.lock:
                has_active = canon in ROOM.in_flight or bool(ROOM.pending.get(canon))
            # 仅当该角色仍有在途任务时才接受非空进度与活跃心跳上报，防止中断/完成后延迟请求复活计时器
            if not detail or has_active:
                if has_active:
                    ROOM.touch_liveness(
                        canon,
                        task_id=task_id,
                        state=state,
                        generating=generating,
                        chars=chars,
                        media_count=media_count,
                    )
                ROOM.set_status(canon, detail)
            self._json({"ok": True})
        elif u.path == "/offline":
            qs = parse_qs(u.query)
            role = str(data.get("role", "") or (qs.get("role") or [""])[0]).strip()
            client_id = str(data.get("client_id", "") or (qs.get("client_id") or [""])[0]).strip()
            if role:
                ROOM.mark_offline(role, client_id=client_id)
            self._json({"ok": True})
        elif u.path == "/reset":
            gid = str(data.get("group_id", "") or "").strip() or None
            ROOM.clear_history(clear_media=bool(data.get("clear_media", True)), group_id=gid)
            self._json({"ok": True})
        elif u.path == "/cancel":
            gid = str(data.get("group_id", "") or "").strip()
            cancelled = ROOM.cancel_group(gid) if gid else ROOM.cancel_all()
            self._json({"ok": True, "cancelled": cancelled})
        elif u.path == "/colors":
            ROOM.set_colors(data.get("colors"))
            self._json({"ok": True, "colors": dict(ROOM.ui_colors)})
        elif u.path == "/accounts/login":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.start_login(role_hint=str(data.get("role_hint", "")))
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/accounts/login/cancel":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            self._json({"ok": True, "cancelled": ACCOUNTS.cancel_login()})
        elif u.path == "/accounts/relogin":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            aid = str(data.get("account_id", "")).strip()
            if not aid:
                return self._json({"ok": False, "error": "account_id required"}, 400)
            res = ACCOUNTS.start_login(account_id=aid)
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/accounts/session":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.select_session(
                str(data.get("account_id", "")).strip(),
                str(data.get("session_id", "")).strip(),
                title=str(data.get("title", "")),
            )
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/accounts/create-session":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.create_session(
                str(data.get("account_id", "")).strip(),
                title=str(data.get("title", "")),
            )
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/accounts/toggle":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.set_active(
                str(data.get("account_id", "")).strip(),
                bool(data.get("active", True)),
            )
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/accounts/rename":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.rename_role(
                str(data.get("account_id", "")).strip(),
                str(data.get("role", "")).strip(),
            )
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/accounts/refresh":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.refresh_sessions(str(data.get("account_id", "")).strip())
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/accounts/remove":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.remove_account(
                str(data.get("account_id", "")).strip(),
                delete_profile=bool(data.get("delete_profile", False)),
            )
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/groups/create":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.create_group(name=str(data.get("name", "")))
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/groups/rename":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.rename_group(
                str(data.get("group_id", "")).strip(),
                str(data.get("name", "")).strip(),
            )
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/groups/delete":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.delete_group(str(data.get("group_id", "")).strip())
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/groups/members/add":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.add_group_member(
                str(data.get("group_id", "")).strip(),
                str(data.get("account_id", "")).strip(),
                session_id=str(data.get("session_id", "")).strip(),
                title=str(data.get("title", "")),
            )
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/groups/members/update":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.update_group_member(
                str(data.get("group_id", "")).strip(),
                str(data.get("account_id", "")).strip(),
                str(data.get("session_id", "")).strip(),
                title=str(data.get("title", "")),
            )
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/groups/members/remove":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.remove_group_member(
                str(data.get("group_id", "")).strip(),
                str(data.get("account_id", "")).strip(),
            )
            self._json(res, 200 if res.get("ok") else 400)
        else:
            self._json({"error": "not found"}, 404)


def run_chat_window(port):
    """独立聊天窗口（tkinter，零依赖）：时间线 + 可点击在线 Agent + 输入框。"""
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
    bots_frame = tk.Frame(top, bg="#2b2118")
    bots_frame.pack(side="left", padx=6, fill="x", expand=True)
    view = scrolledtext.ScrolledText(root, wrap="word", state="disabled",
                                     bg="#171310", fg="#eee", borderwidth=0,
                                     font=("Microsoft YaHei UI", 10))
    view.pack(fill="both", expand=True, padx=10, pady=8)
    view.tag_configure("who_user", foreground="#7cb3ff", font=("Microsoft YaHei UI", 9, "bold"))
    view.tag_configure("who_agent", foreground="#f0a870", font=("Microsoft YaHei UI", 9, "bold"))
    view.tag_configure("sys", foreground="#888", font=("Microsoft YaHei UI", 9))
    view.tag_configure("body", foreground="#eee", font=("Microsoft YaHei UI", 10))
    view.tag_configure("media", foreground="#7cd4a0", font=("Microsoft YaHei UI", 9))
    bar = tk.Frame(root, bg="#171310")
    bar.pack(fill="x", padx=10, pady=8)
    entry = tk.Text(bar, height=3, bg="#2a2a2a", fg="#eee",
                    insertbackground="#eee", font=("Microsoft YaHei UI", 10))
    entry.pack(side="left", fill="x", expand=True)

    seen = set()
    last_online_sig = None

    def insert_mention(name):
        cur = entry.get("1.0", "end").strip()
        prefix = (cur + " ") if cur else ""
        entry.delete("1.0", "end")
        entry.insert("1.0", f"{prefix}@{name} ")
        entry.focus_set()

    def render_chips(online):
        nonlocal last_online_sig
        sig = tuple(sorted(online.items()))
        if sig == last_online_sig:
            return
        last_online_sig = sig
        for child in bots_frame.winfo_children():
            child.destroy()
        for name, on in sorted(online.items()):
            tk.Button(
                bots_frame,
                text=("● " if on else "○ ") + "@" + name,
                command=lambda n=name: insert_mention(n),
                bg="#3a2c20" if on else "#25201c",
                fg="#fff" if on else "#888",
                relief="flat",
                padx=8,
                pady=2,
            ).pack(side="left", padx=3)

    def show(ev):
        if ev["id"] in seen:
            return
        seen.add(ev["id"])
        view.configure(state="normal")
        kind = ev.get("kind", "agent")
        if kind == "system":
            view.insert("end", f"[系统] {ev['text']}\n\n", "sys")
        else:
            tag = "who_user" if kind == "user" else "who_agent"
            view.insert("end", f"{ev['who']}\n", tag)
            view.insert("end", f"{ev['text']}\n", "body")
            for m in ev.get("media") or []:
                view.insert("end", f"[媒体] http://127.0.0.1:{port}{m['url']}\n", "media")
            view.insert("end", "\n")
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
            render_chips(state.get("online", {}))
        except Exception:
            pass
        root.after(800, poll)

    def send(event=None):
        if event and (event.state & 0x0001):  # Shift+Enter inserts newline
            return None
        text = entry.get("1.0", "end").strip()
        if not text:
            return "break"
        entry.delete("1.0", "end")
        ROOM.submit(text)
        return "break"

    tk.Button(bar, text="发送", command=send, bg="#b03030", fg="#fff",
              borderwidth=0, padx=18).pack(side="right", padx=(8, 0))
    entry.bind("<Return>", send)
    entry.focus_set()
    # 防止从隐藏控制台/后台任务启动时首个窗口继承 Windows SW_HIDE 标志
    root.withdraw()
    root.update_idletasks()
    root.deiconify()
    root.lift()
    poll()
    root.mainloop()


def find_app_browser():
    """Locate Edge (preferred on Windows so it stays isolated from Muse Chrome profiles) or Chrome."""
    candidates = []
    if os.name == "nt":
        for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData"):
            base = os.environ.get(env_key)
            if not base:
                continue
            candidates.append(os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"))
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
            base = os.environ.get(env_key)
            if not base:
                continue
            candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    else:
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        for mac_path in (
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ):
            candidates.append(mac_path)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def launch_app_window(port):
    """Open chat.html in a clean standalone desktop app window (no address bar, no browser tabs)."""
    browser = find_app_browser()
    if not browser:
        return None
    profile_dir = os.path.join(tempfile.gettempdir(), f"muse-group-chat-ui-{port}")
    os.makedirs(profile_dir, exist_ok=True)
    cmd = [
        browser,
        f"--app=http://127.0.0.1:{port}/",
        "--window-size=1140,780",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    return subprocess.Popen(cmd)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--user", default="用户",
                    help="发起用户称呼（时间线显示名）")
    ap.add_argument("--no-window", action="store_true",
                    help="不打开独立聊天窗口（只跑中继服务）")
    ap.add_argument("--window", choices=("app", "tk"), default="app",
                    help="独立窗口模式：app（Edge/Chrome 无地址栏独立应用窗口，默认）或 tk（Tkinter 兜底）")
    ap.add_argument("--history", default=DEFAULT_HISTORY_PATH,
                    help="历史记录持久化文件路径（默认 ../history.json）")
    ap.add_argument("--media-dir", default="",
                    help="媒体缓存目录路径（默认 ../media）")
    ap.add_argument("--accounts", default="",
                    help="Muse 账号配置文件路径（默认 ../headless/accounts.json）")
    ap.add_argument("--browser", default="auto",
                    help="本机 Chrome/Edge 浏览器偏好（auto / chrome / edge / 可执行路径）")
    ap.add_argument("--headed", action="store_true",
                    help="调试模式：托管浏览器窗口可见（默认 --headless=new 后台无头）")
    ap.add_argument("--no-accounts", action="store_true",
                    help="禁用内置 Muse 账号与无头托管（仅运行纯中继）")
    ap.add_argument("--no-autostart", action="store_true",
                    help="加载账号配置但不自动拉起后台无头浏览器（测试用）")
    ap.add_argument("--no-history", action="store_true",
                    help="不读写历史记录文件（测试用）")
    ap.add_argument("--stall-timeout", type=int, default=STALL_TIMEOUT,
                    help=f"客户端无心跳失联判定阈值秒数（默认 {STALL_TIMEOUT}）")
    ap.add_argument("--claim-timeout", type=int, default=CLAIM_TIMEOUT,
                    help=f"等待客户端接单超时秒数（默认 {CLAIM_TIMEOUT}）")
    args = ap.parse_args()
    global MEDIA_DIR, ACCOUNTS
    if args.media_dir:
        MEDIA_DIR = args.media_dir
    CONFIG["user"] = args.user
    CONFIG["stall_timeout"] = max(2, args.stall_timeout)
    CONFIG["claim_timeout"] = max(2, args.claim_timeout)
    if not args.no_history:
        ROOM.configure_history(args.history)
    if not args.no_accounts:
        headless_dir = str(pathlib.Path(__file__).resolve().parent.parent / "headless")
        import sys
        if headless_dir not in sys.path:
            sys.path.insert(0, headless_dir)
        from manager import AccountManager
        ACCOUNTS = AccountManager(
            ROOM,
            config_path=args.accounts or None,
            headless=(not args.headed),
            browser_pref=args.browser,
        )
        if not args.no_autostart:
            ACCOUNTS.start_all()
    ROOM.start_worker()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.daemon_threads = True
    print(f"多人群聊中继已启动: http://127.0.0.1:{args.port}")
    if ACCOUNTS is not None:
        print("内置 Muse 无头 RPC 托管已启用（可在聊天窗口点击「+ 登录账号」添加或管理会话）。")
    try:
        if args.no_window:
            server.serve_forever()
            return
        threading.Thread(target=server.serve_forever, daemon=True).start()
        if args.window == "app":
            try:
                proc = launch_app_window(args.port)
                if proc is not None:
                    proc.wait()
                    return
            except Exception as exc:
                print(f"App 独立窗口启动失败（{exc}），尝试回退 Tkinter 窗口…")
        try:
            run_chat_window(args.port)
        except Exception as exc:  # 无图形环境时退回纯服务
            print(f"聊天窗口打开失败（{exc}），中继继续运行，"
                  f"聊天页面 http://127.0.0.1:{args.port}/")
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if ACCOUNTS is not None:
            ACCOUNTS.stop_all()
        try:
            server.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
