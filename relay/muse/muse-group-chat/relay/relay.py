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

try:
    from .collab import (
        CollabStore,
        extract_node_output,
        format_kv_fields_block,
        merge_upstream_kv_fields,
        parse_generic_kv,
        render_collab_prompt,
    )
except ImportError:
    from collab import (
        CollabStore,
        extract_node_output,
        format_kv_fields_block,
        merge_upstream_kv_fields,
        parse_generic_kv,
        render_collab_prompt,
    )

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
    "port": 8765,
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
        self.task_meta = {}                      # task_id -> {role, group_id, session_id, show_to_user, out_cfg, streamed_bubbles, streamed_media}
        self.in_flight = defaultdict(dict)       # role -> {task_id: {task_id, client_id, group_id, session_id}}
        self.session_cursors = {}                # "account_id:session_id" -> {seq, group_id, updated_at}
        self._seen_external_ids = defaultdict(list)  # "account_id:session_id" -> bounded list of seen message_ids
        self.online = {}                         # role -> last poll ts
        self.versions = {}                       # role -> runner version string
        self.known = {}                          # lower name -> canonical role
        self.task_status = {}                    # task_id -> {role, detail, started_at, ts, group_id}
        self.status = {}                         # materialized status snapshot for SSE / /state
        self.active_turns = {}                   # turn_id -> {turn_id, group_id, mode, is_serial, targets, target_keys, task_ids, cancel_event, silent_cancel}
        self.queued_requests = defaultdict(list) # group_id -> [{id, group_id, text, mode, targets, target_keys, blocked_by, created_at}]
        self.group_flows = {}                    # group_id -> live multi-agent serial collaboration flow dict
        self.last_media_debug = {}               # role -> last media capture debug info
        self.last_handoff_debug = {}             # role -> last handoff parse debug info
        self.ui_colors = {}                      # role -> hex color string (#rrggbb)
        self.approvals_by_account = {}           # account_id -> [approval_dict]
        self.task_streams = defaultdict(list)    # role -> [(queue.Queue, client_id)]
        self.cancel_gen = 0                      # global cancel gen (cancel_all)
        self.group_cancel_gen = defaultdict(int) # per-group cancel gen (cancel_group)
        self.history_path = None                 # optional JSON file for persistent timeline
        self._save_lock = threading.Lock()       # dedicated lock for disk persistence outside ROOM.lock

    @staticmethod
    def _push_sub(q, item):
        try:
            q.put_nowait(item)
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(item)
            except queue.Full:
                pass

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
            cursors = data.get("session_cursors") if isinstance(data, dict) else None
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
                if isinstance(cursors, dict):
                    loaded_cursors = {}
                    for k, v in cursors.items():
                        ks = str(k or "").strip()
                        if not ks or not isinstance(v, dict):
                            continue
                        try:
                            seq_val = int(v.get("seq") or 0)
                        except (TypeError, ValueError):
                            seq_val = 0
                        if seq_val > 0:
                            loaded_cursors[ks] = {
                                "seq": seq_val,
                                "group_id": str(v.get("group_id") or "").strip(),
                                "updated_at": int(v.get("updated_at") or 0),
                            }
                    self.session_cursors = loaded_cursors
        except Exception:
            pass

    def _write_history(self, timelines_snapshot=None, colors_snapshot=None):
        path = self.history_path
        if not path:
            return
        with self._save_lock:
            with self.lock:
                timelines_snapshot = {gid: list(evs) for gid, evs in self.timelines.items()}
                colors_snapshot = dict(self.ui_colors)
                cursors_snapshot = {k: dict(v) for k, v in self.session_cursors.items()}
            default_tl = list(timelines_snapshot.get("default", []))
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                parent = os.path.dirname(os.path.abspath(path))
                os.makedirs(parent, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "timeline": default_tl,
                            "timelines": timelines_snapshot,
                            "colors": colors_snapshot,
                            "session_cursors": cursors_snapshot,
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
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass

    def set_colors(self, colors):
        if not isinstance(colors, dict):
            return dict(self.ui_colors)
        cleaned = {
            str(k).strip(): str(v).strip()
            for k, v in colors.items()
            if str(k).strip() and isinstance(v, str) and re.match(r"^#[0-9a-fA-F]{6}$", v.strip())
        }
        with self.lock:
            self.ui_colors = cleaned
        self._write_history()
        return dict(cleaned)

    def _prune_unreferenced_media(self, force_names=None):
        if not os.path.isdir(MEDIA_DIR):
            return
        force_set = {os.path.basename(str(n)) for n in (force_names or []) if n}
        referenced = set()
        with self.lock:
            for evs in self.timelines.values():
                for ev in evs:
                    for m in ev.get("media") or []:
                        u = str((m or {}).get("url") or "")
                        if u.startswith("/media/"):
                            referenced.add(os.path.basename(u))
        now = time.time()
        for name in os.listdir(MEDIA_DIR):
            if name in referenced:
                continue
            fp = os.path.join(MEDIA_DIR, name)
            if os.path.isfile(fp):
                try:
                    # Skip freshly written in-flight media (< 60s old) from concurrent turns
                    # unless explicitly released by a user-initiated message deletion.
                    if name not in force_set and now - os.path.getmtime(fp) < 60:
                        continue
                    os.remove(fp)
                except Exception:
                    pass

    def delete_messages(self, message_ids, group_id=None, clear_media=True):
        if not isinstance(message_ids, list):
            return {"ok": False, "error": "ids 必须为数组"}
        id_set = {str(x).strip() for x in message_ids if x is not None and str(x).strip()}
        if not id_set:
            return {"ok": False, "error": "请选择要删除的消息"}
        gid = str(group_id or "").strip()
        deleted_ids = []
        deleted_by_group = {}
        removed_media = set()
        with self.lock:
            target_gids = [gid] if gid else list(self.timelines.keys())
            for g in target_gids:
                evs = self.timelines.get(g)
                if not evs:
                    continue
                kept = []
                g_del = []
                for ev in evs:
                    eid = str(ev.get("id") or "")
                    if eid and eid in id_set:
                        g_del.append(eid)
                        deleted_ids.append(eid)
                        for m in ev.get("media") or []:
                            u = str((m or {}).get("url") or "")
                            if u.startswith("/media/"):
                                removed_media.add(os.path.basename(u))
                    else:
                        kept.append(ev)
                if g_del:
                    self.timelines[g] = kept
                    deleted_by_group[g] = g_del
                    if g == "default":
                        self.timeline = self.timelines["default"]
            subs = list(self.subscribers)
        if deleted_ids:
            self._write_history()
            if clear_media:
                self._prune_unreferenced_media(force_names=removed_media)
            for q in subs:
                for g, g_del in deleted_by_group.items():
                    self._push_sub(q, ("messages_deleted", {"group_id": g, "ids": g_del}))
        return {
            "ok": True,
            "deleted_count": len(deleted_ids),
            "deleted_ids": deleted_ids,
        }

    def clear_history(self, clear_media=True, group_id=None):
        gid = str(group_id or "").strip()
        with self.lock:
            if gid:
                self.timelines[gid] = []
                self.group_flows.pop(gid, None)
                if gid == "default":
                    self.timeline = self.timelines["default"]
            else:
                for k in list(self.timelines.keys()):
                    self.timelines[k] = []
                self.timelines.setdefault("default", [])
                self.timeline = self.timelines["default"]
                self.group_flows.clear()
            flows_snap = self._flows_snapshot_locked()
            subs = list(self.subscribers)
        self._write_history()
        if clear_media:
            self._prune_unreferenced_media()
        for q in subs:
            self._push_sub(q, ("reset", {"group_id": gid}))
            self._push_sub(q, ("flow", flows_snap))

    @staticmethod
    def _cursor_key(account_id, session_id):
        aid = str(account_id or "").strip()
        sid = str(session_id or "").strip()
        return f"{aid}:{sid}" if (aid and sid) else ""

    def get_session_cursor(self, account_id, session_id):
        key = self._cursor_key(account_id, session_id)
        if not key:
            return 0
        with self.lock:
            rec = self.session_cursors.get(key)
            return int((rec or {}).get("seq") or 0)

    def advance_session_cursor(self, account_id, session_id, seq, group_id=""):
        key = self._cursor_key(account_id, session_id)
        try:
            seq_val = int(seq or 0)
        except (TypeError, ValueError):
            seq_val = 0
        if not key or seq_val <= 0:
            return False
        changed = False
        gid = str(group_id or "").strip()
        with self.lock:
            cur = self.session_cursors.get(key)
            cur_seq = int((cur or {}).get("seq") or 0)
            if seq_val > cur_seq or (cur and gid and cur.get("group_id") != gid):
                self.session_cursors[key] = {
                    "seq": max(cur_seq, seq_val),
                    "group_id": gid or (cur or {}).get("group_id", ""),
                    "updated_at": int(time.time()),
                }
                changed = True
        if changed:
            self._write_history()
        return changed

    def clear_session_cursor(self, account_id, session_id):
        key = self._cursor_key(account_id, session_id)
        if not key:
            return
        changed = False
        with self.lock:
            if key in self.session_cursors:
                self.session_cursors.pop(key, None)
                changed = True
            self._seen_external_ids.pop(key, None)
        if changed:
            self._write_history()

    def _record_seen_external_id_locked(self, key, source_id):
        sid = str(source_id or "").strip()
        if not key or not sid:
            return False
        lst = self._seen_external_ids[key]
        if sid in lst:
            return True
        lst.append(sid)
        if len(lst) > 500:
            del lst[: len(lst) - 400]
        return False

    def delete_group_history(self, group_id):
        gid = str(group_id or "").strip()
        if not gid:
            return
        with self.lock:
            self.timelines.pop(gid, None)
            self.group_flows.pop(gid, None)
            for k in [ck for ck, cv in self.session_cursors.items() if (cv or {}).get("group_id") == gid]:
                self.session_cursors.pop(k, None)
                self._seen_external_ids.pop(k, None)
            if gid == "default":
                self.timelines["default"] = []
                self.timeline = self.timelines["default"]
            flows_snap = self._flows_snapshot_locked()
            subs = list(self.subscribers)
        self._write_history()
        self._prune_unreferenced_media()
        for q in subs:
            self._push_sub(q, ("reset", {"group_id": gid}))
            self._push_sub(q, ("flow", flows_snap))

    def _keys_overlap(self, keys_a, keys_b):
        for ra, sa in keys_a:
            for rb, sb in keys_b:
                if ra == rb and (not sa or not sb or sa == sb):
                    return True
        return False

    def _get_group_collab_bundle(self, gid):
        """Return (is_managed_group, members, grp_collab_dict, main_cfg, backup_cfgs, parallel_cfg)."""
        if ACCOUNTS is None:
            return False, [], {}, None, [], None
        members = ACCOUNTS.get_group_members_runtime(gid)
        if members is None:
            return True, None, {}, None, [], None
        pool_snap = ACCOUNTS.snapshot()
        if not members and gid == "default" and not pool_snap.get("accounts") and self.online_roles():
            return False, [], {}, None, [], None
        grp = ACCOUNTS.get_group_copy(gid) or {}
        g_collab = grp.get("collab") or {}
        main_cfg = COLLABS.get(g_collab.get("main_id")) if g_collab.get("main_id") else None
        raw_bids = g_collab.get("backup_ids")
        if not isinstance(raw_bids, list):
            raw_bids = [g_collab["backup_id"]] if g_collab.get("backup_id") else []
        backup_cfgs = []
        for bid in raw_bids:
            bc = COLLABS.get(bid)
            if bc and bc.get("type") == "backup":
                backup_cfgs.append(bc)
        parallel_cfg = COLLABS.get(g_collab.get("parallel_id")) if g_collab.get("parallel_id") else None
        if main_cfg and main_cfg.get("type") != "main":
            main_cfg = None
        if parallel_cfg and parallel_cfg.get("type") != "parallel":
            parallel_cfg = None
        return True, members, g_collab, main_cfg, backup_cfgs, parallel_cfg

    def _resolve_main_bindings(self, main_cfg, members, g_collab):
        """Return (node_role_map, unique_bound_roles, unbound_node_names)."""
        if not main_cfg:
            return {}, [], []
        aid_to_member = {m["account_id"]: m for m in (members or [])}
        nb = (g_collab or {}).get("node_bindings") or {}
        node_role_map = {}
        unique_roles = []
        seen_r = set()
        unbound = []
        for nd in main_cfg.get("nodes") or []:
            aid = str(nb.get(nd["id"]) or "").strip()
            mem = aid_to_member.get(aid)
            if not mem:
                unbound.append(nd.get("name") or nd["id"])
                continue
            r = mem["role"]
            node_role_map[nd["id"]] = r
            if r.lower() not in seen_r:
                seen_r.add(r.lower())
                unique_roles.append(r)
        return node_role_map, unique_roles, unbound

    def _plan_request(self, clean, gid):
        """Analyze request routing, enforce Rules 6~9 for managed groups, and compute lock target_keys.

        Returns (mode, targets, target_keys, error_str).
        """
        is_parallel = bool(PARALLEL_RE.search(clean))
        mentioned, _ = parse_mentions(clean)
        role_to_sid = {}
        online_now = []
        lookup = {}

        is_managed, members, g_collab, main_cfg, backup_cfgs, parallel_cfg = self._get_group_collab_bundle(gid)
        if is_managed:
            if members is None:
                return "", [], [], "当前群聊不存在或已被删除，请重新选择群聊"
            if not members:
                return "", [], [], "当前群聊尚未添加任何会话，请先在右侧「⚙ 管理会话」中添加"
            for m in members:
                role_to_sid[m["role"]] = str(m.get("session_id") or "").strip()
                lookup[m["role"].lower()] = m["role"]
                if m.get("online"):
                    online_now.append(m["role"])
        else:
            online_now = self.online_roles()
            lookup = {r.lower(): r for r in online_now}

        norm_mentioned = []
        if mentioned:
            seen = set()
            for r in mentioned:
                canon = lookup.get(r.lower(), self.canonical(r))
                if canon.lower() not in seen:
                    seen.add(canon.lower())
                    norm_mentioned.append(canon)

        # Managed group: filter @mentions strictly to current group members BEFORE enforcing Rules 6~9!
        if is_managed:
            if mentioned:
                in_group_mentioned = [r for r in norm_mentioned if r in role_to_sid]
                if not in_group_mentioned:
                    return "", [], [], f"所 @ 的成员均不在当前群聊中：{', '.join(norm_mentioned)}"
                norm_mentioned = in_group_mentioned
            if is_parallel:
                # Rule 9: Parallel marker unavailable when group lacks parallel collab config
                if not parallel_cfg:
                    return "", [], [], "当前群聊未绑定并行豁免配置，并行标记不可用，请先在右侧绑定"
                if norm_mentioned:
                    targets = norm_mentioned
                elif main_cfg:
                    _, main_roles, _ = self._resolve_main_bindings(main_cfg, members, g_collab)
                    targets = main_roles if main_roles else list(online_now)
                else:
                    targets = list(online_now)
                target_keys = [(r.lower(), role_to_sid.get(r, "")) for r in targets]
                return "parallel", targets, target_keys, ""

            if len(norm_mentioned) == 1:
                # Single-@ direct chat (still subject to Rule 5 lock if that session is in an active collab!)
                targets = norm_mentioned
                target_keys = [(r.lower(), role_to_sid.get(r, "")) for r in targets]
                return "single", targets, target_keys, ""

            if not norm_mentioned:
                # Rule 6 & 7: No @ requires Main Collab config; only sessions bound to Main Collab are targeted
                if not main_cfg:
                    return "", [], [], "当前群聊未绑定主要协作配置，禁止不加 @ 直接发送（请手动 @ 成员或先在右侧绑定主要协作配置）"
                _, main_roles, unbound = self._resolve_main_bindings(main_cfg, members, g_collab)
                if unbound:
                    return "", [], [], f"主要协作「{main_cfg['name']}」存在未绑定会话的节点（{', '.join(unbound)}），请先在右侧完成节点绑定"
                target_keys = [(r.lower(), role_to_sid.get(r, "")) for r in main_roles]
                return "collab_main", main_roles, target_keys, ""

            # Manual @ of multiple (>= 2) sessions
            if main_cfg:
                _, main_roles, unbound = self._resolve_main_bindings(main_cfg, members, g_collab)
                main_role_set = {r.lower() for r in main_roles}
                mentioned_set = {r.lower() for r in norm_mentioned}
                if not unbound and main_role_set and mentioned_set == main_role_set:
                    target_keys = [(r.lower(), role_to_sid.get(r, "")) for r in main_roles]
                    return "collab_main", main_roles, target_keys, ""
                # Rule 8: Manual @ does not exactly match main collab -> fallback to Backup Collab
                if not backup_cfgs:
                    return "", [], [], "手动 @ 的会话与主要协作不完全匹配，且当前群聊未绑定备用协作配置，无法发送（请先绑定备用协作配置）"
                target_keys = [(r.lower(), role_to_sid.get(r, "")) for r in norm_mentioned]
                return "collab_backup", norm_mentioned, target_keys, ""

            # Rule 7: No Main Collab -> manual multi-@ uses Backup Collab; reject if no Backup Collab either
            if not backup_cfgs:
                return "", [], [], "当前群聊未绑定主要协作或备用协作配置，无法发起多人协作（请先在右侧绑定协作配置）"
            target_keys = [(r.lower(), role_to_sid.get(r, "")) for r in norm_mentioned]
            return "collab_backup", norm_mentioned, target_keys, ""

        # Pure/legacy relay mode (no AccountManager configured)
        targets = norm_mentioned if norm_mentioned else list(online_now)
        mode = "parallel" if is_parallel else ("single" if len(norm_mentioned) == 1 else "serial")
        target_keys = [(r.lower(), role_to_sid.get(r, "")) for r in targets]
        return mode, targets, target_keys, ""

    def _find_blockers_locked(self, gid, mode, target_keys):
        """Return (blocking_turn_ids, blocking_role_labels) among currently active turns / in-flight tasks."""
        blocking_turn_ids = []
        blocking_roles = []
        seen_roles = set()

        def _add_role(r):
            if r and r.lower() not in seen_roles:
                seen_roles.add(r.lower())
                blocking_roles.append(r)

        for tid, at in self.active_turns.items():
            conflict = False
            is_collab_req = mode in ("serial", "collab_main", "collab_backup")
            if is_collab_req and at["group_id"] == gid and at["is_serial"]:
                conflict = True
            if not conflict and self._keys_overlap(target_keys, at["target_keys"]):
                conflict = True
            if conflict:
                blocking_turn_ids.append(tid)
                for r in at["targets"]:
                    _add_role(r)

        # Also check standalone in_flight tasks (e.g., direct ask() calls)
        for r, tasks_map in self.in_flight.items():
            for cur in tasks_map.values():
                cur_key = [(r.lower(), str(cur.get("session_id") or "").strip())]
                if self._keys_overlap(target_keys, cur_key):
                    _add_role(r)

        return blocking_turn_ids, blocking_roles

    def _queues_snapshot_locked(self):
        out = {}
        for gid, items in self.queued_requests.items():
            if not items:
                continue
            out[gid] = [
                {
                    "id": it["id"],
                    "group_id": it["group_id"],
                    "text": it["text"],
                    "mode": it["mode"],
                    "targets": list(it["targets"]),
                    "blocked_by": list(it.get("blocked_by") or []),
                    "created_at": it["created_at"],
                }
                for it in items
            ]
        return out

    def _flows_snapshot_locked(self):
        return {
            gid: {
                **{k: v for k, v in fl.items() if k not in ("nodes", "edges")},
                "nodes": [dict(n) for n in fl.get("nodes", [])],
                "edges": [dict(e) for e in fl.get("edges", [])],
            }
            for gid, fl in self.group_flows.items()
            if fl
        }

    def set_group_flow(self, group_id, flow_dict):
        gid = str(group_id or "default").strip() or "default"
        with self.lock:
            if flow_dict is None:
                self.group_flows.pop(gid, None)
            else:
                self.group_flows[gid] = flow_dict
            snap = self._flows_snapshot_locked()
            subs = list(self.subscribers)
        for q in subs:
            self._push_sub(q, ("flow", snap))

    def has_active_collab(self, gid):
        with self.lock:
            return any(
                at["group_id"] == gid and at["is_serial"]
                for at in self.active_turns.values()
            )

    def _broadcast_queues(self, snapshot=None, subs=None):
        if snapshot is None or subs is None:
            with self.lock:
                snapshot = self._queues_snapshot_locked()
                subs = list(self.subscribers)
        for q in subs:
            self._push_sub(q, ("queue", snapshot))

    def _launch_turn_locked(self, gid, clean, mode, targets, target_keys):
        turn_id = f"turn_{uuid.uuid4().hex[:10]}"
        cancel_ev = threading.Event()
        turn_ctx = {
            "turn_id": turn_id,
            "group_id": gid,
            "mode": mode,
            "is_serial": mode in ("serial", "collab_main", "collab_backup"),
            "targets": list(targets),
            "target_keys": list(target_keys),
            "task_ids": set(),
            "cancel_event": cancel_ev,
            "silent_cancel": False,
        }
        self.active_turns[turn_id] = turn_ctx
        return turn_id, turn_ctx

    def _spawn_turn_thread(self, turn_id, turn_ctx, clean, gid):
        def _runner():
            try:
                orchestrate(
                    clean,
                    group_id=gid,
                    turn_id=turn_id,
                    cancel_event=turn_ctx["cancel_event"],
                    turn_ctx=turn_ctx,
                )
            except Exception as exc:
                self.emit("系统", f"编排器内部错误：{exc}", group_id=gid)
            finally:
                with self.lock:
                    self.active_turns.pop(turn_id, None)
                self._drain_queued()

        threading.Thread(target=_runner, daemon=True).start()

    def _drain_queued(self, target_gid=None):
        to_launch = []
        dropped_notices = []
        changed = False
        # Snapshot queued items outside ROOM.lock so _plan_request can safely inspect ACCOUNTS/COLLABS
        with self.lock:
            gids = [target_gid] if target_gid else list(self.queued_requests.keys())
            plan_inputs = [
                (gid, it["id"], it["text"])
                for gid in gids
                for it in (self.queued_requests.get(gid) or [])
            ]
        replanned = {}
        for gid, qid, txt in plan_inputs:
            replanned[(gid, qid)] = self._plan_request(txt, gid)

        with self.lock:
            for gid in gids:
                items = self.queued_requests.get(gid)
                if not items:
                    continue
                kept = []
                claimed_serial = False
                claimed_keys = []
                for it in items:
                    plan = replanned.get((gid, it["id"]))
                    if plan is not None:
                        p_mode, p_targets, p_keys, p_err = plan
                        if p_err:
                            dropped_notices.append((gid, f"排队消息「{it['text'][:24]}」已失效并取消：{p_err}"))
                            changed = True
                            continue
                        it["mode"] = p_mode
                        it["targets"] = p_targets
                        it["target_keys"] = p_keys
                    is_ser = it["mode"] in ("serial", "collab_main", "collab_backup")
                    b_tids, b_roles = self._find_blockers_locked(gid, it["mode"], it["target_keys"])
                    blocked_by_queue = (
                        (is_ser and claimed_serial)
                        or self._keys_overlap(it["target_keys"], claimed_keys)
                    )
                    if not b_tids and not b_roles and not blocked_by_queue:
                        tid, cev = self._launch_turn_locked(
                            gid, it["text"], it["mode"], it["targets"], it["target_keys"]
                        )
                        to_launch.append((tid, cev, it["text"], gid))
                        changed = True
                    else:
                        new_blockers = b_roles or it.get("blocked_by") or []
                        if new_blockers != it.get("blocked_by"):
                            it["blocked_by"] = new_blockers
                            changed = True
                        if is_ser:
                            claimed_serial = True
                        claimed_keys.extend(it["target_keys"])
                        kept.append(it)
                if kept:
                    self.queued_requests[gid] = kept
                else:
                    self.queued_requests.pop(gid, None)
            q_snap = self._queues_snapshot_locked() if changed else None
            subs = list(self.subscribers) if changed else None
        if changed:
            self._broadcast_queues(q_snap, subs)
        for gid, msg in dropped_notices:
            self.emit("系统", msg, group_id=gid)
        for tid, cev, txt, gid in to_launch:
            self._spawn_turn_thread(tid, cev, txt, gid)

    def submit(self, text, group_id="default"):
        gid = str(group_id or "default").strip() or "default"
        clean = str(text or "").strip()
        if not clean:
            return {"ok": True, "queued": False, "queue_id": ""}
        mode, targets, target_keys, plan_err = self._plan_request(clean, gid)
        if plan_err:
            return {"ok": False, "error": plan_err, "queued": False, "queue_id": ""}
        is_ser = mode in ("serial", "collab_main", "collab_backup")
        with self.lock:
            b_tids, b_roles = self._find_blockers_locked(gid, mode, target_keys)
            q_items = self.queued_requests.get(gid) or []
            q_conflict_roles = []
            for prev in q_items:
                prev_ser = prev["mode"] in ("serial", "collab_main", "collab_backup")
                if (is_ser and prev_ser) or self._keys_overlap(target_keys, prev["target_keys"]):
                    q_conflict_roles.extend(prev.get("targets") or [])
            if b_tids or b_roles or q_conflict_roles:
                blockers = list(dict.fromkeys(b_roles + q_conflict_roles))
                qid = f"q_{uuid.uuid4().hex[:8]}"
                self.queued_requests[gid].append({
                    "id": qid,
                    "group_id": gid,
                    "text": clean,
                    "mode": mode,
                    "targets": targets,
                    "target_keys": target_keys,
                    "blocked_by": blockers,
                    "created_at": int(time.time()),
                })
                q_snap = self._queues_snapshot_locked()
                subs = list(self.subscribers)
                launch_info = None
            else:
                qid = ""
                tid, cev = self._launch_turn_locked(gid, clean, mode, targets, target_keys)
                launch_info = (tid, cev)
                q_snap = None
                subs = None
        if launch_info is not None:
            self._spawn_turn_thread(launch_info[0], launch_info[1], clean, gid)
            return {"ok": True, "queued": False, "queue_id": ""}
        self._broadcast_queues(q_snap, subs)
        return {"ok": True, "queued": True, "queue_id": qid}

    def cancel_queued(self, group_id, queue_id):
        gid = str(group_id or "default").strip() or "default"
        qid = str(queue_id or "").strip()
        if not qid:
            return False
        removed = False
        with self.lock:
            items = self.queued_requests.get(gid) or []
            kept = [it for it in items if it["id"] != qid]
            if len(kept) != len(items):
                removed = True
                if kept:
                    self.queued_requests[gid] = kept
                else:
                    self.queued_requests.pop(gid, None)
            q_snap = self._queues_snapshot_locked() if removed else None
            subs = list(self.subscribers) if removed else None
        if removed:
            self._broadcast_queues(q_snap, subs)
            self._drain_queued(gid)
        return removed

    def send_queued_now(self, group_id, queue_id):
        """Force-send a queued request immediately by cancelling only the blocking active turn(s)."""
        gid = str(group_id or "default").strip() or "default"
        qid = str(queue_id or "").strip()
        if not qid:
            return {"ok": False, "error": "queue_id required"}
        with self.lock:
            picked_txt = next(
                (it["text"] for it in (self.queued_requests.get(gid) or []) if it["id"] == qid),
                None,
            )
        if picked_txt is None:
            return {"ok": False, "error": "queued request not found"}
        p_mode, p_targets, p_keys, p_err = self._plan_request(picked_txt, gid)
        if p_err:
            self.cancel_queued(gid, qid)
            return {"ok": False, "error": p_err}

        reply_queues = []
        cancel_notifs = []
        interrupted_count = 0
        with self.lock:
            items = self.queued_requests.get(gid) or []
            picked = None
            kept = []
            for it in items:
                if it["id"] == qid and picked is None:
                    picked = it
                else:
                    kept.append(it)
            if picked is None:
                return {"ok": False, "error": "queued request not found"}
            picked["mode"] = p_mode
            picked["targets"] = p_targets
            picked["target_keys"] = p_keys
            if kept:
                self.queued_requests[gid] = kept
            else:
                self.queued_requests.pop(gid, None)

            # Cancel ONLY the active turns / in-flight tasks that actually block this queued item
            b_tids, _ = self._find_blockers_locked(gid, picked["mode"], picked["target_keys"])
            target_task_ids = set()
            for at_id in b_tids:
                at = self.active_turns.pop(at_id, None)
                if at:
                    interrupted_count += 1
                    # Only silence cancellation banner for the same group; notify other interrupted groups!
                    if at["group_id"] == gid:
                        at["silent_cancel"] = True
                    at["cancel_event"].set()
                    target_task_ids.update(at["task_ids"])

            # Also include any pending/in_flight tasks matching picked's target_keys directly
            for r, tasks_map in list(self.in_flight.items()):
                for task_id, cur in list(tasks_map.items()):
                    cur_key = [(r.lower(), str(cur.get("session_id") or "").strip())]
                    if task_id in target_task_ids or self._keys_overlap(picked["target_keys"], cur_key):
                        target_task_ids.add(task_id)
                        tasks_map.pop(task_id, None)
                        for sq, _ in self.task_streams.get(r, []):
                            cancel_notifs.append((sq, task_id))
                if not tasks_map:
                    self.in_flight.pop(r, None)

            for r in list(self.pending.keys()):
                kept_p = []
                for t in self.pending[r]:
                    if t["task_id"] in target_task_ids:
                        continue
                    kept_p.append(t)
                self.pending[r] = kept_p

            for task_id in target_task_ids:
                rq = self.replies.pop(task_id, None)
                if rq is not None:
                    reply_queues.append(rq)
                self.task_liveness.pop(task_id, None)
                self.task_meta.pop(task_id, None)
                self.task_status.pop(task_id, None)

            tid, cev = self._launch_turn_locked(
                gid, picked["text"], picked["mode"], picked["targets"], picked["target_keys"]
            )
            q_snap = self._queues_snapshot_locked()
            status_snap = self._rebuild_status_locked()
            subs = list(self.subscribers)

        for rq in reply_queues:
            rq.put({"cancelled": True, "text": "", "media": []})
        for sq, task_id in cancel_notifs:
            self._push_sub(sq, ("cancel", {"task_id": task_id}))
        for q in subs:
            self._push_sub(q, ("status", status_snap))
        self._broadcast_queues(q_snap, subs)
        if interrupted_count > 0 or reply_queues:
            self.emit("系统", "已终止当前冲突任务，立即发送排队消息。", group_id=gid)
        self._spawn_turn_thread(tid, cev, picked["text"], gid)
        return {"ok": True, "dispatched": True, "interrupted_turns": interrupted_count}

    @staticmethod
    def _clean_options(options):
        if not isinstance(options, list):
            return []
        out = []
        seen = set()
        for item in options:
            s = str(item or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s[:240])
                if len(out) >= 20:
                    break
        return out

    def emit(self, who, text, media=None, group_id="default", ts=None, options=None):
        gid = str(group_id or "default").strip() or "default"
        kind = "user" if who == CONFIG["user"] else \
            "system" if who == "系统" else "agent"
        try:
            ts_val = int(ts) if ts is not None and int(ts) > 0 else int(time.time())
        except (TypeError, ValueError):
            ts_val = int(time.time())
        ev = {"id": uuid.uuid4().hex[:8], "group_id": gid, "who": who, "kind": kind,
              "text": text,
              "media": media or [], "ts": ts_val}
        clean_opts = self._clean_options(options)
        if clean_opts:
            ev["options"] = clean_opts
        with self.lock:
            tl = self.timelines.setdefault(gid, [])
            tl.append(ev)
            if gid == "default":
                self.timeline = tl
            subs = list(self.subscribers)
        self._write_history()
        for q in subs:
            self._push_sub(q, ("message", ev))
        return ev

    def _rebuild_status_locked(self):
        # Group active per-task statuses by (role, group_id); keep key=role when a role is active
        # in only one group (backward-compatible), and key="role@group_id" when concurrent across groups.
        by_role_gid = {}
        role_gids = defaultdict(set)
        for info in self.task_status.values():
            r = info["role"]
            gid = info.get("group_id") or "default"
            role_gids[r].add(gid)
            k = (r, gid)
            prev = by_role_gid.get(k)
            if prev is None or info["ts"] >= prev["ts"]:
                merged = dict(info)
                if prev is not None:
                    merged["started_at"] = min(prev["started_at"], info["started_at"])
                by_role_gid[k] = merged
        snap = {}
        for (r, gid), info in by_role_gid.items():
            key = r if len(role_gids[r]) == 1 else f"{r}@{gid}"
            snap[key] = {
                "role": r,
                "detail": info["detail"],
                "started_at": info["started_at"],
                "ts": info["ts"],
                "group_id": gid,
            }
        self.status = snap
        return dict(snap)

    def set_status(self, role, detail="", group_id="", task_id=""):
        role = self.canonical(role)
        now = int(time.time())
        with self.lock:
            tid = str(task_id or "").strip()
            if not tid:
                role_tasks = self.in_flight.get(role) or {}
                if len(role_tasks) == 1:
                    tid = next(iter(role_tasks.keys()))
            status_key = tid or f"role:{role}"
            if detail:
                # Guard against TOCTOU zombie status if task already finished/cancelled
                if tid and tid not in self.task_liveness and tid not in (self.in_flight.get(role) or {}):
                    return
                prev = self.task_status.get(status_key)
                started = prev["started_at"] if prev else now
                gid = group_id or (prev.get("group_id") if prev else "")
                if not gid and tid:
                    lv = self.task_liveness.get(tid)
                    if lv:
                        gid = lv.get("group_id") or ""
                    if not gid:
                        cur = (self.in_flight.get(role) or {}).get(tid)
                        if cur:
                            gid = cur.get("group_id") or ""
                self.task_status[status_key] = {
                    "role": role,
                    "detail": str(detail),
                    "started_at": started,
                    "ts": now,
                    "group_id": gid or "default",
                }
            else:
                if tid:
                    self.task_status.pop(tid, None)
                    if not self.in_flight.get(role):
                        self.task_status.pop(f"role:{role}", None)
                else:
                    for k in list(self.task_status.keys()):
                        if self.task_status[k].get("role") == role:
                            if not group_id or self.task_status[k].get("group_id") == group_id:
                                self.task_status.pop(k, None)
            snapshot = self._rebuild_status_locked()
            subs = list(self.subscribers)
        for q in subs:
            self._push_sub(q, ("status", snapshot))

    def _online_snapshot_locked(self):
        now = time.time()
        self.prune()
        return {r: bool(self.task_streams.get(r)) or (now - ts < ONLINE_WINDOW)
                for r, ts in self.online.items()}

    def broadcast_accounts(self, snapshot):
        with self.lock:
            subs = list(self.subscribers)
        for q in subs:
            self._push_sub(q, ("accounts", snapshot))

    def broadcast_collabs(self, snapshot):
        with self.lock:
            subs = list(self.subscribers)
        for q in subs:
            self._push_sub(q, ("collabs", snapshot))

    def update_approvals(self, account_id, items):
        aid = str(account_id or "").strip()
        if not aid:
            return
        cleaned = [dict(x) for x in (items or []) if isinstance(x, dict) and x.get("approval_id")]
        with self.lock:
            prev = self.approvals_by_account.get(aid) or []
            if prev == cleaned:
                return
            if cleaned:
                self.approvals_by_account[aid] = cleaned
            else:
                self.approvals_by_account.pop(aid, None)
            snap = self._approvals_snapshot_locked()
            subs = list(self.subscribers)
        for q in subs:
            self._push_sub(q, ("approvals", snap))

    def _approvals_snapshot_locked(self):
        out = []
        for items in self.approvals_by_account.values():
            for it in items:
                out.append(dict(it))
        out.sort(key=lambda x: (int(x.get("requested_at_ms") or 0), str(x.get("approval_id") or "")))
        return out

    def approvals_snapshot(self):
        with self.lock:
            return self._approvals_snapshot_locked()

    def _broadcast_online(self):
        with self.lock:
            snapshot = self._online_snapshot_locked()
            subs = list(self.subscribers)
        for q in subs:
            self._push_sub(q, ("online", snapshot))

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
                role_tasks = self.in_flight.get(role) or {}
                if len(role_tasks) == 1:
                    tid = next(iter(role_tasks.keys()))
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
            self._push_sub(sq, ("cancel", {"task_id": task_id}))

    def ask(self, role, prompt, meta, expected_cancel_gen=None, turn_id="", cancel_event=None):
        """Queue a task for one Muse and wait using active-liveness monitoring instead of a blind wall-clock cap."""
        role = self.canonical(role)
        task_id = uuid.uuid4().hex[:12]
        group_id = str((meta or {}).get("group_id") or "default").strip() or "default"
        session_id = str((meta or {}).get("session_id") or "").strip()
        q = queue.Queue()
        task = {"task_id": task_id, "prompt": prompt, "group_id": group_id, **meta}
        now = time.time()
        claim_wait_started = now
        lv = {
            "role": role,
            "group_id": group_id,
            "session_id": session_id,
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
            if (cancel_event is not None and cancel_event.is_set()) or (
                expected_cancel_gen is not None and self.is_cancelled(expected_cancel_gen, group_id=group_id)
            ):
                return {"cancelled": True, "text": "", "media": []}
            self.replies[task_id] = q
            self.task_liveness[task_id] = lv
            self.task_meta[task_id] = {
                "role": role,
                "group_id": group_id,
                "session_id": session_id,
                "show_to_user": bool((meta or {}).get("show_to_user", True)),
                "out_cfg": dict((meta or {}).get("stream_output_cfg")) if isinstance((meta or {}).get("stream_output_cfg"), dict) else None,
                "streamed_bubbles": 0,
                "streamed_media": 0,
                "seen_sources": set(),
            }
            self.pending[role].append(task)
            if turn_id and turn_id in self.active_turns:
                self.active_turns[turn_id]["task_ids"].add(task_id)
            streams = [sq for sq, _ in self.task_streams.get(role, [])]
        self.set_status(role, f"等待 {role} 接单…", group_id=group_id, task_id=task_id)
        for sq in streams:
            self._push_sub(sq, ("wakeup", {}))
        try:
            while True:
                try:
                    return q.get(timeout=1.0)
                except queue.Empty:
                    pass
                now = time.time()
                with self.lock:
                    if (cancel_event is not None and cancel_event.is_set()) or (
                        expected_cancel_gen is not None and self.is_cancelled(expected_cancel_gen, group_id=group_id)
                    ):
                        return {"cancelled": True, "text": "", "media": []}
                    snap = dict(lv)
                    same_session_busy = any(
                        (not session_id) or (cur.get("session_id") == session_id)
                        for cur in (self.in_flight.get(role) or {}).values()
                    )
                if now - snap["created_at"] >= MAX_TASK_TIMEOUT:
                    self._notify_cancel_task(role, task_id)
                    return {"error": f"任务总时长超过 {MAX_TASK_TIMEOUT} 秒上限", "text": "", "media": []}
                if snap["claimed_at"] is None:
                    # Don't trip claim_timeout while a prior turn on the SAME (role, session_id) is actively running!
                    if same_session_busy:
                        claim_wait_started = now
                        continue
                    if now - claim_wait_started >= CONFIG["claim_timeout"]:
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
                if snap["state"] == "awaiting_approval":
                    continue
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
                        exp_tag = str(task.get("block_start_tag") or "[HANDOFF]").strip()
                        return {
                            "error": f"Muse 已停止生成且超过 {IDLE_HANDOFF_TIMEOUT} 秒未输出 {exp_tag}",
                            "text": "",
                            "media": [],
                        }
        finally:
            with self.lock:
                self.replies.pop(task_id, None)
                self.task_liveness.pop(task_id, None)
                self.task_meta.pop(task_id, None)
                if task in self.pending[role]:
                    self.pending[role].remove(task)
                role_tasks = self.in_flight.get(role)
                if role_tasks is not None:
                    role_tasks.pop(task_id, None)
                    if not role_tasks:
                        self.in_flight.pop(role, None)
            self.set_status(role, "", group_id=group_id, task_id=task_id)

    def cancel_group(self, group_id):
        """Immediately cancel active/queued tasks belonging to a specific group (other groups keep running)."""
        gid = str(group_id or "default").strip() or "default"
        cancelled_any = False
        reply_queues = []
        cancel_notifs = []
        with self.lock:
            self.group_cancel_gen[gid] += 1
            if self.queued_requests.pop(gid, None):
                cancelled_any = True
            for at_id, at in list(self.active_turns.items()):
                if at["group_id"] == gid:
                    at["cancel_event"].set()
                    self.active_turns.pop(at_id, None)
                    cancelled_any = True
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
            for r, tasks_map in list(self.in_flight.items()):
                for tid, cur in list(tasks_map.items()):
                    if (cur.get("group_id") or "default") == gid:
                        target_tids.add(tid)
                        tasks_map.pop(tid, None)
                        for sq, _ in self.task_streams.get(r, []):
                            cancel_notifs.append((sq, tid))
                        cancelled_any = True
                if not tasks_map:
                    self.in_flight.pop(r, None)
            for tid, lv in list(self.task_liveness.items()):
                if (lv.get("group_id") or "default") == gid:
                    target_tids.add(tid)
            for tid in target_tids:
                rq = self.replies.pop(tid, None)
                if rq is not None:
                    reply_queues.append(rq)
                    cancelled_any = True
                self.task_liveness.pop(tid, None)
                self.task_meta.pop(tid, None)
                self.task_status.pop(tid, None)
            for sk in list(self.task_status.keys()):
                if (self.task_status[sk].get("group_id") or "default") == gid:
                    self.task_status.pop(sk, None)
            status_snapshot = self._rebuild_status_locked()
            q_snap = self._queues_snapshot_locked()
            subs = list(self.subscribers)
        for rq in reply_queues:
            rq.put({"cancelled": True, "text": "", "media": []})
        for sq, tid in cancel_notifs:
            self._push_sub(sq, ("cancel", {"task_id": tid}))
        for q in subs:
            self._push_sub(q, ("status", status_snapshot))
        self._broadcast_queues(q_snap, subs)
        return cancelled_any

    def cancel_all(self):
        """Immediately cancel all active/queued tasks and notify workers to stop."""
        cancelled_any = False
        with self.lock:
            self.cancel_gen += 1
            if any(self.queued_requests.values()):
                cancelled_any = True
            self.queued_requests.clear()
            for at in self.active_turns.values():
                at["cancel_event"].set()
                cancelled_any = True
            self.active_turns.clear()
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
            self.task_meta.clear()
            # Notify all connected worker streams to abort current tasks
            all_streams = []
            for streams in self.task_streams.values():
                for sq, _ in streams:
                    all_streams.append(sq)
            self.in_flight.clear()
            self.task_status.clear()
            status_snapshot = self._rebuild_status_locked()
            q_snap = self._queues_snapshot_locked()
            subs = list(self.subscribers)
        for rq in reply_queues:
            rq.put({"cancelled": True, "text": "", "media": []})
        for sq in all_streams:
            self._push_sub(sq, ("cancel", {}))
        for q in subs:
            self._push_sub(q, ("status", status_snapshot))
        self._broadcast_queues(q_snap, subs)
        return cancelled_any

    def abort_in_flight(self, role, reason, expected_client_id=None, expected_task_id=None):
        """Immediately fail matching in-flight task(s) when a worker refreshes, unbinds, or disconnects."""
        role = self.canonical(role)
        queues_to_fail = []
        with self.lock:
            tasks_map = self.in_flight.get(role)
            if not tasks_map:
                return False
            for tid, cur in list(tasks_map.items()):
                if expected_client_id is not None and cur.get("client_id") != expected_client_id:
                    continue
                if expected_task_id is not None and tid != expected_task_id:
                    continue
                tasks_map.pop(tid, None)
                q = self.replies.get(tid)
                if q:
                    queues_to_fail.append(q)
            if not tasks_map:
                self.in_flight.pop(role, None)
        for q in queues_to_fail:
            q.put({"error": reason, "text": "", "media": []})
        return bool(queues_to_fail)

    def subscribe_tasks(self, role, client_id="", version=""):
        q = queue.Queue(maxsize=256)
        abort_reason = None
        abort_tids = []
        with self.lock:
            role = self.register(role, version=version)
            # If a NEW worker/page instance (different client_id) connects while an older one held in-flight tasks,
            # the old session was restarted/refreshed and will never deliver its replies -> abort them immediately.
            if client_id:
                for tid, cur in list((self.in_flight.get(role) or {}).items()):
                    if cur.get("client_id") and cur["client_id"] != client_id:
                        abort_tids.append(tid)
                        abort_reason = "页面已刷新，旧任务已中断"
            self.task_streams[role].append((q, client_id))
            if self.pending[role]:
                self._push_sub(q, ("wakeup", {}))
        for tid in abort_tids:
            self.abort_in_flight(role, abort_reason, expected_task_id=tid)
        return q, role

    def unsubscribe_tasks(self, role, q, client_id=""):
        role = self.canonical(role)
        watch_tids = []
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
            # If the disconnected client owned in-flight task(s) and has no remaining active stream,
            # schedule a short grace watchdog so crashes don't stall for minutes.
            still_has_client = any(
                cid == client_id for _, cid in self.task_streams.get(role, [])
            ) if client_id else bool(self.task_streams.get(role))
            if not still_has_client:
                for tid, cur in list((self.in_flight.get(role) or {}).items()):
                    if not client_id or cur.get("client_id") == client_id:
                        watch_tids.append(tid)
        if watch_tids:
            def _watchdog():
                time.sleep(DISCONNECT_ABORT_GRACE)
                with self.lock:
                    reconnected = any(
                        cid == client_id for _, cid in self.task_streams.get(role, [])
                    ) if client_id else bool(self.task_streams.get(role))
                if not reconnected:
                    for tid in watch_tids:
                        self.abort_in_flight(
                            role,
                            f"托管连接断开超过 {DISCONNECT_ABORT_GRACE} 秒，任务中断",
                            expected_task_id=tid,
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

    def next_task(self, role, client_id="", version="", busy_sessions=None):
        role = self.register(role, version=version)
        abort_tids = []
        task = None
        with self.lock:
            if client_id:
                for tid, cur in list((self.in_flight.get(role) or {}).items()):
                    if cur.get("client_id") and cur["client_id"] != client_id:
                        abort_tids.append(tid)
            pending_list = self.pending[role]
            if pending_list:
                if busy_sessions is None:
                    task = pending_list.pop(0)
                else:
                    for idx, cand in enumerate(pending_list):
                        cand_sid = str(cand.get("session_id") or "").strip()
                        if cand_sid not in busy_sessions:
                            task = pending_list.pop(idx)
                            break
            if task:
                now = time.time()
                self.in_flight[role][task["task_id"]] = {
                    "task_id": task["task_id"],
                    "client_id": client_id,
                    "group_id": task.get("group_id") or "default",
                    "session_id": str(task.get("session_id") or "").strip(),
                }
                lv = self.task_liveness.get(task["task_id"])
                if lv:
                    lv["claimed_at"] = now
                    lv["last_heartbeat"] = now
                    lv["last_progress"] = now
                    lv["state"] = "claimed"
        for tid in abort_tids:
            self.abort_in_flight(role, "页面已刷新，旧任务已中断", expected_task_id=tid)
        if task:
            self.set_status(
                role,
                f"{role} 正在填入消息并发送…",
                group_id=task.get("group_id") or "default",
                task_id=task["task_id"],
            )
        return task

    def deliver_bubble(self, task_id, text="", media=None, options=None, source_id="", seq=0,
                       account_id="", session_id="", occurred_at_ms=0):
        """Emit an individual committed bubble/media in real time while a task is still running."""
        tid = str(task_id or "").strip()
        if not tid:
            return False
        with self.lock:
            tm = self.task_meta.get(tid)
            if not tm or tid not in self.replies:
                return False
            role = tm["role"]
            gid = tm["group_id"]
            sid = str(session_id or tm.get("session_id") or "").strip()
            show_to_user = bool(tm.get("show_to_user", True))
            out_cfg = tm.get("out_cfg")
            src = str(source_id or "").strip()
            if src:
                if src in tm["seen_sources"]:
                    return False
                tm["seen_sources"].add(src)
            ckey = self._cursor_key(account_id, sid)
            if ckey and src:
                self._record_seen_external_id_locked(ckey, src)
        if account_id and sid and seq:
            self.advance_session_cursor(account_id, sid, seq, group_id=gid)
        if not show_to_user:
            return False
        raw_text = str(text or "")
        if out_cfg is not None:
            visible_text = extract_node_output(raw_text, out_cfg)["visible_text"]
        else:
            visible_text = split_handoff(raw_text)[0]
        saved_media = save_media(media or []) if media else []
        clean_opts = self._clean_options(options)
        if not visible_text and not saved_media and not clean_opts:
            return False
        ts_sec = None
        try:
            oms = int(occurred_at_ms or 0)
            if oms > 100000000000:
                ts_sec = int(oms // 1000)
        except (TypeError, ValueError):
            ts_sec = None
        with self.lock:
            tm_now = self.task_meta.get(tid)
            if not tm_now or tid not in self.replies:
                return False
            tm_now["streamed_bubbles"] += 1
            tm_now["streamed_media"] += len(saved_media)
        self.emit(role, visible_text, saved_media, group_id=gid, ts=ts_sec, options=clean_opts)
        return True

    def deliver_proactive_message(self, role, group_id, text="", media=None, options=None, source_id="",
                                  seq=0, account_id="", session_id="", occurred_at_ms=0):
        """Emit an unsolicited / background / offline catch-up message from a watched Muse session."""
        canon_role = self.canonical(role)
        gid = str(group_id or "").strip()
        if not canon_role or not gid:
            return False
        sid = str(session_id or "").strip()
        src = str(source_id or "").strip()
        try:
            seq_val = int(seq or 0)
        except (TypeError, ValueError):
            seq_val = 0
        ckey = self._cursor_key(account_id, sid)
        with self.lock:
            if ckey and src:
                if self._record_seen_external_id_locked(ckey, src):
                    return False
            elif ckey and seq_val > 0:
                cur_seq = int((self.session_cursors.get(ckey) or {}).get("seq") or 0)
                if seq_val <= cur_seq:
                    return False
        if account_id and sid and seq_val > 0:
            self.advance_session_cursor(account_id, sid, seq_val, group_id=gid)
        visible_text = split_handoff(str(text or ""))[0]
        saved_media = save_media(media or []) if media else []
        clean_opts = self._clean_options(options)
        if not visible_text and not saved_media and not clean_opts:
            return False
        ts_sec = None
        try:
            oms = int(occurred_at_ms or 0)
            if oms > 100000000000:
                ts_sec = int(oms // 1000)
        except (TypeError, ValueError):
            ts_sec = None
        self.emit(canon_role, visible_text, saved_media, group_id=gid, ts=ts_sec, options=clean_opts)
        return True

    def deliver_reply(self, task_id, text="", media=None, error=None, options=None):
        with self.lock:
            q = self.replies.get(task_id)
            tm = self.task_meta.get(task_id)
            streamed_bubbles = int((tm or {}).get("streamed_bubbles") or 0)
            streamed_media = int((tm or {}).get("streamed_media") or 0)
        if not q:
            return False
        if error:
            q.put({
                "error": str(error),
                "text": text or "",
                "media": [],
                "options": [],
                "streamed_bubbles": streamed_bubbles,
                "streamed_media": streamed_media,
            })
            return True
        saved_media = save_media(media or [])
        clean_opts = self._clean_options(options)
        with self.lock:
            q_now = self.replies.get(task_id)
            tm_now = self.task_meta.get(task_id)
            streamed_bubbles = int((tm_now or {}).get("streamed_bubbles") or streamed_bubbles)
            streamed_media = int((tm_now or {}).get("streamed_media") or streamed_media)
        if not q_now:
            return False
        q_now.put({
            "text": text or "",
            "media": saved_media,
            "options": clean_opts,
            "streamed_bubbles": streamed_bubbles,
            "streamed_media": streamed_media,
        })
        return True


MEDIA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                         "media")
DEFAULT_HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                                    "history.json")
DEFAULT_COLLABS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                                    "collab_configs.json")

DEFAULT_SERIAL_TEMPLATES = {
    "first": (
        "[多人群聊] 形态A（支持媒体）\n"
        "participants: [{participants}]\n"
        "role: {role} (FIRST)\n"
        "queue: {queue}\n"
        "user_msg: {user_msg}\n"
        "{fault_note}\n"
        "\n"
        "按 groupai skill 执行\n"
        "回复末尾按 §3.2 附 [GROUPAI_HANDOFF]（queue 填 {next_queue}）"
    ),
    "middle": (
        "[多人群聊] 形态A（支持媒体）\n"
        "participants: [{participants}]\n"
        "role: {role} (MIDDLE)\n"
        "queue: {queue}\n"
        "user_msg: {user_msg}\n"
        "{carried_block}\n"
        "{fault_note}\n"
        "\n"
        "按 groupai skill 执行\n"
        "回复末尾按 §3.2 附 [GROUPAI_HANDOFF]（queue 填 {next_queue}）"
    ),
    "last": (
        "[多人群聊] 形态A（支持媒体）\n"
        "participants: [{participants}]\n"
        "role: {role} (LAST/image_owner)\n"
        "queue: NONE\n"
        "user_msg: {user_msg}\n"
        "{carried_block}\n"
        "{fault_note}\n"
        "\n"
        "按 groupai skill 执行"
    ),
}


def _on_collabs_changed(snap, event="updated", collab_id=""):
    if ACCOUNTS is not None and event in ("updated", "deleted"):
        try:
            ACCOUNTS.reconcile_collab_bindings(COLLABS)
        except Exception:
            pass
    ROOM.broadcast_collabs(snap)


COLLABS = CollabStore(on_change=_on_collabs_changed)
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
    """Split a reply into user-visible text and the internal [GROUPAI_HANDOFF] block."""
    matches = list(HANDOFF_MARKER_RE.finditer(reply))
    if not matches:
        return reply.strip(), ""
    m = matches[-1]
    visible = reply[:m.start()].rstrip()
    if visible.count("```") % 2 == 1:
        visible = re.sub(r"\n?```[a-zA-Z0-9_-]*\s*$", "", visible).strip()
    handoff = "[GROUPAI_HANDOFF]" + reply[m.end():]
    return visible, handoff.strip()


def parse_handoff(block):
    """Parse fields from [GROUPAI_HANDOFF] using unified collab.parse_generic_kv."""
    if not block:
        return {}
    stripped_body = re.sub(r"^\[\s*GROUPAI_HANDOFF\s*\]\s*", "", block.strip(), flags=re.IGNORECASE)
    stripped_body = re.sub(r"\n?\[\s*/\s*GROUPAI_HANDOFF\s*\]\s*$", "", stripped_body, flags=re.IGNORECASE)
    raw = parse_generic_kv(stripped_body)
    return {k: v for k, v in raw.items() if k in HANDOFF_FIELDS}


def identity_of(role, bot_list):
    if len(bot_list) == 1:
        return "LAST"
    if role == bot_list[0]:
        return "FIRST"
    if role == bot_list[-1]:
        return "LAST"
    return "MIDDLE"


def _append_carried_lines(lines, carried):
    if not carried:
        return
    ordered = {k: carried[k] for k in ("task_plan", "prev_turns", "handoff", "prompt_parts", "shared_snapshot") if carried.get(k)}
    if ordered:
        if "shared_snapshot" not in ordered:
            ordered["shared_snapshot"] = "NONE"
        blk = format_kv_fields_block(ordered)
        if blk:
            lines.append(blk)
    elif carried.get("_raw_handoff"):
        lines.append(carried["_raw_handoff"])


def prompt_for(role, user_text, bot_list, previous, carried, note=""):
    idx = bot_list.index(role)
    queue_after = bot_list[idx + 1:]
    identity = identity_of(role, bot_list)
    ident_label = f"{identity}/image_owner" if identity == "LAST" else identity
    queue_str = f"[{', '.join(queue_after)}]" if queue_after else "NONE"
    next_queue = f"[{', '.join(queue_after[1:])}]" if len(queue_after) > 1 else "NONE"
    carried_lines = []
    _append_carried_lines(carried_lines, carried)
    carried_block = "\n".join(carried_lines)
    variables = {
        "participants": ", ".join(bot_list),
        "role": role,
        "identity": identity,
        "ident_label": ident_label,
        "queue": queue_str,
        "next_queue": next_queue,
        "user_msg": user_text,
        "carried_block": carried_block,
        "fault_note": note or "",
    }
    sub_tpl = DEFAULT_SERIAL_TEMPLATES.get(identity.lower(), DEFAULT_SERIAL_TEMPLATES["last"])
    return render_collab_prompt(sub_tpl, variables)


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
    if (
        not (reply.get("text") or "").strip()
        and not (reply.get("media") or [])
        and not int(reply.get("streamed_bubbles") or 0)
        and not int(reply.get("streamed_media") or 0)
    ):
        return "返回内容为空（未捕获到有效正文或媒体）"
    return ""


def _emit_reply_fallback(role, visible_text, reply, group_id):
    """Emit reply to timeline only if individual bubbles weren't already streamed live."""
    streamed = int((reply or {}).get("streamed_bubbles") or 0)
    leftover_media = (reply or {}).get("media") or []
    opts = (reply or {}).get("options") or []
    if streamed > 0:
        if leftover_media:
            ROOM.emit(role, "", leftover_media, group_id=group_id)
        return
    if visible_text or leftover_media or opts:
        ROOM.emit(role, visible_text, leftover_media, group_id=group_id, options=opts)


def _assign_backup_roles(backup_nodes, candidates):
    """Assign online candidate roles to backup serial nodes (length N) per Rule 8.

    - M == N: shuffled 1-to-1
    - M > N : randomly pick N unique candidates (returns unselected list too)
    - M < N : randomly fill N slots (covering all M first, avoiding adjacent repeats when M >= 2)
    """
    n_slots = len(backup_nodes)
    pool = list(candidates)
    if not pool or n_slots <= 0:
        return {}, [], []
    if len(pool) >= n_slots:
        chosen = random.sample(pool, n_slots)
        chosen_set = set(chosen)
        unselected = [r for r in pool if r not in chosen_set]
    else:
        base = list(pool)
        random.shuffle(base)
        chosen = list(base)
        while len(chosen) < n_slots:
            prev = chosen[-1]
            opts = [r for r in pool if r != prev] if len(pool) >= 2 else list(pool)
            chosen.append(random.choice(opts))
        unselected = []
    mapping = {backup_nodes[i]["id"]: chosen[i] for i in range(n_slots)}
    return mapping, chosen, unselected


def execute_dag_collab(
    collab_cfg,
    node_role_map,
    role_to_session,
    role_to_session_title,
    user_msg,
    raw_text,
    gid,
    turn_cancel_gen,
    turn_id,
    cancel_event,
    turn_ctx,
    is_aborted_fn,
    emit_aborted_fn,
):
    """Execute a Main or Backup DAG collaboration using strict stage-barrier synchronization."""
    nodes = list(collab_cfg.get("nodes") or [])
    edges = list(collab_cfg.get("edges") or [])
    if not nodes:
        ROOM.emit("系统", f"协作配置「{collab_cfg.get('name')}」没有可执行节点。", group_id=gid)
        return

    incoming = defaultdict(list)
    outgoing = defaultdict(list)
    for e in edges:
        incoming[e["to"]].append(e["from"])
        outgoing[e["from"]].append(e["to"])

    node_by_id = {n["id"]: n for n in nodes}
    stages = sorted({int(n["stage"]) for n in nodes})
    first_stage = stages[0]
    last_stage = stages[-1]

    # Unique ordered participants list
    ordered_participants = []
    seen_p = set()
    for n in nodes:
        r = node_role_map.get(n["id"], "")
        if r and r.lower() not in seen_p:
            seen_p.add(r.lower())
            ordered_participants.append(r)

    flow_lock = threading.Lock()
    flow_nodes = []
    flow_node_by_id = {}
    for n in nodes:
        r = node_role_map.get(n["id"], "")
        st_num = int(n["stage"])
        ident = "FIRST" if st_num == first_stage and not incoming[n["id"]] else (
            "LAST" if st_num == last_stage and not outgoing[n["id"]] else "MIDDLE"
        )
        fn = {
            "id": n["id"],
            "name": n["name"],
            "stage": st_num,
            "role": r,
            "session_title": role_to_session_title.get(r, ""),
            "identity": ident,
            "image_owner": (st_num == last_stage and (n.get("output") or {}).get("mode") == "final_only"),
            "state": "pending",
            "note": "准备执行" if st_num == first_stage else "等待前序阶段",
            "elapsed_s": None,
            "started_at": None,
            "has_handoff": False,
            "media_count": 0,
        }
        flow_nodes.append(fn)
        flow_node_by_id[n["id"]] = fn

    flow_edges = [{"from": e["from"], "to": e["to"]} for e in edges]
    flow_state = {
        "active": True,
        "status": "running",
        "collab_id": collab_cfg["id"],
        "collab_name": collab_cfg["name"],
        "collab_type": collab_cfg["type"],
        "user_msg": (user_msg or raw_text)[:80],
        "started_at": int(time.time()),
        "ended_at": None,
        "nodes": flow_nodes,
        "edges": flow_edges,
    }

    def _push_flow():
        with flow_lock:
            snap = {
                **{k: v for k, v in flow_state.items() if k not in ("nodes", "edges")},
                "nodes": [dict(n) for n in flow_nodes],
                "edges": [dict(e) for e in flow_edges],
            }
        ROOM.set_group_flow(gid, snap)

    def _mark_cancelled():
        with flow_lock:
            for fn in flow_nodes:
                if fn["state"] in ("active", "pending"):
                    fn["state"] = "cancelled"
                    fn["note"] = "已中断"
            flow_state["active"] = False
            flow_state["status"] = "cancelled"
            flow_state["ended_at"] = int(time.time())
        _push_flow()

    _push_flow()

    completed_records = {}   # node_id -> {node_name, role, extracted_text, visible_text, fields, matched_block, degraded}
    failed_records = {}      # node_id -> {node_name, role, err}
    succeeded_order = []     # [(node_id, role)]
    abort_collab = [False]
    cancelled_collab = [False]
    collab_abort_ev = threading.Event()

    def _is_stopped():
        return is_aborted_fn() or collab_abort_ev.is_set()

    def _cancel_siblings():
        collab_abort_ev.set()
        if not turn_id:
            return
        reply_qs = []
        cancel_notifs = []
        with ROOM.lock:
            at = ROOM.active_turns.get(turn_id)
            tids = set(at["task_ids"]) if at else set()
            for r, tmap in list(ROOM.in_flight.items()):
                for tid in list(tmap.keys()):
                    if tid in tids:
                        tmap.pop(tid, None)
                        for sq, _ in ROOM.task_streams.get(r, []):
                            cancel_notifs.append((sq, tid))
                if not tmap:
                    ROOM.in_flight.pop(r, None)
            for tid in tids:
                rq = ROOM.replies.pop(tid, None)
                if rq is not None:
                    reply_qs.append(rq)
        for rq in reply_qs:
            rq.put({"cancelled": True, "text": "", "media": []})
        for sq, tid in cancel_notifs:
            ROOM._push_sub(sq, ("cancel", {"task_id": tid}))

    class _CombinedCancelEvent:
        def is_set(self):
            return collab_abort_ev.is_set() or (cancel_event is not None and cancel_event.is_set())

    combined_cancel_ev = _CombinedCancelEvent()

    def _reachable_downstream_nodes(start_nid):
        visited = set()
        stack = list(outgoing.get(start_nid) or [])
        while stack:
            cur = stack.pop()
            if cur in visited or cur not in node_by_id:
                continue
            visited.add(cur)
            stack.extend(outgoing.get(cur) or [])
        return sorted(
            (node_by_id[nid] for nid in visited),
            key=lambda n: (int(n["stage"]), str(n["id"])),
        )

    def _base_meta(role, extra):
        m = {"role": role, "group_id": gid, **extra}
        sid = role_to_session.get(role)
        if sid:
            m["session_id"] = sid
        return m

    for stage_idx, stage_num in enumerate(stages):
        if is_aborted_fn():
            _mark_cancelled()
            emit_aborted_fn()
            return
        if abort_collab[0]:
            break

        stage_nodes = [n for n in nodes if int(n["stage"]) == stage_num]
        stage_active_roles = {node_role_map.get(n["id"], "").lower() for n in stage_nodes if node_role_map.get(n["id"])}

        def _run_node(nd):
            nid = nd["id"]
            nname = nd["name"]
            role = node_role_map.get(nid, "")
            out_cfg = nd.get("output") or {}
            fn = flow_node_by_id[nid]

            if _is_stopped():
                if is_aborted_fn():
                    cancelled_collab[0] = True
                return

            up_ids = list(incoming.get(nid) or [])
            with flow_lock:
                up_records = [completed_records[uid] for uid in up_ids if uid in completed_records]
                up_failed = [failed_records[uid] for uid in up_ids if uid in failed_records]

            upstream_by_name = {rec["node_name"]: rec for rec in up_records}
            if len(up_records) == 1:
                upstream_outputs = up_records[0]["extracted_text"]
            elif len(up_records) > 1:
                upstream_outputs = "\n\n".join(
                    f"[{rec['node_name']} (@{rec['role']})]\n{rec['extracted_text']}"
                    for rec in up_records
                    if rec["extracted_text"]
                )
            else:
                upstream_outputs = ""

            merged_kv = merge_upstream_kv_fields(up_records)
            kv_block = format_kv_fields_block(merged_kv)
            if kv_block:
                non_kv_parts = [
                    f"[{rec['node_name']} (@{rec['role']})]\n{rec['extracted_text']}"
                    for rec in up_records
                    if not rec.get("fields") and rec.get("extracted_text")
                ]
                upstream_fields = "\n\n".join([kv_block] + non_kv_parts) if non_kv_parts else kv_block
            else:
                upstream_fields = upstream_outputs

            fault_lines = [
                f"故障通知：上游节点「{f['node_name']}」（@{f['role']}）{f['err']}，已跳过。"
                for f in up_failed
            ]
            fault_note = "\n".join(fault_lines)

            down_nodes = _reachable_downstream_nodes(nid)
            q_roles = [node_role_map.get(dn["id"], "") for dn in down_nodes if node_role_map.get(dn["id"])]
            queue_str = f"[{', '.join(q_roles)}]" if q_roles else "NONE"
            next_stage_after = min((int(dn["stage"]) for dn in down_nodes), default=None)
            after_next_roles = (
                [node_role_map.get(dn["id"], "") for dn in down_nodes if int(dn["stage"]) > next_stage_after and node_role_map.get(dn["id"])]
                if next_stage_after is not None else []
            )
            next_queue_str = f"[{', '.join(after_next_roles)}]" if after_next_roles else "NONE"

            def _build_node_prompt(target_role):
                variables = {
                    "user_msg": user_msg,
                    "role": target_role,
                    "node_name": nname,
                    "stage": str(stage_num),
                    "participants": ", ".join(ordered_participants),
                    "queue": queue_str,
                    "next_queue": next_queue_str,
                    "next_nodes": ", ".join(node_by_id[d]["name"] for d in outgoing.get(nid, []) if d in node_by_id) or "NONE",
                    "upstream_outputs": upstream_outputs,
                    "upstream_fields": upstream_fields,
                    "carried_block": upstream_fields,
                    "fault_note": fault_note,
                }
                return render_collab_prompt(
                    nd.get("prompt_template") or "",
                    variables,
                    upstream_by_name=upstream_by_name,
                    format_hint=out_cfg.get("format_hint", ""),
                )

            prompt = _build_node_prompt(role)

            step_t0 = time.time()
            with flow_lock:
                fn["state"] = "active"
                fn["started_at"] = int(step_t0)
                fn["note"] = "正在思考与回复…"
            _push_flow()

            # Fast-fail if target role dropped offline before this stage began
            if role not in set(ROOM.online_roles()):
                err = "成员当前已离线"
                reply = None
                parsed = None
            else:
                ROOM.emit("系统", f"等待 {role} 回复…", group_id=gid)
                start_tag_cfg = str(out_cfg.get("start_tag") or "").strip()
                end_tag_cfg = str(out_cfg.get("end_tag") or "").strip()
                needs_block_wait = (out_cfg.get("mode") == "extract_block" and bool(start_tag_cfg))
                meta = _base_meta(role, {
                    "bot_list": list(ordered_participants),
                    "initiator": ordered_participants[0] if ordered_participants else role,
                    "identity": fn["identity"],
                    "queue": q_roles if needs_block_wait else [],
                    "needs_handoff": needs_block_wait,
                    "block_start_tag": start_tag_cfg if needs_block_wait else "",
                    "block_end_tag": end_tag_cfg if needs_block_wait else "",
                    "node_id": nid,
                    "node_name": nname,
                    "show_to_user": bool(out_cfg.get("show_to_user", True)),
                    "stream_output_cfg": out_cfg,
                })
                reply = ROOM.ask(
                    role, prompt, meta,
                    expected_cancel_gen=turn_cancel_gen,
                    turn_id=turn_id,
                    cancel_event=combined_cancel_ev,
                )
                if (reply and reply.get("cancelled")) or _is_stopped():
                    if is_aborted_fn():
                        cancelled_collab[0] = True
                    return

                err = _reply_failure_reason(reply)
                parsed = None
                if not err:
                    parsed = extract_node_output(reply["text"], out_cfg)
                    if out_cfg.get("mode") == "extract_block" and not parsed["matched_block"]:
                        mp = out_cfg.get("missing_policy") or "fallback_full"
                        if mp == "retry_once":
                            tag_desc = f"{start_tag_cfg} ... {end_tag_cfg}" if end_tag_cfg else start_tag_cfg
                            with flow_lock:
                                fn["note"] = "未检测到结构化区块，正在自动追问补发…"
                            _push_flow()
                            repair_prompt = (
                                f"你上一条回复缺少约定的输出区块标记（{tag_desc}）。"
                                "请仅按原定格式补充输出该区块内容，无需重复之前的正文。"
                            )
                            repair_meta = dict(meta)
                            repair_meta["show_to_user"] = False
                            rep2 = ROOM.ask(
                                role, repair_prompt, repair_meta,
                                expected_cancel_gen=turn_cancel_gen,
                                turn_id=turn_id,
                                cancel_event=combined_cancel_ev,
                            )
                            if (rep2 and rep2.get("cancelled")) or _is_stopped():
                                if is_aborted_fn():
                                    cancelled_collab[0] = True
                                return
                            if rep2 and not _reply_failure_reason(rep2):
                                p2 = extract_node_output(rep2["text"], out_cfg)
                                if p2["matched_block"]:
                                    parsed["extracted_text"] = p2["extracted_text"]
                                    parsed["fields"] = p2["fields"]
                                    parsed["matched_block"] = True
                                    parsed["degraded"] = False
                                else:
                                    parsed["extracted_text"] = parsed["visible_text"]
                                    parsed["degraded"] = True
                            else:
                                parsed["extracted_text"] = parsed["visible_text"]
                                parsed["degraded"] = True
                        elif mp == "fail":
                            err = f"未输出约定的结构化区块（{start_tag_cfg or 'tag'}）"

            step_elapsed = max(0, int(round(time.time() - step_t0)))
            if err:
                with flow_lock:
                    fn["state"] = "skipped"
                    fn["elapsed_s"] = step_elapsed
                    fn["note"] = err[:48]
                    failed_records[nid] = {"node_name": nname, "role": role, "err": err}
                _push_flow()
                fp = out_cfg.get("fail_policy") or "skip"
                if fp == "abort":
                    ROOM.emit("系统", f"{role}（{nname}）{err}，已中止本轮协作。", group_id=gid)
                    abort_collab[0] = True
                    _cancel_siblings()
                elif fp == "takeover":
                    online_now_set = set(ROOM.online_roles())
                    with flow_lock:
                        prev_candidates = list(reversed(succeeded_order))
                    fallback_role = next(
                        (
                            r for _, r in prev_candidates
                            if r in online_now_set and r != role and r.lower() not in stage_active_roles
                        ),
                        "",
                    )
                    if not fallback_role:
                        ROOM.emit("系统", f"{role}（{nname}）{err}，无可用的前序在线成员接管，已跳过。", group_id=gid)
                    elif not _is_stopped():
                        ROOM.emit("系统", f"{role}（{nname}）{err}，由 @{fallback_role} 接管…", group_id=gid)
                        tk_t0 = time.time()
                        tk_id = f"tk_{nid}"
                        tk_fn = {
                            "id": tk_id,
                            "name": f"{nname}（接管）",
                            "stage": stage_num,
                            "role": fallback_role,
                            "session_title": role_to_session_title.get(fallback_role, ""),
                            "identity": "接管",
                            "image_owner": fn["image_owner"],
                            "state": "active",
                            "note": "接管执行中…",
                            "elapsed_s": None,
                            "started_at": int(tk_t0),
                            "has_handoff": False,
                            "media_count": 0,
                        }
                        with flow_lock:
                            flow_nodes.append(tk_fn)
                            flow_edges.append({"from": nid, "to": tk_id})
                        _push_flow()
                        tk_base_prompt = _build_node_prompt(fallback_role)
                        tk_prompt = (
                            f"{tk_base_prompt}\n\n"
                            f"故障接管通知：原定节点「{nname}」（@{role}）未响应，请由你临时接管完成本节点任务（勿重复你已发过的正文）。"
                        )
                        tk_start_tag = str(out_cfg.get("start_tag") or "").strip()
                        tk_end_tag = str(out_cfg.get("end_tag") or "").strip()
                        tk_needs_block = (out_cfg.get("mode") == "extract_block" and bool(tk_start_tag))
                        tk_reply = ROOM.ask(
                            fallback_role,
                            tk_prompt,
                            _base_meta(fallback_role, {
                                "takeover_last": (out_cfg.get("mode") == "final_only"),
                                "needs_handoff": tk_needs_block,
                                "block_start_tag": tk_start_tag if tk_needs_block else "",
                                "block_end_tag": tk_end_tag if tk_needs_block else "",
                                "node_id": tk_id,
                                "node_name": f"{nname}（接管）",
                                "show_to_user": bool(out_cfg.get("show_to_user", True)),
                                "stream_output_cfg": out_cfg,
                            }),
                            expected_cancel_gen=turn_cancel_gen,
                            turn_id=turn_id,
                            cancel_event=combined_cancel_ev,
                        )
                        if (tk_reply and tk_reply.get("cancelled")) or _is_stopped():
                            if is_aborted_fn():
                                cancelled_collab[0] = True
                            return
                        tk_err = _reply_failure_reason(tk_reply)
                        tk_elapsed = max(0, int(round(time.time() - tk_t0)))
                        if tk_err:
                            with flow_lock:
                                tk_fn["state"] = "skipped"
                                tk_fn["elapsed_s"] = tk_elapsed
                                tk_fn["note"] = tk_err[:48]
                            ROOM.emit("系统", f"{fallback_role} 接管「{nname}」失败（{tk_err}）。", group_id=gid)
                        else:
                            tk_parsed = extract_node_output(tk_reply["text"], out_cfg)
                            if out_cfg.get("show_to_user", True):
                                _emit_reply_fallback(fallback_role, tk_parsed["visible_text"], tk_reply, gid)
                            with flow_lock:
                                tk_fn["state"] = "done"
                                tk_fn["elapsed_s"] = tk_elapsed
                                tk_fn["media_count"] = len(tk_reply.get("media") or []) + int(tk_reply.get("streamed_media") or 0)
                                tk_fn["note"] = "接管完成"
                                failed_records.pop(nid, None)
                                succeeded_order.append((nid, fallback_role))
                                completed_records[nid] = {
                                    "node_name": nname,
                                    "role": fallback_role,
                                    "extracted_text": tk_parsed["extracted_text"],
                                    "visible_text": tk_parsed["visible_text"],
                                    "fields": tk_parsed["fields"],
                                    "matched_block": tk_parsed["matched_block"],
                                    "degraded": tk_parsed["degraded"],
                                }
                        _push_flow()
                else:
                    ROOM.emit("系统", f"{role}（{nname}）{err}，已跳过。", group_id=gid)
                return

            # Node succeeded
            if out_cfg.get("show_to_user", True):
                _emit_reply_fallback(role, parsed["visible_text"], reply, gid)
            with flow_lock:
                completed_records[nid] = {
                    "node_name": nname,
                    "role": role,
                    "extracted_text": parsed["extracted_text"],
                    "visible_text": parsed["visible_text"],
                    "fields": parsed["fields"],
                    "matched_block": parsed["matched_block"],
                    "degraded": parsed["degraded"],
                }
                succeeded_order.append((nid, role))
                fn["state"] = "done"
                fn["elapsed_s"] = step_elapsed
                fn["has_handoff"] = bool(parsed["matched_block"] and out_cfg.get("mode") == "extract_block")
                fn["media_count"] = len(reply.get("media") or []) + int(reply.get("streamed_media") or 0)
                if parsed["degraded"]:
                    fn["note"] = "未匹配区块，已降级全文传递"
                elif out_cfg.get("mode") == "final_only":
                    fn["note"] = "收口完成"
                elif not out_cfg.get("show_to_user", True):
                    fn["note"] = "内部节点已完成"
                else:
                    fn["note"] = "已传递下游" if outgoing.get(nid) else "已完成"
            _push_flow()

        # Strict barrier: start ALL nodes in this stage concurrently, wait for ALL before next stage!
        threads = [threading.Thread(target=_run_node, args=(nd,), daemon=True) for nd in stage_nodes]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if cancelled_collab[0] or is_aborted_fn():
            _mark_cancelled()
            emit_aborted_fn()
            return

    with flow_lock:
        if abort_collab[0]:
            for fn in flow_nodes:
                if fn["state"] == "pending":
                    fn["state"] = "cancelled"
                    fn["note"] = "因上游中止未执行"
            flow_state["status"] = "cancelled"
        elif any(fn["state"] == "skipped" for fn in flow_nodes):
            flow_state["status"] = "partial"
        else:
            flow_state["status"] = "completed"
        flow_state["active"] = False
        flow_state["ended_at"] = int(time.time())
    _push_flow()


def orchestrate(user_text, group_id="default", turn_id="", cancel_event=None, turn_ctx=None):
    gid = str(group_id or "default").strip() or "default"
    text = user_text.strip()
    if not text:
        return
    turn_cancel_gen = ROOM.current_cancel_gen(group_id=gid)

    def _is_aborted():
        return (cancel_event is not None and cancel_event.is_set()) or ROOM.is_cancelled(
            turn_cancel_gen, group_id=gid
        )

    def _emit_aborted_if_needed():
        if turn_ctx and turn_ctx.get("silent_cancel"):
            return
        ROOM.emit("系统", "已手动中断本轮任务。", group_id=gid)

    mentioned, cleaned = parse_mentions(text)
    is_parallel = bool(PARALLEL_RE.search(text))

    role_to_session = {}
    role_to_session_title = {}
    is_managed, members, g_collab, main_cfg, backup_cfgs, parallel_cfg = ROOM._get_group_collab_bundle(gid)

    if is_managed:
        if members is None:
            ROOM.emit("系统", "当前群聊不存在或已被删除，请重新选择群聊。", group_id=gid)
            return
        if not members:
            ROOM.emit("系统", "当前群聊尚未添加任何会话，请点击右侧「⚙ 管理会话」从号池添加。", group_id=gid)
            return
        for m in members:
            role_to_session[m["role"]] = m["session_id"]
            role_to_session_title[m["role"]] = m.get("session_title") or m["session_id"][:8]
        online_now = [m["role"] for m in members if m["online"]]
        group_role_lookup = {m["role"].lower(): m["role"] for m in members}
    else:
        online_now = ROOM.online_roles()
        group_role_lookup = {r.lower(): r for r in online_now}

    ROOM.emit(CONFIG["user"], text, group_id=gid)
    online_set = set(online_now)

    def _base_meta(role, extra):
        m = {"role": role, "group_id": gid, **extra}
        sid = role_to_session.get(role)
        if sid:
            m["session_id"] = sid
        return m

    # --- Managed Group Collaboration Routing (Rules 1 ~ 9) ---
    if is_managed:
        norm_mentioned = []
        if mentioned:
            seen_m = set()
            for r in mentioned:
                canon = group_role_lookup.get(r.lower(), r)
                if canon.lower() not in seen_m:
                    seen_m.add(canon.lower())
                    norm_mentioned.append(canon)
            not_in_group = [r for r in norm_mentioned if r not in role_to_session]
            if not_in_group:
                ROOM.emit("系统", f"以下成员未加入当前群聊，已跳过：{', '.join(not_in_group)}", group_id=gid)
            norm_mentioned = [r for r in norm_mentioned if r in role_to_session]
            if not norm_mentioned:
                return

        # 1) Parallel marker (#并行) -> Rule 9: requires group's parallel_cfg
        if is_parallel:
            if not parallel_cfg:
                ROOM.emit("系统", "当前群聊未绑定并行豁免配置，并行标记不可用。", group_id=gid)
                return
            if norm_mentioned:
                cand_roles = norm_mentioned
            elif main_cfg:
                _, main_roles, _ = ROOM._resolve_main_bindings(main_cfg, members, g_collab)
                cand_roles = main_roles if main_roles else list(online_now)
            else:
                cand_roles = list(online_now)
            offline = [r for r in cand_roles if r not in online_set]
            targets = [r for r in cand_roles if r in online_set]
            if offline:
                ROOM.emit("系统", f"以下成员当前离线，已跳过：{', '.join(offline)}", group_id=gid)
            if not targets:
                ROOM.emit("系统", "没有在线的并行目标成员。", group_id=gid)
                return
            if not ROOM.has_active_collab(gid):
                ROOM.set_group_flow(gid, None)
            ROOM.emit("系统", f"并行豁免「{parallel_cfg['name']}」：{', '.join(targets)} 同时执行。", group_id=gid)
            cancelled_flag = [False]
            p_tpl = parallel_cfg.get("prompt_template") or ""
            p_out = parallel_cfg.get("output") or {}

            def run_p(role):
                if _is_aborted():
                    cancelled_flag[0] = True
                    return
                p_prompt = render_collab_prompt(
                    p_tpl,
                    {"role": role, "user_msg": cleaned, "participants": ", ".join(targets)},
                    format_hint=p_out.get("format_hint", ""),
                )
                reply = ROOM.ask(
                    role, p_prompt,
                    _base_meta(role, {
                        "bot_list": targets,
                        "initiator": targets[0],
                        "parallel": True,
                        "needs_handoff": False,
                        "show_to_user": bool(p_out.get("show_to_user", True)),
                        "stream_output_cfg": p_out,
                    }),
                    expected_cancel_gen=turn_cancel_gen,
                    turn_id=turn_id,
                    cancel_event=cancel_event,
                )
                if (reply and reply.get("cancelled")) or _is_aborted():
                    cancelled_flag[0] = True
                    return
                err = _reply_failure_reason(reply)
                if err:
                    ROOM.emit("系统", f"{role} {err}。", group_id=gid)
                else:
                    parsed_p = extract_node_output(reply["text"], p_out)
                    if p_out.get("show_to_user", True):
                        _emit_reply_fallback(role, parsed_p["visible_text"], reply, gid)

            threads = [threading.Thread(target=run_p, args=(r,), daemon=True) for r in targets]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            if cancelled_flag[0]:
                _emit_aborted_if_needed()
            return

        # 2) Single-@ direct chat
        if len(norm_mentioned) == 1:
            role = norm_mentioned[0]
            if role not in online_set:
                ROOM.emit("系统", f"成员 {role} 当前离线，无法发送。", group_id=gid)
                return
            if not ROOM.has_active_collab(gid):
                ROOM.set_group_flow(gid, None)
            if _is_aborted():
                _emit_aborted_if_needed()
                return
            reply = ROOM.ask(
                role, single_prompt(role, cleaned),
                _base_meta(role, {"bot_list": [role], "initiator": role, "is_initiator": True, "identity": "LAST", "queue": [], "needs_handoff": False}),
                expected_cancel_gen=turn_cancel_gen,
                turn_id=turn_id,
                cancel_event=cancel_event,
            )
            if (reply and reply.get("cancelled")) or _is_aborted():
                _emit_aborted_if_needed()
                return
            err = _reply_failure_reason(reply)
            if err:
                ROOM.emit("系统", f"{role} {err}（请检查旁路会话登录状态）。", group_id=gid)
            else:
                _emit_reply_fallback(role, split_handoff(reply["text"])[0], reply, gid)
            return

        # 3) No-@ -> Rule 6 & 7: Main Collab only
        if not norm_mentioned:
            if not main_cfg:
                ROOM.emit("系统", "当前群聊未绑定主要协作配置，禁止不加 @ 直接发送。", group_id=gid)
                return
            node_role_map, main_roles, unbound = ROOM._resolve_main_bindings(main_cfg, members, g_collab)
            if unbound:
                ROOM.emit("系统", f"主要协作「{main_cfg['name']}」存在未绑定会话的节点：{', '.join(unbound)}。", group_id=gid)
                return
            offline_main = [r for r in main_roles if r not in online_set]
            if offline_main:
                ROOM.emit("系统", f"主要协作中有成员当前离线（{', '.join(offline_main)}），请检查号池连接状态。", group_id=gid)
                return
            ROOM.emit("系统", f"启动主要协作「{main_cfg['name']}」：{', '.join(main_roles)}", group_id=gid)
            execute_dag_collab(
                main_cfg, node_role_map, role_to_session, role_to_session_title,
                cleaned, text, gid, turn_cancel_gen, turn_id, cancel_event, turn_ctx,
                _is_aborted, _emit_aborted_if_needed,
            )
            return

        # 4) Manual multi-@ (>= 2) -> Rule 7 & 8: exact match Main Collab, otherwise Backup Collab
        if main_cfg:
            node_role_map, main_roles, unbound = ROOM._resolve_main_bindings(main_cfg, members, g_collab)
            if not unbound and main_roles and {r.lower() for r in norm_mentioned} == {r.lower() for r in main_roles}:
                offline_main = [r for r in main_roles if r not in online_set]
                if offline_main:
                    ROOM.emit("系统", f"主要协作中有成员当前离线（{', '.join(offline_main)}），无法启动。", group_id=gid)
                    return
                ROOM.emit("系统", f"匹配主要协作「{main_cfg['name']}」：{', '.join(main_roles)}", group_id=gid)
                execute_dag_collab(
                    main_cfg, node_role_map, role_to_session, role_to_session_title,
                    cleaned, text, gid, turn_cancel_gen, turn_id, cancel_event, turn_ctx,
                    _is_aborted, _emit_aborted_if_needed,
                )
                return

        if not backup_cfgs:
            ROOM.emit("系统", "当前群聊未绑定备用协作配置，无法发起该多人协作。", group_id=gid)
            return
        offline_b = [r for r in norm_mentioned if r not in online_set]
        online_b = [r for r in norm_mentioned if r in online_set]
        if offline_b:
            ROOM.emit("系统", f"以下成员当前离线，已跳过：{', '.join(offline_b)}", group_id=gid)
        if not online_b:
            ROOM.emit("系统", "没有在线的目标成员，无法发起备用协作。", group_id=gid)
            return
        # Pick the best matching backup collab by mentioned session count:
        # 1) Exact match (node count == len(online_b)), 2) Closest |N - M|, 3) Tie-break prefer N >= M (no drop), 4) Binding order
        target_cnt = len(online_b)
        backup_cfg = min(
            enumerate(backup_cfgs),
            key=lambda pair: (
                abs(len(pair[1].get("nodes") or []) - target_cnt),
                0 if len(pair[1].get("nodes") or []) >= target_cnt else 1,
                pair[0],
            ),
        )[1]
        b_nodes = backup_cfg.get("nodes") or []
        b_map, b_chosen, b_unselected = _assign_backup_roles(b_nodes, online_b)
        extra_note = f"（未选中：{', '.join(b_unselected)}）" if b_unselected else ""
        ROOM.emit(
            "系统",
            f"启动备用协作「{backup_cfg['name']}」（{len(b_nodes)} 节点）：{' → '.join(b_chosen)}{extra_note}",
            group_id=gid,
        )
        execute_dag_collab(
            backup_cfg, b_map, role_to_session, role_to_session_title,
            cleaned, text, gid, turn_cancel_gen, turn_id, cancel_event, turn_ctx,
            _is_aborted, _emit_aborted_if_needed,
        )
        return

    # --- Legacy / Pure-Relay Mode (no AccountManager configured, e.g. external mock workers) ---
    if mentioned:
        norm_mentioned = []
        seen_m = set()
        for r in mentioned:
            canon = group_role_lookup.get(r.lower(), r)
            if canon.lower() not in seen_m:
                seen_m.add(canon.lower())
                norm_mentioned.append(canon)
        offline = [r for r in norm_mentioned if r not in online_set]
        targets = [r for r in norm_mentioned if r in online_set]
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

    if PARALLEL_RE.search(text):
        # Hide serial flowchart during parallel runs
        ROOM.set_group_flow(gid, None)
        ROOM.emit("系统", f"并行豁免：{', '.join(targets)} 各自独立执行。", group_id=gid)
        cancelled_flag = [False]

        def run(role):
            if _is_aborted():
                cancelled_flag[0] = True
                return
            reply = ROOM.ask(role, parallel_prompt(role, cleaned),
                             _base_meta(role, {"bot_list": targets,
                                               "initiator": targets[0], "parallel": True}),
                             expected_cancel_gen=turn_cancel_gen,
                             turn_id=turn_id,
                             cancel_event=cancel_event)
            if (reply and reply.get("cancelled")) or _is_aborted():
                cancelled_flag[0] = True
                return
            err = _reply_failure_reason(reply)
            if err:
                ROOM.emit("系统", f"{role} {err}。", group_id=gid)
            else:
                _emit_reply_fallback(role, split_handoff(reply["text"])[0], reply, gid)

        threads = [threading.Thread(target=run, args=(r,), daemon=True)
                   for r in targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if cancelled_flag[0]:
            _emit_aborted_if_needed()
        return

    if len(targets) == 1:
        # Hide serial flowchart during single-agent turns
        ROOM.set_group_flow(gid, None)
        if _is_aborted():
            _emit_aborted_if_needed()
            return
        role = targets[0]
        reply = ROOM.ask(role, single_prompt(role, cleaned),
                         _base_meta(role, {"bot_list": targets,
                                           "initiator": role, "is_initiator": True,
                                           "identity": "LAST", "queue": []}),
                         expected_cancel_gen=turn_cancel_gen,
                         turn_id=turn_id,
                         cancel_event=cancel_event)
        if (reply and reply.get("cancelled")) or _is_aborted():
            _emit_aborted_if_needed()
            return
        err = _reply_failure_reason(reply)
        if err:
            ROOM.emit("系统", f"{role} {err}（请检查旁路会话登录状态或选择器设置）。", group_id=gid)
        else:
            _emit_reply_fallback(role, split_handoff(reply["text"])[0], reply, gid)
        return

    bot_list = list(targets)
    random.shuffle(bot_list)          # random order; [0] is the initiator
    active_list = list(bot_list)
    initiator = active_list[0]
    ROOM.emit("系统", f"本次 Agent 列表：{', '.join(active_list)}；"
                      f"任务发起人：{initiator}", group_id=gid)
    previous, carried, remaining = [], {}, list(active_list)
    fault_note = ""

    # Initialize live multi-agent serial collaboration flowchart state
    flow_nodes = [
        {
            "role": r,
            "session_title": role_to_session_title.get(r, ""),
            "identity": identity_of(r, active_list),
            "image_owner": (r == active_list[-1]),
            "state": "pending",
            "note": "等待前序接力" if idx > 0 else "准备发起",
            "elapsed_s": None,
            "started_at": None,
            "has_handoff": False,
            "media_count": 0,
        }
        for idx, r in enumerate(active_list)
    ]
    flow_state = {
        "active": True,
        "status": "running",
        "user_msg": (cleaned or text)[:80],
        "started_at": int(time.time()),
        "ended_at": None,
        "nodes": flow_nodes,
    }

    def _push_flow():
        ROOM.set_group_flow(gid, flow_state)

    def _mark_flow_cancelled():
        for nd in flow_nodes:
            if nd["state"] in ("active", "pending"):
                nd["state"] = "cancelled"
                nd["note"] = "已中断"
        flow_state["active"] = False
        flow_state["status"] = "cancelled"
        flow_state["ended_at"] = int(time.time())
        _push_flow()

    _push_flow()
    node_idx = 0

    while remaining:
        if _is_aborted():
            _mark_flow_cancelled()
            _emit_aborted_if_needed()
            return
        role = remaining[0]
        initiator = active_list[0]
        ident = identity_of(role, active_list)
        cur_node = flow_nodes[node_idx] if node_idx < len(flow_nodes) else None
        step_t0 = time.time()
        if cur_node is not None:
            cur_node["identity"] = ident
            cur_node["image_owner"] = (ident == "LAST")
            cur_node["state"] = "active"
            cur_node["started_at"] = int(step_t0)
            cur_node["note"] = "正在思考与回复…"
            _push_flow()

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
            turn_id=turn_id,
            cancel_event=cancel_event,
        )
        if (reply and reply.get("cancelled")) or _is_aborted():
            _mark_flow_cancelled()
            _emit_aborted_if_needed()
            return
        fault_note = ""
        remaining.pop(0)
        step_elapsed = max(0, int(round(time.time() - step_t0)))
        err = _reply_failure_reason(reply)
        if err:
            was_last = (role == active_list[-1])
            if cur_node is not None:
                cur_node["state"] = "skipped"
                cur_node["elapsed_s"] = step_elapsed
                cur_node["note"] = err[:48]
            ROOM.emit("系统", f"{role} {err}，已跳过。", group_id=gid)
            if role in active_list:
                active_list.remove(role)
            # Refresh identities of remaining pending nodes after skip
            for rem_offset, rem_role in enumerate(remaining):
                rem_idx = node_idx + 1 + rem_offset
                if rem_idx < len(flow_nodes):
                    new_id = identity_of(rem_role, active_list)
                    flow_nodes[rem_idx]["identity"] = new_id
                    flow_nodes[rem_idx]["image_owner"] = (new_id == "LAST")
            _push_flow()
            node_idx += 1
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
                    if _is_aborted():
                        _mark_flow_cancelled()
                        _emit_aborted_if_needed()
                        return
                    tk_t0 = time.time()
                    tk_node = {
                        "role": fallback_role,
                        "session_title": role_to_session_title.get(fallback_role, ""),
                        "identity": "LAST 接管",
                        "image_owner": True,
                        "state": "active",
                        "note": "接管末位收口与生图…",
                        "elapsed_s": None,
                        "started_at": int(tk_t0),
                        "has_handoff": False,
                        "media_count": 0,
                    }
                    flow_nodes.append(tk_node)
                    _push_flow()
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
                        turn_id=turn_id,
                        cancel_event=cancel_event,
                    )
                    if (tk_reply and tk_reply.get("cancelled")) or _is_aborted():
                        _mark_flow_cancelled()
                        _emit_aborted_if_needed()
                        return
                    tk_err = _reply_failure_reason(tk_reply)
                    tk_node["elapsed_s"] = max(0, int(round(time.time() - tk_t0)))
                    if tk_err:
                        tk_node["state"] = "skipped"
                        tk_node["note"] = tk_err[:48]
                        ROOM.emit("系统", f"{fallback_role} 接管 LAST 失败（{tk_err}），本轮无成员接管生图。", group_id=gid)
                    else:
                        visible, _ = split_handoff(tk_reply["text"])
                        tk_node["state"] = "done"
                        tk_node["media_count"] = len(tk_reply.get("media") or []) + int(tk_reply.get("streamed_media") or 0)
                        tk_node["note"] = "接管收口完成"
                        _emit_reply_fallback(fallback_role, visible, tk_reply, gid)
                    _push_flow()
                else:
                    ROOM.emit("系统", f"末位成员 {role} 未响应且无在线成员可接管，本轮无成员接管生图。", group_id=gid)
            elif was_last:
                ROOM.emit("系统", "末位成员未响应，本轮无成员接管生图。", group_id=gid)
            continue

        visible, handoff = split_handoff(reply["text"])
        _emit_reply_fallback(role, visible, reply, gid)
        previous.append((role, visible, handoff))
        if cur_node is not None:
            cur_node["state"] = "done"
            cur_node["elapsed_s"] = step_elapsed
            cur_node["has_handoff"] = bool(handoff)
            cur_node["media_count"] = len(reply.get("media") or []) + int(reply.get("streamed_media") or 0)
            cur_node["note"] = ("已传递接力" if remaining else "收口完成")
            _push_flow()
        node_idx += 1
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

    any_skipped = any(nd["state"] == "skipped" for nd in flow_nodes)
    flow_state["active"] = False
    flow_state["status"] = "partial" if any_skipped else "completed"
    flow_state["ended_at"] = int(time.time())
    _push_flow()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _origin(self):
        return (self.headers.get("Origin") or "").strip()

    def _is_origin_allowed(self, origin):
        if not origin or not ALLOWED_ORIGIN_RE.match(origin):
            return False
        port = CONFIG.get("port")
        if port:
            m = re.match(r"^http://(?:127\.0\.0\.1|localhost)(?::(\d+))?$", origin, re.IGNORECASE)
            if not m:
                return False
            o_port = int(m.group(1)) if m.group(1) else 80
            if o_port != int(port):
                return False
        return True

    def _check_host(self):
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return True
        m = re.match(r"^(127\.0\.0\.1|localhost)(?::(\d+))?$", host, re.IGNORECASE)
        if not m:
            self._json({"error": "host not allowed"}, 403, allow_origin="")
            return False
        port = CONFIG.get("port")
        if port and m.group(2) and int(m.group(2)) != int(port):
            self._json({"error": "host not allowed"}, 403, allow_origin="")
            return False
        return True

    def _check_origin(self):
        if not self._check_host():
            return False
        origin = self._origin()
        if not origin:
            return True
        if self._is_origin_allowed(origin):
            return True
        self._json({"error": "origin not allowed"}, 403, allow_origin="")
        return False

    def _cors(self, allow_origin=None):
        origin = self._origin() if allow_origin is None else allow_origin
        if origin and self._is_origin_allowed(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")

    def _json(self, obj, code=200, allow_origin=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self._cors(allow_origin=allow_origin)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_media(self, path, head_only=False):
        name = os.path.basename(path)
        if not name or name in (".", ".."):
            return self._json({"error": "not found"}, 404)
        try:
            media_root = pathlib.Path(MEDIA_DIR).resolve()
            fpath = (media_root / name).resolve()
            if not fpath.is_relative_to(media_root) or not fpath.is_file():
                return self._json({"error": "not found"}, 404)
        except OSError:
            return self._json({"error": "not found"}, 404)
        ext = fpath.suffix.lower()
        is_safe_inline = ext in SAFE_MEDIA_EXT_MIME
        mime = SAFE_MEDIA_EXT_MIME[ext] if is_safe_inline else "application/octet-stream"
        total = fpath.stat().st_size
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
            self.send_header("Content-Length", str(length))
            self.end_headers()
            if head_only or length == 0:
                return
            with open(fpath, "rb") as f:
                if start > 0:
                    f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_HEAD(self):
        if not self._check_origin():
            return
        u = urlparse(self.path)
        if u.path.startswith("/media/"):
            self._serve_media(u.path, head_only=True)
        else:
            self.send_response(404)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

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
                queues = ROOM._queues_snapshot_locked()
                flows = ROOM._flows_snapshot_locked()
                approvals = ROOM._approvals_snapshot_locked()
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
                       "queues": queues, "flows": flows, "approvals": approvals,
                       "collabs": COLLABS.snapshot()["collabs"],
                       "accounts": acc_snap, "groups": acc_snap.get("groups", [])}
            if timeline is not None:
                payload["timeline"] = timeline
                payload["timelines"] = timelines
            self._json(payload)
        elif u.path == "/approvals":
            self._json({"approvals": ROOM.approvals_snapshot()})
        elif u.path == "/collabs":
            self._json(COLLABS.snapshot())
        elif u.path == "/accounts":
            snap = ACCOUNTS.snapshot() if ACCOUNTS is not None else {"accounts": [], "groups": [], "login": {"active": False}}
            self._json(snap)
        elif u.path == "/groups":
            groups = ACCOUNTS.list_groups() if ACCOUNTS is not None else []
            self._json({"groups": groups})
        elif u.path.startswith("/media/"):
            self._serve_media(u.path, head_only=False)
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
            try:
                self.connection.settimeout(30)
            except OSError:
                pass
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
            q = queue.Queue(maxsize=256)
            with ROOM.lock:
                ROOM.subscribers.append(q)
                backlog = []
                for gid, evs in ROOM.timelines.items():
                    for ev in evs:
                        backlog.append(ev)
                backlog.sort(key=lambda e: (e.get("ts") or 0))
                cur_status = dict(ROOM.status)
                cur_online = ROOM._online_snapshot_locked()
                cur_queues = ROOM._queues_snapshot_locked()
                cur_flows = ROOM._flows_snapshot_locked()
                cur_approvals = ROOM._approvals_snapshot_locked()
            try:
                self.connection.settimeout(30)
            except OSError:
                pass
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
                self.wfile.write(f"event: queue\ndata: {json.dumps(cur_queues, ensure_ascii=False)}\n\n".encode())
                self.wfile.write(f"event: flow\ndata: {json.dumps(cur_flows, ensure_ascii=False)}\n\n".encode())
                self.wfile.write(f"event: approvals\ndata: {json.dumps(cur_approvals, ensure_ascii=False)}\n\n".encode())
                self.wfile.write(
                    f"event: collabs\ndata: {json.dumps(COLLABS.snapshot(), ensure_ascii=False)}\n\n".encode()
                )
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
                        elif kind == "queue":
                            self.wfile.write(f"event: queue\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
                        elif kind == "flow":
                            self.wfile.write(f"event: flow\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
                        elif kind == "approvals":
                            self.wfile.write(f"event: approvals\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
                        elif kind == "collabs":
                            self.wfile.write(f"event: collabs\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
                        elif kind == "accounts":
                            self.wfile.write(f"event: accounts\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
                        elif kind == "reset":
                            self.wfile.write(f"event: reset\ndata: {json.dumps(payload or {}, ensure_ascii=False)}\n\n".encode())
                        elif kind == "messages_deleted":
                            self.wfile.write(f"event: messages_deleted\ndata: {json.dumps(payload or {}, ensure_ascii=False)}\n\n".encode())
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
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self._json({"error": "bad json"}, 400)
        if not isinstance(data, dict):
            return self._json({"error": "json object required"}, 400)
        if u.path == "/message":
            gid = str(data.get("group_id", "") or "default").strip() or "default"
            res = ROOM.submit(str(data.get("text", "")), group_id=gid) or {}
            ok = res.get("ok", True)
            self._json({"ok": ok, **res}, 200 if ok else 400)
        elif u.path == "/collabs/create":
            res = COLLABS.create(data)
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/collabs/save":
            res = COLLABS.save(data)
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/collabs/delete":
            res = COLLABS.delete(data.get("id", ""))
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/collabs/reset-defaults":
            res = COLLABS.reset_builtin(data.get("id", ""))
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/queue/cancel":
            gid = str(data.get("group_id", "") or "default").strip() or "default"
            qid = str(data.get("queue_id", "") or "").strip()
            ok = ROOM.cancel_queued(gid, qid)
            self._json({"ok": True, "cancelled": ok})
        elif u.path == "/queue/send-now":
            gid = str(data.get("group_id", "") or "default").strip() or "default"
            qid = str(data.get("queue_id", "") or "").strip()
            res = ROOM.send_queued_now(gid, qid)
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/next-task":
            qs = parse_qs(u.query)
            role = str(data.get("role", "") or (qs.get("role") or [""])[0]).strip()
            client_id = str(data.get("client_id", "") or (qs.get("client_id") or [""])[0]).strip()
            ver = str(data.get("ver", "") or (qs.get("ver") or [""])[0]).strip()
            if not role:
                return self._json({"error": "role required"}, 400)
            self._json({"task": ROOM.next_task(role, client_id=client_id, version=ver)})
        elif u.path == "/reply":
            raw_media = data.get("media")
            media_list = raw_media if isinstance(raw_media, list) else []
            ok = ROOM.deliver_reply(str(data.get("task_id", "")),
                                    str(data.get("text", "")),
                                    media_list,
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
            chars = None
            if "chars" in data and data.get("chars") is not None:
                try:
                    chars = int(data.get("chars"))
                except (ValueError, TypeError):
                    chars = None
            media_count = None
            if "media_count" in data and data.get("media_count") is not None:
                try:
                    media_count = int(data.get("media_count"))
                except (ValueError, TypeError):
                    media_count = None
            canon = ROOM.canonical(role)
            with ROOM.lock:
                has_active = bool(ROOM.in_flight.get(canon)) or bool(ROOM.pending.get(canon))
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
                ROOM.set_status(canon, detail, task_id=task_id)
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
        elif u.path == "/messages/delete":
            gid = str(data.get("group_id", "") or "").strip() or None
            ids = data.get("ids")
            clear_media = bool(data.get("clear_media", True))
            res = ROOM.delete_messages(ids, group_id=gid, clear_media=clear_media)
            self._json(res, 200 if res.get("ok") else 400)
        elif u.path == "/cancel":
            gid = str(data.get("group_id", "") or "").strip()
            cancelled = ROOM.cancel_group(gid) if gid else ROOM.cancel_all()
            self._json({"ok": True, "cancelled": cancelled})
        elif u.path == "/colors":
            cleaned = ROOM.set_colors(data.get("colors"))
            self._json({"ok": True, "colors": cleaned})
        elif u.path == "/approvals/decide":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.decide_approval(
                str(data.get("account_id", "")).strip(),
                str(data.get("approval_id", "")).strip(),
                str(data.get("decision", "")).strip(),
                always_scope=str(data.get("always_scope", "")).strip(),
                reason=str(data.get("reason", "")).strip(),
            )
            self._json(res, 200 if res.get("ok") else 400)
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
        elif u.path == "/groups/collab":
            if ACCOUNTS is None:
                return self._json({"ok": False, "error": "account manager disabled"}, 503)
            res = ACCOUNTS.update_group_collab(
                str(data.get("group_id", "")).strip(),
                COLLABS,
                main_id=data["main_id"] if "main_id" in data else None,
                backup_id=data["backup_id"] if "backup_id" in data else None,
                backup_ids=data["backup_ids"] if "backup_ids" in data else None,
                parallel_id=data["parallel_id"] if "parallel_id" in data else None,
                node_bindings=data["node_bindings"] if "node_bindings" in data else None,
            )
            self._json(res, 200 if res.get("ok") else 400)
        else:
            self._json({"error": "not found"}, 404)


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
        "--window-size=1320,820",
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
    ap.add_argument("--window", choices=("app",), default="app",
                    help="独立窗口模式：app（Edge/Chrome 无地址栏独立应用窗口）")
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
    CONFIG["port"] = args.port
    CONFIG["stall_timeout"] = max(2, args.stall_timeout)
    CONFIG["claim_timeout"] = max(2, args.claim_timeout)
    if not args.no_history:
        ROOM.configure_history(args.history)
        COLLABS.configure(DEFAULT_COLLABS_PATH)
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
        try:
            proc = launch_app_window(args.port)
            if proc is not None:
                proc.wait()
                return
            print(f"未检测到 Chrome/Edge，中继继续运行，请在浏览器访问 http://127.0.0.1:{args.port}/")
        except Exception as exc:
            print(f"App 独立窗口启动失败（{exc}），中继继续运行，请访问 http://127.0.0.1:{args.port}/")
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
