#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""最小 CDP 客户端：用 headless Edge 做「真点击」级 UI 验证。

为什么不用 --dump-dom：它只能看首屏 DOM，点不了按钮，验不了交互
（前几次改前端都因此漏了 bug：id 传 undefined、高亮不取消）。

只有标准库：手写 WebSocket 握手 + 帧编解码，够用就行。
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time
import urllib.request

def _find_edge() -> str:
    """找 Edge：环境变量 EDGE_PATH 优先，其次常见安装位置。"""
    import os
    env = os.environ.get("EDGE_PATH", "").strip()
    if env and Path(env).exists():
        return env
    for cand in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",  # sanitize-allow
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",  # sanitize-allow
    ):
        if Path(cand).exists():
            return cand
    return "msedge"


EDGE = _find_edge()


class CDP:
    def __init__(self, port: int = 9333, profile: str | None = None):
        self.port = port
        self.profile = profile or tempfile.mkdtemp(prefix="fathom-cdp-")
        self.proc = None
        self.sock = None
        self.seq = 0

    # ── 起浏览器 ────────────────────────────────────────────────
    def start(self) -> None:
        self.proc = subprocess.Popen(
            [EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
             f"--remote-debugging-port={self.port}",
             f"--user-data-dir={self.profile}",
             "--window-size=1240,800", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            time.sleep(0.3)
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{self.port}/json/list", timeout=2) as r:
                    tabs = json.loads(r.read().decode())
                for t in tabs:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        self._connect(t["webSocketDebuggerUrl"])
                        return
            except Exception:  # noqa: BLE001
                continue
        raise RuntimeError("Edge 没起来")

    def _connect(self, ws_url: str) -> None:
        path = ws_url.split(f":{self.port}", 1)[1]
        host = "127.0.0.1"
        s = socket.create_connection((host, self.port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{self.port}\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
                   ).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += s.recv(4096)
        assert b"101" in buf.split(b"\r\n", 1)[0], buf[:80]
        self.sock = s

    # ── 帧 ─────────────────────────────────────────────────────
    def _send(self, payload: dict) -> None:
        data = json.dumps(payload).encode()
        header = bytearray([0x81])
        n = len(data)
        mask = os.urandom(4)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def _recv_frame(self) -> bytes:
        def readn(n: int) -> bytes:
            out = b""
            while len(out) < n:
                chunk = self.sock.recv(n - len(out))
                if not chunk:
                    raise RuntimeError("连接断了")
                out += chunk
            return out

        head = readn(2)
        fin = head[0] & 0x80
        op = head[0] & 0x0F
        ln = head[1] & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", readn(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", readn(8))[0]
        data = readn(ln) if ln else b""
        if op == 0x9:                      # ping → pong
            self.sock.sendall(b"\x8a\x80" + os.urandom(4))
            return self._recv_frame()
        if not fin:                        # 分片
            nxt = self._recv_frame()
            return data + nxt
        return data

    # ── 公开 API ───────────────────────────────────────────────
    def call(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        self.seq += 1
        want = self.seq
        self._send({"id": want, "method": method, "params": params or {}})
        t0 = time.time()
        while time.time() - t0 < timeout:
            msg = json.loads(self._recv_frame().decode())
            if msg.get("id") == want:
                return msg
        raise TimeoutError(method)

    def js(self, expr: str, timeout: float = 30):
        r = self.call("Runtime.evaluate",
                      {"expression": expr, "returnByValue": True, "awaitPromise": True},
                      timeout=timeout)
        res = (r.get("result") or {}).get("result") or {}
        if "value" in res:
            return res["value"]
        return res.get("description")

    def goto(self, url: str, settle: float = 2.5) -> None:
        self.call("Page.navigate", {"url": url})
        for _ in range(80):
            time.sleep(0.25)
            try:
                if self.js("document.readyState") == "complete":
                    break
            except Exception:  # noqa: BLE001
                continue
        time.sleep(settle)

    def stop(self) -> None:
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

# ── 用法 ──────────────────────────────────────────────────────────
# 起服务后（dist\Fathom.exe 或 python gui.py），让 Edge 打开页面做真实点击验证：
#
#   python tools/ui_probe.py "http://127.0.0.1:5360/" --js "document.querySelector('#list .card .read').click()"
#
# 为什么需要它：--dump-dom 只能看首屏 DOM、点不了按钮，
# 前端交互 bug（id 传 undefined、关闭后高亮不取消）全靠这个才发现。
if __name__ == "__main__":
    import argparse
    import time as _t

    ap = argparse.ArgumentParser(description="headless Edge 真点击验证")
    ap.add_argument("url")
    ap.add_argument("--port", type=int, default=9333)
    ap.add_argument("--js", action="append", default=[], help="依次执行的 JS")
    ap.add_argument("--wait", type=float, default=1.2, help="每次执行后等多久")
    ap.add_argument("--shot", default="", help="最后截图存到哪（可选）")
    a = ap.parse_args()

    b = CDP(port=a.port)
    b.start()
    try:
        b.goto(a.url)
        for expr in a.js:
            out = b.js(expr)
            print("→", json.dumps(out, ensure_ascii=False)[:300])
            _t.sleep(a.wait)
        if a.shot:
            r = b.call("Page.captureScreenshot", {"format": "png"})
            data = base64.b64decode((r.get("result") or {}).get("data") or "")
            open(a.shot, "wb").write(data)
            print("截图:", a.shot, len(data), "B")
    finally:
        b.stop()
