"""摸一眼这台机器跑得动多大的本地模型（纯标准库，无 subprocess）。

三个数决定档位：
- 显存：读注册表 `HardwareInformation.qwMemorySize`（64 位，比 WMI 的 AdapterRAM 准，
  后者是 32 位、4GB 以上会显示成 4GB）
- 内存：GlobalMemoryStatusEx
- 核数：os.cpu_count()

核显/无独显的机器：VRAM 读出来是 0 或很小 → 直接判「不建议本地」，走云端。
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
import winreg

_HW = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
# 这些是虚拟显示器（远程桌面/串流软件装的），不是真显卡
_FAKE = re.compile(r"virtual|parsec|gameviewer|basic display|remote|idd", re.I)


class _MEMSTAT(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def ram_gb() -> float:
    try:
        m = _MEMSTAT()
        m.dwLength = ctypes.sizeof(_MEMSTAT)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return round(m.ullTotalPhys / 1e9, 1)
    except (AttributeError, OSError):
        pass
    return 0.0


def gpus() -> list[dict]:
    """[{name, vram_gb}]，虚拟显示器与 0 显存的会被过滤掉。"""
    out: list[dict] = []
    if os.name != "nt":
        return out
    for i in range(12):
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{_HW}\\{i:04d}")
        except OSError:
            continue
        try:
            name = str(winreg.QueryValueEx(key, "DriverDesc")[0])
        except OSError:
            continue
        vram = 0
        for field in ("HardwareInformation.qwMemorySize",
                      "HardwareInformation.MemorySize"):
            try:
                raw = winreg.QueryValueEx(key, field)[0]
                vram = int.from_bytes(raw, "little") if isinstance(raw, bytes) else int(raw)
                break
            except OSError:
                continue
        if vram <= 0 or _FAKE.search(name):
            continue
        out.append({"name": name, "vram_gb": round(vram / 1e9, 1)})
    out.sort(key=lambda g: -g["vram_gb"])
    return out


def probe() -> dict:
    """返回 {cpu, ram_gb, gpus, best_vram, tier, tier_label, recommend, note}。"""
    cores = os.cpu_count() or 0
    mem = ram_gb()
    gs = gpus()
    vram = gs[0]["vram_gb"] if gs else 0.0
    gpu_name = gs[0]["name"] if gs else "（没检测到独立显卡）"

    # 档位：先看显存，再退到内存（内存够也能纯 CPU 跑，只是慢）
    if vram >= 8 and mem >= 16:
        tier, label, rec = 3, "够用", "qwen3-8b-q4"
        note = "显存和内存都够，8B 可以整块放进显卡"
    elif vram >= 4 or mem >= 16:
        tier, label, rec = 2, "偏紧", "qwen3-4b-q4"
        note = ("显存 4–8GB：8B 会有一部分跑 CPU，慢但能用；建议 4B"
                if vram < 8 else "没有独显，但内存够 16GB：纯 CPU 跑 4B 还行，8B 会很慢")
    elif mem >= 8:
        tier, label, rec = 1, "吃力", ""
        note = "没独显、内存也不宽裕：本地模型会很慢，建议直接用云端（一天几分钱）"
    else:
        tier, label, rec = 0, "不适合", ""
        note = "内存不足 8GB：跑本地模型会拖垮整机，建议直接用云端"

    return {
        "cpu": cores, "ram_gb": mem,
        "gpus": gs, "best_vram": vram, "gpu_name": gpu_name,
        "tier": tier, "tier_label": label, "recommend": rec, "note": note,
    }


def fit(entry: str, cfg: dict) -> tuple[str, str]:
    """某个下载项在这台机器上「合不合适」。返回 (ok|tight|bad, 一句原因)。"""
    p = probe()
    vram, mem = p["best_vram"], p["ram_gb"]
    need = {
        "qwen3-8b-q4": (8.0, 16.0, "8B Q4 需要 8GB 以上显存"),
        "qwen3-4b-q4": (4.0, 8.0, "4B Q4 需要 4GB 显存或 8GB 内存"),
        "llama-cpp": (0.0, 4.0, ""),
        "llama-cpp-cuda": (0.1, 4.0, "CUDA 版需要 NVIDIA 显卡"),
        "tts-engine": (0.0, 4.0, ""),
        "tts-voice-zh": (0.0, 4.0, ""),
    }.get(entry)
    if not need:
        return "ok", ""
    need_v, need_m, why = need
    if entry == "llama-cpp-cuda":
        name = (p.get("gpu_name") or "").lower()
        if not p.get("gpus"):
            return "bad", "这台没有独立显卡，CUDA 版装了也用不上（用 CPU 版）"
        if not any(k in name for k in ("nvidia", "geforce", "rtx", "gtx", "quadro", "tesla")):
            return "bad", f"检测到的显卡是 {p.get('gpu_name')}，不是 NVIDIA，CUDA 版用不了"
        return "ok", ""
    if need_v == 0:
        return "ok", ""
    if vram >= need_v and mem >= need_m:
        return "ok", ""
    if vram >= need_v * 0.5 or mem >= need_m:
        return "tight", why + "（会有一部分跑 CPU，慢）"
    return "bad", why + "（你这台跑不动，建议走云端）"
