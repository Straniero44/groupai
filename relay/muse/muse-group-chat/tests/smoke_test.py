#!/usr/bin/env python3
"""Smoke & regression tests: fake bot clients against relay.py, no browser needed.

Covers:
  1. single @ -> only that bot receives a task
  2. multi @ -> random bot list, [0]=initiator, valid `queue: NONE` (never `[] NONE`),
     multi-line prev_turns & prompt_parts preserved & injected into next prompt,
     [GROUPAI_HANDOFF] stripped from timeline
  3. 4 bots together -> FIRST/MIDDLE/LAST identities and queue
  4. parallel marker (#并行) bypasses serial
  5. media capture saved & served at /media/<file>
  6. error reporting -> triggers real fault-skip & LAST takeover (not normal speech)
  7. offline @ target -> fails fast (no 240s freeze)
  8. back-to-back /message -> serialized FIFO turns (no interleaving)
  9. CORS origin check -> blocks evil third-party origins with 403, allows https://muse.ai
"""
import base64
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:18765"
ROOT = Path(__file__).resolve().parent.parent
BOTS = ("agent_a", "agent_b", "agent_c", "agent_d")


def req(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=hdrs)
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read())


class FakeBot(threading.Thread):
    def __init__(self, role):
        super().__init__(daemon=True)
        self.role = role
        self.tasks = []
        self.stop_flag = False
        self.fail_next_error = None
        self.delay_sec = 0.0
        self.reply_fn = None

    def run(self):
        while not self.stop_flag:
            try:
                task = req("POST", "/next-task", {"role": self.role})["task"]
            except Exception:
                task = None
            if task:
                self.tasks.append(task)
                if self.delay_sec > 0:
                    time.sleep(self.delay_sec)
                if self.fail_next_error:
                    err = self.fail_next_error
                    self.fail_next_error = None
                    req("POST", "/reply", {"task_id": task["task_id"], "error": err})
                    time.sleep(0.05)
                    continue
                custom_txt = self.reply_fn(task) if self.reply_fn else None
                if custom_txt is not None:
                    body = {"task_id": task["task_id"], "text": custom_txt}
                elif task.get("takeover_last"):
                    body = {
                        "task_id": task["task_id"],
                        "text": f"{self.role}已接管LAST收口",
                    }
                else:
                    body = {
                        "task_id": task["task_id"],
                        "text": (
                            f"{self.role}的回复\n"
                            "[\nGROUPAI_HANDOFF\n]\n"
                            f"task_plan: 合作完成任务\n"
                            "prev_turns:\n"
                            f"- {self.role}: 完成了{self.role}的部分\n\n"
                            f"handoff: {self.role}的接力\n\n"
                            "prompt_parts:\n"
                            f"- {self.role}: 1girl, {self.role}_style\n\n"
                            "shared_snapshot: NONE"
                        ),
                    }
                if self.role == "agent_b" and not task.get("takeover_last"):
                    body["media"] = [{
                        "kind": "image",
                        "mime": "image/png",
                        "name": "a.png",
                        "data_b64": base64.b64encode(b"\x89PNG-fake").decode(),
                    }]
                req("POST", "/reply", body)
            time.sleep(0.08)


def wait_timeline(n, timeout=15):
    deadline = time.time() + timeout
    tl = []
    while time.time() < deadline:
        tl = req("GET", "/state")["timeline"]
        if len(tl) >= n:
            return tl
        time.sleep(0.15)
    raise AssertionError(f"timeline stuck at {len(tl)} < {n}: {tl}")


def bot_list_of(prompt):
    m = re.search(r"participants:\s*\[([^\]]+)\]", prompt)
    assert m, prompt
    return [x.strip() for x in m.group(1).split(",")]


def main():
    test_media_td = tempfile.TemporaryDirectory()
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "relay" / "relay.py"),
         "--port", "18765", "--no-window", "--no-history", "--no-accounts",
         "--media-dir", test_media_td.name]
    )
    bots = {r: FakeBot(r) for r in BOTS}
    try:
        for _ in range(50):
            try:
                req("GET", "/state")
                break
            except Exception:
                time.sleep(0.15)
        for b in bots.values():
            b.start()
        time.sleep(0.4)  # all online

        # 1) single @: only agent_b receives a task
        req("POST", "/message", {"text": "@agent_b 只问你"})
        wait_timeline(2)  # 用户, agent_b
        assert len(bots["agent_b"].tasks) == 1
        assert all(len(bots[r].tasks) == 0 for r in BOTS if r != "agent_b")
        t = bots["agent_b"].tasks[0]
        assert t["bot_list"] == ["agent_b"] and t["initiator"] == "agent_b"
        assert t["is_initiator"] is True
        assert "只问你" in t["prompt"]

        # 2) multi @ (2 bots): verify multi-line handoff & queue: NONE formatting
        req("POST", "/message", {"text": "@agent_a @agent_b 你们一起想想"})
        tl = wait_timeline(2 + 6)  # 用户, 系统, 等待, reply, 等待, reply
        a_t, b_t = bots["agent_a"].tasks[-1], bots["agent_b"].tasks[-1]
        assert a_t["bot_list"] == b_t["bot_list"]
        assert sorted(a_t["bot_list"]) == ["agent_a", "agent_b"]
        initiator = a_t["bot_list"][0]
        second_role = a_t["bot_list"][1]
        first_t = bots[initiator].tasks[-1]
        second_t = bots[second_role].tasks[-1]
        assert "queue: [] NONE" not in first_t["prompt"], first_t["prompt"]
        assert "queue 填 NONE" in first_t["prompt"], first_t["prompt"]
        assert "中继剥离" not in first_t["prompt"], "Must not include unnecessary relay-stripping wording"
        assert "task_plan: <" not in first_t["prompt"], "Must not repeat verbose handoff template"
        assert f"\nparticipants: [{', '.join(first_t['bot_list'])}]\n" in first_t["prompt"], first_t["prompt"]
        assert bot_list_of(first_t["prompt"]) == first_t["bot_list"]
        assert f"role: {initiator} (FIRST)" in first_t["prompt"], first_t["prompt"]
        assert "user_msg: 你们一起想想" in first_t["prompt"], first_t["prompt"]
        reply_who = [e["who"] for e in tl if e["who"] in first_t["bot_list"]][-2:]
        assert reply_who == first_t["bot_list"], (reply_who, first_t["bot_list"])
        assert f"{initiator} 刚说：" not in second_t["prompt"], second_t["prompt"]
        assert "前序接力字段" not in second_t["prompt"], second_t["prompt"]
        assert f"role: {second_role} (LAST/image_owner)" in second_t["prompt"], second_t["prompt"]
        assert "user_msg: 你们一起想想" in second_t["prompt"], second_t["prompt"]
        assert "\nshared_snapshot: NONE\n" in second_t["prompt"], second_t["prompt"]
        # Multi-line prev_turns and prompt_parts MUST survive parse_handoff with `- ` bullet + trailing blank line!
        assert f"\nprev_turns:\n- {initiator}: 完成了{initiator}的部分\n\nhandoff: {initiator}的接力\n\nprompt_parts:\n- {initiator}: 1girl, {initiator}_style\n\nshared_snapshot: NONE\n" in second_t["prompt"], second_t["prompt"]
        assert all("GROUPAI_HANDOFF" not in e["text"] for e in tl), tl

        # 3) four bots together
        req("POST", "/message",
            {"text": "@agent_a @agent_b @agent_c @agent_d 开个会"})
        wait_timeline(8 + 10)  # 用户, 系统, 4×(等待+reply)
        lists = [bots[r].tasks[-1]["bot_list"] for r in BOTS]
        assert all(sorted(l) == sorted(BOTS) for l in lists), lists
        assert len({tuple(l) for l in lists}) == 1, lists
        first, last = lists[0][0], lists[0][-1]
        assert bots[first].tasks[-1]["identity"] == "FIRST"
        assert bots[last].tasks[-1]["identity"] == "LAST"
        assert bots[first].tasks[-1]["queue"] == lists[0][1:]
        assert f"role: {last} (LAST/image_owner)" in bots[last].tasks[-1]["prompt"]

        # 4) single @ + parallel marker bypasses serial
        req("POST", "/message", {"text": "@agent_a 在吗"})
        wait_timeline(18 + 2)
        assert "单聊规则" in bots["agent_a"].tasks[-1]["prompt"]
        req("POST", "/message", {"text": "@agent_a @agent_b #并行 各说一句"})
        tl = wait_timeline(20 + 4)
        assert "并行豁免" in bots["agent_a"].tasks[-1]["prompt"]
        assert all("GROUPAI_HANDOFF" not in e["text"] for e in tl), tl

        # 5) media: agent_b's image saved by relay and served back
        media_events = [e for e in tl if e.get("media")]
        assert media_events, tl
        url = media_events[-1]["media"][0]["url"]
        with urllib.request.urlopen(BASE + url, timeout=10) as resp:
            assert resp.status == 200 and resp.read() == b"\x89PNG-fake"

        # 6) offline @ target fast-fails (no 240s hang!)
        t0 = time.time()
        base_len = len(req("GET", "/state")["timeline"])
        req("POST", "/message", {"text": "@ghost_bot @agent_a 测离线快失败"})
        tl = wait_timeline(base_len + 3, timeout=5)  # 用户, 系统(跳过ghost_bot), agent_a
        assert time.time() - t0 < 5, "Offline target must fail fast!"
        recent_sys = [e["text"] for e in tl[base_len:] if e["kind"] == "system"]
        assert any("ghost_bot" in s and "离线" in s for s in recent_sys), recent_sys

        # 7) error reporting from extension triggers real fault-skip & LAST takeover!
        #    Force both agent_a and agent_b: whichever is LAST fails with error -> FIRST takes over LAST!
        base_len = len(req("GET", "/state")["timeline"])
        # Make agent_c fail on its next task; pair with agent_a so 50% it's FIRST, 50% it's LAST
        # Run two controlled scenarios: first force BOTH roles? No, inspect which one ran!
        bots["agent_c"].fail_next_error = "发送按钮未找到"
        req("POST", "/message", {"text": "@agent_a @agent_c 测故障接管"})
        # Wait until round settles (either agent_c was FIRST -> agent_a runs as LAST, or agent_c was LAST -> agent_a takes over LAST)
        deadline = time.time() + 10
        while time.time() < deadline:
            tl = req("GET", "/state")["timeline"]
            seg = tl[base_len:]
            has_err_sys = any("执行出错（发送按钮未找到）" in e["text"] for e in seg if e["kind"] == "system")
            has_a_reply = any(e["who"] == "agent_a" for e in seg)
            if has_err_sys and has_a_reply:
                # If agent_c was LAST, wait for takeover reply too
                if any("接管 LAST" in e["text"] for e in seg if e["kind"] == "system"):
                    if any("已接管LAST收口" in e["text"] for e in seg if e["who"] == "agent_a"):
                        break
                else:
                    break
            time.sleep(0.15)
        seg = req("GET", "/state")["timeline"][base_len:]
        assert any("执行出错（发送按钮未找到）" in e["text"] for e in seg if e["kind"] == "system"), seg
        assert not any(e["who"] == "agent_c" for e in seg), "Errored bot must NOT appear as normal speech"

        # 8) back-to-back /message calls must serialize FIFO without interleaving!
        bots["agent_a"].delay_sec = 0.25
        bots["agent_b"].delay_sec = 0.25
        base_len = len(req("GET", "/state")["timeline"])
        req("POST", "/message", {"text": "@agent_a @agent_b 第一轮消息"})
        req("POST", "/message", {"text": "@agent_a @agent_b 第二轮消息"})
        tl = wait_timeline(base_len + 12, timeout=15)  # 2 rounds × 6 events each
        seg = tl[base_len:]
        u1 = next(i for i, e in enumerate(seg) if e["kind"] == "user" and "第一轮消息" in e["text"])
        u2 = next(i for i, e in enumerate(seg) if e["kind"] == "user" and "第二轮消息" in e["text"])
        r1_agents = [e["who"] for e in seg[u1:u2] if e["kind"] == "agent"]
        r2_agents = [e["who"] for e in seg[u2:] if e["kind"] == "agent"]
        assert len(r1_agents) == 2 and len(r2_agents) == 2, (r1_agents, r2_agents, seg)
        bots["agent_a"].delay_sec = 0.0
        bots["agent_b"].delay_sec = 0.0

        # 9) CORS origin protection (localhost/127.0.0.1 allowed; evil & external muse.ai blocked with 403)
        allowed_req = urllib.request.Request(BASE + "/state", headers={"Origin": BASE})
        with urllib.request.urlopen(allowed_req, timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Access-Control-Allow-Origin") == BASE

        for blocked_origin in ("https://evil.example.com", "https://muse.ai"):
            evil_req = urllib.request.Request(BASE + "/state", headers={"Origin": blocked_origin})
            try:
                urllib.request.urlopen(evil_req, timeout=5)
                raise AssertionError(f"Disallowed Origin {blocked_origin} must be rejected with 403!")
            except urllib.error.HTTPError as e:
                assert e.code == 403, (blocked_origin, e.code)

        # 10) page refresh / disconnect immediately aborts in-flight task (no 240s freeze!)
        # 10a: explicit /offline while task is in-flight
        bots["agent_d"].stop_flag = True
        time.sleep(0.2)
        base_len = len(req("GET", "/state")["timeline"])
        # Register agent_d with client_id=page1 and claim the task without replying
        req("POST", "/next-task", {"role": "agent_d", "client_id": "page1"})
        req("POST", "/message", {"text": "@agent_d 测断连立即中止"})
        claimed = None
        for _ in range(30):
            claimed = req("POST", "/next-task", {"role": "agent_d", "client_id": "page1"})["task"]
            if claimed:
                break
            time.sleep(0.1)
        assert claimed, "agent_d must claim the task"
        t_abort = time.time()
        req("POST", "/offline", {"role": "agent_d", "client_id": "page1"})
        tl = wait_timeline(base_len + 2, timeout=5)  # 用户 + 系统(执行出错/中断)
        assert time.time() - t_abort < 5, "In-flight task must abort immediately on /offline"
        assert any("中断" in e["text"] for e in tl[base_len:] if e["kind"] == "system"), tl[base_len:]

        # 10b: silent page refresh (new client_id=page2 calls /next-task while page1 task in-flight)
        base_len = len(req("GET", "/state")["timeline"])
        req("POST", "/next-task", {"role": "agent_d", "client_id": "page1"})
        req("POST", "/message", {"text": "@agent_d 测静默刷新中断"})
        claimed2 = None
        for _ in range(30):
            claimed2 = req("POST", "/next-task", {"role": "agent_d", "client_id": "page1"})["task"]
            if claimed2:
                break
            time.sleep(0.1)
        assert claimed2, "agent_d must claim task 2"
        t_ref = time.time()
        req("POST", "/next-task", {"role": "agent_d", "client_id": "page2"})
        tl = wait_timeline(base_len + 2, timeout=5)
        assert time.time() - t_ref < 5, "In-flight task must abort immediately on page refresh (new client_id)"
        assert any("刷新" in e["text"] for e in tl[base_len:] if e["kind"] == "system"), tl[base_len:]

        # 11) history persistence across restart + explicit /reset clears it
        with tempfile.TemporaryDirectory() as td:
            hist_file = str(Path(td) / "history.json")
            p1 = subprocess.Popen(
                [sys.executable, str(ROOT / "relay" / "relay.py"),
                 "--port", "18766", "--no-window", "--no-accounts", "--history", hist_file,
                 "--media-dir", str(Path(td) / "media")]
            )
            try:
                for _ in range(40):
                    try:
                        urllib.request.urlopen("http://127.0.0.1:18766/state", timeout=2)
                        break
                    except Exception:
                        time.sleep(0.1)
                r1 = urllib.request.Request(
                    "http://127.0.0.1:18766/message",
                    data=json.dumps({"text": "持久化测试消息"}).encode(),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                urllib.request.urlopen(r1, timeout=5)
                time.sleep(0.4)
            finally:
                p1.terminate()
                p1.wait(timeout=3)

            p2 = subprocess.Popen(
                [sys.executable, str(ROOT / "relay" / "relay.py"),
                 "--port", "18766", "--no-window", "--no-accounts", "--history", hist_file,
                 "--media-dir", str(Path(td) / "media")]
            )
            try:
                for _ in range(40):
                    try:
                        st2 = json.loads(urllib.request.urlopen("http://127.0.0.1:18766/state", timeout=2).read())
                        break
                    except Exception:
                        time.sleep(0.1)
                assert any("持久化测试消息" in e["text"] for e in st2["timeline"]), st2
                rst = urllib.request.Request(
                    "http://127.0.0.1:18766/reset",
                    data=json.dumps({"clear_media": False}).encode(),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                urllib.request.urlopen(rst, timeout=5)
                st3 = json.loads(urllib.request.urlopen("http://127.0.0.1:18766/state", timeout=2).read())
                assert st3["timeline"] == [], st3
            finally:
                p2.terminate()
                p2.wait(timeout=3)

        # 12) manual /cancel immediately interrupts a stuck/slow round without cascading to next agent
        bots["agent_a"].delay_sec = 6.0
        bots["agent_b"].delay_sec = 6.0
        base_len = len(req("GET", "/state")["timeline"])
        a_before = len(bots["agent_a"].tasks)
        b_before = len(bots["agent_b"].tasks)
        req("POST", "/message", {"text": "@agent_a @agent_b 测手动中断任务"})
        time.sleep(0.5)
        t_cancel = time.time()
        c_res = req("POST", "/cancel", {})
        assert c_res.get("ok") is True and c_res.get("cancelled") is True, c_res
        deadline = time.time() + 5
        while time.time() < deadline:
            seg = req("GET", "/state")["timeline"][base_len:]
            if any("手动中断" in e["text"] for e in seg if e["kind"] == "system"):
                break
            time.sleep(0.1)
        seg = req("GET", "/state")["timeline"][base_len:]
        assert time.time() - t_cancel < 4, "Manual /cancel must abort immediately"
        assert any("手动中断" in e["text"] for e in seg if e["kind"] == "system"), seg
        # At most 1 agent (FIRST) received the task before cancel; the 2nd agent must NOT be dispatched
        dispatched = (len(bots["agent_a"].tasks) - a_before) + (len(bots["agent_b"].tasks) - b_before)
        assert dispatched <= 1, f"Second agent must not be dispatched after cancel (got {dispatched})"
        # A stale POST /status after cancel must NOT resurrect the live timer/status bar!
        req("POST", "/status", {"role": "agent_a", "detail": "已手动中断"})
        assert req("GET", "/state").get("status") == {}, "Stale /status after cancel must be ignored"
        bots["agent_a"].delay_sec = 0.0
        bots["agent_b"].delay_sec = 0.0

        # 13) zero-space glued (no <br>) + bold handoff & non-standard raw handoff fallback never drop handoff!
        base_len = len(req("GET", "/state")["timeline"])
        glued = (
            "正文回答\n[GROUPAI_HANDOFF]participants: [agent_a, agent_b]"
            "queue: NONEuser_msg: 测粘连加粗接力task_plan: 并排分工"
            "prev_turns: 第一位已完成handoff: 请接力收口"
            "prompt_parts: first: side_by_side, photorealisticshared_snapshot: NONE"
        )
        bots["agent_a"].reply_fn = lambda t: glued if "测粘连加粗接力" in t["prompt"] else None
        bots["agent_b"].reply_fn = lambda t: glued if "测粘连加粗接力" in t["prompt"] else None
        req("POST", "/message", {"text": "@agent_a @agent_b 测粘连加粗接力"})
        wait_timeline(base_len + 6, timeout=15)
        order13 = bots["agent_a"].tasks[-1]["bot_list"]
        second13 = bots[order13[1]].tasks[-1]
        assert "\ntask_plan: 并排分工\n" in second13["prompt"], second13["prompt"]
        assert "\nprev_turns:\n- 第一位已完成\n\nhandoff: 请接力收口\n\nprompt_parts:\n- first: side_by_side, photorealistic\n\nshared_snapshot: NONE\n" in second13["prompt"], second13["prompt"]
        hd = req("GET", "/state").get("handoff_debug", {})
        assert order13[0] in hd and set(hd[order13[0]].get("parsed_keys", [])) >= {
            "participants", "queue", "user_msg", "task_plan", "prev_turns",
            "handoff", "prompt_parts", "shared_snapshot"
        }, hd

        # 13b) non-standard custom fields inside [GROUPAI_HANDOFF] still forwarded via raw fallback
        base_len = len(req("GET", "/state")["timeline"])
        raw_weird = "正文回答2\n[GROUPAI_HANDOFF]\n自定义备注：一定要保留这段原始接力内容"
        bots["agent_a"].reply_fn = lambda t: raw_weird if "测原始接力兜底" in t["prompt"] else None
        bots["agent_b"].reply_fn = lambda t: raw_weird if "测原始接力兜底" in t["prompt"] else None
        req("POST", "/message", {"text": "@agent_a @agent_b 测原始接力兜底"})
        wait_timeline(base_len + 6, timeout=15)
        order13b = bots["agent_a"].tasks[-1]["bot_list"]
        second13b = bots[order13b[1]].tasks[-1]
        assert "自定义备注：一定要保留这段原始接力内容" in second13b["prompt"], second13b["prompt"]
        bots["agent_a"].reply_fn = None
        bots["agent_b"].reply_fn = None

        # 14) /state?lite=1 omits timeline & video/mp4 magic bytes are NOT misclassified as audio/mp4
        lite = req("GET", "/state?lite=1")
        assert "timeline" not in lite and "online" in lite and "status" in lite, lite

        base_len = len(req("GET", "/state")["timeline"])
        fake_mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00"
        bots["agent_c"].reply_fn = None
        # Directly test via agent_c single-chat reply with video/mp4 payload
        orig_c_run = bots["agent_c"].reply_fn
        req("POST", "/next-task", {"role": "agent_video_test"})
        req("POST", "/message", {"text": "@agent_video_test 发个视频"})
        vt = None
        for _ in range(30):
            vt = req("POST", "/next-task", {"role": "agent_video_test"})["task"]
            if vt:
                break
            time.sleep(0.1)
        assert vt, "agent_video_test must claim task"
        req("POST", "/reply", {
            "task_id": vt["task_id"],
            "role": "agent_video_test",
            "text": "视频好了",
            "media": [{
                "kind": "video",
                "mime": "video/mp4",
                "name": "clip.mp4",
                "data_b64": base64.b64encode(fake_mp4).decode(),
            }],
        })
        tl14 = wait_timeline(base_len + 2, timeout=5)
        v_ev = [e for e in tl14[base_len:] if e["who"] == "agent_video_test"][-1]
        assert v_ev["media"] and v_ev["media"][0]["mime"] == "video/mp4", v_ev
        assert v_ev["media"][0]["kind"] == "video" and v_ev["media"][0]["url"].endswith(".mp4"), v_ev

        # 15) active-liveness watchdog: periodic generating heartbeats keep long task alive past stall_timeout;
        #     silent frozen extension fails fast at stall_timeout
        p15 = subprocess.Popen(
            [sys.executable, str(ROOT / "relay" / "relay.py"),
             "--port", "18767", "--no-window", "--no-history", "--no-accounts",
             "--media-dir", test_media_td.name,
             "--stall-timeout", "2", "--claim-timeout", "2"]
        )
        try:
            b15 = "http://127.0.0.1:18767"
            def req15(method, path, body=None):
                data = json.dumps(body).encode() if body is not None else None
                r = urllib.request.Request(
                    b15 + path, data=data, method=method,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return json.loads(resp.read())

            for _ in range(40):
                try:
                    req15("GET", "/state?lite=1")
                    break
                except Exception:
                    time.sleep(0.1)

            # 15a: long healthy Muse task (> stall_timeout=2s) kept alive by active heartbeats
            req15("POST", "/next-task", {"role": "slow_muse"})
            req15("POST", "/message", {"text": "@slow_muse 测长耗时保活"})
            t15 = None
            for _ in range(30):
                t15 = req15("POST", "/next-task", {"role": "slow_muse"})["task"]
                if t15:
                    break
                time.sleep(0.08)
            assert t15, "slow_muse must claim task"
            for i in range(5):
                time.sleep(0.7)
                req15("POST", "/status", {
                    "role": "slow_muse",
                    "task_id": t15["task_id"],
                    "detail": f"思考/调用工具中 {i+1}",
                    "state": "generating",
                    "generating": True,
                    "chars": i * 20,
                    "media_count": 0,
                })
            req15("POST", "/reply", {"task_id": t15["task_id"], "role": "slow_muse", "text": "长耗时任务顺利完成"})
            deadline = time.time() + 5
            while time.time() < deadline:
                tl15 = req15("GET", "/state")["timeline"]
                if any(e["who"] == "slow_muse" and "长耗时任务顺利完成" in e["text"] for e in tl15):
                    break
                time.sleep(0.1)
            tl15 = req15("GET", "/state")["timeline"]
            assert any(e["who"] == "slow_muse" and "长耗时任务顺利完成" in e["text"] for e in tl15), tl15

            # 15b: completely silent frozen extension fails fast at stall_timeout (~2s)
            #      AND sends targeted cancel event with task_id to free extension busy=true
            base15 = len(tl15)
            cancel_events = []
            stop_sse = threading.Event()
            def watch_task_sse():
                try:
                    with urllib.request.urlopen(b15 + "/task-stream?role=slow_muse", timeout=10) as resp:
                        cur_ev = ""
                        while not stop_sse.is_set():
                            line = resp.readline()
                            if not line:
                                break
                            s = line.decode("utf-8", errors="ignore").strip()
                            if s.startswith("event:"):
                                cur_ev = s[6:].strip()
                            elif s.startswith("data:") and cur_ev == "cancel":
                                cancel_events.append(json.loads(s[5:].strip() or "{}"))
                                break
                except Exception:
                    pass
            sse_t = threading.Thread(target=watch_task_sse, daemon=True)
            sse_t.start()
            time.sleep(0.15)
            req15("POST", "/message", {"text": "@slow_muse 测无心跳快失败"})
            t15b = None
            for _ in range(30):
                t15b = req15("POST", "/next-task", {"role": "slow_muse"})["task"]
                if t15b:
                    break
                time.sleep(0.08)
            assert t15b, "slow_muse must claim 15b task"
            t_silent = time.time()
            deadline = time.time() + 8
            while time.time() < deadline:
                seg15 = req15("GET", "/state")["timeline"][base15:]
                if any("无响应心跳" in e["text"] for e in seg15 if e["kind"] == "system"):
                    break
                time.sleep(0.15)
            seg15 = req15("GET", "/state")["timeline"][base15:]
            assert any("无响应心跳" in e["text"] for e in seg15 if e["kind"] == "system"), seg15
            assert time.time() - t_silent < 6, "Frozen extension must abort quickly at stall_timeout"
            sse_t.join(timeout=2)
            stop_sse.set()
            assert cancel_events and cancel_events[0].get("task_id") == t15b["task_id"], cancel_events
        finally:
            p15.terminate()
            try:
                p15.wait(timeout=3)
            except Exception:
                p15.kill()

        # 16) mid-sentence [GROUPAI_HANDOFF] in normal prose must NEVER be truncated!
        prose_sample = (
            "对，亲爱的，模板里只有开头的 [GROUPAI_HANDOFF]，没有结尾的 [/GROUPAI_HANDOFF]，"
            "是姐姐自己多加的。姐姐刚核对了 skill 原文，以后严格按模板写，不加结尾标记。"
        )
        base16 = len(req("GET", "/state")["timeline"])
        bots["agent_a"].reply_fn = lambda t: prose_sample if "模板有没有结尾" in t["prompt"] else None
        req("POST", "/message", {"text": "@agent_a 模板有没有结尾"})
        tl16 = wait_timeline(base16 + 2, timeout=10)
        a_ev16 = [e for e in tl16[base16:] if e["who"] == "agent_a"][-1]
        assert a_ev16["text"] == prose_sample, a_ev16["text"]

        # 16b) multi-agent reply mentioning [GROUPAI_HANDOFF] in prose AND appending a real block at the end
        base16b = len(req("GET", "/state")["timeline"])
        mixed_reply = (
            prose_sample
            + "\n[GROUPAI_HANDOFF]\nparticipants: [agent_a, agent_b]\nqueue: NONE\n"
            "task_plan: 测试正文提及加真实接力\nhandoff: 请继续\n[/GROUPAI_HANDOFF]"
        )
        bots["agent_a"].reply_fn = lambda t: mixed_reply if "测正文提接力" in t["prompt"] else None
        bots["agent_b"].reply_fn = lambda t: mixed_reply if "测正文提接力" in t["prompt"] else None
        req("POST", "/message", {"text": "@agent_a @agent_b 测正文提接力"})
        tl16b = wait_timeline(base16b + 6, timeout=10)
        order16 = bots["agent_a"].tasks[-1]["bot_list"]
        first_ev16 = [e for e in tl16b[base16b:] if e["who"] == order16[0]][-1]
        second16 = bots[order16[1]].tasks[-1]
        assert first_ev16["text"] == prose_sample, first_ev16["text"]
        handoff_sec16 = second16["prompt"].split("user_msg:", 1)[1]
        assert "task_plan: 测试正文提及加真实接力" in handoff_sec16, handoff_sec16
        assert "handoff: 请继续" in handoff_sec16, handoff_sec16
        assert "[/GROUPAI_HANDOFF]" not in handoff_sec16, handoff_sec16
        bots["agent_a"].reply_fn = None
        bots["agent_b"].reply_fn = None

        # 17) /media/ supports HTTP Range (206 Partial Content + Accept-Ranges) & 416 on invalid range
        media_url17 = media_events[-1]["media"][0]["url"]
        r_part = urllib.request.Request(BASE + media_url17, headers={"Range": "bytes=0-3"})
        with urllib.request.urlopen(r_part, timeout=5) as resp:
            assert resp.status == 206, resp.status
            assert resp.headers.get("Accept-Ranges") == "bytes"
            assert resp.headers.get("Content-Range", "").startswith("bytes 0-3/"), resp.headers.get("Content-Range")
            assert resp.read() == b"\x89PNG", "Partial content must match first 4 bytes"
        r_bad = urllib.request.Request(BASE + media_url17, headers={"Range": "bytes=99999-100000"})
        try:
            urllib.request.urlopen(r_bad, timeout=5)
            raise AssertionError("Out-of-range request must return 416")
        except urllib.error.HTTPError as e:
            assert e.code == 416, e.code

        # 17b) /cancel clears task_liveness immediately
        assert req("POST", "/cancel", {}).get("ok") is True
        assert req("GET", "/state?lite=1").get("liveness") == {}

        # 18) Security hardening: GET /offline & GET /next-task -> 405; HTML/SVG media neutralized;
        #     SSRF loopback source_url blocked; non-dict JSON POST -> 400
        for forbidden_get in ("/offline?role=agent_a", "/next-task?role=agent_a"):
            try:
                urllib.request.urlopen(BASE + forbidden_get, timeout=5)
                raise AssertionError(f"GET {forbidden_get} must be rejected with 405")
            except urllib.error.HTTPError as e:
                assert e.code == 405, (forbidden_get, e.code)

        bad_json_req = urllib.request.Request(
            BASE + "/message", data=b"[1, 2, 3]", method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(bad_json_req, timeout=5)
            raise AssertionError("Non-object JSON POST must return 400")
        except urllib.error.HTTPError as e:
            assert e.code == 400, e.code

        base18 = len(req("GET", "/state")["timeline"])
        req("POST", "/next-task", {"role": "sec_bot"})
        req("POST", "/message", {"text": "@sec_bot 安全媒体测试"})
        st18 = None
        for _ in range(30):
            st18 = req("POST", "/next-task", {"role": "sec_bot"})["task"]
            if st18:
                break
            time.sleep(0.1)
        assert st18
        req("POST", "/reply", {
            "task_id": st18["task_id"],
            "role": "sec_bot",
            "text": "附件测试",
            "media": [
                {
                    "kind": "file",
                    "mime": "text/html",
                    "name": "evil.html",
                    "data_b64": base64.b64encode(b"<script>alert(1)</script>").decode(),
                },
                {
                    "kind": "image",
                    "mime": "image/svg+xml",
                    "name": "xss.svg",
                    "data_b64": base64.b64encode(b"<svg onload=alert(1)></svg>").decode(),
                },
                {
                    "kind": "image",
                    "mime": "image/png",
                    "name": "ssrf.png",
                    "source_url": f"{BASE}/state",
                },
            ],
        })
        tl18 = wait_timeline(base18 + 2, timeout=5)
        sec_ev = [e for e in tl18[base18:] if e["who"] == "sec_bot"][-1]
        assert len(sec_ev["media"]) == 2, f"SSRF item must be blocked, got: {sec_ev['media']}"
        for m in sec_ev["media"]:
            assert m["url"].endswith(".bin"), m
            assert m["mime"] == "application/octet-stream", m
            with urllib.request.urlopen(BASE + m["url"], timeout=5) as resp:
                assert resp.headers.get("Content-Type") == "application/octet-stream"
                assert resp.headers.get("X-Content-Type-Options") == "nosniff"
                assert "attachment" in (resp.headers.get("Content-Disposition") or "")

        # 19) Parsing hardening: email in message NOT parsed as @mention; bold **[GROUPAI_HANDOFF]**
        #     parsed cleanly; inline `queue:` inside multi-line handoff prose NOT split/overwritten
        base19 = len(req("GET", "/state")["timeline"])
        bold_handoff_reply = (
            "收到邮箱啦\n"
            "**[GROUPAI_HANDOFF]**\n"
            "participants: [agent_a, agent_b]\n"
            "queue: NONE\n"
            "task_plan: 测试粗体与正文内字段名\n"
            "prev_turns:\n"
            "- agent_a: 核对了邮箱字段\n"
            "handoff: 请确认 queue: 是否正常且 participants: 无误\n"
            "prompt_parts:\n"
            "- agent_a: clean studio portrait\n"
            "shared_snapshot: NONE"
        )
        bots["agent_a"].reply_fn = lambda t: bold_handoff_reply if "2668807876@qq.com" in t["prompt"] else None
        bots["agent_b"].reply_fn = lambda t: bold_handoff_reply if "2668807876@qq.com" in t["prompt"] else None
        req("POST", "/message", {"text": "@agent_a @agent_b 联系 2668807876@qq.com 查一下"})
        tl19 = wait_timeline(base19 + 6, timeout=10)
        seg19 = tl19[base19:]
        assert not any("qq" in e["text"] and "离线" in e["text"] for e in seg19 if e["kind"] == "system"), seg19
        order19 = bots["agent_a"].tasks[-1]["bot_list"]
        first19 = bots[order19[0]].tasks[-1]
        second19 = bots[order19[1]].tasks[-1]
        assert "user_msg: 联系 2668807876@qq.com 查一下" in first19["prompt"], first19["prompt"]
        assert "handoff: 请确认 queue: 是否正常且 participants: 无误" in second19["prompt"], second19["prompt"]
        assert all("GROUPAI_HANDOFF" not in e["text"] for e in seg19), seg19
        bots["agent_a"].reply_fn = None
        bots["agent_b"].reply_fn = None

        # 20) Role name case-insensitivity deduplicates online entries cleanly
        req("POST", "/next-task", {"role": "AGENT_A"})
        online20 = req("GET", "/state?lite=1")["online"]
        assert sum(1 for k in online20 if k.lower() == "agent_a") == 1, online20

        # 21) Stdlib RFC 6455 WebSocket frame encode/decode round-trip (small, 16-bit, 64-bit, masked/unmasked)
        sys.path.insert(0, str(ROOT / "headless"))
        from cdp import decode_ws_frame, encode_ws_frame
        for sample in (b"hello", b"x" * 300, b"y" * 70000):
            for mask_flag in (True, False):
                wire = encode_ws_frame(sample, opcode=0x1, mask=mask_flag)
                pos = [0]
                def _reader(n):
                    chunk = wire[pos[0]:pos[0] + n]
                    pos[0] += n
                    return chunk
                fin, op, decoded = decode_ws_frame(_reader)
                assert fin is True and op == 0x1 and decoded == sample

        # 22) AccountManager + /accounts/* REST APIs + legacy agents.json auto-migration
        with tempfile.TemporaryDirectory() as td22:
            td22_path = Path(td22)
            # Seed a legacy agents.json to verify seamless auto-migration into accounts.json
            (td22_path / "agents.json").write_text(json.dumps({
                "agents": [{
                    "role": "April",
                    "side_chat_url": "https://muse.ai/thread/11111111-2222-3333-4444-555555555555",
                    "profile_dir": "profiles/april",
                }]
            }), encoding="utf-8")
            acct_file = td22_path / "accounts.json"
            p22 = subprocess.Popen(
                [sys.executable, str(ROOT / "relay" / "relay.py"),
                 "--port", "18768", "--no-window", "--no-history",
                 "--accounts", str(acct_file), "--no-autostart",
                 "--media-dir", str(td22_path / "media")]
            )
            try:
                b22 = "http://127.0.0.1:18768"
                def req22(method, path, body=None):
                    data = json.dumps(body).encode() if body is not None else None
                    r = urllib.request.Request(
                        b22 + path, data=data, method=method,
                        headers={"Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return json.loads(resp.read())

                def raw_req22(method, path, body=None):
                    data = json.dumps(body).encode() if body is not None else None
                    r = urllib.request.Request(
                        b22 + path, data=data, method=method,
                        headers={"Content-Type": "application/json"},
                    )
                    try:
                        with urllib.request.urlopen(r, timeout=5) as resp:
                            return resp.status, resp.read().decode("utf-8", "replace")
                    except urllib.error.HTTPError as e:
                        return e.code, e.read().decode("utf-8", "replace")

                for _ in range(40):
                    try:
                        snap22 = req22("GET", "/accounts")
                        break
                    except Exception:
                        time.sleep(0.1)
                assert len(snap22["accounts"]) == 1, snap22
                acc0 = snap22["accounts"][0]
                aid = acc0["id"]
                assert acc0["role"] == "April"
                assert acc0["session_id"] == "11111111-2222-3333-4444-555555555555"

                # Create a new session directly via API
                c22 = req22("POST", "/accounts/create-session", {"account_id": aid, "title": "新群聊房间"})
                assert c22["ok"] is True and c22["session"]["title"] == "新群聊房间", c22
                new_sid = c22["session"]["session_id"]
                assert c22["account"]["session_id"] == new_sid

                # Switch back to original session
                s22 = req22("POST", "/accounts/session", {
                    "account_id": aid,
                    "session_id": "11111111-2222-3333-4444-555555555555",
                    "title": "原旁路",
                })
                assert s22["ok"] is True and s22["account"]["session_id"] == "11111111-2222-3333-4444-555555555555"

                # Toggle group participation & rename role
                t22 = req22("POST", "/accounts/toggle", {"account_id": aid, "active": False})
                assert t22["ok"] is True and t22["account"]["active"] is False
                rn22 = req22("POST", "/accounts/rename", {"account_id": aid, "role": "April_New"})
                assert rn22["ok"] is True and rn22["account"]["role"] == "April_New"

                # 23) Multi-group management + hard constraint: prohibit duplicate account_id in one group!
                g_init = req22("GET", "/groups")["groups"]
                assert len(g_init) == 1 and g_init[0]["id"] == "default", g_init

                # Create a second group
                cg = req22("POST", "/groups/create", {"name": "闺蜜小群"})
                assert cg["ok"] is True and cg["group"]["name"] == "闺蜜小群", cg
                g2_id = cg["group"]["id"]

                # Rename the second group
                rg = req22("POST", "/groups/rename", {"group_id": g2_id, "name": "深夜小群"})
                assert rg["ok"] is True and rg["group"]["name"] == "深夜小群", rg

                # Add account's session #1 to group 2 -> succeeds
                add1 = req22("POST", "/groups/members/add", {
                    "group_id": g2_id,
                    "account_id": aid,
                    "session_id": "11111111-2222-3333-4444-555555555555",
                    "title": "会话一",
                })
                assert add1["ok"] is True and len(add1["group"]["members"]) == 1, add1

                # Attempt to add a DIFFERENT session of the SAME account into the SAME group -> MUST return 400!
                dup_code, dup_body = raw_req22("POST", "/groups/members/add", {
                    "group_id": g2_id,
                    "account_id": aid,
                    "session_id": new_sid,
                    "title": "会话二",
                })
                assert dup_code == 400 and "禁止添加同一账号" in dup_body, (dup_code, dup_body)

                # Same account CAN join a DIFFERENT group (default) with its other session (new_sid)!
                rm_def = req22("POST", "/groups/members/remove", {"group_id": "default", "account_id": aid})
                assert rm_def["ok"] is True
                add_def = req22("POST", "/groups/members/add", {
                    "group_id": "default",
                    "account_id": aid,
                    "session_id": new_sid,
                    "title": "新群聊房间",
                })
                assert add_def["ok"] is True and add_def["group"]["members"][0]["session_id"] == new_sid, add_def

                # Update member's session in place in group 2 -> succeeds
                upd = req22("POST", "/groups/members/update", {
                    "group_id": g2_id,
                    "account_id": aid,
                    "session_id": new_sid,
                })
                assert upd["ok"] is True and upd["group"]["members"][0]["session_id"] == new_sid, upd

                # Remove account from pool -> MUST cascade-remove from ALL groups!
                rm22 = req22("POST", "/accounts/remove", {"account_id": aid})
                assert rm22["ok"] is True
                assert req22("GET", "/accounts")["accounts"] == []
                g_after_rm = req22("GET", "/groups")["groups"]
                assert all(len(g["members"]) == 0 for g in g_after_rm), g_after_rm

                # Delete group 2 -> succeeds
                dg = req22("POST", "/groups/delete", {"group_id": g2_id})
                assert dg["ok"] is True
                assert [g["id"] for g in req22("GET", "/groups")["groups"]] == ["default"]
            finally:
                p22.terminate()
                try:
                    p22.wait(timeout=3)
                except Exception:
                    p22.kill()

        print("ALL 23 REGRESSION SUITES PASSED: single-@, multi-line handoff, 4 bots, "
              "parallel, media, offline fast-fail, error fault-skip/takeover, FIFO turns, CORS, "
              "refresh/disconnect abort, persistent history+reset, manual /cancel, glued/raw handoff, "
              "lite state + video/mp4 mime, active-liveness watchdog + targeted cancel, "
              "inline prose [GROUPAI_HANDOFF] safe, media Range 206/416, security (405/XSS/SSRF/400), "
              "email/bold/prose-key parsing, role case canonicalization, RFC6455 WS framing, "
              "AccountManager & /accounts/* session APIs, Multi-group & unique-account-per-group enforcement")
    finally:
        for b in bots.values():
            b.stop_flag = True
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        test_media_td.cleanup()


if __name__ == "__main__":
    main()
