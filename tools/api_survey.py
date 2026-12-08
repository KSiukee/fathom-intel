"""接口巡检：在临时沙箱里起一份 exe，把**安全的只读接口**挨个打一遍，记录真实返回字段。

为什么要有它：
- `docs/03-配置与接口.md` 是手写的，容易跟代码漂移；
- 前端读到的字段名与后端返回是否一致，是这一族 bug 的高发区
  （「还没有可用模型」横幅读错字段就是这么来的）。

原则：
- 只碰**只读、不花钱、不改配置**的接口（搜索/深挖/简报/朗读/下载一律跳过）；
- 在 `%TEMP%` 的独立目录里跑，不碰真实 data 与 config；
- 端口固定 5360，跑之前先确认没别的实例。

用法：
    python tools/api_survey.py            # 打到控制台
    python tools/api_survey.py --md docs/03-apis.md   # 存成 markdown 表
"""
from __future__ import annotations

import argparse
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXE = ROOT / "dist" / "Fathom.exe"
CONFIG_EXAMPLE = ROOT / "config.example.json"
PORT = 5360

# 只读、免费、不改数据的接口。带参数的写成模板，探测时按需替换。
SAFE_GETS = [
    "/api/digest",
    "/api/status",
    "/api/health",
    "/api/sources",
    "/api/topics",
    "/api/settings",
    "/api/about",
    "/api/ledger?days=1",
    "/api/onboarding",
    "/api/papers/queue",
    "/api/assistant",
]

# 这些接口会花钱或改状态，巡检里**永远不碰**
NEVER_TOUCH = """
/api/refresh /api/newssearch /api/deepen /api/deepen-url /api/tts/*
/api/papers/brief /api/papers/brief/status /api/papers/trans*
/api/papers/reviews /api/papers/related /api/models/download /api/models/reset
/api/backfill /api/archive /api/star /api/ask /api/settings (POST)
""".split()


def port_free(port: int = PORT) -> bool:
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) != 0


def http_get(path: str, timeout: float = 20.0) -> tuple[int, object]:
    url = f"http://127.0.0.1:{PORT}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw)
            except ValueError:
                return r.status, raw[:200].decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:200].decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def keys_of(payload: object) -> list[str]:
    if isinstance(payload, dict):
        return sorted(payload.keys())
    if isinstance(payload, list):
        return ["(数组)"] + (keys_of(payload[0]) if payload else [])
    return []


def survey() -> list[tuple[str, int, list[str]]]:
    if not EXE.exists():
        sys.exit(f"没有找到 {EXE}，先跑 build_exe.ps1")
    if not port_free():
        sys.exit(f"端口 {PORT} 被占用（可能 Fathom 正开着），先关掉再巡检")

    sandbox = Path(tempfile.mkdtemp(prefix="fathom-api-"))
    try:
        shutil.copy2(EXE, sandbox / "Fathom.exe")
        if CONFIG_EXAMPLE.exists():
            shutil.copy2(CONFIG_EXAMPLE, sandbox / "config.example.json")
        proc = subprocess.Popen([str(sandbox / "Fathom.exe"), "--no-open"], cwd=sandbox,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 等服务起来
        for _ in range(40):
            time.sleep(0.5)
            if not port_free():
                break
        else:
            sys.exit("exe 没在 20 秒内起来")

        out = []
        for path in SAFE_GETS:
            code, payload = http_get(path)
            out.append((path, code, keys_of(payload)))
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        return out
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", default="", help="把结果写成 markdown 到这个路径")
    args = ap.parse_args()

    rows = survey()
    bad = [r for r in rows if r[1] != 200]

    lines = ["| 接口 | 状态 | 返回字段 |", "|---|---|---|"]
    for path, code, keys in rows:
        lines.append(f"| `{path}` | {code} | {('、'.join(keys) or '（空）')} |")
    table = "\n".join(lines)

    print(table)
    if bad:
        print(f"\n注意：{len(bad)} 个接口不是 200：{[p for p, c, _ in bad]}")

    if args.md:
        dest = Path(args.md)
        dest.write_text(table + "\n", encoding="utf-8")
        print(f"\n已写入 {dest}")
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
