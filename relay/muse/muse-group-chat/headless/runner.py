#!/usr/bin/env python3
"""Zero-dependency launcher for Muse multi-agent group chat (CDP + Muse Internal RPC).

Starts relay.py with the built-in AccountManager (headless Chrome/Edge CDP RPC workers)
and opens the standalone dark chat window where you can:
  - Click "+ 登录账号" to sign in to Muse accounts (auto-closes popup after auth)
  - View all sessions for each account and pick any session to join the group chat
  - Create a new Muse session directly from the chat window
  - Chat with zero DOM scraping and zero pip dependencies

Usage:
  python3 headless/runner.py --user <你的称呼>
"""
import argparse
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
RELAY_PY = ROOT / "relay" / "relay.py"


def main():
    ap = argparse.ArgumentParser(description="Muse 多人群聊一键启动器（零依赖 CDP + 内部 RPC）")
    ap.add_argument("--port", type=int, default=8765, help="本地中继端口（默认 8765）")
    ap.add_argument("--user", default="", help="时间线中的发起用户称呼（默认：用户）")
    ap.add_argument("--accounts", default="", help="账号配置文件路径（默认 headless/accounts.json）")
    ap.add_argument("--browser", default="auto", help="浏览器偏好：auto / chrome / edge / 可执行路径")
    ap.add_argument("--headed", action="store_true", help="调试模式：后台托管窗口可见（默认纯无头）")
    ap.add_argument("--no-window", action="store_true", help="不弹出独立聊天窗口（仅运行中继与托管服务）")
    args = ap.parse_args()

    cmd = [sys.executable, str(RELAY_PY), "--port", str(args.port)]
    if args.user:
        cmd += ["--user", args.user]
    if args.accounts:
        cmd += ["--accounts", args.accounts]
    if args.browser and args.browser != "auto":
        cmd += ["--browser", args.browser]
    if args.headed:
        cmd.append("--headed")
    if args.no_window:
        cmd.append("--no-window")
    proc = subprocess.Popen(cmd)
    try:
        raise SystemExit(proc.wait())
    except KeyboardInterrupt:
        try:
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                pass
        raise SystemExit(130)


if __name__ == "__main__":
    main()
