#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""语音播报：把条目 / 当日简报交给 MOSS TTS 合成 mp3，落 data/audio 缓存。

可选功能（可选性由调用方保证）：**没配 MOSS key 时所有调用返回 {ok:False,error:...}，
不抛异常、不影响抓取与阅读主流程。**

缓存策略：`<name>.mp3` + `<name>.json`（记稿件哈希 / 音色 / 模型）。
三者任一变了才重新合成——同一份稿子只花一次钱。
"""
from __future__ import annotations

import hashlib
import re
import json
import threading
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
DATA = ROOT / "data"
AUDIO_DIR = DATA / "audio"

DEFAULT_BASE = "https://api.mosi.cn"
DEFAULT_MODEL = "moss-tts-1.5-flash"
MAX_CHARS = 1200          # 单次合成的硬上限（文档没写接口上限，自己先兜住）
SUMMARY_CHARS = 120       # 播报稿里每条摘要保留多少字

UA = "Fathom/tts"


def _log(msg: str) -> None:
    print(msg, flush=True)


def api_key(cfg: dict) -> str:
    """MOSS key：环境变量优先，其次 config.moss.api_key。"""
    import os
    moss = cfg.get("moss") or {}
    return (os.environ.get("MOSS_API_KEY") or moss.get("api_key") or "").strip()


def _moss(cfg: dict) -> dict:
    m = dict(cfg.get("moss") or {})
    m.setdefault("base_url", DEFAULT_BASE)
    m.setdefault("model", DEFAULT_MODEL)
    m.setdefault("voice_id", "")
    return m


def _request(url: str, key: str, body: dict | None = None, timeout: float = 120) -> tuple[bytes, str]:
    """返回 (body_bytes, content_type)。失败抛 RuntimeError。"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": "Bearer " + key, "User-Agent": UA}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(), (resp.headers.get("Content-Type") or "")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"{type(exc).__name__}: {exc}") from None


def voices(cfg: dict) -> dict:
    """列音色，供设置页下拉。"""
    key = api_key(cfg)
    if not key:
        return {"ok": False, "error": "没有配置 MOSS API key", "voices": []}
    base = _moss(cfg)["base_url"].rstrip("/")
    try:
        raw, _ = _request(f"{base}/v1/audio/voices?limit=50", key, timeout=30)
        data = json.loads(raw.decode("utf-8", "replace"))
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc), "voices": []}
    except ValueError:
        return {"ok": False, "error": "音色列表不是 JSON", "voices": []}
    out = []
    for v in data.get("data") or []:
        if not isinstance(v, dict) or not v.get("id"):
            continue
        out.append({"id": v["id"], "name": v.get("name") or v["id"],
                    "language": v.get("language") or "",
                    "gender": v.get("gender") or ""})
    return {"ok": True, "voices": out, "error": ""}


# ---------------------------------------------------------------- 稿件

def _clean(text: str) -> str:
    """去掉链接/多余空白/HTML 残留，念出来才不像在读源码。"""
    import re
    s = re.sub(r"https?://\S+", "", text or "")
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("&amp;", "&").replace("&nbsp;", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def script_for_item(item: dict) -> str:
    """单条：来源 → 标题 → 摘要 → 一句判读。"""
    title = _clean(item.get("title_zh") or item.get("title") or "")
    summary = _clean(item.get("summary_zh") or item.get("summary") or "")
    why = _clean(item.get("why") or "")
    source = _clean(item.get("source") or "")
    parts = []
    if source:
        parts.append(f"来自{source}。")
    if title:
        parts.append(title.rstrip("。！？!?") + "。")
    if summary:
        parts.append(summary[:400])
    if why:
        parts.append(f"一句话：{why}。")
    return "".join(parts).strip()


def script_for_brief(brief: dict) -> str:
    """深挖简报：结论 → 关键事实（最多 4 条）→ 为什么重要 → 还不确定。

    只念文字字段，不念来源链接（念 URL 没人听得懂）。
    """
    if not isinstance(brief, dict) or brief.get("error"):
        return ""
    parts = []
    title = _clean(brief.get("title") or brief.get("orig_title") or "")
    if title:
        parts.append(f"这一条：{title.rstrip('。！？!?')}。")
    summary = _clean(brief.get("summary") or "")
    if summary:
        parts.append(summary[:600])
    facts = [_clean(x) for x in (brief.get("facts") or []) if _clean(x)]
    if facts:
        parts.append(f"关键事实有 {len(facts)} 条。")
        for i, f in enumerate(facts[:4], 1):
            parts.append(f"第{i}，{f.rstrip('。')}。")
    impact = _clean(brief.get("impact") or "")
    if impact:
        parts.append(f"为什么重要：{impact[:300]}")
    unknowns = [_clean(x) for x in (brief.get("unknowns") or []) if _clean(x)]
    if unknowns:
        parts.append("还没确定的是：" + "；".join(u.rstrip('。') for u in unknowns[:3]) + "。")
    return "".join(parts).strip()


def script_for_paper(paper: dict, brief: dict) -> str:
    """论文简报口播稿：标题 → 结论 → 方法 → 关键结果 → 局限。

    关键结果原文是 Markdown 列表（"- xx"），念出来要换成「第一，…」，
    否则 TTS 会把短横线念成停顿或直接吞掉。
    """
    if not isinstance(brief, dict) or not brief:
        return ""
    parts = []
    title = _clean(paper.get("title_zh") or paper.get("title") or "")
    title = re.sub(r"^\[[^\]]{4,}\]\s*", "", title)      # 去掉开头的 [2612.06321v1]
    if title:
        parts.append(f"这一篇：{title.rstrip('。！？!?')}。")
    tldr = _clean(brief.get("tldr") or "")
    if tldr:
        parts.append(tldr[:600])
    method = _clean(brief.get("method") or "")
    if method:
        parts.append(f"方法上，{method[:400].rstrip('。')}。")
    results = brief.get("results") or ""
    lines = [_clean(x) for x in re.split(r"[\n；;]", results) if _clean(x)]
    lines = [re.sub(r"^[-*·•\d.、)\s]+", "", x).strip() for x in lines]
    lines = [x for x in lines if len(x) >= 3]        # 中文条目很短也算，只滤掉空壳
    if lines:
        parts.append(f"关键结果有 {len(lines)} 条。" if len(lines) <= 4
                     else f"关键结果有 {len(lines)} 条，挑四条说。")
        for i, x in enumerate(lines[:4], 1):
            parts.append(f"第{i}，{x.rstrip('。')}。")
    limits = _clean(brief.get("limits") or "")
    if limits:
        parts.append(f"局限是，{limits[:300].rstrip('。')}。")
    parts.append("以上来自 arXiv。")
    return "".join(parts).strip()


def script_for_day(items: list[dict], day: str = "", limit: int = 6) -> str:
    """今日播报：开场 → 每条（来源/标题/一句摘要/判读）→ 收尾。

    limit <= 0 表示**全部念**（不截断）。
    """
    pool = items if limit <= 0 else items[:max(1, limit)]
    picked = [x for x in pool if x]
    if not picked:
        return ""
    lead = f"今天是 {day}。" if day else ""
    head = f"{lead}情报台给你挑了 {len(picked)} 条要闻。"
    body = []
    for i, item in enumerate(picked, 1):
        source = _clean(item.get("source") or "")
        title = _clean(item.get("title_zh") or item.get("title") or "")
        summary = _clean(item.get("summary_zh") or item.get("summary") or "")[:SUMMARY_CHARS]
        why = _clean(item.get("why") or "")
        line = f"第{i}条。"
        if source:
            line += f"{source}。"
        if title:
            line += title.rstrip("。！？!?") + "。"
        if summary:
            line += summary.rstrip("。！？!?") + "。"
        if why:
            line += f"{why}。"
        body.append(line)
    tail = "以上就是今天的要闻。"
    return (head + "".join(body) + tail).strip()


# ---------------------------------------------------------------- 合成与缓存

def _paths(name: str) -> tuple[Path, Path]:
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_")[:80] or "audio"
    return AUDIO_DIR / f"{safe}.mp3", AUDIO_DIR / f"{safe}.json"


def _meta(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_INFLIGHT: dict[str, "threading.Lock"] = {}
_INFLIGHT_GUARD = threading.Lock()


def _name_lock(name: str) -> "threading.Lock":
    with _INFLIGHT_GUARD:
        return _INFLIGHT.setdefault(name, threading.Lock())


def speak(cfg: dict, name: str, text: str, force: bool = False,
          kind: str = "tts") -> dict:
    """把 text 合成到 <name>.mp3，命中缓存直接返回。永不抛异常。

    同一 name 并发调用会被串行化：两次都过缓存检查 → 各合成一遍（双份钱），
    而且后写的那次可能被 GET /api/audio 读到半截 mp3。
    """
    with _name_lock(name):
        return _speak_locked(cfg, name, text, force, kind)


def _speak_local(cfg: dict, name: str, text: str, force: bool = False,
                 kind: str = "tts") -> dict:
    """本地合成：sherpa-onnx 出 wav，缓存规则跟云端一致（按文本哈希）。"""
    import localtts

    truncated = len(text) > MAX_CHARS
    if truncated:
        text = text[:MAX_CHARS].rstrip() + "……"
    h = hashlib.sha1((text + (localtts.VOICE_DIR.name or "")).encode("utf-8")).hexdigest()[:12]
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_")[:80] or "audio"
    wav = AUDIO_DIR / f"{safe}.wav"
    meta_path = AUDIO_DIR / f"{safe}.json"

    if not force and wav.exists():
        got = _meta(meta_path)
        if got.get("hash") == h and wav.stat().st_size > 1024:
            return {"ok": True, "cached": True, "engine": "local",
                    "url": f"/api/audio/{wav.name}?v={h}",
                    "chars": len(text), "truncated": truncated,
                    "size": wav.stat().st_size, "error": ""}
    try:
        localtts.synth(cfg, text, wav)
    except RuntimeError as exc:
        _log(f"[tts] 本地合成失败：{exc}")
        return {"ok": False, "error": str(exc)}
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    try:
        meta_path.write_text(json.dumps({"hash": h, "chars": len(text), "engine": "local",
                                         "kind": kind,
                                         "at": datetime.now().isoformat(timespec="seconds")},
                                        ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return {"ok": True, "cached": False, "engine": "local",
            "url": f"/api/audio/{wav.name}?v={h}",
            "chars": len(text), "truncated": truncated,
            "size": wav.stat().st_size, "error": ""}


def _speak_locked(cfg: dict, name: str, text: str, force: bool = False,
                  kind: str = "tts") -> dict:
    """speak 的本体（调用方已持 name 级锁）。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "没有可播报的文本"}

    moss = _moss(cfg)

    # 离线模式：走本地 sherpa-onnx（不花钱、断网也能用）
    if moss.get("offline"):
        import localtts
        ok_local, why_local = localtts.available(cfg)
        if ok_local:
            return _speak_local(cfg, name, text, force, kind)

    key = api_key(cfg)
    if not key:
        return {"ok": False, "error": "没有配置 MOSS API key（设置 → 语音播报）"}
    voice = moss.get("voice_id") or ""
    if not voice:
        return {"ok": False, "error": "还没有音色：设置 → 语音播报 → 选一个"}

    truncated = len(text) > MAX_CHARS
    if truncated:
        text = text[:MAX_CHARS].rstrip() + "……"

    model = moss.get("model") or DEFAULT_MODEL
    h = hashlib.sha1((text + voice + model).encode("utf-8")).hexdigest()[:12]
    mp3, meta_path = _paths(name)

    if not force and mp3.exists():
        got = _meta(meta_path)
        if got.get("hash") == h and mp3.stat().st_size > 1024:
            return {"ok": True, "cached": True, "url": f"/api/audio/{mp3.name}?v={h}",
                    "chars": len(text), "truncated": truncated,
                    "size": mp3.stat().st_size, "error": ""}

    body = {"model": model, "input": text, "voice_id": voice, "response_format": "mp3"}
    base = moss["base_url"].rstrip("/")
    try:
        raw, ctype = _request(f"{base}/v1/audio/speech", key, body=body,
                              timeout=float(moss.get("timeout") or 180))
    except RuntimeError as exc:
        _log(f"[tts] 合成失败：{exc}")
        return {"ok": False, "error": str(exc)}

    # TTS 成功时直接回音频二进制；若回的是 JSON，说明是错误体，别把 JSON 存成 mp3
    if "json" in ctype.lower() or raw[:1] in (b"{", b"["):
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
            msg = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else data.get("error")
            msg = msg or data.get("message") or str(data)[:200]
        except ValueError:
            msg = raw[:200].decode("utf-8", "replace")
        _log(f"[tts] 服务端回的不是音频：{msg}")
        return {"ok": False, "error": f"服务端没回音频：{msg}"}
    if len(raw) < 1024:
        return {"ok": False, "error": f"音频太短（{len(raw)} 字节），可能是空稿"}

    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    mp3.write_bytes(raw)
    meta_path.write_text(json.dumps({
        "hash": h, "chars": len(text), "voice_id": voice, "model": model,
        "size": len(raw), "created": datetime.now().isoformat(timespec="seconds"),
        "text_head": text[:80],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    _log(f"[tts] 合成 {mp3.name}：{len(text)} 字 → {len(raw)} 字节")
    try:                                  # 记账是旁路，失败不影响播报
        import ledger
        ledger.record("moss_tts", kind, model, chars=len(text), calls=1,
                      note=mp3.stem)
    except Exception as exc:  # noqa: BLE001
        _log(f"[tts] 记账失败：{type(exc).__name__}: {exc}")
    return {"ok": True, "cached": False, "url": f"/api/audio/{mp3.name}?v={h}",
            "chars": len(text), "truncated": truncated, "size": len(raw), "error": ""}


def audio_file(name: str) -> Path | None:
    """给 HTTP 路由用：只认 .mp3 且在 AUDIO_DIR 里，防穿越。"""
    if not name.lower().endswith((".mp3", ".wav")):
        return None
    if "/" in name or "\\" in name or ".." in name:
        return None
    path = (AUDIO_DIR / name).resolve()
    try:
        path.relative_to(AUDIO_DIR.resolve())
    except ValueError:
        return None
    return path if path.is_file() else None


if __name__ == "__main__":
    # 手测：python tts.py "你好，这是一句话。"
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    if len(sys.argv) > 1:
        print(json.dumps(speak(cfg, "manual", " ".join(sys.argv[1:])), ensure_ascii=False))
    else:
        print(json.dumps(voices(cfg), ensure_ascii=False)[:600])
