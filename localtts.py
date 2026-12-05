"""离线语音合成：调 sherpa-onnx 的 TTS 命令行（自带 onnxruntime，不需要 Python/PyTorch）。

两个坑，都在这里处理掉：

1. **不认中文路径**：`D:\\...\\情报台\\...` 传进去会变成 `�鱨̨`，然后报 "does not exist"。
   它只对**文字**做 GBK→UTF8 转换，对**文件路径**不做。
   → 所以引擎和模型要摆到纯 ASCII 路径跑；本程序自动把它们「摆渡」到 %TEMP%\\fathom-tts
   （一次性拷贝，约 0.1 秒；源文件变了才重拷）。

2. release 里那个 `sherpa-onnx-non-streaming-tts-x64-*.exe` 是**演示包**（跑了没输出、会挂住），
   真正的 CLI 在 `...-win-x64-shared-MT-Release.tar.bz2` 的 bin/ 里。

实测（本机 CPU）：3.2 秒音频耗时 1.7 秒，RTF 0.535。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
MODELS = ROOT / "models"
_TTS_DIR = MODELS / "sherpa-tts"
VOICE_DIR = _TTS_DIR / "vits-zh-fanchen-C"
VOICE_FILES = ("model.onnx", "lexicon.txt", "tokens.txt")

# 摆渡目录：必须纯 ASCII，否则 exe 打不开模型
STAGE = Path(os.environ.get("TEMP") or ".") / "fathom-tts"
_MARK = STAGE / ".staged.json"


def _is_ascii(p: Path) -> bool:
    try:
        str(p).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def engine_in(src: Path) -> Path | None:
    """在解包目录里找真正的 CLI（排除根目录那个演示包）。"""
    if not src.is_dir():
        return None
    for p in src.rglob("sherpa-onnx-offline-tts.exe"):
        if p.parent.name.lower() == "bin":
            return p
    # 兜底：不在 bin/ 里就用第一个（但把演示包排除掉：它没有同名 dll 做伴）
    for p in src.rglob("sherpa-onnx-offline-tts.exe"):
        if (p.parent / "sherpa-onnx.dll").exists() or (p.parent / "onnxruntime.dll").exists():
            return p
    return None


def _stamp() -> dict:
    """给「引擎 + 声线」做个指纹，源变了一致性检查才重拷。"""
    out = {}
    for p in [engine_in(_TTS_DIR)] + [VOICE_DIR / f for f in VOICE_FILES]:
        if p and Path(p).exists():
            st = Path(p).stat()
            out[str(p.name)] = [st.st_size, int(st.st_mtime)]
    return out


def stage() -> Path | None:
    """确保 ASCII 侧有可跑的引擎 + 声线，返回 {TEMP}/fathom-tts。"""
    eng = engine_in(_TTS_DIR)
    if not eng or any(not (VOICE_DIR / f).exists() for f in VOICE_FILES):
        return None
    stamp = _stamp()
    try:
        if _MARK.exists() and json.loads(_MARK.read_text(encoding="utf-8")) == stamp:
            if (STAGE / "bin" / "sherpa-onnx-offline-tts.exe").exists():
                return STAGE
    except (OSError, ValueError):
        pass
    # 整包重摆（引擎目录带着 dll，声线目录带着词典）
    if STAGE.exists():
        shutil.rmtree(STAGE, ignore_errors=True)
    (STAGE / "bin").mkdir(parents=True, exist_ok=True)
    for f in eng.parent.iterdir():          # bin/ 下的 exe + 一堆 dll
        if f.is_file():
            shutil.copy2(f, STAGE / "bin" / f.name)
    voice_dst = STAGE / "voice"
    (voice_dst / "dict").mkdir(parents=True, exist_ok=True)
    for f in VOICE_FILES:
        shutil.copy2(VOICE_DIR / f, voice_dst / f)
    src_dict = VOICE_DIR / "dict"
    if src_dict.is_dir():
        for f in src_dict.rglob("*"):
            if f.is_file():
                rel = f.relative_to(src_dict)
                (voice_dst / "dict" / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, voice_dst / "dict" / rel)
    try:
        _MARK.write_text(json.dumps(stamp), encoding="utf-8")
    except OSError:
        pass
    return STAGE


def available(cfg: dict | None = None) -> tuple[bool, str]:
    """能不能离线合成。返回 (能不能, 原因)。"""
    if cfg is None:
        try:
            cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
    if not (cfg.get("moss") or {}).get("offline"):
        return False, "离线语音未开启（设置 → 语音播报）"
    if not engine_in(_TTS_DIR):
        return False, "缺 TTS 引擎（设置 → 本地推理 → 下载）"
    miss = [f for f in VOICE_FILES if not (VOICE_DIR / f).exists()]
    if miss:
        return False, "缺声线文件：" + "、".join(miss)
    return True, ""


def synth(cfg: dict | None, text: str, out_wav: Path, timeout: float = 180.0) -> Path:
    """把 text 合成到 out_wav。失败抛 RuntimeError。"""
    ok, why = available(cfg)
    if not ok:
        raise RuntimeError(why)
    text = (text or "").strip()
    if not text:
        raise RuntimeError("没有要念的文字")
    base = stage() if not _is_ascii(ROOT) else _TTS_DIR
    if not base:
        raise RuntimeError("引擎或声线还没下载完")
    exe = (base / "bin" / "sherpa-onnx-offline-tts.exe")
    voice = (base / "voice") if base != _TTS_DIR else VOICE_DIR
    if not exe.exists():
        exe = engine_in(base) or exe
    out_wav = Path(out_wav).resolve()
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    # 输出路径也不能含中文（同样会被写坏）→ 先写 ASCII 暂存，再由 Python 挪回去
    if _is_ascii(out_wav):
        run_dir, target = out_wav.parent, out_wav
    else:
        run_dir = (base if _is_ascii(base) else STAGE) / "out"
        run_dir.mkdir(parents=True, exist_ok=True)
        target = run_dir / out_wav.name
    if target.exists():
        try:
            target.unlink()
        except OSError:
            pass
    threads = str(max(1, min(8, (os.cpu_count() or 4) // 2)))
    args = [
        str(exe),
        f"--vits-model={voice / 'model.onnx'}",
        f"--vits-lexicon={voice / 'lexicon.txt'}",
        f"--vits-tokens={voice / 'tokens.txt'}",
        f"--num-threads={threads}",
        f"--output-filename={target}",
        text,
    ]
    if (voice / "dict").is_dir():
        args.insert(4, f"--vits-dict-dir={voice / 'dict'}")
    flags = 0x08000000 if sys.platform == "win32" else 0   # CREATE_NO_WINDOW
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout,
                              creationflags=flags)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"{type(exc).__name__}：合成失败") from exc
    if not target.exists() or target.stat().st_size < 1000:
        err = (proc.stderr or b"").decode("utf-8", "replace")[-300:]
        raise RuntimeError(f"没产出音频（exit={proc.returncode}）{err}")
    if target != out_wav:
        shutil.move(str(target), str(out_wav))
    return out_wav
