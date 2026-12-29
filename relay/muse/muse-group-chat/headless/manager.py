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
        self._active_tasks = {}     # task_id -> session_id (allows concurrent multi-session turns)
        self._active_task_tags = {} # task_id -> expected block start_tag
        self._task_lock = threading.Lock()
        self._reg_lock = threading.Lock()
        self._recover_lock = threading.Lock()
        self._recovering = threading.Event()
        self._keepalive_busy = False
        self._watch_poll_busy = False
        self._idle_fail_streak = 0
        self._ready_event = threading.Event()

    def _log(self, msg):
        acc = self.manager.get_account_copy(self.account_id)
        label = (acc or {}).get("role") or self.account_id
        print(f"[{label}] {msg}", flush=True)

    def _inject_bridge(self, page, add_init=True):
        src = MUSE_RPC_JS.read_text(encoding="utf-8")
        if add_init:
            page.add_init_script(src)
        page.evaluate(src, await_promise=False, timeout=10)

    def _on_bridge_emit(self, payload_str):
        try:
            ev = json.loads(payload_str)
        except Exception:
            return
        if not isinstance(ev, dict):
            return
        acc = self.manager.get_account_copy(self.account_id)
        if not acc:
            return
        role = acc.get("role") or ""
        ev_type = ev.get("type")
        if ev_type == "approvals":
            pending = ev.get("pending")
            if isinstance(pending, list):
                self._publish_approvals(pending, role=role)
            return
        if ev_type == "cursor":
            sid = str(ev.get("session_id") or "").strip()
            gid = str(ev.get("group_id") or "").strip() or self.manager.find_group_for_session(self.account_id, sid)
            seq = ev.get("seq") or 0
            if sid and seq and hasattr(self.room, "advance_session_cursor"):
                self.room.advance_session_cursor(self.account_id, sid, seq, group_id=gid)
            return
        if ev_type == "bubble":
            if not role:
                return
            tid = str(ev.get("task_id") or "").strip()
            sid = str(ev.get("session_id") or "").strip()
            txt = str(ev.get("text") or "")
            med = ev.get("media") if isinstance(ev.get("media"), list) else []
            opts = ev.get("options") if isinstance(ev.get("options"), list) else []
            src = str(ev.get("source_id") or "").strip()
            seq = ev.get("seq") or 0
            oms = ev.get("occurred_at_ms") or 0
            if hasattr(self.room, "deliver_bubble"):
                self.room.deliver_bubble(
                    tid,
                    text=txt,
                    media=med,
                    options=opts,
                    source_id=src,
                    seq=seq,
                    account_id=self.account_id,
                    session_id=sid,
                    occurred_at_ms=oms,
                )
            return
        if ev_type == "proactive":
            if not role:
                return
            sid = str(ev.get("session_id") or "").strip()
            gid = self.manager.find_group_for_session(self.account_id, sid)
            if not gid:
                return
            txt = str(ev.get("text") or "")
            med = ev.get("media") if isinstance(ev.get("media"), list) else []
            opts = ev.get("options") if isinstance(ev.get("options"), list) else []
            src = str(ev.get("source_id") or "").strip()
            seq = ev.get("seq") or 0
            oms = ev.get("occurred_at_ms") or 0
            if hasattr(self.room, "deliver_proactive_message"):
                delivered = self.room.deliver_proactive_message(
                    role,
                    gid,
                    text=txt,
                    media=med,
                    options=opts,
                    source_id=src,
                    seq=seq,
                    account_id=self.account_id,
                    session_id=sid,
                    occurred_at_ms=oms,
                )
                if delivered:
                    tag = "离线补拉" if ev.get("catchup") else "主动消息"
                    self._log(f"收到{tag}（session={sid[:8]}, seq={seq}, {len(txt)} 字, {len(med)} 附件）")
            return
        if ev_type != "progress":
            return
        if not role:
            return
        tid = str(ev.get("task_id") or "")
        state = str(ev.get("state") or "")
        generating = bool(ev.get("generating"))
        chars = int(ev.get("chars") or 0)
        media_count = int(ev.get("media_count") or 0)
        media_tag = f" + {media_count} 媒体" if media_count else ""
        if state == "awaiting_approval":
            detail = f"{role} 等待你的审批…"
        elif state == "sending":
            detail = f"{role} 正在发送消息…"
        elif state == "waiting_start":
            detail = f"{role} 已发送，等待 Muse 响应…"
        elif state == "capturing_media":
            detail = f"{role} 正在下载附件（{chars} 字{media_tag}）…"
        elif state == "waiting_handoff":
            with self._task_lock:
                exp_tag = self._active_task_tags.get(tid) or "[HANDOFF]"
            detail = f"{role} 已收到 {chars} 字{media_tag}，等待 {exp_tag}…"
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
            self.room.set_status(role, detail, task_id=tid)

    def _publish_approvals(self, pending_items, role=""):
        if not role:
            acc = self.manager.get_account_copy(self.account_id) or {}
            role = acc.get("role") or self.account_id
        enriched = self.manager._enrich_approvals(self.account_id, role, pending_items or [])
        self.room.update_approvals(self.account_id, enriched)

    def sync_approvals(self, refresh=False):
        if self.stop_event.is_set() or not self._ready_event.is_set():
            return []
        try:
            res = self.eval_rpc("getApprovals", {"refresh": bool(refresh)}, timeout=12.0) or {}
            pending = res.get("pending") if isinstance(res.get("pending"), list) else []
            self._publish_approvals(pending)
            return pending
        except Exception:
            return []

    def decide_approval(self, approval_id, decision, always_scope="", reason=""):
        if self.stop_event.is_set() or not self._ready_event.is_set():
            raise ConnectionError("无头会话尚未就绪或已断开")
        res = self.eval_rpc(
            "decideApproval",
            {
                "approval_id": str(approval_id or "").strip(),
                "decision": str(decision or "").strip(),
                "always_scope": str(always_scope or "").strip(),
                "reason": str(reason or "").strip(),
            },
            timeout=20.0,
        ) or {}
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "审批提交失败")
        pending = res.get("pending") if isinstance(res.get("pending"), list) else []
        self._publish_approvals(pending)
        return res

    def sync_room_registration(self):
        """Register or unregister this pool account with ROOM based on worker readiness & online state."""
        with self._reg_lock:
            acc = self.manager.get_account_copy(self.account_id)
            want_online = bool(
                acc
                and acc.get("active", True)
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

    def _is_gateway_recoverable_error(self, exc):
        msg = str(exc or "")
        return (
            "[GATEWAY_NOT_READY]" in msg
            or "Muse gateway is not ready" in msg
            or "Runtime.evaluate timed out" in msg
        )

    def _reload_and_recover_gateway(self, reason="", expected_session_id="",
                                    abort_if_task_active=False, caller_task_id=""):
        """Reload Muse page & re-establish Noise RPC gateway when an idle tab's gateway wedges."""
        with self._recover_lock:
            if self.stop_event.is_set():
                return False
            self._recovering.set()
            try:
                with self._task_lock:
                    if abort_if_task_active and self._active_tasks:
                        return False
                    if caller_task_id and any(tid != caller_task_id for tid in self._active_tasks):
                        return False
                with self._page_lock:
                    page = self.page
                if page is None or page.closed:
                    return False

                # First verify auth hasn't expired so we report expiry cleanly and exit Chrome
                try:
                    auth = page.evaluate(_js_call("checkAuth"), await_promise=True, timeout=8) or {}
                    if not auth.get("ok") and (
                        auth.get("status") in (401, 403)
                        or (auth.get("outcome") and auth.get("outcome") != "validated")
                    ):
                        self._log("检测到登录态已失效，关闭无头会话，请在中继页点击重登")
                        self.manager._set_account_status(self.account_id, "expired", "登录已过期，请点击重登")
                        self.stop_event.set()
                        self.sync_room_registration()
                        return False
                except Exception:
                    pass

                self._log(f"Muse 网关未就绪（{reason or '连接异常'}），正在自动重载页面恢复…")
                try:
                    page.navigate("https://muse.ai/")
                except Exception as exc:
                    self._log(f"重载 Muse 页面失败：{exc}")
                    return False

                bridge_ok = False
                deadline = time.time() + 15.0
                while time.time() < deadline and not self.stop_event.is_set():
                    time.sleep(0.8)
                    try:
                        if not page.evaluate("Boolean(window.__museRpcBridge)", await_promise=False, timeout=5):
                            self._inject_bridge(page, add_init=False)
                        if page.evaluate("Boolean(window.__museRpcBridge)", await_promise=False, timeout=5):
                            bridge_ok = True
                            break
                    except Exception:
                        pass
                if not bridge_ok or self.stop_event.is_set():
                    return False

                try:
                    ready = page.evaluate(_js_call("ensureReady", 35000), await_promise=True, timeout=45.0) or {}
                except Exception as exc:
                    self._log(f"重载后网关恢复超时：{exc}")
                    return False
                if not ready.get("ok"):
                    self._log(f"重载后 Muse 网关仍未就绪：{ready}")
                    return False

                sid = expected_session_id or (self.manager.get_account_copy(self.account_id) or {}).get("session_id", "")
                if sid:
                    self.ensure_subscribed(sid)
                self.sync_watched_sessions()
                self._idle_fail_streak = 0
                self._log("页面重载完成，内部 RPC 网关已恢复就绪")
                return True
            finally:
                self._recovering.clear()
                with self._task_lock:
                    q = self._task_q
                if q is not None and not self.stop_event.is_set():
                    try:
                        q.put_nowait(("wakeup", {}))
                    except Exception:
                        pass

    def _run_idle_keepalive(self):
        try:
            with self._task_lock:
                if self._active_tasks or self.stop_event.is_set():
                    return
            res = self.eval_rpc("keepalive", timeout=14.0) or {}
            if res.get("ok"):
                self._idle_fail_streak = 0
                return
            self._idle_fail_streak += 1
            self._log(
                f"后台保活发现网关未就绪（连续第 {self._idle_fail_streak} 次，"
                f"state={res.get('connectionState') or 'unknown'}）"
            )
            if self._idle_fail_streak >= 2:
                self._reload_and_recover_gateway("后台保活检测到网关断连", abort_if_task_active=True)
        except Exception as exc:
            self._idle_fail_streak += 1
            if self._idle_fail_streak >= 2 and self._is_gateway_recoverable_error(exc):
                self._reload_and_recover_gateway("后台保活超时", abort_if_task_active=True)
        finally:
            self._keepalive_busy = False

    def refresh_sessions(self):
        try:
            res = self.eval_rpc("listSessions", timeout=38.0) or {}
        except Exception as exc:
            if not self._is_gateway_recoverable_error(exc):
                raise
            if not self._reload_and_recover_gateway("刷新会话时网关未就绪", abort_if_task_active=True):
                raise
            res = self.eval_rpc("listSessions", timeout=38.0) or {}
        sessions = res.get("sessions") or []
        self.manager._update_account_sessions(self.account_id, sessions)
        return sessions

    def create_session(self, title=""):
        try:
            res = self.eval_rpc("createSession", title, timeout=38.0) or {}
        except Exception as exc:
            if not self._is_gateway_recoverable_error(exc):
                raise
            if not self._reload_and_recover_gateway("创建会话时网关未就绪", abort_if_task_active=True):
                raise
            res = self.eval_rpc("createSession", title, timeout=38.0) or {}
        if not res.get("session_id"):
            raise RuntimeError("创建会话失败")
        return res

    def ensure_subscribed(self, session_id):
        if not session_id:
            return
        try:
            self.eval_rpc("ensureSubscribed", session_id, timeout=25.0)
        except Exception:
            pass

    def sync_watched_sessions(self):
        if self.stop_event.is_set() or not self._ready_event.is_set():
            return
        try:
            bound = self.manager.get_account_group_sessions(self.account_id)
            entries = []
            for item in bound:
                sid = item["session_id"]
                gid = item["group_id"]
                last_seq = (
                    self.room.get_session_cursor(self.account_id, sid)
                    if hasattr(self.room, "get_session_cursor")
                    else 0
                )
                entries.append({"session_id": sid, "group_id": gid, "last_seq": last_seq})
            self.eval_rpc("syncWatchedSessions", entries, timeout=45.0)
        except Exception:
            pass

    def _run_watch_poll(self):
        try:
            if self.stop_event.is_set() or not self._ready_event.is_set() or self._recovering.is_set():
                return
            self.eval_rpc("pollWatchedSessions", timeout=25.0)
        except Exception:
            pass
        finally:
            self._watch_poll_busy = False

    def cancel_active_turn(self, target_task_id="", timeout=10.0):
        with self._task_lock:
            if target_task_id:
                if target_task_id not in self._active_tasks:
                    return
                sid = self._active_tasks.get(target_task_id, "")
            else:
                if not self._active_tasks:
                    return
                sid = ""
        try:
            self.eval_rpc("cancelTurn", sid, target_task_id or "", timeout=timeout)
        except Exception:
            pass

    def stop(self):
        self.stop_event.set()
        self._ready_event.clear()
        self.cancel_active_turn(timeout=1.5)
        with self._reg_lock:
            with self._task_lock:
                cur_role = self._registered_role
                cur_q = self._task_q
                self._registered_role = ""
                self._task_q = None
            if cur_q is not None:
                try:
                    cur_q.put_nowait(("stop", {}))
                except Exception:
                    pass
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
        try:
            self.room.update_approvals(self.account_id, [])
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
        needs_handoff = bool(task["needs_handoff"]) if "needs_handoff" in task else bool(task.get("queue"))
        block_start_tag = str(task.get("block_start_tag") or "").strip()
        block_end_tag = str(task.get("block_end_tag") or "").strip()
        acc = self.manager.get_account_copy(self.account_id) or {}
        session_id = str(task.get("session_id") or acc.get("session_id") or "").strip()
        pending_title = self.manager._get_pending_rename(self.account_id, session_id)

        with self._task_lock:
            self._active_tasks[task_id] = session_id
            if block_start_tag:
                self._active_task_tags[task_id] = block_start_tag
        try:
            turn_opts = {
                "sessionId": session_id,
                "prompt": prompt,
                "taskId": task_id,
                "needsHandoff": needs_handoff,
                "blockStartTag": block_start_tag,
                "blockEndTag": block_end_tag,
                "renameTitle": pending_title,
            }
            try:
                res = self.eval_rpc("runTurn", turn_opts, timeout=1860.0) or {}
            except Exception as first_exc:
                err_s = str(first_exc)
                pre_send_err = (
                    "[GATEWAY_NOT_READY]" in err_s
                    or "__museRpcBridge" in err_s
                    or "Execution context was destroyed" in err_s
                )
                with self._task_lock:
                    other_active = any(tid != task_id for tid in self._active_tasks)
                if pre_send_err and not other_active and not self.stop_event.is_set():
                    self.room.touch_liveness(role, task_id=task_id, state="sending", generating=True)
                    self.room.set_status(role, f"{role} 网关断开，正在自动重载恢复…", task_id=task_id)
                    if self._reload_and_recover_gateway(
                        "任务发送前网关未就绪",
                        expected_session_id=session_id,
                        caller_task_id=task_id,
                    ):
                        self.room.touch_liveness(role, task_id=task_id, state="sending", generating=True)
                        res = self.eval_rpc("runTurn", turn_opts, timeout=1860.0) or {}
                    else:
                        raise
                else:
                    raise
            if res.get("cancelled"):
                self._log(f"任务 {task_id} 已中断")
                return
            if res.get("debug"):
                with self.room.lock:
                    self.room.last_media_debug[self.room.canonical(role)] = res["debug"]
            if res.get("error"):
                err_msg = str(res["error"])
                self._log(f"任务 {task_id} 返回异常：{err_msg}")
                self.room.deliver_reply(task_id, error=err_msg)
                return
            if pending_title:
                self.manager._clear_pending_rename(self.account_id, session_id)
            text = str(res.get("text") or "")
            media = res.get("media") or []
            options = res.get("options") if isinstance(res.get("options"), list) else []
            dbg = res.get("debug") if isinstance(res.get("debug"), dict) else {}
            total_media = len(media) + int(dbg.get("emittedMediaCount") or 0)
            emitted_bubbles = int(dbg.get("emittedBubbleCount") or 0)
            self.room.deliver_reply(task_id, text=text, media=media, options=options)
            b_tag = f"，实时 {emitted_bubbles} 气泡" if emitted_bubbles else ""
            self._log(f"完成任务 {task_id}（{len(text)} 字，{total_media} 附件{b_tag}）")
            # Refresh sessions in background if this was a brand-new session
            if pending_title:
                threading.Thread(target=self._safe_refresh_sessions, daemon=True).start()
        except Exception as exc:
            err_msg = str(exc)
            self._log(f"任务 {task_id} 失败：{err_msg}")
            self.room.deliver_reply(task_id, error=err_msg)
        finally:
            with self._task_lock:
                self._active_tasks.pop(task_id, None)
                self._active_task_tags.pop(task_id, None)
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
            if self.stop_event.is_set():
                br.close()
                return
            with self._page_lock:
                self.browser = br
                self.page = page
            page.add_binding("__museRpcEmit", self._on_bridge_emit)
            self._inject_bridge(page, add_init=True)

            # Wait briefly for page load & SPA hydration
            deadline = time.time() + 30.0
            auth_ok = False
            while time.time() < deadline and not self.stop_event.is_set():
                try:
                    if not page.evaluate("Boolean(window.__museRpcBridge)", await_promise=False, timeout=5):
                        self._inject_bridge(page, add_init=False)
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

            ready = page.evaluate(_js_call("ensureReady", 35000), await_promise=True, timeout=45.0) or {}
            if not ready.get("ok"):
                self._log(f"Muse 网关未就绪：{ready}")
                self.manager._set_account_status(self.account_id, "error", "Muse 网关连接超时，可点击重连")
                return

            # Fetch identity & session list
            role_name = ""
            vm_name = str(ready.get("vmName") or "").strip()
            try:
                ident = page.evaluate(_js_call("getIdentity"), await_promise=True, timeout=30.0) or {}
                role_name = str(ident.get("name") or ident.get("vmName") or "").strip()
                if not vm_name:
                    vm_name = str(ident.get("vmName") or "").strip()
            except Exception:
                pass
            sessions = []
            try:
                sres = page.evaluate(_js_call("listSessions"), await_promise=True, timeout=38.0) or {}
                sessions = sres.get("sessions") or []
            except Exception as exc:
                self._log(f"获取会话列表失败：{exc}")

            self.manager._on_worker_ready(self.account_id, role_name=role_name, sessions=sessions, vm_name=vm_name)
            self._ready_event.set()
            self.sync_room_registration()

            acc_now = self.manager.get_account_copy(self.account_id) or {}
            if acc_now.get("session_id"):
                self.ensure_subscribed(acc_now["session_id"])
            self.sync_watched_sessions()
            self.sync_approvals(refresh=True)

            self._log(f"内部 RPC 通道就绪（共 {len(sessions)} 个会话）")

            # Main event loop: handle ROOM wakeups/cancels and keep online heartbeat fresh
            last_hb = time.time()
            last_ka = time.time()
            last_ap_sync = time.time()
            last_watch_poll = time.time()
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
                    if now - last_ap_sync >= 12.0 and not self._recovering.is_set():
                        last_ap_sync = now
                        threading.Thread(
                            target=self.sync_approvals, kwargs={"refresh": False}, daemon=True
                        ).start()
                    if now - last_watch_poll >= 15.0 and not self._watch_poll_busy and not self._recovering.is_set():
                        last_watch_poll = now
                        self._watch_poll_busy = True
                        threading.Thread(target=self._run_watch_poll, daemon=True).start()
                    if now - last_ka >= 60.0 and not self._keepalive_busy:
                        with self._task_lock:
                            busy_task = bool(self._active_tasks)
                        if not busy_task:
                            last_ka = now
                            self._keepalive_busy = True
                            threading.Thread(target=self._run_idle_keepalive, daemon=True).start()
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
        if self._recovering.is_set():
            return
        acc = self.manager.get_account_copy(self.account_id) or {}
        default_sid = str(acc.get("session_id") or "").strip()
        while not self.stop_event.is_set() and not self._recovering.is_set():
            with self._task_lock:
                busy_sessions = set(self._active_tasks.values())
            if default_sid and default_sid in busy_sessions:
                busy_sessions.add("")
            task = self.room.next_task(
                role,
                client_id=self.client_id,
                version=WORKER_VERSION,
                busy_sessions=busy_sessions,
            )
            if not task:
                break
            sid = str(task.get("session_id") or default_sid).strip()
            with self._task_lock:
                self._active_tasks[task["task_id"]] = sid
            self._log(f"接到任务 {task['task_id']}（identity={task.get('identity')}, session={sid[:8] or '-'}）")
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
        self._save_lock = threading.Lock()
        self._worker_op_lock = threading.Lock()
        self._accounts = {}         # account_id -> dict
        self._order = []            # [account_id]
        self._groups = {}           # group_id -> {id, name, members: [{account_id, session_id, session_title}]}
        self._group_order = []      # [group_id]
        self._workers = {}          # account_id -> MuseRpcWorker
        self._login_lock = threading.Lock()
        self._login_seq = 0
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
            "collab": self._empty_collab(),
        }
        self._group_order.append("default")

    @staticmethod
    def _empty_collab():
        return {
            "main_id": "",
            "backup_id": "",
            "backup_ids": [],
            "parallel_id": "",
            "node_bindings": {},
        }

    @classmethod
    def _normalize_group_collab(cls, raw, member_aids=None):
        c = raw if isinstance(raw, dict) else {}
        nb_raw = c.get("node_bindings") if isinstance(c.get("node_bindings"), dict) else {}
        nb = {}
        for nid, aid in nb_raw.items():
            nid_s = str(nid or "").strip()
            aid_s = str(aid or "").strip()
            if not nid_s or not aid_s:
                continue
            if member_aids is not None and aid_s not in member_aids:
                continue
            nb[nid_s] = aid_s
        raw_bids = c.get("backup_ids")
        bids = []
        if isinstance(raw_bids, list):
            for x in raw_bids:
                xs = str(x or "").strip()
                if xs and xs not in bids:
                    bids.append(xs)
        else:
            legacy_bid = str(c.get("backup_id") or "").strip()
            if legacy_bid:
                bids.append(legacy_bid)
        return {
            "main_id": str(c.get("main_id") or "").strip(),
            "backup_id": bids[0] if bids else "",
            "backup_ids": bids,
            "parallel_id": str(c.get("parallel_id") or "").strip(),
            "node_bindings": nb,
        }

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
                        "vm_name": str(raw.get("vm_name") or "").strip(),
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
                    seen_global_sessions = set()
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
                            if (maid, msid) in seen_global_sessions:
                                continue
                            seen_aids.add(maid)
                            seen_global_sessions.add((maid, msid))
                            members.append({
                                "account_id": maid,
                                "session_id": msid,
                                "session_title": str(m.get("session_title") or msid[:8]).strip(),
                            })
                        self._groups[gid] = {
                            "id": gid,
                            "name": str(raw_g.get("name") or "未命名群聊").strip() or "未命名群聊",
                            "members": members,
                            "collab": self._normalize_group_collab(raw_g.get("collab"), member_aids=seen_aids),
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
                        "vm_name": "",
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
        with self._save_lock:
            with self._lock:
                payload = {
                    "browser": self.browser_pref,
                    "accounts": [
                        {
                            "id": self._accounts[aid]["id"],
                            "role": self._accounts[aid]["role"],
                            "vm_name": self._accounts[aid].get("vm_name", ""),
                            "profile_dir": self._accounts[aid]["profile_dir"],
                            "session_id": self._accounts[aid]["session_id"],
                            "session_title": self._accounts[aid]["session_title"],
                            "pending_rename_title": self._accounts[aid].get("pending_rename_title", ""),
                            "pending_renames": dict(self._accounts[aid].get("pending_renames") or {}),
                            "active": self._accounts[aid]["active"],
                            "sessions": [dict(s) for s in (self._accounts[aid].get("sessions") or [])[:50]],
                        }
                        for aid in self._order
                        if aid in self._accounts
                    ],
                    "groups": [
                        {
                            "id": self._groups[gid]["id"],
                            "name": self._groups[gid]["name"],
                            "members": [dict(m) for m in self._groups[gid].get("members", [])],
                            "collab": self._normalize_group_collab(self._groups[gid].get("collab")),
                        }
                        for gid in self._group_order
                        if gid in self._groups
                    ],
                }
            tmp = f"{self.config_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                os.makedirs(self.base_dir, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                for attempt in range(4):
                    try:
                        os.replace(tmp, self.config_path)
                        break
                    except PermissionError:
                        if attempt == 3:
                            raise
                        time.sleep(0.05)
            except Exception:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass

    def _enrich_group_locked(self, grp):
        enriched_members = []
        for m in grp.get("members") or []:
            aid = m.get("account_id", "")
            sid = m.get("session_id", "")
            acc = self._accounts.get(aid)
            if not acc:
                continue
            acc_sess = acc.get("sessions") or []
            pr = acc.get("pending_renames") or {}
            known_sids = {s.get("session_id") for s in acc_sess if isinstance(s, dict) and s.get("session_id")}
            session_missing = bool(acc_sess) and bool(sid) and (sid not in known_sids) and (sid not in pr)
            stitle = m.get("session_title") or ""
            for s in acc_sess:
                if s.get("session_id") == sid and (s.get("title") or s.get("snippet")):
                    stitle = s.get("title") or s.get("snippet")
                    break
            enriched_members.append({
                "account_id": aid,
                "role": acc.get("role") or aid,
                "status": "offline" if session_missing else (acc.get("status") or "offline"),
                "session_id": sid,
                "session_title": stitle or sid[:8],
                "session_missing": session_missing,
            })
        member_aids = {m["account_id"] for m in enriched_members}
        return {
            "id": grp["id"],
            "name": grp["name"],
            "members": enriched_members,
            "collab": self._normalize_group_collab(grp.get("collab"), member_aids=member_aids),
        }

    @staticmethod
    def _copy_account_locked(acc):
        c = dict(acc)
        c["pending_renames"] = dict(acc.get("pending_renames") or {})
        c["sessions"] = [dict(s) for s in (acc.get("sessions") or []) if isinstance(s, dict)]
        return c

    def snapshot(self):
        with self._lock:
            items = [self._copy_account_locked(self._accounts[aid]) for aid in self._order if aid in self._accounts]
            groups = [self._enrich_group_locked(self._groups[gid]) for gid in self._group_order if gid in self._groups]
        with self._login_lock:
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
                acc_sess = acc.get("sessions") or []
                pr = acc.get("pending_renames") or {}
                known_sids = {s.get("session_id") for s in acc_sess if isinstance(s, dict) and s.get("session_id")}
                sid = m.get("session_id", "")
                session_missing = bool(acc_sess) and bool(sid) and (sid not in known_sids) and (sid not in pr)
                has_worker = aid in self._workers
                is_on = (
                    not session_missing
                    and acc.get("active", True)
                    and (role.lower() in online_map)
                    and ((acc.get("status") == "online") if has_worker else True)
                )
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
            return self._copy_account_locked(acc) if acc else None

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

    def _on_worker_ready(self, account_id, role_name="", sessions=None, vm_name=""):
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return
            if vm_name:
                acc["vm_name"] = str(vm_name).strip()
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
        # Use Muse's authoritative sessions.list; only preserve genuinely local draft sessions in pending_renames
        merged = [dict(s) for s in (sessions or []) if isinstance(s, dict) and s.get("session_id")]
        remote_sids = {s["session_id"] for s in merged}
        pr = acc.get("pending_renames")
        if isinstance(pr, dict):
            prev_by_sid = {
                s.get("session_id"): s
                for s in (acc.get("sessions") or [])
                if isinstance(s, dict) and s.get("session_id")
            }
            for dsid, dtitle in list(pr.items()):
                if not dsid or dsid in remote_sids:
                    continue
                prev = prev_by_sid.get(dsid)
                merged.insert(0, {
                    "session_id": dsid,
                    "title": str(dtitle or (prev and prev.get("title")) or "新建群聊会话"),
                    "snippet": "（待发送首条消息）",
                    "is_primary": False,
                    "is_thread": True,
                    "can_send_messages": True,
                    "updated_at_ms": int((prev and prev.get("updated_at_ms")) or time.time() * 1000),
                })

        acc["sessions"] = merged
        valid_sids = {s["session_id"] for s in merged}
        cur_sid = acc.get("session_id") or ""
        if cur_sid and cur_sid not in valid_sids:
            acc["session_id"] = ""
            acc["session_title"] = ""
            cur_sid = ""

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

        # Prune group memberships referencing sessions deleted on Muse (only when remote list is non-empty)
        aid = acc.get("id")
        if aid and remote_sids:
            for grp in self._groups.values():
                old_members = grp.get("members") or []
                kept = []
                removed_aid = False
                for m in old_members:
                    if m.get("account_id") == aid and m.get("session_id") not in valid_sids:
                        removed_aid = True
                        continue
                    kept.append(m)
                if removed_aid:
                    grp["members"] = kept
                    nb = (grp.get("collab") or {}).get("node_bindings")
                    if isinstance(nb, dict):
                        for nid in [k for k, v in nb.items() if v == aid]:
                            nb.pop(nid, None)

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
        with self._worker_op_lock:
            with self._lock:
                if account_id not in self._accounts:
                    return False
                old = self._workers.pop(account_id, None)
            if old is not None:
                old.stop()
                old.join(timeout=4.0)
            w = MuseRpcWorker(
                manager=self,
                account_id=account_id,
                room=self.room,
                headless=self.headless,
                browser_pref=self.browser_pref,
            )
            with self._lock:
                if account_id not in self._accounts:
                    return False
                self._workers[account_id] = w
            w.start()
            return True

    def stop_worker(self, account_id):
        with self._worker_op_lock:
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
        aid_clean = str(account_id or "").strip()
        if aid_clean:
            with self._lock:
                if aid_clean not in self._accounts:
                    return {"ok": False, "error": "要重登的账号不存在"}
        with self._login_lock:
            if self._login_state["active"]:
                return {"ok": False, "error": "已有登录窗口正在进行中，请先完成或取消当前登录"}
            self._login_seq += 1
            login_id = self._login_seq
            cancel_ev = threading.Event()
            self._login_cancel = cancel_ev
            self._login_state = {
                "active": True,
                "account_id": aid_clean,
                "status": "正在打开 Muse 登录窗口…",
                "error": "",
            }
        self._broadcast()
        threading.Thread(
            target=self._login_flow,
            args=(aid_clean, role_hint, login_id, cancel_ev),
            daemon=True,
        ).start()
        return {"ok": True}

    def cancel_login(self):
        with self._login_lock:
            self._login_cancel.set()
            br = self._login_browser
            was = self._login_state["active"]
            self._login_state = {"active": False, "account_id": "", "status": "", "error": ""}
        if br is not None:
            try:
                br.close()
            except Exception:
                pass
        if was:
            self._broadcast()
        return was

    def _find_duplicate_account_locked(self, vm_name="", sessions=None, exclude_aid=""):
        """Detect if a newly logged-in Muse account is already in the pool (by vm_name, or session UUIDs when vm_name absent)."""
        norm_vm = str(vm_name or "").strip().lower()
        new_sids = {
            str(s.get("session_id") or "").strip()
            for s in (sessions or [])
            if isinstance(s, dict) and s.get("session_id")
        }
        for existing_aid in self._order:
            if existing_aid == exclude_aid:
                continue
            acc = self._accounts.get(existing_aid)
            if not acc:
                continue
            ex_vm = str(acc.get("vm_name") or "").strip().lower()
            if norm_vm and ex_vm:
                if norm_vm == ex_vm:
                    return existing_aid
                continue
            if new_sids:
                ex_sids = {
                    str(s.get("session_id") or "").strip()
                    for s in (acc.get("sessions") or [])
                    if isinstance(s, dict) and s.get("session_id")
                }
                if acc.get("session_id"):
                    ex_sids.add(str(acc["session_id"]).strip())
                if new_sids & ex_sids:
                    return existing_aid
        return ""

    def _set_login_status(self, status, error="", active=True, login_id=None):
        with self._login_lock:
            if login_id is not None and login_id != self._login_seq:
                return
            self._login_state["active"] = active
            self._login_state["status"] = status
            self._login_state["error"] = error
        self._broadcast()

    def _login_flow(self, account_id="", role_hint="", login_id=None, cancel_ev=None):
        cancel_token = cancel_ev or self._login_cancel
        br = None
        saved_account = False
        is_new = True
        pdir = None
        try:
            with self._lock:
                existing_acc = self._copy_account_locked(self._accounts[account_id]) if (account_id and account_id in self._accounts) else None
            if existing_acc is None:
                if account_id:
                    self._set_login_status("", error="要重登的账号已被移除", active=False, login_id=login_id)
                    return
                is_new = True
                aid = f"acc_{uuid.uuid4().hex[:8]}"
                pdir = self.base_dir / "profiles" / aid
            else:
                is_new = False
                aid = account_id
                self.stop_worker(aid)
                self._set_account_status(aid, "offline", "重登中…")
                acc_now = self.get_account_copy(aid)
                if not acc_now:
                    self._set_login_status("", error="账号已被移除", active=False, login_id=login_id)
                    return
                pdir = pathlib.Path(acc_now["profile_dir"])
                if not pdir.is_absolute():
                    pdir = self.base_dir / pdir

            br = CDPBrowser(
                profile_dir=pdir,
                browser_pref=self.browser_pref,
                headless=False,
                start_url="https://muse.ai/",
            )
            with self._login_lock:
                if login_id is not None and login_id != self._login_seq:
                    return
                self._login_browser = br
            page = br.start(timeout=25.0)
            src = MUSE_RPC_JS.read_text(encoding="utf-8")
            try:
                page.add_init_script(src)
                page.evaluate(src, await_promise=False, timeout=8)
            except Exception:
                pass

            self._set_login_status("请在弹出的浏览器窗口中登录 Muse，登录完成后将自动保存并关闭窗口…", login_id=login_id)

            deadline = time.time() + 300.0
            logged_in = False
            while time.time() < deadline and not cancel_token.is_set():
                if not br.has_process():
                    self._set_login_status("", error="登录窗口已关闭，未完成登录", active=False, login_id=login_id)
                    return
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

            if cancel_token.is_set():
                self._set_login_status("", error="", active=False, login_id=login_id)
                return
            if not logged_in:
                self._set_login_status("", error="登录超时（超过 5 分钟）", active=False, login_id=login_id)
                return

            self._set_login_status("登录成功！正在读取角色信息与会话列表…", login_id=login_id)
            try:
                page.evaluate(_js_call("wakeVm"), await_promise=True, timeout=8)
            except Exception:
                pass
            ready = page.evaluate(_js_call("ensureReady", 25000), await_promise=True, timeout=28) or {}
            role_name = role_hint.strip()
            vm_name = str(ready.get("vmName") or "").strip()
            sessions = []
            if ready.get("ok"):
                try:
                    ident = page.evaluate(_js_call("getIdentity"), await_promise=True, timeout=15) or {}
                    if not role_name:
                        role_name = str(ident.get("name") or ident.get("vmName") or "").strip()
                    if not vm_name:
                        vm_name = str(ident.get("vmName") or "").strip()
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

            target_aid = aid
            old_profile_to_remove = None
            dup_aid = ""
            if is_new:
                with self._lock:
                    dup_aid = self._find_duplicate_account_locked(vm_name=vm_name, sessions=sessions)
                if dup_aid:
                    # Deduplicate: stop existing worker and overwrite its profile/session state in place
                    # while preserving its account_id, role name, and all group memberships!
                    self.stop_worker(dup_aid)
                    target_aid = dup_aid

            with self._lock:
                if is_new and not dup_aid:
                    final_role = self._unique_role_locked(role_name or f"Muse_{aid[-4:]}")
                    acc = {
                        "id": aid,
                        "role": final_role,
                        "vm_name": vm_name,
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
                    acc = self._accounts.get(target_aid)
                    if acc is None:
                        self._set_login_status("", error="目标账号已被移除", active=False, login_id=login_id)
                        return
                    if dup_aid:
                        prev_pdir = acc.get("profile_dir") or ""
                        if prev_pdir and prev_pdir != f"profiles/{aid}":
                            old_profile_to_remove = prev_pdir
                        acc["profile_dir"] = f"profiles/{aid}"
                    if vm_name:
                        acc["vm_name"] = vm_name
                    if role_name and (
                        not acc.get("role")
                        or acc["role"].startswith("acc_")
                        or acc["role"].startswith("Muse_")
                    ):
                        acc["role"] = self._unique_role_locked(role_name, exclude_aid=target_aid)
                    self._merge_sessions_locked(acc, sessions)
                    acc["status"] = "connecting"
                    acc["status_detail"] = "已识别为号池已有账号，正在覆盖并重连…" if dup_aid else "正在后台无头上线…"

            saved_account = True
            self._save_config()
            if old_profile_to_remove:
                old_p = pathlib.Path(old_profile_to_remove)
                if not old_p.is_absolute():
                    old_p = self.base_dir / old_p
                old_res = old_p.resolve()
                base_res = self.base_dir.resolve()
                if old_res.is_dir() and base_res in old_res.parents and old_res != pdir.resolve():
                    shutil.rmtree(old_res, ignore_errors=True)
            self._set_login_status("", error="", active=False, login_id=login_id)
            self.start_worker(target_aid)
        except Exception as exc:
            self._set_login_status("", error=f"登录过程出错：{exc}", active=False, login_id=login_id)
        finally:
            if br is not None:
                try:
                    br.close()
                except Exception:
                    pass
            with self._login_lock:
                if self._login_browser is br:
                    self._login_browser = None
            if not is_new and not saved_account and account_id:
                acc_chk = self.get_account_copy(account_id)
                if acc_chk and acc_chk.get("status_detail") == "重登中…":
                    self._set_account_status(account_id, "offline", "重登未完成，可点击刷新/重连或重登")
            if is_new and not saved_account and pdir is not None:
                pdir_res = pdir.resolve()
                base_res = self.base_dir.resolve()
                if pdir_res.is_dir() and base_res in pdir_res.parents:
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
        with self._worker_op_lock:
            with self._lock:
                acc = self._accounts.pop(account_id, None)
                w = self._workers.pop(account_id, None)
                if account_id in self._order:
                    self._order.remove(account_id)
                for grp in self._groups.values():
                    grp["members"] = [m for m in grp.get("members", []) if m.get("account_id") != account_id]
                    nb = (grp.get("collab") or {}).get("node_bindings")
                    if isinstance(nb, dict):
                        for nid in [k for k, v in nb.items() if v == account_id]:
                            nb.pop(nid, None)
            if w is not None:
                w.stop()
                w.join(timeout=4.0)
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
                "collab": self._empty_collab(),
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
        affected_workers = []
        with self._lock:
            for m in grp.get("members") or []:
                aid = m.get("account_id")
                if aid and aid in self._workers:
                    affected_workers.append(self._workers[aid])
        if hasattr(self.room, "cancel_group"):
            self.room.cancel_group(gid)
        if hasattr(self.room, "delete_group_history"):
            self.room.delete_group_history(gid)
        self._save_config()
        for w in affected_workers:
            threading.Thread(target=w.sync_watched_sessions, daemon=True).start()
        self._broadcast()
        return {"ok": True}

    def get_account_group_sessions(self, account_id):
        """Return list of {group_id, session_id} currently bound to groups for this account."""
        aid = str(account_id or "").strip()
        if not aid:
            return []
        out = []
        with self._lock:
            for gid in self._group_order:
                grp = self._groups.get(gid)
                if not grp:
                    continue
                for m in grp.get("members") or []:
                    if m.get("account_id") == aid and m.get("session_id"):
                        out.append({"group_id": gid, "session_id": str(m["session_id"]).strip()})
        return out

    def find_group_for_session(self, account_id, session_id):
        """Return the group_id owning (account_id, session_id), or '' if unbound."""
        aid = str(account_id or "").strip()
        sid = str(session_id or "").strip()
        if not aid or not sid:
            return ""
        with self._lock:
            grp = self._find_session_owner_group_locked(aid, sid)
            return str(grp.get("id") or "") if grp else ""

    def _find_session_owner_group_locked(self, account_id, session_id, exclude_group_id=""):
        for gid, grp in self._groups.items():
            if exclude_group_id and gid == exclude_group_id:
                continue
            for m in grp.get("members") or []:
                if m.get("account_id") == account_id and m.get("session_id") == session_id:
                    return grp
        return None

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
            # Hard constraint 1: prohibit adding multiple sessions of the same account to one group
            if any(m.get("account_id") == aid for m in grp.get("members", [])):
                return {
                    "ok": False,
                    "error": f"账号 @{acc.get('role') or aid} 已在该群聊中，禁止添加同一账号的不同会话",
                }
            if not sid:
                # Fall back to account's default writable & unoccupied session
                for s in acc.get("sessions") or []:
                    cand = s.get("session_id")
                    if (
                        cand
                        and cand == acc.get("session_id")
                        and s.get("can_send_messages", True)
                        and not self._find_session_owner_group_locked(aid, cand, exclude_group_id=gid)
                    ):
                        sid = cand
                        break
                if not sid:
                    for s in acc.get("sessions") or []:
                        cand = s.get("session_id")
                        if (
                            cand
                            and s.get("can_send_messages", True)
                            and not self._find_session_owner_group_locked(aid, cand, exclude_group_id=gid)
                        ):
                            sid = cand
                            break
                if not sid:
                    fallback_sid = str(acc.get("session_id") or "").strip()
                    if fallback_sid and not self._find_session_owner_group_locked(aid, fallback_sid, exclude_group_id=gid):
                        sid = fallback_sid
            if not sid:
                return {"ok": False, "error": "该账号暂无未被其他群聊占用的可发送会话，请先新建会话"}
            # Hard constraint 2: prohibit adding a session that is already bound to another group
            owner_grp = self._find_session_owner_group_locked(aid, sid, exclude_group_id=gid)
            if owner_grp is not None:
                return {
                    "ok": False,
                    "error": f"该会话已被群聊「{owner_grp.get('name') or owner_grp.get('id')}」占用，禁止同一会话加入多个群聊",
                }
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
            threading.Thread(target=worker.sync_watched_sessions, daemon=True).start()
            worker.sync_room_registration()
        self._broadcast()
        return {"ok": True, "group": grp_copy}

    def update_group_member(self, group_id, account_id, session_id, title=""):
        gid = str(group_id or "").strip()
        aid = str(account_id or "").strip()
        sid = str(session_id or "").strip()
        if not gid or not aid or not sid:
            return {"ok": False, "error": "group_id、account_id 与 session_id 不能为空"}
        old_sid = ""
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
            # Hard constraint 2: prohibit switching to a session already bound to another group
            owner_grp = self._find_session_owner_group_locked(aid, sid, exclude_group_id=gid)
            if owner_grp is not None:
                return {
                    "ok": False,
                    "error": f"该会话已被群聊「{owner_grp.get('name') or owner_grp.get('id')}」占用，禁止同一会话加入多个群聊",
                }
            found_title = str(title or "").strip()
            for s in acc.get("sessions") or []:
                if s.get("session_id") == sid:
                    if s.get("can_send_messages") is False:
                        return {"ok": False, "error": "该会话为只读会话（无法发送消息），请选择其他会话"}
                    if not found_title:
                        found_title = s.get("title") or s.get("snippet") or sid[:8]
                    break
            old_sid = str(target.get("session_id") or "").strip()
            target["session_id"] = sid
            target["session_title"] = found_title or sid[:8]
            grp_copy = self._enrich_group_locked(grp)
            worker = self._workers.get(aid)
        if old_sid and old_sid != sid and hasattr(self.room, "clear_session_cursor"):
            self.room.clear_session_cursor(aid, old_sid)
        self._save_config()
        if worker is not None:
            threading.Thread(target=worker.sync_watched_sessions, daemon=True).start()
        self._broadcast()
        return {"ok": True, "group": grp_copy}

    def remove_group_member(self, group_id, account_id):
        gid = str(group_id or "").strip()
        aid = str(account_id or "").strip()
        if not gid or not aid:
            return {"ok": False, "error": "group_id 与 account_id 不能为空"}
        removed_sids = []
        with self._lock:
            grp = self._groups.get(gid)
            if not grp:
                return {"ok": False, "error": "群聊不存在"}
            before = len(grp.get("members", []))
            for m in grp.get("members", []):
                if m.get("account_id") == aid and m.get("session_id"):
                    removed_sids.append(str(m["session_id"]).strip())
            grp["members"] = [m for m in grp.get("members", []) if m.get("account_id") != aid]
            if len(grp["members"]) == before:
                return {"ok": False, "error": "该账号不在当前群聊中"}
            nb = (grp.get("collab") or {}).get("node_bindings")
            if isinstance(nb, dict):
                for nid in [k for k, v in nb.items() if v == aid]:
                    nb.pop(nid, None)
            grp_copy = self._enrich_group_locked(grp)
            worker = self._workers.get(aid)
        if hasattr(self.room, "clear_session_cursor"):
            for rsid in removed_sids:
                self.room.clear_session_cursor(aid, rsid)
        self._save_config()
        if worker is not None:
            threading.Thread(target=worker.sync_watched_sessions, daemon=True).start()
        self._broadcast()
        return {"ok": True, "group": grp_copy}

    def update_group_collab(self, group_id, collab_store, main_id=None, backup_id=None,
                            backup_ids=None, parallel_id=None, node_bindings=None):
        """Bind main / multiple backups / parallel collaboration configs and per-node session bindings to a group."""
        gid = str(group_id or "").strip()
        if not gid:
            return {"ok": False, "error": "group_id required"}
        with self._lock:
            grp = self._groups.get(gid)
            if not grp:
                return {"ok": False, "error": "群聊不存在"}
            cur = self._normalize_group_collab(grp.get("collab"))
            new_main = cur["main_id"] if main_id is None else str(main_id or "").strip()
            if backup_ids is not None:
                if not isinstance(backup_ids, list):
                    return {"ok": False, "error": "backup_ids 必须为数组"}
                new_backup_ids = []
                for x in backup_ids:
                    xs = str(x or "").strip()
                    if xs and xs not in new_backup_ids:
                        new_backup_ids.append(xs)
            elif backup_id is not None:
                b_single = str(backup_id or "").strip()
                new_backup_ids = [b_single] if b_single else []
            else:
                new_backup_ids = list(cur["backup_ids"])
            new_parallel = cur["parallel_id"] if parallel_id is None else str(parallel_id or "").strip()

            main_cfg = None
            if new_main:
                main_cfg = collab_store.get(new_main) if collab_store else None
                if not main_cfg or main_cfg.get("type") != "main":
                    return {"ok": False, "error": "所选主协作配置不存在或类型不匹配"}
            for bid in new_backup_ids:
                b_cfg = collab_store.get(bid) if collab_store else None
                if not b_cfg or b_cfg.get("type") != "backup":
                    return {"ok": False, "error": f"所选备协作配置（{bid}）不存在或类型不匹配"}
            if new_parallel:
                p_cfg = collab_store.get(new_parallel) if collab_store else None
                if not p_cfg or p_cfg.get("type") != "parallel":
                    return {"ok": False, "error": "所选并行协作配置不存在或类型不匹配"}

            if node_bindings is None:
                new_nb = {} if new_main != cur["main_id"] else dict(cur["node_bindings"])
            else:
                if not isinstance(node_bindings, dict):
                    return {"ok": False, "error": "node_bindings 必须为对象"}
                new_nb = {
                    str(k).strip(): str(v).strip()
                    for k, v in node_bindings.items()
                    if str(k).strip() and str(v or "").strip()
                }

            member_aids = {m["account_id"] for m in grp.get("members") or []}
            cleaned_nb = {}
            if main_cfg:
                nodes_by_id = {n["id"]: n for n in main_cfg.get("nodes") or []}
                # Enforce: bound account must be in group, AND same stage number CANNOT bind the same session!
                stage_used = {}  # (stage, account_id) -> node_name
                for nid, aid in new_nb.items():
                    nd = nodes_by_id.get(nid)
                    if not nd:
                        continue
                    if aid not in member_aids:
                        return {"ok": False, "error": "节点绑定的会话不在当前群聊中"}
                    stage_num = int(nd.get("stage", 1))
                    key = (stage_num, aid)
                    if key in stage_used:
                        acc = self._accounts.get(aid) or {}
                        rname = acc.get("role") or aid
                        return {
                            "ok": False,
                            "error": (
                                f"禁止同一会话（@{rname}）绑定到相同序号（#{stage_num}）的并行节点："
                                f"「{stage_used[key]}」与「{nd.get('name') or nid}」"
                            ),
                        }
                    stage_used[key] = nd.get("name") or nid
                    cleaned_nb[nid] = aid

            grp["collab"] = {
                "main_id": new_main,
                "backup_id": new_backup_ids[0] if new_backup_ids else "",
                "backup_ids": new_backup_ids,
                "parallel_id": new_parallel,
                "node_bindings": cleaned_nb,
            }
            grp_copy = self._enrich_group_locked(grp)
        self._save_config()
        self._broadcast()
        return {"ok": True, "group": grp_copy}

    def reconcile_collab_bindings(self, collab_store):
        """Prune stale collab IDs or conflicting same-stage bindings after a collab config is edited/deleted."""
        if collab_store is None:
            return False
        changed = False
        with self._lock:
            for grp in self._groups.values():
                cur = self._normalize_group_collab(grp.get("collab"))
                member_aids = {m["account_id"] for m in grp.get("members") or []}
                main_cfg = collab_store.get(cur["main_id"]) if cur["main_id"] else None
                if cur["main_id"] and (not main_cfg or main_cfg.get("type") != "main"):
                    cur["main_id"] = ""
                    cur["node_bindings"] = {}
                    changed = True
                if cur["backup_ids"]:
                    kept_bids = []
                    for bid in cur["backup_ids"]:
                        b_cfg = collab_store.get(bid)
                        if b_cfg and b_cfg.get("type") == "backup":
                            kept_bids.append(bid)
                    if kept_bids != cur["backup_ids"]:
                        cur["backup_ids"] = kept_bids
                        cur["backup_id"] = kept_bids[0] if kept_bids else ""
                        changed = True
                if cur["parallel_id"]:
                    p_cfg = collab_store.get(cur["parallel_id"])
                    if not p_cfg or p_cfg.get("type") != "parallel":
                        cur["parallel_id"] = ""
                        changed = True
                if main_cfg:
                    nodes_by_id = {n["id"]: n for n in main_cfg.get("nodes") or []}
                    new_nb = {}
                    stage_used = set()
                    for nid, aid in cur["node_bindings"].items():
                        nd = nodes_by_id.get(nid)
                        if not nd or aid not in member_aids:
                            changed = True
                            continue
                        skey = (int(nd.get("stage", 1)), aid)
                        if skey in stage_used:
                            changed = True
                            continue
                        stage_used.add(skey)
                        new_nb[nid] = aid
                    if new_nb != cur["node_bindings"]:
                        cur["node_bindings"] = new_nb
                        changed = True
                elif cur["node_bindings"]:
                    cur["node_bindings"] = {}
                    changed = True
                grp["collab"] = cur
        if changed:
            self._save_config()
            self._broadcast()
        return changed

    def _enrich_approvals(self, account_id, role, items):
        """Attach account_id, role, and matching group_id / group_name to each Muse approval."""
        sid_to_group = {}
        with self._lock:
            for gid in self._group_order:
                grp = self._groups.get(gid)
                if not grp:
                    continue
                for m in grp.get("members") or []:
                    if m.get("account_id") == account_id and m.get("session_id"):
                        sid_to_group[str(m["session_id"]).strip()] = (gid, grp.get("name") or gid)
        out = []
        for raw in items or []:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            item["account_id"] = account_id
            item["role"] = role
            tid = str(item.get("thread_id") or "").strip()
            ssid = str(item.get("session_scope_id") or "").strip()
            matched = sid_to_group.get(tid) or sid_to_group.get(ssid)
            item["group_id"] = matched[0] if matched else ""
            item["group_name"] = matched[1] if matched else ""
            out.append(item)
        return out

    def decide_approval(self, account_id, approval_id, decision, always_scope="", reason=""):
        aid = str(account_id or "").strip()
        ap_id = str(approval_id or "").strip()
        dec = str(decision or "").strip()
        if not aid:
            return {"ok": False, "error": "account_id required"}
        if not ap_id:
            return {"ok": False, "error": "approval_id required"}
        if dec not in ("allow_once", "allow_session", "allow_always", "deny", "deny_always"):
            return {"ok": False, "error": f"无效的审批动作: {dec}"}
        with self._lock:
            w = self._workers.get(aid)
        if not w:
            return {"ok": False, "error": "该账号后台会话未运行，请先重连账号"}
        try:
            res = w.decide_approval(ap_id, dec, always_scope=always_scope, reason=reason)
            return {"ok": True, "approval": res.get("approval"), "approvals": self.room.approvals_snapshot()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
