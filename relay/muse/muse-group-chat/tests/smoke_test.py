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

                # Create a third free session for later update testing
                c23_3 = req22("POST", "/accounts/create-session", {"account_id": aid, "title": "第三房间"})
                assert c23_3["ok"] is True
                third_sid = c23_3["session"]["session_id"]

                # Remove aid from default first so we can cleanly test cross-group session uniqueness
                rm_def = req22("POST", "/groups/members/remove", {"group_id": "default", "account_id": aid})
                assert rm_def["ok"] is True

                # Add account's session #1 to group 2 -> succeeds
                add1 = req22("POST", "/groups/members/add", {
                    "group_id": g2_id,
                    "account_id": aid,
                    "session_id": "11111111-2222-3333-4444-555555555555",
                    "title": "会话一",
                })
                assert add1["ok"] is True and len(add1["group"]["members"]) == 1, add1

                # Constraint 1: Attempt to add a DIFFERENT session of the SAME account into the SAME group -> MUST return 400!
                dup_code, dup_body = raw_req22("POST", "/groups/members/add", {
                    "group_id": g2_id,
                    "account_id": aid,
                    "session_id": new_sid,
                    "title": "会话二",
                })
                assert dup_code == 400 and "禁止添加同一账号" in dup_body, (dup_code, dup_body)

                # Constraint 2: Attempt to add the SAME session already bound in group 2 into default -> MUST return 400!
                occ_code, occ_body = raw_req22("POST", "/groups/members/add", {
                    "group_id": "default",
                    "account_id": aid,
                    "session_id": "11111111-2222-3333-4444-555555555555",
                    "title": "重复会话",
                })
                assert occ_code == 400 and "已被群聊" in occ_body, (occ_code, occ_body)

                # Constraint 3: Same account CAN join a DIFFERENT group (default) with its other FREE session (new_sid)!
                add_def = req22("POST", "/groups/members/add", {
                    "group_id": "default",
                    "account_id": aid,
                    "session_id": new_sid,
                    "title": "新群聊房间",
                })
                assert add_def["ok"] is True and add_def["group"]["members"][0]["session_id"] == new_sid, add_def

                # Constraint 2 on update: Attempt to switch group 2's member to new_sid (occupied by default) -> MUST return 400!
                upd_occ_code, upd_occ_body = raw_req22("POST", "/groups/members/update", {
                    "group_id": g2_id,
                    "account_id": aid,
                    "session_id": new_sid,
                })
                assert upd_occ_code == 400 and "已被群聊" in upd_occ_body, (upd_occ_code, upd_occ_body)

                # Update member's session in place in group 2 to a FREE session (third_sid) -> succeeds
                upd = req22("POST", "/groups/members/update", {
                    "group_id": g2_id,
                    "account_id": aid,
                    "session_id": third_sid,
                })
                assert upd["ok"] is True and upd["group"]["members"][0]["session_id"] == third_sid, upd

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

        # 24) True concurrency:
        # 24a: Separate single-@ messages in the SAME group run concurrently (fast @agent_b overtakes slow @agent_a!)
        bots["agent_a"].delay_sec = 0.7
        bots["agent_b"].delay_sec = 0.05
        base_len = len(req("GET", "/state")["timeline"])
        t_conc = time.time()
        req("POST", "/message", {"text": "@agent_a 慢速单聊任务"})
        time.sleep(0.08)
        req("POST", "/message", {"text": "@agent_b 快速单聊任务"})
        tl = wait_timeline(base_len + 4, timeout=10)
        elapsed_conc = time.time() - t_conc
        seg = tl[base_len:]
        agent_replies = [e["who"] for e in seg if e["kind"] == "agent"]
        assert agent_replies == ["agent_b", "agent_a"], (
            f"Expected fast @agent_b to finish before slow @agent_a concurrently, got {agent_replies}"
        )
        assert elapsed_conc < 1.3, f"Separate single-@ turns should overlap, took {elapsed_conc:.2f}s"
        bots["agent_a"].delay_sec = 0.0
        bots["agent_b"].delay_sec = 0.0

        # 24b: Same-account multi-session concurrency across groups + per-group targeted cancel + same-session serialization
        sys.path.insert(0, str(ROOT / "relay"))
        sys.path.insert(0, str(ROOT / "headless"))
        import relay as relay_mod
        import manager as manager_mod

        c_room = relay_mod.Room()

        class _MockMgr:
            def get_account_copy(self, aid):
                return {"id": aid, "role": "April", "session_id": "sess-default"}
            def _get_pending_rename(self, aid, sid):
                return ""
            def _clear_pending_rename(self, aid, sid):
                pass

        w_conc = manager_mod.MuseRpcWorker(_MockMgr(), "acc_conc", c_room)
        q_conc, canon_conc = c_room.subscribe_tasks("April", client_id=w_conc.client_id, version="test")
        w_conc._task_q = q_conc
        w_conc._registered_role = canon_conc

        in_flight_peak = [0]
        cur_running = [0]
        run_lock = threading.Lock()
        cancel_calls = []

        def _mock_eval(fn, *args, **kw):
            if fn == "cancelTurn":
                cancel_calls.append(args)
                return {"ok": True}
            if fn == "runTurn":
                opts = args[0]
                sid = opts["sessionId"]
                with run_lock:
                    cur_running[0] += 1
                    in_flight_peak[0] = max(in_flight_peak[0], cur_running[0])
                try:
                    time.sleep(0.35 if sid == "sess-g1" else 0.15)
                    return {"cancelled": False, "text": f"reply:{sid}", "media": []}
                finally:
                    with run_lock:
                        cur_running[0] -= 1
            return {}

        w_conc.eval_rpc = _mock_eval

        def _pump():
            while not w_conc.stop_event.is_set():
                try:
                    ev, data = q_conc.get(timeout=0.05)
                    if ev == "wakeup":
                        w_conc._maybe_claim_task(canon_conc)
                    elif ev == "cancel":
                        w_conc.cancel_active_turn((data or {}).get("task_id", ""))
                except Exception:
                    pass

        pumper = threading.Thread(target=_pump, daemon=True)
        pumper.start()
        try:
            res_box = {}
            def _ask_bg(key, gid, sid):
                res_box[key] = c_room.ask(
                    "April", f"hi {key}", {"group_id": gid, "session_id": sid}
                )

            t1 = threading.Thread(target=_ask_bg, args=("g1", "grp_1", "sess-g1"))
            t2 = threading.Thread(target=_ask_bg, args=("g2", "grp_2", "sess-g2"))
            t_start = time.time()
            t1.start(); t2.start()
            t1.join(timeout=5); t2.join(timeout=5)
            assert in_flight_peak[0] == 2, f"Expected peak concurrency 2 across sessions, got {in_flight_peak[0]}"
            assert res_box["g1"]["text"] == "reply:sess-g1" and res_box["g2"]["text"] == "reply:sess-g2", res_box
            assert time.time() - t_start < 0.7, "Two sessions on same account should run concurrently!"

            # Same session_id must serialize (peak == 1) and both succeed
            in_flight_peak[0] = 0
            res_box.clear()
            t3 = threading.Thread(target=_ask_bg, args=("s1a", "grp_1", "sess-g1"))
            t4 = threading.Thread(target=_ask_bg, args=("s1b", "grp_1", "sess-g1"))
            t3.start(); t4.start()
            t3.join(timeout=5); t4.join(timeout=5)
            assert in_flight_peak[0] == 1, f"Same session must serialize (peak 1), got {in_flight_peak[0]}"
            assert res_box["s1a"]["text"] == "reply:sess-g1" and res_box["s1b"]["text"] == "reply:sess-g1", res_box

            # Group-scoped cancel cancels ONLY grp_1 while grp_2 completes normally!
            res_box.clear()
            cancel_calls.clear()
            t5 = threading.Thread(target=_ask_bg, args=("cg1", "grp_1", "sess-g1"))
            t6 = threading.Thread(target=_ask_bg, args=("cg2", "grp_2", "sess-g2"))
            t5.start(); t6.start()
            time.sleep(0.06)
            assert c_room.cancel_group("grp_1") is True
            t5.join(timeout=5); t6.join(timeout=5)
            assert res_box["cg1"].get("cancelled") is True, res_box["cg1"]
            assert res_box["cg2"]["text"] == "reply:sess-g2", res_box["cg2"]
        finally:
            w_conc.stop_event.set()
            pumper.join(timeout=1)

        # 25) Queued-request tray above composer:
        # 25a: Blocked single-@ queues instead of emitting immediately, then auto-sends when lock releases
        bots["agent_a"].delay_sec = 0.6
        base_len = len(req("GET", "/state")["timeline"])
        r25_1 = req("POST", "/message", {"text": "@agent_a 队列测试第一条"})
        assert r25_1.get("queued") is False, r25_1
        time.sleep(0.08)
        r25_2 = req("POST", "/message", {"text": "@agent_a 队列测试第二条"})
        assert r25_2.get("queued") is True and r25_2.get("queue_id"), r25_2
        q_state = req("GET", "/state").get("queues", {}).get("default", [])
        assert len(q_state) == 1 and q_state[0]["id"] == r25_2["queue_id"], q_state
        assert "agent_a" in q_state[0]["blocked_by"], q_state
        # Second user message must NOT have entered timeline yet while queued
        cur_tl = req("GET", "/state")["timeline"][base_len:]
        assert not any("队列测试第二条" in e["text"] for e in cur_tl), cur_tl
        # After first finishes, second auto-dispatches and completes
        tl = wait_timeline(base_len + 4, timeout=10)
        assert req("GET", "/state").get("queues", {}).get("default", []) == []
        seg = tl[base_len:]
        i_u1 = next(i for i, e in enumerate(seg) if e["kind"] == "user" and "队列测试第一条" in e["text"])
        i_u2 = next(i for i, e in enumerate(seg) if e["kind"] == "user" and "队列测试第二条" in e["text"])
        assert any(e["who"] == "agent_a" for e in seg[i_u1:i_u2]), seg
        assert any(e["who"] == "agent_a" for e in seg[i_u2:]), seg

        # 25b: #并行 blocked by busy agent_a queues, and POST /queue/cancel drops it cleanly without disturbing agent_a
        base_len = len(req("GET", "/state")["timeline"])
        req("POST", "/message", {"text": "@agent_a 保持运行的任务"})
        time.sleep(0.08)
        r25_c = req("POST", "/message", {"text": "@agent_a @agent_b #并行 被取消的并行消息"})
        assert r25_c.get("queued") is True and r25_c.get("queue_id"), r25_c
        c25 = req("POST", "/queue/cancel", {"group_id": "default", "queue_id": r25_c["queue_id"]})
        assert c25.get("ok") is True and c25.get("cancelled") is True, c25
        assert req("GET", "/state").get("queues", {}).get("default", []) == []
        tl = wait_timeline(base_len + 2, timeout=10)
        seg = tl[base_len:]
        assert any(e["who"] == "agent_a" for e in seg), seg
        assert not any("被取消的并行消息" in e["text"] for e in seg), seg

        # 25c: POST /queue/send-now interrupts ONLY the conflicting busy turn (agent_a) and sends immediately,
        #      leaving an unrelated concurrent turn (agent_b) completely undisturbed!
        bots["agent_a"].delay_sec = 1.5
        bots["agent_b"].delay_sec = 0.4
        base_len = len(req("GET", "/state")["timeline"])
        req("POST", "/message", {"text": "@agent_a 被插队终止的慢任务"})
        req("POST", "/message", {"text": "@agent_b 不受影响的并发任务"})
        time.sleep(0.12)
        r25_f = req("POST", "/message", {"text": "@agent_a 立即插队的新消息"})
        assert r25_f.get("queued") is True and r25_f.get("queue_id"), r25_f
        bots["agent_a"].delay_sec = 0.05
        t_force = time.time()
        f25 = req("POST", "/queue/send-now", {"group_id": "default", "queue_id": r25_f["queue_id"]})
        assert f25.get("ok") is True and f25.get("dispatched") is True and f25.get("interrupted_turns", 0) >= 1, f25
        # Forced user message must be emitted immediately (< 0.8s), NOT waiting 1.5s for the slow task!
        emitted_in = None
        deadline = time.time() + 6
        while time.time() < deadline:
            seg = req("GET", "/state")["timeline"][base_len:]
            has_b = any(e["who"] == "agent_b" for e in seg)
            has_forced_u = any(e["kind"] == "user" and "立即插队的新消息" in e["text"] for e in seg)
            if has_forced_u and emitted_in is None:
                emitted_in = time.time() - t_force
            if has_b and has_forced_u:
                i_fu = next(i for i, e in enumerate(seg) if e["kind"] == "user" and "立即插队的新消息" in e["text"])
                if any(e["who"] == "agent_a" for e in seg[i_fu:]):
                    break
            time.sleep(0.08)
        seg = req("GET", "/state")["timeline"][base_len:]
        assert emitted_in is not None and emitted_in < 0.8, f"Forced send-now should dispatch immediately, took {emitted_in}s"
        assert any(e["who"] == "agent_b" for e in seg), f"Unrelated agent_b should not be interrupted: {seg}"
        i_fu = next(i for i, e in enumerate(seg) if e["kind"] == "user" and "立即插队的新消息" in e["text"])
        assert not any(e["who"] == "agent_a" for e in seg[:i_fu]), f"Interrupted slow agent_a reply must be discarded: {seg}"
        assert any(e["who"] == "agent_a" for e in seg[i_fu:]), f"Forced agent_a message must complete: {seg}"
        bots["agent_a"].delay_sec = 0.0
        bots["agent_b"].delay_sec = 0.0

        # 26) Audit Hardening: retired /relay-templates (404), Host/port Origin checks, HEAD /media, safe /status & /reply, collab.py edge cases
        try:
            req("GET", "/relay-templates")
            raise AssertionError("Retired /relay-templates must return 404")
        except urllib.error.HTTPError as e:
            assert e.code == 404, e.code

        # Host header check (DNS rebinding protection) & bound-port Origin enforcement
        for bad_hdrs in ({"Host": "evil.example.com"}, {"Origin": "http://127.0.0.1:19999"}):
            bad_req = urllib.request.Request(BASE + "/state?lite=1", headers=bad_hdrs)
            try:
                urllib.request.urlopen(bad_req, timeout=5)
                raise AssertionError(f"Headers {bad_hdrs} must be rejected with 403")
            except urllib.error.HTTPError as e:
                assert e.code == 403, (bad_hdrs, e.code)

        # HEAD /media/<file> returns 200 with Content-Length and empty body
        head_req = urllib.request.Request(BASE + media_url17, method="HEAD")
        with urllib.request.urlopen(head_req, timeout=5) as hr:
            assert hr.status == 200
            assert int(hr.headers.get("Content-Length") or 0) > 0
            assert hr.read() == b""

        # Malformed /status types & non-list /reply media must not crash server
        st_bad = req("POST", "/status", {"role": "agent_a", "detail": "ok", "chars": "not-an-int", "media_count": {"x": 1}})
        assert st_bad.get("ok") is True, st_bad
        rp_bad = req("POST", "/reply", {"task_id": "nonexistent_tid", "text": "x", "media": "not-a-list"})
        assert rp_bad.get("ok") is False, rp_bad

        # Approvals API sanity checks in pure-relay mode
        ap_list = req("GET", "/approvals")
        assert isinstance(ap_list.get("approvals"), list), ap_list
        assert "approvals" in req("GET", "/state?lite=1")
        try:
            req("POST", "/approvals/decide", {"account_id": "a1", "approval_id": "ap1", "decision": "allow_once"})
            raise AssertionError("POST /approvals/decide with --no-accounts must return 503")
        except urllib.error.HTTPError as e:
            assert e.code == 503, e.code

        # AccountManager approval enrichment + decide_approval unit verification
        class _MockApWorker:
            def __init__(self):
                self.calls = []
                self._ready_event = threading.Event()
            def sync_room_registration(self):
                pass
            def decide_approval(self, ap_id, dec, always_scope="", reason=""):
                self.calls.append((ap_id, dec, always_scope, reason))
                return {"ok": True, "approval": {"approval_id": ap_id, "decision": dec}, "pending": []}
        with tempfile.TemporaryDirectory() as td_ap:
            ap_cfg_path = Path(td_ap) / "accounts.json"
            ap_cfg_path.write_text(json.dumps({
                "accounts": [{"id": "a_ap", "role": "Anne", "session_id": "s-ap1", "active": True,
                              "sessions": [{"session_id": "s-ap1", "title": "群房间", "can_send_messages": True}]}],
                "groups": [{"id": "g_ap", "name": "审批测试群",
                            "members": [{"account_id": "a_ap", "session_id": "s-ap1", "session_title": "群房间"}]}],
            }), encoding="utf-8")
            ap_room = relay_mod.Room()
            ap_mgr = manager_mod.AccountManager(ap_room, config_path=str(ap_cfg_path))
            mw = _MockApWorker()
            ap_mgr._workers["a_ap"] = mw
            enriched_ap = ap_mgr._enrich_approvals("a_ap", "Anne", [{
                "approval_id": "ap_001", "title": "允许访问外部域名", "thread_id": "s-ap1",
                "decision_options": [{"kind": "allow_once", "label": "仅本次允许", "always_scope": ""}],
            }])
            assert enriched_ap[0]["group_id"] == "g_ap" and enriched_ap[0]["group_name"] == "审批测试群", enriched_ap
            ap_room.update_approvals("a_ap", enriched_ap)
            assert len(ap_room.approvals_snapshot()) == 1
            bad_dec = ap_mgr.decide_approval("a_ap", "ap_001", "invalid_action")
            assert bad_dec["ok"] is False, bad_dec
            ok_dec = ap_mgr.decide_approval("a_ap", "ap_001", "allow_always", always_scope="destination_domain")
            assert ok_dec["ok"] is True and mw.calls == [("ap_001", "allow_always", "destination_domain", "")], (ok_dec, mw.calls)

            # Deleted Muse session must NOT be resurrected on refresh and MUST be pruned from groups & node_bindings!
            ap_mgr._groups["g_ap"]["collab"] = {"main_id": "builtin_main", "backup_id": "", "backup_ids": [], "parallel_id": "", "node_bindings": {"n_first": "a_ap"}}
            ap_mgr._update_account_sessions("a_ap", [
                {"session_id": "s-alive", "title": "存活会话", "can_send_messages": True, "is_primary": True},
            ])
            acc_after = ap_mgr.get_account_copy("a_ap")
            assert [s["session_id"] for s in acc_after["sessions"]] == ["s-alive"], acc_after["sessions"]
            assert acc_after["session_id"] == "s-alive", acc_after
            grp_after = ap_mgr.get_group_copy("g_ap")
            assert grp_after["members"] == [], grp_after["members"]
            assert grp_after["collab"]["node_bindings"] == {}, grp_after["collab"]
            # Newly created draft session (in pending_renames) IS still preserved across refresh
            cr_draft = ap_mgr.create_session("a_ap", title="本地草稿")
            draft_sid = cr_draft["session"]["session_id"]
            ap_mgr._update_account_sessions("a_ap", [
                {"session_id": "s-alive", "title": "存活会话", "can_send_messages": True, "is_primary": True},
            ])
            sids_with_draft = [s["session_id"] for s in ap_mgr.get_account_copy("a_ap")["sessions"]]
            assert draft_sid in sids_with_draft and "s-alive" in sids_with_draft, sids_with_draft

        # collab.py security & parsing regression checks
        import collab as collab_mod26
        rendered26 = collab_mod26.render_collab_prompt(
            "role={role} msg={user_msg} up={upstream_fields}",
            {"role": "AgentA", "user_msg": "literal {role} and {upstream_fields}", "upstream_fields": "safe"},
        )
        assert rendered26 == "role=AgentA msg=literal {role} and {upstream_fields} up=safe", rendered26
        kv26 = collab_mod26.parse_generic_kv("summary: 链接如下\nhttps://example.com/a:b\nhandoff: 继续")
        assert "https" not in kv26 and "https://example.com/a:b" in kv26["summary"], kv26
        ex_fence = collab_mod26.extract_node_output(
            "```python\nprint(1)\n```\n[HANDOFF]\nsummary: ok\n[/HANDOFF]",
            {"mode": "extract_block", "start_tag": "[HANDOFF]", "end_tag": "[/HANDOFF]", "strip_tag": True, "parse_kv": True},
        )
        assert ex_fence["matched_block"] is True and ex_fence["visible_text"].endswith("```"), ex_fence
        ex_wrapped = collab_mod26.extract_node_output(
            "正文\n```\n[HANDOFF]\nsummary: ok\n[/HANDOFF]\n```",
            {"mode": "extract_block", "start_tag": "[HANDOFF]", "end_tag": "[/HANDOFF]", "strip_tag": True, "parse_kv": True},
        )
        assert ex_wrapped["matched_block"] is True and ex_wrapped["visible_text"] == "正文", ex_wrapped
        ex_empty = collab_mod26.extract_node_output(
            "正文\n[HANDOFF]\n[/HANDOFF]",
            {"mode": "extract_block", "start_tag": "[HANDOFF]", "end_tag": "[/HANDOFF]", "strip_tag": True, "missing_policy": "fail"},
        )
        assert ex_empty["matched_block"] is False, ex_empty
        for bad_cfg in (
            {"type": "main", "name": "坏点名", "nodes": [{"id": "n1", "name": "a.b", "stage": 1, "prompt_template": "{user_msg}"}], "edges": []},
            {"type": "main", "name": "空标签", "nodes": [{"id": "n1", "name": "A", "stage": 1, "prompt_template": "{user_msg}", "output": {"mode": "extract_block", "start_tag": ""}}], "edges": []},
        ):
            _, bad_err = collab_mod26.normalize_and_validate_collab(bad_cfg)
            assert bad_err, f"Expected validation error for {bad_cfg}"

        # 27) Collaboration Management (Main DAG / Backup Serial / Parallel, Stage Barrier, Rules 4-9, Generic Block Extract)
        with tempfile.TemporaryDirectory() as td27:
            td27_path = Path(td27)
            acct27 = td27_path / "accounts.json"
            acct27.write_text(json.dumps({
                "accounts": [
                    {"id": "acc_a", "role": "Alpha", "session_id": "s-a1", "active": True,
                     "sessions": [{"session_id": "s-a1", "title": "A房间", "can_send_messages": True}]},
                    {"id": "acc_b", "role": "Beta", "session_id": "s-b1", "active": True,
                     "sessions": [{"session_id": "s-b1", "title": "B房间", "can_send_messages": True}]},
                    {"id": "acc_c", "role": "Gamma", "session_id": "s-c1", "active": True,
                     "sessions": [{"session_id": "s-c1", "title": "C房间", "can_send_messages": True}]},
                    {"id": "acc_d", "role": "Delta", "session_id": "s-d1", "active": True,
                     "sessions": [{"session_id": "s-d1", "title": "D房间", "can_send_messages": True}]},
                ],
                "groups": [
                    {
                        "id": "g_collab",
                        "name": "协作测试群",
                        "members": [
                            {"account_id": "acc_a", "session_id": "s-a1", "session_title": "A房间"},
                            {"account_id": "acc_b", "session_id": "s-b1", "session_title": "B房间"},
                            {"account_id": "acc_c", "session_id": "s-c1", "session_title": "C房间"},
                            {"account_id": "acc_d", "session_id": "s-d1", "session_title": "D房间"},
                        ],
                    }
                ],
            }), encoding="utf-8")
            p27 = subprocess.Popen(
                [sys.executable, str(ROOT / "relay" / "relay.py"),
                 "--port", "18769", "--no-window", "--no-history",
                 "--accounts", str(acct27), "--no-autostart",
                 "--media-dir", str(td27_path / "media")]
            )
            b27_base = "http://127.0.0.1:18769"
            bots27 = {}
            try:
                def req27(method, path, body=None):
                    data = json.dumps(body).encode() if body is not None else None
                    r = urllib.request.Request(
                        b27_base + path, data=data, method=method,
                        headers={"Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return json.loads(resp.read())

                def raw27(method, path, body=None):
                    data = json.dumps(body).encode() if body is not None else None
                    r = urllib.request.Request(
                        b27_base + path, data=data, method=method,
                        headers={"Content-Type": "application/json"},
                    )
                    try:
                        with urllib.request.urlopen(r, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8", "replace"))

                for _ in range(40):
                    try:
                        c_init = req27("GET", "/collabs")
                        break
                    except Exception:
                        time.sleep(0.1)
                init_ids = {c["id"] for c in c_init["collabs"]}
                assert {
                    "builtin_main", "builtin_backup", "builtin_parallel",
                    "groupai_main", "groupai_backup", "groupai_parallel",
                }.issubset(init_ids), init_ids
                # Verify groupai presets are NOT builtin and CAN be deleted!
                by_id_init = {c["id"]: c for c in c_init["collabs"]}
                assert by_id_init["groupai_main"]["builtin"] is False
                assert by_id_init["groupai_backup"]["builtin"] is False
                assert by_id_init["groupai_parallel"]["builtin"] is False
                del_ga = req27("POST", "/collabs/delete", {"id": "groupai_parallel"})
                assert del_ga["ok"] is True and all(c["id"] != "groupai_parallel" for c in del_ga["collabs"]), del_ga

                # Verify bullet list items like `- Anne: ...` under prev_turns/prompt_parts are NOT parsed as top-level key `anne`!
                import collab as collab_mod
                sample_ga_reply = (
                    "正文内容\n\n"
                    "[GROUPAI_HANDOFF]\n"
                    "participants: Anne, April\n"
                    "queue: NONE\n"
                    "user_msg: 刺激\n"
                    "task_plan: Anne 先述，April 接力收口\n"
                    "prev_turns:\n"
                    "- Anne: 完成了第一段回复\n\n"
                    "handoff: 请 April 接力收口\n\n"
                    "prompt_parts:\n"
                    "- Anne: NONE\n\n"
                    "shared_snapshot: NONE"
                )
                ga_parsed = collab_mod.extract_node_output(
                    sample_ga_reply,
                    collab_mod.make_groupai_starter_collabs()["groupai_main"]["nodes"][0]["output"],
                )
                assert "anne" not in ga_parsed["fields"], ga_parsed["fields"]
                assert ga_parsed["fields"]["prev_turns"] == "- Anne: 完成了第一段回复", ga_parsed["fields"]
                assert ga_parsed["fields"]["prompt_parts"] == "- Anne: NONE", ga_parsed["fields"]
                ga_fmt = collab_mod.format_kv_fields_block(ga_parsed["fields"])
                assert "prev_turns:\n- Anne: 完成了第一段回复\n\nhandoff: 请 April 接力收口\n\nprompt_parts:\n- Anne: NONE\n\nshared_snapshot: NONE" in ga_fmt, ga_fmt

                # Validation checks: invalid DAG edge & non-serial backup & deleting builtin
                sc_bad_edge, _ = raw27("POST", "/collabs/create", {
                    "type": "main", "name": "坏DAG",
                    "nodes": [
                        {"id": "n1", "name": "A", "stage": 1, "prompt_template": "{user_msg}"},
                        {"id": "n2", "name": "B", "stage": 1, "prompt_template": "{user_msg}"},
                    ],
                    "edges": [{"from": "n1", "to": "n2"}],
                })
                assert sc_bad_edge == 400, sc_bad_edge
                sc_bad_bk, _ = raw27("POST", "/collabs/create", {
                    "type": "backup", "name": "坏备协作",
                    "nodes": [
                        {"id": "n1", "name": "A", "stage": 1, "prompt_template": "{user_msg}"},
                        {"id": "n2", "name": "B", "stage": 1, "prompt_template": "{user_msg}"},
                    ],
                    "edges": [],
                })
                assert sc_bad_bk == 400, sc_bad_bk
                sc_del_bi, _ = raw27("POST", "/collabs/delete", {"id": "builtin_main"})
                assert sc_del_bi == 400, sc_del_bi

                # Register 4 online mock workers on port 18769
                def _start_bot27(role):
                    state = {"tasks": [], "stop": False, "fn": None}
                    def _loop():
                        while not state["stop"]:
                            try:
                                r = req27("POST", "/next-task", {"role": role, "client_id": f"c27-{role}"})
                                t = r.get("task")
                                if t:
                                    state["tasks"].append(t)
                                    txt = state["fn"](t) if state["fn"] else f"{role}回复:{t['prompt'][:24]}"
                                    req27("POST", "/reply", {"task_id": t["task_id"], "text": txt, "media": []})
                                else:
                                    time.sleep(0.05)
                            except Exception:
                                time.sleep(0.05)
                    th = threading.Thread(target=_loop, daemon=True)
                    th.start()
                    state["thread"] = th
                    return state

                for rname in ("Alpha", "Beta", "Gamma", "Delta"):
                    bots27[rname] = _start_bot27(rname)
                time.sleep(0.2)

                # Rules 7 & 9 on unbound group -> MUST return 400!
                sc_no_main, b_no_main = raw27("POST", "/message", {"group_id": "g_collab", "text": "未绑定主协作不加@"})
                assert sc_no_main == 400 and b_no_main.get("ok") is False, (sc_no_main, b_no_main)
                sc_no_bk, _ = raw27("POST", "/message", {"group_id": "g_collab", "text": "@Alpha @Beta 未绑定备协作"})
                assert sc_no_bk == 400, sc_no_bk
                sc_no_par, _ = raw27("POST", "/message", {"group_id": "g_collab", "text": "#并行 @Alpha @Beta 未绑定并行"})
                assert sc_no_par == 400, sc_no_par

                # Create Hybrid DAG Main: Stage 1 (视角A + 视角B parallel) -> Stage 2 (总结)
                cm_main = req27("POST", "/collabs/create", {
                    "type": "main",
                    "name": "双路并进汇总",
                    "nodes": [
                        {
                            "id": "na", "name": "视角A", "stage": 1,
                            "prompt_template": "NODE=A MSG={user_msg}",
                            "output": {"show_to_user": True, "mode": "extract_block", "start_tag": "<out>", "end_tag": "</out>",
                                       "strip_tag": True, "parse_kv": False, "missing_policy": "retry_once", "fail_policy": "skip"},
                        },
                        {
                            "id": "nb", "name": "视角B", "stage": 1,
                            "prompt_template": "NODE=B MSG={user_msg}",
                            "output": {"show_to_user": True, "mode": "extract_block", "start_tag": "<out>", "end_tag": "</out>",
                                       "strip_tag": True, "parse_kv": False, "missing_policy": "fallback_full", "fail_policy": "skip"},
                        },
                        {
                            "id": "nc", "name": "总结", "stage": 2,
                            "prompt_template": "SUMMARY A=[{upstream.视角A}] B=[{upstream.视角B}] MSG={user_msg}",
                            "output": {"show_to_user": True, "mode": "final_only", "start_tag": "", "end_tag": "",
                                       "strip_tag": True, "parse_kv": False, "missing_policy": "fallback_full", "fail_policy": "skip"},
                        },
                    ],
                    "edges": [{"from": "na", "to": "nc"}, {"from": "nb", "to": "nc"}],
                })
                assert cm_main["ok"] is True, cm_main
                main_cid = cm_main["collab"]["id"]

                # Create 2-node Backup & Parallel configs
                cm_bk = req27("POST", "/collabs/create", {
                    "type": "backup",
                    "name": "双人串行备选",
                    "nodes": [
                        {"id": "b1", "name": "备1", "stage": 1, "prompt_template": "BK1 {role} {user_msg}",
                         "output": {"show_to_user": True, "mode": "full_text"}},
                        {"id": "b2", "name": "备2", "stage": 2, "prompt_template": "BK2 {role} UP={upstream_outputs}",
                         "output": {"show_to_user": True, "mode": "final_only"}},
                    ],
                    "edges": [{"from": "b1", "to": "b2"}],
                })
                bk_cid = cm_bk["collab"]["id"]
                cm_par = req27("POST", "/collabs/create", {
                    "type": "parallel",
                    "name": "自定义并行",
                    "prompt_template": "PAR-CUSTOM role={role} msg={user_msg}",
                    "output": {"show_to_user": True, "strip_tag": True, "start_tag": "", "end_tag": ""},
                })
                par_cid = cm_par["collab"]["id"]

                # Rule 4: Prohibit binding same session to two nodes in SAME stage (#1 na & #1 nb)
                sc_same_st, b_same_st = raw27("POST", "/groups/collab", {
                    "group_id": "g_collab",
                    "main_id": main_cid,
                    "node_bindings": {"na": "acc_a", "nb": "acc_a", "nc": "acc_c"},
                })
                assert sc_same_st == 400 and "相同序号" in b_same_st.get("error", ""), (sc_same_st, b_same_st)

                # Same session on DIFFERENT stages (#1 na & #2 nc) IS allowed!
                ok_diff_st = req27("POST", "/groups/collab", {
                    "group_id": "g_collab",
                    "main_id": main_cid,
                    "backup_id": bk_cid,
                    "parallel_id": par_cid,
                    "node_bindings": {"na": "acc_a", "nb": "acc_b", "nc": "acc_a"},
                })
                assert ok_diff_st["ok"] is True, ok_diff_st

                # Bind na->Alpha, nb->Beta, nc->Gamma (Delta stays unbound in group!)
                ok_bind = req27("POST", "/groups/collab", {
                    "group_id": "g_collab",
                    "node_bindings": {"na": "acc_a", "nb": "acc_b", "nc": "acc_c"},
                })
                assert ok_bind["ok"] is True, ok_bind

                # Configure behaviors:
                # Alpha: slow (0.45s), first reply omits <out> -> triggers retry_once -> second reply supplies <out>A_REPAIRED</out>
                # Beta: fast (0.08s), omits <out> -> triggers fallback_full ("B_VISIBLE_FULL")
                # Gamma: records arrival timestamp to prove strict Stage-1 barrier!
                stage_ts = {}
                alpha_calls = [0]
                def _alpha_fn(t):
                    alpha_calls[0] += 1
                    if alpha_calls[0] == 1:
                        time.sleep(0.45)
                        return "Alpha正文无标签"
                    stage_ts["a_end"] = time.time()
                    return "<out>A_REPAIRED</out>"
                def _beta_fn(t):
                    time.sleep(0.08)
                    stage_ts["b_end"] = time.time()
                    return "B_VISIBLE_FULL"
                def _gamma_fn(t):
                    if "SUMMARY" in t["prompt"]:
                        stage_ts["c_start"] = time.time()
                        return "Gamma最终汇总"
                    return "Gamma单聊回复"

                bots27["Alpha"]["fn"] = _alpha_fn
                bots27["Beta"]["fn"] = _beta_fn
                bots27["Gamma"]["fn"] = _gamma_fn

                # Rule 6: Un-@ triggers Main DAG ONLY for bound members (Alpha, Beta, Gamma; NOT Delta!)
                r_main = req27("POST", "/message", {"group_id": "g_collab", "text": "评估新架构"})
                assert r_main.get("ok") is True and r_main.get("queued") is False, r_main
                time.sleep(0.12)
                # Rule 5: While Stage 1 is running, Gamma hasn't started yet, yet @Gamma MUST queue due to whole-collab lock!
                r_lock = req27("POST", "/message", {"group_id": "g_collab", "text": "@Gamma 锁内插队验证"})
                assert r_lock.get("ok") is True and r_lock.get("queued") is True, r_lock

                # Wait until both Main DAG and queued @Gamma finish
                deadline = time.time() + 12
                while time.time() < deadline:
                    tl27 = req27("GET", "/state?group_id=g_collab")["timeline"]
                    if any(e["who"] == "Gamma" and "单聊回复" in e["text"] for e in tl27):
                        break
                    time.sleep(0.08)
                tl27 = req27("GET", "/state?group_id=g_collab")["timeline"]
                assert any(e["who"] == "Gamma" and "最终汇总" in e["text"] for e in tl27), tl27
                assert any(e["who"] == "Gamma" and "单聊回复" in e["text"] for e in tl27), tl27
                assert len(bots27["Delta"]["tasks"]) == 0, "Unbound Delta must NOT be triggered by un-@!"
                assert alpha_calls[0] == 2, f"Expected retry_once on Alpha, got {alpha_calls[0]}"
                assert stage_ts["c_start"] >= stage_ts["a_end"] - 0.02 and stage_ts["c_start"] >= stage_ts["b_end"] - 0.02, stage_ts
                gamma_dag_prompt = next(t["prompt"] for t in bots27["Gamma"]["tasks"] if "SUMMARY" in t["prompt"])
                assert "A=[A_REPAIRED]" in gamma_dag_prompt and "B=[B_VISIBLE_FULL]" in gamma_dag_prompt, gamma_dag_prompt
                # Verify dynamic block_start_tag / block_end_tag were passed in task meta for na
                assert bots27["Alpha"]["tasks"][0].get("block_start_tag") == "<out>", bots27["Alpha"]["tasks"][0]
                assert bots27["Alpha"]["tasks"][0].get("block_end_tag") == "</out>", bots27["Alpha"]["tasks"][0]

                # Non-member @mention MUST return 400 and NEVER fall through to Main Collab!
                sc_nonmem, b_nonmem = raw27("POST", "/message", {"group_id": "g_collab", "text": "@GhostBot 冒充成员"})
                assert sc_nonmem == 400 and b_nonmem.get("ok") is False, (sc_nonmem, b_nonmem)

                # Takeover failure policy: stage 2 fails -> fallback role (Alpha) receives re-rendered prompt with role=Alpha!
                cm_tk = req27("POST", "/collabs/create", {
                    "type": "main", "name": "接管测试",
                    "nodes": [
                        {"id": "t1", "name": "首步", "stage": 1, "prompt_template": "T1 role={role}",
                         "output": {"show_to_user": True, "mode": "full_text"}},
                        {"id": "t2", "name": "末步", "stage": 2, "prompt_template": "T2 role={role} up={upstream_outputs}",
                         "output": {"show_to_user": True, "mode": "final_only", "fail_policy": "takeover"}},
                    ],
                    "edges": [{"from": "t1", "to": "t2"}],
                })
                tk_cid = cm_tk["collab"]["id"]
                req27("POST", "/groups/collab", {
                    "group_id": "g_collab", "main_id": tk_cid,
                    "node_bindings": {"t1": "acc_a", "t2": "acc_b"},
                })
                bots27["Alpha"]["fn"] = lambda t: f"ALPHA_OK:{t['prompt']}"
                orig_alpha_len = len(bots27["Alpha"]["tasks"])
                cm_tk2 = req27("POST", "/collabs/save", {
                    "id": tk_cid, "type": "main", "name": "接管测试",
                    "nodes": [
                        {"id": "t1", "name": "首步", "stage": 1, "prompt_template": "T1 role={role}",
                         "output": {"show_to_user": True, "mode": "full_text"}},
                        {"id": "t2", "name": "末步", "stage": 2, "prompt_template": "T2 role={role} up={upstream_outputs}",
                         "output": {"show_to_user": True, "mode": "extract_block", "start_tag": "<must>", "end_tag": "</must>",
                                    "missing_policy": "fail", "fail_policy": "takeover"}},
                    ],
                    "edges": [{"from": "t1", "to": "t2"}],
                })
                assert cm_tk2["ok"] is True, cm_tk2
                bots27["Beta"]["fn"] = lambda t: "故意不带must标签触发fail"
                base_tk = len(req27("GET", "/state?group_id=g_collab")["timeline"])
                req27("POST", "/message", {"group_id": "g_collab", "text": "测接管重渲染"})
                deadline = time.time() + 10
                while time.time() < deadline:
                    if len(bots27["Alpha"]["tasks"]) >= orig_alpha_len + 2:
                        break
                    time.sleep(0.08)
                assert len(bots27["Alpha"]["tasks"]) >= orig_alpha_len + 2, bots27["Alpha"]["tasks"]
                tk_prompt = bots27["Alpha"]["tasks"][-1]["prompt"]
                assert "T2 role=Alpha" in tk_prompt and "故障接管通知" in tk_prompt, tk_prompt
                # Restore main_cid binding for subsequent tests
                req27("POST", "/groups/collab", {
                    "group_id": "g_collab", "main_id": main_cid,
                    "node_bindings": {"na": "acc_a", "nb": "acc_b", "nc": "acc_c"},
                })

                # Rule 8: Multi-backup best-match selection by @ count!
                # Bind BOTH 2-node backup (bk_cid) AND 3-node builtin_backup:
                # - 3 mentions (@Alpha @Beta @Delta) -> must pick 3-node builtin_backup!
                # - 2 mentions (@Alpha @Delta)       -> must pick 2-node bk_cid!
                ok_multi_bk = req27("POST", "/groups/collab", {
                    "group_id": "g_collab",
                    "backup_ids": [bk_cid, "builtin_backup"],
                })
                assert ok_multi_bk["ok"] is True and ok_multi_bk["group"]["collab"]["backup_ids"] == [bk_cid, "builtin_backup"], ok_multi_bk

                bots27["Alpha"]["fn"] = None
                bots27["Beta"]["fn"] = None
                bots27["Gamma"]["fn"] = None
                base27 = len(tl27)
                r_bk3 = req27("POST", "/message", {"group_id": "g_collab", "text": "@Alpha @Beta @Delta 三人走最优备协作"})
                assert r_bk3.get("ok") is True, r_bk3
                deadline = time.time() + 10
                while time.time() < deadline:
                    seg_bk3 = req27("GET", "/state?group_id=g_collab")["timeline"][base27:]
                    if sum(1 for e in seg_bk3 if e["kind"] == "agent") >= 3:
                        break
                    time.sleep(0.08)
                seg_bk3 = req27("GET", "/state?group_id=g_collab")["timeline"][base27:]
                assert any("默认备用协作" in e["text"] and "3 节点" in e["text"] for e in seg_bk3 if e["kind"] == "system"), seg_bk3

                # Now 2 mentions (@Alpha @Delta) -> must automatically pick 2-node bk_cid!
                base27 = len(req27("GET", "/state?group_id=g_collab")["timeline"])
                r_bk2 = req27("POST", "/message", {"group_id": "g_collab", "text": "@Alpha @Delta 双人走最优备协作"})
                assert r_bk2.get("ok") is True, r_bk2
                deadline = time.time() + 10
                while time.time() < deadline:
                    seg_bk2 = req27("GET", "/state?group_id=g_collab")["timeline"][base27:]
                    if sum(1 for e in seg_bk2 if e["kind"] == "agent") >= 2:
                        break
                    time.sleep(0.08)
                seg_bk2 = req27("GET", "/state?group_id=g_collab")["timeline"][base27:]
                assert any("双人串行备选" in e["text"] and "2 节点" in e["text"] for e in seg_bk2 if e["kind"] == "system"), seg_bk2

                # Single 2-node backup with 3 mentions (M=3 > N=2) still reports unselected member
                req27("POST", "/groups/collab", {"group_id": "g_collab", "backup_ids": [bk_cid]})
                base27 = len(req27("GET", "/state?group_id=g_collab")["timeline"])
                r_bk = req27("POST", "/message", {"group_id": "g_collab", "text": "@Alpha @Beta @Delta 走备协作"})
                assert r_bk.get("ok") is True, r_bk
                deadline = time.time() + 10
                while time.time() < deadline:
                    seg_bk = req27("GET", "/state?group_id=g_collab")["timeline"][base27:]
                    if sum(1 for e in seg_bk if e["kind"] == "agent") >= 2:
                        break
                    time.sleep(0.08)
                seg_bk = req27("GET", "/state?group_id=g_collab")["timeline"][base27:]
                assert any("备用协作" in e["text"] and "未选中" in e["text"] for e in seg_bk if e["kind"] == "system"), seg_bk

                # Rule 9: #并行 with bound Parallel config uses custom parallel prompt template!
                base27 = len(req27("GET", "/state?group_id=g_collab")["timeline"])
                r_par = req27("POST", "/message", {"group_id": "g_collab", "text": "#并行 @Alpha @Delta 并行测试"})
                assert r_par.get("ok") is True, r_par
                deadline = time.time() + 10
                while time.time() < deadline:
                    seg_par = req27("GET", "/state?group_id=g_collab")["timeline"][base27:]
                    if sum(1 for e in seg_par if e["kind"] == "agent") >= 2:
                        break
                    time.sleep(0.08)
                assert any(t["prompt"].startswith("PAR-CUSTOM") for t in bots27["Alpha"]["tasks"]), bots27["Alpha"]["tasks"]
                assert any(t["prompt"].startswith("PAR-CUSTOM") for t in bots27["Delta"]["tasks"]), bots27["Delta"]["tasks"]
                # Suite 28: Selective message deletion (POST /messages/delete, SSE messages_deleted, orphan media cleanup, 400 validation)
                st_bad, _ = raw27("POST", "/messages/delete", {"group_id": "g_collab", "ids": []})
                assert st_bad == 400, st_bad
                st_bad2, _ = raw27("POST", "/messages/delete", {"group_id": "g_collab", "ids": "not-a-list"})
                assert st_bad2 == 400, st_bad2
                tl_before_del = req27("GET", "/state?group_id=g_collab")["timeline"]
                assert len(tl_before_del) >= 3, tl_before_del
                # Listen on /events SSE for messages_deleted event
                sse_events_28 = []
                sse_stop_28 = threading.Event()
                def _watch_sse_28():
                    try:
                        with urllib.request.urlopen(f"{b27_base}/events", timeout=5) as resp:
                            ev_name = ""
                            while not sse_stop_28.is_set():
                                line = resp.readline()
                                if not line:
                                    break
                                s = line.decode("utf-8", "ignore").strip()
                                if s.startswith("event:"):
                                    ev_name = s.split(":", 1)[1].strip()
                                elif s.startswith("data:") and ev_name == "messages_deleted":
                                    sse_events_28.append(json.loads(s.split(":", 1)[1].strip()))
                                    break
                                elif not s:
                                    ev_name = ""
                    except Exception:
                        pass
                sse_t28 = threading.Thread(target=_watch_sse_28, daemon=True)
                sse_t28.start()
                time.sleep(0.25)
                del_targets = [tl_before_del[0]["id"], tl_before_del[-1]["id"]]
                del_res = req27("POST", "/messages/delete", {"group_id": "g_collab", "ids": del_targets, "clear_media": True})
                assert del_res.get("ok") is True and del_res.get("deleted_count") == 2, del_res
                assert set(del_res.get("deleted_ids") or []) == set(del_targets), del_res
                tl_after_del = req27("GET", "/state?group_id=g_collab")["timeline"]
                assert len(tl_after_del) == len(tl_before_del) - 2, (len(tl_before_del), len(tl_after_del))
                remaining_ids = {e["id"] for e in tl_after_del}
                assert all(x not in remaining_ids for x in del_targets), remaining_ids
                sse_t28.join(timeout=3.0)
                sse_stop_28.set()
                assert sse_events_28 and sse_events_28[0].get("group_id") == "g_collab", sse_events_28
                assert set(sse_events_28[0].get("ids") or []) == set(del_targets), sse_events_28
                # Also verify deleting a freshly sent media message immediately removes its orphan file from media dir!
                tl_main_before = req("GET", "/state")["timeline"]
                media_evs_main = [e for e in tl_main_before if e.get("media")]
                assert media_evs_main, "expected at least one media message on main relay"
                target_media_ev = media_evs_main[0]
                target_media_files = [
                    Path(test_media_td.name) / Path(m["url"]).name
                    for m in target_media_ev["media"]
                    if isinstance(m.get("url"), str) and m["url"].startswith("/media/")
                ]
                assert any(fp.is_file() for fp in target_media_files), target_media_files
                del_main_res = req("POST", "/messages/delete", {"group_id": "default", "ids": [target_media_ev["id"]], "clear_media": True})
                assert del_main_res.get("ok") is True and del_main_res.get("deleted_count") == 1, del_main_res
                assert all(not fp.exists() for fp in target_media_files), f"orphan media not cleaned: {target_media_files}"
                tl_main_after = req("GET", "/state")["timeline"]
                assert all(e["id"] != target_media_ev["id"] for e in tl_main_after)

                # Suite 29: Real-time per-bubble streaming, proactive background messages, and session cursor persistence
                import relay as relay_mod
                with tempfile.TemporaryDirectory() as td29:
                    hist29 = Path(td29) / "history.json"
                    r29 = relay_mod.Room()
                    r29.configure_history(str(hist29))
                    # 1. Active turn live bubble streaming (strips handoff, suppresses pure-handoff bubble, no duplicate fallback)
                    r29.register("Alpha", version="test")
                    reply_box = {}
                    def _run_ask_29():
                        reply_box["res"] = r29.ask(
                            "Alpha", "hello",
                            {
                                "group_id": "g29",
                                "session_id": "sess-29",
                                "show_to_user": True,
                            },
                        )
                    t29 = threading.Thread(target=_run_ask_29, daemon=True)
                    t29.start()
                    # Claim the task
                    task29 = None
                    for _ in range(30):
                        task29 = r29.next_task("Alpha", client_id="c29")
                        if task29:
                            break
                        time.sleep(0.02)
                    assert task29 is not None
                    tid29 = task29["task_id"]
                    # Stream 2 visible bubbles + 1 pure handoff bubble + 1 duplicate source_id
                    assert r29.deliver_bubble(tid29, text="第一条实时气泡", source_id="m1", seq=101, account_id="acc29", session_id="sess-29") is True
                    assert r29.deliver_bubble(tid29, text="第一条实时气泡", source_id="m1", seq=101, account_id="acc29", session_id="sess-29") is False
                    assert r29.deliver_bubble(tid29, text="第二条实时气泡", options=["选项A", "选项B"], source_id="m2", seq=102, account_id="acc29", session_id="sess-29") is True
                    assert r29.deliver_bubble(tid29, text="[GROUPAI_HANDOFF]\nparticipants: Alpha, Beta\nqueue: NONE\nhandoff: ok", source_id="m3", seq=103, account_id="acc29", session_id="sess-29") is False
                    # Complete turn with combined text
                    assert r29.deliver_reply(tid29, text="第一条实时气泡\n\n第二条实时气泡\n\n[GROUPAI_HANDOFF]\nparticipants: Alpha, Beta\nqueue: NONE\nhandoff: ok", media=[]) is True
                    t29.join(timeout=3.0)
                    res29 = reply_box["res"]
                    assert res29["streamed_bubbles"] == 2, res29
                    assert len(r29.timelines["g29"]) == 2, r29.timelines["g29"]
                    assert [e["text"] for e in r29.timelines["g29"]] == ["第一条实时气泡", "第二条实时气泡"]
                    assert r29.timelines["g29"][1].get("options") == ["选项A", "选项B"], r29.timelines["g29"][1]
                    assert r29.get_session_cursor("acc29", "sess-29") == 103
                    # 2. Proactive background message after turn completes + dedup
                    assert r29.deliver_proactive_message(
                        "Alpha", "g29", text="后台任务完成了！", source_id="m4-bg", seq=104,
                        account_id="acc29", session_id="sess-29", occurred_at_ms=1798426000000
                    ) is True
                    # Duplicate source_id rejected
                    assert r29.deliver_proactive_message(
                        "Alpha", "g29", text="后台任务完成了！", source_id="m4-bg", seq=104,
                        account_id="acc29", session_id="sess-29"
                    ) is False
                    assert len(r29.timelines["g29"]) == 3
                    assert r29.timelines["g29"][-1]["text"] == "后台任务完成了！"
                    assert r29.timelines["g29"][-1]["ts"] == 1798426000
                    assert r29.get_session_cursor("acc29", "sess-29") == 104
                    # 3. Clear history MUST preserve session cursor so cleared messages never resurrect on restart
                    r29.clear_history(clear_media=False, group_id="g29")
                    assert r29.timelines["g29"] == []
                    assert r29.get_session_cursor("acc29", "sess-29") == 104
                    # 4. Reload history.json into fresh Room instance -> cursor persists!
                    r29_reloaded = relay_mod.Room()
                    r29_reloaded.configure_history(str(hist29))
                    assert r29_reloaded.get_session_cursor("acc29", "sess-29") == 104
            finally:
                for b in bots27.values():
                    b["stop"] = True
                p27.terminate()
                try:
                    p27.wait(timeout=3)
                except Exception:
                    p27.kill()

        print("ALL 29 REGRESSION SUITES PASSED: single-@, multi-line handoff, 4 bots, "
              "parallel, media, offline fast-fail, error fault-skip/takeover, FIFO turns, CORS, "
              "refresh/disconnect abort, persistent history+reset, manual /cancel, glued/raw handoff, "
              "lite state + video/mp4 mime, active-liveness watchdog + targeted cancel, "
              "inline prose [GROUPAI_HANDOFF] safe, media Range 206/416, security (405/XSS/SSRF/400), "
              "email/bold/prose-key parsing, role case canonicalization, RFC6455 WS framing, "
              "AccountManager & /accounts/* session APIs, Multi-group & unique-account-per-group enforcement, "
              "Same-group single-@ & same-account multi-session true concurrency, "
              "Queued-request tray (auto-drain, /queue/cancel, targeted /queue/send-now), "
              "Audit Hardening (retired /relay-templates 404, Host/port Origin, HEAD /media, single-pass render & KV/fence edge cases), "
              "Collaboration Management (Main DAG stage-barrier, Backup serial M>N, Parallel, Rules 4-9, non-member 400, takeover re-render, generic block extract), "
              "Selective Message Deletion (POST /messages/delete, SSE messages_deleted, history persistence, 400 validation), "
              "Live Per-Bubble Streaming, Proactive Background Messages & Persistent Session Sync Cursors")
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
