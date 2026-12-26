#!/usr/bin/env python3
"""Account & headless Muse RPC worker manager (zero third-party dependencies).

Manages multiple Muse accounts, one-click browser login popups with automatic
auth detection, background --headless=new CDP sessions, live session listing /
switching / creation, and direct in-process integration with relay.py's ROOM.
"""
import json
import os
import pathlib
import queue
import re
import shutil
import threading
import time
import uuid

try:
    from .cdp import CDPBrowser, find_browser_executable
except ImportError:
    from cdp import CDPBrowser, find_browser_executable

HERE = pathlib.Path(__file__).resolve().parent
MUSE_RPC_JS = HERE / "muse_rpc.js"
DEFAULT_ACCOUNTS_PATH = HERE / "accounts.json"
LEGACY_AGENTS_PATH = HERE / "agents.json"
WORKER_VERSION = "rpc-cdp-1.0.0"
CHAT_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27,}", re.IGNORECASE)


def _safe_slug(name):
    slug = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", str(name or "").strip()).strip("_")
    return slug or f"acc_{uuid.uuid4().hex[:6]}"


def _js_call(fn_name, *args):
    encoded = ", ".join(json.dumps(a, ensure_ascii=False) for a in args)
    return f"window.__museRpcBridge.{fn_name}({encoded})"


class MuseRpcWorker(threading.Thread):
    """Background --headless=new CDP worker speaking Muse's internal decrypted RPC."""

    def __init__(self, manager, account_id, room, headless=True, browser_pref="auto"):
        super().__init__(daemon=True)
        self.manager = manager
        self.account_id = account_id
        self.room = room
        self.headless = headless
        self.browser_pref = browser_pref
        self.client_id = f"cdp-{uuid.uuid4().hex[:10]}"
        self.stop_event = threading.Event()
        self.browser = None
        self.page = None
        self._page_lock = threading.Lock()
        self._task_q = None
        self._registered_role = ""
        self._active_task_id = ""
        self._active_session_id = ""
        self._task_lock = threading.Lock()
        self._ready_event = threading.Event()

    def _log(self, msg):
        acc = self.manager.get_account_copy(self.account_id)
        label = (acc or {}).get("role") or self.account_id
        print(f"[{label}] {msg}", flush=True)

    def _inject_bridge(self, page):
        src = MUSE_RPC_JS.read_text(encoding="utf-8")
        page.add_init_script(src)
        page.evaluate(src, await_promise=False, timeout=10)

    def _on_bridge_emit(self, payload_str):
        try:
            ev = json.loads(payload_str)
        except Exception:
            return
        if not isinstance(ev, dict) or ev.get("type") != "progress":
            return
        acc = self.manager.get_account_copy(self.account_id)
        if not acc:
            return
        role = acc.get("role") or ""
        if not role:
            return
        tid = str(ev.get("task_id") or "")
        state = str(ev.get("state") or "")
        generating = bool(ev.get("generating"))
        chars = int(ev.get("chars") or 0)
        media_count = int(ev.get("media_count") or 0)
        media_tag = f" + {media_count} 媒体" if media_count else ""
        if state == "sending":
            detail = f"{role} 正在发送消息…"
        elif state == "waiting_start":
            detail = f"{role} 已发送，等待 Muse 响应…"
        elif state == "capturing_media":
            detail = f"{role} 正在下载附件（{chars} 字{media_tag}）…"
        elif state == "waiting_handoff":
            detail = f"{role} 已收到 {chars} 字{media_tag}，等待 [GROUPAI_HANDOFF]…"
        elif state == "generating" and (chars > 0 or media_count > 0):
            detail = f"{role} 思考/调用工具中（已收 {chars} 字{media_tag}）…"
        elif chars > 0 or media_count > 0:
            detail = f"{role} 接收回复中（{chars} 字{media_tag}）…"
        else:
            detail = f"{role} 思考/调用工具中…"
        if self.room.touch_liveness(
            role,
            task_id=tid,
            state=state,
            generating=generating,
            chars=chars,
            media_count=media_count,
        ):
            self.room.set_status(role, detail)

    def sync_room_registration(self):
        """Register or unregister this pool account with ROOM based on worker readiness & online state."""
        acc = self.manager.get_account_copy(self.account_id)
        want_online = bool(
            acc
            and not self.stop_event.is_set()
            and self._ready_event.is_set()
            and acc.get("role")
            and acc.get("status") == "online"
        )
        role = (acc or {}).get("role", "").strip()
        with self._task_lock:
            cur_role = self._registered_role
            cur_q = self._task_q

        if want_online:
            if cur_role and cur_role.lower() != role.lower():
                if cur_q is not None:
                    self.room.unsubscribe_tasks(cur_role, cur_q, client_id=self.client_id)
                self.room.mark_offline(cur_role, client_id=self.client_id)
                cur_role, cur_q = "", None
            if cur_q is None:
                q, canon_role = self.room.subscribe_tasks(role, client_id=self.client_id, version=WORKER_VERSION)
                with self._task_lock:
                    self._task_q = q
                    self._registered_role = canon_role
            else:
                self.room.register(cur_role, version=WORKER_VERSION)
        else:
            if cur_role:
                if cur_q is not None:
                    self.room.unsubscribe_tasks(cur_role, cur_q, client_id=self.client_id)
                self.room.mark_offline(cur_role, client_id=self.client_id)
                with self._task_lock:
                    self._task_q = None
                    self._registered_role = ""

    def eval_rpc(self, fn_name, *args, timeout=30.0):
        with self._page_lock:
            page = self.page
        if page is None or page.closed:
            raise ConnectionError("无头会话尚未就绪或已断开")
        return page.evaluate(_js_call(fn_name, *args), await_promise=True, timeout=timeout)

    def refresh_sessions(self):
        res = self.eval_rpc("listSessions", timeout=20.0) or {}
        sessions = res.get("sessions") or []
        self.manager._update_account_sessions(self.account_id, sessions)
        return sessions

    def create_session(self, title=""):
        res = self.eval_rpc("createSession", title, timeout=20.0) or {}
        if not res.get("session_id"):
            raise RuntimeError("创建会话失败")
        return res

    def ensure_subscribed(self, session_id):
        if not session_id:
            return
        try:
            self.eval_rpc("ensureSubscribed", session_id, timeout=15.0)
        except Exception:
            pass

    def cancel_active_turn(self, target_task_id="", timeout=10.0):
        with self._task_lock:
            tid = self._active_task_id
            sid = self._active_session_id
        if not tid or (target_task_id and target_task_id != tid):
            return
        try:
            self.eval_rpc("cancelTurn", sid, timeout=timeout)
        except Exception:
            pass

    def stop(self):
        self.stop_event.set()
        self.cancel_active_turn(timeout=1.5)
        with self._task_lock:
            cur_role = self._registered_role
            cur_q = self._task_q
            self._registered_role = ""
            self._task_q = None
        if cur_role:
            if cur_q is not None:
                try:
                    self.room.unsubscribe_tasks(cur_role, cur_q, client_id=self.client_id)
                except Exception:
                    pass
            try:
                self.room.mark_offline(cur_role, client_id=self.client_id)
            except Exception:
                pass
        with self._page_lock:
            br = self.browser
            self.browser = None
            self.page = None
        if br is not None:
            br.close()

    def _run_task_thread(self, role, task):
        task_id = task["task_id"]
        prompt = task["prompt"]
        needs_handoff = bool(task.get("queue"))
        acc = self.manager.get_account_copy(self.account_id) or {}
        session_id = str(task.get("session_id") or acc.get("session_id") or "").strip()
        pending_title = self.manager._get_pending_rename(self.account_id, session_id)

        with self._task_lock:
            self._active_task_id = task_id
            self._active_session_id = session_id
        try:
            res = self.eval_rpc(
                "runTurn",
                {
                    "sessionId": session_id,
                    "prompt": prompt,
                    "taskId": task_id,
                    "needsHandoff": needs_handoff,
                    "renameTitle": pending_title,
                },
                timeout=1860.0,
            ) or {}
            if res.get("cancelled"):
                self._log(f"任务 {task_id} 已中断")
                return
            if pending_title:
                self.manager._clear_pending_rename(self.account_id, session_id)
            text = str(res.get("text") or "")
            media = res.get("media") or []
            ok = self.room.deliver_reply(task_id, text=text, media=media)
            if ok and res.get("debug"):
                with self.room.lock:
                    self.room.last_media_debug[self.room.canonical(role)] = res["debug"]
            self._log(f"完成任务 {task_id}（{len(text)} 字，{len(media)} 附件）")
            # Refresh sessions in background if this was a brand-new session
            if pending_title:
                threading.Thread(target=self._safe_refresh_sessions, daemon=True).start()
        except Exception as exc:
            err_msg = str(exc)
            self._log(f"任务 {task_id} 失败：{err_msg}")
            self.room.deliver_reply(task_id, error=err_msg)
        finally:
            with self._task_lock:
                if self._active_task_id == task_id:
                    self._active_task_id = ""
                    self._active_session_id = ""
                q = self._task_q
            if q is not None and not self.stop_event.is_set():
                try:
                    q.put_nowait(("wakeup", {}))
                except Exception:
                    pass

    def _safe_refresh_sessions(self):
        try:
            self.refresh_sessions()
        except Exception:
            pass

    def run(self):
        acc = self.manager.get_account_copy(self.account_id)
        if not acc:
            return
        pdir = pathlib.Path(acc.get("profile_dir") or f"profiles/{self.account_id}")
        if not pdir.is_absolute():
            pdir = self.manager.base_dir / pdir

        self.manager._set_account_status(self.account_id, "connecting", "正在启动无头会话…")
        try:
            br = CDPBrowser(
                profile_dir=pdir,
                browser_pref=self.browser_pref,
                headless=self.headless,
                start_url="https://muse.ai/",
            )
            page = br.start(timeout=25.0)
            with self._page_lock:
                self.browser = br
                self.page = page
            page.add_binding("__museRpcEmit", self._on_bridge_emit)
            self._inject_bridge(page)

            # Wait briefly for page load & SPA hydration
            deadline = time.time() + 30.0
            auth_ok = False
            while time.time() < deadline and not self.stop_event.is_set():
                try:
                    if not page.evaluate("Boolean(window.__museRpcBridge)", await_promise=False, timeout=5):
                        self._inject_bridge(page)
                    auth = page.evaluate(_js_call("checkAuth"), await_promise=True, timeout=8) or {}
                    if auth.get("ok"):
                        auth_ok = True
                        break
                    if auth.get("status") in (401, 403) or (auth.get("outcome") and auth.get("outcome") != "validated"):
                        break
                except Exception:
                    pass
                time.sleep(0.8)

            if self.stop_event.is_set():
                return

            if not auth_ok:
                self._log("登录态已失效，等待用户在中继页点击重登")
                self.manager._set_account_status(self.account_id, "expired", "登录已过期，请点击重登")
                return

            try:
                page.evaluate(_js_call("wakeVm"), await_promise=True, timeout=8)
            except Exception:
                pass

            ready = page.evaluate(_js_call("ensureReady", 28000), await_promise=True, timeout=32) or {}
            if not ready.get("ok"):
                self._log(f"Muse 网关未就绪：{ready}")
                self.manager._set_account_status(self.account_id, "error", "Muse 网关连接超时，可点击重连")
                return

            # Fetch identity & session list
            role_name = ""
            try:
                ident = page.evaluate(_js_call("getIdentity"), await_promise=True, timeout=15) or {}
                role_name = str(ident.get("name") or ident.get("vmName") or "").strip()
            except Exception:
                pass
            sessions = []
            try:
                sres = page.evaluate(_js_call("listSessions"), await_promise=True, timeout=20) or {}
                sessions = sres.get("sessions") or []
            except Exception as exc:
                self._log(f"获取会话列表失败：{exc}")

            self.manager._on_worker_ready(self.account_id, role_name=role_name, sessions=sessions)
            self._ready_event.set()
            self.sync_room_registration()

            acc_now = self.manager.get_account_copy(self.account_id) or {}
            if acc_now.get("session_id"):
                self.ensure_subscribed(acc_now["session_id"])

            self._log(f"内部 RPC 通道就绪（共 {len(sessions)} 个会话）")

            # Main event loop: handle ROOM wakeups/cancels and keep online heartbeat fresh
            last_hb = time.time()
            while not self.stop_event.is_set():
                if not br.is_alive():
                    reattached = False
                    if br.has_process():
                        new_page = br.reattach_page()
                        if new_page is not None:
                            try:
                                new_page.add_binding("__museRpcEmit", self._on_bridge_emit)
                                self._inject_bridge(new_page)
                                with self._page_lock:
                                    self.page = new_page
                                page = new_page
                                reattached = True
                                self._log("页面目标已自动重附着并恢复内部 RPC 通道")
                            except Exception:
                                reattached = False
                    if not reattached:
                        self._log("无头浏览器进程意外退出")
                        self.manager._set_account_status(self.account_id, "error", "后台会话意外断开")
                        break

                with self._task_lock:
                    q = self._task_q
                    role = self._registered_role

                if q is not None and role:
                    try:
                        ev_name, ev_data = q.get(timeout=1.5)
                        if ev_name == "cancel":
                            tid = str((ev_data or {}).get("task_id") or "")
                            threading.Thread(
                                target=self.cancel_active_turn, args=(tid,), daemon=True
                            ).start()
                        elif ev_name in ("wakeup", "ready"):
                            self._maybe_claim_task(role)
                    except queue.Empty:
                        pass
                    now = time.time()
                    if now - last_hb >= 5.0:
                        last_hb = now
                        self.room.register(role, version=WORKER_VERSION)
                        self._maybe_claim_task(role)
                else:
                    time.sleep(0.5)
        except Exception as exc:
            if not self.stop_event.is_set():
                self._log(f"无头托管异常：{exc}")
                self.manager._set_account_status(self.account_id, "error", f"启动失败：{exc}")
        finally:
            self._ready_event.clear()
            self.stop()

    def _maybe_claim_task(self, role):
        with self._task_lock:
            if self._active_task_id:
                return
        task = self.room.next_task(role, client_id=self.client_id, version=WORKER_VERSION)
        if task:
            with self._task_lock:
                self._active_task_id = task["task_id"]
            self._log(f"接到任务 {task['task_id']}（identity={task.get('identity')}）")
            threading.Thread(
                target=self._run_task_thread, args=(role, task), daemon=True
            ).start()


class AccountManager:
    """Manages Muse accounts, interactive login popups, sessions, and headless RPC workers."""

    def __init__(self, room, config_path=None, headless=True, browser_pref="auto"):
        self.room = room
        self.config_path = pathlib.Path(config_path or DEFAULT_ACCOUNTS_PATH).resolve()
        self.base_dir = self.config_path.parent
        self.headless = headless
        self.browser_pref = browser_pref
        self._lock = threading.RLock()
        self._accounts = {}         # account_id -> dict
        self._order = []            # [account_id]
        self._groups = {}           # group_id -> {id, name, members: [{account_id, session_id, session_title}]}
        self._group_order = []      # [group_id]
        self._workers = {}          # account_id -> MuseRpcWorker
        self._login_lock = threading.Lock()
        self._login_state = {
            "active": False,
            "account_id": "",
            "status": "",
            "error": "",
        }
        self._login_browser = None
        self._login_cancel = threading.Event()
        self._load_config()

    def _ensure_default_group_locked(self, migrate_accounts=False):
        if self._group_order:
            return
        members = []
        if migrate_accounts:
            for aid in self._order:
                acc = self._accounts.get(aid)
                if not acc or not acc.get("active", True):
                    continue
                sid = str(acc.get("session_id") or "").strip()
                if not sid:
                    continue
                members.append({
                    "account_id": aid,
                    "session_id": sid,
                    "session_title": str(acc.get("session_title") or sid[:8]),
                })
        self._groups["default"] = {
            "id": "default",
            "name": "默认群聊",
            "members": members,
        }
        self._group_order.append("default")

    def _load_config(self):
        if self.config_path.is_file():
            try:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                self.browser_pref = data.get("browser") or self.browser_pref
                for raw in data.get("accounts") or []:
                    if not isinstance(raw, dict) or not raw.get("id"):
                        continue
                    aid = str(raw["id"])
                    raw_pr = raw.get("pending_renames")
                    pending_renames = dict(raw_pr) if isinstance(raw_pr, dict) else {}
                    legacy_pr = str(raw.get("pending_rename_title") or "").strip()
                    sid0 = str(raw.get("session_id") or "").strip()
                    if legacy_pr and sid0 and sid0 not in pending_renames:
                        pending_renames[sid0] = legacy_pr
                    acc = {
                        "id": aid,
                        "role": str(raw.get("role") or aid).strip(),
                        "profile_dir": str(raw.get("profile_dir") or f"profiles/{_safe_slug(aid)}"),
                        "session_id": sid0,
                        "session_title": str(raw.get("session_title") or "").strip(),
                        "pending_rename_title": legacy_pr,
                        "pending_renames": pending_renames,
                        "active": bool(raw.get("active", True)),
                        "status": "offline",
                        "status_detail": "",
                        "sessions": list(raw.get("sessions") or []),
                    }
                    self._accounts[aid] = acc
                    self._order.append(aid)

                if "groups" in data and isinstance(data.get("groups"), list):
                    for raw_g in data["groups"]:
                        if not isinstance(raw_g, dict) or not raw_g.get("id"):
                            continue
                        gid = str(raw_g["id"]).strip()
                        if not gid or gid in self._groups:
                            continue
                        seen_aids = set()
                        members = []
                        for m in raw_g.get("members") or []:
                            if not isinstance(m, dict):
                                continue
                            maid = str(m.get("account_id") or "").strip()
                            msid = str(m.get("session_id") or "").strip()
                            if not maid or not msid or maid not in self._accounts or maid in seen_aids:
                                continue
                            seen_aids.add(maid)
                            members.append({
                                "account_id": maid,
                                "session_id": msid,
                                "session_title": str(m.get("session_title") or msid[:8]).strip(),
                            })
                        self._groups[gid] = {
                            "id": gid,
                            "name": str(raw_g.get("name") or "未命名群聊").strip() or "未命名群聊",
                            "members": members,
                        }
                        self._group_order.append(gid)
                else:
                    # First upgrade from pre-groups accounts.json -> auto-migrate active accounts into default group
                    self._ensure_default_group_locked(migrate_accounts=True)
                    if self._accounts:
                        self._save_config()
                return
            except Exception:
                pass

        # Auto-migrate legacy headless/agents.json if present
        legacy = self.base_dir / "agents.json"
        if legacy.is_file():
            try:
                old = json.loads(legacy.read_text(encoding="utf-8"))
                for ag in old.get("agents") or []:
                    role = str(ag.get("role") or "").strip()
                    if not role:
                        continue
                    aid = f"acc_{_safe_slug(role)}"
                    url = str(ag.get("side_chat_url") or "")
                    m = CHAT_UUID_RE.search(url)
                    sid = m.group(0) if m else ""
                    acc = {
                        "id": aid,
                        "role": role,
                        "profile_dir": str(ag.get("profile_dir") or f"profiles/{_safe_slug(role)}"),
                        "session_id": sid,
                        "session_title": "已迁移旁路会话" if sid else "",
                        "pending_rename_title": "",
                        "pending_renames": {},
                        "active": True,
                        "status": "offline",
                        "status_detail": "",
                        "sessions": [],
                    }
                    self._accounts[aid] = acc
                    self._order.append(aid)
                if self._accounts:
                    self._ensure_default_group_locked(migrate_accounts=True)
                    self._save_config()
                    return
            except Exception:
                pass

        self._ensure_default_group_locked(migrate_accounts=False)

    def _save_config(self):
        with self._lock:
            payload = {
                "browser": self.browser_pref,
                "accounts": [
                    {
                        "id": self._accounts[aid]["id"],
                        "role": self._accounts[aid]["role"],
                        "profile_dir": self._accounts[aid]["profile_dir"],
                        "session_id": self._accounts[aid]["session_id"],
                        "session_title": self._accounts[aid]["session_title"],
                        "pending_rename_title": self._accounts[aid].get("pending_rename_title", ""),
                        "pending_renames": dict(self._accounts[aid].get("pending_renames") or {}),
                        "active": self._accounts[aid]["active"],
                        "sessions": self._accounts[aid].get("sessions", [])[:50],
                    }
                    for aid in self._order
                    if aid in self._accounts
                ],
                "groups": [
                    {
                        "id": self._groups[gid]["id"],
                        "name": self._groups[gid]["name"],
                        "members": [dict(m) for m in self._groups[gid].get("members", [])],
                    }
                    for gid in self._group_order
                    if gid in self._groups
                ],
            }
        try:
            os.makedirs(self.base_dir, exist_ok=True)
            tmp = f"{self.config_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, self.config_path)
        except Exception:
            pass

    def _enrich_group_locked(self, grp):
        enriched_members = []
        for m in grp.get("members") or []:
            aid = m.get("account_id", "")
            sid = m.get("session_id", "")
            acc = self._accounts.get(aid)
            if not acc:
                continue
            stitle = m.get("session_title") or ""
            for s in acc.get("sessions") or []:
                if s.get("session_id") == sid and (s.get("title") or s.get("snippet")):
                    stitle = s.get("title") or s.get("snippet")
                    break
            enriched_members.append({
                "account_id": aid,
                "role": acc.get("role") or aid,
                "status": acc.get("status") or "offline",
                "session_id": sid,
                "session_title": stitle or sid[:8],
            })
        return {
            "id": grp["id"],
            "name": grp["name"],
            "members": enriched_members,
        }

    def snapshot(self):
        with self._lock:
            items = [dict(self._accounts[aid]) for aid in self._order if aid in self._accounts]
            groups = [self._enrich_group_locked(self._groups[gid]) for gid in self._group_order if gid in self._groups]
            login = dict(self._login_state)
        return {"accounts": items, "groups": groups, "login": login}

    def list_groups(self):
        with self._lock:
            return [self._enrich_group_locked(self._groups[gid]) for gid in self._group_order if gid in self._groups]

    def get_group_copy(self, group_id):
        with self._lock:
            grp = self._groups.get(group_id)
            return self._enrich_group_locked(grp) if grp else None

    def get_group_members_runtime(self, group_id):
        """Return runtime routing list for orchestrate(): [{account_id, role, session_id, session_title, online}]."""
        with self._lock:
            grp = self._groups.get(group_id)
            if not grp:
                return None
            online_map = {}
            if hasattr(self.room, "online_roles"):
                online_map = {r.lower(): r for r in self.room.online_roles()}
            out = []
            for m in grp.get("members") or []:
                aid = m["account_id"]
                acc = self._accounts.get(aid)
                if not acc:
                    continue
                role = (acc.get("role") or aid).strip()
                canon = online_map.get(role.lower(), role)
                is_on = (role.lower() in online_map) and (acc.get("status") == "online")
                out.append({
                    "account_id": aid,
                    "role": canon,
                    "session_id": m["session_id"],
                    "session_title": m.get("session_title") or m["session_id"][:8],
                    "online": is_on,
                })
            return out

    def _broadcast(self):
        if hasattr(self.room, "broadcast_accounts"):
            self.room.broadcast_accounts(self.snapshot())

    def get_account_copy(self, account_id):
        with self._lock:
            acc = self._accounts.get(account_id)
            return dict(acc) if acc else None

    def _set_account_status(self, account_id, status, detail=""):
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return
            acc["status"] = status
            acc["status_detail"] = detail
        self._broadcast()

    def _get_pending_rename(self, account_id, session_id):
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return ""
            pr = acc.get("pending_renames") or {}
            if session_id and session_id in pr:
                return str(pr[session_id] or "").strip()
            if session_id and session_id == acc.get("session_id"):
                return str(acc.get("pending_rename_title") or "").strip()
            return ""

    def _clear_pending_rename(self, account_id, session_id=""):
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return
            pr = acc.get("pending_renames")
            if isinstance(pr, dict) and session_id:
                pr.pop(session_id, None)
            if not session_id or session_id == acc.get("session_id"):
                acc["pending_rename_title"] = ""
        self._save_config()

    def _unique_role_locked(self, desired, exclude_aid=""):
        base = (desired or "").strip() or "Muse"
        existing = {
            a["role"].lower()
            for aid, a in self._accounts.items()
            if aid != exclude_aid and a.get("role")
        }
        if base.lower() not in existing:
            return base
        for i in range(2, 100):
            cand = f"{base}_{i}"
            if cand.lower() not in existing:
                return cand
        return f"{base}_{uuid.uuid4().hex[:4]}"

    def _on_worker_ready(self, account_id, role_name="", sessions=None):
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return
            if role_name and (
                not acc.get("role")
                or acc["role"].startswith("acc_")
                or acc["role"] == "Muse"
                or acc["role"].startswith("Muse_")
            ):
                acc["role"] = self._unique_role_locked(role_name, exclude_aid=account_id)
            if sessions is not None:
                self._merge_sessions_locked(acc, sessions)
            acc["status"] = "online"
            acc["status_detail"] = ""
        self._save_config()
        self._broadcast()

    def _merge_sessions_locked(self, acc, sessions):
        # Preserve any newly created (not-yet-messaged) selected session in the list
        merged = list(sessions)
        cur_sid = acc.get("session_id") or ""
        if cur_sid and not any(s.get("session_id") == cur_sid for s in merged):
            merged.insert(0, {
                "session_id": cur_sid,
                "title": acc.get("session_title") or "新建群聊会话",
                "snippet": "（待发送首条消息）",
                "is_primary": False,
                "is_thread": True,
                "can_send_messages": True,
                "updated_at_ms": int(time.time() * 1000),
            })
        acc["sessions"] = merged
        if not cur_sid and merged:
            # Prefer a writable non-primary thread if one exists so main chat stays clean
            writable = [s for s in merged if s.get("can_send_messages", True)]
            non_primary = [s for s in writable if not s.get("is_primary")]
            chosen = non_primary[0] if non_primary else (writable[0] if writable else None)
            if chosen:
                acc["session_id"] = chosen["session_id"]
                acc["session_title"] = chosen.get("title") or chosen.get("snippet") or chosen["session_id"][:8]
        elif cur_sid:
            for s in merged:
                if s.get("session_id") == cur_sid and s.get("title"):
                    acc["session_title"] = s["title"]
                    break

    def _update_account_sessions(self, account_id, sessions):
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return
            self._merge_sessions_locked(acc, sessions)
        self._save_config()
        self._broadcast()

    def start_all(self):
        with self._lock:
            aids = list(self._order)
        for aid in aids:
            self.start_worker(aid)

    def start_worker(self, account_id):
        with self._lock:
            if account_id not in self._accounts:
                return False
            old = self._workers.pop(account_id, None)
        if old is not None:
            old.stop()
        w = MuseRpcWorker(
            manager=self,
            account_id=account_id,
            room=self.room,
            headless=self.headless,
            browser_pref=self.browser_pref,
        )
        with self._lock:
            self._workers[account_id] = w
        w.start()
        return True

    def stop_worker(self, account_id):
        with self._lock:
            w = self._workers.pop(account_id, None)
        if w is not None:
            w.stop()
            w.join(timeout=4.0)

    def stop_all(self):
        self.cancel_login()
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        stop_threads = []
        for w in workers:
            t = threading.Thread(target=w.stop, daemon=True)
            t.start()
            stop_threads.append(t)
        for t in stop_threads:
            t.join(timeout=3.0)
        for w in workers:
            w.join(timeout=2.0)

    def start_login(self, account_id="", role_hint=""):
        """Launch a visible Chrome/Edge window for interactive Muse login and auto-detect completion."""
        if not find_browser_executable(self.browser_pref):
            return {"ok": False, "error": "未找到本机 Google Chrome 或 Microsoft Edge"}
        with self._login_lock:
            if self._login_state["active"]:
                return {"ok": False, "error": "已有登录窗口正在进行中，请先完成或取消当前登录"}
            self._login_cancel.clear()
            self._login_state = {
                "active": True,
                "account_id": account_id,
                "status": "正在打开 Muse 登录窗口…",
                "error": "",
            }
        self._broadcast()
        threading.Thread(
            target=self._login_flow,
            args=(account_id, role_hint),
            daemon=True,
        ).start()
        return {"ok": True}

    def cancel_login(self):
        self._login_cancel.set()
        br = self._login_browser
        if br is not None:
            try:
                br.close()
            except Exception:
                pass
        with self._login_lock:
            was = self._login_state["active"]
            self._login_state = {"active": False, "account_id": "", "status": "", "error": ""}
        if was:
            self._broadcast()
        return was

    def _set_login_status(self, status, error="", active=True):
        with self._login_lock:
            self._login_state["active"] = active
            self._login_state["status"] = status
            self._login_state["error"] = error
        self._broadcast()

    def _login_flow(self, account_id="", role_hint=""):
        is_new = not bool(account_id and account_id in self._accounts)
        if is_new:
            aid = f"acc_{uuid.uuid4().hex[:8]}"
            pdir = self.base_dir / "profiles" / aid
        else:
            aid = account_id
            self.stop_worker(aid)
            acc = self.get_account_copy(aid)
            pdir = pathlib.Path(acc["profile_dir"])
            if not pdir.is_absolute():
                pdir = self.base_dir / pdir

        br = None
        saved_account = False
        try:
            br = CDPBrowser(
                profile_dir=pdir,
                browser_pref=self.browser_pref,
                headless=False,
                start_url="https://muse.ai/",
            )
            self._login_browser = br
            page = br.start(timeout=25.0)
            src = MUSE_RPC_JS.read_text(encoding="utf-8")
            try:
                page.add_init_script(src)
                page.evaluate(src, await_promise=False, timeout=8)
            except Exception:
                pass

            self._set_login_status("请在弹出的浏览器窗口中登录 Muse，登录完成后将自动保存并关闭窗口…")

            deadline = time.time() + 300.0
            logged_in = False
            while time.time() < deadline and not self._login_cancel.is_set():
                if not br.has_process():
                    self._set_login_status("", error="登录窗口已关闭，未完成登录", active=False)
                    return
                # Re-attach automatically if OAuth redirect / new tab closed or replaced the initial page target
                if page is None or page.closed:
                    page = br.reattach_page()
                    if page is None:
                        time.sleep(0.8)
                        continue
                    try:
                        page.add_init_script(src)
                    except Exception:
                        pass
                try:
                    cur_url = str(page.evaluate("location.href", await_promise=False, timeout=4) or "")
                    if not cur_url.startswith("https://muse.ai"):
                        # Check if another tab in this login browser has returned to muse.ai
                        reattached = br.reattach_page()
                        if reattached is not None and reattached is not page:
                            page = reattached
                            try:
                                page.add_init_script(src)
                            except Exception:
                                pass
                            cur_url = str(page.evaluate("location.href", await_promise=False, timeout=4) or "")
                    if cur_url.startswith("https://muse.ai"):
                        if not page.evaluate("Boolean(window.__museRpcBridge)", await_promise=False, timeout=4):
                            page.evaluate(src, await_promise=False, timeout=5)
                        auth = page.evaluate(_js_call("checkAuth"), await_promise=True, timeout=6) or {}
                        if auth.get("ok"):
                            logged_in = True
                            break
                except Exception:
                    pass
                time.sleep(1.2)

            if self._login_cancel.is_set():
                self._set_login_status("", error="", active=False)
                return
            if not logged_in:
                self._set_login_status("", error="登录超时（超过 5 分钟）", active=False)
                return

            self._set_login_status("登录成功！正在读取角色信息与会话列表…")
            try:
                page.evaluate(_js_call("wakeVm"), await_promise=True, timeout=8)
            except Exception:
                pass
            ready = page.evaluate(_js_call("ensureReady", 25000), await_promise=True, timeout=28) or {}
            role_name = role_hint.strip()
            sessions = []
            if ready.get("ok"):
                if not role_name:
                    try:
                        ident = page.evaluate(_js_call("getIdentity"), await_promise=True, timeout=15) or {}
                        role_name = str(ident.get("name") or ident.get("vmName") or "").strip()
                    except Exception:
                        pass
                try:
                    sres = page.evaluate(_js_call("listSessions"), await_promise=True, timeout=20) or {}
                    sessions = sres.get("sessions") or []
                except Exception:
                    pass

            # Close visible login window cleanly BEFORE launching headless worker on the same profile_dir
            br.close()
            br = None
            self._login_browser = None
            time.sleep(0.5)

            with self._lock:
                if is_new:
                    final_role = self._unique_role_locked(role_name or f"Muse_{aid[-4:]}")
                    acc = {
                        "id": aid,
                        "role": final_role,
                        "profile_dir": f"profiles/{aid}",
                        "session_id": "",
                        "session_title": "",
                        "pending_rename_title": "",
                        "pending_renames": {},
                        "active": True,
                        "status": "connecting",
                        "status_detail": "正在后台无头上线…",
                        "sessions": [],
                    }
                    self._merge_sessions_locked(acc, sessions)
                    self._accounts[aid] = acc
                    self._order.append(aid)
                else:
                    acc = self._accounts[aid]
                    if role_name and (
                        not acc.get("role")
                        or acc["role"].startswith("acc_")
                        or acc["role"].startswith("Muse_")
                    ):
                        acc["role"] = self._unique_role_locked(role_name, exclude_aid=aid)
                    self._merge_sessions_locked(acc, sessions)
                    acc["status"] = "connecting"
                    acc["status_detail"] = "正在后台无头上线…"

            saved_account = True
            self._save_config()
            self._set_login_status("", error="", active=False)
            self.start_worker(aid)
        except Exception as exc:
            self._set_login_status("", error=f"登录过程出错：{exc}", active=False)
        finally:
            if br is not None:
                try:
                    br.close()
                except Exception:
                    pass
            self._login_browser = None
            # Clean up orphan profile dir created for an unfinished/cancelled new-account login
            pdir_res = pdir.resolve()
            base_res = self.base_dir.resolve()
            if is_new and not saved_account and pdir_res.is_dir() and base_res in pdir_res.parents:
                time.sleep(0.2)
                shutil.rmtree(pdir_res, ignore_errors=True)

    def select_session(self, account_id, session_id, title=""):
        session_id = str(session_id or "").strip()
        if not session_id:
            return {"ok": False, "error": "session_id required"}
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return {"ok": False, "error": "account not found"}
            found_title = title.strip()
            for s in acc.get("sessions") or []:
                if s.get("session_id") == session_id:
                    if s.get("can_send_messages") is False:
                        return {"ok": False, "error": "该会话为只读会话（无法发送消息），请选择其他会话"}
                    if not found_title:
                        found_title = s.get("title") or s.get("snippet") or session_id[:8]
                    break
            acc["session_id"] = session_id
            acc["session_title"] = found_title or session_id[:8]
            acc["pending_rename_title"] = ""
            worker = self._workers.get(account_id)
        self._save_config()
        if worker is not None:
            threading.Thread(target=worker.ensure_subscribed, args=(session_id,), daemon=True).start()
            worker.sync_room_registration()
        self._broadcast()
        return {"ok": True, "account": self.get_account_copy(account_id)}

    def create_session(self, account_id, title=""):
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return {"ok": False, "error": "account not found"}
            worker = self._workers.get(account_id)
        clean_title = str(title or "").strip() or f"群聊旁路 {time.strftime('%m-%d %H:%M')}"
        if worker is not None and worker._ready_event.is_set():
            try:
                created = worker.create_session(clean_title)
                sid = created["session_id"]
            except Exception as exc:
                return {"ok": False, "error": f"创建会话失败：{exc}"}
        else:
            sid = str(uuid.uuid4())
        entry = {
            "session_id": sid,
            "title": clean_title,
            "snippet": "（新建会话，待发送首条消息）",
            "is_primary": False,
            "is_thread": True,
            "can_send_messages": True,
            "updated_at_ms": int(time.time() * 1000),
        }
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return {"ok": False, "error": "account not found"}
            acc["session_id"] = sid
            acc["session_title"] = clean_title
            acc["pending_rename_title"] = clean_title
            pr = acc.setdefault("pending_renames", {})
            if isinstance(pr, dict):
                pr[sid] = clean_title
            acc["sessions"] = [entry] + [s for s in acc.get("sessions", []) if s.get("session_id") != sid]
        self._save_config()
        if worker is not None:
            worker.sync_room_registration()
        self._broadcast()
        return {"ok": True, "session": entry, "account": self.get_account_copy(account_id)}

    def set_active(self, account_id, active):
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return {"ok": False, "error": "account not found"}
            acc["active"] = bool(active)
            worker = self._workers.get(account_id)
        self._save_config()
        if worker is not None:
            worker.sync_room_registration()
        self._broadcast()
        return {"ok": True, "account": self.get_account_copy(account_id)}

    def rename_role(self, account_id, new_role):
        new_role = str(new_role or "").strip()
        if not new_role:
            return {"ok": False, "error": "role required"}
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return {"ok": False, "error": "account not found"}
            acc["role"] = self._unique_role_locked(new_role, exclude_aid=account_id)
            worker = self._workers.get(account_id)
        self._save_config()
        if worker is not None:
            worker.sync_room_registration()
        self._broadcast()
        return {"ok": True, "account": self.get_account_copy(account_id)}

    def refresh_sessions(self, account_id):
        with self._lock:
            if account_id not in self._accounts:
                return {"ok": False, "error": "account not found"}
            worker = self._workers.get(account_id)
        if worker is None or not worker._ready_event.is_set():
            self.start_worker(account_id)
            return {"ok": True, "reconnecting": True}
        try:
            sessions = worker.refresh_sessions()
            return {"ok": True, "sessions": sessions}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def remove_account(self, account_id, delete_profile=False):
        self.stop_worker(account_id)
        with self._lock:
            acc = self._accounts.pop(account_id, None)
            if account_id in self._order:
                self._order.remove(account_id)
            for grp in self._groups.values():
                grp["members"] = [m for m in grp.get("members", []) if m.get("account_id") != account_id]
        if not acc:
            return {"ok": False, "error": "account not found"}
        self._save_config()
        if delete_profile and acc.get("profile_dir"):
            pdir = pathlib.Path(acc["profile_dir"])
            if not pdir.is_absolute():
                pdir = self.base_dir / pdir
            pdir_res = pdir.resolve()
            base_res = self.base_dir.resolve()
            if pdir_res.is_dir() and base_res in pdir_res.parents:
                shutil.rmtree(pdir_res, ignore_errors=True)
        self._broadcast()
        return {"ok": True}

    # --- Group Chat Management (each group has unique account_id constraint) ---

    def create_group(self, name=""):
        clean = str(name or "").strip()
        with self._lock:
            if not clean:
                clean = f"群聊 {len(self._group_order) + 1}"
            gid = f"grp_{uuid.uuid4().hex[:8]}"
            self._groups[gid] = {
                "id": gid,
                "name": clean,
                "members": [],
            }
            self._group_order.append(gid)
            grp_copy = self._enrich_group_locked(self._groups[gid])
        self._save_config()
        self._broadcast()
        return {"ok": True, "group": grp_copy}

    def rename_group(self, group_id, name):
        gid = str(group_id or "").strip()
        clean = str(name or "").strip()
        if not gid:
            return {"ok": False, "error": "group_id required"}
        if not clean:
            return {"ok": False, "error": "群聊名称不能为空"}
        with self._lock:
            grp = self._groups.get(gid)
            if not grp:
                return {"ok": False, "error": "群聊不存在"}
            grp["name"] = clean
            grp_copy = self._enrich_group_locked(grp)
        self._save_config()
        self._broadcast()
        return {"ok": True, "group": grp_copy}

    def delete_group(self, group_id):
        gid = str(group_id or "").strip()
        if not gid:
            return {"ok": False, "error": "group_id required"}
        with self._lock:
            grp = self._groups.pop(gid, None)
            if gid in self._group_order:
                self._group_order.remove(gid)
        if not grp:
            return {"ok": False, "error": "群聊不存在"}
        if hasattr(self.room, "cancel_group"):
            self.room.cancel_group(gid)
        if hasattr(self.room, "delete_group_history"):
            self.room.delete_group_history(gid)
        self._save_config()
        self._broadcast()
        return {"ok": True}

    def add_group_member(self, group_id, account_id, session_id="", title=""):
        gid = str(group_id or "").strip()
        aid = str(account_id or "").strip()
        sid = str(session_id or "").strip()
        if not gid or not aid:
            return {"ok": False, "error": "group_id 与 account_id 不能为空"}
        with self._lock:
            grp = self._groups.get(gid)
            if not grp:
                return {"ok": False, "error": "群聊不存在"}
            acc = self._accounts.get(aid)
            if not acc:
                return {"ok": False, "error": "账号不存在于号池中"}
            # Hard constraint: prohibit adding multiple sessions of the same account to one group
            if any(m.get("account_id") == aid for m in grp.get("members", [])):
                return {
                    "ok": False,
                    "error": f"账号 @{acc.get('role') or aid} 已在该群聊中，禁止添加同一账号的不同会话",
                }
            if not sid:
                # Fall back to account's default writable session
                for s in acc.get("sessions") or []:
                    if s.get("session_id") == acc.get("session_id") and s.get("can_send_messages", True):
                        sid = s["session_id"]
                        break
                if not sid:
                    for s in acc.get("sessions") or []:
                        if s.get("can_send_messages", True) and s.get("session_id"):
                            sid = s["session_id"]
                            break
                if not sid:
                    sid = str(acc.get("session_id") or "").strip()
            if not sid:
                return {"ok": False, "error": "请先为该账号选择或创建一个可发送消息的会话"}
            found_title = str(title or "").strip()
            for s in acc.get("sessions") or []:
                if s.get("session_id") == sid:
                    if s.get("can_send_messages") is False:
                        return {"ok": False, "error": "该会话为只读会话（无法发送消息），请选择其他会话"}
                    if not found_title:
                        found_title = s.get("title") or s.get("snippet") or sid[:8]
                    break
            grp["members"].append({
                "account_id": aid,
                "session_id": sid,
                "session_title": found_title or sid[:8],
            })
            grp_copy = self._enrich_group_locked(grp)
            worker = self._workers.get(aid)
        self._save_config()
        if worker is not None:
            threading.Thread(target=worker.ensure_subscribed, args=(sid,), daemon=True).start()
            worker.sync_room_registration()
        self._broadcast()
        return {"ok": True, "group": grp_copy}

    def update_group_member(self, group_id, account_id, session_id, title=""):
        gid = str(group_id or "").strip()
        aid = str(account_id or "").strip()
        sid = str(session_id or "").strip()
        if not gid or not aid or not sid:
            return {"ok": False, "error": "group_id、account_id 与 session_id 不能为空"}
        with self._lock:
            grp = self._groups.get(gid)
            if not grp:
                return {"ok": False, "error": "群聊不存在"}
            acc = self._accounts.get(aid)
            if not acc:
                return {"ok": False, "error": "账号不存在于号池中"}
            target = next((m for m in grp.get("members", []) if m.get("account_id") == aid), None)
            if target is None:
                return {"ok": False, "error": "该账号不在当前群聊中"}
            found_title = str(title or "").strip()
            for s in acc.get("sessions") or []:
                if s.get("session_id") == sid:
                    if s.get("can_send_messages") is False:
                        return {"ok": False, "error": "该会话为只读会话（无法发送消息），请选择其他会话"}
                    if not found_title:
                        found_title = s.get("title") or s.get("snippet") or sid[:8]
                    break
            target["session_id"] = sid
            target["session_title"] = found_title or sid[:8]
            grp_copy = self._enrich_group_locked(grp)
            worker = self._workers.get(aid)
        self._save_config()
        if worker is not None:
            threading.Thread(target=worker.ensure_subscribed, args=(sid,), daemon=True).start()
        self._broadcast()
        return {"ok": True, "group": grp_copy}

    def remove_group_member(self, group_id, account_id):
        gid = str(group_id or "").strip()
        aid = str(account_id or "").strip()
        if not gid or not aid:
            return {"ok": False, "error": "group_id 与 account_id 不能为空"}
        with self._lock:
            grp = self._groups.get(gid)
            if not grp:
                return {"ok": False, "error": "群聊不存在"}
            before = len(grp.get("members", []))
            grp["members"] = [m for m in grp.get("members", []) if m.get("account_id") != aid]
            if len(grp["members"]) == before:
                return {"ok": False, "error": "该账号不在当前群聊中"}
            grp_copy = self._enrich_group_locked(grp)
        self._save_config()
        self._broadcast()
        return {"ok": True, "group": grp_copy}
