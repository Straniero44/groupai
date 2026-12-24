#!/usr/bin/env python3
"""Smoke test v2: fake bot clients against the relay, no browser needed.

Covers the spec:
  1. single @  -> only that bot receives a task
  2. multi @   -> every mentioned bot's prompt carries the bot list
                  (random order) and bot_list[0] is the initiator;
                  replies land in bot-list order, later bots see earlier ones
  3. N bots    -> 4 bots @-ed together all receive tasks
  (side-chat binding is enforced in the extension, not testable here)
"""
import json
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:18765"
ROOT = Path(__file__).resolve().parent.parent
BOTS = ("agent_a", "agent_b", "agent_c", "agent_d")


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read())


class FakeBot(threading.Thread):
    def __init__(self, role):
        super().__init__(daemon=True)
        self.role = role
        self.tasks = []
        self.stop_flag = False

    def run(self):
        while not self.stop_flag:
            try:
                task = req("GET", f"/next-task?role={self.role}")["task"]
            except Exception:
                task = None
            if task:
                self.tasks.append(task)
                body = {"task_id": task["task_id"],
                        "text": f"{self.role}的回复\n[GROUPAI_HANDOFF]\n"
                                f"handoff: {self.role}的接力"}
                if self.role == "agent_b":
                    import base64
                    body["media"] = [{"kind": "image", "mime": "image/png",
                                      "name": "a.png",
                                      "data_b64": base64.b64encode(
                                          b"\x89PNG-fake").decode()}]
                req("POST", "/reply", body)
            time.sleep(0.1)


def wait_timeline(n, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        tl = req("GET", "/state")["timeline"]
        if len(tl) >= n:
            return tl
        time.sleep(0.2)
    raise AssertionError(f"timeline stuck at {len(tl)} < {n}: {tl}")


def bot_list_of(prompt):
    m = re.search(r"participants（Agent 列表，中继排定的顺序）: \[([^\]]+)\]", prompt)
    assert m, prompt
    return [x.strip() for x in m.group(1).split(",")]


def main():
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "relay" / "relay.py"), "--port", "18765"])
    bots = {r: FakeBot(r) for r in BOTS}
    try:
        for _ in range(50):
            try:
                req("GET", "/state")
                break
            except Exception:
                time.sleep(0.2)
        for b in bots.values():
            b.start()
        time.sleep(0.5)  # all online

        # 1) single @: only agent_b receives a task
        req("POST", "/message", {"text": "@agent_b 只问你"})
        wait_timeline(2)  # 用户, agent_b（单聊无系统事件）
        assert len(bots["agent_b"].tasks) == 1
        assert all(len(bots[r].tasks) == 0 for r in BOTS if r != "agent_b")
        t = bots["agent_b"].tasks[0]
        assert t["bot_list"] == ["agent_b"] and t["initiator"] == "agent_b"
        assert t["is_initiator"] is True
        assert "只问你" in t["prompt"]

        # 2) multi @: both prompts carry the (random) bot list, [0]=initiator
        req("POST", "/message", {"text": "@agent_a @agent_b 你们一起想想"})
        tl = wait_timeline(2 + 6)  # 用户, 系统, 等待, reply, 等待, reply
        a_t, b_t = bots["agent_a"].tasks[-1], bots["agent_b"].tasks[-1]
        assert a_t["bot_list"] == b_t["bot_list"]
        assert sorted(a_t["bot_list"]) == ["agent_a", "agent_b"]
        initiator = a_t["bot_list"][0]
        assert a_t["initiator"] == b_t["initiator"] == initiator
        assert bot_list_of(a_t["prompt"]) == a_t["bot_list"]
        assert bot_list_of(b_t["prompt"]) == a_t["bot_list"]
        assert f"任务发起人: {initiator}" in a_t["prompt"]
        # replies land in bot-list order; second bot saw the first's reply
        reply_who = [e["who"] for e in tl if e["who"] in a_t["bot_list"]][-2:]
        assert reply_who == a_t["bot_list"], (reply_who, a_t["bot_list"])
        second = bots[a_t["bot_list"][1]].tasks[-1]
        assert f"{initiator} 刚说：{initiator}的回复" in second["prompt"]
        # handoff block: stripped from timeline, injected into next prompt
        assert all("GROUPAI_HANDOFF" not in e["text"] for e in tl), tl
        assert f"handoff: {initiator}的接力" in second["prompt"]

        # 3) four bots together
        req("POST", "/message",
            {"text": "@agent_a @agent_b @agent_c @agent_d 开个会"})
        wait_timeline(8 + 10)  # 用户, 系统, 4×(等待+reply)
        lists = [bots[r].tasks[-1]["bot_list"] for r in BOTS]
        assert all(sorted(l) == sorted(BOTS) for l in lists), lists
        assert len({tuple(l) for l in lists}) == 1, lists
        assert all(bots[r].tasks[-1]["initiator"] == lists[0][0] for r in BOTS)
        # identities + queue in metadata
        first, last = lists[0][0], lists[0][-1]
        assert bots[first].tasks[-1]["identity"] == "FIRST"
        assert bots[last].tasks[-1]["identity"] == "LAST"
        assert bots[first].tasks[-1]["queue"] == lists[0][1:]
        assert "身份: LAST" in bots[last].tasks[-1]["prompt"]

        # 4) single @ again + parallel marker bypasses serial
        req("POST", "/message", {"text": "@agent_a 在吗"})
        wait_timeline(18 + 2)  # 用户, agent_a
        assert "单聊规则" in bots["agent_a"].tasks[-1]["prompt"]
        req("POST", "/message", {"text": "@agent_a @agent_b #并行 各说一句"})
        tl = wait_timeline(20 + 4)  # 并行: 用户, 系统, reply, reply
        assert "并行豁免" in bots["agent_a"].tasks[-1]["prompt"]
        assert all("GROUPAI_HANDOFF" not in e["text"] for e in tl), tl
        # 5) media: agent_b's image saved by relay and served back
        media_events = [e for e in tl if e.get("media")]
        assert media_events, tl
        url = media_events[-1]["media"][0]["url"]
        with urllib.request.urlopen(BASE + url, timeout=10) as resp:
            assert resp.status == 200 and resp.read() == b"\x89PNG-fake"
        print("smoke test OK: single-@, multi-@ list/initiator/identity/queue, "
              "4 bots, parallel exemption, media relay")
        print("last bot list (random order):", lists[0])
    finally:
        for b in bots.values():
            b.stop_flag = True
        proc.terminate()


if __name__ == "__main__":
    main()
