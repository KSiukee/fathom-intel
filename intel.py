#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""情报台 · 个人 AI/科技情报简报（独立版，零第三方依赖）。

做什么：
  抓 RSS / HN / arXiv / GitHub trending → 去重聚类 → 打分 → （可选）本地小模型翻译
  → 生成一份本地 HTML + Markdown 简报，原文和译文并排保留。

用法：
  python intel.py                     # 抓最近 48 小时，生成今天的简报
  python intel.py --hours 24          # 只看 24 小时
  python intel.py --no-translate      # 不翻译（没起本地模型时）
  python intel.py --selftest          # 离线自检（不联网）

翻译（可选）：
  起一个 OpenAI 兼容的本地服务（llama.cpp / vLLM / Ollama 都行），把地址写进 config.json：
    llama-server -m <模型.gguf> -c 8192 --port 8081 -ngl 99
  没起服务时自动跳过翻译，只出原文——不会静默失败（简报底部会写"翻译未启用"）。
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import math
import os
import re
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import ledger          # 本地模块：账本（旁路，失败不影响抓取）

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
BUNDLE = Path(getattr(sys, "_MEIPASS", ROOT))    # 打包版内嵌资源目录
OUT_DIR = ROOT / "out"
DATA_DIR = ROOT / "data"

# 云端调用累计用量（本地 llama-server 通常不回 usage，那就只记 calls）。
# 每轮跑完读它就知道这一轮花了多少 token；跑前先 reset_usage()。
USAGE = {"calls": 0, "prompt": 0, "completion": 0, "total": 0, "cached": 0}
# 最近一次云端回包的用量（助手用它算"这一句花了多少钱"）；空 dict = 这次没花钱
LAST_USAGE: dict = {}

# 本轮跑的是"哪一天"。日常抓取留空；补抓填目标日。
# as_of 是"世界现在几点"的替身——补抓时用它代替 now 算时效/排序，
# 否则补 12-02 的条目会被当成"两天前的旧闻"过滤掉。
RUN = {"kind": "", "day": "", "as_of": None}


CID_RE = re.compile(r"[0-9a-f]{12}")


def safe_cid(cid) -> str:
    """cid 白名单：情报条的 cid 就是 `sha1(url)[:12]`，只有小写十六进制。

    这个函数是**所有"按 cid 拼路径"的地方的唯一入口**——不校验的话，
    `cid="../../config"` 会让 `data/ask/../../config.json` 落到程序根目录，
    配合删/读接口就是任意文件删除与读取。
    """
    s = str(cid or "").strip()
    return s if CID_RE.fullmatch(s) else ""


def day_bounds(day: str) -> tuple[float, float]:
    """目标日在本机时区的 [00:00, 次日 00:00) 时间戳。"""
    d = datetime.strptime(day, "%Y-%m-%d")
    return d.timestamp(), (d + timedelta(days=1)).timestamp()


def reset_usage() -> None:
    for k in USAGE:
        USAGE[k] = 0


# ---------------------------------------------------------------- 域名冷却

COOLDOWN_PATH_NAME = "cooldown.json"


def cooldown_path() -> Path:
    return DATA_DIR / COOLDOWN_PATH_NAME


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def load_cooldown() -> dict:
    try:
        data = json.loads(cooldown_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cooldown(state: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        cooldown_path().write_text(json.dumps(state, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    except OSError as exc:
        log(f"[cooldown] 写失败（不影响本轮）：{type(exc).__name__}")


def cooldown_left(state: dict, host: str) -> int:
    """该域名还要冷却多少秒（0 = 可以抓）。"""
    row = state.get(host) or {}
    try:
        until = float(row.get("until") or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, int(until - time.time()))


def note_result(state: dict, host: str, ok: bool,
                fails: int = 2, minutes: int = 360) -> None:
    """成功就清掉；失败累计到阈值就进入冷却。"""
    if not host:
        return
    if ok:
        state.pop(host, None)
        return
    row = state.get(host) or {}
    n = int(row.get("fails") or 0) + 1
    state[host] = {"fails": n, "at": datetime.now().isoformat(timespec="seconds")}
    if n >= max(1, fails):
        state[host]["until"] = time.time() + max(1, minutes) * 60


# ---------------------------------------------------------------- 抓取互斥锁
# 计划任务和"打开即补抓"可能同时触发：同一时刻只允许一轮抓取，
# 否则会重复花钱、还会并发写同一个 digest。锁是**文件锁**，进程退就失效。
def fetch_lock_path() -> Path:
    return DATA_DIR / ".fetch.lock"


LOCK_TOKEN = {"tid": ""}


def _new_token() -> str:
    import uuid
    return uuid.uuid4().hex


def _pid_alive(pid: int) -> bool:
    """这个 pid 还在跑吗？

    为什么要问：上一轮被强杀/崩溃时，锁文件的 mtime 是"刚刚"，
    光看 mtime 会以为还有一轮在跑 → 点「抓取」静默没反应（实测踩到）。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            kernel32.CloseHandle(handle)
            return bool(ok) and code.value == STILL_ACTIVE
        except Exception:  # noqa: BLE001  查不了就当它活着（保守：不抢别人的锁）
            return True
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _lock_owner_pid() -> int:
    try:
        raw = fetch_lock_path().read_text(encoding="utf-8").strip()
        return int(raw.split(":", 1)[0])
    except (OSError, ValueError):
        return 0


def acquire_fetch_lock(max_age: float = 600.0) -> bool:
    """抢锁。返回 False = 已有一轮在跑。

    存活判断靠**心跳**：抓取过程里 `_stage()` 会不断 touch 这个文件，
    所以 mtime 超过 max_age 就说明那个进程没了（被强杀/崩溃），直接接管。
    """
    path = fetch_lock_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                age = 0.0
            if age < max_age:
                owner = _lock_owner_pid()
                if owner and _pid_alive(owner):
                    return False
                # 持锁进程已经不在了（被杀/崩溃）：mtime 再新也是死锁，立刻接管
                log(f"[lock] 接管死进程（pid {owner}）留下的锁")
                path.unlink(missing_ok=True)
            else:
                log(f"[lock] 接管陈旧锁（{int(age)} 秒前留下的）")
                path.unlink(missing_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        LOCK_TOKEN["tid"] = _new_token()
        try:
            os.write(fd, f"{os.getpid()}:{LOCK_TOKEN['tid']}".encode())
        finally:
            os.close(fd)
        return True
    except FileExistsError:
        return False
    except OSError as exc:
        log(f"[lock] 锁不可用，放行：{type(exc).__name__}: {exc}")
        return True


def _lock_is_ours() -> bool:
    """锁里第一个字段是 pid，第二个是本次持有者的随机 token。"""
    try:
        raw = fetch_lock_path().read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return LOCK_TOKEN["tid"] and raw.endswith(":" + LOCK_TOKEN["tid"])


def release_fetch_lock() -> None:
    """**只删自己那把**——原来无条件 unlink，A 结束时会删掉 B 的锁，第三轮又能进来。"""
    try:
        if LOCK_TOKEN["tid"] and not _lock_is_ours():
            return
        fetch_lock_path().unlink(missing_ok=True)
        LOCK_TOKEN["tid"] = ""
    except OSError:
        pass


def touch_fetch_lock() -> None:
    """打个心跳（改 mtime）。只改已存在的锁——**不负责创建**，
    否则没持锁的人也会造出一把锁来挡别人。"""
    path = fetch_lock_path()
    if path.exists():
        path.touch()


def run_locked(args: argparse.Namespace) -> int:
    """带互斥的一轮抓取。计划任务、界面、CLI 都走这里。"""
    if not acquire_fetch_lock():
        log("[lock] 另一轮抓取正在进行，本次跳过")
        return 3                     # 3 = 让路，不是成功也不是失败
    saved_run = dict(RUN)
    try:
        return run(args)
    finally:
        RUN.clear()
        RUN.update(saved_run)          # 补抓会把 kind 置成 backfill，不还原会污染后续账本
        release_fetch_lock()


# 进度上报：gui 注册回调，把"现在跑到哪一步"推到界面。
# 回调绝不能影响抓取，所以整段包在 try 里。
_PROGRESS = None


def set_progress_hook(fn) -> None:
    global _PROGRESS
    _PROGRESS = fn


def _stage(name: str, done: int = 0, total: int = 0) -> None:
    # 顺便给抓取锁打心跳：进程被强杀时锁会留下，靠 mtime 判断它还活着没有
    try:
        touch_fetch_lock()
    except OSError:
        pass
    fn = _PROGRESS
    if fn is None:
        return
    try:
        fn(name, int(done), int(total))
    except Exception:  # noqa: BLE001
        pass
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) applewebkit/537.36 intel-desk/0.1"
ATOM = "{http://www.w3.org/2005/Atom}"
TIER_NAME = {1: "一手", 2: "可信媒体", 3: "社区线索"}


# ---------------------------------------------------------------- 基础工具

def log(msg: str) -> None:
    print(msg, file=sys.stderr)


MAX_HTTP_BYTES = 8 * 1024 * 1024    # 单次抓取上限：feed 通常 <1MB，8MB 够用

# 代理策略："" = 跟随系统（Windows 读注册表 / 认 HTTPS_PROXY 环境变量，urllib 默认就这样）
#           "direct" = 强制直连；"http://host:port" = 显式指定
PROXY = {"mode": ""}


def set_proxy(mode: str) -> None:
    PROXY["mode"] = (mode or "").strip()


def proxy_status() -> dict:
    """现在实际用的是什么代理——界面要能看见，不然"某些源一直失败"查不出来。"""
    mode = PROXY["mode"]
    if mode == "direct":
        return {"mode": "direct", "in_use": "", "note": "强制直连"}
    if mode:
        return {"mode": "manual", "in_use": mode, "note": "配置里指定的"}
    env = urllib.request.getproxies()
    used = env.get("https") or env.get("http") or ""
    return {"mode": "system" if used else "none", "in_use": used,
            "note": "跟随系统/环境变量" if used else "没有代理"}


def _open(req, timeout: float):
    """按当前代理策略开连接。默认策略下 urllib 自己会读系统代理。"""
    mode = PROXY["mode"]
    if mode == "direct":
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    elif mode:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": mode, "https": mode}))
    else:
        opener = urllib.request.build_opener()      # 默认：系统/环境变量
    return opener.open(req, timeout=timeout)


# 单个源的抓取超时：feed 都只有几十 KB，12 秒足够；25 秒会让一个卡住的站拖住整段
FETCH_TIMEOUT = {"s": 12.0}


def http_get(url: str, timeout: float | None = None,
             max_bytes: int = MAX_HTTP_BYTES) -> bytes:
    if timeout is None:
        timeout = FETCH_TIMEOUT["s"]
    """抓一个 URL。**有体积上限**——没有的话，一个无限流的 feed 能把进程读爆，
    而"加源前让人确认"根本挡不住这种（人也看不出来）。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with _open(req, timeout) as resp:
            data = resp.read(max_bytes + 1)
    except (urllib.error.URLError, ssl.SSLError) as exc:
        # 代理会把某些站的 TLS 弄断（UNEXPECTED_EOF 这类）。同一条路失败了就**换直连再试一次**，
        # 反之亦然——不然用户只会看到"某些源一直失败"，根本不知道是代理的锅。
        alt = "direct" if PROXY["mode"] != "direct" else ""
        if not alt:
            raise
        log(f"[net] {url[:60]} 走当前代理失败（{type(exc).__name__}），换直连再试一次")
        prev = PROXY["mode"]
        try:
            PROXY["mode"] = "direct"
            req2 = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with _open(req2, timeout) as resp:
                data = resp.read(max_bytes + 1)
        finally:
            PROXY["mode"] = prev
    if len(data) > max_bytes:
        raise ValueError(f"响应超过 {max_bytes // 1024 // 1024}MB 上限，已放弃")
    return data


def http_post_json(url: str, body: dict, headers: dict | None = None,
                   timeout: float = 30.0) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "User-Agent": UA}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs)
    with _open(req, timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def settings_file() -> Path:
    """本机设置文件的位置。

    默认 `~/.fathom/settings.json`；可用环境变量 `FATHOM_SETTINGS` 覆盖。
    也可以设 `FATHOM_SETTINGS_LEGACY` 指一个老位置（迁移过渡用）。
    """
    import os
    env = os.environ.get("FATHOM_SETTINGS", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".fathom" / "settings.json"


def _settings_key() -> str:
    """从设置文件里读 api_key（读不到就当没有，不抛）。"""
    import os
    candidates = [settings_file()]
    legacy = os.environ.get("FATHOM_SETTINGS_LEGACY", "").strip()
    if legacy:                      # 可选：老版本把 key 存在别处时用它指过来
        candidates.append(Path(legacy).expanduser())
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        key = str(data.get("api_key") or "").strip()
        if key:
            return key
    return ""


def load_search_key(cfg: dict) -> tuple[str, str]:
    """密钥优先级（**代码为准，别照抄文档**）：
    config.search.api_key → config.deepseek.api_key → 环境变量 DEEPSEEK_API_KEY
    → 最后回退本机设置文件（见 settings_file()）。
    返回 (key, base)。
    """
    import os
    search = cfg.get("search", {})
    ds = cfg.get("deepseek", {})
    key = search.get("api_key") or ds.get("api_key") or os.environ.get("DEEPSEEK_API_KEY", "")
    base = (search.get("base_url") or ds.get("base_url")
            or os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com")
    if not key:
        key = _settings_key()
    return key, base.rstrip("/")


def key_source(cfg: dict) -> str:
    """这把 key 从哪来的：config / env / settings（本机设置文件）/ 空。

    键可能不在 config.json 里，而是放在本机设置文件中（见 settings_file()）。
    那种情况下界面上要能一眼看出"不是这个配置文件里的"，否则轮换 key 时很难查。
    """
    import os
    ds = cfg.get("deepseek", {}) or {}
    srch = cfg.get("search", {}) or {}
    if srch.get("api_key") or ds.get("api_key"):
        return "config"
    if os.environ.get("DEEPSEEK_API_KEY"):
        return "env"
    if _settings_key():
        return "settings"
    return ""


def _local_url(base: str) -> bool:
    return ("127.0.0.1" in (base or "")) or ("localhost" in (base or ""))


def resolve_key(tr: dict, cfg: dict) -> dict:
    """端点指向 DeepSeek 云端、但 api_key 还是空/占位符（sk-local）时，
    回退到 load_search_key 取真 key（它本来就会去读本机设置文件）。

    只对 DeepSeek 端点生效：别的自建端点不该被塞入 DeepSeek 的 key。
    """
    base = (tr.get("base_url") or "").rstrip("/")
    key = (tr.get("api_key") or "").strip()
    if not base or _local_url(base) or not is_deepseek(base, tr.get("model")):
        return tr
    if key and key != "sk-local":
        return tr
    real, _ = load_search_key(cfg)
    if not real:
        return tr
    out = dict(tr)
    out["api_key"] = real
    return out


def llm_endpoint(cfg: dict, purpose: str = "") -> dict:
    """按用途选端点：在线已开且命中 use_for 就走 DeepSeek，否则本地。"""
    online = cfg.get("online_llm", {})
    ds = cfg.get("deepseek", {})
    if online.get("enabled") and purpose in (online.get("use_for") or []) and ds.get("api_key"):
        base = (ds.get("base_url") or "https://api.deepseek.com").rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        return {"base_url": base, "model": ds.get("model") or "deepseek-chat",
                "api_key": ds["api_key"], "timeout": 180, "no_think": False}
    return resolve_key(cfg.get("translate", {}), cfg)


# 入库前就挡掉的"不是新闻"（规则级，比让模型判便宜得多，也不会漏）
JUNK_TITLE_PATTERNS = [
    r"本周(汇总|盘点|回顾|看点)", r"本周.*(这些事|这几件事|大事件|大事记)",
    r"一周(汇总|盘点|回顾|看点)",
    r"月度(汇总|盘点)", r"盘点", r"十大", r"^汇总", r"这几件事",
    r"^\s*(\d{1,2}\s*[款个条]|top\s*\d+|\d+\s*best\b)",
    r"购物(指南|清单|攻略)", r"优惠(汇总|信息)", r"折扣(汇总|信息)",
    r"best\s+(deals?|buys?|picks?)", r"deal\s+of\s+the\s+day",
    r"gift\s+guide", r"how\s+to\s+buy", r"prime\s+day",
    r"editorial\s+cartoon", r"crossword",
]


def is_junk_title(title: str, extra: list[str] | None = None) -> bool:
    t = (title or "").strip()
    if not t:
        return False
    for pat in list(JUNK_TITLE_PATTERNS) + list(extra or []):
        try:
            if re.search(pat, t, re.I):
                return True
        except re.error:
            continue
    return False


def sample_text(text: str, budget: int) -> str:
    """长文别只留开头：结论经常在最后一两段，`[:N]` 会把它切掉。

    超出预算时取「开头 + 中段片段 + 结尾」，中间用 … 标明省略。
    短文本原样返回（绝大多数摘要都走这条）。
    """
    t = " ".join((text or "").split())
    if len(t) <= budget:
        return t
    if budget < 120:
        return t[:budget]
    head = int(budget * 0.45)
    tail = int(budget * 0.35)
    mid = max(20, budget - head - tail)
    m0 = max(head, len(t) // 2 - mid // 2)
    return t[:head] + " … " + t[m0:m0 + mid] + " … " + t[-tail:]


_NUM_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*([万亿千百]|million|billion|trillion|thousand|"
                     r"percent|%|倍|[kKmMbB])?")
_DATE_WORDS = ("月", "日", "年", "号", "点", "时", "分", "届", "版本", "版")
_CN_UNIT = {"万": 1e4, "千": 1e3, "百": 1e2, "亿": 1e8, "万亿": 1e12}
_EN_UNIT = {"thousand": 1e3, "k": 1e3, "million": 1e6, "m": 1e6,
            "billion": 1e9, "b": 1e9, "trillion": 1e12}


def _figs(text: str) -> list[tuple[float, str, str]]:
    """把文本里的数字抽成 (绝对值, 单位类别) 列表。

    只做"绝对量"与"百分比/倍数"两类——**必须做单位换算**，否则
    "$2.5 million" 和 "250 万" 会被当成两个不同的数（实测 5/5 都是这种误报）。
    """
    out: list[tuple[float, str, str]] = []
    t = str(text or "")
    for m in _NUM_RE.finditer(t):
        raw, unit = m.group(1), (m.group(2) or "").lower()
        try:
            val = float(raw.replace(",", ""))
        except ValueError:
            continue
        nxt = t[m.end():m.end() + 1]
        # 日期/序数不当数字核对（"11 月" 对 "November" 是翻译对，不是编造）
        if nxt and nxt in _DATE_WORDS:
            continue
        if not nxt and (1900 <= val <= 2100) and not unit:
            continue                      # 裸年份
        shown = (raw + (m.group(2) or "")).strip()
        if unit in ("k", "m", "b"):
            # 单字母后缀天生有歧义："41MP" 的 M 是百万像素，"1,500 MMLU" 的 M 是单词首字母。
            # 不猜——**两种解释都收**，任一命中就算对得上（误报比漏报更伤这个功能）。
            gap = t[m.start(2) - 1] if m.start(2) > 0 else ""
            out.append((val, "abs", raw))                  # 裸数字解释
            if not gap.isspace():
                shown = (raw + (m.group(2) or "")).strip()
                out.append((val * _EN_UNIT[unit], "abs", shown))   # 单位解释
            continue
        if unit in ("%", "percent", "倍"):
            out.append((val, "pct" if unit != "倍" else "times", shown))
            continue
        mult = _CN_UNIT.get(unit) or _EN_UNIT.get(unit)
        out.append((val * (mult or 1.0), "abs", shown))
    return out


def _same(a: tuple[float, str, str], b: tuple[float, str, str]) -> bool:
    if a[1] != b[1]:
        return False
    if a[0] == 0:
        return b[0] == 0
    return abs(a[0] - b[0]) / max(abs(a[0]), abs(b[0])) <= 0.01   # 1% 容差（四舍五入）


def fig_check_group(group: list[dict], why: str, sum_zh: str) -> list[str]:
    """LLM 写出来的数字，必须在原文里能对上一个数（含单位换算）。

    只报"绝对量 ≥ 100"或百分比——太小的数是噪声（"5 大看点"）。
    **宁漏不误报**：误报会让这个提示变得没人看。
    """
    src = " ".join(f"{i.get('title', '')} {i.get('summary') or ''}" for i in group)
    have = _figs(src)
    bad: list[str] = []
    for txt in (why, sum_zh):
        for fig in _figs(txt):
            if fig[1] == "abs" and fig[0] < 100:
                continue
            if any(_same(fig, h) for h in have):
                continue
            if fig[2] not in bad:          # 标签用原文形态（"300 亿"），不显示 3e10
                bad.append(fig[2])
    return bad


def fig_check_groups(groups: list[list[dict]], tr_map: dict[str, dict]) -> int:
    """给可疑条目打 fig_warn 标记，返回条数。只在渲染与回执里提示，不删内容。"""
    n = 0
    for g in groups:
        lead = g[0]
        tr = tr_map.get(lead.get("url", ""), {}) or {}
        bad = fig_check_group(g, lead.get("why") or "", tr.get("s") or "")
        if bad:
            lead["fig_warn"] = bad[:3]
            n += 1
    return n


def clean_md(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", text or "")
    return re.sub(r"\s+", " ", text).strip()


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_dt(value: str) -> datetime | None:
    if not value:
        return None
    value = value.strip()
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def norm_title(title: str) -> str:
    t = title.lower()
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"[^0-9a-z\u4e00-\u9fff ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def title_sim(a: str, b: str) -> float:
    a, b = norm_title(a), norm_title(b)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def canonical_url(url: str) -> str:
    url = (url or "").strip()
    url = re.sub(r"[?&](utm_[^=&]+|ref|source)=[^&]*", "", url)
    return url.rstrip("/")


# ---------------------------------------------------------------- 抓取

def parse_feed(raw: bytes, src: dict) -> list[dict]:
    root = ET.fromstring(raw)
    out: list[dict] = []
    if root.tag.endswith("feed"):  # Atom
        for e in root.findall(ATOM + "entry"):
            link = ""
            for ln in e.findall(ATOM + "link"):
                if ln.get("rel") in (None, "alternate"):
                    link = ln.get("href") or ""
                    break
            summary = e.findtext(ATOM + "summary") or e.findtext(ATOM + "content") or ""
            blob = ET.tostring(e, encoding="unicode")
            out.append(make_item(src, e.findtext(ATOM + "title") or "", link,
                                 summary, e.findtext(ATOM + "updated") or e.findtext(ATOM + "published") or "",
                                 image=extract_image(blob, link)))
    else:  # RSS 2.0
        channel = root.find("channel") if root.find("channel") is not None else root
        for e in channel.findall("item"):
            link = e.findtext("link") or ""
            blob = ET.tostring(e, encoding="unicode")
            out.append(make_item(src, e.findtext("title") or "", link,
                                 e.findtext("description") or "", e.findtext("pubDate") or "",
                                 image=extract_image(blob, link)))
    return [i for i in out if i["title"] and i["url"]]


IMG_RE = re.compile(r'(?:media:content|media:thumbnail)[^>]*\burl="([^"]+)"', re.I)
ENCL_RE = re.compile(r'<enclosure[^>]*>', re.I)
IMG_SRC_RE = re.compile(r'<img[^>]*\bsrc="([^"]+)"', re.I)


def extract_image(blob: str, base_url: str) -> str:
    blob = html.unescape(blob)
    m = IMG_RE.search(blob)
    if m:
        return urllib.parse.urljoin(base_url, m.group(1))
    for enc in ENCL_RE.findall(blob):
        if "image" in enc.lower():
            u = re.search(r'\burl="([^"]+)"', enc)
            if u:
                return urllib.parse.urljoin(base_url, u.group(1))
    m = IMG_SRC_RE.search(blob)
    if m:
        return urllib.parse.urljoin(base_url, m.group(1))
    return ""


def make_item(src: dict, title: str, url: str, summary: str, published: str,
              points: int = 0, image: str = "") -> dict:
    dt = as_utc(parse_dt(published)) or now_utc()
    return {
        "title": strip_html(title),
        "url": canonical_url(url),
        "summary": clean_md(strip_html(summary))[:600],
        "source": src["name"],
        "tier": int(src.get("tier", 2)),
        "lang": src.get("lang", "zh"),
        "points": points,
        "published": dt.isoformat(),
        "ts": dt.timestamp(),
        "image": image,
    }


def fetch_rss(src: dict, cfg: dict | None = None) -> list[dict]:
    return parse_feed(http_get(src["url"]), src)


def fetch_hn(src: dict, cfg: dict | None = None) -> list[dict]:
    """日常 = 此刻的前台；补抓 = 目标日 00:00~24:00 的窗口（Algolia 支持按时间捞）。"""
    target = (cfg or {}).get("_backfill_day") or ""
    if target:
        start, end = day_bounds(target)
        raw = http_get("https://hn.algolia.com/api/v1/search_by_date"
                       "?tags=story&hitsPerPage=50"
                       f"&numericFilters=created_at_i>{int(start)},created_at_i<{int(end)}")
    else:
        raw = http_get("https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=30")
    data = json.loads(raw)
    out = []
    for hit in data.get("hits", []):
        title = hit.get("title") or hit.get("story_title") or ""
        url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
        item = make_item(src, title, url, "", hit.get("created_at") or "",
                         int(hit.get("points") or 0))
        item["hn_url"] = f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
        item["comments"] = int(hit.get("num_comments") or 0)
        out.append(item)
    return out


def fetch_arxiv(src: dict, cfg: dict | None = None) -> list[dict]:
    """日常 = 最新 25 篇；补抓 = 目标日提交的那批（arXiv 支持 submittedDate 区间）。"""
    target = (cfg or {}).get("_backfill_day") or ""
    if target:
        start, end = day_bounds(target)
        fmt = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d%H%M")  # noqa: E731
        lo, hi = fmt(start), fmt(end)
        # 括号不能省：arXiv 里 AND 比 OR 结合更紧，
        # 写成 a OR b OR c AND 日期 会让日期只约束最后一个 cat
        q = ("http://export.arxiv.org/api/query?search_query="
             "%28cat:cs.AI+OR+cat:cs.CL+OR+cat:cs.LG%29+AND+submittedDate:%5B"
             f"{lo}+TO+{hi}%5D"
             "&sortBy=submittedDate&sortOrder=descending&max_results=50")
    else:
        q = "http://export.arxiv.org/api/query?search_query=cat:cs.AI+OR+cat:cs.CL+OR+cat:cs.LG" \
            "&sortBy=submittedDate&sortOrder=descending&max_results=25"
    root = ET.fromstring(http_get(q))
    out = []
    for e in root.findall(ATOM + "entry"):
        link = ""
        for ln in e.findall(ATOM + "link"):
            if ln.get("rel") == "alternate":
                link = ln.get("href") or ""
                break
        out.append(make_item(src, (e.findtext(ATOM + "title") or "").strip(), link,
                             e.findtext(ATOM + "summary") or "", e.findtext(ATOM + "published") or ""))
    return out


def fetch_github(src: dict, cfg: dict | None = None) -> list[dict]:
    """GitHub Trending 页面解析（新 UI 的仓库链接属性在 href 之前，按 owner/repo 提取）。"""
    page = http_get("https://github.com/trending?since=daily").decode("utf-8", "replace")
    out = []
    for block in re.findall(r'<article class="Box-row">(.*?)</article>', page, re.S):
        m = re.search(r'href="/([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)"', block)
        if not m:
            continue
        repo = m.group(1)
        if repo.split("/")[0] in {"login", "sponsors", "orgs", "topics", "collections",
                                  "marketplace", "settings", "notifications", "features"}:
            continue
        desc = re.search(r'<p class="col-9[^"]*">\s*(.*?)\s*</p>', block, re.S)
        stars = re.search(r'([\d,]+)\s*stars\s*today', block)
        title = repo + (" — " + strip_html(desc.group(1)) if desc else "")
        item = make_item(src, title, "https://github.com/" + repo, "", "", 0)
        item["points"] = int(stars.group(1).replace(",", "")) if stars else 0
        out.append(item)
    if len(out) < 3:  # 页面结构再变时的兜底：GitHub search API
        since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
        url = ("https://api.github.com/search/repositories?q=created:%3E%3D" + since
               + "&sort=stars&order=desc&per_page=15")
        try:
            data = json.loads(http_get(url))
            for repo in data.get("items", []):
                desc = (repo.get("description") or "").strip()
                title = repo.get("full_name", "") + (" — " + desc if desc else "")
                out.append(make_item(src, title, repo.get("html_url", ""), desc,
                                     repo.get("created_at", ""), int(repo.get("stargazers_count") or 0)))
        except Exception as exc:
            log(f"[github] search API 兜底失败：{type(exc).__name__}")
    return out


def fetch_search(src: dict, cfg: dict) -> list[dict]:
    """DeepSeek 原生搜索（纯 HTTP，不跑模型）：keywords × count。"""
    key, base = load_search_key(cfg)
    if not key:
        raise RuntimeError("没有 DeepSeek key（环境变量 / config.json / 本机设置文件都没有）")
    url = base + "/v1/tools/search"
    keywords = src.get("keywords") or cfg.get("search", {}).get("keywords") or []
    # use_topics 只在"跑某一大类"时才用该类标签。
    # 日常全类抓取走 search.keywords（精选词），否则会拿全部 24 个标签截到 16 个去搜，
    # 一轮就是 ¥0.19 —— 比判读+翻译贵 10 倍，而账本原来根本记不到它。
    cat = cfg.get("_category", "")
    if cat and cfg.get("search", {}).get("use_topics"):
        tags = flat_tags(cat)
        if tags:
            keywords = tags[: int(cfg.get("search", {}).get("max_queries", 8))]
    count = int(src.get("count") or cfg.get("search", {}).get("count") or 8)
    timeout = float(src.get("timeout") or cfg.get("search", {}).get("timeout") or 40)
    from concurrent.futures import ThreadPoolExecutor

    def search_one(kw: str):
        try:
            return kw, http_post_json(url, {"query": kw, "count": count, "need_content": True},
                                      {"Authorization": "Bearer " + key}, timeout)
        except Exception as exc:  # noqa: BLE001
            log(f"[search] 「{kw}」失败：{type(exc).__name__}: {exc}")
            return kw, None

    out, seen = [], set()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(search_one, keywords))
    # 搜索是**按次计费**的（¥0.012/次），而且这里是唯一不经过 _post_chat 的云端调用，
    # 所以必须单独记账——不然它是"最大的开销，也是唯一看不见的"。
    ok_n = sum(1 for _kw, data in results if data)
    if ok_n:
        ledger.record("deepseek_search", "search", "deepseek-search", calls=ok_n)
    for kw, data in results:
        if not data:
            continue
        for row in data.get("results", []):
            link = canonical_url(row.get("url") or "")
            if not link or link in seen:
                continue
            seen.add(link)
            content = row.get("content") or row.get("snippet") or ""
            title = (row.get("title") or "").strip()
            if not title:
                first = re.split(r"[。！？\n]", strip_html(content))[0]
                title = first[:70]
            title = re.sub(r"^#+\s*", "", title).strip()
            # 去掉 "A - A" 这种搜索结果的重复标题
            parts = re.split(r"\s+[-—|]\s+", title)
            if len(parts) >= 2 and norm_title(parts[0]) == norm_title(parts[1]):
                title = parts[0]
            title = title[:100]
            # 有些结果 content 以标题开头，去掉重复
            if content.startswith(title):
                content = content[len(title):].lstrip(" -—:|#\n")
            published = row.get("date") or row.get("published_at") or ""
            if not published:
                # 搜索接口没给日期 → 无法判断新旧，宁可丢掉（老文章会被当成今天发布）
                continue
            item = make_item(src, title, link, content, published, 0)
            item["lang"] = "zh" if re.search(r"[\u4e00-\u9fff]", title) else "en"
            item["query"] = kw
            out.append(item)
    return out


FETCHERS = {"rss": fetch_rss, "hn": fetch_hn, "arxiv": fetch_arxiv,
            "github": fetch_github, "search": fetch_search}


# ---------------------------------------------------------------- 聚类 / 打分

def _shingles(text: str, k: int = 3) -> set[str]:
    t = " ".join(text.split())
    if len(t) < k:
        return set()
    return {t[i:i + k] for i in range(len(t) - k + 1)}


def body_sim(a: dict, b: dict) -> float:
    """正文相似度（3-gram Jaccard）。用来抓"换了招牌的同一份通稿"。"""
    sa, sb = a.get("_sh"), b.get("_sh")
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    return inter / (len(sa) + len(sb) - inter) if inter else 0.0


def cluster(items: list[dict]) -> list[list[dict]]:
    parent = list(range(len(items)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for it in items:                      # 正文指纹只算一次
        it["_sh"] = _shingles(_body_key(it)) if len(_body_key(it)) >= 120 else set()
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if items[i]["url"] and items[i]["url"] == items[j]["url"]:
                union(i, j)
            elif title_sim(items[i]["title"], items[j]["title"]) >= 0.62:
                union(i, j)
            elif body_sim(items[i], items[j]) >= 0.72:
                # 标题起得不一样、正文是同一份（通讯社通稿）——原来这种会变成两条卡
                union(i, j)
    groups: dict[int, list[dict]] = {}
    for i, item in enumerate(items):
        groups.setdefault(find(i), []).append(item)
    return list(groups.values())


def _body_key(item: dict) -> str:
    """用于比"是不是同一篇通稿"的正文指纹：去 HTML、压空白、取前 400 字。"""
    raw = strip_html(f"{item.get('summary') or ''}")
    return " ".join(raw.lower().split())[:400]


def wire_dupes(group: list[dict], ratio: float = 0.78) -> set[int]:
    """找出组里"同一份稿、换了招牌"的条目（通讯社复制稿）。

    为什么重要：`score_item` 有 `(cluster_size-1)*2.5` 的"多源佐证"加分。
    同一份 AP 稿被三家转载、各自起个标题，看起来像"三家独立报道"，
    其实只有一家 —— 白拿 +5 分，还会把可信度打分带偏。
    """
    if len(group) < 2:
        return set()
    dup: set[int] = set()
    keys = [_body_key(i) for i in group]
    for j in range(1, len(group)):
        if not keys[j] or len(keys[j]) < 80:
            continue              # 摘要太短的没法判，宁可不标
        for i in range(j):
            if i in dup or not keys[i] or len(keys[i]) < 80:
                continue
            if difflib.SequenceMatcher(None, keys[i], keys[j]).ratio() >= ratio:
                dup.add(j)
                break
    return dup


def indep_size(group: list[dict]) -> int:
    """独立来源数 = 组大小 − 复制稿数（至少 1）。"""
    return max(1, len(group) - len(wire_dupes(group)))


def score_item(item: dict, cluster_size: int, keywords: list[str], now: float) -> float:
    s = {1: 12.0, 2: 6.0, 3: 2.0}.get(item["tier"], 2.0)
    age_h = max(0.0, (now - item["ts"]) / 3600.0)
    s += max(0.0, 7.0 - age_h / 5.0)
    if item.get("hn_url") and item.get("points"):
        s += min(6.0, math.log10(item["points"] + 1) * 2.0)
    s += (cluster_size - 1) * 2.5
    hay = (item["title"] + " " + item["summary"]).lower()
    s += 2.0 * sum(1 for k in keywords if k.lower() in hay)
    return round(s, 2)


def keyword_hits(item: dict, keywords: list[str]) -> list[str]:
    hay = (item["title"] + " " + item["summary"]).lower()
    return [k for k in keywords if k.lower() in hay]


# ---------------------------------------------------------------- 翻译

def translate_texts(pairs: list[tuple[str, str]], tr: dict,
                    report: bool = True) -> dict[int, dict]:
    """pairs: [(title, summary)] → {index: {"t": ..., "s": ...}}。

    按回包里的 i 对位（不再靠返回顺序猜），缺口单条补漏，整批解不出时对半拆。
    批次大小由 tr.batch 控制（0 = 全部一次发）；坏行只丢那一行。
    """
    if not (tr.get("base_url") or "").strip():
        return {}
    timeout = float(tr.get("timeout", 180))
    result: dict[int, dict] = {}

    def one_batch(chunk: list[tuple[str, str]]) -> list[dict]:
        rows = [{"i": k, "t": t, "s": s} for k, (t, s) in enumerate(chunk)]
        prompt = (
            "你是翻译。把下面每行 JSON 的 t（标题）和 s（摘要）翻译成自然、简洁的简体中文。"
            "专有名词、产品名、模型名保留英文；agent 译作“智能体”，harness 保留英文，"
            "traces 译作“轨迹”；不要解释、不要补充原文没有的信息。\n"
            "输入（每行一个 JSON 对象）：\n"
            + "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
            + "\n\n只输出同样格式的 JSONL：每行一个 JSON 对象，字段 i/t/s，"
              "条数与输入一致、不许省略，不要数组、不要代码块、不要解释。"
        )
        text = _post_chat([{"role": "user", "content": prompt}], tr,
                          temperature=0.2, timeout=timeout, kind="translate",
                          max_tokens=min(8000, max(1200, 300 + 240 * len(chunk))))
        if not text:
            log(f"[translate] 空回复（{len(chunk)} 条）")
            return []
        return parse_rows(text)

    def fill(start: int, chunk: list[tuple[str, str]], rows: list[dict]) -> int:
        filled = 0
        for row in rows:
            try:
                k = int(row.get("i"))
            except (TypeError, ValueError):
                continue
            if not 0 <= k < len(chunk):
                continue
            idx = start + k
            if idx in result:
                continue
            t = str(row.get("t") or "").strip()
            if not t:
                continue
            result[idx] = {"t": t, "s": str(row.get("s") or "").strip()}
            filled += 1
        return filled

    def run(start: int, chunk: list[tuple[str, str]]) -> None:
        if fill(start, chunk, one_batch(chunk)) == 0 and len(chunk) > 12:
            mid = len(chunk) // 2          # 只有大批次才拆；小批次交给单条补漏
            run(start, chunk[:mid])
            run(start + mid, chunk[mid:])

    step = batch_size(tr.get("batch"), 4, len(pairs))
    if report:
        _stage("translate", 0, len(pairs))
    for start in range(0, len(pairs), step):
        run(start, pairs[start:start + step])
        if report:
            _stage("translate", min(start + step, len(pairs)), len(pairs))
    # 缺口单条补漏（最多补 24 条，避免偶发格式问题拖长整轮）
    missing = [i for i in range(len(pairs)) if i not in result][:24]
    for idx in missing:
        fill(idx, [pairs[idx]], one_batch([pairs[idx]]))
    return result


def online_endpoint(cfg: dict, think: bool = True) -> dict | None:
    """DeepSeek 在线端点（有 key 才返回）。

    think=False：明确要求关思考（判别/翻译这类抽取任务必须关——见 _post_chat 注释）。
    """
    ds = cfg.get("deepseek", {})
    key, base = load_search_key(cfg)
    if not key:
        return None
    base = base.rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    return {"base_url": base, "model": ds.get("model") or "deepseek-flash",
            "api_key": key, "timeout": 120, "no_think": not think}


_WARM: dict = {"thread": None, "ok": False, "err": "", "at": 0.0}


def _port_open(base: str, timeout: float = 1.0) -> bool:
    """端点端口通不通（不做 HTTP，只看 TCP）。

    用途：分不清"模型在加载（端口已听但还没就绪）"和"压根没启动"时，
    先探一下端口；没在听就没必要空等 150 秒。
    """
    import socket
    import urllib.parse as _up
    parts = _up.urlsplit(base)
    host, port = parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80)
    if not host:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def model_ready_hint(cfg: dict) -> str:
    """给界面用的一句话：现在到底有没有能用的模型。

    返回 "online"（有云端 key）/ "local"（本地端点端口在听）/ ""（都没有）。
    """
    tr = llm_endpoint(cfg, "translate")
    base = (tr.get("base_url") or "").rstrip("/")
    if base and not _local_url(base):
        return "online" if tr.get("api_key") else ""
    if base and _port_open(base):
        return "local"
    if online_endpoint(cfg, think=False):
        return "online"
    return ""


def warm_llm_async(cfg: dict) -> bool:
    """把本地端点「捂热」，**不阻塞**。

    为什么需要：本地模型第一次请求要等权重进显存（llama-server 冷启 6~60 秒，
    Strata 冷启 20~50 秒）。以前是抓取前同步等它醒，白等几十秒。
    现在抓取一开始就并发发一个 1 token 的请求，抓源照跑，判读/翻译前再等它。
    云端端点不用预热（直接返回 False）。
    """
    import threading

    tr = llm_endpoint(cfg, "translate")
    base = (tr.get("base_url") or "").rstrip("/")
    if not base or not _local_url(base):
        return False
    t = _WARM.get("thread")
    if t is not None and t.is_alive():
        return True

    auto_start = bool(((cfg or {}).get("local_model") or {}).get("auto_start", True))
    port_up = _port_open(base)
    cloud = online_endpoint(cfg, think=False)

    if not port_up and not auto_start:
        # 设置里关掉了自动拉起、端口也没在听：根本没有「模型正在加载」这回事，
        # 再等 150 秒纯属空耗（实测就是这样白等 140s 的）。
        _WARM.update(ok=False, err="本地模型没启动（设置里关掉了自动拉起）", at=time.time())
        log("[warm] 本地没启动且未开自动拉起 → 跳过预热")
        return False

    if not port_up and not cloud:
        _WARM.update(ok=False, err="本地模型没启动，也没有可用的云端 key", at=time.time())
        log("[warm] 既没有本地模型也没有云端 key → 跳过预热")
        return False

    def run() -> None:
        import time as _t
        _WARM["at"] = _t.time()
        payload = {"model": tr.get("model") or "local", "max_tokens": 1,
                   "messages": [{"role": "user", "content": "hi"}]}
        if tr.get("no_think") and not is_deepseek(base, tr.get("model")):
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        body = json.dumps(payload).encode("utf-8")
        # **重试**：模型加载期间端口根本没在听，第一次请求必然是 connection refused。
        # 以前一次失败就放弃 → 整轮退回云端（实测冷启动就是这么漏掉的）。
        # 现在按 2 秒间隔一直试到 deadline，醒来立刻返回。
        deadline = _t.time() + 150.0
        attempt = 0
        while _t.time() < deadline:
            attempt += 1
            req = urllib.request.Request(
                base + "/chat/completions", data=body,
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + (tr.get("api_key") or "sk-local"),
                         "User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    resp.read()
                _WARM["ok"] = True
                _WARM["err"] = ""
                log(f"[warm] 本地模型就绪（第 {attempt} 次探测，"
                    f"{round(_t.time() - _WARM['at'])}s）")
                return
            except Exception as exc:  # noqa: BLE001
                _WARM["err"] = f"{type(exc).__name__}: {exc}"
                _t.sleep(2.0)
        _WARM["ok"] = False
        log(f"[warm] 150s 内没等到本地模型，本轮退回云端：{_WARM['err']}")

    _WARM.update(ok=False, err="")
    _WARM["thread"] = threading.Thread(target=run, daemon=True)
    _WARM["thread"].start()
    return True


def wait_warm(timeout: float = 90.0, cfg: dict | None = None) -> bool:
    """等预热完成，最多 timeout 秒。没起过预热就直接返回（不增加延迟）。

    有云端可回退时只给本地一小段宽限（默认 8 秒）：本地冷启动要 30~60 秒，
    为它把整轮卡住不值得 —— 先走云端出结果，本地热起来下一轮再用。
    """
    t = _WARM.get("thread")
    if t is None:
        return False
    if t.is_alive() and cfg is not None and online_endpoint(cfg, think=False):
        timeout = min(timeout, 8.0)
        log(f"[warm] 云端可用：本地最多再等 {int(timeout)}s，之后走云端")
    if t.is_alive():
        # 这一段可能等几十秒（模型在加载）。必须上报阶段，否则界面停在「整理条目 1/1」，
        # 看着就像那一步卡死了（实测冷启动就是 30 秒无反馈）。
        import time as _t
        t0 = _t.time()
        log(f"[warm] 等本地模型就绪（最多 {int(timeout)}s）…")
        while t.is_alive() and (_t.time() - t0) < timeout:
            _stage("warm", int(_t.time() - t0), 0)
            _t.sleep(1.0)
        t.join(max(0.5, timeout - (_t.time() - t0)))
    return bool(_WARM.get("ok"))


def _json_plain(prompt: str, tr: dict, timeout: float, max_tokens: int,
                kind: str) -> dict | None:
    """不带 response_format 的 JSON 尝试（本地小模型通常靠这个）。"""
    text = llm_text(prompt + "\n\n只输出 JSON，不要任何解释。", tr,
                    max_tokens=max_tokens, timeout=timeout, kind=kind)
    if not text:
        return None
    body = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(body)
    except ValueError:
        pass
    brace = body.find("{")
    if brace < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(body[brace:])[0]
    except ValueError:
        return None


def llm_json(prompt: str, tr: dict, timeout: float = 300,
             max_tokens: int = 2500, kind: str = "", json_mode: bool = True) -> dict | None:
    base = (tr.get("base_url") or "").rstrip("/")
    if not base:
        return None
    payload = {
        "model": tr.get("model") or "local",
        "temperature": 0.1,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"},
    }
    if tr.get("no_think"):
        # 跟 _post_chat 保持同一套判断：DeepSeek 云端只认 thinking/reasoning_effort，
        # 发 chat_template_kwargs 会被拒（400）→ 空串。这里漏过判，论文翻译因此全空。
        if is_deepseek(base, tr.get("model")):
            payload["thinking"] = {"type": "disabled"}
            payload["reasoning_effort"] = "none"
        else:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        base + "/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + (tr.get("api_key") or "sk-local"),
                 "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        _log_usage(data, base, tr.get("model") or "", kind)
        text = data["choices"][0]["message"]["content"]
        text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
        try:
            return json.loads(text)
        except ValueError:
            brace = text.find("{")
            if brace >= 0:
                try:
                    return json.JSONDecoder().raw_decode(text[brace:])[0]
                except ValueError:
                    return None
    except urllib.error.HTTPError as exc:
        # 有的本地服务端不认 response_format（Strata 直接 502）。别静默失败：
        # 去掉该字段、把「只输出 JSON」写进提示词，再试一次。
        if json_mode and exc.code in (400, 404, 422, 500, 502, 503):
            log(f"[llm_json] {base} 拒了 response_format（HTTP {exc.code}），改普通请求重试")
            return _json_plain(prompt, tr, timeout, max_tokens, kind)
        return None
    except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError):
        return None


def llm_messages(messages: list[dict], tr: dict, max_tokens: int = 2600,
                 timeout: float = 600, kind: str = "") -> str:
    """多轮消息的纯文本回答（问这篇用）。"""
    base = (tr.get("base_url") or "").rstrip("/")
    if not base:
        return ""
    payload = {
        "model": tr.get("model") or "local",
        "temperature": 0.3,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if tr.get("no_think"):
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    req = urllib.request.Request(
        base + "/chat/completions", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + (tr.get("api_key") or "sk-local"),
                 "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        _log_usage(data, base, tr.get("model") or "", kind)
        return (data["choices"][0]["message"].get("content") or "").strip()
    except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError) as exc:
        log(f"[llm_messages] {type(exc).__name__}: {exc}")
        return ""


def think_params(base: str, model: str, no_think: bool) -> dict:
    """关思考要发什么字段：两套服务端不通用。

    DeepSeek 云端只认 thinking/reasoning_effort；发 chat_template_kwargs 会被忽略，
    模型照旧先思考 → max_tokens 被思考吃光 → content 空。本地 llama.cpp/Strata 反过来。
    这个岔子踩过两次（_post_chat 修过一次、llm_text 又漏了），所以抽出来统一。
    """
    if not no_think:
        return {}
    if is_deepseek(base, model):
        return {"thinking": {"type": "disabled"}, "reasoning_effort": "none"}
    return {"chat_template_kwargs": {"enable_thinking": False}}


def llm_text(prompt: str, tr: dict, max_tokens: int = 1600, timeout: float = 300,
             kind: str = "", extra: dict | None = None) -> str:
    """纯文本回答（不要求 JSON）；tr.no_think=False 时开思考。"""
    base = (tr.get("base_url") or "").rstrip("/")
    if not base:
        return ""
    payload = {
        "model": tr.get("model") or "local",
        "temperature": 0.3,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if extra:
        payload.update(extra)
    payload.update(think_params(base, tr.get("model") or "", bool(tr.get("no_think"))))
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        base + "/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + (tr.get("api_key") or "sk-local"),
                 "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        _log_usage(data, base, tr.get("model") or "", kind)
        return (data["choices"][0]["message"].get("content") or "").strip()
    except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError) as exc:
        log(f"[llm_text] {type(exc).__name__}: {exc}")
        return ""


# 端点连不上时别每批都去撞：记一下失败时间，短时间内的后续调用直接跳过。
# 典型场景：本地 9B 没启动（auto_start=false 或加载失败），一轮里会白撞几十次。
_DOWN: dict[str, float] = {}
_DOWN_TTL = 120.0


def _is_down(base: str) -> bool:
    ts = _DOWN.get(base)
    return bool(ts) and (time.time() - ts) < _DOWN_TTL


def local_down(base_url: str) -> bool:
    """给上层拼提示用：这个端点刚才是不是连不上。"""
    return _is_down((base_url or "").rstrip("/"))


def is_deepseek(base_url: str, model: str | None = None) -> bool:
    """判断这个端点是不是 DeepSeek 官方（决定用哪套关思考参数）。"""
    host = (urllib.parse.urlparse(base_url or "").hostname or "").lower()
    return "deepseek" in host or str(model or "").startswith("deepseek")


def _log_usage(data: dict, base: str, model: str, kind: str) -> None:
    """把一次云端回包的 usage 记进账本。**本地端点不计账**（本来就不花钱）。

    没有 usage 就不记（记 0 也不编数字）；写账本失败不影响调用。
    """
    try:
        if not is_deepseek(base, model):
            return
        u = data.get("usage")
        if not isinstance(u, dict):
            return
        details = u.get("prompt_tokens_details") or {}
        global LAST_USAGE
        LAST_USAGE = {
            "prompt": int(u.get("prompt_tokens") or 0),
            "cached": int(u.get("prompt_cache_hit_tokens")
                          or (details.get("cached_tokens") if isinstance(details, dict) else 0)
                          or 0),
            "completion": int(u.get("completion_tokens") or 0),
            "model": model,
        }
        prefix = (RUN.get("kind") or "")
        ledger.record(
            "deepseek", (prefix + "." if prefix else "") + (kind or "llm"), model,
            prompt=int(u.get("prompt_tokens") or 0),
            cached=int(u.get("prompt_cache_hit_tokens")
                       or (details.get("cached_tokens") if isinstance(details, dict) else 0)
                       or 0),
            completion=int(u.get("completion_tokens") or 0))
    except Exception as exc:  # noqa: BLE001
        log(f"[ledger] {type(exc).__name__}: {exc}")


def _post_chat(messages: list[dict], tr: dict, temperature: float = 0.2,
               max_tokens: int = 2500, timeout: float = 300, kind: str = "",
               extra: dict | None = None) -> str:
    """发一次 chat/completions，返回正文。失败返回空串，由调用方决定怎么回退。

    故意不带 response_format=json_object：JSONL 多行不是合法 JSON 对象，开了会被拒或被包一层。
    顺带把服务端回的 usage 累进 USAGE（云端才给；本地通常没有），用于算一轮的真实 token 账。
    """
    touch_fetch_lock()          # 心跳：单批 LLM 可能跑 300s
    base = (tr.get("base_url") or "").rstrip("/")
    if not base:
        return ""
    if _is_down(base):
        return ""      # 刚连不上过，直接走回退，不再逐批去撞
    payload = {"model": tr.get("model") or "local", "temperature": temperature,
               "max_tokens": max_tokens, "messages": messages}
    if extra:
        payload.update(extra)       # 调用方专用字段（如 reasoning_effort），不改全局行为
    if tr.get("no_think"):
        if is_deepseek(base, tr.get("model")):
            # DeepSeek 的 flash 是推理模型，思考 token 也计入 max_tokens：
            # 批次一大思考吃光预算，content 就回空串（实测 80 条判读大面积空回）。
            payload["thinking"] = {"type": "disabled"}
            payload["reasoning_effort"] = "none"
        else:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + (tr.get("api_key") or "sk-local"),
                 "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        _DOWN.pop(base, None)          # 通了就清掉熔断标记
        _log_usage(data, base, tr.get("model") or "", kind)
        u = data.get("usage")
        if isinstance(u, dict):
            USAGE["calls"] += 1
            USAGE["prompt"] += int(u.get("prompt_tokens") or 0)
            USAGE["completion"] += int(u.get("completion_tokens") or 0)
            USAGE["total"] += int(u.get("total_tokens") or 0)
            USAGE["cached"] += int((u.get("prompt_cache_hit_tokens")
                                    or u.get("cached_tokens") or 0))
        return (data["choices"][0]["message"].get("content") or "").strip()
    except urllib.error.HTTPError as exc:
        # 服务端有响应（4xx/5xx）说明端点是活的，不算"连不上"，不熔断
        log(f"[llm] HTTP {exc.code}：{base}")
        return ""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _DOWN[base] = time.time()
        log(f"[llm] {base} 连不上（{type(exc).__name__}），后面 {int(_DOWN_TTL)} 秒直接走回退")
        return ""
    except (KeyError, ValueError) as exc:
        log(f"[llm] 回包解析失败：{type(exc).__name__}: {exc}")
        return ""


def translate_paras(paras: list[str], tr: dict, kind: str = "read",
                    batch: int = 8) -> list[str]:
    """把正文段落逐段译成中文，返回等长数组（失败的位置是空串）。

    和 translate_texts 的区别：那边输入是「标题+摘要」，字段固定 t/s；
    正文段落可能上万字，所以按 batch 行一批发，用 s 字段，按 i 对位。
    """
    if not paras or not (tr.get("base_url") or "").strip():
        return ["" for _ in paras]
    if not batch or batch <= 0:
        batch = len(paras)
    timeout = float(tr.get("timeout", 180))
    out = ["" for _ in paras]
    head = ("你是翻译。把下面每行 JSON 的 s 翻译成自然、准确的简体中文；"
            "专有名词、公司名、产品名、模型名保留英文；不要解释、不要增删内容。\n"
            "输入（每行一个 JSON 对象）：\n")
    tail = ("\n\n只输出同样格式的 JSONL：每行一个 JSON 对象，字段 i/s，"
            "条数与输入一致、不许省略，不要数组、不要代码块、不要解释。")
    for start in range(0, len(paras), batch):
        chunk = paras[start:start + batch]
        rows = [{"i": k, "s": (v or "")[:2000]} for k, v in enumerate(chunk)]
        prompt = head + "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + tail
        text = _post_chat([{"role": "user", "content": prompt}], tr,
                          temperature=0.2, timeout=timeout, kind=kind,
                          max_tokens=min(8000, max(1200, 400 * len(chunk))))
        rows_out = parse_rows(text) if text else []
        got = {}
        for row in rows_out:
            try:
                k = int(row.get("i"))
            except (TypeError, ValueError):
                continue
            val = (row.get("s") or row.get("t") or "").strip()
            if 0 <= k < len(chunk) and val:
                got[k] = val
        for k, val in got.items():
            out[start + k] = val
    return out


def parse_rows(text: str) -> list[dict]:
    """把模型回复抠成 [{...}]：优先 JSONL（每行一个对象），兼容 JSON 数组 /
    {"items":[...]} / 代码围栏 / 前后废话。坏行只丢那一行，不整批失败。"""
    body = re.sub(r"```(?:jsonl|json)?", "", (text or "")).strip()
    if not body:
        return []
    rows: list[dict] = []
    bad = 0
    for line in body.splitlines():
        s = line.strip().rstrip(",")
        if not s:
            continue
        if s.startswith("["):
            s = s[1:].lstrip()
        if s.endswith("]"):
            s = s[:-1].rstrip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            bad += 1
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    if rows:
        # 模型可能把 JSONL 整个包进 {"items":[...]}（开了 JSON 模式时尤其常见）→ 拆开
        flat: list[dict] = []
        for obj in rows:
            inner = None
            for key in ("items", "results", "data"):
                if isinstance(obj.get(key), list):
                    inner = obj[key]
                    break
            if inner is not None and "i" not in obj:
                flat.extend(o for o in inner if isinstance(o, dict))
            else:
                flat.append(obj)
        if bad:
            log(f"[parse_rows] 跳过 {bad} 行坏行")
        return flat
    # 退回整体解析：模型忽略 JSONL 指令、直接给数组/对象时走这里
    try:
        whole = json.loads(body)
    except ValueError:
        whole = None
    if isinstance(whole, list):
        return [o for o in whole if isinstance(o, dict)]
    if isinstance(whole, dict):
        for key in ("items", "results", "data"):
            if isinstance(whole.get(key), list):
                return [o for o in whole[key] if isinstance(o, dict)]
        return [whole]
    out: list[dict] = []
    dec = json.JSONDecoder()
    pos = 0
    while pos < len(body):
        brace = body.find("{", pos)
        if brace < 0:
            break
        try:
            obj, end = dec.raw_decode(body[brace:])
        except ValueError:
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
        pos = brace + end
    return out


def batch_size(value, default: int, total: int) -> int:
    """0/负数 = 一次全发；未填或非法 = 默认；正整数 = 不超过 total。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return max(1, min(default, total)) if total else default
    if n <= 0:
        return max(1, total)
    return max(1, min(n, total)) if total else n


def pick_groups(scored: list[tuple[float, list[dict]]],
                sources: list[dict], cfg: dict) -> list[list[dict]]:
    """从已排序的组里挑要闻：每源配额 + 每类软配额。

    类配额是**软**的——先按配额挑，若某类今天没货导致没凑满，
    再补满（不然"摄影没新闻"会白空一半名额）。
    """
    quota = int(cfg.get("per_source", 8))
    cap = int(cfg["max_items"])
    # 分类组配额：不让某一类把要闻吃满（8 个摄影源 vs 12 个科技源就是这种局面）。
    # 值可以是比例（0~1，按 max_items 折算）或绝对条数。
    cat_of = {s.get("name"): (s.get("category") or "") for s in sources}
    raw_cq = cfg.get("category_quota") or {}
    default_cq = raw_cq.get("*", 0.7) if isinstance(raw_cq, dict) else 0.7

    def _cap_of(cat: str) -> int:
        v = (raw_cq.get(cat, default_cq) if isinstance(raw_cq, dict) else default_cq)
        try:
            v = float(v)
        except (TypeError, ValueError):
            return cap
        return max(1, int(v * cap)) if 0 < v <= 1 else max(1, int(v))

    picked, counts, cat_counts = [], {}, {}
    # 第一趟：遵守每源配额 + 每类配额
    for sc, g in scored:
        src = g[0]["source"]
        cat = cat_of.get(src, "")
        if counts.get(src, 0) >= quota:
            continue
        if cat and cat_counts.get(cat, 0) >= _cap_of(cat):
            continue
        picked.append(g)
        counts[src] = counts.get(src, 0) + 1
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
        if len(picked) >= cap:
            break
    # 第二趟：**配额是软的**——若某类没货导致没凑满，用剩余条目补满，
    # 不然"摄影今天没新闻"会白白空掉一半名额。
    if len(picked) < cap:
        taken = {id(g) for g in picked}
        for sc, g in scored:
            if len(picked) >= cap:
                break
            if id(g) in taken:
                continue
            src = g[0]["source"]
            if counts.get(src, 0) >= quota:
                continue
            picked.append(g)
            counts[src] = counts.get(src, 0) + 1
    groups = picked
    log(f"[select] 选中 {len(groups)} 组；分类分布 "
        + "、".join(f"{k or '未分类'}={v}" for k, v in sorted(cat_counts.items(), key=lambda x: -x[1])))
    return groups


PROFILES_DIR = ROOT / "profiles"
DEFAULT_PROFILE = "tech-news"


def _read_text(path: Path, limit: int = 4000) -> str:
    try:
        return path.read_text(encoding="utf-8")[:limit].strip()
    except OSError:
        return ""


def load_profiles() -> dict[str, dict]:
    """读 profiles/<id>/：编辑策略从代码里搬出来，改判读标准不用改 Python、不用重打包。

    目录不存在或全坏时返回空 dict，调用方回退到内置默认（保证不会因为缺文件就跑不动）。
    """
    out: dict[str, dict] = {}
    base = PROFILES_DIR
    if not base.exists():
        base = BUNDLE / "profiles"      # 打包版还没落盘时直接读包内
    if not base.is_dir():
        return out
    for d in sorted(base.iterdir()):
        if not d.is_dir():
            continue
        try:
            meta = json.loads((d / "profile.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pid = str(meta.get("id") or d.name)
        analysis = _read_text(d / "analysis.md")
        if not analysis:
            continue                       # 没有评分标准的 profile 等于没配，跳过
        out[pid] = {
            "id": pid,
            "name": str(meta.get("name") or pid),
            "analysis": analysis,
            "enrichment": _read_text(d / "enrichment.md"),
            "min_fresh": meta.get("min_fresh"),
            "min_credible": meta.get("min_credible"),
            "enabled": meta.get("enabled", True) is not False,
        }
    return out


def profile_prompt(prof: dict, today: str, rows: list[dict]) -> str:
    """一个 profile 的完整判读提示词：profile 的描述 + 输出契约 + 本批数据。"""
    return (
        f"今天是 {today}。\n\n"
        f"{prof['analysis']}\n\n"
        "逐条给四个字段：\n"
        "- fresh：1-5。这条讲的事是不是最近发生的？5=今天/本周，3=最近一个月，"
        "1=很久以前的旧闻、过时版本或常青文档。文章讲的是旧版本旧事件（哪怕今天被转载），"
        "fresh 最多 2。\n"
        "- credible：1-5。5=官方/论文/一手实测，3=可信媒体，1=传闻/营销。\n"
        "- news：1=新闻/发布/事件，0=教程/观点/文档/招聘/广告。\n"
        "- why：见下面的写法要求。\n\n"
        + (f"why 的写法：\n{prof['enrichment']}\n\n" if prof.get("enrichment") else "")
        + "输入（每行一个 JSON 对象）：\n"
        + "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
        + "\n\n只输出同样格式的 JSONL：每行一个 JSON 对象，字段 i/fresh/credible/news/why，"
          "条数与输入一致、不许省略，不要数组、不要代码块、不要解释。"
    )


def judge_clusters(groups: list[list[dict]], cfg: dict) -> tuple[list[list[dict]], str]:
    wait_warm(140, cfg)               # 抓源已跑完，这时等模型醒；云端可用就只等 8 秒
    """本地模型判时效/可信/是否新闻；结果缓存 7 天。失败时原样返回（不拦流程）。"""
    jcfg = cfg.get("judge", {})
    if not jcfg.get("enabled", True):
        return groups, "跳过（配置关闭）"
    tr = jcfg.get("llm") or llm_endpoint(cfg, "judge")
    strict = bool(jcfg.get("strict", False))
    min_fresh = 4 if strict else int(jcfg.get("min_fresh", 3))
    min_cred = 3 if strict else int(jcfg.get("min_credible", 2))
    drop_non_news = bool(jcfg.get("drop_non_news", True))

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA_DIR / "intel.db")
    conn.execute("""CREATE TABLE IF NOT EXISTS judge(
        url TEXT PRIMARY KEY, fresh INT, credible INT, news INT, why TEXT, checked TEXT)""")
    cache: dict[str, dict] = {}
    for url, fresh, credible, news, why, checked in conn.execute(
            "SELECT url,fresh,credible,news,why,checked FROM judge"):
        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(checked)).days <= 7:
                cache[url] = {"fresh": fresh, "credible": credible, "news": news, "why": why}
        except ValueError:
            pass

    # ── profiles：判读标准按内容形态分流（摄影不该用科技新闻的尺子）
    profiles = load_profiles()
    if not profiles:
        profiles = {DEFAULT_PROFILE: {"id": DEFAULT_PROFILE, "name": "默认", "analysis": "",
                                      "enrichment": "", "min_fresh": None,
                                      "min_credible": None, "enabled": True}}
    want = str(jcfg.get("default_profile") or DEFAULT_PROFILE)
    fallback = want if want in profiles else next(iter(profiles))
    for g in groups:
        pid = str(g[0].get("profile") or "")
        pid = pid if pid in profiles else fallback
        for item in g:
            item["profile"] = pid

    cloud_batches = 0
    todo = [g[0] for g in groups if g[0]["url"] not in cache]
    # 补抓时提示词里的"今天"必须是目标日，否则会按真实今天判旧闻
    today = RUN.get("day") or datetime.now().strftime("%Y-%m-%d")

    def one_batch(chunk: list[dict], prof: dict) -> list[dict]:
        nonlocal cloud_batches
        _budget = int(cfg.get("judge", {}).get("summary_chars") or 320)
        rows = [{"i": k, "title": it["title"][:120],
                 "summary": sample_text(it["summary"], _budget),
                 "source": it["source"], "tier": it["tier"],
                 "published": it["published"][:10]} for k, it in enumerate(chunk)]
        prompt = profile_prompt(prof, today, rows)
        cap = min(8000, max(1200, 300 + 60 * len(chunk)))
        got = parse_rows(_post_chat([{"role": "user", "content": prompt}], tr,
                                    temperature=0.1, timeout=300, max_tokens=cap,
                                    kind="judge"))
        if not got:
            # 坑：本地模型没起/没解出可用行 → 必须回退云端，不许静默空结果。
            # 判别是抽取任务，回退端点也要关思考（见 _post_chat 注释）。
            online = online_endpoint(cfg, think=False)
            if online:
                got = parse_rows(_post_chat([{"role": "user", "content": prompt}], online,
                                            temperature=0.1, timeout=300, max_tokens=cap,
                                            kind="judge"))
                if got:
                    cloud_batches += 1
        return got

    def apply(chunk: list[dict], rows: list[dict]) -> int:
        filled = 0
        for row in rows:
            try:
                k = int(row.get("i"))
            except (TypeError, ValueError):
                continue
            if not 0 <= k < len(chunk):
                continue
            item = chunk[k]
            try:
                fresh = max(1, min(5, int(row.get("fresh", 3))))
                credible = max(1, min(5, int(row.get("credible", 3))))
                news = 1 if int(row.get("news", 1)) else 0
            except (TypeError, ValueError):
                continue
            cache[item["url"]] = {"fresh": fresh, "credible": credible,
                                  "news": news, "why": str(row.get("why") or "")[:40]}
            filled += 1
        return filled

    def run(chunk: list[dict], prof: dict) -> None:
        # 只有大批次才值得对半拆（拆的收益是"别一次丢一大片"）；
        # 小批次失败直接交给末尾的单条补漏，避免模型整体不可用时把调用数放大好几倍。
        if apply(chunk, one_batch(chunk, prof)) == 0 and len(chunk) > 12:
            mid = len(chunk) // 2
            run(chunk[:mid], prof)
            run(chunk[mid:], prof)

    # 按 profile 分批：一次调用里混两种尺子，模型必然按最强的那套判
    by_prof: dict[str, list[dict]] = {}
    for it in todo:
        by_prof.setdefault(it.get("profile") or fallback, []).append(it)
    done = 0
    _stage("judge", 0, len(todo))
    for pid, items in by_prof.items():
        prof = profiles.get(pid) or profiles[fallback]
        if not prof.get("enabled", True):
            continue
        step = batch_size(jcfg.get("batch"), 6, len(items))
        for start in range(0, len(items), step):
            chunk = items[start:start + step]
            run(chunk, prof)
            done += len(chunk)
            _stage("judge", done, len(todo))
    # 缺口单条补漏（最多补 24 条，避免偶发格式问题拖长整轮）
    for item in [it for it in todo if it["url"] not in cache][:24]:
        apply([item], one_batch([item], profiles.get(item.get("profile") or fallback)
                                or profiles[fallback]))
    now = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        "INSERT OR REPLACE INTO judge(url,fresh,credible,news,why,checked) VALUES(?,?,?,?,?,?)",
        [(u, v["fresh"], v["credible"], v["news"], v["why"], now) for u, v in cache.items()])
    conn.commit()
    conn.close()

    kept, dropped, judged = [], 0, 0
    for group in groups:
        lead = group[0]
        j = cache.get(lead["url"])
        if not j:
            kept.append(group)
            continue
        judged += 1
        if drop_non_news and not j["news"]:
            dropped += 1
            continue
        _p = profiles.get(lead.get("profile") or fallback) or {}
        _mf = _p.get("min_fresh")
        _mc = _p.get("min_credible")
        if j["fresh"] < (int(_mf) if _mf else min_fresh):
            dropped += 1
            continue
        if j["credible"] < (int(_mc) if _mc else min_cred):
            dropped += 1
            continue
        if strict and lead["tier"] > 2:
            dropped += 1
            continue
        # 判别结果回写进每条（render/GUI 用）
        for item in group:
            item["fresh"] = j["fresh"]
            item["credible"] = j["credible"]
            item["news"] = j["news"]
            item["why"] = j["why"]
        lead["_judge_bonus"] = (j["fresh"] - 3) * 2.0 + (j["credible"] - 3) * 1.5
        kept.append(group)
    kept.sort(key=lambda g: -(score_item(g[0], len(g), cfg.get("keywords", []), now_utc().timestamp())
                               + g[0].get("_judge_bonus", 0.0)))
    note = f"已判 {judged}/{len(groups)} 组，丢 {dropped} 组（旧闻/非新闻/低可信）"
    if cloud_batches:
        note += f"；云端 {cloud_batches} 批"
    return kept, note


TR_CACHE_DAYS = 30


def tr_key(item: dict) -> str:
    """翻译缓存的键：**URL + 原文指纹**。

    只用 URL 不行——同一篇文章改过标题/摘要就会拿到过期译文；
    只用正文又会让"同一条出现两次"各翻一遍。两个拼起来最省也最准。
    """
    h = hashlib.sha1((item.get("title", "") + "\x00"
                      + (item.get("summary") or "")[:300]).encode("utf-8")).hexdigest()[:10]
    return f"{item.get('url', '')}#{h}"


def tr_cache_load() -> dict[str, dict]:
    out: dict[str, dict] = {}
    try:
        conn = sqlite3.connect(DATA_DIR / "intel.db")
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS tr_cache(
                k TEXT PRIMARY KEY, t TEXT, s TEXT, seen TEXT)""")
            for k, t, s in conn.execute("SELECT k,t,s FROM tr_cache"):
                out[k] = {"t": t or "", "s": s or ""}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log(f"[tr] 读缓存失败（不影响本轮）：{type(exc).__name__}")
    return out


def tr_cache_save(rows: dict[str, dict]) -> None:
    if not rows:
        return
    try:
        conn = sqlite3.connect(DATA_DIR / "intel.db")
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS tr_cache(
                k TEXT PRIMARY KEY, t TEXT, s TEXT, seen TEXT)""")
            today = datetime.now().strftime("%Y-%m-%d")
            conn.executemany(
                "INSERT OR REPLACE INTO tr_cache(k,t,s,seen) VALUES(?,?,?,?)",
                [(k, v.get("t", ""), v.get("s", ""), today) for k, v in rows.items()])
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log(f"[tr] 写缓存失败（不影响本轮）：{type(exc).__name__}")


def tr_cache_prune() -> None:
    """删掉 N 天没再见过的译文，别让缓存无限长。"""
    try:
        conn = sqlite3.connect(DATA_DIR / "intel.db")
        try:
            cut = (datetime.now() - timedelta(days=TR_CACHE_DAYS)).strftime("%Y-%m-%d")
            conn.execute("DELETE FROM tr_cache WHERE seen < ?", (cut,))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def maybe_translate(clusters: list[list[dict]], cfg: dict) -> tuple[dict[str, dict], str]:
    wait_warm(120, cfg)
    tr = resolve_key(cfg.get("translate", {}), cfg)
    if not tr.get("enabled", True):
        return {}, "翻译已关闭"
    if not tr.get("base_url"):
        return {}, "未配置翻译服务"
    # 只翻译英文条目（中文源不用翻）
    targets = []
    for group in clusters:
        for item in group:
            if item["lang"] == "en" and len(targets) < 80:
                targets.append(item)
    if not targets:
        return {}, "没有需要翻译的英文条目"

    cache = tr_cache_load()
    todo_idx = [i for i, it in enumerate(targets) if tr_key(it) not in cache]
    mapping: dict[str, dict] = {t["url"]: cache[tr_key(t)] for t in targets if tr_key(t) in cache}
    hit = len(targets) - len(todo_idx)
    fresh: dict[str, dict] = {}

    if todo_idx:
        pairs = [(targets[i]["title"], sample_text(targets[i]["summary"], 300))
                 for i in todo_idx]
        got = translate_texts(pairs, tr)
        online = online_endpoint(cfg, think=False)   # 补漏也关思考（抽取任务）
        if online:
            missing = [i for i in range(len(pairs)) if i not in got]
            if missing:
                sub = [pairs[i] for i in missing]
                got2 = translate_texts(sub, online, report=False)
                for k, idx in enumerate(missing):
                    if k in got2:
                        got[idx] = got2[k]
        for k, idx in enumerate(todo_idx):
            if k in got:
                item = targets[idx]
                mapping[item["url"]] = got[k]
                fresh[tr_key(item)] = got[k]
        tr_cache_save(fresh)
        tr_cache_prune()

    if not mapping:
        return {}, "翻译服务不可用（本地/云端都没成）"
    note = f"已翻译 {len(mapping)}/{len(targets)} 条英文"
    if hit:
        note += f"（{hit} 条命中缓存，省 {hit} 次调用）"
    return mapping, note


# ---------------------------------------------------------------- 输出

CSS = """
:root{--bg:#0f1115;--card:#171a21;--ink:#e8eaf0;--sub:#9aa3b2;--acc:#6c8cff;--brd:#262b36}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:860px;margin:0 auto;padding:28px 18px 60px}
header{border-bottom:1px solid var(--brd);padding-bottom:14px;margin-bottom:18px}
h1{font-size:22px;margin:0 0 6px}
.meta{color:var(--sub);font-size:12.5px}
.alert{background:#1d2433;border:1px solid #33406b;border-radius:10px;padding:10px 12px;margin:14px 0;font-size:13px}
.alert b{color:var(--acc)}
h2{font-size:15px;color:var(--sub);margin:26px 0 10px;letter-spacing:.04em}
.card{background:var(--card);border:1px solid var(--brd);border-radius:12px;padding:13px 15px;margin:9px 0}
.card h3{margin:0 0 6px;font-size:16px;line-height:1.45}
.orig{color:var(--sub);font-size:12px;margin:2px 0 6px}
.tag{display:inline-block;font-size:11px;color:#9fb0ff;background:#1b2336;border:1px solid #2b3757;border-radius:6px;padding:0 6px;margin-right:6px}
.tag.warn{color:#ffd479;border-color:#6b5320;background:#2a2213}
.tier1{color:#8fe3b0;border-color:#2c5b45;background:#14261e}
.sum{color:#cfd5e2;font-size:13.5px}
.sum-orig{color:#6f7a8c;font-size:12px;margin-top:4px}
details summary{cursor:pointer;color:var(--sub);font-size:12px;margin-top:6px}
footer{color:var(--sub);font-size:12px;margin-top:30px;border-top:1px solid var(--brd);padding-top:12px}
a{color:var(--acc);text-decoration:none}
"""


def safe_link(url: str) -> str:
    """只放行 http/https 链接。

    `html.escape` 不挡 `javascript:`——一个恶意 RSS 只要给出
    `javascript:...` 当 link，你在简报里点一下就会在本机 origin 里执行脚本。
    点不在就返回空串（链接会渲染成不可点）。
    """
    u = str(url or "").strip()
    return u if re.match(r"(?i)^https?://", u) else ""


def esc(s: str) -> str:
    return html.escape(s or "")


def render_html(day: str, clusters: list[list[dict]], cfg: dict, tr_note: str,
                health: list[tuple[str, str]], kw_alerts: list[str]) -> str:
    translated = cfg.get("_translated", {})
    parts = [f"<!doctype html><html lang='zh-CN'><meta charset='utf-8'>",
             f"<meta name='viewport' content='width=device-width,initial-scale=1'>",
             f"<title>情报台 · {day}</title><style>{CSS}</style><body><div class='wrap'>",
             f"<header><h1>情报台 · {day}</h1>",
             f"<div class='meta'>抓取 {len(clusters)} 组 · 翻译：{esc(tr_note)}</div></header>"]
    if kw_alerts:
        parts.append("<div class='alert'>关键词命中：<b>" + esc("、".join(kw_alerts)) + "</b></div>")
    parts.append("<h2>要闻</h2>")
    for group in clusters[:10]:
        parts.append(render_card(group, translated))
    rest = clusters[10:40]
    if rest:
        parts.append("<h2>更多</h2>")
        for group in rest:
            parts.append(render_card(group, translated, compact=True))
    parts.append("<footer>")
    for name, state in health:
        parts.append(f"{esc(name)}：{esc(state)}<br>")
    parts.append("</footer></div></body></html>")
    return "\n".join(parts)


def render_card(group: list[dict], translated: dict[str, dict], compact: bool = False) -> str:
    group = sorted(group, key=lambda x: (-x["tier"], -x["ts"]))
    lead = group[0]
    tr = translated.get(lead["url"], {})
    title_zh = tr.get("t") or ""
    sum_zh = tr.get("s") or ""
    tags = "".join(
        f"<span class='tag tier{i['tier']}'>{esc(i['source'])}</span>" for i in group[:4]
    )
    if lead.get("fresh"):
        tags += (f"<span class='tag'>时效 {lead['fresh']}/5</span>"
                 f"<span class='tag'>可信 {lead['credible']}/5</span>")
    when = datetime.fromtimestamp(lead["ts"], timezone.utc).astimezone().strftime("%m-%d %H:%M")
    head = f"<h3>{esc(title_zh or lead['title'])}</h3>"
    orig = f"<div class='orig'>{esc(lead['title'])}</div>" if title_zh else ""
    summary = sum_zh or lead["summary"]
    sum_html = f"<div class='sum'>{esc(summary[:400])}</div>" if summary else ""
    links = " · ".join(f"<a href='{esc(safe_link(i['url']))}' target='_blank' rel='noopener'>{esc(i['source'])}</a>"
                       for i in group[:3])
    extra = ""
    if len(group) > 1:
        extra = "<details><summary>其他来源</summary>" + "".join(
            f"<div class='sum-orig'><a href='{esc(safe_link(i['url']))}' target='_blank' rel='noopener'>{esc(i['source'])}</a> · {esc(i['title'])}"
            + (" <span class='tag'>同稿</span>" if i.get("wire") else "") + "</div>"
            for i in group[1:5]) + "</details>"
    _wires = sum(1 for i in group if i.get("wire"))
    if _wires:
        tags += (f"<span class='tag' title='同稿转载不计入多源佐证'>"
                 f"同稿 ×{_wires}</span>")
    if lead.get("fig_warn"):
        tags += (f"<span class='tag warn' title='这些数字在原文里找不到："
                 f"{esc('、'.join(lead['fig_warn']))}'>⚠ 数字待核</span>")
    body = "" if compact else sum_html + extra
    return (f"<div class='card'>{head}{orig}<div>{tags}<span class='meta'>{when}</span></div>"
            f"{body}<div class='sum-orig'>原文：{links}</div></div>")


def _md(text: str, limit: int = 0) -> str:
    """Markdown 里的一行文本：折叠换行 + 转义尖括号/方括号/反引号。

    外部 feed 的 title、模型输出的 why/summary 都可能带 `[点我](javascript:...)`
    或实体编码的 `<img onerror>`，原样落盘后被支持 raw HTML 的查看器打开就执行。
    """
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if limit:
        t = t[:limit]
    return (t.replace("\\", "\\\\").replace("<", "&lt;").replace(">", "&gt;")
             .replace("[", "\\[").replace("]", "\\]").replace("`", "\\`"))


def render_feed(day: str, clusters: list[list[dict]], cfg: dict,
                tr_map: dict[str, dict]) -> str:
    """RSS 2.0：把当天简报变成可订阅的东西。

    手机端（B 形态）和任何阅读器都能订，是"把东西送出去"的最小成本手段。
    只放标题 + 链接 + 一句摘要，**不放全文**（版权与体积）。
    """
    from email.utils import format_datetime
    site = str(cfg.get("feed_site") or "http://127.0.0.1:5360/")
    title = str(cfg.get("feed_title") or "情报台")

    def item_xml(group: list[dict]) -> str:
        lead = group[0]
        tr = tr_map.get(lead.get("url", ""), {}) or {}
        t = (tr.get("t") or lead.get("title") or "").strip()
        desc = (tr.get("s") or lead.get("summary") or "").strip()[:300]
        link = safe_link(lead.get("url", ""))
        try:
            pub = format_datetime(
                datetime.fromtimestamp(lead["ts"], timezone.utc).astimezone())
        except (KeyError, OSError, ValueError, TypeError):
            pub = ""
        return ("<item>"
                f"<title>{esc(t)}</title>"
                f"<link>{esc(link)}</link>"
                f"<guid isPermaLink='false'>{esc(lead.get('cid') or link)}</guid>"
                f"<description>{esc(desc)}</description>"
                + (f"<pubDate>{pub}</pubDate>" if pub else "")
                + "</item>")

    items = "".join(item_xml(g) for g in clusters)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0"><channel>'
            f"<title>{esc(title)}</title>"
            f"<link>{esc(site)}</link>"
            f"<description>{esc(title)} · {esc(day)}</description>"
            "<language>zh-CN</language>"
            + items + "</channel></rss>")


def render_md(day: str, clusters: list[list[dict]], cfg: dict, tr_note: str,
              health: list[tuple[str, str]], kw_alerts: list[str]) -> str:
    translated = cfg.get("_translated", {})
    lines = [f"# 情报台 · {day}", "", f"翻译：{tr_note}", ""]
    if kw_alerts:
        lines += ["**关键词命中：** " + "、".join(kw_alerts), ""]
    for group in clusters[:40]:
        group = sorted(group, key=lambda x: (-x["tier"], -x["ts"]))
        lead = group[0]
        tr = translated.get(lead["url"], {})
        title = tr.get("t") or lead["title"]
        lines.append(f"## {_md(title)}")
        if tr.get("t"):
            lines.append(f"*{_md(lead['title'])}*")
        lines.append(f"- 来源：{_md(' / '.join(i['source'] for i in group[:3]))}")
        if lead.get("fresh"):
            lines.append(f"- 判别：时效 {lead['fresh']}/5 · 可信 {lead['credible']}/5 · {_md(lead.get('why', ''))}")
        summary = tr.get("s") or lead["summary"]
        if summary:
            lines.append(f"- 摘要：{_md(summary, 400)}")
        lines.append(f"- 原文：{safe_link(lead['url'])}")
        lines.append("")
    lines += ["---", "源状态："] + [f"- {_md(n)}：{_md(st)}" for n, st in health]
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程

def load_topics() -> list[dict]:
    try:
        data = json.loads((ROOT / "topics.json").read_text(encoding="utf-8"))
        return [c for c in data.get("categories", []) if isinstance(c, dict)]
    except (OSError, ValueError):
        return []


def flat_tags(category: str = "") -> list[str]:
    out, seen = [], set()
    for cat in load_topics():
        if category and cat.get("name") != category:
            continue
        for tag in cat.get("tags", []):
            tag = str(tag).strip()
            if tag and tag not in seen:
                seen.add(tag)
                out.append(tag)
    return out


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_db(items: list[dict]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA_DIR / "intel.db")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS seen(url TEXT PRIMARY KEY, title TEXT, first_seen TEXT)")
        now = datetime.now(timezone.utc).isoformat()
        conn.executemany("INSERT OR IGNORE INTO seen(url,title,first_seen) VALUES(?,?,?)",
                         [(i["url"], i["title"], now) for i in items])
        conn.commit()
    finally:
        conn.close()


def save_digest(day: str, groups: list[list[dict]], translated: dict[str, dict],
                keywords: list[str], replace: bool = True) -> None:
    """把这一天的简报写进 digest。

    replace=False 用于**分类抓取**（--category）：只增改本轮抓到的条目，
    不删当天其它类。replace=True 也**不允许空 groups**——空结果删整天等于丢数据。
    """
    if not groups:
        log("[digest] 本轮没有条目，保留当天已有数据不覆盖")
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA_DIR / "intel.db")
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS digest(
            day TEXT, cid TEXT, score REAL, payload TEXT, PRIMARY KEY(day, cid))""")
        if replace:
            conn.execute("DELETE FROM digest WHERE day=?", (day,))
        rows = []
        for group in groups:
            group = sorted(group, key=lambda x: (-x["tier"], -x["ts"]))
            lead = group[0]
            tr = translated.get(lead["url"], {})
            age_h = max(0.0, (now_utc().timestamp() - lead["ts"]) / 3600.0)
            age_score = 5 if age_h <= 6 else 4 if age_h <= 24 else 3 if age_h <= 48 else 2 if age_h <= 168 else 1
            fresh = min(int(lead.get("fresh") or 5), age_score)
            payload = {
                "cid": hashlib.sha1(lead["url"].encode("utf-8")).hexdigest()[:12],
                "title": lead["title"],
                "title_zh": tr.get("t") or "",
                "summary": lead["summary"],
                "summary_zh": tr.get("s") or "",
                "source": lead["source"],
                "profile": lead.get("profile") or "",
                "tier": lead["tier"],
                "lang": lead["lang"],
                "published": lead["published"],
                "score": score_item(lead, indep_size(group), keywords,
                                    now_utc().timestamp()),
                "indep": indep_size(group),
                "wire": bool(lead.get("wire")),
                "keywords": keyword_hits(lead, keywords),
                "image": lead.get("image", ""),
                "fig_warn": lead.get("fig_warn") or [],
                "fresh": fresh,
                "fresh_age": age_score,
                "llm_fresh": lead.get("fresh"),
                "credible": lead.get("credible"),
                "news": lead.get("news"),
                "why": lead.get("why", ""),
                "links": [{"source": i["source"], "title": i["title"], "url": i["url"]}
                          for i in group[:5]],
            }
            rows.append((day, payload["cid"], payload["score"], json.dumps(payload, ensure_ascii=False)))
        conn.executemany("INSERT OR REPLACE INTO digest(day,cid,score,payload) VALUES(?,?,?,?)", rows)
        conn.commit()
    finally:
        conn.close()


def write_backfill_note(day: str, groups: list[list[dict]], tr_note: str,
                        health: list[tuple[str, str]], keywords: list[str],
                        judge_note: str = "", skipped_old: int = 0,
                        skipped_sources: list[str] | None = None) -> None:
    """补抓**不碰 last_run.json**（否则"今天抓过没有"的判断就废了），
    单独记一份 data/backfill/<day>.json，界面据此给那天打「补」标记。"""
    try:
        d = DATA_DIR / "backfill"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{day}.json").write_text(json.dumps({
            "day": day,
            "at": datetime.now().isoformat(timespec="seconds"),
            "items": sum(len(g) for g in groups),
            "clusters": len(groups),
            "judge": judge_note,
            "translate": tr_note,
            "dedupe_skipped": skipped_old,
            "skipped_sources": skipped_sources or [],
            "health": [{"name": n, "state": s} for n, s in health],
            "partial": True,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"[backfill] 已记 {day} 的补抓标记（{len(groups)} 组）")
    except OSError as exc:
        log(f"[backfill] 写标记失败：{type(exc).__name__}: {exc}")


def write_last_run(day: str, groups: list[list[dict]], tr_note: str,
                   health: list[tuple[str, str]], keywords: list[str],
                   judge_note: str = "", skipped_old: int = 0,
                   category: str = "", junk_dropped: int = 0,
                   fig_warn: int = 0, wire_dropped: int = 0) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "day": day,
        "items": sum(len(g) for g in groups),
        "clusters": len(groups),
        "translate": tr_note,
        "judge": judge_note,
        "dedupe_skipped": skipped_old,
        "category": category,
        "junk_dropped": junk_dropped,     # 入库前被规则挡掉的"不是新闻"
        "fig_warn": fig_warn,             # 摘要里在原文找不到的数字（条数）
        "wire_dropped": wire_dropped,     # 判为"同稿转载"的条数
        "health": [{"name": n, "state": s} for n, s in health],
        "keywords": keywords,
    }
    (DATA_DIR / "last_run.json").write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                            encoding="utf-8")


def run(args: argparse.Namespace) -> int:
    cfg = load_json(ROOT / "config.json", {})
    set_proxy((cfg.get("network") or {}).get("proxy") or "")
    cfg["hours"] = args.hours or cfg.get("hours", 48)
    cfg["_category"] = getattr(args, "category", "") or ""
    category = cfg["_category"]
    cfg["max_items"] = cfg.get("max_items", 60)
    keywords = flat_tags(category) or cfg.get("keywords", [])

    # 补抓：目标日 = 那一整天；as_of = 那天 23:59（用它代替 now 算时效/排序）
    target = (getattr(args, "backfill", "") or "").strip()
    all_days = bool(getattr(args, "all_days", False))
    if target:
        try:
            start_ts, end_ts = day_bounds(target)
        except ValueError:
            log(f"[backfill] 日期格式不对：{target}（要 YYYY-MM-DD）")
            return 2
        cutoff, upper = start_ts, end_ts
        day = target
        as_of = end_ts - 60
        RUN.update(kind="backfill", day=day, as_of=as_of)
        cfg["_backfill_day"] = day
        log(f"[backfill] 目标日 {day}："
            f"{datetime.fromtimestamp(start_ts):%Y-%m-%d %H:%M} 起 24 小时")
    else:
        cutoff = now_utc().timestamp() - cfg["hours"] * 3600
        upper = float("inf")
        day = datetime.now().strftime("%Y-%m-%d")
        as_of = now_utc().timestamp()
        RUN.update(kind="", day="", as_of=None)

    sources = load_json(ROOT / "sources.json", [])
    if category:
        sources = [x for x in sources if x.get("category") in ("", "*", category)]
    skipped_sources: list[str] = []
    if target:
        # GitHub Trending 只有今天；搜索没有可靠日期（且你会把无日期结果丢掉）
        skipped_sources = [x["name"] for x in sources if x.get("kind") in ("search", "github")]
        sources = [x for x in sources if x.get("kind") not in ("search", "github")]

    from concurrent.futures import ThreadPoolExecutor, as_completed
    from concurrent.futures import TimeoutError as FuturesTimeout

    def fetch_one(src: dict) -> tuple[str, list[dict] | None, str]:
        fetcher = FETCHERS.get(src.get("kind", "rss"))
        if not fetcher:
            return src["name"], None, "未知类型"
        try:
            got = fetcher(src, cfg)
            return src["name"], [i for i in got if cutoff <= i["ts"] < upper], ""
        except Exception as exc:  # noqa: BLE001
            return src["name"], None, f"{type(exc).__name__}"

    items: list[dict] = []
    health: list[tuple[str, str]] = []
    junk_total = 0
    # 域名冷却：连续失败的源今天别再撞（一次 6 秒超时 × 每轮 = 白等）
    cstate = load_cooldown()
    cd_fails = int((cfg.get("fetch") or {}).get("cooldown_fails") or 2)
    cd_minutes = int((cfg.get("fetch") or {}).get("cooldown_minutes") or 360)
    active: list[dict] = []
    for src in sources:
        left = cooldown_left(cstate, host_of(src.get("url") or ""))
        if left > 0:
            health.append((src.get("name", "?"), f"冷却中（约 {left // 60} 分钟后重试）"))
            log(f"[cooldown] 跳过 {src.get('name')}：{left // 60} 分钟后重试")
        else:
            active.append(src)
    sources = active
    fcfg = cfg.get("fetch") or {}
    FETCH_TIMEOUT["s"] = float(fcfg.get("source_timeout") or 12)
    stage_budget = float(fcfg.get("stage_budget") or 45)
    _stage("fetch", 0, len(sources))
    timed_out: list[str] = []
    pool = ThreadPoolExecutor(max_workers=int(fcfg.get("workers") or 6))
    try:
        futures = {pool.submit(fetch_one, src): src.get("name", "?") for src in sources}
        results = []
        done = 0
        try:
            for fut in as_completed(futures, timeout=stage_budget):
                results.append(fut.result())
                done += 1
                _stage("fetch", done, len(sources))
        except (FuturesTimeout, TimeoutError):
            # 整段到点：剩下的不再等（慢速吐字节的站能把单次抓取拖到超时之外）
            failed = {f for f in futures if not f.done()}
            for f in failed:
                timed_out.append(futures[f])
                f.cancel()
            done += len(failed)
            _stage("fetch", done, len(sources))
            log(f"[fetch] 整段超过 {stage_budget:.0f}s，跳过 {len(failed)} 个源")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    prof_of = {str(x.get("name")): str(x.get("profile") or DEFAULT_PROFILE)
               for x in sources}
    url_of_name = {str(x.get("name")): (x.get("url") or "") for x in sources}
    for name in timed_out:
        health.append((name, f"超时跳过（整段已等 {stage_budget:.0f}s）"))
        note_result(cstate, host_of(url_of_name.get(name, "")), ok=False,
                    fails=cd_fails, minutes=cd_minutes)
    for name, got, err in results:
        _host = host_of(url_of_name.get(name, ""))
        note_result(cstate, _host, ok=got is not None, fails=cd_fails, minutes=cd_minutes)
        if got is None:
            _left = cooldown_left(cstate, _host)
            tail = f"（{cd_fails} 次后冷却 {cd_minutes // 60} 小时）" if _left else ""
            health.append((name, f"失败：{err}{tail}"))
            log(f"[fetch] {name} 失败：{err}{tail}")
        else:
            if (cfg.get("junk_filter") or {}).get("enabled", True):
                extra = (cfg.get("junk_filter") or {}).get("patterns") or []
                kept = [i for i in got if not is_junk_title(i.get("title", ""), extra)]
                junk_n = len(got) - len(kept)
                got = kept
                if junk_n:
                    log(f"[junk] {name} 挡掉 {junk_n} 条（清单/汇总/推广体）")
                    junk_total += junk_n
            prof_id = prof_of.get(name) or DEFAULT_PROFILE
            for _it in got:
                _it["profile"] = prof_id
            items.extend(got)
            health.append((name, f"{len(got)} 条"))
    for name in skipped_sources:
        health.append((name, "补抓跳过（无历史）"))

    save_cooldown(cstate)
    if not items:
        log("没有抓到任何条目（网络或源不可用）")
        return 1

    _stage("prep", 0, 1)
    # 跨天去重：默认开，跳过过去 7 天已出现过的 URL / 标题
    skipped_old = 0
    if cfg.get("dedupe", {}).get("cross_day", True):
        if target:
            # 语义 A（默认）：只和"更早的日期"比，保住「每天 = 当天新增」的含义。
            # --all-days：和所有其它日期比（归档整体不重复，但补出来的那天会更薄）。
            sql = ("SELECT payload FROM digest WHERE day != ?" if all_days
                   else "SELECT payload FROM digest WHERE day < ?")
            sql_args: tuple = (day,)
        else:
            sql = "SELECT payload FROM digest WHERE day < ? AND day >= ?"
            sql_args = (day, (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d"))
        old_urls, old_titles = set(), set()
        try:
            conn = sqlite3.connect(DATA_DIR / "intel.db")
            for (payload,) in conn.execute(sql, sql_args):
                d = json.loads(payload)
                old_urls.add(d.get("links", [{}])[0].get("url", "") if d.get("links") else "")
                for l in d.get("links", []):
                    old_urls.add(l.get("url", ""))
                old_titles.add(norm_title(d.get("title", "")))
            conn.close()
        except (sqlite3.Error, ValueError):
            pass
        kept = []
        for item in items:
            if item["url"] in old_urls or norm_title(item["title"]) in old_titles:
                skipped_old += 1
                continue
            kept.append(item)
        items = kept
        if skipped_old:
            log(f"[dedupe] 跳过 {skipped_old} 条过去 7 天出现过的")

    # 同源标题去重
    seen, unique = set(), []
    for item in sorted(items, key=lambda x: -x["ts"]):
        key = norm_title(item["title"])
        if key and key not in seen:
            seen.add(key)
            unique.append(item)

    groups = cluster(unique)
    # 同稿标记（通讯社复制稿）：标在组员上，渲染显示、评分按"独立来源数"算
    wire_n = 0
    for g in groups:
        for j in wire_dupes(g):
            g[j]["wire"] = True
            wire_n += 1
    if wire_n:
        log(f"[wire] {wire_n} 条判为同稿（换招牌的转载，不计入多源佐证）")
    now = as_of          # 补抓时"现在"= 目标日 23:59，否则等于真实当前时间
    scored = []
    for group in groups:
        _n_indep = indep_size(group)
        best = max(score_item(i, _n_indep, keywords, now) for i in group)
        scored.append((best, group))
    scored.sort(key=lambda x: -x[0])
    groups = pick_groups(scored, sources, cfg)
    _stage("prep", 1, 1)

    kw_alerts = sorted({k for g in groups for i in g for k in keyword_hits(i, keywords)})

    judge_note = "跳过"
    if not getattr(args, "no_judge", False) and not model_ready_hint(cfg):
        judge_note = "已跳过（没有可用的模型）"
        log("[judge] 没有可用模型，跳过判读")
    elif not getattr(args, "no_judge", False):
        groups, judge_note = judge_clusters(groups, cfg)
        if groups:
            # 丢掉后重新按分排（判别奖励已计入）
            pass

    if args.no_translate:
        tr_map, tr_note = {}, "已跳过（--no-translate）"
    elif not model_ready_hint(cfg):
        # 没有可用模型时逐条去试只会白等（实测首启 80 组要磨 45 秒，全是失败请求）。
        # 直接跳过，原文照常展示；界面顶部有横幅提示去配模型。
        tr_map, tr_note = {}, "已跳过（没有可用的模型）"
        log("[translate] 没有可用模型，跳过翻译")
    else:
        tr_map, tr_note = maybe_translate(groups, cfg)
    cfg["_translated"] = tr_map
    fig_warn_n = fig_check_groups(groups, tr_map)
    if fig_warn_n:
        log(f"[fig] {fig_warn_n} 条摘要里的数字在原文里找不到（已标记，未删）")

    _stage("render", 0, 1)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    html_path = OUT_DIR / f"{day}.html"
    md_path = OUT_DIR / f"{day}.md"
    html_path.write_text(render_html(day, groups, cfg, tr_note, health, kw_alerts), encoding="utf-8")
    md_path.write_text(render_md(day, groups, cfg, tr_note, health, kw_alerts), encoding="utf-8")
    try:
        (OUT_DIR / "feed.xml").write_text(render_feed(day, groups, cfg, tr_map), encoding="utf-8")
        (OUT_DIR / f"{day}.xml").write_text(render_feed(day, groups, cfg, tr_map), encoding="utf-8")
    except OSError as exc:
        log(f"[feed] 写失败（不影响本轮）：{type(exc).__name__}")
    save_db([i for g in groups for i in g])
    save_digest(day, groups, tr_map, keywords, replace=not category)
    if target:
        # 补一个已经归档的日子，补完你得能看见——顺手取消归档（表可能还没建，容错）
        try:
            conn = sqlite3.connect(DATA_DIR / "intel.db")
            try:
                conn.execute("DELETE FROM archive WHERE day=?", (day,))
                conn.execute("CREATE TABLE IF NOT EXISTS archive_exempt(day TEXT PRIMARY KEY, at TEXT)")
                conn.execute("INSERT OR IGNORE INTO archive_exempt(day,at) VALUES(?,?)",
                             (day, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    _stage("render", 1, 1)
    # 本地端点本轮没起来时，把这件事写进 last_run，别只在日志里刷屏
    tr_base = (cfg.get("translate") or {}).get("base_url", "")
    if tr_base and local_down(tr_base):
        flag = "；本地模型未启动，本轮全走云端"
        tr_note += flag
        judge_note += flag

    try:
        if target:
            write_backfill_note(day, groups, tr_note, health, keywords, judge_note,
                                skipped_old=skipped_old, skipped_sources=skipped_sources)
        else:
            write_last_run(day, groups, tr_note, health, keywords, judge_note,
                           skipped_old=skipped_old, category=category,
        junk_dropped=junk_total, fig_warn=fig_warn_n, wire_dropped=wire_n)
    except OSError as exc:
        # 简报与 digest 都已经写好了，这里失败只是"状态文件没更新"，不该报抓取失败
        log(f"[run] 写状态文件失败（数据已保存）：{type(exc).__name__}: {exc}")

    print(f"已生成：{html_path}")
    print(f"已生成：{md_path}")
    print(f"条目：{sum(len(g) for g in groups)} 条 / {len(groups)} 组；翻译：{tr_note}")
    return 0


def selftest() -> int:
    """离线自检：解析、聚类、打分、渲染、翻译 JSON 解析、**版本号与 CHANGELOG 对齐**。"""
    # 测试文件的出口必须在末尾——这条已经踩了三次：
    # 追加的用例落在 raise SystemExit 之后 → "ALL PASS" 是假的，新用例从没跑过。
    _t = ROOT / "tests"
    if _t.is_dir():
        for _f in sorted(_t.glob("test_*.py")):
            _ls = _f.read_text(encoding="utf-8").splitlines()
            _exits = [i for i, ln in enumerate(_ls)
                      if ln.strip() == "main()" or ln.strip().startswith("raise SystemExit")]
            assert len(_exits) <= 1, f"{_f.name} 有多个出口，追加的用例会跑不到"
            if _exits:
                assert _exits[0] >= len(_ls) - 3, f"{_f.name} 的出口不在末尾（第 {_exits[0]+1} 行）"
            if any(ln.strip() == "main()" for ln in _ls):
                assert any(ln.startswith("def main(") for ln in _ls), f"{_f.name} 调了 main() 却没定义"

    # 发版忘写 CHANGELOG 已经犯过三次，交给自检挡
    try:
        ver = (ROOT / "version.py").read_text(encoding="utf-8")
        ver = re.search(r'VERSION\s*=\s*"([^"]+)"', ver).group(1)
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        assert f"## {ver}" in changelog, f"CHANGELOG.md 里没有 ## {ver} 这一节"
    except AssertionError:
        raise
    except (OSError, AttributeError) as exc:
        log(f"[selftest] 跳过版本/CHANGELOG 检查：{type(exc).__name__}")
    src = {"name": "测试源", "tier": 1, "lang": "zh"}
    items = [
        make_item(src, "OpenAI 发布新模型", "https://a.example/1", "摘要一", "2026-11-10T08:00:00Z"),
        make_item(src, "OpenAI 发布新模型（转载）", "https://b.example/1", "摘要二", "2026-11-10T09:00:00Z"),
        make_item(src, "另一条无关新闻", "https://c.example/2", "摘要三", "2026-11-10T07:00:00Z"),
    ]
    groups = cluster(items)
    assert len(groups) == 2, f"聚类应得 2 组，实得 {len(groups)}"
    s = score_item(items[0], 2, ["模型"], items[0]["ts"])
    assert s > 0
    html_text = render_html("2026-11-10", groups, {"_translated": {}}, "自检", [("测试源", "3 条")], ["模型"])
    assert "情报台" in html_text and "OpenAI" in html_text
    fake = json.loads('{"items":[{"i":0,"t":"译名","s":"译摘要"}]}')
    assert fake["items"][0]["t"] == "译名"
    # 判/译改成按 i 对账之后，解析层这几条是硬约束（以前只验了 json.loads 字面量）
    rows = parse_rows('{"i":1,"why":"b"}\n{"i":0,"why":"a"}\n')
    assert [r["i"] for r in rows] == [1, 0], "JSONL 顺序不该被改写"
    assert len(parse_rows('{"items":[{"i":0},{"i":1}]}')) == 2, "items 包裹要拆开"
    assert len(parse_rows('废话\n{"i":0}\n坏行\n{"i":1}')) == 2, "坏行只丢一行"
    assert batch_size(0, 6, 78) == 78 and batch_size(None, 6, 78) == 6
    print("[selftest] 聚类 / 打分 / 渲染 / 翻译解析 / 行对账 全部通过")
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=int, default=0)
    parser.add_argument("--no-translate", action="store_true")
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument("--category", default="")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--backfill", default="", metavar="YYYY-MM-DD",
                        help="补抓某一天（只补出那天的一整天；RSS/GitHub/搜索没有历史，会缺）")
    parser.add_argument("--all-days", action="store_true",
                        help="补抓时和所有其它日期查重（默认只和更早的比）")
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    return run_locked(args)


if __name__ == "__main__":
    raise SystemExit(main())
