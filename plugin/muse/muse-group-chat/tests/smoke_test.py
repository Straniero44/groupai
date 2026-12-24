#!/usr/bin/env python3
"""Smoke test v2: fake bot clients against the relay, no browser needed.

Covers Haoze's spec:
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
BOTS = ("Anne", "April", "Carol", "Dana")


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
                if self.role == "April":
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
    member = ROOT / "tests" / "member-test.md"
    member.write_text("# 名单\n\n## 授权用户\n\n- **称呼**：`Haoze`\n\n"
                      "## 协作 Agent 列表\n\n| Agent 标识 | 备注 |\n|---|---|\n"
                      + "".join(f"| `{r}` |  |\n" for r in BOTS),
                      encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "relay" / "relay.py"), "--port", "18765",
         "--member-file", str(member)])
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

        # 1) single @: only April receives a task
        req("POST", "/message", {"text": "@April 只问你"})
        wait_timeline(2)  # Haoze, April（单聊无系统事件）
        assert len(bots["April"].tasks) == 1
        assert all(len(bots[r].tasks) == 0 for r in BOTS if r != "April")
        t = bots["April"].tasks[0]
        assert t["bot_list"] == ["April"] and t["initiator"] == "April"
        assert t["is_initiator"] is True
        assert "只问你" in t["prompt"]

        # 2) multi @: both prompts carry the (random) bot list, [0]=initiator
        req("POST", "/message", {"text": "@Anne @April 你们一起想想"})
        tl = wait_timeline(2 + 4)  # Haoze, 系统, reply, reply
        anne_t, april_t = bots["Anne"].tasks[-1], bots["April"].tasks[-1]
        assert anne_t["bot_list"] == april_t["bot_list"]
        assert sorted(anne_t["bot_list"]) == ["Anne", "April"]
        initiator = anne_t["bot_list"][0]
        assert anne_t["initiator"] == april_t["initiator"] == initiator
        assert bot_list_of(anne_t["prompt"]) == anne_t["bot_list"]
        assert bot_list_of(april_t["prompt"]) == anne_t["bot_list"]
        assert f"任务发起人: {initiator}" in anne_t["prompt"]
        # replies land in bot-list order; second bot saw the first's reply
        reply_who = [e["who"] for e in tl[-2:]]
        assert reply_who == anne_t["bot_list"], (reply_who, anne_t["bot_list"])
        second = bots[anne_t["bot_list"][1]].tasks[-1]
        assert f"{initiator} 刚说：{initiator}的回复" in second["prompt"]
        # handoff block: stripped from timeline, injected into next prompt
        assert all("GROUPAI_HANDOFF" not in e["text"] for e in tl), tl
        assert f"handoff: {initiator}的接力" in second["prompt"]

        # 3) four bots together
        req("POST", "/message",
            {"text": "@Anne @April @Carol @Dana 开个会"})
        wait_timeline(6 + 6)  # Haoze, 系统, 4 replies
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

        # 4) roster gate: unknown Agent ignored; parallel marker bypasses serial
        req("POST", "/message", {"text": "@Eve @Anne 在吗"})
        wait_timeline(12 + 3)  # Haoze, 系统（忽略 Eve), Anne
        assert "单聊规则" in bots["Anne"].tasks[-1]["prompt"]
        req("POST", "/message", {"text": "@Anne @April #并行 各说一句"})
        tl = wait_timeline(15 + 4)  # Haoze, 系统, reply, reply
        assert "并行豁免" in bots["Anne"].tasks[-1]["prompt"]
        assert all("GROUPAI_HANDOFF" not in e["text"] for e in tl), tl
        # 5) media: April's image saved by relay and served back
        media_events = [e for e in tl if e.get("media")]
        assert media_events, tl
        url = media_events[-1]["media"][0]["url"]
        with urllib.request.urlopen(BASE + url, timeout=10) as resp:
            assert resp.status == 200 and resp.read() == b"\x89PNG-fake"
        print("smoke test OK: single-@, multi-@ list/initiator/identity/queue, "
              "4 bots, roster gate, parallel exemption, media relay")
        print("last bot list (random order):", lists[0])
    finally:
        for b in bots.values():
            b.stop_flag = True
        proc.terminate()


if __name__ == "__main__":
    main()
