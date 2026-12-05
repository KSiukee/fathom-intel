"""一键下载本地模型（纯标准库、带断点续传、进度可轮询）。

三个可下载项：
  llama-cpp     llama.cpp 的 Windows 可执行包（约 26MB，CPU 版）——解开就能用
  qwen3-8b-q4   Qwen3-8B Q4_K_M（约 5.0GB）——给本地翻译/判别用
（语音不上本地：TTS 走云端 MOSS API，本地模型没有推理环境可用，已从下载项移除）

设计约束：
- 不引第三方包（项目铁律：纯标准库）
- 断点续传：写 `<目标>.part`，下次带 Range 续
- 只允许一个下载在跑（同一时刻一个线程），状态放全局给界面轮询
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import tarfile
import zipfile
from pathlib import Path

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
MODELS = ROOT / "models"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Fathom-downloader/1.0"

# NOTE: MOSS TTS Nano 只有模型文件，本程序没有内置推理环境（要 torch / onnxruntime）。
# 下载它只是"把东西准备好"，点开听还是走云端 MOSS 或系统 TTS。界面上写清楚了。
REGISTRY = {
    "llama-cpp": {
        "label": "llama.cpp（CPU 版，约 26MB）",
        "note": "没有 CUDA 后端，-ngl 无效，只能用内存跑（慢）",
        "approx": 27_000_000,
    },
    "llama-cpp-cuda": {
        "label": "llama.cpp（CUDA 版，约 376MB）",
        "note": "能把模型放进显存跑（要 NVIDIA 显卡，CUDA 12.4 运行库已内含）",
        "approx": 375_600_000,
    },
    "tts-engine": {
        "label": "离线 TTS 引擎 sherpa-onnx（约 23MB）",
        "note": "自带 onnxruntime 的单文件 exe，不用装 Python/PyTorch",
        "approx": 23_000_000,
    },
    "tts-voice-zh": {
        "label": "中文声线（fanchen-C，约 138MB）",
        "note": "VITS 中文女声；和上面的引擎配套，下载完就能离线朗读",
        "approx": 138_000_000,
    },
    "qwen3-8b-q4": {
        "label": "Qwen3-8B Q4_K_M（约 5.0GB）",
        "note": "本地翻译/判别用；需要 8GB 以上显存，否则一部分会跑 CPU",
        "approx": 5_030_000_000,
    },
    "qwen3-4b-q4": {
        "label": "Qwen3-4B Q4_K_M（约 2.5GB）",
        "note": "中低配用：4GB 显存或 16GB 内存就能跑，质量比 8B 差一些",
        "approx": 2_500_000_000,
    },
}

STATE = {
    "id": "", "state": "idle", "label": "", "file": "", "msg": "",
    "done": 0, "total": 0, "speed": 0.0, "started": 0.0, "finished": 0.0,
    "index": 0, "count": 0,
}
_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None


# ------------------------------------------------------------------ 状态

def status() -> dict:
    with _LOCK:
        s = dict(STATE)
    if s["state"] == "running" and s["started"]:
        s["elapsed"] = int(time.time() - s["started"])
    else:
        s["elapsed"] = 0
    try:
        import sysinfo
        hw = sysinfo.probe()
    except Exception:  # noqa: BLE001
        hw = {}
    s["system"] = hw
    reg = {}
    for k, v in REGISTRY.items():
        item = {"label": v["label"], "note": v["note"], "approx": v["approx"]}
        try:
            import sysinfo
            item["fit"], item["fit_why"] = sysinfo.fit(k, {})
        except Exception:  # noqa: BLE001
            item["fit"], item["fit_why"] = "ok", ""
        reg[k] = item
    s["registry"] = reg
    s["installed"] = installed()
    return s


def _set(**kw) -> None:
    with _LOCK:
        STATE.update(kw)


def installed() -> dict:
    """看本地已经有什么：llama-server 可执行、gguf、语音模型目录。"""
    out = {"exe": "", "model": "", "tts": ""}
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        lm = cfg.get("local_model") or {}
        if lm.get("exe") and Path(lm["exe"]).exists():
            out["exe"] = str(lm["exe"])
        if lm.get("model") and Path(lm["model"]).exists():
            out["model"] = str(lm["model"])
    except (OSError, ValueError):
        pass
    tts_dir = MODELS / "moss-tts-nano"
    if tts_dir.is_dir():
        has = any(tts_dir.rglob("*.bin")) or any(tts_dir.rglob("*.safetensors"))
        if has:
            out["tts"] = str(tts_dir)
    return out


# ------------------------------------------------------------------ 解析下载源

def _get_json(url: str, timeout: float = 30) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/vnd.github+json, application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def resolve_llama(variant: str = "cpu") -> tuple[str, int]:
    """取**最新**的 llama.cpp Windows 包（不写死版本号，免得腐烂）。

    variant: "cpu" 或 "cuda-12.4"。CPU 版没有 CUDA 后端，-ngl 会被忽略；
    要进显存必须下 CUDA 版（运行库已内含，不用另外装 CUDA Toolkit）。
    """
    pat = (r"llama-.*-bin-win-cpu-x64\.zip" if variant == "cpu"
           else r"llama-.*-bin-win-cuda-12\.4-x64\.zip")
    rows = _get_json("https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=8")
    for rel in rows if isinstance(rows, list) else []:
        for a in rel.get("assets") or []:
            n = a.get("name") or ""
            if re.fullmatch(pat, n):
                return a["browser_download_url"], int(a.get("size") or 0)
    raise RuntimeError(f"没找到 llama.cpp 的 Windows {variant} 包（可能改了命名）")


def resolve_mscope(repo: str, root: str = "") -> list[tuple[str, str, int]]:
    """列出魔搭仓库里的文件 → [(下载直链, 相对路径, 大小)]。"""
    url = (f"https://modelscope.cn/api/v1/models/{repo}/repo/files"
           f"?Revision=master&Root={urllib.parse.quote(root)}")
    data = _get_json(url)
    out = []
    for f in (data.get("Data") or {}).get("Files") or []:
        if f.get("Type") != "blob":
            continue
        path = f.get("Path") or ""
        if not path:
            continue
        link = f"https://modelscope.cn/models/{repo}/resolve/master/{urllib.parse.quote(path)}"
        out.append((link, path, int(f.get("Size") or 0)))
    return out


def resolve(entry: str) -> list[tuple[str, str, int]]:
    """把条目解析成具体的下载列表：[(url, 落到 models/ 下的相对路径, 大小)]。"""
    if entry == "llama-cpp":
        url, size = resolve_llama("cpu")
        return [(url, "llama/cpu.zip", size)]
    if entry == "llama-cpp-cuda":
        url, size = resolve_llama("cuda-12.4")
        return [(url, "llama/cuda.zip", size)]
    if entry == "tts-engine":
        # 注意：release 里那个 `sherpa-onnx-non-streaming-tts-x64-*.exe` 是**演示包**，
        # 跑起来没有任何输出（实测 --help 都挂住）。真正的 CLI 在 tar.bz2 里。
        rows = _get_json("https://api.github.com/repos/k2-fsa/sherpa-onnx/releases?per_page=6")
        for rel in rows if isinstance(rows, list) else []:
            for a in rel.get("assets") or []:
                n = a.get("name") or ""
                if re.fullmatch(r"sherpa-onnx-v[\d.]+-win-x64-shared-MT-Release\.tar\.bz2", n):
                    return [(a["browser_download_url"], "sherpa-tts/engine.tar.bz2",
                             int(a.get("size") or 0))]
        raise RuntimeError("没找到 sherpa-onnx 的 Windows CLI 压缩包")

    if entry == "tts-voice-zh":
        # HF 在国内慢/不稳，走 hf-mirror（实测可用）
        repo = "csukuangfj/vits-zh-hf-fanchen-C"
        # 仓库里的 onnx 叫 vits-zh-hf-fanchen-C.onnx，落盘统一改名 model.onnx
        want = {"vits-zh-hf-fanchen-C.onnx": "model.onnx",
                "lexicon.txt": "lexicon.txt", "tokens.txt": "tokens.txt"}
        files = _get_json(f"https://huggingface.co/api/models/{repo}?blobs=true")
        sizes = {x.get("rfilename"): int(x.get("size") or 0) for x in (files.get("siblings") or [])}
        out = []
        for src, dest in want.items():
            if src not in sizes:
                raise RuntimeError(f"{repo} 里没有 {src}")
            out.append((f"https://hf-mirror.com/{repo}/resolve/main/{src}",
                        f"sherpa-tts/vits-zh-fanchen-C/{dest}", sizes[src]))
        # jieba 词典目录：一次下全（分词的准确度靠它）
        for x in (files.get("siblings") or []):
            nm = x.get("rfilename") or ""
            if nm.startswith("dict/") and int(x.get("size") or 0) > 0:
                out.append((f"https://hf-mirror.com/{repo}/resolve/main/{nm}",
                            f"sherpa-tts/vits-zh-fanchen-C/{nm}", int(x.get("size") or 0)))
        return out

    if entry == "qwen3-8b-q4":
        return [("https://modelscope.cn/models/Qwen/Qwen3-8B-GGUF/resolve/master/"
                 "Qwen3-8B-Q4_K_M.gguf", "qwen3-8b-q4.gguf", 5_030_000_000)]
    if entry == "qwen3-4b-q4":
        return [("https://modelscope.cn/models/Qwen/Qwen3-4B-GGUF/resolve/master/"
                 "Qwen3-4B-Q4_K_M.gguf", "qwen3-4b-q4.gguf", 2_500_000_000)]
    raise ValueError(f"未知的下载项：{entry}")


# ------------------------------------------------------------------ 下载

def _fetch(url: str, dest: Path, size_hint: int = 0) -> None:
    """带断点续传的单文件下载；进度写进 STATE。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if have:
        req.add_header("Range", f"bytes={have}-")
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as exc:
        if exc.code == 416:                      # 已经下完
            part.replace(dest)
            return
        raise
    with resp:
        total = size_hint or (int(resp.headers.get("Content-Length") or 0) + have)
        t0, n0 = time.time(), have
        mode = "ab" if have else "wb"
        with part.open(mode) as fh:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
                have += len(chunk)
                dt = max(0.001, time.time() - t0)
                _set(done=have, total=total or have,
                     speed=round((have - n0) / dt, 0))
    part.replace(dest)


def _after(entry: str) -> str:
    if entry == "tts-engine":
        box = MODELS / "sherpa-tts"
        tar = box / "engine.tar.bz2"
        if tar.exists():
            with tarfile.open(tar, "r:bz2") as tf:
                tf.extractall(box)
            tar.unlink(missing_ok=True)
        exe = ""
        for pth in box.rglob("sherpa-onnx-offline-tts.exe"):
            exe = str(pth)
            break
        return (f"离线 TTS 引擎就位：{Path(exe).parent}" if exe
                else "解开了但没找到 sherpa-onnx-offline-tts.exe")
    if entry == "tts-voice-zh":
        import localtts
        ok, why = localtts.available()
        return "中文声线就位" + ("" if ok else f"（还差：{why}）")
    """下载完的收尾：解包、写配置。返回一句人话。"""
    if entry in ("llama-cpp", "llama-cpp-cuda"):
        zp = MODELS / "llama" / ("cuda.zip" if entry == "llama-cpp-cuda" else "cpu.zip")
        out_dir = MODELS / "llama" / ("cuda" if entry == "llama-cpp-cuda" else "cpu")
        with zipfile.ZipFile(zp) as zf:
            zf.extractall(out_dir)
        exe = ""
        for p in out_dir.rglob("llama-server.exe"):
            exe = str(p)
            break
        zp.unlink(missing_ok=True)
        if not exe:
            return "解开了但没找到 llama-server.exe"
        wrote = _write_cfg_key("local_model", "exe", exe)
        return (f"llama.cpp 已就位：{Path(exe).parent}"
                + ("（已写进配置）" if wrote else "（保留你原来的配置，没覆盖）"))
    if entry in ("qwen3-8b-q4", "qwen3-4b-q4"):
        gguf = MODELS / f"{entry}.gguf"
        if not gguf.exists():
            return "模型文件没落地"
        wrote = _write_cfg_key("local_model", "model", str(gguf))
        return ("模型已就位" + ("（已写进配置）" if wrote else "（保留你原来的模型，没覆盖）")
                + "；首次抓取会自动拉起")
    return "完成"


def _write_cfg_key(section: str, key: str, value: str) -> bool:
    """写配置，但**不覆盖已经在用且存在的路径**（别把用户能跑的环境换成新下载的）。

    返回 True = 真的写了；False = 保留原值。
    """
    path = ROOT / "config.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    sec = cfg.setdefault(section, {})
    old = str(sec.get(key) or "")
    if old and Path(old).exists():
        return False
    sec[key] = value
    try:
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except OSError:
        return False


def start(entry: str) -> dict:
    """开一个后台下载线程。已经在跑就拒绝。"""
    global _THREAD
    if entry not in REGISTRY:
        return {"ok": False, "error": f"未知的下载项：{entry}"}
    with _LOCK:
        if STATE["state"] == "running":
            return {"ok": False, "error": f"正在下载「{STATE['label']}」，等它完成"}
        STATE.update(id=entry, state="running", label=REGISTRY[entry]["label"],
                     file="", done=0, total=REGISTRY[entry]["approx"], speed=0.0,
                     started=time.time(), finished=0.0, index=0, count=0,
                     msg="正在解析下载地址…")

    def run() -> None:
        try:
            files = resolve(entry)
            _set(count=len(files), msg=f"共 {len(files)} 个文件")
            done_bytes = 0
            for i, (url, rel, size) in enumerate(files, 1):
                dest = MODELS / rel
                _set(index=i, file=rel,
                     msg=f"[{i}/{len(files)}] {rel}",
                     done=done_bytes, total=sum(f[2] for f in files) or 0)
                _fetch(url, dest, size)
                done_bytes += dest.stat().st_size if dest.exists() else size
            msg = _after(entry)
            _set(state="done", finished=time.time(), msg=msg,
                 done=max(done_bytes, STATE["total"]), total=max(done_bytes, STATE["total"]))
        except Exception as exc:  # noqa: BLE001
            _set(state="error", finished=time.time(),
                 msg=f"{type(exc).__name__}：{str(exc)[:160]}")

    _THREAD = threading.Thread(target=run, daemon=True)
    _THREAD.start()
    return {"ok": True, "id": entry}


def reset() -> None:
    """把状态清成 idle（下载失败后让用户能重来）。"""
    with _LOCK:
        if STATE["state"] != "running":
            STATE.update(id="", state="idle", label="", file="", msg="",
                         done=0, total=0, speed=0.0, started=0.0, finished=0.0,
                         index=0, count=0)
