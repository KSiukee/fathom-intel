#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账本：记录每次云端调用的用量与花费，可翻看。

参考继忆 #233 的做法，三条原则照搬：
  1. **append-only JSONL**（`data/ledger.jsonl`），字段只增不改，行里带 `v`
  2. **旁路**：写账本失败绝不影响抓取/播报（全部 try 包住）
  3. **不估算**：服务端没给 usage 就记 0，不凭空补数字

单价不写死在行里，**在读取时按 config.prices 现算**——
这样哪天把单价改对了，历史行跟着一起算对，而不是留一堆错账。
原始量（token / 字符 / 秒）才是权威，金额是派生值。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
DATA = ROOT / "data"
LEDGER = DATA / "ledger.jsonl"
SCHEMA = 1
MAX_BYTES = 4 * 1024 * 1024      # 超过就滚一份（留一代，够复盘）

# 默认单价：**占位值，请按自己的账单核对后改 config.prices**。
# 读取时现算，所以改了这里/配置只影响"算出来的钱"，不影响已记录的量。
DEFAULT_PRICES = {
    "deepseek": {"in_per_m": 0.5, "out_per_m": 2.0, "cache_in_per_m": 0.1},
    "moss_tts": {"per_10k_chars": 1.20},
    "moss_live": {"per_minute": 0.15},
    # 搜索打的是 DeepSeek 的 /v1/tools/search（独立接口），按次计费。
    # 官方价目（2026-12-04 核对）：Search API ¥5 / 1,000 次成功请求 = ¥0.005/次。
    # 注意区分：**调用模型时触发的**服务端搜索（联网工具 / web_search）自 2026-11-18 12:00 起
    # 不再单独计费、只按 token 算；本程序走的是独立接口，所以仍按次计。
    "deepseek_search": {"per_call": 0.005},
    "moss_search": {"per_call": 0.005},      # 老账本兼容：早期行用的是这个名字
}


def _log(msg: str) -> None:
    print(msg, flush=True)


def prices(cfg: dict | None = None) -> dict:
    """合并默认单价与 config.prices（后者优先）。"""
    got = dict(DEFAULT_PRICES)
    user = ((cfg or {}).get("prices") or {})
    for prov, spec in user.items():
        if isinstance(spec, dict):
            got.setdefault(prov, {}).update(spec)
    return got


def cost_of(row: dict, price: dict) -> float:
    """一行的钱（元）。缺字段按 0，不猜。"""
    p = row.get("provider") or ""
    spec = price.get(p) or {}
    try:
        if p == "deepseek":
            prompt = int(row.get("prompt") or 0)
            cached = min(int(row.get("cached") or 0), prompt)
            completion = int(row.get("completion") or 0)
            miss = max(0, prompt - cached)
            return (miss * float(spec.get("in_per_m", 0))
                    + cached * float(spec.get("cache_in_per_m", 0))
                    + completion * float(spec.get("out_per_m", 0))) / 1e6
        if p == "moss_tts":
            return int(row.get("chars") or 0) / 10000.0 * float(spec.get("per_10k_chars", 0))
        if p == "moss_live":
            return float(row.get("seconds") or 0) / 60.0 * float(spec.get("per_minute", 0))
        if p in ("deepseek_search", "moss_search"):
            return int(row.get("calls") or 0) * float(spec.get("per_call", 0))
    except (TypeError, ValueError):
        return 0.0
    return 0.0


def record(provider: str, kind: str, model: str = "", *, prompt: int = 0,
           cached: int = 0, completion: int = 0, chars: int = 0,
           seconds: float = 0.0, calls: int = 1, note: str = "") -> bool:
    """追加一行。**永不抛异常**（账本是旁路）。返回是否写成功。"""
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        try:
            if LEDGER.exists() and LEDGER.stat().st_size > MAX_BYTES:
                LEDGER.replace(LEDGER.with_suffix(".jsonl.1"))
        except OSError:
            pass
        row = {
            "v": SCHEMA,
            "at": datetime.now().isoformat(timespec="seconds"),
            "provider": provider,
            "kind": kind,
            "model": model or "",
            "prompt": int(prompt or 0),
            "cached": int(cached or 0),
            "completion": int(completion or 0),
            "chars": int(chars or 0),
            "seconds": round(float(seconds or 0), 1),
            "calls": int(calls or 0),
        }
        if note:
            row["note"] = note[:120]
        with LEDGER.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception as exc:  # noqa: BLE001
        _log(f"[ledger] 写账本失败（不影响主流程）：{type(exc).__name__}: {exc}")
        return False


def _rows() -> list[dict]:
    """读全部行；坏行跳过。"""
    out: list[dict] = []
    if not LEDGER.exists():
        return out
    try:
        text = LEDGER.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    bad = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(obj, dict) and obj.get("provider"):
            out.append(obj)
    if bad:
        _log(f"[ledger] 跳过 {bad} 行坏行")
    return out


def summary(cfg: dict | None = None, days: int = 30, rows: int = 40) -> dict:
    """按天窗口聚合 + 最近几行明细分。金额现算。"""
    price = prices(cfg)
    cutoff = datetime.now() - timedelta(days=max(1, int(days or 30)))
    total = {"calls": 0, "prompt": 0, "cached": 0, "completion": 0,
             "chars": 0, "seconds": 0.0, "cost": 0.0}
    by_provider: dict[str, dict] = {}
    by_kind: dict[str, dict] = {}
    kept: list[dict] = []
    for row in _rows():
        try:
            at = datetime.fromisoformat(str(row.get("at") or ""))
        except ValueError:
            continue
        if at < cutoff:
            continue
        c = cost_of(row, price)
        for key in ("calls", "prompt", "cached", "completion", "chars"):
            total[key] += int(row.get(key) or 0)
        total["seconds"] += float(row.get("seconds") or 0)
        total["cost"] += c
        for bucket, name in ((by_provider, row.get("provider") or "?"),
                             (by_kind, row.get("kind") or "?")):
            slot = bucket.setdefault(name, {"calls": 0, "tokens": 0, "chars": 0,
                                            "seconds": 0.0, "cost": 0.0})
            slot["calls"] += int(row.get("calls") or 0)
            slot["tokens"] += int(row.get("prompt") or 0) + int(row.get("completion") or 0)
            slot["chars"] += int(row.get("chars") or 0)
            slot["seconds"] += float(row.get("seconds") or 0)
            slot["cost"] += c
        kept.append(dict(row, cost=round(c, 6)))
    total["cost"] = round(total["cost"], 4)
    total["seconds"] = round(total["seconds"], 1)
    for bucket in (by_provider, by_kind):
        for slot in bucket.values():
            slot["cost"] = round(slot["cost"], 4)
            slot["seconds"] = round(slot["seconds"], 1)
    return {"ok": True, "days": days, "total": total,
            "by_provider": by_provider, "by_kind": by_kind,
            "rows": kept[-max(1, int(rows or 40)):][::-1],
            "prices": price, "count": len(kept)}


def today_cost(cfg: dict | None = None) -> float:
    return summary(cfg, days=1, rows=1)["total"]["cost"]


if __name__ == "__main__":
    cfg = {}
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    print(json.dumps(summary(cfg, days=30, rows=5), ensure_ascii=False, indent=2)[:2000])
